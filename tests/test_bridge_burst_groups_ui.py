"""Hermetic tests for Bridge burst grouping (wp-06a.28).

Covers four layers, all hermetic:

1. Static contract — ``index.html`` carries only the thin ``<link>``/
   ``<script>`` boot tags (Monolith Freeze §22) and no ``bbg-`` inline CSS;
   the stylesheet uses theme tokens only (zero hex/rgba literals, so
   dark/light parity holds by construction) with tablet/phone/touch/
   reduced-motion blocks; the JS passes ``node --check``, is UMD-exported,
   renders no dates/timezones and contains no raw-HTML assembly at all
   (every dynamic value is a ``textContent`` assignment on a
   ``createElement`` node — zero XSS by construction).
2. Behaviour — the module runs under Node against the hand-rolled fake DOM +
   fake fetch (repo convention per tests/test_action_card_queue.py, no
   jsdom): consecutive same-sender thread/Bridge runs collapse into one
   burst card ("Name · N updates" + latest preview), single messages stay
   byte-identical, run breakers split bursts, sender identity follows the
   @handle (stale display names group together and get roster-corrected),
   the header is a keyboard-accessible ``<button>`` with aria-expanded /
   aria-controls, expanded state survives re-passes, passes are
   signature-idempotent, roster failures degrade gracefully, hostile
   strings stay text, and a full re-render regroups correctly.
3. HTTP contract — ``GET /api/alphas`` (the live display-name source the
   module resolves burst header names against) round-trips through a real
   ``WolfeDenServer`` in the sandbox, seeded hermetically.
4. Monolith Freeze — ``scripts/check-monolith-freeze.py --strict`` passes on
   the live worktree diff.

Sandbox rule: ``install_test_sandbox()`` runs before any backend import.
"""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover - only when run as a bare script
    sys.path.insert(0, str(ROOT))
    from tests import _isolation

install_test_sandbox = _isolation.install_test_sandbox
install_test_sandbox()

import server as _server  # noqa: E402

JS_MODULE = ROOT / "packages" / "wolfeden" / "js" / "bridge-burst-groups.js"
CSS_FILE = ROOT / "packages" / "wolfeden" / "css" / "bridge-burst-groups.css"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")

BBG_CLASSES = (
    "bbg-burst",
    "bbg-burst-header",
    "bbg-burst-items",
    "bbg-burst-avatar",
    "bbg-burst-name",
    "bbg-burst-meta",
    "bbg-burst-preview",
    "bbg-burst-chevron",
    "is-open",
)


def _python_executable() -> str:
    """Prefer sys.executable; fall back to PATH resolution (Gate0-safe)."""
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return found
    return sys.executable


def _read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


# --- 1. Static contract -------------------------------------------------------


class TestStaticContract(unittest.TestCase):
    def test_files_exist(self) -> None:
        self.assertTrue(JS_MODULE.is_file(), f"missing {JS_MODULE}")
        self.assertTrue(CSS_FILE.is_file(), f"missing {CSS_FILE}")

    def test_files_use_lf_and_no_bom(self) -> None:
        for path in (JS_MODULE, CSS_FILE):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has a BOM")
            self.assertNotIn(b"\r", raw, f"{path.name} must use LF endings")

    def test_index_html_has_thin_boot_tags_only(self) -> None:
        src = _read_text(INDEX_HTML)
        self.assertIn('<link rel="stylesheet" href="/css/bridge-burst-groups.css">', src)
        self.assertEqual(
            src.count('<script src="/js/bridge-burst-groups.js"></script>'), 1
        )
        # The host containers the module decorates are untouched.
        self.assertIn('id="threadInner"', src)
        self.assertIn('id="bridgeSubPane"', src)
        # No burst CSS/JS leaked inline into the frozen monolith.
        self.assertNotIn("bbg-", src)
        # The script must load after #threadInner exists in the document and
        # the stylesheet must precede <body> so first paint is styled.
        self.assertLess(src.index('id="threadInner"'), src.index('<script src="/js/bridge-burst-groups.js">'))
        self.assertLess(
            src.index('<link rel="stylesheet" href="/css/bridge-burst-groups.css">'),
            src.index("<body"),
        )

    def test_css_uses_theme_tokens_only(self) -> None:
        css = _read_text(CSS_FILE)
        hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
        self.assertIsNone(hex_re.search(css), "CSS must not contain hex color literals")
        self.assertNotIn("rgba(", css, "CSS must not contain rgba() literals")
        self.assertNotIn("hsl(", css, "CSS must not contain hsl() literals")
        for token in (
            "--surface", "--surface-2", "--border", "--border-strong",
            "--text", "--muted", "--dim",
        ):
            self.assertIn(f"var({token})", css, f"CSS never uses token {token}")

    def test_css_is_responsive_and_accessibility_safe(self) -> None:
        css = _read_text(CSS_FILE)
        self.assertIn("@media (max-width: 820px)", css)   # iPad
        self.assertIn("@media (max-width: 480px)", css)   # phone
        self.assertIn("@media (pointer: coarse)", css)    # touch tap targets
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn(":focus-visible", css)              # keyboard focus ring

    def test_css_and_js_share_the_class_contract(self) -> None:
        css = _read_text(CSS_FILE)
        js = _read_text(JS_MODULE)
        for cls in BBG_CLASSES:
            self.assertIn("." + cls, css, f"CSS never styles .{cls}")
            self.assertIn(cls, js, f"JS never references {cls}")

    def test_js_passes_node_check(self) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        proc = subprocess.run(
            [NODE, "--check", str(JS_MODULE)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_js_is_umd_exported_and_safe(self) -> None:
        js = _read_text(JS_MODULE)
        self.assertIn("module.exports", js)
        self.assertIn("WolfeDenBridgeBurstGroups", js)
        # Zero raw-HTML assembly: XSS is impossible by construction.
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertNotIn("document.write", js)
        self.assertNotIn("eval(", js)
        self.assertNotIn("new Function(", js)
        # No date/time rendering at all (host cards keep their timestamps).
        self.assertNotIn("Intl", js)
        self.assertNotIn("Date(", js)
        self.assertNotIn("getTimezoneOffset", js)
        self.assertNotIn('"UTC"', js)
        # Browser auto-boot is guarded so Node requires stay dormant.
        self.assertIn('typeof root.document !== "undefined"', js)

    def test_js_has_no_host_global_writes(self) -> None:
        js = _read_text(JS_MODULE)
        # The module only ever publishes its own API surface.
        self.assertNotIn("window.state", js)
        self.assertNotIn("root.state", js)
        self.assertIn("root.WolfeDenBridgeBurstGroups = api", js)


# --- 2. Node behaviour (fake DOM + fake fetch, repo convention) ----------------

_NODE_PRELUDE = r"""
/* Fake-DOM + fake-fetch harness for packages/wolfeden/js/bridge-burst-groups.js.
 * Repo convention (tests/test_action_card_queue.py): hand-rolled shims, no
 * jsdom. The module is required once per script with no global document, so
 * its browser auto-init stays dormant; scenarios call init({doc, fetchImpl}).
 * textContent is fidelity-complete: a getter concatenates children (like the
 * real DOM) unless the element owns its text; the setter replaces children. */
const assert = require("assert");
const MOD_PATH = __MOD_PATH__;

globalThis.MutationObserver = function FakeMutationObserver(cb) {
  this._cb = cb;
  globalThis.__moInstances = globalThis.__moInstances || [];
  globalThis.__moInstances.push(this);
  this.observe = function (target, opts) {
    globalThis.__observed = { target: target, opts: opts };
  };
  this.disconnect = function () { globalThis.__disconnected = true; };
};

const mod = require(MOD_PATH);

function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

let callLog = [];

function matchSel(el, sel) {
  sel = String(sel || "").trim();
  if (!sel) return false;
  if (sel.charAt(0) === ".") {
    return String(el.className || "").split(/\s+/).indexOf(sel.slice(1)) !== -1;
  }
  if (sel.charAt(0) === "[") {
    const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    if (!m) return false;
    const v = el.getAttribute(m[1]);
    if (v === null || v === undefined) return false;
    return m[2] === undefined ? true : v === m[2];
  }
  return el.tagName === sel.toUpperCase();
}

function queryAll(rootEl, sel) {
  const out = [];
  (function walk(n) {
    n.children.forEach(function (c) {
      if (matchSel(c, sel)) out.push(c);
      walk(c);
    });
  })(rootEl);
  return out;
}

function makeEl(tag) {
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: "",
    className: "",
    type: "",
    children: [],
    parentNode: null,
    attributes: {},
    style: {},
    listeners: {},
    _text: undefined,
    _innerHTML: "",
    _removed: false
  };
  Object.defineProperty(el, "textContent", {
    configurable: true,
    get: function () {
      if (el._text !== undefined && el._text !== null) return el._text;
      return el.children.map(function (c) { return c.textContent; }).join("");
    },
    set: function (v) { el._text = String(v); el.children.length = 0; }
  });
  Object.defineProperty(el, "innerHTML", {
    configurable: true,
    get: function () { return el._innerHTML; },
    set: function (v) { el._innerHTML = String(v); el.children.length = 0; }
  });
  Object.defineProperty(el, "firstChild", {
    configurable: true,
    get: function () { return el.children.length ? el.children[0] : null; }
  });
  el.classList = {
    add: function (c) {
      const parts = String(el.className || "").split(/\s+/).filter(Boolean);
      if (parts.indexOf(c) === -1) parts.push(c);
      el.className = parts.join(" ");
    },
    remove: function (c) {
      el.className = String(el.className || "").split(/\s+/).filter(function (p) { return p && p !== c; }).join(" ");
    },
    contains: function (c) {
      return String(el.className || "").split(/\s+/).indexOf(c) !== -1;
    },
    toggle: function (c, force) {
      const has = el.classList.contains(c);
      const want = force === undefined ? !has : Boolean(force);
      if (want) el.classList.add(c); else el.classList.remove(c);
      return want;
    }
  };
  el.getAttribute = function (n) {
    return Object.prototype.hasOwnProperty.call(el.attributes, n) ? el.attributes[n] : null;
  };
  el.setAttribute = function (n, v) {
    el.attributes[n] = String(v);
    if (n === "id") el.id = String(v);
  };
  el.appendChild = function (c) {
    if (c.parentNode && c.parentNode !== el) {
      const oi = c.parentNode.children.indexOf(c);
      if (oi >= 0) c.parentNode.children.splice(oi, 1);
    }
    c.parentNode = el;
    el.children.push(c);
    return c;
  };
  el.insertBefore = function (c, ref) {
    if (c.parentNode && c.parentNode !== el) {
      const oi = c.parentNode.children.indexOf(c);
      if (oi >= 0) c.parentNode.children.splice(oi, 1);
    }
    c.parentNode = el;
    const i = ref ? el.children.indexOf(ref) : -1;
    if (i >= 0) el.children.splice(i, 0, c);
    else el.children.push(c);
    return c;
  };
  el.removeChild = function (c) {
    const i = el.children.indexOf(c);
    if (i >= 0) el.children.splice(i, 1);
    c.parentNode = null;
    return c;
  };
  el.remove = function () {
    el._removed = true;
    if (el.parentNode) el.parentNode.removeChild(el);
  };
  el.focus = function () {};
  el.addEventListener = function (t, f) {
    (el.listeners[t] = el.listeners[t] || []).push(f);
  };
  el.contains = function (n) {
    if (n === el) return true;
    for (const c of el.children) { if (c.contains && c.contains(n)) return true; }
    return false;
  };
  el.matches = function (sel) { return matchSel(el, sel); };
  el.closest = function (sel) {
    let cur = el;
    while (cur) {
      if (matchSel(cur, sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  };
  el.querySelector = function (sel) { const r = queryAll(el, sel); return r.length ? r[0] : null; };
  el.querySelectorAll = function (sel) { return queryAll(el, sel); };
  return el;
}

function fire(el, type, ev) {
  const ls = (el.listeners && el.listeners[type]) || [];
  for (const f of ls.slice()) f(ev || { target: el });
}

function makeWorld() {
  const registry = {};
  const doc = {
    readyState: "complete",
    body: makeEl("body"),
    createElement: function (tag) { return makeEl(tag); },
    getElementById: function (id) { return registry[id] || null; },
    addEventListener: function () {}
  };
  const threadInner = makeEl("div");
  threadInner.id = "threadInner";
  threadInner.className = "thread-inner";
  registry["threadInner"] = threadInner;
  doc.body.appendChild(threadInner);
  const bridgeSubPane = makeEl("div");
  bridgeSubPane.id = "bridgeSubPane";
  registry["bridgeSubPane"] = bridgeSubPane;
  doc.body.appendChild(bridgeSubPane);
  return { doc: doc, registry: registry, threadInner: threadInner, bridgeSubPane: bridgeSubPane };
}

/* One thread agent message exactly as appendItem renders it:
 * .msg-agent[data-agent-message=1][data-sender-kind] > .msg-role(avatar,
 * .msg-sender-name, .msg-agent-meta, .ts) + content div. */
function addThreadMsg(world, opts) {
  opts = opts || {};
  const doc = world.doc;
  const kind = opts.kind || "bridge_reply";
  const div = makeEl("div");
  div.className = "msg-agent kind-" + kind;
  div.setAttribute("data-msg-index", String(opts.index || 0));
  div.setAttribute("data-agent-message", "1");
  div.setAttribute("data-sender-kind", kind);
  const role = makeEl("div");
  role.className = "msg-role";
  const left = makeEl("span");
  left.className = "msg-role-left";
  const avatar = makeEl("span");
  avatar.className = "msg-agent-avatar";
  avatar.textContent = String(opts.name || "A").charAt(0);
  const nameEl = makeEl("span");
  nameEl.className = "msg-sender-name";
  nameEl.textContent = opts.name !== undefined ? opts.name : "Agent";
  const meta = makeEl("span");
  meta.className = "msg-agent-meta";
  meta.textContent = opts.meta === undefined ? "@rook · Wolfepack · Bridge" : opts.meta;
  left.appendChild(avatar);
  left.appendChild(nameEl);
  left.appendChild(meta);
  role.appendChild(left);
  const right = makeEl("span");
  right.className = "msg-role-right";
  const ts = makeEl("span");
  ts.className = "ts";
  ts.textContent = opts.ts || "2m ago";
  role.appendChild(right);
  div.appendChild(role);
  const content = makeEl("div");
  content.className = "md";
  content.textContent = opts.text || "";
  div.appendChild(content);
  world.threadInner.appendChild(div);
  div.__nameEl = nameEl;
  return div;
}

/* One bridge inbox card exactly as bridgeInboxCardHtml renders it:
 * .bridge-msg-card[data-bridge-msg-id] > mode pill row + From/To row
 * (@handle + optional [data-jump-thread]) + bold subject + body. */
function addBridgeCard(world, holder, opts) {
  opts = opts || {};
  const card = makeEl("div");
  card.className = "bridge-msg-card";
  card.setAttribute("data-bridge-msg-id", opts.id || "m1");
  const metaRow = makeEl("div");
  const pill = makeEl("span");
  pill.className = "bridge-mode-pill inbox";
  pill.textContent = opts.mode || "inbox";
  metaRow.appendChild(pill);
  card.appendChild(metaRow);
  const fromToRow = makeEl("div");
  const span1 = makeEl("span");
  span1.textContent = "From " + (opts.fromName || "?") + " (@" + (opts.handle || "?") + ") → To "
    + (opts.toName || "?") + " (@" + (opts.toHandle || "neon") + ")";
  fromToRow.appendChild(span1);
  if (opts.jump !== false) {
    const jump = makeEl("button");
    jump.setAttribute("data-jump-thread", "th-" + (opts.handle || "x"));
    fromToRow.appendChild(jump);
  }
  card.appendChild(fromToRow);
  const subj = makeEl("div");
  subj.setAttribute("style", "font-weight:700;font-size:13px");
  subj.textContent = opts.subject || "";
  card.appendChild(subj);
  const body = makeEl("div");
  body.setAttribute("style", "font-size:12px");
  body.textContent = opts.body || "";
  card.appendChild(body);
  holder.appendChild(card);
  return card;
}

function bridgeHolder(world) {
  const holder = makeEl("div");
  holder.style.cssText = "display:flex;flex-direction:column;gap:10px;min-width:0";
  world.bridgeSubPane.appendChild(holder);
  return holder;
}

function rosterFetch(alphas) {
  return function (url) {
    callLog.push({ url: String(url) });
    return Promise.resolve({
      ok: true, status: 200,
      json: function () { return Promise.resolve({ alphas: alphas }); }
    });
  };
}

function burstsIn(container) {
  return queryAll(container, ".bbg-burst");
}

function headerOf(burst) { return burst.querySelector(".bbg-burst-header"); }
function itemsOf(burst) { return burst.querySelector(".bbg-burst-items").children; }
function spanOf(burst, cls) { return headerOf(burst).querySelector("." + cls); }

function runScenario(fn) {
  fn().then(function () {
    process.exit(0);
  }).catch(function (err) {
    console.error("SCENARIO FAIL:", err && err.stack ? err.stack : err);
    process.exit(1);
  });
}
"""

_JS_API = r"""
// API surface, boot, observer wiring, roster fetch path, reset.
runScenario(async function () {
  assert.strictEqual(mod.isReady(), false, "not booted before init");
  const world = makeWorld();
  mod.init({ doc: world.doc, fetchImpl: rosterFetch([{ handle: "rook", name: "Rook" }]), debounceMs: 0 });
  assert.strictEqual(mod.isReady(), true);
  assert.strictEqual(mod.THREAD_INNER_ID, "threadInner");
  assert.strictEqual(mod.BRIDGE_SUBPANE_ID, "bridgeSubPane");
  // Observer armed on document.body for childList+subtree.
  assert.ok(globalThis.__observed, "MutationObserver.observe was called");
  assert.strictEqual(globalThis.__observed.target, world.doc.body);
  assert.strictEqual(globalThis.__observed.opts.childList, true);
  assert.strictEqual(globalThis.__observed.opts.subtree, true);
  // Roster fetched from the live endpoint and seeded.
  await sleep(5);
  assert.ok(callLog.some(function (r) { return r.url.indexOf("/api/alphas") !== -1; }), "fetched /api/alphas");
  assert.strictEqual(mod.getState().rosterCount >= 1, true, "roster seeded");
  assert.strictEqual(mod.resolveSenderName("@ROOK"), "Rook");
  // Empty pass over untouched containers changes nothing.
  const r = mod.applyAll();
  assert.strictEqual(r.thread.runs, 0);
  assert.strictEqual(world.threadInner.children.length, 0);
  // reset tears everything down.
  mod.reset();
  assert.strictEqual(mod.isReady(), false);
  assert.strictEqual(mod.getState().rosterCount, 0);
  console.log("BGG_API_OK");
});
"""

_JS_THREAD_BASIC = r"""
// Three consecutive same-sender thread messages collapse into one burst.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  const m1 = addThreadMsg(world, { index: 0, name: "Rook", meta: "@rook · Wolfepack · Bridge", text: "Bridge ack 1 of 3" });
  const m2 = addThreadMsg(world, { index: 1, name: "Rook", meta: "@rook · Wolfepack · Bridge", text: "Bridge ack 2 of 3" });
  const m3 = addThreadMsg(world, { index: 2, name: "Rook", meta: "@rook · Wolfepack · Bridge", text: "Bridge ack 3 of 3 — all clear" });
  const r = mod.applyAll();
  assert.strictEqual(r.thread.changed, true);
  assert.strictEqual(r.thread.runs, 1);
  assert.strictEqual(world.threadInner.children.length, 1, "one burst replaces the stack");
  const burst = world.threadInner.children[0];
  assert.ok(burst.classList.contains("bbg-burst"));
  assert.strictEqual(burst.getAttribute("data-bbg-kind"), "thread");
  assert.strictEqual(burst.getAttribute("data-bbg-sender"), "h:rook");
  assert.strictEqual(burst.getAttribute("data-bbg-count"), "3");
  const header = headerOf(burst);
  assert.strictEqual(header.tagName, "BUTTON", "header is a real button (keyboard access)");
  assert.strictEqual(header.type, "button");
  assert.strictEqual(header.getAttribute("aria-expanded"), "false", "collapsed by default");
  const itemsId = header.getAttribute("aria-controls");
  assert.ok(itemsId, "aria-controls set");
  assert.strictEqual(burst.querySelector(".bbg-burst-items").getAttribute("id"), itemsId);
  assert.strictEqual(spanOf(burst, "bbg-burst-name").textContent, "Rook");
  assert.strictEqual(spanOf(burst, "bbg-burst-avatar").textContent, "R");
  assert.strictEqual(spanOf(burst, "bbg-burst-meta").textContent, "3 updates");
  assert.strictEqual(spanOf(burst, "bbg-burst-preview").textContent, "Bridge ack 3 of 3 — all clear", "latest summary visible");
  assert.strictEqual(spanOf(burst, "bbg-burst-chevron").getAttribute("aria-hidden"), "true");
  // Original nodes moved — never rebuilt (copy/link listeners travel with them).
  const items = itemsOf(burst);
  assert.strictEqual(items.length, 3);
  assert.strictEqual(items[0], m1);
  assert.strictEqual(items[1], m2);
  assert.strictEqual(items[2], m3);
  console.log("BGG_THREAD_BASIC_OK");
});
"""

_JS_SINGLE_UNTOUCHED = r"""
// Single (non-consecutive) messages render completely unchanged.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  const m1 = addThreadMsg(world, { index: 0, name: "Rook", text: "only rook message" });
  const m2 = addThreadMsg(world, { index: 1, name: "Neon", meta: "@neon · Den · Agent", text: "only neon message" });
  const r = mod.applyAll();
  assert.strictEqual(r.thread.runs, 0);
  assert.strictEqual(world.threadInner.children.length, 2);
  assert.strictEqual(world.threadInner.children[0], m1);
  assert.strictEqual(world.threadInner.children[1], m2);
  assert.strictEqual(burstsIn(world.threadInner).length, 0, "no burst wrapper for single messages");
  assert.ok(!m1.classList.contains("bbg-burst"));
  assert.ok(!m1.className.includes("bbg"), "no burst classes touched the card");
  // Same sender twice but separated by another sender -> still no grouping.
  const m3 = addThreadMsg(world, { index: 2, name: "Rook", text: "rook again, not consecutive" });
  mod.applyAll();
  assert.strictEqual(burstsIn(world.threadInner).length, 0);
  assert.strictEqual(world.threadInner.children.length, 3);
  assert.strictEqual(world.threadInner.children[2], m3);
  console.log("BGG_SINGLE_UNTOUCHED_OK");
});
"""

_JS_BREAKERS = r"""
// Run breakers: human/assistant elements and other senders split bursts.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  const a1 = addThreadMsg(world, { index: 0, name: "Rook", text: "rook 1" });
  const a2 = addThreadMsg(world, { index: 1, name: "Rook", text: "rook 2" });
  // Human message in between -> breaks the run.
  const human = makeEl("div");
  human.className = "msg-user";
  human.textContent = "hey";
  world.threadInner.appendChild(human);
  const a3 = addThreadMsg(world, { index: 2, name: "Rook", text: "rook 3" });
  // Different sender -> separate run.
  const n1 = addThreadMsg(world, { index: 3, name: "Neon", meta: "@neon · Den · Agent", text: "neon 1" });
  const r = mod.applyAll();
  assert.strictEqual(r.thread.runs, 1, "only the first pair groups");
  const kids = world.threadInner.children;
  assert.strictEqual(kids.length, 4, "burst + human + rook-3 + neon");
  const burst = kids[0];
  assert.ok(burst.classList.contains("bbg-burst"));
  assert.strictEqual(burst.getAttribute("data-bbg-count"), "2");
  assert.deepStrictEqual(itemsOf(burst), [a1, a2]);
  assert.strictEqual(kids[1], human, "breaker stays outside the burst");
  assert.strictEqual(kids[2], a3, "the lone rook message stays raw");
  assert.strictEqual(kids[3], n1, "the lone neon message stays raw");
  // Work-group <details> between messages breaks the run too.
  mod.reset();
  const world2 = makeWorld();
  mod.init({ doc: world2.doc, roster: [], debounceMs: 0 });
  const b1 = addThreadMsg(world2, { index: 0, name: "Rook", text: "b1" });
  const wg = makeEl("details");
  wg.className = "work-group";
  world2.threadInner.appendChild(wg);
  const b2 = addThreadMsg(world2, { index: 1, name: "Rook", text: "b2" });
  mod.applyAll();
  assert.strictEqual(burstsIn(world2.threadInner).length, 0, "work-group breaks the run");
  assert.strictEqual(world2.threadInner.children.length, 3);
  console.log("BGG_BREAKERS_OK");
});
"""

_JS_HANDLE_IDENTITY = r"""
// Sender identity follows the @handle, not the display name: stale legacy
// names ("Torin") group with the live one ("Rook") and get roster-corrected.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  const m1 = addThreadMsg(world, { index: 0, name: "Torin", meta: "@rook · Wolfepack · Bridge", text: "stale-named ack" });
  const m2 = addThreadMsg(world, { index: 1, name: "Rook", meta: "@rook · Wolfepack · Bridge", text: "fresh-named ack" });
  const r = mod.applyAll();
  assert.strictEqual(r.thread.runs, 1, "same handle groups despite stale name");
  const burst = world.threadInner.children[0];
  assert.strictEqual(burst.getAttribute("data-bbg-sender"), "h:rook");
  assert.strictEqual(spanOf(burst, "bbg-burst-name").textContent, "Rook", "burst header uses the live roster name");
  // Standalone-card name normalization: the stale sender name is corrected.
  assert.strictEqual(m1.__nameEl.textContent, "Rook");
  assert.strictEqual(m2.__nameEl.textContent, "Rook");
  // Roster miss -> DOM name is the fallback (no invented identity).
  mod.reset();
  const world2 = makeWorld();
  mod.init({ doc: world2.doc, roster: [], debounceMs: 0 });
  const u1 = addThreadMsg(world2, { index: 0, name: "Kestrel", meta: "@kestrel · Pack · Agent", text: "u1" });
  const u2 = addThreadMsg(world2, { index: 1, name: "Kestrel", meta: "@kestrel · Pack · Agent", text: "u2" });
  mod.applyAll();
  const burst2 = world2.threadInner.children[0];
  assert.strictEqual(burst2.getAttribute("data-bbg-sender"), "h:kestrel");
  assert.strictEqual(spanOf(burst2, "bbg-burst-name").textContent, "Kestrel", "falls back to the DOM name");
  // No handle and no name -> never grouped.
  mod.reset();
  const world3 = makeWorld();
  mod.init({ doc: world3.doc, roster: [], debounceMs: 0 });
  addThreadMsg(world3, { index: 0, name: "", meta: "", text: "anon 1" });
  addThreadMsg(world3, { index: 1, name: "", meta: "", text: "anon 2" });
  mod.applyAll();
  assert.strictEqual(burstsIn(world3.threadInner).length, 0, "anonymous messages never group");
  console.log("BGG_HANDLE_IDENTITY_OK");
});
"""

_JS_TOGGLE_A11Y = r"""
// 1-click expand/collapse keeps aria-expanded + is-open in lockstep.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  addThreadMsg(world, { index: 0, name: "Rook", text: "t1" });
  addThreadMsg(world, { index: 1, name: "Rook", text: "t2" });
  mod.applyAll();
  const burst = world.threadInner.children[0];
  const header = headerOf(burst);
  assert.ok(!burst.classList.contains("is-open"), "collapsed by default");
  assert.strictEqual(header.getAttribute("aria-expanded"), "false");
  fire(header, "click");
  assert.ok(burst.classList.contains("is-open"), "click expands");
  assert.strictEqual(header.getAttribute("aria-expanded"), "true");
  fire(header, "click");
  assert.ok(!burst.classList.contains("is-open"), "click collapses");
  assert.strictEqual(header.getAttribute("aria-expanded"), "false");
  // Toggle only touches classes/attrs — items and listeners survive.
  const items = itemsOf(burst);
  assert.strictEqual(items.length, 2);
  fire(header, "click");
  assert.ok(burst.classList.contains("is-open"));
  assert.strictEqual(itemsOf(burst).length, 2);
  console.log("BGG_TOGGLE_A11Y_OK");
});
"""

_JS_OPEN_STATE_PRESERVED = r"""
// An expanded burst stays expanded when another message joins the run,
// and a re-pass (signature hit) never collapses it.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  addThreadMsg(world, { index: 0, name: "Rook", text: "p1" });
  addThreadMsg(world, { index: 1, name: "Rook", text: "p2" });
  mod.applyAll();
  const burst = world.threadInner.children[0];
  fire(headerOf(burst), "click");
  assert.ok(burst.classList.contains("is-open"));
  // New message lands in the same run.
  addThreadMsg(world, { index: 2, name: "Rook", text: "p3" });
  const r = mod.applyAll();
  assert.strictEqual(r.thread.changed, true);
  assert.strictEqual(world.threadInner.children.length, 1);
  const burst2 = world.threadInner.children[0];
  assert.ok(burst2.classList.contains("is-open"), "still expanded after regroup");
  assert.strictEqual(headerOf(burst2).getAttribute("aria-expanded"), "true");
  assert.strictEqual(headerOf(burst2).querySelector(".bbg-burst-meta").textContent, "3 updates");
  assert.strictEqual(itemsOf(burst2).length, 3);
  // Pure re-pass: signature unchanged -> skipped, open state untouched.
  const r2 = mod.applyAll();
  assert.strictEqual(r2.thread.skipped, true, "signature-guarded skip");
  assert.ok(world.threadInner.children[0].classList.contains("is-open"));
  console.log("BGG_OPEN_STATE_PRESERVED_OK");
});
"""

_JS_IDEMPOTENT = r"""
// Repeated passes are idempotent: no double wrapping, no duplicate bursts.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  addThreadMsg(world, { index: 0, name: "Rook", text: "i1" });
  addThreadMsg(world, { index: 1, name: "Rook", text: "i2" });
  addThreadMsg(world, { index: 2, name: "Rook", text: "i3" });
  mod.applyAll();
  assert.strictEqual(burstsIn(world.threadInner).length, 1);
  for (let i = 0; i < 3; i++) mod.applyAll();
  assert.strictEqual(world.threadInner.children.length, 1);
  assert.strictEqual(burstsIn(world.threadInner).length, 1, "no nested/duplicate bursts");
  assert.strictEqual(itemsOf(world.threadInner.children[0]).length, 3);
  // Second pass reports skipped (structure signature unchanged).
  const r = mod.applyTo(world.threadInner, "thread");
  assert.strictEqual(r.skipped, true);
  assert.strictEqual(r.changed, false);
  console.log("BGG_IDEMPOTENT_OK");
});
"""

_JS_BRIDGE_PANE = r"""
// Bridge inbox: consecutive same-@handle cards collapse; preview is the
// newest subject; a different handle stays raw.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }, { handle: "neon", name: "Neon" }], debounceMs: 0 });
  const holder = bridgeHolder(world);
  const c1 = addBridgeCard(world, holder, { id: "b1", handle: "rook", fromName: "Rook", subject: "Deploy green", body: "all tests passed" });
  const c2 = addBridgeCard(world, holder, { id: "b2", handle: "rook", fromName: "Rook", subject: "CI rerun", body: "flaky job retried" });
  const c3 = addBridgeCard(world, holder, { id: "b3", handle: "rook", fromName: "Rook", subject: "Merge ready", body: "ready to merge" });
  const c4 = addBridgeCard(world, holder, { id: "b4", handle: "neon", fromName: "Neon", subject: "Different sender", body: "not grouped" });
  const r = mod.applyAll();
  assert.strictEqual(r.bridge.changed, true);
  assert.strictEqual(r.bridge.runs, 1);
  assert.strictEqual(holder.children.length, 2, "burst + lone neon card");
  const burst = holder.children[0];
  assert.ok(burst.classList.contains("bbg-burst"));
  assert.strictEqual(burst.getAttribute("data-bbg-kind"), "bridge");
  assert.strictEqual(burst.getAttribute("data-bbg-sender"), "h:rook");
  assert.strictEqual(burst.getAttribute("data-bbg-count"), "3");
  assert.strictEqual(spanOf(burst, "bbg-burst-name").textContent, "Rook");
  assert.strictEqual(spanOf(burst, "bbg-burst-meta").textContent, "3 updates");
  assert.strictEqual(spanOf(burst, "bbg-burst-preview").textContent, "Merge ready", "newest subject previews");
  assert.deepStrictEqual(itemsOf(burst), [c1, c2, c3], "original cards moved, listeners intact");
  assert.strictEqual(holder.children[1], c4);
  // Toggle works the same as in the thread stream.
  fire(headerOf(burst), "click");
  assert.strictEqual(headerOf(burst).getAttribute("aria-expanded"), "true");
  assert.ok(burst.classList.contains("is-open"));
  // Cards without jump buttons still resolve the sender via the arrow row.
  mod.reset();
  const world2 = makeWorld();
  mod.init({ doc: world2.doc, roster: [], debounceMs: 0 });
  const holder2 = bridgeHolder(world2);
  addBridgeCard(world2, holder2, { id: "x1", handle: "red-fox", jump: false, subject: "s1" });
  addBridgeCard(world2, holder2, { id: "x2", handle: "red-fox", jump: false, subject: "s2" });
  mod.applyAll();
  const burst2 = holder2.children[0];
  assert.ok(burst2.classList.contains("bbg-burst"));
  assert.strictEqual(burst2.getAttribute("data-bbg-sender"), "h:red-fox");
  assert.strictEqual(spanOf(burst2, "bbg-burst-name").textContent, "Red Fox", "humanized handle fallback");
  console.log("BGG_BRIDGE_PANE_OK");
});
"""

_JS_ROSTER_FAILURE = r"""
// Roster fetch failure or malformed payload degrades to DOM-name/handle
// fallbacks; a later refreshRoster() re-passes with corrected names.
runScenario(async function () {
  const world = makeWorld();
  mod.init({
    doc: world.doc,
    fetchImpl: function () {
      return Promise.resolve({ ok: false, status: 500, json: function () { return Promise.resolve({}); } });
    },
    debounceMs: 0
  });
  await sleep(5);
  assert.strictEqual(mod.getState().rosterCount, 0, "failed fetch seeds nothing");
  addThreadMsg(world, { index: 0, name: "Rook", text: "f1" });
  addThreadMsg(world, { index: 1, name: "Rook", text: "f2" });
  mod.applyAll();
  const burst = world.threadInner.children[0];
  assert.strictEqual(spanOf(burst, "bbg-burst-name").textContent, "Rook", "DOM-name fallback");
  // Throwing fetch is swallowed too.
  const world2 = makeWorld();
  mod.init({
    doc: world2.doc,
    fetchImpl: function () { throw new Error("offline"); },
    debounceMs: 0
  });
  await sleep(5);
  assert.strictEqual(mod.isReady(), true, "module survives a throwing fetch");
  // refreshRoster success seeds live names and forces a re-pass with no DOM
  // change: the stale "Torin" burst header resolves to the roster name "Rook".
  let alphasPayload = [];
  const world3 = makeWorld();
  mod.reset();
  mod.init({
    doc: world3.doc,
    fetchImpl: function () {
      return Promise.resolve({ ok: true, status: 200, json: function () { return Promise.resolve({ alphas: alphasPayload }); } });
    },
    debounceMs: 0
  });
  await sleep(5);
  const w3m1 = addThreadMsg(world3, { index: 0, name: "Torin", meta: "@rook · Bridge", text: "r1" });
  addThreadMsg(world3, { index: 1, name: "Torin", meta: "@rook · Bridge", text: "r2" });
  mod.applyAll();
  const b3 = world3.threadInner.children[0];
  assert.strictEqual(spanOf(b3, "bbg-burst-name").textContent, "Torin", "DOM-name fallback before the roster lands");
  alphasPayload = [{ handle: "rook", name: "Rook" }];
  await mod.refreshRoster();
  const b3b = world3.threadInner.children[0];
  assert.ok(b3b.classList.contains("bbg-burst"), "refresh re-passed the stream");
  assert.strictEqual(spanOf(b3b, "bbg-burst-name").textContent, "Rook", "live roster name wins over the stale DOM name");
  assert.strictEqual(w3m1.__nameEl.textContent, "Rook", "stale sender names normalized too");
  console.log("BGG_ROSTER_FAILURE_OK");
});
"""

_JS_XSS = r"""
// Hostile sender names / previews stay inert text (textContent only).
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "<b>Rook</b>" }], debounceMs: 0 });
  const hostile = '<img src=x onerror="alert(1)">';
  addThreadMsg(world, { index: 0, name: hostile, meta: "@rook · Bridge", text: "x1" });
  addThreadMsg(world, { index: 1, name: hostile, meta: "@rook · Bridge", text: "<script>alert(2)</" + "script>" });
  mod.applyAll();
  const burst = world.threadInner.children[0];
  const nameSpan = spanOf(burst, "bbg-burst-name");
  assert.strictEqual(nameSpan.textContent, "<b>Rook</b>", "roster name assigned as text");
  assert.strictEqual(nameSpan.children.length, 0, "no element injection from the name");
  const preview = spanOf(burst, "bbg-burst-preview");
  assert.strictEqual(preview.textContent.indexOf("<script>") !== -1, true, "preview keeps hostile text verbatim");
  assert.strictEqual(preview.children.length, 0, "preview injects no elements");
  // The hostile strings never became markup anywhere in the burst subtree.
  assert.strictEqual(queryAll(burst, "img").length, 0, "no injected img");
  assert.strictEqual(queryAll(burst, "script").length, 0, "no injected script");
  assert.strictEqual(queryAll(burst, "b").length, 0, "no injected b");
  console.log("BGG_XSS_OK");
});
"""

_JS_REGROUP_RERENDER = r"""
// A full host re-render (innerHTML swap) regroups from scratch; stale open
// keys do not leak into new runs.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }], debounceMs: 0 });
  addThreadMsg(world, { index: 0, name: "Rook", text: "old run item one" });
  addThreadMsg(world, { index: 1, name: "Rook", text: "old run item two" });
  mod.applyAll();
  fire(headerOf(world.threadInner.children[0]), "click");
  assert.ok(world.threadInner.children[0].classList.contains("is-open"));
  // Host re-renders the whole stream with different messages.
  world.threadInner.innerHTML = "";
  addThreadMsg(world, { index: 0, name: "Rook", text: "new rook 1" });
  addThreadMsg(world, { index: 1, name: "Rook", text: "new rook 2" });
  addThreadMsg(world, { index: 2, name: "Neon", meta: "@neon · Den", text: "neon" });
  addThreadMsg(world, { index: 3, name: "Rook", text: "rook again later" });
  const r = mod.applyAll();
  assert.strictEqual(r.thread.changed, true, "re-render detected via signature");
  const kids = world.threadInner.children;
  assert.strictEqual(kids.length, 3, "burst + neon + trailing rook");
  const burst = kids[0];
  assert.ok(burst.classList.contains("bbg-burst"));
  assert.strictEqual(burst.getAttribute("data-bbg-count"), "2");
  assert.ok(!burst.classList.contains("is-open"), "stale open key did not leak");
  assert.strictEqual(kids[1].className, "msg-agent kind-bridge_reply");
  assert.strictEqual(kids[2].className, "msg-agent kind-bridge_reply");
  console.log("BGG_REGROUP_RERENDER_OK");
});
"""

_JS_RESOLVE_HELPER = r"""
// resolveSenderName: roster first, then fallback, then humanized handle.
runScenario(async function () {
  const world = makeWorld();
  mod.init({ doc: world.doc, roster: [{ handle: "rook", name: "Rook" }, { handle: "red-fox", name: "Red Fox" }], debounceMs: 0 });
  assert.strictEqual(mod.resolveSenderName("rook"), "Rook");
  assert.strictEqual(mod.resolveSenderName("@ROOK"), "Rook", "handle is case/@-insensitive");
  assert.strictEqual(mod.resolveSenderName("Rook"), "Rook", "name key also resolves");
  assert.strictEqual(mod.resolveSenderName("unknown-handle", "Fallback Name"), "Fallback Name");
  assert.strictEqual(mod.resolveSenderName("unknown-handle"), "Unknown Handle", "humanized handle fallback");
  assert.strictEqual(mod.resolveSenderName("", "FB"), "FB");
  assert.strictEqual(mod.resolveSenderName(""), "", "nothing to resolve -> empty");
  console.log("BGG_RESOLVE_HELPER_OK");
});
"""


class TestNodeBehaviour(unittest.TestCase):
    """Drives the module under Node with the fake DOM/fetch harness above."""

    def _bundle(self) -> str:
        return _NODE_PRELUDE.replace("__MOD_PATH__", json.dumps(JS_MODULE.as_posix()))

    def _run_js(self, script: str, marker: str, name: str) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory(
            prefix="bridge-burst-node-", ignore_cleanup_errors=True
        ) as tmpdir:
            p = pathlib.Path(tmpdir) / name
            p.write_text(self._bundle() + "\n" + script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(p)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60,
            )
        self.assertEqual(
            proc.returncode, 0,
            f"Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn(marker, proc.stdout)

    # -- scenarios ----------------------------------------------------------

    def test_api_surface_and_reset(self) -> None:
        self._run_js(_JS_API, "BGG_API_OK", "t_api.js")

    def test_thread_burst_groups_three_same_sender(self) -> None:
        self._run_js(_JS_THREAD_BASIC, "BGG_THREAD_BASIC_OK", "t_basic.js")

    def test_single_messages_render_unchanged(self) -> None:
        self._run_js(_JS_SINGLE_UNTOUCHED, "BGG_SINGLE_UNTOUCHED_OK", "t_single.js")

    def test_run_breakers_split_bursts(self) -> None:
        self._run_js(_JS_BREAKERS, "BGG_BREAKERS_OK", "t_breakers.js")

    def test_sender_identity_is_handle_not_stale_name(self) -> None:
        self._run_js(_JS_HANDLE_IDENTITY, "BGG_HANDLE_IDENTITY_OK", "t_identity.js")

    def test_toggle_keeps_aria_state(self) -> None:
        self._run_js(_JS_TOGGLE_A11Y, "BGG_TOGGLE_A11Y_OK", "t_toggle.js")

    def test_open_state_survives_regroup_and_repass(self) -> None:
        self._run_js(_JS_OPEN_STATE_PRESERVED, "BGG_OPEN_STATE_PRESERVED_OK", "t_open.js")

    def test_passes_are_idempotent(self) -> None:
        self._run_js(_JS_IDEMPOTENT, "BGG_IDEMPOTENT_OK", "t_idempotent.js")

    def test_bridge_pane_grouping(self) -> None:
        self._run_js(_JS_BRIDGE_PANE, "BGG_BRIDGE_PANE_OK", "t_bridge.js")

    def test_roster_failure_degrades_gracefully(self) -> None:
        self._run_js(_JS_ROSTER_FAILURE, "BGG_ROSTER_FAILURE_OK", "t_roster_fail.js")

    def test_hostile_strings_stay_text(self) -> None:
        self._run_js(_JS_XSS, "BGG_XSS_OK", "t_xss.js")

    def test_full_rerender_regroups(self) -> None:
        self._run_js(_JS_REGROUP_RERENDER, "BGG_REGROUP_RERENDER_OK", "t_rerender.js")

    def test_resolve_sender_name_helper(self) -> None:
        self._run_js(_JS_RESOLVE_HELPER, "BGG_RESOLVE_HELPER_OK", "t_resolve.js")


# --- 3. HTTP contract: the live display-name source ----------------------------


class _AlphasHttpHarness(unittest.TestCase):
    """Spins up a real ``WolfeDenServer`` on an ephemeral port per test.

    Mirrors tests/test_composer_queue_ui.py so the roster payload the module
    resolves burst header names against is checked against the same routing
    and demo-mode fencing the browser will hit.
    """

    ENV_KEYS = ("WOLFEPACK_RUNTIME_TOKENS_PATH",)

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        tmpdir = tempfile.TemporaryDirectory(prefix="bridge-burst-http-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = pathlib.Path(tmpdir.name).resolve()
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        self.addCleanup(self._restore_env)
        self.addCleanup(self._reset_state)
        _server._reset_parent_wake_state()

        self._patchers = []

        def _patch(target, attr, **kwargs):
            p = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(p)
            return p.start()

        _patch(_server, "DEMO_MODE", new=False)
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_list_sessions", return_value=[])
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _reset_state(self):
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _teardown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self._server_thread.join(timeout=5)
        except Exception:
            pass
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            # Same human-session header the composer-queue harness sends.
            hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            hdrs.update(headers or {})
            data = None
            if body is not None:
                data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed


class TestAlphasHttpContract(_AlphasHttpHarness):
    """GET /api/alphas is the live display-name source for burst headers."""

    def test_alphas_shape_for_module_resolution(self) -> None:
        status, body = self._req("GET", "/api/alphas")
        self.assertEqual(status, 200, body)
        alphas = body.get("alphas")
        self.assertIsInstance(alphas, list)
        self.assertGreaterEqual(len(alphas), 2, "sandbox seeds the builtin Alphas")
        handles = {}
        for alpha in alphas:
            self.assertIsInstance(alpha.get("handle"), str)
            self.assertIsInstance(alpha.get("name"), str)
            self.assertTrue(alpha["handle"].strip(), "handle present")
            self.assertTrue(alpha["name"].strip(), "display name present")
            handles[alpha["handle"].strip().lower()] = alpha["name"].strip()
        # The module resolves handle -> display name; both builtins must map.
        self.assertEqual(handles.get("wolfe"), "Wolfe")
        self.assertEqual(handles.get("neon"), "Neon")

    def test_alphas_is_idempotent_and_hermetic(self) -> None:
        s1, b1 = self._req("GET", "/api/alphas")
        s2, b2 = self._req("GET", "/api/alphas")
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(
            [a["handle"] for a in b1["alphas"]],
            [a["handle"] for a in b2["alphas"]],
            "stable roster ordering",
        )
        # The roster the module resolved against lives in the temp sandbox
        # (council.ALPHAS_PATH is redirected per generation by _isolation),
        # seeded hermetically — never the real host roster file.
        roster_file = _server._council.ALPHAS_PATH
        self.assertTrue(
            str(roster_file).startswith(str(pathlib.Path(tempfile.gettempdir()))),
            f"roster file must live under the temp sandbox: {roster_file}",
        )
        self.assertTrue(roster_file.is_file(), "list_alphas seeded the sandbox roster file")


# --- 4. Monolith Freeze gate ----------------------------------------------------


class TestMonolithFreezeLiveDiff(unittest.TestCase):
    def test_freeze_strict_passes_on_working_diff(self) -> None:
        """Run scripts/check-monolith-freeze.py --strict over the live worktree diff.

        Direct CLI invocation of the upstream copy is Gate0-denied in this
        environment, so the check runs through the repo's pytest-subprocess
        convention against the in-repo script (same harness as
        test_composer_queue_ui.py). With wp-06a.28 changes present it proves
        the two-line boot-tag budget holds.
        """
        if not FREEZE_SCRIPT.is_file():
            self.skipTest("check-monolith-freeze.py not present")
        proc = subprocess.run(
            [_python_executable(), str(FREEZE_SCRIPT), "--strict"],
            capture_output=True,
            cwd=str(ROOT),
            timeout=180,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        self.assertEqual(
            proc.returncode, 0,
            f"Monolith Freeze --strict failed on the working diff:\n--- stdout ---\n{out}\n--- stderr ---\n{err}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)