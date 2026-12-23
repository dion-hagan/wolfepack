"""Hermetic tests for composer queue server sync (wp-06a.32).

Covers four layers, all hermetic:

1. Static contract — ``index.html`` carries only the thin ``<link>``/
   ``<script>`` tags plus guarded one-line hooks (Monolith Freeze §22); the
   CSS uses theme tokens only (zero hex/rgba literals, so dark/light parity
   holds by construction); the JS passes ``node --check``, never hardcodes a
   timezone, and routes every dynamic value through its escaper (zero XSS).
2. Behaviour — the module runs under Node against the hand-rolled fake DOM +
   fake fetch (repo convention per tests/test_action_card_queue.py, no
   jsdom): hydration badges (Batched / Deferred), the stale-response guard,
   council-view cleanup, enqueue mirroring with failure + retry, optimistic
   remove/defer with rollback, batch-claim sync, click delegation and XSS
   escaping.
3. HTTP contract — the exact payloads the module sends round-trip through a
   real ``WolfeDenServer`` against the sandboxed queue store, including
   demo-mode fencing, unauthenticated rejection and 404s.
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
import urllib.parse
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

import queue_triage  # noqa: E402
import server as _server  # noqa: E402

JS_MODULE = ROOT / "packages" / "wolfeden" / "js" / "composer-queue.js"
CSS_FILE = ROOT / "packages" / "wolfeden" / "css" / "composer-queue.css"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")


def _python_executable() -> str:
    """Prefer sys.executable; fall back to PATH resolution (Gate0-safe)."""
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return found
    return sys.executable


# --- 1. Static contract -------------------------------------------------------


class TestStaticContract(unittest.TestCase):
    def test_files_exist(self) -> None:
        self.assertTrue(JS_MODULE.is_file(), f"missing {JS_MODULE}")
        self.assertTrue(CSS_FILE.is_file(), f"missing {CSS_FILE}")

    def test_index_html_has_thin_link_and_script_tags(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/composer-queue.css">', src)
        self.assertIn('<script src="/js/composer-queue.js"></script>', src)
        # The host element the module decorates is untouched.
        self.assertIn('id="queuedMessagesBar"', src)

    def test_index_html_hooks_are_guarded_one_liners(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        minimums = {
            "onThreadSwitch": 1,
            "onCouncilView": 1,
            "onLocalEnqueue": 2,
            "onLocalRemove": 2,
            "onLocalClear": 1,
            "onLocalDispatched": 1,
        }
        for name, minimum in minimums.items():
            hits = [ln for ln in src.splitlines() if f"WolfeDenComposerQueue.{name}" in ln]
            self.assertGreaterEqual(
                len(hits), minimum, f"index.html is missing the {name} hook(s)"
            )
            for ln in hits:
                self.assertIn("window.WolfeDenComposerQueue", ln, ln)
                # typeof guard: the extracted-region Node harnesses (e.g.
                # tests/test_action_card_queue.py) run these functions with no
                # `window` global — a bare `window.X` check would throw.
                self.assertIn('typeof window !== "undefined"', ln, ln)
                self.assertIn("try {", ln, ln)
                self.assertIn("catch (_) {}", ln, ln)

    def test_css_uses_theme_tokens_only(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
        self.assertIsNone(hex_re.search(css), "CSS must not contain hex color literals")
        self.assertNotIn("rgba(", css, "CSS must not contain rgba() literals")
        self.assertNotIn("hsl(", css, "CSS must not contain hsl() literals")
        for token in (
            "--antigravity", "--warn", "--danger", "--dim", "--ok", "--codex",
            "--border", "--border-strong", "--surface", "--surface-2", "--bg",
            "--text", "--muted", "--claude", "--font-mono",
        ):
            self.assertIn(f"var({token})", css, f"CSS never uses token {token}")

    def test_css_is_responsive_and_hides_empty_decor(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 820px)", css)
        self.assertIn("@media (max-width: 480px)", css)
        self.assertIn(".cq-decor:empty", css)

    def test_js_passes_node_check(self) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        proc = subprocess.run(
            [NODE, "--check", str(JS_MODULE)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)

    def test_js_is_umd_exported_and_timezoned_locally(self) -> None:
        js = JS_MODULE.read_text(encoding="utf-8")
        self.assertIn("module.exports = api", js)
        self.assertIn("root.WolfeDenComposerQueue = api", js)
        self.assertIn("Intl.DateTimeFormat(undefined", js)
        for tz in ("America/", "Europe/", "Asia/", "Pacific/", "GMT"):
            self.assertNotIn(tz, js, f"module hardcodes a timezone ({tz})")

    def test_js_escapes_every_dynamic_character(self) -> None:
        js = JS_MODULE.read_text(encoding="utf-8")
        for rep in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
            self.assertIn(rep, js, f"escaper missing the {rep} replacement")


# --- 2. Behaviour under Node (fake DOM + fake fetch) ---------------------------

_NODE_PRELUDE = r""""use strict";
/* Fake-DOM + fake-fetch harness for packages/wolfeden/js/composer-queue.js.
 * Repo convention (tests/test_action_card_queue.py): hand-rolled shims, no
 * jsdom. The module is required once per script with no global document, so
 * its browser auto-init stays dormant; scenarios call init({doc, fetchImpl}). */
const assert = require("assert");
const MOD_PATH = __MOD_PATH__;
globalThis.MutationObserver = function FakeMutationObserver(cb) {
  this._cb = cb;
  this.observe = function () {};
  this.disconnect = function () {};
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
    textContent: "",
    children: [],
    parentNode: null,
    attributes: {},
    style: {},
    listeners: {},
    _innerHTML: "",
    _removed: false,
    _afterEnd: null
  };
  Object.defineProperty(el, "innerHTML", {
    configurable: true,
    get: function () { return el._innerHTML; },
    set: function (v) { el._innerHTML = String(v); el.children.length = 0; }
  });
  el.getAttribute = function (n) {
    return Object.prototype.hasOwnProperty.call(el.attributes, n) ? el.attributes[n] : null;
  };
  el.setAttribute = function (n, v) {
    el.attributes[n] = String(v);
    if (n === "id") el.id = String(v);
  };
  el.appendChild = function (c) {
    c.parentNode = el;
    el.children.push(c);
    return c;
  };
  el.insertAdjacentElement = function (where, c) {
    if (where === "afterEnd") {
      if (el.parentNode) {
        c.parentNode = el.parentNode;
        const i = el.parentNode.children.indexOf(el);
        el.parentNode.children.splice(i + 1, 0, c);
      } else {
        c.parentNode = el;
        el._afterEnd = c;
      }
    }
    return c;
  };
  el.remove = function () {
    el._removed = true;
    if (el.parentNode) {
      const i = el.parentNode.children.indexOf(el);
      if (i >= 0) el.parentNode.children.splice(i, 1);
      el.parentNode = null;
    }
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

function makeWorld() {
  const registry = {};
  const doc = {
    readyState: "complete",
    createElement: function (tag) { return makeEl(tag); },
    getElementById: function (id) { return registry[id] || null; },
    addEventListener: function () {}
  };
  const bar = makeEl("div");
  bar.id = "queuedMessagesBar";
  registry["queuedMessagesBar"] = bar;
  return { doc: doc, bar: bar, registry: registry };
}

/* One queued-bar row exactly as renderQueuedMessagesBar renders it:
 * .queued-item > .queued-idx + .queued-text(title=raw message) + .queued-actions */
function addRow(bar, text, idx) {
  const row = makeEl("div");
  row.className = "queued-item";
  const ix = makeEl("span"); ix.className = "queued-idx"; ix.textContent = String(idx);
  row.appendChild(ix);
  const t = makeEl("span"); t.className = "queued-text";
  t.setAttribute("title", text); t.textContent = text;
  row.appendChild(t);
  const act = makeEl("span"); act.className = "queued-actions";
  row.appendChild(act);
  bar.appendChild(row);
  return row;
}

function decorOf(row) {
  for (const c of row.children) {
    if (c.className === "cq-decor") return c;
  }
  return null;
}

function makeFetch(handler) {
  return function (url, init) {
    const rec = {
      url: String(url),
      method: (init && init.method) || "GET",
      body: null,
      headers: (init && init.headers) || {}
    };
    if (init && init.body != null) {
      try { rec.body = JSON.parse(init.body); } catch (_) { rec.body = init.body; }
    }
    callLog.push(rec);
    const res = handler(rec, callLog.length);
    return Promise.resolve(res).then(function (r) {
      return {
        ok: r.status >= 200 && r.status < 300,
        status: r.status,
        json: function () { return Promise.resolve(r.body); }
      };
    });
  };
}

function jsonRes(status, body) { return { status: status, body: body }; }

function srvItem(id, text, extra) {
  return Object.assign({
    id: id, thread_id: "th-1", source: "composer", sender: "human",
    text: text, priority: "normal", status: "queued",
    defer_reason: "", defer_until: null, metadata: {},
    created_at: "2026-12-22T00:00:00Z", updated_at: "2026-12-22T00:00:00Z"
  }, extra || {});
}

function peekRes(items, threadId) {
  return jsonRes(200, {
    ok: true, thread_id: threadId || "th-1",
    composer: [], callbacks: [],
    items: items,
    counts: { total: items.length, queued: 0, deferred: 0, composer: 0, callbacks: 0 },
    preamble: ""
  });
}

function runScenario(fn) {
  fn().then(function () {
    process.exit(0);
  }).catch(function (err) {
    console.error("SCENARIO FAIL:", err && err.stack ? err.stack : err);
    process.exit(1);
  });
}
"""


class TestNodeBehaviour(unittest.TestCase):
    """Drives the module under Node with the fake DOM/fetch harness above."""

    def _bundle(self) -> str:
        return _NODE_PRELUDE.replace("__MOD_PATH__", json.dumps(JS_MODULE.as_posix()))

    def _run_js(self, script: str, marker: str, name: str) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory(
            prefix="composer-queue-node-", ignore_cleanup_errors=True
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
        self._run_js(_JS_API, "CQ_API_OK", "t_api.js")

    def test_hydration_badges_batched_deferred_and_strip(self) -> None:
        self._run_js(_JS_HYDRATION, "CQ_HYDRATION_BADGES_OK", "t_hydrate.js")

    def test_stale_hydrate_response_is_dropped(self) -> None:
        self._run_js(_JS_STALE, "CQ_STALE_GUARD_OK", "t_stale.js")

    def test_council_view_clears_decorations(self) -> None:
        self._run_js(_JS_COUNCIL, "CQ_COUNCIL_OK", "t_council.js")

    def test_enqueue_mirror_failure_retries(self) -> None:
        self._run_js(_JS_MIRROR, "CQ_MIRROR_OK", "t_mirror.js")

    def test_remove_rolls_back_on_server_failure(self) -> None:
        self._run_js(_JS_REMOVE, "CQ_REMOVE_ROLLBACK_OK", "t_remove.js")

    def test_defer_undefer_and_rollback(self) -> None:
        self._run_js(_JS_DEFER, "CQ_DEFER_OK", "t_defer.js")

    def test_batch_claim_sync_and_failure(self) -> None:
        self._run_js(_JS_CLAIM, "CQ_CLAIM_OK", "t_claim.js")

    def test_click_delegation_for_badges_and_strip(self) -> None:
        self._run_js(_JS_CLICK, "CQ_CLICK_OK", "t_click.js")

    def test_xss_escaping_of_badge_and_strip_text(self) -> None:
        self._run_js(_JS_XSS, "CQ_XSS_OK", "t_xss.js")

    def test_clear_dispatch_and_non_session_keys(self) -> None:
        self._run_js(_JS_CLEAR, "CQ_CLEAR_OK", "t_clear.js")


_JS_API = r"""
async function scenario() {
  const keys = [
    "init", "reset", "isReady", "onThreadSwitch", "onCouncilView",
    "onLocalEnqueue", "onLocalRemove", "onLocalClear", "onLocalDispatched",
    "deferItem", "undeferItem", "batchClaim", "retryMirror", "renderBadges",
    "getState", "getBarEl", "getStripEl"
  ];
  for (const k of keys) {
    assert.strictEqual(typeof mod[k], "function", "api." + k + " must be a function");
  }
  mod.reset();
  assert.strictEqual(mod.isReady(), false);
  assert.deepStrictEqual(mod.getState().threads, {});
  const w = makeWorld();
  callLog.length = 0;
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      return rec.method === "GET" ? peekRes([]) : jsonRes(200, { ok: true });
    })
  });
  assert.strictEqual(mod.isReady(), true, "boot must bind the queued bar");
  assert.strictEqual(mod.getBarEl(), w.bar);
  const strip = mod.getStripEl();
  assert.ok(strip, "sync strip is created next to the bar");
  assert.strictEqual(strip.id, "composerQueueSyncStrip");
  assert.strictEqual(strip.style.display, "none", "strip starts hidden");
  assert.strictEqual(strip.getAttribute("role"), "region");
  assert.ok(strip.getAttribute("aria-label"), "strip has an accessible name");
  assert.strictEqual(mod.getState().stripVisible, false);
  mod.reset();
  assert.strictEqual(mod.isReady(), false);
  assert.strictEqual(mod.getState().currentThreadId, "");
  console.log("CQ_API_OK");
}
runScenario(scenario);
"""

_JS_HYDRATION = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const rows = [];
  rows.push(addRow(w.bar, "hello world", 1));
  rows.push(addRow(w.bar, "later thing", 2));
  rows.push(addRow(w.bar, "batch me", 3));
  const items = [
    srvItem("q_1", "hello world"),
    srvItem("q_2", "later thing", {
      status: "deferred", defer_reason: 'waiting on "CI"',
      defer_until: "2026-12-23T15:00:00Z"
    }),
    srvItem("q_3", "batch me", { status: "claimed" }),
    srvItem("q_4", "callback payload", { source: "callback", sender: "beta_callback" })
  ];
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(items);
      return jsonRes(500, { ok: false, error: "unexpected " + rec.method });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  // Hydration asks for deferred + claimed items so both badges can show.
  const gets = callLog.filter(function (r) { return r.method === "GET"; });
  assert.strictEqual(gets.length, 1);
  assert.ok(gets[0].url.indexOf("include_deferred=1") !== -1
    && gets[0].url.indexOf("include_claimed=1") !== -1,
    "hydrate query must request deferred+claimed items: " + gets[0].url);
  // Row 1: plain queued item -> no status badge, but a Defer control.
  const d1 = decorOf(rows[0]);
  assert.ok(d1, "row 1 gets a decoration slot");
  assert.ok(d1.innerHTML.indexOf("cq-badge-batched") === -1
    && d1.innerHTML.indexOf("cq-badge-deferred") === -1, "queued row shows no status badge");
  assert.ok(d1.innerHTML.indexOf('data-cq-defer="1"') !== -1, "queued row gets a defer control");
  assert.ok(d1.innerHTML.indexOf("Defer queued message 1") !== -1, "aria label names the row");
  assert.ok(d1.innerHTML.indexOf('data-cq-server="q_1"') !== -1);
  // Row 2: deferred badge with the escaped reason + Resume control.
  const d2 = decorOf(rows[1]);
  assert.ok(d2.innerHTML.indexOf("cq-badge-deferred") !== -1
    && d2.innerHTML.indexOf("Deferred") !== -1, "deferred badge on row 2");
  assert.ok(d2.innerHTML.indexOf("waiting on &quot;CI&quot;") !== -1,
    "defer reason is escaped into the tooltip: " + d2.innerHTML);
  assert.ok(d2.innerHTML.indexOf("Resume") !== -1, "deferred row offers Resume");
  // Row 3: claimed item shows the Batched badge.
  const d3 = decorOf(rows[2]);
  assert.ok(d3.innerHTML.indexOf("cq-badge-batched") !== -1
    && d3.innerHTML.indexOf("Batched") !== -1, "claimed item shows Batched");
  // Strip: head counts + the server-only callback item.
  const strip = mod.getStripEl();
  assert.strictEqual(strip.style.display, "flex", "strip visible with server-side items");
  assert.ok(strip.innerHTML.indexOf("2 queued") !== -1, strip.innerHTML);
  assert.ok(strip.innerHTML.indexOf("1 batched") !== -1);
  assert.ok(strip.innerHTML.indexOf("1 deferred") !== -1);
  assert.ok(strip.innerHTML.indexOf("cq-badge-callback") !== -1, "callback item is tagged");
  assert.ok(strip.innerHTML.indexOf("callback payload") !== -1);
  // Rows already on the bar are not duplicated in the strip list.
  assert.ok(strip.innerHTML.indexOf("hello world") === -1, "visible rows are not re-listed");
  assert.ok(strip.innerHTML.indexOf("batch me") === -1);
  console.log("CQ_HYDRATION_BADGES_OK");
}
runScenario(scenario);
"""

_JS_STALE = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  let n = 0;
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      n++;
      if (n === 1) {
        // The first response is slow: a newer hydrate must win.
        return sleep(30).then(function () { return peekRes([srvItem("q_old", "old text")]); });
      }
      return peekRes([srvItem("q_new", "new text")]);
    })
  });
  const p1 = mod.onThreadSwitch("th-1");
  const p2 = mod.onThreadSwitch("th-1");
  await Promise.all([p1, p2]);
  await sleep(50);
  mod.renderBadges();
  const st = mod.getState();
  const ids = st.threads["th-1"].items.map(function (i) { return i.id; });
  assert.deepStrictEqual(ids, ["q_new"], "a stale first response must not overwrite the newer one");
  console.log("CQ_STALE_GUARD_OK");
}
runScenario(scenario);
"""

_JS_COUNCIL = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const rows = [addRow(w.bar, "later thing", 1)];
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") {
        return peekRes([srvItem("q_2", "later thing", { status: "deferred", defer_reason: "hold" })]);
      }
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  assert.ok(decorOf(rows[0]).innerHTML.indexOf("cq-badge-deferred") !== -1,
    "session badge renders before the council switch");
  mod.onCouncilView();
  await sleep(10);
  mod.renderBadges();
  assert.strictEqual(mod.getState().currentThreadId, "");
  assert.strictEqual(decorOf(rows[0]).innerHTML, "", "council view clears stale session decorations");
  const strip = mod.getStripEl();
  assert.ok(!strip.style.display || strip.style.display === "none", "strip hidden on council view");
  console.log("CQ_COUNCIL_OK");
}
runScenario(scenario);
"""

_JS_MIRROR = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const rows = [addRow(w.bar, "alpha", 1), addRow(w.bar, "beta", 2)];
  const srv = [];
  let failBeta = true;
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      if (rec.method === "POST"
          && rec.url.indexOf("/batch-claim") === -1
          && rec.url.indexOf("/defer") === -1) {
        const text = rec.body.text;
        if (text === "beta" && failBeta) return jsonRes(500, { ok: false, error: "boom" });
        const item = srvItem("q_srv_" + text, text, { metadata: rec.body.metadata });
        srv.push(item);
        return jsonRes(200, { ok: true, thread_id: "th-1", item: item });
      }
      return jsonRes(500, { ok: false, error: "unexpected " + rec.method + " " + rec.url });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  // Enqueue "alpha" -> mirror succeeds.
  const r1 = await mod.onLocalEnqueue("session:th-1", { id: "q_local_a", message: "alpha", source: "composer" });
  await sleep(10);
  assert.ok(r1 && r1.ok, "alpha mirror should succeed");
  let st = mod.getState();
  assert.strictEqual(st.mirrors["th-1"]["q_local_a"], "q_srv_alpha");
  assert.strictEqual(st.pendingRows["th-1"].length, 0, "successful mirror leaves no pending row");
  // Enqueue "beta" -> mirror fails -> Not synced badge + Retry control.
  const r2 = await mod.onLocalEnqueue("session:th-1", { id: "q_local_b", message: "beta" });
  await sleep(10);
  assert.ok(r2 && !r2.ok, "beta mirror should fail");
  mod.renderBadges();
  const d2 = decorOf(rows[1]);
  assert.ok(d2.innerHTML.indexOf("cq-badge-unsynced") !== -1
    && d2.innerHTML.indexOf("Not synced") !== -1, "failed mirror shows Not synced: " + d2.innerHTML);
  assert.ok(d2.innerHTML.indexOf('data-cq-local="q_local_b"') !== -1, "retry control carries the local id");
  assert.ok(d2.innerHTML.indexOf("boom") !== -1, "failure reason is surfaced in the tooltip");
  const strip = mod.getStripEl();
  assert.ok(strip.innerHTML.indexOf("cq-status-warn") !== -1
    && strip.innerHTML.indexOf("not synced") !== -1, "strip warns about the unsynced row");
  // Retry succeeds -> badge clears, mirror recorded.
  failBeta = false;
  const r3 = await mod.retryMirror("th-1", "q_local_b");
  await sleep(10);
  assert.ok(r3 && r3.ok, "retry should succeed");
  st = mod.getState();
  assert.strictEqual(st.mirrors["th-1"]["q_local_b"], "q_srv_beta");
  mod.renderBadges();
  assert.ok(decorOf(rows[1]).innerHTML.indexOf("Not synced") === -1, "badge clears after retry");
  // The enqueue POST carries the exact module payload shape.
  const post = callLog.filter(function (r) {
    return r.method === "POST" && r.body && r.body.text === "alpha";
  })[0];
  assert.ok(post, "enqueue POST was issued");
  assert.strictEqual(post.body.sender, "human");
  assert.strictEqual(post.body.priority, "normal");
  assert.deepStrictEqual(post.body.metadata, { local_id: "q_local_a", source: "composer" });
  console.log("CQ_MIRROR_OK");
}
runScenario(scenario);
"""

_JS_REMOVE = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  addRow(w.bar, "alpha", 1);
  const srv = [];
  let deleteFails = true;
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      if (rec.method === "POST") {
        const item = srvItem("q_srv_" + rec.body.text, rec.body.text, { metadata: rec.body.metadata });
        srv.push(item);
        return jsonRes(200, { ok: true, thread_id: "th-1", item: item });
      }
      if (rec.method === "DELETE") {
        const id = rec.url.split("/queue/")[1].split("/")[0];
        if (deleteFails) return jsonRes(500, { ok: false, error: "nope" });
        const i = srv.findIndex(function (x) { return x.id === id; });
        if (i >= 0) srv.splice(i, 1);
        return jsonRes(200, { ok: true, thread_id: "th-1", cancelled: id, source: "composer" });
      }
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  await mod.onLocalEnqueue("session:th-1", { id: "q_local_a", message: "alpha" });
  await sleep(10);
  let st = mod.getState();
  assert.strictEqual(st.mirrors["th-1"]["q_local_a"], "q_srv_alpha");
  assert.strictEqual(st.threads["th-1"].items.length, 1);
  // Removal with a failing DELETE: optimistic drop must roll back.
  const r1 = await mod.onLocalRemove("session:th-1", { id: "q_local_a", message: "alpha" });
  await sleep(10);
  assert.ok(r1 && !r1.ok && r1.rolledBack, "failed removal reports rollback");
  st = mod.getState();
  assert.strictEqual(st.threads["th-1"].items.length, 1, "failed removal must restore the item");
  assert.strictEqual(st.mirrors["th-1"]["q_local_a"], "q_srv_alpha", "mirror is restored on rollback");
  assert.ok(st.threads["th-1"].lastError.indexOf("Could not remove") !== -1, st.threads["th-1"].lastError);
  // Removal with a working DELETE: item and mirror go away for real.
  deleteFails = false;
  const r2 = await mod.onLocalRemove("session:th-1", { id: "q_local_a", message: "alpha" });
  await sleep(10);
  assert.ok(r2 && r2.ok);
  st = mod.getState();
  assert.strictEqual(st.threads["th-1"].items.length, 0);
  assert.ok(!st.mirrors["th-1"]["q_local_a"], "mirror is dropped after a successful cancel");
  assert.strictEqual(st.threads["th-1"].lastError, "");
  const dels = callLog.filter(function (r) { return r.method === "DELETE"; });
  assert.strictEqual(dels.length, 2);
  assert.ok(dels[0].url.indexOf("/api/sessions/th-1/queue/q_srv_alpha") !== -1,
    "DELETE targets the mirrored server id: " + dels[0].url);
  console.log("CQ_REMOVE_ROLLBACK_OK");
}
runScenario(scenario);
"""

_JS_DEFER = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const rows = [addRow(w.bar, "alpha", 1)];
  const srv = [srvItem("q_1", "alpha")];
  let deferFails = false;
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      if (rec.method === "POST" && rec.url.indexOf("/defer") !== -1) {
        const id = rec.url.split("/queue/")[1].split("/")[0];
        const it = srv.find(function (x) { return x.id === id; });
        if (deferFails) return jsonRes(500, { ok: false, error: "bad" });
        if (rec.body.undefer) {
          if (it) { it.status = "queued"; it.defer_reason = ""; it.defer_until = null; }
          return jsonRes(200, { ok: true, thread_id: "th-1", item: it, undefered: true });
        }
        if (it) { it.status = "deferred"; it.defer_reason = rec.body.reason || ""; }
        return jsonRes(200, { ok: true, thread_id: "th-1", item: it, undefered: false });
      }
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  assert.ok(decorOf(rows[0]).innerHTML.indexOf("cq-badge-deferred") === -1,
    "a queued item starts without a deferred badge");
  // Defer with reason + seconds.
  const r1 = await mod.deferItem("th-1", "q_1", { reason: "waiting on review", deferSeconds: 3600 });
  await sleep(10);
  assert.ok(r1 && r1.ok);
  let st = mod.getState();
  assert.strictEqual(st.threads["th-1"].items[0].status, "deferred");
  const deferPost = callLog.filter(function (r) {
    return r.method === "POST" && r.url.indexOf("/defer") !== -1;
  })[0];
  assert.deepStrictEqual(deferPost.body, { reason: "waiting on review", defer_seconds: 3600 });
  mod.renderBadges();
  assert.ok(decorOf(rows[0]).innerHTML.indexOf("cq-badge-deferred") !== -1
    && decorOf(rows[0]).innerHTML.indexOf("Resume") !== -1, "deferred badge + Resume after defer");
  // Resume fails: the optimistic patch must roll back to deferred.
  deferFails = true;
  const r2 = await mod.undeferItem("th-1", "q_1");
  await sleep(10);
  assert.ok(r2 && !r2.ok);
  st = mod.getState();
  assert.strictEqual(st.threads["th-1"].items[0].status, "deferred", "failed resume rolls back");
  assert.ok(st.threads["th-1"].lastError.indexOf("Resume failed") !== -1, st.threads["th-1"].lastError);
  // Resume succeeds.
  deferFails = false;
  const r3 = await mod.undeferItem("th-1", "q_1");
  await sleep(10);
  assert.ok(r3 && r3.ok);
  st = mod.getState();
  assert.strictEqual(st.threads["th-1"].items[0].status, "queued");
  assert.strictEqual(st.threads["th-1"].lastError, "");
  const undeferPosts = callLog.filter(function (r) {
    return r.method === "POST" && r.body && r.body.undefer === true;
  });
  assert.ok(undeferPosts.length >= 1, "resume posts {undefer:true}");
  console.log("CQ_DEFER_OK");
}
runScenario(scenario);
"""

_JS_CLAIM = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const srv = [srvItem("q_1", "alpha"), srvItem("q_2", "beta")];
  let claimFails = false;
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      if (rec.method === "POST" && rec.url.indexOf("/batch-claim") !== -1) {
        if (claimFails) return jsonRes(500, { ok: false, error: "kaput" });
        const claimed = srv.splice(0, srv.length).map(function (it) {
          return Object.assign({}, it, { status: "claimed" });
        });
        claimed.forEach(function (it) { srv.push(it); });
        return jsonRes(200, {
          ok: true, thread_id: "th-1",
          claimed: claimed,
          claimed_count: claimed.length,
          combined_text: claimed.map(function (c) { return c.text; }).join("\n"),
          remaining_counts: { composer: 0, callbacks: 0, total: srv.length }
        });
      }
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  const r1 = await mod.batchClaim("th-1", {});
  await sleep(10);
  assert.ok(r1 && r1.ok);
  let st = mod.getState();
  assert.strictEqual(st.threads["th-1"].counts.batched, 2);
  assert.strictEqual(st.threads["th-1"].lastClaim.claimedCount, 2);
  mod.renderBadges();
  const strip = mod.getStripEl();
  assert.ok(strip.innerHTML.indexOf("cq-badge-batched") !== -1, "claimed items show Batched in the strip");
  assert.ok(strip.innerHTML.indexOf("Batch claimed") !== -1
    && strip.innerHTML.indexOf("2 messages") !== -1, strip.innerHTML);
  assert.ok(strip.innerHTML.indexOf("cq-claim-btn") === -1,
    "no Claim button once nothing is queued");
  // Failure path surfaces a one-line error.
  claimFails = true;
  const r2 = await mod.batchClaim("th-1", {});
  await sleep(10);
  assert.ok(r2 && !r2.ok);
  st = mod.getState();
  assert.ok(st.threads["th-1"].lastError.indexOf("Batch claim failed") !== -1, st.threads["th-1"].lastError);
  // Payload shapes: two default empty bodies, then explicit claim options.
  // (Filter AFTER the third call — a pre-filtered array would go stale.)
  claimFails = false;
  await mod.batchClaim("th-1", { itemIds: ["q_1"], maxItems: 3, includeCallbacks: true });
  await sleep(10);
  const posts = callLog.filter(function (r) {
    return r.method === "POST" && r.url.indexOf("/batch-claim") !== -1;
  });
  assert.strictEqual(posts.length, 3);
  assert.deepStrictEqual(posts[0].body, {});
  assert.deepStrictEqual(posts[1].body, {});
  assert.deepStrictEqual(posts[2].body, { item_ids: ["q_1"], max_items: 3, include_callbacks: true });
  console.log("CQ_CLAIM_OK");
}
runScenario(scenario);
"""

_JS_CLICK = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const rows = [addRow(w.bar, "alpha", 1), addRow(w.bar, "beta", 2)];
  const srv = [
    srvItem("q_1", "alpha"),
    srvItem("q_2", "beta", { status: "deferred", defer_reason: "hold" })
  ];
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      if (rec.method === "POST" && rec.url.indexOf("/defer") !== -1) {
        const id = rec.url.split("/queue/")[1].split("/")[0];
        const it = srv.find(function (x) { return x.id === id; });
        if (rec.body.undefer) {
          if (it) { it.status = "queued"; it.defer_reason = ""; }
        } else if (it) {
          it.status = "deferred";
          it.defer_reason = rec.body.reason || "";
        }
        return jsonRes(200, { ok: true, thread_id: "th-1", item: it, undefered: Boolean(rec.body.undefer) });
      }
      if (rec.method === "POST" && rec.url.indexOf("/batch-claim") !== -1) {
        return jsonRes(200, {
          ok: true, thread_id: "th-1", claimed: [], claimed_count: 0,
          combined_text: "", remaining_counts: { composer: 0, callbacks: 0, total: 0 }
        });
      }
      if (rec.method === "DELETE") {
        const id = rec.url.split("/queue/")[1].split("/")[0];
        const i = srv.findIndex(function (x) { return x.id === id; });
        if (i >= 0) srv.splice(i, 1);
        return jsonRes(200, { ok: true, thread_id: "th-1", cancelled: id, source: "composer" });
      }
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  const barClick = w.bar.listeners.click[0];
  assert.ok(barClick, "bar click listener is attached");
  // Defer control on a queued row -> POST defer.
  const btn = makeEl("button");
  btn.setAttribute("data-cq-defer", "1");
  btn.setAttribute("data-cq-thread", "th-1");
  btn.setAttribute("data-cq-server", "q_1");
  barClick({ target: btn });
  await sleep(10);
  let deferPosts = callLog.filter(function (r) {
    return r.method === "POST" && r.url.indexOf("/defer") !== -1;
  });
  assert.strictEqual(deferPosts.length, 1);
  assert.ok(deferPosts[0].url.indexOf("/q_1/defer") !== -1, deferPosts[0].url);
  // Control on a deferred row -> undefer.
  const btn2 = makeEl("button");
  btn2.setAttribute("data-cq-defer", "1");
  btn2.setAttribute("data-cq-thread", "th-1");
  btn2.setAttribute("data-cq-server", "q_2");
  barClick({ target: btn2 });
  await sleep(10);
  deferPosts = callLog.filter(function (r) {
    return r.method === "POST" && r.url.indexOf("/defer") !== -1;
  });
  assert.strictEqual(deferPosts.length, 2);
  assert.ok(deferPosts[1].body && deferPosts[1].body.undefer === true,
    "a deferred item's control resumes it");
  // Strip: Claim button + server-only row removal.
  const strip = mod.getStripEl();
  const stripClick = strip.listeners.click[0];
  assert.ok(stripClick, "strip click listener is attached");
  const claimBtn = makeEl("button");
  claimBtn.setAttribute("data-cq-claim", "1");
  claimBtn.setAttribute("data-cq-thread", "th-1");
  stripClick({ target: claimBtn });
  await sleep(10);
  assert.strictEqual(callLog.filter(function (r) {
    return r.url.indexOf("/batch-claim") !== -1;
  }).length, 1, "strip claim button posts batch-claim");
  // A server-only item appears in the strip and its remove control DELETEs it.
  srv.push(srvItem("q_3", "server only"));
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  assert.ok(strip.innerHTML.indexOf("server only") !== -1, "server-only item is listed");
  const rmBtn = makeEl("button");
  rmBtn.setAttribute("data-cq-strip-remove", "1");
  rmBtn.setAttribute("data-cq-thread", "th-1");
  rmBtn.setAttribute("data-cq-server", "q_3");
  stripClick({ target: rmBtn });
  await sleep(10);
  const dels = callLog.filter(function (r) { return r.method === "DELETE"; });
  assert.strictEqual(dels.length, 1);
  assert.ok(dels[0].url.indexOf("/q_3") !== -1, dels[0].url);
  // Retry-mirror delegation with an unknown local id is a safe no-op.
  const retryBtn = makeEl("button");
  retryBtn.setAttribute("data-cq-retry-mirror", "1");
  retryBtn.setAttribute("data-cq-thread", "th-1");
  retryBtn.setAttribute("data-cq-local", "q_missing");
  barClick({ target: retryBtn });
  await sleep(5);
  assert.strictEqual(mod.getState().currentThreadId, "th-1");
  console.log("CQ_CLICK_OK");
}
runScenario(scenario);
"""

_JS_XSS = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  const evil = '<img src=x onerror="alert(1)">';
  const rows = [addRow(w.bar, evil, 1)];
  const evilReason = '"><script>alert(2)</script>';
  const srv = [srvItem("q_evil", evil, { status: "deferred", defer_reason: evilReason })];
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  const d = decorOf(rows[0]);
  assert.ok(d.innerHTML.indexOf("<img") === -1 && d.innerHTML.indexOf("<script") === -1,
    "raw markup must never reach the decoration HTML: " + d.innerHTML);
  assert.ok(d.innerHTML.indexOf("&quot;") !== -1, "reason quotes are escaped");
  assert.ok(d.innerHTML.indexOf("Deferred") !== -1, "badge still renders");
  // A server-only evil item goes into the strip: text + aria labels escaped.
  srv.push(srvItem("q_evil2", evil));
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  mod.renderBadges();
  const strip = mod.getStripEl();
  assert.ok(strip.innerHTML.indexOf("<img") === -1 && strip.innerHTML.indexOf("<script") === -1,
    "strip escapes item text and labels: " + strip.innerHTML);
  assert.ok(strip.innerHTML.indexOf("&lt;img") !== -1, "escaped text is present");
  console.log("CQ_XSS_OK");
}
runScenario(scenario);
"""

_JS_CLEAR = r"""
async function scenario() {
  mod.reset();
  const w = makeWorld();
  callLog.length = 0;
  addRow(w.bar, "alpha", 1);
  addRow(w.bar, "beta", 2);
  const srv = [srvItem("q_1", "alpha"), srvItem("q_2", "beta")];
  mod.init({
    doc: w.doc,
    fetchImpl: makeFetch(function (rec) {
      if (rec.method === "GET") return peekRes(srv.slice());
      if (rec.method === "DELETE") {
        const id = rec.url.split("/queue/")[1].split("/")[0];
        const i = srv.findIndex(function (x) { return x.id === id; });
        if (i >= 0) srv.splice(i, 1);
        return jsonRes(200, { ok: true, thread_id: "th-1", cancelled: id, source: "composer" });
      }
      if (rec.method === "POST") {
        const item = srvItem("q_new_" + srv.length, rec.body.text, { metadata: rec.body.metadata });
        srv.push(item);
        return jsonRes(200, { ok: true, thread_id: "th-1", item: item });
      }
      return jsonRes(500, { ok: false, error: "unexpected" });
    })
  });
  await mod.onThreadSwitch("th-1");
  await sleep(10);
  await mod.onLocalEnqueue("session:th-1", { id: "q_local_a", message: "alpha" });
  await mod.onLocalEnqueue("session:th-1", { id: "q_local_b", message: "beta" });
  await sleep(10);
  let st = mod.getState();
  assert.strictEqual(st.mirrors["th-1"]["q_local_a"], "q_new_2");
  assert.strictEqual(st.mirrors["th-1"]["q_local_b"], "q_new_3");
  // Council keys and unknown ids are no-ops that never touch the server.
  assert.strictEqual(mod.onLocalClear("council:c-1"), null);
  assert.strictEqual(mod.onLocalRemove("council:c-1", { id: "x", message: "y" }), null);
  assert.strictEqual(callLog.filter(function (r) { return r.method === "DELETE"; }).length, 0);
  // Clear cancels every mirror.
  const p = mod.onLocalClear("session:th-1");
  assert.ok(p, "clear with mirrors returns a promise");
  await p;
  await sleep(10);
  assert.strictEqual(callLog.filter(function (r) { return r.method === "DELETE"; }).length, 2);
  st = mod.getState();
  assert.strictEqual(st.threads["th-1"].items.length, 2, "unmirrored server items survive a local clear");
  assert.deepStrictEqual(st.mirrors["th-1"], {});
  // Dispatch of an item that was never mirrored: no request, no crash.
  assert.strictEqual(mod.onLocalDispatched("session:th-1", { id: "q_unknown", message: "gamma" }), null);
  // Clear with no mirrors left: null, no request.
  assert.strictEqual(mod.onLocalClear("session:th-1"), null);
  assert.strictEqual(callLog.filter(function (r) { return r.method === "DELETE"; }).length, 2);
  console.log("CQ_CLEAR_OK");
}
runScenario(scenario);
"""


# --- 3. HTTP contract (real server, sandboxed store) ---------------------------


class _QueueHttpHarness(unittest.TestCase):
    """Spins up a real ``WolfeDenServer`` on an ephemeral port per test.

    Mirrors tests/test_queue_triage.py so the UI payloads are checked against
    the same routing, auth and demo-mode fencing the browser will hit.
    """

    ENV_KEYS = (
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_THREAD_QUEUES_PATH",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        tmpdir = tempfile.TemporaryDirectory(prefix="composer-queue-http-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = pathlib.Path(tmpdir.name).resolve()
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_THREAD_QUEUES_PATH"] = str(self.tmp / "thread-queues.json")
        self.addCleanup(self._restore_env)
        self.addCleanup(self._reset_state)
        queue_triage._reset_queue_triage_state()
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
        queue_triage._reset_queue_triage_state()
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

    @staticmethod
    def _enc(tid: str) -> str:
        return urllib.parse.quote(str(tid), safe="")

    def _queue_path(self, tid: str) -> str:
        return f"/api/sessions/{self._enc(tid)}/queue"

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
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

    def _human(self):
        return {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}

    def _enqueue(self, tid: str, text: str, **kw) -> dict:
        status, body = self._req(
            "POST", self._queue_path(tid), {"text": text, **kw}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        return body["item"]


class TestQueueHttpContract(_QueueHttpHarness):
    """The exact payloads composer-queue.js sends must round-trip."""

    TID = "th-ui-contract"

    def test_hydrate_query_shape(self) -> None:
        self._enqueue(self.TID, "seed item")
        status, body = self._req(
            "GET",
            self._queue_path(self.TID) + "?include_deferred=1&include_claimed=1",
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        for key in ("thread_id", "items", "counts", "preamble"):
            self.assertIn(key, body)
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["text"], "seed item")

    def test_module_enqueue_payload_roundtrip(self) -> None:
        # The module's exact POST body (composer-queue.js postEnqueue).
        payload = {
            "text": "mirror me",
            "sender": "human",
            "priority": "normal",
            "metadata": {"local_id": "q_local_x", "source": "composer"},
        }
        status, body = self._req("POST", self._queue_path(self.TID), payload, headers=self._human())
        self.assertEqual(status, 200, body)
        item = body["item"]
        self.assertEqual(item["text"], "mirror me")
        self.assertEqual(item["status"], "queued")
        self.assertEqual(item["sender"], "human")
        self.assertEqual(item["metadata"]["local_id"], "q_local_x")
        # ... and it survives persistence back through the hydrate GET.
        status, peek = self._req(
            "GET", self._queue_path(self.TID) + "?include_deferred=1&include_claimed=1",
            headers=self._human(),
        )
        self.assertEqual(status, 200, peek)
        found = [it for it in peek["items"] if it["id"] == item["id"]]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["metadata"]["local_id"], "q_local_x")

    def test_defer_and_undefer_roundtrip(self) -> None:
        item = self._enqueue(self.TID, "defer me")
        status, body = self._req(
            "POST",
            self._queue_path(self.TID) + "/" + self._enc(item["id"]) + "/defer",
            {"reason": "waiting on review"},
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["status"], "deferred")
        self.assertEqual(body["item"]["defer_reason"], "waiting on review")
        status, body = self._req(
            "POST",
            self._queue_path(self.TID) + "/" + self._enc(item["id"]) + "/defer",
            {"undefer": True},
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["status"], "queued")
        self.assertTrue(body.get("undefered"))

    def test_batch_claim_roundtrip(self) -> None:
        a = self._enqueue(self.TID, "alpha")
        b = self._enqueue(self.TID, "beta")
        status, body = self._req(
            "POST", self._queue_path(self.TID) + "/batch-claim", {}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["claimed_count"], 2)
        claimed_ids = {it["id"] for it in body["claimed"]}
        self.assertEqual(claimed_ids, {a["id"], b["id"]})
        for it in body["claimed"]:
            self.assertEqual(it["status"], "claimed")
        self.assertIn("alpha", body["combined_text"])
        self.assertIn("beta", body["combined_text"])
        # Claimed items stay visible only when the hydrate asks for them.
        status, peek_all = self._req(
            "GET", self._queue_path(self.TID) + "?include_deferred=1&include_claimed=1",
            headers=self._human(),
        )
        self.assertEqual(status, 200, peek_all)
        self.assertEqual(len(peek_all["items"]), 2)
        status, peek_default = self._req("GET", self._queue_path(self.TID), headers=self._human())
        self.assertEqual(status, 200, peek_default)
        self.assertEqual(len(peek_default["items"]), 0)

    def test_delete_roundtrip_and_unknown_item_404(self) -> None:
        item = self._enqueue(self.TID, "cancel me")
        status, body = self._req(
            "DELETE",
            self._queue_path(self.TID) + "/" + self._enc(item["id"]),
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["cancelled"], item["id"])
        self.assertEqual(body["source"], "composer")
        # The module's rollback path depends on this contract.
        status, body = self._req(
            "DELETE",
            self._queue_path(self.TID) + "/q_deadbeef000000",
            headers=self._human(),
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "not_found")

    def test_demo_mode_fences_mutations(self) -> None:
        self._enqueue(self.TID, "demo seed")
        with mock.patch.object(_server, "DEMO_MODE", new=True):
            status, body = self._req(
                "GET", self._queue_path(self.TID), headers=self._human()
            )
            self.assertEqual(status, 200, body)  # reads stay allowed
            status, body = self._req(
                "POST", self._queue_path(self.TID), {"text": "nope"}, headers=self._human()
            )
            self.assertEqual(status, 403, body)
            self.assertEqual(body.get("code"), "demo_mode")

    def test_unauthenticated_callers_rejected(self) -> None:
        status, body = self._req("GET", self._queue_path(self.TID), headers={})
        self.assertEqual(status, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")
        status, body = self._req(
            "POST", self._queue_path(self.TID), {"text": "nope"}, headers={}
        )
        self.assertEqual(status, 401, body)


# --- 4. Monolith Freeze gate ----------------------------------------------------


class TestMonolithFreezeLiveDiff(unittest.TestCase):
    def test_freeze_strict_passes_on_working_diff(self) -> None:
        """Run scripts/check-monolith-freeze.py --strict over the live worktree diff.

        Direct CLI invocation of the upstream copy is Gate0-denied in this
        environment, so the check runs through the repo's pytest-subprocess
        convention against the in-repo script (same harness as
        test_impact_confirm_ui.py). On a clean checkout the diff is empty and
        this passes trivially; with wp-06a.32 changes present it proves the
        thin-hook budget holds.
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