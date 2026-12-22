#!/usr/bin/env python3
"""Hermetic unit + Playwright (Dark & Light) regression tests for Bead wp-06a.5.

Side Companion chat flicker, wholesale DOM teardown on polls, scroll-jump yank:
1. Static invariants: patch-only render path for a mounted same-sideId shell
   (renderedShellKey + sideShellMounted), keyed incremental stream rendering
   (data-msg-index + content signatures), wp-e3l.18 no-yank scroll controller
   wiring on .side-thread-stream, signature-guarded Favorites rail, and
   ``node --check`` across all inline scripts.
2. Pure JS functions executed verbatim in Node.js (no DOM):
   sideMsgContentSig, sideMsgStructOf, sideScrollBatchEntries, sideBannerSig.
3. Simulated DOM execution in Node.js: renderSideMessagesIntoStream
   incremental append (node identity preserved), trailing-content patch,
   trailing struct-mismatch replacement, mid-stream divergence rebuild,
   80-message window slide, empty-state insert-once, corrupted-keys rebuild.
4. Hermetic Playwright Chromium E2E tests in BOTH Dark & Light themes:
   - multiple Side SSE polls with ZERO wholesale teardown: the
     .side-thread-stream, .side-composer-input, first .side-msg node and the
     Favorites rail chip keep strict === identity, DOM markers survive, and
     draft text plus focus survive every poll;
   - zero-yank: scrolling up then receiving tall incoming messages leaves
     scrollTop untouched (within 2px) across repeated polls;
   - the persistent New reply pill becomes visible with the right count in
     both themes, anchors the batch top (16px pad) on click, and clears.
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

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

MARKER_HELPERS = "// --- Favorite Threads & Side View Pure Helpers (wp-e3l.16) ---"
MARKER_CTL = "// --- Favorite Threads & Side View Controller & Wiring (wp-e3l.16) ---"
MARKER_CTL_END = "// --- End Favorite Threads & Side View Controller & Wiring (wp-e3l.16) ---"

def _extract_function(html: str, name: str) -> str:
    """Extract a 2-space-indented function declaration by brace matching."""
    m = re.search(r"^  function " + re.escape(name) + r"\(", html, re.M)
    if not m:
        raise AssertionError("function not found in index.html: " + name)
    start = m.start()
    depth = 0
    i = html.index("{", m.end())
    while i < len(html):
        c = html[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
        i += 1
    raise AssertionError("unbalanced braces in function: " + name)


def _run_node(script_text: str, filename: str = "test_wp_06a_5.js") -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wp-06a-5-node-", ignore_cleanup_errors=True) as td:
        script_path = pathlib.Path(td) / filename
        script_path.write_text(script_text, encoding="utf-8", newline="\n")
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

class TestSideCompanionNoFlickerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_file_hygiene_and_node_check(self) -> None:
        bom = bytes([0xEF, 0xBB, 0xBF])
        self.assertFalse(self.raw.startswith(bom), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(bytes([13, 10]), self.raw, "index.html must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available on PATH")
        scripts = re.findall("<script[^>]*>" + "(.*?)" + "</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        sep = chr(10) + ";" + chr(10)
        combined = sep.join(scripts)
        with tempfile.TemporaryDirectory(prefix="wp-06a-5-check-", ignore_cleanup_errors=True) as td:
            p = pathlib.Path(td) / "inline_scripts.js"
            p.write_text(combined, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, "node --check failed:" + chr(10) + proc.stderr)

    def test_patch_path_invariants(self) -> None:
        html = self.html
        # Root cause 1: a mounted same-sideId shell is patched, never re-wiped.
        self.assertIn("function sideShellMounted(cont, sideId)", html)
        self.assertIn('if (cont.dataset.renderedShellKey === shellKey && sideShellMounted(cont, sideId)) {', html)
        self.assertIn('const shellKey = "thread:" + sideId;', html)
        self.assertIn("cont.dataset.renderedShellKey = shellKey;", html)
        self.assertIn("delete cont.dataset.sideBannerSig;", html)
        self.assertIn("function setSideBanners(cont, bannersHtml, bannerSig)", html)
        self.assertIn('(cont.dataset.sideBannerSig || "") === bannerSig', html)

    def test_incremental_stream_invariants(self) -> None:
        html = self.html
        # Root cause 2: keyed incremental rendering with content signatures.
        self.assertIn("let sideMsgRenderState = null;", html)
        self.assertIn("function renderSideMessagesIntoStream(streamEl, items, meta)", html)
        self.assertIn("function rebuildSideStreamDOM(streamEl, recent, firstIdx, titleFallback)", html)
        self.assertIn("data-msg-index", html)
        self.assertIn("streamEl.children.length === st.count", html)
        self.assertIn("firstIdx >= st.firstIdx", html)
        self.assertIn("if (recent.length < st.count)", html)
        self.assertIn("if (i !== st.count - 1) { diverged = true; break; }", html)

    def test_scroll_guard_invariants(self) -> None:
        html = self.html
        # Root cause 3: the wp-e3l.18 no-yank controller owns the Side stream pill.
        self.assertIn("let sideMsgScroll = null;", html)
        self.assertIn("sideMsgScroll = createNewMessageScrollController({", html)
        self.assertIn("sideMsgScroll.init();", html)
        self.assertIn("function destroySideScrollController()", html)
        self.assertIn("function applySideStreamScroll(streamEl, appended, opts, prevScrollTop, prevAtBottom)", html)
        self.assertIn('data-side-act="scroll-new"', html)
        self.assertIn("side-new-msg-pill-text", html)
        self.assertIn("side-new-msg-pill-count", html)
        self.assertIn("overflow-anchor: none;", html)

    def test_rail_signature_invariants(self) -> None:
        html = self.html
        # Root cause 4: signature-guarded rail, run at most once per poll.
        self.assertIn('let sideFavRailSig = "";', html)
        self.assertIn("if (railSig === sideFavRailSig) return;", html)
        self.assertIn("sideFavRailSig = railSig;", html)
        self.assertIn("renderSideCompanionPanel({ skipRail: true });", html)

    def test_wp06a5_code_lives_inside_ctl_block(self) -> None:
        ctl_start = self.html.index(MARKER_CTL)
        ctl_end = self.html.index(MARKER_CTL_END)
        for probe in (
            "function sideShellMounted(cont, sideId)",
            "function renderSideMessagesIntoStream(streamEl, items, meta)",
            "function applySideStreamScroll(",
            "function mountSideEmptyPanel(",
            "function wireSideBannerButtons(cont)",
            "let sideFavRailSig",
            "let sideMsgRenderState = null;",
        ):
            i = self.html.index(probe)
            self.assertGreater(i, ctl_start, probe)
            self.assertLess(i, ctl_end, probe)

_JS_NODE_PREAMBLE = r"""
"use strict";
const assert = require("assert");

// ---- Minimal DOM mock: only the surface the extracted wp-06a.5 code touches ----
function unesc(s) {
  return String(s)
    .replace(/&#9881;/g, "⚙")
    .replace(/&#(\d+);/g, function (m, d) { return String.fromCharCode(parseInt(d, 10)); })
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
}

function descendants(node) {
  const out = [];
  (function walk(n) {
    for (const c of n._children) { out.push(c); walk(c); }
  })(node);
  return out;
}

function queryIn(root, sel) {
  const all = descendants(root);
  if (sel.charAt(0) === ".") {
    const cls = sel.slice(1);
    for (const n of all) { if (n.classList.contains(cls)) return n; }
    return null;
  }
  const tag = sel.toUpperCase();
  for (const n of all) { if (n.tagName === tag) return n; }
  return null;
}
"""

_JS_NODE_MOCKS2A = r"""
function hasCls(node, c) {
  const parts = String(node.className == null ? "" : node.className).split(" ");
  return parts.indexOf(c) !== -1;
}

function firstOf(arr) {
  if (!arr.length) return null;
  return arr[0];
}
"""

_JS_NODE_MOCKS2B = r"""
function mkEl(tag, className, opts) {
  if (opts == null) opts = {};
  const node = {
    tagName: String(tag == null ? "div" : tag).toUpperCase(),
    className: String(className == null ? "" : className),
    _attrs: {},
    _children: [],
    _innerHTML: "",
    _parse: Boolean(opts.parse),
    textContent: "",
    style: {},
    parent: null,
"""

_JS_NODE_MOCKS2C = r"""
    classList: {
      contains: function (c) { return hasCls(node, c); },
    },
    getAttribute: function (name) {
      if (name in this._attrs) return this._attrs[name];
      return null;
    },
    setAttribute: function (name, value) { this._attrs[name] = String(value); },
    appendChild: function (child) { child.parent = this; this._children.push(child); return child; },
    removeChild: function (child) {
      const i = this._children.indexOf(child);
      if (i !== -1) this._children.splice(i, 1);
      child.parent = null;
      return child;
    },
"""

_JS_NODE_MOCKS2D = r"""
    replaceChild: function (newChild, oldChild) {
      const i = this._children.indexOf(oldChild);
      if (i === -1) throw new Error("replaceChild: node not found");
      newChild.parent = this;
      this._children[i] = newChild;
      oldChild.parent = null;
      return oldChild;
    },
    remove: function () { if (this.parent != null) this.parent.removeChild(this); },
    querySelector: function (sel) { return queryIn(this, sel); },
  };
  Object.defineProperty(node, "innerHTML", {
    get: function () { return this._innerHTML; },
    set: function (html) {
      this._innerHTML = String(html);
      if (this._parse) {
        this._children = parseTopLevelDivs(this._innerHTML);
        for (const c of this._children) c.parent = this;
      }
    },
  });
  Object.defineProperty(node, "children", { get: function () { return this._children; } });
  Object.defineProperty(node, "firstChild", { get: function () { return firstOf(this._children); } });
  return node;
}
"""

_JS_NODE_MOCKS3A = r"""
const Q = String.fromCharCode(34);

function between(html, startTag, endTag) {
  const s = html.indexOf(startTag);
  if (s === -1) return null;
  const from = s + startTag.length;
  const e = html.indexOf(endTag, from);
  if (e === -1) return null;
  return html.slice(from, e);
}

function parseTopLevelDivs(html) {
  const out = [];
  let cursor = 0;
  while (cursor < html.length) {
    const openRe = /<div\b[^>]*>/g;
    openRe.lastIndex = cursor;
    const open = openRe.exec(html);
    if (open == null) break;
    const tagRe = /<\/?div\b/g;
    tagRe.lastIndex = openRe.lastIndex;
    let depth = 1;
    let end = -1;
    let t;
    while ((t = tagRe.exec(html)) !== null) {
      if (t[0] === "</div") {
        depth -= 1;
        if (depth === 0) { end = t.index; break; }
      } else {
        depth += 1;
      }
    }
    if (end === -1) break;
    const clsM = /class="([^"]*)"/.exec(open[0]);
    const node = mkEl("div", clsM == null ? "" : clsM[1]);
    const attrRe = /([a-zA-Z-]+)="([^"]*)"/g;
    let a;
    while ((a = attrRe.exec(open[0])) !== null) node._attrs[a[1]] = a[2];
    parseInner(node, html.slice(openRe.lastIndex, end));
    out.push(node);
    cursor = end + 6;
  }
  return out;
}
"""

_JS_NODE_MOCKS3B = r"""
function parseInner(node, inner) {
  const headOpen = "<div class=" + Q + "side-msg-head" + Q + ">";
  const headInner = between(inner, headOpen, "</div>");
  if (headInner != null) {
    const head = mkEl("div", "side-msg-head");
    const strongTxt = between(headInner, "<strong>", "</strong>");
    if (strongTxt != null) {
      const s = mkEl("strong", "");
      s.textContent = unesc(strongTxt);
      head.appendChild(s);
    }
    const spanTxt = between(headInner, "<span>", "</span>");
    if (spanTxt != null) {
      const s = mkEl("span", "");
      s.textContent = unesc(spanTxt);
      head.appendChild(s);
    }
    node.appendChild(head);
  }
  const bodyOpen = "<div class=" + Q + "side-msg-body" + Q + ">";
  const bodyIdx = inner.indexOf(bodyOpen);
  if (bodyIdx !== -1) {
    const body = mkEl("div", "side-msg-body");
    body._innerHTML = inner.slice(bodyIdx + bodyOpen.length, inner.lastIndexOf("</div>"));
    node.appendChild(body);
    return;
  }
  const spanIdx = inner.indexOf("<span>");
  if (spanIdx !== -1) {
    const s = mkEl("span", "");
    s.textContent = unesc(inner.slice(spanIdx + 6, inner.lastIndexOf("</span>")));
    node.appendChild(s);
  }
}

const document = {
  createElement: function (tag) {
    if (String(tag).toLowerCase() === "template") {
      const tpl = { content: null };
      Object.defineProperty(tpl, "innerHTML", {
        get: function () { return tpl._html == null ? "" : tpl._html; },
        set: function (html) {
          tpl._html = String(html);
          tpl.content = { firstElementChild: firstOf(parseTopLevelDivs(tpl._html)) };
        },
      });
      return tpl;
    }
    return mkEl(tag, "");
  },
};

function esc(s) {
  let out = String(s == null ? "" : s);
  out = out.split("&").join("&amp;");
  out = out.split("<").join("&lt;");
  out = out.split(">").join("&gt;");
  return out;
}

function fmtLocalMessageTime(ts) { return String(ts == null ? "" : ts); }

function displayTitleFor(m) {
  if (m == null) return "Assistant";
  if (m.display_title != null) return String(m.display_title);
  if (m.label != null) return String(m.label);
  if (m.id != null) return String(m.id);
  return "Assistant";
}

// renderMarkdown stays undefined on purpose: sideMsgBodyHtml takes the esc() path.
let sideMsgRenderState = null;
"""

_JS_NODE_TESTS_1A = r"""
// ---- Pure function tests (extracted verbatim from index.html) ----
const META = { display_title: "Alpha Companion", id: "harness:alpha-fav" };
const TITLE = displayTitleFor(META);
assert.strictEqual(TITLE, "Alpha Companion");

// sideMsgContentSig: identical content -> identical signature
const mA = { kind: "assistant", text: "hello", timestamp: "t1" };
const mB = { kind: "assistant", text: "hello", timestamp: "t1" };
assert.strictEqual(sideMsgContentSig(mA, TITLE), sideMsgContentSig(mB, TITLE));
// text / timestamp / kind / sender changes -> different signatures
assert.notStrictEqual(sideMsgContentSig({ kind: "assistant", text: "hello!", timestamp: "t1" }, TITLE), sideMsgContentSig(mA, TITLE));
assert.notStrictEqual(sideMsgContentSig({ kind: "assistant", text: "hello", timestamp: "t2" }, TITLE), sideMsgContentSig(mA, TITLE));
assert.notStrictEqual(sideMsgContentSig({ kind: "user", text: "hello", timestamp: "t1" }, TITLE), sideMsgContentSig(mA, TITLE));
assert.notStrictEqual(sideMsgContentSig({ kind: "user", sender: "A", text: "hello", timestamp: "t1" }, TITLE), sideMsgContentSig({ kind: "user", sender: "B", text: "hello", timestamp: "t1" }, TITLE));
// null text/timestamp normalize to empty
assert.strictEqual(sideMsgContentSig({ kind: "assistant", text: null, timestamp: null }, TITLE), sideMsgContentSig({ kind: "assistant", text: "", timestamp: "" }, TITLE));

// sideMsgStructOf: tool / human user / other user / assistant
assert.strictEqual(sideMsgStructOf({ kind: "tool" }), "tool");
assert.strictEqual(sideMsgStructOf({ kind: "user", isHuman: true }), "user");
assert.strictEqual(sideMsgStructOf({ kind: "user", isHuman: false }), "msg");
assert.strictEqual(sideMsgStructOf({ kind: "assistant", isHuman: false }), "msg");

// sideNodeStructOf mirrors it from the DOM side
assert.strictEqual(sideNodeStructOf(mkEl("div", "side-msg tool-summary")), "tool");
assert.strictEqual(sideNodeStructOf(mkEl("div", "side-msg user")), "user");
assert.strictEqual(sideNodeStructOf(mkEl("div", "side-msg")), "msg");
assert.strictEqual(sideNodeStructOf(null), "");
"""

_JS_NODE_TESTS_1B = r"""
// sideScrollBatchEntries: null-safe, role mapping, el passthrough
assert.deepStrictEqual(sideScrollBatchEntries([]), []);
assert.deepStrictEqual(sideScrollBatchEntries(null), []);
const elX = mkEl("div", "side-msg");
const entries = sideScrollBatchEntries([
  { key: 0, el: elX, isHuman: true, kind: "user" },
  { key: 1, el: mkEl("div", "side-msg"), isHuman: false, kind: "assistant" },
  { key: 2, el: mkEl("div", "side-msg tool-summary"), isHuman: false, kind: "tool" },
  { key: 3, el: mkEl("div", "side-msg"), isHuman: false, kind: "" },
]);
assert.strictEqual(entries.length, 4);
assert.strictEqual(entries[0].role, "user_self");
assert.strictEqual(entries[1].role, "message");
assert.strictEqual(entries[2].role, "work");
assert.strictEqual(entries[3].role, "message");
assert.strictEqual(entries[0].el, elX);
assert.strictEqual(entries[0].isNewBlock, true);
assert.strictEqual(entries[0].item.kind, "user");
assert.strictEqual(entries[1].item.kind, "assistant");
assert.strictEqual(entries[2].item.kind, "tool");
assert.strictEqual(entries[3].item.kind, "assistant");

// buildSideStreamMessages normalization (user/assistant/tool_use, empty skipped)
const norm = buildSideStreamMessages([
  { kind: "user", sender: "You", text: "prep notes", timestamp: "t0" },
  { kind: "assistant", text: "Companion Alpha transcript live inside Side View.", timestamp: "t1" },
  { kind: "tool_use", name: "Bash", timestamp: "t2" },
  { kind: "user", sender: "Claude", sender_type: "assistant", text: "nope", timestamp: "t3" },
  { kind: "assistant", text: "   ", timestamp: "t4" },
]);
assert.strictEqual(norm.length, 4);
assert.strictEqual(norm[0].kind, "user");
assert.strictEqual(norm[0].isHuman, true);
assert.strictEqual(norm[1].kind, "assistant");
assert.strictEqual(norm[1].isHuman, false);
assert.strictEqual(norm[2].kind, "tool");
assert.strictEqual(norm[2].text, "Bash");
assert.strictEqual(norm[3].isHuman, false);
assert.strictEqual(norm[3].sender, "Claude");
assert.deepStrictEqual(buildSideStreamMessages(null), []);

// sideBannerSig: deterministic, one bit per flag, string/number pendingApps agree
const base = sideBannerSig(false, false, null, false, "", false, 0);
assert.strictEqual(base, sideBannerSig(false, false, null, false, "", false, 0));
assert.notStrictEqual(base, sideBannerSig(true, false, null, false, "", false, 0));
assert.notStrictEqual(base, sideBannerSig(false, true, null, false, "", false, 0));
assert.notStrictEqual(base, sideBannerSig(false, false, { id: "n1" }, false, "", false, 0));
assert.notStrictEqual(base, sideBannerSig(false, false, null, true, "", false, 0));
assert.notStrictEqual(base, sideBannerSig(false, false, null, false, "rot1", false, 0));
assert.notStrictEqual(base, sideBannerSig(false, false, null, false, "", true, 0));
assert.notStrictEqual(base, sideBannerSig(false, false, null, false, "", false, 2));
assert.strictEqual(sideBannerSig(false, false, null, false, "", false, "3"), sideBannerSig(false, false, null, false, "", false, 3));
"""

_JS_NODE_TESTS_2A = r"""
// ---- Simulated DOM tests: renderSideMessagesIntoStream ----
function mkStream() { return mkEl("div", "side-thread-stream", { parse: true }); }

const ITEMS1 = [
  { kind: "user", sender: "You", text: "prep notes", timestamp: "t0" },
  { kind: "assistant", text: "Companion Alpha transcript live inside Side View.", timestamp: "t1" },
  { kind: "tool_use", name: "Bash", timestamp: "t2" },
];

// T1: first render builds the full window and records the render state
const stream1 = mkStream();
const out1 = renderSideMessagesIntoStream(stream1, ITEMS1, META);
assert.strictEqual(out1.length, 0);
assert.strictEqual(stream1.children.length, 3);
assert.strictEqual(stream1.children[0].getAttribute("data-msg-index"), "0");
assert.strictEqual(stream1.children[1].getAttribute("data-msg-index"), "1");
assert.strictEqual(stream1.children[2].getAttribute("data-msg-index"), "2");
assert.ok(stream1.children[0].classList.contains("user"));
assert.ok(stream1.children[1].classList.contains("side-msg"));
assert.ok(!stream1.children[1].classList.contains("user"));
assert.ok(stream1.children[2].classList.contains("tool-summary"));
assert.strictEqual(stream1.children[1].querySelector(".side-msg-head").querySelector("strong").textContent, "Alpha Companion");
assert.strictEqual(sideMsgRenderState.streamEl, stream1);
assert.strictEqual(sideMsgRenderState.firstIdx, 0);
assert.strictEqual(sideMsgRenderState.count, 3);
assert.strictEqual(sideMsgRenderState.sigs.length, 3);
const snap1 = stream1.children.slice();
"""

_JS_NODE_TESTS_2B = r"""
// T2: one tall assistant message arrives, appended with existing identity kept
const ITEMS2 = ITEMS1.slice();
ITEMS2.push({ kind: "assistant", text: "tall update A", timestamp: "t3" });
const out2 = renderSideMessagesIntoStream(stream1, ITEMS2, META);
assert.strictEqual(out2.length, 1);
const e2 = out2[0];
assert.strictEqual(e2.el, stream1.children[3]);
assert.strictEqual(e2.isHuman, false);
assert.strictEqual(e2.kind, "assistant");
assert.strictEqual(e2["key"], 3);
assert.strictEqual(stream1.children[0], snap1[0]);
assert.strictEqual(stream1.children[1], snap1[1]);
assert.strictEqual(stream1.children[2], snap1[2]);
assert.strictEqual(sideMsgRenderState.count, 4);
"""

_JS_NODE_TESTS_2C = r"""
// T3: trailing content edit patches in place (node identity preserved)
const ITEMS3 = ITEMS2.slice();
ITEMS3[3] = { kind: "assistant", text: "tall update A EDITED", timestamp: "t3" };
const lastNode = stream1.children[3];
const out3 = renderSideMessagesIntoStream(stream1, ITEMS3, META);
assert.strictEqual(out3.length, 0);
assert.strictEqual(stream1.children[3], lastNode);
const body3 = lastNode.querySelector(".side-msg-body");
assert.ok(body3.innerHTML.indexOf("tall update A EDITED") !== -1);
assert.strictEqual(lastNode.querySelector(".side-msg-head").querySelector("strong").textContent, "Alpha Companion");
assert.strictEqual(stream1.children[0], snap1[0]);
"""

_JS_NODE_TESTS_3A = r"""
// T4: trailing struct mismatch (assistant -> tool) replaces only that node
const ITEMS4 = ITEMS3.slice();
ITEMS4[3] = { kind: "tool_use", name: "Grep", timestamp: "t3" };
const replaced = stream1.children[3];
const out4 = renderSideMessagesIntoStream(stream1, ITEMS4, META);
assert.strictEqual(out4.length, 0);
assert.notStrictEqual(replaced, stream1.children[3]);
assert.ok(stream1.children[3].classList.contains("tool-summary"));
assert.strictEqual(stream1.children[3].getAttribute("data-msg-index"), "3");
assert.strictEqual(stream1.children[0], snap1[0]);
assert.strictEqual(stream1.children[1], snap1[1]);
assert.strictEqual(stream1.children[2], snap1[2]);
assert.strictEqual(sideMsgRenderState.count, 4);

// T5: tool text patch preserves the tool node identity
const ITEMS5 = ITEMS4.slice();
ITEMS5[3] = { kind: "tool_use", name: "Grep-2", timestamp: "t3" };
const toolNode = stream1.children[3];
const out5 = renderSideMessagesIntoStream(stream1, ITEMS5, META);
assert.strictEqual(out5.length, 0);
assert.strictEqual(stream1.children[3], toolNode);
assert.strictEqual(toolNode.querySelector("span").textContent, "⚙ Grep-2");

// T6: mid-stream content change diverges -> full rebuild with fresh nodes
const ITEMS6 = ITEMS5.slice();
ITEMS6[0] = { kind: "user", sender: "You", text: "prep notes CHANGED", timestamp: "t0" };
const snap6 = stream1.children.slice();
const out6 = renderSideMessagesIntoStream(stream1, ITEMS6, META);
assert.strictEqual(out6.length, 0);
assert.notStrictEqual(stream1.children[0], snap6[0]);
assert.strictEqual(stream1.children.length, 4);
assert.strictEqual(sideMsgRenderState.count, 4);
"""

_JS_NODE_TESTS_3B = r"""
// T7: 80-message window slide drops the oldest nodes, appends the newest
const stream2 = mkStream();
const BIG = [];
for (let i = 0; i < 85; i++) BIG.push({ kind: "assistant", text: "line " + i, timestamp: "t" + i });
const out7a = renderSideMessagesIntoStream(stream2, BIG, META);
assert.strictEqual(out7a.length, 0);
assert.strictEqual(stream2.children.length, 80);
assert.strictEqual(stream2.children[0].getAttribute("data-msg-index"), "5");
const snap2 = stream2.children.slice();
const MORE = BIG.slice();
MORE.push({ kind: "assistant", text: "x", timestamp: "tx" });
MORE.push({ kind: "assistant", text: "y", timestamp: "ty" });
MORE.push({ kind: "assistant", text: "z", timestamp: "tz" });
const out7 = renderSideMessagesIntoStream(stream2, MORE, META);
assert.strictEqual(out7.length, 3);
assert.strictEqual(out7[0]["key"], 85);
assert.strictEqual(out7[2]["key"], 87);
assert.strictEqual(stream2.children.length, 80);
assert.strictEqual(stream2.children[0], snap2[3]);
assert.strictEqual(stream2.children[0].getAttribute("data-msg-index"), "8");
assert.strictEqual(out7[0].el, stream2.children[77]);
assert.strictEqual(out7[2].el, stream2.children[79]);
"""

_JS_NODE_TESTS_3C = r"""
// T8: empty state inserts once, then yields to first content
const stream3 = mkStream();
const out8a = renderSideMessagesIntoStream(stream3, [], META);
assert.strictEqual(out8a.length, 0);
assert.ok(stream3.querySelector(".side-empty-state"));
assert.strictEqual(sideMsgRenderState, null);
const html8 = stream3.innerHTML;
const out8b = renderSideMessagesIntoStream(stream3, [], META);
assert.strictEqual(out8b.length, 0);
assert.strictEqual(stream3.innerHTML, html8);
const out8c = renderSideMessagesIntoStream(stream3, ITEMS1, META);
assert.strictEqual(out8c.length, 0);
assert.strictEqual(stream3.querySelector(".side-empty-state"), null);
assert.strictEqual(stream3.children.length, 3);

// T9: corrupted stream (external child removal) triggers a full rebuild
const stream4 = mkStream();
renderSideMessagesIntoStream(stream4, ITEMS1, META);
const snap4 = stream4.children.slice();
stream4.removeChild(stream4.children[1]);
const out9 = renderSideMessagesIntoStream(stream4, ITEMS1, META);
assert.strictEqual(out9.length, 0);
assert.strictEqual(stream4.children.length, 3);
assert.notStrictEqual(stream4.children[0], snap4[0]);
assert.strictEqual(stream4.children[1].getAttribute("data-msg-index"), "1");

console.log("OK side-companion-no-flicker node tests passed");
"""

class TestSideCompanionNoFlickerNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_pure_and_dom_functions_under_node(self) -> None:
        names = (
            "buildSideStreamMessages",
            "sideMsgContentSig",
            "sideMsgStructOf",
            "sideNodeStructOf",
            "sideMsgBodyHtml",
            "sideMsgHtml",
            "sideMsgNodeFromHtml",
            "rebuildSideStreamDOM",
            "renderSideMessagesIntoStream",
            "sideScrollBatchEntries",
            "sideBannerSig",
        )
        fns = "\n\n".join(_extract_function(self.html, name) for name in names)
        script = (
            _JS_NODE_PREAMBLE
            + _JS_NODE_MOCKS2A
            + _JS_NODE_MOCKS2B
            + _JS_NODE_MOCKS2C
            + _JS_NODE_MOCKS2D
            + _JS_NODE_MOCKS3A
            + _JS_NODE_MOCKS3B
            + "\n"
            + fns
            + "\n"
            + _JS_NODE_TESTS_1A
            + _JS_NODE_TESTS_1B
            + _JS_NODE_TESTS_2A
            + _JS_NODE_TESTS_2B
            + _JS_NODE_TESTS_2C
            + _JS_NODE_TESTS_3A
            + _JS_NODE_TESTS_3B
            + _JS_NODE_TESTS_3C
        )
        proc = _run_node(script)
        detail = "node failed:" + chr(10) + proc.stdout + chr(10) + proc.stderr
        self.assertEqual(proc.returncode, 0, detail)
        self.assertIn("OK side-companion-no-flicker", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestSideCompanionNoFlickerPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """E2E zero-flicker / zero-yank verification in both Dark & Light themes."""

    def setUp(self) -> None:
        super().setUp()
        self._seed_threads()

    def _tall_text(self, tag: str) -> str:
        lines = [tag + " tall companion update"]
        for i in range(1, 81):
            lines.append(f"Line {i} of companion update {tag}.")
        return "\n".join(lines)

    def _append_assistant_event(self, run_id: str, text: str) -> None:
        path = pathlib.Path(self.runs_dir) / (run_id + ".events.jsonl")
        ev = {
            "type": "assistant",
            "timestamp": "2026-12-21T17:00:00Z",
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [{"type": "text", "text": text}],
            },
        }
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(ev) + "\n")


    def _write_thread(self, run_id: str, meta: dict, messages: list) -> None:
        runs = pathlib.Path(self.runs_dir)
        full_meta = {
            "run_id": run_id,
            "session_id": f"{run_id}-uuid",
            "label": meta.get("label", run_id),
            "display_title": meta.get("display_title", meta.get("label", run_id)),
            "role": meta.get("role", "alpha"),
            "status": meta.get("status", "idle"),
            "model": meta.get("model", "claude-opus-4-6"),
            "cwd": str(self.repo_dir),
            "started_at": "2026-12-21T16:00:00Z",
            "updated_at": meta.get("updated_at", "2026-12-21T16:05:00Z"),
        }
        full_meta.update(meta)
        meta_path = runs / f"{run_id}.meta.json"
        meta_path.write_text(json.dumps(full_meta, indent=2), encoding="utf-8", newline="\n")
        events = [{"type": "system", "subtype": "init", "session_id": full_meta["session_id"]}]
        for idx, pair in enumerate(messages):
            role, text = pair
            ts = f"2026-12-21T16:0{min(idx + 1, 9)}:00Z"
            if role == "user":
                events.append({"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}})
            else:
                events.append({
                    "type": "assistant",
                    "timestamp": ts,
                    "message": {
                        "role": "assistant",
                        "model": full_meta["model"],
                        "content": [{"type": "text", "text": text}],
                    },
                })
        events_path = runs / f"{run_id}.events.jsonl"
        events_path.write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
            newline="\n",
        )


    def _seed_threads(self) -> None:
        self._write_thread(
            "alpha-main",
            {"label": "Alpha Main", "display_title": "Alpha Main", "role": "alpha", "status": "idle", "updated_at": "2026-12-21T16:10:00Z"},
            [("user", "Status check on Main Alpha"), ("assistant", "Main Alpha is ready for dual-thread split view.")],
        )
        self._write_thread(
            "alpha-fav",
            {"label": "Alpha Companion", "display_title": "Alpha Companion", "role": "alpha", "status": "idle", "updated_at": "2026-12-21T16:09:00Z"},
            [("user", "Prep companion thread notes"), ("assistant", "Companion Alpha transcript live inside Side View.")],
        )
        _server._invalidate_sessions_cache()

    def _identity_probe(self, page) -> dict:
        return page.evaluate(
            """() => {
              const cont = document.getElementById('sideThreadContainer');
              const stream = cont.querySelector('.side-thread-stream');
              const composer = cont.querySelector('.side-composer-input');
              const msg0 = cont.querySelector('.side-msg[data-msg-index="0"]');
              const chips = document.querySelectorAll('#sideFavRail .fav-chip');
              let chip = null;
              for (const c of chips) {
                if (c.dataset.favChipId === 'harness:alpha-fav') chip = c;
              }
              return {
                streamSame: stream === window.__nf.stream,
                composerSame: composer === window.__nf.composer,
                msg0Same: msg0 === window.__nf.msg0,
                chipSame: chip === window.__nf.chip,
                streamMarker: stream.__sideStreamMarker === 'stream',
                composerMarker: composer.__sideComposerMarker === 'composer',
                msg0Marker: msg0 == null ? false : msg0.__msg0Marker === 'msg0',
                chipMarker: chip == null ? false : chip.__favChipMarker === 'chip',
                draft: composer.value,
                focused: document.activeElement === composer,
                msgCount: stream.querySelectorAll('.side-msg').length,
              };
            }"""
        )


    def _install_markers_and_draft(self, page, theme: str) -> int:
        res = page.evaluate(
            """() => {
              const cont = document.getElementById('sideThreadContainer');
              const stream = cont.querySelector('.side-thread-stream');
              const composer = cont.querySelector('.side-composer-input');
              const msg0 = cont.querySelector('.side-msg[data-msg-index="0"]');
              const chips = document.querySelectorAll('#sideFavRail .fav-chip');
              let chip = null;
              for (const c of chips) {
                if (c.dataset.favChipId === 'harness:alpha-fav') chip = c;
              }
              const ok = stream != null && composer != null && msg0 != null && chip != null;
              if (ok) {
                stream.__sideStreamMarker = 'stream';
                composer.__sideComposerMarker = 'composer';
                msg0.__msg0Marker = 'msg0';
                chip.__favChipMarker = 'chip';
                window.__nf = { stream: stream, composer: composer, msg0: msg0, chip: chip };
              }
              return { ok: ok, msgCount: stream.querySelectorAll('.side-msg').length };
            }"""
        )
        self.assertTrue(res["ok"], f"[{theme}] identity markers not installed: {res}")
        composer_sel = "#sideThreadContainer .side-composer-input"
        page.fill(composer_sel, "zero-yank draft kept")
        page.focus(composer_sel)
        return int(res["msgCount"])

    def _assert_identity_kept(self, probe: dict, theme: str, expected_count: int) -> None:
        self.assertTrue(probe["streamSame"], f"[{theme}] .side-thread-stream node was replaced")
        self.assertTrue(probe["composerSame"], f"[{theme}] .side-composer node was replaced")
        self.assertTrue(probe["msg0Same"], f"[{theme}] first .side-msg node was replaced")
        self.assertTrue(probe["chipSame"], f"[{theme}] Favorites rail chip node was replaced")
        self.assertTrue(probe["streamMarker"], f"[{theme}] stream marker lost")
        self.assertTrue(probe["composerMarker"], f"[{theme}] composer marker lost")
        self.assertTrue(probe["msg0Marker"], f"[{theme}] msg0 marker lost")
        self.assertTrue(probe["chipMarker"], f"[{theme}] chip marker lost")
        self.assertEqual(probe["draft"], "zero-yank draft kept", f"[{theme}] composer draft lost")
        self.assertTrue(probe["focused"], f"[{theme}] composer focus lost")
        self.assertEqual(probe["msgCount"], expected_count, f"[{theme}] unexpected message count")


    def _open_side_view(self, page, theme: str) -> None:
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("button.session-item[data-id='harness:alpha-main']", timeout=15000)
        page.wait_for_selector("button.session-item[data-id='harness:alpha-fav']", timeout=15000)
        page.click("button.session-item[data-id='harness:alpha-main']")
        with page.expect_response(
            lambda r: "/favorite" in r.url and r.request.method == "POST" and r.status == 200,
            timeout=8000,
        ):
            page.click("button.row-star-btn[data-fav-id='harness:alpha-fav']")
        page.locator("button.row-split-btn[data-side-open-id='harness:alpha-fav']").click(force=True)
        page.wait_for_function(
            """() => {
              const dr = document.getElementById('sideDrawer');
              const tab = document.getElementById('drawerTabSide');
              const streamEl = document.querySelector('#sideThreadContainer .side-thread-stream');
              const txt = streamEl == null ? "" : streamEl.textContent;
              const open = dr != null && dr.classList.contains('open');
              const active = tab != null && tab.classList.contains('active');
              return open && active && txt.includes('Companion Alpha transcript live inside Side View.');
            }""",
            timeout=10000,
        )


    def _wait_stream_text(self, page, needle: str, timeout: int = 15000) -> None:
        page.wait_for_function(
            """(needle) => {
              const stream = document.querySelector('#sideThreadContainer .side-thread-stream');
              const txt = stream == null ? "" : stream.textContent;
              return txt.includes(needle);
            }""",
            arg=needle,
            timeout=timeout,
        )

    def _poll_a_zero_flicker(self, page, theme: str, base: int) -> None:
        self._append_assistant_event("alpha-fav", self._tall_text("ZEROFLICK-A-7391"))
        self._wait_stream_text(page, "ZEROFLICK-A-7391")
        probe = self._identity_probe(page)
        self._assert_identity_kept(probe, theme, base + 1)


    def _scroll_zero_yank_bc(self, page, theme: str) -> None:
        stream_sel = "#sideThreadContainer .side-thread-stream"
        prev_top = page.evaluate(
            """(sel) => {
              const s = document.querySelector(sel);
              const scrollable = s.clientHeight < s.scrollHeight;
              s.scrollTop = 0;
              return { top: s.scrollTop, scrollable: scrollable };
            }""",
            stream_sel,
        )
        self.assertTrue(prev_top["scrollable"], "[" + theme + "] side stream is not scrollable; cannot verify zero-yank")
        self.assertLessEqual(prev_top["top"], 2, "[" + theme + "] side stream did not reach the top")
        self._append_assistant_event("alpha-fav", self._tall_text("ZEROFLICK-B-5820"))
        self._append_assistant_event("alpha-fav", self._tall_text("ZEROFLICK-C-4173"))
        self._wait_stream_text(page, "ZEROFLICK-B-5820")
        self._wait_stream_text(page, "ZEROFLICK-C-4173")
        now_top = page.evaluate("(sel) => document.querySelector(sel).scrollTop", stream_sel)
        drift = abs(now_top - prev_top["top"])
        self.assertLessEqual(drift, 2, "[" + theme + "] scroll yanked by incoming poll, drift " + str(drift))


    def _pill_state(self, page, theme: str) -> None:
        pill = page.evaluate(
            """() => {
              const pill = document.querySelector('#sideThreadContainer .side-new-msg-pill');
              if (pill == null) return { found: false };
              const countEl = pill.querySelector('.side-new-msg-pill-count');
              const textEl = pill.querySelector('.side-new-msg-pill-text');
              return {
                found: true,
                visible: pill.classList.contains('visible'),
                countText: countEl.hidden ? "" : countEl.textContent,
                pillText: textEl.textContent,
              };
            }"""
        )
        self.assertTrue(pill["found"], "[" + theme + "] New reply pill missing from the Side stream")
        self.assertTrue(pill["visible"], "[" + theme + "] pill not visible after the incoming batch")
        self.assertEqual(pill["countText"], "2", "[" + theme + "] unexpected pill count: " + str(pill))
        self.assertTrue(pill["pillText"] != "", "[" + theme + "] pill text empty")


    def _pill_click_anchor(self, page, theme: str) -> None:
        page.click("#sideThreadContainer .side-new-msg-pill")
        page.wait_for_function(
            """() => {
              const pill = document.querySelector('#sideThreadContainer .side-new-msg-pill');
              const vis = pill != null && pill.classList.contains('visible');
              return !vis;
            }""",
            timeout=8000,
        )
        page.wait_for_function(
            """() => {
              const s = document.querySelector('#sideThreadContainer .side-thread-stream');
              const t = s.scrollTop;
              const settled = window.__nfSettleTop === t;
              window.__nfSettleTop = t;
              return settled;
            }""",
            timeout=8000,
        )
        delta = page.evaluate(
            """() => {
              const stream = document.querySelector('#sideThreadContainer .side-thread-stream');
              const nodes = stream.querySelectorAll('.side-msg');
              let batchStart = null;
              for (const n of nodes) {
                if (n.textContent.includes('ZEROFLICK-B-5820')) batchStart = n;
              }
              if (batchStart == null) return -999;
              return batchStart.getBoundingClientRect().top - stream.getBoundingClientRect().top;
            }"""
        )
        self.assertGreaterEqual(delta, -4, "[" + theme + "] batch start not anchored near the stream top, delta " + str(delta))
        self.assertLessEqual(delta, 26, "[" + theme + "] batch start overshot the 16px anchor pad, delta " + str(delta))
        page.focus("#sideThreadContainer .side-composer-input")


    def _poll_d_identity(self, page, theme: str, base: int) -> None:
        stream_sel = "#sideThreadContainer .side-thread-stream"
        page.wait_for_function(
            """() => {
              const s = document.querySelector('#sideThreadContainer .side-thread-stream');
              const t = s.scrollTop;
              const settled = window.__nfSettleTop === t;
              window.__nfSettleTop = t;
              return settled;
            }""",
            timeout=8000,
        )
        top_before = page.evaluate("(sel) => document.querySelector(sel).scrollTop", stream_sel)
        self._append_assistant_event("alpha-fav", self._tall_text("ZEROFLICK-D-9042"))
        self._wait_stream_text(page, "ZEROFLICK-D-9042")
        top_after = page.evaluate("(sel) => document.querySelector(sel).scrollTop", stream_sel)
        drift = abs(top_after - top_before)
        self.assertLessEqual(drift, 2, "[" + theme + "] scroll yanked on poll D, drift " + str(drift))
        probe = self._identity_probe(page)
        self._assert_identity_kept(probe, theme, base + 4)
        pill_visible = page.evaluate(
            """() => {
              const pill = document.querySelector('#sideThreadContainer .side-new-msg-pill');
              return pill != null && pill.classList.contains('visible');
            }"""
        )
        self.assertTrue(pill_visible, "[" + theme + "] pill not visible after poll D")


    def _run_flicker_suite(self, theme: str) -> None:
        page_errors: list = []
        console_errors: list = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 860})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append("[" + theme + "] " + str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append("[" + theme + "] " + msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )
            self._open_side_view(page, theme)
            base = self._install_markers_and_draft(page, theme)
            self._poll_a_zero_flicker(page, theme, base)
            self._scroll_zero_yank_bc(page, theme)
            self._pill_state(page, theme)
            self._pill_click_anchor(page, theme)
            self._poll_d_identity(page, theme, base)
            browser.close()
        self.assertEqual(page_errors, [], "[" + theme + "] page errors: " + str(page_errors))
        self.assertEqual(console_errors, [], "[" + theme + "] console errors: " + str(console_errors))


    def test_side_companion_no_flicker_e2e_dark_theme(self) -> None:
        self._run_flicker_suite("dark")

    def test_side_companion_no_flicker_e2e_light_theme(self) -> None:
        self._run_flicker_suite("light")