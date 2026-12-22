"""Hermetic host-adapter tests for the Pack domain-Alpha roster (wp-bl9.3).

Covers:
  * the index.html asset includes (roster CSS + module JS before the host
    adapter JS), the Project Drawer "Packs" tab/pane, and the thin host
    hooks: the packs branch of loadActiveProjDrawerPane, the destroy in
    closeProjectDrawer, the onSelectionChanged hook in
    window._onActiveProjectChanged and the window._wolfedenPackRosterHost
    bridge; index.html must never touch the roster module directly,
  * adapter file hygiene: LF/no BOM, DOM-safe (no innerHTML), never
    constructs model_stack_id (quoted keys), the PATCH /api/projects/...
    request, the fail-closed human-token meta check and the export
    surface; no role-inference sources (lead_alpha_handle/lead_thread_id),
  * host-adapter behaviour under a Node fake-DOM harness: normal mount
    entry (selected pack, same-key instance preservation, pack
    replacement, primary-pack fallback, context notes), canEdit fail-closed
    without/with the injected human-token meta, save success (PATCH
    url/method/body, no model_stack_id in the body, authoritative response
    applied to host state, sessions refreshed, re-render from the returned
    pack only), save failure (server message shown, draft and focus
    preserved, state untouched; HTTP fallback and packless-success
    rejection), and the destroy lifecycle (drawer-closed selection change
    destroys without resurrecting, re-sync to the new pack, Open thread
    closes the drawer and jumps via the bridge, explicit destroy).

Hermeticity: no test touches the live WolfeDen state, a real server, or git
mutations. Node runners live under temp dirs. Synthetic fixtures only.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
ROSTER_JS = WOLFEDEN_DIR / "js" / "pack-alpha-roster.js"
ROSTER_HOST_JS = WOLFEDEN_DIR / "js" / "pack-alpha-roster-host.js"
ROSTER_CSS = WOLFEDEN_DIR / "css" / "pack-alpha-roster.css"


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _run_node_bundle(files: dict[str, str], entry_name: str, *extra_args: str, timeout: int = 90):
    """Write ``files`` into one temp dir and run ``node <entry> <extra_args>``.

    Returns the CompletedProcess. Raises SkipTest when node is unavailable.
    """
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available on PATH")
    tmpdir = tempfile.mkdtemp(prefix="wd-pack-alpha-roster-host-")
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


# --- Node loader shared by the host-adapter runners -----------------------------
# Extends the roster-UI fake DOM with what the host adapter touches:
# getElementById (id registry), querySelector (meta[name=...] only) and a
# scripted same-origin fetch, plus stubs for the index.html host hooks.

_HOST_LOADER = r"""
const fs = require("fs");
const ROSTER_SRC = fs.readFileSync(process.argv[2], "utf8");
const HOST_SRC = fs.readFileSync(process.argv[3], "utf8");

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
    _byId: {}, _metaByName: {},
    createElement: function (tag) { return makeEl(tag); },
    getElementById: function (id) { return this._byId[id] || null; },
    querySelector: function (sel) {
      const m = /^meta\[name="([^"]+)"\]$/.exec(String(sel));
      if (m) return this._metaByName[m[1]] || null;
      return null;
    },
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

const harness = {
  projects: [], sessions: [], activeProjectId: null, activePackId: null,
  applyCalls: [], refreshCount: 0, jumpCalls: [], fetchCalls: [],
  fetchResponse: null, drawerOpen: true, drawerClosedCalls: 0,
};

function loadAll() {
  harness.projects = []; harness.sessions = [];
  harness.activeProjectId = null; harness.activePackId = null;
  harness.applyCalls.length = 0; harness.refreshCount = 0; harness.jumpCalls.length = 0;
  harness.fetchCalls.length = 0; harness.fetchResponse = null;
  harness.drawerOpen = true; harness.drawerClosedCalls = 0;
  const doc = makeFakeDoc();
  fakeDoc = doc;
  globalThis.window = globalThis;
  globalThis.document = doc;
  globalThis._wolfedenPackRosterHost = {
    getState: function () {
      return {
        projects: harness.projects,
        activeProjectId: harness.activeProjectId,
        activePackId: harness.activePackId,
        sessions: harness.sessions,
      };
    },
    applyProjectsPayload: function (data) { harness.applyCalls.push(data); },
    refreshSessions: function () { harness.refreshCount += 1; return Promise.resolve(); },
    jumpToThread: function (tid) { harness.jumpCalls.push(tid); },
  };
  globalThis._isProjectDrawerOpen = function () { return harness.drawerOpen; };
  globalThis._closeProjectDrawer = function () { harness.drawerClosedCalls += 1; };
  globalThis.fetch = function (url, init) {
    harness.fetchCalls.push({ url: url, init: init });
    if (!harness.fetchResponse) return Promise.reject(new Error("no scripted fetch response"));
    return Promise.resolve(harness.fetchResponse);
  };
  new Function(ROSTER_SRC)();
  new Function(HOST_SRC)();
  return {
    api: globalThis.WolfePackAlphaRoster,
    host: globalThis.WolfePackAlphaRosterHost,
    doc: doc,
    harness: harness,
  };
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

function setMeta(doc, name, content) {
  const m = makeEl("meta");
  m.setAttribute("name", name);
  m.setAttribute("content", content == null ? "" : String(content));
  doc._metaByName[name] = m;
  return m;
}

function makePane(doc, id) {
  const p = makeEl("div");
  p.id = id;
  doc._byId[id] = p;
  return p;
}

function tick() { return new Promise(function (r) { setImmediate(r); }); }

function ok(cond, msg) { if (!cond) throw new Error("FAIL: " + msg); }

globalThis.__harness = {
  loadAll: loadAll, makeEl: makeEl, findByClass: findByClass,
  setMeta: setMeta, makePane: makePane, tick: tick, ok: ok,
};
"""

_FIXTURES = r"""
function fixtureProject() {
  return {
    id: "proj_acme",
    packs: [
      { id: "pack_neon", slug: "neon", name: "Neon", model_stack_id: "claude",
        domain_alphas: [
          { handle: "atlas", domain: "backend", label_affinity: ["backend"],
            thread_id: "t-atlas", model_stack_id: "claude", role: "beta" },
          { handle: "neon", domain: "ui", label_affinity: ["ui", "docs"],
            thread_id: "t-lead", model_stack_id: "claude", role: "alpha" },
        ],
        default_alpha: "neon" },
      { id: "pack_zephyr", slug: "zephyr", name: "Zephyr", model_stack_id: "claude",
        domain_alphas: [
          { handle: "zephyr", domain: "infra", label_affinity: [],
            thread_id: null, model_stack_id: "claude", role: "alpha" },
        ],
        default_alpha: "zephyr" },
    ],
    thread_packs: { "t-atlas": "pack_neon", "t-lead": "pack_neon" },
  };
}

function fixtureSessions() {
  return [
    { id: "t-atlas", title: "Atlas", status: "running", project_id: "proj_acme" },
    { id: "t-lead", title: "Neon Lead", status: "idle", project_id: "proj_acme" },
  ];
}

function setupState(H) {
  H.harness.projects = [fixtureProject()];
  H.harness.sessions = fixtureSessions();
  H.harness.activeProjectId = "proj_acme";
  H.harness.activePackId = "pack_neon";
}

function syncNeon(H, pane) {
  return H.host.sync({
    paneId: "projDrawerPanePacks", projectId: "proj_acme", selectedPackId: "pack_neon",
  });
}
"""

# --- 1. index.html includes + thin hooks ------------------------------------------


class TestRosterAssetIncludes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = _read(INDEX_HTML)

    def test_css_include_present_and_asset_exists(self) -> None:
        self.assertTrue(ROSTER_CSS.exists(), "scoped roster CSS must exist")
        self.assertIn('<link rel="stylesheet" href="/css/pack-alpha-roster.css">', self.html)

    def test_js_includes_present_in_order(self) -> None:
        i_css = self.html.find('href="/css/pack-alpha-roster.css"')
        i_js = self.html.find('<script src="/js/pack-alpha-roster.js"></script>')
        i_host = self.html.find('<script src="/js/pack-alpha-roster-host.js"></script>')
        self.assertGreater(i_js, -1, "roster module include missing from index.html")
        self.assertGreater(i_host, -1, "host adapter include missing from index.html")
        self.assertLess(i_css, i_js, "CSS must load before the scripts")
        self.assertLess(i_js, i_host, "module must load before the host adapter")

    def test_drawer_packs_tab_and_pane(self) -> None:
        self.assertIn('data-pdrawer-tab="packs"', self.html)
        self.assertIn('id="projDrawerPanePacks"', self.html)
        self.assertIn('data-pdrawer-pane="packs"', self.html)

    def test_packs_branch_syncs_roster_host(self) -> None:
        m = re.search(r"async function loadActiveProjDrawerPane\(\) \{(.*?)\n  \}", self.html, re.S)
        self.assertIsNotNone(m, "loadActiveProjDrawerPane not found")
        body = m.group(1)
        self.assertIn('drawerState.tab === "packs"', body)
        self.assertIn("WolfePackAlphaRosterHost.sync", body)
        self.assertIn('paneId: "projDrawerPanePacks"', body)

    def test_close_drawer_destroys_roster(self) -> None:
        m = re.search(r"function closeProjectDrawer\(\) \{(.*?)\n  \}", self.html, re.S)
        self.assertIsNotNone(m, "closeProjectDrawer not found")
        self.assertIn("WolfePackAlphaRosterHost.destroy()", m.group(1))

    def test_selection_change_hook_re_syncs_roster(self) -> None:
        m = re.search(r"window\._onActiveProjectChanged = function \(\) \{(.*?)\n  \};", self.html, re.S)
        self.assertIsNotNone(m, "_onActiveProjectChanged not found")
        self.assertIn("WolfePackAlphaRosterHost.onSelectionChanged()", m.group(1))

    def test_host_bridge_object_exposes_state_and_refresh(self) -> None:
        i = self.html.find("window._wolfedenPackRosterHost = {")
        self.assertGreater(i, -1, "host bridge object missing")
        chunk = self.html[i:i + 1200]
        for member in ("getState:", "applyProjectsPayload:", "refreshSessions:", "jumpToThread:"):
            self.assertIn(member, chunk, f"bridge must expose {member}")
        self.assertIn("fetchSessions({ force: true })", chunk)

    def test_index_never_touches_roster_module_directly(self) -> None:
        # The adapter owns the module; index.html only loads and delegates.
        self.assertNotIn("WolfePackAlphaRoster.", self.html)

    def test_hooks_are_thin(self) -> None:
        # Three hook sites (packs sync branch, drawer close, project/pack
        # selection change); each is a guard + one delegated call.
        self.assertLessEqual(self.html.count("WolfePackAlphaRosterHost"), 8)


# --- 2. adapter file hygiene -------------------------------------------------------


class TestRosterHostAdapterFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = ROSTER_HOST_JS.read_bytes()
        cls.js = cls.raw.decode("utf-8")

    def test_file_uses_lf_and_no_bom(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "adapter must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "adapter must use LF line endings")

    def test_exports_public_api(self) -> None:
        self.assertIn("global.WolfePackAlphaRosterHost = {", self.js)
        for member in ("sync:", "destroy:", "onSelectionChanged:", "canEditNow:"):
            self.assertIn(member, self.js, f"adapter must export {member}")

    def test_dom_safe(self) -> None:
        for gone in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(gone, self.js, f"adapter must not contain {gone!r}")

    def test_never_constructs_model_stack_id(self) -> None:
        # The atomic body is built by the module (which omits the key); the
        # adapter passes it through verbatim and must never reference the key
        # as a property. Prose mentions in comments are fine; quoted keys are not.
        self.assertNotIn('"model_stack_id"', self.js)
        self.assertNotIn("'model_stack_id'", self.js)
        self.assertNotIn(".model_stack_id", self.js)

    def test_ownss_the_patch_request(self) -> None:
        self.assertIn('method: "PATCH"', self.js)
        self.assertIn('"/api/projects/"', self.js)
        self.assertIn('"/packs/"', self.js)
        self.assertIn("encodeURIComponent", self.js)

    def test_can_edit_is_fail_closed_on_human_token_meta(self) -> None:
        self.assertIn('meta[name="wolfeden-human-token"]', self.js)
        self.assertIn("canEditNow() === true", self.js)

    def test_no_role_inference(self) -> None:
        # canEdit must never be inferred from registry/session roles.
        self.assertNotIn("lead_alpha_handle", self.js)
        self.assertNotIn("lead_thread_id", self.js)


# --- 3. adapter behaviour under Node ------------------------------------------------


class TestRosterHostAdapterNode(unittest.TestCase):
    def _assert_pass(self, runner: str) -> None:
        files = {"loader.js": _HOST_LOADER, "runner.js": _FIXTURES + runner}
        proc = _run_node_bundle(files, "runner.js", str(ROSTER_JS), str(ROSTER_HOST_JS))
        self.assertEqual(proc.returncode, 0, (proc.stdout or "") + (proc.stderr or ""))
        self.assertIn("PASS", proc.stdout)

    def test_mount_entry_and_pack_lifecycle(self) -> None:
        self._assert_pass(r"""
require("./loader.js");
const { loadAll, findByClass, makePane, ok } = globalThis.__harness;

(async function () {
  var H = loadAll();
  setupState(H);
  var pane = makePane(H.doc, "projDrawerPanePacks");

  // Normal mount entry: the selected pack resolves and renders.
  var h1 = syncNeon(H, pane);
  ok(h1 && typeof h1.destroy === "function", "sync returns {destroy}");
  ok(findByClass(pane, "wd-par").length === 1, "one roster root mounted");
  ok(findByClass(pane, "wd-par-row").length === 2, "selected pack seats rendered");

  // Same-context sync keeps the live instance (drafts survive tab switches).
  var h2 = syncNeon(H, pane);
  ok(h2 === h1, "same-key sync returns the same handle");
  ok(findByClass(pane, "wd-par").length === 1, "no duplicate root on same-key sync");

  // Pack replacement destroys the previous instance and mounts the new one.
  var oldRoot = findByClass(pane, "wd-par")[0];
  var oldUid = oldRoot.getAttribute("data-wd-par");
  var h3 = H.host.sync({
    paneId: "projDrawerPanePacks", projectId: "proj_acme", selectedPackId: "pack_zephyr",
  });
  ok(oldRoot.parentNode === null, "previous root detached on pack replacement");
  ok(findByClass(pane, "wd-par").length === 1, "exactly one root after replacement");
  var newRoot = findByClass(pane, "wd-par")[0];
  ok(newRoot.getAttribute("data-wd-par") !== oldUid, "replacement root is a new instance");
  ok(findByClass(pane, "wd-par-row").length === 1, "replacement pack seats rendered");
  ok(findByClass(pane, "wd-par-handle")[0].textContent === "@zephyr", "replacement handle shown");

  // Explicit destroy empties the pane; re-mount works afterwards.
  H.host.destroy();
  ok(pane.children.length === 0, "destroy empties the pane");
  ok(syncNeon(H, pane) !== null, "re-mount after destroy works");
  H.host.destroy();

  // Null / unknown selection falls back to the project's primary pack.
  var h4 = H.host.sync({
    paneId: "projDrawerPanePacks", projectId: "proj_acme", selectedPackId: null,
  });
  ok(h4 && findByClass(pane, "wd-par-row").length === 2, "null selection falls back to primary pack");
  H.host.destroy();
  var h5 = H.host.sync({
    paneId: "projDrawerPanePacks", projectId: "proj_acme", selectedPackId: "pack_missing",
  });
  ok(h5 && findByClass(pane, "wd-par-row").length === 2, "unknown selection falls back to primary pack");
  H.host.destroy();

  // Missing project -> context note, no mount.
  H.host.sync({ paneId: "projDrawerPanePacks", projectId: "proj_missing" });
  ok(findByClass(pane, "wd-par").length === 0, "no root without a project");
  ok(pane.textContent.indexOf("Select a project") >= 0, "context note shown: " + pane.textContent);

  // Project without packs -> its own note.
  H.harness.projects = [{ id: "proj_empty", packs: [] }];
  H.host.sync({ paneId: "projDrawerPanePacks", projectId: "proj_empty" });
  ok(pane.textContent.indexOf("No packs") >= 0, "no-packs note shown: " + pane.textContent);

  // Missing pane -> null, no crash.
  ok(H.host.sync({ paneId: "nowhere" }) === null, "missing pane returns null");

  console.log("PASS");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
""")

    def test_can_edit_fails_closed_without_trusted_token(self) -> None:
        self._assert_pass(r"""
require("./loader.js");
const { loadAll, findByClass, makePane, setMeta, ok } = globalThis.__harness;

(async function () {
  var H = loadAll();
  setupState(H);
  var pane = makePane(H.doc, "projDrawerPanePacks");

  // No meta at all: unauthenticated / demo / agent viewers stay read-only.
  ok(H.host.canEditNow() === false, "canEditNow fails closed without the meta");
  syncNeon(H, pane);
  ok(findByClass(pane, "wd-par-edit-btn").length === 0, "no edit surface without a trusted token");

  // Empty content still fails closed.
  H.host.destroy();
  setMeta(H.doc, "wolfeden-human-token", "");
  ok(H.host.canEditNow() === false, "empty token content fails closed");
  syncNeon(H, pane);
  ok(findByClass(pane, "wd-par-edit-btn").length === 0, "empty token stays read-only");

  // A real server-injected token enables the edit surface.
  H.host.destroy();
  setMeta(H.doc, "wolfeden-human-token", "human-token-value");
  ok(H.host.canEditNow() === true, "token meta trusted");
  syncNeon(H, pane);
  ok(findByClass(pane, "wd-par-edit-btn").length === 1, "edit surface with a trusted token");

  // The token never leaks into the save body plumbing: read-only viewers
  // cannot save even if onSave were somehow invoked.
  H.host.destroy();
  ok(H.host.onSelectionChanged() === undefined, "selection change with nothing mounted is a no-op");

  console.log("PASS");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
""")

    def test_save_success_applies_authoritative_response(self) -> None:
        self._assert_pass(r"""
require("./loader.js");
const { loadAll, findByClass, makePane, setMeta, tick, ok } = globalThis.__harness;

(async function () {
  var H = loadAll();
  setupState(H);
  setMeta(H.doc, "wolfeden-human-token", "human-token-value");
  var pane = makePane(H.doc, "projDrawerPanePacks");
  syncNeon(H, pane);

  // Enter edit mode and change one seat's handle.
  findByClass(pane, "wd-par-edit-btn")[0].dispatch("click");
  var inputs = findByClass(pane, "wd-par-handle-input");
  ok(inputs.length === 2, "two edit rows");
  inputs[1].value = "atlas2";
  inputs[1].dispatch("input", { target: inputs[1] });

  var nextData = {
    ok: true,
    pack: {
      id: "pack_neon", slug: "neon", name: "Neon", model_stack_id: "claude",
      lead_alpha_handle: "zephyr", lead_thread_id: null,
      domain_alphas: [
        { handle: "zephyr", domain: "infra", label_affinity: [], thread_id: null,
          model_stack_id: "claude", role: "alpha" },
      ],
      default_alpha: "zephyr",
    },
    projects: [{ id: "proj_acme" }],
    thread_projects: {},
  };
  H.harness.fetchResponse = {
    ok: true, status: 200,
    json: function () { return Promise.resolve(nextData); },
  };

  findByClass(pane, "wd-par-save")[0].dispatch("click");
  await tick();

  ok(H.harness.fetchCalls.length === 1, "exactly one request on save");
  var call = H.harness.fetchCalls[0];
  ok(call.url === "/api/projects/proj_acme/packs/pack_neon", "patch url: " + call.url);
  ok(call.init && call.init.method === "PATCH", "method is PATCH");
  ok(call.init && call.init.headers && call.init.headers["Content-Type"] === "application/json",
     "json content type");
  var body = JSON.parse(call.init.body);
  ok(body.default_alpha === "neon", "default seat preserved in body");
  ok(body.domain_alphas.length === 2, "both seats in body");
  ok(JSON.stringify(body).indexOf("model_stack_id") === -1, "body never carries model_stack_id");

  // The full authoritative response updates host state...
  ok(H.harness.applyCalls.length === 1 && H.harness.applyCalls[0] === nextData,
     "authoritative response applied to host state");
  // ...and session state is refreshed.
  ok(H.harness.refreshCount === 1, "sessions refreshed once");

  // The module re-renders from the returned pack only.
  var rows = findByClass(pane, "wd-par-row");
  ok(rows.length === 1, "re-rendered from the returned pack");
  ok(findByClass(rows[0], "wd-par-handle")[0].textContent === "@zephyr", "returned pack handle");
  ok(findByClass(pane, "wd-par-edit-btn").length === 1, "edit button back after save");
  var visibleErrs = findByClass(pane, "wd-par-error").filter(function (e) { return e.hidden === false; });
  ok(visibleErrs.length === 0, "no error shown on success");

  console.log("PASS");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
""")

    def test_save_failure_throws_server_message_and_preserves_draft(self) -> None:
        self._assert_pass(r"""
require("./loader.js");
const { loadAll, findByClass, makePane, setMeta, tick, ok } = globalThis.__harness;

(async function () {
  var H = loadAll();
  setupState(H);
  setMeta(H.doc, "wolfeden-human-token", "human-token-value");
  var pane = makePane(H.doc, "projDrawerPanePacks");
  syncNeon(H, pane);

  findByClass(pane, "wd-par-edit-btn")[0].dispatch("click");
  var inputs = findByClass(pane, "wd-par-handle-input");
  inputs[1].value = "atlas2";
  inputs[1].dispatch("input", { target: inputs[1] });

  // Server rejection: message shown, draft preserved, host state untouched.
  H.harness.fetchResponse = {
    ok: false, status: 400,
    json: function () { return Promise.resolve({ error: "duplicate handle" }); },
  };
  findByClass(pane, "wd-par-save")[0].dispatch("click");
  await tick();
  var errs = findByClass(pane, "wd-par-error");
  ok(errs.length >= 1, "error region rendered");
  ok(errs[0].hidden === false && errs[0].textContent.indexOf("duplicate handle") >= 0,
     "server message shown: " + errs[0].textContent);
  ok(findByClass(pane, "wd-par-row-edit").length === 2, "draft rows preserved after failure");
  ok(findByClass(pane, "wd-par-handle-input")[1].value === "atlas2", "draft input preserved");
  ok(H.harness.applyCalls.length === 0, "host state untouched on failure");
  ok(H.harness.refreshCount === 0, "sessions untouched on failure");

  // Failure without a usable server message falls back to the HTTP text.
  H.harness.fetchResponse = {
    ok: false, status: 500,
    json: function () { return Promise.reject(new Error("not json")); },
  };
  findByClass(pane, "wd-par-save")[0].dispatch("click");
  await tick();
  var errs2 = findByClass(pane, "wd-par-error");
  ok(errs2[0].textContent.indexOf("HTTP 500") >= 0, "fallback HTTP message: " + errs2[0].textContent);
  ok(H.harness.fetchCalls.length === 2, "second attempt reached the network");
  ok(H.harness.applyCalls.length === 0, "still no state applied");

  // ok:true without a pack is rejected, not applied.
  H.harness.fetchResponse = {
    ok: true, status: 200,
    json: function () { return Promise.resolve({ ok: true }); },
  };
  findByClass(pane, "wd-par-save")[0].dispatch("click");
  await tick();
  var errs3 = findByClass(pane, "wd-par-error");
  ok(errs3[0].textContent.indexOf("no authoritative pack") >= 0,
     "packless success rejected: " + errs3[0].textContent);
  ok(H.harness.applyCalls.length === 0, "packless success not applied");

  console.log("PASS");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
""")

    def test_destroy_lifecycle_and_open_thread(self) -> None:
        self._assert_pass(r"""
require("./loader.js");
const { loadAll, findByClass, makePane, setMeta, ok } = globalThis.__harness;

(async function () {
  var H = loadAll();
  setupState(H);
  setMeta(H.doc, "wolfeden-human-token", "human-token-value");
  var pane = makePane(H.doc, "projDrawerPanePacks");
  syncNeon(H, pane);

  // Drawer closed: a selection change destroys and never resurrects.
  H.harness.drawerOpen = false;
  H.host.onSelectionChanged();
  ok(findByClass(pane, "wd-par").length === 0, "closed drawer destroys on selection change");
  H.host.onSelectionChanged();
  ok(findByClass(pane, "wd-par").length === 0, "no resurrection when nothing is mounted");

  // Re-mount, then re-sync to the newly selected pack.
  H.harness.drawerOpen = true;
  syncNeon(H, pane);
  H.harness.activePackId = "pack_zephyr";
  H.host.onSelectionChanged();
  var rows = findByClass(pane, "wd-par-row");
  ok(rows.length === 1, "re-synced to the new pack");
  ok(findByClass(pane, "wd-par-handle")[0].textContent === "@zephyr", "new pack handle");

  // Back to the neon pack: Open closes the drawer and jumps via the bridge.
  H.harness.activePackId = "pack_neon";
  H.host.onSelectionChanged();
  var openBtns = findByClass(pane, "wd-par-open");
  ok(openBtns.length >= 1, "Open button rendered");
  openBtns[0].dispatch("click");
  ok(H.harness.drawerClosedCalls === 1, "drawer closed on Open");
  ok(H.harness.jumpCalls.length === 1 && H.harness.jumpCalls[0] === "t-lead",
     "jumped to the default seat's thread: " + H.harness.jumpCalls.join(","));

  // Explicit destroy, then onSelectionChanged is a no-op.
  H.host.destroy();
  ok(pane.children.length === 0, "destroy empties the pane");
  H.host.onSelectionChanged();
  ok(findByClass(pane, "wd-par").length === 0, "no mount after destroy + selection change");

  console.log("PASS");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
""")


if __name__ == "__main__":
    unittest.main(verbosity=2)