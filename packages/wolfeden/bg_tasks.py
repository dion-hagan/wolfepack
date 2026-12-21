#!/usr/bin/env python3
"""WolfeDen Background Command Manager (stdlib only).

Starts ``oneshot`` and ``daemon`` shell tasks as child processes, captures their
merged stdout/stderr into a bounded per-task ring buffer plus a best-effort
on-disk log, streams chunks to SSE subscribers, wakes the owning session when a
task finishes or its output matches a regex, and enforces the same project
fence / permission policy as interactive tool calls.

Everything on the server side is reached through the ``srv`` parameter (the
server module object), exactly like ``session_ops`` and ``pr_monitor``; this
module never imports server. Stdlib only. Never reads .env or credential files.
"""
from __future__ import annotations

import collections
import datetime
import os
import pathlib
import queue
import re
import shlex
import signal
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

# --- constants -----------------------------------------------------------------

DEFAULT_TASKS_LOG_DIR = pathlib.Path.home() / ".claude" / "wolfeden-tasks"
# Per-task in-memory capture bounds: at most this many bytes / lines are kept;
# older output is evicted and the task's ``truncated`` flag flips to True.
MAX_RING_BYTES = 256 * 1024
MAX_RING_LINES = 2000
# Hard cap on child output bytes written to a single task's on-disk log
# (overrideable via WOLFEPACK_BG_TASK_MAX_LOG_BYTES or manager max_log_bytes).
# Oneshot tasks exceeding the cap are marked failed/truncated and terminated;
# long-running daemons stop writing to the disk log and continue streaming via
# the bounded in-memory ring buffer so lifetime logs never kill healthy daemons.
MAX_LOG_BYTES = 5 * 1024 * 1024
MIN_LOG_BYTES = 256
# Terminal tasks beyond this count are pruned oldest-first from memory.
MAX_TASKS = 500
DEFAULT_ONESHOT_TIMEOUT_S = 3600
MAX_TIMEOUT_S = 86400
DEFAULT_MATCH_DEBOUNCE_S = 10.0
VALID_KINDS = ("oneshot", "daemon")
TERMINAL_STATUSES = frozenset(("done", "failed", "stopped", "timed_out"))
_TASK_ID_RE = re.compile(r"^bg_[0-9a-f]{8}$")
# Subscriber queues per task and per-queue depth; a slow consumer drops oldest.
MAX_SUBSCRIBERS_PER_TASK = 32
MAX_SUBSCRIBER_QUEUE = 256
MAX_LABEL_LEN = 160
_DONE_TAIL_CLIP = 1200
_DONE_TAIL_LINES = 40
_MATCH_SNIPPET_CLIP = 300

WakeFn = Callable[[str, str, dict[str, Any]], Any]
OnEventFn = Callable[[str, dict[str, Any]], None]


def default_tasks_log_dir() -> pathlib.Path:
    """Log directory: ``WOLFEPACK_TASKS_LOG_DIR`` override, else the default."""
    override = os.environ.get("WOLFEPACK_TASKS_LOG_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_TASKS_LOG_DIR


def default_max_log_bytes() -> int:
    """Max output bytes per task log: ``WOLFEPACK_BG_TASK_MAX_LOG_BYTES`` or ``MAX_LOG_BYTES``."""
    raw = os.environ.get("WOLFEPACK_BG_TASK_MAX_LOG_BYTES", "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            val = 0
        if val > 0:
            return max(MIN_LOG_BYTES, val)
    return MAX_LOG_BYTES


def _validate_max_log_bytes(raw: Any, *, manager_cap: int, is_human: bool) -> int:
    """Validate an optional per-task ``max_log_bytes`` override."""
    if raw is None:
        return manager_cap
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise TaskError(400, "bad_request", "max_log_bytes must be a positive integer")
    if raw <= 0:
        raise TaskError(400, "bad_request", "max_log_bytes must be > 0")
    val = max(MIN_LOG_BYTES, int(raw))
    if not is_human:
        return min(val, manager_cap)
    return val


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _clip(text: Any, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --- errors --------------------------------------------------------------------


class TaskError(Exception):
    """Error carrying an HTTP status and a stable machine code.

    Routes translate it directly into ``{"error": message, "code": code}`` with
    ``extra`` keys merged at the top level (see ``to_body``).
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message or code)
        self.status = int(status)
        self.code = str(code or "")
        self.message = str(message or "")
        self.extra: dict[str, Any] = dict(extra or {})

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.message or self.code, "code": self.code}
        body.update(self.extra)
        return body


class TaskBadRequest(TaskError):
    """400 with a caller-chosen code."""

    def __init__(self, code: str, message: str = "", *, extra: dict[str, Any] | None = None):
        super().__init__(400, code, message, extra=extra)


class TaskUnauthorized(TaskError):
    """401 with a caller-chosen code."""

    def __init__(self, code: str, message: str = "", *, extra: dict[str, Any] | None = None):
        super().__init__(401, code, message, extra=extra)


class TaskForbidden(TaskError):
    """403 with a caller-chosen code."""

    def __init__(self, code: str, message: str = "", *, extra: dict[str, Any] | None = None):
        super().__init__(403, code, message, extra=extra)


class TaskNotFound(TaskError):
    """404 with a caller-chosen code."""

    def __init__(self, code: str, message: str = "", *, extra: dict[str, Any] | None = None):
        super().__init__(404, code, message, extra=extra)


# --- bounded output ring --------------------------------------------------------


class _OutputRing:
    """Bounded ring of output lines with cumulative UTF-8 byte offsets.

    Keeps at most ``max_bytes`` bytes and ``max_lines`` lines of the most recent
    output. Once older entries are evicted, ``truncated`` flips to True and
    stays True. Internally locked: the reader thread appends while HTTP threads
    tail or resume from an offset.
    """

    def __init__(self, max_bytes: int = MAX_RING_BYTES, max_lines: int = MAX_RING_LINES):
        self._max_bytes = max(1024, int(max_bytes))
        self._max_lines = max(1, int(max_lines))
        self._lock = threading.Lock()
        # Entries are (start_offset, end_offset, text); offsets are cumulative
        # UTF-8 byte positions over the whole task output, not ring indices.
        self._lines: collections.deque = collections.deque()
        self._retained_bytes = 0
        self._total_bytes = 0
        self._total_lines = 0
        self._truncated = False

    # --- read-only stats (plain attribute reads; no lock needed) ---

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    @property
    def total_lines(self) -> int:
        return self._total_lines

    @property
    def truncated(self) -> bool:
        return self._truncated

    def append(self, text: str) -> tuple[int, int]:
        """Append one line of output; returns its ``(start_offset, end_offset)``."""
        text = "" if text is None else str(text)
        nbytes = len(text.encode("utf-8", errors="replace"))
        with self._lock:
            start = self._total_bytes
            end = start + nbytes
            self._total_bytes = end
            self._total_lines += 1
            self._lines.append((start, end, text))
            self._retained_bytes += nbytes
            while self._lines and (
                self._retained_bytes > self._max_bytes
                or len(self._lines) > self._max_lines
            ):
                _s, _e, evicted = self._lines.popleft()
                self._retained_bytes -= len(evicted.encode("utf-8", errors="replace"))
                self._truncated = True
            return start, end

    def tail_lines(self, limit: int = 200) -> tuple[str, int, bool]:
        """Last ``limit`` retained lines: ``(text, next_offset, truncated)``.

        ``truncated`` is True when the window omits anything: either the ring
        evicted older output, or more retained lines exist than ``limit``.
        """
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 200
        with self._lock:
            retained = list(self._lines)
            shown = retained[-limit:] if limit > 0 else []
            text = "".join(entry[2] for entry in shown)
            truncated = self._truncated or len(shown) < len(retained)
            return text, self._total_bytes, truncated

    def read_from_offset(self, offset: int) -> tuple[str, int, bool]:
        """Everything retained from byte ``offset`` on: ``(text, total_bytes, lost)``.

        ``lost`` is True when ``offset`` predates the oldest retained entry,
        i.e. earlier output has already been evicted from the ring.
        """
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        with self._lock:
            oldest = self._lines[0][0] if self._lines else 0
            parts = [entry[2] for entry in self._lines if entry[0] >= offset]
            return "".join(parts), self._total_bytes, offset < oldest


# --- small helpers --------------------------------------------------------------


def _safe_put(q: queue.Queue, item: Any) -> None:
    """Non-blocking put that drops the oldest item when the queue is full."""
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(item)
        except queue.Full:
            pass
    except Exception:
        pass


def _command_to_string(command: Any) -> str:
    """Render a str or list command as one string for the permission evaluator."""
    if isinstance(command, str):
        return command
    parts = [str(p) for p in (command or ())]
    if not parts:
        return ""
    if os.name == "nt":
        return subprocess.list2cmdline(parts)
    return shlex.join(parts)


def _ensure_dir(cwd: Any) -> str:
    """Validate ``cwd`` is an existing directory; raise TaskError(400) otherwise."""
    cwd = str(cwd or "").strip()
    if not cwd:
        raise TaskError(400, "bad_request", "cwd is required")
    try:
        exists = os.path.isdir(cwd)
    except (OSError, ValueError):
        exists = False
    if not exists:
        raise TaskError(400, "bad_request", "cwd is not an existing directory: %s" % _clip(cwd, 200))
    return cwd


def _default_cwd_str(srv: Any) -> str:
    """Server default cwd when available, else the process cwd."""
    if srv is not None:
        for name in ("_default_cwd", "_get_default_cwd"):
            fn = getattr(srv, name, None)
            if callable(fn):
                try:
                    val = fn()
                except Exception:
                    val = None
                if val:
                    return str(val)
    return os.getcwd()


def _match_project_by_cwd(cwd: str, srv: Any) -> dict[str, Any] | None:
    """Find the project whose root_cwd matches ``cwd`` (exact string, then resolved)."""
    cwd_clean = str(cwd or "").strip()
    if not cwd_clean:
        return None
    try:
        state = srv._projects.load_projects_state()
    except Exception:
        return None
    projects = state.get("projects") if isinstance(state, dict) else None
    if not isinstance(projects, list):
        return None

    def _norm(path: str) -> str:
        try:
            resolved = str(pathlib.Path(path).resolve())
        except OSError:
            resolved = path
        return resolved.lower() if os.name == "nt" else resolved

    cwd_norm = _norm(cwd_clean)
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        root = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
        if not root:
            continue
        if root == cwd_clean or _norm(root) == cwd_norm:
            return proj
    return None


def _is_descendant_of(child_tid: str, ancestor_tid: str, srv: Any) -> bool:
    """True when ``child_tid`` sits below ``ancestor_tid`` in the session tree.

    Walks ``parent_id`` upward through ``srv._list_sessions()`` with a cycle
    guard; False when the walk stalls, cycles or ``srv`` is unavailable.
    """
    child_tid = str(child_tid or "").strip()
    ancestor_tid = str(ancestor_tid or "").strip()
    if not child_tid or not ancestor_tid or child_tid == ancestor_tid:
        return False
    if srv is None:
        return False
    try:
        sessions = srv._list_sessions()
    except Exception:
        return False
    if not isinstance(sessions, list):
        return False
    by_id: dict[str, dict[str, Any]] = {}
    for sess in sessions:
        if isinstance(sess, dict):
            sid = str(sess.get("id") or "").strip()
            if sid:
                by_id[sid] = sess
    cur = by_id.get(child_tid)
    seen = {child_tid}
    hops = 0
    while isinstance(cur, dict) and hops < 64:
        pid = str(cur.get("parent_id") or "").strip()
        if not pid:
            return False
        if pid == ancestor_tid:
            return True
        if pid in seen:
            return False
        seen.add(pid)
        cur = by_id.get(pid)
        hops += 1
    return False


def _validate_command(raw: Any) -> tuple[Any, bool]:
    """Normalize the command field; returns ``(command, is_shell)``. Raises 400."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise TaskError(400, "bad_request", "command must not be empty")
        return text, True
    if isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                raise TaskError(400, "bad_request", "command list elements must all be strings")
            parts.append(item)
        if not parts:
            raise TaskError(400, "bad_request", "command must not be empty")
        if not parts[0].strip():
            raise TaskError(400, "bad_request", "command program must not be empty")
        return parts, False
    raise TaskError(400, "bad_request", "command must be a string or a list of strings")


def _validate_kind(raw: Any) -> str:
    if raw is None:
        return "oneshot"
    if not isinstance(raw, str) or raw.strip().lower() not in VALID_KINDS:
        raise TaskError(400, "bad_request", "kind must be one of: oneshot, daemon")
    return raw.strip().lower()


def _validate_timeout(raw: Any, *, kind: str) -> float | None:
    """Oneshot defaults to DEFAULT_ONESHOT_TIMEOUT_S; daemon 0/None means no timeout."""
    if raw is None:
        return float(DEFAULT_ONESHOT_TIMEOUT_S) if kind == "oneshot" else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise TaskError(400, "bad_request", "timeout_s must be a number")
    val = float(raw)
    if kind == "daemon" and val == 0:
        return None
    if val <= 0:
        raise TaskError(400, "bad_request", "timeout_s must be > 0")
    if val > MAX_TIMEOUT_S:
        raise TaskError(400, "bad_request", "timeout_s must be <= %s" % MAX_TIMEOUT_S)
    return val


def _validate_bool(raw: Any, field: str, *, default: bool) -> bool:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise TaskError(400, "bad_request", "%s must be a boolean" % field)
    return raw


def _validate_min_interval(raw: Any) -> float:
    if raw is None:
        return float(DEFAULT_MATCH_DEBOUNCE_S)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise TaskError(400, "bad_request", "min_interval_s must be a number")
    val = float(raw)
    if val < 0:
        raise TaskError(400, "bad_request", "min_interval_s must be >= 0")
    return val


def _validate_regex(raw: Any, field: str) -> tuple[str | None, re.Pattern | None]:
    """Optional regex field: None/empty disables it; invalid regex is a 400."""
    if raw is None:
        return None, None
    if not isinstance(raw, str):
        raise TaskError(400, "bad_request", "%s must be a string" % field)
    text = raw.strip()
    if not text:
        return None, None
    try:
        return text, re.compile(text)
    except re.error as exc:
        raise TaskError(400, "bad_request", "%s is not a valid regex: %s" % (field, exc)) from exc


def _validate_label(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise TaskError(400, "bad_request", "label must be a string")
    return raw.strip()[:MAX_LABEL_LEN]


def _validate_health_url(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TaskError(400, "bad_request", "health_url must be a string")
    return raw.strip() or None


def _coerce_offset(val: Any) -> int:
    if isinstance(val, bool):
        raise TaskError(400, "bad_request", "offset must be an integer")
    try:
        off = int(val)
    except (TypeError, ValueError):
        raise TaskError(400, "bad_request", "offset must be an integer") from None
    if off < 0:
        raise TaskError(400, "bad_request", "offset must be >= 0")
    return off


def _coerce_tail_limit(val: Any) -> int:
    if val is None:
        val = 200
    if isinstance(val, bool):
        raise TaskError(400, "bad_request", "tail must be an integer")
    try:
        limit = int(val)
    except (TypeError, ValueError):
        raise TaskError(400, "bad_request", "tail must be an integer") from None
    return max(0, min(limit, MAX_RING_LINES))


def _terminate_process_tree(proc: subprocess.Popen | None) -> None:
    """Terminate a spawned process tree including grandchildren (shell=True safe).

    On Windows, runs ``taskkill /T /F /PID`` before killing the root process so
    ``cmd.exe`` still owns its process tree when Windows walks descendants.
    On POSIX, signals the process group (SIGTERM -> short wait -> SIGKILL).
    Never raises.
    """
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt":
        if pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
            except Exception:
                pass
        try:
            proc.wait(timeout=1.0)
            return
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        return
    # POSIX: signal the entire process group (start_new_session=True).
    signaled_pg = False
    if pid is not None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            signaled_pg = True
        except Exception:
            signaled_pg = False
    if not signaled_pg:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=1.0)
        return
    except Exception:
        pass
    if pid is not None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _build_spawn_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess env for headless tasks without breaking caller overrides.

    Sets ``PYTHON_BASIC_REPL=1`` so Python 3.13+ never initializes
    ``_pyrepl/windows_console.py`` under ``CREATE_NO_WINDOW`` (which otherwise
    spins on ``OSError: [WinError 123]``), and defaults ``PYTHONUTF8=1``.
    """
    env = dict(os.environ if base_env is None else base_env)
    for key in [k for k in env if str(k).startswith("WOLFEDEN_PROXY_")]:
        env.pop(key, None)
    env.setdefault("PYTHON_BASIC_REPL", "1")
    env.setdefault("PYTHONUTF8", "1")
    return env


def _spawn_process(
    command: Any,
    is_shell: bool,
    cwd: str,
    keep_on_server_restart: bool,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.Popen:
    """Spawn the task process with merged stdout/stderr, DEVNULL stdin and group isolation."""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        # CREATE_NO_WINDOW keeps the task from flashing a console window. It
        # must never be combined with DETACHED_PROCESS (Windows rejects the
        # pair, and the detached flag is what makes console children flash).
        # CREATE_NEW_PROCESS_GROUP already shields the task from the server's
        # console Ctrl events, and a console-less child outlives a server
        # restart, so keep_on_server_restart needs no extra flag here.
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        command,
        cwd=cwd,
        shell=is_shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=_build_spawn_env(env),
        bufsize=1,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )


# --- message formatting ---------------------------------------------------------


def _format_match_message(rec: dict[str, Any], line: str) -> str:
    """One ``[Background Task Match]`` wake message for a matching output line."""
    task_id = str(rec.get("task_id") or "")
    label = str(rec.get("label") or "").strip()
    title = label or task_id
    lines = ["[Background Task Match] %s (%s)" % (title, task_id)]
    pattern = str(rec.get("notify_on_match_src") or "").strip()
    if pattern:
        lines.append("- Pattern: %s" % _clip(pattern, 120))
    lines.append("- Line: %s" % (_clip(str(line or "").strip(), _MATCH_SNIPPET_CLIP) or "(blank)"))
    cmd_display = _command_to_string(rec.get("command"))
    if cmd_display:
        lines.append("- Command: %s" % _clip(cmd_display, 200))
    return "\n".join(lines)


def _format_done_message(rec: dict[str, Any]) -> str:
    """One ``[Background Task Completed]`` wake message with a bounded tail."""
    task_id = str(rec.get("task_id") or "")
    label = str(rec.get("label") or "").strip()
    cmd_display = _command_to_string(rec.get("command"))
    title = label or cmd_display or task_id
    status = str(rec.get("status") or "") or "unknown"
    exit_code = rec.get("exit_code")
    lines = [
        "[Background Task Completed]",
        "- Task: %s (%s)" % (title, task_id),
        "- Status: %s | Exit code: %s" % (status, "null" if exit_code is None else str(exit_code)),
    ]
    duration = rec.get("duration_s")
    if duration is not None:
        lines.append("- Duration: %ss" % duration)
    error = str(rec.get("error") or "").strip()
    if error:
        lines.append("- Error: %s" % _clip(error, 200))
    ring = rec.get("ring")
    if ring is not None:
        try:
            text, _next_off, _trunc = ring.tail_lines(_DONE_TAIL_LINES)
        except Exception:
            text = ""
        text = str(text or "").strip()
        if text:
            lines.append("- Tail output:")
            if len(text) > _DONE_TAIL_CLIP:
                lines.append("…" + text[-(_DONE_TAIL_CLIP - 1) :])
            else:
                lines.append(text)
    return "\n".join(lines)


# --- manager --------------------------------------------------------------------


class BackgroundTaskManager:
    """Thread-safe registry of background tasks with capture, wake and fence logic.

    ``wake_fn(target_thread_id, message_text, meta)`` overrides the server wake
    path (used by tests); with no override and an ``srv`` supplied at start
    time, callbacks go through ``srv._enqueue_parent_callback``. ``on_event``
    overrides SSE publication; otherwise events go to ``srv._SIDEBAR_SSE_HUB``.
    """

    def __init__(
        self,
        *,
        log_dir: pathlib.Path | str | None = None,
        wake_fn: WakeFn | None = None,
        on_event: OnEventFn | None = None,
        max_log_bytes: int | None = None,
    ) -> None:
        self.log_dir = pathlib.Path(log_dir) if log_dir else default_tasks_log_dir()
        self._wake_fn = wake_fn
        self._on_event = on_event
        if max_log_bytes is not None:
            if isinstance(max_log_bytes, bool) or int(max_log_bytes) <= 0:
                raise ValueError("max_log_bytes must be a positive integer")
            self._max_log_bytes_override: int | None = max(MIN_LOG_BYTES, int(max_log_bytes))
        else:
            self._max_log_bytes_override = None
        self._lock = threading.RLock()
        # task_id -> internal record. Insertion order is creation order, which
        # the prune path relies on ("oldest terminal first").
        self._tasks: dict[str, dict[str, Any]] = {}
        # task_id -> subscriber queues, oldest first.
        self._subscribers: dict[str, list[queue.Queue]] = {}
        self._seq_counter = 0
        self._ensure_log_dir()

    @property
    def max_log_bytes(self) -> int:
        if self._max_log_bytes_override is not None:
            return self._max_log_bytes_override
        return default_max_log_bytes()

    # --- internals: infrastructure ------------------------------------------------

    def _ensure_log_dir(self) -> None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def _new_task_id(self) -> str:
        with self._lock:
            while True:
                tid = "bg_" + uuid.uuid4().hex[:8]
                if tid not in self._tasks:
                    return tid

    def _write_log(self, rec: dict[str, Any], text: str, *, count_bytes: bool = False) -> int:
        """Best-effort append to ``<log_dir>/<task_id>.log``; never fails a task."""
        nbytes = len(text.encode("utf-8", errors="replace")) if text else 0
        path = rec.get("log_path")
        if path:
            try:
                with open(path, "a", encoding="utf-8", newline="") as fh:
                    fh.write(text)
            except OSError:
                pass
        if count_bytes and nbytes:
            with self._lock:
                rec["log_bytes_written"] = int(rec.get("log_bytes_written") or 0) + nbytes
        return nbytes

    def _emit_event(self, event_name: str, payload: dict[str, Any], *, srv: Any = None) -> None:
        """Publish one SSE event via the on_event override or the server hub."""
        if self._on_event is not None:
            try:
                self._on_event(event_name, dict(payload))
            except Exception:
                pass
            return
        hub = getattr(srv, "_SIDEBAR_SSE_HUB", None) if srv is not None else None
        publish = getattr(hub, "publish", None)
        if callable(publish):
            try:
                publish(event_name, payload)
            except Exception:
                pass

    def _deliver_wake(
        self, rec: dict[str, Any], message_text: str, *, event: str, status: str
    ) -> None:
        """Send one callback to the owning session; human owners are never woken."""
        target = str(rec.get("owner_thread_id") or "").strip()
        if not target or target == "human":
            return
        task_id = rec.get("task_id")
        meta = {
            "event": event,
            "task_id": task_id,
            "kind": rec.get("kind"),
            "status": status,
            "exit_code": rec.get("exit_code"),
            "duration_s": rec.get("duration_s"),
            "label": rec.get("label") or "",
            "project_id": rec.get("project_id") or "",
            "owner_thread_id": target,
        }
        if self._wake_fn is not None:
            try:
                self._wake_fn(target, message_text, meta)
            except Exception:
                pass
            return
        srv = rec.get("_srv")
        if srv is None:
            return
        with self._lock:
            self._seq_counter += 1
            seq = self._seq_counter
        item = {
            "child_id": task_id,
            "parent_id": target,
            "turn_seq": seq,
            "finished_at": _utc_now_iso(),
            "message": message_text,
            "sender": "bg_task",
            "status": status,
        }
        try:
            srv._enqueue_parent_callback(target, item, attempt_drain=True)
        except Exception:
            pass

    def _snapshot(self, rec: dict[str, Any]) -> dict[str, Any]:
        """JSON-safe public view of one task record; never exposes lock/proc/ring."""
        ring = rec.get("ring")
        return {
            "id": rec.get("task_id"),
            "task_id": rec.get("task_id"),
            "pid": rec.get("pid"),
            "label": rec.get("label") or "",
            "command": rec.get("command"),
            "kind": rec.get("kind"),
            "status": rec.get("status"),
            "owner_thread_id": rec.get("owner_thread_id") or "",
            "project_id": rec.get("project_id") or "",
            "cwd": rec.get("cwd") or "",
            "created_at": rec.get("created_at"),
            "started_at": rec.get("started_at"),
            "finished_at": rec.get("finished_at"),
            "duration_s": rec.get("duration_s"),
            "exit_code": rec.get("exit_code"),
            "timeout_s": rec.get("timeout_s"),
            "notify_on_done": bool(rec.get("notify_on_done")),
            "notify_on_match": rec.get("notify_on_match_src") or None,
            "min_interval_s": rec.get("min_interval_s"),
            "show_in_terminal": bool(rec.get("show_in_terminal")),
            "keep_on_server_restart": bool(rec.get("keep_on_server_restart")),
            "health_url": rec.get("health_url"),
            "ready_regex": rec.get("ready_regex_src") or None,
            "ready": bool(rec.get("ready")),
            "match_notify_count": int(rec.get("match_notify_count") or 0),
            "total_bytes": ring.total_bytes if ring is not None else 0,
            "total_lines": ring.total_lines if ring is not None else 0,
            "truncated": bool((ring is not None and ring.truncated) or rec.get("log_truncated")),
            "log_truncated": bool(rec.get("log_truncated")),
            "log_bytes": int(rec.get("log_bytes_written") or 0),
            "max_log_bytes": int(rec.get("max_log_bytes") or self.max_log_bytes),
            "error": rec.get("error") or None,
            "log_path": rec.get("log_path") or None,
        }

    def _prune(self) -> None:
        """Drop the oldest terminal tasks beyond MAX_TASKS. Called under self._lock.

        Running tasks are never pruned; on-disk logs of pruned tasks stay.
        """
        terminal = [
            tid
            for tid, rec in self._tasks.items()
            if rec.get("status") in TERMINAL_STATUSES
        ]
        excess = len(terminal) - MAX_TASKS
        if excess <= 0:
            return
        for tid in terminal[:excess]:
            rec = self._tasks.pop(tid, None)
            if rec is None:
                continue
            timer = rec.pop("_timer", None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            self._subscribers.pop(tid, None)

    # --- authorization -----------------------------------------------------------

    def _authorize_start(
        self,
        payload: dict[str, Any],
        caller: dict[str, Any],
        srv: Any,
        *,
        command: Any = None,
    ) -> tuple[str, str, str, dict[str, Any] | None]:
        """Authorize a start and resolve ``(owner_thread_id, project_id, cwd, project)``.

        Humans may target any existing directory. Agents must be authenticated,
        stay inside their project fence, and pass the project command policy:
        Tier 3 (human-only) commands are blocked for everyone; non-den_lead
        agents additionally need a Tier 1 (auto-approve) classification.
        """
        caller_kind = str(caller.get("kind") or "").strip().lower()

        if caller_kind == "human":
            owner_thread_id = str(payload.get("owner_thread_id") or "").strip() or "human"
            project_id = str(payload.get("project_id") or "").strip()
            cwd = _ensure_dir(str(payload.get("cwd") or "").strip() or _default_cwd_str(srv))
            proj_obj: dict[str, Any] | None = None
            if project_id and srv is not None:
                try:
                    proj_obj = srv._projects.get_project(project_id)
                except Exception:
                    proj_obj = None
            return owner_thread_id, project_id, cwd, proj_obj

        if caller_kind != "agent":
            raise TaskError(403, "unauthorized", "unauthorized caller")

        if not caller.get("authenticated"):
            raise TaskError(
                401,
                "auth_token_required",
                "Starting background tasks requires an authenticated Bearer token "
                "(Authorization: Bearer $WOLFEDEN_THREAD_TOKEN)",
            )
        if srv is None:
            raise TaskError(500, "srv_unavailable", "server reference unavailable")

        tier = str(caller.get("tier") or "").strip().lower()
        owner_thread_id = str(caller.get("thread_id") or "").strip()
        caller_pid = str(caller.get("project_id") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        req_pid = str(payload.get("project_id") or "").strip()
        proj_obj = None

        if tier == "den_lead":
            # Den Lead may target any project: resolve it from the payload id or
            # from the cwd, then fall back to the project root / server cwd.
            if req_pid:
                try:
                    proj_obj = srv._projects.get_project(req_pid)
                except Exception:
                    proj_obj = None
            if proj_obj is None and cwd:
                proj_obj = _match_project_by_cwd(cwd, srv)
            if isinstance(proj_obj, dict):
                project_id = str(proj_obj.get("id") or req_pid or "").strip()
                delegation = proj_obj.get("permission_delegation")
                if (
                    isinstance(delegation, dict)
                    and str(delegation.get("mode") or "").strip().lower() == "human_only"
                ):
                    raise TaskError(
                        403,
                        "human_approval_required",
                        "Cannot start tasks in a human_only project without Human/CEO approval",
                    )
            else:
                project_id = req_pid
            if not cwd:
                if isinstance(proj_obj, dict):
                    cwd = str(proj_obj.get("root_cwd") or proj_obj.get("cwd") or "").strip()
                if not cwd:
                    cwd = _default_cwd_str(srv)
            cwd = _ensure_dir(cwd)
        else:
            # alpha / beta / pup: must belong to a real project and stay fenced.
            if not caller_pid:
                raise TaskError(
                    403,
                    "cross_project_denied",
                    "Agent must belong to a valid project to run background tasks",
                )
            try:
                proj_obj = srv._projects.get_project(caller_pid)
            except Exception:
                proj_obj = None
            if not isinstance(proj_obj, dict):
                raise TaskError(
                    403,
                    "cross_project_denied",
                    "Agent must belong to a valid project to run background tasks",
                )
            project_id = caller_pid
            if req_pid and req_pid != caller_pid:
                raise TaskError(403, "cross_project_denied", "Cannot start task in another project")
            if not cwd:
                cwd = str(proj_obj.get("root_cwd") or proj_obj.get("cwd") or "").strip()
            if not cwd:
                raise TaskError(400, "bad_request", "cwd is required (payload and project have none)")
            fence = srv._permissions.evaluate_project_path_fence(proj_obj, cwd, is_write=True, cwd=cwd)
            fence = fence if isinstance(fence, dict) else {}
            if not fence.get("allowed"):
                raise TaskError(
                    403,
                    "cross_project_denied",
                    "cwd outside project fence: " + str(fence.get("reason") or ""),
                )
            cwd = _ensure_dir(cwd)

        # Command permission policy — every agent caller.
        if command is None:
            command = payload.get("command")
        cmd_str = _command_to_string(command)
        eval_res = srv._permissions.evaluate_project_permission(
            proj_obj, "Bash", {"command": cmd_str}, cwd=cwd
        )
        eval_res = eval_res if isinstance(eval_res, dict) else {}
        eval_tier = eval_res.get("tier")
        if eval_tier == 3:
            raise TaskError(
                403,
                "command_blocked",
                "Command blocked by security policy: " + str(eval_res.get("reason") or ""),
                extra={"tier": 3, "reasons": eval_res.get("tier3_reasons") or []},
            )
        if tier != "den_lead" and eval_tier != 1:
            raise TaskError(
                403,
                "permission_denied",
                "Command requires permission approval: " + str(eval_res.get("reason") or ""),
                extra={"tier": eval_tier},
            )
        return owner_thread_id, project_id, cwd, proj_obj

    def _check_task_access(
        self,
        task_rec: dict[str, Any],
        caller: dict[str, Any],
        srv: Any,
        *,
        action: str = "read",
    ) -> None:
        """Raise TaskError(401/403) unless ``caller`` may ``action`` on ``task_rec``.

        Humans always pass. Agents need the task's project to match theirs, and
        must own the task or sit above its owner in the session tree (a den_lead
        passes unless the task's project is human_only).
        """
        caller = caller if isinstance(caller, dict) else {}
        caller_kind = str(caller.get("kind") or "").strip().lower()
        if caller_kind == "human":
            return
        if caller_kind != "agent":
            raise TaskError(403, "unauthorized", "unauthorized caller")
        if action == "mutate" and not caller.get("authenticated"):
            raise TaskError(
                401,
                "auth_token_required",
                "Mutating background tasks requires an authenticated Bearer token "
                "(Authorization: Bearer $WOLFEDEN_THREAD_TOKEN)",
            )
        tier = str(caller.get("tier") or "").strip().lower()
        caller_tid = str(caller.get("thread_id") or "").strip()
        caller_pid = str(caller.get("project_id") or "").strip()
        task_rec = task_rec if isinstance(task_rec, dict) else {}
        task_owner = str(task_rec.get("owner_thread_id") or "").strip()
        task_pid = str(task_rec.get("project_id") or "").strip()

        if tier == "den_lead":
            if task_pid and srv is not None:
                try:
                    proj = srv._projects.get_project(task_pid)
                except Exception:
                    proj = None
                if isinstance(proj, dict):
                    delegation = proj.get("permission_delegation")
                    if (
                        isinstance(delegation, dict)
                        and str(delegation.get("mode") or "").strip().lower() == "human_only"
                    ):
                        raise TaskError(
                            403,
                            "human_approval_required",
                            "Cannot access tasks in a human_only project without Human/CEO approval",
                        )
            return

        if not caller_pid or task_pid != caller_pid:
            raise TaskError(
                403,
                "cross_project_denied",
                "Cannot access background task in another project",
            )
        if task_owner and task_owner == caller_tid:
            return
        if task_owner and _is_descendant_of(task_owner, caller_tid, srv):
            return
        raise TaskError(
            403,
            "task_access_denied",
            "Agents may only inspect or stop tasks owned by themselves or their descendants",
        )

    def _require_task(
        self, task_id: Any, caller: dict[str, Any], srv: Any, *, action: str = "read"
    ) -> dict[str, Any]:
        """Validate the id format, look the task up (404) and check access."""
        if not isinstance(task_id, str):
            raise TaskError(400, "bad_request", "task_id is required")
        tid = task_id.strip()
        if not tid:
            raise TaskError(400, "bad_request", "task_id is required")
        if not _TASK_ID_RE.match(tid):
            raise TaskError(400, "bad_request", "task_id must match bg_[0-9a-f]{8}")
        with self._lock:
            rec = self._tasks.get(tid)
        if rec is None:
            raise TaskError(404, "task_not_found", "no background task %s" % tid)
        self._check_task_access(rec, caller, srv, action=action)
        return rec

    # --- lifecycle: start ---------------------------------------------------------

    def start_task(self, payload: dict[str, Any], *, caller: dict[str, Any], srv: Any = None) -> dict[str, Any]:
        """Validate, authorize, spawn and register one background task.

        Returns the public snapshot. Raises TaskError on bad input, fencing or
        spawn failure; the caller (server route) maps it to an HTTP response.
        """
        payload = payload if isinstance(payload, dict) else {}
        caller = caller if isinstance(caller, dict) else {}

        command, is_shell = _validate_command(payload.get("command"))
        owner_thread_id, project_id, cwd, _proj_obj = self._authorize_start(
            payload, caller, srv, command=command
        )
        kind = _validate_kind(payload.get("kind"))
        timeout_s = _validate_timeout(payload.get("timeout_s"), kind=kind)
        caller_kind = str(caller.get("kind") or "").strip().lower()
        notify_on_done = _validate_bool(
            payload.get("notify_on_done"),
            "notify_on_done",
            default=(kind == "oneshot" and caller_kind == "agent"),
        )
        notify_match_src, notify_match_re = _validate_regex(payload.get("notify_on_match"), "notify_on_match")
        min_interval_s = _validate_min_interval(payload.get("min_interval_s"))
        show_in_terminal = _validate_bool(payload.get("show_in_terminal"), "show_in_terminal", default=True)
        keep_on_server_restart = _validate_bool(
            payload.get("keep_on_server_restart"), "keep_on_server_restart", default=False
        )
        label = _validate_label(payload.get("label"))
        health_url = _validate_health_url(payload.get("health_url"))
        ready_regex_src, ready_regex = _validate_regex(payload.get("ready_regex"), "ready_regex")
        task_max_log_bytes = _validate_max_log_bytes(
            payload.get("max_log_bytes"),
            manager_cap=self.max_log_bytes,
            is_human=(caller_kind == "human"),
        )

        task_id = self._new_task_id()
        now_iso = _utc_now_iso()
        rec: dict[str, Any] = {
            "task_id": task_id,
            "pid": None,
            "owner_thread_id": owner_thread_id,
            "project_id": project_id,
            "cwd": cwd,
            "command": command,
            "kind": kind,
            "status": "running",
            "timeout_s": timeout_s,
            "notify_on_done": notify_on_done,
            "notify_on_match": notify_match_re,
            "notify_on_match_src": notify_match_src,
            "min_interval_s": min_interval_s,
            "show_in_terminal": show_in_terminal,
            "keep_on_server_restart": keep_on_server_restart,
            "label": label,
            "health_url": health_url,
            "ready_regex": ready_regex,
            "ready_regex_src": ready_regex_src,
            "ready": False,
            "created_at": now_iso,
            "started_at": None,
            "finished_at": None,
            "duration_s": None,
            "exit_code": None,
            "match_notify_count": 0,
            "last_match_notify_mono": None,
            "max_log_bytes": task_max_log_bytes,
            "log_bytes_written": 0,
            "log_truncated": False,
            "log_cap_terminated": False,
            "error": None,
            "ring": _OutputRing(),
            "proc": None,
            "_thread": None,
            "_timer": None,
            "_started_mono": time.monotonic(),
            "_srv": srv,
            "log_path": str(self.log_dir / ("%s.log" % task_id)),
        }

        try:
            proc = _spawn_process(command, is_shell, cwd, keep_on_server_restart)
        except FileNotFoundError as exc:
            raise TaskError(400, "command_not_found", str(exc)) from exc
        except OSError as exc:
            raise TaskError(500, "spawn_failed", str(exc)) from exc

        rec["proc"] = proc
        rec["pid"] = getattr(proc, "pid", None)
        rec["started_at"] = _utc_now_iso()
        self._ensure_log_dir()
        self._write_log(
            rec,
            "[bg_tasks] %s started cwd=%s command=%s\n" % (task_id, cwd, _command_to_string(command)),
            count_bytes=False,
        )

        timer: threading.Timer | None = None
        if timeout_s is not None:
            timer = threading.Timer(float(timeout_s), self._on_timeout, args=(task_id,))
            timer.daemon = True
        reader = threading.Thread(
            target=self._reader_loop, args=(task_id,), name="bg-task-%s" % task_id, daemon=True
        )
        with self._lock:
            rec["_timer"] = timer
            rec["_thread"] = reader
            self._tasks[task_id] = rec
        try:
            reader.start()
        except Exception:
            rec["_thread"] = None
            self._terminate_task(rec, "failed")
            raise TaskError(500, "spawn_failed", "could not start the output reader thread") from None
        if timer is not None:
            try:
                timer.start()
            except Exception:
                pass

        with self._lock:
            snapshot = self._snapshot(rec)
            self._prune()
        self._emit_event("tasks", {"reason": "started", "task": snapshot}, srv=srv)
        return snapshot

    # --- lifecycle: reader, finalize, terminate -----------------------------------

    def _reader_loop(self, task_id: str) -> None:
        """Daemon thread: pump the task's merged output into ring, log and subscribers."""
        with self._lock:
            rec = self._tasks.get(task_id)
        if rec is None:
            return
        stream = None
        cap = int(rec.get("max_log_bytes") or self.max_log_bytes)
        read_chunk_limit = max(MIN_LOG_BYTES, min(65536, cap))
        try:
            proc = rec.get("proc")
            stream = proc.stdout if proc is not None else None
            if stream is not None:
                while True:
                    line = stream.readline(read_chunk_limit)
                    if not line:
                        break
                    try:
                        exceeded = self._handle_line(rec, line)
                    except Exception:
                        exceeded = False
                    if exceeded:
                        break
        except Exception:
            pass
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            self._finalize(rec)
        except Exception:
            # Last-resort settle: a task must never stay "running" forever.
            try:
                with self._lock:
                    if rec.get("status") == "running":
                        rec["status"] = "failed"
                        rec["finished_at"] = _utc_now_iso()
            except Exception:
                pass

    def _handle_runaway_cap(self, rec: dict[str, Any], max_log_bytes: int) -> None:
        """Append a bounded truncation notice and terminate a runaway child tree."""
        task_id = rec.get("task_id")
        notice = (
            "[wolfeden] log output cap exceeded (%d bytes) "
            + chr(0x2014)
            + " terminating runaway task\n"
        ) % max_log_bytes
        with self._lock:
            ring = rec.get("ring")
            if ring is not None:
                start_off, end_off = ring.append(notice)
            else:
                start_off, end_off = 0, 0
            subs = list(self._subscribers.get(task_id) or ())
            chunk = {
                "type": "chunk",
                "task_id": task_id,
                "text": notice,
                "offset": start_off,
                "next_offset": end_off,
            }
            for q in subs:
                _safe_put(q, chunk)
        self._write_log(rec, notice, count_bytes=False)
        _terminate_process_tree(rec.get("proc"))

    def _handle_line(self, rec: dict[str, Any], line: str) -> bool:
        """Capture one output line; returns True if a runaway oneshot cap tripped."""
        task_id = rec.get("task_id")
        line_bytes = len(line.encode("utf-8", errors="replace"))
        max_log_bytes = int(rec.get("max_log_bytes") or self.max_log_bytes)
        is_daemon = rec.get("kind") == "daemon"
        write_to_disk = True
        daemon_cap_just_hit = False
        exceeded = False
        with self._lock:
            if not is_daemon and rec.get("log_cap_terminated"):
                return True
            cur_bytes = int(rec.get("log_bytes_written") or 0)
            if is_daemon:
                if rec.get("log_truncated"):
                    write_to_disk = False
                elif max_log_bytes > 0 and (cur_bytes + line_bytes) > max_log_bytes:
                    rec["log_truncated"] = True
                    write_to_disk = False
                    daemon_cap_just_hit = True
            elif max_log_bytes > 0 and (cur_bytes + line_bytes) > max_log_bytes:
                rec["log_truncated"] = True
                rec["log_cap_terminated"] = True
                rec["error"] = (
                    "log_output_cap_exceeded: output exceeded %d bytes" % max_log_bytes
                )
                timer = rec.pop("_timer", None)
                if timer is not None:
                    try:
                        timer.cancel()
                    except Exception:
                        pass
                exceeded = True
        if exceeded:
            self._handle_runaway_cap(rec, max_log_bytes)
            return True

        with self._lock:
            ring = rec.get("ring")
            if ring is not None:
                start_off, end_off = ring.append(line)
            else:
                start_off, end_off = 0, 0
            subs = list(self._subscribers.get(task_id) or ())
            chunk = {
                "type": "chunk",
                "task_id": task_id,
                "text": line,
                "offset": start_off,
                "next_offset": end_off,
            }
            for q in subs:
                _safe_put(q, chunk)
            rx = rec.get("ready_regex")
            if rx is not None and not rec.get("ready"):
                try:
                    if rx.search(line):
                        rec["ready"] = True
                except Exception:
                    pass
        if daemon_cap_just_hit:
            notice = (
                "[wolfeden] daemon log file cap reached (%d bytes) "
                + chr(0x2014)
                + " continuing in ring buffer only\n"
            ) % max_log_bytes
            self._write_log(rec, notice, count_bytes=False)
        elif write_to_disk:
            self._write_log(rec, line, count_bytes=True)
        self._maybe_notify_match(rec, line)
        return False

    def _maybe_notify_match(self, rec: dict[str, Any], line: str) -> None:
        """Debounced ``[Background Task Match]`` wake when the regex hits a line."""
        rx = rec.get("notify_on_match")
        if rx is None:
            return
        owner = str(rec.get("owner_thread_id") or "").strip()
        if not owner or owner == "human":
            return
        try:
            if not rx.search(line):
                return
        except Exception:
            return
        try:
            min_interval = float(rec.get("min_interval_s"))
        except (TypeError, ValueError):
            min_interval = float(DEFAULT_MATCH_DEBOUNCE_S)
        with self._lock:
            now_mono = time.monotonic()
            last = rec.get("last_match_notify_mono")
            if last is not None and (now_mono - float(last)) < min_interval:
                return
            rec["last_match_notify_mono"] = now_mono
            rec["match_notify_count"] = int(rec.get("match_notify_count") or 0) + 1
            status = str(rec.get("status") or "")
        message = _format_match_message(rec, line)
        self._deliver_wake(rec, message, event="match", status=status)

    def _finalize(self, rec: dict[str, Any]) -> None:
        """Settle a task once its reader hits EOF: status, timestamps, events, notify."""
        proc = rec.get("proc")
        exit_code: int | None = None
        try:
            if proc is not None:
                if rec.get("log_cap_terminated"):
                    try:
                        exit_code = proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        _terminate_process_tree(proc)
                        exit_code = proc.poll()
                else:
                    exit_code = proc.wait()
        except Exception:
            try:
                exit_code = proc.poll() if proc is not None else None
            except Exception:
                exit_code = None
        with self._lock:
            rec["exit_code"] = exit_code
            if rec.get("status") == "running":
                rec["status"] = "failed" if (rec.get("log_cap_terminated") or exit_code != 0) else "done"
            timer = rec.pop("_timer", None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            if rec.get("finished_at") is None:
                rec["finished_at"] = _utc_now_iso()
            if rec.get("duration_s") is None and rec.get("_started_mono") is not None:
                rec["duration_s"] = round(time.monotonic() - float(rec["_started_mono"]), 3)
            status = str(rec.get("status") or "")
            snapshot = self._snapshot(rec)
            subs = list(self._subscribers.get(rec.get("task_id")) or ())
        self._write_log(
            rec,
            "[bg_tasks] %s finished status=%s exit_code=%s duration_s=%s\n"
            % (rec.get("task_id"), status, exit_code, rec.get("duration_s")),
            count_bytes=False,
        )
        for q in subs:
            _safe_put(q, {"type": "done", "task": snapshot})
        reason = "finished" if status in ("done", "failed") else status
        self._emit_event(
            "tasks", {"reason": reason, "task": snapshot}, srv=rec.get("_srv")
        )
        if rec.get("notify_on_done"):
            owner = str(rec.get("owner_thread_id") or "").strip()
            if owner and owner != "human":
                self._deliver_wake(rec, _format_done_message(rec), event="done", status=status)

    def _terminate_task(
        self, rec: dict[str, Any], new_status: str, *, srv: Any = None
    ) -> bool:
        """Mark a running task terminal, kill its process tree and publish the event.

        Returns True when this call performed the termination. The status is
        marked before the kill so the reader thread cannot settle the task as
        done/failed in the race.
        """
        with self._lock:
            if rec.get("status") != "running":
                return False
            rec["status"] = new_status
            timer = rec.pop("_timer", None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
        _terminate_process_tree(rec.get("proc"))
        thread = rec.get("_thread")
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            try:
                thread.join(timeout=2.0)
            except Exception:
                pass
        with self._lock:
            if rec.get("finished_at") is None:
                rec["finished_at"] = _utc_now_iso()
            if rec.get("duration_s") is None and rec.get("_started_mono") is not None:
                rec["duration_s"] = round(time.monotonic() - float(rec["_started_mono"]), 3)
            snapshot = self._snapshot(rec)
        self._emit_event(
            "tasks", {"reason": new_status, "task": snapshot}, srv=srv or rec.get("_srv")
        )
        return True

    def _on_timeout(self, task_id: str) -> None:
        """Timer callback: settle a still-running task as timed_out."""
        with self._lock:
            rec = self._tasks.get(task_id)
        if rec is None:
            return
        self._terminate_task(rec, "timed_out", srv=rec.get("_srv"))

    # --- public API ----------------------------------------------------------------

    def stop_task(self, task_id: str, *, caller: dict[str, Any], srv: Any = None) -> dict[str, Any]:
        """Stop a task (mutate access): mark stopped, kill the tree, publish, snapshot."""
        rec = self._require_task(task_id, caller, srv, action="mutate")
        self._terminate_task(rec, "stopped", srv=srv)
        with self._lock:
            return self._snapshot(rec)

    def list_tasks(
        self,
        *,
        caller: dict[str, Any],
        srv: Any = None,
        owner_thread_id: str | None = None,
        project_id: str | None = None,
        status: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first list of task snapshots visible to ``caller``.

        Tasks the caller may not read are filtered out silently; an agent that
        explicitly filters by another project's id is refused with 403.
        """
        caller = caller if isinstance(caller, dict) else {}
        kind_f = str(kind or "").strip().lower() or None
        if kind_f is not None and kind_f not in VALID_KINDS:
            raise TaskError(400, "bad_request", "kind must be one of: oneshot, daemon")
        status_f = str(status or "").strip().lower() or None
        owner_f = str(owner_thread_id or "").strip() or None
        pid_f = str(project_id or "").strip() or None

        caller_kind = str(caller.get("kind") or "").strip().lower()
        if pid_f and caller_kind == "agent":
            tier = str(caller.get("tier") or "").strip().lower()
            if tier != "den_lead":
                caller_pid = str(caller.get("project_id") or "").strip()
                if not caller_pid or pid_f != caller_pid:
                    raise TaskError(
                        403,
                        "cross_project_denied",
                        "Cannot list background tasks of another project",
                    )

        with self._lock:
            candidates = list(self._tasks.values())
        visible: list[dict[str, Any]] = []
        for rec in candidates:
            if owner_f and str(rec.get("owner_thread_id") or "").strip() != owner_f:
                continue
            if pid_f and str(rec.get("project_id") or "").strip() != pid_f:
                continue
            if status_f and str(rec.get("status") or "").strip().lower() != status_f:
                continue
            if kind_f and str(rec.get("kind") or "").strip().lower() != kind_f:
                continue
            try:
                self._check_task_access(rec, caller, srv, action="read")
            except TaskError:
                continue
            visible.append(rec)
        visible.reverse()
        with self._lock:
            return [self._snapshot(rec) for rec in visible]

    def get_task(
        self,
        task_id: str,
        *,
        caller: dict[str, Any],
        srv: Any = None,
        tail: int = 200,
        offset: int | None = None,
    ) -> dict[str, Any]:
        """One task's snapshot plus output: tail window, or everything from ``offset``."""
        rec = self._require_task(task_id, caller, srv, action="read")
        ring = rec.get("ring")
        if offset is not None:
            off = _coerce_offset(offset)
        else:
            off = None
        limit = _coerce_tail_limit(tail)
        with self._lock:
            snapshot = self._snapshot(rec)
            if ring is not None:
                if off is not None:
                    text, next_off, truncated = ring.read_from_offset(off)
                else:
                    text, next_off, truncated = ring.tail_lines(limit)
            else:
                text, next_off, truncated = "", 0, False
            truncated = bool(truncated or rec.get("log_truncated"))
        return {
            "task": snapshot,
            "output": text,
            "next_offset": next_off,
            "truncated": truncated,
        }

    def subscribe(
        self, task_id: str, *, caller: dict[str, Any], srv: Any = None, offset: int | None = None
    ) -> tuple[dict[str, Any], str, int, bool, queue.Queue, Callable[[], None]]:
        """Register a live subscriber: ``(snapshot, initial_output, next_offset, truncated, q, unsub)``.

        Snapshot, initial output and queue registration happen in one lock
        section; ``q`` then receives ``{"type": "chunk"|"done", ...}`` items.
        """
        rec = self._require_task(task_id, caller, srv, action="read")
        off = _coerce_offset(offset) if offset is not None else None
        q: queue.Queue = queue.Queue(maxsize=MAX_SUBSCRIBER_QUEUE)
        with self._lock:
            tid = str(rec.get("task_id") or "").strip()
            live = self._tasks.get(tid)
            if live is None:
                raise TaskError(404, "task_not_found", "no background task %s" % tid)
            subs = self._subscribers.setdefault(tid, [])
            subs.append(q)
            while len(subs) > MAX_SUBSCRIBERS_PER_TASK:
                subs.pop(0)
            ring = live.get("ring")
            if ring is not None:
                if off is not None:
                    initial, next_off, truncated = ring.read_from_offset(off)
                else:
                    initial, next_off, truncated = ring.read_from_offset(0)
            else:
                initial, next_off, truncated = "", 0, False
            truncated = bool(truncated or live.get("log_truncated"))
            snapshot = self._snapshot(live)

        def _unsubscribe() -> None:
            with self._lock:
                lst = self._subscribers.get(tid)
                if lst is not None:
                    try:
                        lst.remove(q)
                    except ValueError:
                        pass
                    if not lst:
                        self._subscribers.pop(tid, None)

        return snapshot, initial, next_off, truncated, q, _unsubscribe

    def active_oneshot_ids(self) -> list[str]:
        """Ids of every oneshot task still running (creation order)."""
        with self._lock:
            return [
                tid
                for tid, rec in self._tasks.items()
                if rec.get("kind") == "oneshot" and rec.get("status") == "running"
            ]

    def shutdown_all(self, *, include_daemons: bool = False) -> int:
        """Stop running oneshots, plus daemons unless they survive a server restart.

        ``include_daemons=True`` stops every running daemon. Returns how many
        tasks this call stopped.
        """
        with self._lock:
            targets: list[dict[str, Any]] = []
            for rec in self._tasks.values():
                if rec.get("status") != "running":
                    continue
                if rec.get("kind") == "oneshot":
                    targets.append(rec)
                elif rec.get("kind") == "daemon":
                    if include_daemons or not rec.get("keep_on_server_restart"):
                        targets.append(rec)
        stopped = 0
        for rec in targets:
            try:
                if self._terminate_task(rec, "stopped", srv=rec.get("_srv")):
                    stopped += 1
            except Exception:
                pass
        return stopped


__all__ = [
    "DEFAULT_TASKS_LOG_DIR",
    "MAX_RING_BYTES",
    "MAX_RING_LINES",
    "MAX_LOG_BYTES",
    "MIN_LOG_BYTES",
    "MAX_TASKS",
    "DEFAULT_ONESHOT_TIMEOUT_S",
    "MAX_TIMEOUT_S",
    "DEFAULT_MATCH_DEBOUNCE_S",
    "VALID_KINDS",
    "TERMINAL_STATUSES",
    "TaskError",
    "TaskBadRequest",
    "TaskUnauthorized",
    "TaskForbidden",
    "TaskNotFound",
    "BackgroundTaskManager",
    "default_tasks_log_dir",
    "default_max_log_bytes",
]
