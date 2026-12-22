"""wp-fat.4 verification: async Cron + Safe Janitor lifecycle (backend + UI).

Backend (``TestAsyncCronAndJanitorBackend``) drives an ephemeral hermetic
WolfeDen server and asserts the wp-fat.4 contract end to end:

1. ``POST /api/schedules/<id>/run`` answers **202 in under 100 ms** while the
   action runner blocks, emits ``schedule_started`` -> ``schedule_run`` over
   the real SSE hub, rejects a duplicate with **409 already_running**, and
   clears the in-flight state when the run finishes.
2. Zero-token skips and action errors still emit ``schedule_run`` and clear
   ``_in_flight`` (no stuck spinner); ``?sync=1`` / ``{"sync": true}`` keep the
   legacy synchronous 200 path.
3. ``_run_scheduled_action`` (reply_thread) posts through
   ``_WARM_POOL.send_message`` (never a removed ``send_turn``).
4. ``POST /api/janitor/run`` mirrors the cron contract: 202 < 100 ms,
   ``janitor_started`` -> ``janitor_run``, 409 duplicate, sync opt-in 200.

Playwright (``TestAsyncCronAndJanitorPlaywrightDarkAndLight``) follows
``tests/test_perf_fat7_async_ux.py``: dark + light Chromium suites over the
hermetic E2E server verify the Run Now spinner + 202 persistence + SSE clear,
the Save double-click guard (one POST per triple click), the janitor Dry Run
pair-lock + preview box, and zero page/console errors in both themes.

Hermeticity: ``tests._isolation.install_test_sandbox()`` runs before any
wolfeden import; every test works inside its own ``tempfile.mkdtemp`` root
with env-var path overrides restored in cleanup. No live home state is
touched and no real subprocess is spawned (the zero-token pre-flight shell
command is mocked at ``scheduler._run_shell_cmd``).
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import janitor as _jan  # noqa: E402
import scheduler as _sched  # noqa: E402
import server as _srv  # noqa: E402

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

_JSON_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store"}

# Wraps EventSource so the sidebar SSE instance the app builds in
# connectSidebarEvents() is capturable: `state` is module-scoped (never on
# window), but every instance for /api/events is saved here for dispatching
# real MessageEvents through the app's own listeners.
_SSE_CAPTURE_INIT_SCRIPT = """
(() => {
  const Native = window.EventSource;
  if (!Native) return;
  class CaptureEventSource extends Native {
    constructor(url, initDict) {
      super(url, initDict);
      try {
        if (String(url).includes("/api/events")) {
          window.__lastEventsSource = this;
        }
      } catch (_) {}
    }
  }
  window.EventSource = CaptureEventSource;
})();
"""

# The one schedule the routed GET /api/schedules returns in the UI suite.
_SCHED_FAT4 = {
    "id": "sched-fat4-1",
    "name": "Fat4 Slow Watcher",
    "cron": "*/10 * * * *",
    "enabled": True,
    "builtin": False,
    "running": False,
    "action_type": "run_pup",
    "model": "deepseek",
    "prompt": "watch the repo",
    "check_cmd": "",
    "trigger_on": "nonzero",
    "has_zero_token_check": False,
    "next_run_at": None,
    "zero_token_skips": 0,
    "triggered_runs": 0,
    "runs": [],
}


class TestAsyncCronAndJanitorBackend(unittest.TestCase):
    """Ephemeral-server tests for the wp-fat.4 async 202/SSE/409 contract."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="wolfepack-fat4-backend-")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        env_backup = {}
        for key, name in (
            ("WOLFEPACK_SCHEDULES_FILE", "schedules.json"),
            ("WOLFEPACK_JANITOR_CONFIG_FILE", "janitor-config.json"),
            ("WOLFEPACK_JANITOR_AUDIT_FILE", "janitor-audit.jsonl"),
        ):
            env_backup[key] = os.environ.get(key)
            os.environ[key] = str(pathlib.Path(self._tmp) / name)

        def _restore_env():
            for key, old in env_backup.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

        self.addCleanup(_restore_env)
        self.addCleanup(setattr, _srv, "_CRON_SCHEDULER", getattr(_srv, "_CRON_SCHEDULER", None))
        self.addCleanup(setattr, _srv, "_JANITOR_SERVICE", getattr(_srv, "_JANITOR_SERVICE", None))
        self.addCleanup(setattr, _srv, "DEMO_MODE", getattr(_srv, "DEMO_MODE", False))
        _srv.DEMO_MODE = False
        _srv._CRON_SCHEDULER = None
        _srv._JANITOR_SERVICE = None
        self.base_url = self._start_server()

    def _start_server(self):
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        t = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()

        def _stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(_stop)
        return f"http://127.0.0.1:{port}"

    @staticmethod
    def _req(base, method, path, body=None, timeout=10.0):
        url = base + path
        data = None
        headers = {}
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            headers[_srv.HUMAN_SESSION_HEADER] = _srv.get_human_session_token()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def _subscribe_sse(self):
        q = _srv._SIDEBAR_SSE_HUB.subscribe()
        self.addCleanup(_srv._SIDEBAR_SSE_HUB.unsubscribe, q)
        return q

    @staticmethod
    def _drain_until(q, event_name, timeout_s=6.0):
        """Collect (name, payload) tuples until ``event_name`` shows up."""
        events = []
        end = time.monotonic() + timeout_s
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            try:
                item = q.get(timeout=remaining)
            except queue.Empty:
                break
            if item is None:
                break
            events.append(item)
            if item[0] == event_name:
                break
        return events

    def _install_scheduler(self, action_runner=None):
        """Inject a CronScheduler the server getter will keep (path matches env)."""
        store = pathlib.Path(os.environ["WOLFEPACK_SCHEDULES_FILE"])
        sched = _sched.CronScheduler(
            store,
            action_runner=action_runner or (lambda s, out: {"ok": True, "summary": "default"}),
            on_event=_srv._on_schedule_event,
            is_draining=lambda: False,
        )
        _srv._CRON_SCHEDULER = sched
        return sched

    def _install_janitor(self, list_sessions):
        """Inject a JanitorService whose paths match the env-derived targets."""
        svc = _jan.JanitorService(
            config_path=_jan.default_janitor_config_path(),
            audit_path=_jan.default_janitor_audit_path(),
            adapters={"list_sessions": list_sessions},
        )
        _srv._JANITOR_SERVICE = svc
        return svc

    def _make_schedule(self, sched, name, **extra):
        payload = {
            "name": name,
            "cron": "*/10 * * * *",
            "prompt": "fat4 test prompt",
            "action_type": "run_pup",
        }
        payload.update(extra)
        return sched.create_schedule(payload)

    # -- 1. Cron async run: 202 < 100 ms, SSE lifecycle, 409 duplicate ----------

    def test_schedule_run_returns_202_under_100ms_and_emits_sse_and_409_duplicate(self):
        gate = threading.Event()
        runner_calls = []

        def slow_runner(sched_rec, check_output):
            runner_calls.append(sched_rec.get("id"))
            gate.wait(timeout=2.0)
            return {"ok": True, "summary": "slow runner finished"}

        sched = self._install_scheduler(action_runner=slow_runner)
        sid = self._make_schedule(sched, "Fat4 Slow Watcher")["id"]
        q = self._subscribe_sse()

        # Warm the HTTP stack so the measured POST is not the first request ever.
        for _ in range(3):
            status, _body = self._req(self.base_url, "GET", "/api/schedules")
            self.assertEqual(status, 200)

        t0 = time.perf_counter()
        status, res = self._req(self.base_url, "POST", f"/api/schedules/{sid}/run")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[fat4] POST /api/schedules/{sid}/run -> HTTP {status} in {elapsed_ms:.1f} ms")
        self.assertEqual(status, 202)
        self.assertLess(elapsed_ms, 100.0, f"202 response took {elapsed_ms:.1f} ms (budget: 100 ms)")
        self.assertIs(res.get("ok"), True)
        self.assertEqual(res.get("status"), "running")
        self.assertEqual(res.get("schedule_id"), sid)
        run_id = str(res.get("run_id") or "")
        self.assertTrue(run_id, "202 body must carry a non-empty run_id")

        # While the runner is still blocked: the list shows it running and a
        # second POST is rejected 409 already_running.
        status, listing = self._req(self.base_url, "GET", "/api/schedules")
        self.assertEqual(status, 200)
        rows = {s.get("id"): s for s in listing.get("schedules", []) if isinstance(s, dict)}
        self.assertIn(sid, rows)
        self.assertIs(rows[sid].get("running"), True)
        status2, dup = self._req(self.base_url, "POST", f"/api/schedules/{sid}/run")
        self.assertEqual(status2, 409)
        self.assertEqual(dup.get("status"), "already_running")

        # Let the runner finish and collect the SSE lifecycle off the hub.
        gate.set()
        events = self._drain_until(q, "schedule_run", timeout_s=5.0)
        names = [name for name, _payload in events]
        self.assertIn("schedule_started", names)
        self.assertIn("schedule_run", names)
        self.assertLess(names.index("schedule_started"), names.index("schedule_run"))
        started = dict(events[names.index("schedule_started")][1])
        run_evt = dict(events[names.index("schedule_run")][1])
        self.assertEqual(started.get("schedule_id"), sid)
        self.assertEqual(started.get("run_id"), run_id)
        self.assertEqual(started.get("status"), "running")
        self.assertTrue(str(started.get("ts") or ""), "schedule_started must carry a ts")
        self.assertEqual(run_evt.get("schedule_id"), sid)
        self.assertEqual(run_evt.get("run_id"), run_id)
        self.assertEqual(run_evt.get("status"), "ok")
        self.assertIsInstance(run_evt.get("run"), dict)

        # Final state: no longer running, completed run recorded on the schedule.
        status, listing = self._req(self.base_url, "GET", "/api/schedules")
        self.assertEqual(status, 200)
        rows = {s.get("id"): s for s in listing.get("schedules", []) if isinstance(s, dict)}
        self.assertIs(rows[sid].get("running"), False)
        runs = rows[sid].get("runs") or []
        self.assertTrue(
            any(isinstance(r, dict) and r.get("run_id") == run_id for r in runs),
            f"completed run {run_id} missing from schedule runs: {runs}",
        )
        self.assertEqual(runner_calls, [sid])
        self.assertNotIn(sid, sched._in_flight)

    # -- 2. Zero-token skip + action error still emit and clear in-flight -------

    def test_schedule_zero_token_skip_and_error_emit_schedule_run_and_clear_in_flight(self):
        sched = self._install_scheduler()
        q = self._subscribe_sse()

        # (a) check_cmd exits 0 with trigger_on "nonzero" -> zero-token skip.
        # The shell call is mocked at module level: no subprocess is spawned.
        zero_sid = self._make_schedule(
            sched,
            "Fat4 Zero Token",
            check_cmd="wolfepack-fat4-check --exit-0",
            trigger_on="nonzero",
        )["id"]
        fake_check = {"returncode": 0, "output": "", "ok": True, "elapsed_ms": 1, "timed_out": False}
        with mock.patch.object(_sched, "_run_shell_cmd", return_value=dict(fake_check)) as fake_shell:
            status, _res = self._req(self.base_url, "POST", f"/api/schedules/{zero_sid}/run")
            self.assertEqual(status, 202)
            events = self._drain_until(q, "schedule_run", timeout_s=5.0)
        self.assertTrue(fake_shell.called, "the zero-token pre-flight command must run")
        names = [name for name, _payload in events]
        self.assertIn("schedule_started", names)
        run_events = [
            payload for name, payload in events
            if name == "schedule_run" and payload.get("schedule_id") == zero_sid
        ]
        self.assertTrue(run_events, "no schedule_run event for the zero-token schedule")
        run_evt = run_events[-1]
        self.assertEqual(run_evt.get("status"), "skipped_zero_token")
        run_rec = run_evt.get("run") or {}
        self.assertEqual(run_rec.get("status"), "skipped_zero_token")
        self.assertEqual(run_rec.get("check_returncode"), 0)
        self.assertNotIn(zero_sid, sched._in_flight)

        # (b) An action runner that raises: the run reports "error" and the
        # in-flight state still clears, so a subsequent run is accepted.
        def boom_runner(sched_rec, check_output):
            raise RuntimeError("boom")

        sched.action_runner = boom_runner
        err_sid = self._make_schedule(sched, "Fat4 Error Watcher")["id"]
        status, _res = self._req(self.base_url, "POST", f"/api/schedules/{err_sid}/run")
        self.assertEqual(status, 202)
        events = self._drain_until(q, "schedule_run", timeout_s=5.0)
        run_events = [
            payload for name, payload in events
            if name == "schedule_run" and payload.get("schedule_id") == err_sid
        ]
        self.assertTrue(run_events, "no schedule_run event for the error run")
        run_evt = run_events[-1]
        self.assertEqual(run_evt.get("status"), "error")
        run_rec = run_evt.get("run") or {}
        self.assertEqual(run_rec.get("status"), "error")
        self.assertIn("boom", f"{run_rec.get('summary', '')}{run_rec.get('error', '')}")
        self.assertNotIn(err_sid, sched._in_flight)

        # No stuck spinner: the very next run is accepted (202, not 409).
        status, res = self._req(self.base_url, "POST", f"/api/schedules/{err_sid}/run")
        self.assertEqual(status, 202)
        self.assertNotEqual(res.get("status"), "already_running")
        self._drain_until(q, "schedule_run", timeout_s=5.0)
        self.assertNotIn(err_sid, sched._in_flight)

    # -- 3. Sync opt-in backward compatibility (?sync=1 and body sync) ----------

    def test_schedule_run_sync_opt_in_backward_compatibility(self):
        def fast_runner(sched_rec, check_output):
            return {"ok": True, "summary": "sync fast runner"}

        sched = self._install_scheduler(action_runner=fast_runner)
        sid = self._make_schedule(sched, "Fat4 Sync Watcher")["id"]

        status, res = self._req(self.base_url, "POST", f"/api/schedules/{sid}/run?sync=1")
        self.assertEqual(status, 200, "sync opt-in must answer 200 with the finished run")
        self.assertIs(res.get("ok"), True)
        run_rec = res.get("run") or {}
        self.assertEqual(run_rec.get("status"), "ok")
        self.assertTrue(run_rec.get("run_id"))
        self.assertNotIn(sid, sched._in_flight)

        status, res = self._req(
            self.base_url, "POST", f"/api/schedules/{sid}/run", body={"sync": True}
        )
        self.assertEqual(status, 200, 'body {"sync": true} must answer 200 with the finished run')
        self.assertIs(res.get("ok"), True)
        run_rec = res.get("run") or {}
        self.assertEqual(run_rec.get("status"), "ok")
        self.assertTrue(run_rec.get("run_id"))
        self.assertNotIn(sid, sched._in_flight)

    # -- 4. reply_thread dispatches through the warm pool's send_message --------

    def test_run_scheduled_action_reply_thread_uses_warm_pool_send_message(self):
        self.assertTrue(hasattr(_srv._WARM_POOL, "send_message"))
        self.assertFalse(hasattr(_srv._WARM_POOL, "send_turn"))

        # _decode_session_id requires the claude: payload to be base64-of-UTF-8
        # (server.py), so the target id is a valid encoded session, not raw text.
        target_sid = "claude:" + base64.urlsafe_b64encode(b"abc123").decode("utf-8")
        self.assertEqual(target_sid, "claude:YWJjMTIz")
        tmp_cwd = tempfile.mkdtemp(prefix="wolfepack-fat4-cwd-")
        self.addCleanup(shutil.rmtree, tmp_cwd, ignore_errors=True)

        sched = {
            "id": "sched-fat4-reply",
            "name": "Test",
            "action_type": "reply_thread",
            "target_session_id": target_sid,
            "prompt": "ping",
            "cwd": tmp_cwd,
        }
        meta = {
            "id": "claude:target-meta",
            "session_id": "sess-1",
            "cwd": tmp_cwd,
            "label": "Fat4 Target",
        }
        with mock.patch.object(
            _srv, "_session_items", return_value=(dict(meta), [], 0)
        ), mock.patch.object(
            _srv,
            "_resolve_live_shift_leaf_for_session",
            return_value={"hops": 0, "is_live": True, "target_id": ""},
        ), mock.patch.object(
            _srv, "_get_session_rotated_to", return_value=None
        ), mock.patch.object(
            _srv._WARM_POOL, "send_message"
        ) as send_mock:
            res = _srv._run_scheduled_action(dict(sched), "")

        self.assertIs(res.get("ok"), True, res)
        self.assertEqual(res.get("session_id"), "claude:target-meta")
        send_mock.assert_called_once()
        kwargs = send_mock.call_args.kwargs
        self.assertEqual(kwargs.get("prompt_text"), "ping")
        self.assertEqual(kwargs.get("sender"), "scheduler")

    # -- 5. Janitor async run: 202 < 100 ms, SSE lifecycle, 409 duplicate -------

    def test_janitor_run_returns_202_under_100ms_and_emits_sse_and_409_duplicate(self):
        gate = threading.Event()
        list_calls = []

        def slow_list_sessions():
            list_calls.append(time.monotonic())
            gate.wait(timeout=2.0)
            return []

        self._install_janitor(slow_list_sessions)
        q = self._subscribe_sse()

        # Warm up: the first status call builds the cron scheduler + service.
        for _ in range(3):
            status, _body = self._req(self.base_url, "GET", "/api/janitor/status")
            self.assertEqual(status, 200)

        t0 = time.perf_counter()
        status, res = self._req(self.base_url, "POST", "/api/janitor/run", body={"dry_run": True})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[fat4] POST /api/janitor/run -> HTTP {status} in {elapsed_ms:.1f} ms")
        self.assertEqual(status, 202)
        self.assertLess(elapsed_ms, 100.0, f"202 response took {elapsed_ms:.1f} ms (budget: 100 ms)")
        self.assertIs(res.get("ok"), True)
        self.assertEqual(res.get("status"), "running")
        self.assertIs(res.get("dry_run"), True)
        run_id = str(res.get("run_id") or "")
        self.assertTrue(run_id, "202 body must carry a non-empty run_id")

        # In flight: status reports running + the active run id; duplicate -> 409.
        status, st = self._req(self.base_url, "GET", "/api/janitor/status")
        self.assertEqual(status, 200)
        self.assertIs(st.get("running"), True)
        self.assertEqual(st.get("active_run_id"), run_id)
        status2, dup = self._req(self.base_url, "POST", "/api/janitor/run", body={"dry_run": True})
        self.assertEqual(status2, 409)
        self.assertEqual(dup.get("status"), "already_running")

        # Let the tick finish and collect the SSE lifecycle off the hub.
        gate.set()
        events = self._drain_until(q, "janitor_run", timeout_s=5.0)
        names = [name for name, _payload in events]
        self.assertIn("janitor_started", names)
        self.assertIn("janitor_run", names)
        self.assertLess(names.index("janitor_started"), names.index("janitor_run"))
        started = dict(events[names.index("janitor_started")][1])
        run_evt = dict(events[names.index("janitor_run")][1])
        self.assertEqual(started.get("run_id"), run_id)
        self.assertIs(started.get("dry_run"), True)
        self.assertEqual(started.get("status"), "running")
        self.assertTrue(str(started.get("ts") or ""), "janitor_started must carry a ts")
        self.assertEqual(run_evt.get("run_id"), run_id)
        self.assertIs(run_evt.get("ok"), True)
        self.assertTrue(list_calls, "the tick must call the list_sessions adapter")

        status, st = self._req(self.base_url, "GET", "/api/janitor/status")
        self.assertEqual(status, 200)
        self.assertIs(st.get("running"), False)

    # -- 6. Janitor sync opt-in backward compatibility --------------------------

    def test_janitor_run_sync_opt_in_backward_compatibility(self):
        def fast_list_sessions():
            return []

        self._install_janitor(fast_list_sessions)

        status, res = self._req(
            self.base_url, "POST", "/api/janitor/run?sync=1", body={"dry_run": True}
        )
        self.assertEqual(status, 200, "sync opt-in must answer 200 with the finished tick")
        self.assertIn("summary", res)
        self.assertIn("actions", res)
        self.assertIn("budget", res)

        status, res = self._req(
            self.base_url, "POST", "/api/janitor/run", body={"dry_run": True, "sync": True}
        )
        self.assertEqual(status, 200, 'body {"sync": true} must answer 200 with the finished tick')
        self.assertIn("summary", res)
        self.assertIn("actions", res)
        self.assertIn("budget", res)

@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestAsyncCronAndJanitorPlaywrightDarkAndLight(_HermeticE2EServerMixin, unittest.TestCase):
    """Dark + light Chromium verification of the wp-fat.4 async Cron/Janitor UX."""

    def test_dark_theme_async_cron_and_janitor_ux(self):
        self._run_theme_suite("dark")

    def test_light_theme_async_cron_and_janitor_ux(self):
        self._run_theme_suite("light")

    def _run_theme_suite(self, theme):
        page_errors = []
        console_errors = []
        run_posts = {"count": 0}
        create_posts = {"count": 0}
        janitor_posts = {"count": 0}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            try:
                if theme == "light":
                    context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                context.add_init_script(_SSE_CAPTURE_INIT_SCRIPT)
                page = context.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                def _on_console(msg):
                    if msg.type == "error" and "Failed to load resource" not in msg.text:
                        console_errors.append(msg.text)

                page.on("console", _on_console)

                def _route_schedules(route):
                    req = route.request
                    if req.method == "GET":
                        route.fulfill(
                            status=200,
                            headers=_JSON_HEADERS,
                            body=json.dumps({"schedules": [dict(_SCHED_FAT4)], "presets": []}),
                        )
                        return
                    if req.method == "POST":
                        create_posts["count"] += 1
                        # A slow create makes the double-click window realistic.
                        page.wait_for_timeout(250)
                        route.fulfill(
                            status=201,
                            headers=_JSON_HEADERS,
                            body=json.dumps({
                                "ok": True,
                                "schedule": {"id": "sched-created-1", "name": "Double Click Guard"},
                            }),
                        )
                        return
                    route.fulfill(
                        status=405, headers=_JSON_HEADERS, body=json.dumps({"error": "method not allowed"})
                    )

                def _route_schedule_run(route):
                    run_posts["count"] += 1
                    route.fulfill(
                        status=202,
                        headers=_JSON_HEADERS,
                        body=json.dumps({
                            "ok": True,
                            "schedule_id": "sched-fat4-1",
                            "run_id": "run-fat4-1",
                            "status": "running",
                        }),
                    )

                def _route_janitor_run(route):
                    janitor_posts["count"] += 1
                    route.fulfill(
                        status=202,
                        headers=_JSON_HEADERS,
                        body=json.dumps({
                            "ok": True,
                            "run_id": "janitor-fat4-1",
                            "status": "running",
                            "dry_run": True,
                        }),
                    )

                # Intercept the SSE stream cleanly so shutdown never hangs.
                page.route(
                    "**/api/events",
                    lambda route: route.fulfill(
                        status=200,
                        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
                        body=": connected\n\n",
                    ),
                )
                page.route("**/api/schedules", _route_schedules)
                page.route("**/api/schedules/*/run", _route_schedule_run)
                page.route("**/api/janitor/run", _route_janitor_run)

                page.goto(self.base_url, wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => Boolean(window.WolfeDenAsyncUX && window._wolfedenPollDiag)", timeout=15000
                )
                page.wait_for_function("() => Boolean(window.__lastEventsSource)", timeout=15000)

                # wp-06a.22: Power User expands the Agent Ops nav group, and the
                # "Scheduled tasks" disclosure must be open before the schedule
                # card's Run Now button is visible.
                page.evaluate(
                    """() => {
                        if (!window.WolfeDenUiMode) return;
                        window.WolfeDenUiMode.setUiMode('power');
                        window.WolfeDenUiMode.setSchedTasksOpen(true);
                    }"""
                )

                def _wait_until(predicate, timeout_s=5.0):
                    end = time.monotonic() + timeout_s
                    while time.monotonic() < end:
                        if predicate():
                            return True
                        page.wait_for_timeout(25)
                    return bool(predicate())

                # Navigate: Command page -> Cron (schedules) sub-view.
                page.click('#navTabs [data-view="command"]')
                page.click('#commandSidebar [data-view="schedules"]')
                page.wait_for_selector("#schedulesView.open", state="visible", timeout=10000)
                run_btn_sel = '[data-sched-id="sched-fat4-1"] .sched-run-btn'
                page.wait_for_selector(run_btn_sel, state="visible", timeout=10000)

                # -- Run Now: synchronous spinner paint, one POST, SSE clears it.
                page.click(run_btn_sel)
                busy = page.evaluate(
                    """(sel) => {
                        const btn = document.querySelector(sel);
                        if (!btn) return null;
                        return {
                            disabled: btn.disabled === true,
                            ariaBusy: btn.getAttribute("aria-busy") === "true",
                            spinner: Boolean(btn.querySelector(".async-btn-spinner")),
                            pill: Boolean(document.querySelector('[data-sched-id="sched-fat4-1"] .sched-running-pill')),
                        };
                    }""",
                    run_btn_sel,
                )
                self.assertIsNotNone(busy, "run button vanished after click")
                self.assertTrue(busy["disabled"], busy)
                self.assertTrue(busy["ariaBusy"], busy)
                self.assertTrue(busy["spinner"], busy)
                self.assertTrue(busy["pill"], busy)

                # A rapid second click must not fire a second POST.
                page.evaluate(
                    """(sel) => { const b = document.querySelector(sel); if (b) b.click(); }""",
                    run_btn_sel,
                )
                self.assertTrue(
                    _wait_until(lambda: run_posts["count"] >= 1), "the run POST never reached the route"
                )
                self.assertEqual(run_posts["count"], 1)

                page.wait_for_timeout(150)
                still_busy = page.evaluate(
                    """() => {
                        const btn = document.querySelector('[data-sched-id="sched-fat4-1"] .sched-run-btn');
                        return {
                            disabled: Boolean(btn && btn.disabled === true),
                            inFlight: Boolean(window._inFlightScheduleIds
                                && window._inFlightScheduleIds.has("sched-fat4-1")),
                        };
                    }"""
                )
                self.assertTrue(still_busy["disabled"], still_busy)
                self.assertTrue(still_busy["inFlight"], still_busy)

                # The SSE schedule_run event drives the button back.
                page.evaluate(
                    """() => {
                        const es = window.__lastEventsSource;
                        if (!es) throw new Error("no captured EventSource");
                        es.dispatchEvent(new MessageEvent("schedule_run", {
                            data: JSON.stringify({
                                schedule_id: "sched-fat4-1",
                                run_id: "run-fat4-1",
                                status: "ok",
                                run: {status: "ok", summary: "Completed cleanly", finished_at: "2026-12-21T10:00:00Z"},
                            }),
                        }));
                    }"""
                )
                page.wait_for_function(
                    """() => {
                        const btn = document.querySelector('[data-sched-id="sched-fat4-1"] .sched-run-btn');
                        return Boolean(btn)
                            && btn.disabled === false
                            && !btn.querySelector(".async-btn-spinner")
                            && !(window._inFlightScheduleIds
                                && window._inFlightScheduleIds.has("sched-fat4-1"));
                    }""",
                    timeout=5000,
                )
                self.assertEqual(run_posts["count"], 1)

                # -- Save: a triple click creates exactly one schedule.
                page.click("#toggleNewScheduleBtn")

                def _form_visible():
                    return page.evaluate(
                        """() => {
                            const el = document.getElementById("schedName");
                            if (!el) return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0
                                && window.getComputedStyle(el).visibility !== "hidden";
                        }"""
                    )

                if not _form_visible():
                    page.click("#toggleNewScheduleBtn")
                self.assertTrue(_form_visible(), "the new-schedule form never became visible")
                page.fill("#schedName", "Double Click Guard")
                page.fill("#schedCron", "*/15 * * * *")
                page.fill("#schedPrompt", "Create me exactly once")

                page.evaluate(
                    """() => {
                        const btn = document.getElementById("saveScheduleBtn");
                        btn.click();
                        btn.click();
                        btn.click();
                    }"""
                )
                save_busy = page.evaluate(
                    """() => {
                        const btn = document.getElementById("saveScheduleBtn");
                        return {
                            disabled: btn.disabled === true,
                            ariaBusy: btn.getAttribute("aria-busy") === "true",
                        };
                    }"""
                )
                self.assertTrue(save_busy["disabled"], save_busy)
                self.assertTrue(save_busy["ariaBusy"], save_busy)

                # Once the (delayed) POST settles the button unlocks; the count
                # is definitive only after the response has been handled.
                page.wait_for_function(
                    """() => {
                        const btn = document.getElementById("saveScheduleBtn");
                        return Boolean(btn) && btn.disabled === false;
                    }""",
                    timeout=5000,
                )
                self.assertEqual(create_posts["count"], 1, "triple-click Save fired more than one POST")

                # -- Janitor Dry Run: the pair locks, one POST, SSE unlocks + previews.
                page.click("#janitorDryRunBtn")
                jbusy = page.evaluate(
                    """() => {
                        const dry = document.getElementById("janitorDryRunBtn");
                        const live = document.getElementById("janitorRunNowBtn");
                        return {
                            dryDisabled: Boolean(dry && dry.disabled === true),
                            liveDisabled: Boolean(live && live.disabled === true),
                            dryAria: Boolean(dry && dry.getAttribute("aria-busy") === "true"),
                            drySpinner: Boolean(dry && dry.querySelector(".async-btn-spinner")),
                        };
                    }"""
                )
                self.assertTrue(jbusy["dryDisabled"], jbusy)
                self.assertTrue(jbusy["liveDisabled"], jbusy)
                self.assertTrue(jbusy["dryAria"], jbusy)
                self.assertTrue(jbusy["drySpinner"], jbusy)

                page.evaluate(
                    """() => { const b = document.getElementById("janitorDryRunBtn"); if (b) b.click(); }"""
                )
                self.assertTrue(
                    _wait_until(lambda: janitor_posts["count"] >= 1),
                    "the janitor run POST never reached the route",
                )
                self.assertEqual(janitor_posts["count"], 1)

                page.wait_for_timeout(150)
                j_after_202 = page.evaluate(
                    """() => ({
                        dryDisabled: Boolean(document.getElementById("janitorDryRunBtn").disabled === true),
                        liveDisabled: Boolean(document.getElementById("janitorRunNowBtn").disabled === true),
                    })"""
                )
                self.assertTrue(j_after_202["dryDisabled"], j_after_202)
                self.assertTrue(j_after_202["liveDisabled"], j_after_202)

                page.evaluate(
                    """() => {
                        const es = window.__lastEventsSource;
                        if (!es) throw new Error("no captured EventSource");
                        es.dispatchEvent(new MessageEvent("janitor_run", {
                            data: JSON.stringify({
                                run_id: "janitor-fat4-1",
                                ok: true,
                                dry_run: true,
                                summary: {actions: 2, skipped: 1},
                                actions: [],
                            }),
                        }));
                    }"""
                )
                page.wait_for_function(
                    """() => {
                        const dry = document.getElementById("janitorDryRunBtn");
                        const live = document.getElementById("janitorRunNowBtn");
                        const box = document.getElementById("janitorPreviewBox");
                        return Boolean(dry && live && box
                            && dry.disabled === false && live.disabled === false
                            && box.style.display !== "none"
                            && (box.textContent || "").includes("2 action(s), 1 skipped"));
                    }""",
                    timeout=5000,
                )
                self.assertEqual(janitor_posts["count"], 1)

                # -- Zero page errors and zero unexpected console errors.
                self.assertEqual(page_errors, [], f"page errors in {theme} theme: {page_errors}")
                self.assertEqual(
                    console_errors, [], f"console errors in {theme} theme: {console_errors}"
                )
            finally:
                context.close()
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)