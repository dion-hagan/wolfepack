#!/usr/bin/env python3
"""Hermetic tests for Dispatch Card rough cost estimates via /api/fleet/quote (wp-e3l.21).

Covers:
1. Backend unit tests for ``fleet_planner.build_fleet_quote()``:
   - ``"queue"`` rationale includes projected ETA, spillover cost + optional
     ``glm-pro`` review note, and projected quota delta % (matching ``"dispatch"``
     and ``"off_peak"``).
   - Compact ``dispatch_cost_estimate`` summary object on ``fleet_quote.v1``
     responses (preserving all existing keys): ``plan_quota_delta_pct``,
     ``api_cash_usd``, ``review_cash_usd_est``, ``total_cash_usd_est``,
     ``eta_hours``, ``worker_summary``, and ``display_label``.
   - Strict ``wp-dcu.4`` Plan % vs ``$`` cash separation across local Basalt
     (``$0``), Antigravity Helium Plan (``$0`` API cash, plan quota %),
     OpenRouter spillover (paid API cash), and routine vs deep ``glm-pro``
     review estimates.
2. Hermetic HTTP tests against ``WolfeDenServer`` on ``127.0.0.1:0`` verifying
   ``POST /api/fleet/quote`` exposes ``dispatch_cost_estimate`` with zero disk
   writes outside the test sandbox.
3. Node.js unit tests over verbatim code extracted from
   ``packages/wolfeden/index.html``: syntax check (``node --check``), cache key
   normalization, request coalescing + TTL, graceful fallback on failure, XSS
   escaping, rough cost chip rendering, and Queue-recommended ``If Dispatch Now:``
   strip + inline button hint toggling.
4. Playwright Chromium Dark + Light E2E against a live ephemeral server:
   non-blocking hydration of ``/api/fleet/quote`` alongside
   ``/api/fleet/snapshot``, visible rough cost chips on all dispatch cards,
   highlighted ``If Dispatch Now:`` strip + inline button hint on Queue-recommended
   cards only, WCAG AA contrast (``>= 4.5``) in Dark & Light modes, and zero
   console/page errors.
"""
from __future__ import annotations

import contextlib
import datetime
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
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import fleet_planner as fp  # noqa: E402
import janitor as _janitor  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on environment
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

NOW = 1_760_000_000.0


def _session(sid: str, role: str, *, status: str = "running", **extra) -> dict:
    row = {"id": sid, "status": status, "role": role}
    row.update(extra)
    return row


def _chain_entry(
    pack_id: str,
    platform: str,
    *,
    active: bool = False,
    used_pct: float | None = None,
    burn: float | None = None,
    days_to_reset: float | None = None,
    exhausted: bool = False,
    has_cap: bool | None = None,
    **extra,
) -> dict:
    entry = {
        "pack_id": pack_id,
        "pack_name": pack_id.replace("-", " ").title(),
        "platform": platform,
        "platform_label": platform,
        "priority": 1,
        "is_active": active,
        "is_primary": active,
        "enabled": True,
        "exhausted": exhausted,
        "healthy": not exhausted,
    }
    if used_pct is not None:
        entry["seven_day_pct"] = used_pct
    if burn is not None:
        entry["burn_rate_pct_per_day"] = burn
    if days_to_reset is not None:
        entry["days_to_reset"] = days_to_reset
    if has_cap is not None:
        entry["has_quota_cap"] = has_cap
    entry.update(extra)
    return entry


def _healthy_guard() -> dict:
    return {
        "active_pack": {
            "id": "claude-main",
            "name": "Claude Main",
            "platform": "claude",
            "platform_label": "Claude",
        },
        "priority_chain": [
            _chain_entry(
                "claude-main",
                "claude",
                active=True,
                used_pct=18.0,
                burn=6.0,
                days_to_reset=5.0,
            ),
        ],
        "effective_low_spend": False,
    }


def _overshooting_guard() -> dict:
    return {
        "active_pack": {
            "id": "claude-main",
            "name": "Claude Main",
            "platform": "claude",
            "platform_label": "Claude",
        },
        "priority_chain": [
            _chain_entry(
                "claude-main",
                "claude",
                active=True,
                used_pct=88.0,
                burn=14.0,
                days_to_reset=4.0,
            ),
        ],
        "effective_low_spend": False,
    }


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# ---------------------------------------------------------------------------
# 1. Backend quote enrichment unit tests
# ---------------------------------------------------------------------------


class TestBuildFleetQuoteDispatchEstimate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-dc-quote-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.policy_path = self.tmp / "fleet-policy.json"
        self.audit_path = self.tmp / "fleet-apply-audit.jsonl"
        patcher = mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path),
                "WOLFEPACK_FLEET_AUDIT_FILE": str(self.audit_path),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _quote(self, req: dict, *, sessions=None, guard=None, policy=None) -> dict:
        if sessions is None:
            sessions = [_session("thr-alpha", "alpha", provider_id="claude")]
        if guard is None:
            guard = _healthy_guard()
        snap = fp.build_fleet_snapshot(
            sessions=sessions,
            spend_guard=guard,
            projects=[],
            policy=policy,
            now_epoch=NOW,
        )
        return fp.build_fleet_quote(
            req,
            snapshot=snap,
            pace=snap.get("pace"),
            policy=policy,
            now_epoch=NOW,
        )

    def test_queue_rationale_includes_eta_spillover_review_note_and_quota_delta(self) -> None:
        # Overshooting + off_peak_eligible=False triggers recommended_action == "queue".
        q = self._quote(
            {
                "work_size": "feature",
                "bead_count": 3,
                "est_pups": 2,
                "off_peak_eligible": False,
            },
            guard=_overshooting_guard(),
        )
        self.assertEqual(q["recommended_action"], "queue")
        rat = q["rationale"]
        self.assertIn("Queue this feature", rat)
        self.assertIn("If dispatched now:", rat)
        self.assertIn(f"ETA ~{q['projected_eta_hours']} h", rat)
        self.assertIn(f"~${q['projected_cost_usd']:.4f} spillover", rat)
        self.assertIn("glm-pro", rat)
        self.assertIn(f"+{q['projected_quota_delta_pct']:.2f}% quota over the batch", rat)

    def test_preserves_fleet_quote_v1_keys_and_exposes_dispatch_cost_estimate(self) -> None:
        q = self._quote({"work_size": "task", "bead_count": 1, "est_pups": 2})
        self.assertEqual(q["schema_version"], "fleet_quote.v1")
        for key in (
            "ok",
            "read_only",
            "quote_id",
            "quote_hash",
            "policy_fingerprint",
            "recommended_action",
            "rationale",
            "projected_eta_hours",
            "projected_cost_usd",
            "projected_quota_delta_pct",
            "worker_split",
            "before_vs_after",
            "sara_brief",
            "dispatch_card",
            "dispatch_cost_estimate",
        ):
            self.assertIn(key, q, f"missing expected fleet_quote.v1 key: {key}")

        est = q["dispatch_cost_estimate"]
        for key in (
            "plan_quota_delta_pct",
            "api_cash_usd",
            "review_cash_usd_est",
            "total_cash_usd_est",
            "eta_hours",
            "worker_summary",
            "display_label",
        ):
            self.assertIn(key, est, f"missing dispatch_cost_estimate key: {key}")

        # Routine P2 task on free Basalt slots: $0 API cash, $0 local-basalt review.
        self.assertEqual(est["api_cash_usd"], 0.0)
        self.assertEqual(est["review_cash_usd_est"], 0.0)
        self.assertEqual(est["total_cash_usd_est"], 0.0)
        self.assertEqual(est["review_model"], "local-basalt")
        self.assertEqual(est["worker_summary"], "2 Basalt Pups ($0)")
        self.assertGreater(est["plan_quota_delta_pct"], 0.0)
        self.assertIn("plan quota", est["display_label"])
        self.assertIn("$0 cash", est["display_label"])
        self.assertIn("ETA", est["display_label"])

    def test_plan_vs_cash_separation_helium_vs_openrouter_vs_deep_review(self) -> None:
        # Fill all 4 Basalt slots so new Pups spill over cleanly.
        busy_sessions = [
            _session("thr-alpha", "alpha", provider_id="claude"),
            _session("pup-b1", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("pup-b2", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("pup-r1", "reviewer", provider_id="local-basalt", model="local-basalt"),
            _session("pup-r2", "reviewer", provider_id="local-basalt", model="local-basalt"),
        ]

        # 1) Helium spillover (Antigravity subscription plan): $0 API spillover cash,
        #    deep glm-pro review cash ($0.12) because Basalt reviewers are full.
        q_helium = self._quote(
            {"work_size": "feature", "bead_count": 3, "est_pups": 2},
            sessions=busy_sessions,
            policy={"spillover_model": "helium", "allow_openrouter_spillover": True},
        )
        est_h = q_helium["dispatch_cost_estimate"]
        self.assertEqual(est_h["worker_summary"], "2 Helium Pups")
        self.assertEqual(est_h["api_cash_usd"], 0.0)
        self.assertEqual(est_h["review_cash_usd_est"], 0.12)
        self.assertEqual(est_h["total_cash_usd_est"], 0.12)
        self.assertTrue(est_h["spillover_uses_plan_quota"])
        self.assertIn("plan quota", est_h["display_label"])
        self.assertIn("~$0.12 cash (review)", est_h["display_label"])

        # 2) OpenRouter spillover (deepseek): paid API spillover cash > 0 + glm-pro review cash.
        q_or = self._quote(
            {"work_size": "feature", "bead_count": 4, "est_pups": 2},
            sessions=busy_sessions,
            policy={"spillover_model": "deepseek", "allow_openrouter_spillover": True},
        )
        est_or = q_or["dispatch_cost_estimate"]
        self.assertEqual(est_or["worker_summary"], "2 OpenRouter Pups")
        self.assertGreater(est_or["api_cash_usd"], 0.0)
        self.assertEqual(est_or["review_cash_usd_est"], 0.12)
        self.assertAlmostEqual(
            est_or["total_cash_usd_est"],
            round(est_or["api_cash_usd"] + 0.12, 4),
            places=4,
        )
        self.assertFalse(est_or["spillover_uses_plan_quota"])
        self.assertIn(f"~${est_or['total_cash_usd_est']:.2f} cash", est_or["display_label"])

        # 3) Spillover disabled while Basalt is full -> queued Pups, stalled ETA.
        q_stalled = self._quote(
            {"work_size": "task", "bead_count": 2, "est_pups": 2},
            sessions=busy_sessions,
            policy={"allow_openrouter_spillover": False},
        )
        est_s = q_stalled["dispatch_cost_estimate"]
        self.assertEqual(q_stalled["recommended_action"], "queue")
        self.assertEqual(est_s["worker_summary"], "2 queued Pups")
        self.assertIsNone(est_s["eta_hours"])
        self.assertIn("ETA queued", est_s["display_label"])
        self.assertIn("If dispatched now: ETA unknown (stalled)", q_stalled["rationale"])

        # Zero state writes occurred.
        self.assertFalse(self.policy_path.exists())
        self.assertFalse(self.audit_path.exists())


# ---------------------------------------------------------------------------
# 2. Hermetic HTTP API test
# ---------------------------------------------------------------------------


class TestDispatchQuoteHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = contextlib.ExitStack()
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-dc-http-"))
        self._stack.callback(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.policy_path = self.tmp / "fleet-policy.json"
        self.audit_path = self.tmp / "fleet-apply-audit.jsonl"
        env_patch = mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path),
                "WOLFEPACK_FLEET_AUDIT_FILE": str(self.audit_path),
            },
        )
        self._stack.enter_context(env_patch)
        reset_server_caches()
        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        def _stop() -> None:
            self.httpd.shutdown()
            self.httpd.server_close()
            reset_server_caches()

        self._stack.callback(_stop)

    def tearDown(self) -> None:
        self._stack.close()

    def test_post_fleet_quote_returns_dispatch_cost_estimate(self) -> None:
        payload = json.dumps({
            "work_size": "feature",
            "bead_count": 3,
            "est_pups": 2,
            "target_project": "wolfepack",
        }).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/api/fleet/quote",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["schema_version"], "fleet_quote.v1")
        est = data["dispatch_cost_estimate"]
        self.assertIsInstance(est, dict)
        self.assertIn("plan_quota_delta_pct", est)
        self.assertIn("api_cash_usd", est)
        self.assertIn("review_cash_usd_est", est)
        self.assertIn("eta_hours", est)
        self.assertIn("worker_summary", est)
        self.assertIn("display_label", est)
        self.assertIn("plan quota", est["display_label"])
        self.assertFalse(self.policy_path.exists())
        self.assertFalse(self.audit_path.exists())


# ---------------------------------------------------------------------------
# 3. Node.js unit tests over verbatim JS from packages/wolfeden/index.html
# ---------------------------------------------------------------------------


_JS_QUOTE_TESTS = r'''
const assert = require("assert");

// 1) Cache key normalization across {work_size, bead_count, est_pups, target_project}.
assert.strictEqual(
  buildDispatchQuoteCacheKey({ work_size: "FEATURE", bead_count: 3, est_pups: 2, target_project: " WolfePack " }),
  buildDispatchQuoteCacheKey({ work_size: "feature", bead_count: "3", est_pups: "2", target_project: "wolfepack" }),
  "quote cache keys must normalize case and whitespace"
);
assert.notStrictEqual(
  buildDispatchQuoteCacheKey({ work_size: "feature", bead_count: 3, est_pups: 2, target_project: "wolfepack" }),
  buildDispatchQuoteCacheKey({ work_size: "feature", bead_count: 4, est_pups: 2, target_project: "wolfepack" }),
  "different bead counts must have distinct cache keys"
);

// 2) Coalescing + TTL caching + graceful failure fallback.
(async function () {
  clearDispatchCardQuoteCache();
  let calls = 0;
  let lastBody = null;
  const mockQuoteResp = {
    ok: true,
    recommended_action: "queue",
    rationale: "Queue this feature: overshooting.",
    dispatch_cost_estimate: {
      plan_quota_delta_pct: 1.8,
      api_cash_usd: 0.0,
      review_cash_usd_est: 0.12,
      total_cash_usd_est: 0.12,
      review_model: "glm-pro",
      eta_hours: 1.3,
      worker_summary: "2 Helium Pups",
      display_label: "+1.8% plan quota · ~$0.12 cash (review) · ~1.3h ETA",
    },
  };
  const countingFetch = function (url, init) {
    calls += 1;
    assert.strictEqual(url, "/api/fleet/quote");
    assert.strictEqual(init.method, "POST");
    lastBody = JSON.parse(init.body);
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async function () { return mockQuoteResp; },
    });
  };
  const params = { work_size: "feature", bead_count: 3, est_pups: 2, target_project: "wolfepack" };
  const [r1, r2] = await Promise.all([
    fetchDispatchQuoteEstimate(params, { fetchImpl: countingFetch, nowMs: 1000 }),
    fetchDispatchQuoteEstimate(params, { fetchImpl: countingFetch, nowMs: 1000 }),
  ]);
  assert.strictEqual(calls, 1, "simultaneous identical quote requests must coalesce");
  assert.deepStrictEqual(lastBody, params);
  assert.strictEqual(r1.ok, true);
  assert.strictEqual(r1.displayLabel, "+1.8% plan quota · ~$0.12 cash (review) · ~1.3h ETA");
  assert.strictEqual(r1.workerSummary, "2 Helium Pups");
  assert.strictEqual(r2.buttonHint, "+1.8% plan · ~$0.12 · ~1.3h");

  // Cached hit inside TTL does not refetch; after TTL refetches.
  await fetchDispatchQuoteEstimate(params, { fetchImpl: countingFetch, nowMs: 1000 + DISPATCH_CARD_QUOTE_TTL_MS - 1 });
  assert.strictEqual(calls, 1, "inside TTL must hit cache");
  await fetchDispatchQuoteEstimate(params, { fetchImpl: countingFetch, nowMs: 1000 + DISPATCH_CARD_QUOTE_TTL_MS + 1 });
  assert.strictEqual(calls, 2, "past TTL must refetch");

  // Graceful fallback on HTTP 500 or network error.
  clearDispatchCardQuoteCache();
  const failRes = await fetchDispatchQuoteEstimate(params, {
    fetchImpl: function () { return Promise.reject(new Error("offline")); },
    nowMs: 2000,
  });
  assert.strictEqual(failRes.ok, false);
  assert.strictEqual(failRes.unavailable, true);
  assert.ok(renderDispatchQuoteRowHtml(failRes).indexOf("Cost estimate unavailable") !== -1);

  // 3) XSS escaping over every dynamic quote field.
  const xssEst = normalizeDispatchQuoteEstimate({
    ok: true,
    recommended_action: "queue",
    dispatch_cost_estimate: {
      plan_quota_delta_pct: 2.0,
      api_cash_usd: 0.05,
      review_cash_usd_est: 0.12,
      total_cash_usd_est: 0.17,
      eta_hours: 1.5,
      worker_summary: '<img src=x onerror="alert(1)">',
      display_label: '<script>evil()</script>',
    },
  });
  const quoteRowHtml = renderDispatchQuoteRowHtml(xssEst);
  const overrideHtml = renderDispatchOverrideStripHtml(xssEst);
  assert.strictEqual(quoteRowHtml.indexOf("<script>"), -1, "script tag escaped in quote row");
  assert.strictEqual(quoteRowHtml.indexOf("<img"), -1, "img tag escaped in quote row");
  assert.strictEqual(overrideHtml.indexOf("<script>"), -1, "script tag escaped in override strip");
  assert.strictEqual(overrideHtml.indexOf("<img"), -1, "img tag escaped in override strip");

  // 4) applyDispatchQuoteToCardDom: Queue shows "If Dispatch Now:" + inline button hint; Dispatch hides them.
  function makeQuoteDom(recAction) {
    const quoteSlot = { innerHTML: "" };
    const overrideStrip = {
      innerHTML: "",
      hidden: true,
      _attrs: { hidden: "" },
      setAttribute: function (k, v) { this._attrs[k] = String(v); },
      removeAttribute: function (k) { delete this._attrs[k]; },
    };
    const btnHint = { textContent: "" };
    const cardEl = {
      getAttribute: function (k) { return k === "data-dispatch-recommended-action" ? recAction : null; },
      querySelector: function (sel) {
        if (sel === "[data-dispatch-quote-slot]") return quoteSlot;
        if (sel === "[data-dispatch-override-strip]") return overrideStrip;
        if (sel === "[data-dispatch-btn-hint]") return btnHint;
        return null;
      },
    };
    return { cardEl, quoteSlot, overrideStrip, btnHint };
  }

  const dispatchEst = normalizeDispatchQuoteEstimate({
    ok: true,
    recommended_action: "dispatch",
    dispatch_cost_estimate: {
      plan_quota_delta_pct: 0.5,
      api_cash_usd: 0.0,
      review_cash_usd_est: 0.0,
      total_cash_usd_est: 0.0,
      eta_hours: 0.65,
      worker_summary: "1 Basalt Pup ($0)",
      display_label: "+0.5% plan quota · $0 cash · ~39m ETA",
    },
  });
  const dDom = makeQuoteDom("dispatch");
  applyDispatchQuoteToCardDom(dDom.cardEl, dispatchEst, "dispatch");
  assert.ok(dDom.quoteSlot.innerHTML.indexOf("+0.5% plan quota · $0 cash · ~39m ETA") !== -1);
  assert.strictEqual(dDom.overrideStrip.hidden, true, "dispatch card hides override strip");
  assert.strictEqual(dDom.btnHint.textContent, "", "dispatch card keeps button hint empty");

  const qDom = makeQuoteDom("queue");
  applyDispatchQuoteToCardDom(qDom.cardEl, r1, "queue");
  assert.ok(qDom.quoteSlot.innerHTML.indexOf("+1.8% plan quota · ~$0.12 cash (review) · ~1.3h ETA") !== -1);
  assert.strictEqual(qDom.overrideStrip.hidden, false, "queue card shows If Dispatch Now strip");
  assert.ok(qDom.overrideStrip.innerHTML.indexOf("If Dispatch Now:") !== -1);
  assert.ok(qDom.overrideStrip.innerHTML.indexOf("2 Helium Pups") !== -1);
  assert.strictEqual(qDom.btnHint.textContent, "(+1.8% plan · ~$0.12 · ~1.3h)");

  console.log("DISPATCH_CARD_QUOTE_NODE_OK");
})().catch(function (err) {
  console.error(err);
  process.exit(1);
});
'''


class TestDispatchCardQuoteFrontendNode(unittest.TestCase):
    def test_inline_scripts_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = INDEX_HTML.read_text(encoding="utf-8")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0)
        with tempfile.TemporaryDirectory(prefix="wolfepack-dc-syntax-") as tmp:
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                p = pathlib.Path(tmp) / f"inline_{idx}.js"
                p.write_text(body, encoding="utf-8", newline="\n")
                proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=20)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"node --check failed on inline script #{idx}:\n{proc.stderr}",
                )

    def test_quote_helpers_in_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = INDEX_HTML.read_text(encoding="utf-8")
        js = _extract_inline_js(html)
        start_marker = "// --- Interactive Dispatch/Queue Action Cards (wp-p64) ---"
        end_marker = "// --- End Interactive Dispatch/Queue Action Cards helpers (wp-p64) ---"
        i_start = js.index(start_marker)
        i_end = js.index(end_marker) + len(end_marker)
        block = js[i_start:i_end]
        esc_stub = (
            'function esc(s) { return String(s == null ? "" : s)'
            '.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")'
            '.replace(/"/g, "&quot;").replace(/\'/g, "&#39;"); }\n'
        )
        with tempfile.TemporaryDirectory(prefix="wolfepack-dc-node-") as tmp:
            script = pathlib.Path(tmp) / "run_quote_helpers.js"
            script.write_text(esc_stub + block + "\n" + _JS_QUOTE_TESTS, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=20)
            self.assertEqual(
                proc.returncode,
                0,
                f"Node quote helper test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
            self.assertIn("DISPATCH_CARD_QUOTE_NODE_OK", proc.stdout)


# ---------------------------------------------------------------------------
# 4. Playwright Chromium Dark + Light E2E
# ---------------------------------------------------------------------------


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestDispatchCardQuotePlaywrightE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = contextlib.ExitStack()
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-dc-e2e-"))
        self._stack.callback(shutil.rmtree, str(self.tmp), ignore_errors=True)

        self.repo_dir = self.tmp / "repo"
        self.runs_dir = self.tmp / "runs"
        self.projects_dir = self.tmp / "projects"
        for d in (self.repo_dir, self.runs_dir, self.projects_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.councils_path = self.tmp / "wolfeden-councils.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.tasks_path = self.tmp / "wolfeden-tasks.json"
        self.creds_path = self.tmp / ".credentials.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.runtime_tokens_path = self.tmp / "runtime-tokens.json"
        self.policy_path = self.tmp / "fleet-policy.json"
        self.audit_path = self.tmp / "fleet-apply-audit.jsonl"
        self.janitor_cfg_path = self.tmp / "janitor.json"
        self.janitor_audit_path = self.tmp / "janitor-audit.jsonl"
        self.schedules_path = self.tmp / "schedules.json"

        self.run_id = "20261221-040000-dcq01"
        self.session_id = f"harness:{self.run_id}"

        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path),
                    "WOLFEPACK_FLEET_AUDIT_FILE": str(self.audit_path),
                },
            )
        )

        def _patch(obj, attr, val):
            old = getattr(obj, attr)
            self._stack.callback(lambda: setattr(obj, attr, old))
            setattr(obj, attr, val)

        _patch(_projects, "PROJECTS_PATH", self.projects_path)
        _patch(_projects, "PROJECTS_DIR", self.projects_dir)
        _patch(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path)
        _patch(_server, "RUNTIME_TOKENS_PATH", self.runtime_tokens_path)
        _patch(_server, "RUNS_DIR", self.runs_dir)
        _patch(_server, "EXTRA_RUNS_DIRS", [])
        _patch(_server, "PROJECTS_DIR", self.projects_dir)
        _patch(_server, "WOLFEDEN_CONFIG_PATH", self.config_path)
        _patch(_server, "WOLFEDEN_TASKS_PATH", self.tasks_path)
        _patch(_server, "CLAUDE_CREDENTIALS_PATH", self.creds_path)
        _patch(_council, "ALPHAS_PATH", self.alphas_path)
        _patch(_council, "COUNCILS_PATH", self.councils_path)
        _patch(_providers, "PROFILES_PATH", self.profiles_path)
        _patch(fp, "DEFAULT_FLEET_POLICY_PATH", self.policy_path)
        _patch(fp, "DEFAULT_FLEET_AUDIT_PATH", self.audit_path)
        _patch(_janitor, "DEFAULT_JANITOR_CONFIG_PATH", self.janitor_cfg_path)
        _patch(_janitor, "DEFAULT_JANITOR_AUDIT_PATH", self.janitor_audit_path)
        _patch(_scheduler, "DEFAULT_SCHEDULES_PATH", self.schedules_path)
        _patch(_scheduler, "default_schedules_path", lambda: self.schedules_path)
        _patch(_server, "DEMO_MODE", False)
        _patch(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False)
        _patch(_server, "_list_claude_sessions", lambda *a, **kw: [])
        if hasattr(_server, "_agy_store"):
            _patch(_server._agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
        _patch(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
        if hasattr(_server, "_list_codex_sessions"):
            _patch(_server, "_list_codex_sessions", lambda *a, **kw: [])

        self._seed_fixtures()
        reset_server_caches()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        def _stop() -> None:
            self.httpd.shutdown()
            self.httpd.server_close()
            reset_server_caches()

        self._stack.callback(_stop)

    def tearDown(self) -> None:
        self._stack.close()

    def _write_json(self, path: pathlib.Path, data) -> None:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")

    def _seed_fixtures(self) -> None:
        self._write_json(self.config_path, {"warm_sessions_enabled": True})
        self._write_json(self.alphas_path, {"alphas": [{"handle": "torin", "name": "Torin", "model": "claude-opus"}]})
        self._write_json(self.profiles_path, {"profiles": [{"id": "claude", "name": "Claude", "slots": {}}]})
        self._write_json(
            self.projects_path,
            {
                "projects": [
                    {
                        "id": "proj_dcq",
                        "slug": "wolfepack",
                        "name": "WolfePack Repo",
                        "cwd": str(self.repo_dir),
                        "lead_alpha_handle": "torin",
                        "status": "active",
                    }
                ],
                "active_project_id": "proj_dcq",
            },
        )
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_json(
            self.runs_dir / f"{self.run_id}.meta.json",
            {
                "session_id": self.run_id,
                "agent_title": "Dispatch Quote E2E Thread",
                "role": "alpha",
                "status": "done",
                "model": "claude-opus",
                "cwd": str(self.repo_dir),
                "started_at": now_iso,
                "updated_at": now_iso,
                "ended_at": now_iso,
            },
        )
        card_dispatch = {
            "target_project": "wolfepack",
            "target_alpha": "@torin",
            "work_size": "task",
            "bead_count": 1,
            "est_pups": 1,
            "title": "Routine task ready for Dispatch Now",
            "summary": "Small P2 task that fits on Basalt.",
            "recommended_action": "dispatch",
            "rationale": "Basalt slots are open.",
            "payload": {"subject": "Routine task", "body": "Ship routine task"},
        }
        card_queue = {
            "target_project": "wolfepack",
            "target_alpha": "@torin",
            "work_size": "feature",
            "bead_count": 4,
            "est_pups": 3,
            "title": "Larger feature recommended to Queue",
            "summary": "Quota pace is tight; queue or override.",
            "recommended_action": "queue",
            "rationale": "Prefer Inbox queue unless urgent.",
            "payload": {"subject": "Queue feature", "body": "Ship feature"},
        }
        md_text = (
            "Two dispatch proposals:\n\n"
            "```dispatch-card\n" + json.dumps(card_dispatch) + "\n```\n\n"
            "```dispatch-card\n" + json.dumps(card_queue) + "\n```\n"
        )
        events = [
            {"type": "system", "subtype": "init", "session_id": self.run_id},
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": md_text}]},
            },
        ]
        with (self.runs_dir / f"{self.run_id}.events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")

    def _run_theme_pass(self, browser, theme: str) -> None:
        ctx = browser.new_context(viewport={"width": 1360, "height": 900})
        if theme == "light":
            ctx.add_init_script(
                "try { localStorage.setItem('wolfeden.theme', 'light'); } catch (_) {}"
                "document.addEventListener('DOMContentLoaded', () => {"
                " document.documentElement.setAttribute('data-theme', 'light');"
                " document.documentElement.classList.add('theme-light');"
                " if (document.body) document.body.classList.add('theme-light', 'light');"
                "});"
            )
        page = ctx.new_page()
        page_errors: list[str] = []
        console_errors: list[str] = []
        quote_requests: list[dict] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

        def _capture_quote(route):
            try:
                quote_requests.append(json.loads(route.request.post_data or "{}"))
            except Exception:
                quote_requests.append({})
            route.continue_()

        page.route("**/api/fleet/quote", _capture_quote)

        try:
            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector(".dispatch-card", timeout=15000)
            cards = page.locator(".dispatch-card")
            self.assertEqual(cards.count(), 2, f"[{theme}] expected 2 dispatch cards")

            # Wait for both cards to hydrate their rough cost chips from real /api/fleet/quote.
            page.wait_for_function(
                "() => document.querySelectorAll('.dispatch-card [data-dispatch-cost-chip]').length === 2",
                timeout=12000,
            )
            self.assertGreaterEqual(len(quote_requests), 2, f"[{theme}] expected POST /api/fleet/quote calls")

            # Card 1 (recommended_action: dispatch): rough cost chip visible, override strip hidden, btn hint empty.
            c1_chip = cards.nth(0).locator("[data-dispatch-cost-chip]").inner_text()
            self.assertIn("plan quota", c1_chip, f"[{theme}] card 1 cost chip missing plan quota: {c1_chip}")
            self.assertIn("cash", c1_chip, f"[{theme}] card 1 cost chip missing cash: {c1_chip}")
            self.assertIn("ETA", c1_chip, f"[{theme}] card 1 cost chip missing ETA: {c1_chip}")
            self.assertFalse(
                cards.nth(0).locator("[data-dispatch-override-strip]").is_visible(),
                f"[{theme}] dispatch-recommended card must hide If Dispatch Now strip",
            )
            self.assertEqual(
                cards.nth(0).locator("[data-dispatch-btn-hint]").inner_text().strip(),
                "",
                f"[{theme}] dispatch-recommended card must not show queue override hint on button",
            )

            # Card 2 (recommended_action: queue): rough cost chip visible AND highlighted "If Dispatch Now:" strip + inline button hint!
            c2_chip = cards.nth(1).locator("[data-dispatch-cost-chip]").inner_text()
            self.assertIn("plan quota", c2_chip, f"[{theme}] card 2 cost chip missing plan quota: {c2_chip}")
            self.assertIn("cash", c2_chip, f"[{theme}] card 2 cost chip missing cash: {c2_chip}")
            self.assertIn("ETA", c2_chip, f"[{theme}] card 2 cost chip missing ETA: {c2_chip}")

            override_strip = cards.nth(1).locator("[data-dispatch-override-strip]")
            self.assertTrue(override_strip.is_visible(), f"[{theme}] queue card must show If Dispatch Now strip")
            override_text = override_strip.inner_text()
            self.assertIn("IF DISPATCH NOW:", override_text.upper())
            self.assertIn("plan quota", override_text)
            self.assertIn("cash", override_text)
            self.assertIn("ETA", override_text)

            btn_hint_text = cards.nth(1).locator("[data-dispatch-btn-hint]").inner_text().strip()
            self.assertTrue(
                btn_hint_text.startswith("(") and "plan" in btn_hint_text,
                f"[{theme}] queue card Dispatch Now button must show compact inline hint: {btn_hint_text!r}",
            )

            # WCAG AA contrast verification (>= 4.5:1) in Dark and Light modes.
            ratios = page.evaluate(
                """() => {
                  function parseRgb(str) {
                    const m = String(str || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/i);
                    if (!m) return null;
                    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
                  }
                  function composite(fg, bg) {
                    const a = fg[3];
                    return [
                      fg[0] * a + bg[0] * (1 - a),
                      fg[1] * a + bg[1] * (1 - a),
                      fg[2] * a + bg[2] * (1 - a),
                      1,
                    ];
                  }
                  function effectiveBg(el) {
                    const chain = [];
                    let cur = el;
                    while (cur && cur.nodeType === 1) {
                      const bg = parseRgb(getComputedStyle(cur).backgroundColor);
                      if (bg && bg[3] > 0) chain.push(bg);
                      cur = cur.parentElement;
                    }
                    const fallback = document.documentElement.getAttribute('data-theme') === 'light'
                      ? [255, 255, 255, 1] : [27, 22, 19, 1];
                    let acc = fallback;
                    for (let i = chain.length - 1; i >= 0; i--) acc = composite(chain[i], acc);
                    return acc;
                  }
                  function lum(rgb) {
                    const c = rgb.slice(0, 3).map(v => {
                      const s = v / 255;
                      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                    });
                    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
                  }
                  function ratio(el) {
                    const fg = parseRgb(getComputedStyle(el).color);
                    const bg = effectiveBg(el);
                    const l1 = lum(composite(fg, bg));
                    const l2 = lum(bg);
                    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                  }
                  const card2 = document.querySelectorAll('.dispatch-card')[1];
                  return {
                    overrideBadge: ratio(card2.querySelector('.dispatch-card-override-badge')),
                    overrideText: ratio(card2.querySelector('.dispatch-card-override-text')),
                    costValue: ratio(card2.querySelector('.dispatch-card-cost-v')),
                  };
                }"""
            )
            for name, val in ratios.items():
                self.assertGreaterEqual(
                    val,
                    4.5,
                    f"[{theme}] {name} contrast ratio {val:.2f} is below WCAG AA 4.5:1",
                )

            self.assertEqual(page_errors, [], f"[{theme}] unexpected page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"[{theme}] unexpected console errors: {console_errors}")
        finally:
            ctx.close()

    def test_dark_and_light_dispatch_card_quote_hydration_e2e(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                self._run_theme_pass(browser, "dark")
                self._run_theme_pass(browser, "light")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
