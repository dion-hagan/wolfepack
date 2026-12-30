"""Hermetic tests for wp-1j5.14 zero-flag LAN node CLI, Python server launcher, and auto-loading."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LAN_NODE_PATH = REPO_ROOT / "scripts" / "lan-node.py"
SERVER_PATH = REPO_ROOT / "scripts" / "m4-lan-server.py"
PROBE_PATH = REPO_ROOT / "scripts" / "lan-node-probe.py"
BENCH_PATH = REPO_ROOT / "scripts" / "bench-lan-vs-5090.py"
GUIDE_PATH = REPO_ROOT / "packages" / "wolfeden" / "guide.html"


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lan_node = _load_mod("lan_node_wp14_test", LAN_NODE_PATH)
server = _load_mod("m4_lan_server_wp14_test", SERVER_PATH)
probe = _load_mod("lan_node_probe_wp14_test", PROBE_PATH)
bench = _load_mod("bench_lan_vs_5090_wp14_test", BENCH_PATH)


class TestLanNodeValidation(unittest.TestCase):
    def test_host_validation_rejects_ssrf_octal_hex_decimal_ula_public(self):
        rejected = [
            "0.0.0.0",
            "::",
            "[::]",
            "8.8.8.8",
            "1.1.1.1",
            "169.254.169.254",
            "fe80::1",
            "fd12:3456:789a::1",
            "fc00::1",
            "::ffff:169.254.169.254",
            "::ffff:8.8.8.8",
            "0177.0.0.1",
            "0x7f.0.0.1",
            "2130706433",
            "127.1",
            "10.0.01.1",
            "192.168.0x1.2",
            "example.com",
            "metadata.google.internal",
            "user@127.0.0.1",
        ]
        for bad in rejected:
            with self.subTest(host=bad):
                with self.assertRaises(lan_node.LanNodeError):
                    lan_node.validate_host(bad)

    def test_host_validation_allows_private_tailscale_loopback_local(self):
        allowed = [
            "127.0.0.1",
            "localhost",
            "::1",
            "[::1]",
            "10.0.0.5",
            "172.16.4.2",
            "192.168.1.42",
            "100.64.0.1",
            "100.127.255.254",
            "macbook-m4.tailnet.ts.net",
            "macbook-m4.local",
        ]
        for good in allowed:
            with self.subTest(host=good):
                out = lan_node.validate_host(good)
                self.assertTrue(bool(out))

    def test_env_and_peer_validation(self):
        self.assertEqual(lan_node.validate_env_name("WOLFEPACK_LAN_M4_TOKEN"), "WOLFEPACK_LAN_M4_TOKEN")
        for bad_env in ("lower_case", "1START", "BAD-NAME", "A"):
            with self.assertRaises(lan_node.LanNodeError):
                lan_node.validate_env_name(bad_env)
        self.assertEqual(lan_node.validate_peer_name("macbook-m4.tailnet"), "macbook-m4.tailnet")
        for bad_peer in ("-flag", "--help", "peer;rm -rf /", "peer with space"):
            with self.assertRaises(lan_node.LanNodeError):
                lan_node.validate_peer_name(bad_peer)


class TestLanNodeCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name)
        self._env_patch = mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_init_saves_non_secret_config_and_syncs_remote_nodes(self):
        models_dir = self.home / "models"
        models_dir.mkdir()
        gguf = models_dir / "Qwen4-35B-A3B-Q4_K_M.gguf"
        gguf.write_bytes(b"fake-gguf")

        buf = io.StringIO()
        fake_hw = {
            "detected": False,
            "label": "Custom Compute Node",
            "vendor": "unknown",
            "memory_gb": None,
            "unified_memory": False,
            "engine": "llama-cpp",
            "max_slots": 2,
            "ctx": 65536,
        }
        with mock.patch.object(lan_node, "detect_local_hardware", return_value=fake_hw):
            with mock.patch.object(lan_node, "detect_tailscale_ipv4", return_value="100.88.1.2"):
                with mock.patch.object(lan_node, "detect_default_gguf_model", return_value=str(gguf)):
                    with redirect_stdout(buf):
                        rc = lan_node.main(["init", "--non-interactive", "--register", "--json"])

        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        cfg_path = self.home / "lan-node.json"
        self.assertTrue(cfg_path.exists())
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["host"], "100.88.1.2")
        self.assertEqual(saved["url"], "http://100.88.1.2:8086")
        self.assertEqual(saved["port"], 8086)
        self.assertEqual(saved["engine"], "llama-cpp")
        self.assertEqual(saved["max_slots"], 2)
        self.assertEqual(saved["ctx"], 65536)
        self.assertEqual(saved["model_path"], str(gguf))
        self.assertEqual(saved["auth_token_env"], "WOLFEPACK_LAN_M4_TOKEN")
        self.assertEqual(saved["hardware_profile"], "Custom Compute Node")
        for secret_key in ("token", "api_key", "bearer_token", "secret", "password"):
            self.assertNotIn(secret_key, saved)

        reg_path = self.home / "remote-nodes.json"
        self.assertTrue(reg_path.exists())
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        self.assertEqual(reg["nodes"][0]["node_class"], "lan_compute")
        self.assertEqual(reg["nodes"][0]["base_url"], "http://100.88.1.2:8086")
        self.assertTrue(reg["nodes"][0]["enabled"])

    def test_token_generate_never_prints_raw_secret(self):
        fake_secret = "tok-super-secret-value-never-print-XYZ"
        stored = {}

        def fake_store(tok, env_name):
            stored[env_name] = tok
            return f"mock-store:{env_name}"

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.object(lan_node.secrets, "token_urlsafe", return_value=fake_secret):
            with mock.patch.object(lan_node, "store_token", side_effect=fake_store):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = lan_node.main(["token", "generate", "--json"])

        self.assertEqual(rc, 0)
        self.assertEqual(stored["WOLFEPACK_LAN_M4_TOKEN"], fake_secret)
        combined = out_buf.getvalue() + err_buf.getvalue()
        self.assertNotIn(fake_secret, combined)
        data = json.loads(out_buf.getvalue())
        self.assertTrue(data["fingerprint"].startswith("sha256:"))
        self.assertEqual(len(data["fingerprint"]), len("sha256:") + 16)

    def test_token_send_creates_and_cleans_temp_file(self):
        secret = "tok-send-secret-999"
        seen_paths = []

        def fake_run(cmd, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            self.assertEqual(cmd[:3], ["tailscale", "file", "cp"])
            tmp_p = pathlib.Path(cmd[3])
            seen_paths.append(tmp_p)
            self.assertTrue(tmp_p.exists())
            env_obj = json.loads(tmp_p.read_text(encoding="utf-8"))
            self.assertEqual(env_obj["token"], secret)
            self.assertEqual(env_obj["fingerprint"], lan_node.token_fingerprint(secret))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        out_buf = io.StringIO()
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value="tailscale"):
            with mock.patch.object(lan_node, "read_token", return_value=(secret, "env:WOLFEPACK_LAN_M4_TOKEN")):
                with mock.patch.object(lan_node.subprocess, "run", side_effect=fake_run):
                    with redirect_stdout(out_buf):
                        rc = lan_node.main(["token", "send", "macbook-m4", "--json"])

        self.assertEqual(rc, 0)
        self.assertNotIn(secret, out_buf.getvalue())
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].exists(), "transient token temp file must be wiped")

    def test_token_import_verifies_fingerprint_and_cleans_file(self):
        secret = "tok-import-secret-777"
        in_file = self.home / "incoming-tok.json"
        in_file.write_text(
            json.dumps(
                {
                    "type": "wolfepack-lan-token",
                    "version": 1,
                    "env_name": "WOLFEPACK_LAN_M4_TOKEN",
                    "fingerprint": lan_node.token_fingerprint(secret),
                    "token": secret,
                }
            ),
            encoding="utf-8",
        )
        stored = {}

        def fake_store(tok, env_name):
            stored[env_name] = tok
            return "mock-keychain"

        out_buf = io.StringIO()
        with mock.patch.object(lan_node, "store_token", side_effect=fake_store):
            with redirect_stdout(out_buf):
                rc = lan_node.main(["token", "import", str(in_file), "--json"])

        self.assertEqual(rc, 0)
        self.assertEqual(stored["WOLFEPACK_LAN_M4_TOKEN"], secret)
        self.assertNotIn(secret, out_buf.getvalue())
        self.assertFalse(in_file.exists(), "imported transfer file must be wiped")

    def test_token_status_never_leaks_raw_token(self):
        secret = "tok-status-secret-555"
        out_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"WOLFEPACK_LAN_M4_TOKEN": secret}, clear=False):
            with redirect_stdout(out_buf):
                rc = lan_node.main(["token", "status", "--json"])

        self.assertEqual(rc, 0)
        self.assertNotIn(secret, out_buf.getvalue())
        data = json.loads(out_buf.getvalue())
        self.assertTrue(data["present"])
        self.assertEqual(data["source"], "env:WOLFEPACK_LAN_M4_TOKEN")
        self.assertEqual(data["fingerprint"], lan_node.token_fingerprint(secret))

    def test_status_allowlist_strips_stray_secret_keys_and_redacts_live_token(self):
        live_tok = "tok-live-secret-status-redact-888"
        cfg_path = self.home / "lan-node.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "host": "100.64.2.3",
                    "url": "http://100.64.2.3:8086",
                    "port": 8086,
                    "engine": "llama-cpp",
                    "model_path": f"/models/{live_tok}.gguf",
                    "max_slots": 2,
                    "ctx": 65536,
                    "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
                    "hardware_profile": "Apple M4 Pro · 48 GB",
                    "auth_token": "leak-auth-token-1",
                    "access_token": "leak-access-token-2",
                    "api-key": "leak-api-key-3",
                    "secret": "leak-secret-4",
                }
            ),
            encoding="utf-8",
        )
        out_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"WOLFEPACK_LAN_M4_TOKEN": live_tok}, clear=False):
            with redirect_stdout(out_buf):
                rc = lan_node.main(["status", "--no-probe", "--json"])

        self.assertEqual(rc, 0)
        raw = out_buf.getvalue()
        for leaked in ("leak-auth-token-1", "leak-access-token-2", "leak-api-key-3", "leak-secret-4", live_tok):
            self.assertNotIn(leaked, raw)
        data = json.loads(raw)
        cfg = data["config"]
        for bad_key in ("auth_token", "access_token", "api-key", "secret"):
            self.assertNotIn(bad_key, cfg)
        self.assertEqual(cfg["model_path"], "/models/[REDACTED].gguf")

    def test_store_token_windows_has_no_setx_and_fails_closed_when_winreg_fails(self):
        src = LAN_NODE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("setx", src)

        secret = "tok-winreg-fail-123"
        fake_winreg = mock.MagicMock()
        fake_winreg.HKEY_CURRENT_USER = object()
        fake_winreg.REG_SZ = 1
        fake_winreg.CreateKey.side_effect = OSError(f"access denied {secret}")

        with mock.patch.object(lan_node.sys, "platform", "win32"):
            with mock.patch.dict("sys.modules", {"winreg": fake_winreg}):
                with mock.patch.object(lan_node.subprocess, "run") as mock_run:
                    with self.assertRaises(lan_node.LanNodeError) as ctx:
                        lan_node.store_token(secret, "WOLFEPACK_LAN_M4_TOKEN")
                    mock_run.assert_not_called()
        self.assertNotIn(secret, str(ctx.exception))

        with mock.patch.object(lan_node.sys, "platform", "win32"):
            with mock.patch.dict("sys.modules", {"winreg": None}):
                with mock.patch.object(lan_node.subprocess, "run") as mock_run:
                    with self.assertRaises(lan_node.LanNodeError) as ctx2:
                        lan_node.store_token(secret, "WOLFEPACK_LAN_M4_TOKEN")
                    mock_run.assert_not_called()
        self.assertIn("winreg", str(ctx2.exception))

    def test_token_import_dry_run_without_path_does_not_call_tailscale(self):
        out_buf = io.StringIO()
        with mock.patch.object(lan_node.subprocess, "run") as mock_run:
            with redirect_stdout(out_buf):
                rc = lan_node.main(["token", "import", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        mock_run.assert_not_called()
        data = json.loads(out_buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "dry-run")
        self.assertEqual(data["source"], "tailscale file get")


class TestM4LanServerPy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name)
        self._env_patch = mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_zero_flag_dry_run_loads_config_keychain_and_redacts_api_key(self):
        secret = "keychain-secret-abc-123"
        (self.home / "lan-node.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "host": "100.64.5.6",
                    "url": "http://100.64.5.6:8086",
                    "port": 8086,
                    "engine": "llama-cpp",
                    "model_path": "/models/Qwen4-35B-A3B-Q4_K_M.gguf",
                    "max_slots": 25,
                    "ctx": 65536,
                    "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
                }
            ),
            encoding="utf-8",
        )

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.object(server, "_read_server_token", return_value=(secret, "macos-keychain:wolfepack-lan-m4/WOLFEPACK_LAN_M4_TOKEN")):
            with mock.patch.object(server.sys, "platform", "darwin"):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = server.main(["--dry-run", "--caffeinate", "--json"])

        self.assertEqual(rc, 0)
        combined = out_buf.getvalue() + err_buf.getvalue()
        self.assertNotIn(secret, combined)
        data = json.loads(out_buf.getvalue())
        self.assertEqual(data["max_slots"], 16)  # clamped to v1.5.0 1..16 ceiling
        self.assertTrue(data["auth_set"])
        self.assertTrue(data["auth_fingerprint"].startswith("sha256:"))
        self.assertTrue(data["caffeinate"])
        self.assertEqual(data["command"][:3], ["caffeinate", "-i", "-s"])
        self.assertIn("-fa", data["command"])
        self.assertIn("[REDACTED]", data["command"])

    def test_rejects_octal_and_public_hosts(self):
        for bad in ("0177.0.0.1", "8.8.8.8", "0.0.0.0", "169.254.169.254"):
            with self.subTest(host=bad):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc = server.main(["--host", bad, "--model", "m.gguf", "--dry-run"])
                self.assertEqual(rc, 2)


class TestZeroFlagProbeAndBench(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name)
        self._env_patch = mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_probe_and_bench_fail_closed_when_unconfigured(self):
        err_p = io.StringIO()
        with redirect_stderr(err_p):
            rc_p = probe.main(["--dry-run"])
        self.assertEqual(rc_p, 2)
        self.assertIn("howl node init", err_p.getvalue())

        err_b = io.StringIO()
        with redirect_stderr(err_b):
            rc_b = bench.main(["--dry-run"])
        self.assertEqual(rc_b, 2)
        self.assertIn("howl node init", err_b.getvalue())

    def test_probe_and_bench_autoload_from_lan_node_json(self):
        (self.home / "lan-node.json").write_text(
            json.dumps(
                {
                    "url": "http://100.64.9.9:8086",
                    "auth_token_env": "CUSTOM_LAN_TOKEN",
                }
            ),
            encoding="utf-8",
        )
        out_p = io.StringIO()
        with redirect_stdout(out_p):
            rc_p = probe.main(["--dry-run", "--json"])
        self.assertEqual(rc_p, 0)
        p_data = json.loads(out_p.getvalue())
        self.assertEqual(p_data["base_url"], "http://100.64.9.9:8086")
        self.assertEqual(p_data["auth"]["env_var"], "CUSTOM_LAN_TOKEN")

        out_b = io.StringIO()
        with redirect_stdout(out_b):
            rc_b = bench.main(["--dry-run", "--json"])
        self.assertEqual(rc_b, 0)
        b_data = json.loads(out_b.getvalue())
        self.assertEqual(b_data["plan"]["lan_url"], "http://100.64.9.9:8086")

    def test_probe_and_bench_fallback_to_remote_nodes_json(self):
        (self.home / "remote-nodes.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "nodes": [
                        {
                            "node_id": "m4-pro-48g",
                            "node_class": "lan_compute",
                            "base_url": "http://100.70.1.2:8086",
                            "credential_env_ref": "WOLFEPACK_LAN_M4_TOKEN",
                            "enabled": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        out_p = io.StringIO()
        with redirect_stdout(out_p):
            rc_p = probe.main(["--dry-run", "--json"])
        self.assertEqual(rc_p, 0)
        self.assertEqual(json.loads(out_p.getvalue())["base_url"], "http://100.70.1.2:8086")

        out_b = io.StringIO()
        with redirect_stdout(out_b):
            rc_b = bench.main(["--dry-run", "--json"])
        self.assertEqual(rc_b, 0)
        self.assertEqual(json.loads(out_b.getvalue())["plan"]["lan_url"], "http://100.70.1.2:8086")

    def test_guide_html_mentions_howl_node_commands(self):
        guide_text = GUIDE_PATH.read_text(encoding="utf-8")
        for cmd in ("howl node init", "howl node serve", "howl node probe", "howl node bench", "howl node status"):
            self.assertIn(cmd, guide_text)


if __name__ == "__main__":
    unittest.main()
