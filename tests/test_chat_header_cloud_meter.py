#!/usr/bin/env python3
"""Hermetic unit, static, and Node-executed JS tests for the chat-header cloud usage meter.

Test classes:
1. `TestCloudUsageBackend` — unit tests for `_compute_platform_cloud_usage`
   (live Claude OAuth + 24h burn pace preferred, 7d-average fallback, genuine-zero idle,
   already->=100% reached, multi-platform claude/antigravity/codex with extra_sessions
   filtering) and `_attach_plan_quota_stats` (3-segment clamping/skew handling, stale
   cloud_* stripping for local/api sessions), plus live HTTP `/api/config`, `/api/sessions`
   and `/api/sessions/<id>` checks against a hermetic server.
2. `TestCloudMeterFrontendStaticAndJSUnits` — UTF-8/LF hygiene, `node --check` on every
   inline `<script>` block, static CSS/markup assertions for the 3-segment cloud meter,
   and Node-executed unit tests of the real `fmtCloudPct`, `fmtCloudBurnShort`,
   `computeCloudMeterModel` (with the real `sessionCostMode` / `planPlatformLabel`)
   helpers extracted from `packages/wolfeden/index.html`.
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
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _write_jsonl(path: pathlib.Path, events: list[dict]) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events)
    path.write_text(body, encoding="utf-8", newline="\n")
    return path


def _extract_script_blocks(html: str) -> list[str]:
    return re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Fixed clock for deterministic burn-date projections: 2026-12-19T12:00:00Z.
_NOW_DT = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc)
_NOW_EPOCH = _NOW_DT.timestamp()

# The eleven cloud_* keys `_attach_plan_quota_stats` owns for plan sessions.
_CLOUD_STAT_KEYS = (
    "cloud_total_weekly_pct",
    "cloud_other_weekly_pct",
    "cloud_remaining_pct",
    "cloud_burn_rate_pct_per_day",
    "cloud_est_burn_100_at",
    "cloud_est_burn_100_status",
    "cloud_resets_at",
    "cloud_hits_before_reset",
    "cloud_usage_source",
    "cloud_usage_source_label",
    "cloud_usage_is_live",
)


class _HermeticCloudMeterMixin:
    """Strictly isolate all WolfeDen state inside a TemporaryDirectory."""

    def _setup_hermetic_server(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.repo_dir = self.root / "repo_bench"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "sara", "name": "Sara", "gender": "she/her", "traits": [], "model": "claude-opus"},
            ]
        })
        _write_json(self.profiles_path, {
            "profiles": [
                {"id": "claude", "name": "Claude Pack", "slots": {}},
                {"id": "neon", "name": "Neon Pack", "slots": {}},
            ]
        })

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(
            mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "wolfeden-tasks.json")
        )
        if hasattr(_server, "_scheduler") and hasattr(_server._scheduler, "default_schedules_path"):
            sched_path = self.root / "wolfeden-schedules.json"
            self._stack.enter_context(
                mock.patch.object(_server._scheduler, "default_schedules_path", lambda: sched_path)
            )
        if hasattr(_server, "_fetch_claude_code_quota"):
            self._stack.enter_context(
                mock.patch.object(
                    _server, "_fetch_claude_code_quota", lambda *a, **kw: {"available": False, "source": "test_stub"}
                )
            )
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        if hasattr(_council, "COUNCILS_PATH"):
            self._stack.enter_context(
                mock.patch.object(_council, "COUNCILS_PATH", self.root / "wolfeden-councils.json")
            )
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
            )
        if hasattr(_server, "_fetch_repo_prs_sync"):
            self._stack.enter_context(
                mock.patch.object(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
            )
        # CCR ground truth: this machine may run claude-code-router with a real
        # usage.sqlite; force the hermetic packrun path instead of reading it.
        if hasattr(_server, "_query_ccr_usage"):
            self._stack.enter_context(
                mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None)
            )
        if hasattr(_server, "_query_ccr_daily_usage"):
            self._stack.enter_context(
                mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None)
            )
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
            "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
            "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
        }))

        self._clear_caches()

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _clear_caches(self) -> None:
        _server._harness_usage_cache.clear()
        _server._scan_cache.clear()
        _server._CRON_SCHEDULER = None
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._invalidate_spend_guard_cache()
        _bridge.reset_cooldown_cache()

    def _teardown_hermetic_server(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            self._clear_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _seed_run(
        self,
        run_id: str,
        *,
        label: str,
        role: str = "pup",
        model: str = "deepseek",
        resolved_model: str = "OpenRouter/deepseek/deepseek-v4.1-flash",
        status: str = "done",
        duration_s=None,
        usage: dict | None = None,
        events: list[dict] | None = None,
        extra_meta: dict | None = None,
        started_at: str | None = None,
        updated_at: str | None = None,
    ) -> str:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        if started_at is None:
            started_at = _iso_utc(now_utc - datetime.timedelta(minutes=1))
        if updated_at is None:
            updated_at = _iso_utc(now_utc)
        meta: dict = {
            "run_id": run_id,
            "label": label,
            "role": role,
            "model": model,
            "resolved_model": resolved_model,
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": f"33333333-3333-4333-8333-{abs(hash(run_id)) % 10**12:012d}",
            "started_at": started_at,
            "updated_at": updated_at,
            "duration_s": duration_s,
            "usage": usage,
        }
        if extra_meta:
            meta.update(extra_meta)
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        _write_jsonl(self.runs_dir / f"{run_id}.events.jsonl", events or [])
        return f"harness:{run_id}"

    def _http_get_json(self, path: str) -> dict:
        with urllib.request.urlopen(self.base_url + path, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. Backend unit & HTTP API integration tests
# ---------------------------------------------------------------------------


class TestCloudUsageBackend(_HermeticCloudMeterMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_hermetic_server()

    def tearDown(self) -> None:
        self._teardown_hermetic_server()

    # -- _compute_platform_cloud_usage ------------------------------------

    def test_live_oauth_with_24h_pace_preferred_over_7d_average(self) -> None:
        quota = {
            "live_available": True,
            "source": "claude_oauth",
            "seven_day_pct": 48.0,
            "seven_day_resets_at": "2026-12-23T12:00:00Z",
        }
        usage_7d = {"summary": {"claude_api_equiv_usd": 96.0}, "by_model": []}
        usage_24h = {"summary": {"claude_api_equiv_usd": 40.0}, "by_model": []}
        out = _server._compute_platform_cloud_usage(
            usage_24h=usage_24h, usage_7d=usage_7d, quota=quota, cfg={}, now_epoch=_NOW_EPOCH
        )
        cu = out["claude"]
        # $96 spent at 48% calibrates the weekly cap to $200.
        self.assertEqual(cu["weekly_limit_usd"], 200.0)
        self.assertTrue(cu["weekly_limit_calibrated"])
        self.assertEqual(cu["total_weekly_pct"], 48.0)
        self.assertIs(cu["is_live"], True)
        self.assertEqual(cu["source"], "claude_oauth")
        self.assertEqual(cu["source_label"], "live OAuth")
        # $40 in 24h against a $200 cap = 20%/day, preferred over the 7d average.
        self.assertEqual(cu["burn_rate_pct_per_day"], 20.0)
        self.assertEqual(cu["burn_rate_source"], "24h")
        self.assertEqual(cu["est_burn_100_status"], "projected")
        self.assertEqual(cu["days_to_100"], 2.6)
        expected_at = _server._iso(_NOW_DT + datetime.timedelta(days=2.6))
        self.assertEqual(cu["est_burn_100_at"], expected_at)
        # Projected hit (2026-12-22T02:24Z) is before the 2026-12-23T12:00Z reset.
        self.assertIs(cu["hits_before_reset"], True)
        self.assertEqual(cu["weekly_usd"], 96.0)
        self.assertEqual(cu["daily_usd"], 40.0)

    def test_seven_day_average_fallback_when_24h_pace_zero(self) -> None:
        resets = _server._iso(_NOW_DT + datetime.timedelta(days=3))
        quota = {
            "live_available": True,
            "source": "claude_oauth",
            "seven_day_pct": 28.0,
            "seven_day_resets_at": resets,
        }
        usage_7d = {"summary": {"claude_api_equiv_usd": 56.0}, "by_model": []}
        usage_24h = {"summary": {"claude_api_equiv_usd": 0.0}, "by_model": []}
        out = _server._compute_platform_cloud_usage(
            usage_24h=usage_24h, usage_7d=usage_7d, quota=quota, cfg={}, now_epoch=_NOW_EPOCH
        )
        cu = out["claude"]
        self.assertEqual(cu["total_weekly_pct"], 28.0)
        # No 24h spend: fall back to the 7d average, 28% / 7 days = 4%/day.
        self.assertEqual(cu["burn_rate_source"], "7d")
        self.assertEqual(cu["burn_rate_pct_per_day"], 4.0)
        self.assertEqual(cu["days_to_100"], 18.0)
        self.assertEqual(cu["est_burn_100_status"], "projected")
        # Projected hit is ~18 days out, after the reset 3 days away.
        self.assertIs(cu["hits_before_reset"], False)

    def test_genuine_zero_usage_is_idle(self) -> None:
        out = _server._compute_platform_cloud_usage(
            usage_24h={"summary": {"claude_api_equiv_usd": 0.0}, "by_model": []},
            usage_7d={"summary": {"claude_api_equiv_usd": 0.0}, "by_model": []},
            quota=None,
            cfg={},
            now_epoch=_NOW_EPOCH,
        )
        for plat in ("claude", "antigravity", "codex"):
            cu = out[plat]
            self.assertEqual(cu["total_weekly_pct"], 0.0, plat)
            self.assertEqual(cu["burn_rate_pct_per_day"], 0.0, plat)
            self.assertEqual(cu["burn_rate_source"], "none", plat)
            self.assertEqual(cu["est_burn_100_status"], "idle", plat)
            self.assertIsNone(cu["est_burn_100_at"], plat)
            self.assertIsNone(cu["days_to_100"], plat)
            self.assertIsNone(cu["hits_before_reset"], plat)

    def test_already_at_or_over_100_is_reached(self) -> None:
        resets = _server._iso(_NOW_DT + datetime.timedelta(days=5))
        quota = {
            "live_available": True,
            "source": "claude_oauth",
            "seven_day_pct": 104.5,
            "seven_day_resets_at": resets,
        }
        out = _server._compute_platform_cloud_usage(
            usage_24h={"summary": {"claude_api_equiv_usd": 0.0}, "by_model": []},
            usage_7d={"summary": {"claude_api_equiv_usd": 0.0}, "by_model": []},
            quota=quota,
            cfg={},
            now_epoch=_NOW_EPOCH,
        )
        cu = out["claude"]
        self.assertEqual(cu["total_weekly_pct"], 104.5)
        self.assertEqual(cu["est_burn_100_status"], "reached")
        self.assertEqual(cu["est_burn_100_at"], _server._iso(_NOW_DT))
        self.assertEqual(cu["days_to_100"], 0.0)
        # Reached now, reset 5 days out: the cap was already hit before reset.
        self.assertIs(cu["hits_before_reset"], True)

    def test_multi_platform_with_extra_session_filtering(self) -> None:
        usage_7d = {
            "summary": {"claude_api_equiv_usd": 50.0},
            "by_model": [
                {"family": "antigravity", "model": "antigravity-pro", "est_cost_usd": 10.0, "is_local": False},
                {"family": "codex", "model": "gpt-5-codex", "est_cost_usd": 8.0, "is_local": False},
            ],
        }
        usage_24h = {
            "summary": {"claude_api_equiv_usd": 10.0},
            "by_model": [
                {"family": "antigravity", "model": "antigravity-pro", "est_cost_usd": 4.0, "is_local": False},
            ],
        }
        cfg = {"antigravity_weekly_limit_usd": 120.0, "codex_weekly_limit_usd": 75.0}
        recent = _server._iso(_NOW_DT - datetime.timedelta(hours=1))
        extra_sessions = [
            # Counted: native Antigravity plan session, updated 2h ago.
            {
                "billing_source": "plan",
                "model": "antigravity-pro",
                "stats": {"est_cost_usd": 30.0, "total_tokens": 5000},
                "updated_at": _server._iso(_NOW_DT - datetime.timedelta(hours=2)),
            },
            # Counted: Codex plan session, updated 26h ago (7d window only).
            {
                "billing_source": "plan",
                "provider_id": "codex",
                "model": "gpt-5-codex",
                "stats": {"est_cost_usd": 15.0},
                "updated_at": _server._iso(_NOW_DT - datetime.timedelta(hours=26)),
            },
            # MUST be excluded: OpenRouter API spend, absurdly large.
            {
                "billing_source": "openrouter_api",
                "model": "deepseek-v4.1",
                "stats": {"est_cost_usd": 999.0},
                "updated_at": recent,
            },
            # MUST be excluded: direct Claude API credits.
            {
                "billing_source": "claude_api",
                "source": "claude",
                "model": "claude-opus-4-5",
                "stats": {"est_cost_usd": 888.0},
                "updated_at": recent,
            },
            # MUST be excluded: local Basalt ($0/token).
            {
                "billing_source": "local",
                "model": "local-basalt",
                "stats": {"est_cost_usd": 777.0, "is_local": True},
                "updated_at": recent,
            },
        ]
        out = _server._compute_platform_cloud_usage(
            usage_24h=usage_24h,
            usage_7d=usage_7d,
            quota=None,
            cfg=cfg,
            now_epoch=_NOW_EPOCH,
            extra_sessions=extra_sessions,
        )
        self.assertEqual(set(out.keys()), {"claude", "antigravity", "codex"})

        # Claude: report $50/7d and $10/24h against the default $200 cap; the
        # excluded claude_api ($888) and openrouter ($999) sessions must not inflate it.
        cu = out["claude"]
        self.assertEqual(cu["weekly_usd"], 50.0)
        self.assertEqual(cu["daily_usd"], 10.0)
        self.assertEqual(cu["total_weekly_pct"], 25.0)
        self.assertEqual(cu["burn_rate_pct_per_day"], 5.0)
        self.assertEqual(cu["burn_rate_source"], "24h")

        # Antigravity: session $30 beats the report's $10; cfg cap $120 -> 25%.
        agy = out["antigravity"]
        self.assertEqual(agy["weekly_limit_usd"], 120.0)
        self.assertEqual(agy["weekly_usd"], 30.0)
        self.assertEqual(agy["total_weekly_pct"], 25.0)
        self.assertEqual(agy["burn_rate_pct_per_day"], 25.0)
        self.assertEqual(agy["burn_rate_source"], "24h")
        self.assertEqual(agy["days_to_100"], 3.0)

        # Codex: session $15 beats the report's $8; cfg cap $75 -> 20%; the session
        # is 26h old so the 24h pace falls back to the 7d average.
        codex = out["codex"]
        self.assertEqual(codex["weekly_limit_usd"], 75.0)
        self.assertEqual(codex["weekly_usd"], 15.0)
        self.assertEqual(codex["daily_usd"], 0.0)
        self.assertEqual(codex["total_weekly_pct"], 20.0)
        self.assertEqual(codex["burn_rate_source"], "7d")
        self.assertAlmostEqual(codex["burn_rate_pct_per_day"], 2.86, delta=0.001)

    # -- _attach_plan_quota_stats: 3-segment clamping & skew ----------------

    def _plan_session(self, est_usd: float) -> dict:
        return {
            "billing_source": "plan",
            "model": "claude-opus-4-5",
            "stats": {"est_cost_usd": est_usd, "total_tokens": 1000},
        }

    def test_segment_split_normal_total_above_chat(self) -> None:
        # This chat: $8.40 of a $200 cap = 4.2%. Platform total: 48.0%.
        sg = {"cloud_usage": {"claude": {
            "total_weekly_pct": 48.0,
            "burn_rate_pct_per_day": 5.0,
            "est_burn_100_status": "projected",
            "est_burn_100_at": "2026-12-22T00:00:00.000Z",
            "resets_at": "2026-12-23T12:00:00Z",
            "hits_before_reset": True,
            "source": "claude_oauth",
            "source_label": "live OAuth",
            "is_live": True,
        }}}
        sess = self._plan_session(8.4)
        _server._attach_plan_quota_stats(sess, sg=sg, cfg={})
        st = sess["stats"]
        self.assertEqual(st["cost_mode"], "plan")
        self.assertEqual(st["plan_platform"], "claude")
        self.assertEqual(st["weekly_limit_pct"], 4.2)
        self.assertEqual(st["cloud_total_weekly_pct"], 48.0)
        self.assertEqual(st["cloud_other_weekly_pct"], 43.8)
        self.assertEqual(st["cloud_remaining_pct"], 52.0)
        self.assertEqual(
            st["cloud_other_weekly_pct"] + st["weekly_limit_pct"] + st["cloud_remaining_pct"],
            100.0,
        )
        self.assertEqual(st["cloud_est_burn_100_status"], "projected")
        self.assertEqual(st["cloud_burn_rate_pct_per_day"], 5.0)
        self.assertTrue(st["cloud_usage_is_live"])
        self.assertEqual(st["cloud_usage_source"], "claude_oauth")

    def test_segment_split_skew_when_chat_exceeds_platform_total(self) -> None:
        # This chat: $36 of $200 = 18%, but the platform total says only 12%:
        # the total must clamp up to the chat share, leaving 0% for other chats.
        sg = {"cloud_usage": {"claude": {"total_weekly_pct": 12.0}}}
        sess = self._plan_session(36.0)
        _server._attach_plan_quota_stats(sess, sg=sg, cfg={})
        st = sess["stats"]
        self.assertEqual(st["cloud_total_weekly_pct"], 18.0)
        self.assertEqual(st["cloud_other_weekly_pct"], 0.0)
        self.assertEqual(st["cloud_remaining_pct"], 82.0)
        self.assertEqual(
            st["cloud_other_weekly_pct"] + st["weekly_limit_pct"] + st["cloud_remaining_pct"],
            100.0,
        )

    def test_segment_split_over_100_total_is_reached_and_clamped(self) -> None:
        # This chat: $40 of $200 = 20%; platform total 115% clamps to 100%.
        sg = {"cloud_usage": {"claude": {"total_weekly_pct": 115.0}}}
        sess = self._plan_session(40.0)
        _server._attach_plan_quota_stats(sess, sg=sg, cfg={})
        st = sess["stats"]
        self.assertEqual(st["cloud_total_weekly_pct"], 100.0)
        self.assertEqual(st["cloud_other_weekly_pct"], 80.0)
        self.assertEqual(st["cloud_remaining_pct"], 0.0)
        self.assertEqual(st["cloud_est_burn_100_status"], "reached")
        self.assertEqual(
            st["cloud_other_weekly_pct"] + st["weekly_limit_pct"] + st["cloud_remaining_pct"],
            100.0,
        )

    def test_local_and_api_sessions_have_no_cloud_keys(self) -> None:
        stale = {
            "cloud_total_weekly_pct": 99.0,
            "cloud_other_weekly_pct": 1.0,
            "cloud_remaining_pct": 0.5,
            "cloud_burn_rate_pct_per_day": 9.0,
            "cloud_est_burn_100_at": "2026-12-20T00:00:00.000Z",
            "cloud_est_burn_100_status": "projected",
            "cloud_resets_at": "2026-12-23T12:00:00Z",
            "cloud_hits_before_reset": True,
            "cloud_usage_source": "claude_oauth",
            "cloud_usage_source_label": "live OAuth",
            "cloud_usage_is_live": True,
        }
        sg = {"cloud_usage": {"claude": {"total_weekly_pct": 48.0}}}

        local_sess = {
            "billing_source": "local",
            "model": "local-basalt",
            "stats": {"est_cost_usd": 0.0, "is_local": True, **stale},
        }
        _server._attach_plan_quota_stats(local_sess, sg=sg, cfg={})
        st = local_sess["stats"]
        self.assertEqual(st["cost_mode"], "local")
        self.assertIsNone(st["weekly_limit_pct"])
        for key in _CLOUD_STAT_KEYS:
            self.assertNotIn(key, st, f"local session kept stale {key}")

        api_sess = {
            "billing_source": "openrouter_api",
            "model": "deepseek",
            "stats": {"est_cost_usd": 1.5, **stale},
        }
        _server._attach_plan_quota_stats(api_sess, sg=sg, cfg={})
        st2 = api_sess["stats"]
        self.assertEqual(st2["cost_mode"], "api")
        self.assertIsNone(st2["weekly_limit_pct"])
        for key in _CLOUD_STAT_KEYS:
            self.assertNotIn(key, st2, f"api session kept stale {key}")

    # -- Live hermetic HTTP endpoints ---------------------------------------

    def test_http_config_and_sessions_attach_cloud_fields_only_to_plan_runs(self) -> None:
        agy_id = self._seed_run(
            "run-cloud-agy",
            label="Cloud Antigravity Plan",
            model="antigravity-pro",
            resolved_model=None,
            status="done",
            usage={"usage": {"input_tokens": 3000, "output_tokens": 2000}},
            extra_meta={"transport": "agy_cli"},
        )
        local_id = self._seed_run(
            "run-cloud-local",
            label="Local Basalt Run",
            model="local-basalt",
            resolved_model="basalt/qwen4-35b-a3b",
            status="done",
            usage={"usage": {"input_tokens": 4000, "output_tokens": 2400}},
        )
        api_id = self._seed_run(
            "run-cloud-api",
            label="DeepSeek API Run",
            model="deepseek",
            resolved_model="OpenRouter/deepseek/deepseek-v4.1-flash",
            status="done",
            usage={"usage": {"input_tokens": 5000, "output_tokens": 3000}},
        )

        # /api/config carries the per-platform cloud usage map for all 3 platforms.
        cfg_resp = self._http_get_json("/api/config")
        cloud_usage = (cfg_resp.get("spend_guard") or {}).get("cloud_usage")
        self.assertIsInstance(cloud_usage, dict)
        self.assertEqual(set(cloud_usage.keys()), {"claude", "antigravity", "codex"})
        for plat in ("claude", "antigravity", "codex"):
            self.assertIn("total_weekly_pct", cloud_usage[plat])
            self.assertIn("est_burn_100_status", cloud_usage[plat])
            self.assertIn("burn_rate_pct_per_day", cloud_usage[plat])

        # /api/sessions: cloud_* only on the plan run; local/api untouched.
        listing = self._http_get_json("/api/sessions")
        by_id = {s["id"]: s for s in listing.get("sessions", [])}
        self.assertIn(agy_id, by_id)
        self.assertIn(local_id, by_id)
        self.assertIn(api_id, by_id)

        agy_stats = by_id[agy_id]["stats"]
        self.assertEqual(agy_stats["cost_mode"], "plan")
        self.assertEqual(agy_stats["plan_platform"], "antigravity")
        self.assertIsNotNone(agy_stats["weekly_limit_pct"])
        for key in _CLOUD_STAT_KEYS:
            self.assertIn(key, agy_stats, f"plan run missing {key}")
        self.assertIsInstance(agy_stats["cloud_total_weekly_pct"], float)
        segment_sum = (
            agy_stats["cloud_other_weekly_pct"]
            + agy_stats["weekly_limit_pct"]
            + agy_stats["cloud_remaining_pct"]
        )
        self.assertAlmostEqual(segment_sum, 100.0, delta=0.05)

        for sid, expected_mode in ((local_id, "local"), (api_id, "api")):
            st = by_id[sid]["stats"]
            self.assertEqual(st["cost_mode"], expected_mode)
            self.assertIsNone(st["weekly_limit_pct"])
            for key in _CLOUD_STAT_KEYS:
                self.assertNotIn(key, st, f"{expected_mode} run kept {key}")

        # Detail endpoint agrees with the listing.
        detail_agy = self._http_get_json("/api/sessions/" + urllib.parse.quote(agy_id, safe=""))
        dst = detail_agy["meta"]["stats"]
        self.assertEqual(dst["cost_mode"], "plan")
        for key in _CLOUD_STAT_KEYS:
            self.assertIn(key, dst, f"plan detail missing {key}")

        for sid, expected_mode in ((local_id, "local"), (api_id, "api")):
            detail = self._http_get_json("/api/sessions/" + urllib.parse.quote(sid, safe=""))
            dst = detail["meta"]["stats"]
            self.assertEqual(dst["cost_mode"], expected_mode)
            for key in _CLOUD_STAT_KEYS:
                self.assertNotIn(key, dst, f"{expected_mode} detail kept {key}")


# ---------------------------------------------------------------------------
# 2. Static hygiene & Node-executed JS unit tests
# ---------------------------------------------------------------------------


class TestCloudMeterFrontendStaticAndJSUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.server_bytes = SERVER_PY.read_bytes()
        cls.index_text = cls.index_bytes.decode("utf-8")
        cls.script_blocks = _extract_script_blocks(cls.index_text)
        cls.inline_js = "\n;\n".join(cls.script_blocks)

    def test_file_hygiene_and_node_syntax(self) -> None:
        this_test = pathlib.Path(__file__)
        for path, raw in [
            (INDEX_HTML, self.index_bytes),
            (SERVER_PY, self.server_bytes),
            (this_test, this_test.read_bytes()),
        ]:
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        blocks = [b for b in self.script_blocks if b.strip()]
        self.assertTrue(blocks, "no non-empty <script> blocks found in index.html")
        with tempfile.TemporaryDirectory() as tmpdir:
            for i, block in enumerate(blocks):
                js_file = pathlib.Path(tmpdir) / f"cloud_meter_block_{i}.js"
                js_file.write_text(block, encoding="utf-8", newline="\n")
                res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 0, f"node --check failed on script block {i}:\n{res.stderr}")

    def test_static_css_and_markup_selectors(self) -> None:
        text = self.index_text
        selectors = (
            ".cloud-meter-chip",
            ".cloud-meter-bar",
            ".cloud-seg-other",
            ".cloud-seg-current",
            ".cloud-seg-current.has-sep",
            ".cloud-seg-remaining",
            ".cloud-meter-label",
            ".plat-claude",
            ".plat-antigravity",
            ".plat-codex",
            ".is-warn",
            ".is-danger",
            ".cloud-meter-chip.is-estimated",
        )
        for sel in selectors:
            self.assertIn(sel, text, f"missing CSS selector: {sel}")
        # Settings -> Usage / Limits exposes the estimated weekly caps for the
        # non-live cloud platforms alongside the Claude fallback caps.
        self.assertIn('id="antigravityWeeklyLimitInput"', text)
        self.assertIn('id="codexWeeklyLimitInput"', text)
        # Light theme overrides the meter tokens on the chip itself.
        self.assertIn(':root[data-theme="light"] .cloud-meter-chip', text)
        # Mobile @media rules shrink/drop parts of the #hdrCost cloud meter chip.
        self.assertIn("#hdrCost.cloud-meter-chip", text)
        media_chunks = text.split("@media")
        self.assertGreater(len(media_chunks), 1, "index.html has no @media blocks")
        self.assertTrue(
            any("hdrCost.cloud-meter-chip" in chunk for chunk in media_chunks[1:]),
            "no @media block contains a #hdrCost.cloud-meter-chip rule",
        )
        # The chip element renderHeaderCloudMeter paints into must exist.
        self.assertIn('id="hdrCost"', text)

    def _cloud_helper_source(self) -> str:
        """Real sessionCostMode + planPlatformLabel + cloud-meter helpers from index.html."""
        js = self.inline_js
        sm_start = js.index("function sessionCostMode(")
        sm_end = js.index("function fmtTokens(", sm_start)
        cloud_start = js.index("function fmtCloudPct(")
        cloud_end = js.index("window._wolfedenCloudMeterHelpers", cloud_start)
        self.assertLess(sm_end, cloud_start)
        return js[sm_start:sm_end] + js[cloud_start:cloud_end]

    def _run_node_script(self, helper_src: str, assertions: str) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        test_script = helper_src + "\n" + assertions
        with tempfile.TemporaryDirectory() as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_cloud_meter_units.js"
            runner.write_text(test_script, encoding="utf-8", newline="\n")
            env = dict(os.environ)
            # Pin the timezone so same-day / weekday burn labels are deterministic.
            env["TZ"] = "UTC"
            res = subprocess.run([node, str(runner)], capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(res.returncode, 0, f"JS unit test failed:\n{res.stdout}\n{res.stderr}")
            self.assertIn("CLOUD_JS_UNITS_OK", res.stdout)
            return res.stdout

    def test_js_fmt_cloud_pct_units(self) -> None:
        helper_src = self._cloud_helper_source()
        assertions = r"""
const assert = require("assert");

// fmtCloudPct: 0 -> "0%", sub-0.05 -> "<0.1%", <10 one decimal, >=10 rounded,
// sampled values carry a "~" prefix.
assert.strictEqual(fmtCloudPct(0), "0%");
assert.strictEqual(fmtCloudPct(0.02), "<0.1%");
assert.strictEqual(fmtCloudPct(4.2), "4.2%");
assert.strictEqual(fmtCloudPct(48.3), "48%");
assert.strictEqual(fmtCloudPct(4.2, true), "~4.2%");
assert.strictEqual(fmtCloudPct(48.3, true), "~48%");

console.log("CLOUD_JS_UNITS_OK");
"""
        self._run_node_script(helper_src, assertions)

    def test_js_fmt_cloud_burn_short_units(self) -> None:
        helper_src = self._cloud_helper_source()
        assertions = r"""
const assert = require("assert");
const nowMs = Date.parse("2026-12-19T12:00:00Z");

// Reached / idle short labels.
assert.strictEqual(fmtCloudBurnShort("reached", "2026-12-19T18:00:00Z", nowMs), "100% reached");
assert.strictEqual(fmtCloudBurnShort("idle", null, nowMs), "low burn");
assert.strictEqual(fmtCloudBurnShort("projected", null, nowMs), "low burn");

// Same-day projection: "100% ~Today <h><a|p>" (TZ pinned to UTC by the runner).
const sameDay = fmtCloudBurnShort("projected", "2026-12-19T18:00:00Z", nowMs);
assert.strictEqual(sameDay, "100% ~Today 6p");
const sameDayAm = fmtCloudBurnShort("projected", "2026-12-19T09:00:00Z", nowMs);
assert.strictEqual(sameDayAm, "100% ~Today 9a");

// Future-day projection within 6 months: "100% ~<Wday> <Mon> <Day>" (2026-12-22 is a Tuesday).
const futureDay = fmtCloudBurnShort("projected", "2026-12-22T12:00:00Z", nowMs);
assert.ok(/^100% ~\w{3} \w{3} \d{1,2}$/.test(futureDay), "future-day shape: " + futureDay);
assert.strictEqual(futureDay, "100% ~Tue Dec 22");

// Beyond ~6 months collapses to ">6mo".
const far = fmtCloudBurnShort("projected", "2027-07-07T12:00:00Z", nowMs);
assert.strictEqual(far, "100% >6mo");

console.log("CLOUD_JS_UNITS_OK");
"""
        self._run_node_script(helper_src, assertions)

    def test_js_compute_cloud_meter_model_units(self) -> None:
        helper_src = self._cloud_helper_source()
        assertions = r"""
const assert = require("assert");
const nowMs = Date.parse("2026-12-19T12:00:00Z");

// 1. Normal plan chat: total 48%, this chat 4.2%.
const normalMeta = {
  stats: {
    cost_mode: "plan",
    plan_platform: "claude",
    weekly_limit_pct: 4.2,
    cloud_total_weekly_pct: 48.0,
    cloud_burn_rate_pct_per_day: 5.0,
    cloud_est_burn_100_status: "projected",
    cloud_est_burn_100_at: "2026-12-21T18:00:00Z",
    cloud_resets_at: "2026-12-23T12:00:00Z",
    cloud_hits_before_reset: true,
    cloud_usage_source_label: "live OAuth",
    cloud_usage_is_live: true,
  },
};
const m = computeCloudMeterModel(normalMeta, null, nowMs);
assert.ok(m, "plan session must produce a meter model");
assert.strictEqual(m.otherPct + m.currentPct + m.remainingPct, 100);
assert.strictEqual(m.hasSeparator, true);
assert.strictEqual(m.severity, "ok");
assert.strictEqual(m.totalLabel, "48% cloud");
assert.ok(!m.totalLabel.includes("est."), "live OAuth meter must not carry est.: " + m.totalLabel);
assert.strictEqual(m.chatLabel, "4.2% chat");
assert.ok(m.title.includes("Claude weekly"));
assert.ok(m.title.includes("live OAuth"));
assert.ok(
  m.title.includes("Total 48.0% = Other chats 43.8% + This chat 4.2% · Remaining 52.0%"),
  "tooltip segment line: " + m.title
);
assert.ok(m.title.includes("%/day"), "tooltip burn pace: " + m.title);
assert.ok(m.title.includes("before reset"), "tooltip reset hint: " + m.title);
assert.strictEqual(m.burnRate, 5.0);
assert.strictEqual(m.isLive, true);

// 2. Skew: chat share (15%) above the platform total (10%) -> no separator,
//    total clamps up to the chat share.
const skewMeta = {
  stats: { cost_mode: "plan", plan_platform: "claude", weekly_limit_pct: 15, cloud_total_weekly_pct: 10 },
};
const s = computeCloudMeterModel(skewMeta, null, nowMs);
assert.ok(s);
assert.strictEqual(s.otherPct, 0);
assert.strictEqual(s.hasSeparator, false);
assert.strictEqual(s.totalPct, 15);
assert.strictEqual(s.remainingPct, 85);

// 3. Severity thresholds: >=80 warn, >=95 danger; >=100 forces "reached".
const mk = (total, current) => ({
  stats: { cost_mode: "plan", weekly_limit_pct: current, cloud_total_weekly_pct: total },
});
assert.strictEqual(computeCloudMeterModel(mk(82, 10), null, nowMs).severity, "warn");
assert.strictEqual(computeCloudMeterModel(mk(96, 10), null, nowMs).severity, "danger");
const full = computeCloudMeterModel(mk(115, 20), null, nowMs);
assert.strictEqual(full.severity, "danger");
assert.strictEqual(full.estStatus, "reached");
assert.strictEqual(full.totalPct, 100);

// 4. Multi-platform labels come from the real planPlatformLabel.
const agy = computeCloudMeterModel(
  { stats: { cost_mode: "plan", plan_platform: "antigravity", weekly_limit_pct: 5, cloud_total_weekly_pct: 30 } },
  null, nowMs
);
assert.strictEqual(agy.platLabel, "Antigravity");
assert.ok(agy.title.startsWith("Antigravity weekly"), agy.title);
// Estimated platforms (no live OAuth signal) carry the "est." cue in the label.
assert.strictEqual(agy.isLive, false);
assert.strictEqual(agy.totalLabel, "30% est. cloud");
const codex = computeCloudMeterModel(
  { stats: { cost_mode: "plan", plan_platform: "codex", weekly_limit_pct: 5, cloud_total_weekly_pct: 30 } },
  null, nowMs
);
assert.strictEqual(codex.platLabel, "Codex");
assert.ok(codex.title.startsWith("Codex weekly"), codex.title);
assert.strictEqual(codex.isLive, false);
assert.strictEqual(codex.totalLabel, "30% est. cloud");

// 5. Falls back to spendGuard.cloud_usage[plat] when stats carry no cloud_* keys.
const sg = {
  cloud_usage: {
    claude: {
      total_weekly_pct: 60,
      burn_rate_pct_per_day: 6,
      est_burn_100_status: "projected",
      est_burn_100_at: "2026-12-24T00:00:00Z",
      source_label: "est. $200/wk cap",
      is_live: false,
      resets_at: null,
      hits_before_reset: null,
    },
  },
};
const fb = computeCloudMeterModel(
  { stats: { cost_mode: "plan", plan_platform: "claude", weekly_limit_pct: 10 } },
  sg, nowMs
);
assert.ok(fb);
assert.strictEqual(fb.totalPct, 60);
assert.strictEqual(fb.otherPct, 50);
assert.strictEqual(fb.sourceLabel, "est. $200/wk cap");
assert.strictEqual(fb.burnRate, 6);
assert.strictEqual(fb.estStatus, "projected");
// Offline fallback Claude (spendGuard is_live: false) also carries the "est." cue.
assert.strictEqual(fb.isLive, false);
assert.strictEqual(fb.totalLabel, "60% est. cloud");

// 6. Local and API sessions produce no meter model.
assert.strictEqual(computeCloudMeterModel({ stats: { cost_mode: "local" } }, null, nowMs), null);
assert.strictEqual(computeCloudMeterModel({ stats: { cost_mode: "api" } }, null, nowMs), null);
assert.strictEqual(computeCloudMeterModel({ stats: {} }, null, nowMs), null);
assert.strictEqual(computeCloudMeterModel({ billing_source: "local", stats: {} }, null, nowMs), null);
assert.strictEqual(computeCloudMeterModel(null, null, nowMs), null);

console.log("CLOUD_JS_UNITS_OK");
"""
        self._run_node_script(helper_src, assertions)


if __name__ == "__main__":
    unittest.main()