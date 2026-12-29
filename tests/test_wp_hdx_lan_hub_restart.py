#!/usr/bin/env python3
"""Hermetic unit tests for Bead wp-hdx: LAN Hub bind host preservation on restart."""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
LAUNCH_PS1 = WOLFEDEN_DIR / "launch-wolfeden.ps1"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import lan_hub as _lan_hub  # noqa: E402
import server as _server  # noqa: E402


class TestStripInheritedLoopbackHostArgs(unittest.TestCase):
    def test_strips_loopback_forms_when_lan_hub_enabled(self) -> None:
        cfg = {"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"}
        cases = [
            (["--host", "127.0.0.1", "--port", "4100"], ["--port", "4100"]),
            (["--host=127.0.0.1", "--port", "4100"], ["--port", "4100"]),
            (["--host", "localhost", "--port", "4100"], ["--port", "4100"]),
            (["--host=localhost", "--port", "4100"], ["--port", "4100"]),
            (["--host", "::1", "--port", "4100"], ["--port", "4100"]),
            (["--host=[::1]", "--port", "4100"], ["--port", "4100"]),
            (["--host", "::ffff:127.0.0.1", "--port", "4100"], ["--port", "4100"]),
            (["--host", "127.0.0.1", "--host", "127.0.0.1", "--port", "4100"], ["--port", "4100"]),
            (["--host=127.0.0.1", "--host", "100.96.57.25", "--port", "4100"], ["--host", "100.96.57.25", "--port", "4100"]),
            (["--port", "4100", "--host", "127.0.0.1"], ["--port", "4100"]),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv, cfg), expected)

    def test_preserves_explicit_host_and_non_loopback_and_disabled(self) -> None:
        enabled = {"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"}
        disabled = {"lan_hub_enabled": False, "lan_hub_host": "0.0.0.0"}

        # --explicit-host preserves loopback --host
        argv_exp = ["--host", "127.0.0.1", "--explicit-host", "--port", "4100"]
        self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_exp, enabled), argv_exp)

        # Non-loopback --host values are preserved untouched
        for host in ("100.96.57.25", "192.168.1.5", "0.0.0.0", "::"):
            with self.subTest(host=host):
                argv_nl = ["--host", host, "--port", "4100"]
                self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_nl, enabled), argv_nl)
                argv_eq = [f"--host={host}", "--port", "4100"]
                self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_eq, enabled), argv_eq)

        # lan_hub_enabled=False preserves everything
        argv_lb = ["--host", "127.0.0.1", "--port", "4100"]
        self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_lb, disabled), argv_lb)
        self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_lb, None), argv_lb)

        # Trailing --host with no value is left untouched
        argv_trail = ["--port", "4100", "--host"]
        self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_trail, enabled), argv_trail)

        # Arguments after -- are never modified
        argv_dd = ["--port", "4100", "--", "--host", "127.0.0.1"]
        self.assertEqual(_lan_hub.strip_inherited_loopback_host_args(argv_dd, enabled), argv_dd)

    def test_gate_remains_active_with_lan_hub_or_non_loopback(self) -> None:
        self.assertTrue(_lan_hub.is_gate_active({"lan_hub_enabled": True}, "127.0.0.1"))
        self.assertTrue(_lan_hub.is_gate_active({"lan_hub_enabled": True}, "0.0.0.0"))
        self.assertTrue(_lan_hub.is_gate_active({"lan_hub_enabled": False}, "0.0.0.0"))
        self.assertTrue(_lan_hub.is_gate_active({"lan_hub_enabled": False}, "100.96.57.25"))
        self.assertFalse(_lan_hub.is_gate_active({"lan_hub_enabled": False}, "127.0.0.1"))


class TestExecuteServerRestartLanHub(unittest.TestCase):
    def _run_restart(self, initial_argv: list[str], cfg: dict) -> list[str]:
        captured: dict[str, list[str]] = {}
        fake_proc = mock.Mock(pid=42424)
        fake_proc.poll.return_value = None

        def fake_spawn(cmd, *, cwd, stdout, stderr):
            captured["cmd"] = list(cmd)
            return fake_proc

        with mock.patch.object(_server, "_SERVER_ARGV", list(initial_argv)), \
             mock.patch.object(_server, "_ACTIVE_SERVER", None), \
             mock.patch.object(_server, "_RESTART_SPAWN_VERIFY_S", 0.0), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value=dict(cfg)), \
             mock.patch.object(_server, "_open_restart_log_handles", return_value=(None, None, [])), \
             mock.patch.object(_server, "_spawn_restart_replacement", side_effect=fake_spawn), \
             mock.patch.object(_server, "_agy_reaper") as mock_reaper, \
             mock.patch.object(_server.os, "_exit") as mock_exit:
            mock_reaper.reap_tracked_agy_procs.return_value = None
            _server._execute_server_restart(drain_timeout_s=0.0, force=True)
            mock_exit.assert_called_once_with(0)
        return captured["cmd"]

    def test_restart_drops_stale_loopback_host_when_lan_hub_enabled(self) -> None:
        cmd = self._run_restart(
            ["--host", "127.0.0.1", "--port", "4100"],
            {"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"},
        )
        self.assertNotIn("--host", cmd)
        self.assertNotIn("127.0.0.1", cmd)
        self.assertIn("--port", cmd)
        self.assertIn("4100", cmd)

    def test_restart_preserves_explicit_host_even_when_lan_hub_enabled(self) -> None:
        cmd = self._run_restart(
            ["--host", "127.0.0.1", "--explicit-host", "--port", "4100"],
            {"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"},
        )
        self.assertIn("--host", cmd)
        self.assertIn("127.0.0.1", cmd)
        self.assertIn("--explicit-host", cmd)

    def test_restart_preserves_loopback_host_when_lan_hub_disabled(self) -> None:
        cmd = self._run_restart(
            ["--host", "127.0.0.1", "--port", "4100"],
            {"lan_hub_enabled": False},
        )
        self.assertIn("--host", cmd)
        self.assertIn("127.0.0.1", cmd)


class TestLaunchWolfedenPs1Contract(unittest.TestCase):
    def test_listen_host_defaults_empty_and_host_flag_is_conditional(self) -> None:
        text = LAUNCH_PS1.read_text(encoding="utf-8")
        self.assertIn('[string]$ListenHost = ""', text)
        self.assertNotIn('[string]$ListenHost = "127.0.0.1"', text)
        self.assertIn('$healthHost = if ($ListenHost -eq "0.0.0.0" -or -not $ListenHost) { "127.0.0.1" } else { $ListenHost }', text)
        self.assertIn('$howlArgs = @("den", "start", "--port", $Port.ToString(), "--repo", $repoRoot)', text)
        self.assertIn('$howlArgs += @("--host", $ListenHost)', text)
        self.assertIn('$rawArgs += @($serverScript, "--port", $Port.ToString())', text)
        self.assertIn('$rawArgs += @("--host", $ListenHost, "--explicit-host")', text)


if __name__ == "__main__":
    unittest.main()
