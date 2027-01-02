#!/usr/bin/env python3
"""WolfePack Public Website Production HTTP Server (`site/server.py`).

Zero-dependency Python 3.13 stdlib server (`ThreadingHTTPServer` + `sqlite3`):
  - Serves compiled static assets & clean routes from `site/dist/`
  - Gzip compression for text/HTML/CSS/JS/SVG/JSON + Cache-Control + Security headers
  - `GET /healthz` returning `200 {"ok": true, ...}`
  - `POST /api/waitlist` with strict email validation, honeypot, per-IP sliding-window
    rate limiter (`X-Forwarded-For` aware), atomic SQLite persistence (`UNIQUE(email)`),
    structured single-line JSON `WAITLIST_SIGNUP` stdout log, and non-blocking optional
    `WAITLIST_WEBHOOK_URL` forwarder
  - `GET /api/waitlist/export` gated by constant-time `WAITLIST_ADMIN_TOKEN` Bearer auth
    (503 when unset, 401 when missing/wrong; JSON or `?format=csv`)
  - Live commit velocity ticker: `GET /api/ticker`, bounded SSE `GET /api/ticker/stream`,
    and HMAC-verified `POST /api/github/push-webhook` (privacy-safe: counts & timestamps only)
  - Founder Mode copy editing (wp-643.40, logic in `site/copy_editor.py`):
    `GET /api/admin/copy-edit/status` and `POST /api/admin/copy-edit` gated by
    constant-time `SITE_EDITOR_TOKEN` Bearer auth (503 when unset, 401 when
    missing/wrong) + per-IP sliding-window rate limit; loopback-only
    `--local-edit` mode patches `site/content/*.json` and rebuilds `site/dist`
  - Founder Mode Markdown quick-edit (wp-643.41, same guards): `GET`/`POST
    /api/admin/copy-edit/markdown` reads & publishes the allow-listed `.md`
    sources of /blog, /docs and /concepts pages via GitHub PR/commit, or
    atomically + rebuild under loopback `--local-edit`
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import hmac
import importlib.util
import io
import json
import mimetypes
import os
import pathlib
import queue
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


SITE_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_DIST_DIR = SITE_DIR / "dist"
DEFAULT_DB_PATH = pathlib.Path("./data/waitlist.db")
DEFAULT_SITE_BASE_URL = "https://wolfepack.dev"


def _load_copy_editor_module() -> Any:
    """Load `site/copy_editor.py` (Founder Mode Phase 2, wp-643.40) by path.

    Path-based loading keeps `server.py` runnable from any working directory
    and under the importlib-based test harnesses, without touching `sys.path`.
    """
    spec = importlib.util.spec_from_file_location(
        "wolfepack_site_copy_editor", SITE_DIR / "copy_editor.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("site/copy_editor.py could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


copy_editor = _load_copy_editor_module()

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

MAX_WAITLIST_BODY_BYTES = 8 * 1024
MAX_WEBHOOK_BODY_BYTES = 512 * 1024
MAX_EMAIL_LEN = 254
MAX_ROLE_LEN = 120
MAX_STACK_LEN = 240
MAX_RATE_LIMIT_BUCKETS = 4096
MAX_TICKER_SSE_CLIENTS = 64
MAX_TICKER_SSE_QUEUE = 16
MAX_TICKER_DEDUPE_SHAS = 2000
DEFAULT_TICKER_KEEPALIVE_S = 25.0
DEFAULT_TICKER_SINCE_ISO = "2026-12-17T04:17:32Z"

# Strict practical email validation (no whitespace, control chars, or consecutive dots)
_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

COMPRESSIBLE_EXTS = frozenset({
    ".html", ".css", ".js", ".svg", ".json", ".txt", ".xml", ".csv",
})

BASE_URL_REWRITE_EXTS = frozenset({".html", ".xml", ".txt", ".json"})

EXTRA_MIME_TYPES = {
    ".svg": "image/svg+xml; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


def normalize_base_url(raw: str | None) -> str:
    """Normalize and validate an explicit `SITE_BASE_URL` override."""
    cleaned = (raw or "").strip().rstrip("/")
    if not cleaned:
        return DEFAULT_SITE_BASE_URL
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid SITE_BASE_URL: {raw!r}")
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"

SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    (
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; font-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    ),
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_iso_utc(raw: str | None) -> str:
    dt = _parse_iso_utc(raw)
    return _format_iso_utc(dt) if dt is not None else ""


def _newer_iso_utc(a: str, b: str) -> str:
    dt_a = _parse_iso_utc(a)
    dt_b = _parse_iso_utc(b)
    if dt_a and dt_b:
        return _format_iso_utc(dt_a if dt_a >= dt_b else dt_b)
    if dt_a:
        return _format_iso_utc(dt_a)
    if dt_b:
        return _format_iso_utc(dt_b)
    return utc_now_iso()


def compute_commits_per_day(
    count: int,
    since_iso: str,
    now_dt: datetime | None = None,
) -> float:
    since_dt = _parse_iso_utc(since_iso) or _parse_iso_utc(DEFAULT_TICKER_SINCE_ISO)
    assert since_dt is not None
    ref_dt = now_dt.astimezone(timezone.utc) if now_dt is not None else datetime.now(timezone.utc)
    elapsed_days = max(1.0, (ref_dt - since_dt).total_seconds() / 86400.0)
    return round(max(0, int(count)) / elapsed_days, 1)


def validate_and_normalize_email(raw: Any) -> str | None:
    """Validate and normalize an email address, returning lowercase email or None."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned or len(cleaned) > MAX_EMAIL_LEN:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return None
    if ".." in cleaned:
        return None
    local, _, domain = cleaned.partition("@")
    if not local or not domain or local.startswith(".") or local.endswith("."):
        return None
    if not _EMAIL_RE.match(cleaned):
        return None
    return cleaned


def sanitize_optional_field(raw: Any, max_len: int) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raw = str(raw)
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw).strip()
    return cleaned[:max_len]


def _csv_safe(value: str) -> str:
    """Neutralize spreadsheet formula injection in exported CSV cells."""
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


class SlidingWindowRateLimiter:
    """Thread-safe in-memory per-IP sliding-window rate limiter."""

    def __init__(
        self,
        max_requests: int = 5,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1.0, float(window_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str) -> tuple[bool, int]:
        """Return `(allowed, retry_after_seconds)` for the given client IP key."""
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            if len(self._buckets) > MAX_RATE_LIMIT_BUCKETS:
                stale = [
                    k for k, q in self._buckets.items()
                    if not q or q[-1] <= cutoff
                ]
                for k in stale:
                    del self._buckets[k]
                if len(self._buckets) > MAX_RATE_LIMIT_BUCKETS:
                    self._buckets.clear()

            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0


class WaitlistStore:
    """Atomic SQLite store for Early Access waitlist signups."""

    def __init__(self, db_path: pathlib.Path) -> None:
        self.db_path = pathlib.Path(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS waitlist (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email TEXT NOT NULL UNIQUE,
                        role TEXT NOT NULL DEFAULT '',
                        stack TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        ip_hash TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                conn.commit()

    def ping(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def add_signup(
        self,
        *,
        email: str,
        role: str,
        stack: str,
        created_at: str,
        client_ip: str = "",
    ) -> tuple[bool, bool]:
        """Insert a normalized signup. Returns `(inserted, already_registered)`."""
        ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()[:16] if client_ip else ""
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT INTO waitlist (email, role, stack, created_at, ip_hash) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (email, role, stack, created_at, ip_hash),
                    )
                    conn.commit()
                return True, False
            except sqlite3.IntegrityError:
                return False, True

    def list_signups(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, email, role, stack, created_at "
                "FROM waitlist ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "email": str(r["email"]),
                "role": str(r["role"]),
                "stack": str(r["stack"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]


class CommitTickerStore:
    """Atomic SQLite store for monotonic commit velocity ticker state & SHA dedupe."""

    def __init__(self, db_path: pathlib.Path) -> None:
        self.db_path = pathlib.Path(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS commit_ticker (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        count INTEGER NOT NULL,
                        since_iso TEXT NOT NULL,
                        last_ship_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS commit_ticker_shas (
                        after_sha TEXT PRIMARY KEY,
                        seen_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_commit_ticker_shas_seen_at
                        ON commit_ticker_shas (seen_at)
                    """
                )
                conn.commit()

    def _row_to_snapshot(self, row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            since_iso = DEFAULT_TICKER_SINCE_ISO
            return {
                "count": 0,
                "since_iso": since_iso,
                "commits_per_day": compute_commits_per_day(0, since_iso),
                "last_ship_at": since_iso,
            }
        count = max(0, int(row["count"]))
        since_iso = _normalize_iso_utc(str(row["since_iso"])) or DEFAULT_TICKER_SINCE_ISO
        last_ship_at = _normalize_iso_utc(str(row["last_ship_at"])) or since_iso
        ship_dt = _parse_iso_utc(last_ship_at)
        now_dt = datetime.now(timezone.utc)
        ref_dt = ship_dt if (ship_dt is not None and ship_dt > now_dt) else now_dt
        return {
            "count": count,
            "since_iso": since_iso,
            "commits_per_day": compute_commits_per_day(count, since_iso, now_dt=ref_dt),
            "last_ship_at": last_ship_at,
        }

    def apply_seed(self, seed: dict[str, Any]) -> dict[str, Any]:
        """Apply a build-time seed monotonically so redeploys never regress the count."""
        seed_count = max(0, int(seed.get("count", 0)))
        seed_since = _normalize_iso_utc(seed.get("since_iso")) or DEFAULT_TICKER_SINCE_ISO
        seed_last_ship = _normalize_iso_utc(seed.get("last_ship_at")) or seed_since
        now_iso = utc_now_iso()

        with self._lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT count, since_iso, last_ship_at FROM commit_ticker WHERE id = 1"
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO commit_ticker (id, count, since_iso, last_ship_at, updated_at) "
                        "VALUES (1, ?, ?, ?, ?)",
                        (seed_count, seed_since, seed_last_ship, now_iso),
                    )
                else:
                    merged_count = max(int(existing["count"]), seed_count)
                    merged_since = _normalize_iso_utc(str(existing["since_iso"])) or seed_since
                    merged_last_ship = _newer_iso_utc(str(existing["last_ship_at"]), seed_last_ship)
                    conn.execute(
                        "UPDATE commit_ticker "
                        "SET count = ?, since_iso = ?, last_ship_at = ?, updated_at = ? "
                        "WHERE id = 1",
                        (merged_count, merged_since, merged_last_ship, now_iso),
                    )
                conn.commit()
                row = conn.execute(
                    "SELECT count, since_iso, last_ship_at FROM commit_ticker WHERE id = 1"
                ).fetchone()
        return self._row_to_snapshot(row)

    def get_snapshot(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count, since_iso, last_ship_at FROM commit_ticker WHERE id = 1"
            ).fetchone()
        return self._row_to_snapshot(row)

    def record_push(
        self,
        *,
        after_sha: str,
        delta: int,
        shipped_at: str,
    ) -> tuple[bool, bool, dict[str, Any]]:
        """Atomically dedupe `after_sha` and increment commit count on main pushes.

        Returns `(incremented, duplicate, snapshot)`.
        """
        norm_sha = (after_sha or "").strip().lower()
        norm_ts = _normalize_iso_utc(shipped_at) or utc_now_iso()
        safe_delta = max(0, int(delta))

        with self._lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT count, since_iso, last_ship_at FROM commit_ticker WHERE id = 1"
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO commit_ticker (id, count, since_iso, last_ship_at, updated_at) "
                        "VALUES (1, 0, ?, ?, ?)",
                        (DEFAULT_TICKER_SINCE_ISO, DEFAULT_TICKER_SINCE_ISO, norm_ts),
                    )
                    existing = conn.execute(
                        "SELECT count, since_iso, last_ship_at FROM commit_ticker WHERE id = 1"
                    ).fetchone()

                if norm_sha and safe_delta > 0:
                    seen = conn.execute(
                        "SELECT 1 FROM commit_ticker_shas WHERE after_sha = ?",
                        (norm_sha,),
                    ).fetchone()
                    if seen is not None:
                        return False, True, self._row_to_snapshot(existing)
                    conn.execute(
                        "INSERT INTO commit_ticker_shas (after_sha, seen_at) VALUES (?, ?)",
                        (norm_sha, norm_ts),
                    )
                    total_shas = int(
                        conn.execute("SELECT COUNT(*) FROM commit_ticker_shas").fetchone()[0]
                    )
                    if total_shas > MAX_TICKER_DEDUPE_SHAS:
                        excess = total_shas - MAX_TICKER_DEDUPE_SHAS
                        conn.execute(
                            "DELETE FROM commit_ticker_shas WHERE after_sha IN ("
                            "SELECT after_sha FROM commit_ticker_shas ORDER BY seen_at ASC LIMIT ?"
                            ")",
                            (excess,),
                        )

                incremented = False
                if safe_delta > 0:
                    new_count = max(0, int(existing["count"])) + safe_delta
                    new_last_ship = _newer_iso_utc(str(existing["last_ship_at"]), norm_ts)
                    conn.execute(
                        "UPDATE commit_ticker SET count = ?, last_ship_at = ?, updated_at = ? "
                        "WHERE id = 1",
                        (new_count, new_last_ship, norm_ts),
                    )
                    incremented = True

                conn.commit()
                updated = conn.execute(
                    "SELECT count, since_iso, last_ship_at FROM commit_ticker WHERE id = 1"
                ).fetchone()
        return incremented, False, self._row_to_snapshot(updated)


class TickerSSEHub:
    """Bounded thread-safe SSE fan-out hub for live commit ticker updates."""

    def __init__(
        self,
        *,
        max_clients: int = MAX_TICKER_SSE_CLIENTS,
        queue_size: int = MAX_TICKER_SSE_QUEUE,
    ) -> None:
        self.max_clients = max(1, int(max_clients))
        self.queue_size = max(1, int(queue_size))
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str | None]] = set()
        self._closed = threading.Event()

    def is_closed(self) -> bool:
        return self._closed.is_set()

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def subscribe(self) -> queue.Queue[str | None] | None:
        with self._lock:
            if self._closed.is_set() or len(self._subscribers) >= self.max_clients:
                return None
            q: queue.Queue[str | None] = queue.Queue(maxsize=self.queue_size)
            self._subscribers.add(q)
            return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> int:
        frame = f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'), ensure_ascii=False)}\n\n"
        delivered = 0
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(frame)
                delivered += 1
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(frame)
                    delivered += 1
                except queue.Full:
                    pass
        return delivered

    def close_all(self) -> None:
        self._closed.set()
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass


def forward_waitlist_webhook(
    webhook_url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 3.0,
) -> None:
    """Best-effort non-blocking webhook forwarder; logs errors without failing signups."""
    parsed = urllib.parse.urlparse(webhook_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "WolfePack-Site/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        err_line = json.dumps(
            {"event": "WAITLIST_WEBHOOK_ERROR", "error": str(exc)[:200], "ts": utc_now_iso()},
            ensure_ascii=False,
        )
        print(err_line, file=sys.stderr, flush=True)


@dataclass
class SiteConfig:
    dist_dir: pathlib.Path
    db_path: pathlib.Path
    host: str = "0.0.0.0"
    port: int = 8080
    site_base_url: str = ""
    admin_token: str = ""
    webhook_url: str = ""
    github_webhook_secret: str = ""
    ticker_max_sse_clients: int = MAX_TICKER_SSE_CLIENTS
    ticker_keepalive_s: float = DEFAULT_TICKER_KEEPALIVE_S
    rate_limit_max: int = 5
    rate_limit_window_s: float = 60.0
    export_rate_limit_max: int = 30
    trust_proxy_headers: bool = True
    trusted_proxy_hops: int = 1
    log_stream: Any = None
    # Founder Mode copy editing (wp-643.40)
    editor_token: str = ""
    github_token: str = ""
    github_repo: str = copy_editor.DEFAULT_GITHUB_REPO
    local_edit: bool = False
    content_dir: pathlib.Path = SITE_DIR / "content"
    copy_edit_rate_limit_max: int = 10
    # Founder Mode Markdown quick-edit (wp-643.41): repo root holding docs/wiki
    # and site/concepts, used by --local-edit reads/writes and the site rebuild.
    repo_root: pathlib.Path = SITE_DIR.parent


class WolfePackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], config: SiteConfig) -> None:
        self.config = config
        self.dist_root = config.dist_dir.resolve()
        self.store = WaitlistStore(config.db_path)
        self.ticker_store = CommitTickerStore(config.db_path)
        self._apply_ticker_seed()
        self.ticker_hub = TickerSSEHub(max_clients=config.ticker_max_sse_clients)
        self.rate_limiter = SlidingWindowRateLimiter(
            max_requests=config.rate_limit_max,
            window_seconds=config.rate_limit_window_s,
        )
        self.export_rate_limiter = SlidingWindowRateLimiter(
            max_requests=config.export_rate_limit_max,
            window_seconds=config.rate_limit_window_s,
        )
        self.copy_edit_rate_limiter = SlidingWindowRateLimiter(
            max_requests=config.copy_edit_rate_limit_max,
            window_seconds=config.rate_limit_window_s,
        )
        self.copy_manifest_keys = self._load_copy_manifest()
        self.copy_editor = copy_editor.CopyEditorService(
            manifest=self.copy_manifest_keys,
            content_dir=config.content_dir,
            dist_dir=config.dist_dir,
            editor_token=config.editor_token,
            github_token=config.github_token,
            github_repo=config.github_repo,
            local_edit=config.local_edit,
            build_py=SITE_DIR / "build.py",
        )
        # Founder Mode Phase 3 (wp-643.41): Markdown quick-edit allow-list + service.
        self.copy_markdown_manifest = self._load_markdown_manifest()
        self.copy_markdown_editor = copy_editor.MarkdownEditorService(
            markdown_manifest=self.copy_markdown_manifest,
            repo_root=config.repo_root,
            dist_dir=config.dist_dir,
            editor_token=config.editor_token,
            github_token=config.github_token,
            github_repo=config.github_repo,
            local_edit=config.local_edit,
            content_dir=config.content_dir,
            build_py=SITE_DIR / "build.py",
        )
        manifest_counts, built_base = self._load_manifest_meta()
        self.manifest_counts = manifest_counts
        self.built_base_url = built_base
        self.effective_base_url = (
            normalize_base_url(config.site_base_url)
            if config.site_base_url.strip()
            else built_base
        )
        self._built_base_bytes = self.built_base_url.encode("utf-8")
        self._effective_base_bytes = self.effective_base_url.encode("utf-8")
        self._log_lock = threading.Lock()
        super().__init__(server_address, WolfePackRequestHandler)

    def _apply_ticker_seed(self) -> None:
        seed_file = self.dist_root / "ticker-seed.json"
        if not seed_file.is_file():
            self.ticker_store.apply_seed({"count": 0, "since_iso": DEFAULT_TICKER_SINCE_ISO})
            return
        try:
            seed_data = json.loads(seed_file.read_text(encoding="utf-8"))
            if isinstance(seed_data, dict):
                self.ticker_store.apply_seed(seed_data)
                return
        except (OSError, ValueError, TypeError):
            pass
        self.ticker_store.apply_seed({"count": 0, "since_iso": DEFAULT_TICKER_SINCE_ISO})

    def ticker_payload(self, *, delta: int | None = None) -> dict[str, Any]:
        snap = self.ticker_store.get_snapshot()
        payload: dict[str, Any] = {
            "ok": True,
            "count": snap["count"],
            "since_iso": snap["since_iso"],
            "commits_per_day": snap["commits_per_day"],
            "last_ship_at": snap["last_ship_at"],
            "live": True,
            "webhook_armed": bool(self.config.github_webhook_secret.strip()),
        }
        if delta is not None:
            payload["delta"] = int(delta)
        return payload

    def shutdown(self) -> None:
        self.ticker_hub.close_all()
        super().shutdown()

    def server_close(self) -> None:
        self.ticker_hub.close_all()
        super().server_close()

    def _load_copy_manifest(self) -> dict[str, dict[str, str]]:
        """Founder Mode copy allow-list emitted by `site/build.py` (wp-643.39)."""
        return copy_editor.load_copy_manifest(self.dist_root / "copy-manifest.json")

    def _load_markdown_manifest(self) -> dict[str, Any]:
        """Founder Mode Phase 3 Markdown allow-list (wp-643.41); same manifest file,
        new sorted `markdown` section keyed by `blog.<slug>` / `docs.<slug>` /
        `concepts.<slug>`."""
        return copy_editor.load_markdown_manifest(self.dist_root / "copy-manifest.json")

    def _load_manifest_meta(self) -> tuple[dict[str, int], str]:
        manifest_file = self.dist_root / "manifest.json"
        default_counts = {"posts": 0, "docs": 0, "assets": 0}
        if not manifest_file.is_file():
            return default_counts, DEFAULT_SITE_BASE_URL
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            counts = data.get("counts", {})
            raw_base = data.get("base_url") or DEFAULT_SITE_BASE_URL
            return (
                {
                    "posts": int(counts.get("posts", 0)),
                    "docs": int(counts.get("docs", 0)),
                    "assets": int(counts.get("assets", 0)),
                },
                normalize_base_url(str(raw_base)),
            )
        except (OSError, ValueError, TypeError):
            return default_counts, DEFAULT_SITE_BASE_URL

    def emit_structured_log(self, event_obj: dict[str, Any]) -> None:
        line = json.dumps(event_obj, ensure_ascii=False, separators=(",", ":"))
        stream = self.config.log_stream if self.config.log_stream is not None else sys.stdout
        with self._log_lock:
            stream.write(line + "\n")
            stream.flush()


class WolfePackRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: WolfePackHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout clean for structured JSON waitlist events; route access logs to stderr if enabled
        if os.environ.get("SITE_ACCESS_LOG", "").lower() in ("1", "true", "yes"):
            super().log_message(format, *args)

    def _client_ip(self) -> str:
        """Resolve client IP without allowing leftmost X-Forwarded-For spoofing.

        Reverse proxies (e.g. DigitalOcean App Platform) append the real client IP on
        the right of `X-Forwarded-For`. Reading `parts[-trusted_proxy_hops]` prevents
        a caller from bypassing rate limits by forging arbitrary leftmost entries.
        """
        if self.server.config.trust_proxy_headers:
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    hops = max(1, int(self.server.config.trusted_proxy_hops))
                    candidate = parts[-hops] if len(parts) >= hops else parts[0]
                    if candidate and len(candidate) <= 64:
                        return candidate
        return str(self.client_address[0]) if self.client_address else "unknown"

    def _accepts_gzip(self) -> bool:
        ae = self.headers.get("Accept-Encoding", "")
        return "gzip" in ae.lower()

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
        compressible: bool = False,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        payload = body
        use_gzip = compressible and len(body) >= 256 and self._accepts_gzip()
        if use_gzip:
            payload = gzip.compress(body, compresslevel=6)

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        for h_name, h_val in SECURITY_HEADERS:
            self.send_header(h_name, h_val)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not head_only:
            self.wfile.write(payload)

    def _send_json(
        self,
        status: int,
        obj: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            raw,
            "application/json; charset=utf-8",
            cache_control="no-store",
            compressible=True,
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _resolve_static_file(self, url_path: str) -> pathlib.Path | None:
        decoded = urllib.parse.unquote(url_path)
        if "\x00" in decoded:
            return None
        stripped = decoded.lstrip("/")
        dist = self.server.dist_root

        candidates: list[pathlib.Path] = []
        if not stripped:
            candidates.append(dist / "index.html")
        else:
            direct = dist / stripped
            candidates.append(direct)
            if direct.is_dir() or not direct.suffix:
                candidates.append(direct / "index.html")

        for cand in candidates:
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(dist):
                return None
            if resolved.is_file():
                return resolved
        return None

    def _rewrite_base_url(self, data: bytes) -> bytes:
        if self.server._effective_base_bytes != self.server._built_base_bytes:
            return data.replace(
                self.server._built_base_bytes, self.server._effective_base_bytes
            )
        return data

    def _serve_static(self, url_path: str, *, head_only: bool = False) -> None:
        target = self._resolve_static_file(url_path)
        if target is None:
            not_found = self.server.dist_root / "404.html"
            if not_found.is_file():
                data = self._rewrite_base_url(not_found.read_bytes())
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    data,
                    "text/html; charset=utf-8",
                    cache_control="no-store",
                    compressible=True,
                    head_only=head_only,
                )
            else:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "not_found"},
                    head_only=head_only,
                )
            return

        ext = target.suffix.lower()
        rel = target.relative_to(self.server.dist_root).as_posix()
        if rel == "blog/feed.xml":
            content_type = "application/rss+xml; charset=utf-8"
        else:
            content_type = EXTRA_MIME_TYPES.get(ext)
            if not content_type:
                guessed, _ = mimetypes.guess_type(str(target))
                content_type = guessed or "application/octet-stream"

        if rel.startswith(("assets/", "static/")) or rel in (
            "favicon.svg",
            "favicon.ico",
            "apple-touch-icon.png",
        ):
            cache_control = "public, max-age=86400"
        else:
            cache_control = "public, max-age=300"

        data = target.read_bytes()
        if ext in BASE_URL_REWRITE_EXTS:
            data = self._rewrite_base_url(data)
        extra_headers: dict[str, str] | None = None
        if rel == "manifesto/index.html":
            extra_headers = {"X-Robots-Tag": "noindex, nofollow"}
        self._send_bytes(
            HTTPStatus.OK,
            data,
            content_type,
            cache_control=cache_control,
            compressible=ext in COMPRESSIBLE_EXTS,
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _handle_healthz(self, *, head_only: bool = False) -> None:
        db_ok = self.server.store.ping()
        dist_ok = (self.server.dist_root / "index.html").is_file()
        ok = db_ok and dist_ok
        status = HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE
        self._send_json(
            status,
            {
                "ok": ok,
                "service": "wolfepack-site",
                "base_url": self.server.effective_base_url,
                "db_ready": db_ok,
                "dist_ready": dist_ok,
                "posts": self.server.manifest_counts.get("posts", 0),
                "docs": self.server.manifest_counts.get("docs", 0),
                "ts": utc_now_iso(),
            },
            head_only=head_only,
        )

    def _handle_waitlist_export(self, query: dict[str, list[str]], *, head_only: bool = False) -> None:
        client_ip = self._client_ip()
        allowed, retry_after = self.server.export_rate_limiter.allow(client_ip)
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "rate_limited", "retry_after": retry_after},
                extra_headers={"Retry-After": str(retry_after)},
                head_only=head_only,
            )
            return

        expected_token = self.server.config.admin_token
        if not expected_token:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "export_disabled"},
                head_only=head_only,
            )
            return

        auth = self.headers.get("Authorization", "").strip()
        scheme, _, provided = auth.partition(" ")
        if scheme.lower() != "bearer" or not provided or not hmac.compare_digest(provided, expected_token):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "unauthorized"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="wolfepack-waitlist"'},
                head_only=head_only,
            )
            return

        entries = self.server.store.list_signups()
        fmt = (query.get("format", ["json"])[0] or "json").strip().lower()
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerow(["id", "email", "role", "stack", "created_at"])
            for row in entries:
                writer.writerow([
                    row["id"],
                    _csv_safe(row["email"]),
                    _csv_safe(row["role"]),
                    _csv_safe(row["stack"]),
                    row["created_at"],
                ])
            self._send_bytes(
                HTTPStatus.OK,
                buf.getvalue().encode("utf-8"),
                "text/csv; charset=utf-8",
                cache_control="no-store",
                compressible=True,
                extra_headers={"Content-Disposition": 'attachment; filename="waitlist.csv"'},
                head_only=head_only,
            )
            return

        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "count": len(entries), "entries": entries},
            head_only=head_only,
        )

    def _handle_waitlist_post(self) -> None:
        client_ip = self._client_ip()
        allowed, retry_after = self.server.rate_limiter.allow(client_ip)
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {
                    "ok": False,
                    "error": "rate_limited",
                    "message": "Too many requests. Please try again shortly.",
                    "retry_after": retry_after,
                },
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_content_length"},
            )
            return

        if length <= 0:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "empty_body", "message": "Request body is required."},
            )
            return
        if length > MAX_WAITLIST_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "payload_too_large"},
            )
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_json", "message": "Expected valid JSON body."},
            )
            return

        if not isinstance(payload, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_payload", "message": "Expected JSON object."},
            )
            return

        # Silent honeypot check: return 200 OK without storing, logging, or firing webhook
        for hp_key in ("website", "company_url"):
            hp_val = payload.get(hp_key)
            if isinstance(hp_val, str) and hp_val.strip():
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "status": "registered", "already_registered": False},
                )
                return

        email = validate_and_normalize_email(payload.get("email"))
        if email is None:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "error": "invalid_email",
                    "message": "Please provide a valid email address.",
                },
            )
            return

        role = sanitize_optional_field(payload.get("role", ""), MAX_ROLE_LEN)
        stack = sanitize_optional_field(payload.get("stack", ""), MAX_STACK_LEN)
        ts = utc_now_iso()

        inserted, already_registered = self.server.store.add_signup(
            email=email,
            role=role,
            stack=stack,
            created_at=ts,
            client_ip=client_ip,
        )

        if already_registered:
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "status": "already_registered",
                    "already_registered": True,
                },
            )
            return

        if inserted:
            event_obj = {
                "event": "WAITLIST_SIGNUP",
                "email": email,
                "role": role,
                "stack": stack,
                "ts": ts,
            }
            self.server.emit_structured_log(event_obj)

            webhook_url = self.server.config.webhook_url.strip()
            if webhook_url:
                threading.Thread(
                    target=forward_waitlist_webhook,
                    args=(webhook_url, event_obj),
                    daemon=True,
                ).start()

        self._send_json(
            HTTPStatus.CREATED,
            {
                "ok": True,
                "status": "registered",
                "already_registered": False,
            },
        )

    def _handle_ticker_get(self, *, head_only: bool = False) -> None:
        self._send_json(
            HTTPStatus.OK,
            self.server.ticker_payload(),
            head_only=head_only,
        )

    def _handle_ticker_stream(self, *, head_only: bool = False) -> None:
        if head_only:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            for h_name, h_val in SECURITY_HEADERS:
                self.send_header(h_name, h_val)
            self.end_headers()
            return

        sub_q = self.server.ticker_hub.subscribe()
        if sub_q is None:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "stream_capacity_reached"},
                extra_headers={"Retry-After": "30"},
            )
            return

        self.close_connection = True
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            for h_name, h_val in SECURITY_HEADERS:
                self.send_header(h_name, h_val)
            self.end_headers()

            initial_payload = self.server.ticker_payload()
            snapshot_frame = (
                "event: snapshot\ndata: "
                + json.dumps(initial_payload, separators=(",", ":"), ensure_ascii=False)
                + "\n\n"
            )
            self.wfile.write(snapshot_frame.encode("utf-8"))
            self.wfile.flush()

            keepalive_s = max(0.05, float(self.server.config.ticker_keepalive_s))
            while not self.server.ticker_hub.is_closed():
                try:
                    frame = sub_q.get(timeout=keepalive_s)
                except queue.Empty:
                    frame = ": keepalive\n\n"
                if frame is None:
                    break
                self.wfile.write(frame.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.ticker_hub.unsubscribe(sub_q)

    def _handle_github_push_webhook(self) -> None:
        secret = self.server.config.github_webhook_secret.strip()
        if not secret:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "webhook_unconfigured"},
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_content_length"},
            )
            return

        if length < 0:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_content_length"},
            )
            return
        if length > MAX_WEBHOOK_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "payload_too_large"},
            )
            return

        raw_body = self.rfile.read(length)
        sig_header = (self.headers.get("X-Hub-Signature-256") or "").strip()
        expected_sig = (
            "sha256="
            + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        )
        if not sig_header.startswith("sha256=") or not hmac.compare_digest(
            sig_header, expected_sig
        ):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "invalid_signature"},
            )
            return

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_json"},
            )
            return

        if not isinstance(payload, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_payload"},
            )
            return

        event_name = (self.headers.get("X-GitHub-Event") or "push").strip().lower()
        if event_name == "ping":
            self._send_json(HTTPStatus.OK, {"ok": True, "event": "ping"})
            return
        if event_name != "push":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "ignored": True, "reason": "unsupported_event"},
            )
            return

        ref = payload.get("ref")
        if ref != "refs/heads/main":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "ignored": True, "reason": "non_main_branch"},
            )
            return

        deleted = bool(payload.get("deleted"))
        raw_after = payload.get("after")
        after_sha = raw_after.strip().lower() if isinstance(raw_after, str) else ""
        if after_sha and (len(after_sha) > 64 or not re.fullmatch(r"[0-9a-f]+", after_sha)):
            after_sha = ""

        commits = payload.get("commits")
        if deleted:
            delta = 0
        elif isinstance(commits, list) and len(commits) > 0:
            delta = len(commits)
        elif after_sha and after_sha != ("0" * 40):
            delta = 1
        else:
            delta = 0

        ts = utc_now_iso()
        incremented, duplicate, _ = self.server.ticker_store.record_push(
            after_sha=after_sha,
            delta=delta,
            shipped_at=ts,
        )
        if duplicate:
            resp = self.server.ticker_payload()
            resp["duplicate"] = True
            self._send_json(HTTPStatus.OK, resp)
            return

        if incremented:
            event_payload = self.server.ticker_payload(delta=delta)
            self.server.ticker_hub.broadcast("commit", event_payload)
            # Privacy-safe structured log: counts & timestamps only, never commit metadata.
            self.server.emit_structured_log(
                {
                    "event": "COMMIT_TICKER_PUSH",
                    "count": event_payload["count"],
                    "delta": delta,
                    "last_ship_at": event_payload["last_ship_at"],
                    "ts": ts,
                }
            )
            self._send_json(HTTPStatus.OK, event_payload)
            return

        resp = self.server.ticker_payload()
        resp["ignored"] = True
        resp["reason"] = "no_commits"
        self._send_json(HTTPStatus.OK, resp)

    # -- Founder Mode copy editing (wp-643.40; logic lives in site/copy_editor.py) --

    def _copy_edit_authenticated(self) -> bool:
        """Constant-time Bearer check against `SITE_EDITOR_TOKEN` (mirrors export auth)."""
        expected = self.server.copy_editor.editor_token
        if not expected:
            return self.server.copy_editor.local_edit
        auth = self.headers.get("Authorization", "").strip()
        scheme, _, provided = auth.partition(" ")
        if scheme.lower() != "bearer" or not provided:
            return False
        # Encode to UTF-8 bytes so non-ASCII Bearer values return clean 401
        # instead of raising TypeError inside hmac.compare_digest(str, str).
        return hmac.compare_digest(
            provided.encode("utf-8"),
            expected.encode("utf-8"),
        )

    def _copy_edit_csrf_ok(self, *, local_edit: bool) -> bool:
        """Require custom header (and loopback Origin in `--local-edit` mode)."""
        if self.headers.get("X-Wolfepack-Copy-Edit", "").strip() != "1":
            return False
        if local_edit:
            origin = self.headers.get("Origin", "").strip()
            if origin:
                parsed = urllib.parse.urlsplit(origin)
                try:
                    _ = parsed.port
                except ValueError:
                    return False
                if (
                    parsed.scheme.lower() != "http"
                    or parsed.hostname not in LOOPBACK_HOSTS
                    or parsed.username is not None
                    or parsed.password is not None
                    or parsed.path not in ("", "/")
                    or parsed.query
                    or parsed.fragment
                ):
                    return False
        return True

    def _handle_copy_edit_status(self, *, head_only: bool = False) -> None:
        client_ip = self._client_ip()
        allowed, retry_after = self.server.copy_edit_rate_limiter.allow(client_ip)
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "rate_limited", "retry_after": retry_after},
                extra_headers={"Retry-After": str(retry_after)},
                head_only=head_only,
            )
            return
        service = self.server.copy_editor
        if not service.enabled:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "copy_edit_disabled"},
                head_only=head_only,
            )
            return
        self._send_json(
            HTTPStatus.OK,
            service.status_payload(self._copy_edit_authenticated()),
            head_only=head_only,
        )

    def _drain_unread_body(self, cap: int = 1024 * 1024) -> None:
        """Consume an unread request body (bounded) before an early rejection.

        Closing with pending unread bytes makes Windows abort the connection
        (the client can lose the response it already sent us), and a kept-alive
        stream would desync on the leftover bytes. Bounded so a flood cannot
        turn the rejection into unbounded read work.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            return
        if length <= 0:
            return
        remaining = min(length, cap)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _handle_copy_edit_post(self) -> None:
        client_ip = self._client_ip()
        allowed, retry_after = self.server.copy_edit_rate_limiter.allow(client_ip)
        if not allowed:
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "rate_limited", "retry_after": retry_after},
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        service = self.server.copy_editor
        if not service.enabled:
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "copy_edit_disabled"},
            )
            return
        if not self._copy_edit_csrf_ok(local_edit=service.local_edit):
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "error": "csrf_rejected",
                    "message": "Missing or invalid X-Wolfepack-Copy-Edit header or Origin.",
                },
            )
            return
        if not service.local_edit and not self._copy_edit_authenticated():
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "unauthorized"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="wolfepack-copy-editor"'},
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._drain_unread_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
            return
        if length < 0:
            self._drain_unread_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
            return
        if length > copy_editor.MAX_COPY_BODY_BYTES:
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "payload_too_large"},
            )
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_json", "message": "Expected valid JSON body."},
            )
            return

        status, body = service.process(payload)
        self._send_json(status, body)

    # -- Founder Mode Markdown quick-edit (wp-643.41; logic in site/copy_editor.py) --

    def _handle_copy_markdown_get(self, query: dict[str, list[str]], *, head_only: bool = False) -> None:
        """`GET /api/admin/copy-edit/markdown?key=<md_key>` — Phase 2 guard stack."""
        client_ip = self._client_ip()
        allowed, retry_after = self.server.copy_edit_rate_limiter.allow(client_ip)
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "rate_limited", "retry_after": retry_after},
                extra_headers={"Retry-After": str(retry_after)},
                head_only=head_only,
            )
            return

        service = self.server.copy_markdown_editor
        if not service.enabled:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "copy_edit_disabled"},
                head_only=head_only,
            )
            return
        if not self._copy_edit_csrf_ok(local_edit=service.local_edit):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "error": "csrf_rejected",
                    "message": "Missing or invalid X-Wolfepack-Copy-Edit header or Origin.",
                },
                head_only=head_only,
            )
            return
        if not service.local_edit and not self._copy_edit_authenticated():
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "unauthorized"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="wolfepack-copy-editor"'},
                head_only=head_only,
            )
            return

        status, body = service.read(query.get("key", [""])[0])
        self._send_json(status, body, head_only=head_only)

    def _handle_copy_markdown_post(self) -> None:
        """`POST /api/admin/copy-edit/markdown` — Phase 2 guard stack + body cap."""
        client_ip = self._client_ip()
        allowed, retry_after = self.server.copy_edit_rate_limiter.allow(client_ip)
        if not allowed:
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "rate_limited", "retry_after": retry_after},
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        service = self.server.copy_markdown_editor
        if not service.enabled:
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "copy_edit_disabled"},
            )
            return
        if not self._copy_edit_csrf_ok(local_edit=service.local_edit):
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "error": "csrf_rejected",
                    "message": "Missing or invalid X-Wolfepack-Copy-Edit header or Origin.",
                },
            )
            return
        if not service.local_edit and not self._copy_edit_authenticated():
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "unauthorized"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="wolfepack-copy-editor"'},
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._drain_unread_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
            return
        if length < 0:
            self._drain_unread_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
            return
        if length > copy_editor.MAX_MD_BODY_BYTES:
            self._drain_unread_body()
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "payload_too_large"},
            )
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid_json", "message": "Expected valid JSON body."},
            )
            return

        status, body = service.process(payload)
        self._send_json(status, body)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch_read(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch_read(head_only=True)

    def _dispatch_read(self, *, head_only: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        if path == "/healthz":
            self._handle_healthz(head_only=head_only)
            return
        if path == "/api/ticker":
            self._handle_ticker_get(head_only=head_only)
            return
        if path == "/api/ticker/stream":
            self._handle_ticker_stream(head_only=head_only)
            return
        if path == "/api/waitlist/export":
            query = urllib.parse.parse_qs(parsed.query)
            self._handle_waitlist_export(query, head_only=head_only)
            return
        if path == "/api/admin/copy-edit/status":
            self._handle_copy_edit_status(head_only=head_only)
            return
        if path == "/api/admin/copy-edit/markdown":
            query = urllib.parse.parse_qs(parsed.query)
            self._handle_copy_markdown_get(query, head_only=head_only)
            return
        if path.startswith("/api/"):
            method_only_paths = {"/api/waitlist", "/api/github/push-webhook"}
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED if path in method_only_paths else HTTPStatus.NOT_FOUND,
                {
                    "ok": False,
                    "error": "method_not_allowed" if path in method_only_paths else "not_found",
                },
                head_only=head_only,
            )
            return
        self._serve_static(path, head_only=head_only)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/waitlist":
            self._handle_waitlist_post()
            return
        if parsed.path == "/api/github/push-webhook":
            self._handle_github_push_webhook()
            return
        if parsed.path == "/api/admin/copy-edit":
            self._handle_copy_edit_post()
            return
        if parsed.path == "/api/admin/copy-edit/markdown":
            self._handle_copy_markdown_post()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def create_server(
    *,
    dist_dir: pathlib.Path | None = None,
    db_path: pathlib.Path | None = None,
    host: str | None = None,
    port: int | None = None,
    site_base_url: str | None = None,
    admin_token: str | None = None,
    webhook_url: str | None = None,
    github_webhook_secret: str | None = None,
    ticker_max_sse_clients: int | None = None,
    ticker_keepalive_s: float | None = None,
    rate_limit_max: int | None = None,
    rate_limit_window_s: float | None = None,
    trust_proxy_headers: bool | None = None,
    trusted_proxy_hops: int | None = None,
    log_stream: Any = None,
    editor_token: str | None = None,
    github_token: str | None = None,
    github_repo: str | None = None,
    local_edit: bool | None = None,
    content_dir: pathlib.Path | None = None,
    copy_edit_rate_limit_max: int | None = None,
    copy_editor_transport: copy_editor.Transport | None = None,
    copy_editor_build_runner: Any = None,
    repo_root: pathlib.Path | None = None,
) -> WolfePackHTTPServer:
    resolved_dist = pathlib.Path(
        dist_dir if dist_dir is not None else os.environ.get("SITE_DIST_DIR", str(DEFAULT_DIST_DIR))
    )
    resolved_db = pathlib.Path(
        db_path if db_path is not None else os.environ.get("WAITLIST_DB_PATH", str(DEFAULT_DB_PATH))
    )
    resolved_host = host if host is not None else os.environ.get("HOST", "0.0.0.0")
    resolved_port = port if port is not None else int(os.environ.get("PORT", "8080"))
    resolved_base_url = (
        site_base_url if site_base_url is not None else os.environ.get("SITE_BASE_URL", "")
    )
    resolved_token = (
        admin_token if admin_token is not None else os.environ.get("WAITLIST_ADMIN_TOKEN", "")
    )
    resolved_webhook = (
        webhook_url if webhook_url is not None else os.environ.get("WAITLIST_WEBHOOK_URL", "")
    )
    resolved_gh_secret = (
        github_webhook_secret
        if github_webhook_secret is not None
        else os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    )
    resolved_sse_cap = (
        ticker_max_sse_clients
        if ticker_max_sse_clients is not None
        else max(1, int(os.environ.get("TICKER_MAX_SSE_CLIENTS", str(MAX_TICKER_SSE_CLIENTS))))
    )
    resolved_keepalive_s = (
        ticker_keepalive_s
        if ticker_keepalive_s is not None
        else max(0.05, float(os.environ.get("TICKER_KEEPALIVE_S", str(DEFAULT_TICKER_KEEPALIVE_S))))
    )
    resolved_rl_max = (
        rate_limit_max
        if rate_limit_max is not None
        else int(os.environ.get("WAITLIST_RATE_LIMIT_MAX", "5"))
    )
    resolved_rl_win = (
        rate_limit_window_s
        if rate_limit_window_s is not None
        else float(os.environ.get("WAITLIST_RATE_LIMIT_WINDOW_S", "60"))
    )
    resolved_trust_proxy = (
        trust_proxy_headers
        if trust_proxy_headers is not None
        else _parse_bool_env("TRUST_PROXY_HEADERS", True)
    )
    resolved_proxy_hops = (
        trusted_proxy_hops
        if trusted_proxy_hops is not None
        else max(1, int(os.environ.get("TRUSTED_PROXY_HOPS", "1")))
    )

    # Founder Mode copy editing (wp-643.40)
    resolved_editor_token = (
        editor_token if editor_token is not None else os.environ.get("SITE_EDITOR_TOKEN", "")
    )
    resolved_github_token = (
        github_token if github_token is not None else os.environ.get("GITHUB_EDITOR_TOKEN", "")
    )
    resolved_github_repo = (
        github_repo if github_repo is not None else os.environ.get("GITHUB_REPO", "")
    ).strip() or copy_editor.DEFAULT_GITHUB_REPO
    resolved_local_edit = (
        local_edit if local_edit is not None else _parse_bool_env("SITE_LOCAL_EDIT", False)
    )
    resolved_content_dir = (
        content_dir
        if content_dir is not None
        else pathlib.Path(os.environ.get("SITE_CONTENT_DIR", str(SITE_DIR / "content")))
    )
    resolved_copy_rl_max = (
        copy_edit_rate_limit_max
        if copy_edit_rate_limit_max is not None
        else int(os.environ.get("COPY_EDIT_RATE_LIMIT_MAX", "10"))
    )
    # Founder Mode Markdown quick-edit (wp-643.41): repo root holding docs/wiki
    # and site/concepts for --local-edit reads/writes and the site rebuild.
    resolved_repo_root = pathlib.Path(
        repo_root if repo_root is not None else os.environ.get("SITE_REPO_ROOT", str(SITE_DIR.parent))
    )
    if resolved_local_edit and resolved_host not in LOOPBACK_HOSTS:
        raise ValueError(
            "--local-edit / SITE_LOCAL_EDIT requires a loopback bind "
            "(127.0.0.1, ::1 or localhost); refusing host " + repr(resolved_host)
        )

    config = SiteConfig(
        dist_dir=resolved_dist,
        db_path=resolved_db,
        host=resolved_host,
        port=resolved_port,
        site_base_url=resolved_base_url,
        admin_token=resolved_token,
        webhook_url=resolved_webhook,
        github_webhook_secret=resolved_gh_secret,
        ticker_max_sse_clients=resolved_sse_cap,
        ticker_keepalive_s=resolved_keepalive_s,
        rate_limit_max=resolved_rl_max,
        rate_limit_window_s=resolved_rl_win,
        trust_proxy_headers=resolved_trust_proxy,
        trusted_proxy_hops=resolved_proxy_hops,
        log_stream=log_stream,
        editor_token=resolved_editor_token,
        github_token=resolved_github_token,
        github_repo=resolved_github_repo,
        local_edit=resolved_local_edit,
        content_dir=resolved_content_dir,
        copy_edit_rate_limit_max=resolved_copy_rl_max,
        repo_root=resolved_repo_root,
    )
    server = WolfePackHTTPServer((resolved_host, resolved_port), config)
    # Test seams: hermetic tests inject a fake GitHub transport / build runner.
    if copy_editor_transport is not None:
        server.copy_editor.transport = copy_editor_transport
        server.copy_markdown_editor.transport = copy_editor_transport
    if copy_editor_build_runner is not None:
        server.copy_editor.build_runner = copy_editor_build_runner
        server.copy_markdown_editor.build_runner = copy_editor_build_runner
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the WolfePack public website server.")
    parser.add_argument(
        "--local-edit",
        action="store_true",
        help="Founder Mode local dev: patch site/content/*.json and the allow-listed "
             ".md sources of /blog, /docs and /concepts pages, rebuilding site/dist "
             "without auth. Loopback binds (127.0.0.1/::1/localhost) only.",
    )
    args = parser.parse_args(argv)

    try:
        server = create_server(local_edit=True if args.local_edit else None)
    except ValueError as exc:
        print(
            json.dumps(
                {"event": "SITE_SERVER_START_FAILED", "error": str(exc)},
                separators=(",", ":"),
            ),
            file=sys.stderr,
            flush=True,
        )
        return 2

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass

    bound_host, bound_port = server.server_address[:2]
    print(
        json.dumps(
            {
                "event": "SITE_SERVER_STARTED",
                "host": bound_host,
                "port": bound_port,
                "dist_dir": str(server.dist_root),
                "ts": utc_now_iso(),
            },
            separators=(",", ":"),
        ),
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
