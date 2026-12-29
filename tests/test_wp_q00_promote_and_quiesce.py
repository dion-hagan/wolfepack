"""Hermetic regression tests for wp-q00: sub-second /_internal/promote and
/_internal/quiesce alive_threads diagnostics.

Before the fix, ``_promote_backend`` ran the heavy one-shot boot scans
(orphan-council reconcile, onboarding detection, archive-shift sweep)
synchronously before answering HTTP 200, blowing the Go proxy's PromoteTimeout
on busy Windows hosts and rolling live :4100 back to a stale build. Quiesce
additionally reported ``loops_stopped=false`` with no clue which thread
blocked. These tests pin both fixes:

* promote answers 200 in <0.5s while the three heavy scans (patched to sleep)
  run on the ``wolfeden-boot-init-once`` daemon thread;
* that thread exits between steps when quiesce sets the stop event, so quiesce
  never stalls on it;
* the quiesce response carries ``alive_threads`` naming any thread still alive
  at the join deadline.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests import _isolation

_isolation.install_test_sandbox()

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


class PromoteFastAndQuiesceDiagnosticsTests(unittest.TestCase):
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
            "_BOOT_INIT_ONCE_THREAD": server._BOOT_INIT_ONCE_THREAD,
            "_SERVER_HOST": server._SERVER_HOST,
            "_SERVER_PORT": server._SERVER_PORT,
            "_ACTIVE_SERVER": server._ACTIVE_SERVER,
            "_RESTART_IN_PROGRESS": server._RESTART_IN_PROGRESS,
            "_CRON_SCHEDULER": server._CRON_SCHEDULER,
            "_PR_MONITOR": server._PR_MONITOR,
            "_READY_QUEUE_WATCHER": server._READY_QUEUE_WATCHER,
        }
        self._servers: list[object] = []
        server._SHUTDOWN_EVENT.clear()
        server._LOOPS_STOP_EVENT.clear()
        server._RESTART_IN_PROGRESS = False
        server._BACKEND_ACTIVATED_ONCE = False
        server._AUTO_RESUME_DISPATCHED = False
        with server._INFLIGHT_HTTP_LOCK:
            server._INFLIGHT_HTTP_COUNT = 0
        with server._BACKGROUND_THREADS_LOCK:
            server._BACKGROUND_THREADS.clear()
        self.proxy_token = "a" * 64
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wolfeden-wp-q00-test-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmpdir.name)
        self.cfg_path = server.WOLFEDEN_CONFIG_PATH
        self._orig_cfg_text = self.cfg_path.read_text(encoding="utf-8") if self.cfg_path.exists() else None
        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg_path.write_text(json.dumps({"lan_hub_enabled": False}), encoding="utf-8")
        # Keep boot quiet and hermetic under test: no prewarm scans, no pulse
        # ticker, no scaling poll, and no git subprocess for the boot_sha
        # capture (the real proxy-managed flow pre-creates the pulse service at
        # boot, so promote never pays it inside the timed window either).
        for patcher in (
            mock.patch.dict(os.environ, {
                "WOLFEDEN_DISABLE_BOOT_PREWARM": "1",
                "WOLFEDEN_DISABLE_PULSE": "1",
                "WOLFEDEN_DISABLE_SCALING_POLL": "1",
            }, clear=False),
            mock.patch.object(server._pulse, "detect_git_head", lambda repo_dir: "q00-boot-sha"),
            mock.patch.object(server, "_reconcile_boot_stale_runs_once", lambda *a, **k: None),
            mock.patch.object(server._pulse, "run_boot_auto_resume", lambda srv: {"ran": True}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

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
        with server._BACKGROUND_THREADS_LOCK:
            server._BACKGROUND_THREADS.clear()
        if self._orig_cfg_text is None:
            try:
                self.cfg_path.unlink()
            except OSError:
                pass
        else:
            self.cfg_path.write_text(self._orig_cfg_text, encoding="utf-8")
        for key, val in self._orig_state.items():
            setattr(server, key, val)
        os.environ.clear()
        os.environ.update(self._orig_env)
        _isolation.reset_server_caches()
        self._tmpdir.cleanup()

    def _start_srv(self, *, proxy_managed: bool = True, role: str = "standby") -> tuple[object, int]:
        server._PROXY_MANAGED = proxy_managed
        server._PROXY_TOKEN = self.proxy_token if proxy_managed else ""
        server._PROXY_CTL_URL = ""
        server._PUBLIC_HOST = "127.0.0.1"
        server._PUBLIC_PORT = 4100
        server._set_backend_role(role)
        srv = server._bind_wolfeden_server("127.0.0.1", 0)
        server._SERVER_HOST = "127.0.0.1"
        server._SERVER_PORT = int(srv.server_address[1])
        server._ACTIVE_SERVER = srv
        self._servers.append(srv)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        return srv, int(srv.server_address[1])

    def _proxy_headers(self) -> dict[str, str]:
        return {
            "X-WolfeDen-Proxy-Token": self.proxy_token,
            "X-WolfeDen-Client-IP": "127.0.0.1",
            "X-WolfeDen-Public-Host": "127.0.0.1",
            "X-WolfeDen-Public-Port": "4100",
        }

    @contextlib.contextmanager
    def _quiet_boot_steps(self):
        """Patch the three heavy one-shot boot scans to instant no-ops."""
        with mock.patch.object(server._council, "reconcile_orphaned_councils", lambda *a, **k: 0), \
             mock.patch.object(server._onboarding, "detect_and_load_onboarding", lambda *a, **k: {"ok": True}), \
             mock.patch.object(server._thread_rotation, "sweep_archive_rotated_shifts", lambda *a, **k: {"ok": True}):
            yield

    def _slow_boot_step_mocks(self, release: threading.Event, calls: list):
        """Patch the three heavy one-shot boot scans to block on ``release``.

        Each step records its name in ``calls`` then waits up to 3s, so a
        synchronous promote would take >=3s (and the HTTP call would time out
        at 5s) while an async one returns immediately.
        """
        def _mk(name):
            def _fn(*args, **kwargs):
                calls.append(name)
                release.wait(3.0)
                return {"ok": True, "archived_count": 0}
            return _fn

        return (
            mock.patch.object(server._council, "reconcile_orphaned_councils", _mk("council")),
            mock.patch.object(server._onboarding, "detect_and_load_onboarding", _mk("onboarding")),
            mock.patch.object(server._thread_rotation, "sweep_archive_rotated_shifts", _mk("rotation")),
        )

    def test_promote_answers_subsecond_while_heavy_boot_init_runs_async(self):
        _srv, port = self._start_srv(proxy_managed=True, role="standby")
        hdrs = self._proxy_headers()
        release = threading.Event()
        calls: list = []
        p1, p2, p3 = self._slow_boot_step_mocks(release, calls)
        with p1, p2, p3:
            t0 = time.monotonic()
            st, _h, raw = _http_req(port, "POST", "/_internal/promote", headers=hdrs, timeout=5.0)
            elapsed = time.monotonic() - t0
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertEqual(body["role"], "active")
        self.assertFalse(body["already_active"])
        self.assertEqual(body["pid"], os.getpid())
        # If promote blocked on the heavy scans (3s each) this would be >=3s.
        self.assertLess(elapsed, 0.5, "promote blocked on heavy boot-init scans (%.2fs)" % elapsed)
        try:
            # The wolfeden-boot-init-once daemon thread picked the steps up...
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not calls:
                time.sleep(0.02)
            self.assertTrue(calls, "wolfeden-boot-init-once never ran the heavy steps")
            self.assertIn(
                "wolfeden-boot-init-once",
                [t.name for t in threading.enumerate()],
            )
        finally:
            release.set()

    def test_boot_init_once_exits_between_steps_when_quiesce_stops_loops(self):
        """A quiesce mid-boot-init must not wait on it, and the guard skips the rest."""
        _srv, port = self._start_srv(proxy_managed=True, role="standby")
        hdrs = self._proxy_headers()
        release = threading.Event()
        calls: list = []
        p1, p2, p3 = self._slow_boot_step_mocks(release, calls)
        with p1, p2, p3:
            st, _h, _raw = _http_req(port, "POST", "/_internal/promote", headers=hdrs)
            self.assertEqual(st, 200)
            # Wait until the first heavy step is in flight (blocked on release).
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not calls:
                time.sleep(0.02)
            self.assertEqual(calls, ["council"])
            init_th = server._BOOT_INIT_ONCE_THREAD
            self.assertIsInstance(init_th, threading.Thread)
            self.assertTrue(init_th.is_alive())
            # Quiesce must answer immediately: wolfeden-boot-init-once is
            # deliberately untracked, so the join loop never blocks on the scan.
            t0 = time.monotonic()
            st_q, _hq, raw_q = _http_req(port, "POST", "/_internal/quiesce", headers=hdrs,
                                         body={"drain_timeout_s": 1.0}, timeout=10.0)
            q_elapsed = time.monotonic() - t0
            self.assertEqual(st_q, 200)
            q_body = json.loads(raw_q)
            self.assertTrue(q_body["loops_stopped"])
            self.assertNotIn("wolfeden-boot-init-once", q_body["alive_threads"])
            self.assertLess(q_elapsed, 1.0, "quiesce stalled on the in-flight boot-init scan")
            # Let the first step finish; the between-step guard must skip the rest.
            release.set()
            init_th.join(timeout=4.0)
        time.sleep(0.3)
        self.assertEqual(calls, ["council"], "boot-init guard did not skip remaining steps after quiesce")
        self.assertFalse(init_th.is_alive())

    def test_quiesce_stops_loops_cleanly_and_reports_empty_alive_threads(self):
        _srv, port = self._start_srv(proxy_managed=True, role="standby")
        hdrs = self._proxy_headers()
        with self._quiet_boot_steps():
            st, _h, _raw = _http_req(port, "POST", "/_internal/promote", headers=hdrs)
        self.assertEqual(st, 200)
        st, _h, raw = _http_req(port, "POST", "/_internal/quiesce", headers=hdrs,
                                body={"drain_timeout_s": 1.0}, timeout=10.0)
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertTrue(body["loops_stopped"])
        self.assertEqual(body["alive_threads"], [])
        self.assertEqual(body["inflight_remaining"], 0)

    def test_quiesce_alive_out_names_threads_that_refuse_to_stop(self):
        """Direct call: a tracked loop that ignores the stop event is named."""
        release = threading.Event()
        stuck_name = "wolfeden-test-stuck-loop"

        def _stuck():
            release.wait(10.0)

        th = threading.Thread(target=_stuck, name=stuck_name, daemon=True)
        th.start()
        server._track_background_thread(th)
        try:
            alive: list = []
            t0 = time.monotonic()
            clean = server._quiesce_background_services(join_timeout_s=0.3, alive_out=alive)
            elapsed = time.monotonic() - t0
            self.assertFalse(clean)
            self.assertEqual(alive, [stuck_name])
            self.assertLess(elapsed, 2.0)
        finally:
            release.set()
            th.join(timeout=2.0)
            with server._BACKGROUND_THREADS_LOCK:
                server._BACKGROUND_THREADS[:] = [t for t in server._BACKGROUND_THREADS if t.is_alive()]

    def test_quiesce_http_response_names_stuck_service_thread(self):
        """End-to-end: the /_internal/quiesce JSON carries the blocking thread name."""
        _srv, port = self._start_srv(proxy_managed=True, role="standby")
        hdrs = self._proxy_headers()
        with self._quiet_boot_steps():
            st, _h, _raw = _http_req(port, "POST", "/_internal/promote", headers=hdrs)
        self.assertEqual(st, 200)
        release = threading.Event()
        stuck_name = "wolfeden-test-stuck-service"

        class _StuckSvc:
            """Managed-service stub whose loop refuses to unwind: stop() signals
            but never joins, and the thread ignores the stop event."""

            def __init__(self):
                self._stop_event = threading.Event()
                self._thread = threading.Thread(target=lambda: release.wait(10.0),
                                                name=stuck_name, daemon=True)
                self._thread.start()

            def stop(self, timeout=2.0):
                self._stop_event.set()

        orig = server._CRON_SCHEDULER
        stub = _StuckSvc()
        server._CRON_SCHEDULER = stub
        try:
            st, _h, raw = _http_req(port, "POST", "/_internal/quiesce", headers=hdrs,
                                    body={"drain_timeout_s": 0.5}, timeout=10.0)
            self.assertEqual(st, 200)
            body = json.loads(raw)
            self.assertFalse(body["loops_stopped"])
            self.assertIn(stuck_name, body["alive_threads"])
        finally:
            server._CRON_SCHEDULER = orig
            release.set()
            stub._thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()