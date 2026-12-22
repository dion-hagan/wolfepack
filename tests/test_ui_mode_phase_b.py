#!/usr/bin/env python3
"""Hermetic tests for Standard vs. Power User UI Mode Phase B (Bead wp-06a.22).

Verifies:
1. Static invariants in packages/wolfeden/index.html and
   packages/wolfeden/js/ui-mode.js: LF endings, UTF-8 without BOM, the Phase B
   CSS block between the Phase A end marker and ``</style>`` with its required
   selectors, Team Den Visual Inbox rules that consume the per-theme ``--td-*``
   tokens (dark+light parity from one rule set), the reordered Command sidebar
   (Tasks/Projects/Usage core + the collapsible Agent Ops group with the
   Cron -> "Schedule" rename), the Schedule view ("Schedule & Watchers" heading,
   custom -> presets -> janitor section order, the collapsed-by-default
   "Scheduled tasks" disclosure with its live count pill), the zero-DOM-deletion
   guarantee, the ``data-ui-tier="power"`` tagging (wp-06a.31: the /tasks
   layout tabs keep Timeline/Board visible in Standard and gate only By Agent
   and DAG / List, via the resolveEffectiveBeadsLayout fallback), the
   Tasks-view quick link, the ``switchView`` auto-expand wiring, the inline
   count-pill wiring, and ``node --check``.
2. Pure JS helpers in packages/wolfeden/js/ui-mode.js via Node.js (Phase B
   constants, storage round-trips, the Agent Ops open-state matrix).
3. Simulated-DOM controller lifecycle via Node.js (collapsed hydration
   defaults, toggle flip + persistence + listener idempotency, Power-mode
   auto-expand, the "Scheduled tasks" disclosure auto-expand on +New Schedule /
   preset clicks, and the quick-link hidden-label protection).

100% hermetic: installs tests._isolation sandbox and runs Node in throwaway
temp files without touching live WolfeDen state, with zero browser or network
dependencies.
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
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "ui-mode.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_MARKER_CSS_A_END = "/* --- End Standard vs. Power User UI Mode (wp-06a.21) --- */"
_MARKER_CSS_B = "/* --- Standard vs. Power User UI Mode Phase B (wp-06a.22) --- */"
_MARKER_CSS_B_END = "/* --- End Standard vs. Power User UI Mode Phase B (wp-06a.22) --- */"
# Shared with test_schedules_janitor_ui_and_perf.py / test_cron_hardening.py:
# must stay unique so both harnesses keep extracting the inline JS block.
_JS_BLOCK_MARKER = "/* --- 2. Built-in Cron Schedules & Zero-Token Watchers --- */"

# wp-06a.22 sidebar order: core views first, then the Agent Ops collapsible
# group (Performance, Schedule, Memory).
NAV_ORDER = ["tasks", "projects", "usage", "performance", "schedules", "memory"]
AGENT_OPS_GROUP = ["performance", "schedules", "memory"]

# Every element Phase B tagged as power-tier (Standard hides it, CSS only).
# wp-06a.31: beadsLayoutTabs left this list — its container stays visible in
# Standard; only the agents/dag layout-tab buttons carry data-ui-tier="power".
TAGGED_IDS = (
    "beadsFleetStrip",
    "beadsSavedViewsBar",
    "packSwitcherBar",
    "sourceFilter",
    "inboxIncludeAllToggle",
    "cockpitPackCounters",
    "cockpitBlockedPill",
    "cockpitApprovalsPill",
    "cockpitPrCiPill",
    "cockpitGuardPill",
    "cockpitOpenBeadsBtn",
)

# Zero DOM deletion: ids that existed before Phase B (or render inside the
# collapsible Schedule disclosure) must stay mounted.
PRESERVED_IDS = (
    "schedulesView",
    "schedulesList",
    "toggleNewScheduleBtn",
    "newScheduleFormCard",
    "schedulesCountPill",
    "schedSectionCustom",
    "schedSectionPresets",
    "schedSectionJanitor",
    "schedulePresetsBar",
    "schedulePresetsList",
    "janitorCard",
    "refreshSchedulesBtn",
    "saveScheduleBtn",
    "beadsFleetWhatIfBtn",
    "beadsInitiativeBar",
    "beadsToolbar",
    "beadsLayoutTabs",
    "usageTableBody",
    "cockpitZeroDropPill",
    "cockpitHealthBadge",
    "cockpitReadyCountPill",
)

# Deliberately NOT tagged power-tier in Phase B (documented exclusions):
#  - cockpitZeroDropPill: test_task_recovery_ui.py reads its inner_text, which
#    returns "" for CSS-hidden nodes.
#  - cockpitHealthBadge / cockpitReadyCountPill: same inner_text hazard.
UNTAGGED_IDS = (
    "cockpitZeroDropPill",
    "cockpitHealthBadge",
    "cockpitReadyCountPill",
)

# Required selectors inside the Phase B CSS block.
PHASE_B_CSS_SELECTORS = (
    ".command-agent-ops {",
    ".command-agent-ops-toggle {",
    ".command-agent-ops-chevron {",
    '.command-agent-ops[data-command-agent-ops-open="true"] .command-agent-ops-chevron {',
    ".command-agent-ops-body {",
    '.command-agent-ops[data-command-agent-ops-open="true"] .command-agent-ops-body {',
    'html[data-ui-mode="power"] .command-agent-ops-toggle {',
    'html[data-ui-mode="power"] .command-agent-ops-body {',
    ".sched-tasks-disclosure {",
    ".sched-tasks-toggle {",
    ".sched-tasks-chevron {",
    '.sched-tasks-disclosure[data-sched-tasks-open="true"] .sched-tasks-chevron {',
    ".sched-tasks-count {",
    ".sched-tasks-collapsible-body {",
    '.sched-tasks-disclosure[data-sched-tasks-open="true"] .sched-tasks-collapsible-body {',
    ".ui-mode-quick-link {",
    ".ui-mode-quick-link .ui-mode-quick-label {",
    ".ui-mode-quick-link-copy {",
    ".ui-mode-quick-link-action {",
    'html[data-ui-mode="power"] #tasksUiModeToggle {',
)

# Team Den Visual Inbox tokens: the --td-* variables are redefined per theme
# (dark obsidian / warm parchment light), so every rule that consumes them gets
# dark+light parity from one rule set.
TD_TOKEN_FALLBACKS = (
    "var(--td-canvas, var(--bg))",
    "var(--td-sidebar, var(--sidebar))",
    "var(--td-elev, var(--surface))",
    "var(--td-elev-2, var(--hover))",
    "var(--td-elev-2, var(--surface-2))",
    "var(--td-elev-2, var(--surface))",
)


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    assert text.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert text.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _extract_js_function(text: str, name: str) -> str:
    """Return the source of ``function <name>(...) { ... }`` from the inline JS.

    Brace-balanced extraction; only used for the small helpers in index.html
    whose bodies carry no braces inside strings or comments.
    """
    m = re.search(r"function " + re.escape(name) + r"\(", text)
    assert m, f"function {name!r} not found"
    open_brace = text.index("{", m.end())
    depth = 0
    for i in range(open_brace, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[m.start():i + 1]
    raise AssertionError(f"unbalanced braces in function {name!r}")


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available")
    with tempfile.TemporaryDirectory() as tmp:
        script_path = pathlib.Path(tmp) / "run.js"
        script_path.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip())


# Phase B simulated-DOM harness: the Phase A minimal selector engine plus
# (a) comma-aware selector lists (the auto-expand delegation uses
# "#toggleNewScheduleBtn, button[data-preset-idx]") and (b) a document object
# carrying attributes so bindOnce() works on it for the delegated listener.
_DOM_HARNESS_B = r"""
function makeClassList(el) {
  const set = new Set();
  return {
    add() { for (const c of arguments) if (c) set.add(c); },
    remove() { for (const c of arguments) set.delete(c); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    },
    _set: set,
  };
}

function matchSimple(el, sel) {
  if (!el || !sel) return false;
  let rest = String(sel).trim();
  if (!rest) return false;
  // Leading tag name ("button[data-preset-idx]"): the Phase A engine only
  // supported a trailing bare tag, so tag-first selectors never matched.
  const tm = rest.match(/^[A-Za-z][A-Za-z0-9]*/);
  if (tm) {
    if (el.tagName !== tm[0].toUpperCase()) return false;
    rest = rest.slice(tm[0].length);
    if (!rest) return true;
  }
  let m = rest.match(/^#([A-Za-z0-9_-]+)/);
  if (m) {
    if (el.id !== m[1]) return false;
    rest = rest.slice(m[0].length);
  }
  while (true) {
    const cm = rest.match(/^\.([A-Za-z0-9_-]+)/);
    if (!cm) break;
    if (!el.classList.contains(cm[1])) return false;
    rest = rest.slice(cm[0].length);
  }
  while (true) {
    const am = rest.match(/^\[([A-Za-z0-9_-]+)(?:="([^"]*)")?\]/);
    if (!am) break;
    const got = el.getAttribute(am[1]);
    if (am[2] === undefined) {
      if (got === null) return false;
    } else if (got !== am[2]) {
      return false;
    }
    rest = rest.slice(am[0].length);
  }
  if (rest.length) {
    if (!/^[A-Za-z][A-Za-z0-9]*$/.test(rest)) return false;
    if (el.tagName !== rest.toUpperCase()) return false;
  }
  return true;
}

function matchSingleDescendant(el, sel) {
  if (!el || !sel) return false;
  const parts = String(sel).trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return false;
  if (!matchSimple(el, parts[parts.length - 1])) return false;
  let cur = el.parentNode;
  for (let i = parts.length - 2; i >= 0; i -= 1) {
    let found = false;
    while (cur) {
      if (cur.nodeType === 1 && matchSimple(cur, parts[i])) { found = true; break; }
      cur = cur.parentNode;
    }
    if (!found) return false;
    cur = cur.parentNode;
  }
  return true;
}

// Comma-aware: "a, b" matches when ANY comma-separated selector matches.
function matches(el, sel) {
  if (!el || !sel) return false;
  return String(sel).split(",").some((part) => matchSingleDescendant(el, part));
}

function queryAll(root, sel) {
  const out = [];
  (function walk(node) {
    for (const c of node.children || []) {
      if (c.nodeType === 1 && matches(c, sel)) out.push(c);
      walk(c);
    }
  })(root);
  return out;
}

function makeEl(tag, id) {
  const el = {
    nodeType: 1,
    tagName: String(tag || "DIV").toUpperCase(),
    id: id || "",
    attrs: Object.create(null),
    style: {},
    children: [],
    parentNode: null,
    listeners: Object.create(null),
    _text: "",
    get className() { return Array.from(this.classList._set).join(" "); },
    set className(val) {
      this.classList._set.clear();
      String(val || "").split(/\s+/).filter(Boolean).forEach(c => this.classList._set.add(c));
    },
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this._text + this.children.map(c => c.textContent).join("");
    },
    set textContent(v) { this._text = String(v == null ? "" : v); this.children = []; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(child) {
      if (!child) return child;
      if (child.parentNode && child.parentNode.children) {
        const i = child.parentNode.children.indexOf(child);
        if (i !== -1) child.parentNode.children.splice(i, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) { this.children.splice(idx, 1); child.parentNode = null; }
      return child;
    },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    dispatch(type, ev) {
      const base = Object.assign({ type: type, target: this, _stopped: false,
        stopPropagation() { this._stopped = true; },
        preventDefault() { this._prevented = true; } }, ev || {});
      let cur = this;
      while (cur) {
        for (const fn of (cur.listeners && cur.listeners[type] ? cur.listeners[type] : [])) fn(base);
        if (base._stopped) break;
        cur = cur.parentNode;
      }
      return base;
    },
    click() { return this.dispatch("click"); },
    closest(sel) {
      let cur = this;
      while (cur) { if (cur.nodeType === 1 && matches(cur, sel)) return cur; cur = cur.parentNode; }
      return null;
    },
    querySelector(sel) { return queryAll(this, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(this, sel); },
  };
  el.classList = makeClassList(el);
  return el;
}

// Document + window + storage simulation shaped like the real command sidebar
// and Schedule view markup (wp-06a.22).
function buildSim() {
  const storeMap = new Map();
  const fakeStorage = {
    getItem(k) { return storeMap.has(k) ? storeMap.get(k) : null; },
    setItem(k, v) { storeMap.set(k, String(v)); },
    removeItem(k) { storeMap.delete(k); },
  };
  const idMap = new Map();
  const docEvents = [];
  const doc = {
    nodeType: 9,
    listeners: Object.create(null),
    children: [],
    attrs: Object.create(null),
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    getElementById(id) { return idMap.get(id) || null; },
    createElement(tag) { return makeEl(tag); },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    dispatchEvent(ev) { docEvents.push(ev); return true; },
    querySelector(sel) { return queryAll(this, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(this, sel); },
  };
  const htmlEl = makeEl("HTML");
  const bodyEl = makeEl("BODY");
  doc.documentElement = htmlEl;
  doc.body = bodyEl;
  doc.children = [htmlEl, bodyEl];
  bodyEl.parentNode = doc;
  const fakeWin = {
    localStorage: fakeStorage,
    addEventListener() {},
    CustomEvent: function CustomEvent(type, opts) { this.type = type; this.detail = opts && opts.detail; },
  };
  function reg(el) { if (el.id) idMap.set(el.id, el); return el; }
  function build() {
    // --- Agent Ops command-nav group ---------------------------------------
    const wrap = reg(makeEl("DIV", "commandAgentOpsWrap"));
    wrap.className = "command-agent-ops";
    wrap.setAttribute("data-command-agent-ops-open", "false");
    const toggle = reg(makeEl("BUTTON", "commandAgentOpsToggle"));
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-controls", "commandAgentOpsBody");
    const opsBody = reg(makeEl("DIV", "commandAgentOpsBody"));
    wrap.appendChild(toggle);
    wrap.appendChild(opsBody);
    bodyEl.appendChild(wrap);
    for (const view of ["performance", "schedules", "memory"]) {
      const item = makeEl("BUTTON");
      item.setAttribute("data-view", view);
      item.setAttribute("data-command-view", view);
      opsBody.appendChild(item);
    }
    // --- Schedule view "Scheduled tasks" disclosure -------------------------
    const schedWrap = reg(makeEl("DIV", "schedTasksDisclosure"));
    schedWrap.className = "sched-tasks-disclosure";
    schedWrap.setAttribute("data-sched-tasks-open", "false");
    const schedToggle = reg(makeEl("BUTTON", "schedTasksCollapsibleToggle"));
    schedToggle.setAttribute("aria-expanded", "false");
    schedToggle.setAttribute("aria-controls", "schedTasksCollapsibleBody");
    const schedBody = reg(makeEl("DIV", "schedTasksCollapsibleBody"));
    const schedList = reg(makeEl("DIV", "schedulesList"));
    schedBody.appendChild(schedList);
    schedWrap.appendChild(schedToggle);
    schedWrap.appendChild(schedBody);
    bodyEl.appendChild(schedWrap);
    // --- Schedule creation triggers (auto-expand) ---------------------------
    const formCard = reg(makeEl("DIV", "newScheduleFormCard"));
    formCard.style.display = "none";
    bodyEl.appendChild(formCard);
    const newBtn = reg(makeEl("BUTTON", "toggleNewScheduleBtn"));
    bodyEl.appendChild(newBtn);
    const presetBtn = makeEl("BUTTON");
    presetBtn.setAttribute("data-preset-idx", "0");
    bodyEl.appendChild(presetBtn);
    // --- Tasks-view quick link (hidden-label protection) --------------------
    const quick = reg(makeEl("BUTTON", "tasksUiModeToggle"));
    quick.setAttribute("data-ui-mode-quick-toggle", "");
    const copySpan = makeEl("SPAN");
    copySpan.className = "ui-mode-quick-link-copy";
    copySpan.textContent = "Power controls hidden in Standard mode";
    const actionSpan = makeEl("SPAN");
    actionSpan.className = "ui-mode-quick-link-action";
    actionSpan.textContent = "Show Power Tools";
    const labelSpan = makeEl("SPAN");
    labelSpan.className = "ui-mode-quick-label";
    labelSpan.setAttribute("aria-hidden", "true");
    labelSpan.textContent = "Standard";
    quick.appendChild(copySpan);
    quick.appendChild(actionSpan);
    quick.appendChild(labelSpan);
    bodyEl.appendChild(quick);
    return {
      wrap, toggle, opsBody, schedWrap, schedToggle, schedBody, schedList,
      formCard, newBtn, presetBtn, quick, copySpan, actionSpan, labelSpan,
    };
  }
  return { doc, htmlEl, bodyEl, fakeStorage, fakeWin, docEvents, reg, build, storeMap };
}
"""


class TestUiModePhaseBStatic(unittest.TestCase):
    """Static invariants for index.html and ui-mode.js."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def test_files_exist_and_use_lf_endings_without_bom(self) -> None:
        self.assertTrue(MODULE_JS.is_file(), "packages/wolfeden/js/ui-mode.js must exist")
        self.assertTrue(INDEX_HTML.is_file())
        self.assertNotIn(b"\r\n", self.js_bytes, "ui-mode.js must use LF endings")
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")
        self.assertFalse(self.js_bytes.startswith(b"\xef\xbb\xbf"), "ui-mode.js must not have a BOM")
        self.assertFalse(self.html_bytes.startswith(b"\xef\xbb\xbf"), "index.html must not have a BOM")

    def test_css_block_markers_ordering(self) -> None:
        # Phase B CSS sits after the Phase A block and before </style>.
        self.assertEqual(self.html.count(_MARKER_CSS_B), 1)
        self.assertEqual(self.html.count(_MARKER_CSS_B_END), 1)
        self.assertLess(self.html.index(_MARKER_CSS_A_END), self.html.index(_MARKER_CSS_B))
        self.assertLess(self.html.index(_MARKER_CSS_B), self.html.index(_MARKER_CSS_B_END))
        self.assertLess(self.html.index(_MARKER_CSS_B_END), self.html.index("</style>"))

    def test_css_block_selectors_present(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS_B, _MARKER_CSS_B_END)
        for sel in PHASE_B_CSS_SELECTORS:
            self.assertIn(sel, block, f"Phase B CSS must define {sel!r}")

    def test_team_den_inbox_rules_are_token_scoped_for_theme_parity(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS_B, _MARKER_CSS_B_END)
        for token in TD_TOKEN_FALLBACKS:
            self.assertIn(token, block, f"Team Den inbox rules must consume {token!r}")
        # Every rule touching an .inbox-* surface is scoped to the Team Den
        # layout AND consumes a --td-* token, so dark and light themes get
        # matching tonal elevation from the one rule set.
        inbox_rules = 0
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block):
            if ".inbox-" not in selector:
                continue
            inbox_rules += 1
            self.assertIn(
                'html[data-layout="team-den"]',
                selector,
                f"inbox rule must be Team Den-scoped: {selector.strip()!r}",
            )
            self.assertIn(
                "var(--td-",
                body,
                f"inbox rule must consume a --td-* token: {selector.strip()!r}",
            )
        self.assertGreaterEqual(inbox_rules, 7, "expected the full Visual Inbox elevation rule set")

    def test_command_sidebar_nav_order_and_agent_ops_group(self) -> None:
        nav_match = re.search(r'<nav[^>]*id="commandSidebar"[^>]*>(.*?)</nav>', self.html, re.S)
        self.assertIsNotNone(nav_match, "Missing #commandSidebar")
        nav = nav_match.group(1)
        nav_views = re.findall(r'data-command-view="([^"]+)"', nav)
        self.assertEqual(nav_views, NAV_ORDER)
        # The Agent Ops group wraps exactly the last three items.
        wrap_idx = nav.index('id="commandAgentOpsWrap"')
        toggle_idx = nav.index('id="commandAgentOpsToggle"')
        body_idx = nav.index('id="commandAgentOpsBody"')
        perf_idx = nav.index('data-command-view="performance"')
        sched_idx = nav.index('data-command-view="schedules"')
        mem_idx = nav.index('data-command-view="memory"')
        usage_idx = nav.index('data-command-view="usage"')
        self.assertLess(usage_idx, wrap_idx)
        self.assertLess(wrap_idx, toggle_idx)
        self.assertLess(toggle_idx, body_idx)
        self.assertLess(body_idx, perf_idx)
        self.assertLess(perf_idx, sched_idx)
        self.assertLess(sched_idx, mem_idx)
        # Collapsed-by-default markup state.
        self.assertIn('id="commandAgentOpsWrap" data-command-agent-ops-open="false"', nav)
        self.assertIn('id="commandAgentOpsToggle" type="button" aria-expanded="false"', nav)
        self.assertIn('aria-controls="commandAgentOpsBody"', nav)
        self.assertIn('<span class="command-agent-ops-label">Agent Ops</span>', nav)
        # Cron -> Schedule rename inside the nav.
        self.assertIn('<span class="command-nav-label">Schedule</span>', nav)
        self.assertIn('<span class="command-nav-sub">Schedules, watchers &amp; Janitor</span>', nav)
        self.assertNotIn(">Cron<", nav, "the nav label must no longer read 'Cron'")

    def test_schedules_view_rename_sections_and_disclosure(self) -> None:
        view_match = re.search(r'<section[^>]*id="schedulesView"[^>]*>(.*?)</section>', self.html, re.S)
        self.assertIsNotNone(view_match, "Missing #schedulesView")
        view = view_match.group(1)
        # Breadcrumb + heading renamed from Cron to Schedule.
        self.assertIn('<span class="command-breadcrumb-current">Schedule</span>', view)
        self.assertIn("<h2>Schedule &amp; Watchers</h2>", view)
        self.assertNotIn(">Cron</span>", view)
        # Section order: custom -> presets -> janitor.
        cus_idx = view.index('id="schedSectionCustom"')
        pre_idx = view.index('id="schedSectionPresets"')
        jan_idx = view.index('id="schedSectionJanitor"')
        self.assertLess(cus_idx, pre_idx)
        self.assertLess(pre_idx, jan_idx)
        # The custom form card sits above the collapsible list.
        form_idx = view.index('id="newScheduleFormCard"')
        wrap_idx = view.index('id="schedTasksDisclosure"')
        self.assertLess(form_idx, wrap_idx)
        # Disclosure markup: collapsed default + count pill inside the toggle.
        self.assertIn('id="schedTasksDisclosure" data-sched-tasks-open="false"', view)
        self.assertIn('id="schedTasksCollapsibleToggle" type="button" aria-expanded="false"', view)
        self.assertIn('aria-controls="schedTasksCollapsibleBody"', view)
        self.assertIn('<span class="sched-tasks-label">Scheduled tasks</span>', view)
        toggle_idx = view.index('id="schedTasksCollapsibleToggle"')
        pill_idx = view.index('id="schedTasksCountPill"')
        body_idx = view.index('id="schedTasksCollapsibleBody"')
        list_idx = view.index('id="schedulesList"')
        self.assertLess(toggle_idx, pill_idx)
        self.assertLess(pill_idx, body_idx, "count pill must live inside the toggle button")
        self.assertLess(body_idx, list_idx, "#schedulesList must live inside the collapsible body")

    def test_zero_dom_deletion(self) -> None:
        for element_id in PRESERVED_IDS:
            self.assertIn(f'id="{element_id}"', self.html, f"#{element_id} must stay mounted")
        for view in NAV_ORDER:
            self.assertIn(f'data-view="{view}"', self.html)
        self.assertEqual(self.html.count(_JS_BLOCK_MARKER), 1, "inline JS block marker must stay unique")
        # Copy rendered from inline JS keeps its original anchors.
        self.assertIn("No schedules yet", self.html)
        self.assertIn('id="schedJanitorCrosslink"', self.html)
        self.assertIn('id="emptyNewScheduleBtn"', self.html)
        self.assertIn('class="model-table-wrap"', self.html)

    def test_power_tier_tagging_and_documented_exclusions(self) -> None:
        for element_id in TAGGED_IDS:
            tag = re.search(r'<[^>]*\bid="' + re.escape(element_id) + r'"[^>]*>', self.html)
            self.assertIsNotNone(tag, f"no tag with id={element_id}")
            self.assertIn(
                'data-ui-tier="power"',
                tag.group(0),
                f"#{element_id} must carry data-ui-tier=power",
            )
        # wp-06a.31: the layout-tab container stays visible in Standard mode —
        # only the By Agent and DAG / List tabs are power-tier.
        tabs_tag = re.search(r'<[^>]*\bid="beadsLayoutTabs"[^>]*>', self.html)
        self.assertIsNotNone(tabs_tag, "no tag with id=beadsLayoutTabs")
        self.assertNotIn(
            "data-ui-tier",
            tabs_tag.group(0),
            "#beadsLayoutTabs container must stay visible in Standard (wp-06a.31)",
        )
        for layout_name in ("timeline", "board"):
            btn_tag = re.search(r'<[^>]*data-beads-layout="' + re.escape(layout_name) + r'"[^>]*>', self.html)
            self.assertIsNotNone(btn_tag, f"no layout tab for {layout_name}")
            self.assertNotIn(
                "data-ui-tier",
                btn_tag.group(0),
                f"the {layout_name} layout tab must stay visible in Standard (wp-06a.31)",
            )
        for layout_name in ("agents", "dag"):
            btn_tag = re.search(r'<[^>]*data-beads-layout="' + re.escape(layout_name) + r'"[^>]*>', self.html)
            self.assertIsNotNone(btn_tag, f"no layout tab for {layout_name}")
            self.assertIn(
                'data-ui-tier="power"',
                btn_tag.group(0),
                f"the {layout_name} layout tab must be power-tier (wp-06a.31)",
            )
        wrap_tag = re.search(r'<[^>]*class="[^"]*model-table-wrap[^"]*"[^>]*>', self.html)
        self.assertIsNotNone(wrap_tag, "no .model-table-wrap element")
        self.assertIn('data-ui-tier="power"', wrap_tag.group(0))
        for element_id in UNTAGGED_IDS:
            tag = re.search(r'<[^>]*\bid="' + re.escape(element_id) + r'"[^>]*>', self.html)
            self.assertIsNotNone(tag, f"no tag with id={element_id}")
            self.assertNotIn(
                "data-ui-tier",
                tag.group(0),
                f"#{element_id} must stay visible in Standard (inner_text hazard)",
            )

    def test_beads_layout_standard_fallback_wiring(self) -> None:
        # wp-06a.31: resolveEffectiveBeadsLayout() is the single gate between
        # the saved layout preference and what Standard mode renders, and the
        # wolfeden:ui-mode-changed listener re-syncs the tabs and the open
        # Tasks view when the UI mode flips.
        self.assertIn("function resolveEffectiveBeadsLayout(layout) {", self.html)
        sync_src = _extract_js_function(self.html, "syncLayoutTabsUi")
        self.assertIn("resolveEffectiveBeadsLayout(cockpit.layout)", sync_src)
        self.assertNotIn("cockpit.layout =", sync_src)
        render_src = _extract_js_function(self.html, "renderUnifiedBeadsCockpit")
        self.assertIn("resolveEffectiveBeadsLayout(cockpit.layout)", render_src)
        self.assertNotIn("cockpit.layout =", render_src)
        # The listener registration sits behind a guarded addEventListener so
        # Node harnesses without a document never touch it.
        guard = 'if (typeof document !== "undefined" && typeof document.addEventListener === "function")'
        self.assertEqual(self.html.count(guard), 1)
        marker = 'document.addEventListener("wolfeden:ui-mode-changed"'
        self.assertEqual(self.html.count(marker), 1)
        listener_src = self.html[self.html.index(guard):self.html.index(guard) + 360]
        self.assertIn(marker, listener_src)
        self.assertIn("syncLayoutTabsUi();", listener_src)
        self.assertIn('el.tasksView && el.tasksView.classList.contains("open")', listener_src)
        self.assertIn("renderUnifiedBeadsCockpit();", listener_src)
        # Behaviour matrix: Standard (and any non-power / absent mode) falls
        # the power-tier layouts back to Timeline; Power keeps all four.
        fn_src = _extract_js_function(self.html, "resolveEffectiveBeadsLayout")
        script = f"""
const FN_SRC = {json.dumps(fn_src)};

function resolveFor(modeAttr) {{
  // Direct eval: the extracted helper sees this local `document` binding.
  const document = (modeAttr === null)
    ? undefined
    : {{ documentElement: {{ getAttribute: (k) => (k === "data-ui-mode" ? modeAttr : null) }} }};
  const fn = eval("(" + FN_SRC + ")");
  return {{
    timeline: fn("timeline"),
    board: fn("board"),
    agents: fn("agents"),
    dag: fn("dag"),
  }};
}}

const out = {{}};
for (const m of ["standard", "power", "advanced"]) out[m] = resolveFor(m);
out["absent"] = resolveFor(null);
console.log(JSON.stringify(out));
"""
        res = _run_node(script)
        standard = {"timeline": "timeline", "board": "board", "agents": "timeline", "dag": "timeline"}
        power = {"timeline": "timeline", "board": "board", "agents": "agents", "dag": "dag"}
        self.assertEqual(res["standard"], standard)
        self.assertEqual(res["absent"], standard, "a missing data-ui-mode attribute defaults to Standard")
        self.assertEqual(res["advanced"], standard, "any non-power UI mode behaves as Standard")
        self.assertEqual(res["power"], power, "Power mode must preserve all four layouts")

    def test_tasks_quick_link_markup_and_css(self) -> None:
        quick_tag = re.search(r'<[^>]*\bid="tasksUiModeToggle"[^>]*>', self.html)
        self.assertIsNotNone(quick_tag, "no #tasksUiModeToggle quick link")
        self.assertIn("data-ui-mode-quick-toggle", quick_tag.group(0))
        self.assertIn('aria-pressed="false"', quick_tag.group(0))
        self.assertIn("Power controls hidden in Standard mode", self.html)
        self.assertIn("Show Power Tools", self.html)
        self.assertIn('<span class="ui-mode-quick-label" aria-hidden="true">Standard</span>', self.html)
        # Phase A's two quick toggles plus the Phase B quick link.
        self.assertEqual(self.html.count("data-ui-mode-quick-toggle"), 3)
        block = _extract_block(self.html, _MARKER_CSS_B, _MARKER_CSS_B_END)
        self.assertIn(".ui-mode-quick-link .ui-mode-quick-label {\n  display: none;\n}", block)
        self.assertIn('html[data-ui-mode="power"] #tasksUiModeToggle {', block)

    def test_switch_view_auto_expand_wiring(self) -> None:
        self.assertIn("window.WolfeDenUiMode.AGENT_OPS_VIEWS.indexOf(resolvedView) !== -1", self.html)
        self.assertIn("window.WolfeDenUiMode.setCommandAgentOpsOpen(true);", self.html)
        # The wiring guards every browser-only access so Node harnesses that
        # stub switchView never touch window.
        self.assertIn('if (typeof window !== "undefined" && window.WolfeDenUiMode', self.html)

    def test_inline_sched_pill_and_copy_wiring(self) -> None:
        self.assertIn('const schedTasksCountPill = document.getElementById("schedTasksCountPill");', self.html)
        self.assertIn("schedTasksCountPill.textContent = String(customSchedules.length);", self.html)
        self.assertIn('schedTasksCountPill.style.display = customSchedules.length > 0 ? "inline-flex" : "none";', self.html)
        # Reordered copy: the janitor crosslink and empty state point DOWN now.
        self.assertIn("Safe Janitor)</strong> below.", self.html)
        self.assertIn("Jump to Safe Janitor &darr;", self.html)
        self.assertIn("Pick a Quick Preset below", self.html)

    def test_ui_mode_module_phase_b_api(self) -> None:
        self.assertIn('const AGENT_OPS_KEY = "wolfeden_cmd_agent_ops_open";', self.js)
        self.assertIn('const SCHED_TASKS_KEY = "wolfeden_sched_tasks_open";', self.js)
        self.assertIn(
            'const AGENT_OPS_VIEWS = Object.freeze(["performance", "schedules", "memory"]);',
            self.js,
        )
        self.assertIn(
            'const SCHED_AUTO_OPEN_SELECTOR = "#toggleNewScheduleBtn, button[data-preset-idx]";',
            self.js,
        )
        for fn in (
            "readCommandAgentOpsOpen",
            "setCommandAgentOpsOpen",
            "syncCommandAgentOpsUI",
            "readSchedTasksOpen",
            "setSchedTasksOpen",
            "syncSchedTasksUI",
        ):
            self.assertIn(f"function {fn}(", self.js, f"{fn} must be defined in ui-mode.js")
        # setUiMode re-syncs the group; initUiMode hydrates both disclosures.
        self.assertIn("syncCommandAgentOpsUI(d, store);", self.js)
        self.assertIn("syncCommandAgentOpsUI(d, storage);", self.js)
        self.assertIn("syncSchedTasksUI(d, storage);", self.js)
        for key in (
            "AGENT_OPS_KEY",
            "AGENT_OPS_VIEWS",
            "SCHED_TASKS_KEY",
            "isAgentOpsViewOpen",
            "readCommandAgentOpsOpen",
            "setCommandAgentOpsOpen",
            "syncCommandAgentOpsUI",
            "readSchedTasksOpen",
            "setSchedTasksOpen",
            "syncSchedTasksUI",
        ):
            self.assertRegex(
                self.js,
                re.escape(key) + r":\s+" + re.escape(key) + r",",
                f"{key} must be exported from ui-mode.js",
            )

    def test_node_syntax_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available")
        proc = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")


class TestUiModePhaseBPureHelpers(unittest.TestCase):
    """Pure JS helper unit tests via Node.js."""

    def test_constants_storage_roundtrip_and_open_matrix(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});

const storeMap = new Map();
const fakeStorage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

// Agent Ops storage round-trip: "1"/"0" wire format.
api.setCommandAgentOpsOpen(true, null, fakeStorage);
const opsRawOpen = fakeStorage.getItem(api.AGENT_OPS_KEY);
const opsReadOpen = api.readCommandAgentOpsOpen(fakeStorage);
api.setCommandAgentOpsOpen(false, null, fakeStorage);
const opsRawClosed = fakeStorage.getItem(api.AGENT_OPS_KEY);
const opsReadClosed = api.readCommandAgentOpsOpen(fakeStorage);

// Scheduled tasks storage round-trip: "true"/"false" wire format.
api.setSchedTasksOpen(true, null, fakeStorage);
const schedRawOpen = fakeStorage.getItem(api.SCHED_TASKS_KEY);
const schedReadOpen = api.readSchedTasksOpen(fakeStorage);
api.setSchedTasksOpen(false, null, fakeStorage);
const schedRawClosed = fakeStorage.getItem(api.SCHED_TASKS_KEY);
const schedReadClosed = api.readSchedTasksOpen(fakeStorage);

// No storage at all -> safe defaults.
const opsNullStorage = api.readCommandAgentOpsOpen(null);
const schedNullStorage = api.readSchedTasksOpen(null);

// isAgentOpsViewOpen matrix.
function mkDoc(mode) {{
  return {{ documentElement: {{ getAttribute: (k) => (k === "data-ui-mode" ? mode : null) }} }};
}}
fakeStorage.setItem(api.AGENT_OPS_KEY, "0");
const powerIgnoresStorage = api.isAgentOpsViewOpen(mkDoc("power"), fakeStorage);
const standardWithSavedOpen = api.isAgentOpsViewOpen(mkDoc("standard"), fakeStorage);
fakeStorage.setItem(api.AGENT_OPS_KEY, "1");
const standardWithOpen = api.isAgentOpsViewOpen(mkDoc("standard"), fakeStorage);
fakeStorage.removeItem ? fakeStorage.removeItem(api.AGENT_OPS_KEY) : storeMap.delete(api.AGENT_OPS_KEY);
const standardFresh = api.isAgentOpsViewOpen(mkDoc("standard"), fakeStorage);

console.log(JSON.stringify({{
  opsKey: api.AGENT_OPS_KEY,
  schedKey: api.SCHED_TASKS_KEY,
  views: api.AGENT_OPS_VIEWS,
  viewsFrozen: Object.isFrozen(api.AGENT_OPS_VIEWS),
  opsRawOpen, opsReadOpen, opsRawClosed, opsReadClosed,
  schedRawOpen, schedReadOpen, schedRawClosed, schedReadClosed,
  opsNullStorage, schedNullStorage,
  powerIgnoresStorage, standardWithSavedOpen, standardWithOpen, standardFresh,
  hasSetOps: typeof api.setCommandAgentOpsOpen,
  hasSyncOps: typeof api.syncCommandAgentOpsUI,
  hasReadOps: typeof api.readCommandAgentOpsOpen,
  hasSetSched: typeof api.setSchedTasksOpen,
  hasSyncSched: typeof api.syncSchedTasksUI,
  hasReadSched: typeof api.readSchedTasksOpen,
  hasIsOpen: typeof api.isAgentOpsViewOpen,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["opsKey"], "wolfeden_cmd_agent_ops_open")
        self.assertEqual(res["schedKey"], "wolfeden_sched_tasks_open")
        self.assertEqual(res["views"], AGENT_OPS_GROUP)
        self.assertTrue(res["viewsFrozen"])

        self.assertEqual(res["opsRawOpen"], "1")
        self.assertTrue(res["opsReadOpen"])
        self.assertEqual(res["opsRawClosed"], "0")
        self.assertFalse(res["opsReadClosed"])
        self.assertEqual(res["schedRawOpen"], "true")
        self.assertTrue(res["schedReadOpen"])
        self.assertEqual(res["schedRawClosed"], "false")
        self.assertFalse(res["schedReadClosed"])
        self.assertFalse(res["opsNullStorage"])
        self.assertFalse(res["schedNullStorage"])

        self.assertTrue(res["powerIgnoresStorage"], "Power mode must expand the group regardless of storage")
        self.assertFalse(res["standardWithSavedOpen"], "storage '0' must keep the group collapsed in Standard")
        self.assertTrue(res["standardWithOpen"], "storage '1' must keep the group open in Standard")
        self.assertFalse(res["standardFresh"], "a fresh Standard profile starts collapsed")

        for key in (
            "hasSetOps",
            "hasSyncOps",
            "hasReadOps",
            "hasSetSched",
            "hasSyncSched",
            "hasReadSched",
            "hasIsOpen",
        ):
            self.assertEqual(res[key], "function", f"{key} must be exported")


class TestUiModePhaseBDomController(unittest.TestCase):
    """Simulated-DOM controller lifecycle tests via Node.js."""

    def test_agent_ops_group_hydration_toggle_and_power_autoexpand(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
{_DOM_HARNESS_B}

const api = require({mod_path});
const sim = buildSim();
const els = sim.build();

function state() {{
  return {{
    wrap: els.wrap.getAttribute("data-command-agent-ops-open"),
    toggle: els.toggle.getAttribute("aria-expanded"),
    stored: sim.fakeStorage.getItem(api.AGENT_OPS_KEY),
  }};
}}

// Fresh Standard profile hydrates collapsed and does not write storage.
const initRes = api.initUiMode(sim.doc, sim.fakeWin);
const afterInit = state();

// Toggle click flips the group, persists "1", and syncs aria-expanded.
els.toggle.click();
const afterOpen = state();

// A second initUiMode must not double-bind the toggle listener: one click
// still flips exactly once (a double handler would flip back to closed).
api.initUiMode(sim.doc, sim.fakeWin);
els.toggle.click();
const afterSecondClick = state();
els.toggle.click();
const afterThirdClick = state();

// Power User mode always expands, even with the saved state at "0".
sim.fakeStorage.setItem(api.AGENT_OPS_KEY, "0");
api.setUiMode("power", sim.doc, sim.fakeStorage, sim.fakeWin);
const afterPower = state();
const modeAttr = sim.htmlEl.getAttribute("data-ui-mode");
const powerEvent = sim.docEvents.some(
  (ev) => ev && ev.type === "wolfeden:ui-mode-changed" && ev.detail && ev.detail.mode === "power"
);

// Quick-link label protection: sync writes the hidden label child, never the
// visible copy/action text.
const quickLabel = els.labelSpan.textContent;
const quickCopy = els.copySpan.textContent;
const quickAction = els.actionSpan.textContent;
const quickPressed = els.quick.getAttribute("aria-pressed");

// Back to Standard with saved "0" -> collapsed again; explicit set re-opens.
api.setUiMode("standard", sim.doc, sim.fakeStorage, sim.fakeWin);
const afterStandard = state();
api.setCommandAgentOpsOpen(true, sim.doc, sim.fakeStorage);
const afterForcedOpen = state();
api.setUiMode("standard", sim.doc, sim.fakeStorage, sim.fakeWin);
const afterResync = state();

console.log(JSON.stringify({{
  initMode: initRes && initRes.mode,
  afterInit, afterOpen, afterSecondClick, afterThirdClick,
  afterPower, modeAttr, powerEvent,
  quickLabel, quickCopy, quickAction, quickPressed,
  afterStandard, afterForcedOpen, afterResync,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["initMode"], "standard")

        self.assertEqual(res["afterInit"]["wrap"], "false")
        self.assertEqual(res["afterInit"]["toggle"], "false")
        self.assertIsNone(res["afterInit"]["stored"], "init must not write the disclosure key")

        self.assertEqual(res["afterOpen"]["wrap"], "true")
        self.assertEqual(res["afterOpen"]["toggle"], "true")
        self.assertEqual(res["afterOpen"]["stored"], "1")

        self.assertEqual(res["afterSecondClick"]["wrap"], "false")
        self.assertEqual(res["afterSecondClick"]["stored"], "0")
        self.assertEqual(res["afterThirdClick"]["wrap"], "true")
        self.assertEqual(res["afterThirdClick"]["stored"], "1")

        self.assertEqual(res["modeAttr"], "power")
        self.assertEqual(res["afterPower"]["wrap"], "true", "Power mode must expand the group")
        self.assertEqual(res["afterPower"]["toggle"], "true")
        self.assertTrue(res["powerEvent"], "setUiMode must fire wolfeden:ui-mode-changed")

        self.assertEqual(res["quickLabel"], "Power", "sync writes the hidden label child")
        self.assertEqual(res["quickCopy"], "Power controls hidden in Standard mode")
        self.assertEqual(res["quickAction"], "Show Power Tools")
        self.assertEqual(res["quickPressed"], "true")

        self.assertEqual(res["afterStandard"]["wrap"], "false", "Standard + saved '0' collapses again")
        self.assertEqual(res["afterForcedOpen"]["wrap"], "true")
        self.assertEqual(res["afterForcedOpen"]["stored"], "1")
        self.assertEqual(res["afterResync"]["wrap"], "true", "saved '1' survives a mode round-trip")

    def test_sched_disclosure_toggle_persistence_and_autoexpand(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
{_DOM_HARNESS_B}

const api = require({mod_path});
const sim = buildSim();
const els = sim.build();

function state() {{
  return {{
    wrap: els.schedWrap.getAttribute("data-sched-tasks-open"),
    toggle: els.schedToggle.getAttribute("aria-expanded"),
    stored: sim.fakeStorage.getItem(api.SCHED_TASKS_KEY),
  }};
}}

// Fresh profile hydrates collapsed in BOTH Standard and Power (the disclosure
// is orthogonal to UI mode).
api.initUiMode(sim.doc, sim.fakeWin);
const afterInit = state();

// Toggle click opens + persists; a second initUiMode must not double-bind.
els.schedToggle.click();
const afterOpen = state();
api.initUiMode(sim.doc, sim.fakeWin);
els.schedToggle.click();
const afterSecondClick = state();

// Auto-expand: "+ New Schedule" while the form card is open.
api.setSchedTasksOpen(false, sim.doc, sim.fakeStorage);
els.formCard.style.display = "flex";
els.newBtn.click();
const afterNewSchedule = state();

// The form card closed again (user cancelled): a preset click must NOT
// auto-expand the list.
api.setSchedTasksOpen(false, sim.doc, sim.fakeStorage);
els.formCard.style.display = "none";
els.presetBtn.click();
const afterPresetClosed = state();

// Preset click with the form open DOES auto-expand.
els.formCard.style.display = "flex";
els.presetBtn.click();
const afterPresetOpen = state();

// UI-mode independence: Power mode does not force the disclosure open.
api.setSchedTasksOpen(false, sim.doc, sim.fakeStorage);
api.setUiMode("power", sim.doc, sim.fakeStorage, sim.fakeWin);
const afterPower = state();
api.setUiMode("standard", sim.doc, sim.fakeStorage, sim.fakeWin);
const afterStandard = state();

console.log(JSON.stringify({{
  afterInit, afterOpen, afterSecondClick,
  afterNewSchedule, afterPresetClosed, afterPresetOpen,
  afterPower, afterStandard,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["afterInit"]["wrap"], "false")
        self.assertEqual(res["afterInit"]["toggle"], "false")
        self.assertIsNone(res["afterInit"]["stored"], "init must not write the disclosure key")

        self.assertEqual(res["afterOpen"]["wrap"], "true")
        self.assertEqual(res["afterOpen"]["stored"], "true")
        # One flip only: a double-bound handler would close it again.
        self.assertEqual(res["afterSecondClick"]["wrap"], "false")
        self.assertEqual(res["afterSecondClick"]["stored"], "false")

        self.assertEqual(res["afterNewSchedule"]["wrap"], "true", "+ New Schedule auto-expands the list")
        self.assertEqual(res["afterNewSchedule"]["stored"], "true")
        self.assertEqual(res["afterPresetClosed"]["wrap"], "false", "closed form must not auto-expand")
        self.assertEqual(res["afterPresetOpen"]["wrap"], "true", "preset click with form open auto-expands")

        self.assertEqual(res["afterPower"]["wrap"], "false", "the disclosure is orthogonal to UI mode")
        self.assertEqual(res["afterStandard"]["wrap"], "false")


if __name__ == "__main__":
    unittest.main()