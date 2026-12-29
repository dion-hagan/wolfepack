"""Hermetic tests for wp-1j5.11 M4 MacBook LAN Compute Node deliverables."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "specs" / "m4-macbook-lan-compute-setup.md"
LAUNCHER_PATH = REPO_ROOT / "scripts" / "m4-lan-server.py"
# wp-pi2.3: launcher logic moved to the hardware-neutral compute-server.py;
# m4-lan-server.py is kept as a thin backward-compatible wrapper.
COMPUTE_SERVER_PATH = REPO_ROOT / "scripts" / "compute-server.py"
PROBE_PATH = REPO_ROOT / "scripts" / "lan-node-probe.py"
BENCH_PATH = REPO_ROOT / "scripts" / "bench-lan-vs-5090.py"


def _load_script_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_script_module("lan_node_probe_test_mod", PROBE_PATH)
bench = _load_script_module("bench_lan_vs_5090_test_mod", BENCH_PATH)


def _read_bytes(path: pathlib.Path) -> bytes:
    return path.read_bytes()


def _assert_lf_no_bom(tc: unittest.TestCase, path: pathlib.Path) -> str:
    raw = _read_bytes(path)
    tc.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
    tc.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings only")
    return raw.decode("utf-8")


class TestLanNodeProbe(unittest.TestCase):
    def test_ssrf_blocks_metadata_public_and_non_http(self):
        blocked = [
            "http://169.254.169.254/latest/meta-data",
            "http://[fe80::1]:8086",
            "http://8.8.8.8:8086",
            "http://1.1.1.1:8086",
            "file:///etc/passwd",
            "ftp://192.168.1.10:21",
            "http://0.0.0.0:8086",
            "http://[::]:8086",
            "http://user:pass@127.0.0.1:8086",
            "https://example.com/v1/models",
            "http://[::ffff:169.254.169.254]:8086",
        ]
        for url in blocked:
            with self.subTest(url=url):
                with self.assertRaises(probe.ProbeConfigError):
                    probe.validate_endpoint_url(url, allow_public=False)

    def test_ssrf_allows_loopback_rfc1918_tailscale_local(self):
        allowed = [
            "http://127.0.0.1:8085",
            "http://localhost:8086/",
            "http://[::1]:8086",
            "http://10.10.0.5:8086",
            "http://172.16.5.20:8086",
            "http://192.168.100.2:8086",
            "http://100.64.0.1:8086",
            "http://100.127.255.254:8086",
            "https://macbook-m4.tailnet.ts.net:8086",
            "http://macbook-m4.local:8086",
        ]
        for url in allowed:
            with self.subTest(url=url):
                cleaned = probe.validate_endpoint_url(url, allow_public=False)
                self.assertTrue(cleaned.startswith(("http://", "https://")))

    def test_allow_public_still_blocks_link_local_metadata(self):
        self.assertEqual(
            probe.validate_endpoint_url("https://example.com/", allow_public=True),
            "https://example.com",
        )
        with self.assertRaises(probe.ProbeConfigError):
            probe.validate_endpoint_url("http://169.254.169.254", allow_public=True)

    def test_dry_run_makes_zero_network_calls_and_redacts_token(self):
        secret = "super-secret-lan-token-12345"

        def fail_transport(*args, **kwargs):
            raise AssertionError("transport must never be called in --dry-run")

        buf = io.StringIO()
        with mock.patch.dict("os.environ", {"WOLFEPACK_LAN_M4_TOKEN": secret}, clear=False):
            with redirect_stdout(buf):
                rc = probe.main(
                    [
                        "--url",
                        "http://100.64.0.10:8086",
                        "--check-anthropic",
                        "--dry-run",
                        "--json",
                    ]
                )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertNotIn(secret, out)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "dry-run")
        self.assertTrue(payload["auth"]["configured"])
        self.assertTrue(payload["auth"]["fingerprint"].startswith("sha256:"))
        self.assertEqual(payload["auth"]["header_redacted"], "Bearer [REDACTED]")

        res = probe.probe_node(
            "http://100.64.0.10:8086",
            token=secret,
            dry_run=True,
            transport=fail_transport,
        )
        self.assertTrue(res["ok"])
        self.assertNotIn(secret, json.dumps(res))

    def test_mock_probe_parses_models_chat_and_anthropic_and_redacts_errors(self):
        secret = "tok-never-print-987654"
        seen = []

        def fake_transport(method, url, headers, body, timeout):
            seen.append((method, url, dict(headers)))
            if url.endswith("/health"):
                return 200, {"content-type": "application/json"}, b'{"status":"ok"}'
            if url.endswith("/v1/models"):
                data = {"data": [{"id": "qwen4-35b-a3b-4bit"}]}
                return 200, {"content-type": "application/json"}, json.dumps(data).encode("utf-8")
            if url.endswith("/v1/chat/completions"):
                data = {
                    "choices": [{"message": {"content": "OK"}}],
                    "usage": {"completion_tokens": 2},
                }
                return 200, {"content-type": "application/json"}, json.dumps(data).encode("utf-8")
            if url.endswith("/v1/messages"):
                data = {"id": "msg_1", "type": "message", "content": [{"type": "text", "text": "OK"}]}
                return 200, {"content-type": "application/json"}, json.dumps(data).encode("utf-8")
            return 404, {}, b""

        res = probe.probe_node(
            "http://100.80.1.2:8086",
            token=secret,
            check_anthropic=True,
            transport=fake_transport,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["models"], ["qwen4-35b-a3b-4bit"])
        self.assertTrue(res["checks"]["health"]["ok"])
        self.assertTrue(res["checks"]["models"]["ok"])
        self.assertTrue(res["checks"]["chat_completions"]["ok"])
        self.assertEqual(res["checks"]["chat_completions"]["completion_tokens"], 2)
        self.assertTrue(res["checks"]["anthropic_messages"]["ok"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertNotIn(secret, probe.format_report_text(res))
        self.assertEqual(len(seen), 4)
        self.assertEqual(seen[1][2].get("Authorization"), f"Bearer {secret}")

    def test_error_redacts_raw_token(self):
        secret = "tok-leak-in-exc-42"

        def boom_transport(method, url, headers, body, timeout):
            raise RuntimeError(f"bad header Bearer {secret}")

        res = probe.probe_node("http://127.0.0.1:8086", token=secret, transport=boom_transport)
        self.assertFalse(res["ok"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertIn("[REDACTED]", res["checks"]["models"]["error"])


class TestBenchLanVs5090(unittest.TestCase):
    def test_parse_slots_validation(self):
        self.assertEqual(bench.parse_slots("2,1,2"), [1, 2])
        with self.assertRaises(bench._probe.ProbeConfigError):
            bench.parse_slots("0")
        with self.assertRaises(bench._probe.ProbeConfigError):
            bench.parse_slots("abc")

    def test_dry_run_plan_and_no_network(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bench.main(
                [
                    "--local-url",
                    "http://127.0.0.1:8085",
                    "--lan-url",
                    "http://100.64.0.2:8086",
                    "--slots",
                    "1,2",
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["plan"]["prompt_ids"], ["short_edit", "diff_review", "structured_json"])
        self.assertEqual(report["plan"]["slots"], [1, 2])
        self.assertEqual(report["plan"]["total_requests_per_endpoint"], 6)
        md = bench.format_markdown_scorecard(report)
        self.assertIn("RTX 5090 vs M4 MacBook LAN", md)

    def test_mock_matched_benchmark_and_scorecard_output(self):
        def fake_transport(method, url, headers, body, timeout):
            if url.endswith("/v1/models"):
                model = "qwen4-5090" if "8085" in url else "qwen4-m4-4bit"
                return 200, {}, json.dumps({"data": [{"id": model}]}).encode("utf-8")
            if url.endswith("/v1/chat/completions"):
                import time as _t

                _t.sleep(0.002)
                prompt_ms = 12.5 if "8085" in url else 35.0
                tokens = 96 if "8085" in url else 64
                payload = {
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"completion_tokens": tokens},
                    "timings": {"prompt_ms": prompt_ms},
                }
                return 200, {}, json.dumps(payload).encode("utf-8")
            return 404, {}, b""

        report = bench.run_benchmark(
            "http://127.0.0.1:8085",
            "http://100.64.0.2:8086",
            lan_token="secret-bench-tok",
            slots=[1, 2],
            transport=fake_transport,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["mode"], "live")
        self.assertNotIn("secret-bench-tok", json.dumps(report))
        for key in ("local_5090", "lan_m4"):
            ep = report["endpoints"][key]
            self.assertTrue(ep["ok"])
            self.assertEqual(ep["slots"]["1"]["ok_count"], 3)
            self.assertEqual(ep["slots"]["2"]["ok_count"], 3)
            self.assertGreater(ep["slots"]["1"]["total_tokens"], 0)
            self.assertIsNotNone(ep["degradation_ratio_2v1"])

        md = bench.format_markdown_scorecard(report)
        self.assertIn("qwen4-5090", md)
        self.assertIn("qwen4-m4-4bit", md)
        self.assertIn("2v1 Deg. Ratio", md)

        with tempfile.TemporaryDirectory() as td:
            out_md = pathlib.Path(td) / "scorecard.md"
            out_md.write_text(md, encoding="utf-8", newline="\n")
            self.assertIn("RTX 5090 vs M4 MacBook LAN", out_md.read_text(encoding="utf-8"))


class TestM4LauncherAndDocContracts(unittest.TestCase):
    def test_launcher_static_contracts(self):
        # wp-pi2.3: the launcher logic lives in scripts/compute-server.py
        # (hardware-neutral); scripts/m4-lan-server.py is a thin wrapper.
        text = _assert_lf_no_bom(self, COMPUTE_SERVER_PATH)
        self.assertTrue(text.startswith("#!/usr/bin/env python3\n"))
        self.assertIn('DEFAULT_HOST = "127.0.0.1"', text)
        self.assertIn("--allow-wildcard", text)
        self.assertIn("--engine", text)
        self.assertIn('"llama-cpp", "mlx-lm", "vllm", "basalt", "ollama"', text)
        self.assertIn("--max-slots", text)
        self.assertIn("--ctx", text)
        self.assertIn("--auth-token-env", text)
        self.assertIn("--caffeinate", text)
        self.assertIn("--dry-run", text)
        # Redacts --api-key in display command
        self.assertIn('["--api-key", "[REDACTED]"]', text)
        self.assertIn("validate_host", text)
        self.assertIn("clamp_max_slots", text)

        wrapper_text = _assert_lf_no_bom(self, LAUNCHER_PATH)
        self.assertTrue(wrapper_text.startswith("#!/usr/bin/env python3\n"))
        self.assertIn("compute-server.py", wrapper_text)
        self.assertIn("deprecated", wrapper_text.lower())
        # The wrapper re-exports the legacy public surface.
        for symbol in (
            "resolve_launch_config",
            "build_parser",
            "main",
            "DEFAULT_MAX_SLOTS",
            "DEFAULT_CTX",
            "DEFAULT_PORT",
            "DEFAULT_HOST",
            "DEFAULT_ENGINE",
            "EXIT_OK",
            "EXIT_ERROR",
            "EXIT_CONFIG_ERROR",
        ):
            self.assertIn(symbol, wrapper_text)

    def test_setup_doc_contracts_and_no_personal_data(self):
        text = _assert_lf_no_bom(self, DOC_PATH)
        for token in ("32 GB", "48 GB", "64 GB", "mlx-lm", "llama.cpp", "ollama", "WOLFEPACK_LAN_M4_TOKEN"):
            self.assertIn(token, text)
        self.assertIn("scripts/lan-node.py", text)
        self.assertIn("scripts/lan-node-probe.py", text)
        self.assertIn("scripts/bench-lan-vs-5090.py", text)
        self.assertIn("scripts/m4-lan-server.py", text)
        # Zero personal emails
        self.assertIsNone(re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text))
        # Zero concrete private LAN host IPs (only CIDR /0..32 allowed plus 127.0.0.1 loopback)
        ip_matches = re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?\b", text)
        for ip, cidr in ip_matches:
            if ip in ("127.0.0.1", "0.0.0.0"):
                continue
            self.assertTrue(bool(cidr), f"unexpected literal IP without CIDR in doc: {ip}")

    def test_m4_pro_48gb_default_profile_and_launcher_defaults(self):
        doc_text = _assert_lf_no_bom(self, DOC_PATH)
        self.assertIn("Apple M4 Pro", doc_text)
        self.assertIn("Default / Primary Target Profile", doc_text)
        self.assertIn("**48 GB (Default / Primary)**", doc_text)
        self.assertIn("65536", doc_text)
        self.assertIn("98304", doc_text)
        self.assertIn("--max-slots 2", doc_text)
        # Preserve portability rows for 32 GB and 64 GB in the sizing table
        self.assertIn("| **32 GB** |", doc_text)
        self.assertIn("| **48 GB (Default / Primary)** |", doc_text)
        self.assertIn("| **64 GB** |", doc_text)

        # wp-pi2.3: the M4 Pro 48 GB historical note survives in the wrapper
        # docstring; the sizing defaults live in compute-server.py.
        launcher_text = _assert_lf_no_bom(self, LAUNCHER_PATH)
        self.assertIn("Apple M4 Pro", launcher_text)
        self.assertIn("48 GB", launcher_text)
        self.assertIn("Qwen4-35B-A3B", launcher_text)

        compute_text = _assert_lf_no_bom(self, COMPUTE_SERVER_PATH)
        self.assertIn("DEFAULT_MAX_SLOTS = 2", compute_text)
        self.assertIn("DEFAULT_CTX = 65536", compute_text)


if __name__ == "__main__":
    unittest.main()
