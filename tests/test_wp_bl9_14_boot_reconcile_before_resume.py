"""Hermetic regression tests for wp-bl9.14: reconcile stale prior-generation runs
BEFORE Pulse auto-resume evaluates session busy state.

The incident (brg_185a7fb490, 06:00 PT deploy): at server boot the Pulse
auto-resume ran at 14:00:35Z while ``reconcile_boot_stale_runs`` only ran at
14:00:41Z on the fire-and-forget boot-sweep thread. A stale prior-generation
``agy`` Den Lead run still carried ``status: "running"`` in its ``meta.json``,
so ``_is_session_busy`` reported the seat busy and auto-resume skipped waking
it — the Den Lead stayed dark after the restart.

The fix under test: ``server._reconcile_boot_stale_runs_once()`` — a once-only,
never-raises gate around ``agy_lifecycle.reconcile_boot_stale_runs`` — is called
from (1) the boot sweep thread (shared event, explicit ``srv`` binding), (2) the
async boot runner (``_trigger_boot_auto_resume_async``), and (3) the sync
activation branch of ``_activate_background_services``, always BEFORE
``_pulse.run_boot_auto_resume`` touches the busy check.

Hermeticity: ``tests._isolation.install_test_sandbox()`` is installed at module
import; every state path lives in a throwaway sandbox. Run ids stay in the fake
900xx range used across the agy suite; BOOT_DEAD_PID follows the test_agy_lifecycle
convention (a pid that is dead on any sane host). Liveness for the "genuinely
live" cases is a real spawned process (cmd.exe ping / sleep), never a fake pid,
and the host process snapshot is stubbed only where the name proof must fail.

``_BOOT_RECONCILE_DONE`` is process-global: every test clears it in setUp and
RESTORES its original state in cleanup, so a later file in the same run (e.g.
test_agy_lifecycle_hook_wiring's sweep-thread recorder, which does not clear the
event itself) still sees the pristine boot state.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT_DIR / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import agy_lifecycle as _al  # noqa: E402
import den_inbox_wake as _den_inbox_wake  # noqa: E402
import pulse as _pulse  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import server as _server  # noqa: E402

# Same convention as tests/test_agy_lifecycle.py: dead on any sane host.
BOOT_DEAD_PID = 921001


def _now_iso() -> str:
    """UTC ISO-8601 timestamp in the exact format the busy-check grace window parses."""
    return _server._iso(_server._utcnow())


class _Recorder:
    """Call recorder with an optional pre-record delay and a fixed return value."""

    def __init__(self, result=None, delay: float = 0.0):
        self.calls: list[tuple[tuple, dict]] = []
        self.result = {"ok": True} if result is None else result
        self.delay = float(delay)

    def __call__(self, *args, **kwargs):
        if self.delay:
            time.sleep(self.delay)
        self.calls.append((args, kwargs))
        return self.result


def _spawn_sleeper():
    """Spawn a real long-lived process so liveness checks hit the OS, not a fake.

    cmd.exe ping on Windows, sleep elsewhere; returns None when spawning is
    impossible (the caller skips the test).
    """
    try:
        if os.name == "nt":
            return subprocess.Popen(
                ["cmd.exe", "/c", "ping", "-n", "60", "-w", "1000", "127.0.0.1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return subprocess.Popen(
            ["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Shared sandbox base
# ---------------------------------------------------------------------------

class _BootReconcileTestBase(unittest.TestCase):
    """Per-test tmp runs dir + resume manifest + pristine gate/process state."""

    def setUp(self):
        super().setUp()
        self._saved_env: dict[str, str | None] = {}
        for key in ("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP", "WOLFEDEN_DISABLE_AGY_HOST_SWEEP"):
            # The sandbox disables both by default; reconcile and the sweep
            # thread must actually run for these tests.
            self._saved_env[key] = os.environ.get(key)
            os.environ[key] = "0"
        self._saved_env["WOLFEPACK_PENDING_RESTART_RESUME_PATH"] = os.environ.get(
            "WOLFEPACK_PENDING_RESTART_RESUME_PATH"
        )
        os.environ.pop("WOLFEPACK_PENDING_RESTART_RESUME_PATH", None)

        # _BOOT_RECONCILE_DONE is process-global and shared with other suites:
        # clear for a pristine boot, restore the original state afterwards.
        ev = _server._BOOT_RECONCILE_DONE
        self._recon_was_set = ev.is_set()
        ev.clear()

        # Defensive: no in-flight provider markers may leak between tests.
        prior_active = set(_server._ACTIVE_PROVIDER_RUNS)
        _server._ACTIVE_PROVIDER_RUNS.clear()

        self._tmp = tempfile.TemporaryDirectory(prefix="wp-bl9-14-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.resume_path = self.tmp / "pending-restart-resume.json"

        self._patchers = [
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_restart_drain, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
        ]
        for p in self._patchers:
            p.start()
        _restart_drain.reset_drain_state()

        def _restore():
            ev.set() if self._recon_was_set else ev.clear()
            _server._ACTIVE_PROVIDER_RUNS.clear()
            _server._ACTIVE_PROVIDER_RUNS.update(prior_active)
            _restart_drain.reset_drain_state()
            for p in reversed(self._patchers):
                try:
                    p.stop()
                except Exception:
                    pass
            for key, old in self._saved_env.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old
            self._tmp.cleanup()

        self.addCleanup(_restore)

    # --- fixtures ----------------------------------------------------------

    def write_meta(self, rid: str, *, pid, status: str = "running",
                   updated_at: str | None = None, **extra) -> dict:
        meta = {
            "run_id": rid,
            "status": status,
            "pid": pid,
            "started_at": _now_iso(),
            "updated_at": updated_at or _now_iso(),
        }
        meta.update(extra)
        (self.runs_dir / ("%s.meta.json" % rid)).write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        return meta

    def read_meta(self, rid: str) -> dict:
        return json.loads(
            (self.runs_dir / ("%s.meta.json" % rid)).read_text(encoding="utf-8")
        )

    def write_manifest(self, threads: list[dict], **extra) -> dict:
        rec = {
            "saved_at": _now_iso(),
            "previous_pid": os.getpid(),
            "mode": "graceful",
            "drain_mode": "den_lead",
            "force": False,
            "reason": "Test restart",
            "affected_project_ids": [],
            "affected_projects": [],
            "active_runs_at_restart": [],
            "source": "api",
            "auto_resume_threads": threads,
            "auto_resume_consumed": False,
        }
        rec.update(extra)
        self.resume_path.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
        return rec

    def read_manifest(self) -> dict:
        return json.loads(self.resume_path.read_text(encoding="utf-8"))

    @staticmethod
    def thread_entry(tid: str, project_id: str = "proj-alpha",
                     handle: str = "torin", role: str = "alpha") -> dict:
        return {
            "project_id": project_id,
            "project_slug": "alpha-app",
            "project_name": "Alpha App",
            "lead_thread_id": tid,
            "lead_alpha_handle": handle,
            "active_run_ids": [],
            "role": role,
        }


# ---------------------------------------------------------------------------
# A. The gate helper itself: once-only, correctly bound, never raises
# ---------------------------------------------------------------------------

class TestReconcileGateHelper(_BootReconcileTestBase):
    def test_gate_runs_reconcile_once_with_the_live_server_module_bound(self):
        rec = _Recorder(result={"ok": True, "scanned": 0})
        with mock.patch.object(_al, "reconcile_boot_stale_runs", side_effect=rec):
            first = _server._reconcile_boot_stale_runs_once()
            second = _server._reconcile_boot_stale_runs_once()
        self.assertEqual(first, {"ok": True, "scanned": 0})
        self.assertIsNone(second)  # at-most-once per process
        self.assertEqual(len(rec.calls), 1)
        args, kwargs = rec.calls[0]
        self.assertEqual(pathlib.Path(str(args[0])), self.runs_dir)
        # server.py also runs as __main__: the binding must be the live module.
        self.assertIs(kwargs.get("srv"), _server)
        self.assertTrue(_server._BOOT_RECONCILE_DONE.is_set())

    def test_gate_honours_an_explicit_srv_binding(self):
        rec = _Recorder()
        sentinel = object()
        with mock.patch.object(_al, "reconcile_boot_stale_runs", side_effect=rec):
            _server._reconcile_boot_stale_runs_once(srv=sentinel)
        self.assertEqual(len(rec.calls), 1)
        self.assertIs(rec.calls[0][1].get("srv"), sentinel)

    def test_gate_swallows_errors_and_still_marks_done(self):
        def _boom(*_a, **_kw):
            raise RuntimeError("reconcile exploded")

        rec = _Recorder()
        with mock.patch.object(_al, "reconcile_boot_stale_runs", side_effect=_boom):
            result = _server._reconcile_boot_stale_runs_once()  # must not raise
        self.assertIsNone(result)
        self.assertTrue(_server._BOOT_RECONCILE_DONE.is_set())
        # A failed reconcile is still once-per-process: no retry, no raise.
        with mock.patch.object(_al, "reconcile_boot_stale_runs", side_effect=rec):
            self.assertIsNone(_server._reconcile_boot_stale_runs_once())
        self.assertEqual(rec.calls, [])

    def test_boot_sweep_thread_reconciles_through_the_gate(self):
        # The wp-4y0.42 sweep-thread behaviour survives: it shares the gate, so
        # whichever path wins the race reconciles exactly once, with the live
        # server module bound (the sys.modules[__name__] idiom).
        rec = _Recorder()

        def _fake_sweep(**_kw):
            return {"ok": True, "dry_run": False, "scanned": 0, "orphans_found": 0,
                    "orphans_reaped": 0, "errors": []}

        with mock.patch.object(_server._agy_reaper, "sweep_dead_parent_agy_orphans",
                               side_effect=_fake_sweep), \
             mock.patch.object(_al, "reconcile_boot_stale_runs", side_effect=rec):
            t = _server._start_agy_boot_sweep_thread()
            self.assertIsNotNone(t)
            t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(rec.calls), 1)
        args, kwargs = rec.calls[0]
        self.assertEqual(pathlib.Path(str(args[0])), self.runs_dir)
        self.assertIs(kwargs.get("srv"), _server)


# ---------------------------------------------------------------------------
# B. End to end: stale prior-generation leads are woken, not busy-skipped
# ---------------------------------------------------------------------------

class TestStaleLeadsWakeAfterReconcile(_BootReconcileTestBase):
    DEN_RID = "run90081"
    ALPHA_RID = "run90082"

    def _seed_stale_leads(self):
        """The incident's stale state: both metas still claim status=running.

        * Den Lead: pid None with a fresh ``updated_at`` — the spawn-grace
          window makes the real busy check read "running".
        * Lead Alpha: recorded pid dead (921001); the Windows liveness oracle
          is fooled exactly like during the incident (PID reuse simulation via
          ``_pid_alive`` -> True), so the busy check reads "running" while the
          real ``process_alive`` used by reconcile says dead.
        """
        self.write_meta(self.DEN_RID, pid=None)
        self.write_meta(self.ALPHA_RID, pid=BOOT_DEAD_PID)

    def _manifest(self):
        return [
            self.thread_entry("harness:%s" % self.DEN_RID, role="den_lead"),
            self.thread_entry("harness:%s" % self.ALPHA_RID, role="alpha"),
        ]

    def test_control_without_gate_false_busy_skips_both_stale_leads(self):
        # Bug reproduction: resume evaluated BEFORE the reconcile. Both stale
        # leads read busy and are skipped — the seat is never woken.
        self._seed_stale_leads()
        self.write_manifest(self._manifest())
        rec = _Recorder(result=True)
        with mock.patch.object(_server, "_pid_alive", return_value=True), \
             mock.patch.object(_den_inbox_wake, "resume_den_lead_seat_if_offline",
                               return_value=False):
            den_tid = "harness:%s" % self.DEN_RID
            alpha_tid = "harness:%s" % self.ALPHA_RID
            self.assertTrue(_server._is_session_busy(den_tid))
            self.assertTrue(_server._is_session_busy(alpha_tid))
            result = _pulse.run_boot_auto_resume(_server, wake_lead_fn=rec)
        self.assertEqual(result["woken"], [])
        self.assertEqual(result["skipped"], [den_tid, alpha_tid])
        self.assertEqual(rec.calls, [])
        # The metas are still stale: nothing reconciled them.
        self.assertEqual(self.read_meta(self.DEN_RID)["status"], "running")
        self.assertEqual(self.read_meta(self.ALPHA_RID)["status"], "running")

    def test_gate_reconciles_then_resume_wakes_both_leads_exactly_once(self):
        self._seed_stale_leads()
        self.write_manifest(self._manifest())
        rec = _Recorder(result=True)
        with mock.patch.object(_server, "_pid_alive", return_value=True), \
             mock.patch.object(_den_inbox_wake, "resume_den_lead_seat_if_offline",
                               return_value=False):
            den_tid = "harness:%s" % self.DEN_RID
            alpha_tid = "harness:%s" % self.ALPHA_RID
            self.assertTrue(_server._is_session_busy(den_tid))  # incident precondition

            res = _server._reconcile_boot_stale_runs_once()

            self.assertEqual(
                res["reconciled"],
                [{"run_id": self.DEN_RID, "status": "stopped"},
                 {"run_id": self.ALPHA_RID, "status": "stopped"}],
            )
            # The whole point of the ordering fix: both seats now read idle.
            self.assertFalse(_server._is_session_busy(den_tid))
            self.assertFalse(_server._is_session_busy(alpha_tid))
            result = _pulse.run_boot_auto_resume(_server, wake_lead_fn=rec)

        self.assertEqual(result["woken"], [den_tid, alpha_tid])
        self.assertEqual(result["skipped"], [])
        self.assertEqual(result["errors"], [])
        # No duplicate seats: each lead woken exactly once, in manifest order.
        self.assertEqual([c[0][0].get("lead_thread_id") for c in rec.calls],
                         [den_tid, alpha_tid])
        # The stale running flags are stamped non-running by the boot reconcile.
        for rid in (self.DEN_RID, self.ALPHA_RID):
            meta = self.read_meta(rid)
            self.assertEqual(meta["status"], "stopped")
            self.assertTrue(meta.get("reconciled_by_boot_sweep"))
            self.assertEqual(meta.get("retired_by_lifecycle"), "boot")
            self.assertTrue(meta.get("finished_at"))
        manifest = self.read_manifest()
        self.assertTrue(manifest.get("auto_resume_consumed"))
        self.assertEqual(manifest.get("auto_resume_woken_ids"), [den_tid, alpha_tid])

    def test_spawn_grace_stale_meta_reads_busy_then_idle_after_gate(self):
        # Zero-patch variant: a bare spawn-grace meta (pid None, fresh
        # updated_at, no terminal evidence) reads busy through the REAL busy
        # check, and the real reconcile clears it.
        rid = "run90083"
        self.write_meta(rid, pid=None)
        tid = "harness:%s" % rid
        self.assertTrue(_server._is_session_busy(tid))
        res = _server._reconcile_boot_stale_runs_once()
        self.assertEqual(res["reconciled"], [{"run_id": rid, "status": "stopped"}])
        self.assertFalse(_server._is_session_busy(tid))
        self.assertEqual(self.read_meta(rid)["status"], "stopped")


# ---------------------------------------------------------------------------
# C. Production wiring order: the gate precedes auto-resume at every call site
# ---------------------------------------------------------------------------

class TestBootResumeWiringOrder(_BootReconcileTestBase):
    def test_async_boot_runner_reconciles_before_auto_resume(self):
        order: list[str] = []

        def _slow_reconcile(*_a, **_kw):
            order.append("reconcile")
            # Widen the window: an ungated runner would resume mid-reconcile.
            time.sleep(0.2)
            order.append("reconcile_done")
            return {"ok": True, "scanned": 0}

        def _fake_resume(_srv, **_kw):
            order.append("resume_done_set=%s" % _server._BOOT_RECONCILE_DONE.is_set())
            return {"ran": True}

        with mock.patch.object(_al, "reconcile_boot_stale_runs", side_effect=_slow_reconcile), \
             mock.patch.object(_server._pulse, "run_boot_auto_resume", side_effect=_fake_resume), \
             mock.patch.object(_server._channels_routes, "emit_pulse_channel_event",
                               return_value=None), \
             mock.patch.object(_server, "_AUTO_RESUME_DISPATCHED", False):
            t = _server._trigger_boot_auto_resume_async()
            self.assertIsNotNone(t)
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())
            # Dispatch-once survives: a second trigger spawns no second runner.
            self.assertIsNone(_server._trigger_boot_auto_resume_async())
        # The runner thread itself reconciled BEFORE resume could evaluate
        # busy state (done flag True at resume time), regardless of the slow
        # boot-sweep thread racing it.
        self.assertEqual(order, ["reconcile", "reconcile_done", "resume_done_set=True"])

    def test_sync_activation_reconciles_before_auto_resume(self):
        order: list[str] = []
        recon_calls: list[tuple[tuple, dict]] = []

        def _recon(*args, **kwargs):
            recon_calls.append((args, kwargs))
            order.append("reconcile")
            return {"ok": True, "scanned": 0}

        def _fake_resume(_srv, **_kw):
            order.append("resume_done_set=%s" % _server._BOOT_RECONCILE_DONE.is_set())
            return {"ran": True}

        # ExitStack, not one giant parenthesized `with`: CPython caps the number
        # of statically nested blocks a single `with` may open.
        with contextlib.ExitStack() as stack:
            for target, attr, kw in (
                (_al, "reconcile_boot_stale_runs", {"side_effect": _recon}),
                (_server._pulse, "run_boot_auto_resume", {"side_effect": _fake_resume}),
                (_server._pulse, "is_pulse_disabled_by_env", {"return_value": False}),
                (_server._channels_routes, "emit_pulse_channel_event", {"return_value": None}),
                (_server, "_AUTO_RESUME_DISPATCHED", {"new": False}),
                (_server, "_BACKEND_ACTIVATED_ONCE", {"new": False}),
                (_server, "_start_agy_boot_sweep_thread", {"return_value": None}),
                (_server, "_start_boot_prewarm_thread", {"return_value": None}),
                (_server, "_start_rotated_shift_sweep_thread", {"return_value": None}),
                (_server, "_start_auto_decide_sweep_thread", {"return_value": None}),
                (_server, "_start_auto_update_thread", {"return_value": None}),
                (_server, "_start_recall_indexer_thread", {"return_value": None}),
                (_server, "_start_parent_wake_watcher_thread", {"return_value": None}),
                (_server, "_start_agy_hung_child_watchdog_thread", {"return_value": None}),
                (_server, "_start_den_inbox_wake_thread", {"return_value": None}),
                (_server._council, "reconcile_orphaned_councils", {"return_value": None}),
                (_server._onboarding, "detect_and_load_onboarding", {"return_value": None}),
                (_server._thread_rotation, "sweep_archive_rotated_shifts",
                 {"return_value": None}),
                (_server, "_get_cron_scheduler", {}),
                (_server, "_get_pr_monitor", {}),
                (_server, "_get_pulse_service", {}),
                (_server._scaling_telemetry, "is_scaling_poll_disabled_by_env",
                 {"return_value": True}),
                (_server._ready_queue_watcher, "is_watcher_disabled_by_env",
                 {"return_value": True}),
            ):
                stack.enter_context(mock.patch.object(target, attr, **kw))
            _server._activate_background_services(init_cfg={})

        self.assertEqual(order, ["reconcile", "resume_done_set=True"])
        self.assertEqual(len(recon_calls), 1)
        args, kwargs = recon_calls[0]
        self.assertEqual(pathlib.Path(str(args[0])), self.runs_dir)
        self.assertIs(kwargs.get("srv"), _server)


# ---------------------------------------------------------------------------
# D. The incident race, end to end: slow sweep thread vs. fast auto-resume
# ---------------------------------------------------------------------------

class TestBootRaceRepro(_BootReconcileTestBase):
    def test_slow_boot_sweep_cannot_beat_auto_resume_to_a_stale_busy_flag(self):
        rid = "run90084"
        den_tid = "harness:%s" % rid
        self.write_meta(rid, pid=None)  # spawn-grace busy until reconciled
        self.write_manifest([self.thread_entry(den_tid, role="den_lead")])
        wakes: list[dict] = []

        def _wake(entry, _manifest):
            wakes.append(entry)
            return True

        def _slow_orphan_sweep(**_kw):
            # The incident's timing: the sweep thread reaches reconcile late,
            # while the async resume path is already running.
            time.sleep(0.3)
            return {"ok": True, "dry_run": False, "scanned": 0, "orphans_found": 0,
                    "orphans_reaped": 0, "errors": []}

        with mock.patch.object(_server._agy_reaper, "sweep_dead_parent_agy_orphans",
                               side_effect=_slow_orphan_sweep), \
             mock.patch.object(_server, "_wake_pulse_auto_resume_thread", side_effect=_wake), \
             mock.patch.object(_den_inbox_wake, "resume_den_lead_seat_if_offline",
                               return_value=False), \
             mock.patch.object(_server, "_AUTO_RESUME_DISPATCHED", False):
            self.assertTrue(_server._is_session_busy(den_tid))  # incident precondition
            sweep_t = _server._start_agy_boot_sweep_thread()
            self.assertIsNotNone(sweep_t)
            resume_t = _server._trigger_boot_auto_resume_async()
            self.assertIsNotNone(resume_t)
            sweep_t.join(timeout=10.0)
            resume_t.join(timeout=10.0)
        self.assertFalse(sweep_t.is_alive())
        self.assertFalse(resume_t.is_alive())
        # The stale flag was reconciled and the Den Lead seat woken exactly
        # once — no false busy-skip, no duplicate seat.
        self.assertEqual(self.read_meta(rid)["status"], "stopped")
        self.assertEqual([e.get("lead_thread_id") for e in wakes], [den_tid])
        manifest = self.read_manifest()
        self.assertTrue(manifest.get("auto_resume_consumed"))
        self.assertEqual(manifest.get("auto_resume_woken_ids"), [den_tid])


# ---------------------------------------------------------------------------
# E. A genuinely live PID is never retired, and never duplicated by resume
# ---------------------------------------------------------------------------

class TestLivePidsNotRetired(_BootReconcileTestBase):
    @staticmethod
    def _reap(proc):
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    def test_in_flight_live_run_is_protected_and_never_duplicated(self):
        proc = _spawn_sleeper()
        if proc is None:
            self.skipTest("cannot spawn a real sleeper process on this platform")
        self.addCleanup(self._reap, proc)
        rid = "run90085"
        cid = "harness:%s" % rid
        self.write_meta(rid, pid=proc.pid)
        # The run is a current in-flight turn (boot auto-resume may have
        # re-spawned it): the reconcile must protect it, not retire it.
        _server._ACTIVE_PROVIDER_RUNS.add(cid)
        terminate = _Recorder(result={"root_exited": True})
        with mock.patch.object(_al, "_default_terminate_tree", side_effect=terminate):
            res = _server._reconcile_boot_stale_runs_once()
            # Still busy: the in-flight evidence keeps the seat claimed, so a
            # concurrent resume skips it instead of spawning a duplicate.
            self.assertTrue(_server._is_session_busy(cid))
        kinds = [k for entry in res["skipped"] if entry.get("run_id") == rid
                 for k in entry.get("kinds", ())]
        self.assertIn("in_flight_run", kinds)
        self.assertEqual(res["retired"], [])
        self.assertEqual(terminate.calls, [])            # never signalled
        self.assertIsNone(proc.poll())                   # genuinely still alive
        self.assertEqual(self.read_meta(rid)["status"], "running")  # meta untouched

    def test_live_untracked_pid_without_proof_is_neither_killed_nor_reused(self):
        proc = _spawn_sleeper()
        if proc is None:
            self.skipTest("cannot spawn a real sleeper process on this platform")
        self.addCleanup(self._reap, proc)
        rid = "run90086"
        tid = "harness:%s" % rid
        # A live prior-generation pid with no recorded identity token and no
        # agy process-name proof in the host snapshot: conservative skip.
        self.write_meta(rid, pid=proc.pid)
        self.write_manifest([self.thread_entry(tid, role="alpha")])
        terminate = _Recorder(result={"root_exited": True})
        wakes = _Recorder(result=True)
        with mock.patch.object(_al._reaper, "process_snapshot", return_value=[]), \
             mock.patch.object(_al, "_default_terminate_tree", side_effect=terminate):
            res = _server._reconcile_boot_stale_runs_once()
            # The live seat still reads busy: resume must skip it, not wake a
            # second copy alongside the running process.
            self.assertTrue(_server._is_session_busy(tid))
            result = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wakes)
        skipped_kinds = [k for entry in res["skipped"] if entry.get("run_id") == rid
                         for k in entry.get("kinds", ())]
        self.assertIn("skipped_no_proof", skipped_kinds)
        self.assertEqual(terminate.calls, [])            # never signalled
        self.assertIsNone(proc.poll())                   # genuinely still alive
        self.assertEqual(self.read_meta(rid)["status"], "running")  # meta untouched
        self.assertEqual(result["woken"], [])
        self.assertEqual(result["skipped"], [tid])
        self.assertEqual(wakes.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)