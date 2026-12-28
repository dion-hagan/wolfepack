#!/usr/bin/env python3
"""End-to-end hermetic test suite for Phase 3 (wp-x0m):
Consolidated Multi-Pack Rail, Pack Switcher UI & Live Quota Failover Engine.

Covers:
1. Unit tests (`projects.py`): platform inference, pack-prefixed worktrees,
   quota threshold / Spend Guard / `human_only` failover evaluation,
   simultaneous label-affinity + capacity routing, and pack priority reorder.
2. Live hermetic HTTP tests (`server.py` + `demo_data.py`):
   - Opt-in `auto_failover` + structured `pack_failover` audit log + Lead Alpha wake
   - `human_only` guardrail (blocks auto-failover & Den Lead failover, permits Human CEO)
   - 1-click failover with auto-selected standby target + offline Lead Alpha boot
   - `POST /api/projects/<id>/packs/reorder` persistence
   - Simultaneous pack label-affinity routing hints, pack-prefixed `worktree_name`,
     and atomic `409 already_claimed` collision across packs
   - Zero-loss project merge `dry_run: true` preview + full execute
   - Demo Mode rich multi-pack projects, failover preview, events, and read-only dry-run merge
3. UI static hygiene, XSS safety, `node --check`, and live Playwright E2E flow.

Hermeticity (Standing Rule #7):
- Installs ``tests._isolation.install_test_sandbox()`` before importing backend modules.
- All state lives in per-test temporary directories; servers bind to ``("127.0.0.1", 0)``.
"""
from __future__ import annotations

import contextlib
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
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import demo_data as _demo_data  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
from tests.test_multipack_projects_and_epics import _FAKE_BD_V14_TEMPLATE  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

_PW_BROWSER_MISSING = None  # cached result of _playwright_browser_missing()


def _playwright_browser_missing() -> bool:
    """True only when the headless chromium executable itself is not installed.

    Sandboxed runs can have the playwright package but no browser download
    (``playwright install``), so launch raises "Executable doesn't exist ...
    chrome-headless-shell.exe". Probe once (result cached): a successful probe
    launch is closed again immediately; ONLY the missing-executable error
    counts as unavailable, so any other launch failure still surfaces as a
    real test error instead of a silent skip (wp-4y0.58, wp-4y0.64).
    """
    global _PW_BROWSER_MISSING
    if _PW_BROWSER_MISSING is None:
        if sync_playwright is None:
            _PW_BROWSER_MISSING = False
        else:
            try:
                with sync_playwright() as pw:
                    pw.chromium.launch(headless=True).close()
                _PW_BROWSER_MISSING = False
            except Exception as exc:
                _PW_BROWSER_MISSING = "Executable doesn't exist" in str(exc)
    return _PW_BROWSER_MISSING


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _fake_spend_guard(
    *,
    antigravity_pct: float = 94.0,
    claude_pct: float = 22.0,
    codex_pct: float = 31.0,
    limit_reached: bool = False,
    active_platform: str = "antigravity",
    exhausted_platforms: list[str] | None = None,
) -> dict:
    """Build a deterministic wp-15p spend-guard snapshot for hermetic failover tests."""
    ex_set = set(exhausted_platforms or [])
    if antigravity_pct >= 100.0:
        ex_set.add("antigravity")
    if claude_pct >= 100.0:
        ex_set.add("claude")
    if codex_pct >= 100.0:
        ex_set.add("codex")
    chain = [
        {
            "pack_id": "neon",
            "pack_name": "Neon",
            "platform": "antigravity",
            "priority": 1,
            "is_active": active_platform == "antigravity",
            "quota_live": True,
            "quota_source": "agy_cli",
            "quota_source_label": "Antigravity Live (agy CLI)",
            "five_hour_pct": antigravity_pct,
            "seven_day_pct": min(antigravity_pct, 70.0),
            "peak_pct": antigravity_pct,
            "has_quota_cap": True,
            "exhausted": "antigravity" in ex_set,
            "warning_95": antigravity_pct >= 95.0,
            "healthy": "antigravity" not in ex_set and antigravity_pct < 100.0,
            "status": "exhausted" if "antigravity" in ex_set else ("warning" if antigravity_pct >= 95.0 else "healthy"),
        },
        {
            "pack_id": "claude",
            "pack_name": "Claude",
            "platform": "claude",
            "priority": 2,
            "is_active": active_platform == "claude",
            "quota_live": True,
            "quota_source": "claude_oauth",
            "quota_source_label": "Claude Code Live (OAuth)",
            "five_hour_pct": claude_pct,
            "seven_day_pct": claude_pct,
            "peak_pct": claude_pct,
            "has_quota_cap": True,
            "exhausted": "claude" in ex_set,
            "warning_95": claude_pct >= 95.0,
            "healthy": "claude" not in ex_set and claude_pct < 100.0,
            "status": "exhausted" if "claude" in ex_set else ("warning" if claude_pct >= 95.0 else "healthy"),
        },
        {
            "pack_id": "codex",
            "pack_name": "Codex",
            "platform": "codex",
            "priority": 3,
            "is_active": active_platform == "codex",
            "quota_live": True,
            "quota_source": "codex_oauth",
            "quota_source_label": "Codex Live (OAuth)",
            "five_hour_pct": codex_pct,
            "seven_day_pct": codex_pct,
            "peak_pct": codex_pct,
            "has_quota_cap": True,
            "exhausted": "codex" in ex_set,
            "warning_95": codex_pct >= 95.0,
            "healthy": "codex" not in ex_set and codex_pct < 100.0,
            "status": "exhausted" if "codex" in ex_set else ("warning" if codex_pct >= 95.0 else "healthy"),
        },
        {
            "pack_id": "local-qwen4",
            "pack_name": "Local 5090",
            "platform": "local",
            "priority": 4,
            "is_active": False,
            "quota_live": False,
            "quota_source": "local",
            "quota_source_label": "Local GPU ($0)",
            "five_hour_pct": None,
            "seven_day_pct": None,
            "peak_pct": 0.0,
            "has_quota_cap": False,
            "exhausted": False,
            "warning_95": False,
            "healthy": True,
            "status": "healthy",
        },
    ]
    return {
        "quota_live": True,
        "quota_source": "claude_oauth",
        "quota_source_label": "Claude Code Live (OAuth)",
        "five_hour_pct": claude_pct,
        "seven_day_pct": claude_pct,
        "daily_pct": claude_pct,
        "weekly_pct": claude_pct,
        "active_platform": active_platform,
        "limit_reached": limit_reached,
        "exhausted_platforms": sorted(ex_set),
        "priority_chain": chain,
        "provider_quotas": {
            "antigravity": {"live_available": True, "five_hour_pct": antigravity_pct, "seven_day_pct": 60.0},
            "claude": {"live_available": True, "five_hour_pct": claude_pct, "seven_day_pct": claude_pct},
            "codex": {"live_available": True, "five_hour_pct": codex_pct, "seven_day_pct": codex_pct},
        },
        "cloud_usage": {},
    }


# ---------------------------------------------------------------------------
# 1. Pure unit tests on projects.py failover engine & simultaneous routing
# ---------------------------------------------------------------------------


class TestFailoverEngineAndRoutingUnit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-x0m-unit-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"

    def tearDown(self):
        self._tmp.cleanup()

    def test_infer_pack_platform_and_worktree_names(self):
        self.assertEqual(_projects.infer_pack_platform("neon"), "antigravity")
        self.assertEqual(_projects.infer_pack_platform("antigravity-pro"), "antigravity")
        self.assertEqual(_projects.infer_pack_platform("codex"), "codex")
        self.assertEqual(_projects.infer_pack_platform("local-qwen4"), "local")
        self.assertEqual(_projects.infer_pack_platform("local-basalt"), "local")
        self.assertEqual(_projects.infer_pack_platform("openrouter-fast"), "openrouter")
        self.assertEqual(_projects.infer_pack_platform("claude"), "claude")
        custom_profiles = {"custom-team": {"id": "custom-team", "slots": {"alpha": "codex-gpt"}}}
        self.assertEqual(_projects.infer_pack_platform("custom-team", profiles_by_id=custom_profiles), "codex")

        self.assertEqual(_projects.pack_worktree_name("neon", "rowan", "wp-x0m"), "neon-rowan-wp-x0m")
        self.assertEqual(_projects.pack_worktree_name("claude", "claude-bram", "wp-101"), "claude-bram-wp-101")
        self.assertEqual(_projects.pack_worktree_name("local", "", "wp-42"), "local-wp-42")
        self.assertEqual(_projects.pack_worktree_name("", "rowan", "wp-42"), "default-rowan-wp-42")

    def test_evaluate_failover_quota_threshold_spend_guard_and_human_only(self):
        proj = {
            "id": "proj_eval01",
            "name": "EvalApp",
            "pack_policy": {"mode": "failover", "auto_failover": False, "failover_quota_pct": 90, "routing": "priority_or_label"},
            "primary_pack_id": "pack_neon",
            "permission_delegation": {"mode": "beta_delegated"},
            "packs": [
                {"id": "pack_neon", "slug": "neon", "name": "Neon", "model_stack_id": "neon", "state": "active", "priority": 1, "color": "#5bc0eb"},
                {"id": "pack_paused", "slug": "paused-p", "name": "Paused", "model_stack_id": "codex", "state": "paused", "priority": 2, "color": "#b494ef"},
                {"id": "pack_claude", "slug": "claude", "name": "Claude", "model_stack_id": "claude", "state": "standby", "priority": 3, "color": "#e89c52"},
            ],
        }

        # Healthy below threshold -> no trigger
        ev_ok = _projects.evaluate_project_failover(
            proj,
            pack_quotas={
                "antigravity": {"peak_pct": 42.0, "has_quota_cap": True, "exhausted": False},
                "claude": {"peak_pct": 18.0, "has_quota_cap": True, "exhausted": False},
            },
        )
        self.assertFalse(ev_ok["triggered"])
        self.assertFalse(ev_ok["show_banner"])
        self.assertFalse(ev_ok["should_auto_failover"])

        # Above 90% threshold, auto_failover=False -> show banner, skip paused pack, pick Claude
        ev_thr = _projects.evaluate_project_failover(
            proj,
            pack_quotas={
                "antigravity": {"peak_pct": 93.0, "has_quota_cap": True, "exhausted": False},
                "claude": {"peak_pct": 25.0, "has_quota_cap": True, "exhausted": False},
            },
        )
        self.assertTrue(ev_thr["triggered"])
        self.assertEqual(ev_thr["trigger_code"], "quota_threshold")
        self.assertTrue(ev_thr["show_banner"])
        self.assertFalse(ev_thr["should_auto_failover"])
        self.assertEqual(ev_thr["next_pack_id"], "pack_claude")
        self.assertEqual(ev_thr["drain_recommended_state"], "draining")

        # Opt-in auto_failover=True -> should_auto_failover=True
        proj["pack_policy"]["auto_failover"] = True
        ev_auto = _projects.evaluate_project_failover(
            proj,
            pack_quotas={
                "antigravity": {"peak_pct": 93.0, "has_quota_cap": True, "exhausted": False},
                "claude": {"peak_pct": 25.0, "has_quota_cap": True, "exhausted": False},
            },
        )
        self.assertTrue(ev_auto["should_auto_failover"])
        self.assertFalse(ev_auto["human_only_blocked"])

        # human_only guardrail blocks auto-failover while keeping banner visible for CEO
        proj["permission_delegation"]["mode"] = "human_only"
        ev_ho = _projects.evaluate_project_failover(
            proj,
            pack_quotas={
                "antigravity": {"peak_pct": 93.0, "has_quota_cap": True, "exhausted": False},
                "claude": {"peak_pct": 25.0, "has_quota_cap": True, "exhausted": False},
            },
        )
        self.assertTrue(ev_ho["human_only_blocked"])
        self.assertFalse(ev_ho["should_auto_failover"])
        self.assertTrue(ev_ho["show_banner"])

        # Spend Guard breach marks drain_recommended_state="quota_exhausted"
        proj["permission_delegation"]["mode"] = "beta_delegated"
        ev_sg = _projects.evaluate_project_failover(
            proj,
            spend_guard=_fake_spend_guard(
                antigravity_pct=96.0,
                claude_pct=20.0,
                limit_reached=True,
                active_platform="antigravity",
                exhausted_platforms=["antigravity"],
            ),
        )
        self.assertTrue(ev_sg["triggered"])
        self.assertIn(ev_sg["trigger_code"], ("quota_exhausted", "spend_guard_breach"))
        self.assertEqual(ev_sg["drain_recommended_state"], "quota_exhausted")
        self.assertEqual(ev_sg["next_pack_id"], "pack_claude")

    def test_simultaneous_label_affinity_and_capacity_routing(self):
        proj = {
            "id": "proj_sim01",
            "pack_policy": {"mode": "simultaneous", "auto_failover": False, "failover_quota_pct": 90, "routing": "priority_or_label"},
            "primary_pack_id": "pack_claude",
            "packs": [
                {
                    "id": "pack_claude",
                    "slug": "claude",
                    "name": "Claude",
                    "model_stack_id": "claude",
                    "state": "active",
                    "priority": 1,
                    "concurrency_cap": 3,
                    "label_affinity": ["backend", "api"],
                },
                {
                    "id": "pack_codex",
                    "slug": "codex",
                    "name": "Codex",
                    "model_stack_id": "codex",
                    "state": "active",
                    "priority": 2,
                    "concurrency_cap": 4,
                    "label_affinity": ["ui", "docs"],
                },
            ],
        }
        # Explicit pack:<slug> overrides affinity
        r_exp = _projects.select_pack_for_bead(proj, ["backend", "pack:codex"])
        self.assertEqual(r_exp["pack_id"], "pack_codex")
        self.assertEqual(r_exp["match_reason"], "explicit_label")
        self.assertEqual(r_exp["worktree_prefix"], "codex-")

        # Label affinity routes ui -> codex and backend -> claude
        r_ui = _projects.select_pack_for_bead(proj, ["ui", "frontend"])
        self.assertEqual(r_ui["pack_id"], "pack_codex")
        self.assertEqual(r_ui["match_reason"], "label_affinity")

        r_be = _projects.select_pack_for_bead(proj, ["backend"])
        self.assertEqual(r_be["pack_id"], "pack_claude")
        self.assertEqual(r_be["match_reason"], "label_affinity")

        # Untagged bead routes by spare capacity (claude 3-3=0 spare vs codex 4-1=3 spare)
        r_cap = _projects.select_pack_for_bead(
            proj,
            ["chore"],
            running_by_pack={"pack_claude": 3, "pack_codex": 1},
        )
        self.assertEqual(r_cap["pack_id"], "pack_codex")
        self.assertEqual(r_cap["match_reason"], "capacity_fallback")

    def test_reorder_project_packs_persists_priority_order(self):
        proj, _ = _projects.create_project(
            {"name": "OrderApp", "slug": "order-app", "model_stack_id": "neon"},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        pid = proj["id"]
        _projects.add_project_pack(
            pid,
            {"id": "pack_claude", "name": "Claude", "slug": "claude", "model_stack_id": "claude", "state": "standby"},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        _projects.add_project_pack(
            pid,
            {"id": "pack_local", "name": "Local", "slug": "local", "model_stack_id": "local-qwen4", "state": "standby"},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        first_id = proj["packs"][0]["id"]
        updated, _ = _projects.reorder_project_packs(
            pid,
            ["pack_local", "pack_claude", first_id],
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertEqual([p["id"] for p in updated["packs"]], ["pack_local", "pack_claude", first_id])
        self.assertEqual([p["priority"] for p in updated["packs"]], [1, 2, 3])
        # Persisted on disk
        reloaded = _projects.get_project(pid, path=self.projects_path, projects_dir=self.projects_dir)
        self.assertEqual([p["id"] for p in reloaded["packs"]], ["pack_local", "pack_claude", first_id])


# ---------------------------------------------------------------------------
# 2. Live hermetic HTTP tests (Failover, Simultaneous 409, Merge, Demo Mode)
# ---------------------------------------------------------------------------


class _HermeticHTTPBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-x0m-http-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "repo-acme"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self.bd_db_path = self.tmp / "fake-bd-db.json"
        self.bd_script = self.tmp / "fake_bd.py"
        self.bd_script.write_text(
            _FAKE_BD_V14_TEMPLATE.replace("__DB_PATH__", repr(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )
        _write_json(self.bd_db_path, [])
        _write_json(
            self.config_path,
            {"default_cwd": str(self.repo_dir), "warm_sessions_enabled": False, "archived_ids": [], "pinned_ids": []},
        )
        _write_json(
            self.alphas_path,
            {
                "alphas": [
                    {"handle": "sara", "name": "Sara", "model": "claude-opus"},
                    {"handle": "torin", "name": "Torin", "model": "antigravity-pro"},
                    {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus"},
                    {"handle": "vela", "name": "Vela", "model": "codex-gpt"},
                ]
            },
        )
        _write_json(
            self.profiles_path,
            {
                "profiles": [
                    {"id": "neon", "name": "Neon", "slots": {"alpha": "antigravity-pro"}},
                    {"id": "claude", "name": "Claude", "slots": {"alpha": "claude-opus"}},
                    {"id": "codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}},
                    {"id": "local-qwen4", "name": "Local 5090", "slots": {"alpha": "local-basalt"}},
                ]
            },
        )

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir))
        self._stack.enter_context(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                    "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
                    "WOLFEPACK_BD_BIN": str(self.bd_script),
                },
            )
        )
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._invalidate_spend_guard_cache()
        _bridge.reset_cooldown_cache()

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._srv_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._invalidate_spend_guard_cache()
        _bridge.reset_cooldown_cache()
        self._stack.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, *, headers=None):
        if headers is None:
            # headers=None models the owner's browser driving the UI; tests that mean
            # an agent or an anonymous caller pass headers explicitly (e.g. the Den
            # Lead Bearer header in the human_only guardrail test). H9 (wp-h9q.2)
            # gates every mutating route behind the per-process Human session token,
            # so a tokenless owner request would 401 before reaching the handler
            # under test.
            req_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        else:
            req_headers = dict(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base_url + path, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def _seed_session(self, run_id: str, *, project_id: str = "", pack_id: str | None = None, role: str = "alpha", status: str = "done") -> str:
        meta = {
            "run_id": run_id,
            "label": run_id,
            "role": role,
            "model": "claude-opus",
            "resolved_model": "claude-opus",
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": "22222222-2222-4222-8222-222222222222",
            "started_at": "2026-12-19T10:00:00Z",
            "updated_at": "2026-12-19T10:02:00Z",
        }
        if project_id:
            meta["project_id"] = project_id
        if status == "running":
            meta["pid"] = os.getpid()
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8", newline="\n")
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id, pack_id=pack_id)
        return tid


class TestLiveQuotaFailoverAndSimultaneousHTTP(_HermeticHTTPBase):
    def test_opt_in_auto_failover_audit_log_and_lead_wake(self):
        proj, _ = _projects.create_project(
            {
                "name": "QuotaApp",
                "slug": "quota-app",
                "root_cwd": str(self.repo_dir),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
            }
        )
        pid = proj["id"]
        _projects.add_project_pack(
            pid,
            {"id": "pack_claude", "name": "Claude", "slug": "claude", "model_stack_id": "claude", "lead_alpha_handle": "wolfe", "state": "standby"},
        )
        _projects.update_project(
            pid,
            {"pack_policy": {"mode": "failover", "auto_failover": True, "failover_quota_pct": 90, "routing": "priority_or_label"}},
        )
        claude_seat = self._seed_session("seat-claude-live", project_id=pid, pack_id="pack_claude")
        _projects.set_project_lead_seat(pid, lead_alpha_handle="wolfe", lead_thread_id=claude_seat, pack_id="pack_claude")

        delivered = []

        def _fake_deliver(tid, text, *, is_bridge_reply=False):
            delivered.append((tid, text))
            return True, ""

        sg = _fake_spend_guard(antigravity_pct=94.0, claude_pct=22.0)
        with (
            mock.patch.object(_server, "_compute_spend_guard", return_value=sg),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver),
        ):
            st, res = self._req("POST", f"/api/projects/{pid}/failover/evaluate", {})
        self.assertEqual(st, 200, res)
        self.assertTrue(res["auto_failed_over"])
        self.assertEqual(res["event"]["event"], "pack_failover")
        self.assertEqual(res["event"]["trigger"], "auto_failover")
        self.assertEqual(res["event"]["to_pack_id"], "pack_claude")
        self.assertTrue(res["notified"])
        self.assertEqual(res["lead_wake_status"], "notified_live")
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], claude_seat)

        # Verify structured audit log via GET /api/projects/<id>/events
        st_ev, ev_body = self._req("GET", f"/api/projects/{pid}/events")
        self.assertEqual(st_ev, 200, ev_body)
        self.assertEqual(len(ev_body["events"]), 1)
        self.assertEqual(ev_body["events"][0]["trigger"], "auto_failover")

        # Now test human_only guardrail: auto_failover must NOT fire, Den Lead blocked (403), Human succeeds (200)
        proj_ho, _ = _projects.create_project(
            {
                "name": "VaultApp",
                "slug": "vault-app",
                "root_cwd": str(self.repo_dir),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
                "permission_delegation": {"mode": "human_only"},
            }
        )
        ho_id = proj_ho["id"]
        _projects.add_project_pack(
            ho_id,
            {"id": "pack_claude", "name": "Claude", "slug": "claude", "model_stack_id": "claude", "lead_alpha_handle": "wolfe", "state": "standby"},
        )
        _projects.update_project(
            ho_id,
            {"pack_policy": {"mode": "failover", "auto_failover": True, "failover_quota_pct": 90, "routing": "priority_or_label"}},
        )
        with mock.patch.object(_server, "_compute_spend_guard", return_value=sg):
            st_ho, res_ho = self._req("POST", f"/api/projects/{ho_id}/failover/evaluate", {})
            self.assertEqual(st_ho, 200)
            self.assertFalse(res_ho["auto_failed_over"])
            self.assertTrue(res_ho["evaluation"]["human_only_blocked"])
            self.assertTrue(res_ho["evaluation"]["show_banner"])

            _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-sara"})
            den_tok = _server._issue_thread_token("harness:den-sara", project_id="", tier="den_lead", alpha_handle="sara")
            st_dl, body_dl = self._req(
                "POST",
                f"/api/projects/{ho_id}/failover",
                {"target_pack_id": "pack_claude"},
                headers={"Authorization": f"Bearer {den_tok}"},
            )
            self.assertEqual(st_dl, 403, body_dl)
            self.assertEqual(body_dl.get("code"), "human_approval_required")

            # Human CEO explicit 1-click failover succeeds
            st_ceo, body_ceo = self._req("POST", f"/api/projects/{ho_id}/failover", {"reason": "CEO approved"})
            self.assertEqual(st_ceo, 200, body_ceo)
            self.assertEqual(body_ceo["project"]["primary_pack_id"], "pack_claude")

    def test_one_click_failover_auto_target_and_offline_lead_boot(self):
        proj, _ = _projects.create_project(
            {"name": "BootApp", "slug": "boot-app", "root_cwd": str(self.repo_dir), "model_stack_id": "neon", "lead_alpha_handle": "torin"}
        )
        pid = proj["id"]
        _projects.add_project_pack(
            pid,
            {"id": "pack_claude", "name": "Claude", "slug": "claude", "model_stack_id": "claude", "lead_alpha_handle": "wolfe", "state": "standby"},
        )
        sg = _fake_spend_guard(antigravity_pct=95.0, claude_pct=15.0)
        boot_calls = []

        def _fake_boot(p_obj, *, prompt_text="", payload=None, pack_id=None):
            boot_calls.append((p_obj["id"], pack_id, prompt_text))
            return 202, {"id": "harness:booted-claude", "ok": True}

        with (
            mock.patch.object(_server, "_compute_spend_guard", return_value=sg),
            mock.patch.object(_server, "_boot_project_lead_seat", side_effect=_fake_boot),
        ):
            # Omit target_pack_id so server auto-picks next healthy standby pack
            st, res = self._req(
                "POST",
                f"/api/projects/{pid}/failover",
                {"notify_lead": True, "wake_lead": True},
            )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["event"]["to_pack_id"], "pack_claude")
        self.assertTrue(res["notified"])
        self.assertEqual(res["lead_wake_status"], "booted")
        self.assertEqual(len(boot_calls), 1)
        self.assertEqual(boot_calls[0][1], "pack_claude")

    def test_packs_reorder_endpoint_and_simultaneous_409_claim_collision(self):
        proj, _ = _projects.create_project(
            {"name": "SimApp", "slug": "sim-app", "root_cwd": str(self.repo_dir), "model_stack_id": "claude", "lead_alpha_handle": "wolfe"}
        )
        pid = proj["id"]
        claude_id = proj["packs"][0]["id"]
        _projects.update_project_pack(pid, claude_id, {"label_affinity": ["backend", "api"]})
        _projects.add_project_pack(
            pid,
            {
                "id": "pack_codex",
                "name": "Codex",
                "slug": "codex",
                "model_stack_id": "codex",
                "lead_alpha_handle": "vela",
                "state": "active",
                "label_affinity": ["ui", "docs"],
            },
        )
        _projects.update_project(
            pid,
            {"pack_policy": {"mode": "simultaneous", "auto_failover": False, "failover_quota_pct": 90, "routing": "priority_or_label"}},
        )

        # 1) Test POST /api/projects/<id>/packs/reorder
        st_re, re_body = self._req("POST", f"/api/projects/{pid}/packs/reorder", {"pack_ids": ["pack_codex", claude_id]})
        self.assertEqual(st_re, 200, re_body)
        self.assertEqual([p["id"] for p in re_body["project"]["packs"]], ["pack_codex", claude_id])
        self.assertEqual([p["priority"] for p in re_body["project"]["packs"]], [1, 2])

        # 2) Create a UI-labeled bead and check routing_hint + worktree_name via GET /api/beads
        st_cr, cr_body = self._req(
            "POST",
            "/api/beads",
            {"project_id": pid, "title": "Polish rail tooltips", "labels": ["ui", "docs"]},
        )
        self.assertEqual(st_cr, 201, cr_body)
        bead_id = cr_body["bead"]["id"]

        st_ls, ls_body = self._req("GET", f"/api/beads?project_id={pid}&enriched=1")
        self.assertEqual(st_ls, 200, ls_body)
        bead_row = next(b for b in ls_body["beads"] if b["id"] == bead_id)
        self.assertEqual(bead_row["routing_hint"]["pack_id"], "pack_codex")
        self.assertEqual(bead_row["routing_hint"]["match_reason"], "label_affinity")
        self.assertTrue(bead_row["worktree_name"].startswith("codex-"), bead_row["worktree_name"])

        # 3) Claim WITHOUT explicit pack_id -> auto-routes to pack_codex with pack-prefixed worktree_name
        st_c1, c1 = self._req("POST", f"/api/beads/{bead_id}/claim", {"project_id": pid, "assignee": "rowan"})
        self.assertEqual(st_c1, 200, c1)
        self.assertEqual(c1["pack_id"], "pack_codex")
        self.assertTrue(c1["worktree_name"].startswith("codex-rowan-"), c1["worktree_name"])

        # 4) Conflicting claim from claude pack returns atomic 409 already_claimed
        st_c2, c2 = self._req(
            "POST",
            f"/api/beads/{bead_id}/claim",
            {"project_id": pid, "pack_id": claude_id, "assignee": "bram"},
        )
        self.assertEqual(st_c2, 409, c2)
        self.assertEqual(c2["code"], "already_claimed")
        self.assertEqual(c2["claimed_by"]["pack_id"], "pack_codex")

    def test_zero_loss_project_merge_dry_run_and_execute(self):
        t_proj, _ = _projects.create_project(
            {"name": "MainApp", "slug": "main-app", "root_cwd": str(self.repo_dir), "model_stack_id": "neon", "lead_alpha_handle": "torin"}
        )
        s_proj, _ = _projects.create_project(
            {"name": "MainApp Claude", "slug": "main-claude", "root_cwd": str(self.repo_dir), "model_stack_id": "claude", "lead_alpha_handle": "wolfe"}
        )
        tid_p, sid_p = t_proj["id"], s_proj["id"]
        src_thread = self._seed_session("beta-src-1", project_id=sid_p, role="beta")
        _beads_store.TaskLinkStore(sid_p, state_dir=self.projects_dir).link_thread("wp-901", src_thread, role="beta")
        _permissions.add_project_permission_rule(sid_p, "Bash(pytest *)", projects_dir=self.projects_dir)
        _bridge.create_bridge_message(
            s_proj,
            {"subject": "Legacy memo", "body": "Keep this history", "kind": "fyi", "priority": "normal"},
            mode="inbox",
            from_project_id="proj_ext",
            from_project_name="External",
            projects_dir=self.projects_dir,
            log_path=self.bridge_log_path,
        )

        # Dry-run preview: zero mutations
        st_dry, dry = self._req(
            "POST",
            "/api/projects/merge",
            {
                "target_project_id": tid_p,
                "source_project_ids": [sid_p],
                "pack_assignments": {sid_p: {"name": "Claude", "state": "standby"}},
                "pack_policy_mode": "failover",
                "dry_run": True,
            },
        )
        self.assertEqual(st_dry, 200, dry)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["preview"]["threads_remapped"], 1)
        self.assertEqual(dry["preview"]["beads_links_merged"], 1)
        self.assertEqual(dry["preview"]["permission_rules_merged"], 1)
        self.assertEqual(dry["preview"]["inbox_messages_merged"], 1)
        # Source project still untouched on disk
        self.assertIsNotNone(_projects.get_project(sid_p))

        # Confirmed merge: zero data loss
        st_go, merged = self._req(
            "POST",
            "/api/projects/merge",
            {
                "target_project_id": tid_p,
                "source_project_ids": [sid_p],
                "pack_assignments": {sid_p: {"name": "Claude", "state": "standby"}},
                "pack_policy_mode": "failover",
                "dry_run": False,
            },
        )
        self.assertEqual(st_go, 200, merged)
        self.assertFalse(merged["dry_run"])
        self.assertEqual(len(merged["project"]["packs"]), 2)
        self.assertEqual(merged["thread_projects"].get(src_thread), tid_p)
        target_links = _beads_store.TaskLinkStore(tid_p, state_dir=self.projects_dir).get_link("wp-901")
        self.assertIsNotNone(target_links)

    def test_demo_mode_multipack_projects_failover_and_dry_run_merge(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_p, projs_body = self._req("GET", "/api/projects")
            self.assertEqual(st_p, 200, projs_body)
            by_id = {p["id"]: p for p in projs_body["projects"]}
            self.assertIn("proj_demo_acme", by_id)
            self.assertIn("proj_demo_harbor", by_id)
            self.assertIn("proj_demo_acme_legacy", by_id)
            self.assertEqual(len(by_id["proj_demo_acme"]["packs"]), 3)
            self.assertTrue(by_id["proj_demo_acme"]["failover_status"]["show_banner"])
            self.assertEqual(by_id["proj_demo_harbor"]["pack_policy"]["mode"], "simultaneous")

            st_ev, ev_body = self._req("GET", "/api/projects/proj_demo_acme/events")
            self.assertEqual(st_ev, 200, ev_body)
            self.assertGreaterEqual(len(ev_body["events"]), 1)

            st_dry, dry_body = self._req(
                "POST",
                "/api/projects/merge",
                {
                    "target_project_id": "proj_demo_acme",
                    "source_project_ids": ["proj_demo_acme_legacy"],
                    "dry_run": True,
                },
            )
            self.assertEqual(st_dry, 200, dry_body)
            self.assertTrue(dry_body["demo_mode"])
            self.assertIn("preview", dry_body)
            self.assertEqual(len(dry_body["preview"]["project"]["packs"]), 4)

            st_real, _ = self._req(
                "POST",
                "/api/projects/merge",
                {
                    "target_project_id": "proj_demo_acme",
                    "source_project_ids": ["proj_demo_acme_legacy"],
                    "dry_run": False,
                },
            )
            self.assertEqual(st_real, 403)

            st_fo, _ = self._req("POST", "/api/projects/proj_demo_acme/failover", {"target_pack_id": "pack_claude"})
            self.assertEqual(st_fo, 403)


# ---------------------------------------------------------------------------
# 3. UI static hygiene, XSS safety, node --check, and live Playwright E2E
# ---------------------------------------------------------------------------


class TestMultipackUIStaticAndPlaywright(_HermeticHTTPBase):
    def test_index_html_hygiene_node_check_and_markup(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings")
        text = raw.decode("utf-8")

        for dom_id in (
            "railPackTooltip",
            "projectPackBar",
            "projectFailoverBanner",
            "openMergeProjectsBtn",
            "addPackModal",
            "mergeProjectsModal",
            "mergeDryRunBtn",
            "mergeConfirmBtn",
            "mergePreviewBox",
            "pmAutoFailoverToggle",
            "pmFailoverThresholdInput",
        ):
            self.assertIn(f'id="{dom_id}"', text, f"missing #{dom_id}")

        for fn_name in (
            "function renderProjectPackBar(",
            "function renderProjectFailoverBanner(",
            "function openMergeProjectsModal(",
            "function openAddPackModal(",
            "function showRailPackTooltip(",
            "function resolvePackQuotaDisplay(",
        ):
            self.assertIn(fn_name, text, f"missing {fn_name}")

        node = shutil.which("node")
        if node:
            js = "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", text, re.S))
            with tempfile.TemporaryDirectory() as td:
                js_file = pathlib.Path(td) / "multipack_ui.js"
                js_file.write_text(js, encoding="utf-8", newline="\n")
                res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=60)
            self.assertEqual(res.returncode, 0, "node --check failed:\n" + res.stderr)

    def test_xss_escaping_in_multipack_templates(self):
        text = INDEX_HTML.read_text(encoding="utf-8")
        # Extract the new multi-pack JS helper block and verify dynamic renders use esc(...)
        start = text.index("function showRailPackTooltip(")
        end = text.index("function renderProjectContextHeader(")
        block = text[start:end]
        self.assertIn("esc(proj.name)", block)
        self.assertIn("esc(pk.name", block)
        self.assertIn("esc(fo.reason", block)
        self.assertIn("esc(nextName)", block)
        self.assertNotIn("innerHTML = proj.name", block)

    @unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
    def test_playwright_rail_pips_switcher_failover_and_merge_e2e(self):
        # Skip before the browser is asked to launch: the sandbox may have the
        # playwright package but no downloaded chromium, which would otherwise
        # surface as an E2E error rather than a clean skip (wp-4y0.64).
        if _playwright_browser_missing():
            self.skipTest("chromium headless shell not installed (run `playwright install`)")
        xss_name = 'Acme <img src=x onerror="window.__xss=1">'
        proj_a, _ = _projects.create_project(
            {
                "name": xss_name,
                "slug": "acme-xss",
                "root_cwd": str(self.repo_dir),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
            }
        )
        pid_a = proj_a["id"]
        _projects.add_project_pack(
            pid_a,
            {"id": "pack_claude", "name": "Claude", "slug": "claude", "model_stack_id": "claude", "lead_alpha_handle": "wolfe", "state": "standby"},
        )
        proj_b, _ = _projects.create_project(
            {
                "name": "Acme Legacy",
                "slug": "acme-legacy",
                "root_cwd": str(self.repo_dir),
                "model_stack_id": "codex",
                "lead_alpha_handle": "vela",
            }
        )
        pid_b = proj_b["id"]
        self._seed_session("legacy-beta-1", project_id=pid_b, role="beta")

        sg = _fake_spend_guard(antigravity_pct=94.0, claude_pct=22.0)
        page_errors = []
        with mock.patch.object(_server, "_compute_spend_guard", return_value=sg):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1360, "height": 860})
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector(f'[data-rail-project="{pid_a}"]', timeout=15000)

                    # 1) Stacked pack pips + hover tooltip with live quota % & XSS safety
                    tile = page.locator(f'[data-rail-project="{pid_a}"]')
                    self.assertEqual(tile.locator(".rail-pack-pip").count(), 2)
                    tile.hover()
                    tt = page.locator("#railPackTooltip.show")
                    tt.wait_for(state="visible", timeout=5000)
                    tt_text = tt.inner_text()
                    self.assertIn("94%", tt_text)
                    self.assertIn("22%", tt_text)
                    self.assertIsNone(page.evaluate("() => window.__xss"))

                    # 2) Click tile -> Pack Switcher bar + Failover Banner
                    tile.click()
                    pack_bar = page.locator("#projectPackBar")
                    pack_bar.wait_for(state="visible", timeout=5000)
                    bar_text = pack_bar.inner_text()
                    self.assertIn("All Packs", bar_text)
                    self.assertIn("Failover", bar_text)
                    self.assertIn("Simultaneous", bar_text)

                    # 3) 1-click Failover Banner (inline confirm + wp-06a.13 impact modal + audit feedback)
                    fo_banner = page.locator("#projectFailoverBanner")
                    fo_banner.wait_for(state="visible", timeout=5000)
                    page.locator("#projFailoverActionBtn").click()
                    page.locator("#projFailoverConfirmBtn").wait_for(state="visible", timeout=5000)
                    page.locator("#projFailoverConfirmBtn").click()
                    page.locator(".wd-ic-modal .wd-ic-confirm").wait_for(state="visible", timeout=5000)
                    page.locator(".wd-ic-modal .wd-ic-confirm").click()
                    page.locator("#projectFailoverBanner.audit-ok").wait_for(state="visible", timeout=8000)
                    audit_text = fo_banner.inner_text()
                    self.assertIn("Failed over to", audit_text)
                    self.assertIn("Audit evt_", audit_text)

                    # 4) Project Settings -> Merge Projects Modal (dry-run preview + confirm merge)
                    page.locator('[data-ctx-edit-project="1"]').click()
                    page.locator("#openMergeProjectsBtn").wait_for(state="visible", timeout=5000)
                    page.locator("#openMergeProjectsBtn").click()
                    page.locator("#mergeProjectsModal.open").wait_for(state="visible", timeout=5000)
                    page.locator(f'.merge-src-check[value="{pid_b}"]').check()
                    page.locator("#mergeDryRunBtn").click()
                    page.locator("#mergePreviewBox").wait_for(state="visible", timeout=8000)
                    self.assertIn("Zero-Loss Dry-Run Preview", page.locator("#mergePreviewBox").inner_text())
                    self.assertTrue(page.locator("#mergeConfirmBtn").is_enabled())
                    page.locator("#mergeConfirmBtn").click()
                    page.wait_for_function(
                        "() => !document.getElementById('mergeProjectsModal').classList.contains('open')",
                        timeout=8000,
                    )
                    # Source project folded into target packs (now 3 packs on pid_a)
                    page.wait_for_function(
                        f"() => document.querySelectorAll('#projectPackBar .proj-pack-tab[data-pack-id]').length === 3",
                        timeout=8000,
                    )
                    self.assertIsNone(page.evaluate("() => window.__xss"))
                finally:
                    browser.close()
        self.assertEqual(page_errors, [], f"Unexpected browser page errors: {page_errors}")


if __name__ == "__main__":
    unittest.main()
