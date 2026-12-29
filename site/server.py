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
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import hmac
import io
import json
import mimetypes
import os
import pathlib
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

MAX_WAITLIST_BODY_BYTES = 8 * 1024
MAX_EMAIL_LEN = 254
MAX_ROLE_LEN = 120
MAX_STACK_LEN = 240
MAX_RATE_LIMIT_BUCKETS = 4096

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
    rate_limit_max: int = 5
    rate_limit_window_s: float = 60.0
    export_rate_limit_max: int = 30
    trust_proxy_headers: bool = True
    trusted_proxy_hops: int = 1
    log_stream: Any = None


class WolfePackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], config: SiteConfig) -> None:
        self.config = config
        self.dist_root = config.dist_dir.resolve()
        self.store = WaitlistStore(config.db_path)
        self.rate_limiter = SlidingWindowRateLimiter(
            max_requests=config.rate_limit_max,
            window_seconds=config.rate_limit_window_s,
        )
        self.export_rate_limiter = SlidingWindowRateLimiter(
            max_requests=config.export_rate_limit_max,
            window_seconds=config.rate_limit_window_s,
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
        self._send_bytes(
            HTTPStatus.OK,
            data,
            content_type,
            cache_control=cache_control,
            compressible=ext in COMPRESSIBLE_EXTS,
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
        if path == "/api/waitlist/export":
            query = urllib.parse.parse_qs(parsed.query)
            self._handle_waitlist_export(query, head_only=head_only)
            return
        if path.startswith("/api/"):
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED if path == "/api/waitlist" else HTTPStatus.NOT_FOUND,
                {"ok": False, "error": "method_not_allowed" if path == "/api/waitlist" else "not_found"},
                head_only=head_only,
            )
            return
        self._serve_static(path, head_only=head_only)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/waitlist":
            self._handle_waitlist_post()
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
    rate_limit_max: int | None = None,
    rate_limit_window_s: float | None = None,
    trust_proxy_headers: bool | None = None,
    trusted_proxy_hops: int | None = None,
    log_stream: Any = None,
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

    config = SiteConfig(
        dist_dir=resolved_dist,
        db_path=resolved_db,
        host=resolved_host,
        port=resolved_port,
        site_base_url=resolved_base_url,
        admin_token=resolved_token,
        webhook_url=resolved_webhook,
        rate_limit_max=resolved_rl_max,
        rate_limit_window_s=resolved_rl_win,
        trust_proxy_headers=resolved_trust_proxy,
        trusted_proxy_hops=resolved_proxy_hops,
        log_stream=log_stream,
    )
    return WolfePackHTTPServer((resolved_host, resolved_port), config)


def main() -> int:
    server = create_server()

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
