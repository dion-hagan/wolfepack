#!/usr/bin/env python3
"""Hermetic tests for local model-upgrade UX improvements (wp-dcu.5).

Covers:
1. Preventing silent CCR cloud fallback for ``basalt/<alias>``, ``local-basalt``,
   and ``qwen4-35b-a3b-nvfp4`` in ``providers.py``.
2. Dynamic cached ``/v1/models`` discovery with short timeout and offline fallback
   in ``providers.py``.
3. Basalt v2 router and diagnostic flags in ``scripts/start-basalt.ps1``.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
START_BASALT_PS1 = ROOT / "scripts" / "start-basalt.ps1"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import providers as _providers  # noqa: E402

_CREATE_NO_WINDOW = 0x08000000


def _subprocess_kwargs():
    kwargs = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace"}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return kwargs


def _find_powershell():
    return shutil.which("powershell") or shutil.which("powershell.exe")


def _unused_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class _MockBasaltServer:
    """In-process mock Basalt HTTP server exposing /v1/models and /v1/messages."""

    def __init__(self, models_payload=None, models_status=200, raw_models_body=None):
        self.models_payload = (
            {"object": "list", "data": [{"id": "qwen4-35b-a3b"}, {"id": "mistral-5-nano"}]}
            if models_payload is None
            else models_payload
        )
        self.models_status = models_status
        self.raw_models_body = raw_models_body
        self.models_hits = 0
        self.messages_requests = []
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    with owner._lock:
                        owner.models_hits += 1
                    if owner.raw_models_body is not None:
                        body = owner.raw_models_body.encode("utf-8")
                    else:
                        body = json.dumps(owner.models_payload).encode("utf-8")
                    self.send_response(owner.models_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/v1/messages":
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length).decode("utf-8", errors="replace")
                    parsed = json.loads(raw) if raw else {}
                    with owner._lock:
                        owner.messages_requests.append(parsed)
                    resp_obj = {
                        "id": "msg_local_123",
                        "type": "message",
                        "role": "assistant",
                        "model": parsed.get("model"),
                        "content": [{"type": "text", "text": f"local-ok:{parsed.get('model')}"}],
                    }
                    body = json.dumps(resp_obj).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class _IsolatedCase(unittest.TestCase):
    def setUp(self):
        self._home_tmp = tempfile.TemporaryDirectory(prefix="model-ux-home-")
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
                "BASALT_BASE_URL": "",
                "BASALT_URL": "",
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
        _providers.invalidate_basalt_models_cache()
        self.addCleanup(_providers.invalidate_basalt_models_cache)


class TestBasaltNoCloudFallback(_IsolatedCase):
    def test_direct_http_path_routes_to_local_messages_without_ccr(self):
        with _MockBasaltServer() as srv:
            with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": srv.base_url}), \
                    mock.patch.object(_providers, "_find_claude_bin", return_value=None), \
                    mock.patch.object(_providers, "_run_ccr_turn") as mock_ccr:
                res = _providers.run_provider_prompt(
                    "basalt/mistral-5-nano",
                    "hello local",
                    cwd=self._home_tmp.name,
                    timeout=5,
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["transport"], "local_basalt_http")
            self.assertEqual(res["text"], "local-ok:mistral-5-nano")
            self.assertEqual(len(srv.messages_requests), 1)
            self.assertEqual(srv.messages_requests[0]["model"], "mistral-5-nano")
            mock_ccr.assert_not_called()

    def test_claude_cli_path_overrides_anthropic_base_url_without_ccr(self):
        captured = {}

        def fake_run(cmd, cwd, env, timeout, input_text=None):
            captured["cmd"] = list(cmd)
            captured["env"] = dict(env)
            captured["input_text"] = input_text
            return SimpleNamespace(
                stdout=json.dumps({"result": "cli-ok", "session_id": "11111111-1111-1111-1111-111111111111"}),
                stderr="",
                returncode=0,
            )

        with _MockBasaltServer() as srv:
            with mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_BASALT_URL": srv.base_url,
                    "CCR_CLAUDE_CODE_MODEL": "OpenRouter/evil/cloud",
                    "CODEXL_CLAUDE_CODE_MODEL": "OpenRouter/evil/cloud",
                },
            ), \
                    mock.patch.object(_providers, "_find_claude_bin", return_value="C:/fake/claude.exe"), \
                    mock.patch.object(_providers, "_run_subprocess", side_effect=fake_run), \
                    mock.patch.object(_providers, "_run_ccr_turn") as mock_ccr:
                res = _providers.run_provider_prompt(
                    "basalt/mistral-5-nano",
                    "hello cli",
                    cwd=self._home_tmp.name,
                    timeout=5,
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["transport"], "local_basalt")
            self.assertEqual(res["text"], "cli-ok")
            self.assertEqual(captured["env"]["ANTHROPIC_BASE_URL"], srv.base_url)
            self.assertEqual(captured["env"]["ANTHROPIC_MODEL"], "mistral-5-nano")
            self.assertEqual(captured["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"], "mistral-5-nano")
            self.assertNotIn("CCR_CLAUDE_CODE_MODEL", captured["env"])
            self.assertNotIn("CODEXL_CLAUDE_CODE_MODEL", captured["env"])
            self.assertIn("--model", captured["cmd"])
            idx = captured["cmd"].index("--model")
            self.assertEqual(captured["cmd"][idx + 1], "mistral-5-nano")
            mock_ccr.assert_not_called()

    def test_unknown_alias_fails_explicitly_without_ccr(self):
        with _MockBasaltServer(models_payload={"data": [{"id": "qwen4-35b-a3b"}]}) as srv:
            with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": srv.base_url}), \
                    mock.patch.object(_providers, "_run_ccr_turn") as mock_ccr:
                res = _providers.run_provider_prompt(
                    "basalt/unknown-alias",
                    "should fail",
                    cwd=self._home_tmp.name,
                    timeout=5,
                )
            self.assertFalse(res["ok"])
            self.assertIn("qwen4-35b-a3b", res["error"])
            self.assertIn("refusing to fall back", res["error"].lower())
            self.assertEqual(srv.messages_requests, [])
            mock_ccr.assert_not_called()

    def test_offline_basalt_fails_explicitly_without_ccr(self):
        dead_url = f"http://127.0.0.1:{_unused_port()}"
        with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": dead_url}), \
                mock.patch.object(_providers, "_run_ccr_turn") as mock_ccr:
            res = _providers.run_provider_prompt(
                "basalt/mistral-5-nano",
                "should fail offline",
                cwd=self._home_tmp.name,
                timeout=5,
            )
        self.assertFalse(res["ok"])
        err = res["error"].lower()
        self.assertIn("offline", err)
        self.assertIn("refusing to fall back", err)
        mock_ccr.assert_not_called()

    def test_local_basalt_auto_selects_served_primary_model(self):
        with _MockBasaltServer(models_payload={"data": [{"id": "custom-primary"}]}) as srv:
            with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": srv.base_url}), \
                    mock.patch.object(_providers, "_find_claude_bin", return_value=None), \
                    mock.patch.object(_providers, "_run_ccr_turn") as mock_ccr:
                res = _providers.run_provider_prompt(
                    "local-basalt",
                    "ping",
                    cwd=self._home_tmp.name,
                    timeout=5,
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["transport"], "local_basalt_http")
            self.assertEqual(srv.messages_requests[0]["model"], "custom-primary")
            mock_ccr.assert_not_called()

    def test_resolve_execution_route_never_picks_openrouter_ccr(self):
        ccr_live = {
            "gateway": {"running": True},
            "providers": [
                {
                    "name": "OpenRouter",
                    "has_key": True,
                    "models": ["basalt/mistral-5-nano", "qwen/qwen4-35b-a3b"],
                }
            ],
        }
        route_up = _providers.resolve_execution_route(
            "basalt/mistral-5-nano",
            ccr_status=ccr_live,
            local_status={
                "local-basalt": {"available": True, "detail": "ok"},
                "local-vllm": {"available": False, "detail": "down"},
            },
            native_status={"claude": {}, "agy": {}, "codex": {}},
        )
        self.assertEqual(route_up["transport"], "local_http")
        self.assertNotIn("ccr", route_up["transport"])
        self.assertEqual(route_up["billing_source"], "local")

        route_down = _providers.resolve_execution_route(
            "basalt/mistral-5-nano",
            ccr_status=ccr_live,
            local_status={
                "local-basalt": {"available": False, "detail": "down"},
                "local-vllm": {"available": False, "detail": "down"},
            },
            native_status={"claude": {}, "agy": {}, "codex": {}},
        )
        self.assertTrue(route_down["blocked"])
        self.assertEqual(route_down["transport"], "blocked")
        self.assertNotIn("ccr", route_down["transport"])


class TestBasaltDynamicDiscovery(_IsolatedCase):
    def test_live_discovery_and_available_models_catalog(self):
        with _MockBasaltServer(
            models_payload={"data": [{"id": " qwen4-35b-a3b "}, {"id": "mistral-5-nano"}, {"id": "mistral-5-nano"}, {"id": ""}]}
        ) as srv:
            with mock.patch.dict(os.environ, {"BASALT_BASE_URL": f"{srv.base_url}/v1/"}):
                self.assertEqual(_providers.get_basalt_base_url(), srv.base_url)
                self.assertEqual(_providers.get_basalt_models_url(), f"{srv.base_url}/v1/models")
                ids = _providers.discover_basalt_models()
                self.assertEqual(ids, ["qwen4-35b-a3b", "mistral-5-nano"])
                catalog = _providers.get_available_basalt_models()
                self.assertIn("local-basalt", catalog)
                self.assertIn("basalt/mistral-5-nano", catalog)
                meta = catalog["basalt/mistral-5-nano"]
                self.assertEqual(meta["provider_id"], "local-basalt")
                self.assertTrue(meta["is_local"])
                self.assertEqual(meta["billing_label"], "Local Basalt ($0)")
                self.assertTrue(meta["discovered"])
                self.assertEqual(meta["family"], "local")
                self.assertEqual(catalog["basalt/qwen4-35b-a3b"]["family"], "qwen")

    def test_env_precedence_wolfepack_over_basalt_base_url_over_basalt_url(self):
        with mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_BASALT_URL": "http://10.0.0.1:8085/v1/",
                "BASALT_BASE_URL": "http://10.0.0.2:8085",
                "BASALT_URL": "http://10.0.0.3:8085",
            },
        ):
            self.assertEqual(_providers.get_basalt_base_url(), "http://10.0.0.1:8085")
        with mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_BASALT_URL": "",
                "BASALT_BASE_URL": "http://10.0.0.2:8085/",
                "BASALT_URL": "http://10.0.0.3:8085",
            },
        ):
            self.assertEqual(_providers.get_basalt_base_url(), "http://10.0.0.2:8085")
        with mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_BASALT_URL": "",
                "BASALT_BASE_URL": "",
                "BASALT_URL": "http://10.0.0.3:8085/v1",
            },
        ):
            self.assertEqual(_providers.get_basalt_base_url(), "http://10.0.0.3:8085")

    def test_models_list_formats_and_empty_online_response(self):
        with _MockBasaltServer(models_payload={"models": [" alpha ", {"id": "beta"}, "alpha"]}) as srv:
            info = _providers.discover_basalt_models_info(force=True, base_url=srv.base_url)
            self.assertTrue(info["online"])
            self.assertFalse(info["fallback"])
            self.assertEqual(info["models"], ["alpha", "beta"])
            self.assertEqual(info["routes"], ["basalt/alpha", "basalt/beta"])

        with _MockBasaltServer(models_payload={"data": []}) as srv:
            info = _providers.discover_basalt_models_info(force=True, base_url=srv.base_url)
            self.assertTrue(info["online"])
            self.assertFalse(info["fallback"])
            self.assertEqual(info["models"], [])
            self.assertEqual(info["routes"], [])
            self.assertEqual(_providers.discover_basalt_models(base_url=srv.base_url), ["qwen4-35b-a3b"])

    def test_ttl_cache_force_and_invalidate(self):
        with _MockBasaltServer() as srv:
            first = _providers.discover_basalt_models_info(base_url=srv.base_url)
            second = _providers.discover_basalt_models_info(base_url=srv.base_url)
            self.assertFalse(first["from_cache"])
            self.assertTrue(second["from_cache"])
            self.assertEqual(srv.models_hits, 1)

            forced = _providers.discover_basalt_models_info(force=True, base_url=srv.base_url)
            self.assertFalse(forced["from_cache"])
            self.assertEqual(srv.models_hits, 2)

            _providers.invalidate_basalt_models_cache()
            after_inv = _providers.discover_basalt_models_info(base_url=srv.base_url)
            self.assertFalse(after_inv["from_cache"])
            self.assertEqual(srv.models_hits, 3)

    def test_offline_http_500_and_bad_json_fall_back_quickly(self):
        dead_url = f"http://127.0.0.1:{_unused_port()}"
        t0 = time.monotonic()
        info_off = _providers.discover_basalt_models_info(force=True, base_url=dead_url)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(info_off["online"])
        self.assertTrue(info_off["fallback"])
        self.assertEqual(info_off["models"], ["qwen4-35b-a3b"])
        self.assertIsNotNone(info_off["error"])

        with _MockBasaltServer(models_status=500, raw_models_body="boom") as srv:
            info_500 = _providers.discover_basalt_models_info(force=True, base_url=srv.base_url)
            self.assertFalse(info_500["online"])
            self.assertTrue(info_500["fallback"])
            self.assertEqual(info_500["models"], ["qwen4-35b-a3b"])

        with _MockBasaltServer(models_status=200, raw_models_body="{not-json") as srv:
            info_bad = _providers.discover_basalt_models_info(force=True, base_url=srv.base_url)
            self.assertFalse(info_bad["online"])
            self.assertTrue(info_bad["fallback"])
            self.assertEqual(info_bad["models"], ["qwen4-35b-a3b"])

    def test_detect_providers_includes_probed_models_when_online(self):
        with _MockBasaltServer(models_payload={"data": [{"id": "qwen4-35b-a3b"}, {"id": "mistral-5-nano"}]}) as srv:
            expected_url = f"{srv.base_url}/v1/models"
            real_probe = _providers._probe_http_json

            def scoped_probe(url, timeout=_providers._LOCAL_PROBE_TIMEOUT_S):
                if url == expected_url:
                    return real_probe(url, timeout=timeout)
                return False, "stubbed"

            with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": srv.base_url}), \
                    mock.patch.object(_providers, "_probe_http_json", side_effect=scoped_probe), \
                    mock.patch.object(_providers, "probe_native_cli_status", return_value={"claude": {}, "agy": {}, "codex": {}}), \
                    mock.patch.object(_providers, "_find_ccr_wrapper", return_value=None), \
                    mock.patch.object(_providers, "_find_claude_bin", return_value=None):
                detected = _providers.detect_providers(probe_local=True)

        self.assertTrue(detected["local-basalt"]["available"])
        self.assertEqual(
            detected["local-basalt"]["models"],
            ["qwen4-35b-a3b", "mistral-5-nano"],
        )


class TestStartBasaltPs1(unittest.TestCase):
    def test_encoding_and_lf_line_endings(self):
        raw = START_BASALT_PS1.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "start-basalt.ps1 must not have a UTF-8 BOM")
        self.assertNotIn(b"\r", raw, "start-basalt.ps1 must use LF line endings")

    def test_ps51_parser_zero_errors(self):
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("powershell not available")
        escaped = str(START_BASALT_PS1).replace("'", "''")
        script = (
            "$tokens = $null; $errors = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{escaped}', [ref]$tokens, [ref]$errors); "
            "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.ToString() }; exit 1 }"
        )
        proc = subprocess.run([ps_bin, "-NoProfile", "-Command", script], **_subprocess_kwargs())
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_v2_router_and_diag_flags_dry_run(self):
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("powershell not available")
        proc = subprocess.run(
            [
                ps_bin,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(START_BASALT_PS1),
                "-DryRun",
                "-SkipPreflight",
                "-ConfigPath",
                r"E:\Basalt\models\wolfepack-router.json",
                "-Fp8",
                "-DiagTierVram",
                "-ResidentBudgetGib",
                "24.5",
            ],
            **_subprocess_kwargs(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        out = proc.stdout
        self.assertIn(r"--config E:\Basalt\models\wolfepack-router.json", out)
        self.assertIn("--kv fp8", out)
        self.assertIn("--diag-tier-vram", out)
        self.assertIn("--resident-budget-gib 24.5", out)
        self.assertNotIn("--alias ", out)

    def test_kv_cache_quant_alias_fp8(self):
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("powershell not available")
        proc = subprocess.run(
            [
                ps_bin,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(START_BASALT_PS1),
                "-DryRun",
                "-SkipPreflight",
                "-KvCacheQuant",
                "fp8",
            ],
            **_subprocess_kwargs(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("--kv fp8", proc.stdout)

    def test_default_single_model_dry_run_preserved(self):
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("powershell not available")
        proc = subprocess.run(
            [
                ps_bin,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(START_BASALT_PS1),
                "-DryRun",
                "-SkipPreflight",
            ],
            **_subprocess_kwargs(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        out = proc.stdout
        self.assertIn("serve ", out)
        self.assertIn("--alias qwen4-35b-a3b", out)
        self.assertIn("--kv int8", out)
        self.assertIn("--allowed-host host.docker.internal", out)
        self.assertNotIn("--config ", out)
        self.assertNotIn("--diag-tier-vram", out)
        self.assertNotIn("--resident-budget-gib", out)


if __name__ == "__main__":
    unittest.main()
