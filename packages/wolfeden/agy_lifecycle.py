"""WolfeDen agy lifecycle integration (wp-4y0.42 phase 2).

Two responsibilities, both built strictly on the phase-1 :mod:`agy_reaper`
primitives (``terminate_process_tree``, the tracked-process registry, Job
Objects and PID-identity tokens). This module never re-implements tree logic:

1. **Stale-tree retirement** (:func:`retire_prior_run_tree`): before a run is
   spawned / resumed / switched over / rotated / failed over — and during boot
   reconciliation (:func:`reconcile_boot_stale_runs`) — find and terminate any
   lingering prior process tree for the same ``run_id`` using *tracked process
   ownership* plus a *conservative identity proof*, then clear the stale
   running flags / approvals / in-flight markers **for the retired run only**
   and append an ``events.jsonl`` audit line. A current, in-flight run is
   always protected (the one exception is an explicit ``context="clear"``,
   where the user asked for the reset).

2. **Hung-child recovery** (:class:`HungChildWatchdog`): a configurable,
   conservative watchdog that reaps *only* wedged tool-child processes of a
   tracked run — never the agent root, never the session context — and only
   on **positive** evidence: events silence plus a *sustained* CPU spin (the
   same identity burning CPU in every proof interval). A merely frozen/idle
   child (e.g. a legitimate prompt or network wait) gets a visible warning
   and audit line, never a kill; an unverified identity is never killed.
   Per-run kill caps stop a run being killed repeatedly.

Every OS-facing operation (snapshot, liveness, identity, CPU sampling, tree
termination, clock, sleep, stat, logging) is injectable for hermetic tests.
Nothing here writes live state: all paths come from the caller (server) or a
sandboxed test.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import threading
import time
from typing import Any, Callable, Iterable

import agy_reaper as _reaper

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TERMINAL_STATUSES = frozenset({"done", "failed", "error", "stopped", "partial"})
RUNNING_STATUS = "running"

RETIRE_AUDIT_TYPE = "agy_lifecycle_retire"
HUNG_CHILD_AUDIT_TYPE = "agy_hung_child_recovery"

#: Contexts ``retire_prior_run_tree`` accepts. ``pre_spawn`` covers spawn,
#: resume and warm->agy switchover (all respawn through
#: ``server._spawn_agy_run_thread``); ``clear`` is the one context allowed to
#: retire an in-flight run (the user explicitly reset the session).
RETIRE_CONTEXTS = frozenset({
    "pre_spawn",
    "resume",
    "switchover",
    "boot",
    "rotation",
    "failover",
    "clear",
    "manual",
})

_AGY_NAMES = frozenset({"agy.exe", "agy"})
_SENTINEL_PIDS = frozenset({0, 1, 4})

# Hung-child watchdog defaults (all overridable per-instance via
# ``config_overrides`` and per-deployment via the env vars below).
_DEFAULT_WATCHDOG_CONFIG: dict[str, Any] = {
    "enabled": True,
    # Parent-run events silence required before a child is even considered.
    "silence_sec": 120.0,
    # Number of identical-observation samples and the spacing between them.
    "proof_samples": 3,
    "proof_interval_sec": 5.0,
    # CPU milliseconds burned inside the proof window that proves a spin.
    "spin_ms": 5000.0,
    # Bounded grace handed to phase-1 terminate_process_tree for the child.
    "child_grace_sec": 3.0,
    # Anti-repeat: max reaps per run inside the cooldown window, and the
    # cooldown itself (a (pid, identity-token) pair is never reaped twice).
    "max_kills_per_run": 3,
    "recovered_cooldown_sec": 1800.0,
    # Scan cadence and per-scan bounds.
    "scan_interval_sec": 30.0,
    "max_children_per_run": 4,
    "max_kills_per_scan": 4,
}

_WATCHDOG_ENV_KEYS = {
    "WOLFEDEN_AGY_HUNG_CHILD_RECOVERY": "enabled",
    "WOLFEDEN_AGY_HUNG_CHILD_SILENCE_SEC": "silence_sec",
    "WOLFEDEN_AGY_HUNG_CHILD_PROOF_SAMPLES": "proof_samples",
    "WOLFEDEN_AGY_HUNG_CHILD_PROOF_INTERVAL_SEC": "proof_interval_sec",
    "WOLFEDEN_AGY_HUNG_CHILD_SPIN_MS": "spin_ms",
    "WOLFEDEN_AGY_HUNG_CHILD_GRACE_SEC": "child_grace_sec",
    "WOLFEDEN_AGY_HUNG_CHILD_MAX_PER_RUN": "max_kills_per_run",
    "WOLFEDEN_AGY_HUNG_CHILD_COOLDOWN_SEC": "recovered_cooldown_sec",
    "WOLFEDEN_AGY_HUNG_CHILD_SCAN_SEC": "scan_interval_sec",
}

_TRUTHY = frozenset({"1", "true", "yes", "on"})

_local_locks_guard = threading.Lock()
_local_locks: dict[str, threading.RLock] = {}


# ---------------------------------------------------------------------------
# Small helpers (all defensive: a lifecycle hook must never break its caller)
# ---------------------------------------------------------------------------

def _resolve_srv(srv: Any) -> Any:
    """Use the injected server module, else the live ``server`` module."""
    if srv is not None:
        return srv
    return sys.modules.get("server")


def _normalize_run_id(run_id: Any) -> str:
    """Accept a bare run id or a ``harness:<run_id>`` canonical id."""
    rid = str(run_id or "").strip()
    if rid.startswith("harness:"):
        rid = rid[len("harness:"):]
    return rid


def _canonical_id(run_id: str) -> str:
    return "harness:%s" % run_id


def _pid_of(raw: Any) -> int | None:
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _truthy(raw: Any) -> bool:
    return str(raw or "").strip().lower() in _TRUTHY


def _meta_status(meta: dict) -> str:
    return str(meta.get("status") or "").strip().lower()


def _terminal_evidence(meta: dict) -> bool:
    """Conservative terminal proof straight from the meta record."""
    if _meta_status(meta) in TERMINAL_STATUSES:
        return True
    if meta.get("finished_at"):
        return True
    if meta.get("exit_code") is not None:
        return True
    return False


def _oracle_status(srv: Any, meta: dict, events_path: Any, run_id: str) -> str | None:
    """Run the server's pure ``_reconcile_harness_status`` oracle, if present.

    Returns ``None`` when the oracle is unavailable or raises — callers then
    fall back to the meta-only evidence checks. The oracle itself honours the
    in-flight provider set, so ``"running"`` from it means live evidence.
    """
    fn = getattr(srv, "_reconcile_harness_status", None) if srv is not None else None
    if not callable(fn):
        return None
    try:
        out = fn(
            meta,
            events_path,
            canonical_id=_canonical_id(run_id),
            now_ts=time.time(),
        )
    except Exception:
        return None
    if isinstance(out, str) and out.strip():
        return out.strip().lower()
    return None


def _identity_ok(pid: int, recorded: Any, identity_fn: Callable[[int], int | None]) -> bool:
    """Mirrors the phase-1 identity policy for a *recorded* token.

    ``recorded is None`` (platform without identity tokens, or meta written
    before phase 2) degrades to best-effort ``True``; a recorded token that
    cannot be read now, or does not match, is a conservative ``False`` (never
    signal an unverified PID).
    """
    if recorded is None:
        return True
    try:
        recorded_int = int(recorded)
    except (TypeError, ValueError):
        recorded_int = None
    try:
        current = identity_fn(pid)
    except Exception:
        current = None
    if current is None:
        return False
    if recorded_int is None:
        return False
    return current == recorded_int


def _in_flight(srv: Any, run_id: str) -> bool:
    """True when the server still has a live pump thread for this run."""
    active = getattr(srv, "_ACTIVE_PROVIDER_RUNS", None) if srv is not None else None
    if active is None:
        return False
    try:
        return _canonical_id(run_id) in active
    except TypeError:
        return False


def _default_stat(path: Any):
    try:
        return os.stat(str(path))
    except OSError:
        return None


def _default_log(msg: str) -> None:
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _append_line(path: Any, obj: dict) -> bool:
    if path is None:
        return False
    try:
        with open(str(path), "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def _local_meta_lock(run_id: str) -> threading.RLock:
    key = str(run_id or "").strip() or "_default"
    with _local_locks_guard:
        lock = _local_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _local_locks[key] = lock
        return lock


def _write_meta_updates(
    srv: Any,
    meta_path: Any,
    updates: dict,
    run_id: str,
) -> bool:
    """Merge ``updates`` into ``<run_id>.meta.json`` atomically.

    Prefers the server's lock-protected ``_update_harness_meta_atomic``; falls
    back to a local per-run lock + temp-file replace when running without a
    server (hermetic tests, standalone tooling). Never raises.
    """
    if meta_path is None:
        return False
    mp = pathlib.Path(str(meta_path))
    writer = getattr(srv, "_update_harness_meta_atomic", None) if srv is not None else None
    locker = getattr(srv, "_meta_lock_for", None) if srv is not None else None
    try:
        if callable(writer):
            writer(mp, updates, run_id=run_id)
            return True
        lock = locker(run_id) if callable(locker) else _local_meta_lock(run_id)
        with lock:
            current: dict = {}
            try:
                with open(str(mp), "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    current = loaded
            except (OSError, ValueError):
                current = {}
            merged = dict(current)
            merged.update(updates)
            tmp = mp.with_name(mp.name + ".lifecycle-tmp")
            with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(merged, ensure_ascii=False, indent=2))
            os.replace(str(tmp), str(mp))
        return True
    except Exception:
        return False


def _stamp_retired_meta(
    srv: Any,
    meta_path: Any,
    run_id: str,
    context: str,
    status: str | None = None,
    extra: dict | None = None,
) -> bool:
    """Clear the stale running flags for the retired run only."""
    now_iso = _iso_now()
    updates: dict[str, Any] = {
        "status": status or "stopped",
        "finished_at": now_iso,
        "updated_at": now_iso,
        "retired_by_lifecycle": context,
        "turn_started_at": None,
        "notify_armed": False,
        # The identity token died with the process: keeping it could let a
        # future PID reuse masquerade as the retired run.
        "pid_identity": None,
    }
    if extra:
        updates.update(extra)
    return _write_meta_updates(srv, meta_path, updates, run_id)


def _clear_run_state(srv: Any, run_id: str, dry_run: bool, actions: list) -> None:
    """Drop the retired run's approvals + in-flight marker (never another run's)."""
    cid = _canonical_id(run_id)
    if dry_run:
        actions.append({"kind": "would_clear_state", "session_key": cid})
        return
    approvals = getattr(srv, "_APPROVALS", None) if srv is not None else None
    clear = getattr(approvals, "clear_session", None) if approvals is not None else None
    if callable(clear):
        try:
            clear(cid)
        except Exception:
            pass
    active = getattr(srv, "_ACTIVE_PROVIDER_RUNS", None) if srv is not None else None
    discard = getattr(active, "discard", None)
    if callable(discard):
        try:
            discard(cid)
        except Exception:
            pass
    actions.append({"kind": "cleared_state", "session_key": cid})


# ---------------------------------------------------------------------------
# Stale-tree retirement
# ---------------------------------------------------------------------------

def _snapshot_rows(_snapshot_fn: Callable[[], list[dict]] | None) -> list[dict]:
    try:
        rows = (_snapshot_fn or _reaper.process_snapshot)()
    except Exception:
        return []
    return rows if isinstance(rows, list) else []


def _name_for_pid(rows: list[dict], pid: int) -> str | None:
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        try:
            if int(rec.get("pid")) == pid:
                return str(rec.get("name") or "")
        except (TypeError, ValueError):
            continue
    return None


def _default_terminate_tree(pid: int, grace_sec: float) -> dict:
    return _reaper.terminate_process_tree(pid, grace_sec=grace_sec)


def retire_prior_run_tree(
    run_id: Any,
    *,
    context: str = "manual",
    srv: Any = None,
    meta_path: Any = None,
    events_path: Any = None,
    meta: dict | None = None,
    dry_run: bool = False,
    grace_sec: float | None = None,
    protected_pids: Iterable[int] | None = None,
    _snapshot_fn: Callable[[], list[dict]] | None = None,
    _identity_fn: Callable[[int], int | None] | None = None,
    _alive_fn: Callable[[int], bool] | None = None,
    _terminate_tree_fn: Callable[[int, float], dict] | None = None,
    _now_fn: Callable[[], float] | None = None,
    _log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Retire any lingering prior process tree for ``run_id`` (wp-4y0.42 phase 2).

    Candidates come from two sources, each with its own proof requirement:

    * **Tracked ownership** — registry entries this server registered for the
      same ``run_id``. Ownership is the proof; the entry is stale when the run
      is *not* a current in-flight turn (see below) or terminal evidence exists.
    * **Meta pid** — a PID recorded in ``<run_id>.meta.json`` that is no longer
      tracked (prior generation). Killing it additionally requires an identity
      proof: a recorded ``pid_identity`` token that still matches, or (when no
      token was recorded) a live snapshot whose process name is ``agy``.

    A candidate is **protected** (never signalled) when the run is a current
    legitimate turn: ``harness:<run_id>` is in ``srv._ACTIVE_PROVIDER_RUNS``,
    the meta status is ``running``, and no terminal evidence exists. The sole
    exception is ``context="clear"`` — an explicit user reset retires the run
    even mid-turn. Sentinel PIDs, the server itself, explicitly protected PIDs
    and every tracked PID of *other* runs are always skipped.

    When anything is killed — or a dead-PID run still carries a stale
    ``running`` flag — the retired run's state is cleared (meta stamped
    ``stopped`` with a ``retired_by_lifecycle`` marker, approvals cleared for
    ``harness:<run_id>``, in-flight marker discarded) and an
    ``agy_lifecycle_retire`` audit line is appended to ``events.jsonl``.
    Another run's state is never touched.

    ``dry_run=True`` reports every intended action without killing, writing or
    discarding anything. All OS-facing steps are injectable for hermetic tests.
    """
    rid = _normalize_run_id(run_id)
    ctx = str(context or "manual").strip().lower()
    if ctx not in RETIRE_CONTEXTS:
        ctx = "manual"
    result: dict[str, Any] = {
        "ok": True,
        "run_id": rid,
        "context": ctx,
        "dry_run": bool(dry_run),
        "actions": [],
        "protected": [],
        "skipped": [],
        "killed_pids": [],
        "errors": [],
    }
    if not rid:
        result["ok"] = False
        result["errors"].append("missing_run_id")
        return result

    srv = _resolve_srv(srv)
    alive_fn = _alive_fn or _reaper.process_alive
    identity_fn = _identity_fn or _reaper.pid_identity_token
    terminate_tree_fn = _terminate_tree_fn or _default_terminate_tree
    log_fn = _log_fn or _default_log
    now_fn = _now_fn or time.time
    grace = _reaper.DEFAULT_TERMINATE_GRACE_SEC if grace_sec is None else max(0.0, float(grace_sec))

    # --- Paths & meta --------------------------------------------------------
    runs_dir = None
    if srv is not None:
        runs_dir = getattr(srv, "RUNS_DIR", None)
    if meta_path is None and runs_dir is not None:
        meta_path = pathlib.Path(str(runs_dir)) / ("%s.meta.json" % rid)
    if events_path is None and runs_dir is not None:
        events_path = pathlib.Path(str(runs_dir)) / ("%s.events.jsonl" % rid)
    if meta is None:
        meta = _read_meta_file(meta_path)
    meta = meta if isinstance(meta, dict) else {}

    # --- Protection sets -------------------------------------------------------
    protect: set[int] = set(_SENTINEL_PIDS)
    protect.add(os.getpid())
    for raw in protected_pids or ():
        pid = _pid_of(raw)
        if pid is not None:
            protect.add(pid)
    try:
        protect.add(os.getppid())
    except Exception:
        pass

    entries = _reaper.tracked_agy_entries(run_id=rid)
    other_run_pids: set[int] = set()
    for entry in _reaper.tracked_agy_entries():
        if str(entry.get("run_id") or "") != rid:
            pid = _pid_of(entry.get("pid"))
            if pid is not None:
                other_run_pids.add(pid)
    protect.update(other_run_pids)
    for entry in entries:
        pid = _pid_of(entry.get("pid"))
        if pid is not None:
            protect.add(pid)  # never treat this run's own root as a child candidate

    in_flight = _in_flight(srv, rid)
    meta_running = _meta_status(meta) == RUNNING_STATUS
    terminal = _terminal_evidence(meta)
    oracle = _oracle_status(srv, meta, events_path, rid)
    if oracle is not None and oracle != RUNNING_STATUS:
        terminal = True
    # A current legitimate turn is protected unless the user asked for a clear.
    legit = in_flight and meta_running and not terminal
    if legit and ctx != "clear":
        result["protected"].append({"kind": "in_flight_run", "session_key": _canonical_id(rid)})
        # Still worth sweeping dead registry entries / dead-pid flags below.
    stale_is_safe = (not legit) or ctx == "clear"

    # The host snapshot is expensive (a subprocess on Windows): take it lazily,
    # and only for the untracked meta-pid name proof.
    _rows_cache: list[dict] | None = None

    def _rows() -> list[dict]:
        nonlocal _rows_cache
        if _rows_cache is None:
            _rows_cache = _snapshot_rows(_snapshot_fn)
        return _rows_cache

    def _record_kill(pid: int, source: str, tree_result: dict) -> None:
        summary = {
            "root_exited": tree_result.get("root_exited"),
            "descendants_reaped": tree_result.get("descendants_reaped"),
            "skipped_pid_reuse": tree_result.get("skipped_pid_reuse"),
            "errors": list(tree_result.get("errors") or ()),
        }
        result["actions"].append({"kind": "terminated", "pid": pid, "source": source, "tree": summary})
        result["killed_pids"].append(pid)

    handled_pids: set[int] = set()
    own_pids = {p for p in (_pid_of(e.get("pid")) for e in entries) if p is not None}

    # --- 1. Tracked registry entries (ownership proof) -------------------------
    for entry in entries:
        pid = _pid_of(entry.get("pid"))
        if pid is None or pid in handled_pids:
            continue
        handled_pids.add(pid)
        if pid in protect and pid not in own_pids:
            result["skipped"].append({"kind": "protected_pid", "pid": pid})
            continue
        try:
            alive = bool(alive_fn(pid))
        except Exception:
            alive = False
        if not alive:
            # Dead tracked entry: nothing to terminate; close its job handle and
            # drop the registry record so the run stops looking alive.
            if not dry_run:
                _reaper.unregister_agy_proc(rid, entry.get("proc"))
                _reaper.close_job_for_pid(pid)
            result["actions"].append({
                "kind": "would_reap_dead_entry" if dry_run else "reaped_dead_entry",
                "pid": pid,
            })
            continue
        if not stale_is_safe:
            result["protected"].append({"kind": "tracked_alive_in_flight", "pid": pid})
            continue
        if dry_run:
            result["actions"].append({"kind": "would_terminate", "pid": pid, "source": "tracked"})
            result["killed_pids"].append(pid)
            continue
        try:
            tree_res = terminate_tree_fn(pid, grace)
        except Exception:
            result["errors"].append("terminate_failed:%d" % pid)
            continue
        _reaper.unregister_agy_proc(rid, entry.get("proc"))
        _reaper.close_job_for_pid(pid)
        _record_kill(pid, "tracked", tree_res if isinstance(tree_res, dict) else {})
        log_fn(
            "[agy-lifecycle] retired prior tree for run %s (context=%s): pid=%d"
            % (rid, ctx, pid)
        )

    # --- 2. Meta pid (prior generation, untracked) ------------------------------
    meta_pid = _pid_of(meta.get("pid"))
    meta_fix_needed = False
    if meta_pid is not None and meta_pid not in handled_pids:
        handled_pids.add(meta_pid)
        if meta_pid in protect:
            result["skipped"].append({"kind": "protected_pid", "pid": meta_pid})
        else:
            try:
                alive = bool(alive_fn(meta_pid))
            except Exception:
                alive = False
            if not alive:
                # Dead prior pid: fix the stale running flag if one exists.
                if meta_running:
                    meta_fix_needed = True
                    result["actions"].append({"kind": "stale_running_flag", "pid": meta_pid})
            elif not stale_is_safe:
                result["protected"].append({"kind": "meta_pid_alive_in_flight", "pid": meta_pid})
            else:
                recorded = meta.get("pid_identity")
                if not _identity_ok(meta_pid, recorded, identity_fn):
                    result["skipped"].append({"kind": "skipped_pid_reuse", "pid": meta_pid})
                else:
                    name = _name_for_pid(_rows(), meta_pid)
                    has_token_proof = recorded is not None
                    if has_token_proof:
                        proof = "identity_token"
                    elif name is not None and name.strip().lower() in _AGY_NAMES:
                        proof = "process_name"
                    else:
                        proof = None
                    if proof is None:
                        result["skipped"].append({"kind": "skipped_no_proof", "pid": meta_pid})
                    elif dry_run:
                        result["actions"].append({"kind": "would_terminate", "pid": meta_pid, "source": "meta", "proof": proof})
                        result["killed_pids"].append(meta_pid)
                    else:
                        try:
                            tree_res = terminate_tree_fn(meta_pid, grace)
                        except Exception:
                            result["errors"].append("terminate_failed:%d" % meta_pid)
                        else:
                            _reaper.close_job_for_pid(meta_pid)
                            _record_kill(meta_pid, "meta", tree_res if isinstance(tree_res, dict) else {})
                            log_fn(
                                "[agy-lifecycle] retired prior tree for run %s (context=%s): pid=%d proof=%s"
                                % (rid, ctx, meta_pid, proof)
                            )
                            meta_fix_needed = True

    # --- 3. State cleanup for the retired run ONLY ------------------------------
    retired = bool(result["killed_pids"]) or meta_fix_needed
    if retired:
        status = None
        if oracle is not None and oracle != RUNNING_STATUS:
            status = oracle
        elif _meta_status(meta) in TERMINAL_STATUSES:
            status = _meta_status(meta)
        if dry_run:
            result["actions"].append({"kind": "would_stamp_meta", "status": status or "stopped"})
            _clear_run_state(srv, rid, True, result["actions"])
        else:
            if meta_path is not None:
                stamped = _stamp_retired_meta(srv, meta_path, rid, ctx, status=status)
                result["actions"].append({"kind": "stamped_meta", "status": status or "stopped", "ok": stamped})
            _clear_run_state(srv, rid, False, result["actions"])
            _append_line(
                events_path,
                {
                    "type": RETIRE_AUDIT_TYPE,
                    "timestamp": _iso_now(),
                    "run_id": rid,
                    "context": ctx,
                    "killed_pids": list(result["killed_pids"]),
                    "actions": [a.get("kind") for a in result["actions"]],
                    "protected": [p.get("kind") for p in result["protected"]],
                    "skipped": [s.get("kind") for s in result["skipped"]],
                },
            )
    return result


def _read_meta_file(meta_path: Any) -> dict:
    if meta_path is None:
        return {}
    try:
        with open(str(meta_path), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Boot reconciliation
# ---------------------------------------------------------------------------

def reconcile_boot_stale_runs(
    runs_dir: Any,
    srv: Any = None,
    *,
    dry_run: bool = False,
    respect_env: bool = True,
    **retire_kwargs: Any,
) -> dict[str, Any]:
    """Reconcile every ``running``-flagged run in ``runs_dir`` after a server boot.

    At boot the tracked registry is empty and no pump threads exist, so a meta
    still claiming ``running`` describes a *prior* server generation. For each
    such run:

    * a **dead pid** is fixed through the server's pure
      ``_reconcile_harness_status`` oracle (events evidence wins; otherwise the
      flag is stamped ``stopped``) — no process is touched;
    * a **live untracked pid** is retired through :func:`retire_prior_run_tree`
      with ``context="boot"`` — only under the same conservative identity /
      name proof, and never when the run is in flight (boot auto-resume may
      already have re-spawned it).

    Runs whose meta is not ``running`` are skipped entirely. Honours
    ``WOLFEDEN_DISABLE_AGY_BOOT_SWEEP`` unless ``respect_env=False``.
    """
    result: dict[str, Any] = {
        "ok": True,
        "runs_dir": str(runs_dir),
        "dry_run": bool(dry_run),
        "scanned": 0,
        "retired": [],
        "reconciled": [],
        "skipped": [],
        "errors": [],
    }
    if respect_env and _reaper.is_boot_sweep_disabled_by_env():
        result["skipped_env"] = True
        return result
    srv = _resolve_srv(srv)
    alive_fn = retire_kwargs.get("_alive_fn") or _reaper.process_alive
    runs = pathlib.Path(str(runs_dir)) if runs_dir is not None else None
    if runs is None or not runs.is_dir():
        result["ok"] = False
        result["errors"].append("runs_dir_missing")
        return result

    for meta_file in sorted(runs.glob("*.meta.json")):
        rid = meta_file.name[: -len(".meta.json")]
        if not rid:
            continue
        result["scanned"] += 1
        meta = _read_meta_file(meta_file)
        if not meta or _meta_status(meta) != RUNNING_STATUS:
            continue
        events_path = runs / ("%s.events.jsonl" % rid)

        pid = _pid_of(meta.get("pid"))
        if pid is None or not alive_fn(pid):
            # Dead (or never-spawned) prior run: fix the flag via the oracle.
            oracle = _oracle_status(srv, meta, events_path, rid)
            status = oracle if oracle and oracle != RUNNING_STATUS else "stopped"
            if dry_run:
                result["skipped"].append({"run_id": rid, "kind": "would_reconcile_dead", "status": status})
                continue
            stamped = _stamp_retired_meta(srv, meta_file, rid, "boot", status=status,
                                            extra={"reconciled_by_boot_sweep": True})
            _clear_run_state(srv, rid, False, [])
            _append_line(events_path, {
                "type": RETIRE_AUDIT_TYPE,
                "timestamp": _iso_now(),
                "run_id": rid,
                "context": "boot",
                "killed_pids": [],
                "actions": ["stale_running_flag"],
                "reconciled_status": status,
                "meta_stamped": stamped,
            })
            result["reconciled"].append({"run_id": rid, "status": status})
            continue

        # Live untracked pid at boot: prior generation — retire with proof.
        ret = retire_prior_run_tree(
            rid,
            context="boot",
            srv=srv,
            meta_path=meta_file,
            events_path=events_path,
            meta=meta,
            dry_run=dry_run,
            **retire_kwargs,
        )
        if ret.get("killed_pids"):
            result["retired"].append({"run_id": rid, "killed_pids": list(ret.get("killed_pids") or ())})
        elif ret.get("actions"):
            result["reconciled"].append({"run_id": rid, "actions": [a.get("kind") for a in ret.get("actions") or ()]})
        elif ret.get("protected") or ret.get("skipped"):
            result["skipped"].append({
                "run_id": rid,
                "kinds": [p.get("kind") for p in (ret.get("protected") or ())]
                         + [s.get("kind") for s in (ret.get("skipped") or ())],
            })
        for err in ret.get("errors") or ():
            result["errors"].append("%s:%s" % (rid, err))
    result["ok"] = not result["errors"]
    return result


# ---------------------------------------------------------------------------
# Hung-child recovery watchdog
# ---------------------------------------------------------------------------

def watchdog_config(overrides: dict | None = None) -> dict[str, Any]:
    """Resolve the watchdog config: defaults < env < ``overrides``.

    ``WOLFEDEN_AGY_HUNG_CHILD_RECOVERY`` is the dedicated enable/disable switch
    and wins over the generic ``WOLFEDEN_DISABLE_AGY_HOST_SWEEP`` guard: when
    the host sweep is disabled and the dedicated var is absent, the watchdog
    stays off. Numeric keys accept floats/ints; unparseable values fall back to
    the default.
    """
    cfg = dict(_DEFAULT_WATCHDOG_CONFIG)
    dedicated = os.environ.get("WOLFEDEN_AGY_HUNG_CHILD_RECOVERY")
    if dedicated is not None:
        cfg["enabled"] = _truthy(dedicated)
    elif _reaper.is_host_sweep_disabled_by_env():
        cfg["enabled"] = False
    for env_key, cfg_key in _WATCHDOG_ENV_KEYS.items():
        if cfg_key == "enabled":
            continue
        raw = os.environ.get(env_key)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if cfg_key in ("proof_samples", "max_kills_per_run", "max_children_per_run", "max_kills_per_scan"):
            value = int(value)
        if value > 0:
            cfg[cfg_key] = value
    if overrides:
        for key, value in overrides.items():
            if value is not None and key in cfg:
                cfg[key] = value
    cfg["proof_samples"] = max(1, int(cfg["proof_samples"]))
    return cfg


class HungChildWatchdog:
    """Conservative, child-only recovery for wedged tool children of live runs.

    Per scan, for every run whose ``events.jsonl`` has been **silent** for at
    least ``silence_sec`` (re-checked after sampling, so a run that woke up
    mid-proof is abandoned), the descendants of each tracked, still-alive
    agent root are sampled ``proof_samples`` times at ``proof_interval_sec``.
    A child is reaped ONLY on positive, sustained evidence:

    * **spinning** — the same identity token across every sample, CPU delta
      >= ``spin_ms`` across the proof window, AND positive CPU progress in
      every single interval. This is the only proof kind that may kill.
    * **frozen** (zero CPU movement) or **burned** (a spike then a block) —
      a legitimately waiting child (prompt / network / finished phase) looks
      exactly like these, so they produce a **visible warning and an audit
      line only**, never a kill.
    * An **unverified identity** (no token readable at sample time) is never
      killed under any proof: warning + audit only.

    When a kill does happen it goes through phase-1
    :func:`agy_reaper.terminate_process_tree` (which re-captures identity
    tokens before signalling, excludes the child's ancestors — so the agent
    root is structurally protected — and never signals sentinel PIDs or the
    server). The agent root, the run's meta / session context and every other
    run are never touched: the watchdog writes one audit line per reap (or
    per warning) and a stderr warning, and nothing else.

    Anti-repeat: a ``(pid, identity-token)`` pair is reaped at most once per
    ``recovered_cooldown_sec``, each run is capped at ``max_kills_per_run``
    reaps inside that window, and each scan is bounded by
    ``max_kills_per_scan``. The feature can be switched off entirely with
    ``WOLFEDEN_AGY_HUNG_CHILD_RECOVERY=0``.
    """

    def __init__(
        self,
        srv: Any = None,
        *,
        config_overrides: dict | None = None,
        runs_dir: Any = None,
        protected_pids: Iterable[int] | None = None,
        _snapshot_fn: Callable[[], list[dict]] | None = None,
        _cpu_fn: Callable[[int], float | None] | None = None,
        _identity_fn: Callable[[int], int | None] | None = None,
        _alive_fn: Callable[[int], bool] | None = None,
        _terminate_tree_fn: Callable[[int, float], dict] | None = None,
        _now_fn: Callable[[], float] | None = None,
        _monotonic_fn: Callable[[], float] | None = None,
        _sleep_fn: Callable[[float], None] | None = None,
        _stat_fn: Callable[[Any], Any] | None = None,
        _log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.srv_ref = srv
        self.config = watchdog_config(config_overrides)
        self.runs_dir = runs_dir
        self._protected_extra = {int(p) for p in (protected_pids or ()) if _pid_of(p) is not None}
        self._snapshot_fn = _snapshot_fn
        self._cpu_fn = _cpu_fn or _reaper.pid_cpu_ms
        self._identity_fn = _identity_fn or _reaper.pid_identity_token
        self._alive_fn = _alive_fn or _reaper.process_alive
        self._terminate_tree_fn = _terminate_tree_fn or _default_terminate_tree
        self._now_fn = _now_fn or time.time
        self._monotonic_fn = _monotonic_fn or time.monotonic
        self._sleep_fn = _sleep_fn or time.sleep
        self._stat_fn = _stat_fn or _default_stat
        self._log_fn = _log_fn or _default_log
        self._lock = threading.Lock()
        self._recovered: dict[tuple, float] = {}
        self._run_kill_counts: dict[str, tuple[int, float]] = {}

    # -- internals ------------------------------------------------------------

    def _srv(self) -> Any:
        return _resolve_srv(self.srv_ref)

    def _runs_dir(self, srv: Any):
        if self.runs_dir is not None:
            return pathlib.Path(str(self.runs_dir))
        runs_dir = getattr(srv, "RUNS_DIR", None) if srv is not None else None
        if runs_dir is None:
            return None
        path = pathlib.Path(str(runs_dir))
        return path if path.is_dir() else None

    def _events_mtime(self, events_path: Any) -> float | None:
        st = self._stat_fn(events_path)
        try:
            return float(st.st_mtime)
        except (AttributeError, TypeError, ValueError):
            return None

    def _protected_pids(self, entries: list[dict]) -> set[int]:
        protect: set[int] = set(_SENTINEL_PIDS)
        protect.add(os.getpid())
        protect.update(self._protected_extra)
        for entry in entries:
            pid = _pid_of(entry.get("pid"))
            if pid is not None:
                protect.add(pid)
        return protect

    def _evaluate(self, obs: list[tuple]) -> tuple[str | None, float | None]:
        """(proof_kind, cpu_delta_ms) from the sample list, or (None, None).

        Proof kinds (only ``"spinning"`` may ever lead to a kill):

        * ``"frozen"``   — zero CPU movement across the whole window. A
          legitimate waiter (prompt / network / sleep) looks exactly like
          this, so frozen alone is NEVER kill evidence: warning + audit only.
        * ``"burned"``   — CPU delta at/above the spin threshold but NOT
          sustained (a single spike then a block is not a wedged spinner:
          it may be a worker that finished a phase and is now waiting).
          Warning + audit only.
        * ``"spinning"`` — positive, SUSTAINED evidence: the same identity
          token across every sample, at least ``spin_ms`` of CPU burned
          across the window, AND positive progress in EVERY interval.
        """
        if len(obs) < self.config["proof_samples"]:
            return None, None
        tokens = {tok for tok, _cpu in obs}
        if len(tokens) != 1:
            return None, None  # identity changed across samples: PID reuse / churn
        cpus = [cpu for _tok, cpu in obs]
        if any(cpu is None for cpu in cpus):
            return None, None  # no CPU evidence: conservative skip
        delta = max(cpus) - min(cpus)
        if delta <= 0.0 and max(cpus) == min(cpus):
            return "frozen", delta
        if delta < float(self.config["spin_ms"]):
            return None, delta  # positive progress, below the spin threshold
        step_deltas = [b - a for a, b in zip(cpus, cpus[1:])]
        if step_deltas and all(d > 0.0 for d in step_deltas):
            return "spinning", delta
        return "burned", delta

    def _sample(self, pid: int) -> list[tuple]:
        obs: list[tuple] = []
        samples = int(self.config["proof_samples"])
        interval = float(self.config["proof_interval_sec"])
        for i in range(samples):
            if i > 0:
                try:
                    self._sleep_fn(interval)
                except Exception:
                    return obs
            try:
                if not self._alive_fn(pid):
                    return obs  # exited on its own mid-proof: nothing to reap
                token = self._identity_fn(pid)
                cpu = self._cpu_fn(pid)
            except Exception:
                return obs
            obs.append((token, cpu))
        return obs

    def _kill_allowed(self, rid: str, pid: int, token: Any) -> bool:
        key = (pid, token)
        mono = self._monotonic_fn()
        cooldown = float(self.config["recovered_cooldown_sec"])
        with self._lock:
            last = self._recovered.get(key)
            if last is not None and (mono - last) < cooldown:
                return False
            count, window_start = self._run_kill_counts.get(rid, (0, mono))
            if (mono - window_start) >= cooldown:
                count, window_start = 0, mono
            if count >= int(self.config["max_kills_per_run"]):
                return False
            self._run_kill_counts[rid] = (count + 1, window_start)
            return True

    def _record_kill(self, rid: str, pid: int, token: Any) -> None:
        with self._lock:
            self._recovered[(pid, token)] = self._monotonic_fn()

    def _warn_unreaped_child(self, rid: str, events_path: Any, pid: int,
                             name: str | None, proof: str | None,
                             delta: float | None, token: Any,
                             silence: float) -> None:
        """Visible warning + audit line for a suspected-but-unreaped child.

        Used when the evidence is not a sustained spin (frozen / spike-then-
        block) or the identity could not be verified: a legitimately waiting
        child looks identical, so this NEVER kills and never consumes the
        kill caps — it only makes the suspicion visible.
        """
        reason = ("zero CPU progress" if proof == "frozen"
                  else "sustained spin proof not met")
        if token is None:
            reason += "; identity unverified"
        self._log_fn(
            "[agy-hung-child] run %s: child pid=%d name=%s proof=%s "
            "cpu_delta_ms=%.1f silence_sec=%.0f NOT reaped (%s): warning only "
            "- a kill requires sustained CPU-spin proof and a verified identity"
            % (rid, pid, name or "?", proof, float(delta or 0.0), silence, reason)
        )
        _append_line(events_path, {
            "type": HUNG_CHILD_AUDIT_TYPE,
            "timestamp": _iso_now(),
            "run_id": rid,
            "child_pid": pid,
            "child_name": name,
            "proof": proof,
            "action": "warned",
            "killed": False,
            "cpu_delta_ms": float(delta or 0.0),
            "silence_sec": round(float(silence), 1),
            "identity_verified": token is not None,
            "note": ("hung-child suspicion only; NOT reaped; agent root and "
                     "session context untouched"),
        })

    # -- public ---------------------------------------------------------------

    def scan_once(self) -> dict[str, Any]:
        """One watchdog sweep. Returns a summary dict; never raises."""
        result: dict[str, Any] = {
            "ok": True,
            "disabled": False,
            "runs_scanned": 0,
            "candidates": 0,
            "killed": [],
            "skipped": [],
            "errors": [],
        }
        cfg = self.config
        if not cfg.get("enabled"):
            result["disabled"] = True
            return result
        srv = self._srv()
        runs_dir = self._runs_dir(srv)
        if runs_dir is None:
            result["errors"].append("runs_dir_unavailable")
            return result

        entries = _reaper.tracked_agy_entries()
        if not entries:
            return result
        protect = self._protected_pids(entries)
        rows = _snapshot_rows(self._snapshot_fn)
        if not rows:
            # No host enumeration: children cannot be identified safely.
            result["skipped"].append({"kind": "snapshot_unavailable"})
            return result
        name_by_pid: dict[int, str] = {}
        for rec in rows:
            if isinstance(rec, dict):
                pid = _pid_of(rec.get("pid"))
                if pid is not None:
                    name_by_pid[pid] = str(rec.get("name") or "")

        by_run: dict[str, list[dict]] = {}
        for entry in entries:
            rid = str(entry.get("run_id") or "")
            if rid:
                by_run.setdefault(rid, []).append(entry)

        now_wall = self._now_fn()
        kills_this_scan = 0
        for rid, run_entries in by_run.items():
            if kills_this_scan >= int(cfg["max_kills_per_scan"]):
                break
            result["runs_scanned"] += 1
            meta = _read_meta_file(runs_dir / ("%s.meta.json" % rid))
            if _meta_status(meta) != RUNNING_STATUS:
                continue  # not a live run: phase-1 paths own it
            events_path = runs_dir / ("%s.events.jsonl" % rid)
            ev_mtime = self._events_mtime(events_path)
            had_events_file = ev_mtime is not None
            mtime = ev_mtime
            if mtime is None:
                registered = [float(e.get("registered_at") or 0.0) for e in run_entries]
                mtime = max(registered) if registered else None
            if mtime is None:
                continue
            silence = now_wall - float(mtime)
            if silence < float(cfg["silence_sec"]):
                continue  # events still flowing: healthy

            alive_roots = []
            for entry in run_entries:
                pid = _pid_of(entry.get("pid"))
                # The run's own roots are the *parents* to walk under, not
                # candidates: only sentinel/server PIDs disqualify a root here.
                if pid is None or pid in _SENTINEL_PIDS or pid == os.getpid():
                    continue
                try:
                    if self._alive_fn(pid):
                        alive_roots.append(pid)
                except Exception:
                    continue
            if not alive_roots:
                continue  # dead roots belong to the orphan sweep, not here

            candidates: list[int] = []
            for root_pid in alive_roots:
                try:
                    descendants = _reaper.snapshot_descendants(root_pid, _snapshot_fn=lambda _rows=rows: _rows)
                except Exception:
                    descendants = []
                for rec in descendants or ():
                    pid = _pid_of(rec.get("pid")) if isinstance(rec, dict) else None
                    if pid is None or pid in protect or pid in candidates:
                        continue
                    candidates.append(pid)
                    if len(candidates) >= int(cfg["max_children_per_run"]):
                        break
                if len(candidates) >= int(cfg["max_children_per_run"]):
                    break
            result["candidates"] += len(candidates)

            for child_pid in candidates:
                if kills_this_scan >= int(cfg["max_kills_per_scan"]):
                    break
                # Per-candidate silence baseline: an audit line appended by an
                # earlier reap in this same scan must not read as "events
                # resumed" for the next candidate's proof window.
                mtime_before = self._events_mtime(events_path) if had_events_file else None
                obs = self._sample(child_pid)
                if len(obs) < int(cfg["proof_samples"]):
                    result["skipped"].append({"kind": "child_exited_or_sample_failed", "pid": child_pid})
                    continue
                # Silence must hold across the whole proof window: if the run's
                # own events file grew (or vanished) during sampling, abandon.
                if had_events_file:
                    mtime_after = self._events_mtime(events_path)
                    if (mtime_before is None or mtime_after is None
                            or float(mtime_after) != float(mtime_before)):
                        result["skipped"].append({"kind": "events_resumed", "pid": child_pid})
                        continue
                proof, delta = self._evaluate(obs)
                if proof is None:
                    result["skipped"].append({"kind": "no_proof", "pid": child_pid})
                    continue
                token = obs[0][0]
                if proof != "spinning" or token is None:
                    # Never kill without positive, sustained spin proof AND a
                    # verified identity: frozen / spike-then-block / unverified
                    # children may be legitimate waiters — visible warning and
                    # audit line only (no kill, no kill-cap consumption).
                    self._warn_unreaped_child(
                        rid, events_path, child_pid, name_by_pid.get(child_pid),
                        proof, delta, token, silence,
                    )
                    result["skipped"].append({
                        "kind": "warning_only",
                        "pid": child_pid,
                        "proof": proof,
                        "reason": "identity_unverified" if token is None else proof,
                    })
                    continue
                if not self._kill_allowed(rid, child_pid, token):
                    result["skipped"].append({"kind": "kill_capped", "pid": child_pid})
                    continue
                if kills_this_scan >= int(cfg["max_kills_per_scan"]):
                    break
                try:
                    tree_res = self._terminate_tree_fn(child_pid, float(cfg["child_grace_sec"]))
                except Exception as exc:
                    result["errors"].append("terminate_failed:%d:%s" % (child_pid, type(exc).__name__))
                    continue
                self._record_kill(rid, child_pid, token)
                kills_this_scan += 1
                child_name = name_by_pid.get(child_pid)
                self._log_fn(
                    "[agy-hung-child] run %s: reaped wedged tool child pid=%d name=%s proof=%s "
                    "cpu_delta_ms=%.1f silence_sec=%.0f (child-only; agent root untouched)"
                    % (rid, child_pid, child_name or "?", proof, float(delta or 0.0), silence)
                )
                _append_line(events_path, {
                    "type": HUNG_CHILD_AUDIT_TYPE,
                    "timestamp": _iso_now(),
                    "run_id": rid,
                    "child_pid": child_pid,
                    "child_name": child_name,
                    "proof": proof,
                    "action": "reaped",
                    "killed": True,
                    "cpu_delta_ms": float(delta or 0.0),
                    "silence_sec": round(float(silence), 1),
                    "identity_verified": token is not None,
                    "tree": {
                        "root_exited": (tree_res or {}).get("root_exited"),
                        "descendants_reaped": (tree_res or {}).get("descendants_reaped"),
                    } if isinstance(tree_res, dict) else None,
                    "note": "hung tool child reaped; agent root and session context untouched",
                })
                result["killed"].append({
                    "run_id": rid,
                    "pid": child_pid,
                    "proof": proof,
                    "cpu_delta_ms": float(delta or 0.0),
                })
        result["ok"] = not result["errors"]
        return result


def start_watchdog_loop(
    stop_event: Any = None,
    *,
    srv: Any = None,
    watchdog: HungChildWatchdog | None = None,
) -> None:
    """Run :meth:`HungChildWatchdog.scan_once` until ``stop_event`` is set.

    Thin loop body for ``server._start_agy_hung_child_watchdog_thread``: scan
    failures are swallowed (a watchdog must never die), and the cadence comes
    from the resolved config. ``stop_event`` is the server's loop-stop event so
    quiesce/unquiesce re-starts the thread through ``loop_starters``.
    """
    wd = watchdog if watchdog is not None else HungChildWatchdog(srv)
    interval = float(wd.config.get("scan_interval_sec") or 30.0)
    while True:
        if stop_event is not None:
            try:
                if stop_event.is_set():
                    break
            except Exception:
                break
        try:
            wd.scan_once()
        except Exception:
            pass  # never let one bad scan kill the watchdog
        try:
            if stop_event is not None:
                if stop_event.wait(interval):
                    break
            else:
                time.sleep(interval)
        except Exception:
            break


_AGY_CONVERSATION_MISSING_MARKERS = (
    "no conversation found",
    "conversation not found",
    "no conversation with",
    "conversation does not exist",
    "unknown conversation",
    "invalid conversation",
    "no session found",
    "session not found",
    "session does not exist",
)
_AGY_CONVERSATION_MISSING_RE = re.compile(
    r"\bno\s+(?:conversation|session)\s+found\b"
    r"|\b(?:conversation|session)\b(?!\s+(?:token|key|cookie|secret|pool|lock)\b).{0,40}?\b(?:not found|does not exist|missing|unknown|invalid)\b"
    r"|\b(?:not found|does not exist|missing|unknown|invalid)\b.{0,40}?\b(?:conversation|session)\b(?!\s+(?:token|key|cookie|secret|pool|lock)\b)",
    re.IGNORECASE,
)


def is_missing_agy_conversation_error(text: Any) -> bool:
    """Return True when AGY output reports a stale/missing conversation ID on resume.

    Matches errors such as ``No conversation found with session ID: <uuid>``
    without triggering on unrelated tool errors like ``file not found`` or
    ``command not found``.
    """
    low = str(text or "").strip().lower()
    if not low:
        return False
    if any(marker in low for marker in _AGY_CONVERSATION_MISSING_MARKERS):
        return True
    return bool(_AGY_CONVERSATION_MISSING_RE.search(low))


def should_retry_agy_resume_fresh(
    *,
    attempted_conv_id: Any,
    already_retried: bool,
    error_text: Any,
    rc: int | None = None,
    got_init: bool = False,
    got_result: bool = False,
    result_is_error: bool = False,
) -> bool:
    """Return True iff a failed AGY resume should clear the stale ID and retry ONCE fresh.

    Never retries more than once, never triggers when no conversation id was
    resumed, and never drops a conversation that completed cleanly.
    """
    if already_retried:
        return False
    if not str(attempted_conv_id or "").strip():
        return False
    if not is_missing_agy_conversation_error(error_text):
        return False
    if got_result and not result_is_error and (rc is None or rc == 0):
        return False
    if got_init and not result_is_error and (rc is None or rc == 0):
        return False
    return True


def build_stale_agy_conv_reset_meta(
    updated_at: str,
    *,
    pid: int | None = None,
    pid_identity: Any = None,
    clear_session_id: bool = True,
) -> dict[str, Any]:
    """Meta update clearing a stale ``agy_conversation_id`` before a single fresh retry."""
    upd: dict[str, Any] = {
        "agy_conversation_id": None,
        "status": "running",
        "exit_code": None,
        "finished_at": None,
        "duration_s": None,
        "turn_started_at": updated_at,
        "updated_at": updated_at,
    }
    if clear_session_id:
        upd["session_id"] = None
    if pid is not None:
        upd["pid"] = pid
    if pid_identity is not None:
        upd["pid_identity"] = pid_identity
    return upd


__all__ = [
    "TERMINAL_STATUSES",
    "RETIRE_AUDIT_TYPE",
    "HUNG_CHILD_AUDIT_TYPE",
    "RETIRE_CONTEXTS",
    "retire_prior_run_tree",
    "reconcile_boot_stale_runs",
    "watchdog_config",
    "HungChildWatchdog",
    "start_watchdog_loop",
    "is_missing_agy_conversation_error",
    "should_retry_agy_resume_fresh",
    "build_stale_agy_conv_reset_meta",
]