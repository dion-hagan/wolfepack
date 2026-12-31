"""wp-06a.96 — chat scroll-to-hide chrome + unified header health pill.

Hermetic checks only (no browser required). Coverage:

  (a) the direction-symmetric 20px scroll hide, the 2000ms idle restore and the
      never-hide pin/guards - as pure state-machine scenarios, through the real
      controller with the companion module wired in on a fake clock, and inside
      the companion idle-restore module itself;
  (b) the .main.chat-chrome-hidden collapse of all four chrome targets;
  (c) the #cockpitHealthStrip ghost-strip kill rule and its expanded tray;
  (d) the unified #tdHeaderHealthPill: mount, Dark/Light + iPad/iOS styling,
      computeUnifiedHealthPill() rules, toggle wiring and the zero-DOM-loss IDs;
  (e) the repo hygiene gates: Monolith Freeze budget (index.html net <= +30
      lines, zero new inline named functions) and the generic-copy check.

The Node scenarios reuse the wp-obl harness blocks from
tests/test_chat_chrome_autohide.py (marker extraction, fake clock/DOM harness,
scenario helpers) so both beads exercise the same shipped source.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
CSS_WAVE2 = WOLFEDEN_DIR / "css" / "ui-polish-wave2.css"
JS_AUTOHIDE = WOLFEDEN_DIR / "js" / "chat-chrome-autohide.js"
JS_WAVE2 = WOLFEDEN_DIR / "js" / "ui-polish-wave2.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import test_chat_chrome_autohide as _ctl  # noqa: E402  (shared harness)
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_HTML = INDEX_HTML.read_bytes().decode("utf-8")
_CSS = CSS_WAVE2.read_bytes().decode("utf-8")
_JS_W2 = JS_WAVE2.read_bytes().decode("utf-8")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_node(js: str, ok_marker: str, runner_name: str) -> str:
    """Write `js` to a temp file, run it with node, assert exit 0 + marker."""
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not available")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        runner = pathlib.Path(tmp) / runner_name
        runner.write_text(js, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(runner)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=90,
        )
    if proc.returncode != 0:
        raise AssertionError(
            "node scenario failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr)
        )
    if ok_marker not in proc.stdout:
        raise AssertionError(
            "marker %r missing from stdout:\n%s" % (ok_marker, proc.stdout)
        )
    return proc.stdout


def _sm_prefix() -> str:
    """_JS_SM_HELPERS + the state machine extracted from index.html."""
    sm_src = _ctl._extract_block(_HTML, _ctl._MARKER_SM, _ctl._MARKER_SM_END)
    return "\n".join((_ctl._JS_SM_HELPERS, sm_src))


def _ctl_prefix() -> str:
    """Harness + companion-module prologue + SM + controller + helpers.

    The prologue must run before the controller IIFE, which reads
    window.WolfeDenChatChromeAutoHide at load time.
    """
    sm_src = _ctl._extract_block(_HTML, _ctl._MARKER_SM, _ctl._MARKER_SM_END)
    ctl_src = _ctl._extract_block(_HTML, _ctl._MARKER_CTL, _ctl._MARKER_CTL_END)
    prologue = (
        "// wp-06a.96: the companion idle-restore module is wired before the\n"
        "// controller IIFE reads window.WolfeDenChatChromeAutoHide.\n"
        "global.window.WolfeDenChatChromeAutoHide = require(__MODULE_PATH__);"
    ).replace("__MODULE_PATH__", json.dumps(str(JS_AUTOHIDE)))
    # The shared harness fakes setTimeout but NOT clearTimeout, and the
    # controller resolves both clock functions at CTL evaluation time (index.html
    # wires idleRestore at the top level of the controller block), before any
    # scenario runs. Without a working clearTimeout the module's cancel() on
    # re-arm is a no-op against the fake queue and a stale idle timer leaks
    # (instrumentation: the baseline timer due 2500 survived the t=600 re-arm
    # and fired early at 2599, revealing the chrome).
    clearTimeout_shim = (
        "// wp-06a.96: clearTimeout shim for the fake-clock harness.\n"
        "const __wp96HarnessClearTimeout = global.clearTimeout;\n"
        "global.clearTimeout = function (id) {\n"
        "  const idx = __timers.findIndex(function (t) { return t.id === id; });\n"
        "  if (idx >= 0) __timers.splice(idx, 1);\n"
        "  if (typeof __wp96HarnessClearTimeout === \"function\") __wp96HarnessClearTimeout(id);\n"
        "};"
    )
    return "\n".join((_ctl._JS_CTL_HARNESS, clearTimeout_shim, prologue, sm_src, ctl_src, _ctl._JS_CTL_HELPERS))


def _css_rule(anchor: str) -> str:
    """The first CSS rule whose selector text contains `anchor`."""
    idx = _CSS.index(anchor)
    brace = _CSS.index("{", idx)
    end = _CSS.index("}", brace)
    return _CSS[idx:end + 1]


def _html_line(marker: str) -> str:
    """The single index.html line containing `marker`."""
    hits = [line for line in _HTML.splitlines() if marker in line]
    assert len(hits) == 1, "expected exactly one line containing %r, got %d" % (marker, len(hits))
    return hits[0]


# ---------------------------------------------------------------------------
# (a1) The companion idle-restore module on a fake clock
# ---------------------------------------------------------------------------

_JS_MODULE_TIMER = r'''
// --- wp-06a.96 module: exports + idle-restore timer semantics ---
const assert = require("assert");
const mod = require(__MODULE_PATH__);

assert.strictEqual(typeof mod.createIdleRestoreTimer, "function");
assert.strictEqual(mod.HIDE_SCROLL_PX, 20);
assert.strictEqual(mod.IDLE_RESTORE_MS, 2000);

// Fake clock: the module resolves setTimeout/clearTimeout at call time.
let now = 0, seq = 0, pending = [];
const fakeSet = function (fn, ms) { const id = ++seq; pending.push({ id: id, due: now + ms, fn: fn }); return id; };
const fakeClear = function (id) { pending = pending.filter(function (t) { return t.id !== id; }); };
const drain = function () {
  const due = pending.filter(function (t) { return t.due <= now; });
  pending = pending.filter(function (t) { return t.due > now; });
  due.forEach(function (t) { t.fn(); });
};

// An absent or invalid delayMs falls back to IDLE_RESTORE_MS.
const mk = function (opts) {
  return mod.createIdleRestoreTimer(Object.assign({ setTimeout: fakeSet, clearTimeout: fakeClear }, opts));
};
assert.strictEqual(mk({ onFire: function () {} }).delayMs, 2000);
assert.strictEqual(mk({ delayMs: 0, onFire: function () {} }).delayMs, 2000);
assert.strictEqual(mk({ delayMs: NaN, onFire: function () {} }).delayMs, 2000);
assert.strictEqual(mk({ delayMs: -5, onFire: function () {} }).delayMs, 2000);
assert.strictEqual(mk({ delayMs: 1500, onFire: function () {} }).delayMs, 1500);

let fires = 0;
const t = mk({ delayMs: 2000, onFire: function () { fires += 1; } });
assert.strictEqual(t.isActive(), false, "a fresh timer is not armed");
t.schedule();
assert.strictEqual(t.isActive(), true);

now = 1999; drain();
assert.strictEqual(fires, 0, "nothing fires before the full 2000ms");
now = 2000; drain();
assert.strictEqual(fires, 1, "the timer fires at exactly 2000ms");
assert.strictEqual(t.isActive(), false, "the timer is spent after firing");

// schedule() re-arms: it cancels the pending timer and restarts the countdown.
t.schedule();                 // now=2000 -> due 4000
now = 3000; t.schedule();     // re-arm cancels due-4000 -> due 5000
now = 4999; drain();
assert.strictEqual(fires, 1, "the cancelled timer stayed dead and the re-arm is not due");
now = 5000; drain();
assert.strictEqual(fires, 2, "the re-armed timer fires 2000ms after the LAST schedule");

// clear() cancels a pending timer; clearing while idle is a safe no-op.
t.schedule();
assert.strictEqual(t.isActive(), true);
t.clear();
assert.strictEqual(t.isActive(), false);
now = 999999; drain();
assert.strictEqual(fires, 2, "a cleared timer never fires");
t.clear();

// With no injected clock the real setTimeout is used: arm + clear must not throw.
const t2 = mod.createIdleRestoreTimer({ delayMs: 2000, onFire: function () {} });
t2.schedule();
assert.strictEqual(t2.isActive(), true);
t2.clear();
assert.strictEqual(t2.isActive(), false);

console.log("MODULE96_IDLE_TIMER_OK");
'''.replace("__MODULE_PATH__", json.dumps(str(JS_AUTOHIDE)))


_JS_MODULE_ACTIVITY = r'''
// --- wp-06a.96 / brg_72eb3fd44d module: attachIdleActivityListeners semantics ---
const assert = require("assert");
const mod = require(__MODULE_PATH__);
assert.strictEqual(typeof mod.attachIdleActivityListeners, "function");

function makeTarget(throwOnOptions) {
  const listeners = {};
  const recordedOpts = [];
  return {
    recordedOpts: recordedOpts,
    listenerCount: function (type) { return (listeners[type] || []).length; },
    addEventListener: function (type, fn, opts) {
      if (throwOnOptions && opts && typeof opts === "object") {
        throw new TypeError("options not supported");
      }
      recordedOpts.push({ type: type, opts: opts });
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    removeEventListener: function (type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter(function (f) { return f !== fn; });
    },
    dispatch: function (type, ev) {
      (listeners[type] || []).slice().forEach(function (fn) { fn(ev); });
    },
  };
}

// Guarded no-op when target or onActivity is missing.
assert.strictEqual(typeof mod.attachIdleActivityListeners(null, {}).detach, "function");
assert.strictEqual(typeof mod.attachIdleActivityListeners(makeTarget(false), {}).detach, "function");

// Passive listeners attached for mousemove, pointermove, touchmove, touchend.
const target = makeTarget(false);
let hidden = false;
let hits = 0;
const handle = mod.attachIdleActivityListeners(target, {
  isHidden: function () { return hidden; },
  onActivity: function () { hits += 1; },
});
assert.deepStrictEqual(
  target.recordedOpts.map(function (r) { return [r.type, Boolean(r.opts && r.opts.passive)]; }),
  [["mousemove", true], ["pointermove", true], ["touchmove", true], ["touchend", true]]
);

// While not hidden: mouse/pointer/touch events are no-ops.
target.dispatch("mousemove", { clientX: 10, clientY: 20 });
target.dispatch("pointermove", { clientX: 11, clientY: 21 });
target.dispatch("touchmove", {});
target.dispatch("touchend", {});
assert.strictEqual(hits, 0, "activity while visible must not fire onActivity");

// While hidden: distinct coords fire onActivity; duplicate coords are ignored.
hidden = true;
target.dispatch("mousemove", { clientX: 100, clientY: 200 });
assert.strictEqual(hits, 1);
target.dispatch("mousemove", { clientX: 100, clientY: 200 });
target.dispatch("pointermove", { clientX: 100, clientY: 200 });
assert.strictEqual(hits, 1, "synthetic identical coords must be ignored");
target.dispatch("pointermove", { clientX: 105, clientY: 200 });
assert.strictEqual(hits, 2);

// Missing/non-numeric coords still count as activity.
target.dispatch("pointermove", {});
assert.strictEqual(hits, 3);

// Touch events while hidden always count as activity.
target.dispatch("touchmove", {});
target.dispatch("touchend", {});
assert.strictEqual(hits, 5);

// When !isHidden(), last seen coords are cleared so returning to the same
// point during a later hide cycle counts as real activity again.
hidden = false;
target.dispatch("mousemove", { clientX: 999, clientY: 999 });
assert.strictEqual(hits, 5);
hidden = true;
target.dispatch("mousemove", { clientX: 105, clientY: 200 });
assert.strictEqual(hits, 6, "coords cleared while visible allow reuse after re-hide");

// detach() removes all four listeners cleanly.
handle.detach();
assert.strictEqual(target.listenerCount("mousemove"), 0);
assert.strictEqual(target.listenerCount("pointermove"), 0);
assert.strictEqual(target.listenerCount("touchmove"), 0);
assert.strictEqual(target.listenerCount("touchend"), 0);
target.dispatch("mousemove", { clientX: 1, clientY: 2 });
assert.strictEqual(hits, 6);

// Fallback when addEventListener rejects options objects.
const legacy = makeTarget(true);
let legacyHits = 0;
const legacyHandle = mod.attachIdleActivityListeners(legacy, {
  isHidden: function () { return true; },
  onActivity: function () { legacyHits += 1; },
});
legacy.dispatch("mousemove", { clientX: 4, clientY: 5 });
assert.strictEqual(legacyHits, 1, "legacy addEventListener fallback works");
legacyHandle.detach();

console.log("MODULE96_IDLE_ACTIVITY_OK");
'''.replace("__MODULE_PATH__", json.dumps(str(JS_AUTOHIDE)))


class TestCompanionIdleModule(unittest.TestCase):
    def test_exports_and_timer_semantics(self) -> None:
        _run_node(_JS_MODULE_TIMER, "MODULE96_IDLE_TIMER_OK", "run_wp06a96_module.js")

    def test_attach_idle_activity_listeners(self) -> None:
        _run_node(_JS_MODULE_ACTIVITY, "MODULE96_IDLE_ACTIVITY_OK", "run_wp06a96_activity.js")


# ---------------------------------------------------------------------------
# (a2) State-machine scenarios: symmetry, idle restore, never-hide
# ---------------------------------------------------------------------------

_JS_SM_96_BIDIRECTIONAL = r'''
// --- wp-06a.96 SM: direction-symmetric 20px hide + edge gating ---

// Down: 19 accumulates but stays visible; the 20th pixel hides.
let st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, scrollEvent(100, 0));    // baseline
st = stepChatChromeAutoHide(st, scrollEvent(119, 100));  // +19
assert.strictEqual(st.hidden, false, "+19 must not hide");
st = stepChatChromeAutoHide(st, scrollEvent(120, 200)); // +1 more -> 20
assert.strictEqual(st.hidden, true, "+1 more crosses the 20px threshold");
assert.strictEqual(st.lastReason, "scroll-down");

// Up: symmetric - the retired 38px reveal-era threshold is gone.
st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, scrollEvent(500, 0));    // baseline mid-thread
st = stepChatChromeAutoHide(st, scrollEvent(481, 100));  // -19
assert.strictEqual(st.hidden, false, "-19 must not hide");
st = stepChatChromeAutoHide(st, scrollEvent(480, 200)); // -1 more -> 20
assert.strictEqual(st.hidden, true, "-20 hides exactly like +20");
assert.strictEqual(st.lastReason, "scroll-up");

// Same-direction accumulation across scrolls: 10 + 10 hides.
st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
st = stepChatChromeAutoHide(st, scrollEvent(110, 100)); // +10
st = stepChatChromeAutoHide(st, scrollEvent(120, 200)); // +10 more
assert.strictEqual(st.hidden, true, "two 10px scrolls accumulate to the 20px threshold");

// Edge gating: neither direction hides inside the top or bottom edge zones.
st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, scrollEvent(10, 0));     // inside the 40px top edge
st = stepChatChromeAutoHide(st, scrollEvent(35, 100));   // +25 but the top edge gates
assert.strictEqual(st.hidden, false, "the top edge blocks the hide");
st = stepChatChromeAutoHide(st, scrollEvent(2495, 200)); // distFromBottom 5 -> bottom edge
assert.strictEqual(st.hidden, false, "the bottom edge blocks the hide");

// Just outside the bottom edge (distFromBottom 61 > 60) an up scroll hides.
st = stepChatChromeAutoHide(st, scrollEvent(2439, 300)); // -56, no longer edge-gated
assert.strictEqual(st.hidden, true, "outside the bottom edge the hide applies");
assert.strictEqual(st.lastReason, "scroll-up");

console.log("SM96_BIDIRECTIONAL_OK");
'''

_JS_SM_96_IDLE = r'''
// --- wp-06a.96 SM: idle-restore event purity ---
function hiddenAt130() {
  let s = createChatChromeAutoHideState();
  s = stepChatChromeAutoHide(s, scrollEvent(100, 0));
  s = stepChatChromeAutoHide(s, scrollEvent(130, 100));
  assert.strictEqual(s.hidden, true);
  return s;
}

// Idle restore reveals hidden chrome and records the transition.
const prev = hiddenAt130();
const prevSnap = snap(prev);
const out = stepChatChromeAutoHide(prev, { type: "idle-restore", nowMs: 2200 });
assert.strictEqual(out.hidden, false, "idle restore reveals hidden chrome");
assert.strictEqual(out.lastReason, "idle-restore");
assert.strictEqual(out.lastTransitionMs, 2200);
assert.strictEqual(out.downAccum, 0);
assert.strictEqual(out.upAccum, 0);
assert.notStrictEqual(out, prev);
assert.deepStrictEqual(snap(prev), prevSnap, "idle restore must not mutate prevState");

// Idle restore while already visible is a no-op reveal.
let v = createChatChromeAutoHideState();
v = stepChatChromeAutoHide(v, scrollEvent(100, 0));
v = stepChatChromeAutoHide(v, scrollEvent(105, 100)); // +5, stays visible
v = stepChatChromeAutoHide(v, { type: "idle-restore", nowMs: 3000 });
assert.strictEqual(v.hidden, false);
assert.strictEqual(v.downAccum, 0);
assert.strictEqual(v.upAccum, 0);
assert.strictEqual(v.lastScrollTop, 105, "the scroll position survives the idle no-op");
assert.strictEqual(v.lastReason, "init", "a visible idle restore records no transition");
assert.strictEqual(v.lastTransitionMs, null);

// The SM idle-restore branch is a pure reveal: it reveals even when disabled.
// (The controller's onFire gate keeps the pinned case timer-free - see the
// CTL96_PINNED scenario below.)
let p = createChatChromeAutoHideState({ enabled: false });
p.hidden = true; // force-hidden pinned state
p = stepChatChromeAutoHide(p, { type: "idle-restore", nowMs: 500 });
assert.strictEqual(p.hidden, false, "the pure idle-restore branch reveals regardless of pin");

console.log("SM96_IDLE_OK");
'''

_JS_SM_96_NEVER_HIDE = r'''
// --- wp-06a.96 SM: pinned + guards never hide, in either direction ---

// Pinned OFF: no scroll in either direction ever hides.
let st = createChatChromeAutoHideState({ enabled: false });
st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
st = stepChatChromeAutoHide(st, scrollEvent(400, 100)); // +300
st = stepChatChromeAutoHide(st, scrollEvent(60, 200));  // -340
assert.strictEqual(st.hidden, false, "pinned chrome never hides");

// The six guards block the hide in both directions, and a guard event reveals.
const GUARD_NAMES = ["composerFocused", "hasDraftText", "hasAttachments", "overlayOpen", "headerHovered", "footerHovered"];
for (const g of GUARD_NAMES) {
  const guards = {};
  guards[g] = true;

  let s = createChatChromeAutoHideState();
  s = stepChatChromeAutoHide(s, scrollEvent(100, 0));
  s = stepChatChromeAutoHide(s, scrollEvent(220, 100, { guards: guards })); // +120 down
  assert.strictEqual(s.hidden, false, g + ": guards block the down-scroll hide");
  s = stepChatChromeAutoHide(s, scrollEvent(60, 200, { guards: guards }));  // -160 up
  assert.strictEqual(s.hidden, false, g + ": guards block the up-scroll hide too");

  // Hidden + a guard event: reveals at once (guards beat the idle timer).
  let h = createChatChromeAutoHideState();
  h = stepChatChromeAutoHide(h, scrollEvent(100, 0));
  h = stepChatChromeAutoHide(h, scrollEvent(130, 100));
  assert.strictEqual(h.hidden, true);
  h = stepChatChromeAutoHide(h, { type: "guard", guards: guards, nowMs: 150 });
  assert.strictEqual(h.hidden, false, g + ": a guard event reveals");
  assert.strictEqual(h.lastReason, "guard");
}

// While hidden, an up scroll never reveals: wp-06a.96 removed the 38px
// up-scroll reveal; only idle restore, guards, pills, edges and the pin reveal.
let h2 = createChatChromeAutoHideState();
h2 = stepChatChromeAutoHide(h2, scrollEvent(100, 0));
h2 = stepChatChromeAutoHide(h2, scrollEvent(130, 100));
h2 = stepChatChromeAutoHide(h2, scrollEvent(92, 600)); // -38 up
assert.strictEqual(h2.hidden, true, "an up scroll cannot reveal while hidden");
assert.strictEqual(h2.lastReason, "scroll-down");
assert.strictEqual(h2.upAccum, 38, "the up intent is tracked but never reveals");

console.log("SM96_NEVER_HIDE_OK");
'''


class TestSmScenarios(unittest.TestCase):
    def _run(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        _run_node("\n".join((_sm_prefix(), js_block)), ok_marker, runner_name)

    def test_bidirectional_hide_and_edge_gating(self) -> None:
        self._run(_JS_SM_96_BIDIRECTIONAL, "SM96_BIDIRECTIONAL_OK", "run_wp06a96_sm_bidir.js")

    def test_idle_restore_purity(self) -> None:
        self._run(_JS_SM_96_IDLE, "SM96_IDLE_OK", "run_wp06a96_sm_idle.js")

    def test_never_hide_pin_and_guards(self) -> None:
        self._run(_JS_SM_96_NEVER_HIDE, "SM96_NEVER_HIDE_OK", "run_wp06a96_sm_never.js")


# ---------------------------------------------------------------------------
# (a3) Controller integration with the companion module wired in
# ---------------------------------------------------------------------------

_JS_CTL_96_IDLE = r'''
// --- wp-06a.96 CTL: the 2s idle restore through the real controller ---
// (_ctl_prefix carries the clearTimeout shim for the fake-clock harness: the
// controller resolves the clock at CTL evaluation time, before scenarios run.)
__reducedMotion = false; // the default animated path
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll();  // baseline (t=500)
advance(100);
E.threadScroll.scrollTop = 125; fireScroll();  // +25 -> hides (t=600)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "a 25px scroll-down hides the chrome");
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "false", "the pill arms on hide");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "scroll-down");

// The idle timer is armed for t=2600 (600 + 2000). At 1999ms of idle the
// chrome is still hidden.
advance(1999); flushTimers(); flushRaf(2); // t=2599
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "still hidden at 1999ms of scroll idle");

// At exactly 2000ms the idle timer fades the chrome back - with no further scroll.
advance(1); flushTimers(); flushRaf(3); // t=2600
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "idle-restore");

// Re-arm through the controller: a quiet scroll refreshes the position, then a
// 25px scroll hides again and arms a NEW 2s window.
advance(600); // t=3200, past any self-scroll suppression from the restore
E.threadScroll.scrollTop = 125; fireScroll(); // delta 0: keeps the gap <= 600
advance(450); // t=3650
E.threadScroll.scrollTop = 150; fireScroll(); // +25 -> hides
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "scrolling again hides after the restore");
advance(1999); flushTimers();
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "the re-armed window has not elapsed");
advance(1); flushTimers(); flushRaf(3);
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "idle-restore");

console.log("CTL96_IDLE_RESTORE_OK");
'''

_JS_CTL_96_PINNED = r'''
// --- wp-06a.96 CTL: pinned OFF never hides and never arms the idle timer ---
__reducedMotion = true;
chatChromeAutoHide.init();
E.hdrChromeAutoHideBtn.__dispatch("click", {}); // ON -> pinned OFF
assert.strictEqual(chatChromeAutoHide.isEnabled(), false);
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline
advance(100);
E.threadScroll.scrollTop = 900; fireScroll(); // +800 - would hide when enabled
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "pinned chrome survives an 800px scroll");
assert.strictEqual(chatChromeAutoHide.isHidden(), false);

// No timer was ever armed: a deep flush changes nothing.
advance(2500); flushTimers(); flushRaf(2);
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "pinned: no idle restore fired");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "init");

console.log("CTL96_PINNED_NEVER_HIDE_OK");
'''

_JS_CTL_96_GUARDS = r'''
// --- wp-06a.96 CTL: typing/focus/hover guards block the hide; idle takes over ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);

// (a) Composer focus + draft text: a 120px scroll must not hide.
document.activeElement = E.replyInput;
document.__dispatch("focusin", {});
E.replyInput.value = "draft in progress";
E.replyInput.__dispatch("input", {});
E.threadScroll.scrollTop = 100;
chatChromeAutoHide.reset("guard-baseline");
advance(450);
E.threadScroll.scrollTop = 220; fireScroll(); // +120
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "composer focus/draft must prevent the hide");
E.replyInput.value = "";
document.activeElement = null;
chatChromeAutoHide.reset("guard-clean");

// (b) Header hover: pointerenter blocks the hide, pointerleave lifts it.
E.threadHeader.__dispatch("pointerenter", {});
E.threadScroll.scrollTop = 100;
chatChromeAutoHide.reset("hover-baseline");
advance(450);
E.threadScroll.scrollTop = 220; fireScroll();
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "header hover must prevent the hide");
E.threadHeader.__dispatch("pointerleave", {});
chatChromeAutoHide.reset("hover-clean");

// (c) Guards lifted: the same scroll hides, and the idle timer restores at 2s.
advance(450);
E.threadScroll.scrollTop = 340; fireScroll(); // +120 -> hides
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "with the guards lifted the scroll hides");
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "false");
advance(2000); flushTimers(); flushRaf(2);
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "idle-restore");

console.log("CTL96_GUARDS_OK");
'''


_JS_CTL_96_IDLE_ACTIVITY = r'''
// --- wp-06a.96 / brg_72eb3fd44d CTL: mouse, pointer, synthetic & touch idle ---
__reducedMotion = false;
chatChromeAutoHide.init();
setHiddenThread();

// mousemove while NOT hidden is a no-op (never starts a restore timer).
advance(500); // t=500
document.__dispatch("mousemove", { clientX: 50, clientY: 60 });
assert.strictEqual(__timers.length, 0, "mousemove while visible must not arm idle timer");

// Scroll +25px hides chrome at t=600 -> initial idle restore due at t=2600.
E.threadScroll.scrollTop = 100; fireScroll();
advance(100); // t=600
E.threadScroll.scrollTop = 125; fireScroll();
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "scroll hides chrome");

// Moving mouse at t=2100 (1500ms after hide) resets the 2000ms timer -> due t=4100.
advance(1500); // t=2100
document.__dispatch("mousemove", { clientX: 120, clientY: 300 });
advance(500); flushTimers(); flushRaf(2); // t=2600 (original 2000ms mark)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "mousemove at 1500ms prevents restore at 2000ms");

// Still hidden at t=4099; restores at t=4100 (2000ms after mouse stopped).
advance(1499); flushTimers(); flushRaf(2); // t=4099
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "still hidden 1999ms after mousemove");
advance(1); flushTimers(); flushRaf(3); // t=4100
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "idle-restore");

// pointermove resets timer and NEVER immediately unhides chrome.
advance(600); // t=4700
E.threadScroll.scrollTop = 125; fireScroll();
advance(450); // t=5150
E.threadScroll.scrollTop = 150; fireScroll(); // hides -> due t=7150
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
advance(1500); // t=6650
document.__dispatch("pointermove", { clientX: 200, clientY: 310 });
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "pointermove must never immediately reveal");
advance(500); flushTimers(); flushRaf(2); // t=7150
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "pointermove prevented restore at original 2000ms");

// Repeated synthetic mousemove with identical clientX/clientY must NOT hold timer forever.
advance(500); // t=7650
document.__dispatch("mousemove", { clientX: 200, clientY: 310 }); // identical coords -> ignored
advance(500); // t=8150
document.__dispatch("mousemove", { clientX: 200, clientY: 310 }); // identical coords -> ignored
advance(500); flushTimers(); flushRaf(3); // t=8650 (exactly 2000ms after t=6650)
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "idle-restore");

// Touch fallback (iPad/iOS): touchmove + touchend while hidden reset timer;
// chrome restores cleanly 2000ms after touchend.
advance(600); // t=9250
E.threadScroll.scrollTop = 150; fireScroll();
advance(450); // t=9700
E.threadScroll.scrollTop = 175; fireScroll(); // hides -> due t=11700
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
advance(1400); // t=11100
document.__dispatch("touchmove", {}); // resets -> due t=13100
advance(1000); flushTimers(); flushRaf(2); // t=12100
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "touchmove keeps chrome hidden past original deadline");
document.__dispatch("touchend", {}); // resets -> due t=14100
advance(1999); flushTimers(); flushRaf(2); // t=14099
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "still hidden 1999ms after touchend");
advance(1); flushTimers(); flushRaf(3); // t=14100
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "idle-restore");

console.log("CTL96_IDLE_ACTIVITY_OK");
'''


class TestControllerIdleRestore(unittest.TestCase):
    def _run(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        _run_node("\n".join((_ctl_prefix(), js_block)), ok_marker, runner_name)

    def test_idle_restore_fires_at_two_seconds(self) -> None:
        self._run(_JS_CTL_96_IDLE, "CTL96_IDLE_RESTORE_OK", "run_wp06a96_ctl_idle.js")

    def test_idle_restore_waits_for_mouse_pointer_and_touch_idle(self) -> None:
        self._run(_JS_CTL_96_IDLE_ACTIVITY, "CTL96_IDLE_ACTIVITY_OK", "run_wp06a96_ctl_activity.js")

    def test_pinned_off_never_hides_or_arms(self) -> None:
        self._run(_JS_CTL_96_PINNED, "CTL96_PINNED_NEVER_HIDE_OK", "run_wp06a96_ctl_pinned.js")

    def test_guards_block_then_idle_takes_over(self) -> None:
        self._run(_JS_CTL_96_GUARDS, "CTL96_GUARDS_OK", "run_wp06a96_ctl_guards.js")


# ---------------------------------------------------------------------------
# (d1) computeUnifiedHealthPill rules (pure helper, run in Node)
# ---------------------------------------------------------------------------

_JS_W2_96_PILL = r'''
// --- wp-06a.96 wave2: computeUnifiedHealthPill rules ---
const assert = require("assert");
const w2 = require(__W2_PATH__);
assert.strictEqual(typeof w2.computeUnifiedHealthPill, "function");
const c = w2.computeUnifiedHealthPill;

// Both healthy: plain "Healthy" - never "Healthy · Recovery ...".
let r = c({ status: "healthy" }, { text: "Recovery · Healthy" }, {});
assert.strictEqual(r.tone, "healthy");
assert.strictEqual(r.label, "Healthy");
r = c({}, {}, {});
assert.strictEqual(r.label, "Healthy");
r = c();
assert.strictEqual(r.tone, "healthy");
assert.strictEqual(r.label, "Healthy");

// Pulse phase suffixes.
assert.strictEqual(c({ status: "healthy" }, { text: "Recovery · Healthy" }, { phase: "wind_down" }).label, "Healthy · Pulse wind-down");
assert.strictEqual(c({ status: "healthy" }, {}, { phase: "wind_down" }).label, "Healthy · Pulse wind-down");
assert.strictEqual(c({}, {}, { phase: "lock_drain" }).label, "Healthy · Pulse lock");
assert.strictEqual(c({}, {}, { phase: "lock" }).label, "Healthy · Pulse lock");
assert.strictEqual(c({}, {}, { phase: "sprint" }).label, "Healthy");
assert.strictEqual(c({}, {}, { phase: "unknown-phase" }).label, "Healthy");

// Pack-only alerts keep the pack tone and label.
r = c({ status: "degraded" }, {}, {});
assert.strictEqual(r.tone, "warn");
assert.strictEqual(r.label, "Degraded");
r = c({ status: "critical" }, {}, {});
assert.strictEqual(r.tone, "danger");
assert.strictEqual(r.label, "Critical");
r = c({ status: "attention" }, {}, {});
assert.strictEqual(r.tone, "warn");
assert.strictEqual(r.label, "Attention");
r = c({ status: "warn" }, {}, {});
assert.strictEqual(r.tone, "warn");
r = c({ tone: "degraded", label: "Custom pack label" }, {}, {});
assert.strictEqual(r.tone, "warn");
assert.strictEqual(r.label, "Custom pack label");
r = c({ status: "critical", label: "All hands" }, {}, {});
assert.strictEqual(r.tone, "danger");
assert.strictEqual(r.label, "All hands");

// Recovery-only alerts (pack healthy): the formatted recovery label is kept.
r = c({ status: "healthy" }, { text: "Recovery · 2 at risk", severity: "warn" }, {});
assert.strictEqual(r.tone, "warn");
assert.strictEqual(r.label, "Recovery · 2 at risk");
r = c({ status: "healthy" }, { text: "Recovery · 5 at risk", severity: "danger" }, {});
assert.strictEqual(r.tone, "danger");
assert.strictEqual(r.label, "Recovery · 5 at risk");
r = c({ status: "healthy" }, { tone: "danger", label: "Storage copy failing" }, {});
assert.strictEqual(r.tone, "danger");
assert.strictEqual(r.label, "Storage copy failing");
// Unavailable/no-severity recovery text is not an alert: healthy wins.
r = c({ status: "healthy" }, { text: "Recovery · Unavailable" }, {});
assert.strictEqual(r.tone, "healthy");
assert.strictEqual(r.label, "Healthy");

// Both alerting: the worst tone wins, label is "<pack> · Recovery alert".
// Warn-severity recovery cases use "2 at risk": formatRecoveryPill
// auto-escalates >=3 at risk to danger regardless of the passed severity.
r = c({ status: "critical" }, { text: "Recovery · 3 at risk", severity: "warn" }, {});
assert.strictEqual(r.tone, "danger");
assert.strictEqual(r.label, "Critical · Recovery alert");
r = c({ status: "degraded" }, { text: "Recovery · 3 at risk", severity: "danger" }, {});
assert.strictEqual(r.tone, "danger");
assert.strictEqual(r.label, "Degraded · Recovery alert");
r = c({ status: "attention" }, { text: "Recovery · 2 at risk", severity: "warn" }, {});
assert.strictEqual(r.tone, "warn");
assert.strictEqual(r.label, "Attention · Recovery alert");

console.log("W2_96_PILL_OK");
'''.replace("__W2_PATH__", json.dumps(str(JS_WAVE2)))


class TestUnifiedPillHelpers(unittest.TestCase):
    def test_compute_unified_health_pill(self) -> None:
        _run_node(_JS_W2_96_PILL, "W2_96_PILL_OK", "run_wp06a96_w2_pill.js")


# ---------------------------------------------------------------------------
# (b/c/d2) Static CSS invariants
# ---------------------------------------------------------------------------


class TestCssInvariants(unittest.TestCase):
    def test_ghost_strip_kill_rule(self) -> None:
        rule = _css_rule("#cockpitHealthStrip:not(.is-health-expanded) {")
        for prop in [
            "display: none !important",
            "height: 0 !important",
            "min-height: 0 !important",
            "max-height: 0 !important",
            "padding: 0 !important",
            "margin: 0 !important",
            "border: 0 !important",
            "overflow: hidden !important",
        ]:
            self.assertIn(prop, rule)

    def test_expanded_tray_rule_and_child_reveal(self) -> None:
        tray = _css_rule("#cockpitHealthStrip.is-health-expanded {")
        self.assertIn("display: flex !important", tray)
        self.assertIn("min-height: 36px", tray)
        self.assertIn("position: relative", tray)
        self.assertIn("z-index: 30", tray)
        self.assertIn("overflow: visible", tray)
        # The tray re-shows the pills the collapsed strip hides inline.
        # (Anchor on the FIRST selector so the slice spans the whole list.)
        reveal = _css_rule("#cockpitHealthStrip.is-health-expanded #cockpitPrCiPill")
        self.assertIn("display: inline-flex !important", reveal)
        for pill_id in ["#cockpitPrCiPill", "#cockpitGuardPill", "#cockpitOpenBeadsBtn", "#cockpitZeroDropPill"]:
            self.assertIn(pill_id, reveal)

    def test_collapse_covers_all_four_targets_and_wins_by_order(self) -> None:
        rule = _css_rule(".main.chat-chrome-hidden #threadHeader,")
        for target in ["#threadHeader", "#threadRoutingBanner", "#cockpitHealthStrip", "#composerWrap"]:
            self.assertIn(target, rule)
        for prop in [
            "max-height: 0 !important",
            "min-height: 0 !important",
            "height: 0 !important",
            "margin-top: 0 !important",
            "margin-bottom: 0 !important",
            "padding-top: 0 !important",
            "padding-bottom: 0 !important",
            "border-top-width: 0 !important",
            "border-bottom-width: 0 !important",
            "opacity: 0 !important",
            "visibility: hidden !important",
            "pointer-events: none !important",
            "overflow: hidden !important",
        ]:
            self.assertIn(prop, rule)
        # Declaration order: the tray rule precedes the collapse rule, so an
        # expanded tray still hides when the chat chrome collapses.
        self.assertGreater(
            _CSS.index(".main.chat-chrome-hidden #threadHeader,"),
            _CSS.index("#cockpitHealthStrip.is-health-expanded {"),
        )

    def test_pill_base_and_tone_styling(self) -> None:
        pill = _css_rule("#tdHeaderHealthPill {")
        for prop in [
            "display: inline-flex",
            "height: 27px",
            "max-width: 320px",
            "border-radius: 999px",
            "cursor: pointer",
            "border: 1px solid var(--w2-rule-strong)",
            "background: var(--w2-elev)",
            "color: var(--w2-ink)",
        ]:
            self.assertIn(prop, pill)
        self.assertIn("170ms", pill, "the pill matches the inline 170ms fade recipe")
        self.assertIn("#tdHeaderHealthPill:hover", _CSS)
        self.assertIn("#tdHeaderHealthPill:focus-visible", _CSS)
        dot = _css_rule("#tdHeaderHealthPill .td-health-dot {")
        self.assertIn("background: var(--w2-sage)", dot)
        self.assertIn('#tdHeaderHealthPill[data-tone="warn"] .td-health-dot { background: var(--w2-warn); }', _CSS)
        self.assertIn('#tdHeaderHealthPill[data-tone="danger"] .td-health-dot { background: var(--w2-danger); }', _CSS)
        label = _css_rule("#tdHeaderHealthPill .td-health-label {")
        self.assertIn("text-overflow: ellipsis", label)
        self.assertIn("white-space: nowrap", label)

    def test_pill_light_theme_overrides(self) -> None:
        # All three light-theme prefixes lead each of the three override groups.
        for prefix in [':root[data-theme="light"]', "body.theme-light", "body.light"]:
            self.assertGreaterEqual(_CSS.count(prefix + " #tdHeaderHealthPill"), 3)
        light_base = _css_rule('body.light #tdHeaderHealthPill {')
        self.assertIn("background: #fffdf9", light_base)
        self.assertIn("border-color: rgba(15, 23, 42, 0.18)", light_base)
        self.assertIn("color: #1e293b", light_base)
        light_warn = _css_rule('body.light #tdHeaderHealthPill[data-tone="warn"] {')
        self.assertIn("border-color: rgba(154, 100, 0, 0.4)", light_warn)
        light_danger = _css_rule('body.light #tdHeaderHealthPill[data-tone="danger"] {')
        self.assertIn("border-color: rgba(173, 45, 40, 0.4)", light_danger)

    def test_pill_responsive_and_reduced_motion(self) -> None:
        self.assertIn("@media (max-width: 1024px)", _CSS)
        self.assertIn("#tdHeaderHealthPill { max-width: 220px; }", _CSS)
        self.assertIn("@media (max-width: 768px)", _CSS)
        self.assertIn("#tdHeaderHealthPill { max-width: 150px; font-size: 11px; padding: 0 8px; height: 26px; }", _CSS)
        self.assertIn("#tdHeaderHealthPill .td-health-dot { width: 7px; height: 7px; }", _CSS)
        self.assertIn("@media (prefers-reduced-motion: reduce)", _CSS)
        self.assertIn("#tdHeaderHealthPill { transition: none; }", _CSS)

    def test_health_pill_class_not_in_retired_rule(self) -> None:
        # The wp-06a.92 retired-selector rule keeps exactly its seven selectors;
        # .td-hdr-health-pill left the list in wp-06a.96 (it survives only
        # inside the explanatory comment above the rule).
        start = _CSS.index(".td-filters-toggle-row,")
        block = _CSS[start:_CSS.index("}", start)]
        selectors = [s.strip() for s in block[:block.index("{")].split(",")]
        self.assertEqual(len(selectors), 7)
        self.assertNotIn(".td-hdr-health-pill", selectors)
        self.assertNotIn(".td-hdr-health-pill", block)


# ---------------------------------------------------------------------------
# (d3) Static index.html invariants
# ---------------------------------------------------------------------------


class TestHtmlInvariants(unittest.TestCase):
    def test_six_zero_dom_loss_ids_stay_mounted(self) -> None:
        for dom_id in [
            "cockpitHealthStrip",
            "cockpitHealthBadge",
            "cockpitZeroDropPill",
            "pulsePillBtn",
            "tdHeaderHealthPill",
            "taskRecoveryDrawer",
        ]:
            self.assertIn('id="%s"' % dom_id, _HTML, "#%s must stay mounted (zero-DOM-loss)" % dom_id)

    def test_pill_mounted_inside_thread_header(self) -> None:
        header_idx = _HTML.index('id="threadHeader"')
        pill_idx = _HTML.index('id="tdHeaderHealthPill"')
        banner_idx = _HTML.index('id="threadRoutingBanner"')
        self.assertGreater(pill_idx, header_idx, "the pill sits after the thread header opens")
        self.assertLess(pill_idx, banner_idx, "the pill sits before the routing banner")
        pill_line = _html_line('id="tdHeaderHealthPill"')
        self.assertIn("td-hdr-health-pill", pill_line)
        self.assertIn('aria-controls="cockpitHealthStrip"', pill_line)
        self.assertIn('aria-expanded="false"', pill_line)
        self.assertIn('data-tone="healthy"', pill_line)
        self.assertIn('class="td-health-dot"', pill_line)
        self.assertIn('id="tdHeaderHealthLabel"', pill_line)

    def test_script_load_order(self) -> None:
        wave2 = _HTML.index('/js/ui-polish-wave2.js')
        autohide = _HTML.index('/js/chat-chrome-autohide.js')
        wave3 = _HTML.index('/js/ui-polish-wave3.js')
        self.assertLess(wave2, autohide, "chat-chrome-autohide.js loads after ui-polish-wave2.js")
        self.assertLess(autohide, wave3, "chat-chrome-autohide.js loads before ui-polish-wave3.js")

    def test_sm_defaults_and_idle_branch(self) -> None:
        # wp-06a.96 replaced the directional thresholds with one bidirectional one.
        self.assertIn("hideScrollPx: 20,", _HTML)
        self.assertNotIn("revealUpPx", _HTML)
        self.assertNotIn("hideDownPx", _HTML)
        # The pure idle-restore branch + its controller wiring.
        self.assertEqual(_HTML.count('if (event.type === "idle-restore") {'), 1)
        self.assertIn('next.lastReason = "idle-restore";', _HTML)
        self.assertIn('{ type: "idle-restore", nowMs: nowMs() }', _HTML)
        self.assertIn("WolfeDenChatChromeAutoHide", _HTML)
        self.assertIn("IDLE_RESTORE_MS", _HTML)
        self.assertIn("idleRestore.schedule();", _HTML)
        self.assertIn("attachIdleActivityListeners", _HTML)
        # The expanded health tray joins the chrome-collapse list; the chrome
        # class itself is still toggled on the main pane.
        self.assertIn("is-health-expanded", _HTML)
        self.assertIn("chat-chrome-hidden", _HTML)


# ---------------------------------------------------------------------------
# (d4) wave2 JS wiring (static)
# ---------------------------------------------------------------------------


class TestWave2JsWiring(unittest.TestCase):
    def test_pill_sync_and_toggle_wiring(self) -> None:
        for fragment in [
            "computeUnifiedHealthPill",
            "readUnifiedPillInputs",
            "syncUnifiedHealthPill",
            "setupUnifiedPillToggle",
            "tdHeaderHealthLabel",
            "cockpitHealthBadge",
            "pulsePillBtn",
            "cockpitZeroDropPill",
            "is-health-expanded",
            "aria-expanded",
            "data-w2-unified-wired",
            "chat-chrome-hidden",
        ]:
            self.assertIn(fragment, _JS_W2)
        # Each helper is defined once and referenced at least once more.
        self.assertGreaterEqual(_JS_W2.count("syncUnifiedHealthPill"), 2)
        self.assertGreaterEqual(_JS_W2.count("setupUnifiedPillToggle"), 2)
        self.assertGreaterEqual(_JS_W2.count("computeUnifiedHealthPill"), 2)

    def test_tray_collapses_with_chat_chrome_and_observers(self) -> None:
        # syncUnifiedHealthPill removes is-health-expanded while the chrome is
        # hidden; main.main is resolved through a guarded querySelector.
        self.assertIn('querySelector("main.main")', _JS_W2)
        self.assertRegex(_JS_W2, r'attributeFilter:\s*\[\s*"class"\s*\]')


# ---------------------------------------------------------------------------
# (e) Repo hygiene gates
# ---------------------------------------------------------------------------


def _spawnable_python() -> str:
    """A python executable CreateProcess can actually launch.

    Under this session's sandbox sys.executable can be a redirected alias
    path that does not exist on disk (WinError 2 on spawn); shutil.which
    finds the real launcher. In a normal environment sys.executable exists
    and is used first.
    """
    for cand in (sys.executable, shutil.which("python"), shutil.which("python3")):
        if cand and pathlib.Path(cand).exists():
            return cand
    raise RuntimeError("no spawnable python interpreter found")


class TestRepoHygieneGates(unittest.TestCase):
    def test_monolith_freeze_budget(self) -> None:
        proc = subprocess.run(
            [_spawnable_python(), str(ROOT / "scripts" / "check-monolith-freeze.py"), "--strict", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(ROOT), timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-1000:])
        report = json.loads(proc.stdout)
        self.assertEqual(report["schema"], "monolith-freeze/v1")
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["violations"], 0)
        index_entries = [f for f in report["frozen_files"] if f["file"].endswith("index.html")]
        self.assertEqual(len(index_entries), 1, "index.html must appear in the frozen-file report")
        net = index_entries[0]["net_lines"]
        # The task budget is +30 net lines (the checker's own limit is +80).
        # Zero new inline named functions is covered by the empty violations list.
        self.assertLessEqual(net, 30, "index.html grew by %d net lines (budget +30)" % net)

    def test_generic_copy_gate(self) -> None:
        proc = subprocess.run(
            [_spawnable_python(), str(ROOT / "scripts" / "check-generic-copy.py"), "--strict"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(ROOT), timeout=240,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:])

    def test_node_check_on_changed_js(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available")
        for js_path in (JS_AUTOHIDE, JS_WAVE2):
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            self.assertEqual(
                proc.returncode, 0,
                "%s failed node --check:\n%s" % (js_path.name, proc.stderr),
            )

    def test_lf_no_bom(self) -> None:
        paths = [
            INDEX_HTML, CSS_WAVE2, JS_WAVE2, JS_AUTOHIDE,
            pathlib.Path(__file__).resolve(),
            ROOT / "tests" / "test_chat_chrome_autohide.py",
            ROOT / "tests" / "test_classic_unified_layout.py",
        ]
        for path in paths:
            data = path.read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"), "%s has a UTF-8 BOM" % path.name)
            self.assertNotIn(b"\r", data, "%s contains CR bytes (CRLF)" % path.name)


if __name__ == "__main__":
    unittest.main()