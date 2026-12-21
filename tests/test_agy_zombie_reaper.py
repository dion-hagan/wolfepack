"""Hermetic unit tests for wp-4y0.17 agy.exe zombie process reaper.

Covers:
1. Post-result grace wait + deterministic termination of lingering ``agy``
   processes in ``_spawn_agy_run_thread`` (plus clean unregister in ``finally``).
2. Shutdown/restart reaping via ``reap_tracked_agy_procs()`` and
   ``_execute_server_restart()`` + Windows ``CREATE_NO_WINDOW`` compliance.
3. Dead-parent orphan sweep safety invariants (kills ONLY verified dead-parent
   ``agy.exe``/``agy`` older than ``min_age_sec``; NEVER kills live-parent,
   young/unknown-age, protected/sentinel/server-ancestor/tracked PIDs, or
   non-``agy`` processes; ``dry_run=True`` kills 0).
4. Boot sweep thread guard and ``JanitorService`` integration (dry-run + live).

Hermeticity: ``tests._isolation.install_test_sandbox()`` is installed at module
import; every process enumeration and termination path is mocked so no real
host PID is ever inspected or terminated.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import agy_reaper as _agy_reaper  # noqa: E402
import janitor as _janitor  # noqa: E402
import server as _server  # noqa: E402

CREATE_NO_WINDOW = _agy_reaper.CREATE_NO_WINDOW
CONV_ID = "22222222-3333-4444-5555-666666666666"


# ---------------------------------------------------------------------------
# Controlled fake subprocesses (zero real OS processes)
# ---------------------------------------------------------------------------

class _BlockingLinesPipe:
    """Line iterator that emits canned lines and then blocks until closed/killed."""

    def __init__(self, lines: list[str], stop_event: threading.Event):
        self._lines = list(lines)
        self._stop = stop_event
        self.closed = False

    def __iter__(self):
        for line in self._lines:
            yield line
        # Simulate agy.exe keeping stdout open indefinitely after emitting result.
        self._stop.wait(timeout=5.0)

    def close(self):
        self.closed = True
        self._stop.set()


class _LingeringFakeAgyProc:
    """Fake Popen that stays alive after emitting ``result`` until terminated."""

    def __init__(
        self,
        pid: int,
        stdout_lines: list[str],
        *,
        exit_on_terminate: bool = True,
        exit_on_kill: bool = True,
        stderr_text: str = "",
    ):
        self.pid = pid
        self._exit_on_terminate = exit_on_terminate
        self._exit_on_kill = exit_on_kill
        self._stop = threading.Event()
        self._rc: int | None = None
        self.stdout = _BlockingLinesPipe(stdout_lines, self._stop)
        self.stderr = io.StringIO(stderr_text)
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_timeouts: list[float | None] = []

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self._rc is not None:
            return self._rc
        if timeout is None:
            self._stop.wait(timeout=5.0)
            return self._rc if self._rc is not None else 0
        if self._stop.wait(timeout=min(float(timeout), 0.2)):
            if self._rc is not None:
                return self._rc
        raise subprocess.TimeoutExpired(cmd=["agy"], timeout=timeout)

    def terminate(self):
        self.terminate_calls += 1
        if self._exit_on_terminate:
            self._rc = -15
            self._stop.set()

    def kill(self):
        self.kill_calls += 1
        if self._exit_on_kill:
            self._rc = -9
            self._stop.set()


class _FastExitFakeAgyProc:
    """Fake Popen that exits cleanly on its own right after emitting ``result``."""

    def __init__(self, pid: int, stdout_lines: list[str], returncode: int = 0, stderr_text: str = ""):
        self.pid = pid
        self._rc: int | None = None
        self._final_rc = returncode
        self.stdout = io.StringIO("".join(stdout_lines))
        self.stderr = io.StringIO(stderr_text)
        self.terminate_calls = 0
        self.kill_calls = 0

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self._rc = self._final_rc
        return self._rc

    def terminate(self):
        self.terminate_calls += 1
        self._rc = -15

    def kill(self):
        self.kill_calls += 1
        self._rc = -9


class _ExplodingStdoutProc(_LingeringFakeAgyProc):
    """Fake Popen whose stdout raises mid-stream while the process is still alive."""

    def __init__(self, pid: int):
        super().__init__(pid, [], exit_on_terminate=True)

        class _BoomPipe:
            def __iter__(self_pipe):
                raise OSError("simulated broken stdout stream")

            def close(self_pipe):
                pass

        self.stdout = _BoomPipe()


class _MinimalFakeProc:
    """Legacy test fake shape: only pid, stdout, stderr, and wait(self)."""

    def __init__(self, pid: int):
        self.pid = pid
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")

    def wait(self):
        return 0


def _result_lines(text: str = "All done.") -> list[str]:
    return [
        json.dumps({"event": "init", "conversation_id": CONV_ID, "init": {"model": "gemini-4-neon"}}) + "\n",
        json.dumps({
            "event": "result",
            "conversation_id": CONV_ID,
            "result": {"status": "SUCCESS", "response": text, "num_turns": 1, "duration_seconds": 0.4},
        }) + "\n",
    ]


# ---------------------------------------------------------------------------
# 1. Registry & process termination unit tests
# ---------------------------------------------------------------------------

class TestAgyRegistryAndTermination(unittest.TestCase):
    def setUp(self):
        _agy_reaper.reset_tracked_agy_procs()

    def tearDown(self):
        _agy_reaper.reset_tracked_agy_procs()

    def test_register_unregister_and_active_pids(self):
        live = _LingeringFakeAgyProc(5001, [])
        done = _FastExitFakeAgyProc(5002, [])
        done.wait()  # already exited

        self.assertEqual(_agy_reaper.register_agy_proc("run-a", live), 5001)
        self.assertEqual(_agy_reaper.register_agy_proc("run-b", done), 5002)
        self.assertEqual(_agy_reaper.active_agy_pids(), {5001})

        self.assertTrue(_agy_reaper.unregister_agy_proc("run-a", live))
        self.assertFalse(_agy_reaper.unregister_agy_proc("run-a", live))
        self.assertEqual(_agy_reaper.active_agy_pids(), set())

    def test_terminate_ignores_already_exited_proc(self):
        done = _FastExitFakeAgyProc(5010, [])
        done.wait()
        with mock.patch.object(subprocess, "run") as run_mock:
            ok = _agy_reaper.terminate_agy_proc(done, grace_sec=0.05)
        self.assertTrue(ok)
        self.assertEqual(done.terminate_calls, 0)
        self.assertEqual(done.kill_calls, 0)
        self.assertFalse(run_mock.called)

    def test_terminate_graceful_does_not_escalate(self):
        proc = _LingeringFakeAgyProc(5011, [], exit_on_terminate=True)
        with mock.patch.object(subprocess, "run") as run_mock:
            ok = _agy_reaper.terminate_agy_proc(proc, grace_sec=0.05)
        self.assertTrue(ok)
        self.assertEqual(proc.terminate_calls, 1)
        self.assertEqual(proc.kill_calls, 0)
        self.assertFalse(run_mock.called)

    def test_terminate_escalates_to_windows_taskkill_with_create_no_window(self):
        proc = _LingeringFakeAgyProc(5012, [], exit_on_terminate=False, exit_on_kill=True)
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(subprocess, "run") as run_mock:
            run_mock.return_value = mock.Mock(returncode=0)
            ok = _agy_reaper.terminate_agy_proc(proc, grace_sec=0.01)
        self.assertTrue(ok)
        self.assertEqual(proc.terminate_calls, 1)
        self.assertEqual(proc.kill_calls, 1)
        self.assertTrue(run_mock.called)
        args, kwargs = run_mock.call_args
        self.assertEqual(args[0], ["taskkill", "/PID", "5012", "/T", "/F"])
        self.assertEqual(kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_terminate_escalates_on_posix_without_taskkill_or_creationflags(self):
        proc = _LingeringFakeAgyProc(5013, [], exit_on_terminate=False, exit_on_kill=True)
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True, side_effect=lambda p: 1000 if p == 0 else p), \
             mock.patch.object(os, "killpg", create=True) as killpg_mock, \
             mock.patch.object(subprocess, "run") as run_mock:
            ok = _agy_reaper.terminate_agy_proc(proc, grace_sec=0.01)
        self.assertTrue(ok)
        self.assertTrue(killpg_mock.called)
        self.assertEqual(proc.kill_calls, 1)
        self.assertFalse(run_mock.called)

    def test_posix_kill_never_signals_own_process_group(self):
        with mock.patch.object(os, "name", "posix"), \
             mock.patch.object(os, "getpgid", create=True, return_value=1000), \
             mock.patch.object(os, "killpg", create=True) as killpg_mock, \
             mock.patch.object(os, "kill") as kill_mock:
            ok = _agy_reaper._kill_pid_tree_posix(5015)
        self.assertTrue(ok)
        self.assertFalse(killpg_mock.called)
        kill_mock.assert_called_once()

    def test_minimal_fake_proc_never_invokes_host_taskkill(self):
        fake = _MinimalFakeProc(5014)
        with mock.patch.object(subprocess, "run") as run_mock:
            rc = _agy_reaper.finalize_agy_proc(fake, got_result=True, post_result_grace_sec=0.05)
        self.assertEqual(rc, 0)
        self.assertFalse(run_mock.called)

    def test_taskkill_exit_128_verifies_pid_liveness(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=128)):
            with mock.patch.object(_agy_reaper, "_is_pid_alive", return_value=True):
                self.assertFalse(_agy_reaper._kill_pid_tree_windows(5099))
            with mock.patch.object(_agy_reaper, "_is_pid_alive", return_value=False):
                self.assertTrue(_agy_reaper._kill_pid_tree_windows(5099))

    def test_read_pipe_bounded_does_not_hang_on_stuck_pipe(self):
        release = threading.Event()

        class _StuckPipe:
            def read(self):
                release.wait(timeout=5.0)
                return "late"

        t0 = time.monotonic()
        out = _agy_reaper.read_pipe_bounded(_StuckPipe(), timeout_sec=0.06)
        elapsed = time.monotonic() - t0
        release.set()
        self.assertEqual(out, "")
        self.assertLess(elapsed, 1.0)

    def test_reap_tracked_agy_procs_reaps_live_skips_exited_and_is_idempotent(self):
        live1 = _LingeringFakeAgyProc(6001, [], exit_on_terminate=True)
        live2 = _LingeringFakeAgyProc(6002, [], exit_on_terminate=True)
        done = _FastExitFakeAgyProc(6003, [])
        done.wait()
        _agy_reaper.register_agy_proc("r1", live1)
        _agy_reaper.register_agy_proc("r2", live2)
        _agy_reaper.register_agy_proc("r3", done)

        res1 = _agy_reaper.reap_tracked_agy_procs(grace_sec=0.05)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["total"], 3)
        self.assertEqual(res1["reaped"], 2)
        self.assertEqual(res1["already_exited"], 1)
        self.assertEqual(res1["failed"], 0)
        self.assertEqual(sorted(res1["pids"]), [6001, 6002])
        self.assertEqual(live1.terminate_calls, 1)
        self.assertEqual(live2.terminate_calls, 1)
        self.assertEqual(done.terminate_calls, 0)
        self.assertEqual(_agy_reaper.active_agy_pids(), set())

        # Second call (e.g. atexit after restart hook) is an idempotent no-op.
        res2 = _agy_reaper.reap_tracked_agy_procs(grace_sec=0.05)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["total"], 0)
        self.assertEqual(res2["reaped"], 0)


# ---------------------------------------------------------------------------
# 2. _spawn_agy_run_thread post-result termination & restart cleanup
# ---------------------------------------------------------------------------

class TestSpawnAgyPostResultTermination(unittest.TestCase):
    def setUp(self):
        _agy_reaper.reset_tracked_agy_procs()

    def tearDown(self):
        _agy_reaper.reset_tracked_agy_procs()

    def _wait_run_done(self, runs_dir: pathlib.Path, run_id: str, timeout_s: float = 5.0) -> dict:
        cid = "harness:%s" % run_id
        meta_path = runs_dir / ("%s.meta.json" % run_id)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if meta.get("status") in ("done", "failed") and cid not in _server._ACTIVE_PROVIDER_RUNS:
                    return meta
            except (OSError, ValueError):
                pass
            time.sleep(0.02)
        raise AssertionError("run %s did not reach terminal state within %.1fs" % (run_id, timeout_s))

    def test_lingering_agy_proc_terminated_after_result_and_unregistered(self):
        proc = _LingeringFakeAgyProc(7101, _result_lines("Completed cleanly"), exit_on_terminate=True)
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_AGY_POST_RESULT_GRACE_S", 0.02), \
                 mock.patch.object(_server, "_AGY_TERMINATE_GRACE_S", 0.05), \
                 mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
                 mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
                 mock.patch.object(_server.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
                 mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
                 mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
                _server._spawn_agy_run_thread(
                    run_id="agy-linger-1",
                    model="antigravity-pro",
                    cwd=tmp,
                    prompt_text="say hello",
                )
                meta = self._wait_run_done(runs_dir, "agy-linger-1")

        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(proc.terminate_calls, 1)
        self.assertTrue(proc.stdout.closed)
        self.assertNotIn(7101, _agy_reaper.active_agy_pids())

    def test_fast_exiting_agy_proc_not_force_terminated_and_unregistered(self):
        proc = _FastExitFakeAgyProc(7102, _result_lines("Fast exit"), returncode=0)
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_AGY_POST_RESULT_GRACE_S", 0.05), \
                 mock.patch.object(_server, "_AGY_TERMINATE_GRACE_S", 0.05), \
                 mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
                 mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
                 mock.patch.object(_server.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
                 mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
                 mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
                _server._spawn_agy_run_thread(
                    run_id="agy-fast-1",
                    model="antigravity-pro",
                    cwd=tmp,
                    prompt_text="quick task",
                )
                meta = self._wait_run_done(runs_dir, "agy-fast-1")

        self.assertEqual(meta["status"], "done")
        self.assertEqual(proc.terminate_calls, 0)
        self.assertEqual(proc.kill_calls, 0)
        self.assertNotIn(7102, _agy_reaper.active_agy_pids())

    def test_stream_exception_still_terminates_and_unregisters_proc(self):
        proc = _ExplodingStdoutProc(7103)
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_AGY_POST_RESULT_GRACE_S", 0.01), \
                 mock.patch.object(_server, "_AGY_TERMINATE_GRACE_S", 0.05), \
                 mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
                 mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
                 mock.patch.object(_server.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
                 mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
                 mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
                _server._spawn_agy_run_thread(
                    run_id="agy-err-1",
                    model="antigravity-pro",
                    cwd=tmp,
                    prompt_text="boom",
                )
                meta = self._wait_run_done(runs_dir, "agy-err-1")

        self.assertEqual(meta["status"], "failed")
        self.assertEqual(proc.terminate_calls, 1)
        self.assertNotIn(7103, _agy_reaper.active_agy_pids())

    def test_execute_server_restart_reaps_tracked_agy_procs(self):
        live = _LingeringFakeAgyProc(7201, [], exit_on_terminate=True)
        _agy_reaper.register_agy_proc("restart-run", live)
        fake_srv = mock.Mock()
        fake_repl = mock.Mock()
        fake_repl.pid = 99999
        fake_repl.poll.return_value = None

        with mock.patch.object(_server, "_ACTIVE_SERVER", fake_srv), \
             mock.patch.object(_server, "_BG_TASKS", None), \
             mock.patch.object(_server, "_CRON_SCHEDULER", None), \
             mock.patch.object(_server, "_PR_MONITOR", None), \
             mock.patch.object(_server, "_WARM_POOL", mock.Mock()), \
             mock.patch.object(_server, "_SIDEBAR_SSE_HUB", mock.Mock()), \
             mock.patch.object(_server, "_stop_ngrok"), \
             mock.patch.object(_server, "_open_restart_log_handles", return_value=(None, None, [])), \
             mock.patch.object(_server, "_spawn_restart_replacement", return_value=fake_repl), \
             mock.patch.object(_server, "_RESTART_SPAWN_VERIFY_S", 0.0), \
             mock.patch.object(_server.os, "_exit", side_effect=SystemExit(0)):
            with self.assertRaises(SystemExit):
                _server._execute_server_restart(drain_timeout_s=0.1)

        self.assertEqual(live.terminate_calls, 1)
        self.assertEqual(_agy_reaper.active_agy_pids(), set())

    def test_execute_server_restart_does_not_reap_on_spawn_rollback(self):
        live = _LingeringFakeAgyProc(7202, [], exit_on_terminate=True)
        _agy_reaper.register_agy_proc("restart-rollback-run", live)
        fake_srv = mock.Mock()

        with mock.patch.object(_server, "_ACTIVE_SERVER", fake_srv), \
             mock.patch.object(_server, "_BG_TASKS", None), \
             mock.patch.object(_server, "_CRON_SCHEDULER", None), \
             mock.patch.object(_server, "_PR_MONITOR", None), \
             mock.patch.object(_server, "_WARM_POOL", mock.Mock()), \
             mock.patch.object(_server, "_SIDEBAR_SSE_HUB", mock.Mock()), \
             mock.patch.object(_server, "_stop_ngrok"), \
             mock.patch.object(_server, "_open_restart_log_handles", return_value=(None, None, [])), \
             mock.patch.object(_server, "_spawn_restart_replacement", side_effect=OSError("spawn failed")), \
             mock.patch.object(_server._restart_drain, "rollback_failed_restart", return_value=True):
            _server._execute_server_restart(drain_timeout_s=0.05)

        self.assertEqual(live.terminate_calls, 0)
        self.assertIn(7202, _agy_reaper.active_agy_pids())


# ---------------------------------------------------------------------------
# 3. Dead-parent orphan sweep safety invariants
# ---------------------------------------------------------------------------

class TestDeadParentAgyOrphanSweepSafety(unittest.TestCase):
    def setUp(self):
        _agy_reaper.reset_tracked_agy_procs()

    def tearDown(self):
        _agy_reaper.reset_tracked_agy_procs()

    def _mixed_snapshot(self):
        self_pid = os.getpid()
        parent_pid = 80001
        grandparent_pid = 80000
        live_other_parent = 81000
        return [
            # Current server + ancestor chain (must NEVER be killed even if named agy.exe).
            {"pid": grandparent_pid, "ppid": 4, "name": "agy.exe", "age_sec": 9999, "memory_mb": 300.0},
            {"pid": parent_pid, "ppid": grandparent_pid, "name": "python.exe", "age_sec": 9999, "memory_mb": 100.0},
            {"pid": self_pid, "ppid": parent_pid, "name": "python.exe", "age_sec": 9999, "memory_mb": 120.0},
            # Live unrelated parent process
            {"pid": live_other_parent, "ppid": 4, "name": "powershell.exe", "age_sec": 7200, "memory_mb": 50.0},
            # 1) Live-parent agy.exe -> MUST SKIP (skipped_live_parent)
            {"pid": 90001, "ppid": live_other_parent, "name": "agy.exe", "age_sec": 3600, "memory_mb": 200.0},
            # 2) Dead-parent agy.exe, too young (<600s) -> MUST SKIP (skipped_too_young)
            {"pid": 90002, "ppid": 77771, "name": "agy.exe", "age_sec": 120, "memory_mb": 150.0},
            # 3) Dead-parent agy.exe, unknown age -> MUST SKIP (skipped_too_young)
            {"pid": 90003, "ppid": 77772, "name": "agy.exe", "age_sec": None, "memory_mb": 150.0},
            # 4) Explicitly protected PID -> MUST SKIP (skipped_protected)
            {"pid": 90004, "ppid": 77773, "name": "agy.exe", "age_sec": 5000, "memory_mb": 180.0},
            # 5) Sentinel parent PID 4 / 1 / 0 -> MUST SKIP (skipped_protected)
            {"pid": 90005, "ppid": 4, "name": "agy.exe", "age_sec": 5000, "memory_mb": 180.0},
            {"pid": 90006, "ppid": 1, "name": "agy", "age_sec": 5000, "memory_mb": 180.0},
            # 6) Tracked active WolfeDen agy PID -> MUST SKIP (skipped_protected)
            {"pid": 90007, "ppid": 77774, "name": "agy.exe", "age_sec": 5000, "memory_mb": 180.0},
            # 7) Non-agy processes with dead parents (IDE, node, python) -> MUST IGNORE
            {"pid": 90008, "ppid": 77775, "name": "Antigravity.exe", "age_sec": 8000, "memory_mb": 900.0},
            {"pid": 90009, "ppid": 77776, "name": "node.exe", "age_sec": 8000, "memory_mb": 400.0},
            # 8) Two verified dead-parent orphans (>600s) -> MUST REAP
            {"pid": 91001, "ppid": 66661, "name": "agy.exe", "age_sec": 1200, "memory_mb": 210.5},
            {"pid": 91002, "ppid": 66662, "name": "agy", "age_sec": 601, "memory_mb": 189.25},
        ]

    def test_live_sweep_kills_only_verified_dead_parent_old_orphans(self):
        tracked = _LingeringFakeAgyProc(90007, [])
        _agy_reaper.register_agy_proc("active-tracked", tracked)
        killed: list[int] = []

        def _fake_kill(pid: int) -> bool:
            killed.append(pid)
            return True

        res = _agy_reaper.sweep_dead_parent_agy_orphans(
            min_age_sec=600,
            dry_run=False,
            protected_pids={90004},
            _snapshot_fn=self._mixed_snapshot,
            _kill_fn=_fake_kill,
        )

        self.assertTrue(res["ok"])
        self.assertFalse(res["dry_run"])
        self.assertEqual(killed, [91001, 91002])
        self.assertEqual(res["reaped_pids"], [91001, 91002])
        self.assertEqual(res["orphans_found"], 2)
        self.assertEqual(res["orphans_reaped"], 2)
        self.assertEqual(res["skipped_live_parent"], 1)
        self.assertEqual(res["skipped_too_young"], 2)
        # Ancestor (80000), explicit protected (90004), sentinel parents (90005, 90006), tracked (90007)
        self.assertEqual(res["skipped_protected"], 5)
        self.assertEqual(res["scanned"], 10)
        self.assertAlmostEqual(res["reclaimed_mb"], 399.75, places=2)
        self.assertEqual(res["errors"], [])

    def test_dry_run_reports_orphans_but_kills_zero(self):
        tracked = _LingeringFakeAgyProc(90007, [])
        _agy_reaper.register_agy_proc("active-tracked", tracked)
        killed: list[int] = []

        res = _agy_reaper.sweep_dead_parent_agy_orphans(
            min_age_sec=600,
            dry_run=True,
            protected_pids={90004},
            _snapshot_fn=self._mixed_snapshot,
            _kill_fn=lambda pid: killed.append(pid) or True,
        )

        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["orphans_found"], 2)
        self.assertEqual(res["orphans_reaped"], 0)
        self.assertEqual(res["reaped_pids"], [])
        self.assertEqual(res["reclaimed_mb"], 0.0)
        self.assertEqual(killed, [])

    def test_snapshot_error_and_empty_snapshot_fail_safe(self):
        killed: list[int] = []

        res_err = _agy_reaper.sweep_dead_parent_agy_orphans(
            _snapshot_fn=lambda: (_ for _ in ()).throw(RuntimeError("wmi busy")),
            _kill_fn=lambda pid: killed.append(pid) or True,
        )
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["orphans_reaped"], 0)
        self.assertEqual(killed, [])
        self.assertTrue(any("wmi busy" in e for e in res_err["errors"]))

        res_empty = _agy_reaper.sweep_dead_parent_agy_orphans(
            _snapshot_fn=lambda: [],
            _kill_fn=lambda pid: killed.append(pid) or True,
        )
        self.assertFalse(res_empty["ok"])
        self.assertEqual(res_empty["orphans_reaped"], 0)
        self.assertEqual(killed, [])

    def test_host_sweep_disabled_by_sandbox_env_never_runs_subprocess(self):
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "1"}), \
             mock.patch.object(subprocess, "run") as run_mock:
            res = _agy_reaper.sweep_dead_parent_agy_orphans(dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(res["orphans_reaped"], 0)
        self.assertFalse(run_mock.called)

    def test_windows_snapshot_uses_create_no_window_and_checks_current_pid(self):
        self_pid = os.getpid()
        payload = json.dumps([
            {"pid": self_pid, "ppid": 4, "name": "python.exe", "age_sec": 300, "memory_mb": 40.0},
            {"pid": 92001, "ppid": 55555, "name": "agy.exe", "age_sec": 900, "memory_mb": 125.0},
        ])
        killed: list[int] = []
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "0"}), \
             mock.patch.object(os, "name", "nt"), \
             mock.patch.object(subprocess, "run") as run_mock:
            run_mock.return_value = mock.Mock(returncode=0, stdout=payload, stderr="")
            res = _agy_reaper.sweep_dead_parent_agy_orphans(
                min_age_sec=600,
                dry_run=False,
                _kill_fn=lambda pid: killed.append(pid) or True,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(killed, [92001])
        self.assertEqual(run_mock.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        # Incomplete real snapshot missing os.getpid() must abort safely with 0 kills.
        killed2: list[int] = []
        incomplete = json.dumps([
            {"pid": 92002, "ppid": 55556, "name": "agy.exe", "age_sec": 900, "memory_mb": 125.0},
        ])
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "0"}), \
             mock.patch.object(os, "name", "nt"), \
             mock.patch.object(subprocess, "run") as run_mock:
            run_mock.return_value = mock.Mock(returncode=0, stdout=incomplete, stderr="")
            res2 = _agy_reaper.sweep_dead_parent_agy_orphans(
                min_age_sec=600,
                dry_run=False,
                _kill_fn=lambda pid: killed2.append(pid) or True,
            )
        self.assertFalse(res2["ok"])
        self.assertEqual(killed2, [])
        self.assertIn("snapshot_missing_current_pid", res2["errors"])

    def test_posix_snapshot_passes_no_creationflags(self):
        self_pid = os.getpid()
        ps_out = f"{self_pid} 1 300 40960 python3\n93001 55555 950 204800 agy\n"
        killed: list[int] = []
        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "0"}), \
             mock.patch.object(os, "name", "posix"), \
             mock.patch.object(subprocess, "run") as run_mock:
            run_mock.return_value = mock.Mock(returncode=0, stdout=ps_out, stderr="")
            res = _agy_reaper.sweep_dead_parent_agy_orphans(
                min_age_sec=600,
                dry_run=False,
                _kill_fn=lambda pid: killed.append(pid) or True,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(killed, [93001])
        self.assertAlmostEqual(res["reclaimed_mb"], 200.0, places=2)
        self.assertNotIn("creationflags", run_mock.call_args.kwargs)


# ---------------------------------------------------------------------------
# 4. Boot sweep & Janitor integration tests
# ---------------------------------------------------------------------------

class TestBootSweepAndJanitorIntegration(unittest.TestCase):
    def setUp(self):
        _agy_reaper.reset_tracked_agy_procs()

    def tearDown(self):
        _agy_reaper.reset_tracked_agy_procs()

    def test_boot_sweep_respects_env_guard_and_logs_when_enabled(self):
        # Default test sandbox disables boot sweep.
        self.assertIsNone(_server._start_agy_boot_sweep_thread())

        called = threading.Event()
        stderr_buf = io.StringIO()

        def _fake_sweep(*, min_age_sec=600, dry_run=False, **_kw):
            called.set()
            return {
                "ok": True,
                "dry_run": dry_run,
                "scanned": 3,
                "orphans_found": 2,
                "orphans_reaped": 2,
                "skipped_live_parent": 1,
                "skipped_too_young": 0,
                "skipped_protected": 0,
                "reclaimed_mb": 412.5,
                "reaped_pids": [94001, 94002],
                "errors": [],
            }

        with mock.patch.dict(
            os.environ,
            {"WOLFEDEN_DISABLE_AGY_BOOT_SWEEP": "0", "WOLFEDEN_DISABLE_AGY_HOST_SWEEP": "0"},
        ), mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_agy_reaper, "sweep_dead_parent_agy_orphans", side_effect=_fake_sweep), \
             mock.patch.object(sys, "stderr", stderr_buf):
            t = _server._start_agy_boot_sweep_thread()
            self.assertIsNotNone(t)
            t.join(timeout=3.0)

        self.assertTrue(called.is_set())
        self.assertIn("reaped=2", stderr_buf.getvalue())
        self.assertIn("reclaimed_mb=412.50", stderr_buf.getvalue())

    def test_janitor_agy_orphan_reaper_dry_run_and_live(self):
        snapshot = [
            {"pid": 88000, "ppid": 4, "name": "powershell.exe", "age_sec": 3600, "memory_mb": 50.0},
            {"pid": 88001, "ppid": 88000, "name": "agy.exe", "age_sec": 3600, "memory_mb": 200.0},
            {"pid": 88002, "ppid": 70001, "name": "agy.exe", "age_sec": 1200, "memory_mb": 310.5},
            {"pid": 88003, "ppid": 70002, "name": "agy.exe", "age_sec": 120, "memory_mb": 100.0},
        ]
        killed: list[int] = []

        def _sweep_adapter(*, dry_run: bool = True, max_reaps: int | None = None):
            return _agy_reaper.sweep_dead_parent_agy_orphans(
                min_age_sec=600,
                dry_run=dry_run,
                max_reaps=max_reaps,
                _snapshot_fn=lambda: list(snapshot),
                _kill_fn=lambda pid: killed.append(pid) or True,
            )

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "janitor.json"
            audit_path = pathlib.Path(tmp) / "janitor-audit.jsonl"
            svc = _janitor.JanitorService(
                config_path=cfg_path,
                audit_path=audit_path,
                adapters={
                    "list_sessions": lambda: [],
                    "read_config": lambda: {},
                    "write_config": lambda _c: None,
                    "sweep_agy_orphans": _sweep_adapter,
                },
            )

            # Dry run reports orphan but kills nothing.
            res_dry = svc.run_tick(dry_run=True, trigger="manual")
            self.assertTrue(res_dry["ok"])
            self.assertEqual(killed, [])
            rep_dry = res_dry["agy_orphan_reaper"]
            self.assertTrue(rep_dry["dry_run"])
            self.assertEqual(rep_dry["orphans_found"], 1)
            self.assertEqual(rep_dry["orphans_reaped"], 0)
            self.assertEqual(rep_dry["skipped_live_parent"], 1)
            self.assertEqual(rep_dry["skipped_too_young"], 1)
            self.assertEqual(res_dry["phases"]["agy_orphan_reaper"], rep_dry)
            self.assertEqual(res_dry["summary"]["agy_orphans_found"], 1)
            self.assertEqual(res_dry["summary"]["agy_orphans_reaped"], 0)
            self.assertIn("would_reap_agy_orphans", [a.get("action") for a in res_dry["actions"]])

            # Live run reaps the verified dead-parent orphan.
            res_live = svc.run_tick(dry_run=False, trigger="manual")
            self.assertTrue(res_live["ok"])
            self.assertEqual(killed, [88002])
            rep_live = res_live["agy_orphan_reaper"]
            self.assertFalse(rep_live["dry_run"])
            self.assertEqual(rep_live["orphans_found"], 1)
            self.assertEqual(rep_live["orphans_reaped"], 1)
            self.assertEqual(rep_live["reaped_pids"], [88002])
            self.assertAlmostEqual(rep_live["reclaimed_mb"], 310.5, places=2)
            self.assertEqual(res_live["summary"]["agy_orphans_reaped"], 1)
            self.assertAlmostEqual(res_live["summary"]["agy_reclaimed_mb"], 310.5, places=2)
            self.assertIn("reaped_agy_orphans", [a.get("action") for a in res_live["actions"]])

    def test_janitor_agy_orphan_reaper_respects_tick_budget(self):
        snapshot = [
            {"pid": 89001, "ppid": 71001, "name": "agy.exe", "age_sec": 1200, "memory_mb": 100.0},
            {"pid": 89002, "ppid": 71002, "name": "agy.exe", "age_sec": 1200, "memory_mb": 100.0},
            {"pid": 89003, "ppid": 71003, "name": "agy.exe", "age_sec": 1200, "memory_mb": 100.0},
        ]
        killed: list[int] = []

        def _sweep_adapter(*, dry_run: bool = True, max_reaps: int | None = None):
            return _agy_reaper.sweep_dead_parent_agy_orphans(
                min_age_sec=600,
                dry_run=dry_run,
                max_reaps=max_reaps,
                _snapshot_fn=lambda: list(snapshot),
                _kill_fn=lambda pid: killed.append(pid) or True,
            )

        with tempfile.TemporaryDirectory() as tmp:
            svc = _janitor.JanitorService(
                config_path=pathlib.Path(tmp) / "janitor.json",
                audit_path=pathlib.Path(tmp) / "janitor-audit.jsonl",
                adapters={
                    "list_sessions": lambda: [],
                    "read_config": lambda: {},
                    "write_config": lambda _c: None,
                    "sweep_agy_orphans": _sweep_adapter,
                },
            )
            res = svc.run_tick(dry_run=False, trigger="manual", overrides={"max_items_per_tick": 2})
            self.assertTrue(res["ok"])
            self.assertEqual(len(killed), 2)
            self.assertEqual(res["agy_orphan_reaper"]["orphans_found"], 3)
            self.assertEqual(res["agy_orphan_reaper"]["orphans_reaped"], 2)
            self.assertTrue(res["budget"]["truncated"])

    def test_janitor_without_sweep_adapter_skips_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = _janitor.JanitorService(
                config_path=pathlib.Path(tmp) / "janitor.json",
                audit_path=pathlib.Path(tmp) / "janitor-audit.jsonl",
                adapters={
                    "list_sessions": lambda: [],
                    "read_config": lambda: {},
                    "write_config": lambda _c: None,
                },
            )
            res = svc.run_tick(dry_run=False, trigger="manual")
            self.assertTrue(res["ok"])
            self.assertEqual(res["summary"]["phase_errors"], [])
            self.assertTrue(res["agy_orphan_reaper"].get("skipped"))
            self.assertEqual(res["agy_orphan_reaper"].get("reason"), "adapter_unavailable")


if __name__ == "__main__":
    unittest.main()
