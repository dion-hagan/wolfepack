#!/usr/bin/env python3
"""Hermetic unit tests for macOS Tailscale CLI discovery (Bead wp-11s)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LAN_NODE_PATH = REPO_ROOT / "scripts" / "lan-node.py"
PACKWIRE_NODE_PATH = REPO_ROOT / "scripts" / "packwire_node.py"

APP_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
HOMEBREW_TAILSCALE = "/opt/homebrew/bin/tailscale"
USRLOCAL_TAILSCALE = "/usr/local/bin/tailscale"
SAMPLE_TOKEN = "pw1_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-="


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lan_node = _load_mod("lan_node_wp11s_test", LAN_NODE_PATH)
pw = _load_mod("packwire_node_wp11s_test", PACKWIRE_NODE_PATH)


def _mock_fs(files: dict[str, bool]):
    """Build (isfile_fn, access_fn) stubs from {posix_path: is_executable}."""

    def fake_isfile(path) -> bool:
        return str(path) in files

    def fake_access(path, mode) -> bool:
        return bool(files.get(str(path), False)) and mode == os.X_OK

    return fake_isfile, fake_access


class TestFindTailscaleBin(unittest.TestCase):
    def test_prefers_shutil_which_even_on_darwin(self):
        fake_isfile, fake_access = _mock_fs({APP_TAILSCALE: True})
        with mock.patch.object(lan_node.sys, "platform", "darwin"), \
             mock.patch.object(lan_node.shutil, "which", return_value="/custom/bin/tailscale"), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=fake_isfile), \
             mock.patch.object(lan_node.os, "access", side_effect=fake_access):
            self.assertEqual(lan_node.find_tailscale_bin(), "/custom/bin/tailscale")

    def test_darwin_fallback_order_and_skips_non_executable(self):
        expected_order = (APP_TAILSCALE, HOMEBREW_TAILSCALE, USRLOCAL_TAILSCALE)
        self.assertEqual(lan_node.MACOS_TAILSCALE_CANDIDATES, expected_order)

        # App bundle wins when both app bundle and Homebrew exist.
        fake_isfile, fake_access = _mock_fs({
            APP_TAILSCALE: True,
            HOMEBREW_TAILSCALE: True,
            USRLOCAL_TAILSCALE: True,
        })
        with mock.patch.object(lan_node.sys, "platform", "darwin"), \
             mock.patch.object(lan_node.shutil, "which", return_value=None), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=fake_isfile), \
             mock.patch.object(lan_node.os, "access", side_effect=fake_access):
            self.assertEqual(lan_node.find_tailscale_bin(), APP_TAILSCALE)

        # Non-executable app bundle stub is skipped in favor of Homebrew.
        fake_isfile, fake_access = _mock_fs({
            APP_TAILSCALE: False,
            HOMEBREW_TAILSCALE: True,
            USRLOCAL_TAILSCALE: True,
        })
        with mock.patch.object(lan_node.sys, "platform", "darwin"), \
             mock.patch.object(lan_node.shutil, "which", return_value=None), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=fake_isfile), \
             mock.patch.object(lan_node.os, "access", side_effect=fake_access):
            self.assertEqual(lan_node.find_tailscale_bin(), HOMEBREW_TAILSCALE)

        # Missing app bundle and non-executable Homebrew fall through to /usr/local/bin.
        fake_isfile, fake_access = _mock_fs({
            HOMEBREW_TAILSCALE: False,
            USRLOCAL_TAILSCALE: True,
        })
        with mock.patch.object(lan_node.sys, "platform", "darwin"), \
             mock.patch.object(lan_node.shutil, "which", return_value=None), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=fake_isfile), \
             mock.patch.object(lan_node.os, "access", side_effect=fake_access):
            self.assertEqual(lan_node.find_tailscale_bin(), USRLOCAL_TAILSCALE)

        # None present falls back to bare "tailscale".
        fake_isfile, fake_access = _mock_fs({})
        with mock.patch.object(lan_node.sys, "platform", "darwin"), \
             mock.patch.object(lan_node.shutil, "which", return_value=None), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=fake_isfile), \
             mock.patch.object(lan_node.os, "access", side_effect=fake_access):
            self.assertEqual(lan_node.find_tailscale_bin(), "tailscale")

    def test_darwin_skips_candidate_raising_oserror(self):
        def flaky_isfile(path) -> bool:
            if str(path) == APP_TAILSCALE:
                raise OSError("permission denied")
            return str(path) == HOMEBREW_TAILSCALE

        with mock.patch.object(lan_node.sys, "platform", "darwin"), \
             mock.patch.object(lan_node.shutil, "which", return_value=None), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=flaky_isfile), \
             mock.patch.object(lan_node.os, "access", return_value=True):
            self.assertEqual(lan_node.find_tailscale_bin(), HOMEBREW_TAILSCALE)

    def test_non_darwin_never_checks_macos_candidates(self):
        for plat in ("win32", "linux"):
            with mock.patch.object(lan_node.sys, "platform", plat), \
                 mock.patch.object(lan_node.shutil, "which", return_value=None), \
                 mock.patch.object(lan_node.os.path, "isfile") as mock_isfile, \
                 mock.patch.object(lan_node.os, "access") as mock_access:
                self.assertEqual(lan_node.find_tailscale_bin(), "tailscale")
                mock_isfile.assert_not_called()
                mock_access.assert_not_called()

    def test_explicit_platform_override(self):
        fake_isfile, fake_access = _mock_fs({APP_TAILSCALE: True})
        with mock.patch.object(lan_node.sys, "platform", "linux"), \
             mock.patch.object(lan_node.shutil, "which", return_value=None), \
             mock.patch.object(lan_node.os.path, "isfile", side_effect=fake_isfile), \
             mock.patch.object(lan_node.os, "access", side_effect=fake_access):
            self.assertEqual(lan_node.find_tailscale_bin(platform="darwin"), APP_TAILSCALE)
            self.assertEqual(lan_node.find_tailscale_bin(platform="linux"), "tailscale")


class TestLanNodeTailscaleWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp11s-ln-")
        self.home = pathlib.Path(self._tmp.name)
        self._env_patch = mock.patch.dict(
            os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_detect_tailscale_ipv4_uses_resolved_macos_bin(self):
        seen = []

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="100.88.7.6\n", stderr="")

        with mock.patch.object(lan_node, "find_tailscale_bin", return_value=APP_TAILSCALE), \
             mock.patch.object(lan_node.subprocess, "run", side_effect=fake_run):
            self.assertEqual(lan_node.detect_tailscale_ipv4(), "100.88.7.6")
        self.assertEqual(seen, [[APP_TAILSCALE, "ip", "-4"]])

    def test_detect_tailscale_ipv4_returns_none_when_missing(self):
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(lan_node.subprocess, "run", side_effect=FileNotFoundError("no tailscale")) as mock_run:
            self.assertIsNone(lan_node.detect_tailscale_ipv4())
            self.assertEqual(mock_run.call_args[0][0], ["tailscale", "ip", "-4"])
            self.assertFalse(mock_run.call_args[1].get("shell", True))

    def test_token_send_uses_resolved_bin_and_dry_run_display(self):
        secret = "tok-wp11s-send-123"
        seen = []

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        # Dry-run shows resolved macOS path.
        out_buf = io.StringIO()
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value=APP_TAILSCALE), \
             mock.patch.object(lan_node, "read_token", return_value=(secret, "env:TEST")), \
             contextlib.redirect_stdout(out_buf):
            rc = lan_node.main(["token", "send", "peer-mac", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_buf.getvalue())["command"][0], APP_TAILSCALE)

        # Dry-run shows fallback "tailscale" when absent.
        out_buf = io.StringIO()
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(lan_node, "read_token", return_value=(secret, "env:TEST")), \
             contextlib.redirect_stdout(out_buf):
            rc = lan_node.main(["token", "send", "peer-mac", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_buf.getvalue())["command"][0], "tailscale")

        # Live send uses resolved macOS binary path.
        out_buf = io.StringIO()
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value=APP_TAILSCALE), \
             mock.patch.object(lan_node, "read_token", return_value=(secret, "env:TEST")), \
             mock.patch.object(lan_node.subprocess, "run", side_effect=fake_run), \
             contextlib.redirect_stdout(out_buf):
            rc = lan_node.main(["token", "send", "peer-mac", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:3], [APP_TAILSCALE, "file", "cp"])
        self.assertEqual(seen[0][4], "peer-mac:")

    def test_token_send_missing_tailscale_raises_lan_node_error(self):
        secret = "tok-wp11s-missing-123"
        ns = lan_node.build_parser().parse_args(["token", "send", "peer-mac"])
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(lan_node, "read_token", return_value=(secret, "env:TEST")), \
             mock.patch.object(lan_node.subprocess, "run", side_effect=FileNotFoundError("not found")) as mock_run:
            with self.assertRaises(lan_node.LanNodeError) as ctx:
                lan_node.cmd_token_send(ns)
            self.assertEqual(mock_run.call_args[0][0][0], "tailscale")
            self.assertFalse(mock_run.call_args[1].get("shell", True))
        self.assertEqual(str(ctx.exception), lan_node.tailscale_not_found_message("tailscale"))

    def test_token_import_uses_resolved_bin_and_raises_when_missing(self):
        secret = "tok-wp11s-import-123"
        seen = []
        stored = {}

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            seen.append(list(argv))
            dest = pathlib.Path(argv[3])
            (dest / "tok.json").write_text(
                json.dumps({
                    "type": "wolfepack-lan-token",
                    "version": 1,
                    "env_name": "WOLFEPACK_LAN_M4_TOKEN",
                    "fingerprint": lan_node.token_fingerprint(secret),
                    "token": secret,
                }),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        def fake_store(tok, env_name):
            stored[env_name] = tok
            return "mock-store"

        out_buf = io.StringIO()
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value=APP_TAILSCALE), \
             mock.patch.object(lan_node, "store_token", side_effect=fake_store), \
             mock.patch.object(lan_node.subprocess, "run", side_effect=fake_run), \
             contextlib.redirect_stdout(out_buf):
            rc = lan_node.main(["token", "import", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(stored["WOLFEPACK_LAN_M4_TOKEN"], secret)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:3], [APP_TAILSCALE, "file", "get"])

        # Missing binary raises LanNodeError, not raw FileNotFoundError.
        ns = lan_node.build_parser().parse_args(["token", "import"])
        with mock.patch.object(lan_node, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(lan_node.subprocess, "run", side_effect=FileNotFoundError("not found")) as mock_run:
            with self.assertRaises(lan_node.LanNodeError) as ctx:
                lan_node.cmd_token_import(ns)
            self.assertEqual(mock_run.call_args[0][0][0], "tailscale")
            self.assertFalse(mock_run.call_args[1].get("shell", True))
        self.assertEqual(str(ctx.exception), lan_node.tailscale_not_found_message("tailscale"))


class TestPackWireNodeTailscaleWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp11s-pw-")
        self.home = pathlib.Path(self._tmp.name)
        self._env_patch = mock.patch.dict(
            os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_send_invite_via_taildrop_uses_resolved_bin_and_raises_when_missing(self):
        seen = []

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch.object(pw._ln, "find_tailscale_bin", return_value=APP_TAILSCALE), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            pw._send_invite_via_taildrop("peer-mac", "node-a", "100.64.1.2:9443", SAMPLE_TOKEN)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:3], [APP_TAILSCALE, "file", "cp"])
        self.assertEqual(seen[0][4], "peer-mac:")

        with mock.patch.object(pw._ln, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(pw.subprocess, "run", side_effect=FileNotFoundError("not found")) as mock_run:
            with self.assertRaises(pw._ln.LanNodeError) as ctx:
                pw._send_invite_via_taildrop("peer-mac", "node-a", "100.64.1.2:9443", SAMPLE_TOKEN)
            self.assertEqual(mock_run.call_args[0][0][0], "tailscale")
            self.assertFalse(mock_run.call_args[1].get("shell", True))
        self.assertEqual(str(ctx.exception), pw._ln.tailscale_not_found_message("tailscale"))

    def test_resolve_incoming_invite_uses_resolved_bin_and_raises_when_missing(self):
        seen = []

        def fake_run(argv, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            seen.append(list(argv))
            dest = pathlib.Path(argv[3])
            (dest / "invite.json").write_text(
                json.dumps({"type": "packwire-invite", "invite": SAMPLE_TOKEN}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch.object(pw._ln, "find_tailscale_bin", return_value=HOMEBREW_TAILSCALE), \
             mock.patch.object(pw.subprocess, "run", side_effect=fake_run):
            token, src = pw._resolve_incoming_invite(None)
        self.assertEqual(token, SAMPLE_TOKEN)
        self.assertEqual(src, "taildrop:invite.json")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:3], [HOMEBREW_TAILSCALE, "file", "get"])

        with mock.patch.object(pw._ln, "find_tailscale_bin", return_value="tailscale"), \
             mock.patch.object(pw.subprocess, "run", side_effect=FileNotFoundError("not found")) as mock_run:
            with self.assertRaises(pw._ln.LanNodeError) as ctx:
                pw._resolve_incoming_invite(None)
            self.assertEqual(mock_run.call_args[0][0][0], "tailscale")
            self.assertFalse(mock_run.call_args[1].get("shell", True))
        self.assertEqual(str(ctx.exception), pw._ln.tailscale_not_found_message("tailscale"))

    def test_setup_and_pair_dry_run_display_resolved_bin_with_fallback(self):
        for resolved, expected in ((APP_TAILSCALE, APP_TAILSCALE), ("tailscale", "tailscale")):
            out_buf = io.StringIO()
            with mock.patch.object(pw._ln, "detect_tailscale_ipv4", return_value="100.64.10.20"), \
                 mock.patch.object(pw._ln, "find_tailscale_bin", return_value=resolved), \
                 mock.patch.object(pw, "find_packwire_bin", return_value=None), \
                 mock.patch.object(pw, "find_cargo_bin", return_value=None), \
                 mock.patch.object(pw.shutil, "which", return_value=None), \
                 mock.patch.object(pw.subprocess, "run") as mock_run, \
                 contextlib.redirect_stdout(out_buf):
                rc = pw.main([
                    "setup",
                    "--repo-dir", str(self.home / "repo"),
                    "--node-id", "alpha-node",
                    "--pair", "peer-mac",
                    "--dry-run",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            mock_run.assert_not_called()
            payload = json.loads(out_buf.getvalue())
            step = next(s for s in payload["steps"] if s["step"] == "taildrop_send_invite")
            self.assertEqual(step["command"][0], expected)

            out_buf = io.StringIO()
            with mock.patch.object(pw._ln, "find_tailscale_bin", return_value=resolved), \
                 mock.patch.object(pw.subprocess, "run") as mock_run, \
                 contextlib.redirect_stdout(out_buf):
                rc = pw.main([
                    "pair", "peer-mac",
                    "--invite", SAMPLE_TOKEN,
                    "--dry-run",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            mock_run.assert_not_called()
            payload = json.loads(out_buf.getvalue())
            step = next(s for s in payload["steps"] if s["step"] == "send_back_invite")
            self.assertEqual(step["command"][0], expected)


if __name__ == "__main__":
    unittest.main()
