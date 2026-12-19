"""Hermetic tests for Queue #6: WolfeDen Perf, /api/health, & Sidebar Reconnect Resilience.

Verifies:
1. GET /api/health returns 200 {"ok": true} with zero _list_sessions() / disk scans
   (both normal and DEMO_MODE, and without auth).
2. _get_ui_config() invokes _list_sessions() at most once (eliminating the former
   4x redundant scan across recent_cwds, enrich_projects, workload_guard, den_lead).
3. _list_sessions() short TTL cache hits within TTL, returns defensive copies,
   and invalidates immediately on launches, meta updates, config/archive writes,
   and approval changes.
4. launch-wolfeden.ps1 probes /api/health (with 404 fallback).
5. Playwright UI E2E: sidebar reconnect banner appears when /api/sessions or
   /api/config fails, preserves last-known sidebar threads without blanking them,
   and auto-clears on retry/recovery.
"""

import http.client
import json
import os
import pathlib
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

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None


class _HermeticPerfHealthMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self.config_path.write_text(
            json.dumps({
                "default_cwd": str(self.repo_dir),
                "warm_sessions_enabled": False,
                "archived_ids": [],
                "pinned_ids": [],
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        self.alphas_path.write_text(
            json.dumps({"alphas": [{"handle": "sara", "name": "Sara", "model": "claude-opus"}]}, indent=2) + "\n",
            encoding="utf-8",
        )

        self._saved = {
            "PROJECTS_PATH": _projects.PROJECTS_PATH,
            "PROJECTS_DIR": _projects.PROJECTS_DIR,
            "DEN_LEAD_PATH": _projects.DEN_LEAD_PATH,
            "BRIDGE_LOG_PATH": _bridge.BRIDGE_LOG_PATH,
            "RUNTIME_TOKENS_PATH": _server.RUNTIME_TOKENS_PATH,
            "WOLFEDEN_CONFIG_PATH": _server.WOLFEDEN_CONFIG_PATH,
            "RUNS_DIR": _server.RUNS_DIR,
            "ALPHAS_PATH": _council.ALPHAS_PATH,
            "PROFILES_PATH": _providers.PROFILES_PATH,
            "DEMO_MODE": _server.DEMO_MODE,
            "_SESSIONS_CACHE_TTL_SECONDS": _server._SESSIONS_CACHE_TTL_SECONDS,
        }
        _projects.PROJECTS_PATH = self.projects_path
        _projects.PROJECTS_DIR = self.projects_dir
        _projects.DEN_LEAD_PATH = self.den_lead_path
        _bridge.BRIDGE_LOG_PATH = self.bridge_log_path
        _server.RUNTIME_TOKENS_PATH = self.tokens_path
        _server.WOLFEDEN_CONFIG_PATH = self.config_path
        _server.RUNS_DIR = self.runs_dir
        _council.ALPHAS_PATH = self.alphas_path
        _providers.PROFILES_PATH = self.profiles_path
        _server.DEMO_MODE = False
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

        self._patches = [
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
        ]
        for p in self._patches:
            p.start()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)
        for p in reversed(self._patches):
            p.stop()
        for k, v in self._saved.items():
            if k in ("PROJECTS_PATH", "PROJECTS_DIR", "DEN_LEAD_PATH"):
                setattr(_projects, k, v)
            elif k == "BRIDGE_LOG_PATH":
                _bridge.BRIDGE_LOG_PATH = v
            elif k == "ALPHAS_PATH":
                _council.ALPHAS_PATH = v
            elif k == "PROFILES_PATH":
                _providers.PROFILES_PATH = v
            else:
                setattr(_server, k, v)
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        self._tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        conn.close()
        return resp.status, (json.loads(data) if data else {})

    def _seed_harness(self, run_id, *, label="Worker", status="done"):
        meta = {
            "run_id": run_id,
            "label": label,
            "role": "beta",
            "model": "deepseek",
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "status": status,
            "started_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T00:01:00Z",
            "finished_at": "2026-12-19T00:01:00Z",
        }
        (self.runs_dir / f"{run_id}.meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        (self.runs_dir / f"{run_id}.events.jsonl").write_text(
            json.dumps({"type": "user", "text": "hi", "timestamp": "2026-12-19T00:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        return f"harness:{run_id}"


class TestHealthAndSessionPerf(_HermeticPerfHealthMixin, unittest.TestCase):
    def test_api_health_zero_io_and_no_session_scan(self):
        with mock.patch.object(_server, "_list_sessions", side_effect=AssertionError("must not scan sessions")):
            with mock.patch.object(_server, "_read_wolfeden_config", side_effect=AssertionError("must not read config")):
                t0 = time.perf_counter()
                st, body = self._req("GET", "/api/health")
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(st, 200)
        self.assertEqual(body, {"ok": True})
        self.assertLess(elapsed_ms, 500.0)

        # Also works in DEMO_MODE with zero session scans.
        _server.DEMO_MODE = True
        try:
            with mock.patch.object(_server, "_list_sessions", side_effect=AssertionError("must not scan")):
                st_d, body_d = self._req("GET", "/api/health")
            self.assertEqual(st_d, 200)
            self.assertEqual(body_d, {"ok": True})
        finally:
            _server.DEMO_MODE = False

    def test_get_ui_config_scans_sessions_at_most_once(self):
        tid = self._seed_harness("cfg-once-1", label="Alpha One")
        _projects.create_project({"name": "WolfePack", "root_cwd": str(self.repo_dir)})
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": tid})
        _server._invalidate_sessions_cache()

        orig_list = _server._list_sessions
        calls = []

        def _counting_list(*args, **kwargs):
            calls.append(1)
            return orig_list(*args, **kwargs)

        with mock.patch.object(_server, "_list_sessions", side_effect=_counting_list):
            cfg = _server._get_ui_config()

        self.assertEqual(len(calls), 1, f"_get_ui_config() called _list_sessions() {len(calls)} times (expected 1)")
        self.assertIn("projects", cfg)
        self.assertIn("workload_guard", cfg)
        self.assertIn("den_lead", cfg)
        self.assertEqual(cfg["den_lead"]["seat_status"], "idle")

    def test_list_sessions_ttl_cache_hits_and_invalidates_on_mutations(self):
        self._seed_harness("ttl-run-1", label="Cached Beta")
        _server._SESSIONS_CACHE_TTL_SECONDS = 5.0
        _server._invalidate_sessions_cache()

        orig_uncached = _server._list_sessions_uncached
        scan_count = {"n": 0}

        def _spy_uncached():
            scan_count["n"] += 1
            return orig_uncached()

        with mock.patch.object(_server, "_list_sessions_uncached", side_effect=_spy_uncached):
            first = _server._list_sessions()
            second = _server._list_sessions()
            self.assertEqual(scan_count["n"], 1, "Second call inside TTL must hit cache")
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)

            # Mutating returned dict must not corrupt the cached entry.
            first[0]["label"] = "MUTATED"
            third = _server._list_sessions()
            self.assertEqual(third[0]["label"], "Cached Beta")
            self.assertEqual(scan_count["n"], 1)

            # Mutation via _update_harness_meta_atomic invalidates cache immediately.
            mp = self.runs_dir / "ttl-run-1.meta.json"
            _server._update_harness_meta_atomic(mp, {"label": "Updated Beta"}, run_id="ttl-run-1")
            fourth = _server._list_sessions()
            self.assertEqual(scan_count["n"], 2, "Meta update must invalidate cache")
            self.assertEqual(fourth[0]["label"], "Updated Beta")

            # Mutation via _write_wolfeden_config (e.g. archive/pin/title) invalidates immediately.
            _server._write_wolfeden_config({"custom_titles": {"harness:ttl-run-1": "Renamed Beta"}})
            fifth = _server._list_sessions()
            self.assertEqual(scan_count["n"], 3, "Config write must invalidate cache")
            self.assertEqual(fifth[0]["display_title"], "Renamed Beta")

            # Mutation via _record_launch_event invalidates immediately.
            _server._record_launch_event()
            _server._list_sessions()
            self.assertEqual(scan_count["n"], 4, "Launch event must invalidate cache")

            # Approval change invalidates immediately via _APPROVALS.version.
            _server._APPROVALS.add("harness:ttl-run-1", "req-ttl-1", {"request_id": "req-ttl-1", "tool_name": "Bash"})
            try:
                sixth = _server._list_sessions()
                self.assertEqual(scan_count["n"], 5, "Approval change must invalidate cache")
                self.assertEqual(sixth[0]["pending_approval_count"], 1)
            finally:
                _server._APPROVALS.clear_session("harness:ttl-run-1")

    def test_launch_script_probes_api_health(self):
        ps1 = (WOLFEDEN_DIR / "launch-wolfeden.ps1").read_text(encoding="utf-8")
        self.assertIn("/api/health", ps1)
        self.assertIn("/api/config", ps1)


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestSidebarReconnectPlaywrightE2E(_HermeticPerfHealthMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._seed_harness("e2e-keep-1", label="Persistent Thread One")
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(headless=True)
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 860})
        self.page = self.context.new_page()
        self.page_errors = []
        self.page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))

    def tearDown(self):
        try:
            self.context.close()
            self.browser.close()
            self.pw.stop()
        finally:
            super().tearDown()

    def test_reconnect_banner_preserves_sidebar_and_clears_on_recovery(self):
        self.page.goto(f"http://127.0.0.1:{self.port}/", wait_until="domcontentloaded")
        self.page.wait_for_selector("#sessionList .session-item", state="visible", timeout=10000)
        self.assertIn("Persistent Thread One", self.page.locator("#sessionList").inner_text())
        self.assertFalse(self.page.locator("#sidebarReconnectBanner").is_visible())

        # Simulate transient server outage on /api/sessions and /api/config.
        fail_mode = {"on": True}

        def _intercept(route):
            if fail_mode["on"]:
                route.abort("failed")
            else:
                route.continue_()

        self.page.route("**/api/sessions", _intercept)
        self.page.route("**/api/config", _intercept)

        # Wait for the next poll cycle (or trigger retry) to hit the simulated failure.
        self.page.evaluate("() => window.fetch('/api/sessions').catch(() => {})")
        self.page.wait_for_selector("#sidebarReconnectBanner.show", state="visible", timeout=12000)

        # Banner is visible AND existing sidebar items are preserved (never blanked!).
        self.assertIn("Reconnecting to WolfeDen", self.page.locator("#sidebarReconnectText").inner_text())
        self.assertIn("Persistent Thread One", self.page.locator("#sessionList").inner_text())

        # Restore server reachability and click Retry -> banner clears cleanly.
        fail_mode["on"] = False
        self.page.click("#sidebarReconnectRetryBtn")
        self.page.wait_for_selector("#sidebarReconnectBanner.show", state="detached", timeout=10000)
        self.assertIn("Persistent Thread One", self.page.locator("#sessionList").inner_text())
        self.assertEqual(self.page_errors, [], f"Unexpected page errors: {self.page_errors}")


if __name__ == "__main__":
    unittest.main()
