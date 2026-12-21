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
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Iterable

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

DEFAULT_POST_RESULT_GRACE_SEC = 2.0
DEFAULT_TERMINATE_GRACE_SEC = 3.0
DEFAULT_SHUTDOWN_GRACE_SEC = 2.0
DEFAULT_ORPHAN_MIN_AGE_SEC = 600

_SENTINEL_PIDS = frozenset({0, 1, 4})
_AGY_PROCESS_NAMES = frozenset({"agy.exe", "agy"})
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})

_REGISTRY_LOCK = threading.RLock()
_ACTIVE_AGY_PROCS: dict[int, dict[str, Any]] = {}


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in _TRUTHY_ENV


def is_host_sweep_disabled_by_env() -> bool:
    """True when host process sweeping is disabled (e.g. inside hermetic tests)."""
    return _env_flag("WOLFEDEN_DISABLE_AGY_HOST_SWEEP")


def is_boot_sweep_disabled_by_env() -> bool:
    """True when the server boot orphan sweep is disabled by environment."""
    return _env_flag("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP") or is_host_sweep_disabled_by_env()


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


# ---------------------------------------------------------------------------
# Tracked WolfeDen-owned agy process registry
# ---------------------------------------------------------------------------

def register_agy_proc(run_id: str, proc: Any) -> int | None:
    """Register an active WolfeDen-spawned ``agy`` child process."""
    if proc is None:
        return None
    pid = _coerce_pid(getattr(proc, "pid", None))
    with _REGISTRY_LOCK:
        _ACTIVE_AGY_PROCS[id(proc)] = {
            "run_id": str(run_id or ""),
            "proc": proc,
            "pid": pid,
            "registered_at": time.time(),
        }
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
    """Clear the tracked process registry (for hermetic tests)."""
    with _REGISTRY_LOCK:
        _ACTIVE_AGY_PROCS.clear()


# ---------------------------------------------------------------------------
# Process-tree termination & shutdown reaping
# ---------------------------------------------------------------------------

def _is_pid_alive(pid: int) -> bool:
    """Best-effort OS liveness check without spawning a subprocess."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                # ERROR_ACCESS_DENIED (5) means the PID exists but belongs to another user/elevated token.
                return kernel32.GetLastError() == 5
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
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


def terminate_agy_proc(proc: Any, grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC) -> bool:
    """Gracefully terminate ``proc`` and escalate to force/tree kill if it lingers.

    Ignores already-exited processes cleanly. On Windows, uses ``taskkill /T /F``
    with ``CREATE_NO_WINDOW`` when a process refuses to exit after ``grace_sec``.
    """
    if proc is None:
        return True
    if _proc_poll(proc) is not None:
        return True

    grace = max(0.0, float(grace_sec))
    term_fn = getattr(proc, "terminate", None)
    if callable(term_fn):
        try:
            term_fn()
        except ProcessLookupError:
            return True
        except OSError:
            if _proc_poll(proc) is not None:
                return True

    exited, _ = _proc_wait(proc, grace)
    if exited or _proc_poll(proc) is not None:
        return True

    pid = _coerce_pid(getattr(proc, "pid", None))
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
            return True
        except OSError:
            pass

    exited2, _ = _proc_wait(proc, min(2.0, max(0.2, grace)))
    return bool(exited2 or _proc_poll(proc) is not None or tree_ok)


def finalize_agy_proc(
    proc: Any,
    *,
    got_result: bool = False,
    post_result_grace_sec: float = DEFAULT_POST_RESULT_GRACE_SEC,
    terminate_grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
) -> int:
    """Wait briefly for ``proc`` to exit naturally; terminate it if it lingers.

    Called from ``_spawn_agy_run_thread``'s ``finally:`` block after a terminal
    ``result`` event, stdout EOF, or stream error.
    """
    if proc is None:
        return 0
    rc = _proc_poll(proc)
    if rc is not None:
        return int(rc)

    exited, waited_rc = _proc_wait(proc, max(0.0, float(post_result_grace_sec)))
    if exited:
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


__all__ = [
    "CREATE_NO_WINDOW",
    "DEFAULT_POST_RESULT_GRACE_SEC",
    "DEFAULT_TERMINATE_GRACE_SEC",
    "DEFAULT_SHUTDOWN_GRACE_SEC",
    "DEFAULT_ORPHAN_MIN_AGE_SEC",
    "is_host_sweep_disabled_by_env",
    "is_boot_sweep_disabled_by_env",
    "register_agy_proc",
    "unregister_agy_proc",
    "active_agy_pids",
    "reset_tracked_agy_procs",
    "read_pipe_bounded",
    "terminate_agy_proc",
    "finalize_agy_proc",
    "reap_tracked_agy_procs",
    "sweep_dead_parent_agy_orphans",
]
