"""End-to-end smoke + cold-start perf tests for WolfeDen (wp-atk).

Two suites:

* ``TestWolfedenPlaywrightE2ESmoke`` drives the real UI in headless Chromium
  (a dark pass and a light pass) across every view, the fleet What-If drawer
  (simulate -> adjust policy -> apply-with-reason -> success), the Usage view
  entry point, the ``/about`` theme toggle, and the What-If error/retry UX
  against routed 404/500 failures. Asserts zero page errors, zero console
  errors and zero HTTP >= 400 responses in both theme passes.

* ``TestLargeJsonlColdStartPerf`` generates 12 terminal runs with 3.5 MB
  ``.events.jsonl`` files (~42 MB total) and asserts the fleet endpoints stay
  inside their cold-start budgets, that the usage index file is written, and
  that a second cold request served from the on-disk index stays fast.

Everything runs against a hermetic temp-dir server (no live ``~/.claude``
state) via ``_HermeticE2EServerMixin``.
"""

import contextlib
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, reset_server_caches

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import janitor as _janitor  # noqa: E402
import providers as _providers  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


SYNTHETIC_BEADS = [
    {"id": "smoke-epic-1", "title": "Smoke Epic", "issue_type": "epic", "status": "open", "priority": 2},
    {"id": "smoke-1", "title": "Smoke Task 1", "issue_type": "task", "status": "open", "priority": 2, "parent": "smoke-epic-1"},
    {"id": "smoke-2", "title": "Smoke Task 2", "issue_type": "task", "status": "in_progress", "priority": 1, "parent": "smoke-epic-1"},
]

LARGE_RUNS_PER_SET = 6
LARGE_RUN_TARGET_BYTES = 3_500_000  # ~3.5 MB of events per run, ~42 MB total

LIGHT_THEME_INIT_SCRIPT = (
    "document.addEventListener('DOMContentLoaded', () => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "});"
)

LIGHT_THEME_EVALUATE = (
    "() => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "}"
)


def _fake_list_beads(self_cli, *args, **kwargs):
    return {"ok": True, "beads": list(SYNTHETIC_BEADS)}


class _HermeticE2EServerMixin:
    """Boots a fully hermetic WolfeDen server on an ephemeral port.

    ``setUp`` seeds a temp-dir fixture tree (config, alphas, profiles,
    projects, one done beta run), patches every module path/cache/env knob to
    that tree, clears all in-memory caches, then starts ``WolfeDenServer`` in
    a daemon thread. Teardown is guaranteed via ``addCleanup`` (LIFO):
    server stop -> patch/env restore -> temp dir cleanup.
    """

    # Plain caches that are safe to .clear() (no structural keys the server
    # reads back; the server itself .clear()s the disk-index mirrors).
    _MEMORY_CACHE_NAMES = (
        "_HARNESS_ENTRY_CACHE",
        "_harness_usage_cache",
        "_harness_usage_inc_cache",
        "_harness_context_cache",
        "_harness_actual_model_cache",
        "_harness_snippet_cache",
        "_harness_last_result_cache",
        "_scan_cache",
        "_HARNESS_DISK_INDEX_MEM",
        "_HARNESS_DISK_INDEX_DIRTY",
    )
    # Structured {"ts": 0.0, ...} caches: server code indexes ["ts"] directly,
    # so wiping the dict breaks every request with KeyError('ts'). Invalidate
    # them by age instead (reset_server_caches() does the same via hooks).
    _STRUCTURED_CACHE_NAMES = ("_PROVIDERS_CACHE", "_SPEND_GUARD_CACHE", "_BASALT_ONLINE_CACHE")
    _SERVICE_ATTR_NAMES = ("_FLEET_PLANNER_SERVICE", "_JANITOR_SERVICE", "_CRON_SCHEDULER")

    def setUp(self):
        self._setup_hermetic_server()

    # -- fixture seeding ---------------------------------------------------

    def _write_json(self, path, payload):
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _write_jsonl(self, path, records):
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            for record in records:
                fh.write(json.dumps(record) + "\n")

    def _seed_fixtures(self):
        self._write_json(self.config_path, {"warm_sessions_enabled": True})
        self._write_json(
            self.alphas_path,
            {
                "alphas": [
                    {
                        "handle": "sara",
                        "name": "Sara",
                        "gender": "she/her",
                        "traits": [],
                        "model": "claude-opus",
                    }
                ]
            },
        )
        self._write_json(
            self.profiles_path,
            {
                "profiles": [
                    {"id": "neon", "name": "Neon Pack", "slots": {}},
                    {"id": "claude", "name": "Claude Pack", "slots": {}},
                ]
            },
        )
        self._write_json(
            self.projects_path,
            {
                "projects": [
                    {
                        "id": "proj_smoke",
                        "slug": "smoke",
                        "name": "Smoke Repo",
                        "cwd": str(self.repo_dir),
                        "lead_alpha_handle": "sara",
                        "status": "active",
                    }
                ],
                "active_project_id": "proj_smoke",
            },
        )
        # One small done beta run so the Chat sidebar has an entry.
        run_id = "smoke-beta-1"
        self._write_json(
            self.runs_dir / f"{run_id}.meta.json",
            {
                "session_id": run_id,
                "agent_title": "Smoke Beta 1",
                "role": "beta",
                "status": "done",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.repo_dir),
                "started_at": "2026-12-20T09:00:00Z",
                "ended_at": "2026-12-20T09:05:00Z",
                "usage": {"usage": {"input_tokens": 1200, "output_tokens": 340}},
                "actual_model": "qwen4-35b-a3b",
            },
        )
        self._write_jsonl(
            self.runs_dir / f"{run_id}.events.jsonl",
            [
                {"type": "system", "subtype": "init", "session_id": run_id},
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Smoke beta wrapped up."}],
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "usage": {"input_tokens": 1200, "output_tokens": 340},
                },
            ],
        )

    # -- patching -------------------------------------------------------------

    def _patch(self, obj, name, value):
        """Patch ``obj.name = value`` with a guaranteed restore."""
        if not hasattr(obj, name):
            raise AssertionError(f"expected attribute {getattr(obj, '__name__', obj)}.{name} is missing")
        old = getattr(obj, name)
        self._stack.callback(lambda: setattr(obj, name, old))
        setattr(obj, name, value)

    def _patch_modules(self):
        p = self._patch
        p(_projects, "PROJECTS_PATH", self.projects_path)
        p(_projects, "PROJECTS_DIR", self.projects_dir)
        p(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path)
        p(_server, "RUNTIME_TOKENS_PATH", self.runtime_tokens_path)
        p(_server, "RUNS_DIR", self.runs_dir)
        p(_server, "EXTRA_RUNS_DIRS", [])
        p(_server, "PROJECTS_DIR", self.projects_dir)
        p(_server, "WOLFEDEN_CONFIG_PATH", self.config_path)
        p(_server, "WOLFEDEN_TASKS_PATH", self.tasks_path)
        p(_server, "CLAUDE_CREDENTIALS_PATH", self.credentials_path)
        p(_council, "ALPHAS_PATH", self.alphas_path)
        p(_council, "COUNCILS_PATH", self.councils_path)
        p(_providers, "PROFILES_PATH", self.profiles_path)
        p(_fleet_planner, "DEFAULT_FLEET_POLICY_PATH", self.fleet_policy_path)
        p(_fleet_planner, "DEFAULT_FLEET_AUDIT_PATH", self.fleet_audit_path)
        p(_janitor, "DEFAULT_JANITOR_CONFIG_PATH", self.janitor_config_path)
        p(_janitor, "DEFAULT_JANITOR_AUDIT_PATH", self.janitor_audit_path)
        p(_scheduler, "DEFAULT_SCHEDULES_PATH", self.schedules_path)
        p(_scheduler, "default_schedules_path", lambda: self.schedules_path)
        p(_server, "DEMO_MODE", False)
        p(_server, "_list_claude_sessions", lambda *a, **kw: [])
        if not hasattr(_server, "_agy_store"):
            raise AssertionError("expected _server._agy_store is missing")
        p(_server._agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
        p(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
        p(
            _server,
            "_fetch_claude_code_quota",
            lambda *a, **kw: {"live_available": False, "source": "test_stub"},
        )
        p(
            _server,
            "_fetch_antigravity_quota",
            lambda *a, **kw: {"provider": "antigravity", "live_available": False, "source": "test_stub"},
        )
        p(
            _server,
            "_fetch_codex_quota",
            lambda *a, **kw: {"provider": "codex", "live_available": False, "source": "test_stub"},
        )
        p(_server, "_is_basalt_online_for_fleet", lambda *a, **kw: True)
        p(_server, "_list_beads_for_fleet", lambda *a, **kw: list(SYNTHETIC_BEADS))
        p(
            _server,
            "_get_providers_cached",
            lambda refresh=False, **kw: {
                "providers": {
                    "claude": {"id": "claude", "available": True},
                    "local-basalt": {"id": "local-basalt", "available": True},
                },
                "models": [],
            },
        )
        p(_beads_store.BeadsClient, "list_beads", _fake_list_beads)

        env_overrides = {
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
            "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.runtime_tokens_path),
            "WOLFEPACK_FLEET_POLICY_FILE": str(self.fleet_policy_path),
            "WOLFEPACK_FLEET_AUDIT_FILE": str(self.fleet_audit_path),
            "WOLFEPACK_JANITOR_CONFIG_FILE": str(self.janitor_config_path),
            "WOLFEPACK_JANITOR_AUDIT_FILE": str(self.janitor_audit_path),
            "WOLFEPACK_SCHEDULES_FILE": str(self.schedules_path),
            "WOLFEPACK_SCALING_TELEMETRY_FILE": str(self.root / "scaling-telemetry.jsonl"),
            "WOLFEPACK_BEADS_SAVED_VIEWS_FILE": str(self.root / "beads-saved-views.json"),
        }
        for key, value in env_overrides.items():
            old = os.environ.get(key)

            def _restore(key=key, old=old):
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

            self._stack.callback(_restore)
            os.environ[key] = value

    # -- caches ---------------------------------------------------------------

    def _clear_all_caches(self):
        """Wipe every in-memory cache/service so the next request is cold."""
        reset_server_caches()
        for name in self._MEMORY_CACHE_NAMES:
            if not hasattr(_server, name):
                continue
            val = getattr(_server, name)
            if hasattr(val, "clear"):
                val.clear()
            elif isinstance(val, (dict, list, set, tuple)):
                try:
                    setattr(_server, name, type(val)())
                except Exception:
                    pass
        for name in self._STRUCTURED_CACHE_NAMES:
            val = getattr(_server, name, None)
            if isinstance(val, dict) and "ts" in val:
                val["ts"] = 0.0
        for mod in (_server, _scheduler):
            for name in self._SERVICE_ATTR_NAMES:
                if hasattr(mod, name):
                    setattr(mod, name, None)
        reset_cooldown = getattr(_bridge, "reset_cooldown_cache", None)
        if callable(reset_cooldown):
            reset_cooldown()

    # -- server lifecycle -------------------------------------------------------

    def _start_server(self):
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._server_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._server_thread.start()

    def _stop_server(self):
        try:
            self._httpd.shutdown()
        finally:
            self._httpd.server_close()
        self._server_thread.join(timeout=5)

    # -- orchestration -----------------------------------------------------------

    def _setup_hermetic_server(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.projects_dir = self.root / "projects"
        self.claude_projects_dir = self.root / "claude-projects"
        self.repo_dir = self.root / "repo_smoke"
        for directory in (self.runs_dir, self.projects_dir, self.claude_projects_dir, self.repo_dir):
            directory.mkdir(parents=True, exist_ok=True)

        # Fixture file names mirror the live layout under the sandbox root.
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.projects_path = self.root / "wolfeden-projects.json"
        self.councils_path = self.root / "wolfeden-councils.json"
        self.bridge_log_path = self.root / "bridge.log"
        self.runtime_tokens_path = self.root / "runtime-tokens.json"
        self.tasks_path = self.root / "wolfeden-tasks.json"
        self.credentials_path = self.root / "claude-credentials.json"
        self.fleet_policy_path = self.root / "wolfeden-fleet-policy.json"
        self.fleet_audit_path = self.root / "wolfeden-fleet-audit.jsonl"
        self.janitor_config_path = self.root / "wolfeden-janitor-config.json"
        self.janitor_audit_path = self.root / "wolfeden-janitor-audit.jsonl"
        self.schedules_path = self.root / "wolfeden-schedules.json"

        # addCleanup runs LIFO: stop server -> restore patches/env -> remove temp dir.
        self.addCleanup(self._tmp.cleanup)
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)

        self._seed_fixtures()
        self._patch_modules()
        self._clear_all_caches()
        self._start_server()
        self.addCleanup(self._stop_server)

    # -- plain HTTP helpers (perf suite) ------------------------------------------

    def _http_request(self, method, path, payload=None, timeout=120):
        url = self.base_url + path
        data = None
        headers = {}
        if method.upper() in ("POST", "PATCH", "PUT", "DELETE"):
            headers[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        start = time.perf_counter()
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            body = json.loads(response.read().decode("utf-8"))
        elapsed = time.perf_counter() - start
        return elapsed, status, body


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestWolfedenPlaywrightE2ESmoke(_HermeticE2EServerMixin, unittest.TestCase):
    """Drives every view + the What-If drawer in headless Chromium, dark then light."""

    def _open_page(self, browser, theme):
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        if theme == "light":
            context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
        page = context.new_page()
        return context, page

    def _force_light_theme(self, page):
        if page.evaluate("() => !!document.body"):
            page.evaluate(LIGHT_THEME_EVALUATE)

    def _set_control_value(self, page, selector, value):
        """Set a select/range/number control and fire input+change events."""
        element = page.query_selector(selector)
        assert element is not None, f"missing control {selector}"
        tag = element.evaluate("el => el.tagName")
        if tag == "SELECT":
            page.select_option(selector, str(value))
        else:
            page.evaluate(
                """([sel, val]) => {
                    const el = document.querySelector(sel);
                    el.value = String(val);
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                [selector, value],
            )

    def _wait_drawer_closed(self, page):
        page.wait_for_function(
            "() => { const d = document.querySelector('#fleetWhatIfDrawer');"
            " return !!d && !d.classList.contains('open'); }",
            timeout=15000,
        )

    def _wait_staged_quote(self, page, quote_posts, mark, timeout_s):
        """Poll for a fleet quote response carrying the staged policy diff."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            for resp in quote_posts[mark:]:
                try:
                    if "target_beta_cap" in resp.text():
                        return True
                except Exception:
                    pass
            page.wait_for_timeout(100)
        return False

    def _smoke_theme(self, browser, theme):
        page_errors = []
        console_errors = []
        bad_http = []

        context, page = self._open_page(browser, theme)
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.on(
            "console",
            lambda msg: console_errors.append(f"{msg.type}: {msg.text}") if msg.type == "error" else None,
        )
        page.on(
            "response",
            lambda resp: bad_http.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
        )
        fleet_posts = []
        fleet_quote_posts = []

        def _track_fleet_post(resp):
            if "/api/fleet/" in resp.url and resp.request.method == "POST":
                fleet_posts.append(resp)
                if "/quote" in resp.url:
                    fleet_quote_posts.append(resp)

        page.on("response", _track_fleet_post)

        try:
            # 1) Chat view.
            page.goto(self.base_url + "/", wait_until="domcontentloaded")
            page.wait_for_selector("#sessionList", state="visible", timeout=20000)
            if theme == "light":
                self._force_light_theme(page)

            # wp-06a.22: #beadsFleetStrip (the What-If opener) is a Power-tier
            # control hidden under the Standard default; Power User keeps it
            # visible, and the Performance nav item stays expanded too.
            page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")

            # 2) Tasks view + full What-If drawer flow (simulate -> stage diff -> apply).
            page.click('#navTabs [data-view="command"]')
            page.click('#commandSidebar [data-view="tasks"]')
            page.wait_for_selector("#beadsFleetWhatIfBtn", state="visible", timeout=20000)
            page.click("#beadsFleetWhatIfBtn")
            page.wait_for_selector("#fleetWhatIfDrawer.open", timeout=20000)
            page.wait_for_function(
                "() => { const el = document.querySelector('#fleetWhatIfPass1Results');"
                " if (!el) return false;"
                " if (!el.querySelector('.fleet-kpi-compare-grid')) return false;"
                " return !el.textContent.includes('Simulating'); }",
                timeout=60000,
            )
            page.wait_for_function(
                "() => { const el = document.querySelector('#fleetWhatIfPass2Results');"
                " return !!el && el.textContent.includes('fleet_quote.v1'); }",
                timeout=60000,
            )
            # Stage a target_beta_cap policy diff: betas 3 -> 4, total pups -> 6.
            self._set_control_value(page, "#fleetSimBetas", "4")
            self._set_control_value(page, "#fleetSimTotalPups", "6")
            quote_mark = len(fleet_quote_posts)
            # The staged diff must reach a fresh quote before we apply, or the
            # server rejects the apply with 409 stale_quote_hash. Builds differ
            # on when the re-quote fires (debounced input vs apply start), so
            # wait generously at both points.
            staged_quote = self._wait_staged_quote(page, fleet_quote_posts, quote_mark, 8)
            page.wait_for_function(
                "() => { const b = document.querySelector('#fleetApplyStartBtn');"
                " if (!b) return false;"
                " return !b.disabled && !b.hasAttribute('disabled')"
                " && b.getAttribute('aria-disabled') !== 'true'"
                " && !b.classList.contains('disabled'); }",
                timeout=20000,
            )
            page.click("#fleetApplyStartBtn")
            page.wait_for_selector("#fleetApplyConfirmPanel", state="visible", timeout=20000)
            if not staged_quote:
                staged_quote = self._wait_staged_quote(page, fleet_quote_posts, quote_mark, 15)
            self.assertTrue(
                staged_quote,
                "no /api/fleet/quote response carrying the staged target_beta_cap "
                "diff arrived after staging the sliders",
            )
            # Let the page store/render the fresh quote hash so the confirm
            # POST cannot race it into a 409.
            page.wait_for_timeout(500)
            page.fill("#fleetApplyReasonInput", "E2E smoke apply")
            page.click("#fleetApplyConfirmBtn")
            page.wait_for_selector("#fleetApplySuccessBox", state="visible", timeout=60000)
            page.click("#fleetWhatIfCloseBtn")
            self._wait_drawer_closed(page)

            # 3) Performance view + Live Activity Tree + Scaling Telemetry SVG charts + What-If re-open.
            page.click('#navTabs [data-view="command"]')
            page.click('#commandSidebar [data-view="performance"]')
            page.wait_for_selector("#perfActivityTreeCard", state="visible", timeout=20000)
            page.wait_for_selector("#usageFleetBody", state="visible", timeout=20000)
            page.wait_for_selector(
                '#usageScalingCard #scalingChartTimeline svg[data-chart="timeline"]',
                state="visible",
                timeout=20000,
            )
            page.wait_for_selector(
                '#usageScalingCard #scalingChartConcurrency svg[data-chart="concurrency"][data-axis="basalt_slots"]',
                state="visible",
                timeout=20000,
            )
            page.click('#usageScalingCard [data-scaling-axis="total_fleet"]')
            page.wait_for_selector(
                '#usageScalingCard #scalingChartConcurrency svg[data-chart="concurrency"][data-axis="total_fleet"]',
                state="visible",
                timeout=20000,
            )
            page.click('#usageScalingCard [data-scaling-axis="basalt_slots"]')
            page.wait_for_selector(
                '#usageScalingCard #scalingChartConcurrency svg[data-chart="concurrency"][data-axis="basalt_slots"]',
                state="visible",
                timeout=20000,
            )
            page.click('[data-open-fleet-whatif="usage"]')
            page.wait_for_selector("#fleetWhatIfDrawer.open", timeout=20000)
            page.wait_for_selector(".fleet-kpi-compare-grid", state="visible", timeout=60000)
            page.click("#fleetWhatIfCloseBtn")
            self._wait_drawer_closed(page)

            # 4-6) Usage, Schedules, Memory, Projects, Settings: let background fetches settle.
            page.click('#navTabs [data-view="command"]')
            for view in ("usage", "schedules", "memory", "projects"):
                page.click(f'#commandSidebar [data-view="{view}"]')
                page.wait_for_timeout(300)
            page.click('#navTabs [data-view="settings"]')
            page.wait_for_timeout(300)

            # 7) /about page + theme toggle flips data-theme cleanly.
            page.goto(self.base_url + "/about", wait_until="domcontentloaded")
            page.wait_for_selector("h1", state="visible", timeout=20000)
            if theme == "light":
                self._force_light_theme(page)
            theme_before = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
            page.click("#aboutThemeToggle")
            page.wait_for_timeout(200)
            theme_after = page.evaluate("() => document.documentElement.getAttribute('data-theme')")
            self.assertNotEqual(
                theme_before,
                theme_after,
                f"/about #aboutThemeToggle did not flip data-theme ({theme_before!r} -> {theme_after!r})",
            )
        except Exception as exc:
            diag_lines = [f"[{theme}] step failed: {exc!r}"]
            diag_lines.append(f"page_errors={page_errors}")
            diag_lines.append(f"console_errors={console_errors}")
            diag_lines.append(f"bad_http={bad_http}")
            for resp in fleet_posts:
                try:
                    body = resp.text()[:400]
                except Exception as read_err:
                    body = f"<unreadable: {read_err}>"
                diag_lines.append(f"POST {resp.url} -> {resp.status} {body}")
            try:
                drawer_html = page.evaluate(
                    "() => { const d = document.querySelector('#fleetWhatIfDrawer');"
                    " return d ? d.innerHTML.slice(0, 2500) : '<no drawer element>'; }"
                )
            except Exception as eval_err:
                drawer_html = f"<unreadable: {eval_err}>"
            diag_lines.append(f"drawer html:\n{drawer_html}")
            raise AssertionError("\n".join(diag_lines)) from exc
        finally:
            context.close()

        self.assertEqual(page_errors, [], f"[{theme}] uncaught page errors: {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] console errors: {console_errors}")
        self.assertEqual(bad_http, [], f"[{theme}] HTTP >= 400 responses: {bad_http}")

    def test_all_views_and_whatif_dark_and_light_zero_errors(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                self._smoke_theme(browser, "dark")
                # Reset the fleet policy so changing #fleetSimBetas to 4 stages a
                # diff in the light pass too (the dark pass applied cap=4).
                if self.fleet_policy_path.exists():
                    self.fleet_policy_path.unlink()
                self._clear_all_caches()
                self._smoke_theme(browser, "light")
            finally:
                browser.close()

    def test_whatif_404_and_error_retry_ux(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context, page = self._open_page(browser, "dark")
                page.goto(self.base_url + "/", wait_until="domcontentloaded")
                # wp-06a.22: Power User keeps #beadsFleetStrip (the What-If
                # opener) visible under the Standard default.
                page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")
                page.click('#navTabs [data-view="command"]')
                page.click('#commandSidebar [data-view="tasks"]')
                page.wait_for_selector("#beadsFleetWhatIfBtn", state="visible", timeout=20000)

                # 404 on every fleet API call -> "Server restart required" UX,
                # never leaking the raw server error text.
                page.route(
                    "**/api/fleet/**",
                    lambda route: route.fulfill(
                        status=404,
                        content_type="application/json",
                        body='{"error": "not found"}',
                    ),
                )
                page.click("#beadsFleetWhatIfBtn")
                page.wait_for_selector("#fleetWhatIfDrawer.open", timeout=20000)
                page.wait_for_function(
                    "() => { const el = document.querySelector('#fleetWhatIfPass1Results');"
                    " return !!el && el.textContent.includes('Server restart required'); }",
                    timeout=30000,
                )
                pass1_text = page.inner_text("#fleetWhatIfPass1Results")
                self.assertNotIn(
                    "not found",
                    pass1_text.lower(),
                    f"raw 404 body leaked into the drawer: {pass1_text!r}",
                )

                # 500 on retry -> generic error kind + retry button, not stuck
                # on "Simulating…".
                page.unroute("**/api/fleet/**")
                page.route(
                    "**/api/fleet/**",
                    lambda route: route.fulfill(
                        status=500,
                        content_type="application/json",
                        body='{"ok": false, "error": "boom"}',
                    ),
                )
                page.click('[data-fleet-retry="drawer"]')
                page.wait_for_selector('[data-fleet-error-kind="error"]', state="attached", timeout=30000)
                page.wait_for_selector('[data-fleet-retry="drawer"]', state="attached", timeout=30000)
                pass1_text = page.inner_text("#fleetWhatIfPass1Results")
                self.assertNotIn(
                    "Simulating",
                    pass1_text,
                    f"drawer stuck simulating after 500: {pass1_text!r}",
                )

                # Unroute -> live retry recovers and renders the compare grid.
                page.unroute("**/api/fleet/**")
                page.click('[data-fleet-retry="drawer"]')
                page.wait_for_selector(".fleet-kpi-compare-grid", state="visible", timeout=60000)
                context.close()
            finally:
                browser.close()


class TestLargeJsonlColdStartPerf(_HermeticE2EServerMixin, unittest.TestCase):
    """Cold-start budget for the fleet endpoints over ~42 MB of run events."""

    def _generate_large_runs(self):
        filler = json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "perf filler line for the large jsonl cold start scan. "}],
                },
            }
        ) + "\n"
        filler_bytes = len(filler.encode("utf-8"))
        lines = max(1, LARGE_RUN_TARGET_BYTES // filler_bytes)
        result_line = json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "usage": {"input_tokens": 2000, "output_tokens": 500},
            }
        )

        for index in range(LARGE_RUNS_PER_SET):
            # Set A: usage lives in meta.json (nested usage.usage + actual_model).
            run_id = f"large-meta-{index}"
            self._write_json(
                self.runs_dir / f"{run_id}.meta.json",
                {
                    "session_id": run_id,
                    "agent_title": f"Large Meta {index}",
                    "role": "pup",
                    "status": "done",
                    "cwd": str(self.repo_dir),
                    "usage": {"usage": {"input_tokens": 10000, "output_tokens": 1500}},
                    "actual_model": "qwen4-35b-a3b",
                },
            )
            with (self.runs_dir / f"{run_id}.events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(filler * lines)
                fh.write(result_line + "\n")

            # Set B: no usage in meta.json; the events' result line carries it.
            run_id = f"large-nometa-{index}"
            self._write_json(
                self.runs_dir / f"{run_id}.meta.json",
                {
                    "session_id": run_id,
                    "agent_title": f"Large Nometa {index}",
                    "role": "pup",
                    "status": "done",
                    "cwd": str(self.repo_dir),
                },
            )
            with (self.runs_dir / f"{run_id}.events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(filler * lines)
                fh.write(result_line + "\n")

    def test_fleet_endpoints_cold_start_budgets(self):
        self._generate_large_runs()
        self._clear_all_caches()

        elapsed, status, body = self._http_request("GET", "/api/fleet/snapshot")
        print(f"[perf] GET  /api/fleet/snapshot  cold: {elapsed * 1000:8.1f} ms (HTTP {status})")
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), True)
        self.assertLess(elapsed, 0.50, f"GET /api/fleet/snapshot cold start took {elapsed:.3f}s (> 0.50s)")

        elapsed, status, body = self._http_request("GET", "/api/fleet/pace")
        print(f"[perf] GET  /api/fleet/pace      cold: {elapsed * 1000:8.1f} ms (HTTP {status})")
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), True)
        self.assertLess(elapsed, 0.50, f"GET /api/fleet/pace cold start took {elapsed:.3f}s (> 0.50s)")

        elapsed, status, body = self._http_request(
            "POST",
            "/api/fleet/simulate",
            {"beta_count": 3, "total_pups": 6, "basalt_cap": 4, "bead_count": 8},
        )
        print(f"[perf] POST /api/fleet/simulate  cold: {elapsed * 1000:8.1f} ms (HTTP {status})")
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), True)
        self.assertLess(elapsed, 0.50, f"POST /api/fleet/simulate cold start took {elapsed:.3f}s (> 0.50s)")

        elapsed, status, body = self._http_request(
            "POST",
            "/api/fleet/quote",
            {"work_size": "epic", "bead_count": 6, "est_pups": 4},
        )
        print(f"[perf] POST /api/fleet/quote     cold: {elapsed * 1000:8.1f} ms (HTTP {status})")
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), True)
        self.assertLess(elapsed, 0.50, f"POST /api/fleet/quote cold start took {elapsed:.3f}s (> 0.50s)")

        index_path = self.runs_dir / ".wolfeden-usage-index.json"
        self.assertTrue(index_path.is_file(), f"usage index was not written to {index_path}")

        # Second cold start: in-memory caches wiped, on-disk index kept.
        self._clear_all_caches()
        elapsed, status, body = self._http_request("GET", "/api/fleet/snapshot")
        print(f"[perf] GET  /api/fleet/snapshot  warm-index: {elapsed * 1000:8.1f} ms (HTTP {status})")
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), True)
        self.assertLess(
            elapsed, 0.30, f"warm-index GET /api/fleet/snapshot took {elapsed:.3f}s (> 0.30s)"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)