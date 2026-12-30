"""Hermetic tests for wp-pi2.3: hardware auto-detection, the hardware-neutral
compute-server launcher, the m4-lan-server.py compatibility wrapper, the
generalized start-basalt.ps1, and howl node dispatch wiring.

Every test is hermetic: WOLFEPACK_HOME points at a temp dir, hardware probes
and token readers are mocked, and no real inference server is ever started
(launcher runs use --dry-run; the one subprocess test is a PowerShell
-DryRun/-SkipPreflight invocation, skipped when PowerShell is unavailable).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LAN_NODE_PATH = REPO_ROOT / "scripts" / "lan-node.py"
COMPUTE_SERVER_PATH = REPO_ROOT / "scripts" / "compute-server.py"
M4_WRAPPER_PATH = REPO_ROOT / "scripts" / "m4-lan-server.py"
START_BASALT_PS1 = REPO_ROOT / "scripts" / "start-basalt.ps1"
HOWL_NODE_GO = REPO_ROOT / "packages" / "howl" / "internal" / "cli" / "node.go"


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compute_server = _load_mod("compute_server_pi23_test", COMPUTE_SERVER_PATH)
wrapper = _load_mod("m4_lan_server_pi23_test", M4_WRAPPER_PATH)
lan_node = _load_mod("lan_node_pi23_test", LAN_NODE_PATH)

FALLBACK_HW = {
    "detected": False,
    "label": "Custom Compute Node",
    "vendor": "unknown",
    "memory_gb": None,
    "engine": "llama-cpp",
    "max_slots": 2,
    "ctx": 65536,
}

NVIDIA_5090_HW = {
    "detected": True,
    "label": "NVIDIA RTX 5090 · 32 GB",
    "vendor": "nvidia",
    "unified_memory": False,
    "memory_gb": 32,
    "engine": "basalt",
    "max_slots": 4,
    "ctx": 131072,
}


def _assert_lf_no_bom(tc: unittest.TestCase, path: pathlib.Path) -> str:
    raw = path.read_bytes()
    tc.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
    tc.assertNotIn(b"\r", raw, f"{path.name} must use LF line endings only")
    return raw.decode("utf-8")


def _find_powershell():
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _make_probe_fake(
    apple_mem=None,
    apple_brand=None,
    nvidia=None,
    rocm=None,
    vulkan=None,
):
    """Fake _run_probe_cmd dispatcher; records (argv, timeout) per call."""
    calls = []

    def fake(argv, timeout=3.0):
        calls.append((list(argv), timeout))
        joined = " ".join(argv)
        tool = argv[0] if argv else ""
        if tool == "sysctl":
            if "hw.memsize" in joined:
                return apple_mem
            if "brand_string" in joined:
                return apple_brand
            return None
        if tool == "nvidia-smi":
            return nvidia
        if tool == "rocm-smi":
            return rocm
        if tool == "vulkaninfo":
            return vulkan
        return None

    return fake, calls


class _HermeticCase(unittest.TestCase):
    """Temp WOLFEPACK_HOME + helpers shared by the launcher/init tests."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name)
        patcher = mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def write_saved_config(self, **overrides) -> dict:
        cfg = {
            "version": 1,
            "host": "127.0.0.1",
            "url": "http://127.0.0.1:8086",
            "port": 8086,
            "engine": "llama-cpp",
            "model_path": "/models/Qwen4-35B-A3B-Q4_K_M.gguf",
            "max_slots": 2,
            "ctx": 65536,
            "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
            "hardware_profile": "Test Node",
            "memory_gb": None,
            "location": "local",
        }
        cfg.update(overrides)
        (self.home / "lan-node.json").write_text(json.dumps(cfg), encoding="utf-8")
        return cfg

    def run_launcher_json(self, argv, token=(None, None)):
        """Run compute_server.main under --dry-run --json with a stubbed token reader."""
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(compute_server, "_read_server_token", return_value=token):
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = compute_server.main(argv)
        return rc, buf_out.getvalue(), buf_err.getvalue()

    def run_init(self, argv, hw=None, tailscale=None, gguf=""):
        """Run `lan-node.py init --non-interactive --json` with mocked detection."""
        if hw is None:
            hw = FALLBACK_HW
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(lan_node, "detect_local_hardware", return_value=hw):
            with mock.patch.object(lan_node, "detect_tailscale_ipv4", return_value=tailscale):
                with mock.patch.object(lan_node, "detect_default_gguf_model", return_value=gguf):
                    with redirect_stdout(buf_out), redirect_stderr(buf_err):
                        rc = lan_node.main(["init", "--non-interactive", "--json"] + argv)
        return rc, buf_out.getvalue(), buf_err.getvalue()


class TestComputeServerEngineShapes(_HermeticCase):
    def test_llama_cpp_default_command(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "llama-cpp", "--model", "m.gguf", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        cmd = payload["command"]
        self.assertEqual(cmd[:2], ["llama-server", "-m"])
        self.assertEqual(cmd[cmd.index("-m") + 1], "m.gguf")
        self.assertEqual(cmd[cmd.index("--host") + 1], "127.0.0.1")
        self.assertEqual(cmd[cmd.index("--port") + 1], "8086")
        self.assertEqual(cmd[cmd.index("-np") + 1], "2")
        self.assertEqual(cmd[cmd.index("-c") + 1], "65536")
        self.assertEqual(cmd[cmd.index("-fa") + 1], "on")
        self.assertNotIn("--api-key", cmd)
        self.assertEqual(payload["engine"], "llama-cpp")

    def test_mlx_alias_and_module_command(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "mlx", "--model", "m.mlx", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["engine"], "mlx-lm")
        cmd = payload["command"]
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1:3], ["-m", "mlx_lm.server"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "m.mlx")
        # default 2 slots: mlx_lm.server cannot enforce slot caps -> warning
        self.assertTrue(any("-np" in w for w in payload["warnings"]), payload["warnings"])

    def test_vllm_command(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "vllm", "--model", "m", "--max-slots", "4", "--ctx", "32768",
             "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        cmd = payload["command"]
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1:3], ["-m", "vllm.entrypoints.openai.api_server"])
        self.assertEqual(cmd[cmd.index("--max-num-seqs") + 1], "4")
        self.assertEqual(cmd[cmd.index("--max-model-len") + 1], "32768")
        self.assertEqual(payload["max_slots"], 4)
        self.assertEqual(payload["ctx"], 32768)

    def test_basalt_command(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "basalt", "--model", "m.basalt", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        cmd = payload["command"]
        self.assertEqual(cmd[:2], ["basalt", "serve"])
        self.assertEqual(cmd[2], "m.basalt")
        self.assertEqual(cmd[cmd.index("--max-running") + 1], "2")
        self.assertEqual(cmd[cmd.index("--max-context") + 1], "65536")

    def test_ollama_command_and_env_overrides(self):
        rc, out, err = self.run_launcher_json(["--engine", "ollama", "--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["command"], ["ollama", "serve"])
        self.assertEqual(
            payload["env_overrides"],
            {
                "OLLAMA_HOST": "127.0.0.1:8086",
                "OLLAMA_NUM_PARALLEL": "2",
                "OLLAMA_KEEP_ALIVE": "30m",
            },
        )

    def test_engine_name_case_insensitive(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "LLAMA-CPP", "--model", "m", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["engine"], "llama-cpp")

    def test_caffeinate_platform_behavior(self):
        argv = ["--engine", "llama-cpp", "--model", "m", "--caffeinate", "--dry-run", "--json"]
        rc, out, err = self.run_launcher_json(argv)
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        if sys.platform == "darwin":
            self.assertTrue(payload["caffeinate"])
            self.assertEqual(payload["command"][:3], ["caffeinate", "-i", "-s"])
        else:
            self.assertFalse(payload["caffeinate"])
            self.assertTrue(any("caffeinate" in w for w in payload["warnings"]), payload["warnings"])


class TestComputeServerTokenSecurity(_HermeticCase):
    SECRET = "tok-pi23-secret-DO-NOT-PRINT"

    def test_llama_cpp_and_vllm_redact_api_key(self):
        for engine in ("llama-cpp", "vllm"):
            with self.subTest(engine=engine):
                rc, out, err = self.run_launcher_json(
                    ["--engine", engine, "--model", "m", "--token-env", "PI23_TOK",
                     "--dry-run", "--json"],
                    token=(self.SECRET, "env:PI23_TOK"),
                )
                self.assertEqual(rc, 0, err)
                payload = json.loads(out)
                cmd = payload["command"]
                self.assertIn("--api-key", cmd)
                self.assertEqual(cmd[cmd.index("--api-key") + 1], "[REDACTED]")
                self.assertNotIn(self.SECRET, out + err)
                self.assertTrue(payload["auth_set"])
                self.assertTrue(str(payload["auth_fingerprint"]).startswith("sha256:"))
                self.assertEqual(len(payload["auth_fingerprint"]), len("sha256:") + 16)

    def test_exec_cmd_keeps_raw_token_but_display_does_not(self):
        args = compute_server.build_parser().parse_args(
            ["--engine", "llama-cpp", "--model", "m", "--dry-run"]
        )
        cfg = compute_server.resolve_launch_config(
            args, token_reader=lambda env: (self.SECRET, "env:TEST")
        )
        self.assertIn(self.SECRET, cfg["exec_cmd"])
        self.assertNotIn(self.SECRET, cfg["display_cmd"])
        self.assertIn("[REDACTED]", cfg["display_cmd"])
        self.assertEqual(
            cfg["auth_fingerprint"], compute_server._ln.token_fingerprint(self.SECRET)
        )

    def test_authless_engines_warn_when_token_set(self):
        for engine in ("mlx-lm", "basalt", "ollama"):
            with self.subTest(engine=engine):
                rc, out, err = self.run_launcher_json(
                    ["--engine", engine, "--model", "m", "--dry-run", "--json"],
                    token=(self.SECRET, "env:TEST"),
                )
                self.assertEqual(rc, 0, err)
                payload = json.loads(out)
                self.assertTrue(
                    any("bearer auth" in w for w in payload["warnings"]), payload["warnings"]
                )
                self.assertNotIn(self.SECRET, out + err)

    def test_token_env_alias_and_validation(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "ollama", "--token-env", "PI23_ALIAS_TOK", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["auth_token_env"], "PI23_ALIAS_TOK")

        rc, out, err = self.run_launcher_json(
            ["--engine", "ollama", "--token-env", "lower_bad", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 2)
        self.assertFalse(json.loads(out)["ok"])


class TestComputeServerFailClosed(_HermeticCase):
    BASE = ["--engine", "llama-cpp", "--model", "m", "--dry-run", "--json"]

    def _rc(self, extra):
        rc, out, err = self.run_launcher_json(self.BASE + extra)
        return rc, out, err

    def test_public_and_metadata_hosts_refused(self):
        for bad_host in ("8.8.8.8", "169.254.169.254", "172.32.0.5"):
            with self.subTest(host=bad_host):
                rc, out, err = self._rc(["--host", bad_host])
                self.assertEqual(rc, 2)
                self.assertFalse(json.loads(out)["ok"])

    def test_wildcard_requires_explicit_flag(self):
        rc, out, err = self._rc(["--host", "0.0.0.0"])
        self.assertEqual(rc, 2)

        rc, out, err = self._rc(["--host", "0.0.0.0", "--allow-wildcard"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(any("wildcard" in w.lower() for w in payload["warnings"]), payload["warnings"])

    def test_unknown_engines_refused(self):
        for engine in ("tensorflow", "lmstudio", "openai-compat"):
            with self.subTest(engine=engine):
                rc, out, err = self.run_launcher_json(
                    ["--engine", engine, "--model", "m", "--dry-run", "--json"]
                )
                self.assertEqual(rc, 2)
                self.assertFalse(json.loads(out)["ok"])

    def test_model_required_except_ollama(self):
        with mock.patch.object(compute_server._ln, "detect_default_gguf_model", return_value=""):
            rc, out, err = self.run_launcher_json(["--engine", "llama-cpp", "--dry-run", "--json"])
        self.assertEqual(rc, 2)
        err_msg = json.loads(out)["error"]
        self.assertIn("--model is required", err_msg)
        self.assertIn("howl node init", err_msg)

        rc, out, err = self.run_launcher_json(["--engine", "ollama", "--dry-run", "--json"])
        self.assertEqual(rc, 0, err)

    def test_port_and_ctx_validation(self):
        rc, out, err = self._rc(["--port", "99999"])
        self.assertEqual(rc, 2)
        rc, out, err = self._rc(["--ctx", "0"])
        self.assertEqual(rc, 2)

    def test_non_json_error_goes_to_stderr(self):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(compute_server, "_read_server_token", return_value=(None, None)):
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = compute_server.main(
                    ["--engine", "llama-cpp", "--model", "m", "--host", "8.8.8.8", "--dry-run"]
                )
        self.assertEqual(rc, 2)
        self.assertIn("ERROR", buf_err.getvalue())


class TestComputeServerSlotsAndMemory(_HermeticCase):
    def test_slots_clamped_to_1_and_16_with_warnings(self):
        rc, out, err = self.run_launcher_json(
            ["--engine", "llama-cpp", "--model", "m", "--max-slots", "0", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["max_slots"], 1)
        self.assertIn("clamping max_slots from 0 to 1", err)

        rc, out, err = self.run_launcher_json(
            ["--engine", "llama-cpp", "--model", "m", "--max-slots", "17", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["max_slots"], 16)
        self.assertIn("hard ceiling", err)

    def test_slots_in_1_to_16_pass_through_unclamped(self):
        # v1.5.0: the old 1..2 M4-only clamp is gone; 9 stays 9 with no warning.
        rc, out, err = self.run_launcher_json(
            ["--engine", "llama-cpp", "--model", "m", "--max-slots", "9", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["max_slots"], 9)
        self.assertNotIn("clamping", err)

        self.write_saved_config(max_slots=9)
        rc, out, err = self.run_launcher_json(["--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["max_slots"], 9)
        self.assertNotIn("clamping", err)

    def test_kv_advisory_direct(self):
        advisory = compute_server._kv_memory_advisory
        # 16 slots x 131072 ctx on 32 GB: ~64 GiB KV vs ~19.2 GiB limit -> warn.
        self.assertIsNotNone(advisory(16, 131072, 32))
        # 4 slots x 131072 ctx on 32 GB: ~16 GiB vs ~19.2 GiB -> silent.
        self.assertIsNone(advisory(4, 131072, 32))
        # Comfortable M4 Pro 48 GB default: silent.
        self.assertIsNone(advisory(2, 65536, 48))
        # Unknown memory: advisory never fires.
        self.assertIsNone(advisory(16, 131072, None))

    def test_memory_advisory_is_non_fatal_and_reported(self):
        self.write_saved_config(memory_gb=32, max_slots=16, ctx=131072)
        rc, out, err = self.run_launcher_json(["--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["memory_gb"], 32)
        self.assertTrue(any("memory advisory" in w for w in payload["warnings"]), payload["warnings"])
        self.assertIn("memory advisory", err)

    def test_out_of_range_memory_gb_normalizes_to_none(self):
        self.write_saved_config(memory_gb=4096)
        rc, out, err = self.run_launcher_json(["--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertIsNone(json.loads(out)["memory_gb"])


class TestComputeServerSavedConfig(_HermeticCase):
    def test_zero_flag_launch_uses_saved_defaults(self):
        self.write_saved_config(
            host="192.168.1.50",
            url="http://192.168.1.50:8088",
            port=8088,
            engine="vllm",
            model_path="/models/q.gguf",
            max_slots=4,
            ctx=32768,
            auth_token_env="SAVED_TOK",
            memory_gb=24,
            location="lan",
        )
        rc, out, err = self.run_launcher_json(["--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["loaded_from_config"])
        self.assertEqual(payload["engine"], "vllm")
        self.assertEqual(payload["host"], "192.168.1.50")
        self.assertEqual(payload["port"], 8088)
        self.assertEqual(payload["model"], "/models/q.gguf")
        self.assertEqual(payload["max_slots"], 4)
        self.assertEqual(payload["ctx"], 32768)
        self.assertEqual(payload["memory_gb"], 24)
        self.assertEqual(payload["auth_token_env"], "SAVED_TOK")

    def test_cli_flags_override_saved_defaults(self):
        self.write_saved_config(max_slots=4, ctx=32768, host="192.168.1.50", port=8088)
        rc, out, err = self.run_launcher_json(
            ["--max-slots", "2", "--ctx", "8192", "--host", "127.0.0.1", "--port", "9000",
             "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["max_slots"], 2)
        self.assertEqual(payload["ctx"], 8192)
        self.assertEqual(payload["host"], "127.0.0.1")
        self.assertEqual(payload["port"], 9000)

    def test_stray_secret_keys_never_reach_output(self):
        cfg = self.write_saved_config()
        raw = json.loads((self.home / "lan-node.json").read_text(encoding="utf-8"))
        raw["token"] = "raw-secret-xyz"
        raw["api_key"] = "raw-api-key-xyz"
        (self.home / "lan-node.json").write_text(json.dumps(raw), encoding="utf-8")
        rc, out, err = self.run_launcher_json(["--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("raw-secret-xyz", out + err)
        self.assertNotIn("raw-api-key-xyz", out + err)
        self.assertTrue(json.loads(out)["ok"])


class TestLanNodeHardwareDetection(unittest.TestCase):
    def _detect(self, fake, platform_system=None, sys_platform=None, machine=None):
        patches = [mock.patch.object(lan_node, "_run_probe_cmd", side_effect=fake)]
        if platform_system is not None:
            patches.append(
                mock.patch.object(lan_node.platform, "system", return_value=platform_system)
            )
        if sys_platform is not None:
            patches.append(mock.patch.object(lan_node.sys, "platform", sys_platform))
        if machine is not None:
            patches.append(
                mock.patch.object(lan_node.platform, "machine", return_value=machine)
            )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return lan_node.detect_local_hardware()

    def test_fallback_profile_exact(self):
        fake, calls = _make_probe_fake()
        profile = self._detect(fake, platform_system="Windows", sys_platform="win32")
        self.assertEqual(profile, FALLBACK_HW)
        # probes ran with a hard 3 s timeout and never raised
        self.assertTrue(calls)
        self.assertTrue(all(timeout == 3.0 for _, timeout in calls))

    def test_apple_silicon_48gb(self):
        fake, _ = _make_probe_fake(
            apple_mem=str(48 * 2**30), apple_brand="Apple M4 Pro"
        )
        profile = self._detect(fake, platform_system="Darwin", sys_platform="darwin")
        self.assertEqual(
            profile,
            {
                "detected": True,
                "label": "Apple M4 Pro · 48 GB",
                "vendor": "apple",
                "unified_memory": True,
                "memory_gb": 48,
                "engine": "llama-cpp",
                "max_slots": 2,
                "ctx": 65536,
            },
        )

    def test_apple_memory_buckets(self):
        cases = [
            (24, 1, 32768),
            (36, 2, 65536),
            (48, 2, 65536),
            (64, 2, 98304),
            (96, 4, 98304),
            (128, 4, 131072),
        ]
        for gb, want_slots, want_ctx in cases:
            with self.subTest(gb=gb):
                fake, _ = _make_probe_fake(
                    apple_mem=str(gb * 2**30), apple_brand="Apple M4 Pro"
                )
                profile = self._detect(fake, platform_system="Darwin", sys_platform="darwin")
                self.assertEqual(profile["memory_gb"], gb)
                self.assertEqual(profile["max_slots"], want_slots)
                self.assertEqual(profile["ctx"], want_ctx)
                self.assertEqual(profile["engine"], "llama-cpp")

    def test_apple_brand_fallback_from_machine(self):
        fake, _ = _make_probe_fake(apple_mem=str(48 * 2**30), apple_brand=None)
        profile = self._detect(
            fake, platform_system="Darwin", sys_platform="darwin", machine="arm64"
        )
        self.assertEqual(profile["label"], "Apple Silicon · 48 GB")

    def test_nvidia_5090_basalt_profile(self):
        fake, _ = _make_probe_fake(nvidia="NVIDIA GeForce RTX 5090, 32607")
        profile = self._detect(fake, platform_system="Windows", sys_platform="win32")
        self.assertEqual(profile["vendor"], "nvidia")
        self.assertEqual(profile["label"], "NVIDIA RTX 5090 · 32 GB")
        self.assertEqual(profile["memory_gb"], 32)
        self.assertEqual(profile["engine"], "basalt")
        self.assertEqual(profile["max_slots"], 4)
        self.assertEqual(profile["ctx"], 131072)
        self.assertFalse(profile["unified_memory"])

    def test_nvidia_4090_vllm_profile(self):
        fake, _ = _make_probe_fake(nvidia="NVIDIA GeForce RTX 4090, 24576")
        profile = self._detect(fake, platform_system="Windows", sys_platform="win32")
        self.assertEqual(profile["label"], "NVIDIA RTX 4090 · 24 GB")
        self.assertEqual(profile["memory_gb"], 24)
        self.assertEqual(profile["engine"], "vllm")
        self.assertEqual(profile["max_slots"], 2)
        self.assertEqual(profile["ctx"], 65536)

    def test_nvidia_first_gpu_line_wins(self):
        fake, _ = _make_probe_fake(
            nvidia="NVIDIA GeForce RTX 4090, 24576\nNVIDIA GeForce RTX 5090, 32607"
        )
        profile = self._detect(fake, platform_system="Windows", sys_platform="win32")
        self.assertEqual(profile["label"], "NVIDIA RTX 4090 · 24 GB")

    def test_amd_rocm_profile(self):
        rocm_out = (
            "================================ ROCm System Management Interface ==================\n"
            "GPU[0]: AMD Radeon RX 7900 XTX (gfx1100)\n"
            "VRAM Total Memory (B): 25769803776\n"
            "VRAM Total Used Memory (B): 1073741824\n"
        )
        fake, _ = _make_probe_fake(rocm=rocm_out)
        profile = self._detect(fake, platform_system="Linux", sys_platform="linux")
        self.assertEqual(profile["vendor"], "amd")
        self.assertEqual(profile["engine"], "llama-cpp")
        self.assertEqual(profile["memory_gb"], 24)
        self.assertEqual(profile["max_slots"], 2)
        self.assertEqual(profile["ctx"], 65536)
        self.assertIn("AMD Radeon RX 7900 XTX", profile["label"])
        self.assertIn("24 GB", profile["label"])

    def test_amd_vulkan_fallback(self):
        vulkan_out = (
            "deviceName: AMD Radeon RX 6600\n"
            "dedicatedVideoMemory: 8573165568\n"
        )
        fake, _ = _make_probe_fake(rocm=None, vulkan=vulkan_out)
        profile = self._detect(fake, platform_system="Linux", sys_platform="linux")
        self.assertEqual(profile["vendor"], "amd")
        self.assertEqual(profile["memory_gb"], 8)
        self.assertEqual(profile["max_slots"], 1)
        self.assertEqual(profile["ctx"], 32768)
        self.assertIn("AMD Radeon RX 6600", profile["label"])

    def test_amd_vulkan_fallback_ignores_non_amd_devices(self):
        # Rowan SF-2: vulkaninfo lists every GPU on the machine; an Intel /
        # NVIDIA / software-rasterizer listing must never classify as amd.
        vulkan_out = (
            "GPU0:\n"
            "        deviceName = Intel(R) UHD Graphics 770\n"
            "        driverName = Intel Vulkan 1.3.298\n"
            "        dedicatedVideoMemory = 2147483648\n"
            "GPU1:\n"
            "        deviceName = NVIDIA GeForce RTX 4090\n"
            "        driverName = NVIDIA Vulkan 1.4.312\n"
            "        dedicatedVideoMemory = 25769803776\n"
            "GPU2:\n"
            "        deviceName = llvmpipe (LLVM 18.1.8, 256 bits)\n"
            "        driverName = SwissDRM\n"
        )
        fake, _ = _make_probe_fake(rocm=None, vulkan=vulkan_out)
        profile = self._detect(fake, platform_system="Linux", sys_platform="linux")
        self.assertNotEqual(profile.get("vendor"), "amd")
        self.assertFalse(profile.get("detected"))
        self.assertEqual(profile.get("label"), "Custom Compute Node")

    def test_amd_vulkan_fallback_picks_amd_device_among_others(self):
        # The AMD device is not first in the listing: it must still be found,
        # and its memory read from its own block (not the Intel device's).
        vulkan_out = (
            "GPU0:\n"
            "        deviceName = Intel(R) UHD Graphics 770\n"
            "        dedicatedVideoMemory = 2147483648\n"
            "GPU1:\n"
            "        deviceName = AMD Radeon RX 6600\n"
            "        dedicatedVideoMemory = 8573165568\n"
        )
        fake, _ = _make_probe_fake(rocm=None, vulkan=vulkan_out)
        profile = self._detect(fake, platform_system="Linux", sys_platform="linux")
        self.assertEqual(profile["vendor"], "amd")
        self.assertEqual(profile["memory_gb"], 8)
        self.assertIn("AMD Radeon RX 6600", profile["label"])

    def test_amd_unknown_memory_uses_neutral_defaults(self):
        rocm_out = "GPU[0]: AMD Radeon RX 7900 XTX (gfx1100)\n"
        fake, _ = _make_probe_fake(rocm=rocm_out, vulkan=None)
        profile = self._detect(fake, platform_system="Linux", sys_platform="linux")
        self.assertIsNone(profile["memory_gb"])
        self.assertEqual(profile["max_slots"], 2)
        self.assertEqual(profile["ctx"], 65536)
        self.assertEqual(profile["label"], "AMD Radeon RX 7900 XTX (gfx1100)")

    def test_apple_probe_gated_off_non_darwin(self):
        # sysctl would answer with Apple data, but on Linux it must never run.
        fake, calls = _make_probe_fake(
            apple_mem=str(48 * 2**30), apple_brand="Apple M4 Pro"
        )
        profile = self._detect(fake, platform_system="Linux", sys_platform="linux")
        self.assertEqual(profile, FALLBACK_HW)
        self.assertNotIn("sysctl", [argv[0] for argv, _ in calls])

    def test_probe_cmd_never_raises_and_is_hermetic(self):
        for exc in (
            OSError("tool missing"),
            FileNotFoundError("tool missing"),
            subprocess.TimeoutExpired(cmd="sysctl", timeout=3),
            ValueError("bad argv"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(lan_node.subprocess, "run", side_effect=exc):
                    self.assertIsNone(lan_node._run_probe_cmd(["sysctl", "-n", "hw.memsize"]))

        fake_run = mock.Mock(returncode=0, stdout="  51539607552 \n", stderr="")
        with mock.patch.object(lan_node.subprocess, "run", return_value=fake_run) as pr:
            out = lan_node._run_probe_cmd(["sysctl", "-n", "hw.memsize"])
        self.assertEqual(out, "51539607552")
        kwargs = pr.call_args.kwargs
        self.assertFalse(kwargs.get("shell", True), "probes must never use shell=True")
        self.assertEqual(kwargs.get("timeout"), 3.0)

        with mock.patch.object(
            lan_node.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")
        ):
            self.assertIsNone(lan_node._run_probe_cmd(["nvidia-smi"]))
        with mock.patch.object(
            lan_node.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="  \n")
        ):
            self.assertIsNone(lan_node._run_probe_cmd(["nvidia-smi"]))


class TestLanNodeConfigContracts(unittest.TestCase):
    def test_valid_engines_tuple(self):
        self.assertEqual(
            lan_node.VALID_ENGINES,
            ("llama-cpp", "mlx-lm", "vllm", "basalt", "ollama", "lmstudio", "openai-compat"),
        )
        self.assertEqual(lan_node.normalize_engine("mlx"), "mlx-lm")
        self.assertEqual(lan_node.normalize_engine("LLAMA-CPP"), "llama-cpp")
        with self.assertRaises(lan_node.LanNodeError):
            lan_node.normalize_engine("tensorflow")

    def test_slots_ceiling_is_16(self):
        self.assertEqual(lan_node.MAX_SLOTS_CEILING, 16)
        self.assertEqual(lan_node.clamp_max_slots(9), (9, None))
        self.assertEqual(lan_node.clamp_max_slots(1)[0], 1)
        clamped, warn = lan_node.clamp_max_slots(64)
        self.assertEqual(clamped, 16)
        self.assertIn("hard ceiling", warn or "")

    def test_normalize_memory_gb_registry_contract(self):
        norm = lan_node.normalize_memory_gb
        self.assertEqual(norm(48), 48)
        self.assertEqual(norm("48"), 48)
        self.assertEqual(norm(31.84), 32)
        self.assertEqual(norm(4), 4)
        self.assertEqual(norm(2048), 2048)
        self.assertIsNone(norm(None))
        self.assertIsNone(norm(2))
        self.assertIsNone(norm(0))
        self.assertIsNone(norm(4096))
        self.assertIsNone(norm("abc"))

    def test_allowed_config_keys_extended_and_secret_free(self):
        keys = set(lan_node.ALLOWED_CONFIG_KEYS)
        for required in ("node_id", "location", "memory_gb"):
            self.assertIn(required, keys)
        for secret_key in ("token", "api_key", "secret", "password", "bearer_token", "private_key"):
            self.assertNotIn(secret_key, keys)

    def test_load_config_sanitizes_stray_secret_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            cfg_path = home / "lan-node.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "host": "127.0.0.1",
                        "engine": "llama-cpp",
                        "max_slots": 4,
                        "memory_gb": 32,
                        "location": "local",
                        "node_id": "custom-node-9",
                        "token": "raw-secret",
                        "api_key": "raw-key",
                        "password": "raw-pass",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(home)}, clear=False):
                loaded = lan_node.load_lan_node_config()
            self.assertIsNotNone(loaded)
            for secret_key in ("token", "api_key", "password"):
                self.assertNotIn(secret_key, loaded)
            self.assertEqual(loaded["engine"], "llama-cpp")
            self.assertEqual(loaded["memory_gb"], 32)
            self.assertEqual(loaded["location"], "local")
            self.assertEqual(loaded["node_id"], "custom-node-9")

    def test_sync_registry_honors_custom_node_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            cfg = {
                "url": "http://127.0.0.1:8086",
                "engine": "llama-cpp",
                "max_slots": 2,
                "ctx": 65536,
                "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
                "hardware_profile": "Test Node",
                "node_id": "custom-node-9",
                "memory_gb": 31.84,
            }
            reg_path = lan_node.sync_remote_nodes_registry(cfg, reg_path=home / "remote-nodes.json")
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertEqual(reg["nodes"][0]["node_id"], "custom-node-9")
            self.assertEqual(reg["nodes"][0]["node_class"], "lan_compute")
            # MF-1: pool location derived from a loopback URL, memory rounded.
            self.assertEqual(reg["nodes"][0]["location"], "local")
            self.assertEqual(reg["nodes"][0]["memory_gb"], 32)

    def test_sync_registry_derives_lan_location_for_off_host_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            cfg = {
                "url": "http://192.168.1.50:8086",
                "engine": "llama-cpp",
                "max_slots": 2,
                "ctx": 65536,
                "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
                "hardware_profile": "Test Node",
                "node_id": "test-lan-node",
            }
            reg_path = lan_node.sync_remote_nodes_registry(cfg, reg_path=home / "remote-nodes.json")
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertEqual(reg["nodes"][0]["location"], "lan")
            # No memory hint in the config -> the optional key stays absent.
            self.assertNotIn("memory_gb", reg["nodes"][0])

    def test_derive_node_id_slug_contract(self):
        # MF-2: hardware-derived, hardware-neutral slugs — never 'm4-pro-48g'
        # unless the detected hardware actually is that machine.
        derive = lan_node._derive_node_id
        self.assertEqual(derive("NVIDIA RTX 5090 · 32 GB", "local"), "nvidia-rtx-5090-32-gb")
        self.assertEqual(derive("Apple M4 Pro · 48 GB", "local"), "apple-m4-pro-48-gb")
        self.assertEqual(derive("AMD Radeon RX 7900 XTX", "lan"), "amd-radeon-rx-7900-xtx")
        # Unlabelled / symbol-only profiles fall back to the pool location.
        self.assertEqual(derive("", "local"), "local-node")
        self.assertEqual(derive("···", "lan"), "lan-node")
        self.assertEqual(derive(None, "local"), "local-node")
        # Long labels truncate to 48 chars and stay registry-id valid.
        slug = derive("Some Very Long Compute Node Label That Exceeds Forty-Eight Chars", "local")
        self.assertLessEqual(len(slug), 48)
        self.assertTrue(lan_node.NODE_ID_RE.match(slug))
        self.assertNotEqual(slug, lan_node.DEFAULT_NODE_ID)


class TestLanNodeInitAutodetect(_HermeticCase):
    def test_init_uses_detected_hardware_defaults(self):
        rc, out, err = self.run_init(["--dry-run"], hw=NVIDIA_5090_HW)
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        cfg = payload["config"]
        self.assertTrue(payload["hardware_detected"])
        self.assertEqual(payload["hardware_vendor"], "nvidia")
        self.assertEqual(cfg["engine"], "basalt")
        self.assertEqual(cfg["max_slots"], 4)
        self.assertEqual(cfg["ctx"], 131072)
        self.assertEqual(cfg["memory_gb"], 32)
        self.assertEqual(cfg["hardware_profile"], "NVIDIA RTX 5090 · 32 GB")
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["location"], "local")

    def test_init_explicit_flags_override_detection(self):
        rc, out, err = self.run_init(
            ["--dry-run", "--engine", "llama-cpp", "--max-slots", "2", "--ctx", "32768"],
            hw=NVIDIA_5090_HW,
        )
        self.assertEqual(rc, 0, err)
        cfg = json.loads(out)["config"]
        self.assertEqual(cfg["engine"], "llama-cpp")
        self.assertEqual(cfg["max_slots"], 2)
        self.assertEqual(cfg["ctx"], 32768)
        # detection-only fields still come from the probe
        self.assertEqual(cfg["memory_gb"], 32)
        self.assertEqual(cfg["hardware_profile"], "NVIDIA RTX 5090 · 32 GB")

    def test_init_location_derived_from_host(self):
        # no tailscale -> loopback -> local
        rc, out, err = self.run_init(["--dry-run"], hw=NVIDIA_5090_HW, tailscale=None)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["config"]["location"], "local")

        # explicit RFC1918 host -> lan
        rc, out, err = self.run_init(
            ["--dry-run", "--host", "192.168.1.50"], hw=NVIDIA_5090_HW
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["config"]["location"], "lan")

        # tailscale IP -> lan
        rc, out, err = self.run_init(["--dry-run"], hw=NVIDIA_5090_HW, tailscale="100.88.1.2")
        self.assertEqual(rc, 0, err)
        cfg = json.loads(out)["config"]
        self.assertEqual(cfg["host"], "100.88.1.2")
        self.assertEqual(cfg["location"], "lan")

    def test_init_location_flag_overrides_derivation(self):
        rc, out, err = self.run_init(
            ["--dry-run", "--host", "127.0.0.1", "--location", "lan"], hw=NVIDIA_5090_HW
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["config"]["location"], "lan")

        rc, out, err = self.run_init(
            ["--dry-run", "--location", "LOCAL"], hw=NVIDIA_5090_HW
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["config"]["location"], "local")

        rc, out, err = self.run_init(["--dry-run", "--location", "rented"], hw=NVIDIA_5090_HW)
        self.assertEqual(rc, 2)
        self.assertIn("invalid --location", json.loads(out)["error"])

    def test_init_local_location_requires_loopback_host(self):
        # Garnet SF-2: --location local fail-closes on a non-loopback host.
        rc, out, err = self.run_init(
            ["--dry-run", "--location", "local", "--host", "192.168.1.5"], hw=NVIDIA_5090_HW
        )
        self.assertEqual(rc, 2)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("location='local' requires a loopback host", payload["error"])
        self.assertIn("192.168.1.5", payload["error"])
        # Nothing was written: fail closed before any file touches disk.
        self.assertFalse((self.home / "lan-node.json").exists())

        # Loopback forms still pass, including 127.0.0.0/8 beyond the literal.
        for loopback_host in ("localhost", "::1", "127.0.0.53"):
            rc, out, err = self.run_init(
                ["--dry-run", "--location", "local", "--host", loopback_host],
                hw=NVIDIA_5090_HW,
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["config"]["location"], "local")

    def test_init_node_id_flag_validation(self):
        # MF-2: --node-id is validated against the registry id pattern.
        rc, out, err = self.run_init(["--dry-run", "--node-id", "My Node!"], hw=NVIDIA_5090_HW)
        self.assertEqual(rc, 2)
        self.assertIn("invalid --node-id", json.loads(out)["error"])

        rc, out, err = self.run_init(
            ["--dry-run", "--node-id", "studio-box-2"], hw=NVIDIA_5090_HW
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["config"]["node_id"], "studio-box-2")

    def test_init_fallback_warns_and_uses_neutral_defaults(self):
        rc, out, err = self.run_init(["--dry-run"], hw=FALLBACK_HW, tailscale=None)
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertFalse(payload["hardware_detected"])
        cfg = payload["config"]
        self.assertEqual(cfg["hardware_profile"], "Custom Compute Node")
        self.assertEqual(cfg["engine"], "llama-cpp")
        self.assertEqual(cfg["max_slots"], 2)
        self.assertEqual(cfg["ctx"], 65536)
        self.assertIsNone(cfg["memory_gb"])
        self.assertTrue(
            any("no local hardware detected" in w for w in payload["warnings"]),
            payload["warnings"],
        )

    def test_init_real_fallback_detection_end_to_end(self):
        fake, _ = _make_probe_fake()
        buf_out = io.StringIO()
        with mock.patch.object(lan_node, "_run_probe_cmd", side_effect=fake):
            with mock.patch.object(lan_node, "detect_tailscale_ipv4", return_value=None):
                with mock.patch.object(lan_node, "detect_default_gguf_model", return_value=""):
                    with redirect_stdout(buf_out):
                        rc = lan_node.main(
                            ["init", "--non-interactive", "--json", "--dry-run"]
                        )
        self.assertEqual(rc, 0)
        payload = json.loads(buf_out.getvalue())
        cfg = payload["config"]
        self.assertFalse(payload["hardware_detected"])
        self.assertEqual(cfg["hardware_profile"], "Custom Compute Node")
        self.assertEqual(cfg["engine"], "llama-cpp")
        self.assertEqual(cfg["max_slots"], 2)
        self.assertEqual(cfg["ctx"], 65536)
        self.assertIsNone(cfg["memory_gb"])
        self.assertTrue(any("no local hardware detected" in w for w in payload["warnings"]))

    def test_init_saves_config_and_syncs_registry(self):
        rc, out, err = self.run_init(["--register"], hw=NVIDIA_5090_HW, tailscale=None)
        self.assertEqual(rc, 0, err)
        saved_path = self.home / "lan-node.json"
        self.assertTrue(saved_path.exists())
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["engine"], "basalt")
        self.assertEqual(saved["max_slots"], 4)
        self.assertEqual(saved["ctx"], 131072)
        self.assertEqual(saved["memory_gb"], 32)
        self.assertEqual(saved["location"], "local")
        for secret_key in ("token", "api_key", "bearer_token", "secret", "password"):
            self.assertNotIn(secret_key, saved)

        reg_path = self.home / "remote-nodes.json"
        self.assertTrue(reg_path.exists())
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        node = reg["nodes"][0]
        self.assertEqual(node["node_class"], "lan_compute")
        # MF-2: hardware-derived slug, never the hardcoded 'm4-pro-48g'.
        self.assertEqual(node["node_id"], "nvidia-rtx-5090-32-gb")
        self.assertNotEqual(node["node_id"], lan_node.DEFAULT_NODE_ID)
        self.assertEqual(node["base_url"], "http://127.0.0.1:8086")
        self.assertEqual(node["engine"], "basalt")
        self.assertEqual(node["max_slots"], 4)
        self.assertEqual(node["context_ceiling"], 131072)
        self.assertEqual(node["credential_env_ref"], "WOLFEPACK_LAN_M4_TOKEN")
        # MF-1: pool location + memory hint ride along in the registry entry.
        self.assertEqual(node["location"], "local")
        self.assertEqual(node["memory_gb"], 32)
        self.assertTrue(node["enabled"])

        # A LAN host syncs as location='lan' with its own derived slug/memory.
        hw_4090 = {
            "detected": True,
            "label": "NVIDIA RTX 4090 · 24 GB",
            "vendor": "nvidia",
            "unified_memory": False,
            "memory_gb": 24,
            "engine": "vllm",
            "max_slots": 2,
            "ctx": 65536,
        }
        rc, out, err = self.run_init(
            ["--register", "--host", "192.168.1.50"], hw=hw_4090, tailscale=None
        )
        self.assertEqual(rc, 0, err)
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        lan_entry = reg["nodes"][1]
        self.assertEqual(lan_entry["node_id"], "nvidia-rtx-4090-24-gb")
        self.assertEqual(lan_entry["location"], "lan")
        self.assertEqual(lan_entry["base_url"], "http://192.168.1.50:8086")
        self.assertEqual(lan_entry["memory_gb"], 24)


class TestM4WrapperCompat(_HermeticCase):
    SECRET = "wrap-secret-xyz-DO-NOT-PRINT"

    def test_symbol_parity_with_compute_server(self):
        for name in (
            "DEFAULT_MAX_SLOTS",
            "DEFAULT_CTX",
            "DEFAULT_PORT",
            "DEFAULT_HOST",
            "DEFAULT_ENGINE",
            "DEFAULT_AUTH_TOKEN_ENV",
            "EXIT_OK",
            "EXIT_ERROR",
            "EXIT_CONFIG_ERROR",
        ):
            self.assertEqual(getattr(wrapper, name), getattr(compute_server, name), name)
        for name in ("resolve_launch_config", "build_parser", "main", "_read_server_token"):
            self.assertTrue(callable(getattr(wrapper, name)), name)

    def test_delegation_preserves_patch_points_and_prefix(self):
        self.write_saved_config(
            host="100.64.5.6",
            url="http://100.64.5.6:8086",
            engine="llama-cpp",
            model_path="/models/Qwen4-35B-A3B-Q4_K_M.gguf",
            max_slots=9,
            ctx=65536,
            auth_token_env="WOLFEPACK_LAN_M4_TOKEN",
        )
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(wrapper, "_read_server_token", return_value=(self.SECRET, "macos-keychain:x")):
            with mock.patch.object(wrapper.sys, "platform", "darwin"):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = wrapper.main(["--dry-run", "--caffeinate", "--json"])
        self.assertEqual(rc, 0, buf_err.getvalue())
        out = buf_out.getvalue()
        err = buf_err.getvalue()
        payload = json.loads(out)
        self.assertEqual(payload["command"][:3], ["caffeinate", "-i", "-s"])
        self.assertEqual(payload["max_slots"], 9)  # v1.5.0 ceiling is 1..16, not 1..2
        self.assertTrue(payload["auth_set"])
        self.assertIn("[REDACTED]", payload["command"])
        self.assertNotIn(self.SECRET, out + err)
        # JSON mode keeps stderr 100% clean: no deprecation note, no warnings.
        self.assertNotIn("deprecated", err.lower())

    def test_deprecation_note_only_on_non_json_runs(self):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(wrapper, "_read_server_token", return_value=(None, None)):
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = wrapper.main(["--engine", "llama-cpp", "--model", "m", "--dry-run"])
        self.assertEqual(rc, 0, buf_err.getvalue())
        self.assertIn("deprecated", buf_err.getvalue().lower())
        self.assertIn("compute-server.py", buf_err.getvalue())
        self.assertIn("[m4-lan-server]", buf_out.getvalue())

        # JSON mode: no note anywhere.
        buf_out2, buf_err2 = io.StringIO(), io.StringIO()
        with mock.patch.object(wrapper, "_read_server_token", return_value=(None, None)):
            with redirect_stdout(buf_out2), redirect_stderr(buf_err2):
                rc2 = wrapper.main(["--engine", "llama-cpp", "--model", "m", "--dry-run", "--json"])
        self.assertEqual(rc2, 0, buf_err2.getvalue())
        self.assertNotIn("deprecated", (buf_out2.getvalue() + buf_err2.getvalue()).lower())
        self.assertTrue(json.loads(buf_out2.getvalue())["ok"])

    def test_wrapper_build_parser_accepts_legacy_flags(self):
        parser = wrapper.build_parser()
        args = parser.parse_args(
            ["--engine", "vllm", "--token-env", "TOK", "--max-slots", "4", "--dry-run"]
        )
        self.assertEqual(args.engine, "vllm")
        self.assertEqual(args.auth_token_env, "TOK")
        self.assertEqual(args.max_slots, 4)
        self.assertTrue(args.dry_run)


class TestStartBasaltPs1Generalized(unittest.TestCase):
    def test_no_hardcoded_install_root_or_gpu_model(self):
        text = _assert_lf_no_bom(self, START_BASALT_PS1)
        self.assertNotIn("E:\\Basalt", text)
        self.assertNotIn("e:\\basalt", text.lower())
        self.assertNotIn("RTX 5090", text)
        self.assertNotIn("Blackwell", text)

    def test_env_and_home_resolution_present(self):
        text = _assert_lf_no_bom(self, START_BASALT_PS1)
        self.assertIn("WOLFEPACK_MODELS_DIR", text)
        self.assertIn("WOLFEPACK_BASALT_BIN", text)
        self.assertIn('Join-Path $HOME ".wolfepack\\models"', text)
        self.assertIn('Join-Path $HOME ".wolfepack\\bin\\basalt.exe"', text)
        self.assertIn('Get-Command "basalt.exe"', text)

    def test_all_parameters_intact(self):
        text = _assert_lf_no_bom(self, START_BASALT_PS1)
        for var in (
            "$BindHost", "$Port", "$MaxContext", "$ModelPath", "$ConfigPath", "$BasaltBin",
            "$KvFormat", "$Fp8", "$DiagTierVram", "$ResidentBudgetGib", "$PleIo", "$MaxRunning",
            "$Drafter", "$Alias", "$AllowedHosts", "$Vision", "$SkipPreflight", "$DryRun",
        ):
            self.assertIn(var, text)

    def test_preserved_invariants(self):
        text = _assert_lf_no_bom(self, START_BASALT_PS1)
        self.assertIn("28672", text)  # free-VRAM warning threshold
        self.assertIn("28 GiB", text)
        self.assertIn('[Alias("Host")]', text)
        self.assertIn("qwen4-35b-a3b", text)
        self.assertIn('[string[]]$AllowedHosts = @("host.docker.internal")', text)
        self.assertIn('"--allowed-host"', text)

    def test_dry_run_resolves_env_paths(self):
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("powershell not available")
        env = dict(os.environ)
        env["WOLFEPACK_MODELS_DIR"] = str(self._tmp_models_dir())
        env["WOLFEPACK_BASALT_BIN"] = str(self._tmp_bin_dir() / "basalt.exe")
        proc = subprocess.run(
            [
                ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(START_BASALT_PS1),
                "-DryRun", "-SkipPreflight",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn(
            os.path.join(str(self._tmp_models_dir()), "Qwen4-35B-A3B-NVFP4.basalt"),
            proc.stdout,
        )
        self.assertIn(str(self._tmp_bin_dir() / "basalt.exe"), proc.stdout)

    def _tmp_models_dir(self):
        if not hasattr(self, "_models_dir"):
            self._models_dir = pathlib.Path(tempfile.mkdtemp(prefix="birch-ps1-models-"))
            self.addCleanup(shutil.rmtree, str(self._models_dir), ignore_errors=True)
        return self._models_dir

    def _tmp_bin_dir(self):
        if not hasattr(self, "_bin_dir"):
            self._bin_dir = pathlib.Path(tempfile.mkdtemp(prefix="birch-ps1-bin-"))
            self.addCleanup(shutil.rmtree, str(self._bin_dir), ignore_errors=True)
        return self._bin_dir


class TestHowlNodeGoWiring(unittest.TestCase):
    def test_serve_dispatches_to_compute_server(self):
        text = HOWL_NODE_GO.read_text(encoding="utf-8")
        self.assertIn('runNodePythonScript("scripts/compute-server.py", pyArgs)', text)
        # lan-node.py stays the dispatch target for init/token/status.
        self.assertIn('runNodePythonScript("scripts/lan-node.py", pyArgs)', text)
        # The deprecated wrapper must not be wired into the CLI anymore.
        self.assertNotIn("m4-lan-server", text)

    def test_location_flag_forwarded_only_when_set(self):
        text = HOWL_NODE_GO.read_text(encoding="utf-8")
        self.assertIn('"--location"', text)
        self.assertIn('cmd.Flags().StringVar(&location, "location"', text)
        self.assertIn('strings.TrimSpace(location) != ""', text)

    def test_token_env_forwarded(self):
        text = HOWL_NODE_GO.read_text(encoding="utf-8")
        self.assertIn('"--token-env"', text)


class TestFileHygiene(unittest.TestCase):
    def test_owned_scripts_lf_no_bom(self):
        for path in (LAN_NODE_PATH, COMPUTE_SERVER_PATH, M4_WRAPPER_PATH):
            with self.subTest(path=path.name):
                _assert_lf_no_bom(self, path)


if __name__ == "__main__":
    unittest.main()