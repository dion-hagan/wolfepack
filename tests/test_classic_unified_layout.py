"""Tests for unified Classic layout after retiring team-den mode (wp-06a.90).

Verifies:
  1. packages/wolfeden/index.html has zero data-layout="team-den", zero
     #layoutModeToggleBtn, zero team-den-layout/phase2/phase3 <script> tags,
     zero Settings -> Appearance layout switcher buttons, and actively clears
     stale `wolfeden_layout_mode` from localStorage on boot.
  2. classic-channels-mount.js, team-den-channels.js (including
     groupConsecutiveBursts), team-den-new-menu.js, ui-mode.js (Standard / Power
     intact), ui-polish-wave2.js, and chat-header-pfp-polish.css (unscoped
     Classic 38px avatars) pass syntax, LF/no-BOM hygiene, and contract checks.
  3. Playwright E2E (auto-skipped when Playwright/Chromium is unavailable):
     Desktop (1440x900), iPad (820x1180), and iOS (390x844) in Dark & Light
     themes pre-seed localStorage.setItem("wolfeden_layout_mode", "team-den"),
     reload, and verify stale key cleared, data-layout removed, Pulse bar
     visible, no Roster pill, #tdChannelsSection mounted, zero console errors,
     and zero horizontal overflow.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
CLASSIC_MOUNT_JS = WOLFEDEN_DIR / "js" / "classic-channels-mount.js"
CHANNELS_JS = WOLFEDEN_DIR / "js" / "team-den-channels.js"
NEW_MENU_JS = WOLFEDEN_DIR / "js" / "team-den-new-menu.js"
UI_MODE_JS = WOLFEDEN_DIR / "js" / "ui-mode.js"
WAVE2_JS = WOLFEDEN_DIR / "js" / "ui-polish-wave2.js"
PFP_CSS = WOLFEDEN_DIR / "css" / "chat-header-pfp-polish.css"
SIDEBAR_CSS = WOLFEDEN_DIR / "css" / "sidebar-impeccable-polish.css"
CHANNELS_CSS = WOLFEDEN_DIR / "css" / "team-den-channels.css"
WAVE1_CSS = WOLFEDEN_DIR / "css" / "ui-polish-wave1.css"
WAVE2_CSS = WOLFEDEN_DIR / "css" / "ui-polish-wave2.css"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    with tempfile.TemporaryDirectory(prefix="wp-06a90-") as tmpdir:
        run_js = pathlib.Path(tmpdir) / "run.js"
        run_js.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(run_js)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"node failed (rc={proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestClassicUnifiedLayoutStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_html = INDEX_HTML.read_text(encoding="utf-8")

    def test_obsolete_files_deleted(self) -> None:
        for rel in (
            "js/team-den-layout.js",
            "js/team-den-phase2.js",
            "js/team-den-phase3.js",
        ):
            self.assertFalse((WOLFEDEN_DIR / rel).exists(), f"{rel} should be deleted")

    def test_hygiene_utf8_no_bom_lf(self) -> None:
        for path in (
            INDEX_HTML,
            CLASSIC_MOUNT_JS,
            CHANNELS_JS,
            NEW_MENU_JS,
            UI_MODE_JS,
            WAVE2_JS,
            PFP_CSS,
            SIDEBAR_CSS,
            CHANNELS_CSS,
            WAVE1_CSS,
            WAVE2_CSS,
        ):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path.name}")

    def test_index_html_retired_team_den_and_clears_stale_storage(self) -> None:
        for forbidden in (
            'data-layout="team-den"',
            'id="layoutModeToggleBtn"',
            "/js/team-den-layout.js",
            "/js/team-den-phase2.js",
            "/js/team-den-phase3.js",
            "WolfeDenTeamDenLayout",
            "WolfeDenTeamDenPhase2",
            "WolfeDenTeamDenPhase3",
            "data-appearance-layout-btn",
            "settingsAppearanceLayoutBtns",
        ):
            self.assertNotIn(forbidden, self.index_html, f"Forbidden leftover in index.html: {forbidden}")

        # Pre-paint boot clears stale key & removes data-layout, while preserving density & ui-mode
        boot_end = self.index_html.index("</script>", self.index_html.index("localStorage.removeItem"))
        boot = self.index_html[:boot_end]
        self.assertIn('localStorage.removeItem("wolfeden_layout_mode")', boot)
        self.assertIn('document.documentElement.removeAttribute("data-layout")', boot)
        self.assertIn('document.documentElement.classList.remove("layout-team-den")', boot)
        self.assertIn("data-density", boot)
        self.assertIn("data-ui-mode", boot)

        # Script load order: team-den-channels.js -> classic-channels-mount.js -> team-den-new-menu.js
        ch_i = self.index_html.index('<script src="/js/team-den-channels.js"></script>')
        mount_i = self.index_html.index('<script src="/js/classic-channels-mount.js"></script>')
        menu_i = self.index_html.index('<script src="/js/team-den-new-menu.js"></script>')
        self.assertLess(ch_i, mount_i)
        self.assertLess(mount_i, menu_i)
        self.assertIn("window._wolfedenTeamDenBridge = {", self.index_html)
        self.assertIn("WolfeDenClassicChannels.refreshSidebar", self.index_html)
        self.assertIn("WolfeDenClassicChannels.closeChannelView", self.index_html)

    def test_css_and_js_have_no_team_den_layout_selectors(self) -> None:
        for path in (PFP_CSS, SIDEBAR_CSS, CHANNELS_CSS, WAVE1_CSS, WAVE2_CSS):
            txt = path.read_text(encoding="utf-8")
            self.assertNotIn('data-layout="team-den"', re.sub(r"/\*[\s\S]*?\*/", "", txt), path.name)
        wave2_js = WAVE2_JS.read_text(encoding="utf-8")
        self.assertNotIn('"data-layout"', wave2_js)
        new_menu_js = NEW_MENU_JS.read_text(encoding="utf-8")
        self.assertNotIn('data-layout', new_menu_js)
        self.assertNotIn("WolfeDenLayout", new_menu_js)
        self.assertNotIn("WolfeDenTeamDenPhase2", new_menu_js)
        self.assertIn("window.__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__", new_menu_js)
        self.assertIn("wireMobileSidebarEdgeSwipe", new_menu_js)

        pfp_css = PFP_CSS.read_text(encoding="utf-8")
        self.assertIn("width: 38px;", pfp_css)
        self.assertIn("object-position: center 20%;", pfp_css)
        self.assertIn("font-size: 14px;", pfp_css)

        ui_mode_js = UI_MODE_JS.read_text(encoding="utf-8")
        self.assertNotIn("wolfeden_layout_mode", ui_mode_js)
        self.assertNotIn("syncAppearanceLayoutButtons", ui_mode_js)
        self.assertNotIn("applyAppearanceLayout", ui_mode_js)
        self.assertIn("wolfeden_ui_mode", ui_mode_js)

    def test_js_syntax_via_node_check(self) -> None:
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node is not installed")
        for path in (CLASSIC_MOUNT_JS, CHANNELS_JS, NEW_MENU_JS, UI_MODE_JS, WAVE2_JS):
            res = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"node --check failed for {path.name}: {res.stderr}")

    def test_node_contracts_classic_mount_and_bursts(self) -> None:
        out = _run_node(
            "const classicMount = require(" + json.dumps(str(CLASSIC_MOUNT_JS)) + ");\n"
            + "const channels = require(" + json.dumps(str(CHANNELS_JS)) + ");\n"
            + "const uiMode = require(" + json.dumps(str(UI_MODE_JS)) + ");\n"
            + """
const store = { wolfeden_layout_mode: "team-den" };
let removedAttr = null;
let removedClass = null;
const fakeDoc = {
  documentElement: {
    removeAttribute(k) { removedAttr = k; },
    classList: { remove(c) { removedClass = c; } },
  },
};
const fakeWin = {
  localStorage: {
    removeItem(k) { delete store[k]; },
  },
  _wolfedenTeamDenBridge: { getSessions() { return []; } },
  WolfeDenTeamDenChannels: {
    mountTeamDenChannels(d, w, opts) {
      const h = {
        mountedWithBridge: Boolean(opts && opts.bridge),
        refreshed: 0,
        closed: 0,
        refreshSidebar() { this.refreshed += 1; },
        closeChannelView() { this.closed += 1; },
        destroy() { return true; },
      };
      w._wolfedenTeamDenChannelsMount = h;
      w.__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__ = h;
      return h;
    },
  },
};
const handle = classicMount.mount(fakeDoc, fakeWin);
const refreshedOk = classicMount.refreshSidebar(fakeWin);
const closedOk = classicMount.closeChannelView(fakeWin);
console.log(JSON.stringify({
  staleRemoved: !Object.prototype.hasOwnProperty.call(store, "wolfeden_layout_mode"),
  removedAttr,
  removedClass,
  mounted: classicMount.isMounted(fakeWin),
  mountedWithBridge: Boolean(handle && handle.mountedWithBridge),
  refreshedOk,
  refreshedCount: handle ? handle.refreshed : 0,
  closedOk,
  closedCount: handle ? handle.closed : 0,
  hasGroupConsecutiveBursts: typeof channels.groupConsecutiveBursts === "function",
  hasUiModeToggle: typeof uiMode.toggleUiMode === "function",
  noSyncAppearanceLayout: typeof uiMode.syncAppearanceLayoutButtons === "undefined",
}));
"""
        )
        self.assertTrue(out["staleRemoved"])
        self.assertEqual(out["removedAttr"], "data-layout")
        self.assertEqual(out["removedClass"], "layout-team-den")
        self.assertTrue(out["mounted"])
        self.assertTrue(out["mountedWithBridge"])
        self.assertTrue(out["refreshedOk"])
        self.assertEqual(out["refreshedCount"], 1)
        self.assertTrue(out["closedOk"])
        self.assertEqual(out["closedCount"], 1)
        self.assertTrue(out["hasGroupConsecutiveBursts"])
        self.assertTrue(out["hasUiModeToggle"])
        self.assertTrue(out["noSyncAppearanceLayout"])


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestClassicUnifiedLayoutE2E(_HermeticE2EServerMixin, unittest.TestCase):
    VIEWPORTS = (
        ("desktop", 1440, 900),
        ("ipad", 820, 1180),
        ("ios", 390, 844),
    )

    def test_stale_team_den_preference_lands_on_unified_classic(self) -> None:
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for vp_name, width, height in self.VIEWPORTS:
                    for theme in ("dark", "light"):
                        label = f"{theme}/{vp_name}"
                        context = browser.new_context(viewport={"width": width, "height": height})
                        context.add_init_script(
                            f"""try {{
                              localStorage.setItem("wolfeden_layout_mode", "team-den");
                              localStorage.setItem("wolfeden_theme", "{theme}");
                              localStorage.removeItem("wolfeden_color_theme");
                            }} catch (_) {{}}"""
                        )
                        page = context.new_page()
                        page_errors: list[str] = []
                        console_errors: list[str] = []
                        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                        try:
                            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_selector("#tdChannelsSection", state="attached", timeout=15000)
                            page.wait_for_timeout(300)
                            info = page.evaluate(
                                """() => ({
                                  lsLayout: localStorage.getItem("wolfeden_layout_mode"),
                                  dataLayout: document.documentElement.getAttribute("data-layout"),
                                  hasTeamDenClass: document.documentElement.classList.contains("layout-team-den"),
                                  hasLayoutToggle: Boolean(document.getElementById("layoutModeToggleBtn")),
                                  hasRosterPill: Boolean(document.querySelector('[data-drawer-tab="roster"], .td-roster-pill')),
                                  hasChannelsSection: Boolean(document.getElementById("tdChannelsSection")),
                                  hasPulseStrip: Boolean(document.getElementById("cockpitHealthStrip")),
                                  docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                })"""
                            )
                        finally:
                            context.close()

                        self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                        self.assertEqual(console_errors, [], f"[{label}] console errors: {console_errors}")
                        self.assertIsNone(info["lsLayout"], f"[{label}] stale wolfeden_layout_mode not cleared")
                        self.assertIsNone(info["dataLayout"], f"[{label}] data-layout attribute should be absent")
                        self.assertFalse(info["hasTeamDenClass"], f"[{label}] layout-team-den class lingered")
                        self.assertFalse(info["hasLayoutToggle"], f"[{label}] #layoutModeToggleBtn lingered")
                        self.assertFalse(info["hasRosterPill"], f"[{label}] Team Den Roster pill lingered")
                        self.assertTrue(info["hasChannelsSection"], f"[{label}] #tdChannelsSection missing")
                        self.assertTrue(info["hasPulseStrip"], f"[{label}] top Pulse bar missing")
                        self.assertLessEqual(info["docOverflow"], 1, f"[{label}] overflow: {info['docOverflow']}px")
            finally:
                browser.close()

    def test_retired_team_den_controls_hidden_across_views(self) -> None:
        # wp-06a.96: ".td-hdr-health-pill" left this list - the pill is no longer
        # retired. It is the unified Pack Health + Zero-Drop Recovery control,
        # asserted mounted + visible below.
        retired_selectors = [
            ".td-filters-toggle-row",
            ".td-hub-shortcuts",
            ".td-pane-back-bar",
            ".td-hdr-roster-btn",
            ".td-density-toggle-btn",
            ".td-typing-presence",
        ]
        views = ("threads", "inbox", "command", "settings")

        def handle_onboarding(route) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "ok": True,
                    "install_profile": "existing_complete",
                    "state": "celebration_complete",
                    "dismissed": True,
                }),
            )

        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for vp_name, width, height in self.VIEWPORTS:
                    context = browser.new_context(viewport={"width": width, "height": height})
                    context.add_init_script(
                        """try {
                          localStorage.setItem("wolfeden_theme", "dark");
                          localStorage.removeItem("wolfeden_color_theme");
                        } catch (_) {}"""
                    )
                    page = context.new_page()
                    page.route("**/api/onboarding", handle_onboarding)
                    page_errors: list[str] = []
                    console_errors: list[str] = []
                    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                    try:
                        page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_selector("#tdChannelsSection", state="attached", timeout=15000)
                        page.wait_for_timeout(300)

                        # Switch across Threads, Inbox, Command/Tasks, and Settings
                        for view in views:
                            label = f"{vp_name}/{view}"
                            page.evaluate(
                                """(targetView) => {
                                  const btn = document.querySelector(`#navTabs .nav-tab[data-view="${targetView}"]`);
                                  if (btn) btn.click();
                                }""",
                                view,
                            )
                            page.wait_for_timeout(150)
                            if view == "command":
                                page.evaluate(
                                    """() => {
                                      const tasksBtn = document.querySelector('#commandSidebar [data-view="tasks"]');
                                      if (tasksBtn) tasksBtn.click();
                                    }"""
                                )
                                page.wait_for_timeout(150)

                            state = page.evaluate(
                                """(selectors) => {
                                  const retired = [];
                                  for (const sel of selectors) {
                                    const els = Array.from(document.querySelectorAll(sel));
                                    for (const el of els) {
                                      const cs = getComputedStyle(el);
                                      const r = el.getBoundingClientRect();
                                      retired.push({
                                        sel,
                                        id: el.id || "",
                                        display: cs.display,
                                        width: r.width,
                                        height: r.height,
                                      });
                                    }
                                  }
                                  const pill = document.getElementById("tdHeaderHealthPill");
                                  const pillCs = pill ? getComputedStyle(pill) : null;
                                  const filters = document.getElementById("tdFiltersCollapsible");
                                  const navTabs = document.getElementById("navTabs");
                                  const navCs = navTabs ? getComputedStyle(navTabs) : null;
                                  const navRect = navTabs ? navTabs.getBoundingClientRect() : null;
                                  const navBtns = navTabs
                                    ? Array.from(navTabs.querySelectorAll(".nav-tab")).map((b) => {
                                        const cs = getComputedStyle(b);
                                        const r = b.getBoundingClientRect();
                                        return {
                                          view: b.getAttribute("data-view") || "",
                                          display: cs.display,
                                          width: r.width,
                                          height: r.height,
                                        };
                                      })
                                    : [];
                                  return {
                                    retired,
                                    pillMounted: Boolean(pill),
                                    pillDisplay: pillCs ? pillCs.display : null,
                                    pillInHeader: Boolean(pill && pill.closest("#threadHeader")),
                                    filtersExists: Boolean(filters),
                                    filtersDisplay: filters ? getComputedStyle(filters).display : null,
                                    navTabsExists: Boolean(navTabs),
                                    navTabsDisplay: navCs ? navCs.display : null,
                                    navTabsWidth: navRect ? navRect.width : 0,
                                    navTabsHeight: navRect ? navRect.height : 0,
                                    navBtns,
                                    paneCount: document.querySelectorAll(".sidebar-pane").length,
                                  };
                                }""",
                                retired_selectors,
                            )

                            # Every retired element must be completely hidden (display: none & 0x0 rect)
                            seen_sels = {item["sel"] for item in state["retired"]}
                            for sel in retired_selectors:
                                self.assertIn(sel, seen_sels, f"[{label}] expected retired DOM node for {sel} (zero-DOM-loss)")
                            for item in state["retired"]:
                                self.assertEqual(
                                    item["display"],
                                    "none",
                                    f"[{label}] {item['sel']}#{item['id']} display={item['display']}",
                                )
                                self.assertEqual(
                                    item["width"],
                                    0,
                                    f"[{label}] {item['sel']}#{item['id']} width={item['width']}",
                                )
                                self.assertEqual(
                                    item["height"],
                                    0,
                                    f"[{label}] {item['sel']}#{item['id']} height={item['height']}",
                                )

                            # wp-06a.96: the health pill is NOT retired - it is the unified
                            # Pack Health + Zero-Drop Recovery control, mounted inside the
                            # main thread header and visible in every view and viewport.
                            self.assertTrue(state["pillMounted"], f"[{label}] #tdHeaderHealthPill missing (zero-DOM-loss)")
                            self.assertNotEqual(state["pillDisplay"], "none", f"[{label}] #tdHeaderHealthPill must stay visible")
                            self.assertTrue(state["pillInHeader"], f"[{label}] #tdHeaderHealthPill must sit inside #threadHeader")

                            # Classic filters wrapper must remain mounted and visible on Desktop
                            self.assertTrue(state["filtersExists"], f"[{label}] #tdFiltersCollapsible missing")
                            if vp_name == "desktop":
                                self.assertNotEqual(
                                    state["filtersDisplay"],
                                    "none",
                                    f"[{label}] #tdFiltersCollapsible must remain visible on Desktop",
                                )

                            # Classic #navTabs must remain mounted and cleanly styled (grid, non-zero on desktop/iPad)
                            self.assertTrue(state["navTabsExists"], f"[{label}] #navTabs missing")
                            self.assertNotEqual(state["navTabsDisplay"], "none", f"[{label}] #navTabs hidden")
                            if vp_name in ("desktop", "ipad"):
                                self.assertGreater(state["navTabsWidth"], 0, f"[{label}] #navTabs width=0")
                                self.assertGreater(state["navTabsHeight"], 0, f"[{label}] #navTabs height=0")
                                self.assertEqual(len(state["navBtns"]), 4, f"[{label}] expected 4 #navTabs buttons")
                                for nb in state["navBtns"]:
                                    self.assertNotEqual(nb["display"], "none", f"[{label}] nav-tab {nb['view']} hidden")
                                    self.assertGreater(nb["width"], 0, f"[{label}] nav-tab {nb['view']} width=0")
                                    self.assertGreater(nb["height"], 0, f"[{label}] nav-tab {nb['view']} height=0")
                    finally:
                        context.close()

                    self.assertEqual(page_errors, [], f"[{vp_name}] pageerrors: {page_errors}")
                    self.assertEqual(console_errors, [], f"[{vp_name}] console errors: {console_errors}")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
