"""Comprehensive regression tests for wp-m2a.6 Slack-Authentic Channels UI.

Covers all 6 parts of the Slack-Authentic Channels UI contract:
  1. Sidebar: #tdChannelsSection mounted BEFORE #sessionList (above Direct Messages),
     unboxed seamless styling, single flat collapsible Channels header persisted in
     localStorage (with collapsed unread badge), zero duplicate # Channels header in
     team-den-phase2.js, "Direct Messages" section label, no literal [+] buttons in
     channel header, no 4 stacked uppercase sub-headers.
  2. Unified + New dropdown menu (#newActionMenuBtn, #newActionMenu) with New Agent
     (#openNewModal preserved), New Channel (#newMenuChannelBtn -> __WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__.newChannel),
     and New Council (#newMenuCouncilBtn -> openCouncilModal), strictly clamped inside
     the sidebar without overhang.
  3. Seamless single-row bottom utility row: transparent .sidebar-hearth in Dark &
     Warm Parchment Light themes (no black box, .hearth-caption hidden in Team Den,
     #openCouncilBtn removed) and single-row .mobile-sidebar-footer (4 flat ghost
     buttons, >=44px tap targets, no #mobileOpenCouncilBtn, zero overflow).
  4. Slack-authentic channel stage: no desktop .tdch-view-backbar, hidden empty pin
     banner (rendered only when pinned_summary is non-empty), unboxed .tdch-msg with
     36px rounded-square avatar, floating hover quick-react + reply-in-thread bar
     (inline on touch/mobile), and unified rounded .tdch-composer-box with working
     [data-channel-send] button.
  5. Slack iOS sidebar open/close choreography (<= 820px + touch): tapping #channel
     collapses mobile sidebar, tapping back chevron (<) opens sidebar, td-channel-active
     hides floating #expandSidebarBtn on mobile, mobile-sidebar-open locks body scroll,
     passive-safe edge swipe right opens & swipe left closes sidebar (ignoring code/inputs),
     Escape closes #newActionMenu and open mobile sidebar, bridge exposes mobile helpers.
  6. Anti-overflow / container-containment CSS invariants across Desktop (1440px),
     iPad (820px), and iPhone (375px/390px) containers.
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

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
CHANNELS_JS = ROOT / "packages" / "wolfeden" / "js" / "team-den-channels.js"
PHASE2_JS = ROOT / "packages" / "wolfeden" / "js" / "team-den-phase2.js"
CHANNELS_CSS = ROOT / "packages" / "wolfeden" / "css" / "team-den-channels.css"
NEW_MENU_JS = ROOT / "packages" / "wolfeden" / "js" / "team-den-new-menu.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402
from tests.test_team_den_channels_ui import DOM_HARNESS_JS, FIXTURES_JS  # noqa: E402

install_test_sandbox()


def _run_node(script: str):
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed; JS DOM tests require Node.js")
    with tempfile.TemporaryDirectory(prefix="wp-m2a6-slack-") as tmpdir:
        run_js = pathlib.Path(tmpdir) / "run.js"
        run_js.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(run_js)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            "node script failed (rc=%s)\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (proc.returncode, proc.stdout, proc.stderr)
        )
    text = proc.stdout.strip()
    if not text:
        raise AssertionError("node script printed no JSON\nSTDERR:\n%s" % proc.stderr)
    return json.loads(text)


def _run_dom_async(js_body: str):
    script = (
        "const api = require(" + json.dumps(str(CHANNELS_JS)) + ");\n"
        + "const phase2 = require(" + json.dumps(str(PHASE2_JS)) + ");\n"
        + DOM_HARNESS_JS
        + FIXTURES_JS
        + "(async function () {\n"
        + js_body
        + "\n})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });\n"
    )
    return _run_node(script)


class TestSlackChannelsStaticAndCss(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.channels_bytes = CHANNELS_JS.read_bytes()
        cls.phase2_bytes = PHASE2_JS.read_bytes()
        cls.channels_sheet_bytes = CHANNELS_CSS.read_bytes()
        cls.new_menu_js_bytes = NEW_MENU_JS.read_bytes()
        cls.index_html = cls.index_bytes.decode("utf-8")
        cls.channels_js = cls.channels_bytes.decode("utf-8")
        cls.phase2_js = cls.phase2_bytes.decode("utf-8")
        cls.channels_sheet = cls.channels_sheet_bytes.decode("utf-8")
        cls.new_menu_js = cls.new_menu_js_bytes.decode("utf-8")
        css_out = _run_node(
            "const api = require(" + json.dumps(str(CHANNELS_JS)) + ");\n"
            + "console.log(JSON.stringify({css: api.TEAM_DEN_CHANNELS_CSS, mount: api.TEAM_DEN_CHANNELS_MOUNT_CSS}));\n"
        )
        cls.channels_css = css_out["css"]
        cls.mount_css = css_out["mount"]

    def test_lf_endings_and_no_bom(self) -> None:
        for path, raw in (
            (INDEX_HTML, self.index_bytes),
            (CHANNELS_JS, self.channels_bytes),
            (PHASE2_JS, self.phase2_bytes),
            (CHANNELS_CSS, self.channels_sheet_bytes),
            (NEW_MENU_JS, self.new_menu_js_bytes),
        ):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF endings")

    def test_part1_unboxed_sidebar_and_flat_channels_css(self) -> None:
        self.assertIn(".tdch-sidebar { background: transparent;", self.channels_css)
        self.assertIn("border: none; border-radius: 0; padding: 2px 6px 4px;", self.channels_css)
        self.assertNotIn(".tdch-group-label", self.channels_css)
        self.assertIn(".tdch-channels-toggle", self.channels_css)
        self.assertIn(".tdch-list-sep", self.channels_css)
        # ensureMountCss injects BOTH component CSS and mount CSS into the browser DOM
        self.assertIn("TEAM_DEN_CHANNELS_CSS + \"\\n\" + TEAM_DEN_CHANNELS_MOUNT_CSS", self.channels_js)

    def test_part2_unified_new_dropdown_menu_and_clamping(self) -> None:
        for hook in (
            'id="newActionMenuWrap"',
            'id="newActionMenuBtn"',
            'aria-haspopup="menu"',
            'aria-controls="newActionMenu"',
            'id="newActionMenu"',
            'role="menu"',
            'id="openNewModal"',
            'data-new-menu-action="agent"',
            'id="newMenuChannelBtn"',
            'data-new-menu-action="channel"',
            'id="newMenuCouncilBtn"',
            'data-new-council="true"',
            'data-new-menu-action="council"',
        ):
            self.assertIn(hook, self.index_html, f"Missing + New dropdown hook: {hook}")

        # Anti-overhang clamping rules on .new-action-menu. The wp-m2a.6 Monolith
        # Freeze (CLAUDE.md §22) extraction moved the Team Den channels rules to
        # css/team-den-channels.css and the + New menu wiring to
        # js/team-den-new-menu.js; index.html loads each exactly once.
        self.assertIn('<link rel="stylesheet" href="/css/team-den-channels.css">', self.index_html)
        self.assertIn('<script src="/js/team-den-new-menu.js"></script>', self.index_html)
        self.assertIn(".new-action-menu {", self.channels_sheet)
        self.assertIn("min-width: 184px;", self.channels_sheet)
        self.assertIn("max-width: calc(100% - 8px);", self.channels_sheet)
        self.assertIn("box-sizing: border-box;", self.channels_sheet)
        self.assertIn('html[data-layout="team-den"] .new-action-menu {', self.channels_sheet)

        # Wiring: New Channel invokes __WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__.newChannel()
        self.assertIn("window.__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__", self.new_menu_js)
        self.assertIn("mount.newChannel()", self.new_menu_js)
        self.assertRegex(self.new_menu_js, r"newMenuCouncilBtn[\s\S]{0,240}openCouncilModal\(\)")
        # The inline Escape chain stays thin: it delegates to the extracted module.
        self.assertIn("if (window.WolfeDenTeamDenNewMenu && window.WolfeDenTeamDenNewMenu.isNewActionMenuOpen()) { window.WolfeDenTeamDenNewMenu.setNewActionMenuOpen(false); return; }", self.index_html)
        self.assertIn("window.WolfeDenTeamDenNewMenu = {", self.new_menu_js)
        self.assertIn("setNewActionMenuOpen: setNewActionMenuOpen", self.new_menu_js)
        self.assertIn("isNewActionMenuOpen: isNewActionMenuOpen", self.new_menu_js)

    def test_part3_seamless_desktop_hearth_and_mobile_footer(self) -> None:
        # Council button removed from both footers
        hearth_start = self.index_html.index('id="hearthCard"')
        hearth_end = self.index_html.index('id="mobileSidebarFooter"', hearth_start)
        hearth_html = self.index_html[hearth_start:hearth_end]
        self.assertNotIn('id="openCouncilBtn"', hearth_html)
        self.assertIn('id="hearthDot"', hearth_html)
        self.assertIn('id="hearthText"', hearth_html)

        mobile_end = self.index_html.index("</aside>", hearth_end)
        mobile_html = self.index_html[hearth_end:mobile_end]
        self.assertNotIn('id="mobileOpenCouncilBtn"', mobile_html)
        # Exactly 4 utility buttons/links in mobile footer (Guide, About, UI Mode, Theme)
        self.assertEqual(mobile_html.count('class="hearth-pill-btn'), 4)

        # Seamless transparent Team Den .sidebar-hearth in Dark and Light themes
        # (extracted to css/team-den-channels.css by the wp-m2a.6 Monolith Freeze)
        self.assertIn('html[data-layout="team-den"] .sidebar-hearth {', self.channels_sheet)
        self.assertIn("background: transparent;", self.channels_sheet)
        self.assertIn('html[data-theme="light"][data-layout="team-den"] .sidebar-hearth,', self.channels_sheet)
        self.assertIn('html[data-layout="team-den"] .sidebar-hearth .hearth-caption {\n  display: none;', self.channels_sheet)

        # Mobile single-row >=44px footer
        self.assertIn("background: var(--td-sidebar, var(--sidebar));", self.channels_sheet)
        self.assertIn("min-height: 44px;", self.channels_sheet)

    def test_part4_slack_stage_unboxed_messages_hover_bar_and_composer(self) -> None:
        # No desktop backbar created in mount chrome
        self.assertNotIn("tdch-view-backbar", self.channels_js)
        self.assertNotIn("← Threads", self.channels_js)

        # Unboxed flush-left message stream with 36px rounded-square avatar
        self.assertIn(".tdch-msg { background: transparent; border: none; border-radius: 0; padding: 6px 20px 6px 68px;", self.channels_css)
        self.assertIn(".tdch-msg-avatar { width: 36px; height: 36px; border-radius: 8px; position: absolute; left: 20px; top: 6px;", self.channels_css)

        # Floating hover quick-react bar on desktop, inline static on touch/mobile
        self.assertIn(".tdch-quick-react { position: absolute; top: -12px; right: 16px;", self.channels_css)
        self.assertIn("@media (hover: none), (max-width: 820px)", self.mount_css)
        self.assertIn(".tdch-quick-react { position: static; opacity: 1; pointer-events: auto;", self.mount_css)

        # Unified rounded composer box + send button + clamped mention popover
        self.assertIn(".tdch-composer-box { border: 1px solid", self.channels_css)
        self.assertIn("border-radius: 10px;", self.channels_css)
        self.assertIn(".tdch-send-btn", self.channels_css)
        self.assertIn(".tdch-mention-pop { position: absolute; bottom: calc(100% + 6px); left: 0; right: 0; max-width: 100%;", self.channels_css)

    def test_part5_ios_choreography_bridge_swipe_scroll_lock_and_no_floating_expand_btn(self) -> None:
        # Bridge exports
        bridge_idx = self.index_html.index("window._wolfedenTeamDenBridge = {")
        bridge_end = self.index_html.index("\n  };", bridge_idx)
        bridge_slice = self.index_html[bridge_idx:bridge_end]
        for key in ("setSidebarCollapsed:", "isSidebarCollapsed:", "isMobileLayout:", "openCouncilModal:"):
            self.assertIn(key, bridge_slice, f"Missing bridge method: {key}")

        # Scroll lock + hide floating expand button when channel view is active on
        # mobile (mobile drawer CSS extracted to css/team-den-channels.css; the
        # inline setSidebarCollapsed scroll-lock toggle stays in index.html)
        self.assertIn('document.body.classList.toggle("mobile-sidebar-open", isMobileLayout() && !isCollapsed);', self.index_html)
        self.assertIn("body.mobile-sidebar-open {\n    overflow: hidden;\n  }", self.channels_sheet)
        self.assertIn(".app.td-channel-active .sidebar-expand-btn {\n    display: none !important;\n  }", self.channels_sheet)
        self.assertIn("width: min(86vw, 340px);", self.channels_sheet)
        self.assertIn("cubic-bezier(0.22, 1, 0.36, 1)", self.channels_sheet)

        # Passive-safe touch edge swipe gesture + ignore list (extracted to
        # js/team-den-new-menu.js by the wp-m2a.6 Monolith Freeze)
        self.assertIn("wireMobileSidebarEdgeSwipe", self.new_menu_js)
        self.assertIn("pre, code, .table-wrap, input, textarea, select", self.new_menu_js)
        self.assertIn("swipeStartX <= 32", self.new_menu_js)
        self.assertIn("dx >= 48", self.new_menu_js)
        self.assertIn("dx <= -48", self.new_menu_js)
        self.assertIn("{ passive: true }", self.new_menu_js)

    def test_part6_container_containment_and_narrow_mobile_breakpoints(self) -> None:
        # Channels CSS containment
        for sel in (
            "#tdChannelsSection {",
            "#tdChannelsView {",
            ".tdch-view-timeline {",
            ".tdch-header {",
            ".tdch-timeline {",
            ".tdch-composer-box {",
            ".tdch-sidebar {",
        ):
            combined = self.channels_css + "\n" + self.mount_css
            self.assertIn(sel, combined, f"Missing container CSS rule: {sel}")
            idx = combined.index(sel)
            rule = combined[idx : combined.index("}", idx)]
            self.assertIn("box-sizing: border-box", rule, f"{sel} must set box-sizing: border-box")
            self.assertIn("max-width:", rule, f"{sel} must clamp max-width")
            self.assertIn("min-width: 0", rule, f"{sel} must set min-width: 0")

        # Narrow mobile breakpoints (<= 560px hides noisy header pills; <= 520px tightens message gutter & composer)
        self.assertIn("@media (max-width: 820px)", self.mount_css)
        self.assertIn(".tdch-mobile-back-btn { display: inline-flex; }", self.mount_css)
        self.assertIn("@media (max-width: 560px)", self.mount_css)
        self.assertIn(".tdch-zero-token-badge, .tdch-header-filters { display: none; }", self.mount_css)
        self.assertIn("@media (max-width: 520px)", self.mount_css)
        self.assertIn("padding: 6px 12px 6px 54px;", self.mount_css)
        self.assertIn("max-width: calc(100% - 20px);", self.mount_css)


class TestSlackChannelsDomBehavior(unittest.TestCase):
    def test_channels_mounted_above_direct_messages_with_zero_duplicate_header(self) -> None:
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin, bridge = dom.bridge;
// Seed #sessionList with a council row + a direct session row so enhanceSidebar runs fully.
var councilHdr = makeEl("DIV");
councilHdr.className = "council-list-hdr";
var councilWrap = makeEl("DIV");
councilWrap.className = "council-row-wrap";
var alphaWrap = makeEl("DIV");
alphaWrap.className = "session-row-wrap tier-alpha";
var alphaBtn = makeEl("BUTTON");
alphaBtn.className = "session-item tier-alpha";
alphaBtn.setAttribute("data-id", "alpha_1");
var titleRow = makeEl("DIV");
titleRow.className = "session-title-row";
var titleSpan = makeEl("SPAN");
titleSpan.className = "session-title";
titleSpan.textContent = "Sable";
titleRow.appendChild(titleSpan);
alphaBtn.appendChild(titleRow);
alphaWrap.appendChild(alphaBtn);
dom.sessionList.children = [];
dom.sessionList.appendChild(councilHdr);
dom.sessionList.appendChild(councilWrap);
dom.sessionList.appendChild(alphaWrap);

phase2.initTeamDenPhase2(doc, fakeWin, bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, bridge, fakeWin);
await tick(); await tick();

var section = doc.getElementById(api.SECTION_ID);
var secIdx = dom.appSidebar.children.indexOf(section);
var listIdx = dom.appSidebar.children.indexOf(dom.sessionList);

// Inspect #sessionList sections built by enhanceSidebar
var tdSections = dom.sessionList.querySelectorAll("[data-td-section]");
var sectionKeys = tdSections.map(function (s) { return s.getAttribute("data-td-section"); });
var directLabelEl = dom.sessionList.querySelector(".td-section-label");

console.log(JSON.stringify({
  secIdx: secIdx,
  listIdx: listIdx,
  sectionBeforeSessionList: secIdx !== -1 && listIdx !== -1 && secIdx < listIdx,
  sectionKeys: sectionKeys,
  directLabel: directLabelEl ? directLabelEl.textContent : "",
  hasGlobalAlias: fakeWin.__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__ === fakeWin[api.MOUNT_KEY],
  hasNewChannelFn: typeof fakeWin.__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__.newChannel === "function",
  sidebarHasNoGroupLabels: section.innerHTML.indexOf("tdch-group-label") === -1,
  sidebarHasNoLiteralPlus: section.innerHTML.indexOf(">[+]</button>") === -1,
}));
""")
        self.assertTrue(out["sectionBeforeSessionList"])
        self.assertNotIn("channels", out["sectionKeys"], "must not create duplicate # Channels inside #sessionList")
        self.assertIn("direct", out["sectionKeys"])
        self.assertEqual(out["directLabel"], "Direct Messages")
        self.assertTrue(out["hasGlobalAlias"])
        self.assertTrue(out["hasNewChannelFn"])
        self.assertTrue(out["sidebarHasNoGroupLabels"])
        self.assertTrue(out["sidebarHasNoLiteralPlus"])

    def test_channels_collapsible_toggle_persists_and_shows_unread_badge(self) -> None:
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin, bridge = dom.bridge;
var store = Object.create(null);
fakeWin.localStorage = {
  getItem: function (k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
  setItem: function (k, v) { store[k] = String(v); },
};

phase2.initTeamDenPhase2(doc, fakeWin, bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, bridge, fakeWin);
await tick(); await tick();

var section = doc.getElementById(api.SECTION_ID);
var initialExpanded = section.innerHTML.indexOf('data-tdch-collapsed="false"') !== -1
  && section.innerHTML.indexOf('aria-expanded="true"') !== -1;

// Click collapsible toggle -> collapses and persists in localStorage
var toggleStub = makeEl("BUTTON");
toggleStub.setAttribute("data-tdch-channels-toggle", "true");
section.appendChild(toggleStub);
toggleStub.dispatch("click");

var afterCollapseHtml = section.innerHTML;
var persistedCollapsed = store[api.CHANNELS_COLLAPSE_LS_KEY];
var hasCollapsedUnreadBadge = afterCollapseHtml.indexOf("data-channels-collapsed-unread=") !== -1;
var bodyHidden = afterCollapseHtml.indexOf('data-tdch-channels-body="true" hidden') !== -1;

// Click again -> expands and persists "0"
var toggleStub2 = makeEl("BUTTON");
toggleStub2.setAttribute("data-tdch-channels-toggle", "true");
section.appendChild(toggleStub2);
toggleStub2.dispatch("click");

var persistedExpanded = store[api.CHANNELS_COLLAPSE_LS_KEY];
var expandedAgain = section.innerHTML.indexOf('data-tdch-collapsed="false"') !== -1;

console.log(JSON.stringify({
  initialExpanded: initialExpanded,
  persistedCollapsed: persistedCollapsed,
  hasCollapsedUnreadBadge: hasCollapsedUnreadBadge,
  bodyHidden: bodyHidden,
  persistedExpanded: persistedExpanded,
  expandedAgain: expandedAgain,
}));
""")
        self.assertTrue(out["initialExpanded"])
        self.assertEqual(out["persistedCollapsed"], "1")
        self.assertTrue(out["hasCollapsedUnreadBadge"])
        self.assertTrue(out["bodyHidden"])
        self.assertEqual(out["persistedExpanded"], "0")
        self.assertTrue(out["expandedAgain"])

    def test_mobile_channel_select_back_chevron_and_app_active_class(self) -> None:
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin, bridge = dom.bridge;
var appEl = makeEl("DIV");
appEl.id = "appRoot";
appEl.className = "app";
dom.body.appendChild(appEl);

var sidebarCalls = [];
bridge.isMobileLayout = function () { return true; };
bridge.setSidebarCollapsed = function (collapsed, persist) {
  sidebarCalls.push({ collapsed: collapsed, persist: persist });
};

phase2.initTeamDenPhase2(doc, fakeWin, bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, bridge, fakeWin);
await tick(); await tick();

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);

// Tap a channel on mobile -> opens view, collapses sidebar, sets td-channel-active on .app
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

var activeClassOnSelect = appEl.classList.contains("td-channel-active");
var collapsedOnSelect = sidebarCalls.length === 1 && sidebarCalls[0].collapsed === true;
var headerHtml = view.querySelector(".tdch-view-header-slot").innerHTML;
var hasMobileBackBtn = headerHtml.indexOf('data-tdch-open-sidebar="true"') !== -1;
var hasNoDesktopBackbar = view.querySelector(".tdch-view-backbar") === null;

// Tap mobile back chevron (<) -> opens sidebar
var backBtn = makeEl("BUTTON");
backBtn.setAttribute("data-tdch-open-sidebar", "true");
view.appendChild(backBtn);
backBtn.dispatch("click");
var openedOnBackTap = sidebarCalls.length === 2 && sidebarCalls[1].collapsed === false;

// Closing channel view clears td-channel-active
fakeWin[api.MOUNT_KEY].closeChannelView();
var activeClassAfterClose = appEl.classList.contains("td-channel-active");

console.log(JSON.stringify({
  activeClassOnSelect: activeClassOnSelect,
  collapsedOnSelect: collapsedOnSelect,
  hasMobileBackBtn: hasMobileBackBtn,
  hasNoDesktopBackbar: hasNoDesktopBackbar,
  openedOnBackTap: openedOnBackTap,
  activeClassAfterClose: activeClassAfterClose,
}));
""")
        self.assertTrue(out["activeClassOnSelect"])
        self.assertTrue(out["collapsedOnSelect"])
        self.assertTrue(out["hasMobileBackBtn"])
        self.assertTrue(out["hasNoDesktopBackbar"])
        self.assertTrue(out["openedOnBackTap"])
        self.assertFalse(out["activeClassAfterClose"])

    def test_composer_send_button_enables_on_draft_and_posts_on_click(self) -> None:
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin, bridge = dom.bridge;
phase2.initTeamDenPhase2(doc, fakeWin, bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, bridge, fakeWin);
await tick(); await tick();

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

var composerSlot = view.querySelector(".tdch-view-composer");
var initialDisabled = composerSlot.innerHTML.indexOf('data-channel-send="true" aria-label="Send message" disabled') !== -1;

// Stub composer interactive elements inside composerSlot
var ta = makeEl("TEXTAREA");
ta.setAttribute("data-channel-composer-input", "true");
ta.value = "";
var sendBtn = makeEl("BUTTON");
sendBtn.setAttribute("data-channel-send", "true");
sendBtn.setAttribute("disabled", "");
sendBtn.disabled = true;
composerSlot.appendChild(ta);
composerSlot.appendChild(sendBtn);

// Typing enables the send button and adds .is-ready
ta.value = "Deploying fix now";
ta.selectionStart = ta.value.length;
ta.dispatch("input");
var enabledAfterType = !sendBtn.disabled && sendBtn.classList.contains("is-ready");

// Clicking [data-channel-send] posts the message
sendBtn.dispatch("click");
await tick(); await tick();

var postCalls = fakeWin.fetch.calls.filter(function (c) { return c.key === "POST /api/channels/c-ops/messages"; });
var rawBody = postCalls.length ? postCalls[0].body : null;
var parsedBody = typeof rawBody === "string" ? JSON.parse(rawBody) : rawBody;
var postedBody = parsedBody && parsedBody.body ? parsedBody.body : "";

// Timeline quick-react bar includes reply-in-thread icon button
var timelineHtml = view.querySelector(".tdch-view-timeline").innerHTML;
var hasReplyInThreadHoverBtn = timelineHtml.indexOf('class="tdch-thread-action-btn"') !== -1
  && timelineHtml.indexOf('title="Reply in thread"') !== -1;

console.log(JSON.stringify({
  initialDisabled: initialDisabled,
  enabledAfterType: enabledAfterType,
  postCount: postCalls.length,
  postedBody: postedBody,
  hasReplyInThreadHoverBtn: hasReplyInThreadHoverBtn,
}));
""")
        self.assertTrue(out["initialDisabled"])
        self.assertTrue(out["enabledAfterType"])
        self.assertEqual(out["postCount"], 1)
        self.assertEqual(out["postedBody"], "Deploying fix now")
        self.assertTrue(out["hasReplyInThreadHoverBtn"])


if __name__ == "__main__":
    unittest.main()
