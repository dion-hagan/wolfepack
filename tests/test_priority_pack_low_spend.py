#!/usr/bin/env python3
"""Hermetic tests for Priority-Pack-Aware Low-Spend Mode (Bead wp-7q0.1).

Covers every deliverable of the priority-pack chain work, fully sandboxed
(Standing Rule #7: `tests._isolation.install_test_sandbox()` runs before any
WolfeDen import; zero live `~/.claude/`, `~/.wolfepack/`, port-4100,
subprocess or network touches):

1. `TestPriorityPackSpendGuard` - unit tests for `_server._compute_spend_guard`:
   standby-pack exhaustion scoping, platform-scoped failover recommendation,
   full-chain auto-trigger of global Low-Spend, auto-clear of stale triggers,
   manual-toggle preservation, failover-disabled codex limit-reached, and
   spend-guard cache invalidation on active-profile switch.
2. `TestPriorityPackHTTPAndDemo` - hermetic `127.0.0.1:0` HTTP checks for
   `GET /api/spend-guard`, `GET /api/usage`, the `POST /api/config` low-spend
   toggle cycle (manual on -> clean off), and demo-mode chain fields.
3. `TestScopedSpendGuardHook` - `build_notice()` scenarios for
   `spend-guard-hook.py` (standby vs platform vs global scope, legacy scope,
   maintenance clause) plus a hermetic `main()` JSON-envelope check.
4. `TestDynamicSpendGuardFrontendUI` - `node --check` on every inline
   `<script>` block, pack-agnostic static DOM defaults in `index.html`, and
   Node-executed assertions on `window._wolfedenSpendGuardHelpers`
   (`buildSpendGuardCopy` / `buildSpendBannerModel`) for the four dynamic
   copy scenarios plus XSS escaping.
"""
from __future__ import annotations

import contextlib
import datetime
import html as _html_mod
import importlib.util
import io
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
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SPEND_GUARD_HOOK = WOLFEDEN_DIR / "spend-guard-hook.py"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import demo_data as _demo_data  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

_NOW_DT = datetime.datetime(2026, 12, 20, 3, 30, 0, tzinfo=datetime.timezone.utc)
_NOW_EPOCH = _NOW_DT.timestamp()


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path) -> dict:
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _reset_server_caches() -> None:
    _server._invalidate_spend_guard_cache()
    with _server._ANTIGRAVITY_QUOTA_LOCK:
        _server._ANTIGRAVITY_QUOTA_CACHE.update({"ts": 0.0, "data": None, "attempt_ts": 0.0, "backoff_until": 0.0})
    with _server._CODEX_QUOTA_LOCK:
        _server._CODEX_QUOTA_CACHE.update({"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0, "backoff_until": 0.0})
    with _server._CLAUDE_QUOTA_LOCK:
        _server._CLAUDE_QUOTA_CACHE.update({"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0})
    if hasattr(_server, "_invalidate_sessions_cache"):
        _server._invalidate_sessions_cache()


def _claude_quota(five_hour_pct: float, seven_day_pct: float, *, live: bool = True) -> dict:
    return {
        "provider": "claude",
        "source": "claude_oauth",
        "source_label": "Claude Code Live (OAuth)",
        "live_available": live,
        "is_stale": False,
        "five_hour_pct": five_hour_pct,
        "five_hour_resets_at": "2026-12-20T08:00:00Z",
        "seven_day_pct": seven_day_pct,
        "seven_day_resets_at": "2026-12-24T00:00:00Z",
        "updated_at": "2026-12-20T03:30:00Z",
    }


def _agy_quota(five_hour_pct: float, seven_day_pct: float, *, live: bool = True) -> dict:
    return {
        "provider": "antigravity",
        "source": "agy_cli",
        "source_label": "Antigravity Live (agy CLI)",
        "live_available": live,
        "is_stale": False,
        "five_hour_pct": five_hour_pct,
        "five_hour_resets_at": "2026-12-20T07:58:17Z",
        "seven_day_pct": seven_day_pct,
        "seven_day_resets_at": "2026-12-24T01:21:03Z",
        "groups": [],
        "plan_type": "",
        "error": None,
        "hint": "",
    }


def _codex_quota(
    five_hour_pct,
    seven_day_pct,
    *,
    limit_reached=False,
    allowed=True,
    live: bool = True,
) -> dict:
    return {
        "provider": "codex",
        "source": "codex_oauth",
        "source_label": "Codex Live (OAuth)",
        "live_available": live,
        "is_stale": False,
        "five_hour_pct": five_hour_pct,
        "five_hour_resets_at": "2026-12-20T08:00:00Z",
        "seven_day_pct": seven_day_pct,
        "seven_day_resets_at": "2026-12-25T00:00:00Z",
        "limit_reached": limit_reached,
        "allowed": allowed,
        "plan_type": "plus",
        "error": None,
        "hint": "",
    }


def _codex_unavailable() -> dict:
    return {
        "provider": "codex",
        "source": "unavailable",
        "source_label": "Codex Quota Unavailable",
        "live_available": False,
        "is_stale": True,
        "five_hour_pct": None,
        "seven_day_pct": None,
        "limit_reached": None,
        "allowed": None,
        "plan_type": "",
        "error": "not_authenticated",
        "hint": "Run `codex login`.",
    }


# Pack tuples: (profile_id, display name, alpha model, enabled). The alpha model
# decides the platform via providers.provider_for_model:
#   claude-opus -> claude | antigravity-pro -> antigravity
#   codex-gpt -> codex   | glm-pro -> openrouter (uncapped, always healthy)
_PACK_CLAUDE = ("claude", "Wolfe · Claude", "claude-opus", True)
_PACK_NEON = ("neon", "Neon · Antigravity", "antigravity-pro", True)
_PACK_CODEX = ("codex", "Codex · GPT", "codex-gpt", True)
_PACK_HYBRID = ("hybrid", "OpenRouter", "glm-pro", True)


def _profiles_state(active_id: str, packs, *, failover_enabled: bool = True) -> dict:
    """A complete profiles file: every builtin present, unwanted ones disabled.

    `providers._normalize_state` appends missing builtins with enabled=True, so
    each fixture writes all four packs explicitly and the chain order follows
    the file order of the enabled ones.
    """
    return {
        "active_profile_id": active_id,
        "failover_policy": {"enabled": bool(failover_enabled), "threshold_pct": 95},
        "profiles": [
            {"id": pid, "name": name, "slots": {"alpha": alpha}, "enabled": enabled}
            for (pid, name, alpha, enabled) in packs
        ],
    }


class TestPriorityPackSpendGuard(unittest.TestCase):
    """Unit tests for the priority-pack-aware spend-guard computation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.config_path = self.root / "wolfeden.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))
        # Zero live session discovery / CCR usage calls.
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None))
        if hasattr(_server, "_list_harness_sessions"):
            self._stack.enter_context(mock.patch.object(_server, "_list_harness_sessions", lambda *a, **kw: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
            )
        # Quota fetchers -> deterministic fixtures; no subprocess, no network.
        self.claude_q = mock.Mock(return_value=_claude_quota(12.0, 40.0))
        self.agy_q = mock.Mock(return_value=_agy_quota(1.3, 29.2))
        self.codex_q = mock.Mock(return_value=_codex_unavailable())
        self._stack.enter_context(mock.patch.object(_server, "_fetch_claude_code_quota", self.claude_q))
        self._stack.enter_context(mock.patch.object(_server, "_fetch_antigravity_quota", self.agy_q))
        self._stack.enter_context(mock.patch.object(_server, "_fetch_codex_quota", self.codex_q))
        # Never spawn a real failover takeover from tests.
        self.failover_mock = mock.Mock()
        self._stack.enter_context(mock.patch.object(_server, "_trigger_pack_failover", self.failover_mock))
        self._stack.enter_context(mock.patch.object(_server, "_FAILOVER_IN_FLIGHT", False))
        _reset_server_caches()

    def tearDown(self) -> None:
        try:
            self.failover_mock.assert_not_called()
        finally:
            _reset_server_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _compute(self, **kw):
        kw.setdefault("now_epoch", _NOW_EPOCH)
        return _server._compute_spend_guard(**kw)

    def _write_standby_chain(self, active_id: str = "neon", *, failover_enabled: bool = True) -> None:
        _write_json(self.profiles_path, _profiles_state(active_id, [
            _PACK_NEON, _PACK_CLAUDE, _PACK_HYBRID,
            ("codex", "Codex · GPT", "codex-gpt", False),
        ], failover_enabled=failover_enabled))

    def test_standby_pack_exhaustion_scopes_without_global_low_spend(self) -> None:
        # Chain order follows the file: neon (active) -> claude -> hybrid; codex off.
        self._write_standby_chain()
        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})
        self.claude_q.return_value = _claude_quota(100.0, 100.0)
        self.agy_q.return_value = _agy_quota(18.0, 24.0)

        sg = self._compute()

        self.assertFalse(sg["effective_low_spend"])
        self.assertFalse(sg["manual_low_spend"])
        self.assertFalse(sg["auto_triggered"])
        self.assertFalse(sg["auto_cleared"])
        self.assertFalse(sg["limit_reached"])
        self.assertFalse(sg["warning_95"])
        self.assertFalse(sg["chain_exhausted"])
        self.assertFalse(sg["primary_exhausted"])
        self.assertEqual(sg["low_spend_scope"], "standby_exhausted")
        self.assertEqual(sg["active_platform"], "antigravity")
        self.assertEqual(sg["active_pack"]["platform"], "antigravity")
        self.assertEqual([e["pack_id"] for e in sg["priority_chain"]], ["neon", "claude", "hybrid"])
        neon_entry, claude_entry, hybrid_entry = sg["priority_chain"]
        self.assertTrue(neon_entry["is_active"])
        self.assertTrue(neon_entry["healthy"])
        self.assertFalse(neon_entry["exhausted"])
        self.assertTrue(claude_entry["exhausted"])
        self.assertFalse(claude_entry["healthy"])
        self.assertTrue(claude_entry["warning_95"])
        self.assertFalse(hybrid_entry["has_quota_cap"])
        self.assertTrue(hybrid_entry["healthy"])
        self.assertEqual(sg["exhausted_platforms"], ["claude"])
        self.assertEqual([p["id"] for p in sg["healthy_failover_packs"]], ["hybrid"])
        self.assertIsNone(sg["recommended_failover_pack"])
        self.assertFalse(sg["failover_recommended"])

        # Persisted state records the scoped exhaustion, never a global lock.
        on_disk = _read_json(self.config_path)
        self.assertFalse(on_disk["low_spend_mode"])
        self.assertFalse(on_disk["low_spend_auto_triggered"])
        self.assertEqual(on_disk["low_spend_scope"], "standby_exhausted")
        self.assertEqual(on_disk["low_spend_exhausted_platforms"], ["claude"])
        self.assertEqual(on_disk["low_spend_active_platform"], "antigravity")

    def test_primary_exhaustion_recommends_failover_instead_of_global(self) -> None:
        _write_json(self.profiles_path, _profiles_state("neon", [
            _PACK_NEON, _PACK_CLAUDE,
            ("codex", "Codex · GPT", "codex-gpt", False),
            ("hybrid", "OpenRouter", "glm-pro", False),
        ]))
        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})
        self.agy_q.return_value = _agy_quota(100.0, 100.0)

        sg = self._compute()

        self.assertTrue(sg["primary_exhausted"])
        self.assertFalse(sg["chain_exhausted"])
        self.assertFalse(sg["effective_low_spend"])
        self.assertFalse(sg["auto_triggered"])
        self.assertEqual(sg["low_spend_scope"], "platform:antigravity")
        self.assertEqual(sg["exhausted_platforms"], ["antigravity"])
        self.assertTrue(sg["warning_95"])
        self.assertTrue(sg["failover_recommended"])
        rec = sg["recommended_failover_pack"]
        self.assertIsNotNone(rec)
        self.assertEqual(rec["platform"], "claude")
        self.assertEqual([p["id"] for p in sg["healthy_failover_packs"]], ["claude"])

        on_disk = _read_json(self.config_path)
        self.assertFalse(on_disk["low_spend_mode"])
        self.assertEqual(on_disk["low_spend_scope"], "platform:antigravity")
        self.assertEqual(on_disk["low_spend_exhausted_platforms"], ["antigravity"])

    def test_full_chain_exhaustion_auto_triggers_global_low_spend(self) -> None:
        _write_json(self.profiles_path, _profiles_state("neon", [
            _PACK_NEON, _PACK_CLAUDE,
            ("codex", "Codex · GPT", "codex-gpt", False),
            ("hybrid", "OpenRouter", "glm-pro", False),
        ]))
        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})
        self.agy_q.return_value = _agy_quota(100.0, 100.0)
        self.claude_q.return_value = _claude_quota(100.0, 100.0)

        sg = self._compute()

        self.assertTrue(sg["chain_exhausted"])
        self.assertTrue(sg["limit_reached"])
        self.assertTrue(sg["warning_95"])
        self.assertTrue(sg["effective_low_spend"])
        self.assertTrue(sg["manual_low_spend"])
        self.assertTrue(sg["auto_triggered"])
        self.assertFalse(sg["auto_cleared"])
        self.assertEqual(sg["low_spend_scope"], "global")
        self.assertEqual(sg["exhausted_platforms"], ["antigravity", "claude"])
        self.assertEqual(sg["healthy_failover_packs"], [])
        self.assertFalse(sg["failover_recommended"])

        on_disk = _read_json(self.config_path)
        self.assertTrue(on_disk["low_spend_mode"])
        self.assertTrue(on_disk["low_spend_auto_triggered"])
        self.assertEqual(on_disk["low_spend_scope"], "global")
        self.assertEqual(on_disk["low_spend_exhausted_platforms"], ["antigravity", "claude"])

    def test_stale_auto_trigger_clears_when_chain_recovers(self) -> None:
        self._write_standby_chain()
        _write_json(self.config_path, {
            "low_spend_mode": True,
            "low_spend_auto_triggered": True,
            "maintenance_mode": True,
        })
        self.agy_q.return_value = _agy_quota(1.3, 29.2)
        self.claude_q.return_value = _claude_quota(12.0, 40.0)

        sg = self._compute()

        self.assertTrue(sg["auto_cleared"])
        self.assertFalse(sg["effective_low_spend"])
        self.assertFalse(sg["manual_low_spend"])
        self.assertFalse(sg["auto_triggered"])
        self.assertFalse(sg["maintenance_mode"])
        self.assertEqual(sg["low_spend_scope"], "none")

        on_disk = _read_json(self.config_path)
        self.assertFalse(on_disk["low_spend_mode"])
        self.assertFalse(on_disk["low_spend_auto_triggered"])
        self.assertFalse(on_disk["maintenance_mode"])
        self.assertEqual(on_disk["low_spend_scope"], "none")

    def test_manual_low_spend_toggle_is_never_auto_cleared(self) -> None:
        self._write_standby_chain()
        _write_json(self.config_path, {"low_spend_mode": True, "low_spend_auto_triggered": False})
        self.agy_q.return_value = _agy_quota(5.0, 10.0)
        self.claude_q.return_value = _claude_quota(10.0, 10.0)

        sg = self._compute()

        self.assertTrue(sg["manual_low_spend"])
        self.assertFalse(sg["auto_triggered"])
        self.assertFalse(sg["auto_cleared"])
        self.assertTrue(sg["effective_low_spend"])
        self.assertEqual(sg["low_spend_scope"], "global")
        self.assertFalse(sg["limit_reached"])

        on_disk = _read_json(self.config_path)
        self.assertTrue(on_disk["low_spend_mode"])
        self.assertFalse(on_disk["low_spend_auto_triggered"])
        self.assertEqual(on_disk["low_spend_scope"], "global")

    def test_codex_limit_reached_with_failover_disabled_triggers_global(self) -> None:
        _write_json(self.profiles_path, _profiles_state("codex", [
            _PACK_CODEX, _PACK_CLAUDE,
            ("neon", "Neon · Antigravity", "antigravity-pro", False),
            ("hybrid", "OpenRouter", "glm-pro", False),
        ], failover_enabled=False))
        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})
        # Codex never hits 100% usage but the API reports the limit reached.
        self.codex_q.return_value = _codex_quota(96.0, 88.0, limit_reached=True, allowed=False)
        self.claude_q.return_value = _claude_quota(10.0, 10.0)

        sg = self._compute()

        self.assertTrue(sg["primary_exhausted"])
        self.assertTrue(sg["chain_exhausted"])
        self.assertTrue(sg["limit_reached"])
        self.assertTrue(sg["effective_low_spend"])
        self.assertTrue(sg["auto_triggered"])
        self.assertEqual(sg["low_spend_scope"], "global")
        self.assertEqual(sg["exhausted_platforms"], ["codex"])
        self.assertEqual(sg["priority_chain"][0]["pack_id"], "codex")
        self.assertFalse(sg["failover_recommended"])
        self.assertIsNone(sg["recommended_failover_pack"])

        on_disk = _read_json(self.config_path)
        self.assertTrue(on_disk["low_spend_mode"])
        self.assertEqual(on_disk["low_spend_scope"], "global")
        self.assertEqual(on_disk["low_spend_exhausted_platforms"], ["codex"])

    def test_spend_guard_cache_invalidates_on_active_profile_switch(self) -> None:
        packs = [
            _PACK_NEON, _PACK_CLAUDE,
            ("codex", "Codex · GPT", "codex-gpt", False),
            ("hybrid", "OpenRouter", "glm-pro", False),
        ]
        _write_json(self.profiles_path, _profiles_state("neon", packs))
        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})

        sg1 = self._compute()
        self.assertEqual(sg1["active_platform"], "antigravity")
        cached = _server._SPEND_GUARD_CACHE.get("data")
        self.assertIsNotNone(cached)
        self.assertEqual(cached["active_platform"], "antigravity")

        # Same profiles file but a different active pack: the 15s TTL cache must
        # not mask the switch (the profile signature includes active_profile_id),
        # so a plain no-force call has to reflect the new primary platform.
        _write_json(self.profiles_path, _profiles_state("claude", packs))
        sg2 = self._compute()
        self.assertEqual(sg2["active_platform"], "claude")
        self.assertEqual(sg2["active_pack"]["platform"], "claude")
        self.assertEqual(_server._SPEND_GUARD_CACHE["data"]["active_platform"], "claude")

        # With the profile unchanged, a third call stays consistent.
        sg3 = self._compute()
        self.assertEqual(sg3["active_platform"], "claude")


class TestPriorityPackHTTPAndDemo(unittest.TestCase):
    """Hermetic 127.0.0.1:0 HTTP checks for the chain-aware endpoints."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.pdir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})
        _write_json(self.alphas_path, {"alphas": []})
        # Standby scenario: healthy Neon primary, exhausted Claude standby.
        _write_json(self.profiles_path, _profiles_state("neon", [
            _PACK_NEON, _PACK_CLAUDE,
            ("codex", "Codex · GPT", "codex-gpt", False),
            ("hybrid", "OpenRouter", "glm-pro", False),
        ]))

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "tasks.json"))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH", self.root / "agy-q.json"))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CODEX_QUOTA_PATH", self.root / "codex-q.json"))
        self._stack.enter_context(mock.patch.object(_server, "CODEX_AUTH_PATH", self.root / "codex-auth.json"))
        self._stack.enter_context(mock.patch.object(_server, "CODEX_SESSIONS_DIR", self.root / "codex-sessions"))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None))
        if hasattr(_server, "_list_harness_sessions"):
            self._stack.enter_context(mock.patch.object(_server, "_list_harness_sessions", lambda *a, **kw: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
            )
        # Deterministic quotas: Claude standby exhausted, Neon primary healthy.
        self.claude_q = mock.Mock(return_value=_claude_quota(100.0, 100.0))
        self.agy_q = mock.Mock(return_value=_agy_quota(18.0, 24.0))
        self.codex_q = mock.Mock(return_value=_codex_unavailable())
        self._stack.enter_context(mock.patch.object(_server, "_fetch_claude_code_quota", self.claude_q))
        self._stack.enter_context(mock.patch.object(_server, "_fetch_antigravity_quota", self.agy_q))
        self._stack.enter_context(mock.patch.object(_server, "_fetch_codex_quota", self.codex_q))
        self._stack.enter_context(mock.patch.object(_server, "_trigger_pack_failover", mock.Mock()))

        _reset_server_caches()
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            _reset_server_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def test_spend_guard_routes_and_config_toggle_are_chain_aware(self) -> None:
        st, sg = self._req("GET", "/api/spend-guard")
        self.assertEqual(st, 200)
        self.assertEqual(sg["active_platform"], "antigravity")
        self.assertEqual(sg["active_pack"]["platform"], "antigravity")
        self.assertEqual([e["pack_id"] for e in sg["priority_chain"]], ["neon", "claude"])
        self.assertEqual(sg["low_spend_scope"], "standby_exhausted")
        self.assertEqual(sg["exhausted_platforms"], ["claude"])
        self.assertEqual(sg["healthy_failover_packs"], [])
        self.assertFalse(sg["effective_low_spend"])
        self.assertFalse(sg["auto_triggered"])

        st, usage = self._req("GET", "/api/usage?window=7d")
        self.assertEqual(st, 200)
        su = usage.get("spend_guard") or {}
        self.assertEqual(su.get("active_platform"), "antigravity")
        self.assertEqual(su.get("low_spend_scope"), "standby_exhausted")
        self.assertEqual(su.get("exhausted_platforms"), ["claude"])
        self.assertFalse(su.get("effective_low_spend"))

        # Manual toggle ON -> global scope, persisted as a manual (not auto) switch.
        st, resp = self._req("POST", "/api/config", {"low_spend_mode": True})
        self.assertEqual(st, 200)
        self.assertTrue(resp["low_spend_mode"])
        rsg = resp.get("spend_guard") or {}
        self.assertTrue(rsg.get("effective_low_spend"))
        self.assertFalse(rsg.get("auto_triggered"))
        self.assertEqual(rsg.get("low_spend_scope"), "global")
        on_disk = _read_json(self.config_path)
        self.assertTrue(on_disk["low_spend_mode"])
        self.assertFalse(on_disk["low_spend_auto_triggered"])

        st, sg2 = self._req("GET", "/api/spend-guard")
        self.assertEqual(st, 200)
        self.assertTrue(sg2["effective_low_spend"])
        self.assertEqual(sg2["low_spend_scope"], "global")

        # Manual toggle OFF -> clean clear: no global lock; the still-exhausted
        # standby pack keeps its scoped notice instead.
        st, resp = self._req("POST", "/api/config", {"low_spend_mode": False})
        self.assertEqual(st, 200)
        rsg = resp.get("spend_guard") or {}
        self.assertFalse(rsg.get("effective_low_spend"))
        self.assertFalse(rsg.get("auto_triggered"))
        self.assertNotEqual(rsg.get("low_spend_scope"), "global")
        on_disk = _read_json(self.config_path)
        self.assertFalse(on_disk["low_spend_mode"])
        self.assertFalse(on_disk["low_spend_auto_triggered"])
        self.assertNotEqual(on_disk.get("low_spend_scope"), "global")

    def test_demo_mode_exposes_priority_chain_fields(self) -> None:
        expected = _demo_data.build_demo_spend_guard()
        with mock.patch.object(_server, "DEMO_MODE", True):
            st, sg = self._req("GET", "/api/spend-guard")
            self.assertEqual(st, 200)
            self.assertEqual(sg["active_pack"]["id"], expected["active_pack"]["id"])
            self.assertEqual(sg["active_platform"], expected["active_platform"])
            self.assertEqual(len(sg["priority_chain"]), len(expected["priority_chain"]))
            self.assertEqual(sg["low_spend_scope"], expected["low_spend_scope"])
            self.assertFalse(sg["effective_low_spend"])

            st, usage = self._req("GET", "/api/usage?window=7d")
            self.assertEqual(st, 200)
            du = usage.get("spend_guard") or {}
            self.assertEqual(du.get("active_platform"), expected["active_platform"])
            self.assertEqual(len(du.get("priority_chain") or []), len(expected["priority_chain"]))
            self.assertEqual(du.get("low_spend_scope"), expected["low_spend_scope"])

            st, cfg = self._req("GET", "/api/config")
            self.assertEqual(st, 200)
            dcg = cfg.get("spend_guard") or {}
            self.assertEqual(dcg.get("active_platform"), expected["active_platform"])
            self.assertEqual(len(dcg.get("priority_chain") or []), len(expected["priority_chain"]))
            self.assertEqual(dcg.get("low_spend_scope"), expected["low_spend_scope"])


def _load_hook_module():
    """Load spend-guard-hook.py by path (hyphenated filename; no side effects
    at import time - it only defines CFG_PATH and the functions)."""
    spec = importlib.util.spec_from_file_location("wolfeden_spend_guard_hook_under_test", SPEND_GUARD_HOOK)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load %s" % SPEND_GUARD_HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestScopedSpendGuardHook(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = _load_hook_module()

    def test_standby_exhaustion_only_warns_the_exhausted_platform(self) -> None:
        cfg = {
            "low_spend_mode": False,
            "low_spend_scope": "standby_exhausted",
            "low_spend_exhausted_platforms": ["claude"],
            "low_spend_active_platform": "antigravity",
            "maintenance_mode": False,
        }
        # Healthy platforms are never blocked or warned.
        self.assertEqual(self.hook.build_notice(cfg, platform="antigravity"), "")
        self.assertEqual(self.hook.build_notice(cfg, platform="codex"), "")
        notice = self.hook.build_notice(cfg, platform="claude")
        self.assertIn("claude exhausted", notice)
        self.assertIn("global Low-Spend Mode is OFF", notice)
        self.assertIn("antigravity remains healthy", notice)
        self.assertNotIn("Low-Spend Mode ACTIVE", notice)
        self.assertNotIn("MAINTENANCE MODE", notice)

    def test_platform_scoped_notice_only_targets_that_platform(self) -> None:
        cfg = {
            "low_spend_mode": False,
            "low_spend_scope": "platform:antigravity",
            "low_spend_exhausted_platforms": ["antigravity"],
            "low_spend_active_platform": "antigravity",
        }
        self.assertEqual(self.hook.build_notice(cfg, platform="claude"), "")
        notice = self.hook.build_notice(cfg, platform="antigravity")
        self.assertIn("antigravity exhausted", notice)
        self.assertIn("global Low-Spend Mode is OFF", notice)
        self.assertNotIn("Low-Spend Mode ACTIVE", notice)
        # The exhausted platform IS the active one: no "primary remains healthy" clause.
        self.assertNotIn("remains healthy", notice)

    def test_global_low_spend_warns_every_platform_plus_legacy_and_maintenance(self) -> None:
        cfg = {
            "low_spend_mode": True,
            "low_spend_scope": "global",
            "low_spend_exhausted_platforms": ["claude", "antigravity"],
        }
        for plat in ("claude", "antigravity", "codex"):
            notice = self.hook.build_notice(cfg, platform=plat)
            self.assertIn("[WolfeDen Low-Spend Mode ACTIVE — Alpha-Gated]", notice)
            self.assertIn("Exhausted platforms: claude, antigravity.", notice)
            self.assertIn("Keep Alpha (Opus)", notice)
            self.assertNotIn("MAINTENANCE MODE", notice)
        # Legacy config without a scope key still means global.
        notice = self.hook.build_notice({"low_spend_mode": True}, platform="claude")
        self.assertIn("Low-Spend Mode ACTIVE", notice)
        self.assertIn("Claude quota reached.", notice)
        # A non-claude active platform gets its own quota line.
        notice = self.hook.build_notice(
            {"low_spend_mode": True, "low_spend_active_platform": "antigravity"}, platform="codex"
        )
        self.assertIn("antigravity quota reached.", notice)
        # Maintenance mode appends its incident-watch instruction.
        notice = self.hook.build_notice(dict(cfg, maintenance_mode=True), platform="claude")
        self.assertIn("[MAINTENANCE MODE — INCIDENT-WATCH ONLY]", notice)

    def test_low_spend_flag_with_scoped_scope_stays_scoped(self) -> None:
        cfg = {
            "low_spend_mode": True,
            "low_spend_scope": "standby_exhausted",
            "low_spend_exhausted_platforms": ["claude"],
            "low_spend_active_platform": "antigravity",
            "maintenance_mode": True,
        }
        # An explicit scoped state beats the bare global flag: healthy platforms
        # stay quiet even with maintenance_mode set, and no global ACTIVE lock
        # or MAINTENANCE clause is emitted.
        self.assertEqual(self.hook.build_notice(cfg, platform="antigravity"), "")
        notice = self.hook.build_notice(cfg, platform="claude")
        self.assertIn("claude exhausted", notice)
        self.assertIn("global Low-Spend Mode is OFF", notice)
        self.assertNotIn("Low-Spend Mode ACTIVE", notice)
        self.assertNotIn("MAINTENANCE MODE", notice)

    def test_main_emits_hook_json_only_when_scoped_and_always_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_json(cfg_path, {
                "low_spend_mode": False,
                "low_spend_scope": "standby_exhausted",
                "low_spend_exhausted_platforms": ["claude"],
                "low_spend_active_platform": "antigravity",
            })
            with mock.patch.object(self.hook, "CFG_PATH", cfg_path), \
                 mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                 mock.patch.dict(os.environ, {"WOLFEDEN_HOOK_PLATFORM": "claude"}):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = self.hook.main()
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                out = payload["hookSpecificOutput"]
                self.assertEqual(out["hookEventName"], "UserPromptSubmit")
                self.assertIn("claude exhausted", out["additionalContext"])
            with mock.patch.object(self.hook, "CFG_PATH", cfg_path), \
                 mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                 mock.patch.dict(os.environ, {"WOLFEDEN_HOOK_PLATFORM": "antigravity"}):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = self.hook.main()
                self.assertEqual(rc, 0)
                self.assertEqual(buf.getvalue(), "")


class TestDynamicSpendGuardFrontendUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")

    def _static_inner(self, dom_id: str) -> str:
        """Static HTML text inside the element carrying id=dom_id, unescaped."""
        marker = 'id="%s"' % dom_id
        i = self.html.index(marker)
        j = self.html.index(">", i)
        k = self.html.find("<", j)
        return _html_mod.unescape(self.html[j + 1:k]).strip()

    def test_inline_scripts_pass_node_check(self) -> None:
        if not self.node_bin:
            self.skipTest("node not available on PATH")
        blocks = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreaterEqual(len(blocks), 1)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for idx, src in enumerate(blocks):
                js_path = pathlib.Path(tmp) / f"block_{idx}.js"
                js_path.write_text(src, encoding="utf-8", newline="\n")
                proc = subprocess.run(
                    [self.node_bin, "--check", str(js_path)], capture_output=True, text=True, timeout=15
                )
                self.assertEqual(proc.returncode, 0, msg=f"script block {idx} syntax error: {proc.stderr}")

    def test_spend_guard_dom_ids_and_pack_agnostic_static_defaults(self) -> None:
        for dom_id in (
            'id="sec-quota"',
            'id="quotaCardSub"',
            'id="quotaChainStatus"',
            'id="lowSpendToggleLabel"',
            'id="lowSpendAutoLabel"',
        ):
            self.assertIn(dom_id, self.html)
        # The static HTML defaults must be pack-agnostic: the runtime helpers
        # replace them with live priority-chain copy. No hardcoded "Claude".
        sub_default = self._static_inner("quotaCardSub")
        self.assertIn("active priority pack", sub_default)
        self.assertIn("warns at 95%", sub_default)
        self.assertNotIn("Claude", sub_default)
        toggle_default = self._static_inner("lowSpendToggleLabel")
        self.assertIn("Alpha sole gate", toggle_default)
        self.assertIn("Betas idle", toggle_default)
        self.assertNotIn("Claude", toggle_default)
        auto_default = self._static_inner("lowSpendAutoLabel")
        self.assertIn("active pack", auto_default)
        self.assertIn("failover packs", auto_default)
        self.assertIn("reach 100%", auto_default)
        self.assertNotIn("Claude", auto_default)
        # The chain status line is an empty container the JS fills at runtime.
        self.assertEqual(self._static_inner("quotaChainStatus"), "")

    def test_node_spend_guard_helpers_render_pack_agnostic_copy(self) -> None:
        if not self.node_bin:
            self.skipTest("node not available on PATH")

        # Extract the pure helper slices directly from index.html so we test real code.
        def _slice_fn(start_marker: str, end_marker: str) -> str:
            i = self.html.index(start_marker)
            j = self.html.index(end_marker, i)
            return self.html[i:j]

        esc_fn = _slice_fn("  function esc(", "  function toText(")
        sg_fns = _slice_fn(
            "  // ---- Priority-pack spend-guard copy (wp-7q0.1 Part 3) ----",
            "  function renderSpendGuard(sg) {",
        )

        js_a = r"""
const buildCopy = window._wolfedenSpendGuardHelpers.buildSpendGuardCopy;
const buildBanner = window._wolfedenSpendGuardHelpers.buildSpendBannerModel;

// Scenario A: standby Claude exhausted under a healthy Neon (Antigravity) primary.
const sgA = {
  effective_low_spend: false, auto_triggered: false, auto_cleared: false, maintenance_mode: false,
  warning_95: false, limit_reached: false, rate_limit_detected: false,
  peak_pct: 24.0, primary_peak_pct: 24.0,
  low_spend_scope: 'standby_exhausted',
  active_platform: 'antigravity', active_platform_label: 'Antigravity (Gemini)',
  active_pack: { id: 'neon', name: 'Neon · Antigravity', platform: 'antigravity', platform_label: 'Antigravity (Gemini)' },
  priority_chain: [
    { pack_id: 'neon', pack_name: 'Neon · Antigravity', platform: 'antigravity', platform_label: 'Antigravity (Gemini)', is_active: true, exhausted: false, healthy: true, has_quota_cap: true, peak_pct: 24.0, warning_95: false },
    { pack_id: 'claude', pack_name: 'Wolfe · Claude', platform: 'claude', platform_label: 'Claude Code', is_active: false, exhausted: true, healthy: false, has_quota_cap: true, peak_pct: 100, warning_95: true },
    { pack_id: 'hybrid', pack_name: 'OpenRouter', platform: 'openrouter', platform_label: 'OpenRouter', is_active: false, exhausted: false, healthy: true, has_quota_cap: false, peak_pct: null, warning_95: false },
  ],
  exhausted_platforms: ['claude'],
  healthy_failover_packs: [{ id: 'hybrid', name: 'OpenRouter', platform: 'openrouter', platform_label: 'OpenRouter' }],
  recommended_failover_pack: null,
  failover_recommended: false,
};
const copyA = buildCopy(sgA);
const bmA = buildBanner(sgA);
assert(copyA.primaryLabel === 'Neon · Antigravity (Antigravity (Gemini))', 'primaryLabel names the active pack + platform, got: ' + copyA.primaryLabel);
assert(copyA.cardSubtitle.includes('Neon · Antigravity'), 'cardSubtitle tracks the active pack');
assert(copyA.cardSubtitle.includes('failover: Wolfe · Claude'), 'cardSubtitle lists the failover chain');
assert(!copyA.cardSubtitle.startsWith('Tracks the active priority pack'), 'cardSubtitle is not the static Claude-only default');
assert(copyA.autoSwitchLabel.includes('Neon · Antigravity'), 'autoSwitchLabel names the primary');
assert(copyA.autoSwitchLabel.includes('all failover packs (Wolfe · Claude -> OpenRouter)'), 'autoSwitchLabel names the failover packs');
assert(!copyA.autoSwitchLabel.startsWith('Auto-enable Low-Spend Mode when the active pack'), 'autoSwitchLabel is not the static default');
assert(copyA.chainStatusText.includes('Standby exhausted (claude)'), 'chainStatusText calls out standby exhaustion');
assert(copyA.chainStatusText.includes('global Low-Spend OFF'), 'chainStatusText keeps global Low-Spend off');
assert(copyA.chainStatusText.includes('Wolfe · Claude (100% exhausted)'), 'chain summary shows the exhausted standby pack');
assert(copyA.chainSummary.includes('OpenRouter (uncapped)'), 'uncapped pack renders without a fabricated percent');
assert(bmA.warnBanner === null && bmA.failoverBanner === null && bmA.lowSpendBanner === null && bmA.maintBanner === null, 'healthy primary under standby exhaustion stays banner-quiet');
assert(bmA.lowOn === false && bmA.maintOn === false && bmA.scope === 'standby_exhausted', 'banner model flags/scope');

// Scenario B: primary Neon exhausted at 100%, healthy Claude failover recommended.
const sgB = {
  effective_low_spend: false, auto_triggered: false, auto_cleared: false, maintenance_mode: false,
  warning_95: true, limit_reached: false, rate_limit_detected: false,
  peak_pct: 100, primary_peak_pct: 100,
  low_spend_scope: 'platform:antigravity',
  active_platform: 'antigravity', active_platform_label: 'Antigravity (Gemini)',
  active_pack: { id: 'neon', name: 'Neon · Antigravity', platform: 'antigravity', platform_label: 'Antigravity (Gemini)' },
  priority_chain: [
    { pack_id: 'neon', pack_name: 'Neon · Antigravity', platform: 'antigravity', is_active: true, exhausted: true, healthy: false, has_quota_cap: true, peak_pct: 100 },
    { pack_id: 'claude', pack_name: 'Wolfe · Claude', platform: 'claude', is_active: false, exhausted: false, healthy: true, has_quota_cap: true, peak_pct: 12 },
  ],
  exhausted_platforms: ['antigravity'],
  healthy_failover_packs: [{ id: 'claude', name: 'Wolfe · Claude', platform: 'claude', platform_label: 'Claude Code' }],
  recommended_failover_pack: { id: 'claude', name: 'Wolfe · Claude', platform: 'claude', platform_label: 'Claude Code' },
  failover_recommended: true,
};
const copyB = buildCopy(sgB);
const bmB = buildBanner(sgB);
assert(bmB.failoverBanner !== null, 'platform-scoped exhaustion raises a failover banner');
assert(bmB.failoverBanner.title.includes('Failover Recommended'), 'failover banner title');
assert(bmB.failoverBanner.title.includes('Neon · Antigravity'), 'failover banner names the exhausted primary');
assert(bmB.failoverBanner.body.includes('Wolfe · Claude'), 'failover banner recommends the healthy Claude pack');
assert(bmB.failoverBanner.body.includes('healthy'), 'failover banner body mentions the healthy failover');
assert(bmB.lowSpendBanner === null && bmB.warnBanner === null, 'failover recommendation raises no Low-Spend or warning banner');
assert(bmB.scope === 'platform:antigravity' && bmB.lowOn === false, 'banner model scope/flags');
assert(copyB.chainStatusText.includes('failover to Wolfe · Claude recommended'), 'chainStatusText recommends failover');
assert(copyB.chainStatusText.includes('global Low-Spend OFF'), 'chainStatusText keeps global Low-Spend off');
assert(copyB.notifyBody.includes('Healthy failover ready: Wolfe · Claude'), 'notify body points at the healthy failover');
"""

        js_b = r"""
// Scenario C: primary Neon at 96% - the 95% warning names the pack, never Claude.
const sgC = {
  effective_low_spend: false, auto_triggered: false, auto_cleared: false, maintenance_mode: false,
  warning_95: true, limit_reached: false, rate_limit_detected: false,
  peak_pct: 96, primary_peak_pct: 96,
  low_spend_scope: 'none',
  active_platform: 'antigravity', active_platform_label: 'Antigravity (Gemini)',
  active_pack: { id: 'neon', name: 'Neon · Antigravity', platform: 'antigravity', platform_label: 'Antigravity (Gemini)' },
  priority_chain: [
    { pack_id: 'neon', pack_name: 'Neon · Antigravity', platform: 'antigravity', is_active: true, exhausted: false, healthy: true, has_quota_cap: true, peak_pct: 96, warning_95: true },
    { pack_id: 'claude', pack_name: 'Wolfe · Claude', platform: 'claude', is_active: false, exhausted: false, healthy: true, has_quota_cap: true, peak_pct: 12 },
  ],
  exhausted_platforms: [],
  recommended_failover_pack: null,
  failover_recommended: false,
};
const copyC = buildCopy(sgC);
const bmC = buildBanner(sgC);
assert(bmC.warnBanner !== null, '96% usage raises the 95% warning banner');
assert(bmC.warnBanner.title.includes('Neon · Antigravity'), 'warning title names the primary pack');
assert(bmC.warnBanner.title.includes('Antigravity'), 'warning title names the platform');
assert(bmC.warnBanner.title.includes('95%'), 'warning title carries the 95% threshold');
assert(bmC.warnBanner.body.includes('96%'), 'warning body carries the live percentage');
assert(!bmC.warnBanner.body.includes('Claude usage reached'), 'warning never claims a Claude usage figure');
assert(!bmC.warnBanner.title.includes('Claude'), 'warning title is not Claude-hardcoded');
assert(bmC.lowSpendBanner === null && bmC.failoverBanner === null, 'warning state raises no other banners');
assert(copyC.chainStatusText.includes('Scope: healthy'), 'healthy chain renders Scope: healthy');

// Scenario D: full chain exhausted -> auto global Low-Spend banner (+ variants).
const sgD = {
  effective_low_spend: true, auto_triggered: true, auto_cleared: false, maintenance_mode: false,
  warning_95: true, limit_reached: true, rate_limit_detected: false,
  peak_pct: 100, primary_peak_pct: 100,
  low_spend_scope: 'global',
  active_platform: 'claude', active_platform_label: 'Claude Code',
  active_pack: { id: 'claude', name: 'Wolfe · Claude', platform: 'claude', platform_label: 'Claude Code' },
  priority_chain: [
    { pack_id: 'claude', pack_name: 'Wolfe · Claude', platform: 'claude', is_active: true, exhausted: true, healthy: false, has_quota_cap: true, peak_pct: 100 },
    { pack_id: 'neon', pack_name: 'Neon · Antigravity', platform: 'antigravity', is_active: false, exhausted: true, healthy: false, has_quota_cap: true, peak_pct: 100 },
  ],
  exhausted_platforms: ['claude', 'antigravity'],
  recommended_failover_pack: null,
  failover_recommended: false,
};
const copyD = buildCopy(sgD);
const bmD = buildBanner(sgD);
assert(bmD.lowOn === true && bmD.maintOn === false, 'banner model flags');
assert(bmD.lowSpendBanner !== null, 'global Low-Spend raises its banner');
assert(bmD.lowSpendBanner.title.includes('auto-switched'), 'title shows the auto-switch');
assert(bmD.lowSpendBanner.title.includes('priority chain exhausted'), 'title explains the chain exhaustion');
assert(bmD.lowSpendBanner.body.includes('Scope: global'), 'body carries the scope');
assert(bmD.lowSpendBanner.body.includes('Wolfe · Claude'), 'body names the active pack');
assert(bmD.maintBanner === null, 'no maintenance banner without maintenance_mode');
assert(copyD.chainStatusText.includes('Global Low-Spend Mode active'), 'chainStatusText global branch');
assert(copyD.chainStatusText.includes('(all priority packs exhausted).'), 'chainStatusText auto-trigger variant');
assert(copyD.notifyBody.includes('Full priority chain exhausted'), 'notify body for the global limit');
// Manual toggle variant of the same state.
const bmDmanual = buildBanner(Object.assign({}, sgD, { auto_triggered: false }));
assert(bmDmanual.lowSpendBanner.title.includes('(manual)'), 'manual variant titled (manual)');
const copyDmanual = buildCopy(Object.assign({}, sgD, { auto_triggered: false }));
assert(copyDmanual.chainStatusText.includes('(manual toggle).'), 'manual chain status variant');
// Maintenance variant.
const bmDmaint = buildBanner(Object.assign({}, sgD, { maintenance_mode: true }));
assert(bmDmaint.maintOn === true && bmDmaint.maintBanner !== null, 'maintenance variant banner');
assert(bmDmaint.maintBanner.title === 'MAINTENANCE MODE:', 'maintenance banner title');

// Scenario E: XSS - hostile pack names survive the builders and esc() neutralizes them.
const evil = '<img src=x onerror=alert(1)>';
const sgX = {
  effective_low_spend: false, auto_triggered: false, auto_cleared: false, maintenance_mode: false,
  warning_95: true, limit_reached: false, rate_limit_detected: false,
  peak_pct: 96, primary_peak_pct: 96,
  low_spend_scope: 'none',
  active_platform: 'antigravity', active_platform_label: evil,
  active_pack: { id: 'neon', name: evil, platform: 'antigravity', platform_label: evil },
  priority_chain: [
    { pack_id: evil, pack_name: evil, platform: 'antigravity', is_active: true, exhausted: false, healthy: true, has_quota_cap: true, peak_pct: 96 },
  ],
  exhausted_platforms: [],
  recommended_failover_pack: null,
};
const copyX = buildCopy(sgX);
const bmX = buildBanner(sgX);
assert(bmX.warnBanner !== null, 'XSS scenario still builds a warning banner');
const rendered = esc(copyX.cardSubtitle) + ' ' + esc(copyX.chainStatusText) + ' ' + esc(copyX.autoSwitchLabel)
  + ' ' + esc(copyX.lowSpendToggleLabel) + ' ' + esc(bmX.warnBanner.title) + ' ' + esc(bmX.warnBanner.body);
assert(!rendered.includes('<img'), 'esc() neutralizes injected markup across all dynamic copy');
assert(rendered.includes('&lt;img'), 'esc() entity-escapes the payload');

console.log('NODE_SPEND_GUARD_UI_OK');
"""

        harness = "\n".join([
            "const assert = require('assert');",
            "const window = {};",
            esc_fn,
            sg_fns,
            js_a,
            js_b,
        ])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            js_file = pathlib.Path(tmp) / "spend_guard_ui_test.js"
            js_file.write_text(harness, encoding="utf-8", newline="\n")
            env = dict(os.environ)
            env["TZ"] = "UTC"
            proc = subprocess.run(
                [self.node_bin, str(js_file)], capture_output=True, text=True, timeout=15, env=env
            )
            self.assertEqual(
                proc.returncode, 0,
                msg=f"Node UI tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("NODE_SPEND_GUARD_UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
