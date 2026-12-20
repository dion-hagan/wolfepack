"""Hermetic tests for bg_tasks.py Python 3.13 _pyrepl fix + runaway log cap (wp-4y0.4).

Covers:
  1. ``PYTHON_BASIC_REPL=1`` and ``PYTHONUTF8=1`` injected via ``setdefault``
     (preserving explicit caller overrides) and ``stdin=subprocess.DEVNULL``.
  2. Headless bare ``python`` invocation (both argv list and shell string) exits
     cleanly without spinning in Python 3.13 ``_pyrepl/windows_console.py``.
  3. Runaway output tasks (both line-oriented and no-newline bursts) hit the
     configurable byte cap (4 KB / 2 KB in tests), write a bounded truncation
     notice, terminate the child process tree cleanly, mark the task
     ``failed`` / ``truncated=True`` / ``log_truncated=True``, notify SSE
     subscribers and completion wakes, and keep disk logs strictly bounded.
  4. ``WOLFEPACK_BG_TASK_MAX_LOG_BYTES`` env override & payload validation.

Every test creates an isolated temp directory and terminates all tasks via
``shutdown_all(include_daemons=True)`` in ``addCleanup`` so zero stray
processes ever remain.
"""
from __future__ import annotations

import os
import pathlib
import queue
import shutil
import subprocess
import sys
import tempfile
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

import bg_tasks as _bg_tasks  # noqa: E402


def _human() -> dict:
    return {
        "kind": "human",
        "authenticated": True,
        "thread_id": "",
        "tier": "human",
        "project_id": "",
    }


class TestBgTasksPyreplAndLogCap(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-bgtasks-pyrepl-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.log_dir = self.tmp / "logs"
        self.log_dir.mkdir()
        self.work_dir = self.tmp / "work"
        self.work_dir.mkdir()

    def _make_mgr(self, *, max_log_bytes=None, wakes=None, events=None):
        kwargs = {"log_dir": self.log_dir}
        if max_log_bytes is not None:
            kwargs["max_log_bytes"] = max_log_bytes
        if wakes is not None:
            kwargs["wake_fn"] = lambda tid, msg, meta: wakes.append((tid, msg, meta))
        if events is not None:
            kwargs["on_event"] = lambda name, payload: events.append((name, payload))
        mgr = _bg_tasks.BackgroundTaskManager(**kwargs)
        self.addCleanup(mgr.shutdown_all, include_daemons=True)
        return mgr

    def _wait_terminal(self, mgr, task_id, *, timeout=10.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = mgr.get_task(task_id, caller=_human(), srv=None)
            status = str((last.get("task") or {}).get("status") or "")
            if status in _bg_tasks.TERMINAL_STATUSES:
                return last
            time.sleep(0.05)
        raise AssertionError(f"task {task_id} did not finish within {timeout}s (last={last!r})")

    # -- 1. Env defaults & DEVNULL stdin -------------------------------------

    def test_build_spawn_env_defaults_and_preserves_overrides(self):
        base = {"PATH": "/usr/bin", "CUSTOM_KEY": "keep-me"}
        built = _bg_tasks._build_spawn_env(base)
        self.assertEqual(built["PYTHON_BASIC_REPL"], "1")
        self.assertEqual(built["PYTHONUTF8"], "1")
        self.assertEqual(built["CUSTOM_KEY"], "keep-me")
        # Caller override is preserved via setdefault
        custom = {"PYTHON_BASIC_REPL": "0", "PYTHONUTF8": "0", "EXTRA": "yes"}
        built_override = _bg_tasks._build_spawn_env(custom)
        self.assertEqual(built_override["PYTHON_BASIC_REPL"], "0")
        self.assertEqual(built_override["PYTHONUTF8"], "0")
        self.assertEqual(built_override["EXTRA"], "yes")

    def test_spawn_process_passes_devnull_and_pyrepl_env(self):
        captured = {}

        def _fake_popen(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return mock.MagicMock()

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PYTHON_BASIC_REPL", None)
            os.environ.pop("PYTHONUTF8", None)
            with mock.patch.object(subprocess, "Popen", side_effect=_fake_popen):
                _bg_tasks._spawn_process([sys.executable, "-V"], False, str(self.work_dir), False)

        self.assertEqual(captured["kwargs"]["stdin"], subprocess.DEVNULL)
        self.assertEqual(captured["kwargs"]["env"]["PYTHON_BASIC_REPL"], "1")
        self.assertEqual(captured["kwargs"]["env"]["PYTHONUTF8"], "1")

    def test_real_child_observes_pyrepl_and_utf8_env(self):
        mgr = self._make_mgr()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PYTHON_BASIC_REPL", None)
            os.environ.pop("PYTHONUTF8", None)
            snap = mgr.start_task(
                {
                    "command": [
                        sys.executable,
                        "-u",
                        "-c",
                        "import os; print(os.environ.get('PYTHON_BASIC_REPL'), os.environ.get('PYTHONUTF8'))",
                    ],
                    "cwd": str(self.work_dir),
                    "kind": "oneshot",
                    "timeout_s": 15,
                },
                caller=_human(),
                srv=None,
            )
        final = self._wait_terminal(mgr, snap["id"], timeout=10.0)
        self.assertEqual(final["task"]["status"], "done")
        self.assertEqual(final["task"]["exit_code"], 0)
        self.assertIn("1 1", final["output"])

    # -- 2. Headless bare `python` invocation --------------------------------

    def test_headless_bare_python_exits_cleanly_without_pyrepl_loop(self):
        mgr = self._make_mgr(max_log_bytes=4096)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PYTHON_BASIC_REPL", None)
            # Both argv list and shell command forms must exit cleanly on EOF stdin.
            for cmd in ([sys.executable], f'"{sys.executable}"'):
                t0 = time.monotonic()
                snap = mgr.start_task(
                    {
                        "command": cmd,
                        "cwd": str(self.work_dir),
                        "kind": "oneshot",
                        "timeout_s": 10,
                    },
                    caller=_human(),
                    srv=None,
                )
                final = self._wait_terminal(mgr, snap["id"], timeout=8.0)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 6.0, f"headless python took too long ({elapsed:.2f}s)")
                self.assertEqual(final["task"]["status"], "done")
                self.assertEqual(final["task"]["exit_code"], 0)
                self.assertFalse(final["task"]["log_truncated"])
                log_text = pathlib.Path(final["task"]["log_path"]).read_text(
                    encoding="utf-8", errors="replace"
                )
                self.assertNotIn("_pyrepl", log_text)
                self.assertNotIn("WinError 123", log_text)

    # -- 3. Runaway log cap enforcement (lines & no-newline burst) -----------

    def test_runaway_line_output_hits_cap_truncates_and_terminates_child(self):
        wakes = []
        events = []
        cap = 4096
        mgr = self._make_mgr(max_log_bytes=cap, wakes=wakes, events=events)
        runaway_code = (
            "import sys\n"
            "for i in range(200000):\n"
            "    sys.stdout.write(f'runaway-line-{i:06d}-' + ('X' * 120) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        t0 = time.monotonic()
        snap = mgr.start_task(
            {
                "command": [sys.executable, "-u", "-c", runaway_code],
                "cwd": str(self.work_dir),
                "kind": "oneshot",
                "timeout_s": 30,
                "owner_thread_id": "harness:alpha-owner",
                "notify_on_done": True,
                "label": "runaway-lines",
            },
            caller=_human(),
            srv=None,
        )
        tid = snap["id"]
        _sub_snap, initial, _off, _trunc, q, unsub = mgr.subscribe(tid, caller=_human(), srv=None)
        self.addCleanup(unsub)

        seen_chunks = [initial]
        done_event = None
        deadline = time.monotonic() + 10.0
        while done_event is None and time.monotonic() < deadline:
            try:
                item = q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item.get("type") == "chunk":
                seen_chunks.append(str(item.get("text") or ""))
            elif item.get("type") == "done":
                done_event = item

        elapsed = time.monotonic() - t0
        self.assertIsNotNone(done_event, "subscriber never received terminal done event")
        self.assertLess(elapsed, 8.0, "runaway task should terminate quickly, not hit timeout")

        final = self._wait_terminal(mgr, tid, timeout=5.0)
        task = final["task"]
        self.assertEqual(task["status"], "failed")
        self.assertTrue(task["truncated"])
        self.assertTrue(task["log_truncated"])
        self.assertTrue(final["truncated"])
        self.assertIn("log_output_cap_exceeded", str(task.get("error") or ""))
        self.assertEqual(task["max_log_bytes"], cap)

        # Child process must be terminated (no stray process left running).
        rec = mgr._tasks[tid]
        proc = rec.get("proc")
        self.assertIsNotNone(proc)
        self.assertIsNotNone(proc.poll(), "runaway child process must be terminated")

        # Disk log is strictly bounded and carries the truncation notice.
        log_path = pathlib.Path(task["log_path"])
        self.assertTrue(log_path.is_file())
        log_size = log_path.stat().st_size
        self.assertLess(log_size, cap + 1024, f"log file grew unbounded: {log_size} bytes")
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("[wolfeden] log output cap exceeded", log_text)
        self.assertIn("terminating runaway task", log_text)
        self.assertIn("[wolfeden] log output cap exceeded", "".join(seen_chunks))

        # Completion wake delivered with failure context.
        wake_deadline = time.monotonic() + 3.0
        while not wakes and time.monotonic() < wake_deadline:
            time.sleep(0.05)
        self.assertEqual(len(wakes), 1)
        _target, msg, meta = wakes[0]
        self.assertEqual(meta["status"], "failed")
        self.assertIn("log_output_cap_exceeded", msg)
        self.assertIn("[wolfeden] log output cap exceeded", msg)

    def test_runaway_no_newline_burst_hits_cap_and_terminates(self):
        cap = 2048
        mgr = self._make_mgr(max_log_bytes=cap)
        burst_code = (
            "import sys\n"
            "while True:\n"
            "    sys.stdout.write('A' * 1024)\n"
            "    sys.stdout.flush()\n"
        )
        snap = mgr.start_task(
            {
                "command": [sys.executable, "-u", "-c", burst_code],
                "cwd": str(self.work_dir),
                "kind": "oneshot",
                "timeout_s": 30,
            },
            caller=_human(),
            srv=None,
        )
        final = self._wait_terminal(mgr, snap["id"], timeout=8.0)
        task = final["task"]
        self.assertEqual(task["status"], "failed")
        self.assertTrue(task["log_truncated"])
        self.assertTrue(task["truncated"])
        log_path = pathlib.Path(task["log_path"])
        self.assertLess(log_path.stat().st_size, cap + 1024)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("[wolfeden] log output cap exceeded", log_text)
        proc = mgr._tasks[snap["id"]].get("proc")
        self.assertIsNotNone(proc.poll())

    def test_daemon_exceeding_log_cap_stays_alive_and_bounds_disk_log(self):
        cap = 2048
        mgr = self._make_mgr(max_log_bytes=cap)
        daemon_code = (
            "import sys, time\n"
            "for i in range(80):\n"
            "    sys.stdout.write(f'daemon-line-{i:03d}-' + ('D' * 80) + '\\n')\n"
            "    sys.stdout.flush()\n"
            "print('DAEMON-' + 'ALIVE-AFTER-CAP', flush=True)\n"
            "time.sleep(30)\n"
        )
        snap = mgr.start_task(
            {
                "command": [sys.executable, "-u", "-c", daemon_code],
                "cwd": str(self.work_dir),
                "kind": "daemon",
                "ready_regex": "DAEMON-ALIVE-AFTER-CAP",
                "label": "noisy-daemon",
            },
            caller=_human(),
            srv=None,
        )
        tid = snap["id"]
        deadline = time.monotonic() + 8.0
        state = None
        while time.monotonic() < deadline:
            state = mgr.get_task(tid, caller=_human(), srv=None)
            if state["task"]["ready"]:
                break
            time.sleep(0.05)

        self.assertIsNotNone(state)
        task = state["task"]
        self.assertTrue(task["ready"], "daemon should keep streaming past cap and match ready_regex")
        self.assertEqual(task["status"], "running", "daemon must not be terminated by lifetime log cap")
        self.assertIsNone(task["error"])
        self.assertTrue(task["log_truncated"])
        self.assertIn("DAEMON-ALIVE-AFTER-CAP", state["output"])
        proc = mgr._tasks[tid].get("proc")
        self.assertIsNotNone(proc)
        self.assertIsNone(proc.poll(), "daemon process must still be running")

        # Disk log is strictly bounded and carries the daemon-specific notice.
        log_path = pathlib.Path(task["log_path"])
        self.assertLess(log_path.stat().st_size, cap + 1024)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("[wolfeden] daemon log file cap reached", log_text)
        self.assertNotIn("DAEMON-ALIVE-AFTER-CAP", log_text)

        # Stopping the daemon transitions cleanly to stopped.
        stopped = mgr.stop_task(tid, caller=_human(), srv=None)
        self.assertEqual(stopped["status"], "stopped")
        self.assertIsNotNone(proc.poll())

    def test_daemon_clean_exit_after_log_cap_settles_as_done(self):
        cap = 1024
        mgr = self._make_mgr(max_log_bytes=cap)
        daemon_code = (
            "import sys\n"
            "for i in range(40):\n"
            "    sys.stdout.write(f'line-{i:03d}-' + ('Z' * 64) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        snap = mgr.start_task(
            {
                "command": [sys.executable, "-u", "-c", daemon_code],
                "cwd": str(self.work_dir),
                "kind": "daemon",
            },
            caller=_human(),
            srv=None,
        )
        final = self._wait_terminal(mgr, snap["id"], timeout=8.0)
        self.assertEqual(final["task"]["status"], "done")
        self.assertEqual(final["task"]["exit_code"], 0)
        self.assertTrue(final["task"]["log_truncated"])
        self.assertIsNone(final["task"]["error"])

    # -- 4. Config / env override & validation -------------------------------

    def test_env_var_override_and_validation_for_max_log_bytes(self):
        with mock.patch.dict(os.environ, {"WOLFEPACK_BG_TASK_MAX_LOG_BYTES": "3072"}):
            self.assertEqual(_bg_tasks.default_max_log_bytes(), 3072)
            mgr = self._make_mgr()
            self.assertEqual(mgr.max_log_bytes, 3072)

        with mock.patch.dict(os.environ, {"WOLFEPACK_BG_TASK_MAX_LOG_BYTES": "64"}):
            self.assertEqual(_bg_tasks.default_max_log_bytes(), _bg_tasks.MIN_LOG_BYTES)

        with mock.patch.dict(os.environ, {"WOLFEPACK_BG_TASK_MAX_LOG_BYTES": "not-an-int"}):
            self.assertEqual(_bg_tasks.default_max_log_bytes(), _bg_tasks.MAX_LOG_BYTES)

        # Agent override cannot raise above manager_cap, but can lower it.
        self.assertEqual(
            _bg_tasks._validate_max_log_bytes(10_000_000, manager_cap=4096, is_human=False),
            4096,
        )
        self.assertEqual(
            _bg_tasks._validate_max_log_bytes(1024, manager_cap=4096, is_human=False),
            1024,
        )
        for bad in (True, False, 0, -5, "4096"):
            with self.assertRaises(_bg_tasks.TaskError):
                _bg_tasks._validate_max_log_bytes(bad, manager_cap=4096, is_human=True)


if __name__ == "__main__":
    unittest.main()
