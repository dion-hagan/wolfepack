#!/usr/bin/env python3
"""Hermetic tests for the chat chrome auto-hide feature (Bead wp-obl).

The feature lives entirely in ``packages/wolfeden/index.html``:

* a CSS block (``/* --- Chat Chrome Auto-Hide (wp-obl) --- */``) with the
  collapse transitions, hover-reveal strips, floating pill and light-theme
  parity rules;
* a pure, DOM-free hysteresis state machine
  (``// --- Chat Chrome Auto-Hide Hysteresis State Machine (wp-obl) ---``);
* a controller IIFE that drives the machine against the real DOM
  (``// --- Chat Chrome Auto-Hide Controller (wp-obl) ---``).

The suite mirrors ``tests/test_dispatch_action_cards.py`` /
``tests/test_local_file_preview.py`` and is organised in three groups:

1. Static invariants: file hygiene, ``node --check`` over every inline
   ``<script>`` block, the CSS rules, the HTML elements/attributes, the
   ``el`` registry wiring and the lifecycle hooks.
2. The pure state machine, extracted verbatim between its marker comments
   and executed in throwaway Node processes (no browser, no DOM, no network).
3. The controller, extracted verbatim and executed in Node against a
   simulated DOM (fake clock, manual rAF/timer queues, mock elements) so the
   hide/reveal DOM states, zero-jump compensation and guards are covered.

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load, every Node run happens in a per-test ``tempfile.TemporaryDirectory``,
and no live WolfeDen state is read or written.
"""

from __future__ import annotations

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

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# --- Marker comments delimiting the three wp-obl blocks in index.html -------

_MARKER_CSS = "/* --- Chat Chrome Auto-Hide (wp-obl) --- */"
_MARKER_CSS_END = "/* --- End Chat Chrome Auto-Hide (wp-obl) --- */"
_MARKER_SM = "// --- Chat Chrome Auto-Hide Hysteresis State Machine (wp-obl) ---"
_MARKER_SM_END = "// --- End Chat Chrome Auto-Hide Hysteresis State Machine (wp-obl) ---"
_MARKER_CTL = "// --- Chat Chrome Auto-Hide Controller (wp-obl) ---"
_MARKER_CTL_END = "// --- End Chat Chrome Auto-Hide Controller (wp-obl) ---"

_LS_KEY = "wolfeden_chat_chrome_autohide"


def _extract_inline_js(html: str) -> str:
    """All inline <script> bodies concatenated (same recipe as the siblings)."""
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


def _extract_block(html: str, start_marker: str, end_marker: str) -> str:
    """Slice the text between two marker comments (start marker included)."""
    assert html.count(start_marker) == 1, "marker not unique: %r" % start_marker
    assert html.count(end_marker) == 1, "marker not unique: %r" % end_marker
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


# ---------------------------------------------------------------------------
# Group 2: pure state machine scenarios (run in throwaway Node processes)
# ---------------------------------------------------------------------------

_JS_SM_HELPERS = r'''
const assert = require("assert");

// A scroll event against a long thread by default (3000 - 500 = 2500px overflow).
function scrollEvent(scrollTop, nowMs, opts) {
  const o = opts || {};
  return {
    type: "scroll",
    scrollTop: scrollTop,
    scrollHeight: o.scrollHeight === undefined ? 3000 : o.scrollHeight,
    clientHeight: o.clientHeight === undefined ? 500 : o.clientHeight,
    nowMs: nowMs,
    guards: o.guards,
    chromeHeight: o.chromeHeight,
  };
}

function snap(x) { return JSON.parse(JSON.stringify(x)); }
'''
_JS_SM_DEFAULTS_PURITY = r'''
// --- wp-obl SM: defaults, state factory, purity ---
const D = CHAT_CHROME_AUTOHIDE_DEFAULTS;
assert.strictEqual(D.minOverflowPx, 160);
assert.strictEqual(D.hideScrollPx, 20);
assert.strictEqual(D.pauseResetMs, 600);
assert.strictEqual(D.cooldownMs, 400);
assert.strictEqual(D.topEdgePx, 40);
assert.strictEqual(D.bottomEdgePx, 60);
assert.ok(Object.isFrozen(D), "defaults must be frozen");
assert.strictEqual(CHAT_CHROME_AUTOHIDE_LS_KEY, "wolfeden_chat_chrome_autohide");

// State factory defaults.
const s0 = createChatChromeAutoHideState();
assert.strictEqual(s0.enabled, true);
assert.strictEqual(s0.hidden, false);
assert.strictEqual(s0.downAccum, 0);
assert.strictEqual(s0.upAccum, 0);
assert.strictEqual(s0.lastScrollTop, null);
assert.strictEqual(s0.lastScrollMs, null);
assert.strictEqual(s0.lastTransitionMs, null);
assert.strictEqual(s0.lastReason, "init");
assert.deepStrictEqual(snap(s0.opts), snap(CHAT_CHROME_AUTOHIDE_DEFAULTS));

// opts merging: only finite numbers are accepted, everything else falls back.
const s1 = createChatChromeAutoHideState({ hideScrollPx: 200, revealUpPx: "nope", cooldownMs: NaN, minOverflowPx: Infinity });
assert.strictEqual(s1.opts.hideScrollPx, 200);
assert.strictEqual(s1.opts.revealUpPx, undefined, "the retired revealUpPx key is ignored (wp-06a.96)");
assert.strictEqual(s1.opts.cooldownMs, 400);
assert.strictEqual(s1.opts.minOverflowPx, 160);
assert.strictEqual(createChatChromeAutoHideState(null).enabled, true);
assert.strictEqual(createChatChromeAutoHideState(undefined).enabled, true);
assert.strictEqual(createChatChromeAutoHideState({ enabled: false }).enabled, false);
assert.strictEqual(createChatChromeAutoHideState({ enabled: "yes" }).enabled, true);

// Purity: no event ever mutates prevState, and step always returns a new object.
const base = createChatChromeAutoHideState();
base.lastScrollTop = 100;
base.lastScrollMs = 1000;
const events = [
  scrollEvent(220, 1200),
  scrollEvent(40, 1300),
  { type: "reveal", reason: "hover-top", nowMs: 1300 },
  { type: "idle-restore", nowMs: 1350 },
  { type: "reset", scrollTop: 0, nowMs: 1400, reason: "thread-switch" },
  { type: "sync-scroll", scrollTop: 10, nowMs: 1500 },
  { type: "guard", guards: { composerFocused: true }, nowMs: 1600 },
  { type: "set-enabled", enabled: false, nowMs: 1700 },
  { type: "set-enabled", enabled: true, nowMs: 1800 },
  { type: "unknown-type", nowMs: 1900 },
  null, undefined, "not-an-event", 42,
];
for (const ev of events) {
  const before = snap(base);
  const out = stepChatChromeAutoHide(base, ev);
  assert.deepStrictEqual(snap(base), before, "prevState was mutated by event " + JSON.stringify(ev));
  assert.notStrictEqual(out, base, "step must return a new object");
}

// A hide transition leaves prevState intact.
const orig = createChatChromeAutoHideState();
orig.lastScrollTop = 100;
orig.lastScrollMs = 900;
const origSnap = snap(orig);
const next = stepChatChromeAutoHide(orig, scrollEvent(185, 1000));
assert.strictEqual(next.hidden, true);
assert.strictEqual(next.lastReason, "scroll-down");
assert.deepStrictEqual(snap(orig), origSnap, "the hide transition mutated prevState");

// A null prevState falls back to a fresh default state.
const fromNull = stepChatChromeAutoHide(null, scrollEvent(50, 10));
assert.strictEqual(fromNull.lastScrollTop, 50);
assert.strictEqual(fromNull.lastReason, "init");

console.log("SM_DEFAULTS_AND_PURITY_OK");
'''

_JS_SM_OVERFLOW_GATE = r'''
// --- wp-obl SM: overflow gate (minOverflowPx) ---
// An overflow of 0 / 100 / 160 never hides, even after a 120px down scroll.
for (const overflow of [0, 100, 160]) {
  let st = createChatChromeAutoHideState();
  const sh = 500 + overflow;
  st = stepChatChromeAutoHide(st, scrollEvent(0, 0, { scrollHeight: sh }));
  st = stepChatChromeAutoHide(st, scrollEvent(120, 100, { scrollHeight: sh }));
  assert.strictEqual(st.hidden, false, "overflow=" + overflow + " must never hide");
  assert.strictEqual(st.downAccum, 0, "overflow=" + overflow + ": the gate zeroes the accumulators");
  assert.strictEqual(st.lastReason, "init");
}

// overflow=161 (the first px above the gate) hides: baseline 10 -> 96 (+86).
let st2 = createChatChromeAutoHideState();
st2 = stepChatChromeAutoHide(st2, scrollEvent(10, 0, { scrollHeight: 661 }));
assert.strictEqual(st2.lastScrollTop, 10);
st2 = stepChatChromeAutoHide(st2, scrollEvent(96, 100, { scrollHeight: 661 }));
assert.strictEqual(st2.hidden, true, "overflow=161 activates hiding");
assert.strictEqual(st2.lastReason, "scroll-down");

// overflow=400: 80 -> 100 (+20) hides exactly at the threshold.
let st3 = createChatChromeAutoHideState();
st3 = stepChatChromeAutoHide(st3, scrollEvent(80, 0, { scrollHeight: 900 }));
st3 = stepChatChromeAutoHide(st3, scrollEvent(100, 100, { scrollHeight: 900 }));
assert.strictEqual(st3.hidden, true, "overflow=400 hides at +20");

// While hidden, chromeHeight keeps a medium-height thread stable: the raw
// overflow (150) is below the gate, but 150 + 80 chrome = 230 is above it.
const grownThread = { scrollHeight: 1150, clientHeight: 1000 };
let st4 = createChatChromeAutoHideState();
st4.hidden = true;
st4.lastTransitionMs = 0;
st4.lastScrollTop = 50;
st4.lastScrollMs = 100;
st4 = stepChatChromeAutoHide(st4, scrollEvent(80, 1000, Object.assign({ chromeHeight: 80 }, grownThread)));
assert.strictEqual(st4.hidden, true, "chromeHeight must prevent a premature short-thread reveal");

// Without chromeHeight the same event reveals as "short-thread".
let st5 = createChatChromeAutoHideState();
st5.hidden = true;
st5.lastTransitionMs = 0;
st5.lastScrollTop = 50;
st5.lastScrollMs = 100;
st5 = stepChatChromeAutoHide(st5, scrollEvent(80, 1000, Object.assign({ chromeHeight: 0 }, grownThread)));
assert.strictEqual(st5.hidden, false);
assert.strictEqual(st5.lastReason, "short-thread");

console.log("SM_OVERFLOW_GATE_OK");
'''

_JS_SM_HIDE_THRESHOLD = r'''
// --- wp-obl SM: hide threshold in either direction (hideScrollPx = 20, wp-06a.96) ---
// One event below the threshold does not hide.
let a = createChatChromeAutoHideState();
a = stepChatChromeAutoHide(a, scrollEvent(100, 0));
a = stepChatChromeAutoHide(a, scrollEvent(119, 100)); // +19
assert.strictEqual(a.hidden, false, "+19 must not hide");
assert.strictEqual(a.downAccum, 19);

// Exactly +20 hides.
let b = createChatChromeAutoHideState();
b = stepChatChromeAutoHide(b, scrollEvent(100, 0));
b = stepChatChromeAutoHide(b, scrollEvent(120, 100)); // +20
assert.strictEqual(b.hidden, true, "+20 must hide");
assert.strictEqual(b.lastReason, "scroll-down");
assert.strictEqual(b.downAccum, 0, "the hide transition zeroes the accumulators");

// Accumulation across events: 10 + 9 = 19 stays visible.
let c = createChatChromeAutoHideState();
c = stepChatChromeAutoHide(c, scrollEvent(100, 0));
c = stepChatChromeAutoHide(c, scrollEvent(110, 100)); // +10
assert.strictEqual(c.downAccum, 10);
assert.strictEqual(c.hidden, false);
c = stepChatChromeAutoHide(c, scrollEvent(119, 200)); // +9 -> 19
assert.strictEqual(c.hidden, false, "10 + 9 = 19px must not hide");
assert.strictEqual(c.downAccum, 19);

// Accumulation across events: 10 + 10 = 20 hides.
let d = createChatChromeAutoHideState();
d = stepChatChromeAutoHide(d, scrollEvent(100, 0));
d = stepChatChromeAutoHide(d, scrollEvent(110, 100)); // +10
d = stepChatChromeAutoHide(d, scrollEvent(120, 200)); // +10 -> 20
assert.strictEqual(d.hidden, true, "10 + 10 = 20px must hide");
assert.strictEqual(d.lastReason, "scroll-down");

console.log("SM_HIDE_THRESHOLD_OK");
'''

_JS_SM_PAUSE_REVERSAL = r'''
// --- wp-obl SM: reading pause reset + direction reversal (wp-06a.96 deltas) ---
// Deltas stay under the 20px hide threshold so only the pause/reversal logic
// decides the outcome. A 650ms gap (> 600) resets: 15 at t=100, then 15 at t=750.
let a = createChatChromeAutoHideState();
a = stepChatChromeAutoHide(a, scrollEvent(100, 0));
a = stepChatChromeAutoHide(a, scrollEvent(115, 100)); // +15
assert.strictEqual(a.downAccum, 15);
a = stepChatChromeAutoHide(a, scrollEvent(130, 750)); // gap 650 > 600 -> reset
assert.strictEqual(a.downAccum, 15, "only the post-pause delta counts");
assert.strictEqual(a.hidden, false, "the reading pause must prevent the hide");

// A 601ms gap resets too.
let a2 = createChatChromeAutoHideState();
a2 = stepChatChromeAutoHide(a2, scrollEvent(100, 0));
a2 = stepChatChromeAutoHide(a2, scrollEvent(115, 100));
a2 = stepChatChromeAutoHide(a2, scrollEvent(130, 701)); // gap 601 > 600
assert.strictEqual(a2.downAccum, 15);
assert.strictEqual(a2.hidden, false);

// Exactly a 600ms gap does NOT reset (the condition is > 600): 15 + 15 = 30 hides.
let b = createChatChromeAutoHideState();
b = stepChatChromeAutoHide(b, scrollEvent(100, 0));
b = stepChatChromeAutoHide(b, scrollEvent(115, 100));
b = stepChatChromeAutoHide(b, scrollEvent(130, 700)); // gap 600, not > 600
assert.strictEqual(b.hidden, true, "a 600ms gap must not reset the accumulation");
assert.strictEqual(b.lastReason, "scroll-down");

// Direction reversal resets: 15 down, 10 up, 15 down stays visible; +10 more hides.
let c = createChatChromeAutoHideState();
c = stepChatChromeAutoHide(c, scrollEvent(100, 0));
c = stepChatChromeAutoHide(c, scrollEvent(115, 100)); // +15
assert.strictEqual(c.downAccum, 15);
assert.strictEqual(c.hidden, false);
c = stepChatChromeAutoHide(c, scrollEvent(105, 200)); // -10 reverses
assert.strictEqual(c.downAccum, 0, "reversal resets the down accumulator");
assert.strictEqual(c.upAccum, 10);
assert.strictEqual(c.hidden, false, "10px up is below the 20px hide threshold");
c = stepChatChromeAutoHide(c, scrollEvent(120, 300)); // +15 again
assert.strictEqual(c.upAccum, 0);
assert.strictEqual(c.downAccum, 15);
assert.strictEqual(c.hidden, false, "15px after a reversal must not hide");
c = stepChatChromeAutoHide(c, scrollEvent(130, 400)); // +10 -> 25
assert.strictEqual(c.hidden, true, "15 + 10 = 25px after a reversal hides");
assert.strictEqual(c.lastReason, "scroll-down");

console.log("SM_PAUSE_AND_REVERSAL_OK");
'''

_JS_SM_COOLDOWN = r'''
// --- wp-obl SM: 400ms transition cooldown (anti-flutter) ---
let st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
st = stepChatChromeAutoHide(st, scrollEvent(185, 1000)); // hides at t=1000
assert.strictEqual(st.hidden, true);
assert.strictEqual(st.lastTransitionMs, 1000);

// Inside the cooldown (t=1200, t=1399) scrolls neither hide nor reveal and
// leave no accumulators behind that could bounce later.
st = stepChatChromeAutoHide(st, scrollEvent(125, 1200)); // -60, cooldown 200 < 400
assert.strictEqual(st.hidden, true, "cooldown keeps the chrome hidden");
assert.strictEqual(st.upAccum, 0, "cooldown zeroes accumulators (no delayed bounce)");
st = stepChatChromeAutoHide(st, scrollEvent(115, 1399)); // -10, cooldown 399 < 400
assert.strictEqual(st.hidden, true);
assert.strictEqual(st.upAccum, 0);

// Exactly 400ms after the transition an up scroll no longer reveals: since
// wp-06a.96 only edges, guards, pills, the pin or idle-restore bring the
// chrome back. The accumulator still tracks the upward intent.
st = stepChatChromeAutoHide(st, scrollEvent(77, 1400)); // -38
assert.strictEqual(st.hidden, true, "an up scroll cannot reveal while hidden");
assert.strictEqual(st.lastReason, "scroll-down");
assert.strictEqual(st.lastTransitionMs, 1000, "no transition happened");
assert.strictEqual(st.upAccum, 38);

// A manual reveal re-arms; the cooldown still blocks a quick re-hide.
st = stepChatChromeAutoHide(st, { type: "reveal", reason: "hover-top", nowMs: 1450 });
assert.strictEqual(st.hidden, false);
st = stepChatChromeAutoHide(st, scrollEvent(190, 1600)); // +75, cooldown 150 < 400
assert.strictEqual(st.hidden, false, "cooldown blocks the re-hide");
st = stepChatChromeAutoHide(st, scrollEvent(275, 1900)); // +85, cooldown 450 >= 400
assert.strictEqual(st.hidden, true, "after the cooldown the auto-hide re-arms");
assert.strictEqual(st.lastReason, "scroll-down");

// Flick-to-bottom inside the 400ms cooldown MUST still reveal so the composer
// is never stranded hidden at the end of a thread; a zero-delta resize event
// inside cooldown still stays suppressed against layout flutter.
let flick = createChatChromeAutoHideState();
flick = stepChatChromeAutoHide(flick, scrollEvent(2275, 0, { scrollHeight: 3000, clientHeight: 500 }));
flick = stepChatChromeAutoHide(flick, scrollEvent(2360, 32, { scrollHeight: 3000, clientHeight: 500 })); // +85, dist=140 -> hides
assert.strictEqual(flick.hidden, true);
assert.strictEqual(flick.lastReason, "scroll-down");
// Zero-delta layout resize inside cooldown (clientHeight grew so dist<=60, delta=0): no flutter.
const noDelta = stepChatChromeAutoHide(flick, scrollEvent(2360, 48, { scrollHeight: 3000, clientHeight: 628, chromeHeight: 128 }));
assert.strictEqual(noDelta.hidden, true, "delta=0 layout resize inside cooldown must not flutter");
// Actual user flick arriving at bottom edge 16ms later (delta>0, dist=40<=60): reveals immediately!
flick = stepChatChromeAutoHide(flick, scrollEvent(2460, 48, { scrollHeight: 3000, clientHeight: 500 }));
assert.strictEqual(flick.hidden, false, "fast flick landing at bottom edge inside cooldown reveals composer");
assert.strictEqual(flick.lastReason, "bottom-edge");

console.log("SM_COOLDOWN_OK");
'''

_JS_SM_SYNC_SCROLL = r'''
// --- wp-obl SM: sync-scroll zero-jump compensation stability ---
function hideAt500() {
  let st = createChatChromeAutoHideState();
  st = stepChatChromeAutoHide(st, scrollEvent(415, 0));
  st = stepChatChromeAutoHide(st, scrollEvent(500, 1000)); // +85 -> hides
  assert.strictEqual(st.hidden, true);
  return st;
}

// The programmatic correction 500 -> 428 only re-syncs the position: no
// reveal, no cooldown extension.
let st = hideAt500();
st = stepChatChromeAutoHide(st, { type: "sync-scroll", scrollTop: 428, nowMs: 1200 });
assert.strictEqual(st.lastScrollTop, 428);
assert.strictEqual(st.downAccum, 0);
assert.strictEqual(st.upAccum, 0);
assert.strictEqual(st.hidden, true, "sync-scroll must not reveal");
assert.strictEqual(st.lastTransitionMs, 1000, "sync-scroll must not extend the cooldown");

// The real 5px down scroll is measured from the synced position (433-428=+5),
// not as a -67px upward jump.
st = stepChatChromeAutoHide(st, scrollEvent(433, 1450));
assert.strictEqual(st.hidden, true, "no false reveal after compensation");
assert.strictEqual(st.upAccum, 0);
assert.strictEqual(st.downAccum, 5);

// Contrast: without the sync the same real scroll is measured from the stale
// 500 baseline. An up jump can never reveal since wp-06a.96, but the stale
// baseline makes the NEXT real scroll mis-measure — that is why sync-scroll
// exists.
let st2 = hideAt500();
st2 = stepChatChromeAutoHide(st2, scrollEvent(433, 1450)); // delta = 433 - 500 = -67
assert.strictEqual(st2.hidden, true, "a raw upward jump cannot reveal while hidden");
assert.strictEqual(st2.lastReason, "scroll-down");
assert.strictEqual(st2.lastScrollTop, 433, "the position still tracks the real scroll");

// sync-scroll clamps negatives and keeps the position when scrollTop is absent.
let st3 = createChatChromeAutoHideState();
st3.lastScrollTop = 50;
st3 = stepChatChromeAutoHide(st3, { type: "sync-scroll", scrollTop: -20, nowMs: 10 });
assert.strictEqual(st3.lastScrollTop, 0, "negative scrollTop clamps to 0");
st3 = stepChatChromeAutoHide(st3, { type: "sync-scroll", nowMs: 20 });
assert.strictEqual(st3.lastScrollTop, 0, "sync-scroll without scrollTop keeps the position");

console.log("SM_SYNC_SCROLL_OK");
'''
_JS_SM_HIDE_SYMMETRY = r'''
// --- wp-obl SM: bidirectional hide (hideScrollPx = 20) + idle restore (wp-06a.96) ---
function hiddenAt185() {
  let st = createChatChromeAutoHideState();
  st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
  st = stepChatChromeAutoHide(st, scrollEvent(185, 100)); // hides at t=100
  assert.strictEqual(st.hidden, true);
  return st;
}

// Down: 19px does not hide; 1px more (20 total) hides with reason scroll-down.
let a = createChatChromeAutoHideState();
a = stepChatChromeAutoHide(a, scrollEvent(100, 0));
a = stepChatChromeAutoHide(a, scrollEvent(119, 100)); // +19
assert.strictEqual(a.hidden, false, "19px down must not hide");
a = stepChatChromeAutoHide(a, scrollEvent(120, 200)); // +1 -> 20
assert.strictEqual(a.hidden, true, "19 + 1 = 20px down hides");
assert.strictEqual(a.lastReason, "scroll-down");

// Up: 19px does not hide; 1px more (20 total) hides with reason scroll-up.
let b = createChatChromeAutoHideState();
b = stepChatChromeAutoHide(b, scrollEvent(100, 0));
b = stepChatChromeAutoHide(b, scrollEvent(81, 100)); // -19
assert.strictEqual(b.hidden, false, "19px up must not hide");
assert.strictEqual(b.upAccum, 19);
b = stepChatChromeAutoHide(b, scrollEvent(80, 200)); // -1 -> 20
assert.strictEqual(b.hidden, true, "19 + 1 = 20px up hides");
assert.strictEqual(b.lastReason, "scroll-up");

// Split upward accumulation: 10 + 10 = 20 hides with reason scroll-up.
let e = createChatChromeAutoHideState();
e = stepChatChromeAutoHide(e, scrollEvent(100, 0));
e = stepChatChromeAutoHide(e, scrollEvent(90, 100)); // -10
e = stepChatChromeAutoHide(e, scrollEvent(80, 200)); // -10 -> 20
assert.strictEqual(e.hidden, true, "10 + 10 = 20px up hides");
assert.strictEqual(e.lastReason, "scroll-up");

// While hidden, an up scroll never reveals: wp-06a.96 removed the asymmetric
// 38px up reveal. Only edges, guards, pills, the pin or idle restore show the
// chrome again.
let c = hiddenAt185();
c = stepChatChromeAutoHide(c, scrollEvent(147, 600)); // -38 up
assert.strictEqual(c.hidden, true, "an up scroll cannot reveal while hidden");
assert.strictEqual(c.lastReason, "scroll-down");
assert.strictEqual(c.upAccum, 38);

// Idle restore: hidden chrome fades back with reason idle-restore.
let d = hiddenAt185();
d = stepChatChromeAutoHide(d, scrollEvent(147, 1600)); // up while hidden: no-op
assert.strictEqual(d.hidden, true);
d = stepChatChromeAutoHide(d, { type: "idle-restore", nowMs: 2400 });
assert.strictEqual(d.hidden, false, "idle restore reveals hidden chrome");
assert.strictEqual(d.lastReason, "idle-restore");
assert.strictEqual(d.lastTransitionMs, 2400);
assert.strictEqual(d.downAccum, 0);
assert.strictEqual(d.upAccum, 0, "idle restore resets the accumulators");

// Idle restore while visible is a no-op: reason and transition stay untouched.
let f = createChatChromeAutoHideState();
f = stepChatChromeAutoHide(f, { type: "idle-restore", nowMs: 500 });
assert.strictEqual(f.hidden, false);
assert.strictEqual(f.lastReason, "init");
assert.strictEqual(f.lastTransitionMs, null, "no transition happened");

// Idle restore is a pure reveal branch: it fires whenever the state is hidden.
let g = createChatChromeAutoHideState({ enabled: false });
g.hidden = true;
g = stepChatChromeAutoHide(g, { type: "idle-restore", nowMs: 900 });
assert.strictEqual(g.hidden, false, "idle restore reveals regardless of the pin");

console.log("SM_HIDE_SYMMETRY_OK");
'''

_JS_SM_EDGES = r'''
// --- wp-obl SM: top/bottom edge auto-reveal + edge hide suppression ---
function hiddenAt185() {
  let st = createChatChromeAutoHideState();
  st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
  st = stepChatChromeAutoHide(st, scrollEvent(185, 100));
  assert.strictEqual(st.hidden, true);
  return st;
}

// Scrolling to the top edge (scrollTop <= 40) while hidden reveals "top-edge".
let a = hiddenAt185();
a = stepChatChromeAutoHide(a, scrollEvent(40, 600));
assert.strictEqual(a.hidden, false);
assert.strictEqual(a.lastReason, "top-edge");

let a2 = hiddenAt185();
a2 = stepChatChromeAutoHide(a2, scrollEvent(0, 600));
assert.strictEqual(a2.hidden, false);
assert.strictEqual(a2.lastReason, "top-edge");

// Scrolling to distFromBottom <= 60 while hidden reveals "bottom-edge"
// (1000 - 500 = 500 max scroll; 440 -> 60px from the bottom).
let b = createChatChromeAutoHideState();
b = stepChatChromeAutoHide(b, scrollEvent(300, 0, { scrollHeight: 1000 }));
b = stepChatChromeAutoHide(b, scrollEvent(400, 100, { scrollHeight: 1000 })); // +100 -> hides
assert.strictEqual(b.hidden, true);
b = stepChatChromeAutoHide(b, scrollEvent(440, 600, { scrollHeight: 1000 })); // distFromBottom = 60
assert.strictEqual(b.hidden, false);
assert.strictEqual(b.lastReason, "bottom-edge");

// Visible: a down scroll landing at distFromBottom <= 60 does not hide even
// though the accumulator reached 85.
let c = createChatChromeAutoHideState();
c = stepChatChromeAutoHide(c, scrollEvent(355, 0, { scrollHeight: 1000 }));
c = stepChatChromeAutoHide(c, scrollEvent(440, 100, { scrollHeight: 1000 })); // +85
assert.strictEqual(c.hidden, false, "the bottom edge must block the hide");
assert.strictEqual(c.downAccum, 85, "the blocked hide keeps its accumulation");

// Visible: a scroll landing in the top zone (scrollTop <= 40) cannot hide.
// Isolated with a coherent synthetic state (baseline lastScrollTop=0 and a
// big accumulated down intent): scrollTop=40 is not > topEdgePx.
let d = createChatChromeAutoHideState();
d.lastScrollTop = 0;
d.lastScrollMs = 0;
d.downAccum = 200;
d = stepChatChromeAutoHide(d, scrollEvent(40, 100));
assert.strictEqual(d.hidden, false, "the top-edge guard must block the hide at scrollTop <= 40");

// From the top edge: the first scroll at 0 records; a small down scroll inside
// the top zone stays visible.
let e = createChatChromeAutoHideState();
e = stepChatChromeAutoHide(e, scrollEvent(0, 0));
assert.strictEqual(e.lastScrollTop, 0);
assert.strictEqual(e.hidden, false);
e = stepChatChromeAutoHide(e, scrollEvent(40, 100)); // +40 lands in the top zone (scrollTop <= 40), so it cannot hide
assert.strictEqual(e.hidden, false);

console.log("SM_EDGES_OK");
'''

_JS_SM_GUARDS = r'''
// --- wp-obl SM: the six never-hide guards ---
const GUARD_NAMES = ["composerFocused", "hasDraftText", "hasAttachments", "overlayOpen", "headerHovered", "footerHovered"];

assert.strictEqual(isChatChromeGuardActive(null), false);
assert.strictEqual(isChatChromeGuardActive(undefined), false);
assert.strictEqual(isChatChromeGuardActive({}), false);
{
  const all = {};
  for (const g of GUARD_NAMES) all[g] = true;
  assert.strictEqual(isChatChromeGuardActive(all), true);
}

function hiddenAt185() {
  let st = createChatChromeAutoHideState();
  st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
  st = stepChatChromeAutoHide(st, scrollEvent(185, 100));
  assert.strictEqual(st.hidden, true);
  return st;
}

for (const g of GUARD_NAMES) {
  const guards = {};
  guards[g] = true;

  // Each guard individually activates.
  const one = {};
  one[g] = true;
  assert.strictEqual(isChatChromeGuardActive(one), true, g + " must activate");

  // (a) Visible: a 120px down scroll with the guard does not hide.
  let st = createChatChromeAutoHideState();
  st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
  st = stepChatChromeAutoHide(st, scrollEvent(220, 100, { guards: guards })); // +120 >= 20
  assert.strictEqual(st.hidden, false, g + ": the guard must prevent the hide");
  assert.strictEqual(st.downAccum, 0, g + ": the guard zeroes the accumulators");
  assert.strictEqual(st.lastScrollTop, 220, g + ": the scroll position is still tracked");

  // (b) Hidden: a "guard" event reveals at once with reason "guard"
  //     (even inside the cooldown).
  let h = hiddenAt185();
  h = stepChatChromeAutoHide(h, { type: "guard", guards: guards, nowMs: 200 }); // cooldown 100 < 400
  assert.strictEqual(h.hidden, false, g + ": the guard event reveals");
  assert.strictEqual(h.lastReason, "guard");
  assert.strictEqual(h.downAccum, 0);
  assert.strictEqual(h.upAccum, 0);

  // (c) Hidden inside the cooldown: a scroll event carrying the guard reveals
  //     too (guards ignore the cooldown).
  let h2 = hiddenAt185();
  h2 = stepChatChromeAutoHide(h2, scrollEvent(240, 200, { guards: guards }));
  assert.strictEqual(h2.hidden, false, g + ": the guard scroll reveals even during cooldown");
  assert.strictEqual(h2.lastReason, "guard");

  // (d) Inactive guards neither reveal nor block.
  let h3 = hiddenAt185();
  h3 = stepChatChromeAutoHide(h3, { type: "guard", guards: {}, nowMs: 200 });
  assert.strictEqual(h3.hidden, true, g + ": an inactive guard must not reveal");
  h3 = stepChatChromeAutoHide(h3, scrollEvent(240, 200, { guards: { notAGuard: true } }));
  assert.strictEqual(h3.hidden, true, g + ": an unknown guard key must not reveal");
  // After the cooldown an up scroll still cannot reveal: wp-06a.96 reserves
  // reveals for edges, guards, pills, the pin and idle restore.
  h3 = stepChatChromeAutoHide(h3, scrollEvent(202, 600)); // -38
  assert.strictEqual(h3.hidden, true, "an up scroll cannot reveal while hidden");
  assert.strictEqual(h3.lastReason, "scroll-down");
  assert.strictEqual(h3.upAccum, 38);
  h3 = stepChatChromeAutoHide(h3, { type: "reveal", reason: "hover-top", nowMs: 700 });
  assert.strictEqual(h3.hidden, false, "a manual reveal is unaffected by the guard check");
}

console.log("SM_GUARDS_OK");
'''

_JS_SM_PREFS_PIN = r'''
// --- wp-obl SM: localStorage preference + pin toggle ---
// loadChatChromeAutoHidePref: missing/broken storage defaults to enabled.
assert.strictEqual(loadChatChromeAutoHidePref(null), true, "no storage -> enabled");
assert.strictEqual(loadChatChromeAutoHidePref(undefined), true);
const throwing = { getItem: function () { throw new Error("security error"); } };
assert.strictEqual(loadChatChromeAutoHidePref(throwing), true, "a storage exception -> enabled");

function memStore(value) {
  return { getItem: function () { return value; } };
}
assert.strictEqual(loadChatChromeAutoHidePref(memStore(null)), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore(undefined)), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("")), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("0")), false);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("false")), false);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("off")), false);
assert.strictEqual(loadChatChromeAutoHidePref(memStore(" FALSE ")), false, "trim + lowercase");
assert.strictEqual(loadChatChromeAutoHidePref(memStore("OFF")), false);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("1")), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("true")), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("on")), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore(" TRUE ")), true);
assert.strictEqual(loadChatChromeAutoHidePref(memStore("banana")), true, "any other value -> enabled");

// saveChatChromeAutoHidePref writes "1"/"0" and survives storage exceptions.
const store = {
  _map: {},
  setItem: function (k, v) { this._map[k] = String(v); },
  getItem: function (k) { return Object.prototype.hasOwnProperty.call(this._map, k) ? this._map[k] : null; },
};
assert.strictEqual(saveChatChromeAutoHidePref(store, true), true);
assert.strictEqual(store._map[CHAT_CHROME_AUTOHIDE_LS_KEY], "1");
assert.strictEqual(saveChatChromeAutoHidePref(store, false), true);
assert.strictEqual(store._map[CHAT_CHROME_AUTOHIDE_LS_KEY], "0");
assert.strictEqual(loadChatChromeAutoHidePref(store), false, "round trip: saved 0 loads as disabled");
const broken = { setItem: function () { throw new Error("quota exceeded"); } };
assert.strictEqual(saveChatChromeAutoHidePref(broken, true), false, "a storage exception -> false");
assert.strictEqual(saveChatChromeAutoHidePref(null, true), false, "no storage -> false");

// Pinning while visible prevents every hide.
let st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, { type: "set-enabled", enabled: false, nowMs: 0 });
assert.strictEqual(st.enabled, false);
st = stepChatChromeAutoHide(st, scrollEvent(100, 10));
st = stepChatChromeAutoHide(st, scrollEvent(400, 200)); // +300
assert.strictEqual(st.hidden, false, "pinned chrome never hides");
assert.strictEqual(st.lastScrollTop, 400, "the pinned state still tracks position");

// Pinning while hidden reveals at once with reason "pinned".
function hiddenAt185() {
  let s = createChatChromeAutoHideState();
  s = stepChatChromeAutoHide(s, scrollEvent(100, 0));
  s = stepChatChromeAutoHide(s, scrollEvent(185, 100));
  assert.strictEqual(s.hidden, true);
  return s;
}
let h = hiddenAt185();
h = stepChatChromeAutoHide(h, { type: "set-enabled", enabled: false, nowMs: 200 });
assert.strictEqual(h.hidden, false);
assert.strictEqual(h.lastReason, "pinned");
assert.strictEqual(h.lastTransitionMs, 200);
assert.strictEqual(h.enabled, false);
h = stepChatChromeAutoHide(h, scrollEvent(400, 300));
assert.strictEqual(h.hidden, false, "pinned chrome stays visible across scrolls");

// Re-enabling restores auto-hide.
h = stepChatChromeAutoHide(h, { type: "set-enabled", enabled: true, nowMs: 400 });
assert.strictEqual(h.enabled, true);
assert.strictEqual(h.downAccum, 0);
h = stepChatChromeAutoHide(h, scrollEvent(485, 900)); // +85 from 400
assert.strictEqual(h.hidden, true, "the re-enabled auto-hide hides again");
assert.strictEqual(h.lastReason, "scroll-down");

// Re-enabling while hidden does not force a reveal.
let r = createChatChromeAutoHideState();
r.hidden = true;
r.lastTransitionMs = 0;
r = stepChatChromeAutoHide(r, { type: "set-enabled", enabled: true, nowMs: 1000 });
assert.strictEqual(r.hidden, true, "re-enabling leaves the current hidden state alone");
assert.strictEqual(r.enabled, true);

console.log("SM_PREFS_AND_PIN_OK");
'''

_JS_SM_REVEAL_RESET = r'''
// --- wp-obl SM: manual reveal + lifecycle reset ---
// A manual reveal ignores the cooldown.
let st = createChatChromeAutoHideState();
st = stepChatChromeAutoHide(st, scrollEvent(100, 0));
st = stepChatChromeAutoHide(st, scrollEvent(185, 1000)); // hides at t=1000
assert.strictEqual(st.hidden, true);
st = stepChatChromeAutoHide(st, { type: "reveal", reason: "hover-top", nowMs: 1100 }); // cooldown 100 < 400
assert.strictEqual(st.hidden, false, "a manual reveal ignores the cooldown");
assert.strictEqual(st.lastReason, "hover-top");
assert.strictEqual(st.lastTransitionMs, 1100);
assert.strictEqual(st.downAccum, 0);
assert.strictEqual(st.upAccum, 0);

// A reveal while visible leaves the reason alone; without a reason it defaults.
st = stepChatChromeAutoHide(st, { type: "reveal", nowMs: 1200 });
assert.strictEqual(st.hidden, false);
assert.strictEqual(st.lastReason, "hover-top", "a reveal while visible keeps the reason");
let rn = createChatChromeAutoHideState();
rn.hidden = true;
rn = stepChatChromeAutoHide(rn, { type: "reveal", nowMs: 10 });
assert.strictEqual(rn.lastReason, "manual-reveal");

// Reset reveals, clears accumulators, re-baselines the position and arms the
// grace cooldown.
let rs = createChatChromeAutoHideState();
rs = stepChatChromeAutoHide(rs, scrollEvent(100, 0));
rs = stepChatChromeAutoHide(rs, scrollEvent(185, 100)); // hides
rs = stepChatChromeAutoHide(rs, { type: "reset", scrollTop: 0, nowMs: 1000, reason: "thread-switch" });
assert.strictEqual(rs.hidden, false);
assert.strictEqual(rs.downAccum, 0);
assert.strictEqual(rs.upAccum, 0);
assert.strictEqual(rs.lastScrollTop, 0);
assert.strictEqual(rs.lastScrollMs, null, "reset clears the scroll timestamp");
assert.strictEqual(rs.lastTransitionMs, 1000, "reset arms a grace cooldown");
assert.strictEqual(rs.lastReason, "thread-switch");

// The grace cooldown absorbs an immediate 85px down scroll ...
rs = stepChatChromeAutoHide(rs, scrollEvent(85, 1200)); // delta +85, cooldown 200 < 400
assert.strictEqual(rs.hidden, false, "the grace cooldown absorbs the scroll right after a reset");
assert.strictEqual(rs.downAccum, 0);

// ... and after the grace the auto-hide re-arms.
rs = stepChatChromeAutoHide(rs, scrollEvent(170, 1700)); // +85, gap 500 <= 600, cooldown 700 >= 400
assert.strictEqual(rs.hidden, true);
assert.strictEqual(rs.lastReason, "scroll-down");

// Reset without reason/scrollTop.
let rx = createChatChromeAutoHideState();
rx = stepChatChromeAutoHide(rx, { type: "reset", nowMs: 50 });
assert.strictEqual(rx.lastReason, "reset");
assert.strictEqual(rx.lastScrollTop, null);
assert.strictEqual(rx.lastScrollMs, null);
assert.strictEqual(rx.lastTransitionMs, 50);

console.log("SM_REVEAL_AND_RESET_OK");
'''

_JS_SM_COMPENSATION = r'''
// --- wp-obl SM: zero-jump scroll compensation math ---
function screenY(topOffset, scrollTop, contentPos) {
  return topOffset + (contentPos - scrollTop);
}

// The header shrinks by 72px (120 -> 48): scrollTop 500 -> 428.
const shrunk = computeHeaderScrollCompensation(500, 120, 48, 1000);
assert.strictEqual(shrunk, 428);
for (const contentPos of [0, 1, 500, 1200, 5000]) {
  assert.strictEqual(
    screenY(48, shrunk, contentPos),
    screenY(120, 500, contentPos),
    "zero-jump violated on shrink for contentPos=" + contentPos
  );
}

// The header grows by 72px (48 -> 120): scrollTop 428 -> 500.
const grown = computeHeaderScrollCompensation(428, 48, 120, 1000);
assert.strictEqual(grown, 500);
for (const contentPos of [0, 1, 500, 1200, 5000]) {
  assert.strictEqual(
    screenY(120, grown, contentPos),
    screenY(48, 428, contentPos),
    "zero-jump violated on expand for contentPos=" + contentPos
  );
}

// Clamping to [0, max(0, maxScrollTop)].
assert.strictEqual(computeHeaderScrollCompensation(50, 120, 48, 1000), 0, "clamps to 0 below the top");
assert.strictEqual(computeHeaderScrollCompensation(980, 48, 120, 1000), 1000, "clamps to maxScrollTop");
assert.strictEqual(computeHeaderScrollCompensation(500, 120, 48, 0), 0, "maxScrollTop 0 -> 0");
assert.strictEqual(computeHeaderScrollCompensation(500, 120, 48, -50), 0, "negative maxScrollTop -> 0");
assert.strictEqual(computeHeaderScrollCompensation(-10, 120, 48, 1000), 0, "negative scrollTop is clamped");

// Non-numeric inputs coerce; a zero delta is a no-op.
assert.strictEqual(computeHeaderScrollCompensation(undefined, 120, 48, 1000), 0);
assert.strictEqual(computeHeaderScrollCompensation("500", 120, 48, "1000"), 428, "numeric strings coerce");
assert.strictEqual(computeHeaderScrollCompensation(500, NaN, 48, 1000), 548, "a NaN prev offset coerces to 0");
assert.strictEqual(computeHeaderScrollCompensation(500, 120, NaN, 1000), 380, "a NaN next offset coerces to 0");
assert.strictEqual(computeHeaderScrollCompensation(500, 120, 120, 1000), 500, "no offset change -> no movement");

console.log("SM_COMPENSATION_OK");
'''
# ---------------------------------------------------------------------------
# Group 3: controller integration scenarios (simulated DOM, Node)
# ---------------------------------------------------------------------------

_JS_CTL_HARNESS = r'''
// --- wp-obl simulated DOM harness (test-only; installed before the blocks) ---
const assert = require("assert");

// Deterministic clock: the controller reads time exclusively via Date.now().
let __now = 0;
Date.now = function () { return __now; };
function advance(ms) { __now += ms; }

// requestAnimationFrame / cancelAnimationFrame as a manually flushed queue.
let __rafQ = [];
let __rafSeq = 0;
global.requestAnimationFrame = function (fn) {
  __rafQ.push({ id: ++__rafSeq, fn: fn });
  return __rafSeq;
};
global.cancelAnimationFrame = function (id) {
  __rafQ = __rafQ.filter(function (e) { return e.id !== id; });
};
function flushRaf(steps, stepMs) {
  for (let i = 0; i < steps; i++) {
    if (!__rafQ.length) break;
    const q = __rafQ;
    __rafQ = [];
    q.forEach(function (e) { e.fn(); });
    if (stepMs) advance(stepMs);
  }
}

// setTimeout as a manual queue keyed to the fake clock.
let __timers = [];
let __timerSeq = 0;
global.setTimeout = function (fn, ms) {
  __timers.push({ id: ++__timerSeq, fn: fn, at: __now + (ms || 0) });
  return __timerSeq;
};
function flushTimers() {
  const due = __timers.filter(function (t) { return t.at <= __now; });
  __timers = __timers.filter(function (t) { return t.at > __now; });
  due.forEach(function (t) { t.fn(); });
}

// localStorage mock.
function makeStorage() {
  const map = {};
  return {
    getItem: function (k) { return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null; },
    setItem: function (k, v) { map[k] = String(v); },
    removeItem: function (k) { delete map[k]; },
    _map: map,
  };
}
const __storage = makeStorage();

// prefers-reduced-motion switch.
let __reducedMotion = false;

// Element mock factory: classList, attributes, listeners, focus tracking.
function makeEl(name) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const node = {
    __name: name,
    style: {},
    offsetHeight: 0,
    value: "",
    disabled: false,
    title: "",
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 0,
    focusCalls: 0,
    classList: {
      add: function (c) { classes.add(c); },
      remove: function (c) { classes.delete(c); },
      contains: function (c) { return classes.has(c); },
      toggle: function (c, force) {
        if (force === true) { classes.add(c); return true; }
        if (force === false) { classes.delete(c); return false; }
        if (classes.has(c)) { classes.delete(c); return false; }
        classes.add(c);
        return true;
      },
    },
    setAttribute: function (k, v) { attrs[k] = String(v); },
    getAttribute: function (k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute: function (k) { delete attrs[k]; },
    addEventListener: function (type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    __dispatch: function (type, ev) {
      (listeners[type] || []).slice().forEach(function (fn) { fn(ev || {}); });
    },
    focus: function () { node.focusCalls += 1; },
  };
  return node;
}

const E = {};
[
  "threadHeader", "threadRoutingBanner", "composerWrap", "threadScroll", "mainPane",
  "chatChromePill", "chatChromeShowBtn", "chatChromeComposeBtn", "hdrChromeAutoHideBtn",
  "chatChromeHoverTop", "chatChromeHoverBottom", "replyInput", "hdrMoreBtn",
].forEach(function (n) { E[n] = makeEl(n); });
E.threadHeader.offsetHeight = 72;
E.composerWrap.offsetHeight = 56;
E.threadRoutingBanner.offsetHeight = 24; // never carries the "show" class -> not visible chrome
E.mainPane.offsetHeight = 800;
E.composerWrap.contains = function (node) { return node === E.replyInput; };

// Simulated header collapse: #threadScroll's viewport top is 120 with the
// chrome visible and 48 with .chat-chrome-hidden (the header is 72px). Under
// reduced motion the change is instant; otherwise it interpolates across
// 260ms of fake clock time, like the real CSS transition.
const HEADER_H = 72;
const TOP_VISIBLE = 120;
const TOP_HIDDEN = TOP_VISIBLE - HEADER_H;
let __lastClassState = false;
let __classChangedAt = 0;
function currentTop() {
  const hidden = E.mainPane.classList.contains("chat-chrome-hidden");
  if (__reducedMotion) return hidden ? TOP_HIDDEN : TOP_VISIBLE;
  if (__lastClassState !== hidden) {
    __lastClassState = hidden;
    __classChangedAt = __now;
  }
  const t = Math.min(1, Math.max(0, (__now - __classChangedAt) / 260));
  return hidden ? (TOP_VISIBLE - HEADER_H * t) : (TOP_HIDDEN + HEADER_H * t);
}
E.threadScroll.getBoundingClientRect = function () { return { top: currentTop() }; };

// document mock: activeElement, overlay querySelector, capture-phase focusin.
let __overlayOpen = false;
const __docListeners = {};
global.document = {
  activeElement: null,
  querySelector: function () { return __overlayOpen ? { __overlaySelector: true } : null; },
  addEventListener: function (type, fn) {
    if (!__docListeners[type]) __docListeners[type] = [];
    __docListeners[type].push(fn);
  },
  __dispatch: function (type, ev) {
    (__docListeners[type] || []).slice().forEach(function (fn) { fn(ev || {}); });
  },
};

// window mock: localStorage + matchMedia.
global.window = {
  localStorage: __storage,
  matchMedia: function (q) {
    return { matches: Boolean(__reducedMotion) && q === "(prefers-reduced-motion: reduce)" };
  },
};

// The app-scoped globals the controller closes over.
global.el = E;
global.state = { view: "threads", activeId: "sess-wp-obl", activeCouncilId: null, attachments: [] };
'''

_JS_CTL_HELPERS = r'''
// --- wp-obl controller scenario helpers ---
function fireScroll() { E.threadScroll.__dispatch("scroll", {}); }

function setHiddenThread() {
  E.threadScroll.scrollHeight = 3000;
  E.threadScroll.clientHeight = 2500; // maxScroll 500 > minOverflow 160
}

// Float tolerance for the animated compensation loop (per-frame rounding).
function assertClose(actual, expected, msg) {
  assert.ok(
    Math.abs(actual - expected) < 0.01,
    (msg || "") + " (got " + actual + ", want " + expected + ")"
  );
}

// Hides the chrome from a clean baseline: re-baseline at 100, step past the
// reset grace cooldown, then scroll +85px down (well past the 20px threshold).
function makeHidden() {
  E.threadScroll.scrollTop = 100;
  chatChromeAutoHide.reset("test-baseline");
  advance(450); // past the 400ms reset grace
  E.threadScroll.scrollTop = 185;
  fireScroll();
  advance(500); // past the self-scroll suppression + machine cooldown
  assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "setup must hide the chrome");
  assert.strictEqual(chatChromeAutoHide.isHidden(), true);
}

function assertRevealedDom() {
  assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "chrome must be revealed");
  assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "true");
  assert.strictEqual(E.chatChromeShowBtn.getAttribute("tabindex"), "-1");
  assert.strictEqual(E.chatChromeComposeBtn.getAttribute("tabindex"), "-1");
  assert.strictEqual(chatChromeAutoHide.isHidden(), false);
}
'''

_JS_CTL_DEFAULT_ON = r'''
// --- wp-obl CTL: default ON from empty localStorage + hide DOM state ---
__reducedMotion = false; // the default animated path
chatChromeAutoHide.init();

// The toggle button reflects the default-on state.
assert.strictEqual(chatChromeAutoHide.isEnabled(), true, "empty localStorage defaults auto-hide to ON");
assert.ok(E.hdrChromeAutoHideBtn.classList.contains("is-autohide-on"));
assert.ok(!E.hdrChromeAutoHideBtn.classList.contains("is-pinned"));
assert.strictEqual(E.hdrChromeAutoHideBtn.getAttribute("aria-pressed"), "true");
assert.ok(E.hdrChromeAutoHideBtn.title.indexOf("ON") !== -1, "the toggle title reflects ON");

// The pill starts inert and unreachable.
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "true");
assert.strictEqual(E.chatChromeShowBtn.getAttribute("tabindex"), "-1");
assert.strictEqual(E.chatChromeComposeBtn.getAttribute("tabindex"), "-1");
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"));

// A sub-threshold scroll keeps the chrome; 20px hides it and arms the pill.
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline gets recorded
advance(100);
E.threadScroll.scrollTop = 115; fireScroll(); // +15 < 20
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "a 15px scroll keeps the chrome");
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "true");
advance(100);
E.threadScroll.scrollTop = 135; fireScroll(); // +20 -> accumulated 35 -> hides
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "a 20px scroll hides the chrome");
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "false");
assert.strictEqual(E.chatChromeShowBtn.getAttribute("tabindex"), "0");
assert.strictEqual(E.chatChromeComposeBtn.getAttribute("tabindex"), "0");
assert.strictEqual(chatChromeAutoHide.isHidden(), true);

console.log("CTL_DEFAULT_ON_OK");
'''

_JS_CTL_ANIMATED = r'''
// --- wp-obl CTL: animated path locks heights + zero-jump compensation ---
__reducedMotion = false;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline
advance(100);
E.threadScroll.scrollTop = 185; fireScroll(); // hides (animated path)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));

// The natural heights are locked inline so the transition has definite
// endpoints while the class animates max-height to 0.
assert.strictEqual(E.threadHeader.style.maxHeight, "72px");
assert.strictEqual(E.threadHeader.style.overflow, "hidden");
assert.strictEqual(E.composerWrap.style.maxHeight, "56px");
assert.strictEqual(E.composerWrap.style.overflow, "hidden");

// Flush the compensation loop: the viewport top interpolates 120 -> 48.
flushRaf(9, 50); // 450ms of frames > the 300ms loop
assertClose(E.threadScroll.scrollTop, 185 - 72, "the animated hide compensates -72px (zero jump)");
assertClose(chatChromeAutoHide.getState().lastScrollTop, 113, "the machine re-syncs to the compensated position");
assert.strictEqual(__rafQ.length, 0, "the compensation loop completed");

// Reveal via the hover strip: animated, heights unlocked when the loop ends.
E.chatChromeHoverTop.__dispatch("pointerenter", {});
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"));
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "true");
flushRaf(9, 50); // 450ms of frames > the 280ms loop
assertClose(E.threadScroll.scrollTop, 113 + 72, "the animated reveal compensates +72px (zero jump)");
assert.strictEqual(E.threadHeader.style.maxHeight, "", "heights unlocked after the reveal");
assert.strictEqual(E.threadHeader.style.overflow, "");
assert.strictEqual(E.composerWrap.style.maxHeight, "");
assert.strictEqual(__rafQ.length, 0);

console.log("CTL_ANIMATED_OK");
'''

_JS_CTL_REDUCED_MOTION = r'''
// --- wp-obl CTL: reduced-motion synchronous compensation (zero jump) ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline recorded
advance(100);
E.threadScroll.scrollTop = 185; fireScroll(); // hides synchronously
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
// The scroll viewport's top dropped 72px: scrollTop must shift -72 instantly.
assert.strictEqual(E.threadScroll.scrollTop, 185 - 72, "synchronous -72px compensation on hide");
assert.strictEqual(chatChromeAutoHide.getState().lastScrollTop, 113, "the machine re-syncs");
assert.strictEqual(chatChromeAutoHide.isHidden(), true);
assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "false");

// A 5px down scroll after the cooldown stays hidden: the compensation did not
// turn 118 - 185 into a false upward jump.
advance(450); // past the suppression (80ms) + the machine cooldown (400ms)
E.threadScroll.scrollTop = 118; fireScroll();
assert.strictEqual(E.threadScroll.scrollTop, 118, "no compensation while the state is unchanged");
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "a 5px scroll keeps it hidden");
assert.strictEqual(chatChromeAutoHide.getState().hidden, true);

// An up scroll while hidden cannot reveal (wp-06a.96); the hover strip can:
// +72px synchronous compensation.
advance(100);
E.threadScroll.scrollTop = 80; fireScroll(); // -38 up: stays hidden
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "an up scroll keeps it hidden");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "scroll-down");
E.chatChromeHoverTop.__dispatch("pointerenter", {});
assertRevealedDom();
assert.strictEqual(E.threadScroll.scrollTop, 80 + 72, "synchronous +72px compensation on reveal");
assert.strictEqual(chatChromeAutoHide.getState().lastScrollTop, 152);
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "hover-top");

console.log("CTL_REDUCED_MOTION_OK");
'''
_JS_CTL_TOGGLE = r'''
// --- wp-obl CTL: header toggle button pins, re-enables ---
__reducedMotion = true; // synchronous compensation -> exact scrollTop asserts
chatChromeAutoHide.init();
setHiddenThread();
// A long thread so the 900/1500px pinned scrolls stay far from both edges
// (maxScroll 2500; distFromBottom at 1585 is 915 > bottomEdgePx 60).
E.threadScroll.scrollHeight = 5000;
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline
advance(100);
E.threadScroll.scrollTop = 185; fireScroll(); // hides -> scrollTop 113 (+72 sync)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
assert.strictEqual(E.threadScroll.scrollTop, 113);
advance(450); // past the suppression (t=1050)

// Click 1: pin the chrome open.
E.hdrChromeAutoHideBtn.__dispatch("click", {});
assert.strictEqual(__storage._map["wolfeden_chat_chrome_autohide"], "0", "pinning persists 0");
assert.ok(E.hdrChromeAutoHideBtn.classList.contains("is-pinned"));
assert.ok(!E.hdrChromeAutoHideBtn.classList.contains("is-autohide-on"));
assert.strictEqual(E.hdrChromeAutoHideBtn.getAttribute("aria-pressed"), "false");
assert.ok(E.hdrChromeAutoHideBtn.title.indexOf("OFF") !== -1, "the toggle title reflects OFF");
assert.strictEqual(chatChromeAutoHide.isEnabled(), false);
assertRevealedDom();
assert.strictEqual(E.threadScroll.scrollTop, 185, "pinning reveals with +72 sync compensation");

// While pinned, scrolling never hides.
advance(500); // t=1550
E.threadScroll.scrollTop = 900; fireScroll();
advance(100);
E.threadScroll.scrollTop = 1500; fireScroll();
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"), "pinned chrome survives a 1400px scroll");
assert.strictEqual(chatChromeAutoHide.isHidden(), false);

// Click 2: re-enable auto-hide.
E.hdrChromeAutoHideBtn.__dispatch("click", {});
assert.strictEqual(__storage._map["wolfeden_chat_chrome_autohide"], "1", "re-enabling persists 1");
assert.ok(E.hdrChromeAutoHideBtn.classList.contains("is-autohide-on"));
assert.ok(!E.hdrChromeAutoHideBtn.classList.contains("is-pinned"));
assert.strictEqual(E.hdrChromeAutoHideBtn.getAttribute("aria-pressed"), "true");
assert.ok(E.hdrChromeAutoHideBtn.title.indexOf("ON") !== -1);
assert.strictEqual(chatChromeAutoHide.isEnabled(), true);

// Re-armed: a fresh 85px down scroll hides again (the pin reveal left no
// accumulated intent; the gap since lastScrollMs is 450 <= 600, cooldown 1050 >= 400).
advance(450); // t=2100, baseline lastScrollMs=1650, lastScrollTop=1500
E.threadScroll.scrollTop = 1585; fireScroll(); // +85 -> hides
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "auto-hide is re-armed after unpinning");
assert.strictEqual(E.threadScroll.scrollTop, 1585 - 72, "synchronous -72 compensation on the re-armed hide");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "scroll-down");

console.log("CTL_TOGGLE_OK");
'''

_JS_CTL_HOVER_STRIPS = r'''
// --- wp-obl CTL: hover strips reveal top/bottom chrome ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline
advance(100);
E.threadScroll.scrollTop = 185; fireScroll(); // hides -> 113 (+72 sync)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));

// Top strip (pointerenter) reveals without touching scrollTop beyond the sync.
E.chatChromeHoverTop.__dispatch("pointerenter", {});
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "hover-top");
assert.strictEqual(E.threadScroll.scrollTop, 185); // no offset change: top stays 120

advance(450); // t=1050 -> past the 400ms cooldown from the reveal
E.threadScroll.scrollTop = 300; fireScroll(); // +115 in one delta >= 20 (gap 450 <= 600)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "a 115px scroll hides again");
assert.strictEqual(E.threadScroll.scrollTop, 300 - 72);

// Bottom strip (pointerenter) reveals too.
E.chatChromeHoverBottom.__dispatch("pointerenter", {});
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "hover-bottom");
assert.strictEqual(E.threadScroll.scrollTop, 300);

// 430 stays 70px above the bottom edge (maxScroll 500), so the bottom-edge
// guard does not block the hide.
advance(450); // t=1500 -> past the cooldown from the bottom-strip reveal
E.threadScroll.scrollTop = 430; fireScroll(); // +130 -> hides
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));

// mouseenter (legacy event) also reveals via the top strip.
E.chatChromeHoverTop.__dispatch("mouseenter", {});
assertRevealedDom();
assert.strictEqual(E.threadScroll.scrollTop, 430);

console.log("CTL_HOVER_STRIPS_OK");
'''

_JS_CTL_PILL = r'''
// --- wp-obl CTL: Show pill reveals without focus; Compose focuses ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline
advance(100);
E.threadScroll.scrollTop = 185; fireScroll(); // hides -> 113 (+72 sync)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
assert.strictEqual(E.chatChromeShowBtn.getAttribute("tabindex"), "0");
assert.strictEqual(E.chatChromeComposeBtn.getAttribute("tabindex"), "0");

// Show reveals the chrome but must not steal focus from the conversation.
E.chatChromeShowBtn.__dispatch("click", {});
assertRevealedDom();
assert.strictEqual(E.replyInput.focusCalls, 0, "Show must not focus the reply input");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "pill-show");
assert.strictEqual(E.threadScroll.scrollTop, 185);

// Compose reveals AND focuses the reply input.
advance(450); // t=1500 -> past cooldown
E.threadScroll.scrollTop = 300; fireScroll(); // +115 -> hides -> 228
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
assert.strictEqual(E.threadScroll.scrollTop, 300 - 72);
E.chatChromeComposeBtn.__dispatch("click", {});
assertRevealedDom();
assert.strictEqual(E.replyInput.focusCalls, 1, "Compose focuses the reply input");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "pill-compose");
assert.strictEqual(E.threadScroll.scrollTop, 300);

// A disabled reply input is revealed but not focused. (430 keeps 70px of
// bottom-edge clearance so the hide is not edge-blocked.)
advance(450); // t=1500 -> past the cooldown from the Compose reveal
E.threadScroll.scrollTop = 430; fireScroll(); // +130 -> hides -> 358
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));
E.replyInput.disabled = true;
E.chatChromeComposeBtn.__dispatch("click", {});
assertRevealedDom();
assert.strictEqual(E.replyInput.focusCalls, 1, "a disabled input must not be focused");
E.replyInput.disabled = false;

// Show while already visible keeps the chrome visible and does not re-label
// the last reason with a transition.
advance(450);
E.chatChromeShowBtn.__dispatch("click", {});
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "pill-compose",
  "a visible-state reveal leaves lastReason unchanged");

console.log("CTL_PILL_OK");
'''
_JS_CTL_GUARDS = r'''
// --- wp-obl CTL: the six never-hide guards through the real controller ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);

const guardCases = [
  {
    name: "composerFocused",
    revealNow: function () { document.activeElement = E.replyInput; document.__dispatch("focusin", {}); },
    deactivate: function () { document.activeElement = null; },
  },
  {
    name: "hasDraftText",
    revealNow: function () { E.replyInput.value = "draft in progress"; E.replyInput.__dispatch("input", {}); },
    deactivate: function () { E.replyInput.value = ""; },
  },
  {
    name: "hasAttachments",
    revealNow: function () { state.attachments.push({ path: "shot.png" }); document.__dispatch("focusin", {}); },
    deactivate: function () { state.attachments.length = 0; },
  },
  {
    name: "overlayOpenBackdrop",
    revealNow: function () { __overlayOpen = true; document.__dispatch("focusin", {}); },
    deactivate: function () { __overlayOpen = false; },
  },
  {
    name: "overlayOpenControlsClass",
    revealNow: function () { E.composerWrap.classList.add("controls-open"); document.__dispatch("focusin", {}); },
    deactivate: function () { E.composerWrap.classList.remove("controls-open"); },
  },
  {
    name: "overlayOpenHdrMore",
    revealNow: function () { E.hdrMoreBtn.setAttribute("aria-expanded", "true"); document.__dispatch("focusin", {}); },
    deactivate: function () { E.hdrMoreBtn.setAttribute("aria-expanded", "false"); },
  },
  {
    name: "headerHovered",
    revealNow: function () { E.threadHeader.__dispatch("pointerenter", {}); },
    deactivate: function () { E.threadHeader.__dispatch("pointerleave", {}); },
  },
  {
    name: "routingBannerHovered",
    revealNow: function () { E.threadRoutingBanner.__dispatch("pointerenter", {}); },
    deactivate: function () { E.threadRoutingBanner.__dispatch("pointerleave", {}); },
  },
  {
    name: "footerHovered",
    revealNow: function () { E.composerWrap.__dispatch("pointerenter", {}); },
    deactivate: function () { E.composerWrap.__dispatch("pointerleave", {}); },
  },
];

for (const c of guardCases) {
  // (a) Hidden: the guard event reveals with reason "guard".
  makeHidden();
  c.revealNow();
  assertRevealedDom();
  assert.strictEqual(
    chatChromeAutoHide.getState().lastReason, "guard",
    c.name + ": a guard event reveals with reason guard"
  );

  // (b) Visible: a 120px down scroll with the guard active must not hide.
  E.threadScroll.scrollTop = 100;
  chatChromeAutoHide.reset("prevent-" + c.name);
  c.revealNow();
  advance(450); // past the reset grace
  E.threadScroll.scrollTop = 220; // +120 >= 20
  fireScroll();
  assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"),
    c.name + ": the guard must prevent the hide");
  assert.strictEqual(chatChromeAutoHide.isHidden(), false);

  // Clean up so the next case starts from neutral state.
  c.deactivate();
  chatChromeAutoHide.reset("clean-" + c.name);
}

console.log("CTL_GUARDS_OK");
'''

_JS_CTL_RESET = r'''
// --- wp-obl CTL: lifecycle resets reveal and re-baseline ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline
advance(100);
E.threadScroll.scrollTop = 185; fireScroll(); // hides -> 113 (+72 sync)
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"));

// thread-switch reset: reveal, clear accumulators, re-baseline at the
// current (compensated) position, arm the grace cooldown.
chatChromeAutoHide.reset("thread-switch");
assertRevealedDom();
{
  const st = chatChromeAutoHide.getState();
  assert.strictEqual(st.lastReason, "thread-switch");
  assert.strictEqual(st.lastScrollMs, null);
  assert.strictEqual(st.downAccum, 0);
  assert.strictEqual(st.upAccum, 0);
  assert.strictEqual(st.lastScrollTop, 113, "reset re-baselines at the current scrollTop");
}
// The instant reveal must NOT compensate: scrollTop stays at 113.
assert.strictEqual(E.threadScroll.scrollTop, 113, "an instant reset reveal does not compensate");

// The grace cooldown absorbs a scroll right after the reset (t=700, gap 0,
// cooldown 100 < 400; suppress from the reveal has expired by then).
advance(100); // t=700
E.threadScroll.scrollTop = 198; // +85
fireScroll();
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"),
  "the grace cooldown absorbs the scroll right after a reset");
assert.strictEqual(chatChromeAutoHide.getState().downAccum, 0);

// After the grace the auto-hide re-arms (gap 400 <= 600, cooldown 500 >= 400).
advance(400); // t=1100
E.threadScroll.scrollTop = 283; // +85 from 198
fireScroll();
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"), "auto-hide re-arms after the grace");

// welcome / view-switch resets also reveal.
chatChromeAutoHide.reset("welcome");
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "welcome");
chatChromeAutoHide.reset("view-switch");
assertRevealedDom();
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "view-switch");

console.log("CTL_RESET_OK");
'''

_JS_CTL_PROGRAMMATIC = r'''
// --- wp-obl CTL: markProgrammaticScroll suppresses the next scroll ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline recorded
assert.strictEqual(chatChromeAutoHide.getState().lastScrollTop, 100);
assert.strictEqual(chatChromeAutoHide.isHidden(), false);

// A programmatic jump (message submit, auto-scroll): suppressed immediately,
// then re-synced by the trailing 100ms timer.
chatChromeAutoHide.markProgrammaticScroll(); // suppress until t=580; timer at t=600
E.threadScroll.scrollTop = 300; fireScroll(); // user sees this jump -> ignored
assert.strictEqual(chatChromeAutoHide.getState().lastScrollTop, 100,
  "a suppressed scroll must not move the machine baseline");
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"));

advance(100); // t=600: timer fires
flushTimers();
assert.strictEqual(chatChromeAutoHide.getState().lastScrollTop, 300,
  "the trailing timer re-syncs the machine to the programmatic position");

// After the sync, a normal user scroll is measured from 300 (+85 -> hides).
// 385 keeps 115px of bottom-edge clearance (maxScroll 500).
advance(450); // t=1050: gap 550 <= 600 keeps the accumulation, no cooldown
E.threadScroll.scrollTop = 385; fireScroll(); // +85 from 300
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"),
  "auto-hide resumes after the programmatic sync");
assert.strictEqual(E.threadScroll.scrollTop, 385 - 72, "synchronous -72 compensation on the hide");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "scroll-down");

// Programmatic auto-scroll to the bottom edge while hidden must reveal chrome
// so incoming stream output at the bottom never leaves the composer hidden.
chatChromeAutoHide.markProgrammaticScroll();
E.threadScroll.scrollTop = E.threadScroll.scrollHeight - E.threadScroll.clientHeight;
fireScroll();
advance(100);
flushTimers();
assert.strictEqual(chatChromeAutoHide.isHidden(), false,
  "programmatic scroll to bottom edge while hidden reveals chrome");
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"));
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "bottom-edge");

console.log("CTL_PROGRAMMATIC_OK");
'''
# ---------------------------------------------------------------------------
# Group 1: static invariants over the source
# ---------------------------------------------------------------------------


class TestChatChromeStaticInvariants(unittest.TestCase):
    """CSS / HTML / registry / lifecycle invariants, no runtime needed."""

    @classmethod
    def setUpClass(cls):
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.css = _extract_block(cls.html, _MARKER_CSS, _MARKER_CSS_END)
        cls.sm_src = _extract_block(cls.html, _MARKER_SM, _MARKER_SM_END)
        cls.ctl_src = _extract_block(cls.html, _MARKER_CTL, _MARKER_CTL_END)

    def test_file_hygiene(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        own = pathlib.Path(__file__).resolve().with_suffix(".py").read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"), "this test file must not carry a BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_css_transition_and_collapse_rules(self):
        css = self.css
        # The three chrome regions share one transition recipe.
        self.assertIn(".header,\n.thread-routing-banner,\n.composer-wrap {", css)
        # 8 transition properties on the chrome regions + the hover strips +
        # the pill + its buttons all use the same 170ms easing (wp-06a.96).
        self.assertGreaterEqual(css.count("170ms cubic-bezier(0.22, 1, 0.36, 1)"), 10)
        # Collapsed header + routing banner.
        self.assertIn(".main.chat-chrome-hidden .header,\n.main.chat-chrome-hidden .thread-routing-banner {", css)
        for frag in (
            "max-height: 0 !important;",
            "padding-top: 0 !important;",
            "padding-bottom: 0 !important;",
            "border-bottom-width: 0 !important;",
            "opacity: 0;",
            "transform: translateY(-100%);",
            "pointer-events: none;",
            "overflow: hidden;",
        ):
            self.assertIn(frag, css)
        # Collapsed composer.
        self.assertIn(".main.chat-chrome-hidden .composer-wrap {", css)
        self.assertIn("border-top-width: 0 !important;", css)
        self.assertIn("transform: translateY(100%);", css)
        # Pinned toggle-button state.
        self.assertIn(".hdr-autohide-btn.is-pinned {", css)
        self.assertIn("color: var(--claude);", css)

    def test_css_reduced_motion(self):
        css = self.css
        start = css.index("@media (prefers-reduced-motion: reduce) {")
        media = css[start:]
        self.assertIn("transition-duration: 0.01ms !important;", media)
        self.assertIn("transition-delay: 0ms !important;", media)
        self.assertIn(".main.chat-chrome-hidden .header,", media)
        self.assertIn(".main.chat-chrome-hidden .thread-routing-banner,", media)
        self.assertIn(".main.chat-chrome-hidden .composer-wrap {", media)
        self.assertIn("transform: none;", media)

    def test_css_light_theme_parity(self):
        css = self.css
        selectors = (
            ".hdr-autohide-btn.is-pinned",
            ".chat-chrome-hover-top",
            ".chat-chrome-hover-bottom",
            ".chat-chrome-pill",
            ".chat-chrome-pill-btn",
            ".chat-chrome-pill-btn.primary",
            ".chat-chrome-pill-sep",
        )
        prefixes = (
            ':root[data-theme="light"] ',
            "body.theme-light ",
            "body.light ",
        )
        for sel in selectors:
            for prefix in prefixes:
                pattern = re.escape(prefix) + re.escape(sel) + r"(,|\s*\{)"
                self.assertRegex(
                    css,
                    pattern,
                    "light-theme selector missing: %s%s" % (prefix, sel),
                )

    def test_css_hover_strips_and_pill(self):
        css = self.css
        strip = css[css.index(".chat-chrome-hover-strip {"): css.index(".chat-chrome-hover-top {")]
        self.assertIn("height: 20px;", strip)
        self.assertIn("pointer-events: none;", strip)
        self.assertIn("opacity: 0;", strip)
        self.assertIn(
            ".main.chat-chrome-hidden .chat-chrome-hover-strip {\n  pointer-events: auto;\n  opacity: 1;\n}",
            css,
        )
        pill = css[css.index(".chat-chrome-pill {"): css.index(".main.chat-chrome-hidden .chat-chrome-pill {")]
        self.assertIn("bottom: 16px;", pill)
        self.assertIn("opacity: 0;", pill)
        self.assertIn("pointer-events: none;", pill)
        self.assertIn(
            ".main.chat-chrome-hidden .chat-chrome-pill {\n  opacity: 1;\n  pointer-events: auto;",
            css,
        )
        for frag in (
            ".chat-chrome-pill-btn:hover {",
            ".chat-chrome-pill-btn:focus-visible {",
            ".chat-chrome-pill-btn.primary {",
            ".chat-chrome-pill-btn.primary:hover {",
            ".chat-chrome-pill-sep {",
        ):
            self.assertIn(frag, css)

    def test_html_elements(self):
        html = self.html
        self.assertIn('<main class="main"', html)
        self.assertIn('<header class="header" id="threadHeader"', html)

        # The toggle button lives inside the header, starts auto-hide ON.
        btn_idx = html.index('id="hdrChromeAutoHideBtn"')
        open_tag = html[html.rfind("<button", 0, btn_idx): html.index(">", btn_idx) + 1]
        self.assertIn("hdr-autohide-btn", open_tag)
        self.assertIn("is-autohide-on", open_tag)
        self.assertIn('type="button"', open_tag)
        self.assertIn('aria-pressed="true"', open_tag)
        self.assertLess(btn_idx, html.index("</header>", btn_idx))

        # Hover strips flank the scroll viewport; the pill sits below it.
        self.assertIn(
            '<div class="chat-chrome-hover-strip chat-chrome-hover-top" id="chatChromeHoverTop" aria-hidden="true" title="Hover to reveal header"></div>',
            html,
        )
        self.assertIn(
            '<div class="chat-chrome-hover-strip chat-chrome-hover-bottom" id="chatChromeHoverBottom" aria-hidden="true" title="Hover to reveal composer"></div>',
            html,
        )
        self.assertLess(html.index('id="chatChromeHoverTop"'), html.index('id="threadScroll"'))
        self.assertLess(html.index('id="chatChromeHoverBottom"'), html.index('id="chatChromePill"'))
        self.assertIn(
            '<div class="chat-chrome-pill" id="chatChromePill" role="toolbar" aria-label="Chat header and composer controls" aria-hidden="true">',
            html,
        )
        self.assertIn(
            '<button class="chat-chrome-pill-btn" id="chatChromeShowBtn" type="button" tabindex="-1" title="Show header and composer">Show</button>',
            html,
        )
        self.assertIn('<span class="chat-chrome-pill-sep" aria-hidden="true"></span>', html)
        self.assertIn(
            '<button class="chat-chrome-pill-btn primary" id="chatChromeComposeBtn" type="button" tabindex="-1" title="Show composer and focus reply input">Compose</button>',
            html,
        )
        # The surrounding app ids the feature hooks into.
        for frag in ('id="threadScroll"', 'id="composerWrap"', 'id="replyInput"'):
            self.assertIn(frag, html)

    def test_el_registry(self):
        html = self.html
        for name in (
            "threadScroll",
            "composerWrap",
            "mainPane",
            "hdrChromeAutoHideBtn",
            "chatChromeHoverTop",
            "chatChromeHoverBottom",
            "chatChromePill",
            "chatChromeShowBtn",
            "chatChromeComposeBtn",
        ):
            if name == "mainPane":
                line = '    mainPane: document.querySelector("main.main"),'
            else:
                line = '    %s: document.getElementById("%s"),' % (name, name)
            self.assertIn(line, html, "el registry wiring missing: %s" % name)

    def test_lifecycle_hooks(self):
        html = self.html
        expected = {
            'chatChromeAutoHide.init()': 1,
            'reset("view-switch")': 1,
            'reset("welcome")': 1,
            'reset("thread-switch")': 1,
            'reset("council-switch")': 1,
            'reveal("message-submit")': 2,
            "markProgrammaticScroll()": 2,
        }
        for needle, count in expected.items():
            self.assertEqual(
                html.count(needle), count,
                "expected %d occurrences of %r, found %d" % (count, needle, html.count(needle)),
            )

    def test_markers_order_and_state_machine_purity(self):
        html = self.html
        for marker in (
            _MARKER_CSS, _MARKER_CSS_END,
            _MARKER_SM, _MARKER_SM_END,
            _MARKER_CTL, _MARKER_CTL_END,
        ):
            self.assertEqual(html.count(marker), 1, "marker not unique: %r" % marker)
        self.assertLess(html.index(_MARKER_CSS), html.index(_MARKER_SM))
        self.assertLess(html.index(_MARKER_SM), html.index(_MARKER_CTL))
        self.assertIn('const CHAT_CHROME_AUTOHIDE_LS_KEY = "%s";' % _LS_KEY, self.sm_src)
        # The state machine must stay DOM-free (the controller owns the DOM).
        for forbidden in ("document.", "window.", "localStorage", "matchMedia"):
            self.assertNotIn(forbidden, self.sm_src,
                             "state machine block must not reference %r" % forbidden)

    def test_controller_static_invariants(self):
        ctl = self.ctl_src
        for frag in (
            'el.threadScroll.addEventListener("scroll", onThreadScroll, { passive: true });',
            'document.addEventListener("focusin", function () { stepGuardEvent(); }, true);',
            "saveChatChromeAutoHidePref(getStorage(), nextEnabled);",
            'api.reveal("pill-show")',
            'api.reveal("pill-compose")',
            'api.reveal("hover-top")',
            'api.reveal("hover-bottom")',
            'el.mainPane.classList.add("chat-chrome-hidden");',
            'el.mainPane.classList.remove("chat-chrome-hidden");',
            'type: "sync-scroll"',
            "runCompensationLoop(300, null)",
            "runCompensationLoop(280,",
            'window.matchMedia("(prefers-reduced-motion: reduce)")',
            "suppressScrollUntil = nowMs() + 80;",
            'state.view === "threads"',
        ):
            self.assertIn(frag, ctl, "controller invariant missing: %r" % frag)
        # The zero-jump math is applied both inside the loop and synchronously.
        self.assertGreaterEqual(ctl.count("computeHeaderScrollCompensation("), 2)


class TestChatChromeNodeCheck(unittest.TestCase):
    """node --check over every concatenated inline <script> body."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_bytes().decode("utf-8")

    def test_node_check_on_all_inline_scripts(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        joined = _extract_inline_js(self.html)
        self.assertTrue(joined.strip(), "no inline <script> bodies found")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            js_path = pathlib.Path(tmp) / "index_inline_wp_obl.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
        self.assertEqual(
            proc.returncode, 0,
            "node --check failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )


# ---------------------------------------------------------------------------
# Group 2: pure state machine executed in Node
# ---------------------------------------------------------------------------


class TestChatChromeStateMachineNodeExecution(unittest.TestCase):
    """stepChatChromeAutoHide scenarios, run verbatim in throwaway Node runs."""

    @classmethod
    def setUpClass(cls):
        html = INDEX_HTML.read_bytes().decode("utf-8")
        sm_src = _extract_block(html, _MARKER_SM, _MARKER_SM_END)
        cls.prefix = (_JS_SM_HELPERS, sm_src)

    def _run_js_block(self, js_block, ok_marker, runner_name):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        harness = "\n".join(self.prefix + (js_block,))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "state machine test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_defaults_and_purity(self):
        self._run_js_block(_JS_SM_DEFAULTS_PURITY, "SM_DEFAULTS_AND_PURITY_OK",
                           "run_wp_obl_sm_defaults.js")

    def test_overflow_gate(self):
        self._run_js_block(_JS_SM_OVERFLOW_GATE, "SM_OVERFLOW_GATE_OK",
                           "run_wp_obl_sm_overflow.js")

    def test_hide_threshold_20px(self):
        self._run_js_block(_JS_SM_HIDE_THRESHOLD, "SM_HIDE_THRESHOLD_OK",
                           "run_wp_obl_sm_threshold.js")

    def test_reading_pause_and_direction_reversal(self):
        self._run_js_block(_JS_SM_PAUSE_REVERSAL, "SM_PAUSE_AND_REVERSAL_OK",
                           "run_wp_obl_sm_pause.js")

    def test_cooldown_anti_flutter(self):
        self._run_js_block(_JS_SM_COOLDOWN, "SM_COOLDOWN_OK",
                           "run_wp_obl_sm_cooldown.js")

    def test_sync_scroll_zero_jump_stability(self):
        self._run_js_block(_JS_SM_SYNC_SCROLL, "SM_SYNC_SCROLL_OK",
                           "run_wp_obl_sm_sync.js")

    def test_bidirectional_hide_and_idle_restore(self):
        self._run_js_block(_JS_SM_HIDE_SYMMETRY, "SM_HIDE_SYMMETRY_OK",
                           "run_wp_obl_sm_symmetry.js")

    def test_top_and_bottom_edges(self):
        self._run_js_block(_JS_SM_EDGES, "SM_EDGES_OK",
                           "run_wp_obl_sm_edges.js")

    def test_six_never_hide_guards(self):
        self._run_js_block(_JS_SM_GUARDS, "SM_GUARDS_OK",
                           "run_wp_obl_sm_guards.js")

    def test_prefs_load_save_and_pin_toggle(self):
        self._run_js_block(_JS_SM_PREFS_PIN, "SM_PREFS_AND_PIN_OK",
                           "run_wp_obl_sm_prefs.js")

    def test_manual_reveal_and_lifecycle_reset(self):
        self._run_js_block(_JS_SM_REVEAL_RESET, "SM_REVEAL_AND_RESET_OK",
                           "run_wp_obl_sm_reveal.js")

    def test_header_scroll_compensation_math(self):
        self._run_js_block(_JS_SM_COMPENSATION, "SM_COMPENSATION_OK",
                           "run_wp_obl_sm_compensation.js")


# ---------------------------------------------------------------------------
# Group 3: controller integration executed in Node against a simulated DOM
# ---------------------------------------------------------------------------


class TestChatChromeControllerNodeExecution(unittest.TestCase):
    """chatChromeAutoHide IIFE driven through a fake clock + mock DOM."""

    @classmethod
    def setUpClass(cls):
        html = INDEX_HTML.read_bytes().decode("utf-8")
        sm_src = _extract_block(html, _MARKER_SM, _MARKER_SM_END)
        ctl_src = _extract_block(html, _MARKER_CTL, _MARKER_CTL_END)
        cls.prefix = (_JS_CTL_HARNESS, sm_src, ctl_src, _JS_CTL_HELPERS)

    def _run_js_block(self, js_block, ok_marker, runner_name):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        harness = "\n".join(self.prefix + (js_block,))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "controller test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_default_on_and_hide_dom_state(self):
        self._run_js_block(_JS_CTL_DEFAULT_ON, "CTL_DEFAULT_ON_OK",
                           "run_wp_obl_ctl_default_on.js")

    def test_animated_path_height_lock_and_compensation(self):
        self._run_js_block(_JS_CTL_ANIMATED, "CTL_ANIMATED_OK",
                           "run_wp_obl_ctl_animated.js")

    def test_reduced_motion_synchronous_compensation(self):
        self._run_js_block(_JS_CTL_REDUCED_MOTION, "CTL_REDUCED_MOTION_OK",
                           "run_wp_obl_ctl_reduced.js")

    def test_header_toggle_button_pin_and_reenable(self):
        self._run_js_block(_JS_CTL_TOGGLE, "CTL_TOGGLE_OK",
                           "run_wp_obl_ctl_toggle.js")

    def test_hover_strips_reveal(self):
        self._run_js_block(_JS_CTL_HOVER_STRIPS, "CTL_HOVER_STRIPS_OK",
                           "run_wp_obl_ctl_hover.js")

    def test_pill_show_and_compose(self):
        self._run_js_block(_JS_CTL_PILL, "CTL_PILL_OK",
                           "run_wp_obl_ctl_pill.js")

    def test_guard_integration(self):
        self._run_js_block(_JS_CTL_GUARDS, "CTL_GUARDS_OK",
                           "run_wp_obl_ctl_guards.js")

    def test_lifecycle_reset_reveals(self):
        self._run_js_block(_JS_CTL_RESET, "CTL_RESET_OK",
                           "run_wp_obl_ctl_reset.js")

    def test_programmatic_scroll_suppression(self):
        self._run_js_block(_JS_CTL_PROGRAMMATIC, "CTL_PROGRAMMATIC_OK",
                           "run_wp_obl_ctl_programmatic.js")


if __name__ == "__main__":
    unittest.main()