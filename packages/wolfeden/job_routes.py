"""HTTP/SSE route adapter for the Core job runner (wp-4y0.75).

Thin bool-delegating layer, same shape as ``channels_routes`` / ``hue_alerts_routes``:
each entry point returns ``True`` when it served the request and ``False`` for every
unrelated path, and never touches ``server`` internals beyond the handler's own
``_json`` / SSE helpers.

Wiring (in ``server.py``, thin delegations only)
-----------------------------------------------
``_route_get``::

    if _job_routes.handle_get_jobs(self, path, query, runner=_job_runner.get_default_job_runner()):
        return

``_route_post`` (after reading the JSON body)::

    if _job_routes.handle_post_jobs(self, path, post_body):
        return

Routes
------
=== ========================================================== =================
GET ``/api/jobs``                                             job list + counts
GET ``/api/jobs/stream``                                      all-events SSE
GET ``/api/jobs/<job_id>``                                    one job
GET ``/api/jobs/<job_id>/stream``                             one job's SSE
POST ``/api/jobs``                                            enqueue
POST ``/api/jobs/<job_id>/cancel``                            cancel
POST ``/api/jobs/<job_id>/retry``                             requeue
=== ========================================================== =================

SSE query flags: ``once=1`` sends the snapshot and closes; ``until_done=1`` (single
job only) closes after the job reaches a terminal status. Without them the stream
runs until the client disconnects or the runner stops.
"""
from __future__ import annotations

import json
import queue
import time
from typing import Any

import job_runner as _job_runner

__all__ = [
    "handle_get_jobs",
    "handle_post_jobs",
    "JOBS_SCHEMA",
]

#: Version tag every jobs payload carries.
JOBS_SCHEMA = "wolfeden-jobs.v1"

_SSE_CONTENT_TYPE = "text/event-stream; charset=utf-8"
_SSE_CACHE_CONTROL = "no-cache, no-store"
_SSE_KEEPALIVE_S = 15.0
_SSE_POLL_S = 1.0
_MAX_BODY_BYTES = 512 * 1024
_TERMINAL_AFTER_EVENT = frozenset(
    ("job.succeeded", "job.failed", "job.cancelled", "job.dead_letter")
)


# --- small helpers ------------------------------------------------------------


def _parts_for(path: str, parts: Any = None) -> list[str]:
    if isinstance(parts, (list, tuple)) and parts:
        return [str(p) for p in parts if str(p)]
    return [seg for seg in str(path or "").split("/") if seg]


def _q1(query: Any, key: str, default: str = "") -> str:
    """First value of a ``parse_qs``-style dict (also accepts flat scalars)."""
    if not isinstance(query, dict):
        return default
    raw = query.get(key)
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    if raw is None:
        return default
    return str(raw).strip()


def _qflag(query: Any, key: str) -> bool:
    return _q1(query, key).lower() in {"1", "true", "yes", "on"}


def _qint(query: Any, key: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = _q1(query, key)
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _job_runner.JobBadRequest(
            "invalid_%s" % key, "%s must be an integer" % key
        ) from None
    if value < minimum or value > maximum:
        raise _job_runner.JobBadRequest(
            "invalid_%s" % key, "%s must be between %d and %d" % (key, minimum, maximum)
        )
    return value


def _resolve_runner(runner: Any) -> _job_runner.JobRunner:
    if runner is not None:
        return runner
    return _job_runner.get_default_job_runner()


def _authenticate(handler: Any, *, drain_body: bool = False) -> dict[str, Any] | None:
    """Authenticated caller, or ``None`` when the handler already answered.

    Fails closed: a handler without the auth gate cannot serve these routes.
    """
    gate = getattr(handler, "_require_authenticated_caller", None)
    if not callable(gate):
        send = getattr(handler, "_json", None)
        if callable(send):
            send(500, {
                "ok": False,
                "error": "this handler cannot authorise job routes",
                "code": "auth_gate_unavailable",
            })
        return None
    return gate(drain_body=drain_body)


def _send_job_error(handler: Any, exc: BaseException) -> None:
    if isinstance(exc, _job_runner.JobError):
        handler._json(exc.status, {"ok": False, **exc.to_body()})
        return
    # Unexpected exceptions never reach the client verbatim: their strings can
    # embed paths, SQL or credentials from the failure site.
    handler._json(500, {
        "ok": False,
        "error": "internal job error",
        "code": "job_error",
    })


def _frame(event_name: str, payload: Any) -> bytes:
    return ("event: %s\ndata: %s\n\n" % (event_name, json.dumps(payload, ensure_ascii=False))).encode(
        "utf-8"
    )


def _enter_sse(handler: Any) -> bool:
    """Reserve the server's SSE slot when it has one (capacity + socket timeout)."""
    enter = getattr(handler, "_enter_sse_connection", None)
    if not callable(enter):
        return True
    if enter():
        return True
    exceeded = getattr(handler, "_send_sse_capacity_exceeded", None)
    if callable(exceeded):
        exceeded()
    else:
        send = getattr(handler, "_json", None)
        if callable(send):
            send(503, {"ok": False, "error": "too many concurrent event streams", "code": "sse_capacity"})
    return False


def _leave_sse(handler: Any) -> None:
    leave = getattr(handler, "_leave_sse_connection", None)
    if callable(leave):
        try:
            leave()
        except Exception:
            pass


def _begin_sse(handler: Any) -> bool:
    if not _enter_sse(handler):
        return False
    handler.send_response(200)
    handler.send_header("Content-Type", _SSE_CONTENT_TYPE)
    handler.send_header("Cache-Control", _SSE_CACHE_CONTROL)
    handler.send_header("Connection", "keep-alive")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    # send_header("Connection", "keep-alive") flips close_connection back to
    # False; force it so the socket really closes when the stream ends.
    handler.close_connection = True
    return _write(handler, b"retry: 250\n\n")


def _write(handler: Any, chunk: bytes) -> bool:
    """Write one chunk; ``False`` means the client is gone."""
    try:
        handler.wfile.write(chunk)
        handler.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return False


def _read_body(handler: Any, body: Any) -> dict[str, Any] | None:
    """Parsed JSON body, or ``None`` when the caller supplied an unusable one."""
    if isinstance(body, dict):
        return body
    reader = getattr(handler, "_read_json_body", None)
    if not callable(reader):
        return {}
    try:
        parsed = reader(max_bytes=_MAX_BODY_BYTES)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


# --- GET -----------------------------------------------------------------------


def handle_get_jobs(
    handler: Any,
    path: str,
    query: Any = None,
    *,
    runner: Any = None,
    parts: Any = None,
    srv: Any = None,
) -> bool:
    """Serve ``GET /api/jobs`` and its ``/<job_id>`` and ``/stream`` variants."""
    segs = _parts_for(path, parts)
    if len(segs) < 2 or segs[0] != "api" or segs[1] != "jobs":
        return False
    if _authenticate(handler) is None:
        return True

    jr = _resolve_runner(runner)
    try:
        if len(segs) == 2:
            _list_jobs(handler, jr, query)
            return True
        if len(segs) == 3 and segs[2] == "stream":
            _stream_jobs(handler, jr, None, query)
            return True
        if len(segs) == 3:
            _get_one_job(handler, jr, segs[2])
            return True
        if len(segs) == 4 and segs[3] == "stream":
            _stream_jobs(handler, jr, segs[2], query)
            return True
    except _job_runner.JobError as exc:
        _send_job_error(handler, exc)
        return True
    except Exception as exc:  # pragma: no cover - defensive
        _send_job_error(handler, exc)
        return True
    handler._json(404, {"ok": False, "error": "unknown route: %s" % path, "code": "not_found"})
    return True


def _list_jobs(handler: Any, jr: "_job_runner.JobRunner", query: Any) -> None:
    listing = jr.list_jobs(
        status=_q1(query, "status") or None,
        lane=_q1(query, "lane") or None,
        kind=_q1(query, "kind") or None,
        limit=_qint(query, "limit", 50, minimum=1, maximum=500),
        offset=_qint(query, "offset", 0, minimum=0, maximum=10_000_000),
    )
    handler._json(200, {
        "ok": True,
        "schema": JOBS_SCHEMA,
        **listing,
    })


def _get_one_job(handler: Any, jr: "_job_runner.JobRunner", job_id: str) -> None:
    handler._json(200, {"ok": True, "schema": JOBS_SCHEMA, "job": jr.get_job(job_id)})


def _snapshot_payload(jr: "_job_runner.JobRunner", job_id: str | None) -> dict[str, Any]:
    if job_id:
        return {"schema": JOBS_SCHEMA, "scope": "job", "job": jr.get_job(job_id)}
    listing = jr.list_jobs(limit=100)
    return {
        "schema": JOBS_SCHEMA,
        "scope": "all",
        "jobs": listing["jobs"],
        "total": listing["total"],
        "counts": listing["counts"],
        "lane_limits": listing["lane_limits"],
    }


def _stream_jobs(
    handler: Any,
    jr: "_job_runner.JobRunner",
    job_id: str | None,
    query: Any,
) -> None:
    """Snapshot first, then live frames until disconnect, ``once``, or terminal."""
    once = _qflag(query, "once")
    until_done = bool(job_id) and _qflag(query, "until_done")

    # Build the snapshot before any SSE header goes out: a well-formed but
    # missing job id must answer a clean 404 JSON, not a 200 text/event-stream
    # that later tries to squeeze an error body into an already-started stream.
    # (get_job validates the id shape too, so a malformed id stays a 400.)
    snapshot = _snapshot_payload(jr, job_id)

    # subscribe() validates the job id, so a malformed id answers 400 before any
    # SSE header is written.
    sub_id, q = jr.subscribe(job_id=job_id)
    try:
        if not _begin_sse(handler):
            return
        if not _write(handler, _frame("snapshot", snapshot)):
            return
        if once:
            return
        if until_done:
            current = jr.get_job(job_id) if job_id else None
            if current is not None and str(current.get("status")) in _job_runner.TERMINAL_JOB_STATUSES:
                _write(handler, _frame("done", {"schema": JOBS_SCHEMA, "job": current}))
                return

        last_ping = time.monotonic()
        while not jr.is_stopped:
            try:
                item = q.get(timeout=_SSE_POLL_S)
            except queue.Empty:
                if time.monotonic() - last_ping >= _SSE_KEEPALIVE_S:
                    if not _write(handler, b": keepalive\n\n"):
                        break
                    last_ping = time.monotonic()
                continue
            if item is None:  # unsubscribe sentinel: runner stopped or client dropped
                break
            event_name = str(item.get("type") or "job")
            if not _write(handler, _frame(event_name, item)):
                break
            last_ping = time.monotonic()
            if until_done and event_name in _TERMINAL_AFTER_EVENT:
                _write(handler, _frame("done", {"schema": JOBS_SCHEMA, "job": item.get("job")}))
                break
    finally:
        jr.unsubscribe(sub_id)
        _leave_sse(handler)


# --- POST ----------------------------------------------------------------------


def handle_post_jobs(
    handler: Any,
    path: str,
    body: Any = None,
    *,
    runner: Any = None,
    parts: Any = None,
    srv: Any = None,
) -> bool:
    """Serve ``POST /api/jobs`` and its ``/cancel`` and ``/retry`` mutations."""
    segs = _parts_for(path, parts)
    if len(segs) < 2 or segs[0] != "api" or segs[1] != "jobs":
        return False

    if _authenticate(handler) is None:
        return True
    payload = _read_body(handler, body)
    if payload is None:
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_json"})
        return True

    jr = _resolve_runner(runner)
    try:
        if len(segs) == 2:
            handler._json(201, {"ok": True, "schema": JOBS_SCHEMA, "job": _enqueue(jr, payload)})
            return True
        if len(segs) == 4 and segs[3] == "cancel":
            handler._json(200, {"ok": True, "schema": JOBS_SCHEMA, "job": jr.cancel_job(segs[2])})
            return True
        if len(segs) == 4 and segs[3] == "retry":
            handler._json(200, {"ok": True, "schema": JOBS_SCHEMA, "job": jr.retry_job(segs[2])})
            return True
    except _job_runner.JobError as exc:
        _send_job_error(handler, exc)
        return True
    except Exception as exc:  # pragma: no cover - defensive
        _send_job_error(handler, exc)
        return True
    handler._json(404, {"ok": False, "error": "unknown route: %s" % path, "code": "not_found"})
    return True


def _enqueue(jr: "_job_runner.JobRunner", body: dict[str, Any]) -> dict[str, Any]:
    return jr.enqueue(
        body.get("kind"),
        body.get("payload"),
        lane=body.get("lane"),
        priority=body.get("priority", 100),
        max_retries=body.get("max_retries", 3),
        backoff_base_s=body.get("backoff_base_s", 0.5),
        backoff_max_s=body.get("backoff_max_s", 60.0),
        timeout_s=body.get("timeout_s", 300.0),
        idempotency_key=body.get("idempotency_key"),
        owner_kind=body.get("owner_kind", "core"),
        plugin_id=body.get("plugin_id"),
    )