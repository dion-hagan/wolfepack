#!/usr/bin/env python3
"""Hermetic backend, HTTP, Demo-Mode, and frontend UI/Node tests for wp-5vu
(Per-Pack Performance & Health Analytics in the Usage View).

Covers (Standing Rule #7: zero live-state mutation, zero network):
1. ``TestPackKeyingAndV3Compat`` -- v3 multi-Pack project keying (thread_packs,
   parent inheritance, parent_detached, explicit pack_id, primary fallback), the
   6 forward-compat keys on every record, v2 / unmapped fallback, project
   filtering (id + case-insensitive slug), and window filtering.
2. ``TestRoleModelAggregationMath`` -- side-by-side Role x Model splits inside one
   Pack; exact token / cost / cache / output-speed / turn / status math; role
   normalization; model_mismatch; provider/is_local/is_subscription on slices.
3. ``TestBeadClearSpeedMath`` -- avg/median clear time (odd + even counts),
   created_at fallback, window filtering, open-bead skipping, the four
   bead->pack attribution paths, and sparse / zero-session Pack handling.
4. ``TestPackUsageHttpAndDemoMode`` -- ephemeral ``127.0.0.1:0`` HTTP checks for
   ``/api/usage/packs`` (all windows + project filter), the ``/api/usage``
   ``pack_analytics_summary`` hook, Demo Mode synthetic packs, and the sandbox
   guard.
5. ``TestPackAnalyticsFrontendUI`` -- ``node --check`` on every inline ``<script>``
   block, DOM-anchor presence, and Node-executed tests for
   ``window._wolfedenPackAnalyticsHelpers`` (formatBeadDuration, sortPackRows
   null-last, sparse render, expanded breakdown, empty state, XSS escaping).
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
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import (  # noqa: E402
    REAL_CLAUDE_DIR,
    REAL_CODEX_DIR,
    REAL_GEMINI_DIR,
    REAL_WOLFE_DIR,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import demo_data as _demo_data  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import server as _server  # noqa: E402

# Fixed reference clock so every timestamp / window assertion is deterministic.
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)

# Keys that must appear on every Pack record and every role/model breakdown slice.
_FORWARD_KEYS = ("project_id", "pack_id", "pack_name", "model_stack_id", "role", "resolved_model")


def _ts(offset_seconds: float) -> str:
    """ISO-8601 string at NOW + offset_seconds (parseable by ``_parse_ts``)."""
    return (NOW + datetime.timedelta(seconds=offset_seconds)).isoformat()


def _now_ts(offset_seconds: float) -> str:
    """ISO-8601 string at the *real* now + offset (for HTTP-route fixtures)."""
    base = datetime.datetime.now(datetime.timezone.utc)
    return (base + datetime.timedelta(seconds=offset_seconds)).isoformat()


def _compute_pack_usage(**kwargs):
    """Call ``_compute_pack_usage_analytics`` with ``load_profiles_state`` stubbed.

    ``sessions`` / ``projects_state`` / ``beads_by_project`` / ``links_by_project``
    are injected by the caller, so the only non-injected dependency is the
    providers profile state, which we pin to an empty dict for hermeticity.
    """
    with mock.patch.object(
        _providers, "load_profiles_state", return_value={"profiles": [], "active_profile_id": None}
    ):
        return _server._compute_pack_usage_analytics(**kwargs)


def _mk_run(sid, *, role=None, model=None, resolved_model=None, status="done",
            project_id=None, pack_id=None, parent_id=None, parent_detached=False,
            alias_ids=None, model_stack_id=None, model_mismatch=False, actual_model=None,
            inp=0, cr=0, cw=0, out=0, total=None, cost=0.0, is_local=False, is_sub=False,
            provider=None, turns=None, num_turns=None, warm=None,
            gen_s=None, tok_s=None, dur_s=None, upd_off=None, start_off=None,
            is_subagent=False):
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
    if gen_s is not None:
        stats["gen_duration_s"] = gen_s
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
    if parent_detached:
        s["parent_detached"] = True
    if alias_ids:
        s["alias_ids"] = alias_ids
    if model_stack_id is not None:
        s["model_stack_id"] = model_stack_id
    if model_mismatch:
        s["model_mismatch"] = True
    if actual_model is not None:
        s["actual_model"] = actual_model
    if turns is not None:
        s["turn_count"] = turns
    if num_turns is not None:
        s.setdefault("usage", {})["num_turns"] = num_turns
    if warm is not None:
        s["warm_turns"] = warm
    if dur_s is not None:
        s["duration_s"] = dur_s
    if is_subagent:
        s["is_subagent"] = True
    if upd_off is not None:
        s["updated_at"] = _ts(upd_off)
    if start_off is not None:
        s["started_at"] = _ts(start_off)
    return s


def _multi_pack_state(thread_packs=None, *, include_other=False):
    """A v3 project (two Packs) plus optionally a second v3 project."""
    tp = dict(thread_packs or {})
    projects = [{
        "id": "proj_multi",
        "name": "Multi Pack",
        "slug": "multi-pack",
        "primary_pack_id": "pack_neon",
        "thread_packs": tp,
        "packs": [
            {"id": "pack_neon", "name": "Neon Pack", "model_stack_id": "neon",
             "color": "#5bc0eb", "slug": "neon", "priority": 0, "state": "active"},
            {"id": "pack_claude", "name": "Claude Pack", "model_stack_id": "claude",
             "color": "#e89c52", "slug": "claude", "priority": 1, "state": "active"},
        ],
    }]
    if include_other:
        projects.append({
            "id": "proj_other",
            "name": "Other Project",
            "slug": "other-proj",
            "primary_pack_id": "pack_codex",
            "thread_packs": {},
            "packs": [
                {"id": "pack_codex", "name": "Codex Pack", "model_stack_id": "codex",
                 "color": "#6bc48c", "slug": "codex", "priority": 0, "state": "active"},
            ],
        })
    return {"projects": projects, "thread_projects": {}}


def _packs_by_id(result):
    return {p["pack_id"]: p for p in result.get("packs", [])}


# ---------------------------------------------------------------------------
# 1. Pack keying & v3 forward-compat
# ---------------------------------------------------------------------------


class TestPackKeyingAndV3Compat(unittest.TestCase):
    def _keying_sessions(self):
        # thread_packs: sess_thr_neon->neon, sess_thr_claude->claude, thr_parent->claude
        tp = {
            "sess_thr_neon": "pack_neon",
            "sess_thr_claude": "pack_claude",
            "thr_parent": "pack_claude",
        }
        sessions = [
            # thread_packs mapping (by session id)
            _mk_run("sess_thr_neon", project_id="proj_multi", role="alpha",
                    model="antigravity-pro", resolved_model="OpenRouter/google/gemini-3.1-pro"),
            _mk_run("sess_thr_claude", project_id="proj_multi", role="beta",
                    model="claude-sonnet-5.5", resolved_model="claude-sonnet-5.5"),
            # parent inheritance -> pack_claude
            _mk_run("sess_parent", project_id="proj_multi", role="pup", parent_id="thr_parent",
                    model="qwen4-35b-a3b", resolved_model="basalt/qwen4-35b-a3b"),
            # explicit pack_id -> pack_neon
            _mk_run("sess_explicit", project_id="proj_multi", role="pup", pack_id="pack_neon",
                    model="qwen4-35b-a3b", resolved_model="OpenRouter/qwen/qwen4-35b-a3b"),
            # no mapping, model infers codex (no codex pack) -> primary fallback pack_neon
            _mk_run("sess_fallback", project_id="proj_multi", role="reviewer",
                    model="gpt-6-sol", resolved_model="OpenRouter/openai/gpt-6-sol"),
            # parent_detached=True -> parent skipped -> primary fallback pack_neon
            _mk_run("sess_detached", project_id="proj_multi", role="beta", parent_id="thr_parent",
                    parent_detached=True, model="gpt-6-sol",
                    resolved_model="OpenRouter/openai/gpt-6-sol"),
        ]
        return _multi_pack_state(tp), sessions

    def test_v3_multipack_keying_and_forward_compat_keys(self):
        state, sessions = self._keying_sessions()
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        packs = _packs_by_id(res)
        self.assertEqual(set(packs.keys()), {"pack_neon", "pack_claude"})

        # Every Pack record carries the 6 forward-compat keys with role/resolved None.
        for pack in res["packs"]:
            for key in _FORWARD_KEYS:
                self.assertIn(key, pack, f"pack record missing {key}")
            self.assertIsNone(pack["role"])
            self.assertIsNone(pack["resolved_model"])
            self.assertEqual(pack["project_id"], "proj_multi")

        neon = packs["pack_neon"]
        self.assertEqual(neon["pack_name"], "Neon Pack")
        self.assertEqual(neon["model_stack_id"], "neon")
        claude = packs["pack_claude"]
        self.assertEqual(claude["pack_name"], "Claude Pack")
        self.assertEqual(claude["model_stack_id"], "claude")

        # Pack attribution: neon = {thr_neon, explicit, fallback, detached};
        # claude = {thr_claude, parent}.
        neon_keys = {(b["role"], b["resolved_model"]) for b in neon["breakdown"]}
        claude_keys = {(b["role"], b["resolved_model"]) for b in claude["breakdown"]}
        self.assertEqual(neon_keys, {
            ("alpha", "OpenRouter/google/gemini-3.1-pro"),   # thread_packs mapping
            ("pup", "OpenRouter/qwen/qwen4-35b-a3b"),         # explicit pack_id
            ("reviewer", "OpenRouter/openai/gpt-6-sol"),     # primary fallback
            ("beta", "OpenRouter/openai/gpt-6-sol"),         # parent_detached fallback
        })
        self.assertEqual(claude_keys, {
            ("beta", "claude-sonnet-5.5"),                   # thread_packs mapping
            ("pup", "basalt/qwen4-35b-a3b"),                 # parent inheritance
        })

        # Every breakdown slice also carries the 6 forward-compat keys with real
        # role/resolved_model (never None).
        for pack in res["packs"]:
            for b in pack["breakdown"]:
                for key in _FORWARD_KEYS:
                    self.assertIn(key, b, f"breakdown missing {key}")
                self.assertEqual(b["project_id"], "proj_multi")
                self.assertEqual(b["pack_id"], pack["pack_id"])
                self.assertEqual(b["model_stack_id"], pack["model_stack_id"])
                self.assertIsNotNone(b["role"])
                self.assertIsNotNone(b["resolved_model"])

    def test_v2_project_defaults_pack_id_from_model_stack(self):
        state = {
            "projects": [{"id": "proj_v2", "name": "Legacy V2", "slug": "legacy-v2",
                          "model_stack_id": "codex"}],
            "thread_projects": {"sess_v2": "proj_v2"},
        }
        sessions = [_mk_run("sess_v2", role="alpha", model="gpt-6-sol",
                            resolved_model="OpenRouter/openai/gpt-6-sol")]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        packs = _packs_by_id(res)
        self.assertEqual(set(packs.keys()), {"pack_codex"})
        self.assertEqual(packs["pack_codex"]["project_id"], "proj_v2")
        self.assertEqual(packs["pack_codex"]["model_stack_id"], "codex")
        self.assertEqual(packs["pack_codex"]["pack_name"], "Legacy V2 · Codex")

    def test_unmapped_session_lands_under_unassigned(self):
        state = {
            "projects": [{"id": "proj_v2", "name": "Legacy V2", "slug": "legacy-v2",
                          "model_stack_id": "codex"}],
            "thread_projects": {"sess_v2": "proj_v2"},
        }
        sessions = [
            _mk_run("sess_v2", role="alpha", model="gpt-6-sol",
                    resolved_model="OpenRouter/openai/gpt-6-sol"),
            # No project mapping at all -> "unassigned", pack from its model_stack_id.
            _mk_run("sess_unmapped", model_stack_id="neon", role="pup",
                    model="antigravity-pro", resolved_model="OpenRouter/google/gemini-3.1-pro"),
        ]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        packs = _packs_by_id(res)
        self.assertIn("pack_neon", packs)
        self.assertEqual(packs["pack_neon"]["project_id"], "unassigned")
        self.assertEqual(packs["pack_neon"]["project_name"], "Unassigned")
        self.assertEqual(packs["pack_neon"]["pack_name"], "Neon Pack")
        self.assertEqual(packs["pack_neon"]["model_stack_id"], "neon")

    def test_project_filter_by_id_and_case_insensitive_slug(self):
        state = _multi_pack_state(include_other=True)
        sessions = [
            _mk_run("s_multi_neon", project_id="proj_multi", pack_id="pack_neon", role="alpha",
                    model="antigravity-pro", resolved_model="OpenRouter/google/gemini-3.1-pro"),
            _mk_run("s_multi_claude", project_id="proj_multi", pack_id="pack_claude", role="beta",
                    model="claude-sonnet-5.5", resolved_model="claude-sonnet-5.5"),
            _mk_run("s_other", project_id="proj_other", pack_id="pack_codex", role="alpha",
                    model="gpt-6-sol", resolved_model="OpenRouter/openai/gpt-6-sol"),
        ]
        common = dict(sessions=sessions, projects_state=state,
                      beads_by_project={}, links_by_project={}, now=NOW)

        # No filter -> both projects' packs.
        all_res = _compute_pack_usage(window="all", **common)
        self.assertEqual({p["project_id"] for p in all_res["packs"]}, {"proj_multi", "proj_other"})

        # Exact project id.
        by_id = _compute_pack_usage(window="all", project_id="proj_multi", **common)
        self.assertEqual({p["project_id"] for p in by_id["packs"]}, {"proj_multi"})
        self.assertEqual({p["pack_id"] for p in by_id["packs"]}, {"pack_neon", "pack_claude"})
        self.assertEqual(by_id["project_id"], "proj_multi")

        # Case-insensitive slug.
        by_slug = _compute_pack_usage(window="all", project_id="MULTI-PACK", **common)
        self.assertEqual({p["project_id"] for p in by_slug["packs"]}, {"proj_multi"})
        by_slug_other = _compute_pack_usage(window="all", project_id="other-proj", **common)
        self.assertEqual({p["pack_id"] for p in by_slug_other["packs"]}, {"pack_codex"})

    def test_unknown_project_filter_returns_empty(self):
        state = _multi_pack_state()
        sessions = [_mk_run("s1", project_id="proj_multi", pack_id="pack_neon", role="alpha",
                            model="antigravity-pro", resolved_model="OpenRouter/google/x")]
        res = _compute_pack_usage(window="all", project_id="nope", sessions=sessions,
                                  projects_state=state, beads_by_project={},
                                  links_by_project={}, now=NOW)
        self.assertEqual(res["packs"], [])
        self.assertEqual(res["projects"], [])
        summary = res["summary"]
        self.assertEqual(summary["pack_count"], 0)
        self.assertEqual(summary["run_count"], 0)
        self.assertEqual(summary["total_cost_usd"], 0.0)
        self.assertEqual(summary["cache_hit_pct"], 0.0)
        self.assertIsNone(summary["pass_rate_pct"])
        self.assertIsNone(summary["avg_bead_clear_s"])

    def test_window_filtering_and_invalid_window_defaults_7d(self):
        state = _multi_pack_state()
        sessions = [
            _mk_run("w_recent", project_id="proj_multi", pack_id="pack_neon", role="alpha",
                    model="antigravity-pro", resolved_model="OpenRouter/google/x",
                    upd_off=-3600),                                   # 1h ago
            _mk_run("w_mid", project_id="proj_multi", pack_id="pack_neon", role="beta",
                    model="claude-sonnet-5.5", resolved_model="claude-sonnet-5.5",
                    upd_off=-5 * 86400),                              # 5d ago
            _mk_run("w_old", project_id="proj_multi", pack_id="pack_neon", role="pup",
                    model="qwen4-35b-a3b", resolved_model="basalt/qwen4-35b-a3b",
                    upd_off=-40 * 86400),                             # 40d ago
        ]
        common = dict(sessions=sessions, projects_state=state,
                      beads_by_project={}, links_by_project={}, now=NOW)

        def run_count(window):
            res = _compute_pack_usage(window=window, **common)
            packs = _packs_by_id(res)
            return res["window"], packs["pack_neon"]["run_count"]

        self.assertEqual(run_count("24h"), ("24h", 1))     # only w_recent
        self.assertEqual(run_count("7d"), ("7d", 2))        # recent + mid
        self.assertEqual(run_count("30d"), ("30d", 2))      # 40d old excluded
        self.assertEqual(run_count("all"), ("all", 3))      # everything
        # Invalid window falls back to 7d behaviour.
        self.assertEqual(run_count("bogus"), ("7d", 2))


# ---------------------------------------------------------------------------
# 2. Role x Model aggregation math
# ---------------------------------------------------------------------------


class TestRoleModelAggregationMath(unittest.TestCase):
    def _neon_state(self):
        tp = {"m1": "pack_neon", "m2": "pack_neon", "m3": "pack_neon", "m4": "pack_neon"}
        return _multi_pack_state(tp)

    def _neon_sessions(self):
        return [
            # beta on OpenRouter qwen
            _mk_run("m1", project_id="proj_multi", role="beta", model="qwen4-35b-a3b",
                    resolved_model="OpenRouter/qwen/qwen4-35b-a3b", status="done",
                    inp=1000, cr=400, cw=200, out=400, cost=0.40, gen_s=8.0, turns=4),
            # beta on Gemini Helium (flash)
            _mk_run("m2", project_id="proj_multi", role="beta", model="antigravity-flash",
                    resolved_model="OpenRouter/google/gemini-3.1-flash", status="blocked",
                    inp=500, cr=300, cw=100, out=200, cost=0.30, gen_s=5.0, turns=3),
            # pup on local basalt ($0.00)
            _mk_run("m3", project_id="proj_multi", role="pup", model="local-basalt",
                    resolved_model="basalt/qwen4-35b-a3b", status="done",
                    inp=800, cr=600, cw=100, out=500, cost=0.0, is_local=True,
                    gen_s=10.0, turns=6),
            # pup on OpenRouter qwen (untimed)
            _mk_run("m4", project_id="proj_multi", role="pup", model="qwen4-35b-a3b",
                    resolved_model="OpenRouter/qwen/qwen4-35b-a3b", status="failed",
                    inp=200, cr=100, cw=50, out=150, cost=0.20, turns=2),
        ]

    def test_side_by_side_role_model_pack_and_summary_math(self):
        res = _compute_pack_usage(window="all", sessions=self._neon_sessions(),
                                  projects_state=self._neon_state(), beads_by_project={},
                                  links_by_project={}, now=NOW)
        packs = _packs_by_id(res)
        self.assertEqual(set(packs.keys()), {"pack_neon"})
        neon = packs["pack_neon"]

        # Pack-level exact math.
        self.assertEqual(neon["run_count"], 4)
        self.assertEqual(neon["turn_count"], 15)
        self.assertEqual(neon["input_tokens"], 2500)
        self.assertEqual(neon["cached_tokens"], 1400)
        self.assertEqual(neon["cache_read_tokens"], 1400)
        self.assertEqual(neon["cache_write_tokens"], 450)
        self.assertEqual(neon["output_tokens"], 1250)
        self.assertEqual(neon["total_tokens"], 5600)
        # local run contributes $0.00; non-local sum = 0.40 + 0.30 + 0.20.
        self.assertEqual(neon["total_cost_usd"], 0.90)
        # cache_hit = 1400 / (2500 + 1400 + 450) * 100 = 32.2
        self.assertEqual(neon["cache_hit_pct"], 32.2)
        # token-weighted across timed runs: (400+200+500) / (8+5+10) = 1100/23 = 47.8
        # (NOT the mean of per-run rates 50/40/50 = 46.7; m4 untimed is ignored)
        self.assertEqual(neon["avg_output_tok_s"], 47.8)
        self.assertEqual(neon["done_count"], 2)
        self.assertEqual(neon["blocked_count"], 1)
        self.assertEqual(neon["failed_count"], 1)
        self.assertEqual(neon["running_count"], 0)
        self.assertEqual(neon["terminal_count"], 4)
        self.assertEqual(neon["pass_rate_pct"], 50.0)
        self.assertEqual(neon["block_rate_pct"], 25.0)
        self.assertEqual(neon["fail_rate_pct"], 25.0)
        # Sparse beads (none injected).
        self.assertEqual(neon["beads_closed_count"], 0)
        self.assertIsNone(neon["avg_bead_clear_s"])
        self.assertIsNone(neon["median_bead_clear_s"])

        # Four side-by-side Role x Model slices.
        slices = {(b["role"], b["resolved_model"]): b for b in neon["breakdown"]}
        self.assertEqual(len(slices), 4)

        b_qwen = slices[("beta", "OpenRouter/qwen/qwen4-35b-a3b")]
        self.assertEqual(b_qwen["run_count"], 1)
        self.assertEqual(b_qwen["turn_count"], 4)
        self.assertEqual(b_qwen["total_cost_usd"], 0.40)
        self.assertEqual(b_qwen["total_tokens"], 2000)
        self.assertEqual(b_qwen["cache_hit_pct"], 25.0)
        self.assertEqual(b_qwen["avg_output_tok_s"], 50.0)
        self.assertEqual(b_qwen["pass_rate_pct"], 100.0)
        self.assertFalse(b_qwen["is_local"])

        b_gem = slices[("beta", "OpenRouter/google/gemini-3.1-flash")]
        self.assertEqual(b_gem["total_cost_usd"], 0.30)
        self.assertEqual(b_gem["cache_hit_pct"], 33.3)
        self.assertEqual(b_gem["avg_output_tok_s"], 40.0)
        self.assertEqual(b_gem["block_rate_pct"], 100.0)
        self.assertEqual(b_gem["pass_rate_pct"], 0.0)

        p_basalt = slices[("pup", "basalt/qwen4-35b-a3b")]
        self.assertEqual(p_basalt["total_cost_usd"], 0.0)   # local => $0.00
        self.assertTrue(p_basalt["is_local"])
        self.assertEqual(p_basalt["cache_hit_pct"], 40.0)
        self.assertEqual(p_basalt["avg_output_tok_s"], 50.0)
        self.assertEqual(p_basalt["pass_rate_pct"], 100.0)

        p_qwen = slices[("pup", "OpenRouter/qwen/qwen4-35b-a3b")]
        self.assertEqual(p_qwen["total_cost_usd"], 0.20)
        self.assertIsNone(p_qwen["avg_output_tok_s"])       # untimed run
        self.assertEqual(p_qwen["cache_hit_pct"], 28.6)
        self.assertEqual(p_qwen["fail_rate_pct"], 100.0)

        # Fleet summary mirrors the single pack.
        summary = res["summary"]
        self.assertEqual(summary["pack_count"], 1)
        self.assertEqual(summary["run_count"], 4)
        self.assertEqual(summary["total_cost_usd"], 0.90)
        self.assertEqual(summary["cache_hit_pct"], 32.2)
        self.assertEqual(summary["avg_output_tok_s"], 47.8)
        self.assertEqual(summary["pass_rate_pct"], 50.0)

    def test_running_runs_do_not_penalize_rates(self):
        state = _multi_pack_state({"r1": "pack_neon", "r2": "pack_neon", "r3": "pack_neon"})
        sessions = [
            _mk_run("r1", project_id="proj_multi", role="alpha", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", status="done", turns=1),
            _mk_run("r2", project_id="proj_multi", role="beta", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", status="running", turns=1),
            _mk_run("r3", project_id="proj_multi", role="pup", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", status="running", turns=1),
        ]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        neon = _packs_by_id(res)["pack_neon"]
        self.assertEqual(neon["done_count"], 1)
        self.assertEqual(neon["running_count"], 2)
        self.assertEqual(neon["terminal_count"], 1)   # only the done run is terminal
        self.assertEqual(neon["pass_rate_pct"], 100.0)
        self.assertEqual(neon["block_rate_pct"], 0.0)
        self.assertEqual(neon["fail_rate_pct"], 0.0)

    def test_all_running_pack_yields_none_rates(self):
        state = _multi_pack_state({"a1": "pack_neon", "a2": "pack_neon"})
        sessions = [
            _mk_run("a1", project_id="proj_multi", role="alpha", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", status="running", turns=1),
            _mk_run("a2", project_id="proj_multi", role="beta", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", status="in_progress", turns=1),
        ]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        neon = _packs_by_id(res)["pack_neon"]
        self.assertEqual(neon["running_count"], 2)
        self.assertEqual(neon["terminal_count"], 0)
        self.assertIsNone(neon["pass_rate_pct"])
        self.assertIsNone(neon["block_rate_pct"])
        self.assertIsNone(neon["fail_rate_pct"])

    def test_model_mismatch_uses_actual_model(self):
        state = _multi_pack_state({"mm": "pack_neon"})
        sessions = [_mk_run("mm", project_id="proj_multi", role="beta",
                            model="claude-sonnet-5.5", resolved_model="claude-sonnet-5.5",
                            model_mismatch=True, actual_model="OpenRouter/qwen/qwen4-35b-a3b",
                            turns=2)]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        neon = _packs_by_id(res)["pack_neon"]
        self.assertEqual(len(neon["breakdown"]), 1)
        b = neon["breakdown"][0]
        self.assertEqual(b["resolved_model"], "OpenRouter/qwen/qwen4-35b-a3b")
        self.assertEqual(b["role"], "beta")

    def test_role_normalization(self):
        state = _multi_pack_state({"n1": "pack_neon", "n2": "pack_neon",
                                   "n3": "pack_neon", "n4": "pack_neon"})
        sessions = [
            _mk_run("n1", project_id="proj_multi", role="orchestrator", model="claude-opus-5.5",
                    resolved_model="claude-opus-5.5", turns=1),
            _mk_run("n2", project_id="proj_multi", role="manager", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", turns=1),
            _mk_run("n3", project_id="proj_multi", role="worker", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", turns=1),
            _mk_run("n4", project_id="proj_multi", role="review", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", turns=1),
        ]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        roles = {b["resolved_model"]: b["role"] for b in _packs_by_id(res)["pack_neon"]["breakdown"]}
        # Each distinct resolved_model maps to its normalized role.
        self.assertEqual(roles["claude-opus-5.5"], "alpha")     # orchestrator
        # beta/worker/review all resolve to claude-sonnet-5.5; check their roles exist.
        neon = _packs_by_id(res)["pack_neon"]
        role_set = {b["role"] for b in neon["breakdown"]}
        self.assertEqual(role_set, {"alpha", "beta", "pup", "reviewer"})

    def test_provider_and_local_flags_on_slices(self):
        state = _multi_pack_state({"p1": "pack_neon", "p2": "pack_neon"})
        sessions = [
            _mk_run("p1", project_id="proj_multi", role="pup", model="local-basalt",
                    resolved_model="basalt/qwen4-35b-a3b", is_local=True, turns=1),
            _mk_run("p2", project_id="proj_multi", role="beta", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", is_sub=True, turns=1),
        ]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        slices = {b["resolved_model"]: b for b in _packs_by_id(res)["pack_neon"]["breakdown"]}
        basalt = slices["basalt/qwen4-35b-a3b"]
        self.assertTrue(basalt["is_local"])
        self.assertIn("provider", basalt)
        sonnet = slices["claude-sonnet-5.5"]
        self.assertTrue(sonnet["is_subscription"])
        self.assertFalse(sonnet["is_local"])
        self.assertIn("provider", sonnet)

    def test_tok_per_sec_fallback_when_untimed(self):
        state = _multi_pack_state({"t1": "pack_neon"})
        # No gen_duration but stats.tok_per_sec=20 and out=100 -> derived dur = 100/20 = 5s.
        sessions = [_mk_run("t1", project_id="proj_multi", role="pup", model="qwen4-35b-a3b",
                            resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
                            inp=0, cr=0, cw=0, out=100, tok_s=20.0, turns=1)]
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        neon = _packs_by_id(res)["pack_neon"]
        self.assertEqual(neon["avg_output_tok_s"], 20.0)

    def test_avg_output_tok_s_none_when_no_timing_data(self):
        state = _multi_pack_state({"u1": "pack_neon"})
        sessions = [_mk_run("u1", project_id="proj_multi", role="pup", model="qwen4-35b-a3b",
                            resolved_model="OpenRouter/qwen/qwen4-35b-a3b",
                            inp=10, cr=0, cw=0, out=100, turns=1)]  # no gen_s, no tok_s
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        neon = _packs_by_id(res)["pack_neon"]
        self.assertIsNone(neon["avg_output_tok_s"])

    def test_turn_count_sources(self):
        state = _multi_pack_state({"c1": "pack_neon", "c2": "pack_neon", "c3": "pack_neon"})
        sessions = [
            # turn_count wins over usage.num_turns
            _mk_run("c1", project_id="proj_multi", role="alpha", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", turns=3, num_turns=7),
            # usage.num_turns used when no top-level turn_count
            _mk_run("c2", project_id="proj_multi", role="beta", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", num_turns=9),
            # num_turns top-level used when turn_count absent
            _mk_run("c3", project_id="proj_multi", role="pup", model="claude-sonnet-5.5",
                    resolved_model="claude-sonnet-5.5", turns=None),
        ]
        # c3 has neither turn_count nor num_turns nor warm -> 0 turns.
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={}, links_by_project={}, now=NOW)
        neon = _packs_by_id(res)["pack_neon"]
        self.assertEqual(neon["turn_count"], 3 + 9 + 0)


# ---------------------------------------------------------------------------
# 3. Bead clear-speed math & attribution
# ---------------------------------------------------------------------------


class TestBeadClearSpeedMath(unittest.TestCase):
    def _single_pack_state(self):
        # v3 project with one primary pack so unlinked beads fall back to it.
        return {"projects": [{
            "id": "proj_one", "name": "One Pack", "slug": "one-pack",
            "primary_pack_id": "pack_neon", "thread_packs": {},
            "packs": [
                {"id": "pack_neon", "name": "Neon Pack", "model_stack_id": "neon",
                 "color": "#5bc0eb", "slug": "neon", "priority": 0, "state": "active"},
            ],
        }], "thread_projects": {}}

    def _bead(self, bid, *, status="closed", start_off=None, close_off=None,
              created_off=None, pack_id=None):
        b = {"id": bid, "status": status}
        if start_off is not None:
            b["started_at"] = _ts(start_off)
        if created_off is not None:
            b["created_at"] = _ts(created_off)
        if close_off is not None:
            b["closed_at"] = _ts(close_off)
        if pack_id is not None:
            b["pack_id"] = pack_id
        return b

    def test_odd_and_even_clear_time_avg_median(self):
        # Odd count: durations 10, 20, 90 -> avg 40, median 20.
        state = self._single_pack_state()
        beads = [
            self._bead("d1", start_off=-10, close_off=0),
            self._bead("d2", start_off=-20, close_off=0),
            self._bead("d3", start_off=-90, close_off=0),
        ]
        res = _compute_pack_usage(window="all", sessions=[], projects_state=state,
                                  beads_by_project={"proj_one": beads},
                                  links_by_project={"proj_one": {}}, now=NOW)
        pack = _packs_by_id(res)["pack_neon"]
        self.assertEqual(pack["beads_closed_count"], 3)
        self.assertEqual(pack["run_count"], 0)
        self.assertEqual(pack["avg_bead_clear_s"], 40.0)
        self.assertEqual(pack["median_bead_clear_s"], 20.0)

        # Even count: durations 10, 20, 30, 100 -> avg 40, median 25.
        beads_even = [
            self._bead("e1", start_off=-10, close_off=0),
            self._bead("e2", start_off=-20, close_off=0),
            self._bead("e3", start_off=-30, close_off=0),
            self._bead("e4", start_off=-100, close_off=0),
        ]
        res2 = _compute_pack_usage(window="all", sessions=[], projects_state=state,
                                   beads_by_project={"proj_one": beads_even},
                                   links_by_project={"proj_one": {}}, now=NOW)
        pack2 = _packs_by_id(res2)["pack_neon"]
        self.assertEqual(pack2["beads_closed_count"], 4)
        self.assertEqual(pack2["avg_bead_clear_s"], 40.0)
        self.assertEqual(pack2["median_bead_clear_s"], 25.0)

    def test_created_at_fallback_when_started_missing(self):
        state = self._single_pack_state()
        beads = [self._bead("c1", created_off=-50, close_off=0)]  # no started_at
        res = _compute_pack_usage(window="all", sessions=[], projects_state=state,
                                  beads_by_project={"proj_one": beads},
                                  links_by_project={"proj_one": {}}, now=NOW)
        pack = _packs_by_id(res)["pack_neon"]
        self.assertEqual(pack["beads_closed_count"], 1)
        self.assertEqual(pack["avg_bead_clear_s"], 50.0)
        self.assertEqual(pack["median_bead_clear_s"], 50.0)

    def test_open_and_in_progress_beads_ignored(self):
        state = self._single_pack_state()
        beads = [
            self._bead("o1", status="open", start_off=-100, close_off=0),
            self._bead("o2", status="in_progress", start_off=-100, close_off=0),
            self._bead("c1", status="closed", start_off=-10, close_off=0),
        ]
        res = _compute_pack_usage(window="all", sessions=[], projects_state=state,
                                  beads_by_project={"proj_one": beads},
                                  links_by_project={"proj_one": {}}, now=NOW)
        pack = _packs_by_id(res)["pack_neon"]
        self.assertEqual(pack["beads_closed_count"], 1)
        self.assertEqual(pack["avg_bead_clear_s"], 10.0)

    def test_bead_window_filtering(self):
        state = self._single_pack_state()
        beads = [
            self._bead("recent", start_off=-3600, close_off=-3600),     # closed 1h ago
            self._bead("old", start_off=-200000, close_off=-200000),    # closed long ago
        ]
        common = dict(sessions=[], projects_state=state,
                      beads_by_project={"proj_one": beads}, links_by_project={"proj_one": {}},
                      now=NOW)
        r24 = _compute_pack_usage(window="24h", **common)
        self.assertEqual(_packs_by_id(r24)["pack_neon"]["beads_closed_count"], 1)
        r_all = _compute_pack_usage(window="all", **common)
        self.assertEqual(_packs_by_id(r_all)["pack_neon"]["beads_closed_count"], 2)

    def test_bead_attribution_paths(self):
        state = _multi_pack_state({"thr_claude": "pack_claude", "thr_neon": "pack_neon"})
        # Sessions populate session_to_pack for active_beta_id / thread_ids attribution.
        sessions = [
            _mk_run("sess_beta_claude", project_id="proj_multi", pack_id="pack_claude",
                    role="beta", model="claude-sonnet-5.5", resolved_model="claude-sonnet-5.5"),
            _mk_run("sess_neon", project_id="proj_multi", pack_id="pack_neon",
                    role="pup", model="qwen4-35b-a3b", resolved_model="OpenRouter/qwen/q"),
        ]
        beads = [
            # 1. explicit link pack_id
            self._bead("b1", start_off=-3600, close_off=0),
            # 2. active_beta_id via thread_packs
            self._bead("b2", start_off=-1800, close_off=0),
            # 3. active_beta_id via session_to_pack
            self._bead("b3", start_off=-900, close_off=0),
            # 4. thread_ids via thread_packs
            self._bead("b4", start_off=-600, close_off=0),
            # 5. thread_ids via session_to_pack
            self._bead("b5", start_off=-300, close_off=0),
            # 6. no link -> primary fallback (pack_neon)
            self._bead("b6", start_off=-120, close_off=0),
            # ignored (open)
            self._bead("b7", status="open", start_off=-10, close_off=0),
        ]
        links = {
            "b1": {"pack_id": "pack_neon"},
            "b2": {"active_beta_id": "thr_claude"},
            "b3": {"active_beta_id": "sess_neon"},
            "b4": {"thread_ids": ["thr_claude"]},
            "b5": {"thread_ids": ["sess_beta_claude"]},
            "b6": {},
            "b7": {},
        }
        res = _compute_pack_usage(window="all", sessions=sessions, projects_state=state,
                                  beads_by_project={"proj_multi": beads},
                                  links_by_project={"proj_multi": links}, now=NOW)
        packs = _packs_by_id(res)
        neon = packs["pack_neon"]
        claude = packs["pack_claude"]
        # neon: b1(3600), b3(900), b6(120) -> count 3, avg (3600+900+120)/3 = 1540.0
        self.assertEqual(neon["beads_closed_count"], 3)
        self.assertEqual(neon["avg_bead_clear_s"], 1540.0)
        self.assertEqual(neon["median_bead_clear_s"], 900.0)
        # claude: b2(1800), b4(600), b5(300) -> count 3, avg 900.0, median 600.0
        self.assertEqual(claude["beads_closed_count"], 3)
        self.assertEqual(claude["avg_bead_clear_s"], 900.0)
        self.assertEqual(claude["median_bead_clear_s"], 600.0)

    def test_v2_bead_falls_back_to_pack_model_stack(self):
        state = {"projects": [{"id": "proj_v2", "name": "Legacy V2", "slug": "legacy-v2",
                               "model_stack_id": "codex"}], "thread_projects": {}}
        beads = [self._bead("v2b", start_off=-7200, close_off=0)]  # no link
        res = _compute_pack_usage(window="all", sessions=[], projects_state=state,
                                  beads_by_project={"proj_v2": beads},
                                  links_by_project={"proj_v2": {}}, now=NOW)
        packs = _packs_by_id(res)
        self.assertEqual(set(packs.keys()), {"pack_codex"})
        self.assertEqual(packs["pack_codex"]["beads_closed_count"], 1)
        self.assertEqual(packs["pack_codex"]["avg_bead_clear_s"], 7200.0)

    def test_beads_without_sessions_still_appear(self):
        # Beads attributed to pack_claude but no sessions map to it -> run_count 0.
        state = _multi_pack_state()
        beads = [
            self._bead("bc1", start_off=-3600, close_off=0),
            self._bead("bc2", start_off=-1200, close_off=0),
        ]
        links = {"bc1": {"pack_id": "pack_claude"}, "bc2": {"pack_id": "pack_claude"}}
        res = _compute_pack_usage(window="all", sessions=[], projects_state=state,
                                  beads_by_project={"proj_multi": beads},
                                  links_by_project={"proj_multi": links}, now=NOW)
        packs = _packs_by_id(res)
        self.assertIn("pack_claude", packs)
        claude = packs["pack_claude"]
        self.assertEqual(claude["run_count"], 0)
        self.assertEqual(claude["beads_closed_count"], 2)
        self.assertEqual(claude["avg_bead_clear_s"], 2400.0)


# ---------------------------------------------------------------------------
# 4. HTTP routes & Demo Mode
# ---------------------------------------------------------------------------


class _HttpTestBase(unittest.TestCase):
    """Shared ephemeral 127.0.0.1:0 server + hermetic loader mocks."""

    def setUp(self):
        self._stack = contextlib.ExitStack()
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            self._stack.close()

    def _req(self, path):
        req = urllib.request.Request(self.base_url + path, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})

    def _patch_live_loaders(self, sessions, projects_state):
        self._stack.enter_context(mock.patch.object(_server, "_list_sessions", lambda *a, **k: sessions))
        self._stack.enter_context(mock.patch.object(
            _projects, "load_projects_state", lambda *a, **k: projects_state))
        self._stack.enter_context(mock.patch.object(
            _providers, "load_profiles_state",
            lambda *a, **k: {"profiles": [], "active_profile_id": None}))

        class _FakeLinkStore:
            def __init__(self, *a, **k):
                pass

            def get_links(self):
                return {}

        self._stack.enter_context(mock.patch.object(_beads_store, "TaskLinkStore", _FakeLinkStore))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))


def _route_sessions():
    return [
        _mk_run("r1", project_id="proj_multi", pack_id="pack_neon", role="alpha",
                model="antigravity-pro", resolved_model="OpenRouter/google/gemini-3.1-pro",
                status="done", inp=100, cr=50, cw=10, out=20, cost=0.05,
                upd_off=-3600),
        _mk_run("r2", project_id="proj_multi", pack_id="pack_claude", role="beta",
                model="claude-sonnet-5.5", resolved_model="claude-sonnet-5.5",
                status="done", inp=200, cr=100, cw=20, out=40, cost=0.10,
                upd_off=-3600),
    ]


class TestPackUsageHttpRoutes(_HttpTestBase):
    def _setup(self):
        self._patch_live_loaders(_route_sessions(), _multi_pack_state())

    def test_usage_packs_all_windows_and_filter(self):
        self._setup()
        for window in ("24h", "7d", "30d", "all"):
            status, body = self._req("/api/usage/packs?window=%s" % window)
            self.assertEqual(status, 200, f"window={window}")
            self.assertTrue(body["ok"])
            self.assertEqual(body["window"], window)
            self.assertIsInstance(body["packs"], list)
            self.assertGreaterEqual(len(body["packs"]), 2)
            for pack in body["packs"]:
                for key in _FORWARD_KEYS:
                    self.assertIn(key, pack)

        # Project filter by id and by case-insensitive slug.
        status, by_id = self._req("/api/usage/packs?window=7d&project_id=proj_multi")
        self.assertEqual(status, 200)
        self.assertEqual({p["project_id"] for p in by_id["packs"]}, {"proj_multi"})
        status, by_slug = self._req("/api/usage/packs?window=7d&project_id=multi-pack")
        self.assertEqual(status, 200)
        self.assertEqual({p["project_id"] for p in by_slug["packs"]}, {"proj_multi"})

        # Unknown project -> empty packs, zeroed summary.
        status, none = self._req("/api/usage/packs?window=7d&project_id=nope")
        self.assertEqual(status, 200)
        self.assertEqual(none["packs"], [])
        self.assertEqual(none["summary"]["pack_count"], 0)

    def test_usage_route_attaches_pack_analytics_summary(self):
        self._setup()
        base_report = {"window": "7d", "summary": {"total_cost_usd": 9.99},
                       "by_model": [{"model": "x"}]}
        self._stack.enter_context(mock.patch.object(
            _server, "_compute_usage_report",
            lambda window="7d", harness_sessions=None: json.loads(json.dumps(base_report))))
        self._stack.enter_context(mock.patch.object(_server, "_compute_spend_guard",
                                                    lambda *a, **k: {}))
        status, report = self._req("/api/usage?window=7d")
        self.assertEqual(status, 200)
        # Existing fields untouched.
        self.assertEqual(report["summary"], {"total_cost_usd": 9.99})
        self.assertEqual(report["by_model"], [{"model": "x"}])
        # The pack-analytics hook is attached with the concise shape.
        pas = report.get("pack_analytics_summary")
        self.assertIsInstance(pas, dict)
        self.assertEqual(pas["window"], "7d")
        self.assertIn("pack_count", pas)
        self.assertIn("summary", pas)
        self.assertIn("top_packs", pas)
        self.assertIsInstance(pas["top_packs"], list)


class TestPackUsageDemoMode(_HttpTestBase):
    def test_demo_packs_three_synthetic_packs(self):
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", True))
        status, body = self._req("/api/usage/packs?window=7d")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        packs = _packs_by_id(body)
        self.assertEqual(set(packs.keys()), {"pack_neon", "pack_claude", "pack_codex"})

        neon = packs["pack_neon"]
        roles = [b["role"] for b in neon["breakdown"]]
        self.assertGreaterEqual(roles.count("beta"), 2)
        self.assertGreaterEqual(roles.count("pup"), 2)
        # The local basalt pup slice is $0.0 and flagged is_local.
        local_slices = [b for b in neon["breakdown"]
                        if str(b.get("resolved_model", "")).startswith("basalt/")
                        or b.get("model_alias") == "local-basalt"]
        self.assertTrue(local_slices, "expected a local-basalt slice in Neon")
        for ls in local_slices:
            self.assertTrue(ls["is_local"])
            self.assertEqual(ls["total_cost_usd"], 0.0)

    def test_demo_window_scaling_and_sparse_codex_beads(self):
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", True))
        _, w24 = self._req("/api/usage/packs?window=24h")
        _, w7 = self._req("/api/usage/packs?window=7d")
        _, w30 = self._req("/api/usage/packs?window=30d")

        c24 = _packs_by_id(w24)["pack_codex"]
        c7 = _packs_by_id(w7)["pack_codex"]
        c30 = _packs_by_id(w30)["pack_codex"]

        # Codex is sparse at 24h: zero closed beads, null clear times.
        self.assertEqual(c24["beads_closed_count"], 0)
        self.assertIsNone(c24["avg_bead_clear_s"])
        self.assertIsNone(c24["median_bead_clear_s"])

        # Metrics scale monotonically 24h < 7d < 30d.
        self.assertLess(c24["total_cost_usd"], c7["total_cost_usd"])
        self.assertLess(c7["total_cost_usd"], c30["total_cost_usd"])
        self.assertLess(c24["total_tokens"], c7["total_tokens"])
        self.assertLess(c7["total_tokens"], c30["total_tokens"])
        # Exact 7d Codex cost = alpha 1.12 + pup 0.38.
        self.assertAlmostEqual(c7["total_cost_usd"], 1.5, places=4)

    def test_demo_project_filter(self):
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", True))
        status, by_slug = self._req("/api/usage/packs?window=7d&project_id=acme-api")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(by_slug["packs"]), 3)
        self.assertEqual(by_slug["projects"][0]["project_id"], "proj_demo_acme")

        status, by_id = self._req("/api/usage/packs?window=7d&project_id=proj_demo_acme")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(by_id["packs"]), 3)

        status, none = self._req("/api/usage/packs?window=7d&project_id=nope")
        self.assertEqual(status, 200)
        self.assertEqual(none["packs"], [])
        self.assertEqual(none["projects"], [])

    def test_demo_usage_includes_pack_analytics_summary(self):
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", True))
        status, usage = self._req("/api/usage?window=7d")
        self.assertEqual(status, 200)
        pas = usage.get("pack_analytics_summary")
        self.assertIsInstance(pas, dict)
        self.assertEqual(pas["window"], "7d")
        self.assertEqual(pas["pack_count"], 3)
        self.assertIsInstance(pas["top_packs"], list)
        self.assertGreaterEqual(len(pas["top_packs"]), 1)


class TestPackAnalyticsSandboxGuard(unittest.TestCase):
    def test_no_live_home_state_and_zero_network(self):
        # Sandboxed module paths must never point at live home dirs.
        for mod, attr in (
            (_projects, "PROJECTS_PATH"),
            (_providers, "PROFILES_PATH"),
            (_server, "WOLFEDEN_CONFIG_PATH"),
            (_server, "RUNTIME_TOKENS_PATH"),
        ):
            p = getattr(mod, attr)
            self.assertFalse(is_under_live_home_state(p), f"{attr}={p} leaked into live home")
            for live in (REAL_CLAUDE_DIR, REAL_GEMINI_DIR, REAL_CODEX_DIR, REAL_WOLFE_DIR):
                self.assertNotIn(live, pathlib.Path(p).resolve().parents)

        # A fully-injected computation performs zero network calls.
        state = _multi_pack_state()
        sessions = [_mk_run("g1", project_id="proj_multi", pack_id="pack_neon", role="alpha",
                            model="antigravity-pro", resolved_model="OpenRouter/google/x")]
        with mock.patch.object(urllib.request, "urlopen") as net_mock, \
             mock.patch.object(subprocess, "run") as proc_mock, \
             mock.patch.object(_providers, "load_profiles_state",
                               return_value={"profiles": [], "active_profile_id": None}):
            res = _server._compute_pack_usage_analytics(
                window="all", sessions=sessions, projects_state=state,
                beads_by_project={}, links_by_project={}, now=NOW)
            net_mock.assert_not_called()
            proc_mock.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["packs"]), 1)


# ---------------------------------------------------------------------------
# 5. Frontend UI static & Node-executed unit tests
# ---------------------------------------------------------------------------


class TestPackAnalyticsFrontendUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")

    def _slice(self, start_marker, end_marker):
        i = self.html.index(start_marker)
        j = self.html.index(end_marker, i)
        return self.html[i:j]

    def test_inline_scripts_pass_node_check(self):
        if not self.node_bin:
            self.skipTest("node not available on PATH")
        blocks = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreaterEqual(len(blocks), 1)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for idx, src in enumerate(blocks):
                js_path = pathlib.Path(tmp) / f"block_{idx}.js"
                js_path.write_text(src, encoding="utf-8", newline="\n")
                proc = subprocess.run([self.node_bin, "--check", str(js_path)],
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0,
                                 msg=f"script block {idx} syntax error: {proc.stderr}")

    def test_required_dom_anchors_exist(self):
        for dom_id in (
            'id="packAnalyticsCard"',
            'id="packAnalyticsWinPills"',
            'id="packAnalyticsProjectFilter"',
            'id="packAnalyticsCards"',
            'id="packAnalyticsBody"',
        ):
            self.assertIn(dom_id, self.html)
        for sort_key in ("total_cost_usd", "total_tokens", "cache_hit_pct",
                         "avg_output_tok_s", "avg_bead_clear_s", "pass_rate_pct",
                         "block_rate_pct"):
            self.assertIn('data-pack-sort="%s"' % sort_key, self.html,
                          f"missing sortable header data-pack-sort={sort_key}")
        self.assertIn("window._wolfedenPackAnalyticsHelpers", self.html)

    def test_node_pack_analytics_helpers(self):
        if not self.node_bin:
            self.skipTest("node not available on PATH")

        esc_fn = self._slice("  function esc(str) {", "  function toText(val) {")
        money_fn = self._slice("  function fmtMoney(val, sampled) {", "  function fmtWeeklyPct(")
        tokens_fn = self._slice("  function fmtTokens(n) {", "  // Token-rate formatting.")
        helper_fn = self._slice("  function packKeyOf(pack) {", "  function syncPackWindowPills(win) {")
        export_fn = self._slice("  window._wolfedenPackAnalyticsHelpers = {",
                                "  async function fetchUsage() {")

        harness = "\n".join([
            "const assert = require('assert');",
            "const window = {};",
            esc_fn,
            money_fn,
            tokens_fn,
            helper_fn,
            export_fn,
            r"""
const H = window._wolfedenPackAnalyticsHelpers;
assert(H, "helpers must be exported on window._wolfedenPackAnalyticsHelpers");
for (const fn of ["packKeyOf", "formatBeadDuration", "formatTokRate", "formatPct",
                  "sortPackRows", "renderPackCardsHtml", "renderPackTableRowsHtml",
                  "renderPackBreakdownHtml"]) {
  assert(typeof H[fn] === "function", "missing helper " + fn);
}

// --- formatBeadDuration ---
assert.strictEqual(H.formatBeadDuration(null), null);
assert.strictEqual(H.formatBeadDuration(undefined), null);
assert.strictEqual(H.formatBeadDuration(NaN), null);
assert.strictEqual(H.formatBeadDuration(-5), null);
assert.strictEqual(H.formatBeadDuration(45), "45s");
assert.strictEqual(H.formatBeadDuration(1140), "19m");
assert.strictEqual(H.formatBeadDuration(5400), "1.5h");

// --- sortPackRows: null/NaN always last, both directions ---
function mkPack(o) {
  return Object.assign({
    project_id: "p", pack_id: "pk", pack_name: "P",
    total_cost_usd: 0, total_tokens: 0, cache_hit_pct: 0,
    avg_output_tok_s: null, avg_bead_clear_s: null,
    pass_rate_pct: null, block_rate_pct: null,
  }, o || {});
}
const packs = [
  mkPack({pack_id: "a", total_cost_usd: 5, total_tokens: 100, cache_hit_pct: 10,
          avg_output_tok_s: 20, avg_bead_clear_s: 100, pass_rate_pct: 50, block_rate_pct: 5}),
  mkPack({pack_id: "b", total_cost_usd: 1, total_tokens: 50, cache_hit_pct: 20,
          avg_output_tok_s: null, avg_bead_clear_s: null, pass_rate_pct: null, block_rate_pct: 10}),
  mkPack({pack_id: "c", total_cost_usd: 3, total_tokens: 200, cache_hit_pct: 5,
          avg_output_tok_s: 40, avg_bead_clear_s: 50, pass_rate_pct: 80, block_rate_pct: null}),
];
const ids = (arr) => arr.map((p) => p.pack_id);
// numeric desc / asc
assert.deepStrictEqual(ids(H.sortPackRows(packs, "total_cost_usd", "desc")), ["a", "c", "b"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "total_cost_usd", "asc")), ["b", "c", "a"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "total_tokens", "desc")), ["c", "a", "b"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "total_tokens", "asc")), ["b", "a", "c"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "cache_hit_pct", "desc")), ["b", "a", "c"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "cache_hit_pct", "asc")), ["c", "a", "b"]);
// null-last keys: a=20,b=null,c=40 (avg_output_tok_s)
assert.deepStrictEqual(ids(H.sortPackRows(packs, "avg_output_tok_s", "desc")), ["c", "a", "b"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "avg_output_tok_s", "asc")), ["a", "c", "b"]);
// a=100,b=null,c=50 (avg_bead_clear_s)
assert.deepStrictEqual(ids(H.sortPackRows(packs, "avg_bead_clear_s", "desc")), ["a", "c", "b"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "avg_bead_clear_s", "asc")), ["c", "a", "b"]);
// a=50,b=null,c=80 (pass_rate_pct)
assert.deepStrictEqual(ids(H.sortPackRows(packs, "pass_rate_pct", "desc")), ["c", "a", "b"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "pass_rate_pct", "asc")), ["a", "c", "b"]);
// a=5,b=10,c=null (block_rate_pct)
assert.deepStrictEqual(ids(H.sortPackRows(packs, "block_rate_pct", "desc")), ["b", "a", "c"]);
assert.deepStrictEqual(ids(H.sortPackRows(packs, "block_rate_pct", "asc")), ["a", "b", "c"]);

// --- sparse pack renders honest muted state (no NaN, no fake 0s) ---
const sparse = mkPack({pack_id: "sparse", beads_closed_count: 0, avg_bead_clear_s: null,
                       avg_output_tok_s: null, pass_rate_pct: null, block_rate_pct: null,
                       total_cost_usd: 0, total_tokens: 0, cache_hit_pct: 0});
const cardsHtml = H.renderPackCardsHtml([sparse], {});
assert(cardsHtml.includes("No closed beads in window"), "sparse bead copy missing in cards");
assert(cardsHtml.includes("&mdash;"), "sparse em-dash missing in cards");
assert(!cardsHtml.includes("NaN"), "cards must not contain NaN");
assert(!cardsHtml.includes("0s"), "cards must not contain fake 0s");
const rowsHtml = H.renderPackTableRowsHtml([sparse], {});
assert(!rowsHtml.includes("NaN"), "rows must not contain NaN");
assert(!rowsHtml.includes("0s"), "rows must not contain fake 0s");
assert(rowsHtml.includes("No closed beads in window"), "sparse bead copy missing in rows");

// --- expanded pack row renders role x model breakdown ---
const expPack = mkPack({project_id: "projX", pack_id: "packX", beads_closed_count: 2,
  avg_bead_clear_s: 100, median_bead_clear_s: 100, breakdown: [
    {role: "beta", resolved_model: "OpenRouter/qwen/x", model_label: "Qwen X", model_alias: "qwen",
     run_count: 3, turn_count: 5, total_cost_usd: 0.5, total_tokens: 1000, cache_hit_pct: 50,
     avg_output_tok_s: 30, pass_rate_pct: 100, block_rate_pct: 0, is_local: false},
    {role: "pup", resolved_model: "basalt/qwen", model_label: "Qwen Local", model_alias: "local-basalt",
     run_count: 2, turn_count: 3, total_cost_usd: 0.0, total_tokens: 500, cache_hit_pct: 40,
     avg_output_tok_s: 20, pass_rate_pct: 100, block_rate_pct: 0, is_local: true},
  ]});
const expKey = H.packKeyOf(expPack);
const expRows = H.renderPackTableRowsHtml([expPack], {expandedMap: {[expKey]: true}});
assert(expRows.includes("pack-breakdown-row"), "expanded breakdown row missing");
assert(expRows.includes("role-beta"), "beta role badge missing");
assert(expRows.includes("role-pup"), "pup role badge missing");
assert(expRows.includes("$0 local"), "local chip missing for is_local slice");

// --- empty state ---
const emptyCards = H.renderPackCardsHtml([], {});
assert(emptyCards.includes("No pack activity recorded in this window"), "empty cards copy");
const emptyRows = H.renderPackTableRowsHtml([], {});
assert(emptyRows.includes("No pack activity recorded in this window"), "empty rows copy");
assert(emptyRows.includes("pack-empty-state"), "empty state class");

// --- XSS escaping ---
const xss = mkPack({pack_id: "x", pack_name: "<img src=x onerror=alert(1)>",
  color: "javascript:alert(1)", breakdown: [
    {role: "beta", resolved_model: "<script>alert(1)</script>", model_label: "", model_alias: "",
     run_count: 1, turn_count: 1, total_cost_usd: 0, total_tokens: 0, cache_hit_pct: 0,
     avg_output_tok_s: null, pass_rate_pct: null, block_rate_pct: null, is_local: false},
  ]});
const xssCards = H.renderPackCardsHtml([xss], {});
assert(!xssCards.includes("<img src=x"), "pack_name img must be escaped");
assert(!xssCards.includes("javascript:alert(1)"), "color javascript: must be rejected");
const xssRows = H.renderPackTableRowsHtml([xss], {expandedMap: {[H.packKeyOf(xss)]: true}});
assert(!xssRows.includes("<img src=x"), "row pack_name img must be escaped");
assert(!xssRows.includes("<script>alert(1)</script>"), "resolved_model script must be escaped");
assert(!xssRows.includes("javascript:alert(1)"), "row color javascript: must be rejected");

console.log("NODE_UI_OK");
""",
        ])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            js_file = pathlib.Path(tmp) / "pack_ui_test.js"
            js_file.write_text(harness, encoding="utf-8", newline="\n")
            env = dict(os.environ)
            env["TZ"] = "UTC"
            proc = subprocess.run([self.node_bin, str(js_file)], capture_output=True,
                                  text=True, timeout=30, env=env)
            self.assertEqual(proc.returncode, 0,
                             msg=f"Node UI tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("NODE_UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)