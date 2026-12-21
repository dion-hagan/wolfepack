#!/usr/bin/env python3
"""Hermetic tests for the redesigned Right Side Workspace Panel (Bead wp-uu3).

The feature lives entirely in ``packages/wolfeden/index.html``:

* a CSS block (``/* --- Right Side Workspace Panel (wp-uu3) --- */``) with the
  panel shell (open / expanded / resizing / fullscreen width rules), the
  drag-resize handle, the header search + panel triggers, the 4-tab bar, the
  artifacts gallery/stage, the in-chat search head, the ``<mark>`` hit
  highlights, the jump-to-message flash, the phone overlay and the
  reduced-motion media query, plus the light-theme parity rules across all
  three theme selectors;
* a pure, DOM-free helper block
  (``// --- Right Side Panel Pure Helpers (wp-uu3) ---``) with the width
  clamping / 50-50 expand / tab normalization / timestamp / activity-badge
  helpers, the thread artifact extractor (HTML/SVG reports, 10+ line code,
  mermaid/markdown docs, dispatch cards, safe images) and the in-chat search
  engine (scopes, case sensitivity, offsets, snippets);
* the controller & wiring block
  (``// --- Right Side Panel Controller & Wiring (wp-uu3) ---``) with
  setDrawerTab / setDrawerOpen / setDrawerExpanded /
  openHtmlReportInSidePanel, the sandboxed artifact preview iframes, the safe
  ``<mark>`` highlighting via splitText/replaceChild, the search tab
  controller and the drag-resize wiring.

The suite mirrors ``tests/test_ux_slim_chrome_polish.py`` and is organised in
five groups:

1. Static invariants: file hygiene, marker uniqueness and order, the
   preserved and the new DOM ids, the 4 clean tabs, the report-card "Open in
   Panel" wiring, the iframe sandbox policy, the keyboard shortcuts and the
   global time-zone rule (no hardcoded region strings; ``timeZoneName:
   "short"``).
2. Dark + light theme CSS parity across the wp-uu3 block.
3. The pure helpers, extracted verbatim between their marker comments and
   executed in throwaway Node processes (no browser, no DOM, no network).
4. The controller, extracted verbatim together with the pure helpers and
   executed in Node against a simulated DOM (mock elements, a TreeWalker over
   mock text nodes) so the tab/open/expand state machine, the "Open in Panel"
   hand-off, the safe ``<mark>`` highlighting and the resize wiring are
   covered.
5. ``node --check`` over every inline ``<script>`` body.

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load, every Node run happens in a per-test ``tempfile.TemporaryDirectory``,
and no live WolfeDen state is read or written.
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

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# --- Marker comments delimiting the wp-uu3 blocks in index.html --------------

_MARKER_CSS = "/* --- Right Side Workspace Panel (wp-uu3) --- */"
_MARKER_CSS_END = "/* --- End Right Side Workspace Panel (wp-uu3) --- */"
_MARKER_HELPERS = "// --- Right Side Panel Pure Helpers (wp-uu3) ---"
_MARKER_HELPERS_END = "// --- End Right Side Panel Pure Helpers (wp-uu3) ---"
_MARKER_CTL = "// --- Right Side Panel Controller & Wiring (wp-uu3) ---"
_MARKER_CTL_END = "// --- End Right Side Panel Controller & Wiring (wp-uu3) ---"

_MARKER_PAIRS = (
    (_MARKER_CSS, _MARKER_CSS_END),
    (_MARKER_HELPERS, _MARKER_HELPERS_END),
    (_MARKER_CTL, _MARKER_CTL_END),
)

# Drawer DOM ids that predate wp-uu3 and must survive the redesign.
PRESERVED_IDS = (
    "sideDrawer", "hdrDrawerBtn", "drawerTabChanges", "drawerTabTerminal",
    "drawerChangesBody", "drawerTerminalBody", "drawerTerminalBadge",
    "refreshDiffBtn", "closeDrawerBtn",
)

# The wp-uu3 workspace-panel DOM ids: header triggers, the 4 tabs + badges,
# the resize handle, the artifacts gallery/stage and the search tab controls.
NEW_PANEL_IDS = (
    "hdrSearchBtn", "hdrDrawerActivityBadge", "drawerResizeHandle",
    "drawerTabArtifacts", "drawerTabSearch", "drawerArtifactsBadge",
    "drawerSearchBadge", "drawerChangesBadge", "drawerExpandBtn",
    "drawerArtifactsBody", "drawerSearchBody", "artifactsFilterBar",
    "artifactPrevBtn", "artifactStepCounter", "artifactNextBtn",
    "artifactsStrip", "artifactStage", "drawerSearchInput",
    "drawerSearchCounter", "drawerSearchCaseBtn", "drawerSearchPrevBtn",
    "drawerSearchNextBtn", "drawerSearchClearBtn", "drawerSearchScopes",
    "drawerSearchResults",
)

# The 5 clean tabs in markup order: (button id, data-dtab, visible label).
DRAWER_TABS_MARKUP = (
    ("drawerTabSide", "side", "Side"),
    ("drawerTabArtifacts", "artifacts", "Artifacts"),
    ("drawerTabSearch", "search", "Search"),
    ("drawerTabChanges", "changes", "Changes"),
    ("drawerTabTerminal", "terminal", "Console"),
)

# The three theme selectors the light parity rules must cover.
LIGHT_PREFIXES = (
    ':root[data-theme="light"] ',
    "body.theme-light ",
    "body.light ",
)

# Surfaces the light theme must restyle (brief: parity across all three
# prefixes for each of these selectors).
LIGHT_PARITY_SELECTORS = (
    "#sideDrawer", ".drawer-tabs", ".drawer-tab.active", ".hdr-drawer-badge",
    ".artifact-chip", ".artifact-stage", ".artifact-shift-badge",
    ".artifact-pin-badge", ".artifact-stage-actions button.is-pinned",
    ".drawer-search-input-wrap",
    ".search-result-item", "mark.chat-search-hit",
    "mark.chat-search-hit.is-current",
)

# Timezone strings that must never appear in the wp-uu3 blocks (global TZ
# rule, bead brg_e1ee2d4907): the panel formats in the browser-local zone.
FORBIDDEN_TZ_LITERALS = (
    "America/Los_Angeles", '"PST"', '"PDT"', '"PT"', "'PST'", "'PDT'", "'PT'",
)


def _extract_inline_js(html: str) -> str:
    """All inline <script> bodies concatenated (same recipe as the siblings)."""
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


def _extract_block(html: str, start_marker: str, end_marker: str) -> str:
    """Slice the text between two marker comments (start marker included)."""
    assert html.count(start_marker) == 1, "marker not unique: %r" % start_marker
    assert html.count(end_marker) == 1, "marker not unique: %r" % end_marker
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


def _extract_function(html: str, name: str) -> str:
    """Verbatim source of ``function <name>(...) { ... }`` (brace matched)."""
    start = html.index("function %s(" % name)
    brace = html.index("{", start)
    depth = 0
    for i in range(brace, len(html)):
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
    raise AssertionError("unbalanced function body: %s" % name)


def _element_slice(html: str, element_id: str) -> str:
    """The full markup of the element carrying ``id="<element_id>"``."""
    id_idx = html.index('id="%s"' % element_id)
    open_start = html.rfind("<", 0, id_idx)
    tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9-]*)", html[open_start:])
    assert tag_match, "no opening tag found for id=%s" % element_id
    tag = tag_match.group(1)
    pattern = re.compile(r"</?%s\b[^>]*>" % re.escape(tag), re.I)
    depth = 1
    pos = html.index(">", id_idx) + 1
    while depth > 0:
        match = pattern.search(html, pos)
        assert match, "unbalanced <%s> for id=%s" % (tag, element_id)
        depth += -1 if match.group(0).startswith("</") else 1
        pos = match.end()
    return html[open_start:pos]


class _SourceSuite(unittest.TestCase):
    """The wp-uu3 blocks extracted from index.html."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.drawer = _element_slice(cls.html, "sideDrawer")
        cls.css = _extract_block(cls.html, _MARKER_CSS, _MARKER_CSS_END)
        cls.helpers = _extract_block(cls.html, _MARKER_HELPERS, _MARKER_HELPERS_END)
        cls.ctl = _extract_block(cls.html, _MARKER_CTL, _MARKER_CTL_END)


class _NodeSuite(unittest.TestCase):
    """Node availability + the throwaway-runner recipe used by every group."""

    def _node(self) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def _run_js(self, prefix, js_block, ok_marker: str, runner_name: str) -> None:
        """Run ``prefix + js_block`` in Node inside a throwaway directory."""
        node = self._node()
        harness = "\n".join(tuple(prefix) + (js_block,))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode,
            0,
            "%s failed:\nstdout:\n%s\nstderr:\n%s" % (runner_name, proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout, "%s did not reach its end marker" % runner_name)

# ---------------------------------------------------------------------------
# Group 1: static invariants
# ---------------------------------------------------------------------------


class TestRightSidePanelStaticInvariants(_SourceSuite):
    """Markup, marker and wiring invariants that need no browser."""

    # -- file hygiene ---------------------------------------------------------

    def test_index_html_is_utf8_without_bom_and_uses_lf(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings only")
        raw.decode("utf-8")  # raises when the file is not valid UTF-8

    def test_this_test_file_has_no_bom_and_uses_lf(self):
        raw = pathlib.Path(__file__).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "this test file must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "this test file must use LF line endings only")

    # -- markers ----------------------------------------------------------------

    def test_wp_uu3_markers_appear_exactly_once_in_order(self):
        for start, end in _MARKER_PAIRS:
            self.assertEqual(self.html.count(start), 1, "marker not unique: %r" % start)
            self.assertEqual(self.html.count(end), 1, "marker not unique: %r" % end)
            self.assertLess(self.html.index(start), self.html.index(end),
                            "marker order broken: %r" % start)
        # The three blocks are sequential: CSS, then helpers, then controller.
        css_end = self.html.index(_MARKER_CSS_END)
        helpers_start = self.html.index(_MARKER_HELPERS)
        ctl_start = self.html.index(_MARKER_CTL)
        self.assertLess(css_end, helpers_start)
        self.assertLess(helpers_start, ctl_start)

    # -- DOM ids ----------------------------------------------------------------

    def test_preserved_drawer_ids_present_and_unique(self):
        for dom_id in PRESERVED_IDS:
            self.assertEqual(self.html.count('id="%s"' % dom_id), 1,
                             "id %s must appear exactly once" % dom_id)

    def test_new_workspace_panel_ids_present_and_unique(self):
        for dom_id in NEW_PANEL_IDS:
            self.assertEqual(self.html.count('id="%s"' % dom_id), 1,
                             "id %s must appear exactly once" % dom_id)

    # -- the 4 clean tabs --------------------------------------------------------

    def test_four_clean_tabs_inside_the_drawer(self):
        tabs_pos = self.drawer.index('class="drawer-tabs"')
        self.assertEqual(self.drawer.count("data-dtab="), 5,
                         "the tab bar must hold exactly 5 tabs")
        prev = -1
        for btn_id, dtab, label in DRAWER_TABS_MARKUP:
            pos = self.drawer.index('id="%s"' % btn_id)
            self.assertGreater(pos, tabs_pos, "%s must sit inside .drawer-tabs" % btn_id)
            self.assertGreater(pos, prev, "tab order broken at %s" % btn_id)
            prev = pos
            self.assertRegex(self.drawer[pos:pos + 280],
                             r'data-dtab="%s"[^>]*>(?:\s*<span[^>]*>.*?</span>)?\s*%s' % (re.escape(dtab), re.escape(label)))
        # The drawer also carries the five matching tabpanel bodies.
        for body_id in ("drawerSideBody", "drawerArtifactsBody", "drawerSearchBody",
                        "drawerChangesBody", "drawerTerminalBody"):
            self.assertIn('id="%s"' % body_id, self.drawer)

    def test_tab_bar_keeps_the_internal_terminal_ids(self):
        # The visible label is "Console", but the internal id stays "terminal".
        self.assertIn('id="drawerTabTerminal" data-dtab="terminal"', self.drawer)
        self.assertIn(">Console", self.drawer)
        # The state default and the controller comparisons still use it.
        self.assertIn('drawerTab: "changes"', self.html)
        self.assertIn("normalizeDrawerTab(tab)", self.ctl)
        self.assertIn('next === "terminal"', self.ctl)
        self.assertIn('tab === "terminal"', self.ctl)

    # -- report card hand-off -----------------------------------------------------

    def test_report_card_open_in_panel_button_wired(self):
        card_fn = _extract_function(self.html, "buildHtmlReportCardHtml")
        self.assertIn('data-report-open-panel="1"', card_fn)
        self.assertIn("Open in Panel", card_fn)
        # Exactly one occurrence in the whole document.
        self.assertEqual(self.html.count('data-report-open-panel="1"'), 1)
        # The panel button sits in the card head action cluster.
        self.assertIn("segHtml + panelBtn + expandBtn + copyBtn", card_fn)
        # Streaming cards disable the button.
        self.assertIn('(streaming ? " disabled" : "")', card_fn)
        # The delegated click hands the card to the side panel.
        self.assertIn('t.closest("[data-report-open-panel]")', self.html)
        self.assertIn("openHtmlReportInSidePanel({ rawCode: raw, lang: lang, cardKey: cardId",
                      self.html)

    # -- iframe sandbox policy ------------------------------------------------------

    def test_controller_iframes_are_strictly_sandboxed(self):
        tags = re.findall(r"<iframe[^>]*>", self.ctl)
        self.assertTrue(tags, "the controller block must build at least one iframe")
        for tag in tags:
            sandbox = re.search(r'sandbox="([^"]*)"', tag)
            self.assertIsNotNone(sandbox, "iframe without a sandbox attribute: %s" % tag[:120])
            self.assertEqual(sandbox.group(1), "allow-scripts",
                             "iframe sandbox must be exactly allow-scripts: %s" % tag[:160])
            for forbidden in ("allow-same-origin", "allow-popups", "allow-forms",
                              "allow-top-navigation"):
                self.assertNotIn(forbidden, tag,
                                 "iframe grants %s: %s" % (forbidden, tag[:160]))

    # -- keyboard shortcuts -------------------------------------------------------------

    def test_ctrl_j_toggles_the_drawer(self):
        pat = re.compile(
            r'\(ev\.ctrlKey \|\| ev\.metaKey\) && !ev\.shiftKey && !ev\.altKey'
            r' && ev\.key\.toLowerCase\(\) === "j"'
        )
        m = pat.search(self.html)
        self.assertIsNotNone(m, "the Ctrl+J handler is gone")
        window = self.html[m.start():m.start() + 400]
        self.assertIn("setDrawerOpen(!state.drawerOpen)", window)
        self.assertIn('state.view === "threads"', window)

    def test_ctrl_shift_f_opens_the_panel_search_on_an_active_thread(self):
        pat = re.compile(
            r'\(ev\.ctrlKey \|\| ev\.metaKey\) && ev\.shiftKey && !ev\.altKey'
            r' && ev\.key\.toLowerCase\(\) === "f"'
        )
        m = pat.search(self.html)
        self.assertIsNotNone(m, "the Ctrl+Shift+F handler is gone")
        window = self.html[m.start():m.start() + 420]
        self.assertIn("openDrawerSearch(true)", window)
        self.assertIn('state.view === "threads" && (state.activeId || state.activeCouncilId)',
                      window)

    def test_recall_modal_listener_defers_to_a_prevented_event(self):
        # The Recall modal keeps its own Ctrl+Shift+F, but only when the panel
        # search did not consume the event first. The Recall controller lives
        # in packages/wolfeden/js/recall-modal.js (loaded by index.html).
        self.assertIn('<script src="/js/recall-modal.js"></script>', self.html)
        recall_js = (WOLFEDEN_DIR / "js" / "recall-modal.js").read_text(encoding="utf-8")
        pat = re.compile(
            r'(?:window|global)\.addEventListener\("keydown", function \(ev\) \{\s*'
            r'if \(ev\.defaultPrevented\) return;\s*'
            r'if \(\(ev\.ctrlKey \|\| ev\.metaKey\) && ev\.shiftKey'
            r' && ev\.key\.toLowerCase\(\) === "f"\) \{\s*'
            r'ev\.preventDefault\(\);\s*'
            r'(?:window\._openRecallModal|openRecallModal)\(\);'
        )
        self.assertIsNotNone(pat.search(recall_js),
                             "the Recall modal listener lost its defaultPrevented guard")

    # -- global timezone rule (brg_e1ee2d4907) ---------------------------------------

    def test_no_hardcoded_timezone_in_wp_uu3_blocks(self):
        for literal in FORBIDDEN_TZ_LITERALS:
            self.assertNotIn(literal, self.helpers, "hardcoded TZ in helpers: %r" % literal)
            self.assertNotIn(literal, self.ctl, "hardcoded TZ in controller: %r" % literal)
        # Formatting goes through Intl with the browser-local zone.
        self.assertIn("Intl.DateTimeFormat", self.helpers)
        self.assertIn('timeZoneName: "short"', self.helpers)

    # -- block shape ----------------------------------------------------------------------

    def test_pure_helper_block_is_dom_free(self):
        for token in ("document.", "window.", "localStorage", "getElementById", "fetch("):
            self.assertNotIn(token, self.helpers,
                             "the pure helpers block must stay DOM-free (%r found)" % token)

    def test_blocks_define_their_functions(self):
        helper_fns = (
            "normalizeDrawerTab", "clampDrawerWidth", "computeExpandedDrawerWidth",
            "toggleDrawerExpandState", "formatPanelTimestamp", "computeDrawerActivityBadge",
            "extractThreadArtifacts", "filterThreadArtifacts", "stepArtifactIndex",
            "buildArtifactDownloadName", "searchThreadMessages", "stepSearchMatchIndex",
            "resolveShiftLineageRoot", "resolveShiftLineageKey", "collectPriorShiftIds",
            "formatArtifactShiftBadge", "artifactIdentityKey",
            "buildPersistedSidePanelRecord", "parsePersistedSidePanelStore",
            "upsertPersistedSidePanelRecord", "removePersistedSidePanelRecord",
            "mergeShiftArtifacts",
        )
        for fn in helper_fns:
            self.assertIn("function %s(" % fn, self.helpers)
        ctl_fns = (
            "applyDrawerWidth", "setDrawerExpanded", "setDrawerFullscreen",
            "setDrawerTab", "setDrawerOpen", "updateDrawerActivityBadge",
            "refreshThreadArtifacts", "renderArtifactsPanel", "openHtmlReportInSidePanel",
            "persistSidePanelDocument", "clearPersistedSidePanelDocument",
            "togglePinCurrentArtifact", "closePersistedSidePanelDoc",
            "hydratePriorShiftArtifacts", "onSidePanelSessionSwitch",
            "onSidePanelMetaLoaded",
            "jumpToMessageIndex", "clearChatSearchHighlights", "applyChatSearchHighlights",
            "renderSearchPanel", "runDrawerSearch", "openDrawerSearch",
            "wireDrawerResize", "wireArtifactsPanel", "wireSearchPanel",
        )
        for fn in ctl_fns:
            self.assertIn("function %s(" % fn, self.ctl)


# ---------------------------------------------------------------------------
# Group 2: dark + light theme CSS parity
# ---------------------------------------------------------------------------


class TestRightSidePanelCssParity(_SourceSuite):
    """The wp-uu3 CSS block: shell states, surfaces and light-theme parity."""

    def _rule(self, selector: str) -> str:
        """The body of the first ``selector { ... }`` rule in the CSS block."""
        idx = self.css.index(selector)
        brace = self.css.index("{", idx)
        depth = 0
        for i in range(brace, len(self.css)):
            ch = self.css[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return self.css[brace + 1:i]
        raise AssertionError("unbalanced rule for %r" % selector)

    # -- dark shell states ----------------------------------------------------------

    def test_open_panel_width_rules(self):
        rule = self._rule("#sideDrawer.side-drawer.open")
        self.assertIn("min-width: 360px", rule)
        self.assertIn("max-width: 62vw", rule)
        self.assertIn("width: var(--drawer-width, 440px)", rule)
        self.assertIn("border-left-width: 1px", rule)

    def test_expanded_panel_is_half_the_viewport(self):
        rule = self._rule("#sideDrawer.side-drawer.is-expanded")
        self.assertIn("width: 50vw !important", rule)
        self.assertIn("max-width: 62vw", rule)

    def test_resizing_disables_the_transition(self):
        rule = self._rule("#sideDrawer.side-drawer.is-resizing")
        self.assertIn("transition: none !important", rule)
        self.assertIn("user-select: none", rule)

    def test_fullscreen_overlays_the_page(self):
        rule = self._rule("#sideDrawer.side-drawer.is-fullscreen")
        self.assertIn("position: fixed", rule)
        self.assertIn("inset: 12px", rule)
        self.assertIn("z-index: 1200", rule)

    def test_resize_handle_is_a_drag_strip(self):
        rule = self._rule(".drawer-resize-handle {")
        self.assertIn("cursor: col-resize", rule)
        self.assertIn("position: absolute", rule)
        # Hidden while the panel is closed, and highlighted while dragging.
        self.assertIn("#sideDrawer:not(.open) .drawer-resize-handle { display: none; }",
                      self.css)
        self.assertIn(".drawer-resize-handle.dragging::after", self.css)

    # -- dark surfaces -------------------------------------------------------------------

    def test_header_triggers_are_present(self):
        self.assertIn("display: inline-flex", self._rule(".hdr-search-btn {"))
        self.assertIn(".hdr-search-btn.active", self.css)
        self.assertIn("#hdrDrawerBtn.hdr-drawer-btn", self.css)
        badge = self._rule(".hdr-drawer-badge {")
        self.assertIn("border-radius: 999px", badge)
        self.assertIn(".hdr-drawer-badge.has-alert", self.css)
        self.assertIn("@keyframes wdDrawerBadgePulse", self.css)

    def test_artifacts_surfaces_are_present(self):
        self.assertIn(".artifacts-strip {", self.css)
        self.assertIn(".artifact-chip {", self.css)
        self.assertIn(".artifact-chip.active", self.css)
        self.assertIn(".artifact-stage {", self.css)
        self.assertIn(".artifact-stage-viewport {", self.css)
        self.assertIn(".artifact-filter-pill", self.css)
        self.assertIn(".artifact-type-badge", self.css)

    def test_search_surfaces_are_present(self):
        self.assertIn(".drawer-search-head {", self.css)
        self.assertIn(".drawer-search-input-wrap {", self.css)
        self.assertIn(".drawer-search-input-wrap:focus-within", self.css)
        self.assertIn(".search-result-item {", self.css)
        self.assertIn(".search-result-item.active", self.css)
        self.assertIn(".search-scope-pill", self.css)
        self.assertIn(".search-empty", self.css)

    def test_highlight_marks_and_jump_flash(self):
        hit = self._rule("mark.chat-search-hit {")
        self.assertIn("background:", hit)
        self.assertIn("border-radius: 3px", hit)
        current = self._rule("mark.chat-search-hit.is-current {")
        self.assertIn("box-shadow:", current)
        flash = self._rule(".chat-jump-flash {")
        self.assertIn("animation: wdJumpFlash", flash)
        self.assertIn("@keyframes wdJumpFlash", self.css)

    def test_media_queries(self):
        # Phone: full-screen overlay, no drag handle, no button label.
        phone = self.css[self.css.index("@media (max-width: 768px)"):]
        phone = phone[:phone.index("@media (prefers-reduced-motion")]
        self.assertIn("position: fixed", phone)
        self.assertIn("width: 100vw !important", phone)
        self.assertIn(".drawer-resize-handle { display: none; }", phone)
        self.assertIn(".hdr-drawer-label { display: none; }", phone)
        # Reduced motion: no width transition, no flashes, no badge pulse.
        rm = self.css[self.css.index("@media (prefers-reduced-motion: reduce)"):]
        self.assertIn("transition: none", rm)
        self.assertIn(".chat-jump-flash { animation: none; }", rm)
        self.assertIn(".hdr-drawer-badge.has-alert { animation: none; }", rm)

    def test_light_theme_parity_across_all_three_selectors(self):
        for selector in LIGHT_PARITY_SELECTORS:
            for prefix in LIGHT_PREFIXES:
                self.assertIn(
                    prefix + selector,
                    self.css,
                    "light parity missing for %r%r" % (prefix, selector),
                )

    def test_light_parity_rules_carry_real_declarations(self):
        # Each light rule is a full declaration block, not an empty stub.
        for selector in LIGHT_PARITY_SELECTORS:
            for prefix in LIGHT_PREFIXES:
                needle = prefix + selector
                start = self.css.index(needle)
                brace = self.css.index("{", start)
                end = self.css.index("}", brace)
                body = self.css[brace + 1:end].strip()
                self.assertTrue(
                    len(body) > 8 and ":" in body,
                    "light rule %r%r looks empty: %r" % (prefix, selector, body),
                )


# ---------------------------------------------------------------------------
# Group 3: the pure helpers, run verbatim in Node
# ---------------------------------------------------------------------------

_JS_ASSERT = """
function assertEq(actual, expected, label) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) {
    throw new Error((label || "assertEq") + ": expected " + e + ", got " + a);
  }
}
function assertTrue(cond, label) {
  if (!cond) throw new Error((label || "assertTrue") + ": expected a truthy value");
}
"""

# Width clamping, the 50/50 expand toggle and its persisted round-trips.
_JS_HELPERS_WIDTH = _JS_ASSERT + """
// --- clampDrawerWidth: normal range -----------------------------------------
assertEq(clampDrawerWidth(480, 1440), 480, "mid width passes through");
assertEq(clampDrawerWidth(100, 1440), 360, "below the 360px floor");
assertEq(clampDrawerWidth(5000, 1440), 892, "capped at 62% of 1440");
assertEq(clampDrawerWidth(480.6, 1440), 481, "rounds up");
assertEq(clampDrawerWidth(480.4, 1440), 480, "rounds down");
// invalid or missing width falls back to the 440px default
assertEq(clampDrawerWidth(0, 1440), 440, "zero width -> default");
assertEq(clampDrawerWidth(-5, 1440), 440, "negative width -> default");
assertEq(clampDrawerWidth("abc", 1440), 440, "NaN width -> default");
assertEq(clampDrawerWidth(null, 1440), 440, "null width -> default");
// strings are coerced
assertEq(clampDrawerWidth("600", "1440"), 600, "string width and viewport");
// invalid viewport falls back to 1280 -> max 793
assertEq(clampDrawerWidth(5000, undefined), 793, "undefined viewport -> 1280 cap");
assertEq(clampDrawerWidth(5000, 0), 793, "zero viewport -> 1280 cap");
assertEq(clampDrawerWidth(5000, -300), 793, "negative viewport -> 1280 cap");
assertEq(clampDrawerWidth(5000, "nope"), 793, "NaN viewport -> 1280 cap");
// narrow (mobile) viewports: never wider than the viewport, floor 240
assertEq(clampDrawerWidth(500, 300), 300, "narrow viewport caps at the viewport");
assertEq(clampDrawerWidth(10, 300), 300, "narrow floor equals the cap");
assertEq(clampDrawerWidth(500, 359), 359, "just below the 360px min viewport");
assertEq(clampDrawerWidth(500, 200), 240, "tiny viewport floor is 240");
assertEq(clampDrawerWidth(500, 100), 240, "very tiny viewport floor is 240");

// --- computeExpandedDrawerWidth: half the viewport ---------------------------
assertEq(computeExpandedDrawerWidth(1440), 720, "expand at 1440");
assertEq(computeExpandedDrawerWidth(1280), 640, "expand at 1280");
assertEq(computeExpandedDrawerWidth(1000), 500, "expand at 1000");
assertEq(computeExpandedDrawerWidth(720), 360, "expand at 720 clamps to the floor");
assertEq(computeExpandedDrawerWidth(0), 640, "invalid viewport -> 1280/2");
assertEq(computeExpandedDrawerWidth(NaN), 640, "NaN viewport -> 1280/2");

// --- toggleDrawerExpandState: round-trips ------------------------------------
const t1 = toggleDrawerExpandState({ width: 480, expanded: false }, 1440);
assertEq(t1.expanded, true, "expands from collapsed");
assertEq(t1.savedWidth, 480, "saves the current width");
assertEq(t1.width, 720, "expanded width is half the viewport");
const t2 = toggleDrawerExpandState(t1, 1440);
assertEq(t2.expanded, false, "collapses from expanded");
assertEq(t2.savedWidth, null, "clears the saved width");
assertEq(t2.width, 480, "restores the saved width");
// no previous state at all -> the 440px default is saved
const t3 = toggleDrawerExpandState(null, 1440);
assertEq(t3.expanded, true);
assertEq(t3.savedWidth, 440, "null previous state defaults to 440");
assertEq(t3.width, 720);
const t3b = toggleDrawerExpandState(undefined, 1440);
assertEq(t3b.savedWidth, 440, "undefined previous state defaults to 440");
// collapsing without a saved width -> the default
const t4 = toggleDrawerExpandState({ expanded: true, savedWidth: null }, 1440);
assertEq(t4.width, 440, "collapse without savedWidth uses the default");
// a stale saved width is clamped on the way back
const t5 = toggleDrawerExpandState({ expanded: true, savedWidth: 5000 }, 1440);
assertEq(t5.width, 892, "collapse clamps a stale savedWidth");
// narrow viewport round-trip stays inside the viewport
const n1 = toggleDrawerExpandState({ width: 300, expanded: false }, 300);
assertEq(n1.expanded, true);
assertEq(n1.width, 300, "narrow expanded width is the viewport");
const n2 = toggleDrawerExpandState(n1, 300);
assertEq(n2.width, 300, "narrow collapse restores the viewport width");
// a non-object previous state is treated as empty
const t6 = toggleDrawerExpandState(42, 1440);
assertEq(t6.expanded, true);
assertEq(t6.savedWidth, 440, "non-object previous state is ignored");

console.log("UU3_WIDTH_OK");
"""

# Tab normalization, timestamp formatting and the header activity badge.
_JS_HELPERS_TAB_TS_BADGE = _JS_ASSERT + """
// --- frozen constants ---------------------------------------------------------
assertEq(DRAWER_MIN_WIDTH_PX, 360);
assertEq(DRAWER_MAX_VIEWPORT_RATIO, 0.62);
assertEq(DRAWER_DEFAULT_WIDTH_PX, 440);
assertEq(DRAWER_EXPAND_RATIO, 0.5);
assertEq(DRAWER_CODE_ARTIFACT_MIN_LINES, 10);
assertEq(DRAWER_TABS.join(","), "side,artifacts,search,changes,terminal");
assertEq(DRAWER_ARTIFACT_FILTERS.join(","), "all,html,code,docs,cards,images");
assertEq(DRAWER_SEARCH_SCOPES.join(","), "all,assistant,user,tools,code");

// --- normalizeDrawerTab: aliases and fallbacks -------------------------------
assertEq(normalizeDrawerTab("side"), "side");
assertEq(normalizeDrawerTab("companion"), "side", "companion alias");
assertEq(normalizeDrawerTab("favorites"), "side", "favorites alias");
assertEq(normalizeDrawerTab("artifacts"), "artifacts");
assertEq(normalizeDrawerTab("search"), "search");
assertEq(normalizeDrawerTab("changes"), "changes");
assertEq(normalizeDrawerTab("diff"), "changes", "legacy diff alias");
assertEq(normalizeDrawerTab("terminal"), "terminal");
assertEq(normalizeDrawerTab("console"), "terminal", "Console label alias");
assertEq(normalizeDrawerTab("shell"), "terminal", "shell alias");
assertEq(normalizeDrawerTab("bogus"), "artifacts", "unknown tab falls back");
assertEq(normalizeDrawerTab(null), "artifacts");
assertEq(normalizeDrawerTab(undefined), "artifacts");
assertEq(normalizeDrawerTab(""), "artifacts");
assertEq(normalizeDrawerTab(42), "artifacts");
assertEq(normalizeDrawerTab("  SEARCH "), "search", "case-insensitive and trimmed");
assertEq(normalizeDrawerTab("Diff"), "changes");

// --- formatPanelTimestamp: browser-local zone, never a hardcoded region ------
const ms = Date.UTC(2026, 11, 20, 15, 30, 0);
const fromMs = formatPanelTimestamp(ms);
assertTrue(fromMs.length > 0, "formats a real timestamp");
assertTrue(fromMs.indexOf(":") > 0, "output contains a time separator");
// the expected value is computed with the same Intl options, in the runner's
// own zone: ms form, seconds form and string form must all agree.
const expected = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit", minute: "2-digit", timeZoneName: "short",
}).format(new Date(ms));
assertEq(fromMs, expected, "matches the browser-local Intl format");
assertEq(formatPanelTimestamp(Math.floor(ms / 1000)), fromMs, "seconds form equals ms form");
assertEq(formatPanelTimestamp(String(ms)), fromMs, "numeric string equals ms form");
assertEq(formatPanelTimestamp("  " + String(ms) + "  "), fromMs, "padded numeric string");
assertEq(formatPanelTimestamp("2026-12-20T15:30:00Z"), fromMs, "ISO string input");
assertEq(formatPanelTimestamp({ valueOf: function () { return ms; } }), fromMs,
         "valueOf coercion");
// empty-ish and unparseable inputs
assertEq(formatPanelTimestamp(null), "");
assertEq(formatPanelTimestamp(undefined), "");
assertEq(formatPanelTimestamp(""), "");
assertEq(formatPanelTimestamp("   "), "");
assertEq(formatPanelTimestamp({}), "", "empty object coerces to NaN -> empty");
assertEq(formatPanelTimestamp(NaN), "");
assertEq(formatPanelTimestamp(Infinity), "");
assertEq(formatPanelTimestamp(-Infinity), "");
assertEq(formatPanelTimestamp("not-a-date"), "");
// zero and small numbers are treated as epoch seconds, not rejected
assertEq(formatPanelTimestamp(0), formatPanelTimestamp(0 * 1000), "zero formats");
assertTrue(formatPanelTimestamp(0).length > 0, "epoch 0 still formats");

// --- computeDrawerActivityBadge ------------------------------------------------
const b0 = computeDrawerActivityBadge({});
assertEq(b0.visible, false, "no counts -> hidden");
assertEq(b0.text, "");
assertEq(b0.hasAlert, false);
assertEq(b0.title, "");
assertEq(computeDrawerActivityBadge(null).visible, false, "null counts -> hidden");
const b1 = computeDrawerActivityBadge({ consoleUnread: true });
assertEq(b1.visible, true);
assertEq(b1.text, "!", "unread console alone shows an exclamation");
assertEq(b1.hasAlert, true);
assertEq(b1.title, "Console activity");
const b2 = computeDrawerActivityBadge({ artifacts: 2, changedFiles: 3, consoleRunning: 1 });
assertEq(b2.text, "6", "total of all three parts");
assertEq(b2.title, "2 artifacts · 3 changed files · 1 running", "middle-dot separated parts");
assertEq(b2.hasAlert, true, "a running console alerts");
const b3 = computeDrawerActivityBadge({ artifacts: 1 });
assertEq(b3.text, "1");
assertEq(b3.title, "1 artifact", "singular artifact");
assertEq(b3.hasAlert, false);
const b4 = computeDrawerActivityBadge({ changedFiles: 1 });
assertEq(b4.title, "1 changed file", "singular changed file");
const b5 = computeDrawerActivityBadge({ consoleRunning: 2 });
assertEq(b5.title, "2 running");
assertEq(b5.hasAlert, true);
const b6 = computeDrawerActivityBadge({ artifacts: 100 });
assertEq(b6.text, "99+", "caps at 99+");
assertEq(b6.title, "100 artifacts", "the title keeps the real count");
assertEq(b6.hasAlert, false, "artifacts alone never alert");
const b7 = computeDrawerActivityBadge({ artifacts: -5, changedFiles: "x" });
assertEq(b7.visible, false, "negative and junk counts clamp to zero");
const b8 = computeDrawerActivityBadge({ consoleUnread: true, artifacts: 2 });
assertEq(b8.text, "2", "counts win over the bare unread marker");
assertEq(b8.hasAlert, true, "unread still alerts alongside counts");
assertEq(b8.title, "2 artifacts");

console.log("UU3_TAB_TS_BADGE_OK");
"""


# Pure artifact extractor scenarios: HTML/SVG (closed vs unclosed), >=10-line
# code vs <10-line ignored, Mermaid/Markdown docs, dispatch-cards, safe vs
# unsafe images, filters, stepper wrap-around, and download filenames.
_JS_HELPERS_ARTIFACTS = _JS_ASSERT + r"""
const shortCode = [
  "function small() {",
  "  const a = 1;",
  "  const b = 2;",
  "  const c = 3;",
  "  const d = 4;",
  "  const e = 5;",
  "  const f = 6;",
  "  return a + b + c + d + e + f;",
  "}",
].join("\n"); // 9 lines -> MUST be ignored

const longCode = [
  "def compute_metrics(items):",
  "    total = 0",
  "    count = 0",
  "    for item in items:",
  "        if item is None:",
  "            continue",
  "        total += float(item)",
  "        count += 1",
  "    avg = total / count if count else 0.0",
  "    return {'total': total, 'count': count, 'avg': avg}",
].join("\n"); // 10 lines -> MUST be extracted

const messages = [
  {
    msgIndex: 0,
    kind: "user",
    sender: "Dion",
    timestamp: "2026-12-20T15:00:00Z",
    text: "Check this screenshot ![Dashboard Shot](/api/uploads/dash.png) and ignore ![bad](javascript:alert(1)) and ![bad2](data:text/html,<script>x</script>).",
  },
  {
    msgIndex: 1,
    kind: "tool_use",
    name: "Bash",
    summary: "Run checks",
    input: { command: "echo hi" },
  },
  {
    msgIndex: 2,
    kind: "assistant",
    sender: "Rowan",
    timestamp: "2026-12-20T15:05:00Z",
    text: [
      "Here is the report:",
      "```html",
      "<html><head><title>Weekly Fleet Rollup</title></head><body><h1>Fleet</h1></body></html>",
      "```",
      "```svg",
      "<svg viewBox=\"0 0 10 10\"><title>Spark</title><circle cx=\"5\" cy=\"5\" r=\"4\"/></svg>",
      "```",
      "```mermaid",
      "flowchart LR",
      "  A[Alpha] --> B[Beta]",
      "```",
      "```markdown",
      "# Release Notes",
      "All checks passed.",
      "```",
      "```dispatch-card",
      "{\"title\": \"Dispatch Audit\", \"target_project\": \"wolfepack\"}",
      "```",
      "```js",
      shortCode,
      "```",
      "```python",
      longCode,
      "```",
      "![Architecture Diagram](https://example.com/arch.webp)",
    ].join("\n"),
  },
  {
    msgIndex: 3,
    kind: "assistant",
    sender: "Rowan",
    text: "Streaming half-done:\n```html\n<div>Still streaming...",
  },
  {
    msgIndex: 4,
    kind: "assistant",
    sender: "Rowan",
    text: "Unclosed long code:\n```python\n" + longCode,
  },
];

const arts = extractThreadArtifacts(messages);
const types = arts.map(function (a) { return a.type; });
// Expected: user image (0), html, svg(html), mermaid(doc), markdown(doc), dispatch-card(card), long python(code), https image, unclosed long python(code)
// Streaming unclosed HTML (msg 3) MUST be skipped; short 9-line js code MUST be skipped; unsafe images MUST be skipped.
assertEq(arts.filter(function (a) { return a.type === "html"; }).length, 2, "2 closed HTML/SVG artifacts (unclosed streaming skipped)");
assertEq(arts.filter(function (a) { return a.type === "doc"; }).length, 2, "mermaid + markdown docs");
assertEq(arts.filter(function (a) { return a.type === "card"; }).length, 1, "1 dispatch-card");
assertEq(arts.filter(function (a) { return a.type === "image"; }).length, 2, "2 safe images (unsafe schemes rejected)");
assertEq(arts.filter(function (a) { return a.type === "code"; }).length, 2, "2 >=10-line code blocks (9-line ignored)");

// skipUnclosed skips unclosed code too
const closedOnly = extractThreadArtifacts(messages, { skipUnclosed: true });
assertEq(closedOnly.filter(function (a) { return a.type === "code"; }).length, 1, "skipUnclosed excludes unclosed code fence");

const htmlArt = arts.find(function (a) { return a.type === "html" && a.lang === "html"; });
assertEq(htmlArt.title, "Weekly Fleet Rollup", "HTML title parsed from <title>");
assertEq(htmlArt.msgIndex, 2);
assertTrue(htmlArt.cardKey.length > 0, "HTML artifact carries cardKey");

const svgArt = arts.find(function (a) { return a.type === "html" && a.lang === "svg"; });
assertEq(svgArt.title, "Spark", "SVG title parsed from <title>");

const mmdArt = arts.find(function (a) { return a.lang === "mermaid"; });
assertTrue(mmdArt.title.toLowerCase().indexOf("flowchart") >= 0, "Mermaid diagram keyword in title");

const mdArt = arts.find(function (a) { return a.lang === "markdown"; });
assertEq(mdArt.title, "Release Notes", "Markdown heading extracted as title");

const cardArt = arts.find(function (a) { return a.type === "card"; });
assertEq(cardArt.title, "Dispatch Audit", "dispatch-card JSON title extracted");

const imgArt = arts.find(function (a) { return a.type === "image" && a.msgIndex === 0; });
assertEq(imgArt.title, "Dashboard Shot");
assertEq(imgArt.previewSrc, "/api/uploads/dash.png");

// Filter checks (non-mutating)
const origLen = arts.length;
assertEq(filterThreadArtifacts(arts, "all").length, origLen);
assertEq(filterThreadArtifacts(arts, "html").length, 2);
assertEq(filterThreadArtifacts(arts, "code").length, 2);
assertEq(filterThreadArtifacts(arts, "docs").length, 2);
assertEq(filterThreadArtifacts(arts, "cards").length, 1);
assertEq(filterThreadArtifacts(arts, "images").length, 2);
assertEq(filterThreadArtifacts(arts, "unknown").length, origLen, "unknown filter returns all");
assertEq(arts.length, origLen, "filter does not mutate source array");

// Stepper wrap-around
assertEq(stepArtifactIndex(0, 1, 0), -1, "empty total -> -1");
assertEq(stepArtifactIndex(2, 1, 3), 0, "wraps forward");
assertEq(stepArtifactIndex(0, -1, 3), 2, "wraps backward");
assertEq(stepArtifactIndex(-5, 1, 4), 1, "out-of-range index normalizes to 0 base");

// Download filenames
assertEq(buildArtifactDownloadName({ type: "html", lang: "html", title: "Weekly Fleet Rollup" }, 0), "weekly-fleet-rollup.html");
assertEq(buildArtifactDownloadName({ type: "html", lang: "svg", title: "Spark" }, 1), "spark.svg");
assertEq(buildArtifactDownloadName({ type: "doc", lang: "mermaid", title: "Flow" }, 2), "flow.mmd");
assertEq(buildArtifactDownloadName({ type: "doc", lang: "markdown", title: "Notes" }, 3), "notes.md");
assertEq(buildArtifactDownloadName({ type: "card", lang: "dispatch-card", title: "Audit" }, 4), "audit.json");
assertEq(buildArtifactDownloadName({ type: "code", lang: "python", title: "Metrics" }, 5), "metrics.py");
assertEq(buildArtifactDownloadName({ type: "image", lang: "image", title: "Arch", previewSrc: "https://example.com/a.webp" }, 6), "arch.webp");
assertEq(buildArtifactDownloadName({ type: "code", lang: "unknownlang", title: "" }, 0), "artifact-1.txt");

console.log("UU3_ARTIFACTS_OK");
"""

# Pure in-chat search engine scenarios: scopes (all/assistant/user/tools/code),
# case sensitivity (Aa), offsets/snippets, maxMatches, and Prev/Next wrapping.
_JS_HELPERS_SEARCH = _JS_ASSERT + r"""
const thread = [
  {
    msgIndex: 0,
    kind: "user",
    sender: "Dion",
    timestamp: "2026-12-20T15:00:00Z",
    text: "Please check the Zebra token handling in auth.",
  },
  {
    msgIndex: 1,
    kind: "tool_use",
    name: "Grep",
    summary: "Search for zebra in src/",
    input: { pattern: "ZEBRA_KEY" },
    timestamp: "2026-12-20T15:01:00Z",
  },
  {
    msgIndex: 2,
    kind: "tool_result",
    tool_use_id: "t1",
    content: "Found zebra in config.py",
    timestamp: "2026-12-20T15:01:05Z",
  },
  {
    msgIndex: 3,
    kind: "assistant",
    sender: "Rowan",
    timestamp: "2026-12-20T15:02:00Z",
    text: [
      "I checked the zebra docs and also `inline_zebra` helper.",
      "```python",
      "def load_zebra():",
      "    return 'Zebra'",
      "```",
    ].join("\n"),
  },
];

// Empty / whitespace query
const emptyRes = searchThreadMessages(thread, "   ", {});
assertEq(emptyRes.totalMatches, 0);
assertEq(emptyRes.matches.length, 0);

// Scope: all, case-insensitive
const allRes = searchThreadMessages(thread, "zebra", { scope: "all", caseSensitive: false });
// msg0: 1 (Zebra), msg1: 2 (zebra + ZEBRA_KEY), msg2: 1 (zebra), msg3: 4 (zebra, inline_zebra, load_zebra, Zebra) => 8
assertEq(allRes.totalMatches, 8, "all scope case-insensitive count");
assertEq(allRes.matches[0].msgIndex, 0);
assertEq(allRes.matches[0].role, "user");
assertEq(allRes.matches[0].matchedText, "Zebra");
assertEq(allRes.matches[0].length, 5);
assertEq(allRes.matches[0].end - allRes.matches[0].start, 5);
assertEq(allRes.matches[0].snippetMatch, "Zebra");
assertTrue(allRes.matches[0].snippetBefore.indexOf("check the ") >= 0);
assertTrue(allRes.matches[0].snippetAfter.indexOf(" token") >= 0);

// Case-sensitive Aa toggle
const caseRes = searchThreadMessages(thread, "Zebra", { scope: "all", caseSensitive: true });
assertEq(caseRes.totalMatches, 2, "case-sensitive exact 'Zebra' matches msg0 + msg3");
assertEq(caseRes.matches[0].msgIndex, 0);
assertEq(caseRes.matches[1].msgIndex, 3);

// Scope: assistant only
const asstRes = searchThreadMessages(thread, "zebra", { scope: "assistant", caseSensitive: false });
assertEq(asstRes.totalMatches, 4, "assistant scope count");
assertTrue(asstRes.matches.every(function (m) { return m.role === "assistant"; }));

// Scope: user only
const userRes = searchThreadMessages(thread, "zebra", { scope: "user", caseSensitive: false });
assertEq(userRes.totalMatches, 1, "user scope count");
assertEq(userRes.matches[0].msgIndex, 0);

// Scope: tools only
const toolRes = searchThreadMessages(thread, "zebra", { scope: "tools", caseSensitive: false });
assertEq(toolRes.totalMatches, 3, "tools scope covers tool_use + tool_result");
assertTrue(toolRes.matches.every(function (m) { return m.role === "tools"; }));

// Scope: code only (inline backticks + fenced code blocks, ignoring prose!)
const codeRes = searchThreadMessages(thread, "zebra", { scope: "code", caseSensitive: false });
assertEq(codeRes.totalMatches, 3, "code scope finds inline_zebra + load_zebra + 'Zebra' and ignores prose");
assertTrue(codeRes.matches.every(function (m) { return m.msgIndex === 3; }));

// maxMatches cap
const capped = searchThreadMessages(thread, "zebra", { scope: "all", maxMatches: 3 });
assertEq(capped.totalMatches, 3, "maxMatches caps output");

// Prev/Next wrapping
assertEq(stepSearchMatchIndex(0, 1, 0), -1);
assertEq(stepSearchMatchIndex(2, 1, 3), 0);
assertEq(stepSearchMatchIndex(0, -1, 3), 2);
assertEq(stepSearchMatchIndex(-1, 1, 5), 1);

console.log("UU3_SEARCH_OK");
"""


class TestRightSidePanelPureHelpersNode(_SourceSuite, _NodeSuite):
    """Execute the verbatim Pure Helpers block from index.html in Node.js."""

    def test_width_clamping_and_expand_toggle(self):
        self._run_js(
            (self.helpers,),
            _JS_HELPERS_WIDTH,
            "UU3_WIDTH_OK",
            "uu3_width.js",
        )

    def test_tabs_local_tz_timestamp_and_activity_badge(self):
        self._run_js(
            (self.helpers,),
            _JS_HELPERS_TAB_TS_BADGE,
            "UU3_TAB_TS_BADGE_OK",
            "uu3_tab_ts_badge.js",
        )

    def test_artifact_extractor_filters_stepper_and_filenames(self):
        self._run_js(
            (self.helpers,),
            _JS_HELPERS_ARTIFACTS,
            "UU3_ARTIFACTS_OK",
            "uu3_artifacts.js",
        )

    def test_in_chat_search_scopes_case_sensitivity_and_stepping(self):
        self._run_js(
            (self.helpers,),
            _JS_HELPERS_SEARCH,
            "UU3_SEARCH_OK",
            "uu3_search.js",
        )

    def test_shift_lineage_key_resolution_and_prior_ids(self):
        self._run_js(
            (self.helpers,),
            _JS_HELPERS_SHIFT_LINEAGE,
            "E3L3_LINEAGE_OK",
            "e3l3_lineage.js",
        )

    def test_persisted_doc_bounds_lru_and_shift_artifact_merge(self):
        self._run_js(
            (self.helpers,),
            _JS_HELPERS_SHIFT_MERGE,
            "E3L3_MERGE_OK",
            "e3l3_merge.js",
        )


_JS_HELPERS_SHIFT_LINEAGE = _JS_ASSERT + r"""
// 1. Shift 1 -> Shift 2 -> Shift 3 via prior_session_ids
const s1 = { id: "harness:shift-1", shift_number: 1, prior_session_ids: [], alpha_id: "alpha-torin", pack_id: "pack-neon" };
const s2 = { id: "harness:shift-2", shift_number: 2, prior_session_ids: ["harness:shift-1"], alpha_id: "alpha-torin", pack_id: "pack-neon" };
const s3 = { id: "harness:shift-3", shift_number: 3, prior_session_ids: ["harness:shift-1", "harness:shift-2"], alpha_id: "alpha-torin", pack_id: "pack-neon" };

assertEq(resolveShiftLineageRoot(s1), "harness:shift-1", "shift 1 root is self");
assertEq(resolveShiftLineageRoot(s2), "harness:shift-1", "shift 2 root resolves from prior_session_ids[0]");
assertEq(resolveShiftLineageRoot(s3), "harness:shift-1", "shift 3 root resolves from prior_session_ids[0]");

const k1 = resolveShiftLineageKey(s1);
const k2 = resolveShiftLineageKey(s2);
const k3 = resolveShiftLineageKey(s3);
assertEq(k1, "pack:pack-neon|alpha:alpha-torin|root:harness:shift-1", "scoped alpha/pack lineage key");
assertEq(k2, k1, "shift 2 shares exact lineage key with shift 1");
assertEq(k3, k1, "shift 3 shares exact lineage key with shift 1");

// Unrelated Beta lineage stays isolated
const other = { id: "harness:other-1", shift_number: 1, prior_session_ids: [] };
assertEq(resolveShiftLineageKey(other), "root:harness:other-1", "unrelated thread gets its own root key");
assertTrue(resolveShiftLineageKey(other) !== k1, "lineages do not collide");

// 2. Shift 1 -> Shift 2 -> Shift 3 via rotated_from chain (when prior_session_ids is empty)
const r1 = { id: "harness:rot-1", shift_number: 1, rotated_from: null, rotated_to: "harness:rot-2", prior_session_ids: [] };
const r2 = { id: "harness:rot-2", shift_number: 2, rotated_from: "harness:rot-1", rotated_to: "harness:rot-3", prior_session_ids: [] };
const r3 = { id: "harness:rot-3", shift_number: 3, rotated_from: "harness:rot-2", rotated_to: null, prior_session_ids: [] };
const chainSessions = [r1, r2, r3];
assertEq(resolveShiftLineageKey(r1, chainSessions), "root:harness:rot-1");
assertEq(resolveShiftLineageKey(r2, chainSessions), "root:harness:rot-1");
assertEq(resolveShiftLineageKey(r3, chainSessions), "root:harness:rot-1");

// 3. Bare provider UUIDs from in-place compaction do not break root resolution or hydration
const compactS1 = {
  id: "harness:comp-1",
  shift_number: 1,
  prior_session_ids: ["3f2504e0-4f89-11d3-9a0c-0305e82c3301"],
  rotated_from: null,
};
const compactS2 = {
  id: "harness:comp-2",
  shift_number: 2,
  prior_session_ids: [],
  rotated_from: "harness:comp-1",
};
assertEq(resolveShiftLineageKey(compactS1), "root:harness:comp-1", "bare compaction UUID ignored for root");
assertEq(resolveShiftLineageKey(compactS2, [compactS1, compactS2]), "root:harness:comp-1", "rotated shift matches pre-compaction root");
assertEq(collectPriorShiftIds(compactS1), [], "bare compaction UUID not fetched as /api/sessions/<uuid>");

// 4. Cycle guard terminates cleanly
const cycA = { id: "harness:cyc-a", rotated_from: "harness:cyc-b" };
const cycB = { id: "harness:cyc-b", rotated_from: "harness:cyc-a" };
assertTrue(resolveShiftLineageRoot(cycA, [cycA, cycB]).length > 0, "cycle guard terminates");

// 5. collectPriorShiftIds is newest-first, deduplicated, and bounded to DRAWER_MAX_PRIOR_SHIFTS
const manyPriors = {
  id: "harness:s10",
  rotated_from: "harness:s9",
  prior_session_ids: ["harness:s1", "harness:s2", "harness:s3", "harness:s4", "harness:s5", "harness:s6", "harness:s7", "harness:s8", "harness:s9"],
};
const collected = collectPriorShiftIds(manyPriors);
assertEq(collected.length, DRAWER_MAX_PRIOR_SHIFTS, "capped at DRAWER_MAX_PRIOR_SHIFTS (5)");
assertEq(collected[0], "harness:s9", "most recent prior shift first");
assertEq(collected[4], "harness:s5", "5th most recent shift included");
assertTrue(collected.indexOf("harness:s10") === -1, "excludes self id");

console.log("E3L3_LINEAGE_OK");
"""

_JS_HELPERS_SHIFT_MERGE = _JS_ASSERT + r"""
// 1. Shift indicator badge formatting
assertEq(formatArtifactShiftBadge({ fromPriorShift: false, shiftNumber: 3 }), "", "current shift has no prior badge");
assertEq(formatArtifactShiftBadge({ fromPriorShift: true, shiftNumber: 19 }), "Shift #19", "numbered prior shift badge");
assertEq(formatArtifactShiftBadge({ fromPriorShift: true, shiftNumber: null }), "Prior shift", "fallback prior shift badge");

// 2. Persisted record serialization + size bounding + LRU eviction + reference-only fallback
const bigHtml = "<html><body>" + "x".repeat(500) + "</body></html>";
const boundedRec = buildPersistedSidePanelRecord(
  { id: "art-1-0", cardKey: "ck-big", type: "html", filterGroup: "html", lang: "html", title: "Big Report", content: bigHtml, originSessionId: "harness:s1", shiftNumber: 1 },
  { lineageKey: "root:harness:s1", pinned: true, drawerOpen: true, mode: "preview", maxChars: 120, updatedAt: 1000 }
);
assertEq(boundedRec.doc.content, "", "oversized doc degrades to reference-only");
assertEq(boundedRec.doc.contentTruncated, true, "contentTruncated flag recorded");
assertEq(boundedRec.doc.originSessionId, "harness:s1");
assertEq(boundedRec.doc.shiftNumber, 1);
assertEq(boundedRec.pinned, true);

let store = {};
store = upsertPersistedSidePanelRecord(store, "root:a", buildPersistedSidePanelRecord({ id: "a", title: "A", content: "aaa" }, { lineageKey: "root:a", updatedAt: 10 }), { maxLineages: 2 });
store = upsertPersistedSidePanelRecord(store, "root:b", buildPersistedSidePanelRecord({ id: "b", title: "B", content: "bbb" }, { lineageKey: "root:b", updatedAt: 20 }), { maxLineages: 2 });
store = upsertPersistedSidePanelRecord(store, "root:c", buildPersistedSidePanelRecord({ id: "c", title: "C", content: "ccc" }, { lineageKey: "root:c", updatedAt: 30 }), { maxLineages: 2 });
assertEq(Object.keys(store).sort().join(","), "root:b,root:c", "oldest lineage evicted by LRU");

store = removePersistedSidePanelRecord(store, "root:b");
assertEq(Object.keys(store).join(","), "root:c", "removePersistedSidePanelRecord deletes cleanly");

// 3. mergeShiftArtifacts: pinned first, then current shift, then newer prior shifts, with dedup & full content upgrade
const curArts = [
  { id: "art-0-0", type: "doc", filterGroup: "docs", lang: "markdown", title: "Shift 3 Notes", content: "# S3", cardKey: "" },
];
const priorArts = [
  { id: "prior-s1-art-0-0", sourceId: "art-0-0", type: "html", filterGroup: "html", lang: "html", title: "Big Report", content: bigHtml, cardKey: "ck-big", originSessionId: "harness:s1", shiftNumber: 1, fromPriorShift: true },
  { id: "prior-s2-art-0-0", sourceId: "art-0-0", type: "doc", filterGroup: "docs", lang: "markdown", title: "Shift 2 Plan", content: "# S2", cardKey: "", originSessionId: "harness:s2", shiftNumber: 2, fromPriorShift: true },
];
const merged = mergeShiftArtifacts(curArts, priorArts, boundedRec, { currentSessionId: "harness:s3", currentShiftNumber: 3 });
assertEq(merged.length, 3, "persisted doc deduplicates with hydrated Shift #1 report");
assertEq(merged[0].title, "Big Report", "pinned prior-shift report ordered first");
assertEq(merged[0].pinned, true, "pinned flag preserved on merged artifact");
assertEq(merged[0].content, bigHtml, "hydrated full content upgrades truncated persisted reference");
assertEq(merged[0].fromPriorShift, true);
assertEq(merged[0].shiftNumber, 1);
assertEq(merged[1].title, "Shift 3 Notes", "current shift artifact ordered before unpinned prior shifts");
assertEq(merged[1].fromPriorShift, false);
assertEq(merged[2].title, "Shift 2 Plan", "unpinned Shift #2 artifact follows current shift");
assertEq(merged[2].fromPriorShift, true);
assertEq(merged[2].shiftNumber, 2);

// Unhydrated persisted doc from prior shift still renders immediately as fallback
const fallbackOnly = mergeShiftArtifacts([], [], buildPersistedSidePanelRecord(
  { id: "art-0-0", cardKey: "ck-s1", type: "html", filterGroup: "html", lang: "html", title: "Saved Shift 1", content: "<h1>S1</h1>", originSessionId: "harness:s1", shiftNumber: 1 },
  { lineageKey: "root:harness:s1", pinned: true, drawerOpen: true }
), { currentSessionId: "harness:s2", currentShiftNumber: 2 });
assertEq(fallbackOnly.length, 1);
assertEq(fallbackOnly[0].fromPriorShift, true, "restored persisted doc from Shift 1 carries fromPriorShift on Shift 2");
assertEq(formatArtifactShiftBadge(fallbackOnly[0]), "Shift #1");

console.log("E3L3_MERGE_OK");
"""


# ---------------------------------------------------------------------------
# Group 4: simulated-DOM controller tests in Node.js
# ---------------------------------------------------------------------------

_JS_CTL_MOCK_DOM = r"""
function makeClassList(owner) {
  const set = new Set();
  function syncTo() { owner._className = Array.from(set).join(" "); }
  return {
    add: function () { for (let i = 0; i < arguments.length; i++) if (arguments[i]) set.add(String(arguments[i])); syncTo(); },
    remove: function () { for (let i = 0; i < arguments.length; i++) set.delete(String(arguments[i])); syncTo(); },
    contains: function (c) { return set.has(String(c)); },
    toggle: function (c, force) {
      const k = String(c);
      if (force === undefined) { if (set.has(k)) { set.delete(k); syncTo(); return false; } set.add(k); syncTo(); return true; }
      if (force) set.add(k); else set.delete(k);
      syncTo();
      return Boolean(force);
    },
    _replaceFromString: function (str) {
      set.clear();
      String(str || "").split(/\s+/).forEach(function (tok) { if (tok) set.add(tok); });
      syncTo();
    },
  };
}

function makeTextNode(value) {
  const n = {
    nodeType: 3,
    nodeValue: String(value == null ? "" : value),
    parentNode: null,
    get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; },
    get textContent() { return this.nodeValue; },
    set textContent(v) { this.nodeValue = String(v == null ? "" : v); },
    splitText: function (offset) {
      const rest = this.nodeValue.slice(offset);
      this.nodeValue = this.nodeValue.slice(0, offset);
      const next = makeTextNode(rest);
      if (this.parentNode) {
        const idx = this.parentNode.childNodes.indexOf(this);
        next.parentNode = this.parentNode;
        this.parentNode.childNodes.splice(idx + 1, 0, next);
      }
      return next;
    },
  };
  return n;
}

function makeEl(tag, id) {
  const attrs = {};
  const listeners = {};
  const styles = {};
  const node = {
    nodeType: 1,
    tagName: String(tag || "DIV").toUpperCase(),
    id: id || "",
    _className: "",
    childNodes: [],
    parentNode: null,
    open: false,
    disabled: false,
    value: "",
    _innerHTML: "",
    _scrolled: 0,
    style: {
      setProperty: function (k, v) { styles[k] = String(v); },
      getPropertyValue: function (k) { return styles[k] || ""; },
      _map: styles,
      display: "",
      width: "",
    },
    get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; },
    get className() { return this._className; },
    set className(v) { this.classList._replaceFromString(v); },
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v == null ? "" : v); this.childNodes = []; },
    get textContent() {
      if (!this.childNodes.length) return this._textContent || "";
      return this.childNodes.map(function (c) { return c.textContent || ""; }).join("");
    },
    set textContent(v) {
      this._textContent = String(v == null ? "" : v);
      this.childNodes = [makeTextNode(this._textContent)];
      this.childNodes[0].parentNode = this;
    },
    setAttribute: function (k, v) { attrs[k] = String(v); },
    getAttribute: function (k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    appendChild: function (child) {
      if (child.parentNode && child.parentNode.childNodes) {
        const oi = child.parentNode.childNodes.indexOf(child);
        if (oi >= 0) child.parentNode.childNodes.splice(oi, 1);
      }
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    },
    replaceChild: function (newChild, oldChild) {
      const idx = this.childNodes.indexOf(oldChild);
      if (idx < 0) throw new Error("replaceChild: oldChild not found");
      oldChild.parentNode = null;
      newChild.parentNode = this;
      this.childNodes[idx] = newChild;
      return oldChild;
    },
    removeChild: function (child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) { this.childNodes.splice(idx, 1); child.parentNode = null; }
      return child;
    },
    normalize: function () {
      const out = [];
      for (let i = 0; i < this.childNodes.length; i++) {
        const c = this.childNodes[i];
        if (c.nodeType === 3 && out.length && out[out.length - 1].nodeType === 3) {
          out[out.length - 1].nodeValue += c.nodeValue;
        } else {
          out.push(c);
        }
      }
      this.childNodes = out;
    },
    matches: function (sel) {
      const s = String(sel || "").trim();
      if (s === "mark.chat-search-hit") return this.tagName === "MARK" && this.classList.contains("chat-search-hit");
      if (s === ".msg-assistant") return this.classList.contains("msg-assistant");
      if (s === ".msg-user") return this.classList.contains("msg-user");
      if (s === ".work-step") return this.classList.contains("work-step");
      if (s === ".work-group") return this.classList.contains("work-group");
      if (s === "pre") return this.tagName === "PRE";
      if (s === "code") return this.tagName === "CODE";
      if (s.startsWith(".")) return this.classList.contains(s.slice(1));
      if (s.startsWith("[")) {
        const m = s.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
        if (!m) return false;
        const val = this.getAttribute(m[1]);
        return m[2] === undefined ? val !== null : val === m[2];
      }
      return this.tagName === s.toUpperCase();
    },
    closest: function (sel) {
      let cur = this;
      while (cur && cur.nodeType === 1) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
    querySelectorAll: function (sel) {
      const out = [];
      function walk(n) {
        for (let i = 0; i < n.childNodes.length; i++) {
          const c = n.childNodes[i];
          if (c.nodeType === 1) {
            if (c.matches(sel)) out.push(c);
            walk(c);
          }
        }
      }
      walk(this);
      return out;
    },
    querySelector: function (sel) {
      const all = this.querySelectorAll(sel);
      return all.length ? all[0] : null;
    },
    addEventListener: function (ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    removeEventListener: function (ev, fn) {
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter(function (f) { return f !== fn; });
    },
    dispatch: function (ev, payload) {
      const list = (listeners[ev] || []).slice();
      for (let i = 0; i < list.length; i++) list[i](payload || {});
    },
    scrollIntoView: function () { this._scrolled += 1; },
    focus: function () { this._focused = true; },
    select: function () { this._selected = true; },
    click: function () {},
  };
  node.classList = makeClassList(node);
  return node;
}

const storageMap = new Map();
global.localStorage = {
  getItem: function (k) { return storageMap.has(k) ? storageMap.get(k) : null; },
  setItem: function (k, v) { storageMap.set(k, String(v)); },
  removeItem: function (k) { storageMap.delete(k); },
};

global.NodeFilter = { SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2 };
const docListeners = {};
global.document = {
  createElement: function (tag) { return makeEl(tag); },
  createTextNode: function (txt) { return makeTextNode(txt); },
  body: makeEl("BODY"),
  addEventListener: function (ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  removeEventListener: function (ev, fn) {
    if (!docListeners[ev]) return;
    docListeners[ev] = docListeners[ev].filter(function (f) { return f !== fn; });
  },
  _dispatch: function (ev, payload) {
    const list = (docListeners[ev] || []).slice();
    for (let i = 0; i < list.length; i++) list[i](payload || {});
  },
  createTreeWalker: function (root, what, filter) {
    const collected = [];
    function walk(n) {
      for (let i = 0; i < n.childNodes.length; i++) {
        const c = n.childNodes[i];
        if (c.nodeType === 3) {
          if (!filter || !filter.acceptNode || filter.acceptNode(c) === NodeFilter.FILTER_ACCEPT) {
            collected.push(c);
          }
        } else if (c.nodeType === 1) {
          walk(c);
        }
      }
    }
    walk(root);
    let pos = -1;
    return { nextNode: function () { pos += 1; return pos < collected.length ? collected[pos] : null; } };
  },
};

const winListeners = {};
global.window = {
  innerWidth: 1440,
  addEventListener: function (ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  _dispatch: function (ev, payload) {
    const list = (winListeners[ev] || []).slice();
    for (let i = 0; i < list.length; i++) list[i](payload || {});
  },
};

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function getActiveWolfeDenTheme() { return "dark"; }
function buildHtmlReportSrcdoc(raw) { return "<!DOCTYPE html><html><body>" + raw + "</body></html>"; }

const calls = { diff: 0, terminal: 0, bgTasks: 0 };
function fetchSessionDiff() { calls.diff += 1; }
function renderDrawerTerminal() { calls.terminal += 1; }
function fetchBgTasks() { calls.bgTasks += 1; }
function copyString() { return Promise.resolve(); }

const state = {
  activeId: "sess-1",
  drawerOpen: false,
  drawerTab: "changes",
  drawerWidth: 440,
  drawerExpanded: false,
  drawerSavedWidth: null,
  drawerFullscreen: false,
  drawerChangedFilesCount: 0,
  bgTasks: [],
  bgTaskUnread: false,
  threadItems: [],
  panelArtifacts: [],
  panelArtifactFilter: "all",
  panelArtifactIdx: 0,
  panelArtifactMode: "preview",
  panelSearchQuery: "",
  panelSearchScope: "all",
  panelSearchCase: false,
  panelSearchResults: [],
  panelSearchIdx: -1,
};

const el = {
  sideDrawer: makeEl("ASIDE", "sideDrawer"),
  hdrDrawerBtn: makeEl("BUTTON", "hdrDrawerBtn"),
  hdrSearchBtn: makeEl("BUTTON", "hdrSearchBtn"),
  hdrDrawerActivityBadge: makeEl("SPAN", "hdrDrawerActivityBadge"),
  drawerResizeHandle: makeEl("DIV", "drawerResizeHandle"),
  drawerTabArtifacts: makeEl("BUTTON", "drawerTabArtifacts"),
  drawerTabSearch: makeEl("BUTTON", "drawerTabSearch"),
  drawerTabChanges: makeEl("BUTTON", "drawerTabChanges"),
  drawerTabTerminal: makeEl("BUTTON", "drawerTabTerminal"),
  drawerArtifactsBadge: makeEl("SPAN", "drawerArtifactsBadge"),
  drawerSearchBadge: makeEl("SPAN", "drawerSearchBadge"),
  drawerChangesBadge: makeEl("SPAN", "drawerChangesBadge"),
  drawerExpandBtn: makeEl("BUTTON", "drawerExpandBtn"),
  refreshDiffBtn: makeEl("BUTTON", "refreshDiffBtn"),
  drawerArtifactsBody: makeEl("DIV", "drawerArtifactsBody"),
  drawerSearchBody: makeEl("DIV", "drawerSearchBody"),
  drawerChangesBody: makeEl("DIV", "drawerChangesBody"),
  drawerTerminalBody: makeEl("DIV", "drawerTerminalBody"),
  artifactsFilterBar: makeEl("DIV", "artifactsFilterBar"),
  artifactPrevBtn: makeEl("BUTTON", "artifactPrevBtn"),
  artifactStepCounter: makeEl("SPAN", "artifactStepCounter"),
  artifactNextBtn: makeEl("BUTTON", "artifactNextBtn"),
  artifactsStrip: makeEl("DIV", "artifactsStrip"),
  artifactStage: makeEl("DIV", "artifactStage"),
  drawerSearchInput: makeEl("INPUT", "drawerSearchInput"),
  drawerSearchCounter: makeEl("SPAN", "drawerSearchCounter"),
  drawerSearchCaseBtn: makeEl("BUTTON", "drawerSearchCaseBtn"),
  drawerSearchPrevBtn: makeEl("BUTTON", "drawerSearchPrevBtn"),
  drawerSearchNextBtn: makeEl("BUTTON", "drawerSearchNextBtn"),
  drawerSearchClearBtn: makeEl("BUTTON", "drawerSearchClearBtn"),
  drawerSearchScopes: makeEl("DIV", "drawerSearchScopes"),
  drawerSearchResults: makeEl("DIV", "drawerSearchResults"),
  threadInner: makeEl("DIV", "threadInner"),
};
"""

_JS_CTL_TABS_EXPAND_RESIZE = _JS_ASSERT + r"""
// 1. Tab switching across all 4 tabs, refreshDiffBtn visibility & terminal hooks
setDrawerOpen(true);
assertTrue(el.sideDrawer.classList.contains("open"), "drawer opens");
assertEq(el.hdrDrawerBtn.getAttribute("aria-pressed"), "true");
assertEq(storageMap.get("wolfeden.drawerOpen"), "1");

setDrawerTab("changes");
assertEq(el.drawerChangesBody.style.display, "flex");
assertEq(el.drawerArtifactsBody.style.display, "none");
assertEq(el.refreshDiffBtn.style.display, "", "Refresh button visible on Changes tab");
assertTrue(calls.diff >= 1, "Changes tab triggers fetchSessionDiff");

setDrawerTab("console"); // alias -> terminal
assertEq(state.drawerTab, "terminal", "console alias maps to internal terminal tab");
assertEq(el.drawerTerminalBody.style.display, "flex");
assertEq(el.refreshDiffBtn.style.display, "none", "Refresh button hidden outside Changes");
assertTrue(calls.terminal >= 1 && calls.bgTasks >= 1, "Console tab renders terminal & bg tasks");

setDrawerTab("artifacts");
assertEq(el.drawerArtifactsBody.style.display, "flex");
assertEq(el.drawerTabArtifacts.getAttribute("aria-selected"), "true");
assertEq(storageMap.get("wolfeden.drawerTab"), "artifacts");

// 2. 50/50 Expand toggle saves & restores width
applyDrawerWidth(460, true);
assertEq(state.drawerWidth, 460);
assertEq(storageMap.get("wolfeden.drawerWidth"), "460");

setDrawerExpanded(true, true);
assertTrue(state.drawerExpanded);
assertTrue(el.sideDrawer.classList.contains("is-expanded"));
assertEq(el.drawerExpandBtn.getAttribute("aria-pressed"), "true");
assertEq(state.drawerSavedWidth, 460);
assertEq(state.drawerWidth, 720, "50% of 1440px");

setDrawerExpanded(false, true);
assertEq(state.drawerExpanded, false);
assertEq(state.drawerWidth, 460, "restores saved width on collapse");

// 3. Drag-resize wiring + clamping at 360px..62vw + double-click reset
wireDrawerResize();
el.drawerResizeHandle.dispatch("mousedown", { button: 0, preventDefault: function () {} });
assertTrue(el.sideDrawer.classList.contains("is-resizing"));
assertTrue(el.drawerResizeHandle.classList.contains("dragging"));
document._dispatch("mousemove", { clientX: 200 }); // 1440 - 200 = 1240 -> clamps to 892 (62vw)
assertEq(state.drawerWidth, 892, "drag clamps to 62vw");
document._dispatch("mousemove", { clientX: 1300 }); // 1440 - 1300 = 140 -> clamps to 360
assertEq(state.drawerWidth, 360, "drag clamps to 360px floor");
document._dispatch("mouseup", {});
assertEq(el.sideDrawer.classList.contains("is-resizing"), false);
assertEq(storageMap.get("wolfeden.drawerWidth"), "360", "persists clamped width on release");

el.drawerResizeHandle.dispatch("dblclick", {});
assertEq(state.drawerWidth, 440, "double-click resets to 440px default");

// Window resize re-clamps open drawer
window.innerWidth = 500;
window._dispatch("resize", {});
assertEq(state.drawerWidth, 360, "narrower window re-clamps cleanly");

// Closing drawer clears fullscreen & inline width
setDrawerFullscreen(true);
assertTrue(el.sideDrawer.classList.contains("is-fullscreen"));
setDrawerOpen(false);
assertEq(state.drawerFullscreen, false);
assertEq(el.sideDrawer.style.width, "");
assertEq(el.hdrDrawerBtn.getAttribute("aria-pressed"), "false");

console.log("UU3_CTL_TABS_RESIZE_OK");
"""

_JS_CTL_OPEN_IN_PANEL_AND_MARKS = _JS_ASSERT + r"""
// 1. Open in Panel matches an extracted HTML artifact AND falls back to synthetic entry
const reportHtml = "<html><head><title>Audit</title></head><body><h1>OK</h1></body></html>";
state.threadItems = [
  { msgIndex: 0, kind: "assistant", text: "Report:\n```html\n" + reportHtml + "\n```" },
];
refreshThreadArtifacts(false);
assertEq(state.panelArtifacts.length, 1);
const existingKey = state.panelArtifacts[0].cardKey;

openHtmlReportInSidePanel({ rawCode: reportHtml, lang: "html", cardKey: existingKey, msgIndex: 0 });
assertTrue(state.drawerOpen, "Open in Panel opens drawer");
assertEq(state.drawerTab, "artifacts", "Open in Panel activates Artifacts tab");
assertEq(state.panelArtifactMode, "preview", "Open in Panel opens in preview mode");
assertEq(state.panelArtifacts.length, 1, "Matched existing artifact without duplicating");
assertTrue(el.artifactStage.innerHTML.indexOf('sandbox="allow-scripts"') >= 0, "Stage iframe uses strict sandbox");
assertTrue(el.artifactStage.innerHTML.indexOf("allow-same-origin") === -1, "No forbidden sandbox tokens");

// Synthetic fallback for an inline card not yet in threadItems
openHtmlReportInSidePanel({ rawCode: "<svg><title>Live</title></svg>", lang: "svg", cardKey: "synth-key-1", msgIndex: 5 });
assertEq(state.panelArtifacts.length, 2, "Appends synthetic artifact when not in threadItems");
assertEq(state.panelArtifactIdx, 1);
// Synthetic entry survives subsequent message arrivals (refreshThreadArtifacts(true))
state.threadItems.push({ msgIndex: 1, kind: "assistant", text: "Follow-up message without artifacts." });
refreshThreadArtifacts(true);
assertEq(state.panelArtifacts.length, 2, "Synthetic artifact persists across refreshThreadArtifacts(true)");
assertEq(state.panelArtifactIdx, 1, "Selection stays on synthetic artifact after refresh");

// 2. Safe TreeWalker <mark> highlighting + multi-node match index + <details> expansion + clean teardown
const msg0 = makeEl("DIV");
msg0.className = "msg-assistant";
msg0.setAttribute("data-msg-index", "0");
const p1 = makeEl("P");
p1.appendChild(makeTextNode("First alpha match here"));
const p2 = makeEl("P");
p2.appendChild(makeTextNode("Second alpha match in paragraph two"));
msg0.appendChild(p1);
msg0.appendChild(p2);

const det = makeEl("DETAILS");
det.className = "work-step";
det.setAttribute("data-msg-index", "1");
det.open = false;
const pre = makeEl("PRE");
pre.appendChild(makeTextNode("Tool alpha output"));
det.appendChild(pre);

el.threadInner.appendChild(msg0);
el.threadInner.appendChild(det);

// Activate 2nd match in msg 0 (tests multi-paragraph msgSeqMap tracking!)
const marks = applyChatSearchHighlights("alpha", { scope: "all", caseSensitive: false }, { msgIndex: 0, matchInMsg: 1 });
assertEq(marks.length, 3, "3 <mark> hits across msg0(2) + tool(1)");
assertEq(marks[0].classList.contains("is-current"), false);
assertEq(marks[1].classList.contains("is-current"), true, "2nd paragraph hit marked is-current");
assertEq(marks[1]._scrolled, 1, "scrolls smoothly to active hit");

// Activating match inside collapsed <details> expands the <details>
const toolMarks = applyChatSearchHighlights("alpha", { scope: "tools", caseSensitive: false }, { msgIndex: 1, matchInMsg: 0 });
assertEq(toolMarks.length, 1, "tools scope highlights only inside .work-step");
assertEq(det.open, true, "collapsed ancestor <details> opened for active tool hit");

// Closing drawer cleanly removes all <mark> tags and normalizes text nodes back
setDrawerOpen(false);
assertEq(el.threadInner.querySelectorAll("mark.chat-search-hit").length, 0, "all marks removed on close");
assertEq(p1.textContent, "First alpha match here", "text restored intact after unwrap");
assertEq(p1.childNodes.length, 1, "normalized back to single text node");
assertEq(p2.textContent, "Second alpha match in paragraph two");

console.log("UU3_CTL_PANEL_MARKS_OK");
"""


class TestRightSidePanelControllerNode(_SourceSuite, _NodeSuite):
    """Execute the verbatim Pure Helpers + Controller blocks in Node.js with a mock DOM."""

    def test_tabs_expand_drag_resize_and_persistence(self):
        self._run_js(
            (_JS_CTL_MOCK_DOM, self.helpers, self.ctl),
            _JS_CTL_TABS_EXPAND_RESIZE,
            "UU3_CTL_TABS_RESIZE_OK",
            "uu3_ctl_tabs_resize.js",
        )

    def test_open_in_panel_and_safe_search_marks_teardown(self):
        self._run_js(
            (_JS_CTL_MOCK_DOM, self.helpers, self.ctl),
            _JS_CTL_OPEN_IN_PANEL_AND_MARKS,
            "UU3_CTL_PANEL_MARKS_OK",
            "uu3_ctl_panel_marks.js",
        )

    def test_shift_rotation_persistence_hydration_pin_unpin_and_close(self):
        self._run_js(
            (_JS_CTL_MOCK_DOM, self.helpers, self.ctl),
            _JS_CTL_SHIFT_PERSISTENCE,
            "E3L3_CTL_SHIFT_OK",
            "e3l3_ctl_shift.js",
        )


_JS_CTL_SHIFT_PERSISTENCE = _JS_ASSERT + r"""
(async function () {
  // Seed Shift 1, Shift 2, Shift 3 in one lineage + 1 unrelated thread
  const s1Html = "<html><head><title>Shift 1 Telemetry</title></head><body><h1>S1</h1></body></html>";
  const s2Md = "# Shift 2 Plan\n- Keep panel live\n- Hydrate priors";
  const s3Html = "<html><head><title>Shift 3 Rollup</title></head><body><h1>S3</h1></body></html>";

  const shift1Meta = { id: "harness:s1", shift_number: 1, prior_session_ids: [], rotated_to: "harness:s2", alpha_id: "alpha-1", pack_id: "pack-1" };
  const shift2Meta = { id: "harness:s2", shift_number: 2, prior_session_ids: ["harness:s1"], rotated_from: "harness:s1", rotated_to: "harness:s3", alpha_id: "alpha-1", pack_id: "pack-1" };
  const shift3Meta = { id: "harness:s3", shift_number: 3, prior_session_ids: ["harness:s1", "harness:s2"], rotated_from: "harness:s2", alpha_id: "alpha-1", pack_id: "pack-1" };
  const otherMeta = { id: "harness:other-9", shift_number: 1, prior_session_ids: [] };

  const shiftPayloads = {
    "harness:s1": {
      meta: shift1Meta,
      items: [{ msgIndex: 0, kind: "assistant", timestamp: "2026-12-20T14:00:00Z", text: "Report:\n```html\n" + s1Html + "\n```" }],
    },
    "harness:s2": {
      meta: shift2Meta,
      items: [{ msgIndex: 0, kind: "assistant", timestamp: "2026-12-20T15:00:00Z", text: "Notes:\n```markdown\n" + s2Md + "\n```" }],
    },
    "harness:s3": {
      meta: shift3Meta,
      items: [{ msgIndex: 0, kind: "assistant", timestamp: "2026-12-20T16:00:00Z", text: "Live:\n```html\n" + s3Html + "\n```" }],
    },
  };

  let fetchCounts = {};
  global.fetch = async function (url) {
    const m = /\/api\/sessions\/([^?]+)/.exec(String(url));
    const sid = m ? decodeURIComponent(m[1]) : "";
    fetchCounts[sid] = (fetchCounts[sid] || 0) + 1;
    const payload = shiftPayloads[sid];
    if (!payload) return { ok: false, status: 404, json: async function () { return {}; } };
    return { ok: true, status: 200, json: async function () { return payload; } };
  };

  state.sessions = [shift1Meta, shift2Meta, shift3Meta, otherMeta];
  state.activeId = "harness:s1";
  state.activeMeta = shift1Meta;
  state.threadItems = shiftPayloads["harness:s1"].items.slice();
  state.panelPriorShiftArtifacts = [];
  state.panelActiveLineageKey = "";
  state.panelHydratedForSessionId = "";

  // 1. Open HTML report on Shift 1 & pin it
  refreshThreadArtifacts(false);
  assertEq(state.panelArtifacts.length, 1, "Shift 1 has 1 HTML artifact");
  openHtmlReportInSidePanel({ rawCode: s1Html, lang: "html", cardKey: state.panelArtifacts[0].cardKey, msgIndex: 0 });
  assertTrue(state.drawerOpen, "drawer opens on Open in Panel");
  assertEq(state.drawerTab, "artifacts");
  togglePinCurrentArtifact();
  assertTrue(state.panelArtifacts[0].pinned, "artifact is pinned");
  const lkey = getActiveShiftLineageKey();
  assertEq(lkey, "pack:pack-1|alpha:alpha-1|root:harness:s1");
  const savedStore = parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY));
  assertTrue(Boolean(savedStore[lkey] && savedStore[lkey].pinned), "persisted in localStorage under lineage key");

  // 2. Rotate Shift 1 -> Shift 2 (409 shift_rotated / selectSession flow): panel MUST stay open without blanking!
  state.activeId = "harness:s2";
  state.activeMeta = shift2Meta;
  onSidePanelSessionSwitch({ prevId: "harness:s1", prevMeta: shift1Meta, nextId: "harness:s2", nextMeta: shift2Meta });
  assertTrue(state.drawerOpen, "drawer stays open across shift rotation");
  assertEq(state.drawerTab, "artifacts");
  assertTrue(state.panelArtifacts.length >= 1, "pinned report stays live immediately after rotation");
  assertEq(state.panelArtifacts[0].title, "Shift 1 Telemetry", "pinned Shift 1 doc remains active");
  assertTrue(el.artifactStage.innerHTML.indexOf("Shift #1") >= 0, "stage header shows Shift #1 badge");
  assertTrue(el.artifactStage.innerHTML.indexOf("Pinned") >= 0, "stage header shows Pinned badge");
  assertTrue(el.artifactsStrip.innerHTML.indexOf("Shift #1") >= 0, "chip strip shows Shift #1 badge");

  // 3. Simulate full page reload directly onto Shift 3 (empty in-memory cache, localStorage preserved!)
  clearPriorShiftArtifactCache();
  state.drawerOpen = false;
  state.drawerTab = "changes";
  state.panelArtifacts = [];
  state.panelPriorShiftArtifacts = [];
  state.panelActiveLineageKey = "";
  state.panelHydratedForSessionId = "";
  state.activeId = "harness:s3";
  state.activeMeta = shift3Meta;
  state.threadItems = shiftPayloads["harness:s3"].items.slice();
  await onSidePanelMetaLoaded(shift3Meta);

  assertTrue(state.drawerOpen, "reloaded Shift 3 re-opens persisted side panel document");
  assertEq(state.drawerTab, "artifacts");
  assertEq(state.panelArtifacts.length, 3, "Shift 3 merges current (1) + Shift 2 (1) + Shift 1 (1)");
  assertEq(state.panelArtifacts[0].title, "Shift 1 Telemetry", "pinned Shift 1 report ordered first");
  assertEq(state.panelArtifacts[0].pinned, true);
  assertEq(state.panelArtifacts[0].fromPriorShift, true);
  assertEq(state.panelArtifacts[0].shiftNumber, 1);
  assertEq(state.panelArtifacts[1].title, "Shift 3 Rollup", "current Shift 3 artifact next");
  assertEq(state.panelArtifacts[1].fromPriorShift, false);
  assertEq(state.panelArtifacts[2].title, "Shift 2 Plan", "prior Shift 2 artifact hydrated");
  assertEq(state.panelArtifacts[2].fromPriorShift, true);
  assertEq(state.panelArtifacts[2].shiftNumber, 2);
  assertEq(fetchCounts["harness:s2"], 1, "fetched Shift 2 once");
  assertEq(fetchCounts["harness:s1"], 1, "fetched Shift 1 once");

  // Re-hydrating hits in-memory cache with ZERO additional server requests
  await hydratePriorShiftArtifacts(shift3Meta);
  assertEq(fetchCounts["harness:s2"], 1, "cached Shift 2 not re-fetched");
  assertEq(fetchCounts["harness:s1"], 1, "cached Shift 1 not re-fetched");

  // 4. Switching to an unrelated lineage isolates state cleanly
  state.activeId = "harness:other-9";
  state.activeMeta = otherMeta;
  onSidePanelSessionSwitch({ prevId: "harness:s3", prevMeta: shift3Meta, nextId: "harness:other-9", nextMeta: otherMeta });
  assertEq(state.panelArtifacts.length, 0, "unrelated thread does not inherit Shift 1-3 artifacts");

  // Switching back to Shift 3 restores the persisted lineage document
  state.activeId = "harness:s3";
  state.activeMeta = shift3Meta;
  onSidePanelSessionSwitch({ prevId: "harness:other-9", prevMeta: otherMeta, nextId: "harness:s3", nextMeta: shift3Meta });
  state.threadItems = shiftPayloads["harness:s3"].items.slice();
  await onSidePanelMetaLoaded(shift3Meta);
  assertTrue(state.panelArtifacts.some(function (a) { return a.title === "Shift 1 Telemetry" && a.pinned; }), "returning to Shift 3 restores pinned doc");

  // 5. Explicit Unpin clears persisted state cleanly
  state.panelArtifactIdx = 0;
  togglePinCurrentArtifact();
  const afterUnpin = parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY));
  assertEq(afterUnpin[lkey], undefined, "unpin removes persisted lineage record");
  assertEq(state.panelArtifacts.some(function (a) { return a.pinned; }), false, "no artifact remains pinned");

  // 6. Toggling drawer shut (header button / Ctrl+J / Escape) keeps unpinned persisted doc; explicit Close discards it
  const s3Art = state.panelArtifacts.find(function (a) { return a.title === "Shift 3 Rollup"; });
  assertTrue(Boolean(s3Art), "Shift 3 artifact available after unpin");
  openHtmlReportInSidePanel({ rawCode: s3Html, lang: "html", cardKey: s3Art.cardKey, msgIndex: 0 });
  assertTrue(Boolean(parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY))[lkey]), "re-opened unpinned doc persisted");
  setDrawerOpen(false);
  const afterToggleShut = parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY))[lkey];
  assertTrue(Boolean(afterToggleShut && afterToggleShut.doc && afterToggleShut.doc.title === "Shift 3 Rollup"), "toggling drawer shut preserves unpinned doc");
  assertEq(afterToggleShut.drawerOpen, false, "drawerOpen updated to false while keeping doc");
  setDrawerOpen(true);
  const afterToggleOpen = parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY))[lkey];
  assertEq(afterToggleOpen.drawerOpen, true, "re-opening drawer restores drawerOpen=true");
  closePersistedSidePanelDoc();
  assertEq(state.drawerOpen, false, "closePersistedSidePanelDoc closes drawer");
  assertEq(parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY))[lkey], undefined, "explicit close clears persisted state");

  // 7. QuotaExceededError fallback degrades cleanly to reference-only without throwing
  const origSetItem = global.localStorage.setItem;
  let quotaAttempts = 0;
  global.localStorage.setItem = function (k, v) {
    if (k === DRAWER_LINEAGE_DOCS_KEY && String(v).length > 550) {
      quotaAttempts += 1;
      throw new Error("QuotaExceededError");
    }
    return origSetItem.call(global.localStorage, k, v);
  };
  const hugeArt = {
    id: "art-big",
    cardKey: "ck-huge",
    type: "html",
    filterGroup: "html",
    lang: "html",
    title: "Huge Report",
    content: "<div>" + "A".repeat(2000) + "</div>",
    originSessionId: "harness:s3",
    shiftNumber: 3,
  };
  persistSidePanelDocument(hugeArt, { lineageKey: lkey, pinned: true, drawerOpen: true });
  global.localStorage.setItem = origSetItem;
  assertTrue(quotaAttempts >= 1, "simulated quota error triggered fallback");
  const fallbackSaved = parsePersistedSidePanelStore(storageMap.get(DRAWER_LINEAGE_DOCS_KEY))[lkey];
  assertTrue(Boolean(fallbackSaved && fallbackSaved.doc && fallbackSaved.doc.contentTruncated), "gracefully degraded to reference-only on quota error");

  console.log("E3L3_CTL_SHIFT_OK");
})().catch(function (err) {
  console.error(err);
  process.exit(1);
});
"""


# ---------------------------------------------------------------------------
# Group 5: node --check over every inline <script>
# ---------------------------------------------------------------------------


class TestInlineScriptNodeCheck(_SourceSuite, _NodeSuite):
    """Every inline <script> block in index.html must pass ``node --check``."""

    def test_inline_scripts_pass_node_check(self):
        node = self._node()
        js = _extract_inline_js(self.html)
        self.assertTrue(js.strip(), "index.html must contain inline script code")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            script_path = pathlib.Path(tmp) / "wolfeden_inline.js"
            script_path.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        self.assertEqual(
            proc.returncode,
            0,
            "node --check failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )

    def test_external_wolfeden_js_files_pass_node_check(self):
        node = self._node()
        js_dir = WOLFEDEN_DIR / "js"
        if not js_dir.is_dir():
            return
        for js_file in sorted(js_dir.glob("*.js")):
            proc = subprocess.run(
                [node, "--check", str(js_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                "node --check failed on %s:\nstdout:\n%s\nstderr:\n%s"
                % (js_file.name, proc.stdout, proc.stderr),
            )


# ---------------------------------------------------------------------------
# Group 6: Hermetic Playwright E2E (Dark + Light) for shift-lineage persistence
# ---------------------------------------------------------------------------

try:
    from playwright.sync_api import sync_playwright as _sync_playwright
    _PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    _sync_playwright = None
    _PLAYWRIGHT_AVAILABLE = False


@unittest.skipUnless(_PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestRightSidePanelShiftPersistencePlaywright(unittest.TestCase):
    """Real Chromium Dark + Light E2E tests for shift-lineage side panel persistence (wp-e3l.3)."""

    def setUp(self):
        from tests.test_wolfeden_e2e_smoke import _HermeticE2EServerMixin
        import json as _json

        class _ServerHarness(_HermeticE2EServerMixin, unittest.TestCase):
            def runTest(self):
                pass

        self._harness = _ServerHarness()
        self._harness._setup_hermetic_server()
        self.addCleanup(self._harness.doCleanups)
        self.base_url = self._harness.base_url
        self._json = _json

    def _write_shift(self, run_id, meta, events):
        runs_dir = self._harness.runs_dir
        (runs_dir / f"{run_id}.meta.json").write_text(
            self._json.dumps(meta, indent=2), encoding="utf-8", newline="\n"
        )
        with (runs_dir / f"{run_id}.events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
            for ev in events:
                fh.write(self._json.dumps(ev) + "\n")
        import server as _srv
        _srv._HARNESS_ENTRY_CACHE.clear()
        _srv._invalidate_sessions_cache()

    def _reset_shifts_to_shift1(self, prefix: str):
        runs_dir = self._harness.runs_dir
        repo_dir = str(self._harness.repo_dir)
        for name in (f"{prefix}-1", f"{prefix}-2", f"{prefix}-3"):
            for ext in (".meta.json", ".events.jsonl"):
                p = runs_dir / (name + ext)
                if p.exists():
                    p.unlink()

        s1_html = "<html><head><title>Quarterly Velocity Report</title></head><body><h1>Velocity Q4</h1><p>All metrics green.</p></body></html>"
        s1_py = "\n".join([
            "def score_shift(metrics):",
            "    total = 0.0",
            "    count = 0",
            "    for value in metrics:",
            "        if value is None:",
            "            continue",
            "        total += float(value)",
            "        count += 1",
            "    ratio = total / count if count else 0.0",
            "    return {'total': total, 'ratio': ratio}",
        ])
        self._write_shift(
            f"{prefix}-1",
            {
                "run_id": f"{prefix}-1",
                "session_id": f"{prefix}-uuid-1",
                "label": f"Lineage {prefix} 1",
                "display_title": "Lineage Alpha",
                "role": "alpha",
                "alpha_id": f"alpha-{prefix}",
                "pack_id": "neon",
                "status": "done",
                "model": "claude-opus",
                "cwd": repo_dir,
                "shift_number": 1,
                "prior_session_ids": [],
                "started_at": "2026-12-20T13:00:00Z",
                "updated_at": "2026-12-20T13:05:00Z",
                "finished_at": "2026-12-20T13:05:00Z",
            },
            [
                {"type": "system", "subtype": "init", "session_id": f"{prefix}-uuid-1"},
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T13:02:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Here is Shift 1 report:\n```html\n" + s1_html + "\n```\n\n"
                                    "And helper code:\n```python\n" + s1_py + "\n```"
                                ),
                            }
                        ],
                    },
                },
            ],
        )

    def _rotate_to_shift2(self, prefix: str):
        repo_dir = str(self._harness.repo_dir)
        s1_meta_path = self._harness.runs_dir / f"{prefix}-1.meta.json"
        s1_meta = self._json.loads(s1_meta_path.read_text(encoding="utf-8"))
        s1_meta["rotated_to"] = f"harness:{prefix}-2"
        s1_meta_path.write_text(self._json.dumps(s1_meta, indent=2), encoding="utf-8", newline="\n")
        s2_md = "# Shift 2 Architecture Notes\n- Side panel preserves open reports across rotations."
        self._write_shift(
            f"{prefix}-2",
            {
                "run_id": f"{prefix}-2",
                "session_id": f"{prefix}-uuid-2",
                "label": f"Lineage {prefix} 2",
                "display_title": "Lineage Alpha",
                "role": "alpha",
                "alpha_id": f"alpha-{prefix}",
                "pack_id": "neon",
                "status": "done",
                "model": "claude-opus",
                "cwd": repo_dir,
                "shift_number": 2,
                "rotated_from": f"harness:{prefix}-1",
                "prior_session_ids": [f"harness:{prefix}-1"],
                "started_at": "2026-12-20T14:00:00Z",
                "updated_at": "2026-12-20T14:05:00Z",
                "finished_at": "2026-12-20T14:05:00Z",
            },
            [
                {"type": "system", "subtype": "init", "session_id": f"{prefix}-uuid-2"},
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T14:02:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Shift 2 doc:\n```markdown\n" + s2_md + "\n```"}
                        ],
                    },
                },
            ],
        )

    def _rotate_to_shift3(self, prefix: str):
        repo_dir = str(self._harness.repo_dir)
        s2_meta_path = self._harness.runs_dir / f"{prefix}-2.meta.json"
        s2_meta = self._json.loads(s2_meta_path.read_text(encoding="utf-8"))
        s2_meta["rotated_to"] = f"harness:{prefix}-3"
        s2_meta_path.write_text(self._json.dumps(s2_meta, indent=2), encoding="utf-8", newline="\n")
        s3_html = "<html><head><title>Shift 3 Live Summary</title></head><body><h1>Shift 3</h1><p>Fresh shift ready.</p></body></html>"
        self._write_shift(
            f"{prefix}-3",
            {
                "run_id": f"{prefix}-3",
                "session_id": f"{prefix}-uuid-3",
                "label": f"Lineage {prefix} 3",
                "display_title": "Lineage Alpha",
                "role": "alpha",
                "alpha_id": f"alpha-{prefix}",
                "pack_id": "neon",
                "status": "done",
                "model": "claude-opus",
                "cwd": repo_dir,
                "shift_number": 3,
                "rotated_from": f"harness:{prefix}-2",
                "prior_session_ids": [f"harness:{prefix}-1", f"harness:{prefix}-2"],
                "started_at": "2026-12-20T15:00:00Z",
                "updated_at": "2026-12-20T15:05:00Z",
                "finished_at": "2026-12-20T15:05:00Z",
            },
            [
                {"type": "system", "subtype": "init", "session_id": f"{prefix}-uuid-3"},
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T15:02:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Shift 3 report:\n```html\n" + s3_html + "\n```"}
                        ],
                    },
                },
            ],
        )

    def _run_theme_flow(self, browser, theme: str) -> None:
        from tests.test_wolfeden_e2e_smoke import LIGHT_THEME_EVALUATE, LIGHT_THEME_INIT_SCRIPT

        prefix = f"{theme}-shift"
        self._reset_shifts_to_shift1(prefix)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        if theme == "light":
            ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
        page = ctx.new_page()
        page_errors = []
        console_errors = []
        bad_responses = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("response", lambda resp: bad_responses.append((resp.status, resp.url)) if resp.status >= 400 else None)

        try:
            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=20000)
            if theme == "light":
                page.evaluate(LIGHT_THEME_EVALUATE)

            # 1. Open Shift 1 from the sidebar, click inline report card's "Open in Panel", then Pin it.
            s1_row = page.locator(f"button.session-item[data-id='harness:{prefix}-1']").first
            s1_row.wait_for(state="visible", timeout=15000)
            s1_row.click()
            open_btn = page.locator("[data-report-open-panel='1']").first
            open_btn.wait_for(state="visible", timeout=15000)
            open_btn.click()

            page.wait_for_function(
                "() => document.getElementById('sideDrawer')?.classList.contains('open')"
                " && (document.querySelector('#artifactStage .artifact-stage-title')?.textContent || '').includes('Quarterly Velocity Report')",
                timeout=10000,
            )
            page.locator("#artifactStage [data-artifact-action='pin']").click()
            page.wait_for_function(
                "() => document.querySelector('#artifactStage [data-artifact-action=\"pin\"]')?.getAttribute('aria-pressed') === 'true'"
                " && document.querySelector('#artifactStage [data-pin-badge=\"1\"]') !== null",
                timeout=10000,
            )

            # 2. Rotate Shift 1 -> Shift 2 live: select Shift 2 when it appears in the sidebar!
            self._rotate_to_shift2(prefix)
            s2_row = page.locator(f"button.session-item[data-id='harness:{prefix}-2']").first
            s2_row.wait_for(state="visible", timeout=15000)
            s2_row.click()
            page.wait_for_function(
                "() => document.getElementById('sideDrawer')?.classList.contains('open')"
                " && (document.querySelector('#artifactStage .artifact-stage-title')?.textContent || '').includes('Quarterly Velocity Report')"
                " && (document.querySelector('#artifactStage [data-shift-badge=\"1\"]')?.textContent || '').trim() === 'Shift #1'"
                " && document.querySelectorAll('#artifactsStrip .artifact-chip').length >= 3",
                timeout=15000,
            )

            # Verify badge visibility and theme styling in the live DOM.
            badge_info = page.evaluate(
                """() => {
                    const sb = document.querySelector('#artifactStage [data-shift-badge="1"]');
                    const pb = document.querySelector('#artifactStage [data-pin-badge="1"]');
                    const sStyle = sb ? getComputedStyle(sb) : null;
                    const pStyle = pb ? getComputedStyle(pb) : null;
                    return {
                        shiftText: sb ? sb.textContent.trim() : "",
                        pinText: pb ? pb.textContent.trim() : "",
                        shiftColor: sStyle ? sStyle.color : "",
                        pinColor: pStyle ? pStyle.color : "",
                    };
                }"""
            )
            self.assertEqual(badge_info["shiftText"], "Shift #1")
            self.assertEqual(badge_info["pinText"], "Pinned")
            self.assertTrue(badge_info["shiftColor"])
            self.assertTrue(badge_info["pinColor"])

            # 3. Rotate Shift 2 -> Shift 3 + full browser reload: restores persisted report across lineage & hydrates Shift 2 + Shift 1!
            self._rotate_to_shift3(prefix)
            page.reload(wait_until="domcontentloaded", timeout=20000)
            if theme == "light":
                page.evaluate(LIGHT_THEME_EVALUATE)
            s3_row = page.locator(f"button.session-item[data-id='harness:{prefix}-3']").first
            s3_row.wait_for(state="visible", timeout=15000)
            s3_row.click()
            page.wait_for_function(
                "() => document.getElementById('sideDrawer')?.classList.contains('open')"
                " && (document.querySelector('#artifactStage .artifact-stage-title')?.textContent || '').includes('Quarterly Velocity Report')"
                " && (document.querySelector('#artifactStage [data-shift-badge=\"1\"]')?.textContent || '').trim() === 'Shift #1'"
                " && Array.from(document.querySelectorAll('#artifactsStrip .artifact-shift-badge')).some(el => el.textContent.trim() === 'Shift #2')"
                " && Array.from(document.querySelectorAll('#artifactsStrip .artifact-chip-title')).some(el => el.textContent.includes('Shift 3 Live Summary'))",
                timeout=15000,
            )

            # 4. Explicit Unpin clears persisted state cleanly.
            page.locator("#artifactStage [data-artifact-action='pin']").click()
            page.wait_for_function(
                "() => document.querySelector('#artifactStage [data-pin-badge=\"1\"]') === null",
                timeout=10000,
            )
            after_unpin = page.evaluate(
                "() => JSON.parse(localStorage.getItem('wolfeden.panelLineageDocs') || '{}')"
            )
            self.assertEqual(after_unpin, {}, f"{theme}: unpin must clear persisted lineage state")

            # 5. Re-open unpinned Shift 3 report, toggle drawer shut via header Panel button (preserves doc),
            #    re-open it, then click explicit Close (clears persisted state & closes drawer).
            page.locator("[data-report-open-panel='1']").first.click()
            page.wait_for_function(
                "() => document.getElementById('sideDrawer')?.classList.contains('open')"
                " && (document.querySelector('#artifactStage .artifact-stage-title')?.textContent || '').includes('Shift 3 Live Summary')",
                timeout=10000,
            )
            page.locator("#hdrDrawerBtn").click()
            page.wait_for_function(
                "() => !document.getElementById('sideDrawer')?.classList.contains('open')",
                timeout=10000,
            )
            after_toggle_shut = page.evaluate(
                "() => JSON.parse(localStorage.getItem('wolfeden.panelLineageDocs') || '{}')"
            )
            self.assertTrue(
                len(after_toggle_shut) == 1
                and next(iter(after_toggle_shut.values())).get("drawerOpen") is False,
                f"{theme}: header Panel toggle must preserve unpinned doc with drawerOpen=False",
            )
            page.locator("#hdrDrawerBtn").click()
            page.wait_for_function(
                "() => document.getElementById('sideDrawer')?.classList.contains('open')"
                " && (document.querySelector('#artifactStage .artifact-stage-title')?.textContent || '').includes('Shift 3 Live Summary')",
                timeout=10000,
            )
            page.locator("#artifactStage [data-artifact-action='close-doc']").click()
            page.wait_for_function(
                "() => !document.getElementById('sideDrawer')?.classList.contains('open')",
                timeout=10000,
            )
            after_close = page.evaluate(
                "() => JSON.parse(localStorage.getItem('wolfeden.panelLineageDocs') || '{}')"
            )
            self.assertEqual(after_close, {}, f"{theme}: explicit close must clear persisted lineage state")

            self.assertEqual(page_errors, [], f"{theme}: unexpected page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"{theme}: unexpected console errors: {console_errors}")
            self.assertEqual(bad_responses, [], f"{theme}: unexpected HTTP >= 400 responses: {bad_responses}")
        finally:
            ctx.close()

    def test_shift_lineage_persistence_dark_and_light(self):
        with _sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                self._run_theme_flow(browser, "dark")
                self._run_theme_flow(browser, "light")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
