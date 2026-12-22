#!/usr/bin/env python3
"""Hermetic tests for the Tasks & Beads Cockpit redesign (wp-7oh + wp-dr3).

The redesign lives in ``packages/wolfeden/index.html`` as one fenced CSS
slice (``/* Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */`` ...
``/* End ... */``) plus JS helpers, DOM controls and controller wiring inside
the single inline ``<script>`` block. Coverage:

1. ``TestTasksCockpitHygiene`` — file hygiene (UTF-8, no BOM, LF), the
   ``node --check`` syntax gate over every inline ``<script>`` block, and
   integrity of the neighbouring wp-4yc.3 fleet-capacity CSS slice markers.
2. ``TestKanbanColumnOrder`` (wp-dr3) — the standard board flow
   Ready -> In Progress -> In Review -> Blocked -> Closed (Recent), evaluated
   live in Node.js from the extracted ``BEAD_KANBAN_COLS`` literal, plus the
   bucket order and per-column sort/wiring invariants of
   ``buildKanbanColumnsElement``.
3. ``TestEarthTonePaletteAndThemes`` — the dark 3-step earth-tone depth
   tokens, the light-theme warm-stone overrides across all three theme
   anchors, and the semantic accent application (forest for Ready / progress
   / passing PRs / running chips, oxblood for Blocked, burnt orange for the
   primary CTAs and the active layout tab).
4. ``TestCardAnatomyAndPriority`` — priority sizing CSS (oxblood P0/blocked
   edge, burnt P1 edge, stepped-back opacity with hover/focus/menu-open
   restore, ``.menu-open`` stacking), the 3-zone card anatomy (2-line clamped
   14px title, epic eyebrow, hover-revealed footer with a ``(hover: none)``
   fallback), the overflow menu CSS, and live Node.js execution of
   ``beadPriorityDigit`` + ``beadCardPriorityClasses`` over the full priority
   matrix, plus ``buildBeadCard`` / ``wireBeadElementEvents`` wiring.
5. ``TestSortingEngineAndDagHeaders`` — live Node.js execution of the whole
   bead sort engine extracted verbatim (``BEAD_SORT_KEYS``,
   ``normalizeBeadSort``, ``loadBeadSortPref`` / ``saveBeadSortPref`` with a
   mock localStorage, ``compareBeads`` / ``sortCockpitBeads`` across all five
   sort keys in both directions, non-mutation, deterministic tie-breakers),
   plus the sort-pill DOM, the sortable DAG headers and the controller
   wiring that keeps them in sync.
6. ``TestFilterPopoverAndChips`` — the filter popover DOM (button, count
   badge, dialog, fields, reset), live Node.js execution of
   ``collectActiveBeadFilters`` (including the falsy-but-valid ``"0"``
   priority and the agents-layout group exclusion), and the chip row /
   Escape / outside-click / modal-close wiring.

Hermeticity: only ``packages/wolfeden/index.html`` is read (as text) and this
test file itself; every Node runner script is written under the repo's
git-ignored ``.wolfepack-tmp/`` scratch dir and unconditionally removed in a
``finally`` block. No ``~/.claude``, ``~/.wolfepack`` or ``:4100`` access and
no backend module imports, so no live state is read or mutated.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
# Repo scratch dir (git-ignored); never a dev-server-watched folder.
TMP_DIR = ROOT / ".wolfepack-tmp"

# Marker comments fencing the redesign CSS slice in index.html.
MARKER_CSS = "/* Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */"
MARKER_CSS_END = "/* End Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */"
# The neighbouring wp-4yc.3 fleet-capacity slice that must stay intact.
MARKER_FLEET_CSS = "/* Fleet Capacity Phase 2 UI (wp-4yc.3) */"
MARKER_FLEET_CSS_END = "/* End Fleet Capacity Phase 2 UI (wp-4yc.3) */"

# wp-dr3: the standard board flow, locked end to end.
KANBAN_KEYS = ["ready", "in_progress", "in_review", "blocked", "closed"]
KANBAN_LABELS = ["Ready", "In Progress", "In Review", "Blocked", "Closed (Recent)"]
KANBAN_DROPS = ["open", "in_progress", None, "blocked", "closed"]

SORT_KEYS = ["priority", "updated", "newest", "blocked", "initiative"]

# 2026-01-01T00:00:00Z in epoch milliseconds (parseBeadTimestamp unit).
TS_VALID_MS = int(
    datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc).timestamp() * 1000)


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


def _extract_const(html: str, name: str) -> str:
    """Verbatim source of a single-line ``const <name> ...;`` declaration."""
    match = re.search(r"const %s\b[^;\n]*;" % re.escape(name), html)
    if not match:
        raise AssertionError("const %s not found in index.html" % name)
    return match.group(0).strip()


def _extract_kanban_cols(html: str) -> str:
    """Verbatim source of the multi-line ``const BEAD_KANBAN_COLS = [...]``."""
    match = re.search(r"const BEAD_KANBAN_COLS = \[.*?\];", html, re.DOTALL)
    if not match:
        raise AssertionError("const BEAD_KANBAN_COLS not found in index.html")
    return match.group(0)


def _run_node(js_source: str, runner_name: str) -> str:
    """Run ``js_source`` with Node.js and return stdout.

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
            "node run failed (%s):\nstdout:\n%s\nstderr:\n%s"
            % (runner_name, proc.stdout, proc.stderr))
    return proc.stdout


# ---------------------------------------------------------------------------
# Node.js harness sources (appended after the extracted index.html sources)
# ---------------------------------------------------------------------------

_JS_KANBAN_COLS = r"""
const out = {
  len: BEAD_KANBAN_COLS.length,
  keys: BEAD_KANBAN_COLS.map(function (c) { return c.key; }),
  labels: BEAD_KANBAN_COLS.map(function (c) { return c.label; }),
  drops: BEAD_KANBAN_COLS.map(function (c) {
    return c.dropStatus === undefined ? "__absent__" : c.dropStatus;
  }),
  collapsible: BEAD_KANBAN_COLS.map(function (c) { return c.collapsible === true; }),
};
console.log(JSON.stringify(out));
"""

_JS_CARD_PRIORITY = r"""
const R = {};
R.digit = {
  p0: beadPriorityDigit({ priority: "0" }),
  num0: beadPriorityDigit({ priority: 0 }),
  pletter: beadPriorityDigit({ priority: "P2" }),
  num3: beadPriorityDigit({ priority: 3 }),
  unset: beadPriorityDigit({}),
  null_bead: beadPriorityDigit(null),
  null_pri: beadPriorityDigit({ priority: null }),
  empty: beadPriorityDigit({ priority: "" }),
  spaced: beadPriorityDigit({ priority: " p4 " }),
};
function mk(pri, col) { return beadCardPriorityClasses({ priority: pri }, col); }
R.cls = {
  p0_ready: mk("0", "ready"),
  p1_ready: mk("1", "ready"),
  p2_ready: mk("2", "ready"),
  p3_ready: mk("3", "ready"),
  p4_ready: mk("4", "ready"),
  unset_ready: mk("", "ready"),
  blocked_p0: mk("0", "blocked"),
  blocked_p1: mk("1", "blocked"),
  blocked_p2: mk("2", "blocked"),
  blocked_unset: mk("", "blocked"),
  closed_p1: mk("1", "closed"),
  closed_p0: mk("0", "closed"),
  closed_unset: mk("", "closed"),
  null_bead_ready: beadCardPriorityClasses(null, "ready"),
  null_bead_closed: beadCardPriorityClasses(null, "closed"),
};
console.log(JSON.stringify(R));
"""

_JS_SORT_NORMALIZE = r"""
const R = {};
R.sort_keys = BEAD_SORT_KEYS;
R.ls_key = BEADS_SORT_LS_KEY;
R.default_dirs = {
  updated: defaultSortDirForKey("updated"),
  newest: defaultSortDirForKey("newest"),
  priority: defaultSortDirForKey("priority"),
  blocked: defaultSortDirForKey("blocked"),
  initiative: defaultSortDirForKey("initiative"),
  bogus: defaultSortDirForKey("bogus"),
};
R.norm = {
  valid_asc: normalizeBeadSort({ key: "updated", dir: "asc" }),
  valid_desc: normalizeBeadSort({ key: "priority", dir: "desc" }),
  missing_dir_updated: normalizeBeadSort({ key: "updated" }),
  missing_dir_newest: normalizeBeadSort({ key: "newest" }),
  missing_dir_priority: normalizeBeadSort({ key: "priority" }),
  missing_dir_blocked: normalizeBeadSort({ key: "blocked" }),
  missing_dir_initiative: normalizeBeadSort({ key: "initiative" }),
  bad_dir_updated: normalizeBeadSort({ key: "updated", dir: "sideways" }),
  bad_dir_case: normalizeBeadSort({ key: "newest", dir: "DESC" }),
  bad_key: normalizeBeadSort({ key: "nope", dir: "asc" }),
  empty_key: normalizeBeadSort({ key: "", dir: "desc" }),
  null: normalizeBeadSort(null),
  undefined: normalizeBeadSort(undefined),
  str: normalizeBeadSort("priority"),
  num: normalizeBeadSort(42),
  arr: normalizeBeadSort([]),
  empty_obj: normalizeBeadSort({}),
};
R.urgency = {
  blocked: beadSortUrgencyRank("blocked"),
  in_progress: beadSortUrgencyRank("in_progress"),
  in_review: beadSortUrgencyRank("in_review"),
  ready: beadSortUrgencyRank("ready"),
  closed: beadSortUrgencyRank("closed"),
  bogus: beadSortUrgencyRank("bogus"),
  constructor: beadSortUrgencyRank("constructor"),
  to_string: beadSortUrgencyRank("toString"),
};
R.pri_rank = {
  p0: beadSortPriorityRank({ priority: "0" }),
  num0: beadSortPriorityRank({ priority: 0 }),
  p_letter: beadSortPriorityRank({ priority: "P3" }),
  p4: beadSortPriorityRank({ priority: "4" }),
  p9: beadSortPriorityRank({ priority: "9" }),
  unset: beadSortPriorityRank({}),
  null_bead: beadSortPriorityRank(null),
};
R.ts = {
  empty: parseBeadTimestamp(""),
  null: parseBeadTimestamp(null),
  undefined: parseBeadTimestamp(undefined),
  garbage: parseBeadTimestamp("not-a-date"),
  valid: parseBeadTimestamp("2026-01-01T00:00:00Z"),
};
console.log(JSON.stringify(R));
"""

_JS_SORT_PERSIST = r"""
const R = {};
function makeStore(init) {
  const map = Object.assign({}, init || {});
  return {
    getItem: function (k) {
      return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null;
    },
    setItem: function (k, v) { map[k] = String(v); },
    _map: map,
  };
}
const store = makeStore();
saveBeadSortPref({ key: "newest", dir: "asc" }, store);
R.saved_raw = store.getItem(BEADS_SORT_LS_KEY);
R.roundtrip = loadBeadSortPref(store);
// an invalid key is normalized away on save
saveBeadSortPref({ key: "bogus", dir: "desc" }, store);
R.saved_bad = loadBeadSortPref(store);
// a missing dir is defaulted on save
saveBeadSortPref({ key: "updated" }, store);
R.saved_missing_dir = loadBeadSortPref(store);
// corrupt JSON falls back without throwing
const corrupt = makeStore();
corrupt._map[BEADS_SORT_LS_KEY] = "{not-json";
R.corrupt = loadBeadSortPref(corrupt);
// a throwing getItem does not throw
const throwGet = { getItem: function () { throw new Error("boom"); }, setItem: function () {} };
R.throw_get = loadBeadSortPref(throwGet);
// a throwing setItem does not throw
let saveThrew = false;
const throwSet = { getItem: function () { return null; }, setItem: function () { throw new Error("boom"); } };
try { saveBeadSortPref({ key: "updated", dir: "asc" }, throwSet); } catch (e) { saveThrew = true; }
R.save_threw = saveThrew;
// null storage is a no-op, never a crash
R.null_load = loadBeadSortPref(null);
let nullSaveThrew = false;
try { saveBeadSortPref({ key: "updated", dir: "asc" }, null); } catch (e) { nullSaveThrew = true; }
R.null_save_threw = nullSaveThrew;
// no global storage at all: neutralize any runtime-provided localStorage
let lsNeutralized = true;
try {
  if (typeof localStorage !== "undefined") delete globalThis.localStorage;
} catch (e) { lsNeutralized = false; }
R.ls_neutralized = lsNeutralized && (typeof localStorage === "undefined");
if (R.ls_neutralized) {
  R.no_global_load = loadBeadSortPref();
  let ngThrew = false;
  try { saveBeadSortPref({ key: "newest", dir: "desc" }); } catch (e) { ngThrew = true; }
  R.no_global_save_threw = ngThrew;
}
console.log(JSON.stringify(R));
"""

_JS_SORT_ORDER = r"""
const R = {};
function bead(id, extra) { return Object.assign({ id: id, title: "T " + id }, extra || {}); }

// priority: strictly distinct ranks (0..4, unset last)
const priBeads = [
  bead("p-unset", {}),
  bead("p4", { priority: "4" }),
  bead("p2", { priority: "2" }),
  bead("p0", { priority: "0" }),
  bead("p3", { priority: "3" }),
  bead("p1", { priority: "1" }),
];
R.pri_asc = sortCockpitBeads(priBeads, { key: "priority", dir: "asc" }, {}).map(function (b) { return b.id; });
R.pri_desc = sortCockpitBeads(priBeads, { key: "priority", dir: "desc" }, {}).map(function (b) { return b.id; });
// numeric priority and a letter prefix both reduce to their digit
R.pri_digit_num = sortCockpitBeads(
  [bead("z", { priority: 2 }), bead("a", { priority: "P0" })],
  { key: "priority", dir: "asc" }, {}).map(function (b) { return b.id; });

// updated: strictly distinct timestamps; missing updated_at falls back to created_at
const updBeads = [
  bead("u-new", { updated_at: "2026-11-01T00:00:00Z" }),
  bead("u-old", { updated_at: "2026-01-01T00:00:00Z" }),
  bead("u-mid", { updated_at: "2026-06-01T00:00:00Z" }),
  bead("u-created", { created_at: "2026-03-01T00:00:00Z" }),
];
R.upd_desc = sortCockpitBeads(updBeads, { key: "updated", dir: "desc" }, {}).map(function (b) { return b.id; });
R.upd_asc = sortCockpitBeads(updBeads, { key: "updated", dir: "asc" }, {}).map(function (b) { return b.id; });

// newest: strictly distinct created_at; missing created_at falls back to updated_at
const newBeads = [
  bead("n-new", { created_at: "2026-12-01T00:00:00Z" }),
  bead("n-old", { created_at: "2026-02-01T00:00:00Z" }),
  bead("n-mid", { created_at: "2026-07-01T00:00:00Z" }),
  bead("n-updated", { updated_at: "2026-04-01T00:00:00Z" }),
];
R.new_desc = sortCockpitBeads(newBeads, { key: "newest", dir: "desc" }, {}).map(function (b) { return b.id; });
R.new_asc = sortCockpitBeads(newBeads, { key: "newest", dir: "asc" }, {}).map(function (b) { return b.id; });

// blocked: one bead per derived column (urgency 0..4); the two blocked beads
// tie on rank and resolve through the deterministic id tie-breaker.
const blkBeads = [
  bead("x-closed", { status: "closed" }),
  bead("x-ready", { status: "open" }),
  bead("x-review", { status: "in_progress", wolfeden: { pr: { pr_number: 5, pr_state: "OPEN" }, threads: [] } }),
  bead("x-inprog", { status: "in_progress" }),
  bead("x-blocked", { status: "blocked" }),
  bead("x-depblocked", { status: "open", dependencies: [{ depends_on_id: "x-missing", status: "open" }] }),
];
R.blk_asc = sortCockpitBeads(blkBeads, { key: "blocked", dir: "asc" }, {}).map(function (b) { return b.id; });
R.blk_desc = sortCockpitBeads(blkBeads, { key: "blocked", dir: "desc" }, {}).map(function (b) { return b.id; });

// initiative: named epics A-Z (the "Initiative: " prefix stripped), standalone last
const initBeads = [
  bead("i-solo", { title: "Solo task" }),
  bead("i-zeta", { epic_name: "Zeta Epic", title: "Z task" }),
  bead("i-alpha", { epic_name: "Alpha Epic", title: "A task" }),
  bead("i-mid", { epic_name: "Initiative: Mid Epic", title: "M task" }),
];
R.init_asc = sortCockpitBeads(initBeads, { key: "initiative", dir: "asc" }, {}).map(function (b) { return b.id; });
R.init_desc = sortCockpitBeads(initBeads, { key: "initiative", dir: "desc" }, {}).map(function (b) { return b.id; });

// invalid or missing sort state degrades to the priority-asc fallback
const fbBeads = [bead("f-b", { priority: "4" }), bead("f-a", { priority: "0" })];
R.fallback_sort = sortCockpitBeads(fbBeads, undefined, {}).map(function (b) { return b.id; });
R.invalid_key_sort = sortCockpitBeads(fbBeads, { key: "bogus", dir: "desc" }, {}).map(function (b) { return b.id; });

// non-mutation: the input array and its order are never touched
const mutInput = [bead("m-c"), bead("m-a"), bead("m-b")];
const mutSnapshot = mutInput.map(function (b) { return b.id; });
const mutOut = sortCockpitBeads(mutInput, { key: "priority", dir: "asc" }, {});
R.mut_same_ref = mutOut === mutInput;
R.mut_input_after = mutInput.map(function (b) { return b.id; });
R.mut_out_after = mutOut.map(function (b) { return b.id; });
R.mut_snapshot = mutSnapshot;
// non-array input yields an empty list, never a crash
R.mut_nonarray = sortCockpitBeads(null, { key: "priority", dir: "asc" }, {});
R.mut_nonarray_str = sortCockpitBeads("nope", { key: "priority", dir: "asc" }, {});

console.log(JSON.stringify(R));
"""

_JS_SORT_TIES = r"""
const R = {};
function bead(id, extra) { return Object.assign({ id: id, title: "T " + id }, extra || {}); }
// equal primary key (priority): the more recently updated bead wins in BOTH directions
const tieA = bead("t-old", { priority: "1", updated_at: "2026-01-01T00:00:00Z" });
const tieB = bead("t-new", { priority: "1", updated_at: "2026-09-01T00:00:00Z" });
R.tie_pri_asc = sortCockpitBeads([tieA, tieB], { key: "priority", dir: "asc" }, {}).map(function (b) { return b.id; });
R.tie_pri_desc = sortCockpitBeads([tieA, tieB], { key: "priority", dir: "desc" }, {}).map(function (b) { return b.id; });
// full tie (priority + updated equal): id ascending in BOTH directions
const tieC = bead("b-2", { priority: "2", updated_at: "2026-05-01T00:00:00Z" });
const tieD = bead("a-1", { priority: "2", updated_at: "2026-05-01T00:00:00Z" });
R.tie_id_asc = sortCockpitBeads([tieC, tieD], { key: "priority", dir: "asc" }, {}).map(function (b) { return b.id; });
R.tie_id_desc = sortCockpitBeads([tieC, tieD], { key: "priority", dir: "desc" }, {}).map(function (b) { return b.id; });
// initiative key with two standalone beads: display-name tie-break applies
const solo1 = bead("s-1", { title: "Alpha solo" });
const solo2 = bead("s-2", { title: "Beta solo" });
R.solo_asc = sortCockpitBeads([solo2, solo1], { key: "initiative", dir: "asc" }, {}).map(function (b) { return b.id; });
R.solo_desc = sortCockpitBeads([solo2, solo1], { key: "initiative", dir: "desc" }, {}).map(function (b) { return b.id; });
console.log(JSON.stringify(R));
"""

_JS_FILTER_CHIPS = r"""
const R = {};
R.cases = {};
R.cases.empty_obj = collectActiveBeadFilters({}, {});
R.cases.empty_state = collectActiveBeadFilters({}, undefined);
R.cases.null = collectActiveBeadFilters(null);
R.cases.str = collectActiveBeadFilters("nope");
R.cases.pack_only = collectActiveBeadFilters({ packFilter: "neon" }, {});
R.cases.pack_label = collectActiveBeadFilters({ packFilter: "neon" }, { pack: "Neon Pack" });
R.cases.pack_empty = collectActiveBeadFilters({ packFilter: "" }, {});
R.cases.agent_named = collectActiveBeadFilters({ agentFilter: "wolfe" }, {});
R.cases.agent_unassigned = collectActiveBeadFilters({ agentFilter: "__unassigned__" }, {});
R.cases.agent_label = collectActiveBeadFilters({ agentFilter: "__unassigned__" }, { agent: "Nobody" });
// "0" is falsy in JS but a valid priority: it must NOT be dropped
R.cases.pri_zero = collectActiveBeadFilters({ priorityFilter: "0" }, {});
R.cases.pri_four = collectActiveBeadFilters({ priorityFilter: "4" }, {});
R.cases.pri_empty = collectActiveBeadFilters({ priorityFilter: "" }, {});
R.cases.pri_undef = collectActiveBeadFilters({ priorityFilter: undefined }, {});
R.cases.pri_null = collectActiveBeadFilters({ priorityFilter: null }, {});
R.cases.group_board = collectActiveBeadFilters({ groupByInitiative: true, layout: "board" }, {});
R.cases.group_dag = collectActiveBeadFilters({ groupByInitiative: true, layout: "dag" }, {});
R.cases.group_agents = collectActiveBeadFilters({ groupByInitiative: true, layout: "agents" }, {});
R.cases.group_off = collectActiveBeadFilters({ groupByInitiative: false, layout: "board" }, {});
R.cases.combined_board = collectActiveBeadFilters({
  packFilter: "neon", agentFilter: "wolfe", priorityFilter: "0",
  groupByInitiative: true, layout: "board",
}, {});
R.cases.combined_agents = collectActiveBeadFilters({
  packFilter: "neon", agentFilter: "wolfe", priorityFilter: "0",
  groupByInitiative: true, layout: "agents",
}, {});
R.cases.labels_override = collectActiveBeadFilters({
  packFilter: "neon", agentFilter: "wolfe", priorityFilter: "0",
  groupByInitiative: true, layout: "dag",
}, { pack: "Neon Pack", agent: "Wolfe", priority: "P0 critical" });
console.log(JSON.stringify(R));
"""

# Sort-engine dependency closure: every helper compareBeads / classifyBeadColumn
# / display naming needs, extracted verbatim from index.html.
_SORT_CONSTS = ["BEADS_MID_DOT", "BEADS_SORT_LS_KEY", "BEAD_SORT_KEYS"]
_SORT_FUNCS = [
    "defaultSortDirForKey",
    "normalizeBeadSort",
    "loadBeadSortPref",
    "saveBeadSortPref",
    "parseBeadTimestamp",
    "beadSortPriorityRank",
    "beadSortUrgencyRank",
    "compareBeads",
    "sortCockpitBeads",
    # classification + display dependencies of compareBeads
    "beadPriorityDigit",
    "beadShortUuid",
    "stripInitiativePrefix",
    "beadCleanEpicName",
    "beadDisplayName",
    "beadBlockingDeps",
    "isBeadInReview",
    "classifyBeadColumn",
]


class TestTasksCockpitHygiene(unittest.TestCase):
    """File hygiene, the node --check syntax gate and neighbour-slice integrity."""

    @classmethod
    def setUpClass(cls):
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_index_html_utf8_no_bom_no_crlf(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"),
                         "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        # the block this redesign lives in must still decode as strict UTF-8
        self.assertIn(MARKER_CSS, self.html)
        self.assertIn(MARKER_CSS_END, self.html)

    def test_this_test_file_hygiene(self):
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"),
                         "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(blocks, "no inline <script> blocks found in index.html")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        for idx, block in enumerate(blocks):
            path = TMP_DIR / ("wp7oh_check_block_%d.js" % idx)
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

    def test_wp_4yc3_fleet_slice_markers_intact(self):
        # The redesign must not clobber the neighbouring fleet-capacity slice.
        self.assertEqual(self.html.count(MARKER_FLEET_CSS), 1,
                         "wp-4yc.3 CSS start marker missing or duplicated")
        self.assertEqual(self.html.count(MARKER_FLEET_CSS_END), 1,
                         "wp-4yc.3 CSS end marker missing or duplicated")
        redesign_end = self.html.index(MARKER_CSS_END)
        fleet_start = self.html.index(MARKER_FLEET_CSS)
        self.assertLess(redesign_end, fleet_start,
                        "the redesign CSS slice must end before the fleet slice begins")
        # and the redesign's own markers are unique and ordered
        self.assertEqual(self.html.count(MARKER_CSS), 1)
        self.assertLess(self.html.index(MARKER_CSS), redesign_end)


class TestKanbanColumnOrder(unittest.TestCase):
    """wp-dr3: the standard Ready -> ... -> Closed (Recent) board flow."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.kanban_cols_src = _extract_kanban_cols(cls.html)
        cls.build_kanban_src = _extract_function(cls.html, "buildKanbanColumnsElement")

    def test_kanban_cols_evaluate_to_standard_flow(self):
        out = json.loads(_run_node(self.kanban_cols_src + "\n" + _JS_KANBAN_COLS,
                                   "wp7oh_kanban_cols.js"))
        self.assertEqual(out["len"], 5)
        self.assertEqual(out["keys"], KANBAN_KEYS)
        self.assertEqual(out["labels"], KANBAN_LABELS)
        self.assertEqual(out["drops"], KANBAN_DROPS)
        self.assertEqual(out["collapsible"], [False, False, False, False, True])
        # positional guarantees: Ready leads, Blocked sits right of In Review
        self.assertEqual(out["keys"].index("ready"), 0)
        self.assertEqual(out["keys"].index("blocked"),
                         out["keys"].index("in_review") + 1)

    def test_buckets_and_column_render_order(self):
        # The bucket initializer follows the same standard flow order.
        self.assertIn(
            "const buckets = { ready: [], in_progress: [], in_review: [], blocked: [], closed: [] };",
            self.build_kanban_src)
        # Columns render in BEAD_KANBAN_COLS order, each sorted by the engine.
        self.assertIn("for (const colMeta of BEAD_KANBAN_COLS) {", self.build_kanban_src)
        self.assertIn(
            "const colBeads = sortCockpitBeads(buckets[colMeta.key] || [], cockpit.sort, byId);",
            self.build_kanban_src)
        # Column DOM identity + drop wiring come from the column metadata.
        self.assertIn("colEl.dataset.beadCol = colMeta.key;", self.build_kanban_src)
        self.assertIn("if (colMeta.dropStatus) colEl.dataset.dropStatus = colMeta.dropStatus;",
                      self.build_kanban_src)
        self.assertIn("moveBeadStatusOptimistic(bid, colMeta.dropStatus)",
                      self.build_kanban_src)
        # Cards inside a column carry no status chip and are draggable.
        self.assertIn(
            "cardsWrap.appendChild(buildBeadCard(b, byId, { draggable: true, inKanbanColumn: true }));",
            self.build_kanban_src)
        # Only the collapsible (closed) column gets the Hide/Show toggle.
        self.assertIn("const isCollapsed = Boolean(colMeta.collapsible && cockpit.closedCollapsed);",
                      self.build_kanban_src)
        self.assertIn('data-toggle-closed-col="1"', self.build_kanban_src)

    def test_agent_lanes_keep_status_chips(self):
        # By-Agent lanes are not kanban columns: their cards keep the chip.
        self.assertIn("buildBeadCard(b, byId, { inKanbanColumn: false })", self.html)


class TestEarthTonePaletteAndThemes(unittest.TestCase):
    """Dark 3-step depth tokens, light 3-anchor parity, semantic accents."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        start = cls.html.index(MARKER_CSS)
        end = cls.html.index(MARKER_CSS_END)
        if not (start < end):
            raise AssertionError("CSS start marker must precede end marker")
        cls.css = cls.html[start:end]
        cls.norm = re.sub(r"\s+", " ", cls.css)

    def _rule_body(self, anchor):
        """Body text of the CSS rule whose selector starts with ``anchor``."""
        idx = self.css.index(anchor)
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
        self.fail("unbalanced braces in css rule anchored at %r" % anchor)

    def test_dark_token_block_three_step_depth(self):
        # The first rule in the slice is the dark #tasksView token block.
        brace = self.css.index("{")
        depth = 0
        end = brace
        for i in range(brace, len(self.css)):
            ch = self.css[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        dark = self.css[brace + 1:end]
        for decl in (
            "--tk-canvas: #12100e;",
            "--tk-well: #1a1613;",
            "--tk-card: #24201b;",
            "--tk-cream: #f6efe2;",
            "--tk-burnt: #e87a35;",
            "--tk-forest-bg: #1a3329;",
            "--tk-forest-border: #2d5e47;",
            "--tk-forest-fg: #86d9a5;",
            "--tk-oxblood-bg: #381e1c;",
            "--tk-oxblood-fg: #e47470;",
        ):
            self.assertIn(decl, dark, "dark token missing: %s" % decl)
        # The 3-step depth ladder is declared canvas -> well -> card.
        self.assertLess(dark.index("--tk-canvas"), dark.index("--tk-well"))
        self.assertLess(dark.index("--tk-well"), dark.index("--tk-card"))

    def test_light_token_block_three_anchor_parity(self):
        # All three theme anchors select #tasksView together (app convention).
        self.assertRegex(
            self.norm,
            r':root\[data-theme="light"\] #tasksView,\s*'
            r'body\.theme-light #tasksView,\s*'
            r'body\.light #tasksView\s*\{')
        light = self._rule_body(':root[data-theme="light"] #tasksView,')
        for decl in (
            "--tk-canvas: #f3ede3;",
            "--tk-well: #eae1d4;",
            "--tk-card: #fffdf9;",
            # deep-espresso headline, light burnt orange (tightened #c85b18 ->
            # #a6460c by the wp-e3l.1 WCAG AA audit; docs/audits/2026-12-20)
            "--tk-cream: #241b15;",
            "--tk-burnt: #a6460c;",
            # forest green family
            "--tk-forest-bg: #e3f1e8;",
            "--tk-forest-border: #2d5e47;",
            "--tk-forest-fg: #1b563c;",
            # oxblood family
            "--tk-oxblood-bg: #f9e6e4;",
            "--tk-oxblood-border: #b8443e;",
            "--tk-oxblood-fg: #9c2b26;",
        ):
            self.assertIn(decl, light, "light token missing: %s" % decl)
        # the same 3-step depth ladder order in light mode
        self.assertLess(light.index("--tk-canvas"), light.index("--tk-well"))
        self.assertLess(light.index("--tk-well"), light.index("--tk-card"))

    def test_light_parity_selectors_cover_three_anchors(self):
        # Representative cockpit selectors carry an override under each anchor.
        for sel in (
            ".search-input",
            ".bead-status.in-review",
            ".bead-owner-chip.assigned",
            ".bead-priority.p3",
            ".bead-pr-pill.pending",
            ".tasks-overload-banner.critical",
        ):
            for anchor in (':root[data-theme="light"]', "body.theme-light", "body.light"):
                self.assertRegex(
                    self.norm,
                    re.escape(anchor) + r"\s+" + re.escape("#tasksView " + sel),
                    "selector %s lacks a %s light override" % (sel, anchor))

    def test_semantic_accent_application(self):
        # Ready column header: forest tokens.
        ready_head = self._rule_body(
            '#tasksView .beads-kanban-col[data-bead-col="ready"] .beads-kanban-col-head')
        self.assertIn("var(--tk-forest-bg)", ready_head)
        self.assertIn("var(--tk-forest-border)", ready_head)
        ready_count = self._rule_body(
            '#tasksView .beads-kanban-col[data-bead-col="ready"] .beads-kanban-count')
        self.assertIn("var(--tk-forest-fg)", ready_count)
        self.assertIn("var(--tk-forest-border)", ready_count)
        # Blocked column header: oxblood tokens.
        blocked_head = self._rule_body(
            '#tasksView .beads-kanban-col[data-bead-col="blocked"] .beads-kanban-col-head')
        self.assertIn("var(--tk-oxblood-bg)", blocked_head)
        self.assertIn("var(--tk-oxblood-border)", blocked_head)
        blocked_count = self._rule_body(
            '#tasksView .beads-kanban-col[data-bead-col="blocked"] .beads-kanban-count')
        self.assertIn("var(--tk-oxblood-fg)", blocked_count)
        self.assertIn("var(--tk-oxblood-border)", blocked_count)
        # Primary CTA button: burnt orange.
        new_btn = self._rule_body("#tasksView #openNewBeadModalBtn {")
        self.assertIn("background: var(--tk-burnt);", new_btn)
        self.assertIn("color: var(--tk-burnt-ink);", new_btn)
        self.assertIn("border: 1px solid var(--tk-burnt);", new_btn)
        # Active layout tab: burnt orange.
        tab_active = self._rule_body("#tasksView .beads-layout-tab.active {")
        self.assertIn("var(--tk-burnt-soft)", tab_active)
        self.assertIn("var(--tk-burnt)", tab_active)
        self.assertIn("var(--tk-burnt-border)", tab_active)
        # Progress fill: forest gradient.
        fill = self._rule_body("#tasksView .beads-init-progress-fill {")
        self.assertIn("var(--tk-forest-border)", fill)
        self.assertIn("var(--tk-forest-fg)", fill)
        # Passing PR pill + running owner chip + running status dot: forest.
        pr_pass = self._rule_body("#tasksView .bead-pr-pill.pass {")
        self.assertIn("var(--tk-forest-fg)", pr_pass)
        self.assertIn("var(--tk-forest-border)", pr_pass)
        self.assertIn("var(--tk-forest-bg)", pr_pass)
        chip_running = self._rule_body("#tasksView .bead-owner-chip.running {")
        self.assertIn("var(--tk-forest-fg)", chip_running)
        self.assertIn("var(--tk-forest-border)", chip_running)
        dot_running = self._rule_body("#tasksView .beads-status-dot.running {")
        self.assertIn("var(--tk-forest-fg)", dot_running)


class TestCardAnatomyAndPriority(unittest.TestCase):
    """Priority sizing, 3-zone card anatomy, overflow menu + runtime classes."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        start = cls.html.index(MARKER_CSS)
        end = cls.html.index(MARKER_CSS_END)
        cls.css = cls.html[start:end]
        cls.norm = re.sub(r"\s+", " ", cls.css)
        cls.build_card_src = _extract_function(cls.html, "buildBeadCard")
        cls.wire_events_src = _extract_function(cls.html, "wireBeadElementEvents")
        cls.toggle_src = _extract_function(cls.html, "toggleBeadOverflowMenu")
        cls.close_menus_src = _extract_function(cls.html, "closeBeadOverflowMenus")

    def _rule_body(self, anchor):
        idx = self.css.index(anchor)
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
        self.fail("unbalanced braces in css rule anchored at %r" % anchor)

    def test_priority_edge_css(self):
        # P0 and blocked beads share the oxblood left edge + tint gradient.
        p0_blocked = self._rule_body("#tasksView .bead-card.is-p0,")
        self.assertIn("border-left: 3px solid var(--tk-oxblood-fg);", p0_blocked)
        self.assertIn("linear-gradient(90deg, var(--tk-oxblood-tint) 0%, var(--tk-card) 42%)",
                      p0_blocked)
        p0_hover = self._rule_body("#tasksView .bead-card.is-p0:hover,")
        self.assertIn("var(--tk-card-hover)", p0_hover)
        # A non-blocked P1 gets the burnt-orange edge; blocked P1s do not.
        p1 = self._rule_body("#tasksView .bead-card.is-p1:not(.is-blocked) {")
        self.assertIn("border-left: 3px solid var(--tk-burnt);", p1)

    def test_stepped_back_opacity_css(self):
        self.assertIn("opacity: 0.84;", self._rule_body("#tasksView .bead-card.is-p3 {"))
        self.assertIn("opacity: 0.72;", self._rule_body("#tasksView .bead-card.is-p4 {"))
        self.assertIn("opacity: 0.74;", self._rule_body("#tasksView .bead-card.is-closed {"))
        # Every stepped-back class restores to full opacity on interaction.
        restore = self._rule_body("#tasksView .bead-card.is-p3:hover,")
        self.assertIn("opacity: 1;", restore)
        for combo in (
            "#tasksView .bead-card.is-p3:hover,",
            "#tasksView .bead-card.is-p3:focus-within,",
            "#tasksView .bead-card.is-p3.menu-open,",
            "#tasksView .bead-card.is-p4:hover,",
            "#tasksView .bead-card.is-p4:focus-within,",
            "#tasksView .bead-card.is-p4.menu-open,",
            "#tasksView .bead-card.is-closed:hover,",
            "#tasksView .bead-card.is-closed:focus-within,",
            "#tasksView .bead-card.is-closed.menu-open {",
        ):
            self.assertIn(combo, self.norm, "restore combo missing: %s" % combo)

    def test_menu_open_stacking_css(self):
        menu_open = self._rule_body("#tasksView .bead-card.menu-open {")
        self.assertIn("position: relative;", menu_open)
        self.assertIn("z-index: 25;", menu_open)
        # The overflow menu itself: hidden by default, absolutely positioned
        # above the card stack, revealed only while the card is menu-open.
        menu = self._rule_body("#tasksView .bead-overflow-menu {")
        self.assertIn("display: none;", menu)
        self.assertIn("position: absolute;", menu)
        self.assertIn("z-index: 30;", menu)
        self.assertIn("#tasksView .bead-card.menu-open .bead-overflow-menu { display: flex; }",
                      self.norm)
        # The destructive item (Close) reads oxblood.
        danger = self._rule_body("#tasksView .bead-overflow-item.danger {")
        self.assertIn("var(--tk-oxblood-fg)", danger)

    def test_title_two_line_clamp_and_eyebrow_css(self):
        title = self._rule_body("#tasksView .bead-task-title {")
        self.assertIn("font-size: 14px;", title)
        clamped = self._rule_body("#tasksView .bead-card .bead-task-title {")
        self.assertIn("display: -webkit-box;", clamped)
        self.assertIn("-webkit-line-clamp: 2;", clamped)
        self.assertIn("-webkit-box-orient: vertical;", clamped)
        self.assertIn("overflow: hidden;", clamped)
        # Zone 1 eyebrow: the epic prefix is a quiet uppercase label.
        eyebrow = self._rule_body("#tasksView .bead-epic-eyebrow {")
        self.assertIn("text-transform: uppercase;", eyebrow)
        self.assertIn("color: var(--tk-dim);", eyebrow)
        self.assertIn("#tasksView .bead-epic-eyebrow", self.norm)

    def test_footer_hover_reveal_and_touch_fallback_css(self):
        footer = self._rule_body("#tasksView .bead-card-footer {")
        self.assertIn("opacity: 0;", footer)
        self.assertIn("transform: translateY(2px);", footer)
        self.assertIn("pointer-events: none;", footer)
        # Revealed on hover, keyboard focus-within, or an open overflow menu.
        reveal = self._rule_body("#tasksView .bead-card:hover .bead-card-footer,")
        self.assertIn("opacity: 1;", reveal)
        self.assertIn("transform: translateY(0);", reveal)
        self.assertIn("pointer-events: auto;", reveal)
        self.assertIn("#tasksView .bead-card:focus-within .bead-card-footer,", self.norm)
        self.assertIn("#tasksView .bead-card.menu-open .bead-card-footer {", self.norm)
        # Touch devices (hover: none) always see the footer.
        self.assertEqual(self.css.count("@media (hover: none) {"), 1)
        media_at = self.css.index("@media (hover: none) {")
        brace = self.css.index("{", media_at)
        depth = 0
        media_end = brace
        for i in range(brace, len(self.css)):
            ch = self.css[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    media_end = i
                    break
        media_body = self.css[brace + 1:media_end]
        self.assertIn("#tasksView .bead-card-footer", media_body)
        self.assertIn("opacity: 1;", media_body)
        self.assertIn("transform: none;", media_body)
        self.assertIn("pointer-events: auto;", media_body)

    def test_priority_classes_runtime(self):
        sources = [
            _extract_function(self.html, "beadPriorityDigit"),
            _extract_function(self.html, "beadCardPriorityClasses"),
        ]
        out = json.loads(_run_node("\n".join(sources) + "\n" + _JS_CARD_PRIORITY,
                                   "wp7oh_card_priority.js"))
        digit = out["digit"]
        self.assertEqual(digit["p0"], "0")
        self.assertEqual(digit["num0"], "0")
        self.assertEqual(digit["pletter"], "2")
        self.assertEqual(digit["num3"], "3")
        self.assertEqual(digit["unset"], "")
        self.assertEqual(digit["null_bead"], "")
        self.assertEqual(digit["null_pri"], "")
        self.assertEqual(digit["empty"], "")
        self.assertEqual(digit["spaced"], "4")
        cls = out["cls"]
        # Priority sizing classes: P2 carries no edge class by design.
        self.assertEqual(cls["p0_ready"], ["is-p0"])
        self.assertEqual(cls["p1_ready"], ["is-p1"])
        self.assertEqual(cls["p2_ready"], [])
        self.assertEqual(cls["p3_ready"], ["is-p3"])
        self.assertEqual(cls["p4_ready"], ["is-p4"])
        self.assertEqual(cls["unset_ready"], [])
        # Blocked column: oxblood edge class first, then the priority class.
        self.assertEqual(cls["blocked_p0"], ["is-blocked", "is-p0"])
        self.assertEqual(cls["blocked_p1"], ["is-blocked", "is-p1"])
        self.assertEqual(cls["blocked_p2"], ["is-blocked"])
        self.assertEqual(cls["blocked_unset"], ["is-blocked"])
        # Closed column: the dimmed class lands last.
        self.assertEqual(cls["closed_p1"], ["is-p1", "is-closed"])
        self.assertEqual(cls["closed_p0"], ["is-p0", "is-closed"])
        self.assertEqual(cls["closed_unset"], ["is-closed"])
        # Null beads never crash the class builder.
        self.assertEqual(cls["null_bead_ready"], [])
        self.assertEqual(cls["null_bead_closed"], ["is-closed"])

    def test_build_bead_card_wiring(self):
        card = self.build_card_src
        # Zone 1: the status chip is dropped inside a kanban column (the
        # column header already says it) and kept everywhere else.
        self.assertIn("const statusHtml = options.inKanbanColumn", card)
        self.assertIn('? ""', card)
        self.assertIn("""'<span class="bead-status ' + beadStatusClass(colKey) + '">'""", card)
        # Epic eyebrow + 2-line clamped title render in zone 1.
        self.assertIn('bead-epic-eyebrow bead-epic-prefix', card)
        self.assertIn("""'<span class="bead-task-title" title="'""", card)
        # Zone 3: primary CTA — Dispatch while open, Edit while closed.
        self.assertIn('data-beads-action="dispatch" title="Dispatch this bead to an idle Beta">Dispatch</button>', card)
        self.assertIn('data-beads-action="edit" title="Edit bead details or Initiative">Edit</button>', card)
        self.assertIn("bead-primary-cta", card)
        # Overflow toggle + menu with Assign / Link PR / Edit / Close items.
        self.assertIn('data-bead-overflow-toggle="1"', card)
        self.assertIn('aria-haspopup="menu"', card)
        self.assertIn('aria-expanded="false"', card)
        self.assertIn('aria-label="More bead actions"', card)
        self.assertIn("""'<div class="bead-overflow-menu" role="menu">'""", card)
        self.assertIn('data-beads-action="assign" title="Assign this bead">Assign</button>', card)
        self.assertIn('data-beads-action="link-pr" title="Link a pull request">Link PR</button>', card)
        self.assertIn('data-beads-action="close" title="Close this bead">Close</button>', card)
        self.assertIn('bead-overflow-item danger', card)
        # The closed bead's menu swaps Edit/Close out for the Edit CTA only.
        self.assertIn('(closed ? "" : ', card)
        # Footer + event wiring.
        self.assertIn("""'<div class="bead-card-footer">' + primaryHtml + overflowHtml + "</div>" """.rstrip(), card)
        self.assertIn("wireBeadElementEvents(card, bead);", card)
        self.assertIn('card.className = ["bead-card"].concat(beadCardPriorityClasses(bead, colKey)).join(" ");', card)

    def test_overflow_menu_wiring(self):
        # The toggle opens one menu at a time and mirrors aria-expanded.
        self.assertIn('const willOpen = !cardEl.classList.contains("menu-open");', self.toggle_src)
        self.assertIn("closeBeadOverflowMenus();", self.toggle_src)
        self.assertIn('cardEl.classList.add("menu-open");', self.toggle_src)
        self.assertIn('toggleBtn.setAttribute("aria-expanded", "true");', self.toggle_src)
        # The global close resets every open card and its toggle attribute.
        self.assertIn('document.querySelectorAll(".bead-card.menu-open")', self.close_menus_src)
        self.assertIn('el.classList.remove("menu-open");', self.close_menus_src)
        self.assertIn('t.setAttribute("aria-expanded", "false");', self.close_menus_src)
        # Card events: the overflow toggle stops propagation and flips the menu;
        # any menu item action closes the menu before running.
        self.assertIn("""const ovToggle = tgt.closest('[data-bead-overflow-toggle="1"]');""",
                      self.wire_events_src)
        self.assertIn('toggleBeadOverflowMenu(ovToggle.closest(".bead-card"), ovToggle);',
                      self.wire_events_src)
        self.assertIn('const menuEl = actionBtn.closest(".bead-overflow-menu");',
                      self.wire_events_src)
        self.assertIn("if (menuEl) closeBeadOverflowMenus();", self.wire_events_src)
        # Action routing: dispatch / assign / link-pr / edit / close.
        for needle in (
            'dispatchBeadToBeta(bead, actionBtn)',
            'openAssignBeadModal(bead)',
            'openLinkBeadPrModal(bead)',
            'openNewBeadModal({ bead: bead })',
            'closeBeadById(bead, actionBtn)',
        ):
            self.assertIn(needle, self.wire_events_src)


class TestSortingEngineAndDagHeaders(unittest.TestCase):
    """The pure sort engine in Node.js + sort pill / DAG header wiring."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        sources = [_extract_const(cls.html, name) for name in _SORT_CONSTS]
        sources.extend(_extract_function(cls.html, name) for name in _SORT_FUNCS)
        cls.engine_src = "\n".join(sources)
        cls.dag_src = _extract_function(cls.html, "renderDagListLayout")
        cls.sync_src = _extract_function(cls.html, "syncSortControlUi")
        cls.wire_src = _extract_function(cls.html, "wireCockpitAndBeads")

    def _engine_run(self, js, runner_name):
        return json.loads(_run_node(self.engine_src + "\n" + js, runner_name))

    def test_sort_keys_and_normalize(self):
        out = self._engine_run(_JS_SORT_NORMALIZE, "wp7oh_sort_normalize.js")
        self.assertEqual(out["sort_keys"], SORT_KEYS)
        self.assertEqual(out["ls_key"], "wolfeden_beads_sort_v1")
        # Default directions: newest-first keys descend, the rest ascend.
        self.assertEqual(out["default_dirs"], {
            "updated": "desc", "newest": "desc", "priority": "asc",
            "blocked": "asc", "initiative": "asc", "bogus": "asc",
        })
        norm = out["norm"]
        fallback = {"key": "priority", "dir": "asc"}
        self.assertEqual(norm["valid_asc"], {"key": "updated", "dir": "asc"})
        self.assertEqual(norm["valid_desc"], {"key": "priority", "dir": "desc"})
        self.assertEqual(norm["missing_dir_updated"], {"key": "updated", "dir": "desc"})
        self.assertEqual(norm["missing_dir_newest"], {"key": "newest", "dir": "desc"})
        self.assertEqual(norm["missing_dir_priority"], fallback)
        self.assertEqual(norm["missing_dir_blocked"], {"key": "blocked", "dir": "asc"})
        self.assertEqual(norm["missing_dir_initiative"], {"key": "initiative", "dir": "asc"})
        self.assertEqual(norm["bad_dir_updated"], {"key": "updated", "dir": "desc"})
        self.assertEqual(norm["bad_dir_case"], {"key": "newest", "dir": "desc"})
        self.assertEqual(norm["bad_key"], fallback)
        self.assertEqual(norm["empty_key"], fallback)
        for junk in ("null", "undefined", "str", "num", "arr", "empty_obj"):
            self.assertEqual(norm[junk], fallback, "normalizeBeadSort(%s)" % junk)
        # Urgency ranks + prototype-pollution guard.
        self.assertEqual(out["urgency"], {
            "blocked": 0, "in_progress": 1, "in_review": 2, "ready": 3,
            "closed": 4, "bogus": 3, "constructor": 3, "to_string": 3,
        })
        # Priority ranks: 0..4, anything else (incl. P9+) sinks to 99.
        self.assertEqual(out["pri_rank"], {
            "p0": 0, "num0": 0, "p_letter": 3, "p4": 4, "p9": 99,
            "unset": 99, "null_bead": 99,
        })
        # Timestamp parsing: junk and empties are 0, valid ISO is epoch ms.
        ts = out["ts"]
        self.assertEqual(ts["empty"], 0)
        self.assertEqual(ts["null"], 0)
        self.assertEqual(ts["undefined"], 0)
        self.assertEqual(ts["garbage"], 0)
        self.assertEqual(ts["valid"], TS_VALID_MS)

    def test_sort_pref_persistence(self):
        out = self._engine_run(_JS_SORT_PERSIST, "wp7oh_sort_persist.js")
        fallback = {"key": "priority", "dir": "asc"}
        # Round trip through the mock localStorage under the versioned key.
        self.assertEqual(out["saved_raw"], '{"key":"newest","dir":"asc"}')
        self.assertEqual(out["roundtrip"], {"key": "newest", "dir": "asc"})
        # Saves normalize first: bad key -> fallback, missing dir -> default.
        self.assertEqual(out["saved_bad"], fallback)
        self.assertEqual(out["saved_missing_dir"], {"key": "updated", "dir": "desc"})
        # Corrupt JSON, throwing storage and null storage all degrade safely.
        self.assertEqual(out["corrupt"], fallback)
        self.assertEqual(out["throw_get"], fallback)
        self.assertFalse(out["save_threw"])
        self.assertEqual(out["null_load"], fallback)
        self.assertFalse(out["null_save_threw"])
        if out["ls_neutralized"]:
            self.assertEqual(out["no_global_load"], fallback)
            self.assertFalse(out["no_global_save_threw"])

    def test_sort_all_keys_both_directions(self):
        out = self._engine_run(_JS_SORT_ORDER, "wp7oh_sort_order.js")
        # priority: P0 -> P4 -> unset ascending; exact reverse descending.
        self.assertEqual(out["pri_asc"], ["p0", "p1", "p2", "p3", "p4", "p-unset"])
        self.assertEqual(out["pri_desc"], ["p-unset", "p4", "p3", "p2", "p1", "p0"])
        self.assertEqual(out["pri_digit_num"], ["a", "z"])
        # updated: desc = most recent first, asc = oldest first.
        self.assertEqual(out["upd_desc"], ["u-new", "u-mid", "u-created", "u-old"])
        self.assertEqual(out["upd_asc"], ["u-old", "u-created", "u-mid", "u-new"])
        # newest: desc = newest created_at first, asc = oldest first.
        self.assertEqual(out["new_desc"], ["n-new", "n-mid", "n-updated", "n-old"])
        self.assertEqual(out["new_asc"], ["n-old", "n-updated", "n-mid", "n-new"])
        # blocked: asc = urgency (blocked -> closed); the two blocked beads
        # tie on rank and fall through to the id tie-breaker.
        self.assertEqual(out["blk_asc"],
                         ["x-blocked", "x-depblocked", "x-inprog", "x-review",
                          "x-ready", "x-closed"])
        self.assertEqual(out["blk_desc"],
                         ["x-closed", "x-ready", "x-review", "x-inprog",
                          "x-blocked", "x-depblocked"])
        # initiative: asc = named epics A-Z, standalone last; desc = reversed.
        self.assertEqual(out["init_asc"], ["i-alpha", "i-mid", "i-zeta", "i-solo"])
        self.assertEqual(out["init_desc"], ["i-solo", "i-zeta", "i-mid", "i-alpha"])
        # Invalid / missing sort state degrades to the priority-asc fallback.
        self.assertEqual(out["fallback_sort"], ["f-a", "f-b"])
        self.assertEqual(out["invalid_key_sort"], ["f-a", "f-b"])
        # Non-mutation: the input array is sliced, never sorted in place.
        self.assertFalse(out["mut_same_ref"])
        self.assertEqual(out["mut_input_after"], out["mut_snapshot"])
        self.assertEqual(out["mut_out_after"], ["m-a", "m-b", "m-c"])
        self.assertEqual(out["mut_nonarray"], [])
        self.assertEqual(out["mut_nonarray_str"], [])

    def test_sort_tie_breakers_are_direction_independent(self):
        out = self._engine_run(_JS_SORT_TIES, "wp7oh_sort_ties.js")
        # Equal primary key: the more recently updated bead wins in both dirs.
        self.assertEqual(out["tie_pri_asc"], ["t-new", "t-old"])
        self.assertEqual(out["tie_pri_desc"], ["t-new", "t-old"])
        # Full tie: id ascending in both dirs.
        self.assertEqual(out["tie_id_asc"], ["a-1", "b-2"])
        self.assertEqual(out["tie_id_desc"], ["a-1", "b-2"])
        # Two standalones on the initiative key: display-name tie-break,
        # flipped by the direction like any other initiative comparison.
        self.assertEqual(out["solo_asc"], ["s-1", "s-2"])
        self.assertEqual(out["solo_desc"], ["s-2", "s-1"])

    def test_sort_controls_dom(self):
        html = self.html
        self.assertIn('id="beadsSortPill"', html)
        self.assertIn('id="beadsSortSelect"', html)
        self.assertIn('aria-label="Sort beads"', html)
        for value, label in (
            ("priority", "Priority"),
            ("updated", "Last updated"),
            ("newest", "Newest"),
            ("blocked", "Blocked first"),
            ("initiative", "Initiative"),
        ):
            self.assertIn('<option value="%s">%s</option>' % (value, label), html)
        self.assertIn('id="beadsSortDirBtn"', html)
        self.assertIn('data-sort-dir="asc"', html)
        self.assertIn('aria-label="Toggle sort direction"', html)

    def test_dag_sortable_headers(self):
        dag = self.dag_src
        self.assertIn("function dagSortTh(key, label) {", dag)
        # All five sort keys are sortable column headers.
        for call in (
            'dagSortTh("priority", "Pri")',
            'dagSortTh("initiative", "Bead")',
            'dagSortTh("blocked", "Blocked By")',
            'dagSortTh("updated", "Updated")',
            'dagSortTh("newest", "Age")',
        ):
            self.assertIn(call, dag)
        # Headers carry data-dag-sort + aria-sort and an indicator glyph.
        self.assertIn("""'<th class="beads-dag-sortable" data-dag-sort="' + key + '" aria-sort="' + ariaSort + '">' """.rstrip(), dag)
        self.assertIn('const ariaSort = active ? (cur.dir === "desc" ? "descending" : "ascending") : "none";', dag)
        self.assertIn("beads-dag-sort-ind", dag)
        # Group rows span the full 10-column table.
        self.assertIn('<td colspan="10">', dag)
        # Header clicks flip the same key, or adopt its default direction.
        self.assertIn('ev.target.closest("[data-dag-sort]")', dag)
        self.assertIn("if (BEAD_SORT_KEYS.indexOf(key) < 0) return;", dag)
        self.assertIn("cockpit.sort = cur.key === key", dag)
        self.assertIn('? { key: key, dir: cur.dir === "desc" ? "asc" : "desc" }', dag)
        self.assertIn(": { key: key, dir: defaultSortDirForKey(key) };", dag)
        self.assertIn("saveBeadSortPref(cockpit.sort);", dag)
        self.assertIn("syncSortControlUi();", dag)

    def test_sort_ui_sync_and_wiring(self):
        # syncSortControlUi mirrors the engine state onto pill + dir button.
        self.assertIn("const s = normalizeBeadSort(cockpit.sort);", self.sync_src)
        self.assertIn("if (sel) sel.value = s.key;", self.sync_src)
        self.assertIn("dirBtn.dataset.sortDir = s.dir;", self.sync_src)
        self.assertIn('dirBtn.textContent = s.dir === "desc" ? "\u2193" : "\u2191";', self.sync_src)
        wire = self.wire_src
        # The select change adopts the key's default direction and persists.
        self.assertIn('const sortSel = $cid("beadsSortSelect");', wire)
        self.assertIn('const key = BEAD_SORT_KEYS.indexOf(sortSel.value) >= 0 ? String(sortSel.value) : "priority";', wire)
        self.assertIn("cockpit.sort = { key: key, dir: defaultSortDirForKey(key) };", wire)
        # The dir button flips direction in place.
        self.assertIn('const sortDirBtn = $cid("beadsSortDirBtn");', wire)
        self.assertIn("cockpit.sort = { key: cur.key, dir: cur.dir === \"desc\" ? \"asc\" : \"desc\" };", wire)
        self.assertGreaterEqual(wire.count("saveBeadSortPref(cockpit.sort);"), 2)
        self.assertGreaterEqual(wire.count("syncSortControlUi();"), 3)
        # The boot path syncs the controls before first paint.
        self.assertIn("syncSortControlUi();\n    renderActiveFilterUi();", wire)


class TestFilterPopoverAndChips(unittest.TestCase):
    """Filter popover DOM, collectActiveBeadFilters runtime, chip wiring."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.collect_src = _extract_function(cls.html, "collectActiveBeadFilters")
        cls.render_chips_src = _extract_function(cls.html, "renderActiveFilterUi")
        cls.popover_src = _extract_function(cls.html, "setBeadsFilterPopoverOpen")
        cls.modals_src = _extract_function(cls.html, "closeBeadModals")
        cls.wire_src = _extract_function(cls.html, "wireCockpitAndBeads")

    def test_filter_dom_structure(self):
        html = self.html
        self.assertIn('id="beadsFilterWrap"', html)
        self.assertIn('id="beadsFilterBtn"', html)
        self.assertIn('aria-haspopup="dialog"', html)
        self.assertIn('aria-controls="beadsFilterPopover"', html)
        self.assertIn('id="beadsFilterCountBadge"', html)
        self.assertIn('id="beadsFilterPopover"', html)
        self.assertIn('role="dialog"', html)
        self.assertIn('id="beadsFilterResetBtn"', html)
        self.assertIn('id="beadsPackFilter"', html)
        self.assertIn('id="beadsAgentFilter"', html)
        self.assertIn('id="beadsPriorityFilter"', html)
        self.assertIn('id="beadsGroupByInitBtn"', html)
        self.assertIn('aria-pressed="false"', html)
        self.assertIn('id="beadsActiveFilterChips"', html)
        self.assertIn('aria-label="Active filters"', html)
        # Priority filter offers every level, "0" included.
        for value, label in (
            ("", "All priorities"),
            ("0", "P0 critical"),
            ("1", "P1 high"),
            ("2", "P2 medium"),
            ("3", "P3 low"),
            ("4", "P4 backlog"),
        ):
            self.assertIn('<option value="%s">%s</option>' % (value, label), html)
        # Document order: button (with its badge) -> popover (reset, pack,
        # agent, priority, group) -> everything after the wrap closes.
        btn_at = html.index('id="beadsFilterBtn"')
        badge_at = html.index('id="beadsFilterCountBadge"')
        pop_at = html.index('id="beadsFilterPopover"')
        reset_at = html.index('id="beadsFilterResetBtn"')
        pack_at = html.index('id="beadsPackFilter"')
        agent_at = html.index('id="beadsAgentFilter"')
        pri_at = html.index('id="beadsPriorityFilter"')
        grp_at = html.index('id="beadsGroupByInitBtn"')
        search_at = html.index('id="beadsSearchInput"')
        self.assertLess(btn_at, badge_at)
        self.assertLess(badge_at, pop_at)
        self.assertLess(pop_at, reset_at)
        self.assertLess(reset_at, pack_at)
        self.assertLess(pack_at, agent_at)
        self.assertLess(agent_at, pri_at)
        self.assertLess(pri_at, grp_at)
        self.assertLess(grp_at, search_at)

    def test_collect_active_filters_runtime(self):
        out = json.loads(_run_node(self.collect_src + "\n" + _JS_FILTER_CHIPS,
                                   "wp7oh_filter_chips.js"))
        cases = out["cases"]
        empty = []
        # Nothing / junk state -> no chips.
        for name in ("empty_obj", "empty_state", "null", "str", "pack_empty",
                     "pri_empty", "pri_undef", "pri_null", "group_off",
                     "group_agents"):
            self.assertEqual(cases[name], empty, "case %s" % name)
        # Single-filter chips carry key / k / v exactly.
        self.assertEqual(cases["pack_only"],
                         [{"key": "pack", "k": "Pack", "v": "neon"}])
        self.assertEqual(cases["pack_label"],
                         [{"key": "pack", "k": "Pack", "v": "Neon Pack"}])
        self.assertEqual(cases["agent_named"],
                         [{"key": "agent", "k": "Agent", "v": "wolfe"}])
        self.assertEqual(cases["agent_unassigned"],
                         [{"key": "agent", "k": "Agent", "v": "Unassigned"}])
        self.assertEqual(cases["agent_label"],
                         [{"key": "agent", "k": "Agent", "v": "Nobody"}])
        # "0" is falsy in JS but a valid priority: the chip must survive.
        self.assertEqual(cases["pri_zero"],
                         [{"key": "priority", "k": "Priority", "v": "P0"}])
        self.assertEqual(cases["pri_four"],
                         [{"key": "priority", "k": "Priority", "v": "P4"}])
        # Group chip only outside the agents layout.
        group_chip = {"key": "group", "k": "View", "v": "Grouped by initiative"}
        self.assertEqual(cases["group_board"], [group_chip])
        self.assertEqual(cases["group_dag"], [group_chip])
        # Combined: 4 chips on board/dag layouts, 3 on agents (no group chip).
        combined = cases["combined_board"]
        self.assertEqual(len(combined), 4)
        self.assertEqual([c["key"] for c in combined],
                         ["pack", "agent", "priority", "group"])
        self.assertEqual([c["k"] for c in combined],
                         ["Pack", "Agent", "Priority", "View"])
        self.assertEqual([c["v"] for c in combined],
                         ["neon", "wolfe", "P0", "Grouped by initiative"])
        combined_agents = cases["combined_agents"]
        self.assertEqual(len(combined_agents), 3)
        self.assertEqual([c["key"] for c in combined_agents],
                         ["pack", "agent", "priority"])
        # Labels from the selects override the raw values.
        overridden = cases["labels_override"]
        self.assertEqual([c["v"] for c in overridden],
                         ["Neon Pack", "Wolfe", "P0 critical", "Grouped by initiative"])

    def test_render_active_filter_ui_wiring(self):
        src = self.render_chips_src
        self.assertIn("const chips = collectActiveBeadFilters(cockpit, labels);", src)
        # The badge counts chips and hides itself at zero.
        self.assertIn("badge.textContent = String(chips.length);", src)
        self.assertIn('badge.style.display = chips.length ? "inline-flex" : "none";', src)
        self.assertIn('btn.classList.toggle("has-active", chips.length > 0);', src)
        # Each chip carries a dismiss button keyed by filter, plus Clear all.
        self.assertIn("""data-clear-bead-filter="' + esc(c.key) + '" """, src.rstrip())
        self.assertIn('data-clear-bead-filter="all">Clear all</button>', src)
        self.assertIn("beads-filter-chip-x", src)
        self.assertIn('row.style.display = "none";', src)
        self.assertIn('row.style.display = "flex";', src)

    def test_popover_open_close_wiring(self):
        # setBeadsFilterPopoverOpen toggles hidden + aria-expanded together.
        self.assertIn("pop.hidden = !open;", self.popover_src)
        self.assertIn('btn.setAttribute("aria-expanded", open ? "true" : "false");',
                      self.popover_src)
        wire = self.wire_src
        # The button toggles the popover from its current hidden state.
        self.assertIn('const filterBtn = $cid("beadsFilterBtn");', wire)
        self.assertIn("setBeadsFilterPopoverOpen(Boolean(pop && pop.hidden));", wire)
        # Reset clears every filter field and re-renders the chips.
        self.assertIn('const filterResetBtn = $cid("beadsFilterResetBtn");', wire)
        for needle in ('cockpit.packFilter = "";', 'cockpit.agentFilter = "";',
                       'cockpit.priorityFilter = "";', "cockpit.groupByInitiative = false;"):
            self.assertIn(needle, wire)
        self.assertIn("renderActiveFilterUi();", wire)
        # Chip dismissals: per-filter and Clear all, each resetting its field.
        self.assertIn('const chipsRow = $cid("beadsActiveFilterChips");', wire)
        self.assertIn('xBtn.getAttribute("data-clear-bead-filter")', wire)
        for which in ("pack", "agent", "priority", "group"):
            self.assertIn('if (which === "all" || which === "%s") {' % which, wire)
        # Escape and outside clicks close the popover and any open card menu.
        self.assertIn('document.addEventListener("click", function (ev) {', wire)
        self.assertIn('if (!t.closest(".bead-overflow-wrap")) closeBeadOverflowMenus();', wire)
        self.assertIn('if (!t.closest("#beadsFilterWrap")) setBeadsFilterPopoverOpen(false);', wire)
        self.assertIn('document.addEventListener("keydown", function (ev) {', wire)
        self.assertIn('if (ev.key !== "Escape" && ev.key !== "Esc") return;', wire)
        # closeBeadModals also shuts the popover and card menus.
        modals = self.modals_src
        self.assertIn('for (const mid of ["newBeadModal", "assignBeadModal", "linkBeadPrModal"]) {', modals)
        self.assertIn("if (pop && !pop.hidden) {", modals)
        self.assertIn("setBeadsFilterPopoverOpen(false);", modals)
        self.assertIn("closeBeadOverflowMenus();", modals)


if __name__ == "__main__":
    unittest.main(verbosity=2)