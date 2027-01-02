"""HTTP routes for the server-backed Smart Queue Triage (wp-06a.6 Phase 1).

Thin delegation targets for ``server.py`` (Monolith Freeze §22): every handler
returns ``True`` when it produced a response and ``False`` when the path does not
belong to it, so the caller falls through to the next route. Stdlib only; this
module never imports ``server`` -- the handler object and the ``srv`` module are
passed in by the caller.

Routes
------
``GET    /api/sessions/<thread_id>/queue``            peek the queue
``POST   /api/sessions/<thread_id>/queue``            enqueue a composer message
``PATCH  /api/sessions/<thread_id>/queue/<item_id>``  edit prompt / toggle delivery_mode
``POST   /api/sessions/<thread_id>/queue/batch-claim`` claim a batch
``POST   /api/sessions/<thread_id>/queue/reorder``     persist unified order + hold/resume
``POST   /api/sessions/<thread_id>/queue/<item_id>/defer``  defer / undefer
``DELETE /api/sessions/<thread_id>/queue/<item_id>``  cancel / dismiss an item

wp-d62: ``GET .../queue?include_outbox=1`` additionally merges the durable
child-completion outbox records (``ob_<12 hex>``) into the ordered listing, and
the ``defer`` / ``DELETE`` routes accept ``ob_*`` ids -- deferring or dismissing
them writes the user overlay in ``thread-queues.json`` and never mutates
``callback-outbox.json`` (see ``docs/specs/queue-triage-outbox-ordering.md``).

Auth/demo fencing mirrors ``memory_routes.py``: mutations refuse demo mode first
(drain the unread body, then 403 ``demo_mode``), then require an authenticated
caller (401 ``human_auth_required``). Reads (GET) are allowed in demo mode but
still require an authenticated caller. Store errors map through: ``LookupError``
-> 404 ``not_found``, ``QueueConflictError`` -> 409 ``conflict``,
``ValueError`` -> 400 ``invalid_request``.
"""

from __future__ import annotations

import urllib.parse

import composer_queue_drain as _composer_queue_drain
import queue_interrupt as _queue_interrupt
import queue_triage as _queue_triage

__all__ = [
    "handle_get_queue_triage",
    "handle_post_queue_triage",
    "handle_patch_queue_triage",
    "handle_delete_queue_triage",
]

_BODY_MAX_BYTES = 200_000


def _fetch_outbox_records() -> list:
    """Undelivered durable outbox records for the triage view (best effort).

    wp-d62: resolves the projects dir (where ``callback-outbox.json`` lives) and
    returns ``callback_wiring.audit_view``'s ``undelivered`` list. Degrades to
    ``[]`` on any import/read failure so the triage view still renders the
    composer + callback classes. NEVER writes ``callback-outbox.json``.
    """
    try:
        import callback_wiring as _cw
        import projects as _projects

        state_dir = _projects._resolve_projects_dir()
        view = _cw.audit_view(state_dir=state_dir)
        undelivered = view.get("undelivered") if isinstance(view, dict) else None
        return undelivered if isinstance(undelivered, list) else []
    except Exception:
        return []


def _q1(query, key: str, default: str = "") -> str:
    """First value of a ``parse_qs`` query key, or ``default``."""
    values = (query or {}).get(key) or []
    return str(values[0]) if values else default


def _queue_prefix_ok(parts) -> bool:
    """True for the shared ``api/sessions/<id>/queue`` prefix (parts[3] == 'queue')."""
    return (
        len(parts) >= 4
        and str(parts[0]) == "api"
        and str(parts[1]) == "sessions"
        and str(parts[3]) == "queue"
    )


def _thread_id(parts) -> str:
    """URL-decoded thread id at parts[2] (``_route`` hands back raw parts)."""
    return urllib.parse.unquote(str(parts[2]))


def _read_body(handler) -> dict:
    """Read an optional JSON object body. Empty body -> ``{}``.

    Raises ``ValueError`` / ``UnicodeDecodeError`` on a missing, oversized,
    non-JSON or non-object body (the caller maps these to 400).
    """
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        return {}
    return handler._read_json_body(max_bytes=_BODY_MAX_BYTES)


def _demo_refusal(handler, srv) -> bool:
    """Drain the body and send the demo-mode 403 when demo mode is active."""
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "error": "Queue mutations are disabled in demo mode",
            "code": "demo_mode",
        })
        return True
    return False


def _send_store_error(handler, exc: Exception) -> None:
    if isinstance(exc, _queue_triage.QueueConflictError):
        handler._json(409, {"ok": False, "error": str(exc), "code": "conflict"})
    elif isinstance(exc, LookupError):
        handler._json(404, {"ok": False, "error": str(exc), "code": "not_found"})
    else:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_request"})


# --------------------------------------------------------------------------
# GET /api/sessions/<thread_id>/queue
# --------------------------------------------------------------------------


def _is_global_queue_path(parts, leaf: str) -> bool:
    """True for ``/api/queue/<leaf>`` global queue maintenance routes."""
    return (
        len(parts) == 3
        and str(parts[0]) == "api"
        and str(parts[1]) == "queue"
        and str(parts[2]) == leaf
    )


def handle_get_queue_triage(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Peek a thread's composer + callback (+ optional outbox) queues, or audit orphans.

    Read-only and demo-safe. ``include_outbox=1`` merges the durable outbox
    records (wp-d62) as ``ob_*`` triage items into the ordered listing.
    """
    if _is_global_queue_path(parts, "audit"):
        caller = handler._require_authenticated_caller()
        if caller is None:
            return True
        raw_stale = _q1(query, "stale_age_sec", "")
        kwargs = {"srv": srv}
        if raw_stale:
            try:
                kwargs["stale_age_sec"] = float(raw_stale)
            except (TypeError, ValueError):
                handler._json(400, {"ok": False, "error": "stale_age_sec must be a number", "code": "invalid_request"})
                return True
        handler._json(200, _queue_triage.audit_orphaned_items(**kwargs))
        return True
    if not (_queue_prefix_ok(parts) and len(parts) == 4):
        return False
    thread_id = _thread_id(parts)
    include_deferred = _q1(query, "include_deferred", "1") != "0"
    include_claimed = _q1(query, "include_claimed", "0") == "1"
    include_outbox = _q1(query, "include_outbox", "0") == "1"
    include_stale_outbox = _q1(query, "include_stale", "0") == "1"
    caller = handler._require_authenticated_caller()
    if caller is None:
        return True
    outbox_records = _fetch_outbox_records() if include_outbox else None
    try:
        result = _queue_triage.peek_queue(
            thread_id,
            srv=srv,
            include_deferred=include_deferred,
            include_claimed=include_claimed,
            include_outbox=include_outbox,
            include_stale_outbox=include_stale_outbox,
            outbox_records=outbox_records,
        )
    except (ValueError, LookupError) as exc:
        _send_store_error(handler, exc)
        return True
    handler._json(200, result)
    return True


# --------------------------------------------------------------------------
# POST /api/sessions/<thread_id>/queue[/batch-claim|/<item_id>/defer]
# --------------------------------------------------------------------------


def handle_post_queue_triage(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Enqueue a message, claim/transfer/drain/confirm, defer/undefer, or reconcile orphans."""
    if _is_global_queue_path(parts, "reconcile"):
        action = "reconcile"
    elif _queue_prefix_ok(parts) and len(parts) == 4:
        action = "enqueue"
    elif _queue_prefix_ok(parts) and len(parts) == 5 and str(parts[4]) == "batch-claim":
        action = "batch-claim"
    elif _queue_prefix_ok(parts) and len(parts) == 5 and str(parts[4]) == "transfer":
        action = "transfer"
    elif _queue_prefix_ok(parts) and len(parts) == 5 and str(parts[4]) == "drain":
        action = "drain"
    elif _queue_prefix_ok(parts) and len(parts) == 5 and str(parts[4]) == "reorder":
        action = "reorder"
    elif _queue_prefix_ok(parts) and len(parts) == 6 and str(parts[5]) == "defer":
        action = "defer"
    elif _queue_prefix_ok(parts) and len(parts) == 6 and str(parts[5]) == "confirm":
        action = "confirm"
    elif _queue_prefix_ok(parts) and len(parts) == 6 and str(parts[5]) == "send-now":
        return _queue_interrupt.handle_post_queue_send_now(
            handler,
            str(parts[2]),
            urllib.parse.unquote(str(parts[4])),
            None,
            srv=srv,
            outbox_records=_fetch_outbox_records(),
        )
    else:
        return False

    if _demo_refusal(handler, srv):
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True

    try:
        content_length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        content_length = 0
    try:
        body = _read_body(handler)
    except (ValueError, UnicodeDecodeError):
        if content_length > 200_000:
            try:
                handler._drain_unread_body(max_bytes=200_000)
            except Exception:
                pass
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
        return True
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object", "code": "invalid_body"})
        return True

    thread_id = "" if action == "reconcile" else _thread_id(parts)
    try:
        if action == "reconcile":
            raw_dry = body.get("dry_run", True)
            reconcile_kw = {"srv": srv, "dry_run": bool(raw_dry)}
            if body.get("stale_age_sec") is not None:
                reconcile_kw["stale_age_sec"] = float(body.get("stale_age_sec"))
            payload = _queue_triage.reconcile_orphaned_items(**reconcile_kw)
        elif action == "enqueue":
            item = _queue_triage.enqueue_message(
                thread_id,
                body.get("text"),
                sender=body.get("sender", "human"),
                priority=body.get("priority", "normal"),
                metadata=body.get("metadata"),
                delivery_mode=body.get("delivery_mode"),
            )
            payload = {"ok": True, "thread_id": thread_id, "item": item}
        elif action == "batch-claim":
            payload = _queue_triage.batch_claim(
                thread_id,
                item_ids=body.get("item_ids"),
                max_items=body.get("max_items", _queue_triage.DEFAULT_BATCH_CLAIM),
                include_callbacks=bool(body.get("include_callbacks", False)),
                srv=srv,
            )
        elif action == "transfer":
            payload = _queue_triage.transfer_thread_queue(
                thread_id,
                body.get("target_thread_id"),
                item_id=body.get("item_id"),
            )
        elif action == "drain":
            payload = _composer_queue_drain.drain_thread_composer_queue(thread_id, srv=srv)
        elif action == "reorder":
            payload = _queue_triage.reorder_queue(
                thread_id,
                body.get("item_ids"),
                resume_ids=body.get("resume_ids"),
                hold_ids=body.get("hold_ids"),
                srv=srv,
                outbox_records=_fetch_outbox_records(),
            )
        elif action == "confirm":
            item_id = urllib.parse.unquote(str(parts[4]))
            payload = _queue_triage.confirm_delivered(
                thread_id,
                item_id,
                turn_seq=body.get("turn_seq"),
            )
        else:  # defer / undefer
            item_id = urllib.parse.unquote(str(parts[4]))
            payload = _queue_triage.defer_item(
                thread_id,
                item_id,
                reason=body.get("reason", ""),
                defer_seconds=body.get("defer_seconds"),
                defer_until=body.get("defer_until"),
                undefer=bool(body.get("undefer", False)),
                srv=srv,
            )
    except (LookupError, ValueError, _queue_triage.QueueConflictError) as exc:
        _send_store_error(handler, exc)
        return True

    handler._json(200, payload)
    return True


# --------------------------------------------------------------------------
# PATCH /api/sessions/<thread_id>/queue/<item_id>
# --------------------------------------------------------------------------


def handle_patch_queue_triage(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Edit a queued composer item's prompt text and/or Send Now / Send Later mode."""
    if not (_queue_prefix_ok(parts) and len(parts) == 5):
        return False

    if _demo_refusal(handler, srv):
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True

    try:
        content_length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        content_length = 0
    try:
        body = _read_body(handler)
    except (ValueError, UnicodeDecodeError):
        if content_length > _BODY_MAX_BYTES:
            try:
                handler._drain_unread_body(max_bytes=_BODY_MAX_BYTES)
            except Exception:
                pass
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
        return True
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object", "code": "invalid_body"})
        return True

    thread_id = _thread_id(parts)
    item_id = urllib.parse.unquote(str(parts[4]))
    prompt = body.get("prompt") if body.get("prompt") is not None else body.get("text")
    try:
        payload = _queue_triage.update_item(
            thread_id,
            item_id,
            prompt=prompt,
            delivery_mode=body.get("delivery_mode"),
            defer_seconds=body.get("defer_seconds"),
        )
    except (LookupError, ValueError, _queue_triage.QueueConflictError) as exc:
        _send_store_error(handler, exc)
        return True

    handler._json(200, payload)
    return True


# --------------------------------------------------------------------------
# DELETE /api/sessions/<thread_id>/queue/<item_id>
# --------------------------------------------------------------------------


def handle_delete_queue_triage(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Cancel (remove) one queued composer item or callback."""
    if not (_queue_prefix_ok(parts) and len(parts) == 5):
        return False
    thread_id = _thread_id(parts)
    item_id = urllib.parse.unquote(str(parts[4]))

    if _demo_refusal(handler, srv):
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True

    try:
        result = _queue_triage.cancel_item(thread_id, item_id, srv=srv)
    except (LookupError, ValueError) as exc:
        _send_store_error(handler, exc)
        return True
    handler._json(200, result)
    return True