"""Hermetic tests for WolfeDen Slice 1: --standby boot, /_internal/* lifecycle & proxy integration."""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

from tests import _isolation

_isolation.install_test_sandbox()

import bg_tasks  # noqa: E402
import lan_hub  # noqa: E402
import pulse  # noqa: E402
import restart_drain  # noqa: E402
import server  # noqa: E402


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict | bytes | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdrs = dict(headers or {})
    data: bytes | None = None
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, bytes):
        data = body
    try:
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_hdrs, raw
    finally:
        conn.close()


class _MockProxyCtlHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _respond(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.calls.append(("GET", self.path, dict(self.headers), {}))
        if self.path == "/_ctl/ngrok/status":
            self.server.ngrok_status_hits += 1
            self._respond(200, {
                "state": "running",
                "url": "https://test-proxy.ngrok.io",
                "detail": "proxy-owned",
            })
            return
        self._respond(404, {"ok": False})

    def do_POST(self):
        body = self._read_body()
        self.server.calls.append(("POST", self.path, dict(self.headers), body))
        if self.path == "/_ctl/reload":
            status = int(self.server.reload_status)
            self._respond(status, {"ok": status < 300, "accepted": status < 300})
            return
        if self.path == "/_ctl/ngrok/sync":
            self._respond(200, {"ok": True, "synced": True})
            return
        self._respond(404, {"ok": False})


class _MockProxyCtlServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _MockProxyCtlHandler)
        self.calls: list[tuple[str, str, dict, dict]] = []
        self.reload_status = 202
        self.ngrok_status_hits = 0


class StandbyHandoffTests(unittest.TestCase):
    def setUp(self):
        _isolation.reset_server_caches()
        self._orig_env = dict(os.environ)
        self._orig_state = {
            "_PROXY_MANAGED": server._PROXY_MANAGED,
            "_PROXY_CTL_URL": server._PROXY_CTL_URL,
            "_PROXY_TOKEN": server._PROXY_TOKEN,
            "_PUBLIC_HOST": server._PUBLIC_HOST,
            "_PUBLIC_PORT": server._PUBLIC_PORT,
            "_BACKEND_ROLE": server._BACKEND_ROLE,
            "_BACKEND_ACTIVATED_ONCE": server._BACKEND_ACTIVATED_ONCE,
            "_AUTO_RESUME_DISPATCHED": server._AUTO_RESUME_DISPATCHED,
            "_SERVER_HOST": server._SERVER_HOST,
            "_SERVER_PORT": server._SERVER_PORT,
            "_ACTIVE_SERVER": server._ACTIVE_SERVER,
            "_RESTART_IN_PROGRESS": server._RESTART_IN_PROGRESS,
            "_PROXY_NGROK_STATUS_CACHE": server._PROXY_NGROK_STATUS_CACHE,
        }
        self._servers: list[ThreadingHTTPServer] = []
        server._SHUTDOWN_EVENT.clear()
        server._LOOPS_STOP_EVENT.clear()
        server._RESTART_IN_PROGRESS = False
        server._BACKEND_ACTIVATED_ONCE = False
        server._AUTO_RESUME_DISPATCHED = False
        server._PROXY_NGROK_STATUS_CACHE = (0.0, None)
        if server._RESTART_LOCK.locked():
            try:
                server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        with server._INFLIGHT_HTTP_LOCK:
            server._INFLIGHT_HTTP_COUNT = 0
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wolfeden-standby-test-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmpdir.name)
        self.cfg_path = server.WOLFEDEN_CONFIG_PATH
        self._orig_cfg_text = self.cfg_path.read_text(encoding="utf-8") if self.cfg_path.exists() else None
        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg_path.write_text(json.dumps({"lan_hub_enabled": False, "ngrok_enabled": False}), encoding="utf-8")
        self.proxy_token = "a" * 64

    def tearDown(self):
        server._LOOPS_STOP_EVENT.set()
        server._SHUTDOWN_EVENT.set()
        for srv in self._servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        try:
            server._quiesce_background_services(join_timeout_s=1.0)
        except Exception:
            pass
        server._SHUTDOWN_EVENT.clear()
        server._LOOPS_STOP_EVENT.clear()
        if self._orig_cfg_text is None:
            try:
                self.cfg_path.unlink()
            except OSError:
                pass
        else:
            self.cfg_path.write_text(self._orig_cfg_text, encoding="utf-8")
        for key, val in self._orig_state.items():
            setattr(server, key, val)
        if server._RESTART_LOCK.locked():
            try:
                server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        with server._INFLIGHT_HTTP_LOCK:
            server._INFLIGHT_HTTP_COUNT = 0
        os.environ.clear()
        os.environ.update(self._orig_env)
        _isolation.reset_server_caches()
        self._tmpdir.cleanup()

    def _start_srv(
        self,
        *,
        proxy_managed: bool = True,
        role: str = "standby",
        proxy_ctl_url: str = "",
        public_host: str = "127.0.0.1",
        public_port: int = 4100,
    ) -> tuple[ThreadingHTTPServer, int]:
        server._PROXY_MANAGED = proxy_managed
        server._PROXY_TOKEN = self.proxy_token if proxy_managed else ""
        server._PROXY_CTL_URL = proxy_ctl_url
        server._PUBLIC_HOST = public_host
        server._PUBLIC_PORT = public_port
        server._set_backend_role(role)
        srv = server._bind_wolfeden_server("127.0.0.1", 0)
        server._SERVER_HOST = "127.0.0.1"
        server._SERVER_PORT = int(srv.server_address[1])
        server._ACTIVE_SERVER = srv
        self._servers.append(srv)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        return srv, int(srv.server_address[1])

    def _proxy_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "X-WolfeDen-Proxy-Token": self.proxy_token,
            "X-WolfeDen-Client-IP": "127.0.0.1",
            "X-WolfeDen-Public-Host": "127.0.0.1",
            "X-WolfeDen-Public-Port": "4100",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    def test_standby_subprocess_ready_file_and_isolation(self):
        fake_home = self.tmp / "home"
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".wolfepack").mkdir(parents=True)
        # Seed a pending auto-resume manifest and a due-now cron schedule.
        resume_path = fake_home / ".claude" / "pending-restart-resume.json"
        resume_path.write_text(
            json.dumps({
                "saved_at": "2026-12-21T00:00:00Z",
                "pulse_window": "test-win",
                "auto_resume_consumed": False,
                "auto_resume_threads": [{"lead_thread_id": "claude:00000000-0000-0000-0000-000000000001"}],
            }),
            encoding="utf-8",
        )
        sched_path = fake_home / ".claude" / "wolfeden-schedules.json"
        cron_log = fake_home / "cron-ran.txt"
        sched_path.write_text(
            json.dumps({
                "schedules": [{
                    "id": "standby-test-cron",
                    "enabled": True,
                    "kind": "command",
                    "cron": "* * * * *",
                    "next_run_at": "2020-01-01T00:00:00Z",
                    "command": f'"{sys.executable}" -c "open(r\'{cron_log}\',\'w\').write(\'ran\')"',
                }]
            }),
            encoding="utf-8",
        )
        ready_file = self.tmp / "ready.json"
        tok = "b" * 64
        env = dict(os.environ)
        env["HOME"] = str(fake_home)
        env["USERPROFILE"] = str(fake_home)
        env["WOLFEDEN_DISABLE_NGROK"] = "1"
        env["WOLFEDEN_DISABLE_SCALING_POLL"] = "1"
        env["WOLFEDEN_DISABLE_AGY_BOOT_SWEEP"] = "1"
        env["WOLFEDEN_DISABLE_BOOT_PREWARM"] = "1"
        env["WOLFEDEN_PROXY_MANAGED"] = "1"
        env["WOLFEDEN_PROXY_TOKEN"] = tok
        env["WOLFEDEN_PROXY_CTL_URL"] = "http://127.0.0.1:1"
        env["WOLFEDEN_PUBLIC_HOST"] = "127.0.0.1"
        env["WOLFEDEN_PUBLIC_PORT"] = "4100"
        env["WOLFEPACK_PENDING_RESTART_RESUME_PATH"] = str(resume_path)
        env["WOLFEPACK_SCHEDULES_FILE"] = str(sched_path)
        env["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(fake_home / ".wolfepack" / "runtime-tokens.json")

        server_py = str(_isolation.WOLFEDEN_DIR / "server.py")
        proc = subprocess.Popen(
            [sys.executable, server_py, "--standby", "--host", "0.0.0.0", "--port", "0", "--ready-file", str(ready_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if ready_file.exists():
                    break
                if proc.poll() is not None:
                    self.fail(f"standby server exited early rc={proc.returncode}: {proc.stderr.read()}")
                time.sleep(0.1)
            self.assertTrue(ready_file.exists(), "ready-file was not written")
            ready = json.loads(ready_file.read_text(encoding="utf-8"))
            self.assertEqual(ready["role"], "standby")
            self.assertEqual(ready["host"], "127.0.0.1")
            self.assertEqual(ready["pid"], proc.pid)
            self.assertGreater(int(ready["port"]), 0)
            self.assertIn("boot_sha", ready)
            self.assertTrue(ready["started_at"])

            port = int(ready["port"])
            hdrs = {"X-WolfeDen-Proxy-Token": tok, "X-WolfeDen-Client-IP": "127.0.0.1"}

            st, rh, raw = _http_req(port, "GET", "/api/health", headers=hdrs)
            self.assertEqual(st, 200)
            data = json.loads(raw)
            self.assertEqual(data["ok"], True)
            self.assertEqual(data["role"], "standby")
            self.assertEqual(data["pid"], proc.pid)
            self.assertEqual(rh.get("x-wolfeden-role"), "standby")

            for route in ("/api/sessions", "/api/config"):
                st_b, _rh_b, raw_b = _http_req(port, "GET", route, headers=hdrs)
                self.assertEqual(st_b, 503, route)
                self.assertEqual(json.loads(raw_b)["error"], "backend_standby")

            # Brief wait to confirm zero cron execution / zero auto-resume consumption in standby.
            time.sleep(0.6)
            self.assertFalse(cron_log.exists(), "cron must not execute in standby")
            resume_after = json.loads(resume_path.read_text(encoding="utf-8"))
            self.assertFalse(resume_after["auto_resume_consumed"], "auto-resume must not run in standby")

            # Clean shutdown via /_internal/shutdown.
            st_sd, _rh_sd, raw_sd = _http_req(
                port,
                "POST",
                "/_internal/shutdown",
                headers={"Authorization": f"Bearer {tok}"},
            )
            self.assertEqual(st_sd, 200)
            self.assertTrue(json.loads(raw_sd)["shutting_down"])
            proc.wait(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()

    def test_proxy_auth_enforcement_internal_and_normal_routes(self):
        _srv, port = self._start_srv(proxy_managed=True, role="active")

        for method, path in (
            ("GET", "/_internal/ready"),
            ("POST", "/_internal/promote"),
            ("GET", "/api/health"),
            ("GET", "/api/config"),
        ):
            st, _h, raw = _http_req(port, method, path)
            self.assertEqual(st, 403, f"missing token {method} {path}")
            self.assertEqual(json.loads(raw)["error"], "proxy_auth_required")

            st_bad, _h2, raw2 = _http_req(port, method, path, headers={"X-WolfeDen-Proxy-Token": "wrong"})
            self.assertEqual(st_bad, 403, f"wrong token {method} {path}")
            self.assertEqual(json.loads(raw2)["error"], "proxy_auth_required")

        # Valid Bearer auth works on /_internal/ready.
        st_ok, _h3, raw3 = _http_req(
            port, "GET", "/_internal/ready", headers={"Authorization": f"Bearer {self.proxy_token}"}
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(json.loads(raw3)["ready"])

    def test_full_lifecycle_promote_quiesce_unquiesce_reload_failed_shutdown(self):
        _srv, port = self._start_srv(proxy_managed=True, role="standby")
        hdrs = self._proxy_headers()

        # Pre-seed runtime tokens cache before writing a new token to disk.
        tok_path = server._runtime_tokens_path()
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_text(json.dumps({"tokens": {}}), encoding="utf-8")
        server._resolve_caller_from_headers({"Authorization": "Bearer new-post-boot-token"})
        new_tok = "new-post-boot-token"
        tok_path.write_text(
            json.dumps({
                "tokens": {
                    new_tok: {
                        "thread_id": "harness:abc123",
                        "tier": "alpha",
                        "project_id": "proj-1",
                        "created_at": "2026-12-21T00:00:00Z",
                    }
                }
            }),
            encoding="utf-8",
        )

        # Seed unconsumed auto-resume manifest.
        resume_file = restart_drain.resolve_pending_resume_path(server)
        resume_file.parent.mkdir(parents=True, exist_ok=True)
        resume_file.write_text(
            json.dumps({
                "saved_at": "2026-12-21T00:00:00Z",
                "pulse_window": "win-1",
                "auto_resume_consumed": False,
                "auto_resume_threads": [{"lead_thread_id": "claude:11111111-1111-1111-1111-111111111111"}],
            }),
            encoding="utf-8",
        )

        auto_resume_calls = []
        auto_resume_done = threading.Event()

        def _fake_auto_resume(srv_mod):
            auto_resume_calls.append(1)
            auto_resume_done.set()
            return {"ran": True, "woken": ["claude:11111111-1111-1111-1111-111111111111"]}

        # Track an open SSE stream to verify quiesce does not block on SSE.
        sse_connected = threading.Event()
        sse_closed = threading.Event()

        def _sse_reader():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                conn.request("GET", "/api/events", headers=hdrs)
                resp = conn.getresponse()
                if resp.status == 200:
                    handshake = b""
                    while True:
                        ln = resp.readline()
                        if not ln:
                            break
                        handshake += ln
                        if ln == b"\n":
                            break
                    if b"retry: 250" in handshake:
                        sse_connected.set()
                    while True:
                        chunk = resp.readline()
                        if not chunk:
                            break
            except Exception:
                pass
            finally:
                sse_closed.set()
                conn.close()

        with mock.patch.dict(os.environ, {"WOLFEDEN_DISABLE_PULSE": "0"}, clear=False), \
             mock.patch.object(pulse, "run_boot_auto_resume", side_effect=_fake_auto_resume):
            st_p1, _h, raw_p1 = _http_req(port, "POST", "/_internal/promote", headers=hdrs)
            self.assertEqual(st_p1, 200)
            p1 = json.loads(raw_p1)
            self.assertEqual(p1["role"], "active")
            self.assertFalse(p1["already_active"])
            self.assertTrue(auto_resume_done.wait(timeout=2.0), "boot auto-resume should fire on promote")
            self.assertEqual(len(auto_resume_calls), 1)

            # Second promote is idempotent and does not re-fire auto-resume.
            st_p2, _h2, raw_p2 = _http_req(port, "POST", "/_internal/promote", headers=hdrs)
            self.assertEqual(st_p2, 200)
            self.assertTrue(json.loads(raw_p2)["already_active"])
            time.sleep(0.1)
            self.assertEqual(len(auto_resume_calls), 1)

            # Newly written runtime token must authenticate immediately after promote cache reset.
            caller = server._resolve_caller_from_headers({"Authorization": f"Bearer {new_tok}"})
            self.assertTrue(caller.get("authenticated"))
            self.assertEqual(caller.get("thread_id"), "harness:abc123")

            # Start SSE stream while active; verify retry: 250 handshake.
            sse_thread = threading.Thread(target=_sse_reader, daemon=True)
            sse_thread.start()
            self.assertTrue(sse_connected.wait(timeout=2.0), "SSE stream did not emit retry: 250")

            # Start a slow in-flight HTTP request and verify quiesce waits for it,
            # ignores the open SSE stream, and rejects new requests with 503.
            slow_entered = threading.Event()
            slow_release = threading.Event()
            orig_get_ui_config = server._get_ui_config

            def _slow_ui_config():
                slow_entered.set()
                slow_release.wait(timeout=3.0)
                return orig_get_ui_config()

            slow_status = []
            with mock.patch.object(server, "_get_ui_config", side_effect=_slow_ui_config):
                t_slow = threading.Thread(
                    target=lambda: slow_status.append(_http_req(port, "GET", "/api/config", headers=hdrs)[0]),
                    daemon=True,
                )
                t_slow.start()
                self.assertTrue(slow_entered.wait(timeout=2.0))

                quiesce_result = {}
                t_q = threading.Thread(
                    target=lambda: quiesce_result.update(
                        zip(
                            ("status", "hdrs", "raw"),
                            _http_req(
                                port,
                                "POST",
                                "/_internal/quiesce",
                                headers=hdrs,
                                body={"drain_timeout_s": 3.0},
                            ),
                        )
                    ),
                    daemon=True,
                )
                t_q.start()
                time.sleep(0.2)
                # While quiescing, new non-internal routes return 503 backend_quiescing.
                st_new, _hn, raw_new = _http_req(port, "GET", "/api/config", headers=hdrs)
                self.assertEqual(st_new, 503)
                self.assertEqual(json.loads(raw_new)["error"], "backend_quiescing")

                # Release slow request so quiesce completes with inflight_remaining == 0.
                slow_release.set()
                t_slow.join(timeout=3.0)
                t_q.join(timeout=3.0)
                self.assertEqual(slow_status, [200])
                self.assertEqual(quiesce_result["status"], 200)
                qd = json.loads(quiesce_result["raw"])
                self.assertTrue(qd["quiesced"])
                self.assertTrue(qd["loops_stopped"])
                self.assertEqual(qd["inflight_remaining"], 0)
                self.assertFalse(sse_closed.is_set(), "SSE stream must stay open during quiesce")

            # Simulate restart lock/state and verify unquiesce rolls back and restarts loops without re-running auto-resume.
            server._RESTART_IN_PROGRESS = True
            server._RESTART_LOCK.acquire(blocking=False)
            st_uq, _hu, raw_uq = _http_req(port, "POST", "/_internal/unquiesce", headers=hdrs)
            self.assertEqual(st_uq, 200)
            self.assertTrue(json.loads(raw_uq)["unquiesced"])
            self.assertEqual(server._get_backend_role(), "active")
            self.assertFalse(server._RESTART_IN_PROGRESS)
            self.assertFalse(server._RESTART_LOCK.locked())
            time.sleep(0.1)
            self.assertEqual(len(auto_resume_calls), 1, "unquiesce must not re-run boot auto-resume")

            # Verify reload-failed rolls back lock, drain, and pulse restarting state.
            server._RESTART_IN_PROGRESS = True
            server._RESTART_LOCK.acquire(blocking=False)
            restart_drain.enter_graceful_drain(server, reason="test", requested_by="human")
            st_rf, _hrf, raw_rf = _http_req(port, "POST", "/_internal/reload-failed", headers=hdrs)
            self.assertEqual(st_rf, 200)
            self.assertTrue(json.loads(raw_rf)["rolled_back"])
            self.assertFalse(server._RESTART_IN_PROGRESS)
            self.assertFalse(server._RESTART_LOCK.locked())

            # Shutdown closes SSE stream cleanly.
            st_sd, _hsd, raw_sd = _http_req(port, "POST", "/_internal/shutdown", headers=hdrs)
            self.assertEqual(st_sd, 200)
            self.assertTrue(json.loads(raw_sd)["shutting_down"])
            self.assertTrue(sse_closed.wait(timeout=2.0), "shutdown must close open SSE streams")

    def test_stream_session_retry_and_last_event_id(self):
        _srv, port = self._start_srv(proxy_managed=True, role="active")
        hdrs = self._proxy_headers({"Last-Event-ID": "2"})
        all_items = [{"id": 1}, {"id": 2}, {"id": 3}]

        def _fake_session_items(_source, _key, after):
            return {"id": "harness:demo", "status": "idle"}, all_items[after:], len(all_items)

        with mock.patch.object(server, "_session_items", side_effect=_fake_session_items):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                conn.request("GET", "/api/sessions/harness:demo/stream?after=0", headers=hdrs)
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                buf = b""
                while b"\n\n" not in buf or buf.count(b"\n\n") < 2:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(256)
                    if not chunk:
                        break
                    buf += chunk
                text = buf.decode("utf-8", errors="replace")
                self.assertIn("retry: 250\n\n", text)
                self.assertIn("id: 3\n", text)
                self.assertIn("event: items\n", text)
                data_line = next(line for line in text.splitlines() if line.startswith("data: "))
                payload = json.loads(data_line[6:])
                self.assertEqual(payload["items"], [{"id": 3}])
                self.assertEqual(payload["total"], 3)
            finally:
                server._SHUTDOWN_EVENT.set()
                conn.close()

    def test_proxy_secret_stripping_and_current_wolfeden_url(self):
        os.environ["WOLFEDEN_PROXY_MANAGED"] = "1"
        os.environ["WOLFEDEN_PROXY_TOKEN"] = "super-secret-token"
        os.environ["WOLFEDEN_PROXY_CTL_URL"] = "http://127.0.0.1:59999"
        os.environ["WOLFEDEN_PUBLIC_HOST"] = "0.0.0.0"
        os.environ["WOLFEDEN_PUBLIC_PORT"] = "4242"

        server._init_proxy_env_from_environ()
        self.assertTrue(server._PROXY_MANAGED)
        self.assertEqual(server._PROXY_TOKEN, "super-secret-token")
        self.assertEqual(server._PROXY_CTL_URL, "http://127.0.0.1:59999")
        self.assertEqual(server._PUBLIC_PORT, 4242)
        for key in list(os.environ):
            self.assertFalse(key.startswith("WOLFEDEN_PROXY_"), f"leaked in os.environ: {key}")

        # Even if re-injected, _thread_env and bg_tasks._build_spawn_env strip them.
        env_t = server._thread_env("")
        for key in env_t:
            self.assertFalse(key.startswith("WOLFEDEN_PROXY_"), f"leaked in _thread_env: {key}")
        self.assertEqual(env_t["WOLFEDEN_URL"], "http://127.0.0.1:4242")
        self.assertEqual(server._current_wolfeden_url(), "http://127.0.0.1:4242")

        env_bg = bg_tasks._build_spawn_env({"WOLFEDEN_PROXY_TOKEN": "leak", "WOLFEDEN_PROXY_FOO": "bar", "KEEP": "1"})
        self.assertEqual(env_bg.get("KEEP"), "1")
        for key in env_bg:
            self.assertFalse(key.startswith("WOLFEDEN_PROXY_"), f"leaked in bg_tasks env: {key}")

    def test_lan_hub_auth_gate_through_proxy(self):
        self.cfg_path.write_text(json.dumps({"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"}), encoding="utf-8")
        lan_token, _ = lan_hub.ensure_lan_token(cfg={"lan_hub_enabled": True})
        _srv, port = self._start_srv(proxy_managed=True, role="active", public_host="0.0.0.0", public_port=4100)

        # Remote client IP through proxy requires LAN auth.
        st_unauth, _h, raw = _http_req(
            port,
            "GET",
            "/api/config",
            headers=self._proxy_headers({
                "X-WolfeDen-Public-Host": "0.0.0.0",
                "X-WolfeDen-Client-IP": "192.168.1.42",
            }),
        )
        self.assertEqual(st_unauth, 401)
        self.assertEqual(json.loads(raw)["error"], "lan_auth_required")

        # Blank client IP MUST NOT bypass LAN Hub auth by falling back to 127.0.0.1.
        st_blank, _hb, raw_b = _http_req(
            port,
            "GET",
            "/api/config",
            headers={
                "X-WolfeDen-Proxy-Token": self.proxy_token,
                "X-WolfeDen-Public-Host": "0.0.0.0",
                "X-WolfeDen-Client-IP": "",
            },
        )
        self.assertEqual(st_blank, 401)
        self.assertEqual(json.loads(raw_b)["error"], "lan_auth_required")

        # Valid LAN Bearer token succeeds.
        st_ok, _h2, _raw2 = _http_req(
            port,
            "GET",
            "/api/config",
            headers=self._proxy_headers({
                "X-WolfeDen-Public-Host": "0.0.0.0",
                "X-WolfeDen-Client-IP": "192.168.1.42",
                "Authorization": f"Bearer {lan_token}",
            }),
        )
        self.assertEqual(st_ok, 200)

    def test_proxy_delegated_restart_ngrok_sync_and_pulse_status(self):
        ctl = _MockProxyCtlServer()
        self._servers.append(ctl)
        ctl_port = int(ctl.server_address[1])
        threading.Thread(target=ctl.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        ctl_url = f"http://127.0.0.1:{ctl_port}"

        _srv, port = self._start_srv(proxy_managed=True, role="active", proxy_ctl_url=ctl_url)
        hdrs = {
            **self._proxy_headers(),
            server.HUMAN_SESSION_HEADER: server.get_human_session_token(),
        }

        # Pulse status reports proxy_managed=True.
        ps = pulse.PulseController(server, boot_sha="deadbeef")
        self.assertTrue(ps.get_status(include_active_count=False)["proxy_managed"])

        # POST /api/server/restart delegates to POST /_ctl/reload.
        ctl.reload_status = 202
        st_r, _hr, raw_r = _http_req(
            port,
            "POST",
            "/api/server/restart",
            headers=hdrs,
            body={"force": True, "reason": "proxy test"},
        )
        self.assertEqual(st_r, 202)
        self.assertTrue(json.loads(raw_r)["restarting"])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if any(p == "/_ctl/reload" for _m, p, _h, _b in ctl.calls):
                break
            time.sleep(0.05)
        reload_calls = [c for c in ctl.calls if c[1] == "/_ctl/reload"]
        self.assertEqual(len(reload_calls), 1)
        self.assertEqual(reload_calls[0][2].get("Authorization"), f"Bearer {self.proxy_token}")
        self.assertEqual(reload_calls[0][3].get("reason"), "proxy test")

        # Reset restart state and test rollback when /_ctl/reload returns 500.
        server._rollback_proxy_restart_state()
        ctl.calls.clear()
        ctl.reload_status = 500
        st_r2, _hr2, _raw_r2 = _http_req(
            port,
            "POST",
            "/api/server/restart",
            headers=hdrs,
            body={"force": True, "reason": "fail test"},
        )
        self.assertEqual(st_r2, 202)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not server._RESTART_IN_PROGRESS and not server._RESTART_LOCK.locked():
                break
            time.sleep(0.05)
        self.assertFalse(server._RESTART_IN_PROGRESS, "500 from /_ctl/reload must roll back")
        self.assertFalse(server._RESTART_LOCK.locked(), "500 from /_ctl/reload must release lock")

        # PATCH /api/config with ngrok_enabled delegates to POST /_ctl/ngrok/sync.
        ctl.calls.clear()
        st_cfg, _hc, _rc = _http_req(
            port,
            "PATCH",
            "/api/config",
            headers=hdrs,
            body={"ngrok_enabled": True},
        )
        self.assertEqual(st_cfg, 200)
        sync_calls = [c for c in ctl.calls if c[1] == "/_ctl/ngrok/sync"]
        self.assertEqual(len(sync_calls), 1)

        # _get_ngrok_status uses proxy ctl with 2s TTL cache when allowed in test.
        with mock.patch.dict(os.environ, {"WOLFEDEN_ALLOW_NGROK_IN_TEST": "1"}, clear=False):
            st1 = server._get_ngrok_status()
            st2 = server._get_ngrok_status()
            self.assertEqual(st1["state"], "running")
            self.assertEqual(st1["url"], "https://test-proxy.ngrok.io")
            self.assertEqual(st2["url"], "https://test-proxy.ngrok.io")
            self.assertEqual(ctl.ngrok_status_hits, 1, "expected 2s TTL cache hit")

    def test_e2e_howl_proxy_real_server_zero_drop_cutover(self):
        """Real Go howl proxy + two real Python server.py processes zero-drop cutover."""
        go_bin = shutil.which("go")
        if not go_bin:
            self.skipTest("go toolchain not on PATH")

        howl_dir = REPO_ROOT / "packages" / "howl"
        bin_name = "howl-e2e.exe" if os.name == "nt" else "howl-e2e"
        howl_bin = self.tmp / bin_name
        build_proc = subprocess.run(
            [go_bin, "build", "-o", str(howl_bin), "./cmd/howl"],
            cwd=str(howl_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(build_proc.returncode, 0, f"go build failed: {build_proc.stderr}")

        fake_home = self.tmp / "e2e-home"
        claude_home = fake_home / ".claude"
        wolfepack_home = fake_home / ".wolfepack"
        claude_home.mkdir(parents=True, exist_ok=True)
        wolfepack_home.mkdir(parents=True, exist_ok=True)
        (claude_home / "wolfeden.json").write_text("{}", encoding="utf-8")

        env = dict(os.environ)
        for k in list(env.keys()):
            if k.startswith("WOLFEDEN_PROXY_"):
                env.pop(k, None)
        env.update({
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "CLAUDE_HOME": str(claude_home),
            "WOLFEPACK_HOME": str(wolfepack_home),
            "WOLFEPACK_RECALL_DB": str(claude_home / "wolfeden-recall.sqlite"),
            "WOLFEDEN_DISABLE_NGROK": "1",
            "WOLFEDEN_DISABLE_AGY_BOOT_SWEEP": "1",
            "WOLFEDEN_DISABLE_BOOT_PREWARM": "1",
            "WOLFEDEN_CONFIG_PATH": str(claude_home / "wolfeden.json"),
            "WOLFEPACK_PENDING_RESTART_RESUME_PATH": str(claude_home / "pending-restart-resume.json"),
            "WOLFEPACK_TASKS_LOG_DIR": str(claude_home / "wolfeden-tasks"),
        })
        # Exercise all 5 managed background services (cron, PR monitor, Pulse,
        # scaling telemetry, ready-queue watcher) across the real cutover.
        for svc_disable_var in (
            "WOLFEDEN_DISABLE_PULSE",
            "WOLFEDEN_DISABLE_SCALING_POLL",
            "WOLFEDEN_DISABLE_READY_QUEUE_WATCHER",
        ):
            env.pop(svc_disable_var, None)

        proc = subprocess.Popen(
            [str(howl_bin), "--repo", str(REPO_ROOT), "den", "serve", "--host", "127.0.0.1", "--port", "0"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        state_path = claude_home / "wolfeden-proxy.json"
        ctl_url = ""
        proxy_token = ""
        try:
            # Wait for proxy state file to appear (initial standby booted + promoted).
            deadline = time.monotonic() + 20.0
            state = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"howl den serve exited early ({proc.returncode}): {out} {err}")
                if state_path.is_file():
                    try:
                        parsed = json.loads(state_path.read_text(encoding="utf-8"))
                        if parsed.get("public_port") and parsed.get("backend_pid"):
                            state = parsed
                            break
                    except ValueError:
                        pass
                time.sleep(0.1)
            self.assertIsNotNone(state, "wolfeden-proxy.json was not written within 20s")
            pub_port = int(state["public_port"])
            pid_a = int(state["backend_pid"])
            proxy_pid = int(state["proxy_pid"])
            ctl_url = str(state["ctl_url"])
            proxy_token = str(state["token"])

            # Public health includes both backend PID and proxy PID.
            st_h, hdrs_h, raw_h = _http_req(pub_port, "GET", "/api/health")
            self.assertEqual(st_h, 200)
            self.assertEqual(int(hdrs_h.get("x-wolfeden-pid") or 0), pid_a)
            self.assertEqual(int(hdrs_h.get("x-wolfeden-proxy-pid") or 0), proxy_pid)
            self.assertTrue(json.loads(raw_h)["ok"])

            # Public listener blocks /_internal/* and /_ctl/*.
            st_int, _, _ = _http_req(pub_port, "GET", "/_internal/ready")
            st_ctl, _, _ = _http_req(pub_port, "GET", "/_ctl/status")
            self.assertEqual(st_int, 404)
            self.assertEqual(st_ctl, 404)

            # Fetch the page through the proxy as a browser navigation request to
            # obtain the process's Human Session Token (H9 Fetch-Metadata gate).
            st_idx, _hdrs_idx, raw_idx = _http_req(
                pub_port,
                "GET",
                "/",
                headers={
                    "Accept": "text/html",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Site": "none",
                },
            )
            self.assertEqual(st_idx, 200)
            m_tok = re.search(
                r'<meta\s+name="wolfeden-human-token"\s+content="([^"]+)"',
                raw_idx.decode("utf-8", errors="replace"),
            )
            self.assertIsNotNone(m_tok, "GET / must inject wolfeden-human-token meta tag through proxy")
            human_headers = {server.HUMAN_SESSION_HEADER: m_tok.group(1)}

            # Hammer /api/health and /api/config continuously while triggering POST /api/server/restart.
            stop_hammer = threading.Event()
            errors = []
            ok_count = [0]

            def _hammer():
                idx = 0
                while not stop_hammer.is_set():
                    path = "/api/health" if (idx % 2 == 0) else "/api/config"
                    idx += 1
                    try:
                        st, _h, _r = _http_req(pub_port, "GET", path, timeout=6.0)
                        if st != 200:
                            errors.append(f"{path} -> HTTP {st}")
                        else:
                            ok_count[0] += 1
                    except Exception as exc:
                        errors.append(f"{path} -> {exc!r}")
                    time.sleep(0.02)

            hammer_threads = [threading.Thread(target=_hammer, daemon=True) for _ in range(4)]
            for t in hammer_threads:
                t.start()
            try:
                st_rst, _hr, raw_rst = _http_req(
                    pub_port,
                    "POST",
                    "/api/server/restart",
                    headers=human_headers,
                    body={"force": True, "reason": "e2e cutover test"},
                    timeout=10.0,
                )
                self.assertEqual(st_rst, 202, f"unexpected restart response: {raw_rst}")

                # Wait for backend PID to cut over to pid_b != pid_a.
                pid_b = pid_a
                cut_deadline = time.monotonic() + 20.0
                while time.monotonic() < cut_deadline:
                    st_c, hdrs_c, _ = _http_req(pub_port, "GET", "/api/health", timeout=5.0)
                    if st_c == 200:
                        seen_pid = int(hdrs_c.get("x-wolfeden-pid") or 0)
                        if seen_pid and seen_pid != pid_a:
                            pid_b = seen_pid
                            break
                    time.sleep(0.1)
                if pid_b == pid_a:
                    proxy_log = claude_home / "wolfeden-proxy.log"
                    srv_err = claude_home / "wolfeden-server.err.log"
                    plog = proxy_log.read_text(encoding="utf-8", errors="replace") if proxy_log.is_file() else "<none>"
                    slog = srv_err.read_text(encoding="utf-8", errors="replace")[-2000:] if srv_err.is_file() else "<none>"
                    self.fail(f"backend PID did not switch across cutover (pid_a={pid_a})\n--- proxy.log ---\n{plog}\n--- server.err.log ---\n{slog}")
            finally:
                stop_hammer.set()
                for t in hammer_threads:
                    t.join(timeout=3.0)

            self.assertEqual(errors, [], f"zero-drop violation during cutover: {errors[:10]}")
            self.assertGreater(ok_count[0], 5)

            # Verify control plane reports cutover_count == 1 and active backend_pid == pid_b.
            req_st = urllib.request.Request(
                f"{ctl_url}/_ctl/status",
                headers={"Authorization": f"Bearer {proxy_token}"},
                method="GET",
            )
            with urllib.request.urlopen(req_st, timeout=5.0) as resp:
                ctl_st = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ctl_st["state"], "active")
            self.assertEqual(ctl_st["cutover_count"], 1)
            self.assertEqual(int(ctl_st["backend_pid"]), pid_b)
        finally:
            if ctl_url and proxy_token:
                try:
                    req_sd = urllib.request.Request(
                        f"{ctl_url}/_ctl/shutdown",
                        data=b"{}",
                        headers={
                            "Authorization": f"Bearer {proxy_token}",
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req_sd, timeout=5.0):
                        pass
                except Exception:
                    pass
            try:
                proc.wait(timeout=6.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


    def test_recall_indexer_aborts_promptly_on_quiesce_stop_event(self):
        """RecallIndex.reindex_all honors stop_event so quiesce never hangs mid-reindex."""
        from packages.wolfeden import recall as recall_mod

        db_path = self.tmp / "recall-abort.sqlite"
        idx = recall_mod.RecallIndex(db_path=db_path)
        stop_ev = threading.Event()
        loaded = []

        sessions = [{"id": f"claude:sess-{i}", "updated": f"2026-12-21T00:00:{i:02d}Z", "title": f"S{i}"} for i in range(50)]

        def _load(sess):
            loaded.append(sess["id"])
            if len(loaded) >= 2:
                stop_ev.set()
            return sess, [{"role": "user", "text": f"hello {sess['id']}"}]

        res = idx.reindex_all(lambda: sessions, _load, force=True, max_sessions=50, stop_event=stop_ev)
        self.assertTrue(res["ok"])
        self.assertTrue(res["aborted"])
        self.assertLessEqual(len(loaded), 2)

        # Already-set stop_event aborts before invoking list_sessions_fn.
        called = []
        res2 = idx.reindex_all(lambda: called.append(1) or sessions, _load, force=True, stop_event=stop_ev)
        self.assertTrue(res2["aborted"])
        self.assertEqual(called, [])

    def test_quiesce_uses_single_shared_deadline_across_slow_services(self):
        """All 5 managed services share ONE quiesce deadline instead of 5 serial 2s joins."""
        release_ev = threading.Event()
        stop_signaled = []

        class _SlowSvc:
            def __init__(self, name, sleep_s, block_ev):
                self.name = name
                self._stop_event = threading.Event()
                self._block_ev = block_ev
                self._thread = threading.Thread(target=self._run, name=name, daemon=True)
                self._sleep_s = sleep_s
                self._thread.start()

            def _run(self):
                self._stop_event.wait(5.0)
                stop_signaled.append(self.name)
                self._block_ev.wait(self._sleep_s)

            def stop(self, timeout=2.0):
                self._stop_event.set()
                if self._thread.is_alive():
                    self._thread.join(timeout=max(0.0, float(timeout)))

        svcs = [_SlowSvc(f"slow-svc-{i}", 0.2, release_ev) for i in range(5)]
        orig = (
            server._CRON_SCHEDULER,
            server._PR_MONITOR,
            server._PULSE_SERVICE,
            server._SCALING_POLLER,
            server._READY_QUEUE_WATCHER,
        )
        try:
            (
                server._CRON_SCHEDULER,
                server._PR_MONITOR,
                server._PULSE_SERVICE,
                server._SCALING_POLLER,
                server._READY_QUEUE_WATCHER,
            ) = svcs
            t0 = time.monotonic()
            clean = server._quiesce_background_services(join_timeout_s=0.6)
            elapsed = time.monotonic() - t0
            self.assertTrue(clean, "all 5 parallel services sleeping 0.2s should stop within 0.6s shared deadline")
            self.assertLess(elapsed, 0.55, f"expected parallel stop under 0.55s, took {elapsed:.2f}s")
            self.assertEqual(len(stop_signaled), 5)
        finally:
            release_ev.set()
            for s in svcs:
                s._thread.join(timeout=1.0)
            (
                server._CRON_SCHEDULER,
                server._PR_MONITOR,
                server._PULSE_SERVICE,
                server._SCALING_POLLER,
                server._READY_QUEUE_WATCHER,
            ) = orig

        # Stuck service exceeding shared deadline must return clean=False without
        # exceeding the shared budget across 5 services.
        stuck_release = threading.Event()
        stuck_svcs = [_SlowSvc(f"stuck-svc-{i}", 3.0, stuck_release) for i in range(5)]
        try:
            (
                server._CRON_SCHEDULER,
                server._PR_MONITOR,
                server._PULSE_SERVICE,
                server._SCALING_POLLER,
                server._READY_QUEUE_WATCHER,
            ) = stuck_svcs
            t0 = time.monotonic()
            clean2 = server._quiesce_background_services(join_timeout_s=0.25)
            elapsed2 = time.monotonic() - t0
            self.assertFalse(clean2, "stuck service threads past deadline must report loops_stopped=False")
            self.assertLess(elapsed2, 0.8, f"5 stuck services must share 0.25s deadline, took {elapsed2:.2f}s")
        finally:
            stuck_release.set()
            for s in stuck_svcs:
                s._thread.join(timeout=1.0)
            (
                server._CRON_SCHEDULER,
                server._PR_MONITOR,
                server._PULSE_SERVICE,
                server._SCALING_POLLER,
                server._READY_QUEUE_WATCHER,
            ) = orig


if __name__ == "__main__":
    unittest.main()
