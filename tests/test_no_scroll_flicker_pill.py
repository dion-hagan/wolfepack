#!/usr/bin/env python3
"""Hermetic unit + Playwright (Dark & Light) tests for Bead wp-e3l.18.

Covers:
1. Static invariants & ``node --check`` across all inline ``<script>`` blocks:
   marker pairs, pure state machine isolation (no DOM/window globals), CSS dark
   & light parity + ``overflow-anchor: none``, HTML pill accessibility
   attributes, ``el`` registry wiring, and lifecycle hooks.
2. Pure state machine execution in Node (no DOM/browser):
   - ``classifyIncomingScrollItem`` (assistant, agent/Bridge, user_self, work,
     system_result, compaction);
   - ``stepNewMsgBatchState`` grouping consecutive multi-part turns (work group
     + prose + HTML report card + action card) into a single unread batch
     anchored to the first element;
   - ``formatNewMsgPillLabel`` & ``getNewMsgDisplayCount``;
   - ``isBatchStartViewed`` (short no-overflow thread, below viewport, scrolled
     into view, bottom edge);
   - ``computeTopAnchorScrollTop`` (top padding & clamping).
3. Simulated DOM controller execution in Node:
   - ``createNewMessageScrollController`` preserves ``scrollTop``, renders pill
     text/count/ARIA, anchors top of first batch element on click, calls
     ``onProgrammaticScroll``, auto-clears on manual scroll into view, and
     guards ``onEmbeddedResize`` (below viewport, strictly above viewport, and
     post-click anchor stabilization released on manual wheel/pointerdown).
4. Hermetic Playwright Chromium E2E tests (both Dark & Light themes):
   - initial thread open scrolls to bottom;
   - incoming SSE/polled multi-part batch (work group + prose + HTML report
     card + action card) NEVER auto-scrolls ``#threadScroll`` (both when
     scrolled up and when parked at bottom);
   - floating ``#newMsgPillBtn`` appears above ``#composerWrap`` with accurate
     count/text and WCAG AA contrast (>= 4.5:1) in Dark & Light themes;
   - async HTML report card iframe height growth below viewport preserves
     ``scrollTop``;
   - clicking ``#newMsgPillBtn`` clears the pill and smoothly anchors the TOP
     of the FIRST element of the newest batch cleanly to the TOP of the
     viewport (never dropping mid-batch);
   - manual scroll down into the newest batch auto-clears the pill.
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

_MARKER_CSS = "/* --- No-Yank Scroll & New Message Batch Indicator (wp-e3l.18) --- */"
_MARKER_CSS_END = "/* --- End No-Yank Scroll & New Message Batch Indicator (wp-e3l.18) --- */"
_MARKER_SM = "// --- No-Yank Scroll & New Message Batch State Machine (wp-e3l.18) ---"
_MARKER_SM_END = "// --- End No-Yank Scroll & New Message Batch State Machine (wp-e3l.18) ---"
_MARKER_CTL = "// --- No-Yank Scroll & New Message Batch Controller (wp-e3l.18) ---"
_MARKER_CTL_END = "// --- End No-Yank Scroll & New Message Batch Controller (wp-e3l.18) ---"


def _extract_block(html: str, start_marker: str, end_marker: str) -> str:
    assert html.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert html.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


def _run_node(script_text: str, filename: str = "test_wp_e3l_18.js") -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wp-e3l-18-node-") as td:
        script_path = pathlib.Path(td) / filename
        script_path.write_text(script_text, encoding="utf-8")
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )


# ---------------------------------------------------------------------------
# Group 1: Static Invariants & JS Syntax Check
# ---------------------------------------------------------------------------


class TestNoScrollFlickerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.css_src = _extract_block(cls.html, _MARKER_CSS, _MARKER_CSS_END)
        cls.sm_src = _extract_block(cls.html, _MARKER_SM, _MARKER_SM_END)
        cls.ctl_src = _extract_block(cls.html, _MARKER_CTL, _MARKER_CTL_END)

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available on PATH")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        with tempfile.TemporaryDirectory(prefix="wp-e3l-18-check-") as td:
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                p = pathlib.Path(td) / f"inline_{idx}.js"
                p.write_text(body, encoding="utf-8")
                res = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, f"inline script #{idx} failed node --check:\n{res.stderr}")

    def test_markers_order_and_state_machine_purity(self):
        html = self.html
        self.assertLess(html.index(_MARKER_CSS), html.index(_MARKER_SM))
        self.assertLess(html.index(_MARKER_SM), html.index(_MARKER_CTL))
        for forbidden in ("document.", "window.", "localStorage", "matchMedia"):
            self.assertNotIn(forbidden, self.sm_src, f"state machine must stay DOM-free (found {forbidden!r})")

    def test_css_no_anchor_and_dark_light_parity(self):
        self.assertIn("overflow-anchor: none;", self.css_src)
        self.assertIn(".new-msg-pill-anchor", self.css_src)
        self.assertIn(".new-msg-pill.visible", self.css_src)
        self.assertIn(".main.chat-chrome-hidden .new-msg-pill", self.css_src)
        self.assertIn(':root[data-theme="light"] .new-msg-pill', self.css_src)
        self.assertIn("body.theme-light .new-msg-pill", self.css_src)
        self.assertIn("prefers-reduced-motion: reduce", self.css_src)

    def test_html_dom_and_el_registry_and_no_unconditional_stick(self):
        html = self.html
        self.assertIn('id="newMsgPillAnchor"', html)
        self.assertIn('id="newMsgPillBtn"', html)
        self.assertIn('id="newMsgPillText"', html)
        self.assertIn('id="newMsgPillCount"', html)
        self.assertLess(html.index('id="threadScroll"'), html.index('id="newMsgPillAnchor"'))
        self.assertLess(html.index('id="newMsgPillAnchor"'), html.index('id="composerWrap"'))
        for key in ("newMsgPillAnchor", "newMsgPillBtn", "newMsgPillText", "newMsgPillCount"):
            self.assertIn(f'{key}: document.getElementById("{key}")', html)
        # Unconditional stick auto-scroll on incoming freshItems must be gone.
        self.assertNotIn("if (stick && (forceScroll || freshItems.length > 0))", html)
        self.assertIn("if (newMsgScroll) newMsgScroll.init();", html)
        self.assertIn("sc.__wdNewMsgScroll", html)


# ---------------------------------------------------------------------------
# Group 2: Pure State Machine Execution in Node
# ---------------------------------------------------------------------------


_JS_SM_TESTS = r"""
const assert = require("assert");

// 1. Defaults & classifier
assert.ok(Object.isFrozen(NEW_MSG_SCROLL_DEFAULTS), "defaults must be frozen");
assert.strictEqual(classifyIncomingScrollItem({ kind: "assistant", text: "hi" }), "message");
assert.strictEqual(classifyIncomingScrollItem({ kind: "compaction", trigger: "auto" }), "message");
assert.strictEqual(classifyIncomingScrollItem({ kind: "thinking", text: "hmm" }), "work");
assert.strictEqual(classifyIncomingScrollItem({ kind: "tool_use", name: "Bash" }), "work");
assert.strictEqual(classifyIncomingScrollItem({ kind: "tool_result", content: "ok" }), "work");
assert.strictEqual(classifyIncomingScrollItem({ kind: "system_result", is_error: false, text: "" }), "meta");
assert.strictEqual(classifyIncomingScrollItem({ kind: "system_result", is_error: true, text: "boom" }), "message");
assert.strictEqual(classifyIncomingScrollItem({ kind: "user", sender: "You", text: "hello" }), "user_self");
assert.strictEqual(
  classifyIncomingScrollItem({ kind: "user", sender: "Wolfe", sender_type: "bridge_dispatch", text: "memo" }),
  "message"
);

// 2. Multi-part turn batching (work group + prose + HTML report card + action card)
let s = createNewMsgBatchState();
assert.strictEqual(s.active, false);
assert.strictEqual(getNewMsgDisplayCount(s), 0);

// Step 1: thinking + tool_use starts a new work group at key 10
s = stepNewMsgBatchState(s, {
  type: "incoming",
  entries: [
    { item: { kind: "thinking", text: "planning" }, key: 10, isNewBlock: true },
    { item: { kind: "tool_use", name: "Read" }, key: 11, isNewBlock: false },
  ],
});
assert.strictEqual(s.active, true);
assert.strictEqual(s.batchStartKey, 10, "batch anchors at the FIRST element (work group)");
assert.strictEqual(s.hasWork, true);
assert.strictEqual(getNewMsgDisplayCount(s), 1);
assert.strictEqual(formatNewMsgPillLabel(s).text, "New message");

// Step 2: assistant prose arrives -> joins same batch, start stays at 10, count=1
s = stepNewMsgBatchState(s, {
  type: "incoming",
  entries: [
    { item: { kind: "assistant", text: "Here is the summary." }, key: 12, isNewBlock: true },
  ],
});
assert.strictEqual(s.active, true);
assert.strictEqual(s.batchStartKey, 10, "batchStartKey must NOT jump mid-batch");
assert.strictEqual(s.messageCount, 1);
assert.strictEqual(formatNewMsgPillLabel(s).text, "New message");

// Step 3: HTML report card + action card assistant messages arrive -> count=3, start still 10
s = stepNewMsgBatchState(s, {
  type: "incoming",
  entries: [
    { item: { kind: "assistant", text: "```html\n<div>Report</div>\n```" }, key: 13, isNewBlock: true },
    { item: { kind: "assistant", text: "```action-card\n{}\n```" }, key: 14, isNewBlock: true },
  ],
});
assert.strictEqual(s.active, true);
assert.strictEqual(s.batchStartKey, 10, "batchStartKey stays at top of batch");
assert.strictEqual(s.messageCount, 3);
assert.deepStrictEqual(formatNewMsgPillLabel(s), {
  text: "New messages",
  count: 3,
  ariaLabel: "Jump to 3 new messages",
});

// Step 4: User self message clears unread batch
const sUser = stepNewMsgBatchState(s, {
  type: "incoming",
  entries: [{ item: { kind: "user", sender: "You", text: "Thanks!" }, key: 15, isNewBlock: true }],
});
assert.strictEqual(sUser.active, false);
assert.strictEqual(sUser.batchStartKey, null);

// Step 5: Click / viewed / reset clear cleanly
const sClicked = stepNewMsgBatchState(s, { type: "click", reason: "pill-click" });
assert.strictEqual(sClicked.active, false);
assert.strictEqual(sClicked.dismissedBy, "pill-click");

// 3. isBatchStartViewed geometry
// Short thread (no overflow) -> already viewed
assert.strictEqual(
  isBatchStartViewed({ scrollTop: 0, clientHeight: 600, scrollHeight: 420, elemTop: 280, elemHeight: 100 }),
  true
);
// Long thread, user scrolled up at 100, new batch starts at 2000 -> NOT viewed
assert.strictEqual(
  isBatchStartViewed({ scrollTop: 100, clientHeight: 600, scrollHeight: 2500, elemTop: 2000, elemHeight: 400 }),
  false
);
// Long thread, user parked at old bottom (1400), new batch starts at 2000 -> NOT viewed
assert.strictEqual(
  isBatchStartViewed({ scrollTop: 1400, clientHeight: 600, scrollHeight: 2500, elemTop: 2000, elemHeight: 400 }),
  false
);
// User manually scrolls down to 1460 so batch start (2000) is 60px inside viewport [1460..2060] -> viewed!
assert.strictEqual(
  isBatchStartViewed({ scrollTop: 1460, clientHeight: 600, scrollHeight: 2500, elemTop: 2000, elemHeight: 400 }),
  true
);
// User scrolled all the way to bottom on a small tail message -> viewed
assert.strictEqual(
  isBatchStartViewed({ scrollTop: 1895, clientHeight: 600, scrollHeight: 2500, elemTop: 2450, elemHeight: 40 }),
  true
);

// 4. computeTopAnchorScrollTop geometry & clamping
// Element is 1820px below viewport top while scrollTop=180 -> target = 180 + 1820 - 16 = 1984 (clamped to maxScroll)
assert.strictEqual(
  computeTopAnchorScrollTop({
    scrollTop: 180,
    scrollHeight: 3200,
    clientHeight: 600,
    elemOffsetFromViewportTop: 1820,
    topPadPx: 16,
  }),
  1984
);
// Clamped to maxScroll when near bottom
assert.strictEqual(
  computeTopAnchorScrollTop({
    scrollTop: 180,
    scrollHeight: 2400,
    clientHeight: 600,
    elemOffsetFromViewportTop: 1820,
    topPadPx: 16,
  }),
  1800
);
// Clamped to 0 at top
assert.strictEqual(
  computeTopAnchorScrollTop({
    scrollTop: 0,
    scrollHeight: 2400,
    clientHeight: 600,
    elemOffsetFromViewportTop: 5,
    topPadPx: 16,
  }),
  0
);

console.log("WP_E3L_18_SM_OK");
"""


# ---------------------------------------------------------------------------
# Group 3: Simulated DOM Controller Execution in Node
# ---------------------------------------------------------------------------


_JS_CTL_TESTS = r"""
const assert = require("assert");

let __now = 10000;
Date.now = () => __now;

function makeMockEl(opts) {
  const o = opts || {};
  const attrs = Object.assign({}, o.attrs || {});
  const classes = new Set();
  const listeners = {};
  const node = {
    scrollTop: o.scrollTop || 0,
    scrollHeight: o.scrollHeight || 0,
    clientHeight: o.clientHeight || 0,
    offsetHeight: o.offsetHeight || 0,
    textContent: "",
    hidden: false,
    isConnected: true,
    _docTop: o.docTop || 0,
    _height: o.height || 100,
    classList: {
      toggle(name, force) {
        if (force === undefined) {
          if (classes.has(name)) { classes.delete(name); return false; }
          classes.add(name); return true;
        }
        if (force) classes.add(name); else classes.delete(name);
        return Boolean(force);
      },
      contains(name) { return classes.has(name); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    addEventListener(type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter((f) => f !== fn);
    },
    _listenerCount(type) {
      return (listeners[type] || []).length;
    },
    dispatch(type, ev) {
      for (const fn of (listeners[type] || []).slice()) fn(ev || {});
    },
    scrollTo(arg) {
      node._lastScrollTo = arg;
      if (arg && typeof arg.top === "number") node.scrollTop = arg.top;
      if (!node._deferScrollEnd) node.dispatch("scrollend");
    },
  };
  return node;
}

const sc = makeMockEl({ scrollTop: 200, scrollHeight: 3000, clientHeight: 600 });
sc.getBoundingClientRect = () => ({ top: 80, bottom: 680, height: 600 });

const innerChildren = [];
const inner = {
  contains: (n) => innerChildren.includes(n),
  querySelector: (sel) => {
    const m = /data-msg-index="([^"]+)"/.exec(sel);
    if (!m) return null;
    return innerChildren.find((n) => n.getAttribute("data-msg-index") === m[1]) || null;
  },
};

function addMsgNode(idx, docTop, height) {
  const n = makeMockEl({ docTop, height, offsetHeight: height, attrs: { "data-msg-index": String(idx) } });
  n.getBoundingClientRect = () => {
    const top = 80 + (n._docTop - sc.scrollTop);
    return { top, bottom: top + n._height, height: n._height };
  };
  innerChildren.push(n);
  return n;
}

const pillBtn = makeMockEl();
const pillText = makeMockEl();
const pillCount = makeMockEl();
const docMock = makeMockEl();
const progCalls = [];

const ctl = createNewMessageScrollController({
  scrollEl: sc,
  innerEl: inner,
  pillBtn: pillBtn,
  pillTextEl: pillText,
  pillCountEl: pillCount,
  keyTarget: docMock,
  onProgrammaticScroll: (ms) => progCalls.push(ms),
});
ctl.init();

assert.strictEqual(sc.__wdNewMsgScroll, ctl, "controller attaches reusable handle to scrollEl");
assert.strictEqual(pillBtn.classList.contains("visible"), false);
assert.strictEqual(pillBtn.getAttribute("aria-hidden"), "true");

// 1. Incoming multi-part batch (work group + prose + HTML card) while user is at scrollTop=200
const wg = addMsgNode(10, 2000, 50);
const msg1 = addMsgNode(11, 2060, 220);
const msg2 = addMsgNode(12, 2300, 320);

ctl.onIncomingItems([
  { item: { kind: "thinking", text: "step" }, el: wg, key: 10, isNewBlock: true },
  { item: { kind: "assistant", text: "Prose" }, el: msg1, key: 11, isNewBlock: true },
  { item: { kind: "assistant", text: "HTML" }, el: msg2, key: 12, isNewBlock: true },
]);

assert.strictEqual(sc.scrollTop, 200, "incoming batch must NEVER change scrollTop");
assert.strictEqual(pillBtn.classList.contains("visible"), true);
assert.strictEqual(pillBtn.getAttribute("aria-hidden"), "false");
assert.strictEqual(pillBtn.getAttribute("tabindex"), "0");
assert.strictEqual(pillText.textContent, "New messages");
assert.strictEqual(pillCount.hidden, false);
assert.strictEqual(pillCount.textContent, "2");
assert.strictEqual(ctl.getBatchStartEl(), wg, "batch anchors at FIRST element (work group)");

// 2. Embedded iframe resize BELOW viewport preserves scrollTop=200
sc.scrollTop = 215; // simulate browser quirk shifting scrollTop
ctl.onEmbeddedResize({
  prevScrollTop: 200,
  prevHeight: 160,
  nextHeight: 420,
  prevScRect: { top: 80, bottom: 680 },
  prevIframeRect: { top: 1800, bottom: 1960 },
});
assert.strictEqual(sc.scrollTop, 200, "below-viewport iframe resize must preserve scrollTop");

// 3. Embedded iframe resize STRICTLY ABOVE viewport compensates by +deltaH
ctl.onEmbeddedResize({
  prevScrollTop: 200,
  prevHeight: 100,
  nextHeight: 160,
  prevScRect: { top: 80, bottom: 680 },
  prevIframeRect: { top: -150, bottom: -50 },
});
assert.strictEqual(sc.scrollTop, 260, "strictly-above-viewport iframe resize compensates +60px");

// 4. Clicking pill smoothly scrolls to TOP of first batch element (wg @ 2000 - 16 = 1984)
pillBtn.dispatch("click");
assert.strictEqual(pillBtn.classList.contains("visible"), false, "pill hides on click");
assert.strictEqual(pillBtn.getAttribute("aria-hidden"), "true");
assert.strictEqual(sc.scrollTop, 1984, "click anchors TOP of first element (2000 - 16 = 1984)");
assert.ok(sc._lastScrollTo && sc._lastScrollTo.behavior === "smooth", "uses smooth scrolling");
assert.ok(progCalls.length >= 1, "notifies chatChromeAutoHide.markProgrammaticScroll");

// 5. While post-click anchor is active, an iframe above shifts wg down by +120px -> re-pins wg top!
wg._docTop = 2120;
sc.scrollHeight = 3120;
ctl.onEmbeddedResize({
  prevScrollTop: 1984,
  prevHeight: 160,
  nextHeight: 280,
  prevScRect: { top: 80, bottom: 680 },
  prevIframeRect: { top: -200, bottom: -40 },
});
assert.strictEqual(sc.scrollTop, 2104, "post-click anchor keeps wg top pinned (2120 - 16 = 2104)");

// Manual wheel cancels post-click anchor
sc.dispatch("wheel");
wg._docTop = 2220;
ctl.onEmbeddedResize({
  prevScrollTop: 2104,
  prevHeight: 280,
  nextHeight: 380,
  prevScRect: { top: 80, bottom: 680 },
  prevIframeRect: { top: 2400, bottom: 2680 },
});
assert.strictEqual(sc.scrollTop, 2104, "after wheel, below-viewport resize keeps user scrollTop");

// 6. Manual scroll down into new batch auto-clears pill
__now += 1000;
sc.scrollTop = 100;
sc.scrollHeight = 4000;
const msg3 = addMsgNode(13, 3000, 300);
ctl.onIncomingItems([{ item: { kind: "assistant", text: "Later reply" }, el: msg3, key: 13, isNewBlock: true }]);
assert.strictEqual(pillBtn.classList.contains("visible"), true);
assert.strictEqual(pillText.textContent, "New message");
assert.strictEqual(pillCount.hidden, true);

// Scroll halfway -> still below viewport -> pill stays visible
sc.scrollTop = 2000;
sc.dispatch("scroll");
assert.strictEqual(pillBtn.classList.contains("visible"), true);

// Scroll down so msg3 (docTop=3000) enters viewport [2460..3060] -> pill auto-clears!
sc.scrollTop = 2460;
sc.dispatch("scroll");
assert.strictEqual(pillBtn.classList.contains("visible"), false, "manual scroll into batch auto-clears pill");

// 7. Intervening user_self inside an incoming payload while a prior batch is active
//    re-anchors batchStartEl to the NEW assistant message after user_self (never stale).
sc.scrollTop = 100;
sc.scrollHeight = 5000;
const msg4 = addMsgNode(14, 3400, 200);
const msg5User = addMsgNode(15, 3650, 100);
const msg6 = addMsgNode(16, 3800, 220);
ctl.onIncomingItems([{ item: { kind: "assistant", text: "Old unseen" }, el: msg4, key: 14, isNewBlock: true }]);
assert.strictEqual(ctl.getBatchStartEl(), msg4);
ctl.onIncomingItems([
  { item: { kind: "user", sender: "You", text: "Follow up" }, el: msg5User, key: 15, isNewBlock: true },
  { item: { kind: "assistant", text: "New reply after user" }, el: msg6, key: 16, isNewBlock: true },
]);
assert.strictEqual(ctl.getBatchStartEl(), msg6, "intervening user_self must re-anchor batchStartEl to newest reply");
assert.strictEqual(pillText.textContent, "New message");

// 8. Keyboard scroll on document (keyTarget) clears post-click anchor even when
//    #threadScroll has no tabindex/focus, while ignoring typing in TEXTAREA/INPUT.
pillBtn.dispatch("click");
assert.strictEqual(sc.scrollTop, 3784, "click anchors msg6 top (3800 - 16 = 3784)");
// Typing Space in composer textarea must NOT cancel active anchor
docMock.dispatch("keydown", { key: " ", target: { tagName: "TEXTAREA" } });
msg6._docTop = 3860;
sc.scrollHeight = 5100;
ctl.onEmbeddedResize({
  prevScrollTop: 3784,
  prevHeight: 100,
  nextHeight: 160,
  prevScRect: { top: 80, bottom: 680 },
  prevIframeRect: { top: -200, bottom: -100 },
});
assert.strictEqual(sc.scrollTop, 3844, "typing in TEXTAREA keeps active post-click anchor");
// Pressing PageDown on document.body DOES cancel active anchor
docMock.dispatch("keydown", { key: "PageDown", target: { tagName: "BODY" } });
msg6._docTop = 3960;
ctl.onEmbeddedResize({
  prevScrollTop: 3844,
  prevHeight: 160,
  nextHeight: 260,
  prevScRect: { top: 80, bottom: 680 },
  prevIframeRect: { top: 4100, bottom: 4260 },
});
assert.strictEqual(sc.scrollTop, 3844, "PageDown on document clears anchor so resize keeps user scrollTop");

// 9. Council-style innerHTML re-render detaches batchStartEl -> controller recovers via data-msg-index
__now += 1000;
sc.scrollTop = 100;
sc.scrollHeight = 5600;
const councilOld = addMsgNode(17, 4200, 200);
ctl.onIncomingItems([{ item: { kind: "assistant", text: "Council turn" }, el: councilOld, key: 17, isNewBlock: true }]);
assert.strictEqual(ctl.getBatchStartEl(), councilOld);
// Simulate innerHTML replacement
councilOld.isConnected = false;
innerChildren.splice(innerChildren.indexOf(councilOld), 1);
const councilFresh = addMsgNode(17, 4200, 200);
assert.strictEqual(ctl.getBatchStartEl(), councilFresh, "detached node recovers via data-msg-index re-query");
pillBtn.dispatch("click");
assert.strictEqual(sc.scrollTop, 4184, "click after council innerHTML re-render anchors fresh node top");

// 10. Second-click race cleans up first scrollend listener/timer + destroy() detaches all listeners
__now += 1000;
sc._deferScrollEnd = true;
sc.scrollTop = 100;
sc.scrollHeight = 6400;
const race1 = addMsgNode(18, 4600, 200);
const race2 = addMsgNode(19, 5400, 200);
ctl.onIncomingItems([{ item: { kind: "assistant", text: "Batch A" }, el: race1, key: 18, isNewBlock: true }]);
pillBtn.dispatch("click");
assert.strictEqual(sc._listenerCount("scrollend"), 1, "first smooth scroll attaches 1 scrollend listener");
ctl.onIncomingItems([{ item: { kind: "assistant", text: "Batch B" }, el: race2, key: 19, isNewBlock: true }]);
assert.strictEqual(pillBtn.classList.contains("visible"), true, "offscreen Batch B shows pill during click 1");
pillBtn.dispatch("click");
assert.strictEqual(sc._listenerCount("scrollend"), 1, "second click cleans up first scrollend listener (no leak/race)");
assert.strictEqual(sc.scrollTop, 5384, "second click anchors Batch B top");
sc._deferScrollEnd = false;
sc.dispatch("scrollend");
assert.strictEqual(sc._listenerCount("scrollend"), 0, "scrollend settles and cleans up listener");

ctl.destroy();
assert.strictEqual(sc.__wdNewMsgScroll, undefined, "destroy removes scrollEl handle");
assert.strictEqual(docMock._listenerCount("keydown"), 0, "destroy removes keyTarget listener");
assert.strictEqual(sc._listenerCount("scroll"), 0, "destroy removes scrollEl listeners");
assert.strictEqual(pillBtn._listenerCount("click"), 0, "destroy removes pillBtn click listener");

console.log("WP_E3L_18_CTL_OK");
"""


class TestNoScrollFlickerNodeUnit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = INDEX_HTML.read_text(encoding="utf-8")
        cls.sm_src = _extract_block(html, _MARKER_SM, _MARKER_SM_END)
        cls.ctl_src = _extract_block(html, _MARKER_CTL, _MARKER_CTL_END)
        # Strip the trailing global `const newMsgScroll = ...` instantiation so the
        # factory `createNewMessageScrollController` can be exercised standalone.
        idx = cls.ctl_src.index("const newMsgScroll = createNewMessageScrollController(")
        cls.ctl_factory_src = cls.ctl_src[:idx]

    def test_state_machine_scenarios_in_node(self):
        proc = _run_node(self.sm_src + "\n" + _JS_SM_TESTS, "wp_e3l_18_sm.js")
        self.assertEqual(proc.returncode, 0, f"SM Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("WP_E3L_18_SM_OK", proc.stdout)

    def test_controller_scenarios_in_node(self):
        proc = _run_node(self.sm_src + "\n" + self.ctl_factory_src + "\n" + _JS_CTL_TESTS, "wp_e3l_18_ctl.js")
        self.assertEqual(proc.returncode, 0, f"CTL Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("WP_E3L_18_CTL_OK", proc.stdout)


# ---------------------------------------------------------------------------
# Group 4: Hermetic Playwright E2E Tests (Dark & Light Themes)
# ---------------------------------------------------------------------------


def _make_initial_transcript_lines(count: int = 10) -> str:
    lines = []
    for i in range(count):
        lines.append(json.dumps({
            "type": "user",
            "message": {"content": [{"type": "text", "text": f"Seed user prompt #{i + 1}"}]},
        }))
        body = "\n\n".join(
            f"Paragraph {p + 1} of seeded assistant reply #{i + 1}: "
            + ("Steady reading viewport without any sudden scroll jumps. " * 4)
            for p in range(3)
        )
        lines.append(json.dumps({
            "type": "assistant",
            "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": body}]},
        }))
    return "\n".join(lines) + "\n"


def _make_multipart_incoming_batch() -> str:
    """Multi-part assistant turn: thinking + tool_use + tool_result + prose + HTML report card + action card."""
    html_card = (
        "Here is the live telemetry summary:\n\n"
        "```html\n"
        "<div style='padding:16px;font-family:sans-serif'>"
        "<h3>Telemetry Report</h3>"
        "<p>Zero scroll flicker verified across dark and light modes.</p>"
        "<div style='height:260px'>Expanded metric panel content</div>"
        "</div>\n"
        "```"
    )
    action_card = (
        "Ready for next step:\n\n"
        "```action-card\n"
        + json.dumps({
            "id": "card-wp-e3l-18-test",
            "title": "Proceed with rollout?",
            "category": "approval",
            "summary": "Confirm batch scroll anchoring behavior.",
            "options": [
                {"id": "ship", "label": "Ship now", "recommended": True},
                {"id": "hold", "label": "Hold"},
            ],
        })
        + "\n```"
    )
    prose = "\n\n".join(
        f"Incoming batch prose section {k + 1}: "
        + ("This multi-part message must never yank the reader's scroll position. " * 5)
        for k in range(3)
    )
    events = [
        {
            "type": "assistant",
            "message": {
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "thinking", "thinking": "Inspecting viewport scroll anchor geometry."},
                    {"type": "tool_use", "id": "tu-batch-1", "name": "Read", "input": {"path": "packages/wolfeden/index.html"}},
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu-batch-1", "content": "ok: read 120 lines"},
                ],
            },
        },
        {
            "type": "assistant",
            "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": prose}]},
        },
        {
            "type": "assistant",
            "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": html_card}]},
        },
        {
            "type": "assistant",
            "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": action_card}]},
        },
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _make_single_tall_reply(marker: str) -> str:
    text = f"{marker}\n\n" + "\n\n".join(
        f"Section {i + 1}: " + ("Long follow-up content extending well below the viewport fold. " * 6)
        for i in range(6)
    )
    return json.dumps({
        "type": "assistant",
        "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": text}]},
    }) + "\n"


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestNoScrollFlickerPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium verification in both Dark & Light themes."""

    def setUp(self):
        super().setUp()
        self.events_path = pathlib.Path(self.runs_dir) / "smoke-beta-1.events.jsonl"
        self.meta_path = pathlib.Path(self.runs_dir) / "smoke-beta-1.meta.json"
        meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        meta["role"] = "alpha"
        meta["status"] = "running"
        self.meta_path.write_text(json.dumps(meta), encoding="utf-8")
        self.events_path.write_text(_make_initial_transcript_lines(10), encoding="utf-8")
        _server._invalidate_sessions_cache()

    def _append_events(self, raw_jsonl: str):
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(raw_jsonl)

    def _run_theme_suite(self, theme: str):
        page_errors = []
        console_errors = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 840})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )

            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => document.querySelectorAll('#threadInner .msg-assistant').length >= 10",
                timeout=15000,
            )

            # 1. Initial open preserves scroll-to-bottom and hides pill
            init_state = page.evaluate(
                """() => {
                  const sc = document.getElementById('threadScroll');
                  const pill = document.getElementById('newMsgPillBtn');
                  return {
                    scrollTop: sc.scrollTop,
                    maxScroll: sc.scrollHeight - sc.clientHeight,
                    pillVisible: pill.classList.contains('visible'),
                    pillAriaHidden: pill.getAttribute('aria-hidden'),
                  };
                }"""
            )
            self.assertGreater(init_state["maxScroll"], 600, f"[{theme}] thread must overflow vertically")
            self.assertLessEqual(
                abs(init_state["maxScroll"] - init_state["scrollTop"]),
                120,
                f"[{theme}] initial thread open must start at bottom: {init_state}",
            )
            self.assertFalse(init_state["pillVisible"], f"[{theme}] pill must be hidden on initial open")
            self.assertEqual(init_state["pillAriaHidden"], "true")

            # 2. User scrolls up to read earlier messages (scrollTop = 240)
            page.evaluate(
                """() => {
                  const sc = document.getElementById('threadScroll');
                  sc.scrollTop = 240;
                  sc.dispatchEvent(new Event('scroll'));
                }"""
            )
            page.wait_for_timeout(120)
            before_batch = page.evaluate(
                """() => ({
                  scrollTop: document.getElementById('threadScroll').scrollTop,
                  childCount: document.getElementById('threadInner').children.length,
                })"""
            )
            self.assertAlmostEqual(before_batch["scrollTop"], 240, delta=2)

            # 3. Incoming multi-part batch arrives (work group + prose + HTML report card + action card)
            self._append_events(_make_multipart_incoming_batch())
            page.wait_for_function(
                "() => document.querySelectorAll('#threadInner .msg-assistant').length >= 13",
                timeout=15000,
            )
            # Wait briefly for any async iframe resize postMessage to land too.
            page.wait_for_timeout(350)

            after_batch = page.evaluate(
                """(prevChildCount) => {
                  const sc = document.getElementById('threadScroll');
                  const inner = document.getElementById('threadInner');
                  const pill = document.getElementById('newMsgPillBtn');
                  const pillText = document.getElementById('newMsgPillText');
                  const pillCount = document.getElementById('newMsgPillCount');
                  const composer = document.getElementById('composerWrap');
                  const pillRect = pill.getBoundingClientRect();
                  const compRect = composer.getBoundingClientRect();
                  const cs = getComputedStyle(pill);
                  function parseRgb(str) {
                    const m = /rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/.exec(str || '');
                    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : [0, 0, 0];
                  }
                  function relLum([r, g, b]) {
                    const a = [r, g, b].map((v) => {
                      const s = v / 255;
                      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                    });
                    return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
                  }
                  const l1 = relLum(parseRgb(cs.color));
                  const l2 = relLum(parseRgb(cs.backgroundColor));
                  const contrast = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                  const firstNewEl = inner.children[prevChildCount];
                  return {
                    scrollTop: sc.scrollTop,
                    pillVisible: pill.classList.contains('visible'),
                    pillAriaHidden: pill.getAttribute('aria-hidden'),
                    pillTabIndex: pill.getAttribute('tabindex'),
                    pillText: pillText.textContent,
                    pillCountHidden: pillCount.hidden,
                    pillCountText: pillCount.textContent,
                    pillBottom: pillRect.bottom,
                    composerTop: compRect.top,
                    contrast,
                    firstNewClass: firstNewEl ? firstNewEl.className : '',
                    hasIframe: Boolean(inner.querySelector('iframe.html-report-iframe')),
                  };
                }""",
                before_batch["childCount"],
            )
            self.assertAlmostEqual(
                after_batch["scrollTop"],
                before_batch["scrollTop"],
                delta=1.5,
                msg=f"[{theme}] incoming multi-part batch yanked scrollTop: {before_batch} -> {after_batch}",
            )
            self.assertTrue(after_batch["pillVisible"], f"[{theme}] New messages pill must be visible")
            self.assertEqual(after_batch["pillAriaHidden"], "false")
            self.assertEqual(after_batch["pillTabIndex"], "0")
            self.assertEqual(after_batch["pillText"], "New messages")
            self.assertFalse(after_batch["pillCountHidden"], f"[{theme}] multi-message batch must show count badge")
            self.assertEqual(after_batch["pillCountText"], "3")
            self.assertLessEqual(
                after_batch["pillBottom"],
                after_batch["composerTop"] + 2,
                f"[{theme}] pill must float above composerWrap",
            )
            self.assertGreaterEqual(
                after_batch["contrast"],
                4.5,
                f"[{theme}] pill must meet WCAG AA contrast >= 4.5:1 (got {after_batch['contrast']:.2f})",
            )
            self.assertIn("work-group", after_batch["firstNewClass"], f"[{theme}] first batch element is the work-group")
            self.assertTrue(after_batch["hasIframe"], f"[{theme}] HTML report card iframe should render")

            # 4. Clicking the pill clears it & anchors TOP of FIRST batch element to TOP of viewport
            page.click("#newMsgPillBtn")
            page.wait_for_function(
                "() => !document.getElementById('newMsgPillBtn').classList.contains('visible')",
                timeout=3000,
            )
            # Wait for smooth scroll animation to settle cleanly.
            page.evaluate(
                """() => new Promise((resolve) => {
                  const sc = document.getElementById('threadScroll');
                  let last = sc.scrollTop;
                  let stableFrames = 0;
                  const deadline = performance.now() + 2500;
                  function tick() {
                    const cur = sc.scrollTop;
                    if (Math.abs(cur - last) < 0.5 && cur > 400) {
                      stableFrames += 1;
                      if (stableFrames >= 6) { resolve(); return; }
                    } else {
                      stableFrames = 0;
                      last = cur;
                    }
                    if (performance.now() >= deadline) { resolve(); return; }
                    requestAnimationFrame(tick);
                  }
                  requestAnimationFrame(tick);
                })"""
            )
            after_click = page.evaluate(
                """(prevChildCount) => {
                  const sc = document.getElementById('threadScroll');
                  const inner = document.getElementById('threadInner');
                  const pill = document.getElementById('newMsgPillBtn');
                  const firstBatchEl = inner.children[prevChildCount];
                  const lastBatchEl = inner.children[inner.children.length - 1];
                  const scRect = sc.getBoundingClientRect();
                  const firstRect = firstBatchEl.getBoundingClientRect();
                  const lastRect = lastBatchEl.getBoundingClientRect();
                  return {
                    pillVisible: pill.classList.contains('visible'),
                    pillAriaHidden: pill.getAttribute('aria-hidden'),
                    firstOffsetFromTop: firstRect.top - scRect.top,
                    lastOffsetFromTop: lastRect.top - scRect.top,
                    scrollTop: sc.scrollTop,
                    maxScroll: sc.scrollHeight - sc.clientHeight,
                  };
                }""",
                before_batch["childCount"],
            )
            self.assertFalse(after_click["pillVisible"])
            self.assertEqual(after_click["pillAriaHidden"], "true")
            self.assertGreaterEqual(
                after_click["firstOffsetFromTop"],
                -4,
                f"[{theme}] first batch element must not be clipped above viewport: {after_click}",
            )
            self.assertLessEqual(
                after_click["firstOffsetFromTop"],
                40,
                f"[{theme}] first batch element must anchor cleanly near TOP of viewport: {after_click}",
            )
            self.assertGreater(
                after_click["lastOffsetFromTop"],
                after_click["firstOffsetFromTop"] + 150,
                f"[{theme}] must anchor top of batch, NOT drop mid-batch/bottom: {after_click}",
            )

            # 5. Parked at bottom BEFORE a new tall message arrives -> STILL never yanks,
            #    shows singular 'New message', and auto-clears when user manually scrolls down.
            bottom_before = page.evaluate(
                """() => {
                  const sc = document.getElementById('threadScroll');
                  sc.scrollTop = sc.scrollHeight - sc.clientHeight;
                  sc.dispatchEvent(new Event('scroll'));
                  return {
                    scrollTop: sc.scrollTop,
                    childCount: document.getElementById('threadInner').children.length,
                  };
                }"""
            )
            page.wait_for_timeout(120)

            self._append_events(_make_single_tall_reply("TAIL_BATCH_MARKER_WP_E3L_18"))
            page.wait_for_function(
                "() => document.querySelectorAll('#threadInner .msg-assistant').length >= 14",
                timeout=15000,
            )
            page.wait_for_timeout(200)

            bottom_after = page.evaluate(
                """() => {
                  const sc = document.getElementById('threadScroll');
                  const pill = document.getElementById('newMsgPillBtn');
                  const pillText = document.getElementById('newMsgPillText');
                  const pillCount = document.getElementById('newMsgPillCount');
                  return {
                    scrollTop: sc.scrollTop,
                    pillVisible: pill.classList.contains('visible'),
                    pillText: pillText.textContent,
                    pillCountHidden: pillCount.hidden,
                  };
                }"""
            )
            self.assertAlmostEqual(
                bottom_after["scrollTop"],
                bottom_before["scrollTop"],
                delta=1.5,
                msg=f"[{theme}] parked-at-bottom viewport must NOT auto-yank on incoming message: {bottom_before} -> {bottom_after}",
            )
            self.assertTrue(bottom_after["pillVisible"], f"[{theme}] pill must appear for unseen tail message")
            self.assertEqual(bottom_after["pillText"], "New message")
            self.assertTrue(bottom_after["pillCountHidden"], f"[{theme}] single new message hides count badge")

            # Manually scroll down 160px so the newest batch start enters viewport -> auto-clears!
            cleared_on_scroll = page.evaluate(
                """() => {
                  const sc = document.getElementById('threadScroll');
                  sc.scrollTop = sc.scrollTop + 160;
                  sc.dispatchEvent(new Event('scroll'));
                  const pill = document.getElementById('newMsgPillBtn');
                  return {
                    pillVisible: pill.classList.contains('visible'),
                    pillAriaHidden: pill.getAttribute('aria-hidden'),
                  };
                }"""
            )
            self.assertFalse(cleared_on_scroll["pillVisible"], f"[{theme}] manual scroll into batch must auto-clear pill")
            self.assertEqual(cleared_on_scroll["pillAriaHidden"], "true")

            browser.close()

        self.assertEqual(page_errors, [], f"[{theme}] unexpected page errors: {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] unexpected console errors: {console_errors}")

    def test_dark_theme_no_scroll_flicker_and_pill(self):
        self._run_theme_suite("dark")

    def test_light_theme_no_scroll_flicker_and_pill(self):
        self._run_theme_suite("light")


if __name__ == "__main__":
    unittest.main()
