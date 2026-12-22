#!/usr/bin/env python3
"""Hermetic suite: Ollama removal + CCR Desktop provider-schema writes.

Two classes:

1. ``TestOllamaCompletelyRemoved`` — proves ``local-qwen`` / ``ollama/*`` are gone
   from every registry (``providers.PROVIDER_ORDER`` / ``PROVIDER_LABELS`` /
   ``PROVIDER_MODELS``, ``DEFAULT_ROUTING_POLICY``, ``server.ALLOWED_MODELS`` /
   ``DEFAULT_MODEL_ALIASES`` / ``_HARNESS_MODEL_MAP``, ``ccr_manager.PROVIDER_PRESETS``
   and ``_SHORTHAND_ROUTES``), that run-model validation rejects them, that
   ``resolve_execution_route`` hard-blocks them (never falling through to
   OpenRouter), that local fallback order is Basalt → vLLM → blocked only, that
   the ``fallback_local`` policy prefers Basalt then vLLM, that
   ``detect_hardware`` reports only ``basalt``/``vllm`` runtimes, and that
   ``recommend_pack_config`` prefers Basalt for local slots with zero Ollama
   traces in curated records or recommended slots.

2. ``TestCCRProviderSchemaWrites`` — proves every automated CCR provider write
   (``upsert_ccr_provider`` / ``sync_models_to_ccr``) persists CCR Desktop's
   required ``type`` / ``enabled`` / ``capabilities`` / ``modelMetadata`` fields
   into a temp SQLite ``app_config`` row, backfills legacy providers, preserves
   custom per-model metadata, rebuilds capabilities on URL change, honours
   explicit overrides, rolls back uncorrupting the DB on invalid input, and that
   ``get_ccr_status`` exposes the schema fields while never exposing ``api_key``.

Hermeticity: every CCR write targets a ``tempfile.TemporaryDirectory`` SQLite DB
via an explicit ``db_path`` — the live ``~/.claude`` and
``%APPDATA%/claude-code-router/config.sqlite`` are never opened. ``Path.home``
is redirected, Basalt/proxy env vars are neutralized, no CLI probe or network
probe runs (``native_status``/``ccr_status``/``local_status`` are passed in,
``_find_ccr_wrapper`` is mocked, ``probe_gateway=False``, the recommender cache
is patched to a missing temp file and ``ccr_paths=[]``).
"""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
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
import server as _server  # noqa: E402

_BASALT_ROUTE = "basalt/qwen4-35b-a3b"
_VLLM_ROUTE = "vLLM/qwen4-35b-a3b"
_NATIVE_STATUS_STUB = {"claude": {}, "agy": {}, "codex": {}}
_FORBIDDEN_TOKENS = ("local-qwen", "ollama")
_OR_KEY = "sk-or-HERMETIC-123"


def _local_status(basalt=False, vllm=False, detail="stub"):
    return {
        "local-basalt": {"available": basalt, "detail": detail if basalt else f"{detail} (down)"},
        "local-vllm": {"available": vllm, "detail": detail if vllm else f"{detail} (down)"},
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


def _read_raw_json(db_path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT value_json FROM app_config WHERE key = 'default'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] is not None
    return row[0]


def _read_raw_cfg(db_path) -> dict:
    return json.loads(_read_raw_json(db_path))


def _find_provider(cfg, name):
    needle = str(name).strip().lower()
    for provider in cfg.get("Providers") or []:
        if isinstance(provider, dict) and str(provider.get("name") or "").strip().lower() == needle:
            return provider
    return None


def _caps_by_type(caps):
    return {str(c.get("type")): c for c in caps if isinstance(c, dict)}


class IsolationCase(unittest.TestCase):
    """Redirects Path.home() into a temp dir and neutralizes Basalt/proxy env."""

    def setUp(self):
        self._home_tmp = tempfile.TemporaryDirectory(prefix="no-ollama-test-home-")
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

    def assert_no_forbidden_tokens(self, obj, label):
        dump = json.dumps(obj, default=str).lower()
        for token in _FORBIDDEN_TOKENS:
            self.assertNotIn(token, dump, f"{label} must not mention {token!r}")


# ---------------------------------------------------------------------------
# 1. Ollama (local-qwen) is completely removed
# ---------------------------------------------------------------------------
class TestOllamaCompletelyRemoved(IsolationCase):
    def _route(self, model, local_status, **kwargs):
        kwargs.setdefault("routing_policy", {})
        kwargs.setdefault("ccr_status", {})
        kwargs.setdefault("local_status", local_status)
        kwargs.setdefault("native_status", dict(_NATIVE_STATUS_STUB))
        return _providers.resolve_execution_route(model, **kwargs)

    def test_provider_registries_have_no_ollama_entries(self):
        self.assertNotIn("local-qwen", _providers.PROVIDER_ORDER)
        self.assertEqual(
            list(_providers.PROVIDER_ORDER),
            ["claude", "antigravity", "codex", "openrouter", "local-basalt", "local-vllm"],
        )
        self.assertEqual(
            sorted(_providers.PROVIDER_LABELS),
            ["antigravity", "claude", "codex", "local-basalt", "local-vllm", "openrouter"],
        )
        self.assert_no_forbidden_tokens(_providers.PROVIDER_ORDER, "PROVIDER_ORDER")
        self.assert_no_forbidden_tokens(_providers.PROVIDER_LABELS, "PROVIDER_LABELS")
        self.assert_no_forbidden_tokens(_providers.PROVIDER_MODELS, "PROVIDER_MODELS")

    def test_closest_model_order_local_entries_are_basalt_and_vllm_only(self):
        order = _providers.DEFAULT_ROUTING_POLICY["closest_model_order"]
        local_entries = [c for c in order if not str(c).startswith("OpenRouter/")]
        self.assertEqual(local_entries, [_BASALT_ROUTE, _VLLM_ROUTE])
        self.assert_no_forbidden_tokens(_providers.DEFAULT_ROUTING_POLICY, "DEFAULT_ROUTING_POLICY")

    def test_run_model_validation_rejects_ollama_accepts_basalt_vllm(self):
        accepted = ("local-basalt", "local-vllm", _BASALT_ROUTE, _VLLM_ROUTE, "Qwen4-35B-A3B-NVFP4")
        rejected = (
            "local-qwen",
            "ollama/qwen4:35b-a3b",
            "ollama/qwen3:14b",
            "ollama/",
            "OLLAMA/qwen4:35b-a3b",
            None,
            42,
        )
        for model in accepted:
            with self.subTest(model=model):
                self.assertTrue(_providers.is_supported_model_id(model))
                self.assertTrue(_server._is_valid_run_model(model))
        for model in rejected:
            with self.subTest(model=model):
                self.assertFalse(_providers.is_supported_model_id(model))
                self.assertFalse(_server._is_valid_run_model(model))

    def test_server_model_maps_have_no_ollama(self):
        self.assertNotIn("local-qwen", _server.ALLOWED_MODELS)
        self.assertIn("local-basalt", _server.ALLOWED_MODELS)
        self.assertIn("local-vllm", _server.ALLOWED_MODELS)
        self.assertNotIn("local-qwen", _server.DEFAULT_MODEL_ALIASES)
        self.assertNotIn("local-qwen", _server._HARNESS_MODEL_MAP)
        self.assertEqual(_server._HARNESS_MODEL_MAP["local-basalt"], _BASALT_ROUTE)
        self.assertEqual(_server._HARNESS_MODEL_MAP["local-vllm"], _VLLM_ROUTE)
        self.assertEqual(_server.DEFAULT_MODEL_ALIASES["local-basalt"], "Haiku")
        self.assertEqual(
            _providers.PROVIDER_MODELS["local-basalt"]["openrouter_model"], _BASALT_ROUTE
        )
        self.assertEqual(
            _providers.PROVIDER_MODELS["local-vllm"]["openrouter_model"], _VLLM_ROUTE
        )
        for name, obj in (
            ("ALLOWED_MODELS", _server.ALLOWED_MODELS),
            ("DEFAULT_MODEL_ALIASES", _server.DEFAULT_MODEL_ALIASES),
            ("_HARNESS_MODEL_MAP", _server._HARNESS_MODEL_MAP),
        ):
            with self.subTest(name=name):
                self.assert_no_forbidden_tokens(obj, f"server.{name}")

    def test_routing_blocks_ollama_and_never_routes_to_openrouter(self):
        # Both GPU servers are UP here: Ollama routes must still be blocked,
        # never silently re-routed to OpenRouter or a local runtime.
        loc = _local_status(basalt=True, vllm=True)
        for model in ("local-qwen", "ollama/qwen4:35b-a3b", "ollama/qwen3:14b"):
            with self.subTest(model=model):
                route = self._route(model, loc)
                self.assertTrue(route["blocked"])
                self.assertEqual(route["transport"], "blocked")
                self.assertEqual(route["billing_source"], "blocked")
                self.assertEqual(route["billing_label"], "Blocked")
                self.assertEqual(route["resolved_route"], model)
                self.assertEqual(route["effective_model"], model)
                self.assertIn("no longer supported", route["reason"])
                self.assertEqual(route["steps"][0]["status"], "blocked")

    def test_local_fallback_order_basalt_vllm_blocked_only(self):
        # Basalt down + vLLM up -> local-basalt falls back to local-vllm.
        route = self._route("local-basalt", _local_status(basalt=False, vllm=True))
        self.assertFalse(route["blocked"])
        self.assertEqual(route["effective_model"], "local-vllm")
        self.assertEqual(route["resolved_route"], "local-vllm")
        self.assertEqual(route["transport"], "local_http")
        self.assertEqual(route["billing_source"], "local")
        self.assertEqual(route["fallback_level"], 2)
        self.assertIn("fell back to local-vllm", route["warning"])

        # vLLM down + Basalt up -> local-vllm falls back to local-basalt.
        route = self._route("local-vllm", _local_status(basalt=True, vllm=False))
        self.assertFalse(route["blocked"])
        self.assertEqual(route["effective_model"], "local-basalt")
        self.assertEqual(route["billing_label"], "Local Basalt ($0)")

        # Both up -> the request is served directly at fallback level 0.
        route = self._route("local-basalt", _local_status(basalt=True, vllm=True))
        self.assertFalse(route["blocked"])
        self.assertEqual(route["effective_model"], "local-basalt")
        self.assertEqual(route["fallback_level"], 0)

        # Both down -> blocked; the fallback is NEVER an Ollama route.
        route = self._route("local-basalt", _local_status())
        self.assertTrue(route["blocked"])
        self.assertEqual(route["transport"], "blocked")
        self.assertEqual(route["resolved_route"], "local-basalt")
        self.assertIn("not reachable", route["reason"])
        self.assertIn("no other local GPU server", route["reason"])
        self.assert_no_forbidden_tokens(route, "blocked-local route result")

    def test_fallback_local_policy_prefers_basalt_then_vllm(self):
        policy = {"on_openrouter_failure": "fallback_local"}
        with mock.patch.object(_providers, "_find_ccr_wrapper", return_value=None):
            # OpenRouter is unreachable (no CCR wrapper) and both local runtimes
            # are up -> the local fallback must pick Basalt first.
            route = self._route(
                "deepseek",
                _local_status(basalt=True, vllm=True),
                routing_policy=policy,
            )
            self.assertFalse(route["blocked"])
            self.assertEqual(route["resolved_route"], _BASALT_ROUTE)
            self.assertEqual(route["transport"], "local_http")
            self.assertEqual(route["billing_source"], "local")
            self.assertEqual(route["billing_label"], "Local Basalt ($0)")
            self.assertFalse(str(route["resolved_route"]).startswith("OpenRouter/"))

            # Basalt down -> the fallback drops to vLLM, still local and $0.
            route = self._route(
                "deepseek",
                _local_status(basalt=False, vllm=True),
                routing_policy=policy,
            )
            self.assertFalse(route["blocked"])
            self.assertEqual(route["resolved_route"], _VLLM_ROUTE)
            self.assertEqual(route["billing_source"], "local")
            self.assertEqual(route["billing_label"], "Local · $0")

            # Both down -> blocked, with no OpenRouter or Ollama escape hatch.
            route = self._route("deepseek", _local_status(), routing_policy=policy)
            self.assertTrue(route["blocked"])
            self.assertEqual(route["transport"], "blocked")
            self.assertEqual(route["billing_source"], "blocked")
            self.assertIn("no fallback", route["reason"])
            self.assert_no_forbidden_tokens(route, "blocked fallback_local result")

    def test_ccr_presets_and_route_normalization_reject_ollama(self):
        presets = _ccr.PROVIDER_PRESETS
        self.assertNotIn("ollama", presets)
        self.assertIn("basalt", presets)
        self.assertIn("vllm", presets)
        self.assertEqual(presets["basalt"]["name"], "Basalt")
        self.assertEqual(presets["basalt"]["api_base_url"], "http://127.0.0.1:8085/v1")
        self.assertEqual(presets["vllm"]["api_base_url"], "http://127.0.0.1:8100/v1")
        self.assert_no_forbidden_tokens(presets, "PROVIDER_PRESETS")

        self.assertIsNone(_ccr.normalize_route_to_provider_model("local-qwen"))
        self.assertIsNone(_ccr.normalize_route_to_provider_model("ollama/qwen4:35b-a3b"))
        self.assertIsNone(_ccr.normalize_route_to_provider_model("ollama/qwen3:14b"))
        self.assertEqual(
            _ccr.normalize_route_to_provider_model("local-basalt"), ("Basalt", "qwen4-35b-a3b")
        )
        self.assertEqual(
            _ccr.normalize_route_to_provider_model("local-vllm"), ("vLLM", "qwen4-35b-a3b")
        )
        self.assertEqual(
            _ccr.normalize_route_to_provider_model(_BASALT_ROUTE), ("Basalt", "qwen4-35b-a3b")
        )
        self.assertEqual(
            _ccr.normalize_route_to_provider_model(_VLLM_ROUTE), ("vLLM", "qwen4-35b-a3b")
        )
        self.assertEqual(
            _ccr.normalize_route_to_provider_model("OpenRouter/deepseek/deepseek-v4.1-flash[1m]"),
            ("OpenRouter", "deepseek/deepseek-v4.1-flash"),
        )
        self.assert_no_forbidden_tokens(_ccr._SHORTHAND_ROUTES, "_SHORTHAND_ROUTES")

    def test_detect_hardware_local_runtimes_are_basalt_vllm_only(self):
        # probe_local=False (and any vram_gb override) skips live probes.
        hw = _recommender.detect_hardware({"probe_local": False, "ram_gb": 64, "vram_gb": 32})
        self.assertEqual(sorted(hw["local_runtimes"]), ["basalt", "vllm"])
        for runtime in hw["local_runtimes"].values():
            self.assertFalse(runtime["available"])
            self.assertEqual(runtime["detail"], "Local probe skipped")
        self.assert_no_forbidden_tokens(hw, "detect_hardware (probe skipped)")

        hw_up = _recommender.detect_hardware(
            {"ram_gb": 64, "vram_gb": 32, "local_runtimes": {"basalt": True, "vllm": True}}
        )
        self.assertEqual(sorted(hw_up["local_runtimes"]), ["basalt", "vllm"])
        self.assertTrue(hw_up["local_runtimes"]["basalt"]["available"])
        self.assertTrue(hw_up["local_runtimes"]["vllm"]["available"])

        # No override at all for runtimes: keys are still exactly basalt + vllm
        # (small mocked VRAM keeps the live probes off via the vram_gb branch).
        hw_small = _recommender.detect_hardware({"ram_gb": 32, "vram_gb": 8})
        self.assertEqual(sorted(hw_small["local_runtimes"]), ["basalt", "vllm"])
        self.assert_no_forbidden_tokens(hw_small, "detect_hardware (small GPU)")

    def test_recommend_prefers_basalt_slots_with_zero_ollama_traces(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-rec-") as tmp:
            missing_cache = pathlib.Path(tmp) / "no-openrouter-cache.json"
            hardware_up = {
                "ram_gb": 64,
                "vram_gb": 32,
                "local_runtimes": {"basalt": True, "vllm": True},
            }
            with mock.patch.object(
                _recommender, "_DEFAULT_CACHE_PATH", missing_cache
            ):
                # Curated catalog (no CCR scans, no cache, no network): only the
                # two local records exist, both Basalt/vLLM.
                catalog = _recommender.load_model_catalog(
                    refresh_remote=False, ccr_paths=[], cache_path=str(missing_cache)
                )
                self.assertEqual(catalog["stats"]["local_count"], 2)
                local_routes = {
                    m["route_key"] for m in catalog["models"] if m["is_local"]
                }
                self.assertEqual(local_routes, {"local-basalt", "local-vllm"})
                self.assert_no_forbidden_tokens(catalog["models"], "curated catalog")

                result = _recommender.recommend_pack_config(
                    workload="medium",
                    budget_amount=50.0,
                    budget_period="monthly",
                    preferred_cloud="auto",
                    hardware=hardware_up,
                    refresh_remote=False,
                    ccr_paths=[],
                )
            self.assertEqual(result["local_runtime"], "basalt")
            slots = result["recommended_profile"]["slots"]
            self.assertEqual(slots["scout"], "local-basalt")
            self.assertTrue(result["role_breakdown"]["scout"]["is_local"])
            # Every local slot prefers Basalt over vLLM while Basalt is up.
            local_slots = {
                v["route_key"] for v in result["role_breakdown"].values() if v["is_local"]
            }
            self.assertTrue(local_slots.issubset({"local-basalt"}), f"got {local_slots}")
            self.assert_no_forbidden_tokens(result, "recommend_pack_config (runtimes up)")

            # Runtimes down (vram_gb override skips the live probes): the
            # recommender still prefers Basalt (32 GB VRAM >= 20 GB) and never
            # suggests Ollama.
            with mock.patch.object(
                _recommender, "_DEFAULT_CACHE_PATH", missing_cache
            ):
                result_down = _recommender.recommend_pack_config(
                    workload="medium",
                    budget_amount=50.0,
                    budget_period="monthly",
                    preferred_cloud="auto",
                    hardware={"ram_gb": 64, "vram_gb": 32},
                    refresh_remote=False,
                    ccr_paths=[],
                )
            self.assertEqual(result_down["local_runtime"], "basalt")
            self.assertEqual(result_down["recommended_profile"]["slots"]["scout"], "local-basalt")
            self.assert_no_forbidden_tokens(result_down, "recommend_pack_config (runtimes down)")

        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 2. CCR Desktop provider-schema writes (temp SQLite only)
# ---------------------------------------------------------------------------
class TestCCRProviderSchemaWrites(IsolationCase):
    def _provider_from_raw(self, db_path, name):
        cfg = _read_raw_cfg(db_path)
        provider = _find_provider(cfg, name)
        self.assertIsNotNone(provider, f"provider {name!r} missing from temp DB")
        return provider

    def test_basalt_upsert_persists_full_ccr_schema(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            up = _ccr.upsert_ccr_provider(
                {"name": "Basalt", "api_base_url": "", "models": ["qwen4-35b-a3b"]},
                db_path=str(db_path),
            )
            self.assertTrue(up["ok"])
            self.assertTrue(up["created"])

            # Sanitized return: schema fields present, api_key never included.
            prov = up["provider"]
            self.assertNotIn("api_key", prov)
            self.assertFalse(prov["has_key"])
            self.assertEqual(prov["type"], "openai_chat_completions")
            self.assertTrue(prov["enabled"])

            # Raw SQLite row carries the same schema CCR Desktop requires.
            raw = self._provider_from_raw(db_path, "Basalt")
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)
            caps = _caps_by_type(raw["capabilities"])
            self.assertEqual(set(caps), {"openai_chat_completions", "anthropic_messages"})
            openai_cap = caps["openai_chat_completions"]
            self.assertEqual(openai_cap["baseUrl"], "http://127.0.0.1:8085/v1")
            self.assertEqual(openai_cap["endpoint"], "http://127.0.0.1:8085/v1/chat/completions")
            self.assertEqual(openai_cap["source"], "detected")
            anthropic_cap = caps["anthropic_messages"]
            self.assertEqual(anthropic_cap["baseUrl"], "http://127.0.0.1:8085")
            self.assertEqual(anthropic_cap["endpoint"], "http://127.0.0.1:8085/v1/messages")
            self.assertEqual(anthropic_cap["source"], "detected")

            meta = raw["modelMetadata"]["qwen4-35b-a3b"]
            self.assertEqual(meta["contextWindow"], 262144)
            self.assertEqual(meta["maxContextWindow"], 262144)
            self.assertIs(meta["contextWindowPinned"], True)
            self.assertIs(meta["supportsReasoningSummaries"], True)
            efforts = {lvl.get("effort") for lvl in meta["supportedReasoningLevels"]}
            self.assertEqual(efforts, {"low", "medium", "high", "max"})
            self.assertIn(
                {"description": "Max", "effort": "max"},
                meta["supportedReasoningLevels"],
            )
        self.assert_home_untouched()

    def test_vllm_upsert_persists_schema_with_8100_urls(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {
                    "name": "vLLM",
                    "api_base_url": "http://127.0.0.1:8100/v1",
                    "models": ["qwen4-35b-a3b"],
                },
                db_path=str(db_path),
            )
            raw = self._provider_from_raw(db_path, "vLLM")
            caps = _caps_by_type(raw["capabilities"])
            self.assertEqual(set(caps), {"openai_chat_completions", "anthropic_messages"})
            self.assertEqual(caps["openai_chat_completions"]["baseUrl"], "http://127.0.0.1:8100/v1")
            self.assertEqual(
                caps["openai_chat_completions"]["endpoint"],
                "http://127.0.0.1:8100/v1/chat/completions",
            )
            self.assertEqual(caps["anthropic_messages"]["baseUrl"], "http://127.0.0.1:8100")
            self.assertEqual(
                caps["anthropic_messages"]["endpoint"],
                "http://127.0.0.1:8100/v1/messages",
            )
            meta = raw["modelMetadata"]["qwen4-35b-a3b"]
            self.assertEqual(meta["contextWindow"], 65536)
            self.assertEqual(meta["maxContextWindow"], 65536)
            self.assertIs(meta["contextWindowPinned"], True)
            self.assertIs(meta["supportsReasoningSummaries"], True)
            efforts = {lvl.get("effort") for lvl in meta["supportedReasoningLevels"]}
            self.assertIn("max", efforts)
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)

    def test_openrouter_upsert_stores_key_but_never_returns_it(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            up = _ccr.upsert_ccr_provider(
                {
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": _OR_KEY,
                    "models": ["deepseek/deepseek-v4.1-flash"],
                },
                db_path=str(db_path),
            )
            # The key IS persisted in the temp SQLite row...
            raw = self._provider_from_raw(db_path, "OpenRouter")
            self.assertEqual(raw["api_key"], _OR_KEY)
            # ...but never leaves the process in any returned payload.
            self.assertNotIn("api_key", up["provider"])
            self.assertTrue(up["provider"]["has_key"])
            self.assertNotIn(_OR_KEY, json.dumps(up))
            caps = _caps_by_type(raw["capabilities"])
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
            self.assertIsInstance(raw["modelMetadata"], dict)

    def test_openrouter_cloud_flash_upsert_backfills_pinned_metadata(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": _OR_KEY,
                    "models": [
                        "qwen/qwen4-35b-a3b",
                        "deepseek/deepseek-v4.1-flash",
                        "z-ai/glm-5.3-flash",
                        # Frontier / glm-pro models must stay metadata-free so
                        # nothing user-tuned is ever touched by the backfill.
                        "google/gemini-4-neon",
                        "z-ai/glm-5.4",
                    ],
                },
                db_path=str(db_path),
            )
            raw = self._provider_from_raw(db_path, "OpenRouter")
            meta = raw["modelMetadata"]
            self.assertEqual(
                sorted(meta),
                ["deepseek/deepseek-v4.1-flash", "qwen/qwen4-35b-a3b", "z-ai/glm-5.3-flash"],
            )
            self.assertEqual(meta["qwen/qwen4-35b-a3b"]["contextWindow"], 262144)
            self.assertEqual(meta["qwen/qwen4-35b-a3b"]["maxContextWindow"], 262144)
            for model_id, window in (
                ("deepseek/deepseek-v4.1-flash", 131072),
                ("z-ai/glm-5.3-flash", 131072),
            ):
                entry = meta[model_id]
                self.assertEqual(entry["contextWindow"], window)
                self.assertEqual(entry["maxContextWindow"], window)
                self.assertIs(entry["supportsReasoningSummaries"], True)
                efforts = {lvl.get("effort") for lvl in entry["supportedReasoningLevels"]}
                self.assertEqual(efforts, {"low", "medium", "high", "max"})
                routing = entry["providerRouting"]
                self.assertEqual(routing, _ccr.DEFAULT_OPENROUTER_PROVIDER_ROUTING)
                self.assertIs(routing["require_parameters"], True)
                self.assertIs(routing["allow_fallbacks"], True)
                self.assertEqual(routing["sort"], "throughput")
            # Cloud Flash windows come from the provider, not local VRAM: the
            # Basalt/vLLM contextWindowPinned flag must not leak in here.
            self.assertNotIn("contextWindowPinned", meta["qwen/qwen4-35b-a3b"])
        self.assert_home_untouched()

    def test_sync_openrouter_preserves_user_metadata_and_backfills_cloud_flash(self):
        legacy_cfg = {
            "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
            "Providers": [
                {
                    "id": "openrouter",
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": "",
                    "models": [
                        "qwen/qwen4-35b-a3b",
                        "deepseek/deepseek-v4.1-flash[1m]",
                    ],
                    "transformer": None,
                    # A hand-tuned user entry that must survive the sync verbatim.
                    "modelMetadata": {
                        "qwen/qwen4-35b-a3b": {"contextWindow": 65536, "myTuning": True},
                    },
                }
            ],
            "profile": {},
        }
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp, legacy_cfg)
            sync = _ccr.sync_models_to_ccr(
                ["glm"],
                provider_name="OpenRouter",
                db_path=str(db_path),
            )
            self.assertTrue(sync["ok"])
            self.assertEqual(sync["added_models"], ["OpenRouter/z-ai/glm-5.3-flash"])
            raw = self._provider_from_raw(db_path, "OpenRouter")
            # The user's per-model tuning is preserved verbatim...
            self.assertEqual(
                raw["modelMetadata"]["qwen/qwen4-35b-a3b"],
                {"contextWindow": 65536, "myTuning": True},
            )
            # ...the stored [1m] deepseek entry gets Cloud Flash defaults under
            # its stored spelling...
            deepseek_meta = raw["modelMetadata"]["deepseek/deepseek-v4.1-flash[1m]"]
            self.assertEqual(deepseek_meta["contextWindow"], 131072)
            self.assertEqual(deepseek_meta["maxContextWindow"], 131072)
            self.assertIs(deepseek_meta["providerRouting"]["require_parameters"], True)
            # ...and the freshly synced glm route gets its own defaults.
            glm_meta = raw["modelMetadata"]["z-ai/glm-5.3-flash"]
            self.assertEqual(glm_meta["contextWindow"], 131072)
            self.assertEqual(glm_meta["maxContextWindow"], 131072)
            self.assertEqual(glm_meta["providerRouting"]["sort"], "throughput")
        self.assert_home_untouched()

    def test_openrouter_preset_exposes_default_provider_routing(self):
        preset = _ccr.PROVIDER_PRESETS["openrouter"]
        self.assertEqual(
            preset["default_provider_routing"],
            {"require_parameters": True, "allow_fallbacks": True, "sort": "throughput"},
        )
        # The preset value is a defensive copy, not the shared constant object:
        # mutating one preset must never leak into the constant or vice versa.
        self.assertIsNot(
            preset["default_provider_routing"],
            _ccr.DEFAULT_OPENROUTER_PROVIDER_ROUTING,
        )
        saved_sort = preset["default_provider_routing"]["sort"]
        preset["default_provider_routing"]["sort"] = "latency"
        try:
            self.assertEqual(_ccr.DEFAULT_OPENROUTER_PROVIDER_ROUTING["sort"], "throughput")
            self.assertEqual(_ccr.PROVIDER_PRESETS["openrouter"]["default_provider_routing"]["sort"], "latency")
        finally:
            # Restore module state so later tests see the pristine preset.
            preset["default_provider_routing"]["sort"] = saved_sort

    def test_generic_custom_provider_gets_openai_capability_only(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {
                    "name": "MyCustomGPU",
                    "api_base_url": "https://gpu.example.com/v1",
                    "models": ["llama-70b"],
                },
                db_path=str(db_path),
            )
            raw = self._provider_from_raw(db_path, "MyCustomGPU")
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)
            self.assertEqual(len(raw["capabilities"]), 1)
            cap = raw["capabilities"][0]
            self.assertEqual(cap["type"], "openai_chat_completions")
            self.assertEqual(cap["baseUrl"], "https://gpu.example.com/v1")
            self.assertEqual(cap["endpoint"], "https://gpu.example.com/v1/chat/completions")
            self.assertEqual(raw["modelMetadata"], {})

    def test_legacy_provider_backfilled_on_upsert(self):
        legacy_cfg = {
            "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
            "Providers": [
                {
                    "id": "basalt",
                    "name": "Basalt",
                    "api_base_url": "http://127.0.0.1:8085/v1",
                    "api_key": "",
                    "models": ["qwen4-35b-a3b"],
                    "transformer": None,
                }
            ],
            "profile": {},
        }
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp, legacy_cfg)
            up = _ccr.upsert_ccr_provider(
                {"name": "Basalt", "api_base_url": "", "models": ["Qwen4-35B-A3B-NVFP4"]},
                db_path=str(db_path),
            )
            self.assertFalse(up["created"])
            raw = self._provider_from_raw(db_path, "Basalt")
            # Models merged, schema backfilled on the legacy row.
            self.assertEqual(
                raw["models"], ["qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4"]
            )
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)
            self.assertEqual(
                set(_caps_by_type(raw["capabilities"])),
                {"openai_chat_completions", "anthropic_messages"},
            )
            self.assertEqual(set(raw["modelMetadata"]), {"qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4"})
            self.assertEqual(raw["modelMetadata"]["qwen4-35b-a3b"]["contextWindow"], 262144)

    def test_sync_backfills_legacy_provider_and_preserves_custom_metadata(self):
        legacy_cfg = {
            "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
            "Providers": [
                {
                    "id": "vllm",
                    "name": "vLLM",
                    "api_base_url": "http://127.0.0.1:8100/v1",
                    "api_key": "",
                    "models": ["qwen4-35b-a3b"],
                    "transformer": None,
                    # Hand-written custom metadata for the existing model.
                    "modelMetadata": {
                        "qwen4-35b-a3b": {"contextWindow": 32768, "myCustomFlag": True}
                    },
                }
            ],
            "profile": {},
        }
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp, legacy_cfg)
            sync = _ccr.sync_models_to_ccr(
                ["vllm/qwen4-35b-a3b-2"],
                provider_name="vLLM",
                db_path=str(db_path),
            )
            self.assertTrue(sync["ok"])
            self.assertEqual(sync["added_models"], ["vLLM/qwen4-35b-a3b-2"])
            raw = self._provider_from_raw(db_path, "vLLM")
            self.assertEqual(raw["models"], ["qwen4-35b-a3b", "qwen4-35b-a3b-2"])
            # Schema backfilled by sync_models_to_ccr.
            self.assertEqual(raw["type"], "openai_chat_completions")
            self.assertIs(raw["enabled"], True)
            self.assertEqual(
                set(_caps_by_type(raw["capabilities"])),
                {"openai_chat_completions", "anthropic_messages"},
            )
            # The custom per-model entry is preserved verbatim...
            self.assertEqual(
                raw["modelMetadata"]["qwen4-35b-a3b"],
                {"contextWindow": 32768, "myCustomFlag": True},
            )
            # ...and the newly added model gets the vLLM defaults.
            new_meta = raw["modelMetadata"]["qwen4-35b-a3b-2"]
            self.assertEqual(new_meta["contextWindow"], 65536)
            self.assertIs(new_meta["contextWindowPinned"], True)

    def test_upsert_url_change_rebuilds_capabilities(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {"name": "Basalt", "api_base_url": "", "models": ["qwen4-35b-a3b"]},
                db_path=str(db_path),
            )
            _ccr.upsert_ccr_provider(
                {
                    "name": "Basalt",
                    "api_base_url": "http://127.0.0.1:9999/v1",
                    "models": ["qwen4-35b-a3b"],
                },
                db_path=str(db_path),
            )
            raw = self._provider_from_raw(db_path, "Basalt")
            self.assertEqual(raw["api_base_url"], "http://127.0.0.1:9999/v1")
            caps = _caps_by_type(raw["capabilities"])
            self.assertEqual(caps["openai_chat_completions"]["baseUrl"], "http://127.0.0.1:9999/v1")
            self.assertEqual(
                caps["openai_chat_completions"]["endpoint"],
                "http://127.0.0.1:9999/v1/chat/completions",
            )
            self.assertEqual(caps["anthropic_messages"]["baseUrl"], "http://127.0.0.1:9999")
            self.assertEqual(
                caps["anthropic_messages"]["endpoint"],
                "http://127.0.0.1:9999/v1/messages",
            )
            # Model metadata survives the URL change.
            self.assertEqual(raw["modelMetadata"]["qwen4-35b-a3b"]["contextWindow"], 262144)

    def test_explicit_schema_overrides_persist(self):
        explicit_caps = [
            {
                "baseUrl": "https://edge.example.com",
                "endpoint": "https://edge.example.com/v1/messages",
                "source": "manual",
                "type": "anthropic_messages",
            }
        ]
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {
                    "name": "EdgeCase",
                    "api_base_url": "https://edge.example.com/v1",
                    "models": ["m1"],
                    "type": "anthropic_messages",
                    "enabled": False,
                    "capabilities": explicit_caps,
                    "modelMetadata": {"m1": {"contextWindow": 1234}},
                },
                db_path=str(db_path),
            )
            raw = self._provider_from_raw(db_path, "EdgeCase")
            self.assertEqual(raw["type"], "anthropic_messages")
            self.assertIs(raw["enabled"], False)
            self.assertEqual(raw["capabilities"], explicit_caps)
            self.assertEqual(raw["modelMetadata"], {"m1": {"contextWindow": 1234}})

    def test_invalid_schema_raises_and_rolls_back(self):
        base_cfg = {
            "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
            "Providers": [
                {
                    "id": "basalt",
                    "name": "Basalt",
                    "api_base_url": "http://127.0.0.1:8085/v1",
                    "api_key": "",
                    "models": ["qwen4-35b-a3b"],
                    "transformer": None,
                }
            ],
            "profile": {},
        }
        cases = (
            ("capabilities not a list", {"capabilities": "not-a-list"}, "capabilities must be a non-empty list of dicts."),
            ("capabilities entry not a dict", {"capabilities": [{"type": "x"}, "nope"]}, "capabilities must be a non-empty list of dicts."),
            ("modelMetadata not a dict", {"modelMetadata": ["nope"]}, "modelMetadata must be a dict."),
        )
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp, base_cfg)
            for label, overrides, message in cases:
                with self.subTest(case=label):
                    before = _read_raw_json(db_path)
                    payload = {"name": "Basalt", "api_base_url": "", "models": ["qwen4-35b-a3b"]}
                    payload.update(overrides)
                    with self.assertRaises(ValueError) as ctx:
                        _ccr.upsert_ccr_provider(payload, db_path=str(db_path))
                    self.assertIn(message, str(ctx.exception))
                    # The failed write left the SQLite row byte-identical.
                    self.assertEqual(_read_raw_json(db_path), before)

            # sync_models_to_ccr against an unconfigured provider also rolls back.
            before = _read_raw_json(db_path)
            with self.assertRaises(ValueError) as ctx:
                _ccr.sync_models_to_ccr(
                    ["local-qwen"], provider_name="Ollama", db_path=str(db_path)
                )
            self.assertIn("is not configured", str(ctx.exception))
            self.assertEqual(_read_raw_json(db_path), before)

            empty_cfg_db = _make_temp_ccr_db(tmp, {
                "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
                "Providers": [],
                "profile": {},
            }, name="empty.sqlite")
            before = _read_raw_json(empty_cfg_db)
            with self.assertRaises(ValueError) as ctx:
                _ccr.sync_models_to_ccr(
                    ["basalt/qwen4-35b-a3b"], provider_name="Basalt", db_path=str(empty_cfg_db)
                )
            self.assertIn("is not configured", str(ctx.exception))
            self.assertEqual(_read_raw_json(empty_cfg_db), before)

    def test_get_ccr_status_exposes_schema_without_api_key(self):
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-") as tmp:
            db_path = _make_temp_ccr_db(tmp)
            _ccr.upsert_ccr_provider(
                {"name": "Basalt", "api_base_url": "", "models": ["qwen4-35b-a3b"]},
                db_path=str(db_path),
            )
            _ccr.upsert_ccr_provider(
                {
                    "name": "OpenRouter",
                    "api_base_url": "https://openrouter.ai/api/v1",
                    "api_key": _OR_KEY,
                    "models": ["deepseek/deepseek-v4.1-flash"],
                },
                db_path=str(db_path),
            )
            status = _ccr.get_ccr_status(db_path=str(db_path), probe_gateway=False)
            self.assertTrue(status["installed"])
            self.assertEqual(str(db_path), status["db_path"])
            self.assertFalse(status["gateway"]["running"])

            by_name = {p["name"]: p for p in status["providers"]}
            self.assertEqual(sorted(by_name), ["Basalt", "OpenRouter"])
            for prov in status["providers"]:
                self.assertNotIn("api_key", prov)
                self.assertEqual(
                    sorted(prov),
                    sorted(
                        [
                            "name", "api_base_url", "models", "type", "enabled",
                            "capabilities", "modelMetadata", "has_key", "has_transformer",
                        ]
                    ),
                )
            self.assertFalse(by_name["Basalt"]["has_key"])
            self.assertTrue(by_name["OpenRouter"]["has_key"])
            self.assertEqual(len(by_name["Basalt"]["capabilities"]), 2)
            self.assertEqual(
                by_name["Basalt"]["modelMetadata"]["qwen4-35b-a3b"]["contextWindow"], 262144
            )
            self.assertNotIn("ollama", by_name)
            self.assertIn("basalt", status["presets"])
            self.assertIn("vllm", status["presets"])
            self.assertNotIn(_OR_KEY, json.dumps(status))

            # A db_path that does not exist is reported as not installed rather
            # than falling back to the live %APPDATA% CCR database.
            missing = _ccr.get_ccr_status(
                db_path=str(pathlib.Path(tmp) / "missing.sqlite"), probe_gateway=False
            )
            self.assertFalse(missing["installed"])
            self.assertEqual(missing["providers"], [])
        self.assert_home_untouched()

    def test_reviewer_audit_hardening_empty_caps_partial_backfill_and_strict_fields(self):
        """Regression tests for M1, S1, S2, S3, S4 from the glm-pro Reviewer audit."""
        with tempfile.TemporaryDirectory(prefix="no-ollama-ccr-audit-") as tmp:
            # M1: explicit capabilities=[] must raise ValueError and roll back.
            db1 = _make_temp_ccr_db(tmp, name="m1.sqlite")
            before1 = _read_raw_json(db1)
            with self.assertRaises(ValueError):
                _ccr.upsert_ccr_provider(
                    {
                        "name": "Basalt",
                        "api_base_url": "http://127.0.0.1:8085/v1",
                        "models": ["qwen4-35b-a3b"],
                        "capabilities": [],
                    },
                    db_path=str(db1),
                )
            self.assertEqual(_read_raw_json(db1), before1)

            # S3: enabled="false" (non-bool) must raise ValueError and roll back.
            with self.assertRaises(ValueError):
                _ccr.upsert_ccr_provider(
                    {
                        "name": "Basalt",
                        "api_base_url": "http://127.0.0.1:8085/v1",
                        "models": ["qwen4-35b-a3b"],
                        "enabled": "false",
                    },
                    db_path=str(db1),
                )
            self.assertEqual(_read_raw_json(db1), before1)

            # S4: bogus provider type must raise ValueError and roll back.
            with self.assertRaises(ValueError):
                _ccr.upsert_ccr_provider(
                    {
                        "name": "Basalt",
                        "api_base_url": "http://127.0.0.1:8085/v1",
                        "models": ["qwen4-35b-a3b"],
                        "type": "totally-bogus",
                    },
                    db_path=str(db1),
                )
            self.assertEqual(_read_raw_json(db1), before1)

            # S1 + S2: partial capabilities backfills missing required types, and
            # trailing slash on api_base_url is normalized without clobbering custom caps.
            partial_cfg = {
                "gateway": {"enabled": False, "host": "127.0.0.1", "port": 3456},
                "Providers": [
                    {
                        "id": "basalt",
                        "name": "Basalt",
                        "api_base_url": "http://127.0.0.1:8085/v1",
                        "api_key": "",
                        "models": ["qwen4-35b-a3b"],
                        "type": "openai_chat_completions",
                        "capabilities": [
                            {
                                "baseUrl": "http://127.0.0.1:8085",
                                "endpoint": "http://127.0.0.1:8085/v1/messages",
                                "source": "manual",
                                "type": "anthropic_messages",
                            }
                        ],
                    }
                ],
                "profile": {},
            }
            db2 = _make_temp_ccr_db(tmp, partial_cfg, name="s1s2.sqlite")
            _ccr.upsert_ccr_provider(
                {
                    "name": "Basalt",
                    "api_base_url": "http://127.0.0.1:8085/v1/",
                    "models": ["qwen4-35b-a3b"],
                },
                db_path=str(db2),
            )
            raw = self._provider_from_raw(db2, "Basalt")
            self.assertEqual(raw["api_base_url"], "http://127.0.0.1:8085/v1")
            by_type = _caps_by_type(raw["capabilities"])
            self.assertEqual(set(by_type), {"openai_chat_completions", "anthropic_messages"})
            # Existing custom anthropic_messages entry preserved (source="manual"),
            # while missing openai_chat_completions was backfilled.
            self.assertEqual(by_type["anthropic_messages"]["source"], "manual")
            self.assertEqual(
                by_type["openai_chat_completions"]["endpoint"],
                "http://127.0.0.1:8085/v1/chat/completions",
            )
        self.assert_home_untouched()


if __name__ == "__main__":
    unittest.main()
