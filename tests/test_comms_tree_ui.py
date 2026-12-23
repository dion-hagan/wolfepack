#!/usr/bin/env python3
"""Hermetic UI regression tests for the Live Comms Tree lens (Bead wp-06a.36).

Verifies the frontend half of wp-06a.36 (backend coverage lives in
tests/test_comms_tree_routes.py):

1. Static invariants: LF endings, node --check, index.html lens wiring
   (#perfLensSwitch, #commsTreeCard, #commsClosingSoonCard, no inline comms
   logic per the Monolith Freeze), and css/comms-tree.css responsive
   (iPad 820px / iOS 480px) + reduced-motion + edge-pulse keyframes.
2. Pure JS helpers via Node.js (no DOM): status/tier vocabulary,
   buildTreeModel hierarchy with orphans, self-parents, back-edge cycles and
   closed-cycle promotion (every node renders exactly once), edge aggregation,
   local-time ETA formatting and the closing-soon feature headline.
3. Simulated-DOM controller lifecycle via Node.js using the same hand-rolled
   mini-DOM convention as tests/test_team_den_phase3_ui.py (this repo has no
   jsdom): lens switching with zero DOM loss for the Activity card, visibility
   gating (tab hidden / performance view closed / MutationObserver), the
   bounded 15s refresh, project-switch race safety (stale + mismatched
   responses ignored), every fetch error state with retry, hostile-label
   rendering as text only (never innerHTML), closing-soon top-4 rows,
   keyboard navigation + roving tabindex, collapse/focus persistence across
   re-renders, auto-mount and dormant-without-hooks paths.

100% hermetic: installs the tests._isolation sandbox, runs Node in throwaway
temp files with a stubbed fetch (no network) and fake timers, and never
touches live WolfeDen state. TZ=UTC is forced for deterministic Intl output.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "comms-tree.js"
MODULE_CSS = WOLFEDEN_DIR / "css" / "comms-tree.css"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_NODE_TIMEOUT = 30


def _run_node(script: str) -> dict:
    """Run a Node script in a throwaway temp file; it must print one JSON line."""
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available")
    env = dict(os.environ)
    env["TZ"] = "UTC"  # deterministic Intl.DateTimeFormat output
    with tempfile.TemporaryDirectory() as tmp:
        script_path = pathlib.Path(tmp) / "run.js"
        script_path.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            errors="replace",  # Windows cp1252 stderr must not crash the decode
            timeout=_NODE_TIMEOUT,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Node script failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip())


def _pure_script(body: str) -> str:
    head = "const api = require(" + json.dumps(str(MODULE_JS)) + ");\n"
    return _JS_HELPERS + "\n" + head + body + "\ndone();\n"


def _dom_script(body: str, pid: str = "p1", ready_state: str = "complete",
                bridge: str = "yes") -> str:
    parts = [
        _JS_HELPERS,
        _JS_DOM,
        "const shim = makeShimDom();",
        "shim.doc.readyState = " + json.dumps(ready_state) + ";",
        "const fx = buildFixture(shim);",
        "const env = installGlobals(shim);",
    ]
    if bridge == "yes":
        parts.append("let activePid = " + json.dumps(pid) + ";")
        parts.append(
            "globalThis.window._wolfedenTeamDenBridge = "
            "{ getActiveProjectId: function () { return activePid; } };"
        )
    parts.append("const api = require(" + json.dumps(str(MODULE_JS)) + ");")
    return (
        "\n".join(parts)
        + "\n(async function () {\n"
        + body
        + "\n})().then(function () { done(); }, function (err) {"
        + " console.error(err && err.stack ? err.stack : String(err));"
        + " process.exit(1); });\n"
    )

_JS_HELPERS = r"""
function assert(cond, msg) { if (!cond) throw new Error("ASSERT: " + msg); }
function eq(actual, expected, msg) {
  if (actual !== expected) {
    throw new Error("ASSERT: " + msg + " -- expected "
      + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
  }
}
function done(out) { console.log(JSON.stringify(Object.assign({ ok: true }, out || {}))); }
function drain() { return new Promise(function (r) { setTimeout(r, 0); }); }
function res(status, body) {
  var text;
  if (typeof body === "string") text = body;
  else if (body === undefined || body === null) text = "";
  else text = JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status: status,
    text: function () { return Promise.resolve(text); },
  };
}
function textOf(el) { return el ? el.textContent : ""; }
function isoFromNow(mins) { return new Date(Date.now() + mins * 60000).toISOString(); }
"""

_JS_DOM = r"""
// ---- hermetic mini-DOM shim (repo has no jsdom; mirrors the convention in
// ---- tests/test_team_den_phase3_ui.py, extended for this module's surface)
function makeShimDom() {
  const htmlWrites = [];
  function makeClassList() {
    const set = new Set();
    return {
      _set: set,
      add() { for (const c of arguments) if (c) set.add(c); },
      remove() { for (const c of arguments) set.delete(c); },
      contains(c) { return set.has(c); },
      toggle(c, force) {
        const next = force === undefined ? !set.has(c) : Boolean(force);
        if (next) set.add(c); else set.delete(c);
        return next;
      },
    };
  }
  function matchesOne(el, s) {
    if (!s) return false;
    if (s.charAt(0) === ".") return el.classList.contains(s.slice(1));
    if (s.charAt(0) === "#") return el.id === s.slice(1);
    const m = s.match(/^\[([a-zA-Z0-9_-]+)(?:=["']?([^"'\]]*)["']?)?\]$/);
    if (m) {
      return m[2] !== undefined
        ? el.getAttribute(m[1]) === m[2]
        : el.getAttribute(m[1]) !== null;
    }
    return el.tagName === s.toUpperCase();
  }
  function matches(el, sel) {
    if (!el || !sel) return false;
    return String(sel).split(",").some(function (part) {
      return matchesOne(el, part.trim());
    });
  }
  function makeEvent(type, ev) {
    const base = {
      type: type,
      target: null,
      _stopped: false,
      _defaultPrevented: false,
      stopPropagation() { this._stopped = true; },
      preventDefault() { this._defaultPrevented = true; },
    };
    if (ev) Object.assign(base, ev);
    return base;
  }
  const shimDoc = {
    hidden: false,
    readyState: "complete",
    activeElement: null,
    _byId: Object.create(null),
    _listeners: Object.create(null),
    createElement(tag) { return makeEl(tag); },
    getElementById(id) { return this._byId[id] || null; },
    addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    removeEventListener(t, fn) {
      const l = this._listeners[t];
      if (!l) return;
      const i = l.indexOf(fn);
      if (i !== -1) l.splice(i, 1);
    },
    dispatch(type, ev) {
      const base = makeEvent(type, ev);
      for (const fn of (this._listeners[type] || []).slice()) fn(base);
      return base;
    },
    _listenerCount(t) { return (this._listeners[t] || []).length; },
  };
  function makeEl(tag) {
    const cls = makeClassList();
    return {
      tagName: String(tag || "div").toUpperCase(),
      id: "",
      attrs: Object.create(null),
      style: {},
      children: [],
      parentNode: null,
      listeners: Object.create(null),
      _text: "",
      hidden: false,
      // `title` reflects to the attribute like the real DOM (the module sets .title)
      get title() {
        return Object.prototype.hasOwnProperty.call(this.attrs, "title") ? this.attrs.title : "";
      },
      set title(v) { this.attrs.title = String(v == null ? "" : v); },
      type: "",
      classList: cls,
      get childNodes() { return this.children; },
      get firstChild() { return this.children[0] || null; },
      get parentElement() { return this.parentNode; },
      get className() { return Array.from(cls._set).join(" "); },
      set className(v) {
        cls._set.clear();
        String(v == null ? "" : v).split(/\s+/).filter(Boolean).forEach(function (c) {
          cls._set.add(c);
        });
      },
      get textContent() {
        if (this.children.length === 0) return this._text;
        return this._text + this.children.map(function (c) {
          return c.textContent;
        }).join("");
      },
      set textContent(v) { this._text = String(v == null ? "" : v); this.children = []; },
      get innerHTML() { return ""; },
      set innerHTML(v) { htmlWrites.push(String(v)); },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) {
        return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
      },
      removeAttribute(k) { delete this.attrs[k]; },
      hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); },
      appendChild(child) {
        if (!child) return child;
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx !== -1) { this.children.splice(idx, 1); child.parentNode = null; }
        return child;
      },
      contains(node) {
        let cur = node;
        while (cur) { if (cur === this) return true; cur = cur.parentNode; }
        return false;
      },
      closest(sel) {
        let cur = this;
        while (cur) { if (matches(cur, sel)) return cur; cur = cur.parentNode; }
        return null;
      },
      matches(sel) { return matches(this, sel); },
      querySelectorAll(sel) {
        const out = [];
        (function walk(n) {
          for (const c of n.children) {
            if (matches(c, sel)) out.push(c);
            walk(c);
          }
        })(this);
        return out;
      },
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
      addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
      dispatch(type, ev) {
        const base = makeEvent(type, ev);
        let cur = this;
        while (cur) {
          const ls = (cur.listeners && cur.listeners[type]) ? cur.listeners[type].slice() : [];
          for (const fn of ls) fn(base);
          if (base._stopped) break;
          cur = cur.parentNode;
        }
        return base;
      },
      focus() { shimDoc.activeElement = this; },
    };
  }
  return { doc: shimDoc, makeEl: makeEl, matches: matches, htmlWrites: htmlWrites };
}

function installGlobals(shim) {
  const g = globalThis;
  g.window = {};
  g.document = shim.doc;
  const fetchCalls = [];
  function mkAbortError() {
    const e = new Error("Request cancelled");
    e.name = "AbortError";
    return e;
  }
  g.fetch = function (url, init) {
    const call = { url: url, init: init || null, settled: false };
    fetchCalls.push(call);
    return new Promise(function (resolve, reject) {
      call.resolve = function (r) { if (call.settled) return; call.settled = true; resolve(r); };
      call.reject = function (e) { if (call.settled) return; call.settled = true; reject(e); };
      const sig = call.init && call.init.signal;
      if (sig) {
        if (sig.aborted) { call.reject(mkAbortError()); return; }
        sig.addEventListener("abort", function () { call.reject(mkAbortError()); });
      }
    });
  };
  const timers = [];
  const cleared = [];
  g.setInterval = function (fn, ms) {
    const id = timers.length + 1;
    timers.push({ id: id, fn: fn, ms: ms });
    return id;
  };
  g.clearInterval = function (id) {
    cleared.push(id);
    const i = timers.findIndex(function (t) { return t.id === id; });
    if (i !== -1) timers.splice(i, 1);
  };
  const observers = [];
  g.MutationObserver = class {
    constructor(cb) { this.cb = cb; this.observed = []; observers.push(this); }
    observe(target, options) { this.observed.push({ target: target, options: options }); }
    disconnect() {}
    trigger() { this.cb([]); }
  };
  return { fetchCalls: fetchCalls, timers: timers, cleared: cleared, observers: observers };
}

function buildFixture(shim) {
  const doc = shim.doc;
  function mk(tag, id, cls) {
    const e = shim.makeEl(tag);
    if (id) { e.id = id; doc._byId[id] = e; }
    if (cls) e.className = cls;
    return e;
  }
  const pv = mk("section", "performanceView", "usage-view performance-view open");
  const act = mk("div", "perfActivityTreeCard", "split-card perf-activity-card");
  const lens = mk("div", "perfLensSwitch", "comms-lens-switch");
  lens.setAttribute("role", "group");
  lens.setAttribute("aria-label", "Performance lens");
  const bAct = mk("button", "", "comms-lens-btn active");
  bAct.setAttribute("data-comms-lens", "activity");
  bAct.setAttribute("aria-pressed", "true");
  bAct.textContent = "Activity";
  const bComms = mk("button", "", "comms-lens-btn");
  bComms.setAttribute("data-comms-lens", "comms");
  bComms.setAttribute("aria-pressed", "false");
  bComms.textContent = "Comms Tree";
  lens.appendChild(bAct);
  lens.appendChild(bComms);
  const card = mk("div", "commsTreeCard", "split-card comms-tree-card");
  card.hidden = true;
  const upd = mk("span", "commsTreeUpdatedAt", "mono comms-updated");
  const toolbar = mk("div", "", "comms-toolbar");
  const legend = mk("div", "", "comms-legend");
  legend.setAttribute("aria-label", "Edge kinds");
  ["delegation", "callback", "bridge", "channel"].forEach(function (k) {
    const it = mk("span", "", "comms-legend-item");
    it.setAttribute("data-edge-kind", k);
    legend.appendChild(it);
  });
  const refresh = mk("button", "commsTreeRefreshBtn", "btn-ghost comms-refresh-btn");
  refresh.type = "button";
  refresh.textContent = "Refresh";
  const stateBox = mk("div", "commsTreeState", "comms-tree-state");
  stateBox.setAttribute("role", "status");
  stateBox.hidden = true;
  const body = mk("div", "commsTreeBody", "comms-tree-body");
  body.hidden = true;
  const summary = mk("p", "commsTreeSummary", "comms-tree-summary");
  summary.setAttribute("role", "status");
  const closing = mk("div", "commsClosingSoonCard", "split-card comms-closing-card");
  closing.hidden = true;
  const closingBody = mk("div", "commsClosingSoonBody", "comms-closing-body");
  pv.appendChild(act);
  pv.appendChild(lens);
  card.appendChild(upd);
  card.appendChild(toolbar);
  toolbar.appendChild(legend);
  toolbar.appendChild(refresh);
  card.appendChild(stateBox);
  card.appendChild(body);
  card.appendChild(summary);
  closing.appendChild(closingBody);
  pv.appendChild(card);
  pv.appendChild(closing);
  const sentinel = shim.makeEl("div");
  sentinel.className = "activity-sentinel";
  sentinel.textContent = "ACTIVITY_SENTINEL";
  act.appendChild(sentinel);
  return {
    pv, act, lens, bAct, bComms, card, upd, toolbar, legend, refresh,
    stateBox, body, summary, closing, closingBody, sentinel,
  };
}
"""

def _node(nid, parent=None, tier="pup", label=None, handle=None, status="running",
          model=None, preview=None):
    n = {
        "id": nid,
        "parent_id": parent,
        "tier": tier,
        "label": nid if label is None else label,
        "handle": handle,
    }
    if status is not None:
        n["status"] = status
    if model is not None:
        n["model"] = model
    if preview is not None:
        n["preview"] = preview
    return n


def _edge(eid, frm, to, kind, active=False, ts=None, label=None):
    e = {"id": eid, "from": frm, "to": to, "kind": kind, "active": bool(active)}
    if ts is not None:
        e["timestamp"] = ts
    if label is not None:
        e["label"] = label
    return e


def _payload(nodes, edges=None, closing=None, project_id="p1", ok=True,
             schema="comms_tree.v1", drop=()):
    p = {
        "ok": ok,
        "schema_version": schema,
        "generated_at": "2026-12-22T12:00:00Z",
        "project_id": project_id,
        "project_name": "Repo A",
        "project_slug": "repo-a",
        "nodes": nodes,
        "edges": edges if edges is not None else [],
        "closing_soon": closing if closing is not None else [],
    }
    for key in drop:
        p.pop(key, None)
    return p


class TestCommsTreeStaticFiles(unittest.TestCase):
    """Static invariants for index.html wiring, css/comms-tree.css and the module."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.css = MODULE_CSS.read_bytes().decode("utf-8")

    def test_files_exist_and_use_lf_endings(self) -> None:
        for path in (MODULE_JS, MODULE_CSS):
            self.assertTrue(path.is_file(), f"{path} is missing")
            self.assertNotIn(b"\r\n", path.read_bytes(), f"{path.name} must use LF endings")
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")

    def test_node_syntax_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available")
        proc = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

    def test_index_html_lens_wiring(self) -> None:
        html = self.html
        self.assertIn('<link rel="stylesheet" href="/css/comms-tree.css">', html)
        self.assertEqual(html.count('<script src="/js/comms-tree.js"></script>'), 1)
        # Lens switch sits in the Performance head with exactly two segments.
        self.assertIn(
            '<div class="comms-lens-switch" id="perfLensSwitch" role="group" '
            'aria-label="Performance lens">', html)
        self.assertIn(
            '<button class="comms-lens-btn active" type="button" '
            'data-comms-lens="activity" aria-pressed="true">Activity</button>', html)
        self.assertIn(
            '<button class="comms-lens-btn" type="button" '
            'data-comms-lens="comms" aria-pressed="false">Comms Tree</button>', html)
        # Comms tree card + state slots (all start hidden; js/comms-tree.js owns them).
        self.assertIn('<div class="split-card comms-tree-card" id="commsTreeCard" hidden>', html)
        self.assertIn('id="commsTreeUpdatedAt"', html)
        self.assertIn('id="commsTreeRefreshBtn"', html)
        self.assertIn(
            '<div class="comms-tree-state" id="commsTreeState" role="status" hidden>', html)
        self.assertIn('<div class="comms-tree-body" id="commsTreeBody" hidden>', html)
        self.assertIn(
            '<p class="comms-tree-summary" id="commsTreeSummary" role="status">', html)
        # Closing-soon is a separate card.
        self.assertIn(
            '<div class="split-card comms-closing-card" id="commsClosingSoonCard" hidden>', html)
        self.assertIn('id="commsClosingSoonBody"', html)
        # The pre-existing Activity card the lens switch toggles.
        self.assertIn('id="perfActivityTreeCard"', html)
        self.assertIn('id="performanceView"', html)
        # Legend covers all four edge kinds, in kind order, inside the card.
        card_start = html.index('id="commsTreeCard"')
        card_end = html.index('id="commsClosingSoonCard"')
        region = html[card_start:card_end]
        positions = []
        for kind in ("delegation", "callback", "bridge", "channel"):
            needle = 'data-edge-kind="' + kind + '"'
            self.assertIn(needle, region, f"legend missing {kind}")
            positions.append(region.index(needle))
        self.assertEqual(positions, sorted(positions), "legend order")

    def test_markup_order_and_no_inline_comms_logic(self) -> None:
        html = self.html
        pos_pv = html.index('id="performanceView"')
        pos_lens = html.index('id="perfLensSwitch"')
        pos_act = html.index('id="perfActivityTreeCard"')
        pos_card = html.index('id="commsTreeCard"')
        pos_closing = html.index('id="commsClosingSoonCard"')
        pos_script = html.index('<script src="/js/comms-tree.js"></script>')
        self.assertLess(pos_pv, pos_lens)
        self.assertLess(pos_lens, pos_act)
        self.assertLess(pos_act, pos_card)
        self.assertLess(pos_card, pos_closing)
        self.assertLess(pos_closing, pos_script)  # the script tag rides at end of body
        # Monolith Freeze: no comms logic or globals inline in index.html.
        self.assertNotIn("buildTreeModel", html)
        self.assertNotIn("WolfeDenCommsTree", html)

    def test_css_responsive_motion_and_keyframes(self) -> None:
        css = self.css
        self.assertIn("@keyframes comms-edge-pulse", css)
        self.assertGreaterEqual(css.count("comms-edge-pulse"), 2, "keyframes used by a rule")
        # The standalone indent rule (a grouped reset rule also mentions .comms-children).
        self.assertIn(".comms-children {\n  padding-left: 14px;\n  margin-left: 9px;", css)
        ipad_start = css.index("@media (max-width: 820px)")
        ios_start = css.index("@media (max-width: 480px)")
        rm_start = css.index("@media (prefers-reduced-motion: reduce)")
        ipad = css[ipad_start:ios_start]
        ios = css[ios_start:rm_start]
        rm = css[rm_start:]
        for needle in (".comms-children", "padding-left: 11px", "margin-left: 7px",
                       ".comms-tree-body", "max-height: 480px",
                       ".comms-model", "max-width: 140px"):
            self.assertIn(needle, ipad, f"iPad block missing {needle}")
        for needle in (".comms-lens-switch", "width: 100%", ".comms-lens-btn",
                       "min-height: 36px", ".comms-twisty", "28px",
                       ".comms-tree-body", "max-height: 60vh",
                       ".comms-refresh-btn", ".comms-closing-meta"):
            self.assertIn(needle, ios, f"iOS block missing {needle}")
        for needle in (".comms-edge-active", "animation: none", "transition: none"):
            self.assertIn(needle, rm, f"reduced-motion block missing {needle}")
        for selector in (".comms-closing-item", ".comms-closed-badge",
                         ".comms-progress-track", ".comms-progress-fill",
                         ".comms-closing-eta", ".comms-lens-btn"):
            self.assertIn(selector, css, f"missing selector {selector}")


class TestCommsTreePureHelpers(unittest.TestCase):
    """Pure JS helper unit tests via Node.js (no DOM, no network)."""

    def test_constants_and_status_vocabulary(self) -> None:
        body = """
eq(api.SCHEMA_VERSION, "comms_tree.v1", "schema version constant");
eq(api.REFRESH_MS, 15000, "bounded refresh interval");
eq(api.EDGE_KINDS.join(","), "delegation,callback,bridge,channel", "edge kinds");
eq(api.TIER_LABELS.den_lead, "Den Lead", "tier label den_lead");
eq(api.TIER_LABELS.pup, "Pup", "tier label pup");
eq(api.isLiveStatus("running"), true, "running is live");
eq(api.isLiveStatus("  BLOCKED  "), true, "blocked is live (not terminal)");
eq(api.isLiveStatus("in_progress"), true, "in_progress is live");
eq(api.isLiveStatus("idle"), true, "idle is live");
eq(api.isLiveStatus("done"), false, "done is terminal");
eq(api.isLiveStatus("DONE"), false, "terminal match is case-insensitive");
eq(api.isLiveStatus("failed"), false, "failed is terminal");
eq(api.isLiveStatus("timed_out"), false, "timed_out is terminal");
eq(api.isLiveStatus("canceled"), false, "canceled is terminal");
eq(api.isLiveStatus("cancelled"), false, "cancelled is terminal");
eq(api.isLiveStatus(""), false, "empty status is not live");
eq(api.isLiveStatus(null), false, "null status is not live");
eq(api.statusTone("blocked"), "warn", "tone blocked");
eq(api.statusTone("done"), "done", "tone done");
eq(api.statusTone("completed"), "done", "tone completed");
eq(api.statusTone("closed"), "done", "tone closed");
eq(api.statusTone("failed"), "danger", "tone failed");
eq(api.statusTone("timed_out"), "danger", "tone timed_out");
eq(api.statusTone("running"), "live", "tone running");
eq(api.statusTone("working"), "live", "tone working");
eq(api.statusTone("streaming"), "live", "tone streaming");
eq(api.statusTone("idle"), "idle", "tone idle");
eq(api.statusTone("waiting"), "idle", "tone unknown non-terminal");
eq(api.statusTone(""), "unknown", "tone empty");
eq(api.statusTone(null), "unknown", "tone null");
eq(api.tierRank("den_lead"), 0, "rank den_lead");
eq(api.tierRank("BETA"), 2, "rank is case-insensitive");
eq(api.tierRank("wizard"), 9, "rank unknown tier");
eq(api.tierRank(""), 9, "rank empty tier");
eq(api.tierLabel("alpha"), "Alpha", "label alpha");
eq(api.tierLabel("wizard"), "Agent", "label unknown tier");
eq(api.tierLabel(null), "Agent", "label null tier");
"""
        result = _run_node(_pure_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_tree_hierarchy_sorting_and_depths(self) -> None:
        payload = _payload([
            _node("dl", tier="den_lead", label="Root Lead"),
            _node("al", parent="dl", tier="alpha", label="Alpha One"),
            _node("al2", parent="dl", tier="alpha", label="alpha lower"),
            _node("be", parent="al", tier="beta", label="Beta Two"),
            _node("pu", parent="be", tier="pup", label="Pup Three"),
            _node("rev", tier="reviewer", label="A reviewer"),
        ])
        body = """
const m = api.buildTreeModel(%(pay)s);
eq(m.roots.map(function (r) { return r.id; }).join(","), "dl,rev", "roots sorted by tier rank");
eq(m.byId.dl.children.map(function (c) { return c.id; }).join(","), "al,al2",
   "children keep payload order (only roots are sorted)");
eq(m.byId.al.children.map(function (c) { return c.id; }).join(","), "be", "child link");
eq(m.byId.be.children.map(function (c) { return c.id; }).join(","), "pu", "grandchild link");
eq(m.byId.dl.depth, 0, "root depth 0");
eq(m.byId.al2.depth, 1, "depth alpha");
eq(m.byId.be.depth, 2, "depth beta");
eq(m.byId.pu.depth, 3, "depth pup");
eq(m.stats.nodes, 6, "stats nodes");
eq(m.stats.edges, 0, "stats edges");
eq(m.stats.live, 6, "stats live (all running)");
const m2 = api.buildTreeModel({nodes: [
  {id: "zeta", tier: "pup", label: "Same"},
  {id: "alpha", tier: "pup", label: "same"},
]});
eq(m2.roots.map(function (r) { return r.id; }).join(","), "alpha,zeta",
   "equal labels tie-break by id");
""" % {"pay": json.dumps(payload)}
        result = _run_node(_pure_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_tree_orphans_cycles_and_junk(self) -> None:
        body = """
function walk(roots, fn) {
  for (const r of roots) { fn(r); walk(r.children, fn); }
}
function countOnce(m) {
  let n = 0;
  walk(m.roots, function () { n += 1; });
  return n;
}
function flagged(m) {
  let n = 0;
  walk(m.roots, function (node) { if (node.cycle) n += 1; });
  return n;
}
let m = api.buildTreeModel(null);
eq(m.roots.length, 0, "null payload -> no roots");
eq(m.stats.nodes, 0, "null payload -> zero stats");
m = api.buildTreeModel({});
eq(m.roots.length, 0, "empty object payload -> no roots");
m = api.buildTreeModel({nodes: "nope", edges: "nope"});
eq(m.roots.length, 0, "non-array lists ignored");
m = api.buildTreeModel({nodes: [null, 42, "str", {id: ""}, {id: "  "}]});
eq(m.stats.nodes, 0, "junk node entries skipped");
m = api.buildTreeModel({nodes: [{id: "a", label: "First"}, {id: "a", label: "Second"}]});
eq(m.stats.nodes, 1, "duplicate id skipped");
eq(m.byId.a.label, "First", "first duplicate wins");
m = api.buildTreeModel({nodes: [{id: "z", label: "  "}]});
eq(m.byId.z.label, "z", "blank label falls back to id");
m = api.buildTreeModel({nodes: [
  {id: "x", parent_id: "ghost", tier: "pup"},
  {id: "r", tier: "den_lead"},
]});
eq(m.roots.map(function (r) { return r.id; }).join(","), "r,x", "orphan joins roots");
eq(m.byId.x.orphan, true, "orphan flagged");
eq(m.byId.x.cycle, false, "orphan is not a cycle");
m = api.buildTreeModel({nodes: [{id: "s", parent_id: "s"}]});
eq(m.byId.s.cycle, true, "self-parent flagged");
eq(m.roots.length, 1, "self-parent renders as a root");
eq(countOnce(m), 1, "self-parent renders exactly once");
m = api.buildTreeModel({nodes: [
  {id: "a", parent_id: "b"},
  {id: "b", parent_id: "a"},
]});
eq(m.roots.length, 1, "two-cycle promotes one root");
eq(countOnce(m), 2, "two-cycle nodes render exactly once");
eq(flagged(m), 1, "two-cycle flags exactly the promoted head");
m = api.buildTreeModel({nodes: [
  {id: "a", parent_id: "b", label: "A"},
  {id: "b", parent_id: "c", label: "B"},
  {id: "c", parent_id: "a", label: "C"},
]});
eq(m.roots.length, 1, "three-cycle promotes one root");
eq(m.roots[0].id, "a", "lowest label promoted deterministically");
eq(countOnce(m), 3, "three-cycle nodes render exactly once");
eq(flagged(m), 1, "three-cycle flags exactly one node");
eq(m.byId.c.children.map(function (c) { return c.id; }).join(","), "b",
   "component structure preserved after the back link breaks");
m = api.buildTreeModel({nodes: [
  {id: "r", tier: "den_lead"},
  {id: "a", parent_id: "r"},
  {id: "p", parent_id: "q"},
  {id: "q", parent_id: "p"},
]});
eq(m.roots.length, 2, "normal root plus promoted cycle head");
eq(countOnce(m), 4, "cycle component coexists with the normal tree");
"""
        result = _run_node(_pure_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_tree_edge_aggregation(self) -> None:
        body = """
const m = api.buildTreeModel({
  nodes: [{id: "a"}, {id: "b"}, {id: "c"}],
  edges: [
    {id: "e1", from: "a", to: "b", kind: "delegation", active: true,
     timestamp: "2026-12-22T10:00:00Z", label: "dep1"},
    {id: "e2", from: "a", to: "b", kind: "delegation", active: false,
     timestamp: "2026-12-22T11:00:00Z", label: "dep2"},
    {id: "e3", from: "b", to: "a", kind: "callback", active: true,
     timestamp: "2026-12-22T09:00:00Z"},
    {id: "e4", from: "a", to: "zzz", kind: "bridge", active: true},
    {id: "e5", from: "a", to: "b", kind: "hack", active: true},
    {id: "e6", from: "a", to: "a", kind: "channel", active: true},
    null,
    {id: "e7", from: "a", to: "b", kind: "bridge", label: "x"},
    {id: "e8", from: "ghost", to: "b", kind: "delegation", active: true},
  ],
});
eq(m.stats.edges, 7, "valid edge count (unknown kind and junk skipped)");
const A = m.edgesByNode.a.byKind;
eq(A.delegation.count, 2, "a delegation count");
eq(A.delegation.active, 1, "a delegation active");
eq(A.delegation.outbound, 2, "a delegation outbound");
eq(A.delegation.latestTs, "2026-12-22T11:00:00Z", "a delegation latest ts");
eq(A.delegation.latestLabel, "dep2", "a delegation latest label");
eq(A.callback.count, 1, "a callback count");
eq(A.callback.inbound, 1, "a callback inbound");
eq(A.bridge.count, 2, "a bridge count (unknown endpoint still counts from-side)");
eq(A.bridge.latestLabel, "x", "empty-ts edge keeps its label");
eq(A.channel.count, 1, "self-edge counts outbound only");
eq(A.channel.outbound, 1, "self-edge outbound");
const B = m.edgesByNode.b.byKind;
eq(B.delegation.count, 3, "b delegation count");
eq(B.delegation.inbound, 3, "b delegation inbound");
eq(B.callback.outbound, 1, "b callback outbound");
eq(m.edgesByNode.c, undefined, "untouched node has no edge record");
eq(m.edgesByNode.a.byKind.hack, undefined, "unknown kind never aggregated");
"""
        result = _run_node(_pure_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_parse_iso_and_local_eta(self) -> None:
        body = """
eq(api.parseIsoDate(null), null, "parse null");
eq(api.parseIsoDate(""), null, "parse empty string");
eq(api.parseIsoDate("garbage"), null, "parse garbage");
assert(api.parseIsoDate("2026-12-22T12:00:00Z") instanceof Date, "parse valid ISO");
const now = new Date("2026-12-22T12:00:00Z");
function iso(mins) { return new Date(now.getTime() + mins * 60000).toISOString(); }
let r = api.formatEtaLocal(iso(30), now);
eq(r.overdue, false, "future is not overdue");
eq(r.rel, " (in ~30 min)", "30-minute relative hint");
assert(typeof r.text === "string" && r.text.length > 0, "eta text non-empty");
eq(r.text, new Intl.DateTimeFormat(undefined, {
  weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
}).format(new Date(iso(30))), "eta text matches the browser-local Intl formatting");
eq(api.formatEtaLocal(iso(180), now).rel, " (in ~3 h)", "3-hour hint");
eq(api.formatEtaLocal(iso(90), now).rel, " (in ~1.5 h)", "90-minute hint rolls to hours");
eq(api.formatEtaLocal(iso(47 * 60), now).rel, " (in ~47 h)", "47-hour hint");
eq(api.formatEtaLocal(iso(49 * 60), now).rel, "", "beyond 48h has no relative hint");
r = api.formatEtaLocal(iso(-45), now);
eq(r.overdue, true, "past eta is overdue");
eq(r.rel, " (was due ~45 min ago)", "45-minute past hint");
eq(api.formatEtaLocal(iso(-200), now).rel, " (was due ~3.3 h ago)", "200-minute past hint");
eq(api.formatEtaLocal(null, now), null, "null eta");
eq(api.formatEtaLocal("nope", now), null, "garbage eta");
eq(api.formatEtaLocal(iso(30), now).text, api.formatEtaLocal(iso(30), now).text,
   "deterministic text");
"""
        result = _run_node(_pure_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_feature_headline(self) -> None:
        body = """
eq(api.featureHeadline({feature_name: "Ship widget"}), "Ship widget", "feature name");
eq(api.featureHeadline({feature_name: "  Padded  "}), "Padded", "name is trimmed");
eq(api.featureHeadline({feature_name: ""}), "Untitled work item", "blank name");
eq(api.featureHeadline({}), "Untitled work item", "missing name");
eq(api.featureHeadline(null), "Untitled work item", "null item");
eq(api.featureHeadline("str"), "Untitled work item", "non-object item");
"""
        result = _run_node(_pure_script(body))
        self.assertEqual(result.get("ok"), True)

class TestCommsTreeDomMountAndLens(unittest.TestCase):
    """Simulated-DOM mount, lens switch, visibility and project-race lifecycle."""

    def test_mount_lens_switch_and_activity_dom_preservation(self) -> None:
        body = """
// readyState was "complete" at require time: mount() already ran
eq(fx.card.hidden, true, "comms card hidden initially");
eq(fx.closing.hidden, true, "closing card hidden initially");
eq(fx.act.hidden, false, "activity card visible initially");
eq(fx.bAct.getAttribute("aria-pressed"), "true", "activity lens pressed");
eq(fx.lens.querySelectorAll("[data-comms-lens]").length, 2, "two lens segments");
// switch to the comms lens
fx.lens.dispatch("click", { target: fx.bComms });
await drain();  // fetchJson defers the fetch() call into a microtask
eq(fx.card.hidden, false, "comms card shown");
eq(fx.closing.hidden, false, "closing card shown");
eq(fx.act.hidden, true, "activity card hidden on comms lens");
eq(fx.bComms.getAttribute("aria-pressed"), "true", "comms pressed");
assert(fx.bComms.classList.contains("active"), "comms active class");
eq(fx.bAct.getAttribute("aria-pressed"), "false", "activity unpressed");
assert(!fx.bAct.classList.contains("active"), "activity class removed");
// zero DOM loss: the Activity card keeps its own subtree across the round trip
eq(fx.act.children.length, 1, "activity card kept its children");
eq(fx.sentinel.textContent, "ACTIVITY_SENTINEL", "sentinel intact");
fx.lens.dispatch("click", { target: fx.bAct });
eq(fx.card.hidden, true, "comms card hidden again");
eq(fx.act.hidden, false, "activity visible again");
eq(fx.act.children.length, 1, "sentinel still intact after round trip");
eq(fx.bAct.getAttribute("aria-pressed"), "true", "activity pressed again");
// clicking the switch wrapper outside a lens button changes nothing
fx.lens.dispatch("click", { target: fx.lens });
eq(fx.act.hidden, false, "non-button click ignored");
// becoming visible on the comms lens fired exactly one project-scoped fetch
eq(env.fetchCalls.length, 1, "one fetch on lens switch");
eq(env.fetchCalls[0].url, "/api/comms-tree?project_id=p1", "fetch URL");
eq(env.fetchCalls[0].init.method, "GET", "fetch method");
eq(env.fetchCalls[0].init.credentials, "same-origin", "fetch credentials");
eq(env.fetchCalls[0].init.cache, "no-store", "fetch cache");
eq(env.fetchCalls[0].init.headers.Accept, "application/json", "fetch Accept header");
assert(env.fetchCalls[0].init.signal, "fetch carries an AbortSignal");
env.fetchCalls[0].resolve(res(200, %(empty)s));
await drain();
eq(shim.htmlWrites.length, 0, "module never assigns innerHTML");
""" % {"empty": json.dumps(_payload([]))}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_visibility_gating_and_bounded_refresh(self) -> None:
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
eq(env.fetchCalls.length, 1, "fetch on show");
eq(env.timers.length, 1, "refresh timer started");
eq(env.timers[0].ms, 15000, "interval is REFRESH_MS");
env.fetchCalls[0].resolve(res(200, %(empty)s));
await drain();
// hidden tab: timer stops and the in-flight request aborts
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
eq(env.fetchCalls.length, 2, "refresh button forces a fetch");
shim.doc.hidden = true;
shim.doc.dispatch("visibilitychange");
eq(env.timers.length, 0, "timer stopped when hidden");
assert(env.cleared.length >= 1, "clearInterval called");
assert(env.fetchCalls[1].init.signal.aborted, "in-flight aborted when hidden");
await drain();
// visible again: the timer comes back; fresh data is not immediately refetched
shim.doc.hidden = false;
shim.doc.dispatch("visibilitychange");
eq(env.timers.length, 1, "timer restarted when visible");
eq(env.fetchCalls.length, 2, "fresh payload: re-show does not refetch");
// closing the Performance view stops everything via the class MutationObserver
assert(env.observers.length === 1, "one MutationObserver installed");
eq(env.observers[0].observed[0].target, fx.pv, "observer watches the performance view");
eq(env.observers[0].observed[0].options.attributes, true, "observer options: attributes");
eq(env.observers[0].observed[0].options.attributeFilter.join(","), "class",
   "observer watches the class attribute");
fx.pv.classList.remove("open");
env.observers[0].trigger();
eq(env.timers.length, 0, "timer stopped when the view closes");
fx.pv.classList.add("open");
env.observers[0].trigger();
eq(env.timers.length, 1, "timer restarted when the view reopens");
eq(env.fetchCalls.length, 2, "still no refetch while data is fresh");
// bounded tick: once REFRESH_MS has elapsed the tick refetches
const realNow = Date.now;
let fakeNow = realNow();
Date.now = function () { return fakeNow; };
fakeNow += 16000;
env.timers[0].fn();
await drain();
eq(env.fetchCalls.length, 3, "tick after the interval refetches");
eq(env.fetchCalls[2].url, "/api/comms-tree?project_id=p1", "tick fetch URL");
env.fetchCalls[2].resolve(res(200, %(empty)s));
await drain();
Date.now = realNow;
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"empty": json.dumps(_payload([]))}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_project_switch_race_safety(self) -> None:
        p1 = _payload([_node("n1", label="P1NODE")])
        wrong = _payload([_node("n2", label="WRONGPID")], project_id="p9")
        p2 = _payload([
            _node("n3", label="P2NODE"),
            _node("n4", parent="n3", tier="pup", label="ChildOfP2"),
        ], project_id="p2")
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
eq(env.fetchCalls.length, 1, "initial fetch for p1");
assert(env.fetchCalls[0].url.indexOf("project_id=p1") !== -1, "URL names p1");
// switch projects while the first fetch is still in flight
activePid = "p2";
env.timers[0].fn();  // tick: syncProject notices the switch
await drain();
assert(env.fetchCalls[0].init.signal.aborted, "stale p1 request aborted");
eq(env.fetchCalls.length, 2, "new fetch issued for p2");
assert(env.fetchCalls[1].url.indexOf("project_id=p2") !== -1, "URL names p2");
// the late p1 response must never render
env.fetchCalls[0].resolve(res(200, %(p1)s));
await drain();
assert(textOf(fx.body).indexOf("P1NODE") === -1, "stale p1 payload not rendered");
eq(textOf(fx.stateBox), "Loading comms tree…", "still loading for p2");
// a response naming a different project is silently ignored
env.fetchCalls[1].resolve(res(200, %(wrong)s));
await drain();
assert(textOf(fx.body).indexOf("WRONGPID") === -1, "mismatched project response ignored");
eq(fx.body.hidden, true, "body stays hidden");
// the correct response renders
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
eq(env.fetchCalls.length, 3, "forced refetch");
env.fetchCalls[2].resolve(res(200, %(p2)s));
await drain();
assert(textOf(fx.body).indexOf("P2NODE") !== -1, "p2 payload rendered");
assert(textOf(fx.body).indexOf("P1NODE") === -1, "p1 payload never rendered");
eq(textOf(fx.stateBox), "", "state box cleared when ready");
eq(fx.body.hidden, false, "body visible when ready");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"p1": json.dumps(p1), "wrong": json.dumps(wrong), "p2": json.dumps(p2)}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_domcontentloaded_auto_mount(self) -> None:
        body = """
// readyState was "loading" at require time: mount waits for DOMContentLoaded
fx.lens.dispatch("click", { target: fx.bComms });
eq(fx.card.hidden, true, "lens clicks ignored before mount");
eq(env.fetchCalls.length, 0, "no fetch before mount");
shim.doc.dispatch("DOMContentLoaded");
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
eq(fx.card.hidden, false, "mounted after DOMContentLoaded");
eq(env.fetchCalls.length, 1, "fetch after mount");
env.fetchCalls[0].resolve(res(200, %(empty)s));
await drain();
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"empty": json.dumps(_payload([]))}
        result = _run_node(_dom_script(body, ready_state="loading"))
        self.assertEqual(result.get("ok"), True)

    def test_dormant_without_hooks_then_mounts(self) -> None:
        body = """
// The module was required with no window/document at all: the factory stayed
// pure and dormant, yet still exports its helpers.
eq(typeof api.buildTreeModel, "function", "pure helpers importable without a DOM");
eq(typeof api.mount, "function", "mount exported");
// window/document exist but the index.html hooks are absent: mount() is a no-op
const shim = makeShimDom();
globalThis.window = {};
globalThis.document = shim.doc;
api.mount();
eq(shim.doc._listenerCount("visibilitychange"), 0, "dormant mount registers no listener");
eq(shim.doc._byId.commsTreeCard, undefined, "no hooks were queried into existence");
// hooks appear: the next mount() wires everything for real
const fx = buildFixture(shim);
const env = installGlobals(shim);
globalThis.window._wolfedenTeamDenBridge = {
  getActiveProjectId: function () { return "p1"; },
};
api.mount();
eq(shim.doc._listenerCount("visibilitychange"), 1, "second mount wires visibility");
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
eq(fx.card.hidden, false, "mounted after hooks appeared");
eq(env.fetchCalls.length, 1, "fetch after deferred mount");
env.fetchCalls[0].resolve(res(200, %(empty)s));
await drain();
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"empty": json.dumps(_payload([]))}
        script = (
            _JS_HELPERS + "\n" + _JS_DOM + "\n"
            + "const api = require(" + json.dumps(str(MODULE_JS)) + ");\n"
            + "(async function () {\n" + body
            + "\n})().then(function () { done(); }, function (err) {"
            + " console.error(err && err.stack ? err.stack : String(err));"
            + " process.exit(1); });\n"
        )
        result = _run_node(script)
        self.assertEqual(result.get("ok"), True)

class TestCommsTreeRenderContent(unittest.TestCase):
    """Payload -> DOM rendering: tree, hostile input, closing soon, empty states."""

    def test_full_tree_render(self) -> None:
        payload = _payload(
            [
                _node("dl", tier="den_lead", label="Root Lead", status="running"),
                _node("al", parent="dl", tier="alpha", label="Alpha One", handle="rook",
                      status="running", model="claude-opus-5-5", preview="working on it"),
                _node("be", parent="al", tier="beta", label="Beta Two", status="blocked"),
                _node("pu", parent="be", tier="pup", label="Pup Three", status="done"),
                _node("wiz", parent="dl", tier="wizard", label="Odd Tier"),
                _node("at", parent="dl", tier="alpha", label="At Handle", handle="@already",
                      status="idle"),
                _node("orph", parent="ghost", tier="pup", label="Orphan Pup", status="idle"),
                _node("selfc", parent="selfc", tier="pup", label="Self Cycle", status=""),
            ],
            edges=[
                _edge("e1", "dl", "al", "delegation", active=True,
                      ts="2026-12-22T10:00:00Z", label="assign"),
                _edge("e2", "al", "dl", "callback", active=True, ts="2026-12-22T11:00:00Z"),
                _edge("e3", "be", "pu", "bridge", active=False, ts="2026-12-22T09:00:00Z"),
                _edge("e4", "al", "be", "channel", active=True,
                      ts="2026-12-22T12:00:00Z", label="ping"),
            ],
        )
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
eq(env.fetchCalls.length, 1, "fetch on lens switch");
env.fetchCalls[0].resolve(res(200, %(pay)s));
await drain();
eq(fx.body.hidden, false, "body visible when ready");
eq(fx.stateBox.hidden, true, "state box hidden when ready");
const items = fx.body.querySelectorAll("[data-comms-node]");
eq(items.length, 8, "every node renders exactly once");
const byNode = {};
items.forEach(function (li) { byNode[li.getAttribute("data-comms-node")] = li; });
const treeUl = fx.body.querySelector(".comms-tree");
assert(treeUl, "tree list rendered");
eq(treeUl.tagName, "UL", "tree is a ul");
eq(treeUl.getAttribute("role"), "tree", "role tree");
eq(treeUl.getAttribute("aria-label"), "Live agent comms tree", "tree aria-label");
eq(treeUl.children.map(function (li) {
  return li.getAttribute("data-comms-node");
}).join(","), "dl,orph,selfc", "root order: tier rank then label");
eq(byNode.dl.getAttribute("aria-level"), "1", "root level");
eq(byNode.al.getAttribute("aria-level"), "2", "child level");
eq(byNode.be.getAttribute("aria-level"), "3", "grandchild level");
eq(byNode.pu.getAttribute("aria-level"), "4", "great-grandchild level");
eq(byNode.orph.getAttribute("aria-level"), "1", "orphan is a root");
// twisty vs spacer, aria-expanded
const dlTwisty = byNode.dl.querySelector(".comms-twisty");
assert(dlTwisty, "parent has a twisty button");
eq(dlTwisty.tagName, "BUTTON", "twisty is a button");
eq(dlTwisty.textContent, "▾", "twisty open glyph");
eq(byNode.dl.getAttribute("aria-expanded"), "true", "parent expanded");
eq(byNode.pu.querySelector(".comms-twisty"), null, "leaf has no twisty");
assert(byNode.pu.querySelector(".comms-twisty-spacer"), "leaf has a spacer");
eq(byNode.pu.getAttribute("aria-expanded"), null, "leaf is not expandable");
// tier / label / handle / status / model / preview
eq(byNode.dl.querySelector(".comms-tier").textContent, "Den Lead", "den lead tier label");
assert(byNode.dl.querySelector(".comms-tier").classList.contains("comms-tier-den_lead"),
       "den lead tier class");
eq(byNode.wiz.querySelector(".comms-tier").textContent, "Agent", "unknown tier label");
assert(byNode.wiz.querySelector(".comms-tier").classList.contains("comms-tier-wizard"),
       "unknown tier class token");
eq(byNode.al.querySelector(".comms-label").textContent, "Alpha One", "label text");
eq(byNode.al.querySelector(".comms-handle").textContent, "@rook", "handle gets @");
eq(byNode.at.querySelector(".comms-handle").textContent, "@already", "handle kept verbatim");
eq(byNode.be.querySelector(".comms-status").textContent, "blocked", "status text");
assert(byNode.be.querySelector(".comms-status").classList.contains("comms-status-warn"),
       "blocked warn tone");
eq(byNode.be.querySelector(".comms-status").getAttribute("title"), "Status: blocked",
   "status title");
assert(byNode.pu.querySelector(".comms-status").classList.contains("comms-status-done"),
       "done tone");
eq(byNode.selfc.querySelector(".comms-status").textContent, "no status", "missing status chip");
assert(byNode.selfc.querySelector(".comms-status").getAttribute("title")
       .indexOf("no status") !== -1, "no-status title");
eq(byNode.al.querySelector(".comms-model").textContent, "claude-opus-5-5", "model text");
eq(byNode.al.querySelector(".comms-model").getAttribute("title"), "Model: claude-opus-5-5",
   "model title");
eq(byNode.al.querySelector(".comms-preview").textContent, "working on it", "preview text");
eq(byNode.al.querySelector(".comms-preview").getAttribute("title"), "working on it",
   "preview title");
// cycle + orphan flag chips
eq(byNode.selfc.querySelector(".comms-flag-chip").textContent, "cycle", "cycle chip");
eq(byNode.orph.querySelector(".comms-flag-chip").textContent, "parent not in view",
   "orphan chip");
// edge chips per node (scoped to each node's own meta row), in EDGE_KINDS order
function ownChips(node) {
  const m = node.querySelector(".comms-meta");
  return m ? m.querySelectorAll(".comms-edge-chip") : [];
}
const dlChips = ownChips(byNode.dl);
eq(dlChips.length, 2, "dl has delegation + callback chips");
eq(dlChips[0].textContent, "delegation ×1", "dl delegation chip text");
assert(dlChips[0].classList.contains("comms-edge-delegation"), "dl chip kind class");
assert(dlChips[0].classList.contains("comms-edge-active"), "dl chip active");
assert(dlChips[0].getAttribute("title").indexOf("1 from this agent") !== -1,
       "dl delegation outbound");
eq(dlChips[1].textContent, "callback ×1", "dl callback chip");
assert(dlChips[1].getAttribute("title").indexOf("1 to this agent") !== -1,
       "dl callback inbound");
const alChips = ownChips(byNode.al);
eq(alChips.length, 3, "al has three chips");
eq(alChips[0].textContent, "delegation ×1", "al delegation chip");
eq(alChips[1].textContent, "callback ×1", "al callback chip");
eq(alChips[2].textContent, "channel ×1", "al channel chip");
assert(alChips[0].getAttribute("title").indexOf("1 to this agent") !== -1,
       "al delegation inbound");
eq(alChips[0].getAttribute("aria-label"), alChips[0].getAttribute("title"),
   "chip aria-label mirrors title");
const beChips = ownChips(byNode.be);
eq(beChips.length, 2, "be has bridge + channel chips");
eq(beChips[0].textContent, "bridge ×1", "be bridge chip");
assert(!beChips[0].classList.contains("comms-edge-active"), "inactive bridge chip");
eq(beChips[1].textContent, "channel ×1", "be channel chip");
assert(beChips[1].classList.contains("comms-edge-active"), "active channel chip");
const puChips = ownChips(byNode.pu);
eq(puChips.length, 1, "pu has the bridge inbound chip");
assert(puChips[0].getAttribute("title").indexOf("1 to this agent") !== -1, "pu inbound");
// nodes without edges have no chips (orph never gets a meta row at all)
eq(ownChips(byNode.orph).length, 0, "orphan has no chips");
eq(byNode.orph.querySelector(".comms-meta"), null, "orphan meta row omitted");
// summary + updated meta + roving tabindex
eq(textOf(fx.summary), "8 agents in view · 4 comms edges · 6 live", "summary line");
assert(textOf(fx.upd).indexOf("Updated ") === 0, "updated clock rendered");
const treeitems = fx.body.querySelectorAll("[role='treeitem']");
const tabbable = treeitems.filter(function (li) {
  return li.getAttribute("tabindex") === "0";
});
eq(tabbable.length, 1, "exactly one roving tab stop");
eq(tabbable[0].getAttribute("data-comms-node"), "dl", "first item holds the tab stop");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"pay": json.dumps(payload)}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_hostile_payload_renders_as_text_only(self) -> None:
        h_label = '<img src=x onerror="alert(1)">'
        h_preview = '"><script>alert(2)</script>'
        h_handle = '"><b>hack</b>'
        h_status = '"><svg onload=alert(3)>'
        h_tier = '"><script>tier</script>'
        h_kind = '"><script>edge</script>'
        h_feature = "<marquee>feature</marquee>"
        payload = {
            "ok": True, "schema_version": "comms_tree.v1",
            "generated_at": "2026-12-22T12:00:00Z",
            "project_id": "p1", "project_name": "Repo A", "project_slug": "repo-a",
            "nodes": [{
                "id": "h1", "parent_id": None, "tier": h_tier, "label": h_label,
                "handle": h_handle, "status": h_status, "preview": h_preview,
            }],
            "edges": [{"id": "e1", "from": "h1", "to": "h1", "kind": h_kind,
                       "active": True, "label": "<iframe src=x>"}],
            "closing_soon": [{
                "feature_name": h_feature, "bead_id": "<a href=x>", "project_name": h_feature,
                "project_slug": "repo-a", "status": h_status, "progress_pct": 50,
                "eta_iso": None, "owner": h_handle, "recently_closed": True,
            }],
        }
        body = """
const H_LABEL = %(h_label)s;
const H_PREVIEW = %(h_preview)s;
const H_HANDLE = %(h_handle)s;
const H_STATUS = %(h_status)s;
const H_FEATURE = %(h_feature)s;
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
env.fetchCalls[0].resolve(res(200, %(pay)s));
await drain();
eq(shim.htmlWrites.length, 0, "module never assigns innerHTML");
// every element created from payload data must be a plain structural tag
const tags = [];
(function walk(n) {
  for (const c of n.children) { tags.push(c.tagName); walk(c); }
})(fx.card);
(function walk(n) {
  for (const c of n.children) { tags.push(c.tagName); walk(c); }
})(fx.closing);
const allowed = {UL: 1, LI: 1, DIV: 1, SPAN: 1, BUTTON: 1, P: 1};
for (const t of tags) {
  assert(allowed[t], "unexpected element created from payload: " + t);
}
// hostile strings stay verbatim text, never markup
eq(fx.body.querySelector(".comms-label").textContent, H_LABEL, "hostile label stays text");
eq(fx.body.querySelector(".comms-preview").textContent, H_PREVIEW, "hostile preview stays text");
eq(fx.body.querySelector(".comms-preview").getAttribute("title"), H_PREVIEW,
   "hostile preview title");
eq(fx.body.querySelector(".comms-handle").textContent, "@" + H_HANDLE,
   "hostile handle stays text");
eq(fx.body.querySelector(".comms-status").textContent, H_STATUS, "hostile status stays text");
const tierEl = fx.body.querySelector(".comms-tier");
const tokens = tierEl.className.split(" ");
eq(tokens[0], "comms-tier", "base tier class");
assert(/^comms-tier-[a-z0-9_-]+$/.test(tokens[1]), "tier class token sanitized: " + tokens[1]);
assert(tokens[1].length <= "comms-tier-".length + 24, "tier token capped at 24 chars");
// the hostile edge kind is not one of EDGE_KINDS: dropped, summary degrades cleanly
eq(textOf(fx.summary), "1 agent in view · 0 comms edges · 1 live", "hostile kind ignored");
eq(fx.body.querySelectorAll(".comms-edge-chip").length, 0, "no chips from a hostile kind");
// closing-soon row stays text-only too
eq(fx.closingBody.querySelector(".comms-closing-title").textContent, H_FEATURE,
   "hostile headline stays text");
eq(fx.closingBody.querySelector(".comms-closing-bead").textContent, "<a href=x>",
   "hostile bead id stays text");
assert(textOf(fx.closingBody).indexOf("Owner: " + H_HANDLE) !== -1, "hostile owner stays text");
eq(shim.htmlWrites.length, 0, "still no innerHTML writes");
""" % {
            "h_label": json.dumps(h_label), "h_preview": json.dumps(h_preview),
            "h_handle": json.dumps(h_handle), "h_status": json.dumps(h_status),
            "h_feature": json.dumps(h_feature), "pay": json.dumps(payload),
        }
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_closing_soon_four_rows_and_fields(self) -> None:
        pay1 = _payload([], closing=[
            {"feature_name": "Ship widget", "bead_id": "wp-1", "project_name": "Repo A",
             "project_slug": "repo-a", "status": "in_progress", "progress_pct": 42.6,
             "eta_iso": "ISO_FUT", "owner": "torin", "recently_closed": False},
            {"feature_name": "", "bead_id": "wp-2", "project_name": "",
             "project_slug": "repo-b", "status": "done", "progress_pct": None,
             "eta_iso": None, "owner": None, "recently_closed": True},
            {"feature_name": "Clamped low", "bead_id": "wp-3", "project_name": "",
             "project_slug": "", "status": "", "progress_pct": -5, "eta_iso": None,
             "owner": "   ", "recently_closed": False},
            {"feature_name": "String pct", "bead_id": "wp-5", "project_name": "Repo A",
             "status": "in_progress", "progress_pct": "42", "eta_iso": None,
             "owner": "y", "recently_closed": False},
            {"feature_name": "Should not render", "bead_id": "wp-7", "project_name": "Repo A",
             "status": "in_progress", "progress_pct": 0, "eta_iso": None,
             "owner": "w", "recently_closed": False},
        ])
        pay2 = _payload([], closing=[
            {"feature_name": "Clamped high", "bead_id": "wp-h", "project_name": "Repo A",
             "status": "open", "progress_pct": 150, "eta_iso": None, "owner": "x"},
            {"feature_name": "Overdue thing", "bead_id": "wp-o", "project_name": "Repo A",
             "status": "in_progress", "progress_pct": 10, "eta_iso": "ISO_PAST",
             "owner": "z"},
            {"feature_name": "Bad eta", "bead_id": "wp-b", "project_name": "Repo A",
             "status": "open", "progress_pct": None, "eta_iso": "not-a-date", "owner": "q"},
            None,
            {"feature_name": "Fifth dropped", "bead_id": "wp-f", "project_name": "Repo A",
             "status": "open", "progress_pct": 0, "eta_iso": None, "owner": "w"},
        ])
        # ISO placeholders are computed in-script so the relative hints are stable.
        pay1_json = json.dumps(pay1).replace("ISO_FUT", "@ISO_FUT@")
        pay2_json = json.dumps(pay2).replace("ISO_PAST", "@ISO_PAST@")
        body = """
function closingRow(n) { return fx.closingBody.children[n]; }
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
const ISO_FUT = isoFromNow(30);
const ISO_PAST = isoFromNow(-45);
const pay1 = JSON.parse(JSON.stringify(%(pay1)s)
  .split("@ISO_FUT@").join(ISO_FUT));
env.fetchCalls[0].resolve(res(200, pay1));
await drain();
eq(fx.closingBody.children.length, 4, "closing soon caps at four rows");
assert(textOf(fx.closingBody).indexOf("Should not render") === -1, "fifth row dropped");
const row1 = closingRow(0);
eq(row1.querySelector(".comms-closing-title").textContent, "Ship widget", "row 1 title");
const chip1 = row1.querySelector(".comms-status");
eq(chip1.textContent, "in progress", "status underscores become spaces");
eq(chip1.getAttribute("title"), "Bead status: in_progress", "status title keeps raw value");
assert(chip1.classList.contains("comms-status-live"), "in_progress is a live tone");
eq(row1.querySelector(".comms-closed-badge"), null, "no badge when not recently closed");
assert(textOf(row1).indexOf("Owner: torin") !== -1, "owner line");
assert(textOf(row1).indexOf("Project: Repo A") !== -1, "project line");
eq(row1.querySelector(".comms-closing-bead").textContent, "wp-1", "bead id");
eq(row1.querySelector(".comms-closing-bead").getAttribute("title"), "Bead id", "bead title");
const track1 = row1.querySelector(".comms-progress-track");
eq(track1.getAttribute("role"), "progressbar", "progress role");
eq(track1.getAttribute("aria-valuenow"), "43", "42.6 rounds to 43");
eq(track1.getAttribute("aria-valuemin"), "0", "aria-valuemin");
eq(track1.getAttribute("aria-valuemax"), "100", "aria-valuemax");
eq(track1.getAttribute("aria-label"), "Child Beads closed", "progress aria-label");
eq(track1.querySelector(".comms-progress-fill").style.width, "43%%", "fill width");
eq(row1.querySelector(".comms-progress-label").textContent, "43%% of child Beads closed",
   "progress label");
const eta1 = row1.querySelector(".comms-closing-eta");
assert(eta1, "eta row rendered");
assert(eta1.textContent.indexOf("Lands ~ ") === 0, "eta prefix 'Lands ~ '");
assert(eta1.textContent.indexOf("(in ~30 min)") !== -1, "eta relative hint");
eq(eta1.getAttribute("data-eta"), null, "future eta is not flagged overdue");
const row2 = closingRow(1);
eq(row2.querySelector(".comms-closing-title").textContent, "Untitled work item",
   "blank name headline");
eq(row2.querySelector(".comms-status").textContent, "done", "done chip text");
assert(row2.querySelector(".comms-status").classList.contains("comms-status-done"),
       "done tone");
eq(row2.querySelector(".comms-closed-badge").textContent, "Closed recently", "badge text");
eq(row2.querySelector(".comms-closed-badge").getAttribute("title"),
   "Closed within the last 48 hours.", "badge title");
eq(row2.querySelector(".comms-closing-owner-unassigned").textContent, "Unassigned",
   "null owner");
assert(textOf(row2).indexOf("Project: repo-b") !== -1, "project falls back to slug");
eq(row2.querySelector(".comms-progress-track"), null, "null pct renders no track");
eq(row2.querySelector(".comms-progress-label").textContent, "Leaf work — no child progress",
   "leaf label");
eq(row2.querySelector(".comms-closing-eta"), null, "null eta renders no eta row");
const row3 = closingRow(2);
eq(row3.querySelector(".comms-progress-track").getAttribute("aria-valuenow"), "0",
   "negative pct clamps to 0");
eq(row3.querySelector(".comms-progress-fill").style.width, "0%%", "clamped fill width");
eq(row3.querySelector(".comms-closing-owner-unassigned").textContent, "Unassigned",
   "blank owner");
eq(row3.querySelector(".comms-status"), null, "blank status renders no chip");
assert(textOf(row3).indexOf("Project:") === -1, "no project line when name+slug blank");
const row4 = closingRow(3);
eq(row4.querySelector(".comms-progress-track").getAttribute("aria-valuenow"), "42",
   "string pct parses");
// second render: clamping high, overdue eta, garbage eta, junk item skipped
const pay2 = JSON.parse(JSON.stringify(%(pay2)s)
  .split("@ISO_PAST@").join(ISO_PAST));
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
eq(env.fetchCalls.length, 2, "refresh refetches");
env.fetchCalls[1].resolve(res(200, pay2));
await drain();
eq(fx.closingBody.children.length, 3, "junk item skipped, cap holds");
assert(textOf(fx.closingBody).indexOf("Fifth dropped") === -1, "rows beyond four dropped");
const hRow = closingRow(0);
eq(hRow.querySelector(".comms-progress-track").getAttribute("aria-valuenow"), "100",
   "150 clamps to 100");
eq(hRow.querySelector(".comms-progress-label").textContent, "100%% of child Beads closed",
   "100 label");
const oRow = closingRow(1);
const oEta = oRow.querySelector(".comms-closing-eta");
eq(oEta.getAttribute("data-eta"), "overdue", "overdue flagged");
assert(oEta.textContent.indexOf("(was due ~45 min ago)") !== -1, "overdue hint");
assert(oEta.textContent.indexOf("Lands ~ ") === 0, "overdue eta keeps the prefix");
eq(closingRow(2).querySelector(".comms-closing-eta"), null, "garbage eta renders no row");
assert(textOf(oRow).indexOf("Owner: z") !== -1, "overdue row owner");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"pay1": pay1_json, "pay2": pay2_json}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_empty_loading_error_and_junk_states(self) -> None:
        empty_p1 = _payload([])
        empty_p2 = _payload([], project_id="p2")
        no_key = _payload([], project_id="p2", drop=["closing_soon"])
        junk = _payload([None, 42, {"id": ""}], project_id="p2")
        body = """
// no bridge at all: the comms lens shows the no-project state, zero fetches
fx.lens.dispatch("click", { target: fx.bComms });
eq(env.fetchCalls.length, 0, "no fetch without a bridge");
eq(fx.stateBox.hidden, false, "state box visible");
eq(fx.stateBox.getAttribute("data-comms-state"), "info", "info kind");
eq(textOf(fx.stateBox), "Select a project to view its live comms tree.", "no-project message");
eq(textOf(fx.closingBody), "Select a project to see closing-soon work.",
   "closing no-project message");
eq(fx.body.hidden, true, "tree body hidden");
eq(textOf(fx.summary), "", "summary empty");
eq(env.timers.length, 1, "timer still runs while visible");
// a throwing bridge behaves like an unreachable one
globalThis.window._wolfedenTeamDenBridge = {
  getActiveProjectId: function () { throw new Error("bridge down"); },
};
env.timers[0].fn();
await drain();
eq(env.fetchCalls.length, 0, "throwing bridge fetches nothing");
eq(textOf(fx.stateBox), "Select a project to view its live comms tree.",
   "throwing bridge: no-project");
// a working bridge pointing at a project starts the loading phase
let activePid = "p1";
globalThis.window._wolfedenTeamDenBridge = {
  getActiveProjectId: function () { return activePid; },
};
env.timers[0].fn();
await drain();
eq(env.fetchCalls.length, 1, "tick resolved the project and fetched");
eq(fx.stateBox.getAttribute("data-comms-state"), "info", "loading is info");
eq(textOf(fx.stateBox), "Loading comms tree…", "loading message");
eq(textOf(fx.upd), "Loading…", "loading meta");
eq(fx.body.hidden, true, "body hidden while loading");
eq(textOf(fx.closingBody), "Waiting for the comms tree…", "closing waiting message");
// empty nodes -> the empty-tree message, empty summary
env.fetchCalls[0].resolve(res(200, %(emptyP1)s));
await drain();
assert(textOf(fx.body).indexOf(
  "No agent sessions in this project yet. Spawn one and it appears here.") !== -1,
  "empty tree message");
eq(textOf(fx.summary), "", "summary empty for zero nodes");
eq(textOf(fx.closingBody),
   "Nothing closing soon — no active or just-closed Beads in this project.",
   "empty closing message");
eq(fx.stateBox.hidden, true, "state hidden when ready");
eq(fx.body.hidden, false, "body visible when ready");
// switching project clears the payload back to loading
activePid = "p2";
env.timers[0].fn();
await drain();
eq(env.fetchCalls.length, 2, "project switch refetches");
eq(textOf(fx.stateBox), "Loading comms tree…", "loading again");
eq(fx.body.hidden, true, "body hidden again");
env.fetchCalls[1].resolve(res(200, %(emptyP2)s));
await drain();
assert(textOf(fx.body).indexOf("No agent sessions") !== -1, "p2 empty rendered");
// a payload without the closing_soon key degrades to the empty message
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[2].resolve(res(200, %(noKey)s));
await drain();
eq(textOf(fx.closingBody),
   "Nothing closing soon — no active or just-closed Beads in this project.",
   "missing key -> empty message");
// junk node entries still produce the empty-tree path
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[3].resolve(res(200, %(junk)s));
await drain();
assert(textOf(fx.body).indexOf("No agent sessions") !== -1, "junk nodes -> empty tree");
eq(textOf(fx.summary), "", "summary stays empty");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {
            "emptyP1": json.dumps(empty_p1), "emptyP2": json.dumps(empty_p2),
            "noKey": json.dumps(no_key), "junk": json.dumps(junk),
        }
        result = _run_node(_dom_script(body, bridge="absent"))
        self.assertEqual(result.get("ok"), True)

class TestCommsTreeFetchStates(unittest.TestCase):
    """Every fetch failure mode renders a state + retry; stale data survives."""

    def test_error_states_retry_and_dedupe(self) -> None:
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
// 401 -> sign-in message + retry
env.fetchCalls[0].resolve(res(401, { error: "nope" }));
await drain();
eq(fx.stateBox.getAttribute("data-comms-state"), "error", "error kind");
assert(textOf(fx.stateBox).indexOf(
  "Sign-in required — reload WolfeDen to refresh your session.") !== -1, "401 message");
eq(textOf(fx.closingBody),
  "Sign-in required — reload WolfeDen to refresh your session.", "closing shows the error");
eq(textOf(fx.upd), "", "meta cleared on error without payload");
eq(fx.body.hidden, true, "body stays hidden on error");
const retry = fx.stateBox.querySelector(".comms-retry-btn");
assert(retry, "retry button offered");
eq(retry.textContent, "Retry", "retry label");
// retry -> 404
retry.dispatch("click", { target: retry });
await drain();
eq(env.fetchCalls.length, 2, "retry refetches");
env.fetchCalls[1].resolve(res(404, { error: "gone" }));
await drain();
assert(textOf(fx.stateBox).indexOf(
  "Project not found — select a different project.") !== -1, "404 message");
// server error text wins over the generic HTTP fallback
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[2].resolve(res(500, { error: "kaboom" }));
await drain();
assert(textOf(fx.stateBox).indexOf("kaboom") !== -1, "server error text");
// no body -> HTTP fallback
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[3].resolve(res(500));
await drain();
assert(textOf(fx.stateBox).indexOf("HTTP 500") !== -1, "HTTP fallback");
// ok status but malformed payload
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[4].resolve(res(200, "{oops"));
await drain();
assert(textOf(fx.stateBox).indexOf("Invalid JSON response from server.") !== -1,
  "invalid JSON message");
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[5].resolve(res(200, ""));
await drain();
assert(textOf(fx.stateBox).indexOf("Empty response from server.") !== -1, "empty message");
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[6].resolve(res(200, { ok: false, schema_version: "comms_tree.v1" }));
await drain();
assert(textOf(fx.stateBox).indexOf("Unexpected response from /api/comms-tree.") !== -1,
  "bad envelope message");
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[7].resolve(res(200, { ok: true, schema_version: "v0" }));
await drain();
assert(textOf(fx.stateBox).indexOf("Unexpected response from /api/comms-tree.") !== -1,
  "wrong schema message");
// transport failure
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[8].reject(new Error("boom"));
await drain();
assert(textOf(fx.stateBox).indexOf("boom") !== -1, "network message");
eq(fx.stateBox.getAttribute("data-comms-state"), "error", "still error kind");
// fetch entirely missing -> the default network message
const savedFetch = globalThis.fetch;
globalThis.fetch = undefined;
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
assert(textOf(fx.stateBox).indexOf(
  "Network error — unable to reach WolfeDen server.") !== -1, "missing fetch default");
globalThis.fetch = savedFetch;
// in-flight dedupe: a second click while a request is pending changes nothing
const before = env.fetchCalls.length;
eq(before, 9, "nine fetches recorded");
fx.refresh.dispatch("click", { target: fx.refresh });
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
eq(env.fetchCalls.length, before + 1, "duplicate fetch suppressed");
env.fetchCalls[before].resolve(res(200, %(empty)s));
await drain();
eq(fx.stateBox.hidden, true, "recovered to ready");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"empty": json.dumps(_payload([]))}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_stale_payload_survives_and_recovers(self) -> None:
        keep = _payload(
            [_node("k", label="KeepMe")],
            closing=[{"feature_name": "Keep closing", "bead_id": "wp-k",
                      "project_name": "Repo A", "status": "in_progress",
                      "progress_pct": None, "eta_iso": None, "owner": "o"}],
        )
        keep2 = _payload(
            [_node("n", label="NewData")],
            closing=[{"feature_name": "New closing", "bead_id": "wp-n",
                      "project_name": "Repo A", "status": "open", "progress_pct": None}],
        )
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
env.fetchCalls[0].resolve(res(200, %(keep)s));
await drain();
assert(textOf(fx.body).indexOf("KeepMe") !== -1, "payload rendered");
eq(fx.stateBox.hidden, true, "no state box when ready");
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[1].reject(new Error("net down"));
await drain();
eq(fx.stateBox.getAttribute("data-comms-state"), "error", "error kind");
const st = textOf(fx.stateBox);
assert(st.indexOf("net down") !== -1, "error message");
assert(st.indexOf("Showing the last good data.") !== -1, "stale hint");
assert(textOf(fx.body).indexOf("KeepMe") !== -1, "stale tree still rendered");
eq(fx.body.hidden, false, "body stays visible with stale data");
assert(textOf(fx.closingBody).indexOf("Keep closing") !== -1, "stale closing still rendered");
eq(textOf(fx.upd), "Stale — refresh failed", "stale meta line");
assert(textOf(fx.stateBox).indexOf("Retry") !== -1, "retry offered");
// recovery
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
env.fetchCalls[2].resolve(res(200, %(keep2)s));
await drain();
eq(fx.stateBox.hidden, true, "state box cleared after recovery");
assert(textOf(fx.body).indexOf("NewData") !== -1, "fresh payload rendered");
assert(textOf(fx.body).indexOf("KeepMe") === -1, "stale payload replaced");
assert(textOf(fx.closingBody).indexOf("New closing") !== -1, "fresh closing rendered");
assert(textOf(fx.upd).indexOf("Updated ") === 0, "meta updated");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"keep": json.dumps(keep), "keep2": json.dumps(keep2)}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)


class TestCommsTreeKeyboardAndInteraction(unittest.TestCase):
    """Roving-tabindex keyboard matrix and click/focus behaviour across renders."""

    PAYLOAD = _payload([
        _node("r", tier="den_lead", label="Root"),
        _node("a", parent="r", tier="alpha", label="A"),
        _node("c", parent="a", tier="pup", label="C"),
        _node("b", parent="r", tier="beta", label="B"),
    ])

    def test_keyboard_navigation_matrix(self) -> None:
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
env.fetchCalls[0].resolve(res(200, %(pay)s));
await drain();
function li(id) { return fx.body.querySelector('[data-comms-node="' + id + '"]'); }
function key(target, k) { return fx.body.dispatch("keydown", { target: target, key: k }); }
const items = fx.body.querySelectorAll("[role='treeitem']");
eq(items.length, 4, "four treeitems");
eq(items.map(function (x) { return x.getAttribute("data-comms-node"); }).join(","),
   "r,a,c,b", "document order");
// roving tabindex starts on the first item
eq(li("r").getAttribute("tabindex"), "0", "first item tab stop");
eq(li("a").getAttribute("tabindex"), "-1", "others -1");
// ArrowRight on an expanded parent moves to its first child
let ev = key(li("r"), "ArrowRight");
eq(ev._defaultPrevented, true, "ArrowRight prevented");
assert(ev._stopped, "ArrowRight stopped");
eq(shim.doc.activeElement, li("a"), "focus moved to a");
eq(li("a").getAttribute("tabindex"), "0", "roving followed");
eq(li("r").getAttribute("tabindex"), "-1", "old stop released");
// Down/Up walk visible items
key(li("a"), "ArrowDown");
eq(shim.doc.activeElement, li("c"), "down to c");
key(li("c"), "ArrowDown");
eq(shim.doc.activeElement, li("b"), "down to b");
key(li("b"), "ArrowUp");
eq(shim.doc.activeElement, li("c"), "up to c");
// ArrowLeft on a leaf moves to the parent
key(li("c"), "ArrowLeft");
eq(shim.doc.activeElement, li("a"), "left to parent a");
// ArrowLeft on an expanded parent collapses it
ev = key(li("a"), "ArrowLeft");
eq(ev._defaultPrevented, true, "collapse prevented");
assert(li("a").classList.contains("comms-collapsed"), "a collapsed");
eq(li("a").getAttribute("aria-expanded"), "false", "aria-expanded false");
eq(li("a").querySelector(".comms-twisty").textContent, "▸", "collapsed glyph");
// collapsed children leave the roving order
key(li("a"), "ArrowDown");
eq(shim.doc.activeElement, li("b"), "down skips hidden c");
key(li("b"), "ArrowUp");
eq(shim.doc.activeElement, li("a"), "up to a");
// ArrowRight on a collapsed parent re-expands; a second press descends
key(li("a"), "ArrowRight");
assert(!li("a").classList.contains("comms-collapsed"), "a expanded");
eq(li("a").getAttribute("aria-expanded"), "true", "aria-expanded true");
eq(li("a").querySelector(".comms-twisty").textContent, "▾", "open glyph");
key(li("a"), "ArrowRight");
eq(shim.doc.activeElement, li("c"), "descend to c");
// Home / End
key(li("c"), "Home");
eq(shim.doc.activeElement, li("r"), "Home to first");
key(li("r"), "End");
eq(shim.doc.activeElement, li("b"), "End to last visible");
// ArrowLeft collapses the focused parent
key(li("r"), "ArrowLeft");
assert(li("r").classList.contains("comms-collapsed"), "r collapsed");
// At the edge, ArrowDown is unhandled: no preventDefault, no focus move
const beforeEdge = shim.doc.activeElement;
ev = key(li("r"), "ArrowDown");
eq(ev._defaultPrevented, false, "edge ArrowDown unhandled");
eq(shim.doc.activeElement, beforeEdge, "edge ArrowDown does not move focus");
// Enter / Space / Spacebar toggle a branch
key(li("r"), "Enter");
assert(!li("r").classList.contains("comms-collapsed"), "Enter expands r");
key(li("r"), " ");
assert(li("r").classList.contains("comms-collapsed"), "Space collapses r");
key(li("r"), "Spacebar");
assert(!li("r").classList.contains("comms-collapsed"), "Spacebar expands r");
// Enter on a leaf is unhandled
ev = key(li("c"), "Enter");
eq(ev._defaultPrevented, false, "leaf Enter unhandled");
// A keydown targeted at a descendant still resolves its treeitem
const labelSpan = li("r").querySelector(".comms-label");
key(labelSpan, "ArrowRight");
eq(shim.doc.activeElement, li("a"), "descendant keydown navigates");
// Unknown keys are unhandled
ev = key(li("r"), "ArrowUp");
eq(ev._defaultPrevented, false, "ArrowUp at top unhandled");
ev = key(li("a"), "x");
eq(ev._defaultPrevented, false, "unknown key unhandled");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"pay": json.dumps(self.PAYLOAD)}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)

    def test_click_collapse_and_focus_persistence(self) -> None:
        body = """
fx.lens.dispatch("click", { target: fx.bComms });
await drain();
env.fetchCalls[0].resolve(res(200, %(pay)s));
await drain();
function li(id) { return fx.body.querySelector('[data-comms-node="' + id + '"]'); }
function clickOn(target) { return fx.body.dispatch("click", { target: target }); }
// parent row click collapses the branch
let ev = clickOn(li("a").querySelector(".comms-row"));
eq(ev._defaultPrevented, true, "row click prevented");
assert(li("a").classList.contains("comms-collapsed"), "row click collapses a");
eq(li("a").getAttribute("aria-expanded"), "false", "aria-expanded false");
eq(li("a").querySelector(".comms-twisty").textContent, "▸", "collapsed glyph");
// twisty click toggles back
clickOn(li("a").querySelector(".comms-twisty"));
assert(!li("a").classList.contains("comms-collapsed"), "twisty click expands");
eq(li("a").querySelector(".comms-twisty").textContent, "▾", "open glyph");
// leaf click moves focus and the roving tabindex
clickOn(li("c").querySelector(".comms-label"));
eq(shim.doc.activeElement, li("c"), "leaf click focuses the item");
eq(li("c").getAttribute("tabindex"), "0", "clicked leaf is the tab stop");
eq(li("r").getAttribute("tabindex"), "-1", "previous stop released");
// a click outside any treeitem changes nothing
clickOn(fx.summary);
eq(shim.doc.activeElement, li("c"), "outside click ignored");
// collapse + focus survive a forced re-render (a is the parent with children)
clickOn(li("a").querySelector(".comms-row"));
assert(li("a").classList.contains("comms-collapsed"), "a collapsed before re-render");
fx.body.dispatch("keydown", { target: li("r"), key: "ArrowRight" });
eq(shim.doc.activeElement, li("a"), "a focused via keyboard");
const staleFocus = shim.doc.activeElement;
fx.refresh.dispatch("click", { target: fx.refresh });
await drain();
eq(env.fetchCalls.length, 2, "refresh refetches");
env.fetchCalls[1].resolve(res(200, %(pay)s));
await drain();
assert(li("a").classList.contains("comms-collapsed"), "collapse state survives re-render");
eq(li("a").getAttribute("aria-expanded"), "false", "aria-expanded persisted");
eq(li("a").querySelector(".comms-twisty").textContent, "▸", "glyph persisted");
assert(shim.doc.activeElement !== staleFocus, "focused element was replaced");
eq(shim.doc.activeElement.getAttribute("data-comms-node"), "a", "focus restored to node a");
eq(shim.doc.activeElement.getAttribute("tabindex"), "0", "restored item is the tab stop");
eq(shim.htmlWrites.length, 0, "no innerHTML writes");
""" % {"pay": json.dumps(self.PAYLOAD)}
        result = _run_node(_dom_script(body))
        self.assertEqual(result.get("ok"), True)


if __name__ == "__main__":
    unittest.main()
