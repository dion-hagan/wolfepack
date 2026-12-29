"""Static contract + live Playwright E2E tests for wp-l4a.7.

Covers CEO P1 request brg_c66424e02a:
  - Bigger left-sidebar PFPs (36px top-level, 26px child Beta/Pup rows)
  - Unclipped presence rings on .td-avatar-wrap.has-aspfp-img
  - pbakaus/impeccable 5-dimension audit fixes (A11y, Performance, Theming,
    Responsive Design, Implementation Integrity)
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover - optional dependency
    sync_playwright = None

REPO_ROOT = Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
for _p in (str(REPO_ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import server as _server  # noqa: E402
CSS_POLISH = WOLFEDEN_DIR / "css" / "sidebar-impeccable-polish.css"
JS_POLISH = WOLFEDEN_DIR / "js" / "sidebar-impeccable-polish.js"
ALPHA_CSS = WOLFEDEN_DIR / "css" / "alpha-self-pfp.css"
ALPHA_JS = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
EMOJI_CSS = WOLFEDEN_DIR / "css" / "emoji-pfp-picker.css"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
AUDIT_MD = REPO_ROOT / "docs" / "audits" / "sidebar-impeccable-audit-2026-12-29.md"

_PW_BROWSER_MISSING = None


def _playwright_browser_missing() -> bool:
    """True only when headless chromium executable itself is not installed."""
    global _PW_BROWSER_MISSING
    if _PW_BROWSER_MISSING is None:
        if sync_playwright is None:
            _PW_BROWSER_MISSING = True
        else:
            try:
                with sync_playwright() as pw:
                    _isolation.launch_chromium_hermetic(pw, headless=True).close()
                _PW_BROWSER_MISSING = False
            except Exception as exc:
                _PW_BROWSER_MISSING = "Executable doesn't exist" in str(exc)
    return _PW_BROWSER_MISSING


class TestSidebarImpeccableStaticContracts(unittest.TestCase):
    def test_polish_css_token_pure_and_zero_cdn(self):
        text = CSS_POLISH.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", text), "Found hardcoded hex color literal")
        self.assertIsNone(re.search(r"\brgba?\s*\(", text), "Found hardcoded rgb()/rgba() color literal")
        self.assertIsNone(re.search(r"https?://", text), "Found external CDN/URL in polish CSS")
        self.assertIn("color-mix(in srgb,", text)
        self.assertIn("var(--", text)

    def test_polish_css_sizes_a11y_perf_responsive(self):
        text = CSS_POLISH.read_text(encoding="utf-8")
        self.assertIn("width: 36px;", text)
        self.assertIn("height: 36px;", text)
        self.assertIn("width: 26px;", text)
        self.assertIn("height: 26px;", text)
        self.assertIn(":focus-visible", text)
        self.assertIn("@media (prefers-reduced-motion: reduce)", text)
        self.assertIn("@keyframes tdPresenceRingCompositor", text)
        self.assertIn("contain: layout style", text)
        self.assertIn("min-height: 44px;", text)
        self.assertIn("overflow: visible !important;", text)

    def test_alpha_and_emoji_pfp_fixes(self):
        alpha_css = ALPHA_CSS.read_text(encoding="utf-8")
        self.assertRegex(
            alpha_css,
            r"\.td-avatar-wrap\.has-aspfp-img\s*\{[^}]*overflow:\s*visible\s*!important;",
        )
        self.assertIn("object-position: center 20%;", alpha_css)

        alpha_js = ALPHA_JS.read_text(encoding="utf-8")
        self.assertIn('img.setAttribute("decoding", "async");', alpha_js)

        emoji_css = EMOJI_CSS.read_text(encoding="utf-8")
        self.assertRegex(emoji_css, r"\.epfp-sidebar-avatar\s*\{[^}]*width:\s*36px;")
        self.assertRegex(emoji_css, r"\.epfp-sidebar-avatar\s*\{[^}]*height:\s*36px;")

    def test_polish_js_safe_and_valid_syntax(self):
        js = JS_POLISH.read_text(encoding="utf-8")
        self.assertNotIn(".innerHTML", js)
        self.assertNotIn(".outerHTML", js)
        self.assertNotIn("document.write(", js)
        self.assertIn('setMissingAttr(searchInput, "aria-label", SEARCH_LABEL)', js)
        self.assertIn("syncSectionToggleAria", js)
        self.assertIn('setAttribute("decoding", "async")', js)

        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(JS_POLISH)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_index_html_links_and_zero_dom_loss(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/sidebar-impeccable-polish.css">', html)
        self.assertIn('<script defer src="/js/sidebar-impeccable-polish.js"></script>', html)
        for dom_id in (
            'id="projectRail"',
            'id="appSidebar"',
            'id="searchInput"',
            'id="sidebarThemeToggle"',
            'id="sessionList"',
            'id="tdFiltersToggleBtn"',
            'id="tdHubShortcuts"',
        ):
            self.assertIn(dom_id, html, f"Missing sidebar DOM id {dom_id}")

    def test_audit_report_present_with_scorecard(self):
        text = AUDIT_MD.read_text(encoding="utf-8")
        self.assertIn("Audit Health Score (Before → After)", text)
        for dim in (
            "Accessibility",
            "Performance",
            "Theming",
            "Responsive Design",
            "Implementation Integrity",
        ):
            self.assertIn(dim, text)
        self.assertIn("10/20", text)
        self.assertIn("20/20", text)


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestSidebarImpeccablePlaywrightE2E(unittest.TestCase):
    def setUp(self):
        if _playwright_browser_missing():
            self.skipTest("chromium headless shell not installed")
        self.server_mod = _server
        _isolation.reset_server_caches()
        self._patchers = []
        p_log = mock.patch.object(self.server_mod.WolfeDenHandler, "log_message", return_value=None)
        p_log.start()
        self._patchers.append(p_log)

        self.httpd = self.server_mod.WolfeDenServer(("127.0.0.1", 0), self.server_mod.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        self.pw = sync_playwright().start()
        self.browser = _isolation.launch_chromium_hermetic(self.pw, headless=True)
        self.console_errors = []

    def tearDown(self):
        try:
            self.browser.close()
        except Exception:
            pass
        try:
            self.pw.stop()
        except Exception:
            pass
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=5)
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass

    def _seed_sidebar_dom(self, page, theme: str):
        page.evaluate(
            """(theme) => {
                document.documentElement.setAttribute("data-layout", "team-den");
                document.documentElement.setAttribute("data-theme", theme);
                document.body.classList.toggle("theme-light", theme === "light");
                document.body.classList.toggle("light", theme === "light");

                const list = document.getElementById("sessionList");
                if (!list) return;
                const svgData = "data:image/svg+xml," + encodeURIComponent(
                    '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80"><rect width="80" height="80" fill="#5e8f66"/><circle cx="40" cy="30" r="18" fill="#edf3ee"/></svg>'
                );
                const section = document.createElement("div");
                section.className = "td-sidebar-section";
                section.innerHTML = `
                    <div class="td-sidebar-section-hdr">
                        <button type="button" class="td-sidebar-section-toggle">Direct <span class="td-section-count">2</span></button>
                    </div>
                    <div class="td-sidebar-section-body">
                        <div class="session-item" id="e2eTopRow">
                            <span class="td-avatar-wrap has-aspfp-img" id="e2eTopAvatar">
                                <span class="td-avatar-monogram">SP</span>
                                <img class="aspfp-img" alt="" aria-hidden="true" src="${svgData}">
                                <span class="td-presence-ring state-working" id="e2eTopRing"></span>
                            </span>
                            <div class="session-main">
                                <div class="session-title">Spruce · Very Long Sidebar Title For Overflow Checking Across Viewports</div>
                                <div class="session-preview">Impeccable sidebar polish active</div>
                            </div>
                        </div>
                        <div class="tree-children">
                            <div class="session-item" id="e2eChildRow">
                                <span class="td-avatar-wrap" id="e2eChildAvatar">
                                    <span class="td-avatar-monogram">BP</span>
                                    <span class="td-presence-ring state-online"></span>
                                </span>
                                <div class="session-main">
                                    <div class="session-title">Beta Pup · Child Thread With Long Title</div>
                                </div>
                            </div>
                        </div>
                    </div>
                `;
                list.innerHTML = "";
                list.appendChild(section);
                if (window.WolfeDenSidebarImpeccable) {
                    window.WolfeDenSidebarImpeccable.apply(document);
                }
            }""",
            theme,
        )

    def test_sidebar_responsive_themes_and_pfp_metrics(self):
        viewports = [
            ("desktop", 1360, 860, 24),
            ("ipad", 1024, 768, 24),
            ("iphone", 390, 844, 44),
        ]
        for vp_name, width, height, min_theme_h in viewports:
            for theme in ("dark", "light"):
                with self.subTest(viewport=vp_name, theme=theme):
                    ctx = self.browser.new_context(viewport={"width": width, "height": height})
                    page = ctx.new_page()
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.goto(f"http://127.0.0.1:{self.port}/", wait_until="domcontentloaded")
                    page.wait_for_selector("#appSidebar", state="attached", timeout=10000)
                    page.wait_for_function("() => Boolean(window.WolfeDenSidebarImpeccable)", timeout=8000)
                    self._seed_sidebar_dom(page, theme)
                    # On mobile viewports, open the sidebar drawer if collapsed offscreen.
                    if width <= 900:
                        page.evaluate(
                            """() => {
                                const sb = document.getElementById("appSidebar");
                                if (sb) { sb.classList.add("open"); sb.classList.add("is-open"); }
                                document.body.classList.add("sidebar-open");
                                document.body.classList.add("mobile-sidebar-open");
                            }"""
                        )
                    page.locator("#appSidebar").wait_for(state="visible", timeout=5000)

                    metrics = page.evaluate(
                        """() => {
                            const topAvatar = document.getElementById("e2eTopAvatar");
                            const childAvatar = document.getElementById("e2eChildAvatar");
                            const topRing = document.getElementById("e2eTopRing");
                            const search = document.getElementById("searchInput");
                            const themeBtnId = window.innerWidth <= 768 ? "mobileThemeToggle" : "sidebarThemeToggle";
                            const themeBtn = document.getElementById(themeBtnId);
                            const sidebar = document.getElementById("appSidebar");
                            const toggle = document.querySelector(".td-sidebar-section-toggle");
                            const img = topAvatar ? topAvatar.querySelector(".aspfp-img") : null;

                            const tr = topAvatar.getBoundingClientRect();
                            const cr = childAvatar.getBoundingClientRect();
                            const tb = themeBtn.getBoundingClientRect();

                            // Check visible interactive controls inside sidebar on desktop
                            const undersized = [];
                            const ctrls = sidebar.querySelectorAll("button, a, input, select");
                            for (const el of ctrls) {
                                const st = getComputedStyle(el);
                                if (st.display === "none" || st.visibility === "hidden") continue;
                                const r = el.getBoundingClientRect();
                                if (r.width === 0 || r.height === 0) continue;
                                if (r.width < 23.5 || r.height < 23.5) {
                                    undersized.push({ id: el.id || el.className, w: Math.round(r.width), h: Math.round(r.height) });
                                }
                            }

                            return {
                                topW: tr.width,
                                topH: tr.height,
                                topOverflow: getComputedStyle(topAvatar).overflow,
                                childW: cr.width,
                                childH: cr.height,
                                ringZ: getComputedStyle(topRing).zIndex,
                                ringAriaHidden: topRing.getAttribute("aria-hidden"),
                                imgLoading: img ? img.getAttribute("loading") : null,
                                imgDecoding: img ? img.getAttribute("decoding") : null,
                                searchAria: search ? search.getAttribute("aria-label") : "",
                                sidebarAria: sidebar ? sidebar.getAttribute("aria-label") : "",
                                toggleExpanded: toggle ? toggle.getAttribute("aria-expanded") : "",
                                themeBtnW: tb.width,
                                themeBtnH: tb.height,
                                docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                sbOverflowX: sidebar.scrollWidth - sidebar.clientWidth,
                                undersized,
                            };
                        }"""
                    )

                    self.assertGreaterEqual(metrics["topW"], 34, metrics)
                    self.assertLessEqual(metrics["topW"], 38, metrics)
                    self.assertGreaterEqual(metrics["topH"], 34, metrics)
                    self.assertLessEqual(metrics["topH"], 38, metrics)
                    self.assertEqual(metrics["topOverflow"], "visible", metrics)
                    self.assertGreaterEqual(metrics["childW"], 25, metrics)
                    self.assertLessEqual(metrics["childW"], 28, metrics)
                    self.assertGreaterEqual(metrics["childH"], 25, metrics)
                    self.assertLessEqual(metrics["childH"], 28, metrics)
                    self.assertEqual(metrics["ringAriaHidden"], "true", metrics)
                    self.assertEqual(metrics["imgLoading"], "lazy", metrics)
                    self.assertEqual(metrics["imgDecoding"], "async", metrics)
                    self.assertTrue(metrics["searchAria"], metrics)
                    self.assertTrue(metrics["sidebarAria"], metrics)
                    self.assertIn(metrics["toggleExpanded"], ("true", "false"), metrics)
                    self.assertGreaterEqual(metrics["themeBtnH"], min_theme_h - 0.5, metrics)
                    self.assertLessEqual(metrics["docOverflow"], 1, metrics)
                    self.assertLessEqual(metrics["sbOverflowX"], 1, metrics)
                    if vp_name == "desktop":
                        self.assertEqual(metrics["undersized"], [], metrics)
                    self.assertEqual(errors, [], f"Page errors on {vp_name}/{theme}: {errors}")
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
