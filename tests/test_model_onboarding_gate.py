#!/usr/bin/env python3
"""Parameterized onboarding gate for every registered WolfePack model & transport (wp-dcu.9).

Ensures that NO newly added model alias or CLI/HTTP transport can bypass:
  1. Catalog & route registration (PROVIDER_MODELS, provider_for_model,
     is_supported_model_id, resolve_execution_route, Go BuiltinRouteKeys parity).
  2. Shared WolfePack standing-rules / guidelines inheritance (sync-skills.py
     fanout targets + TRANSPORT_ONBOARDING_CONTRACT).
  3. Windows no-flash console suppression (CREATE_NO_WINDOW + STARTUPINFO SW_HIDE,
     never DETACHED_PROCESS; zero creationflags on POSIX).
  4. Permission-mode enforcement (`plan`, `manual`, `default` never escalate to
     `--dangerously-skip-permissions` or `--full-auto`) and `CLAUDECODE` env strip.
  5. Living onboarding checklist documentation in `docs/teams-and-models.md`.

Hermeticity: state paths are redirected by `tests/_isolation.py`; subprocesses
and network calls are strictly mocked.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
GO_CONFIG_PATH = REPO_ROOT / "packages" / "howl" / "internal" / "config" / "config.go"
SYNC_SKILLS_PATH = REPO_ROOT / "scripts" / "sync-skills.py"
RULES_TEMPLATE_PATH = REPO_ROOT / "templates" / "antigravity-plugin-AGENTS.md"
ONBOARDING_DOC_PATH = REPO_ROOT / "docs" / "teams-and-models.md"

for _p in (str(REPO_ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import providers as _providers  # noqa: E402

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008


def _parse_go_builtin_route_keys() -> dict[str, str]:
    text = GO_CONFIG_PATH.read_text(encoding="utf-8")
    m = re.search(r"var BuiltinRouteKeys = map\[string\]string\s*\{(.*?)\n\}", text, re.S)
    assert m, "BuiltinRouteKeys block not found in packages/howl/internal/config/config.go"
    entries: dict[str, str] = {}
    for line in m.group(1).splitlines():
        kv = re.match(r'^\s*"([^"]+)"\s*:\s*"([^"]+)"\s*,\s*$', line)
        if kv:
            entries[kv.group(1)] = kv.group(2)
    return entries


class TestRegisteredModelsOnboardingGate(unittest.TestCase):
    def test_all_registered_provider_models_pass_onboarding_contract(self):
        self.assertTrue(_providers.PROVIDER_MODELS, "PROVIDER_MODELS is empty")
        self.assertEqual(_providers.validate_all_registered_models(), {})

        native_stub = {
            "claude": {"installed": True, "authenticated": True, "detail": "Signed in"},
            "agy": {"installed": True, "authenticated": True, "detail": "Signed in"},
            "codex": {"installed": True, "authenticated": True, "detail": "Signed in"},
        }
        ccr_stub = {"running": True, "models": ["qwen4", "deepseek", "glm", "glm-pro"]}
        local_stub = {
            "local-basalt": {"available": True, "models": ["qwen4-35b-a3b"]},
            "local-vllm": {"available": True, "models": ["qwen4-35b-a3b"]},
        }
        for model_id in sorted(_providers.PROVIDER_MODELS):
            with self.subTest(model=model_id):
                self.assertEqual(_providers.validate_model_onboarding(model_id), [])
                route = _providers.resolve_execution_route(
                    model_id,
                    native_status=native_stub,
                    ccr_status=ccr_stub,
                    local_status=local_stub,
                )
                self.assertIsInstance(route, dict)
                self.assertIn("transport", route)
                exec_transport = _providers.ROUTE_TO_EXECUTION_TRANSPORT.get(
                    route["transport"], route["transport"]
                )
                self.assertIn(exec_transport, _providers.TRANSPORT_ONBOARDING_CONTRACT)

    def test_every_contract_transport_is_referenced_by_at_least_one_registered_model(self):
        referenced = set()
        for model_id in _providers.PROVIDER_MODELS:
            referenced.update(_providers.expected_transports_for_model(model_id))
        self.assertEqual(
            referenced,
            set(_providers.TRANSPORT_ONBOARDING_CONTRACT.keys()),
            "TRANSPORT_ONBOARDING_CONTRACT must match the exact set of transports used by PROVIDER_MODELS",
        )

    def test_onboarding_gate_rejects_unregistered_model_or_missing_transport_contract(self):
        # Negative mutation test: adding a model without an execution transport handler
        # MUST fail validate_all_registered_models().
        rogue_entry = {
            "id": "rogue-model",
            "label": "Rogue Model",
            "provider_id": "openrouter",
            "family": "rogue",
            "context_window": 128_000,
            "is_local": False,
            "is_subscription": False,
        }
        with mock.patch.dict(_providers.PROVIDER_MODELS, {"rogue-model": rogue_entry}, clear=False):
            violations = _providers.validate_all_registered_models()
        self.assertIn("rogue-model", violations)
        self.assertTrue(
            any("no execution transport handler" in msg for msg in violations["rogue-model"]),
            violations["rogue-model"],
        )

        # Negative mutation test: stripping standing_rules_target or no_flash_wrapper
        # from a registered transport contract MUST fail validate_model_onboarding().
        broken_agy = dict(_providers.TRANSPORT_ONBOARDING_CONTRACT["agy_cli"])
        broken_agy["standing_rules_target"] = ""
        broken_agy["no_flash_wrapper"] = ""
        with mock.patch.dict(_providers.TRANSPORT_ONBOARDING_CONTRACT, {"agy_cli": broken_agy}, clear=False):
            errs = _providers.validate_model_onboarding("antigravity-helium")
        self.assertTrue(any("standing_rules_target" in e for e in errs), errs)
        self.assertTrue(any("no_flash_wrapper" in e for e in errs), errs)

    def test_go_builtin_route_keys_align_with_python_provider_catalog(self):
        go_keys = _parse_go_builtin_route_keys()
        self.assertGreaterEqual(len(go_keys), 20)
        for key in sorted(go_keys):
            with self.subTest(go_model=key):
                provider = _providers.provider_for_model(key)
                self.assertIn(
                    provider,
                    _providers.PROVIDER_ORDER,
                    f"Go BuiltinRouteKeys[{key!r}] mapped to unknown provider {provider!r}",
                )
                transports = _providers.expected_transports_for_model(key)
                self.assertTrue(
                    transports,
                    f"Go BuiltinRouteKeys[{key!r}] has no Python execution transport handler",
                )
                for t_id in transports:
                    self.assertIn(t_id, _providers.TRANSPORT_ONBOARDING_CONTRACT)


class TestTransportRuntimeOnboardingGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="onboard-gate-")
        self.addCleanup(self._tmp.cleanup)
        self.cwd = pathlib.Path(self._tmp.name)

    def _run_transport_capture(self, model, os_name="nt", permission_mode="acceptEdits"):
        """Execute run_provider_prompt with mocked subprocess.run and return (res, call_args, call_kwargs)."""
        agy_stdout = json.dumps({
            "status": "SUCCESS",
            "response": "ok",
            "conversation_id": "11111111-2222-3333-4444-555555555555",
        })
        claude_stdout = json.dumps({
            "result": "ok",
            "session_id": "11111111-2222-3333-4444-555555555555",
        })
        fake_stdout = agy_stdout if (model.startswith("antigravity-") or model == "helium") else claude_stdout
        fake_proc = SimpleNamespace(returncode=0, stdout=fake_stdout, stderr="")

        fake_wrapper = self.cwd / ("fake-ccr.cmd" if os_name == "nt" else "fake-ccr.sh")
        fake_wrapper.write_text("stub\n", encoding="utf-8")

        native_probe = {
            "claude": {"installed": True, "authenticated": True, "bin_path": "C:/fake/claude.exe"},
            "agy": {"installed": True, "authenticated": True, "bin_path": "C:/fake/agy.exe"},
            "codex": {"installed": True, "authenticated": True, "bin_path": "C:/fake/codex.exe"},
        }
        real_path_cls = type(self.cwd)
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}, clear=False), \
                mock.patch.object(pathlib, "Path", real_path_cls), \
                mock.patch.object(os, "name", os_name), \
                mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
                mock.patch.object(_providers, "probe_native_cli_status", return_value=native_probe), \
                mock.patch.object(_providers, "_find_agy_bin", return_value="C:/fake/agy.exe"), \
                mock.patch.object(_providers, "_find_claude_bin", return_value="C:/fake/claude.exe"), \
                mock.patch.object(_providers, "_find_codex_bin", return_value="C:/fake/codex.exe"), \
                mock.patch.object(_providers, "_find_ccr_wrapper", return_value=fake_wrapper), \
                mock.patch.object(_providers, "build_ccr_settings_override", return_value=None), \
                mock.patch.object(
                    _providers,
                    "discover_basalt_models_info",
                    return_value={"online": True, "models": ["qwen4-35b-a3b"], "error": None},
                ), \
                mock.patch.object(subprocess, "run", return_value=fake_proc) as mock_run:
            res = _providers.run_provider_prompt(
                model,
                "verify onboarding gate",
                cwd=str(self.cwd),
                permission_mode=permission_mode,
                timeout=10,
            )
            self.assertTrue(mock_run.called, f"subprocess.run was not called for model={model}")
            return res, list(mock_run.call_args.args[0]), dict(mock_run.call_args.kwargs)

    def test_every_cli_transport_enforces_no_flash_and_strips_claudecode(self):
        # Representative model for every CLI transport in providers.py:
        # agy_cli, native claude, codex cli, local_basalt, ccr/openrouter.
        cases = (
            ("antigravity-helium", "agy_cli"),
            ("claude-sonnet", "native"),
            ("codex-mini", "cli"),
            ("local-basalt", "local_basalt"),
            ("qwen4", "ccr"),
        )
        exercised_transports = set()
        for model, expected_transport in cases:
            with self.subTest(model=model, os_name="nt"):
                res, _cmd, kw = self._run_transport_capture(model, os_name="nt")
                self.assertEqual(res["transport"], expected_transport, res)
                exercised_transports.add(res["transport"])
                flags = kw.get("creationflags", 0)
                self.assertTrue(flags & CREATE_NO_WINDOW, f"{model}: missing CREATE_NO_WINDOW")
                self.assertFalse(flags & DETACHED_PROCESS, f"{model}: forbidden DETACHED_PROCESS")
                self.assertNotIn("CLAUDECODE", kw.get("env") or {})

            with self.subTest(model=model, os_name="posix"):
                res, _cmd, kw = self._run_transport_capture(model, os_name="posix")
                self.assertEqual(res["transport"], expected_transport, res)
                self.assertNotIn("creationflags", kw)
                self.assertNotIn("CLAUDECODE", kw.get("env") or {})

        # Also exercise the remaining 3 transports in TRANSPORT_ONBOARDING_CONTRACT:
        # sdk (in-process Antigravity SDK), openrouter (CCR fallback when native CLI is absent),
        # and local_basalt_http (HTTP fallback when Claude CLI is absent).
        # Pass an unsandboxed Alpha tier so Gate 0.2's Pup sandbox does not bypass the in-process SDK.
        with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=(True, "sdk-ok", None)):
            res_sdk = _providers.run_provider_prompt(
                "antigravity-helium",
                "hello",
                cwd=str(self.cwd),
                timeout=5,
                extra_env={"WOLFEDEN_TIER": "alpha"},
            )
        self.assertEqual(res_sdk["transport"], "sdk")
        exercised_transports.add(res_sdk["transport"])

        fake_wrapper = self.cwd / "fake-or-ccr.cmd"
        fake_wrapper.write_text("stub\n", encoding="utf-8")
        fake_proc = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"result": "or-ok", "session_id": "11111111-2222-3333-4444-555555555555"}),
            stderr="",
        )
        with mock.patch.object(os, "name", "nt"), \
                mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
                mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"installed": False, "authenticated": False}}), \
                mock.patch.object(_providers, "_find_agy_bin", return_value=None), \
                mock.patch.object(_providers, "_find_ccr_wrapper", return_value=fake_wrapper), \
                mock.patch.object(_providers, "build_ccr_settings_override", return_value=None), \
                mock.patch.object(subprocess, "run", return_value=fake_proc) as mock_run:
            res_or = _providers.run_provider_prompt("antigravity-pro", "hello", cwd=str(self.cwd), timeout=5)
        self.assertEqual(res_or["transport"], "openrouter")
        self.assertTrue(mock_run.call_args.kwargs.get("creationflags", 0) & CREATE_NO_WINDOW)
        exercised_transports.add(res_or["transport"])

        with mock.patch.object(_providers, "_find_claude_bin", return_value=None), \
                mock.patch.object(
                    _providers,
                    "discover_basalt_models_info",
                    return_value={"online": True, "models": ["qwen4-35b-a3b"], "error": None},
                ), \
                mock.patch.object(
                    _providers,
                    "_run_basalt_http_messages",
                    return_value=(True, "http-ok", None, None),
                ):
            res_http = _providers.run_provider_prompt("local-basalt", "hello", cwd=str(self.cwd), timeout=5)
        self.assertEqual(res_http["transport"], "local_basalt_http")
        exercised_transports.add(res_http["transport"])

        self.assertEqual(
            exercised_transports,
            set(_providers.TRANSPORT_ONBOARDING_CONTRACT.keys()),
            "Every TRANSPORT_ONBOARDING_CONTRACT entry must be exercised at runtime",
        )

    def test_restricted_permission_modes_never_auto_approve_any_transport(self):
        for perm in ("plan", "manual", "default"):
            with self.subTest(transport="agy_cli", perm=perm):
                _res, cmd, _kw = self._run_transport_capture("antigravity-helium", permission_mode=perm)
                self.assertNotIn("--dangerously-skip-permissions", cmd)

            with self.subTest(transport="codex_cli", perm=perm):
                _res, cmd, _kw = self._run_transport_capture("codex-mini", permission_mode=perm)
                self.assertNotIn("--full-auto", cmd)


class TestStandingRulesAndOnboardingDocGate(unittest.TestCase):
    def test_sync_skills_covers_all_cli_standing_rules_targets(self):
        self.assertTrue(RULES_TEMPLATE_PATH.is_file(), "templates/antigravity-plugin-AGENTS.md missing")
        sync_text = SYNC_SKILLS_PATH.read_text(encoding="utf-8")
        self.assertIn("wolfepack-standing-rules.md", sync_text)
        self.assertIn("plugins", sync_text)
        self.assertIn("AGENTS.md", sync_text)
        self.assertIn('VALID_TARGETS = ("claude", "antigravity", "codex")', sync_text)

    def test_onboarding_checklist_documented(self):
        doc = ONBOARDING_DOC_PATH.read_text(encoding="utf-8")
        for required_marker in (
            "New Model & Transport Onboarding Checklist",
            "test_model_onboarding_gate.py",
            "test_win_no_flash.py",
            "procutil.HideWindow",
            "win_no_flash_subprocess_kwargs",
        ):
            self.assertIn(required_marker, doc, f"docs/teams-and-models.md missing {required_marker!r}")


if __name__ == "__main__":
    unittest.main()
