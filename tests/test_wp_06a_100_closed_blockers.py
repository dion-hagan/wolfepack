"""wp-06a.100 — closed dependencies must never surface as active "Blocked By".

When a bead depends on an already-closed bead, every task surface used to keep
showing the finished dep under "Blocked By", making open work look blocked on
completed work. This suite verifies the fix hermetically (no server, no browser):

1. Static hygiene for ``packages/wolfeden/js/beads-blockers.js`` and
   ``js/beads-timeline.js`` (UTF-8 no BOM, LF, ``node --check``), the
   ``index.html`` script-tag order (blockers load before timeline) and the
   completed-deps CSS rules.
2. Node unit tests for every exported helper in beads-blockers.js
   (``isClosedStatus`` / ``partitionBlockers`` / ``getActiveBlockerIds`` /
   ``formatCompletedDepsHtml``), including XSS escaping of chip ids/titles.
3. Timeline integration: ``renderTimelineView`` renders no
   "Blocked by <closed-id>" chip for closed deps (including a stale
   ``eta.blocked_by_ids``) and still renders open/in_progress/unknown deps.
4. #beadShowView + PACK-SITREP wiring: source assertions on the
   ``renderBeadShowPage`` deps card and a Node run of the wp-p47 pure-helper
   fence proving ``buildSitrepCopyText``'s "Blocked By:" line drops closed deps.

No backend change is covered here: ``beads_store`` already filters closed deps
out of ``eta.blocked_by_ids`` (``_open_deps``); this bead is display-layer only.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
BLOCKERS_JS = WOLFEDEN_DIR / "js" / "beads-blockers.js"
TIMELINE_JS = WOLFEDEN_DIR / "js" / "beads-timeline.js"
TMP_DIR = ROOT / ".wolfepack-tmp"

JS_FENCE_START = "// --- Bead Show Page & PACK-SITREP pure helpers (wp-p47) ---"
JS_FENCE_END = "// --- End Bead Show Page & PACK-SITREP pure helpers (wp-p47) ---"

NODE_AVAILABLE = shutil.which("node") is not None


def _run_node(js_source: str, runner_name: str) -> str:
    """Run ``js_source`` with Node.js and return stdout.

    The runner is written to the git-ignored ``.wolfepack-tmp/`` scratch dir
    and unconditionally removed afterwards.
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


def _extract_between(html: str, start_marker: str, end_marker: str) -> str:
    """The verbatim slice from ``start_marker`` through ``end_marker`` inclusive."""
    assert html.count(start_marker) == 1, "marker not unique: %r" % start_marker
    assert html.count(end_marker) == 1, "marker not unique: %r" % end_marker
    start = html.index(start_marker)
    end = html.index(end_marker, start) + len(end_marker)
    return html[start:end]


def _require_stmt(module_path: pathlib.Path, const_name: str | None = None) -> str:
    """A Node ``require`` of *module_path* with forward slashes (Windows-safe).

    beads-blockers.js is UMD: requiring it also sets
    ``globalThis.WolfeDenBeadBlockers`` for beads-timeline.js to pick up.
    """
    stmt = "require(%s);" % json.dumps(str(module_path).replace("\\", "/"))
    if const_name:
        stmt = "const %s = %s" % (const_name, stmt[:-1])
    return stmt


# ---------------------------------------------------------------------------
# 1. Static hygiene
# ---------------------------------------------------------------------------

class TestBlockersStaticHygiene(unittest.TestCase):
    def test_js_files_utf8_no_bom_lf(self):
        for path in (BLOCKERS_JS, TIMELINE_JS):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"),
                             "%s starts with a UTF-8 BOM" % path.name)
            self.assertNotIn(b"\r\n", raw,
                             "%s contains CRLF line endings" % path.name)
            raw.decode("utf-8")  # raises on invalid UTF-8

    @unittest.skipUnless(NODE_AVAILABLE, "node is not installed")
    def test_node_syntax_check(self):
        node = shutil.which("node")
        for path in (BLOCKERS_JS, TIMELINE_JS):
            proc = subprocess.run(
                [node, "--check", str(path)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(
                proc.returncode, 0,
                "%s failed node --check:\n%s" % (path.name, proc.stderr))

    def test_script_tag_loads_blockers_before_timeline(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        blockers_tag = '<script src="/js/beads-blockers.js"></script>'
        timeline_tag = '<script src="/js/beads-timeline.js"></script>'
        self.assertEqual(html.count(blockers_tag), 1)
        self.assertEqual(html.count(timeline_tag), 1)
        self.assertLess(html.index(blockers_tag), html.index(timeline_tag),
                        "beads-blockers.js must load before beads-timeline.js")

    def test_completed_deps_css_rules(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn(".bead-show-dag-completed { opacity: 0.72; }", html)
        self.assertIn(
            ".bead-show-dag-completed .bead-show-dag-chip "
            "{ border-color: var(--tk-border); color: var(--tk-dim); "
            "text-decoration: line-through; }",
            html)

    def test_timeline_uses_blockers_module_first(self):
        src = TIMELINE_JS.read_text(encoding="utf-8")
        self.assertIn("globalThis.WolfeDenBeadBlockers", src)
        self.assertIn("blockers.partitionBlockers(bead, byId).active", src)


# ---------------------------------------------------------------------------
# 2. Module unit tests (Node)
# ---------------------------------------------------------------------------

@unittest.skipUnless(NODE_AVAILABLE, "node is not installed")
class TestBlockersUnitHelpers(unittest.TestCase):
    def _bb(self, body: str, runner_name: str):
        src = _require_stmt(BLOCKERS_JS, "BB") + "\n" + body
        return json.loads(_run_node(src, runner_name))

    def test_exports_and_browser_global(self):
        res = self._bb(
            "console.log(JSON.stringify({\n"
            "  kinds: [typeof BB.isClosedStatus, typeof BB.partitionBlockers,\n"
            "          typeof BB.getActiveBlockerIds, typeof BB.formatCompletedDepsHtml],\n"
            "  globalSet: typeof globalThis.WolfeDenBeadBlockers,\n"
            "  closed: BB.CLOSED_STATUSES,\n"
            "}));",
            "wp06a100_exports.js")
        self.assertEqual(res["kinds"], ["function"] * 4)
        self.assertEqual(res["globalSet"], "object",
                         "UMD require must set globalThis.WolfeDenBeadBlockers")
        self.assertEqual(res["closed"], ["closed", "done", "completed", "resolved"])

    def test_is_closed_status(self):
        res = self._bb(
            "console.log(JSON.stringify({\n"
            "  yes: ['closed', 'done', 'completed', 'resolved'].map(BB.isClosedStatus),\n"
            "  caseTrim: [' CLOSED ', 'Done', '\\tRESOLVED', 'Completed'].map(BB.isClosedStatus),\n"
            "  no: ['open', 'in_progress', 'blocked', 'ready', '', '   ', null,\n"
            "       undefined, 42, {}, []].map(BB.isClosedStatus),\n"
            "}));",
            "wp06a100_is_closed.js")
        self.assertEqual(res["yes"], [True] * 4)
        self.assertEqual(res["caseTrim"], [True] * 4)
        self.assertEqual(res["no"], [False] * 11)

    def test_partition_blockers(self):
        res = self._bb(
            "var byId = {\n"
            "  'wp-kzl.2': {status: 'closed', title: 'Closed dep'},\n"
            "  'wp-x': {status: 'open', title: 'Open dep'},\n"
            "  'wp-y': {status: 'in_progress', title: 'Y dep'},\n"
            "  'a': {status: 'open'},\n"
            "};\n"
            "console.log(JSON.stringify({\n"
            "  allClosed: BB.partitionBlockers(\n"
            "    {id: 'wp-kzl.3', dependencies: [{depends_on_id: 'wp-kzl.2', type: 'blocks', status: 'closed'}]}, {}),\n"
            "  mixed: BB.partitionBlockers(\n"
            "    {id: 'wp-m', dependencies: [{depends_on_id: 'wp-kzl.2', type: 'blocks'}, 'wp-x', {depends_on_id: 'wp-zz'}]}, byId),\n"
            "  unknownStaysActive: BB.partitionBlockers(\n"
            "    {id: 'wp-u', dependencies: ['wp-zz', {issue_id: 'wp-never-loaded'}]}, {}),\n"
            "  dedupe: BB.partitionBlockers(\n"
            "    {id: 'wp-d', dependencies: ['a', 'a', {depends_on_id: 'a'}], deps: ['a'], blocked_by: ['a']}, byId),\n"
            "  parentChildSkipped: BB.partitionBlockers(\n"
            "    {id: 'wp-p', dependencies: [{type: 'parent-child', depends_on_id: 'wp-epic'}]}, {}),\n"
            "  parentIdsSkipped: BB.partitionBlockers(\n"
            "    {id: 'wp-q', parent: 'wp-epic', epic_id: 'wp-e2', dependencies: ['wp-epic', 'wp-e2', 'wp-real']}, {}),\n"
            "  mapById: BB.partitionBlockers(\n"
            "    {id: 'wp-map', dependencies: [{depends_on_id: 'wp-kzl.2'}, 'wp-x']}, new Map(Object.entries(byId))),\n"
            "  stateFallback: BB.partitionBlockers(\n"
            "    {id: 'wp-state', dependencies: [{depends_on_id: 'wp-s1', state: 'done'}, {depends_on_id: 'wp-s2', state: 'OPEN '}]}, {}),\n"
            "  etaSources: BB.partitionBlockers(\n"
            "    {id: 'wp-eta', wolfeden: {eta: {blocked_by_ids: ['wp-kzl.2', 'wp-x']}}, eta: {blocked_by_ids: ['wp-y']}}, byId),\n"
            "  issueIdAndDepType: BB.partitionBlockers(\n"
            "    {id: 'wp-t', dependencies: [{issue_id: 'wp-kzl.2', dep_type: 'blocks'}]}, byId),\n"
            "  blockedByStrings: BB.partitionBlockers(\n"
            "    {id: 'wp-bb', blocked_by: ['wp-kzl.2'], deps: ['wp-y']}, byId),\n"
            "  nullBead: BB.partitionBlockers(null, null),\n"
            "  noDepFields: BB.partitionBlockers({id: 'wp-none'}, byId),\n"
            "}));",
            "wp06a100_partition.js")
        self.assertEqual(res["allClosed"], {"active": [], "completed": ["wp-kzl.2"]})
        self.assertEqual(res["mixed"],
                         {"active": ["wp-x", "wp-zz"], "completed": ["wp-kzl.2"]})
        self.assertEqual(res["unknownStaysActive"],
                         {"active": ["wp-zz", "wp-never-loaded"], "completed": []})
        self.assertEqual(res["dedupe"], {"active": ["a"], "completed": []})
        self.assertEqual(res["parentChildSkipped"], {"active": [], "completed": []})
        self.assertEqual(res["parentIdsSkipped"], {"active": ["wp-real"], "completed": []})
        self.assertEqual(res["mapById"],
                         {"active": ["wp-x"], "completed": ["wp-kzl.2"]})
        self.assertEqual(res["stateFallback"],
                         {"active": ["wp-s2"], "completed": ["wp-s1"]})
        # Source order: top-level eta first, then wolfeden.eta; order preserved.
        self.assertEqual(res["etaSources"],
                         {"active": ["wp-y", "wp-x"], "completed": ["wp-kzl.2"]})
        self.assertEqual(res["issueIdAndDepType"],
                         {"active": [], "completed": ["wp-kzl.2"]})
        self.assertEqual(res["blockedByStrings"],
                         {"active": ["wp-y"], "completed": ["wp-kzl.2"]})
        self.assertEqual(res["nullBead"], {"active": [], "completed": []})
        self.assertEqual(res["noDepFields"], {"active": [], "completed": []})

    def test_get_active_blocker_ids(self):
        res = self._bb(
            "var bead = {id: 'wp-kzl.3', dependencies: ["
            "{depends_on_id: 'wp-kzl.2', status: 'closed'}, 'wp-x']};\n"
            "var part = BB.partitionBlockers(bead, {});\n"
            "console.log(JSON.stringify({\n"
            "  active: BB.getActiveBlockerIds(bead, {}),\n"
            "  consistent: JSON.stringify(part.active) === JSON.stringify(BB.getActiveBlockerIds(bead, {})),\n"
            "  nullSafe: BB.getActiveBlockerIds(null, null),\n"
            "}));",
            "wp06a100_active_ids.js")
        self.assertEqual(res["active"], ["wp-x"])
        self.assertTrue(res["consistent"])
        self.assertEqual(res["nullSafe"], [])

    def test_format_completed_deps_html(self):
        evil_id = '<img src=x onerror=alert(1)>'
        evil_name = '"><script>alert(2)</script>'
        body = (
            "console.log(JSON.stringify({\n"
            "  empty: [BB.formatCompletedDepsHtml([]), BB.formatCompletedDepsHtml(null),\n"
            "          BB.formatCompletedDepsHtml(['', '   '])],\n"
            "  basic: BB.formatCompletedDepsHtml(['wp-kzl.2']),\n"
            "  objects: BB.formatCompletedDepsHtml([{id: 'abc-123-def', shortUuid: '123-def', displayName: 'Closed Thing'}]),\n"
            "  xss: BB.formatCompletedDepsHtml([{id: %s, displayName: %s}]),\n"
            "  dedupe: BB.formatCompletedDepsHtml(['a', 'a', {id: 'a'}]),\n"
            "  opts: BB.formatCompletedDepsHtml(['b1'], {attr: 'data-focus-bead', label: '<b>Done</b>'}),\n"
            "}));" % (json.dumps(evil_id), json.dumps(evil_name)))
        res = self._bb(body, "wp06a100_completed_html.js")
        self.assertEqual(res["empty"], ["", "", ""])
        basic = res["basic"]
        self.assertIn('class="bead-show-dag-row bead-show-dag-completed"', basic)
        self.assertIn(">Completed deps<", basic)
        self.assertIn("&#10003;", basic)
        self.assertIn('data-show-dep-bead="wp-kzl.2"', basic)
        self.assertIn("&#10003; kzl.2</button>", basic)
        self.assertIn('title="wp-kzl.2 (closed)"', basic)
        objects = res["objects"]
        self.assertIn('data-show-dep-bead="abc-123-def"', objects)
        self.assertIn("Closed Thing (closed)", objects)
        self.assertIn("&#10003; 123-def</button>", objects)
        xss = res["xss"]
        self.assertNotIn("<img", xss)
        self.assertNotIn("<script", xss)
        self.assertIn("&lt;img", xss)
        self.assertIn("&lt;script&gt;", xss)
        self.assertEqual(res["dedupe"].count('data-show-dep-bead="a"'), 1)
        opts = res["opts"]
        self.assertIn('data-focus-bead="b1"', opts)
        self.assertIn("&lt;b&gt;Done&lt;/b&gt;", opts)
        self.assertNotIn("data-show-dep-bead", opts)


# ---------------------------------------------------------------------------
# 3. Timeline integration (mini-DOM shim; the repo has no jsdom)
# ---------------------------------------------------------------------------

# Minimal container surface for renderTimelineView: attribute store, event
# capture, and an innerHTML setter that records the rendered markup.
_SHIM_JS = r"""
function makeContainer() {
  var el = {
    _attrs: {}, _listeners: {}, _html: "",
    getAttribute: function (k) {
      return Object.prototype.hasOwnProperty.call(el._attrs, k) ? el._attrs[k] : null;
    },
    setAttribute: function (k, v) { el._attrs[k] = String(v); },
    addEventListener: function (t, fn) {
      (el._listeners[t] = el._listeners[t] || []).push(fn);
    },
    contains: function () { return false; },
    querySelector: function () { return null; },
  };
  Object.defineProperty(el, "innerHTML", {
    set: function (v) { el._html = String(v); },
    get: function () { return el._html; },
  });
  return el;
}
var SUMMARY = {
  current_betas: 2, what_if_betas: 3, horizon_min: 60,
  current_finish_utc: "2026-12-31T18:00:00Z",
  what_if_finish_utc: "2026-12-31T17:00:00Z",
  total_pull_forward_min: 0, calibration_samples: 0,
  calibration_ratio: null, critical_path_ids: [],
};
function render(bead, byId) {
  var container = makeContainer();
  TL.renderTimelineView(container, {beads: [bead], byId: byId, summary: SUMMARY});
  return container.innerHTML;
}
"""


@unittest.skipUnless(NODE_AVAILABLE, "node is not installed")
class TestTimelineIntegration(unittest.TestCase):
    def _run(self, body: str, runner_name: str):
        src = (
            _require_stmt(BLOCKERS_JS)
            + _require_stmt(TIMELINE_JS, "TL")
            + _SHIM_JS + body
        )
        return json.loads(_run_node(src, runner_name))

    def test_closed_dep_renders_no_blocked_by_chip(self):
        res = self._run(
            "var bead = {id: 'wp-kzl.3', title: 'Consumer bead', status: 'open',\n"
            "  dependencies: [{depends_on_id: 'wp-kzl.2', type: 'blocks', status: 'closed'}]};\n"
            "var byId = {'wp-kzl.2': {status: 'closed', title: 'Closed dep'},\n"
            "            'wp-kzl.3': bead};\n"
            "var html = render(bead, byId);\n"
            "console.log(JSON.stringify({html: html}));",
            "wp06a100_timeline_closed.js")
        html = res["html"]
        self.assertIn('data-bead-id="wp-kzl.3"', html, "active bead row must render")
        self.assertNotIn("Blocked by wp-kzl.2", html)
        self.assertNotIn("btl-dep-chip", html)

    def test_open_and_in_progress_deps_still_render_chips(self):
        res = self._run(
            "var beadA = {id: 'wp-a.3', title: 'A', status: 'in_progress',\n"
            "  dependencies: [{depends_on_id: 'wp-a.2', type: 'blocks', status: 'open'}]};\n"
            "var beadB = {id: 'wp-b.3', title: 'B', status: 'open',\n"
            "  dependencies: [{depends_on_id: 'wp-b.2', status: 'in_progress'}]};\n"
            "var byId = {'wp-a.2': {status: 'open'}, 'wp-b.2': {status: 'in_progress'}};\n"
            "console.log(JSON.stringify({\n"
            "  a: render(beadA, byId),\n"
            "  b: render(beadB, byId),\n"
            "}));",
            "wp06a100_timeline_open.js")
        self.assertIn("Blocked by wp-a.2", res["a"])
        self.assertIn('data-focus-bead="wp-a.2"', res["a"])
        self.assertIn("Blocked by wp-b.2", res["b"])

    def test_stale_eta_blocked_by_ids_are_filtered(self):
        # The old eta early-return path rendered eta.blocked_by_ids verbatim;
        # a stale server payload with a closed id must no longer produce a chip.
        res = self._run(
            "var bead = {id: 'wp-eta.3', title: 'Eta bead', status: 'open',\n"
            "  dependencies: [],\n"
            "  wolfeden: {eta: {blocked_by_ids: ['wp-eta.2'], schedule_state: 'queued',\n"
            "    duration_min: 30, current_finish_utc: '2026-12-31T18:00:00Z'}}};\n"
            "var byId = {'wp-eta.2': {status: 'closed', title: 'Closed'}};\n"
            "var html = render(bead, byId);\n"
            "console.log(JSON.stringify({html: html}));",
            "wp06a100_timeline_eta.js")
        html = res["html"]
        self.assertIn('data-bead-id="wp-eta.3"', html)
        self.assertNotIn("Blocked by wp-eta.2", html)
        self.assertNotIn("btl-dep-chip", html)

    def test_unknown_dep_stays_active_conservatively(self):
        res = self._run(
            "var bead = {id: 'wp-unk.3', title: 'Unk', status: 'open',\n"
            "  dependencies: ['wp-unk-missing']};\n"
            "var html = render(bead, {});\n"
            "console.log(JSON.stringify({html: html}));",
            "wp06a100_timeline_unknown.js")
        self.assertIn("Blocked by wp-unk-missing", res["html"])


# ---------------------------------------------------------------------------
# 4. #beadShowView / DAG / card / sitrep wiring (source assertions)
# ---------------------------------------------------------------------------

class TestBeadShowAndCardWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_render_bead_show_page_active_only_wiring(self):
        html = self.html
        self.assertEqual(
            html.count("const activeDeps = deps.filter((d) => !d.resolved);"), 1)
        self.assertIn("if (activeDeps.length) {", html)
        self.assertIn("for (const d of activeDeps) {", html)
        self.assertEqual(
            html.count(
                "depsInner += bbBlockers.formatCompletedDepsHtml("
                "deps.filter((d) => d.resolved));"),
            1)
        # The completed-deps row renders between the "Blocked by" row and the
        # "Unblocks" row; "None" stays the empty-state marker for active deps.
        i_blocked = html.index('bead-show-dag-label">Blocked by</span>')
        i_completed = html.index("formatCompletedDepsHtml(deps.filter")
        i_unblocks = html.index('bead-show-dag-label">Unblocks</span>')
        self.assertLess(i_blocked, i_completed)
        self.assertLess(i_completed, i_unblocks)
        self.assertIn("""depsInner += '<span class="sitrep-empty">None</span>';""",
                      html)

    def test_card_and_dag_call_sites_use_active_only(self):
        html = self.html
        self.assertIn("bbBlockers.getActiveBlockerIds(bead, null).length", html)
        self.assertIn("beadBlockingDeps(bead, byId).filter((d) => !d.resolved)", html)
        self.assertIn("beadBlockingDeps(b, byId).filter((d) => !d.resolved)", html)

    def test_sitrep_fence_contains_closed_filter(self):
        slice_src = _extract_between(self.html, JS_FENCE_START, JS_FENCE_END)
        self.assertIn("wp-06a.100: closed deps are not active blockers", slice_src)
        for status in ("closed", "done", "completed", "resolved"):
            self.assertIn('depStatus === "%s"' % status, slice_src)


# ---------------------------------------------------------------------------
# 5. PACK-SITREP copy text (wp-p47 fence run in Node)
# ---------------------------------------------------------------------------

@unittest.skipUnless(NODE_AVAILABLE, "node is not installed")
class TestSitrepFenceExecution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.slice_src = _extract_between(
            INDEX_HTML.read_text(encoding="utf-8"), JS_FENCE_START, JS_FENCE_END)

    def _run(self, harness: str, runner_name: str):
        return json.loads(
            _run_node(self.slice_src + "\n" + harness, runner_name))

    def test_blocked_by_line_drops_closed_deps(self):
        harness = r"""
var bead = {
  id: "wp-kzl.3", title: "Consumer", status: "open",
  created_at: "2026-12-20T00:00:00Z", updated_at: "2026-12-21T00:00:00Z",
  dependencies: [{type: "blocks", depends_on_id: "wp-closed"}],
  deps: ["wp-active", "wp-resolved", "wp-done", "wp-completed", "wp-unknown"],
  blocked_by: ["wp-closed"],
};
var byId = {
  "wp-closed": {status: "closed", title: "Closed Blocker"},
  "wp-active": {status: "open", title: "Active Blocker"},
  "wp-resolved": {status: "resolved", title: "Resolved Blocker"},
  "wp-done": {status: "done", title: "Done Blocker"},
  "wp-completed": {status: "completed", title: "Completed Blocker"},
  "wp-unknown": {title: "Unknown Blocker"},
};
var text = buildSitrepCopyText(bead, byId);
var lines = text.split("\n");
var blockedLine = lines.filter(function (l) { return l.indexOf("Blocked By:") === 0; })[0] || "";
var bead2 = {
  id: "wp-all.3", title: "All deps closed", status: "open",
  created_at: "2026-12-20T00:00:00Z", updated_at: "2026-12-21T00:00:00Z",
  dependencies: [{depends_on_id: "wp-all.2", status: "closed"}],
};
var text2 = buildSitrepCopyText(bead2, {"wp-all.2": {status: "closed"}});
var blocked2 = text2.split("\n").filter(function (l) {
  return l.indexOf("Blocked By:") === 0; })[0] || "";
console.log(JSON.stringify({blocked: blockedLine, blocked2: blocked2}));
"""
        res = self._run(harness, "wp06a100_sitrep.js")
        blocked = res["blocked"]
        self.assertIn("Active Blocker", blocked)
        # Unknown status stays active (conservative).
        self.assertIn("Unknown Blocker", blocked)
        for gone in ("Closed Blocker", "Resolved Blocker", "Done Blocker",
                     "Completed Blocker"):
            self.assertNotIn(gone, blocked)
        self.assertNotIn("wp-closed", blocked)
        # Every dep closed → the em-dash empty state, not a stale list.
        self.assertEqual(res["blocked2"], "Blocked By: —")


if __name__ == "__main__":
    unittest.main()