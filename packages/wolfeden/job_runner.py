"""Core async job runner: a SQLite WAL queue with lanes, retries and SSE progress.

Zone A (embedded Core) background work lives here: long-running units (plugin RPC
calls, media transcodes, big file sweeps) that must survive a server restart, run
under a per-lane concurrency cap, retry with exponential backoff and report
progress to live SSE subscribers.

Design notes
------------
*   **Stdlib only.** ``sqlite3`` in WAL mode is the whole persistence layer, so the
    runner needs no external service and has no import cycle into ``server``.
*   **One process, one runner.** The database is a local file guarded by a single
    ``threading.RLock``; cancellation is process-local by design. A second runner
    pointed at the same file reconciles rows left ``running`` by an unclean exit
    (see :meth:`JobRunner.recover_crashed_jobs`).
*   **Lane occupancy is read from the database**, never from an in-memory counter,
    so a worker that dies mid-handler cannot leak a concurrency slot: the next
    startup's recovery pass clears the row.
*   **Handlers are plain callables.** ``fn(ctx) -> Any`` where ``ctx`` is a
    :class:`JobContext`. Raising :class:`PermanentJobError` fails the job without
    retrying; any other exception retries up to ``max_retries``.
*   **The HTTP layer is separate.** ``job_routes`` is a thin bool-delegating adapter;
    nothing in this module imports it.

Timestamps are UTC ISO-8601 strings with millisecond precision. They sort
lexicographically in chronological order, which is what the dispatcher's
``next_run_at <= now`` and ``created_at ASC`` clauses rely on.
"""
from __future__ import annotations

import json
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "JOB_STATUSES",
    "TERMINAL_JOB_STATUSES",
    "ACTIVE_JOB_STATUSES",
    "DEFAULT_LANE_LIMITS",
    "DEFAULT_LANE_LIMIT",
    "MAX_SUBSCRIBERS",
    "MAX_SUBSCRIBER_QUEUE",
    "MAX_PAYLOAD_BYTES",
    "JobError",
    "JobBadRequest",
    "JobNotFound",
    "JobConflict",
    "JobCancelledError",
    "PermanentJobError",
    "JobContext",
    "JobRunner",
    "default_jobs_db_path",
    "get_default_job_runner",
    "reset_default_job_runner",
]

#: Every status a job row can hold, in lifecycle order.
JOB_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "dead_letter",
)
#: Statuses a job never leaves.
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    ("succeeded", "failed", "cancelled", "dead_letter")
)
#: Statuses that still occupy a lane slot (or are about to).
ACTIVE_JOB_STATUSES: frozenset[str] = frozenset(("queued", "running"))

#: Concurrency cap per lane. ``gpu`` and ``media`` are serial; ``default`` is the
#: lane unnamed jobs land in.
DEFAULT_LANE_LIMITS: dict[str, int] = {
    "gpu": 1,
    "media": 1,
    "browser": 2,
    "io": 4,
    "default": 4,
}
#: Cap applied to a lane name nobody configured.
DEFAULT_LANE_LIMIT: int = 2

MAX_SUBSCRIBERS: int = 64
MAX_SUBSCRIBER_QUEUE: int = 256
MAX_PAYLOAD_BYTES: int = 256 * 1024

_JOB_ID_RE = re.compile(r"^job_[0-9a-f]{12}$")
_JOB_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,95}$")
_LANE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_OWNER_KIND_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,95}$")

_MAX_RETRIES_CAP = 1000
_MAX_BACKOFF_S = 86400.0
_MAX_TIMEOUT_S = 86400.0
_MAX_PRIORITY = 1000000

HandlerFn = Callable[["JobContext"], Any]


# --- errors ------------------------------------------------------------------


class JobError(Exception):
    """Error carrying an HTTP status and a stable machine code.

    Routes translate it straight into ``{"error": message, "code": code}`` with
    ``extra`` keys merged at the top level (see :meth:`to_body`).
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.status = int(status)
        self.code = str(code or "")
        self.message = str(message or "")
        self.extra: dict[str, Any] = dict(extra or {})

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.message or self.code, "code": self.code}
        body.update(self.extra)
        return body


class JobBadRequest(JobError):
    """400 with a caller-chosen code."""

    def __init__(self, code: str, message: str = "", *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(400, code, message, extra=extra)


class JobNotFound(JobError):
    """404 with a caller-chosen code."""

    def __init__(
        self,
        code: str = "job_not_found",
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(404, code, message, extra=extra)


class JobConflict(JobError):
    """409 with a caller-chosen code."""

    def __init__(self, code: str, message: str = "", *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(409, code, message, extra=extra)


class JobCancelledError(Exception):
    """Raised inside a handler by :meth:`JobContext.check_cancelled`."""


class PermanentJobError(Exception):
    """Handler signal: this failure must not be retried.

    The runner marks the job ``failed`` immediately instead of scheduling a retry.
    Deliberately *not* a :class:`JobError` subclass: handler code raises it, it
    never travels through the HTTP layer, and it must not be mistaken for one.
    """

    def __init__(self, message: str = "", *, code: str = "permanent_job_error") -> None:
        super().__init__(message or code)
        self.message = str(message or "")
        self.code = str(code or "")


# --- helpers ------------------------------------------------------------------


def default_jobs_db_path() -> Path:
    """Zone C jobs database: ``$WOLFEPACK_JOBS_DB_PATH`` or ``~/.wolfepack/local/jobs.db``."""
    override = str(os.environ.get("WOLFEPACK_JOBS_DB_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".wolfepack" / "local" / "jobs.db"


def _utc_now_iso() -> str:
    """UTC timestamp with millisecond precision (lexicographically sortable)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _iso_in_seconds(seconds: float) -> str:
    """UTC timestamp ``seconds`` from now, same format as :func:`_utc_now_iso`."""
    when = datetime.now(timezone.utc) + timedelta(seconds=float(seconds))
    return when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _loads_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return default


def _dumps_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - default=str covers most
        return json.dumps({"result": str(value)}, ensure_ascii=False)


_REDACTED = "[redacted]"
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Provider API keys and bearer tokens.
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"Bearer\s+[^\s,;]+"),
    re.compile(r"ghp_[A-Za-z0-9]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{10,}"),
    # key=value style credentials in log lines.
    re.compile(r"\b(api[_-]?key|token|password|secret)s?\s*[=:]\s*[^\s,;]+", re.IGNORECASE),
    # Home directories leak usernames (Windows and POSIX).
    re.compile(r"[A-Za-z]:\\(?:Users|Documents and Settings)\\[^\\\s]+"),
    re.compile(r"/(?:home|Users|root)/[^/\s]+"),
)


def _sanitize_error_text(text: str, max_len: int = 512) -> str:
    """Redact secret-looking fragments and cap length before anything is stored.

    Handler exceptions carry whatever the failing library embedded them with:
    API keys, bearer tokens, absolute paths with usernames. The stored ``error``
    column and the SSE frames are readable through the jobs API, so the text is
    scrubbed on the way in rather than at each read site.
    """
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    if len(out) > max_len:
        out = out[:max_len].rstrip() + "..."
    return out


def _coerce_float(
    value: Any,
    *,
    name: str,
    minimum: float,
    maximum: float,
    allow_none: bool = False,
) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise JobBadRequest("invalid_%s" % name, "%s must be a number" % name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise JobBadRequest("invalid_%s" % name, "%s must be a number" % name)
    out = float(value)
    if out != out or out in (float("inf"), float("-inf")):  # NaN / inf
        raise JobBadRequest("invalid_%s" % name, "%s must be a finite number" % name)
    if out < minimum or out > maximum:
        raise JobBadRequest(
            "invalid_%s" % name,
            "%s must be between %s and %s" % (name, minimum, maximum),
        )
    return out


def _coerce_int(value: Any, *, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise JobBadRequest("invalid_%s" % name, "%s must be an integer" % name)
    if value < minimum or value > maximum:
        raise JobBadRequest(
            "invalid_%s" % name,
            "%s must be between %d and %d" % (name, minimum, maximum),
        )
    return int(value)


def _coerce_str(
    value: Any,
    *,
    name: str,
    pattern: re.Pattern[str],
    minimum: int = 1,
    maximum: int = 128,
    allow_none: bool = False,
) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise JobBadRequest("invalid_%s" % name, "%s is required" % name)
    if not isinstance(value, str):
        raise JobBadRequest("invalid_%s" % name, "%s must be a string" % name)
    out = value.strip()
    if len(out) < minimum or len(out) > maximum or not pattern.match(out):
        raise JobBadRequest(
            "invalid_%s" % name,
            "%s is not a valid %s" % (name, name.replace("_", " ")),
        )
    return out


def _validate_lane_limit(value: Any, *, lane: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise JobBadRequest("invalid_lane_limit", "lane limit for %s must be an integer" % lane)
    if value < 1:
        raise JobBadRequest("invalid_lane_limit", "lane limit for %s must be >= 1" % lane)
    return int(value)


def _put_bounded(q: "queue.Queue[Any]", item: Any) -> None:
    """Enqueue ``item``, dropping the oldest entry when the queue is full.

    A slow SSE client must never block a worker thread, so overflow trades the
    oldest event for the newest.
    """
    try:
        q.put_nowait(item)
        return
    except queue.Full:
        pass
    try:
        q.get_nowait()
    except queue.Empty:
        pass
    try:
        q.put_nowait(item)
    except queue.Full:  # pragma: no cover - racy drain, harmless
        pass


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id                TEXT PRIMARY KEY,
    kind              TEXT    NOT NULL,
    lane              TEXT    NOT NULL,
    payload_json      TEXT    NOT NULL DEFAULT '{}',
    status            TEXT    NOT NULL DEFAULT 'queued',
    priority          INTEGER NOT NULL DEFAULT 100,
    attempt           INTEGER NOT NULL DEFAULT 0,
    max_retries       INTEGER NOT NULL DEFAULT 3,
    backoff_base_s    REAL    NOT NULL DEFAULT 0.5,
    backoff_max_s     REAL    NOT NULL DEFAULT 60.0,
    timeout_s         REAL,
    idempotency_key   TEXT,
    owner_kind        TEXT    NOT NULL DEFAULT 'core',
    plugin_id         TEXT,
    progress_pct      INTEGER NOT NULL DEFAULT 0,
    progress_msg      TEXT    NOT NULL DEFAULT '',
    result_json       TEXT,
    error             TEXT,
    cancel_requested  INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL,
    started_at        TEXT,
    next_run_at       TEXT,
    finished_at       TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status_next_run_idx ON jobs (status, next_run_at);
CREATE INDEX IF NOT EXISTS jobs_lane_status_idx ON jobs (lane, status);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_idempotency_active_uidx
    ON jobs (idempotency_key)
    WHERE idempotency_key IS NOT NULL AND status IN ('queued', 'running');
"""


# --- job context --------------------------------------------------------------


class JobContext:
    """What a handler receives: identity, payload and progress/cancel hooks."""

    def __init__(
        self,
        *,
        runner: "JobRunner",
        job_id: str,
        kind: str,
        lane: str,
        payload: dict[str, Any],
        attempt: int,
        max_retries: int,
    ) -> None:
        self._runner = runner
        self.job_id = str(job_id)
        self.kind = str(kind)
        self.lane = str(lane)
        self.payload: dict[str, Any] = dict(payload or {})
        self.attempt = int(attempt)
        self.max_retries = int(max_retries)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "<JobContext %s kind=%s lane=%s attempt=%d>" % (
            self.job_id,
            self.kind,
            self.lane,
            self.attempt,
        )

    def is_cancelled(self) -> bool:
        """True once :meth:`JobRunner.cancel_job` asked for this job to stop."""
        return self._runner._is_cancel_requested(self.job_id)

    def check_cancelled(self) -> None:
        """Raise :class:`JobCancelledError` if cancellation was requested."""
        if self.is_cancelled():
            raise JobCancelledError("job %s was cancelled" % self.job_id)

    def report_progress(self, pct: int, message: str = "") -> None:
        """Persist ``pct`` (clamped 0..100) and broadcast a ``job.progress`` event."""
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            raise JobBadRequest("invalid_progress", "progress percent must be a number")
        clamped = int(max(0, min(100, int(pct))))
        self._runner._record_progress(self.job_id, clamped, str(message or ""))


# --- runner -------------------------------------------------------------------


class JobRunner:
    """SQLite-backed async job queue with per-lane concurrency caps."""

    def __init__(
        self,
        db_path: Any = None,
        *,
        lane_limits: dict[str, int] | None = None,
        poll_interval_s: float = 0.1,
        auto_start: bool = False,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else default_jobs_db_path()
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop_event = threading.Event()

        merged = dict(DEFAULT_LANE_LIMITS)
        for lane, limit in dict(lane_limits or {}).items():
            key = str(lane)
            if not _LANE_RE.match(key):
                raise JobBadRequest("invalid_lane", "lane %r is not a valid lane name" % lane)
            merged[key] = _validate_lane_limit(limit, lane=key)
        self._lane_limits: dict[str, int] = merged

        poll = float(poll_interval_s)
        if poll != poll or poll <= 0:  # NaN or non-positive
            poll = 0.1
        self._poll_interval_s = min(poll, 5.0)

        self._conn: sqlite3.Connection | None = None
        self._db_open = False
        self._handlers: dict[str, HandlerFn] = {}
        self._handler_lanes: dict[str, str] = {}
        self._prefix_handlers: list[tuple[str, HandlerFn]] = []

        self._cancel_requested: set[str] = set()
        self._workers: dict[str, threading.Thread] = {}
        # Live worker threads per lane. A handler that ignores its timeout keeps
        # its thread alive after the row leaves 'running', and the lane must stay
        # occupied until that thread actually exits (see _dispatch_once).
        self._active_lane_threads: dict[str, int] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._subscribers: dict[str, tuple[str | None, "queue.Queue[Any]"]] = {}
        self._dispatcher_thread: threading.Thread | None = None
        self._stopped = False

        try:
            self._open_db()
            self._init_schema()
        except Exception:
            # A half-open connection would leak the .db handle and block the
            # parent-directory cleanup on Windows.
            self._close_db()
            raise
        self.recover_crashed_jobs()
        if auto_start:
            self.start()

    # -- introspection --------------------------------------------------------

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def is_running(self) -> bool:
        """True while the dispatcher thread is alive."""
        with self._lock:
            thr = self._dispatcher_thread
            return bool(thr is not None and thr.is_alive() and not self._stopped)

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return bool(self._stopped)

    def lane_limit(self, lane: str) -> int:
        """Configured cap for ``lane``; unconfigured lanes get :data:`DEFAULT_LANE_LIMIT`."""
        with self._lock:
            return int(self._lane_limits.get(str(lane), DEFAULT_LANE_LIMIT))

    def lane_limits(self) -> dict[str, int]:
        with self._lock:
            return dict(self._lane_limits)

    def set_lane_limit(self, lane: str, limit: int) -> dict[str, int]:
        """Set (or add) a lane cap. Raises :class:`JobBadRequest` on a bad value."""
        key = str(lane or "").strip()
        if not _LANE_RE.match(key):
            raise JobBadRequest("invalid_lane", "lane %r is not a valid lane name" % lane)
        value = _validate_lane_limit(limit, lane=key)
        with self._lock:
            self._lane_limits[key] = value
            return dict(self._lane_limits)

    # -- database -------------------------------------------------------------

    def _open_db(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            timeout=5.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        self._conn = conn
        self._db_open = True

    def _close_db(self) -> None:
        conn, self._conn = self._conn, None
        self._db_open = False
        if conn is not None:
            try:
                conn.close()
            except Exception:  # pragma: no cover - defensive
                pass

    def _init_schema(self) -> None:
        with self._lock:
            self._require_conn().executescript(SCHEMA_SQL)

    def _require_conn(self) -> sqlite3.Connection:
        if not self._db_open or self._conn is None:
            raise JobError(503, "runner_unavailable", "job runner database is closed")
        return self._conn

    def journal_mode(self) -> str:
        """Current SQLite journal mode (``wal`` in normal operation)."""
        with self._lock:
            cur = self._require_conn().execute("PRAGMA journal_mode;")
            row = cur.fetchone()
            return str(row[0]) if row else ""

    # -- handler registry -----------------------------------------------------

    def register_handler(
        self,
        kind: str,
        fn: HandlerFn,
        *,
        default_lane: str | None = None,
        overwrite: bool = False,
    ) -> None:
        """Register ``fn`` for job ``kind``.

        ``default_lane`` is the lane jobs of this kind land in when the caller does
        not name one. Re-registering an existing kind needs ``overwrite=True``.
        """
        key = _coerce_str(kind, name="kind", pattern=_JOB_KIND_RE, maximum=96)
        if key is None:  # pragma: no cover - _coerce_str raises instead
            raise JobBadRequest("invalid_kind", "kind is required")
        if not callable(fn):
            raise JobBadRequest("invalid_handler", "handler for %s must be callable" % key)
        lane = self._validate_lane(default_lane)
        with self._lock:
            if key in self._handlers and not overwrite:
                raise JobConflict(
                    "handler_exists", "a handler for %s is already registered" % key
                )
            self._handlers[key] = fn
            if lane:
                self._handler_lanes[key] = lane
            else:
                self._handler_lanes.pop(key, None)

    def register_prefix_handler(self, prefix: str, fn: HandlerFn, *, overwrite: bool = False) -> None:
        """Register a catch-all handler for every kind starting with ``prefix``.

        This is the plugin hook: a plugin layer registers ``"plugin:"`` once and
        every ``plugin:<id>:<method>`` job routes to it without touching this
        module. Exact registrations always win over prefix ones.
        """
        key = str(prefix or "").strip()
        if not _PREFIX_RE.match(key):
            raise JobBadRequest("invalid_prefix", "prefix %r is not a valid kind prefix" % prefix)
        if not callable(fn):
            raise JobBadRequest("invalid_handler", "handler for prefix %s must be callable" % key)
        with self._lock:
            for i, (existing, _fn) in enumerate(self._prefix_handlers):
                if existing == key:
                    if not overwrite:
                        raise JobConflict(
                            "prefix_handler_exists", "prefix %s is already registered" % key
                        )
                    self._prefix_handlers[i] = (key, fn)
                    return
            self._prefix_handlers.append((key, fn))

    def has_handler(self, kind: str) -> bool:
        """True when an exact or prefix handler can run ``kind``."""
        key = str(kind or "")
        with self._lock:
            if key in self._handlers:
                return True
            return any(key.startswith(prefix) for prefix, _ in self._prefix_handlers)

    def registered_kinds(self) -> list[str]:
        with self._lock:
            return sorted(self._handlers)

    def _validate_lane(self, lane: Any) -> str | None:
        if lane is None:
            return None
        key = str(lane).strip()
        if not _LANE_RE.match(key):
            raise JobBadRequest("invalid_lane", "lane %r is not a valid lane name" % lane)
        return key

    def _resolve_handler(self, kind: str) -> HandlerFn | None:
        with self._lock:
            fn = self._handlers.get(kind)
            if fn is not None:
                return fn
            for prefix, pfn in self._prefix_handlers:
                if kind.startswith(prefix):
                    return pfn
        return None

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        """Start (or resume) the dispatcher thread."""
        with self._lock:
            if self._stopped:
                raise JobConflict("runner_stopped", "this job runner has been stopped")
            thr = self._dispatcher_thread
            if thr is not None and thr.is_alive():
                return
            self._stop_event.clear()
            self._wake.clear()
            thr = threading.Thread(
                target=self._dispatcher_loop,
                name="job-runner-dispatcher",
                daemon=True,
            )
            self._dispatcher_thread = thr
            thr.start()
            self._wake.set()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop dispatching, join live threads and close the database.

        Idempotent. Joining happens under one shared deadline so a stuck handler
        cannot make ``stop()`` wait per thread. Closing the connection releases
        the ``.db`` / ``.db-wal`` handles, which is what lets a Windows temp dir
        delete cleanly afterwards.
        """
        wait_s = float(timeout)
        if wait_s != wait_s or wait_s < 0:
            wait_s = 5.0
        with self._lock:
            already = self._stopped and self._conn is None
            self._stopped = True
            self._stop_event.set()
            self._wake.set()
            threads: list[threading.Thread] = []
            if self._dispatcher_thread is not None:
                threads.append(self._dispatcher_thread)
            threads.extend(list(self._workers.values()))
            timers = list(self._timers.values())
            self._timers.clear()
            sentinels = [entry[1] for entry in self._subscribers.values()]
            self._subscribers.clear()
        if already:
            return
        for timer in timers:
            try:
                timer.cancel()
            except Exception:
                pass
        # Wake every SSE stream before joining threads: a stream parked in
        # q.get() exits on the sentinel instead of burning the shared deadline.
        for q in sentinels:
            _put_bounded(q, None)
        current = threading.current_thread()
        deadline = time.monotonic() + wait_s
        for thread in threads:
            if thread is current:
                continue
            remaining = max(0.0, deadline - time.monotonic())
            try:
                thread.join(remaining)
            except RuntimeError:  # pragma: no cover - already joined
                pass
        with self._lock:
            self._workers.clear()
            self._close_db()

    def wait_for_job(self, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
        """Block until ``job_id`` reaches a terminal status or ``timeout`` elapses.

        Returns the last snapshot either way; check ``status`` to tell them apart.
        """
        jid = self._validate_job_id(job_id)
        deadline = time.monotonic() + max(0.0, float(timeout))
        last = self.get_job(jid)
        while str(last.get("status")) not in TERMINAL_JOB_STATUSES:
            if time.monotonic() >= deadline:
                break
            time.sleep(min(0.05, max(0.005, deadline - time.monotonic())))
            last = self.get_job(jid)
        return last

    # -- enqueue / query ------------------------------------------------------

    @staticmethod
    def _validate_job_id(job_id: Any) -> str:
        raw = str(job_id or "").strip()
        if not _JOB_ID_RE.match(raw):
            raise JobBadRequest("invalid_job_id", "job id %r is not a valid job id" % raw)
        return raw

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        lane: str | None = None,
        priority: int = 100,
        max_retries: int = 3,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 60.0,
        timeout_s: float | None = 300.0,
        idempotency_key: str | None = None,
        owner_kind: str = "core",
        plugin_id: str | None = None,
    ) -> dict[str, Any]:
        """Queue a job and return its record.

        An ``idempotency_key`` shared with an already active (``queued`` or
        ``running``) job returns that job instead of creating a second one.
        """
        job_kind = _coerce_str(kind, name="kind", pattern=_JOB_KIND_RE, maximum=96)
        if job_kind is None:  # pragma: no cover - _coerce_str raises instead
            raise JobBadRequest("invalid_kind", "kind is required")
        with self._lock:
            if not self.has_handler(job_kind):
                raise JobBadRequest(
                    "unknown_job_kind", "no handler is registered for %s" % job_kind
                )

            body = {} if payload is None else payload
            if not isinstance(body, dict):
                raise JobBadRequest("invalid_payload", "payload must be a JSON object")
            try:
                payload_json = json.dumps(
                    body, ensure_ascii=False, sort_keys=True, allow_nan=False
                )
            except (TypeError, ValueError) as exc:
                raise JobBadRequest(
                    "invalid_payload", "payload is not JSON serializable: %s" % exc
                ) from exc
            if len(payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
                raise JobBadRequest(
                    "payload_too_large", "payload exceeds %d bytes" % MAX_PAYLOAD_BYTES
                )

            lane_name = self._resolve_lane(lane, job_kind)
            prio = _coerce_int(priority, name="priority", minimum=-_MAX_PRIORITY, maximum=_MAX_PRIORITY)
            retries = _coerce_int(
                max_retries, name="max_retries", minimum=0, maximum=_MAX_RETRIES_CAP
            )
            base_s = _coerce_float(
                backoff_base_s, name="backoff_base_s", minimum=0.0, maximum=_MAX_BACKOFF_S
            )
            max_backoff = _coerce_float(
                backoff_max_s, name="backoff_max_s", minimum=0.0, maximum=_MAX_BACKOFF_S
            )
            timeout = _coerce_float(
                timeout_s,
                name="timeout_s",
                minimum=0.001,
                maximum=_MAX_TIMEOUT_S,
                allow_none=True,
            )
            idem = _coerce_str(
                idempotency_key,
                name="idempotency_key",
                pattern=_IDEMPOTENCY_KEY_RE,
                maximum=128,
                allow_none=True,
            )
            owner = _coerce_str(owner_kind, name="owner_kind", pattern=_OWNER_KIND_RE, maximum=32)
            plugin = _coerce_str(
                plugin_id, name="plugin_id", pattern=_PLUGIN_ID_RE, maximum=64, allow_none=True
            )

            if idem:
                existing = self._find_active_by_idempotency_key(idem)
                if existing is not None:
                    return existing

            job_id = "job_" + uuid.uuid4().hex[:12]
            now = _utc_now_iso()
            try:
                self._require_conn().execute(
                    "INSERT INTO jobs (id, kind, lane, payload_json, status, priority, attempt, "
                    "max_retries, backoff_base_s, backoff_max_s, timeout_s, idempotency_key, "
                    "owner_kind, plugin_id, created_at, next_run_at) "
                    "VALUES (?, ?, ?, ?, 'queued', ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        job_kind,
                        lane_name,
                        payload_json,
                        prio,
                        retries,
                        float(base_s or 0.0),
                        float(max_backoff or 0.0),
                        timeout,
                        idem,
                        owner,
                        plugin,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                # Lost the idempotency race: hand back the winner's record.
                winner = self._find_active_by_idempotency_key(idem) if idem else None
                if winner is not None:
                    return winner
                raise JobConflict("job_enqueue_failed", "job could not be queued") from None

            rec = self._row_to_dict(self._fetch_row(job_id))
            self._publish("job.queued", {"job": rec})
            self._wake.set()
            return rec

    def _resolve_lane(self, lane: Any, kind: str) -> str:
        if lane is None:
            with self._lock:
                default = self._handler_lanes.get(kind)
            return str(default) if default else "default"
        name = str(lane).strip()
        if not _LANE_RE.match(name):
            raise JobBadRequest("invalid_lane", "lane %r is not a valid lane name" % lane)
        return name

    def _find_active_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        cur = self._require_conn().execute(
            "SELECT * FROM jobs WHERE idempotency_key = ? AND status IN ('queued', 'running') "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (key,),
        )
        row = cur.fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_job(self, job_id: str) -> dict[str, Any]:
        """One job record; raises :class:`JobNotFound` when the id is unknown."""
        jid = self._validate_job_id(job_id)
        with self._lock:
            row = self._fetch_row(jid)
        if row is None:
            raise JobNotFound("job_not_found", "no job %s" % jid)
        return self._row_to_dict(row)

    def list_jobs(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Filtered job list plus totals, per-status counts and lane caps."""
        with self._lock:
            where: list[str] = []
            args: list[Any] = []
            if status is not None:
                wanted = str(status).strip()
                if wanted not in JOB_STATUSES:
                    raise JobBadRequest(
                        "invalid_status", "status must be one of %s" % ", ".join(JOB_STATUSES)
                    )
                where.append("status = ?")
                args.append(wanted)
            if lane is not None:
                lane_name = str(lane).strip()
                if not _LANE_RE.match(lane_name):
                    raise JobBadRequest(
                        "invalid_lane", "lane %r is not a valid lane name" % lane
                    )
                where.append("lane = ?")
                args.append(lane_name)
            if kind is not None:
                where.append("kind = ?")
                args.append(str(kind).strip())
            clause = ("WHERE " + " AND ".join(where)) if where else ""

            lim = _coerce_int(limit, name="limit", minimum=1, maximum=500)
            off = _coerce_int(offset, name="offset", minimum=0, maximum=10_000_000)
            conn = self._require_conn()

            total = int(conn.execute("SELECT COUNT(*) FROM jobs %s" % clause, tuple(args)).fetchone()[0])
            counts_row = conn.execute(
                "SELECT status, COUNT(*) FROM jobs %s GROUP BY status" % clause, tuple(args)
            ).fetchall()
            rows = conn.execute(
                "SELECT * FROM jobs %s ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?" % clause,
                tuple(args) + (lim, off),
            ).fetchall()

            counts = {name: 0 for name in JOB_STATUSES}
            for row in counts_row:
                counts[str(row[0])] = int(row[1])
            return {
                "jobs": [self._row_to_dict(row) for row in rows],
                "total": total,
                "lane_limits": dict(self._lane_limits),
                "counts": counts,
            }

    def _fetch_row(self, job_id: str) -> sqlite3.Row | None:
        cur = self._require_conn().execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return cur.fetchone()

    def _row_to_dict(self, row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            return {}
        rec = dict(row)
        rec["payload"] = _loads_json(rec.pop("payload_json", None), {})
        rec["result"] = _loads_json(rec.pop("result_json", None), None)
        rec["timeout_s"] = float(row["timeout_s"]) if row["timeout_s"] is not None else None
        rec["cancel_requested"] = bool(int(rec.get("cancel_requested") or 0))
        rec["progress_pct"] = int(rec.get("progress_pct") or 0)
        rec["attempt"] = int(rec.get("attempt") or 0)
        rec["max_retries"] = int(rec.get("max_retries") or 0)
        rec["priority"] = int(rec.get("priority") or 0)
        return rec

    # -- cancel / retry -------------------------------------------------------

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        """Cancel a queued job at once, or ask a running one to stop.

        A job that already reached a terminal status raises :class:`JobConflict`
        (HTTP 409).
        """
        jid = self._validate_job_id(job_id)
        with self._lock:
            row = self._fetch_row(jid)
            if row is None:
                raise JobNotFound("job_not_found", "no job %s" % jid)
            status = str(row["status"])
            if status in TERMINAL_JOB_STATUSES:
                raise JobConflict(
                    "job_already_terminal",
                    "job %s is already %s" % (jid, status),
                    extra={"status": status},
                )
            if status == "queued":
                cur = self._require_conn().execute(
                    "UPDATE jobs SET status = 'cancelled', cancel_requested = 1, finished_at = ?, "
                    "error = COALESCE(error, 'cancelled_before_start') "
                    "WHERE id = ? AND status = 'queued'",
                    (_utc_now_iso(), jid),
                )
                rec = self._row_to_dict(self._fetch_row(jid))
                if cur.rowcount == 1:
                    self._publish("job.cancelled", {"job": rec})
                return rec
            # Running: flag it; the worker finalises on its next check.
            self._require_conn().execute(
                "UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND status = 'running'", (jid,)
            )
            self._cancel_requested.add(jid)
            rec = self._row_to_dict(self._fetch_row(jid))
            self._publish("job.cancel_requested", {"job": rec})
            return rec

    def retry_job(self, job_id: str) -> dict[str, Any]:
        """Requeue a ``failed``, ``dead_letter`` or ``cancelled`` job from scratch."""
        jid = self._validate_job_id(job_id)
        with self._lock:
            row = self._fetch_row(jid)
            if row is None:
                raise JobNotFound("job_not_found", "no job %s" % jid)
            status = str(row["status"])
            if status not in ("failed", "dead_letter", "cancelled"):
                raise JobConflict(
                    "job_not_retryable",
                    "job %s is %s; only failed, dead_letter or cancelled jobs can be retried"
                    % (jid, status),
                    extra={"status": status},
                )
            now = _utc_now_iso()
            try:
                cur = self._require_conn().execute(
                    "UPDATE jobs SET status = 'queued', attempt = 0, cancel_requested = 0, "
                    "error = NULL, result_json = NULL, progress_pct = 0, progress_msg = '', "
                    "next_run_at = ?, finished_at = NULL, started_at = NULL "
                    "WHERE id = ? AND status IN ('failed', 'dead_letter', 'cancelled')",
                    (now, jid),
                )
            except sqlite3.IntegrityError:
                # The partial unique index on active idempotency keys rejects the
                # requeue while another job still holds the same key: that is a
                # 409, not a leaked 500.
                raise JobConflict(
                    "idempotency_key_active",
                    "another active job already holds the idempotency key of job %s" % jid,
                ) from None
            if cur.rowcount != 1:
                raise JobConflict(
                    "job_not_retryable",
                    "job %s is no longer retryable" % jid,
                )
            self._cancel_requested.discard(jid)
            rec = self._row_to_dict(self._fetch_row(jid))
            self._publish("job.queued", {"job": rec})
            self._wake.set()
            return rec

    # -- progress / cancellation plumbing -------------------------------------

    def _is_cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancel_requested

    def _record_progress(self, job_id: str, pct: int, message: str) -> dict[str, Any] | None:
        """Persist progress for a running job and broadcast ``job.progress``."""
        with self._lock:
            if not self._db_open:
                return None
            cur = self._require_conn().execute(
                "UPDATE jobs SET progress_pct = ?, progress_msg = ? "
                "WHERE id = ? AND status = 'running'",
                (pct, message, job_id),
            )
            if cur.rowcount != 1:
                return None
            rec = self._row_to_dict(self._fetch_row(job_id))
            self._publish(
                "job.progress",
                {"job": rec, "progress_pct": pct, "progress_msg": message},
            )
            return rec

    # -- crash recovery -------------------------------------------------------

    def recover_crashed_jobs(self) -> dict[str, int]:
        """Reconcile rows left ``running`` by an unclean exit.

        Called once from ``__init__``. A row whose cancel flag was already set is
        finished as ``cancelled``; one with retries left goes back to ``queued``;
        an exhausted one becomes ``dead_letter``.
        """
        counts = {"requeued": 0, "dead_letter": 0, "cancelled": 0}
        with self._lock:
            now = _utc_now_iso()
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT id, attempt, max_retries, cancel_requested "
                "FROM jobs WHERE status = 'running'"
            ).fetchall()
            for row in rows:
                jid = str(row["id"])
                attempt = int(row["attempt"] or 0)
                max_retries = int(row["max_retries"] or 0)
                if int(row["cancel_requested"] or 0):
                    conn.execute(
                        "UPDATE jobs SET status = 'cancelled', finished_at = ?, "
                        "error = COALESCE(error, 'recovered_after_crash') "
                        "WHERE id = ? AND status = 'running'",
                        (now, jid),
                    )
                    counts["cancelled"] += 1
                    recovery = "cancelled"
                elif attempt <= max_retries:
                    conn.execute(
                        "UPDATE jobs SET status = 'queued', next_run_at = ?, "
                        "error = 'recovered_after_crash' WHERE id = ? AND status = 'running'",
                        (now, jid),
                    )
                    counts["requeued"] += 1
                    recovery = "requeued"
                else:
                    conn.execute(
                        "UPDATE jobs SET status = 'dead_letter', finished_at = ?, "
                        "error = 'recovered_after_crash_exhausted' "
                        "WHERE id = ? AND status = 'running'",
                        (now, jid),
                    )
                    counts["dead_letter"] += 1
                    recovery = "dead_letter"
                rec = self._row_to_dict(self._fetch_row(jid))
                self._publish("job.recovered", {"job": rec, "recovery": recovery})
            self._wake.set()
        return counts

    # -- dispatch -------------------------------------------------------------

    def _notify(self) -> None:
        self._wake.set()

    def _dispatcher_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                claimed = self._dispatch_once()
            except Exception:  # pragma: no cover - the dispatcher must never die
                claimed = 0
            if claimed:
                continue
            self._wake.wait(self._poll_interval_s)
            self._wake.clear()

    def _dispatch_once(self) -> int:
        """Claim every eligible queued job that fits its lane cap. Returns the count."""
        claimed = 0
        with self._lock:
            if self._stopped or not self._db_open:
                return 0
            now = _utc_now_iso()
            conn = self._require_conn()
            running_by_lane = {
                str(row[0]): int(row[1])
                for row in conn.execute(
                    "SELECT lane, COUNT(*) FROM jobs WHERE status = 'running' GROUP BY lane"
                ).fetchall()
            }
            # A handler that ignored its timeout keeps its worker thread alive
            # after the row left 'running'; the lane stays blocked until that
            # thread exits, so occupancy is the max of the two counts.
            for lane_name, live in self._active_lane_threads.items():
                if int(live) > int(running_by_lane.get(lane_name, 0)):
                    running_by_lane[lane_name] = int(live)
            rows = conn.execute(
                "SELECT id, lane FROM jobs WHERE status = 'queued' "
                "AND (next_run_at IS NULL OR next_run_at <= ?) "
                "ORDER BY priority ASC, created_at ASC, rowid ASC",
                (now,),
            ).fetchall()
            for row in rows:
                if self._stop_event.is_set():
                    break
                jid = str(row["id"])
                lane = str(row["lane"] or "default")
                limit = int(self._lane_limits.get(lane, DEFAULT_LANE_LIMIT))
                if int(running_by_lane.get(lane, 0)) >= limit:
                    continue
                cur = conn.execute(
                    "UPDATE jobs SET status = 'running', started_at = ?, attempt = attempt + 1 "
                    "WHERE id = ? AND status = 'queued'",
                    (now, jid),
                )
                if cur.rowcount != 1:
                    continue
                running_by_lane[lane] = int(running_by_lane.get(lane, 0)) + 1
                self._active_lane_threads[lane] = self._active_lane_threads.get(lane, 0) + 1
                self._cancel_requested.discard(jid)
                try:
                    self._spawn_worker(jid)
                except Exception:
                    # The worker never started, so its finally block will never
                    # run: hand the lane slot back before propagating.
                    held = int(self._active_lane_threads.get(lane, 0)) - 1
                    if held > 0:
                        self._active_lane_threads[lane] = held
                    else:
                        self._active_lane_threads.pop(lane, None)
                    raise
                claimed += 1
        return claimed

    def _spawn_worker(self, job_id: str) -> None:
        thread = threading.Thread(
            target=self._run_job,
            args=(job_id,),
            name="job-runner-%s" % job_id,
            daemon=True,
        )
        self._workers[job_id] = thread
        thread.start()

    def _run_job(self, job_id: str) -> None:
        timer: threading.Timer | None = None
        lane: str | None = None
        try:
            with self._lock:
                row = self._fetch_row(job_id)
                if row is None:
                    return
                # The lane is read before the status check so the finally block
                # can always release the lane slot this worker was counted in.
                lane = str(row["lane"] or "default")
                if str(row["status"]) != "running":
                    return
                spec = dict(row)
                timeout_s = spec.get("timeout_s")
                if timeout_s is not None and float(timeout_s) > 0:
                    timer = threading.Timer(
                        float(timeout_s), self._on_job_timeout, args=(job_id,)
                    )
                    timer.daemon = True
                    self._timers[job_id] = timer
                    timer.start()

            kind = str(spec["kind"])
            handler = self._resolve_handler(kind)
            if handler is None:
                self._finalize(
                    job_id,
                    "failed",
                    error="no handler registered for %s" % kind,
                )
                return

            ctx = JobContext(
                runner=self,
                job_id=job_id,
                kind=kind,
                lane=lane,
                payload=_loads_json(spec.get("payload_json"), {}),
                attempt=int(spec.get("attempt") or 0),
                max_retries=int(spec.get("max_retries") or 0),
            )
            try:
                result = handler(ctx)
            except JobCancelledError:
                self._finalize(job_id, "cancelled", error="cancelled")
                return
            except PermanentJobError as exc:
                self._finalize(
                    job_id,
                    "failed",
                    error=_sanitize_error_text(str(exc.message or exc) or "permanent failure"),
                )
                return
            except Exception as exc:  # noqa: BLE001 - handler errors are data
                self._handle_failure(job_id, spec, exc)
                return

            if self._is_cancel_requested(job_id):
                self._finalize(job_id, "cancelled", error="cancelled")
                return
            self._finalize(
                job_id,
                "succeeded",
                result_json=_dumps_json(result),
                progress_pct=100,
                progress_msg="complete",
            )
        except Exception:  # pragma: no cover - a worker must never take the runner down
            pass
        finally:
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            with self._lock:
                self._timers.pop(job_id, None)
                self._workers.pop(job_id, None)
                # Release the lane slot only now: a handler that ignored its
                # timeout keeps the lane occupied until this thread exits.
                if lane is not None:
                    held = int(self._active_lane_threads.get(lane, 0)) - 1
                    if held > 0:
                        self._active_lane_threads[lane] = held
                    else:
                        self._active_lane_threads.pop(lane, None)

    def _handle_failure(
        self,
        job_id: str,
        spec: dict[str, Any],
        exc: BaseException,
    ) -> None:
        """Retry with exponential backoff, or dead-letter when retries run out."""
        max_retries = int(spec.get("max_retries") or 0)
        attempt = int(spec.get("attempt") or 0)
        message = _sanitize_error_text("%s: %s" % (type(exc).__name__, exc))
        with self._lock:
            if self._is_cancel_requested(job_id):
                self._finalize(job_id, "cancelled", error="cancelled")
                return
            if attempt <= max_retries:
                base = float(spec.get("backoff_base_s") or 0.0)
                raw_cap = spec.get("backoff_max_s")
                cap = None if raw_cap is None else float(raw_cap)
                # Clamp the exponent so a huge attempt count cannot build an
                # astronomically large intermediate, then clamp the delay so
                # _iso_in_seconds() can never overflow timedelta. A 0.0 cap is
                # a real cap (immediate retry), not "unset".
                exponent = min(max(0, int(attempt) - 1), 30)
                delay = base * float(2 ** exponent)
                if cap is not None:
                    delay = min(cap, delay)
                delay = min(delay, _MAX_BACKOFF_S)
                next_run = _iso_in_seconds(delay)
                cur = self._require_conn().execute(
                    "UPDATE jobs SET status = 'queued', next_run_at = ?, error = ?, "
                    "progress_pct = 0, progress_msg = '' WHERE id = ? AND status = 'running'",
                    (next_run, message, job_id),
                )
                if cur.rowcount != 1:
                    return
                rec = self._row_to_dict(self._fetch_row(job_id))
                self._publish(
                    "job.retry_scheduled",
                    {
                        "job": rec,
                        "attempt": attempt,
                        "max_retries": max_retries,
                        "retry_in_s": delay,
                    },
                )
                self._notify()
                return
            if max_retries > 0:
                self._finalize(
                    job_id, "dead_letter", error=message, publish="job.dead_letter"
                )
            else:
                self._finalize(job_id, "failed", error=message, publish="job.failed")

    def _on_job_timeout(self, job_id: str) -> None:
        """Wall-clock timeout: ask the handler to stop and fail the job."""
        with self._lock:
            if not self._db_open:
                return
            row = self._fetch_row(job_id)
            if row is None or str(row["status"]) != "running":
                return
            self._cancel_requested.add(job_id)
            self._finalize(
                job_id,
                "failed",
                error="job exceeded its timeout_s budget",
                publish="job.failed",
            )

    def _finalize(
        self,
        job_id: str,
        status: str,
        *,
        result_json: str | None = None,
        error: str | None = None,
        progress_pct: int | None = None,
        progress_msg: str | None = None,
        publish: str | None = None,
    ) -> bool:
        """Move a running job to ``status``.

        The update is conditional on the row still being ``running``, so a timeout
        that already finalised the job wins and a late worker result is dropped
        instead of resurrecting it. Lane occupancy is derived from the database, so
        there is no counter here to leak. Returns True when this call owned the
        transition.
        """
        with self._lock:
            if not self._db_open:
                return False
            sets = ["status = ?", "finished_at = ?", "error = ?"]
            args: list[Any] = [status, _utc_now_iso(), error]
            if result_json is not None:
                sets.append("result_json = ?")
                args.append(result_json)
            if progress_pct is not None:
                sets.append("progress_pct = ?")
                args.append(int(progress_pct))
            if progress_msg is not None:
                sets.append("progress_msg = ?")
                args.append(progress_msg)
            args.append(job_id)
            cur = self._require_conn().execute(
                "UPDATE jobs SET %s WHERE id = ? AND status = 'running'" % ", ".join(sets),
                tuple(args),
            )
            if cur.rowcount != 1:
                return False
            self._cancel_requested.discard(job_id)
            rec = self._row_to_dict(self._fetch_row(job_id))
            event = publish or ("job." + status)
            self._publish(event, {"job": rec})
            return True

    # -- SSE pub/sub ----------------------------------------------------------

    def subscribe(self, *, job_id: str | None = None) -> tuple[str, "queue.Queue[Any]"]:
        """Register a live subscriber; returns ``(sub_id, queue)``.

        ``job_id`` narrows the feed to one job; ``None`` receives every event.
        Past :data:`MAX_SUBSCRIBERS` the oldest subscriber is dropped and woken
        with a ``None`` sentinel so its stream exits instead of leaking a thread
        behind a queue nobody reads again. Each queue is bounded and drops its
        oldest entry on overflow, so a stalled client can never block a worker.
        Raises :class:`JobConflict` once the runner has stopped.
        """
        filter_id: str | None = None
        if job_id is not None:
            filter_id = self._validate_job_id(job_id)
        sub_id = "sub_" + uuid.uuid4().hex[:12]
        q: queue.Queue[Any] = queue.Queue(maxsize=MAX_SUBSCRIBER_QUEUE)
        evicted: list["queue.Queue[Any]"] = []
        with self._lock:
            if self._stopped:
                raise JobConflict("runner_stopped", "this job runner has been stopped")
            self._subscribers[sub_id] = (filter_id, q)
            while len(self._subscribers) > MAX_SUBSCRIBERS:
                oldest = next(iter(self._subscribers))
                entry = self._subscribers.pop(oldest, None)
                if entry is not None:
                    evicted.append(entry[1])
        # Wake the evicted streams outside the lock: without the sentinel their
        # loops would poll an abandoned queue until the runner stops.
        for stale in evicted:
            _put_bounded(stale, None)
        return sub_id, q

    def unsubscribe(self, sub_id: str) -> None:
        """Drop a subscriber and wake its stream loop with a ``None`` sentinel."""
        key = str(sub_id or "")
        with self._lock:
            entry = self._subscribers.pop(key, None)
        if entry is not None:
            _put_bounded(entry[1], None)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def _publish(self, event_name: str, payload: dict[str, Any]) -> None:
        """Fan ``event_name`` out to every matching subscriber queue."""
        with self._lock:
            targets = [
                q
                for filter_id, q in self._subscribers.values()
                if filter_id is None or filter_id == (payload.get("job") or {}).get("id")
            ]
        item = {"type": event_name, "at": _utc_now_iso(), **payload}
        for q in targets:
            _put_bounded(q, item)


# --- process-level singleton --------------------------------------------------

_DEFAULT_RUNNER: JobRunner | None = None
_DEFAULT_RUNNER_LOCK = threading.RLock()


def get_default_job_runner(*, auto_start: bool = True) -> JobRunner:
    """The process-wide runner, created on first use."""
    global _DEFAULT_RUNNER
    with _DEFAULT_RUNNER_LOCK:
        if _DEFAULT_RUNNER is None:
            _DEFAULT_RUNNER = JobRunner(auto_start=auto_start)
        elif auto_start and not _DEFAULT_RUNNER.is_running and not _DEFAULT_RUNNER.is_stopped:
            _DEFAULT_RUNNER.start()
        return _DEFAULT_RUNNER


def reset_default_job_runner(*, stop: bool = True) -> None:
    """Stop and forget the process-wide runner (test isolation hook)."""
    global _DEFAULT_RUNNER
    with _DEFAULT_RUNNER_LOCK:
        runner, _DEFAULT_RUNNER = _DEFAULT_RUNNER, None
    if runner is not None and stop:
        try:
            runner.stop()
        except Exception:  # pragma: no cover - defensive
            pass