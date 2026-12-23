"""Process tracking, post-result termination, and dead-parent orphan reaping for ``agy`` CLI children.

Incident context (wp-4y0.17): native Antigravity ``agy -p --output-format stream-json``
processes can linger indefinitely after emitting their terminal ``result`` event, and
server restarts can orphan live ``agy`` children whose parent PID no longer exists.

This module provides:
1. A thread-safe registry of active WolfeDen-spawned ``agy`` child processes.
2. Graceful terminate -> wait -> force-kill (including Windows ``taskkill /T /F``
   with ``CREATE_NO_WINDOW``) helpers.
3. Shutdown/restart reaping of tracked WolfeDen-owned ``agy`` children.
4. Safe dead-parent orphan sweeping (for boot and Janitor) that ONLY reaps verified
   dead-parent ``agy.exe`` / ``agy`` processes older than ``min_age_sec`` and never
   touches live-parent, young, system/sentinel, server/ancestor, or tracked processes.
5. Process-tree-aware termination (wp-4y0.42 phase 1): descendants are snapshotted
   (with per-process identity tokens) BEFORE the root is signalled; root, process
   group and descendants get a graceful signal (POSIX ``SIGTERM``; Windows
   ``CTRL_BREAK_EVENT`` only when the child provably leads its own process group),
   then a bounded grace, then a force-reap of every surviving descendant even when
   the root exited cleanly. Identity tokens (Windows process creation time, Linux
   ``/proc`` start time) make the walk PID-reuse safe.
6. Windows Job Objects (``KILL_ON_JOB_CLOSE``) bound to every real spawned run at
   registration: if the server dies, the OS closes the job handles and reaps the
   whole tree; handles are closed at each lifecycle exit and at ``atexit``.

Host-process inspection/termination (tree walk, job binding) is disabled inside
hermetic tests via ``WOLFEDEN_DISABLE_AGY_HOST_SWEEP`` (set by ``tests._isolation``)
and job binding can be opted out separately with ``WOLFEDEN_DISABLE_AGY_JOB_BIND``.
"""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = 0x00000200
CTRL_BREAK_EVENT = 1
CTRL_C_EVENT = 0

DEFAULT_POST_RESULT_GRACE_SEC = 2.0
DEFAULT_TERMINATE_GRACE_SEC = 3.0
DEFAULT_SHUTDOWN_GRACE_SEC = 2.0
DEFAULT_ORPHAN_MIN_AGE_SEC = 600

_SENTINEL_PIDS = frozenset({0, 1, 4})
_AGY_PROCESS_NAMES = frozenset({"agy.exe", "agy"})
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})

# --- Windows API constants (process-tree termination & Job Objects) ------------
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOBOBJECT_BASIC_LIMIT_INFORMATION_CLASS = 2
_TREE_WALK_MAX_DEPTH = 64
_GRACE_POLL_SEC = 0.05

_REGISTRY_LOCK = threading.RLock()
_ACTIVE_AGY_PROCS: dict[int, dict[str, Any]] = {}

# Captured at import time: tests patch ``subprocess.Popen`` on the shared module
# object (``mock.patch.object(_server.subprocess, "Popen", ...)``), and
# ``isinstance`` needs the real class rather than whatever the mock replaced it
# with at call time.
_REAL_POPEN_TYPE = getattr(subprocess, "Popen", None)
if not isinstance(_REAL_POPEN_TYPE, type):
    _REAL_POPEN_TYPE = None

# Job-object lifecycle (Windows only in practice; the bookkeeping is platform-neutral).
_JOB_LOCK = threading.RLock()
_OPEN_JOB_HANDLES: set[int] = set()
_JOB_HANDLES_BY_PID: dict[int, int] = {}


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in _TRUTHY_ENV


def is_host_sweep_disabled_by_env() -> bool:
    """True when host process sweeping is disabled (e.g. inside hermetic tests)."""
    return _env_flag("WOLFEDEN_DISABLE_AGY_HOST_SWEEP")


def is_boot_sweep_disabled_by_env() -> bool:
    """True when the server boot orphan sweep is disabled by environment."""
    return _env_flag("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP") or is_host_sweep_disabled_by_env()


def is_job_bind_disabled_by_env() -> bool:
    """True when Windows Job Object binding is opted out via environment."""
    return _env_flag("WOLFEDEN_DISABLE_AGY_JOB_BIND")


def _coerce_pid(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _coerce_ppid(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    try:
        ppid = int(raw)
    except (TypeError, ValueError):
        return None
    return ppid if ppid >= 0 else None


def _proc_poll(proc: Any) -> int | None:
    poll_fn = getattr(proc, "poll", None)
    if callable(poll_fn):
        try:
            return poll_fn()
        except Exception:
            return None
    return None


def _proc_wait(proc: Any, timeout: float) -> tuple[bool, int | None]:
    """Wait up to ``timeout`` seconds for ``proc``; returns ``(exited, returncode)``.

    Compatible with minimal test fakes whose ``wait(self)`` takes no ``timeout`` arg.
    """
    wait_fn = getattr(proc, "wait", None)
    if not callable(wait_fn):
        rc = _proc_poll(proc)
        return (rc is not None, rc)
    try:
        rc = wait_fn(timeout=max(0.0, float(timeout)))
        return (True, rc)
    except subprocess.TimeoutExpired:
        return (False, None)
    except TypeError:
        if _is_real_popen(proc):
            # A real Popen.wait() only raises TypeError on a malformed timeout;
            # never fall back to an unbounded wait() on a real child — that
            # could block the caller forever (the whole point of _proc_wait is
            # a bounded wait). Report "not exited yet" from a poll instead.
            return (False, _proc_poll(proc))
        try:
            rc = wait_fn()
            return (True, rc)
        except Exception:
            return (False, None)
    except OSError:
        return (True, _proc_poll(proc))


def _can_os_kill_proc(proc: Any) -> bool:
    """True when ``proc`` is a real ``Popen`` or implements ``terminate``/``kill``."""
    return (
        isinstance(proc, subprocess.Popen)
        or callable(getattr(proc, "terminate", None))
        or callable(getattr(proc, "kill", None))
    )


def _is_real_popen(proc: Any) -> bool:
    """True for real ``subprocess.Popen`` children (never duck-typed test fakes).

    Uses the class captured at import time so a test's ``mock.patch`` of
    ``subprocess.Popen`` cannot make ``isinstance`` explode or lie.
    """
    if _REAL_POPEN_TYPE is None or proc is None:
        return False
    try:
        return isinstance(proc, _REAL_POPEN_TYPE)
    except TypeError:
        return False


# ---------------------------------------------------------------------------
# Windows API layer (process-tree termination & Job Objects)
#
# Every entry resolves lazily through :func:`_win_api` and degrades to ``None``
# when the platform or API is unavailable, so callers stay best-effort and a
# missing Job Object never fails a spawn.
# ---------------------------------------------------------------------------

class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_ulong),
        ("dwHighDateTime", ctypes.c_ulong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    # Mirrors the Windows ``JOBOBJECT_BASIC_LIMIT_INFORMATION`` layout
    # (winbase.h), verified field-by-field on 64-bit Windows:
    #   PerProcessUserTimeLimit / PerJobUserTimeLimit : LARGE_INTEGER -> c_longlong
    #   LimitFlags                                    : DWORD         -> c_ulong
    #   Minimum/MaximumWorkingSetSize                 : SIZE_T         -> c_size_t
    #   ActiveProcessLimit                            : DWORD         -> c_ulong
    #   Affinity                                      : ULONG_PTR     -> c_size_t
    #   PriorityClass / SchedulingClass               : DWORD         -> c_ulong
    # ``LimitFlags`` is a DWORD (32-bit) in the real header — c_ulong is the
    # correct ctypes mapping and must NOT be widened to c_ulonglong.
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_ulong),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


_WIN_API_SIGNATURES: dict[str, tuple[list[Any] | None, Any]] = {
    # Handle-returning calls MUST declare c_void_p restypes, or ctypes
    # truncates 64-bit handles to a C int on 64-bit Windows.
    "CreateJobObjectW": ([ctypes.c_void_p, ctypes.c_wchar_p], ctypes.c_void_p),
    "SetInformationJobObject": (
        [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong],
        ctypes.c_int,
    ),
    "AssignProcessToJobObject": ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
    "OpenProcess": ([ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong], ctypes.c_void_p),
    "CloseHandle": ([ctypes.c_void_p], ctypes.c_int),
    "TerminateProcess": ([ctypes.c_void_p, ctypes.c_ulong], ctypes.c_int),
    "GetProcessTimes": (
        [
            ctypes.c_void_p,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ],
        ctypes.c_int,
    ),
    "GetExitCodeProcess": ([ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_int),
    "GenerateConsoleCtrlEvent": ([ctypes.c_ulong, ctypes.c_ulong], ctypes.c_int),
    "GetLastError": ([], ctypes.c_ulong),
}

_WIN_API_CACHE: dict[str, Any] = {}


def _win_api(name: str) -> Any:
    """Resolve a kernel32 function with typed signatures; ``None`` if unavailable."""
    if os.name != "nt":
        return None
    if name in _WIN_API_CACHE:
        return _WIN_API_CACHE[name]
    fn: Any = None
    try:
        raw = getattr(ctypes.windll.kernel32, name, None)
        if callable(raw):
            argtypes, restype = _WIN_API_SIGNATURES.get(name, (None, None))
            if argtypes is not None:
                raw.argtypes = argtypes
            if restype is not None:
                raw.restype = restype
            fn = raw
    except Exception:
        fn = None
    _WIN_API_CACHE[name] = fn
    return fn


def _win_open_process(access: int, pid: int) -> int | None:
    """``OpenProcess`` returning a plain ``int`` handle, or ``None``."""
    openproc = _win_api("OpenProcess")
    if openproc is None or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        handle = openproc(access, 0, int(pid))
    except Exception:
        return None
    return int(handle) if handle else None


def _win_close_handle(handle: Any) -> bool:
    close_fn = _win_api("CloseHandle")
    if close_fn is None or not handle:
        return False
    try:
        return bool(close_fn(int(handle)))
    except Exception:
        return False


def _win_terminate_process(pid: int) -> bool:
    """Force-kill ONE PID via ``TerminateProcess``; identity-safe ``taskkill /F`` fallback.

    Never uses ``/T``: the tree sequencer signals each descendant individually
    after verifying its identity token, so no blind tree walk is needed here.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    handle = _win_open_process(_PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION, pid)
    if handle is not None:
        try:
            terminate = _win_api("TerminateProcess")
            if terminate is not None:
                try:
                    if bool(terminate(handle, 1)):
                        return True
                    # TerminateProcess returned 0 (access denied, protected
                    # process, ...): that is NOT a final verdict — fall through
                    # to the taskkill /F fallback below instead of reporting
                    # failure without ever trying the safe alternative.
                except Exception:
                    pass
        finally:
            _win_close_handle(handle)
    try:
        cp = subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        # 128 = process not found: already exited, nothing left to kill.
        return cp.returncode in (0, 128)
    except (OSError, subprocess.SubprocessError):
        return False


def _win_process_creation_token(pid: int) -> int | None:
    """Windows PID-reuse identity token: the process creation time (FILETIME).

    Two distinct processes never share a creation time, so a token captured
    while snapshotting proves the PID still refers to the same process later.
    """
    if not isinstance(pid, int) or pid <= 0:
        return None
    handle = _win_open_process(_PROCESS_QUERY_LIMITED_INFORMATION, pid)
    if handle is None:
        return None
    try:
        get_times = _win_api("GetProcessTimes")
        if get_times is None:
            return None
        creation = _FILETIME()
        exit_time = _FILETIME()
        kernel_time = _FILETIME()
        user_time = _FILETIME()
        if not get_times(handle, creation, exit_time, kernel_time, user_time):
            return None
        return int(creation.dwLowDateTime) | (int(creation.dwHighDateTime) << 32)
    except Exception:
        return None
    finally:
        _win_close_handle(handle)


def _win_ctrl_break_group(group_pid: int) -> bool:
    """Send ``CTRL_BREAK_EVENT`` to a process group the caller owns.

    Never called with group 0 (that would hit the caller's own console) and only
    when the child provably leads its own group (``CREATE_NEW_PROCESS_GROUP``).
    ``CREATE_NO_WINDOW`` children have no console, so delivery usually fails
    there and the sequencer degrades to its force phase.
    """
    if not isinstance(group_pid, int) or group_pid <= 0:
        return False
    send = _win_api("GenerateConsoleCtrlEvent")
    if send is None:
        return False
    try:
        return bool(send(CTRL_BREAK_EVENT, int(group_pid)))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Tracked WolfeDen-owned agy process registry
# ---------------------------------------------------------------------------

def register_agy_proc(run_id: str, proc: Any) -> int | None:
    """Register an active WolfeDen-spawned ``agy`` child process.

    On Windows the real child is also bound (best-effort, see
    :func:`_bind_job_object`) to a ``KILL_ON_JOB_CLOSE`` Job Object so an
    unexpected server death lets the OS reap the whole tree. Duck-typed test
    fakes are never bound.
    """
    if proc is None:
        return None
    pid = _coerce_pid(getattr(proc, "pid", None))
    job = _bind_job_object(proc, pid)
    with _REGISTRY_LOCK:
        _ACTIVE_AGY_PROCS[id(proc)] = {
            "run_id": str(run_id or ""),
            "proc": proc,
            "pid": pid,
            "job": job,
            "registered_at": time.time(),
        }
    if job is not None and pid is not None:
        _remember_job_handle(pid, job)
    return pid


def unregister_agy_proc(run_id: str, proc: Any) -> bool:
    """Remove a tracked ``agy`` child process from the active registry."""
    removed = False
    with _REGISTRY_LOCK:
        if proc is not None:
            if _ACTIVE_AGY_PROCS.pop(id(proc), None) is not None:
                removed = True
        else:
            target_run = str(run_id or "")
            for key in [k for k, v in _ACTIVE_AGY_PROCS.items() if v.get("run_id") == target_run]:
                _ACTIVE_AGY_PROCS.pop(key, None)
                removed = True
    return removed


def active_agy_pids() -> set[int]:
    """Return PIDs of currently tracked, still-running WolfeDen ``agy`` children."""
    pids: set[int] = set()
    with _REGISTRY_LOCK:
        for entry in _ACTIVE_AGY_PROCS.values():
            proc = entry.get("proc")
            if proc is not None and _proc_poll(proc) is not None:
                continue
            pid = entry.get("pid")
            if pid is None and proc is not None:
                pid = _coerce_pid(getattr(proc, "pid", None))
            if isinstance(pid, int) and pid > 0:
                pids.add(pid)
    return pids


def reset_tracked_agy_procs() -> None:
    """Clear the tracked process registry (for hermetic tests).

    Job Object handles are deliberately left open: they are closed at each
    lifecycle exit (finalize/terminate/reap) and at ``atexit`` — resetting the
    registry mid-run must never force-kill live children.
    """
    with _REGISTRY_LOCK:
        _ACTIVE_AGY_PROCS.clear()


# ---------------------------------------------------------------------------
# Windows Job Objects (KILL_ON_JOB_CLOSE)
#
# Every real spawned run gets its own job at registration. If the server dies
# unexpectedly, the OS closes the last handle and force-terminates every
# process still assigned — the whole tree, grandchildren included. Handles are
# closed at each lifecycle exit (finalize / terminate / shutdown reap) and at
# ``atexit``; ``unregister_agy_proc`` deliberately does NOT close them, because
# server.py unregisters runs it is about to terminate on purpose.
# ---------------------------------------------------------------------------

def create_kill_on_close_job() -> int | None:
    """Create a Windows Job Object with ``KILL_ON_JOB_CLOSE``; ``None`` when unsupported.

    Returns ``None`` (never raises) on POSIX, when the API is unavailable, or
    when binding is opted out via ``WOLFEDEN_DISABLE_AGY_JOB_BIND``. Any
    failure AFTER the handle exists (e.g. ``SetInformationJobObject`` raising)
    closes the handle first: a half-configured ``KILL_ON_JOB_CLOSE`` job left
    open would pin the job (and its future members) until ``atexit``.
    """
    if os.name != "nt" or is_job_bind_disabled_by_env():
        return None
    job: int | None = None
    try:
        create = _win_api("CreateJobObjectW")
        set_info = _win_api("SetInformationJobObject")
        if create is None or set_info is None:
            return None
        raw_job = create(None, None)
        if not raw_job:
            return None
        job = int(raw_job)
        limits = _JOBOBJECT_BASIC_LIMIT_INFORMATION()
        limits.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not set_info(job, _JOBOBJECT_BASIC_LIMIT_INFORMATION_CLASS,
                        ctypes.byref(limits), ctypes.sizeof(limits)):
            _win_close_handle(job)
            return None
        return job
    except Exception:
        if job:
            # The handle exists: never leak it on the exception path.
            try:
                _win_close_handle(job)
            except Exception:
                pass
        return None


def close_job_handle(job: Any) -> bool:
    """Close one Job Object handle (idempotent; never raises).

    Closing the last handle of a ``KILL_ON_JOB_CLOSE`` job terminates every
    process still assigned to it — the last-resort reap of the run's tree.
    """
    if not job:
        return False
    try:
        handle = int(job)
    except (TypeError, ValueError):
        return False
    with _JOB_LOCK:
        _OPEN_JOB_HANDLES.discard(handle)
    return _win_close_handle(handle) if os.name == "nt" else False


def open_job_handles() -> list[int]:
    """Diagnostic: currently-open Job Object handles (not the processes)."""
    with _JOB_LOCK:
        return sorted(_OPEN_JOB_HANDLES)


def _remember_job_handle(pid: int | None, job: int | None) -> None:
    """Track a bound job for ``pid`` so lifecycle exits can close it."""
    stale: int | None = None
    with _JOB_LOCK:
        if pid is None or job is None:
            return
        prev = _JOB_HANDLES_BY_PID.get(pid)
        if prev is not None and prev != job:
            # PID reuse: the previous run's job may still hold stragglers.
            _OPEN_JOB_HANDLES.discard(prev)
            stale = prev
        _JOB_HANDLES_BY_PID[pid] = job
        _OPEN_JOB_HANDLES.add(job)
    if stale is not None:
        _win_close_handle(stale)


def _close_job_for_pid(pid: int | None) -> bool:
    """Close the Job Object bound to ``pid`` (if any); never raises."""
    if pid is None:
        return False
    with _JOB_LOCK:
        job = _JOB_HANDLES_BY_PID.pop(pid, None)
    if job is None:
        return False
    return close_job_handle(job)


def _close_all_job_handles() -> int:
    """Close every still-open Job Object handle (atexit / test cleanup)."""
    with _JOB_LOCK:
        handles = list(_OPEN_JOB_HANDLES)
        _OPEN_JOB_HANDLES.clear()
        _JOB_HANDLES_BY_PID.clear()
    closed = 0
    for handle in handles:
        if os.name == "nt" and _win_close_handle(handle):
            closed += 1
    return closed


def _bind_job_object(proc: Any, pid: int | None) -> int | None:
    """Best-effort: bind a real spawned run to a ``KILL_ON_JOB_CLOSE`` Job Object.

    Only real ``subprocess.Popen`` children are bound (hermetic test fakes
    never are), only on Windows, and any failure (unsupported API, the Win7
    single-job assignment limit, access denied) degrades to ``None`` — the run
    still works and the tree sequencer remains the safety net.
    """
    if os.name != "nt" or pid is None:
        return None
    if not _is_real_popen(proc):
        return None
    if is_job_bind_disabled_by_env():
        return None
    job: int | None = None
    try:
        job = create_kill_on_close_job()
        if job is None:
            return None
        handle = getattr(proc, "_handle", None)
        opened = False
        if not handle:
            handle = _win_open_process(_PROCESS_SET_QUOTA, pid)
            opened = handle is not None
        if not handle:
            close_job_handle(job)
            return None
        assign = _win_api("AssignProcessToJobObject")
        try:
            ok = bool(assign is not None and assign(job, handle))
        except Exception:
            ok = False
        finally:
            if opened:
                # Only a handle WE opened is closed; ``proc._handle`` belongs
                # to the Popen object and must survive.
                _win_close_handle(handle)
        if not ok:
            # Unsupported (e.g. the child was already assigned to a job on
            # Windows 7): leave the run unbound rather than fail the spawn.
            close_job_handle(job)
            return None
        return job
    except Exception:
        if job is not None:
            try:
                close_job_handle(job)
            except Exception:
                pass
        return None


# Registered at module import. server.py registers its own ``reap_tracked_agy_procs``
# atexit hook AFTER importing this module, and atexit runs LIFO, so the graceful
# reap completes before KILL_ON_JOB_CLOSE force-reaps anything left over.
atexit.register(_close_all_job_handles)


# ---------------------------------------------------------------------------
# Process-tree termination & shutdown reaping
# ---------------------------------------------------------------------------

def _is_pid_alive(pid: int) -> bool:
    """Best-effort OS liveness check without spawning a subprocess.

    Windows goes through the typed ``_win_api`` plumbing: a raw untyped
    ``kernel32.OpenProcess`` call defaults to a 32-bit ``c_int`` restype, which
    truncates the 64-bit handle on x64 Windows (the same reason every other
    kernel32 call here declares ``c_void_p`` restypes).
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            openproc = _win_api("OpenProcess")
            if openproc is None:
                return False
            handle = openproc(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            if not handle:
                # ERROR_ACCESS_DENIED (5) means the PID exists but belongs to
                # another user/elevated token.
                get_last_error = _win_api("GetLastError")
                return bool(get_last_error is not None and int(get_last_error()) == 5)
            try:
                get_exit_code = _win_api("GetExitCodeProcess")
                if get_exit_code is None:
                    return True
                exit_code = ctypes.c_ulong(0)
                if get_exit_code(int(handle), ctypes.byref(exit_code)):
                    return exit_code.value == _STILL_ACTIVE
                return True
            finally:
                close_handle = _win_api("CloseHandle")
                if close_handle is not None:
                    close_handle(int(handle))
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def read_pipe_bounded(pipe: Any, timeout_sec: float = 1.0) -> str:
    """Read remaining text from ``pipe`` with a hard wall-clock timeout.

    Prevents a stray grandchild inheriting ``stderr`` from blocking the pump
    thread forever while still capturing diagnostics from normal/terminated runs.
    """
    if pipe is None or not callable(getattr(pipe, "read", None)):
        return ""
    result: list[str] = []

    def _reader() -> None:
        try:
            data = pipe.read()
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            if isinstance(data, str):
                result.append(data.strip())
        except (OSError, ValueError):
            pass

    t = threading.Thread(target=_reader, name="wolfeden-agy-pipe-drain", daemon=True)
    t.start()
    t.join(timeout=max(0.05, float(timeout_sec)))
    return result[0] if result else ""


def _kill_pid_tree_windows(pid: int) -> bool:
    if os.name != "nt":
        return False
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        cp = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        if cp.returncode == 0:
            return True
        if cp.returncode == 128:
            # 128 typically means "process not found" (already exited); confirm via OS probe.
            return not _is_pid_alive(pid)
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def _kill_pid_tree_posix(pid: int, sig: int | None = None) -> bool:
    if os.name == "nt":
        return False
    if not isinstance(pid, int) or pid <= 0:
        return False
    target_sig = sig if sig is not None else getattr(signal, "SIGKILL", 9)
    try:
        # server.py spawns agy with start_new_session=True so each child leads its own
        # process group; still guard against ever signalling the server's own group.
        if hasattr(os, "getpgid") and hasattr(os, "killpg"):
            try:
                pgid = os.getpgid(pid)
                self_pgid = os.getpgid(0)
                if pgid > 0 and pgid != self_pgid:
                    os.killpg(pgid, target_sig)
                    return True
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            except OSError:
                pass
        os.kill(pid, target_sig)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# PID-reuse identity tokens (wp-4y0.42 phase 1)
# ---------------------------------------------------------------------------

def _proc_stat_start_token(pid: int) -> int | None:
    """Linux identity token: ``/proc/<pid>/stat`` field 22 (starttime, clock ticks).

    Field 2 counts the command in parentheses and may itself contain spaces or
    ')', so the remainder is parsed after the LAST ')' (the standard /proc idiom).
    """
    try:
        with open("/proc/%d/stat" % int(pid), "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        text = raw.decode("utf-8", errors="replace")
        rest = text.rsplit(")", 1)[1].split()
        # rest[0] is field 3 (state); field 22 (starttime) is rest[19].
        return int(rest[19])
    except (IndexError, ValueError):
        return None


def _pid_identity_token(pid: int | None) -> int | None:
    """Identity token proving a PID still refers to the same process.

    Windows: process creation time. Linux: ``/proc`` starttime. Anywhere else
    (macOS): ``None`` — liveness-only best effort (documented limitation).
    """
    pid = _coerce_pid(pid)
    if pid is None:
        return None
    if os.name == "nt":
        return _win_process_creation_token(pid)
    if sys.platform.startswith("linux"):
        return _proc_stat_start_token(pid)
    return None


def _identity_matches(pid: int, token: int | None,
                      identity_fn: Callable[[int], int | None]) -> bool:
    """True when ``pid`` still refers to the process ``token`` was captured from.

    Policy: a ``None`` captured token means "unverifiable on this platform" and
    degrades to best-effort liveness-only signaling; a captured token that
    cannot be read now means conservative skip (never signal an unverified PID).
    """
    if token is None:
        return True
    try:
        current = identity_fn(pid)
    except Exception:
        current = None
    return current == token


# ---------------------------------------------------------------------------
# Descendant snapshot (taken BEFORE the root is signalled)
# ---------------------------------------------------------------------------

def _descendants_from_rows(
    root_pid: int,
    rows: Iterable[dict[str, Any]],
    max_depth: int = _TREE_WALK_MAX_DEPTH,
) -> list[dict[str, Any]]:
    """BFS the pid/ppid rows for every descendant of ``root_pid``.

    Cycle-safe (seen set), depth-capped, and never includes the root, sentinel
    PIDs (0/1/4), the current process, or any ancestor of the root.
    """
    children: dict[int, list[int]] = {}
    parent_by_pid: dict[int, int] = {}
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        pid = _coerce_pid(rec.get("pid"))
        if pid is None:
            continue
        ppid = _coerce_ppid(rec.get("ppid"))
        if ppid is not None and ppid > 0:
            children.setdefault(ppid, []).append(pid)
            parent_by_pid.setdefault(pid, ppid)

    protected: set[int] = set(_SENTINEL_PIDS)
    protected.add(os.getpid())
    protected.update(_ancestor_chain_pids(root_pid, parent_by_pid))

    out: list[dict[str, Any]] = []
    seen: set[int] = {root_pid} | protected
    queue: list[tuple[int, int]] = []
    for child in children.get(root_pid, []):
        if child not in seen:
            seen.add(child)
            queue.append((child, 1))
    while queue:
        pid, depth = queue.pop(0)
        out.append({"pid": pid, "ppid": parent_by_pid.get(pid), "depth": depth})
        if depth >= max_depth:
            continue
        for child in children.get(pid, []):
            if child not in seen:
                seen.add(child)
                queue.append((child, depth + 1))
    return out


def snapshot_descendants(
    root_pid: int,
    *,
    _snapshot_fn: Callable[[], list[dict[str, Any]]] | None = None,
    max_depth: int = _TREE_WALK_MAX_DEPTH,
) -> list[dict[str, Any]]:
    """Public wrapper: live descendant list ``[{pid, ppid, depth}]`` of ``root_pid``.

    Returns ``[]`` when the snapshot cannot be taken (host enumeration failure) —
    callers then fall back to root-only handling.
    """
    pid = _coerce_pid(root_pid)
    if pid is None:
        return []
    try:
        rows = (_snapshot_fn or _default_process_snapshot)()
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    return _descendants_from_rows(pid, rows, max_depth=max_depth)


def _default_descendants(root_pid: int) -> list[dict[str, Any]]:
    return snapshot_descendants(root_pid)


# ---------------------------------------------------------------------------
# Process-tree termination sequencer (wp-4y0.42 phase 1)
# ---------------------------------------------------------------------------

def _default_signal_pid(pid: int, sig: int) -> bool:
    """Per-PID graceful signal (POSIX only).

    Windows has no per-PID gentle signal without an attached console, so the
    nt default is a no-op ``False``; the nt graceful phase is the group-level
    CTRL_BREAK_EVENT in :func:`_default_group_signal`.
    """
    if os.name == "nt" or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _default_group_signal(pid: int, force: bool, proc: Any = None) -> bool:
    """Signal the run's own process group — POSIX killpg, Windows CTRL_BREAK_EVENT.

    Safety: POSIX only signals when the root provably leads its own group
    (spawned with ``start_new_session``) and that group is not the server's;
    Windows only when the child was spawned with ``CREATE_NEW_PROCESS_GROUP``.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        if force:
            # The nt force sweep is the caller's taskkill /T /F backstop.
            return False
        flags = int(getattr(proc, "creationflags", 0) or 0) if proc is not None else 0
        if not (flags & CREATE_NEW_PROCESS_GROUP):
            return False
        return _win_ctrl_break_group(pid)
    try:
        pgid = os.getpgid(pid)
        self_pgid = os.getpgid(0)
    except (OSError, AttributeError):
        return False
    if pgid <= 0 or pgid != pid or pgid == self_pgid:
        return False
    sig = getattr(signal, "SIGKILL", 9) if force else getattr(signal, "SIGTERM", 15)
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _default_force_pid(pid: int) -> bool:
    """Force-kill one PID (POSIX SIGKILL; Windows TerminateProcess/taskkill /F)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return _win_terminate_process(pid)
    try:
        os.kill(pid, getattr(signal, "SIGKILL", 9))
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _default_posix_group_probe(pid: int) -> bool:
    """Cheap liveness probe: does the run's own process group still have members?

    Only meaningful when the root led its own group (``pgid == pid``) and that
    group is not the server's; ``killpg(pgid, 0)`` signals nothing.
    """
    if os.name == "nt" or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        pgid = os.getpgid(pid)
        self_pgid = os.getpgid(0)
    except (OSError, AttributeError):
        return False
    if pgid <= 0 or pgid != pid or pgid == self_pgid:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def terminate_process_tree(
    root_pid: int,
    *,
    proc: Any = None,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
    _descendants_fn: Callable[[int], list[dict[str, Any]]] | None = None,
    _identity_fn: Callable[[int], int | None] | None = None,
    _alive_fn: Callable[[int], bool] | None = None,
    _signal_fn: Callable[[int, int], bool] | None = None,
    _force_fn: Callable[[int], bool] | None = None,
    _group_signal_fn: Callable[[int, bool, Any], bool] | None = None,
    _sleep_fn: Callable[[float], None] | None = None,
    _monotonic_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Terminate a spawned run's whole process tree, snapshot-first.

    Sequence (bounded; every OS-facing step is injectable for hermetic tests):

    1. Snapshot descendants BEFORE the root is signalled, and capture an
       identity token (Windows creation time / Linux ``/proc`` starttime) for
       the root and every descendant, so PID reuse can never land a signal on
       an unrelated process.
    2. Graceful phase: POSIX ``SIGTERM`` to the root, its own process group
       and each descendant; Windows ``CTRL_BREAK_EVENT`` to the root's group
       when it provably leads one (``CREATE_NEW_PROCESS_GROUP``) — never
       group 0, never a group the server itself belongs to.
    3. Bounded grace (``grace_sec``, polled) for root and descendants to exit.
    4. Force phase — runs even when the root exited cleanly: ``SIGKILL`` /
       ``TerminateProcess`` per identity-verified survivor, plus a POSIX group
       sweep. Descendants whose identity no longer matches (PID reuse) are
       skipped and counted in ``skipped_pid_reuse``.
    5. Settle, then report stragglers for the caller's legacy backstop.

    Never signals sentinel PIDs (0/1/4), the server itself, or (via the
    default walker) any ancestor of the root.
    """
    pid = _coerce_pid(root_pid)
    result: dict[str, Any] = {
        "ok": False,
        "root_pid": pid,
        "root_exited": False,
        "descendants_total": 0,
        "descendants_reaped": 0,
        "skipped_pid_reuse": 0,
        "skipped_protected": 0,
        "stragglers": [],
        "errors": [],
    }
    if pid is None:
        result["errors"].append("invalid_root_pid")
        return result

    descendants_fn = _descendants_fn or _default_descendants
    identity_fn = _identity_fn or _pid_identity_token
    alive_fn = _alive_fn or _is_pid_alive
    signal_fn = _signal_fn or _default_signal_pid
    force_fn = _force_fn or _default_force_pid
    group_fn = _group_signal_fn or _default_group_signal
    sleep_fn = _sleep_fn or time.sleep
    mono_fn = _monotonic_fn or time.monotonic
    grace = max(0.0, float(grace_sec))
    is_nt = os.name == "nt"
    sigterm = getattr(signal, "SIGTERM", 15)

    # --- 1. Snapshot descendants & identities BEFORE touching the root --------
    try:
        raw_descendants = descendants_fn(pid) or []
    except Exception as exc:
        result["errors"].append("descendants_failed: %s: %s" % (type(exc).__name__, exc))
        raw_descendants = []
    protected: set[int] = set(_SENTINEL_PIDS)
    protected.add(os.getpid())
    protected.add(pid)
    desc_rows: list[tuple[int, dict[str, Any]]] = []
    for rec in raw_descendants:
        if not isinstance(rec, dict):
            result["skipped_protected"] += 1
            continue
        dpid = _coerce_pid(rec.get("pid"))
        if dpid is None or dpid in protected:
            result["skipped_protected"] += 1
            continue
        desc_rows.append((dpid, rec))
    result["descendants_total"] = len(desc_rows)

    identities: dict[int, int | None] = {}
    try:
        identities[pid] = identity_fn(pid)
    except Exception:
        identities[pid] = None
    for dpid, _rec in desc_rows:
        try:
            identities[dpid] = identity_fn(dpid)
        except Exception:
            identities[dpid] = None

    def _matches(dpid: int) -> bool:
        try:
            return _identity_matches(dpid, identities.get(dpid), identity_fn)
        except Exception:
            return False

    def _root_alive() -> bool:
        if proc is not None:
            return _proc_poll(proc) is None
        try:
            return bool(alive_fn(pid))
        except Exception:
            return False

    def _desc_alive(dpid: int) -> bool:
        try:
            return bool(alive_fn(dpid))
        except Exception:
            return False

    # --- 2. Graceful phase ----------------------------------------------------
    # Group signalling is gated on the root's CAPTURED identity: if the root
    # PID was reused between the snapshot and now, its process group may
    # belong to an unrelated process — never killpg / CTRL_BREAK an
    # unverified group (an unknown captured token stays best-effort per
    # _identity_matches' documented platform policy).
    if _identity_matches(pid, identities.get(pid), identity_fn):
        try:
            group_fn(pid, False, proc)
        except Exception:
            pass
    if not is_nt and _root_alive():
        if proc is not None and callable(getattr(proc, "terminate", None)):
            # Popen.terminate() is poll-guarded and only ever signals our own child.
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            except OSError:
                pass
        else:
            try:
                if _identity_matches(pid, identities.get(pid), identity_fn):
                    signal_fn(pid, sigterm)
            except Exception:
                pass
    if not is_nt:
        for dpid, _rec in desc_rows:
            if not _matches(dpid) or not _desc_alive(dpid):
                continue
            try:
                signal_fn(dpid, sigterm)
            except Exception:
                pass

    # --- 3. Bounded grace ------------------------------------------------------
    deadline = mono_fn() + grace
    grace_ticks = max(2, int(grace / _GRACE_POLL_SEC) + 2)
    ticks = 0
    while ticks < grace_ticks:
        ticks += 1
        if not (_root_alive() or any(_desc_alive(d) for d, _r in desc_rows)):
            break
        if mono_fn() >= deadline:
            break
        sleep_fn(_GRACE_POLL_SEC)
    result["root_exited"] = not _root_alive()

    # --- 4. Force phase (runs even when the root exited cleanly) ---------------
    if not result["root_exited"]:
        if proc is not None and callable(getattr(proc, "kill", None)):
            # Popen.kill() is poll-guarded and only ever signals our own child.
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except OSError:
                pass
        elif _identity_matches(pid, identities.get(pid), identity_fn):
            try:
                force_fn(pid)
            except Exception as exc:
                result["errors"].append(
                    "root_force_failed: %s: %s" % (type(exc).__name__, exc))
        else:
            # The PID was reused between snapshot and force: never signal it.
            result["skipped_pid_reuse"] += 1
    reaped = 0
    for dpid, _rec in desc_rows:
        if not _desc_alive(dpid):
            reaped += 1  # exited on its own during the grace window
            continue
        if not _matches(dpid):
            result["skipped_pid_reuse"] += 1
            continue
        try:
            if force_fn(dpid):
                reaped += 1
            else:
                result["errors"].append("force_failed pid=%d" % dpid)
        except Exception as exc:
            result["errors"].append(
                "force pid=%d failed: %s: %s" % (dpid, type(exc).__name__, exc))
    # Same identity gate for the force-phase group sweep: by now the root may
    # have exited and its PID reused — an unverified group is never signalled.
    if not is_nt and _identity_matches(pid, identities.get(pid), identity_fn):
        try:
            group_fn(pid, True, proc)
        except Exception:
            pass
    result["descendants_reaped"] = reaped

    # --- 5. Settle & report ----------------------------------------------------
    settle_deadline = mono_fn() + min(2.0, max(0.2, grace))
    settle_ticks = max(2, int(2.0 / _GRACE_POLL_SEC) + 2)
    ticks = 0
    stragglers: list[int] = []
    while ticks < settle_ticks:
        ticks += 1
        stragglers = [d for d, _r in desc_rows if _desc_alive(d) and _matches(d)]
        root_alive = _root_alive()
        if not stragglers and not root_alive:
            break
        if mono_fn() >= settle_deadline:
            break
        sleep_fn(_GRACE_POLL_SEC)
    if _root_alive():
        stragglers.insert(0, pid)
    result["stragglers"] = stragglers
    result["root_exited"] = not _root_alive()
    result["ok"] = result["root_exited"] and not stragglers and not result["errors"]
    return result


def _tree_logic_enabled(proc: Any, pid: int | None) -> bool:
    """True when the process-tree sequencer should handle termination.

    Disabled inside hermetic tests (the host-sweep env guard set by
    ``tests._isolation``) and for anything that is not a real
    ``subprocess.Popen`` — duck-typed test fakes must never drive host-wide
    enumeration or signaling.
    """
    if is_host_sweep_disabled_by_env():
        return False
    if pid is None or pid <= 0:
        return False
    return _is_real_popen(proc)


def terminate_agy_proc(proc: Any, grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC) -> bool:
    """Gracefully terminate ``proc`` and escalate to force/tree kill if it lingers.

    Ignores already-exited processes cleanly. For real spawned runs (outside
    hermetic tests) the process-tree sequencer runs first: descendants are
    snapshotted and identity-checked, root/group/descendants get a graceful
    signal, a bounded grace, then survivors are force-reaped even when the
    root exited cleanly. On Windows, ``taskkill /T /F`` with ``CREATE_NO_WINDOW``
    remains the backstop when the tree could not be finished.
    """
    if proc is None:
        return True
    pid = _coerce_pid(getattr(proc, "pid", None))
    if _tree_logic_enabled(proc, pid):
        return _terminate_agy_proc_tree(proc, pid, grace_sec)

    if _proc_poll(proc) is not None:
        _close_job_for_pid(pid)
        return True

    grace = max(0.0, float(grace_sec))
    term_fn = getattr(proc, "terminate", None)
    if callable(term_fn):
        try:
            term_fn()
        except ProcessLookupError:
            _close_job_for_pid(pid)
            return True
        except OSError:
            if _proc_poll(proc) is not None:
                _close_job_for_pid(pid)
                return True

    exited, _ = _proc_wait(proc, grace)
    if exited or _proc_poll(proc) is not None:
        _close_job_for_pid(pid)
        return True

    tree_ok = False
    if pid is not None and _can_os_kill_proc(proc):
        if os.name == "nt":
            # Kill the Windows child tree before proc.kill() so taskkill can walk descendants.
            tree_ok = _kill_pid_tree_windows(pid)
        else:
            tree_ok = _kill_pid_tree_posix(pid, getattr(signal, "SIGKILL", 9))

    kill_fn = getattr(proc, "kill", None)
    if callable(kill_fn):
        try:
            kill_fn()
        except ProcessLookupError:
            _close_job_for_pid(pid)
            return True
        except OSError:
            pass

    exited2, _ = _proc_wait(proc, min(2.0, max(0.2, grace)))
    _close_job_for_pid(pid)
    return bool(exited2 or _proc_poll(proc) is not None or tree_ok)


def _log_warning(msg: str) -> None:
    """Best-effort stderr warning (a termination hook must never break its caller)."""
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _surface_tree_stragglers(pid: int | None, outcome: Any) -> list[int]:
    """Log descendants that survived tree termination; returns their PIDs.

    The tree wrappers used to drop the sequencer's outcome when the root had
    exited cleanly, so descendants that outlived the run (stragglers — e.g.
    tool children that ignored SIGTERM) were invisible to the operator. They
    are surfaced here even on a clean parent exit; the wrappers' return
    contract is unchanged.
    """
    if not isinstance(outcome, dict):
        return []
    stragglers = [p for p in (outcome.get("stragglers") or ())
                  if isinstance(p, int) and not isinstance(p, bool)]
    errors = [str(e) for e in (outcome.get("errors") or ())]
    if not stragglers and not errors:
        return []
    parts: list[str] = []
    if stragglers:
        parts.append("stragglers=%s" % stragglers)
    if errors:
        parts.append("errors=%s" % errors)
    _log_warning("[agy-reaper] run pid=%s: tree termination incomplete (%s)"
                 % (pid, "; ".join(parts)))
    return stragglers


def _terminate_agy_proc_tree(proc: Any, pid: int, grace_sec: float) -> bool:
    """Tree-aware termination: sequencer first, legacy tree-kill as backstop."""
    grace = max(0.0, float(grace_sec))
    try:
        outcome = terminate_process_tree(pid, proc=proc, grace_sec=grace)
    except Exception:
        outcome = {"ok": False, "root_exited": False, "stragglers": [], "errors": []}

    root_exited = _proc_poll(proc) is not None
    if not root_exited and _can_os_kill_proc(proc):
        # Legacy backstop keeps the old taskkill /T / killpg guarantees for
        # anything the sequencer could not finish.
        if os.name == "nt":
            _kill_pid_tree_windows(pid)
        else:
            _kill_pid_tree_posix(pid, getattr(signal, "SIGKILL", 9))
        kill_fn = getattr(proc, "kill", None)
        if callable(kill_fn):
            try:
                kill_fn()
            except ProcessLookupError:
                pass
            except OSError:
                pass
        _proc_wait(proc, min(2.0, max(0.2, grace)))
        root_exited = _proc_poll(proc) is not None

    _close_job_for_pid(pid)
    if root_exited:
        # Clean parent exit: the sequencer may still report descendants that
        # outlived the run — surface them instead of dropping the outcome.
        _surface_tree_stragglers(pid, outcome)
        return True
    return bool(outcome.get("ok"))


def _post_exit_tree_reap(
    proc: Any,
    pid: int | None,
    grace_sec: float,
    *,
    _probe_fn: Callable[[int], bool] | None = None,
    _reap_fn: Callable[[float], Any] | None = None,
) -> None:
    """After the root exited cleanly: reap descendants that outlived it.

    Windows: closing the run's ``KILL_ON_JOB_CLOSE`` job does it with no
    enumeration (the OS force-terminates everything still assigned). POSIX: a
    cheap ``killpg(pgid, 0)`` probe; only when the run's own process group
    still has members does the bounded sequencer run to finish them off.
    """
    if pid is not None:
        _close_job_for_pid(pid)
    if pid is None or not _tree_logic_enabled(proc, pid):
        return
    probe = _probe_fn or _default_posix_group_probe
    try:
        if not probe(pid):
            return
    except Exception:
        return
    reap = _reap_fn or (lambda g: terminate_process_tree(pid, proc=None, grace_sec=g))
    try:
        outcome = reap(max(0.0, float(grace_sec)))
        # The root exited cleanly, but descendants may have outlived it:
        # surface whatever the reap could not finish instead of dropping it.
        _surface_tree_stragglers(pid, outcome)
    except Exception:
        pass


def finalize_agy_proc(
    proc: Any,
    *,
    got_result: bool = False,
    post_result_grace_sec: float = DEFAULT_POST_RESULT_GRACE_SEC,
    terminate_grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
) -> int:
    """Wait briefly for ``proc`` to exit naturally; terminate it if it lingers.

    Called from ``_spawn_agy_run_thread``'s ``finally:`` block after a terminal
    ``result`` event, stdout EOF, or stream error. When the root exits cleanly
    the run's descendants are still reaped (Windows: job close; POSIX: group
    probe) before the return code is handed back.
    """
    if proc is None:
        return 0
    pid = _coerce_pid(getattr(proc, "pid", None))
    rc = _proc_poll(proc)
    if rc is not None:
        _post_exit_tree_reap(proc, pid, terminate_grace_sec)
        return int(rc)

    exited, waited_rc = _proc_wait(proc, max(0.0, float(post_result_grace_sec)))
    if exited:
        _post_exit_tree_reap(proc, pid, terminate_grace_sec)
        return 0 if waited_rc is None else int(waited_rc)

    terminate_agy_proc(proc, grace_sec=terminate_grace_sec)
    rc = _proc_poll(proc)
    if rc is not None:
        return int(rc)
    return 0 if got_result else 1


def reap_tracked_agy_procs(grace_sec: float = DEFAULT_SHUTDOWN_GRACE_SEC) -> dict[str, Any]:
    """Terminate and reap all currently tracked WolfeDen-owned ``agy`` children.

    Idempotent: atomically drains the registry so repeated shutdown hooks
    (restart handler, ``main()`` finally, ``atexit``) never double-kill.
    """
    with _REGISTRY_LOCK:
        entries = list(_ACTIVE_AGY_PROCS.values())
        _ACTIVE_AGY_PROCS.clear()

    reaped = 0
    already_exited = 0
    failed = 0
    reaped_pids: list[int] = []
    errors: list[str] = []

    for entry in entries:
        proc = entry.get("proc")
        pid = entry.get("pid") or _coerce_pid(getattr(proc, "pid", None))
        try:
            if proc is None or _proc_poll(proc) is not None:
                already_exited += 1
                # Closing the run's Job Object (Windows) force-reaps any
                # descendants that outlived the root. The POSIX group probe is
                # left to the boot/Janitor sweeps during shutdown so the
                # shutdown path stays bounded.
                if pid is not None:
                    _close_job_for_pid(pid)
                continue
            ok = terminate_agy_proc(proc, grace_sec=grace_sec)
            if ok:
                reaped += 1
                if pid is not None:
                    reaped_pids.append(pid)
            else:
                failed += 1
                errors.append("failed to terminate tracked agy pid=%s" % (pid,))
        except Exception as exc:
            failed += 1
            errors.append("pid=%s: %s: %s" % (pid, type(exc).__name__, exc))

    return {
        "ok": failed == 0,
        "total": len(entries),
        "reaped": reaped,
        "already_exited": already_exited,
        "failed": failed,
        "pids": reaped_pids,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Dead-parent orphan sweeper (boot + Janitor)
# ---------------------------------------------------------------------------

def _is_agy_process_name(raw_name: Any) -> bool:
    name = str(raw_name or "").strip()
    if not name:
        return False
    base = os.path.basename(name.replace("\\", "/")).lower()
    return base in _AGY_PROCESS_NAMES


def _ancestor_chain_pids(start_pid: int, parent_by_pid: dict[int, int], max_depth: int = 64) -> set[int]:
    chain: set[int] = set()
    cur = _coerce_pid(start_pid)
    steps = 0
    while cur is not None and cur not in chain and steps < max_depth:
        chain.add(cur)
        nxt = parent_by_pid.get(cur)
        if nxt is None or nxt <= 0 or nxt == cur:
            break
        cur = nxt
        steps += 1
    return chain


def _default_process_snapshot() -> list[dict[str, Any]]:
    """Return a full live host process snapshot: ``[{pid, ppid, name, age_sec, memory_mb}]``."""
    if os.name == "nt":
        ps_script = (
            "$now = Get-Date; "
            "@(Get-CimInstance Win32_Process | ForEach-Object { "
            "  $age = $null; "
            "  if ($_.CreationDate) { "
            "    try { $age = [math]::Round(($now - $_.CreationDate).TotalSeconds, 1) } catch {} "
            "  }; "
            "  [PSCustomObject]@{ "
            "    pid = [int]$_.ProcessId; "
            "    ppid = [int]$_.ParentProcessId; "
            "    name = [string]$_.Name; "
            "    age_sec = $age; "
            "    memory_mb = [math]::Round(([double]$_.WorkingSetSize) / 1048576.0, 2) "
            "  } "
            "}) | ConvertTo-Json -Compress"
        )
        cp = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        if cp.returncode != 0:
            raise RuntimeError(
                "Win32_Process snapshot failed (rc=%s): %s"
                % (cp.returncode, (cp.stderr or "").strip()[:200])
            )
        raw = (cp.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        raise RuntimeError("unexpected Win32_Process snapshot JSON type")
    else:
        cp = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,etimes=,rss=,comm="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if cp.returncode != 0:
            raise RuntimeError(
                "ps snapshot failed (rc=%s): %s"
                % (cp.returncode, (cp.stderr or "").strip()[:200])
            )
        rows: list[dict[str, Any]] = []
        for line in (cp.stdout or "").splitlines():
            parts = line.strip().split(None, 4)
            if len(parts) < 5:
                continue
            pid = _coerce_pid(parts[0])
            ppid = _coerce_ppid(parts[1])
            if pid is None or ppid is None:
                continue
            try:
                age_sec: float | None = float(parts[2])
            except ValueError:
                age_sec = None
            try:
                memory_mb = round(float(parts[3]) / 1024.0, 2)
            except ValueError:
                memory_mb = 0.0
            rows.append({
                "pid": pid,
                "ppid": ppid,
                "name": parts[4].strip(),
                "age_sec": age_sec,
                "memory_mb": memory_mb,
            })
        return rows


def _default_kill_pid(pid: int) -> bool:
    if os.name == "nt":
        return _kill_pid_tree_windows(pid)
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, getattr(signal, "SIGTERM", 15))
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            break
        except OSError:
            return True
        time.sleep(0.05)
    try:
        os.kill(pid, getattr(signal, "SIGKILL", 9))
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _extract_age_sec(rec: dict[str, Any], now_ts: float) -> float | None:
    raw_age = rec.get("age_sec")
    if raw_age is not None and not isinstance(raw_age, bool):
        try:
            val = float(raw_age)
            return val if val >= 0.0 else 0.0
        except (TypeError, ValueError):
            pass
    for key in ("created_at", "creation_ts"):
        raw_ts = rec.get(key)
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                return max(0.0, now_ts - float(raw_ts))
            except (TypeError, ValueError):
                pass
    return None


def _extract_memory_mb(rec: dict[str, Any]) -> float:
    raw_mb = rec.get("memory_mb")
    if raw_mb is not None and not isinstance(raw_mb, bool):
        try:
            return max(0.0, float(raw_mb))
        except (TypeError, ValueError):
            pass
    raw_bytes = rec.get("working_set_bytes")
    if raw_bytes is not None and not isinstance(raw_bytes, bool):
        try:
            return max(0.0, float(raw_bytes) / 1048576.0)
        except (TypeError, ValueError):
            pass
    raw_kb = rec.get("rss_kb")
    if raw_kb is not None and not isinstance(raw_kb, bool):
        try:
            return max(0.0, float(raw_kb) / 1024.0)
        except (TypeError, ValueError):
            pass
    return 0.0


def sweep_dead_parent_agy_orphans(
    *,
    min_age_sec: float = DEFAULT_ORPHAN_MIN_AGE_SEC,
    dry_run: bool = False,
    protected_pids: Iterable[int] | None = None,
    max_reaps: int | None = None,
    _snapshot_fn: Callable[[], list[dict[str, Any]]] | None = None,
    _kill_fn: Callable[[int], Any] | None = None,
) -> dict[str, Any]:
    """Safely reap verified dead-parent ``agy.exe`` / ``agy`` orphan processes.

    Safety invariants (all must hold before any PID is reaped):
    - Exact executable name match in ``{"agy.exe", "agy"}`` (never matches the
      ``Antigravity.exe`` desktop IDE or unrelated runtimes; live terminals and
      secondary WolfeDen servers have a live parent PID and are always skipped).
    - PID is not protected (not sentinel 0/1/4, not current server PID or any
      ancestor, not in ``active_agy_pids()``, not in ``protected_pids``).
    - Parent PID is valid, not a sentinel (0/1/4), not in ``protected_pids``,
      and genuinely ABSENT from the full live PID snapshot.
    - Process age is known and ``>= min_age_sec``.
    - ``dry_run=True`` NEVER terminates any process.
    - Optional ``max_reaps`` bounds the number of processes reaped in one sweep
      (used by Janitor to honor its per-tick action budget).
    """
    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "scanned": 0,
        "orphans_found": 0,
        "orphans_reaped": 0,
        "skipped_live_parent": 0,
        "skipped_too_young": 0,
        "skipped_protected": 0,
        "reclaimed_mb": 0.0,
        "reaped_pids": [],
        "errors": [],
    }

    if _snapshot_fn is None and is_host_sweep_disabled_by_env():
        return result

    try:
        snapshot = (_snapshot_fn or _default_process_snapshot)()
    except Exception as exc:
        result["ok"] = False
        result["errors"].append("snapshot_failed: %s: %s" % (type(exc).__name__, exc))
        return result

    if not isinstance(snapshot, list) or not snapshot:
        result["ok"] = False
        result["errors"].append("snapshot_empty_or_invalid")
        return result

    live_pids: set[int] = set()
    parent_by_pid: dict[int, int] = {}
    for rec in snapshot:
        if not isinstance(rec, dict):
            continue
        pid = _coerce_pid(rec.get("pid"))
        if pid is None:
            continue
        live_pids.add(pid)
        ppid = _coerce_ppid(rec.get("ppid"))
        if ppid is not None:
            parent_by_pid[pid] = ppid

    if not live_pids:
        result["ok"] = False
        result["errors"].append("snapshot_has_no_valid_pids")
        return result

    self_pid = os.getpid()
    if _snapshot_fn is None and self_pid not in live_pids:
        # Incomplete real-host snapshot: fail safe and kill nothing.
        result["ok"] = False
        result["errors"].append("snapshot_missing_current_pid")
        return result

    protected: set[int] = set(_SENTINEL_PIDS)
    protected.update(_ancestor_chain_pids(self_pid, parent_by_pid))
    protected.update(active_agy_pids())
    if protected_pids is not None:
        for raw_p in protected_pids:
            coerced = _coerce_pid(raw_p)
            if coerced is not None:
                protected.add(coerced)

    threshold = max(0.0, float(min_age_sec))
    reap_limit = None if max_reaps is None else max(0, int(max_reaps))
    now_ts = time.time()
    kill_fn = _kill_fn or _default_kill_pid
    reclaimed_mb = 0.0

    for rec in snapshot:
        if not isinstance(rec, dict):
            continue
        if not _is_agy_process_name(rec.get("name")):
            continue
        result["scanned"] += 1

        pid = _coerce_pid(rec.get("pid"))
        ppid = _coerce_ppid(rec.get("ppid"))

        if pid is None or pid in protected:
            result["skipped_protected"] += 1
            continue
        if ppid is None or ppid <= 0 or ppid in _SENTINEL_PIDS:
            result["skipped_protected"] += 1
            continue
        if ppid in live_pids:
            result["skipped_live_parent"] += 1
            continue
        if ppid in protected:
            result["skipped_protected"] += 1
            continue

        age_sec = _extract_age_sec(rec, now_ts)
        if age_sec is None or age_sec < threshold:
            result["skipped_too_young"] += 1
            continue

        result["orphans_found"] += 1
        if dry_run:
            continue
        if reap_limit is not None and result["orphans_reaped"] >= reap_limit:
            continue

        try:
            killed = kill_fn(pid)
        except Exception as exc:
            result["errors"].append("kill pid=%d failed: %s: %s" % (pid, type(exc).__name__, exc))
            continue

        if killed is False:
            result["errors"].append("kill pid=%d returned False" % (pid,))
            continue

        result["orphans_reaped"] += 1
        result["reaped_pids"].append(pid)
        reclaimed_mb += _extract_memory_mb(rec)

    result["reclaimed_mb"] = round(reclaimed_mb, 2)
    result["ok"] = len(result["errors"]) == 0
    return result


# ---------------------------------------------------------------------------
# Phase-2 lifecycle accessors (wp-4y0.42 — additive only; phase-1 code is
# untouched because its review is in flight).
#
# Thin public wrappers that ``agy_lifecycle`` (stale-tree retirement +
# hung-child recovery) and its hermetic tests compose on top of the phase-1
# primitives without reaching into private names.
# ---------------------------------------------------------------------------

def tracked_agy_entries(run_id: str | None = None) -> list[dict[str, Any]]:
    """Copies of the tracked-registry entries, optionally filtered by ``run_id``.

    Each copy is ``{run_id, proc, pid, job, registered_at}``; the live ``proc``
    reference is passed through so callers can unregister by identity.
    """
    with _REGISTRY_LOCK:
        return [
            {
                "run_id": entry.get("run_id"),
                "proc": entry.get("proc"),
                "pid": entry.get("pid"),
                "job": entry.get("job"),
                "registered_at": entry.get("registered_at"),
            }
            for entry in _ACTIVE_AGY_PROCS.values()
            if run_id is None or str(entry.get("run_id") or "") == str(run_id)
        ]


def pid_identity_token(pid: int | None) -> int | None:
    """Public wrapper for :func:`_pid_identity_token` (see its docstring)."""
    return _pid_identity_token(pid)


def process_alive(pid: int | None) -> bool:
    """Public wrapper for :func:`_is_pid_alive` (best-effort, no subprocess)."""
    return _is_pid_alive(pid)


def close_job_for_pid(pid: int | None) -> bool:
    """Public wrapper for :func:`_close_job_for_pid` (idempotent, never raises)."""
    return _close_job_for_pid(pid)


def process_snapshot() -> list[dict[str, Any]]:
    """Public wrapper for :func:`_default_process_snapshot`.

    Returns ``[{pid, ppid, name, age_sec, memory_mb}]`` rows; may raise when
    host enumeration fails (callers treat that as "no proof available").
    """
    return _default_process_snapshot()


def pid_cpu_ms(pid: int | None) -> float | None:
    """Cumulative CPU time of ``pid`` (kernel+user, in milliseconds), else ``None``.

    ``None`` means "no CPU evidence available" (dead/unreadable PID, or a
    platform without a CPU-time source — macOS); callers must never read it as
    zero. Windows reads ``GetProcessTimes`` through the existing phase-1 WinAPI
    plumbing; Linux sums ``utime``+``stime`` from ``/proc/<pid>/stat``
    (fields 14+15) scaled by ``SC_CLK_TCK``. Used by the phase-2 hung-child
    watchdog to tell a wedged child from a healthy one.
    """
    pid = _coerce_pid(pid)
    if pid is None:
        return None
    if os.name == "nt":
        handle = _win_open_process(_PROCESS_QUERY_LIMITED_INFORMATION, pid)
        if handle is None:
            return None
        try:
            get_times = _win_api("GetProcessTimes")
            if get_times is None:
                return None
            creation = _FILETIME()
            exit_time = _FILETIME()
            kernel_time = _FILETIME()
            user_time = _FILETIME()
            if not get_times(handle, creation, exit_time, kernel_time, user_time):
                return None
            kernel_ms = (int(kernel_time.dwLowDateTime) | (int(kernel_time.dwHighDateTime) << 32)) / 10000.0
            user_ms = (int(user_time.dwLowDateTime) | (int(user_time.dwHighDateTime) << 32)) / 10000.0
            return kernel_ms + user_ms
        except Exception:
            return None
        finally:
            _win_close_handle(handle)
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/%d/stat" % pid, "rb") as fh:
                raw = fh.read()
            text = raw.decode("utf-8", errors="replace")
            rest = text.rsplit(")", 1)[1].split()
            # rest[0] is field 3 (state): utime=field 14 -> rest[11], stime=field 15 -> rest[12].
            utime = int(rest[11])
            stime = int(rest[12])
            ticks_per_sec = float(os.sysconf("SC_CLK_TCK"))
            if ticks_per_sec <= 0:
                return None
            return (utime + stime) * 1000.0 / ticks_per_sec
        except (OSError, ValueError, IndexError, KeyError):
            return None
    return None


__all__ = [
    "CREATE_NO_WINDOW",
    "CREATE_NEW_PROCESS_GROUP",
    "CTRL_BREAK_EVENT",
    "DEFAULT_POST_RESULT_GRACE_SEC",
    "DEFAULT_TERMINATE_GRACE_SEC",
    "DEFAULT_SHUTDOWN_GRACE_SEC",
    "DEFAULT_ORPHAN_MIN_AGE_SEC",
    "is_host_sweep_disabled_by_env",
    "is_boot_sweep_disabled_by_env",
    "is_job_bind_disabled_by_env",
    "register_agy_proc",
    "unregister_agy_proc",
    "active_agy_pids",
    "reset_tracked_agy_procs",
    "read_pipe_bounded",
    "terminate_agy_proc",
    "finalize_agy_proc",
    "reap_tracked_agy_procs",
    "snapshot_descendants",
    "terminate_process_tree",
    "create_kill_on_close_job",
    "close_job_handle",
    "open_job_handles",
    "sweep_dead_parent_agy_orphans",
    # Phase-2 lifecycle accessors (wp-4y0.42)
    "tracked_agy_entries",
    "pid_identity_token",
    "process_alive",
    "close_job_for_pid",
    "process_snapshot",
    "pid_cpu_ms",
]
