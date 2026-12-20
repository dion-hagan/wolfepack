"""Tests for Gemini 4 Helium Sonnet-tier Pup/Beta & quota-aware spillover (wp-dcu.1).

Hermetic unit tests covering:
- providers.py: antigravity-helium catalog entry, AGY_MODEL_MAP, effort variants
  (low/medium/high/xhigh/max), Neon stack slots, provider_for_model, and native
  agy_cli execution routing ($0 API cash / Antigravity Plan credits).
- basalt_slots.py: helium default spillover model & [helium, qwen4, deepseek, glm]
  chain, ANTIGRAVITY_SPILLOVER_MAX_PCT quota gate (<95% allowed, >=95% skipped to
  OpenRouter), agy_available=False skip, auth_expired skip, low_spend exhaustion
  skip, and spillover_meta_fields skip telemetry.
- fleet_planner.py: $0 API cash billing for Helium spillover when Antigravity
  quota <95%, automatic fallthrough to OpenRouter qwen4 ($0.012/bead) when
  Antigravity quota >=95% or exhausted, and ALLOWED_SPILLOVER_MODELS validation.
- server.py: ALLOWED_MODELS, DEFAULT_MODEL_ALIASES, _models_match, and
  _session_billing_info for Helium / antigravity-helium.
- index.html & skills/delegate-worker/SKILL.md: UI dropdown exposure and
  portable skill docs (zero hardcoded repo paths).
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
for _p in (str(REPO_ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import basalt_slots as _bs  # noqa: E402
import fleet_planner as _fp  # noqa: E402
import providers as _providers  # noqa: E402
import server as _srv  # noqa: E402


class TestProvidersGeminiHelium(unittest.TestCase):
    def test_provider_models_and_agy_map_include_helium(self):
        self.assertIn("antigravity-helium", _providers.PROVIDER_MODELS)
        entry = _providers.PROVIDER_MODELS["antigravity-helium"]
        self.assertEqual(entry["label"], "Gemini 4 Helium")
        self.assertEqual(entry["provider_id"], "antigravity")
        self.assertEqual(entry["family"], "antigravity")
        self.assertEqual(entry["agy_model"], "gemini-helium-high")
        self.assertIsNone(entry["openrouter_model"])
        self.assertEqual(entry["billing_source"], "plan")
        self.assertEqual(
            entry["effort_variants"],
            [
                "gemini-helium-low",
                "gemini-helium-medium",
                "gemini-helium-high",
                "gemini-helium-xhigh",
            ],
        )
        self.assertEqual(_providers.AGY_MODEL_MAP["antigravity-helium"], "gemini-helium")
        self.assertEqual(_providers.AGY_MODEL_MAP["helium"], "gemini-helium")
        self.assertEqual(_providers.AGY_MODEL_MAP["gemini-helium"], "gemini-helium")

    def test_resolve_agy_model_maps_all_effort_variants(self):
        self.assertEqual(_providers.resolve_agy_model("antigravity-helium"), "gemini-helium-high")
        self.assertEqual(_providers.resolve_agy_model("antigravity-helium", "low"), "gemini-helium-low")
        self.assertEqual(_providers.resolve_agy_model("antigravity-helium", "medium"), "gemini-helium-medium")
        self.assertEqual(_providers.resolve_agy_model("antigravity-helium", "high"), "gemini-helium-high")
        self.assertEqual(_providers.resolve_agy_model("antigravity-helium", "xhigh"), "gemini-helium-xhigh")
        self.assertEqual(_providers.resolve_agy_model("helium", "max"), "gemini-helium-xhigh")
        self.assertEqual(_providers.resolve_agy_model("gemini-helium", "medium"), "gemini-helium-medium")
        self.assertEqual(_providers.resolve_agy_model("gemini-helium-low", "high"), "gemini-helium-low")

    def test_neon_profile_slots_use_antigravity_helium(self):
        by_id = {p["id"]: p for p in _providers.DEFAULT_PROFILES}
        self.assertIn("neon", by_id)
        self.assertEqual(by_id["neon"]["slots"]["alpha"], "antigravity-pro")
        self.assertEqual(by_id["neon"]["slots"]["beta"], "antigravity-helium")
        self.assertEqual(by_id["neon"]["slots"]["pup"], "antigravity-helium")

    def test_provider_for_model_and_supported_ids(self):
        for tok in (
            "helium",
            "gemini-helium",
            "gemini-helium-low",
            "gemini-helium-medium",
            "gemini-helium-high",
            "gemini-helium-xhigh",
            "antigravity-helium",
        ):
            self.assertEqual(_providers.provider_for_model(tok), "antigravity", tok)
            self.assertTrue(_providers.is_supported_model_id(tok), tok)

    def test_execution_route_selects_native_agy_plan_credits(self):
        native_stub = {
            "claude": {"installed": False, "authenticated": False, "detail": "off"},
            "agy": {"installed": True, "authenticated": True, "detail": "Signed in"},
            "codex": {"installed": False, "authenticated": False, "detail": "off"},
        }
        for model in ("antigravity-helium", "helium", "gemini-helium"):
            route = _providers.resolve_execution_route(
                model,
                native_status=native_stub,
                ccr_status={"running": False, "models": []},
                local_status={"local-basalt": {"available": False}, "local-vllm": {"available": False}},
            )
            self.assertFalse(route["blocked"], model)
            self.assertEqual(route["transport"], "agy_cli", model)
            self.assertEqual(route["resolved_route"], "gemini-helium-high", model)
            self.assertEqual(route["billing_source"], "plan", model)
            self.assertEqual(route["billing_label"], "Antigravity Plan", model)


class TestBasaltSlotsQuotaAwareHeliumSpillover(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_defaults_lead_with_helium_ahead_of_openrouter(self):
        self.assertEqual(_bs.DEFAULT_SPILLOVER_MODEL, "helium")
        self.assertEqual(_bs.DEFAULT_SPILLOVER_CHAIN, ("helium", "qwen4", "deepseek", "glm"))
        cfg = _bs.read_local_basalt_cap_config(
            claude_home=self.tmp / "claude",
            repo_root=self.tmp / "repo",
            env={},
        )
        self.assertEqual(cfg["spillover_model"], "helium")
        self.assertEqual(cfg["spillover_chain"], ["helium", "qwen4", "deepseek", "glm"])
        self.assertEqual(cfg["antigravity_spillover_max_pct"], 95.0)
        self.assertEqual(_bs.effective_spillover_chain(cfg), ["helium", "qwen4", "deepseek", "glm"])

    def test_quota_gate_allows_helium_below_threshold(self):
        quota_file = self.tmp / "wolfeden-antigravity-quota.json"
        quota_file.write_text(
            json.dumps({"five_hour_pct": 42.0, "seven_day_pct": 61.5}),
            encoding="utf-8",
        )
        res = _bs.select_quota_aware_spillover_chain(
            None,
            agy_available=True,
            env={"WOLFEPACK_ANTIGRAVITY_QUOTA_FILE": str(quota_file)},
        )
        self.assertEqual(res["selected"], "helium")
        self.assertEqual(res["chain"], ["helium", "qwen4", "deepseek", "glm"])
        self.assertEqual(res["skipped"], [])
        self.assertEqual(res["skip_reason"], "")
        self.assertTrue(res["gate"]["eligible"])

    def test_quota_gate_skips_helium_at_or_above_95_pct(self):
        quota_file = self.tmp / "wolfeden-antigravity-quota.json"
        quota_file.write_text(
            json.dumps({"five_hour_pct": 95.0, "seven_day_pct": 40.0}),
            encoding="utf-8",
        )
        res = _bs.select_quota_aware_spillover_chain(
            None,
            agy_available=True,
            env={"WOLFEPACK_ANTIGRAVITY_QUOTA_FILE": str(quota_file)},
        )
        self.assertEqual(res["selected"], "qwen4")
        self.assertEqual(res["chain"], ["qwen4", "deepseek", "glm"])
        self.assertEqual(res["skipped"], ["helium"])
        self.assertEqual(res["skip_reason"], _bs.SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED)

    def test_quota_gate_respects_custom_threshold_env(self):
        quota_file = self.tmp / "wolfeden-antigravity-quota.json"
        quota_file.write_text(
            json.dumps({"five_hour_pct": 81.0, "seven_day_pct": 50.0}),
            encoding="utf-8",
        )
        res = _bs.select_quota_aware_spillover_chain(
            None,
            agy_available=True,
            env={
                "WOLFEPACK_ANTIGRAVITY_QUOTA_FILE": str(quota_file),
                "ANTIGRAVITY_SPILLOVER_MAX_PCT": "80",
            },
        )
        self.assertEqual(res["selected"], "qwen4")
        self.assertEqual(res["skip_reason"], _bs.SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED)

    def test_quota_gate_skips_helium_when_agy_unavailable(self):
        res = _bs.select_quota_aware_spillover_chain(
            None,
            antigravity_quota_pct=10.0,
            agy_available=False,
            env={},
        )
        self.assertEqual(res["selected"], "qwen4")
        self.assertEqual(res["skipped"], ["helium"])
        self.assertEqual(res["skip_reason"], _bs.SPILLOVER_SKIP_REASON_AGY_UNAVAILABLE)

    def test_quota_gate_skips_helium_on_auth_expired_or_exhausted_platform(self):
        res_auth = _bs.select_quota_aware_spillover_chain(
            None,
            quota_snapshot={"five_hour_pct": 12.0, "auth_expired": True},
            agy_available=True,
            env={},
        )
        self.assertEqual(res_auth["selected"], "qwen4")
        self.assertEqual(res_auth["skip_reason"], _bs.SPILLOVER_SKIP_REASON_AUTH_EXPIRED)

        res_ls = _bs.select_quota_aware_spillover_chain(
            None,
            low_spend_exhausted_platforms=["antigravity"],
            agy_available=True,
            env={},
        )
        self.assertEqual(res_ls["selected"], "qwen4")
        self.assertEqual(res_ls["skip_reason"], _bs.SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED)

    def test_spillover_meta_fields_records_skip_telemetry(self):
        fields = _bs.spillover_meta_fields(
            spillover_from="local-basalt",
            spillover_to="qwen4",
            active_at_launch=4,
            cap=4,
            chain_attempted=["qwen4"],
            skipped=["helium"],
            skip_reason=_bs.SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED,
        )
        self.assertEqual(fields["spillover_skipped"], ["helium"])
        self.assertEqual(fields["spillover_skip_reason"], "antigravity_quota_exhausted")


class TestFleetPlannerHeliumSpillover(unittest.TestCase):
    def test_helium_spillover_is_zero_cash_when_antigravity_quota_healthy(self):
        split = _fp.compute_worker_split(
            6,
            basalt_cap=4,
            allow_openrouter_spillover=True,
            spillover_model="helium",
            antigravity_quota_pct=45.0,
        )
        self.assertEqual(split["spillover_model"], "helium")
        self.assertEqual(split["spillover_pups"], 2)
        self.assertEqual(split["spillover_billing_source"], "plan")
        self.assertTrue(split["spillover_uses_antigravity_quota"])
        self.assertEqual(split["spillover_skipped"], [])

        pace = {
            "packs": [
                {
                    "pack_id": "neon",
                    "pack_name": "Neon",
                    "platform": "antigravity",
                    "platform_label": "Antigravity",
                    "is_active": True,
                    "has_quota_cap": True,
                    "exhausted": False,
                    "used_pct": 45.0,
                    "burn_rate_pct_per_day": 10.0,
                    "days_to_reset": 4.0,
                    "pace_status": "sustainable",
                    "recommended_beta_cap": 3,
                }
            ]
        }
        sim = _fp.simulate_fleet_scenario(
            {"beta_count": 3, "pups_per_beta": 2, "bead_count": 12, "basalt_cap": 4},
            pace=pace,
            now_epoch=1_760_000_000.0,
        )
        p1 = sim["pass1_capacity"]
        self.assertEqual(p1["worker_split"]["spillover_model"], "helium")
        self.assertEqual(p1["spillover_billing_source"], "plan")
        self.assertTrue(p1["spillover_uses_antigravity_quota"])
        self.assertEqual(p1["estimated_spillover_usd"], 0.0)

    def test_helium_spillover_falls_through_to_qwen4_when_quota_at_or_above_95_pct(self):
        pace_exhausted = {
            "packs": [
                {
                    "pack_id": "neon",
                    "pack_name": "Neon",
                    "platform": "antigravity",
                    "platform_label": "Antigravity",
                    "is_active": True,
                    "has_quota_cap": True,
                    "exhausted": False,
                    "used_pct": 96.0,
                    "burn_rate_pct_per_day": 15.0,
                    "days_to_reset": 2.0,
                    "pace_status": "overshooting",
                    "recommended_beta_cap": 1,
                }
            ]
        }
        sim = _fp.simulate_fleet_scenario(
            {"beta_count": 3, "pups_per_beta": 2, "bead_count": 12, "basalt_cap": 4},
            pace=pace_exhausted,
            now_epoch=1_760_000_000.0,
        )
        p1 = sim["pass1_capacity"]
        ws = p1["worker_split"]
        self.assertEqual(ws["requested_spillover_model"], "helium")
        self.assertEqual(ws["spillover_model"], "qwen4")
        self.assertEqual(ws["spillover_skipped"], ["helium"])
        self.assertEqual(ws["spillover_skip_reason"], "antigravity_quota_exhausted")
        self.assertEqual(p1["spillover_billing_source"], "openrouter_api")
        self.assertFalse(p1["spillover_uses_antigravity_quota"])
        self.assertEqual(p1["estimated_spillover_usd"], 0.048)

    def test_server_and_ui_and_skill_expose_helium_cleanly(self):
        self.assertIn("antigravity-helium", _srv.ALLOWED_MODELS)
        self.assertEqual(_srv.DEFAULT_MODEL_ALIASES["antigravity-helium"], "Sonnet")
        self.assertTrue(_srv._models_match("antigravity-helium", "gemini-helium-high", "antigravity-helium"))
        self.assertTrue(_srv._models_match("helium", "gemini-helium-medium", "helium"))
        src, lbl = _srv._session_billing_info(
            {"model": "helium", "resolved_model": "gemini-helium-high", "transport": "agy_cli"}
        )
        self.assertEqual((src, lbl), ("plan", "Antigravity Plan"))

        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('<option value="antigravity-helium">', html)
        self.assertIn('<option value="helium" selected>', html)

        skill = (REPO_ROOT / "skills" / "delegate-worker" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("helium", skill)
        self.assertIn("ANTIGRAVITY_SPILLOVER_MAX_PCT", skill)
        self.assertNotIn("C:/code/wolfepack", skill)
        self.assertNotIn("C:\\code\\wolfepack", skill)


if __name__ == "__main__":
    unittest.main()
