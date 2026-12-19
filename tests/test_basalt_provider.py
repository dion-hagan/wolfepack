#!/usr/bin/env python3
"""Hermetic test suite for the new ``local-basalt`` provider (Track M5).

Covers every surface the Basalt provider touches:

1. ``providers.py``    — registration, model metadata, alias/route resolution,
   Basalt URL env overrides, provider detection, and the 3-stage routing
   state machine incl. ``$0`` local billing classification.
2. ``ccr_manager.py``  — the ``basalt`` preset, env-driven API base URL, and an
   isolated temp ``config.sqlite`` round trip (``upsert_ccr_provider`` +
   ``sync_models_to_ccr``) writing ``Basalt,<model>`` routes.
3. ``server.py``       — ALLOWED_MODELS/alias/harness registration, short
   labels, context windows, model matching, family, billing info, and usage
   stats (est_cost $0).
4. ``recommender.py``  — hardware detection with a Basalt runtime override,
   local runtime choice, and the curated Basalt record.
5. UI/scripts surface  — ``index.html`` selects and ``scripts/start-basalt.ps1``.

Hermeticity: every test runs inside ``BasaltIsolationCase`` which redirects
``pathlib.Path.home`` into a ``TemporaryDirectory`` and neutralizes
``WOLFEPACK_BASALT_URL`` / ``BASALT_URL`` / ``ANTHROPIC_API_KEY`` and all proxy
vars, so nothing ever touches ``~/.claude``, ``~/.wolfepack`` or
``%APPDATA%/claude-code-router``. The only network traffic is an in-process
``ThreadingHTTPServer`` bound to an ephemeral ``127.0.0.1`` port; every other
health probe is mocked.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML_PATH = WOLFEDEN_DIR / "index.html"
START_BASALT_PS1_PATH = ROOT / "scripts" / "start-basalt.ps1"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import ccr_manager as _ccr_manager  # noqa: E402
import providers as _providers  # noqa: E402
import recommender as _recommender  # noqa: E402
import server as _server  # noqa: E402

_BASALT_MODELS = ("local-basalt", "basalt/qwen4-35b-a3b", "Basalt/Qwen4-35B-A3B-NVFP4", "Qwen4-35B-A3B-NVFP4")
_NATIVE_STATUS_STUB = {"claude": {}, "agy": {}, "codex": {}}


def _local_status(basalt=False, vllm=False, detail="stub"):
    return {
        "local-basalt": {"available": basalt, "detail": detail if basalt else f"{detail} (down)"},
        "local-vllm": {"available": vllm, "detail": detail if vllm else f"{detail} (down)"},
    }


class BasaltIsolationCase(unittest.TestCase):
    """Redirects Path.home() into a temp dir and neutralizes Basalt/proxy env."""

    def setUp(self):
        self._home_tmp = tempfile.TemporaryDirectory(prefix="basalt-test-home-")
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
        self.assertEqual(
            created, [], f"tests must never write under home; found: {created}"
        )


# ---------------------------------------------------------------------------
# 1. Provider registration (providers.py & server.py)
# ---------------------------------------------------------------------------
class TestProviderRegistration(BasaltIsolationCase):
    def test_provider_order_and_label_include_basalt(self):
        self.assertIn("local-basalt", _providers.PROVIDER_ORDER)
        self.assertEqual(_providers.PROVIDER_LABELS["local-basalt"], "Local Basalt")

    def test_provider_models_metadata(self):
        meta = _providers.PROVIDER_MODELS["local-basalt"]
        self.assertEqual(meta["id"], "local-basalt")
        self.assertEqual(meta["provider_id"], "local-basalt")
        self.assertEqual(meta["label"], "Local Basalt (Qwen4 35B-A3B)")
        self.assertEqual(meta["family"], "qwen")
        self.assertEqual(meta["openrouter_model"], "basalt/qwen4-35b-a3b")
        self.assertEqual(meta["context_window"], 262_144)
        self.assertTrue(meta["is_local"])
        self.assertFalse(meta["is_subscription"])
        self.assertEqual(meta["billing_source"], "local")
        self.assertEqual(meta["billing_label"], "Local Basalt ($0)")
        self.assertTrue(meta["supports_anthropic_api"])

    def test_is_supported_model_id_accepts_basalt_ids(self):
        for model in _BASALT_MODELS:
            with self.subTest(model=model):
                self.assertTrue(_providers.is_supported_model_id(model))
        for junk in ("", None, 123, "basalt/", "not-a-model"):
            with self.subTest(model=junk):
                self.assertFalse(_providers.is_supported_model_id(junk))

    def test_server_registration(self):
        self.assertIn("local-basalt", _server.ALLOWED_MODELS)
        self.assertEqual(_server.DEFAULT_MODEL_ALIASES["local-basalt"], "Haiku")
        self.assertEqual(
            _server._HARNESS_MODEL_MAP["local-basalt"], "basalt/qwen4-35b-a3b"
        )
        self.assertTrue(
            _providers.is_supported_model_id(_server._HARNESS_MODEL_MAP["local-basalt"])
        )
        self.assertTrue(_server._is_valid_run_model("local-basalt"))
        self.assertTrue(_server._is_valid_run_model("basalt/qwen4-35b-a3b"))

    def test_default_profiles_state_accepts_basalt_slots(self):
        with tempfile.TemporaryDirectory(prefix="basalt-profiles-") as tmp:
            path = pathlib.Path(tmp) / "profiles.json"
            state = _providers.save_profile(
                {
                    "id": "basalt-pack",
                    "name": "Basalt Pack",
                    "slots": {"scout": "local-basalt", "pup": "Basalt/Qwen4-35B-A3B-NVFP4"},
                },
                path=path,
            )
            pack = next(p for p in state["profiles"] if p["id"] == "basalt-pack")
            self.assertEqual(pack["slots"]["scout"], "local-basalt")
            self.assertEqual(pack["slots"]["pup"], "Basalt/Qwen4-35B-A3B-NVFP4")
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 2. Alias resolution (providers.py, ccr_manager.py, server.py)
# ---------------------------------------------------------------------------
class TestAliasResolution(BasaltIsolationCase):
    def test_provider_for_model_resolves_basalt_ids(self):
        for model in _BASALT_MODELS:
            with self.subTest(model=model):
                self.assertEqual(_providers.provider_for_model(model), "local-basalt")

    def test_provider_for_model_prefers_routed_target_over_claude_alias(self):
        self.assertEqual(
            _providers.provider_for_model("sonnet", resolved_model="basalt/qwen4-35b-a3b"),
            "local-basalt",
        )
        self.assertEqual(
            _providers.provider_for_model("sonnet", resolved_model="Basalt/Qwen4-35B-A3B-NVFP4"),
            "local-basalt",
        )
        # Without a routed target, a plain Claude alias stays on the Claude provider.
        self.assertEqual(_providers.provider_for_model("sonnet"), "claude")
        self.assertEqual(_providers.provider_for_model("claude-opus"), "claude")

    def test_normalize_route_to_provider_model(self):
        cases = {
            "local-basalt": ("Basalt", "qwen4-35b-a3b"),
            "basalt/qwen4-35b-a3b": ("Basalt", "qwen4-35b-a3b"),
            "Basalt/Qwen4-35B-A3B-NVFP4": ("Basalt", "Qwen4-35B-A3B-NVFP4"),
            "Qwen4-35B-A3B-NVFP4": ("Basalt", "Qwen4-35B-A3B-NVFP4"),
            "basalt/qwen4-35b-a3b-nvfp4": ("Basalt", "qwen4-35b-a3b-nvfp4"),
        }
        for route, expected in cases.items():
            with self.subTest(route=route):
                self.assertEqual(
                    _ccr_manager.normalize_route_to_provider_model(route), expected
                )
        self.assertIsNone(_ccr_manager.normalize_route_to_provider_model("claude-opus"))
        self.assertIsNone(_ccr_manager.normalize_route_to_provider_model("just-a-slug"))

    def test_short_model_label_strips_basalt_prefixes(self):
        self.assertEqual(_server._short_model_label("basalt/qwen4-35b-a3b"), "qwen4-35b-a3b")
        self.assertEqual(
            _server._short_model_label("Basalt/Qwen4-35B-A3B-NVFP4"), "Qwen4-35B-A3B-NVFP4"
        )
        self.assertEqual(
            _server._short_model_label("local-basalt", "basalt/qwen4-35b-a3b"), "qwen4-35b-a3b"
        )

    def test_context_window_for_basalt(self):
        self.assertEqual(_server._context_window_for("local-basalt"), 262_144)
        self.assertEqual(
            _server._context_window_for("local-basalt", "basalt/qwen4-35b-a3b"), 262_144
        )
        self.assertEqual(
            _server._context_window_for("Qwen4-35B-A3B-NVFP4"), 262_144
        )
        # Contrast: other local Qwen routes keep the smaller 64k window.
        self.assertEqual(_server._context_window_for("local-vllm"), 65_536)

    def test_models_match_basalt(self):
        self.assertTrue(
            _server._models_match("basalt/qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4", "local-basalt")
        )
        self.assertTrue(
            _server._models_match("local-basalt", "Basalt/Qwen4-35B-A3B-NVFP4", "local-basalt")
        )
        self.assertTrue(
            _server._models_match("basalt/qwen4-35b-a3b", "qwen4-35b-a3b")
        )
        self.assertFalse(
            _server._models_match("basalt/qwen4-35b-a3b", "gpt-6.2-sol", "local-basalt")
        )

    def test_model_family_is_qwen(self):
        for model in ("local-basalt", "basalt/qwen4-35b-a3b", "Basalt/Qwen4-35B-A3B-NVFP4"):
            with self.subTest(model=model):
                self.assertEqual(_server._model_family(model), "qwen")


# ---------------------------------------------------------------------------
# 3. CCR preset & route generation (isolated temp SQLite DB)
# ---------------------------------------------------------------------------
class TestCcrPresetAndRoutes(BasaltIsolationCase):
    def test_basalt_preset(self):
        preset = _ccr_manager.PROVIDER_PRESETS["basalt"]
        self.assertEqual(preset["name"], "Basalt")
        self.assertEqual(preset["api_base_url"], "http://127.0.0.1:8085/v1")
        self.assertIs(preset["requires_key"], False)
        self.assertIn("qwen4-35b-a3b", preset["default_models"])
        self.assertIn("Qwen4-35B-A3B-NVFP4", preset["default_models"])

    def test_get_basalt_api_base_url_env_overrides(self):
        cases = [
            (None, None, "http://127.0.0.1:8085/v1"),
            ("http://10.0.0.5:9000", None, "http://10.0.0.5:9000/v1"),
            ("http://10.0.0.5:9000/", None, "http://10.0.0.5:9000/v1"),
            ("http://10.0.0.5:9000/v1", None, "http://10.0.0.5:9000/v1"),
            ("http://10.0.0.5:9000/v1/", None, "http://10.0.0.5:9000/v1"),
            ("http://10.0.0.5:9000/V1", None, "http://10.0.0.5:9000/v1"),
            (None, "http://10.0.0.9:7000", "http://10.0.0.9:7000/v1"),
            ("", "http://10.0.0.9:7000/v1/", "http://10.0.0.9:7000/v1"),
        ]
        for wolfepack_url, basalt_url, expected in cases:
            with self.subTest(wolfepack_url=wolfepack_url, basalt_url=basalt_url):
                overrides = {"WOLFEPACK_BASALT_URL": wolfepack_url or ""}
                if basalt_url is not None:
                    overrides["BASALT_URL"] = basalt_url
                with mock.patch.dict(os.environ, overrides):
                    self.assertEqual(_ccr_manager.get_basalt_api_base_url(), expected)

    def _make_temp_ccr_db(self, tmp):
        db_path = pathlib.Path(tmp) / "config.sqlite"
        cfg = {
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
                (json.dumps(cfg),),
            )
            conn.commit()
        finally:
            conn.close()
        return db_path

    def test_upsert_provider_and_sync_pack_routes_into_temp_db(self):
        with tempfile.TemporaryDirectory(prefix="basalt-ccr-") as tmp:
            db_path = self._make_temp_ccr_db(tmp)

            up = _ccr_manager.upsert_ccr_provider(
                {
                    "name": "Basalt",
                    "api_base_url": "",  # empty -> env-driven Basalt endpoint (default here)
                    "models": ["qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4"],
                },
                db_path=str(db_path),
            )
            self.assertTrue(up["ok"])
            self.assertTrue(up["created"])
            self.assertEqual(up["provider"]["name"], "Basalt")
            self.assertEqual(up["provider"]["api_base_url"], "http://127.0.0.1:8085/v1")
            self.assertFalse(up["provider"]["has_key"])
            self.assertIn("qwen4-35b-a3b", up["provider"]["models"])
            self.assertIn("Qwen4-35B-A3B-NVFP4", up["provider"]["models"])
            self.assertIn(up["provider"], up["status"]["providers"])
            self.assertTrue(pathlib.Path(up["backup_path"]).is_file())
            self.assertTrue(pathlib.Path(up["backup_path"]).is_relative_to(pathlib.Path(tmp)))

            sync = _ccr_manager.sync_models_to_ccr(
                ["basalt/qwen4-35b-a3b-nvfp4"],
                provider_name="Basalt",
                profile_slots={"scout": "local-basalt", "pup": "Basalt/Qwen4-35B-A3B-NVFP4"},
                profile_name="WolfeDen",
                db_path=str(db_path),
            )
            self.assertTrue(sync["ok"])
            self.assertEqual(sync["added_models"], ["Basalt/qwen4-35b-a3b-nvfp4"])
            self.assertEqual(sync["updated_profile"], "wolfeden-ccr")
            self.assertTrue(sync["status"]["installed"])
            # probe_gateway=False keeps this fully offline.
            self.assertFalse(sync["status"]["gateway"]["running"])

            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute(
                    "SELECT value_json FROM app_config WHERE key = 'default'"
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(row)
            cfg = json.loads(row[0])

            providers = {p["name"]: p for p in cfg["Providers"]}
            self.assertIn("Basalt", providers)
            self.assertEqual(providers["Basalt"]["api_base_url"], "http://127.0.0.1:8085/v1")
            self.assertIn("qwen4-35b-a3b", providers["Basalt"]["models"])
            self.assertIn("Qwen4-35B-A3B-NVFP4", providers["Basalt"]["models"])
            self.assertIn("qwen4-35b-a3b-nvfp4", providers["Basalt"]["models"])

            profiles = cfg["profile"]["profiles"]
            self.assertEqual(len(profiles), 1)
            prof = profiles[0]
            self.assertEqual(prof["id"], "wolfeden-ccr")
            self.assertEqual(prof["scope"], "ccr")
            self.assertEqual(prof["model"], "Basalt,Qwen4-35B-A3B-NVFP4")
            self.assertEqual(prof["sonnetModel"], "Basalt,Qwen4-35B-A3B-NVFP4")
            self.assertEqual(prof["haikuModel"], "Basalt,qwen4-35b-a3b")
            self.assertNotIn("claudeCode", cfg["profile"])
        self.assert_home_untouched()

    def test_upsert_basalt_preset_default_url_honors_env_override(self):
        with tempfile.TemporaryDirectory(prefix="basalt-ccr-env-") as tmp:
            db_path = self._make_temp_ccr_db(tmp)
            with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": "http://127.0.0.1:18085"}):
                up = _ccr_manager.upsert_ccr_provider(
                    {
                        "name": "Basalt",
                        "api_base_url": "http://127.0.0.1:8085/v1",
                        "models": ["qwen4-35b-a3b"],
                    },
                    db_path=str(db_path),
                )
            self.assertEqual(up["provider"]["api_base_url"], "http://127.0.0.1:18085/v1")
        self.assert_home_untouched()

    def test_sync_requires_known_provider(self):
        with tempfile.TemporaryDirectory(prefix="basalt-ccr-") as tmp:
            db_path = self._make_temp_ccr_db(tmp)
            with self.assertRaises(ValueError):
                _ccr_manager.sync_models_to_ccr(
                    ["basalt/qwen4-35b-a3b"], db_path=str(db_path)
                )
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 4. Basalt URL env overrides & health probe (no external network)
# ---------------------------------------------------------------------------
class TestBasaltUrlsAndDetection(BasaltIsolationCase):
    def test_default_urls(self):
        self.assertEqual(_providers.get_basalt_base_url(), "http://127.0.0.1:8085")
        self.assertEqual(
            _providers.get_basalt_models_url(), "http://127.0.0.1:8085/v1/models"
        )

    def test_get_basalt_base_url_env_overrides(self):
        cases = [
            ("http://10.0.0.5:9000", "http://10.0.0.5:9000"),
            ("http://10.0.0.5:9000/", "http://10.0.0.5:9000"),
            ("http://10.0.0.5:9000/v1", "http://10.0.0.5:9000"),
            ("http://10.0.0.5:9000/v1/", "http://10.0.0.5:9000"),
            ("http://10.0.0.5:9000/V1/", "http://10.0.0.5:9000"),
        ]
        for env_url, expected in cases:
            with self.subTest(env_url=env_url):
                with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": env_url}):
                    self.assertEqual(_providers.get_basalt_base_url(), expected)
                    self.assertEqual(
                        _providers.get_basalt_models_url(), f"{expected}/v1/models"
                    )
        # BASALT_URL is the lower-priority fallback.
        with mock.patch.dict(os.environ, {"BASALT_URL": "http://10.0.0.9:7000/"}):
            self.assertEqual(_providers.get_basalt_base_url(), "http://10.0.0.9:7000")
            self.assertEqual(
                _providers.get_basalt_models_url(), "http://10.0.0.9:7000/v1/models"
            )

    def test_detect_providers_probes_basalt_when_local_probe_enabled(self):
        calls = []

        def fake_probe(url, timeout=_providers._LOCAL_PROBE_TIMEOUT_S):
            calls.append(url)
            if url == _providers.get_basalt_models_url():
                return True, "Listening (2 models)"
            return False, "refused"

        expected_url = _providers.get_basalt_models_url()
        with mock.patch.object(_providers, "_probe_http_json", side_effect=fake_probe), \
                mock.patch.object(_providers, "probe_native_cli_status", return_value=dict(_NATIVE_STATUS_STUB)), \
                mock.patch.object(_providers, "_find_ccr_wrapper", return_value=None), \
                mock.patch.object(_providers, "_find_claude_bin", return_value=None):
            result = _providers.detect_providers(probe_local=True)

        self.assertEqual(calls, [_providers._VLLM_MODELS_URL, expected_url])
        self.assertFalse(
            hasattr(_providers, "_OLLAMA_TAGS_URL"),
            "Ollama tags probe URL must be gone with the provider",
        )
        basalt = result["local-basalt"]
        self.assertTrue(basalt["available"])
        self.assertEqual(basalt["transport"], "http")
        self.assertTrue(basalt["supports_anthropic_api"])
        self.assertEqual(basalt["name"], "Local Basalt")
        self.assertEqual(basalt["url"], expected_url)
        self.assertEqual(basalt["detail"], "Listening (2 models)")

    def test_detect_providers_skips_probe_when_probe_local_false(self):
        def must_not_probe(url, timeout=None):
            self.fail(f"unexpected live probe: {url}")

        with mock.patch.object(_providers, "_probe_http_json", side_effect=must_not_probe), \
                mock.patch.object(_providers, "probe_native_cli_status", return_value=dict(_NATIVE_STATUS_STUB)), \
                mock.patch.object(_providers, "_find_ccr_wrapper", return_value=None), \
                mock.patch.object(_providers, "_find_claude_bin", return_value=None):
            result = _providers.detect_providers(probe_local=False)

        basalt = result["local-basalt"]
        self.assertFalse(basalt["available"])
        self.assertEqual(basalt["transport"], "unavailable")
        self.assertEqual(basalt["detail"], "Local probe skipped")
        self.assertEqual(basalt["url"], _providers.get_basalt_models_url())

    def test_detect_providers_live_roundtrip_ephemeral_port(self):
        class _StubHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"object": "list", "data": [{"id": "qwen4-35b-a3b"}]})
                body = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            expected_url = f"http://127.0.0.1:{port}/v1/models"
            real_probe = _providers._probe_http_json

            def _scoped_probe(url, timeout=_providers._LOCAL_PROBE_TIMEOUT_S):
                if url == expected_url:
                    return real_probe(url, timeout=timeout)
                return False, "stubbed non-basalt"

            with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": f"http://127.0.0.1:{port}"}), \
                    mock.patch.object(_providers, "_probe_http_json", side_effect=_scoped_probe), \
                    mock.patch.object(_providers, "probe_native_cli_status", return_value=dict(_NATIVE_STATUS_STUB)), \
                    mock.patch.object(_providers, "_find_ccr_wrapper", return_value=None), \
                    mock.patch.object(_providers, "_find_claude_bin", return_value=None):
                result = _providers.detect_providers(probe_local=True)
        finally:
            httpd.shutdown()
            httpd.server_close()

        basalt = result["local-basalt"]
        self.assertTrue(basalt["available"], basalt["detail"])
        self.assertEqual(basalt["transport"], "http")
        self.assertEqual(basalt["url"], expected_url)
        self.assertEqual(basalt["detail"], "Listening (1 models)")
        self.assertTrue(basalt["supports_anthropic_api"])
        self.assert_home_untouched()


# ---------------------------------------------------------------------------
# 5. $0 local billing classification (providers.py & server.py)
# ---------------------------------------------------------------------------
class TestLocalBillingClassification(BasaltIsolationCase):
    def _route(self, model, local_status):
        return _providers.resolve_execution_route(
            model,
            local_status=local_status,
            ccr_status={},
            native_status=dict(_NATIVE_STATUS_STUB),
        )

    def test_resolve_execution_route_basalt_up(self):
        status = _local_status(basalt=True, detail="Listening (2 models)")
        for model in _BASALT_MODELS:
            with self.subTest(model=model):
                route = self._route(model, status)
                self.assertFalse(route["blocked"])
                self.assertEqual(route["requested_model"], model)
                self.assertEqual(route["transport"], "local_http")
                self.assertEqual(route["billing_source"], "local")
                self.assertEqual(route["billing_label"], "Local Basalt ($0)")
                self.assertEqual(route["fallback_level"], 0)
                self.assertEqual(route["steps"][0]["status"], "selected")

    def test_basalt_down_falls_back_to_local_vllm(self):
        route = self._route(
            "local-basalt",
            _local_status(vllm=True, detail="Listening (1 models)"),
        )
        self.assertFalse(route["blocked"])
        self.assertEqual(route["effective_model"], "local-vllm")
        self.assertEqual(route["transport"], "local_http")
        self.assertEqual(route["billing_source"], "local")
        self.assertEqual(route["fallback_level"], 2)
        self.assertIn("fell back to local-vllm ($0)", route["warning"])

    def test_local_vllm_down_falls_back_to_basalt(self):
        route = self._route(
            "local-vllm",
            _local_status(basalt=True, detail="Listening (2 models)"),
        )
        self.assertFalse(route["blocked"])
        self.assertEqual(route["effective_model"], "local-basalt")
        self.assertEqual(route["transport"], "local_http")
        self.assertEqual(route["billing_source"], "local")
        self.assertEqual(route["billing_label"], "Local Basalt ($0)")
        self.assertEqual(route["fallback_level"], 2)
        self.assertIn("fell back to local-basalt ($0)", route["warning"])

    def test_all_local_gpus_down_blocks(self):
        route = self._route("local-basalt", _local_status(detail="refused"))
        self.assertTrue(route["blocked"])
        self.assertEqual(route["transport"], "blocked")
        self.assertEqual(route["billing_source"], "blocked")
        self.assertEqual(route["fallback_level"], 2)
        self.assertIn("not reachable", route["reason"])

    def test_session_billing_info_basalt(self):
        self.assertEqual(
            _server._session_billing_info({"model": "local-basalt"}),
            ("local", "Local Basalt ($0)"),
        )
        self.assertEqual(
            _server._session_billing_info({"resolved_model": "Basalt/Qwen4-35B-A3B-NVFP4"}),
            ("local", "Local Basalt ($0)"),
        )
        self.assertEqual(
            _server._session_billing_info({"actual_model": "basalt/qwen4-35b-a3b"}),
            ("local", "Local Basalt ($0)"),
        )
        # Contrast: other local runtimes stay generic "Local · $0".
        self.assertEqual(
            _server._session_billing_info({"model": "local-vllm"}),
            ("local", "Local · $0"),
        )

    def test_compute_usage_stats_basalt_is_free(self):
        stats = _server._compute_usage_stats(
            "local-basalt",
            "basalt/qwen4-35b-a3b",
            {"input_tokens": 50000, "output_tokens": 10000},
        )
        self.assertEqual(stats["est_cost_usd"], 0.0)
        self.assertTrue(stats["is_local"])
        self.assertFalse(stats["is_subscription"])
        self.assertEqual(stats["provider"], "Local Basalt")
        self.assertEqual(stats["input_tokens"], 50000)
        self.assertEqual(stats["output_tokens"], 10000)
        self.assertEqual(stats["total_tokens"], 60000)

    def test_compute_usage_stats_nvfp4_alias_is_free(self):
        stats = _server._compute_usage_stats(
            "Qwen4-35B-A3B-NVFP4", "basalt/qwen4-35b-a3b", {"input_tokens": 1000}
        )
        self.assertEqual(stats["est_cost_usd"], 0.0)
        self.assertTrue(stats["is_local"])
        self.assertEqual(stats["provider"], "Local Basalt")


# ---------------------------------------------------------------------------
# 6. Recommender & UI/scripts surface sanity
# ---------------------------------------------------------------------------
class TestRecommenderAndSurface(BasaltIsolationCase):
    def test_detect_hardware_reports_basalt_runtime(self):
        hw = _recommender.detect_hardware(
            {
                "vram_gb": 32,
                "local_runtimes": {"basalt": {"available": True, "models": ["qwen4-35b-a3b"]}},
            }
        )
        self.assertEqual(hw["vram_gb"], 32.0)
        self.assertEqual(hw["tier"], "workstation")
        self.assertTrue(hw["local_runtimes"]["basalt"]["available"])
        self.assertEqual(hw["local_runtimes"]["basalt"]["models"], ["qwen4-35b-a3b"])
        self.assertFalse(hw["local_runtimes"]["vllm"]["available"])
        self.assertEqual(
            sorted(hw["local_runtimes"]),
            ["basalt", "vllm"],
            "local runtimes are Basalt + vLLM only; no ollama key",
        )
        self.assertEqual(_recommender._choose_local_runtime(hw, "auto"), "basalt")

    def test_choose_local_runtime_prefers_basalt_then_vllm(self):
        hw = _recommender.detect_hardware(
            {"vram_gb": 32, "local_runtimes": {"vllm": True}}
        )
        self.assertEqual(_recommender._choose_local_runtime(hw, "auto"), "vllm")

    def test_curated_basalt_record_maps_to_local_basalt(self):
        with tempfile.TemporaryDirectory(prefix="basalt-recommender-") as tmp:
            cache_path = pathlib.Path(tmp) / "openrouter-cache.json"
            with mock.patch.object(_recommender, "_DEFAULT_CACHE_PATH", cache_path):
                catalog = _recommender.load_model_catalog(refresh_remote=False, ccr_paths=[])
        basalt = next(m for m in catalog["models"] if m["id"] == "basalt/qwen4-35b-a3b")
        self.assertEqual(basalt["route_key"], "local-basalt")
        self.assertEqual(basalt["display_name"], "Local Basalt (Qwen4 35B-A3B)")
        self.assertEqual(basalt["provider_family"], "qwen")
        self.assertEqual(basalt["context_tokens"], 262_144)
        self.assertEqual(basalt["local_runtime"], "basalt")
        self.assertEqual(basalt["min_vram_gb"], 24)
        self.assertTrue(basalt["is_local"])
        self.assertTrue(basalt["is_free"])
        self.assertTrue(basalt["open_weights"])
        self.assertIn("scout", basalt["roles_fit"])
        self.assertGreaterEqual(catalog["stats"]["local_count"], 1)
        self.assert_home_untouched()

    def _select_options(self, select_id):
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        match = re.search(
            r'<select\b[^>]*\bid="%s"[^>]*>(.*?)</select>' % re.escape(select_id),
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match, f"select #{select_id} not found in index.html")
        return match.group(1)

    def test_pack_and_dialog_selects_offer_local_basalt(self):
        for select_id in (
            "customPackBeta",
            "customPackPup",
            "customPackScout",
            "newModel",
            "handoffTargetModel",
            "schedModel",
        ):
            with self.subTest(select_id=select_id):
                self.assertIn('value="local-basalt"', self._select_options(select_id))

    def test_ccr_preset_select_offers_basalt(self):
        self.assertIn('value="basalt"', self._select_options("ccrPresetSelect"))

    def test_start_basalt_script_shape(self):
        self.assertTrue(START_BASALT_PS1_PATH.is_file())
        raw = START_BASALT_PS1_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "must not carry a UTF-8 BOM")
        self.assertNotIn(b"\r", raw, "must use LF line endings")
        text = raw.decode("utf-8")
        self.assertIn("28672", text)  # free-VRAM warning threshold (28 GiB in MiB)
        self.assertIn("28 GiB", text)  # human-readable VRAM warning
        self.assertIn('[Alias("Host")]', text)
        self.assertIn("$BindHost", text)
        self.assertIn("qwen4-35b-a3b", text)


if __name__ == "__main__":
    unittest.main()
