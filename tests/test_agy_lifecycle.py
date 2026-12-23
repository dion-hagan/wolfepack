"""Hermetic unit tests for wp-4y0.42 phase 2: agy lifecycle integration.

Covers:
1. ``agy_lifecycle.retire_prior_run_tree`` — stale-tree retirement before
   spawn/resume/switchover/rotation/failover/clear: tracked-ownership kills,
   meta-pid identity/name proofs, in-flight protection (and the ``clear``
   exception), PID-reuse skip, protected-PID skip, dead-pid stale-flag fix,
   retired-run-only state cleanup (meta stamp, approvals, in-flight marker),
   ``events.jsonl`` audit, and ``dry_run``.
2. ``agy_lifecycle.reconcile_boot_stale_runs`` — startup stale-state cleanup:
   dead-pid reconcile through the ``_reconcile_harness_status`` oracle, live
   prior-generation retirement, boot env guard.
3. ``agy_lifecycle.HungChildWatchdog`` — hung-child recovery: sustained-spin
   proof kills (child-only, root protected) versus frozen / spike-then-block /
   unverified-identity warning-only outcomes, silence requirement,
   events-resume / PID-reuse / self-exit abandonment, per-run caps and the
   recovered-pair cooldown, env enable/disable precedence, and the loop body.
4. The additive phase-2 ``agy_reaper`` accessors (registry copies, identity /
   liveness / job-close / CPU wrappers) — phase 1 itself is untouched.

Hermeticity: ``tests._isolation.install_test_sandbox()`` is installed at module
import; every run state lives in a throwaway sandbox subdirectory. Every PID
is a fake (92xxxx range) and every OS-facing operation — enumeration,
liveness, identity, CPU, tree termination, clock, sleep, stat, logging — is
injected. No real host PID is ever inspected or signalled, no real process is
ever killed, and no live home state is touched.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT_DIR / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, get_sandbox_root  # noqa: E402

install_test_sandbox()

import agy_reaper as _reaper  # noqa: E402
import agy_lifecycle as al  # noqa: E402

# Fake PIDs only — never real host PIDs. All OS-facing calls are injected.
RETIRE_PID = 920001
BOOT_DEAD_PID = 921001
BOOT_LIVE_PID = 921002
WD_ROOT_PID = 922001
WD_CHILD_PID = 922002
WD_CHILD2_PID = 922003
ACCESSOR_PID_X = 929101
ACCESSOR_PID_Y = 929102
ACCESSOR_DEAD_1 = 929198
ACCESSOR_DEAD_2 = 929199


# ---------------------------------------------------------------------------
# Test doubles (zero real OS processes)
# ---------------------------------------------------------------------------

class _FakeProc:
    """Duck-typed ``subprocess.Popen`` stand-in: never job-bound, never real."""

    def __init__(self, pid: int):
        self.pid = pid
        self._exit_code = None

    def poll(self):
        return self._exit_code


class _FakeApprovals:
    def __init__(self):
        self.cleared: list[str] = []

    def clear_session(self, session_key, worker_id=None):
        self.cleared.append(str(session_key))


class _FakeSrv:
    """Minimal server-module stand-in with the attributes the lifecycle uses."""

    def __init__(self, runs_dir):
        self.RUNS_DIR = pathlib.Path(str(runs_dir))
        self._ACTIVE_PROVIDER_RUNS: set[str] = set()
        self._APPROVALS = _FakeApprovals()
        self.oracle_status: str | None = None
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _meta_lock_for(self, run_id):
        key = str(run_id or "").strip() or "_default"
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._locks[key] = lock
            return lock

    def _update_harness_meta_atomic(self, meta_path, updates, run_id=None, blocking=True):
        mp = pathlib.Path(str(meta_path))
        with self._meta_lock_for(run_id or mp.stem):
            current: dict = {}
            try:
                with open(str(mp), "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    current = loaded
            except (OSError, ValueError):
                pass
            merged = dict(current)
            if isinstance(updates, dict):
                merged.update(updates)
            tmp = mp.with_name(mp.name + ".test-tmp")
            with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(merged, ensure_ascii=False))
            os.replace(str(tmp), str(mp))

    def _reconcile_harness_status(self, meta_dict, events_path=None, *, canonical_id=None,
                                  warm_info=None, now_ts=None):
        return self.oracle_status


class _FakeStat:
    def __init__(self, mtime):
        self.st_mtime = mtime


class _FakeStopEvent:
    def __init__(self, set_at_start=False, wait_results=()):
        self._set = bool(set_at_start)
        self._wait_results = list(wait_results)
        self.wait_calls = 0

    def is_set(self):
        return self._set

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self._wait_results:
            return bool(self._wait_results.pop(0))
        return False


class _CountingWatchdog(al.HungChildWatchdog):
    def __init__(self, srv):
        super().__init__(srv, config_overrides={"enabled": True, "scan_interval_sec": 0.01})
        self.scans = 0
        self.raise_on_scan = False

    def scan_once(self):
        self.scans += 1
        if self.raise_on_scan:
            raise RuntimeError("boom")
        return {"ok": True}


# ---------------------------------------------------------------------------
# Shared base
# ---------------------------------------------------------------------------

class _LifecycleTestBase(unittest.TestCase):
    def setUp(self):
        install_test_sandbox()
        sandbox = get_sandbox_root()
        self.runs = pathlib.Path(tempfile.mkdtemp(prefix="lifecycle-", dir=str(sandbox)))
        _reaper.reset_tracked_agy_procs()
        self.srv = _FakeSrv(self.runs)
        self.kills: list[int] = []
        self.logs: list[str] = []
        self.addCleanup(_reaper.reset_tracked_agy_procs)
        self.addCleanup(shutil.rmtree, str(self.runs), ignore_errors=True)

    # -- injection doubles ----------------------------------------------------

    def terminate_recorder(self):
        def _term(pid, grace_sec):
            self.kills.append(int(pid))
            return {
                "ok": True, "root_pid": int(pid), "root_exited": True,
                "descendants_total": 0, "descendants_reaped": 0,
                "skipped_pid_reuse": 0, "skipped_protected": 0,
                "stragglers": [], "errors": [],
            }
        return _term

    @staticmethod
    def alive_true(pid):
        return True

    @staticmethod
    def alive_false(pid):
        return False

    def log_recorder(self, msg):
        self.logs.append(msg)

    # -- sandbox state helpers --------------------------------------------------

    def meta_path(self, run_id):
        return self.runs / ("%s.meta.json" % run_id)

    def events_path(self, run_id):
        return self.runs / ("%s.events.jsonl" % run_id)

    def write_meta(self, run_id, **fields):
        data = {"id": run_id, "status": "running", "pid": None, "updated_at": "t0"}
        data.update(fields)
        self.meta_path(run_id).write_text(json.dumps(data), encoding="utf-8")
        return self.meta_path(run_id)

    def read_meta(self, run_id):
        try:
            return json.loads(self.meta_path(run_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write_events(self, run_id, objs=(), mtime_age_sec=None):
        path = self.events_path(run_id)
        with open(str(path), "a", encoding="utf-8", newline="\n") as fh:
            for obj in objs:
                fh.write(json.dumps(obj) + "\n")
        if mtime_age_sec is not None:
            old = time.time() - float(mtime_age_sec)
            os.utime(str(path), (old, old))
        return path

    def read_events(self, run_id):
        out = []
        try:
            text = self.events_path(run_id).read_text(encoding="utf-8")
        except OSError:
            return out
        for line in text.splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return out

    def audit_events(self, run_id, audit_type):
        return [e for e in self.read_events(run_id) if e.get("type") == audit_type]

    def register(self, run_id, pid, proc=None):
        proc = proc if proc is not None else _FakeProc(pid)
        _reaper.register_agy_proc(run_id, proc)
        return proc


# ---------------------------------------------------------------------------
# 1. retire_prior_run_tree
# ---------------------------------------------------------------------------

class TestRetirePriorRunTree(_LifecycleTestBase):
    def test_tracked_stale_entry_killed_and_state_cleared(self):
        rid = "run-a"
        self.register(rid, RETIRE_PID)
        self.write_meta(rid, pid=RETIRE_PID)
        res = al.retire_prior_run_tree(
            rid, context="pre_spawn", srv=self.srv,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(self.kills, [RETIRE_PID])
        self.assertEqual(res["killed_pids"], [RETIRE_PID])
        # Registry entry dropped, job handle closed (fake: no handle -> False).
        self.assertEqual(_reaper.tracked_agy_entries(run_id=rid), [])
        # Meta stamped stopped for the retired run only.
        meta = self.read_meta(rid)
        self.assertEqual(meta["status"], "stopped")
        self.assertEqual(meta["retired_by_lifecycle"], "pre_spawn")
        self.assertIsNone(meta["pid_identity"])
        self.assertIsNone(meta["turn_started_at"])
        self.assertFalse(meta["notify_armed"])
        self.assertTrue(meta.get("finished_at"))
        # Approvals cleared for this run's session key only.
        self.assertEqual(self.srv._APPROVALS.cleared, ["harness:%s" % rid])
        # events.jsonl audit line.
        audits = self.audit_events(rid, al.RETIRE_AUDIT_TYPE)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["context"], "pre_spawn")
        self.assertEqual(audits[0]["killed_pids"], [RETIRE_PID])
        # Visible warning.
        self.assertTrue(any("retired prior tree" in m for m in self.logs))

    def test_in_flight_run_is_protected(self):
        rid = "run-b"
        self.register(rid, RETIRE_PID + 1)
        self.write_meta(rid, pid=RETIRE_PID + 1)
        self.srv._ACTIVE_PROVIDER_RUNS.add("harness:%s" % rid)
        res = al.retire_prior_run_tree(
            rid, context="pre_spawn", srv=self.srv,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [])
        self.assertTrue(any(p["kind"] == "in_flight_run" for p in res["protected"]))
        self.assertEqual(self.read_meta(rid)["status"], "running")
        self.assertEqual(self.srv._APPROVALS.cleared, [])
        self.assertFalse(self.events_path(rid).exists())
        # The tracked entry survives: the current run must not be touched.
        self.assertEqual(len(_reaper.tracked_agy_entries(run_id=rid)), 1)

    def test_terminal_evidence_overrides_in_flight_and_oracle_status_used(self):
        rid = "run-c"
        self.register(rid, RETIRE_PID + 2)
        self.write_meta(rid, pid=RETIRE_PID + 2, exit_code=0)
        self.srv._ACTIVE_PROVIDER_RUNS.add("harness:%s" % rid)
        self.srv.oracle_status = "done"
        res = al.retire_prior_run_tree(
            rid, context="failover", srv=self.srv,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [RETIRE_PID + 2])
        self.assertEqual(self.read_meta(rid)["status"], "done")

    def test_clear_context_bypasses_in_flight_protection(self):
        rid = "run-d"
        self.register(rid, RETIRE_PID + 3)
        self.write_meta(rid, pid=RETIRE_PID + 3)
        self.srv._ACTIVE_PROVIDER_RUNS.add("harness:%s" % rid)
        res = al.retire_prior_run_tree(
            rid, context="clear", srv=self.srv,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [RETIRE_PID + 3])
        self.assertEqual(self.read_meta(rid)["status"], "stopped")
        # In-flight marker discarded for the retired run.
        self.assertNotIn("harness:%s" % rid, self.srv._ACTIVE_PROVIDER_RUNS)

    def test_untracked_meta_pid_killed_with_identity_token_proof(self):
        rid = "run-e"
        self.write_meta(rid, pid=RETIRE_PID + 4, pid_identity=555)
        res = al.retire_prior_run_tree(
            rid, context="rotation", srv=self.srv,
            _alive_fn=self.alive_true, _identity_fn=lambda pid: 555,
            _terminate_tree_fn=self.terminate_recorder(), _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [RETIRE_PID + 4])
        self.assertEqual(self.read_meta(rid)["status"], "stopped")
        self.assertEqual(res["killed_pids"], [RETIRE_PID + 4])

    def test_untracked_meta_pid_skipped_on_reuse(self):
        rid = "run-f"
        self.write_meta(rid, pid=RETIRE_PID + 5, pid_identity=555)
        res = al.retire_prior_run_tree(
            rid, context="rotation", srv=self.srv,
            _alive_fn=self.alive_true, _identity_fn=lambda pid: 999,
            _terminate_tree_fn=self.terminate_recorder(), _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "skipped_pid_reuse" for s in res["skipped"]))
        # Conservative: the stale flag is left alone when the PID is unverified.
        self.assertEqual(self.read_meta(rid)["status"], "running")

    def test_untracked_meta_pid_name_proof_when_no_token(self):
        rid = "run-g"
        self.write_meta(rid, pid=RETIRE_PID + 6)  # no pid_identity (pre-phase-2 meta)
        rows_agy = [{"pid": RETIRE_PID + 6, "ppid": os.getpid(), "name": "agy.exe",
                     "age_sec": 300, "memory_mb": 20.0}]
        res = al.retire_prior_run_tree(
            rid, context="failover", srv=self.srv,
            _alive_fn=self.alive_true, _identity_fn=lambda pid: None,
            _snapshot_fn=lambda: rows_agy,
            _terminate_tree_fn=self.terminate_recorder(), _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [RETIRE_PID + 6])

        # Foreign process name: no proof, no kill.
        rid2 = "run-g2"
        self.write_meta(rid2, pid=RETIRE_PID + 7)
        rows_other = [{"pid": RETIRE_PID + 7, "ppid": os.getpid(), "name": "notepad.exe",
                       "age_sec": 300, "memory_mb": 5.0}]
        res2 = al.retire_prior_run_tree(
            rid2, context="failover", srv=self.srv,
            _alive_fn=self.alive_true, _identity_fn=lambda pid: None,
            _snapshot_fn=lambda: rows_other,
            _terminate_tree_fn=self.terminate_recorder(), _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [RETIRE_PID + 6])  # unchanged
        self.assertTrue(any(s["kind"] == "skipped_no_proof" for s in res2["skipped"]))

        # Snapshot unavailable: no proof, no kill.
        rid3 = "run-g3"
        self.write_meta(rid3, pid=RETIRE_PID + 8)
        res3 = al.retire_prior_run_tree(
            rid3, context="failover", srv=self.srv,
            _alive_fn=self.alive_true, _identity_fn=lambda pid: None,
            _snapshot_fn=lambda: [],
            _terminate_tree_fn=self.terminate_recorder(), _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [RETIRE_PID + 6])
        self.assertTrue(any(s["kind"] == "skipped_no_proof" for s in res3["skipped"]))

    def test_dead_meta_pid_fixes_stale_running_flag_only(self):
        rid = "run-h"
        self.write_meta(rid, pid=RETIRE_PID + 9)
        res = al.retire_prior_run_tree(
            rid, context="boot", srv=self.srv,
            _alive_fn=self.alive_false, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [])
        self.assertTrue(any(a["kind"] == "stale_running_flag" for a in res["actions"]))
        meta = self.read_meta(rid)
        self.assertEqual(meta["status"], "stopped")
        self.assertEqual(self.srv._APPROVALS.cleared, ["harness:%s" % rid])
        self.assertEqual(len(self.audit_events(rid, al.RETIRE_AUDIT_TYPE)), 1)

    def test_other_runs_tracked_pid_is_protected(self):
        self.register("other-run", RETIRE_PID + 10)
        rid = "run-j"
        self.write_meta(rid, pid=RETIRE_PID + 10)  # meta records another run's live pid
        res = al.retire_prior_run_tree(
            rid, context="failover", srv=self.srv,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "protected_pid" for s in res["skipped"]))
        self.assertEqual(len(_reaper.tracked_agy_entries(run_id="other-run")), 1)

    def test_dry_run_touches_nothing(self):
        rid = "run-k"
        self.register(rid, RETIRE_PID + 11)
        self.write_meta(rid, pid=RETIRE_PID + 11)
        res = al.retire_prior_run_tree(
            rid, context="pre_spawn", srv=self.srv, dry_run=True,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(self.kills, [])
        self.assertTrue(any(a["kind"] == "would_terminate" for a in res["actions"]))
        self.assertEqual(self.read_meta(rid)["status"], "running")
        self.assertEqual(self.srv._APPROVALS.cleared, [])
        self.assertFalse(self.events_path(rid).exists())
        self.assertEqual(len(_reaper.tracked_agy_entries(run_id=rid)), 1)

    def test_canonical_id_input_is_normalized(self):
        rid = "run-l"
        self.register(rid, RETIRE_PID + 12)
        self.write_meta(rid, pid=RETIRE_PID + 12)
        res = al.retire_prior_run_tree(
            "harness:%s" % rid, context="rotation", srv=self.srv,
            _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
            _log_fn=self.log_recorder,
        )
        self.assertEqual(res["run_id"], rid)
        self.assertEqual(self.srv._APPROVALS.cleared, ["harness:%s" % rid])

    def test_meta_lock_is_reentrant_safe(self):
        rid = "run-m"
        self.register(rid, RETIRE_PID + 13)
        self.write_meta(rid, pid=RETIRE_PID + 13)
        # The caller (thread_rotation) may already hold the per-run lock.
        with self.srv._meta_lock_for(rid):
            res = al.retire_prior_run_tree(
                rid, context="rotation", srv=self.srv,
                _alive_fn=self.alive_true, _terminate_tree_fn=self.terminate_recorder(),
                _log_fn=self.log_recorder,
            )
        self.assertEqual(self.kills, [RETIRE_PID + 13])
        self.assertEqual(self.read_meta(rid)["status"], "stopped")

    def test_unknown_context_falls_back_to_manual(self):
        rid = "run-n"
        self.write_meta(rid, pid=None)
        res = al.retire_prior_run_tree(rid, context="nonsense", srv=self.srv)
        self.assertEqual(res["context"], "manual")

    def test_missing_run_id_is_rejected(self):
        res = al.retire_prior_run_tree("", srv=self.srv)
        self.assertFalse(res["ok"])
        self.assertIn("missing_run_id", res["errors"])


# ---------------------------------------------------------------------------
# 2. reconcile_boot_stale_runs (startup stale-state cleanup)
# ---------------------------------------------------------------------------

class TestReconcileBootStaleRuns(_LifecycleTestBase):
    def setUp(self):
        super().setUp()
        # The sandbox disables the boot sweep by default — and the guard also
        # honours the host-sweep switch. These tests exercise the reconcile
        # path directly, so clear both guards and restore them afterwards.
        old_boot = os.environ.get("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP")
        old_host = os.environ.get("WOLFEDEN_DISABLE_AGY_HOST_SWEEP")

        def _restore():
            if old_boot is None:
                os.environ.pop("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP", None)
            else:
                os.environ["WOLFEDEN_DISABLE_AGY_BOOT_SWEEP"] = old_boot
            if old_host is None:
                os.environ.pop("WOLFEDEN_DISABLE_AGY_HOST_SWEEP", None)
            else:
                os.environ["WOLFEDEN_DISABLE_AGY_HOST_SWEEP"] = old_host
        self.addCleanup(_restore)
        os.environ.pop("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP", None)
        os.environ.pop("WOLFEDEN_DISABLE_AGY_HOST_SWEEP", None)

    def test_dead_pid_running_meta_reconciled_via_oracle(self):
        rid = "boot-1"
        self.write_meta(rid, pid=BOOT_DEAD_PID)
        res = al.reconcile_boot_stale_runs(
            self.runs, self.srv, _alive_fn=self.alive_false,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["scanned"], 1)
        self.assertEqual(res["reconciled"], [{"run_id": rid, "status": "stopped"}])
        meta = self.read_meta(rid)
        self.assertEqual(meta["status"], "stopped")
        self.assertTrue(meta.get("reconciled_by_boot_sweep"))
        self.assertEqual(self.srv._APPROVALS.cleared, ["harness:%s" % rid])
        audits = self.audit_events(rid, al.RETIRE_AUDIT_TYPE)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["context"], "boot")

    def test_oracle_terminal_status_is_preferred(self):
        rid = "boot-1b"
        self.write_meta(rid, pid=BOOT_DEAD_PID)
        self.srv.oracle_status = "done"
        res = al.reconcile_boot_stale_runs(
            self.runs, self.srv, _alive_fn=self.alive_false,
        )
        self.assertEqual(res["reconciled"], [{"run_id": rid, "status": "done"}])
        self.assertEqual(self.read_meta(rid)["status"], "done")

    def test_live_untracked_prior_generation_is_retired(self):
        rid = "boot-2"
        self.write_meta(rid, pid=BOOT_LIVE_PID, pid_identity=777)
        res = al.reconcile_boot_stale_runs(
            self.runs, self.srv,
            _alive_fn=lambda pid: int(pid) == BOOT_LIVE_PID,
            _identity_fn=lambda pid: 777,
            _terminate_tree_fn=self.terminate_recorder(),
        )
        self.assertEqual(self.kills, [BOOT_LIVE_PID])
        self.assertEqual(res["retired"], [{"run_id": rid, "killed_pids": [BOOT_LIVE_PID]}])
        self.assertEqual(self.read_meta(rid)["status"], "stopped")

    def test_live_pid_token_mismatch_is_skipped(self):
        rid = "boot-3"
        self.write_meta(rid, pid=BOOT_LIVE_PID, pid_identity=777)
        res = al.reconcile_boot_stale_runs(
            self.runs, self.srv,
            _alive_fn=self.alive_true,
            _identity_fn=lambda pid: 888,
            _terminate_tree_fn=self.terminate_recorder(),
        )
        self.assertEqual(self.kills, [])
        self.assertTrue(any("skipped_pid_reuse" in s.get("kinds", ()) for s in res["skipped"]))
        self.assertEqual(self.read_meta(rid)["status"], "running")

    def test_in_flight_boot_run_is_protected(self):
        rid = "boot-4"
        self.write_meta(rid, pid=BOOT_LIVE_PID)
        self.srv._ACTIVE_PROVIDER_RUNS.add("harness:%s" % rid)
        res = al.reconcile_boot_stale_runs(
            self.runs, self.srv,
            _alive_fn=self.alive_true,
            _terminate_tree_fn=self.terminate_recorder(),
        )
        self.assertEqual(self.kills, [])
        self.assertEqual(self.read_meta(rid)["status"], "running")
        self.assertIn("harness:%s" % rid, self.srv._ACTIVE_PROVIDER_RUNS)

    def test_boot_env_guard(self):
        rid = "boot-5"
        self.write_meta(rid, pid=BOOT_DEAD_PID)
        os.environ["WOLFEDEN_DISABLE_AGY_BOOT_SWEEP"] = "1"
        self.addCleanup(os.environ.pop, "WOLFEDEN_DISABLE_AGY_BOOT_SWEEP", None)
        res = al.reconcile_boot_stale_runs(self.runs, self.srv, _alive_fn=self.alive_false)
        self.assertTrue(res.get("skipped_env"))
        self.assertEqual(res["scanned"], 0)
        res2 = al.reconcile_boot_stale_runs(
            self.runs, self.srv, respect_env=False, _alive_fn=self.alive_false,
        )
        self.assertNotIn("skipped_env", res2)
        self.assertEqual(res2["scanned"], 1)

    def test_non_running_metas_and_missing_dir(self):
        self.write_meta("boot-6", status="done", pid=BOOT_DEAD_PID)
        res = al.reconcile_boot_stale_runs(
            self.runs, self.srv, _alive_fn=self.alive_false,
        )
        self.assertEqual(res["scanned"], 1)
        self.assertEqual(res["reconciled"], [])
        self.assertEqual(self.read_meta("boot-6")["status"], "done")

        missing = al.reconcile_boot_stale_runs(
            self.runs / "nope", self.srv, _alive_fn=self.alive_false,
        )
        self.assertFalse(missing["ok"])
        self.assertIn("runs_dir_missing", missing["errors"])


# ---------------------------------------------------------------------------
# 3. HungChildWatchdog (hung-child recovery)
# ---------------------------------------------------------------------------

class TestHungChildWatchdog(_LifecycleTestBase):
    def setUp(self):
        super().setUp()
        os.environ["WOLFEDEN_AGY_HUNG_CHILD_RECOVERY"] = "1"
        self.addCleanup(os.environ.pop, "WOLFEDEN_AGY_HUNG_CHILD_RECOVERY", None)

    def make_watchdog(self, run_id, *, events_age_sec=300.0, cpus=None,
                      token=42, child_name="cmd.exe", child2=None,
                      alive_pids=(WD_ROOT_PID, WD_CHILD_PID), **overrides):
        """Wire a silent run: tracked root, old events file, fake process rows."""
        self.write_meta(run_id, pid=WD_ROOT_PID)
        self.write_events(run_id, [{"type": "assistant", "text": "working"}],
                         mtime_age_sec=events_age_sec)
        self.register(run_id, WD_ROOT_PID)
        rows = [
            {"pid": WD_ROOT_PID, "ppid": os.getpid(), "name": "agy.exe",
             "age_sec": 900, "memory_mb": 50.0},
            {"pid": WD_CHILD_PID, "ppid": WD_ROOT_PID, "name": child_name,
             "age_sec": 300, "memory_mb": 20.0},
        ]
        if child2 is not None:
            rows.append({"pid": child2, "ppid": WD_ROOT_PID, "name": "bash.exe",
                         "age_sec": 200, "memory_mb": 8.0})
        cpu_sequence = list(cpus) if cpus is not None else [100.0] * 3

        def counting_cpu_fn(pid):
            idx = min(len(counting_cpu_fn.seen), len(cpu_sequence) - 1)
            counting_cpu_fn.seen.append(pid)
            return cpu_sequence[idx]
        counting_cpu_fn.seen = []
        return al.HungChildWatchdog(
            self.srv,
            runs_dir=self.runs,
            config_overrides=overrides or None,
            _snapshot_fn=lambda: rows,
            _alive_fn=lambda pid: int(pid) in {int(p) for p in alive_pids},
            _identity_fn=lambda pid: token,
            _cpu_fn=counting_cpu_fn,
            _terminate_tree_fn=self.terminate_recorder(),
            _now_fn=time.time,
            _monotonic_fn=lambda: 1000.0,
            _sleep_fn=lambda s: None,
            _log_fn=self.log_recorder,
        )

    def test_frozen_child_warned_not_killed(self):
        # Frozen (zero CPU) + a silent run is NOT kill evidence: a legitimate
        # waiter (prompt / network / sleep) looks exactly like this. The
        # watchdog must warn + audit, never reap.
        wd = self.make_watchdog("wd-1", cpus=[100.0, 100.0, 100.0])
        res = wd.scan_once()
        self.assertTrue(res["ok"])
        self.assertEqual(self.kills, [])  # nothing reaped
        self.assertEqual(res["killed"], [])
        # The agent root is untouched: still tracked, never signalled.
        self.assertEqual(len(_reaper.tracked_agy_entries(run_id="wd-1")), 1)
        # Visible warning naming the proof; audit line marked action=warned.
        self.assertTrue(any("[agy-hung-child]" in m and "frozen" in m
                            and "NOT reaped" in m for m in self.logs))
        audits = self.audit_events("wd-1", al.HUNG_CHILD_AUDIT_TYPE)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["child_pid"], WD_CHILD_PID)
        self.assertEqual(audits[0]["proof"], "frozen")
        self.assertEqual(audits[0]["action"], "warned")
        self.assertFalse(audits[0]["killed"])
        self.assertIn("agent root", audits[0]["note"])
        self.assertEqual(self.read_meta("wd-1")["status"], "running")
        warned = [s for s in res["skipped"]
                  if s["kind"] == "warning_only" and s["pid"] == WD_CHILD_PID]
        self.assertEqual(len(warned), 1)
        self.assertEqual(warned[0]["proof"], "frozen")

    def test_burn_then_block_is_not_a_sustained_spin(self):
        # One CPU spike then a flat block is not a wedged spinner: it may be
        # a worker that finished a phase and is now waiting. Warning only.
        wd = self.make_watchdog("wd-12", cpus=[0.0, 6000.0, 6000.0])
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertEqual(res["killed"], [])
        warned = [s for s in res["skipped"] if s["kind"] == "warning_only"]
        self.assertEqual(len(warned), 1)
        self.assertEqual(warned[0]["proof"], "burned")
        audits = self.audit_events("wd-12", al.HUNG_CHILD_AUDIT_TYPE)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["action"], "warned")
        self.assertEqual(audits[0]["proof"], "burned")
        self.assertFalse(audits[0]["killed"])

    def test_unknown_identity_is_never_killed(self):
        # Sustained spin CPU but no readable identity token: never killed —
        # a kill requires a verified identity, not just CPU evidence.
        wd = self.make_watchdog("wd-13", cpus=[0.0, 3000.0, 6000.0], token=None)
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertEqual(res["killed"], [])
        warned = [s for s in res["skipped"] if s["kind"] == "warning_only"]
        self.assertEqual(len(warned), 1)
        self.assertEqual(warned[0]["reason"], "identity_unverified")
        audits = self.audit_events("wd-13", al.HUNG_CHILD_AUDIT_TYPE)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["action"], "warned")
        self.assertFalse(audits[0]["identity_verified"])
        self.assertEqual(self.read_meta("wd-13")["status"], "running")

    def test_spinning_child_reaped(self):
        wd = self.make_watchdog("wd-2", cpus=[0.0, 3000.0, 6000.0])
        res = wd.scan_once()
        self.assertEqual(self.kills, [WD_CHILD_PID])
        self.assertEqual(res["killed"][0]["proof"], "spinning")
        self.assertEqual(res["killed"][0]["cpu_delta_ms"], 6000.0)

    def test_healthy_busy_child_untouched(self):
        # Some CPU activity, but far below the spin threshold: no proof.
        wd = self.make_watchdog("wd-3", cpus=[100.0, 150.0, 200.0])
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "no_proof" for s in res["skipped"]))

    def test_fresh_events_skip_the_run_entirely(self):
        def exploding_cpu(pid):
            raise AssertionError("cpu must not be sampled while events are fresh")
        wd = self.make_watchdog("wd-4", events_age_sec=5.0)
        wd._cpu_fn = exploding_cpu
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertEqual(res["candidates"], 0)

    def test_root_is_never_a_candidate(self):
        # Root itself looks frozen; only the child may be reaped.
        wd = self.make_watchdog("wd-5", cpus=[7.0, 7.0, 7.0], alive_pids=(WD_ROOT_PID,))
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "child_exited_or_sample_failed" for s in res["skipped"]))

    def test_events_resuming_during_proof_abandons(self):
        wd = self.make_watchdog("wd-6", cpus=[100.0, 100.0, 100.0])
        stale = self.events_path("wd-6")
        old_mtime = os.stat(str(stale)).st_mtime
        calls = {"n": 0}

        def flipping_stat(path):
            # Call 1: run-level silence check; call 2: per-candidate baseline;
            # call 3: post-sample re-check — events grew during the window.
            calls["n"] += 1
            if calls["n"] <= 2:
                return _FakeStat(old_mtime)
            return _FakeStat(time.time())
        wd._stat_fn = flipping_stat
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "events_resumed" for s in res["skipped"]))

    def test_pid_reuse_during_proof_abandons(self):
        wd = self.make_watchdog("wd-7", cpus=[100.0, 100.0, 100.0])
        tokens = [42, 42, 99]

        def flipping_identity(pid):
            idx = min(len(flipping_identity.seen), len(tokens) - 1)
            flipping_identity.seen.append(pid)
            return tokens[idx]
        flipping_identity.seen = []
        wd._identity_fn = flipping_identity
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "no_proof" for s in res["skipped"]))

    def test_child_exiting_mid_proof_is_not_killed(self):
        wd = self.make_watchdog("wd-8", cpus=[100.0, 100.0, 100.0])
        alives = [True, True, False]

        def dying_alive(pid):
            idx = min(len(dying_alive.seen), len(alives) - 1)
            dying_alive.seen.append(pid)
            return alives[idx]
        dying_alive.seen = []
        wd._alive_fn = dying_alive
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertTrue(any(s["kind"] == "child_exited_or_sample_failed" for s in res["skipped"]))

    # Sustained-spin CPU sequence: every consecutive sample triple must show
    # positive progress >= spin_ms, so the shared counting CPU fn yields a
    # spinning proof on the second scan (wd-9) and for the second child
    # (wd-10) as well.
    _SPIN_CPUS = [0.0, 3000.0, 6000.0, 9000.0, 12000.0, 15000.0]

    def test_same_pair_is_never_reaped_twice(self):
        wd = self.make_watchdog("wd-9", cpus=self._SPIN_CPUS)
        first = wd.scan_once()
        self.assertEqual(len(first["killed"]), 1)
        # The audit line appended during the reap refreshed the events mtime;
        # age it again so the second scan re-enters the proof path.
        old = time.time() - 300.0
        os.utime(str(self.events_path("wd-9")), (old, old))
        second = wd.scan_once()
        self.assertEqual(second["killed"], [])
        self.assertTrue(any(s["kind"] == "kill_capped" for s in second["skipped"]))

    def test_per_run_kill_cap(self):
        wd = self.make_watchdog(
            "wd-10", child2=WD_CHILD2_PID, cpus=self._SPIN_CPUS,
            alive_pids=(WD_ROOT_PID, WD_CHILD_PID, WD_CHILD2_PID),
            max_kills_per_run=1,
        )
        res = wd.scan_once()
        self.assertEqual(len(res["killed"]), 1)
        self.assertEqual(res["killed"][0]["pid"], WD_CHILD_PID)
        self.assertTrue(any(s["kind"] == "kill_capped" for s in res["skipped"]))

    def test_non_running_meta_is_skipped(self):
        wd = self.make_watchdog("wd-11", cpus=[100.0, 100.0, 100.0])
        self.write_meta("wd-11", status="done", pid=WD_ROOT_PID)
        res = wd.scan_once()
        self.assertEqual(self.kills, [])
        self.assertEqual(res["runs_scanned"], 1)

    def test_start_watchdog_loop_respects_stop_event(self):
        srv = self.srv
        wd = _CountingWatchdog(srv)
        ev = _FakeStopEvent(set_at_start=True)
        al.start_watchdog_loop(ev, watchdog=wd)
        self.assertEqual(wd.scans, 0)

        wd2 = _CountingWatchdog(srv)
        ev2 = _FakeStopEvent(wait_results=[True])  # scan once, then stop
        al.start_watchdog_loop(ev2, watchdog=wd2)
        self.assertEqual(wd2.scans, 1)
        self.assertEqual(ev2.wait_calls, 1)

    def test_loop_survives_a_raising_scan(self):
        wd = _CountingWatchdog(self.srv)
        wd.raise_on_scan = True
        ev = _FakeStopEvent(wait_results=[True])
        al.start_watchdog_loop(ev, watchdog=wd)  # must not raise
        self.assertEqual(wd.scans, 1)


class TestWatchdogConfig(unittest.TestCase):
    def test_dedicated_enable_wins_over_host_sweep_guard(self):
        old_host = os.environ.get("WOLFEDEN_DISABLE_AGY_HOST_SWEEP")
        old_rec = os.environ.get("WOLFEDEN_AGY_HUNG_CHILD_RECOVERY")
        try:
            os.environ["WOLFEDEN_DISABLE_AGY_HOST_SWEEP"] = "1"
            os.environ.pop("WOLFEDEN_AGY_HUNG_CHILD_RECOVERY", None)
            self.assertFalse(al.watchdog_config()["enabled"])
            os.environ["WOLFEDEN_AGY_HUNG_CHILD_RECOVERY"] = "1"
            self.assertTrue(al.watchdog_config()["enabled"])
            os.environ["WOLFEDEN_AGY_HUNG_CHILD_RECOVERY"] = "0"
            self.assertFalse(al.watchdog_config()["enabled"])
        finally:
            if old_host is None:
                os.environ.pop("WOLFEDEN_DISABLE_AGY_HOST_SWEEP", None)
            else:
                os.environ["WOLFEDEN_DISABLE_AGY_HOST_SWEEP"] = old_host
            if old_rec is None:
                os.environ.pop("WOLFEDEN_AGY_HUNG_CHILD_RECOVERY", None)
            else:
                os.environ["WOLFEDEN_AGY_HUNG_CHILD_RECOVERY"] = old_rec

    def test_env_numeric_overrides_and_instance_precedence(self):
        old = os.environ.get("WOLFEDEN_AGY_HUNG_CHILD_SILENCE_SEC")
        try:
            os.environ["WOLFEDEN_AGY_HUNG_CHILD_SILENCE_SEC"] = "45"
            cfg = al.watchdog_config()
            self.assertEqual(cfg["silence_sec"], 45.0)
            cfg2 = al.watchdog_config({"silence_sec": 10})
            self.assertEqual(cfg2["silence_sec"], 10.0)
            os.environ["WOLFEDEN_AGY_HUNG_CHILD_SILENCE_SEC"] = "not-a-number"
            self.assertEqual(al.watchdog_config()["silence_sec"],
                             al._DEFAULT_WATCHDOG_CONFIG["silence_sec"])
        finally:
            if old is None:
                os.environ.pop("WOLFEDEN_AGY_HUNG_CHILD_SILENCE_SEC", None)
            else:
                os.environ["WOLFEDEN_AGY_HUNG_CHILD_SILENCE_SEC"] = old


# ---------------------------------------------------------------------------
# 4. Additive phase-2 agy_reaper accessors (phase 1 untouched)
# ---------------------------------------------------------------------------

class TestReaperPhase2Accessors(_LifecycleTestBase):
    def test_tracked_agy_entries_filter_and_copies(self):
        proc_x = self.register("run-x", ACCESSOR_PID_X)
        self.register("run-y", ACCESSOR_PID_Y)
        all_entries = _reaper.tracked_agy_entries()
        self.assertEqual(len(all_entries), 2)
        only_x = _reaper.tracked_agy_entries(run_id="run-x")
        self.assertEqual(len(only_x), 1)
        self.assertEqual(only_x[0]["pid"], ACCESSOR_PID_X)
        self.assertIs(only_x[0]["proc"], proc_x)
        # Copies: mutating the returned dict never touches the registry.
        only_x[0]["pid"] = -1
        self.assertEqual(_reaper.tracked_agy_entries(run_id="run-x")[0]["pid"], ACCESSOR_PID_X)
        # Unregister by identity removes exactly that entry.
        self.assertTrue(_reaper.unregister_agy_proc("run-x", proc_x))
        self.assertEqual(_reaper.tracked_agy_entries(run_id="run-x"), [])
        self.assertEqual(len(_reaper.tracked_agy_entries(run_id="run-y")), 1)

    def test_safe_none_and_dead_pid_wrappers(self):
        self.assertIsNone(_reaper.pid_identity_token(None))
        self.assertIsNone(_reaper.pid_identity_token(-5))
        self.assertFalse(_reaper.process_alive(None))
        self.assertFalse(_reaper.process_alive(0))
        self.assertFalse(_reaper.process_alive(-1))
        self.assertFalse(_reaper.close_job_for_pid(None))
        self.assertFalse(_reaper.close_job_for_pid(ACCESSOR_DEAD_2))
        self.assertIsNone(_reaper.pid_cpu_ms(None))
        self.assertIsNone(_reaper.pid_cpu_ms(0))

    def test_cpu_and_identity_on_fake_dead_pids_never_raise(self):
        # Fake PIDs are not real host processes: both wrappers must degrade to
        # None (no evidence) on every platform rather than raise.
        self.assertIn(_reaper.pid_cpu_ms(ACCESSOR_DEAD_1), (None, float))
        self.assertIn(_reaper.pid_identity_token(ACCESSOR_DEAD_1), (None, int))

    def test_all_exports(self):
        for name in ("tracked_agy_entries", "pid_identity_token", "process_alive",
                     "close_job_for_pid", "process_snapshot", "pid_cpu_ms"):
            self.assertIn(name, _reaper.__all__)
            self.assertTrue(callable(getattr(_reaper, name)))


if __name__ == "__main__":
    unittest.main(verbosity=2)