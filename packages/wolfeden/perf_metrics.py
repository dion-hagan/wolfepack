"""Lightweight per-route latency tracking, Server-Timing formatting, and slow-route logging.

Stdlib-only, thread-safe, bounded-memory instrumentation for WolfeDen HTTP APIs:
- Normalizes dynamic URL path segments (session IDs, bead IDs, project slugs, UUIDs, etc.)
  into stable route templates and caps the total route table size so cardinality never grows
  unboundedly.
- Tracks a rolling fixed-size ring buffer of request durations per ``METHOD /route`` key
  and computes ``count``, ``p50_ms``, ``p95_ms``, ``max_ms``, ``slow_count`` (>500ms),
  ``slow_1000_count`` (>1000ms), and ``last_slow_at`` (ISO-8601 UTC ``Z``).
- Formats RFC/W3C ``Server-Timing`` header values safely (``total;dur=...``).
- Excludes long-lived SSE streaming routes from Class A slow-route warnings and latency
  distributions while still allowing initial-handshake ``Server-Timing`` headers.
"""

from __future__ import annotations

import collections
import datetime
import logging
import math
import re
import threading
import urllib.parse
from typing import Any, Callable

DEFAULT_WINDOW_SIZE = 256
DEFAULT_MAX_ROUTES = 256
DEFAULT_ELEVATED_MS = 500.0
DEFAULT_WARN_MS = 1000.0
_MAX_SEGMENTS = 6

logger = logging.getLogger("wolfeden.perf")

# Known top-level /api/<resource> namespaces in WolfeDen.
# Any unknown top-level resource (e.g. scanner/404 paths like /api/zzz-scan-1)
# collapses to /api/:unknown so arbitrary probes cannot exhaust max_routes.
_KNOWN_API_RESOURCES: frozenset[str] = frozenset({
    "alphas",
    "approvals",
    "beads",
    "bg-tasks",
    "bridge",
    "catalog",
    "ccr",
    "cockpit",
    "commitments",
    "config",
    "council",
    "councils",
    "den-lead",
    "events",
    "failover",
    "fleet",
    "guide",
    "health",
    "janitor",
    "lan-hub",
    "local-file",
    "local-image",
    "memory",
    "pack",
    "permissions",
    "preview",
    "profiles",
    "projects",
    "providers",
    "pulse",
    "ready-queue-watcher",
    "recall",
    "routing",
    "runs",
    "schedules",
    "server",
    "sessions",
    "setup",
    "skills",
    "spend-guard",
    "tasks",
    "tunnels",
    "update",
    "uploads",
    "usage",
})

# Collection resources under /api/<resource>/<segment> where <segment> is a dynamic ID
# UNLESS it matches a known static sub-action for that collection.
_COLLECTION_STATIC_SUBROUTES: dict[str, frozenset[str]] = {
    "sessions": frozenset({"archive", "search"}),
    "beads": frozenset({"batch", "status", "sync-prs", "views"}),
    "projects": frozenset({"assign", "directory", "merge"}),
    "tasks": frozenset({"start", "sync"}),
    "bg-tasks": frozenset({"start", "sync"}),
    "schedules": frozenset(),
    "profiles": frozenset({"active", "failover-policy", "reorder"}),
    "alphas": frozenset(),
    "councils": frozenset({"ask", "context"}),
    "commitments": frozenset(),
    "approvals": frozenset(),
    "uploads": frozenset(),
    "tunnels": frozenset(),
    "runs": frozenset({"launch"}),
}

# Static sub-actions kept verbatim under /api/projects/:id/bridge/<action>
_BRIDGE_STATIC_ACTIONS = frozenset({
    "inbox",
    "dispatch",
    "ack",
    "dismiss",
    "read",
    "reply",
    "log",
    "status",
    "clear",
})

# Static top-level page routes outside /api/*
_STATIC_EXACT_PAGES = frozenset({"/", "/guide", "/about", "/pair"})

# Normalized SSE streaming route templates (excluded from Class A slow warnings)
_STREAMING_ROUTES = frozenset({
    "/api/events",
    "/api/sessions/:id/stream",
    "/api/tasks/:id/stream",
    "/api/bg-tasks/:id/stream",
})

# Heuristic fallback for dynamic-looking identifiers in deeper/unlisted segments
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{8,}$")
_DIGITS_RE = re.compile(r"^\d+$")
_PREFIXED_ID_RE = re.compile(
    r"^(?:wp|bs|cmt|brg|req|run|tsk|task|sess|proj|sch|pr|msg|ev|chk)[_\-.][A-Za-z0-9_.\-:]+$",
    re.IGNORECASE,
)
_TOKEN_STRIP_RE = re.compile(r"[^A-Za-z0-9!#$%&'*+\-.^_`|~]+")


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _looks_dynamic_segment(seg: str) -> bool:
    if not seg:
        return False
    if len(seg) > 32:
        return True
    if ":" in seg:
        return True
    if _DIGITS_RE.match(seg) or _UUID_RE.match(seg) or _HEX_ID_RE.match(seg):
        return True
    if _PREFIXED_ID_RE.match(seg):
        return True
    return False


def is_api_path(raw_path: str) -> bool:
    """Return True when ``raw_path`` targets an ``/api/...`` endpoint."""
    if not isinstance(raw_path, str) or not raw_path:
        return False
    try:
        path = urllib.parse.urlsplit(raw_path).path
    except ValueError:
        return False
    return path == "/api" or path.startswith("/api/")


def normalize_route(raw_path: str) -> str:
    """Normalize a raw HTTP request target into a low-cardinality route template.

    Examples:
        ``/api/sessions/harness%3A20261221-abc/reply?foo=1`` -> ``/api/sessions/:id/reply``
        ``/api/beads/wp-fat.8?view=preview``                 -> ``/api/beads/:id``
        ``/api/projects/wolfepack/bridge/inbox``             -> ``/api/projects/:id/bridge/inbox``
        ``/api/health?metrics=1``                            -> ``/api/health``
        ``/api/zzz-scan-1``                                  -> ``/api/:unknown``
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return "/"
    try:
        split_path = urllib.parse.urlsplit(raw_path).path
    except ValueError:
        return "/static"
    decoded = urllib.parse.unquote(split_path)
    parts = [p for p in decoded.split("/") if p]
    if not parts:
        return "/"

    if parts[0] != "api":
        exact = "/" + "/".join(parts)
        if exact in _STATIC_EXACT_PAGES:
            return exact
        if parts[0] in ("assets", "js", "docs") and len(parts) >= 2:
            return f"/{parts[0]}/:file"
        return "/static"

    if len(parts) == 1:
        return "/api"

    out = list(parts[:_MAX_SEGMENTS])
    resource = out[1]

    # Collapse unknown top-level API namespaces so 404 scans never consume real route slots
    if resource not in _KNOWN_API_RESOURCES:
        return "/api/:unknown"

    # Collection-specific normalization rules
    if resource in _COLLECTION_STATIC_SUBROUTES and len(out) >= 3:
        static_subs = _COLLECTION_STATIC_SUBROUTES[resource]
        if out[2] not in static_subs:
            out[2] = ":id"
        elif resource == "beads" and out[2] == "views" and len(out) >= 4:
            out[3] = ":id"
    elif resource == "skills" and len(out) >= 4 and out[2] == "proposals":
        out[3] = ":id"

    # Nested ID segments under normalized collections
    if resource == "sessions" and len(out) >= 5 and out[2] == ":id":
        if out[3] in ("approvals", "checkpoints", "messages", "attachments"):
            out[4] = ":id"
    elif resource == "beads" and len(out) >= 5 and out[2] == ":id":
        if out[3] in ("links", "deps", "comments", "notes"):
            out[4] = ":id"
    elif resource == "projects" and len(out) >= 5 and out[2] == ":id":
        if out[3] == "packs":
            out[4] = ":id"
        elif out[3] == "bridge":
            if out[4] not in _BRIDGE_STATIC_ACTIONS:
                out[4] = ":id"
            elif len(out) >= 6:
                out[5] = ":id"

    # Generic fallback for any dynamic-looking segment past /api/<resource>
    for idx in range(2, len(out)):
        if out[idx] != ":id" and _looks_dynamic_segment(out[idx]):
            out[idx] = ":id"

    if len(parts) > _MAX_SEGMENTS:
        out[-1] = ":rest"

    return "/" + "/".join(out)


def is_streaming_route(raw_or_normalized_path: str, *, is_sse: bool = False) -> bool:
    """Return True if the request is a long-lived SSE stream excluded from Class A slow logs."""
    if is_sse:
        return True
    if not raw_or_normalized_path:
        return False
    norm = normalize_route(raw_or_normalized_path)
    return norm in _STREAMING_ROUTES


def _sanitize_timing_name(name: str) -> str:
    cleaned = _TOKEN_STRIP_RE.sub("", str(name or "").strip())
    return cleaned or "metric"


def _escape_timing_desc(desc: str) -> str:
    text = str(desc or "").replace("\r", " ").replace("\n", " ").replace("\\", "\\\\").replace('"', '\\"')
    return text[:80]


def format_server_timing(total_ms: float, extra: Any = None) -> str:
    """Format an RFC/W3C ``Server-Timing`` header value (e.g. ``total;dur=12.34``).

    ``extra`` may optionally be:
    - a ``dict`` mapping ``name -> dur_ms`` or ``name -> (dur_ms, desc)`` or ``name -> desc``
    - a sequence of ``(name, dur_ms)`` or ``(name, dur_ms, desc)`` tuples
    """
    try:
        total_val = float(total_ms)
    except (TypeError, ValueError):
        total_val = 0.0
    if not math.isfinite(total_val) or total_val < 0.0:
        total_val = 0.0

    entries = [f"total;dur={total_val:.2f}"]

    items: list[tuple[str, Any]] = []
    if isinstance(extra, dict):
        items = list(extra.items())
    elif isinstance(extra, (list, tuple)):
        for row in extra:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                if len(row) >= 3:
                    items.append((str(row[0]), (row[1], row[2])))
                else:
                    items.append((str(row[0]), row[1]))

    for raw_name, val in items:
        name = _sanitize_timing_name(raw_name)
        if isinstance(val, (list, tuple)) and len(val) >= 2:
            dur_raw, desc_raw = val[0], val[1]
            parts = [name]
            if dur_raw is not None:
                try:
                    dv = float(dur_raw)
                    if math.isfinite(dv) and dv >= 0.0:
                        parts.append(f"dur={dv:.2f}")
                except (TypeError, ValueError):
                    pass
            if desc_raw:
                parts.append(f'desc="{_escape_timing_desc(desc_raw)}"')
            entries.append(";".join(parts))
        elif isinstance(val, str):
            entries.append(f'{name};desc="{_escape_timing_desc(val)}"')
        elif isinstance(val, (int, float)):
            dv = float(val)
            if math.isfinite(dv) and dv >= 0.0:
                entries.append(f"{name};dur={dv:.2f}")

    return ", ".join(entries)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    """Linear-interpolation percentile on an already-sorted non-empty float list."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, float(pct))) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


class _RouteBucket:
    __slots__ = (
        "method",
        "route",
        "samples",
        "count",
        "slow_count",
        "slow_1000_count",
        "last_slow_at",
        "last_slow_ms",
        "last_status",
    )

    def __init__(self, method: str, route: str, window_size: int) -> None:
        self.method = method
        self.route = route
        self.samples: collections.deque[float] = collections.deque(maxlen=window_size)
        self.count: int = 0
        self.slow_count: int = 0
        self.slow_1000_count: int = 0
        self.last_slow_at: str | None = None
        self.last_slow_ms: float | None = None
        self.last_status: int = 0


class RouteLatencyTracker:
    """Thread-safe rolling per-route latency tracker with bounded cardinality."""

    def __init__(
        self,
        *,
        window_size: int = DEFAULT_WINDOW_SIZE,
        max_routes: int = DEFAULT_MAX_ROUTES,
        elevated_threshold_ms: float = DEFAULT_ELEVATED_MS,
        warn_threshold_ms: float = DEFAULT_WARN_MS,
        now_iso_fn: Callable[[], str] = _utc_now_iso,
    ) -> None:
        self._window_size = max(1, int(window_size))
        self._max_routes = max(1, int(max_routes))
        self._elevated_threshold_ms = max(0.0, float(elevated_threshold_ms))
        self._warn_threshold_ms = max(self._elevated_threshold_ms, float(warn_threshold_ms))
        self._now_iso_fn = now_iso_fn
        self._lock = threading.Lock()
        self._buckets: dict[str, _RouteBucket] = {}
        self._overflow_bucket: _RouteBucket | None = None

    @property
    def elevated_threshold_ms(self) -> float:
        return self._elevated_threshold_ms

    @property
    def warn_threshold_ms(self) -> float:
        return self._warn_threshold_ms

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._overflow_bucket = None

    def record(
        self,
        method: str,
        raw_path: str,
        duration_ms: float,
        *,
        status: int = 200,
        is_sse: bool = False,
    ) -> dict[str, Any]:
        """Record one completed API request and return classification metadata."""
        method_u = str(method or "GET").strip().upper() or "GET"
        normalized = normalize_route(raw_path)

        try:
            dur = float(duration_ms)
        except (TypeError, ValueError):
            dur = 0.0
        if not math.isfinite(dur) or dur < 0.0:
            dur = 0.0

        if is_streaming_route(normalized, is_sse=is_sse):
            return {
                "recorded": False,
                "excluded_sse": True,
                "method": method_u,
                "route": normalized,
                "route_key": f"{method_u} {normalized}",
                "duration_ms": round(dur, 2),
                "status": int(status or 0),
                "is_slow_elevated": False,
                "is_slow_warn": False,
                "threshold_ms": self._warn_threshold_ms,
            }

        status_int = int(status or 0)
        key = f"{method_u} {normalized}"
        is_elevated = dur > self._elevated_threshold_ms
        is_warn = dur > self._warn_threshold_ms
        now_iso = self._now_iso_fn() if is_elevated else None

        with self._lock:
            # Never let arbitrary 404 sub-path probes under a known prefix
            # (e.g. /api/health/scan-1..300) allocate new route slots.
            if (
                status_int == 404
                and key not in self._buckets
                and normalized != "/api/:unknown"
                and ":id" not in normalized
            ):
                normalized = "/api/:unknown"
                key = f"{method_u} {normalized}"

            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) < self._max_routes:
                    bucket = _RouteBucket(method_u, normalized, self._window_size)
                    self._buckets[key] = bucket
                else:
                    if self._overflow_bucket is None:
                        self._overflow_bucket = _RouteBucket("*", "/api/:other", self._window_size)
                    bucket = self._overflow_bucket

            bucket.samples.append(dur)
            bucket.count += 1
            bucket.last_status = status_int
            if is_elevated:
                bucket.slow_count += 1
                bucket.last_slow_at = now_iso
                bucket.last_slow_ms = round(dur, 2)
            if is_warn:
                bucket.slow_1000_count += 1

        return {
            "recorded": True,
            "excluded_sse": False,
            "method": method_u,
            "route": normalized,
            "route_key": key,
            "duration_ms": round(dur, 2),
            "status": status_int,
            "is_slow_elevated": is_elevated,
            "is_slow_warn": is_warn,
            "threshold_ms": self._warn_threshold_ms,
        }

    def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe JSON-serializable summary of all tracked routes."""
        with self._lock:
            items: list[tuple[str, str, str, list[float], int, int, int, str | None, float | None, int]] = []
            for key, b in self._buckets.items():
                items.append((
                    key,
                    b.method,
                    b.route,
                    list(b.samples),
                    b.count,
                    b.slow_count,
                    b.slow_1000_count,
                    b.last_slow_at,
                    b.last_slow_ms,
                    b.last_status,
                ))
            if self._overflow_bucket is not None and self._overflow_bucket.count > 0:
                ob = self._overflow_bucket
                items.append((
                    "* /api/:other",
                    ob.method,
                    ob.route,
                    list(ob.samples),
                    ob.count,
                    ob.slow_count,
                    ob.slow_1000_count,
                    ob.last_slow_at,
                    ob.last_slow_ms,
                    ob.last_status,
                ))

        routes_out: dict[str, dict[str, Any]] = {}
        total_requests = 0
        total_slow = 0
        total_slow_1000 = 0

        for key, method, route, samples, count, slow_c, slow_1000_c, last_slow_at, last_slow_ms, last_status in sorted(
            items, key=lambda row: row[0]
        ):
            total_requests += count
            total_slow += slow_c
            total_slow_1000 += slow_1000_c
            if samples:
                ordered = sorted(samples)
                p50 = round(_percentile(ordered, 0.50), 2)
                p95 = round(_percentile(ordered, 0.95), 2)
                max_v = round(ordered[-1], 2)
            else:
                p50 = 0.0
                p95 = 0.0
                max_v = 0.0

            routes_out[key] = {
                "method": method,
                "route": route,
                "count": count,
                "window_count": len(samples),
                "p50_ms": p50,
                "p95_ms": p95,
                "max_ms": max_v,
                "slow_count": slow_c,
                "slow_1000_count": slow_1000_c,
                "last_slow_at": last_slow_at,
                "last_slow_ms": last_slow_ms,
                "last_status": last_status,
            }

        return {
            "window_size": self._window_size,
            "max_routes": self._max_routes,
            "thresholds_ms": {
                "slow_ms": self._elevated_threshold_ms,
                "warn_ms": self._warn_threshold_ms,
            },
            "total_requests": total_requests,
            "total_slow_count": total_slow,
            "total_slow_1000_count": total_slow_1000,
            "route_count": len(routes_out),
            "routes": routes_out,
        }


_DEFAULT_TRACKER = RouteLatencyTracker()


def get_tracker() -> RouteLatencyTracker:
    return _DEFAULT_TRACKER


def record_request(
    method: str,
    raw_path: str,
    duration_ms: float,
    *,
    status: int = 200,
    is_sse: bool = False,
) -> dict[str, Any]:
    return _DEFAULT_TRACKER.record(
        method,
        raw_path,
        duration_ms,
        status=status,
        is_sse=is_sse,
    )


def get_metrics_snapshot() -> dict[str, Any]:
    return _DEFAULT_TRACKER.snapshot()


def log_slow_route(record: dict[str, Any]) -> str:
    """Emit a concise structured warning log for a Class A route exceeding the warn threshold."""
    method = str(record.get("method") or "GET")
    route = str(record.get("route") or "/api")
    dur = float(record.get("duration_ms") or 0.0)
    status = int(record.get("status") or 0)
    threshold = float(record.get("threshold_ms") or DEFAULT_WARN_MS)
    msg = (
        f"[wolfeden.perf] slow_route method={method} route={route} "
        f"duration_ms={dur:.1f} status={status} threshold_ms={threshold:.0f}"
    )
    logger.warning(msg)
    return msg


def reset() -> None:
    """Reset the module-level default latency tracker (used by tests/_isolation.py)."""
    _DEFAULT_TRACKER.reset()
