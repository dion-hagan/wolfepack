#!/usr/bin/env python3
"""Hermetic tests for the Fleet Capacity Phase 2 UI (Bead wp-4yc.3).

The shared What-If Playground UI lives in packages/wolfeden/index.html as four
sliced regions, each fenced by its own wp-4yc.3 marker comment:

1. A CSS block (dark-obsidian/amber fleet strip, usage subcards, the
   slide-over drawer panel and its light-theme parity overrides).
2. HTML anchors: the #beadsFleetStrip strip on the Tasks & Beads Cockpit, the
   #usageFleetPanel GPU/Basalt concurrency card in Usage, and the
   #fleetWhatIfDrawer slide-over with all Pass 1 / Pass 2 controls.
3. Pure JS helpers (fleetSafeStr/Num, formatFleetDuration/Usd, fleetPaceMeta,
   computeFleetSpilloverState, buildFleetSimulatePayload, buildFleetQuotePayload,
   collectFleetOpenEpics) and the four renderers
   (renderBeadsFleetStripHtml, renderUsageFleetPanelHtml, renderWhatIfPass1Html,
   renderWhatIfPass2Html) plus the createFleetWhatIfController state machine.
4. Browser wiring: the window._wolfedenFleetUiHelpers export, the
   fetch/poll hooks and the strictly read-only fetch surface (GET snapshot,
   pace and policy; POST simulate and quote; never PATCH/PUT/DELETE).

Covers:
1. Static invariants: file hygiene (UTF-8, no BOM, LF), ``node --check`` over
   every inline script, the CSS block with light-theme parity, the HTML
   anchors in document order, the marker comments, the integration hooks and
   the read-only fetch invariant.
2. Live Node.js execution of the helpers + renderers extracted verbatim from
   index.html (only ``esc()`` in scope): hostile-input formatting, the
   spillover state machine, payload builders matching the fleet_planner
   contract, all four renderers against rich/sparse/hostile snapshots, and an
   XSS escaping audit across every renderer field.
3. The controller state machine under a mocked fetch and fake timers: entry
   points, debounce coalescing, stale-response guards, and the read-only
   Apply-recommended path.
4. An end-to-end round trip through the real ``fleet_planner`` engine via
   ``FleetPlannerService`` with injected adapters (demo/read-only mode): every
   payload the UI builders emit simulates and quotes with ``ok: True`` /
   ``read_only: True`` and renders as valid HTML in all four renderers.

All state is sandboxed by tests._isolation.install_test_sandbox(); the Node
runners live in per-test TemporaryDirectories. The live ~/.claude,
~/.wolfepack and ~/.gemini are never read or written and no server is
started.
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

import fleet_planner as fp  # noqa: E402


# Exact marker strings fence every slice of the wp-4yc.3 UI in index.html.
MARKER_CSS = "/* Fleet Capacity Phase 2 UI (wp-4yc.3) */"
MARKER_CSS_END = "/* End Fleet Capacity Phase 2 UI (wp-4yc.3) */"
MARKER_HELPERS = "// --- Fleet Capacity Phase 2 UI helpers (wp-4yc.3) ---"
MARKER_HELPERS_END = "// --- End Fleet Capacity Phase 2 UI helpers (wp-4yc.3) ---"
MARKER_WIRING = "// --- Browser wiring for Fleet Capacity Phase 2 UI (wp-4yc.3) ---"
MARKER_WIRING_END = "// --- End Browser wiring for Fleet Capacity Phase 2 UI (wp-4yc.3) ---"

# The 17 pure helpers + renderers exported for tests and other panes.
HELPER_EXPORT_NAMES = [
    "FLEET_SAFE_BASALT_CAP",
    "FLEET_DEFAULT_SPILLOVER_MODEL",
    "fleetSafeStr",
    "fleetSafeNum",
    "formatFleetDuration",
    "formatFleetUsd",
    "fleetPaceMeta",
    "computeFleetSpilloverState",
    "buildFleetSimulatePayload",
    "buildFleetQuotePayload",
    "collectFleetOpenEpics",
    "renderBeadsFleetStripHtml",
    "renderUsageFleetPanelHtml",
    "renderWhatIfPass1Html",
    "renderWhatIfPass2Html",
    "formatFleetQuoteSummaryText",
    "createFleetWhatIfController",
]


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# ---------------------------------------------------------------------------
# Shared fixture snapshots for the renderers (mirrors the fleet_planner shapes)
# ---------------------------------------------------------------------------

_HOSTILES = [
    '<script>alert(1)</script>',
    '<img src=x onerror=alert(1)>',
    '" onmouseover="alert(1)',
    "'> <svg/onload=alert(1)>",
]

# A rich snapshot with every top-level section the renderers consume.
SNAPSHOT_RICH = {
    "ok": True,
    "generated_at": "2026-12-19T00:00:00Z",
    "seats": {
        "active_total": 9, "total": 9, "max_total_seats": 15,
        "active_alphas": 1, "active_betas": 3, "active_pups": 4,
        "active_reviewers": 1, "available_seats": 6,
    },
    "workers": {
        "active_workers": 5,
        "active_basalt_pups": 4,
        "active_vllm_pups": 1,
        "basalt_slot_cap": 4,
        "basalt_slots_available": 0,
        "basalt_online": True,
        "kv_thrash_risk": False,
        "active_spillover_pups": 2,
        "spillover_pups": 2,
        "queued_pups": 0,
        "spillover_model": "qwen4",
        "spillover_chain": ["qwen4", "deepseek", "glm"],
        "allow_openrouter_spillover": True,
    },
    "quota": {
        "pack_id": "neon", "pack_name": "Neon",
        "pace_status": "tight", "used_pct": 81.5,
        "days_to_100pct": 2.4, "days_to_reset": 3.9,
    },
    "backlog": {
        "beads_available": True, "projects_count": 2,
        "open": 7, "in_progress": 3, "ready": 5, "blocked": 2, "closed": 9,
        "epic_count": 2,
    },
    "warnings": [
        {"code": "quota_tight", "severity": "warn", "message": "Quota runway is tight on Neon."},
        {"code": "quota_tight", "severity": "warn", "message": "Quota runway is tight on Neon."},
    ],
    "projects": [
        {
            "project_id": "proj_alpha", "name": "Alpha Repo", "lead_status": "running",
            "open_count": 3, "epic_count": 1,
            "open_epics": [
                {"id": "epic-1", "title": "Fleet UI epic", "status": "open",
                 "priority": 3, "open_children": 4, "total_children": 6},
            ],
        },
        {
            "project_id": "proj_beta", "name": "Beta Repo", "lead_status": "offline",
            "open_count": 2, "epic_count": 1,
            "open_epics": [
                {"id": "epic-2", "title": "Dispatch epic", "status": "open",
                 "priority": 1, "open_children": 2, "total_children": 3},
            ],
        },
    ],
}

PACE_RICH = {
    "active_pack_id": "neon",
    "effective_low_spend": True,
    "packs": [
        {"pack_id": "neon", "pack_name": "Neon", "is_active": True,
         "pace_status": "tight", "used_pct": 81.5, "burn_rate_pct_per_day": 28.2,
         "days_to_100pct": 2.4, "days_to_reset": 3.9,
         "recommended_beta_cap": 3, "conservative_beta_cap": 2,
         "observed_active_betas": 2},
        {"pack_id": "claude-main", "pack_name": "Claude Main", "is_active": False,
         "pace_status": "sustainable", "used_pct": 12.0, "burn_rate_pct_per_day": 3.0,
         "days_to_100pct": 29.3, "days_to_reset": 6.0,
         "recommended_beta_cap": 4, "conservative_beta_cap": 3,
         "observed_active_betas": 1},
    ],
    "warnings": [],
    "failover_recommended": True,
    "recommended_failover_pack": {"id": "claude-main", "name": "Claude Main"},
}

# A realistic two-pass simulate result (pass1/pass2 keys as fleet_planner emits).
SIM_RICH = {
    "ok": True,
    "read_only": True,
    "scenario": {"beta_count": 3, "total_pups": 6, "bead_count": 12, "basalt_cap": 4},
    "pass1_capacity": {
        "stalled": False,
        "bead_count": 12,
        "desired_pups": 6,
        "worker_split": {
            "basalt_pups": 4, "spillover_pups": 2, "queued_pups": 0,
            "desired_pups": 6, "spillover_model": "qwen4",
        },
        "beads_per_hour": 8.49,
        "estimated_clear_hours": 1.41,
        "estimated_clear_days": 0.06,
        "spillover_beads": 4.0,
        "estimated_spillover_usd": 0.048,
        "local_basalt_usd": 0.0,
        "kv_factor": 1.0,
    },
    "pass2_quota_runway": {
        "pace_status": "tight",
        "projected_pace_status": "sustainable",
        "current_burn_rate_pct_per_day": 28.2,
        "projected_burn_pct_per_day": 28.5,
        "projected_days_to_100pct": 3.51,
        "days_to_reset": 3.9,
        "projected_clear_quota_delta_pct": 0.3,
        "projected_horizon_quota_delta_pct": 0.31,
        "has_quota_cap": True,
    },
    "warnings": [
        {"code": "basalt_spillover_active", "severity": "info",
         "message": "2 Pup(s) ride OpenRouter qwen4 spillover."},
    ],
    "bottlenecks": [],
    "recommended_settings": {
        "basalt_cap": 4, "beta_count": 3, "allow_openrouter_spillover": True,
        "spillover_model": "qwen4",
        "rationale": "Keep Basalt at the safe 4-slot cap and let overflow ride spillover.",
    },
    "summary": "Clearing 12 bead(s) with 3 Beta(s) and 6 effective Pup(s) takes ~1.41 h.",
}

QUOTE_RICH = {
    "ok": True,
    "read_only": True,
    "work_size": "epic",
    "bead_count": 12,
    "est_pups": 6,
    "target_project": "proj_alpha",
    "pack_id": "neon",
    "priority": 2,
    "recommended_action": "dispatch",
    "rationale": "Dispatch now: 12 bead(s) with ~6 Pup(s) fits current capacity.",
    "projected_eta_hours": 1.41,
    "projected_cost_usd": 0.048,
    "projected_quota_delta_pct": 0.3,
    "worker_split": {"basalt_pups": 4, "spillover_pups": 2, "queued_pups": 0},
    "guardrails_triggered": [
        {"code": "basalt_spillover_active", "severity": "info",
         "message": "the #5+ Pup rides OpenRouter qwen4"},
    ],
    "snapshot_summary": {"active_total": 9, "basalt_slot_cap": 4},
}

POLICY_RICH = {
    "ok": True,
    "policy": {
        "basalt_pup_cap": 4,
        "allow_openrouter_spillover": True,
        "spillover_model": "qwen4",
        "spillover_chain": ["qwen4", "deepseek", "glm"],
        "target_beta_cap": 3,
        "max_total_seats": 15,
        "max_pups_per_beta": 2,
        "tight_headroom_ratio": 1.15,
    },
}


def _hostile_snapshot(base: dict) -> dict:
    """Every free-text field of the rich snapshot replaced by a hostile payload."""
    snap = json.loads(json.dumps(base))
    for proj in snap["projects"]:
        proj["name"] = _HOSTILES[0]
        for ep in proj["open_epics"]:
            ep["id"] = _HOSTILES[1]
            ep["title"] = _HOSTILES[2]
    snap["quota"]["pack_name"] = _HOSTILES[3]
    snap["warnings"] = [
        {"code": _HOSTILES[0], "severity": "warn", "message": _HOSTILES[1]},
    ]
    return snap


_UNESCAPED_RES = [
    re.compile(r"<script", re.I),
    re.compile(r"onerror\s*=", re.I),
    re.compile(r"onload\s*=", re.I),
    re.compile(r"onmouseover\s*=", re.I),
    re.compile(r"\[object Object\]"),
]


def _assert_no_unescaped(html_out: str) -> None:
    for rx in _UNESCAPED_RES:
        self_fail = rx.search(html_out)
        assert self_fail is None, "unescaped %r leaked into output: %r" % (
            rx.pattern, self_fail.group(0) if self_fail else "",
        )


# ---------------------------------------------------------------------------
# Shared Node.js mock plumbing appended after the extracted helper block
# ---------------------------------------------------------------------------

_JS_MOCKS = r'''
function deepEqual(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}
const RICH_SNAPSHOT = __RICH_SNAPSHOT__;
const RICH_PACE = __RICH_PACE__;
const RICH_SIM = __RICH_SIM__;
const RICH_QUOTE = __RICH_QUOTE__;
const RICH_POLICY = __RICH_POLICY__;
'''


def _js_mocks() -> str:
    def enc(obj):
        return json.dumps(obj, ensure_ascii=False)
    return (_JS_MOCKS
            .replace("__RICH_SNAPSHOT__", enc(SNAPSHOT_RICH))
            .replace("__RICH_PACE__", enc(PACE_RICH))
            .replace("__RICH_SIM__", enc(SIM_RICH))
            .replace("__RICH_QUOTE__", enc(QUOTE_RICH))
            .replace("__RICH_POLICY__", enc(POLICY_RICH)))


_JS_FMT = r'''
const assert = require("assert");
// --- hostile-input formatting -------------------------------------------------
assert.strictEqual(fleetSafeStr(null), "");
assert.strictEqual(fleetSafeStr(undefined), "");
assert.strictEqual(fleetSafeStr(5), "5");
assert.strictEqual(fleetSafeStr(" s "), " s ");
assert.strictEqual(fleetSafeStr(true), "true");
assert.strictEqual(fleetSafeStr(false), "false");
assert.strictEqual(fleetSafeStr(NaN), "");
assert.strictEqual(fleetSafeStr(Infinity), "");
assert.strictEqual(fleetSafeStr({toString: 1}), "");
assert.strictEqual(fleetSafeStr({valueOf: 1}), "");
assert.strictEqual(fleetSafeStr({toString: "evil"}), "");
assert.strictEqual(fleetSafeStr([]), "");
// zero throws, zero [object Object]
const hostileObjs = [null, undefined, NaN, Infinity, true, false,
  {toString: 1}, {valueOf: 1}, {toString: "x"}, [], {}, Symbol ? 0 : 0];
for (const h of hostileObjs) {
  assert.strictEqual(typeof fleetSafeStr(h), "string");
  assert.ok(!String(fleetSafeStr(h)).includes("[object Object]"));
}
assert.strictEqual(fleetSafeNum(6, 0), 6);
assert.strictEqual(fleetSafeNum("7", 0), 7);
assert.strictEqual(fleetSafeNum(" 8 ", 0), 8);
assert.strictEqual(fleetSafeNum(null, 3), 3);
assert.strictEqual(fleetSafeNum(undefined, 3), 3);
assert.strictEqual(fleetSafeNum(NaN, 3), 3);
assert.strictEqual(fleetSafeNum(Infinity, 3), 3);
assert.strictEqual(fleetSafeNum(true, 3), 3);        // booleans rejected
assert.strictEqual(fleetSafeNum(false, 3), 3);
assert.strictEqual(fleetSafeNum({}, 3), 3);           // hostile objects
assert.strictEqual(fleetSafeNum({valueOf: () => 9}, 3), 3);
assert.strictEqual(fleetSafeNum("not-a-num", 3), 3);
assert.strictEqual(fleetSafeNum("12abc", 3), 3);
assert.strictEqual(formatFleetDuration(0), "0m");
assert.strictEqual(formatFleetDuration(-2), "0m");
assert.strictEqual(formatFleetDuration(0.4), "24m");
assert.strictEqual(formatFleetDuration(1.41), "1.4h");
assert.strictEqual(formatFleetDuration(30), "1.3d (30.0h)");
assert.strictEqual(formatFleetDuration(null), "—");
assert.strictEqual(formatFleetDuration(undefined), "—");
assert.strictEqual(formatFleetDuration(NaN), "—");
assert.strictEqual(formatFleetDuration("junk"), "—");
assert.strictEqual(formatFleetDuration(Infinity), "—");
assert.strictEqual(formatFleetUsd(0), "$0.00");
assert.strictEqual(formatFleetUsd(-5), "$0.00");
assert.strictEqual(formatFleetUsd(null), "$0.00");
assert.strictEqual(formatFleetUsd(0.005), "$0.0050");
assert.strictEqual(formatFleetUsd(0.5), "$0.500");
assert.strictEqual(formatFleetUsd(1.5), "$1.50");
assert.strictEqual(formatFleetUsd("junk"), "$0.00");
assert.deepStrictEqual(fleetPaceMeta("sustainable"), {label: "Sustainable", tone: "green"});
assert.deepStrictEqual(fleetPaceMeta("TIGHT"), {label: "Tight", tone: "amber"});
assert.deepStrictEqual(fleetPaceMeta("overshooting"), {label: "Overshooting", tone: "red"});
assert.deepStrictEqual(fleetPaceMeta("exhausted"), {label: "Exhausted", tone: "red"});
assert.deepStrictEqual(fleetPaceMeta(null), {label: "Unknown", tone: "muted"});
assert.deepStrictEqual(fleetPaceMeta(42), {label: "Unknown", tone: "muted"});
console.log("FLEET_FMT_OK");
'''

_JS_SPILL = r'''
const assert = require("assert");
// --- computeFleetSpilloverState truth table -----------------------------------
let s = computeFleetSpilloverState(3, 4, true, true, "qwen4");
assert.strictEqual(s.desired, 3);
assert.strictEqual(s.basaltPups, 3);
assert.strictEqual(s.spilloverPups, 0);
assert.strictEqual(s.queuedPups, 0);
assert.strictEqual(s.spilloverActive, false);
assert.strictEqual(s.kvThrashRisk, false);
assert.strictEqual(s.badgeTone, "green");

s = computeFleetSpilloverState(6, 4, true, true, "qwen4");
assert.strictEqual(s.basaltPups, 4);
assert.strictEqual(s.spilloverPups, 2);
assert.strictEqual(s.spilloverActive, true);
assert.strictEqual(s.spilloverTriggeredByCap, true);
assert.strictEqual(s.kvThrashRisk, false);
assert.strictEqual(s.badgeTone, "amber");
assert.ok(s.badgeText.includes("Pup #5+"), s.badgeText);
assert.ok(s.badgeText.includes("qwen4"), s.badgeText);
assert.ok(s.badgeText.includes("+2"), s.badgeText);

s = computeFleetSpilloverState(6, 4, false, true, "qwen4");
assert.strictEqual(s.basaltPups, 4);
assert.strictEqual(s.spilloverPups, 0);
assert.strictEqual(s.queuedPups, 2);
assert.strictEqual(s.badgeTone, "amber");
assert.ok(s.badgeText.includes("Spillover off"), s.badgeText);

s = computeFleetSpilloverState(6, 6, true, true, "qwen4");
assert.strictEqual(s.kvThrashRisk, true);
assert.strictEqual(s.badgeTone, "red");
assert.ok(s.badgeText.includes("KV Thrash"), s.badgeText);

s = computeFleetSpilloverState(3, 4, true, false, "qwen4");
assert.strictEqual(s.basaltPups, 0);
assert.strictEqual(s.spilloverPups, 3);
assert.strictEqual(s.badgeTone, "amber");  // spillover branch wins over the offline note
assert.ok(s.badgeText.includes("qwen4"), s.badgeText);

// hostile inputs never throw and coerce safely
s = computeFleetSpilloverState(null, null, null, null, null);
assert.strictEqual(s.desired, 0);
assert.strictEqual(s.basaltCap, 4);
assert.strictEqual(s.badgeTone, "green");
s = computeFleetSpilloverState("junk", "junk", false, false, {toString: 1});
assert.strictEqual(s.desired, 0);
assert.strictEqual(s.spilloverModel, "helium");
console.log("FLEET_SPILL_OK");
'''

_JS_PAYLOADS = r'''
const assert = require("assert");
const fs = require("fs");
// --- payload builders emit only keys the backend contract accepts -------------
const simForm = {
  beta_count: 3, total_pups: 6, basalt_cap: 4,
  allow_openrouter_spillover: true, spillover_model: "qwen4",
  bead_count: 12, pack_id: "neon", project_id: "proj_alpha",
  basalt_online: true, avg_hours_per_bead: 0.65, horizon_hours: 24,
  work_size: "epic",               // unknown key, must be dropped
  priority: 2,                     // unknown key, must be dropped
  est_pups: 9,                     // unknown key, must be dropped
  off_peak: true,                  // deprecated key, must be dropped
  toString: "hostile",
};
const simPayload = buildFleetSimulatePayload(simForm);
assert.strictEqual(simPayload.bead_count, 12);
assert.ok(!("target_epics" in simPayload), "custom mode must not send target_epics");
assert.ok(!("work_size" in simPayload));
assert.ok(!("priority" in simPayload));
assert.ok(!("est_pups" in simPayload));
assert.ok(!("off_peak" in simPayload), "deprecated off_peak must not be emitted");

const epicForm = Object.assign({}, simForm, {
  target_epic_id: "epic-1", bead_count: 999,
});
const epicPayload = buildFleetSimulatePayload(epicForm);
assert.deepStrictEqual(epicPayload.target_epics, ["epic-1"]);
assert.ok(!("bead_count" in epicPayload), "epic mode must not send bead_count");

const quoteForm = {
  work_size: "EPIC", bead_count: 12, est_pups: 6, priority: 2,
  target_project: "proj_alpha", pack_id: "neon",
  off_peak_eligible: true,
  junk_key: "dropped",
};
const quotePayload = buildFleetQuotePayload(quoteForm);
assert.strictEqual(quotePayload.work_size, "epic");
assert.ok(!("junk_key" in quotePayload));
assert.ok(!("off_peak_eligible" in quotePayload), "deprecated off_peak_eligible must not be emitted");
// invalid work size falls back to "task"
assert.strictEqual(buildFleetQuotePayload({work_size: "bogus"}).work_size, "task");
assert.strictEqual(buildFleetQuotePayload({}).work_size, "task");

// Round-trip through the real backend contract (injected by the Python side).
const contract = JSON.parse(fs.readFileSync("__CONTRACT_PATH__", "utf8"));
assert.ok(contract.simulate_ok, contract.simulate_error || "simulate failed");
assert.ok(contract.quote_ok, contract.quote_error || "quote failed");
assert.strictEqual(contract.sim_read_only, true);
assert.strictEqual(contract.quote_read_only, true);
console.log("FLEET_PAYLOADS_OK");
'''


class TestFleetUiStaticAndSyntax(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_index_html_encoding_and_hygiene(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"), "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_node_check_all_inline_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        joined = _extract_inline_js(self.html)
        self.assertTrue(joined.strip(), "no inline <script> blocks found in index.html")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            js_path = pathlib.Path(tmpdir) / "index_inline_wp_4yc3.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)
        self.assertEqual(proc.stderr.strip(), "", "node --check stderr not empty")

    def test_css_block_and_light_theme_parity(self) -> None:
        self.assertIn(MARKER_CSS, self.html)
        self.assertIn(MARKER_CSS_END, self.html)
        css_at = self.html.index(MARKER_CSS)
        css_end_at = self.html.index(MARKER_CSS_END)
        self.assertLess(css_at, css_end_at)
        section = self.html[css_at:css_end_at]
        for frag in (
            ".fleet-beads-strip {",
            ".fleet-usage-card {",
            ".fleet-drawer-panel {",
            ".fleet-slot-seg {",
            ".fleet-safety-badge {",
            ".fleet-strip-metrics {",
            ".fleet-chip {",
            ".fleet-spillover-badge {",
            ".fleet-whatif-btn {",
            ".fleet-subcard {",
            ".fleet-epic-row {",
            ".fleet-pack-runway-row {",
            ".fleet-kpi-box {",
            ".fleet-split-bar {",
            ".fleet-quote-action-pill {",
            ".fleet-policy-row {",
            ".fleet-rec-mix-card {",
        ):
            self.assertIn(frag, section, "missing CSS rule in wp-4yc.3 block: %s" % frag)
        # Responsive breakpoints live inside the block.
        self.assertIn("@media (max-width: 900px)", section)
        self.assertIn("@media (max-width: 560px)", section)
        # Light-theme parity: every one of the three anchors must appear.
        for anchor in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            self.assertIn(anchor, section, "light-theme anchor missing: %s" % anchor)
        # And the three representative selectors are covered by all three anchors.
        for sel in (
            ".fleet-beads-strip", ".fleet-usage-card", ".fleet-drawer-panel",
            ".fleet-slot-seg", ".fleet-safety-badge",
        ):
            for anchor in (':root[data-theme="light"]', "body.theme-light", "body.light"):
                self.assertRegex(
                    section, re.escape(anchor) + r"\s+" + re.escape(sel),
                    "selector %s lacks a %s light override" % (sel, anchor),
                )

    def test_html_anchors_and_read_only_badge(self) -> None:
        html = self.html
        # Strip order: fleet strip (and its opener) before the initiative bar.
        strip_at = html.index('id="beadsFleetStrip"')
        btn_at = html.index('id="beadsFleetWhatIfBtn"')
        init_at = html.index('id="beadsInitiativeBar"')
        self.assertLess(strip_at, btn_at)
        self.assertLess(btn_at, init_at)
        self.assertIn('data-open-fleet-whatif="beads"', html[strip_at:init_at])
        # Usage order: the fleet panel (and its controls) before the analytics card.
        panel_at = html.index('id="usageFleetPanel"')
        pill_at = html.index('id="usageFleetStatusPill"')
        body_at = html.index('id="usageFleetBody"')
        ubtn_at = html.index('id="usageFleetWhatIfBtn"')
        analytics_at = html.index('id="packAnalyticsCard"')
        self.assertLess(panel_at, pill_at)
        self.assertLess(pill_at, body_at)
        self.assertLess(ubtn_at, analytics_at)
        self.assertIn('data-open-fleet-whatif="usage"', html[panel_at:analytics_at])
        # Drawer: after the html-report modal, before the first <script> tag.
        modal_at = html.index('id="htmlReportModal"')
        drawer_at = html.index('id="fleetWhatIfDrawer"')
        script_at = html.index("<script>", drawer_at)
        self.assertLess(modal_at, drawer_at)
        self.assertLess(drawer_at, script_at)
        # Every Pass 1 control id exists.
        for cid in (
            "fleetWhatIfCloseBtn", "fleetWhatIfReadOnlyBanner", "fleetSimPack",
            "fleetSimBetas", "fleetSimTotalPups", "fleetSimBasaltCap",
            "fleetSimSpilloverToggle", "fleetSimSpilloverModel",
            "fleetSimEpicSelect", "fleetSimBeadCount", "fleetSimSpilloverBadge",
            "fleetSimBasaltWarn", "fleetWhatIfPass1Results",
        ):
            self.assertIn('id="%s"' % cid, html, "missing drawer id: %s" % cid)
        # Every Pass 2 control id exists.
        for cid in (
            "fleetQuoteWorkSize", "fleetQuotePriority",
            "fleetQuoteRefreshBtn", "fleetWhatIfPass2Results",
        ):
            self.assertIn('id="%s"' % cid, html, "missing pass-2 id: %s" % cid)
        # Synthetic off-peak controls, CSS, and labels must stay removed.
        for removed in (
            "fleetSimOffPeak", "fleetQuoteOffPeakEligible",
            "Schedule Off-Peak", "act-off-peak",
        ):
            self.assertNotIn(removed, html, "synthetic off-peak artifact remained: %s" % removed)
        # The read-only preview badge names the confirm phase and its read-only promise.
        banner = html[html.index('id="fleetWhatIfReadOnlyBanner"'):]
        banner = banner[:banner.index("</div>")]
        self.assertIn("wp-4yc.4", banner)
        self.assertIn("Read-Only", banner)

    def test_js_markers_wiring_and_read_only_invariant(self) -> None:
        html = self.html
        # a. All four marker comments appear exactly once, in order.
        for marker in (MARKER_HELPERS, MARKER_HELPERS_END, MARKER_WIRING, MARKER_WIRING_END):
            self.assertEqual(html.count(marker), 1, "marker not unique: %s" % marker)
        h0 = html.index(MARKER_HELPERS)
        h1 = html.index(MARKER_HELPERS_END)
        w0 = html.index(MARKER_WIRING)
        w1 = html.index(MARKER_WIRING_END)
        self.assertLess(h0, h1)
        self.assertLess(h1, w0)
        self.assertLess(w0, w1)
        # b. Integration hooks: fetchUsage, Escape, tasks-view, project change,
        #    the two board controls and the periodic poll.
        self.assertIn("if (window._fetchUsageFleetPanel) window._fetchUsageFleetPanel();", html)
        self.assertIn("if (window._closeFleetWhatIfDrawer && window._closeFleetWhatIfDrawer()) return;", html)
        self.assertEqual(
            html.count("if (window._fetchBeadsFleetStrip) window._fetchBeadsFleetStrip();"), 3,
            "the bare strip hook must be wired from beadsProjectSelect, refreshBeadsBtn "
            "and _onTasksViewOpened",
        )
        # ...and 2 more from _onActiveProjectChanged and the 10-tick poll,
        # both gated on the tasks view.
        self.assertEqual(
            html.count('if (state.view === "tasks" && window._fetchBeadsFleetStrip) window._fetchBeadsFleetStrip();'), 2,
            "the tasks-view-gated strip hook must be wired from _onActiveProjectChanged "
            "and the 10-tick poll",
        )
        # c. All 17 helpers exported.
        export_at = html.index("window._wolfedenFleetUiHelpers = {")
        export_end = html.index("};", export_at)
        export_block = html[export_at:export_end]
        for name in HELPER_EXPORT_NAMES:
            self.assertRegex(export_block, re.escape(name) + r"\s*:", "helper not exported: %s" % name)
        # d. Strictly read-only fetch surface across both wp-4yc.3 blocks.
        fleet_code = html[h1:w1] + html[h0:h1]
        self.assertNotIn("PATCH", fleet_code)
        self.assertNotIn("PUT", fleet_code)
        self.assertNotIn("DELETE", fleet_code)
        self.assertNotIn("/api/fleet/policy".upper() + "PATCH", fleet_code)
        self.assertIn('"/api/fleet/snapshot"', html[h0:w1])
        self.assertIn('"/api/fleet/pace"', html[h0:w1])
        self.assertIn('"/api/fleet/policy"', html[h0:w1])
        self.assertIn('"/api/fleet/simulate"', html[h0:w1])
        self.assertIn('"/api/fleet/quote"', html[h0:w1])
        for url in ('"/api/fleet/simulate"', '"/api/fleet/quote"', '"/api/fleet/snapshot"', '"/api/fleet/policy"'):
            # Every fleet route inside the wp-4yc.3 What-If block is fetched with GET or POST, never PATCH/PUT/DELETE
            # (Settings -> allow_den_lead_engine_switch uses PATCH /api/fleet/policy in the wp-vvg.3 block).
            for m in re.finditer(re.escape(url), fleet_code):
                ctx = fleet_code[max(0, m.start() - 200):m.end() + 200]
                self.assertNotIn('"PATCH"', ctx)
                self.assertNotIn('"PUT"', ctx)
                self.assertNotIn('"DELETE"', ctx)


class TestFleetUiPureHelpersAndRenderers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        for marker in (MARKER_HELPERS, MARKER_HELPERS_END, MARKER_WIRING):
            if marker not in cls.html:
                raise AssertionError("index.html no longer contains %r" % marker)
        # a. esc() only: the pure helper block is designed to need nothing else.
        esc_start = cls.html.index("function esc(str) {")
        esc_end = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.esc_src = cls.html[esc_start:esc_end]
        assert "function esc(str) {" in cls.esc_src and cls.esc_src.rstrip().endswith("}")

        # b. The whole pure-helper slice, verbatim.
        h0 = cls.html.index(MARKER_HELPERS)
        h1 = cls.html.index(MARKER_HELPERS_END)
        cls.helpers_src = cls.html[h0:h1]
        assert "function createFleetWhatIfController(deps) {" in cls.helpers_src, (
            "the helper slice must include createFleetWhatIfController()"
        )
        cls.helper_block = "\n".join((cls.esc_src, cls.helpers_src, _js_mocks()))

    def _run_js(self, js_block: str, ok_marker: str, runner_name: str, contract: dict | None = None) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = self.helper_block + "\n" + js_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            tmp = pathlib.Path(tmpdir)
            runner = tmp / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            if contract is not None:
                cpath = tmp / "contract.json"
                cpath.write_text(json.dumps(contract), encoding="utf-8", newline="\n")
                harness_txt = runner.read_text(encoding="utf-8")
                runner.write_text(
                    harness_txt.replace("__CONTRACT_PATH__", str(cpath).replace("\\", "/")),
                    encoding="utf-8", newline="\n",
                )
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS unit test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)
        return proc.stdout

    def test_formatting_and_safe_coercion(self) -> None:
        self._run_js(_JS_FMT, "FLEET_FMT_OK", "run_fleet_fmt.js")

    def test_spillover_state_and_gt4_badge(self) -> None:
        self._run_js(_JS_SPILL, "FLEET_SPILL_OK", "run_fleet_spill.js")

    def test_payload_builders_match_backend_contract(self) -> None:
        # Build the exact payloads the Node builders emit (re-implemented here via
        # the same fixture forms), then assert they satisfy fleet_planner's key
        # contract and round-trip with ok/read_only True.
        sim_payload = {
            "beta_count": 3, "total_pups": 6, "basalt_cap": 4,
            "allow_openrouter_spillover": True, "spillover_model": "qwen4",
            "bead_count": 12,
            "pack_id": "neon", "project_id": "proj_alpha",
            "basalt_online": True, "avg_hours_per_bead": 0.65, "horizon_hours": 24,
        }
        epic_payload = dict(sim_payload, target_epics=["epic-1"])
        epic_payload.pop("bead_count")
        quote_payload = {
            "work_size": "epic", "bead_count": 12, "est_pups": 6,
            "priority": 2,
            "target_project": "proj_alpha", "pack_id": "neon",
        }
        for payload in (sim_payload, epic_payload):
            self.assertFalse(set(payload) - fp._SCENARIO_KEYS, "unknown scenario keys: %r" % (set(payload) - fp._SCENARIO_KEYS))
            self.assertFalse("bead_count" in payload and "target_epics" in payload)
        self.assertFalse(set(quote_payload) - fp._QUOTE_KEYS, "unknown quote keys: %r" % (set(quote_payload) - fp._QUOTE_KEYS))
        # The builders themselves round-trip in Node and the Python side proves
        # the backend accepts them.
        contract = {
            "simulate_ok": False, "simulate_error": "",
            "quote_ok": False, "quote_error": "",
            "sim_read_only": None, "quote_read_only": None,
        }
        try:
            sim_res = fp.simulate_fleet_scenario(sim_payload, snapshot=self._demo_snapshot(), now_epoch=1_760_000_000.0)
            contract["simulate_ok"] = bool(sim_res.get("ok"))
            contract["sim_read_only"] = sim_res.get("read_only")
            contract["simulate_error"] = json.dumps(sim_res.get("summary", ""))[:200]
            quote_res = fp.build_fleet_quote(quote_payload, snapshot=self._demo_snapshot(), now_epoch=1_760_000_000.0)
            contract["quote_ok"] = bool(quote_res.get("ok"))
            contract["quote_read_only"] = quote_res.get("read_only")
            contract["quote_error"] = json.dumps(quote_res.get("rationale", ""))[:200]
        except Exception as exc:  # surface the failure inside the JS assertions
            contract["simulate_error"] = repr(exc)
            contract["quote_error"] = repr(exc)
        self._run_js(_JS_PAYLOADS, "FLEET_PAYLOADS_OK", "run_fleet_payloads.js", contract=contract)
        # And directly in Python: ok + read_only on both routes.
        sim_res = fp.simulate_fleet_scenario(sim_payload, snapshot=self._demo_snapshot(), now_epoch=1_760_000_000.0)
        self.assertIs(sim_res["ok"], True)
        self.assertIs(sim_res["read_only"], True)
        quote_res = fp.build_fleet_quote(quote_payload, snapshot=self._demo_snapshot(), now_epoch=1_760_000_000.0)
        self.assertIs(quote_res["ok"], True)
        self.assertIs(quote_res["read_only"], True)

    # -- snapshot fixture shared by renderer / round-trip tests ------------------

    def _demo_snapshot(self) -> dict:
        sessions = [
            {"id": "thr-a", "role": "alpha", "status": "running", "provider_id": "claude"},
            {"id": "b1", "role": "beta", "status": "running", "provider_id": "claude", "project_id": "proj_alpha"},
            {"id": "b2", "role": "beta", "status": "running", "provider_id": "claude"},
            {"id": "p1", "role": "pup", "status": "running", "provider_id": "local-basalt",
             "model": "qwen4-35b-a3b-nvfp4", "cwd": str(ROOT)},
        ]
        guard = {
            "active_pack": {"id": "neon", "name": "Neon", "platform": "antigravity"},
            "priority_chain": [{
                "pack_id": "neon", "pack_name": "Neon", "platform": "antigravity",
                "priority": 1, "is_active": True, "is_primary": True, "enabled": True,
                "healthy": True, "exhausted": False, "seven_day_pct": 81.5,
                "burn_rate_pct_per_day": 28.2, "days_to_reset": 3.9,
                "has_quota_cap": True,
            }],
            "effective_low_spend": False,
        }
        projects = [{
            "id": "proj_alpha", "slug": "alpha-repo", "name": "Alpha Repo",
            "cwd": str(ROOT), "lead_thread_id": "",
            "open_epics": [{
                "id": "epic-1", "title": "Fleet UI epic", "status": "open",
                "priority": 3, "open_children": 4, "total_children": 6,
            }],
        }]
        beads_by_project = {
            "proj_alpha": [
                {"id": "epic-1", "title": "Fleet UI epic", "status": "open",
                 "issue_type": "epic", "priority": 3},
                {"id": "a-1", "title": "one", "status": "open", "parent": "epic-1"},
                {"id": "a-2", "title": "two", "status": "open", "parent": "epic-1"},
                {"id": "a-3", "title": "three", "status": "in_progress"},
                {"id": "a-4", "title": "four", "status": "blocked"},
            ],
        }
        return fp.build_fleet_snapshot(
            sessions=sessions, spend_guard=guard, projects={"projects": projects},
            beads_by_project=beads_by_project, basalt_online=True,
            policy=None, project_id=None, now_epoch=1_760_000_000.0,
        )


_JS_STRIP = r'''
const assert = require("assert");
// --- Beads Cockpit fleet strip -------------------------------------------------
let html = renderBeadsFleetStripHtml(RICH_SNAPSHOT, RICH_PACE, {});
assert.ok(html.includes('id="beadsFleetWhatIfBtn"'));
assert.ok(html.includes('data-open-fleet-whatif="beads"'));
assert.ok(html.includes("What-If Playground"));
assert.ok(html.includes("9/15"), "seat chip: " + html);
assert.ok(html.includes("Betas by Pack"), html);
assert.ok(html.includes("Neon 2"), "beta breakdown");
assert.ok(html.includes("Claude Main 1"), "beta breakdown 2");
assert.ok(html.includes("4/4"), "basalt chip");
assert.ok(html.includes("+2 on qwen4"), "active spillover chip");
assert.ok(html.includes("81.5%"), "quota used pct");
assert.ok(html.includes("Quota Runway"), html);
assert.ok(html.includes("Tight"), "pace pill label");
assert.ok(html.includes("tone-amber"), "pace pill tone");
assert.ok(html.includes("Low-Spend"), "low-spend chip");
assert.ok(html.includes("Projected Backlog ETA"), html);

// standby vs off spillover chips
html = renderBeadsFleetStripHtml(RICH_SNAPSHOT, RICH_PACE, {});
const snapStandby = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
snapStandby.workers.active_spillover_pups = 0;
snapStandby.workers.spillover_pups = 0;
assert.ok(renderBeadsFleetStripHtml(snapStandby, RICH_PACE, {}).includes("qwen4 ready"));
const snapOff = JSON.parse(JSON.stringify(snapStandby));
snapOff.workers.allow_openrouter_spillover = false;
assert.ok(renderBeadsFleetStripHtml(snapOff, RICH_PACE, {}).includes("spillover off"));

// KV-thrash parity: live Basalt Pups > 4 with cap=4 still flags KV thrash on the strip
const snapThrashLive = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
snapThrashLive.workers.active_basalt_pups = 5;
snapThrashLive.workers.basalt_slot_cap = 4;
snapThrashLive.workers.kv_thrash_risk = false;
const thrashHtml = renderBeadsFleetStripHtml(snapThrashLive, RICH_PACE, {});
assert.ok(thrashHtml.includes("KV thrash"), "live >4 Basalt Pups must flag KV thrash on strip");
assert.ok(thrashHtml.includes("tone-red"), "live >4 Basalt Pups must show red dot on strip");

// sparse / null / {ok:false} degrade cleanly but keep the opener
html = renderBeadsFleetStripHtml({}, null, {});
assert.ok(html.includes('id="beadsFleetWhatIfBtn"'));
html = renderBeadsFleetStripHtml(null, null, {});
assert.ok(html.includes("Fleet capacity unavailable"));
assert.ok(html.includes('id="beadsFleetWhatIfBtn"'));
html = renderBeadsFleetStripHtml({ok: false}, null, {});
assert.ok(html.includes("Fleet capacity unavailable"));
assert.ok(html.includes('data-open-fleet-whatif="beads"'));
console.log("FLEET_STRIP_OK");
'''

_JS_USAGE = r'''
const assert = require("assert");
// --- Usage tab fleet panel -----------------------------------------------------
let html = renderUsageFleetPanelHtml(RICH_SNAPSHOT, RICH_PACE, {});
// slot meter: 4/4 filled with a cap of 4 -> no overflow segment
assert.ok(html.includes("Primary Local Compute"), html);
assert.ok(html.includes("4 / 4 slots"), html);
assert.ok(html.includes("online"), html);
assert.ok(!html.includes("is-overflow"), "4/4 must not overflow");
// spillover threshold message and chain pills
assert.ok(html.includes("Pup #5+"), html);
assert.ok(html.includes("qwen4"), html);
assert.ok(html.includes('class="fleet-chain-pill is-active"'), html);
assert.ok(html.includes(">qwen4<"), html);
assert.ok(html.includes(">deepseek<"), html);
assert.ok(html.includes(">glm<"), html);
// epic pacing rows with Simulate buttons
assert.ok(html.includes("Fleet UI epic"), html);
assert.ok(html.includes('data-open-fleet-whatif="usage-epic"'), html);
assert.ok(html.includes('data-epic-id="epic-1"'), html);
assert.ok(html.includes('data-project-id="proj_alpha"'), html);
assert.ok(html.includes("ETA"), html);
assert.ok(html.includes("4/6 open"), html);
// pack runway rows and failover recommendation
assert.ok(html.includes("Neon"), html);
assert.ok(html.includes("28.20%/d"), html);
assert.ok(html.includes("Failover recommended"), html);
assert.ok(html.includes("Claude Main"), html);
// deduped warnings (quota_tight appears twice in the snapshot)
assert.ok(html.includes("Quota runway is tight"), html);

// KV-thrash overflow: 5 live Pups against cap 4 -> is-overflow + critical banner
const snapOv = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
snapOv.workers.active_basalt_pups = 5;
snapOv.workers.basalt_slot_cap = 4;
snapOv.workers.kv_thrash_risk = true;
html = renderUsageFleetPanelHtml(snapOv, RICH_PACE, {});
assert.ok(html.includes("is-overflow"), "5/4 must show overflow segments");
assert.ok(html.includes("KV thrash risk"), html);
assert.ok(html.includes("sev-critical"), html);

// KV-thrash parity when live Pups exceed a lower configured cap (4 live vs cap 3, kv_thrash_risk=false)
const snapOvLowCap = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
snapOvLowCap.workers.active_basalt_pups = 4;
snapOvLowCap.workers.basalt_slot_cap = 3;
snapOvLowCap.workers.kv_thrash_risk = false;
html = renderUsageFleetPanelHtml(snapOvLowCap, RICH_PACE, {});
assert.ok(html.includes("KV thrash risk"), "4 live Pups > cap 3 must flag KV thrash in Usage panel");
assert.ok(html.includes("tone-red"), "4 live Pups > cap 3 must show red slot pill in Usage panel");
assert.ok(html.includes("sev-critical"), "4 live Pups > cap 3 must render critical banner");

// offline Basalt
const snapOff = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
snapOff.workers.basalt_online = false;
html = renderUsageFleetPanelHtml(snapOff, RICH_PACE, {});
assert.ok(html.includes("is-offline"), "offline segments");
assert.ok(html.includes(">offline<"), html);

// zero open epics -> empty state
const snapNone = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
snapNone.projects[0].open_epics = [];
snapNone.projects[1].open_epics = [];
html = renderUsageFleetPanelHtml(snapNone, RICH_PACE, {});
assert.ok(html.includes("No open Epics in active projects"), html);

// null snapshot -> degraded empty state
html = renderUsageFleetPanelHtml(null, null, {});
assert.ok(html.includes("Fleet capacity telemetry is unavailable"), html);
assert.ok(html.includes("Simulate / What-If"), html);
html = renderUsageFleetPanelHtml({ok: false}, null, {});
assert.ok(html.includes("Fleet capacity telemetry is unavailable"), html);
console.log("FLEET_USAGE_OK");
'''

_JS_PASS1 = r'''
const assert = require("assert");
// --- Pass 1 simulation results -------------------------------------------------
const baseline = JSON.parse(JSON.stringify(RICH_SIM));
baseline.pass1_capacity.beads_per_hour = 6.0;   // slower than the sim
baseline.pass1_capacity.estimated_clear_hours = 2.0;
let html = renderWhatIfPass1Html(RICH_SIM, baseline, {});
assert.ok(html.includes("Projected ETA"), html);
assert.ok(html.includes("faster"), html);
assert.ok(html.includes("Quota Impact"), html);
assert.ok(html.includes("Reset-Window Safety"), html);
assert.ok(html.includes("Sustainable"), html);
assert.ok(html.includes("$0.00 local Basalt"), html);
assert.ok(html.includes("$0.048"), html);
assert.ok(html.includes("worker_split") || html.includes("Basalt 4"), html);
assert.ok(html.includes("Spillover 2"), html);
assert.ok(html.includes("Pup #5+"), html);
assert.ok(html.includes("Recommended Mix"), html);
assert.ok(html.includes("Clearing 12 bead(s)"), html);

// slower case (baseline faster than sim's 8.49 beads/h)
const slower = JSON.parse(JSON.stringify(RICH_SIM));
slower.pass1_capacity.beads_per_hour = 12.0;
html = renderWhatIfPass1Html(RICH_SIM, Object.assign({}, RICH_SIM, {pass1_capacity: slower.pass1_capacity}), {});
assert.ok(html.includes("slower"), html);

// safety badges: each projected pace label
for (const [status, label] of [
  ["sustainable", "Sustainable"], ["tight", "Tight"],
  ["overshooting", "Overshooting"], ["exhausted", "Exhausted"],
]) {
  const s = JSON.parse(JSON.stringify(RICH_SIM));
  s.pass2_quota_runway.projected_pace_status = status;
  assert.ok(renderWhatIfPass1Html(s, null, {}).includes(label), status);
}

// warnings + bottlenecks render
const warned = JSON.parse(JSON.stringify(RICH_SIM));
warned.warnings.push({code: "kv", severity: "critical", message: "KV thrash warning!"});
warned.bottlenecks.push({code: "kv_thrash", message: "kv bottleneck"});
html = renderWhatIfPass1Html(warned, null, {});
assert.ok(html.includes("KV thrash warning!"), html);
assert.ok(html.includes("kv bottleneck"), html);
assert.ok(html.includes("sev-critical"), html);

// stalled + error states
const stalled = JSON.parse(JSON.stringify(RICH_SIM));
stalled.pass1_capacity.stalled = true;
stalled.pass1_capacity.estimated_clear_hours = null;
html = renderWhatIfPass1Html(stalled, null, {});
assert.ok(html.includes("Stalled"), html);
html = renderWhatIfPass1Html({ok: false, error: "boom"}, null, {});
assert.ok(html.includes("Simulation failed"), html);
assert.ok(html.includes("boom"), html);
html = renderWhatIfPass1Html(null, null, {});
assert.ok(html.includes("Simulating"), html);
console.log("FLEET_PASS1_OK");
'''

_JS_PASS2 = r'''
const assert = require("assert");
// --- Pass 2 quote preview -------------------------------------------------------
let html = renderWhatIfPass2Html(RICH_QUOTE, RICH_POLICY, RICH_SIM);
assert.ok(html.includes("Read-Only Quote Preview"), html);
assert.ok(html.includes("Dispatch Now"), html);
assert.ok(html.includes("act-dispatch"), html);
assert.ok(html.includes("fits current capacity"), html);
assert.ok(html.includes("epic"), html);
assert.ok(html.includes("data-fleet-copy-quote=\"summary\""), html);
assert.ok(html.includes("data-fleet-copy-quote=\"json\""), html);
assert.ok(html.includes("<details"), html);
assert.ok(html.includes("Inspect Structured Quote JSON"), html);
assert.ok(html.includes("Policy"), html);
assert.ok(html.includes("basalt_pup_cap"), html);
assert.ok(html.includes("spillover_chain"), html);
assert.ok(html.includes("qwen4 → deepseek → glm"), html);

// action pill variants (telemetry-backed; no synthetic off-peak)
for (const variant of [
  {recommended_action: "dispatch", label: "Dispatch Now", cls: "act-dispatch"},
  {recommended_action: "queue", queue_strategy: "quota_reset",
   recommended_action_label: "Queue Until Quota Reset (~3.2d)",
   label: "Queue Until Quota Reset (~3.2d)", cls: "act-queue"},
  {recommended_action: "queue", queue_strategy: "local_basalt",
   recommended_action_label: "Local-Basalt Queue",
   label: "Local-Basalt Queue", cls: "act-local-queue"},
]) {
  const q = JSON.parse(JSON.stringify(RICH_QUOTE));
  q.recommended_action = variant.recommended_action;
  if (variant.queue_strategy) q.queue_strategy = variant.queue_strategy;
  if (variant.recommended_action_label) q.recommended_action_label = variant.recommended_action_label;
  html = renderWhatIfPass2Html(q, RICH_POLICY, RICH_SIM);
  assert.ok(html.includes(variant.label), variant.label);
  assert.ok(html.includes(variant.cls), variant.cls);
}
assert.ok(!html.includes("Schedule Off-Peak"), "no Schedule Off-Peak label");
assert.ok(!html.includes("act-off-peak"), "no act-off-peak class");
// guardrails render
assert.ok(html.includes("basalt_spillover_active"), html);

// quote error + loading states
html = renderWhatIfPass2Html({ok: false, error: "quota"}, RICH_POLICY, RICH_SIM);
assert.ok(html.includes("Quote unavailable"), html);
html = renderWhatIfPass2Html(null, RICH_POLICY, RICH_SIM);
assert.ok(html.includes("Loading quote preview"), html);
html = renderWhatIfPass2Html(RICH_QUOTE, null, RICH_SIM);
assert.ok(html.includes("Copy Summary"), html);
console.log("FLEET_PASS2_OK");
'''

_JS_XSS = r'''
const assert = require("assert");
const HOSTILES = [
  '<script>alert(1)</script>',
  '<img src=x onerror=alert(1)>',
  '" onmouseover="alert(1)',
  "'> <svg/onload=alert(1)>",
];
function audit(html, where) {
  assert.ok(!/<script/i.test(html), where + ": raw <script leaked: " + html);
  assert.ok(!/<img\b/i.test(html), where + ": raw <img leaked: " + html);
  assert.ok(!/<svg\b/i.test(html), where + ": raw <svg leaked: " + html);
  assert.ok(!html.includes('" onmouseover="'), where + ": attribute breakout leaked: " + html);
  // Strip properly quoted attribute values before checking for unescaped event-handler attributes on tags.
  const tagsOnly = html.replace(/<[^>]+>/g, function (tag) {
    const stripped = tag.replace(/\s+[a-zA-Z0-9_:-]+="[^"]*"/g, "").replace(/\s+[a-zA-Z0-9_:-]+='[^']*'/g, "");
    assert.ok(!/\bon[a-z]+\s*=/i.test(stripped), where + ": unescaped event handler attribute leaked: " + tag);
    return stripped;
  });
  assert.ok(tagsOnly.length > 0);
  assert.ok(!html.includes("[object Object]"), where + ": [object Object] leaked");
}
// 1. beads strip: hostile pack/project names and quota pack names
const s1 = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
s1.quota.pack_name = HOSTILES[0];
s1.projects[0].name = HOSTILES[1];
s1.pace = HOSTILES[2];
let out = renderBeadsFleetStripHtml(s1, RICH_PACE, {});
audit(out, "strip");
// hostile pace packs too
const pace1 = JSON.parse(JSON.stringify(RICH_PACE));
pace1.active_pack_id = HOSTILES[3];
pace1.packs[0].pack_name = HOSTILES[0];
pace1.recommended_failover_pack.name = HOSTILES[1];
out = renderBeadsFleetStripHtml(s1, pace1, {});
audit(out, "strip-pace");
// 2. usage panel: epic ids/titles, spillover model, warnings
const s2 = JSON.parse(JSON.stringify(RICH_SNAPSHOT));
s2.projects[0].open_epics[0].id = HOSTILES[1];
s2.projects[0].open_epics[0].title = HOSTILES[2];
s2.workers.spillover_model = HOSTILES[0];
s2.warnings = [{code: HOSTILES[1], severity: HOSTILES[2], message: HOSTILES[3]}];
s2.projects[0].name = HOSTILES[2];
out = renderUsageFleetPanelHtml(s2, RICH_PACE, {});
audit(out, "usage");
const pace2 = JSON.parse(JSON.stringify(RICH_PACE));
pace2.recommended_failover_pack.name = HOSTILES[2];
out = renderUsageFleetPanelHtml(s2, pace2, {});
audit(out, "usage-failover");
// 3. pass 1: warnings, bottlenecks, summary, rationale
const sim2 = JSON.parse(JSON.stringify(RICH_SIM));
sim2.summary = HOSTILES[0];
sim2.recommended_settings.rationale = HOSTILES[1];
sim2.warnings = [{code: HOSTILES[2], severity: "warn", message: HOSTILES[3]}];
sim2.bottlenecks = [{code: HOSTILES[0], message: HOSTILES[1]}];
sim2.pass1_capacity.worker_split.spillover_model = HOSTILES[2];
out = renderWhatIfPass1Html(sim2, null, {});
audit(out, "pass1");
// 4. pass 2: guardrails, rationale, json body, policy
const q2 = JSON.parse(JSON.stringify(RICH_QUOTE));
q2.rationale = HOSTILES[0];
q2.guardrails_triggered = [{code: HOSTILES[1], severity: HOSTILES[2], message: HOSTILES[3]}];
out = renderWhatIfPass2Html(q2, RICH_POLICY, sim2);
audit(out, "pass2");
// hostile policy values
const pol2 = JSON.parse(JSON.stringify(RICH_POLICY));
pol2.policy.spillover_model = HOSTILES[0];
pol2.policy.spillover_chain = [HOSTILES[1], HOSTILES[2]];
out = renderWhatIfPass2Html(q2, pol2, sim2);
audit(out, "pass2-policy");
// hostile quote JSON body must still escape
const q3 = JSON.parse(JSON.stringify(RICH_QUOTE));
q3.snapshot_summary = {evil: '<script>alert(9)</script>'};
out = renderWhatIfPass2Html(q3, RICH_POLICY, RICH_SIM);
audit(out, "pass2-json");
console.log("FLEET_XSS_OK");
'''

_JS_ERR_PANES = r'''
const assert = require("assert");
const STALE = {ok: false, status: 404, errorKind: "stale_server", error: FLEET_STALE_SERVER_MSG};
const TIMEOUT = {ok: false, status: 0, errorKind: "timeout", error: "Fleet Capacity request timed out."};
const ERR5XX = {ok: false, status: 500, errorKind: "error", error: "internal boom"};

// 404 stale server across all 4 renderers: actionable restart banner, never raw "not found"
for (const [label, html, retryKey] of [
  ["pass1", renderWhatIfPass1Html(STALE, null, {}), "drawer"],
  ["pass2", renderWhatIfPass2Html(STALE, null, null), "quote"],
  ["strip", renderBeadsFleetStripHtml(STALE, null, {}), "beads-strip"],
  ["panel", renderUsageFleetPanelHtml(STALE, null, {}), "usage-panel"],
  ["strip-opts", renderBeadsFleetStripHtml(null, null, {errorKind: "stale_server", status: 404}), "beads-strip"],
  ["panel-opts", renderUsageFleetPanelHtml(null, null, {errorKind: "stale_server", status: 404}), "usage-panel"],
]) {
  assert.ok(html.includes("Server restart required"), label + ": " + html);
  assert.ok(!/not found/i.test(html), label + " must not show raw not found: " + html);
  assert.ok(html.includes('data-fleet-error-kind="stale_server"'), label + ": " + html);
  assert.ok(html.includes('data-fleet-retry="' + retryKey + '"'), label + ": " + html);
}

// Timeout UX across all 4 renderers
for (const [label, html, retryKey] of [
  ["pass1", renderWhatIfPass1Html(TIMEOUT, null, {}), "drawer"],
  ["pass2", renderWhatIfPass2Html(TIMEOUT, null, null), "quote"],
  ["strip", renderBeadsFleetStripHtml(TIMEOUT, null, {}), "beads-strip"],
  ["panel", renderUsageFleetPanelHtml(TIMEOUT, null, {}), "usage-panel"],
]) {
  assert.ok(/timed out/i.test(html), label + ": " + html);
  assert.ok(html.includes('data-fleet-error-kind="timeout"'), label + ": " + html);
  assert.ok(html.includes('data-fleet-retry="' + retryKey + '"'), label + ": " + html);
}

// 5xx / network error UX preserves legacy phrases + adds Retry button
const p1Err = renderWhatIfPass1Html(ERR5XX, null, {});
assert.ok(p1Err.includes("Simulation failed"), p1Err);
assert.ok(p1Err.includes('data-fleet-retry="drawer"'), p1Err);
const p2Err = renderWhatIfPass2Html(ERR5XX, null, null);
assert.ok(p2Err.includes("Quote unavailable"), p2Err);
assert.ok(p2Err.includes('data-fleet-retry="quote"'), p2Err);

// Plain null/empty preserves legacy unavailable fallback without Retry
assert.ok(!renderBeadsFleetStripHtml(null, null, {}).includes("data-fleet-retry"));
assert.ok(!renderUsageFleetPanelHtml(null, null, {}).includes("data-fleet-retry"));

// Hostile error text is HTML-escaped
const xssErr = {ok: false, status: 500, errorKind: "error", error: '<img src=x onerror=alert(1)>'};
const xssHtml = renderWhatIfPass1Html(xssErr, null, {});
assert.ok(!xssHtml.includes("<img"), xssHtml);
assert.ok(xssHtml.includes("&lt;img"), xssHtml);

console.log("FLEET_ERR_PANES_OK");
'''

_JS_CTRL_TIMEOUT_RECOVERY = r'''
const assert = require("assert");
(async function () {
  let mode = "hang";
  const calls = [];
  function timeoutFetch(url, init) {
    calls.push({url: url, init: init || {}});
    if (mode === "hang") {
      return new Promise(function (resolve, reject) {
        const sig = init && init.signal;
        if (sig && sig.aborted) {
          const err = new Error("aborted");
          err.name = "AbortError";
          reject(err);
          return;
        }
        if (sig && typeof sig.addEventListener === "function") {
          sig.addEventListener("abort", function () {
            const err = new Error("aborted");
            err.name = "AbortError";
            reject(err);
          }, {once: true});
        }
      });
    }
    if (mode === "404") {
      return Promise.resolve({
        ok: false,
        status: 404,
        json: function () { return Promise.resolve({error: "not found"}); },
      });
    }
    if (mode === "500") {
      return Promise.resolve({
        ok: false,
        status: 500,
        json: function () { return Promise.resolve({ok: false, error: "internal boom"}); },
      });
    }
    let body = {ok: true};
    if (url.startsWith("/api/fleet/snapshot")) body = RICH_SNAPSHOT;
    else if (url.startsWith("/api/fleet/pace")) body = RICH_PACE;
    else if (url.startsWith("/api/fleet/policy")) body = RICH_POLICY;
    else if (url.startsWith("/api/fleet/simulate")) body = RICH_SIM;
    else if (url.startsWith("/api/fleet/quote")) body = RICH_QUOTE;
    else if (url.startsWith("/api/fleet/audit")) body = {ok: true, entries: []};
    return Promise.resolve({
      ok: true,
      status: 200,
      json: function () { return Promise.resolve(JSON.parse(JSON.stringify(body))); },
    });
  }

  const ctrl = createFleetWhatIfController({
    fetchImpl: timeoutFetch,
    timeoutMs: 25,
    debounceMs: 0,
  });

  // 1) Timeout clears loading and never stays stuck on Simulating...
  await ctrl.openDrawer({source: "manual"});
  let st = ctrl.getState();
  assert.strictEqual(st.loading, false);
  assert.strictEqual(st.errorKind, "timeout");
  assert.strictEqual(st.snapshot, null);
  assert.ok(calls.length >= 1 && calls[0].init && calls[0].init.signal, "must pass AbortSignal");
  const p1Timeout = renderWhatIfPass1Html(st.sim, st.baselineSim, st.form);
  assert.ok(!p1Timeout.includes("Simulating"), p1Timeout);
  assert.ok(/timed out/i.test(p1Timeout), p1Timeout);
  assert.ok(p1Timeout.includes('data-fleet-retry="drawer"'), p1Timeout);

  // 2) 404 renders actionable restart-required banner (never raw "not found")
  mode = "404";
  await ctrl.openDrawer({source: "manual"});
  st = ctrl.getState();
  assert.strictEqual(st.loading, false);
  assert.strictEqual(st.errorKind, "stale_server");
  const p1Stale = renderWhatIfPass1Html(st.sim, st.baselineSim, st.form);
  assert.ok(p1Stale.includes("Server restart required"), p1Stale);
  assert.ok(!/not found/i.test(p1Stale), p1Stale);

  // 3) 500 error shows Simulation failed + Retry
  mode = "500";
  await ctrl.runSimulate();
  st = ctrl.getState();
  assert.strictEqual(st.loading, false);
  assert.strictEqual(st.sim.status, 500);
  assert.strictEqual(st.errorKind, "error");
  const p1Err = renderWhatIfPass1Html(st.sim, st.baselineSim, st.form);
  assert.ok(p1Err.includes("Simulation failed"), p1Err);
  assert.ok(p1Err.includes('data-fleet-retry="drawer"'), p1Err);

  // 4) Retry recovers cleanly once server is healthy
  mode = "ok";
  await ctrl.retry();
  st = ctrl.getState();
  assert.strictEqual(st.loading, false);
  assert.strictEqual(st.errorKind, "");
  assert.strictEqual(st.error, "");
  assert.ok(st.snapshot && st.snapshot.ok === true);
  assert.ok(st.sim && st.sim.ok === true);
  assert.ok(st.quote && st.quote.ok === true);
  const p1Ok = renderWhatIfPass1Html(st.sim, st.baselineSim, st.form);
  assert.ok(!p1Ok.includes("data-fleet-retry"), p1Ok);

  console.log("FLEET_CTRL_TIMEOUT_RECOVERY_OK");
})().catch(function (err) {
  console.error(err);
  process.exit(1);
});
'''


class TestFleetUiRendererOutput(unittest.TestCase):
    """Node-executed renderer tests over the extracted helper block."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        esc_start = cls.html.index("function esc(str) {")
        esc_end = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.esc_src = cls.html[esc_start:esc_end]
        assert "function esc(str) {" in cls.esc_src and cls.esc_src.rstrip().endswith("}")

        h0 = cls.html.index(MARKER_HELPERS)
        h1 = cls.html.index(MARKER_HELPERS_END)
        cls.helpers_src = cls.html[h0:h1]
        cls.helper_block = "\n".join((cls.esc_src, cls.helpers_src, _js_mocks()))

    def _run_js(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = self.helper_block + "\n" + js_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS unit test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_beads_fleet_strip_rendering_and_fallback(self) -> None:
        self._run_js(_JS_STRIP, "FLEET_STRIP_OK", "run_fleet_strip.js")

    def test_usage_fleet_panel_rendering_and_fallback(self) -> None:
        self._run_js(_JS_USAGE, "FLEET_USAGE_OK", "run_fleet_usage.js")

    def test_whatif_pass1_rendering(self) -> None:
        self._run_js(_JS_PASS1, "FLEET_PASS1_OK", "run_fleet_pass1.js")

    def test_whatif_pass2_rendering(self) -> None:
        self._run_js(_JS_PASS2, "FLEET_PASS2_OK", "run_fleet_pass2.js")

    def test_xss_escaping_across_all_renderers(self) -> None:
        self._run_js(_JS_XSS, "FLEET_XSS_OK", "run_fleet_xss.js")

    def test_fleet_error_panes_render_actionable_ux(self) -> None:
        self._run_js(_JS_ERR_PANES, "FLEET_ERR_PANES_OK", "run_fleet_err_panes.js")


# ---------------------------------------------------------------------------
# 3. Controller state machine (Node with mocked fetch + fake timers)
# ---------------------------------------------------------------------------

_JS_CTRL_OPEN = r'''
const assert = require("assert");
// --- mocked fetch + fake timers ------------------------------------------------
function makeHarness(opts) {
  const calls = [];
  const responses = opts.responses || {};
  const resFor = function (url) {
    const body = responses[url.split("?")[0]];
    if (body === undefined) return null;
    return {
      ok: true,
      json: function () { return Promise.resolve(body); },
    };
  };
  const fetchImpl = function (url, init) {
    calls.push({url: url, init: init || {}});
    return Promise.resolve(resFor(url));
  };
  let pending = [];
  const scheduleTimer = function (fn, ms) {
    const t = {fn: fn, ms: ms, cleared: false};
    pending.push(t);
    return t;
  };
  const clearTimer = function (t) { if (t) t.cleared = true; };
  const ctrl = createFleetWhatIfController({
    fetchImpl: fetchImpl, scheduleTimer: scheduleTimer,
    clearTimer: clearTimer, debounceMs: 180,
  });
  return {
    ctrl: ctrl, calls: calls, pending: pending,
    flushDebounce: function () {
      const due = pending.filter(function (t) { return !t.cleared; });
      pending = [];
      due.forEach(function (t) { t.fn(); });
      return due.length;
    },
    settle: function () { return Promise.resolve(); },
  };
}

const SNAP = {
  ok: true, pace: RICH_PACE,
  seats: {active_total: 9, active_betas: 3, active_pups: 6, active_alphas: 1},
  quota: {pack_id: "neon", pack_name: "Neon", pace_status: "tight"},
  backlog: {open: 7, in_progress: 3},
  workers: {basalt_online: true, basalt_slot_cap: 4},
  projects: RICH_SNAPSHOT.projects,
};
const RESP = {
  "/api/fleet/snapshot": SNAP,
  "/api/fleet/pace": RICH_PACE,
  "/api/fleet/policy": RICH_POLICY,
  "/api/fleet/simulate": RICH_SIM,
  "/api/fleet/quote": RICH_QUOTE,
};

(async function () {
  const h = makeHarness({responses: RESP});
  await h.ctrl.openDrawer({source: "beads", projectId: "proj_alpha", packId: "neon"});
  const st = h.ctrl.getState();
  assert.strictEqual(st.open, true);
  assert.strictEqual(st.source, "beads");
  assert.ok(st.snapshot, "snapshot captured");
  assert.ok(st.sim, "simulate ran");
  assert.ok(st.quote, "quote ran");
  // method discipline: GET for snapshot/pace/policy, POST for simulate/quote only
  for (const c of h.calls) {
    const method = c.init.method || "GET";
    assert.ok(method === "GET" || method === "POST", "read-only violation: " + method);
    if (c.url.indexOf("/api/fleet/simulate") === 0 || c.url.indexOf("/api/fleet/quote") === 0) {
      assert.strictEqual(method, "POST");
    } else {
      assert.strictEqual(method, "GET");
    }
  }
  const urls = h.calls.map(function (c) { return c.url; });
  assert.ok(urls.some(function (u) { return u.indexOf("/api/fleet/snapshot?project_id=proj_alpha") === 0; }), urls.join());
  assert.ok(urls.includes("/api/fleet/policy"));
  assert.ok(urls.some(function (u) { return u === "/api/fleet/simulate"; }) ||
    urls.some(function (u) { return u.indexOf("/api/fleet/simulate") === 0; }), urls.join());
  assert.ok(urls.some(function (u) { return u.indexOf("/api/fleet/quote") === 0; }), urls.join());
  // seeded form: pack, betas, pups, cap, model, online
  assert.strictEqual(st.form.pack_id, "neon");
  assert.strictEqual(st.form.project_id, "proj_alpha");
  assert.strictEqual(st.form.beta_count, 3);
  assert.strictEqual(st.form.total_pups, 6);
  assert.strictEqual(st.form.basalt_cap, 4);
  assert.strictEqual(st.form.allow_openrouter_spillover, true);
  assert.strictEqual(st.form.spillover_model, "qwen4");
  assert.strictEqual(st.form.basalt_online, true);

  // usage entry point
  const h2 = makeHarness({responses: RESP});
  await h2.ctrl.openDrawer({source: "usage"});
  const st2 = h2.ctrl.getState();
  assert.strictEqual(st2.open, true);
  assert.strictEqual(st2.source, "usage");

  // epic entry point: pre-seeds epic target + work size
  const h3 = makeHarness({responses: RESP});
  await h3.ctrl.openDrawer({source: "usage-epic", epicId: "epic-1", projectId: "proj_alpha"});
  const st3 = h3.ctrl.getState();
  assert.strictEqual(st3.open, true);
  assert.strictEqual(st3.form.target_epic_id, "epic-1");
  assert.strictEqual(st3.form.bead_count, 4);
  assert.strictEqual(st3.form.work_size, "epic");

  // closeDrawer cancels the pending debounce timer and closes
  h3.ctrl.updateForm({total_pups: 8});
  assert.strictEqual(h3.pending.filter(function (t) { return !t.cleared; }).length, 1);
  h3.ctrl.closeDrawer();
  assert.strictEqual(h3.ctrl.getState().open, false);
  assert.ok(h3.pending.every(function (t) { return t.cleared; }), "debounce timer cancelled");
  console.log("FLEET_CTRL_OPEN_OK");
})().catch(function (e) { console.error(e && e.message || e); process.exit(1); });
'''

_JS_CTRL_DEBOUNCE = r'''
const assert = require("assert");
// --- debounce coalescing, immediate spillover badge, stale-seq guards ----------
function makeHarness(responses, impl) {
  const calls = [];
  const resFor = function (url) {
    const body = responses[url.split("?")[0]];
    return body === undefined ? null : {ok: true, json: function () { return Promise.resolve(body); }};
  };
  const fetchImpl = function (url, init) {
    calls.push({url: url, init: init || {}});
    return impl && impl(url, init, calls.length) ? impl(url, init, calls.length)
      : Promise.resolve(resFor(url));
  };
  let pending = [];
  const ctrl = createFleetWhatIfController({
    fetchImpl: fetchImpl,
    scheduleTimer: function (fn, ms) { const t = {fn: fn, ms: ms, cleared: false}; pending.push(t); return t; },
    clearTimer: function (t) { if (t) t.cleared = true; },
    debounceMs: 180,
  });
  return {
    ctrl: ctrl, calls: calls, pending: pending,
    flushDebounce: function () {
      const due = pending.filter(function (t) { return !t.cleared; });
      pending = [];
      due.forEach(function (t) { t.fn(); });
      return due.length;
    },
  };
}
const RESP = {
  "/api/fleet/snapshot": RICH_SNAPSHOT,
  "/api/fleet/pace": RICH_PACE,
  "/api/fleet/policy": RICH_POLICY,
  "/api/fleet/simulate": RICH_SIM,
  "/api/fleet/quote": RICH_QUOTE,
};

(async function () {
  // a. updateForm updates the spillover badge BEFORE the debounce timer fires
  const h = makeHarness(RESP);
  await h.ctrl.openDrawer({source: "manual"});
  const before = h.ctrl.getState().spillover;
  assert.strictEqual(before.spilloverActive, false);
  h.ctrl.updateForm({total_pups: 6});
  const st = h.ctrl.getState();
  assert.strictEqual(st.spillover.spilloverActive, true);
  assert.strictEqual(st.spillover.spilloverPups, 2);
  assert.strictEqual(st.spillover.badgeTone, "amber");
  assert.ok(st.spillover.badgeText.includes("Pup #5+"), st.spillover.badgeText);
  assert.ok(st.spillover.badgeText.includes("qwen4"), st.spillover.badgeText);
  assert.strictEqual(h.pending.filter(function (t) { return !t.cleared; }).length, 1);

  // b. rapid consecutive updateForm calls coalesce into one simulate->quote roundtrip
  h.calls.length = 0;
  h.ctrl.updateForm({total_pups: 7});
  h.ctrl.updateForm({total_pups: 8});
  h.ctrl.updateForm({total_pups: 9});
  assert.strictEqual(h.pending.filter(function (t) { return !t.cleared; }).length, 1);
  const clearedCount = h.flushDebounce();
  assert.strictEqual(clearedCount, 1);
  await new Promise(function (r) { setImmediate(r); });
  await new Promise(function (r) { setImmediate(r); });
  const simPosts = h.calls.filter(function (c) {
    return c.url.indexOf("/api/fleet/simulate") === 0 && (c.init.method || "GET") === "POST";
  });
  const quotePosts = h.calls.filter(function (c) {
    return c.url.indexOf("/api/fleet/quote") === 0 && (c.init.method || "GET") === "POST";
  });
  assert.strictEqual(simPosts.length, 2, "one sim + one baseline per debounce, got " + simPosts.length);
  assert.strictEqual(quotePosts.length, 1, "one quote per debounce, got " + quotePosts.length);

  // c. stale simulate response ignored via simSeq; quote runs independently (quoteSeq)
  let holdSim = false;
  let simBatch = 0;
  const oldResolvers = [];
  const newResolvers = [];
  const h3 = createFleetWhatIfController({
    fetchImpl: function (url, init) {
      if (url.indexOf("/api/fleet/simulate") === 0) {
        if (!holdSim) {
          return Promise.resolve({ok: true, json: function () { return Promise.resolve(RICH_SIM); }});
        }
        const bucket = simBatch === 1 ? oldResolvers : newResolvers;
        return new Promise(function (res) { bucket.push(res); });
      }
      if (url.indexOf("/api/fleet/quote") === 0) return Promise.resolve({ok: true, json: function () { return Promise.resolve(RICH_QUOTE); }});
      if (url.indexOf("/api/fleet/policy") === 0) return Promise.resolve({ok: true, json: function () { return Promise.resolve(RICH_POLICY); }});
      return Promise.resolve({ok: true, json: function () { return Promise.resolve(RICH_SNAPSHOT); }});
    },
    scheduleTimer: function (fn) { fn(); return null; },
    clearTimer: function () {},
    debounceMs: 0,
  });
  await h3.openDrawer({source: "manual"});
  holdSim = true;
  simBatch = 1;
  const p1 = h3.runSimulate();
  simBatch = 2;
  const p2 = h3.runSimulate();
  const pq = h3.runQuote();
  await pq;
  newResolvers.forEach(function (res) {
    res({ok: true, json: function () { return Promise.resolve(Object.assign({}, RICH_SIM, {summary: "newest-sim"})); }});
  });
  await p2;
  oldResolvers.forEach(function (res) {
    res({ok: true, json: function () { return Promise.resolve({ok: false, error: "stale"}); }});
  });
  await p1;
  assert.ok(h3.getState().sim, "newest sim response wins");
  assert.strictEqual(h3.getState().sim.ok, true, "stale {ok:false} ignored via simSeq");
  assert.strictEqual(h3.getState().sim.summary, "newest-sim", "newest sim kept after concurrent quote + stale sim");
  assert.ok(h3.getState().quote, "quote not cancelled by newer simulate");
  console.log("FLEET_CTRL_DEBOUNCE_OK");
})().catch(function (e) { console.error(e && e.message || e); process.exit(1); });
'''

_JS_CTRL_APPLY = r'''
const assert = require("assert");
// --- Apply Recommended to Sim stays strictly read-only --------------------------
const calls = [];
const RESP = {
  "/api/fleet/snapshot": RICH_SNAPSHOT,
  "/api/fleet/pace": RICH_PACE,
  "/api/fleet/policy": RICH_POLICY,
  "/api/fleet/simulate": RICH_SIM,
  "/api/fleet/quote": RICH_QUOTE,
};
const ctrl = createFleetWhatIfController({
  fetchImpl: function (url, init) {
    calls.push({url: url, method: (init && init.method) || "GET"});
    return Promise.resolve({
      ok: true, json: function () { return Promise.resolve(RESP[url.split("?")[0]] || {}); },
    });
  },
  scheduleTimer: function (fn) { fn(); return null; },
  clearTimer: function () {},
  debounceMs: 0,
});
(async function () {
  await ctrl.openDrawer({source: "manual"});
  calls.length = 0;
  ctrl.applyRecommendedToSim();
  await new Promise(function (r) { setImmediate(r); });
  await new Promise(function (r) { setImmediate(r); });
  const st = ctrl.getState();
  const rec = RICH_SIM.recommended_settings;
  assert.strictEqual(st.form.basalt_cap, rec.basalt_cap);
  assert.strictEqual(st.form.beta_count, rec.beta_count);
  assert.strictEqual(st.form.spillover_model, rec.spillover_model);
  for (const c of calls) {
    assert.ok(c.method === "GET" || c.method === "POST", "read-only violation: " + c.method);
    assert.ok(!c.url.includes("/api/fleet/policy") || c.method === "GET",
      "applyRecommended must never PATCH policy: " + c.method + " " + c.url);
  }
  const simPosts = calls.filter(function (c) { return c.url.indexOf("/api/fleet/simulate") === 0 && c.method === "POST"; });
  const quotePosts = calls.filter(function (c) { return c.url.indexOf("/api/fleet/quote") === 0 && c.method === "POST"; });
  assert.ok(simPosts.length >= 2, "apply triggers simulate roundtrip");
  assert.ok(quotePosts.length >= 1, "apply triggers quote");
  console.log("FLEET_CTRL_APPLY_OK");
})().catch(function (e) { console.error(e && e.message || e); process.exit(1); });
'''


class TestFleetWhatIfControllerStateTransitions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        esc_start = cls.html.index("function esc(str) {")
        esc_end = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.esc_src = cls.html[esc_start:esc_end]
        assert "function esc(str) {" in cls.esc_src and cls.esc_src.rstrip().endswith("}")

        h0 = cls.html.index(MARKER_HELPERS)
        h1 = cls.html.index(MARKER_HELPERS_END)
        cls.helpers_src = cls.html[h0:h1]
        cls.helper_block = "\n".join((cls.esc_src, cls.helpers_src, _js_mocks()))

    def _run_js(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = self.helper_block + "\n" + js_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS controller test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_open_from_beads_and_usage_entry_points(self) -> None:
        self._run_js(_JS_CTRL_OPEN, "FLEET_CTRL_OPEN_OK", "run_fleet_ctrl_open.js")

    def test_debounced_pass1_and_pass2_transitions_and_spillover_gt4(self) -> None:
        self._run_js(_JS_CTRL_DEBOUNCE, "FLEET_CTRL_DEBOUNCE_OK", "run_fleet_ctrl_debounce.js")

    def test_apply_recommended_to_sim_is_read_only(self) -> None:
        self._run_js(_JS_CTRL_APPLY, "FLEET_CTRL_APPLY_OK", "run_fleet_ctrl_apply.js")

    def test_timeout_aborts_fetch_and_retry_recovers(self) -> None:
        self._run_js(_JS_CTRL_TIMEOUT_RECOVERY, "FLEET_CTRL_TIMEOUT_RECOVERY_OK", "run_fleet_ctrl_timeout.js")


# ---------------------------------------------------------------------------
# 4. End-to-end demo-mode contract through FleetPlannerService
# ---------------------------------------------------------------------------

class TestFleetPlannerEndToEndDemoModeContract(unittest.TestCase):
    """Every payload the UI builders emit round-trips cleanly through the real
    FleetPlannerService with injected adapters (demo / read-only mode)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-fleet-ui-e2e-"))

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(str(cls.tmp), ignore_errors=True)

    def test_ui_payloads_round_trip_through_service_and_render_back(self) -> None:
        now = 1_760_000_000.0
        cwd = str(self.tmp / "alpha-repo")
        sessions = [
            {"id": "thr-a", "role": "alpha", "status": "running", "provider_id": "claude"},
            {"id": "b1", "role": "beta", "status": "running", "provider_id": "claude", "project_id": "proj_alpha"},
            {"id": "b2", "role": "beta", "status": "running", "provider_id": "claude"},
            {"id": "b3", "role": "beta", "status": "running", "provider_id": "antigravity"},
            {"id": "p1", "role": "pup", "status": "running", "provider_id": "local-basalt",
             "model": "qwen4-35b-a3b-nvfp4", "cwd": cwd},
            {"id": "p2", "role": "pup", "status": "running", "provider_id": "local-basalt",
             "model": "qwen4-35b-a3b-nvfp4"},
            {"id": "p3", "role": "pup", "status": "running", "provider_id": "openrouter", "model": "qwen4"},
            {"id": "r1", "role": "reviewer", "status": "running", "model": "vllm/meta-llama-405b"},
        ]
        guard = {
            "active_pack": {"id": "neon", "name": "Neon", "platform": "antigravity"},
            "priority_chain": [
                {"pack_id": "neon", "pack_name": "Neon", "platform": "antigravity",
                 "platform_label": "Neon", "priority": 1, "is_active": True,
                 "is_primary": True, "enabled": True, "healthy": True,
                 "exhausted": False, "seven_day_pct": 81.5,
                 "burn_rate_pct_per_day": 28.2, "days_to_reset": 3.9,
                 "has_quota_cap": True},
                {"pack_id": "claude-main", "pack_name": "Claude Main", "platform": "claude",
                 "platform_label": "Claude", "priority": 2, "is_active": False,
                 "enabled": True, "healthy": True, "exhausted": False,
                 "seven_day_pct": 12.0, "burn_rate_pct_per_day": 3.0,
                 "days_to_reset": 6.0, "has_quota_cap": True},
            ],
            "effective_low_spend": False,
        }
        projects_state = {
            "projects": [
                {"id": "proj_alpha", "slug": "alpha-repo", "name": "Alpha Repo",
                 "cwd": cwd, "lead_thread_id": ""},
                {"id": "proj_beta", "slug": "beta-repo", "name": "Beta Repo",
                 "cwd": str(self.tmp / "beta-repo"), "lead_thread_id": ""},
            ],
        }
        beads_by_project = {
            "proj_alpha": [
                {"id": "epic-1", "title": "Fleet UI epic", "status": "open",
                 "issue_type": "epic", "priority": 3},
                {"id": "a-1", "title": "one", "status": "open", "parent": "epic-1"},
                {"id": "a-2", "title": "two", "status": "open", "parent": "epic-1"},
                {"id": "a-3", "title": "three", "status": "open", "parent": "epic-1"},
                {"id": "a-4", "title": "four", "status": "in_progress"},
                {"id": "a-5", "title": "five", "status": "blocked"},
            ],
            "proj_beta": [
                {"id": "epic-2", "title": "Dispatch epic", "status": "open",
                 "issue_type": "epic", "priority": 1},
                {"id": "b-1", "title": "six", "status": "open", "parent": "epic-2"},
                {"id": "b-2", "title": "seven", "status": "open", "parent": "epic-2"},
            ],
        }

        def load_projects_state():
            return json.loads(json.dumps(projects_state))

        def list_sessions():
            return json.loads(json.dumps(sessions))

        def get_spend_guard():
            return json.loads(json.dumps(guard))

        def list_beads_for_project(proj_cwd):
            return json.loads(json.dumps(beads_by_project.get(proj_cwd, [])))

        def is_basalt_online():
            return True

        def now_fn():
            return now

        svc = fp.FleetPlannerService(
            policy_path=self.tmp / "fleet-policy.json",
            adapters={
                "list_sessions": list_sessions,
                "get_spend_guard": get_spend_guard,
                "load_projects_state": load_projects_state,
                "list_beads_for_project": list_beads_for_project,
                "is_basalt_online": is_basalt_online,
                "now_fn": now_fn,
            },
        )
        snap = svc.get_snapshot()
        self.assertIs(snap["ok"], True)
        pace = svc.get_pace()

        # The exact forms the Node builders emit (buildFleetSimulatePayload /
        # buildFleetQuotePayload output shapes, custom + epic modes).
        ui_scenarios = [
            {"beta_count": 3, "total_pups": 6, "basalt_cap": 4,
             "allow_openrouter_spillover": True, "spillover_model": "qwen4",
             "bead_count": 8, "pack_id": "neon",
             "project_id": "proj_alpha", "basalt_online": True,
             "avg_hours_per_bead": 0.65, "horizon_hours": 24},
            {"beta_count": 3, "total_pups": 6, "basalt_cap": 4,
             "allow_openrouter_spillover": True, "spillover_model": "qwen4",
             "target_epics": ["epic-1"],
             "pack_id": "neon", "project_id": "proj_alpha", "basalt_online": True},
            {"beta_count": 0, "total_pups": 0, "basalt_cap": 4,
             "allow_openrouter_spillover": False, "spillover_model": "glm",
             "bead_count": 0},
        ]
        ui_quotes = [
            {"work_size": "epic", "bead_count": 8, "est_pups": 6, "priority": 2,
             "target_project": "proj_alpha",
             "pack_id": "neon"},
            {"work_size": "initiative", "est_pups": 9, "priority": 0},
        ]
        for scen in ui_scenarios:
            self.assertFalse(set(scen) - fp._SCENARIO_KEYS,
                             "scenario keys off-contract: %r" % (set(scen) - fp._SCENARIO_KEYS))
            res = svc.simulate(json.loads(json.dumps(scen)))
            self.assertIs(res["ok"], True, "simulate failed: %r" % res.get("summary", scen))
            self.assertIs(res["read_only"], True)
            self.assertIsInstance(res["pass1_capacity"], dict)
            self.assertIsInstance(res["pass2_quota_runway"], dict)
        for req in ui_quotes:
            self.assertFalse(set(req) - fp._QUOTE_KEYS,
                             "quote keys off-contract: %r" % (set(req) - fp._QUOTE_KEYS))
            res = svc.quote(json.loads(json.dumps(req)))
            self.assertIs(res["ok"], True, "quote failed: %r" % req)
            self.assertIs(res["read_only"], True)
            self.assertIn(res["recommended_action"], ("dispatch", "queue"))

        # Sim + quote results from the service render as valid HTML in every pane.
        sim = svc.simulate(json.loads(json.dumps(ui_scenarios[0])))
        quote = svc.quote(json.loads(json.dumps(ui_quotes[0])))
        sim_block = {
            "ok": True, "read_only": True,
            "pass1_capacity": sim["pass1_capacity"],
            "pass2_quota_runway": sim["pass2_quota_runway"],
            "warnings": sim["warnings"], "bottlenecks": sim["bottlenecks"],
            "recommended_settings": sim["recommended_settings"],
            "summary": sim["summary"],
        }
        quote_block = {
            "ok": True, "read_only": True,
            **{k: quote[k] for k in (
                "work_size", "bead_count", "est_pups", "target_project", "pack_id",
                "priority", "recommended_action", "rationale",
                "projected_eta_hours", "projected_cost_usd",
                "projected_quota_delta_pct", "worker_split", "guardrails_triggered",
            )},
            "snapshot_summary": quote["snapshot_summary"],
        }
        pace_block = json.loads(json.dumps(pace))
        policy_resp = svc.get_policy()
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_fleet_roundtrip.js"
            harness = self._roundtrip_harness(json.dumps({
                "snapshot": snap, "pace": pace_block, "sim": sim_block,
                "quote": quote_block, "policy": policy_resp,
            }))
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=90,
            )
        self.assertEqual(proc.returncode, 0,
                         "round-trip render failed:\n%s\n%s" % (proc.stdout, proc.stderr))
        self.assertIn("FLEET_ROUNDTRIP_OK", proc.stdout)

    def _roundtrip_harness(self, payload_json: str) -> str:
        html = INDEX_HTML.read_text(encoding="utf-8")
        esc_start = html.index("function esc(str) {")
        esc_end = html.index("const ANSI_ESCAPE_RE", esc_start)
        h0 = html.index(MARKER_HELPERS)
        h1 = html.index(MARKER_HELPERS_END)
        return "\n".join((
            html[esc_start:esc_end],
            html[h0:h1],
            "const DATA = " + payload_json + ";",
            r'''
const assert = require("assert");
const snap = DATA.snapshot, pace = DATA.pace, sim = DATA.sim,
      quote = DATA.quote, policy = DATA.policy;
assert.ok(snap.ok && sim.ok && quote.ok);
let out = renderBeadsFleetStripHtml(snap, pace, {});
assert.ok(out.includes('id="beadsFleetWhatIfBtn"'), "strip opener");
assert.ok(out.includes("Quota Runway"), "strip quota chip");
out = renderUsageFleetPanelHtml(snap, pace, {});
assert.ok(out.includes("Primary Local Compute"), "usage subcard");
out = renderWhatIfPass1Html(sim, null, {});
assert.ok(out.includes("Projected ETA"), "pass1 KPI grid");
out = renderWhatIfPass2Html(quote, policy, sim);
assert.ok(out.includes("Read-Only Quote Preview"), "pass2 badge");
assert.ok(out.includes("basalt_pup_cap"), "policy grid");
const summary = formatFleetQuoteSummaryText(quote, sim, {});
assert.ok(summary.includes("read-only preview"), "summary note");
console.log("FLEET_ROUNDTRIP_OK");
''',
        ))


if __name__ == "__main__":
    unittest.main()
