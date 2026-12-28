"""Plugin HTTP/SSE route fencing and read-only typed Event Bus (wp-3qi.4).

Implements the v1 L3 backend plugin facades specified in
``docs/specs/wolfeden-plugin-system-spec.md`` (Sections 3, 4, 6, and 10):

1. ``PluginRouter`` — registers and dispatches plugin HTTP/SSE routes strictly
   beneath ``/api/plugins/<plugin_id>/*``. Hard-refuses (403 /
   ``PluginRouteError``) any registration, dispatch, or traversal attempting
   to shadow reserved core prefixes (``/api/beads``, ``/api/permissions``,
   ``/api/updates``, ``/api/pulse``) or escape ``/api/plugins/<plugin_id>/``.
2. ``PluginEventBus`` — read-only typed ``events.schema@1`` event bus carrying
   deep-frozen immutable envelopes from the 5 v1 core sources (``beads_store``,
   ``projects``, ``pulse``, ``visual_inbox``, ``scheduler``), with per-plugin
   event/source filtering, bounded delivery queues, and non-blocking
   fault-isolated dispatch so a slow or broken subscriber never stalls core.
3. ``handle_plugin_http_request`` — single compact entry point so ``server.py``
   wiring remains a tiny 3-5 line hook, including read-only
   ``GET /api/plugins`` manifest/slot catalog discovery. The whole plugin
   surface is default-deny: every request must carry an authenticated caller
   context (tier/project RBAC, human-only DELETE), inbound credential headers
   are stripped before handlers run, and response headers pass a strict
   allow-list.

Python stdlib only. Zero side effects on import.
"""
from __future__ import annotations

import collections
import copy
import dataclasses
import datetime
import json
import logging
import re
import threading
import types
import urllib.parse
import uuid
from typing import Any, Callable, Iterable, Mapping

logger = logging.getLogger("wolfeden.plugin_router")

PLUGIN_API_PREFIX = "/api/plugins"
PLUGIN_CATALOG_SCHEMA = "wolfeden-plugins-catalog.v1"
EVENTS_SCHEMA_VERSION = "events.schema.v1"

CORE_EVENT_SOURCES: frozenset[str] = frozenset({
    "beads_store",
    "projects",
    "pulse",
    "visual_inbox",
    "scheduler",
})

RESERVED_CORE_PREFIXES: tuple[str, ...] = (
    "/api/beads",
    "/api/permissions",
    "/api/updates",
    "/api/pulse",
)

ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
})

# <scope>.<slug> (e.g. core.foo, local.hue-alerts, community.alice.widget)
_PLUGIN_ID_RE = re.compile(
    r"^[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+$"
)
_PARAM_SEGMENT_RE = re.compile(r"^\{[A-Za-z_][A-Za-z0-9_]*\}$")
_EVENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_EVENT_PATTERN_RE = re.compile(r"^(?:\*|[a-z][a-z0-9_.-]{0,126}\*?)$")
# SSE ``id:`` field (M4): strict charset so a crafted event_id can never inject
# CR/LF or control characters into a formatted SSE frame.
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_MAX_PLUGIN_ID_LEN = 128
_MAX_PATH_LEN = 512
_MAX_UNQUOTE_PASSES = 3
_DEFAULT_MAX_QUEUE_SIZE = 128
_DEFAULT_MAX_SUBSCRIBERS_PER_PLUGIN = 16
_DEFAULT_MAX_TOTAL_SUBSCRIBERS = 256

# Caller authorization (M1/S6): the plugin surface is never anonymous. Agent
# worker tiers are refused on plugin routes outright; human/den_lead are the
# only tiers exempt from project-scoping enforcement.
_PLUGIN_DENIED_TIERS: frozenset[str] = frozenset({"pup", "reviewer", "worker"})
_PRIVILEGED_TIERS: frozenset[str] = frozenset({"human", "den_lead"})
# Only these primitive caller keys are copied onto a PluginRequest (sanitized).
_CALLER_PUBLIC_KEYS: tuple[str, ...] = ("authenticated", "kind", "tier", "project_id")

# Inbound request headers stripped before any plugin handler sees them (M2):
# host credentials, cookies, API keys, WolfeDen auth context, proxy headers.
_STRIP_INBOUND_HEADERS: frozenset[str] = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
})
_STRIP_INBOUND_PREFIXES: tuple[str, ...] = ("x-wolfeden-", "x-forwarded-")

# Response headers a plugin handler may set (M3): strict allow-list, default
# deny. Everything not listed — Set-Cookie, CSP, access-control-*, Location,
# Refresh, HSTS, X-Frame-Options, Content-Length, Transfer-Encoding — is
# dropped. ``allow`` is included because the router itself sets it on 405s.
_SAFE_RESPONSE_HEADERS: frozenset[str] = frozenset({
    "content-type",
    "cache-control",
    "etag",
    "last-modified",
    "vary",
    "x-request-id",
    "allow",
})
_SAFE_RESPONSE_HEADER_PREFIXES: tuple[str, ...] = ("x-plugin-",)


class PluginRouteError(ValueError):
    """Raised when a plugin route violates fencing, traversal, or naming rules."""

    def __init__(self, message: str, *, status: int = 403, code: str = "route_fenced") -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)


class PluginEventError(ValueError):
    """Raised when an event envelope or subscription violates events.schema@1."""


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def validate_plugin_id(plugin_id: str) -> str:
    """Validate and return a canonical namespaced plugin ID (``<scope>.<slug>``)."""
    raw = str(plugin_id or "").strip()
    if not raw or len(raw) > _MAX_PLUGIN_ID_LEN:
        raise PluginRouteError(
            f"Invalid plugin id: {raw!r}",
            status=400,
            code="invalid_plugin_id",
        )
    if ".." in raw or "/" in raw or "\\" in raw or not _PLUGIN_ID_RE.fullmatch(raw):
        raise PluginRouteError(
            f"Plugin id must match <scope>.<slug> (lowercase): {raw!r}",
            status=400,
            code="invalid_plugin_id",
        )
    return raw


def _decode_path_iteratively(raw_path: str) -> str:
    """Decode percent-encoding repeatedly to detect double-encoded traversal."""
    current = raw_path
    for _ in range(_MAX_UNQUOTE_PASSES):
        decoded = urllib.parse.unquote(current)
        if decoded == current:
            break
        current = decoded
    return current


def _has_forbidden_raw_tokens(text: str) -> bool:
    """Reject null bytes, backslashes, control chars, or encoded slashes/dots."""
    lower = text.lower()
    if "\x00" in text or "\\" in text:
        return True
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return True
    if "%2e" in lower or "%2f" in lower or "%5c" in lower or "%00" in lower:
        return True
    return False


def _is_reserved_core_path(path: str) -> bool:
    """True when *path* matches or sits beneath a reserved core API prefix."""
    lower = path.lower()
    for prefix in RESERVED_CORE_PREFIXES:
        if lower == prefix or lower.startswith(prefix + "/"):
            return True
    return False


def _normalize_and_check_path(raw_path: str) -> str:
    """Validate a raw HTTP path against traversal, encoding tricks, and core shadows.

    Returns the clean path (without query/fragment) or raises ``PluginRouteError``.
    """
    if not isinstance(raw_path, str):
        raise PluginRouteError("Path must be a string", status=400, code="invalid_path")
    if not raw_path or len(raw_path) > _MAX_PATH_LEN:
        raise PluginRouteError("Path is empty or too long", status=400, code="invalid_path")

    # Strip query/fragment before segment inspection, but still screen the path portion.
    path_only = raw_path.split("?", 1)[0].split("#", 1)[0]
    if not path_only.startswith("/"):
        raise PluginRouteError(
            f"Path must start with '/': {path_only!r}",
            status=403,
            code="route_fenced",
        )
    if _has_forbidden_raw_tokens(path_only):
        raise PluginRouteError(
            f"Forbidden path characters or encoding: {path_only!r}",
            status=403,
            code="path_traversal",
        )
    if _is_reserved_core_path(path_only):
        raise PluginRouteError(
            f"Path shadows reserved core prefix: {path_only!r}",
            status=403,
            code="reserved_prefix",
        )

    decoded = _decode_path_iteratively(path_only)
    if _has_forbidden_raw_tokens(decoded):
        raise PluginRouteError(
            f"Forbidden encoded path sequence: {path_only!r}",
            status=403,
            code="path_traversal",
        )
    if _is_reserved_core_path(decoded):
        raise PluginRouteError(
            f"Decoded path shadows reserved core prefix: {decoded!r}",
            status=403,
            code="reserved_prefix",
        )
    if "//" in decoded:
        raise PluginRouteError(
            f"Repeated slashes not allowed in plugin path: {decoded!r}",
            status=403,
            code="path_traversal",
        )

    raw_segments = decoded.split("/")[1:]
    for seg in raw_segments:
        if seg in (".", ".."):
            raise PluginRouteError(
                f"Path traversal segment rejected: {decoded!r}",
                status=403,
                code="path_traversal",
            )
    return decoded


def validate_plugin_route_path(plugin_id: str, raw_path: str, *, allow_wildcard: bool = True) -> str:
    """Validate that *raw_path* is strictly fenced inside ``/api/plugins/<plugin_id>``."""
    pid = validate_plugin_id(plugin_id)
    cleaned = _normalize_and_check_path(raw_path)
    expected_base = f"{PLUGIN_API_PREFIX}/{pid}"
    if cleaned != expected_base and not cleaned.startswith(expected_base + "/"):
        raise PluginRouteError(
            f"Route {cleaned!r} escapes plugin fence {expected_base + '/'}",
            status=403,
            code="route_fenced",
        )
    if cleaned == expected_base:
        return cleaned

    subpath = cleaned[len(expected_base) + 1:]
    if not subpath:
        return cleaned
    segments = subpath.split("/")
    for idx, seg in enumerate(segments):
        if not seg:
            # Allow a single trailing slash only when exact base + "/" is normalized away.
            if idx == len(segments) - 1 and len(segments) > 1:
                continue
            raise PluginRouteError(
                f"Empty segment in plugin route: {cleaned!r}",
                status=403,
                code="route_fenced",
            )
        if "*" in seg:
            if not allow_wildcard or seg != "*" or idx != len(segments) - 1:
                raise PluginRouteError(
                    f"Wildcard '*' is only permitted as a final segment: {cleaned!r}",
                    status=400,
                    code="invalid_wildcard",
                )
        elif "{" in seg or "}" in seg:
            if not allow_wildcard or not _PARAM_SEGMENT_RE.fullmatch(seg):
                raise PluginRouteError(
                    f"Invalid path parameter segment {seg!r} in {cleaned!r}",
                    status=400,
                    code="invalid_param",
                )
    return cleaned


def _split_route_segments(path: str) -> tuple[str, ...]:
    trimmed = path.rstrip("/") if path != "/" else "/"
    return tuple(trimmed.split("/")[1:])


def _match_route_segments(
    pattern_segs: tuple[str, ...],
    req_segs: tuple[str, ...],
) -> dict[str, str] | None:
    """Match normalized request segments against a fenced route pattern.

    Supports exact segments, ``{param}`` single-segment captures, and a final
    ``*`` prefix wildcard (captured in ``path_params["wildcard"]``).
    """
    params: dict[str, str] = {}
    if pattern_segs and pattern_segs[-1] == "*":
        prefix = pattern_segs[:-1]
        if len(req_segs) < len(prefix):
            return None
        for p_seg, r_seg in zip(prefix, req_segs):
            if _PARAM_SEGMENT_RE.fullmatch(p_seg):
                params[p_seg[1:-1]] = r_seg
            elif p_seg != r_seg:
                return None
        params["wildcard"] = "/".join(req_segs[len(prefix):])
        return params

    if len(pattern_segs) != len(req_segs):
        return None
    for p_seg, r_seg in zip(pattern_segs, req_segs):
        if _PARAM_SEGMENT_RE.fullmatch(p_seg):
            params[p_seg[1:-1]] = r_seg
        elif p_seg != r_seg:
            return None
    return params


# ---------------------------------------------------------------------------
# Immutable Read-Only Event Bus (events.schema@1)
# ---------------------------------------------------------------------------

def _freeze_value(value: Any) -> Any:
    """Recursively copy and freeze *value* so subscribers cannot mutate state.

    Only JSON-safe values are accepted. ``bytes``/``bytearray`` and any other
    non-JSON-serializable object raise ``TypeError`` loudly (S5): a silent
    ``repr()`` fallback would leak object internals into event payloads and
    could break ``to_json()`` downstream.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        raise TypeError(
            "Event payloads must be JSON-safe; bytes/bytearray values are rejected"
        )
    if isinstance(value, Mapping):
        return types.MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(v) for v in value)
    try:
        serialized = json.dumps(value)
    except Exception as exc:
        raise TypeError(
            f"Event payload value of type {type(value).__name__} is not JSON-serializable"
        ) from exc
    return _freeze_value(json.loads(serialized))


def thaw_value(value: Any) -> Any:
    """Convert a frozen event payload back into fresh mutable JSON-safe types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        return {str(k): thaw_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_value(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return [thaw_value(v) for v in sorted(value, key=str)]
    return str(value)


@dataclasses.dataclass(frozen=True, slots=True)
class PluginEvent:
    """Immutable read-only ``events.schema@1`` envelope."""

    event: str
    source: str
    payload: Mapping[str, Any]
    ts_utc: str = dataclasses.field(default_factory=_utc_now_iso)
    schema: str = EVENTS_SCHEMA_VERSION
    event_id: str = dataclasses.field(default_factory=lambda: f"evt_{uuid.uuid4().hex[:16]}")

    def __post_init__(self) -> None:
        if self.schema != EVENTS_SCHEMA_VERSION:
            raise PluginEventError(
                f"Unsupported event schema {self.schema!r}; expected {EVENTS_SCHEMA_VERSION!r}"
            )
        src = str(self.source or "").strip()
        if src not in CORE_EVENT_SOURCES:
            raise PluginEventError(
                f"Invalid event source {src!r}; must be one of {sorted(CORE_EVENT_SOURCES)}"
            )
        name = str(self.event or "").strip()
        if not name or not _EVENT_NAME_RE.fullmatch(name):
            raise PluginEventError(f"Invalid event name: {name!r}")
        # M4: validate event_id BEFORE format_sse_event() could ever put it in
        # an SSE ``id:`` frame — rejects empty, whitespace, CR/LF, control chars.
        eid = str(self.event_id or "")
        if not _EVENT_ID_RE.fullmatch(eid):
            raise PluginEventError(
                f"Invalid event_id {eid!r}: must match ^[A-Za-z0-9._:-]{{1,64}}$ "
                "(no whitespace, CR/LF or control characters)"
            )
        ts = str(self.ts_utc or "").strip()
        if not ts.endswith("Z"):
            raise PluginEventError(f"Event timestamp must be ISO-8601 UTC ending in 'Z': {ts!r}")
        if not isinstance(self.payload, Mapping):
            raise PluginEventError("Event payload must be a mapping")
        object.__setattr__(self, "source", src)
        object.__setattr__(self, "event", name)
        object.__setattr__(self, "event_id", eid)
        object.__setattr__(self, "ts_utc", ts)
        object.__setattr__(self, "payload", _freeze_value(dict(self.payload)))

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh mutable JSON-serializable dict copy of this envelope."""
        return {
            "schema": self.schema,
            "event_id": self.event_id,
            "event": self.event,
            "ts_utc": self.ts_utc,
            "source": self.source,
            "payload": thaw_value(self.payload),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))


def validate_event_envelope(data: Mapping[str, Any]) -> PluginEvent:
    """Validate a raw mapping as a read-only ``PluginEvent`` (``events.schema@1``)."""
    if not isinstance(data, Mapping):
        raise PluginEventError("Event envelope must be a mapping")
    required = ("schema", "event", "ts_utc", "source", "payload")
    missing = [k for k in required if k not in data]
    if missing:
        raise PluginEventError(f"Event envelope missing required fields: {missing}")
    return PluginEvent(
        schema=str(data["schema"]),
        event=str(data["event"]),
        ts_utc=str(data["ts_utc"]),
        source=str(data["source"]),
        payload=data["payload"],
        event_id=str(data.get("event_id") or f"evt_{uuid.uuid4().hex[:16]}"),
    )


def format_sse_event(ev: PluginEvent) -> str:
    """Format a ``PluginEvent`` as a standard Server-Sent Events frame."""
    return f"id: {ev.event_id}\nevent: {ev.event}\ndata: {ev.to_json()}\n\n"


def _event_matches_pattern(event_name: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        return event_name.startswith(pattern[:-1])
    return event_name == pattern


class _Subscription:
    """Internal bounded queue + optional fault-isolated worker per subscriber."""

    def __init__(
        self,
        *,
        subscription_id: str,
        plugin_id: str,
        patterns: tuple[str, ...],
        sources: frozenset[str],
        callback: Callable[[PluginEvent], Any] | None,
        max_queue_size: int,
        async_dispatch: bool,
    ) -> None:
        self.subscription_id = subscription_id
        self.plugin_id = plugin_id
        self.patterns = patterns
        self.sources = sources
        self.callback = callback
        self.max_queue_size = max(1, int(max_queue_size))
        self.async_dispatch = bool(async_dispatch and callback is not None)
        self._lock = threading.Lock()
        self._pull_queue: collections.deque[PluginEvent] = collections.deque(maxlen=self.max_queue_size)
        self._cb_queue: collections.deque[PluginEvent] = collections.deque(maxlen=self.max_queue_size)
        self._wake = threading.Event()
        self._closed = False
        self._worker: threading.Thread | None = None
        self.delivered = 0
        self.dropped = 0
        self.errors = 0
        self.last_error = ""
        self._in_flight = 0

        if self.async_dispatch:
            self._worker = threading.Thread(
                target=self._run_worker,
                name=f"plugin-evt-{plugin_id}",
                daemon=True,
            )
            self._worker.start()

    def matches(self, ev: PluginEvent) -> bool:
        if ev.source not in self.sources:
            return False
        return any(_event_matches_pattern(ev.event, pat) for pat in self.patterns)

    def enqueue(self, ev: PluginEvent) -> bool:
        """Queue *ev* non-blockingly; returns True if accepted for this subscriber."""
        if not self.matches(ev):
            return False
        if self.callback is None:
            with self._lock:
                if self._closed:
                    return False
                if len(self._pull_queue) >= self.max_queue_size:
                    self.dropped += 1
                self._pull_queue.append(ev)
                self.delivered += 1
            return True

        if self.async_dispatch:
            with self._lock:
                if self._closed:
                    return False
                if len(self._cb_queue) >= self.max_queue_size:
                    self.dropped += 1
                self._cb_queue.append(ev)
            self._wake.set()
            return True

        # Synchronous fault-isolated mode (explicitly opted into).
        self._invoke_callback(ev)
        return True

    def _invoke_callback(self, ev: PluginEvent) -> None:
        cb = self.callback
        if cb is None:
            return
        try:
            cb(ev)
            with self._lock:
                self.delivered += 1
        except Exception as exc:
            with self._lock:
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "Plugin event subscriber %s (%s) raised on %s: %s",
                self.plugin_id,
                self.subscription_id,
                ev.event,
                exc,
            )

    def _run_worker(self) -> None:
        while True:
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            while True:
                with self._lock:
                    if not self._cb_queue:
                        if self._closed:
                            return
                        break
                    ev = self._cb_queue.popleft()
                    self._in_flight += 1
                try:
                    self._invoke_callback(ev)
                finally:
                    with self._lock:
                        self._in_flight -= 1

    def drain(self, limit: int | None = None) -> list[PluginEvent]:
        with self._lock:
            if limit is None or limit >= len(self._pull_queue):
                items = list(self._pull_queue)
                self._pull_queue.clear()
                return items
            n = max(0, int(limit))
            return [self._pull_queue.popleft() for _ in range(n)]

    def is_idle(self) -> bool:
        with self._lock:
            return not self._cb_queue and self._in_flight == 0

    def close(self, timeout: float = 1.0) -> None:
        with self._lock:
            self._closed = True
        self._wake.set()
        if self._worker is not None and self._worker is not threading.current_thread():
            self._worker.join(timeout=max(0.0, timeout))

    def stats(self) -> dict[str, Any]:
        with self._lock:
            depth = len(self._cb_queue) if self.callback is not None else len(self._pull_queue)
            return {
                "subscription_id": self.subscription_id,
                "plugin_id": self.plugin_id,
                "patterns": list(self.patterns),
                "sources": sorted(self.sources),
                "mode": "callback" if self.callback is not None else "queue",
                "async_dispatch": self.async_dispatch,
                "queue_depth": depth,
                "max_queue_size": self.max_queue_size,
                "delivered": self.delivered,
                "dropped": self.dropped,
                "errors": self.errors,
                "last_error": self.last_error,
            }


class PluginEventBus:
    """Thread-safe read-only ``events.schema@1`` event bus for plugins."""

    def __init__(
        self,
        *,
        default_max_queue_size: int = _DEFAULT_MAX_QUEUE_SIZE,
        async_dispatch: bool = True,
        max_subscribers_per_plugin: int = _DEFAULT_MAX_SUBSCRIBERS_PER_PLUGIN,
        max_total_subscribers: int = _DEFAULT_MAX_TOTAL_SUBSCRIBERS,
    ) -> None:
        self._lock = threading.RLock()
        self._subscriptions: dict[str, _Subscription] = {}
        self._default_max_queue_size = max(1, int(default_max_queue_size))
        self._async_dispatch = bool(async_dispatch)
        self._max_subscribers_per_plugin = max(1, int(max_subscribers_per_plugin))
        self._max_total_subscribers = max(1, int(max_total_subscribers))
        self._published_count = 0

    def subscribe(
        self,
        plugin_id: str,
        events: Iterable[str] | None = None,
        *,
        sources: Iterable[str] | None = None,
        callback: Callable[[PluginEvent], Any] | None = None,
        max_queue_size: int | None = None,
        async_dispatch: bool | None = None,
    ) -> str:
        """Subscribe *plugin_id* to read-only events filtered by name and core source."""
        pid = validate_plugin_id(plugin_id)

        raw_patterns = tuple(str(e or "").strip() for e in (events or ("*",)))
        if not raw_patterns:
            raw_patterns = ("*",)
        for pat in raw_patterns:
            if not _EVENT_PATTERN_RE.fullmatch(pat):
                raise PluginEventError(f"Invalid event subscription pattern: {pat!r}")

        if sources is None:
            allowed_sources = CORE_EVENT_SOURCES
        else:
            src_set = frozenset(str(s or "").strip() for s in sources)
            if not src_set:
                raise PluginEventError("Subscription sources cannot be empty")
            invalid = src_set - CORE_EVENT_SOURCES
            if invalid:
                raise PluginEventError(
                    f"Unknown event source(s) {sorted(invalid)}; allowed: {sorted(CORE_EVENT_SOURCES)}"
                )
            allowed_sources = src_set

        sub_id = f"sub_{uuid.uuid4().hex[:12]}"
        with self._lock:
            # S4: bound subscriber counts so no plugin can exhaust worker
            # threads. Caps are checked BEFORE the _Subscription (and its
            # worker thread) is constructed, and the check+insert are atomic.
            plugin_count = sum(1 for s in self._subscriptions.values() if s.plugin_id == pid)
            if plugin_count >= self._max_subscribers_per_plugin:
                raise PluginEventError(
                    f"Plugin {pid!r} already holds {plugin_count} subscriptions "
                    f"(cap: {self._max_subscribers_per_plugin} per plugin)"
                )
            if len(self._subscriptions) >= self._max_total_subscribers:
                raise PluginEventError(
                    f"Event bus subscriber cap reached ({self._max_total_subscribers} total)"
                )
            sub = _Subscription(
                subscription_id=sub_id,
                plugin_id=pid,
                patterns=raw_patterns,
                sources=allowed_sources,
                callback=callback,
                max_queue_size=(
                    self._default_max_queue_size if max_queue_size is None else max_queue_size
                ),
                async_dispatch=self._async_dispatch if async_dispatch is None else async_dispatch,
            )
            self._subscriptions[sub_id] = sub
        return sub_id

    def unsubscribe(self, subscription_id: str, *, timeout: float = 0.5) -> bool:
        with self._lock:
            sub = self._subscriptions.pop(str(subscription_id), None)
        if sub is None:
            return False
        sub.close(timeout=timeout)
        return True

    def unsubscribe_plugin(self, plugin_id: str, *, timeout: float = 0.5) -> int:
        with self._lock:
            to_remove = [
                sub_id
                for sub_id, sub in self._subscriptions.items()
                if sub.plugin_id == plugin_id
            ]
            removed = [self._subscriptions.pop(sub_id) for sub_id in to_remove]
        for sub in removed:
            sub.close(timeout=timeout)
        return len(removed)

    def publish(
        self,
        *,
        source: str,
        event: str,
        payload: Mapping[str, Any],
        ts_utc: str | None = None,
        event_id: str | None = None,
    ) -> PluginEvent:
        """Build a deep-frozen ``PluginEvent`` and fan it out without blocking core."""
        kwargs: dict[str, Any] = {
            "source": source,
            "event": event,
            "payload": payload,
        }
        if ts_utc is not None:
            kwargs["ts_utc"] = ts_utc
        if event_id is not None:
            kwargs["event_id"] = event_id
        ev = PluginEvent(**kwargs)
        self.publish_envelope(ev)
        return ev

    def publish_envelope(self, ev: PluginEvent) -> int:
        """Fan out a pre-validated immutable ``PluginEvent`` to matching subscribers."""
        if not isinstance(ev, PluginEvent):
            raise PluginEventError("publish_envelope expects a PluginEvent instance")
        with self._lock:
            self._published_count += 1
            subs = list(self._subscriptions.values())
        matched = 0
        for sub in subs:
            try:
                if sub.enqueue(ev):
                    matched += 1
            except Exception as exc:
                logger.warning("Fault while enqueueing event to %s: %s", sub.plugin_id, exc)
        return matched

    def drain(self, subscription_id: str, limit: int | None = None) -> list[PluginEvent]:
        """Drain queued read-only events for a pull-mode subscription."""
        with self._lock:
            sub = self._subscriptions.get(str(subscription_id))
        if sub is None:
            return []
        return sub.drain(limit=limit)

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait until all async callback workers drain pending events (up to *timeout* s)."""
        import time

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                subs = list(self._subscriptions.values())
            if all(sub.is_idle() for sub in subs):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def stats(self, subscription_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if subscription_id is not None:
                sub = self._subscriptions.get(str(subscription_id))
                return sub.stats() if sub is not None else {}
            return {
                "schema": EVENTS_SCHEMA_VERSION,
                "published": self._published_count,
                "sources": sorted(CORE_EVENT_SOURCES),
                "subscribers": [sub.stats() for sub in self._subscriptions.values()],
            }

    def close(self, timeout: float = 1.0) -> None:
        with self._lock:
            subs = list(self._subscriptions.values())
            self._subscriptions.clear()
        for sub in subs:
            sub.close(timeout=timeout)


# ---------------------------------------------------------------------------
# Fenced HTTP/SSE Plugin Router & Mount Facade
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True, slots=True)
class PluginRequest:
    """Normalized request passed to a registered plugin route handler."""

    plugin_id: str
    method: str
    path: str
    subpath: str
    headers: Mapping[str, str]
    query: Mapping[str, str]
    body: bytes
    path_params: Mapping[str, str] = dataclasses.field(default_factory=dict)
    # Sanitized caller context (M1): only allow-listed primitive keys survive.
    caller: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


@dataclasses.dataclass(slots=True)
class PluginHttpResponse:
    """Compact response object returned by ``PluginRouter`` / ``handle_plugin_http_request``."""

    status: int
    body: Any = None
    content_type: str = "application/json; charset=utf-8"
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    is_sse: bool = False
    sse_events: list[PluginEvent] | None = None

    def body_bytes(self) -> bytes:
        if self.is_sse:
            if isinstance(self.body, bytes):
                return self.body
            if isinstance(self.body, str):
                return self.body.encode("utf-8")
            events = self.sse_events or []
            return "".join(format_sse_event(ev) for ev in events).encode("utf-8")
        if isinstance(self.body, bytes):
            return self.body
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        return json.dumps(self.body if self.body is not None else {}, ensure_ascii=False).encode("utf-8")

    def response_headers(self) -> dict[str, str]:
        """Return wire-safe response headers (M3): strict allow-list, default deny.

        Handler-set headers are filtered against ``_SAFE_RESPONSE_HEADERS``
        (plus ``x-plugin-*``); anything else — Set-Cookie, CSP, access-control-*,
        Location, Refresh, HSTS, X-Frame-Options, Content-Length,
        Transfer-Encoding — is dropped, as is any name/value containing CR or
        LF (header-injection guard). Host-set headers (Content-Type, nosniff,
        SSE Cache-Control) are trusted and added afterwards.
        """
        hdrs: dict[str, str] = {}
        for k, v in self.headers.items():
            name = str(k or "").strip()
            value = str(v or "")
            if not name:
                continue
            if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
                continue
            lower = name.lower()
            if lower not in _SAFE_RESPONSE_HEADERS and not lower.startswith(
                _SAFE_RESPONSE_HEADER_PREFIXES
            ):
                continue
            hdrs[name] = value
        hdrs.setdefault("Content-Type", self.content_type)
        hdrs.setdefault("X-Content-Type-Options", "nosniff")
        if self.is_sse:
            hdrs.setdefault("Cache-Control", "no-cache")
            hdrs["Content-Type"] = "text/event-stream; charset=utf-8"
        return hdrs


@dataclasses.dataclass(frozen=True, slots=True)
class PluginRoute:
    """Immutable metadata for a registered plugin HTTP or SSE route."""

    plugin_id: str
    method: str
    path: str
    pattern_segs: tuple[str, ...]
    handler: Callable[[PluginRequest], Any]
    is_sse: bool = False
    description: str = ""
    project_id: str = ""
    allows_non_human_delete: bool = False
    registered_at_utc: str = dataclasses.field(default_factory=_utc_now_iso)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "method": self.method,
            "path": self.path,
            "is_sse": self.is_sse,
            "description": self.description,
        }


def _json_error(status: int, code: str, message: str) -> PluginHttpResponse:
    return PluginHttpResponse(
        status=status,
        body={"error": message, "code": code},
        content_type="application/json; charset=utf-8",
    )


def _require_authenticated_caller(caller: Any) -> PluginHttpResponse | None:
    """Return a 401 response unless *caller* is an authenticated context (M1).

    Default-deny: ``caller`` must be a mapping with ``authenticated is True``
    (strict identity, not truthiness) and must not declare
    ``kind == "unauthenticated"``.
    """
    if not isinstance(caller, Mapping):
        return _json_error(
            401, "unauthenticated", "Plugin API requires an authenticated caller context"
        )
    if caller.get("authenticated") is not True:
        return _json_error(
            401, "unauthenticated", "Plugin API requires an authenticated caller context"
        )
    if str(caller.get("kind") or "").strip().lower() == "unauthenticated":
        return _json_error(
            401, "unauthenticated", "Plugin API requires an authenticated caller context"
        )
    return None


def _sanitize_caller(caller: Mapping[str, Any]) -> dict[str, Any]:
    """Copy only allow-listed primitive caller keys onto a ``PluginRequest`` (M1).

    Secrets, nested objects and unknown claims never reach plugin handlers.
    """
    out: dict[str, Any] = {}
    for key in _CALLER_PUBLIC_KEYS:
        if key not in caller:
            continue
        val = caller[key]
        if val is None or isinstance(val, (bool, int, float, str)):
            out[key] = val
    return out


def _sanitize_inbound_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Normalize inbound request headers for plugin handlers (M2).

    Strips host credentials and auth-context headers (``authorization``,
    ``proxy-authorization``, ``cookie``, ``set-cookie``, ``x-api-key``, any
    ``x-wolfeden-*``, any ``x-forwarded-*``) so a plugin handler NEVER sees raw
    credentials, and drops any header whose name or value contains CR/LF
    (header-injection guard). Keys are lower-cased; values are stringified.
    """
    if headers is None:
        return {}
    out: dict[str, str] = {}
    try:
        items = headers.items()
    except (AttributeError, TypeError):
        return {}
    for k, v in items:
        name = str(k or "").strip().lower()
        value = str(v or "")
        if not name:
            continue
        if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            continue
        if name in _STRIP_INBOUND_HEADERS or name.startswith(_STRIP_INBOUND_PREFIXES):
            continue
        out[name] = value
    return out


def _normalize_query(raw_path: str, query: Mapping[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if "?" in raw_path:
        qs = raw_path.split("?", 1)[1].split("#", 1)[0]
        for k, vals in urllib.parse.parse_qs(qs, keep_blank_values=True).items():
            out[str(k)] = vals[-1] if vals else ""
    if query:
        for k, v in query.items():
            if isinstance(v, (list, tuple)):
                out[str(k)] = str(v[-1]) if v else ""
            else:
                out[str(k)] = str(v or "")
    return out


def _coerce_body_bytes(body: Any) -> bytes:
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _coerce_handler_response(raw: Any, *, is_sse: bool) -> PluginHttpResponse:
    if isinstance(raw, PluginHttpResponse):
        return raw
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], int):
        status, payload = raw
        if is_sse:
            return PluginHttpResponse(
                status=status,
                body=payload,
                content_type="text/event-stream; charset=utf-8",
                is_sse=True,
            )
        return PluginHttpResponse(status=status, body=payload)
    if is_sse:
        if isinstance(raw, list) and all(isinstance(x, PluginEvent) for x in raw):
            return PluginHttpResponse(
                status=200,
                sse_events=raw,
                content_type="text/event-stream; charset=utf-8",
                is_sse=True,
            )
        return PluginHttpResponse(
            status=200,
            body=raw,
            content_type="text/event-stream; charset=utf-8",
            is_sse=True,
        )
    return PluginHttpResponse(status=200, body=raw)


class PluginRouter:
    """Strictly fenced HTTP/SSE router for ``/api/plugins/<plugin_id>/*``."""

    def __init__(self, event_bus: PluginEventBus | None = None) -> None:
        self._lock = threading.RLock()
        self._routes: list[PluginRoute] = []
        self._manifests: dict[str, dict[str, Any]] = {}
        self.event_bus = event_bus if event_bus is not None else PluginEventBus()

    def register_manifest(self, manifest: Mapping[str, Any], *, health: str = "ok") -> dict[str, Any]:
        """Register a read-only plugin manifest snapshot for ``GET /api/plugins``."""
        if not isinstance(manifest, Mapping):
            raise PluginRouteError("Manifest must be a mapping", status=400, code="invalid_manifest")
        pid = validate_plugin_id(str(manifest.get("id") or ""))
        contributes = manifest.get("contributes")
        contributes_map = contributes if isinstance(contributes, Mapping) else {}
        declared_routes = list(contributes_map.get("routes") or [])
        for rpath in declared_routes:
            validate_plugin_route_path(pid, str(rpath), allow_wildcard=True)

        ui_slots = thaw_value(contributes_map.get("uiSlots") or [])
        themes = thaw_value(contributes_map.get("themes") or [])
        events = [str(e) for e in (contributes_map.get("events") or [])]

        entry: dict[str, Any] = {
            "id": pid,
            "name": str(manifest.get("name") or pid),
            "version": str(manifest.get("version") or "0.0.0"),
            "origin": str(manifest.get("origin") or "local"),
            "trustTier": str(manifest.get("trustTier") or "sandboxed_rpc"),
            "health": str(health or "ok"),
            "contracts": thaw_value(manifest.get("contracts") or {}),
            "routes": declared_routes,
            "uiSlots": ui_slots,
            "themes": themes,
            "events": events,
            "configSchema": str(manifest.get("configSchema") or "") or None,
        }
        with self._lock:
            self._manifests[pid] = entry
        return copy.deepcopy(entry)

    def register_route(
        self,
        plugin_id: str,
        method: str,
        path: str,
        handler: Callable[[PluginRequest], Any],
        *,
        is_sse: bool = False,
        description: str = "",
        project_id: str = "",
        allow_non_human_delete: bool = False,
    ) -> PluginRoute:
        """Register a route strictly under ``/api/plugins/<plugin_id>/``.

        *project_id* scopes the route to one project (S6): non-privileged
        callers must present the same ``caller['project_id']`` to dispatch it.
        *allow_non_human_delete* opts the route out of the default human-only
        DELETE gate.
        """
        pid = validate_plugin_id(plugin_id)
        norm_method = str(method or "").strip().upper()
        if norm_method not in ALLOWED_HTTP_METHODS:
            raise PluginRouteError(
                f"Unsupported HTTP method: {norm_method!r}",
                status=400,
                code="invalid_method",
            )
        if not callable(handler):
            raise PluginRouteError("Route handler must be callable", status=400, code="invalid_handler")
        fenced_path = validate_plugin_route_path(pid, path, allow_wildcard=True)
        seg_tuple = _split_route_segments(fenced_path)

        route = PluginRoute(
            plugin_id=pid,
            method=norm_method,
            path=fenced_path,
            pattern_segs=seg_tuple,
            handler=handler,
            is_sse=bool(is_sse),
            description=str(description or ""),
            project_id=str(project_id or "").strip(),
            allows_non_human_delete=bool(allow_non_human_delete),
        )
        with self._lock:
            # Replace duplicate (plugin_id, method, exact pattern) cleanly.
            self._routes = [
                r
                for r in self._routes
                if not (r.plugin_id == pid and r.method == norm_method and r.path == fenced_path)
            ]
            self._routes.append(route)
        return route

    def unregister_plugin(self, plugin_id: str) -> None:
        """Remove all registered routes, manifest catalog entry, and event subscriptions."""
        pid = str(plugin_id or "").strip()
        with self._lock:
            self._routes = [r for r in self._routes if r.plugin_id != pid]
            self._manifests.pop(pid, None)
        self.event_bus.unsubscribe_plugin(pid)

    def list_routes(self, plugin_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            routes = (
                [r for r in self._routes if r.plugin_id == plugin_id]
                if plugin_id is not None
                else list(self._routes)
            )
        return [r.to_public_dict() for r in routes]

    def list_plugins_catalog(self) -> dict[str, Any]:
        """Build the read-only ``GET /api/plugins`` manifest/slot/route catalog payload."""
        with self._lock:
            manifests = [copy.deepcopy(self._manifests[k]) for k in sorted(self._manifests)]
            routes = [r.to_public_dict() for r in self._routes]
        slots: list[dict[str, Any]] = []
        for mf in manifests:
            for slot in mf.get("uiSlots") or []:
                if isinstance(slot, Mapping):
                    item = dict(slot)
                    item.setdefault("pluginId", mf["id"])
                    slots.append(item)
        return {
            "schema": PLUGIN_CATALOG_SCHEMA,
            "eventsSchema": EVENTS_SCHEMA_VERSION,
            "plugins": manifests,
            "slots": slots,
            "routes": routes,
        }

    def dispatch(
        self,
        method: str,
        raw_path: str,
        headers: Mapping[str, Any] | None = None,
        body: Any = None,
        *,
        query: Mapping[str, Any] | None = None,
        caller: Mapping[str, Any] | None = None,
    ) -> PluginHttpResponse:
        """Dispatch an HTTP/SSE request strictly within the plugin fence.

        *caller* is the authenticated caller context supplied by the host mount
        (e.g. ``{"authenticated": True, "kind": "human", "tier": "human",
        "project_id": ""}``). The whole plugin surface is default-deny (M1/S6):

        - missing / non-mapping / ``authenticated is not True`` /
          ``kind == "unauthenticated"`` callers get ``401`` on the catalog and
          on every plugin route;
        - tiers ``pup``/``reviewer``/``worker`` get ``403`` on plugin routes
          (the read-only catalog only requires authentication);
        - ``DELETE`` requires a ``human`` caller unless the route was registered
          with ``allow_non_human_delete=True`` (else ``403
          human_approval_required``);
        - when the route or the caller declares a ``project_id`` and the caller
          is not ``human``/``den_lead``, the two must match exactly (else
          ``403 cross_project_denied``).
        """
        norm_method = str(method or "").strip().upper()
        if norm_method not in ALLOWED_HTTP_METHODS:
            return _json_error(405, "method_not_allowed", f"Unsupported method: {norm_method}")

        try:
            cleaned = _normalize_and_check_path(raw_path)
        except PluginRouteError as exc:
            return _json_error(exc.status, exc.code, str(exc))

        is_catalog = cleaned in (PLUGIN_API_PREFIX, PLUGIN_API_PREFIX + "/")
        is_plugin_route = cleaned.startswith(PLUGIN_API_PREFIX + "/")
        if is_catalog or is_plugin_route:
            # M1: default-deny authenticated-caller gate on the whole surface.
            auth_err = _require_authenticated_caller(caller)
            if auth_err is not None:
                return auth_err

        if is_catalog:
            if norm_method != "GET":
                return _json_error(405, "method_not_allowed", "Catalog endpoint is read-only (GET)")
            return PluginHttpResponse(status=200, body=self.list_plugins_catalog())

        if not is_plugin_route:
            return _json_error(
                403,
                "route_fenced",
                f"Plugin router refuses non-plugin path: {cleaned}",
            )

        # S6: agent worker tiers are refused on plugin routes outright.
        tier = str(caller.get("tier") or "").strip().lower()
        if tier in _PLUGIN_DENIED_TIERS:
            return _json_error(
                403,
                "forbidden",
                f"Caller tier {tier!r} may not access plugin routes",
            )

        remainder = cleaned[len(PLUGIN_API_PREFIX) + 1:]
        if "/" in remainder:
            raw_pid, subpath = remainder.split("/", 1)
            subpath = "/" + subpath
        else:
            raw_pid, subpath = remainder, "/"

        try:
            pid = validate_plugin_id(raw_pid)
        except PluginRouteError as exc:
            return _json_error(exc.status, exc.code, str(exc))

        req_segs = _split_route_segments(cleaned)
        matched_route: PluginRoute | None = None
        matched_params: dict[str, str] = {}
        allowed_methods: set[str] = set()

        with self._lock:
            candidates = [r for r in self._routes if r.plugin_id == pid]

        # Prefer exact matches over parameterized/wildcard routes.
        def _route_specificity(r: PluginRoute) -> tuple[int, int, int]:
            has_wildcard = 1 if (r.pattern_segs and r.pattern_segs[-1] == "*") else 0
            param_count = sum(1 for s in r.pattern_segs if _PARAM_SEGMENT_RE.fullmatch(s))
            return (has_wildcard, param_count, -len(r.pattern_segs))

        for route in sorted(candidates, key=_route_specificity):
            params = _match_route_segments(route.pattern_segs, req_segs)
            if params is None:
                continue
            allowed_methods.add(route.method)
            if route.method == norm_method and matched_route is None:
                matched_route = route
                matched_params = params

        if matched_route is None:
            if allowed_methods:
                resp = _json_error(
                    405,
                    "method_not_allowed",
                    f"Method {norm_method} not allowed for {cleaned}",
                )
                resp.headers["Allow"] = ", ".join(sorted(allowed_methods))
                return resp
            return _json_error(404, "route_not_found", f"No plugin route registered for {cleaned}")

        # S6: DELETE is human-only unless the route explicitly opted in.
        if norm_method == "DELETE" and tier != "human" and not matched_route.allows_non_human_delete:
            return _json_error(
                403,
                "human_approval_required",
                "DELETE on plugin routes requires a human caller "
                "(or an explicit route opt-in at registration)",
            )

        # S6: project scoping — if the route or the caller declares a
        # project_id and the caller is not human/den_lead, the two must match.
        route_project_id = str(matched_route.project_id or "").strip()
        caller_project_id = str(caller.get("project_id") or "").strip()
        if tier not in _PRIVILEGED_TIERS and (route_project_id or caller_project_id):
            if route_project_id != caller_project_id:
                return _json_error(
                    403,
                    "cross_project_denied",
                    "Caller project_id does not match the plugin route's project scope",
                )

        req = PluginRequest(
            plugin_id=pid,
            method=norm_method,
            path=cleaned,
            subpath=subpath,
            headers=_sanitize_inbound_headers(headers),
            query=_normalize_query(raw_path, query),
            body=_coerce_body_bytes(body),
            path_params=matched_params,
            caller=_sanitize_caller(caller),
        )
        try:
            raw_resp = matched_route.handler(req)
            return _coerce_handler_response(raw_resp, is_sse=matched_route.is_sse)
        except Exception as exc:
            logger.exception("Plugin route %s %s (%s) failed", norm_method, cleaned, pid)
            return _json_error(500, "plugin_handler_error", f"Plugin handler error: {type(exc).__name__}")


_DEFAULT_EVENT_BUS = PluginEventBus()
_DEFAULT_ROUTER = PluginRouter(event_bus=_DEFAULT_EVENT_BUS)


def get_default_event_bus() -> PluginEventBus:
    """Return the process-wide default ``PluginEventBus`` singleton."""
    return _DEFAULT_EVENT_BUS


def get_default_plugin_router() -> PluginRouter:
    """Return the process-wide default ``PluginRouter`` singleton."""
    return _DEFAULT_ROUTER


def get_plugins_catalog(router: PluginRouter | None = None) -> dict[str, Any]:
    """Return the read-only ``GET /api/plugins`` manifest/slot/route catalog dict."""
    active_router = router if router is not None else _DEFAULT_ROUTER
    return active_router.list_plugins_catalog()


def handle_plugin_http_request(
    method: str,
    path: str,
    headers: Mapping[str, Any] | None = None,
    body: Any = None,
    *,
    query: Mapping[str, Any] | None = None,
    router: PluginRouter | None = None,
    caller: Mapping[str, Any] | None = None,
) -> PluginHttpResponse | None:
    """Compact mount facade for ``server.py`` (returns ``None`` for non-plugin paths).

    Handles:
    - ``GET /api/plugins`` (read-only manifest/slot/route catalog)
    - ``* /api/plugins/<plugin_id>[/*]`` (fenced route/SSE dispatch)
    - ``403`` for any ``/api/plugins*`` traversal or encoding escape attempt.
    - ``401`` when *caller* is not an authenticated caller context (M1): the
      host mount MUST build ``caller`` from its own auth session (tier,
      project_id, ``authenticated: True``) and pass it here.

    Non-plugin paths (e.g. ``/api/beads``, ``/api/sessions``) return ``None`` so
    ``server.py`` continues dispatching core routes untouched.
    """
    raw = str(path or "")
    path_only = raw.split("?", 1)[0].split("#", 1)[0]
    decoded_preview = _decode_path_iteratively(path_only)
    lower_raw = path_only.lower()
    lower_dec = decoded_preview.lower()

    is_plugin_path = (
        lower_raw == PLUGIN_API_PREFIX
        or lower_raw.startswith(PLUGIN_API_PREFIX + "/")
        or lower_dec == PLUGIN_API_PREFIX
        or lower_dec.startswith(PLUGIN_API_PREFIX + "/")
    )
    if not is_plugin_path:
        return None

    active_router = router if router is not None else _DEFAULT_ROUTER
    return active_router.dispatch(method, raw, headers=headers, body=body, query=query, caller=caller)
