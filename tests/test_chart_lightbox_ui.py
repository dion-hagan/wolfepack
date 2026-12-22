#!/usr/bin/env python3
"""Hermetic static, Node.js, HTTP, and Playwright Dark/Light tests for
Expandable Full-Screen Chart Lightbox Modal & Tooltips (wp-e3l.14).

Strictly hermetic (Standing Rule #7): zero live ``~/.wolfepack`` mutation and
zero calls to live port 4100 or 8085.
"""
from __future__ import annotations

import datetime
import functools
import http.client
import http.server
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
LIGHTBOX_JS = WOLFEDEN_DIR / "js" / "chart-lightbox.js"
SCALING_JS = WOLFEDEN_DIR / "js" / "scaling-charts.js"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import scaling_telemetry as _st  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

NOW = datetime.datetime(2026, 12, 21, 16, 30, 0, tzinfo=datetime.timezone.utc)


def _extract_inline_scripts(html: str) -> list[str]:
    scripts: list[str] = []
    for match in re.finditer(r"<script([^>]*)>(.*?)</script>", html, re.S | re.I):
        attrs = match.group(1) or ""
        if re.search(r"\bsrc\s*=", attrs, re.I):
            continue
        body = match.group(2)
        if body.strip():
            scripts.append(body)
    return scripts


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/sw.js":
            body = b"self.addEventListener('fetch', () => {});\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def _start_static_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = functools.partial(_QuietHandler, directory=str(WOLFEDEN_DIR))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port


class TestChartLightboxStaticAndHttp(unittest.TestCase):
    """Static hygiene, markup wiring, syntax checks, and HTTP static route checks."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.index_html = INDEX_HTML.read_text(encoding="utf-8")
        cls.lightbox_js = LIGHTBOX_JS.read_text(encoding="utf-8")
        cls.scaling_js = SCALING_JS.read_text(encoding="utf-8")

    def test_file_hygiene_lf_no_bom_no_pt_no_cdn(self) -> None:
        for path in (LIGHTBOX_JS, SCALING_JS, INDEX_HTML, GLOSSARY_MD, GUIDE_HTML, GUIDE_APP_JS):
            with self.subTest(file=path.name):
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
                self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings only")
        for path in (LIGHTBOX_JS, SCALING_JS):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("America/Los_Angeles", text)
            self.assertNotIn("https://cdn", text.lower())
            self.assertNotIn("https://unpkg", text.lower())

    def test_index_html_wires_chart_lightbox_modal_and_daily_trend_expand(self) -> None:
        self.assertIn('id="chartLightboxModal"', self.index_html)
        self.assertIn('role="dialog"', self.index_html)
        self.assertIn('id="chartLightboxGuide"', self.index_html)
        self.assertIn("How to read this chart", self.index_html)
        self.assertIn('id="dailyTrendExpandBtn"', self.index_html)

        idx_lb = self.index_html.index('<script src="/js/chart-lightbox.js"></script>')
        idx_sc = self.index_html.index('<script src="/js/scaling-charts.js"></script>')
        self.assertLess(idx_lb, idx_sc, "chart-lightbox.js must load before scaling-charts.js")

    def test_living_guide_and_glossary_cover_chart_lightbox(self) -> None:
        self.assertIn("Chart Lightbox", GLOSSARY_MD.read_text(encoding="utf-8"))
        self.assertIn("Chart Lightbox", GUIDE_APP_JS.read_text(encoding="utf-8"))
        self.assertIn("Chart Lightbox", GUIDE_HTML.read_text(encoding="utf-8"))

    def test_js_files_and_inline_scripts_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        for js_path in (LIGHTBOX_JS, SCALING_JS):
            proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"node --check failed for {js_path.name}:\n{proc.stderr}")

        scripts = _extract_inline_scripts(self.index_html)
        self.assertGreaterEqual(len(scripts), 1)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            for idx, body in enumerate(scripts):
                p = pathlib.Path(td) / f"inline_{idx}.js"
                p.write_text(body, encoding="utf-8", newline="\n")
                proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, f"inline script #{idx} failed:\n{proc.stderr}")

    def test_static_chart_lightbox_js_served_via_routes_static(self) -> None:
        reset_server_caches()
        log_patch = mock.patch.object(_server.WolfeDenHandler, "log_message", return_value=None)
        log_patch.start()
        httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            try:
                conn.request("GET", "/js/chart-lightbox.js")
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "application/javascript; charset=utf-8")
                self.assertIn("no-cache", resp.getheader("Cache-Control") or "")
                self.assertEqual(body, LIGHTBOX_JS.read_bytes())
            finally:
                conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
            log_patch.stop()
            reset_server_caches()


class TestChartLightboxNodeHelpers(unittest.TestCase):
    """Node.js pure-helper verification for chart-lightbox.js and scaling-charts.js."""

    def test_pure_helpers_expanded_svg_unavailable_series_and_daily_trend(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")

        demo = _st.build_demo_scaling_report("7d", now=NOW)
        unavailable_tl = [
            {
                "ts": "2026-12-21T15:00:00Z",
                "kv_hit_rate_pct": None,
                "decode_tok_s": None,
                "active_basalt_agents": 2,
                "active_cloud_helium_agents": 3,
                "evictions_delta": 0,
                "cpu_offload_delta": 0,
            },
            {
                "ts": "2026-12-21T16:00:00Z",
                "kv_hit_rate_pct": None,
                "decode_tok_s": None,
                "active_basalt_agents": 4,
                "active_cloud_helium_agents": 2,
                "evictions_delta": 0,
                "cpu_offload_delta": 0,
            },
        ]
        daily_trend = [
            {"date": "2026-12-19", "saved_vs_claude_usd": 12.4, "claude_api_overage_usd": 0.0, "overage_events": 0},
            {"date": "2026-12-20", "saved_vs_claude_usd": 18.75, "claude_api_overage_usd": 2.1, "overage_events": 1},
            {"date": "2026-12-21", "saved_vs_claude_usd": 15.2, "claude_api_overage_usd": 0.0, "overage_events": 0},
        ]

        harness = (
            LIGHTBOX_JS.read_text(encoding="utf-8")
            + "\n;\n"
            + SCALING_JS.read_text(encoding="utf-8")
            + "\n;\n"
            + f"const demo = {json.dumps(demo)};\n"
            + f"const unavailTl = {json.dumps(unavailable_tl)};\n"
            + f"const dailyTrend = {json.dumps(daily_trend)};\n"
            + r"""
const assert = require("assert");
const lb = globalThis.WolfeDenChartLightbox;
const sc = globalThis.WolfeDenScalingCharts;
assert.ok(lb, "WolfeDenChartLightbox exported");
assert.ok(sc, "WolfeDenScalingCharts exported");

// 1. summarizeTimelineSeries: live vs unavailable
const liveSummary = sc.summarizeTimelineSeries(demo.timeline);
assert.strictEqual(liveSummary.kvAvailable, true);
assert.strictEqual(liveSummary.tokAvailable, true);
assert.strictEqual(liveSummary.unavailableText, "");
assert.ok(liveSummary.maxAgents >= 4);

const unavailSummary = sc.summarizeTimelineSeries(unavailTl);
assert.strictEqual(unavailSummary.kvAvailable, false);
assert.strictEqual(unavailSummary.tokAvailable, false);
assert.ok(unavailSummary.unavailableText.includes("unavailable (—)"), unavailSummary.unavailableText);
assert.ok(unavailSummary.unavailableText.includes("0–4"), unavailSummary.unavailableText);

// 2. Expanded Timeline SVG: >=12px font sizes + explicit agent-count scale label
const tlExp = sc.buildTimelineSvg(demo.timeline, { window: "7d", expanded: true });
assert.ok(tlExp.svg.includes('data-expanded="true"'));
assert.ok(tlExp.svg.includes('viewBox="0 0 960 400"'));
assert.ok(tlExp.svg.includes("Agents scale: 0–"), tlExp.svg);
assert.ok(tlExp.svg.includes("scaling-agent-scale-tick"));
const tlFontSizes = [...tlExp.svg.matchAll(/font-size="([0-9.]+)"/g)].map(m => Number(m[1]));
assert.ok(tlFontSizes.length > 0 && Math.min(...tlFontSizes) >= 12, "min expanded timeline font-size: " + Math.min(...tlFontSizes));

// 3. Unavailable Timeline SVG surfaces (—) explicitly on axes and watermark
const tlUnavail = sc.buildTimelineSvg(unavailTl, { window: "7d", expanded: true });
assert.ok(tlUnavail.svg.includes("KV Hit % (—)"));
assert.ok(tlUnavail.svg.includes("tok/s (—)"));
assert.ok(tlUnavail.svg.includes("scaling-svg-unavail-note"));

// 4. Expanded Concurrency SVG: >=12px font sizes for both modes
for (const mode of ["basalt_slots", "total_fleet"]) {
  const ccExp = sc.buildConcurrencySvg(demo.concurrency_buckets, mode, { expanded: true });
  assert.ok(ccExp.svg.includes('data-expanded="true"'));
  assert.ok(ccExp.svg.includes(`data-axis="${mode}"`));
  const ccFontSizes = [...ccExp.svg.matchAll(/font-size="([0-9.]+)"/g)].map(m => Number(m[1]));
  assert.ok(ccFontSizes.length > 0 && Math.min(...ccFontSizes) >= 12, "min expanded concurrency font-size: " + Math.min(...ccFontSizes));
}

// 5. renderCardHtml: expand buttons + non-primary host omits duplicate IDs (wp-e3l.10)
const primaryCard = sc.renderCardHtml(demo, "basalt_slots", { isPrimary: true });
assert.ok(primaryCard.html.includes('data-chart-expand="timeline"'));
assert.ok(primaryCard.html.includes('data-chart-expand="concurrency"'));
assert.ok(primaryCard.html.includes("&#10530;"));
assert.ok(primaryCard.html.includes('id="scalingChartTimeline"'));

const secondaryCard = sc.renderCardHtml(demo, "basalt_slots", { isPrimary: false });
assert.ok(!secondaryCard.html.includes('id="scalingChartTimeline"'), "secondary mount must not duplicate IDs");
assert.ok(secondaryCard.html.includes('data-scaling-chart="timeline"'));
assert.ok(secondaryCard.html.includes('data-chart-expand="timeline"'));

const unavailPayload = Object.assign({}, demo, { basalt_online: false, timeline: unavailTl });
const unavailCard = sc.renderCardHtml(unavailPayload, "basalt_slots");
assert.ok(unavailCard.html.includes('data-scaling-unavailable="true"'));
assert.ok(unavailCard.html.includes("(— unavailable)"));

// 6. Daily Trend SVG builder
const dtExp = lb.buildDailyTrendSvg(dailyTrend, { expanded: true, overageTitle: "Actual Claude API Overage" });
assert.ok(dtExp.svg.includes('data-chart="daily_trend"'));
assert.strictEqual(dtExp.coords.length, 3);
const dtFontSizes = [...dtExp.svg.matchAll(/font-size="([0-9.]+)"/g)].map(m => Number(m[1]));
assert.ok(dtFontSizes.length > 0 && Math.min(...dtFontSizes) >= 12, "min expanded daily trend font-size: " + Math.min(...dtFontSizes));

const dateFmt = lb.formatLocalDateLabel("2026-12-21");
assert.ok(dateFmt.includes("2026") && dateFmt.includes("21"), dateFmt);

console.log("CHART_LIGHTBOX_NODE_OK");
"""
        )

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            script = pathlib.Path(td) / "test_chart_lightbox_node.js"
            script.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"Node test failed:\n{proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "CHART_LIGHTBOX_NODE_OK")


def _build_mock_usage_payload() -> dict:
    return {
        "ok": True,
        "window": "7d",
        "summary": {
            "api_cost_usd": 4.25,
            "plan_equiv_usd": 82.5,
            "projected_weekly_api_usd": 6.0,
            "projected_weekly_plan_equiv_usd": 110.0,
            "packrun_observed_days": 5,
            "cache_hit_pct": 86,
            "cache_read_tokens": 1200000,
            "total_tokens": 1500000,
            "active_threads": 3,
            "total_threads": 14,
            "offload_pct": 78.5,
            "overage": {
                "total_overage_usd": 0.0,
                "overage_days": 0,
                "tracked_days": 7,
                "overage_events": 0,
                "avg_overage_magnitude_usd": 0.0,
                "zero_overage_streak_days": 7,
                "net_savings_usd": 78.25,
                "manual_entries": [],
            },
            "savings": {
                "packrun_actual_usd": 4.25,
                "claude_tier_equiv_usd": 82.5,
                "claude_opus_equiv_usd": 128.0,
                "saved_vs_tier_usd": 78.25,
                "saved_vs_opus_usd": 123.75,
                "pct_vs_tier": 94.8,
                "weekly_actual_usd": 6.0,
                "weekly_saved_tier_usd": 104.0,
                "weekly_saved_opus_usd": 165.0,
                "ultra_quota_offload_pct": 78.5,
            },
        },
        "daily_trend": [
            {"date": "2026-12-15", "saved_vs_claude_usd": 8.2, "claude_api_overage_usd": 0.0, "overage_events": 0},
            {"date": "2026-12-16", "saved_vs_claude_usd": 11.5, "claude_api_overage_usd": 0.0, "overage_events": 0},
            {"date": "2026-12-17", "saved_vs_claude_usd": 14.1, "claude_api_overage_usd": 1.4, "overage_events": 1},
            {"date": "2026-12-18", "saved_vs_claude_usd": 9.8, "claude_api_overage_usd": 0.0, "overage_events": 0},
            {"date": "2026-12-19", "saved_vs_claude_usd": 16.4, "claude_api_overage_usd": 0.0, "overage_events": 0},
            {"date": "2026-12-20", "saved_vs_claude_usd": 12.6, "claude_api_overage_usd": 0.0, "overage_events": 0},
            {"date": "2026-12-21", "saved_vs_claude_usd": 15.9, "claude_api_overage_usd": 0.0, "overage_events": 0},
        ],
        "by_model": [],
        "provider_quotas": {},
    }


def _wcag_contrast_js() -> str:
    return r"""
    (pair) => {
      function parseRgba(str) {
        const m = String(str || "").match(/rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)/i);
        if (!m) return null;
        return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] == null ? 1 : Number(m[4])];
      }
      function relLum(rgb) {
        const c = rgb.slice(0, 3).map(v => {
          const s = v / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
      }
      function effectiveBg(el) {
        let cur = el;
        while (cur && cur.nodeType === 1) {
          const bg = parseRgba(getComputedStyle(cur).backgroundColor);
          if (bg && bg[3] > 0.1) return bg;
          cur = cur.parentElement;
        }
        return [22, 19, 17, 1];
      }
      const fgEl = document.querySelector(pair.fg);
      const bgEl = pair.bg ? document.querySelector(pair.bg) : fgEl;
      if (!fgEl) return { ok: false, reason: "missing " + pair.fg };
      const cs = getComputedStyle(fgEl);
      const fg = parseRgba(pair.useFill ? cs.fill : cs.color);
      const bg = effectiveBg(bgEl);
      if (!fg || !bg) return { ok: false, reason: "unparseable color" };
      const l1 = relLum(fg), l2 = relLum(bg);
      const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      return { ok: true, ratio: Math.round(ratio * 100) / 100 };
    }
    """


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestChartLightboxPlaywright(unittest.TestCase):
    """End-to-end Playwright verification in BOTH Dark and Light themes."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd, cls.port = _start_static_server()
        cls.base_url = f"http://127.0.0.1:{cls.port}/"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _run_theme_suite(self, theme: str) -> None:
        scaling_live = _st.build_demo_scaling_report("7d", now=NOW)
        scaling_unavail = dict(
            scaling_live,
            basalt_online=False,
            basalt_error="connection refused",
            latest={
                "kv_hit_rate_pct": None,
                "decode_tok_s": None,
                "vram_used_mib": None,
                "ram_used_gib": None,
                "active_basalt_agents": 3,
                "active_cloud_helium_agents": 2,
            },
            timeline=[
                {
                    "ts": "2026-12-21T14:00:00Z",
                    "kv_hit_rate_pct": None,
                    "decode_tok_s": None,
                    "active_basalt_agents": 2,
                    "active_cloud_helium_agents": 1,
                    "evictions_delta": 0,
                    "cpu_offload_delta": 0,
                },
                {
                    "ts": "2026-12-21T15:00:00Z",
                    "kv_hit_rate_pct": None,
                    "decode_tok_s": None,
                    "active_basalt_agents": 4,
                    "active_cloud_helium_agents": 2,
                    "evictions_delta": 0,
                    "cpu_offload_delta": 0,
                },
            ],
        )
        scaling_mode = {"current": scaling_live}
        usage_payload = _build_mock_usage_payload()

        console_errors: list[str] = []
        page_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            page = context.new_page()

            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.add_init_script(
                f"""
                try {{ localStorage.setItem("wolfeden_theme", {json.dumps(theme)}); }} catch (_) {{}}
                class MockEventSource {{
                  constructor(url) {{ this.url = url; this.readyState = 1; }}
                  addEventListener() {{}}
                  removeEventListener() {{}}
                  close() {{ this.readyState = 2; }}
                }}
                window.EventSource = MockEventSource;
                """
            )

            def handle_api(route) -> None:
                url = route.request.url
                path = url.split("://", 1)[1].split("/", 1)[1] if "://" in url else url
                path_only = "/" + path.split("?", 1)[0]
                if path_only == "/api/usage/scaling":
                    body = json.dumps(scaling_mode["current"])
                elif path_only == "/api/usage":
                    body = json.dumps(usage_payload)
                elif path_only == "/api/usage/packs":
                    body = json.dumps({"ok": True, "window": "7d", "packs": [], "projects": [], "summary": {}})
                elif path_only == "/api/sessions":
                    body = json.dumps({"ok": True, "sessions": [], "active_count": 0})
                elif path_only == "/api/projects":
                    body = json.dumps({"ok": True, "projects": [], "active_project_id": ""})
                elif path_only == "/api/config":
                    body = json.dumps({"ok": True, "auto_compact_threshold_pct": 65, "low_spend_mode": "auto"})
                elif path_only == "/api/fleet/snapshot":
                    body = json.dumps({"ok": True, "seats": {}, "workers": {}, "quota": {}, "backlog": {}, "projects": [], "warnings": []})
                elif path_only == "/api/fleet/pace":
                    body = json.dumps({"ok": True, "packs": [], "warnings": []})
                elif path_only == "/api/pulse/status":
                    body = json.dumps({"ok": True, "phase": "sprint", "enabled": False})
                elif path_only == "/api/spend-guard":
                    body = json.dumps({"ok": True, "effective_low_spend": False, "provider_quotas": {}})
                elif path_only == "/api/approvals":
                    body = json.dumps({"ok": True, "approvals": []})
                elif path_only == "/api/visual-inbox":
                    body = json.dumps({"ok": True, "items": [], "unread_count": 0})
                elif path_only == "/api/cockpit/health":
                    body = json.dumps({"ok": True, "status": "healthy"})
                else:
                    body = json.dumps({"ok": True})
                route.fulfill(status=200, content_type="application/json", body=body)

            page.route("**/api/**", handle_api)
            page.goto(self.base_url, wait_until="domcontentloaded", timeout=30000)
            page.evaluate(
                f"""() => {{
                  document.documentElement.setAttribute("data-theme", {json.dumps(theme)});
                  document.body.classList.toggle("theme-light", {json.dumps(theme == "light")});
                }}"""
            )

            # wp-06a.22: the Performance nav item sits behind the collapsible
            # Agent Ops group in Standard mode; Power User keeps it expanded.
            page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")

            # Open Command -> Performance view (hosts #usageScalingCard)
            page.click('#navTabs [data-view="command"]', timeout=15000)
            page.click('#commandSidebar [data-view="performance"]', timeout=15000)

            page.wait_for_selector('#usageScalingCard #scalingChartTimeline svg[data-chart="timeline"]', state="visible", timeout=20000)
            page.wait_for_selector('#usageScalingCard #scalingChartConcurrency svg[data-chart="concurrency"]', state="visible", timeout=20000)

            # 1. Expand KV Thrash & Throughput Timeline via Expand (⤢) button
            tl_expand_btn = page.locator('#usageScalingCard [data-chart-expand="timeline"]')
            self.assertIn("⤢", tl_expand_btn.inner_text())
            tl_expand_btn.click()

            modal = page.locator("#chartLightboxModal")
            page.wait_for_selector("#chartLightboxModal.open", state="visible", timeout=10000)
            self.assertIn("KV Thrash", page.locator("#chartLightboxTitle").inner_text())

            # Verify expanded SVG dimensions and effective axis font size >= 12px
            tl_metrics = page.evaluate(
                r"""() => {
                  const svg = document.querySelector('#chartLightboxStage svg[data-chart="timeline"]');
                  if (!svg) return null;
                  const rect = svg.getBoundingClientRect();
                  const vb = svg.viewBox.baseVal;
                  const scale = Math.min(rect.width / vb.width, rect.height / vb.height);
                  const texts = Array.from(svg.querySelectorAll('text'));
                  const effSizes = texts.map(t => Number(t.getAttribute('font-size') || 12) * scale);
                  const hasAgentLabel = texts.some(t => /Agents scale:\s*0/.test(t.textContent || ''));
                  return {
                    width: Math.round(rect.width),
                    height: Math.round(rect.height),
                    minEffFontPx: Math.round(Math.min(...effSizes) * 100) / 100,
                    hasAgentLabel,
                  };
                }"""
            )
            self.assertIsNotNone(tl_metrics)
            self.assertGreaterEqual(tl_metrics["width"], 700, f"[{theme}] expanded timeline SVG too narrow: {tl_metrics}")
            self.assertGreaterEqual(tl_metrics["height"], 260, f"[{theme}] expanded timeline SVG too short: {tl_metrics}")
            self.assertGreaterEqual(tl_metrics["minEffFontPx"], 12.0, f"[{theme}] axis font < 12px: {tl_metrics}")
            self.assertTrue(tl_metrics["hasAgentLabel"], f"[{theme}] missing explicit agent-count scale label")

            # Verify collapsible "How to read this chart" guide
            guide = page.locator("#chartLightboxGuide")
            self.assertTrue(guide.is_visible())
            guide.locator("summary").click()
            self.assertIn("KV Hit %", page.locator("#chartLightboxGuideBody").inner_text())

            # Verify hover + keyboard-focus tooltip inside expanded Timeline
            hit_box = page.locator("#chartLightboxStage .scaling-hit-area").bounding_box()
            self.assertIsNotNone(hit_box)
            page.mouse.move(hit_box["x"] + hit_box["width"] * 0.5, hit_box["y"] + hit_box["height"] * 0.5)
            page.wait_for_selector("#chartLightboxStage .scaling-tooltip.visible", state="visible", timeout=5000)
            tt_text = page.locator("#chartLightboxStage .scaling-tooltip").inner_text()
            self.assertIn("KV Hit Rate", tt_text)
            self.assertIn("Decode Speed", tt_text)
            self.assertIn("Active Basalt / Cloud", tt_text)

            # WCAG AA contrast checks (>= 4.5:1) in BOTH Dark & Light themes
            for pair in (
                {"fg": "#chartLightboxTitle", "bg": ".chart-lightbox-dialog"},
                {"fg": "#chartLightboxCloseBtn", "bg": "#chartLightboxCloseBtn"},
                {"fg": "#chartLightboxStage .scaling-tooltip .scaling-tt-head", "bg": "#chartLightboxStage .scaling-tooltip"},
                {"fg": "#chartLightboxStage .scaling-tooltip .scaling-tt-k", "bg": "#chartLightboxStage .scaling-tooltip"},
            ):
                contrast = page.evaluate(_wcag_contrast_js(), pair)
                self.assertTrue(contrast["ok"], f"[{theme}] contrast eval failed: {contrast}")
                self.assertGreaterEqual(contrast["ratio"], 4.5, f"[{theme}] WCAG AA failed for {pair}: {contrast}")

            # Verify zero duplicate tooltip IDs, scroll lock, and Shift+Tab focus trap
            trap_info = page.evaluate(
                """() => {
                  const dupTooltips = document.querySelectorAll('#chartLightboxTooltip').length;
                  const bodyOverflow = document.body.style.overflow;
                  return { dupTooltips, bodyOverflow };
                }"""
            )
            self.assertEqual(trap_info["dupTooltips"], 0, "must not emit duplicate #chartLightboxTooltip IDs")
            self.assertEqual(trap_info["bodyOverflow"], "hidden", "modal open must lock body scroll")
            page.locator("#chartLightboxCloseBtn").focus()
            page.keyboard.press("Shift+Tab")
            stayed_inside = page.evaluate(
                """() => {
                  const dlg = document.querySelector('#chartLightboxModal .chart-lightbox-dialog');
                  return Boolean(dlg && dlg.contains(document.activeElement));
                }"""
            )
            self.assertTrue(stayed_inside, f"[{theme}] Shift+Tab escaped chart lightbox focus trap")

            # Keyboard focus navigation on stage
            page.locator("#chartLightboxStage").focus()
            page.keyboard.press("ArrowLeft")
            self.assertTrue(page.locator("#chartLightboxStage .scaling-tooltip.visible").is_visible())

            # Close via Escape and verify focus returns to trigger button + scroll lock cleared
            page.keyboard.press("Escape")
            page.wait_for_selector("#chartLightboxModal.open", state="detached", timeout=5000)
            self.assertEqual(page.evaluate("() => document.body.style.overflow"), "")
            focused_expand = page.evaluate(
                """() => document.activeElement && document.activeElement.getAttribute('data-chart-expand')"""
            )
            self.assertEqual(focused_expand, "timeline", f"[{theme}] focus did not return to timeline expand btn")

            # 2. Click-to-expand on Failure & Completion Curve vs Concurrency frame
            page.locator("#usageScalingCard #scalingChartConcurrency").click()
            page.wait_for_selector("#chartLightboxModal.open", state="visible", timeout=10000)
            self.assertIn("Failure & Completion Curve", page.locator("#chartLightboxTitle").inner_text())
            page.wait_for_selector('#chartLightboxStage svg[data-chart="concurrency"][data-axis="basalt_slots"]', state="visible")

            # Toggle Basalt Slots -> Total Fleet Agents inside modal and verify sync
            page.locator('#chartLightboxControls [data-scaling-axis="total_fleet"]').click()
            page.wait_for_selector('#chartLightboxStage svg[data-chart="concurrency"][data-axis="total_fleet"]', state="visible")
            self.assertTrue(
                page.locator('#usageScalingCard #scalingChartConcurrency svg[data-axis="total_fleet"]').is_visible(),
                f"[{theme}] inline concurrency chart did not sync axis toggle",
            )

            # Hover expanded Concurrency SVG to verify bucket tooltip
            cc_box = page.locator("#chartLightboxStage .scaling-hit-area").bounding_box()
            self.assertIsNotNone(cc_box)
            page.mouse.move(cc_box["x"] + cc_box["width"] * 0.5, cc_box["y"] + cc_box["height"] * 0.5)
            page.wait_for_selector("#chartLightboxStage .scaling-tooltip.visible", state="visible", timeout=5000)
            cc_tt = page.locator("#chartLightboxStage .scaling-tooltip").inner_text()
            self.assertIn("Total Fleet Agents:", cc_tt)
            self.assertIn("n=", cc_tt)
            self.assertIn("Done %", cc_tt)
            self.assertIn("Failed + Stopped %", cc_tt)
            self.assertIn("Blocked %", cc_tt)
            self.assertIn("Hit-Max-Turns %", cc_tt)

            # Close via backdrop click
            modal_box = modal.bounding_box()
            self.assertIsNotNone(modal_box)
            page.mouse.click(modal_box["x"] + 4, modal_box["y"] + 4)
            page.wait_for_selector("#chartLightboxModal.open", state="detached", timeout=5000)

            # 3. Switch to Command -> Usage and expand Daily Overage vs. Offload Savings Trend via Expand button
            page.click('#commandSidebar [data-view="usage"]', timeout=15000)
            page.wait_for_selector("#dailyTrendExpandBtn", state="visible", timeout=15000)
            page.locator("#dailyTrendExpandBtn").click()
            page.wait_for_selector("#chartLightboxModal.open", state="visible", timeout=10000)
            page.wait_for_selector('#chartLightboxStage svg[data-chart="daily_trend"]', state="visible")
            dt_box = page.locator("#chartLightboxStage .scaling-hit-area").bounding_box()
            self.assertIsNotNone(dt_box)
            page.mouse.move(dt_box["x"] + dt_box["width"] * 0.5, dt_box["y"] + dt_box["height"] * 0.5)
            page.wait_for_selector("#chartLightboxStage .scaling-tooltip.visible", state="visible", timeout=5000)
            dt_tt = page.locator("#chartLightboxStage .scaling-tooltip").inner_text()
            self.assertIn("Saved vs. Plan API", dt_tt)
            self.assertIn("Daily Net Savings", dt_tt)

            # Close via close button & verify focus returns to #dailyTrendExpandBtn
            page.locator("#chartLightboxCloseBtn").click()
            page.wait_for_selector("#chartLightboxModal.open", state="detached", timeout=5000)
            focused_id = page.evaluate("() => document.activeElement && document.activeElement.id")
            self.assertEqual(focused_id, "dailyTrendExpandBtn")

            # 4. Return to Performance view: Unavailable KV Hit % / Decode tok/s state surfaces cleanly inline & in modal
            page.click('#commandSidebar [data-view="performance"]', timeout=15000)
            page.wait_for_selector("#usageScalingCard #scalingRefreshBtn", state="visible", timeout=15000)
            scaling_mode["current"] = scaling_unavail
            page.locator("#usageScalingCard #scalingRefreshBtn").click()
            page.wait_for_selector('#usageScalingCard [data-scaling-unavailable="true"]', state="visible", timeout=10000)
            self.assertIn("unavailable (—)", page.locator('#usageScalingCard [data-scaling-unavailable="true"]').inner_text())

            page.locator('#usageScalingCard [data-chart-expand="timeline"]').click()
            page.wait_for_selector("#chartLightboxModal.open", state="visible", timeout=10000)
            self.assertTrue(page.locator("#chartLightboxNotice").is_visible())
            self.assertIn("unavailable (—)", page.locator("#chartLightboxNotice").inner_text())
            page.keyboard.press("Escape")
            page.wait_for_selector("#chartLightboxModal.open", state="detached", timeout=5000)

            # 5. Native #performanceView mount + auxiliary mountTo() both open the lightbox cleanly
            self.assertTrue(
                page.evaluate("() => Boolean(document.querySelector('#performanceView #usageScalingCard'))"),
                f"[{theme}] expected #usageScalingCard natively inside #performanceView",
            )
            page.evaluate(
                """() => {
                  const pv = document.getElementById('performanceView');
                  let card = document.getElementById('performanceScalingCard');
                  if (!card) {
                    card = document.createElement('div');
                    card.id = 'performanceScalingCard';
                    card.className = 'split-card scaling-charts-card';
                    pv.querySelector('.usage-inner').appendChild(card);
                  }
                  window.WolfeDenScalingCharts.mountTo(card);
                }"""
            )
            page.wait_for_selector('#performanceScalingCard [data-chart-expand="timeline"]', state="visible", timeout=10000)
            page.locator('#performanceScalingCard [data-chart-expand="timeline"]').click()
            page.wait_for_selector("#chartLightboxModal.open", state="visible", timeout=10000)
            page.keyboard.press("Escape")
            page.wait_for_selector("#chartLightboxModal.open", state="detached", timeout=5000)

            # 6. Narrow viewport (390x844) layout fits cleanly without horizontal overflow
            page.set_viewport_size({"width": 390, "height": 844})
            page.evaluate("() => { const r = document.getElementById('appRoot'); if (r) r.classList.add('sidebar-collapsed'); }")
            page.locator('#usageScalingCard [data-chart-expand="timeline"]').click()
            page.wait_for_selector("#chartLightboxModal.open", state="visible", timeout=10000)
            narrow_box = page.locator("#chartLightboxModal .chart-lightbox-dialog").bounding_box()
            self.assertIsNotNone(narrow_box)
            self.assertLessEqual(narrow_box["width"], 390, f"[{theme}] narrow modal overflowed viewport: {narrow_box}")
            page.keyboard.press("Escape")
            page.wait_for_selector("#chartLightboxModal.open", state="detached", timeout=5000)

            browser.close()

        self.assertEqual(console_errors, [], f"[{theme}] unexpected console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"[{theme}] unexpected page errors: {page_errors}")

    def test_chart_lightbox_dark_theme(self) -> None:
        self._run_theme_suite("dark")

    def test_chart_lightbox_light_theme(self) -> None:
        self._run_theme_suite("light")


if __name__ == "__main__":
    unittest.main()
