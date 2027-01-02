"""Hermetic responsive-shell regressions for WolfeDen (wp-06a.25).

Covers the unified responsive shell introduced by
packages/wolfeden/css/responsive-shell.css and
packages/wolfeden/js/responsive-shell.js (Bead wp-06a.25, approved
architecture cmt_1ab9f6593b): unified breakpoints (Phone <=767, iPad
Portrait 768-1024, iPad Landscape 1025-1239, Desktop >=1240), compact
single-line composer + controls bottom sheet, project-rail drawer on
mobile/portrait, safe-area five-tab bottom bar, 44px touch targets, and
dark/light parity with desktop left untouched.

Static layer (always runs):
  - file hygiene (UTF-8, no BOM, LF),
  - thin <link>/<script> integration in index.html (Monolith Freeze §22),
  - existing shell DOM IDs preserved,
  - breakpoint-band rules present in the new CSS,
  - pure JS helpers + syntax gate via Node.

Browser layer (hermetic; skipped when Playwright/Chromium is unavailable):
  - the real index.html served statically from packages/wolfeden on an
    ephemeral port, rendered in headless Chromium at 390x844, 820x1180,
    900x1100, 1180x820 and 1440x900, dark and light themes.

No live-state mutation: static file serving only, throwaway browser
contexts, nothing written to WolfeDen state.
"""
from __future__ import annotations

import functools
import http.server
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SHELL_CSS = WOLFEDEN_DIR / "css" / "responsive-shell.css"
SHELL_JS = WOLFEDEN_DIR / "js" / "responsive-shell.js"

try:
    from playwright.sync_api import sync_playwright  # noqa: F401
    PLAYWRIGHT_AVAILABLE = True
except Exception:  # pragma: no cover - environment dependent
    PLAYWRIGHT_AVAILABLE = False

from tests._isolation import launch_chromium_hermetic  # noqa: E402

VIEWPORTS = [
    ("phone", 390, 844),
    ("narrow-portrait", 700, 1180),
    ("ipad-portrait", 820, 1180),
    ("ipad-narrow", 900, 1100),
    ("ipad-landscape", 1180, 820),
    ("desktop", 1440, 900),
]
PORTRAIT_VIEWPORTS = ("phone", "narrow-portrait", "ipad-portrait", "ipad-narrow")


def _extract_media_blocks(css: str, query_fragment: str) -> str:
    """Return concatenated bodies of all @media blocks matching query_fragment."""
    out: list[str] = []
    idx = 0
    while True:
        pos = css.find("@media", idx)
        if pos == -1:
            break
        brace = css.find("{", pos)
        if brace == -1:
            break
        header = css[pos:brace]
        depth = 1
        cur = brace + 1
        while cur < len(css) and depth > 0:
            ch = css[cur]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            cur += 1
        body = css[brace + 1 : cur - 1]
        if query_fragment in header:
            out.append(body)
        idx = cur
    return "\n".join(out)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


class TestResponsiveShellStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css_bytes = SHELL_CSS.read_bytes()
        cls.js_bytes = SHELL_JS.read_bytes()
        cls.css = cls.css_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")
        cls.index_text = INDEX_HTML.read_text(encoding="utf-8")

    def test_new_shell_files_hygiene_utf8_no_bom_lf(self) -> None:
        for path, raw in [(SHELL_CSS, self.css_bytes), (SHELL_JS, self.js_bytes)]:
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_index_html_links_shell_assets_with_thin_tags(self) -> None:
        # Monolith Freeze (CLAUDE.md s22): index.html carries only the thin tag lines.
        css_link = '<link rel="stylesheet" href="/css/responsive-shell.css">'
        js_tag = '<script src="/js/responsive-shell.js"></script>'
        self.assertEqual(self.index_text.count(css_link), 1, "responsive-shell.css must be linked exactly once")
        self.assertEqual(self.index_text.count(js_tag), 1, "responsive-shell.js must be loaded exactly once")
        themes_pos = self.index_text.index('<link rel="stylesheet" href="/css/themes.css">')
        css_pos = self.index_text.index(css_link)
        head_pos = self.index_text.index("</head>")
        self.assertGreater(css_pos, themes_pos, "responsive-shell.css must load after themes.css (cascade order)")
        self.assertLess(css_pos, head_pos, "responsive-shell.css must load inside <head>")
        bridge_pos = self.index_text.index('<script src="/js/bridge-burst-groups.js"></script>')
        js_pos = self.index_text.index(js_tag)
        self.assertGreater(js_pos, bridge_pos, "responsive-shell.js must load with the shell modules, before the inline bootstrap")

    def test_existing_shell_dom_ids_preserved(self) -> None:
        for dom_id in (
            'id="appRoot"',
            'id="projectRail"',
            'id="navTabs"',
            'id="appSidebar"',
            'id="sidebarBackdrop"',
            'id="composerMobileBar"',
            'id="composerOptsToggle"',
            'id="composerOptsSummary"',
            'id="composerMobileImgBtn"',
            'id="composerControls"',
            'id="replySend"',
            'id="composerCwdWrap"',
            'id="attachImgInput"',
        ):
            self.assertIn(dom_id, self.index_text, f"{dom_id} must survive the responsive-shell integration")

    def test_unified_breakpoint_bands_present(self) -> None:
        # Phone (<=767) + iPad Portrait (768-1024) share the <=1024 band;
        # iPad Landscape (1025-1239) gets the <=1239 touch band;
        # Desktop (>=1240) is deliberately untouched.
        self.assertIn("@media (max-width: 1024px)", self.css)
        self.assertIn("@media (min-width: 821px) and (max-width: 1024px)", self.css)
        self.assertIn("@media (max-width: 1239px)", self.css)
        self.assertIn("@media (max-width: 820px)", self.css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.css)

    def test_bottom_bar_and_safe_area_rules(self) -> None:
        self.assertIn(".mobile-bottom-bar { display: none; }", self.css)
        band = _extract_media_blocks(self.css, "max-width: 1024px")
        self.assertIn(".mobile-bottom-bar", band)
        self.assertIn("display: flex", band)
        self.assertIn("position: fixed", band)
        self.assertIn("env(safe-area-inset-bottom", band)
        self.assertIn("env(safe-area-inset-left", band)
        self.assertIn("env(safe-area-inset-right", band)
        self.assertIn("min-height: 44px", band)
        self.assertIn(".mobile-bottom-tab.active", band)
        self.assertIn("touch-action: manipulation", band)

    def test_pwa_ios_meta_manifest_and_icons(self) -> None:
        # CEO PWA-first addendum (brg_3abff486f0): standalone iOS meta, manifest, icons.
        for tag in (
            'viewport-fit=cover',
            '<link rel="manifest" href="/manifest.json">',
            '<meta name="apple-mobile-web-app-capable" content="yes">',
            '<meta name="mobile-web-app-capable" content="yes">',
            '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">',
            '<meta name="apple-mobile-web-app-title" content="WolfeDen">',
            '<link rel="apple-touch-icon" href="/assets/wolf-icon-192.png?v=2">',
        ):
            self.assertIn(tag, self.index_text, f"missing iOS PWA head tag: {tag}")
        import struct
        for name, expected in (("wolf-icon-192.png", (192, 192)), ("wolf-icon-512.png", (512, 512))):
            raw = (WOLFEDEN_DIR / "assets" / name).read_bytes()
            self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n", f"{name} must be a valid PNG")
            self.assertEqual(struct.unpack(">II", raw[16:24]), expected, f"{name} dimensions mismatch")
        routes_static = (WOLFEDEN_DIR / "routes_static.py").read_text(encoding="utf-8")
        self.assertIn('"/manifest.json"', routes_static)
        self.assertIn('"display": "standalone"', routes_static)
        self.assertIn('"/assets/wolf-icon-192.png?v=2"', routes_static)
        self.assertIn('"/assets/wolf-icon-512.png?v=2"', routes_static)
        self.assertIn('"/sw.js"', routes_static)

    def test_keyboard_scroll_and_standalone_css_rules(self) -> None:
        band = _extract_media_blocks(self.css, "max-width: 1024px")
        self.assertIn("height: 100dvh", band)
        self.assertIn("overscroll-behavior-y: contain", band)
        self.assertIn("body.wp-kb-open .mobile-bottom-bar", band)
        self.assertIn("var(--wp-kb-offset", band)
        self.assertIn(".rotation-toast-host", band)
        narrow = _extract_media_blocks(self.css, "max-width: 820px")
        self.assertIn(".app.sidebar-collapsed .cockpit-strip", narrow)
        standalone = _extract_media_blocks(self.css, "display-mode: standalone")
        self.assertIn("env(safe-area-inset-top", standalone)

    def test_project_rail_drawer_rules(self) -> None:
        band = _extract_media_blocks(self.css, "max-width: 1024px")
        self.assertIn(".project-rail", band)
        self.assertIn("transform: translateX(-100%)", band)
        self.assertIn(".app.rail-drawer-open .project-rail", band)
        self.assertIn("transform: translateX(0)", band)
        self.assertIn(".rail-drawer-backdrop", band)

    def test_composer_sheet_rules(self) -> None:
        band = _extract_media_blocks(self.css, "max-width: 1024px")
        self.assertIn(".composer-mobile-bar", band)
        self.assertIn(".composer-box .composer-controls.composer-toolbar", band)
        self.assertIn(".composer-bar-left", band)
        self.assertIn("position: fixed", band)
        # Sheet is dock-anchored (.composer-inner containing block), not
        # bottom-bar-anchored, so it can never cover its own toggle button.
        self.assertIn("bottom: calc(100% + 10px)", band)
        self.assertIn(".composer-wrap.controls-open .composer-bar-left", band)
        self.assertIn("visibility: visible", band)

    def test_ipad_portrait_static_sidebar_band(self) -> None:
        band = _extract_media_blocks(self.css, "min-width: 821px")
        self.assertIn("grid-template-columns: 300px 1fr", band)
        self.assertIn("grid-template-columns: 0 1fr", band)

    def test_touch_target_band(self) -> None:
        band = _extract_media_blocks(self.css, "max-width: 1239px")
        for selector in (
            ".rail-tile",
            ".nav-tab",
            ".btn-icon",
            ".btn-send",
            ".sidebar-expand-btn",
            ".composer-opts-toggle",
            ".composer-mobile-img-btn",
        ):
            self.assertIn(selector, band, f"{selector} must get touch sizing in the <=1239px band")
        self.assertIn("44px", band)
        # Reviewer brg_a1bd85494e must-fix: every target the wp-06a.25 touch
        # audit measured below 44px at iPad landscape (1180x820) — 19 of them,
        # incl. replyModel/Effort/PermMode, fav/archive filters,
        # sidebarThemeToggle and cockpitExpand — must be lifted in this band.
        for target in (
            "#newActionMenuBtn",
            "#sidebarReconnectRetryBtn",
            "#openRecallBtn",
            "#openCmdPalette",
            "#roleFilter",
            "#favFilterBtn",
            "#archiveFilterBtn",
            "#emptyOpenTasksBtn",
            "#sidebarUiModeToggle",
            "#sidebarThemeToggle",
            "#mobileThemeToggle",
            "#sidebarColorThemeBtn",
            "#cockpitHealthBadge",
            "#pulsePillBtn",
            "#cockpitExpandBtn",
            "#replyModel",
            "#replyEffort",
            "#replyPermMode",
            ".hearth-pill-btn",
            ".rotation-toast-close",
            ".composer-bar-left .ctrl-select",
        ):
            self.assertIn(target, band, f"{target} must reach the 44px touch minimum in the <=1239px band")
        self.assertIn("min-width: 44px", band)

    def test_dock_padding_scoped_to_820(self) -> None:
        # Reviewer brg_a1bd85494e must-fix: the composer dock padding override
        # lives ONLY in the <=820px band (mirroring the legacy sheet's own 10px
        # dock inset); 821-1024px keeps the base dock padding.
        band1024 = _extract_media_blocks(self.css, "max-width: 1024px")
        band820 = _extract_media_blocks(self.css, "max-width: 820px")
        self.assertNotIn(".composer-wrap {", band1024)
        self.assertIn(".composer-wrap {", band820)
        self.assertIn("padding-bottom: 10px", band820)

    def test_elevation_tokens_light_parchment(self) -> None:
        # Reviewer brg_a1bd85494e must-fix: no hardcoded black shadows on the
        # shell surfaces; the light theme overrides them with warm parchment
        # brown under all three light anchors the app uses.
        for token in ("--wp-shadow-bottom-bar", "--wp-shadow-rail-drawer", "--wp-shadow-sheet"):
            self.assertIn(f"{token}:", self.css)
            self.assertIn(f"var({token})", self.css)
        self.assertIn('body.theme-light', self.css)
        self.assertIn('body.light', self.css)
        self.assertIn('data-theme="light"', self.css)
        self.assertIn("rgba(93, 64, 33", self.css)  # warm brown light override
        # No band rule hardcodes a black shadow any more (they live in :root).
        for frag in ("max-width: 1024px", "max-width: 820px", "max-width: 1239px"):
            self.assertNotIn("rgba(0, 0, 0", _extract_media_blocks(self.css, frag))

    def test_pwa_bootstrap_wired_not_dead(self) -> None:
        # Reviewer brg_a1bd85494e must-fix: the PWA helpers are wired into
        # init (live code, not dead exports) and push stays an explicit
        # opt-in that init never calls.
        self.assertIn("bootstrapPwa();", self.js)  # init() calls it once
        self.assertIn("bootstrapPwa: bootstrapPwa", self.js)
        self.assertIn("getPwaCapabilities: getPwaCapabilities", self.js)
        self.assertIn("getPwaSwState: getPwaSwState", self.js)
        self.assertNotIn("requestPushOptIn(win", self.js)  # never auto-prompted
        self.assertIn("no-cache", self.js)  # documents the inert worker

    def test_js_reuses_shell_wiring_and_stays_defensive(self) -> None:
        self.assertIn("_wolfedenTeamDenBridge", self.js)  # reuse the existing bridge, never reimplement it
        self.assertIn('.nav-tab[data-page="', self.js)  # page tabs delegate to the real nav buttons
        self.assertIn("rail-drawer-open", self.js)
        self.assertIn("mobileBottomBar", self.js)
        self.assertIn("railDrawerBackdrop", self.js)
        self.assertNotIn("fetch(", self.js)  # no network, no live-state mutation

    def test_js_parses_and_pure_helpers_via_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        res = subprocess.run([node, "--check", str(SHELL_JS)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"responsive-shell.js syntax error:\n{res.stderr}")
        script = (
            "const api = require(%s);\n"
            "const pages = api.BOTTOM_BAR_PAGES.map((p) => p.id);\n"
            "if (JSON.stringify(pages) !== JSON.stringify(['threads','inbox','command','projects','settings']))"
            " { throw new Error('unexpected bottom-bar tab order: ' + pages.join(',')); }\n"
            "if (api.BOTTOM_BAR_PAGES[3].railToggle !== true) { throw new Error('Projects tab must toggle the rail drawer'); }\n"
            "if (!api.isPortraitWidth(767) || !api.isPortraitWidth(1024)) { throw new Error('portrait band must include 767 and 1024'); }\n"
            "if (api.isPortraitWidth(1025) || api.isPortraitWidth(1240)) { throw new Error('landscape/desktop must be outside the portrait band'); }\n"
            "if (typeof api.init !== 'function' || typeof api.toggleRailDrawer !== 'function') { throw new Error('api surface incomplete'); }\n"
            "if (typeof api.bootstrapPwa !== 'function' || typeof api.getPwaCapabilities !== 'function' || typeof api.getPwaSwState !== 'function') { throw new Error('PWA bootstrap API incomplete'); }\n"
            "const bootCaps = api.bootstrapPwa();\n"
            "if (!bootCaps || bootCaps.swEligible || bootCaps.reason !== 'insecure_context') { throw new Error('bootstrapPwa must fail closed without a window: ' + JSON.stringify(bootCaps)); }\n"
            "const bootState = api.getPwaSwState();\n"
            "if (!bootState || bootState.ok || bootState.registered || bootState.reason !== 'insecure_context') { throw new Error('bootstrapPwa outcome broken: ' + JSON.stringify(bootState)); }\n"
            "if (api.getPwaCapabilities() !== bootCaps) { throw new Error('getPwaCapabilities must return the cached bootstrap snapshot'); }\n"
            "if (api.computeKeyboardOffset(844, { height: 800, offsetTop: 0 }) !== 0) { throw new Error('small URL bar delta must not count as keyboard'); }\n"
            "if (api.computeKeyboardOffset(844, { height: 500, offsetTop: 0 }) !== 344) { throw new Error('open keyboard delta mismatch'); }\n"
            "if (api.computeKeyboardOffset(844, null) !== 0) { throw new Error('missing visualViewport must return 0'); }\n"
            "const lanCaps = api.detectPwaCapabilities({ isSecureContext: false, PushManager: function(){}, Notification: { permission: 'default' } }, { serviceWorker: { register() { throw new Error('must not call'); } }, userAgent: 'Mozilla/5.0' });\n"
            "if (!lanCaps.insecureLanFallback || lanCaps.swEligible || lanCaps.webPushSupported || lanCaps.reason !== 'insecure_context') { throw new Error('insecure LAN fallback broken: ' + JSON.stringify(lanCaps)); }\n"
            "const iosBrowser = api.detectPwaCapabilities({ isSecureContext: true, PushManager: function(){}, Notification: { permission: 'default' }, matchMedia: () => ({ matches: false }) }, { serviceWorker: {}, userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)' });\n"
            "if (!iosBrowser.ios || iosBrowser.standalone || iosBrowser.webPushSupported || iosBrowser.reason !== 'ios_install_required') { throw new Error('iOS non-standalone gate broken: ' + JSON.stringify(iosBrowser)); }\n"
            "const iosStandalone = api.detectPwaCapabilities({ isSecureContext: true, PushManager: function(){}, Notification: { permission: 'default' }, matchMedia: () => ({ matches: true }) }, { serviceWorker: {}, userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)' });\n"
            "if (!iosStandalone.webPushSupported || iosStandalone.reason !== 'ready') { throw new Error('iOS standalone push gate broken: ' + JSON.stringify(iosStandalone)); }\n"
            "(async () => {\n"
            "  let called = false;\n"
            "  const swRes = await api.registerServiceWorkerIfEligible({ isSecureContext: false }, { serviceWorker: { register() { called = true; return Promise.resolve(); } } });\n"
            "  if (called || swRes.ok || swRes.registered || swRes.reason !== 'insecure_context') { throw new Error('SW must not register on insecure LAN: ' + JSON.stringify(swRes)); }\n"
            "  let promptCalled = false;\n"
            "  const pushRes = await api.requestPushOptIn({ isSecureContext: false, Notification: { permission: 'default', requestPermission() { promptCalled = true; return Promise.resolve('granted'); } } }, { serviceWorker: {} });\n"
            "  if (promptCalled || pushRes.ok || pushRes.reason !== 'insecure_context') { throw new Error('Push must not prompt on insecure LAN: ' + JSON.stringify(pushRes)); }\n"
            "  console.log('ok');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        ) % json.dumps(str(SHELL_JS).replace("\\", "/"))
        with tempfile.TemporaryDirectory() as tmp:
            runner = pathlib.Path(tmp) / "api_check.js"
            runner.write_text(script, encoding="utf-8", newline="\n")
            res = subprocess.run([node, str(runner)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"responsive-shell.js helper check failed:\n{res.stdout}\n{res.stderr}")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestResponsiveShellBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(WOLFEDEN_DIR)))
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls._pw = sync_playwright().start()
        try:
            cls.browser = launch_chromium_hermetic(cls._pw, headless=True)
        except BaseException:
            cls._pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.browser.close()
        finally:
            cls._pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()

    # -- helpers ---------------------------------------------------------

    def _vp(self, name: str) -> tuple[int, int]:
        for vname, w, h in VIEWPORTS:
            if vname == name:
                return w, h
        raise KeyError(name)

    def _open(self, name: str, theme: str = "dark"):
        w, h = self._vp(name)
        ctx = self.browser.new_context(viewport={"width": w, "height": h})
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)[:160]))
        if theme == "light":
            page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => {"
                " document.documentElement.setAttribute('data-theme','light');"
                " document.documentElement.classList.add('theme-light');"
                " if (document.body) document.body.classList.add('theme-light','light');});"
            )
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="load", timeout=30000)
        page.wait_for_selector("#mobileBottomBar", state="attached", timeout=10000)
        page.wait_for_function("() => !!window._wolfedenTeamDenBridge", timeout=10000)
        page.wait_for_timeout(600)
        self.addCleanup(ctx.close)
        return page, errors

    @staticmethod
    def _bottom_bar_state(page) -> dict:
        return page.evaluate(
            """() => {
                const bar = document.getElementById('mobileBottomBar');
                if (!bar) return null;
                const r = bar.getBoundingClientRect();
                const cs = getComputedStyle(bar);
                const tabs = Array.from(bar.querySelectorAll('.mobile-bottom-tab')).map((t) => {
                    const tr = t.getBoundingClientRect();
                    return {page: t.getAttribute('data-bottom-page'), w: Math.round(tr.width), h: Math.round(tr.height), active: t.classList.contains('active')};
                });
                return {display: cs.display, x: Math.round(r.x), h: Math.round(r.height),
                        bottom: Math.round(r.bottom), innerH: window.innerHeight, tabs};
            }"""
        )

    RAIL_STATE_JS = """() => {
        const el = document.getElementById('projectRail');
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        const bd = document.getElementById('railDrawerBackdrop');
        return {position: cs.position, x: Math.round(r.x), w: Math.round(r.width), visibility: cs.visibility,
                railClassOpen: document.getElementById('appRoot').classList.contains('rail-drawer-open'),
                backdropOpen: !!(bd && bd.classList.contains('open'))};
    }"""

    # -- tests -----------------------------------------------------------

    def test_bottom_bar_visibility_per_band(self) -> None:
        for name in ("phone", "narrow-portrait", "ipad-portrait", "ipad-narrow", "ipad-landscape", "desktop"):
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                bar = self._bottom_bar_state(page)
                self.assertIsNotNone(bar, "#mobileBottomBar must be built by responsive-shell.js")
                if name in PORTRAIT_VIEWPORTS:
                    self.assertEqual(bar["display"], "flex")
                    self.assertEqual([t["page"] for t in bar["tabs"]], ["threads", "inbox", "command", "projects", "settings"])
                    self.assertGreaterEqual(bar["h"], 56, "bottom bar must clear the 44px tabs")
                    self.assertEqual(bar["bottom"], bar["innerH"], "bottom bar must sit flush with the viewport bottom")
                    for t in bar["tabs"]:
                        self.assertGreaterEqual(t["h"], 44, f"tab {t['page']} height")
                        self.assertGreaterEqual(t["w"], 44, f"tab {t['page']} width")
                    active = [t["page"] for t in bar["tabs"] if t["active"]]
                    self.assertEqual(active, ["threads"], "Threads is the default active page")
                else:
                    self.assertEqual(bar["display"], "none", "bottom bar is hidden at >=1025px (sidebar nav is visible)")

    def test_projects_tab_opens_rail_drawer_and_backdrop_closes_it(self) -> None:
        for name in ("phone", "ipad-portrait"):
            with self.subTest(viewport=name):
                w, h = self._vp(name)
                page, _ = self._open(name)
                st = page.evaluate(self.RAIL_STATE_JS)
                self.assertEqual(st["position"], "fixed", "rail must be an off-canvas drawer in the portrait band")
                self.assertEqual(st["visibility"], "hidden")
                self.assertLessEqual(st["x"] + st["w"], 0, "closed drawer must sit off-screen")
                self.assertFalse(st["railClassOpen"])

                page.click("#mobileBottomBar .mobile-bottom-tab[data-bottom-page='projects']")
                page.wait_for_timeout(450)
                st = page.evaluate(self.RAIL_STATE_JS)
                self.assertTrue(st["railClassOpen"])
                self.assertTrue(st["backdropOpen"])
                self.assertEqual(st["visibility"], "visible")
                self.assertGreaterEqual(st["x"], 0, "open drawer must be on-screen")
                self.assertGreaterEqual(st["w"], 60)
                tiles = page.evaluate(
                    """() => Array.from(document.querySelectorAll('#projectRail .rail-tile')).map((t) => {
                        const r = t.getBoundingClientRect(); return {w: Math.round(r.width), h: Math.round(r.height)};
                    })"""
                )
                self.assertTrue(tiles, "rail drawer must contain its tiles")
                for t in tiles:
                    self.assertGreaterEqual(t["h"], 44)
                    self.assertGreaterEqual(t["w"], 44)
                proj_active = page.evaluate(
                    """() => { const t = document.querySelector('#mobileBottomBar .mobile-bottom-tab.active');
                        return t ? t.getAttribute('data-bottom-page') : null; }"""
                )
                self.assertEqual(proj_active, "projects")

                page.click("#railDrawerBackdrop", position={"x": w - 20, "y": h // 2})
                page.wait_for_timeout(450)
                st = page.evaluate(self.RAIL_STATE_JS)
                self.assertFalse(st["railClassOpen"])
                self.assertFalse(st["backdropOpen"])
                self.assertEqual(st["visibility"], "hidden")

    def test_bottom_bar_page_tabs_drive_shell_navigation(self) -> None:
        page, _ = self._open("phone")
        page.click("#mobileBottomBar .mobile-bottom-tab[data-bottom-page='inbox']")
        page.wait_for_timeout(500)
        st = page.evaluate(
            """() => ({
                inboxOpen: document.getElementById('inboxView').classList.contains('open'),
                navActive: (document.querySelector('#navTabs .nav-tab.active') || {}).getAttribute ? document.querySelector('#navTabs .nav-tab.active').getAttribute('data-page') : null,
                barActive: (() => { const t = document.querySelector('#mobileBottomBar .mobile-bottom-tab.active'); return t ? t.getAttribute('data-bottom-page') : null; })(),
            })"""
        )
        self.assertTrue(st["inboxOpen"], "Inbox tab must open the inbox view via the real switchView wiring")
        self.assertEqual(st["navActive"], "inbox")
        self.assertEqual(st["barActive"], "inbox")

        page.click("#mobileBottomBar .mobile-bottom-tab[data-bottom-page='threads']")
        page.wait_for_timeout(400)
        st = page.evaluate(
            """() => ({
                inboxOpen: document.getElementById('inboxView').classList.contains('open'),
                barActive: (() => { const t = document.querySelector('#mobileBottomBar .mobile-bottom-tab.active'); return t ? t.getAttribute('data-bottom-page') : null; })(),
            })"""
        )
        self.assertFalse(st["inboxOpen"])
        self.assertEqual(st["barActive"], "threads")

    def test_composer_compact_dock_and_controls_bottom_sheet(self) -> None:
        for name in ("phone", "ipad-portrait"):
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                dock = page.evaluate(
                    """() => {
                        const mb = document.getElementById('composerMobileBar');
                        const box = document.querySelector('.composer-box');
                        const wrap = document.querySelector('.composer-wrap');
                        const send = document.getElementById('replySend');
                        const sheet = document.querySelector('.composer-bar-left');
                        return {
                            mobileBarDisp: getComputedStyle(mb).display,
                            mobileBarH: Math.round(mb.getBoundingClientRect().height),
                            wrapH: Math.round(wrap.getBoundingClientRect().height),
                            boxH: Math.round(box.getBoundingClientRect().height),
                            sendH: Math.round(send.getBoundingClientRect().height),
                            sheetVis: getComputedStyle(sheet).visibility,
                            controlsOpen: wrap.classList.contains('controls-open'),
                        };
                    }"""
                )
                self.assertEqual(dock["mobileBarDisp"], "flex", "controls chip bar must be visible in the portrait band")
                self.assertGreaterEqual(dock["mobileBarH"], 44)
                # Compact-dock budget: 44px chip bar + one 44px-target content
                # row (measured 163px on phone with every target at 44px) plus
                # wrap paddings. Pre-fix the dock wrapped controls to 230px.
                self.assertLessEqual(dock["wrapH"], 170, f"composer dock must stay compact single-line (was 230px on phone pre-fix): {dock}")
                self.assertGreaterEqual(dock["sendH"], 44)
                self.assertFalse(dock["controlsOpen"])
                self.assertEqual(dock["sheetVis"], "hidden", "sheet must be hidden while closed")

                page.click("#composerOptsToggle")
                page.wait_for_timeout(450)
                sheet = page.evaluate(
                    """() => {
                        const wrap = document.querySelector('.composer-wrap');
                        const el = document.querySelector('.composer-bar-left');
                        const r = el.getBoundingClientRect();
                        const mb = document.getElementById('composerMobileBar');
                        const mr = mb.getBoundingClientRect();
                        return {
                            open: wrap.classList.contains('controls-open'),
                            vis: getComputedStyle(el).visibility,
                            bottom: Math.round(r.bottom), dockTop: Math.round(mr.top),
                            w: Math.round(r.width), dockW: Math.round(mr.width),
                            modelH: Math.round(document.getElementById('replyModel').getBoundingClientRect().height),
                            aria: document.getElementById('composerOptsToggle').getAttribute('aria-expanded'),
                        };
                    }"""
                )
                self.assertTrue(sheet["open"])
                self.assertEqual(sheet["vis"], "visible")
                # Sheet floats above the whole dock (.composer-inner containing
                # block), so #composerOptsToggle stays visible and tappable —
                # it must not be covered by its own sheet.
                self.assertLessEqual(sheet["bottom"], sheet["dockTop"] - 4, f"sheet must float fully above the dock: {sheet}")
                # Width tracks the dock (max-width 840 clamp), not the viewport.
                self.assertGreaterEqual(sheet["w"], sheet["dockW"] - 6, f"sheet width must track the dock: {sheet}")
                self.assertLessEqual(sheet["w"], sheet["dockW"] + 6, f"sheet width must track the dock: {sheet}")
                self.assertGreaterEqual(sheet["modelH"], 44)
                self.assertEqual(sheet["aria"], "true")

                # Closing via the same toggle is the regression guard: a sheet
                # anchored above the bottom bar covered this button and could
                # never be closed by it (Playwright would time out on click).
                page.click("#composerOptsToggle")
                page.wait_for_timeout(450)
                closed = page.evaluate(
                    """() => ({
                        open: document.querySelector('.composer-wrap').classList.contains('controls-open'),
                        vis: getComputedStyle(document.querySelector('.composer-bar-left')).visibility,
                        aria: document.getElementById('composerOptsToggle').getAttribute('aria-expanded'),
                    })"""
                )
                self.assertFalse(closed["open"])
                self.assertEqual(closed["vis"], "hidden")
                self.assertEqual(closed["aria"], "false")

    def test_sheet_survives_resize_past_640_inside_portrait_band(self) -> None:
        page, _ = self._open("ipad-portrait")
        page.click("#composerOptsToggle")
        page.wait_for_timeout(350)
        self.assertTrue(page.evaluate("() => document.querySelector('.composer-wrap').classList.contains('controls-open')"))
        # 820 -> 700 crosses the legacy 640px strip-down; the inline resize
        # handler removes .controls-open, the shim must re-apply it (<=1024).
        page.set_viewport_size({"width": 700, "height": 1180})
        page.wait_for_timeout(450)
        self.assertTrue(
            page.evaluate("() => document.querySelector('.composer-wrap').classList.contains('controls-open')"),
            "sheet must survive the 640px crossing inside the portrait band",
        )
        # 700 -> 1100 leaves the portrait band: the inline handler's removal wins.
        page.set_viewport_size({"width": 1100, "height": 820})
        page.wait_for_timeout(450)
        self.assertFalse(
            page.evaluate("() => document.querySelector('.composer-wrap').classList.contains('controls-open')"),
            "sheet must not persist into the landscape/desktop band",
        )

    def test_escape_closes_rail_drawer_then_sheet(self) -> None:
        page, _ = self._open("phone")
        page.click("#mobileBottomBar .mobile-bottom-tab[data-bottom-page='projects']")
        page.wait_for_timeout(400)
        self.assertTrue(page.evaluate("() => document.getElementById('appRoot').classList.contains('rail-drawer-open')"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(350)
        self.assertFalse(page.evaluate("() => document.getElementById('appRoot').classList.contains('rail-drawer-open')"))
        page.click("#composerOptsToggle")
        page.wait_for_timeout(350)
        self.assertTrue(page.evaluate("() => document.querySelector('.composer-wrap').classList.contains('controls-open')"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(350)
        self.assertFalse(page.evaluate("() => document.querySelector('.composer-wrap').classList.contains('controls-open')"))

    def test_chrome_touch_targets_at_least_44(self) -> None:
        small_js = """(sels) => {
            const out = [];
            for (const sel of sels) {
                for (const el of document.querySelectorAll(sel)) {
                    const r = el.getBoundingClientRect();
                    if (r.width < 1 || r.height < 1) continue;
                    if (r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) continue;
                    const cs = getComputedStyle(el);
                    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.pointerEvents === 'none') continue;
                    if (r.height < 44 || r.width < 44) out.push({sel, h: Math.round(r.height), w: Math.round(r.width)});
                }
            }
            return out;
        }"""
        page, _ = self._open("phone")
        small = page.evaluate(small_js, [
            "#expandSidebarBtn",
            "#composerOptsToggle",
            "#composerMobileImgBtn",
            "#composerMobileAutoToggle",
            "#replySend",
            ".mobile-bottom-tab",
        ])
        self.assertEqual(small, [], f"sub-44px chrome targets on phone: {small}")
        # Full audit sweep (reviewer brg_a1bd85494e must-fix): every
        # interactive element the wp-06a.25 touch audit measured must reach
        # 44x44 on both touch bands. The audit found 19 sub-44 targets at
        # iPad landscape (1180x820) and 5 on phone before the fix. Sweep with
        # the drawers closed (the audit's state); the nav-tab check below
        # opens the sidebar drawer.
        sweep_sels = ["button", "select", ".nav-tab", ".rail-tile", "a.hearth-pill-btn"]
        sweep1 = page.evaluate(small_js, sweep_sels)
        self.assertEqual(sweep1, [], f"sub-44px audit targets on phone: {sweep1}")
        # Nav tabs live in the sidebar drawer on phone; open it via the bridge.
        page.evaluate("() => window._wolfedenTeamDenBridge.setSidebarCollapsed(false, false)")
        page.wait_for_timeout(500)
        nav_small = page.evaluate(small_js, ["#navTabs .nav-tab"])
        self.assertEqual(nav_small, [], f"sub-44px nav tabs with the drawer open: {nav_small}")

        page2, _ = self._open("ipad-landscape")
        small2 = page2.evaluate(small_js, [
            "#navTabs .nav-tab",
            "#replySend",
            ".composer-opts-toggle",
            "#expandSidebarBtn",
        ])
        self.assertEqual(small2, [], f"sub-44px chrome targets on iPad landscape: {small2}")
        sweep2 = page2.evaluate(small_js, sweep_sels)
        self.assertEqual(sweep2, [], f"sub-44px audit targets on iPad landscape: {sweep2}")

    SHEET_POS_JS = """() => {
        const wrap = document.querySelector('.composer-wrap');
        const el = document.querySelector('.composer-bar-left');
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        const mb = document.getElementById('composerMobileBar');
        const mr = mb ? mb.getBoundingClientRect() : null;
        return {
            position: cs.position,
            visibility: cs.visibility,
            transform: cs.transform,
            open: wrap.classList.contains('controls-open'),
            rectTop: Math.round(r.top), rectBottom: Math.round(r.bottom), rectH: Math.round(r.height),
            dockTop: mr ? Math.round(mr.top) : null,
        };
    }"""

    def test_composer_bar_left_computed_position_per_band(self) -> None:
        # Reviewer brg_a1bd85494e must-fix: dedicated computed-position test.
        # Portrait band: the sheet is absolutely positioned against the dock's
        # .composer-inner containing block — closed it is hidden and translated
        # down behind the dock, open it is visible, settled and fully above the
        # dock. Landscape/desktop: the controls stay an inline toolbar — static
        # positioning, visible, never sheet behaviour.
        for name in ("phone", "ipad-portrait"):
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                closed = page.evaluate(self.SHEET_POS_JS)
                self.assertEqual(closed["position"], "absolute", f"sheet must be absolutely positioned in the portrait band: {closed}")
                self.assertEqual(closed["visibility"], "hidden", f"closed sheet must be hidden: {closed}")
                self.assertNotEqual(closed["transform"], "none", f"closed sheet must sit translated behind the dock: {closed}")
                page.click("#composerOptsToggle")
                page.wait_for_timeout(450)
                opened = page.evaluate(self.SHEET_POS_JS)
                self.assertTrue(opened["open"], "the existing toggle must open the sheet")
                self.assertEqual(opened["visibility"], "visible", f"open sheet must be visible: {opened}")
                self.assertIn(
                    opened["transform"], ("none", "matrix(1, 0, 0, 1, 0, 0)"),
                    f"open sheet transform must be settled at translateY(0): {opened}",
                )
                self.assertGreaterEqual(opened["rectH"], 44)
                self.assertLessEqual(
                    opened["rectBottom"], opened["dockTop"] - 4,
                    f"open sheet must float fully above the dock: {opened}",
                )
        for name in ("ipad-landscape", "desktop"):
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                st = page.evaluate(self.SHEET_POS_JS)
                self.assertNotEqual(st["position"], "absolute", f"controls stay inline at {name}: {st}")
                self.assertEqual(st["visibility"], "visible", f"inline toolbar must be visible at {name}: {st}")
                self.assertFalse(st["open"], f"sheet must never be open outside the portrait band: {st}")

    def test_documented_641_1024_extension_renders(self) -> None:
        # Reviewer brg_a1bd85494e must-fix ("scope or document <=640 legacy
        # composer"): the compact-dock extension to the whole <=1024 band is
        # documented in responsive-shell.css Band 1. At 700x1180 — a width with
        # NO legacy composer rules (they all stop at 640px) — the documented
        # extension must render and behave like the <=640 pattern it extends.
        page, errors = self._open("narrow-portrait")
        dock = page.evaluate(
            """() => {
                const mb = document.getElementById('composerMobileBar');
                const wrap = document.querySelector('.composer-wrap');
                const sheet = document.querySelector('.composer-bar-left');
                return {
                    mobileBarDisp: getComputedStyle(mb).display,
                    wrapH: Math.round(wrap.getBoundingClientRect().height),
                    barDisp: getComputedStyle(document.getElementById('mobileBottomBar')).display,
                    sheetPos: getComputedStyle(sheet).position,
                    sheetVis: getComputedStyle(sheet).visibility,
                };
            }"""
        )
        self.assertEqual(dock["mobileBarDisp"], "flex", "chip bar must render above 640px (documented extension)")
        self.assertEqual(dock["barDisp"], "flex")
        self.assertLessEqual(dock["wrapH"], 170, f"dock must stay compact at 700px: {dock}")
        self.assertEqual(dock["sheetPos"], "absolute")
        self.assertEqual(dock["sheetVis"], "hidden")
        page.click("#composerOptsToggle")
        page.wait_for_timeout(450)
        sheet = page.evaluate(
            """() => {
                const r = document.querySelector('.composer-bar-left').getBoundingClientRect();
                const d = document.getElementById('composerMobileBar').getBoundingClientRect();
                return {
                    open: document.querySelector('.composer-wrap').classList.contains('controls-open'),
                    vis: getComputedStyle(document.querySelector('.composer-bar-left')).visibility,
                    bottom: Math.round(r.bottom), dockTop: Math.round(d.top),
                };
            }"""
        )
        self.assertTrue(sheet["open"])
        self.assertEqual(sheet["vis"], "visible")
        self.assertLessEqual(sheet["bottom"], sheet["dockTop"] - 4, f"sheet must float above the dock at 700px: {sheet}")
        page.click("#composerOptsToggle")
        page.wait_for_timeout(450)
        self.assertFalse(
            page.evaluate("() => document.querySelector('.composer-wrap').classList.contains('controls-open')"),
            "the same toggle must close the sheet at 700px",
        )
        self.assertEqual(errors, [])

    def test_dock_padding_scoping_rendered(self) -> None:
        # Reviewer brg_a1bd85494e must-fix ("bottom padding only <=820"): the
        # 10px dock inset applies <=820px (legacy sheet parity); 821-1024px
        # keeps the base 6px/26px/14px dock padding.
        for name, side, bottom in (
            ("phone", 10, 10),
            ("narrow-portrait", 10, 10),
            ("ipad-portrait", 10, 10),
            ("ipad-narrow", 26, 14),
        ):
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                pad = page.evaluate(
                    """() => {
                        const cs = getComputedStyle(document.querySelector('.composer-wrap'));
                        return {left: cs.paddingLeft, right: cs.paddingRight, bottom: cs.paddingBottom};
                    }"""
                )
                self.assertEqual(pad["left"], f"{side}px", f"dock side padding at {name}: {pad}")
                self.assertEqual(pad["right"], f"{side}px", f"dock side padding at {name}: {pad}")
                self.assertEqual(pad["bottom"], f"{bottom}px", f"dock bottom padding at {name}: {pad}")

    def test_light_theme_warm_parchment_shadows(self) -> None:
        # Reviewer brg_a1bd85494e must-fix ("light parchment shadows"): the
        # light theme must not paint heavy black elevation; warm low-alpha
        # brown instead. Dark keeps its black shadows; geometry is shared.
        dark, _ = self._open("phone", "dark")
        light, _ = self._open("phone", "light")
        probe = """() => {
            return {
                bar: getComputedStyle(document.getElementById('mobileBottomBar')).boxShadow,
                rail: getComputedStyle(document.getElementById('projectRail')).boxShadow,
                sheet: getComputedStyle(document.querySelector('.composer-bar-left')).boxShadow,
            };
        }"""
        d = dark.evaluate(probe)
        lt = light.evaluate(probe)
        for key in ("bar", "rail", "sheet"):
            self.assertNotEqual(d[key], lt[key], f"{key} shadow must differ between themes")
            self.assertIn("0, 0, 0", d[key], f"{key} dark shadow keeps its black elevation: {d[key]}")
            self.assertNotIn("0, 0, 0", lt[key], f"{key} light shadow must not be black: {lt[key]}")
            self.assertIn("93, 64, 33", lt[key], f"{key} light shadow must be warm parchment brown: {lt[key]}")

    def test_pwa_bootstrap_runs_and_fails_closed(self) -> None:
        # Reviewer brg_a1bd85494e must-fix: the capability gate is wired into
        # init (live code, not a dead export). The hermetic static server has
        # no /sw.js (production serves it from routes_static), so registration
        # resolves as register_failed — either way bootstrap records its
        # outcome, raises no page errors and never prompts for push.
        page, errors = self._open("phone")
        caps = page.evaluate("() => window.WolfeDenResponsiveShell.getPwaCapabilities()")
        self.assertIsNotNone(caps, "init() must run the PWA capability gate")
        self.assertTrue(caps["secureContext"], "loopback 127.0.0.1 is a secure context")
        self.assertIn(caps["reason"], ("ready", "unsupported"), f"capability reason: {caps}")
        page.wait_for_timeout(800)
        state = page.evaluate("() => window.WolfeDenResponsiveShell.getPwaSwState()")
        self.assertIsNotNone(state, "bootstrapPwa must record its registration outcome")
        self.assertIn(state["reason"], ("registered", "register_failed"), f"SW outcome: {state}")
        perm = page.evaluate("() => (window.Notification ? Notification.permission : 'unsupported')")
        self.assertNotEqual(perm, "granted", "nothing may auto-prompt for push permission")
        self.assertEqual(errors, [], f"page errors during PWA bootstrap: {errors}")

    def test_no_horizontal_overflow_per_band(self) -> None:
        for name in ("phone", "ipad-portrait", "ipad-landscape"):
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                m = page.evaluate("() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})")
                self.assertLessEqual(m["sw"], m["cw"] + 1, f"horizontal overflow at {name}: {m}")

    def test_sidebar_band_geometry(self) -> None:
        expectations = {
            "phone": ("fixed", True),
            "ipad-portrait": ("fixed", True),
            "ipad-narrow": ("static", False),
            "desktop": ("static", False),
        }
        for name, (pos, collapsed) in expectations.items():
            with self.subTest(viewport=name):
                page, _ = self._open(name)
                st = page.evaluate(
                    """() => {
                        const el = document.getElementById('appSidebar');
                        const r = el.getBoundingClientRect();
                        return {position: getComputedStyle(el).position, w: Math.round(r.width),
                                collapsed: document.getElementById('appRoot').classList.contains('sidebar-collapsed')};
                    }"""
                )
                self.assertEqual(st["position"], pos)
                self.assertEqual(st["collapsed"], collapsed)
                if name == "ipad-narrow":
                    self.assertTrue(295 <= st["w"] <= 305, f"iPad portrait sidebar must narrow to ~300px: {st}")
                if name == "desktop":
                    self.assertTrue(350 <= st["w"] <= 362, f"desktop sidebar column must stay ~356px: {st}")

    def test_desktop_layout_untouched(self) -> None:
        # Desktop (>=1240) is the parity anchor: three-column grid, static
        # rail, inline composer toolbar, mouse-era sizing, no bottom bar.
        page, _ = self._open("desktop")
        st = page.evaluate(
            """() => {
                const rail = document.getElementById('projectRail');
                const rr = rail.getBoundingClientRect();
                const bar = document.getElementById('mobileBottomBar');
                const left = document.querySelector('.composer-bar-left');
                const navTab = document.querySelector('#navTabs .nav-tab');
                return {
                    railPos: getComputedStyle(rail).position, railX: Math.round(rr.x), railW: Math.round(rr.width),
                    barDisp: getComputedStyle(bar).display,
                    leftPos: getComputedStyle(left).position,
                    leftVis: getComputedStyle(left).visibility,
                    navTabH: Math.round(navTab.getBoundingClientRect().height),
                };
            }"""
        )
        self.assertNotEqual(st["railPos"], "fixed")
        self.assertEqual(st["railX"], 0)
        self.assertTrue(56 <= st["railW"] <= 60, f"desktop rail must stay ~58px: {st}")
        self.assertEqual(st["barDisp"], "none")
        self.assertNotEqual(st["leftPos"], "fixed", "composer controls stay inline on desktop")
        self.assertNotEqual(st["leftVis"], "hidden")
        self.assertLess(st["navTabH"], 44, "desktop keeps its mouse-era nav sizing")

    def test_theme_parity_bottom_bar_and_sheet(self) -> None:
        dark, _ = self._open("phone", "dark")
        light, _ = self._open("phone", "light")
        probe = """() => {
            const bar = document.getElementById('mobileBottomBar');
            const active = bar.querySelector('.mobile-bottom-tab.active');
            const sheet = document.querySelector('.composer-bar-left');
            return {
                barBg: getComputedStyle(bar).backgroundColor,
                tabColor: getComputedStyle(active).color,
                sheetBg: getComputedStyle(sheet).backgroundColor,
            };
        }"""
        d = dark.evaluate(probe)
        lt = light.evaluate(probe)
        self.assertNotEqual(d["barBg"], lt["barBg"], "bottom bar surface must follow the theme token")
        self.assertNotEqual(d["tabColor"], lt["tabColor"], "bottom bar text must follow the theme token")
        self.assertNotEqual(d["sheetBg"], lt["sheetBg"], "controls sheet surface must follow the theme token")
        # Geometry must be identical across themes (layout parity).
        dark.click("#composerOptsToggle")
        light.click("#composerOptsToggle")
        dark.wait_for_timeout(400)
        light.wait_for_timeout(400)
        geo = """() => { const r = document.querySelector('.composer-bar-left').getBoundingClientRect();
            return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)}; }"""
        self.assertEqual(dark.evaluate(geo), light.evaluate(geo), "sheet geometry must be theme-independent")

    def test_zero_page_errors_on_load(self) -> None:
        for name in ("phone", "ipad-narrow"):
            with self.subTest(viewport=name):
                _, errors = self._open(name)
                self.assertEqual(errors, [], f"page errors loading the shell at {name}: {errors}")

    def test_expand_btn_clears_cockpit_badge_and_kb_hides_bottom_bar(self) -> None:
        page, _ = self._open("phone")
        overlap = page.evaluate(
            """() => {
                const btn = document.getElementById('expandSidebarBtn').getBoundingClientRect();
                const badge = document.getElementById('cockpitHealthBadge').getBoundingClientRect();
                const toast = document.querySelector('.rotation-toast-host');
                const bar = document.getElementById('mobileBottomBar').getBoundingClientRect();
                return {
                    btnRight: Math.round(btn.right),
                    badgeLeft: Math.round(badge.left),
                    toastBottomPx: toast ? parseFloat(getComputedStyle(toast).bottom) : null,
                    barHeight: Math.round(bar.height),
                };
            }"""
        )
        self.assertGreaterEqual(
            overlap["badgeLeft"],
            overlap["btnRight"],
            f"cockpitHealthBadge must clear expandSidebarBtn on phone: {overlap}",
        )
        if overlap["toastBottomPx"] is not None:
            self.assertGreaterEqual(
                overlap["toastBottomPx"],
                overlap["barHeight"],
                f"toast host must sit above mobile bottom bar: {overlap}",
            )
        # Simulated open keyboard class hides the fixed bottom bar on phone.
        page.evaluate("() => document.body.classList.add('wp-kb-open')")
        self.assertEqual(
            page.evaluate("() => getComputedStyle(document.getElementById('mobileBottomBar')).display"),
            "none",
        )


if __name__ == "__main__":
    unittest.main()