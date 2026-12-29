"""Hermetic tests for wp-06a.49 — Halo Hue Schedule Phase 2 UI.

Covers:
- Minimal static wiring in ``packages/wolfeden/index.html`` (zero top-nav bloat,
  zero DOM loss of existing ``#schedulesView`` landmarks).
- CSS token discipline (WolfeDen ``var(--...)`` only, zero hardcoded colors,
  responsive ``1024px`` & ``640px`` breakpoints, ``44px`` touch targets, zero CDN).
- JS security hygiene (zero ``innerHTML`` sinks, zero external CDN URLs,
  ``node --check`` syntax validation).
- Backend 15s cached probe TTL + ``?fresh=1`` bypass + ``rooms``, ``bindings``,
  and ``quiet_hours`` fields in ``GET /api/hue/status`` across ``ok``,
  ``standby_degraded``, and ``disabled_demo_mode``.
- Living Guide hygiene (``docs/glossary.md`` & ``docs/faq.md``).
- Live Playwright E2E across Desktop ``1360x860``, iPad ``1024x768``, and
  iPhone ``390x844`` in both Dark and Light themes (skipped only if Chromium
  executable is missing).

Zero live ``hue`` invocations and zero reads of ``~/.halo/hue-bridge.json``.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from urllib.parse import parse_qs, urlparse

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover - optional runtime dep
    sync_playwright = None

REPO_ROOT = Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

TESTS_DIR = REPO_ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import _isolation  # noqa: E402, F401
import hue_alerts  # noqa: E402
import hue_alerts_routes  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
PANEL_CSS = WOLFEDEN_DIR / "css" / "hue-lights-panel.css"
PANEL_JS = WOLFEDEN_DIR / "js" / "hue-lights-panel.js"
SHELL_JS = WOLFEDEN_DIR / "js" / "four-page-shell.js"
GLOSSARY_MD = REPO_ROOT / "docs" / "glossary.md"
FAQ_MD = REPO_ROOT / "docs" / "faq.md"

_PW_BROWSER_MISSING: bool | None = None


def _playwright_browser_missing() -> bool:
    """Return True only when the headless Chromium executable itself is absent."""
    global _PW_BROWSER_MISSING
    if _PW_BROWSER_MISSING is None:
        if sync_playwright is None:
            _PW_BROWSER_MISSING = True
        else:
            try:
                with sync_playwright() as pw:
                    pw.chromium.launch(headless=True).close()
                _PW_BROWSER_MISSING = False
            except Exception as exc:
                _PW_BROWSER_MISSING = "Executable doesn't exist" in str(exc)
    return _PW_BROWSER_MISSING


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeHandler:
    def __init__(self, *, caller: dict | None = None) -> None:
        self._caller = caller if caller is not None else {"kind": "human", "authenticated": True}
        self.status_code: int | None = None
        self.payload: dict | None = None

    def _require_authenticated_caller(self, *, drain_body: bool = False):
        if not self._caller or not self._caller.get("authenticated"):
            self._json(401, {"error": "auth required", "code": "human_auth_required"})
            return None
        return self._caller

    def _json(self, code: int, payload: dict) -> None:
        self.status_code = code
        self.payload = payload


class TestHuePhase2StaticAndSecurity(unittest.TestCase):
    def test_index_html_wiring_and_zero_dom_loss(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/hue-lights-panel.css">', html)
        self.assertIn('<script src="/js/hue-lights-panel.js"></script>', html)

        # Existing #schedulesView landmarks must remain intact
        for landmark in (
            'id="schedulesView"',
            'id="schedSectionCustom"',
            'id="newScheduleFormCard"',
            'id="schedulePresetsBar"',
            'id="refreshSchedulesBtn"',
            'id="toggleNewScheduleBtn"',
        ):
            self.assertIn(landmark, html, f"missing existing landmark {landmark}")

        # Zero top-level nav bloat in four-page-shell.js
        shell_src = SHELL_JS.read_text(encoding="utf-8")
        self.assertIn('"cron/lights"', shell_src)
        self.assertNotIn('id: "lights"', shell_src)
        self.assertNotIn('id: "hue"', shell_src)

    def test_css_tokens_responsive_and_zero_cdn(self) -> None:
        css = PANEL_CSS.read_text(encoding="utf-8")
        self.assertIn("var(--", css)
        self.assertIn("@media (max-width: 1024px)", css)
        self.assertIn("@media (max-width: 640px)", css)
        self.assertIn("min-height: 44px", css)
        # Zero external CDN URLs
        self.assertIsNone(re.search(r"https?://", css, re.IGNORECASE))
        # Zero hardcoded hex / rgb / hsl color literals
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css))
        self.assertIsNone(re.search(r"\brgba?\s*\(", css, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bhsla?\s*\(", css, re.IGNORECASE))

    def test_js_no_xss_sinks_no_cdn_and_node_syntax(self) -> None:
        js = PANEL_JS.read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(sink, js, f"disallowed DOM sink {sink} in hue-lights-panel.js")
        self.assertIsNone(re.search(r"https?://", js, re.IGNORECASE))
        self.assertNotIn("hue-bridge.json", js)
        self.assertIn("#command/cron/lights", js)
        self.assertIn("/api/hue/status", js)
        self.assertIn("/api/hue/trigger", js)

        node = shutil.which("node")
        if node is None:
            self.skipTest("node binary unavailable")
        proc = subprocess.run([node, "--check", str(PANEL_JS)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc_shell = subprocess.run([node, "--check", str(SHELL_JS)], capture_output=True, text=True, check=False)
        self.assertEqual(proc_shell.returncode, 0, proc_shell.stderr)

    def test_glossary_and_faq_documented(self) -> None:
        glossary = GLOSSARY_MD.read_text(encoding="utf-8")
        faq = FAQ_MD.read_text(encoding="utf-8")
        for text, label in ((glossary, "glossary.md"), (faq, "faq.md")):
            self.assertIn("standby_degraded", text, f"{label} missing standby_degraded")
            self.assertIn("Quiet Hours", text, f"{label} missing Quiet Hours")
            self.assertIn("Lights & Signals", text, f"{label} missing Lights & Signals")


class TestHuePhase2BackendCacheAndMetadata(unittest.TestCase):
    def test_probe_health_15s_ttl_and_fresh_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fake_runner(argv, timeout):
                calls.append(list(argv))
                return _FakeCompleted(0, stdout="Desk 1\n")

            ledger = hue_alerts.CooldownLedger(Path(tmp) / "cooldowns.json")
            adapter = hue_alerts.HueAlertsAdapter(cooldown_ledger=ledger, runner=fake_runner)

            first = adapter.probe_health(now_monotonic=100.0)
            self.assertEqual(first["status"], "ok")
            self.assertFalse(first["cached"])
            self.assertEqual(len(calls), 1)

            second = adapter.probe_health(now_monotonic=114.9)
            self.assertEqual(second["status"], "ok")
            self.assertTrue(second["cached"])
            self.assertEqual(len(calls), 1)

            forced = adapter.probe_health(fresh=True, now_monotonic=114.95)
            self.assertEqual(forced["status"], "ok")
            self.assertFalse(forced["cached"])
            self.assertEqual(len(calls), 2)

            expired = adapter.probe_health(now_monotonic=130.5)
            self.assertEqual(expired["status"], "ok")
            self.assertFalse(expired["cached"])
            self.assertEqual(len(calls), 3)

    def test_get_status_exposes_rooms_bindings_quiet_hours_and_fresh_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def offline_runner(argv, timeout):
                calls.append(list(argv))
                raise FileNotFoundError("hue")

            ledger = hue_alerts.CooldownLedger(Path(tmp) / "cooldowns.json")
            adapter = hue_alerts.HueAlertsAdapter(cooldown_ledger=ledger, runner=offline_runner)
            srv = types.SimpleNamespace(DEMO_MODE=False, _hue_alerts_adapter=adapter)

            h1 = _FakeHandler()
            handled = hue_alerts_routes.handle_get_hue_alerts(
                h1, "/api/hue/status", ["api", "hue", "status"], {}, srv=srv
            )
            self.assertTrue(handled)
            self.assertEqual(h1.status_code, 200)
            self.assertEqual(h1.payload["health"]["status"], "standby_degraded")
            self.assertEqual(len(calls), 1)

            for payload in (h1.payload,):
                self.assertIn("quiet_hours", payload)
                self.assertEqual(len(payload["rooms"]), 3)
                self.assertEqual(len(payload["bindings"]), 4)
                self.assertEqual(
                    {b["signal"] for b in payload["bindings"]},
                    {"incident", "attention", "celebrate"},
                )

            # Cached within 15s
            h2 = _FakeHandler()
            hue_alerts_routes.handle_get_hue_alerts(
                h2, "/api/hue/status", ["api", "hue", "status"], {}, srv=srv
            )
            self.assertTrue(h2.payload["health"]["cached"])
            self.assertEqual(len(calls), 1)

            # ?fresh=1 bypasses cache
            h3 = _FakeHandler()
            hue_alerts_routes.handle_get_hue_alerts(
                h3, "/api/hue/status", ["api", "hue", "status"], {"fresh": ["1"]}, srv=srv
            )
            self.assertFalse(h3.payload["health"]["cached"])
            self.assertEqual(len(calls), 2)

            # DEMO_MODE still exposes rooms/bindings/quiet_hours without calling runner
            demo_srv = types.SimpleNamespace(DEMO_MODE=True, _hue_alerts_adapter=adapter)
            h_demo = _FakeHandler()
            hue_alerts_routes.handle_get_hue_alerts(
                h_demo, "/api/hue/status", ["api", "hue", "status"], {}, srv=demo_srv
            )
            self.assertEqual(h_demo.status_code, 200)
            self.assertEqual(h_demo.payload["status"], "disabled_demo_mode")
            self.assertEqual(len(h_demo.payload["rooms"]), 3)
            self.assertEqual(len(h_demo.payload["bindings"]), 4)
            self.assertIn("quiet_hours", h_demo.payload)
            self.assertEqual(len(calls), 2)


class TestHuePhase2PlaywrightE2E(unittest.TestCase):
    """Hermetic Playwright E2E across Desktop, iPad, and iPhone in Dark & Light."""

    def test_responsive_themes_hash_deeplink_and_zero_dom_loss(self) -> None:
        if _playwright_browser_missing():
            self.skipTest("Chromium executable not installed for Playwright")

        harness_html = """<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {
    --bg: #161311;
    --surface: #211c18;
    --surface-2: #2a241f;
    --border: #3b322b;
    --border-strong: #53463c;
    --text: #f3ece2;
    --muted: #b5a89a;
    --dim: #8a7d70;
    --accent: #e09f56;
    --ok: #5bc27e;
    --warn: #e5b34f;
    --danger: #e46b62;
  }
  :root[data-theme="light"] {
    --bg: #f4eee3;
    --surface: #fbf7f0;
    --surface-2: #efe7d9;
    --border: #d7ccbc;
    --border-strong: #bfb19d;
    --text: #221d18;
    --muted: #5d5349;
    --dim: #7b6f63;
    --accent: #a65c17;
    --ok: #1f7a3f;
    --warn: #996200;
    --danger: #b42318;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, sans-serif; background: var(--bg); color: var(--text); }
  .settings-view { display: block; padding: 16px; }
  .settings-inner { max-width: 1200px; margin: 0 auto; }
  .settings-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
  .settings-head h2 { margin: 0; font-size: 20px; }
  .settings-sub { margin: 4px 0 0; font-size: 13px; color: var(--muted); }
</style>
<link rel="stylesheet" href="/css/hue-lights-panel.css">
</head>
<body>
  <section class="settings-view open" id="schedulesView">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h2>Schedule &amp; Watchers</h2>
          <p class="settings-sub">Existing schedule controls preserved.</p>
        </div>
        <div>
          <button id="refreshSchedulesBtn" type="button">Refresh</button>
          <button id="toggleNewScheduleBtn" type="button">+ New Schedule</button>
        </div>
      </div>
      <div class="sched-section" id="schedSectionCustom">
        <div id="newScheduleFormCard">New Schedule Form</div>
        <div id="schedulePresetsBar">Presets Bar</div>
      </div>
    </div>
  </section>
  <script src="/js/hue-lights-panel.js"></script>
</body>
</html>
"""

        status_hits: list[str] = []
        trigger_bodies: list[dict] = []

        adapter = hue_alerts.HueAlertsAdapter(
            cooldown_ledger=hue_alerts.CooldownLedger(Path(tempfile.gettempdir()) / "hue-pw-unused.json"),
            runner=lambda argv, t: (_ for _ in ()).throw(FileNotFoundError("hue")),
        )

        class _TestHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, body: bytes, content_type: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/":
                    self._send(200, harness_html.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if parsed.path == "/css/hue-lights-panel.css":
                    self._send(200, PANEL_CSS.read_bytes(), "text/css; charset=utf-8")
                    return
                if parsed.path == "/js/hue-lights-panel.js":
                    self._send(200, PANEL_JS.read_bytes(), "application/javascript; charset=utf-8")
                    return
                if parsed.path == "/api/hue/status":
                    status_hits.append(parsed.query)
                    q = parse_qs(parsed.query)
                    policy = adapter.policy_summary()
                    payload = {
                        "ok": True,
                        "plugin_id": hue_alerts.PLUGIN_ID,
                        "health": {
                            "ok": False,
                            "status": "standby_degraded",
                            "available": False,
                            "breaker_tripped": False,
                            "remediation": "Run `hue pair` or install `hue-cli`",
                            "cached": "fresh" not in q,
                        },
                        "quiet_hours": policy["quiet_hours"],
                        "rooms": adapter.rooms_metadata(),
                        "bindings": adapter.bindings_metadata(),
                        "policy": policy,
                        "cooldowns": {"dedupe_count": 0, "last_alert_ts": None, "min_gap_sec": 30.0},
                    }
                    self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
                    return
                self._send(404, b"not found", "text/plain")

            def do_POST(self):
                parsed = urlparse(self.path)
                if parsed.path == "/api/hue/trigger":
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b"{}"
                    body = json.loads(raw.decode("utf-8"))
                    trigger_bodies.append(body)
                    sig = body.get("signal", "attention")
                    cycles = body.get("cycles")
                    dur = body.get("duration_sec")
                    argv = hue_alerts.build_hue_alert_argv(
                        signal=sig,
                        targets=body.get("targets"),
                        cycles=cycles,
                        duration_sec=dur,
                        if_on=body.get("if_on", True),
                        dry_run=bool(body.get("dry_run", True)),
                    )
                    self._send(
                        200,
                        json.dumps({
                            "ok": True,
                            "status": "dry_run",
                            "dry_run": True,
                            "if_on": sig != "incident",
                            "argv": argv,
                        }).encode("utf-8"),
                        "application/json",
                    )
                    return
                self._send(404, b"not found", "text/plain")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            viewports = [
                ("desktop", 1360, 860, 3),
                ("ipad", 1024, 768, 2),
                ("iphone", 390, 844, 1),
            ]
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                try:
                    for theme in ("dark", "light"):
                        for name, width, height, expected_cols in viewports:
                            ctx = browser.new_context(viewport={"width": width, "height": height})
                            page = ctx.new_page()
                            page.goto(f"http://127.0.0.1:{port}/#command/cron/lights", wait_until="networkidle")
                            page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)

                            # Lights panel active via deep-link hash
                            page.wait_for_selector("#hueLightsPanel:not([hidden])")
                            self.assertEqual(
                                page.get_attribute("#schedulesView", "data-hue-subview"),
                                "lights",
                                f"{name}/{theme} did not open lights subview from hash",
                            )
                            banner_text = page.text_content(".hue-banner") or ""
                            self.assertIn("standby_degraded", banner_text)
                            self.assertIn("hue pair", banner_text)

                            # Responsive grid column count
                            cols = page.evaluate("""() => {
                                const el = document.querySelector('.hue-room-grid');
                                return getComputedStyle(el).gridTemplateColumns.split(' ').filter(Boolean).length;
                            }""")
                            self.assertEqual(cols, expected_cols, f"{name}/{theme} expected {expected_cols} cols, got {cols}")

                            # Mobile cards visible at 390px, table visible on desktop/ipad
                            if name == "iphone":
                                self.assertTrue(page.locator(".hue-signal-cards").is_visible())
                                self.assertFalse(page.locator(".hue-table-wrap").is_visible())
                            else:
                                self.assertTrue(page.locator(".hue-table-wrap").is_visible())

                            # Zero horizontal overflow
                            overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                            self.assertLessEqual(overflow, 2, f"{name}/{theme} overflow={overflow}px")

                            # Click Dry-Run Selected and verify safe argv preview
                            page.click("#hueDryRunBtn")
                            page.wait_for_function(
                                "() => (document.getElementById('hueDryRunPreviewArgv')?.textContent || '').includes('hue alert')"
                            )
                            argv_text = page.text_content("#hueDryRunPreviewArgv") or ""
                            self.assertIn("hue alert attention", argv_text)
                            self.assertIn("--dry-run", argv_text)

                            # Switch back to Schedules and confirm ZERO DOM loss
                            page.click("#hueSubTabSchedules")
                            page.wait_for_function(
                                "() => document.getElementById('schedulesView').getAttribute('data-hue-subview') === 'schedules'"
                            )
                            self.assertTrue(page.locator("#schedSectionCustom").is_visible())
                            self.assertTrue(page.locator("#newScheduleFormCard").is_visible())
                            self.assertTrue(page.locator("#schedulePresetsBar").is_visible())
                            self.assertTrue(page.locator("#refreshSchedulesBtn").is_visible())
                            self.assertTrue(page.locator("#toggleNewScheduleBtn").is_visible())
                            ctx.close()
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

        self.assertGreaterEqual(len(status_hits), 6)
        self.assertGreaterEqual(len(trigger_bodies), 6)


if __name__ == "__main__":
    unittest.main()
