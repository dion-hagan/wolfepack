"""Atomic mid-turn interrupt and queue send-now coordinator (wp-ef7.2).

Coordinates safe stop-to-send handoffs without race conditions from background
callback drains or composer-queue drains. Follows WolfeDen's Monolith Freeze
§22 rule: stdlib only plus ``queue_triage``; never imports ``server``.

Routes delegated here
---------------------
``POST /api/sessions/<thread_id>/interrupt``
``POST /api/sessions/<thread_id>/queue/<item_id>/send-now``
"""

from __future__ import annotations

import datetime
import json
import secrets
import threading
import time
import urllib.parse
from typing import Any

import queue_triage as _queue_triage

__all__ = [
    "DEFAULT_RESERVATION_TTL_SEC",
    "DEFAULT_WAIT_TIMEOUT_SEC",
    "DEFAULT_POLL_INTERVAL_SEC",
    "InterruptBusyError",
    "InterruptReadOnlyError",
    "reserve_interrupt",
    "release_interrupt",
    "is_interrupt_reserved",
    "_reset_interrupt_state",
    "stop_active_turn_for_interrupt",
    "handle_post_interrupt",
    "handle_post_queue_send_now",
]

DEFAULT_RESERVATION_TTL_SEC = 15.0
DEFAULT_WAIT_TIMEOUT_SEC = 2.0
DEFAULT_POLL_INTERVAL_SEC = 0.05
_BODY_MAX_BYTES = 1_000_000

_ANTIGRAVITY_READ_ONLY_MSG = (
    "Antigravity IDE transcripts are read-only here; reply directly in "
    "Antigravity IDE or start a new Neon thread via + New Agent."
)
_TURN_INTERRUPTED_TEXT = "Interrupted active turn to send a new message."

_RESERVATION_LOCK = threading.Lock()
#: thread_id -> (token, expires_at_monotonic)
_INTERRUPT_RESERVATIONS: dict[str, tuple[str, float]] = {}


class InterruptBusyError(RuntimeError):
    """Raised when an interrupt is already in flight for the same thread (409)."""


class InterruptReadOnlyError(RuntimeError):
    """Raised when targeting a read-only Antigravity IDE session (409)."""


def _iso_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _prune_expired_locked(now_m: float) -> None:
    expired = [tid for tid, (_tok, exp) in _INTERRUPT_RESERVATIONS.items() if exp <= now_m]
    for tid in expired:
        _INTERRUPT_RESERVATIONS.pop(tid, None)


def reserve_interrupt(
    thread_id: Any,
    *,
    ttl_sec: float = DEFAULT_RESERVATION_TTL_SEC,
) -> str:
    """Reserve a thread slot for an atomic stop-to-send interrupt handoff.

    Returns a unique reservation token. Raises ``InterruptBusyError`` if an
    unexpired reservation is already held for ``thread_id``.
    """
    tid = str(thread_id or "").strip()
    if not tid:
        raise ValueError("thread_id is required")
    ttl = max(0.01, float(ttl_sec))
    now_m = time.monotonic()
    token = secrets.token_hex(12)
    with _RESERVATION_LOCK:
        _prune_expired_locked(now_m)
        if tid in _INTERRUPT_RESERVATIONS:
            raise InterruptBusyError(f"interrupt already in flight for {tid}")
        _INTERRUPT_RESERVATIONS[tid] = (token, now_m + ttl)
    return token


def release_interrupt(thread_id: Any, token: str) -> None:
    """Idempotently release an interrupt reservation if ``token`` matches."""
    tid = str(thread_id or "").strip()
    tok = str(token or "")
    if not tid or not tok:
        return
    with _RESERVATION_LOCK:
        cur = _INTERRUPT_RESERVATIONS.get(tid)
        if cur is not None and cur[0] == tok:
            _INTERRUPT_RESERVATIONS.pop(tid, None)


def is_interrupt_reserved(thread_id: Any) -> bool:
    """Return True if ``thread_id`` currently holds an unexpired interrupt reservation."""
    tid = str(thread_id or "").strip()
    if not tid:
        return False
    now_m = time.monotonic()
    with _RESERVATION_LOCK:
        _prune_expired_locked(now_m)
        return tid in _INTERRUPT_RESERVATIONS


def _reset_interrupt_state() -> None:
    """Clear all interrupt reservations (hermetic test isolation hook)."""
    with _RESERVATION_LOCK:
        _INTERRUPT_RESERVATIONS.clear()


def _broadcast_sse(srv: Any, event_name: str, payload: dict) -> None:
    """Best-effort SSE broadcast via ``srv._broadcast_sse`` or ``srv._SIDEBAR_SSE_HUB``."""
    if srv is None:
        return
    fn = getattr(srv, "_broadcast_sse", None)
    if callable(fn):
        try:
            fn(event_name, dict(payload))
            return
        except Exception:
            return
    hub = getattr(srv, "_SIDEBAR_SSE_HUB", None)
    publish = getattr(hub, "publish", None) if hub is not None else None
    if callable(publish):
        try:
            publish(event_name, dict(payload))
        except Exception:
            pass


def _safe_is_busy(srv: Any, tid: str) -> bool:
    fn = getattr(srv, "_is_session_busy", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(tid))
    except Exception:
        return False


def _safe_warm_is_busy(srv: Any, tid: str) -> bool:
    pool = getattr(srv, "_WARM_POOL", None)
    fn = getattr(pool, "is_busy", None) if pool is not None else None
    if not callable(fn):
        return False
    try:
        return bool(fn(tid))
    except Exception:
        return False


def _safe_warm_stop(srv: Any, tid: str) -> bool:
    pool = getattr(srv, "_WARM_POOL", None)
    fn = getattr(pool, "stop", None) if pool is not None else None
    if not callable(fn):
        return False
    try:
        return bool(fn(tid))
    except Exception:
        return False


def _safe_clear_approvals(srv: Any, tid: str) -> None:
    approvals = getattr(srv, "_APPROVALS", None)
    fn = getattr(approvals, "clear_session", None) if approvals is not None else None
    if callable(fn):
        try:
            fn(tid)
        except Exception:
            pass


def _safe_pid_alive(srv: Any, pid: Any) -> bool:
    if not pid:
        return False
    fn = getattr(srv, "_pid_alive", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(pid))
    except Exception:
        return False


def _safe_kill_pid_tree(srv: Any, pid: Any) -> None:
    if not pid:
        return
    fn = getattr(srv, "_kill_pid_tree", None)
    if callable(fn):
        try:
            fn(pid)
        except Exception:
            pass


def _safe_claude_active_pid(srv: Any, tid: str) -> Any:
    fn = getattr(srv, "_claude_active_pid", None)
    if not callable(fn):
        return None
    try:
        return fn(tid)
    except Exception:
        return None


def _read_harness_meta(meta_path: Any) -> dict:
    if meta_path is None:
        return {}
    try:
        if not meta_path.is_file():
            return {}
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _append_turn_interrupted_event(events_path: Any, now_iso: str) -> None:
    if events_path is None:
        return
    try:
        if not events_path.parent.is_dir():
            return
        evt = {
            "type": "harness_system",
            "subtype": "turn_interrupted",
            "timestamp": now_iso,
            "text": _TURN_INTERRUPTED_TEXT,
        }
        with events_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
    except OSError:
        pass


def stop_active_turn_for_interrupt(
    thread_id: Any,
    *,
    srv: Any,
    wait_timeout_sec: float = DEFAULT_WAIT_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
) -> dict:
    """Stop an active turn cleanly WITHOUT scheduling any background queue drain.

    Returns ``{"ok": True, "was_busy": bool, "stopped": bool, "timed_out": bool,
    "thread_id": str, "source": str}``. Raises ``InterruptReadOnlyError`` for
    read-only Antigravity IDE sessions.
    """
    tid = str(thread_id or "").strip()
    source, key = srv._decode_session_id(tid)
    canonical = urllib.parse.unquote(tid)
    if source == "antigravity":
        raise InterruptReadOnlyError(_ANTIGRAVITY_READ_ONLY_MSG)

    meta_path = None
    events_path = None
    meta: dict = {}
    pid = None
    if source == "harness":
        find_fn = getattr(srv, "_find_harness_files", None)
        if callable(find_fn):
            try:
                meta_path, events_path = find_fn(key)
            except Exception:
                meta_path, events_path = None, None
        meta = _read_harness_meta(meta_path)
        pid = meta.get("pid")
    elif source == "claude":
        pid = _safe_claude_active_pid(srv, canonical)

    pid_alive = _safe_pid_alive(srv, pid) if source == "harness" else bool(pid)
    was_busy = bool(
        _safe_is_busy(srv, canonical)
        or _safe_warm_is_busy(srv, canonical)
        or pid_alive
    )
    if not was_busy:
        return {
            "ok": True,
            "was_busy": False,
            "stopped": False,
            "timed_out": False,
            "thread_id": canonical,
            "source": source,
        }

    warm_stopped = _safe_warm_stop(srv, canonical)
    _safe_clear_approvals(srv, canonical)
    now_iso = _iso_utc()

    if source == "harness":
        if pid_alive and not warm_stopped:
            _safe_kill_pid_tree(srv, pid)
        upd_fn = getattr(srv, "_update_harness_meta_atomic", None)
        if meta_path is not None and meta_path.is_file() and callable(upd_fn):
            try:
                upd_fn(
                    meta_path,
                    {"status": "stopped", "finished_at": now_iso, "updated_at": now_iso},
                    run_id=key,
                )
            except OSError:
                pass
    elif source == "claude":
        if pid and not warm_stopped:
            _safe_kill_pid_tree(srv, pid)
        active_map = getattr(srv, "_ACTIVE_CLAUDE_PROCS", None)
        if isinstance(active_map, dict):
            active_map.pop(canonical, None)
        inv_fn = getattr(srv, "_invalidate_sessions_cache", None)
        if callable(inv_fn):
            try:
                inv_fn(keep_stale=True)
            except Exception:
                pass

    # Poll until the session reports idle (or pid exits) up to wait_timeout_sec.
    timeout_s = max(0.0, float(wait_timeout_sec))
    interval_s = max(0.005, float(poll_interval_sec))
    deadline = time.monotonic() + timeout_s
    still_busy = _safe_is_busy(srv, canonical) or (
        source == "harness" and _safe_pid_alive(srv, pid)
    )
    while still_busy and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval_s, remaining))
        still_busy = _safe_is_busy(srv, canonical) or (
            source == "harness" and _safe_pid_alive(srv, pid)
        )

    if source == "harness":
        _append_turn_interrupted_event(events_path, now_iso)

    _broadcast_sse(srv, "turn_interrupted", {
        "session_id": canonical,
        "thread_id": canonical,
        "timestamp": now_iso,
        "reason": "interrupt_send",
        "timed_out": bool(still_busy),
    })

    return {
        "ok": True,
        "was_busy": True,
        "stopped": True,
        "timed_out": bool(still_busy),
        "thread_id": canonical,
        "source": source,
    }


def _demo_refusal(handler, srv) -> bool:
    if getattr(srv, "DEMO_MODE", False):
        drain = getattr(handler, "_drain_unread_body", None)
        if callable(drain):
            drain()
        handler._json(403, {
            "ok": False,
            "error": "Interrupt actions are disabled in demo mode",
            "code": "demo_mode",
        })
        return True
    return False


def _read_optional_body(handler) -> dict:
    headers = getattr(handler, "headers", None)
    try:
        length = int(headers.get("Content-Length") or 0) if headers is not None else 0
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        return {}
    return handler._read_json_body(max_bytes=_BODY_MAX_BYTES)


def _decode_or_error(handler, encoded: str, srv: Any):
    try:
        source, key = srv._decode_session_id(encoded)
    except ValueError:
        handler._json(400, {"ok": False, "error": "invalid session id", "code": "invalid_request"})
        return None, None, None
    if source == "antigravity":
        handler._json(409, {
            "ok": False,
            "error": _ANTIGRAVITY_READ_ONLY_MSG,
            "code": "read_only",
        })
        return None, None, None
    return source, key, urllib.parse.unquote(str(encoded))


def _broadcast_queue_updated(srv: Any, tid: str, *, reason: str) -> None:
    _broadcast_sse(srv, "queue_updated", {
        "session_id": tid,
        "thread_id": tid,
        "timestamp": _iso_utc(),
        "reason": reason,
    })


def handle_post_interrupt(
    handler,
    encoded: str,
    body: dict | None = None,
    *,
    srv: Any = None,
) -> bool:
    """Handle ``POST /api/sessions/<thread_id>/interrupt`` (fresh draft interrupt)."""
    if _demo_refusal(handler, srv):
        return True
    caller = handler._require_authenticated_caller(drain_body=(body is None))
    if caller is None:
        return True

    if body is None:
        try:
            body = _read_optional_body(handler)
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
            return True
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object", "code": "invalid_body"})
        return True

    source, key, tid = _decode_or_error(handler, encoded, srv)
    if tid is None:
        return True

    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        handler._json(400, {"ok": False, "error": "message is required", "code": "invalid_request"})
        return True

    try:
        token = reserve_interrupt(tid)
    except InterruptBusyError as exc:
        handler._json(409, {"ok": False, "error": str(exc), "code": "interrupt_in_progress"})
        return True

    try:
        try:
            stop_res = stop_active_turn_for_interrupt(tid, srv=srv)
        except InterruptReadOnlyError as exc:
            handler._json(409, {"ok": False, "error": str(exc), "code": "read_only"})
            return True
        was_busy = bool(stop_res.get("was_busy"))

        reply_payload = dict(body)
        raw_cmsg = reply_payload.get("client_msg_id")
        client_msg_id = raw_cmsg.strip()[:128] if isinstance(raw_cmsg, str) and raw_cmsg.strip() else None

        captured: list[tuple[int, Any, Any]] = []
        orig_json = handler._json

        def _capture_json(status, resp_body, extra_headers=None):
            captured.append((status, resp_body, extra_headers))

        prev_idem_ctx = getattr(handler, "_reply_idem_ctx", None)
        had_idem_ctx = hasattr(handler, "_reply_idem_ctx")
        handler._json = _capture_json
        if client_msg_id:
            handler._reply_idem_ctx = (tid, client_msg_id, None)
        try:
            handler._post_reply_impl(encoded, reply_payload)
        finally:
            handler._json = orig_json
            if had_idem_ctx:
                handler._reply_idem_ctx = prev_idem_ctx
            elif hasattr(handler, "_reply_idem_ctx"):
                try:
                    delattr(handler, "_reply_idem_ctx")
                except AttributeError:
                    pass

        _broadcast_queue_updated(srv, tid, reason="interrupt_send")

        if not captured:
            handler._json(500, {
                "ok": False,
                "error": "reply dispatch produced no response",
                "code": "dispatch_failed",
                "interrupted": was_busy,
                "thread_id": tid,
            })
            return True

        status, resp_body, extra_headers = captured[-1]
        if isinstance(resp_body, dict):
            enriched = dict(resp_body)
            enriched["interrupted"] = was_busy
            enriched.setdefault("thread_id", tid)
        else:
            enriched = resp_body
        if extra_headers is not None:
            handler._json(status, enriched, extra_headers=extra_headers)
        else:
            handler._json(status, enriched)
        return True
    finally:
        release_interrupt(tid, token)


def _find_callback_item_locked(q: Any, item_id: str):
    if not q:
        return None, None
    for idx in range(len(q)):
        it = q[idx]
        if not isinstance(it, dict):
            continue
        if _queue_triage.callback_item_id(it) == item_id:
            return idx, it
    return None, None


def _deliver_composer_item_now(srv: Any, tid: str, item: dict) -> tuple[bool, str]:
    custom_fn = getattr(srv, "_deliver_composer_item", None)
    if callable(custom_fn):
        res = custom_fn(tid, item)
        if isinstance(res, tuple):
            return bool(res[0]), str(res[1] or "")
        return bool(res), ""
    deliver_fn = getattr(srv, "_deliver_parent_callback_to_thread", None)
    if not callable(deliver_fn):
        return False, "delivery_unavailable"
    res_ok, res_err = deliver_fn(tid, item.get("text") or "", sender="human")
    return bool(res_ok), str(res_err or "")


def _deliver_callback_item_now(srv: Any, tid: str, cb_item: dict) -> tuple[bool, str]:
    deliver_fn = getattr(srv, "_deliver_parent_callback_to_thread", None)
    if not callable(deliver_fn):
        return False, "delivery_unavailable"
    kwargs: dict[str, Any] = {"sender": cb_item.get("sender") or "beta_callback"}
    if cb_item.get("sender_meta"):
        kwargs["sender_meta"] = cb_item["sender_meta"]
    res_ok, res_err = deliver_fn(tid, cb_item.get("message") or "", **kwargs)
    return bool(res_ok), str(res_err or "")


def _rollback_callback_to_front(srv: Any, tid: str, cb_item: dict) -> None:
    lock, queues, keys = _queue_triage._wake_collections(srv)
    if queues is None:
        return
    import collections as _collections

    with _queue_triage._wake_lock_ctx(lock):
        q = queues.get(tid)
        if q is None:
            q = _collections.deque()
            queues[tid] = q
        q.appendleft(cb_item)
        if isinstance(keys, set):
            dkey = _queue_triage._dedup_key_for(tid, cb_item)
            if dkey is not None:
                keys.add(dkey)


def handle_post_queue_send_now(
    handler,
    encoded: str,
    item_id: str,
    body: dict | None = None,
    *,
    srv: Any = None,
    outbox_records: Any = None,
) -> bool:
    """Handle ``POST /api/sessions/<thread_id>/queue/<item_id>/send-now``."""
    if _demo_refusal(handler, srv):
        return True
    caller = handler._require_authenticated_caller(drain_body=(body is None))
    if caller is None:
        return True

    if body is None:
        try:
            body = _read_optional_body(handler)
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
            return True
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object", "code": "invalid_body"})
        return True

    source, key, tid = _decode_or_error(handler, encoded, srv)
    if tid is None:
        return True

    target_id = str(item_id or "").strip()
    if not target_id:
        handler._json(400, {"ok": False, "error": "item_id is required", "code": "invalid_request"})
        return True

    do_interrupt = bool(body.get("interrupt", True))
    is_callback = target_id.startswith("cb_")

    try:
        token = reserve_interrupt(tid)
    except InterruptBusyError as exc:
        handler._json(409, {"ok": False, "error": str(exc), "code": "interrupt_in_progress"})
        return True

    claimed_composer_item: dict | None = None
    popped_cb_item: dict | None = None
    try:
        # 1. Verify existence & claim composer item BEFORE stopping a busy turn.
        if is_callback:
            lock, queues, _keys = _queue_triage._wake_collections(srv)
            found = False
            if queues is not None:
                with _queue_triage._wake_lock_ctx(lock):
                    idx, _cb = _find_callback_item_locked(queues.get(tid), target_id)
                    found = idx is not None
            if not found:
                handler._json(404, {
                    "ok": False,
                    "error": f"queue item {target_id!r} not found",
                    "code": "not_found",
                })
                return True
        else:
            claim_res = _queue_triage.claim_item_by_id(tid, target_id, srv=srv)
            state = str(claim_res.get("state") or "")
            if state == "not_found":
                handler._json(404, {
                    "ok": False,
                    "error": f"queue item {target_id!r} not found",
                    "code": "not_found",
                })
                return True
            if state in ("already_delivered", "already_claimed"):
                handler._json(409, {
                    "ok": False,
                    "error": f"queue item {target_id!r} is {state}",
                    "code": "conflict",
                })
                return True
            claimed_composer_item = claim_res.get("item")

        # 2. Stop active turn if requested and busy.
        was_busy = False
        if do_interrupt:
            try:
                stop_res = stop_active_turn_for_interrupt(tid, srv=srv)
            except InterruptReadOnlyError as exc:
                if claimed_composer_item is not None:
                    _queue_triage.release_claim_to_front(tid, target_id, error=str(exc))
                handler._json(409, {"ok": False, "error": str(exc), "code": "read_only"})
                return True
            except Exception as exc:
                if claimed_composer_item is not None:
                    _queue_triage.release_claim_to_front(tid, target_id, error=str(exc))
                handler._json(500, {
                    "ok": False,
                    "error": str(exc),
                    "code": "stop_failed",
                    "rolled_back": claimed_composer_item is not None,
                    "item_id": target_id,
                })
                return True
            was_busy = bool(stop_res.get("was_busy"))

        # 3. Deliver the exact promoted item with zero-loss rollback on failure.
        if is_callback:
            lock, queues, keys = _queue_triage._wake_collections(srv)
            if queues is not None:
                with _queue_triage._wake_lock_ctx(lock):
                    q = queues.get(tid)
                    idx, cb = _find_callback_item_locked(q, target_id)
                    if idx is not None and cb is not None:
                        del q[idx]
                        _queue_triage._discard_callback_key(keys, tid, cb)
                        popped_cb_item = cb
            if popped_cb_item is None:
                handler._json(409, {
                    "ok": False,
                    "error": f"queue item {target_id!r} is no longer queued",
                    "code": "conflict",
                })
                return True

            delivered_ok = False
            err_msg = ""
            try:
                delivered_ok, err_msg = _deliver_callback_item_now(srv, tid, popped_cb_item)
            except Exception as exc:
                delivered_ok = False
                err_msg = str(exc).strip() or "delivery_error"

            if not delivered_ok:
                _rollback_callback_to_front(srv, tid, popped_cb_item)
                _broadcast_queue_updated(srv, tid, reason="send_now_rollback")
                handler._json(502, {
                    "ok": False,
                    "error": err_msg or "delivery_failed",
                    "code": "delivery_failed",
                    "rolled_back": True,
                    "interrupted": was_busy,
                    "item_id": target_id,
                    "thread_id": tid,
                })
                return True
        else:
            delivered_ok = False
            err_msg = ""
            try:
                delivered_ok, err_msg = _deliver_composer_item_now(srv, tid, claimed_composer_item or {})
            except Exception as exc:
                delivered_ok = False
                err_msg = str(exc).strip() or "delivery_error"

            if not delivered_ok:
                _queue_triage.release_claim_to_front(tid, target_id, error=err_msg or "delivery_failed")
                _broadcast_queue_updated(srv, tid, reason="send_now_rollback")
                handler._json(502, {
                    "ok": False,
                    "error": err_msg or "delivery_failed",
                    "code": "delivery_failed",
                    "rolled_back": True,
                    "interrupted": was_busy,
                    "item_id": target_id,
                    "thread_id": tid,
                })
                return True

            _queue_triage.confirm_delivered(tid, target_id)

        _broadcast_queue_updated(srv, tid, reason="send_now")
        refreshed = _queue_triage.peek_queue(
            tid,
            srv=srv,
            include_deferred=True,
            include_claimed=True,
            include_outbox=(outbox_records is not None),
            outbox_records=outbox_records,
        )
        handler._json(200, {
            "ok": True,
            "interrupted": was_busy,
            "item_id": target_id,
            "thread_id": tid,
            "queue": refreshed,
        })
        return True
    finally:
        release_interrupt(tid, token)
