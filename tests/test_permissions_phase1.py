"""Unit tests for Approval Prompts Phase 1 (permissions store, worker plumbing, HTTP API, denials)."""

import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import permissions as _permissions  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


class _FakeHandler(_server.WolfeDenHandler):
    def __init__(self, path="", body_bytes=b"", headers=None):
        self.path = path
        if headers is None:
            self.headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        else:
            self.headers = dict(headers)
        if body_bytes and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body_bytes))
        self.rfile = io.BytesIO(body_bytes)
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((status, payload))


def _encode_sid(raw_id):
    return urllib.parse.quote(raw_id, safe="")


class PermissionsStoreAndValidationTests(unittest.TestCase):
    def test_atomic_read_modify_write_preserves_unknown_keys_and_never_leaks_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "claude-settings.json"
            agy_cfg = tmp_path / "agy-settings.json"
            extra_dir = tmp_path / "extra-workspace"
            extra_dir.mkdir()

            original = {
                "env": {"ANTHROPIC_API_KEY": "sk-super-secret", "CUSTOM_TOKEN": "tok-123"},
                "apiKeyHelper": "/usr/local/bin/helper",
                "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]},
                "enabledPlugins": {"context7@official": True},
                "extraKnownMarketplaces": {"local": {"source": "directory"}},
                "enableWorkflows": True,
                "autoMode": {"enabled": True},
                "permissions": {
                    "allow": ["Bash(git status:*)"],
                    "deny": ["Read(//**/.env)", "Read(//**/staging.env)"],
                },
            }
            user_cfg.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8", newline="\n")

            snap = _permissions.get_permissions_snapshot(scope="user", user_path=user_cfg, agy_path=agy_cfg)
            self.assertTrue(snap["ok"])
            self.assertEqual(snap["scope"], "user")
            self.assertTrue(snap["exists"])
            self.assertEqual(snap["allow"], ["Bash(git status:*)"])
            self.assertEqual(snap["deny"], ["Read(//**/.env)", "Read(//**/staging.env)"])
            self.assertEqual(snap["additional_directories"], [])
            self.assertEqual(snap["protected_deny"], list(_permissions.PROTECTED_DENY_PATTERNS))
            self.assertFalse(snap["agy"]["exists"])
            for forbidden in ("env", "apiKeyHelper", "hooks", "enabledPlugins", "autoMode"):
                self.assertNotIn(forbidden, snap)
            self.assertNotIn("sk-super-secret", json.dumps(snap))

            add_res = _permissions.add_permission(
                scope="user",
                target="claude",
                rule="Bash(python -m unittest:*)",
                directory=str(extra_dir),
                user_path=user_cfg,
                agy_path=agy_cfg,
            )
            self.assertTrue(add_res["ok"])
            self.assertFalse(add_res["duplicate"])
            self.assertEqual(add_res["added_rule"], "Bash(python -m unittest:*)")
            self.assertEqual(add_res["added_directory"], str(extra_dir.resolve()).replace("\\", "/"))
            self.assertNotIn("sk-super-secret", json.dumps(add_res))

            # Duplicate add returns duplicate=True without duplicating entries.
            dup_res = _permissions.add_permission(
                scope="user",
                target="claude",
                rule="Bash(python -m unittest:*)",
                directory=str(extra_dir),
                user_path=user_cfg,
                agy_path=agy_cfg,
            )
            self.assertTrue(dup_res["duplicate"])
            self.assertIsNone(dup_res["added_rule"])
            self.assertIsNone(dup_res["added_directory"])

            raw_after = json.loads(user_cfg.read_text(encoding="utf-8"))
            self.assertEqual(raw_after["env"], original["env"])
            self.assertEqual(raw_after["apiKeyHelper"], original["apiKeyHelper"])
            self.assertEqual(raw_after["hooks"], original["hooks"])
            self.assertEqual(raw_after["enabledPlugins"], original["enabledPlugins"])
            self.assertEqual(raw_after["extraKnownMarketplaces"], original["extraKnownMarketplaces"])
            self.assertEqual(raw_after["enableWorkflows"], True)
            self.assertEqual(raw_after["autoMode"], original["autoMode"])
            self.assertEqual(raw_after["permissions"]["deny"], original["permissions"]["deny"])
            self.assertIn("Bash(python -m unittest:*)", raw_after["permissions"]["allow"])
            self.assertEqual(len(raw_after["permissions"]["additionalDirectories"]), 1)

            # Verify no BOM and LF line endings.
            raw_bytes = user_cfg.read_bytes()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw_bytes)

            # Remove rule and directory.
            rem_res = _permissions.remove_permission(
                scope="user",
                target="claude",
                rule="Bash(python -m unittest:*)",
                directory=str(extra_dir),
                user_path=user_cfg,
                agy_path=agy_cfg,
            )
            self.assertTrue(rem_res["ok"])
            self.assertTrue(rem_res["removed"])
            self.assertNotIn("Bash(python -m unittest:*)", rem_res["snapshot"]["allow"])
            self.assertEqual(rem_res["snapshot"]["additional_directories"], [])
            # Unrelated keys still intact.
            raw_final = json.loads(user_cfg.read_text(encoding="utf-8"))
            self.assertEqual(raw_final["env"], original["env"])
            self.assertEqual(raw_final["hooks"], original["hooks"])

    def test_protected_env_deny_guardrails_block_allow_and_cannot_be_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            agy_cfg = tmp_path / "agy.json"
            user_cfg.write_text(
                json.dumps({
                    "permissions": {
                        "allow": ["Bash(git status:*)"],
                        "deny": ["Read(//**/.env)", "Read(//**/staging.env)"],
                    }
                }) + "\n",
                encoding="utf-8",
            )

            for bad_rule in (
                "Read(//**/.env)",
                "Read(//**/staging.env)",
                "Read(C:/code/acme-app/.env)",
                "Read(C:/code/app/staging.env)",
                "Read(C:/code/app/*.env)",
                "Read(C:/code/app/.env.local)",
                "Edit(.env)",
                "Bash(cat .env)",
                "*",
                "Bash(*)",
            ):
                with self.assertRaises(ValueError, msg=f"should reject {bad_rule}"):
                    _permissions.add_permission(
                        scope="user", target="claude", rule=bad_rule, user_path=user_cfg, agy_path=agy_cfg
                    )

            # Attempting to remove a deny rule must NOT touch permissions.deny.
            rem = _permissions.remove_permission(
                scope="user",
                target="claude",
                rule="Read(//**/.env)",
                user_path=user_cfg,
                agy_path=agy_cfg,
            )
            self.assertTrue(rem["ok"])
            self.assertFalse(rem["removed"])
            self.assertEqual(rem["snapshot"]["deny"], ["Read(//**/.env)", "Read(//**/staging.env)"])

            # Merged settings ALWAYS includes PROTECTED_DENY_PATTERNS even if user file is empty/missing.
            empty_user = tmp_path / "missing-settings.json"
            merged = _permissions.build_merged_permissions_settings(
                base_env={"ANTHROPIC_MODEL": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]"},
                user_path=empty_user,
            )
            for pat in _permissions.PROTECTED_DENY_PATTERNS:
                self.assertIn(pat, merged["permissions"]["deny"])
            self.assertEqual(merged["env"], {"ANTHROPIC_MODEL": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]"})

    def test_corrupted_json_raises_value_error_without_clobbering_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bad_claude = tmp_path / "settings.json"
            bad_agy = tmp_path / "agy.json"
            raw_corrupt = "{ this is not valid json !!!"
            bad_claude.write_text(raw_corrupt, encoding="utf-8")
            bad_agy.write_text('["not", "a", "dict"]', encoding="utf-8")

            with self.assertRaises(ValueError):
                _permissions.add_permission(
                    scope="user", target="claude", rule="Bash(git status:*)", user_path=bad_claude, agy_path=bad_agy
                )
            self.assertEqual(bad_claude.read_text(encoding="utf-8"), raw_corrupt)

            with self.assertRaises(ValueError):
                _permissions.remove_permission(
                    scope="user", target="claude", rule="Bash(git status:*)", user_path=bad_claude, agy_path=bad_agy
                )
            self.assertEqual(bad_claude.read_text(encoding="utf-8"), raw_corrupt)

            with self.assertRaises(ValueError):
                _permissions.add_permission(
                    scope="user", target="agy", rule="command(git status:*)", user_path=tmp_path / "ok.json", agy_path=bad_agy
                )
            self.assertEqual(bad_agy.read_text(encoding="utf-8"), '["not", "a", "dict"]')

    def test_validation_rejects_bad_inputs_and_normalizes_and_dedupes_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            agy_cfg = tmp_path / "agy.json"
            sub = tmp_path / "SubDir"
            sub.mkdir()
            fs_root = pathlib.Path(sub.resolve().anchor)

            # Invalid rules.
            for bad_rule in ("", "   ", "-flag", "Bash(git\nstatus)", "Bash(git\x00)", "a" * 501, 123):
                with self.assertRaises(ValueError, msg=f"expected failure for {bad_rule!r}"):
                    _permissions.add_permission(
                        scope="user", target="claude", rule=bad_rule, user_path=user_cfg, agy_path=agy_cfg
                    )

            # Invalid directories (leading dash, control chars, non-existent, root, too long).
            for bad_dir in (
                "-dir",
                str(sub) + "\n",
                str(tmp_path / "does-not-exist"),
                str(fs_root),
                "x" * 401,
            ):
                with self.assertRaises(ValueError, msg=f"expected failure for dir {bad_dir!r}"):
                    _permissions.add_permission(
                        scope="user", target="claude", directory=bad_dir, user_path=user_cfg, agy_path=agy_cfg
                    )

            # Invalid scope / target / missing both rule and dir / missing project cwd.
            with self.assertRaises(ValueError):
                _permissions.get_permissions_snapshot(scope="global", user_path=user_cfg, agy_path=agy_cfg)
            with self.assertRaises(ValueError):
                _permissions.get_permissions_snapshot(scope="project", cwd=None, user_path=user_cfg, agy_path=agy_cfg)
            with self.assertRaises(ValueError):
                _permissions.add_permission(scope="user", target="codex", rule="Bash(git:*)", user_path=user_cfg, agy_path=agy_cfg)
            with self.assertRaises(ValueError):
                _permissions.add_permission(scope="user", target="claude", user_path=user_cfg, agy_path=agy_cfg)
            with self.assertRaises(ValueError):
                _permissions.add_permission(scope="user", target="agy", directory=str(sub), user_path=user_cfg, agy_path=agy_cfg)

            # Forward-slash normalization & case-insensitive dedupe on Windows.
            res1 = _permissions.add_permission(
                scope="user", target="claude", directory=str(sub), user_path=user_cfg, agy_path=agy_cfg
            )
            self.assertNotIn("\\", res1["added_directory"])
            self.assertFalse(res1["duplicate"])

            alt_path = str(sub).lower() if os.name == "nt" else str(sub)
            res2 = _permissions.add_permission(
                scope="user", target="claude", directory=alt_path, user_path=user_cfg, agy_path=agy_cfg
            )
            self.assertTrue(res2["duplicate"])
            self.assertEqual(len(res2["snapshot"]["additional_directories"]), 1)

    def test_agy_target_read_add_remove_preserves_unrelated_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "claude.json"
            agy_cfg = tmp_path / "agy.json"
            agy_cfg.write_text(
                json.dumps({
                    "theme": "warm-dark",
                    "modelSettings": {"default": "gemini-4-neon-high"},
                    "permissions": {
                        "allow": ["read_file(C:/code/wolfepack/**)"],
                        "deny": ["read_file(//**/.env)"],
                    },
                }) + "\n",
                encoding="utf-8",
            )

            add_res = _permissions.add_permission(
                scope="user",
                target="agy",
                rule="command(git status:*)",
                user_path=user_cfg,
                agy_path=agy_cfg,
            )
            self.assertTrue(add_res["ok"])
            self.assertEqual(add_res["added_rule"], "command(git status:*)")
            self.assertIn("command(git status:*)", add_res["snapshot"]["agy"]["allow"])
            self.assertEqual(add_res["snapshot"]["agy"]["deny"], ["read_file(//**/.env)"])

            # Removing a deny entry does not touch agy deny.
            rem_deny = _permissions.remove_permission(
                scope="user", target="agy", rule="read_file(//**/.env)", user_path=user_cfg, agy_path=agy_cfg
            )
            self.assertFalse(rem_deny["removed"])

            rem_ok = _permissions.remove_permission(
                scope="user", target="agy", rule="command(git status:*)", user_path=user_cfg, agy_path=agy_cfg
            )
            self.assertTrue(rem_ok["removed"])
            self.assertNotIn("command(git status:*)", rem_ok["snapshot"]["agy"]["allow"])

            persisted = json.loads(agy_cfg.read_text(encoding="utf-8"))
            self.assertEqual(persisted["theme"], "warm-dark")
            self.assertEqual(persisted["modelSettings"], {"default": "gemini-4-neon-high"})
            self.assertEqual(persisted["permissions"]["deny"], ["read_file(//**/.env)"])


class ProviderAndWorkerPlumbingTests(unittest.TestCase):
    def test_merged_settings_for_ccr_and_local_routes_exclude_user_env_and_include_add_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "user-settings.json"
            proj_cwd = tmp_path / "repo"
            proj_cwd.mkdir()
            (proj_cwd / ".claude").mkdir()
            extra_user_dir = tmp_path / "shared-docs"
            extra_user_dir.mkdir()
            extra_proj_dir = tmp_path / "sibling-lib"
            extra_proj_dir.mkdir()

            user_cfg.write_text(
                json.dumps({
                    "env": {"SECRET_API_KEY": "must-never-leak"},
                    "permissions": {
                        "allow": ["Bash(git status:*)"],
                        "deny": ["Read(//**/custom-secret.txt)"],
                        "additionalDirectories": [str(extra_user_dir), str(proj_cwd)],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            (proj_cwd / ".claude" / "settings.local.json").write_text(
                json.dumps({
                    "permissions": {
                        "allow": ["Bash(python -m unittest:*)"],
                        "additionalDirectories": [str(extra_proj_dir)],
                    }
                }) + "\n",
                encoding="utf-8",
            )

            with mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg):
                env_dict = {}
                ccr_path = _providers.build_ccr_settings_override(
                    "OpenRouter/deepseek/deepseek-v4.1-flash[1m]", env=env_dict, cwd=str(proj_cwd)
                )
                self.assertIsNotNone(ccr_path)
                try:
                    data = json.loads(pathlib.Path(ccr_path).read_text(encoding="utf-8"))
                    self.assertNotIn("SECRET_API_KEY", json.dumps(data))
                    self.assertEqual(data["env"]["ANTHROPIC_MODEL"], "OpenRouter/deepseek/deepseek-v4.1-flash[1m]")
                    self.assertIn("Bash(git status:*)", data["permissions"]["allow"])
                    self.assertIn("Bash(python -m unittest:*)", data["permissions"]["allow"])
                    for pat in _permissions.PROTECTED_DENY_PATTERNS:
                        self.assertIn(pat, data["permissions"]["deny"])
                    self.assertIn("Read(//**/custom-secret.txt)", data["permissions"]["deny"])
                    norm_user = str(extra_user_dir.resolve()).replace("\\", "/")
                    norm_proj = str(extra_proj_dir.resolve()).replace("\\", "/")
                    norm_cwd = str(proj_cwd.resolve()).replace("\\", "/")
                    self.assertIn(norm_user, data["permissions"]["additionalDirectories"])
                    self.assertIn(norm_proj, data["permissions"]["additionalDirectories"])
                    # cwd itself is excluded from additionalDirectories.
                    self.assertNotIn(norm_cwd, data["permissions"]["additionalDirectories"])
                finally:
                    os.unlink(ccr_path)

                # The same merge applies to local Basalt routes (the CCR harness path).
                basalt_path = _providers.build_ccr_settings_override(
                    "basalt/qwen4-35b-a3b", env={}, cwd=str(proj_cwd)
                )
                self.assertIsNotNone(basalt_path)
                try:
                    bdata = json.loads(pathlib.Path(basalt_path).read_text(encoding="utf-8"))
                    self.assertNotIn("SECRET_API_KEY", json.dumps(bdata))
                    self.assertEqual(bdata["env"]["ANTHROPIC_MODEL"], "basalt/qwen4-35b-a3b")
                    self.assertIn("Bash(git status:*)", bdata["permissions"]["allow"])
                    self.assertIn("Bash(python -m unittest:*)", bdata["permissions"]["allow"])
                    for pat in _permissions.PROTECTED_DENY_PATTERNS:
                        self.assertIn(pat, bdata["permissions"]["deny"])
                    self.assertIn("Read(//**/custom-secret.txt)", bdata["permissions"]["deny"])
                finally:
                    os.unlink(basalt_path)

    def test_run_provider_prompt_plumbs_add_dir_settings_and_default_mode_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            cwd_dir = tmp_path / "work"
            cwd_dir.mkdir()
            extra_dir = tmp_path / "extra"
            extra_dir.mkdir()
            user_cfg.write_text(
                json.dumps({
                    "env": {"LEAK_CHECK": "nope"},
                    "permissions": {
                        "allow": ["Bash(git diff:*)"],
                        "additionalDirectories": [str(extra_dir)],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            norm_extra = str(extra_dir.resolve()).replace("\\", "/")

            with mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg):
                # 1. Claude native with "default" -> mapped to "acceptEdits" + --add-dir
                captured_claude = []

                def fake_stream_claude(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
                    captured_claude.append(list(cmd))
                    return True, "ok", None, None

                with mock.patch.object(_providers, "_find_claude_bin", return_value="claude"), \
                     mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream_claude):
                    _providers.run_provider_prompt(
                        "claude-opus", "hi", str(cwd_dir), permission_mode="default", on_event=lambda _e: None
                    )
                c_cmd = captured_claude[0]
                self.assertEqual(c_cmd[c_cmd.index("--permission-mode") + 1], "acceptEdits")
                self.assertIn("--add-dir", c_cmd)
                self.assertEqual(c_cmd[c_cmd.index("--add-dir") + 1], norm_extra)

                # 2. Local Basalt (direct route): passes isolated Gate 0 --settings, cleans up temp file, plumbs --add-dir
                captured_basalt = []

                def fake_stream_basalt(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
                    settings_path = cmd[cmd.index("--settings") + 1]
                    settings_json = json.loads(pathlib.Path(settings_path).read_text(encoding="utf-8"))
                    captured_basalt.append((list(cmd), dict(env), settings_path, settings_json))
                    return True, "ok", None, None

                with mock.patch.object(_providers, "discover_basalt_models_info", return_value={"online": True, "models": ["qwen4-35b-a3b"]}), \
                     mock.patch.object(_providers, "_find_claude_bin", return_value="claude"), \
                     mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream_basalt):
                    _providers.run_provider_prompt(
                        "local-basalt", "hi", str(cwd_dir), permission_mode="auto", on_event=lambda _e: None
                    )
                o_cmd, o_env, o_settings_path, o_settings_json = captured_basalt[0]
                self.assertEqual(o_cmd[o_cmd.index("--model") + 1], "qwen4-35b-a3b")
                self.assertEqual(o_cmd[o_cmd.index("--permission-mode") + 1], "auto")
                self.assertEqual(o_cmd[o_cmd.index("--setting-sources") + 1], "project")
                self.assertIn("--add-dir", o_cmd)
                self.assertEqual(o_cmd[o_cmd.index("--add-dir") + 1], norm_extra)
                self.assertNotIn("Bash(git diff:*)", o_settings_json["permissions"].get("allow") or [])
                self.assertIn("Read(//**/.env)", o_settings_json["permissions"]["deny"])
                self.assertNotIn("LEAK_CHECK", json.dumps(o_settings_json))
                self.assertEqual(o_env["ANTHROPIC_MODEL"], "qwen4-35b-a3b")
                self.assertFalse(pathlib.Path(o_settings_path).exists())

                # 3. CCR (deepseek): passes --settings + --add-dir + cleans up temp file
                captured_ccr = []

                def fake_stream_ccr(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
                    settings_path = cmd[cmd.index("--settings") + 1]
                    settings_json = json.loads(pathlib.Path(settings_path).read_text(encoding="utf-8"))
                    captured_ccr.append((list(cmd), settings_path, settings_json))
                    return True, "ok", None, None

                with mock.patch.object(_providers, "_find_ccr_wrapper", return_value="/fake/ccr"), \
                     mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream_ccr):
                    _providers.run_provider_prompt(
                        "deepseek", "hi", str(cwd_dir), permission_mode="dontAsk", on_event=lambda _e: None
                    )
                r_cmd, r_settings_path, r_settings_json = captured_ccr[0]
                self.assertEqual(r_cmd[r_cmd.index("--permission-mode") + 1], "dontAsk")
                self.assertIn("--add-dir", r_cmd)
                self.assertEqual(r_cmd[r_cmd.index("--add-dir") + 1], norm_extra)
                self.assertNotIn("LEAK_CHECK", json.dumps(r_settings_json))
                self.assertIn("Read(//**/.env)", r_settings_json["permissions"]["deny"])
                self.assertFalse(pathlib.Path(r_settings_path).exists())

                # 4. agy CLI: passes --add-dir
                captured_agy = []

                def fake_stream_agy(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
                    captured_agy.append(list(cmd))
                    return True, "ok", None, "11111111-2222-3333-4444-555555555555"

                with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
                     mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"authenticated": True, "bin_path": "agy"}}), \
                     mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream_agy):
                    _providers.run_provider_prompt(
                        "antigravity-pro", "hi", str(cwd_dir), permission_mode="acceptEdits", on_event=lambda _e: None
                    )
                a_cmd = captured_agy[0]
                self.assertIn("--add-dir", a_cmd)
                self.assertEqual(a_cmd[a_cmd.index("--add-dir") + 1], norm_extra)

    def test_warm_worker_and_agy_spawn_plumb_add_dir_and_basalt_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            runs_dir = tmp_path / "runs"
            cwd_dir = tmp_path / "work"
            cwd_dir.mkdir()
            extra_dir = tmp_path / "extra"
            extra_dir.mkdir()
            user_cfg.write_text(
                json.dumps({
                    "permissions": {
                        "allow": ["Bash(git status:*)"],
                        "additionalDirectories": [str(extra_dir)],
                    }
                }) + "\n",
                encoding="utf-8",
            )
            norm_extra = str(extra_dir.resolve()).replace("\\", "/")

            class _DummyProc:
                pid = 4242
                stdin = io.StringIO()
                stdout = io.StringIO("")
                stderr = io.StringIO("")

                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            with mock.patch.object(pathlib.Path, "home", return_value=tmp_path), \
                 mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_find_ccr_wrapper", return_value=str(tmp_path / "ccr-wrapper.cmd")), \
                 mock.patch.object(_server, "_find_claude_exe", return_value="claude"):
                seen_cmds = []

                def fake_popen(cmd, **kwargs):
                    seen_cmds.append(list(cmd))
                    return _DummyProc()

                # WarmWorker for local Basalt with default -> acceptEdits + --settings + --add-dir
                with mock.patch("subprocess.Popen", side_effect=fake_popen):
                    w = _server._WarmWorker(
                        session_key="harness:r1",
                        source="harness",
                        session_id="11111111-2222-3333-4444-555555555555",
                        cwd=str(cwd_dir),
                        model="local-basalt",
                        permission_mode="default",
                        run_id="r1",
                    )
                    w.start()
                    # Wait briefly for reader thread to finish empty stdout and unlink temp settings.
                    import time
                    deadline = time.time() + 2.0
                    while w._settings_override_path and time.time() < deadline:
                        time.sleep(0.02)

                cmd0 = seen_cmds[0]
                self.assertEqual(cmd0[cmd0.index("--model") + 1], "basalt/qwen4-35b-a3b")
                self.assertEqual(cmd0[cmd0.index("--permission-mode") + 1], "acceptEdits")
                self.assertIn("--settings", cmd0)
                self.assertIn("--add-dir", cmd0)
                self.assertEqual(cmd0[cmd0.index("--add-dir") + 1], norm_extra)
                self.assertIsNone(w._settings_override_path)

                # _spawn_agy_run_thread plumbs --add-dir
                seen_agy = []

                def fake_agy_popen(cmd, **kwargs):
                    seen_agy.append(list(cmd))
                    return _DummyProc()

                with mock.patch.object(_providers, "_find_agy_bin", return_value="agy"), \
                     mock.patch("subprocess.Popen", side_effect=fake_agy_popen):
                    t_agy = _server._spawn_agy_run_thread(
                        run_id="agy1",
                        model="antigravity-pro",
                        cwd=str(cwd_dir),
                        prompt_text="hello",
                        permission_mode="auto",
                    )
                    if hasattr(t_agy, "join"):
                        t_agy.join(timeout=3.0)
                    else:
                        deadline2 = time.time() + 2.0
                        meta_f = runs_dir / "agy1.meta.json"
                        while time.time() < deadline2:
                            if meta_f.is_file():
                                try:
                                    if json.loads(meta_f.read_text(encoding="utf-8")).get("status") != "running":
                                        break
                                except (OSError, ValueError):
                                    pass
                            time.sleep(0.02)
                self.assertIn("--add-dir", seen_agy[0])
                self.assertEqual(seen_agy[0][seen_agy[0].index("--add-dir") + 1], norm_extra)
                self.assertEqual(seen_agy[0][seen_agy[0].index("--mode") + 1], "auto")


class PermissionsHttpEndpointTests(unittest.TestCase):
    def test_http_get_post_allow_post_remove_delete_allow_and_400s(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            agy_cfg = tmp_path / "agy.json"
            proj_cwd = tmp_path / "project"
            proj_cwd.mkdir()
            extra_dir = tmp_path / "extra"
            extra_dir.mkdir()

            with mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_permissions, "AGY_USER_SETTINGS_PATH", agy_cfg), \
                 mock.patch.object(_server, "DEMO_MODE", False):

                # 1. GET /api/permissions (user default)
                h_get = _FakeHandler(path="/api/permissions")
                h_get._handle_get()
                st, body = h_get.responses[-1]
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["scope"], "user")
                self.assertEqual(body["protected_deny"], list(_permissions.PROTECTED_DENY_PATTERNS))
                self.assertIn("agy", body)

                # 2. GET /api/permissions?scope=project without cwd -> 400
                h_bad_proj = _FakeHandler(path="/api/permissions?scope=project")
                h_bad_proj._handle_get()
                self.assertEqual(h_bad_proj.responses[-1][0], 400)

                # 3. GET /api/permissions?scope=project&cwd=... -> 200
                q_cwd = urllib.parse.quote(str(proj_cwd), safe="")
                h_proj = _FakeHandler(path=f"/api/permissions?scope=project&cwd={q_cwd}")
                h_proj._handle_get()
                self.assertEqual(h_proj.responses[-1][0], 200)
                self.assertEqual(h_proj.responses[-1][1]["scope"], "project")
                self.assertTrue(h_proj.responses[-1][1]["settings_path"].endswith("settings.local.json"))

                # 4. POST /api/permissions/allow -> 200
                allow_payload = json.dumps({
                    "scope": "project",
                    "cwd": str(proj_cwd),
                    "target": "claude",
                    "rule": "Bash(git status:*)",
                    "directory": str(extra_dir),
                }).encode("utf-8")
                h_add = _FakeHandler(path="/api/permissions/allow", body_bytes=allow_payload)
                h_add._handle_post()
                st, body = h_add.responses[-1]
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                self.assertFalse(body["duplicate"])
                self.assertEqual(body["added_rule"], "Bash(git status:*)")
                self.assertEqual(body["added_directory"], str(extra_dir.resolve()).replace("\\", "/"))
                self.assertIn("Bash(git status:*)", body["snapshot"]["allow"])

                # 5. POST /api/permissions/allow with .env -> 400
                bad_env = json.dumps({"scope": "user", "rule": "Read(//**/.env)"}).encode("utf-8")
                h_env = _FakeHandler(path="/api/permissions/allow", body_bytes=bad_env)
                h_env._handle_post()
                self.assertEqual(h_env.responses[-1][0], 400)

                # 6. POST /api/permissions/remove removes rule
                rem_rule = json.dumps({
                    "scope": "project",
                    "cwd": str(proj_cwd),
                    "target": "claude",
                    "rule": "Bash(git status:*)",
                }).encode("utf-8")
                h_rem = _FakeHandler(path="/api/permissions/remove", body_bytes=rem_rule)
                h_rem._handle_post()
                st, body = h_rem.responses[-1]
                self.assertEqual(st, 200)
                self.assertTrue(body["removed"])
                self.assertNotIn("Bash(git status:*)", body["snapshot"]["allow"])

                # 7. DELETE /api/permissions/allow removes directory via same handler
                del_dir = json.dumps({
                    "scope": "project",
                    "cwd": str(proj_cwd),
                    "target": "claude",
                    "directory": str(extra_dir),
                }).encode("utf-8")
                h_del = _FakeHandler(path="/api/permissions/allow", body_bytes=del_dir)
                h_del.do_DELETE()
                st, body = h_del.responses[-1]
                self.assertEqual(st, 200)
                self.assertTrue(body["removed"])
                self.assertEqual(body["snapshot"]["additional_directories"], [])


class PermissionDenialNormalizationTests(unittest.TestCase):
    def test_harness_result_permission_denials_and_protected_env_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            doc_dir = tmp_path / "docs"
            doc_dir.mkdir()
            target_file = doc_dir / "notes.md"
            target_file.write_text("hi", encoding="utf-8")
            norm_doc_dir = str(doc_dir.resolve()).replace("\\", "/")

            ev = {
                "type": "result",
                "timestamp": "2026-12-18T07:00:00Z",
                "duration_ms": 120,
                "num_turns": 1,
                "total_cost_usd": 0.01,
                "is_error": False,
                "permission_denials": [
                    {
                        "tool_name": "Read",
                        "tool_use_id": "tu_1",
                        "tool_input": {"file_path": str(target_file)},
                        "message": "Read outside workspace requires approval",
                    },
                    {
                        "tool_name": "Read",
                        "tool_use_id": "tu_2",
                        "tool_input": {"file_path": str(tmp_path / ".env")},
                        "message": "Blocked by deny rule",
                    },
                    {
                        "tool_name": "Bash",
                        "tool_use_id": "tu_3",
                        "tool_input": {"command": "git status --short"},
                    },
                    {
                        "tool_name": "Bash",
                        "tool_use_id": "tu_4",
                        "tool_input": {"command": "git status && rm -rf /"},
                    },
                ],
            }
            items = _server._normalize_harness_event(ev)
            denials = [it for it in items if it["kind"] == "permission_denial"]
            sys_res = [it for it in items if it["kind"] == "system_result"]
            self.assertEqual(len(denials), 4)
            self.assertEqual(len(sys_res), 1)

            # Normal file denial suggests directory + Read(<dir>/**).
            self.assertEqual(denials[0]["tool_name"], "Read")
            self.assertEqual(denials[0]["tool_use_id"], "tu_1")
            self.assertFalse(denials[0]["protected_blocked"])
            self.assertEqual(denials[0]["suggested_directory"], norm_doc_dir)
            self.assertEqual(denials[0]["suggested_rule"], f"Read({norm_doc_dir}/**)")

            # Protected .env denial sets protected_blocked=True and suppresses suggestions.
            self.assertTrue(denials[1]["protected_blocked"])
            self.assertIsNone(denials[1]["suggested_rule"])
            self.assertIsNone(denials[1]["suggested_directory"])

            # Safe shell command suggests tight prefix rule.
            self.assertFalse(denials[2]["protected_blocked"])
            self.assertEqual(denials[2]["suggested_rule"], "Bash(git status:*)")
            self.assertIsNone(denials[2]["suggested_directory"])

            # Chained unsafe shell command leaves suggested_rule=None.
            self.assertFalse(denials[3]["protected_blocked"])
            self.assertIsNone(denials[3]["suggested_rule"])

    def test_harness_and_claude_tool_result_refusal_emits_companion_permission_denial(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            ext_dir = tmp_path / "external"
            ext_dir.mkdir()
            ext_file = ext_dir / "README.md"
            ext_file.write_text("hello", encoding="utf-8")
            norm_ext = str(ext_dir.resolve()).replace("\\", "/")

            refusal_ev = {
                "type": "user",
                "timestamp": "2026-12-18T07:01:00Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_read_1",
                            "is_error": True,
                            "content": f"Claude requested permissions to read {ext_file}, but you haven't granted it yet.",
                        }
                    ],
                },
            }

            h_items = _server._normalize_harness_event(refusal_ev)
            self.assertEqual([it["kind"] for it in h_items], ["tool_result", "permission_denial"])
            self.assertEqual(h_items[1]["tool_name"], "Read")
            self.assertEqual(h_items[1]["suggested_directory"], norm_ext)
            self.assertEqual(h_items[1]["suggested_rule"], f"Read({norm_ext}/**)")
            self.assertFalse(h_items[1]["protected_blocked"])

            c_items = _server._normalize_claude_line(refusal_ev)
            self.assertEqual([it["kind"] for it in c_items], ["tool_result", "permission_denial"])
            self.assertEqual(c_items[1]["tool_use_id"], "tu_read_1")
            self.assertEqual(c_items[1]["suggested_directory"], norm_ext)

            # Non-permission tool errors do NOT emit permission_denial.
            normal_err_ev = {
                "type": "user",
                "timestamp": "2026-12-18T07:02:00Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_err_2",
                            "is_error": True,
                            "content": "AssertionError: expected 2, got 3",
                        }
                    ],
                },
            }
            self.assertEqual([it["kind"] for it in _server._normalize_harness_event(normal_err_ev)], ["tool_result"])
            self.assertEqual([it["kind"] for it in _server._normalize_claude_line(normal_err_ev)], ["tool_result"])

    def test_session_items_enriches_tool_result_denial_with_tool_use_and_dedupes_result_denial(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            runs_dir = tmp_path / "runs"
            runs_dir.mkdir()
            work_dir = tmp_path / "workspace"
            work_dir.mkdir()
            ext_dir = tmp_path / "outside"
            ext_dir.mkdir()
            ext_file = ext_dir / "design.md"
            ext_file.write_text("spec", encoding="utf-8")
            norm_ext = str(ext_dir.resolve()).replace("\\", "/")

            run_id = "denial-enrich-1"
            (runs_dir / f"{run_id}.meta.json").write_text(
                json.dumps({
                    "run_id": run_id,
                    "label": "Denial Enrich",
                    "model": "claude-opus",
                    "cwd": str(work_dir),
                    "permission_mode": "acceptEdits",
                    "status": "done",
                }) + "\n",
                encoding="utf-8",
            )
            events = [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-18T07:10:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "tu_edit_9", "name": "Edit", "input": {"file_path": str(ext_file)}}
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-12-18T07:10:01Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_edit_9",
                                "is_error": True,
                                "content": "Permission denied: file is outside of the allowed working directories.",
                            }
                        ],
                    },
                },
                {
                    "type": "result",
                    "timestamp": "2026-12-18T07:10:02Z",
                    "duration_ms": 50,
                    "num_turns": 1,
                    "is_error": False,
                    "permission_denials": [
                        {"tool_name": "Edit", "tool_use_id": "tu_edit_9", "tool_input": {"file_path": str(ext_file)}}
                    ],
                },
            ]
            (runs_dir / f"{run_id}.events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
            )

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={"effective_low_spend": False, "limit_reached": False}), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None):
                _meta, items, _total = _server._session_items("harness", run_id, 0)

            denials = [it for it in items if it["kind"] == "permission_denial"]
            self.assertEqual(len(denials), 1)
            self.assertEqual(denials[0]["tool_name"], "Edit")
            self.assertEqual(denials[0]["tool_use_id"], "tu_edit_9")
            self.assertEqual(denials[0]["suggested_directory"], norm_ext)
            self.assertEqual(denials[0]["suggested_rule"], f"Edit({norm_ext}/**)")
            self.assertFalse(denials[0]["protected_blocked"])


class PermissionModesAndWarmWorkerMatchesTests(unittest.TestCase):
    def test_allowed_permission_modes_and_default_cli_mapping(self):
        for m in ("acceptEdits", "auto", "plan", "manual", "dontAsk", "default"):
            self.assertIn(m, _server.ALLOWED_PERMISSION_MODES)
        self.assertEqual(_permissions.normalize_claude_cli_permission_mode("default"), "acceptEdits")
        self.assertEqual(_permissions.normalize_claude_cli_permission_mode("auto"), "auto")
        self.assertEqual(_permissions.normalize_claude_cli_permission_mode("manual"), "manual")
        self.assertEqual(_permissions.normalize_claude_cli_permission_mode("dontAsk"), "dontAsk")
        self.assertEqual(_permissions.normalize_claude_cli_permission_mode("plan"), "plan")

    def test_warm_worker_matches_invalidates_on_permission_mode_or_add_dirs_change(self):
        w = _server._WarmWorker(
            session_key="harness:test",
            source="harness",
            session_id="11111111-2222-3333-4444-555555555555",
            cwd=str(ROOT),
            model="claude-opus",
            effort="high",
            permission_mode="acceptEdits",
            add_dirs=("C:/code/alpha",),
        )
        self.assertTrue(w.matches("claude-opus", "high", permission_mode="acceptEdits", add_dirs=("C:/code/alpha",)))
        self.assertTrue(w.matches("claude-opus", "high", permission_mode="default", add_dirs=("C:/code/alpha",)))
        self.assertFalse(w.matches("claude-opus", "high", permission_mode="auto", add_dirs=("C:/code/alpha",)))
        self.assertFalse(w.matches("claude-opus", "high", permission_mode="plan", add_dirs=("C:/code/alpha",)))
        self.assertFalse(
            w.matches("claude-opus", "high", permission_mode="acceptEdits", add_dirs=("C:/code/alpha", "C:/code/beta"))
        )

    def test_warm_pool_restarts_worker_when_permission_mode_or_add_dirs_change(self):
        pool = _server._WarmSessionPool()
        stopped = []
        created = []

        class _FakeWorker:
            def __init__(self, **kw):
                self.model = kw.get("model") or ""
                self.effort = kw.get("effort") or ""
                self.permission_mode = kw.get("permission_mode") or "acceptEdits"
                self.add_dirs = tuple(kw.get("add_dirs") or ())
                self.permissions_fingerprint = kw.get("permissions_fingerprint")
                self.auto_close_after_turn = False
                self.busy = False
                self.alive = True
                created.append(self)

            def is_alive(self):
                return self.alive

            def matches(self, model, effort, permission_mode=None, add_dirs=None, permissions_fingerprint=None):
                if (model or "") != self.model or (effort or "") != self.effort:
                    return False
                if permission_mode is not None:
                    if _permissions.normalize_claude_cli_permission_mode(permission_mode) != _permissions.normalize_claude_cli_permission_mode(self.permission_mode):
                        return False
                if add_dirs is not None and tuple(add_dirs) != self.add_dirs:
                    return False
                if permissions_fingerprint is not None and permissions_fingerprint != self.permissions_fingerprint:
                    return False
                return True

            def start(self):
                pass

            def send_turn(self, prompt_text, display_text=None, clear_pending_compaction=False):
                pass

            def stop(self):
                self.alive = False
                stopped.append(self)

        with mock.patch.object(_server, "_WarmWorker", _FakeWorker), \
             mock.patch.object(pool, "_ensure_reaper", return_value=None):
            with mock.patch.object(_permissions, "get_effective_additional_dirs", return_value=["C:/extra/a"]):
                w1 = pool.send_message("harness:s1", "harness", "11111111-2222-3333-4444-555555555555", str(ROOT), "p1", model="claude-opus", permission_mode="acceptEdits")
                w2 = pool.send_message("harness:s1", "harness", "11111111-2222-3333-4444-555555555555", str(ROOT), "p2", model="claude-opus", permission_mode="default")
                self.assertIs(w1, w2)
                self.assertEqual(len(stopped), 0)

                # Changing permission_mode restarts worker.
                w3 = pool.send_message("harness:s1", "harness", "11111111-2222-3333-4444-555555555555", str(ROOT), "p3", model="claude-opus", permission_mode="auto")
                self.assertIsNot(w3, w1)
                self.assertEqual(len(stopped), 1)

            # Adding a new directory restarts worker on next reply.
            with mock.patch.object(_permissions, "get_effective_additional_dirs", return_value=["C:/extra/a", "C:/extra/b"]), \
                 mock.patch.object(_permissions, "get_permissions_fingerprint", return_value="fp-2"):
                w4 = pool.send_message("harness:s1", "harness", "11111111-2222-3333-4444-555555555555", str(ROOT), "p4", model="claude-opus", permission_mode="auto")
                self.assertIsNot(w4, w3)
                self.assertEqual(len(stopped), 2)
                self.assertEqual(w4.add_dirs, ("C:/extra/a", "C:/extra/b"))

            # Adding an allow rule (changing fingerprint only, same add_dirs/mode) restarts worker too.
            with mock.patch.object(_permissions, "get_effective_additional_dirs", return_value=["C:/extra/a", "C:/extra/b"]), \
                 mock.patch.object(_permissions, "get_permissions_fingerprint", return_value="fp-3"):
                w5 = pool.send_message("harness:s1", "harness", "11111111-2222-3333-4444-555555555555", str(ROOT), "p5", model="claude-opus", permission_mode="auto")
                self.assertIsNot(w5, w4)
                self.assertEqual(len(stopped), 3)
                self.assertEqual(w5.permissions_fingerprint, "fp-3")

    def test_post_reply_persists_updated_permission_mode_and_rejects_invalid_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            runs_dir = tmp_path / "runs"
            runs_dir.mkdir()
            cwd_dir = tmp_path / "repo"
            cwd_dir.mkdir()
            run_id = "reply-mode-test"
            sid = "11111111-2222-3333-4444-555555555555"
            meta_path = runs_dir / f"{run_id}.meta.json"
            events_path = runs_dir / f"{run_id}.events.jsonl"
            meta_path.write_text(
                json.dumps({
                    "run_id": run_id,
                    "label": "Test",
                    "model": "claude-opus",
                    "cwd": str(cwd_dir),
                    "permission_mode": "acceptEdits",
                    "session_id": sid,
                    "status": "done",
                }) + "\n",
                encoding="utf-8",
            )
            events_path.write_text("", encoding="utf-8")

            encoded = _encode_sid(f"harness:{run_id}")
            fake_route = {
                "effective_model": "claude-opus",
                "resolved_route": "claude-opus",
                "transport": "claude_cli",
                "billing_source": "plan",
                "billing_label": "Claude Plan",
                "fallback_level": 0,
                "requires_confirmation": False,
                "blocked": False,
                "warning": "",
            }

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": True, "auto_compact_enabled": False}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={"failover_policy": {}, "effective_low_spend": False, "maintenance_mode": False}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=fake_route), \
                 mock.patch.object(_server._WARM_POOL, "send_message") as m_send:

                # Invalid permission_mode -> 400
                h_bad = _FakeHandler()
                h_bad._post_reply(encoded, {"message": "hello", "permission_mode": "yolo"})
                self.assertEqual(h_bad.responses[-1][0], 400)
                m_send.assert_not_called()

                # Valid permission_mode="auto" -> persisted to meta.json and forwarded to warm pool
                h_ok = _FakeHandler()
                h_ok._post_reply(encoded, {"message": "continue", "permission_mode": "auto"})
                self.assertEqual(h_ok.responses[-1][0], 202)
                m_send.assert_called_once()
                self.assertEqual(m_send.call_args.kwargs["permission_mode"], "auto")
                persisted = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted["permission_mode"], "auto")


class SecurityAndRuntimeHardeningTests(unittest.TestCase):
    def test_ps_quote_escapes_all_five_powershell_single_quote_delimiters(self):
        raw = "a'b\u2018c\u2019d\u201ae\u201bf"
        quoted = _server._ps_quote(raw)
        self.assertEqual(
            quoted,
            "'a''b\u2018\u2018c\u2019\u2019d\u201a\u201ae\u201b\u201bf'",
        )

    def test_cmd_metachars_rejected_in_validate_directory_and_effective_dirs_but_removable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            agy_cfg = tmp_path / "agy.json"
            good_dir = tmp_path / "clean-dir"
            good_dir.mkdir()
            # Create a real directory whose name contains shell metacharacters (&, %) to verify rejection.
            bad_dir = tmp_path / "a&calc%PATH%"
            bad_dir.mkdir()
            smart_dir = tmp_path / "dir\u2019quote"
            smart_dir.mkdir()

            for risky in (bad_dir, smart_dir):
                with self.assertRaises(ValueError, msg=f"should reject {risky}"):
                    _permissions.validate_directory(str(risky), must_exist=True)

            # Even if hand-edited into settings.json, get_effective_additional_dirs drops them!
            user_cfg.write_text(
                json.dumps({
                    "permissions": {
                        "additionalDirectories": [str(bad_dir), str(smart_dir), str(good_dir)]
                    }
                }) + "\n",
                encoding="utf-8",
            )
            eff = _permissions.get_effective_additional_dirs(user_path=user_cfg)
            self.assertEqual(eff, [str(good_dir.resolve()).replace("\\", "/")])

            # Legacy/hand-edited metachar entry CAN still be cleaned up via remove_permission.
            rem = _permissions.remove_permission(
                scope="user", target="claude", directory=str(bad_dir), user_path=user_cfg, agy_path=agy_cfg
            )
            self.assertTrue(rem["ok"])
            self.assertTrue(rem["removed"])

    def test_secret_glob_colon_zero_width_and_blanket_rule_bypasses_all_blocked(self):
        blocked_rules = (
            # Colon/pipe/operator secret bypasses
            "Bash(cat .env:*)",
            "PowerShell(Get-Content .env:*)",
            "Bash(cat .env|head)",
            "Read(//**/staging.env:*)",
            "Read(//**/credentials.json:*)",
            # Glob obfuscations
            "Read(//**/*env*)",
            "Read(//**/.en?)",
            "Read(//**/.e*v)",
            "Read(//**/*.env*)",
            "*env*",
            # Zero-width / Unicode Cf format characters
            "Read(//**/.env\u200b)",
            "Bash(git\u200dstatus:*)",
            "Read(C:/code/app\ufeff/foo)",
            # Bare tool names
            "Bash",
            "PowerShell",
            "Read",
            "Edit",
            "Write",
            "Glob",
            "Grep",
            "command",
            "run_command",
            "read_file",
            "write_file",
            "edit_file",
            # Empty-prefix / blanket wildcards
            "Bash(:*)",
            "Bash(*:*)",
            "PowerShell(:*)",
            "command(:*)",
            "run_command(:*)",
            "Read(**)",
            "Read(//**)",
            "Read(/*)",
            "Read(C:/**)",
            "Edit(**)",
            "Write(**)",
            "read_file(**)",
            "Read()",
        )
        for bad in blocked_rules:
            with self.assertRaises(ValueError, msg=f"expected rule rejection for {bad!r}"):
                _permissions.validate_rule(bad)

        # Direct is_protected_secret_target also catches zero-width & glob bypasses.
        self.assertTrue(_permissions.is_protected_secret_target("Read(//**/.env\u200b)"))
        self.assertTrue(_permissions.is_protected_secret_target("Bash(cat .env:*)"))
        self.assertTrue(_permissions.is_protected_secret_target("Read(//**/*env*)"))
        self.assertTrue(_permissions.is_protected_secret_target("Read(//**/.en?)"))
        self.assertTrue(_permissions.is_protected_secret_target("Read(//**/.e*v)"))

        # Legitimate rules remain allowed.
        for good in (
            "Bash(git status:*)",
            "Bash(python -m unittest:*)",
            "PowerShell(Get-ChildItem:*)",
            "Read(C:/code/wolfepack/**)",
            "Edit(C:/code/wolfepack/packages/**)",
            "mcp__trello__read",
            "WebFetch(domain:docs.python.org)",
        ):
            self.assertEqual(_permissions.validate_rule(good), good)

    def test_sensitive_dirs_home_and_root_rejected_in_validate_dir_project_scope_and_suggestions(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = pathlib.Path(tmp) / "fakehome"
            fake_home.mkdir()
            user_cfg = pathlib.Path(tmp) / "user-settings.json"
            agy_cfg = pathlib.Path(tmp) / "agy-settings.json"
            fs_root = pathlib.Path(fake_home.resolve().anchor)

            sensitive_dirs = []
            for name in (".ssh", ".aws", ".gnupg", ".kube", ".claude", ".gemini"):
                d = fake_home / name
                d.mkdir()
                sub = d / "nested"
                sub.mkdir()
                sensitive_dirs.extend([d, sub])

            with mock.patch.object(pathlib.Path, "home", return_value=fake_home):
                for forbidden in [fs_root, fake_home] + sensitive_dirs:
                    with self.assertRaises(ValueError, msg=f"validate_directory should reject {forbidden}"):
                        _permissions.validate_directory(str(forbidden), must_exist=True)
                    with self.assertRaises(ValueError, msg=f"scope=project should reject cwd={forbidden}"):
                        _permissions.get_permissions_snapshot(
                            scope="project", cwd=str(forbidden), user_path=user_cfg, agy_path=agy_cfg
                        )

                # suggest_denial_fix must NOT suggest sensitive directories or rules pointing at them.
                ssh_cfg = fake_home / ".ssh" / "config"
                ssh_cfg.write_text("Host example\n", encoding="utf-8")
                fix = _permissions.suggest_denial_fix("Read", {"file_path": str(ssh_cfg)})
                self.assertIsNone(fix["suggested_directory"])
                self.assertIsNone(fix["suggested_rule"])

                # Legacy sensitive entry in additionalDirectories can still be removed.
                claude_dir = fake_home / ".claude"
                user_cfg.write_text(
                    json.dumps({"permissions": {"additionalDirectories": [str(claude_dir)]}}) + "\n",
                    encoding="utf-8",
                )
                rem = _permissions.remove_permission(
                    scope="user", target="claude", directory=str(claude_dir), user_path=user_cfg, agy_path=agy_cfg
                )
                self.assertTrue(rem["ok"])
                self.assertTrue(rem["removed"])
                self.assertEqual(rem["snapshot"]["additional_directories"], [])

    def test_temp_settings_cleanup_on_stop_reader_noop_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            user_cfg.write_text(json.dumps({"permissions": {"allow": ["Bash(git status:*)"]}}) + "\n", encoding="utf-8")

            # 1. _WarmWorker.stop() unlinks temp settings even if reader never ran.
            tmp_settings = _permissions.write_temp_permissions_settings(user_path=user_cfg)
            self.assertTrue(pathlib.Path(tmp_settings).is_file())
            w = _server._WarmWorker(
                session_key="harness:leak-test",
                source="harness",
                session_id="11111111-2222-3333-4444-555555555555",
                cwd=str(tmp_path),
                model="local-basalt",
                add_dirs=(),
                permissions_fingerprint="fp",
            )
            w._settings_override_path = tmp_settings
            w.stop()
            self.assertFalse(pathlib.Path(tmp_settings).exists())
            self.assertIsNone(w._settings_override_path)

            # 2. _reader_loop cleans up temp settings even when proc is None.
            tmp_settings2 = _permissions.write_temp_permissions_settings(user_path=user_cfg)
            w._settings_override_path = tmp_settings2
            w.proc = None
            w._reader_loop()
            self.assertFalse(pathlib.Path(tmp_settings2).exists())

            # 3. _run_ccr_turn cleans up override_path even when cmd-building raises.
            created_paths = []
            real_override = _providers.build_ccr_settings_override

            def _track_override(*a, **kw):
                p = real_override(*a, **kw)
                created_paths.append(p)
                return p

            with mock.patch.object(_providers, "_find_ccr_wrapper", return_value="/fake/ccr"), \
                 mock.patch.object(_providers, "build_ccr_settings_override", side_effect=_track_override), \
                 mock.patch.object(_permissions, "get_effective_additional_dirs", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    _providers._run_ccr_turn("OpenRouter/deepseek/deepseek-v4.1-flash[1m]", "hi", str(tmp_path), "", "acceptEdits", 10, {})
            self.assertEqual(len(created_paths), 1)
            self.assertFalse(pathlib.Path(created_paths[0]).exists())

            # 4. write_temp_permissions_settings unlinks temp file on write error.
            with mock.patch.object(json, "dumps", side_effect=TypeError("unserializable")):
                before = set(pathlib.Path(tempfile.gettempdir()).glob("wolfeden-settings-*.json"))
                with self.assertRaises(TypeError):
                    _permissions.write_temp_permissions_settings(user_path=user_cfg)
                after = set(pathlib.Path(tempfile.gettempdir()).glob("wolfeden-settings-*.json"))
                self.assertEqual(after - before, set())

    def test_permissions_fingerprint_changes_on_allow_rule_add_and_invalidates_warm_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            agy_cfg = tmp_path / "agy.json"
            work_dir = tmp_path / "repo"
            work_dir.mkdir()
            user_cfg.write_text(json.dumps({"permissions": {"allow": ["Bash(git status:*)"]}}) + "\n", encoding="utf-8")

            with mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg):
                fp1 = _permissions.get_permissions_fingerprint(cwd=str(work_dir))
                w = _server._WarmWorker(
                    session_key="harness:fp-test",
                    source="harness",
                    session_id="11111111-2222-3333-4444-555555555555",
                    cwd=str(work_dir),
                    model="claude-opus",
                    permission_mode="acceptEdits",
                )
                self.assertTrue(w.matches("claude-opus", "", permission_mode="acceptEdits", permissions_fingerprint=fp1))

                _permissions.add_permission(
                    scope="user", target="claude", rule="Bash(python -m unittest:*)", user_path=user_cfg, agy_path=agy_cfg
                )
                fp2 = _permissions.get_permissions_fingerprint(cwd=str(work_dir))
                self.assertNotEqual(fp1, fp2)
                self.assertFalse(w.matches("claude-opus", "", permission_mode="acceptEdits", permissions_fingerprint=fp2))

    def test_cold_launch_worker_maps_modes_to_howl_and_packrun_supported_values(self):
        seen_howl = []
        seen_ps1 = []

        with mock.patch.object(_server, "_find_howl_bin", return_value="howl.exe"), \
             mock.patch.object(_server, "_spawn_detached", side_effect=lambda args, **kw: seen_howl.append(list(args))):
            for raw_mode, expected in (
                ("plan", "plan"),
                ("manual", "default"),
                ("auto", "acceptEdits"),
                ("dontAsk", "acceptEdits"),
                ("acceptEdits", "acceptEdits"),
                ("default", "acceptEdits"),
            ):
                _server._launch_worker("deepseek", str(ROOT), raw_mode, "r1", "lbl", "task.md")
                args = seen_howl[-1]
                self.assertEqual(args[args.index("--permission-mode") + 1], expected, msg=f"howl mode for {raw_mode}")

        with mock.patch.object(_server, "_find_howl_bin", return_value=None), \
             mock.patch.object(_server, "_spawn_detached", side_effect=lambda args, **kw: seen_ps1.append(list(args))):
            for raw_mode, expected in (("plan", "plan"), ("manual", "default"), ("auto", "acceptEdits"), ("dontAsk", "acceptEdits")):
                _server._launch_worker("deepseek", str(ROOT), raw_mode, "r1", "lbl", "task.md")
                args = seen_ps1[-1]
                self.assertEqual(args[args.index("-PermissionMode") + 1], expected, msg=f"ps1 mode for {raw_mode}")

    def test_ordinary_os_ssh_python_errors_do_not_emit_permission_denial(self):
        false_positive_samples = (
            "PermissionError: [Errno 13] Permission denied: '/etc/shadow'",
            "Traceback (most recent call last):\n  File 'app.py', line 1\nPermissionError: [Errno 13] Permission denied",
            "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
            "EACCES: permission denied, open '/var/log/secret.log'",
            "rm: cannot remove 'locked.bin': Permission denied",
            "Access is denied.",
            "Pull request requires approval from at least 1 reviewer before merging.",
        )
        for sample in false_positive_samples:
            self.assertFalse(_permissions.is_permission_denial_text(sample), msg=f"false positive on {sample!r}")
            ev = {
                "type": "user",
                "timestamp": "2026-12-18T07:15:00Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_os", "is_error": True, "content": sample}],
                },
            }
            self.assertEqual([it["kind"] for it in _server._normalize_harness_event(ev)], ["tool_result"])
            self.assertEqual([it["kind"] for it in _server._normalize_claude_line(ev)], ["tool_result"])

    def test_demo_mode_blocks_permission_writes_with_403_and_never_touches_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            user_cfg = tmp_path / "settings.json"
            with mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_server, "DEMO_MODE", True):
                body = json.dumps({"scope": "user", "rule": "Bash(git status:*)"}).encode("utf-8")

                h_add = _FakeHandler(path="/api/permissions/allow", body_bytes=body)
                h_add._handle_post()
                self.assertEqual(h_add.responses[-1][0], 403)

                h_rem = _FakeHandler(path="/api/permissions/remove", body_bytes=body)
                h_rem._handle_post()
                self.assertEqual(h_rem.responses[-1][0], 403)

                h_del = _FakeHandler(path="/api/permissions/allow", body_bytes=body)
                h_del.do_DELETE()
                self.assertEqual(h_del.responses[-1][0], 403)

                self.assertFalse(user_cfg.exists())

    def test_permission_denial_emits_target_and_secondary_same_turn_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            runs_dir = tmp_path / "runs"
            runs_dir.mkdir()
            work_dir = tmp_path / "repo"
            work_dir.mkdir()
            ext_dir = tmp_path / "other"
            ext_dir.mkdir()
            ext_file = ext_dir / "file.txt"
            ext_file.write_text("x", encoding="utf-8")

            run_id = "agy-target-dedupe"
            (runs_dir / f"{run_id}.meta.json").write_text(
                json.dumps({
                    "run_id": run_id,
                    "label": "Agy Target",
                    "model": "antigravity-pro",
                    "transport": "agy_cli",
                    "cwd": str(work_dir),
                    "permission_mode": "acceptEdits",
                    "status": "done",
                }) + "\n",
                encoding="utf-8",
            )
            events = [
                {
                    "type": "user",
                    "timestamp": "2026-12-18T07:20:00Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "",
                                "is_error": True,
                                "content": f"Claude requested permissions to read {ext_file}, but you haven't granted it yet.",
                            }
                        ],
                    },
                },
                {
                    "type": "result",
                    "timestamp": "2026-12-18T07:20:01Z",
                    "duration_ms": 10,
                    "num_turns": 1,
                    "is_error": False,
                    "permission_denials": [
                        {"tool_name": "Read", "tool_use_id": "", "tool_input": {"file_path": str(ext_file)}}
                    ],
                },
            ]
            (runs_dir / f"{run_id}.events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
            )

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={"effective_low_spend": False, "limit_reached": False}), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None):
                _meta, items, _total = _server._session_items("harness", run_id, 0)

            denials = [it for it in items if it["kind"] == "permission_denial"]
            self.assertEqual(len(denials), 1)
            self.assertEqual(denials[0]["target"], "agy")


if __name__ == "__main__":
    unittest.main()
