#!/usr/bin/env python3
"""Hermetic regression tests for Pytest Ngrok Tunnel Protection (Bead wp-4y0.10).

Verifies that under pytest (``PYTEST_CURRENT_TEST``) or
``WOLFEDEN_DISABLE_NGROK=1`` (set by ``tests/_isolation.py``), WolfeDen:
1. Never spawns a real ``ngrok`` binary via ``subprocess.Popen`` (including via
   ``_start_ngrok``, ``_spawn_ngrok_process``, ``PATCH /api/config``, or
   ``server.main``).
2. Never probes or kills host ``ngrok`` processes via ``subprocess.run`` or
   ``os.kill`` (``_stop_ngrok``, ``_cleanup_orphaned_ngrok``,
   ``_find_orphaned_ngrok_pids``, ``_terminate_ngrok_pid``,
   ``_list_ngrok_processes``, ``_process_is_ngrok``).
3. Never reads, creates, modifies, or unlinks live
   ``~/.claude/wolfeden-ngrok.pid`` or ``~/.claude/wolfeden-ngrok.log``.
4. Sandboxes ``WOLFEDEN_NGROK_PID_PATH`` and ``WOLFEDEN_NGROK_LOG_PATH`` inside
   the temp test sandbox via ``tests/_isolation.install_test_sandbox()``.
"""
from __future__ import annotations

import builtins
import contextlib
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import (  # noqa: E402
    REAL_CLAUDE_DIR,
    get_sandbox_root,
    install_test_sandbox,
    is_under_live_home_state,
    reset_server_caches,
)

install_test_sandbox()

import server as _server  # noqa: E402

_LIVE_NGROK_PID_PATH = REAL_CLAUDE_DIR / "wolfeden-ngrok.pid"
_LIVE_NGROK_LOG_PATH = REAL_CLAUDE_DIR / "wolfeden-ngrok.log"

_NGROK_ENABLE_CFG = {
    "ngrok_enabled": True,
    "ngrok_domain": "example-test.ngrok.io",
    "ngrok_oauth_provider": "google",
    "ngrok_oauth_email": "ops@example.com",
}


def _stat_snapshot(path: pathlib.Path):
    if not path.exists():
        return (False, None, None)
    st = path.stat()
    return (True, st.st_mtime_ns, st.st_size)


class TestNgrokIsolationGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self._saved_proc = _server._NGROK_PROC
        self._saved_status = dict(_server._NGROK_STATUS)
        self._saved_gen = _server._NGROK_GENERATION
        self.addCleanup(self._restore_ngrok_globals)

    def _restore_ngrok_globals(self) -> None:
        with _server._NGROK_LOCK:
            _server._NGROK_PROC = self._saved_proc
            _server._NGROK_STATUS = dict(self._saved_status)
            _server._NGROK_GENERATION = self._saved_gen

    def test_isolation_sandbox_disables_ngrok_and_redirects_paths(self) -> None:
        root = get_sandbox_root()
        self.assertIsNotNone(root)
        self.assertEqual(os.environ.get("WOLFEDEN_DISABLE_NGROK"), "1")
        self.assertNotIn("WOLFEDEN_ALLOW_NGROK_IN_TEST", os.environ)
        self.assertTrue(_server._is_ngrok_disabled_by_env())

        for attr in ("WOLFEDEN_NGROK_PID_PATH", "WOLFEDEN_NGROK_LOG_PATH"):
            val = getattr(_server, attr)
            self.assertFalse(
                is_under_live_home_state(val),
                f"server.{attr} points at live home state: {val}",
            )
            resolved = pathlib.Path(val).resolve()
            self.assertTrue(
                resolved == root or root in resolved.parents,
                f"server.{attr} escaped sandbox: {resolved}",
            )

    def test_disabled_predicate_triggers_on_pytest_or_env_var(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"PYTEST_CURRENT_TEST": "tests/test_ngrok_isolation.py::x (call)"},
            clear=False,
        ):
            os.environ.pop("WOLFEDEN_DISABLE_NGROK", None)
            os.environ.pop("WOLFEDEN_ALLOW_NGROK_IN_TEST", None)
            self.assertTrue(_server._is_ngrok_disabled_by_env())

        for truthy in ("1", "true", "TRUE", "yes", "Yes"):
            with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_NGROK": truthy}, clear=False):
                os.environ.pop("PYTEST_CURRENT_TEST", None)
                os.environ.pop("WOLFEDEN_ALLOW_NGROK_IN_TEST", None)
                self.assertTrue(_server._is_ngrok_disabled_by_env(), f"expected disabled for {truthy!r}")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PYTEST_CURRENT_TEST", None)
            os.environ.pop("WOLFEDEN_DISABLE_NGROK", None)
            os.environ.pop("WOLFEDEN_ALLOW_NGROK_IN_TEST", None)
            self.assertFalse(_server._is_ngrok_disabled_by_env())

        # Explicit opt-in overrides test guard when unit tests mock Popen.
        with mock.patch.dict(
            os.environ,
            {
                "PYTEST_CURRENT_TEST": "tests/test_wolfeden_502_ngrok.py::x",
                "WOLFEDEN_DISABLE_NGROK": "1",
                "WOLFEDEN_ALLOW_NGROK_IN_TEST": "1",
            },
            clear=False,
        ):
            self.assertFalse(_server._is_ngrok_disabled_by_env())

    def test_start_and_stop_ngrok_are_noop_and_never_touch_popen_or_pid_file(self) -> None:
        sentinel_pid = self.tmp / "wolfeden-ngrok.pid"
        sentinel_pid.write_text("987654", encoding="utf-8")
        live_pid_before = _stat_snapshot(_LIVE_NGROK_PID_PATH)
        live_log_before = _stat_snapshot(_LIVE_NGROK_LOG_PATH)

        popen_boom = mock.Mock(side_effect=AssertionError("subprocess.Popen must never be called"))
        run_boom = mock.Mock(side_effect=AssertionError("subprocess.run must never be called"))
        kill_boom = mock.Mock(side_effect=AssertionError("os.kill must never be called"))

        with mock.patch.object(_server, "WOLFEDEN_NGROK_PID_PATH", sentinel_pid), \
                mock.patch.object(_server.subprocess, "Popen", popen_boom), \
                mock.patch.object(_server.subprocess, "run", run_boom), \
                mock.patch.object(_server.os, "kill", kill_boom):
            # Test both port=1 (the live incident port!) and 4100.
            st1 = _server._start_ngrok(1, dict(_NGROK_ENABLE_CFG))
            self.assertEqual(st1["state"], "disabled")
            self.assertTrue(st1.get("disabled"))
            self.assertIsNone(st1["url"])
            self.assertIsNone(_server._NGROK_PROC)

            st_get = _server._get_ngrok_status()
            self.assertEqual(st_get["state"], "disabled")
            self.assertFalse(st_get["installed"])

            st_stop = _server._stop_ngrok()
            self.assertEqual(st_stop["state"], "disabled")

            # Orphan helpers & PID helpers must also be complete no-ops.
            self.assertEqual(_server._list_ngrok_processes(), [])
            self.assertEqual(_server._find_orphaned_ngrok_pids(4100, "example-test.ngrok.io"), set())
            self.assertIsNone(_server._process_is_ngrok(987654))
            self.assertIsNone(_server._read_ngrok_pid_file())
            _server._write_ngrok_pid(123456)
            _server._cleanup_orphaned_ngrok(4100, "example-test.ngrok.io")
            _server._terminate_ngrok_pid(987654)
            _server._clear_ngrok_pid()

            # Direct _spawn_ngrok_process must fail closed before Popen.
            with self.assertRaises(RuntimeError):
                _server._spawn_ngrok_process(["ngrok", "http", "127.0.0.1:1"])

        popen_boom.assert_not_called()
        run_boom.assert_not_called()
        kill_boom.assert_not_called()
        # Sentinel PID file must remain completely untouched (not overwritten or unlinked).
        self.assertTrue(sentinel_pid.exists())
        self.assertEqual(sentinel_pid.read_text(encoding="utf-8"), "987654")
        # Live ~/.claude/wolfeden-ngrok.{pid,log} must remain completely untouched.
        self.assertEqual(_stat_snapshot(_LIVE_NGROK_PID_PATH), live_pid_before)
        self.assertEqual(_stat_snapshot(_LIVE_NGROK_LOG_PATH), live_log_before)

    def test_start_ngrok_disabled_under_pytest_current_test_alone(self) -> None:
        popen_boom = mock.Mock(side_effect=AssertionError("subprocess.Popen must never be called"))
        with mock.patch.dict(
            os.environ,
            {"PYTEST_CURRENT_TEST": "tests/test_ngrok_isolation.py::solo (call)"},
            clear=False,
        ), mock.patch.object(_server.subprocess, "Popen", popen_boom):
            os.environ.pop("WOLFEDEN_DISABLE_NGROK", None)
            os.environ.pop("WOLFEDEN_ALLOW_NGROK_IN_TEST", None)
            st = _server._start_ngrok(1, dict(_NGROK_ENABLE_CFG))
        self.assertEqual(st["state"], "disabled")
        popen_boom.assert_not_called()

    def test_main_never_starts_ngrok_when_disabled(self) -> None:
        class _FakeServer:
            server_address = ("127.0.0.1", 4199)

            def __init__(self, addr, handler):
                pass

            def serve_forever(self):
                pass

            def server_close(self):
                pass

        popen_boom = mock.Mock(side_effect=AssertionError("subprocess.Popen must never be called"))
        start_spy = mock.Mock(side_effect=AssertionError("_start_ngrok must not be called in main() when disabled"))
        with mock.patch.object(_server, "WolfeDenServer", _FakeServer), \
                mock.patch.object(_server, "_read_wolfeden_config", return_value=dict(_NGROK_ENABLE_CFG)), \
                mock.patch.object(_server, "_start_ngrok", start_spy), \
                mock.patch.object(_server.subprocess, "Popen", popen_boom), \
                mock.patch.object(_server, "_start_auto_update_thread"), \
                mock.patch.object(_server, "_start_recall_indexer_thread"), \
                mock.patch.object(_server, "_start_parent_wake_watcher_thread"), \
                mock.patch.object(_server, "_get_cron_scheduler", return_value=mock.Mock()), \
                mock.patch.object(_server, "_get_pr_monitor", return_value=mock.Mock()), \
                mock.patch.object(_server, "_get_pulse_service", return_value=mock.Mock()), \
                mock.patch.object(_server._council, "reconcile_orphaned_councils"), \
                mock.patch.object(_server._SIDEBAR_SSE_HUB, "shutdown"), \
                mock.patch.object(_server._WARM_POOL, "shutdown_all"), \
                mock.patch.object(_server, "_CRON_SCHEDULER", None), \
                mock.patch.object(_server, "_PR_MONITOR", None), \
                mock.patch.object(_server, "_PULSE_SERVICE", None), \
                mock.patch.object(builtins, "print"):
            rc = _server.main(["--host", "127.0.0.1", "--port", "1"])
        self.assertEqual(rc, 0)
        start_spy.assert_not_called()
        popen_boom.assert_not_called()


class TestNgrokConfigHttpIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.config_path = self.root / "wolfeden.json"
        self.pid_path = self.root / "wolfeden-ngrok.pid"
        self.pid_path.write_text("555444", encoding="utf-8")
        self.config_path.write_text(json.dumps({"ngrok_enabled": False}) + "\n", encoding="utf-8", newline="\n")

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_NGROK_PID_PATH", self.pid_path))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_NGROK_LOG_PATH", self.root / "wolfeden-ngrok.log"))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_SERVER_HOST", "127.0.0.1"))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))

        reset_server_caches()
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            reset_server_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    def test_patch_api_config_ngrok_enabled_never_spawns_ngrok_or_touches_pid(self) -> None:
        live_pid_before = _stat_snapshot(_LIVE_NGROK_PID_PATH)
        popen_boom = mock.Mock(side_effect=AssertionError("subprocess.Popen must never be called"))
        run_boom = mock.Mock(side_effect=AssertionError("subprocess.run must never be called"))

        with mock.patch.object(_server.subprocess, "Popen", popen_boom), \
                mock.patch.object(_server.subprocess, "run", run_boom):
            st, body = self._req("PATCH", "/api/config", dict(_NGROK_ENABLE_CFG))
            self.assertEqual(st, 200)
            self.assertTrue(body.get("ngrok_enabled"))
            self.assertEqual((body.get("ngrok_status") or {}).get("state"), "disabled")

            st2, body2 = self._req("PATCH", "/api/config", {"ngrok_enabled": False})
            self.assertEqual(st2, 200)
            self.assertFalse(body2.get("ngrok_enabled"))
            self.assertEqual((body2.get("ngrok_status") or {}).get("state"), "disabled")

        popen_boom.assert_not_called()
        run_boom.assert_not_called()
        self.assertTrue(self.pid_path.exists())
        self.assertEqual(self.pid_path.read_text(encoding="utf-8"), "555444")
        self.assertEqual(_stat_snapshot(_LIVE_NGROK_PID_PATH), live_pid_before)


if __name__ == "__main__":
    unittest.main()
