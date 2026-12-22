"""Hermetic regression tests for the Pack domain-Alpha roster (wp-bl9.3).

Covers:
  * file hygiene (LF, no BOM), the module export surface, the DOM-safe /
    host-owned invariants (no innerHTML, no fetch, no embedded CSS),
  * the token-only CSS contract (zero hardcoded colors) and the responsive
    blocks (820px tablet / 640px phone),
  * module pure logic under Node: seat normalization mirrors of projects.py
    (canonical label_affinity incl [] over the labels alias, handle/domain/
    label/thread/stack normalization), default resolution (registered
    default -> legacy lead mirror -> first seat, role never participates),
    the legacy lead fallback, the atomic save body (never model_stack_id),
    strict duplicate/default validation, project+pack thread scoping and
    save-result classification,
  * mount flows under a Node fake-DOM harness: canEdit fail-closed,
    default-first read-only rendering (badge, chips, stack read-only, thread
    status + Open, unknown bindings), edit/add/remove with the
    replacement-default guard, scoped thread picker with unknown-binding and
    null support, save success updating from the returned pack only, save
    errors preserving the draft and focusing the error, cancel, the 16-seat
    cap, mount guards and destroy cleanup,
  * the static routes serving the new /js and /css names (fake handler, no
    server).

Hermeticity: no test touches the live WolfeDen state, a real server, or git
mutations. Node runners live under temp dirs. Synthetic fixtures only.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
ROSTER_JS = WOLFEDEN_DIR / "js" / "pack-alpha-roster.js"
ROSTER_CSS = WOLFEDEN_DIR / "css" / "pack-alpha-roster.css"


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _media_blocks(css: str, query_fragment: str) -> str:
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
        body = css[brace + 1: cur - 1]
        if query_fragment in header:
            out.append(body)
        idx = cur
    return "\n".join(out)


def _run_node_bundle(files: dict[str, str], entry_name: str, *extra_args: str, timeout: int = 90):
    """Write ``files`` into one temp dir and run ``node <entry> <extra_args>``.

    Returns the CompletedProcess. Raises SkipTest when node is unavailable.
    Extra arg values that are keys of ``files`` are resolved to their temp path
    by the caller before invoking this helper.
    """
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available on PATH")
    tmpdir = tempfile.mkdtemp(prefix="wd-pack-alpha-roster-")
    paths = {}
    for name, content in files.items():
        p = pathlib.Path(tmpdir) / name
        p.write_bytes(content.replace("\r\n", "\n").encode("utf-8"))
        paths[name] = str(p)
    args = [paths.get(a, a) for a in extra_args]
    return subprocess.run(
        [node, paths[entry_name], *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# --- module loader shared by the Node runners ---------------------------------

_JS_LOADER = r"""
const fs = require("fs");
const MODULE_PATH = process.argv[2];
const SRC = fs.readFileSync(MODULE_PATH, "utf8");

function makeEl(tag) {
  const el = {
    tagName: String(tag).toLowerCase(),
    children: [], parentNode: null, attrs: {}, listeners: [],
    style: {}, disabled: false, value: "", textContent: "", id: "", type: "",
    name: "", checked: false, hidden: false,
    _classes: new Set(),
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null;
      return c;
    },
    addEventListener(t, h) { this.listeners.push({ t: t, h: h }); },
    removeEventListener(t, h) { this.listeners = this.listeners.filter(function (x) { return !(x.t === t && x.h === h); }); },
    focus() { if (fakeDoc) fakeDoc.activeElement = this; },
    dispatch(type, extra) {
      const ev = Object.assign({
        type: type, target: this, _pd: false, _stopped: false,
        preventDefault: function () { this._pd = true; },
        stopPropagation: function () { this._stopped = true; },
      }, extra || {});
      for (const l of this.listeners.slice()) { if (l.t === type) l.h(ev); }
      return ev;
    },
  };
  el.classList = {
    add: function () { for (const c of arguments) el._classes.add(c); },
    remove: function () { for (const c of arguments) el._classes.delete(c); },
    toggle: function (c, force) {
      const has = el._classes.has(c);
      const want = (force === undefined) ? !has : !!force;
      if (want) el._classes.add(c); else el._classes.delete(c);
      return want;
    },
    contains: function (c) { return el._classes.has(c); },
  };
  return el;
}

let fakeDoc = null;

function makeFakeDoc() {
  const body = makeEl("body");
  const head = makeEl("head");
  const doc = {
    body: body, head: head, activeElement: null, _handlers: {},
    createElement: function (tag) { return makeEl(tag); },
    contains: function (n) {
      if (!n) return false;
      if (n === body || n === head) return true;
      let cur = n;
      while (cur && cur.parentNode) {
        cur = cur.parentNode;
        if (cur === body || cur === head) return true;
      }
      return false;
    },
  };
  return doc;
}

function loadModule() {
  const doc = makeFakeDoc();
  fakeDoc = doc;
  globalThis.window = globalThis;
  globalThis.document = doc;
  new Function(SRC)();
  return { api: globalThis.WolfePackAlphaRoster, doc: doc };
}

function findByClass(root, cls) {
  const out = [];
  (function walk(n) {
    for (const c of (n.children || [])) {
      if (c._classes && c._classes.has(cls)) out.push(c);
      walk(c);
    }
  })(root);
  return out;
}

function tick() { return new Promise(function (r) { setImmediate(r); }); }

function ok(cond, msg) { if (!cond) throw new Error("FAIL: " + msg); }

globalThis.__harness = { loadModule: loadModule, findByClass: findByClass, tick: tick, ok: ok, makeEl: makeEl };
"""
# --- 1. files ----------------------------------------------------------------


class TestPackAlphaRosterFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js_raw = ROSTER_JS.read_bytes()
        cls.css_raw = ROSTER_CSS.read_bytes()
        cls.js = cls.js_raw.decode("utf-8")
        cls.css = cls.css_raw.decode("utf-8")

    def test_files_use_lf_and_no_bom(self) -> None:
        for path, raw in [(ROSTER_JS, self.js_raw), (ROSTER_CSS, self.css_raw)]:
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_js_exports_public_api(self) -> None:
        self.assertIn("global.WolfePackAlphaRoster = {", self.js)
        for member in ("mount", "MAX_SEATS", "VALID_ROLES", "handleCore", "isValidHandle",
                       "normalizeDomain", "normalizeRole", "normalizeLabelList",
                       "normalizeThreadId", "normalizeStackId", "seatLabels", "readSeats",
                       "resolveDefaultHandle", "legacyFallbackSeat", "effectiveSeats",
                       "buildSaveBody", "validateDraft", "sessionThreadId", "threadInScope",
                       "threadDisplay", "classifySaveResult"):
            self.assertIn(member + ":", self.js, f"module must export {member}")

    def test_js_is_dom_safe_and_host_owned(self) -> None:
        # DOM-safe text only; the host owns the PATCH request, auth and state
        # refresh — the module never fetches and never embeds CSS.
        for gone in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                     "fetch(", "XMLHttpRequest", "CSS_TEXT", "ensureCss"):
            self.assertNotIn(gone, self.js, f"module must not contain {gone!r}")

    def test_css_is_token_only(self) -> None:
        hexes = set(re.findall(r"#[0-9a-fA-F]{3,8}", self.css))
        self.assertEqual(hexes, set(), f"roster CSS must use tokens only, found: {sorted(hexes)}")
        for token in ("var(--surface)", "var(--text)", "var(--muted)", "var(--dim)",
                      "var(--border)", "var(--border-strong)", "var(--claude)",
                      "var(--danger)", "var(--bg)"):
            self.assertIn(token, self.css, f"CSS must reference {token}")
        self.assertNotIn("rgba(", self.css)

    def test_responsive_blocks(self) -> None:
        tablet = _media_blocks(self.css, "820px")
        phone = _media_blocks(self.css, "640px")
        self.assertIn("min-height: 40px", tablet)
        self.assertIn("grid-template-columns: repeat(2", tablet)
        self.assertIn("min-height: 44px", phone)
        self.assertIn("font-size: 16px", phone)
        self.assertIn("flex-direction: column-reverse", phone)
        self.assertIn("grid-template-columns: 1fr", phone)


# --- 2. pure logic under Node ---------------------------------------------------

_PURE_RUNNER = r"""
require("./loader.js");
const H = globalThis.__harness;
const { loadModule, ok } = H;
const M = loadModule().api;

// --- handle / domain / role / label / thread / stack normalization -----------
ok(M.handleCore("  @Neon ") === "neon", "handleCore strips @, trims, lowercases");
ok(M.handleCore("@UI Docs") === "ui docs", "handleCore keeps inner spacing for display");
ok(M.isValidHandle("@Neon") === true, "@Neon is a valid handle");
ok(M.isValidHandle("neon") === true, "bare lowercase is valid");
ok(M.isValidHandle("UI Docs") === false, "space makes it invalid");
ok(M.isValidHandle("-neon") === false, "leading dash invalid");
ok(M.isValidHandle("a".repeat(24)) === true, "24 chars valid");
ok(M.isValidHandle("a".repeat(25)) === false, "25 chars invalid");

ok(M.normalizeDomain("UI Docs!!") === "ui-docs", "domain slugifies");
ok(M.normalizeDomain("  ") === "", "blank domain stays blank");
ok(M.normalizeDomain(null) === "", "null domain stays blank");
ok(M.normalizeDomain("a".repeat(70)).length === 64, "domain capped at 64");
ok(M.normalizeRole("LEAD") === "lead", "role case-insensitive");
ok(M.normalizeRole("wizard") === "alpha", "unknown role coerces to alpha");
ok(M.normalizeRole("") === "alpha", "blank role is alpha");
ok(M.normalizeRole(undefined) === "alpha", "missing role is alpha");

ok(JSON.stringify(M.normalizeLabelList("a, B ,a")) === '["a","b"]', "labels dedupe + lowercase");
ok(M.normalizeLabelList("x".repeat(70))[0].length === 64, "label truncated to 64");
var many = [];
for (var i = 0; i < 40; i++) many.push("L" + i);
ok(M.normalizeLabelList(many).length === 32, "max 32 labels");
ok(JSON.stringify(M.normalizeLabelList("ui,docs")) === '["ui","docs"]', "comma string splits");
ok(JSON.stringify(M.normalizeLabelList([])) === "[]", "empty list stays empty");

ok(M.normalizeThreadId("  t-1 ") === "t-1", "thread trimmed");
ok(M.normalizeThreadId("") === null, "blank thread is null");
ok(M.normalizeThreadId(null) === null, "null thread is null");
ok(M.normalizeThreadId("t".repeat(300)).length === 240, "thread capped at 240");

ok(M.normalizeStackId("claude") === "claude", "stack passthrough");
ok(M.normalizeStackId("") === "claude", "blank stack defaults");
ok(M.normalizeStackId("bad stack!") === "claude", "invalid stack defaults");

// --- canonical label_affinity wins; labels is the legacy alias ---------------
ok(JSON.stringify(M.seatLabels({label_affinity: ["ui"], labels: ["docs"]})) === '["ui"]',
   "canonical label_affinity wins");
ok(JSON.stringify(M.seatLabels({label_affinity: [], labels: ["docs"]})) === "[]",
   "empty canonical list wins over legacy labels");
ok(JSON.stringify(M.seatLabels({labels: ["docs"]})) === '["docs"]',
   "labels alias read when label_affinity absent");
ok(JSON.stringify(M.seatLabels({label_affinity: null, labels: ["docs"]})) === '["docs"]',
   "null label_affinity falls back to labels alias");
ok(JSON.stringify(M.seatLabels({})) === "[]", "no affinity fields -> []");

// --- readSeats -----------------------------------------------------------------
var pack = {
  model_stack_id: "claude",
  domain_alphas: [
    {handle: "@Atlas", domain: "Backend", label_affinity: ["Backend"], thread_id: "t1", role: "beta"},
    {handle: "", domain: "x"},                        // handleless: skipped
    {handle: "atlas", thread_id: "t2"},               // duplicate handle: skipped
    {handle: "neon", domain: "ui", labels: ["docs"], thread_id: "t1", role: "alpha"}, // dup thread: skipped
    {handle: "pup1", role: "pup", thread_id: null},
  ],
};
var seats = M.readSeats(pack);
ok(seats.length === 2, "handleless/duplicate rows skipped, got " + seats.length);
ok(seats[0].handle === "atlas" && seats[0].domain === "backend", "seat 1 normalized");
ok(JSON.stringify(seats[0].label_affinity) === '["backend"]', "seat 1 canonical labels");
ok(seats[1].handle === "pup1" && seats[1].role === "pup", "seat 2 kept");
ok(seats[1].thread_id === null, "null thread stays null");
ok(seats[0].model_stack_id === "claude", "seat stack falls back to pack stack");
var capped = {model_stack_id: "claude", domain_alphas: []};
for (var c = 0; c < 20; c++) capped.domain_alphas.push({handle: "h" + c, thread_id: "t" + c});
ok(M.readSeats(capped).length === 16, "read caps at 16 seats");
ok(M.readSeats(null).length === 0, "null pack -> []");

// --- default resolution: declared -> legacy lead -> first; role never matters --
var s2 = [{handle: "a", role: "lead"}, {handle: "b", role: "alpha"}];
ok(M.resolveDefaultHandle("", "", s2) === "a", "first registered seat is default");
ok(M.resolveDefaultHandle("@B", "", s2) === "b", "declared default wins over order");
ok(M.resolveDefaultHandle("zzz", "b", s2) === "b", "unregistered declared falls to lead mirror");
ok(M.resolveDefaultHandle("", "lead-a", s2) === "a", "lead mirror resolves");
ok(M.resolveDefaultHandle("", "", []) === "", "no seats -> ''");
ok(M.resolveDefaultHandle(null, null, null) === "", "null seats -> ''");

// --- legacy fallback -------------------------------------------------------------
var legacy = M.legacyFallbackSeat({lead_alpha_handle: "guy", lead_thread_id: "t-guy", model_stack_id: "claude"});
ok(legacy && legacy.handle === "guy" && legacy.is_default === true && legacy.legacy === true,
   "legacy seat derived from lead fields");
var legacy2 = M.legacyFallbackSeat({lead_alpha_handle: "guy", model_stack_id: "claude"});
ok(legacy2 && legacy2.handle === "guy" && legacy2.thread_id === null, "lead handle alone derives a seat");
ok(M.legacyFallbackSeat({}) === null, "no lead fields -> null");
ok(M.legacyFallbackSeat(null) === null, "null pack -> null");

// --- effectiveSeats: default-first ordering ---------------------------------------
var p3 = {
  model_stack_id: "claude", lead_alpha_handle: "atlas", default_alpha: "neon",
  domain_alphas: [
    {handle: "atlas", thread_id: "t1"},
    {handle: "neon", thread_id: "t2"},
    {handle: "pup1"},
  ],
};
var eff = M.effectiveSeats(p3);
ok(eff.length === 3 && eff[0].handle === "neon" && eff[0].is_default, "default first");
ok(eff[1].handle === "atlas" && eff[2].handle === "pup1", "registration order preserved after default");
var eff2 = M.effectiveSeats({model_stack_id: "claude", lead_alpha_handle: "guy", lead_thread_id: "t"});
ok(eff2.length === 1 && eff2[0].legacy === true, "seatless pack falls back to legacy lead");
ok(M.effectiveSeats({}).length === 0, "empty pack -> []");

// --- buildSaveBody -------------------------------------------------------------------
var rows = [
  {handle: "@Atlas", domain: "Backend", label_affinity: "ui, docs", thread_id: "", role: "beta"},
  {handle: "neon", domain: "", label_affinity: [], thread_id: "t2", role: "alpha"},
];
var body = M.buildSaveBody(rows, "neon");
ok(body.default_alpha === "neon", "default_alpha is the chosen handle");
ok(body.domain_alphas.length === 2, "all seats in the body");
ok(body.domain_alphas[0].handle === "atlas", "handle normalized");
ok(body.domain_alphas[0].domain === "backend", "domain normalized");
ok(JSON.stringify(body.domain_alphas[0].label_affinity) === '["ui","docs"]', "labels normalized");
ok(body.domain_alphas[0].thread_id === null, "blank thread -> null");
ok(JSON.stringify(Object.keys(body.domain_alphas[0]).sort()) ===
   JSON.stringify(["domain", "handle", "label_affinity", "role", "thread_id"]),
   "seat keys are exactly the five writable fields");
ok(JSON.stringify(body).indexOf("model_stack_id") === -1, "body never carries model_stack_id");
var body2 = M.buildSaveBody([], "x");
ok(body2.default_alpha === null && body2.domain_alphas.length === 0, "empty body allowed");
var body3 = M.buildSaveBody(rows, "not-a-seat");
ok(body3.default_alpha === "atlas", "unresolved default falls back to first seat");

// --- validateDraft ----------------------------------------------------------------------
function dupCheck(rowsIn, def) { return M.validateDraft(rowsIn, def); }
ok(dupCheck(rows, "atlas").ok === true, "clean draft validates");
ok(dupCheck([], "").ok === true, "empty draft validates");
ok(dupCheck([{handle: "a", domain: "!!!"}], "a").errors.some(function (e) { return e.field === "domain"; }), "punctuation-only domain rejected");
var v1 = dupCheck([{handle: ""}, {handle: "b"}], "b");
ok(!v1.ok && v1.errors[0].field === "handle" && v1.errors[0].rowIndex === 0, "missing handle flagged on its row");
var v2 = dupCheck([{handle: "UI Docs"}, {handle: "b"}], "b");
ok(!v2.ok && v2.errors[0].field === "handle", "invalid handle flagged");
var v3 = dupCheck([{handle: "same"}, {handle: "@SAME"}], "same");
ok(!v3.ok && v3.errors.some(function (e) { return e.field === "handle" && e.message.indexOf("Duplicate") >= 0; }),
   "duplicate handle flagged (case/@ insensitive)");
var v4 = dupCheck([{handle: "a", thread_id: "tX"}, {handle: "b", thread_id: " tX "}], "a");
ok(!v4.ok && v4.errors.some(function (e) { return e.field === "thread"; }), "duplicate thread flagged");
var v5 = dupCheck([{handle: "a"}], "");
ok(!v5.ok && v5.errors.some(function (e) { return e.field === "default"; }), "missing default flagged");
var v6 = dupCheck([{handle: "a"}, {handle: "b"}], "ghost");
ok(!v6.ok && v6.errors.some(function (e) { return e.field === "default"; }), "default must be a registered seat");
var big = [];
for (var b = 0; b < 17; b++) big.push({handle: "h" + b, thread_id: "t" + b});
var v7 = dupCheck(big, "h0");
ok(!v7.ok && v7.errors.some(function (e) { return e.field === "count"; }), "17 seats over cap flagged");

// --- thread scoping ------------------------------------------------------------------------
var project = {id: "proj_acme", thread_packs: {"t-atlas": "pack_neon", "t-lost": "pack_gone"}};
var npack = {id: "pack_neon"};
ok(M.threadInScope({id: "t-atlas"}, project, npack) === true, "pack-attributed thread in scope");
ok(M.threadInScope({id: "t-lost"}, project, npack) === false, "other-pack thread out of scope");
ok(M.threadInScope({id: "t-unattrib", project_id: "proj_acme"}, project, npack) === true,
   "unattributed session of this project in scope");
ok(M.threadInScope({id: "t-unattrib", project_id: "other"}, project, npack) === false,
   "other-project unattributed session out of scope");
ok(M.threadInScope({id: "t-x", pack_id: "pack_neon"}, {id: "p"}, npack) === true,
   "sess.pack_id attribution counts");
ok(M.threadInScope({id: ""}, project, npack) === false, "handleless session never in scope");
ok(M.threadInScope({id: "t-any"}, null, npack) === true, "no project context degrades open");
ok(M.sessionThreadId({id: " t1 "}) === "t1", "sessionThreadId trims");
ok(M.sessionThreadId({thread_id: "t2"}) === "t2", "sessionThreadId tolerates thread_id key");

// --- threadDisplay --------------------------------------------------------------------------
var sessions = [{id: "t1", title: "One", status: "running"}];
ok(M.threadDisplay("", sessions).text === "no thread", "no binding");
ok(M.threadDisplay("t9", sessions).text === "unknown thread", "unknown binding");
ok(M.threadDisplay("t1", sessions).text === "running", "known status");
ok(M.threadDisplay("t1", [{id: "t1", title: "One"}]).text === "connected", "statusless session");

// --- classifySaveResult ------------------------------------------------------------------------
ok(M.classifySaveResult({ok: true, pack: {id: "p"}}).ok === true, "patch response with pack");
var err1 = M.classifySaveResult(new Error("boom"));
ok(!err1.ok && err1.message === "boom", "Error -> failure with message");
var err2 = M.classifySaveResult({error: "dup handle"});
ok(!err2.ok && err2.message === "dup handle", "{error} -> failure");
var err3 = M.classifySaveResult({ok: false});
ok(!err3.ok, "ok:false -> failure");
var err4 = M.classifySaveResult({ok: true});
ok(!err4.ok && err4.message.indexOf("no authoritative pack") >= 0, "packless success -> failure");
var err5 = M.classifySaveResult("server said no");
ok(!err5.ok && err5.message === "server said no", "bare string rejection -> failure with message");
ok(!M.classifySaveResult(null).ok, "null -> failure");

console.log("PASS");
"""
_DOM_RUNNER = r"""
require("./loader.js");
const H = globalThis.__harness;
const { loadModule, findByClass, tick, ok, makeEl } = H;

function fixture() {
  var pack = {
    id: "pack_neon", slug: "neon", name: "Neon", model_stack_id: "claude",
    lead_alpha_handle: "neon", lead_thread_id: "t-lead",
    domain_alphas: [
      {handle: "atlas", domain: "backend", label_affinity: ["backend"], labels: ["backend"],
       thread_id: "t-atlas", model_stack_id: "claude", role: "beta"},
      {handle: "neon", domain: "ui", label_affinity: ["ui", "docs"], labels: ["ui", "docs"],
       thread_id: "t-lead", model_stack_id: "claude", role: "alpha"},
    ],
    default_alpha: "neon",
  };
  var project = {
    id: "proj_acme",
    thread_packs: {"t-atlas": "pack_neon", "t-lead": "pack_neon", "t-lost": "pack_gone"},
  };
  var sessions = [
    {id: "t-atlas", title: "Atlas", status: "running", project_id: "proj_acme"},
    {id: "t-lead", title: "Neon Lead", status: "idle", project_id: "proj_acme"},
    {id: "t-lost", title: "Lost Pack", status: "running", project_id: "proj_other", pack_id: "pack_gone"},
    {id: "t-unattrib", title: "Unattributed", status: "idle", project_id: "proj_acme"},
  ];
  return {pack: pack, project: project, sessions: sessions};
}

function textOf(root) {
  var out = "";
  (function walk(n) {
    if (n.textContent) out += n.textContent + "\n";
    for (const c of (n.children || [])) walk(c);
  })(root);
  return out;
}

(async function () {
  const M0 = loadModule();
  const api = M0.api;
  const doc = M0.doc;

  // --- read-only render, default-first --------------------------------------
  var f = fixture();
  var opened = [];
  var container = makeEl("div");
  var h = api.mount(container, {
    project: f.project, pack: f.pack, sessions: f.sessions,
    canEdit: false, onSave: function () { throw new Error("read-only mount"); },
    onOpenThread: function (tid) { opened.push(tid); },
  });
  ok(h && typeof h.destroy === "function", "mount returns {destroy}");
  var rows = findByClass(container, "wd-par-row");
  ok(rows.length === 2, "two rows rendered");
  var handles = findByClass(container, "wd-par-handle").map(function (e) { return e.textContent; });
  ok(handles[0] === "@neon" && handles[1] === "@atlas", "default seat first: " + handles.join(","));
  ok(rows[0].classList.contains("is-default"), "default row flagged");
  var badges = findByClass(rows[0], "wd-par-badge-default");
  ok(badges.length === 1 && badges[0].textContent === "Default", "Default badge on default row");
  ok(findByClass(rows[1], "wd-par-badge-default").length === 0, "no Default badge on others");
  var chips = findByClass(rows[0], "wd-par-chip").map(function (e) { return e.textContent; });
  ok(chips.join(",") === "ui,docs", "affinity chips: " + chips.join(","));
  var stackTxt = findByClass(rows[0], "wd-par-stack")[0].textContent;
  ok(stackTxt.indexOf("claude") >= 0 && stackTxt.indexOf("read-only") >= 0, "stack read-only shown");
  var statusTexts = findByClass(container, "wd-par-thread-status").map(function (e) { return e.textContent; });
  ok(statusTexts[0] === "idle" && statusTexts[1] === "running", "statuses: " + statusTexts.join(","));
  var openBtns = findByClass(container, "wd-par-open");
  ok(openBtns.length === 2, "Open buttons rendered");
  openBtns[0].dispatch("click");
  ok(opened.length === 1 && opened[0] === "t-lead", "Open passes the thread id");
  ok(findByClass(container, "wd-par-edit-btn").length === 0, "no edit surface when canEdit is false");
  h.destroy();
  ok(container.children.length === 0, "destroy removes the root");

  // --- canEdit fails closed ---------------------------------------------------
  var f2 = fixture();
  var c2 = makeEl("div");
  api.mount(c2, {project: f2.project, pack: f2.pack, sessions: f2.sessions,
    canEdit: "true", onSave: function () {}});
  ok(findByClass(c2, "wd-par-edit-btn").length === 0, 'canEdit "true" fails closed');
  var c3 = makeEl("div");
  api.mount(c3, {project: f2.project, pack: f2.pack, sessions: f2.sessions,
    canEdit: true});
  ok(findByClass(c3, "wd-par-edit-btn").length === 0, "canEdit true without onSave fails closed");
  var c4 = makeEl("div");
  api.mount(c4, {pack: f2.pack, canEdit: true, onSave: function () {}});
  ok(findByClass(c4, "wd-par-edit-btn").length === 1, "canEdit true with onSave enables editing");
  ok(findByClass(c4, "wd-par-row").length === 2, "read-only rows still render without project");

  // --- edit -> save success: body + update from returned pack only ------------
  var f3 = fixture();
  var bodies = [];
  var nextPack = {
    id: "pack_neon", slug: "neon", name: "Neon", model_stack_id: "claude",
    lead_alpha_handle: "zephyr", lead_thread_id: null,
    domain_alphas: [
      {handle: "zephyr", domain: "infra", label_affinity: [], thread_id: null,
       model_stack_id: "claude", role: "alpha"},
    ],
    default_alpha: "zephyr",
  };
  var c5 = makeEl("div");
  var h5 = api.mount(c5, {
    project: f3.project, pack: f3.pack, sessions: f3.sessions, canEdit: true,
    onSave: function (body) { bodies.push(body); return Promise.resolve({ok: true, pack: nextPack}); },
  });
  findByClass(c5, "wd-par-edit-btn")[0].dispatch("click");
  var editRows = findByClass(c5, "wd-par-row-edit");
  ok(editRows.length === 2, "two edit rows");
  ok(editRows[0].classList.contains("is-default"), "default row first in edit too");
  var radios = findByClass(c5, "wd-par-radio");
  ok(radios[0].checked === true && radios[1].checked === false, "default radio checked");
  ok(doc.activeElement === findByClass(editRows[0], "wd-par-handle-input")[0],
     "edit focuses the first row handle");
  var atlasRow = editRows[1];
  var atlasHandle = findByClass(atlasRow, "wd-par-handle-input")[0];
  atlasHandle.value = "atlas2";
  atlasHandle.dispatch("input", {target: atlasHandle});
  var atlasLabels = findByClass(atlasRow, "wd-par-labels-input")[0];
  atlasLabels.value = "backend, infra";
  atlasLabels.dispatch("input", {target: atlasLabels});
  findByClass(c5, "wd-par-save")[0].dispatch("click");
  await tick();
  ok(bodies.length === 1, "onSave called once");
  var body = bodies[0];
  ok(body.default_alpha === "neon", "default_alpha preserved");
  ok(body.domain_alphas.length === 2, "both seats saved");
  ok(body.domain_alphas[0].handle === "atlas2" && body.domain_alphas[1].handle === "neon",
     "registration order preserved in body: " + body.domain_alphas.map(function (s) { return s.handle; }).join(","));
  ok(JSON.stringify(body.domain_alphas[0].label_affinity) === '["backend","infra"]',
     "labels normalized in body");
  ok(JSON.stringify(body).indexOf("model_stack_id") === -1, "never writes model_stack_id");
  ok(body.domain_alphas[0].thread_id === "t-atlas", "existing binding preserved");
  var rows5 = findByClass(c5, "wd-par-row");
  ok(rows5.length === 1, "rendered from returned pack");
  ok(findByClass(rows5[0], "wd-par-handle")[0].textContent === "@zephyr", "returned pack handle");
  ok(findByClass(c5, "wd-par-nobind").length === 1, "returned seat has no thread line");
  ok(findByClass(c5, "wd-par-edit-btn").length === 1, "edit button back after save");
  h5.destroy();

  // --- save error preserves draft + focuses error ------------------------------
  var f4 = fixture();
  var c6 = makeEl("div");
  var h6 = api.mount(c6, {
    project: f4.project, pack: f4.pack, sessions: f4.sessions, canEdit: true,
    onSave: function () { throw new Error("server said no"); },
  });
  findByClass(c6, "wd-par-edit-btn")[0].dispatch("click");
  var h6input = findByClass(c6, "wd-par-handle-input")[1];
  h6input.value = "atlas2";
  h6input.dispatch("input", {target: h6input});
  findByClass(c6, "wd-par-save")[0].dispatch("click");
  await tick();
  var err6 = findByClass(c6, "wd-par-error")[0];
  ok(err6.hidden === false && err6.textContent.indexOf("server said no") >= 0, "error shown");
  ok(findByClass(c6, "wd-par-row-edit").length === 2, "draft preserved after error");
  ok(findByClass(c6, "wd-par-handle-input")[1].value === "atlas2", "draft input preserved");
  ok(doc.activeElement === err6, "error focused");
  ok(findByClass(c6, "wd-par-save")[0].disabled === false, "save re-enabled");
  var c7 = makeEl("div");
  var h7 = api.mount(c7, {pack: f4.pack, canEdit: true,
    onSave: function () { return Promise.reject(new Error("rejected")); }});
  findByClass(c7, "wd-par-edit-btn")[0].dispatch("click");
  findByClass(c7, "wd-par-save")[0].dispatch("click");
  await tick();
  ok(findByClass(c7, "wd-par-error")[0].textContent.indexOf("rejected") >= 0, "rejection surfaced");
  ok(findByClass(c7, "wd-par-row-edit").length === 2, "draft preserved on rejection");
  // --- validation: duplicate handle blocks save + focuses the row --------------
  var c8 = makeEl("div");
  var saves8 = 0;
  var h8 = api.mount(c8, {pack: f4.pack, canEdit: true,
    onSave: function () { saves8 += 1; return Promise.resolve({ok: true, pack: f4.pack}); }});
  findByClass(c8, "wd-par-edit-btn")[0].dispatch("click");
  var e8rows = findByClass(c8, "wd-par-row-edit"); // display order: [neon(default), atlas]
  var neonInput8 = findByClass(e8rows[0], "wd-par-handle-input")[0];
  var atlasInput8 = findByClass(e8rows[1], "wd-par-handle-input")[0];
  neonInput8.value = "Same";
  neonInput8.dispatch("input", {target: neonInput8});
  atlasInput8.value = "same";
  atlasInput8.dispatch("input", {target: atlasInput8});
  findByClass(c8, "wd-par-save")[0].dispatch("click");
  await tick();
  ok(saves8 === 0, "invalid draft never reaches onSave");
  ok(findByClass(c8, "wd-par-error")[0].textContent.indexOf("Duplicate handle") >= 0, "duplicate flagged");
  // insertion order is [atlas, neon]; the duplicate error lands on row 1 (neon)
  ok(doc.activeElement === neonInput8, "offending handle focused");
  ok(findByClass(c8, "wd-par-row-edit").length === 2, "draft intact after blocked save");

  // --- remove-default guard + replacement flow ----------------------------------
  var c9 = makeEl("div");
  var bodies9 = [];
  var h9 = api.mount(c9, {pack: f4.pack, canEdit: true,
    onSave: function (b) {
      bodies9.push(b);
      return Promise.resolve({ok: true, pack: {
        id: "pack_neon", model_stack_id: "claude",
        domain_alphas: b.domain_alphas, default_alpha: b.default_alpha}});
    }});
  findByClass(c9, "wd-par-edit-btn")[0].dispatch("click");
  var e9rows = findByClass(c9, "wd-par-row-edit"); // [neon(default), atlas]
  findByClass(e9rows[0], "wd-par-remove")[0].dispatch("click");
  ok(findByClass(c9, "wd-par-row-edit").length === 2, "default not removed while others remain");
  ok(findByClass(c9, "wd-par-error")[0].textContent.indexOf("Pick a new default") >= 0, "guard message");
  var focusedRadio = doc.activeElement;
  ok(focusedRadio && focusedRadio.classList.contains("wd-par-radio") && !focusedRadio.checked,
     "focus lands on a selectable replacement radio");
  var atlasRadio = findByClass(e9rows[1], "wd-par-radio")[0];
  atlasRadio.checked = true;
  atlasRadio.dispatch("change", {target: atlasRadio});
  var e9rows2 = findByClass(c9, "wd-par-row-edit"); // [atlas(default), neon]
  ok(e9rows2[0].classList.contains("is-default"), "default row moved to front");
  var neonRow2 = e9rows2[1];
  ok(findByClass(neonRow2, "wd-par-handle-input")[0].value === "neon", "neon row found second");
  findByClass(neonRow2, "wd-par-remove")[0].dispatch("click");
  ok(findByClass(c9, "wd-par-row-edit").length === 1, "non-default seat removed");
  findByClass(c9, "wd-par-save")[0].dispatch("click");
  await tick();
  ok(bodies9.length === 1, "save after removal");
  ok(bodies9[0].domain_alphas.length === 1 && bodies9[0].domain_alphas[0].handle === "atlas",
     "only the kept seat saved");
  ok(bodies9[0].default_alpha === "atlas", "replacement default saved");

  // --- thread picker scope + unknown binding + null ------------------------------
  var f5 = fixture();
  f5.pack.domain_alphas[0].thread_id = "t-gone"; // unknown binding on the atlas seat
  var c10 = makeEl("div");
  var bodies10 = [];
  var h10 = api.mount(c10, {project: f5.project, pack: f5.pack, sessions: f5.sessions,
    canEdit: true,
    onSave: function (b) { bodies10.push(b); return Promise.resolve({ok: true, pack: f5.pack}); }});
  ok(textOf(c10).indexOf("unknown thread") >= 0, "unknown binding visible read-only");
  findByClass(c10, "wd-par-edit-btn")[0].dispatch("click");
  var c10rows = findByClass(c10, "wd-par-row-edit"); // [neon(t-lead), atlas(t-gone)]
  var neonSel = findByClass(c10rows[0], "wd-par-thread-select")[0];
  var optVals = neonSel.children.map(function (o) { return o.value; });
  ok(optVals[0] === "", "null option first");
  ok(optVals.indexOf("t-atlas") >= 0 && optVals.indexOf("t-lead") >= 0 && optVals.indexOf("t-unattrib") >= 0,
     "in-scope threads offered: " + optVals.join(","));
  ok(optVals.indexOf("t-lost") === -1, "other-pack thread excluded");
  ok(neonSel.value === "t-lead", "existing binding selected");
  var atlasSel = findByClass(c10rows[1], "wd-par-thread-select")[0];
  ok(atlasSel.value === "t-gone", "unknown binding preserved");
  var atlasOpts = atlasSel.children.map(function (o) { return o.textContent; });
  ok(atlasOpts.some(function (t) { return t.indexOf("t-gone") >= 0 && t.indexOf("not in this list") >= 0; }),
     "unknown binding option visible");
  neonSel.value = "";
  neonSel.dispatch("change", {target: neonSel});
  findByClass(c10, "wd-par-save")[0].dispatch("click");
  await tick();
  ok(bodies10.length === 1, "saved");
  var neonSeat = null, atlasSeat = null;
  for (const s of bodies10[0].domain_alphas) {
    if (s.handle === "neon") neonSeat = s;
    if (s.handle === "atlas") atlasSeat = s;
  }
  ok(neonSeat.thread_id === null, "null binding saved as null");
  ok(atlasSeat.thread_id === "t-gone", "unknown binding survives the round trip");

  // --- legacy seatless pack: fallback + add prefill --------------------------------
  var legacyPack = {id: "p2", slug: "p2", name: "Two", model_stack_id: "claude",
    lead_alpha_handle: "guy", lead_thread_id: "t-guy", domain_alphas: [], default_alpha: null};
  var c11 = makeEl("div");
  var bodies11 = [];
  var h11 = api.mount(c11, {pack: legacyPack, canEdit: true,
    onSave: function (b) { bodies11.push(b); return Promise.resolve({ok: true, pack: legacyPack}); }});
  var r11 = findByClass(c11, "wd-par-row");
  ok(r11.length === 1 && findByClass(r11[0], "wd-par-handle")[0].textContent === "@guy",
     "legacy lead rendered");
  ok(findByClass(r11[0], "wd-par-badge-legacy").length === 1, "legacy badge");
  findByClass(c11, "wd-par-edit-btn")[0].dispatch("click");
  ok(findByClass(c11, "wd-par-legacy-note").length === 1, "legacy note in edit");
  ok(findByClass(c11, "wd-par-row-edit").length === 0, "no draft rows yet");
  findByClass(c11, "wd-par-add")[0].dispatch("click");
  var addRow = findByClass(c11, "wd-par-row-edit")[0];
  ok(findByClass(addRow, "wd-par-handle-input")[0].value === "guy", "add prefills legacy lead handle");
  ok(findByClass(addRow, "wd-par-radio")[0].checked === true, "first seat becomes default");
  findByClass(c11, "wd-par-save")[0].dispatch("click");
  await tick();
  ok(bodies11.length === 1 && bodies11[0].domain_alphas.length === 1, "legacy seat registered");
  ok(bodies11[0].domain_alphas[0].handle === "guy" && bodies11[0].default_alpha === "guy",
     "handle + default saved");
  ok(bodies11[0].domain_alphas[0].thread_id === null, "new seat starts unbound");

  // --- seat cap ------------------------------------------------------------------------
  var bigPack = {id: "p3", model_stack_id: "claude", domain_alphas: [], default_alpha: null};
  for (var q = 0; q < 16; q++) bigPack.domain_alphas.push({handle: "h" + q, thread_id: null});
  var c12 = makeEl("div");
  var h12 = api.mount(c12, {pack: bigPack, canEdit: true, onSave: function () {}});
  findByClass(c12, "wd-par-edit-btn")[0].dispatch("click");
  findByClass(c12, "wd-par-add")[0].dispatch("click");
  ok(findByClass(c12, "wd-par-row-edit").length === 16, "cap enforced");
  ok(findByClass(c12, "wd-par-error")[0].textContent.indexOf("at most 16") >= 0, "cap message");

  // --- cancel restores read-only ---------------------------------------------------------
  var c13 = makeEl("div");
  var f6 = fixture();
  var h13 = api.mount(c13, {project: f6.project, pack: f6.pack, sessions: f6.sessions,
    canEdit: true, onSave: function () { throw new Error("should not save"); }});
  findByClass(c13, "wd-par-edit-btn")[0].dispatch("click");
  ok(findByClass(c13, "wd-par-row-edit").length === 2, "editing");
  findByClass(c13, "wd-par-cancel")[0].dispatch("click");
  ok(findByClass(c13, "wd-par-row-edit").length === 0, "cancel leaves edit mode");
  ok(findByClass(c13, "wd-par-row").length === 2, "read-only rows back");
  ok(findByClass(c13, "wd-par-edit-btn").length === 1, "edit button back");

  // --- destroy: stale references inert, late resolution ignored ---------------------------
  var c14 = makeEl("div");
  var saves14 = 0;
  var h14 = api.mount(c14, {pack: f4.pack, canEdit: true,
    onSave: function () { saves14 += 1; return Promise.resolve({ok: true, pack: f4.pack}); }});
  findByClass(c14, "wd-par-edit-btn")[0].dispatch("click");
  var staleSave = findByClass(c14, "wd-par-save")[0];
  h14.destroy();
  ok(c14.children.length === 0, "destroy empties container");
  staleSave.dispatch("click");
  ok(saves14 === 0, "destroyed instance ignores stale clicks");
  var c15 = makeEl("div");
  var pending = null;
  var h15 = api.mount(c15, {pack: f4.pack, canEdit: true,
    onSave: function () { return new Promise(function (res) { pending = res; }); }});
  findByClass(c15, "wd-par-edit-btn")[0].dispatch("click");
  findByClass(c15, "wd-par-save")[0].dispatch("click");
  h15.destroy();
  pending({ok: true, pack: f4.pack});
  await tick();
  ok(c15.children.length === 0, "late resolution after destroy does not re-render");

  // --- mount guards ---------------------------------------------------------------------------
  var hNone = api.mount(null, {});
  ok(hNone && typeof hNone.destroy === "function", "null container -> inert handle");
  hNone.destroy();
  var c16 = makeEl("div");
  var h16 = api.mount(c16, {});
  ok(findByClass(c16, "wd-par-empty").length === 1, "no opts -> empty state, no throw");
  h16.destroy();

  console.log("PASS");
})().catch(function (e) { console.error(e && e.stack || e); process.exit(1); });
"""


class TestPackAlphaRosterNode(unittest.TestCase):
    def _run(self, body: str) -> None:
        proc = _run_node_bundle({"loader.js": _JS_LOADER, "run.js": body}, "run.js", str(ROSTER_JS))
        self.assertEqual(proc.returncode, 0,
                         f"node runner failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("PASS", proc.stdout)

    def test_pure_helpers_mirror_projects_py(self) -> None:
        self._run(_PURE_RUNNER)

    def test_mount_flows(self) -> None:
        self._run(_DOM_RUNNER)


# --- 3. static routes (fake handler, no server) --------------------------------


class TestPackAlphaRosterStaticRoutes(unittest.TestCase):
    """serve_js/serve_css unit coverage for the roster's /js and /css names."""

    @classmethod
    def setUpClass(cls) -> None:
        if str(WOLFEDEN_DIR) not in sys.path:
            sys.path.insert(0, str(WOLFEDEN_DIR))
        import routes_static

        cls.rs = routes_static

    class _FakeHandler:
        def __init__(self) -> None:
            self.sent = None
            self.json_sent = None

        def _send(self, status, body, ctype, **kw):
            self.sent = (status, body, ctype, kw)

        def _json(self, status, payload):
            self.json_sent = (status, payload)

    def _srv(self):
        return types.SimpleNamespace(CSS_DIR=WOLFEDEN_DIR / "css", JS_DIR=WOLFEDEN_DIR / "js")

    def test_serve_js_serves_the_roster_module(self) -> None:
        h = self._FakeHandler()
        self.rs.serve_js(h, "pack-alpha-roster.js", self._srv())
        self.assertIsNotNone(h.sent, "pack-alpha-roster.js must be served from JS_DIR")
        status, body, ctype, kw = h.sent
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/javascript; charset=utf-8")
        self.assertEqual(body, ROSTER_JS.read_bytes())
        self.assertEqual(kw.get("cache_control"), "no-cache")

    def test_serve_css_serves_the_roster_stylesheet(self) -> None:
        h = self._FakeHandler()
        self.rs.serve_css(h, "pack-alpha-roster.css", self._srv())
        self.assertIsNotNone(h.sent, "pack-alpha-roster.css must be served from CSS_DIR")
        status, body, ctype, kw = h.sent
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "text/css; charset=utf-8")
        self.assertEqual(body, ROSTER_CSS.read_bytes())
        self.assertEqual(kw.get("cache_control"), "no-cache")

    def test_static_get_dispatches_both_branches(self) -> None:
        for path, parts in (("/js/pack-alpha-roster.js", ["js", "pack-alpha-roster.js"]),
                            ("/css/pack-alpha-roster.css", ["css", "pack-alpha-roster.css"])):
            h = self._FakeHandler()
            handled = self.rs.handle_static_get(h, path, parts, self._srv())
            self.assertTrue(handled, f"the {parts[0]}/ branch must claim the request")
            self.assertIsNotNone(h.sent)
            self.assertEqual(h.sent[0], 200)

    def test_unsafe_names_still_404(self) -> None:
        for name in ("pack-alpha-roster.js", "pack-alpha-roster.cssx", "",
                     "../pack-alpha-roster.css", "..%2Fserver.py"):
            h = self._FakeHandler()
            self.rs.serve_css(h, name, self._srv())
            self.assertIsNone(h.sent, f"{name!r} must not be served")
            self.assertIsNotNone(h.json_sent, f"{name!r} must 404")
            self.assertEqual(h.json_sent[0], 404, f"{name!r} must 404")
        for name in ("pack-alpha-roster.css", "server.py", ""):
            h = self._FakeHandler()
            self.rs.serve_js(h, name, self._srv())
            self.assertIsNone(h.sent, f"{name!r} must not be served as js")


if __name__ == "__main__":
    unittest.main()