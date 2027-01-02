"""HTTP, SSE, and RFC 6455 WebSocket route adapter for the Core browser runtime (wp-3xg.1).

Thin bool-delegating layer matching ``job_routes.py`` and ``queue_triage_routes.py``:
every entry point returns ``True`` when it served the request and ``False`` for
unrelated paths. Never imports ``server`` directly -- the handler and ``srv`` module
are passed in by the caller.

Endpoints
---------
GET    ``/api/browser/profiles``                  list profiles (Human / Den Lead / Alpha)
POST   ``/api/browser/profiles``                  create profile (Human only, Tier-3)
DELETE ``/api/browser/profiles/<id>``             delete profile (Human only, Tier-3, confirm_name)
GET    ``/api/browser/sessions``                  list sessions (scoped for Project Alpha)
POST   ``/api/browser/sessions``                  start session (Human / Den Lead / Alpha)
GET    ``/api/browser/sessions/<id>``             get session (Human / Den Lead / owner Alpha)
GET    ``/api/browser/sessions/<id>/frame``       latest JPEG frame JSON or 204 (Human only)
GET    ``/api/browser/sessions/<id>/stream``      RFC 6455 WebSocket or SSE stream (Human only)
POST   ``/api/browser/sessions/<id>/input``       forward human input event (Human only)
POST   ``/api/browser/sessions/<id>/action``      execute agent/human action (Owner Alpha / Den Lead / Human)
POST   ``/api/browser/sessions/<id>/takeover``    request human takeover (Human / Alpha / Den Lead)
POST   ``/api/browser/sessions/<id>/resume``      resume agent control (Human only, Tier-3)
POST   ``/api/browser/sessions/<id>/popout``      toggle popout visibility (Human only, Tier-3)
POST   ``/api/browser/sessions/<id>/cancel``      cancel/stop session (Human / Owner Alpha / Den Lead)
GET    ``/api/browser/sessions/<id>/audit``       read session audit trail (Human / Den Lead / Owner Alpha)
"""
from __future__ import annotations

import base64
import hashlib
import json
import queue
import select
import struct
import time
import urllib.parse
from typing import Any, Callable

__all__ = [
    "BROWSER_SCHEMA",
    "WS_MAGIC_GUID",
    "compute_ws_accept_key",
    "encode_ws_frame",
    "decode_ws_frame",
    "format_sse_event",
    "handle_get_browser",
    "handle_post_browser",
    "handle_delete_browser",
]

BROWSER_SCHEMA = "wolfeden-browser.v1"
WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_SSE_CONTENT_TYPE = "text/event-stream; charset=utf-8"
_SSE_CACHE_CONTROL = "no-cache, no-store"
_SSE_KEEPALIVE_S = 15.0
_SSE_POLL_S = 1.0
_WS_POLL_S = 0.05
_MAX_BODY_BYTES = 512 * 1024
_MAX_WS_FRAME_BYTES = 4 * 1024 * 1024

_KNOWN_BROWSER_ERROR_NAMES = frozenset({
    "BrowserError",
    "BrowserValidationError",
    "BrowserPermissionError",
    "BrowserNotFoundError",
    "BrowserConflictError",
})
_READ_SESSION_TIERS = frozenset({"human", "den_lead", "alpha"})
_PUP_TIERS = frozenset({"pup", "worker", "reviewer"})


# --- small helpers ------------------------------------------------------------


def _parts_for(path: str, parts: Any = None) -> list[str]:
    if isinstance(parts, (list, tuple)) and parts:
        return [urllib.parse.unquote(str(p)) for p in parts if str(p)]
    return [urllib.parse.unquote(seg) for seg in str(path or "").split("/") if seg]


def _q1(query: Any, key: str, default: str = "") -> str:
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


def _qint(query: Any, key: str, default: int, *, minimum: int, maximum: int) -> int | None:
    raw = _q1(query, key)
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value < minimum or value > maximum:
        return None
    return value


def _get_header(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    target = name.lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k or "").strip().lower() == target:
                return str(v or "").strip()
        return ""
    try:
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
    except (AttributeError, TypeError):
        pass
    try:
        items = headers.items()
    except (AttributeError, TypeError):
        return ""
    for k, v in items:
        if str(k or "").strip().lower() == target:
            return str(v or "").strip()
    return ""


def _load_broker_module() -> Any | None:
    try:
        import browser_broker as _bb
        return _bb
    except ImportError:
        return None


def _resolve_broker(broker: Any) -> Any:
    if broker is not None:
        return broker
    bb = _load_broker_module()
    if bb is None:
        raise RuntimeError("browser_broker module is not available")
    return bb.get_default_broker()


def _send_json_error(handler: Any, status: int, code: str, message: str) -> None:
    handler._json(status, {"ok": False, "error": code, "message": message})


def _send_browser_error(handler: Any, exc: BaseException) -> None:
    bb = _load_broker_module()
    if bb is not None:
        err_cls = getattr(bb, "BrowserError", None)
        if isinstance(err_cls, type) and isinstance(exc, err_cls):
            status = int(getattr(exc, "status", 400))
            code = str(getattr(exc, "code", "browser_error"))
            _send_json_error(handler, status, code, str(exc))
            return
    # Allow duck-typed Browser*Error subclasses from hermetic fakes when
    # browser_broker is unavailable or overridden in tests.
    if (
        isinstance(exc, RuntimeError)
        and type(exc).__name__ in _KNOWN_BROWSER_ERROR_NAMES
        and isinstance(getattr(exc, "status", None), int)
        and 400 <= exc.status < 600
        and isinstance(getattr(exc, "code", None), str)
        and exc.code
    ):
        _send_json_error(handler, exc.status, exc.code, str(exc))
        return
    _send_json_error(handler, 500, "browser_error", "internal browser error")


def _demo_refusal(handler: Any, srv: Any) -> bool:
    if getattr(srv, "DEMO_MODE", False):
        drain = getattr(handler, "_drain_unread_body", None)
        if callable(drain):
            drain()
        _send_json_error(handler, 403, "demo_mode", "Browser mutations are disabled in demo mode")
        return True
    return False


def _read_body(handler: Any, body: Any, *, optional: bool = False) -> dict[str, Any] | None:
    if isinstance(body, dict):
        return body
    headers = getattr(handler, "headers", None)
    raw_len = _get_header(headers, "Content-Length")
    if optional:
        try:
            length = int(raw_len or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
    reader = getattr(handler, "_read_json_body", None)
    if not callable(reader):
        return {}
    try:
        parsed = reader(max_bytes=_MAX_BODY_BYTES)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _wrap_obj(result: Any, key: str) -> dict[str, Any]:
    if isinstance(result, dict):
        if key in result:
            return {"ok": True, **result}
        return {"ok": True, key: result}
    return {"ok": True, key: result}


def _merge_dict_ok(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        out = {"ok": True}
        out.update(result)
        return out
    return {"ok": True, "result": result}


# --- auth & scope enforcement -------------------------------------------------


def _authenticate(handler: Any, srv: Any, *, drain_body: bool = False) -> dict[str, Any] | None:
    """Resolve and validate the caller, failing closed if no auth gate exists."""
    gate = getattr(handler, "_require_authenticated_caller", None)
    if callable(gate):
        caller = gate(drain_body=drain_body)
        if caller is None:
            return None
        return _normalize_caller(caller)

    resolver = getattr(handler, "_resolve_caller", None)
    raw_caller = None
    if callable(resolver):
        raw_caller = resolver()
    elif srv is not None and callable(getattr(srv, "_resolve_caller_from_headers", None)):
        raw_caller = srv._resolve_caller_from_headers(getattr(handler, "headers", None))
    else:
        _send_json_error(handler, 500, "auth_gate_unavailable", "this handler cannot authorise browser routes")
        return None

    if not isinstance(raw_caller, dict):
        _send_json_error(handler, 401, "human_auth_required", "Authentication required")
        return None
    kind = str(raw_caller.get("kind") or "").strip().lower()
    if kind == "invalid_token":
        if drain_body and callable(getattr(handler, "_drain_unread_body", None)):
            handler._drain_unread_body()
        _send_json_error(handler, 401, "invalid_thread_token", "Invalid authentication token")
        return None
    if not raw_caller.get("authenticated"):
        if drain_body and callable(getattr(handler, "_drain_unread_body", None)):
            handler._drain_unread_body()
        _send_json_error(
            handler,
            401,
            "human_auth_required",
            "Human session token or authenticated agent Bearer token required",
        )
        return None
    return _normalize_caller(raw_caller)


def _normalize_caller(caller: dict[str, Any]) -> dict[str, Any]:
    kind = str(caller.get("kind") or "").strip().lower()
    is_human = kind == "human"
    tier = "human" if is_human else str(caller.get("tier") or "pup").strip().lower()
    return {
        "kind": kind,
        "is_human": is_human,
        "tier": tier,
        "handle": str(caller.get("alpha_handle") or caller.get("handle") or "").strip(),
        "thread_id": str(caller.get("thread_id") or "").strip(),
        "project_id": str(caller.get("project_id") or "").strip(),
    }


def _require_human(handler: Any, caller: dict[str, Any], message: str = "Restricted to Human owner (Tier-3)") -> bool:
    if caller["is_human"]:
        return True
    _send_json_error(handler, 403, "human_only", message)
    return False


def _require_alpha_or_above(handler: Any, caller: dict[str, Any], message: str) -> bool:
    if caller["tier"] in _READ_SESSION_TIERS:
        return True
    if caller["tier"] in _PUP_TIERS:
        _send_json_error(handler, 403, "pup_forbidden", message)
        return False
    _send_json_error(handler, 403, "forbidden", message)
    return False


def _require_session_access(handler: Any, caller: dict[str, Any], broker: Any, session_id: str) -> dict[str, Any] | None:
    if not _require_alpha_or_above(handler, caller, "Pups may not access browser sessions"):
        return None
    session = broker.get_session(session_id)
    if caller["tier"] == "alpha" and caller["project_id"]:
        sess_pid = str((session or {}).get("project_id") or "").strip()
        if sess_pid and sess_pid != caller["project_id"]:
            _send_json_error(handler, 403, "project_scope_violation", "Session belongs to another project")
            return None
    return session


# --- origin & RFC 6455 WebSocket helpers --------------------------------------


def _default_port_for_scheme(scheme: str) -> int | None:
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


def _parse_host_port(netloc: str, default_port: int | None) -> tuple[str, int | None] | None:
    raw = str(netloc or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    parsed = urllib.parse.urlsplit("//" + raw)
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return host, (port if port is not None else default_port)


def _is_same_origin(headers: Any) -> bool:
    """Reject cross-origin WebSocket upgrades when an Origin header is supplied."""
    origin = _get_header(headers, "Origin")
    if not origin:
        return True
    parsed = urllib.parse.urlsplit(origin)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return False
    origin_hp = _parse_host_port(parsed.netloc, _default_port_for_scheme(scheme))
    host_hdr = _get_header(headers, "Host")
    if not host_hdr or origin_hp is None:
        return False
    host_hp = _parse_host_port(host_hdr, _default_port_for_scheme(scheme))
    if host_hp is None:
        return False
    return origin_hp == host_hp


def compute_ws_accept_key(sec_websocket_key: str) -> str:
    """Compute the RFC 6455 ``Sec-WebSocket-Accept`` header value."""
    digest = hashlib.sha1((sec_websocket_key.strip() + WS_MAGIC_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_frame(payload: bytes, *, opcode: int = 0x1) -> bytes:
    """Encode one unmasked server-to-client RFC 6455 WebSocket frame."""
    length = len(payload)
    first = 0x80 | (opcode & 0x0F)
    if length < 126:
        header = struct.pack("!BB", first, length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", first, 126, length)
    else:
        header = struct.pack("!BBQ", first, 127, length)
    return header + payload


def decode_ws_frame(read_exact: Callable[[int], bytes | None], *, max_bytes: int = _MAX_WS_FRAME_BYTES) -> tuple[int, bytes] | None:
    """Decode one RFC 6455 frame using ``read_exact(n)``; returns ``(opcode, payload)`` or ``None``."""
    head = read_exact(2)
    if not head or len(head) < 2:
        return None
    b0, b1 = head[0], head[1]
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        ext = read_exact(2)
        if not ext or len(ext) < 2:
            return None
        (length,) = struct.unpack("!H", ext)
    elif length == 127:
        ext = read_exact(8)
        if not ext or len(ext) < 8:
            return None
        (length,) = struct.unpack("!Q", ext)
    if length > max_bytes:
        raise ValueError("WebSocket frame exceeds maximum size")
    mask_key = b""
    if masked:
        mask_key = read_exact(4) or b""
        if len(mask_key) < 4:
            return None
    data = read_exact(length) if length else b""
    if data is None or len(data) < length:
        return None
    if masked and data:
        data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
    return opcode, data


def format_sse_event(event_name: str, payload: Any) -> bytes:
    """Serialize one Server-Sent Event frame."""
    return ("event: %s\ndata: %s\n\n" % (event_name, json.dumps(payload, ensure_ascii=False))).encode("utf-8")


# --- SSE & WS streaming -------------------------------------------------------


def _enter_sse(handler: Any) -> bool:
    enter = getattr(handler, "_enter_sse_connection", None)
    if not callable(enter):
        return True
    if enter():
        return True
    exceeded = getattr(handler, "_send_sse_capacity_exceeded", None)
    if callable(exceeded):
        exceeded()
    else:
        _send_json_error(handler, 503, "sse_capacity", "too many concurrent event streams")
    return False


def _leave_sse(handler: Any) -> None:
    leave = getattr(handler, "_leave_sse_connection", None)
    if callable(leave):
        try:
            leave()
        except Exception:
            pass


def _write_bytes(handler: Any, chunk: bytes) -> bool:
    try:
        handler.wfile.write(chunk)
        handler.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return False


def _classify_stream_event(item: Any) -> tuple[str, Any]:
    if isinstance(item, dict):
        etype = str(item.get("type") or "").strip().lower()
        if etype in ("frame", "state"):
            return etype, item
        if "data_b64" in item:
            return "frame", item
        return "state", item
    return "state", {"value": item}


def _stream_sse(handler: Any, broker: Any, session_id: str, session: dict[str, Any], query: Any) -> None:
    once = _qflag(query, "once")
    q = broker.subscribe_stream(session_id)
    try:
        if not _enter_sse(handler):
            return
        handler.send_response(200)
        handler.send_header("Content-Type", _SSE_CONTENT_TYPE)
        handler.send_header("Cache-Control", _SSE_CACHE_CONTROL)
        handler.send_header("Connection", "keep-alive")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        handler.close_connection = True
        if not _write_bytes(handler, b"retry: 250\n\n"):
            return
        if not _write_bytes(handler, format_sse_event("state", {"type": "state", "session": session})):
            return
        latest = broker.get_latest_frame(session_id)
        if latest is not None:
            if not _write_bytes(handler, format_sse_event("frame", {"type": "frame", **latest})):
                return
        if once:
            return

        last_ping = time.monotonic()
        while True:
            try:
                item = q.get(timeout=_SSE_POLL_S)
            except queue.Empty:
                if time.monotonic() - last_ping >= _SSE_KEEPALIVE_S:
                    if not _write_bytes(handler, b": keepalive\n\n"):
                        break
                    last_ping = time.monotonic()
                continue
            if item is None:
                break
            ev_name, payload = _classify_stream_event(item)
            if not _write_bytes(handler, format_sse_event(ev_name, payload)):
                break
            last_ping = time.monotonic()
    finally:
        broker.unsubscribe_stream(session_id, q)
        _leave_sse(handler)


def _stream_websocket(handler: Any, broker: Any, session_id: str, session: dict[str, Any]) -> None:
    headers = getattr(handler, "headers", None)
    if not _is_same_origin(headers):
        _send_json_error(handler, 403, "origin_mismatch", "Cross-origin WebSocket upgrade rejected")
        return
    sec_key = _get_header(headers, "Sec-WebSocket-Key")
    if not sec_key:
        _send_json_error(handler, 400, "missing_websocket_key", "Sec-WebSocket-Key header required")
        return

    accept_val = compute_ws_accept_key(sec_key)
    q = broker.subscribe_stream(session_id)
    try:
        handler.send_response(101, "Switching Protocols")
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Accept", accept_val)
        handler.end_headers()
        handler.close_connection = True

        def _send_json_ws(msg: dict[str, Any]) -> bool:
            raw = json.dumps(msg, ensure_ascii=False).encode("utf-8")
            return _write_bytes(handler, encode_ws_frame(raw, opcode=0x1))

        if not _send_json_ws({"type": "state", "session": session}):
            return
        latest = broker.get_latest_frame(session_id)
        if latest is not None and not _send_json_ws({"type": "frame", **latest}):
            return

        rfile = getattr(handler, "rfile", None)
        conn = getattr(handler, "connection", None)

        def _read_exact(n: int) -> bytes | None:
            if rfile is None:
                return None
            buf = bytearray()
            while len(buf) < n:
                chunk = rfile.read(n - len(buf))
                if not chunk:
                    return None
                buf.extend(chunk)
            return bytes(buf)

        def _has_readable_input() -> bool:
            if conn is None or not hasattr(conn, "fileno"):
                return False
            try:
                readable, _, _ = select.select([conn], [], [], _WS_POLL_S)
                return bool(readable)
            except (OSError, ValueError):
                return False

        while True:
            drained = False
            while True:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    break
                drained = True
                if item is None:
                    _write_bytes(handler, encode_ws_frame(b"", opcode=0x8))
                    return
                ev_name, payload = _classify_stream_event(item)
                out = dict(payload) if isinstance(payload, dict) else {"value": payload}
                out.setdefault("type", ev_name)
                if not _send_json_ws(out):
                    return

            if conn is not None and hasattr(conn, "fileno"):
                if not _has_readable_input():
                    continue
            elif not drained:
                try:
                    item = q.get(timeout=_WS_POLL_S)
                except queue.Empty:
                    continue
                if item is None:
                    _write_bytes(handler, encode_ws_frame(b"", opcode=0x8))
                    return
                ev_name, payload = _classify_stream_event(item)
                out = dict(payload) if isinstance(payload, dict) else {"value": payload}
                out.setdefault("type", ev_name)
                if not _send_json_ws(out):
                    return
                continue
            else:
                continue

            try:
                frame = decode_ws_frame(_read_exact)
            except (ValueError, OSError):
                break
            if frame is None:
                break
            opcode, data = frame
            if opcode == 0x8:  # close
                _write_bytes(handler, encode_ws_frame(b"", opcode=0x8))
                break
            if opcode == 0x9:  # ping
                if not _write_bytes(handler, encode_ws_frame(data, opcode=0xA)):
                    break
                continue
            if opcode == 0x1:  # text
                try:
                    msg = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(msg, dict) and msg.get("type") == "input":
                    event = msg.get("event") if isinstance(msg.get("event"), dict) else msg
                    try:
                        broker.forward_human_input(session_id, event, actor_tier="human")
                    except Exception:
                        pass
    finally:
        broker.unsubscribe_stream(session_id, q)


# --- GET ----------------------------------------------------------------------


def handle_get_browser(
    handler: Any,
    path: str,
    parts: Any = None,
    query: Any = None,
    *,
    broker: Any = None,
    srv: Any = None,
) -> bool:
    """Serve ``GET /api/browser/*`` routes."""
    segs = _parts_for(path, parts)
    if len(segs) < 2 or segs[0] != "api" or segs[1] != "browser":
        return False
    caller = _authenticate(handler, srv)
    if caller is None:
        return True

    try:
        br = _resolve_broker(broker)
        # GET /api/browser/profiles
        if len(segs) == 3 and segs[2] == "profiles":
            if not _require_alpha_or_above(handler, caller, "Pups may not list browser profiles"):
                return True
            profiles = list(br.list_profiles() or [])
            if caller["tier"] == "alpha" and caller["project_id"]:
                profiles = [
                    p for p in profiles
                    if not str((p or {}).get("project_id") or "").strip()
                    or str((p or {}).get("project_id") or "").strip() == caller["project_id"]
                ]
            handler._json(200, {"ok": True, "schema": BROWSER_SCHEMA, "profiles": profiles})
            return True

        # GET /api/browser/sessions
        if len(segs) == 3 and segs[2] == "sessions":
            if not _require_alpha_or_above(handler, caller, "Pups may not list browser sessions"):
                return True
            if caller["tier"] == "alpha" and caller["project_id"]:
                pid = caller["project_id"]
            else:
                pid = _q1(query, "project_id") or None
            sessions = list(br.list_sessions(project_id=pid) or [])
            handler._json(200, {"ok": True, "schema": BROWSER_SCHEMA, "sessions": sessions})
            return True

        # GET /api/browser/sessions/<id>
        if len(segs) == 4 and segs[2] == "sessions":
            session = _require_session_access(handler, caller, br, segs[3])
            if session is None:
                return True
            handler._json(200, {"ok": True, "schema": BROWSER_SCHEMA, "session": session})
            return True

        # GET /api/browser/sessions/<id>/frame
        if len(segs) == 5 and segs[2] == "sessions" and segs[4] == "frame":
            if not _require_human(handler, caller, "Browser frames are restricted to Human owner"):
                return True
            br.get_session(segs[3])
            frame = br.get_latest_frame(segs[3])
            if frame is None:
                handler.send_response(204)
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                return True
            handler._json(200, {"ok": True, "schema": BROWSER_SCHEMA, "frame": frame})
            return True

        # GET /api/browser/sessions/<id>/stream
        if len(segs) == 5 and segs[2] == "sessions" and segs[4] == "stream":
            if not _require_human(handler, caller, "Browser stream is restricted to Human owner"):
                return True
            session = br.get_session(segs[3])
            upgrade = _get_header(getattr(handler, "headers", None), "Upgrade").lower()
            if upgrade == "websocket":
                _stream_websocket(handler, br, segs[3], session)
            else:
                _stream_sse(handler, br, segs[3], session, query)
            return True

        # GET /api/browser/sessions/<id>/audit
        if len(segs) == 5 and segs[2] == "sessions" and segs[4] == "audit":
            if _require_session_access(handler, caller, br, segs[3]) is None:
                return True
            limit = _qint(query, "limit", 200, minimum=1, maximum=1000)
            if limit is None:
                _send_json_error(handler, 400, "invalid_limit", "limit must be an integer between 1 and 1000")
                return True
            entries = list(br.read_session_audit(segs[3], limit=limit) or [])
            handler._json(200, {"ok": True, "schema": BROWSER_SCHEMA, "session_id": segs[3], "entries": entries})
            return True
    except Exception as exc:
        _send_browser_error(handler, exc)
        return True

    _send_json_error(handler, 404, "not_found", "unknown route: %s" % path)
    return True


# --- POST ---------------------------------------------------------------------


def handle_post_browser(
    handler: Any,
    path: str,
    parts: Any = None,
    query: Any = None,
    body: Any = None,
    *,
    broker: Any = None,
    srv: Any = None,
) -> bool:
    """Serve ``POST /api/browser/*`` routes."""
    segs = _parts_for(path, parts)
    if len(segs) < 2 or segs[0] != "api" or segs[1] != "browser":
        return False
    if _demo_refusal(handler, srv):
        return True
    caller = _authenticate(handler, srv, drain_body=True)
    if caller is None:
        return True

    try:
        br = _resolve_broker(broker)

        # POST /api/browser/profiles (Human only, Tier-3)
        if len(segs) == 3 and segs[2] == "profiles":
            if not _require_human(handler, caller, "Creating browser profiles requires Human owner (Tier-3)"):
                drain = getattr(handler, "_drain_unread_body", None)
                if callable(drain):
                    drain()
                return True
            payload = _read_body(handler, body)
            if payload is None:
                _send_json_error(handler, 400, "invalid_json", "invalid JSON body")
                return True
            profile = br.create_profile(
                str(payload.get("label") or ""),
                project_id=str(payload.get("project_id") or ""),
                allowed_domains=payload.get("allowed_domains"),
                capability_scopes=payload.get("capability_scopes"),
                denied_scopes=payload.get("denied_scopes"),
                profile_id=payload.get("profile_id"),
            )
            handler._json(201, {"ok": True, "schema": BROWSER_SCHEMA, "profile": profile})
            return True

        # POST /api/browser/sessions (Human / Den Lead / Alpha)
        if len(segs) == 3 and segs[2] == "sessions":
            if not _require_alpha_or_above(handler, caller, "Pups may not start browser sessions"):
                drain = getattr(handler, "_drain_unread_body", None)
                if callable(drain):
                    drain()
                return True
            payload = _read_body(handler, body)
            if payload is None:
                _send_json_error(handler, 400, "invalid_json", "invalid JSON body")
                return True
            req_pid = str(payload.get("project_id") or "").strip()
            if caller["tier"] == "alpha" and caller["project_id"]:
                if req_pid and req_pid != caller["project_id"]:
                    _send_json_error(handler, 403, "project_scope_violation", "Cannot start session for another project")
                    return True
                req_pid = caller["project_id"]
            session = br.start_session(
                str(payload.get("profile_id") or ""),
                project_id=req_pid,
                initial_url=str(payload.get("initial_url") or "about:blank"),
                requested_scopes=payload.get("requested_scopes"),
                thread_id=str(payload.get("thread_id") or caller["thread_id"]),
                start_in_human_takeover=bool(payload.get("start_in_human_takeover", False)),
                actor_tier=caller["tier"],
                actor_handle=caller["handle"],
            )
            handler._json(201, {"ok": True, "schema": BROWSER_SCHEMA, "session": session})
            return True

        # POST /api/browser/sessions/<id>/<verb>
        if len(segs) == 5 and segs[2] == "sessions":
            session_id, verb = segs[3], segs[4]

            if verb == "approve":
                if not caller["is_human"]:
                    drain = getattr(handler, "_drain_unread_body", None)
                    if callable(drain):
                        drain()
                    _send_json_error(
                        handler,
                        403,
                        "tier3_autopick_forbidden",
                        "Tier-3 browser approvals require explicit human sign-off",
                    )
                    return True
                payload = _read_body(handler, body)
                if payload is None:
                    _send_json_error(handler, 400, "invalid_json", "invalid JSON body")
                    return True
                if bool(payload.get("auto_pick", False)):
                    _send_json_error(
                        handler,
                        403,
                        "tier3_autopick_forbidden",
                        "Tier-3 browser approvals cannot be auto-picked",
                    )
                    return True
                approval_id = str(payload.get("approval_id") or "")
                decision = str(payload.get("decision") or "approve")
                res = br.resolve_pending_approval(
                    session_id,
                    approval_id,
                    decision=decision,
                    actor_tier="human",
                    actor_handle=caller["handle"],
                    auto_pick=False,
                )
                handler._json(200, _wrap_obj(res, "session"))
                return True

            if verb in ("input", "resume", "popout"):
                if not _require_human(handler, caller, "Browser %s requires Human owner (Tier-3)" % verb):
                    drain = getattr(handler, "_drain_unread_body", None)
                    if callable(drain):
                        drain()
                    return True
                payload = _read_body(handler, body, optional=(verb in ("resume", "popout")))
                if payload is None:
                    _send_json_error(handler, 400, "invalid_json", "invalid JSON body")
                    return True
                if verb == "input":
                    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
                    res = br.forward_human_input(session_id, event, actor_tier="human")
                    handler._json(200, _merge_dict_ok(res))
                    return True
                if verb == "resume":
                    res = br.resume_agent(session_id, actor_tier="human", actor_handle=caller["handle"])
                    handler._json(200, _wrap_obj(res, "session"))
                    return True
                res = br.toggle_popout(session_id, visible=bool(payload.get("visible", True)), actor_tier="human")
                handler._json(200, _wrap_obj(res, "session"))
                return True

            if verb in ("action", "takeover", "cancel"):
                if _require_session_access(handler, caller, br, session_id) is None:
                    drain = getattr(handler, "_drain_unread_body", None)
                    if callable(drain):
                        drain()
                    return True
                payload = _read_body(handler, body, optional=(verb in ("takeover", "cancel")))
                if payload is None:
                    _send_json_error(handler, 400, "invalid_json", "invalid JSON body")
                    return True
                if verb == "action":
                    action = str(payload.get("action") or "")
                    params = payload.get("params") if isinstance(payload.get("params"), dict) else None
                    res = br.execute_action(
                        session_id,
                        action,
                        params,
                        actor_tier=caller["tier"],
                        actor_handle=caller["handle"],
                        thread_id=str(payload.get("thread_id") or caller["thread_id"]),
                    )
                    handler._json(200, _merge_dict_ok(res))
                    return True
                if verb == "takeover":
                    reason = str(payload.get("reason") or "human_requested")
                    res = br.request_takeover(
                        session_id,
                        reason=reason,
                        actor_tier=caller["tier"],
                        actor_handle=caller["handle"],
                    )
                    handler._json(200, _wrap_obj(res, "session"))
                    return True
                reason = str(payload.get("reason") or "cancelled")
                res = br.cancel_session(
                    session_id,
                    reason=reason,
                    actor_tier=caller["tier"],
                    actor_handle=caller["handle"],
                )
                handler._json(200, _wrap_obj(res, "session"))
                return True
    except Exception as exc:
        _send_browser_error(handler, exc)
        return True

    _send_json_error(handler, 404, "not_found", "unknown route: %s" % path)
    return True


# --- DELETE -------------------------------------------------------------------


def handle_delete_browser(
    handler: Any,
    path: str,
    parts: Any = None,
    query: Any = None,
    body: Any = None,
    *,
    broker: Any = None,
    srv: Any = None,
) -> bool:
    """Serve ``DELETE /api/browser/profiles/<id>`` (Human only, Tier-3)."""
    segs = _parts_for(path, parts)
    if len(segs) < 2 or segs[0] != "api" or segs[1] != "browser":
        return False
    if _demo_refusal(handler, srv):
        return True
    caller = _authenticate(handler, srv, drain_body=True)
    if caller is None:
        return True

    try:
        br = _resolve_broker(broker)
        if len(segs) == 4 and segs[2] == "profiles":
            if not _require_human(handler, caller, "Deleting browser profiles requires Human owner (Tier-3)"):
                drain = getattr(handler, "_drain_unread_body", None)
                if callable(drain):
                    drain()
                return True
            payload = _read_body(handler, body, optional=True)
            if payload is None:
                _send_json_error(handler, 400, "invalid_json", "invalid JSON body")
                return True
            confirm_name = payload.get("confirm_name")
            if confirm_name is None:
                q_confirm = _q1(query, "confirm_name")
                confirm_name = q_confirm if q_confirm else None
            res = br.delete_profile(segs[3], confirm_name=confirm_name)
            handler._json(200, _merge_dict_ok(res))
            return True
    except Exception as exc:
        _send_browser_error(handler, exc)
        return True

    _send_json_error(handler, 404, "not_found", "unknown route: %s" % path)
    return True
