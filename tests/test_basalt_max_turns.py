#!/usr/bin/env python3
"""Hermetic unit tests for local-basalt Builder Pup max_turns resolution (wp-vvg.5)."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import basalt_slots as _bs  # noqa: E402
import server as _server  # noqa: E402


class TestResolveRunMaxTurns(unittest.TestCase):
    """Default & override max_turns matrix matching howl's ResolveRunMaxTurnsWithMode."""

    def test_local_basalt_builder_defaults_to_80(self):
        for model in ("local-basalt", "basalt/qwen4-35b-a3b", "Basalt/Qwen4-35B-A3B-NVFP4", "Qwen4-35B-A3B-NVFP4"):
            for role in ("", "pup", "worker"):
                for effort in ("", "high", "max"):
                    got = _server._resolve_run_max_turns(
                        None,
                        effort=effort,
                        role=role,
                        model=model,
                        permission_mode="acceptEdits",
                    )
                    self.assertEqual(
                        got,
                        _server.DEFAULT_BASALT_BUILDER_MAX_TURNS,
                        f"model={model} role={role} effort={effort}",
                    )

    def test_local_basalt_reviewer_lead_seats_and_plan_explorer_keep_tighter_defaults(self):
        # Empty effort on local-basalt reviewer mirrors howl's ResolveReviewerDefaults (effort->max, 50 turns).
        self.assertEqual(
            _server._resolve_run_max_turns(None, effort="max", role="reviewer", model="local-basalt", permission_mode="plan"),
            50,
        )
        self.assertEqual(
            _server._resolve_run_max_turns(None, effort="", role="reviewer", model="local-basalt", permission_mode="plan"),
            50,
        )
        self.assertEqual(
            _server._resolve_run_max_turns(None, effort="medium", role="reviewer", model="local-basalt", permission_mode="plan"),
            30,
        )
        for lead_role in ("alpha", "beta", "den_lead", "wolfe", "manager"):
            self.assertEqual(
                _server._resolve_run_max_turns(None, effort="", role=lead_role, model="local-basalt", permission_mode="acceptEdits"),
                30,
                lead_role,
            )
            self.assertEqual(
                _server._resolve_run_max_turns(None, effort="max", role=lead_role, model="local-basalt", permission_mode="acceptEdits"),
                50,
                lead_role,
            )
        self.assertEqual(
            _server._resolve_run_max_turns(None, effort="", role="pup", model="local-basalt", permission_mode="plan"),
            30,
        )
        self.assertEqual(
            _server._resolve_run_max_turns(None, effort="max", role="pup", model="local-basalt", permission_mode="plan"),
            50,
        )

    def test_cloud_and_local_vllm_builders_and_glm_pro_reviewer(self):
        for model in ("qwen4", "deepseek", "glm", "helium", "claude-sonnet", "local-vllm"):
            self.assertEqual(
                _server._resolve_run_max_turns(None, effort="", role="pup", model=model, permission_mode="acceptEdits"),
                30,
                model,
            )
            self.assertEqual(
                _server._resolve_run_max_turns(None, effort="max", role="pup", model=model, permission_mode="acceptEdits"),
                50,
                model,
            )
        for model in ("glm-pro", "OpenRouter/z-ai/glm-5.4"):
            self.assertEqual(
                _server._resolve_run_max_turns(None, effort="medium", role="reviewer", model=model, permission_mode="plan"),
                25,
                model,
            )
            self.assertEqual(
                _server._resolve_run_max_turns(None, effort="max", role="reviewer", model=model, permission_mode="plan"),
                25,
                model,
            )

    def test_explicit_override_and_hard_ceiling_clamping(self):
        self.assertEqual(
            _server._resolve_run_max_turns(45, effort="max", role="pup", model="local-basalt", permission_mode="acceptEdits"),
            45,
        )
        self.assertEqual(
            _server._resolve_run_max_turns(110, effort="max", role="pup", model="local-basalt", permission_mode="acceptEdits"),
            110,
        )
        self.assertEqual(
            _server._resolve_run_max_turns(250, effort="max", role="pup", model="local-basalt", permission_mode="acceptEdits"),
            _server.MAX_RUN_TURNS_HARD_CEILING,
        )
        self.assertEqual(
            _server._resolve_run_max_turns(0, effort="max", role="pup", model="local-basalt", permission_mode="acceptEdits"),
            _server.DEFAULT_RUN_MAX_TURNS,
        )

    def test_parse_optional_max_turns(self):
        self.assertIsNone(_server._parse_optional_max_turns(None))
        self.assertIsNone(_server._parse_optional_max_turns(""))
        self.assertEqual(_server._parse_optional_max_turns(60), 60)
        self.assertEqual(_server._parse_optional_max_turns(500), _server.MAX_RUN_TURNS_HARD_CEILING)
        for bad in (0, -5, True, False, "80", 80.5):
            with self.assertRaises(ValueError, msg=f"bad={bad!r}"):
                _server._parse_optional_max_turns(bad)


class TestLaunchWorkerAndExecuteLaunchMaxTurns(unittest.TestCase):
    """Verify _launch_worker CLI args and _execute_launch meta.max_turns seeding."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp_path / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd_dir = self.tmp_path / "work"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_launch_worker_forwards_explicit_max_turns_and_omits_when_none(self):
        captured = []

        def _fake_spawn(args, cwd=None, env=None):
            captured.append(list(args))
            return mock.Mock(pid=12345)

        with mock.patch.object(_server, "_find_howl_bin", return_value="/fake/howl"), \
             mock.patch.object(_server, "_spawn_detached", side_effect=_fake_spawn):
            _server._launch_worker(
                "local-basalt", str(self.cwd_dir), "acceptEdits", "r1", "lbl", "/tmp/t.md", role="pup"
            )
            _server._launch_worker(
                "local-basalt", str(self.cwd_dir), "acceptEdits", "r2", "lbl", "/tmp/t.md", role="pup", max_turns=95
            )
            _server._launch_worker(
                "local-basalt", str(self.cwd_dir), "acceptEdits", "r3", "lbl", "/tmp/t.md", role="pup", max_turns=999
            )

        self.assertNotIn("--max-turns", captured[0])
        self.assertIn("--max-turns", captured[1])
        self.assertEqual(captured[1][captured[1].index("--max-turns") + 1], "95")
        self.assertEqual(captured[2][captured[2].index("--max-turns") + 1], str(_server.MAX_RUN_TURNS_HARD_CEILING))

        # PowerShell fallback also forwards -MaxTurns when explicit.
        captured.clear()
        with mock.patch.object(_server, "_find_howl_bin", return_value=None), \
             mock.patch.object(_server, "_spawn_detached", side_effect=_fake_spawn):
            _server._launch_worker(
                "local-basalt", str(self.cwd_dir), "acceptEdits", "r4", "lbl", "/tmp/t.md", role="pup", max_turns=65
            )
        self.assertIn("-MaxTurns", captured[0])
        self.assertEqual(captured[0][captured[0].index("-MaxTurns") + 1], "65")

    def test_execute_launch_seeds_max_turns_and_validates_bad_input(self):
        fake_route = {
            "effective_model": "local-basalt",
            "resolved_route": "basalt/qwen4-35b-a3b",
            "transport": "local_http",
            "billing_source": "local",
            "billing_label": "Local Basalt ($0)",
            "fallback_level": 0,
            "blocked": False,
            "requires_confirmation": False,
        }
        with mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
             mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}), \
             mock.patch.object(_server._basalt_slots, "read_active_engine_mode", return_value=("quality", False)), \
             mock.patch.object(_server._providers, "resolve_execution_route", return_value=fake_route), \
             mock.patch.object(_server, "_launch_worker", return_value=mock.Mock(pid=4321)) as m_launch:
            # Invalid max_turns returns 400.
            code, body = _server._execute_launch({
                "model": "local-basalt",
                "cwd": str(self.cwd_dir),
                "permission_mode": "acceptEdits",
                "prompt": "do work",
                "tier": "pup",
                "max_turns": 0,
            })
            self.assertEqual(code, 400)
            self.assertIn("max_turns", body["error"])

            # Default local-basalt builder seeds max_turns=80 and passes max_turns=None to _launch_worker.
            code, body = _server._execute_launch({
                "model": "local-basalt",
                "cwd": str(self.cwd_dir),
                "permission_mode": "acceptEdits",
                "prompt": "do work",
                "tier": "pup",
                "effort": "max",
            })
            self.assertEqual(code, 202, body)
            meta = json.loads((self.runs_dir / f"{body['run_id']}.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["max_turns"], 80)
            self.assertIsNone(m_launch.call_args.kwargs.get("max_turns"))

            # Explicit max_turns=200 clamps to 120 in both seeded meta and _launch_worker.
            code, body = _server._execute_launch({
                "model": "local-basalt",
                "cwd": str(self.cwd_dir),
                "permission_mode": "acceptEdits",
                "prompt": "do work",
                "tier": "pup",
                "max_turns": 200,
            })
            self.assertEqual(code, 202, body)
            meta = json.loads((self.runs_dir / f"{body['run_id']}.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["max_turns"], 120)
            self.assertEqual(m_launch.call_args.kwargs.get("max_turns"), 120)

    def test_execute_launch_warm_spillover_drops_max_turns_for_cloud_target(self):
        basalt_route = {
            "effective_model": "local-basalt",
            "resolved_route": "basalt/qwen4-35b-a3b",
            "transport": "local_http",
            "billing_source": "local",
            "billing_label": "Local Basalt ($0)",
            "fallback_level": 0,
            "blocked": False,
            "requires_confirmation": False,
        }
        cloud_route = {
            "effective_model": "qwen4",
            "resolved_route": "OpenRouter/qwen/qwen4-35b-a3b",
            "transport": "openrouter_ccr",
            "billing_source": "openrouter",
            "billing_label": "OpenRouter",
            "fallback_level": 1,
            "blocked": False,
            "requires_confirmation": False,
        }

        def _fake_route(model, **kw):
            return basalt_route if model == "local-basalt" else cloud_route

        cap_cfg = {
            "max_concurrent": 4,
            "max_builders": 1,
            "max_reviewers": 2,
            "allow_openrouter_spillover": True,
            "spillover_model": "qwen4",
            "spillover_chain": ["qwen4"],
        }
        denied_outcome = {
            "acquired": False,
            "lease": None,
            "active_total": 2,
            "denied_reason": _bs.SPILLOVER_REASON_BUILDER_CAP_REACHED,
        }
        with mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": True}), \
             mock.patch.object(_server, "_find_claude_exe", return_value="/fake/claude"), \
             mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}), \
             mock.patch.object(_server._basalt_slots, "read_active_engine_mode", return_value=("quality", False)), \
             mock.patch.object(_server._basalt_slots, "read_local_basalt_cap_config", return_value=cap_cfg), \
             mock.patch.object(_server._basalt_slots, "acquire_slot_detailed", return_value=denied_outcome), \
             mock.patch.object(_server._providers, "resolve_execution_route", side_effect=_fake_route), \
             mock.patch.object(_server._WARM_POOL, "send_message"):
            code, body = _server._execute_launch({
                "model": "local-basalt",
                "cwd": str(self.cwd_dir),
                "permission_mode": "acceptEdits",
                "prompt": "do work",
                "tier": "pup",
            })
            self.assertEqual(code, 202, body)
            meta = json.loads((self.runs_dir / f"{body['run_id']}.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["model"], "qwen4")
            self.assertEqual(meta["max_turns"], 30)


if __name__ == "__main__":
    unittest.main()
