"""Hermetic unit and subprocess integration tests for scripts/first-run-sandbox.py (wp-kzl.10)."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
SANDBOX_SCRIPT = ROOT / "scripts" / "first-run-sandbox.py"


def _load_sandbox_module() -> Any:
    spec = importlib.util.spec_from_file_location("first_run_sandbox", SANDBOX_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _snapshot_tree(root: pathlib.Path) -> dict[str, int]:
    """Snapshot relative file paths -> st_mtime_ns for a directory (empty if missing)."""
    if not root.exists():
        return {}
    snap: dict[str, int] = {}
    for entry in root.rglob("*"):
        if entry.is_file():
            try:
                rel = entry.relative_to(root).as_posix()
                snap[rel] = entry.stat().st_mtime_ns
            except OSError:
                continue
    return snap


def _http_get_json(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


def _wait_for_file_json(path: pathlib.Path, proc: subprocess.Popen[Any], timeout: float = 35.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw:
                return json.loads(raw)
        if proc.poll() is not None:
            stdout = proc.stdout.read() if proc.stdout else ""
            stderr = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(
                f"Sandbox exited prematurely (rc={proc.returncode}) before writing ready file.\n"
                f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for ready file {path}")


def _send_graceful_stop(proc: subprocess.Popen[Any]) -> None:
    if os.name == "nt":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGINT)


class TestFirstRunSandboxUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_sandbox_module()

    def test_resolve_sandbox_port_refuses_4100(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.mod.resolve_sandbox_port(4100)
        self.assertIn("4100", str(ctx.exception))

    def test_cli_refuses_port_4100_with_exit_code_2(self) -> None:
        res = subprocess.run(
            [sys.executable, str(SANDBOX_SCRIPT), "--port", "4100", "--no-browser"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("4100", res.stderr)

    def test_resolve_sandbox_port_auto_picks_on_zero_and_busy(self) -> None:
        free_port = self.mod.resolve_sandbox_port(0)
        self.assertGreater(free_port, 0)
        self.assertNotEqual(free_port, 4100)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = int(blocker.getsockname()[1])
            picked = self.mod.resolve_sandbox_port(busy_port)
            self.assertGreater(picked, 0)
            self.assertNotEqual(picked, busy_port)
            self.assertNotEqual(picked, 4100)

    def test_build_sandbox_env_redirects_all_state_and_strips_tokens(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wp-kzl10-env-") as tmp:
            root = pathlib.Path(tmp) / "sb"
            base_env = {
                "PATH": os.environ.get("PATH", ""),
                "WOLFEDEN_THREAD_ID": "live-thread-123",
                "WOLFEDEN_THREAD_TOKEN": "secret-token",
                "WOLFEDEN_PROJECT_ID": "proj_live",
                "WOLFEDEN_TIER": "alpha",
                "WOLFEDEN_SCOPE": "pack",
                "WOLFEDEN_ALPHA_HANDLE": "wolfe",
                "WOLFE_PACK_RUNS_DIR": "/live/runs",
                "WOLFEPACK_ONBOARDING_STATE_PATH": "/live/onboarding.json",
                "CODEX_HOME": "/live/codex",
                "GEMINI_CONFIG_DIR": "/live/gemini",
            }
            env = self.mod.build_sandbox_env(root, 4199, base_env=base_env)
            root_resolved = root.resolve()

            for var in (
                "WOLFEDEN_THREAD_ID",
                "WOLFEDEN_THREAD_TOKEN",
                "WOLFEDEN_PROJECT_ID",
                "WOLFEDEN_TIER",
                "WOLFEDEN_SCOPE",
                "WOLFEDEN_ALPHA_HANDLE",
                "WOLFE_PACK_RUNS_DIR",
                "WOLFEPACK_ONBOARDING_STATE_PATH",
                "GEMINI_CONFIG_DIR",
            ):
                self.assertNotIn(var, env, f"Expected {var} to be stripped")

            for path_var in (
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "XDG_CONFIG_HOME",
                "XDG_DATA_HOME",
                "CLAUDE_HOME",
                "CODEX_HOME",
                "WOLFEPACK_HOME",
                "WOLFEDEN_RUNS_DIR",
                "WOLFEDEN_ELECTRON_USER_DATA",
            ):
                val = pathlib.Path(env[path_var]).resolve()
                self.assertTrue(
                    val.is_relative_to(root_resolved),
                    f"{path_var}={val} must be inside {root_resolved}",
                )

            if os.name == "nt":
                self.assertTrue(env["HOMEDRIVE"])
                self.assertTrue(env["HOMEPATH"])
                combined = pathlib.Path(env["HOMEDRIVE"] + env["HOMEPATH"]).resolve()
                self.assertEqual(combined, pathlib.Path(env["HOME"]).resolve())

            self.assertEqual(env["WOLFEDEN_HOST"], "127.0.0.1")
            self.assertEqual(env["WOLFEDEN_PORT"], "4199")
            self.assertEqual(env["WOLFEDEN_SANDBOX"], "1")
            self.assertEqual(env["WOLFEDEN_NO_PROXY"], "1")

            with self.assertRaises(ValueError):
                self.mod.build_sandbox_env(root, 4100, base_env=base_env)

    def test_resolve_desktop_launch_cmd_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wp-kzl10-desk-") as tmp:
            fake_repo = pathlib.Path(tmp)
            desktop_dir = fake_repo / "packages" / "desktop"
            electron_dir = desktop_dir / "node_modules" / ".bin"
            electron_dir.mkdir(parents=True)
            electron_bin = electron_dir / ("electron.cmd" if os.name == "nt" else "electron")
            electron_bin.write_text("", encoding="utf-8")

            # Falls back to local electron binary when packaged exe is absent
            cmd_electron = self.mod.resolve_desktop_launch_cmd(fake_repo)
            self.assertEqual(
                cmd_electron,
                [str(electron_bin.resolve()), str(desktop_dir.resolve())],
            )

            # Prefers staged win-unpacked/WolfeDen.exe over node_modules/.bin/electron
            packaged_exe = desktop_dir / "dist" / "win-unpacked" / "WolfeDen.exe"
            packaged_exe.parent.mkdir(parents=True)
            packaged_exe.write_text("", encoding="utf-8")
            cmd_packaged = self.mod.resolve_desktop_launch_cmd(fake_repo)
            self.assertEqual(cmd_packaged, [str(packaged_exe.resolve())])

            # Respects explicit --desktop-exe override
            override_exe = fake_repo / "custom-wolfeden.exe"
            override_exe.write_text("", encoding="utf-8")
            cmd_override = self.mod.resolve_desktop_launch_cmd(
                fake_repo,
                desktop_exe=str(override_exe),
            )
            self.assertEqual(cmd_override, [str(override_exe.resolve())])

            # Fails clearly when nothing is built/installed
            empty_repo = fake_repo / "empty"
            empty_repo.mkdir()
            with self.assertRaises(FileNotFoundError):
                self.mod.resolve_desktop_launch_cmd(empty_repo)


class TestFirstRunSandboxIntegration(unittest.TestCase):
    def _spawn_sandbox(
        self, extra_args: list[str], *, env: dict[str, str] | None = None
    ) -> subprocess.Popen[str]:
        kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
        }
        if env is not None:
            kwargs["env"] = env
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen([sys.executable, str(SANDBOX_SCRIPT), *extra_args], **kwargs)

    def test_browser_sandbox_day0_isolation_and_cleanup(self) -> None:
        # Use a populated synthetic outer home so the test proves the sandbox
        # neither reads nor mutates outer user state, without racing a live
        # host WolfeDen server that may write to the real ~/.wolfepack concurrently.
        with tempfile.TemporaryDirectory(prefix="wp-kzl10-ready-") as tmp:
            tmp_root = pathlib.Path(tmp)
            outer_home = tmp_root / "outer_home"
            outer_wp = outer_home / ".wolfepack"
            outer_claude = outer_home / ".claude"
            outer_wp.mkdir(parents=True)
            outer_claude.mkdir(parents=True)
            (outer_wp / "onboarding-state.json").write_text(
                json.dumps({"state": "celebration_complete", "install_profile": "existing_complete"}),
                encoding="utf-8",
            )
            (outer_claude / "wolfeden.json").write_text(
                json.dumps({"warm_sessions_enabled": True}),
                encoding="utf-8",
            )
            (outer_claude / "wolfeden-projects.json").write_text(
                json.dumps({"projects": [{"id": "proj_outer", "name": "OuterRepo"}]}),
                encoding="utf-8",
            )
            before_wp = _snapshot_tree(outer_wp)
            before_claude = _snapshot_tree(outer_claude)

            outer_env = os.environ.copy()
            outer_env["HOME"] = str(outer_home)
            outer_env["USERPROFILE"] = str(outer_home)
            outer_env["CLAUDE_HOME"] = str(outer_claude)
            outer_env["WOLFEPACK_HOME"] = str(outer_wp)

            ready_file = tmp_root / "ready.json"
            proc = self._spawn_sandbox(
                ["--port", "0", "--no-browser", "--ready-file", str(ready_file)],
                env=outer_env,
            )
            sandbox_dir: pathlib.Path | None = None
            try:
                ready = _wait_for_file_json(ready_file, proc)
                self.assertEqual(ready["install_profile"], "fresh")
                self.assertFalse(ready["desktop_mode"])
                self.assertNotEqual(ready["port"], 4100)
                sandbox_dir = pathlib.Path(ready["sandbox_dir"])
                self.assertTrue(sandbox_dir.is_dir())

                base = ready["url"].rstrip("/")
                status_ob, ob = _http_get_json(f"{base}/api/onboarding")
                self.assertEqual(status_ob, 200)
                self.assertEqual(ob.get("install_profile"), "fresh")
                self.assertIn(ob.get("state"), ("not_started", "welcome"))

                status_proj, proj = _http_get_json(f"{base}/api/projects")
                self.assertEqual(status_proj, 200)
                proj_list = proj.get("projects", proj) if isinstance(proj, dict) else proj
                self.assertEqual(len(proj_list or []), 0, f"Expected 0 leaked projects, got: {proj}")

                status_sess, sess = _http_get_json(f"{base}/api/sessions")
                self.assertEqual(status_sess, 200)
                sess_list = sess.get("sessions", sess) if isinstance(sess, dict) else sess
                self.assertEqual(len(sess_list or []), 0, f"Expected 0 leaked sessions, got: {sess}")
            finally:
                _send_graceful_stop(proc)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            if sandbox_dir is not None:
                self.assertFalse(
                    sandbox_dir.exists(),
                    f"Temp sandbox dir should be deleted on clean exit: {sandbox_dir}",
                )

            self.assertEqual(
                _snapshot_tree(outer_wp),
                before_wp,
                "Outer ~/.wolfepack was modified by sandbox run!",
            )
            self.assertEqual(
                _snapshot_tree(outer_claude),
                before_claude,
                "Outer ~/.claude was modified by sandbox run!",
            )

    def test_keep_flag_preserves_sandbox_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wp-kzl10-keep-") as tmp:
            ready_file = pathlib.Path(tmp) / "ready.json"
            proc = self._spawn_sandbox(
                ["--port", "0", "--no-browser", "--keep", "--ready-file", str(ready_file)]
            )
            sandbox_dir: pathlib.Path | None = None
            try:
                ready = _wait_for_file_json(ready_file, proc)
                sandbox_dir = pathlib.Path(ready["sandbox_dir"])
                self.assertTrue(sandbox_dir.is_dir())
            finally:
                _send_graceful_stop(proc)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            self.assertIsNotNone(sandbox_dir)
            assert sandbox_dir is not None
            try:
                self.assertTrue(
                    sandbox_dir.is_dir(),
                    f"--keep must preserve sandbox dir: {sandbox_dir}",
                )
            finally:
                shutil.rmtree(sandbox_dir, ignore_errors=True)

    def test_desktop_mode_passes_isolated_env_and_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wp-kzl10-desk-int-") as tmp:
            tmp_path = pathlib.Path(tmp)
            ready_file = tmp_path / "ready.json"
            captured_env_file = tmp_path / "captured-env.json"
            helper_py = tmp_path / "fake_desktop.py"
            helper_py.write_text(
                "import json, os, pathlib, sys\n"
                f"out = pathlib.Path({str(captured_env_file)!r})\n"
                "keys = ['WOLFEDEN_PORT', 'WOLFEDEN_HOST', 'WOLFEDEN_SANDBOX', "
                "'WOLFEDEN_ELECTRON_USER_DATA', 'USERPROFILE', 'HOME', 'WOLFEDEN_RUNS_DIR']\n"
                "out.write_text(json.dumps({k: os.environ.get(k, '') for k in keys}), encoding='utf-8')\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                desktop_exe = tmp_path / "fake_desktop.cmd"
                desktop_exe.write_text(
                    f'@echo off\r\n"{sys.executable}" "{helper_py}"\r\n',
                    encoding="utf-8",
                )
            else:
                desktop_exe = tmp_path / "fake_desktop.sh"
                desktop_exe.write_text(
                    f'#!/bin/sh\nexec "{sys.executable}" "{helper_py}"\n',
                    encoding="utf-8",
                )
                desktop_exe.chmod(0o755)

            proc = self._spawn_sandbox(
                [
                    "--port",
                    "0",
                    "--desktop",
                    "--desktop-exe",
                    str(desktop_exe),
                    "--ready-file",
                    str(ready_file),
                ]
            )
            try:
                rc = proc.wait(timeout=40)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                stdout = proc.stdout.read() if proc.stdout else ""
                stderr = proc.stderr.read() if proc.stderr else ""
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            self.assertEqual(rc, 0, f"Desktop sandbox failed (rc={rc}):\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
            ready = json.loads(ready_file.read_text(encoding="utf-8"))
            self.assertTrue(ready["desktop_mode"])
            sandbox_dir = pathlib.Path(ready["sandbox_dir"]).resolve()
            self.assertFalse(sandbox_dir.exists(), "Temp sandbox dir should be deleted after desktop exits")

            captured = json.loads(captured_env_file.read_text(encoding="utf-8"))
            self.assertEqual(captured["WOLFEDEN_SANDBOX"], "1")
            self.assertEqual(captured["WOLFEDEN_HOST"], "127.0.0.1")
            self.assertEqual(captured["WOLFEDEN_PORT"], str(ready["port"]))
            self.assertNotEqual(int(captured["WOLFEDEN_PORT"]), 4100)
            for key in ("WOLFEDEN_ELECTRON_USER_DATA", "USERPROFILE", "HOME", "WOLFEDEN_RUNS_DIR"):
                self.assertTrue(
                    pathlib.Path(captured[key]).resolve().is_relative_to(sandbox_dir),
                    f"{key}={captured[key]} must be inside {sandbox_dir}",
                )


if __name__ == "__main__":
    unittest.main()
