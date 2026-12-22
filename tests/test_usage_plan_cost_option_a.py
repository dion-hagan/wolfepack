#!/usr/bin/env python3
"""Hermetic Option A (wp-dcu.4) test suite: plan usage vs. real API spend separation.

Verifies the CEO-approved Option A cost model across the stack:

1. ``TestBillingClassificationAndRates`` -- ``_MODEL_RATES`` / ``_compute_usage_stats``
   (helium family priced at Sonnet tier, subscription slugs flagged) plus
   ``_session_billing_info`` across the six billing profiles and
   ``_short_model_label`` prefix/suffix stripping.
2. ``TestPackUsageAnalyticsOptionA`` -- ``_compute_pack_usage_analytics`` on a
   multi-pack, six-scenario fixture: plan rows never inflate cash, duplicate
   OpenRouter runs merge, plan share / live 7d quota / quota estimate math, and
   the non-7d window behavior.
3. ``TestUsageReportByModelOptionA`` -- ``_compute_usage_report`` by_model merge
   + separation, plan-row zero-cash invariants, summary cost keys, and the CCR
   branch fold-in (plan tokens/equiv without cash inflation).
4. ``TestOptionAFrontendNodeAndSyntax`` -- ``node --check`` on every inline
   ``<script>`` block plus ``guide-app.js``, and Node-executed assertions on
   ``window._wolfedenPackAnalyticsHelpers`` / ``window._wolfedenUsageHelpers``
   (cost cells, Plan pills, tooltips, XSS escaping).
5. ``TestOptionAPlaywrightDarkAndLightUI`` -- ephemeral ``127.0.0.1:0`` server +
   headless Chromium across dark AND light themes at desktop 1280x900 and iPad
   768x1024: Usage view rows, breakdown, zero console errors, tablet fit, and
   WCAG AA (>= 4.5) computed contrast for the Option A chips.

Standing Rule #7: zero live-state mutation, zero network. ``install_test_sandbox()``
runs BEFORE ``server`` is imported; every HTTP test binds ``("127.0.0.1", 0)`` and
cleans up in ``tearDown``.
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
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import demo_data as _demo_data  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright  # noqa: F401
    PLAYWRIGHT_AVAILABLE = True
except Exception:  # pragma: no cover - depends on the machine
    PLAYWRIGHT_AVAILABLE = False

# Fixed reference clock so every timestamp / window assertion is deterministic.
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)

# Injected live-quota fixture (Class 2/3/5): antigravity 48%, claude 32%, codex 20%.
FIXTURE_PROVIDER_QUOTAS = {
    "antigravity": {"live_available": True, "seven_day_pct": 48.0},
    "claude": {"live_available": True, "seven_day_pct": 32.0},
    "codex": {"live_available": True, "seven_day_pct": 20.0},
}

# Measured WCAG contrast ratios, filled by the Playwright suite for the final report.
CONTRAST_RESULTS: dict = {}


def _ts(offset_seconds: float) -> str:
    """ISO-8601 string at NOW + offset_seconds (parseable by ``_parse_ts``)."""
    return (NOW + datetime.timedelta(seconds=offset_seconds)).isoformat()


def _now_ts(offset_seconds: float) -> str:
    """ISO-8601 string at the *real* now + offset (for real-clock code paths)."""
    base = datetime.datetime.now(datetime.timezone.utc)
    return (base + datetime.timedelta(seconds=offset_seconds)).isoformat()


@contextlib.contextmanager
def _no_anthropic_key():
    """Neutralize ANTHROPIC_API_KEY: ``_session_billing_info`` treats any non-empty
    value as Claude-API fallback credit, which would flip Claude Plan -> Claude API."""
    with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}, clear=False):
        yield


def _mk_run(sid, *, role=None, model=None, resolved_model=None, status="done",
            project_id=None, pack_id=None, parent_id=None, transport=None,
            source=None, has_fallback_credit=False, actual_model=None,
            inp=0, cr=0, cw=0, out=0, total=None, cost=0.0, is_local=False,
            is_sub=False, provider=None, turns=None, tok_s=None, dur_s=None,
            upd_off=None, start_off=None, real_clock=False):
    """Build one session row shaped the way ``_list_sessions`` returns it."""
    stats = {
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "output_tokens": out,
    }
    stats["total_tokens"] = total if total is not None else (inp + cr + cw + out)
    stats["est_cost_usd"] = cost
    if is_local:
        stats["is_local"] = True
    if is_sub:
        stats["is_subscription"] = True
    if provider:
        stats["provider"] = provider
    if tok_s is not None:
        stats["tok_per_sec"] = tok_s

    s = {"id": sid, "status": status, "stats": stats}
    if role is not None:
        s["role"] = role
    if model is not None:
        s["model"] = model
    if resolved_model is not None:
        s["resolved_model"] = resolved_model
    if project_id is not None:
        s["project_id"] = project_id
    if pack_id is not None:
        s["pack_id"] = pack_id
    if parent_id is not None:
        s["parent_id"] = parent_id
    if transport is not None:
        s["transport"] = transport
    if source is not None:
        s["source"] = source
    if has_fallback_credit:
        s["has_fallback_credit"] = True
    if actual_model is not None:
        s["actual_model"] = actual_model
    if turns is not None:
        s["turn_count"] = turns
    if dur_s is not None:
        s["duration_s"] = dur_s
    ts_fn = _now_ts if real_clock else _ts
    if upd_off is not None:
        s["updated_at"] = ts_fn(upd_off)
    if start_off is not None:
        s["started_at"] = ts_fn(start_off)
    return s


def _six_scenario_sessions(real_clock=False):
    """The CEO-approved six-scenario fleet: 3 Packs, 9 runs.

    Neon Pack  : Antigravity Plan Neon alpha (300k tok), Antigravity Plan Helium
                 pup (100k tok), OpenRouter Gemini pup ($0.85), two duplicate
                 OpenRouter DeepSeek pups ($0.42 + $0.18), Local Basalt pup.
    Claude Pack: Claude Plan alpha ($12.50 equiv), OpenRouter GLM-5.4 reviewer ($0.26).
    Codex Pack : Codex Plan alpha ($4.10 equiv).

    All runs updated 1h ago so they land inside 24h / 7d / 30d windows.
    """
    kw = {"real_clock": real_clock}
    upd, start = -3600, -5400
    return [
        # 1. Antigravity Plan Neon (alpha) -- 300k tokens, est 0 -> server computes equiv.
        _mk_run("sess_neon_agy_neon", role="alpha", project_id="proj_neon",
                pack_id="pack_neon", model="antigravity-pro",
                resolved_model="gemini-4-neon", transport="agy_cli",
                inp=200000, cr=50000, cw=25000, out=25000, cost=0.0,
                is_sub=True, provider="Antigravity", turns=4,
                upd_off=upd, start_off=start, **kw),
        # 2. Antigravity Plan Helium (pup) -- 100k tokens, est 0 -> computed equiv.
        _mk_run("sess_neon_agy_helium", role="pup", project_id="proj_neon",
                pack_id="pack_neon", model="antigravity-helium",
                resolved_model="gemini-helium-high", transport="agy_cli",
                inp=60000, cr=20000, cw=10000, out=10000, cost=0.0,
                is_sub=True, provider="Antigravity", turns=3,
                upd_off=upd, start_off=start, **kw),
        # 3. OpenRouter Gemini pup -- real API cash $0.85.
        _mk_run("sess_neon_or_gemini", role="pup", project_id="proj_neon",
                pack_id="pack_neon", model="gemini-4-neon",
                resolved_model="OpenRouter/google/gemini-4-neon",
                inp=100000, cr=0, cw=0, out=20000, cost=0.85,
                provider="OpenRouter", turns=3,
                upd_off=upd, start_off=start, **kw),
        # 4+5. Duplicate OpenRouter DeepSeek pups -- $0.42 + $0.18 must merge.
        _mk_run("sess_neon_or_deepseek_a", role="pup", project_id="proj_neon",
                pack_id="pack_neon",
                model="OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
                inp=40000, cr=0, cw=0, out=6000, cost=0.42,
                provider="OpenRouter", turns=2, tok_s=60.0,
                upd_off=upd, start_off=start, **kw),
        _mk_run("sess_neon_or_deepseek_b", role="pup", project_id="proj_neon",
                pack_id="pack_neon", model="deepseek/deepseek-v4.1-flash",
                inp=15000, cr=0, cw=0, out=2000, cost=0.18,
                provider="OpenRouter", turns=3, tok_s=40.0,
                upd_off=upd, start_off=start, **kw),
        # 6. Local Basalt pup -- $0 cash, no plan credit.
        _mk_run("sess_neon_local_basalt", role="pup", project_id="proj_neon",
                pack_id="pack_neon", model="local-basalt",
                resolved_model="basalt/qwen4-35b-a3b",
                inp=50000, cr=0, cw=0, out=5000, cost=0.0,
                is_local=True, provider="Local Basalt", turns=2,
                upd_off=upd, start_off=start, **kw),
        # 7. Claude Plan alpha -- $12.50 hypothetical API-equivalent, never cash.
        _mk_run("sess_claude_plan_alpha", role="alpha", project_id="proj_claude",
                pack_id="pack_claude", model="claude-opus-5.5",
                transport="claude_cli",
                inp=120000, cr=50000, cw=20000, out=10000, cost=12.50,
                is_sub=True, provider="Claude Sub", turns=5,
                upd_off=upd, start_off=start, **kw),
        # 8. OpenRouter GLM-5.4 reviewer -- real API cash $0.26.
        _mk_run("sess_claude_or_glm", role="reviewer", project_id="proj_claude",
                pack_id="pack_claude", model="OpenRouter/z-ai/glm-5.4",
                inp=80000, cr=0, cw=0, out=8000, cost=0.26,
                provider="OpenRouter", turns=2,
                upd_off=upd, start_off=start, **kw),
        # 9. Codex Plan alpha -- $4.10 hypothetical API-equivalent, never cash.
        _mk_run("sess_codex_plan_alpha", role="alpha", project_id="proj_codex",
                pack_id="pack_codex", model="codex-gpt",
                resolved_model="gpt-6.2-sol", transport="codex_cli",
                inp=100000, cr=30000, cw=12000, out=8000, cost=4.10,
                is_sub=True, provider="Codex", turns=4,
                upd_off=upd, start_off=start, **kw),
    ]


def _option_a_projects_state():
    """Three v3 projects, one Pack each, matching the six-scenario fixture."""
    def proj(pid, name, slug, pack_id, pack_name, stack, color):
        return {
            "id": pid, "name": name, "slug": slug,
            "primary_pack_id": pack_id, "thread_packs": {},
            "packs": [{"id": pack_id, "name": pack_name, "model_stack_id": stack,
                       "color": color, "slug": stack, "priority": 0, "state": "active"}],
        }
    return {
        "projects": [
            proj("proj_neon", "Neon Project", "neon-project", "pack_neon",
                 "Neon Pack", "neon", "#5bc0eb"),
            proj("proj_claude", "Claude Project", "claude-project", "pack_claude",
                 "Claude Pack", "claude", "#e89c52"),
            proj("proj_codex", "Codex Project", "codex-project", "pack_codex",
                 "Codex Pack", "codex", "#6bc48c"),
        ],
        "thread_projects": {},
    }


def _compute_pack_usage(**kwargs):
    """Call ``_compute_pack_usage_analytics`` with ``load_profiles_state`` pinned."""
    with mock.patch.object(
        _providers, "load_profiles_state",
        return_value={"profiles": [], "active_profile_id": None},
    ):
        return _server._compute_pack_usage_analytics(**kwargs)


@contextlib.contextmanager
def _report_patches(ccr_rows=None, daily_rows=None):
    """Hermetic patches for ``_compute_usage_report``: no CCR sqlite, no transcript
    scan, no live quota fetch, no ANTHROPIC_API_KEY credit flip."""
    with contextlib.ExitStack() as st:
        st.enter_context(_no_anthropic_key())
        st.enter_context(mock.patch.object(_server, "_query_ccr_usage",
                                           return_value=ccr_rows))
        st.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage",
                                           return_value=daily_rows or []))
        st.enter_context(mock.patch.object(_server, "_has_claude_projects_root",
                                           return_value=False))
        st.enter_context(mock.patch.object(_server, "_fetch_all_provider_quotas",
                                           return_value=json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS))))
        yield


def _run_report(window="7d", sessions=None, ccr_rows=None, daily_rows=None):
    sessions = _six_scenario_sessions(real_clock=True) if sessions is None else sessions
    with _report_patches(ccr_rows=ccr_rows, daily_rows=daily_rows):
        return _server._compute_usage_report(
            window=window,
            harness_sessions=sessions,
            provider_quotas=json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS)),
        )


def _by_model_map(report):
    return {(r["billing_source"], str(r["model"]).lower()): r for r in report["by_model"]}


# ---------------------------------------------------------------------------
# 1. Billing classification & rate table
# ---------------------------------------------------------------------------


class TestBillingClassificationAndRates(unittest.TestCase):
    USAGE = {"input_tokens": 100000, "cache_read_input_tokens": 40000,
             "cache_creation_input_tokens": 10000, "output_tokens": 20000}

    def test_helium_family_pricing_matches_sonnet_tier(self):
        # Helium family must price exactly like gemini-4-carbon / antigravity
        # (2.0 in, 0.10 cache-read, 2.0 cache-write, 10.0 out per M) and be flagged
        # as subscription, non-local.
        expected = (100000 * 2.0 + 40000 * 0.10 + 10000 * 2.0 + 20000 * 10.0) / 1_000_000.0
        self.assertAlmostEqual(expected, 0.424, places=6)
        for model in ("gemini-helium", "antigravity-helium", "helium",
                      "gemini-4-carbon", "antigravity"):
            with self.subTest(model=model):
                st = _server._compute_usage_stats(model, model, self.USAGE)
                self.assertGreater(st["est_cost_usd"], 0.0)
                self.assertAlmostEqual(st["est_cost_usd"], 0.424, places=4)
                self.assertIs(st["is_local"], False)
                if model in ("gemini-helium", "antigravity-helium", "helium"):
                    self.assertIs(st["is_subscription"], True)
                    self.assertEqual(st["provider"], "Antigravity")
        # A helium run resolved through the Antigravity CLI slug classifies the same.
        st = _server._compute_usage_stats("antigravity-helium", "gemini-helium-high", self.USAGE)
        self.assertAlmostEqual(st["est_cost_usd"], 0.424, places=4)
        self.assertIs(st["is_subscription"], True)

    def test_subscription_models_flagged_as_subscription(self):
        for model in ("antigravity-pro", "codex-gpt", "codex-mini"):
            with self.subTest(model=model):
                st = _server._compute_usage_stats(model, "", self.USAGE)
                self.assertIs(st["is_subscription"], True)
                self.assertIs(st["is_local"], False)
                self.assertGreater(st["est_cost_usd"], 0.0)

    def test_short_model_label_strips_provider_prefixes_and_context_suffix(self):
        cases = [
            (("OpenRouter/z-ai/glm-5.4", None), "z-ai/glm-5.4"),
            (("OpenRouter/deepseek/deepseek-v4.1-flash[1m]", None), "deepseek/deepseek-v4.1-flash"),
            (("OPENROUTER/deepseek/deepseek-v4.1-flash[1M]", None), "deepseek/deepseek-v4.1-flash"),
            (("vLLM/qwen/qwen4-35b-a3b", None), "qwen/qwen4-35b-a3b"),
            (("vllm/llama-x", None), "llama-x"),
            (("basalt/qwen4-35b-a3b", None), "qwen4-35b-a3b"),
            (("Basalt/llama-x", None), "llama-x"),
            (("alias", "OpenRouter/google/gemini-4-neon"), "google/gemini-4-neon"),
            ((None, None), "unknown"),
            (("", ""), "unknown"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(_server._short_model_label(*args), expected)

    def _billing(self, entry):
        with _no_anthropic_key():
            return _server._session_billing_info(entry)

    def test_antigravity_plan_neon_classification(self):
        #agy_cli transport.
        self.assertEqual(
            self._billing({"model": "antigravity-pro", "resolved_model": "gemini-4-neon",
                           "transport": "agy_cli"}),
            ("plan", "Antigravity Plan"))
        # Without transport: source "harness" or "" must still classify via the
        # harness fallback (native subscription slugs are plan usage).
        for src in ("harness", ""):
            with self.subTest(source=src):
                self.assertEqual(
                    self._billing({"model": "antigravity-pro",
                                   "resolved_model": "gemini-4-neon", "source": src}),
                    ("plan", "Antigravity Plan"))

    def test_antigravity_plan_helium_classification(self):
        self.assertEqual(
            self._billing({"model": "antigravity-helium", "resolved_model": "gemini-helium-high",
                           "transport": "agy_cli"}),
            ("plan", "Antigravity Plan"))
        for src in ("harness", ""):
            with self.subTest(source=src):
                self.assertEqual(
                    self._billing({"model": "antigravity-helium",
                                   "resolved_model": "gemini-helium-high", "source": src}),
                    ("plan", "Antigravity Plan"))

    def test_claude_plan_and_fallback_credit_classification(self):
        self.assertEqual(
            self._billing({"model": "claude-opus-5.5", "transport": "claude_cli"}),
            ("plan", "Claude Plan"))
        self.assertEqual(
            self._billing({"model": "claude-opus-5.5", "transport": "claude_cli",
                           "has_fallback_credit": True}),
            ("claude_api", "Claude API"))
        # No transport metadata at all -> harness fallback still says Claude Plan.
        self.assertEqual(
            self._billing({"model": "claude-opus-5.5", "source": "harness"}),
            ("plan", "Claude Plan"))

    def test_codex_plan_classification(self):
        self.assertEqual(
            self._billing({"model": "codex-gpt", "resolved_model": "gpt-6.2-sol",
                           "transport": "codex_cli"}),
            ("plan", "Codex Plan"))
        for src in ("harness", ""):
            with self.subTest(source=src):
                self.assertEqual(
                    self._billing({"model": "codex-gpt", "resolved_model": "gpt-6.2-sol",
                                   "source": src}),
                    ("plan", "Codex Plan"))

    def test_openrouter_api_profiles_classification(self):
        models = [
            "OpenRouter/z-ai/glm-5.4",
            "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
            "deepseek/deepseek-v4.1-flash",
            "OpenRouter/google/gemini-4-neon",
            "google/gemini-4-neon",
        ]
        for m in models:
            with self.subTest(model=m):
                self.assertEqual(self._billing({"model": m}),
                                 ("openrouter_api", "OpenRouter API"))

    def test_local_basalt_profiles_classification(self):
        self.assertEqual(self._billing({"model": "local-basalt"}),
                         ("local", "Local Basalt ($0)"))
        self.assertEqual(self._billing({"model": "qwen4-35b-a3b",
                                        "resolved_model": "basalt/qwen4-35b-a3b"}),
                         ("local", "Local Basalt ($0)"))

    def test_plan_provider_attribution(self):
        self.assertEqual(_server._plan_provider_for_session(
            {"model": "antigravity-pro"}, "plan", "Antigravity Plan"), "antigravity")
        self.assertEqual(_server._plan_provider_for_session(
            {"model": "codex-gpt"}, "plan", "Codex Plan"), "codex")
        self.assertEqual(_server._plan_provider_for_session(
            {"model": "claude-opus-5.5"}, "plan", "Claude Plan"), "claude")
        self.assertIsNone(_server._plan_provider_for_session(
            {"model": "deepseek/x"}, "openrouter_api", "OpenRouter API"))

    def test_live_seven_day_pct_guards(self):
        pq = FIXTURE_PROVIDER_QUOTAS
        self.assertEqual(_server._live_seven_day_pct(pq, "antigravity"), 48.0)
        self.assertEqual(_server._live_seven_day_pct(pq, "claude"), 32.0)
        self.assertEqual(_server._live_seven_day_pct(pq, "codex"), 20.0)
        self.assertIsNone(_server._live_seven_day_pct(pq, "openrouter"))
        self.assertIsNone(_server._live_seven_day_pct(None, "claude"))
        self.assertIsNone(_server._live_seven_day_pct(
            {"claude": {"live_available": False, "seven_day_pct": 32.0}}, "claude"))
        self.assertIsNone(_server._live_seven_day_pct(
            {"claude": {"error": "boom", "seven_day_pct": 32.0}}, "claude"))
        self.assertIsNone(_server._live_seven_day_pct(
            {"claude": {"source": "unavailable", "seven_day_pct": 32.0}}, "claude"))
        self.assertIsNone(_server._live_seven_day_pct(
            {"claude": {"seven_day_pct": -5.0}}, "claude"))
        self.assertIsNone(_server._live_seven_day_pct(
            {"claude": {"seven_day_pct": float("nan")}}, "claude"))


# ---------------------------------------------------------------------------
# 2. Pack analytics (Option A split)
# ---------------------------------------------------------------------------


class TestPackUsageAnalyticsOptionA(unittest.TestCase):
    """``_compute_pack_usage_analytics`` on the six-scenario, three-Pack fixture."""

    def _analytics(self, window="7d"):
        with _no_anthropic_key():
            return _compute_pack_usage(
                window=window,
                sessions=_six_scenario_sessions(),
                projects_state=_option_a_projects_state(),
                beads_by_project={},
                links_by_project={},
                now=NOW,
                provider_quotas=json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS)),
            )

    @classmethod
    def setUpClass(cls):
        cls.res = cls._analytics("7d")
        cls.packs = {p["pack_id"]: p for p in cls.res["packs"]}

    def _row(self, pack_id, role, model_label):
        for b in self.packs[pack_id]["breakdown"]:
            if b["role"] == role and b["model_label"] == model_label:
                return b
        self.fail(f"no breakdown row role={role!r} label={model_label!r} in {pack_id}")

    def test_neon_pack_option_a_split(self):
        neon = self.packs["pack_neon"]
        # Real cash is ONLY the OpenRouter runs: 0.85 + 0.42 + 0.18 = 1.45.
        self.assertAlmostEqual(neon["api_cost_usd"], 1.45, places=4)
        self.assertAlmostEqual(neon["total_cost_usd"], 1.45, places=4)
        # Plan usage shows up as hypothetical API-equivalent value, never cash.
        self.assertGreater(neon["plan_equiv_usd"], 0.0)
        self.assertAlmostEqual(neon["plan_equiv_usd"], 1.2995, places=4)
        self.assertEqual(neon["plan_provider"], "antigravity")
        # 400k of 400k fleet Antigravity plan tokens live in this Pack.
        self.assertEqual(neon["plan_share_pct"], 100.0)
        self.assertEqual(neon["live_plan_seven_day_pct"], 48.0)
        self.assertEqual(neon["plan_quota_pct_est"], 48.0)
        self.assertEqual(neon["billing_source"], "mixed")

    def test_neon_breakdown_rows(self):
        alpha = self._row("pack_neon", "alpha", "gemini-4-neon")
        self.assertEqual(alpha["billing_source"], "plan")
        self.assertEqual(alpha["billing_label"], "Antigravity Plan")
        self.assertEqual(alpha["plan_provider"], "antigravity")
        self.assertIs(alpha["is_subscription"], True)
        self.assertEqual(alpha["api_cost_usd"], 0.0)
        self.assertEqual(alpha["total_cost_usd"], 0.0)
        self.assertAlmostEqual(alpha["plan_equiv_usd"], 1.0575, places=4)
        self.assertEqual(alpha["plan_tokens"], 300000)
        # 300k of 400k fleet tokens -> 75% share -> 75% of the live 48% burn.
        self.assertEqual(alpha["plan_share_pct"], 75.0)
        self.assertEqual(alpha["plan_quota_pct_est"], 36.0)
        self.assertEqual(alpha["live_plan_seven_day_pct"], 48.0)

        helium = self._row("pack_neon", "pup", "gemini-helium-high")
        self.assertEqual(helium["billing_source"], "plan")
        self.assertAlmostEqual(helium["plan_equiv_usd"], 0.242, places=4)
        self.assertEqual(helium["plan_tokens"], 100000)
        self.assertEqual(helium["plan_share_pct"], 25.0)
        self.assertEqual(helium["plan_quota_pct_est"], 12.0)
        self.assertEqual(helium["live_plan_seven_day_pct"], 48.0)

        local = self._row("pack_neon", "pup", "qwen4-35b-a3b")
        self.assertEqual(local["billing_source"], "local")
        self.assertIs(local["is_local"], True)
        self.assertEqual(local["api_cost_usd"], 0.0)
        self.assertEqual(local["total_cost_usd"], 0.0)
        self.assertEqual(local["plan_equiv_usd"], 0.0)
        self.assertIsNone(local["plan_share_pct"])
        self.assertIsNone(local["plan_quota_pct_est"])
        self.assertIsNone(local["live_plan_seven_day_pct"])

    def test_deepseek_duplicates_merge_into_one_row(self):
        # "OpenRouter/deepseek/deepseek-v4.1-flash[1m]" and
        # "deepseek/deepseek-v4.1-flash" share role+billing+short-label -> ONE row.
        merged = self._row("pack_neon", "pup", "deepseek/deepseek-v4.1-flash")
        self.assertEqual(merged["billing_source"], "openrouter_api")
        self.assertEqual(merged["run_count"], 2)
        self.assertEqual(merged["turn_count"], 5)  # 2 + 3
        self.assertAlmostEqual(merged["api_cost_usd"], 0.60, places=4)
        self.assertAlmostEqual(merged["total_cost_usd"], 0.60, places=4)
        self.assertEqual(merged["plan_equiv_usd"], 0.0)
        # Summed tokens: (40000+6000) + (15000+2000) = 63000.
        self.assertEqual(merged["total_tokens"], 63000)
        self.assertEqual(merged["output_tokens"], 8000)
        # Token-weighted output speed: 8000 tok / (6000/60 + 2000/40 = 150 s) = 53.3.
        self.assertAlmostEqual(merged["avg_output_tok_s"], 53.3, places=1)
        # Exactly one DeepSeek row survives the merge.
        ds_rows = [b for b in self.packs["pack_neon"]["breakdown"]
                   if "deepseek" in str(b["model_label"]).lower()]
        self.assertEqual(len(ds_rows), 1)

    def test_openrouter_gemini_stays_separate_from_plan_rows(self):
        neon = self.packs["pack_neon"]
        or_gem = self._row("pack_neon", "pup", "google/gemini-4-neon")
        self.assertEqual(or_gem["billing_source"], "openrouter_api")
        self.assertAlmostEqual(or_gem["api_cost_usd"], 0.85, places=4)
        self.assertAlmostEqual(or_gem["total_cost_usd"], 0.85, places=4)
        self.assertEqual(or_gem["plan_equiv_usd"], 0.0)
        # The Antigravity-Plan Gemini row keeps its own short label and stays plan.
        plan_gem = self._row("pack_neon", "alpha", "gemini-4-neon")
        self.assertEqual(plan_gem["billing_source"], "plan")
        self.assertNotEqual(or_gem["model_label"], plan_gem["model_label"])
        labels = {(b["role"], b["billing_source"], b["model_label"]) for b in neon["breakdown"]}
        self.assertIn(("pup", "openrouter_api", "google/gemini-4-neon"), labels)
        self.assertIn(("alpha", "plan", "gemini-4-neon"), labels)

    def test_claude_pack_plan_rows_never_inflate_cash(self):
        claude = self.packs["pack_claude"]
        # Only the OpenRouter GLM-5.4 reviewer spent real cash: $0.26 (NOT $12.76).
        self.assertAlmostEqual(claude["api_cost_usd"], 0.26, places=4)
        self.assertAlmostEqual(claude["total_cost_usd"], 0.26, places=4)
        self.assertAlmostEqual(claude["plan_equiv_usd"], 12.50, places=4)
        self.assertEqual(claude["plan_provider"], "claude")
        self.assertEqual(claude["plan_share_pct"], 100.0)
        self.assertEqual(claude["live_plan_seven_day_pct"], 32.0)
        self.assertEqual(claude["plan_quota_pct_est"], 32.0)

        alpha = self._row("pack_claude", "alpha", "claude-opus-5.5")
        self.assertEqual(alpha["billing_source"], "plan")
        self.assertEqual(alpha["api_cost_usd"], 0.0)
        self.assertEqual(alpha["total_cost_usd"], 0.0)
        self.assertAlmostEqual(alpha["plan_equiv_usd"], 12.50, places=4)
        self.assertEqual(alpha["plan_share_pct"], 100.0)
        self.assertEqual(alpha["plan_quota_pct_est"], 32.0)
        self.assertEqual(alpha["live_plan_seven_day_pct"], 32.0)

        reviewer = self._row("pack_claude", "reviewer", "z-ai/glm-5.4")
        self.assertEqual(reviewer["billing_source"], "openrouter_api")
        self.assertAlmostEqual(reviewer["api_cost_usd"], 0.26, places=4)

    def test_codex_pack_plan_rows(self):
        codex = self.packs["pack_codex"]
        self.assertEqual(codex["api_cost_usd"], 0.0)
        self.assertEqual(codex["total_cost_usd"], 0.0)
        self.assertAlmostEqual(codex["plan_equiv_usd"], 4.10, places=4)
        self.assertEqual(codex["plan_provider"], "codex")
        self.assertEqual(codex["plan_share_pct"], 100.0)
        self.assertEqual(codex["live_plan_seven_day_pct"], 20.0)
        self.assertEqual(codex["plan_quota_pct_est"], 20.0)

        alpha = self._row("pack_codex", "alpha", "gpt-6.2-sol")
        self.assertEqual(alpha["billing_source"], "plan")
        self.assertEqual(alpha["api_cost_usd"], 0.0)
        self.assertEqual(alpha["total_cost_usd"], 0.0)
        self.assertAlmostEqual(alpha["plan_equiv_usd"], 4.10, places=4)
        self.assertEqual(alpha["plan_share_pct"], 100.0)
        self.assertEqual(alpha["plan_quota_pct_est"], 20.0)
        self.assertEqual(alpha["live_plan_seven_day_pct"], 20.0)

    def test_fleet_summary_option_a(self):
        s = self.res["summary"]
        # Fleet cash = Neon 1.45 + Claude 0.26 + Codex 0.0 = 1.71; zero plan dollars.
        self.assertAlmostEqual(s["api_cost_usd"], 1.71, places=4)
        self.assertAlmostEqual(s["total_cost_usd"], 1.71, places=4)
        # Plan-equivalent value: 1.2995 (Antigravity) + 12.50 (Claude) + 4.10 (Codex).
        self.assertGreater(s["plan_equiv_usd"], 16.60)
        self.assertAlmostEqual(s["plan_equiv_usd"], 17.8995, places=4)
        self.assertEqual(s["plan_tokens"], 750000)
        self.assertEqual(s["pack_count"], 3)

    def test_non_seven_day_windows_drop_live_and_est(self):
        for window in ("24h", "30d"):
            with self.subTest(window=window):
                res = self._analytics(window)
                packs = {p["pack_id"]: p for p in res["packs"]}
                alpha = next(b for b in packs["pack_neon"]["breakdown"]
                             if b["role"] == "alpha" and b["model_label"] == "gemini-4-neon")
                # Share is window-independent and still computed.
                self.assertEqual(alpha["plan_share_pct"], 75.0)
                # Live quota burn + estimate only exist for the 7d window.
                self.assertIsNone(alpha["live_plan_seven_day_pct"])
                self.assertIsNone(alpha["plan_quota_pct_est"])
                pack = packs["pack_neon"]
                self.assertEqual(pack["plan_share_pct"], 100.0)
                self.assertIsNone(pack["live_plan_seven_day_pct"])
                self.assertIsNone(pack["plan_quota_pct_est"])


# ---------------------------------------------------------------------------
# 3. /api/usage report (by_model + summary, harness and CCR branches)
# ---------------------------------------------------------------------------


class TestUsageReportByModelOptionA(unittest.TestCase):
    def test_by_model_merges_and_separates(self):
        report = _run_report("7d")
        m = _by_model_map(report)
        # Duplicate DeepSeek runs fold into ONE by_model row.
        ds = m[("openrouter_api", "deepseek/deepseek-v4.1-flash")]
        self.assertEqual(ds["total_threads"], 2)
        self.assertEqual(ds["total_tokens"], 63000)
        self.assertAlmostEqual(ds["api_cost_usd"], 0.60, places=4)
        self.assertAlmostEqual(ds["est_cost_usd"], 0.60, places=4)
        self.assertAlmostEqual(ds["total_cost_usd"], 0.60, places=4)
        # OpenRouter Gemini keeps its own row, separate from the Antigravity Plan row.
        or_gem = m[("openrouter_api", "google/gemini-4-neon")]
        self.assertAlmostEqual(or_gem["api_cost_usd"], 0.85, places=4)
        self.assertIn(("plan", "gemini-4-neon"), m)
        self.assertIn(("plan", "gemini-helium-high"), m)
        self.assertIn(("plan", "claude-opus-5.5"), m)
        self.assertIn(("plan", "gpt-6.2-sol"), m)
        self.assertIn(("local", "qwen4-35b-a3b"), m)
        self.assertNotIn(("plan", "google/gemini-4-neon"), m)
        self.assertNotIn(("openrouter_api", "gemini-4-neon"), m)

    def test_plan_rows_have_zero_cash_and_full_plan_fields(self):
        report = _run_report("7d")
        expected_share = {
            ("plan", "gemini-4-neon"): 75.0,
            ("plan", "gemini-helium-high"): 25.0,
            ("plan", "claude-opus-5.5"): 100.0,
            ("plan", "gpt-6.2-sol"): 100.0,
        }
        expected_provider = {
            ("plan", "gemini-4-neon"): "antigravity",
            ("plan", "gemini-helium-high"): "antigravity",
            ("plan", "claude-opus-5.5"): "claude",
            ("plan", "gpt-6.2-sol"): "codex",
        }
        for row in report["by_model"]:
            if row["billing_source"] != "plan":
                continue
            key = (row["billing_source"], str(row["model"]).lower())
            with self.subTest(row=key):
                self.assertIs(row["is_subscription"], True)
                # Plan rows never carry cash under Option A.
                self.assertEqual(row["api_cost_usd"], 0.0)
                self.assertEqual(row["est_cost_usd"], 0.0)
                self.assertEqual(row["total_cost_usd"], 0.0)
                # ...but they do carry the hypothetical API-equivalent value.
                self.assertGreater(row["plan_equiv_usd"], 0.0)
                self.assertEqual(row["plan_provider"], expected_provider[key])
                self.assertEqual(row["plan_share_pct"], expected_share[key])
                self.assertIsNotNone(row["plan_quota_pct_est"])
                self.assertIsNotNone(row["live_plan_seven_day_pct"])
        # Exact quota estimates: live% x share fraction.
        self.assertEqual(m_get(report, ("plan", "gemini-4-neon"))["plan_quota_pct_est"], 36.0)
        self.assertEqual(m_get(report, ("plan", "gemini-helium-high"))["plan_quota_pct_est"], 12.0)
        self.assertEqual(m_get(report, ("plan", "claude-opus-5.5"))["plan_quota_pct_est"], 32.0)
        self.assertEqual(m_get(report, ("plan", "gpt-6.2-sol"))["plan_quota_pct_est"], 20.0)

    def test_summary_costs_option_a(self):
        report = _run_report("7d")
        s = report["summary"]
        # Real API spend only: 0.85 + 0.42 + 0.18 + 0.26 = 1.71. No plan dollars.
        self.assertAlmostEqual(s["api_cost_usd"], 1.71, places=4)
        self.assertAlmostEqual(s["total_cost_usd"], 1.71, places=4)
        self.assertEqual(s["cost_source"], "packrun")
        # Per-provider hypothetical API-equivalent value.
        self.assertGreater(s["plan_equiv_usd"], 0.0)
        self.assertAlmostEqual(s["plan_equiv_usd"], 17.8995, places=4)
        self.assertGreater(s["antigravity_api_equiv_usd"], 0.0)
        self.assertAlmostEqual(s["antigravity_api_equiv_usd"], 1.2995, places=4)
        self.assertAlmostEqual(s["codex_api_equiv_usd"], 4.10, places=4)
        self.assertAlmostEqual(s["claude_api_equiv_usd"], 12.50, places=4)
        # The injected live quotas are echoed for the frontend pills.
        self.assertEqual(report["provider_quotas"]["antigravity"]["seven_day_pct"], 48.0)

    def test_non_seven_day_windows(self):
        for window in ("24h", "30d"):
            with self.subTest(window=window):
                report = _run_report(window)
                m = _by_model_map(report)
                alpha = m[("plan", "gemini-4-neon")]
                # Share is window-independent; live burn and estimate are 7d-only.
                self.assertEqual(alpha["plan_share_pct"], 75.0)
                self.assertIsNone(alpha["live_plan_seven_day_pct"])
                self.assertIsNone(alpha["plan_quota_pct_est"])
                self.assertEqual(alpha["api_cost_usd"], 0.0)
                # Cash totals still exclude plan dollars.
                self.assertAlmostEqual(report["summary"]["api_cost_usd"], 1.71, places=4)

    def test_ccr_branch_folds_plan_without_cash_inflation(self):
        # CCR ground truth only saw an OpenRouter DeepSeek run; the harness carries
        # Antigravity-Plan-Helium and Codex-Plan sessions the CCR never saw.
        ccr_rows = [(
            "openrouter", "deepseek/deepseek-v4.1-flash", 5,
            30000, 0, 0, 4000, 0.30, _now_ts(-3600), _now_ts(-3600),
        )]
        sessions = [
            _mk_run("sess_h_helium", role="pup", project_id="proj_neon",
                    pack_id="pack_neon", model="antigravity-helium",
                    resolved_model="gemini-helium-high", transport="agy_cli",
                    inp=60000, cr=20000, cw=10000, out=10000, cost=0.0,
                    is_sub=True, provider="Antigravity", turns=3,
                    upd_off=-3600, start_off=-5400, real_clock=True),
            _mk_run("sess_h_codex", role="alpha", project_id="proj_codex",
                    pack_id="pack_codex", model="codex-gpt",
                    resolved_model="gpt-6.2-sol", transport="codex_cli",
                    inp=100000, cr=30000, cw=12000, out=8000, cost=4.10,
                    is_sub=True, provider="Codex", turns=4,
                    upd_off=-3600, start_off=-5400, real_clock=True),
        ]
        report = _run_report("7d", sessions=sessions, ccr_rows=ccr_rows)
        m = _by_model_map(report)
        # CCR cash row lands as OpenRouter API spend.
        ccr_row = m[("openrouter_api", "deepseek/deepseek-v4.1-flash")]
        self.assertAlmostEqual(ccr_row["api_cost_usd"], 0.30, places=4)
        self.assertEqual(ccr_row["requests"], 5)
        # Fold-in: plan sessions contribute tokens + equiv, never cash.
        helium = m[("plan", "gemini-helium-high")]
        self.assertEqual(helium["api_cost_usd"], 0.0)
        self.assertEqual(helium["est_cost_usd"], 0.0)
        self.assertEqual(helium["total_cost_usd"], 0.0)
        self.assertEqual(helium["total_tokens"], 100000)
        self.assertAlmostEqual(helium["plan_equiv_usd"], 0.242, places=4)
        self.assertEqual(helium["plan_provider"], "antigravity")
        self.assertEqual(helium["total_threads"], 1)
        codex = m[("plan", "gpt-6.2-sol")]
        self.assertEqual(codex["total_cost_usd"], 0.0)
        self.assertAlmostEqual(codex["plan_equiv_usd"], 4.10, places=4)
        self.assertEqual(codex["plan_provider"], "codex")
        # Fleet cash is CCR-only: no plan dollars leaked into the summary.
        s = report["summary"]
        self.assertEqual(s["cost_source"], "ccr")
        self.assertAlmostEqual(s["api_cost_usd"], 0.30, places=4)
        self.assertAlmostEqual(s["total_cost_usd"], 0.30, places=4)
        self.assertAlmostEqual(s["antigravity_api_equiv_usd"], 0.242, places=4)
        self.assertAlmostEqual(s["codex_api_equiv_usd"], 4.10, places=4)
        self.assertAlmostEqual(s["plan_equiv_usd"], 4.342, places=4)

    def test_ccr_subscription_row_not_counted_as_openrouter_cash(self):
        ccr_rows = [
            ("openrouter", "deepseek/deepseek-v4.1-flash", 4,
             20000, 0, 0, 2000, 0.25, _now_ts(-3600), _now_ts(-3600)),
            ("claude_oauth", "claude-opus-5.5", 3,
             50000, 100000, 0, 5000, 3.50, _now_ts(-3600), _now_ts(-3600)),
        ]
        report = _run_report("7d", sessions=[], ccr_rows=ccr_rows)
        m = _by_model_map(report)
        self.assertIn(("plan", "claude-opus-5.5"), m)
        c_row = m[("plan", "claude-opus-5.5")]
        self.assertEqual(c_row["billing_label"], "Claude Plan")
        self.assertEqual(c_row["api_cost_usd"], 0.0)
        self.assertEqual(c_row["total_cost_usd"], 0.0)
        self.assertAlmostEqual(c_row["plan_equiv_usd"], 3.50, places=4)
        self.assertEqual(c_row["plan_provider"], "claude")
        # Only OpenRouter DeepSeek counts as real API spend.
        self.assertAlmostEqual(report["summary"]["api_cost_usd"], 0.25, places=4)
        self.assertAlmostEqual(report["summary"]["total_cost_usd"], 0.25, places=4)
        self.assertAlmostEqual(report["summary"]["packrun_cost_usd"], 0.25, places=4)
        self.assertAlmostEqual(report["summary"]["claude_api_equiv_usd"], 3.50, places=4)

    def test_claude_fallback_overage_not_double_counted(self):
        now_ep = datetime.datetime.now(datetime.timezone.utc).timestamp()
        fake_entry = {
            "id": "claude:ov1",
            "session_id": "ov1",
            "source": "claude",
            "model": "claude-sonnet-5.5",
            "resolved_model": "claude-sonnet-5.5",
            "status": "done",
            "has_fallback_credit": True,
            "updated_at": _now_ts(-1800),
            "started_at": _now_ts(-3600),
            "stats": {},
        }
        fake_events = {
            "m1": (now_ep - 1800, 100000, 0, 0, 10000, True),
        }
        expected_cost = _server._compute_usage_stats(
            "claude-sonnet-5.5",
            "claude-sonnet-5.5",
            {
                "input_tokens": 100000,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 10000,
            },
        )["est_cost_usd"]
        with _no_anthropic_key(), \
             mock.patch.object(_server, "_query_ccr_usage", return_value=None), \
             mock.patch.object(_server, "_query_ccr_daily_usage", return_value=None), \
             mock.patch.object(_server, "_has_claude_projects_root", return_value=True), \
             mock.patch.object(_server, "_walk_transcripts",
                               return_value=[(now_ep - 1800, "fake_ov.jsonl", 100)]), \
             mock.patch.object(_server, "_scan_claude_file_with_events",
                               return_value=(fake_entry, fake_events)), \
             mock.patch.object(_server, "_read_overage_entries_unlocked", return_value=[]):
            report = _server._compute_usage_report(
                "7d", harness_sessions=[],
                provider_quotas=json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS)),
            )
        # Cost must appear ONCE in api_cost_usd (never doubled by fallback_credit_usd).
        self.assertGreater(expected_cost, 0.0)
        self.assertAlmostEqual(report["summary"]["api_cost_usd"], expected_cost, places=4)
        self.assertAlmostEqual(report["summary"]["total_cost_usd"], expected_cost, places=4)

    def test_empty_plan_row_infers_provider_not_claude(self):
        ccr_rows = [
            ("openrouter", "deepseek/deepseek-v4.1-flash", 1,
             1000, 0, 0, 200, 0.01, _now_ts(-3600), _now_ts(-3600)),
        ]
        zero_tok_agy = _mk_run(
            "sess_empty_agy", role="alpha", project_id="proj_neon", pack_id="pack_neon",
            model="antigravity-pro", resolved_model="gemini-4-neon", transport="agy_cli",
            inp=0, cr=0, cw=0, out=0, total=0, cost=0.0, is_sub=True,
            provider="Antigravity", turns=0, upd_off=-1800, start_off=-1800, real_clock=True,
        )
        report = _run_report("7d", sessions=[zero_tok_agy], ccr_rows=ccr_rows)
        m = _by_model_map(report)
        row = m[("plan", "gemini-4-neon")]
        self.assertEqual(row["plan_provider"], "antigravity")
        self.assertEqual(row["api_cost_usd"], 0.0)


def m_get(report, key):
    for r in report["by_model"]:
        if (r["billing_source"], str(r["model"]).lower()) == key:
            return r
    raise AssertionError(f"by_model row missing: {key}")


# ---------------------------------------------------------------------------
# 4. Frontend: node --check on every script block + Node-executed Option A helpers
# ---------------------------------------------------------------------------

# Slice markers verified against packages/wolfeden/index.html (same anchors the
# wp-5vu frontend suite uses).
_NODE_MARKERS = (
    ("  function esc(str) {", "  function toText(val) {"),
    ("  function fmtMoney(val, sampled) {", "  function fmtWeeklyPct("),
    ("  function fmtTokens(n) {", "  // Token-rate formatting."),
    ("  function packKeyOf(pack) {", "  function syncPackWindowPills(win) {"),
    ("  window._wolfedenPackAnalyticsHelpers = {", "  async function fetchUsage() {"),
)

_JS_FIXTURES = r"""
var NEON = {
  project_id: "proj_neon", project_name: "Neon Project",
  pack_id: "pack_neon", pack_name: "Neon Pack", model_stack_id: "neon", color: "#5bc0eb",
  role: null, resolved_model: null, billing_source: "mixed",
  run_count: 6, turn_count: 17, total_tokens: 638000,
  api_cost_usd: 1.45, total_cost_usd: 1.45, plan_equiv_usd: 1.2995, plan_tokens: 400000,
  plan_provider: "antigravity", plan_share_pct: 100.0,
  live_plan_seven_day_pct: 48.0, plan_quota_pct_est: 48.0,
  breakdown: []
};
var B_ALPHA_AGY = {
  role: "alpha", model_alias: "antigravity-pro", model_label: "gemini-4-neon",
  resolved_model: "gemini-4-neon", provider: "Antigravity",
  billing_source: "plan", billing_label: "Antigravity Plan",
  is_local: false, is_subscription: true, plan_provider: "antigravity",
  run_count: 1, turn_count: 4, total_tokens: 300000, plan_tokens: 300000,
  api_cost_usd: 0.0, total_cost_usd: 0.0, est_cost_usd: 0.0, plan_equiv_usd: 1.0575,
  plan_share_pct: 75.0, plan_quota_pct_est: 36.0, live_plan_seven_day_pct: 48.0,
  projected_weekly_api_usd: 0.0, projected_weekly_plan_equiv_usd: 24.78,
  projected_weekly_usd: 24.78
};
var B_HELIUM = {
  role: "pup", model_alias: "antigravity-helium", model_label: "gemini-helium-high",
  resolved_model: "gemini-helium-high", provider: "Antigravity",
  billing_source: "plan", billing_label: "Antigravity Plan",
  is_local: false, is_subscription: true, plan_provider: "antigravity",
  run_count: 1, turn_count: 3, total_tokens: 100000, plan_tokens: 100000,
  api_cost_usd: 0.0, total_cost_usd: 0.0, est_cost_usd: 0.0, plan_equiv_usd: 0.242,
  plan_share_pct: 25.0, plan_quota_pct_est: 12.0, live_plan_seven_day_pct: 48.0,
  projected_weekly_api_usd: 0.0, projected_weekly_plan_equiv_usd: 5.67,
  projected_weekly_usd: 5.67
};
var B_DEEPSEEK = {
  role: "pup", model_alias: "deepseek/deepseek-v4.1-flash",
  model_label: "deepseek/deepseek-v4.1-flash",
  resolved_model: "deepseek/deepseek-v4.1-flash", provider: "OpenRouter",
  billing_source: "openrouter_api", billing_label: "OpenRouter API",
  is_local: false, is_subscription: false, plan_provider: null,
  run_count: 2, turn_count: 5, total_tokens: 63000, plan_tokens: 0,
  api_cost_usd: 0.60, total_cost_usd: 0.60, est_cost_usd: 0.60, plan_equiv_usd: 0.0,
  plan_share_pct: null, plan_quota_pct_est: null, live_plan_seven_day_pct: null,
  projected_weekly_api_usd: 14.06, projected_weekly_usd: 14.06,
  saved_usd: 1.0, savings_pct: 60.0
};
var B_OR_GEMINI = {
  role: "pup", model_alias: "gemini-4-neon", model_label: "google/gemini-4-neon",
  resolved_model: "google/gemini-4-neon", provider: "OpenRouter",
  billing_source: "openrouter_api", billing_label: "OpenRouter API",
  is_local: false, is_subscription: false, plan_provider: null,
  run_count: 1, turn_count: 3, total_tokens: 120000, plan_tokens: 0,
  api_cost_usd: 0.85, total_cost_usd: 0.85, est_cost_usd: 0.85, plan_equiv_usd: 0.0,
  plan_share_pct: null, plan_quota_pct_est: null, live_plan_seven_day_pct: null,
  projected_weekly_api_usd: 19.95, projected_weekly_usd: 19.95,
  saved_usd: 2.0, savings_pct: 70.0
};
var B_LOCAL = {
  role: "pup", model_alias: "qwen4-35b-a3b", model_label: "qwen4-35b-a3b",
  resolved_model: "qwen4-35b-a3b", provider: "Local Basalt",
  billing_source: "local", billing_label: "Local Basalt ($0)",
  is_local: true, is_subscription: false, plan_provider: null,
  run_count: 1, turn_count: 2, total_tokens: 55000, plan_tokens: 0,
  api_cost_usd: 0.0, total_cost_usd: 0.0, est_cost_usd: 0.0, plan_equiv_usd: 0.0,
  plan_share_pct: null, plan_quota_pct_est: null, live_plan_seven_day_pct: null,
  projected_weekly_api_usd: 0.0, projected_weekly_usd: 0.0
};
NEON.breakdown = [B_ALPHA_AGY, B_HELIUM, B_DEEPSEEK, B_OR_GEMINI, B_LOCAL];
var USAGE_OPTS = {
  copy: { planName: "Antigravity Plan", providerBrand: "Antigravity", eco: "antigravity" },
  claudeTierFor: function () { return "sonnet"; },
  actualModelName: function (m) { return m; }
};
function titlesOf(html) {
  return (String(html).match(/title="[^"]*"/g) || []).join(" ");
}
function innerOf(spanFrag) {
  return String(spanFrag).replace(/<[^>]+>/g, "");
}
"""


class TestOptionAFrontendNodeAndSyntax(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")

    def _require_node(self):
        if not self.node_bin:
            self.skipTest("node not installed")

    def _slice(self, start_marker, end_marker):
        start = self.html.index(start_marker)
        end = self.html.index(end_marker, start + len(start_marker))
        return self.html[start:end]

    def _node_code(self):
        """All slices concatenated, ready to append a test body to."""
        parts = ["const assert = require('assert');\n", "const window = {};\n"]
        for start_marker, end_marker in _NODE_MARKERS:
            parts.append(self._slice(start_marker, end_marker))
            parts.append("\n")
        # Defensive shims: hoisted function declarations from the slices win;
        # these only fill in names the sliced code might reference from outside.
        parts.append(
            "\nvar fmtWeeklyPct = typeof fmtWeeklyPct === 'function' ? fmtWeeklyPct"
            " : function () { return ''; };\n"
            "var state = (typeof state !== 'undefined') ? state"
            " : { usageWindow: '7d', packAnalyticsExpanded: {} };\n"
        )
        parts.append(_JS_FIXTURES)
        return "".join(parts)

    def _run_node_body(self, body):
        self._require_node()
        js = self._node_code() + body + "\nconsole.log('NODE_OK');\n"
        with tempfile.TemporaryDirectory(prefix="option_a_node_") as td:
            js_path = os.path.join(td, "helpers.js")
            with open(js_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(js)
            env = dict(os.environ)
            env["TZ"] = "UTC"
            proc = subprocess.run([self.node_bin, js_path], capture_output=True,
                                  text=True, timeout=90, env=env)
        self.assertEqual(proc.returncode, 0,
                         "node failed:\nSTDOUT:\n%s\nSTDERR:\n%s" % (proc.stdout, proc.stderr))
        self.assertIn("NODE_OK", proc.stdout)

    def _node_check_file(self, path, label):
        self._require_node()
        with tempfile.TemporaryDirectory(prefix="option_a_check_") as td:
            tmp = os.path.join(td, os.path.basename(path) + ".check.js")
            shutil.copyfile(path, tmp)
            proc = subprocess.run([self.node_bin, "--check", tmp],
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         "node --check failed for %s:\n%s" % (label, proc.stderr))

    def test_node_check_inline_script_blocks(self):
        self._require_node()
        blocks = re.findall(r"<script([^>]*)>(.*?)</script>", self.html, re.S)
        checked = 0
        for attrs, code in blocks:
            if "src=" in attrs or not code.strip():
                continue
            checked += 1
            with self.subTest(block=checked, attrs=attrs.strip()[:60]):
                self._node_check_file_path(code, "inline script #%d" % checked)
        self.assertGreaterEqual(checked, 1)

    def _node_check_file_path(self, code, label):
        with tempfile.TemporaryDirectory(prefix="option_a_check_") as td:
            tmp = os.path.join(td, "block.js")
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(code)
            proc = subprocess.run([self.node_bin, "--check", tmp],
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         "node --check failed for %s:\n%s" % (label, proc.stderr))

    def test_node_check_guide_app(self):
        self.assertTrue(GUIDE_APP_JS.is_file(), "guide-app.js missing")
        self._node_check_file(GUIDE_APP_JS, "guide-app.js")

    def test_node_pack_helpers_option_a(self):
        body = r"""
var H = window._wolfedenPackAnalyticsHelpers;
var U = window._wolfedenUsageHelpers;
assert.ok(H && typeof H.renderPackCostHtml === "function", "pack helpers exported");
assert.ok(U && typeof U.renderUsageModelRowsHtml === "function", "usage helpers exported");

// Pack cost cell: real API cash + 7d plan pill + hover tooltip with the equiv value.
var costHtml = H.renderPackCostHtml(NEON);
assert.ok(costHtml.indexOf("$1.45") !== -1, "cost cell shows $1.45: " + costHtml);
assert.ok(costHtml.indexOf("48% 7d plan") !== -1, "pill shows 48% 7d plan: " + costHtml);
var ct = titlesOf(costHtml);
assert.ok(ct.indexOf("~$") !== -1, "hover title carries ~$ value: " + ct);
assert.ok(ct.indexOf("API equiv value") !== -1, "hover title says API equiv value: " + ct);

if (typeof H.renderPackPlanPillHtml === "function") {
  var pill = H.renderPackPlanPillHtml(NEON);
  assert.ok(pill.indexOf("48% 7d plan") !== -1, "pill html: " + pill);
}

assert.strictEqual(H.isPlanRow(B_ALPHA_AGY), true);
assert.strictEqual(H.isPlanRow(B_LOCAL), false);
assert.strictEqual(H.isLocalRow(B_LOCAL), true);
assert.strictEqual(H.isLocalRow(B_ALPHA_AGY), false);
assert.strictEqual(H.packKeyOf(NEON), "proj_neon::pack_neon");

// Breakdown cost text: 7d quota estimate, share fallback, Included fallback.
var t7d = H.formatPlanRowCostText(B_ALPHA_AGY);
assert.ok(t7d.indexOf("Plan") !== -1 && t7d.indexOf("36%") !== -1 && t7d.indexOf("7d") !== -1,
  "7d plan cost text: " + t7d);
assert.ok(t7d.replace(/title="[^"]*"/g, "").indexOf("$") === -1,
  "no visible $ in plan cost text: " + t7d);
var non7d = Object.assign({}, B_ALPHA_AGY, { plan_quota_pct_est: null, live_plan_seven_day_pct: null });
var tShare = H.formatPlanRowCostText(non7d);
assert.ok(tShare.indexOf("75%") !== -1 && tShare.indexOf("share") !== -1,
  "non-7d share text: " + tShare);
var noPlan = Object.assign({}, non7d, { plan_share_pct: null });
var tInc = H.formatPlanRowCostText(noPlan);
assert.ok(tInc.indexOf("Included") !== -1, "Included fallback text: " + tInc);

// Tooltip carries the hypothetical value, never presented as cash.
var tip = H.planEquivTooltip(B_ALPHA_AGY);
assert.ok(tip.indexOf("~$") !== -1 && tip.indexOf("API equiv value") !== -1, "tooltip: " + tip);
"""
        self._run_node_body(body)

    def test_node_usage_table_rows_option_a(self):
        body = r"""
var H = window._wolfedenPackAnalyticsHelpers;
var U = window._wolfedenUsageHelpers;
var html = U.renderUsageModelRowsHtml(
  [B_ALPHA_AGY, B_HELIUM, B_DEEPSEEK, B_OR_GEMINI, B_LOCAL], USAGE_OPTS);

// Real API rows show real cash; the local row shows $0.00 (local).
assert.ok(html.indexOf("$0.85") !== -1 || html.indexOf("$0.60") !== -1,
  "OpenRouter rows show real $: " + html.slice(0, 400));
assert.ok(html.indexOf("$0.00 (local)") !== -1, "local row shows $0.00 (local)");

// Plan rows: Window Cost cell is Plan text (never $) with a ~$ hover tooltip.
var planSpans = html.match(/<span class="pack-plan-cost"[^>]*>[\s\S]*?<\/span>/g) || [];
assert.strictEqual(planSpans.length, 2, "expected 2 pack-plan-cost spans, got " + planSpans.length);
planSpans.forEach(function (frag) {
  var inner = innerOf(frag);
  assert.ok(inner.indexOf("$") === -1, "no visible $ in plan cost cell: " + inner);
  assert.ok(inner.indexOf("Plan") !== -1, "plan cost cell says Plan: " + inner);
});
assert.ok(html.indexOf("Plan · ~") !== -1 || html.indexOf("Plan ~") !== -1,
  "plan cost text carries Plan · ~XX%: " + html.slice(0, 600));
var ut = titlesOf(html);
assert.ok(ut.indexOf("~$") !== -1, "usage table has ~$ tooltips: " + ut.slice(0, 300));

// Est. Weekly column: live 7d pill + weekly API-equivalent value in the title.
assert.ok(html.indexOf("48% 7d live") !== -1, "weekly live pill 48% 7d live");
var wkTitles = (html.match(/title="[^"]*wk[^"]*"/gi) || []).join(" ");
assert.ok(wkTitles.indexOf("~$") !== -1, "weekly ~$ title: " + wkTitles.slice(0, 300));
"""
        self._run_node_body(body)

    def test_node_xss_escaping(self):
        body = r"""
var H = window._wolfedenPackAnalyticsHelpers;
var U = window._wolfedenUsageHelpers;
assert.strictEqual(typeof esc, "function");
var e = esc("<b>\"&'");
assert.ok(e.indexOf("<") === -1 && e.indexOf(">") === -1, "esc strips raw angle brackets: " + e);
assert.ok(e.indexOf("&lt;") !== -1, "esc emits &lt; entity: " + e);

var evil = Object.assign({}, B_OR_GEMINI, {
  model: "<img src=x onerror=alert(1)>",
  billing_label: "<script>alert(2)</script>",
  model_label: "<img src=x onerror=alert(1)>"
});
var html = U.renderUsageModelRowsHtml([evil], USAGE_OPTS);
assert.ok(html.indexOf("<img src=x onerror") === -1, "no raw <img> injection in usage rows");
assert.ok(html.indexOf("<script>alert(2)</script>") === -1, "no raw <script> injection");
assert.ok(html.indexOf("&lt;img") !== -1 || html.indexOf("&lt;script") !== -1,
  "escaped entities present");

var evilPack = Object.assign({}, NEON, { pack_name: "<b>Neon</b>" });
var costHtml = H.renderPackCostHtml(evilPack);
assert.ok(costHtml.indexOf("<b>Neon</b>") === -1, "pack name never rendered raw in cost cell");
if (typeof H.renderPackTableRowsHtml === "function") {
  var rowsHtml = "";
  try {
    rowsHtml = H.renderPackTableRowsHtml([evilPack]);
  } catch (err1) {
    try { rowsHtml = H.renderPackTableRowsHtml([evilPack], {}); } catch (err2) { rowsHtml = ""; }
  }
  if (rowsHtml) {
    assert.ok(rowsHtml.indexOf("<b>Neon</b>") === -1, "pack table escapes pack_name");
  }
}
"""
        self._run_node_body(body)


# ---------------------------------------------------------------------------
# 5. Playwright: Option A UI in dark AND light themes, desktop AND iPad
# ---------------------------------------------------------------------------

LIGHT_THEME_INIT_SCRIPT = """
try { window.localStorage.setItem("wolfeden_theme", "light"); } catch (e) {}
"""

# WCAG AA relative-luminance contrast, computed in-page. Semi-transparent chip
# backgrounds are composited onto the nearest opaque ancestor (walking up
# parentElement) before the ratio is taken.
CONTRAST_JS = r"""
() => {
  function parseC(s) {
    const m = String(s || "").match(/rgba?\(([^)]+)\)/);
    if (!m) return null;
    const p = m[1].split(",").map(parseFloat);
    if (p.some(isNaN)) return null;
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
  }
  function comp(fg, bg) {
    const a = fg.a;
    return { r: fg.r * a + bg.r * (1 - a), g: fg.g * a + bg.g * (1 - a), b: fg.b * a + bg.b * (1 - a), a: 1 };
  }
  function effectiveBg(el) {
    const layers = [];
    let node = el;
    while (node) {
      const bg = parseC(getComputedStyle(node).backgroundColor);
      if (bg && bg.a > 0) {
        layers.push(bg);
        if (bg.a >= 1) break;
      }
      node = node.parentElement;
    }
    let cur = { r: 255, g: 255, b: 255, a: 1 };
    for (let i = layers.length - 1; i >= 0; i--) {
      cur = layers[i].a >= 1 ? layers[i] : comp(layers[i], cur);
    }
    return cur;
  }
  function lum(c) {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  }
  function ratio(fg, bg) {
    const l1 = lum(fg), l2 = lum(bg);
    const hi = Math.max(l1, l2), lo = Math.min(l1, l2);
    return (hi + 0.05) / (lo + 0.05);
  }
  const out = {};
  for (const sel of [".pack-plan-chip", ".pack-plan-cost", ".pack-local-chip"]) {
    const els = Array.from(document.querySelectorAll(sel)).filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    if (!els.length) { out[sel] = null; continue; }
    let minRatio = Infinity;
    for (const el of els) {
      const fg = parseC(getComputedStyle(el).color);
      if (!fg) continue;
      const val = Math.round(ratio(fg, effectiveBg(el)) * 100) / 100;
      if (val < minRatio) minRatio = val;
    }
    out[sel] = Number.isFinite(minRatio) ? minRatio : null;
  }
  return out;
}
"""


class _FakeTaskLinkStore:
    """In-memory stand-in so pack analytics never touch a live state dir."""

    def __init__(self, *args, **kwargs):
        pass

    def get_links(self):
        return {}


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestOptionAPlaywrightDarkAndLightUI(unittest.TestCase):
    VIEWPORTS = (("desktop", 1280, 900), ("tablet", 768, 1024))
    NEON_ROW_SEL = 'tr.pack-row[data-pack-key="proj_neon::pack_neon"]'

    @classmethod
    def setUpClass(cls):
        cls.sessions = _six_scenario_sessions(real_clock=True)
        cls.projects_state = _option_a_projects_state()
        with _report_patches():
            cls.prepared_report = _server._compute_usage_report(
                "7d", cls.sessions,
                provider_quotas=json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS)),
            )
            cls.prepared_packs = _server._compute_pack_usage_analytics(
                window="7d",
                sessions=cls.sessions,
                projects_state=json.loads(json.dumps(cls.projects_state)),
                beads_by_project={},
                links_by_project={},
                now=datetime.datetime.now(datetime.timezone.utc),
                provider_quotas=json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS)),
            )
        cls.stack = contextlib.ExitStack()
        st = cls.stack
        st.enter_context(_no_anthropic_key())
        # Keep /api/sessions empty so background sidebar auto-archive/checkpoint
        # polling doesn't spam 400s on synthetic test ids; /api/usage and
        # /api/usage/packs serve our real Option A computed payloads directly.
        st.enter_context(mock.patch.object(_server, "_list_sessions",
                                           lambda *a, **k: []))
        st.enter_context(mock.patch.object(
            _server, "_compute_pack_usage_analytics",
            lambda *a, **k: json.loads(json.dumps(cls.prepared_packs))))
        st.enter_context(mock.patch.object(
            _server, "_compute_usage_report",
            lambda window="7d", *a, **k: json.loads(json.dumps(cls.prepared_report))))
        st.enter_context(mock.patch.object(
            _projects, "load_projects_state",
            lambda *a, **k: json.loads(json.dumps(cls.projects_state))))
        st.enter_context(mock.patch.object(
            _providers, "load_profiles_state",
            lambda *a, **k: {"profiles": [], "active_profile_id": None}))
        st.enter_context(mock.patch.object(_beads_store, "TaskLinkStore", _FakeTaskLinkStore))
        st.enter_context(mock.patch.object(
            _server, "_fetch_all_provider_quotas",
            lambda *a, **k: json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS))))
        sg_fixture = _demo_data.build_demo_spend_guard()
        sg_fixture["provider_quotas"] = json.loads(json.dumps(FIXTURE_PROVIDER_QUOTAS))
        st.enter_context(mock.patch.object(
            _server, "_compute_spend_guard",
            lambda *a, **k: json.loads(json.dumps(sg_fixture))))
        st.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        cls.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        try:
            try:
                cls._browser.close()
            finally:
                cls._pw.stop()
        finally:
            try:
                cls.httpd.shutdown()
                cls.httpd.server_close()
                cls.thread.join(timeout=5)
            finally:
                cls.stack.close()

    def _open_command_subview(self, page, view_id):
        page.wait_for_selector("#navTabs", timeout=15000)
        page.evaluate(
            """(viewId) => {
              const cmd = document.querySelector('#navTabs [data-view="command"]');
              if (cmd) cmd.click();
              const btn = document.querySelector('#commandSidebar [data-view="' + viewId + '"]')
                || document.querySelector('#navTabs [data-view="' + viewId + '"]')
                || document.querySelector('[data-view="' + viewId + '"]');
              if (btn) {
                btn.click();
              } else if (window._switchView) {
                window._switchView(viewId);
              } else if (window.switchView) {
                window.switchView(viewId);
              }
            }""",
            view_id,
        )
        page.wait_for_timeout(300)

    def _open_usage_view(self, page):
        self._open_command_subview(page, "usage")

    def _open_performance_view(self, page):
        self._open_command_subview(page, "performance")

    def _run_combo(self, theme, width, height, tag):
        ctx = self._browser.new_context(viewport={"width": width, "height": height})
        if theme == "light":
            ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
        page = ctx.new_page()
        errors = []

        def on_console(msg):
            if msg.type == "error":
                txt = msg.text or ""
                if "Failed to load resource" in txt or "favicon" in txt.lower():
                    return
                errors.append("console.error: %s" % txt)

        page.on("pageerror", lambda exc: errors.append("pageerror: %s" % exc))
        page.on("console", on_console)
        try:
            page.goto("http://127.0.0.1:%d/" % self.port,
                      wait_until="domcontentloaded", timeout=30000)
            # wp-06a.22: .model-table-wrap (the model breakdown table) is a
            # Power-tier control hidden under the Standard default; Power User
            # keeps the #usageTableBody rows visibly rendered.
            page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")
            # Load both #usageView (#usageTableBody) and #performanceView (#packAnalyticsBody).
            self._open_usage_view(page)
            page.wait_for_selector("#usageTableBody tr", timeout=20000)
            self._open_performance_view(page)
            page.wait_for_selector("#packAnalyticsBody .pack-row", timeout=20000)

            if theme == "light":
                cls_light = page.evaluate(
                    "() => (document.documentElement.getAttribute('data-theme') || '') + ' ' +"
                    " document.documentElement.className + ' ' + document.body.className")
                self.assertIn("light", cls_light.lower(),
                              "light theme not applied: %r" % cls_light)

            # -- Pack header row: real cash + 7d plan pill + equiv tooltip.
            row = page.query_selector(self.NEON_ROW_SEL)
            self.assertIsNotNone(row, "Neon Pack row missing (%s)" % tag)
            row_text = row.inner_text()
            self.assertIn("$1.45", row_text, "pack header cost (%s)" % tag)
            self.assertIn("48% 7d plan", row_text, "pack header pill (%s)" % tag)
            titles = page.evaluate(
                """(sel) => Array.from(document.querySelector(sel).querySelectorAll('[title]'))
                     .map((n) => n.getAttribute('title'))""", self.NEON_ROW_SEL)
            self.assertTrue(
                any("~$" in t and "API equiv value" in t for t in titles),
                "header hover title missing ~$/API equiv (%s): %s" % (tag, titles))

            # -- Expand the Neon Pack breakdown.
            page.click(self.NEON_ROW_SEL + " .pack-expand-btn")
            page.wait_for_selector(".pack-breakdown-table", timeout=10000)

            bd = page.evaluate("""() => {
              const out = { planCosts: [], localChips: [], deepseekRows: -1 };
              document.querySelectorAll('.pack-plan-cost').forEach((el) => {
                out.planCosts.push({ text: el.textContent || '',
                                     title: el.getAttribute('title') || '' });
              });
              document.querySelectorAll('.pack-local-chip').forEach((el) => {
                out.localChips.push(el.textContent || '');
              });
              const tbl = document.querySelector('.pack-breakdown-table');
              if (tbl) {
                out.deepseekRows = Array.from(tbl.querySelectorAll('tr'))
                  .filter((r) => /deepseek/i.test(r.textContent || '')).length;
              }
              return out;
            }""")
            self.assertGreaterEqual(len(bd["planCosts"]), 3,
                                    "plan cost cells missing (%s)" % tag)
            for cell in bd["planCosts"]:
                self.assertNotIn("$", cell["text"],
                                 "visible $ in plan cost cell (%s): %r" % (tag, cell["text"]))
            bd_text = " ".join(c["text"] for c in bd["planCosts"])
            self.assertIn("Plan", bd_text, "Plan chip text missing (%s)" % tag)
            self.assertIn("~36%", bd_text, "alpha 36%% quota est missing (%s)" % tag)
            self.assertIn("~12%", bd_text, "helium 12%% quota est missing (%s)" % tag)
            self.assertTrue(
                any("~$" in c["title"] and "API equiv value" in c["title"]
                    for c in bd["planCosts"]),
                "breakdown plan titles missing ~$/API equiv (%s)" % tag)
            self.assertTrue(any("$0" in chip for chip in bd["localChips"]),
                            "local $0 chip missing (%s): %s" % (tag, bd["localChips"]))
            self.assertEqual(bd["deepseekRows"], 1,
                             "DeepSeek rows did not merge (%s)" % tag)

            # -- WCAG AA contrast for the Option A chips on #performanceView.
            ratios = page.evaluate(CONTRAST_JS)
            CONTRAST_RESULTS[tag] = ratios
            print("CONTRAST %s: %s" % (tag, json.dumps(ratios, sort_keys=True)))
            for sel in (".pack-plan-chip", ".pack-plan-cost", ".pack-local-chip"):
                r = ratios.get(sel)
                self.assertIsNotNone(r, "selector %s not rendered (%s)" % (sel, tag))
                self.assertGreaterEqual(r, 4.5,
                                        "contrast %s in %s = %s (< 4.5)" % (sel, tag, r))

            # -- Switch to #usageView for Model breakdown table (#usageTableBody).
            self._open_usage_view(page)
            page.wait_for_selector("#usageTableBody tr", timeout=20000)

            ut = page.evaluate("""() => {
              const out = { rows: 0, text: '', planCosts: [], titles: [] };
              const body = document.querySelector('#usageTableBody');
              if (!body) return out;
              out.rows = body.querySelectorAll('tr').length;
              out.text = body.textContent || '';
              body.querySelectorAll('.pack-plan-cost').forEach((el) =>
                out.planCosts.push(el.textContent || ''));
              body.querySelectorAll('[title]').forEach((el) =>
                out.titles.push(el.getAttribute('title') || ''));
              return out;
            }""")
            self.assertGreaterEqual(ut["rows"], 5, "usage rows missing (%s)" % tag)
            self.assertIn("$0.00 (local)", ut["text"], "local usage cell (%s)" % tag)
            self.assertIn("48% 7d live", ut["text"], "weekly live pill (%s)" % tag)
            self.assertIn("Plan ·", ut["text"], "plan cost text (%s)" % tag)
            self.assertTrue(all("$" not in p for p in ut["planCosts"]),
                            "visible $ in usage plan cost (%s)" % tag)
            self.assertTrue(any("~$" in t for t in ut["titles"]),
                            "usage ~$ tooltips missing (%s)" % tag)
            self.assertTrue(any("~$" in t and "wk" in t for t in ut["titles"]),
                            "weekly ~$/wk title missing (%s)" % tag)

            # -- iPad fit: no horizontal overflow, tables keep 8 columns.
            fit = page.evaluate("() => ({ sw: document.documentElement.scrollWidth,"
                                " iw: window.innerWidth })")
            self.assertLessEqual(fit["sw"], fit["iw"] + 1,
                                 "horizontal overflow (%s): %s" % (tag, fit))
            cols_pack = page.evaluate(
                "() => { const t = document.querySelector('#packAnalyticsBody')"
                ".closest('table'); return t ? t.querySelectorAll(':scope > thead > tr > th').length : -1; }")
            self.assertEqual(cols_pack, 8, "pack table columns (%s)" % tag)
            cols_usage = page.evaluate(
                "() => { const t = document.querySelector('#usageTableBody')"
                ".closest('table'); return t ? t.querySelectorAll(':scope > thead > tr > th').length : -1; }")
            self.assertEqual(cols_usage, 8, "usage table columns (%s)" % tag)

            self.assertEqual(errors, [], "page errors (%s): %s" % (tag, errors[:5]))
        finally:
            ctx.close()

    def test_dark_theme_desktop_and_tablet(self):
        for name, w, h in self.VIEWPORTS:
            with self.subTest(viewport=name):
                self._run_combo("dark", w, h, "dark-%s-%dx%d" % (name, w, h))

    def test_light_theme_desktop_and_tablet(self):
        for name, w, h in self.VIEWPORTS:
            with self.subTest(viewport=name):
                self._run_combo("light", w, h, "light-%s-%dx%d" % (name, w, h))


if __name__ == "__main__":
    unittest.main()