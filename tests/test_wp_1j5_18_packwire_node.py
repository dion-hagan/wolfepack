#!/usr/bin/env python3
"""Hermetic unit tests for scripts/packwire_node.py (Bead wp-1j5.18)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "packwire_node.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("packwire_node_mod", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pw = _load_module()

SAMPLE_TOKEN = "pw1_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-="
SAMPLE_TOKEN_2 = "pw1_ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543210_-="


class _CapturedRun:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class PackWireNodeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pw-node-test-")
        self.tmp_path = pathlib.Path(self.tmp.name)
        self.wp_home = self.tmp_path / "wolfepack-home"
        self.wp_home.mkdir(parents=True, exist_ok=True)
        self.fake_repo = self.tmp_path / "packwire-repo"
        self.fake_bin = self.fake_repo / "target" / "release" / (
            "packwire.exe" if os.name == "nt" else "packwire"
        )
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_HOME": str(self.wp_home),
                "WOLFEPACK_REMOTE_NODES_PATH": "",
                "PACKWIRE_BIN": "",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_fake_bin(self) -> pathlib.Path:
        self.fake_bin.parent.mkdir(parents=True, exist_ok=True)
        self.fake_bin.write_bytes(b"#!/bin/sh\n")
        return self.fake_bin

    def _run_main(self, argv):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = pw.main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    # ------------------------------------------------------------------
    # setup
    # ------------------------------------------------------------------

    def test_setup_dry_run_full_plan_with_pair(self):
        with mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.10.20"), \
             mock.patch.object(pw, "find_packwire_bin", return_value=None), \
             mock.patch.object(pw, "find_cargo_bin", return_value=None), \
             mock.patch.object(pw.shutil, "which", return_value=None), \
             mock.patch.object(pw.subprocess, "run") as mock_run:
            code, out, _ = self._run_main([
                "setup",
                "--repo-dir", str(self.fake_repo),
                "--node-id", "alpha-node",
                "--pair", "peer-box",
                "--port", "9443",
                "--upstream", "127.0.0.1:8086",
                "--dry-run",
                "--json",
            ])
        self.assertEqual(code, 0)
        mock_run.assert_not_called()
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "dry-run")
        self.assertEqual(payload["quic_bind"], "100.64.10.20:9443")
        step_names = [s["step"] for s in payload["steps"]]
        self.assertIn("install_rust", step_names)
        self.assertIn("clone_repo", step_names)
        self.assertIn("build_release", step_names)
        self.assertIn("packwire_init", step_names)
        self.assertIn("packwire_doctor", step_names)
        self.assertIn("packwire_pair_export", step_names)
        self.assertIn("taildrop_send_invite", step_names)

    def test_setup_live_clone_build_init_doctor_and_taildrop_cleanup(self):
        calls = []
        sent_tmp_paths = []

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", False))
            calls.append(list(argv))
            if argv[0] == "gh" and argv[:3] == ["gh", "repo", "clone"]:
                self._create_fake_bin()
                return _CapturedRun()
            if "build" in argv and "--release" in argv:
                self._create_fake_bin()
                return _CapturedRun()
            if len(argv) >= 3 and argv[1:3] == ["pair", "export"]:
                return _CapturedRun(stdout=f"Invite token:\n{SAMPLE_TOKEN}\n")
            if argv[:3] == ["tailscale", "file", "cp"]:
                sent_path = pathlib.Path(argv[3])
                self.assertTrue(sent_path.exists())
                envelope = json.loads(sent_path.read_text(encoding="utf-8"))
                self.assertEqual(envelope["type"], "packwire-invite")
                self.assertEqual(envelope["version"], 1)
                self.assertEqual(envelope["node_id"], "compute-01")
                self.assertEqual(envelope["endpoint"], "100.64.10.20:9443")
                self.assertEqual(envelope["invite"], SAMPLE_TOKEN)
                sent_tmp_paths.append(sent_path)
                return _CapturedRun()
            return _CapturedRun()

        with mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.10.20"), \
             mock.patch.object(pw._ln, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(pw, "find_packwire_bin", side_effect=[None, self.fake_bin]), \
             mock.patch.object(pw, "find_cargo_bin", side_effect=[None, "/fake/cargo"]), \
             mock.patch.object(pw, "_install_rust_unix") as mock_rustup, \
             mock.patch.object(pw.shutil, "which", side_effect=lambda name: "/usr/bin/gh" if name == "gh" else None), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code, out, _ = self._run_main([
                "setup",
                "--repo-dir", str(self.fake_repo),
                "--node-id", "compute-01",
                "--pair", "peer-box",
                "--json",
            ])

        self.assertEqual(code, 0)
        mock_rustup.assert_called_once()
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["built"])
        self.assertTrue(payload["invite_sent"])
        self.assertTrue(any(c[:3] == ["gh", "repo", "clone"] for c in calls))
        self.assertTrue(any(c[1:3] == ["init", "--node-id"] for c in calls))
        self.assertTrue(any(c[1:] == ["doctor"] for c in calls))
        self.assertEqual(len(sent_tmp_paths), 1)
        self.assertFalse(sent_tmp_paths[0].exists())
        self.assertFalse(sent_tmp_paths[0].parent.exists())

    def test_setup_live_existing_git_repo_pulls_and_skips_when_requested(self):
        (self.fake_repo / ".git").mkdir(parents=True, exist_ok=True)
        self._create_fake_bin()
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return _CapturedRun()

        with mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value=None), \
             mock.patch.object(pw, "find_cargo_bin", return_value="cargo"), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code, out, _ = self._run_main([
                "setup",
                "--repo-dir", str(self.fake_repo),
                "--node-id", "compute-02",
                "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["quic_bind"], "127.0.0.1:9443")
        self.assertTrue(payload["warnings"])
        self.assertTrue(any(c[:4] == ["git", "-C", str(self.fake_repo), "pull"] for c in calls))

        calls.clear()
        with mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.5.6"), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code2, out2, _ = self._run_main([
                "setup",
                "--repo-dir", str(self.fake_repo),
                "--node-id", "compute-02",
                "--skip-build",
                "--json",
            ])
        self.assertEqual(code2, 0)
        payload2 = json.loads(out2)
        self.assertFalse(payload2["built"])
        self.assertFalse(any("cargo" in c[0] or c[0] == "git" for c in calls))

    def test_setup_windows_missing_cargo_guidance(self):
        with mock.patch.object(pw.os, "name", "nt"):
            with self.assertRaises(pw._ln.LanNodeError) as ctx:
                pw._install_rust_unix()
        self.assertIn("winget install Rustlang.Rustup", str(ctx.exception))

    def test_setup_rejects_non_loopback_upstream(self):
        for bad in ("192.168.1.5:8086", "0.0.0.0:8086", "169.254.169.254:8086"):
            code, out, _ = self._run_main([
                "setup",
                "--upstream", bad,
                "--dry-run",
                "--json",
            ])
            self.assertEqual(code, 2, f"expected exit 2 for {bad}")
            self.assertFalse(json.loads(out)["ok"])

    def test_setup_skip_build_missing_binary_fails_live(self):
        with mock.patch.object(pw, "find_packwire_bin", return_value=None):
            code, out, _ = self._run_main([
                "setup",
                "--repo-dir", str(self.fake_repo),
                "--skip-build",
                "--json",
            ])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)["ok"])

    # ------------------------------------------------------------------
    # pair
    # ------------------------------------------------------------------

    def test_pair_dry_run_makes_zero_mutations_or_subprocesses(self):
        with mock.patch.object(pw.subprocess, "run") as mock_run:
            code, out, _ = self._run_main([
                "pair", "peer-box",
                "--invite", SAMPLE_TOKEN,
                "--tier", "t0",
                "--dry-run",
                "--json",
            ])
        self.assertEqual(code, 0)
        mock_run.assert_not_called()
        self.assertFalse((self.wp_home / "remote-nodes.json").exists())
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "dry-run")

    def test_pair_inline_token_send_back_and_register(self):
        fake_bin = self._create_fake_bin()
        calls = []
        sent_paths = []

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", False))
            calls.append(list(argv))
            if argv[1:3] == ["pair", "export"]:
                return _CapturedRun(stdout=SAMPLE_TOKEN_2 + "\n")
            if argv[:3] == ["tailscale", "file", "cp"]:
                p = pathlib.Path(argv[3])
                self.assertTrue(p.exists())
                sent_paths.append(p)
                return _CapturedRun()
            return _CapturedRun()

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.2.3"), \
             mock.patch.object(pw._ln, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code, out, _ = self._run_main([
                "pair", "peer-box",
                "--invite", SAMPLE_TOKEN,
                "--tier", "t0",
                "--json",
            ])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["sent_back"])
        self.assertTrue(payload["registered"])
        self.assertTrue(any(c[1:5] == ["pair", "import", SAMPLE_TOKEN, "--tier"] for c in calls))
        self.assertEqual(len(sent_paths), 1)
        self.assertFalse(sent_paths[0].exists())

        reg_path = self.wp_home / "remote-nodes.json"
        self.assertTrue(reg_path.exists())
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        node = reg["nodes"][0]
        self.assertEqual(node["node_id"], "packwire-lan")
        self.assertEqual(node["base_url"], "http://127.0.0.1:8088")
        self.assertEqual(node["location"], "local")
        self.assertEqual(node["node_class"], "lan_compute")
        self.assertEqual(node["api_surfaces"], ["openai", "anthropic"])
        self.assertTrue(node["enabled"])

    def test_pair_file_invite_preserves_existing_fields_and_env_override(self):
        fake_bin = self._create_fake_bin()
        invite_file = self.tmp_path / "invite.json"
        invite_file.write_text(
            json.dumps({
                "type": "packwire-invite",
                "version": 1,
                "node_id": "remote-a",
                "endpoint": "100.64.9.9:9443",
                "invite": SAMPLE_TOKEN,
            }),
            encoding="utf-8",
        )
        custom_reg = self.tmp_path / "custom-remote-nodes.json"
        custom_reg.write_text(
            json.dumps({
                "version": 1,
                "nodes": [{
                    "node_id": "packwire-lan",
                    "label": "My Custom Label",
                    "memory_gb": 64,
                    "model_id": "my-custom-model",
                    "base_url": "http://127.0.0.1:9999",
                }],
            }),
            encoding="utf-8",
        )

        with mock.patch.dict(os.environ, {"WOLFEPACK_REMOTE_NODES_PATH": str(custom_reg)}), \
             mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run", return_value=_CapturedRun()):
            code, out, _ = self._run_main([
                "pair", "peer-box",
                "--invite", str(invite_file),
                "--no-send-back",
                "--shim-port", "8090",
                "--json",
            ])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["sent_back"])
        self.assertEqual(pathlib.Path(payload["remote_nodes_path"]), custom_reg)
        reg = json.loads(custom_reg.read_text(encoding="utf-8"))
        self.assertEqual(len(reg["nodes"]), 1)
        node = reg["nodes"][0]
        self.assertEqual(node["base_url"], "http://127.0.0.1:8090")
        self.assertEqual(node["label"], "My Custom Label")
        self.assertEqual(node["memory_gb"], 64)
        self.assertEqual(node["model_id"], "my-custom-model")

    def test_pair_taildrop_auto_pull_picks_newest_and_cleans_up(self):
        fake_bin = self._create_fake_bin()
        pulled_dirs = []

        def fake_run(argv, **kwargs):
            if argv[:3] == ["tailscale", "file", "get"]:
                dest = pathlib.Path(argv[3])
                pulled_dirs.append(dest)
                older = dest / "old.json"
                older.write_text(json.dumps({"type": "packwire-invite", "invite": SAMPLE_TOKEN}), encoding="utf-8")
                os.utime(older, (1000, 1000))
                newer = dest / "new.json"
                newer.write_text(json.dumps({"type": "packwire-invite", "invite": SAMPLE_TOKEN_2}), encoding="utf-8")
                os.utime(newer, (2000, 2000))
                return _CapturedRun()
            if argv[1:3] == ["pair", "import"]:
                self.assertEqual(argv[3], SAMPLE_TOKEN_2)
                return _CapturedRun()
            return _CapturedRun()

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw._ln, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code, _, _ = self._run_main([
                "pair", "peer-box",
                "--no-send-back",
                "--no-register",
                "--json",
            ])

        self.assertEqual(code, 0)
        self.assertEqual(len(pulled_dirs), 1)
        self.assertFalse(pulled_dirs[0].exists())

    def test_pair_security_rejections(self):
        for bad_peer in ("-flag", "peer;rm -rf /", "bad peer", "../evil"):
            try:
                code, _, _ = self._run_main(["pair", bad_peer, "--dry-run", "--json"])
            except SystemExit as exc:
                code = exc.code
            self.assertEqual(code, 2, f"expected exit 2 for peer {bad_peer!r}")
        with self.assertRaises(pw._ln.LanNodeError):
            pw._ln.validate_peer_name("-flag")

        for bad_tok in ("pw1_short", "not_a_token", "pw1_bad;token!"):
            code, _, _ = self._run_main([
                "pair", "peer-box", "--invite", "pw1_x", "--dry-run", "--json",
            ])
            self.assertEqual(code, 2)
            with self.assertRaises(pw._ln.LanNodeError):
                pw.validate_invite_token(bad_tok)

        code, _, _ = self._run_main([
            "pair", "peer-box", "--invite", SAMPLE_TOKEN, "--tier", "t9", "--dry-run", "--json",
        ])
        self.assertEqual(code, 2)

    def test_pair_rejects_oversized_invite_file(self):
        big = self.tmp_path / "big.json"
        big.write_text("x" * (pw.MAX_INVITE_FILE_BYTES + 10), encoding="utf-8")
        with self.assertRaises(pw._ln.LanNodeError):
            pw._resolve_incoming_invite(str(big))

    # ------------------------------------------------------------------
    # serve
    # ------------------------------------------------------------------

    def test_serve_dry_run_normal_and_macos_caffeinate(self):
        with mock.patch.object(pw.sys, "platform", "darwin"), \
             mock.patch.object(pw, "find_packwire_bin", return_value=pathlib.Path("/usr/local/bin/packwire")):
            code, out, _ = self._run_main([
                "serve",
                "--engine", "llama-cpp",
                "--model", "test-model",
                "--max-slots", "2",
                "--ctx", "32768",
                "--quic-bind", "100.64.1.2:9443",
                "--dry-run",
                "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["bench_only"])
        self.assertTrue(payload["caffeinate"])
        self.assertIn("--caffeinate", payload["compute_command"])
        self.assertIn("127.0.0.1:8086", payload["packwire_command"])
        self.assertIn("100.64.1.2:9443", payload["packwire_command"])

        with mock.patch.object(pw.sys, "platform", "darwin"), \
             mock.patch.object(pw, "find_packwire_bin", return_value=pathlib.Path("/usr/local/bin/packwire")):
            code2, out2, _ = self._run_main([
                "serve", "--no-caffeinate", "--dry-run", "--json",
            ])
        self.assertEqual(code2, 0)
        payload2 = json.loads(out2)
        self.assertFalse(payload2["caffeinate"])
        self.assertNotIn("--caffeinate", payload2["compute_command"])

    def test_serve_bench_only(self):
        fake_bin = pathlib.Path("/bin/packwire")
        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin):
            code, out, _ = self._run_main(["serve", "--bench-only", "--dry-run", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["bench_only"])
        self.assertIsNone(payload["compute_command"])
        self.assertEqual(
            payload["packwire_command"],
            [str(fake_bin), "serve", "--upstream", "none"],
        )

    def test_serve_rejects_non_loopback_upstream(self):
        for bad in ("192.168.1.5", "0.0.0.0", "169.254.169.254", "100.64.0.1", "8.8.8.8"):
            code, out, _ = self._run_main([
                "serve", "--upstream-host", bad, "--dry-run", "--json",
            ])
            self.assertEqual(code, 2, f"expected exit 2 for {bad}")
            self.assertFalse(json.loads(out)["ok"])

    def test_serve_live_teardown_both_children_on_keyboard_interrupt(self):
        fake_bin = self._create_fake_bin()
        children = []
        popen_kwargs_seen = []

        class FakeProc:
            def __init__(self, cmd, shell=False, **kwargs):
                assert shell is False
                popen_kwargs_seen.append(dict(kwargs))
                self.cmd = cmd
                self.terminated = False
                self.killed = False
                self.waited = False
                self._rc = None

            def poll(self):
                return self._rc

            def terminate(self):
                self.terminated = True
                self._rc = 0

            def wait(self, timeout=None):
                self.waited = True
                return 0

            def kill(self):
                self.killed = True
                self._rc = -9

        def make_proc(cmd, shell=False, **kwargs):
            p = FakeProc(cmd, shell=shell, **kwargs)
            children.append(p)
            return p

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value=None), \
             mock.patch.object(pw._preflight, "check_ports_preflight", return_value=[]), \
             mock.patch.object(pw.subprocess, "Popen", side_effect=make_proc), \
             mock.patch.object(pw.time, "sleep", side_effect=KeyboardInterrupt):
            code, _, _ = self._run_main(["serve"])

        self.assertEqual(code, 0)
        self.assertEqual(len(children), 2)
        for kw in popen_kwargs_seen:
            if pw.os.name == "nt":
                self.assertEqual(
                    kw.get("creationflags"),
                    getattr(pw.subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            else:
                self.assertTrue(kw.get("start_new_session"))
        for child in children:
            self.assertTrue(child.terminated)
            self.assertTrue(child.waited)

    def test_serve_terminate_children_kill_fallback(self):
        class StuckProc:
            def __init__(self):
                self.terminated = False
                self.killed = False
                self.wait_calls = 0

            def poll(self):
                return -9 if self.killed else None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                self.wait_calls += 1
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd="stuck", timeout=timeout)
                return -9

            def kill(self):
                self.killed = True

        p = StuckProc()
        pw._terminate_children([p])
        self.assertTrue(p.terminated)
        self.assertTrue(p.killed)

    # ------------------------------------------------------------------
    # connect
    # ------------------------------------------------------------------

    def test_connect_auto_resolves_single_paired_peer(self):
        fake_bin = self._create_fake_bin()
        peers_json = json.dumps({
            "peers": [{"node_id": "node-alpha", "endpoint_hint": "100.64.7.8:9443"}]
        })

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", False))
            if argv[1:4] == ["pair", "list", "--json"]:
                return _CapturedRun(stdout=peers_json)
            return _CapturedRun()

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code, out, _ = self._run_main(["connect", "--dry-run", "--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["peer"], "100.64.7.8:9443")
        self.assertEqual(payload["peer_node_id"], "node-alpha")
        self.assertEqual(payload["http_shim"], "127.0.0.1:8088")

    def test_connect_selects_peer_from_multiple_and_errors_when_ambiguous_or_empty(self):
        fake_bin = self._create_fake_bin()
        multi_json = json.dumps([
            {"node_id": "node-a", "quic_endpoint": "100.64.1.1:9443"},
            {"node_id": "node-b", "addr": "100.64.1.2:9443"},
        ])

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run", return_value=_CapturedRun(stdout=multi_json)):
            code, out, _ = self._run_main(["connect", "--peer", "node-b", "--dry-run", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["peer"], "100.64.1.2:9443")
            self.assertEqual(payload["peer_node_id"], "node-b")

            code_amb, out_amb, _ = self._run_main(["connect", "--dry-run", "--json"])
            self.assertEqual(code_amb, 2)
            self.assertIn("node-a", json.loads(out_amb)["error"])
            self.assertIn("node-b", json.loads(out_amb)["error"])

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run", return_value=_CapturedRun(stdout="[]")):
            code_empty, out_empty, _ = self._run_main(["connect", "--dry-run", "--json"])
            self.assertEqual(code_empty, 2)
            self.assertIn("no paired peers", json.loads(out_empty)["error"])

    def test_connect_rejects_non_loopback_http_shim(self):
        for bad in ("0.0.0.0:8088", "192.168.1.5:8088", "100.64.0.1:8088", "169.254.169.254:8088"):
            code, out, _ = self._run_main(["connect", "--http-shim", bad, "--dry-run", "--json"])
            self.assertEqual(code, 2, f"expected exit 2 for {bad}")
            self.assertFalse(json.loads(out)["ok"])

    # ------------------------------------------------------------------
    # bench
    # ------------------------------------------------------------------

    def test_bench_four_step_pipeline_dry_run(self):
        fake_bin = self._create_fake_bin()
        peers_json = json.dumps([{"node_id": "node-a", "endpoint": "100.64.1.1:9443"}])
        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run", return_value=_CapturedRun(stdout=peers_json)):
            code, out, _ = self._run_main([
                "bench",
                "--shim-url", "http://127.0.0.1:8088",
                "--local-url", "http://127.0.0.1:8085",
                "--slots", "1,2",
                "--out", str(self.tmp_path / "score.json"),
                "--dry-run",
                "--json",
            ])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        names = [s["name"] for s in payload["steps"]]
        self.assertEqual(
            names, ["wire_probe", "wire_bench_phase0", "llm_probe", "llm_bench"]
        )
        self.assertIn("--check-anthropic", payload["steps"][2]["command"])
        self.assertIn("--slots", payload["steps"][3]["command"])

    def test_bench_live_executes_and_propagates_failure(self):
        fake_bin = self._create_fake_bin()
        peers_json = json.dumps([{"node_id": "node-a", "endpoint": "100.64.1.1:9443"}])

        def fake_run(argv, **kwargs):
            if argv[1:4] == ["pair", "list", "--json"]:
                return _CapturedRun(stdout=peers_json)
            if argv[1] == "bench-phase0":
                return _CapturedRun(stdout=json.dumps({"rtt_ms": 1.2}), returncode=1)
            return _CapturedRun(stdout=json.dumps({"ok": True}), returncode=0)

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            code, out, _ = self._run_main(["bench", "--json"])

        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(len(payload["steps"]), 4)
        self.assertFalse(payload["steps"][1]["ok"])

    def test_bench_rejects_non_loopback_shim_and_public_local_url(self):
        code, _, _ = self._run_main([
            "bench", "--shim-url", "http://192.168.1.5:8088", "--skip-wire-bench", "--dry-run", "--json",
        ])
        self.assertEqual(code, 2)

        code2, _, _ = self._run_main([
            "bench",
            "--shim-url", "http://127.0.0.1:8088",
            "--local-url", "http://8.8.8.8:8085",
            "--skip-wire-bench",
            "--dry-run",
            "--json",
        ])
        self.assertEqual(code2, 2)

    # ------------------------------------------------------------------
    # Helper security tests
    # ------------------------------------------------------------------

    def test_helpers_ipv6_and_envelope_validation(self):
        self.assertEqual(
            pw.parse_host_port("[::1]:8086", require_loopback=True),
            ("::1", 8086),
        )
        with self.assertRaises(pw._ln.LanNodeError):
            pw.parse_host_port("[fe80::1]:8086", require_loopback=False)
        with self.assertRaises(pw._ln.LanNodeError):
            pw.extract_invite_from_text(
                json.dumps({"type": "wolfepack-lan-token", "invite": SAMPLE_TOKEN})
            )
        node_id = pw.derive_default_node_id()
        self.assertRegex(node_id, pw.NODE_ID_RE)

    # ------------------------------------------------------------------
    # Review fix regressions (MF-1..MF-3, SF-1..SF-4)
    # ------------------------------------------------------------------

    def test_find_packwire_bin_sibling_repo_discovery(self):
        sib_repo = self.tmp_path / "sibling-packwire"
        exe_name = "packwire.exe" if os.name == "nt" else "packwire"
        sib_bin = sib_repo / "target" / "release" / exe_name
        sib_bin.parent.mkdir(parents=True, exist_ok=True)
        sib_bin.write_bytes(b"#!/bin/sh\n")
        empty_default = self.tmp_path / "missing-default-packwire"

        with mock.patch.dict(os.environ, {"PACKWIRE_BIN": ""}), \
             mock.patch.object(pw.shutil, "which", return_value=None), \
             mock.patch.object(pw, "sibling_repo_dir", return_value=sib_repo), \
             mock.patch.object(pw, "default_repo_dir", return_value=empty_default):
            found = pw.find_packwire_bin(empty_default)
        self.assertEqual(found, sib_bin)

    def test_setup_prefers_sibling_git_repo_when_repo_dir_omitted(self):
        sib_repo = self.tmp_path / "sibling-packwire"
        (sib_repo / ".git").mkdir(parents=True, exist_ok=True)
        exe_name = "packwire.exe" if os.name == "nt" else "packwire"
        sib_bin = sib_repo / "target" / "release" / exe_name
        sib_bin.parent.mkdir(parents=True, exist_ok=True)
        sib_bin.write_bytes(b"#!/bin/sh\n")
        empty_default = self.tmp_path / "missing-default-packwire"

        with mock.patch.object(pw, "sibling_repo_dir", return_value=sib_repo), \
             mock.patch.object(pw, "default_repo_dir", return_value=empty_default), \
             mock.patch.object(pw.shutil, "which", return_value=None), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.10.20"):
            code, out, _ = self._run_main([
                "setup", "--skip-build", "--dry-run", "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(pathlib.Path(payload["repo_dir"]), sib_repo.resolve())
        self.assertEqual(pathlib.Path(payload["packwire_bin"]), sib_bin)

    def test_serve_popen_process_group_flags_posix_and_windows(self):
        fake_bin = self._create_fake_bin()
        captured_posix = []
        captured_win = []

        class QuickExitProc:
            def __init__(self, cmd, **kwargs):
                self.pid = 4242

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        def make_posix(cmd, **kwargs):
            captured_posix.append(kwargs)
            return QuickExitProc(cmd, **kwargs)

        def make_win(cmd, **kwargs):
            captured_win.append(kwargs)
            return QuickExitProc(cmd, **kwargs)

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw, "default_repo_dir", return_value=self.fake_repo), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value=None), \
             mock.patch.object(pw._preflight, "check_ports_preflight", return_value=[]), \
             mock.patch.object(pw.os, "name", "posix"), \
             mock.patch.object(pw.subprocess, "Popen", side_effect=make_posix):
            code, _, _ = self._run_main(["serve", "--bench-only"])
        self.assertEqual(code, 0)
        self.assertEqual(len(captured_posix), 1)
        self.assertTrue(captured_posix[0].get("start_new_session"))
        self.assertFalse(captured_posix[0].get("shell"))

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw, "default_repo_dir", return_value=self.fake_repo), \
             mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value=None), \
             mock.patch.object(pw._preflight, "check_ports_preflight", return_value=[]), \
             mock.patch.object(pw.os, "name", "nt"), \
             mock.patch.object(pw.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True), \
             mock.patch.object(pw.subprocess, "Popen", side_effect=make_win):
            code, _, _ = self._run_main(["serve", "--bench-only"])
        self.assertEqual(code, 0)
        self.assertEqual(len(captured_win), 1)
        self.assertEqual(captured_win[0].get("creationflags"), 512)
        self.assertFalse(captured_win[0].get("shell"))

    def test_terminate_children_posix_killpg_and_sigkill_fallback(self):
        killed = []

        class StubbornProc:
            pid = 12345

            def __init__(self):
                self.forced = False

            def poll(self):
                return -9 if self.forced else None

            def terminate(self):
                raise AssertionError("terminate() should not be used when killpg succeeds")

            def kill(self):
                raise AssertionError("kill() should not be used when killpg succeeds")

            def wait(self, timeout=None):
                if not self.forced:
                    raise subprocess.TimeoutExpired(cmd="stubborn", timeout=timeout)
                return -9

        proc = StubbornProc()

        def fake_killpg(pgid, sig):
            killed.append((pgid, sig))
            if sig == getattr(pw.signal, "SIGKILL", 9):
                proc.forced = True

        with mock.patch.object(pw.os, "name", "posix"), \
             mock.patch.object(pw.os, "getpgid", return_value=999, create=True), \
             mock.patch.object(pw.os, "killpg", side_effect=fake_killpg, create=True), \
             mock.patch.object(pw.signal, "SIGTERM", 15, create=True), \
             mock.patch.object(pw.signal, "SIGKILL", 9, create=True):
            pw._terminate_children([proc])

        self.assertEqual(killed, [(999, 15), (999, 9)])

    def test_terminate_children_windows_taskkill_tree(self):
        calls = []

        class WinProc:
            pid = 7777

            def __init__(self):
                self.alive = True

            def poll(self):
                return None if self.alive else 1

            def terminate(self):
                raise AssertionError("terminate() should not be used when taskkill succeeds")

            def kill(self):
                raise AssertionError("kill() should not be used when taskkill succeeds")

            def wait(self, timeout=None):
                return 1

        proc = WinProc()

        def fake_run(argv, **kwargs):
            calls.append((list(argv), kwargs))
            proc.alive = False
            return _CapturedRun(returncode=0)

        with mock.patch.object(pw.os, "name", "nt"), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            pw._terminate_children([proc])

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["taskkill", "/PID", "7777", "/T", "/F"])
        self.assertFalse(calls[0][1].get("shell"))

    def test_send_invite_via_taildrop_skips_atomic_write_and_keeps_0700_dir(self):
        observed = []

        def fake_run(argv, **kwargs):
            sent_path = pathlib.Path(argv[3])
            observed.append((
                sent_path,
                sent_path.parent.stat().st_mode & 0o777,
                sent_path.stat().st_mode & 0o777,
            ))
            self.assertTrue(sent_path.exists())
            return _CapturedRun()

        with mock.patch.object(pw._ln, "atomic_write_bytes", side_effect=AssertionError("must not call atomic_write_bytes")), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            pw._send_invite_via_taildrop(
                "peer-box", "node-a", "100.64.1.2:9443", SAMPLE_TOKEN
            )

        self.assertEqual(len(observed), 1)
        sent_path, dir_mode, file_mode = observed[0]
        if os.name != "nt":
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)
        self.assertFalse(sent_path.exists())
        self.assertFalse(sent_path.parent.exists())

    def test_resolve_paired_peer_explicit_short_circuit_and_missing_bin_dry_run(self):
        fake_bin = self._create_fake_bin()
        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run") as mock_run:
            code, out, _ = self._run_main([
                "connect",
                "--peer", "100.64.1.2:9443",
                "--peer-node-id", "peer-1",
                "--dry-run",
                "--json",
            ])
        self.assertEqual(code, 0)
        mock_run.assert_not_called()
        payload = json.loads(out)
        self.assertEqual(payload["peer"], "100.64.1.2:9443")
        self.assertEqual(payload["peer_node_id"], "peer-1")

        with mock.patch.object(pw, "find_packwire_bin", return_value=None), \
             mock.patch.object(pw.subprocess, "run") as mock_run:
            code2, out2, _ = self._run_main(["connect", "--dry-run", "--json"])
        self.assertEqual(code2, 2)
        mock_run.assert_not_called()
        self.assertIn("packwire binary not found", json.loads(out2)["error"])

        with mock.patch.object(pw, "find_packwire_bin", return_value=None), \
             mock.patch.object(pw.subprocess, "run") as mock_run:
            code3, out3, _ = self._run_main(["bench", "--dry-run", "--json"])
        self.assertEqual(code3, 2)
        mock_run.assert_not_called()
        self.assertIn("packwire binary not found", json.loads(out3)["error"])

    def test_serve_and_connect_reject_bad_model_and_engine(self):
        fake_bin = self._create_fake_bin()
        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin):
            code, out, _ = self._run_main([
                "serve", "--model=-bad-flag", "--dry-run", "--json",
            ])
            self.assertEqual(code, 2)
            self.assertFalse(json.loads(out)["ok"])

            code2, out2, _ = self._run_main([
                "serve", "--engine", "not-an-engine", "--dry-run", "--json",
            ])
            self.assertEqual(code2, 2)
            self.assertFalse(json.loads(out2)["ok"])

            code3, out3, _ = self._run_main([
                "connect",
                "--peer", "100.64.1.2:9443",
                "--peer-node-id", "peer-1",
                "--model=-bad-flag",
                "--dry-run",
                "--json",
            ])
            self.assertEqual(code3, 2)
            self.assertFalse(json.loads(out3)["ok"])

            code4, out4, _ = self._run_main([
                "serve", "--model", "bad\nmodel", "--dry-run", "--json",
            ])
            self.assertEqual(code4, 2)
            self.assertFalse(json.loads(out4)["ok"])

    def test_pair_binary_invite_file_exits_2(self):
        fake_bin = self._create_fake_bin()
        bin_invite = self.tmp_path / "binary-invite.bin"
        bin_invite.write_bytes(b"\xff\xfe\x00\x01not-utf8")

        with mock.patch.object(pw, "find_packwire_bin", return_value=fake_bin), \
             mock.patch.object(pw.subprocess, "run") as mock_run:
            code, out, _ = self._run_main([
                "pair", "peer-box", "--invite", str(bin_invite), "--json",
            ])
        self.assertEqual(code, 2)
        mock_run.assert_not_called()
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("failed to read invite file", payload["error"])

    def test_install_rust_unix_download_failure_skips_mkstemp(self):
        with mock.patch.object(pw.os, "name", "posix"), \
             mock.patch.object(pw.urllib.request, "urlopen", side_effect=OSError("network down")), \
             mock.patch.object(pw.tempfile, "mkstemp") as mock_mkstemp:
            with self.assertRaises(pw._ln.LanNodeError) as ctx:
                pw._install_rust_unix()
        mock_mkstemp.assert_not_called()
        self.assertIn("network down", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
