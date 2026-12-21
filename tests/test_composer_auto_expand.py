#!/usr/bin/env python3
"""Hermetic unit + Playwright (Dark & Light) tests for Bead wp-e3l.11.

Covers:
1. Static invariants & ``node --check`` across all inline ``<script>`` blocks:
   - marker pairs exist uniquely and in order (CSS, Helpers, Controller);
   - pure helpers block contains zero DOM/browser globals;
   - CSS block covers flex anchoring, capped scrolling, overscroll containment,
     reduced motion, mobile breakpoint, and all 3 light-theme selectors.
2. Pure helpers unit tests in Node (no DOM/browser):
   - ``computeComposerMaxHeight(viewportHeight, viewportWidth)`` across desktop,
     iPad, mobile portrait, mobile short landscape, and invalid/zero inputs;
   - ``computeComposerLayoutState(params)`` for empty, single-line, multi-line,
     overflowing/clamped, hidden ``scrollHeight: 0``, and pure newline drafts.
3. Simulated DOM controller tests in Node:
   - ``createComposerAutoExpandController`` initial attach, multi-line growth,
     max-height clamping + ``scrollTop`` preservation, ``reset({ clearValue })``,
     ``ResizeObserver`` width-only re-sync (no height loop), and window resize.
4. Hermetic Playwright Chromium E2E tests (Dark & Light themes across Desktop,
   iPad, and Mobile viewports):
   - initial compact 1-line state;
   - upward multi-line growth via Shift+Enter and wrapped long paragraph with
     anchored bottom, stable ``.header``, zero overlap, stable control widths,
     and stable ``#threadScroll.scrollTop``;
   - max-height clamping, internal scrolling, and ``scrollTop`` preservation
     while typing further down;
   - instant compact reset on clear, submit (stubbed reply), queue (running
     session), and thread switch;
   - WCAG AA contrast (>= 4.5:1) for ``#replyInput`` text vs ``.composer-box``;
   - zero ``pageerror`` and zero unexpected ``console.error``.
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

_MARKER_CSS = "/* --- Auto-Expand Chat Composer (wp-e3l.11) --- */"
_MARKER_CSS_END = "/* --- End Auto-Expand Chat Composer (wp-e3l.11) --- */"
_MARKER_HELPERS = "// --- Auto-Expand Chat Composer Helpers (wp-e3l.11) ---"
_MARKER_HELPERS_END = "// --- End Auto-Expand Chat Composer Helpers (wp-e3l.11) ---"
_MARKER_CTL = "// --- Auto-Expand Chat Composer Controller (wp-e3l.11) ---"
_MARKER_CTL_END = "// --- End Auto-Expand Chat Composer Controller (wp-e3l.11) ---"


def _extract_block(html: str, start_marker: str, end_marker: str) -> str:
    assert html.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert html.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


def _run_node(script_text: str, filename: str = "test_wp_e3l_11.js") -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wp-e3l-11-node-") as td:
        script_path = pathlib.Path(td) / filename
        script_path.write_text(script_text, encoding="utf-8", newline="\n")
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )


# ---------------------------------------------------------------------------
# Group 1: Static Invariants & JS Syntax Check
# ---------------------------------------------------------------------------


class TestComposerAutoExpandStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.css_src = _extract_block(cls.html, _MARKER_CSS, _MARKER_CSS_END)
        cls.helpers_src = _extract_block(cls.html, _MARKER_HELPERS, _MARKER_HELPERS_END)
        cls.ctl_src = _extract_block(cls.html, _MARKER_CTL, _MARKER_CTL_END)

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available on PATH")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        with tempfile.TemporaryDirectory(prefix="wp-e3l-11-check-") as td:
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                p = pathlib.Path(td) / f"inline_{idx}.js"
                p.write_text(body, encoding="utf-8", newline="\n")
                res = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, f"inline script #{idx} failed node --check:\n{res.stderr}")

    def test_markers_unique_ordered_and_helpers_pure(self):
        html = self.html
        positions = [
            html.index(_MARKER_CSS),
            html.index(_MARKER_CSS_END),
            html.index(_MARKER_HELPERS),
            html.index(_MARKER_HELPERS_END),
            html.index(_MARKER_CTL),
            html.index(_MARKER_CTL_END),
        ]
        self.assertEqual(positions, sorted(positions), "marker pairs must appear in strict order")
        for forbidden in ("document.", "window.", "localStorage", "matchMedia"):
            self.assertNotIn(forbidden, self.helpers_src, f"helpers block must stay DOM-free (found {forbidden!r})")

    def test_css_invariants_and_light_theme_parity(self):
        for token in (
            "flex: 0 0 auto",
            "flex-shrink: 0",
            "overflow-y: hidden",
            ".is-capped",
            "overscroll-behavior-y: contain",
            "@media (prefers-reduced-motion: reduce)",
            "@media (max-width: 640px)",
            ':root[data-theme="light"]',
            "body.theme-light",
            "body.light",
        ):
            self.assertIn(token, self.css_src, f"missing required CSS invariant: {token!r}")


# ---------------------------------------------------------------------------
# Group 2: Pure Helpers Unit Tests in Node
# ---------------------------------------------------------------------------


_JS_HELPERS_TESTS = r"""
const assert = require("assert");

// computeComposerMaxHeight(viewportHeight, viewportWidth)
assert.strictEqual(computeComposerMaxHeight(900, 1440), 260, "Desktop 1440x900 -> 260");
assert.strictEqual(computeComposerMaxHeight(720, 1280), 259, "Desktop 1280x720 -> 259");
assert.strictEqual(computeComposerMaxHeight(1024, 768), 260, "iPad portrait 768x1024 -> 260");
assert.strictEqual(computeComposerMaxHeight(768, 1024), 260, "iPad landscape 1024x768 -> 260");
assert.strictEqual(computeComposerMaxHeight(844, 390), 200, "Mobile portrait 390x844 -> 200");
assert.strictEqual(computeComposerMaxHeight(375, 667), 120, "Mobile short landscape 667x375 -> 120");

// Invalid / zero / non-finite fallbacks stay within [140, 260]
for (const [vh, vw] of [[0, 0], [-100, -50], [NaN, NaN], [null, undefined], [Infinity, Infinity]]) {
  const h = computeComposerMaxHeight(vh, vw);
  assert.ok(Number.isFinite(h) && h >= 140 && h <= 260, `invalid (${vh}, ${vw}) -> ${h} not in [140, 260]`);
}

// computeComposerLayoutState(params)
// Empty string resets to minHeight (24)
assert.deepStrictEqual(
  computeComposerLayoutState({ value: "", scrollHeight: 112, minHeight: 24, maxHeight: 260, prevHeight: 112 }),
  { height: 24, maxHeight: 260, overflowY: "hidden", clamped: false, expanded: false, changed: true }
);

// Single-line text
assert.deepStrictEqual(
  computeComposerLayoutState({ value: "hello", scrollHeight: 24, minHeight: 24, maxHeight: 260, prevHeight: 24 }),
  { height: 24, maxHeight: 260, overflowY: "hidden", clamped: false, expanded: false, changed: false }
);

// Multi-line text
assert.deepStrictEqual(
  computeComposerLayoutState({ value: "line1\nline2\nline3", scrollHeight: 112, minHeight: 24, maxHeight: 260, prevHeight: 24 }),
  { height: 112, maxHeight: 260, overflowY: "hidden", clamped: false, expanded: true, changed: true }
);

// Overflowing text clamps and enables vertical scroll
assert.deepStrictEqual(
  computeComposerLayoutState({ value: "x\n".repeat(25), scrollHeight: 420, minHeight: 24, maxHeight: 260, prevHeight: 112 }),
  { height: 260, maxHeight: 260, overflowY: "auto", clamped: true, expanded: true, changed: true }
);

// Hidden element (scrollHeight: 0 with non-empty text) never collapses below minHeight (24)
assert.deepStrictEqual(
  computeComposerLayoutState({ value: "hidden draft", scrollHeight: 0, minHeight: 24, maxHeight: 260, prevHeight: 24 }),
  { height: 24, maxHeight: 260, overflowY: "hidden", clamped: false, expanded: false, changed: false }
);

// Pure newline draft expands when scrollHeight > minHeight
assert.deepStrictEqual(
  computeComposerLayoutState({ value: "\n\n", scrollHeight: 68, minHeight: 24, maxHeight: 260, prevHeight: 24 }),
  { height: 68, maxHeight: 260, overflowY: "hidden", clamped: false, expanded: true, changed: true }
);

console.log("WP_E3L_11_HELPERS_OK");
"""


class TestComposerAutoExpandHelpersNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = INDEX_HTML.read_text(encoding="utf-8")
        cls.helpers_src = _extract_block(html, _MARKER_HELPERS, _MARKER_HELPERS_END)

    def test_pure_helpers_in_node(self):
        proc = _run_node(self.helpers_src + "\n" + _JS_HELPERS_TESTS, "wp_e3l_11_helpers.js")
        self.assertEqual(proc.returncode, 0, f"Helpers Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("WP_E3L_11_HELPERS_OK", proc.stdout)


# ---------------------------------------------------------------------------
# Group 3: Simulated DOM Controller Tests in Node
# ---------------------------------------------------------------------------


_JS_CTL_TESTS = r"""
const assert = require("assert");

function makeClassList() {
  const set = new Set();
  return {
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name); else set.delete(name);
      return Boolean(force);
    },
    contains(name) { return set.has(name); },
  };
}

let mockScrollHeight = 24;
let mockBoxWidth = 600;
let mockViewport = { width: 1440, height: 900 };
let windowResizeHandler = null;
let roCallback = null;
let pendingFrames = [];

const props = {};
const textarea = {
  value: "",
  scrollTop: 0,
  offsetHeight: 24,
  dataset: {},
  classList: makeClassList(),
  style: {
    height: "",
    overflowY: "",
    transition: "",
    setProperty(k, v) { props[k] = v; },
    getPropertyValue(k) { return props[k] || ""; },
  },
  get scrollHeight() { return mockScrollHeight; },
};

const composerBox = {
  classList: makeClassList(),
  getBoundingClientRect() { return { width: mockBoxWidth, height: 60 }; },
};

const composerWrap = {
  classList: makeClassList(),
};

class FakeResizeObserver {
  constructor(cb) {
    roCallback = cb;
    this.observed = [];
  }
  observe(el) { this.observed.push(el); }
  disconnect() {}
}

const ctl = createComposerAutoExpandController({
  textarea,
  composerBox,
  composerWrap,
  getViewport: () => mockViewport,
  prefersReducedMotion: () => false,
  ResizeObserverCtor: FakeResizeObserver,
  addWindowListener: (fn) => { windowResizeHandler = fn; },
  requestFrame: (fn) => { pendingFrames.push(fn); return pendingFrames.length; },
});

// 1. Initial attach()
ctl.attach();
assert.strictEqual(props["--composer-max-height"], "260px");
assert.strictEqual(textarea.style.height, "24px");
assert.strictEqual(textarea.style.overflowY, "hidden");
assert.strictEqual(ctl.getState().expanded, false);
assert.strictEqual(ctl.getState().clamped, false);
assert.strictEqual(textarea.dataset.composerExpanded, "0");
assert.strictEqual(textarea.dataset.composerCapped, "0");
assert.strictEqual(composerBox.classList.contains("is-composer-expanded"), false);
assert.strictEqual(composerBox.classList.contains("is-composer-capped"), false);

// 2. Multi-line growth
textarea.value = "one\ntwo\nthree\nfour";
mockScrollHeight = 112;
const growState = ctl.sync({ reason: "input" });
assert.strictEqual(growState.height, 112);
assert.strictEqual(growState.expanded, true);
assert.strictEqual(growState.clamped, false);
assert.strictEqual(textarea.style.height, "112px");
assert.strictEqual(textarea.style.overflowY, "hidden");
assert.strictEqual(textarea.dataset.composerExpanded, "1");
assert.strictEqual(composerBox.classList.contains("is-composer-expanded"), true);
assert.strictEqual(textarea.classList.contains("is-capped"), false);
assert.strictEqual(composerBox.classList.contains("is-composer-capped"), false);

// 3. Exceeding maxHeight clamps & preserves scrollTop when already scrolled down
textarea.value = "line\n".repeat(30);
mockScrollHeight = 480;
textarea.scrollTop = 140;
const capState = ctl.sync({ reason: "input" });
assert.strictEqual(capState.height, 260);
assert.strictEqual(capState.clamped, true);
assert.strictEqual(textarea.style.height, "260px");
assert.strictEqual(textarea.style.overflowY, "auto");
assert.strictEqual(textarea.classList.contains("is-capped"), true);
assert.strictEqual(composerBox.classList.contains("is-composer-capped"), true);
assert.strictEqual(textarea.dataset.composerCapped, "1");
assert.strictEqual(textarea.scrollTop, 140, "scrollTop must be preserved on capped growth");

// Typing another character while scrolled down keeps scrollTop intact
textarea.value += "more";
mockScrollHeight = 500;
textarea.scrollTop = 185;
ctl.sync({ reason: "input" });
assert.strictEqual(textarea.scrollTop, 185, "scrollTop must not reset while typing inside capped composer");

// 4. reset({ clearValue: true }) instantly clears & resets everything
const resetState = ctl.reset({ clearValue: true, reason: "send" });
assert.strictEqual(textarea.value, "");
assert.strictEqual(resetState.height, 24);
assert.strictEqual(textarea.style.height, "24px");
assert.strictEqual(textarea.style.overflowY, "hidden");
assert.strictEqual(textarea.scrollTop, 0);
assert.strictEqual(textarea.classList.contains("is-capped"), false);
assert.strictEqual(composerBox.classList.contains("is-composer-expanded"), false);
assert.strictEqual(composerBox.classList.contains("is-composer-capped"), false);
assert.strictEqual(textarea.dataset.composerExpanded, "0");
assert.strictEqual(textarea.dataset.composerCapped, "0");

// 5. ResizeObserver re-syncs only when width changes, NOT when only height changes
textarea.value = "wrapped text that changes height when width narrows";
mockScrollHeight = 72;
ctl.sync({ instant: true });
assert.strictEqual(textarea.style.height, "72px");

mockScrollHeight = 96;
roCallback([{ contentRect: { width: 600, height: 140 } }]);
assert.strictEqual(textarea.style.height, "72px", "height-only ResizeObserver change must NOT re-sync");

mockBoxWidth = 420;
roCallback([{ contentRect: { width: 420, height: 140 } }]);
assert.strictEqual(textarea.style.height, "96px", "width change in ResizeObserver must re-sync");

// 6. Window resize updates --composer-max-height (desktop -> mobile)
assert.ok(typeof windowResizeHandler === "function", "window resize listener must be registered");
mockViewport = { width: 390, height: 844 };
windowResizeHandler();
assert.strictEqual(pendingFrames.length, 1, "window resize should schedule rAF");
const raf = pendingFrames.shift();
raf();
assert.strictEqual(props["--composer-max-height"], "200px");
assert.strictEqual(ctl.getState().maxHeight, 200);

console.log("WP_E3L_11_CTL_OK");
"""


class TestComposerAutoExpandControllerNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = INDEX_HTML.read_text(encoding="utf-8")
        cls.helpers_src = _extract_block(html, _MARKER_HELPERS, _MARKER_HELPERS_END)
        ctl_src = _extract_block(html, _MARKER_CTL, _MARKER_CTL_END)
        idx = ctl_src.index("const composerAutoExpand = createComposerAutoExpandController(")
        cls.ctl_factory_src = ctl_src[:idx]

    def test_controller_in_node(self):
        proc = _run_node(
            self.helpers_src + "\n" + self.ctl_factory_src + "\n" + _JS_CTL_TESTS,
            "wp_e3l_11_ctl.js",
        )
        self.assertEqual(proc.returncode, 0, f"Controller Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("WP_E3L_11_CTL_OK", proc.stdout)


# ---------------------------------------------------------------------------
# Group 4: Hermetic Playwright E2E Tests (Dark & Light Themes)
# ---------------------------------------------------------------------------


def _make_transcript_lines(label: str, count: int = 10) -> str:
    lines = []
    for i in range(count):
        lines.append(json.dumps({
            "type": "user",
            "message": {"content": [{"type": "text", "text": f"{label} prompt #{i + 1}"}]},
        }))
        body = "\n\n".join(
            f"Paragraph {p + 1} of {label} reply #{i + 1}: "
            + ("Steady chat composer expansion without overlapping messages or jitter. " * 4)
            for p in range(2)
        )
        lines.append(json.dumps({
            "type": "assistant",
            "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": body}]},
        }))
    return "\n".join(lines) + "\n"


def _type_multiline(page, lines: list[str]):
    page.click("#replyInput")
    page.fill("#replyInput", "")
    for i, line in enumerate(lines):
        if i > 0:
            page.keyboard.press("Shift+Enter")
        if line:
            page.keyboard.type(line)


def _measure_geometry(page) -> dict:
    return page.evaluate(
        """() => {
          const ta = document.getElementById('replyInput');
          const box = document.querySelector('.composer-box');
          const wrap = document.getElementById('composerWrap');
          const sc = document.getElementById('threadScroll');
          const hdr = document.querySelector('.header');
          const controls = document.getElementById('composerControls');
          const autoToggle = document.getElementById('composerAutoDecideToggle');
          const sendBtn = document.getElementById('replySend');

          function rect(el) {
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return { top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height };
          }
          function parseRgb(str) {
            const m = /rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?/.exec(str || '');
            if (!m) return null;
            return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
          }
          function relLum([r, g, b]) {
            const a = [r, g, b].map((v) => {
              const s = v / 255;
              return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
            });
            return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
          }
          function effectiveBg(el) {
            let cur = el;
            while (cur) {
              const rgba = parseRgb(getComputedStyle(cur).backgroundColor);
              if (rgba && rgba[3] > 0.8) return rgba;
              cur = cur.parentElement;
            }
            return [15, 17, 22, 1];
          }
          const taCs = getComputedStyle(ta);
          const fg = parseRgb(taCs.color) || [240, 240, 240, 1];
          const bg = effectiveBg(box);
          const l1 = relLum(fg);
          const l2 = relLum(bg);
          const contrast = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);

          return {
            value: ta.value,
            height: ta.getBoundingClientRect().height,
            clientHeight: ta.clientHeight,
            scrollHeight: ta.scrollHeight,
            scrollTop: ta.scrollTop,
            overflowY: taCs.overflowY,
            isCapped: ta.classList.contains('is-capped'),
            expandedAttr: ta.dataset.composerExpanded || '',
            cappedAttr: ta.dataset.composerCapped || '',
            boxExpanded: box.classList.contains('is-composer-expanded'),
            boxCapped: box.classList.contains('is-composer-capped'),
            ta: rect(ta),
            box: rect(box),
            wrap: rect(wrap),
            threadScroll: rect(sc),
            threadScrollTop: sc ? sc.scrollTop : 0,
            threadMaxScroll: sc ? (sc.scrollHeight - sc.clientHeight) : 0,
            header: rect(hdr),
            controls: rect(controls),
            autoToggle: rect(autoToggle),
            sendBtn: rect(sendBtn),
            contrast,
          };
        }"""
    )


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestComposerAutoExpandPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium verification across Dark & Light themes and viewports."""

    def setUp(self):
        super().setUp()
        # Session 1: idle alpha with 10 messages (thread overflows vertically)
        self.meta1_path = pathlib.Path(self.runs_dir) / "smoke-beta-1.meta.json"
        self.events1_path = pathlib.Path(self.runs_dir) / "smoke-beta-1.events.jsonl"
        meta1 = json.loads(self.meta1_path.read_text(encoding="utf-8"))
        meta1["agent_title"] = "Smoke Alpha 1"
        meta1["role"] = "alpha"
        meta1["status"] = "done"
        meta1["started_at"] = "2026-12-20T09:10:00Z"
        meta1["ended_at"] = "2026-12-20T09:12:00Z"
        self.meta1_path.write_text(json.dumps(meta1), encoding="utf-8", newline="\n")
        self.events1_path.write_text(_make_transcript_lines("Alpha One", 10), encoding="utf-8", newline="\n")

        # Session 2: idle alpha for thread-switch reset verification
        self._write_json(
            self.runs_dir / "smoke-alpha-2.meta.json",
            {
                "session_id": "smoke-alpha-2",
                "agent_title": "Smoke Alpha 2",
                "role": "alpha",
                "status": "done",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.repo_dir),
                "started_at": "2026-12-20T09:05:00Z",
                "ended_at": "2026-12-20T09:06:00Z",
                "usage": {"usage": {"input_tokens": 500, "output_tokens": 120}},
            },
        )
        (self.runs_dir / "smoke-alpha-2.events.jsonl").write_text(
            _make_transcript_lines("Alpha Two", 3), encoding="utf-8", newline="\n"
        )

        # Session 3: running alpha for Enter-to-queue reset verification
        self._write_json(
            self.runs_dir / "smoke-alpha-3.meta.json",
            {
                "session_id": "smoke-alpha-3",
                "agent_title": "Smoke Alpha Running",
                "role": "alpha",
                "status": "running",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.repo_dir),
                "started_at": "2026-12-20T09:01:00Z",
                "usage": {"usage": {"input_tokens": 300, "output_tokens": 80}},
            },
        )
        (self.runs_dir / "smoke-alpha-3.events.jsonl").write_text(
            _make_transcript_lines("Alpha Running", 3), encoding="utf-8", newline="\n"
        )
        _server._invalidate_sessions_cache()

    def _assert_no_overlaps_and_stable_controls(self, before: dict, after: dict, label: str):
        self.assertLessEqual(
            abs(after["wrap"]["bottom"] - before["wrap"]["bottom"]),
            2.0,
            f"[{label}] #composerWrap bottom must stay anchored: {before['wrap']} -> {after['wrap']}",
        )
        self.assertLess(
            after["wrap"]["top"],
            before["wrap"]["top"] - 40,
            f"[{label}] #composerWrap top must grow upward: {before['wrap']} -> {after['wrap']}",
        )
        if before["header"] and after["header"]:
            self.assertLessEqual(
                abs(after["header"]["top"] - before["header"]["top"]),
                1.5,
                f"[{label}] .header top must not shift: {before['header']} -> {after['header']}",
            )
            self.assertLessEqual(
                abs(after["header"]["height"] - before["header"]["height"]),
                1.5,
                f"[{label}] .header height must not shift: {before['header']} -> {after['header']}",
            )
        self.assertLessEqual(
            after["threadScroll"]["bottom"],
            after["wrap"]["top"] + 2.0,
            f"[{label}] #threadScroll must not overlap #composerWrap",
        )
        if after["controls"] and after["controls"]["height"] > 0:
            self.assertLessEqual(
                after["ta"]["bottom"],
                after["controls"]["top"] + 1.0,
                f"[{label}] #replyInput must not overlap #composerControls",
            )
        if before["autoToggle"] and after["autoToggle"] and after["autoToggle"]["width"] > 0:
            self.assertLessEqual(
                abs(after["autoToggle"]["width"] - before["autoToggle"]["width"]),
                2.0,
                f"[{label}] Auto toggle width must not jitter",
            )
            self.assertLessEqual(
                abs(after["autoToggle"]["left"] - before["autoToggle"]["left"]),
                2.0,
                f"[{label}] Auto toggle horizontal position must not jitter",
            )
        if before["sendBtn"] and after["sendBtn"] and after["sendBtn"]["width"] > 0:
            self.assertLessEqual(
                abs(after["sendBtn"]["width"] - before["sendBtn"]["width"]),
                2.0,
                f"[{label}] #replySend width must not jitter",
            )
            self.assertLessEqual(
                abs(after["sendBtn"]["left"] - before["sendBtn"]["left"]),
                2.0,
                f"[{label}] #replySend horizontal position must not jitter",
            )

    def _run_desktop_suite(self, theme: str):
        page_errors = []
        console_errors = []
        label = f"desktop-{theme}"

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

            # Stub reply endpoint for fast deterministic submit test
            page.route(
                "**/api/sessions/*/reply",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "session_id": "smoke-beta-1"}),
                ),
            )

            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => document.querySelectorAll('#sessionList [data-id]').length >= 3",
                timeout=15000,
            )
            page.click('#sessionList [data-id="harness:smoke-beta-1"]')
            page.wait_for_function(
                "() => document.querySelectorAll('#threadInner .msg-assistant').length >= 10 && !document.getElementById('replyInput').disabled",
                timeout=15000,
            )
            page.wait_for_timeout(150)

            # 1. Initial compact 1-line state + WCAG AA contrast
            init = _measure_geometry(page)
            self.assertLessEqual(init["height"], 30, f"[{label}] initial height must be compact: {init}")
            self.assertEqual(init["overflowY"], "hidden", f"[{label}] initial overflowY must be hidden")
            self.assertEqual(init["expandedAttr"], "0", f"[{label}] initial data-composer-expanded must be 0")
            self.assertGreaterEqual(
                init["contrast"],
                4.5,
                f"[{label}] #replyInput text contrast vs .composer-box must be >= 4.5 (got {init['contrast']:.2f})",
            )

            # Scroll #threadScroll to mid-thread to verify zero scroll flicker while typing
            self.assertGreater(init["threadMaxScroll"], 200, f"[{label}] #threadScroll must overflow")
            page.evaluate(
                """() => {
                  const sc = document.getElementById('threadScroll');
                  sc.scrollTop = Math.round((sc.scrollHeight - sc.clientHeight) * 0.45);
                  sc.dispatchEvent(new Event('scroll'));
                }"""
            )
            page.wait_for_timeout(100)
            before_type = _measure_geometry(page)

            # 2. Multi-line growth via Shift+Enter (5 lines)
            _type_multiline(page, [f"Line {i}" for i in range(1, 6)])
            page.wait_for_timeout(200)
            after_5 = _measure_geometry(page)
            self.assertGreaterEqual(after_5["height"], 90, f"[{label}] 5 lines should grow >= 90px: {after_5}")
            self.assertEqual(after_5["overflowY"], "hidden", f"[{label}] 5 lines should not overflow yet")
            self.assertEqual(after_5["expandedAttr"], "1")
            self.assertTrue(after_5["boxExpanded"])
            self._assert_no_overlaps_and_stable_controls(before_type, after_5, f"{label}-5lines")
            self.assertLessEqual(
                abs(after_5["threadScrollTop"] - before_type["threadScrollTop"]),
                2.0,
                f"[{label}] #threadScroll.scrollTop must stay stable while typing",
            )

            # Wrapped long paragraph also grows upward cleanly
            long_para = " ".join(["Unbroken wrapping composer sentence verifying upward expansion."] * 8)
            page.fill("#replyInput", long_para)
            page.wait_for_timeout(200)
            after_wrap = _measure_geometry(page)
            self.assertGreaterEqual(after_wrap["height"], 90, f"[{label}] wrapped paragraph should grow >= 90px")
            self._assert_no_overlaps_and_stable_controls(before_type, after_wrap, f"{label}-wrapped")

            # 3. Max-height clamping (22 lines) + internal scrollTop preservation
            twenty_two_lines = "\n".join(f"Capped line #{i}" for i in range(1, 23))
            page.fill("#replyInput", twenty_two_lines)
            page.wait_for_timeout(220)
            capped = _measure_geometry(page)
            self.assertGreaterEqual(capped["height"], 230, f"[{label}] capped height should be >= 230px: {capped}")
            self.assertLessEqual(capped["height"], 264, f"[{label}] capped height should be <= 264px: {capped}")
            self.assertTrue(capped["isCapped"], f"[{label}] textarea must have is-capped class")
            self.assertTrue(capped["boxCapped"], f"[{label}] composerBox must have is-composer-capped class")
            self.assertEqual(capped["overflowY"], "auto", f"[{label}] capped textarea must use overflowY: auto")
            self.assertGreater(capped["scrollHeight"], capped["clientHeight"])
            self._assert_no_overlaps_and_stable_controls(before_type, capped, f"{label}-capped")

            # Scroll inside textarea (instantly, bypassing smooth scroll transition) and type another char
            page.evaluate(
                """() => {
                  const ta = document.getElementById('replyInput');
                  ta.scrollTo({ top: ta.scrollHeight, behavior: 'instant' });
                  ta.focus();
                }"""
            )
            page.wait_for_timeout(80)
            scrolled_top = page.evaluate("() => document.getElementById('replyInput').scrollTop")
            self.assertGreater(scrolled_top, 0, f"[{label}] capped textarea must be scrollable")
            page.keyboard.press("End")
            page.keyboard.type("x")
            page.wait_for_timeout(120)
            after_more = page.evaluate("() => document.getElementById('replyInput').scrollTop")
            self.assertGreater(after_more, 0, f"[{label}] typing while scrolled must not jump scrollTop to 0")
            self.assertLessEqual(
                abs(after_more - scrolled_top),
                10,
                f"[{label}] typing while scrolled must preserve scrollTop ({scrolled_top} -> {after_more})",
            )

            # 4. Clear reset
            page.fill("#replyInput", "")
            page.wait_for_timeout(120)
            cleared = _measure_geometry(page)
            self.assertLessEqual(cleared["height"], 30, f"[{label}] clear must reset height <= 30px")
            self.assertEqual(cleared["overflowY"], "hidden")
            self.assertFalse(cleared["isCapped"])
            self.assertEqual(cleared["expandedAttr"], "0")

            # 5. Submit reset (Enter on idle session with stubbed reply API)
            page.fill("#replyInput", "\n".join(f"Submit line {i}" for i in range(1, 7)))
            page.wait_for_timeout(180)
            self.assertGreaterEqual(_measure_geometry(page)["height"], 90)
            page.focus("#replyInput")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => document.getElementById('replyInput').value === ''",
                timeout=5000,
            )
            page.wait_for_timeout(100)
            after_submit = _measure_geometry(page)
            self.assertLessEqual(after_submit["height"], 30, f"[{label}] submit must reset height <= 30px")
            self.assertEqual(after_submit["value"], "")
            self.assertEqual(after_submit["expandedAttr"], "0")

            # 6. Thread-switch reset & per-thread draft preservation
            #    (expand in thread 1 -> click thread 2 resets immediately to compact 1-line;
            #    clicking back to thread 1 restores its unsent draft cleanly)
            thread1_draft = "\n".join(f"Draft line {i}" for i in range(1, 7))
            page.fill("#replyInput", thread1_draft)
            page.wait_for_timeout(180)
            self.assertGreaterEqual(_measure_geometry(page)["height"], 90)
            page.click('#sessionList [data-id="harness:smoke-alpha-2"]')
            page.wait_for_function(
                "() => document.getElementById('replyInput').value === '' && !document.getElementById('replyInput').disabled",
                timeout=10000,
            )
            page.wait_for_timeout(100)
            after_switch = _measure_geometry(page)
            self.assertLessEqual(after_switch["height"], 30, f"[{label}] thread switch to fresh thread must reset height <= 30px")
            self.assertEqual(after_switch["value"], "")
            self.assertEqual(after_switch["expandedAttr"], "0")

            # Returning to thread 1 restores the unsent multi-line draft and height cleanly
            page.click('#sessionList [data-id="harness:smoke-beta-1"]')
            page.wait_for_function(
                "() => document.getElementById('replyInput').value.includes('Draft line 6') && !document.getElementById('replyInput').disabled",
                timeout=10000,
            )
            page.wait_for_timeout(100)
            restored_draft = _measure_geometry(page)
            self.assertEqual(restored_draft["value"], thread1_draft, f"[{label}] unsent draft must survive thread switch")
            self.assertGreaterEqual(restored_draft["height"], 90, f"[{label}] restored multi-line draft must re-expand")
            self.assertEqual(restored_draft["expandedAttr"], "1")
            # Clear before queue step
            page.fill("#replyInput", "")
            page.wait_for_timeout(80)

            # 7. Queue reset (running session: Enter queues & resets immediately)
            page.click('#sessionList [data-id="harness:smoke-alpha-3"]')
            page.wait_for_function(
                "() => !document.getElementById('replyInput').disabled && document.getElementById('queuedMessagesBar') !== null",
                timeout=10000,
            )
            page.wait_for_timeout(150)
            page.fill("#replyInput", "\n".join(f"Queue line {i}" for i in range(1, 7)))
            page.wait_for_timeout(180)
            self.assertGreaterEqual(_measure_geometry(page)["height"], 90)
            page.focus("#replyInput")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => document.getElementById('replyInput').value === ''",
                timeout=5000,
            )
            page.wait_for_timeout(100)
            after_queue = _measure_geometry(page)
            self.assertLessEqual(after_queue["height"], 30, f"[{label}] queue must reset height <= 30px")
            self.assertEqual(after_queue["value"], "")
            self.assertEqual(after_queue["expandedAttr"], "0")

            browser.close()

        self.assertEqual(page_errors, [], f"[{label}] unexpected page errors: {page_errors}")
        self.assertEqual(console_errors, [], f"[{label}] unexpected console errors: {console_errors}")

    def _run_viewport_suite(self, viewport_name: str, width: int, height: int, max_cap: int, theme: str):
        page_errors = []
        console_errors = []
        label = f"{viewport_name}-{theme}"

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": width, "height": height})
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
                "() => document.querySelectorAll('#sessionList [data-id]').length >= 1",
                timeout=15000,
            )
            if width <= 900:
                # On tablet/mobile viewports the sidebar drawer sits off-canvas; select via DOM
                page.evaluate("() => { const el = document.querySelector('#sessionList [data-id=\"harness:smoke-beta-1\"]'); if (el) el.click(); }")
            else:
                page.click('#sessionList [data-id="harness:smoke-beta-1"]')
            page.wait_for_function(
                "() => document.querySelectorAll('#threadInner .msg-assistant').length >= 10 && !document.getElementById('replyInput').disabled",
                timeout=15000,
            )
            page.wait_for_timeout(150)

            before = _measure_geometry(page)
            self.assertLessEqual(before["height"], 30, f"[{label}] initial height must be compact")

            # Expand with 22 lines to verify viewport-appropriate cap
            page.fill("#replyInput", "\n".join(f"{viewport_name} line #{i}" for i in range(1, 23)))
            page.wait_for_timeout(220)
            after = _measure_geometry(page)
            self.assertGreaterEqual(after["height"], 150, f"[{label}] expanded height should grow significantly: {after}")
            self.assertLessEqual(after["height"], max_cap, f"[{label}] capped height must be <= {max_cap}px: {after}")
            self.assertTrue(after["isCapped"], f"[{label}] textarea must be capped")
            self.assertEqual(after["overflowY"], "auto")
            self._assert_no_overlaps_and_stable_controls(before, after, label)

            # Clear resets back to compact
            page.fill("#replyInput", "")
            page.wait_for_timeout(120)
            cleared = _measure_geometry(page)
            self.assertLessEqual(cleared["height"], 30, f"[{label}] clear must reset height <= 30px")
            self.assertEqual(cleared["overflowY"], "hidden")
            self.assertFalse(cleared["isCapped"])

            browser.close()

        self.assertEqual(page_errors, [], f"[{label}] unexpected page errors: {page_errors}")
        self.assertEqual(console_errors, [], f"[{label}] unexpected console errors: {console_errors}")

    def test_desktop_dark(self):
        self._run_desktop_suite("dark")

    def test_desktop_light(self):
        self._run_desktop_suite("light")

    def test_ipad_dark(self):
        self._run_viewport_suite("ipad", 768, 1024, 264, "dark")

    def test_ipad_light(self):
        self._run_viewport_suite("ipad", 768, 1024, 264, "light")

    def test_mobile_dark(self):
        self._run_viewport_suite("mobile", 390, 844, 204, "dark")

    def test_mobile_light(self):
        self._run_viewport_suite("mobile", 390, 844, 204, "light")


if __name__ == "__main__":
    unittest.main()
