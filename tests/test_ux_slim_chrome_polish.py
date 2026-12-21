#!/usr/bin/env python3
"""Hermetic tests for the UX slim-chrome & sidebar tonal polish (Bead wp-m74).

The feature lives entirely in ``packages/wolfeden/index.html``:

* a CSS block (``/* --- UX Slim Chrome & Sidebar Tonal Polish (wp-m74) --- */``)
  with the 3-zone warm tonal stepping tokens, the whisper 4-6% tier tinting and
  vertical guides, the slim ~48px header, the collapsible cockpit strip, the
  unified floating composer, the upward popovers, the SSE badge and the
  light-theme parity rules across all three theme selectors;
* a pure, DOM-free helper block
  (``// --- UX Slim Chrome Pure Helpers (wp-m74) ---``);
* the popover/wiring block
  (``// --- UX Slim Chrome Popovers & Wiring (wp-m74) ---``), which drives the
  wp-obl auto-hide controller (``chatChromeAutoHide``) through ``notifyGuard``;
* the wp-obl blocks (preserved state machine + controller extended with wp-m74
  popover guards) that the popovers hook into.

The suite mirrors ``tests/test_chat_chrome_autohide.py`` and is organised in
five groups:

1. Static invariants: file hygiene, marker uniqueness, the preserved DOM ids,
   the popover / more-menu composition and the click wiring.
2. Tonal CSS invariants: the zone tokens, the whisper alpha band, the tier
   guides, the slim/composer/popover rules and the light-theme parity.
3. The pure helpers, extracted verbatim between their marker comments and
   executed in throwaway Node processes (no browser, no DOM, no network).
4. The popover wiring, extracted verbatim together with the wp-obl state
   machine and controller and executed in Node against a simulated DOM (fake
   clock, mock elements) so mutual exclusivity, the auto-hide guard hand-off,
   the Escape / outside-click teardown, the SSE badge and the action morph are
   covered.
5. ``node --check`` over every inline ``<script>`` body.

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

# --- Marker comments delimiting the wp-m74 blocks in index.html --------------

_MARKER_CSS = "/* --- UX Slim Chrome & Sidebar Tonal Polish (wp-m74) --- */"
_MARKER_CSS_END = "/* --- End UX Slim Chrome & Sidebar Tonal Polish (wp-m74) --- */"
_MARKER_HELPERS = "// --- UX Slim Chrome Pure Helpers (wp-m74) ---"
_MARKER_HELPERS_END = "// --- End UX Slim Chrome Pure Helpers (wp-m74) ---"
_MARKER_POPOVERS = "// --- UX Slim Chrome Popovers & Wiring (wp-m74) ---"
_MARKER_POPOVERS_END = "// --- End UX Slim Chrome Popovers & Wiring (wp-m74) ---"

# The wp-obl blocks the popover wiring integrates with (state machine preserved;
# controller extended with wp-m74 popover overlay guards).
_MARKER_SM = "// --- Chat Chrome Auto-Hide Hysteresis State Machine (wp-obl) ---"
_MARKER_SM_END = "// --- End Chat Chrome Auto-Hide Hysteresis State Machine (wp-obl) ---"
_MARKER_CTL = "// --- Chat Chrome Auto-Hide Controller (wp-obl) ---"
_MARKER_CTL_END = "// --- End Chat Chrome Auto-Hide Controller (wp-obl) ---"

# Every DOM id the slim chrome relies on. They must all survive the redesign.
HEADER_IDS = (
    "threadHeader", "hdrTitle", "hdrProjectBtn", "hdrRole", "hdrModel", "hdrEffort",
    "hdrContextInline", "hdrPr", "hdrStatusWrap", "hdrStatus", "hdrDot", "hdrStatusText",
    "hdrTelemetryPopover", "hdrBilling", "hdrMismatch", "hdrCost", "hdrContext",
    "hdrCache", "hdrTokens", "hdrTokRate", "hdrWarm", "hdrSid", "hdrDrawerBtn",
    "hdrStopBtn", "hdrMoreWrap", "hdrMoreBtn", "hdrMoreMenu", "hdrCompactBtn",
    "hdrUndoBtn", "hdrUndoCount", "hdrChromeAutoHideBtn", "hdrChromeAutoHideLabel",
    "hdrPinBtn", "hdrArchiveBtn", "hdrHandoffBtn",
)
COCKPIT_IDS = (
    "cockpitHealthStrip", "cockpitHealthBadge", "cockpitPackCounters",
    "cockpitBlockedPill", "cockpitApprovalsPill", "cockpitPrCiPill",
    "cockpitGuardPill", "cockpitOpenBeadsBtn", "cockpitReadyCountPill",
    "cockpitExpandBtn", "cockpitBdBanner", "cockpitBdBannerText",
    "cockpitBdBannerDismiss",
)
COMPOSER_IDS = (
    "composerWrap", "replyInput", "composerControls", "composerAttachWrap",
    "composerAttachBtn", "composerAttachPopover", "attachImgBtn", "replyAddDirBtn",
    "replyModel", "replyEffort", "replyPermMode", "composerCwdWrap",
    "composerCwdChip", "composerCwdChipLabel", "composerCwdPopover", "replyCwd",
    "quickAddDirBar", "composerSseBadge", "streamHintText", "composerActionMorph",
    "composerStopBtn", "replySend", "composerStatus", "threadRoutingBanner",
    "threadScroll", "chatChromeHoverTop", "chatChromeHoverBottom", "chatChromePill",
)

# The telemetry chips the header popover houses, in markup order.
TELEMETRY_CHIP_IDS = (
    "hdrBilling", "hdrMismatch", "hdrCost", "hdrContext", "hdrCache",
    "hdrTokens", "hdrTokRate", "hdrWarm", "hdrSid",
)
# The actions the header "more" menu houses.
MORE_MENU_ITEM_IDS = (
    "hdrCompactBtn", "hdrUndoBtn", "hdrChromeAutoHideBtn", "hdrPinBtn",
    "hdrArchiveBtn", "hdrHandoffBtn",
)

# The three theme selectors the light parity rules must cover.
LIGHT_PREFIXES = (
    ':root[data-theme="light"] ',
    "body.theme-light ",
    "body.light ",
)
# Surfaces the light theme must restyle (brief: parity across all three
# prefixes for each of these selectors).
LIGHT_PARITY_SELECTORS = (
    ".project-rail", ".sidebar", ".sidebar-top", ".session-list", ".main",
    ".header", ".hdr-telemetry-popover", ".hdr-more-menu", ".cockpit-strip",
    ".composer-box", ".composer-attach-popover", ".composer-cwd-popover",
    ".composer-sse-badge",
)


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


def _extract_function(html: str, name: str) -> str:
    """Verbatim source of ``function <name>(...) { ... }`` (brace matched).

    The two helpers this is used for (``closeHdrMoreMenu`` /
    ``toggleHdrMoreMenu``) contain no braces inside strings or comments, so a
    plain depth count is exact; the callers additionally assert on the
    extracted text so a drift would fail loudly rather than silently.
    """
    start = html.index("function %s(" % name)
    brace = html.index("{", start)
    depth = 0
    for i in range(brace, len(html)):
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
    raise AssertionError("unbalanced function body: %s" % name)


def _element_slice(html: str, element_id: str) -> str:
    """The full markup of the element carrying ``id="<element_id>"``.

    Walks the opening tag's element name and counts nested open/close tags of
    the same name so the returned slice is the element itself, not a prefix of
    its parent.
    """
    id_idx = html.index('id="%s"' % element_id)
    open_start = html.rfind("<", 0, id_idx)
    tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9-]*)", html[open_start:])
    assert tag_match, "no opening tag found for id=%s" % element_id
    tag = tag_match.group(1)
    pattern = re.compile(r"</?%s\b[^>]*>" % re.escape(tag), re.I)
    depth = 1
    pos = html.index(">", id_idx) + 1
    while depth > 0:
        match = pattern.search(html, pos)
        assert match, "unbalanced <%s> for id=%s" % (tag, element_id)
        depth += -1 if match.group(0).startswith("</") else 1
        pos = match.end()
    return html[open_start:pos]


def _header_slice(html: str) -> str:
    """The ``<header class="header" id="threadHeader">...</header>`` markup."""
    start = html.index('<header class="header" id="threadHeader"')
    end = html.index("</header>", start) + len("</header>")
    return html[start:end]


def _body_slice(html: str) -> str:
    """Everything between ``<body>`` and ``</body>`` (the HTML, not the CSS)."""
    start = html.index("<body")
    end = html.index("</body>")
    return html[start:end]


# ---------------------------------------------------------------------------
# Group 3: pure helper scenarios (run verbatim in throwaway Node processes)
# ---------------------------------------------------------------------------

_JS_ASSERT_PRELUDE = r'''
const assert = require("assert");
'''

_JS_CTX_PCT = r'''
// --- wp-e3l.13 HELPERS: formatExactTokenCount, computeContextBandThresholds, classifyContextPillState ---
assert.strictEqual(CTX_BAND_BASE_COMPACT_PCT, 65);
assert.strictEqual(CTX_BAND_BASE_YELLOW_PCT, 40);
assert.strictEqual(CTX_BAND_BASE_RED_PCT, 55);

// Exact token formatting.
assert.strictEqual(formatExactTokenCount(0), "0");
assert.strictEqual(formatExactTokenCount(-10), "0");
assert.strictEqual(formatExactTokenCount(NaN), "0");
assert.strictEqual(formatExactTokenCount(950), "950");
assert.strictEqual(formatExactTokenCount(12345), "12,345");
assert.strictEqual(formatExactTokenCount(200000), "200,000");
assert.strictEqual(formatExactTokenCount(1234567), "1,234,567");

// Default thresholds at 65% (normal vs Low-Spend).
assert.deepStrictEqual(computeContextBandThresholds(65, false), {
  compactAt: 65, yellowAt: 40, redAt: 55, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(undefined, false), {
  compactAt: 65, yellowAt: 40, redAt: 55, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(65, true), {
  compactAt: 65, yellowAt: 35, redAt: 50, lowSpend: true,
});

// Proportional scaling across clamped custom thresholds (50, 75, 80, 95) + Low-Spend.
assert.deepStrictEqual(computeContextBandThresholds(50, false), {
  compactAt: 50, yellowAt: 31, redAt: 42, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(75, false), {
  compactAt: 75, yellowAt: 46, redAt: 63, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(80, false), {
  compactAt: 80, yellowAt: 49, redAt: 68, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(95, false), {
  compactAt: 95, yellowAt: 58, redAt: 80, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(30, false), {
  compactAt: 50, yellowAt: 31, redAt: 42, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(120, false), {
  compactAt: 95, yellowAt: 58, redAt: 80, lowSpend: false,
});
assert.deepStrictEqual(computeContextBandThresholds(50, true), {
  compactAt: 50, yellowAt: 26, redAt: 37, lowSpend: true,
});
assert.deepStrictEqual(computeContextBandThresholds(80, true), {
  compactAt: 80, yellowAt: 44, redAt: 63, lowSpend: true,
});

// Always visible at 0% when ctxWin > 0.
const zero = classifyContextPillState({ ctxUsed: 0, ctxWin: 200000, ctxPct: 0 });
assert.strictEqual(zero.visible, true);
assert.strictEqual(zero.band, "ok");
assert.strictEqual(zero.cssClass, "ok");
assert.strictEqual(zero.label, "0% ctx");
assert.ok(zero.title.includes("0 / 200,000 tokens"));
assert.ok(zero.popoverHint.includes("0 / 200,000 tok"));
assert.ok(zero.popoverHint.includes("Auto-compact at 65%"));

// Fresh ctx post-compaction when hasPendingCompaction && used === 0.
const fresh = classifyContextPillState({ ctxUsed: 0, ctxWin: 200000, hasPendingCompaction: true });
assert.strictEqual(fresh.visible, true);
assert.strictEqual(fresh.band, "fresh");
assert.strictEqual(fresh.cssClass, "fresh");
assert.strictEqual(fresh.label, "Fresh ctx");
assert.ok(fresh.title.includes("0 / 200,000 tokens"));
assert.ok(fresh.popoverHint.includes("Fresh ctx"));

const freshNoWin = classifyContextPillState({ ctxUsed: 0, ctxWin: 0, hasPendingCompaction: true });
assert.strictEqual(freshNoWin.visible, true);
assert.strictEqual(freshNoWin.band, "fresh");
assert.ok(freshNoWin.title.includes("0 tokens"));

// Green (<40%), Yellow (40-54%), Red (>=55%) at default 65%.
const greenLow = classifyContextPillState({ ctxUsed: 15000, ctxWin: 200000, ctxPct: 7.5 });
assert.strictEqual(greenLow.band, "ok");
assert.strictEqual(greenLow.label, "7.5% ctx");
assert.ok(greenLow.title.includes("15,000 / 200,000 tokens"));

const greenEdge = classifyContextPillState({ ctxUsed: 78800, ctxWin: 200000, ctxPct: 39.4 });
assert.strictEqual(greenEdge.band, "ok");
assert.strictEqual(greenEdge.label, "39% ctx");

const yellowRounded = classifyContextPillState({ ctxUsed: 79800, ctxWin: 200000, ctxPct: 39.9 });
assert.strictEqual(yellowRounded.band, "warn");
assert.strictEqual(yellowRounded.label, "40% ctx");

const yellowStart = classifyContextPillState({ ctxUsed: 80000, ctxWin: 200000, ctxPct: 40 });
assert.strictEqual(yellowStart.band, "warn");
assert.strictEqual(yellowStart.cssClass, "warn");
assert.strictEqual(yellowStart.label, "40% ctx");

const yellowEnd = classifyContextPillState({ ctxUsed: 108800, ctxWin: 200000, ctxPct: 54.4 });
assert.strictEqual(yellowEnd.band, "warn");
assert.strictEqual(yellowEnd.label, "54% ctx");

const redRounded = classifyContextPillState({ ctxUsed: 109800, ctxWin: 200000, ctxPct: 54.9 });
assert.strictEqual(redRounded.band, "danger");
assert.strictEqual(redRounded.label, "55% ctx");

const redStart = classifyContextPillState({ ctxUsed: 110000, ctxWin: 200000, ctxPct: 55 });
assert.strictEqual(redStart.band, "danger");
assert.strictEqual(redStart.cssClass, "danger");
assert.strictEqual(redStart.label, "55% ctx");

// Low-Spend nudges yellow/red down by 5 points (35/50 at default 65%).
const lsWarn = classifyContextPillState({ ctxUsed: 70000, ctxWin: 200000, ctxPct: 35, lowSpend: true });
assert.strictEqual(lsWarn.band, "warn");
assert.ok(lsWarn.popoverHint.includes("(Low-Spend)"));
const lsDanger = classifyContextPillState({ ctxUsed: 100000, ctxWin: 200000, ctxPct: 50, lowSpend: true });
assert.strictEqual(lsDanger.band, "danger");

// Auto-compact off note.
const acOff = classifyContextPillState({ ctxUsed: 120000, ctxWin: 200000, autoCompactEnabled: false });
assert.strictEqual(acOff.band, "danger");
assert.ok(acOff.title.includes("Auto-compact off (threshold 65%)"));

// Custom threshold scaling inside classifyContextPillState (80 -> 49/68).
const customOk = classifyContextPillState({ ctxUsed: 96000, ctxWin: 200000, ctxPct: 48, autoCompactThresholdPct: 80 });
assert.strictEqual(customOk.band, "ok");
const customWarn = classifyContextPillState({ ctxUsed: 98000, ctxWin: 200000, ctxPct: 49, autoCompactThresholdPct: 80 });
assert.strictEqual(customWarn.band, "warn");
const customDanger = classifyContextPillState({ ctxUsed: 136000, ctxWin: 200000, ctxPct: 68, autoCompactThresholdPct: 80 });
assert.strictEqual(customDanger.band, "danger");

// Hidden when no window size and no pending compaction.
const hidden = classifyContextPillState({ ctxUsed: 0, ctxWin: 0 });
assert.strictEqual(hidden.visible, false);
assert.strictEqual(hidden.band, "none");
assert.strictEqual(hidden.label, "");

console.log("HELPERS_CTX_PCT_OK");
'''

_JS_PR_PILL = r'''
// --- wp-m74 HELPERS: shouldShowInlinePrPill ---
// An active PR (url and/or a positive number) shows the pill.
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "https://github.com/o/r/pull/12", number: 12 } }), true);
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "", number: 42 } }), true, "a bare number is enough");
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "  https://x/y  " } }), true, "the url is trimmed");
assert.strictEqual(shouldShowInlinePrPill({ pr: { number: "7" } }), true, "a numeric string coerces");
assert.strictEqual(shouldShowInlinePrPill({ pr: { number: 1 } }), true);

// No PR, or a PR without a usable url/number, hides it.
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "", number: 0 } }), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "   ", number: -1 } }), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "", number: NaN } }), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "", number: "nope" } }), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: {} }), false);
assert.strictEqual(shouldShowInlinePrPill({}), false);
assert.strictEqual(shouldShowInlinePrPill(null), false);
assert.strictEqual(shouldShowInlinePrPill(undefined), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: null }), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: "https://github.com/o/r/pull/1" }), false, "not an object");
assert.strictEqual(shouldShowInlinePrPill({ pr: 12 }), false);

// An explicit prTagVisible === false always wins, even for an active PR.
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "https://x/y", number: 3 } }, false), false);
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "", number: 0 } }, false), false);
// Any other value (undefined / true / "false") leaves the PR data in charge.
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "https://x/y" } }, undefined), true);
assert.strictEqual(shouldShowInlinePrPill({ pr: { url: "https://x/y" } }, true), true);

console.log("HELPERS_PR_PILL_OK");
'''

_JS_COCKPIT_STATE = r'''
// --- wp-m74 HELPERS: classifyCockpitStripState ---
function allGreen() {
  return {
    health: { status: "healthy", alerts: [] },
    pack: { blocked_count: 0, pending_approvals_count: 0 },
    pr_ci: { failing_count: 0 },
    workload_guard: { level: "ok" },
  };
}

// An all-green snapshot collapses the strip.
let snap = classifyCockpitStripState(allGreen());
assert.strictEqual(snap.collapsed, true);
assert.strictEqual(snap.hasAlerts, false);
assert.strictEqual(snap.status, "healthy");
assert.deepStrictEqual(snap.reasons, []);

// Every alert condition individually forces the strip open.
const CASES = [
  { name: "status:attention", snap: Object.assign(allGreen(), { health: { status: "attention", alerts: [] } }), want: ["status:attention"] },
  { name: "status:degraded", snap: Object.assign(allGreen(), { health: { status: "degraded", alerts: [] } }), want: ["status:degraded"] },
  { name: "status:critical", snap: Object.assign(allGreen(), { health: { status: "critical", alerts: [] } }), want: ["status:critical"] },
  { name: "alerts", snap: { health: { status: "healthy", alerts: ["disk 91%"] }, pack: {}, pr_ci: {}, workload_guard: {} }, want: ["alerts:1"] },
  { name: "blocked", snap: Object.assign(allGreen(), { pack: { blocked_count: 2, pending_approvals_count: 0 } }), want: ["blocked:2"] },
  { name: "approvals", snap: Object.assign(allGreen(), { pack: { blocked_count: 0, pending_approvals_count: 1 } }), want: ["approvals:1"] },
  { name: "pr_failing", snap: Object.assign(allGreen(), { pr_ci: { failing_count: 3 } }), want: ["pr_failing:3"] },
  { name: "guard:warn", snap: Object.assign(allGreen(), { workload_guard: { level: "warn" } }), want: ["guard:warn"] },
  { name: "guard:critical", snap: Object.assign(allGreen(), { workload_guard: { level: "critical" } }), want: ["guard:critical"] },
];
for (const c of CASES) {
  const out = classifyCockpitStripState(c.snap);
  assert.strictEqual(out.collapsed, false, c.name + " must expand the strip");
  assert.strictEqual(out.hasAlerts, true, c.name + " must report hasAlerts");
  assert.deepStrictEqual(out.reasons, c.want, c.name + " reason list");
}

// Status is case-insensitive and normalised; an unknown status is treated as healthy.
assert.strictEqual(classifyCockpitStripState({ health: { status: "CRITICAL" } }).reasons[0], "status:critical");
assert.strictEqual(classifyCockpitStripState({ health: { status: " Attention " } }).collapsed, true,
  "an unknown status string falls back to healthy");
assert.strictEqual(classifyCockpitStripState({ health: { status: "banana" } }).status, "healthy");
assert.strictEqual(classifyCockpitStripState({ health: {} }).collapsed, true);
assert.strictEqual(classifyCockpitStripState({}).collapsed, true);
assert.strictEqual(classifyCockpitStripState(null).collapsed, true);
assert.strictEqual(classifyCockpitStripState(undefined).collapsed, true);
assert.strictEqual(classifyCockpitStripState("not-an-object").collapsed, true);
// Non-object sub-sections are ignored rather than throwing.
assert.strictEqual(classifyCockpitStripState({ health: "healthy", pack: 7, pr_ci: null, workload_guard: [] }).collapsed, true);

// Alerts: falsy entries are filtered, a non-array alerts field is ignored.
assert.strictEqual(classifyCockpitStripState({ health: { alerts: [null, "x", false, "y"] } }).reasons[0], "alerts:2");
assert.strictEqual(classifyCockpitStripState({ health: { alerts: [] } }).collapsed, true);
assert.strictEqual(classifyCockpitStripState({ health: { alerts: "boom" } }).collapsed, true);
assert.strictEqual(classifyCockpitStripState({ health: { alerts: null } }).collapsed, true);

// Counts coerce from strings; zero / negative / non-numeric never alert.
assert.strictEqual(classifyCockpitStripState({ pack: { blocked_count: "2" } }).reasons[0], "blocked:2");
assert.strictEqual(classifyCockpitStripState({ pack: { blocked_count: -1 } }).collapsed, true);
assert.strictEqual(classifyCockpitStripState({ pack: { blocked_count: "nope" } }).collapsed, true);
assert.strictEqual(classifyCockpitStripState({ pr_ci: { failing_count: "0" } }).collapsed, true);
assert.strictEqual(classifyCockpitStripState({ workload_guard: { level: "OK" } }).collapsed, true,
  "a guard level other than warn/critical never alerts");
assert.strictEqual(classifyCockpitStripState({ workload_guard: { level: "WARN" } }).reasons[0], "guard:warn");

// Several alerts at once keep the documented order.
const multi = classifyCockpitStripState({
  health: { status: "degraded", alerts: ["a", "b"] },
  pack: { blocked_count: 1, pending_approvals_count: 2 },
  pr_ci: { failing_count: 3 },
  workload_guard: { level: "critical" },
});
assert.strictEqual(multi.collapsed, false);
assert.deepStrictEqual(multi.reasons, [
  "status:degraded", "alerts:2", "blocked:1", "approvals:2", "pr_failing:3", "guard:critical",
]);

console.log("HELPERS_COCKPIT_STATE_OK");
'''


_JS_SSE_BADGE = r'''
// --- wp-m74 HELPERS: classifySseBadgeState ---
// Connected: nothing to show, healthy tone, no text.
assert.deepStrictEqual(classifySseBadgeState(true, "Live SSE stream"), { visible: false, tone: "healthy", text: "" });
assert.deepStrictEqual(classifySseBadgeState(true, ""), { visible: false, tone: "healthy", text: "" });
assert.deepStrictEqual(classifySseBadgeState(true, "Reconnecting\u2026"), { visible: false, tone: "healthy", text: "" });

// Disconnected: visible, reconnecting tone, and the fallback text.
assert.deepStrictEqual(classifySseBadgeState(false, ""), { visible: true, tone: "reconnecting", text: "Reconnecting\u2026" });
assert.deepStrictEqual(classifySseBadgeState(false, undefined), { visible: true, tone: "reconnecting", text: "Reconnecting\u2026" });
assert.deepStrictEqual(classifySseBadgeState(false, null), { visible: true, tone: "reconnecting", text: "Reconnecting\u2026" });
assert.deepStrictEqual(classifySseBadgeState(false, 42), { visible: true, tone: "reconnecting", text: "Reconnecting\u2026" });
assert.deepStrictEqual(classifySseBadgeState(false, "   "), { visible: true, tone: "reconnecting", text: "Reconnecting\u2026" });

// The stale placeholder label is replaced by the fallback, whatever the case.
assert.strictEqual(classifySseBadgeState(false, "Live SSE stream").text, "Reconnecting\u2026");
assert.strictEqual(classifySseBadgeState(false, "live sse stream").text, "Reconnecting\u2026");
assert.strictEqual(classifySseBadgeState(false, "  LIVE SSE STREAM  ").text, "Reconnecting\u2026");

// A real message is preserved verbatim (only trimmed).
assert.strictEqual(classifySseBadgeState(false, "Syncing\u2026").text, "Syncing\u2026");
assert.strictEqual(classifySseBadgeState(false, "  Stream dropped  ").text, "Stream dropped");
assert.strictEqual(classifySseBadgeState(false, "Reconnecting\u2026").text, "Reconnecting\u2026");

console.log("HELPERS_SSE_BADGE_OK");
'''

_JS_COMPOSER_ACTION = r'''
// --- wp-m74 HELPERS: computeComposerActionState (all five modes) ---
// 1. Idle: a plain Send.
assert.deepStrictEqual(computeComposerActionState({}), {
  mode: "send", showStop: false, showSend: true, sendLabel: "Send", isQueueMode: false, morphToStop: false,
});
assert.deepStrictEqual(computeComposerActionState(null).mode, "send");
assert.deepStrictEqual(computeComposerActionState(undefined).mode, "send");
assert.deepStrictEqual(computeComposerActionState("nope").mode, "send");
assert.deepStrictEqual(computeComposerActionState({ isStreaming: false, canStop: true, canReply: true }).mode, "send");

// 2. Streaming with a stop endpoint and no draft: the button morphs into Stop.
assert.deepStrictEqual(computeComposerActionState({ isStreaming: true, canStop: true, canReply: true }), {
  mode: "stop", showStop: true, showSend: false, sendLabel: "Queue", isQueueMode: true, morphToStop: true,
});
assert.strictEqual(computeComposerActionState({ isStreaming: true, canStop: true, hasDraft: false }).morphToStop, true);

// 3. Streaming, stop endpoint, draft in progress: Queue + Stop side by side.
assert.deepStrictEqual(computeComposerActionState({ isStreaming: true, canStop: true, hasDraft: true }), {
  mode: "queue-and-stop", showStop: true, showSend: true, sendLabel: "Queue", isQueueMode: true, morphToStop: false,
});

// 4. Streaming with no stop endpoint: Queue (or Send when replying is closed).
assert.deepStrictEqual(computeComposerActionState({ isStreaming: true, canStop: false, canReply: true }), {
  mode: "queue", showStop: false, showSend: true, sendLabel: "Queue", isQueueMode: true, morphToStop: false,
});
assert.deepStrictEqual(computeComposerActionState({ isStreaming: true, canStop: false, canReply: false }), {
  mode: "queue", showStop: false, showSend: true, sendLabel: "Send", isQueueMode: false, morphToStop: false,
});

// 5. Bridge mode wins over every streaming state.
assert.deepStrictEqual(computeComposerActionState({ bridgeActive: true, bridgeMode: "dispatch" }), {
  mode: "bridge", showStop: false, showSend: true, sendLabel: "Dispatch", isQueueMode: false, morphToStop: false,
});
assert.strictEqual(computeComposerActionState({ bridgeActive: true, bridgeMode: "inbox" }).sendLabel, "Send Memo");
assert.strictEqual(computeComposerActionState({ bridgeActive: true }).sendLabel, "Send Memo", "inbox is the default");
assert.strictEqual(computeComposerActionState({ bridgeActive: true, bridgeMode: "DISPATCH" }).sendLabel, "Send Memo",
  "the mode match is exact");
// A bridge dispatch while streaming still offers Stop, but never morphs.
assert.deepStrictEqual(computeComposerActionState({
  bridgeActive: true, bridgeMode: "dispatch", isStreaming: true, canStop: true, hasDraft: true,
}), {
  mode: "bridge", showStop: true, showSend: true, sendLabel: "Dispatch", isQueueMode: false, morphToStop: false,
});
// Without a stop endpoint the bridge hides Stop.
assert.strictEqual(computeComposerActionState({ bridgeActive: true, isStreaming: true, canStop: false }).showStop, false);

// Truthiness coercion: the flags are read through Boolean().
assert.strictEqual(computeComposerActionState({ isStreaming: "yes", canStop: 1 }).mode, "stop");
assert.strictEqual(computeComposerActionState({ isStreaming: 0, canStop: 1 }).mode, "send");
assert.strictEqual(computeComposerActionState({ isStreaming: 1, canStop: 0, canReply: 1 }).mode, "queue");
assert.strictEqual(computeComposerActionState({ bridgeActive: 1 }).mode, "bridge");

// Priority order: bridge > stop > queue-and-stop > queue > send.
assert.strictEqual(computeComposerActionState({
  bridgeActive: true, isStreaming: true, canStop: true, hasDraft: true,
}).mode, "bridge");

console.log("HELPERS_COMPOSER_ACTION_OK");
'''

_JS_CWD_CHIP = r'''
// --- wp-m74 HELPERS: formatCwdChipLabel ---
// The chip shows the last path segment, never the whole path.
assert.strictEqual(formatCwdChipLabel("C:\\code\\wolfepack"), "wolfepack");
assert.strictEqual(formatCwdChipLabel("/home/dion/code/wolfepack"), "wolfepack");
assert.strictEqual(formatCwdChipLabel("C:/code/repo"), "repo", "mixed separators split the same way");
assert.strictEqual(formatCwdChipLabel("code"), "code", "a bare name is its own base");
assert.strictEqual(formatCwdChipLabel("  /home/dion/wolfepack  "), "wolfepack", "the input is trimmed");

// Trailing separators are stripped before the split.
assert.strictEqual(formatCwdChipLabel("C:\\code\\wolfepack\\"), "wolfepack");
assert.strictEqual(formatCwdChipLabel("C:\\code\\wolfepack\\\\"), "wolfepack", "repeated separators collapse");
assert.strictEqual(formatCwdChipLabel("C:\\code\\wolfepack\\  "), "wolfepack", "trailing whitespace trims first");
assert.strictEqual(formatCwdChipLabel("/home/dion/repo///"), "repo");
assert.strictEqual(formatCwdChipLabel("C:\\code\\"), "code");

// Drive roots keep their separator; a bare root keeps its own.
assert.strictEqual(formatCwdChipLabel("C:\\"), "C:\\");
assert.strictEqual(formatCwdChipLabel("C:"), "C:\\");
assert.strictEqual(formatCwdChipLabel("d:\\"), "d:\\");
assert.strictEqual(formatCwdChipLabel("/"), "/");
assert.strictEqual(formatCwdChipLabel("\\\\"), "\\");
assert.strictEqual(formatCwdChipLabel("\\"), "\\");

// Empty / non-string input reads as "No folder".
assert.strictEqual(formatCwdChipLabel(""), "No folder");
assert.strictEqual(formatCwdChipLabel("   "), "No folder");
assert.strictEqual(formatCwdChipLabel(null), "No folder");
assert.strictEqual(formatCwdChipLabel(undefined), "No folder");
assert.strictEqual(formatCwdChipLabel(42), "No folder");
assert.strictEqual(formatCwdChipLabel({}), "No folder");

// Long bases truncate to 25 characters plus an ellipsis.
const long = "a-very-long-folder-name-that-overflows";
assert.ok(long.length > 26, "the fixture base must overflow the chip");
assert.strictEqual(formatCwdChipLabel("/code/" + long), long.slice(0, 25) + "\u2026");
assert.strictEqual(formatCwdChipLabel("/code/" + long).length, 26);
assert.strictEqual(formatCwdChipLabel("/code/" + "b".repeat(26)), "b".repeat(26), "exactly 26 is not truncated");
assert.strictEqual(formatCwdChipLabel("/code/" + "c".repeat(27)), "c".repeat(25) + "\u2026");
// The truncation applies to the base segment only, not to the whole path.
assert.strictEqual(formatCwdChipLabel("/some/very/deep/path/tree/" + "d".repeat(30)), "d".repeat(25) + "\u2026");

console.log("HELPERS_CWD_CHIP_OK");
'''

_JS_SIDEBAR_TIER = r'''
// --- wp-m74 HELPERS: normalizeSidebarTier ---
// Alpha aliases.
for (const r of ["alpha", "Alpha", "ALPHA", "  alpha  ", "wolfe", "Wolfe", "den_lead", "lead", "Lead"]) {
  assert.strictEqual(normalizeSidebarTier(r), "alpha", r + " -> alpha");
}
// Beta aliases.
for (const r of ["beta", "Beta", "BETA", " beta ", "manager", "Manager"]) {
  assert.strictEqual(normalizeSidebarTier(r), "beta", r + " -> beta");
}
// Reviewer aliases.
for (const r of ["reviewer", "Reviewer", "REVIEWER", " reviewer ", "review", "Review"]) {
  assert.strictEqual(normalizeSidebarTier(r), "reviewer", r + " -> reviewer");
}
// Everything else is a Pup.
for (const r of ["pup", "Pup", "worker", "Worker", "", "   ", "unknown", "intern", "alpha-beta"]) {
  assert.strictEqual(normalizeSidebarTier(r), "pup", JSON.stringify(r) + " -> pup");
}
assert.strictEqual(normalizeSidebarTier(null), "pup");
assert.strictEqual(normalizeSidebarTier(undefined), "pup");
assert.strictEqual(normalizeSidebarTier(0), "pup");
assert.strictEqual(normalizeSidebarTier({}), "pup");
assert.strictEqual(normalizeSidebarTier([]), "pup");

console.log("HELPERS_SIDEBAR_TIER_OK");
'''


# ---------------------------------------------------------------------------
# Group 4: popover / auto-hide integration scenarios (simulated DOM, Node)
# ---------------------------------------------------------------------------

_JS_INT_HARNESS = r'''
// --- wp-m74 simulated DOM harness (test-only; installed before the blocks) ---
const assert = require("assert");

// Deterministic clock: the auto-hide controller reads time exclusively via Date.now().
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

// prefers-reduced-motion switch: true keeps the compensation synchronous so
// the scenarios can assert exact scrollTop values.
let __reducedMotion = true;

// Element mock factory: classList, attributes, listeners, dataset, bubbling.
function makeEl(name) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const node = {
    __name: name,
    style: {},
    dataset: {},
    offsetHeight: 0,
    value: "",
    disabled: false,
    title: "",
    innerHTML: "",
    textContent: "",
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
    // Dispatch an event at this node. The event carries a stopPropagation
    // counter and bubbles to document unless the element handler stopped it,
    // exactly like the browser the wiring relies on.
    __dispatch: function (type, extra) {
      const ev = extra || {};
      ev.__stopCount = 0;
      ev.stopPropagation = function () { ev.__stopCount += 1; };
      if (!ev.target) ev.target = node;
      (listeners[type] || []).slice().forEach(function (fn) { fn(ev); });
      if (ev.__stopCount === 0 && global.document && global.document.__dispatch) {
        global.document.__dispatch(type, ev);
      }
      return ev;
    },
    // Overridden per element below to mirror the real markup nesting.
    contains: function () { return false; },
    focus: function () { node.focusCalls += 1; },
  };
  return node;
}

const E = {};
[
  "attachImgBtn", "chatChromeComposeBtn", "chatChromeHoverBottom", "chatChromeHoverTop",
  "chatChromePill", "chatChromeShowBtn", "composerActionMorph", "composerAttachBtn",
  "composerAttachPopover", "composerAttachWrap", "composerCwdChip", "composerCwdChipLabel",
  "composerCwdPopover", "composerCwdWrap", "composerSseBadge", "composerStopBtn",
  "composerWrap", "hdrArchiveBtn", "hdrChromeAutoHideBtn", "hdrChromeAutoHideLabel",
  "hdrCompactBtn", "hdrHandoffBtn", "hdrMoreBtn", "hdrMoreMenu", "hdrPinBtn", "hdrStatus",
  "hdrStatusWrap", "hdrTelemetryPopover", "hdrUndoBtn", "mainPane", "replyAddDirBtn",
  "replyCwd", "replyInput", "replySend", "streamHintText", "threadHeader",
  "threadRoutingBanner", "threadScroll", "quickAddDirBar",
].forEach(function (n) { E[n] = makeEl(n); });

E.threadHeader.offsetHeight = 72;
E.composerWrap.offsetHeight = 56;
E.threadRoutingBanner.offsetHeight = 24; // never carries the "show" class -> not visible chrome
E.mainPane.offsetHeight = 800;

// Containment mirrors the real markup: each wrap contains itself, its trigger
// and its popover (replyAddDirBtn lives inside the *attach* popover, so the
// cwd wrap must NOT contain it -- that is what makes stopPropagation matter).
E.composerWrap.contains = function (n) { return n === E.replyInput; };
E.hdrStatusWrap.contains = function (n) {
  return n === E.hdrStatusWrap || n === E.hdrStatus || n === E.hdrTelemetryPopover;
};
E.composerAttachWrap.contains = function (n) {
  return n === E.composerAttachWrap || n === E.composerAttachBtn
    || n === E.composerAttachPopover || n === E.attachImgBtn || n === E.replyAddDirBtn;
};
E.composerCwdWrap.contains = function (n) {
  return n === E.composerCwdWrap || n === E.composerCwdChip || n === E.composerCwdChipLabel
    || n === E.composerCwdPopover || n === E.replyCwd || n === E.quickAddDirBar;
};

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

// document mock: activeElement, getElementById, overlay querySelector and the
// capture-phase listeners the controller registers.
const __docListeners = {};
global.document = {
  activeElement: null,
  // Evaluates the popover .open overlay selectors against the mock elements so
  // both class-based overlayOpen checks and aria-expanded flags are exercised.
  querySelector: function (sel) {
    const s = String(sel || "");
    const checks = [
      [".hdr-telemetry-popover.open", E.hdrTelemetryPopover],
      [".composer-attach-popover.open", E.composerAttachPopover],
      [".composer-cwd-popover.open", E.composerCwdPopover],
      [".hdr-more-menu.open", E.hdrMoreMenu],
      [".quick-add-dir-bar.open", E.quickAddDirBar],
    ];
    for (let i = 0; i < checks.length; i++) {
      if (s.indexOf(checks[i][0]) >= 0 && checks[i][1] && checks[i][1].classList.contains("open")) {
        return checks[i][1];
      }
    }
    return null;
  },
  getElementById: function (id) { return E[id] || null; },
  addEventListener: function (type, fn) {
    if (!__docListeners[type]) __docListeners[type] = [];
    __docListeners[type].push(fn);
  },
  __dispatch: function (type, extra) {
    const ev = extra || {};
    if (!ev.stopPropagation) {
      ev.__stopCount = 0;
      ev.stopPropagation = function () { ev.__stopCount += 1; };
    }
    (__docListeners[type] || []).slice().forEach(function (fn) { fn(ev); });
    return ev;
  },
};

// window mock: localStorage, matchMedia and the resize listener the wiring uses.
const __winListeners = {};
global.window = {
  localStorage: __storage,
  matchMedia: function (q) {
    return { matches: Boolean(__reducedMotion) && q === "(prefers-reduced-motion: reduce)" };
  },
  addEventListener: function (type, fn) {
    if (!__winListeners[type]) __winListeners[type] = [];
    __winListeners[type].push(fn);
  },
  __dispatch: function (type, extra) {
    const ev = extra || {};
    (__winListeners[type] || []).slice().forEach(function (fn) { fn(ev); });
    return ev;
  },
};

// The "+ Folder" item hands off to openQuickAddDirBar(), which lives outside
// the extracted blocks; a spy records the call instead of reproducing it.
let __quickAddDirCalls = 0;
global.openQuickAddDirBar = function () { __quickAddDirCalls += 1; };

// The app-scoped globals the blocks close over.
global.el = E;
global.state = {
  view: "threads",
  activeId: "sess-wp-m74",
  activeCouncilId: null,
  attachments: [],
  hdrMoreOpen: false,
};

// The real el.hdrMoreBtn registration (index.html) is
//   el.hdrMoreBtn.addEventListener("click", function (ev) {
//     ev.stopPropagation(); toggleHdrMoreMenu(); });
// and is pinned by a static test; the harness mirrors it here because
// toggleHdrMoreMenu/closeHdrMoreMenu are the only parts extracted verbatim.
E.hdrMoreBtn.addEventListener("click", function (ev) {
  ev.stopPropagation();
  toggleHdrMoreMenu();
});
'''

_JS_INT_HELPERS = r'''
// --- wp-m74 popover scenario helpers ---
function fireScroll() { E.threadScroll.__dispatch("scroll", {}); }

function setHiddenThread() {
  E.threadScroll.scrollHeight = 3000;
  E.threadScroll.clientHeight = 2500; // maxScroll 500 > minOverflow 160
}

// Hides the chrome from a clean baseline: re-baseline at 100, step past the
// reset grace cooldown, then scroll +85px down (the hide threshold).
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

// Escape closes the three slim popovers (and, through closeAllSlimPopovers,
// the header more menu too).
function pressEscape() { document.__dispatch("keydown", { key: "Escape" }); }

// A trigger that was never opened carries no aria-expanded attribute at all in
// the harness, so "closed" means absent or explicitly "false".
function assertAriaCollapsed(node, label) {
  const value = node.getAttribute("aria-expanded");
  assert.ok(value === null || value === "false",
    label + " must not report aria-expanded=\"true\", got " + JSON.stringify(value));
}

function assertSlimPopoversClosed() {
  assert.strictEqual(slimPopovers.telemetryOpen, false);
  assert.strictEqual(slimPopovers.attachOpen, false);
  assert.strictEqual(slimPopovers.cwdOpen, false);
  assert.ok(!E.hdrTelemetryPopover.classList.contains("open"));
  assert.ok(!E.composerAttachPopover.classList.contains("open"));
  assert.ok(!E.composerCwdPopover.classList.contains("open"));
  assertAriaCollapsed(E.hdrStatus, "#hdrStatus");
  assertAriaCollapsed(E.composerAttachBtn, "#composerAttachBtn");
  assertAriaCollapsed(E.composerCwdChip, "#composerCwdChip");
}
'''


_JS_INT_MUTUAL_EXCLUSIVITY = r'''
// --- wp-m74 INT: popover mutual exclusivity, aria state, auto-hide blocking ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline position
assertSlimPopoversClosed();
assert.strictEqual(state.hdrMoreOpen, false);

// (1) The status pill opens the telemetry popover and stops propagation.
const evTel = E.hdrStatus.__dispatch("click", {});
assert.strictEqual(evTel.__stopCount, 1, "the trigger must stop propagation");
assert.ok(E.hdrTelemetryPopover.classList.contains("open"), "the telemetry popover must open");
assert.strictEqual(E.hdrStatus.getAttribute("aria-expanded"), "true");
assert.strictEqual(slimPopovers.telemetryOpen, true);

// (2) The attach button closes telemetry and opens its own popover.
E.composerAttachBtn.__dispatch("click", {});
assert.ok(E.composerAttachPopover.classList.contains("open"));
assert.strictEqual(E.composerAttachBtn.getAttribute("aria-expanded"), "true");
assert.strictEqual(slimPopovers.attachOpen, true);
assert.strictEqual(slimPopovers.telemetryOpen, false, "mutual exclusivity: telemetry closes");
assert.ok(!E.hdrTelemetryPopover.classList.contains("open"));
assert.strictEqual(E.hdrStatus.getAttribute("aria-expanded"), "false");

// (3) The cwd chip closes attach and opens the cwd popover.
E.composerCwdChip.__dispatch("click", {});
assert.ok(E.composerCwdPopover.classList.contains("open"));
assert.strictEqual(E.composerCwdChip.getAttribute("aria-expanded"), "true");
assert.strictEqual(slimPopovers.cwdOpen, true);
assert.strictEqual(slimPopovers.attachOpen, false, "mutual exclusivity: attach closes");
assert.ok(!E.composerAttachPopover.classList.contains("open"));
assert.strictEqual(E.composerAttachBtn.getAttribute("aria-expanded"), "false");

// (4) The header more menu closes cwd and opens the menu.
E.hdrMoreBtn.__dispatch("click", {});
assert.ok(E.hdrMoreMenu.classList.contains("open"), "the more menu must open");
assert.ok(E.hdrMoreBtn.classList.contains("active"));
assert.strictEqual(E.hdrMoreBtn.getAttribute("aria-expanded"), "true");
assert.strictEqual(state.hdrMoreOpen, true);
assert.strictEqual(slimPopovers.cwdOpen, false, "mutual exclusivity: cwd closes");
assert.ok(!E.composerCwdPopover.classList.contains("open"));
assert.strictEqual(E.composerCwdChip.getAttribute("aria-expanded"), "false");

// (5) Reopening telemetry closes the more menu; a second click toggles shut.
E.hdrStatus.__dispatch("click", {});
assert.strictEqual(state.hdrMoreOpen, false, "the more menu closes when another popover opens");
assert.ok(!E.hdrMoreMenu.classList.contains("open"));
assert.ok(!E.hdrMoreBtn.classList.contains("active"));
assert.strictEqual(E.hdrMoreBtn.getAttribute("aria-expanded"), "false");
assert.ok(E.hdrTelemetryPopover.classList.contains("open"));
E.hdrStatus.__dispatch("click", {});
assert.ok(!E.hdrTelemetryPopover.classList.contains("open"), "a second click toggles the popover closed");
assert.strictEqual(E.hdrStatus.getAttribute("aria-expanded"), "false");
assert.strictEqual(slimPopovers.telemetryOpen, false);

// (6) An open popover is a never-hide guard: a >85px down scroll cannot hide.
E.composerCwdChip.__dispatch("click", {});
assert.strictEqual(slimPopovers.cwdOpen, true);
chatChromeAutoHide.reset("baseline-cwd-open");
advance(450); // past the reset grace
E.threadScroll.scrollTop = 220; // +120 >= 85
fireScroll();
assert.strictEqual(chatChromeAutoHide.isHidden(), false, "an open popover must block the auto-hide");
assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"));
assert.strictEqual(chatChromeAutoHide.getState().downAccum, 0, "the guard zeroes the accumulators");
assert.strictEqual(chatChromeAutoHide.getState().lastScrollTop, 220, "the position is still tracked");

// (7) Control: with every popover closed the very same scroll hides chrome.
pressEscape();
assertSlimPopoversClosed();
E.threadScroll.scrollTop = 100;
chatChromeAutoHide.reset("control-after-close");
advance(450);
E.threadScroll.scrollTop = 220; // +120
fireScroll();
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"),
  "auto-hide resumes once no popover is open");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "scroll-down");

console.log("INT_MUTUAL_EXCLUSIVITY_OK");
'''

_JS_INT_GUARD_REVEAL = r'''
// --- wp-m74 INT: opening a popover reveals chrome auto-hide had hidden ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();

// Every popover trigger calls chatChromeAutoHide.notifyGuard(); the
// overlayOpen guard (read through aria-expanded) then reveals hidden chrome
// at once, with the "guard" reason, even inside the cooldown.
const TRIGGERS = [
  { name: "hdrStatus", trigger: "hdrStatus", popover: "hdrTelemetryPopover", flag: "telemetryOpen" },
  { name: "composerAttachBtn", trigger: "composerAttachBtn", popover: "composerAttachPopover", flag: "attachOpen" },
  { name: "composerCwdChip", trigger: "composerCwdChip", popover: "composerCwdPopover", flag: "cwdOpen" },
  { name: "hdrMoreBtn", trigger: "hdrMoreBtn", popover: "hdrMoreMenu", flag: null },
];
for (const t of TRIGGERS) {
  makeHidden();
  E[t.trigger].__dispatch("click", {});
  assert.ok(!E.mainPane.classList.contains("chat-chrome-hidden"),
    t.name + ": opening a popover must reveal hidden chrome");
  assert.strictEqual(chatChromeAutoHide.isHidden(), false);
  assert.strictEqual(chatChromeAutoHide.getState().lastReason, "guard",
    t.name + ": the reveal is a guard reveal");
  assert.ok(E[t.popover].classList.contains("open"), t.name + ": the popover opens");
  assert.strictEqual(E.chatChromePill.getAttribute("aria-hidden"), "true",
    t.name + ": the reveal pill goes inert again");

  // Tear down so the next case starts from a hidden chrome.
  if (t.flag) {
    pressEscape();
    assert.strictEqual(slimPopovers[t.flag], false, t.name + ": Escape closes it");
  } else {
    E.hdrMoreBtn.__dispatch("click", {});
    assert.strictEqual(state.hdrMoreOpen, false, "the more menu toggles shut");
  }
  assert.ok(!E[t.popover].classList.contains("open"), t.name + ": it is closed again");
}

// The guard also fires while the chrome is already visible: it must not hide
// anything, and a guarded scroll still cannot hide it.
makeHidden();
E.hdrStatus.__dispatch("click", {}); // reveals
advance(450);
E.threadScroll.scrollTop = 300; fireScroll(); // +115 with telemetry still open
assert.strictEqual(chatChromeAutoHide.isHidden(), false,
  "the open popover keeps blocking the hide after the reveal");
pressEscape();
advance(450);
E.threadScroll.scrollTop = 100;
chatChromeAutoHide.reset("after-reveal");
advance(450);
E.threadScroll.scrollTop = 185; fireScroll();
advance(500);
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"),
  "auto-hide re-arms after the popover closed");

console.log("INT_GUARD_REVEAL_OK");
'''

_JS_INT_ESCAPE_OUTSIDE = r'''
// --- wp-m74 INT: Escape, resize and outside clicks close the popovers ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline

// All three open in turn, then Escape closes every one of them.
E.hdrStatus.__dispatch("click", {});
E.composerAttachBtn.__dispatch("click", {});
E.composerCwdChip.__dispatch("click", {});
assert.strictEqual(slimPopovers.cwdOpen, true);
pressEscape();
assertSlimPopoversClosed();

// Escape also reaches the header more menu (closeAllSlimPopovers closes it).
E.hdrMoreBtn.__dispatch("click", {});
assert.strictEqual(state.hdrMoreOpen, true);
E.hdrStatus.__dispatch("click", {}); // a slim popover is open -> Escape is armed
pressEscape();
assert.strictEqual(state.hdrMoreOpen, false, "Escape closes the more menu too");
assert.ok(!E.hdrMoreMenu.classList.contains("open"));

// Any other key leaves the popovers alone.
E.composerAttachBtn.__dispatch("click", {});
document.__dispatch("keydown", { key: "Tab" });
assert.strictEqual(slimPopovers.attachOpen, true, "only Escape closes on keydown");

// A window resize closes an open popover.
global.window.__dispatch("resize", {});
assert.strictEqual(slimPopovers.attachOpen, false);
assert.ok(!E.composerAttachPopover.classList.contains("open"));

// A click outside the wrap closes it; a click inside keeps it open.
E.composerAttachBtn.__dispatch("click", {});
assert.strictEqual(slimPopovers.attachOpen, true);
document.__dispatch("click", { target: makeEl("outside-node") });
assert.strictEqual(slimPopovers.attachOpen, false, "a click outside the wrap closes the popover");
E.composerAttachBtn.__dispatch("click", {});
document.__dispatch("click", { target: E.composerAttachPopover });
assert.strictEqual(slimPopovers.attachOpen, true, "a click inside the wrap keeps it open");
document.__dispatch("click", { target: makeEl("elsewhere") });
assert.strictEqual(slimPopovers.attachOpen, false);

// Telemetry uses its own wrap.
E.hdrStatus.__dispatch("click", {});
document.__dispatch("click", { target: E.hdrStatusWrap });
assert.strictEqual(slimPopovers.telemetryOpen, true, "a click inside the status wrap keeps it open");
document.__dispatch("click", { target: makeEl("far-away") });
assert.strictEqual(slimPopovers.telemetryOpen, false);

// The cwd chip closes telemetry and opens cwd; an outside click closes cwd.
E.composerCwdChip.__dispatch("click", {});
assert.strictEqual(slimPopovers.telemetryOpen, false);
assert.strictEqual(slimPopovers.cwdOpen, true);
document.__dispatch("click", { target: makeEl("somewhere-else") });
assert.strictEqual(slimPopovers.cwdOpen, false, "a click outside the cwd wrap closes it");

// After the teardown the auto-hide works normally again.
E.threadScroll.scrollTop = 100;
chatChromeAutoHide.reset("after-teardown");
advance(450);
E.threadScroll.scrollTop = 185; fireScroll(); // +85
advance(500);
assert.ok(E.mainPane.classList.contains("chat-chrome-hidden"),
  "auto-hide resumes once no popover is open");
assert.strictEqual(chatChromeAutoHide.getState().lastReason, "scroll-down");

console.log("INT_ESCAPE_OUTSIDE_OK");
'''


_JS_INT_ADD_DIR_FLOW = r'''
// --- wp-m74 INT: the "+ Folder" hand-off from the attach popover to cwd ---
__reducedMotion = true;
chatChromeAutoHide.init();
setHiddenThread();
advance(500);
E.threadScroll.scrollTop = 100; fireScroll(); // baseline position

// replyAddDirBtn sits inside the ATTACH popover but hands off to the cwd wrap,
// so its click must stop propagation: the document click listener would
// otherwise close the cwd popover the handler has just opened.
assert.strictEqual(E.composerCwdWrap.contains(E.replyAddDirBtn), false,
  "replyAddDirBtn lives outside the cwd wrap -- stopPropagation is what keeps cwd open");
assert.strictEqual(E.composerAttachWrap.contains(E.replyAddDirBtn), true);

E.composerAttachBtn.__dispatch("click", {});
assert.strictEqual(slimPopovers.attachOpen, true);
assert.strictEqual(__quickAddDirCalls, 0, "opening the attach popover must not open the quick-add bar");

const evHandoff = E.replyAddDirBtn.__dispatch("click", {});
assert.strictEqual(evHandoff.__stopCount, 1, "the hand-off stops propagation");
assert.strictEqual(slimPopovers.attachOpen, false, "the attach popover closes");
assert.ok(!E.composerAttachPopover.classList.contains("open"));
assert.strictEqual(E.composerAttachBtn.getAttribute("aria-expanded"), "false");
assert.strictEqual(slimPopovers.cwdOpen, true, "the cwd popover opens in its place");
assert.ok(E.composerCwdPopover.classList.contains("open"));
assert.strictEqual(E.composerCwdChip.getAttribute("aria-expanded"), "true");
assert.strictEqual(__quickAddDirCalls, 1, "openQuickAddDirBar() is called exactly once");
assert.ok(E.composerCwdPopover.classList.contains("open"),
  "the popover the hand-off opened survives the document click listener");

// The cwd chip label follows whatever the quick-add bar writes into #replyCwd.
E.replyCwd.value = "C:\\code\\wolfepack";
E.replyCwd.__dispatch("input", {});
assert.strictEqual(E.composerCwdChipLabel.textContent, "wolfepack", "the chip shows the base segment");
assert.ok(E.composerCwdChip.title.indexOf("C:\\code\\wolfepack") >= 0,
  "the chip title carries the full path");
// An empty input reads as "No folder" and the chip falls back to its hint.
E.replyCwd.value = "";
E.replyCwd.__dispatch("change", {});
assert.strictEqual(E.composerCwdChipLabel.textContent, "No folder");
assert.strictEqual(E.composerCwdChip.title, "Set working directory & allowed folders");

// Closing for real: an outside click, and the spy is not called again.
document.__dispatch("click", { target: makeEl("outside-node") });
assert.strictEqual(slimPopovers.cwdOpen, false, "an outside click closes the cwd popover");
assert.ok(!E.composerCwdPopover.classList.contains("open"));
assert.strictEqual(E.composerCwdChip.getAttribute("aria-expanded"), "false");
assert.strictEqual(__quickAddDirCalls, 1, "closing does not re-open the quick-add bar");

console.log("INT_ADD_DIR_FLOW_OK");
'''

_JS_INT_SSE_BADGE = r'''
// --- wp-m74 INT: syncComposerSseBadge hide / reveal ---
__reducedMotion = true;
chatChromeAutoHide.init();

// Connected: nothing to show, healthy tone, the default label at rest.
syncComposerSseBadge(true, "Live SSE stream");
assert.strictEqual(E.composerSseBadge.classList.contains("is-visible"), false);
assert.strictEqual(E.composerSseBadge.style.display, "none");
assert.strictEqual(E.composerSseBadge.dataset.sseTone, "healthy");
assert.strictEqual(E.streamHintText.textContent, "Live SSE stream");
assert.strictEqual(E.streamHintText.innerHTML, "", "the text path does not write innerHTML");

// Disconnected with no usable hint: visible, reconnecting tone, fallback text.
const BLANK_HINTS = ["", "   ", undefined, null, 42, {}, []];
for (const hint of BLANK_HINTS) {
  syncComposerSseBadge(false, hint);
  assert.strictEqual(E.composerSseBadge.classList.contains("is-visible"), true,
    "a dropped stream must surface the badge");
  assert.strictEqual(E.composerSseBadge.style.display, "inline-flex");
  assert.strictEqual(E.composerSseBadge.dataset.sseTone, "reconnecting");
  assert.strictEqual(E.streamHintText.textContent, "Reconnecting\u2026");
}

// The stale placeholder label is replaced whatever its case.
syncComposerSseBadge(false, "live sse stream");
assert.strictEqual(E.streamHintText.textContent, "Reconnecting\u2026");
syncComposerSseBadge(false, "  LIVE SSE STREAM  ");
assert.strictEqual(E.streamHintText.textContent, "Reconnecting\u2026");

// A real message is preserved verbatim, only trimmed.
syncComposerSseBadge(false, "  Stream dropped  ");
assert.strictEqual(E.streamHintText.textContent, "Stream dropped");
assert.ok(E.composerSseBadge.classList.contains("is-visible"));

// An htmlOverride writes innerHTML instead of textContent.
syncComposerSseBadge(false, "Syncing", "<span class=\"sse-dot\"></span> Syncing\u2026");
assert.strictEqual(E.streamHintText.innerHTML, "<span class=\"sse-dot\"></span> Syncing\u2026");
// (The harness keeps textContent and innerHTML independent, so only the
// override target is asserted here.)
assert.ok(E.composerSseBadge.classList.contains("is-visible"));
assert.strictEqual(E.composerSseBadge.style.display, "inline-flex");

// Reconnected: hidden again and the default label is restored.
syncComposerSseBadge(true, "Live SSE stream");
assert.strictEqual(E.composerSseBadge.classList.contains("is-visible"), false);
assert.strictEqual(E.composerSseBadge.style.display, "none");
assert.strictEqual(E.composerSseBadge.dataset.sseTone, "healthy");
assert.strictEqual(E.streamHintText.textContent, "Live SSE stream");

console.log("INT_SSE_BADGE_OK");
'''

_JS_INT_ACTION_MORPH = r'''
// --- wp-m74 INT: syncComposerActionMorph (Send <-> Stop <-> Queue) ---
__reducedMotion = true;
chatChromeAutoHide.init();
E.replyInput.value = "";

// Idle: a plain Send, no Stop, no morph class.
let act = syncComposerActionMorph({ isStreaming: false, canStop: false, canReply: true });
assert.strictEqual(act.mode, "send");
assert.strictEqual(E.composerActionMorph.classList.contains("is-streaming-stop"), false);
assert.strictEqual(E.composerActionMorph.dataset.actionMode, "send");
assert.strictEqual(E.composerStopBtn.style.display, "none");
assert.strictEqual(E.replySend.style.display, "inline-flex");
assert.strictEqual(E.replySend.textContent, "Send");
assert.strictEqual(E.replySend.classList.contains("queue-mode"), false);

// Streaming with a stop endpoint and an empty draft: the button morphs to Stop.
act = syncComposerActionMorph({ isStreaming: true, canStop: true, canReply: true });
assert.strictEqual(act.mode, "stop");
assert.strictEqual(act.morphToStop, true);
assert.ok(E.composerActionMorph.classList.contains("is-streaming-stop"), "the morph class is on");
assert.strictEqual(E.composerActionMorph.dataset.actionMode, "stop");
assert.strictEqual(E.composerStopBtn.style.display, "inline-flex");
assert.strictEqual(E.composerStopBtn.disabled, false);
assert.strictEqual(E.composerStopBtn.innerHTML, "&#9632; Stop");
assert.strictEqual(E.replySend.style.display, "none", "Send hides while the button morphs");

// A draft arrives: Queue and Stop side by side, morph released.
E.replyInput.value = "queue this reply";
act = syncComposerActionMorph({ isStreaming: true, canStop: true, canReply: true });
assert.strictEqual(act.mode, "queue-and-stop");
assert.strictEqual(E.composerActionMorph.classList.contains("is-streaming-stop"), false);
assert.strictEqual(E.composerActionMorph.dataset.actionMode, "queue-and-stop");
assert.strictEqual(E.composerStopBtn.style.display, "inline-flex", "Stop stays available");
assert.strictEqual(E.replySend.style.display, "inline-flex");
assert.strictEqual(E.replySend.textContent, "Queue");
assert.ok(E.replySend.classList.contains("queue-mode"));

// Whitespace-only is still no draft, so the morph comes back.
E.replyInput.value = "   \n  ";
act = syncComposerActionMorph({ isStreaming: true, canStop: true, canReply: true });
assert.strictEqual(act.mode, "stop");
assert.ok(E.composerActionMorph.classList.contains("is-streaming-stop"));
assert.strictEqual(E.replySend.style.display, "none");

// Streaming with no stop endpoint: Queue only (Send when replying is closed).
E.replyInput.value = "";
act = syncComposerActionMorph({ isStreaming: true, canStop: false, canReply: true });
assert.strictEqual(act.mode, "queue");
assert.strictEqual(E.composerStopBtn.style.display, "none");
assert.strictEqual(E.replySend.textContent, "Queue");
assert.ok(E.replySend.classList.contains("queue-mode"));
act = syncComposerActionMorph({ isStreaming: true, canStop: false, canReply: false });
assert.strictEqual(act.mode, "queue");
assert.strictEqual(E.replySend.textContent, "Send");
assert.strictEqual(E.replySend.classList.contains("queue-mode"), false);

// Stop in flight: the Stop button disables and relabels, then restores.
act = syncComposerActionMorph({ isStreaming: true, canStop: true, canReply: true, stopInFlight: true });
assert.strictEqual(E.composerStopBtn.disabled, true);
assert.strictEqual(E.composerStopBtn.innerHTML, "Stopping...");
act = syncComposerActionMorph({ isStreaming: true, canStop: true, canReply: true });
assert.strictEqual(E.composerStopBtn.disabled, false);
assert.strictEqual(E.composerStopBtn.innerHTML, "&#9632; Stop");

// Bridge mode overrides every streaming state and never morphs.
act = syncComposerActionMorph({
  bridgeActive: true, bridgeMode: "dispatch", isStreaming: true, canStop: true,
});
assert.strictEqual(act.mode, "bridge");
assert.strictEqual(E.replySend.textContent, "Dispatch");
assert.strictEqual(E.replySend.classList.contains("queue-mode"), false);
assert.strictEqual(E.composerActionMorph.classList.contains("is-streaming-stop"), false);
assert.strictEqual(E.composerStopBtn.style.display, "inline-flex", "Stop is still offered while bridging");
act = syncComposerActionMorph({ bridgeActive: true });
assert.strictEqual(E.replySend.textContent, "Send Memo");
assert.strictEqual(E.composerStopBtn.style.display, "none");

console.log("INT_ACTION_MORPH_OK");
'''


# ---------------------------------------------------------------------------
# Shared plumbing for the Node-backed groups
# ---------------------------------------------------------------------------


def _decl_block_after(source: str, needle: str) -> str:
    """The declaration body of the first ``{...}`` block at/after ``needle``."""
    start = source.index(needle)
    brace = source.index("{", start)
    depth = 0
    for i in range(brace, len(source)):
        ch = source[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1:i]
    raise AssertionError("unbalanced block after %r" % needle[:48])


class _NodeSuite(unittest.TestCase):
    """Node availability + the throwaway-runner recipe used by every group."""

    def _node(self) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def _run_js(self, prefix, js_block, ok_marker: str, runner_name: str) -> None:
        """Run ``prefix + js_block`` in Node inside a throwaway directory."""
        node = self._node()
        harness = "\n".join(tuple(prefix) + (js_block,))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode,
            0,
            "%s failed:\nstdout:\n%s\nstderr:\n%s" % (runner_name, proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout, "%s did not reach its end marker" % runner_name)


class _SourceSuite(unittest.TestCase):
    """The wp-m74 blocks and the wp-obl blocks they integrate with."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.body = _body_slice(cls.html)
        cls.header = _header_slice(cls.html)
        cls.css = _extract_block(cls.html, _MARKER_CSS, _MARKER_CSS_END)
        cls.helpers = _extract_block(cls.html, _MARKER_HELPERS, _MARKER_HELPERS_END)
        cls.popovers = _extract_block(cls.html, _MARKER_POPOVERS, _MARKER_POPOVERS_END)
        cls.sm = _extract_block(cls.html, _MARKER_SM, _MARKER_SM_END)
        cls.ctl = _extract_block(cls.html, _MARKER_CTL, _MARKER_CTL_END)


# ---------------------------------------------------------------------------
# Group 1: static invariants
# ---------------------------------------------------------------------------


class TestUxSlimChromeStaticInvariants(_SourceSuite):
    """Markup, marker and wiring invariants that need no browser."""

    # -- file hygiene -------------------------------------------------------

    def test_index_html_has_no_bom_and_uses_lf(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings only")

    def test_this_test_file_has_no_bom_and_uses_lf(self):
        raw = pathlib.Path(__file__).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "this test file must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "this test file must use LF line endings only")

    def test_wp_m74_markers_appear_exactly_once(self):
        for marker in (
            _MARKER_CSS, _MARKER_CSS_END, _MARKER_HELPERS, _MARKER_HELPERS_END,
            _MARKER_POPOVERS, _MARKER_POPOVERS_END,
        ):
            with self.subTest(marker=marker):
                self.assertEqual(self.html.count(marker), 1, "marker must be unique: %r" % marker)
        self.assertLess(self.html.index(_MARKER_CSS), self.html.index(_MARKER_CSS_END))
        self.assertLess(self.html.index(_MARKER_HELPERS), self.html.index(_MARKER_HELPERS_END))
        self.assertLess(self.html.index(_MARKER_POPOVERS), self.html.index(_MARKER_POPOVERS_END))

    def test_preserved_wp_obl_markers_appear_exactly_once(self):
        for marker in (_MARKER_SM, _MARKER_SM_END, _MARKER_CTL, _MARKER_CTL_END):
            with self.subTest(marker=marker):
                self.assertEqual(self.html.count(marker), 1, "marker must be unique: %r" % marker)

    # -- the helper block stays pure ---------------------------------------

    def test_pure_helper_block_is_dom_free(self):
        for forbidden in ("document.", "window.", "localStorage", "matchMedia",
                          "getElementById", "addEventListener", "querySelector"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.helpers,
                                 "the pure helper block must not touch the DOM: %r" % forbidden)

    def test_pure_helper_block_defines_every_helper(self):
        for name in (
            "formatExactTokenCount", "computeContextBandThresholds",
            "classifyContextPillState", "shouldShowInlinePrPill",
            "classifyCockpitStripState", "classifySseBadgeState",
            "computeComposerActionState", "formatCwdChipLabel",
            "normalizeSidebarTier",
        ):
            with self.subTest(helper=name):
                self.assertRegex(self.helpers, r"function %s\(" % re.escape(name))
        self.assertIn("CTX_BAND_BASE_COMPACT_PCT = 65", self.helpers)
        self.assertIn("CTX_BAND_BASE_YELLOW_PCT = 40", self.helpers)
        self.assertIn("CTX_BAND_BASE_RED_PCT = 55", self.helpers)

    # -- preserved DOM ids ---------------------------------------------------

    def test_preserved_header_ids(self):
        for element_id in HEADER_IDS:
            with self.subTest(id=element_id):
                self.assertIn('id="%s"' % element_id, self.html,
                              "header id must survive the redesign: %s" % element_id)

    def test_preserved_cockpit_ids(self):
        for element_id in COCKPIT_IDS:
            with self.subTest(id=element_id):
                self.assertIn('id="%s"' % element_id, self.html,
                              "cockpit id must survive the redesign: %s" % element_id)

    def test_preserved_composer_ids(self):
        for element_id in COMPOSER_IDS:
            with self.subTest(id=element_id):
                self.assertIn('id="%s"' % element_id, self.html,
                              "composer id must survive the redesign: %s" % element_id)

    # -- header composition --------------------------------------------------

    def test_telemetry_popover_is_housed_in_the_header(self):
        popover = _element_slice(self.html, "hdrTelemetryPopover")
        self.assertIn(popover, self.header,
                      "the telemetry popover must live inside <header id=\"threadHeader\">")

    def test_telemetry_popover_houses_nine_chips(self):
        popover = _element_slice(self.html, "hdrTelemetryPopover")
        for chip_id in TELEMETRY_CHIP_IDS:
            with self.subTest(chip=chip_id):
                self.assertEqual(popover.count('id="%s"' % chip_id), 1,
                                 "chip %s must appear exactly once in the popover" % chip_id)
        positions = [popover.index('id="%s"' % chip_id) for chip_id in TELEMETRY_CHIP_IDS]
        self.assertEqual(positions, sorted(positions),
                         "the chips must stay in markup order: %s" % " > ".join(TELEMETRY_CHIP_IDS))

    def test_tok_rate_chip_sits_immediately_after_tokens_chip(self):
        popover = _element_slice(self.html, "hdrTelemetryPopover")
        tokens_el = _element_slice(popover, "hdrTokens")
        tokens_end = popover.index(tokens_el) + len(tokens_el)
        rate_start = popover.rfind("<", 0, popover.index('id="hdrTokRate"'))
        gap = popover[tokens_end:rate_start]
        self.assertNotIn("<", gap,
                         "no element may sit between #hdrTokens and #hdrTokRate, got %r" % gap)
        self.assertEqual(gap.strip(), "", "the two chips must be adjacent siblings")

    def test_more_menu_is_housed_once_in_the_header_with_six_actions(self):
        menu = _element_slice(self.html, "hdrMoreMenu")
        self.assertIn(menu, self.header, "the more menu must live inside the header")
        self.assertEqual(self.header.count('id="hdrMoreMenu"'), 1)
        for item_id in MORE_MENU_ITEM_IDS:
            with self.subTest(item=item_id):
                self.assertIn('id="%s"' % item_id, menu,
                              "more-menu action %s must be housed in the menu" % item_id)
                self.assertEqual(menu.count('id="%s"' % item_id), 1)

    def test_hdr_more_btn_registration_stops_propagation(self):
        self.assertRegex(
            self.html,
            r'el\.hdrMoreBtn\.addEventListener\("click",\s*function \(ev\) \{\s*'
            r'ev\.stopPropagation\(\);\s*toggleHdrMoreMenu\(\);',
        )

    # -- composer composition ------------------------------------------------

    def test_static_composer_hint_is_gone_from_the_body(self):
        self.assertNotRegex(self.body, r'<div class="composer-hint"')
        self.assertNotRegex(self.body, r'class="[^"]*\bcomposer-hint\b',
                            "the static hint row must not be rendered anywhere in the body")
        self.assertIn(".composer-hint {", self.html,
                      "the CSS rule may stay; only the markup is removed")

    def test_composer_status_is_screen_reader_only(self):
        tag = re.search(r'<[^>]*id="composerStatus"[^>]*>', self.html)
        self.assertIsNotNone(tag, "#composerStatus must exist")
        self.assertRegex(tag.group(0), r'class="[^"]*\bsr-only\b')
        self.assertIn("aria-live", tag.group(0))
        self.assertRegex(self.html, r'\.sr-only\s*\{')

    def test_sse_badge_starts_hidden_and_houses_the_stream_hint(self):
        badge = _element_slice(self.html, "composerSseBadge")
        opening = re.match(r"<[^>]*>", badge).group(0)
        self.assertRegex(opening, r'style="display:\s*none"',
                         "the SSE badge must start hidden")
        self.assertIn('id="streamHintText"', badge)
        self.assertLess(badge.index('id="composerSseBadge"'), badge.index('id="streamHintText"'))

    def test_attach_popover_houses_image_and_add_folder(self):
        popover = _element_slice(self.html, "composerAttachPopover")
        for child_id in ("attachImgBtn", "replyAddDirBtn"):
            with self.subTest(child=child_id):
                self.assertIn('id="%s"' % child_id, popover)

    def test_cwd_popover_houses_cwd_input_and_quick_add_bar(self):
        popover = _element_slice(self.html, "composerCwdPopover")
        for child_id in ("replyCwd", "quickAddDirBar"):
            with self.subTest(child=child_id):
                self.assertIn('id="%s"' % child_id, popover)

    def test_cockpit_strip_starts_collapsed(self):
        strip = _element_slice(self.html, "cockpitHealthStrip")
        opening = re.match(r"<[^>]*>", strip).group(0)
        self.assertRegex(opening, r'class="[^"]*\bcockpit-strip\b[^"]*"',
                         "the strip keeps its base class")
        self.assertRegex(opening, r'class="[^"]*\bis-collapsed\b',
                         "the cockpit strip must start collapsed")

    # -- wiring --------------------------------------------------------------

    def test_reply_add_dir_btn_hand_off_wiring(self):
        self.assertRegex(
            self.popovers,
            r'el\.replyAddDirBtn\.addEventListener\("click",\s*function \(ev\) \{\s*'
            r'ev\.stopPropagation\(\);\s*closeAttachPopover\(\);\s*openCwdPopover\(\);\s*'
            r'if \(typeof openQuickAddDirBar === "function"\) openQuickAddDirBar\(\);',
        )

    def test_popover_triggers_stop_propagation_and_toggle(self):
        for trigger, toggler in (
            ("hdrStatus", "toggleTelemetryPopover"),
            ("composerAttachBtn", "toggleAttachPopover"),
            ("composerCwdChip", "toggleCwdPopover"),
        ):
            with self.subTest(trigger=trigger):
                self.assertRegex(
                    self.popovers,
                    r'el\.%s\.addEventListener\("click",\s*function \(ev\) \{\s*'
                    r'ev\.stopPropagation\(\);\s*%s\(\);' % (re.escape(trigger), re.escape(toggler)),
                )

    def test_popover_triggers_notify_the_auto_hide_guard(self):
        self.assertRegex(self.popovers, r"chatChromeAutoHide\.notifyGuard")
        self.assertGreaterEqual(
            self.popovers.count("chatChromeAutoHide.notifyGuard"), 3,
            "every popover open path must hand the guard a nudge",
        )

    def test_more_menu_items_close_the_menu(self):
        self.assertRegex(
            self.popovers,
            r"for \(const menuItem of \[el\.hdrCompactBtn, el\.hdrUndoBtn, el\.hdrPinBtn, "
            r"el\.hdrArchiveBtn, el\.hdrHandoffBtn\]\)",
        )
        self.assertIn("closeHdrMoreMenu()", self.popovers)

    def test_reply_cwd_input_keeps_the_chip_in_sync(self):
        self.assertRegex(
            self.popovers,
            r'el\.replyCwd\.addEventListener\("input",\s*function \(\)\s*\{\s*'
            r'syncCwdChipUi\(el\.replyCwd\.value\);\s*\}\)',
        )
        self.assertRegex(self.popovers, r'el\.replyCwd\.addEventListener\("change"')

    def test_attach_image_button_closes_the_popover(self):
        self.assertRegex(
            self.popovers,
            r'el\.attachImgBtn\.addEventListener\("click",\s*function \(\)\s*\{\s*'
            r'closeAttachPopover\(\);',
        )


# ---------------------------------------------------------------------------
# Group 2: tonal CSS invariants
# ---------------------------------------------------------------------------

_TIER_BG_RE = re.compile(
    r"--tier-([a-z]+)-bg:\s*rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)"
)
_TIER_GUIDE_RE = re.compile(
    r"--tier-([a-z]+)-guide:\s*rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)"
)
_DARK_TOKENS = {
    "--zone-rail": "#100d0b",
    "--zone-controls": "#211c18",
    "--zone-list": "#191512",
    "--zone-canvas": "#14110f",
}
_LIGHT_TOKENS = {
    "--zone-rail": "#eae3d9",
    "--zone-controls": "#f9f6f1",
    "--zone-list": "#f2ece3",
    "--zone-canvas": "#fcfaf7",
}
TIERS = ("alpha", "beta", "pup", "reviewer")


def _hex_luminance(hex_value: str) -> float:
    """Perceived brightness of ``#rrggbb`` (0-255), enough to check stepping."""
    r, g, b = (int(hex_value[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


class TestUxSlimChromeTonalCssInvariants(_SourceSuite):
    """The tonal token block, the whisper tier band and the layout rules."""

    # -- 3-zone warm stepping ------------------------------------------------

    def test_dark_zone_tokens_are_pinned(self):
        dark = _decl_block_after(self.css, ":root {")
        for token, value in _DARK_TOKENS.items():
            with self.subTest(token=token):
                self.assertRegex(dark, r"%s:\s*%s;" % (re.escape(token), re.escape(value)))

    def test_light_zone_tokens_are_pinned(self):
        light = _decl_block_after(
            self.css,
            ':root[data-theme="light"],\nbody.theme-light,\nbody.light {',
        )
        for token, value in _LIGHT_TOKENS.items():
            with self.subTest(token=token):
                self.assertRegex(light, r"%s:\s*%s;" % (re.escape(token), re.escape(value)))

    def test_dark_zones_are_warm_and_stepped(self):
        dark = _decl_block_after(self.css, ":root {")
        values = {}
        for token in _DARK_TOKENS:
            match = re.search(r"%s:\s*(#[0-9a-fA-F]{6});" % re.escape(token), dark)
            self.assertIsNotNone(match, token)
            values[token] = match.group(1)
        for token, value in values.items():
            with self.subTest(token=token):
                r, g, b = (int(value[i:i + 2], 16) for i in (1, 3, 5))
                self.assertGreater(r, g, "%s must be warm (red-dominant)" % token)
                self.assertGreater(g, b, "%s must be warm (blue-lightest)" % token)
        self.assertEqual(len(set(values.values())), 4, "the four zones must be distinct")
        luminance = {t: _hex_luminance(v) for t, v in values.items()}
        self.assertEqual(min(luminance, key=luminance.get), "--zone-rail",
                         "the rail is the darkest zone")
        self.assertEqual(max(luminance, key=luminance.get), "--zone-controls",
                         "the controls strip is the brightest zone")

    def test_light_zones_are_warm_and_stepped(self):
        light = _decl_block_after(
            self.css,
            ':root[data-theme="light"],\nbody.theme-light,\nbody.light {',
        )
        values = {}
        for token in _LIGHT_TOKENS:
            match = re.search(r"%s:\s*(#[0-9a-fA-F]{6});" % re.escape(token), light)
            self.assertIsNotNone(match, token)
            values[token] = match.group(1)
        for token, value in values.items():
            with self.subTest(token=token):
                r, g, b = (int(value[i:i + 2], 16) for i in (1, 3, 5))
                self.assertGreater(r, g, "%s must be warm (red-dominant)" % token)
                self.assertGreater(g, b, "%s must be warm (blue-lightest)" % token)
        self.assertEqual(len(set(values.values())), 4, "the four zones must be distinct")
        luminance = {t: _hex_luminance(v) for t, v in values.items()}
        self.assertEqual(min(luminance, key=luminance.get), "--zone-rail",
                         "the rail is the darkest zone in light mode too")
        self.assertEqual(max(luminance, key=luminance.get), "--zone-canvas",
                         "the canvas is the brightest zone in light mode")

    def test_zone_tokens_drive_the_three_surfaces(self):
        for token in ("--zone-rail", "--zone-controls", "--zone-list", "--zone-canvas"):
            with self.subTest(token=token):
                self.assertRegex(self.css, r"var\(%s\)" % re.escape(token))
        self.assertRegex(self.css, r"\.project-rail \{\s*background: var\(--zone-rail\);")
        self.assertRegex(self.css, r"\.session-list \{\s*background: var\(--zone-list\);")

    # -- whisper tier tinting ------------------------------------------------

    def test_dark_whisper_alphas_stay_in_the_4_to_6_percent_band(self):
        dark = _decl_block_after(self.css, ":root {")
        found = _TIER_BG_RE.findall(dark)
        self.assertEqual(sorted(t for t, _, _, _, _ in found), sorted(TIERS),
                         "all four tiers must be tinted in dark mode")
        for tier, _r, _g, _b, alpha in found:
            with self.subTest(tier=tier):
                value = float(alpha)
                self.assertGreaterEqual(value, 0.04, "%s tint is below 4%%" % tier)
                self.assertLessEqual(value, 0.06, "%s tint is above 6%%" % tier)

    def test_light_whisper_alphas_stay_in_the_4_to_6_percent_band(self):
        light = _decl_block_after(
            self.css,
            ':root[data-theme="light"],\nbody.theme-light,\nbody.light {',
        )
        found = _TIER_BG_RE.findall(light)
        self.assertEqual(sorted(t for t, _, _, _, _ in found), sorted(TIERS),
                         "all four tiers must be tinted in light mode")
        for tier, _r, _g, _b, alpha in found:
            with self.subTest(tier=tier):
                value = float(alpha)
                self.assertGreaterEqual(value, 0.04, "%s tint is below 4%%" % tier)
                self.assertLessEqual(value, 0.06, "%s tint is above 6%%" % tier)

    def test_tier_guides_are_stronger_than_their_tints(self):
        for label, needle in (
            ("dark", ":root {"),
            ("light", ':root[data-theme="light"],\nbody.theme-light,\nbody.light {'),
        ):
            block = _decl_block_after(self.css, needle)
            bgs = {t: float(a) for t, _r, _g, _b, a in _TIER_BG_RE.findall(block)}
            guides = _TIER_GUIDE_RE.findall(block)
            self.assertEqual(sorted(t for t, _, _, _, _ in guides), sorted(TIERS), label)
            for tier, _r, _g, _b, alpha in guides:
                with self.subTest(theme=label, tier=tier):
                    value = float(alpha)
                    self.assertGreater(value, bgs[tier],
                                       "%s guide must read stronger than the %s tint" % (tier, tier))
                    self.assertGreaterEqual(value, 0.25, "%s guide is invisible" % tier)
                    self.assertLessEqual(value, 0.40, "%s guide is too loud" % tier)

    def test_session_items_use_the_tier_tokens(self):
        for tier in TIERS:
            with self.subTest(tier=tier):
                rule = re.search(r"\.session-item\.tier-%s \{([^}]*)\}" % re.escape(tier), self.css)
                self.assertIsNotNone(rule, ".session-item.tier-%s rule missing" % tier)
                self.assertIn("background: var(--tier-%s-bg);" % tier, rule.group(1))
                self.assertIn("box-shadow: inset 2px 0 0 var(--tier-%s-guide);" % tier,
                              rule.group(1))

    def test_tree_children_draw_the_vertical_guides(self):
        for tier in TIERS:
            with self.subTest(tier=tier):
                self.assertIn(
                    ".tree-children.tier-guide-%s { border-left-color: var(--tier-%s-guide); }"
                    % (tier, tier),
                    self.css,
                )

    # -- layout rules --------------------------------------------------------

    def test_header_is_slim(self):
        self.assertRegex(self.css, r"\.header \{\s*min-height: 48px;")

    def test_cockpit_strip_collapses_to_a_thin_bar(self):
        rule = re.search(r"\.cockpit-strip\.is-collapsed \{([^}]*)\}", self.css)
        self.assertIsNotNone(rule, ".cockpit-strip.is-collapsed rule missing")
        self.assertIn("padding: 3px 18px;", rule.group(1))
        self.assertIn("min-height: 28px;", rule.group(1))

    def test_composer_inner_is_capped_at_820px(self):
        rule = re.search(r"\.composer-inner \{([^}]*)\}", self.css)
        self.assertIsNotNone(rule, ".composer-inner rule missing")
        self.assertIn("max-width: 820px;", rule.group(1))

    def test_composer_box_stacks_its_rows(self):
        rule = re.search(r"\.composer-box \{([^}]*)\}", self.css)
        self.assertIsNotNone(rule, ".composer-box rule missing")
        self.assertIn("display: flex;", rule.group(1))
        self.assertIn("flex-direction: column;", rule.group(1))

    def test_composer_popovers_open_upward(self):
        rule = re.search(
            r"\.composer-attach-popover,\s*\.composer-cwd-popover \{([^}]*)\}", self.css
        )
        self.assertIsNotNone(rule, "the shared popover rule is missing")
        self.assertIn("position: absolute;", rule.group(1))
        self.assertIn("bottom: calc(100% + 8px);", rule.group(1))

    def test_sse_badge_is_hidden_until_visible(self):
        base = re.search(r"\.composer-sse-badge \{([^}]*)\}", self.css)
        self.assertIsNotNone(base, ".composer-sse-badge rule missing")
        self.assertIn("display: none;", base.group(1))
        shown = re.search(r"\.composer-sse-badge\.is-visible \{([^}]*)\}", self.css)
        self.assertIsNotNone(shown, ".composer-sse-badge.is-visible rule missing")
        self.assertIn("display: inline-flex;", shown.group(1))

    def test_reduced_motion_is_honoured(self):
        self.assertIn("@media (prefers-reduced-motion: reduce) {", self.css)
        tail = self.css[self.css.index("@media (prefers-reduced-motion: reduce) {"):]
        self.assertIn("transition-duration: 0.01ms !important;", tail)

    # -- light theme parity --------------------------------------------------

    def test_light_theme_parity_covers_all_three_prefixes(self):
        for selector in LIGHT_PARITY_SELECTORS:
            for prefix in LIGHT_PREFIXES:
                with self.subTest(selector=selector, prefix=prefix.strip()):
                    pattern = re.escape(prefix.strip()) + r" " + re.escape(selector) + r"(?![\w-])"
                    self.assertRegex(self.css, pattern,
                                     "light parity missing for %s under %s"
                                     % (selector, prefix.strip()))

    def test_light_theme_parity_rules_live_in_the_wp_m74_block(self):
        # Every parity rule must be part of this feature's block, not a stray
        # rule elsewhere in the sheet.
        start = self.css.index(':root[data-theme="light"],')
        parity_region = self.css[start:]
        for selector in LIGHT_PARITY_SELECTORS:
            with self.subTest(selector=selector):
                self.assertRegex(parity_region, re.escape(selector) + r"(?![\w-])")


# ---------------------------------------------------------------------------
# Group 3: pure helpers, executed verbatim in Node
# ---------------------------------------------------------------------------


class TestUxSlimChromePureHelpersNodeExecution(_SourceSuite, _NodeSuite):
    """Each pure helper runs exactly as written in index.html."""

    @classmethod
    def setUpClass(cls):
        _SourceSuite.setUpClass.__func__(cls)
        cls.prefix = (_JS_ASSERT_PRELUDE, cls.helpers)

    def test_classify_context_pill_state(self):
        self._run_js(self.prefix, _JS_CTX_PCT, "HELPERS_CTX_PCT_OK", "wp_m74_ctx_pct.js")

    def test_should_show_inline_pr_pill(self):
        self._run_js(self.prefix, _JS_PR_PILL, "HELPERS_PR_PILL_OK", "wp_m74_pr_pill.js")

    def test_classify_cockpit_strip_state(self):
        self._run_js(self.prefix, _JS_COCKPIT_STATE, "HELPERS_COCKPIT_STATE_OK",
                     "wp_m74_cockpit_state.js")

    def test_classify_sse_badge_state(self):
        self._run_js(self.prefix, _JS_SSE_BADGE, "HELPERS_SSE_BADGE_OK", "wp_m74_sse_badge.js")

    def test_compute_composer_action_state(self):
        self._run_js(self.prefix, _JS_COMPOSER_ACTION, "HELPERS_COMPOSER_ACTION_OK",
                     "wp_m74_composer_action.js")

    def test_format_cwd_chip_label(self):
        self._run_js(self.prefix, _JS_CWD_CHIP, "HELPERS_CWD_CHIP_OK", "wp_m74_cwd_chip.js")

    def test_normalize_sidebar_tier(self):
        self._run_js(self.prefix, _JS_SIDEBAR_TIER, "HELPERS_SIDEBAR_TIER_OK",
                     "wp_m74_sidebar_tier.js")


# ---------------------------------------------------------------------------
# Group 4: popover / auto-hide integration, executed verbatim in Node
# ---------------------------------------------------------------------------


class TestUxSlimChromeAutoHidePopoverIntegrationNode(_SourceSuite, _NodeSuite):
    """The wp-m74 wiring against the extended wp-obl controller, in Node."""

    @classmethod
    def setUpClass(cls):
        _SourceSuite.setUpClass.__func__(cls)
        close_more = _extract_function(cls.html, "closeHdrMoreMenu")
        toggle_more = _extract_function(cls.html, "toggleHdrMoreMenu")
        # Guard against a silent drift in the brace-matched extraction.
        assert "function closeHdrMoreMenu(" in close_more
        assert "function toggleHdrMoreMenu(" in toggle_more
        assert "notifyGuard" in toggle_more
        assert "hdrMoreOpen" in close_more
        cls.prefix = (
            _JS_INT_HARNESS,
            _JS_INT_HELPERS,
            cls.sm,
            cls.ctl,
            cls.helpers,
            cls.popovers,
            close_more,
            toggle_more,
        )

    def test_popovers_are_mutually_exclusive_and_block_auto_hide(self):
        self._run_js(self.prefix, _JS_INT_MUTUAL_EXCLUSIVITY, "INT_MUTUAL_EXCLUSIVITY_OK",
                     "wp_m74_int_exclusive.js")

    def test_opening_a_popover_reveals_hidden_chrome(self):
        self._run_js(self.prefix, _JS_INT_GUARD_REVEAL, "INT_GUARD_REVEAL_OK",
                     "wp_m74_int_guard.js")

    def test_escape_resize_and_outside_clicks_close_the_popovers(self):
        self._run_js(self.prefix, _JS_INT_ESCAPE_OUTSIDE, "INT_ESCAPE_OUTSIDE_OK",
                     "wp_m74_int_escape.js")

    def test_add_folder_hands_off_to_the_cwd_popover(self):
        self._run_js(self.prefix, _JS_INT_ADD_DIR_FLOW, "INT_ADD_DIR_FLOW_OK",
                     "wp_m74_int_add_dir.js")

    def test_sse_badge_sync(self):
        self._run_js(self.prefix, _JS_INT_SSE_BADGE, "INT_SSE_BADGE_OK", "wp_m74_int_sse.js")

    def test_composer_action_morph(self):
        self._run_js(self.prefix, _JS_INT_ACTION_MORPH, "INT_ACTION_MORPH_OK",
                     "wp_m74_int_morph.js")


# ---------------------------------------------------------------------------
# Group 5: syntax check over the inline scripts
# ---------------------------------------------------------------------------


class TestUxSlimChromeNodeCheck(_SourceSuite, _NodeSuite):
    """``node --check`` over every inline script body."""

    def _node_check(self, js: str, runner_name: str) -> None:
        node = self._node()
        self.assertTrue(js.strip(), "nothing to check")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
        self.assertEqual(
            proc.returncode, 0,
            "node --check failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )

    def test_every_inline_script_parses(self):
        self._node_check(_extract_inline_js(self.html), "wp_m74_inline_check.js")

    def test_wp_m74_blocks_parse_together(self):
        js = "\n;\n".join((self.sm, self.ctl, self.helpers, self.popovers))
        self._node_check(js, "wp_m74_blocks_check.js")


if __name__ == "__main__":
    unittest.main()
