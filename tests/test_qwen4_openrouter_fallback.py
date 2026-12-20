#!/usr/bin/env python3
"""Hermetic test suite for the ``qwen4`` OpenRouter default-cloud-fallback rollout.

Covers every surface the ``qwen4`` alias (``OpenRouter/qwen/qwen4-35b-a3b``,
$0.02/$0.15 per 1M, the head of the ``qwen4 -> deepseek -> glm`` cloud
fallback chain) touches:

1. ``providers.py``   — qwen4 registration in ``PROVIDER_MODELS``, alias/route
   resolution, ``DEFAULT_CLOUD_FALLBACK_CHAIN`` / failover / routing-policy
   defaults, builtin pack profiles, the 3-stage ``resolve_execution_route``
   state machine (stage-3 closest-model ordering qwen4 -> deepseek -> glm),
   and ``run_provider_prompt`` dispatch to the CCR adapter.
2. ``ccr_manager.py`` — ``FRONTIER_GEMINI_PACK`` / OpenRouter preset
   membership, route normalization, and isolated temp ``config.sqlite`` round
   trips (``upsert_ccr_provider`` + ``sync_models_to_ccr``) persisting CCR
   Desktop's required schema (``type`` / ``enabled`` / ``capabilities`` /
   ``modelMetadata``) and the ``OpenRouter,qwen/qwen4-35b-a3b`` profile route
   without touching ``claudeCode``.
3. ``recommender.py`` — the curated ``qwen/qwen4-35b-a3b`` record, laptop /
   no-GPU recommendations (qwen4 fronts pup + scout with deepseek/glm as
   alternates) and local-GPU workstation coexistence (Basalt scout, cloud
   qwen4 pup).
4. Surface files     — ``packages/packrun/packrun.ps1``,
   ``skills/delegate-worker/SKILL.md`` and
   ``docs/wiki/Near-100-Uptime-at-Low-Cost.md``.

Hermeticity: every test runs inside ``Qwen4IsolationCase`` which redirects
``pathlib.Path.home`` into a ``TemporaryDirectory`` and neutralizes Basalt /
proxy / API-key env vars. Routing calls pass explicit ``ccr_status`` /
``local_status`` / ``native_status`` and mock ``_find_ccr_wrapper`` and
``_run_ccr_turn`` (no subprocess ever spawns); CCR writes target a
``tempfile.TemporaryDirectory`` SQLite DB via an explicit ``db_path``
(``probe_gateway=False`` keeps them offline); recommender calls pass
``ccr_paths=[]``, ``refresh_remote=False`` and a patched ``_DEFAULT_CACHE_PATH``.
Nothing touches ``~/.claude``, ``~/.wolfepack``, ``%APPDATA%/claude-code-router``
or the network.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
PACKRUN_PS1_PATH = ROOT / "packages" / "packrun" / "packrun.ps1"
DELEGATE_WORKER_SKILL_PATH = ROOT / "skills" / "delegate-worker" / "SKILL.md"
UPTIME_WIKI_PATH = ROOT / "docs" / "wiki" / "Near-100-Uptime-at-Low-Cost.md"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import ccr_manager as _ccr  # noqa: E402
import providers as _providers  # noqa: E402
import recommender as _recommender  # noqa: E402

_QWEN_ROUTE = "OpenRouter/qwen/qwen4-35b-a3b"
_DEEPSEEK_ROUTE = "OpenRouter/deepseek/deepseek-v4.1-flash"
_GLM_ROUTE = "OpenRouter/z-ai/glm-5.3-flash"
_GLM_PRO_ROUTE = "OpenRouter/z-ai/glm-5.4"
_QWEN_SLUG = "qwen/qwen4-35b-a3b"
_DEEPSEEK_SLUG = "deepseek/deepseek-v4.1-flash"
_GLM_SLUG = "z-ai/glm-5.3-flash"
# The CCR-side model list for the full fallback chain, in priority order.
_CHAIN_MODELS = [_QWEN_SLUG, _DEEPSEEK_SLUG, _GLM_SLUG]
_NATIVE_STATUS_STUB = {"claude": {}, "agy": {}, "codex": {}}
_OR_KEY = "sk-or-HERMETIC-123"


def _local_status_down():
    """Local GPU stub: both runtimes down, so only cloud routes can be picked."""
    return {
        "local-basalt": {"available": False, "detail": "stub (down)"},
        "local-vllm": {"available": False, "detail": "stub (down)"},
    }


def _ccr_status_with_models(models):
    """A fake CCR status: gateway running, OpenRouter configured with a key."""
    return {
        "gateway": {"enabled": True, "host": "127.0.0.1", "port": 3456, "running": True},
        "providers": [{"name": "OpenRouter", "has_key": True, "models": list(models)}],
        "profiles": [],
    }


def _make_temp_ccr_db(tmp_dir, initial_cfg=None, name="config.sqlite"):
    """Create a throwaway CCR ``config.sqlite`` with the real ``app_config`` schema."""
    db_path = pathlib.Path(tmp_dir) / name
    if initial_cfg is None:
        initial_cfg = {
            "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
            "Providers": [],
            "profile": {},
        }
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE app_config (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO app_config (key, value_json, updated_at) VALUES ('default', ?, NULL)",
            (json.dumps(initial_cfg),),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _read_raw_cfg(db_path) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT value_json FROM app_config WHERE key = 'default'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] is not None
    return json.loads(row[0])


def _find_provider(cfg, name):
    needle = str(name).strip().lower()
    for provider in cfg.get("Providers") or []:
        if isinstance(provider, dict) and str(provider.get("name") or "").strip().lower() == needle:
            return provider
    return None


def _caps_by_type(caps):
    return {str(c.get("type")): c for c in caps if isinstance(c, dict)}


class Qwen4IsolationCase(unittest.TestCase):
    """Redirects Path.home() into a temp dir and neutralizes Basalt/proxy/API-key env."""

    def setUp(self):
        self._home_tmp = tempfile.TemporaryDirectory(prefix="qwen4-fallback-test-home-")
        self.addCleanup(self._home_tmp.cleanup)
        self._home_patch = mock.patch.object(
            pathlib.Path, "home", staticmethod(lambda: pathlib.Path(self._home_tmp.name))
        )
        self._home_patch.start()
        self.addCleanup(self._home_patch.stop)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_BASALT_URL": "",
                "BASALT_URL": "",
                "ANTHROPIC_API_KEY": "",
                "OPENROUTER_API_KEY": "",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "http_proxy": "",
                "https_proxy": "",
                "all_proxy": "",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def assert_home_untouched(self):
        """Assert the redirected fake home holds zero files (zero real-home writes)."""
        created = [p for p in pathlib.Path(self._home_tmp.name).rglob("*") if p.is_file()]
        self.assertEqual(created, [], f"tests must never write under home; found: {created}")


# ---------------------------------------------------------------------------
# 1. Provider registration & fallback-chain defaults (providers.py)
# ---------------------------------------------------------------------------
class TestProviderRegistration(Qwen4IsolationCase):
    def test_qwen4_provider_model_metadata(self):
        meta = _providers.PROVIDER_MODELS["qwen4"]
        self.assertEqual(meta["id"], "qwen4")
        self.assertEqual(meta["label"], "Qwen4 35B-A3B (OpenRouter)")
        self.assertEqual(meta["provider_id"], "openrouter")
        self.assertEqual(meta["family"], "qwen")
        self.assertEqual(meta["openrouter_model"], _QWEN_ROUTE)
        self.assertEqual(meta["context_window"], 262_144)
        self.assertEqual(meta["input_per_m"], 0.02)
        self.assertEqual(meta["output_per_m"], 0.15)
        self.assertFalse(meta["is_local"])
        self.assertFalse(meta["is_subscription"])
        self.assert_home_untouched()

    def test_is_supported_model_id_accepts_qwen4_ids(self):
        for model in ("qwen4", _QWEN_ROUTE):
            with self.subTest(model=model):
                self.assertTrue(_providers.is_supported_model_id(model))
        for junk in ("", None, 123, "qwen4/", "not-a-model"):
            with self.subTest(model=junk):
                self.assertFalse(_providers.is_supported_model_id(junk))
        self.assert_home_untouched()

    def test_provider_for_model_resolves_qwen4_ids(self):
        self.assertEqual(_providers.provider_for_model("qwen4"), "openrouter")
        self.assertEqual(_providers.provider_for_model(_QWEN_ROUTE), "openrouter")
        self.assertEqual(_providers.provider_for_model(_QWEN_SLUG), "openrouter")
        # Contrast: the local runtimes stay on their own provider ids.
        self.assertEqual(_providers.provider_for_model("local-basalt"), "local-basalt")
        self.assertEqual(_providers.provider_for_model("local-vllm"), "local-vllm")
        self.assert_home_untouched()

    def test_default_cloud_fallback_chain_constant(self):
        self.assertEqual(
            _providers.DEFAULT_CLOUD_FALLBACK_CHAIN, ("qwen4", "deepseek", "glm")
        )
        self.assert_home_untouched()

    def test_get_cloud_fallback_chain_returns_qwen4_first(self):
        chain = _providers.get_cloud_fallback_chain()
        self.assertIsInstance(chain, list)
        self.assertEqual(chain, ["qwen4", "deepseek", "glm"])
        # A fresh list per call: mutating the result never poisons the default.
        chain.append("mutated")
        self.assertEqual(
            _providers.get_cloud_fallback_chain(), ["qwen4", "deepseek", "glm"]
        )
        self.assert_home_untouched()

    def test_closest_model_order_fronts_qwen4_route(self):
        order = _providers.DEFAULT_ROUTING_POLICY["closest_model_order"]
        self.assertEqual(order[0], _QWEN_ROUTE)
        self.assertLess(order.index(_QWEN_ROUTE), order.index(_DEEPSEEK_ROUTE))
        self.assertLess(order.index(_DEEPSEEK_ROUTE), order.index(_GLM_ROUTE))
        self.assertLess(order.index(_QWEN_ROUTE), order.index(_GLM_PRO_ROUTE))
        self.assert_home_untouched()

    def test_failover_policy_defaults_to_qwen4(self):
        self.assertEqual(_providers.DEFAULT_FAILOVER_POLICY["api_fallback_model"], "qwen4")
        self.assertEqual(
            _providers.DEFAULT_FAILOVER_POLICY["cloud_fallback_chain"],
            ["qwen4", "deepseek", "glm"],
        )
        self.assert_home_untouched()

    def test_resolve_failover_model_claude_maps_to_qwen4(self):
        # Explicit state keeps this read-only: no profiles.json is seeded anywhere.
        state = {"profiles": copy.deepcopy(_providers.DEFAULT_PROFILES)}
        self.assertEqual(_providers.resolve_failover_model("claude", state=state), "qwen4")
        self.assert_home_untouched()

    def test_default_profiles_use_qwen4_for_pup(self):
        by_id = {p["id"]: p for p in _providers.DEFAULT_PROFILES}
        self.assertIn("claude", by_id)
        self.assertIn("hybrid", by_id)
        self.assertEqual(by_id["claude"]["slots"]["pup"], "qwen4")
        self.assertEqual(by_id["hybrid"]["slots"]["pup"], "qwen4")
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 2. 3-stage routing state machine: qwen4 -> deepseek -> glm ordering
# ---------------------------------------------------------------------------
class TestExecutionRouteFallback(Qwen4IsolationCase):
    def _route(self, model, ccr_models):
        with mock.patch.object(_providers, "_find_ccr_wrapper", return_value="ccr"):
            return _providers.resolve_execution_route(
                model,
                ccr_status=_ccr_status_with_models(ccr_models),
                local_status=_local_status_down(),
                native_status=dict(_NATIVE_STATUS_STUB),
            )

    def test_stage3_prefers_qwen4_when_chain_models_present(self):
        route = self._route("OpenRouter/custom/unavailable", _CHAIN_MODELS)
        self.assertFalse(route["blocked"])
        self.assertEqual(route["resolved_route"], _QWEN_ROUTE)
        self.assertEqual(route["transport"], "openrouter_ccr")
        self.assertEqual(route["billing_source"], "openrouter_api")
        self.assertEqual(route["fallback_level"], 2)
        self.assertIn("Closest working model: " + _QWEN_ROUTE, route["warning"])
        stages = [(s["stage"], s["status"]) for s in route["steps"]]
        self.assertIn((3, "selected"), stages)
        self.assert_home_untouched()

    def test_stage3_skips_qwen4_when_absent_and_uses_deepseek(self):
        route = self._route("OpenRouter/custom/unavailable", [_DEEPSEEK_SLUG, _GLM_SLUG])
        self.assertFalse(route["blocked"])
        self.assertEqual(route["resolved_route"], _DEEPSEEK_ROUTE)
        self.assertEqual(route["transport"], "openrouter_ccr")
        self.assertEqual(route["fallback_level"], 2)
        stages = [(s["stage"], s["status"]) for s in route["steps"]]
        self.assertIn((3, "selected"), stages)
        self.assert_home_untouched()

    def test_stage3_uses_glm_when_qwen4_and_deepseek_absent(self):
        route = self._route("OpenRouter/custom/unavailable", [_GLM_SLUG])
        self.assertFalse(route["blocked"])
        self.assertEqual(route["resolved_route"], _GLM_ROUTE)
        self.assertEqual(route["transport"], "openrouter_ccr")
        self.assertEqual(route["fallback_level"], 2)
        stages = [(s["stage"], s["status"]) for s in route["steps"]]
        self.assertIn((3, "selected"), stages)
        self.assert_home_untouched()

    def test_none_model_defaults_to_qwen4_route(self):
        route = self._route(None, [_QWEN_SLUG])
        self.assertFalse(route["blocked"])
        # A None request defaults to the qwen4 alias; effective_model keeps the
        # alias while resolved_route carries the full OpenRouter route.
        self.assertEqual(route["requested_model"], "qwen4")
        self.assertEqual(route["effective_model"], "qwen4")
        self.assertEqual(route["resolved_route"], _QWEN_ROUTE)
        self.assertEqual(route["transport"], "openrouter_ccr")
        self.assertEqual(route["billing_source"], "openrouter_api")
        self.assertEqual(route["fallback_level"], 0)
        self.assertFalse(route["requires_confirmation"])
        self.assertEqual([(s["stage"], s["status"]) for s in route["steps"]], [(1, "selected")])
        self.assert_home_untouched()

    def test_explicit_qwen4_routes_directly_to_openrouter(self):
        route = self._route("qwen4", [_QWEN_SLUG])
        self.assertFalse(route["blocked"])
        self.assertEqual(route["requested_model"], "qwen4")
        self.assertEqual(route["resolved_route"], _QWEN_ROUTE)
        self.assertEqual(route["transport"], "openrouter_ccr")
        self.assertEqual(route["billing_source"], "openrouter_api")
        self.assertEqual(route["fallback_level"], 0)
        self.assert_home_untouched()

    def test_qwen4_request_falls_through_when_route_missing(self):
        # CCR is up but does not carry the qwen4 model: the exact-model stage
        # fails and stage 3 walks the chain to deepseek.
        route = self._route("qwen4", [_DEEPSEEK_SLUG, _GLM_SLUG])
        self.assertFalse(route["blocked"])
        self.assertEqual(route["requested_model"], "qwen4")
        self.assertEqual(route["resolved_route"], _DEEPSEEK_ROUTE)
        self.assertEqual(route["fallback_level"], 2)
        self.assertEqual(
            [(s["stage"], s["status"]) for s in route["steps"]],
            [(1, "failed"), (3, "selected")],
        )
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 3. Single-turn dispatch: run_provider_prompt("qwen4", ...)
# ---------------------------------------------------------------------------
class TestRunProviderPrompt(Qwen4IsolationCase):
    def test_run_provider_prompt_qwen4_calls_ccr_with_openrouter_route(self):
        fake_proc = SimpleNamespace(stdout="qwen4-hermetic-ok", stderr="", returncode=0)
        with tempfile.TemporaryDirectory(prefix="qwen4-prompt-") as tmp:
            # _run_ccr_turn is mocked: no subprocess ever spawns.
            with mock.patch.object(
                _providers, "_run_ccr_turn", return_value=(fake_proc, None)
            ) as m_ccr:
                result = _providers.run_provider_prompt(
                    "qwen4",
                    "Reply with ok.",
                    cwd=tmp,
                    effort="",
                    permission_mode="acceptEdits",
                    timeout=30,
                )
        self.assertEqual(m_ccr.call_count, 1)
        self.assertEqual(m_ccr.call_args.args[0], _QWEN_ROUTE)
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "qwen4-hermetic-ok")
        self.assertEqual(result["model"], "qwen4")
        self.assertEqual(result["transport"], "ccr")
        self.assertIsNone(result["error"])
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 4. CCR schema inclusion & routing (isolated temp SQLite DB)
# ---------------------------------------------------------------------------
class TestCcrSchemaAndRouting(Qwen4IsolationCase):
    def test_frontier_pack_and_openrouter_preset_include_qwen4(self):
        pack = _ccr.FRONTIER_GEMINI_PACK
        self.assertIn(_QWEN_SLUG, pack)
        # The first three pack entries are the default cloud fallback chain.
        self.assertEqual(pack[:3], [_QWEN_SLUG, _DEEPSEEK_SLUG, _GLM_SLUG])
        preset = _ccr.PROVIDER_PRESETS["openrouter"]
        self.assertEqual(preset["name"], "OpenRouter")
        self.assertIn(_QWEN_SLUG, preset["default_models"])
        self.assertIs(preset["requires_key"], True)
        self.assert_home_untouched()

    def test_normalize_route_to_provider_model_qwen4(self):
        expected = ("OpenRouter", _QWEN_SLUG)
        self.assertEqual(_ccr.normalize_route_to_provider_model("qwen4"), expected)
        self.assertEqual(_ccr.normalize_route_to_provider_model(_QWEN_ROUTE), expected)
        # Chain companions resolve consistently.
        self.assertEqual(
            _ccr.normalize_route_to_provider_model("deepseek"),
            ("OpenRouter", _DEEPSEEK_SLUG),
        )
        self.assertEqual(
            _ccr.normalize_route_to_provider_model("glm"),
            ("OpenRouter", _GLM_SLUG),
        )
        self.assert_home_untouched()

    def test_upsert_openrouter_persists_qwen4_and_ccr_schema(self):
        with tempfile.TemporaryDirectory(prefix="qwen4-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            up = _ccr.upsert_ccr_provider(
                {
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": _OR_KEY,
                    "models": _ccr.PROVIDER_PRESETS["openrouter"]["default_models"],
                },
                db_path=str(db_path),
            )
            self.assertTrue(up["ok"])
            self.assertTrue(up["created"])

            # Sanitized return: qwen4 present, schema present, api_key never leaked.
            prov = up["provider"]
            self.assertNotIn("api_key", prov)
            self.assertTrue(prov["has_key"])
            self.assertNotIn(_OR_KEY, json.dumps(up))
            self.assertIn(_QWEN_SLUG, prov["models"])
            self.assertEqual(prov["type"], "openai_chat_completions")
            self.assertIs(prov["enabled"], True)
            caps = _caps_by_type(prov["capabilities"])
            self.assertEqual(set(caps), {"openai_chat_completions", "anthropic_messages"})
            self.assertEqual(
                caps["openai_chat_completions"]["endpoint"],
                "https://openrouter.ai/api/v1/chat/completions",
            )
            self.assertEqual(caps["anthropic_messages"]["baseUrl"], "https://openrouter.ai/api")
            self.assertEqual(
                caps["anthropic_messages"]["endpoint"],
                "https://openrouter.ai/api/v1/messages",
            )
            self.assertIsInstance(prov["modelMetadata"], dict)

            # The raw temp SQLite row carries qwen4 + the required CCR schema.
            raw = _find_provider(_read_raw_cfg(db_path), "OpenRouter")
            self.assertIsNotNone(raw, "OpenRouter provider missing from temp DB")
            self.assertIn(_QWEN_SLUG, raw["models"])
            self.assertEqual(raw["api_key"], _OR_KEY)  # persisted, never returned
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)
            self.assertEqual(
                set(_caps_by_type(raw["capabilities"])),
                {"openai_chat_completions", "anthropic_messages"},
            )
            self.assertIsInstance(raw["modelMetadata"], dict)

            self.assertTrue(pathlib.Path(up["backup_path"]).is_file())
            status = up["status"]
            self.assertTrue(status["installed"])
            # probe_gateway=False keeps this fully offline.
            self.assertFalse(status["gateway"]["running"])
        self.assert_home_untouched()

    def test_sync_qwen4_writes_isolated_profile_without_claudecode(self):
        with tempfile.TemporaryDirectory(prefix="qwen4-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": _OR_KEY,
                    "models": _ccr.PROVIDER_PRESETS["openrouter"]["default_models"],
                },
                db_path=str(db_path),
            )
            sync = _ccr.sync_models_to_ccr(
                ["qwen4"],
                profile_slots={"pup": "qwen4"},
                db_path=str(db_path),
            )
            self.assertTrue(sync["ok"])
            self.assertEqual(sync["updated_profile"], "wolfeden-ccr")
            # The qwen4 route was already registered by the preset upsert: idempotent.
            self.assertEqual(sync["added_models"], [])
            self.assertTrue(sync["status"]["installed"])

            cfg = _read_raw_cfg(db_path)
            # The isolated CCR profile carries the qwen4 route ...
            self.assertNotIn("claudeCode", cfg["profile"])
            profiles = cfg["profile"]["profiles"]
            self.assertEqual(len(profiles), 1)
            prof = profiles[0]
            self.assertEqual(prof["id"], "wolfeden-ccr")
            self.assertEqual(prof["scope"], "ccr")
            self.assertEqual(prof["model"], f"OpenRouter,{_QWEN_SLUG}")
            self.assertEqual(prof["sonnetModel"], f"OpenRouter,{_QWEN_SLUG}")
        self.assert_home_untouched()

    def test_sync_adds_qwen4_route_to_provider_missing_it(self):
        with tempfile.TemporaryDirectory(prefix="qwen4-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": _OR_KEY,
                    "models": [_DEEPSEEK_SLUG],
                },
                db_path=str(db_path),
            )
            sync = _ccr.sync_models_to_ccr(["qwen4"], db_path=str(db_path))
            self.assertTrue(sync["ok"])
            self.assertEqual(sync["added_models"], [f"OpenRouter/{_QWEN_SLUG}"])
            raw = _find_provider(_read_raw_cfg(db_path), "OpenRouter")
            self.assertIn(_QWEN_SLUG, raw["models"])
            # Schema fields were backfilled on the provider row by the sync.
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)
            self.assertEqual(
                set(_caps_by_type(raw["capabilities"])),
                {"openai_chat_completions", "anthropic_messages"},
            )
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 5. Recommender: laptop/no-GPU qwen4 defaults & workstation coexistence
# ---------------------------------------------------------------------------
class TestRecommender(Qwen4IsolationCase):
    def test_curated_catalog_qwen4_record(self):
        with tempfile.TemporaryDirectory(prefix="qwen4-rec-") as tmp:
            missing_cache = pathlib.Path(tmp) / "no-openrouter-cache.json"
            with mock.patch.object(_recommender, "_DEFAULT_CACHE_PATH", missing_cache):
                catalog = _recommender.load_model_catalog(
                    refresh_remote=False, ccr_paths=[], cache_path=str(missing_cache)
                )
        matches = [m for m in catalog["models"] if m["id"] == _QWEN_SLUG]
        self.assertEqual(len(matches), 1, "curated catalog must contain exactly one qwen4 record")
        qwen = matches[0]
        self.assertEqual(qwen["route_key"], "qwen4")
        self.assertEqual(qwen["input_per_m"], 0.02)
        self.assertEqual(qwen["output_per_m"], 0.15)
        self.assertFalse(qwen["is_local"])
        self.assertEqual(qwen["display_name"], "Qwen4 35B-A3B (OpenRouter)")
        self.assertEqual(qwen["openrouter_model"], _QWEN_SLUG)
        self.assert_home_untouched()

    def test_laptop_no_gpu_recommends_qwen4_for_pup_and_scout(self):
        laptop = {"vram_gb": 0, "ram_gb": 16}
        with tempfile.TemporaryDirectory(prefix="qwen4-rec-") as tmp:
            missing_cache = pathlib.Path(tmp) / "no-openrouter-cache.json"
            with mock.patch.object(_recommender, "_DEFAULT_CACHE_PATH", missing_cache):
                for preferred in ("auto", "claude", "openrouter"):
                    with self.subTest(preferred_cloud=preferred):
                        result = _recommender.recommend_pack_config(
                            workload="medium",
                            budget_amount=50.0,
                            budget_period="monthly",
                            preferred_cloud=preferred,
                            hardware=laptop,
                            refresh_remote=False,
                            ccr_paths=[],
                        )
                        slots = result["recommended_profile"]["slots"]
                        self.assertEqual(slots["pup"], "qwen4")
                        self.assertEqual(slots["scout"], "qwen4")
                        self.assertEqual(
                            result["cloud_fallback_chain"], ["qwen4", "deepseek", "glm"]
                        )
                        self.assertEqual(result["hardware"]["tier"], "cpu_only")
                        self.assertEqual(result["local_runtime"], "none")

                        # deepseek / glm stay reachable as alternates for the
                        # worker roles (the claude preference lets Anthropic
                        # family models occupy the pup alternates, so check the
                        # union of pup + scout alternates there).
                        pup_alts = {
                            a["route_key"]
                            for a in result["role_breakdown"]["pup"]["alternatives"]
                        }
                        scout_alts = {
                            a["route_key"]
                            for a in result["role_breakdown"]["scout"]["alternatives"]
                        }
                        if preferred == "claude":
                            union = pup_alts | scout_alts
                            self.assertIn("deepseek", union)
                            self.assertIn("glm", union)
                        else:
                            for alts in (pup_alts, scout_alts):
                                self.assertIn("deepseek", alts)
                                self.assertIn("glm", alts)

                        self.assertTrue(
                            any("qwen4" in tip for tip in result["setup_tips"]),
                            "laptop setup tips must name the qwen4 cloud fallback",
                        )
        self.assert_home_untouched()

    def test_workstation_keeps_basalt_scout_and_qwen4_pup(self):
        workstation = {
            "vram_gb": 32,
            "ram_gb": 64,
            "local_runtimes": {"basalt": True, "vllm": True},
        }
        with tempfile.TemporaryDirectory(prefix="qwen4-rec-") as tmp:
            missing_cache = pathlib.Path(tmp) / "no-openrouter-cache.json"
            with mock.patch.object(_recommender, "_DEFAULT_CACHE_PATH", missing_cache):
                result = _recommender.recommend_pack_config(
                    workload="medium",
                    budget_amount=50.0,
                    budget_period="monthly",
                    preferred_cloud="auto",
                    hardware=workstation,
                    refresh_remote=False,
                    ccr_paths=[],
                )
        slots = result["recommended_profile"]["slots"]
        # Local GPU still wins the $0 scout seat; the cloud pup seat stays qwen4.
        self.assertEqual(slots["scout"], "local-basalt")
        self.assertEqual(slots["pup"], "qwen4")
        self.assertEqual(result["local_runtime"], "basalt")
        self.assertEqual(result["hardware"]["tier"], "workstation")
        self.assertEqual(result["cloud_fallback_chain"], ["qwen4", "deepseek", "glm"])
        scout = result["role_breakdown"]["scout"]
        pup = result["role_breakdown"]["pup"]
        self.assertTrue(scout["is_local"])
        self.assertFalse(pup["is_local"])
        self.assertEqual(pup["input_per_m"], 0.02)
        self.assertEqual(pup["output_per_m"], 0.15)
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 6. Surface files: packrun.ps1, delegate-worker skill, uptime wiki
# ---------------------------------------------------------------------------
class TestSurfaceFiles(Qwen4IsolationCase):
    def test_packrun_ps1_defaults_and_maps_qwen4(self):
        self.assertTrue(PACKRUN_PS1_PATH.is_file())
        raw = PACKRUN_PS1_PATH.read_bytes()
        self.assertNotIn(b"\r", raw, "packrun.ps1 must use LF line endings")
        # packrun.ps1 intentionally carries a UTF-8 BOM: PowerShell 5.1 needs
        # it to read the em-dashes correctly, so decode with utf-8-sig.
        self.assertTrue(
            raw.startswith(b"\xef\xbb\xbf"),
            "packrun.ps1 intentionally carries a UTF-8 BOM (PowerShell 5.1 em-dashes)",
        )
        text = raw.decode("utf-8-sig")
        # qwen4 is accepted by the -Model ValidatePattern and is the default model.
        self.assertRegex(text, r"\[ValidatePattern\('\^\((?:[^')]*\|)?qwen4\|")
        self.assertIn('[string]$Model = "qwen4"', text)
        # The alias map resolves qwen4 onto its OpenRouter route.
        self.assertRegex(text, r'"qwen4"\s+=\s+"OpenRouter/qwen/qwen4-35b-a3b"')
        # Unknown build models are forced onto the cloud fallback chain.
        self.assertIn('$Model -notin @("qwen4", "deepseek", "glm")', text)
        self.assertIn("qwen4 -> deepseek -> glm", text)
        self.assert_home_untouched()

    def test_delegate_worker_skill_documents_qwen4_fallback(self):
        self.assertTrue(DELEGATE_WORKER_SKILL_PATH.is_file())
        raw = DELEGATE_WORKER_SKILL_PATH.read_bytes()
        self.assertNotIn(b"\r", raw, "SKILL.md must use LF line endings")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not carry a UTF-8 BOM")
        text = raw.decode("utf-8")
        for needle in (
            "qwen4",
            _QWEN_ROUTE,
            "$0.02",
            "$0.15",
            "deepseek",
            "glm",
            "qwen4 -> deepseek -> glm",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assert_home_untouched()

    def test_uptime_wiki_documents_qwen4_fallback(self):
        self.assertTrue(UPTIME_WIKI_PATH.is_file())
        raw = UPTIME_WIKI_PATH.read_bytes()
        self.assertNotIn(b"\r", raw, "wiki page must use LF line endings")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "wiki page must not carry a UTF-8 BOM")
        text = raw.decode("utf-8")
        self.assertIn("## Don't Have an RTX 5090 Yet? No Problem", text)
        for needle in (
            "qwen4",
            _QWEN_SLUG,
            "$0.02",
            "$0.15",
            "DeepSeek",
            "GLM",
            "qwen4 -> deepseek -> glm",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assert_home_untouched()


if __name__ == "__main__":
    unittest.main()