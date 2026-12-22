"""Hermetic tests for P0 Security Gate 0 (H1 fail-closed PreToolUse hook, H2 isolated launch, H3 allow-list audit)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
HOOK_PATH = ROOT / "hooks" / "pretooluse-gate0.py"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import permissions as _permissions  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("pretooluse_gate0", str(HOOK_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load hook module from {HOOK_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()


def _decision(res: dict) -> tuple[str, str]:
    out = res["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    return out["permissionDecision"], out["permissionDecisionReason"]


def _run_hook_subprocess(stdin_text: str, env_overrides: dict[str, str] | None = None) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("WOLFEDEN_PROJECT_ID", "WOLFEPACK_GATE0_POLICY_PATH", "WOLFEPACK_PROJECTS_DIR", "WOLFEPACK_GATE0_TIMEOUT_S")
    }
    if env_overrides:
        env.update(env_overrides)
    kwargs = {
        "input": stdin_text,
        "text": True,
        "encoding": "utf-8",
        "capture_output": True,
        "env": env,
        "timeout": 15,
    }
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    proc = subprocess.run([sys.executable, str(HOOK_PATH)], **kwargs)
    if proc.returncode != 0:
        raise AssertionError(f"Hook exited {proc.returncode}: stderr={proc.stderr!r} stdout={proc.stdout!r}")
    return json.loads(proc.stdout.strip())


def _write_project(projects_dir: pathlib.Path, project_id: str, root_cwd: pathlib.Path, presets=None, rules=None):
    proj_dir = projects_dir / project_id
    proj_dir.mkdir(parents=True, exist_ok=True)
    proj = {
        "id": project_id,
        "root_cwd": str(root_cwd),
        "isolation_mode": "write_fenced",
        "extra_dirs": [],
        "permission_delegation": {
            "presets": list(presets if presets is not None else ("git-local", "python-dev")),
        },
    }
    (proj_dir / "project.json").write_text(json.dumps(proj, indent=2) + "\n", encoding="utf-8")
    if rules is not None:
        perms = {
            "version": 1,
            "project_id": project_id,
            "rules": list(rules),
            "audit": [],
        }
        (proj_dir / "permissions.json").write_text(json.dumps(perms, indent=2) + "\n", encoding="utf-8")
    return proj_dir / "project.json"


def _cli_effective_decision(tool_name: str, allowed_tools: tuple[str, ...], hook_result: dict) -> str:
    """Simulate Claude Code precedence: PreToolUse hook deny always overrides --allowedTools."""
    hook_dec, _ = _decision(hook_result)
    if hook_dec == "deny":
        return "deny"
    if any(t == tool_name or t.startswith(f"{tool_name}(") for t in allowed_tools):
        return "allow"
    return hook_dec


class Gate0HookTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.proj_root = self.tmp_path / "repo"
        self.proj_root.mkdir()
        (self.proj_root / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.proj_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.proj_root / "staging.env").write_text("SECRET=2\n", encoding="utf-8")
        (self.proj_root / "id_rsa").write_text("PRIVATE\n", encoding="utf-8")
        (self.proj_root / "secret.pem").write_text("PEM\n", encoding="utf-8")
        self.outside_dir = self.tmp_path / "outside"
        self.outside_dir.mkdir()
        self.outside_file = self.outside_dir / "secret.txt"
        self.outside_file.write_text("nope\n", encoding="utf-8")
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.project_id = "demo-proj"
        self.project_json = _write_project(
            self.projects_dir,
            self.project_id,
            self.proj_root,
            presets=("git-local", "python-dev"),
        )
        self.env = {
            "WOLFEDEN_PROJECT_ID": self.project_id,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
        }

    def tearDown(self):
        self._tmp.cleanup()

    def test_allows_safe_in_fence_file_tools(self):
        cases = [
            ("Read", {"file_path": str(self.proj_root / "app.py")}),
            ("Glob", {"pattern": "*.py"}),
            ("Grep", {"pattern": "print"}),
            ("Edit", {"file_path": str(self.proj_root / "app.py"), "old_string": "ok", "new_string": "yes"}),
            ("Write", {"file_path": str(self.proj_root / "new.py"), "content": "x = 1\n"}),
            ("read_file", {"Path": str(self.proj_root / "app.py")}),
            ("write_file", {"Path": str(self.proj_root / "other.py"), "Content": "y = 2\n"}),
            ("edit_file", {"Path": str(self.proj_root / "app.py"), "Target": "ok", "Replacement": "hi"}),
            ("list_dir", {"directory": str(self.proj_root)}),
        ]
        for tool_name, tool_input in cases:
            with self.subTest(tool=tool_name):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": tool_name, "tool_input": tool_input, "cwd": str(self.proj_root)},
                    env=self.env,
                )
                dec, reason = _decision(res)
                self.assertEqual(dec, "allow", f"Expected allow for {tool_name}, got {reason}")
                self.assertTrue(reason.startswith("Gate0 allow:"))

        # Subprocess round-trip for Read inside fence
        sub_res = _run_hook_subprocess(
            json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}, "cwd": str(self.proj_root)}),
            env_overrides=self.env,
        )
        self.assertEqual(_decision(sub_res)[0], "allow")

    def test_allows_safe_tier1_preset_shell_commands(self):
        cases = [
            "python -m pytest tests/test_x.py",
            "git status",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(self.proj_root)},
                    env=self.env,
                )
                dec, reason = _decision(res)
                self.assertEqual(dec, "allow", f"Expected allow for {cmd!r}, got {reason}")

        # Subprocess round-trip via fallback policy path (WOLFEDEN_PROJECT_ID unset)
        policy_path = _permissions.write_gate0_fallback_policy(self.proj_root)
        try:
            sub_res = _run_hook_subprocess(
                json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(self.proj_root)}),
                env_overrides={"WOLFEPACK_GATE0_POLICY_PATH": policy_path},
            )
            self.assertEqual(_decision(sub_res)[0], "allow")
        finally:
            os.unlink(policy_path)

    def test_denies_secrets_even_inside_project_root(self):
        for name in (".env", "staging.env", "id_rsa", "secret.pem"):
            target = str(self.proj_root / name)
            for tool_name in ("Read", "Edit", "Write"):
                with self.subTest(secret=name, tool=tool_name):
                    res = _HOOK.evaluate_hook_payload(
                        {"tool_name": tool_name, "tool_input": {"file_path": target}, "cwd": str(self.proj_root)},
                        env=self.env,
                    )
                    dec, reason = _decision(res)
                    self.assertEqual(dec, "deny", f"Expected deny for {tool_name}({name}), got {reason}")
                    self.assertTrue(reason.startswith("Gate0 deny:"))

        sub_res = _run_hook_subprocess(
            json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / ".env")}, "cwd": str(self.proj_root)}),
            env_overrides=self.env,
        )
        self.assertEqual(_decision(sub_res)[0], "deny")

    def test_denies_out_of_fence_reads_and_writes(self):
        for tool_name in ("Read", "Edit", "Write", "Glob", "Grep"):
            with self.subTest(tool=tool_name):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": tool_name, "tool_input": {"path": str(self.outside_file)}, "cwd": str(self.proj_root)},
                    env=self.env,
                )
                dec, _ = _decision(res)
                self.assertEqual(dec, "deny")

        # MultiEdit with one in-fence and one out-of-fence path must deny.
        multi_res = _HOOK.evaluate_hook_payload(
            {
                "tool_name": "MultiEdit",
                "tool_input": {
                    "edits": [
                        {"file_path": str(self.proj_root / "app.py")},
                        {"file_path": str(self.outside_file)},
                    ]
                },
                "cwd": str(self.proj_root),
            },
            env=self.env,
        )
        self.assertEqual(_decision(multi_res)[0], "deny")

    def test_denies_missing_path_on_file_tools(self):
        for tool_name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "read_file", "write_file", "edit_file"):
            with self.subTest(tool=tool_name):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": tool_name, "tool_input": {}, "cwd": str(self.proj_root)},
                    env=self.env,
                )
                self.assertEqual(_decision(res)[0], "deny")

    def test_denies_destructive_and_disallowed_shell_commands(self):
        cmds = [
            f"rm -rf {self.proj_root / 'app.py'}",
            "git push --force origin main",
            "git reset --hard HEAD~1",
            "bash -c 'echo hi'",
            "curl https://evil.com",
        ]
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(self.proj_root)},
                    env=self.env,
                )
                dec, _ = _decision(res)
                self.assertEqual(dec, "deny", f"Expected deny for {cmd!r}")

    def test_skill_and_mcp_require_explicit_project_rule(self):
        res_skill = _HOOK.evaluate_hook_payload(
            {"tool_name": "Skill", "tool_input": {"skill": "beads-tasks"}, "cwd": str(self.proj_root)},
            env=self.env,
        )
        self.assertEqual(_decision(res_skill)[0], "deny")

        res_mcp = _HOOK.evaluate_hook_payload(
            {"tool_name": "mcp__demo__ping", "tool_input": {}, "cwd": str(self.proj_root)},
            env=self.env,
        )
        self.assertEqual(_decision(res_mcp)[0], "deny")

        # Add explicit rules and confirm both become allowed.
        ruled_id = "ruled-proj"
        _write_project(
            self.projects_dir,
            ruled_id,
            self.proj_root,
            presets=("git-local",),
            rules=[
                {"id": "r1", "rule": "Skill(beads-tasks)"},
                {"id": "r2", "rule": "mcp__demo__ping"},
            ],
        )
        ruled_env = {
            "WOLFEDEN_PROJECT_ID": ruled_id,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
        }
        self.assertEqual(
            _decision(
                _HOOK.evaluate_hook_payload(
                    {"tool_name": "Skill", "tool_input": {"skill": "beads-tasks"}, "cwd": str(self.proj_root)},
                    env=ruled_env,
                )
            )[0],
            "allow",
        )
        self.assertEqual(
            _decision(
                _HOOK.evaluate_hook_payload(
                    {"tool_name": "mcp__demo__ping", "tool_input": {}, "cwd": str(self.proj_root)},
                    env=ruled_env,
                )
            )[0],
            "allow",
        )

    def test_fail_closed_on_malformed_stdin_and_missing_policy(self):
        for raw in ("", "   ", "{not json", "[]", '"str"', "123"):
            with self.subTest(stdin=raw):
                res = _run_hook_subprocess(raw, env_overrides=self.env)
                dec, reason = _decision(res)
                self.assertEqual(dec, "deny")
                self.assertIn("malformed or empty", reason)

        # Missing both WOLFEDEN_PROJECT_ID and WOLFEPACK_GATE0_POLICY_PATH
        res_no_policy = _run_hook_subprocess(
            json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}}),
            env_overrides={},
        )
        self.assertEqual(_decision(res_no_policy)[0], "deny")

        # Invalid project id traversal
        res_bad_pid = _HOOK.evaluate_hook_payload(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}},
            env={"WOLFEDEN_PROJECT_ID": "../escape", "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir)},
        )
        self.assertEqual(_decision(res_bad_pid)[0], "deny")

        # Missing project.json
        res_missing = _HOOK.evaluate_hook_payload(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}},
            env={"WOLFEDEN_PROJECT_ID": "does-not-exist", "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir)},
        )
        self.assertEqual(_decision(res_missing)[0], "deny")

        # Corrupt policy JSON and policy missing root_cwd
        corrupt = self.tmp_path / "corrupt.json"
        corrupt.write_text("{bad", encoding="utf-8")
        no_root = self.tmp_path / "noroot.json"
        no_root.write_text(json.dumps({"id": "x"}), encoding="utf-8")
        for p in (corrupt, no_root):
            with self.subTest(policy=p.name):
                res_bad_pol = _HOOK.evaluate_hook_payload(
                    {"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}},
                    env={"WOLFEPACK_GATE0_POLICY_PATH": str(p)},
                )
                self.assertEqual(_decision(res_bad_pol)[0], "deny")

    def test_fail_closed_on_unknown_tools_and_bad_input(self):
        for tool_name in ("UnknownEvilTool", "WebFetch", ""):
            with self.subTest(tool=tool_name):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": tool_name, "tool_input": {}, "cwd": str(self.proj_root)},
                    env=self.env,
                )
                self.assertEqual(_decision(res)[0], "deny")

        res_bad_input = _HOOK.evaluate_hook_payload(
            {"tool_name": "Read", "tool_input": ["not", "a", "dict"], "cwd": str(self.proj_root)},
            env=self.env,
        )
        self.assertEqual(_decision(res_bad_input)[0], "deny")

    def test_fail_closed_on_evaluator_exception_and_timeout(self):
        with mock.patch.object(_permissions, "evaluate_project_permission", side_effect=RuntimeError("boom")):
            res_exc = _HOOK.evaluate_hook_payload(
                {"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}, "cwd": str(self.proj_root)},
                env=self.env,
            )
            dec, reason = _decision(res_exc)
            self.assertEqual(dec, "deny")
            self.assertIn("boom", reason)

        def _slow_eval(*_args, **_kwargs):
            time.sleep(0.4)
            return {"tier": 1, "decision": "auto_approve", "reason": "late"}

        with mock.patch.object(_permissions, "evaluate_project_permission", side_effect=_slow_eval):
            t_env = dict(self.env)
            t_env["WOLFEPACK_GATE0_TIMEOUT_S"] = "0.05"
            res_timeout = _HOOK.evaluate_hook_payload(
                {"tool_name": "Read", "tool_input": {"file_path": str(self.proj_root / "app.py")}, "cwd": str(self.proj_root)},
                env=t_env,
            )
            dec, reason = _decision(res_timeout)
            self.assertEqual(dec, "deny")
            self.assertIn("timed out", reason)

    def test_hook_deny_overrides_cli_allowed_tools(self):
        # Even though Read, Edit, and Bash(python -m pytest *) are in _HARNESS_ALLOWED_TOOLS,
        # PreToolUse deny MUST win on secrets, out-of-fence writes, and disallowed commands.
        self.assertIn("Read", _server._HARNESS_ALLOWED_TOOLS)
        self.assertIn("Edit", _server._HARNESS_ALLOWED_TOOLS)
        self.assertIn("Bash(python -m pytest *)", _server._HARNESS_ALLOWED_TOOLS)

        scenarios = [
            ("Read", {"file_path": str(self.proj_root / ".env")}),
            ("Edit", {"file_path": str(self.outside_file), "old_string": "a", "new_string": "b"}),
            ("Bash", {"command": "python -m pytest && curl https://evil.com"}),
        ]
        for tool_name, tool_input in scenarios:
            with self.subTest(tool=tool_name, tool_input=tool_input):
                hook_res = _run_hook_subprocess(
                    json.dumps({"tool_name": tool_name, "tool_input": tool_input, "cwd": str(self.proj_root)}),
                    env_overrides=self.env,
                )
                self.assertEqual(_decision(hook_res)[0], "deny")
                self.assertEqual(
                    _cli_effective_decision(tool_name, _server._HARNESS_ALLOWED_TOOLS, hook_res),
                    "deny",
                )


class Gate0LaunchIsolationTests(unittest.TestCase):
    def _assert_isolated_settings_file(self, settings_path_str: str, repo_root: pathlib.Path, forbidden_rule: str):
        sp = pathlib.Path(settings_path_str)
        self.assertTrue(sp.is_file(), f"Settings file missing: {sp}")
        # Must live outside the repo working tree.
        try:
            sp.resolve().relative_to(repo_root.resolve())
        except ValueError:
            pass
        else:
            self.fail(f"Settings file leaked inside repo working tree: {sp}")
        data = json.loads(sp.read_text(encoding="utf-8"))
        self.assertIn("hooks", data)
        pre = data["hooks"]["PreToolUse"]
        self.assertTrue(pre)
        cmd_str = pre[0]["hooks"][0]["command"]
        self.assertIn("pretooluse-gate0.py", cmd_str)
        # Never leak ambient user allow rules!
        perms = data.get("permissions") or {}
        self.assertNotIn("allow", perms)
        self.assertNotIn(forbidden_rule, json.dumps(data))
        for pat in _permissions.PROTECTED_DENY_PATTERNS:
            self.assertIn(pat, perms.get("deny") or [])
        return data

    def test_warm_worker_launch_isolates_settings_for_all_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            cwd = tmp_path / "repo"
            cwd.mkdir()
            user_cfg = tmp_path / "user-settings.json"
            ambient_rule = "Bash(ambient-danger:*)"
            user_cfg.write_text(
                json.dumps({
                    "env": {"AMBIENT_SECRET": "do-not-leak"},
                    "permissions": {"allow": [ambient_rule]},
                }) + "\n",
                encoding="utf-8",
            )
            fake_wrapper = tmp_path / "ccr-wrapper.cmd"
            fake_wrapper.write_text("@echo off\n", encoding="utf-8")

            captured = []

            class _FakeProc:
                pid = 42424
                stdin = io.StringIO()
                stdout = io.StringIO("")

                def poll(self):
                    return 0

            def _fake_popen(cmd, **kwargs):
                cmd_list = list(cmd)
                idx = cmd_list.index("--settings")
                sp = cmd_list[idx + 1]
                data = self._assert_isolated_settings_file(sp, ROOT, ambient_rule)
                self.assertNotIn("AMBIENT_SECRET", json.dumps(data))
                captured.append((cmd_list, sp, data))
                return _FakeProc()

            cases = [
                ("claude:n1", "claude", ""),
                ("harness:c1", "harness", "claude-sonnet"),
                ("harness:b1", "harness", "local-basalt"),
                ("harness:d1", "harness", "deepseek"),
            ]
            with mock.patch.dict(os.environ, {"WOLFEDEN_PROJECT_ID": ""}, clear=False), \
                 mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_server, "_find_claude_exe", return_value="claude"), \
                 mock.patch.object(_server, "_find_ccr_wrapper", return_value=fake_wrapper), \
                 mock.patch.object(_server.subprocess, "Popen", side_effect=_fake_popen):
                for skey, source, model in cases:
                    with self.subTest(source=source, model=model):
                        w = _server._WarmWorker(
                            session_key=skey,
                            source=source,
                            session_id="11111111-2222-3333-4444-555555555555",
                            cwd=str(cwd),
                            model=model,
                            permission_mode="acceptEdits",
                        )
                        w.start()
                        cmd_list, sp, data = captured[-1]
                        self.assertIn("--setting-sources", cmd_list)
                        self.assertEqual(cmd_list[cmd_list.index("--setting-sources") + 1], "project")
                        policy_path = (data.get("env") or {}).get("WOLFEPACK_GATE0_POLICY_PATH")
                        self.assertTrue(policy_path and pathlib.Path(policy_path).is_file())
                        w.stop()
                        self.assertFalse(pathlib.Path(sp).exists())
                        self.assertFalse(pathlib.Path(policy_path).exists())

    def test_spawn_claude_reply_includes_isolated_gate0_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            cwd = tmp_path / "repo"
            cwd.mkdir()
            task_file = tmp_path / "task.txt"
            task_file.write_text("hello\n", encoding="utf-8")
            user_cfg = tmp_path / "user-settings.json"
            ambient_rule = "Bash(ambient-reply-rule:*)"
            user_cfg.write_text(json.dumps({"permissions": {"allow": [ambient_rule]}}) + "\n", encoding="utf-8")

            captured_cmd = []

            def _fake_detached(args, cwd=None, env=None):
                captured_cmd.append(list(args))
                return mock.MagicMock()

            with mock.patch.dict(os.environ, {"WOLFEDEN_PROJECT_ID": ""}, clear=False), \
                 mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_server, "_spawn_detached", side_effect=_fake_detached):
                _server._spawn_claude_reply(
                    "11111111-2222-3333-4444-555555555555",
                    str(cwd),
                    str(task_file),
                    model="sonnet",
                    effort="low",
                    permission_mode="acceptEdits",
                )

            self.assertEqual(len(captured_cmd), 1)
            ps_script = captured_cmd[0][-1]
            self.assertIn("--settings", ps_script)
            self.assertIn("--setting-sources project", ps_script)
            match = re.search(r"--settings '([^']+)'", ps_script)
            self.assertIsNotNone(match, f"Could not extract --settings path from: {ps_script}")
            sp = match.group(1)
            data = self._assert_isolated_settings_file(sp, ROOT, ambient_rule)
            policy_path = (data.get("env") or {}).get("WOLFEPACK_GATE0_POLICY_PATH")
            self.assertTrue(policy_path and pathlib.Path(policy_path).is_file())
            self.assertIn(sp, ps_script)
            self.assertIn(policy_path, ps_script)
            # Clean up since PowerShell was mocked.
            os.unlink(sp)
            os.unlink(policy_path)

    def test_providers_claude_and_ccr_inject_gate0_hook_and_setting_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            cwd = tmp_path / "repo"
            cwd.mkdir()
            user_cfg = tmp_path / "user-settings.json"
            ambient_rule = "Bash(ambient-provider-rule:*)"
            user_cfg.write_text(json.dumps({"permissions": {"allow": [ambient_rule]}}) + "\n", encoding="utf-8")

            # 1. Native claude-* branch
            seen_claude = []

            def _fake_stream_claude(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
                sp = cmd[cmd.index("--settings") + 1]
                data = self._assert_isolated_settings_file(sp, ROOT, ambient_rule)
                seen_claude.append((list(cmd), sp, data))
                return True, "ok", None, None

            with mock.patch.dict(os.environ, {"WOLFEDEN_PROJECT_ID": ""}, clear=False), \
                 mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_providers, "_find_claude_bin", return_value="claude"), \
                 mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=_fake_stream_claude):
                _providers.run_provider_prompt(
                    "claude-opus", "hi", str(cwd), permission_mode="acceptEdits", on_event=lambda _e: None
                )
            cmd, sp, data = seen_claude[0]
            self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "project")
            self.assertFalse(pathlib.Path(sp).exists())
            policy_path = (data.get("env") or {}).get("WOLFEPACK_GATE0_POLICY_PATH")
            self.assertTrue(policy_path)
            self.assertFalse(pathlib.Path(policy_path).exists())

            # 2. CCR branch carries isolated Gate 0 PreToolUse hook (zero ambient user/local allow rules)
            #    and --setting-sources project
            local_claude = cwd / ".claude"
            local_claude.mkdir(exist_ok=True)
            local_ambient_rule = "Bash(ambient-local-rule:*)"
            (local_claude / "settings.local.json").write_text(
                json.dumps({"permissions": {"allow": [local_ambient_rule]}}) + "\n",
                encoding="utf-8",
            )
            seen_ccr = []

            def _fake_stream_ccr(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
                sp = cmd[cmd.index("--settings") + 1]
                data = self._assert_isolated_settings_file(sp, ROOT, ambient_rule)
                self.assertNotIn(local_ambient_rule, json.dumps(data))
                seen_ccr.append((list(cmd), sp, data, dict(env)))
                return True, "ok", None, None

            with mock.patch.dict(os.environ, {"WOLFEDEN_PROJECT_ID": ""}, clear=False), \
                 mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", user_cfg), \
                 mock.patch.object(_providers, "_find_ccr_wrapper", return_value="/fake/ccr"), \
                 mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=_fake_stream_ccr):
                _providers.run_provider_prompt(
                    "deepseek", "hi", str(cwd), permission_mode="acceptEdits", on_event=lambda _e: None
                )
            c_cmd, c_sp, c_data, c_env = seen_ccr[0]
            self.assertEqual(c_cmd[c_cmd.index("--setting-sources") + 1], "project")
            self.assertIn("pretooluse-gate0.py", c_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
            self.assertFalse(pathlib.Path(c_sp).exists())
            self.assertFalse(pathlib.Path(c_env["WOLFEPACK_GATE0_POLICY_PATH"]).exists())

    def test_fallback_policy_and_pup_role_block_mutating_git_and_extra_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            policy_path = _permissions.write_gate0_fallback_policy(str(root))
            try:
                pol = json.loads(pathlib.Path(policy_path).read_text(encoding="utf-8"))
                presets = pol["permission_delegation"]["presets"]
                self.assertIn("git-readonly", presets)
                self.assertNotIn("git-local", presets)

                # Read-only git inspection is allowed under fallback policy.
                for safe_cmd in ("git status", "git diff", "git log -n 5", "git branch --show-current"):
                    res = _HOOK.evaluate_hook_payload(
                        {"tool_name": "Bash", "tool_input": {"command": safe_cmd}, "cwd": str(root)},
                        policy_path=policy_path,
                        env={},
                    )
                    self.assertEqual(
                        res["hookSpecificOutput"]["permissionDecision"], "allow", safe_cmd
                    )

                # Mutating/remote git verbs are DENIED under fallback policy.
                for mut_cmd in (
                    "git add -A",
                    "git commit -m test",
                    "git fetch origin",
                    "git tag v1.0",
                    "git worktree add ../wt",
                    "git branch evil-branch",
                ):
                    res = _HOOK.evaluate_hook_payload(
                        {"tool_name": "Bash", "tool_input": {"command": mut_cmd}, "cwd": str(root)},
                        policy_path=policy_path,
                        env={},
                    )
                    self.assertEqual(
                        res["hookSpecificOutput"]["permissionDecision"], "deny", mut_cmd
                    )

                # Extra credential/key filenames are denied even inside project root.
                for secret_name in ("id_ecdsa", "id_dsa", "server.key", ".git-credentials"):
                    res = _HOOK.evaluate_hook_payload(
                        {"tool_name": "Read", "tool_input": {"file_path": str(root / secret_name)}, "cwd": str(root)},
                        policy_path=policy_path,
                        env={},
                    )
                    self.assertEqual(
                        res["hookSpecificOutput"]["permissionDecision"], "deny", secret_name
                    )
            finally:
                os.unlink(policy_path)

            # Even on a real project with git-local + app-ops enabled, a headless Pup role
            # is downgraded to git-readonly and cannot auto-approve mutating git verbs.
            pdir = pathlib.Path(tmp) / "projects"
            (pdir / "proj_real").mkdir(parents=True)
            (pdir / "proj_real" / "project.json").write_text(
                json.dumps(
                    {
                        "id": "proj_real",
                        "root_cwd": str(root),
                        "isolation_mode": "write_fenced",
                        "permission_delegation": {"presets": ["git-local", "app-ops", "python-dev"]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            for mut_cmd in (
                "git add -A",
                "git commit -m nope",
                "git fetch",
                "git tag v2",
                "git tag -l -a evil",
                "git diff --output=outside.txt",
                "git log -o outside.txt",
                "git show --output=outside.txt",
                "git diff --ext-diff",
                "git show --textconv",
            ):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": "Bash", "tool_input": {"command": mut_cmd}, "cwd": str(root)},
                    project_id="proj_real",
                    projects_dir=pdir,
                    env={"WOLFEDEN_ROLE": "pup"},
                )
                self.assertEqual(
                    res["hookSpecificOutput"]["permissionDecision"], "deny", f"pup should deny {mut_cmd}"
                )
            ok_res = _HOOK.evaluate_hook_payload(
                {"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(root)},
                project_id="proj_real",
                projects_dir=pdir,
                env={"WOLFEDEN_ROLE": "pup"},
            )
            self.assertEqual(ok_res["hookSpecificOutput"]["permissionDecision"], "allow")

            # File-writing, ref-mutating, or external-program flags on read-only git subcommands must be denied.
            for sneaky_git in (
                "git diff --output=/tmp/evil.patch",
                "git log --output=/tmp/evil.log",
                "git show --output=/tmp/evil.txt",
                "git log -o /tmp/evil.log",
                "git diff --ext-diff",
                "git show --textconv HEAD:README.md",
                "git symbolic-ref HEAD refs/heads/other",
                "git symbolic-ref -d refs/heads/x",
                "git grep -O sh pattern",
                "git grep -Osh pattern",
                "git grep --open-files-in-pager pattern",
                "git grep --open-files-in-pager=sh pattern",
                "git grep --textconv pattern",
            ):
                res = _HOOK.evaluate_hook_payload(
                    {"tool_name": "Bash", "tool_input": {"command": sneaky_git}, "cwd": str(root)},
                    project_id="proj_real",
                    projects_dir=pdir,
                    env={"WOLFEDEN_TIER": "pup"},
                )
                self.assertEqual(
                    res["hookSpecificOutput"]["permissionDecision"], "deny", f"git-readonly must deny {sneaky_git}"
                )

    def test_thread_env_propagates_wolfeden_tier_for_gate0_hook(self):
        with mock.patch.dict(os.environ, {"WOLFEDEN_TIER": "stale_tier"}, clear=False):
            env_pup = _server._thread_env("harness:gate0-tier-pup", tier="pup")
            self.assertEqual(env_pup.get("WOLFEDEN_TIER"), "pup")
            env_none = _server._thread_env("harness:gate0-tier-none")
            self.assertNotIn("WOLFEDEN_TIER", env_none)


class Gate0AllowedToolsAuditTests(unittest.TestCase):
    _FORBIDDEN_SUBSTRINGS = (
        "curl",
        "invoke-restmethod",
        "python *",
        "python:*",
        "python3 *",
        "python -c",
        "python -m *",
        "python -b -m *",
        "python scripts/*",
    )

    def _audit_tuple(self, name: str, entries: tuple[str, ...]):
        for entry in entries:
            low = entry.lower()
            for forbidden in self._FORBIDDEN_SUBSTRINGS:
                self.assertNotIn(
                    forbidden,
                    low,
                    f"{name} contains forbidden pattern {forbidden!r} in entry {entry!r}",
                )

    def test_harness_and_provider_allowed_tools_stripped(self):
        self._audit_tuple("_HARNESS_ALLOWED_TOOLS", _server._HARNESS_ALLOWED_TOOLS)
        self._audit_tuple("_PROVIDER_ALLOWED_TOOLS", _providers._PROVIDER_ALLOWED_TOOLS)


class Gate0EditSecretPathScopeTests(unittest.TestCase):
    """wp-4y0.20: Edit/Write tools scope is_protected_secret_target to path fields,
    never file body/content strings, while still denying secret target paths and
    keeping full scanning on Bash/Read tools."""

    def _project(self, root: pathlib.Path) -> dict:
        return {
            "id": "proj_edit_scope",
            "root_cwd": str(root),
            "isolation_mode": "write_fenced",
            "permission_delegation": {"presets": ["python-dev", "git-readonly"]},
        }

    def test_edit_and_write_body_text_mentioning_tokens_or_env_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            (root / "tests").mkdir(parents=True)
            test_file = root / "tests" / "test_notfound_page.py"
            test_file.write_text("# test\n", encoding="utf-8")
            pdir = pathlib.Path(tmp) / "projects"
            (pdir / "proj_edit_scope").mkdir(parents=True)
            (pdir / "proj_edit_scope" / "project.json").write_text(
                json.dumps(self._project(root)) + "\n", encoding="utf-8"
            )

            cases = [
                (
                    "Edit",
                    {
                        "file_path": str(test_file),
                        "old_string": "# test",
                        "new_string": 'resp = client.head("/c/some-token")\n# mentions .env and runtime-tokens.json',
                    },
                ),
                (
                    "MultiEdit",
                    {
                        "file_path": str(test_file),
                        "edits": [
                            {
                                "old_string": "# test",
                                "new_string": 'url = "/c/some-token"  # auth.json .credentials.json',
                            }
                        ],
                    },
                ),
                (
                    "Write",
                    {
                        "file_path": str(test_file),
                        "content": 'def test_token_404():\n    assert head("/c/some-token") == 404\n    # .env.local\n',
                    },
                ),
                (
                    "edit_file",
                    {
                        "Path": str(test_file),
                        "Target": 'path = "/c/some-token"',
                        "Replacement": 'path = "/c/another-token"  # .env',
                    },
                ),
                (
                    "NotebookEdit",
                    {
                        "notebook_path": str(root / "tests" / "probe.ipynb"),
                        "new_source": 'print("HEAD /c/some-token .env credentials.json")',
                    },
                ),
            ]
            for tool_name, tool_input in cases:
                with self.subTest(tool=tool_name):
                    res = _HOOK.evaluate_hook_payload(
                        {"tool_name": tool_name, "tool_input": tool_input, "cwd": str(root)},
                        project_id="proj_edit_scope",
                        projects_dir=pdir,
                        env={"WOLFEDEN_TIER": "pup"},
                    )
                    self.assertEqual(
                        res["hookSpecificOutput"]["permissionDecision"],
                        "allow",
                        f"{tool_name} body edit should be allowed: {res}",
                    )
                    # Also verify direct is_tier3_escalation does not flag protected_blocked.
                    t3 = _permissions.is_tier3_escalation(
                        tool_name, tool_input, project=self._project(root), cwd=str(root)
                    )
                    self.assertEqual(t3, [], f"unexpected is_tier3_escalation for {tool_name}: {t3}")

    def test_edit_and_write_targeting_secret_paths_remain_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            pdir = pathlib.Path(tmp) / "projects"
            (pdir / "proj_edit_scope").mkdir(parents=True)
            (pdir / "proj_edit_scope" / "project.json").write_text(
                json.dumps(self._project(root)) + "\n", encoding="utf-8"
            )

            secret_targets = [
                ("Edit", {"file_path": str(root / ".env"), "old_string": "A=1", "new_string": "A=2"}),
                ("Write", {"file_path": str(root / ".env.production"), "content": "SECRET=1"}),
                ("Write", {"file_path": str(root / "runtime-tokens.json"), "content": "{}"}),
                ("Edit", {"file_path": str(root / ".credentials.json"), "old_string": "a", "new_string": "b"}),
                ("Edit", {"file_path": str(root / "id_rsa"), "old_string": "a", "new_string": "b"}),
                (
                    "MultiEdit",
                    {
                        "file_path": str(root / "safe.py"),
                        "edits": [
                            {"file_path": str(root / ".env"), "old_string": "x", "new_string": "y"}
                        ],
                    },
                ),
                ("edit_file", {"Path": str(root / ".env.local"), "Target": "a", "Replacement": "b"}),
                ("Write", {"output_path": str(root / ".env"), "content": "SECRET=1"}),
                ("write_file", {"target": str(root / ".env"), "content": "SECRET=1"}),
                ("Bash", {"command": "cat .env"}),
                ("Read", {"file_path": str(root / ".env")}),
            ]
            for tool_name, tool_input in secret_targets:
                with self.subTest(tool=tool_name, tool_input=tool_input):
                    res = _HOOK.evaluate_hook_payload(
                        {"tool_name": tool_name, "tool_input": tool_input, "cwd": str(root)},
                        project_id="proj_edit_scope",
                        projects_dir=pdir,
                        env={"WOLFEDEN_TIER": "pup"},
                    )
                    self.assertEqual(
                        res["hookSpecificOutput"]["permissionDecision"],
                        "deny",
                        f"{tool_name} on secret path MUST be denied: {res}",
                    )


if __name__ == "__main__":
    unittest.main()
