"""Hermetic tests for Queue #9 Part A: WolfeDen 502 hardening & ngrok log lifecycle.

Covers the Part A requirements from docs/specs/wolfeden-502-ngrok-howl-logs-spec.md:

1. Socket & logging hardening (TestWolfeDenServerSocketAndLogging):
   request_queue_size >= 128, handle_error suppression of client disconnects
   (BrokenPipe/ConnectionReset/ConnectionAborted and winerror 10053/10054),
   timestamped request logging, and ngrok log rotation.
2. Heavy boot endpoint TTL caches (TestHeavyBootEndpointTTLCaches):
   /api/providers (15 s TTL) and /api/skills/audit (30 s TTL) with the
   ?refresh=1 bypass and proposal-mutation invalidation.
3. ngrok lifecycle hardening (TestNgrokLifecycleHardening): stdout pipe drain
   beyond the 4 KB Windows pipe buffer with bounded recent lines, PID file
   persistence, orphan-cleanup-before-spawn ordering, watchdog exponential
   backoff / max-fast-failures / permanent-error / healthy-reset behaviour,
   and bind-before-ngrok startup order in main().
4. Launcher & UI static contracts (TestLauncherPs1AndUiContracts):
   launch-wolfeden.ps1 retry probe, ngrok PID cleanup and log rotation;
   index.html 502 retry backoff, staggered boot fetches, and the untouched
   terminal-drawer / restart code paths.

Hermeticity guarantees:
- No ngrok binary is ever spawned and no network call is made: subprocess.Popen,
  _ngrok_binary, orphan inspection (_find_orphaned_ngrok_pids,
  _terminate_ngrok_pid, _list_ngrok_processes) and _SHUTDOWN_EVENT.wait are
  all mocked; _poll_ngrok_tunnel (the only urlopen user) is mocked too.
- Every path (log, PID, HTTP server) is per-test temp/ephemeral.
- Watchdog tests drive _watch_ngrok_loop synchronously with recorded (never
  slept) waits, so the suite runs in a couple of seconds and tearDown waits
  for any drain/watch thread to retire before restoring globals.
"""

import builtins
import contextlib
import http.client
import io
import json
import os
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

# Realistic ngrok log lines: one permanent (bad authtoken), one transient.
_PERMANENT_LINE = 'lvl=eror msg="ERR_NGROK_105 invalid authtoken"'
_TRANSIENT_LINE = 'lvl=eror msg="dial tcp 127.0.0.1:4040: connect: connection refused"'

_NGROK_CFG = {
    "ngrok_enabled": True,
    "ngrok_oauth_provider": "google",
    "ngrok_oauth_email": "ops@example.com",
}

_UNSET = object()


class _FakeNgrokProc:
    """Deterministic stand-in for subprocess.Popen.

    ``poll_script`` is a list of poll() results consumed one per call; once
    exhausted, ``exit_code`` decides (None = still running). ``terminate`` /
    ``kill`` / ``wait`` record calls instead of touching any real process.
    """

    def __init__(self, pid, poll_script=None, exit_code=None, stdout=_UNSET):
        self.pid = pid
        self.returncode = None
        self._poll_script = list(poll_script or [])
        self._exit_code = exit_code
        self.stdout = io.StringIO("") if stdout is _UNSET else stdout
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = 0

    def poll(self):
        if self._poll_script:
            val = self._poll_script.pop(0)
        elif self._exit_code is not None:
            val = self._exit_code
        else:
            val = None
        if val is not None:
            self.returncode = val
        return val

    def terminate(self):
        self.terminate_calls += 1
        if self._exit_code is None:
            self._exit_code = 1

    def kill(self):
        self.kill_calls += 1
        if self._exit_code is None:
            self._exit_code = -9

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self._exit_code is None:
            self._exit_code = 0
        return self._exit_code


class _SimulatedWinError(OSError):
    """An OSError that deterministically carries a Windows ``winerror`` code.

    Real Win32 socket failures populate ``winerror``; a synthetic
    ``OSError(10053, ...)`` does not reliably set it on every Python build, so
    the property pins the attribute for the handle_error suppression tests.
    """

    def __init__(self, code, msg="simulated Winsock failure"):
        super().__init__(code, msg)
        self._code = code

    @property
    def winerror(self):
        return self._code


def _call_handle_error(server, exc, request=("127.0.0.1", 55555), client_address=("127.0.0.1", 44444)):
    """Invoke ``server.handle_error`` from inside an except block so the
    exception is live in ``sys.exc_info()`` (which the handler inspects)."""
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


# ---------------------------------------------------------------------------
# 1. Socket & logging hardening
# ---------------------------------------------------------------------------


class TestWolfeDenServerSocketAndLogging(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)

    def test_request_queue_size_at_least_128(self):
        # The default backlog of 5 drops the sidebar/ngrok connection burst,
        # which surfaced as intermittent 502 ERR_NGROK_8012 through the tunnel.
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

    def test_rotate_log_under_cap_keeps_file(self):
        p = self.tmp / "wolfeden-ngrok.log"
        p.write_text("x" * 100, encoding="utf-8")
        _server._rotate_log_if_oversized(p, max_bytes=1000)
        self.assertTrue(p.exists())
        self.assertEqual(p.read_text(encoding="utf-8"), "x" * 100)
        self.assertFalse((self.tmp / "wolfeden-ngrok.log.1").exists())

    def test_rotate_log_over_cap_moves_to_dot_one(self):
        p = self.tmp / "wolfeden-ngrok.log"
        payload = "y" * 2000
        p.write_text(payload, encoding="utf-8")
        _server._rotate_log_if_oversized(p, max_bytes=1000)
        self.assertFalse(p.exists(), "oversized log must be renamed away")
        rotated = self.tmp / "wolfeden-ngrok.log.1"
        self.assertTrue(rotated.exists())
        self.assertEqual(rotated.read_text(encoding="utf-8"), payload)

    def test_rotate_log_missing_file_is_noop(self):
        _server._rotate_log_if_oversized(self.tmp / "absent.log", max_bytes=10)
        self.assertFalse((self.tmp / "absent.log.1").exists())

    def test_rotation_cap_default_is_5mb(self):
        self.assertEqual(_server._NGROK_LOG_MAX_BYTES, 5 * 1024 * 1024)


# ---------------------------------------------------------------------------
# 2. Heavy boot endpoint TTL caches
# ---------------------------------------------------------------------------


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

    def _req(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {}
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
            first["providers"].append({"id": "MUTATED"})
            first["models"].append("MUTATED")
            second = _server._get_providers_cached()
        self.assertEqual([p["id"] for p in second["providers"]], ["claude"])
        self.assertNotIn("MUTATED", second["models"])
        self.assertEqual(detect_mock.call_count, 1)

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
            st2, body2 = self._req("POST", "/api/skills/proposals/prop-1/approve", body={})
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
            st2, body2 = self._req("POST", "/api/skills/proposals/prop-2/reject", body={"reason": "duplicate"})
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])
            reject_mock.assert_called_once()
            self.assertEqual(audit_mock.call_count, 1, "the mutation itself must not re-run the audit")
            st3, _body3 = self._req("GET", "/api/skills/audit")
            self.assertEqual(st3, 200)
            self.assertEqual(audit_mock.call_count, 2, "reject must invalidate the audit cache")


# ---------------------------------------------------------------------------
# 3. ngrok lifecycle hardening
# ---------------------------------------------------------------------------


class TestNgrokLifecycleHardening(unittest.TestCase):
    def setUp(self):
        # Explicit test-only opt-in: every test in this class mocks
        # subprocess.Popen, _ngrok_binary, orphan inspection, and watchdog
        # polling so zero real ngrok processes or live PID files are touched.
        self._env_patch = mock.patch.dict(os.environ, {"WOLFEDEN_ALLOW_NGROK_IN_TEST": "1"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.log_path = self.tmp / "wolfeden-ngrok.log"
        self.pid_path = self.tmp / "wolfeden-ngrok.pid"
        self._saved = {
            "WOLFEDEN_NGROK_LOG_PATH": _server.WOLFEDEN_NGROK_LOG_PATH,
            "WOLFEDEN_NGROK_PID_PATH": _server.WOLFEDEN_NGROK_PID_PATH,
            "_NGROK_PROC": _server._NGROK_PROC,
            "_NGROK_STATUS": _server._NGROK_STATUS,
            "_NGROK_GENERATION": _server._NGROK_GENERATION,
            "_NGROK_PORT": _server._NGROK_PORT,
            "_SERVER_HOST": _server._SERVER_HOST,
            "_SERVER_PORT": _server._SERVER_PORT,
            "DEMO_MODE": _server.DEMO_MODE,
        }
        _server.WOLFEDEN_NGROK_LOG_PATH = self.log_path
        _server.WOLFEDEN_NGROK_PID_PATH = self.pid_path
        _server._NGROK_PROC = None
        _server._NGROK_STATUS = {"state": "stopped", "url": None, "detail": "Off"}
        _server._NGROK_GENERATION = 0
        _server.DEMO_MODE = False
        with _server._NGROK_LOCK:
            _server._NGROK_RECENT_LINES.clear()
        _server._SHUTDOWN_EVENT.clear()

    def tearDown(self):
        # Retire any fake proc, then wait for drain/watch threads to exit so
        # zero background threads linger into the next test.
        try:
            _server._stop_ngrok()
        except Exception:
            pass
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            names = {t.name for t in threading.enumerate()}
            if not any(n.startswith("wolfeden-ngrok-") for n in names):
                break
            time.sleep(0.02)
        for k, v in self._saved.items():
            setattr(_server, k, v)
        with _server._NGROK_LOCK:
            _server._NGROK_RECENT_LINES.clear()
        _server._SHUTDOWN_EVENT.clear()

    # -- pipe drain ---------------------------------------------------------

    def test_drain_stdout_captures_beyond_pipe_buffer_and_bounds_recent(self):
        # ~20 KB of chatty multi-line output: far beyond Windows' 4 KB pipe
        # buffer, which deadlocks a tunnel whose stdout nobody reads.
        chunks = []
        total = 0
        seq = 0
        while total < 20 * 1024:
            line = 'lvl=info msg="tunnel frame seq=%05d payload=%s"\n' % (seq, "x" * 48)
            chunks.append(line)
            total += len(line.encode("utf-8"))
            seq += 1
        text = "".join(chunks)
        proc = _FakeNgrokProc(pid=1, stdout=io.StringIO(text))
        with _server._NGROK_LOCK:
            _server._NGROK_RECENT_LINES.clear()
        _server._drain_ngrok_stdout(proc, self.log_path)
        written = self.log_path.read_text(encoding="utf-8")
        self.assertEqual(written, text, "every drained byte must land in the log")
        self.assertGreater(len(written.encode("utf-8")), 16 * 1024)
        recent = list(_server._NGROK_RECENT_LINES)
        self.assertLessEqual(len(recent), 30)
        self.assertEqual(len(recent), 30, "recent-lines buffer should fill to its cap")
        self.assertEqual(recent[-1], chunks[-1].rstrip("\r\n"))
        self.assertEqual(recent[0], chunks[-30].rstrip("\r\n"))

    def test_drain_stdout_tolerates_missing_pipe(self):
        proc = _FakeNgrokProc(pid=1, stdout=None)
        _server._drain_ngrok_stdout(proc, self.log_path)  # must not raise
        self.assertTrue(self.log_path.exists())
        self.assertEqual(self.log_path.read_text(encoding="utf-8"), "")

    # -- PID file persistence ------------------------------------------------

    def _start_test_ngrok(self, fake_proc, *, popen_side_effect=None, find_pids=None, terminate_pid=None):
        """Run _start_ngrok with the binary lookup, orphan inspection, watchdog
        and Popen fully mocked; returns the status dict _start_ngrok produced."""
        if popen_side_effect is not None:
            popen_patch = mock.patch.object(_server.subprocess, "Popen", side_effect=popen_side_effect)
        else:
            popen_patch = mock.patch.object(_server.subprocess, "Popen", return_value=fake_proc)
        patches = [
            mock.patch.object(_server, "_ngrok_binary", return_value=r"C:\fake\ngrok.exe"),
            mock.patch.object(_server, "_list_ngrok_processes", return_value=[]),
            mock.patch.object(_server, "_watch_ngrok_loop"),
            popen_patch,
        ]
        if find_pids is not None:
            patches.append(mock.patch.object(_server, "_find_orphaned_ngrok_pids", side_effect=find_pids))
        if terminate_pid is not None:
            patches.append(mock.patch.object(_server, "_terminate_ngrok_pid", side_effect=terminate_pid))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return _server._start_ngrok(4100, dict(_NGROK_CFG))

    def test_start_ngrok_writes_pid_file(self):
        fake = _FakeNgrokProc(pid=424242)
        st = self._start_test_ngrok(fake)
        self.assertEqual(st["state"], "starting")
        self.assertEqual(self.pid_path.read_text(encoding="utf-8"), "424242")
        self.assertIs(_server._NGROK_PROC, fake)

    def test_stop_ngrok_terminates_proc_and_removes_pid_file(self):
        fake = _FakeNgrokProc(pid=424242)
        self._start_test_ngrok(fake)
        self.assertTrue(self.pid_path.exists())
        _server._stop_ngrok()
        self.assertEqual(fake.terminate_calls, 1)
        self.assertEqual(fake.kill_calls, 0, "a proc that exits on terminate must not be killed")
        self.assertFalse(self.pid_path.exists())
        self.assertIsNone(_server._NGROK_PROC)
        self.assertEqual(_server._NGROK_STATUS["state"], "stopped")

    def test_orphan_cleanup_runs_before_new_spawn(self):
        self.pid_path.write_text("424243", encoding="utf-8")
        events = []
        fake = _FakeNgrokProc(pid=424242)

        def _find(port, domain=""):
            events.append(("find", int(port), domain))
            return {424243}

        def _terminate(pid, timeout=2.0):
            events.append(("terminate", pid))

        def _popen(cmd, **kwargs):
            events.append(("popen", tuple(cmd)))
            return fake

        self._start_test_ngrok(fake, popen_side_effect=_popen, find_pids=_find, terminate_pid=_terminate)
        self.assertEqual([e[0] for e in events], ["find", "terminate", "popen"],
                         "orphans must be terminated strictly before the new ngrok spawns")
        self.assertEqual(events[0], ("find", 4100, ""))
        self.assertEqual(events[1], ("terminate", 424243))
        self.assertEqual(self.pid_path.read_text(encoding="utf-8"), "424242",
                         "the new spawn must replace the stale PID file")

    def test_find_orphaned_ngrok_pids_contract(self):
        # 1) Saved PID from a previous run: alive and positively identified as
        #    ngrok -> orphan. Cmdline match adds the port-matched process; a
        #    different port and our own PID are excluded.
        self.pid_path.write_text("424243", encoding="utf-8")
        listing = [
            (777, "ngrok.exe http 127.0.0.1:4100 --log=stdout"),
            (888, "ngrok.exe http 127.0.0.1:4200 --log=stdout"),
            (os.getpid(), "ngrok.exe http 127.0.0.1:4100"),
        ]
        with mock.patch.object(_server, "_pid_alive", return_value=True), \
                mock.patch.object(_server, "_process_is_ngrok", return_value=True), \
                mock.patch.object(_server, "_list_ngrok_processes", return_value=listing):
            found = _server._find_orphaned_ngrok_pids(4100)
        self.assertEqual(found, {424243, 777})

        # 2) A recycled PID (saved file points at a non-ngrok process) is
        #    never harmed.
        with mock.patch.object(_server, "_pid_alive", return_value=True), \
                mock.patch.object(_server, "_process_is_ngrok", return_value=False), \
                mock.patch.object(_server, "_list_ngrok_processes", return_value=[]):
            found = _server._find_orphaned_ngrok_pids(4100)
        self.assertEqual(found, set())

        # 3) A dead saved PID is ignored.
        with mock.patch.object(_server, "_pid_alive", return_value=False), \
                mock.patch.object(_server, "_list_ngrok_processes", return_value=[]):
            found = _server._find_orphaned_ngrok_pids(4100)
        self.assertEqual(found, set())

        # 4) A reserved-domain match on another port still counts.
        self.pid_path.unlink()
        with mock.patch.object(_server, "_list_ngrok_processes", return_value=[
                (999, "ngrok.exe http 127.0.0.1:4300 --url=https://my-reserved.ngrok.app")]):
            found = _server._find_orphaned_ngrok_pids(4300, "my-reserved.ngrok.app")
        self.assertEqual(found, {999})

        # 5) Corrupt or absent PID files read as None, never raise.
        self.pid_path.write_text("not-a-pid", encoding="utf-8")
        self.assertIsNone(_server._read_ngrok_pid_file())
        self.pid_path.unlink()
        self.assertIsNone(_server._read_ngrok_pid_file())

    # -- watchdog -------------------------------------------------------------

    def _run_watchdog(self, proc, *, generation=3, recent_lines=(), wait_side_effect=None, spawn_side_effect=None):
        """Run _watch_ngrok_loop synchronously with every external contact
        mocked; returns (recorded wait delays, spawn mock)."""
        waits = []

        def _record_wait(timeout=None):
            waits.append(timeout)
            if wait_side_effect is not None:
                return wait_side_effect(timeout, waits)
            return False

        with _server._NGROK_LOCK:
            _server._NGROK_RECENT_LINES.clear()
            for ln in recent_lines:
                _server._NGROK_RECENT_LINES.append(ln)
        _server._NGROK_PROC = proc
        _server._NGROK_GENERATION = generation
        with mock.patch.object(_server._SHUTDOWN_EVENT, "wait", side_effect=_record_wait), \
                mock.patch.object(_server, "_poll_ngrok_tunnel", return_value=True), \
                mock.patch.object(_server, "_cleanup_orphaned_ngrok"), \
                mock.patch.object(_server, "_spawn_ngrok_process", side_effect=spawn_side_effect) as spawn_mock:
            _server._watch_ngrok_loop(proc, ["ngrok.exe", "http", "127.0.0.1:4100"], 4100, None, "", generation)
        return waits, spawn_mock

    def test_watchdog_permanent_error_stops_without_respawn(self):
        proc = _FakeNgrokProc(pid=101, exit_code=1)
        waits, spawn_mock = self._run_watchdog(proc, recent_lines=[_PERMANENT_LINE])
        self.assertEqual(waits, [1.0, 0.1], "loop-head poll + drain grace only, then give up")
        self.assertEqual(spawn_mock.call_count, 0,
                         "a permanent auth error must not respawn (total spawns stays 1)")
        status = _server._NGROK_STATUS
        self.assertEqual(status["state"], "error")
        self.assertIn("ERR_NGROK_105", status["detail"])
        self.assertIsNone(status["url"])

    def test_watchdog_transient_backoff_schedule_and_max_failures(self):
        proc = _FakeNgrokProc(pid=101, exit_code=1)
        respawn_count = {"n": 0}

        def _respawn(cmd):
            respawn_count["n"] += 1
            return _FakeNgrokProc(pid=1000 + respawn_count["n"], exit_code=1)

        waits, spawn_mock = self._run_watchdog(proc, recent_lines=[_TRANSIENT_LINE], spawn_side_effect=_respawn)
        backoffs = [w for w in waits if w in _server._NGROK_BACKOFF_SCHEDULE]
        self.assertEqual(backoffs, [2.0, 5.0, 15.0, 30.0, 30.0],
                         "exponential backoff, capped at the schedule tail, across 5 retries")
        self.assertEqual(len(waits), 17, "6 loop-head+drain-grace passes and 5 backoff waits")
        self.assertEqual(spawn_mock.call_count, _server._NGROK_MAX_FAST_FAILURES)
        status = _server._NGROK_STATUS
        self.assertEqual(status["state"], "error")
        self.assertIn("(stopped after %d retries)" % _server._NGROK_MAX_FAST_FAILURES, status["detail"])

    def test_watchdog_healthy_uptime_resets_backoff(self):
        clock = {"now": 1000.0}
        proc1 = _FakeNgrokProc(pid=101, exit_code=1)
        # Alive through iterations 2..64 (63 poll calls), then exits: by then
        # uptime has passed _NGROK_HEALTHY_RESET_SECONDS, so the next failure
        # must schedule the *first* backoff step (2 s), not the second (5 s).
        proc2 = _FakeNgrokProc(pid=202, poll_script=[None] * 63, exit_code=1)

        def _respawn(cmd):
            return proc2

        def _wait_side_effect(timeout, waits):
            clock["now"] += (timeout or 0.0)
            if timeout == 2.0 and sum(1 for w in waits if w == 2.0) >= 2:
                return True  # shutdown after the reset is proven
            return False

        with mock.patch.object(_server.time, "monotonic", side_effect=lambda: clock["now"]):
            waits, spawn_mock = self._run_watchdog(
                proc1,
                recent_lines=[_TRANSIENT_LINE],
                wait_side_effect=_wait_side_effect,
                spawn_side_effect=_respawn,
            )
        backoffs = [w for w in waits if w in _server._NGROK_BACKOFF_SCHEDULE]
        self.assertEqual(backoffs, [2.0, 2.0],
                         "uptime >= %.0fs must reset the failure counter before the next backoff"
                         % _server._NGROK_HEALTHY_RESET_SECONDS)
        self.assertEqual(spawn_mock.call_count, 1)
        self.assertGreaterEqual(clock["now"] - 1000.0, _server._NGROK_HEALTHY_RESET_SECONDS)

    def test_watchdog_respawn_repolls_tunnel_and_clears_recent_lines(self):
        proc1 = _FakeNgrokProc(pid=101, exit_code=1)
        proc2 = _FakeNgrokProc(pid=202, poll_script=[None, None], exit_code=None)
        polled = []

        def _poll_side_effect(p, port, expected_url):
            polled.append(p.pid)
            if p is proc2:
                with _server._NGROK_LOCK:
                    _server._NGROK_STATUS = {"state": "running", "url": "https://recovered.ngrok.io", "detail": "Tunnel active"}
            return True

        def _wait_side_effect(timeout, waits):
            # Stop right after proc2 has been polled and entered the alive loop.
            if len(polled) >= 2 and timeout == 1.0:
                _server._SHUTDOWN_EVENT.set()
                return True
            return False

        with _server._NGROK_LOCK:
            _server._NGROK_RECENT_LINES.clear()
            _server._NGROK_RECENT_LINES.append(_TRANSIENT_LINE)
        _server._NGROK_PROC = proc1
        _server._NGROK_GENERATION = 7
        with mock.patch.object(_server._SHUTDOWN_EVENT, "wait", side_effect=lambda t=None: _wait_side_effect(t, [])), \
                mock.patch.object(_server, "_poll_ngrok_tunnel", side_effect=_poll_side_effect), \
                mock.patch.object(_server, "_cleanup_orphaned_ngrok"), \
                mock.patch.object(_server, "_spawn_ngrok_process", return_value=proc2):
            _server._watch_ngrok_loop(proc1, ["ngrok.exe", "http", "127.0.0.1:4100"], 4100, None, "", 7)

        self.assertEqual(polled, [101, 202], "watchdog must re-poll tunnel after respawn")
        self.assertEqual(_server._NGROK_STATUS["state"], "running")
        self.assertEqual(_server._NGROK_STATUS["url"], "https://recovered.ngrok.io")
        self.assertEqual(len(_server._NGROK_RECENT_LINES), 0, "stale error lines cleared on respawn")

    def test_watchdog_stop_during_respawn_does_not_resurrect_tunnel(self):
        proc1 = _FakeNgrokProc(pid=101, exit_code=1)
        proc2 = _FakeNgrokProc(pid=202, exit_code=None)

        def _spawn_while_user_stops(cmd):
            # Simulate _stop_ngrok() landing while _spawn_ngrok_process is running.
            _server._stop_ngrok()
            return proc2

        terminated_pids = []
        with _server._NGROK_LOCK:
            _server._NGROK_RECENT_LINES.clear()
            _server._NGROK_RECENT_LINES.append(_TRANSIENT_LINE)
        _server._NGROK_PROC = proc1
        _server._NGROK_GENERATION = 9
        with mock.patch.object(_server._SHUTDOWN_EVENT, "wait", return_value=False), \
                mock.patch.object(_server, "_poll_ngrok_tunnel", return_value=True), \
                mock.patch.object(_server, "_cleanup_orphaned_ngrok"), \
                mock.patch.object(_server, "_terminate_ngrok_pid", side_effect=lambda pid, timeout=2.0: terminated_pids.append(pid)), \
                mock.patch.object(_server, "_spawn_ngrok_process", side_effect=_spawn_while_user_stops):
            _server._watch_ngrok_loop(proc1, ["ngrok.exe", "http", "127.0.0.1:4100"], 4100, None, "", 9)

        self.assertIsNone(_server._NGROK_PROC, "stopped tunnel must not be resurrected")
        self.assertEqual(_server._NGROK_STATUS["state"], "stopped")
        self.assertEqual(proc2.terminate_calls, 1)
        self.assertIn(202, terminated_pids)
        self.assertFalse(self.pid_path.exists())

    # -- main() startup order --------------------------------------------------

    @contextlib.contextmanager
    def _main_patches(self, server_factory, start_mock):
        with mock.patch.object(_server, "WolfeDenServer", server_factory), \
                mock.patch.object(_server, "_start_ngrok", start_mock), \
                mock.patch.object(_server, "_read_wolfeden_config", return_value={"ngrok_enabled": True}), \
                mock.patch.object(_server, "_stop_ngrok"), \
                mock.patch.object(_server, "_start_auto_update_thread"), \
                mock.patch.object(_server, "_start_recall_indexer_thread"), \
                mock.patch.object(_server, "_start_parent_wake_watcher_thread"), \
                mock.patch.object(_server, "_get_cron_scheduler", return_value=mock.Mock()), \
                mock.patch.object(_server, "_get_pr_monitor", return_value=mock.Mock()), \
                mock.patch.object(_server._council, "reconcile_orphaned_councils"), \
                mock.patch.object(_server._SIDEBAR_SSE_HUB, "shutdown"), \
                mock.patch.object(_server._WARM_POOL, "shutdown_all"), \
                mock.patch.object(_server, "_CRON_SCHEDULER", None), \
                mock.patch.object(_server, "_PR_MONITOR", None), \
                mock.patch.object(builtins, "print"):
            yield

    def test_main_binds_port_before_starting_ngrok(self):
        events = []

        class _FakeServer:
            server_address = ("127.0.0.1", 4101)

            def __init__(self, addr, handler):
                events.append("bind")

            def serve_forever(self):
                pass

            def server_close(self):
                events.append("close")

        start_mock = mock.Mock(side_effect=lambda port, cfg: events.append("start_ngrok"))
        with self._main_patches(_FakeServer, start_mock):
            rc = _server.main(["--host", "127.0.0.1", "--port", "4101"])
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["bind", "start_ngrok", "close"],
                         "the port must be bound strictly before ngrok starts")
        start_mock.assert_called_once_with(4101, {"ngrok_enabled": True})

    def test_main_failed_bind_never_starts_ngrok(self):
        events = []

        class _ExplodingServer:
            server_address = ("127.0.0.1", 4101)

            def __init__(self, addr, handler):
                events.append("bind_attempt")
                raise OSError(10048, "Address already in use")

        start_mock = mock.Mock(side_effect=lambda port, cfg: events.append("start_ngrok"))
        with self._main_patches(_ExplodingServer, start_mock), mock.patch.object(_server.time, "sleep"):
            with self.assertRaises(OSError):
                _server.main(["--host", "127.0.0.1", "--port", "4101"])
        start_mock.assert_not_called()
        self.assertGreaterEqual(len(events), 1)
        self.assertEqual(set(events), {"bind_attempt"},
                         "a failed bind must never leave a public tunnel pointing at nothing")


# ---------------------------------------------------------------------------
# 4. Launcher & UI static contracts
# ---------------------------------------------------------------------------


class TestLauncherPs1AndUiContracts(unittest.TestCase):
    def setUp(self):
        self.ps1 = (WOLFEDEN_DIR / "launch-wolfeden.ps1").read_text(encoding="utf-8")
        self.html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")

    def test_launcher_has_retry_probe_pid_cleanup_and_rotation(self):
        self.assertIn("function Test-WolfeDenUpWithRetry", self.ps1)
        # The retry helper really retries: two probe attempts with a sleep.
        self.assertIn("for ($attempt = 1; $attempt -le 2; $attempt++)", self.ps1)
        # Orphaned ngrok cleanup reads the PID file WolfeDen writes...
        self.assertIn("wolfeden-ngrok.pid", self.ps1)
        # ...and only kills the PID after positively identifying an ngrok image.
        self.assertIn('$ngrokProc.Name -like "ngrok*"', self.ps1)
        self.assertIn("function Rotate-LogIfOversized", self.ps1)
        self.assertIn("Rotate-LogIfOversized -Path $stderrLog", self.ps1)

    def test_index_html_502_retry_backoff(self):
        self.assertIn("function scheduleSidebarReconnectRetry", self.html)
        self.assertIn("const sidebarReconnectRetryDelays = [1000, 2500, 5000];", self.html)
        # Both critical sidebar endpoints schedule the retry on 502/503/504.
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
        # renderDrawerTerminal is still defined and wired to the drawer tabs...
        self.assertIn("function renderDrawerTerminal()", self.html)
        self.assertIn('state.drawerTab === "terminal"', self.html)
        # ...and the working-tree diff (empty once Part A is committed) must
        # not touch it or any server-restart code path.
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