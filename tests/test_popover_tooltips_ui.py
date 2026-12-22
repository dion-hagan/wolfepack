#!/usr/bin/env python3
"""Hermetic unit + Playwright (Dark & Light) tests for Bead wp-e3l.28.

Reusable `?` Help Popover Tooltips across Settings, Usage/Performance,
Fleet What-If, and Cron surfaces:
1. Static invariants, dark & light CSS parity across all three light-theme
   anchors, zero hardcoded timezone literals, catalog coverage of all wired
   `data-help-tip` triggers, portal markup, and `node --check` across all
   inline `<script>` blocks.
2. Pure JS helpers executed verbatim in Node.js:
   - `HELP_TOOLTIP_CATALOG`
   - `resolveHelpTooltipContent`
   - `computeHelpPopoverPosition`
   - `renderHelpTipButtonHtml`
3. Hermetic Playwright Chromium E2E tests in BOTH Dark & Light themes:
   - Settings (`#settingsView`): coverage, hover open/close, keyboard focus +
     Escape dismiss, click pin + outside click dismiss without toggling
     `#dlSolvePermsCheck`, WCAG AA contrast (>= 4.5:1) for popover & button
   - Usage (`#usageView`) & Performance (`#performanceView`): coverage across
     both split views, clicking `?` inside sortable `<th>` without triggering
     table sort, viewport clamping
   - Fleet What-If (`#fleetWhatIfDrawer`): coverage, popover z-index >= 1400
     above drawer, Escape closes ONLY popover while drawer remains open
   - Cron (`#schedulesView`): coverage, open new schedule form, click
     `cron.check_cmd`, outside-click dismiss
   - Narrow / Mobile viewport (375x667) clamping strictly inside bounds
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

MARKER_CSS = "/* --- Reusable ? Help Popover Tooltips (wp-e3l.28) --- */"
MARKER_CSS_END = "/* --- End Reusable ? Help Popover Tooltips (wp-e3l.28) --- */"
MARKER_HELPERS = "// --- Reusable ? Help Popover Pure Helpers (wp-e3l.28) ---"
MARKER_HELPERS_END = "// --- End Reusable ? Help Popover Pure Helpers (wp-e3l.28) ---"
MARKER_CTL = "// --- Reusable ? Help Popover Controller (wp-e3l.28) ---"
MARKER_CTL_END = "// --- End Reusable ? Help Popover Controller (wp-e3l.28) ---"

LIGHT_PREFIXES = (
    ':root[data-theme="light"]',
    "body.theme-light",
    "body.light",
)

FORBIDDEN_TZ_LITERALS = (
    "America/Los_Angeles",
    '"PST"',
    '"PDT"',
    '"PT"',
    "'PST'",
    "'PDT'",
    "'PT'",
)

REQUIRED_SETTINGS_KEYS = (
    "settings.direct_wake",
    "settings.tier2_vs_tier3",
    "settings.failover_trigger",
    "settings.routing_state_machine",
    "settings.offline_fallback_24h",
    "settings.offline_fallback_7d",
    "settings.est_7d_cap",
    "settings.max_running_agents",
    "settings.launch_burst_limit",
    "settings.burn_rate_alert",
    "settings.auto_compact_threshold",
    "settings.pulse_interval",
    "settings.pulse_wind_down",
    "settings.pulse_soft_grace",
    "settings.lan_bind_host",
    "settings.ngrok_static_domain",
    "settings.ngrok_oauth_gate",
)

REQUIRED_USAGE_KEYS = (
    "usage.prompt_cache_hit",
    "usage.tier_matched_claude_api",
    "usage.token_offload_split",
)

REQUIRED_PERFORMANCE_KEYS = (
    "usage.gpu_basalt_concurrency",
    "usage.kv_thrash",
    "usage.tok_s",
    "usage.pass_rate",
    "usage.block_rate",
)

REQUIRED_FLEET_KEYS = (
    "fleet.beta_leads",
    "fleet.total_pups",
    "fleet.basalt_cap",
    "fleet.spillover_chain",
    "fleet.quota_pace_headroom",
)

REQUIRED_CRON_KEYS = (
    "cron.schedule_jitter_exact",
    "cron.check_cmd",
    "cron.zero_token_skip",
    "cron.manual_run_now",
)


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    assert text.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert text.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _run_node(script_text: str, filename: str = "test_wp_e3l_28.js") -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wp-e3l-28-node-", ignore_cleanup_errors=True) as td:
        script_path = pathlib.Path(td) / filename
        script_path.write_text(script_text, encoding="utf-8", newline="\n")
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )


# ---------------------------------------------------------------------------
# Group 1: Static Invariants, Coverage, Hygiene & Syntax Check
# ---------------------------------------------------------------------------


class TestPopoverTooltipsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.css_src = _extract_block(cls.html, MARKER_CSS, MARKER_CSS_END)
        cls.helpers_src = _extract_block(cls.html, MARKER_HELPERS, MARKER_HELPERS_END)
        cls.ctl_src = _extract_block(cls.html, MARKER_CTL, MARKER_CTL_END)

    def test_file_hygiene_and_node_check(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available on PATH")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        combined = "\n;\n".join(scripts)
        with tempfile.TemporaryDirectory(prefix="wp-e3l-28-check-", ignore_cleanup_errors=True) as td:
            p = pathlib.Path(td) / "inline_scripts.js"
            p.write_text(combined, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_markers_unique_and_ordered(self) -> None:
        css_start = self.html.index(MARKER_CSS)
        css_end = self.html.index(MARKER_CSS_END)
        helpers_start = self.html.index(MARKER_HELPERS)
        helpers_end = self.html.index(MARKER_HELPERS_END)
        ctl_start = self.html.index(MARKER_CTL)
        ctl_end = self.html.index(MARKER_CTL_END)
        self.assertLess(css_start, css_end)
        self.assertLess(css_end, helpers_start)
        self.assertLess(helpers_start, helpers_end)
        self.assertLess(helpers_end, ctl_start)
        self.assertLess(ctl_start, ctl_end)

    def test_light_theme_parity(self) -> None:
        for prefix in LIGHT_PREFIXES:
            self.assertIn(prefix, self.css_src, f"missing light-theme selector: {prefix}")
        for tok in (
            "--help-tip-bg:",
            "--help-tip-border:",
            "--help-tip-title:",
            "--help-tip-text:",
            "--help-tip-muted:",
            "--help-btn-bg:",
            "--help-btn-border:",
            "--help-btn-fg:",
        ):
            self.assertGreaterEqual(
                self.css_src.count(tok),
                2,
                f"expected dark + light definitions for token {tok}",
            )

    def test_pure_helpers_dom_free_and_no_hardcoded_tz(self) -> None:
        for forbidden_re in (
            r"\bdocument\s*\.",
            r"\bwindow\.[A-Za-z_$]",
            r"\blocalStorage\b",
            r"\bgetElementById\b",
            r"\bfetch\s*\(",
        ):
            self.assertIsNone(
                re.search(forbidden_re, self.helpers_src),
                f"pure helpers must be DOM-free (matched {forbidden_re!r})",
            )
        for tz_lit in FORBIDDEN_TZ_LITERALS:
            self.assertNotIn(tz_lit, self.helpers_src, f"forbidden TZ literal in helpers: {tz_lit}")
            self.assertNotIn(tz_lit, self.ctl_src, f"forbidden TZ literal in controller: {tz_lit}")

    def test_portal_markup(self) -> None:
        m = re.search(r'<div[^>]*\bid="wolfedenHelpPopover"[^>]*>', self.html)
        self.assertIsNotNone(m, "portal #wolfedenHelpPopover must exist in index.html")
        tag = m.group(0)
        self.assertIn('role="tooltip"', tag)
        self.assertIn('aria-hidden="true"', tag)
        for child_id in (
            "wolfedenHelpPopoverTitle",
            "wolfedenHelpPopoverSurface",
            "wolfedenHelpPopoverBody",
            "wolfedenHelpPopoverMeta",
        ):
            self.assertEqual(self.html.count(f'id="{child_id}"'), 1, f"expected unique id={child_id!r}")

    def test_wired_keys_exist_in_catalog_and_cover_all_surfaces(self) -> None:
        catalog_keys = set(
            re.findall(r'^\s*"((?:settings|usage|fleet|cron)\.[a-z0-9_]+)"\s*:\s*\{', self.helpers_src, re.M)
        )
        # Scan HTML markup outside inline <script> blocks AND dynamic
        # renderHelpTipButtonHtml("...") calls inside <script> blocks.
        html_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", self.html, flags=re.S)
        wired_html_keys = re.findall(r'data-help-tip="([^"]+)"', html_no_scripts)
        wired_dynamic_keys = re.findall(r'renderHelpTipButtonHtml\(\s*["\']([^"\']+)["\']', self.html)
        wired_keys = wired_html_keys + wired_dynamic_keys
        self.assertGreaterEqual(
            len(wired_keys),
            35,
            f"expected >= 35 wired data-help-tip controls across 4 surfaces, got {len(wired_keys)}",
        )
        unknown = [k for k in wired_keys if k not in catalog_keys]
        self.assertEqual(unknown, [], f"wired data-help-tip keys missing from catalog: {unknown}")
        self.assertGreaterEqual(len(wired_dynamic_keys), 1, "expected dynamic renderHelpTipButtonHtml call sites")

        # Verify no .help-tip-btn is nested inside a <label> element (HTML5 validity)
        nested_in_label = [
            m.group(0)[:120]
            for m in re.finditer(r"<label\b[^>]*>(.*?)</label>", html_no_scripts, flags=re.S)
            if 'class="help-tip-btn"' in m.group(1)
        ]
        self.assertEqual(nested_in_label, [], f"help-tip-btn must not be nested inside <label>: {nested_in_label}")

        wired_set = set(wired_keys)
        for prefix in ("settings.", "usage.", "fleet.", "cron."):
            matching = [k for k in wired_set if k.startswith(prefix)]
            self.assertTrue(matching, f"expected wired controls for prefix {prefix!r}")


# ---------------------------------------------------------------------------
# Group 2: Pure JS Helpers Executed Verbatim in Node.js
# ---------------------------------------------------------------------------

_JS_HELPER_TESTS = r"""
const assert = require("assert");

// 1. HELP_TOOLTIP_CATALOG invariants
const keys = Object.keys(HELP_TOOLTIP_CATALOG);
assert.ok(keys.length >= 30, `expected >= 30 catalog keys, got ${keys.length}`);
const surfaces = new Set();
for (const k of keys) {
  const entry = HELP_TOOLTIP_CATALOG[k];
  assert.ok(entry && typeof entry === "object", `invalid entry for ${k}`);
  assert.ok(String(entry.title || "").trim().length > 0, `empty title for ${k}`);
  assert.ok(String(entry.surface || "").trim().length > 0, `empty surface for ${k}`);
  assert.ok(String(entry.body || "").trim().length > 0, `empty body for ${k}`);
  surfaces.add(entry.surface);
}
for (const s of ["Settings", "Usage", "Performance", "Fleet", "Cron"]) {
  assert.ok(surfaces.has(s), `missing surface ${s} in HELP_TOOLTIP_CATALOG`);
}

// 2. resolveHelpTooltipContent
const known = resolveHelpTooltipContent("settings.direct_wake", {
  title: "Fallback Title",
  body: "Fallback Body",
});
assert.ok(known, "known key must resolve");
assert.strictEqual(known.key, "settings.direct_wake");
assert.strictEqual(known.surface, "Settings");
assert.strictEqual(known.title, HELP_TOOLTIP_CATALOG["settings.direct_wake"].title);
assert.strictEqual(known.body, HELP_TOOLTIP_CATALOG["settings.direct_wake"].body);

const fallback = resolveHelpTooltipContent("unknown.custom_key", {
  title: "Inline Title",
  surface: "Custom",
  body: "Inline explanation.",
  meta: "Extra detail.",
});
assert.deepStrictEqual(fallback, {
  key: "unknown.custom_key",
  title: "Inline Title",
  surface: "Custom",
  body: "Inline explanation.",
  meta: "Extra detail.",
});

assert.strictEqual(resolveHelpTooltipContent("unknown.empty_key", {}), null);
assert.strictEqual(resolveHelpTooltipContent("", { title: "Only Title", body: "   " }), null);

// 3. computeHelpPopoverPosition
// Default "top" placement when room above exists
const posTop = computeHelpPopoverPosition(
  { top: 300, left: 400, right: 418, bottom: 318, width: 18, height: 18 },
  { width: 260, height: 110 },
  { width: 1280, height: 800 },
  { gap: 8, margin: 12 }
);
assert.strictEqual(posTop.placement, "top");
assert.strictEqual(posTop.top, 300 - 110 - 8);
assert.ok(posTop.arrowLeft >= 14 && posTop.arrowLeft <= 260 - 14);

// Flip to "bottom" when anchor is near top edge (top: 10)
const posBottom = computeHelpPopoverPosition(
  { top: 10, left: 400, right: 418, bottom: 28, width: 18, height: 18 },
  { width: 260, height: 110 },
  { width: 1280, height: 800 },
  { gap: 8, margin: 12 }
);
assert.strictEqual(posBottom.placement, "bottom");
assert.strictEqual(posBottom.top, 28 + 8);
assert.ok(posBottom.arrowLeft >= 14 && posBottom.arrowLeft <= 260 - 14);

// Clamp horizontal left edge (left: 4)
const posLeftEdge = computeHelpPopoverPosition(
  { top: 300, left: 4, right: 22, bottom: 318, width: 18, height: 18 },
  { width: 260, height: 110 },
  { width: 1280, height: 800 },
  { gap: 8, margin: 12 }
);
assert.strictEqual(posLeftEdge.left, 12);
assert.ok(posLeftEdge.arrowLeft >= 14 && posLeftEdge.arrowLeft <= 260 - 14);

// Clamp horizontal right edge (left: viewport.width - 20)
const posRightEdge = computeHelpPopoverPosition(
  { top: 300, left: 1260, right: 1278, bottom: 318, width: 18, height: 18 },
  { width: 260, height: 110 },
  { width: 1280, height: 800 },
  { gap: 8, margin: 12 }
);
assert.strictEqual(posRightEdge.left, 1280 - 260 - 12);
assert.ok(posRightEdge.arrowLeft >= 14 && posRightEdge.arrowLeft <= 260 - 14);

// Narrow mobile viewport (375x667) clamping
const popW = 330;
const popH = 140;
const mobileVp = { width: 375, height: 667 };
for (const anchor of [
  { top: 4, left: 2, right: 20, bottom: 22, width: 18, height: 18 },
  { top: 4, left: 350, right: 368, bottom: 22, width: 18, height: 18 },
  { top: 640, left: 350, right: 368, bottom: 658, width: 18, height: 18 },
  { top: 640, left: 2, right: 20, bottom: 658, width: 18, height: 18 },
]) {
  const mp = computeHelpPopoverPosition(anchor, { width: popW, height: popH }, mobileVp, { gap: 8, margin: 12 });
  assert.ok(mp.left >= 0 && mp.left + popW <= mobileVp.width, `mobile X out of bounds: ${JSON.stringify(mp)}`);
  assert.ok(mp.top >= 0 && mp.top + popH <= mobileVp.height, `mobile Y out of bounds: ${JSON.stringify(mp)}`);
  assert.ok(mp.arrowLeft >= 14 && mp.arrowLeft <= popW - 14, `mobile arrowLeft out of bounds: ${JSON.stringify(mp)}`);
}

// 4. renderHelpTipButtonHtml + XSS escaping
const normalHtml = renderHelpTipButtonHtml("settings.direct_wake");
assert.ok(normalHtml.startsWith('<button type="button" class="help-tip-btn" data-help-tip="settings.direct_wake"'));
assert.ok(normalHtml.includes('aria-label="Help: Direct-Wake Policy"'));
assert.ok(normalHtml.endsWith('aria-expanded="false">?</button>'));

const xssKey = 'x" onmouseover="alert(1)<script>';
const xssLabel = `<b>Bad</b> 'label' & "quote"`;
const xssHtml = renderHelpTipButtonHtml(xssKey, { label: xssLabel });
assert.ok(!xssHtml.includes("<script>"), "raw <script> must be escaped");
assert.ok(!xssHtml.includes("<b>"), "raw <b> must be escaped");
assert.ok(xssHtml.includes("&lt;script&gt;"));
assert.ok(xssHtml.includes("&quot;"));
assert.ok(xssHtml.includes("&amp;"));
assert.ok(xssHtml.includes("&#39;"));
assert.ok(xssHtml.startsWith('<button type="button" class="help-tip-btn" data-help-tip="'));
assert.ok(xssHtml.endsWith('aria-expanded="false">?</button>'));

console.log("WP_E3L_28_HELPERS_OK");
"""


class TestPopoverTooltipsNodeUnit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        cls.helpers_src = _extract_block(html, MARKER_HELPERS, MARKER_HELPERS_END)

    def test_pure_helpers_in_node(self) -> None:
        proc = _run_node(self.helpers_src + "\n" + _JS_HELPER_TESTS, "wp_e3l_28_helpers.js")
        self.assertEqual(
            proc.returncode,
            0,
            f"Node unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("WP_E3L_28_HELPERS_OK", proc.stdout)


# ---------------------------------------------------------------------------
# Group 3: Hermetic Playwright E2E Suite (Dark & Light Themes)
# ---------------------------------------------------------------------------

_JS_CONTRAST_HELPER = """
() => {
  function parseRgba(str) {
    const m = /rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/.exec(str || "");
    if (!m) return [0, 0, 0, 0];
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  }
  function blend(fg, bg) {
    const a = fg[3];
    return [
      fg[0] * a + bg[0] * (1 - a),
      fg[1] * a + bg[1] * (1 - a),
      fg[2] * a + bg[2] * (1 - a),
      1,
    ];
  }
  function effectiveBg(el) {
    const chain = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const bg = parseRgba(getComputedStyle(cur).backgroundColor);
      if (bg[3] > 0) chain.push(bg);
      if (bg[3] >= 0.999) break;
      cur = cur.parentElement;
    }
    const isLight = document.documentElement.getAttribute("data-theme") === "light"
      || document.body.classList.contains("theme-light")
      || document.body.classList.contains("light");
    let eff = isLight ? [250, 246, 240, 1] : [18, 15, 13, 1];
    for (let i = chain.length - 1; i >= 0; i--) {
      eff = blend(chain[i], eff);
    }
    return eff;
  }
  function relLum(rgb) {
    const a = [rgb[0], rgb[1], rgb[2]].map((v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
  }
  function contrastRatio(el, bgOverride) {
    const bg = bgOverride || effectiveBg(el);
    const fgRaw = parseRgba(getComputedStyle(el).color);
    const fg = fgRaw[3] < 0.999 ? blend(fgRaw, bg) : fgRaw;
    const l1 = relLum(fg);
    const l2 = relLum(bg);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }

  const pop = document.getElementById("wolfedenHelpPopover");
  const popBg = effectiveBg(pop);
  const titleEl = document.getElementById("wolfedenHelpPopoverTitle");
  const surfaceEl = document.getElementById("wolfedenHelpPopoverSurface");
  const bodyEl = document.getElementById("wolfedenHelpPopoverBody");
  const metaEl = document.getElementById("wolfedenHelpPopoverMeta");
  const btnEl = document.querySelector('#settingsView .help-tip-btn[data-help-tip="settings.direct_wake"]');

  const surfaceVisible = surfaceEl && getComputedStyle(surfaceEl).display !== "none" && (surfaceEl.textContent || "").trim().length > 0;
  const metaVisible = metaEl && getComputedStyle(metaEl).display !== "none" && (metaEl.textContent || "").trim().length > 0;
  return {
    title: contrastRatio(titleEl, popBg),
    surfaceVisible,
    surface: surfaceVisible ? contrastRatio(surfaceEl, null) : null,
    body: contrastRatio(bodyEl, popBg),
    metaVisible,
    meta: metaVisible ? contrastRatio(metaEl, popBg) : null,
    button: contrastRatio(btnEl, null),
  };
}
"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestPopoverTooltipsPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium verification across all 4 surfaces in Dark & Light themes."""

    def _assert_popover_in_viewport(self, page, label: str) -> dict:
        bounds = page.evaluate(
            """() => {
              const pop = document.getElementById("wolfedenHelpPopover");
              const r = pop.getBoundingClientRect();
              return {
                left: r.left,
                top: r.top,
                right: r.right,
                bottom: r.bottom,
                width: r.width,
                height: r.height,
                vw: window.innerWidth,
                vh: window.innerHeight,
              };
            }"""
        )
        self.assertGreater(bounds["width"], 0, f"{label}: popover width must be > 0")
        self.assertGreater(bounds["height"], 0, f"{label}: popover height must be > 0")
        self.assertGreaterEqual(bounds["left"], 0, f"{label}: left clipped: {bounds}")
        self.assertGreaterEqual(bounds["top"], 0, f"{label}: top clipped: {bounds}")
        self.assertLessEqual(bounds["right"], bounds["vw"], f"{label}: right clipped: {bounds}")
        self.assertLessEqual(bounds["bottom"], bounds["vh"], f"{label}: bottom clipped: {bounds}")
        return bounds

    def _run_theme_suite(self, theme: str) -> None:
        page_errors: list[str] = []
        console_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 860})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )

            try:
                page.goto(self.base_url, wait_until="domcontentloaded")
                # wp-06a.22: the Performance/Schedule nav items sit behind the
                # collapsible Agent Ops group in Standard mode; Power User keeps
                # the whole command sidebar expanded for this walkthrough.
                page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")
                page.wait_for_selector('.nav-tab[data-view="settings"]', state="visible", timeout=15000)

                if theme == "light":
                    is_light = page.evaluate(
                        """() => document.documentElement.getAttribute("data-theme") === "light"
                            || document.body.classList.contains("theme-light")
                            || document.body.classList.contains("light")"""
                    )
                    self.assertTrue(is_light, "light theme must be active")

                # -----------------------------------------------------------
                # 1. Settings (#settingsView)
                # -----------------------------------------------------------
                page.click('.nav-tab[data-view="settings"]')
                page.wait_for_selector("#settingsView", state="visible", timeout=10000)

                settings_btn_count = page.locator("#settingsView .help-tip-btn").count()
                self.assertGreaterEqual(
                    settings_btn_count,
                    15,
                    f"[{theme}] expected >= 15 .help-tip-btn inside #settingsView, got {settings_btn_count}",
                )
                for key in REQUIRED_SETTINGS_KEYS:
                    self.assertGreaterEqual(
                        page.locator(f'#settingsView .help-tip-btn[data-help-tip="{key}"]').count(),
                        1,
                        f"[{theme}] missing Settings tooltip button {key}",
                    )

                # Hover open & close on settings.direct_wake
                direct_wake_btn = page.locator('#settingsView .help-tip-btn[data-help-tip="settings.direct_wake"]')
                direct_wake_btn.scroll_into_view_if_needed()
                direct_wake_btn.hover()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)

                hover_state = page.evaluate(
                    """() => {
                      const pop = document.getElementById("wolfedenHelpPopover");
                      const btn = document.querySelector('#settingsView .help-tip-btn[data-help-tip="settings.direct_wake"]');
                      return {
                        title: document.getElementById("wolfedenHelpPopoverTitle").textContent,
                        body: document.getElementById("wolfedenHelpPopoverBody").textContent,
                        ariaHidden: pop.getAttribute("aria-hidden"),
                        ariaExpanded: btn.getAttribute("aria-expanded"),
                        ariaDescribedBy: btn.getAttribute("aria-describedby"),
                      };
                    }"""
                )
                self.assertEqual(hover_state["title"], "Direct-Wake Policy")
                self.assertIn("Den Lead", hover_state["body"])
                self.assertEqual(hover_state["ariaHidden"], "false")
                self.assertEqual(hover_state["ariaExpanded"], "true")
                self.assertEqual(hover_state["ariaDescribedBy"], "wolfedenHelpPopover")

                # WCAG AA contrast (>= 4.5:1) in computed styles while popover & meta are visible
                ratios = page.evaluate(_JS_CONTRAST_HELPER)
                self.assertTrue(ratios["surfaceVisible"], f"[{theme}] expected surface badge visible for contrast check")
                self.assertTrue(ratios["metaVisible"], f"[{theme}] expected popover meta visible for contrast check")
                self.assertGreaterEqual(ratios["title"], 4.5, f"[{theme}] title contrast too low: {ratios}")
                self.assertGreaterEqual(ratios["surface"], 4.5, f"[{theme}] surface badge contrast too low: {ratios}")
                self.assertGreaterEqual(ratios["body"], 4.5, f"[{theme}] body contrast too low: {ratios}")
                self.assertGreaterEqual(ratios["meta"], 4.5, f"[{theme}] meta contrast too low: {ratios}")
                self.assertGreaterEqual(ratios["button"], 4.5, f"[{theme}] button contrast too low: {ratios}")

                # Hover-open -> Escape dismiss must close and STAY closed (must not re-open via focusin)
                page.keyboard.press("Escape")
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )
                page.wait_for_timeout(150)
                self.assertFalse(
                    page.evaluate('() => document.getElementById("wolfedenHelpPopover").classList.contains("is-open")'),
                    f"[{theme}] hover-open Escape re-opened popover via focusin",
                )
                self.assertEqual(direct_wake_btn.get_attribute("aria-expanded"), "false")

                # Re-hover then move mouse away -> popover closes cleanly
                page.mouse.move(5, 5)
                direct_wake_btn.hover()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                page.mouse.move(5, 5)
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )

                # Keyboard focus open & Escape dismiss on settings.pulse_interval
                pulse_btn = page.locator('#settingsView .help-tip-btn[data-help-tip="settings.pulse_interval"]')
                pulse_btn.scroll_into_view_if_needed()
                pulse_btn.focus()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                self.assertEqual(pulse_btn.get_attribute("aria-expanded"), "true")

                page.keyboard.press("Escape")
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )
                self.assertEqual(pulse_btn.get_attribute("aria-expanded"), "false")

                # Click/tap pin + outside click dismiss + no accidental #dlSolvePermsCheck toggle
                tier_btn = page.locator('#settingsView .help-tip-btn[data-help-tip="settings.tier2_vs_tier3"]')
                tier_btn.scroll_into_view_if_needed()
                checked_before = page.locator("#dlSolvePermsCheck").is_checked()
                tier_btn.click()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                # Moving mouse away must NOT dismiss a pinned popover
                page.mouse.move(5, 5)
                page.wait_for_timeout(260)
                self.assertTrue(
                    page.evaluate('() => document.getElementById("wolfedenHelpPopover").classList.contains("is-open")'),
                    f"[{theme}] pinned popover closed on mouse leave",
                )
                self.assertEqual(
                    page.locator("#dlSolvePermsCheck").is_checked(),
                    checked_before,
                    f"[{theme}] clicking ? next to checkbox must not toggle #dlSolvePermsCheck",
                )

                # Outside click on empty heading dismisses popover
                page.locator("#settingsView h1").scroll_into_view_if_needed()
                page.locator("#settingsView h1").click()
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )

                # -----------------------------------------------------------
                # 2a. Usage (#usageView)
                # -----------------------------------------------------------
                page.click('.nav-tab[data-view="command"]')
                page.wait_for_selector('.command-nav-item[data-view="usage"]', state="visible", timeout=10000)
                page.click('.command-nav-item[data-view="usage"]')
                page.wait_for_selector("#usageView", state="visible", timeout=10000)

                for key in REQUIRED_USAGE_KEYS:
                    self.assertGreaterEqual(
                        page.locator(f'#usageView .help-tip-btn[data-help-tip="{key}"]').count(),
                        1,
                        f"[{theme}] missing Usage tooltip button {key}",
                    )

                cache_btn = page.locator('#usageView .help-tip-btn[data-help-tip="usage.prompt_cache_hit"]')
                cache_btn.scroll_into_view_if_needed()
                cache_btn.click()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                self._assert_popover_in_viewport(page, f"[{theme}] usage.prompt_cache_hit")
                page.keyboard.press("Escape")
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )

                # -----------------------------------------------------------
                # 2b. Performance (#performanceView)
                # -----------------------------------------------------------
                page.wait_for_selector('.command-nav-item[data-view="performance"]', state="visible", timeout=10000)
                page.click('.command-nav-item[data-view="performance"]')
                page.wait_for_selector("#performanceView", state="visible", timeout=10000)

                for key in REQUIRED_PERFORMANCE_KEYS:
                    self.assertGreaterEqual(
                        page.locator(f'#performanceView .help-tip-btn[data-help-tip="{key}"]').count(),
                        1,
                        f"[{theme}] missing Performance tooltip button {key}",
                    )

                # Clicking `?` inside sortable <th> opens popover & does NOT trigger table sort click
                page.evaluate(
                    """() => {
                      window.__sortClickCount = 0;
                      const wrap = document.getElementById("packAnalyticsTableWrap");
                      if (wrap) {
                        wrap.addEventListener("click", (ev) => {
                          if (ev.target && ev.target.closest(".pack-sortable-th")) {
                            window.__sortClickCount += 1;
                          }
                        });
                      }
                    }"""
                )
                tok_btn = page.locator('#performanceView .help-tip-btn[data-help-tip="usage.tok_s"]')
                tok_btn.scroll_into_view_if_needed()
                tok_btn.click()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                sort_clicks = page.evaluate("() => window.__sortClickCount")
                self.assertEqual(sort_clicks, 0, f"[{theme}] clicking ? inside sortable <th> triggered sort click")
                self._assert_popover_in_viewport(page, f"[{theme}] usage.tok_s")
                page.keyboard.press("Escape")
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )

                # -----------------------------------------------------------
                # 3. Fleet What-If (#fleetWhatIfDrawer)
                # -----------------------------------------------------------
                whatif_btn = page.locator("#performanceView #usageFleetWhatIfBtn")
                whatif_btn.scroll_into_view_if_needed()
                whatif_btn.click()
                page.wait_for_selector("#fleetWhatIfDrawer.open", state="visible", timeout=10000)

                for key in REQUIRED_FLEET_KEYS:
                    self.assertGreaterEqual(
                        page.locator(f'#fleetWhatIfDrawer .help-tip-btn[data-help-tip="{key}"]').count(),
                        1,
                        f"[{theme}] missing Fleet What-If tooltip button {key}",
                    )

                basalt_btn = page.locator('#fleetWhatIfDrawer .help-tip-btn[data-help-tip="fleet.basalt_cap"]')
                basalt_btn.scroll_into_view_if_needed()
                basalt_btn.click()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)

                pop_z = page.evaluate(
                    """() => {
                      const pop = document.getElementById("wolfedenHelpPopover");
                      const z = parseInt(getComputedStyle(pop).zIndex || "0", 10);
                      return Number.isFinite(z) ? z : 0;
                    }"""
                )
                self.assertGreaterEqual(pop_z, 1400, f"[{theme}] popover z-index must be >= 1400, got {pop_z}")
                self._assert_popover_in_viewport(page, f"[{theme}] fleet.basalt_cap")

                # Escape closes ONLY the popover; #fleetWhatIfDrawer stays open
                page.keyboard.press("Escape")
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )
                drawer_still_open = page.evaluate(
                    '() => document.getElementById("fleetWhatIfDrawer").classList.contains("open")'
                )
                self.assertTrue(drawer_still_open, f"[{theme}] Escape must leave #fleetWhatIfDrawer open")

                page.click("#fleetWhatIfCloseBtn")
                page.wait_for_function(
                    '() => !document.getElementById("fleetWhatIfDrawer").classList.contains("open")',
                    timeout=5000,
                )

                # -----------------------------------------------------------
                # 4. Cron (#schedulesView)
                # -----------------------------------------------------------
                page.click('.command-nav-item[data-view="schedules"]')
                page.wait_for_selector("#schedulesView", state="visible", timeout=10000)
                page.click("#toggleNewScheduleBtn")
                page.wait_for_selector("#newScheduleFormCard", state="visible", timeout=5000)

                for key in REQUIRED_CRON_KEYS:
                    self.assertGreaterEqual(
                        page.locator(f'#schedulesView .help-tip-btn[data-help-tip="{key}"]').count(),
                        1,
                        f"[{theme}] missing Cron tooltip button {key}",
                    )

                check_cmd_btn = page.locator('#schedulesView .help-tip-btn[data-help-tip="cron.check_cmd"]')
                check_cmd_btn.scroll_into_view_if_needed()
                check_cmd_btn.click()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                cron_body = page.locator("#wolfedenHelpPopoverBody").inner_text()
                self.assertIn("0-token", cron_body.lower(), f"[{theme}] unexpected cron.check_cmd body: {cron_body!r}")
                self._assert_popover_in_viewport(page, f"[{theme}] cron.check_cmd")

                # Dismiss via outside click
                page.locator("#schedulesView h2").first.click()
                page.wait_for_function(
                    '() => !document.getElementById("wolfedenHelpPopover").classList.contains("is-open")',
                    timeout=5000,
                )

                # -----------------------------------------------------------
                # 5. Narrow / Mobile Viewport Clamping (375x667)
                # -----------------------------------------------------------
                # Navigate to Settings before shrinking, then collapse the mobile
                # sidebar overlay if desktop left it expanded.
                page.click('#schedulesView [data-command-back="settings"]')
                page.wait_for_selector("#settingsView", state="visible", timeout=10000)
                page.set_viewport_size({"width": 375, "height": 667})
                page.evaluate(
                    """() => {
                      const root = document.getElementById("appRoot");
                      const bd = document.getElementById("sidebarBackdrop");
                      if (root && !root.classList.contains("sidebar-collapsed") && bd) {
                        bd.click();
                      }
                    }"""
                )
                page.wait_for_function(
                    '() => document.getElementById("appRoot").classList.contains("sidebar-collapsed")',
                    timeout=5000,
                )

                rightmost_key = page.evaluate(
                    """() => {
                      let best = null;
                      let bestRight = -1;
                      for (const btn of document.querySelectorAll("#settingsView .help-tip-btn[data-help-tip]")) {
                        const r = btn.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        if (r.right > bestRight) {
                          bestRight = r.right;
                          best = btn.getAttribute("data-help-tip");
                        }
                      }
                      return best;
                    }"""
                )
                self.assertIsNotNone(rightmost_key, f"[{theme}] no visible help-tip button found at 375x667")
                mobile_btn = page.locator(f'#settingsView .help-tip-btn[data-help-tip="{rightmost_key}"]').first
                mobile_btn.scroll_into_view_if_needed()
                mobile_btn.click()
                page.wait_for_selector("#wolfedenHelpPopover.is-open", state="visible", timeout=5000)
                mobile_bounds = self._assert_popover_in_viewport(page, f"[{theme}] mobile 375x667 {rightmost_key}")
                self.assertLessEqual(mobile_bounds["right"], 375)
                self.assertLessEqual(mobile_bounds["bottom"], 667)
            finally:
                browser.close()

        self.assertEqual(page_errors, [], f"[{theme}] unexpected pageerror(s): {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] unexpected console.error(s): {console_errors}")

    def test_popover_tooltips_e2e_dark_theme(self) -> None:
        self._run_theme_suite("dark")

    def test_popover_tooltips_e2e_light_theme(self) -> None:
        self._run_theme_suite("light")


if __name__ == "__main__":
    unittest.main()
