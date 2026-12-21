#!/usr/bin/env python3
"""Hermetic static, Node.js, and Playwright Dark/Light tests for Context Usage Pill (wp-e3l.13).

Covers:
1. Static invariants & hygiene: LF line endings, no UTF-8 BOM, removal of
   legacy inline-threshold gating, header pill and telemetry popover markup
   placement, dark/light CSS tokens, guide/glossary docs coverage, and
   ``node --check`` on every inline ``<script>`` block.
2. Node.js unit execution over verbatim ``UX Slim Chrome Pure Helpers (wp-m74)``
   extracted from ``packages/wolfeden/index.html``: ``formatExactTokenCount``,
   ``computeContextBandThresholds``, and ``classifyContextPillState``.
3. Playwright headless Chromium tests in BOTH Dark and Light themes using an
   ephemeral ``127.0.0.1:0`` static server and mocked ``/api/*`` +
   ``MockEventSource``: all context bands (0%, Green, Yellow running, Red,
   Fresh ctx), WCAG AA (>= 4.5:1) contrast, live SSE ``config`` threshold
   scaling, telemetry popover + one-click Compact, and 390x844 narrow layout.
"""
from __future__ import annotations

import datetime
import functools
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

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

_MARKER_HELPERS = "// --- UX Slim Chrome Pure Helpers (wp-m74) ---"
_MARKER_HELPERS_END = "// --- End UX Slim Chrome Pure Helpers (wp-m74) ---"

_CTX_TOKEN_NAMES = (
    "--ctx-ok-fg",
    "--ctx-ok-bg",
    "--ctx-ok-border",
    "--ctx-warn-fg",
    "--ctx-warn-bg",
    "--ctx-warn-border",
    "--ctx-danger-fg",
    "--ctx-danger-bg",
    "--ctx-danger-border",
)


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


def _element_slice(html: str, element_id: str) -> str:
    id_idx = html.index(f'id="{element_id}"')
    open_start = html.rfind("<", 0, id_idx)
    tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9-]*)", html[open_start:])
    assert tag_match, f"no opening tag found for id={element_id}"
    tag = tag_match.group(1)
    pattern = re.compile(rf"</?{re.escape(tag)}\b[^>]*>", re.I)
    depth = 1
    pos = html.index(">", id_idx) + 1
    while depth > 0:
        match = pattern.search(html, pos)
        assert match, f"unbalanced <{tag}> for id={element_id}"
        depth += -1 if match.group(0).startswith("</") else 1
        pos = match.end()
    return html[open_start:pos]


def _extract_css_block(html: str, selector_snippet: str) -> str:
    start = html.index(selector_snippet)
    brace_open = html.index("{", start)
    brace_close = html.index("}", brace_open)
    return html[start : brace_close + 1]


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


class TestContextUsagePillStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.guide_bytes = GUIDE_HTML.read_bytes()
        cls.guide_app_bytes = GUIDE_APP_JS.read_bytes()
        cls.glossary_bytes = GLOSSARY_MD.read_bytes()
        cls.index_html = cls.index_bytes.decode("utf-8")
        cls.guide_html = cls.guide_bytes.decode("utf-8")
        cls.guide_app_js = cls.guide_app_bytes.decode("utf-8")
        cls.glossary_md = cls.glossary_bytes.decode("utf-8")

    def test_file_hygiene_lf_and_no_bom(self) -> None:
        for label, raw in (
            ("packages/wolfeden/index.html", self.index_bytes),
            ("packages/wolfeden/guide.html", self.guide_bytes),
            ("packages/wolfeden/js/guide-app.js", self.guide_app_bytes),
            ("docs/glossary.md", self.glossary_bytes),
        ):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{label} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{label} must use LF line endings only")

    def test_legacy_inline_threshold_gating_removed(self) -> None:
        self.assertNotIn("UX_SLIM_CHROME_CTX_INLINE_THRESHOLD_PCT", self.index_html)
        self.assertNotIn("shouldShowInlineContextPct", self.index_html)

    def test_header_context_pill_markup_and_placement(self) -> None:
        header_start = self.index_html.index('<header class="header" id="threadHeader"')
        header_end = self.index_html.index("</header>", header_start) + len("</header>")
        header_html = self.index_html[header_start:header_end]

        right_start = header_html.index('<div class="header-right">')
        header_right = header_html[right_start:]

        ctx_btn = _element_slice(header_right, "hdrContextInline")
        self.assertTrue(ctx_btn.startswith("<button "), f"#hdrContextInline must be a <button>, got: {ctx_btn[:60]}")
        self.assertIn('aria-haspopup="dialog"', ctx_btn)
        self.assertIn('aria-controls="hdrTelemetryPopover"', ctx_btn)

        idx_pr = header_right.index('id="hdrPr"')
        idx_ctx = header_right.index('id="hdrContextInline"')
        idx_status_wrap = header_right.index('id="hdrStatusWrap"')
        self.assertLess(idx_pr, idx_ctx, "#hdrPr must precede #hdrContextInline inside .header-right")
        self.assertLess(idx_ctx, idx_status_wrap, "#hdrContextInline must precede #hdrStatusWrap")

        # Immediately adjacent sibling check (only whitespace between closing </a>/</button> and next tag).
        between = header_right[header_right.index(ctx_btn) + len(ctx_btn) : header_right.index('<div class="hdr-status-wrap" id="hdrStatusWrap">')]
        self.assertEqual(between.strip(), "", "#hdrContextInline must be immediately adjacent to #hdrStatusWrap")

    def test_telemetry_popover_footer_and_compact_btn(self) -> None:
        popover_html = _element_slice(self.index_html, "hdrTelemetryPopover")
        idx_sid = popover_html.index('id="hdrSid"')
        idx_footer = popover_html.index('id="hdrTelemetryFooter"')
        self.assertLess(idx_sid, idx_footer, "#hdrTelemetryFooter must appear after #hdrSid inside #hdrTelemetryPopover")

        footer_html = _element_slice(popover_html, "hdrTelemetryFooter")
        self.assertIn('id="hdrTelemetryCtxHint"', footer_html)
        self.assertIn('id="hdrTelemetryCompactBtn"', footer_html)

    def test_dark_and_light_css_context_tokens(self) -> None:
        dark_block = _extract_css_block(self.index_html, ":root {")
        for token in _CTX_TOKEN_NAMES:
            self.assertIn(f"{token}:", dark_block, f"dark :root missing CSS token {token}")

        light_start = self.index_html.index(':root[data-theme="light"],')
        light_brace_open = self.index_html.index("{", light_start)
        light_selector = self.index_html[light_start:light_brace_open]
        light_block = self.index_html[light_start : self.index_html.index("}", light_brace_open) + 1]
        for sel in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            self.assertIn(sel, light_selector, f"light token rule missing selector {sel}")
        for token in _CTX_TOKEN_NAMES:
            self.assertIn(f"{token}:", light_block, f"light theme block missing CSS token {token}")

    def test_docs_glossary_and_guide_coverage(self) -> None:
        self.assertIn("65%", self.glossary_md)
        self.assertIn("<40%", self.glossary_md)
        self.assertIn("40–54%", self.glossary_md)
        self.assertIn(">=55%", self.glossary_md)

        self.assertIn("65%", self.guide_html)
        self.assertIn("&lt;40", self.guide_html)
        self.assertIn("40&ndash;54", self.guide_html)
        self.assertIn("&ge;55%", self.guide_html)

        self.assertIn("65%", self.guide_app_js)
        self.assertIn("<40%", self.guide_app_js)
        self.assertIn("40-54%", self.guide_app_js)
        self.assertIn(">=55%", self.guide_app_js)

    def test_inline_scripts_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        scripts = _extract_inline_scripts(self.index_html)
        self.assertGreaterEqual(len(scripts), 1, "expected at least one inline <script> in index.html")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            for idx, body in enumerate(scripts):
                path = pathlib.Path(tmpdir) / f"inline_{idx}.js"
                path.write_text(body, encoding="utf-8", newline="\n")
                proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, f"node --check failed for inline script #{idx}:\n{proc.stderr}")


_JS_NODE_UNIT_TEST = r'''
const assert = require("assert");

// 1. formatExactTokenCount
assert.strictEqual(formatExactTokenCount(0), "0");
assert.strictEqual(formatExactTokenCount(-1), "0");
assert.strictEqual(formatExactTokenCount(-4200), "0");
assert.strictEqual(formatExactTokenCount(NaN), "0");
assert.strictEqual(formatExactTokenCount(999), "999");
assert.strictEqual(formatExactTokenCount(1000), "1,000");
assert.strictEqual(formatExactTokenCount(84200), "84,200");
assert.strictEqual(formatExactTokenCount(1000000), "1,000,000");

// 2. computeContextBandThresholds
assert.deepStrictEqual(computeContextBandThresholds(65, false), {
  compactAt: 65, yellowAt: 40, redAt: 55, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(65, true), {
  compactAt: 65, yellowAt: 35, redAt: 50, lowSpend: true,
});
assert.deepStrictEqual(computeContextBandThresholds(50, false), {
  compactAt: 50, yellowAt: 31, redAt: 42, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(75, false), {
  compactAt: 75, yellowAt: 46, redAt: 63, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(80, false), {
  compactAt: 80, yellowAt: 49, redAt: 68, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(95, false), {
  compactAt: 95, yellowAt: 58, redAt: 80, lowSpend: false,
});
// Out-of-range clamps
assert.strictEqual(computeContextBandThresholds(10, false).compactAt, 50);
assert.strictEqual(computeContextBandThresholds(120, false).compactAt, 95);
// NaN / null -> default 65
assert.deepStrictEqual(computeContextBandThresholds(NaN, false), {
  compactAt: 65, yellowAt: 40, redAt: 55, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(null, false), {
  compactAt: 65, yellowAt: 40, redAt: 55, lowSpend: false,
});

// 3. classifyContextPillState
const zeroState = classifyContextPillState({ ctxUsed: 0, ctxWin: 200000 });
assert.strictEqual(zeroState.visible, true);
assert.strictEqual(zeroState.band, "ok");
assert.strictEqual(zeroState.label, "0% ctx");
assert.ok(zeroState.title.includes("0 / 200,000 tokens (0%)"), zeroState.title);
assert.ok(zeroState.title.includes("Auto-compact at 65%"), zeroState.title);

const freshState = classifyContextPillState({ hasPendingCompaction: true, ctxUsed: 0, ctxWin: 200000 });
assert.strictEqual(freshState.visible, true);
assert.strictEqual(freshState.band, "fresh");
assert.strictEqual(freshState.label, "Fresh ctx");

// Boundary values at default 65% (band matches displayed rounded percentage)
const b394 = classifyContextPillState({ ctxPct: 39.4, ctxWin: 200000 });
assert.strictEqual(b394.band, "ok");
assert.strictEqual(b394.label, "39% ctx");
const b395 = classifyContextPillState({ ctxPct: 39.5, ctxWin: 200000 });
assert.strictEqual(b395.band, "warn");
assert.strictEqual(b395.label, "40% ctx");
const b399 = classifyContextPillState({ ctxPct: 39.9, ctxWin: 200000 });
assert.strictEqual(b399.band, "warn");
assert.strictEqual(b399.label, "40% ctx");
assert.strictEqual(classifyContextPillState({ ctxPct: 40, ctxWin: 200000 }).band, "warn");
const b544 = classifyContextPillState({ ctxPct: 54.4, ctxWin: 200000 });
assert.strictEqual(b544.band, "warn");
assert.strictEqual(b544.label, "54% ctx");
const b545 = classifyContextPillState({ ctxPct: 54.5, ctxWin: 200000 });
assert.strictEqual(b545.band, "danger");
assert.strictEqual(b545.label, "55% ctx");
const b549 = classifyContextPillState({ ctxPct: 54.9, ctxWin: 200000 });
assert.strictEqual(b549.band, "danger");
assert.strictEqual(b549.label, "55% ctx");
assert.strictEqual(classifyContextPillState({ ctxPct: 55, ctxWin: 200000 }).band, "danger");
assert.strictEqual(classifyContextPillState({ ctxPct: 65, ctxWin: 200000 }).band, "danger");

// Sub-10% rounding boundary and >=100% overflow
const b996 = classifyContextPillState({ ctxPct: 9.96, ctxWin: 200000 });
assert.strictEqual(b996.band, "ok");
assert.strictEqual(b996.label, "10% ctx");
const bOver = classifyContextPillState({ ctxUsed: 210000, ctxWin: 200000 });
assert.strictEqual(bOver.band, "danger");
assert.strictEqual(bOver.label, "105% ctx");

// Tooltip habit cues
const greenState = classifyContextPillState({ ctxPct: 25, ctxUsed: 50000, ctxWin: 200000, autoCompactEnabled: true });
assert.ok(/healthy/i.test(greenState.title), greenState.title);
const yellowState = classifyContextPillState({ ctxPct: 47, ctxUsed: 94000, ctxWin: 200000, autoCompactEnabled: true });
assert.ok(/compact now/i.test(yellowState.title), yellowState.title);
const redAutoOn = classifyContextPillState({ ctxPct: 58, ctxUsed: 116000, ctxWin: 200000, autoCompactEnabled: true });
assert.ok(/imminent auto-compact/i.test(redAutoOn.title), redAutoOn.title);
const redAutoOff = classifyContextPillState({ ctxPct: 58, ctxUsed: 116000, ctxWin: 200000, autoCompactEnabled: false });
assert.ok(/high context usage/i.test(redAutoOff.title), redAutoOff.title);
assert.ok(redAutoOff.title.includes("Auto-compact off"), redAutoOff.title);

// Proportional scaling at autoCompactThresholdPct: 80
assert.strictEqual(classifyContextPillState({ ctxPct: 48, ctxWin: 200000, autoCompactThresholdPct: 80 }).band, "ok");
assert.strictEqual(classifyContextPillState({ ctxPct: 49, ctxWin: 200000, autoCompactThresholdPct: 80 }).band, "warn");
assert.strictEqual(classifyContextPillState({ ctxPct: 68, ctxWin: 200000, autoCompactThresholdPct: 80 }).band, "danger");

// Low-Spend mode at 65%
assert.strictEqual(classifyContextPillState({ ctxPct: 36, ctxWin: 200000, autoCompactThresholdPct: 65, lowSpend: true }).band, "warn");
assert.strictEqual(classifyContextPillState({ ctxPct: 50, ctxWin: 200000, autoCompactThresholdPct: 65, lowSpend: true }).band, "danger");

// Missing telemetry
const noneState = classifyContextPillState({ ctxWin: 0, ctxUsed: 0, hasPendingCompaction: false });
assert.strictEqual(noneState.visible, false);
assert.strictEqual(noneState.band, "none");

console.log("CONTEXT_USAGE_PILL_NODE_OK");
'''


class TestContextUsagePillNode(unittest.TestCase):
    def test_pure_helpers_via_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertEqual(html.count(_MARKER_HELPERS), 1, "start marker not unique")
        self.assertEqual(html.count(_MARKER_HELPERS_END), 1, "end marker not unique")
        start = html.index(_MARKER_HELPERS)
        end = html.index(_MARKER_HELPERS_END, start)
        helpers_src = html[start:end]
        harness = "\n".join((helpers_src, _JS_NODE_UNIT_TEST))

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_ctx_pill.js"
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(runner)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"Node unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("CONTEXT_USAGE_PILL_NODE_OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestContextUsagePillPlaywright(unittest.TestCase):
    def _make_session(
        self,
        run_id: str,
        title: str,
        *,
        status: str,
        used: int,
        win: int,
        pct: float,
        has_pending_compaction: bool = False,
        age_s: int = 10,
    ) -> dict:
        now = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age_s)
        ts = now.isoformat().replace("+00:00", "Z")
        return {
            "id": f"harness:{run_id}",
            "source": "harness",
            "run_id": run_id,
            "session_id": f"sid-{run_id}-abcdef",
            "label": title,
            "title": title,
            "display_title": title,
            "status": status,
            "tier": "alpha",
            "role": "alpha",
            "provider": "claude",
            "model": "claude-opus-4-6",
            "cwd": str(ROOT),
            "updated_at": ts,
            "mtime": now.timestamp(),
            "archived": False,
            "pinned": False,
            "can_reply": True,
            "can_stop": status == "running",
            "permission_mode": "acceptEdits",
            "has_pending_compaction": has_pending_compaction,
            "stats": {
                "context_used_tokens": used,
                "context_window_tokens": win,
                "context_pct": pct,
                "total_tokens": used,
                "est_cost_usd": 0.12 if used > 0 else 0.0,
                "cache_hit_pct": 80 if used > 0 else 0,
            },
        }

    def _run_theme_flow(self, theme: str) -> None:
        httpd, port = _start_static_server()
        try:
            sessions = {
                "harness:ctx-zero": self._make_session("ctx-zero", "Thread Zero", status="done", used=0, win=200000, pct=0.0, age_s=1),
                "harness:ctx-green": self._make_session("ctx-green", "Thread Green", status="done", used=50000, win=200000, pct=25.0, age_s=2),
                "harness:ctx-yellow": self._make_session("ctx-yellow", "Thread Yellow", status="running", used=94000, win=200000, pct=47.0, age_s=3),
                "harness:ctx-red": self._make_session("ctx-red", "Thread Red", status="done", used=116000, win=200000, pct=58.0, age_s=4),
                "harness:ctx-fresh": self._make_session("ctx-fresh", "Thread Fresh", status="done", used=0, win=200000, pct=0.0, has_pending_compaction=True, age_s=5),
            }
            compact_calls: list[str] = []
            console_errors: list[str] = []
            page_errors: list[str] = []

            contrast_js = """
            (selector) => {
              const el = document.querySelector(selector);
              if (!el) return { ok: false, reason: 'missing ' + selector };
              function parseRgb(str) {
                const m = String(str || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                if (!m) return null;
                return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
              }
              function composite(fg, bg) {
                const a = fg[3];
                return [
                  fg[0] * a + bg[0] * (1 - a),
                  fg[1] * a + bg[1] * (1 - a),
                  fg[2] * a + bg[2] * (1 - a),
                  1,
                ];
              }
              function effectiveBg(node) {
                const layers = [];
                let cur = node;
                while (cur && cur.nodeType === 1) {
                  const c = parseRgb(getComputedStyle(cur).backgroundColor);
                  if (c && c[3] > 0) layers.push(c);
                  cur = cur.parentElement;
                }
                let base = [255, 255, 255, 1];
                const themeAttr = document.documentElement.getAttribute('data-theme');
                if (themeAttr === 'dark' || !themeAttr) base = [20, 17, 15, 1];
                for (let i = layers.length - 1; i >= 0; i--) base = composite(layers[i], base);
                return base;
              }
              function lum(rgb) {
                const c = rgb.slice(0, 3).map(v => {
                  const s = v / 255;
                  return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                });
                return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
              }
              const fgRaw = parseRgb(getComputedStyle(el).color);
              const bg = effectiveBg(el);
              const fg = composite(fgRaw, bg);
              const l1 = Math.max(lum(fg), lum(bg));
              const l2 = Math.min(lum(fg), lum(bg));
              const ratio = (l1 + 0.05) / (l2 + 0.05);
              return { ok: true, ratio, color: getComputedStyle(el).color, bg };
            }
            """

            def _apply_theme_js(t: str) -> str:
                is_light = "true" if t == "light" else "false"
                return (
                    f"() => {{ "
                    f"localStorage.setItem('wolfeden_theme', {json.dumps(t)}); "
                    f"document.documentElement.setAttribute('data-theme', {json.dumps(t)}); "
                    f"document.documentElement.classList.toggle('theme-light', {is_light}); "
                    f"if (document.body) {{ "
                    f"  document.body.classList.toggle('theme-light', {is_light}); "
                    f"  document.body.classList.toggle('light', {is_light}); "
                    f"}} "
                    f"}}"
                )

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.add_init_script(f"""
                    try {{
                      localStorage.setItem('wolfeden_theme', {json.dumps(theme)});
                    }} catch (_) {{}}
                    window.__mockSources = [];
                    class MockEventSource {{
                      constructor(url) {{
                        this.url = url;
                        this.listeners = {{}};
                        this.readyState = 1;
                        window.__mockSources.push(this);
                        setTimeout(() => {{ if (this.onopen) this.onopen({{}}); }}, 5);
                      }}
                      addEventListener(type, fn) {{
                        if (!this.listeners[type]) this.listeners[type] = [];
                        this.listeners[type].push(fn);
                      }}
                      removeEventListener(type, fn) {{
                        if (!this.listeners[type]) return;
                        this.listeners[type] = this.listeners[type].filter(f => f !== fn);
                      }}
                      close() {{ this.readyState = 2; }}
                      __emit(type, payload) {{
                        const list = this.listeners[type] || [];
                        const ev = {{ type, data: JSON.stringify(payload) }};
                        for (const fn of list) fn(ev);
                      }}
                    }}
                    window.EventSource = MockEventSource;
                    window.__emitSse = (type, payload) => {{
                      for (const s of window.__mockSources) {{
                        if (s.url === '/api/events') s.__emit(type, payload);
                      }}
                    }};
                """)
                page = context.new_page()
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def _route_api(route) -> None:
                    req = route.request
                    raw_path = re.sub(r"^https?://[^/]+", "", req.url).split("?")[0]
                    path = raw_path.replace("%3A", ":").replace("%3a", ":")
                    method = req.method.upper()

                    if path == "/api/config":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "default_cwd": str(ROOT),
                                "recent_cwds": [str(ROOT)],
                                "app_version": "0.0.0-test",
                                "auto_compact_enabled": True,
                                "auto_compact_threshold_pct": 65,
                            }),
                        )
                        return
                    if path == "/api/sessions":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"sessions": list(sessions.values())}),
                        )
                        return
                    if path == "/api/sessions/archive":
                        route.fulfill(status=200, content_type="application/json", body='{"ok":true,"archived":[]}')
                        return
                    m_compact = re.match(r"^/api/sessions/([^/]+)/compact$", path)
                    if m_compact and method == "POST":
                        sid = m_compact.group(1)
                        compact_calls.append(sid)
                        meta = sessions.get(sid)
                        if meta is not None:
                            meta["has_pending_compaction"] = True
                            meta["stats"]["context_used_tokens"] = 0
                            meta["stats"]["context_pct"] = 0.0
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "status": "completed", "mode": "in_place", "meta": meta}),
                        )
                        return
                    m_sess = re.match(r"^/api/sessions/([^/]+)$", path)
                    if m_sess:
                        sid = m_sess.group(1)
                        meta = sessions.get(sid)
                        if meta is not None:
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps({
                                    "meta": meta,
                                    "items": [
                                        {
                                            "kind": "assistant",
                                            "model": "claude-opus-4-6",
                                            "timestamp": meta["updated_at"],
                                            "text": f"Session {sid} ready.",
                                        }
                                    ],
                                    "total": 1,
                                }),
                            )
                            return
                    route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", _route_api)
                page.route("**/sw.js", lambda route: route.fulfill(status=200, content_type="application/javascript", body=""))
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.evaluate(_apply_theme_js(theme))

                pill = page.locator("#hdrContextInline")
                status_btn = page.locator("#hdrStatus")

                def _select_thread(tid: str) -> None:
                    row = page.locator(f'.session-item[data-id="{tid}"]')
                    row.wait_for(state="visible", timeout=10000)
                    row.click()

                def _assert_contrast(selector: str, label: str) -> None:
                    page.wait_for_timeout(150)
                    res = page.evaluate(contrast_js, selector)
                    self.assertTrue(res["ok"], f"[{theme}] {label}: {res}")
                    self.assertGreaterEqual(res["ratio"], 4.5, f"[{theme}] {label} contrast too low: {res}")

                # 1a. Initial thread: 0% ctx (visible next to #hdrStatus even at 0% and status=done)
                _select_thread("harness:ctx-zero")
                pill.wait_for(state="visible", timeout=10000)
                page.wait_for_function("() => document.getElementById('hdrContextInline').textContent.trim() === '0% ctx'")
                self.assertEqual(pill.get_attribute("data-ctx-band"), "ok")
                self.assertIn("ok", (pill.get_attribute("class") or "").split())
                pill_box = pill.bounding_box()
                status_box = status_btn.bounding_box()
                self.assertIsNotNone(pill_box)
                self.assertIsNotNone(status_box)
                assert pill_box is not None and status_box is not None
                self.assertLessEqual(pill_box["x"] + pill_box["width"], status_box["x"] + 2)
                self.assertLess(abs(pill_box["y"] - status_box["y"]), 12)
                _assert_contrast("#hdrContextInline", "0% ctx pill")

                # 1b. Green (25%, 50,000 / 200,000, done)
                _select_thread("harness:ctx-green")
                page.wait_for_function("() => document.getElementById('hdrContextInline').textContent.trim() === '25% ctx'")
                self.assertEqual(pill.get_attribute("data-ctx-band"), "ok")
                title_green = pill.get_attribute("title") or ""
                self.assertIn("50,000 / 200,000", title_green)
                self.assertIn("Auto-compact at 65%", title_green)
                _assert_contrast("#hdrContextInline", "25% green pill")

                # 1c. Yellow (47%, 94,000 / 200,000, running) — also verify disabled Compact button + Escape focus return
                _select_thread("harness:ctx-yellow")
                page.wait_for_function("() => document.getElementById('hdrContextInline').textContent.trim() === '47% ctx'")
                self.assertEqual(pill.get_attribute("data-ctx-band"), "warn")
                title_yellow = pill.get_attribute("title") or ""
                self.assertIn("94,000 / 200,000", title_yellow)
                self.assertRegex(title_yellow, r"(?i)compact now")
                self.assertIn("running", (page.locator("#hdrStatusText").text_content() or "").lower())
                _assert_contrast("#hdrContextInline", "47% yellow pill")

                popover = page.locator("#hdrTelemetryPopover")
                compact_btn = page.locator("#hdrTelemetryCompactBtn")
                pill.click()
                popover.wait_for(state="visible", timeout=5000)
                self.assertTrue(compact_btn.is_visible())
                self.assertTrue(compact_btn.is_disabled())
                self.assertEqual((compact_btn.text_content() or "").strip(), "Compact")
                self.assertIn("Wait for current turn to finish", compact_btn.get_attribute("title") or "")
                page.keyboard.press("Escape")
                page.wait_for_function("() => !document.getElementById('hdrTelemetryPopover').classList.contains('open')", timeout=5000)
                self.assertEqual(pill.get_attribute("aria-expanded"), "false")
                self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "hdrContextInline")

                # Re-open and verify click-outside dismissal
                pill.click()
                popover.wait_for(state="visible", timeout=5000)
                page.locator("#hdrTitle").click()
                page.wait_for_function("() => !document.getElementById('hdrTelemetryPopover').classList.contains('open')", timeout=5000)

                # 1d. Fresh ctx
                _select_thread("harness:ctx-fresh")
                page.wait_for_function("() => document.getElementById('hdrContextInline').textContent.trim() === 'Fresh ctx'")
                self.assertEqual(pill.get_attribute("data-ctx-band"), "fresh")
                _assert_contrast("#hdrContextInline", "Fresh ctx pill")

                # 1e. Red (58%, 116,000 / 200,000, done)
                _select_thread("harness:ctx-red")
                page.wait_for_function("() => document.getElementById('hdrContextInline').textContent.trim() === '58% ctx'")
                self.assertEqual(pill.get_attribute("data-ctx-band"), "danger")
                title_red = pill.get_attribute("title") or ""
                self.assertIn("116,000 / 200,000", title_red)
                self.assertRegex(title_red, r"(?i)imminent auto-compact")
                _assert_contrast("#hdrContextInline", "58% red pill")

                # 2. Live SSE config update (proportional scaling)
                page.wait_for_function("() => window.__mockSources.some(s => s.url === '/api/events')")
                page.evaluate("() => window.__emitSse('config', { auto_compact_threshold_pct: 85, auto_compact_enabled: true })")
                page.wait_for_function(
                    "() => document.getElementById('hdrContextInline').getAttribute('data-ctx-band') === 'warn'",
                    timeout=5000,
                )
                self.assertIn("Auto-compact at 85%", pill.get_attribute("title") or "")
                page.evaluate("() => window.__emitSse('config', { auto_compact_threshold_pct: 65, auto_compact_enabled: true })")
                page.wait_for_function(
                    "() => document.getElementById('hdrContextInline').getAttribute('data-ctx-band') === 'danger'",
                    timeout=5000,
                )

                # 3. Click #hdrContextInline -> Telemetry Popover & One-Click Compact
                pill.click()
                popover.wait_for(state="visible", timeout=5000)
                self.assertIn("open", (popover.get_attribute("class") or "").split())
                self.assertEqual(pill.get_attribute("aria-expanded"), "true")
                self.assertEqual(status_btn.get_attribute("aria-expanded"), "true")

                hint = page.locator("#hdrTelemetryCtxHint")
                self.assertIn("116,000 / 200,000", hint.text_content() or "")
                self.assertTrue(compact_btn.is_visible())
                self.assertTrue(compact_btn.is_enabled())
                self.assertIn("danger", (compact_btn.get_attribute("class") or "").split())
                self.assertEqual((compact_btn.text_content() or "").strip(), "Compact now")
                _assert_contrast("#hdrTelemetryCompactBtn", "Compact now danger button")

                compact_btn.click()
                page.wait_for_function("() => !document.getElementById('hdrTelemetryPopover').classList.contains('open')", timeout=5000)
                page.wait_for_function("() => document.getElementById('hdrContextInline').textContent.trim() === 'Fresh ctx'", timeout=5000)
                self.assertIn("harness:ctx-red", compact_calls)
                self.assertEqual(pill.get_attribute("data-ctx-band"), "fresh")

                # 4. Narrow viewport (390x844) with mobile sidebar closed
                page.set_viewport_size({"width": 390, "height": 844})
                page.evaluate("() => { const app = document.querySelector('.app'); if (app) app.classList.add('sidebar-collapsed'); const sb = document.getElementById('appSidebar'); if (sb) sb.classList.remove('mobile-open'); }")
                page.wait_for_timeout(150)
                self.assertTrue(pill.is_visible())
                narrow_pill_box = pill.bounding_box()
                self.assertIsNotNone(narrow_pill_box)
                assert narrow_pill_box is not None
                self.assertGreaterEqual(narrow_pill_box["x"], -1)
                self.assertLessEqual(narrow_pill_box["x"] + narrow_pill_box["width"], 391)

                pill.click()
                popover.wait_for(state="visible", timeout=5000)
                pop_box = popover.bounding_box()
                self.assertIsNotNone(pop_box)
                assert pop_box is not None
                self.assertGreaterEqual(pop_box["x"], 0, f"[{theme}] popover clipped left: {pop_box}")
                self.assertLessEqual(pop_box["x"] + pop_box["width"], 391, f"[{theme}] popover clipped right: {pop_box}")

                self.assertEqual(console_errors, [], f"[{theme}] unexpected console errors: {console_errors}")
                self.assertEqual(page_errors, [], f"[{theme}] unexpected page errors: {page_errors}")
                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_dark_theme_e2e(self) -> None:
        self._run_theme_flow("dark")

    def test_light_theme_e2e(self) -> None:
        self._run_theme_flow("light")


if __name__ == "__main__":
    unittest.main()
