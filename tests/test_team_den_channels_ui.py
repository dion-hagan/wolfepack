"""Unit + DOM-contract tests for the Team Den # Channels UI module (wp-m2a.3 Phase 1).

Covers ``packages/wolfeden/js/team-den-channels.js``:
  - static invariants (file hygiene, ``node --check``, UMD dual export, export
    surface, constants, theme-safe CSS tokens),
  - sidebar grouping / ordering / Standard-vs-Power quiet-fold and labels,
  - consecutive same-sender burst grouping (window, human/pinned/decision-card/
    thread interruptions, mixed senders),
  - canonical author resolution (legacy torin -> Rook, never raw model strings),
  - composer mention parsing, wake-preview analysis and autocomplete ranking,
  - XSS-escaped HTML renderers (sidebar, header, timeline, composer, drawer),
  - the dependency-injected live controller against a mocked fetchFn
    (load/open/read debounce/post/react/archive/pin, SSE live updates, errors).

Node is executed through ``subprocess`` (same harness shape as
``tests/test_ui_mode_phase_b.py``); every JS fixture string is a Python RAW
string so ``\\uXXXX`` escapes reach Node intact and this Python file stays
ASCII. Node stdout is decoded as UTF-8 because rendered HTML carries emoji.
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
MODULE_JS = ROOT / "packages" / "wolfeden" / "js" / "team-den-channels.js"
CLASSIC_MOUNT_JS = ROOT / "packages" / "wolfeden" / "js" / "classic-channels-mount.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

REQUIRE_LINE = "const api = require(" + json.dumps(str(MODULE_JS)) + ");\n"
CLASSIC_MOUNT_REQUIRE_LINE = "const classicMount = require(" + json.dumps(str(CLASSIC_MOUNT_JS)) + ");\n"


def _script(js_body: str) -> str:
    """Wrap a JS body so it can require the module under test."""
    return REQUIRE_LINE + js_body


def _dom_script(js_body: str) -> str:
    """Wrap a JS body with both Team Den modules, the fake DOM harness and fixtures."""
    return REQUIRE_LINE + PHASE2_REQUIRE_LINE + DOM_HARNESS_JS + FIXTURES_JS + js_body


def _run_dom(js_body: str):
    """Run a synchronous fake-DOM integration script; returns its JSON stdout."""
    return _run_node(_dom_script(js_body))


def _run_dom_async(js_body: str):
    """Run an async fake-DOM integration script; fails loudly on rejection."""
    wrapped = (
        "(async function () {\n"
        + js_body
        + "\n})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });\n"
    )
    return _run_node(_dom_script(wrapped))


def _run_node(script: str):
    """Run ``script`` under Node and parse its single-line JSON stdout."""
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed; JS module tests require Node.js")
    with tempfile.TemporaryDirectory(prefix="wp-m2a3-channels-") as tmpdir:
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


def _run_async_node(js_body: str):
    """Run an async JS body; fails the test loudly on any rejection."""
    wrapped = (
        "(async function () {\n"
        + js_body
        + "\n})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });\n"
    )
    return _run_node(_script(wrapped))


# ---------------------------------------------------------------------------
# Shared JS fixtures (RAW strings: \uXXXX escapes are evaluated by Node)
# ---------------------------------------------------------------------------

FIXTURES_JS = r"""
var T0 = 1700000000000;
function iso(ms) { return new Date(ms).toISOString(); }
var ALPHAS = [
  { handle: "rook", name: "Rook", aliases: ["torin"], avatar_emoji: "♜", role: "den_lead" },
  { handle: "sable", name: "Sable", aliases: ["sab"], avatar_emoji: "🦊", role: "beta" },
  { handle: "wren", name: "Wren", aliases: [], avatar_emoji: "🐦", role: "pup", stack_label: "sonnet" }
];
var CHANNELS = [
  { id: "c-ops", project_id: "p1", slug: "ops-pulse", kind: "system", status: "active", unread_count: 0, last_message_at: iso(T0 - 3600000), last_seq: 5 },
  { id: "c-dep", project_id: "p1", slug: "deploys", kind: "system", status: "active", unread_count: 3, last_message_at: iso(T0 - 1800000), last_seq: 12 },
  { id: "c-rel", project_id: "p1", slug: "releases", kind: "system", status: "active", unread_count: 0, last_message_at: iso(T0 - 600000), last_seq: 3 },
  { id: "c-epic-a", project_id: "p1", slug: "init-channels", kind: "initiative", status: "active", display_name: "Channels UI", initiative_id: "epic-1", unread_count: 2, last_message_at: iso(T0 - 900000), last_seq: 8, pinned_summary: "Ship the channel UI." },
  { id: "c-epic-b", project_id: "p1", slug: "init-auth", kind: "initiative", status: "active", display_name: "Auth", initiative_id: "epic-2", unread_count: 0, last_message_at: iso(T0 - 300000), last_seq: 4 },
  { id: "c-custom", project_id: "p1", slug: "general", kind: "custom", status: "active", display_name: "General", unread_count: 1, last_message_at: iso(T0 - 120000), last_seq: 2 },
  { id: "c-arch", project_id: "p1", slug: "old-stuff", kind: "custom", status: "archived", display_name: "Old Stuff", unread_count: 9, last_message_at: iso(T0 - 86400000), last_seq: 1 },
  { id: "c-p2", project_id: "p2", slug: "p2-feed", kind: "custom", status: "active", display_name: "P2", unread_count: 7, last_message_at: iso(T0 - 60000), last_seq: 1 }
];
var COUNCILS = [
  { id: "cn1", project_id: "p1", topic: "Design Council" },
  { id: "cn2", project_id: "p2", topic: "Other Council" }
];
function agentAuthor(handle, name, emoji) {
  return { kind: "agent", handle: handle, display_name: name || handle, avatar_emoji: emoji || "" };
}
function humanAuthor(handle, name) {
  return { kind: "human", handle: handle, display_name: name || handle };
}
function sysAuthor() { return { kind: "system" }; }
function mkMsg(id, seq, author, tsMs, extra) {
  var m = { id: id, seq: seq, author: author, ts: iso(tsMs), body: "body-" + id, kind: "note" };
  if (extra) { Object.keys(extra).forEach(function (k) { m[k] = extra[k]; }); }
  return m;
}
function shape(groups) {
  return groups.map(function (g) {
    if (g.type === "burst") return "burst:" + g.count + ":" + g.latest.id + ":" + g.senderHandle;
    return "single:" + g.message.id;
  });
}
function mkResp(status, data) {
  return { status: status, ok: status >= 200 && status < 300, json: function () { return Promise.resolve(data); } };
}
function mkFetch(script) {
  var calls = [];
  var idx = 0;
  var fn = function (url, init) {
    calls.push({ url: url, method: init.method, body: init.body ? JSON.parse(init.body) : null });
    var step = idx < script.length ? script[idx] : { data: { ok: true } };
    idx += 1;
    if (step.reject) return Promise.reject(new Error(step.reject));
    return Promise.resolve(mkResp(step.status || 200, step.data));
  };
  fn.calls = calls;
  return fn;
}
function mkFakeWin() {
  var w = { pending: 0, last: null };
  w.setTimeout = function (fn, ms) { w.pending += 1; w.last = { fn: fn, ms: ms }; return w.pending; };
  w.clearTimeout = function () { w.pending = 0; };
  return w;
}
"""

# ---------------------------------------------------------------------------
# Fake-DOM harness for the normal-browser mount integration tests (wp-m2a.3).
# Same shape as the harness in tests/test_team_den_phase2_ui.py, plus:
#   - document.querySelector implemented via queryAll (the mount looks up
#     .thread-col / .drawer-tabs / [data-*] nodes through it),
#   - removeChild deletes the idMap entry (mirrors real-DOM getElementById),
#   - FakeEventSource, route-keyed fetch mock and a controllable window with
#     timers, so the 400 ms read debounce is asserted, never awaited.
# innerHTML remains a string store: rendered HTML is NOT parsed, so interactive
# tests append stub elements carrying the same data attributes the renderers
# emit (the established pattern in tests/test_team_den_phase2_ui.py).
# ---------------------------------------------------------------------------

DOM_HARNESS_JS = r"""
function makeClassList(el) {
  const set = new Set();
  return {
    add() { for (const c of arguments) if (c) set.add(c); el._syncCls(); },
    remove() { for (const c of arguments) set.delete(c); el._syncCls(); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      el._syncCls();
      return next;
    },
    _set: set,
  };
}

function makeEl(tag, id) {
  const el = {
    tagName: String(tag || "DIV").toUpperCase(),
    id: id || "",
    attrs: Object.create(null),
    style: {},
    children: [],
    parentNode: null,
    listeners: Object.create(null),
    _text: "",
    _innerHTML: "",
    get firstChild() { return this.children[0] || null; },
    get className() { return Array.from(this.classList._set).join(" "); },
    set className(val) {
      this.classList._set.clear();
      String(val || "").split(/\s+/).filter(Boolean).forEach(c => this.classList._set.add(c));
    },
    _syncCls() {},
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this._text + this.children.map(c => c.textContent).join("");
    },
    set textContent(v) { this._text = String(v == null ? "" : v); this.children = []; },
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v == null ? "" : v); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(child) {
      if (!child) return child;
      if (child._isFrag) {
        for (const c of child.children.slice()) this.appendChild(c);
        return child;
      }
      if (child.parentNode && child.parentNode.children) {
        const idx = child.parentNode.children.indexOf(child);
        if (idx !== -1) child.parentNode.children.splice(idx, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (!ref) return this.appendChild(child);
      if (child.parentNode && child.parentNode.children) {
        const old = child.parentNode.children.indexOf(child);
        if (old !== -1) child.parentNode.children.splice(old, 1);
      }
      const idx = this.children.indexOf(ref);
      child.parentNode = this;
      if (idx === -1) this.children.push(child);
      else this.children.splice(idx, 0, child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) {
        this.children.splice(idx, 1);
        child.parentNode = null;
        // Mirror the real DOM: a removed element is no longer found by id.
        if (child.id && idMap.get(child.id) === child) idMap.delete(child.id);
      }
      return child;
    },
    replaceChildren(node) {
      this.children = [];
      if (node) this.appendChild(node);
    },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    dispatch(type, ev) {
      const base = Object.assign({ target: this, _stopped: false, stopPropagation() { this._stopped = true; } }, ev || {});
      let cur = this;
      while (cur) {
        for (const fn of (cur.listeners && cur.listeners[type] ? cur.listeners[type] : [])) fn(base);
        if (base._stopped) break;
        cur = cur.parentNode;
      }
    },
    click() { this.dispatch("click"); },
    contains(other) {
      let cur = other;
      while (cur) { if (cur === this) return true; cur = cur.parentNode; }
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matches(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(sel) { return queryAll(this, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(this, sel); },
  };
  el.classList = makeClassList(el);
  return el;
}

function matches(el, sel) {
  if (!el || !sel) return false;
  const s = sel.trim();
  if (s.startsWith(".")) {
    const m = s.match(/^\.([a-zA-Z0-9_-]+)\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/);
    if (m) {
      return Boolean(el.classList) && el.classList.contains(m[1])
        && (m[3] !== undefined ? el.getAttribute(m[2]) === m[3] : el.getAttribute(m[2]) !== null);
    }
    return Boolean(el.classList) && el.classList.contains(s.slice(1));
  }
  if (s.startsWith("#")) return el.id === s.slice(1);
  const attrM = s.match(/^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/);
  if (attrM) {
    if (typeof el.getAttribute !== "function") return false;
    return attrM[2] !== undefined ? el.getAttribute(attrM[1]) === attrM[2] : el.getAttribute(attrM[1]) !== null;
  }
  return false;
}

function queryAll(root, sel) {
  const out = [];
  (function walk(node) {
    for (const c of node.children || []) {
      if (matches(c, sel)) out.push(c);
      walk(c);
    }
  })(root);
  return out;
}

const idMap = new Map();
function reg(el) { if (el.id) idMap.set(el.id, el); return el; }

function buildDoc() {
  const htmlEl = makeEl("HTML");
  htmlEl.setAttribute("data-layout", "classic");
  const body = makeEl("BODY");
  htmlEl.appendChild(body);
  const doc = {
    documentElement: htmlEl,
    children: [htmlEl],
    listeners: Object.create(null),
    getElementById(id) { return idMap.get(id) || null; },
    createElement(tag) {
      const e = makeEl(tag);
      let proxy;
      proxy = new Proxy(e, {
        set(target, prop, val) {
          target[prop] = val;
          // Register the proxy itself: the tree holds proxies, so identity
          // comparisons (indexOf) and removeChild cleanup must agree.
          if (prop === "id" && val) idMap.set(val, proxy);
          return true;
        }
      });
      return proxy;
    },
    createDocumentFragment() { return { _isFrag: true, children: [], appendChild(c) { this.children.push(c); return c; } }; },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    removeEventListener(type, fn) {
      const list = this.listeners[type] || [];
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    },
    dispatch(type, ev) {
      for (const fn of (this.listeners[type] || [])) fn(ev || {});
    },
    querySelector(sel) { return queryAll(this, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(this, sel); },
  };
  return { doc: doc, body: body };
}

// --- Fake EventSource: the mount opens its own on /api/events ----------------

function FakeEventSource(url) {
  this.url = url;
  this.listeners = Object.create(null);
  this.closed = false;
  FakeEventSource.instances.push(this);
}
FakeEventSource.instances = [];
FakeEventSource.prototype.addEventListener = function (type, fn) {
  if (!this.listeners[type]) this.listeners[type] = [];
  this.listeners[type].push(fn);
};
FakeEventSource.prototype.dispatch = function (name, dataObj) {
  const ev = { data: JSON.stringify(dataObj) };
  const fns = this.listeners[name] || [];
  for (let i = 0; i < fns.length; i += 1) fns[i](ev);
};
FakeEventSource.prototype.close = function () { this.closed = true; };

// --- Fake MutationObserver: phase2's layout/ui-mode observer ------------------
// Opt-in per test (fakeWin.MutationObserver); tests trigger mutations by hand.

function FakeMutationObserver(fn) {
  this._fn = fn;
  this.targets = [];
  this.options = null;
  FakeMutationObserver.instances.push(this);
}
FakeMutationObserver.instances = [];
FakeMutationObserver.prototype.observe = function (target, options) {
  this.targets.push(target);
  this.options = options || null;
};
FakeMutationObserver.prototype.disconnect = function () { this.targets = []; };
FakeMutationObserver.prototype.trigger = function (mutations) {
  this._fn(mutations || [], this);
};

// --- Route-keyed fetch mock ("METHOD /path", query string stripped) -----------

function mkRouteFetch(routes) {
  const calls = [];
  const fn = function (url, init) {
    const method = (init && init.method) || "GET";
    const key = method + " " + String(url).split("?")[0];
    calls.push({
      key: key,
      url: String(url),
      method: method,
      body: init && init.body ? JSON.parse(init.body) : null,
    });
    const step = routes[key] || { data: { ok: true } };
    if (step.reject) return Promise.reject(new Error(step.reject));
    return Promise.resolve(mkResp(step.status || 200, step.data));
  };
  fn.calls = calls;
  return fn;
}

// --- Controllable window: every setTimeout the modules use goes through
// fakeWin.timers so tests assert the 400 ms read debounce without waiting. -----

function mkControllableWin(bridge, routes) {
  const storeMap = new Map();
  const w = {
    localStorage: {
      getItem(k) { return storeMap.has(k) ? storeMap.get(k) : null; },
      setItem(k, v) { storeMap.set(k, String(v)); },
    },
    timers: [],
    setTimeout(fn, ms) { w.timers.push({ fn: fn, ms: Number(ms) || 0 }); return w.timers.length; },
    clearTimeout(id) { const t = w.timers[id - 1]; if (t) t.fn = null; },
    fetch: mkRouteFetch(routes),
    EventSource: FakeEventSource,
    WolfeDenTeamDenChannels: api,
    _wolfedenTeamDenBridge: bridge,
    prompt() { return null; },
  };
  return w;
}

// --- Team Den DOM anchors mirroring the frozen index.html ----------------------

function mkOpsMessages() {
  return [
    mkMsg("m1", 1, agentAuthor("sable", "Sable", ""), T0, { reply_count: 1 }),
    mkMsg("m2", 2, agentAuthor("rook", "Rook", ""), T0 + 1000, { thread_root_id: "m1" }),
    mkMsg("m3", 3, humanAuthor("dion", "Dion"), T0 + 2000),
  ];
}

function defaultRoutes() {
  const routes = {};
  routes["GET /api/channels"] = { data: { ok: true, channels: CHANNELS, unread_by_channel: {} } };
  routes["GET /api/alphas"] = { data: { alphas: ALPHAS } };
  routes["GET /api/channels/c-ops/messages"] = { data: { ok: true, messages: mkOpsMessages() } };
  routes["POST /api/channels/c-ops/messages"] = {
    data: {
      ok: true,
      message: mkMsg("m9", 9, humanAuthor("dion", "Dion"), T0 + 9000, { thread_root_id: "m1" }),
      channel: { id: "c-ops", last_seq: 9, last_message_at: iso(T0 + 9000) },
    },
  };
  routes["POST /api/channels/c-ops/react"] = { data: { ok: true, reactions: { "👀": ["sable"] } } };
  routes["POST /api/channels/c-ops/read"] = { data: { ok: true } };
  return routes;
}

function buildTeamDenDom(routesOverride) {
  const built = buildDoc();
  const doc = built.doc;
  const body = built.body;

  const appSidebar = reg(makeEl("DIV", "appSidebar"));
  body.appendChild(appSidebar);
  const sessionList = reg(makeEl("DIV", "sessionList"));
  appSidebar.appendChild(sessionList);
  const alphaWrap = makeEl("DIV"); alphaWrap.className = "session-row-wrap tier-alpha";
  const alphaBtn = makeEl("BUTTON");
  alphaBtn.className = "session-item tier-alpha";
  alphaBtn.setAttribute("data-id", "alpha_1");
  alphaWrap.appendChild(alphaBtn);
  sessionList.appendChild(alphaWrap);

  const workspaceBody = reg(makeEl("DIV", "workspaceBody"));
  body.appendChild(workspaceBody);
  const threadCol = makeEl("DIV"); threadCol.className = "thread-col";
  threadCol.style.display = ""; // real-DOM default; restores must land back on ""
  const composerWrap = makeEl("DIV"); composerWrap.id = "composerWrap";
  threadCol.appendChild(composerWrap);
  workspaceBody.appendChild(threadCol);
  const threadHeader = reg(makeEl("DIV", "threadHeader"));
  threadHeader.style.display = "none"; // index.html ships it inline-hidden
  workspaceBody.appendChild(threadHeader);

  const sideDrawer = reg(makeEl("ASIDE", "sideDrawer"));
  body.appendChild(sideDrawer);
  const drawerTabs = makeEl("DIV"); drawerTabs.className = "drawer-tabs";
  const drawerTabArtifacts = reg(makeEl("BUTTON", "drawerTabArtifacts"));
  drawerTabArtifacts.className = "drawer-tab active";
  drawerTabArtifacts.setAttribute("data-dtab", "artifacts");
  drawerTabs.appendChild(drawerTabArtifacts);
  const drawerArtifactsBody = reg(makeEl("DIV", "drawerArtifactsBody"));
  drawerArtifactsBody.className = "drawer-body";
  drawerArtifactsBody.setAttribute("data-dbody", "artifacts");
  sideDrawer.appendChild(drawerTabs);
  sideDrawer.appendChild(drawerArtifactsBody);

  const head = reg(makeEl("HEAD", "head"));
  doc.head = head;

  const bridgeCalls = {
    selectCouncil: [], selectSession: [], switchView: [], setDrawerOpen: [], forceSidebarRerender: 0,
  };
  const bridge = {
    getSessions() {
      return [{ id: "alpha_1", role: "alpha", status: "running", title: "Sable", model: "local-basalt" }];
    },
    getCouncils() { return COUNCILS.filter(function (c) { return c.project_id === "p1"; }); },
    getProjects() { return [{ id: "p1", name: "P1" }]; },
    getActiveId() { return "alpha_1"; },
    getActiveProjectId() { return "p1"; },
    getFleetSnapshot() { return null; },
    selectSession(id) { bridgeCalls.selectSession.push(id); },
    selectCouncil(id) { bridgeCalls.selectCouncil.push(id); },
    switchView(v, o) { bridgeCalls.switchView.push({ view: v, opts: o || null }); },
    setDrawerOpen(open) { bridgeCalls.setDrawerOpen.push(open); },
    forceSidebarRerender() { bridgeCalls.forceSidebarRerender += 1; },
  };

  const routes = Object.assign(defaultRoutes(), routesOverride || {});
  const fakeWin = mkControllableWin(bridge, routes);
  return {
    doc: doc, body: body, appSidebar: appSidebar, sessionList: sessionList,
    workspaceBody: workspaceBody, threadCol: threadCol, threadHeader: threadHeader,
    sideDrawer: sideDrawer, drawerTabs: drawerTabs, drawerTabArtifacts: drawerTabArtifacts,
    head: head, bridge: bridge, bridgeCalls: bridgeCalls, fakeWin: fakeWin,
    routes: routes, // mutable route table: tests re-key responses mid-flight
  };
}

// Flush pending promise chains with the REAL Node timer (never fakeWin's).
function tick() { return new Promise(function (r) { setTimeout(r, 0); }); }

// Stub rows re-create what the sidebar renderer emits into innerHTML (the
// harness does not parse HTML), carrying the same data attributes.
function mkChannelRowStub(host, cid) {
  const btn = makeEl("BUTTON");
  btn.className = "tdch-row";
  btn.setAttribute("data-channel-id", cid);
  host.appendChild(btn);
  return btn;
}
"""


class TestStaticInvariants(unittest.TestCase):
    def test_module_file_exists(self):
        self.assertTrue(MODULE_JS.is_file(), "missing " + str(MODULE_JS))
        self.assertGreater(MODULE_JS.stat().st_size, 10000)

    def test_module_lf_only_and_no_bom(self):
        raw = MODULE_JS.read_bytes()
        self.assertNotIn(b"\r", raw, "module must use LF endings only")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "module must not start with a BOM")
        raw.decode("utf-8")  # raises when the file is not valid UTF-8

    def test_this_test_file_is_lf_and_bom_free(self):
        raw = pathlib.Path(__file__).resolve().read_bytes()
        self.assertNotIn(b"\r", raw, "test file must use LF endings only")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "test file must not start with a BOM")

    def test_node_syntax_check(self):
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node is not installed")
        proc = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            "node --check failed:\nSTDOUT:\n%s\nSTDERR:\n%s" % (proc.stdout, proc.stderr),
        )

    def test_umd_dual_export(self):
        out = _run_node(_script(
            "console.log(JSON.stringify({ same: api === globalThis.WolfeDenTeamDenChannels,"
            " keys: Object.keys(api).length }));"
        ))
        self.assertTrue(out["same"], "require() must return the same object as window.WolfeDenTeamDenChannels")
        self.assertGreaterEqual(out["keys"], 30)

    def test_function_export_surface(self):
        names = [
            "escHtml", "parseTimestampMs", "classifyPresenceState", "formatClockTime",
            "formatRelativeTime", "looksLikeModelString", "groupChannelsForSidebar",
            "groupConsecutiveBursts", "resolveChannelAuthor", "parseMentionHandles",
            "analyzeComposerDraft", "filterMentionCandidates", "renderChannelsSidebarHtml",
            "renderChannelHeaderHtml", "renderChannelTimelineHtml",
            "renderChannelComposerHtml", "renderThreadDrawerBodyHtml",
            "createChannelController", "mountTeamDenChannels", "unmountTeamDenChannels",
        ]
        body = "var out = {};\n" + "".join(
            "out[%s] = typeof api[%s];\n" % (json.dumps(n), json.dumps(n)) for n in names
        ) + "console.log(JSON.stringify(out));"
        out = _run_node(_script(body))
        for name in names:
            self.assertEqual(out[name], "function", name + " must be exported as a function")

    def test_constants(self):
        out = _run_node(_script(r"""
console.log(JSON.stringify({
  burst: api.BURST_WINDOW_MS_DEFAULT,
  limit: api.OPEN_CHANNEL_LIMIT,
  broadcast: api.BROADCAST_HANDLES,
  quick: api.QUICK_REACTIONS,
  zero: api.ZERO_TOKEN_LABEL,
  suppressed: api.SUPPRESSED_LABEL,
  wakePrefix: api.WAKE_LABEL_PREFIX,
  power: api.WAKE_POWER_SUFFIX,
  hint: api.BROADCAST_HINT,
  noteKinds: api.NOTE_KINDS,
  eventKinds: api.EVENT_KINDS
}));
"""))
        self.assertEqual(out["burst"], 600000)
        self.assertEqual(out["limit"], 80)
        self.assertEqual(out["broadcast"], ["all", "everyone", "here", "channel", "pack", "team"])
        self.assertEqual(out["quick"], ["\U0001F44D", "\U0001F440", "✅", "\U0001F525"])
        self.assertEqual(out["zero"], "0 tokens · log only")
        self.assertEqual(out["suppressed"], "0 tokens · log only (wake suppressed)")
        self.assertEqual(out["wakePrefix"], "Will wake ")
        self.assertEqual(out["power"], "(<=10 msgs / 2KB)")
        self.assertIn("@handle", out["hint"])
        self.assertEqual(out["noteKinds"], ["note", "handoff", "ack", "summary"])
        self.assertEqual(
            out["eventKinds"],
            ["bead_event", "pr_event", "pulse_event", "deploy_event", "review_verdict", "system"],
        )

    def test_css_is_theme_safe_and_token_only(self):
        both = _run_node(_script(
            "console.log(JSON.stringify({"
            "css: api.TEAM_DEN_CHANNELS_CSS,"
            "mount: api.TEAM_DEN_CHANNELS_MOUNT_CSS"
            "}));"
        ))
        allowed = {"--surface", "--text", "--muted", "--border", "--accent"}
        # Both the component CSS and the mount chrome CSS follow the same
        # theme discipline: tokens only, no hex, no external assets.
        for key in ("css", "mount"):
            css = both[key]
            self.assertIn("var(--td-", css)
            self.assertNotIn("http://", css)
            self.assertNotIn("https://", css)
            self.assertNotIn("url(", css)
            self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "no hard-coded hex colours")
            # Only custom properties inside var() are theme tokens; class-name
            # modifiers like `.tdch-wake-pill--suppressed` are not.
            for token in sorted(set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", css))):
                self.assertTrue(
                    token.startswith("--td-") or token in allowed,
                    "unexpected CSS custom property " + token,
                )
        self.assertIn(
            '.tdch-sidebar[data-ui-mode="standard"] .tdch-row[data-tdch-quiet-hidden="true"] { display: none; }',
            both["css"],
        )
        # Mount chrome: container ids + mobile tuning, tokens-only colours.
        self.assertIn("#tdChannelsView", both["mount"])
        self.assertIn("var(--td-sidebar, var(--surface))", both["mount"])
        self.assertIn("@media (max-width: 760px)", both["mount"])

    def test_touch_target_css_min_44px(self):
        # Accessibility review (wp-m2a.3): the coarse-pointer / tablet media
        # block keeps every primary action >= 44px, using the real class names
        # the renderers emit. The composer has no send button (Enter posts),
        # so its inputs carry the floor instead.
        css = _run_node(_script(
            "console.log(JSON.stringify({css: api.TEAM_DEN_CHANNELS_MOUNT_CSS}));"
        ))["css"]
        head = "@media (pointer: coarse), (max-width: 1024px) {"
        self.assertIn(head, css)
        block = css.split(head, 1)[1]
        self.assertIn("min-height: 44px", block)
        self.assertIn("min-width: 44px", block)
        for sel in (
            ".tdch-new-btn", ".tdch-filter-chip", ".tdch-archive-btn",
            ".tdch-back-btn", ".tdch-react-btn", ".tdch-suppress-toggle",
            ".tdch-thread-submit", ".tdch-mention-item", ".tdch-pin-edit",
            ".tdch-burst-toggle", ".tdch-thread-pill", ".tdch-drawer-thread-tab",
        ):
            self.assertIn(sel, block, "touch-target block must size " + sel)
        for sel in (".tdch-composer-input", ".tdch-thread-reply-input"):
            self.assertIn(sel, block, "composer inputs keep the 44px floor")

    def test_index_html_wiring_order_and_anchors(self):
        # index.html loads channels BEFORE classic-channels-mount.js BEFORE
        # team-den-new-menu.js (wp-06a.90) and keeps every DOM anchor the mount
        # looks up.
        index = (ROOT / "packages" / "wolfeden" / "index.html").read_text(encoding="utf-8")
        channels_i = index.find('<script src="/js/team-den-channels.js">')
        mount_i = index.find('<script src="/js/classic-channels-mount.js">')
        menu_i = index.find('<script src="/js/team-den-new-menu.js">')
        self.assertNotEqual(channels_i, -1, "channels script tag missing")
        self.assertNotEqual(mount_i, -1, "classic-channels-mount script tag missing")
        self.assertNotEqual(menu_i, -1, "new-menu script tag missing")
        self.assertLess(channels_i, mount_i, "channels must load before classic-channels-mount")
        self.assertLess(mount_i, menu_i, "classic-channels-mount must load before new-menu")
        for anchor in (
            'id="appSidebar"', 'id="sessionList"', 'id="workspaceBody"',
            'id="sideDrawer"', 'id="threadHeader"', 'class="drawer-tabs"',
        ):
            self.assertIn(anchor, index, "mount anchor missing: " + anchor)


class TestDecisionBannerStripping(unittest.TestCase):
    # [Channels:...] cross-post DM banners (wp-m2a.3): the runtime prepends a
    # "[Channels: ...]" bracket banner to DM bubble text. The frozen index.html
    # must strip it (alone or stacked under [Pulse:...]) before rendering or
    # parsing, and the .msg-user branch must fall back to the raw text when
    # nothing but the banner remains.

    @classmethod
    def setUpClass(cls):
        cls.index = (ROOT / "packages" / "wolfeden" / "index.html").read_text(encoding="utf-8")

    def _strip_fn_src(self):
        start = self.index.index("function stripDecisionTurnPrefixes(rawText) {")
        end = self.index.index("\n  }\n", start) + len("\n  }\n")
        fn_src = self.index[start:end]
        self.assertIn("prefixRe", fn_src)
        self.assertIn("return text;", fn_src)
        return fn_src

    def test_prefix_re_covers_channels_banner(self):
        fn_src = self._strip_fn_src()
        self.assertIn(
            r"\[Channels:[^\]]*\]",
            fn_src,
            "prefixRe must strip [Channels: ...] DM banners",
        )

    def test_channels_dm_banner_strips_to_plain_text(self):
        fn_src = self._strip_fn_src()
        dm_banner = (
            "[Channels: #init-hl-hj7 (1 new), #init-wp-m2a (2 new) "
            "— GET /api/channels/ch_init_hl-hj7/messages?since=0]\n\nHello Sara"
        )
        stacked = "[Pulse: 5m wind-down]\n\n[Channels: 2 new]\n\nDecision (Ship?): Yes"
        banner_only = "[Channels: 2 new]\n"
        script = fn_src + "\nvar out = {};\n"
        script += "out.dm = stripDecisionTurnPrefixes(%s);\n" % json.dumps(dm_banner)
        script += "out.stacked = stripDecisionTurnPrefixes(%s);\n" % json.dumps(stacked)
        script += "out.bannerOnly = stripDecisionTurnPrefixes(%s);\n" % json.dumps(banner_only)
        # Mirror of the .msg-user branch expression:
        # stripDecisionTurnPrefixes(item.text || "") || (item.text || "")
        script += "out.msgUserDm = stripDecisionTurnPrefixes(%s) || %s;\n" % (
            json.dumps(dm_banner), json.dumps(dm_banner))
        script += "out.msgUserBannerOnly = stripDecisionTurnPrefixes(%s) || %s;\n" % (
            json.dumps(banner_only), json.dumps(banner_only))
        script += 'console.log(JSON.stringify(out));\n'
        out = _run_node(script)
        self.assertEqual(out["dm"], "Hello Sara")
        # Stacked banners fold down to the clean decision header that
        # parseDecisionResponseMessage consumes (the parse itself is asserted
        # in tests/test_action_card_response_style.py, where the parser ships).
        self.assertEqual(out["stacked"], "Decision (Ship?): Yes")
        self.assertEqual(out["bannerOnly"], "")
        # Normal DM text is stripped; a banner-only message keeps the raw text.
        self.assertEqual(out["msgUserDm"], "Hello Sara")
        self.assertEqual(out["msgUserBannerOnly"], banner_only)

    def test_msg_user_branch_applies_strip_with_raw_fallback(self):
        # Static: BOTH the markdown body and the copy button of the frozen
        # .msg-user branch use the strip-with-fallback expression, or
        # [Channels:...] banners leak into DM bubbles and the clipboard.
        self.assertIn(
            'renderMarkdown(stripDecisionTurnPrefixes(item.text || "") || (item.text || ""))',
            self.index,
        )
        self.assertIn(
            'makeCopyBtn(stripDecisionTurnPrefixes(item.text || "") || (item.text || ""))',
            self.index,
        )


class TestGroupChannelsForSidebar(unittest.TestCase):
    def _group(self, opts_js="{uiMode: 'standard', nowMs: T0}"):
        return _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(CHANNELS, COUNCILS, """ + opts_js + r""");
function ids(rows) { return rows.map(function (r) { return r.id; }); }
console.log(JSON.stringify({
  uiMode: g.uiMode,
  system: ids(g.system),
  initiatives: ids(g.initiatives),
  custom: ids(g.custom),
  councils: g.councils.map(function (r) { return r.id; }),
  archived: ids(g.archived),
  archivedCount: g.archivedCount,
  totalUnread: g.totalUnread,
  quiet: g.system.map(function (r) { return r.quietHidden; }),
  initLabels: g.initiatives.map(function (r) { return r.label + "|" + r.subLabel; }),
  councilLabel: g.councils.length ? g.councils[0].label : "",
  councilIsCouncil: g.councils.length ? Boolean(g.councils[0].isCouncil) : false
}));
"""))

    def test_system_order_pins_ops_pulse_then_deploys(self):
        out = self._group()
        self.assertEqual(out["system"], ["c-ops", "c-dep", "c-rel"])

    def test_initiatives_sorted_by_latest_activity_desc(self):
        out = self._group()
        # c-epic-b last_message_at T0-300000 is newer than c-epic-a T0-900000.
        self.assertEqual(out["initiatives"], ["c-epic-b", "c-epic-a"])

    def test_standard_mode_quiet_folds_read_system_rows(self):
        out = self._group()
        self.assertEqual(out["uiMode"], "standard")
        # ops-pulse (0 unread) and releases (0 unread) fold; deploys (3) shows.
        self.assertEqual(out["quiet"], [True, False, True])

    def test_power_mode_shows_every_system_row(self):
        out = self._group("{uiMode: 'power', nowMs: T0}")
        self.assertEqual(out["uiMode"], "power")
        self.assertEqual(out["quiet"], [False, False, False])

    def test_standard_initiative_labels_display_name_primary(self):
        out = self._group()
        self.assertEqual(out["initLabels"], ["Auth|#init-auth", "Channels UI|#init-channels"])

    def test_power_initiative_labels_slug_primary(self):
        out = self._group("{uiMode: 'power', nowMs: T0}")
        self.assertEqual(out["initLabels"], ["init-auth|Auth", "init-channels|Channels UI"])

    def test_archived_bucket_and_counts(self):
        out = self._group("{uiMode: 'standard', activeProjectId: 'p1', nowMs: T0}")
        self.assertEqual(out["archived"], ["c-arch"])
        self.assertEqual(out["archivedCount"], 1)
        self.assertEqual(out["custom"], ["c-custom"])

    def test_councils_project_fenced(self):
        out = self._group("{uiMode: 'standard', activeProjectId: 'p1', nowMs: T0}")
        self.assertEqual(out["councils"], ["cn1"])
        self.assertEqual(out["councilLabel"], "Design Council")
        self.assertTrue(out["councilIsCouncil"])
        out_unfenced = self._group()
        self.assertEqual(out_unfenced["councils"], ["cn1", "cn2"])

    def test_total_unread_project_fenced_vs_all(self):
        out = self._group("{uiMode: 'standard', activeProjectId: 'p1', nowMs: T0}")
        # p1 active only: deploys 3 + epic-a 2 + general 1 = 6 (archived excluded).
        self.assertEqual(out["totalUnread"], 6)
        out_all = _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(CHANNELS, COUNCILS, { uiMode: "standard", nowMs: T0 });
console.log(JSON.stringify({ totalUnread: g.totalUnread }));
"""))
        # Unfenced adds c-p2 (7); archived 9 still excluded.
        self.assertEqual(out_all["totalUnread"], 13)

    def test_default_ui_mode_is_standard(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(CHANNELS, COUNCILS);
console.log(JSON.stringify({ uiMode: g.uiMode, quiet: g.system.map(function (r) { return r.quietHidden; }) }));
"""))
        self.assertEqual(out["uiMode"], "standard")
        self.assertEqual(out["quiet"], [True, False, True])

    def test_empty_and_null_inputs_are_safe(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(null, null, { uiMode: "standard", nowMs: T0 });
console.log(JSON.stringify({
  system: g.system.length, initiatives: g.initiatives.length, custom: g.custom.length,
  councils: g.councils.length, archived: g.archived.length, totalUnread: g.totalUnread
}));
"""))
        self.assertEqual(
            out,
            {"system": 0, "initiatives": 0, "custom": 0, "councils": 0, "archived": 0, "totalUnread": 0},
        )


class TestGroupConsecutiveBursts(unittest.TestCase):
    def _bursts(self, msgs_js, opts_js="undefined"):
        return _run_node(_script(FIXTURES_JS + r"""
var msgs = """ + msgs_js + r""";
var groups = api.groupConsecutiveBursts(msgs, """ + opts_js + r""");
console.log(JSON.stringify({ trace: shape(groups), groups: groups.map(function (g) {
  return g.type === "burst"
    ? { type: "burst", id: g.id, count: g.count, latest: g.latest.id, sender: g.senderHandle,
        earlier: g.earlier.map(function (m) { return m.id; }), authorHandle: (g.author && g.author.handle) || "" }
    : { type: "single", id: g.message.id };
}) }));
"""))

    def test_default_window_collapses_consecutive_same_sender(self):
        out = self._bursts(r"""[
          mkMsg("m1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("m2", 2, agentAuthor("sable", "Sable"), T0 + 60000),
          mkMsg("m3", 3, agentAuthor("sable", "Sable"), T0 + 120000)
        ]""")
        self.assertEqual(out["trace"], ["burst:3:m3:sable"])
        burst = out["groups"][0]
        self.assertEqual(burst["count"], 3)
        self.assertEqual(burst["earlier"], ["m1", "m2"])
        self.assertEqual(burst["latest"], "m3")
        self.assertEqual(burst["sender"], "sable")
        self.assertEqual(burst["authorHandle"], "sable")
        self.assertTrue(burst["id"].startswith("burst:"))

    def test_gap_over_window_splits(self):
        out = self._bursts(r"""[
          mkMsg("b1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("b2", 2, agentAuthor("sable", "Sable"), T0 + 300000),
          mkMsg("b3", 3, agentAuthor("sable", "Sable"), T0 + 1200000)
        ]""")
        self.assertEqual(out["trace"], ["burst:2:b2:sable", "single:b3"])

    def test_boundary_gap_exactly_window_collapses(self):
        out = self._bursts(r"""[
          mkMsg("g1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("g2", 2, agentAuthor("sable", "Sable"), T0 + 600000)
        ]""")
        self.assertEqual(out["trace"], ["burst:2:g2:sable"])

    def test_human_message_interrupts_burst(self):
        out = self._bursts(r"""[
          mkMsg("d1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("d2", 2, agentAuthor("sable", "Sable"), T0 + 60000),
          mkMsg("dh", 3, humanAuthor("dion", "Dion"), T0 + 120000),
          mkMsg("d4", 4, agentAuthor("sable", "Sable"), T0 + 180000)
        ]""")
        self.assertEqual(out["trace"], ["burst:2:d2:sable", "single:dh", "single:d4"])

    def test_pinned_message_interrupts_burst(self):
        out = self._bursts(r"""[
          mkMsg("e1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("e2", 2, agentAuthor("sable", "Sable"), T0 + 60000),
          mkMsg("e3", 3, agentAuthor("sable", "Sable"), T0 + 120000, { pinned: true }),
          mkMsg("e4", 4, agentAuthor("sable", "Sable"), T0 + 180000),
          mkMsg("e5", 5, agentAuthor("sable", "Sable"), T0 + 240000)
        ]""")
        self.assertEqual(out["trace"], ["burst:2:e2:sable", "single:e3", "burst:2:e5:sable"])

    def test_meta_pinned_disqualifies(self):
        out = self._bursts(r"""[
          mkMsg("p1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("p2", 2, agentAuthor("sable", "Sable"), T0 + 60000, { meta: { pinned: true } })
        ]""")
        self.assertEqual(out["trace"], ["single:p1", "single:p2"])

    def test_decision_card_interrupts(self):
        out = self._bursts(r"""[
          mkMsg("f1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("f2", 2, agentAuthor("sable", "Sable"), T0 + 60000, { meta: { card_type: "decision" } }),
          mkMsg("f3", 3, agentAuthor("sable", "Sable"), T0 + 120000),
          mkMsg("f4", 4, agentAuthor("sable", "Sable"), T0 + 180000)
        ]""")
        self.assertEqual(out["trace"], ["single:f1", "single:f2", "burst:2:f4:sable"])

    def test_decision_card_kind_disqualifies(self):
        out = self._bursts(r"""[
          mkMsg("k1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("k2", 2, agentAuthor("sable", "Sable"), T0 + 60000, { kind: "decision_card" })
        ]""")
        self.assertEqual(out["trace"], ["single:k1", "single:k2"])

    def test_thread_root_with_replies_disqualifies(self):
        out = self._bursts(r"""[
          mkMsg("r1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("r2", 2, agentAuthor("sable", "Sable"), T0 + 60000, { reply_count: 2 })
        ]""")
        self.assertEqual(out["trace"], ["single:r1", "single:r2"])

    def test_threaded_replies_never_join_bursts(self):
        out = self._bursts(r"""[
          mkMsg("i1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("i2", 2, agentAuthor("rook", "Rook"), T0 + 60000, { thread_root_id: "i1" }),
          mkMsg("i3", 3, agentAuthor("wren", "Wren"), T0 + 120000, { thread_root_id: "i1" })
        ]""")
        self.assertEqual(out["trace"], ["single:i1", "single:i2", "single:i3"])

    def test_mixed_senders_split(self):
        out = self._bursts(r"""[
          mkMsg("s1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("s2", 2, agentAuthor("rook", "Rook"), T0 + 60000),
          mkMsg("s3", 3, agentAuthor("sable", "Sable"), T0 + 120000)
        ]""")
        self.assertEqual(out["trace"], ["single:s1", "single:s2", "single:s3"])

    def test_system_pair_collapses_with_system_sender(self):
        out = self._bursts(r"""[
          mkMsg("z1", 1, sysAuthor(), T0),
          mkMsg("z2", 2, sysAuthor(), T0 + 60000, { kind: "system" })
        ]""")
        self.assertEqual(out["trace"], ["burst:2:z2:system"])
        self.assertEqual(out["groups"][0]["id"], "burst:z1:z2")

    def test_custom_window_ms(self):
        msgs = r"""[
          mkMsg("w1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("w2", 2, agentAuthor("sable", "Sable"), T0 + 90000)
        ]"""
        self.assertEqual(self._bursts(msgs, "{windowMs: 60000}")["trace"], ["single:w1", "single:w2"])
        out = self._bursts(msgs, "{windowMs: 120000}")
        self.assertEqual(out["trace"], ["burst:2:w2:sable"])

    def test_single_and_empty_inputs(self):
        out = self._bursts(r"""[mkMsg("only", 1, agentAuthor("sable", "Sable"), T0)]""")
        self.assertEqual(out["trace"], ["single:only"])
        out_empty = self._bursts("[]")
        self.assertEqual(out_empty["trace"], [])
        out_null = _run_node(_script(FIXTURES_JS + r"""
console.log(JSON.stringify({ trace: shape(api.groupConsecutiveBursts(null)) }));
"""))
        self.assertEqual(out_null["trace"], [])

    def test_unparseable_timestamp_splits(self):
        out = self._bursts(r"""[
          { id: "n1", seq: 1, author: agentAuthor("sable", "Sable"), ts: null, body: "a", kind: "note" },
          { id: "n2", seq: 2, author: agentAuthor("sable", "Sable"), ts: iso(T0), body: "b", kind: "note" }
        ]""")
        self.assertEqual(out["trace"], ["single:n1", "single:n2"])


class TestResolveChannelAuthor(unittest.TestCase):
    def _resolve(self, author_js, alphas_js="ALPHAS"):
        return _run_node(_script(FIXTURES_JS + r"""
var a = api.resolveChannelAuthor(""" + author_js + r""", """ + alphas_js + r""");
console.log(JSON.stringify(a));
"""))

    def test_legacy_torin_resolves_to_rook_via_roster(self):
        a = self._resolve(r'{ kind: "agent", handle: "torin" }')
        self.assertEqual(a["displayName"], "Rook")
        self.assertEqual(a["handle"], "rook")
        self.assertEqual(a["avatarEmoji"], "♜")  # chess-king PFP from the roster
        self.assertTrue(a["resolved"])
        self.assertEqual(a["resolvedVia"], "roster")
        self.assertEqual(a["originalHandle"], "torin")
        self.assertFalse(a["isSystem"])
        self.assertFalse(a["isHuman"])

    def test_legacy_torin_falls_back_without_roster(self):
        a = self._resolve(r'{ kind: "agent", handle: "torin" }', "[]")
        self.assertEqual(a["displayName"], "Rook")
        self.assertEqual(a["resolvedVia"], "legacy")
        self.assertEqual(a["handle"], "torin")
        self.assertEqual(a["avatarEmoji"], "\U0001F916")

    def test_roster_alias_handles_key_form(self):
        a = self._resolve(
            r'{ kind: "agent", handle: "torin" }',
            r'[{ handle: "rook", name: "Rook", alias_handles: ["torin"], avatar_emoji: "♜" }]',
        )
        self.assertEqual(a["displayName"], "Rook")
        self.assertEqual(a["handle"], "rook")
        self.assertEqual(a["resolvedVia"], "roster")

    def test_author_own_alias_handles_resolve(self):
        a = self._resolve(r'{ kind: "agent", handle: "x9", alias_handles: ["torin"] }')
        self.assertEqual(a["displayName"], "Rook")
        self.assertEqual(a["handle"], "rook")
        self.assertEqual(a["resolvedVia"], "roster")

    def test_map_shaped_roster(self):
        a = self._resolve(
            r'{ kind: "agent", handle: "sab" }',
            r'{ sab: { name: "Sable", avatar_emoji: "🦊", role: "beta" } }',
        )
        self.assertEqual(a["displayName"], "Sable")
        self.assertEqual(a["handle"], "sab")
        self.assertEqual(a["avatarEmoji"], "\U0001F98A")
        self.assertEqual(a["resolvedVia"], "roster")

    def test_display_name_first_token_matches_roster(self):
        a = self._resolve(r'{ kind: "agent", handle: "z8", display_name: "Rook the Bold" }')
        self.assertEqual(a["displayName"], "Rook")
        self.assertEqual(a["handle"], "rook")
        self.assertEqual(a["resolvedVia"], "roster")

    def test_author_level_emoji_key_and_capitalized_fallback(self):
        a = self._resolve(r'{ kind: "agent", handle: "ghost9", emoji: "👻" }')
        self.assertEqual(a["displayName"], "Ghost9")
        self.assertEqual(a["avatarEmoji"], "\U0001F47B")

    def test_system_author(self):
        a = self._resolve(r"{ kind: 'system' }")
        self.assertEqual(a["displayName"], "System")
        self.assertEqual(a["avatarEmoji"], "⚙️")
        self.assertTrue(a["isSystem"])
        self.assertFalse(a["isHuman"])
        self.assertEqual(a["handle"], "system")

    def test_human_author(self):
        a = self._resolve(r'{ kind: "human", handle: "dion", display_name: "Dion" }')
        self.assertEqual(a["displayName"], "Dion")
        self.assertTrue(a["isHuman"])
        self.assertFalse(a["isSystem"])
        self.assertEqual(a["avatarEmoji"], "\U0001F464")
        bare = self._resolve(r'{ kind: "human", handle: "maya" }')
        self.assertEqual(bare["displayName"], "Maya")
        bloomed = self._resolve(r'{ kind: "human", handle: "ana", display_name: "Ana", avatar_emoji: "🌸" }')
        self.assertEqual(bloomed["avatarEmoji"], "\U0001F338")

    def test_model_string_handles_never_reach_display(self):
        cases = [
            (r'{ kind: "agent", handle: "gemini-4-pro" }', "gemini-4-pro"),
            (r'{ kind: "agent", handle: "basalt/llama-3-70b" }', "basalt/llama-3-70b"),
            (r'{ kind: "agent", handle: "gpt-5-mini" }', "gpt-5-mini"),
        ]
        for author_js, model in cases:
            a = self._resolve(author_js)
            self.assertEqual(a["displayName"], "Agent", model)
            self.assertEqual(a["avatarEmoji"], "\U0001F916", model)
            self.assertNotIn(model.split("/")[0].split("-")[0], a["displayName"].lower())

    def test_model_string_display_names_fall_back_to_handle(self):
        a = self._resolve(r'{ kind: "agent", handle: "w1", display_name: "claude-opus-4-5" }')
        self.assertEqual(a["displayName"], "W1")
        b = self._resolve(r'{ kind: "agent", handle: "w2", display_name: "basalt/llama-3-70b" }')
        self.assertEqual(b["displayName"], "W2")

    def test_dump_contains_no_model_vendor_strings(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var authors = [
  { kind: "agent", handle: "g9", display_name: "gemini-4-pro" },
  { kind: "agent", handle: "h8", display_name: "claude-opus-4-5" },
  { kind: "agent", handle: "h7", avatar_emoji: "basalt" },
  { kind: "agent", handle: "torin" }
];
var dump = JSON.stringify(authors.map(function (a) { return api.resolveChannelAuthor(a, ALPHAS); }));
var vendors = ["gemini", "claude", "basalt", "llama", "gpt"];
var leaks = vendors.filter(function (v) { return dump.indexOf(v) !== -1; });
console.log(JSON.stringify({ leaks: leaks, dump: dump }));
"""))
        self.assertEqual(out["leaks"], [])
        self.assertIn("Rook", out["dump"])
        self.assertIn("\U0001F916", out["dump"])  # vendor-token emoji replaced by the agent fallback


class TestComposerMentions(unittest.TestCase):
    def test_parse_mention_handles_mirrors_channels_py(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var cases = [
  "hey @sable and @rook",
  "run `@sable` now",
  "```\n@all ping @sable\n```",
  "before ```\n@sable\n``` after @rook",
  "PING @SABLE @Rook",
  "@a @ab",
  "foo@sable",
  "@sable @sable @sab",
  "",
  null
];
var out = cases.map(function (c) { return api.parseMentionHandles(c); });
console.log(JSON.stringify(out));
"""))
        self.assertEqual(out[0], ["sable", "rook"])
        self.assertEqual(out[1], [], "inline code spans never wake")
        self.assertEqual(out[2], [], "fenced blocks never wake")
        self.assertEqual(out[3], ["rook"])
        self.assertEqual(out[4], ["sable", "rook"])
        self.assertEqual(out[5], ["ab"], "single-char handles are not mentions")
        self.assertEqual(out[6], [], "@ inside a word is not a mention")
        self.assertEqual(out[7], ["sable", "sab"])
        self.assertEqual(out[8], [])
        self.assertEqual(out[9], [])

    def test_zero_token_default_preview(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("", ALPHAS, {});
console.log(JSON.stringify({
  mentions: a.mentions, wake: a.wakeTargets, broadcasts: a.broadcasts,
  unknown: a.unknownMentions, hint: a.broadcastHint,
  mode: a.wakePreview.mode, label: a.wakePreview.label,
  hasTargets: Object.prototype.hasOwnProperty.call(a.wakePreview, "targets")
}));
"""))
        self.assertEqual(out["mentions"], [])
        self.assertEqual(out["wake"], [])
        self.assertEqual(out["broadcasts"], [])
        self.assertEqual(out["unknown"], [])
        self.assertEqual(out["hint"], "")
        self.assertEqual(out["mode"], "zero_token")
        self.assertEqual(out["label"], "0 tokens · log only")
        self.assertFalse(out["hasTargets"], "zero_token preview carries no targets key")

    def test_wake_preview_for_agent_mention(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("ship it @sable", ALPHAS, {});
console.log(JSON.stringify({
  mentions: a.mentions, mode: a.wakePreview.mode, label: a.wakePreview.label,
  power: a.wakePreview.powerSuffix, targets: a.wakeTargets
}));
"""))
        self.assertEqual(out["mentions"], ["sable"])
        self.assertEqual(out["mode"], "wake")
        self.assertEqual(out["label"], "Will wake Sable")
        self.assertEqual(out["power"], "(<=10 msgs / 2KB)")
        self.assertEqual(len(out["targets"]), 1)
        t = out["targets"][0]
        self.assertEqual(t["handle"], "sable")
        self.assertEqual(t["displayName"], "Sable")
        self.assertEqual(t["source"], "roster")
        self.assertEqual(t["avatarEmoji"], "\U0001F98A")

    def test_suppressed_wake_preview(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@sable", ALPHAS, { suppressWake: true });
console.log(JSON.stringify({
  mode: a.wakePreview.mode, label: a.wakePreview.label,
  targets: a.wakeTargets.length,
  hasPower: Object.prototype.hasOwnProperty.call(a.wakePreview, "powerSuffix")
}));
"""))
        self.assertEqual(out["mode"], "suppressed")
        self.assertEqual(out["label"], "0 tokens · log only (wake suppressed)")
        self.assertEqual(out["targets"], 1)
        self.assertFalse(out["hasPower"])

    def test_broadcast_handles_never_wake(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@all @here", ALPHAS, {});
var b = api.analyzeComposerDraft("@all @everyone @here @channel @pack @team", ALPHAS, {});
console.log(JSON.stringify({
  broadcasts: a.broadcasts, wake: a.wakeTargets.length, mode: a.wakePreview.mode,
  hint: a.broadcastHint, hintIsConstant: a.broadcastHint === api.BROADCAST_HINT,
  allBroadcasts: b.broadcasts.length
}));
"""))
        self.assertEqual(out["broadcasts"], ["all", "here"])
        self.assertEqual(out["wake"], 0)
        self.assertEqual(out["mode"], "zero_token")
        self.assertEqual(out["hint"], "Broadcasts don't wake agents — pick a specific @handle.")
        self.assertTrue(out["hintIsConstant"])
        self.assertEqual(out["allBroadcasts"], 6)

    def test_legacy_alias_mention_wakes_rook(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@torin please review", ALPHAS, {});
console.log(JSON.stringify({ label: a.wakePreview.label, targets: a.wakeTargets.map(function (t) { return t.handle; }) }));
"""))
        self.assertEqual(out["label"], "Will wake Rook")
        self.assertEqual(out["targets"], ["rook"])

    def test_session_fallback_resolution(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@wren", [], {
  sessions: [{ id: "th1", alpha_handle: "wren", display_title: "Wren Pup", role: "pup" }]
});
console.log(JSON.stringify({ targets: a.wakeTargets }));
"""))
        self.assertEqual(len(out["targets"]), 1)
        t = out["targets"][0]
        self.assertEqual(t["source"], "session")
        self.assertEqual(t["threadId"], "th1")
        self.assertEqual(t["displayName"], "Wren Pup")
        self.assertEqual(t["role"], "pup")

    def test_unknown_mention_reported(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@nobody99", ALPHAS, {});
console.log(JSON.stringify({
  unknown: a.unknownMentions, wake: a.wakeTargets.length, mode: a.wakePreview.mode, hint: a.broadcastHint
}));
"""))
        self.assertEqual(out["unknown"], ["nobody99"])
        self.assertEqual(out["wake"], 0)
        self.assertEqual(out["mode"], "zero_token")
        self.assertEqual(out["hint"], "")

    def test_duplicate_resolved_targets_collapse(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@sable @sab", ALPHAS, {});
console.log(JSON.stringify({ mentions: a.mentions, targets: a.wakeTargets.length }));
"""))
        self.assertEqual(out["mentions"], ["sable", "sab"])
        self.assertEqual(out["targets"], 1, "alias and handle of the same Alpha collapse to one wake target")

    def test_mixed_broadcast_and_agent(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var a = api.analyzeComposerDraft("@all @rook", ALPHAS, {});
console.log(JSON.stringify({
  broadcasts: a.broadcasts, targets: a.wakeTargets.map(function (t) { return t.handle; }),
  mode: a.wakePreview.mode, label: a.wakePreview.label, hint: a.broadcastHint !== ""
}));
"""))
        self.assertEqual(out["broadcasts"], ["all"])
        self.assertEqual(out["targets"], ["rook"])
        self.assertEqual(out["mode"], "wake")
        self.assertEqual(out["label"], "Will wake Rook")
        self.assertTrue(out["hint"])

    def test_candidate_filter_prefix_ranking(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var sa = api.filterMentionCandidates("sa", ALPHAS, []);
var tor = api.filterMentionCandidates("tor", ALPHAS, []);
var wr = api.filterMentionCandidates("wr", ALPHAS, []);
var empty = api.filterMentionCandidates("", ALPHAS, []);
console.log(JSON.stringify({
  sa: sa.map(function (c) { return c.handle; }),
  tor: tor.map(function (c) { return c.handle; }),
  wr: wr,
  empty: empty.map(function (c) { return c.handle; }),
  keys: JSON.stringify(Object.keys(sa[0]))
}));
"""))
        self.assertEqual(out["sa"], ["sable"])
        self.assertEqual(out["tor"], ["rook"], "alias-prefix rank beats nothing else")
        self.assertEqual(out["wr"][0]["handle"], "wren")
        self.assertEqual(out["wr"][0]["stackLabel"], "sonnet")
        self.assertEqual(out["wr"][0]["role"], "pup")
        self.assertEqual(out["empty"], ["rook", "sable", "wren"])
        self.assertEqual(
            out["keys"],
            '["handle","displayName","avatarEmoji","presence","role","stackLabel"]',
        )

    def test_candidate_rank_ordering_handle_alias_name_substring(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var roster = [
  { handle: "robot2", name: "Rob", aliases: [] },
  { handle: "teamlead1", name: "Robin", aliases: [] },
  { handle: "sable", name: "Sable", aliases: ["sab"] }
];
var ro = api.filterMentionCandidates("ro", roster, []).map(function (c) { return c.handle; });
var abl = api.filterMentionCandidates("abl", roster, []).map(function (c) { return c.handle; });
console.log(JSON.stringify({ ro: ro, abl: abl }));
"""))
        self.assertEqual(out["ro"], ["robot2", "teamlead1"], "handle prefix (0) beats name prefix (2)")
        self.assertEqual(out["abl"], ["sable"], "substring hit (4) still surfaces")

    def test_candidate_presence_ranking_and_cap(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var sessions = [
  { alpha_handle: "sable", status: "working" },
  { alpha_handle: "wren", status: "blocked" }
];
var ordered = api.filterMentionCandidates("", ALPHAS, sessions).map(function (c) {
  return c.handle + ":" + c.presence;
});
var many = [];
for (var i = 1; i <= 12; i += 1) { many.push({ handle: "agent" + i, name: "Agent" + i }); }
var capped = api.filterMentionCandidates("", many, []).length;
console.log(JSON.stringify({ ordered: ordered, capped: capped }));
"""))
        self.assertEqual(out["ordered"], ["sable:working", "wren:blocked", "rook:idle"])
        self.assertEqual(out["capped"], 8, "candidate list caps at MENTION_CANDIDATE_CAP")

    def test_candidate_filter_excludes_broadcast_handles(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var roster = ALPHAS.concat([{ handle: "all", name: "All" }, { handle: "team", name: "Team" }]);
var cands = api.filterMentionCandidates("", roster, []).map(function (c) { return c.handle; });
console.log(JSON.stringify({ cands: cands }));
"""))
        self.assertNotIn("all", out["cands"])
        self.assertNotIn("team", out["cands"])
        self.assertIn("sable", out["cands"])


class TestRenderers(unittest.TestCase):
    def test_sidebar_structure_order_and_hooks(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(CHANNELS, COUNCILS, { uiMode: "standard", activeProjectId: "p1", nowMs: T0 });
var html = api.renderChannelsSidebarHtml(g, "c-epic-a", { uiMode: "standard" });
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertIn('<div class="tdch-sidebar" data-ui-mode="standard" data-tdch-collapsed="false">', html)
        self.assertIn('data-tdch-channels-toggle="true"', html)
        self.assertIn('<span class="tdch-sidebar-title">Channels</span>', html)
        self.assertNotIn(">[+]</button>", html, "literal [+] buttons moved to unified + New menu")
        self.assertIn('data-channel-new="channel"', html)
        # Active row: exact attribute order (class -> id -> kind -> aria-current).
        self.assertIn(
            '<button type="button" class="tdch-row is-active" data-channel-id="c-epic-a"'
            ' data-tdch-kind="initiative" aria-current="true">',
            html,
        )
        # Standard-mode quiet fold hook on the read system rows.
        self.assertIn(
            '<button type="button" class="tdch-row tdch-row--quiet" data-channel-id="c-ops"'
            ' data-tdch-kind="system" data-tdch-quiet-hidden="true">',
            html,
        )
        i_sys = html.index('data-tdch-group="system"')
        i_init = html.index('data-tdch-group="initiatives"')
        i_custom = html.index('data-tdch-group="custom"')
        i_council = html.index('data-tdch-group="councils"')
        self.assertLess(i_sys, i_init)
        self.assertLess(i_init, i_custom)
        self.assertLess(i_custom, i_council)
        self.assertIn('<details class="tdch-archived" data-tdch-archived="true">', html)
        self.assertIn("▸ Archived (1)", html)
        self.assertIn('data-unread-count="3"', html)
        self.assertIn('data-council-id="cn1"', html)
        self.assertIn("⚖", html)  # council hash glyph
        self.assertIn("tdch-init-dot", html)
        self.assertIn('<span class="tdch-row-sublabel">#init-channels</span>', html)

    def test_global_view_renders_project_hint_not_silent_empty(self):
        # wp-m2a.7 (brg_cab79f438e): in the global/"All Projects" view
        # channels are project-scoped (unscoped GET /api/channels is a 400),
        # so the old markup rendered a silently empty section. An empty
        # activeProjectId with zero channel rows must show the project-pick
        # hint and drop the Add-channel row (its POST would 400).
        out = _run_node(_script(FIXTURES_JS + r"""
var html = api.renderChannelsSidebarHtml({}, "", { uiMode: "standard", activeProjectId: "" });
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertIn('data-tdch-global-hint="true"', html)
        self.assertIn("Pick a project", html)
        self.assertNotIn('data-channel-new="channel"', html)
        self.assertNotIn("data-channel-id=", html)
        # The section chrome still renders (the toggle stays clickable).
        self.assertIn('data-tdch-channels-toggle="true"', html)

    def test_hint_only_for_explicit_empty_project(self):
        # A real project id, and legacy callers that pass no activeProjectId
        # at all, keep the Add-channel row and never show the hint.
        out = _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(CHANNELS, COUNCILS, { uiMode: "standard", activeProjectId: "p1", nowMs: T0 });
var withProject = api.renderChannelsSidebarHtml(g, "", { uiMode: "standard", activeProjectId: "p1" });
var legacy = api.renderChannelsSidebarHtml(g, "", { uiMode: "standard" });
var emptyProjectRows = api.groupChannelsForSidebar(CHANNELS, COUNCILS, { uiMode: "standard", activeProjectId: "", nowMs: T0 });
var globalWithRows = api.renderChannelsSidebarHtml(emptyProjectRows, "", { uiMode: "standard", activeProjectId: "" });
console.log(JSON.stringify({
  withProject: withProject, legacy: legacy, globalWithRows: globalWithRows
}));
"""))
        self.assertIn('data-channel-new="channel"', out["withProject"])
        self.assertNotIn("tdch-global-hint", out["withProject"])
        self.assertIn('data-channel-new="channel"', out["legacy"])
        self.assertNotIn("tdch-global-hint", out["legacy"])
        # Rows present (global fence lets all through) -> no hint, add row kept.
        self.assertIn("data-channel-id=", out["globalWithRows"])
        self.assertNotIn("tdch-global-hint", out["globalWithRows"])
        self.assertIn('data-channel-new="channel"', out["globalWithRows"])

    def test_sidebar_power_mode_has_no_quiet_fold(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var g = api.groupChannelsForSidebar(CHANNELS, COUNCILS, { uiMode: "power", activeProjectId: "p1", nowMs: T0 });
var html = api.renderChannelsSidebarHtml(g, null, { uiMode: "power" });
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertIn('data-ui-mode="power"', html)
        self.assertNotIn("tdch-row--quiet", html)
        self.assertNotIn("data-tdch-quiet-hidden", html)
        self.assertIn('<span class="tdch-row-label">init-channels</span>', html)

    def test_header_structure_48px_chips_epic_and_pin(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var ch = CHANNELS.filter(function (c) { return c.id === "c-epic-a"; })[0];
var html = api.renderChannelHeaderHtml(ch, {});
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertIn('<div class="tdch-header-wrap" data-channel-header-wrap-id="c-epic-a">', html)
        self.assertIn(
            '<header class="tdch-header" data-channel-header-id="c-epic-a"'
            ' data-channel-kind="initiative" style="height:48px">',
            html,
        )
        self.assertIn('<span class="tdch-header-slug">#init-channels</span>', html)
        self.assertIn('<span class="tdch-header-title">Channels UI</span>', html)
        self.assertIn('data-open-epic="epic-1"', html)
        self.assertIn(">Epic epic-1</button>", html)
        self.assertIn("0-token Feed", html)
        self.assertIn(
            '<button type="button" role="tab" class="tdch-filter-chip is-active"'
            ' data-channel-filter="all" aria-selected="true">All</button>',
            html,
        )
        self.assertIn(
            '<button type="button" role="tab" class="tdch-filter-chip"'
            ' data-channel-filter="notes" aria-selected="false">Notes</button>',
            html,
        )
        self.assertIn(
            '<button type="button" class="tdch-archive-btn" data-channel-archive="c-epic-a"'
            ' data-channel-archive-state="active" title="Archive channel">Archive</button>',
            html,
        )
        self.assertIn('data-tdch-pin-banner="c-epic-a"', html)
        self.assertIn('data-tdch-pin-open="false"', html)
        self.assertIn("\U0001F4CC", html)  # pin icon
        self.assertIn('<span class="tdch-pin-text">Ship the channel UI.</span>', html)
        self.assertIn('<button type="button" class="tdch-pin-edit" data-channel-edit-pin="c-epic-a">Edit</button>', html)

    def test_header_system_archive_disabled_and_archived_unarchive(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var sysCh = CHANNELS.filter(function (c) { return c.id === "c-ops"; })[0];
var archCh = CHANNELS.filter(function (c) { return c.id === "c-arch"; })[0];
console.log(JSON.stringify({
  sys: api.renderChannelHeaderHtml(sysCh, {}),
  arch: api.renderChannelHeaderHtml(archCh, {})
}));
"""))
        self.assertIn('disabled title="System channels cannot be archived"', out["sys"])
        self.assertIn(
            '<button type="button" class="tdch-archive-btn" data-channel-archive="c-arch"'
            ' data-channel-archive-state="archived" title="Unarchive channel">Unarchive</button>',
            out["arch"],
        )
        self.assertNotIn("tdch-pin-banner", out["arch"], "empty pinned summary must not render banner")
        self.assertNotIn("No pinned summary yet", out["arch"])
        self.assertIn('data-channel-edit-pin="c-arch"', out["arch"])

    def test_header_filter_chip_activation(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var ch = CHANNELS.filter(function (c) { return c.id === "c-epic-a"; })[0];
var html = api.renderChannelHeaderHtml(ch, { filter: "notes" });
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertIn('class="tdch-filter-chip is-active" data-channel-filter="notes" aria-selected="true"', html)
        self.assertIn('class="tdch-filter-chip" data-channel-filter="all" aria-selected="false"', html)

    def test_timeline_burst_card_collapsed_and_expanded(self):
        msgs_js = r"""[
          mkMsg("t1", 1, agentAuthor("sable", "Sable"), T0),
          mkMsg("t2", 2, agentAuthor("sable", "Sable"), T0 + 60000),
          mkMsg("t3", 3, agentAuthor("sable", "Sable"), T0 + 120000),
          mkMsg("s5", 4, agentAuthor("rook", "Rook"), T0 + 180000)
        ]"""
        out = _run_node(_script(FIXTURES_JS + r"""
var msgs = """ + msgs_js + r""";
var opts = { nowMs: T0 + 600000, alphas: ALPHAS };
console.log(JSON.stringify({
  collapsed: api.renderChannelTimelineHtml(msgs, opts),
  expanded: api.renderChannelTimelineHtml(msgs, Object.assign({ expandedBurstIds: ["burst:t1:t3"] }, opts))
}));
"""))
        html = out["collapsed"]
        self.assertIn('<div class="tdch-timeline" data-channel-timeline="true">', html)
        self.assertIn('<article class="tdch-burst" data-burst-id="burst:t1:t3" data-burst-expanded="false">', html)
        self.assertIn(">3 updates</span>", html)
        self.assertIn('<div class="tdch-burst-earlier" data-burst-earlier="burst:t1:t3" hidden>', html)
        self.assertIn(
            '<button type="button" class="tdch-burst-toggle" data-burst-toggle="burst:t1:t3">Show 2 earlier</button>',
            html,
        )
        self.assertIn(
            '<article class="tdch-msg" data-msg-id="s5" data-msg-seq="4" data-msg-kind="note">', html
        )
        self.assertIn('data-quick-react-for="s5"', html)
        self.assertEqual(html.count('class="tdch-react-btn"'), 4, "quick-react bar on the single card only")
        expanded = out["expanded"]
        self.assertIn('data-burst-expanded="true"', expanded)
        self.assertIn(">Hide earlier</button>", expanded)
        self.assertNotIn('data-burst-earlier="burst:t1:t3" hidden', expanded)
        self.assertIn('<div class="tdch-burst-earlier" data-burst-earlier="burst:t1:t3">', expanded)
        self.assertIn('<div class="tdch-burst-earlier-item" data-msg-id="t1">', expanded)

    def test_timeline_thread_pill_event_pill_and_author(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var root = mkMsg("t4", 5, agentAuthor("rook", "Rook"), T0, {
  reply_count: 2, reply_authors: ["Rook", "Sable"], last_reply_at: iso(T0 + 360000)
});
var ev = mkMsg("ev1", 6, sysAuthor(), T0 + 60000, { kind: "pr_event" });
var legacy = mkMsg("au1", 7, { kind: "agent", handle: "torin", display_name: "torin" }, T0 + 120000);
var nl = mkMsg("nl1", 8, agentAuthor("sable", "Sable"), T0 + 180000, { body: "line1\nline2" });
var html = api.renderChannelTimelineHtml([root, ev, legacy, nl], {
  nowMs: T0 + 960000, alphas: ALPHAS
});
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertIn('data-open-channel-thread="t4"', html)
        self.assertIn(
            "\U0001F9F5 2 replies · Rook, Sable · Last reply 10m ago · View thread",
            html,
        )
        self.assertIn('data-channel-event-kind="pr_event"', html)
        self.assertIn(">PR event</span>", html)
        self.assertIn('<span class="tdch-msg-author">Rook</span>', html)
        self.assertNotIn("torin", html, "legacy handle must never render")
        self.assertIn("line1<br>line2", html)

    def test_timeline_reactions_and_empty_state(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var rc = mkMsg("rc1", 1, agentAuthor("sable", "Sable"), T0, { reactions: { "👀": ["a", "b"] } });
console.log(JSON.stringify({
  withRx: api.renderChannelTimelineHtml([rc], { nowMs: T0, alphas: ALPHAS }),
  empty: api.renderChannelTimelineHtml([], { nowMs: T0, alphas: ALPHAS })
}));
"""))
        self.assertIn('data-reaction-emoji="\U0001F440"', out["withRx"])
        self.assertIn('<span class="tdch-reaction-count">2</span>', out["withRx"])
        self.assertIn(
            '<div class="tdch-timeline-empty">No messages yet — post the first 0-token note.</div>',
            out["empty"],
        )

    def test_timeline_note_and_event_filters(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var msgs = [
  mkMsg("n1", 1, agentAuthor("sable", "Sable"), T0),
  mkMsg("e1", 2, sysAuthor(), T0 + 60000, { kind: "bead_event" }),
  mkMsg("n2", 3, agentAuthor("rook", "Rook"), T0 + 120000)
];
var opts = { nowMs: T0 + 600000, alphas: ALPHAS };
console.log(JSON.stringify({
  notes: api.renderChannelTimelineHtml(msgs, Object.assign({ filter: "notes" }, opts)),
  events: api.renderChannelTimelineHtml(msgs, Object.assign({ filter: "events" }, opts))
}));
"""))
        self.assertIn('data-msg-kind="note"', out["notes"])
        self.assertNotIn("data-channel-event-kind", out["notes"])
        self.assertIn('data-channel-event-kind="bead_event"', out["events"])
        self.assertNotIn('data-msg-kind="note"', out["events"])

    def test_composer_structure_and_wake_pills(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var ch = { id: "c-dep", slug: "deploys", kind: "system" };
console.log(JSON.stringify({
  zero: api.renderChannelComposerHtml(ch, "", { alphas: ALPHAS }),
  wake: api.renderChannelComposerHtml(ch, "@sable", { alphas: ALPHAS }),
  power: api.renderChannelComposerHtml(ch, "@sable", { alphas: ALPHAS, uiMode: "power" }),
  suppressed: api.renderChannelComposerHtml(ch, "@sable", { alphas: ALPHAS, suppressWake: true }),
  noSlug: api.renderChannelComposerHtml({ id: "c1" }, "", {})
}));
"""))
        zero = out["zero"]
        self.assertIn('<div class="tdch-composer-wrap" data-channel-composer-wrap-id="c-dep">', zero)
        self.assertIn('<div class="tdch-composer tdch-composer-box" data-channel-composer-id="c-dep">', zero)
        self.assertIn('data-channel-send="true"', zero)
        self.assertIn('<div class="tdch-mention-pop" data-tdch-mention-pop="true" hidden></div>', zero)
        self.assertIn('data-channel-composer-input="true"', zero)
        self.assertIn(
            'placeholder="Post a 0-token note to #deploys — type @handle to wake an agent…"',
            zero,
        )
        self.assertIn(
            '<span class="tdch-wake-pill tdch-wake-pill--zero" data-wake-mode="zero_token">'
            "⚡ 0 tokens · log only</span>",
            zero,
        )
        self.assertIn(
            '<button type="button" class="tdch-suppress-toggle" data-channel-suppress-wake="true"'
            ' aria-pressed="false">Log only (no wake)</button>',
            zero,
        )
        self.assertNotIn("data-tdch-broadcast-hint", zero)
        self.assertIn(
            '<span class="tdch-wake-pill tdch-wake-pill--wake" data-wake-mode="wake">'
            "\U0001F514 Will wake Sable</span>",
            out["wake"],
        )
        self.assertNotIn("(<=10 msgs / 2KB)", out["wake"], "power suffix hidden in standard mode")
        # The suffix passes through escHtml, so "<=" renders as "&lt;=".
        self.assertIn("Will wake Sable (&lt;=10 msgs / 2KB)</span>", out["power"])
        self.assertIn('data-wake-mode="suppressed"', out["suppressed"])
        self.assertIn("tdch-wake-pill--suppressed", out["suppressed"])
        self.assertIn("0 tokens · log only (wake suppressed)", out["suppressed"])
        self.assertIn('aria-pressed="true"', out["suppressed"])
        self.assertIn(
            'placeholder="Post a 0-token note — type @handle to wake an agent…"',
            out["noSlug"],
        )

    def test_composer_broadcast_hint_and_draft_preserved(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var ch = { id: "c-dep", slug: "deploys", kind: "system" };
var hintHtml = api.renderChannelComposerHtml(ch, "@all status", { alphas: ALPHAS });
var draftHtml = api.renderChannelComposerHtml(ch, "@rook hello", { alphas: ALPHAS });
console.log(JSON.stringify({ hintHtml: hintHtml, draftHtml: draftHtml }));
"""))
        self.assertIn(
            '<div class="tdch-broadcast-hint" data-tdch-broadcast-hint="true">'
            "Broadcasts don't wake agents — pick a specific @handle.</div>",
            out["hintHtml"],
        )
        self.assertIn(">@rook hello</textarea>", out["draftHtml"])
        self.assertNotIn("data-tdch-broadcast-hint", out["draftHtml"])

    def test_thread_drawer_body(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var root = mkMsg("t4", 5, agentAuthor("rook", "Rook"), T0, { reply_count: 2 });
var r1 = mkMsg("tr1", 6, agentAuthor("sable", "Sable"), T0 + 60000, { thread_root_id: "t4" });
var r2 = mkMsg("tr2", 7, humanAuthor("dion", "Dion"), T0 + 120000, { thread_root_id: "t4" });
var emptyRoot = mkMsg("t9", 9, agentAuthor("rook", "Rook"), T0, {});
console.log(JSON.stringify({
  full: api.renderThreadDrawerBodyHtml(root, [r1, r2], { nowMs: T0 + 600000, alphas: ALPHAS }),
  empty: api.renderThreadDrawerBodyHtml(emptyRoot, [], { nowMs: T0 + 600000, alphas: ALPHAS })
}));
"""))
        html = out["full"]
        self.assertIn('<div class="tdch-thread-drawer" data-thread-root-id="t4">', html)
        self.assertIn('<div class="tdch-thread-root" data-msg-id="t4">', html)
        self.assertIn("<div class=\"tdch-msg-body\">body-t4</div>", html)
        self.assertIn('<div class="tdch-thread-count">\U0001F9F5 2 replies</div>', html)
        self.assertIn('<div class="tdch-thread-replies" data-thread-replies="true">', html)
        self.assertIn('<article class="tdch-thread-reply" data-msg-id="tr1">', html)
        self.assertIn('<article class="tdch-thread-reply" data-msg-id="tr2">', html)
        self.assertIn("Dion", html)
        self.assertIn(
            '<textarea class="tdch-thread-reply-input" data-thread-reply-input="true" rows="2"'
            ' placeholder="Reply in thread — 0 tokens unless you @mention"></textarea>',
            html,
        )
        self.assertIn(
            '<button type="button" class="tdch-thread-submit" data-thread-reply-submit="true"'
            ' data-thread-root-id="t4">Reply in thread</button>',
            html,
        )
        self.assertNotIn("tdch-thread-empty", html)
        empty = out["empty"]
        self.assertIn(
            '<div class="tdch-thread-empty">No replies yet — start the thread.</div>', empty
        )
        self.assertNotIn("tdch-thread-count", empty)


class TestRendererXss(unittest.TestCase):
    XSS_SCRIPT = "<script>alert(1)</script>"
    ATTR_BREAK = '"><img src=x onerror=alert(1)>'
    EVENT_INJECT = "' onmouseover='alert(2)"

    def _assert_escaped(self, html):
        self.assertNotIn("<script", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("' onmouseover=", html)
        self.assertNotIn('" onmouseover=', html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&quot;&gt;&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn("&#39; onmouseover=&#39;alert(2)", html)

    def test_esc_html_unit(self):
        out = _run_node(_script(r"""
console.log(JSON.stringify({
  a: api.escHtml("<a href=\"x\">&'"),
  b: api.escHtml(null),
  c: api.escHtml(undefined),
  d: api.escHtml(0)
}));
"""))
        self.assertEqual(out["a"], "&lt;a href=&quot;x&quot;&gt;&amp;&#39;")
        self.assertEqual(out["b"], "")
        self.assertEqual(out["c"], "")
        self.assertEqual(out["d"], "0")

    def test_sidebar_escapes_channels_and_councils(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var XSS1 = "<script>alert(1)</script>";
var XSS2 = '"><img src=x onerror=alert(1)>';
var XSS3 = "' onmouseover='alert(2)";
var channels = [
  { id: "x1", project_id: "p1", slug: XSS1, kind: "custom", status: "active", display_name: XSS2, unread_count: 0, last_message_at: iso(T0) },
  { id: "x2", project_id: "p1", slug: "safe", kind: "system", status: "active", unread_count: 0, last_message_at: iso(T0) }
];
var councils = [{ id: "cx", project_id: "p1", topic: XSS3 }];
var g = api.groupChannelsForSidebar(channels, councils, { uiMode: "standard", nowMs: T0 });
var html = api.renderChannelsSidebarHtml(g, "x1", { uiMode: "standard" });
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertNotIn("<script", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("' onmouseover=", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&quot;&gt;&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn("&#39; onmouseover=&#39;alert(2)", html)

    def test_header_escapes_slug_title_pinned_and_epic(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var XSS1 = "<script>alert(1)</script>";
var XSS2 = '"><img src=x onerror=alert(1)>';
var XSS3 = "' onmouseover='alert(2)";
var ch = {
  id: "hx", slug: XSS1, title: XSS2, display_name: XSS3,
  initiative_id: "epic-<1>", pinned_summary: XSS3, kind: "custom", status: "active"
};
var html = api.renderChannelHeaderHtml(ch, {});
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertNotIn("<script", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("' onmouseover=", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&quot;&gt;&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn("&#39; onmouseover=&#39;alert(2)", html)
        self.assertIn('data-open-epic="epic-&lt;1&gt;"', html)

    def test_timeline_escapes_bodies_authors_and_reactions(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var XSS1 = "<script>alert(1)</script>";
var XSS2 = '"><img src=x onerror=alert(1)>';
var XSS3 = "' onmouseover='alert(2)";
var msgs = [
  mkMsg("mx1", 1, { kind: "agent", handle: "h1", display_name: XSS3 }, T0, { body: XSS1 }),
  mkMsg("mx2", 2, agentAuthor("sable", "Sable"), T0 + 60000, { body: "l1\n" + XSS2 }),
  mkMsg("mx3", 3, agentAuthor("rook", "Rook"), T0 + 120000, { body: XSS1, reactions: { [XSS3]: ["a"] } })
];
var html = api.renderChannelTimelineHtml(msgs, { nowMs: T0 + 600000, alphas: ALPHAS });
console.log(JSON.stringify({ html: html }));
"""))
        html = out["html"]
        self.assertNotIn("<script", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("' onmouseover=", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("l1<br>&quot;&gt;&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn("&#39; onmouseover=&#39;alert(2)", html)
        self.assertIn('data-reaction-emoji="&#39; onmouseover=&#39;alert(2)"', html)

    def test_composer_and_drawer_escape_payloads(self):
        out = _run_node(_script(FIXTURES_JS + r"""
var XSS1 = "<script>alert(1)</script>";
var XSS2 = '"><img src=x onerror=alert(1)>';
var XSS3 = "' onmouseover='alert(2)";
var chHtml = api.renderChannelComposerHtml({ id: "cx", slug: XSS1 }, XSS2 + " @all", { alphas: ALPHAS });
var root = mkMsg("dx", 1, agentAuthor("sable", "Sable"), T0, { body: XSS1 });
var reply = mkMsg("dxr", 2, { kind: "agent", handle: "h2", display_name: XSS3 }, T0 + 60000,
  { thread_root_id: "dx", body: XSS2 });
var drawerHtml = api.renderThreadDrawerBodyHtml(root, [reply], { nowMs: T0 + 600000, alphas: ALPHAS });
console.log(JSON.stringify({ chHtml: chHtml, drawerHtml: drawerHtml }));
"""))
        composer = out["chHtml"]
        self.assertNotIn("<script", composer)
        self.assertNotIn("<img src=x", composer)
        self.assertIn(
            'placeholder="Post a 0-token note to #&lt;script&gt;alert(1)&lt;/script&gt;'
            ' — type @handle to wake an agent…"',
            composer,
        )
        self.assertIn(">&quot;&gt;&lt;img src=x onerror=alert(1)&gt; @all</textarea>", composer)
        self.assertIn(
            '<div class="tdch-broadcast-hint" data-tdch-broadcast-hint="true">'
            "Broadcasts don't wake agents — pick a specific @handle.</div>",
            composer,
        )
        drawer = out["drawerHtml"]
        self._assert_escaped(drawer)


class TestChannelController(unittest.TestCase):
    def test_load_open_read_post_react_archive_pin(self):
        out = _run_async_node(FIXTURES_JS + r"""
var CH1 = { id: "c1", project_id: "p1", slug: "general", kind: "custom", unread_count: 5, last_seq: 2, last_message_at: iso(T0) };
var CH2 = { id: "c2", project_id: "p1", slug: "deploys", kind: "system", last_seq: 9, last_message_at: iso(T0) };
var M1 = mkMsg("m1", 1, agentAuthor("sable", "Sable"), T0, {});
var M2 = mkMsg("m2", 2, agentAuthor("rook", "Rook"), T0 + 60000, {});
var M3 = mkMsg("m3", 3, agentAuthor("sable", "Sable"), T0 + 120000, { thread_root_id: "m1" });
var changes = [];
var fetchFn = mkFetch([
  { data: { ok: true, channels: [CH1, CH2], unread_by_channel: { c2: 4 } } },
  { data: { ok: true, messages: [M1, M2], last_seq: 2 } },
  { data: { ok: true, last_read_seq: 2 } },
  { data: { ok: true, message: M3, channel: { id: "c1", unread_count: 0, last_seq: 3 } } },
  { data: { ok: true, reactions: { "👀": ["rook"] } } },
  { data: { ok: true, channel: { id: "c1", status: "archived", archived_at: "2026-01-01T00:00:00.000Z" } } },
  { data: { ok: true, channel: { id: "c1", pinned_summary: "Ship it." } } }
]);
var fakeWin = mkFakeWin();
var ctl = api.createChannelController({
  fetchFn: fetchFn, win: fakeWin,
  onStateChange: function (s) { changes.push(s.activeChannelId); }
});
var out = {};
await ctl.loadChannels("p1");
out.loadUrl = fetchFn.calls[0].url;
out.loadMethod = fetchFn.calls[0].method;
out.channelsLen = ctl.getState().channels.length;
out.c1UnreadBeforeOpen = ctl.getChannel("c1").unread_count;
out.c2UnreadMapped = ctl.getChannel("c2").unread_count;
out.lastSeqC2 = ctl.getState().lastSeqByChannel.c2;
await ctl.openChannel("c1");
out.openUrl = fetchFn.calls[1].url;
out.openMethod = fetchFn.calls[1].method;
out.msgsAfterOpen = ctl.getMessages("c1").length;
out.c1UnreadAfterOpen = ctl.getChannel("c1").unread_count;
out.readCallsBeforeFlush = fetchFn.calls.filter(function (c) { return c.url.indexOf("/read") !== -1; }).length;
out.pendingTimers = fakeWin.pending;
out.timerMs = fakeWin.last.ms;
var flush = await ctl.flushPendingRead();
out.flush = { ok: flush.ok, flushed: flush.flushed };
out.readUrl = fetchFn.calls[2].url;
out.readMethod = fetchFn.calls[2].method;
out.readBody = fetchFn.calls[2].body;
out.pendingAfterFlush = fakeWin.pending;
out.cursorC1 = ctl.getState().cursorSeqByChannel.c1;
var postRes = await ctl.postMessage("c1", "hello @sable", { suppressWake: true, threadRootId: "m1" });
out.postOk = postRes.ok;
out.postUrl = fetchFn.calls[3].url;
out.postMethod = fetchFn.calls[3].method;
out.postBody = fetchFn.calls[3].body;
out.msgsAfterPost = ctl.getMessages("c1").length;
out.rootReplyCount = ctl.getMessages("c1").filter(function (m) { return m.id === "m1"; })[0].reply_count;
var empty = await ctl.postMessage("c1", "   ");
out.emptyGuard = { ok: empty.ok, code: empty.code, callsUnchanged: fetchFn.calls.length === 4 };
await ctl.toggleReaction("c1", "m1", "👀");
out.reactUrl = fetchFn.calls[4].url;
out.reactBody = fetchFn.calls[4].body;
out.reactState = ctl.getMessages("c1").filter(function (m) { return m.id === "m1"; })[0].reactions;
await ctl.toggleArchive("c1", true);
out.archiveUrl = fetchFn.calls[5].url;
out.archiveBody = fetchFn.calls[5].body;
out.archivedStatus = ctl.getChannel("c1").status;
await ctl.updatePinnedSummary("c1", new Array(301).join("x"));
out.pinUrl = fetchFn.calls[6].url;
out.pinMethod = fetchFn.calls[6].method;
out.pinBody = fetchFn.calls[6].body;
out.pinnedMerged = ctl.getChannel("c1").pinned_summary;
out.stateChanges = changes.length;
out.lastChange = changes[changes.length - 1];
console.log(JSON.stringify(out));
""")
        self.assertEqual(out["loadUrl"], "/api/channels?project_id=p1&status=all&include_archived=1")
        self.assertEqual(out["loadMethod"], "GET")
        self.assertEqual(out["channelsLen"], 2)
        self.assertEqual(out["c1UnreadBeforeOpen"], 5)
        self.assertEqual(out["c2UnreadMapped"], 4, "unread_by_channel map fills records without unread_count")
        self.assertEqual(out["lastSeqC2"], 9)
        self.assertEqual(out["openUrl"], "/api/channels/c1/messages?project_id=p1&limit=80")
        self.assertEqual(out["openMethod"], "GET")
        self.assertEqual(out["msgsAfterOpen"], 2)
        self.assertEqual(out["c1UnreadAfterOpen"], 0)
        self.assertEqual(out["readCallsBeforeFlush"], 0, "read-cursor POST is debounced, not immediate")
        self.assertEqual(out["pendingTimers"], 1)
        self.assertEqual(out["timerMs"], 400)
        self.assertEqual(out["flush"], {"ok": True, "flushed": True})
        self.assertEqual(out["readUrl"], "/api/channels/c1/read?project_id=p1")
        self.assertEqual(out["readMethod"], "POST")
        self.assertEqual(out["readBody"], {"project_id": "p1", "seq": 2})
        self.assertEqual(out["pendingAfterFlush"], 0)
        self.assertEqual(out["cursorC1"], 2)
        self.assertTrue(out["postOk"])
        self.assertEqual(out["postUrl"], "/api/channels/c1/messages?project_id=p1")
        self.assertEqual(out["postMethod"], "POST")
        self.assertEqual(
            out["postBody"],
            {"project_id": "p1", "body": "hello @sable", "thread_root_id": "m1", "suppress_wake": True},
        )
        self.assertEqual(out["msgsAfterPost"], 3)
        self.assertEqual(out["rootReplyCount"], 1, "threaded post bumps the root reply_count")
        self.assertEqual(out["emptyGuard"], {"ok": False, "code": "bad_request", "callsUnchanged": True})
        self.assertEqual(out["reactUrl"], "/api/channels/c1/react?project_id=p1")
        self.assertEqual(out["reactBody"], {"project_id": "p1", "msg_id": "m1", "emoji": "\U0001F440"})
        self.assertEqual(out["reactState"], {"\U0001F440": ["rook"]})
        self.assertEqual(out["archiveUrl"], "/api/channels/c1/archive?project_id=p1")
        self.assertEqual(out["archiveBody"], {"project_id": "p1", "archived": True})
        self.assertEqual(out["archivedStatus"], "archived")
        self.assertEqual(out["pinUrl"], "/api/channels/c1?project_id=p1")
        self.assertEqual(out["pinMethod"], "PATCH")
        self.assertEqual(len(out["pinBody"]["pinned_summary"]), 280, "pinned summary truncates to 280 chars")
        self.assertEqual(out["pinnedMerged"], "Ship it.")
        self.assertGreaterEqual(out["stateChanges"], 5)
        self.assertEqual(out["lastChange"], "c1")

    def test_bridge_project_fallback_and_debounce_timer_fire(self):
        out = _run_async_node(FIXTURES_JS + r"""
var fetchFn = mkFetch([
  { data: { ok: true, channels: [] } },
  { data: { ok: true, messages: [], last_seq: 1 } },
  { data: { ok: true, last_read_seq: 1 } }
]);
var fakeWin = mkFakeWin();
var ctl = api.createChannelController({
  fetchFn: fetchFn,
  win: {
    _wolfedenTeamDenBridge: { getActiveProjectId: function () { return "p9"; } },
    setTimeout: fakeWin.setTimeout,
    clearTimeout: fakeWin.clearTimeout
  }
});
var out = {};
await ctl.loadChannels();
out.bridgeUrl = fetchFn.calls[0].url;
await ctl.openChannel("c1");
out.timerScheduled = fakeWin.pending === 1;
fakeWin.last.fn();
out.readCallsAfterTimer = fetchFn.calls.filter(function (c) { return c.url.indexOf("/read") !== -1; }).length;
out.readUrl = fetchFn.calls[2].url;
out.readBody = fetchFn.calls[2].body;
console.log(JSON.stringify(out));
""")
        self.assertEqual(out["bridgeUrl"], "/api/channels?project_id=p9&status=all&include_archived=1")
        self.assertTrue(out["timerScheduled"])
        self.assertEqual(out["readCallsAfterTimer"], 1)
        self.assertEqual(out["readUrl"], "/api/channels/c1/read?project_id=p9")
        self.assertEqual(out["readBody"], {"project_id": "p9", "seq": 1})

    def test_sse_live_updates(self):
        out = _run_async_node(FIXTURES_JS + r"""
var CH1 = { id: "c1", project_id: "p1", slug: "general", kind: "custom", unread_count: 0, last_seq: 2, last_message_at: iso(T0) };
var CH2 = { id: "c2", project_id: "p1", slug: "notes", kind: "custom", unread_count: 1, last_seq: 1, last_message_at: iso(T0) };
var M1 = mkMsg("m1", 1, agentAuthor("sable", "Sable"), T0, {});
var M2 = mkMsg("m2", 2, agentAuthor("rook", "Rook"), T0 + 60000, {});
var R1 = mkMsg("r1", 1, agentAuthor("sable", "Sable"), T0, { reply_count: 0 });
var fetchFn = mkFetch([
  { data: { ok: true, channels: [CH1, CH2] } },
  { data: { ok: true, messages: [M1, M2], last_seq: 2 } },
  { data: { ok: true, messages: [R1], last_seq: 1 } }
]);
var ctl = api.createChannelController({ fetchFn: fetchFn, win: mkFakeWin() });
await ctl.loadChannels("p1");
await ctl.openChannel("c1");
var out = {};
out.fenceBlocked = ctl.handleSseEvent("channel_message", {
  project_id: "p2", channel_id: "c1",
  message: mkMsg("zz", 99, agentAuthor("sable", "Sable"), T0)
});
out.fenceMsgs = ctl.getMessages("c1").length;
out.activeMsg = ctl.handleSseEvent("channel_message", {
  project_id: "p1", channel_id: "c1",
  message: mkMsg("m3", 3, agentAuthor("wren", "Wren"), T0 + 120000)
});
out.activeMsgs = ctl.getMessages("c1").length;
out.activeUnread = ctl.getChannel("c1").unread_count;
out.lastSeqC1 = ctl.getState().lastSeqByChannel.c1;
ctl.handleSseEvent("channel_message", {
  project_id: "p1", channel_id: "c1",
  message: mkMsg("m3", 3, agentAuthor("wren", "Wren"), T0 + 120000)
});
out.dedupeMsgs = ctl.getMessages("c1").length;
ctl.handleSseEvent("channel_message", {
  project_id: "p1", channel_id: "c2",
  message: mkMsg("n2", 2, agentAuthor("rook", "Rook"), T0 + 120000)
});
out.c2Unread = ctl.getChannel("c2").unread_count;
await ctl.openChannel("c2");
out.c2Msgs = ctl.getMessages("c2").length;
ctl.handleSseEvent("channel_message", {
  project_id: "p1", channel_id: "c2",
  message: mkMsg("r2", 2, agentAuthor("sable", "Sable"), T0 + 60000, { thread_root_id: "r1" }),
  reply_summary: { reply_count: 5, last_reply_at: iso(T0 + 60000) }
});
out.rootExact = ctl.getMessages("c2").filter(function (m) { return m.id === "r1"; })[0].reply_count;
ctl.handleSseEvent("channel_message", {
  project_id: "p1", channel_id: "c2",
  message: mkMsg("r3", 3, agentAuthor("rook", "Rook"), T0 + 120000, { thread_root_id: "r1" })
});
out.rootPlusOne = ctl.getMessages("c2").filter(function (m) { return m.id === "r1"; })[0].reply_count;
out.reaction = ctl.handleSseEvent("channel_reaction", {
  project_id: "p1", channel_id: "c1", msg_id: "m1", reactions: { "✅": ["sable"] }
});
out.reactionState = ctl.getMessages("c1").filter(function (m) { return m.id === "m1"; })[0].reactions;
out.updated = ctl.handleSseEvent("channel_updated", { project_id: "p1", channel: { id: "c1", display_name: "Renamed" } });
out.updatedName = ctl.getChannel("c1").display_name;
out.created = ctl.handleSseEvent("channel_created", { project_id: "p1", channel: { id: "c3", project_id: "p1", slug: "fresh", kind: "custom" } });
out.channelsLen = ctl.getState().channels.length;
out.archived = ctl.handleSseEvent("channel_archived", { project_id: "p1", channel_id: "c2", archived_at: "2026-05-01T00:00:00.000Z" });
out.archivedStatus = ctl.getChannel("c2").status;
out.archivedAt = ctl.getChannel("c2").archived_at;
out.missingPayload = ctl.handleSseEvent("channel_message", { project_id: "p1" });
out.unknown = ctl.handleSseEvent("channel_nope", { project_id: "p1" });
console.log(JSON.stringify(out));
""")
        self.assertFalse(out["fenceBlocked"], "another project's event must be ignored")
        self.assertEqual(out["fenceMsgs"], 2)
        self.assertTrue(out["activeMsg"])
        self.assertEqual(out["activeMsgs"], 3)
        self.assertEqual(out["activeUnread"], 0, "active channel does not accumulate unread")
        self.assertEqual(out["lastSeqC1"], 3)
        self.assertEqual(out["dedupeMsgs"], 3, "duplicate message id is not appended twice")
        self.assertEqual(out["c2Unread"], 2)
        self.assertEqual(out["c2Msgs"], 1)
        self.assertEqual(out["rootExact"], 5, "reply_summary sets the exact count")
        self.assertEqual(out["rootPlusOne"], 6, "threaded reply without summary bumps by one")
        self.assertTrue(out["reaction"])
        self.assertEqual(out["reactionState"], {"✅": ["sable"]})
        self.assertTrue(out["updated"])
        self.assertEqual(out["updatedName"], "Renamed")
        self.assertTrue(out["created"])
        self.assertEqual(out["channelsLen"], 3)
        self.assertTrue(out["archived"])
        self.assertEqual(out["archivedStatus"], "archived")
        self.assertEqual(out["archivedAt"], "2026-05-01T00:00:00.000Z")
        self.assertTrue(out["missingPayload"])
        self.assertFalse(out["unknown"])

    def test_error_paths_and_guards(self):
        out = _run_async_node(FIXTURES_JS + r"""
var out = {};
var fetchFn = mkFetch([{ reject: "boom" }]);
var ctl = api.createChannelController({ fetchFn: fetchFn });
var res = await ctl.loadChannels("p1");
out.network = { ok: res.ok, code: res.code, error: res.error };
out.errState = ctl.getState().errors["load:p1"];
var fetchFn2 = mkFetch([{ status: 400, data: { ok: false, error: "bad project" } }]);
var ctl2 = api.createChannelController({ fetchFn: fetchFn2 });
var res2 = await ctl2.loadChannels("p1");
out.http = { ok: res2.ok, error: res2.error, status: res2.status };
var ctl3 = api.createChannelController({});
var res3 = await ctl3.loadChannels("p1");
out.noFetch = { ok: res3.ok, code: res3.code };
var fetchFn4 = mkFetch([]);
var ctl4 = api.createChannelController({ fetchFn: fetchFn4 });
var res4 = await ctl4.loadChannels();
out.noProject = { ok: res4.ok, code: res4.code, calls: fetchFn4.calls.length };
var fetchFn5 = mkFetch([{ data: { ok: true, last_read_seq: 0 } }]);
var ctl5 = api.createChannelController({ fetchFn: fetchFn5 });
var res5 = await ctl5.markRead("c9");
out.readFallback = { url: fetchFn5.calls[0].url, body: fetchFn5.calls[0].body, ok: res5.ok };
var ctl6 = api.createChannelController({ fetchFn: mkFetch([]) });
out.postNoChannel = (await ctl6.postMessage("", "hi")).code;
console.log(JSON.stringify(out));
""")
        self.assertEqual(out["network"], {"ok": False, "code": "network_error", "error": "boom"})
        self.assertEqual(out["errState"], "boom")
        self.assertEqual(out["http"], {"ok": False, "error": "bad project", "status": 400})
        self.assertEqual(out["noFetch"], {"ok": False, "code": "no_fetch"})
        self.assertEqual(out["noProject"], {"ok": False, "code": "bad_request", "calls": 0})
        self.assertEqual(out["readFallback"]["url"], "/api/channels/c9/read")
        self.assertEqual(out["readFallback"]["body"], {"project_id": "", "seq": 0})
        self.assertTrue(out["readFallback"]["ok"])
        self.assertEqual(out["postNoChannel"], "bad_request")


@unittest.skip("team-den-phase2.js retired in wp-06a.90; Classic mount covered in test_classic_unified_layout.py and test_wp_m2a_6_slack_channels_ui.py")
class TestTeamDenChannelsMountDom(unittest.TestCase):
    """Hermetic DOM integration for the normal-browser mount (wp-m2a.3).

    Every scenario drives the real team-den-phase2.js lifecycle (init +
    handleLayoutModeChanged) against the fake DOM with a route-keyed fetch
    mock, a FakeEventSource on /api/events and a controllable window. No
    server, no live state. The harness does not parse innerHTML, so
    interactive tests append stub nodes carrying the same data attributes
    the renderers emit (the pattern used by tests/test_team_den_phase2_ui.py).
    """

    def test_normal_entry_mounts_channels_ui(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin, bridge = dom.bridge;
var out = {};

// Classic layout: init must not mount anything.
var initRes = phase2.initTeamDenPhase2(doc, fakeWin, bridge);
out.classicActive = initRes.active;
out.classicMounted = fakeWin[api.MOUNT_KEY] !== undefined;
out.classicFetches = fakeWin.fetch.calls.length;
out.classicSections = doc.getElementById(api.SECTION_ID) !== null;
out.classicEventSources = FakeEventSource.instances.length;

// Normal entry into Team Den via the Phase 2 lifecycle.
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, bridge, fakeWin);
var handle = fakeWin[api.MOUNT_KEY];
out.mounted = Boolean(handle) && typeof handle.selectChannel === "function";
await tick(); await tick();

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
out.sectionBeforeSessionList = Boolean(section)
  && dom.appSidebar.children.indexOf(section) === dom.appSidebar.children.indexOf(dom.sessionList) - 1;
out.viewInWorkspace = Boolean(view) && dom.workspaceBody.children[0] === view;
out.viewHiddenInitially = view.getAttribute("data-tdch-active") === "false" && view.style.display === "none";
var cssEl = doc.getElementById("tdchMountCss");
out.cssInjected = Boolean(cssEl) && cssEl.textContent.indexOf("#tdChannelsView") !== -1;

var keys = fakeWin.fetch.calls.map(function (c) { return c.key; });
out.fetchKeys = keys;
out.loadUrl = (fakeWin.fetch.calls.filter(function (c) { return c.key === "GET /api/channels"; })[0] || {}).url || "";
out.rosterCalls = keys.filter(function (k) { return k === "GET /api/alphas"; }).length;

var es = FakeEventSource.instances[0];
out.esCount = FakeEventSource.instances.length;
out.esUrl = es ? es.url : "";
out.esEvents = es ? Object.keys(es.listeners).sort() : [];

out.sidebarHtml = section ? section.innerHTML : "";
out.sidebarHasTitle = out.sidebarHtml.indexOf("Channels") !== -1
  && out.sidebarHtml.indexOf('data-tdch-channels-toggle="true"') !== -1;
out.sidebarHasOpsRow = out.sidebarHtml.indexOf('data-channel-id="c-ops"') !== -1;
out.sidebarHasCouncil = out.sidebarHtml.indexOf('data-council-id="cn1"') !== -1;
out.sidebarHasArchived = out.sidebarHtml.indexOf("tdch-archived") !== -1;
out.sidebarHasAddRow = out.sidebarHtml.indexOf('data-channel-new="channel"') !== -1
  && out.sidebarHtml.indexOf(">[+]</button>") === -1;

// Idempotent: a second lifecycle pass keeps the same handle, opens no second
// EventSource and re-fetches nothing.
phase2.handleLayoutModeChanged(doc, bridge, fakeWin);
out.remountSame = fakeWin[api.MOUNT_KEY] === handle;
out.esCountAfterRemount = FakeEventSource.instances.length;
out.loadCountAfterRemount = fakeWin.fetch.calls.filter(function (c) { return c.key === "GET /api/channels"; }).length;

console.log(JSON.stringify(out));
""")
        self.assertFalse(out["classicActive"])
        self.assertFalse(out["classicMounted"])
        self.assertEqual(out["classicFetches"], 0)
        self.assertFalse(out["classicSections"])
        self.assertEqual(out["classicEventSources"], 0)
        self.assertTrue(out["mounted"])
        self.assertTrue(out["sectionBeforeSessionList"])
        self.assertTrue(out["viewInWorkspace"])
        self.assertTrue(out["viewHiddenInitially"])
        self.assertTrue(out["cssInjected"])
        self.assertIn("GET /api/channels", out["fetchKeys"])
        self.assertIn("GET /api/alphas", out["fetchKeys"])
        self.assertEqual(out["rosterCalls"], 1)
        self.assertIn("project_id=p1", out["loadUrl"])
        self.assertIn("status=all", out["loadUrl"])
        self.assertIn("include_archived=1", out["loadUrl"])
        self.assertEqual(out["esCount"], 1)
        self.assertEqual(out["esUrl"], "/api/events")
        self.assertEqual(
            out["esEvents"],
            ["channel_archived", "channel_created", "channel_message",
             "channel_reaction", "channel_updated"],
        )
        self.assertTrue(out["sidebarHasTitle"])
        self.assertTrue(out["sidebarHasOpsRow"])
        self.assertTrue(out["sidebarHasCouncil"])
        self.assertTrue(out["sidebarHasArchived"])
        self.assertTrue(out["sidebarHasAddRow"])
        self.assertTrue(out["remountSame"])
        self.assertEqual(out["esCountAfterRemount"], 1)
        self.assertEqual(out["loadCountAfterRemount"], 1)

    def test_selection_opens_view_and_hides_thread_surface(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

out.active = handle.getActiveChannelId();
out.viewActive = view.getAttribute("data-tdch-active") === "true";
out.viewDisplay = view.style.display;
out.threadColHidden = dom.threadCol.style.display === "none";
out.threadHeaderHidden = dom.threadHeader.style.display === "none";
out.headerHtml = view.querySelector(".tdch-view-header-slot").innerHTML;
out.timelineHtml = view.querySelector(".tdch-view-timeline").innerHTML;
out.composerHtml = view.querySelector(".tdch-view-composer").innerHTML;
out.messagesUrl = (fakeWin.fetch.calls.filter(function (c) { return c.key === "GET /api/channels/c-ops/messages"; })[0] || {}).url || "";
out.readTimer400 = fakeWin.timers.filter(function (t) { return t.ms === 400 && t.fn; }).length;
out.sidebarActiveRow = section.innerHTML.indexOf("is-active") !== -1;
out.headerHasSlug = out.headerHtml.indexOf("ops-pulse") !== -1;
out.timelineHasMessages = out.timelineHtml.indexOf("body-m1") !== -1
  && out.timelineHtml.indexOf("body-m3") !== -1;
out.composerHasInput = out.composerHtml.indexOf('data-channel-composer-input="true"') !== -1;
out.composerHasZeroPill = out.composerHtml.indexOf("data-wake-mode") !== -1;

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["active"], "c-ops")
        self.assertTrue(out["viewActive"])
        self.assertEqual(out["viewDisplay"], "flex")
        self.assertTrue(out["threadColHidden"])
        self.assertTrue(out["threadHeaderHidden"])
        self.assertIn("/api/channels/c-ops/messages?project_id=p1", out["messagesUrl"])
        self.assertIn("limit=80", out["messagesUrl"])
        self.assertGreaterEqual(out["readTimer400"], 1)
        self.assertTrue(out["sidebarActiveRow"])
        self.assertTrue(out["headerHasSlug"])
        self.assertTrue(out["timelineHasMessages"])
        self.assertTrue(out["composerHasInput"])
        self.assertTrue(out["composerHasZeroPill"])

    def test_zero_token_composer_wake_pill_and_post(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

var composerSlot = view.querySelector(".tdch-view-composer");
// Stub the composer nodes the renderer emits into innerHTML.
var pill = makeEl("SPAN");
pill.setAttribute("data-wake-mode", "zero_token");
pill.className = "tdch-wake-pill tdch-wake-pill--zero";
pill.textContent = "x 0 tokens · log only";
var suppressBtn = makeEl("BUTTON");
suppressBtn.setAttribute("data-channel-suppress-wake", "true");
suppressBtn.setAttribute("aria-pressed", "false");
var pop = makeEl("DIV");
pop.setAttribute("data-tdch-mention-pop", "true");
pop.setAttribute("hidden", "");
var ta = makeEl("TEXTAREA");
ta.setAttribute("data-channel-composer-input", "true");
ta.value = "";
composerSlot.appendChild(pill);
composerSlot.appendChild(suppressBtn);
composerSlot.appendChild(pop);
composerSlot.appendChild(ta);

function typeText(v) { ta.value = v; ta.selectionStart = v.length; ta.dispatch("input"); }
function postCount() {
  return fakeWin.fetch.calls.filter(function (c) { return c.key === "POST /api/channels/c-ops/messages"; }).length;
}

// Plain note: zero-token log-only pill, mention pop hidden.
typeText("ship it");
out.zeroMode = pill.getAttribute("data-wake-mode");
out.zeroText = pill.textContent;
out.zeroPopHidden = pop.getAttribute("hidden") !== null && pop.style.display === "none";

// Mention of a known alias: the wake preview names the canonical agent.
typeText("@sab good progress");
out.wakeMode = pill.getAttribute("data-wake-mode");
out.wakeText = pill.textContent;

// Broadcast handles never wake; the hint appears and the pill stays zero-token.
typeText("@all standup");
out.broadcastMode = pill.getAttribute("data-wake-mode");
out.broadcastHint = composerSlot.querySelector("[data-tdch-broadcast-hint]") !== null;

// Mention popup: "@s" ranks Sable; ArrowDown + Enter accepts it into the draft.
typeText("@s");
out.popVisible = pop.style.display === "flex" && pop.getAttribute("hidden") === null;
out.popFirstHandle = (pop.innerHTML.match(/data-mention-handle="([a-z]+)"/) || [])[1] || "";
ta.dispatch("keydown", { key: "ArrowDown" });
ta.dispatch("keydown", { key: "Enter" });
out.acceptedValue = ta.value;
out.popHiddenAfterAccept = pop.getAttribute("hidden") !== null;

// Suppress toggle: pill flips to the suppressed label, aria-pressed follows.
suppressBtn.dispatch("click");
out.suppressPressedOn = suppressBtn.getAttribute("aria-pressed");
typeText("@sab quiet note");
out.suppressedMode = pill.getAttribute("data-wake-mode");
out.suppressedText = pill.textContent;

// Enter posts with suppress_wake true; toggling back posts false.
typeText("@sab ship it");
ta.dispatch("keydown", { key: "Enter", shiftKey: true });
out.shiftEnterPosts = postCount();
ta.dispatch("keydown", { key: "Enter" });
await tick(); await tick();
var suppressedPost = fakeWin.fetch.calls.filter(function (c) { return c.key === "POST /api/channels/c-ops/messages"; }).pop();
out.suppressedPostBody = suppressedPost.body;
out.suppressedPostUrl = suppressedPost.url;
out.clearedValue = ta.value;
out.timelineHasPosted = view.querySelector(".tdch-view-timeline").innerHTML.indexOf("body-m9") !== -1;

suppressBtn.dispatch("click"); // toggle suppress back off
out.suppressPressedOff = suppressBtn.getAttribute("aria-pressed");
typeText("plain note");
ta.dispatch("keydown", { key: "Enter" });
await tick(); await tick();
var plainPost = fakeWin.fetch.calls.filter(function (c) { return c.key === "POST /api/channels/c-ops/messages"; }).pop();
out.plainPostBody = plainPost.body;

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["zeroMode"], "zero_token")
        self.assertIn("0 tokens · log only", out["zeroText"])
        self.assertNotIn("Will wake", out["zeroText"])
        self.assertTrue(out["zeroPopHidden"])
        self.assertEqual(out["wakeMode"], "wake")
        self.assertIn("Will wake Sable", out["wakeText"])
        self.assertEqual(out["broadcastMode"], "zero_token")
        self.assertTrue(out["broadcastHint"])
        self.assertTrue(out["popVisible"])
        self.assertEqual(out["popFirstHandle"], "sable")
        self.assertEqual(out["acceptedValue"], "@sable ")
        self.assertTrue(out["popHiddenAfterAccept"])
        self.assertEqual(out["suppressPressedOn"], "true")
        self.assertEqual(out["suppressedMode"], "suppressed")
        self.assertIn("0 tokens · log only (wake suppressed)", out["suppressedText"])
        self.assertEqual(out["shiftEnterPosts"], 0, "Shift+Enter must not post")
        self.assertEqual(out["suppressedPostUrl"], "/api/channels/c-ops/messages?project_id=p1")
        self.assertEqual(
            out["suppressedPostBody"],
            {"project_id": "p1", "body": "@sab ship it", "suppress_wake": True},
        )
        self.assertEqual(out["clearedValue"], "")
        self.assertTrue(out["timelineHasPosted"])
        self.assertEqual(out["suppressPressedOff"], "false")
        self.assertEqual(out["plainPostBody"]["suppress_wake"], False)
        self.assertEqual(out["plainPostBody"]["body"], "plain note")

    def test_sse_channel_events_flow_to_view(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var es = FakeEventSource.instances[0];

var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

var timeline = view.querySelector(".tdch-view-timeline");
out.before = timeline.innerHTML.indexOf("body-m7") !== -1;

// A channel_message for the active channel appends to the live timeline.
es.dispatch("channel_message", {
  project_id: "p1", channel_id: "c-ops",
  message: mkMsg("m7", 7, agentAuthor("wren", "Wren", ""), T0 + 7000)
});
out.afterMessage = timeline.innerHTML.indexOf("body-m7") !== -1;
out.activeUnread = handle.controller.getChannel("c-ops").unread_count;

// A message for another channel raises its unread badge, not this timeline.
es.dispatch("channel_message", {
  project_id: "p1", channel_id: "c-dep",
  message: mkMsg("m20", 20, agentAuthor("rook", "Rook", ""), T0 + 8000)
});
out.depUnread = handle.controller.getChannel("c-dep").unread_count;
out.timelineUnchanged = timeline.innerHTML.indexOf("body-m20") === -1;
out.sidebarHasUnreadBadge = section.innerHTML.indexOf("data-unread-count") !== -1;

// A reaction event updates the loaded message's reactions.
es.dispatch("channel_reaction", {
  project_id: "p1", channel_id: "c-ops", msg_id: "m1", reactions: { "👀": ["sable"] }
});
out.reactionHtml = timeline.innerHTML.indexOf("👀") !== -1;

// Project fence: another project's event is ignored entirely.
es.dispatch("channel_message", {
  project_id: "p2", channel_id: "c-p2",
  message: mkMsg("m30", 30, agentAuthor("wren", "Wren", ""), T0 + 9000)
});
out.fenced = timeline.innerHTML.indexOf("body-m30") === -1;

console.log(JSON.stringify(out));
""")
        self.assertFalse(out["before"])
        self.assertTrue(out["afterMessage"])
        self.assertEqual(out["activeUnread"], 0)
        self.assertEqual(out["depUnread"], 4, "c-dep had 3 unread, +1 from the event")
        self.assertTrue(out["timelineUnchanged"])
        self.assertTrue(out["sidebarHasUnreadBadge"])
        self.assertTrue(out["reactionHtml"])
        self.assertTrue(out["fenced"])

    def test_thread_drawer_reply_flow_and_classic_tabs_kept(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

// Click a rendered thread pill (stub) -> drawer tab + body appear.
var timeline = view.querySelector(".tdch-view-timeline");
var pill = makeEl("BUTTON");
pill.setAttribute("data-open-channel-thread", "m1");
timeline.appendChild(pill);
pill.dispatch("click");

var tab = doc.getElementById(api.DRAWER_TAB_ID);
var body = doc.getElementById(api.DRAWER_BODY_ID);
out.tabCreated = Boolean(tab);
out.bodyCreated = Boolean(body);
out.tabHasTdDtab = tab ? tab.getAttribute("data-td-dtab") : "";
out.tabHasNoClassicDtab = tab ? tab.getAttribute("data-dtab") === null : true;
out.tabActive = tab ? tab.classList.contains("active") : false;
out.bodyShown = body ? body.style.display === "block" : false;
out.classicTabDeactivated = !dom.drawerTabArtifacts.classList.contains("active");
out.classicTabsKept = dom.drawerTabs.children.filter(function (c) {
  return c.getAttribute("data-dtab") === "artifacts";
}).length === 1;
out.drawerOpened = dom.bridgeCalls.setDrawerOpen.indexOf(true) !== -1;
out.bodyHtml = body ? body.innerHTML : "";
out.bodyHasRoot = out.bodyHtml.indexOf("body-m1") !== -1;
out.bodyHasReply = out.bodyHtml.indexOf("body-m2") !== -1;

// Reply in the drawer posts with thread_root_id and re-renders the drawer.
var replyTa = makeEl("TEXTAREA");
replyTa.setAttribute("data-thread-reply-input", "true");
replyTa.value = "reply here";
var submitBtn = makeEl("BUTTON");
submitBtn.setAttribute("data-thread-reply-submit", "true");
submitBtn.setAttribute("data-thread-root-id", "m1");
body.appendChild(replyTa);
body.appendChild(submitBtn);
submitBtn.dispatch("click");
await tick(); await tick();
var postCall = fakeWin.fetch.calls.filter(function (c) {
  return c.key === "POST /api/channels/c-ops/messages";
}).pop();
out.postBody = postCall ? postCall.body : null;
out.replyCleared = replyTa.value;
out.drawerHasReply = body.innerHTML.indexOf("body-m9") !== -1;

console.log(JSON.stringify(out));
""")
        self.assertTrue(out["tabCreated"])
        self.assertTrue(out["bodyCreated"])
        self.assertEqual(out["tabHasTdDtab"], "channels-thread")
        self.assertTrue(out["tabHasNoClassicDtab"], "the thread tab must not claim data-dtab")
        self.assertTrue(out["tabActive"])
        self.assertTrue(out["bodyShown"])
        self.assertTrue(out["classicTabDeactivated"])
        self.assertTrue(out["classicTabsKept"])
        self.assertTrue(out["drawerOpened"])
        self.assertTrue(out["bodyHasRoot"])
        self.assertTrue(out["bodyHasReply"])
        self.assertEqual(
            out["postBody"],
            {"project_id": "p1", "body": "reply here",
             "thread_root_id": "m1", "suppress_wake": False},
        )
        self.assertEqual(out["replyCleared"], "")
        self.assertTrue(out["drawerHasReply"])

    def test_council_and_session_selection_flows_untouched(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);

// Council rows keep the existing council flow and get the view out of the way.
var councilBtn = makeEl("BUTTON");
councilBtn.setAttribute("data-council-id", "cn1");
section.appendChild(councilBtn);
councilBtn.dispatch("click");
out.councilCalls = dom.bridgeCalls.selectCouncil;
out.viewClosedByCouncil = view.getAttribute("data-tdch-active") === "false";
out.threadColRestored = dom.threadCol.style.display === "";
out.activeCleared = handle.getActiveChannelId() === "";

// A session row keeps its own handler; the channel view defers to the sidebar.
var sessClicks = 0;
var sessBtn = makeEl("BUTTON");
sessBtn.className = "session-item tier-alpha";
sessBtn.setAttribute("data-id", "alpha_1");
sessBtn.addEventListener("click", function () { sessClicks += 1; });
dom.sessionList.appendChild(sessBtn);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();
out.reopened = view.getAttribute("data-tdch-active") === "true";
out.threadColHiddenAgain = dom.threadCol.style.display === "none";
sessBtn.dispatch("click"); // the row's own handler still fires
doc.dispatch("click", { target: sessBtn }); // ...and the view defers to sidebar selection
out.sessClicks = sessClicks;
out.viewClosedBySession = view.getAttribute("data-tdch-active") === "false";
out.threadColRestoredAgain = dom.threadCol.style.display === "";
out.threadHeaderUntouched = dom.threadHeader.style.display === "none";

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["councilCalls"], ["cn1"])
        self.assertTrue(out["viewClosedByCouncil"])
        self.assertTrue(out["threadColRestored"])
        self.assertTrue(out["activeCleared"])
        self.assertTrue(out["reopened"])
        self.assertTrue(out["threadColHiddenAgain"])
        self.assertEqual(out["sessClicks"], 1)
        self.assertTrue(out["viewClosedBySession"])
        self.assertTrue(out["threadColRestoredAgain"])
        self.assertTrue(out["threadHeaderUntouched"])

    def test_classic_unmount_and_remount_cleans_up(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var out = {};

// Open a channel: thread surface hidden, read debounce pending.
var section = doc.getElementById(api.SECTION_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();
out.hiddenWhileActive = dom.threadCol.style.display === "none";
out.readTimerPending = fakeWin.timers.filter(function (t) { return t.ms === 400 && t.fn; }).length >= 1;

var firstEs = FakeEventSource.instances[0];

// Back to Classic: the mount tears itself down completely.
doc.documentElement.setAttribute("data-layout", "classic");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
out.mountKeyGone = fakeWin[api.MOUNT_KEY] === undefined;
out.sectionRemoved = doc.getElementById(api.SECTION_ID) === null;
out.viewRemoved = doc.getElementById(api.VIEW_ID) === null;
out.cssRemoved = doc.getElementById("tdchMountCss") === null;
out.drawerPartsRemoved = doc.getElementById(api.DRAWER_TAB_ID) === null
  && doc.getElementById(api.DRAWER_BODY_ID) === null;
out.esClosed = firstEs.closed;
out.threadColRestored = dom.threadCol.style.display === "";
out.threadHeaderRestored = dom.threadHeader.style.display === "none";
out.rerenderCalled = dom.bridgeCalls.forceSidebarRerender >= 1;
out.classicEnhancedAttr = dom.sessionList.getAttribute("data-td-enhanced") === null;

// Team Den again: a fresh mount works after the teardown.
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
out.remounted = Boolean(fakeWin[api.MOUNT_KEY]);
out.sectionBack = dom.appSidebar.children.indexOf(doc.getElementById(api.SECTION_ID))
  === dom.appSidebar.children.indexOf(dom.sessionList) - 1;
out.newEs = FakeEventSource.instances.length === 2 && !FakeEventSource.instances[1].closed;
out.refetched = fakeWin.fetch.calls.filter(function (c) { return c.key === "GET /api/channels"; }).length === 2;
out.classicSidebarIntact = dom.sessionList.children.length >= 1;
out.viewBackHidden = doc.getElementById(api.VIEW_ID).getAttribute("data-tdch-active") === "false";

console.log(JSON.stringify(out));
""")
        self.assertTrue(out["hiddenWhileActive"])
        self.assertTrue(out["readTimerPending"])
        self.assertTrue(out["mountKeyGone"])
        self.assertTrue(out["sectionRemoved"])
        self.assertTrue(out["viewRemoved"])
        self.assertTrue(out["cssRemoved"])
        self.assertTrue(out["drawerPartsRemoved"])
        self.assertTrue(out["esClosed"])
        self.assertTrue(out["threadColRestored"])
        self.assertTrue(out["threadHeaderRestored"])
        self.assertTrue(out["rerenderCalled"])
        self.assertTrue(out["classicEnhancedAttr"])
        self.assertTrue(out["remounted"])
        self.assertTrue(out["sectionBack"])
        self.assertTrue(out["newEs"])
        self.assertTrue(out["refetched"])
        self.assertTrue(out["classicSidebarIntact"])
        self.assertTrue(out["viewBackHidden"])

    def test_project_switch_resyncs_channels(self):
        # Must-fix (wp-m2a.3 review): index.html's project switch only fires
        # scheduleSidebarSync -> refreshSidebar. The mount must re-point the
        # controller (close the open view, reset state, refetch channels +
        # roster), fence SSE by the new project, and skip fetches for the
        # empty/"all projects" selection. A duplicate pulse mid-load must not
        # double-fetch (loadChannels sets state.projectId synchronously).
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var es = FakeEventSource.instances[0];

// Open a c-ops channel under project p1.
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();
out.activeBefore = handle.getActiveChannelId();
out.colHiddenBefore = dom.threadCol.style.display === "none";

function countKey(key) {
  return fakeWin.fetch.calls.filter(function (c) { return c.key === key; }).length;
}
var channelsBefore = countKey("GET /api/channels");
var alphasBefore = countKey("GET /api/alphas");

// Project switch: the bridge now reports p2 and the route table serves p2.
dom.bridge.getActiveProjectId = function () { return "p2"; };
dom.routes["GET /api/channels"].data = {
  ok: true,
  channels: CHANNELS.filter(function (c) { return c.project_id === "p2"; }),
  unread_by_channel: {}
};

// The sidebar-sync pulse re-syncs; a second pulse mid-flight must not fetch.
handle.refreshSidebar();
handle.refreshSidebar();
await tick(); await tick();

out.channelsFetchDelta = countKey("GET /api/channels") - channelsBefore;
out.rosterFetchDelta = countKey("GET /api/alphas") - alphasBefore;
var lastLoad = fakeWin.fetch.calls.filter(function (c) { return c.key === "GET /api/channels"; }).pop();
out.loadUrl = lastLoad ? lastLoad.url : "";
out.activeAfter = handle.getActiveChannelId();
out.projectAfter = handle.controller.getState().projectId;
out.viewHidden = view.getAttribute("data-tdch-active") === "false";
out.colRestored = dom.threadCol.style.display === "";
out.headerOriginalKept = dom.threadHeader.style.display === "none";
out.sidebarHtml = section.innerHTML;
out.sidebarHasP2Row = out.sidebarHtml.indexOf('data-channel-id="c-p2"') !== -1;
out.sidebarHasNoOpsRow = out.sidebarHtml.indexOf('data-channel-id="c-ops"') === -1;
out.oldChannelGone = handle.controller.getChannel("c-ops") === null;
out.sameHandle = fakeWin[api.MOUNT_KEY] === handle;
out.esStillOne = FakeEventSource.instances.length === 1;

// SSE: the new project's events land; the old project's are fenced out.
es.dispatch("channel_message", {
  project_id: "p2", channel_id: "c-p2",
  message: mkMsg("m40", 40, agentAuthor("wren", "Wren", ""), T0 + 9000)
});
out.p2Unread = handle.controller.getChannel("c-p2").unread_count;
es.dispatch("channel_message", {
  project_id: "p1", channel_id: "c-ops",
  message: mkMsg("m41", 41, agentAuthor("rook", "Rook", ""), T0 + 9500)
});
out.oldProjectFenced = handle.controller.getChannel("c-ops") === null;

// Switch to the empty/"all projects" selection: cleared, zero fetches.
var callsBeforeEmpty = fakeWin.fetch.calls.length;
dom.bridge.getActiveProjectId = function () { return ""; };
handle.refreshSidebar();
await tick(); await tick();
out.emptyProjectId = handle.controller.getState().projectId;
out.emptyChannels = handle.controller.getState().channels.length;
out.emptyP2Gone = handle.controller.getChannel("c-p2") === null;
out.emptyFetchDelta = fakeWin.fetch.calls.length - callsBeforeEmpty;
out.emptySidebarNoRows = section.innerHTML.indexOf("data-channel-id=") === -1;

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["activeBefore"], "c-ops")
        self.assertTrue(out["colHiddenBefore"])
        self.assertEqual(out["channelsFetchDelta"], 1, "duplicate mid-flight pulse must not double-fetch")
        self.assertEqual(out["rosterFetchDelta"], 1)
        self.assertIn("project_id=p2", out["loadUrl"])
        self.assertEqual(out["activeAfter"], "")
        self.assertEqual(out["projectAfter"], "p2")
        self.assertTrue(out["viewHidden"])
        self.assertTrue(out["colRestored"])
        self.assertTrue(out["headerOriginalKept"])
        self.assertTrue(out["sidebarHasP2Row"])
        self.assertTrue(out["sidebarHasNoOpsRow"])
        self.assertTrue(out["oldChannelGone"])
        self.assertTrue(out["sameHandle"])
        self.assertTrue(out["esStillOne"])
        self.assertEqual(out["p2Unread"], 8, "c-p2 had 7 unread, +1 from the SSE event")
        self.assertTrue(out["oldProjectFenced"])
        self.assertEqual(out["emptyProjectId"], "")
        self.assertEqual(out["emptyChannels"], 0)
        self.assertTrue(out["emptyP2Gone"])
        self.assertEqual(out["emptyFetchDelta"], 0, "empty selection must clear without fetches")
        self.assertTrue(out["emptySidebarNoRows"])

    def test_click_opens_view_and_survives_poll_pulses(self):
        # wp-m2a.7 (brg_cab79f438e): clicking a channel row must open the
        # channel view (data-tdch-active="true", messages + composer visible)
        # AND survive the live 1.2s poll pipeline: index.html renderSidebar ->
        # phase2 onSidebarRendered -> scheduleSidebarSync -> refreshSidebar
        # (same-project pulses do nothing) and SSE-driven renderAll re-renders.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

out.openedActive = view.getAttribute("data-tdch-active") === "true";
out.openedDisplay = view.style.display;
out.openedMessages = view.querySelector(".tdch-view-timeline").innerHTML.indexOf("body-m1") !== -1;
out.openedComposer = view.querySelector(".tdch-view-composer").innerHTML.indexOf('data-channel-composer-input="true"') !== -1;

// Same-project poll pulses (the refreshSidebar half of the live pipeline).
handle.refreshSidebar();
handle.refreshSidebar();
handle.refreshSidebar();
await tick(); await tick();
out.stillActiveAfterPulses = view.getAttribute("data-tdch-active") === "true";
out.activeAfterPulses = handle.getActiveChannelId();
out.rowsStillRendered = section.innerHTML.indexOf('data-channel-id="c-ops"') !== -1;

// SSE pulse -> renderAll must re-render without dropping the open view.
var es = FakeEventSource.instances[0];
es.dispatch("channel_message", {
  project_id: "p1", channel_id: "c-ops",
  message: mkMsg("m90", 90, agentAuthor("wren", "Wren", ""), T0 + 5000)
});
await tick(); await tick();
out.stillActiveAfterSse = view.getAttribute("data-tdch-active") === "true";
out.displayAfterSse = view.style.display;
out.timelineAfterSse = view.querySelector(".tdch-view-timeline").innerHTML.indexOf("body-m1") !== -1;
out.composerAfterSse = view.querySelector(".tdch-view-composer").innerHTML.indexOf('data-channel-composer-input="true"') !== -1;
out.threadColStillHidden = dom.threadCol.style.display === "none";

console.log(JSON.stringify(out));
""")
        self.assertTrue(out["openedActive"], "click must set data-tdch-active=true")
        self.assertEqual(out["openedDisplay"], "flex")
        self.assertTrue(out["openedMessages"])
        self.assertTrue(out["openedComposer"])
        self.assertTrue(out["stillActiveAfterPulses"], "same-project poll pulses must not close the view")
        self.assertEqual(out["activeAfterPulses"], "c-ops")
        self.assertTrue(out["rowsStillRendered"])
        self.assertTrue(out["stillActiveAfterSse"], "SSE renderAll must keep the view open")
        self.assertEqual(out["displayAfterSse"], "flex")
        self.assertTrue(out["timelineAfterSse"])
        self.assertTrue(out["composerAfterSse"])
        self.assertTrue(out["threadColStillHidden"])

    def test_open_survives_mid_fetch_resync_race(self):
        # wp-m2a.7 exact repro (Playwright capture): clicking a channel row
        # called openChannel and set active, yet data-tdch-active stayed
        # "false" and appCls stayed "app". Mechanism: the poll pulse lands
        # DURING the openChannel fetch; syncProject saw a transient bridge
        # project mismatch (global-view flicker / rail switch), ran
        # closeChannelView + resetProjectState and cleared activeChannelId,
        # so selectChannel's post-fetch guard swallowed the click. The mount
        # must defer the reset while an open is in flight; a real switch is
        # applied by the next pulse, a flicker that reverts leaves the view
        # open.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);

// Click, then a poll pulse lands while the messages fetch is in flight.
var openPromise = handle.selectChannel("c-ops");
dom.bridge.getActiveProjectId = function () { return "p2"; }; // transient mismatch
handle.refreshSidebar();
await openPromise;
await tick(); await tick();
out.viewActiveMidRace = view.getAttribute("data-tdch-active") === "true";
out.activeMidRace = handle.getActiveChannelId();
out.messagesMidRace = view.querySelector(".tdch-view-timeline").innerHTML.indexOf("body-m1") !== -1;
out.threadColHiddenMidRace = dom.threadCol.style.display === "none";

// The flicker reverts (index.html's transient null-project wobble): the open
// view must stay open.
dom.bridge.getActiveProjectId = function () { return "p1"; };
handle.refreshSidebar();
await tick(); await tick();
out.viewActiveAfterFlicker = view.getAttribute("data-tdch-active") === "true";
out.activeAfterFlicker = handle.getActiveChannelId();

// A REAL switch: the next pulse (open in flight is over) must apply it.
dom.bridge.getActiveProjectId = function () { return "p2"; };
dom.routes["GET /api/channels"].data = {
  ok: true,
  channels: CHANNELS.filter(function (c) { return c.project_id === "p2"; }),
  unread_by_channel: {}
};
handle.refreshSidebar();
await tick(); await tick();
out.viewHiddenAfterSwitch = view.getAttribute("data-tdch-active") === "false";
out.projectAfterSwitch = handle.controller.getState().projectId;
out.activeAfterSwitch = handle.getActiveChannelId();

console.log(JSON.stringify(out));
""")
        self.assertTrue(out["viewActiveMidRace"], "mid-fetch re-sync must not swallow the click")
        self.assertEqual(out["activeMidRace"], "c-ops")
        self.assertTrue(out["messagesMidRace"])
        self.assertTrue(out["threadColHiddenMidRace"])
        self.assertTrue(out["viewActiveAfterFlicker"], "a reverted flicker must not close the view")
        self.assertEqual(out["activeAfterFlicker"], "c-ops")
        self.assertTrue(out["viewHiddenAfterSwitch"], "a real switch applies on the next pulse")
        self.assertEqual(out["projectAfterSwitch"], "p2")
        self.assertEqual(out["activeAfterSwitch"], "")

    def test_global_view_shows_project_hint_without_fetches(self):
        # wp-m2a.7: index.html boots in the global/"All Projects" view
        # (state.activeProjectId = null) and the rail's "All x" button returns
        # there. Channels are project-scoped, so instead of a silently empty
        # section the mount must render the project-pick hint, issue zero
        # fetches, and restore rows when a project is selected again.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);

// Boot state: project p1 selected, rows rendered, no hint.
out.p1Rows = section.innerHTML.indexOf('data-channel-id="c-ops"') !== -1;
out.p1NoHint = section.innerHTML.indexOf("tdch-global-hint") === -1;
out.p1HasAddRow = section.innerHTML.indexOf('data-channel-new="channel"') !== -1;

// Switch to the global selection: cleared, zero fetches, hint shown.
var callsBefore = fakeWin.fetch.calls.length;
dom.bridge.getActiveProjectId = function () { return ""; };
handle.refreshSidebar();
await tick(); await tick();
out.globalHtml = section.innerHTML;
out.globalHint = out.globalHtml.indexOf('data-tdch-global-hint="true"') !== -1;
out.globalNoRows = out.globalHtml.indexOf("data-channel-id=") === -1;
out.globalNoAddRow = out.globalHtml.indexOf('data-channel-new="channel"') === -1;
out.globalFetchDelta = fakeWin.fetch.calls.length - callsBefore;

// Back to p1: rows return, hint clears, Add-channel flow restored.
dom.bridge.getActiveProjectId = function () { return "p1"; };
handle.refreshSidebar();
await tick(); await tick();
out.backRows = section.innerHTML.indexOf('data-channel-id="c-ops"') !== -1;
out.backNoHint = section.innerHTML.indexOf("tdch-global-hint") === -1;
out.backHasAddRow = section.innerHTML.indexOf('data-channel-new="channel"') !== -1;

console.log(JSON.stringify(out));
""")
        self.assertTrue(out["p1Rows"])
        self.assertTrue(out["p1NoHint"])
        self.assertTrue(out["p1HasAddRow"])
        self.assertTrue(out["globalHint"], "global view must explain why channels are empty")
        self.assertTrue(out["globalNoRows"])
        self.assertTrue(out["globalNoAddRow"], "Add-channel without a project POSTs an empty project_id (400)")
        self.assertEqual(out["globalFetchDelta"], 0, "global view must clear without fetches")
        self.assertTrue(out["backRows"])
        self.assertTrue(out["backNoHint"])
        self.assertTrue(out["backHasAddRow"])

    def test_channel_to_channel_switch_restores_thread_surface(self):
        # Must-fix (wp-m2a.3 review): hideThreadSurface must stay idempotent.
        # A direct channel A -> B jump re-hides while the surface is already
        # hidden; re-reading display then would snapshot "none" and restore it
        # on close, permanently hiding the Threads view.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
// The Threads view ships #threadHeader visible (flex) in the real page.
dom.threadHeader.style.display = "flex";
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);

// Open c-ops: the surface hides and snapshots the originals.
var rowOps = mkChannelRowStub(section, "c-ops");
rowOps.dispatch("click");
await tick(); await tick();
out.activeFirst = handle.getActiveChannelId();
out.hiddenAfterFirst = dom.threadCol.style.display === "none"
  && dom.threadHeader.style.display === "none";

// Direct jump to c-dep: the second hide must keep the ORIGINAL snapshots.
var rowDep = mkChannelRowStub(section, "c-dep");
rowDep.dispatch("click");
await tick(); await tick();
out.activeAfterJump = handle.getActiveChannelId();
out.stillHiddenAfterJump = dom.threadCol.style.display === "none"
  && dom.threadHeader.style.display === "none";

// Close: the originals restore (header "flex", col ""), not "none".
handle.closeChannelView();
out.colRestored = dom.threadCol.style.display === "";
out.headerRestored = dom.threadHeader.style.display === "flex";
out.viewClosed = view.getAttribute("data-tdch-active") === "false";
out.activeCleared = handle.getActiveChannelId() === "";

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["activeFirst"], "c-ops")
        self.assertTrue(out["hiddenAfterFirst"])
        self.assertEqual(out["activeAfterJump"], "c-dep")
        self.assertTrue(out["stillHiddenAfterJump"])
        self.assertTrue(out["colRestored"])
        self.assertTrue(out["headerRestored"], "header must restore to its original 'flex', not 'none'")
        self.assertTrue(out["viewClosed"])
        self.assertTrue(out["activeCleared"])

    def test_destroy_removes_doc_click_listener(self):
        # Should-fix (wp-m2a.3 review): destroy() removes the document-level
        # click guard explicitly instead of relying on the ui.destroyed flag,
        # so layout switches never leak listeners. Phase 2's own global guard
        # (bound once by wireControls) stays; only the channels one goes.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
var out = {};
out.baseline = (doc.listeners.click || []).length;

phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
out.afterInit = (doc.listeners.click || []).length; // phase 2 global guard

doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
out.afterMount = (doc.listeners.click || []).length; // + channels onDocClick

// Open a channel so the guard has real work to defer to.
var section = doc.getElementById(api.SECTION_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

// Classic teardown: the channels doc listener must be gone.
doc.documentElement.setAttribute("data-layout", "classic");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
out.afterDestroy = (doc.listeners.click || []).length;
out.mountGone = fakeWin[api.MOUNT_KEY] === undefined;

// A stray document click after teardown is safe.
doc.dispatch("click", { target: dom.sessionList });
out.dispatchSafe = true;

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["baseline"], 0)
        self.assertEqual(out["afterMount"] - out["afterInit"], 1, "mount adds exactly one doc click guard")
        self.assertEqual(out["afterDestroy"], out["afterInit"], "destroy removes the channels doc guard")
        self.assertTrue(out["mountGone"])
        self.assertTrue(out["dispatchSafe"])

    def test_new_council_falls_back_to_existing_button(self):
        # Should-fix (wp-m2a.3 review): with no lifecycle onNewCouncil handler,
        # the sidebar's council button must forward the tap to the Classic
        # [data-new-council] button (wired to openCouncilModal) instead of
        # swallowing it; with no such button either, the tap stays a safe no-op.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var councilBtn = makeEl("BUTTON");
councilBtn.setAttribute("data-channel-new", "council");
section.appendChild(councilBtn);

// No lifecycle handler, no Classic button: safe no-op (no throw).
councilBtn.dispatch("click");
out.safeWithoutFallback = true;

// The Classic council header button exists: the tap forwards to it.
var fallbackClicks = 0;
var newBtn = makeEl("BUTTON");
newBtn.setAttribute("data-new-council", "true");
newBtn.addEventListener("click", function () { fallbackClicks += 1; });
// The fake doc object exposes no .body; buildTeamDenDom returns the BODY
// element separately. newCouncil()'s fallback queries from the doc, whose
// children walk reaches htmlEl -> body, so the button is found there.
dom.body.appendChild(newBtn);
councilBtn.dispatch("click");
out.fallbackClicks = fallbackClicks;

console.log(JSON.stringify(out));
""")
        self.assertTrue(out["safeWithoutFallback"])
        self.assertEqual(out["fallbackClicks"], 1)

    def test_ui_mode_toggle_refreshes_sidebar_without_remount(self):
        # Should-fix (wp-m2a.3 review): the phase 2 MutationObserver watches
        # data-ui-mode alongside data-layout. A Standard <-> Power flip
        # re-renders the channels sidebar in place (quiet-fold + labels) via
        # refreshSidebar -- no unmount/remount, no second EventSource, no
        # refetch. A data-layout mutation still takes the full remount path.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
fakeWin.MutationObserver = FakeMutationObserver;
FakeMutationObserver.instances.length = 0;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

out.observerCount = FakeMutationObserver.instances.length;
var obs = FakeMutationObserver.instances[0];
out.observeTarget = obs.targets[0] === doc.documentElement;
out.attributeFilter = obs.options ? obs.options.attributeFilter : null;

var section = doc.getElementById(api.SECTION_ID);
out.standardHtml = section.innerHTML;
out.standardModeAttr = out.standardHtml.indexOf('data-ui-mode="standard"') !== -1;
out.standardFoldsReadSystem = out.standardHtml.indexOf('data-tdch-quiet-hidden="true"') !== -1;

// Standard -> Power: the observer re-renders the sidebar in place.
doc.documentElement.setAttribute("data-ui-mode", "power");
obs.trigger([{ attributeName: "data-ui-mode", target: doc.documentElement }]);
out.powerHtml = section.innerHTML;
out.powerModeAttr = out.powerHtml.indexOf('data-ui-mode="power"') !== -1;
out.powerNoQuietFold = out.powerHtml.indexOf('data-tdch-quiet-hidden="true"') === -1;
out.sameHandle = fakeWin[api.MOUNT_KEY] === handle;
out.esStillOne = FakeEventSource.instances.length === 1;
out.channelFetches = fakeWin.fetch.calls.filter(function (c) { return c.key === "GET /api/channels"; }).length;

// Power -> Standard flips back.
doc.documentElement.setAttribute("data-ui-mode", "standard");
obs.trigger([{ attributeName: "data-ui-mode", target: doc.documentElement }]);
out.backToStandard = section.innerHTML.indexOf('data-ui-mode="standard"') !== -1;
out.backFoldReturns = section.innerHTML.indexOf('data-tdch-quiet-hidden="true"') !== -1;

// A data-layout mutation still goes through the full remount path.
doc.documentElement.setAttribute("data-layout", "classic");
obs.trigger([{ attributeName: "data-layout", target: doc.documentElement }]);
out.classicUnmounted = fakeWin[api.MOUNT_KEY] === undefined;

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["observerCount"], 1)
        self.assertTrue(out["observeTarget"])
        self.assertEqual(sorted(out["attributeFilter"]), ["data-layout", "data-ui-mode"])
        self.assertTrue(out["standardModeAttr"])
        self.assertTrue(out["standardFoldsReadSystem"])
        self.assertTrue(out["powerModeAttr"])
        self.assertTrue(out["powerNoQuietFold"])
        self.assertTrue(out["sameHandle"], "ui-mode flip must not remount")
        self.assertTrue(out["esStillOne"], "ui-mode flip must not open a second EventSource")
        self.assertEqual(out["channelFetches"], 1, "ui-mode flip must not refetch channels")
        self.assertTrue(out["backToStandard"])
        self.assertTrue(out["backFoldReturns"])
        self.assertTrue(out["classicUnmounted"])

    def test_drawer_tab_role_and_aria_selected(self):
        # A11y (wp-m2a.3 review): the thread drawer tab is a real tab --
        # role="tab", aria-selected true while open, false on every sibling,
        # and back to false when the channel view closes. The body is a
        # tabpanel. The Classic data-dtab contract stays untouched.
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
var handle = fakeWin[api.MOUNT_KEY];
var out = {};

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

var timeline = view.querySelector(".tdch-view-timeline");
var pill = makeEl("BUTTON");
pill.setAttribute("data-open-channel-thread", "m1");
timeline.appendChild(pill);
pill.dispatch("click");

var tab = doc.getElementById(api.DRAWER_TAB_ID);
var body = doc.getElementById(api.DRAWER_BODY_ID);
out.tabRole = tab ? tab.getAttribute("role") : "";
out.tabSelected = tab ? tab.getAttribute("aria-selected") : "";
out.bodyRole = body ? body.getAttribute("role") : "";
out.siblingSelected = dom.drawerTabArtifacts.getAttribute("aria-selected");
out.tabInTabsBar = dom.drawerTabs.children.indexOf(tab) !== -1;
out.classicDtabKept = dom.drawerTabArtifacts.getAttribute("data-dtab") === "artifacts";
out.tabHasNoClassicDtab = tab ? tab.getAttribute("data-dtab") === null : true;

handle.closeChannelView();
out.tabSelectedAfterClose = tab.getAttribute("aria-selected");
out.bodyHiddenAfterClose = body.style.display === "none";

console.log(JSON.stringify(out));
""")
        self.assertEqual(out["tabRole"], "tab")
        self.assertEqual(out["tabSelected"], "true")
        self.assertEqual(out["bodyRole"], "tabpanel")
        self.assertEqual(out["siblingSelected"], "false")
        self.assertTrue(out["tabInTabsBar"])
        self.assertTrue(out["classicDtabKept"])
        self.assertTrue(out["tabHasNoClassicDtab"])
        self.assertEqual(out["tabSelectedAfterClose"], "false")
        self.assertTrue(out["bodyHiddenAfterClose"])

    def test_shared_bridge_subscribe_events_avoids_duplicate_eventsource(self):
        out = _run_dom_async(r"""
var dom = buildTeamDenDom();
var doc = dom.doc, fakeWin = dom.fakeWin;
var sharedClosed = false;
var listeners = [];
var unsubCalls = [];

dom.bridge.subscribeEvents = function (eventName, fn) {
  var entry = { name: eventName, fn: fn, active: true };
  listeners.push(entry);
  return function () {
    entry.active = false;
    unsubCalls.push(eventName);
  };
};

function emitShared(eventName, dataObj) {
  var payload = JSON.stringify(dataObj);
  listeners.forEach(function (entry) {
    if (entry.active && entry.name === eventName) {
      entry.fn({ data: payload });
    }
  });
}

phase2.initTeamDenPhase2(doc, fakeWin, dom.bridge);
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();

var out = {};
out.eventSourcesAfterMount = FakeEventSource.instances.length;
out.subscribedNames = listeners.map(function (e) { return e.name; });

var section = doc.getElementById(api.SECTION_ID);
var view = doc.getElementById(api.VIEW_ID);
var row = mkChannelRowStub(section, "c-ops");
row.dispatch("click");
await tick(); await tick();

var timeline = view.querySelector(".tdch-view-timeline");
emitShared("channel_message", {
  project_id: "p1", channel_id: "c-ops",
  message: mkMsg("m42", 42, agentAuthor("wren", "Wren", ""), T0 + 42000)
});
out.liveMessageRendered = timeline.innerHTML.indexOf("body-m42") !== -1;

// Unmounting (Classic toggle) unsubscribes all 5 callbacks and never closes the shared source.
var staleEntry = listeners.filter(function (e) { return e.name === "channel_message"; })[0];
doc.documentElement.setAttribute("data-layout", "classic");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
out.unsubCount = unsubCalls.length;
out.unsubNames = unsubCalls.slice();
out.sharedClosed = sharedClosed;
out.activeAfterUnmount = listeners.filter(function (e) { return e.active; }).length;

// Stale delivery after unmount is ignored without throwing.
var staleThrew = false;
try {
  staleEntry.fn({
    data: JSON.stringify({
      project_id: "p1", channel_id: "c-ops",
      message: mkMsg("m99", 99, agentAuthor("wren", "Wren", ""), T0 + 99000)
    })
  });
} catch (_) {
  staleThrew = true;
}
out.staleThrew = staleThrew;

// Remounting Team Den re-subscribes cleanly without creating any EventSource.
doc.documentElement.setAttribute("data-layout", "team-den");
phase2.handleLayoutModeChanged(doc, dom.bridge, fakeWin);
await tick(); await tick();
out.eventSourcesAfterRemount = FakeEventSource.instances.length;
out.activeAfterRemount = listeners.filter(function (e) { return e.active; }).length;
out.remountNames = listeners.filter(function (e) { return e.active; }).map(function (e) { return e.name; });

console.log(JSON.stringify(out));
""")
        expected_events = [
            "channel_message",
            "channel_reaction",
            "channel_updated",
            "channel_created",
            "channel_archived",
        ]
        self.assertEqual(out["eventSourcesAfterMount"], 0)
        self.assertEqual(out["subscribedNames"], expected_events)
        self.assertTrue(out["liveMessageRendered"])
        self.assertEqual(out["unsubCount"], 5)
        self.assertEqual(out["unsubNames"], expected_events)
        self.assertFalse(out["sharedClosed"])
        self.assertEqual(out["activeAfterUnmount"], 0)
        self.assertFalse(out["staleThrew"])
        self.assertEqual(out["eventSourcesAfterRemount"], 0)
        self.assertEqual(out["activeAfterRemount"], 5)
        self.assertEqual(out["remountNames"], expected_events)

    def test_index_html_exposes_shared_sse_bridge_and_side_stream_cleanup(self):
        index = (ROOT / "packages" / "wolfeden" / "index.html").read_text(encoding="utf-8")
        self.assertIn("eventsSubscribers: [],", index)

        bridge_start = index.index("window._wolfedenTeamDenBridge = {")
        bridge_end = index.index("\n  };", bridge_start)
        bridge_block = index[bridge_start:bridge_end]
        self.assertIn("subscribeEvents: function (eventName, listener)", bridge_block)
        self.assertIn("state.eventsSubscribers.push(entry)", bridge_block)
        self.assertIn("state.eventsSource.removeEventListener", bridge_block)

        connect_start = index.index("function connectSidebarEvents() {")
        connect_end = index.index("\n  window.addEventListener(\"beforeunload\"", connect_start)
        connect_block = index[connect_start:connect_end]
        self.assertIn("for (let i = 0; i < state.eventsSubscribers.length; i += 1)", connect_block)
        self.assertIn("src.addEventListener(sub.name, sub.fn)", connect_block)

        unload_end = index.index("\n  });", connect_end)
        unload_block = index[connect_end:unload_end]
        self.assertIn("disconnectSideStream();", unload_block)


if __name__ == "__main__":
    unittest.main()