#!/usr/bin/env python3
"""Hermetic tests for the Full-Page Task Board Expand toggle (wp-06a.10).

The feature lives in ``packages/wolfeden/index.html`` as one fenced CSS slice
(``/* --- Full-Page Task Board Expand (wp-06a.10) ---`` ...
``/* --- End ... --- */``) plus the toggle button markup, the inline JS
wiring inside the single inline ``<script>`` block, and the pure helper
module ``packages/wolfeden/js/beads-fullpage.js``
(``window.WolfeDenBeadsFullPage`` / ``module.exports``). Coverage:

1. ``TestFullPageHygiene`` — file hygiene (UTF-8, no BOM, LF) for index.html,
   the helper module and this test file; the ``node --check`` syntax gate over
   the module and every inline ``<script>`` block; integrity of the
   neighbouring wp-7oh redesign CSS slice markers.
2. ``TestFullPageMarkup`` — the ``#beadsFullPageBtn`` toggle inside
   ``#beadsToolbar`` next to ``#refreshBeadsBtn`` / ``#openNewBeadModalBtn``,
   with ``aria-pressed``, the two inline SVG expand/collapse icons and the
   visible ``Full Page`` label; the ``/js/beads-fullpage.js`` script tag ahead
   of the inline script.
3. ``TestFullPageCssSlice`` — the shell collapse (rail + sidebar grid tracks),
   the ``!important`` hiding of every top strip/banner, the tight
   ``10px 14px`` / ``8px`` board padding, the ``flex: 1; min-height: 0``
   viewport rules for all four layouts, the icon swap under
   ``[aria-pressed="true"]``, the preserved toolbar/viewport chrome, and the
   zero-hardcoded-colour rule (theme tokens only, dark and light).
4. ``TestFullPageInlineWiring`` — the ``wolfeden_beads_fullpage_v1`` key and
   delegating load/save wrappers, the ``cockpit.fullPage`` state, the
   ``switchView`` reconciliation hook, the Escape handler integration and the
   button click wiring.
5. ``TestFullPageJsRuntime`` — live Node.js execution of the helper module:
   pref normalisation ("1"/"0"/"true"/"false"), persistence + restore across a
   simulated reload, DOM sync (classes, ``data-fullpage``, ``aria-pressed``,
   label/title swap), view-switch reconciliation keeping the persisted pref,
   the visibility-filtered blocking-overlay probe, focused-input Esc detection
   and the full Escape reducer truth table.

Hermeticity: only ``packages/wolfeden/index.html``, the helper module and this
test file are read (as text); every Node runner script is written under the
repo's git-ignored ``.wolfepack-tmp/`` scratch dir and unconditionally removed
in a ``finally`` block. No ``~/.claude``, ``~/.wolfepack`` or ``:4100`` access
and no backend module imports, so no live state is read or mutated.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "beads-fullpage.js"
# Repo scratch dir (git-ignored); never a dev-server-watched folder.
TMP_DIR = ROOT / ".wolfepack-tmp"

# Marker comments fencing the full-page CSS slice in index.html.
MARKER_CSS = "/* --- Full-Page Task Board Expand (wp-06a.10) ---"
MARKER_CSS_END = "/* --- End Full-Page Task Board Expand (wp-06a.10) --- */"
# The neighbouring wp-7oh redesign slice that must stay intact.
MARKER_REDESIGN_CSS = "/* Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */"
MARKER_REDESIGN_CSS_END = "/* End Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */"

FULLPAGE_LS_KEY = "wolfeden_beads_fullpage_v1"
LABEL_ENTER = "Full Page"
LABEL_EXIT = "Exit Full Page"

# Every top strip / banner the full-page mode must hide.
HIDDEN_STRIP_SELECTORS = [
    "#tasksView.is-fullpage .command-breadcrumb",
    "#tasksView.is-fullpage .tasks-head",
    "#tasksView.is-fullpage #tasksOverloadBanner",
    "#tasksView.is-fullpage #beadsFleetStrip",
    "#tasksView.is-fullpage #cockpitEngineBar",
    "#tasksView.is-fullpage #beadsInitiativeBar",
    "#tasksView.is-fullpage #beadsActiveInitSummary",
    "#tasksView.is-fullpage #legacyTasksBanner",
]
# Board chrome that must stay reachable in full-page mode (never hidden).
RETAINED_IDS = [
    "#beadsToolbar",
    "#beadsSavedViewsBar",
    "#beadsActiveFilterChips",
    "#beadsBoardNotice",
    "#beadsViewport",
]

_NODE_PRELUDE = r"""
const assertState = { fails: [] };
function eq(actual, expected, msg) {
  if (actual !== expected) {
    assertState.fails.push(msg + " -> got " + JSON.stringify(actual)
      + ", want " + JSON.stringify(expected));
  }
}
function ok(cond, msg) { if (!cond) assertState.fails.push(msg); }
function makeClassList(initial) {
  const set = new Set(initial || []);
  return {
    toggle: function (name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) { set.add(name); return true; }
      set.delete(name); return false;
    },
    add: function (name) { set.add(name); },
    remove: function (name) { set.delete(name); },
    contains: function (name) { return set.has(name); },
    _set: set,
  };
}
function makeEl(tag) {
  const attrs = Object.create(null);
  const el = {
    nodeType: 1,
    tagName: String(tag || "div").toUpperCase(),
    classList: makeClassList(),
    style: {},
    textContent: "",
    setAttribute: function (k, v) { attrs[k] = String(v); },
    getAttribute: function (k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    querySelector: function () { return null; },
  };
  return el;
}
function makeFullPageBtn() {
  const btn = makeEl("button");
  const label = { textContent: "Full Page" };
  btn.querySelector = function (sel) {
    return sel === ".beads-fullpage-label" ? label : null;
  };
  btn._label = label;
  return btn;
}
function makeStorage(mem) {
  return {
    getItem: function (k) { return mem.has(k) ? mem.get(k) : null; },
    setItem: function (k, v) { mem.set(k, String(v)); },
    removeItem: function (k) { mem.delete(k); },
  };
}
function finish() {
  console.log(JSON.stringify({ fails: assertState.fails }));
  if (assertState.fails.length) process.exitCode = 1;
}
"""


def _extract_function(html: str, name: str) -> str:
    """Verbatim source of ``function <name>(...) { ... }`` via brace matching.

    Safe for every helper touched here: none of their string literals contain
    unbalanced braces.
    """
    marker = "function " + name + "("
    start = html.find(marker)
    if start == -1:
        raise AssertionError("%s not found in index.html" % marker)
    open_pos = html.find("{", start)
    if open_pos == -1:
        raise AssertionError("no opening brace for %s" % name)
    depth = 0
    for i in range(open_pos, len(html)):
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
    raise AssertionError("unbalanced braces while extracting %s" % name)


def _extract_css_slice(html: str) -> str:
    start = html.find(MARKER_CSS)
    if start == -1:
        raise AssertionError("full-page CSS start marker not found")
    end = html.find(MARKER_CSS_END, start)
    if end == -1:
        raise AssertionError("full-page CSS end marker not found")
    return html[start:end]


def _run_node_json(js_source: str, runner_name: str) -> dict:
    """Run ``js_source`` with Node.js and return its JSON stdout.

    The runner is written to the git-ignored ``.wolfepack-tmp/`` scratch dir
    and unconditionally removed afterwards. Skips when node is unavailable.
    """
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not installed; JS runtime gate skipped")
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    path = TMP_DIR / runner_name
    path.write_text(js_source, encoding="utf-8", newline="\n")
    try:
        proc = subprocess.run(
            [node, str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=90,
        )
    finally:
        path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise AssertionError(
            "node runner %s failed (%d):\n%s\n%s"
            % (runner_name, proc.returncode, proc.stdout, proc.stderr))
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _fullpage_node(body: str, runner_name: str) -> list:
    """Run a module-level assertion script; return the failure list."""
    src = "const api = require(%s);\n" % json.dumps(
        str(MODULE_JS).replace("\\", "/"))
    src += _NODE_PRELUDE
    src += body
    src += "\nfinish();\n"
    out = _run_node_json(src, runner_name)
    return out["fails"]


class TestFullPageHygiene(unittest.TestCase):
    """File hygiene, the node --check syntax gate and neighbour-slice integrity."""

    @classmethod
    def setUpClass(cls):
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.module_raw = MODULE_JS.read_bytes()
        cls.module_src = cls.module_raw.decode("utf-8")

    def test_index_html_utf8_no_bom_no_crlf(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"),
                         "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        self.assertIn(MARKER_CSS, self.html)
        self.assertIn(MARKER_CSS_END, self.html)

    def test_module_utf8_no_bom_no_crlf(self):
        self.assertFalse(self.module_raw.startswith(b"\xef\xbb\xbf"),
                         "beads-fullpage.js must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.module_raw,
                         "beads-fullpage.js must use LF line endings")

    def test_this_test_file_hygiene(self):
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"),
                         "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_module_passes_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        proc = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120,
        )
        self.assertEqual(proc.returncode, 0,
                         "node --check failed on beads-fullpage.js:\n%s" % proc.stderr)

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(blocks, "no inline <script> blocks found in index.html")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        for idx, block in enumerate(blocks):
            path = TMP_DIR / ("wp06a10_check_block_%d.js" % idx)
            path.write_text(block, encoding="utf-8", newline="\n")
            try:
                proc = subprocess.run(
                    [node, "--check", str(path)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=120,
                )
                self.assertEqual(
                    proc.returncode, 0,
                    "node --check failed on inline <script> block %d:\n%s"
                    % (idx, proc.stderr))
            finally:
                path.unlink(missing_ok=True)

    def test_neighbour_slice_markers_intact(self):
        # The full-page slice must not clobber the neighbouring redesign slice.
        self.assertEqual(self.html.count(MARKER_REDESIGN_CSS), 1,
                         "wp-7oh redesign CSS start marker missing or duplicated")
        self.assertEqual(self.html.count(MARKER_REDESIGN_CSS_END), 1,
                         "wp-7oh redesign CSS end marker missing or duplicated")
        self.assertEqual(self.html.count(MARKER_CSS), 1,
                         "full-page CSS start marker missing or duplicated")
        self.assertEqual(self.html.count(MARKER_CSS_END), 1,
                         "full-page CSS end marker missing or duplicated")
        self.assertLess(self.html.index(MARKER_REDESIGN_CSS_END),
                        self.html.index(MARKER_CSS),
                        "the full-page CSS slice must come after the redesign slice")


class TestFullPageMarkup(unittest.TestCase):
    """The toggle button DOM inside #beadsToolbar."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_button_lives_in_toolbar_next_to_refresh_and_new_bead(self):
        toolbar_start = self.html.index('id="beadsToolbar"')
        segment_end = self.html.index('id="beadsActiveFilterChips"')
        segment = self.html[toolbar_start:segment_end]
        self.assertIn('id="beadsFullPageBtn"', segment,
                      "#beadsFullPageBtn must live inside #beadsToolbar")
        refresh_pos = segment.index('id="refreshBeadsBtn"')
        btn_pos = segment.index('id="beadsFullPageBtn"')
        new_pos = segment.index('id="openNewBeadModalBtn"')
        self.assertLess(refresh_pos, btn_pos,
                        "the toggle sits next to #refreshBeadsBtn / #openNewBeadModalBtn")
        self.assertLess(btn_pos, new_pos)

    def test_button_attributes_icons_and_label(self):
        btn_start = self.html.index('<button class="beads-toggle-btn beads-fullpage-btn" id="beadsFullPageBtn"')
        btn_end = self.html.index("</button>", btn_start) + len("</button>")
        btn_html = self.html[btn_start:btn_end]
        self.assertIn('aria-pressed="false"', btn_html,
                      "the toggle exposes aria-pressed, synced by JS")
        self.assertIn('type="button"', btn_html)
        self.assertIn("title=", btn_html, "the toggle carries a tooltip")
        self.assertEqual(btn_html.count("<svg"), 2,
                         "two inline SVG icons: expand (normal) + collapse (expanded)")
        self.assertIn("beads-fullpage-icon-expand", btn_html)
        self.assertIn("beads-fullpage-icon-collapse", btn_html)
        self.assertIn('aria-hidden="true"', btn_html,
                      "decorative icons stay hidden from assistive tech")
        self.assertIn('id="beadsFullPageLabel"', btn_html)
        self.assertIn(">%s<" % LABEL_ENTER, btn_html,
                      "the visible label reads '%s' in the normal state" % LABEL_ENTER)

    def test_helper_module_script_tag_precedes_inline_script(self):
        tag = '<script src="/js/beads-fullpage.js"></script>'
        tag_pos = self.html.find(tag)
        self.assertNotEqual(tag_pos, -1, "index.html must load /js/beads-fullpage.js")
        # Anchor the main inline script by its QUEUE_LS_KEY constant, then walk
        # back to the IIFE opening that contains it: comment blocks (e.g. the
        # wp-06a.13 impact-confirm header) may sit between the opening and the
        # key, so one exact prefix string spanning both is too brittle.
        key = 'const QUEUE_LS_KEY = "wolfeden_msg_queues_v1"'
        key_pos = self.html.find(key)
        self.assertNotEqual(key_pos, -1, "main inline script anchor not found")
        self.assertEqual(self.html.count(key), 1,
                         "the QUEUE_LS_KEY anchor must be unique in index.html")
        inline_pos = self.html.rfind("<script>\n(function () {", 0, key_pos)
        self.assertNotEqual(inline_pos, -1,
                            "QUEUE_LS_KEY must live inside the main inline <script> block")
        self.assertLess(tag_pos, inline_pos,
                        "the module must load before the inline script uses it")

    def test_helper_module_is_a_umd_module(self):
        src = MODULE_JS.read_text(encoding="utf-8")
        self.assertIn("module.exports", src,
                      "Node.js tests must be able to require() the module")
        self.assertIn("root.WolfeDenBeadsFullPage = api", src)
        self.assertIn("root.WolfeDenTasksFullPage = api", src,
                      "the brief's window.WolfeDenTasksFullPage alias is exposed")


class TestFullPageCssSlice(unittest.TestCase):
    """The fenced CSS slice: shell collapse, strip hiding, theme safety."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.css = _extract_css_slice(cls.html)

    def test_shell_collapses_rail_and_sidebar_only_while_fullpage(self):
        self.assertIn(".app.tasks-board-fullpage { grid-template-columns: 1fr; }",
                      self.css)
        for chrome in (".project-rail", ".sidebar", ".sidebar-backdrop",
                       ".sidebar-expand-btn"):
            self.assertIn(".app.tasks-board-fullpage %s { display: none; }" % chrome,
                          self.css,
                          "full page hides the %s chrome" % chrome)
        self.assertIn("@media (max-width: 820px)", self.css)
        self.assertIn("grid-template-rows: 1fr", self.css,
                      "mobile: the hidden top strip must not leave an auto row")

    def test_top_strips_and_banners_are_hidden(self):
        for selector in HIDDEN_STRIP_SELECTORS:
            self.assertIn(selector, self.css,
                          "full page hides %s" % selector)
        self.assertIn("{ display: none !important; }", self.css,
                      "JS toggles inline display on some banners; !important wins")

    def test_tight_edge_to_edge_board_geometry(self):
        self.assertIn("#tasksView.is-fullpage { padding: 10px 14px; gap: 8px; overflow: hidden; }",
                      self.css)
        self.assertIn("#tasksView.is-fullpage .beads-board-panel { flex: 1; min-height: 0; gap: 8px; }",
                      self.css)
        self.assertIn("#tasksView.is-fullpage .beads-viewport { flex: 1; min-height: 0; }",
                      self.css,
                      "#beadsViewport gets flex:1; min-height:0 for all four layouts")
        # Narrow widths restore the internal-scroll model instead of the
        # page-scroll stacking, so kanban/timeline stay usable edge-to-edge.
        self.assertIn("@media (max-width: 900px)", self.css)
        self.assertIn("#tasksView.is-fullpage .beads-kanban { flex-direction: row;", self.css)

    def test_toolbar_and_viewport_chrome_is_preserved(self):
        for retained in RETAINED_IDS:
            self.assertNotIn("is-fullpage %s" % retained, self.css,
                             "full page must keep %s reachable" % retained)
            self.assertNotIn("is-fullpage %s " % retained, self.css)
        # The Exit Full Page highlight reuses the existing pressed-state rule
        # (theme tokens only), and the icon swaps under aria-pressed.
        self.assertIn('#tasksView .beads-toggle-btn[aria-pressed="true"]', self.html)
        self.assertIn("var(--tk-burnt)", self.html)
        self.assertIn('#tasksView .beads-fullpage-btn[aria-pressed="true"] '
                      '.beads-fullpage-icon-expand { display: none; }', self.css)
        self.assertIn('#tasksView .beads-fullpage-btn[aria-pressed="true"] '
                      '.beads-fullpage-icon-collapse { display: block; }', self.css)

    def test_slice_has_zero_hardcoded_colors(self):
        # Dark and light themes both work because every color comes from the
        # existing token rules: the slice must not hardcode any.
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", self.css),
                          "no hex colors allowed in the full-page CSS slice")
        self.assertIsNone(re.search(r"\brgba?\(|\bhsl", self.css),
                          "no rgb()/hsl() colors allowed in the full-page CSS slice")

    def test_light_theme_anchors_for_tasks_view_exist(self):
        for anchor in (':root[data-theme="light"] #tasksView',
                       "body.theme-light #tasksView",
                       "body.light #tasksView"):
            self.assertIn(anchor, self.html,
                          "light-theme anchor %s must exist for token overrides" % anchor)


class TestFullPageInlineWiring(unittest.TestCase):
    """The inline JS wiring inside index.html."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_ls_key_and_delegating_pref_wrappers(self):
        self.assertIn('const BEADS_FULLPAGE_LS_KEY = "%s";' % FULLPAGE_LS_KEY,
                      self.html)
        key_pos = self.html.index('const BEADS_FULLPAGE_LS_KEY')
        cockpit_pos = self.html.index("const cockpit = {")
        self.assertLess(key_pos, cockpit_pos,
                        "the key must be declared before the cockpit state uses it")
        load_src = _extract_function(self.html, "loadBeadsFullPagePref")
        self.assertIn("window.WolfeDenBeadsFullPage", load_src)
        self.assertIn("loadFullPagePref", load_src)
        self.assertIn("BEADS_FULLPAGE_LS_KEY", load_src,
                      "inline fallback reads the same key when the module is absent")
        save_src = _extract_function(self.html, "saveBeadsFullPagePref")
        self.assertIn("saveFullPagePref", save_src)
        self.assertIn('localStorage.setItem(BEADS_FULLPAGE_LS_KEY, on ? "1" : "0")',
                      save_src)

    def test_state_and_dom_sync_functions(self):
        self.assertIn("fullPage: loadBeadsFullPagePref(),", self.html,
                      "cockpit state carries the persisted pref")
        sync_src = _extract_function(self.html, "syncBeadsFullPageUi")
        for needle in ("syncFullPageDom", "is-fullpage", "tasks-board-fullpage",
                       "data-fullpage", "aria-pressed", '$cid("beadsFullPageBtn")'):
            self.assertIn(needle, sync_src)
        set_src = _extract_function(self.html, "setBeadsFullPage")
        self.assertIn("saveBeadsFullPagePref(cockpit.fullPage)", set_src)
        self.assertIn("syncBeadsFullPageUi()", set_src)
        toggle_src = _extract_function(self.html, "toggleBeadsFullPage")
        self.assertIn("setBeadsFullPage(!cockpit.fullPage)", toggle_src)
        esc_src = _extract_function(self.html, "handleBeadsFullPageEscape")
        self.assertIn("shouldExitFullPageOnEscape", esc_src)
        self.assertIn("setBeadsFullPage(false)", esc_src,
                      "the reducer decides; the handler performs the exit")

    def test_view_switch_reconciliation_hook(self):
        toggle_line = 'el.tasksView.classList.toggle("open", isTasks);'
        hook = ('if (typeof window._syncBeadsFullPageForView === "function") '
                'window._syncBeadsFullPageForView(isTasks);')
        self.assertIn(hook, self.html)
        self.assertGreater(self.html.index(hook), self.html.index(toggle_line),
                           "the hook runs after #tasksView's open class is set")
        self.assertIn("window._syncBeadsFullPageForView = function", self.html)

    def test_escape_handler_integration(self):
        self.assertIn('const wasBeadShow = state.view === "bead-show";', self.html)
        self.assertIn("if (!hadOpenUi && wasBeadShow) closeBeadShowPage();", self.html)
        self.assertIn("window._beadsFullPageOnEscape({ consumedByUi: hadOpenUi || wasBeadShow });",
                      self.html,
                      "a consumed keypress (modal/menu/bead-show) never exits full page")
        hook_pos = self.html.index("window._beadsFullPageOnEscape = function")
        chunk = self.html[hook_pos:hook_pos + 2000]
        self.assertIn("isBlockingOverlayOpen", chunk)
        self.assertIn("focusedInputNeedsEscape", chunk)
        self.assertIn('classList.contains("open")', chunk,
                      "Escape only acts while #tasksView is open")

    def test_button_click_and_initial_sync_wiring(self):
        self.assertIn('const fullPageBtn = $cid("beadsFullPageBtn");', self.html)
        self.assertIn('if (fullPageBtn) fullPageBtn.addEventListener("click", '
                      'function () { toggleBeadsFullPage(); });', self.html)
        self.assertGreaterEqual(self.html.count("syncBeadsFullPageUi();"), 3,
                                "set/toggle + view hook + initial load all sync")


class TestFullPageJsRuntime(unittest.TestCase):
    """Live Node.js execution of packages/wolfeden/js/beads-fullpage.js."""

    def test_api_surface(self):
        body = """
const expected = [
  "FULLPAGE_LS_KEY", "normalizeFullPagePref", "loadFullPagePref", "saveFullPagePref",
  "computeShellFlags", "syncFullPageDom", "isElementVisible", "isBlockingOverlayOpen",
  "focusedInputNeedsEscape", "shouldExitFullPageOnEscape",
];
for (const key of expected) ok(api[key] !== undefined, "api." + key + " exists");
eq(api.FULLPAGE_LS_KEY, "wolfeden_beads_fullpage_v1", "persisted key");
eq(api.LABEL_ENTER, "Full Page", "enter label");
eq(api.LABEL_EXIT, "Exit Full Page", "exit label");
ok(api.TITLE_EXIT.indexOf("Esc") !== -1, "the expanded tooltip mentions Esc");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_api_surface.js"), [])

    def test_normalize_and_persistence_roundtrip(self):
        body = """
eq(api.normalizeFullPagePref("1"), true, "norm 1");
eq(api.normalizeFullPagePref("true"), true, "norm true");
eq(api.normalizeFullPagePref("  TRUE "), true, "norm case/space");
eq(api.normalizeFullPagePref(true), true, "norm boolean");
eq(api.normalizeFullPagePref("0"), false, "norm 0");
eq(api.normalizeFullPagePref("false"), false, "norm false");
eq(api.normalizeFullPagePref(""), false, "norm empty");
eq(api.normalizeFullPagePref(null), false, "norm null");
eq(api.normalizeFullPagePref(undefined), false, "norm undefined");
eq(api.normalizeFullPagePref("garbage"), false, "norm garbage");
eq(api.normalizeFullPagePref(false), false, "norm boolean false");
const mem = new Map();
const storage = makeStorage(mem);
eq(api.loadFullPagePref(storage), false, "default off");
eq(api.saveFullPagePref(true, storage), true, "save on");
eq(mem.get("wolfeden_beads_fullpage_v1"), "1", "persisted as 1");
eq(api.loadFullPagePref(storage), true, "load on");
// Simulated page reload: rehydrate the storage from serialized entries.
const persisted = JSON.stringify(Array.from(mem.entries()));
const mem2 = new Map(JSON.parse(persisted));
eq(api.loadFullPagePref(makeStorage(mem2)), true, "restored after reload");
api.saveFullPagePref(false, storage);
eq(mem.get("wolfeden_beads_fullpage_v1"), "0", "persisted as 0");
// Legacy values normalize too.
const memTrue = new Map([["wolfeden_beads_fullpage_v1", "true"]]);
eq(api.loadFullPagePref(makeStorage(memTrue)), true, "legacy 'true'");
const memFalse = new Map([["wolfeden_beads_fullpage_v1", "false"]]);
eq(api.loadFullPagePref(makeStorage(memFalse)), false, "legacy 'false'");
// A throwing storage (private mode) degrades safely.
const bad = { getItem: function () { throw new Error("denied"); },
              setItem: function () { throw new Error("denied"); } };
eq(api.loadFullPagePref(bad), false, "throwing storage read");
eq(api.saveFullPagePref(true, bad), false, "throwing storage write");
// Shell flags: active only while the Tasks board is open.
eq(api.computeShellFlags({ tasksViewOpen: true, prefOn: true }).fullPageActive, true, "open+on");
eq(api.computeShellFlags({ tasksViewOpen: false, prefOn: true }).fullPageActive, false, "closed+on");
eq(api.computeShellFlags({ tasksViewOpen: false, prefOn: true }).prefOn, true,
   "leaving Tasks keeps the pref");
eq(api.computeShellFlags({ tasksViewOpen: true, prefOn: "0" }).fullPageActive, false, "open+off");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_persistence.js"), [])

    def test_dom_sync_toggle_and_labels(self):
        body = """
const tv = makeEl("section"); tv.classList.add("open");
const shell = makeEl("div");
const btn = makeFullPageBtn();
let active = api.syncFullPageDom({ on: true, tasksViewOpen: true,
  tasksView: tv, shell: shell, btn: btn });
eq(active, true, "active when open + on");
ok(tv.classList.contains("is-fullpage"), "#tasksView gets is-fullpage");
eq(tv.getAttribute("data-fullpage"), "true", "data-fullpage=true");
ok(shell.classList.contains("tasks-board-fullpage"), "outer .app shell class");
eq(btn.getAttribute("aria-pressed"), "true", "aria-pressed=true");
ok(String(btn.getAttribute("title")).indexOf("Esc") !== -1, "tooltip mentions Esc");
eq(btn.getAttribute("aria-label"), "Exit Full Page", "aria-label swaps");
eq(btn._label.textContent, "Exit Full Page", "visible label swaps");
// Pref on but Tasks closed: no chrome anywhere, button shows the normal state.
const tv2 = makeEl("section");
const shell2 = makeEl("div");
const btn2 = makeFullPageBtn();
active = api.syncFullPageDom({ on: true, tasksViewOpen: false,
  tasksView: tv2, shell: shell2, btn: btn2 });
eq(active, false, "inactive when Tasks closed");
ok(!tv2.classList.contains("is-fullpage"), "no is-fullpage when closed");
eq(tv2.getAttribute("data-fullpage"), "false", "data-fullpage=false");
ok(!shell2.classList.contains("tasks-board-fullpage"),
   "switching views never leaves the sidebar hidden");
eq(btn2.getAttribute("aria-pressed"), "false", "aria-pressed=false");
eq(btn2._label.textContent, "Full Page", "normal label");
ok(String(btn2.getAttribute("title")).indexOf("Esc") === -1, "normal tooltip");
// Toggling off while open clears everything.
active = api.syncFullPageDom({ on: false, tasksViewOpen: true,
  tasksView: tv, shell: shell, btn: btn });
eq(active, false, "off");
ok(!tv.classList.contains("is-fullpage"), "view class cleared");
ok(!shell.classList.contains("tasks-board-fullpage"), "shell class cleared");
eq(btn.getAttribute("aria-pressed"), "false", "pressed cleared");
eq(btn._label.textContent, "Full Page", "label restored");
// Missing elements degrade without throwing.
eq(api.syncFullPageDom({ on: true, tasksViewOpen: true }), true, "no-ops on stubs");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_dom_sync.js"), [])

    def test_view_switch_reconciliation_keeps_pref(self):
        body = """
const mem = new Map();
const storage = makeStorage(mem);
api.saveFullPagePref(true, storage);
const tv = makeEl("section"); tv.classList.add("open");
const shell = makeEl("div");
const btn = makeFullPageBtn();
function reconcile(tasksOpen) {
  const pref = api.loadFullPagePref(storage);
  return api.syncFullPageDom({ on: pref, tasksViewOpen: tasksOpen,
    tasksView: tv, shell: shell, btn: btn });
}
eq(reconcile(true), true, "full page on load with pref on");
// switchView away from Tasks (e.g. to Threads): chrome drops, pref stays.
eq(reconcile(false), false, "chrome dropped when leaving Tasks");
ok(!shell.classList.contains("tasks-board-fullpage"), "shell class removed");
ok(!tv.classList.contains("is-fullpage"), "view class removed");
eq(mem.get("wolfeden_beads_fullpage_v1"), "1", "pref survived the view switch");
// Return to Tasks: re-applied automatically.
eq(reconcile(true), true, "re-applied on return");
ok(shell.classList.contains("tasks-board-fullpage"), "shell class restored");
eq(btn._label.textContent, "Exit Full Page", "label restored");
// Toggling off persists "0" and stays off across switches.
api.saveFullPagePref(false, storage);
eq(reconcile(true), false, "off stays off");
eq(reconcile(false), false, "still off after switching");
eq(mem.get("wolfeden_beads_fullpage_v1"), "0", "off persisted");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_view_switch.js"), [])

    def test_escape_reducer_truth_table(self):
        body = """
const base = { tasksViewOpen: true, fullPageActive: true };
eq(api.shouldExitFullPageOnEscape(base), true, "exits when nothing blocks");
eq(api.shouldExitFullPageOnEscape({ tasksViewOpen: false, fullPageActive: true }),
   false, "Tasks closed");
eq(api.shouldExitFullPageOnEscape({ tasksViewOpen: true, fullPageActive: false }),
   false, "pref off");
eq(api.shouldExitFullPageOnEscape(Object.assign({}, base, { consumedByUi: true })),
   false, "a modal/menu consumed the keypress");
eq(api.shouldExitFullPageOnEscape(Object.assign({}, base, { blockingOverlayOpen: true })),
   false, "an open dialog/popover/drawer blocks");
eq(api.shouldExitFullPageOnEscape(Object.assign({}, base, { focusedInputNeedsEscape: true })),
   false, "a focused text input wants Esc first");
eq(api.shouldExitFullPageOnEscape({}), false, "empty flags default to stay");
// The handler combines hadOpenUi || wasBeadShow into consumedByUi.
eq(api.shouldExitFullPageOnEscape(Object.assign({}, base, { consumedByUi: true })),
   false, "bead-show back-navigation consumed it");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_escape_reducer.js"), [])

    def test_escape_flow_end_to_end(self):
        body = """
const mem = new Map();
const storage = makeStorage(mem);
api.saveFullPagePref(true, storage);
const tv = makeEl("section"); tv.classList.add("open");
const shell = makeEl("div");
const btn = makeFullPageBtn();
api.syncFullPageDom({ on: api.loadFullPagePref(storage), tasksViewOpen: true,
  tasksView: tv, shell: shell, btn: btn });
// Clear keypress: the reducer says exit, the wiring persists + syncs.
const shouldExit = api.shouldExitFullPageOnEscape({
  tasksViewOpen: true, fullPageActive: true, consumedByUi: false,
  blockingOverlayOpen: false, focusedInputNeedsEscape: false });
eq(shouldExit, true, "exit decided");
if (shouldExit) {
  api.saveFullPagePref(false, storage);
  api.syncFullPageDom({ on: api.loadFullPagePref(storage), tasksViewOpen: true,
    tasksView: tv, shell: shell, btn: btn });
}
eq(mem.get("wolfeden_beads_fullpage_v1"), "0", "exit persisted");
ok(!shell.classList.contains("tasks-board-fullpage"), "shell cleared on exit");
ok(!tv.classList.contains("is-fullpage"), "view class cleared on exit");
eq(btn._label.textContent, "Full Page", "button back to normal");
// Blocked keypress: everything stays as it was.
api.saveFullPagePref(true, storage);
api.syncFullPageDom({ on: true, tasksViewOpen: true,
  tasksView: tv, shell: shell, btn: btn });
const blocked = api.shouldExitFullPageOnEscape({
  tasksViewOpen: true, fullPageActive: true, consumedByUi: false,
  blockingOverlayOpen: true, focusedInputNeedsEscape: false });
eq(blocked, false, "blocked by an open overlay");
eq(mem.get("wolfeden_beads_fullpage_v1"), "1", "pref untouched when blocked");
ok(shell.classList.contains("tasks-board-fullpage"), "still full page when blocked");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_escape_flow.js"), [])

    def test_blocking_overlay_probe_visibility(self):
        body = """
function visNode() {
  return { nodeType: 1, getAttribute: function () { return null; },
           style: {}, checkVisibility: function () { return true; } };
}
function docWith(sel, nodes) {
  return { querySelectorAll: function (s) { return s === sel ? nodes : []; } };
}
eq(api.isBlockingOverlayOpen({ querySelectorAll: function () { return []; } }),
   false, "no overlays");
eq(api.isBlockingOverlayOpen(null), false, "null doc");
eq(api.isBlockingOverlayOpen({}), false, "doc without querySelectorAll");
eq(api.isBlockingOverlayOpen(docWith(".modal-backdrop.open", [visNode()])),
   true, "an open modal blocks");
eq(api.isBlockingOverlayOpen(docWith("#beadsFilterPopover:not([hidden])", [visNode()])),
   true, "an open filter popover blocks");
const dlg = '[role="dialog"]:not([hidden])';
// Closed popovers hidden via the hidden attribute / aria-hidden / inline
// display:none (the #pulsePopover pattern) / an ancestor's display:none
// must NOT block Escape.
const ariaHidden = { nodeType: 1,
  getAttribute: function (k) { return k === "aria-hidden" ? "true" : null; },
  style: {}, checkVisibility: function () { return true; } };
eq(api.isBlockingOverlayOpen(docWith(dlg, [ariaHidden])), false,
   "aria-hidden dialog does not block");
const inlineNone = { nodeType: 1, getAttribute: function () { return null; },
  style: { display: "none" }, checkVisibility: function () { return true; } };
eq(api.isBlockingOverlayOpen(docWith(dlg, [inlineNone])), false,
   "display:none dialog does not block");
const ancestorHidden = { nodeType: 1, getAttribute: function () { return null; },
  style: {}, checkVisibility: function () { return false; } };
eq(api.isBlockingOverlayOpen(docWith(dlg, [ancestorHidden])), false,
   "ancestor-hidden dialog does not block");
eq(api.isBlockingOverlayOpen(docWith(dlg, [visNode()])), true,
   "a visible role=dialog blocks");
// isElementVisible edge cases.
eq(api.isElementVisible(null), false, "null");
eq(api.isElementVisible({ nodeType: 3 }), false, "text node");
eq(api.isElementVisible({ nodeType: 1, hidden: true,
  getAttribute: function () { return null; }, style: {} }), false,
  "hidden attribute");
eq(api.isElementVisible(visNode()), true, "plain visible node");
// getComputedStyle fallback when checkVisibility is unavailable.
const prevWin = globalThis.window;
globalThis.window = { getComputedStyle: function (el) { return el.__cs || { display: "block" }; } };
const csNone = { nodeType: 1, getAttribute: function () { return null; },
  style: {}, __cs: { display: "none" } };
const csBlock = { nodeType: 1, getAttribute: function () { return null; },
  style: {}, __cs: { display: "block" } };
eq(api.isElementVisible(csNone), false, "computed display:none");
eq(api.isElementVisible(csBlock), true, "computed display:block");
if (prevWin === undefined) { delete globalThis.window; } else { globalThis.window = prevWin; }
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_overlay_probe.js"), [])

    def test_focused_input_needs_escape(self):
        body = """
function inp(type) { return { nodeType: 1, tagName: "INPUT", type: type }; }
eq(api.focusedInputNeedsEscape(inp("text")), true, "text input");
eq(api.focusedInputNeedsEscape(inp("search")), true, "search input");
eq(api.focusedInputNeedsEscape(inp("email")), true, "email input");
eq(api.focusedInputNeedsEscape(inp("password")), true, "password input");
eq(api.focusedInputNeedsEscape(inp("number")), true, "number input");
eq(api.focusedInputNeedsEscape(inp("")), true, "typeless input defaults to text");
eq(api.focusedInputNeedsEscape(inp("button")), false, "button input");
eq(api.focusedInputNeedsEscape(inp("checkbox")), false, "checkbox");
eq(api.focusedInputNeedsEscape(inp("radio")), false, "radio");
eq(api.focusedInputNeedsEscape(inp("range")), false, "range");
eq(api.focusedInputNeedsEscape(inp("color")), false, "color input");
eq(api.focusedInputNeedsEscape({ nodeType: 1, tagName: "TEXTAREA" }), true, "textarea");
eq(api.focusedInputNeedsEscape({ nodeType: 1, tagName: "DIV", isContentEditable: true }),
   true, "contenteditable");
eq(api.focusedInputNeedsEscape({ nodeType: 1, tagName: "DIV" }), false, "plain div");
eq(api.focusedInputNeedsEscape({ nodeType: 1, tagName: "BUTTON" }), false, "button element");
eq(api.focusedInputNeedsEscape({ nodeType: 1, tagName: "SELECT" }), false, "select");
eq(api.focusedInputNeedsEscape(null), false, "null");
// INPUT without a .type property falls back to the attribute.
eq(api.focusedInputNeedsEscape({ nodeType: 1, tagName: "INPUT",
  getAttribute: function (k) { return k === "type" ? "search" : null; } }),
  true, "attribute type fallback");
"""
        self.assertEqual(_fullpage_node(body, "wp06a10_focused_input.js"), [])


if __name__ == "__main__":
    unittest.main()