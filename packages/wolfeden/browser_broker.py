"""Core Authenticated Browser Runtime & Broker (browser.session@1.0.0).

Manages isolated Zone C Chromium profiles, a hard-enforced control-ownership
state machine (AGENT_CONTROL / HUMAN_TAKEOVER / PAUSED_APPROVAL / STOPPED),
mediated Playwright actions (zero raw CDP, zero Runtime.evaluate), adaptive
streamed JPEG frames, host-local pop-out toggle, and an append-only ISO-8601
UTC JSONL audit log with zero keystroke or credential leakage.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit, urlunsplit
import uuid

try:
    from . import browser_policy, browser_scrubber
except ImportError:  # pragma: no cover - flat sys.path import used by standalone tests
    import browser_policy  # type: ignore[no-redef]
    import browser_scrubber  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Public constants & exceptions
# ---------------------------------------------------------------------------

STATE_IDLE = "IDLE"
STATE_AGENT_CONTROL = "AGENT_CONTROL"
STATE_HUMAN_TAKEOVER = "HUMAN_TAKEOVER"
STATE_PAUSED_APPROVAL = "PAUSED_APPROVAL"
STATE_STOPPED = "STOPPED"

ALL_STATES: tuple[str, ...] = (
    STATE_IDLE,
    STATE_AGENT_CONTROL,
    STATE_HUMAN_TAKEOVER,
    STATE_PAUSED_APPROVAL,
    STATE_STOPPED,
)
ACTIVE_STATES: frozenset[str] = frozenset(
    (STATE_IDLE, STATE_AGENT_CONTROL, STATE_HUMAN_TAKEOVER, STATE_PAUSED_APPROVAL)
)

BROWSER_PROFILES_DIR_ENV = "WOLFEPACK_BROWSER_PROFILES_DIR"
BROWSER_AUDIT_PATH_ENV = "WOLFEPACK_BROWSER_AUDIT_PATH"
BROWSER_TEST_MODE_ENV = "WOLFEPACK_BROWSER_TEST_MODE"

MAX_CONCURRENT_SESSIONS = 2
DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 800
DEFAULT_PAUSE_AFTER_SEC = 600.0
DEFAULT_STOP_AFTER_SEC = 1800.0
MAX_WAIT_MS = 10000
MAX_SUBSCRIBERS_PER_SESSION = 32
MAX_SUBSCRIBER_QUEUE = 64
MAX_AUDIT_LIMIT = 1000

ALLOWED_ACTIONS: frozenset[str] = frozenset(
    (
        "navigate",
        "click",
        "type",
        "select",
        "scroll",
        "wait",
        "a11y_snapshot",
        "extract_text",
    )
)

FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    (
        "evaluate",
        "eval",
        "js",
        "execute_script",
        "cdp",
        "raw_cdp",
        "get_cookies",
        "getcookies",
        "get_all_cookies",
        "network.getcookies",
        "network.getallcookies",
        "storage.getcookies",
        "document.cookie",
        "localstorage",
        "sessionstorage",
        "indexeddb",
        "addscripttoevaluateonnewdocument",
    )
)

_FORBIDDEN_ACTION_SUBSTRINGS: tuple[str, ...] = (
    "evaluate",
    "cdp",
    "cookie",
    "execute_script",
    "indexeddb",
    "localstorage",
    "sessionstorage",
    "addscripttoevaluateonnewdocument",
)
_FORBIDDEN_ACTION_PREFIXES: tuple[str, ...] = (
    "network.",
    "storage.",
    "runtime.",
    "page.addscript",
)

_ALLOWED_URL_SCHEMES: frozenset[str] = frozenset(("http", "https"))
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9_-]+")
_SENSITIVE_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|cookie|authorization|auth_header|otp|mfa_code|cvv|card_number|api_key)",
    re.IGNORECASE,
)
_SENSITIVE_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)(set-cookie\s*:\s*)[^\r\n]+"),
    re.compile(r"(?i)(authorization\s*:\s*)[^\r\n]+"),
    re.compile(r"(?i)((?:session_?id|csrf|token|secret|password|passwd|otp)=)[^&\s;\"']+"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)

# Minimal valid 1x1 JPEG image (JFIF header + Huffman tables + EOI marker).
_TINY_VALID_JPEG: bytes = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000"
    "ffdb004300080606070605080707070909080a0c"
    "140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20"
    "242e2720222c231c1c2837292c30313434341f27"
    "393d38323c2e333432ffc0000b08000100010101"
    "1100ffc400140001000000000000000000000000"
    "00000009ffc40014100100000000000000000000"
    "000000000000ffda0008010100003f00d2cf20ffd9"
)

_REGISTRY_FILENAME = "profiles.json"
_FAKE_STATE_FILENAME = "fake-state.json"
_REDACTED_SECRET = "[REDACTED_SECRET]"


class BrowserError(RuntimeError):
    """Base error for all Browser Broker failures."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status: int = 500,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.code = str(code or "browser_error")
        self.status = int(status)
        self.message = str(message or self.code)
        self.extra = dict(extra) if extra else {}
        super().__init__(self.message)

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.extra:
            body.update(self.extra)
        return body


class BrowserValidationError(BrowserError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=400, extra=extra)


class BrowserPermissionError(BrowserError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=403, extra=extra)


class BrowserNotFoundError(BrowserError):
    def __init__(
        self,
        code: str = "not_found",
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=404, extra=extra)


class BrowserConflictError(BrowserError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=409, extra=extra)


# ---------------------------------------------------------------------------
# Path, time, validation, and redaction helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _utc_now_iso() -> str:
    return _format_utc(_utc_now())


def _parse_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return _utc_now()


def get_profiles_dir() -> Path:
    """Resolve the Zone C browser profiles directory at call time."""
    override = os.environ.get(BROWSER_PROFILES_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".wolfepack" / "local" / "browser-profiles"


def get_audit_path() -> Path:
    """Resolve the Zone C browser audit JSONL path at call time."""
    override = os.environ.get(BROWSER_AUDIT_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".wolfepack" / "local" / "browser-audit.jsonl"


def is_test_mode() -> bool:
    return os.environ.get(BROWSER_TEST_MODE_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _validate_profile_id(profile_id: Any) -> str:
    if not isinstance(profile_id, str):
        raise BrowserValidationError("invalid_profile_id", "profile_id must be a string")
    pid = profile_id.strip()
    if not pid or "/" in pid or "\\" in pid or ".." in pid:
        raise BrowserValidationError("invalid_profile_id", "profile_id contains disallowed characters")
    if not _PROFILE_ID_RE.match(pid):
        raise BrowserValidationError(
            "invalid_profile_id",
            "profile_id must match ^[a-z0-9][a-z0-9_-]{1,47}$",
        )
    return pid


def _derive_profile_id(label: str) -> str:
    slug = _SLUG_STRIP_RE.sub("-", label.strip().lower()).strip("-_")
    if not slug or not slug[0].isalnum():
        slug = "profile"
    suffix = uuid.uuid4().hex[:6]
    max_slug = 48 - len(suffix) - 1
    slug = slug[:max_slug].rstrip("-_") or "profile"
    candidate = f"{slug}-{suffix}"
    if not _PROFILE_ID_RE.match(candidate):
        candidate = f"prof-{suffix}"
    return candidate


def _safe_profile_dir(profiles_dir: Path, profile_id: str) -> Path:
    pid = _validate_profile_id(profile_id)
    base = profiles_dir.resolve()
    target = (base / pid).resolve()
    if target == base or not target.is_relative_to(base):
        raise BrowserValidationError("invalid_profile_path", "profile path escapes profiles root")
    return target


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _scrub_text(text: str, max_len: int = 512) -> str:
    out = str(text or "")
    for pat in _SENSITIVE_TEXT_PATTERNS:
        if pat.groups >= 1:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    if len(out) > max_len:
        out = out[:max_len] + "..."
    return out


def _url_origin_path(url: str) -> str:
    text = str(url or "").strip()
    if not text or text == "about:blank":
        return "about:blank"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "[invalid-url]"
    if parts.scheme not in ("http", "https"):
        return f"{parts.scheme}:" if parts.scheme else ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", "", ""))


def _validate_navigation_url(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        raise BrowserValidationError("invalid_url", "URL is required")
    if text == "about:blank":
        return text
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise BrowserValidationError("invalid_url", f"Malformed URL: {exc}") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        raise BrowserPermissionError(
            "url_scheme_forbidden",
            f"URL scheme '{scheme or 'unknown'}' is not allowed",
        )
    if not parts.netloc:
        raise BrowserValidationError("invalid_url", "URL must include a host")
    return text


def _normalize_string_list(values: list[str] | None, *, lower: bool = False) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if lower:
            cleaned = cleaned.lower().rstrip(".")
        if not cleaned or any(ord(ch) < 32 for ch in cleaned):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _is_forbidden_action(action: str) -> bool:
    if action in FORBIDDEN_ACTIONS:
        return True
    if any(action.startswith(prefix) for prefix in _FORBIDDEN_ACTION_PREFIXES):
        return True
    if any(sub in action for sub in _FORBIDDEN_ACTION_SUBSTRINGS):
        return True
    return False


def _sanitize_action_params_summary(action: str, params: dict[str, Any]) -> str:
    if action == "navigate":
        return f"navigate {_url_origin_path(str(params.get('url', '')))}"
    if action == "click":
        selector = str(params.get("selector") or "")
        role = str(params.get("role") or "")
        name = str(params.get("name") or "")
        if role or name:
            return _scrub_text(f"role={role} name={name}", 160)
        return _scrub_text(f"selector={selector}", 160)
    if action == "type":
        selector = str(params.get("selector") or "")
        text_val = params.get("text")
        text_len = len(text_val) if isinstance(text_val, str) else 0
        return _scrub_text(f"selector={selector} text_len={text_len}", 160)
    if action == "select":
        selector = str(params.get("selector") or "")
        return _scrub_text(f"selector={selector}", 160)
    if action == "scroll":
        return f"dx={int(params.get('dx', 0) or 0)} dy={int(params.get('dy', 0) or 0)}"
    if action == "wait":
        ms = params.get("ms")
        selector = str(params.get("selector") or "")
        if selector:
            return _scrub_text(f"selector={selector} ms={ms}", 160)
        return f"ms={ms}"
    return action


def _sanitize_audit_payload(obj: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, val in obj.items():
        if _SENSITIVE_KEY_RE.search(str(key)):
            continue
        if isinstance(val, str):
            clean[key] = _scrub_text(val, 512)
        elif isinstance(val, (int, float, bool)) or val is None:
            clean[key] = val
        elif isinstance(val, list):
            clean[key] = [_scrub_text(str(v), 128) for v in val[:32]]
        elif isinstance(val, dict):
            clean[key] = _sanitize_audit_payload(val)
        else:
            clean[key] = _scrub_text(str(val), 128)
    return clean


def _put_bounded(q: "queue.Queue[dict[str, Any]]", item: dict[str, Any]) -> None:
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
    except queue.Full:
        pass


def _kill_process_tree(pid: int) -> None:
    if not pid or pid <= 0 or pid == os.getpid():
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
        else:
            try:
                pgid = os.getpgid(pid)
                if pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except OSError:
                os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _find_chromium_pids_for_profile(user_data_dir: Path) -> list[int]:
    """Best-effort lookup of OS browser processes referencing user_data_dir."""
    needle = str(user_data_dir.resolve()).lower()
    if not needle:
        return []
    pids: list[int] = []
    try:
        if os.name == "nt":
            escaped = needle.replace("'", "''")
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.ProcessId -ne $PID -and $_.Name -match 'chrom|headless_shell|msedge' "
                "-and $_.CommandLine -and $_.CommandLine.ToLower().Contains('"
                + escaped
                + "') } | Select-Object -ExpandProperty ProcessId"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            for line in (proc.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid != os.getpid():
                        pids.append(pid)
        else:
            proc_root = Path("/proc")
            if proc_root.is_dir():
                for entry in proc_root.iterdir():
                    if not entry.name.isdigit():
                        continue
                    try:
                        cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "ignore").lower()
                        if needle in cmdline:
                            pid = int(entry.name)
                            if pid != os.getpid():
                                pids.append(pid)
                    except OSError:
                        continue
    except Exception:
        return []
    return pids


# ---------------------------------------------------------------------------
# Driver protocol & implementations
# ---------------------------------------------------------------------------


class BrowserDriver(Protocol):
    def start(
        self,
        user_data_dir: Path,
        *,
        initial_url: str,
        headless: bool,
        on_frame: Callable[[bytes, int, int], None],
    ) -> dict[str, Any]: ...

    def execute_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]: ...

    def send_human_input(self, event: dict[str, Any]) -> dict[str, Any]: ...

    def is_sensitive_field_focused(self) -> bool: ...

    def set_popout(self, visible: bool) -> dict[str, Any]: ...

    def capture_frame(self) -> bytes | None: ...

    def get_url_and_title(self) -> tuple[str, str]: ...

    def get_pid(self) -> int | None: ...

    def close(self, timeout_s: float = 2.0) -> None: ...


class InMemoryFakeDriver:
    """Fast deterministic driver for hermetic unit tests.

    Persists simulated cookies/storage under ``<user_data_dir>/fake-state.json``
    so profile isolation and restart persistence work identically to Chromium
    without launching a real browser process.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.user_data_dir: Path | None = None
        self.url: str = "about:blank"
        self.title: str = "New Tab"
        self.headless: bool = True
        self.closed: bool = False
        self.sensitive_field_focused: bool = False
        self.human_inputs: list[dict[str, Any]] = []
        self.actions: list[tuple[str, dict[str, Any]]] = []
        self.scroll_x: int = 0
        self.scroll_y: int = 0
        self._cookies: dict[str, str] = {}
        self._storage: dict[str, str] = {}
        self._inputs: dict[str, dict[str, str]] = {}
        self._page_title_override: str | None = None
        self._page_text_override: str | None = None
        self._page_a11y_override: list[dict[str, Any]] | None = None
        self._egress_checker: Callable[[str], tuple[bool, str, str]] | None = None
        self._on_frame: Callable[[bytes, int, int], None] | None = None
        self.width: int = DEFAULT_VIEWPORT_WIDTH
        self.height: int = DEFAULT_VIEWPORT_HEIGHT
        self.frame_count: int = 0

    def _state_path(self) -> Path | None:
        if self.user_data_dir is None:
            return None
        return self.user_data_dir / _FAKE_STATE_FILENAME

    def _load_state(self) -> None:
        path = self._state_path()
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            cookies = data.get("cookies")
            storage = data.get("storage")
            if isinstance(cookies, dict):
                self._cookies = {str(k): str(v) for k, v in cookies.items()}
            if isinstance(storage, dict):
                self._storage = {str(k): str(v) for k, v in storage.items()}

    def _save_state(self) -> None:
        path = self._state_path()
        if path is None:
            return
        _atomic_write_json(
            path,
            {
                "cookies": dict(self._cookies),
                "storage": dict(self._storage),
                "last_url": self.url,
                "saved_at": _utc_now_iso(),
            },
        )

    def _emit_frame(self) -> None:
        self.frame_count += 1
        cb = self._on_frame
        if cb is not None:
            cb(_TINY_VALID_JPEG, self.width, self.height)

    # Test convenience helpers (not exposed via Broker API)
    def set_cookie(self, name: str, value: str) -> None:
        with self._lock:
            self._cookies[str(name)] = str(value)
            self._save_state()

    def has_cookie(self, name: str) -> bool:
        with self._lock:
            return str(name) in self._cookies

    def set_sensitive_field_focused(self, focused: bool) -> None:
        with self._lock:
            self.sensitive_field_focused = bool(focused)

    def set_field_meta(self, selector: str, *, field_type: str = "text", value: str = "") -> None:
        with self._lock:
            self._inputs[str(selector)] = {"type": field_type, "value": value}

    def set_page_content(
        self,
        *,
        title: str | None = None,
        text: str | None = None,
        a11y: list[dict[str, Any]] | None = None,
    ) -> None:
        """Test helper to inject simulated DOM/a11y content for security tests."""
        with self._lock:
            self._page_title_override = title
            self._page_text_override = text
            self._page_a11y_override = list(a11y) if a11y is not None else None

    def set_egress_checker(self, checker: Callable[[str], tuple[bool, str, str]] | None) -> None:
        with self._lock:
            self._egress_checker = checker

    def get_page_signals(self) -> dict[str, Any]:
        with self._lock:
            title = self._page_title_override if self._page_title_override is not None else self.title
            parts: list[str] = []
            if self._page_text_override is not None:
                parts.append(self._page_text_override)
            nodes: list[dict[str, Any]] = []
            if self._page_a11y_override is not None:
                nodes.extend(dict(n) for n in self._page_a11y_override if isinstance(n, dict))
            for sel, meta in self._inputs.items():
                ftype = meta.get("type", "text").lower()
                if ftype in ("password", "one-time-code"):
                    nodes.append({"role": "textbox", "selector": sel, "type": ftype, "value": _REDACTED_SECRET})
            return {
                "url": self.url,
                "title": title,
                "text": "\n".join(parts),
                "a11y": nodes,
            }

    # BrowserDriver protocol
    def start(
        self,
        user_data_dir: Path,
        *,
        initial_url: str,
        headless: bool,
        on_frame: Callable[[bytes, int, int], None],
    ) -> dict[str, Any]:
        with self._lock:
            self.user_data_dir = Path(user_data_dir)
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
            self._load_state()
            self.url = initial_url or "about:blank"
            self.title = "Blank" if self.url == "about:blank" else f"Page: {_url_origin_path(self.url)}"
            self.headless = bool(headless)
            self.closed = False
            self._on_frame = on_frame
            self._emit_frame()
            return {
                "url": self.url,
                "title": self.title,
                "headless": self.headless,
                "width": self.width,
                "height": self.height,
            }

    def execute_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self.closed:
                raise BrowserConflictError("browser_session_stopped", "Driver is closed")
            self.actions.append((action, dict(params)))
            if action == "navigate":
                url = _validate_navigation_url(str(params.get("url", "")))
                self.url = url
                self.title = "Blank" if url == "about:blank" else f"Page: {_url_origin_path(url)}"
                self._save_state()
                self._emit_frame()
                return {"ok": True, "action": action, "url": self.url, "title": self.title}
            if action == "click":
                selector = str(params.get("selector") or params.get("name") or "")
                self._emit_frame()
                return {"ok": True, "action": action, "selector": selector, "url": self.url}
            if action == "type":
                selector = str(params.get("selector") or "")
                text = str(params.get("text") or "")
                meta = self._inputs.setdefault(selector, {"type": "text", "value": ""})
                meta["value"] = text
                self._emit_frame()
                return {"ok": True, "action": action, "selector": selector, "length": len(text)}
            if action == "select":
                selector = str(params.get("selector") or "")
                value = str(params.get("value") or "")
                self._inputs.setdefault(selector, {"type": "select", "value": ""})["value"] = value
                self._emit_frame()
                return {"ok": True, "action": action, "selector": selector}
            if action == "scroll":
                self.scroll_x += int(params.get("dx", 0) or 0)
                self.scroll_y += int(params.get("dy", 0) or 0)
                self._emit_frame()
                return {"ok": True, "action": action, "scroll_x": self.scroll_x, "scroll_y": self.scroll_y}
            if action == "wait":
                ms = int(params.get("ms", 0) or 0)
                if ms > MAX_WAIT_MS:
                    raise BrowserValidationError("wait_timeout_exceeded", f"wait ms must be <= {MAX_WAIT_MS}")
                if ms > 0:
                    time.sleep(min(ms, 50) / 1000.0)
                return {"ok": True, "action": action, "ms": ms}
            if action == "a11y_snapshot":
                nodes: list[dict[str, Any]] = []
                if self._page_a11y_override is not None:
                    for raw_node in self._page_a11y_override:
                        node = dict(raw_node)
                        ntype = str(node.get("type") or "").strip().lower()
                        nac = str(node.get("autocomplete") or "").strip().lower()
                        if ntype in ("password", "one-time-code") or nac in ("current-password", "new-password", "one-time-code") or nac.startswith("cc-"):
                            if "value" in node:
                                node["value"] = _REDACTED_SECRET
                        nodes.append(node)
                for sel, meta in self._inputs.items():
                    ftype = meta.get("type", "text").lower()
                    val = _REDACTED_SECRET if ftype in ("password", "one-time-code") else meta.get("value", "")
                    nodes.append({"role": "textbox", "selector": sel, "type": ftype, "value": val})
                return {
                    "ok": True,
                    "action": action,
                    "url": self.url,
                    "title": self._page_title_override if self._page_title_override is not None else self.title,
                    "signed_in": bool(self._cookies),
                    "nodes": nodes,
                }
            if action == "extract_text":
                effective_title = self._page_title_override if self._page_title_override is not None else self.title
                parts = [f"{effective_title} ({_url_origin_path(self.url)})"]
                if self._page_text_override is not None:
                    parts.append(self._page_text_override)
                for sel, meta in self._inputs.items():
                    ftype = meta.get("type", "text").lower()
                    val = _REDACTED_SECRET if ftype in ("password", "one-time-code") else meta.get("value", "")
                    parts.append(f"{sel}: {val}")
                return {
                    "ok": True,
                    "action": action,
                    "url": self.url,
                    "title": effective_title,
                    "text": "\n".join(parts),
                }
            raise BrowserValidationError("unsupported_action", f"Unsupported action: {action}")

    def send_human_input(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self.closed:
                raise BrowserConflictError("browser_session_stopped", "Driver is closed")
            ev_type = str(event.get("type") or "unknown").lower()
            self.human_inputs.append({"type": ev_type, "ts_utc": _utc_now_iso()})
            # Optional test convenience: allow simulated human login event without exposing values.
            if ev_type == "auth_cookie" and event.get("name"):
                self._cookies[str(event["name"])] = str(event.get("value", "session"))
                self._save_state()
            self._emit_frame()
            return {"ok": True, "type": ev_type}

    def is_sensitive_field_focused(self) -> bool:
        with self._lock:
            return bool(self.sensitive_field_focused)

    def set_popout(self, visible: bool) -> dict[str, Any]:
        with self._lock:
            if self.closed:
                raise BrowserConflictError("browser_session_stopped", "Driver is closed")
            self.headless = not bool(visible)
            self._emit_frame()
            return {"visible": bool(visible), "headless": self.headless, "url": self.url}

    def capture_frame(self) -> bytes | None:
        with self._lock:
            if self.closed:
                return None
            return _TINY_VALID_JPEG

    def get_url_and_title(self) -> tuple[str, str]:
        with self._lock:
            return self.url, self.title

    def get_pid(self) -> int | None:
        return None

    def close(self, timeout_s: float = 2.0) -> None:  # noqa: ARG002
        with self._lock:
            if not self.closed:
                self._save_state()
                self.closed = True


_SENSITIVE_CHECK_JS = """() => {
  const el = document.activeElement;
  if (!el) return false;
  const tag = (el.tagName || '').toLowerCase();
  if (tag !== 'input' && tag !== 'textarea') return false;
  const type = (el.getAttribute('type') || '').toLowerCase();
  const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
  const name = (el.getAttribute('name') || '').toLowerCase();
  if (type === 'password') return true;
  if (['current-password', 'new-password', 'one-time-code'].includes(ac)) return true;
  if (ac.startsWith('cc-')) return true;
  if (name.includes('otp') || name.includes('totp') || name.includes('password') || name.includes('cvv')) return true;
  return false;
}"""

_EXTRACT_TEXT_JS = """() => {
  const sensitiveSelectors = 'input[type="password"], input[autocomplete="one-time-code"], input[autocomplete^="cc-"], input[autocomplete*="password"]';
  const secrets = new Set();
  for (const el of document.querySelectorAll(sensitiveSelectors)) {
    if (el.value && el.value.length > 0) secrets.add(el.value);
  }
  let text = (document.body && document.body.innerText) ? document.body.innerText : '';
  for (const s of secrets) {
    if (s) text = text.split(s).join('[REDACTED_SECRET]');
  }
  return text;
}"""

_A11Y_FALLBACK_JS = """() => {
  const items = [];
  const els = document.querySelectorAll('a, button, input, select, textarea, h1, h2, h3, [role]');
  let count = 0;
  for (const el of els) {
    if (count++ >= 200) break;
    const tag = (el.tagName || '').toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    const sensitive = type === 'password' || ac === 'one-time-code' || ac.startsWith('cc-') || ac.includes('password');
    const role = el.getAttribute('role') || tag;
    const name = (el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || el.getAttribute('name') || '').trim().slice(0, 120);
    const entry = { role, name };
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      entry.type = type || tag;
      entry.value = sensitive ? '[REDACTED_SECRET]' : String(el.value || '').slice(0, 120);
    }
    items.push(entry);
  }
  return items;
}"""


@dataclass
class _DriverCmd:
    kind: str
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


class PlaywrightBrowserDriver:
    """Chromium persistent-context driver running on a dedicated worker thread."""

    def __init__(self) -> None:
        self._cmd_queue: "queue.Queue[_DriverCmd]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._start_error: BaseException | None = None
        self._state_lock = threading.RLock()
        self._url: str = "about:blank"
        self._title: str = ""
        self._headless: bool = True
        self._user_data_dir: Path | None = None
        self._on_frame: Callable[[bytes, int, int], None] | None = None
        self._last_frame_digest: bytes = b""
        self._last_activity_monotonic: float = 0.0
        self._browser_pid: int | None = None
        self._closed: bool = False
        self._viewport_width: int = DEFAULT_VIEWPORT_WIDTH
        self._viewport_height: int = DEFAULT_VIEWPORT_HEIGHT
        self._egress_checker: Callable[[str], tuple[bool, str, str]] | None = None
        self._blocked_routes: list[dict[str, str]] = []

    def set_egress_checker(self, checker: Callable[[str], tuple[bool, str, str]] | None) -> None:
        with self._state_lock:
            self._egress_checker = checker

    def _record_blocked_route(self, req_url: str, code: str, reason: str) -> None:
        with self._state_lock:
            self._blocked_routes.append(
                {
                    "url": browser_scrubber.scrub_url(req_url),
                    "code": str(code or "blockedbyclient"),
                    "reason": browser_scrubber.scrub_text(str(reason or "")),
                }
            )
            if len(self._blocked_routes) > 100:
                del self._blocked_routes[:-100]

    def _handle_route(self, route: Any) -> None:
        req_url = ""
        try:
            req_url = str(route.request.url or "")
        except Exception:
            self._record_blocked_route("", "route_request_error", "Failed to read request URL")
            route.abort("blockedbyclient")
            return
        with self._state_lock:
            checker = self._egress_checker
        if checker is None:
            # Fail closed: never allow requests without an explicit allowlist-enforcing checker.
            self._record_blocked_route(
                req_url,
                "egress_checker_missing",
                "No egress policy checker configured; failing closed",
            )
            route.abort("blockedbyclient")
            return
        try:
            ok, code, msg = checker(req_url)
        except Exception:
            ok = False
            code = "egress_checker_error"
            msg = "Egress policy checker raised; failing closed"
        if ok:
            route.continue_()
        else:
            self._record_blocked_route(req_url, code, msg)
            route.abort("blockedbyclient")

    def start(
        self,
        user_data_dir: Path,
        *,
        initial_url: str,
        headless: bool,
        on_frame: Callable[[bytes, int, int], None],
    ) -> dict[str, Any]:
        self._user_data_dir = Path(user_data_dir).resolve()
        self._user_data_dir.mkdir(parents=True, exist_ok=True)
        self._headless = bool(headless)
        self._on_frame = on_frame
        self._stop_event.clear()
        self._ready_event.clear()
        self._start_error = None
        self._closed = False
        self._last_activity_monotonic = time.monotonic()

        self._thread = threading.Thread(
            target=self._worker_main,
            args=(initial_url or "about:blank", self._headless),
            name=f"browser-driver-{self._user_data_dir.parent.name}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready_event.wait(timeout=30.0):
            self._stop_event.set()
            raise BrowserError("driver_start_timeout", "Playwright Chromium failed to start within 30s")
        if self._start_error is not None:
            err = self._start_error
            if isinstance(err, BrowserError):
                raise err
            raise BrowserError("driver_start_failed", str(err)) from err
        url, title = self.get_url_and_title()
        return {
            "url": url,
            "title": title,
            "headless": self._headless,
            "width": self._viewport_width,
            "height": self._viewport_height,
        }

    def _submit(self, kind: str, *args: Any, timeout: float = 20.0, **kwargs: Any) -> Any:
        if self._closed or self._stop_event.is_set():
            raise BrowserConflictError("browser_session_stopped", "Browser driver is stopped")
        cmd = _DriverCmd(kind=kind, args=args, kwargs=kwargs)
        self._cmd_queue.put(cmd)
        if not cmd.done.wait(timeout=timeout):
            raise BrowserError("driver_action_timeout", f"Action '{kind}' timed out after {timeout}s")
        if cmd.error is not None:
            raise cmd.error
        return cmd.result

    def execute_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._submit("action", action, dict(params), timeout=25.0)

    def send_human_input(self, event: dict[str, Any]) -> dict[str, Any]:
        return self._submit("human_input", dict(event), timeout=10.0)

    def is_sensitive_field_focused(self) -> bool:
        try:
            return bool(self._submit("is_sensitive", timeout=5.0))
        except BrowserError:
            return True

    def set_popout(self, visible: bool) -> dict[str, Any]:
        return self._submit("popout", bool(visible), timeout=25.0)

    def capture_frame(self) -> bytes | None:
        if self._closed or self._stop_event.is_set():
            return None
        try:
            return self._submit("capture_frame", timeout=5.0)
        except BrowserError:
            return None

    def get_url_and_title(self) -> tuple[str, str]:
        with self._state_lock:
            return self._url, self._title

    def get_pid(self) -> int | None:
        with self._state_lock:
            return self._browser_pid

    def get_page_signals(self) -> dict[str, Any]:
        if self._closed or self._stop_event.is_set():
            return {"url": self._url, "title": self._title, "text": "", "a11y": []}
        try:
            return self._submit("page_signals", timeout=5.0)
        except BrowserError:
            url, title = self.get_url_and_title()
            return {"url": url, "title": title, "text": "", "a11y": []}

    def close(self, timeout_s: float = 2.0) -> None:
        self._closed = True
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._cmd_queue.put(_DriverCmd(kind="stop"))
            self._thread.join(timeout=max(0.1, float(timeout_s)))
        # Ensure zero orphaned Chromium processes remain for this profile dir.
        known_pid = self.get_pid()
        if self._thread is not None and self._thread.is_alive():
            if known_pid:
                _kill_process_tree(known_pid)
            if self._user_data_dir is not None:
                for pid in _find_chromium_pids_for_profile(self._user_data_dir):
                    _kill_process_tree(pid)
            self._thread.join(timeout=0.5)
        elif self._user_data_dir is not None:
            # Sweep any lingering Chromium helper PIDs (e.g. crashpad/GPU) still bound to this profile.
            for pid in _find_chromium_pids_for_profile(self._user_data_dir):
                _kill_process_tree(pid)

    # ------------------------------------------------------------------
    # Worker thread (owns Playwright sync API exclusively)
    # ------------------------------------------------------------------

    def _capture_and_emit(self, page: Any, *, force: bool = False) -> bytes | None:
        try:
            data = page.screenshot(type="jpeg", quality=68)
        except Exception:
            return None
        if not data:
            return None
        digest = hashlib.blake2b(data, digest_size=8).digest()
        if not force and digest == self._last_frame_digest:
            return data
        self._last_frame_digest = digest
        cb = self._on_frame
        if cb is not None:
            try:
                cb(data, self._viewport_width, self._viewport_height)
            except Exception:
                pass
        return data

    def _launch_context(self, pw: Any, *, headless: bool) -> tuple[Any, Any]:
        assert self._user_data_dir is not None
        context = pw.chromium.launch_persistent_context(
            str(self._user_data_dir),
            headless=headless,
            viewport={"width": self._viewport_width, "height": self._viewport_height},
        )
        # Network-layer egress firewall: block SSRF & non-allowlisted domains for all frames/subresources.
        context.route("**/*", self._handle_route)
        page = context.pages[0] if context.pages else context.new_page()
        pids = _find_chromium_pids_for_profile(self._user_data_dir)
        with self._state_lock:
            self._headless = bool(headless)
            self._browser_pid = pids[0] if pids else None
        return context, page

    def _refresh_meta(self, page: Any) -> tuple[str, str]:
        try:
            url = page.url or "about:blank"
        except Exception:
            url = self._url
        try:
            title = page.title() or ""
        except Exception:
            title = self._title
        with self._state_lock:
            self._url = url
            self._title = title
        return url, title

    def _worker_main(self, initial_url: str, headless: bool) -> None:
        pw = None
        context = None
        page = None
        try:
            from playwright.sync_api import sync_playwright

            pw = sync_playwright().start()
            context, page = self._launch_context(pw, headless=headless)
            if initial_url and initial_url != "about:blank":
                safe_url = _validate_navigation_url(initial_url)
                page.goto(safe_url, wait_until="domcontentloaded", timeout=15000)
            self._refresh_meta(page)
            self._capture_and_emit(page, force=True)
            self._ready_event.set()

            while not self._stop_event.is_set():
                now = time.monotonic()
                idle_for = now - self._last_activity_monotonic
                wait_s = 0.2 if idle_for < 2.0 else 1.0
                try:
                    cmd = self._cmd_queue.get(timeout=wait_s)
                except queue.Empty:
                    self._capture_and_emit(page, force=False)
                    continue

                if cmd.kind == "stop":
                    cmd.done.set()
                    break

                try:
                    if cmd.kind == "action":
                        self._last_activity_monotonic = time.monotonic()
                        cmd.result = self._run_action(page, cmd.args[0], cmd.args[1])
                        self._refresh_meta(page)
                        self._capture_and_emit(page, force=True)
                    elif cmd.kind == "human_input":
                        self._last_activity_monotonic = time.monotonic()
                        cmd.result = self._run_human_input(page, cmd.args[0])
                        self._refresh_meta(page)
                        self._capture_and_emit(page, force=True)
                    elif cmd.kind == "is_sensitive":
                        cmd.result = bool(page.evaluate(_SENSITIVE_CHECK_JS))
                    elif cmd.kind == "page_signals":
                        url, title = self._refresh_meta(page)
                        try:
                            text = str(page.evaluate(_EXTRACT_TEXT_JS) or "")
                        except Exception:
                            text = ""
                        try:
                            nodes = page.evaluate(_A11Y_FALLBACK_JS)
                        except Exception:
                            nodes = []
                        cmd.result = {
                            "url": url,
                            "title": title,
                            "text": text,
                            "a11y": nodes,
                        }
                    elif cmd.kind == "capture_frame":
                        cmd.result = self._capture_and_emit(page, force=True)
                    elif cmd.kind == "popout":
                        visible = bool(cmd.args[0])
                        current_url, _ = self._refresh_meta(page)
                        try:
                            context.close()
                        except Exception:
                            pass
                        context, page = self._launch_context(pw, headless=not visible)
                        if current_url and current_url != "about:blank":
                            page.goto(current_url, wait_until="domcontentloaded", timeout=15000)
                        url, title = self._refresh_meta(page)
                        self._capture_and_emit(page, force=True)
                        cmd.result = {
                            "visible": visible,
                            "headless": not visible,
                            "url": url,
                            "title": title,
                        }
                    else:
                        cmd.error = BrowserValidationError("unsupported_driver_cmd", f"Unknown cmd: {cmd.kind}")
                except BaseException as exc:
                    cmd.error = exc
                finally:
                    cmd.done.set()
        except BaseException as exc:
            self._start_error = exc
            self._ready_event.set()
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            while not self._cmd_queue.empty():
                try:
                    pending = self._cmd_queue.get_nowait()
                    pending.error = BrowserConflictError("browser_session_stopped", "Browser driver closed")
                    pending.done.set()
                except queue.Empty:
                    break

    def _run_action(self, page: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "navigate":
            url = _validate_navigation_url(str(params.get("url", "")))
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            return {"ok": True, "action": action, "url": page.url, "title": page.title()}
        if action == "click":
            selector = params.get("selector")
            role = params.get("role")
            name = params.get("name")
            if selector:
                page.locator(str(selector)).first.click(timeout=10000)
            elif role:
                page.get_by_role(str(role), name=str(name) if name is not None else None).first.click(
                    timeout=10000
                )
            else:
                raise BrowserValidationError("missing_selector", "click requires selector or role")
            return {"ok": True, "action": action, "url": page.url}
        if action == "type":
            selector = params.get("selector")
            if not selector:
                raise BrowserValidationError("missing_selector", "type requires selector")
            text = str(params.get("text", ""))
            page.locator(str(selector)).first.fill(text, timeout=10000)
            return {"ok": True, "action": action, "selector": str(selector), "length": len(text)}
        if action == "select":
            selector = params.get("selector")
            if not selector:
                raise BrowserValidationError("missing_selector", "select requires selector")
            value = params.get("value")
            page.locator(str(selector)).first.select_option(str(value), timeout=10000)
            return {"ok": True, "action": action, "selector": str(selector)}
        if action == "scroll":
            dx = float(params.get("dx", 0) or 0)
            dy = float(params.get("dy", 0) or 0)
            page.mouse.wheel(dx, dy)
            return {"ok": True, "action": action, "dx": dx, "dy": dy}
        if action == "wait":
            ms = int(params.get("ms", 0) or 0)
            if ms < 0 or ms > MAX_WAIT_MS:
                raise BrowserValidationError("wait_timeout_exceeded", f"wait ms must be 0..{MAX_WAIT_MS}")
            selector = params.get("selector")
            if selector:
                page.locator(str(selector)).first.wait_for(timeout=ms or 5000)
            else:
                page.wait_for_timeout(ms)
            return {"ok": True, "action": action, "ms": ms}
        if action == "a11y_snapshot":
            nodes: Any
            try:
                nodes = page.evaluate(_A11Y_FALLBACK_JS)
            except Exception:
                nodes = []
            return {
                "ok": True,
                "action": action,
                "url": page.url,
                "title": page.title(),
                "nodes": nodes,
            }
        if action == "extract_text":
            text = str(page.evaluate(_EXTRACT_TEXT_JS) or "")
            return {
                "ok": True,
                "action": action,
                "url": page.url,
                "title": page.title(),
                "text": text,
            }
        raise BrowserValidationError("unsupported_action", f"Unsupported action: {action}")

    def _run_human_input(self, page: Any, event: dict[str, Any]) -> dict[str, Any]:
        ev_type = str(event.get("type") or "").lower()
        x = float(event.get("x", 0) or 0)
        y = float(event.get("y", 0) or 0)
        button = str(event.get("button") or "left")
        if ev_type == "click":
            page.mouse.click(x, y, button=button)
        elif ev_type == "dblclick":
            page.mouse.dblclick(x, y, button=button)
        elif ev_type == "mousedown":
            page.mouse.move(x, y)
            page.mouse.down(button=button)
        elif ev_type == "mouseup":
            page.mouse.move(x, y)
            page.mouse.up(button=button)
        elif ev_type == "mousemove":
            page.mouse.move(x, y)
        elif ev_type == "wheel":
            page.mouse.wheel(float(event.get("dx", 0) or 0), float(event.get("dy", 0) or 0))
        elif ev_type in ("keydown", "press"):
            key = str(event.get("key") or "")
            if key:
                page.keyboard.press(key)
        elif ev_type == "keyup":
            key = str(event.get("key") or "")
            if key:
                page.keyboard.up(key)
        elif ev_type in ("text", "type", "inserttext"):
            text = str(event.get("text") or "")
            if text:
                page.keyboard.insert_text(text)
        elif ev_type == "touch":
            page.mouse.click(x, y)
        else:
            raise BrowserValidationError("unsupported_input_event", f"Unsupported input event: {ev_type}")
        return {"ok": True, "type": ev_type}


# ---------------------------------------------------------------------------
# Session state & BrowserBroker
# ---------------------------------------------------------------------------


@dataclass
class _BrowserSession:
    session_id: str
    profile_id: str
    project_id: str
    owner_thread_id: str
    requested_scopes: list[str]
    state: str
    owner: str
    url: str
    title: str
    started_at: str
    last_activity_at: str
    driver: BrowserDriver
    pending_reason: str = ""
    pending_approval_id: str = ""
    stopped_at: str = ""
    popout_visible: bool = False
    latest_frame: dict[str, Any] | None = None
    frame_seq: int = 0
    subscribers: list["queue.Queue[dict[str, Any]]"] = field(default_factory=list)
    allowed_domains: list[str] = field(default_factory=list)
    capability_scopes: list[str] = field(default_factory=list)
    denied_scopes: list[str] = field(default_factory=list)
    sso_domains: list[str] = field(default_factory=list)
    pending_action_card: dict[str, Any] | None = None
    pending_action: dict[str, Any] | None = None
    approved_action_once: dict[str, Any] | None = None
    subscriber_tiers: dict[int, str] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "id": self.session_id,
            "profile_id": self.profile_id,
            "project_id": self.project_id,
            "thread_id": self.owner_thread_id,
            "requested_scopes": list(self.requested_scopes),
            "state": self.state,
            "owner": self.owner,
            "url": browser_scrubber.scrub_url(self.url),
            "title": browser_scrubber.scrub_text(self.title),
            "pending_reason": self.pending_reason,
            "pending_approval_id": self.pending_approval_id,
            "pending_action_card": self.pending_action_card,
            "popout_visible": self.popout_visible,
            "started_at": self.started_at,
            "last_activity_at": self.last_activity_at,
            "stopped_at": self.stopped_at,
            "has_frame": self.latest_frame is not None,
            "frame_seq": self.frame_seq,
        }


PolicyHook = Callable[[dict[str, Any], str, dict[str, Any]], Any]


class BrowserBroker:
    """Core broker managing profiles, sessions, mutex state, streaming, and audit."""

    def __init__(
        self,
        *,
        driver_factory: Callable[[], BrowserDriver] | None = None,
        max_concurrent_sessions: int = MAX_CONCURRENT_SESSIONS,
        policy_engine: browser_policy.BrowserPolicyEngine | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._audit_lock = threading.RLock()
        self._driver_factory: Callable[[], BrowserDriver] = driver_factory or PlaywrightBrowserDriver
        self._max_concurrent_sessions = max(1, int(max_concurrent_sessions))
        self._sessions: dict[str, _BrowserSession] = {}
        self._policy_engine: browser_policy.BrowserPolicyEngine = (
            policy_engine if policy_engine is not None else browser_policy.BrowserPolicyEngine()
        )
        self._policy_hook: PolicyHook | None = None

    def set_policy_hook(self, hook: PolicyHook | None) -> None:
        with self._lock:
            self._policy_hook = hook

    def set_policy_engine(self, engine: browser_policy.BrowserPolicyEngine) -> None:
        with self._lock:
            self._policy_engine = engine

    # ------------------------------------------------------------------
    # Zone C Profile registry (atomic writes, zero secret fields)
    # ------------------------------------------------------------------

    def _registry_path(self) -> Path:
        return get_profiles_dir() / _REGISTRY_FILENAME

    def _load_registry_unlocked(self) -> dict[str, dict[str, Any]]:
        path = self._registry_path()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        profiles = raw.get("profiles") if isinstance(raw, dict) else raw
        if not isinstance(profiles, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for pid, rec in profiles.items():
            if isinstance(pid, str) and isinstance(rec, dict) and _PROFILE_ID_RE.match(pid):
                out[pid] = dict(rec)
        return out

    def _save_registry_unlocked(self, registry: dict[str, dict[str, Any]]) -> None:
        _atomic_write_json(
            self._registry_path(),
            {"version": 1, "profiles": registry},
        )

    def _has_active_session_for_profile_unlocked(self, profile_id: str) -> bool:
        for sess in self._sessions.values():
            if sess.profile_id == profile_id and sess.state in ACTIVE_STATES:
                return True
        return False

    def _public_profile(self, rec: dict[str, Any], *, has_active_session: bool) -> dict[str, Any]:
        return {
            "id": str(rec.get("id", "")),
            "label": str(rec.get("label", "")),
            "project_id": str(rec.get("project_id", "")),
            "allowed_domains": list(rec.get("allowed_domains") or []),
            "capability_scopes": list(rec.get("capability_scopes") or []),
            "denied_scopes": list(rec.get("denied_scopes") or []),
            "created_at": str(rec.get("created_at", "")),
            "last_used_at": str(rec.get("last_used_at", "")),
            "has_active_session": bool(has_active_session),
        }

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            registry = self._load_registry_unlocked()
            items = [
                self._public_profile(
                    rec,
                    has_active_session=self._has_active_session_for_profile_unlocked(pid),
                )
                for pid, rec in registry.items()
            ]
        items.sort(key=lambda r: (r["created_at"], r["id"]))
        return items

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        if not isinstance(profile_id, str) or not _PROFILE_ID_RE.match(profile_id.strip()):
            return None
        pid = profile_id.strip()
        with self._lock:
            registry = self._load_registry_unlocked()
            rec = registry.get(pid)
            if rec is None:
                return None
            return self._public_profile(
                rec,
                has_active_session=self._has_active_session_for_profile_unlocked(pid),
            )

    def create_profile(
        self,
        label: str,
        *,
        project_id: str = "",
        allowed_domains: list[str] | None = None,
        capability_scopes: list[str] | None = None,
        denied_scopes: list[str] | None = None,
        sso_domains: list[str] | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        clean_label = str(label or "").strip()
        if not clean_label:
            raise BrowserValidationError("invalid_label", "Profile label is required")
        pid = _validate_profile_id(profile_id) if profile_id is not None else _derive_profile_id(clean_label)
        profiles_dir = get_profiles_dir()
        profile_dir = _safe_profile_dir(profiles_dir, pid)
        user_data_dir = profile_dir / "user-data"
        now_iso = _utc_now_iso()

        with self._lock:
            registry = self._load_registry_unlocked()
            if pid in registry:
                raise BrowserConflictError("profile_exists", f"Profile '{pid}' already exists")
            user_data_dir.mkdir(parents=True, exist_ok=True)
            rec = {
                "id": pid,
                "label": clean_label,
                "project_id": str(project_id or "").strip(),
                "allowed_domains": _normalize_string_list(allowed_domains, lower=True),
                "capability_scopes": _normalize_string_list(capability_scopes, lower=True),
                "denied_scopes": _normalize_string_list(denied_scopes, lower=True),
                "created_at": now_iso,
                "last_used_at": "",
            }
            if sso_domains is not None:
                rec["sso_domains"] = _normalize_string_list(sso_domains, lower=True)
            registry[pid] = rec
            self._save_registry_unlocked(registry)
            public = self._public_profile(rec, has_active_session=False)

        self._write_audit(
            session_id="",
            profile_id=pid,
            project_id=rec["project_id"],
            actor_tier="human",
            actor_handle="",
            state=STATE_IDLE,
            event="profile_created",
            redacted=True,
        )
        return public

    def delete_profile(self, profile_id: str, *, confirm_name: str | None = None) -> dict[str, Any]:
        pid = _validate_profile_id(profile_id)
        profiles_dir = get_profiles_dir()
        profile_dir = _safe_profile_dir(profiles_dir, pid)

        with self._lock:
            registry = self._load_registry_unlocked()
            rec = registry.get(pid)
            if rec is None:
                raise BrowserNotFoundError("profile_not_found", f"Profile '{pid}' not found")
            provided = str(confirm_name or "").strip()
            if not provided or provided not in (rec["id"], rec["label"]):
                raise BrowserValidationError(
                    "confirm_name_mismatch",
                    "confirm_name must match the profile id or label",
                )
            if self._has_active_session_for_profile_unlocked(pid):
                raise BrowserConflictError(
                    "profile_in_use",
                    f"Profile '{pid}' has an active session; stop it before deleting",
                )
            if profile_dir.exists():
                resolved_root = profiles_dir.resolve()
                resolved_target = profile_dir.resolve()
                if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
                    raise BrowserValidationError("invalid_profile_path", "profile path escapes profiles root")
                shutil.rmtree(resolved_target)
            del registry[pid]
            self._save_registry_unlocked(registry)
            project_id = str(rec.get("project_id", ""))

        self._write_audit(
            session_id="",
            profile_id=pid,
            project_id=project_id,
            actor_tier="human",
            actor_handle="",
            state=STATE_STOPPED,
            event="profile_deleted",
            redacted=True,
        )
        return {"deleted": True, "id": pid}

    # ------------------------------------------------------------------
    # Audit log (append-only ISO-8601 UTC JSONL)
    # ------------------------------------------------------------------

    def _write_audit(
        self,
        *,
        session_id: str,
        profile_id: str,
        project_id: str,
        actor_tier: str,
        actor_handle: str,
        state: str,
        event: str,
        extra: dict[str, Any] | None = None,
        redacted: bool = True,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts_utc": _utc_now_iso(),
            "session_id": str(session_id or ""),
            "profile_id": str(profile_id or ""),
            "project_id": str(project_id or ""),
            "actor_tier": str(actor_tier or ""),
            "actor_handle": str(actor_handle or ""),
            "state": str(state or ""),
            "event": str(event or ""),
            "redacted": bool(redacted),
        }
        if extra:
            clean_extra = _sanitize_audit_payload(extra)
            for k, v in clean_extra.items():
                if k not in entry:
                    entry[k] = v
        # Second-pass defense-in-depth scrub guaranteeing zero credentials/keystrokes hit disk.
        entry = browser_scrubber.scrub_audit_entry(entry)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        path = get_audit_path()
        with self._audit_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
        return entry

    def read_session_audit(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        cap = max(1, min(int(limit or 200), MAX_AUDIT_LIMIT))
        path = get_audit_path()
        if not path.exists():
            return []
        entries: list[dict[str, Any]] = []
        with self._audit_lock:
            try:
                with path.open("r", encoding="utf-8") as fh:
                    for raw in fh:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            rec = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(rec, dict) and rec.get("session_id") == sid:
                            entries.append(rec)
            except OSError:
                return []
        if len(entries) > cap:
            return entries[-cap:]
        return entries

    # ------------------------------------------------------------------
    # Streaming helpers
    # ------------------------------------------------------------------

    def _broadcast_unlocked(self, sess: _BrowserSession, event: dict[str, Any]) -> None:
        is_frame = event.get("type") == "frame"
        suppress_non_human = is_frame and sess.state == STATE_HUMAN_TAKEOVER
        payload = event
        if not is_frame and isinstance(event, dict) and ("url" in event or "title" in event):
            payload = dict(event)
            if isinstance(payload.get("url"), str):
                payload["url"] = browser_scrubber.scrub_url(payload["url"])
            if isinstance(payload.get("title"), str):
                payload["title"] = browser_scrubber.scrub_text(payload["title"])
        for q in list(sess.subscribers):
            if suppress_non_human and sess.subscriber_tiers.get(id(q), "human") != "human":
                continue
            _put_bounded(q, payload)

    def _on_driver_frame(
        self,
        session_id: str,
        jpeg_bytes: bytes,
        width: int,
        height: int,
    ) -> None:
        if not jpeg_bytes:
            return
        ts_utc = _utc_now_iso()
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or sess.state == STATE_STOPPED:
                return
            sess.frame_seq += 1
            frame = {
                "mime": "image/jpeg",
                "data_b64": b64,
                "ts_utc": ts_utc,
                "width": int(width),
                "height": int(height),
                "seq": sess.frame_seq,
            }
            sess.latest_frame = frame
            self._broadcast_unlocked(
                sess,
                {
                    "type": "frame",
                    "session_id": session_id,
                    "frame": frame,
                },
            )

    def subscribe_stream(self, session_id: str, *, actor_tier: str = "human") -> "queue.Queue[dict[str, Any]]":
        tier_norm = str(actor_tier or "human").strip().lower()
        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if len(sess.subscribers) >= MAX_SUBSCRIBERS_PER_SESSION:
                raise BrowserConflictError("too_many_subscribers", "Maximum stream subscribers reached")
            q: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=MAX_SUBSCRIBER_QUEUE)
            sess.subscribers.append(q)
            sess.subscriber_tiers[id(q)] = tier_norm
            if sess.latest_frame is not None and (tier_norm == "human" or sess.state != STATE_HUMAN_TAKEOVER):
                _put_bounded(
                    q,
                    {
                        "type": "frame",
                        "session_id": session_id,
                        "frame": dict(sess.latest_frame),
                    },
                )
            return q

    def unsubscribe_stream(self, session_id: str, q: "queue.Queue[dict[str, Any]]") -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return
            sess.subscriber_tiers.pop(id(q), None)
            try:
                sess.subscribers.remove(q)
            except ValueError:
                pass

    def get_latest_frame(self, session_id: str, *, actor_tier: str = "human") -> dict[str, Any] | None:
        tier_norm = str(actor_tier or "").strip().lower()
        with self._lock:
            sess = self._require_session_unlocked(session_id)
            # Zero agent-bound screenshots during HUMAN_TAKEOVER.
            if sess.state == STATE_HUMAN_TAKEOVER and tier_norm != "human":
                return None
            return dict(sess.latest_frame) if sess.latest_frame is not None else None

    # ------------------------------------------------------------------
    # Session lifecycle & state machine
    # ------------------------------------------------------------------

    def _require_session_unlocked(self, session_id: str) -> _BrowserSession:
        sess = self._sessions.get(str(session_id or ""))
        if sess is None:
            raise BrowserNotFoundError("session_not_found", f"Browser session '{session_id}' not found")
        return sess

    def _active_session_count_unlocked(self) -> int:
        return sum(1 for s in self._sessions.values() if s.state in ACTIVE_STATES)

    def start_session(
        self,
        profile_id: str,
        *,
        project_id: str = "",
        initial_url: str = "about:blank",
        requested_scopes: list[str] | None = None,
        thread_id: str = "",
        start_in_human_takeover: bool = False,
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        pid = _validate_profile_id(profile_id)
        safe_url = _validate_navigation_url(initial_url)
        profiles_dir = get_profiles_dir()
        profile_dir = _safe_profile_dir(profiles_dir, pid)
        user_data_dir = profile_dir / "user-data"

        with self._lock:
            registry = self._load_registry_unlocked()
            rec = registry.get(pid)
            if rec is None:
                raise BrowserNotFoundError("profile_not_found", f"Profile '{pid}' not found")
            if self._active_session_count_unlocked() >= self._max_concurrent_sessions:
                raise BrowserConflictError(
                    "browser_lane_full",
                    f"Browser lane is at capacity ({self._max_concurrent_sessions} active sessions)",
                )
            allowed_domains = list(rec.get("allowed_domains") or [])
            capability_scopes = list(rec.get("capability_scopes") or [])
            denied_scopes = list(rec.get("denied_scopes") or [])
            sso_domains = list(rec.get("sso_domains") or [])
            policy_engine = self._policy_engine
            resolved_project_id = str(project_id or rec.get("project_id", "")).strip()

            if safe_url != "about:blank":
                eg_ok, eg_code, eg_msg = policy_engine.check_egress(
                    safe_url,
                    allowed_domains=allowed_domains,
                    sso_domains=sso_domains,
                )
                if not eg_ok:
                    self._write_audit(
                        session_id="",
                        profile_id=pid,
                        project_id=resolved_project_id,
                        actor_tier=actor_tier,
                        actor_handle=actor_handle,
                        state=STATE_IDLE,
                        event="session_start_denied",
                        extra={
                            "url_origin_path": browser_scrubber.scrub_url(safe_url),
                            "policy_decision": "deny",
                            "reason": eg_code,
                        },
                    )
                    raise BrowserPermissionError(eg_code, eg_msg)

            session_id = f"brw_{uuid.uuid4().hex[:8]}"
            now_iso = _utc_now_iso()
            initial_state = STATE_HUMAN_TAKEOVER if start_in_human_takeover else STATE_AGENT_CONTROL
            initial_owner = "human" if start_in_human_takeover else "agent"
            driver = self._driver_factory()
            set_checker = getattr(driver, "set_egress_checker", None)
            if callable(set_checker):
                set_checker(
                    lambda target, _eng=policy_engine, _ad=allowed_domains, _sd=sso_domains: _eng.check_egress(
                        target,
                        allowed_domains=_ad,
                        sso_domains=_sd,
                    )
                )

            sess = _BrowserSession(
                session_id=session_id,
                profile_id=pid,
                project_id=resolved_project_id,
                owner_thread_id=str(thread_id or "").strip(),
                requested_scopes=_normalize_string_list(requested_scopes, lower=True),
                state=initial_state,
                owner=initial_owner,
                url=safe_url,
                title="",
                started_at=now_iso,
                last_activity_at=now_iso,
                driver=driver,
                pending_reason="login" if start_in_human_takeover else "",
                allowed_domains=allowed_domains,
                capability_scopes=capability_scopes,
                denied_scopes=denied_scopes,
                sso_domains=sso_domains,
            )
            self._sessions[session_id] = sess

            rec["last_used_at"] = now_iso
            registry[pid] = rec
            self._save_registry_unlocked(registry)

        user_data_dir.mkdir(parents=True, exist_ok=True)
        try:
            start_info = driver.start(
                user_data_dir,
                initial_url=safe_url,
                headless=True,
                on_frame=lambda data, w, h: self._on_driver_frame(session_id, data, w, h),
            )
        except Exception:
            with self._lock:
                self._sessions.pop(session_id, None)
            try:
                driver.close(timeout_s=2.0)
            except Exception:
                pass
            raise

        with self._lock:
            sess.url = str(start_info.get("url") or safe_url)
            sess.title = str(start_info.get("title") or "")
            sess.last_activity_at = _utc_now_iso()
            snap = sess.to_public_dict()
            self._broadcast_unlocked(
                sess,
                {
                    "type": "state_changed",
                    "session_id": session_id,
                    "state": sess.state,
                    "owner": sess.owner,
                    "pending_reason": sess.pending_reason,
                    "url": browser_scrubber.scrub_url(sess.url),
                    "title": browser_scrubber.scrub_text(sess.title),
                    "ts_utc": sess.last_activity_at,
                },
            )

        self._write_audit(
            session_id=session_id,
            profile_id=pid,
            project_id=resolved_project_id,
            actor_tier=actor_tier,
            actor_handle=actor_handle,
            state=snap["state"],
            event="session_started",
            extra={"url_origin_path": _url_origin_path(snap["url"])},
        )
        return snap

    def list_sessions(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        target_project = str(project_id).strip() if project_id is not None else None
        with self._lock:
            sessions = list(self._sessions.values())
            items = [
                s.to_public_dict()
                for s in sessions
                if target_project is None or s.project_id == target_project
            ]
        items.sort(key=lambda s: (s["started_at"], s["session_id"]))
        return items

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._require_session_unlocked(session_id)
            return sess.to_public_dict()

    def execute_action(
        self,
        session_id: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        actor_tier: str = "alpha",
        actor_handle: str = "",
        thread_id: str = "",
    ) -> dict[str, Any]:
        action_norm = str(action or "").strip().lower()
        params_dict = dict(params) if isinstance(params, dict) else {}

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            if sess.state == STATE_HUMAN_TAKEOVER:
                raise BrowserConflictError(
                    "browser_human_control_active",
                    "Human takeover is active; agent actions are locked out",
                )
            if sess.state == STATE_PAUSED_APPROVAL:
                raise BrowserConflictError(
                    "browser_approval_pending",
                    "Session is paused pending human Tier-3 approval",
                )
            if sess.state != STATE_AGENT_CONTROL:
                raise BrowserConflictError("browser_not_in_agent_control", f"Session state is {sess.state}")
            if sess.owner_thread_id and str(thread_id or "").strip() != sess.owner_thread_id:
                raise BrowserPermissionError(
                    "browser_thread_mismatch",
                    "Caller thread does not own this browser session",
                )
            profile_id = sess.profile_id
            project_id = sess.project_id
            state = sess.state
            driver = sess.driver
            hook = self._policy_hook
            policy_engine = self._policy_engine
            session_snapshot = sess.to_public_dict()
            session_snapshot["allowed_domains"] = list(sess.allowed_domains)
            session_snapshot["capability_scopes"] = list(sess.capability_scopes)
            session_snapshot["denied_scopes"] = list(sess.denied_scopes)
            session_snapshot["sso_domains"] = list(sess.sso_domains)
            approved_once = sess.approved_action_once

        if _is_forbidden_action(action_norm):
            self._write_audit(
                session_id=session_id,
                profile_id=profile_id,
                project_id=project_id,
                actor_tier=actor_tier,
                actor_handle=actor_handle,
                state=state,
                event="action_denied",
                extra={"action": action_norm, "policy_decision": "deny", "reason": "action_forbidden"},
            )
            raise BrowserPermissionError("action_forbidden", f"Action '{action_norm}' is strictly forbidden")

        if action_norm not in ALLOWED_ACTIONS:
            self._write_audit(
                session_id=session_id,
                profile_id=profile_id,
                project_id=project_id,
                actor_tier=actor_tier,
                actor_handle=actor_handle,
                state=state,
                event="action_denied",
                extra={"action": action_norm, "policy_decision": "deny", "reason": "unsupported_action"},
            )
            raise BrowserValidationError("unsupported_action", f"Unsupported browser action: '{action_norm}'")

        if action_norm == "navigate":
            _validate_navigation_url(str(params_dict.get("url", "")))

        approval_consumed = False
        decision: Any = None
        if hook is not None:
            decision = hook(session_snapshot, action_norm, params_dict)
        else:
            decision = policy_engine.evaluate_action(session_snapshot, action_norm, params_dict)

        # Consume a matching one-time human Tier-3 approval ONLY for pause_approval decisions.
        if (
            isinstance(decision, dict)
            and str(decision.get("decision") or "").lower() == "pause_approval"
            and isinstance(approved_once, dict)
            and approved_once.get("action") == action_norm
            and json.dumps(approved_once.get("params") or {}, sort_keys=True)
            == json.dumps(params_dict, sort_keys=True)
        ):
            with self._lock:
                sess = self._sessions.get(session_id)
                if sess is not None and sess.approved_action_once is not None:
                    sess.approved_action_once = None
                    approval_consumed = True
                    decision = {"decision": "allow", "tier": 3}

        if isinstance(decision, dict):
            kind = str(decision.get("decision") or "allow").lower()
            if kind == "takeover":
                self.request_takeover(
                    session_id,
                    reason=str(decision.get("reason") or "policy_takeover"),
                    actor_tier=actor_tier,
                    actor_handle=actor_handle,
                )
                raise BrowserConflictError(
                    "browser_human_control_active",
                    str(decision.get("message") or "Policy triggered human takeover"),
                    extra={"pending_reason": str(decision.get("reason") or "policy_takeover")},
                )
            if kind == "pause_approval":
                action_card = decision.get("action_card") if isinstance(decision.get("action_card"), dict) else None
                approval_id = str(decision.get("approval_id") or "")
                reason = str(decision.get("reason") or "tier3_approval")
                with self._lock:
                    sess = self._require_session_unlocked(session_id)
                    if sess.state == STATE_AGENT_CONTROL:
                        sess.state = STATE_PAUSED_APPROVAL
                        sess.pending_reason = reason
                        sess.pending_approval_id = approval_id
                        sess.pending_action_card = action_card
                        sess.pending_action = {
                            "action": action_norm,
                            "params": dict(params_dict),
                        }
                        sess.last_activity_at = _utc_now_iso()
                        self._broadcast_unlocked(
                            sess,
                            {
                                "type": "state_changed",
                                "session_id": session_id,
                                "state": sess.state,
                                "owner": sess.owner,
                                "pending_reason": sess.pending_reason,
                                "pending_approval_id": sess.pending_approval_id,
                                "pending_action_card": sess.pending_action_card,
                                "ts_utc": sess.last_activity_at,
                            },
                        )
                self._write_audit(
                    session_id=session_id,
                    profile_id=profile_id,
                    project_id=project_id,
                    actor_tier=actor_tier,
                    actor_handle=actor_handle,
                    state=STATE_PAUSED_APPROVAL,
                    event="approval_requested",
                    extra={
                        "action": action_norm,
                        "policy_decision": "pause_approval",
                        "tier": 3,
                        "reason": reason,
                        "approval_id": approval_id,
                    },
                )
                extra: dict[str, Any] = {
                    "approval_id": approval_id,
                    "tier": "tier3",
                    "reason": reason,
                }
                if action_card is not None:
                    extra["action_card"] = action_card
                raise BrowserConflictError(
                    "browser_approval_pending",
                    str(decision.get("message") or "Action requires Tier-3 human approval"),
                    extra=extra,
                )
            if kind == "deny":
                self._write_audit(
                    session_id=session_id,
                    profile_id=profile_id,
                    project_id=project_id,
                    actor_tier=actor_tier,
                    actor_handle=actor_handle,
                    state=state,
                    event="action_denied",
                    extra={
                        "action": action_norm,
                        "policy_decision": "deny",
                        "reason": str(decision.get("code") or "policy_denied"),
                    },
                )
                raise BrowserPermissionError(
                    str(decision.get("code") or "policy_denied"),
                    str(decision.get("message") or "Action denied by policy"),
                )

        result = driver.execute_action(action_norm, params_dict)
        if not isinstance(result, dict):
            result = {"ok": True, "action": action_norm}

        # Scrub agent-facing text/DOM/URL outputs before returning (T2 zero leakage).
        if action_norm == "extract_text":
            if isinstance(result.get("text"), str):
                result["text"] = browser_scrubber.scrub_text(result["text"])
            if isinstance(result.get("title"), str):
                result["title"] = browser_scrubber.scrub_text(result["title"])
            if isinstance(result.get("url"), str):
                result["url"] = browser_scrubber.scrub_url(result["url"])
        elif action_norm == "a11y_snapshot":
            result = browser_scrubber.scrub_dict(result)
            if isinstance(result.get("url"), str):
                result["url"] = browser_scrubber.scrub_url(result["url"])
        elif action_norm == "navigate" and isinstance(result.get("url"), str):
            result["url"] = browser_scrubber.scrub_url(result["url"])

        url, title = driver.get_url_and_title()
        now_iso = _utc_now_iso()

        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is not None and sess.state != STATE_STOPPED:
                sess.url = url
                sess.title = title
                sess.last_activity_at = now_iso
                current_state = sess.state
                self._broadcast_unlocked(
                    sess,
                    {
                        "type": "action_executed",
                        "session_id": session_id,
                        "action": action_norm,
                        "url": browser_scrubber.scrub_url(url),
                        "title": browser_scrubber.scrub_text(title),
                        "ts_utc": now_iso,
                    },
                )
            else:
                current_state = STATE_STOPPED

        self._write_audit(
            session_id=session_id,
            profile_id=profile_id,
            project_id=project_id,
            actor_tier=actor_tier,
            actor_handle=actor_handle,
            state=current_state,
            event="action_executed",
            extra={
                "action": action_norm,
                "target_summary": _sanitize_action_params_summary(action_norm, params_dict),
                "url_origin_path": _url_origin_path(url),
                "policy_decision": "allow",
                "tier": 3 if approval_consumed else 1,
                "approval_consumed": True if approval_consumed else False,
            },
        )

        # Post-action inspection: re-verify egress/allowlist after EVERY executed action
        # (catches SPA redirects triggered by type/select/scroll/wait/etc.) and auto-pause
        # into HUMAN_TAKEOVER if Login/MFA/CAPTCHA/Turnstile is detected.
        if current_state == STATE_AGENT_CONTROL:
            get_signals = getattr(driver, "get_page_signals", None)
            if callable(get_signals):
                signals = get_signals() or {}
            else:
                signals = {"url": url, "title": title, "text": "", "a11y": None}
            post_decision = policy_engine.evaluate_post_navigation(
                session_snapshot,
                str(signals.get("url") or url),
                title=str(signals.get("title") or title),
                text=str(signals.get("text") or ""),
                a11y=signals.get("a11y"),
            )
            post_kind = str(post_decision.get("decision") or "allow").lower()
            if post_kind == "deny":
                self._write_audit(
                    session_id=session_id,
                    profile_id=profile_id,
                    project_id=project_id,
                    actor_tier="system",
                    actor_handle="",
                    state=current_state,
                    event="redirect_denied",
                    extra={
                        "url_origin_path": browser_scrubber.scrub_url(str(signals.get("url") or url)),
                        "policy_decision": "deny",
                        "reason": str(post_decision.get("code") or "policy_denied"),
                    },
                )
                try:
                    driver.execute_action("navigate", {"url": "about:blank"})
                except Exception:
                    pass
                with self._lock:
                    sess = self._sessions.get(session_id)
                    if sess is not None and sess.state != STATE_STOPPED:
                        sess.url = "about:blank"
                        sess.title = ""
                raise BrowserPermissionError(
                    str(post_decision.get("code") or "policy_denied"),
                    str(post_decision.get("message") or "Redirect blocked by security policy"),
                )
            if post_kind == "takeover":
                reason = str(post_decision.get("reason") or "login")
                self._transition_to_takeover(
                    session_id,
                    reason=reason,
                    actor_tier="system",
                    event_name="auto_pause_takeover",
                )
                result = dict(result)
                result["auto_paused"] = True
                result["state"] = STATE_HUMAN_TAKEOVER
                result["pending_reason"] = reason

        return dict(result)

    def _transition_to_takeover(
        self,
        session_id: str,
        *,
        reason: str = "human_requested",
        actor_tier: str = "human",
        actor_handle: str = "",
        touch_activity: bool = True,
        event_name: str = "takeover_requested",
    ) -> dict[str, Any]:
        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            now_iso = _utc_now_iso()
            sess.state = STATE_HUMAN_TAKEOVER
            sess.owner = "human"
            sess.pending_reason = str(reason or "human_requested").strip()
            if touch_activity:
                sess.last_activity_at = now_iso
            snap = sess.to_public_dict()
            self._broadcast_unlocked(
                sess,
                {
                    "type": "state_changed",
                    "session_id": session_id,
                    "state": sess.state,
                    "owner": sess.owner,
                    "pending_reason": sess.pending_reason,
                    "url": browser_scrubber.scrub_url(sess.url),
                    "title": browser_scrubber.scrub_text(sess.title),
                    "ts_utc": now_iso,
                },
            )

        self._write_audit(
            session_id=session_id,
            profile_id=snap["profile_id"],
            project_id=snap["project_id"],
            actor_tier=actor_tier,
            actor_handle=actor_handle,
            state=snap["state"],
            event=event_name,
            extra={"reason": snap["pending_reason"]},
        )
        return snap

    def request_takeover(
        self,
        session_id: str,
        *,
        reason: str = "human_requested",
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        return self._transition_to_takeover(
            session_id,
            reason=reason,
            actor_tier=actor_tier,
            actor_handle=actor_handle,
            touch_activity=True,
            event_name="takeover_requested",
        )

    def resolve_pending_approval(
        self,
        session_id: str,
        approval_id: str,
        *,
        decision: str = "approve",
        actor_tier: str = "human",
        actor_handle: str = "",
        auto_pick: bool = False,
    ) -> dict[str, Any]:
        """Resolve a Tier-3 PAUSED_APPROVAL gate (strictly human-only, never auto-picked)."""
        tier_norm = str(actor_tier or "").strip().lower()
        dec_norm = str(decision or "").strip().lower()
        appr_norm = str(approval_id or "").strip()

        if auto_pick is True or tier_norm != "human":
            with self._lock:
                sess_opt = self._sessions.get(str(session_id or ""))
                prof_id = sess_opt.profile_id if sess_opt is not None else ""
                proj_id = sess_opt.project_id if sess_opt is not None else ""
                cur_state = sess_opt.state if sess_opt is not None else ""
            self._write_audit(
                session_id=session_id,
                profile_id=prof_id,
                project_id=proj_id,
                actor_tier=actor_tier,
                actor_handle=actor_handle,
                state=cur_state,
                event="approval_denied_autopick",
                extra={
                    "approval_id": appr_norm,
                    "policy_decision": "deny",
                    "reason": "tier3_autopick_forbidden",
                    "tier": 3,
                },
            )
            raise BrowserPermissionError(
                "tier3_autopick_forbidden",
                "Tier-3 browser approvals require explicit human sign-off",
            )

        if dec_norm not in ("approve", "takeover", "deny"):
            raise BrowserValidationError(
                "invalid_approval_decision",
                "decision must be 'approve', 'takeover', or 'deny'",
            )

        driver_to_close: BrowserDriver | None = None
        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            if sess.state != STATE_PAUSED_APPROVAL:
                raise BrowserConflictError(
                    "no_pending_approval",
                    f"Session is not awaiting approval (state={sess.state})",
                )
            if not appr_norm or appr_norm != sess.pending_approval_id:
                raise BrowserConflictError(
                    "approval_id_mismatch",
                    "Provided approval_id does not match the active pending approval",
                )

            now_iso = _utc_now_iso()
            if dec_norm == "approve":
                if sess.pending_action is not None:
                    sess.approved_action_once = {
                        "action": sess.pending_action["action"],
                        "params": dict(sess.pending_action.get("params") or {}),
                    }
                sess.state = STATE_AGENT_CONTROL
                sess.owner = "agent"
                sess.pending_reason = ""
                sess.pending_approval_id = ""
                sess.pending_action_card = None
                sess.pending_action = None
                sess.last_activity_at = now_iso
                event_name = "approval_granted"
                broadcast_evt = {
                    "type": "state_changed",
                    "session_id": session_id,
                    "state": sess.state,
                    "owner": sess.owner,
                    "pending_reason": "",
                    "pending_approval_id": "",
                    "pending_action_card": None,
                    "ts_utc": now_iso,
                }
            elif dec_norm == "takeover":
                sess.approved_action_once = None
                sess.state = STATE_HUMAN_TAKEOVER
                sess.owner = "human"
                sess.pending_reason = "human_takeover_from_approval"
                sess.pending_approval_id = ""
                sess.pending_action_card = None
                sess.pending_action = None
                sess.last_activity_at = now_iso
                event_name = "approval_takeover"
                broadcast_evt = {
                    "type": "state_changed",
                    "session_id": session_id,
                    "state": sess.state,
                    "owner": sess.owner,
                    "pending_reason": sess.pending_reason,
                    "pending_approval_id": "",
                    "pending_action_card": None,
                    "ts_utc": now_iso,
                }
            else:
                sess.approved_action_once = None
                sess.state = STATE_STOPPED
                sess.owner = "none"
                sess.pending_reason = "approval_denied"
                sess.pending_approval_id = ""
                sess.pending_action_card = None
                sess.pending_action = None
                sess.stopped_at = now_iso
                sess.last_activity_at = now_iso
                driver_to_close = sess.driver
                event_name = "approval_denied"
                broadcast_evt = {
                    "type": "session_stopped",
                    "session_id": session_id,
                    "state": STATE_STOPPED,
                    "reason": "approval_denied",
                    "ts_utc": now_iso,
                }

            snap = sess.to_public_dict()
            self._broadcast_unlocked(sess, broadcast_evt)
            if dec_norm == "deny":
                sess.subscribers.clear()
                sess.subscriber_tiers.clear()

        if driver_to_close is not None:
            try:
                driver_to_close.close(timeout_s=2.0)
            except Exception:
                pass

        self._write_audit(
            session_id=session_id,
            profile_id=snap["profile_id"],
            project_id=snap["project_id"],
            actor_tier="human",
            actor_handle=actor_handle,
            state=snap["state"],
            event=event_name,
            extra={
                "approval_id": appr_norm,
                "decision": dec_norm,
                "tier": 3,
            },
        )
        return snap

    def resume_agent(
        self,
        session_id: str,
        *,
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        if str(actor_tier or "").strip().lower() != "human":
            raise BrowserPermissionError("human_only", "Only a human may resume agent control")

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            driver = sess.driver
            profile_id = sess.profile_id
            project_id = sess.project_id
            current_state = sess.state

        if driver.is_sensitive_field_focused():
            self._write_audit(
                session_id=session_id,
                profile_id=profile_id,
                project_id=project_id,
                actor_tier=actor_tier,
                actor_handle=actor_handle,
                state=current_state,
                event="resume_blocked",
                extra={"reason": "browser_sensitive_field_focused"},
            )
            raise BrowserConflictError(
                "browser_sensitive_field_focused",
                "Cannot resume agent while a password, OTP, or payment field is focused",
            )

        url, title = driver.get_url_and_title()
        get_signals = getattr(driver, "get_page_signals", None)
        if callable(get_signals):
            try:
                signals = get_signals() or {}
            except Exception:
                signals = {}
            sig_url = str(signals.get("url") or url)
            sig_title = str(signals.get("title") or title)
            sig_text = str(signals.get("text") or "")
            sig_a11y = signals.get("a11y")
        else:
            sig_url = url
            sig_title = title
            sig_text = ""
            sig_a11y = None
            extract_fn = getattr(driver, "extract_text", None)
            if callable(extract_fn):
                try:
                    raw_txt = extract_fn()
                    sig_text = str(raw_txt.get("text") if isinstance(raw_txt, dict) else (raw_txt or ""))
                except Exception:
                    sig_text = ""
            a11y_fn = getattr(driver, "a11y_snapshot", None)
            if callable(a11y_fn):
                try:
                    raw_a11y = a11y_fn()
                    sig_a11y = raw_a11y.get("nodes") if isinstance(raw_a11y, dict) else raw_a11y
                except Exception:
                    sig_a11y = None

        auth_kind = browser_policy.detect_auth_or_captcha(
            sig_url,
            title=sig_title,
            text=sig_text,
            a11y=sig_a11y,
        )
        if auth_kind is not None:
            self._write_audit(
                session_id=session_id,
                profile_id=profile_id,
                project_id=project_id,
                actor_tier=actor_tier,
                actor_handle=actor_handle,
                state=current_state,
                event="resume_blocked",
                extra={
                    "reason": "browser_auth_page_active",
                    "auth_kind": auth_kind,
                },
            )
            raise BrowserConflictError(
                "browser_auth_page_active",
                "Cannot resume agent while a login, MFA, or CAPTCHA page is still active",
                extra={"auth_kind": auth_kind},
            )

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            if sig_url:
                sess.url = sig_url
                sess.title = sig_title
            sess.state = STATE_AGENT_CONTROL
            sess.owner = "agent"
            sess.pending_reason = ""
            sess.pending_approval_id = ""
            sess.pending_action_card = None
            sess.pending_action = None
            sess.last_activity_at = _utc_now_iso()
            snap = sess.to_public_dict()
            self._broadcast_unlocked(
                sess,
                {
                    "type": "state_changed",
                    "session_id": session_id,
                    "state": sess.state,
                    "owner": sess.owner,
                    "pending_reason": "",
                    "url": browser_scrubber.scrub_url(sess.url),
                    "title": browser_scrubber.scrub_text(sess.title),
                    "ts_utc": sess.last_activity_at,
                },
            )

        self._write_audit(
            session_id=session_id,
            profile_id=snap["profile_id"],
            project_id=snap["project_id"],
            actor_tier=actor_tier,
            actor_handle=actor_handle,
            state=snap["state"],
            event="agent_resumed",
        )
        return snap

    def forward_human_input(
        self,
        session_id: str,
        event: dict[str, Any],
        *,
        actor_tier: str = "human",
    ) -> dict[str, Any]:
        if str(actor_tier or "").strip().lower() != "human":
            raise BrowserPermissionError("human_only", "Only a human may send interactive browser input")
        if not isinstance(event, dict):
            raise BrowserValidationError("invalid_input_event", "event must be a JSON object")

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            if sess.state != STATE_HUMAN_TAKEOVER:
                raise BrowserConflictError(
                    "browser_not_in_human_takeover",
                    "Interactive input is only accepted during HUMAN_TAKEOVER",
                )
            driver = sess.driver
            profile_id = sess.profile_id
            project_id = sess.project_id

        driver.send_human_input(event)
        url, title = driver.get_url_and_title()
        now_iso = _utc_now_iso()
        ev_type = str(event.get("type") or "unknown").lower()

        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is not None and sess.state != STATE_STOPPED:
                sess.url = url
                sess.title = title
                sess.last_activity_at = now_iso

        # NEVER log keystroke text or typed values!
        self._write_audit(
            session_id=session_id,
            profile_id=profile_id,
            project_id=project_id,
            actor_tier="human",
            actor_handle="",
            state=STATE_HUMAN_TAKEOVER,
            event="human_input",
            extra={"event_type": ev_type, "input_redacted": True},
            redacted=True,
        )
        return {
            "ok": True,
            "session_id": session_id,
            "event_type": ev_type,
            "input_redacted": True,
        }

    def toggle_popout(
        self,
        session_id: str,
        *,
        visible: bool = True,
        actor_tier: str = "human",
    ) -> dict[str, Any]:
        if str(actor_tier or "").strip().lower() != "human":
            raise BrowserPermissionError("human_only", "Only a human may toggle native window pop-out")

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                raise BrowserConflictError("browser_session_stopped", "Browser session is stopped")
            driver = sess.driver
            profile_id = sess.profile_id
            project_id = sess.project_id

        res = driver.set_popout(bool(visible))
        now_iso = _utc_now_iso()

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            sess.popout_visible = bool(visible)
            sess.last_activity_at = now_iso
            if isinstance(res, dict) and res.get("url"):
                sess.url = str(res["url"])
            snap = sess.to_public_dict()
            self._broadcast_unlocked(
                sess,
                {
                    "type": "state_changed",
                    "session_id": session_id,
                    "state": sess.state,
                    "owner": sess.owner,
                    "popout_visible": sess.popout_visible,
                    "url": browser_scrubber.scrub_url(sess.url),
                    "title": browser_scrubber.scrub_text(sess.title),
                    "ts_utc": now_iso,
                },
            )

        self._write_audit(
            session_id=session_id,
            profile_id=profile_id,
            project_id=project_id,
            actor_tier="human",
            actor_handle="",
            state=snap["state"],
            event="popout_toggled",
            extra={"visible": bool(visible)},
        )
        return snap

    def cancel_session(
        self,
        session_id: str,
        *,
        reason: str = "cancelled",
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        driver_to_close: BrowserDriver | None = None
        clean_reason = str(reason or "cancelled").strip()

        with self._lock:
            sess = self._require_session_unlocked(session_id)
            if sess.state == STATE_STOPPED:
                return sess.to_public_dict()
            now_iso = _utc_now_iso()
            sess.state = STATE_STOPPED
            sess.owner = "none"
            sess.pending_reason = clean_reason
            sess.stopped_at = now_iso
            sess.last_activity_at = now_iso
            driver_to_close = sess.driver
            snap = sess.to_public_dict()
            self._broadcast_unlocked(
                sess,
                {
                    "type": "session_stopped",
                    "session_id": session_id,
                    "state": STATE_STOPPED,
                    "reason": clean_reason,
                    "ts_utc": now_iso,
                },
            )
            sess.subscribers.clear()
            sess.subscriber_tiers.clear()
            sess.pending_action_card = None
            sess.pending_action = None
            sess.approved_action_once = None

        if driver_to_close is not None:
            try:
                driver_to_close.close(timeout_s=2.0)
            except Exception:
                pass

        self._write_audit(
            session_id=session_id,
            profile_id=snap["profile_id"],
            project_id=snap["project_id"],
            actor_tier=actor_tier,
            actor_handle=actor_handle,
            state=STATE_STOPPED,
            event="session_cancelled",
            extra={"reason": clean_reason},
        )
        return snap

    def reap_idle_sessions(
        self,
        *,
        now: datetime | float | int | str | None = None,
        pause_after_sec: float = DEFAULT_PAUSE_AFTER_SEC,
        stop_after_sec: float = DEFAULT_STOP_AFTER_SEC,
    ) -> dict[str, Any]:
        now_dt = _parse_utc(now) if now is not None else _utc_now()
        to_pause: list[str] = []
        to_stop: list[str] = []
        checked = 0

        with self._lock:
            for sid, sess in list(self._sessions.items()):
                if sess.state not in ACTIVE_STATES:
                    continue
                checked += 1
                idle_sec = (now_dt - _parse_utc(sess.last_activity_at)).total_seconds()
                if idle_sec >= float(stop_after_sec):
                    to_stop.append(sid)
                elif idle_sec >= float(pause_after_sec) and sess.state == STATE_AGENT_CONTROL:
                    to_pause.append(sid)

        paused_ids: list[str] = []
        for sid in to_pause:
            try:
                self._transition_to_takeover(
                    sid,
                    reason="idle_timeout_pause",
                    actor_tier="system",
                    touch_activity=False,
                    event_name="idle_auto_paused",
                )
                paused_ids.append(sid)
            except BrowserError:
                pass

        stopped_ids: list[str] = []
        for sid in to_stop:
            try:
                self.cancel_session(sid, reason="idle_timeout", actor_tier="system")
                stopped_ids.append(sid)
            except BrowserError:
                pass

        return {"checked": checked, "paused": paused_ids, "stopped": stopped_ids}

    def shutdown_all_sessions(self, *, reason: str = "server_shutdown") -> int:
        with self._lock:
            active_ids = [sid for sid, s in self._sessions.items() if s.state in ACTIVE_STATES]
        count = 0
        for sid in active_ids:
            try:
                self.cancel_session(sid, reason=reason, actor_tier="system")
                count += 1
            except BrowserError:
                pass
        return count


# ---------------------------------------------------------------------------
# Module-level singleton & test reset
# ---------------------------------------------------------------------------

_DEFAULT_BROKER: BrowserBroker | None = None
_DEFAULT_BROKER_LOCK = threading.RLock()


def get_default_broker() -> BrowserBroker:
    global _DEFAULT_BROKER
    with _DEFAULT_BROKER_LOCK:
        if _DEFAULT_BROKER is None:
            _DEFAULT_BROKER = BrowserBroker()
        return _DEFAULT_BROKER


def _reset_browser_broker_state() -> None:
    global _DEFAULT_BROKER
    with _DEFAULT_BROKER_LOCK:
        broker = _DEFAULT_BROKER
        _DEFAULT_BROKER = None
    if broker is not None:
        broker.shutdown_all_sessions(reason="broker_reset")
