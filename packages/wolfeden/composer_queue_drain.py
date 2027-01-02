"""Server-side drain coordinator for queued composer messages (wp-4y0.77).

Ensures queued composer items drain automatically on turn-idle transitions
even when no browser tab is open, while upholding strict FIFO ordering,
shift-rotation forwarding, and zero message loss on busy/error responses.

Stdlib only plus ``queue_triage``; never imports ``server``.
"""

from __future__ import annotations

import threading
from typing import Any

import queue_triage as _queue_triage

__all__ = [
    "drain_thread_composer_queue",
    "schedule_composer_queue_drain",
    "_reset_drain_state",
]

_DRAIN_LOCK = threading.Lock()
_DRAINING_THREADS: set[str] = set()
_PENDING_TIMERS: dict[str, threading.Timer] = {}


def _reset_drain_state() -> None:
    """Cancel pending drain timers and clear active thread guards (test hook)."""
    with _DRAIN_LOCK:
        timers = list(_PENDING_TIMERS.values())
        _PENDING_TIMERS.clear()
        _DRAINING_THREADS.clear()
    for timer in timers:
        try:
            timer.cancel()
        except Exception:
            pass


def _resolve_rotation_target(srv: Any, tid: str) -> str:
    """Return a live shift-leaf target id if ``tid`` has rotated, else ``""``."""
    if srv is None:
        return ""
    list_fn = getattr(srv, "_list_sessions", None)
    if not callable(list_fn):
        return ""
    try:
        sessions = list_fn()
    except Exception:
        return ""
    if not isinstance(sessions, (list, tuple)):
        return ""
    meta = None
    for s in sessions:
        if isinstance(s, dict) and str(s.get("id") or "").strip() == tid:
            meta = s
            break
    if not isinstance(meta, dict):
        return ""
    rot = str(meta.get("rotated_to") or "").strip()
    if not rot:
        return ""
    res_fn = getattr(srv, "_resolve_live_shift_leaf_for_session", None)
    if callable(res_fn):
        try:
            leaf = res_fn(tid, initial_meta=meta, sessions=sessions)
            if isinstance(leaf, dict) and leaf.get("is_live"):
                live = str(leaf.get("target_id") or "").strip()
                if live and live != tid:
                    return live
            return ""
        except Exception:
            pass
    return rot if rot != tid else ""


def _is_busy(srv: Any, tid: str) -> bool:
    busy_fn = getattr(srv, "_is_session_busy", None)
    if not callable(busy_fn):
        return False
    try:
        return bool(busy_fn(tid))
    except Exception:
        return False


def drain_thread_composer_queue(thread_id: Any, *, srv: Any = None) -> dict:
    """Drain the head ready composer item for ``thread_id`` when idle."""
    tid = str(thread_id or "").strip()
    if not tid:
        return {"ok": True, "drained": 0, "reason": "empty_thread_id"}
    if srv is not None and getattr(srv, "DEMO_MODE", False):
        return {"ok": True, "drained": 0, "reason": "demo_mode"}

    held: set[str] = set()
    with _DRAIN_LOCK:
        if tid in _DRAINING_THREADS:
            return {"ok": True, "drained": 0, "reason": "already_draining"}
        _DRAINING_THREADS.add(tid)
        held.add(tid)

    try:
        live_tid = _resolve_rotation_target(srv, tid)
        if live_tid and live_tid != tid:
            _queue_triage.transfer_thread_queue(tid, live_tid)
            with _DRAIN_LOCK:
                if live_tid in _DRAINING_THREADS:
                    return {"ok": True, "drained": 0, "thread_id": live_tid, "reason": "already_draining"}
                _DRAINING_THREADS.add(live_tid)
                held.add(live_tid)
            tid = live_tid

        if _is_busy(srv, tid):
            return {"ok": True, "drained": 0, "thread_id": tid, "reason": "busy"}

        if _queue_triage.is_interrupt_reserved(tid, srv=srv):
            return {"ok": True, "drained": 0, "thread_id": tid, "reason": "interrupt_reserved"}

        next_item = _queue_triage.peek_next_drain_candidate(tid, srv=srv)
        if next_item is not None and next_item.get("kind") == "callback":
            sched_cb = getattr(srv, "_schedule_parent_queue_drain", None) if srv is not None else None
            if callable(sched_cb):
                try:
                    sched_cb(tid, delay_sec=0.0)
                except Exception:
                    pass
            return {"ok": True, "drained": 0, "thread_id": tid, "reason": "callback_ahead"}

        item = _queue_triage.claim_next_for_drain(tid, srv=srv)
        if item is None:
            return {"ok": True, "drained": 0, "thread_id": tid, "reason": "empty_or_in_flight"}

        deliver_fn = getattr(srv, "_deliver_parent_callback_to_thread", None) if srv is not None else None
        if not callable(deliver_fn):
            _queue_triage.release_claim(tid, item["id"], error="delivery_unavailable")
            return {
                "ok": False,
                "drained": 0,
                "requeued": True,
                "thread_id": tid,
                "item_id": item["id"],
                "reason": "delivery_unavailable",
            }

        try:
            res_ok, res_err = deliver_fn(tid, item["text"], sender="human")
        except RuntimeError as exc:
            err = str(exc).strip() or "busy"
            _queue_triage.release_claim(tid, item["id"], error=err)
            return {
                "ok": False,
                "drained": 0,
                "requeued": True,
                "thread_id": tid,
                "item_id": item["id"],
                "reason": err,
            }
        except Exception as exc:
            err = str(exc).strip() or "delivery_error"
            _queue_triage.release_claim(tid, item["id"], error=err)
            return {
                "ok": False,
                "drained": 0,
                "requeued": True,
                "thread_id": tid,
                "item_id": item["id"],
                "reason": err,
            }

        if res_ok:
            _queue_triage.confirm_delivered(tid, item["id"])
            return {"ok": True, "drained": 1, "thread_id": tid, "item_id": item["id"]}

        err = str(res_err or "").strip() or "busy"
        _queue_triage.release_claim(tid, item["id"], error=err)
        return {
            "ok": False,
            "drained": 0,
            "requeued": True,
            "thread_id": tid,
            "item_id": item["id"],
            "reason": err,
        }
    finally:
        with _DRAIN_LOCK:
            for key in held:
                _DRAINING_THREADS.discard(key)


def schedule_composer_queue_drain(
    thread_id: Any,
    *,
    srv: Any = None,
    delay_sec: float = 0.15,
) -> bool:
    """Coalesce and schedule an asynchronous composer-queue drain if ready items exist."""
    tid = str(thread_id or "").strip()
    if not tid or (srv is not None and getattr(srv, "DEMO_MODE", False)):
        return False
    if not _queue_triage.has_ready_composer_items(tid):
        return False

    wait_s = max(0.0, float(delay_sec or 0.0))

    def _fire() -> None:
        with _DRAIN_LOCK:
            _PENDING_TIMERS.pop(tid, None)
        try:
            drain_thread_composer_queue(tid, srv=srv)
        except Exception:
            pass

    with _DRAIN_LOCK:
        if tid in _PENDING_TIMERS:
            return False
        timer = threading.Timer(wait_s, _fire)
        timer.daemon = True
        timer.name = "wolfeden-composer-drain"
        _PENDING_TIMERS[tid] = timer
        try:
            timer.start()
        except Exception:
            _PENDING_TIMERS.pop(tid, None)
            return False
    return True
