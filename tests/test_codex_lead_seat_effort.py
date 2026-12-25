#!/usr/bin/env python3
"""Hermetic tests for wp-36c.14: Codex effort parity for Alpha / Den Lead seats.

Covers:
1. ``resolve_seat_codex_effort()`` (pure): Alpha and Den Lead seats on a
   Codex-platform model default to an explicit "high" effort when none was
   given. An explicit effort always passes through untouched (incl. xhigh/max,
   which ``resolve_codex_effort`` then clamps to high at the codex-cli
   0.179.0 flag boundary -- the mapping is unchanged from wp-4y0.28 and the
   argv wiring is asserted there). Beta/pup tiers and non-codex models are
   untouched.
2. ``_execute_launch()``: an Alpha or Den Lead seat on the codex stack spawns
   the native CLI transport with ``effort="high"`` (spawn kwarg + seeded and
   written meta) and keeps the requested model (no model-stack switch). An
   explicit effort (incl. xhigh) survives end-to-end. Pup/beta seats on a
   codex model still launch with the empty effort (no flag), and the
   ALLOWED_EFFORTS 400 still fires before the seat default.

Scope boundaries (coordination, see the Bead):
- wp-36c.9 (pending profile): ``_spawn_codex_run_thread`` internals untouched;
  the spawn-kwarg -> ``-c model_reasoning_effort=`` argv wiring is therefore
  mocked here and asserted exactly in ``test_codex_cli_transport.py``
  (TestSpawnCodexRunThread, effort medium/high).
- wp-4y0.48: the launch bootstrap injection (``inject_launch_bootstrap_context``)
  is untouched.
- wp-bl9.6: reply/bridge ownership and the ``effort=""`` harness deliveries are
  untouched.

Every test is hermetic: no real codex/claude/agy binary is ever invoked, no
network is touched, and no user home-directory agent state (Claude, Codex or
WolfeDen) is read or written (``tests._isolation`` sandbox + temp dirs).
"""
from __future__ import annotations

import contextlib
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

# Mirrors what resolve_execution_route() returns for a codex-gpt Alpha seat on
# a stage-1 (installed + signed-in) codex CLI: plan credits, no fallback.
ROUTE_CODEX_LEAD = {
    "requested_model": "codex-gpt",
    "effective_model": "codex-gpt",
    "resolved_route": "codex-gpt",
    "transport": "codex_cli",
    "billing_source": "plan",
    "billing_label": "Codex Plan",
    "fallback_level": 0,
    "warning": "",
    "blocked": False,
    "requires_confirmation": False,
    "reason": "",
    "steps": [],
    "native_cli": {"claude": {}, "agy": {}, "codex": {}},
}


# ---------------------------------------------------------------------------
# 1. Pure helper (providers.py)
# ---------------------------------------------------------------------------

class TestResolveSeatCodexEffort(unittest.TestCase):
    def test_alpha_and_den_lead_codex_seats_default_to_high(self):
        for model in ("codex-astra", "codex-gpt", "codex-mini"):
            for tier in ("alpha", "den_lead"):
                self.assertEqual(
                    _providers.resolve_seat_codex_effort(model, tier, ""), "high",
                    (model, tier))
        # Whitespace-only effort counts as "not given"; tier is tolerant.
        self.assertEqual(_providers.resolve_seat_codex_effort("codex-gpt", " Alpha ", "   "), "high")

    def test_explicit_effort_always_passes_through_untouched(self):
        for tier in ("alpha", "den_lead"):
            for eff in ("minimal", "low", "medium", "high", "xhigh", "max"):
                self.assertEqual(
                    _providers.resolve_seat_codex_effort("codex-gpt", tier, eff), eff,
                    (tier, eff))

    def test_seat_default_and_xhigh_max_reach_the_cli_flag_as_high(self):
        # The seat default and an explicit xhigh/max both normalize to the
        # highest effort codex-cli 0.179.0 accepts at the spawn boundary
        # (existing CODEX_EFFORT_MAP; unchanged by wp-36c.14).
        seat_default = _providers.resolve_seat_codex_effort("codex-gpt", "alpha", "")
        self.assertEqual(_providers.resolve_codex_effort(seat_default), "high")
        for eff in ("xhigh", "max"):
            passed = _providers.resolve_seat_codex_effort("codex-gpt", "den_lead", eff)
            self.assertEqual(passed, eff)
            self.assertEqual(_providers.resolve_codex_effort(passed), "high")

    def test_other_tiers_on_codex_models_are_untouched(self):
        for tier in ("pup", "beta", "reviewer", ""):
            self.assertEqual(_providers.resolve_seat_codex_effort("codex-gpt", tier, ""), "", tier)

    def test_non_codex_models_are_untouched(self):
        for model in ("claude-opus", "claude-sonnet", "qwen4", "local-basalt",
                      "local-vllm", "helium", "glm-pro", "OpenRouter/deepseek/x", ""):
            for tier in ("alpha", "den_lead"):
                self.assertEqual(
                    _providers.resolve_seat_codex_effort(model, tier, ""), "",
                    (model, tier))

    def test_provider_gate_only_matches_the_codex_platform(self):
        for model in ("codex-astra", "codex-gpt", "codex-mini"):
            self.assertEqual(_providers.provider_for_model(model), "codex", model)
        self.assertNotEqual(_providers.provider_for_model("claude-opus"), "codex")
        self.assertNotEqual(_providers.provider_for_model("glm-pro"), "codex")


# ---------------------------------------------------------------------------
# 2. _execute_launch() seat parity (spawn mocked; argv wiring lives in
#    test_codex_cli_transport.py TestSpawnCodexRunThread)
# ---------------------------------------------------------------------------

class TestExecuteLaunchLeadSeatEffortParity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd_dir = self.root / "work"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(
            _server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": True}))
        stack(mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}))
        stack(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        stack(mock.patch.object(
            _server._basalt_slots, "read_active_engine_mode", return_value=("quality", False)))
        stack(mock.patch.object(
            _server._providers, "resolve_execution_route", return_value=dict(ROUTE_CODEX_LEAD)))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        # Zero-OpenRouter / zero-warm assertion points for a codex_cli route.
        self.m_launch_worker = stack(mock.patch.object(
            _server, "_launch_worker", return_value=mock.Mock(pid=2)))
        self.m_warm_send = stack(mock.patch.object(_server._WARM_POOL, "send_message"))
        self.m_spawn = stack(mock.patch.object(
            _server, "_spawn_codex_run_thread", return_value=mock.Mock(pid=7)))
        self.addCleanup(self._stack.close)
        self.addCleanup(self._tmp.cleanup)

    def _launch(self, **overrides):
        payload = {
            "model": "codex-gpt",
            "cwd": str(self.cwd_dir),
            "permission_mode": "acceptEdits",
            "prompt": "lead seat task",
        }
        payload.update(overrides)
        # skip_alpha_upsert=True mirrors the _boot_project_lead_seat /
        # _boot_den_lead_seat call sites.
        return _server._execute_launch(payload, skip_alpha_upsert=True)

    def _meta(self, run_id):
        path = self.runs_dir / ("%s.meta.json" % run_id)
        return json.loads(path.read_text(encoding="utf-8"))

    def _assert_lead_spawned_with(self, expected_effort):
        self.m_spawn.assert_called_once()
        kwargs = self.m_spawn.call_args.kwargs
        # No model-stack switch: the requested codex model is preserved.
        self.assertEqual(kwargs["model"], "codex-gpt")
        self.assertEqual(kwargs["effort"], expected_effort)
        seed = kwargs["meta_updates"]
        self.assertEqual(seed["effort"], expected_effort)
        self.assertEqual(seed["transport"], "codex_cli")
        self.assertEqual(seed["billing_source"], "plan")
        self.assertEqual(seed["billing_label"], "Codex Plan")
        self.m_launch_worker.assert_not_called()
        self.m_warm_send.assert_not_called()
        return kwargs

    def test_alpha_seat_on_codex_stack_defaults_to_explicit_high(self):
        code, body = self._launch(tier="alpha")
        self.assertEqual(code, 202, body)
        self._assert_lead_spawned_with("high")
        meta = self._meta(body["run_id"])
        self.assertEqual(meta["effort"], "high")
        self.assertEqual(meta["model"], "codex-gpt")
        self.assertEqual(meta["requested_model"], "codex-gpt")
        self.assertEqual(meta["transport"], "codex_cli")
        self.assertEqual(meta["status"], "running")

    def test_den_lead_seat_on_codex_stack_defaults_to_explicit_high(self):
        code, body = self._launch(tier="den_lead")
        self.assertEqual(code, 202, body)
        self._assert_lead_spawned_with("high")
        meta = self._meta(body["run_id"])
        self.assertEqual(meta["effort"], "high")
        self.assertEqual(meta["transport"], "codex_cli")

    def test_explicit_effort_on_a_lead_seat_wins(self):
        for eff in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=eff):
                self.m_spawn.reset_mock()
                code, body = self._launch(tier="alpha", effort=eff)
                self.assertEqual(code, 202, body)
                self._assert_lead_spawned_with(eff)
                self.assertEqual(self._meta(body["run_id"])["effort"], eff)

    def test_pup_and_beta_seats_on_codex_keep_empty_effort(self):
        for tier in ("pup", "beta"):
            with self.subTest(tier=tier):
                self.m_spawn.reset_mock()
                code, body = self._launch(tier=tier)
                self.assertEqual(code, 202, body)
                self.m_spawn.assert_called_once()
                kwargs = self.m_spawn.call_args.kwargs
                self.assertEqual(kwargs["effort"], "")
                self.assertIsNone(kwargs["meta_updates"]["effort"])
                self.m_launch_worker.assert_not_called()
                self.m_warm_send.assert_not_called()

    def test_invalid_effort_still_400s_before_the_seat_default(self):
        code, body = self._launch(tier="alpha", effort="bogus")
        self.assertEqual(code, 400)
        self.m_spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)