#!/usr/bin/env python3
"""Hermetic unit + Playwright (Dark & Light) tests for Bead wp-vvg.3.

Covers:
1. Static invariants & ``node --check`` across inline ``<script>`` blocks:
   - CSS markers, dark & light WCAG AA parity across all three light-theme
     anchors (``:root[data-theme="light"]``, ``body.theme-light``, ``body.light``);
   - HTML anchors (``#cockpitEngineBar``, ``#usageFleetEngineBar``,
     ``#lowSpendAutoVllmToggle``, ``#allowDenLeadEngineSwitchToggle``);
   - JS helper + wiring markers, ``window._wolfedenEngineModeUiHelpers`` exports,
     SSE ``fleet_engine_mode_changed`` hook, and strict action-card allowlist
     entry ``POST /api/fleet/engine-mode``;
   - Living Guide (``guide.html``, ``js/guide-app.js``), Glossary, FAQ,
     Concepts (``performance.md``, ``simulations.md``), and
     ``skills/wolfeden-cards-and-fleet/SKILL.md`` cross-links.
2. Pure JS helpers, renderer, and controller execution in Node.js (verbatim
   extraction from ``packages/wolfeden/index.html`` with only ``esc()`` in scope):
   - ``isEngineModeTransitionState``;
   - ``buildEngineModeViewModel`` across steady, draining/swapping, offline,
     swap-hold, rollback, low-spend notice, demo, loading, and error states;
   - ``renderEnginePresetBarHtml`` compact vs full modes, ARIA state, disabled
     controls, Release Stuck Hold button, and XSS escaping audit;
   - ``createEngineModeController`` load/switch/poll/SSE/release-hold/destroy
     state machine.
3. Hermetic Playwright Chromium E2E tests in both Dark & Light themes:
   - Tasks & Beads Cockpit (``#cockpitEngineBar``) and Usage/Fleet
     (``#usageFleetEngineBar``) segmented Quality (Basalt) | Performance (vLLM)
     toggle, live transition badge (``Draining → …`` -> ``Swapping → …`` ->
     steady), SSE live update, Release Stuck Hold recovery, and WCAG AA
     contrast (>= 4.5:1) in Dark & Light themes;
   - Settings toggles (``#lowSpendAutoVllmToggle`` default ON via real
     ``POST /api/config``, ``#allowDenLeadEngineSwitchToggle`` default OFF via
     real ``PATCH /api/fleet/policy`` plus error-revert handling);
   - Live browser action-card execution of ``POST /api/fleet/engine-mode``
     through WolfeDen's strict allowlist with zero rejection errors.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"
CONCEPTS_PERF_MD = ROOT / "site" / "concepts" / "pages" / "performance.md"
CONCEPTS_SIM_MD = ROOT / "site" / "concepts" / "pages" / "simulations.md"
SKILL_MD = ROOT / "skills" / "wolfeden-cards-and-fleet" / "SKILL.md"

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

MARKER_CSS = "/* Local GPU Engine Preset Toggle (wp-vvg.3) */"
MARKER_CSS_END = "/* End Local GPU Engine Preset Toggle (wp-vvg.3) */"
MARKER_HELPERS = "// --- Local GPU Engine Preset Toggle helpers (wp-vvg.3) ---"
MARKER_HELPERS_END = "// --- End Local GPU Engine Preset Toggle helpers (wp-vvg.3) ---"
MARKER_WIRING = "// --- Browser wiring for Local GPU Engine Preset Toggle (wp-vvg.3) ---"
MARKER_WIRING_END = "// --- End Browser wiring for Local GPU Engine Preset Toggle (wp-vvg.3) ---"


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    assert text.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert text.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _run_node(script_text: str, filename: str = "test_wp_vvg_3.js") -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wp-vvg-3-node-", ignore_cleanup_errors=True) as td:
        script_path = pathlib.Path(td) / filename
        script_path.write_text(script_text, encoding="utf-8", newline="\n")
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )


# ---------------------------------------------------------------------------
# Group 1: Static Invariants, Syntax & Docs Cross-Links
# ---------------------------------------------------------------------------


class TestCockpitEngineToggleStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.css_src = _extract_block(cls.html, MARKER_CSS, MARKER_CSS_END)
        cls.helpers_src = _extract_block(cls.html, MARKER_HELPERS, MARKER_HELPERS_END)
        cls.wiring_src = _extract_block(cls.html, MARKER_WIRING, MARKER_WIRING_END)

    def test_file_hygiene_and_node_check(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available on PATH")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        combined = "\n;\n".join(scripts)
        with tempfile.TemporaryDirectory(prefix="wp-vvg-3-check-", ignore_cleanup_errors=True) as td:
            p = pathlib.Path(td) / "inline_scripts.js"
            p.write_text(combined, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_css_selectors_and_light_theme_parity(self) -> None:
        css = self.css_src
        for frag in (
            ".engine-preset-bar {",
            ".engine-preset-seg {",
            ".engine-preset-btn {",
            ".engine-preset-btn.is-active.is-quality {",
            ".engine-preset-btn.is-active.is-performance {",
            ".engine-transition-badge {",
            ".engine-transition-badge.tone-transition {",
            ".engine-preset-notice {",
            ".engine-release-hold-btn {",
        ):
            self.assertIn(frag, css, f"missing CSS rule: {frag}")
        for anchor in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            for sel in (
                ".engine-preset-bar",
                ".engine-preset-seg",
                ".engine-preset-btn",
                ".engine-preset-btn.is-active.is-quality",
                ".engine-preset-btn.is-active.is-performance",
                ".engine-transition-badge.tone-quality",
                ".engine-transition-badge.tone-performance",
                ".engine-transition-badge.tone-transition",
                ".engine-release-hold-btn",
            ):
                self.assertRegex(
                    css,
                    re.escape(anchor) + r"\s+" + re.escape(sel),
                    f"selector {sel} missing light-theme override for {anchor}",
                )

    def test_html_mounts_and_wiring_hooks(self) -> None:
        html = self.html
        for dom_id in (
            'id="cockpitEngineBar"',
            'id="usageFleetEngineBar"',
            'id="lowSpendAutoVllmToggle"',
            'id="allowDenLeadEngineSwitchToggle"',
        ):
            self.assertEqual(html.count(dom_id), 1, f"expected exactly one {dom_id} in index.html")
        # Cockpit mount sits inside #tasksView; usage mount sits inside #usageFleetPanel.
        tasks_at = html.index('id="tasksView"')
        cockpit_at = html.index('id="cockpitEngineBar"')
        usage_panel_at = html.index('id="usageFleetPanel"')
        usage_bar_at = html.index('id="usageFleetEngineBar"')
        self.assertLess(tasks_at, cockpit_at)
        self.assertLess(cockpit_at, usage_panel_at)
        self.assertLess(usage_panel_at, usage_bar_at)

        # SSE event handler & action-card allowlist entry.
        self.assertIn('src.addEventListener("fleet_engine_mode_changed"', html)
        self.assertIn("window._onEngineModeSseEvent", html)
        self.assertIn(
            '{ method: "POST", pattern: /^\\/api\\/fleet\\/engine-mode$/, label: "Switch Local GPU Engine", validateEngineModeBody: true }',
            html,
        )
        # Helper exports.
        for name in (
            "ENGINE_MODE_STATES",
            "isEngineModeTransitionState",
            "buildEngineModeViewModel",
            "renderEnginePresetBarHtml",
            "createEngineModeController",
        ):
            self.assertIn(name, self.wiring_src)

    def test_living_guide_glossary_faq_concepts_and_skill_sync(self) -> None:
        guide_html = GUIDE_HTML.read_text(encoding="utf-8")
        guide_js = GUIDE_JS.read_text(encoding="utf-8")
        glossary = GLOSSARY_MD.read_text(encoding="utf-8")
        faq = FAQ_MD.read_text(encoding="utf-8")
        perf_md = CONCEPTS_PERF_MD.read_text(encoding="utf-8")
        sim_md = CONCEPTS_SIM_MD.read_text(encoding="utf-8")
        skill_md = SKILL_MD.read_text(encoding="utf-8")

        self.assertIn("Quality (Basalt)", guide_html)
        self.assertIn("Performance (vLLM)", guide_html)
        self.assertIn("allow_den_lead_engine_switch", guide_html)
        self.assertIn("engine-mode-presets", guide_js)
        self.assertIn("low_spend_auto_vllm", guide_js)
        self.assertIn("graceful-engine-swap-swap-hold", guide_js)
        self.assertIn("Quality (Basalt)", glossary)
        self.assertIn("Performance (vLLM)", glossary)
        self.assertIn("Quality (Basalt)", faq)
        self.assertIn("Performance (vLLM)", faq)
        self.assertIn("/api/fleet/engine-mode", perf_md)
        self.assertIn("Quality (Basalt)", perf_md)
        self.assertIn("Performance (vLLM)", sim_md)
        self.assertIn("/api/fleet/engine-mode", skill_md)


# ---------------------------------------------------------------------------
# Group 2: Node.js Unit Tests for Pure Helpers, Renderer & Controller
# ---------------------------------------------------------------------------

_JS_UNIT_TESTS = r"""
const assert = require("assert");

// 1. isEngineModeTransitionState
assert.strictEqual(isEngineModeTransitionState("quality"), false);
assert.strictEqual(isEngineModeTransitionState("performance"), false);
assert.strictEqual(isEngineModeTransitionState("draining_to_performance"), true);
assert.strictEqual(isEngineModeTransitionState("swapping_to_performance"), true);
assert.strictEqual(isEngineModeTransitionState("draining_to_quality"), true);
assert.strictEqual(isEngineModeTransitionState("swapping_to_quality"), true);
assert.strictEqual(isEngineModeTransitionState("DRAINING_TO_QUALITY"), true);
assert.strictEqual(isEngineModeTransitionState(""), false);
assert.strictEqual(isEngineModeTransitionState(null), false);

// 2. buildEngineModeViewModel across all states
{
  const vmLoading = buildEngineModeViewModel(null, {});
  assert.strictEqual(vmLoading.hasStatus, false);
  assert.strictEqual(vmLoading.badgeTone, "muted");
  assert.strictEqual(vmLoading.badgeText, "Checking local GPU engine…");

  const vmErr = buildEngineModeViewModel(null, { error: "boom" });
  assert.strictEqual(vmErr.badgeTone, "danger");
  assert.strictEqual(vmErr.noticeText, "boom");
  assert.strictEqual(vmErr.noticeKind, "error");

  const vmQ = buildEngineModeViewModel({
    mode: "quality",
    state: "quality",
    in_transition: false,
    vram_free_gib: 28.4,
    vram_total_gib: 32.0,
    live_health: { basalt_online: true, vllm_online: false },
  }, {});
  assert.strictEqual(vmQ.mode, "quality");
  assert.strictEqual(vmQ.badgeTone, "quality");
  assert.strictEqual(vmQ.badgeText, "Quality · Basalt (:8085)");
  assert.strictEqual(vmQ.vramText, "28.4 / 32.0 GiB VRAM");
  assert.strictEqual(vmQ.qualityDisabled, false);
  assert.strictEqual(vmQ.performanceDisabled, false);

  const vmP = buildEngineModeViewModel({
    mode: "performance",
    state: "performance",
    in_transition: false,
    vram_free_gib: 19.2,
    live_health: { basalt_online: false, vllm_online: true },
  }, {});
  assert.strictEqual(vmP.mode, "performance");
  assert.strictEqual(vmP.badgeTone, "performance");
  assert.strictEqual(vmP.badgeText, "Performance · vLLM (:8100)");
  assert.strictEqual(vmP.vramText, "19.2 GiB VRAM free");
  assert.ok(vmP.slotsSummary.includes("64k ctx"));

  const vmDrain1 = buildEngineModeViewModel({
    mode: "quality",
    state: "draining_to_performance",
    target_mode: "performance",
    in_transition: true,
    in_flight_local_pups: 1,
  }, {});
  assert.strictEqual(vmDrain1.badgeTone, "transition");
  assert.strictEqual(vmDrain1.badgeText, "Draining → Performance (vLLM)… (1 Pup)");
  assert.strictEqual(vmDrain1.busy, true);
  assert.strictEqual(vmDrain1.qualityDisabled, true);
  assert.strictEqual(vmDrain1.performanceDisabled, true);

  const vmDrain3 = buildEngineModeViewModel({
    mode: "performance",
    state: "draining_to_quality",
    in_transition: true,
    in_flight_local_pups: 3,
  }, {});
  assert.strictEqual(vmDrain3.targetMode, "quality");
  assert.strictEqual(vmDrain3.badgeText, "Draining → Quality (Basalt)… (3 Pups)");

  const vmSwap = buildEngineModeViewModel({
    mode: "quality",
    state: "swapping_to_performance",
    in_transition: true,
  }, {});
  assert.strictEqual(vmSwap.badgeText, "Swapping → Performance (vLLM)…");

  const vmOffline = buildEngineModeViewModel({
    mode: "quality",
    state: "quality",
    in_transition: false,
    live_health: { basalt_online: false, vllm_online: false },
  }, {});
  assert.strictEqual(vmOffline.activeOffline, true);
  assert.strictEqual(vmOffline.badgeTone, "warn");
  assert.strictEqual(vmOffline.badgeText, "Basalt offline (:8085)");

  const vmHold = buildEngineModeViewModel({
    mode: "quality",
    state: "quality",
    in_transition: false,
    swap_hold_active: true,
    last_error: "vLLM probe timed out",
    rolled_back: true,
    rollback_succeeded: true,
  }, {});
  assert.strictEqual(vmHold.badgeTone, "danger");
  assert.strictEqual(vmHold.badgeText, "Swap hold active");
  assert.strictEqual(vmHold.canReleaseHold, true);
  assert.ok(vmHold.noticeText.includes("Rolled back"));

  const vmDemo = buildEngineModeViewModel({
    mode: "quality",
    state: "quality",
    demo_mode: true,
    swap_hold_active: true,
  }, {});
  assert.strictEqual(vmDemo.qualityDisabled, true);
  assert.strictEqual(vmDemo.performanceDisabled, true);
  assert.strictEqual(vmDemo.canReleaseHold, false);

  const vmNotice = buildEngineModeViewModel({
    mode: "quality",
    state: "quality",
    low_spend_notice: "Docker Desktop offline; staying on Basalt.",
  }, {});
  assert.strictEqual(vmNotice.noticeKind, "warn");
  assert.strictEqual(vmNotice.noticeText, "Docker Desktop offline; staying on Basalt.");

  const vmRel = buildEngineModeViewModel({
    mode: "performance",
    state: "performance",
    swap_hold_active: true,
  }, { submitting: true, pendingAction: "release_hold", pendingMode: "" });
  assert.strictEqual(vmRel.badgeTone, "transition");
  assert.strictEqual(vmRel.badgeText, "Releasing swap hold…");
}

// 3. renderEnginePresetBarHtml & XSS escaping audit
{
  const hostile = '<img src=x onerror="alert(1)"> & "quoted"';
  const htmlCompact = renderEnginePresetBarHtml(
    {
      mode: "quality",
      state: "quality",
      swap_hold_active: true,
      last_error: hostile,
    },
    {},
    { compact: true }
  );
  assert.ok(htmlCompact.includes("GPU Preset"), "compact label");
  assert.ok(htmlCompact.includes('data-engine-preset-btn="quality" aria-pressed="true"'));
  assert.ok(htmlCompact.includes('data-engine-preset-btn="performance" aria-pressed="false"'));
  assert.ok(htmlCompact.includes("data-engine-release-hold=\"1\""), "release hold button present");
  assert.ok(!htmlCompact.includes("<img src=x"), "hostile HTML must be escaped");
  assert.ok(htmlCompact.includes("&lt;img src=x"), "escaped hostile HTML present");

  const htmlFull = renderEnginePresetBarHtml(
    { mode: "performance", state: "performance", demo_mode: true },
    {},
    { compact: false }
  );
  assert.ok(htmlFull.includes("Local GPU Engine"), "full label");
  assert.ok(htmlFull.includes("Read-only demo"));
  assert.ok(htmlFull.includes('data-engine-preset-btn="performance" aria-pressed="true" disabled'));
}

// 4. createEngineModeController state machine
(async function runControllerTests() {
  const calls = [];
  let timers = [];
  let nextTimerId = 1;
  let steadyCount = 0;
  let stateChangeCount = 0;

  let nextGetPayload = {
    mode: "quality",
    state: "quality",
    in_transition: false,
    live_health: { basalt_online: true, vllm_online: false },
  };
  let nextPostPayload = {
    ok: true,
    accepted: true,
    mode: "quality",
    state: "draining_to_performance",
    target_mode: "performance",
    in_transition: true,
    in_flight_local_pups: 2,
  };
  let postStatus = 202;

  const ctl = createEngineModeController({
    pollMs: 1500,
    setTimeoutImpl: function (fn, ms) {
      const id = nextTimerId++;
      timers.push({ id, fn, ms, cleared: false });
      return id;
    },
    clearTimeoutImpl: function (id) {
      timers.forEach(function (t) { if (t.id === id) t.cleared = true; });
    },
    onStateChange: function () { stateChangeCount += 1; },
    onSteadyTransition: function () { steadyCount += 1; },
    fetchImpl: async function (url, init) {
      calls.push({ url, method: init.method, body: init.body ? JSON.parse(init.body) : null });
      if (init.method === "GET") {
        return { ok: true, status: 200, json: async () => nextGetPayload };
      }
      return { ok: postStatus >= 200 && postStatus < 300, status: postStatus, json: async () => nextPostPayload };
    },
  });

  await ctl.loadStatus({ probe: false });
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].url, "/api/fleet/engine-mode?probe=0");
  assert.strictEqual(ctl.getState().status.mode, "quality");

  // No-op when already on quality and online
  const noop = await ctl.requestModeSwitch("quality");
  assert.strictEqual(noop, null);
  assert.strictEqual(calls.length, 1, "must not POST when already on target mode and online");

  // Switch to performance -> enters transition and schedules 1500ms poll
  await ctl.requestModeSwitch("performance");
  assert.strictEqual(calls.length, 2);
  assert.strictEqual(calls[1].method, "POST");
  assert.strictEqual(calls[1].body.mode, "performance");
  assert.strictEqual(calls[1].body.wait, false);
  assert.strictEqual(ctl.getState().status.in_transition, true);
  assert.strictEqual(timers.filter((t) => !t.cleared).length, 1, "poll timer scheduled");
  assert.strictEqual(timers[0].ms, 1500);

  // Blocked while in transition
  const blocked = await ctl.requestModeSwitch("quality");
  assert.strictEqual(blocked, null);
  assert.strictEqual(calls.length, 2);

  // Poll resolves into steady performance -> stops poll and fires onSteadyTransition
  nextGetPayload = {
    mode: "performance",
    state: "performance",
    in_transition: false,
    live_health: { basalt_online: false, vllm_online: true },
  };
  const activeTimer = timers.find((t) => !t.cleared);
  activeTimer.fn();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(ctl.getState().status.mode, "performance");
  assert.strictEqual(ctl.getState().status.in_transition, false);
  assert.strictEqual(steadyCount, 1, "onSteadyTransition invoked when transition settled");
  assert.strictEqual(timers.filter((t) => !t.cleared).length, 1, "no new poll scheduled once steady");

  // SSE transition -> steady triggers onSteadyTransition + probe refresh
  ctl.applySseEvent({ state: "draining_to_quality", mode: "performance", target_mode: "quality" });
  assert.strictEqual(ctl.getState().status.in_transition, true);
  const beforeSseSteadyCalls = calls.length;
  nextGetPayload = {
    mode: "quality",
    state: "quality",
    in_transition: false,
    live_health: { basalt_online: true, vllm_online: false },
  };
  ctl.applySseEvent({ state: "quality", mode: "quality" });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(steadyCount, 2, "SSE steady transition invoked onSteadyTransition");
  assert.strictEqual(calls.length, beforeSseSteadyCalls + 1, "SSE steady triggers probe refresh");
  assert.strictEqual(calls[calls.length - 1].url, "/api/fleet/engine-mode?probe=1");

  // Release hold POSTs { action: "release_hold" }, clears stale last_error even when
  // server response omits error fields (mirroring engine_swap.py:962-971), and refreshes status.
  ctl.applySseEvent({
    state: "performance",
    mode: "performance",
    swap_hold_active: true,
    last_error: "Old swap error",
    rolled_back: true,
  });
  await new Promise((r) => setImmediate(r));
  postStatus = 200;
  nextPostPayload = {
    ok: true,
    mode: "performance",
    state: "performance",
    swap_hold_active: false,
  };
  nextGetPayload = {
    mode: "performance",
    state: "performance",
    swap_hold_active: false,
    in_transition: false,
    last_error: null,
  };
  await ctl.releaseHold();
  await new Promise((r) => setImmediate(r));
  assert.ok(calls.some((c) => c.method === "POST" && c.body && c.body.action === "release_hold"));
  assert.strictEqual(ctl.getState().status.swap_hold_active, false);
  assert.strictEqual(ctl.getState().status.last_error, null, "stale last_error cleared after releaseHold");

  // Active offline restart sends restart_active_engine: true
  nextGetPayload = {
    mode: "quality",
    state: "quality",
    in_transition: false,
    live_health: { basalt_online: false, vllm_online: false },
  };
  await ctl.loadStatus({ probe: true });
  postStatus = 202;
  nextPostPayload = {
    ok: true,
    accepted: true,
    mode: "quality",
    state: "swapping_to_quality",
    target_mode: "quality",
    in_transition: true,
  };
  await ctl.requestModeSwitch("quality");
  const restartCall = calls[calls.length - 1];
  assert.strictEqual(restartCall.method, "POST");
  assert.strictEqual(restartCall.body.mode, "quality");
  assert.strictEqual(restartCall.body.restart_active_engine, true, "activeOffline click must request restart_active_engine");

  // Regression tests for Must-Fix #1 (poll continues after transient GET error)
  // and Must-Fix #2 (stale GET / late POST 202 cannot overwrite newer SSE state).
  {
    let raceTimers = [];
    let raceTimerId = 1;
    let resolveSlowGet = null;
    let resolveSlowPost = null;
    let getFailOnce = true;
    let raceGetPayload = { mode: "performance", state: "performance", in_transition: false };

    const rctl = createEngineModeController({
      pollMs: 1000,
      setTimeoutImpl: function (fn, ms) {
        const id = raceTimerId++;
        raceTimers.push({ id, fn, ms, cleared: false });
        return id;
      },
      clearTimeoutImpl: function (id) {
        raceTimers.forEach(function (t) { if (t.id === id) t.cleared = true; });
      },
      fetchImpl: function (url, init) {
        if (init.method === "GET") {
          if (url.includes("probe=0")) {
            return new Promise((resolve) => { resolveSlowGet = resolve; });
          }
          if (getFailOnce) {
            getFailOnce = false;
            return Promise.resolve({ ok: false, status: 503, json: async () => ({ error: "transient" }) });
          }
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => raceGetPayload,
          });
        }
        return new Promise((resolve) => { resolveSlowPost = resolve; });
      },
    });

    // Start slow initial GET, then SSE pushes transition -> slow GET resolves late and MUST be ignored
    const slowGetPromise = rctl.loadStatus({ probe: false });
    rctl.applySseEvent({ state: "draining_to_performance", mode: "quality", target_mode: "performance" });
    resolveSlowGet({ ok: true, status: 200, json: async () => ({ mode: "quality", state: "quality", in_transition: false }) });
    await slowGetPromise;
    assert.strictEqual(rctl.getState().status.in_transition, true, "stale GET must not overwrite SSE transition");

    // Transient poll failure must STILL reschedule poll (with backoff) instead of stopping permanently
    const poll1 = raceTimers.find((t) => !t.cleared);
    assert.ok(poll1, "poll 1 scheduled");
    poll1.cleared = true;
    poll1.fn();
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    const poll2 = raceTimers.find((t) => !t.cleared);
    assert.ok(poll2, "poll must continue after transient 503 GET error");
    assert.strictEqual(poll2.ms, 2000, "backoff applied after transient poll failure");

    // Settle steady so we can test late POST 202 vs faster SSE steady
    poll2.cleared = true;
    poll2.fn();
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(rctl.getState().status.in_transition, false);

    // Start POST switch; SSE settles to quality BEFORE POST 202 returns -> 202 must NOT regress to in_transition
    raceGetPayload = { mode: "quality", state: "quality", in_transition: false };
    const postPromise = rctl.requestModeSwitch("quality");
    rctl.applySseEvent({ state: "quality", mode: "quality" });
    resolveSlowPost({
      ok: true,
      status: 202,
      json: async () => ({ ok: true, accepted: true, mode: "performance", state: "draining_to_quality", in_transition: true }),
    });
    await postPromise;
    assert.strictEqual(rctl.getState().status.in_transition, false, "late POST 202 must not regress newer SSE steady state");
    assert.strictEqual(rctl.getState().status.mode, "quality");
    rctl.destroy();
  }

  // destroy stops future notifications and clears pending timers
  ctl.applySseEvent({ state: "swapping_to_performance", mode: "quality", target_mode: "performance" });
  const prevStateCount = stateChangeCount;
  ctl.destroy();
  ctl.applySseEvent({ state: "performance", mode: "performance" });
  assert.strictEqual(stateChangeCount, prevStateCount, "destroy suppresses further notifications");

  console.log("WP_VVG_3_UNIT_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


class TestCockpitEngineToggleNodeUnit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        esc_start = html.index("function esc(str) {")
        esc_end = html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.esc_src = html[esc_start:esc_end]
        cls.helpers_src = _extract_block(html, MARKER_HELPERS, MARKER_HELPERS_END)

    def test_pure_helpers_renderer_and_controller_in_node(self) -> None:
        proc = _run_node(self.esc_src + "\n" + self.helpers_src + "\n" + _JS_UNIT_TESTS, "wp_vvg_3_unit.js")
        self.assertEqual(
            proc.returncode,
            0,
            f"Node unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("WP_VVG_3_UNIT_OK", proc.stdout)


# ---------------------------------------------------------------------------
# Group 3: Hermetic Playwright E2E Tests (Dark & Light Themes)
# ---------------------------------------------------------------------------


def _make_engine_action_card_transcript() -> str:
    card = {
        "id": "card-wp-vvg-3-engine-switch",
        "title": "Switch RTX 5090 to Performance (vLLM)?",
        "category": "config",
        "summary": "High backlog detected — switch to vLLM (64k ctx, 5–6 concurrent Pups).",
        "recommended_option_id": "switch_vllm",
        "options": [
            {
                "id": "switch_vllm",
                "label": "Switch to Performance (vLLM)",
                "description": "Drains active Pups and swaps to vLLM on :8100.",
                "api_action": {
                    "method": "POST",
                    "path": "/api/fleet/engine-mode",
                    "body": {"mode": "performance", "wait": False, "reason": "action_card_test"},
                },
            },
            {
                "id": "stay_basalt",
                "label": "Stay on Quality (Basalt)",
            },
        ],
    }
    events = [
        {"type": "system", "subtype": "init", "session_id": "smoke-beta-1"},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {
                        "type": "text",
                        "text": "Ready to switch local GPU preset:\n\n```action-card\n"
                        + json.dumps(card)
                        + "\n```",
                    }
                ],
            },
        },
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


# JS contrast helper that composites semi-transparent element backgrounds over
# ancestor solid backgrounds so WCAG AA contrast checks are accurate.
_JS_CONTRAST_FN = """
function computeEffectiveContrast(el) {
  function parseRgba(str) {
    const m = /rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/.exec(str || '');
    if (!m) return [0, 0, 0, 0];
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  }
  function blend(fg, bg) {
    const a = fg[3];
    return [
      fg[0] * a + bg[0] * (1 - a),
      fg[1] * a + bg[1] * (1 - a),
      fg[2] * a + bg[2] * (1 - a),
      1,
    ];
  }
  const chain = [];
  let cur = el;
  while (cur && cur.nodeType === 1) {
    const bg = parseRgba(getComputedStyle(cur).backgroundColor);
    if (bg[3] > 0) chain.push(bg);
    if (bg[3] >= 0.999) break;
    cur = cur.parentElement;
  }
  let effBg = [18, 15, 13, 1];
  for (let i = chain.length - 1; i >= 0; i--) {
    effBg = blend(chain[i], effBg);
  }
  const fg = parseRgba(getComputedStyle(el).color);
  const effFg = fg[3] < 0.999 ? blend(fg, effBg) : fg;
  function relLum(rgb) {
    const a = [rgb[0], rgb[1], rgb[2]].map((v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
  }
  const l1 = relLum(effFg);
  const l2 = relLum(effBg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}
"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestCockpitEngineTogglePlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium verification in both Dark & Light themes."""

    def setUp(self) -> None:
        super().setUp()
        # Keep engine-mode state file strictly inside the temp sandbox.
        self.engine_state_path = self.root / "engine-mode-state.json"
        old_env = os.environ.get("WOLFEPACK_ENGINE_MODE_STATE_FILE")

        def _restore_env():
            if old_env is None:
                os.environ.pop("WOLFEPACK_ENGINE_MODE_STATE_FILE", None)
            else:
                os.environ["WOLFEPACK_ENGINE_MODE_STATE_FILE"] = old_env

        self._stack.callback(_restore_env)
        os.environ["WOLFEPACK_ENGINE_MODE_STATE_FILE"] = str(self.engine_state_path)

        # Seed smoke-beta-1 with our engine-mode action-card transcript.
        self.events_path = pathlib.Path(self.runs_dir) / "smoke-beta-1.events.jsonl"
        self.events_path.write_text(_make_engine_action_card_transcript(), encoding="utf-8")
        _server._invalidate_sessions_cache()

    def _http_get_json(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _run_theme_suite(self, theme: str) -> None:
        page_errors: list[str] = []
        console_errors: list[str] = []
        engine_posts: list[dict] = []

        # Deterministic in-memory mock state for /api/fleet/engine-mode so tests
        # never touch a real GPU or Docker daemon while verifying every UI state.
        engine_state: dict = {
            "ok": True,
            "mode": "quality",
            "state": "quality",
            "in_transition": False,
            "target_mode": None,
            "in_flight_local_pups": 0,
            "swap_hold_active": False,
            "vram_free_gib": 28.4,
            "vram_total_gib": 32.0,
            "live_health": {"basalt_online": True, "vllm_online": False},
            "last_error": None,
            "last_error_code": None,
            "rolled_back": False,
            "demo_mode": False,
        }
        poll_phase = {"step": 0}

        def _handle_engine_mode_route(route) -> None:
            req = route.request
            if req.method == "GET":
                # Advance transition deterministically on probe polls
                if engine_state["in_transition"]:
                    poll_phase["step"] += 1
                    if poll_phase["step"] == 1:
                        engine_state["state"] = "swapping_to_performance"
                        engine_state["in_flight_local_pups"] = 0
                    elif poll_phase["step"] >= 2:
                        engine_state["mode"] = "performance"
                        engine_state["state"] = "performance"
                        engine_state["in_transition"] = False
                        engine_state["target_mode"] = None
                        engine_state["vram_free_gib"] = 19.6
                        engine_state["live_health"] = {"basalt_online": False, "vllm_online": True}
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(engine_state),
                )
                return

            if req.method == "POST":
                body = json.loads(req.post_data or "{}")
                engine_posts.append(body)
                if body.get("action") == "release_hold":
                    engine_state["swap_hold_active"] = False
                    engine_state["last_error"] = None
                    engine_state["last_error_code"] = "hold_released_by_human"
                    # Mirror real engine_swap.py:962-971 payload (does NOT return last_error fields)
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "mode": engine_state["mode"],
                            "state": engine_state["state"],
                            "swap_hold_active": False,
                        }),
                    )
                    return

                target = str(body.get("mode") or "performance").lower()
                if target == "performance":
                    poll_phase["step"] = 0
                    engine_state["state"] = "draining_to_performance"
                    engine_state["target_mode"] = "performance"
                    engine_state["in_transition"] = True
                    engine_state["in_flight_local_pups"] = 2
                    route.fulfill(
                        status=202,
                        content_type="application/json",
                        body=json.dumps(dict(engine_state, accepted=True)),
                    )
                    return

                engine_state["mode"] = "quality"
                engine_state["state"] = "quality"
                engine_state["target_mode"] = None
                engine_state["in_transition"] = False
                engine_state["live_health"] = {"basalt_online": True, "vllm_online": False}
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(engine_state),
                )
                return

            route.continue_()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 860})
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

            page.route("**/api/fleet/engine-mode*", _handle_engine_mode_route)

            page.goto(self.base_url, wait_until="domcontentloaded")

            # wp-06a.22: the Performance nav item sits behind the collapsible
            # Agent Ops group in Standard mode; Power User keeps it expanded.
            page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")

            # 1. Action-card allowlist E2E in the Chat thread
            page.wait_for_selector(
                '.action-card [data-action-card-option="switch_vllm"]',
                timeout=15000,
            )
            page.click('.action-card [data-action-card-option="switch_vllm"]')
            page.wait_for_function(
                "() => Boolean(document.querySelector('.action-card.is-decided'))",
                timeout=10000,
            )
            self.assertGreaterEqual(len(engine_posts), 1, f"[{theme}] action-card must fire POST /api/fleet/engine-mode")
            self.assertEqual(engine_posts[0].get("mode"), "performance")
            self.assertEqual(engine_posts[0].get("reason"), "action_card_test")
            err_text = page.evaluate(
                "() => (document.querySelector('.action-card .action-card-error') || {}).textContent || ''"
            )
            self.assertEqual(err_text.strip(), "", f"[{theme}] action-card must not show allowlist error")

            # Reset mock to steady quality for the Cockpit & Usage toggle walkthrough
            engine_posts.clear()
            engine_state.update({
                "mode": "quality",
                "state": "quality",
                "in_transition": False,
                "target_mode": None,
                "in_flight_local_pups": 0,
                "swap_hold_active": False,
                "vram_free_gib": 28.4,
                "live_health": {"basalt_online": True, "vllm_online": False},
                "last_error": None,
                "last_error_code": None,
            })

            # 2. Navigate to Command -> Tasks & Beads Cockpit (#cockpitEngineBar)
            page.click('button.nav-tab[data-view="command"]')
            page.wait_for_selector('#cockpitEngineBar [data-engine-preset-btn="quality"]', timeout=10000)
            page.wait_for_function(
                """() => {
                  const badge = document.querySelector('#cockpitEngineBar [data-engine-transition-badge]');
                  return badge && badge.textContent.includes('Quality · Basalt (:8085)');
                }""",
                timeout=10000,
            )

            # Verify WCAG AA contrast on active Quality button & badge in Dark & Light themes
            q_contrast = page.evaluate(
                "() => {\n"
                + _JS_CONTRAST_FN
                + """
                  const btn = document.querySelector('#cockpitEngineBar [data-engine-preset-btn="quality"]');
                  const badge = document.querySelector('#cockpitEngineBar [data-engine-transition-badge]');
                  return {
                    btnContrast: computeEffectiveContrast(btn),
                    badgeContrast: computeEffectiveContrast(badge),
                    qualityPressed: btn.getAttribute('aria-pressed'),
                    perfPressed: document.querySelector('#cockpitEngineBar [data-engine-preset-btn="performance"]').getAttribute('aria-pressed'),
                  };
                }"""
            )
            self.assertEqual(q_contrast["qualityPressed"], "true")
            self.assertEqual(q_contrast["perfPressed"], "false")
            self.assertGreaterEqual(
                q_contrast["btnContrast"],
                4.5,
                f"[{theme}] active Quality button WCAG AA contrast failed: {q_contrast}",
            )
            self.assertGreaterEqual(
                q_contrast["badgeContrast"],
                4.5,
                f"[{theme}] Quality badge WCAG AA contrast failed: {q_contrast}",
            )

            # Click Performance (vLLM) -> enters Draining -> Swapping -> settles to Performance
            page.click('#cockpitEngineBar [data-engine-preset-btn="performance"]')
            page.wait_for_function(
                """() => {
                  const b = document.querySelector('#cockpitEngineBar [data-engine-transition-badge]');
                  return b && b.textContent.includes('Draining → Performance (vLLM)');
                }""",
                timeout=5000,
            )
            during_drain = page.evaluate(
                """() => ({
                  qDisabled: document.querySelector('#cockpitEngineBar [data-engine-preset-btn="quality"]').disabled,
                  pDisabled: document.querySelector('#cockpitEngineBar [data-engine-preset-btn="performance"]').disabled,
                  badgeText: document.querySelector('#cockpitEngineBar [data-engine-transition-badge]').textContent,
                })"""
            )
            self.assertTrue(during_drain["qDisabled"], f"[{theme}] buttons must disable during transition")
            self.assertTrue(during_drain["pDisabled"], f"[{theme}] buttons must disable during transition")
            self.assertIn("2 Pups", during_drain["badgeText"])

            # Wait for 1.5s transition polling to step through Swapping -> Performance steady
            page.wait_for_function(
                """() => {
                  const b = document.querySelector('#cockpitEngineBar [data-engine-transition-badge]');
                  return b && b.textContent.includes('Performance · vLLM (:8100)');
                }""",
                timeout=10000,
            )

            # Verify active Performance contrast & aria-pressed
            p_contrast = page.evaluate(
                "() => {\n"
                + _JS_CONTRAST_FN
                + """
                  const btn = document.querySelector('#cockpitEngineBar [data-engine-preset-btn="performance"]');
                  const badge = document.querySelector('#cockpitEngineBar [data-engine-transition-badge]');
                  return {
                    btnContrast: computeEffectiveContrast(btn),
                    badgeContrast: computeEffectiveContrast(badge),
                    perfPressed: btn.getAttribute('aria-pressed'),
                  };
                }"""
            )
            self.assertEqual(p_contrast["perfPressed"], "true")
            self.assertGreaterEqual(
                p_contrast["btnContrast"],
                4.5,
                f"[{theme}] active Performance button WCAG AA contrast failed: {p_contrast}",
            )
            self.assertGreaterEqual(
                p_contrast["badgeContrast"],
                4.5,
                f"[{theme}] Performance badge WCAG AA contrast failed: {p_contrast}",
            )

            # 3. Switch to Performance / Fleet view (#usageFleetEngineBar) and verify mirrored state + Release Hold
            page.click('button.command-nav-item[data-command-view="performance"]')
            page.wait_for_selector('#usageFleetEngineBar [data-engine-preset-btn="performance"]', timeout=10000)
            usage_info = page.evaluate(
                """() => ({
                  badge: document.querySelector('#usageFleetEngineBar [data-engine-transition-badge]').textContent,
                  perfPressed: document.querySelector('#usageFleetEngineBar [data-engine-preset-btn="performance"]').getAttribute('aria-pressed'),
                })"""
            )
            self.assertIn("Performance · vLLM (:8100)", usage_info["badge"])
            self.assertEqual(usage_info["perfPressed"], "true")

            # Simulate SSE swap-hold state and test Release Stuck Hold button
            engine_state["swap_hold_active"] = True
            engine_state["last_error"] = "Simulated stuck hold"
            page.evaluate(
                """() => window._onEngineModeSseEvent({
                  state: 'performance',
                  mode: 'performance',
                  swap_hold_active: true,
                  last_error: 'Simulated stuck hold',
                })"""
            )
            page.wait_for_selector('#usageFleetEngineBar [data-engine-release-hold="1"]', timeout=5000)
            hold_contrast = page.evaluate(
                "() => {\n"
                + _JS_CONTRAST_FN
                + """
                  const notice = document.querySelector('#usageFleetEngineBar [data-engine-preset-notice]');
                  const relBtn = document.querySelector('#usageFleetEngineBar [data-engine-release-hold="1"]');
                  return {
                    noticeContrast: computeEffectiveContrast(notice),
                    relBtnContrast: computeEffectiveContrast(relBtn),
                  };
                }"""
            )
            self.assertGreaterEqual(
                hold_contrast["noticeContrast"],
                4.5,
                f"[{theme}] notice WCAG AA contrast failed: {hold_contrast}",
            )
            self.assertGreaterEqual(
                hold_contrast["relBtnContrast"],
                4.5,
                f"[{theme}] Release Stuck Hold button WCAG AA contrast failed: {hold_contrast}",
            )
            page.click('#usageFleetEngineBar [data-engine-release-hold="1"]')
            page.wait_for_function(
                """() => {
                  const hasBtn = Boolean(document.querySelector('#usageFleetEngineBar [data-engine-release-hold]'));
                  const txt = (document.querySelector('#usageFleetEngineBar [data-engine-preset-notice]') || {}).textContent || '';
                  return !hasBtn && !txt.includes('Simulated stuck hold');
                }""",
                timeout=5000,
            )
            self.assertTrue(
                any(p.get("action") == "release_hold" for p in engine_posts),
                f"[{theme}] Release Stuck Hold must POST action=release_hold",
            )

            # 4. Settings toggles: #lowSpendAutoVllmToggle (real POST /api/config)
            #    and #allowDenLeadEngineSwitchToggle (real PATCH /api/fleet/policy + revert on error)
            page.click('button.nav-tab[data-view="settings"]')
            page.wait_for_selector("#lowSpendAutoVllmToggle", timeout=10000)
            page.wait_for_selector("#allowDenLeadEngineSwitchToggle", timeout=10000)

            defaults = page.evaluate(
                """() => ({
                  lowSpendAutoVllm: document.getElementById('lowSpendAutoVllmToggle').checked,
                  allowDenLead: document.getElementById('allowDenLeadEngineSwitchToggle').checked,
                })"""
            )
            self.assertTrue(defaults["lowSpendAutoVllm"], f"[{theme}] low_spend_auto_vllm must default ON")
            self.assertFalse(defaults["allowDenLead"], f"[{theme}] allow_den_lead_engine_switch must default OFF")

            # Toggle low_spend_auto_vllm OFF and verify backend persistence
            with page.expect_response(
                lambda r: r.url.endswith("/api/config") and r.request.method == "POST" and r.status == 200,
                timeout=5000,
            ):
                page.click("#lowSpendAutoVllmToggle")
            cfg_after = self._http_get_json("/api/config")
            self.assertIs(cfg_after.get("low_spend_auto_vllm"), False)

            # Toggle allow_den_lead_engine_switch ON and verify real PATCH /api/fleet/policy persistence
            with page.expect_response(
                lambda r: r.url.endswith("/api/fleet/policy") and r.request.method == "PATCH" and r.status == 200,
                timeout=5000,
            ):
                page.click("#allowDenLeadEngineSwitchToggle")
            pol_after = self._http_get_json("/api/fleet/policy")
            self.assertIs((pol_after.get("policy") or {}).get("allow_den_lead_engine_switch"), True)
            self.assertTrue(page.is_checked("#allowDenLeadEngineSwitchToggle"))

            # Simulate PATCH /api/fleet/policy 403 error -> checkbox must revert cleanly to true
            def _reject_patch(route) -> None:
                if route.request.method == "PATCH":
                    route.fulfill(
                        status=403,
                        content_type="application/json",
                        body=json.dumps({"error": "Human/CEO approval required"}),
                    )
                else:
                    route.continue_()

            page.route("**/api/fleet/policy", _reject_patch)
            page.click("#allowDenLeadEngineSwitchToggle")
            page.wait_for_function(
                """() => {
                  const cb = document.getElementById('allowDenLeadEngineSwitchToggle');
                  return cb && !cb.disabled && cb.checked === true;
                }""",
                timeout=5000,
            )

            browser.close()

        self.assertEqual(page_errors, [], f"[{theme}] unexpected pageerror(s): {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] unexpected console error(s): {console_errors}")

    def test_cockpit_engine_toggle_e2e_dark_theme(self) -> None:
        self._run_theme_suite("dark")

    def test_cockpit_engine_toggle_e2e_light_theme(self) -> None:
        self._run_theme_suite("light")


if __name__ == "__main__":
    unittest.main()
