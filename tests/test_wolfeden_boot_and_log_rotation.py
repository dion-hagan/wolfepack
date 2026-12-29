"""Hermetic tests for WolfeDen socket hardening, boot TTL caches, launcher log rotation & UI boot contracts.

Preserved from tests/test_wolfeden_502_ngrok.py after legacy ngrok removal (wp-e1k.4).
"""

import http.client
import io
import json
import pathlib
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import providers as _providers  # noqa: E402
import skill_curator as _curator  # noqa: E402
import server as _server  # noqa: E402


class _SimulatedWinError(OSError):
    """An OSError that deterministically carries a Windows ``winerror`` code."""

    def __init__(self, code, msg="simulated Winsock failure"):
        super().__init__(code, msg)
        self._code = code

    @property
    def winerror(self):
        return self._code


def _call_handle_error(server, exc, request=("127.0.0.1", 55555), client_address=("127.0.0.1", 44444)):
    """Invoke ``server.handle_error`` from inside an except block."""
    try:
        raise exc
    except BaseException:
        server.handle_error(request, client_address)
    return request, client_address


def _working_tree_diff(relpath):
    """Read-only ``git diff HEAD -- <relpath>``, or None when git is unusable."""
    try:
        proc = subprocess.run(
            ["git", "diff", "HEAD", "--", relpath],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


class TestWolfeDenServerSocketAndLogging(unittest.TestCase):
    def test_request_queue_size_at_least_128(self):
        self.assertGreaterEqual(_server.WolfeDenServer.request_queue_size, 128)

    def test_handle_error_suppresses_client_disconnects(self):
        server = _server.WolfeDenServer.__new__(_server.WolfeDenServer)
        cases = [
            ("broken pipe", BrokenPipeError()),
            ("connection reset", ConnectionResetError()),
            ("connection aborted", ConnectionAbortedError()),
            ("winerror 10053", _SimulatedWinError(10053)),
            ("winerror 10054", _SimulatedWinError(10054)),
        ]
        for name, exc in cases:
            with self.subTest(name):
                err_buf = io.StringIO()
                with mock.patch.object(socketserver.BaseServer, "handle_error") as super_mock, \
                        mock.patch.object(sys, "stderr", err_buf):
                    _call_handle_error(server, exc)
                super_mock.assert_not_called()
                self.assertEqual(err_buf.getvalue(), "", "suppressed errors must not print a traceback")

    def test_handle_error_delegates_genuine_errors(self):
        server = _server.WolfeDenServer.__new__(_server.WolfeDenServer)
        genuine = [
            ("runtime error", RuntimeError("real bug")),
            ("plain OSError", OSError(2, "generic os error")),
            ("winerror outside 10053/10054", _SimulatedWinError(10051)),
        ]
        for name, exc in genuine:
            with self.subTest(name):
                with mock.patch.object(socketserver.BaseServer, "handle_error") as super_mock:
                    req, addr = _call_handle_error(server, exc)
                super_mock.assert_called_once_with(req, addr)

    def test_log_message_writes_local_timestamp_prefix(self):
        h = _server.WolfeDenHandler.__new__(_server.WolfeDenHandler)
        h.client_address = ("127.0.0.1", 54321)
        h.address_string = lambda: "127.0.0.1"
        buf = io.StringIO()
        before = time.time()
        with mock.patch.object(sys, "stderr", buf):
            h.log_message("%s %s", "GET /api/health", "200")
        after = time.time()
        out = buf.getvalue()
        m = re.match(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] (\S+) - (.*?)\n$", out)
        self.assertIsNotNone(m, "log line lacks the [YYYY-MM-DD HH:MM:SS] prefix: %r" % out)
        ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        self.assertGreaterEqual(ts, before - 5.0)
        self.assertLessEqual(ts, after + 5.0)
        self.assertEqual(m.group(2), "127.0.0.1")
        self.assertEqual(m.group(3), "GET /api/health 200")


class _HermeticHttpMixin:
    """Minimal hermetic WolfeDenServer on an ephemeral loopback port."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self._saved_demo = _server.DEMO_MODE
        _server.DEMO_MODE = False
        _server._invalidate_providers_cache()
        _server._invalidate_skills_audit_cache()
        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)
        _server.DEMO_MODE = self._saved_demo
        _server._invalidate_providers_cache()
        _server._invalidate_skills_audit_cache()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        conn.close()
        return resp.status, (json.loads(data) if data else {})


class TestHeavyBootEndpointTTLCaches(_HermeticHttpMixin, unittest.TestCase):
    def test_providers_ttl_cache_hit_within_15s(self):
        self.assertEqual(_server._PROVIDERS_CACHE_TTL_S, 15.0)
        detect_mock = mock.Mock(return_value=[{"id": "claude", "available": True}])
        with mock.patch.object(_providers, "detect_providers", detect_mock):
            st1, b1 = self._req("GET", "/api/providers")
            st2, b2 = self._req("GET", "/api/providers")
        self.assertEqual((st1, st2), (200, 200))
        detect_mock.assert_called_once_with(probe_local=True)
        self.assertEqual(b1["providers"], [{"id": "claude", "available": True}])
        self.assertEqual(b1, b2, "second call inside the TTL must serve the cached payload")
        self.assertIsInstance(b1.get("models"), list)
        self.assertTrue(b1["models"], "models list must not be empty")

    def test_providers_refresh_param_bypasses_cache(self):
        detect_mock = mock.Mock(return_value=[{"id": "claude", "available": True}])
        with mock.patch.object(_providers, "detect_providers", detect_mock):
            self._req("GET", "/api/providers")
            self.assertEqual(detect_mock.call_count, 1)
            st, _body = self._req("GET", "/api/providers?refresh=1")
            self.assertEqual(st, 200)
            self.assertEqual(detect_mock.call_count, 2, "?refresh=1 must bypass the TTL cache")
            st, _body = self._req("GET", "/api/providers?refresh=0")
            self.assertEqual(st, 200)
            self.assertEqual(detect_mock.call_count, 2, "?refresh=0 must still hit the cache")
            st, _body = self._req("GET", "/api/providers?refresh=true")
            self.assertEqual(st, 200)
            self.assertEqual(detect_mock.call_count, 3, "?refresh=true must bypass the TTL cache")

    def test_providers_ttl_expiry_reruns_detection(self):
        clock = {"t": 5000.0}
        fake_time = mock.Mock()
        fake_time.monotonic.side_effect = lambda: clock["t"]
        detect_mock = mock.Mock(return_value=[{"id": "claude", "available": True}])
        with mock.patch.object(_server, "time", fake_time), \
                mock.patch.object(_providers, "detect_providers", detect_mock):
            _server._get_providers_cached()
            self.assertEqual(detect_mock.call_count, 1)
            clock["t"] += 14.0
            _server._get_providers_cached()
            self.assertEqual(detect_mock.call_count, 1, "14 s < 15 s TTL must stay cached")
            clock["t"] += 2.0
            _server._get_providers_cached()
            self.assertEqual(detect_mock.call_count, 2, "16 s > 15 s TTL must re-detect")

    def test_providers_cache_returns_defensive_copies(self):
        detect_mock = mock.Mock(return_value=[{"id": "claude", "available": True}])
        with mock.patch.object(_providers, "detect_providers", detect_mock):
            first = _server._get_providers_cached()
            first["providers"].append({"id": "tampered"})
            second = _server._get_providers_cached()
        self.assertEqual(second["providers"], [{"id": "claude", "available": True}])

    def test_skills_audit_ttl_cache_hit_and_refresh(self):
        self.assertEqual(_server._SKILLS_AUDIT_CACHE_TTL_S, 30.0)
        audit_mock = mock.Mock(return_value={"skills": [], "warnings": []})
        recall_stub = {"stub": "recall"}
        with mock.patch.object(_curator, "audit_skills", audit_mock), \
                mock.patch.object(_server, "_get_recall_index", mock.Mock(return_value=recall_stub)):
            st1, b1 = self._req("GET", "/api/skills/audit")
            st2, b2 = self._req("GET", "/api/skills/audit")
            self.assertEqual((st1, st2), (200, 200))
            self.assertEqual(b1, {"skills": [], "warnings": []})
            self.assertEqual(b1, b2)
            self.assertEqual(audit_mock.call_count, 1, "second call inside the TTL must hit the cache")
            st3, _b3 = self._req("GET", "/api/skills/audit?refresh=1")
            self.assertEqual(st3, 200)
            self.assertEqual(audit_mock.call_count, 2, "?refresh=1 must force a re-audit")
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["repo_dir"], _server.ROOT)
        self.assertEqual(kwargs["recall_index"], recall_stub)

    def test_skills_audit_ttl_expiry_reruns_audit(self):
        clock = {"t": 900.0}
        fake_time = mock.Mock()
        fake_time.monotonic.side_effect = lambda: clock["t"]
        audit_mock = mock.Mock(return_value={"skills": []})
        with mock.patch.object(_server, "time", fake_time), \
                mock.patch.object(_curator, "audit_skills", audit_mock), \
                mock.patch.object(_server, "_get_recall_index", mock.Mock(return_value={})):
            _server._get_skills_audit_cached()
            clock["t"] += 29.0
            _server._get_skills_audit_cached()
            self.assertEqual(audit_mock.call_count, 1, "29 s < 30 s TTL must stay cached")
            clock["t"] += 2.0
            _server._get_skills_audit_cached()
            self.assertEqual(audit_mock.call_count, 2, "31 s > 30 s TTL must re-audit")

    def test_approve_proposal_invalidates_skills_audit_cache(self):
        audit_mock = mock.Mock(return_value={"skills": []})
        approve_mock = mock.Mock(return_value={"id": "prop-1", "status": "approved"})
        with mock.patch.object(_curator, "audit_skills", audit_mock), \
                mock.patch.object(_server, "_get_recall_index", mock.Mock(return_value={})), \
                mock.patch.object(_curator, "approve_proposal", approve_mock):
            st, _body = self._req("GET", "/api/skills/audit")
            self.assertEqual(st, 200)
            self.assertEqual(audit_mock.call_count, 1)
            st2, body2 = self._req(
                "POST",
                "/api/skills/proposals/prop-1/approve",
                body={},
                headers={_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()},
            )
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])
            approve_mock.assert_called_once()
            self.assertEqual(audit_mock.call_count, 1, "the mutation itself must not re-run the audit")
            st3, _body3 = self._req("GET", "/api/skills/audit")
            self.assertEqual(st3, 200)
            self.assertEqual(audit_mock.call_count, 2, "approve must invalidate the audit cache")

    def test_reject_proposal_invalidates_skills_audit_cache(self):
        audit_mock = mock.Mock(return_value={"skills": []})
        reject_mock = mock.Mock(return_value={"id": "prop-2", "status": "rejected"})
        with mock.patch.object(_curator, "audit_skills", audit_mock), \
                mock.patch.object(_server, "_get_recall_index", mock.Mock(return_value={})), \
                mock.patch.object(_curator, "reject_proposal", reject_mock):
            st, _body = self._req("GET", "/api/skills/audit")
            self.assertEqual(st, 200)
            self.assertEqual(audit_mock.call_count, 1)
            st2, body2 = self._req(
                "POST",
                "/api/skills/proposals/prop-2/reject",
                body={"reason": "duplicate"},
                headers={_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()},
            )
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])
            reject_mock.assert_called_once()
            self.assertEqual(audit_mock.call_count, 1, "the mutation itself must not re-run the audit")
            st3, _body3 = self._req("GET", "/api/skills/audit")
            self.assertEqual(st3, 200)
            self.assertEqual(audit_mock.call_count, 2, "reject must invalidate the audit cache")


class TestLauncherPs1AndUiContracts(unittest.TestCase):
    def setUp(self):
        self.ps1 = (WOLFEDEN_DIR / "launch-wolfeden.ps1").read_text(encoding="utf-8")
        self.html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")

    def test_launcher_has_retry_probe_and_log_rotation(self):
        self.assertIn("function Test-WolfeDenUpWithRetry", self.ps1)
        self.assertIn("for ($attempt = 1; $attempt -le 2; $attempt++)", self.ps1)
        self.assertIn("function Rotate-LogIfOversized", self.ps1)
        self.assertIn("Rotate-LogIfOversized -Path $stderrLog", self.ps1)
        self.assertIn("Rotate-LogIfOversized -Path $stdoutLog", self.ps1)

    def test_index_html_502_retry_backoff(self):
        self.assertIn("function scheduleSidebarReconnectRetry", self.html)
        self.assertIn("const sidebarReconnectRetryDelays = [1000, 2500, 5000];", self.html)
        self.assertGreaterEqual(self.html.count("=== 502"), 2)
        self.assertIn('clearSidebarReconnectRetry("config")', self.html)
        self.assertIn('clearSidebarReconnectRetry("sessions")', self.html)

    def test_index_html_boot_fetches_are_staggered(self):
        light = re.compile(
            r"setTimeout\(function\s*\(\)\s*\{\s*fetchSchedules\(\);\s*fetchMemoryAndSkills\(\);\s*\},\s*\d+\)",
            re.DOTALL,
        )
        heavy = re.compile(
            r"setTimeout\(function\s*\(\)\s*\{(?P<body>[^}]*fetchProviders\(\);[^}]*)\},\s*\d+\)",
            re.DOTALL,
        )
        self.assertRegex(self.html, light,
                         "fetchMemoryAndSkills must boot inside a staggered setTimeout")
        m = heavy.search(self.html)
        self.assertIsNotNone(
            m,
            "non-critical boot fetches must be staggered behind the critical ones",
        )
        body = m.group("body")
        for call in (
            "fetchProviders();",
            "fetchRoutingStatus(false);",
            "fetchCcrStatus();",
            "fetchCouncils();",
            "fetchTasks();",
            "fetchRestartStatus();",
            "fetchRestartResume();",
            "fetchPulseStatus();",
        ):
            self.assertIn(
                call,
                body,
                f"{call} must remain inside the staggered non-critical boot setTimeout",
            )

    def test_terminal_drawer_and_restart_paths_untouched(self):
        self.assertIn("function renderDrawerTerminal()", self.html)
        self.assertIn('state.drawerTab === "terminal"', self.html)
        diff = _working_tree_diff("packages/wolfeden/index.html")
        if diff is None:
            self.skipTest("git working-tree diff unavailable")
        changed = [
            ln for ln in diff.splitlines()
            if ln[:1] in ("+", "-") and not ln.startswith(("+++", "---"))
        ]
        for ln in changed:
            self.assertNotIn("renderDrawerTerminal", ln)
            self.assertNotIn("restart", ln.lower())


if __name__ == "__main__":
    unittest.main()
