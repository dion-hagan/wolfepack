"""Hermetic tests for the canonical ``/alias`` skill and ``scripts/shell-alias.py``.

Every filesystem operation runs inside ``tempfile.TemporaryDirectory()``. Real
user shell profiles (``$PROFILE``, ``~/.zshrc``, ``~/.bashrc``,
``~/.config/fish``) are never read or modified.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "alias"
SKILL_MD = SKILL_DIR / "SKILL.md"
HELPER_PATH = REPO_ROOT / "scripts" / "shell-alias.py"
SYNC_SKILLS_PATH = REPO_ROOT / "scripts" / "sync-skills.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


alias_mod = _load_module("shell_alias_mod", HELPER_PATH)
sync_mod = _load_module("alias_sync_skills_mod", SYNC_SKILLS_PATH)


def _run_helper(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HELPER_PATH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        stdin=subprocess.DEVNULL,
    )


class TestAliasSkillContract(unittest.TestCase):
    def test_skill_md_exists_and_encoding_clean(self) -> None:
        self.assertTrue(SKILL_MD.is_file(), "skills/alias/SKILL.md must exist")
        raw = SKILL_MD.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "SKILL.md must use LF line endings only")
        text = raw.decode("utf-8")
        fm = sync_mod._parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "alias")
        self.assertTrue(fm.get("description", "").strip())

    def test_skill_md_passes_sync_validator(self) -> None:
        errors = sync_mod.validate_skill_dir(SKILL_DIR)
        self.assertEqual(errors, [], f"sync-skills validation failed: {errors}")

    def test_skill_md_content_and_portability(self) -> None:
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("<wolfepack-path>", text)
        self.assertIn("den-sandbox", text)
        self.assertIn("first-run-sandbox.py", text)
        self.assertIn("# >>> wolfepack-aliases >>>", text)
        self.assertIn("# <<< wolfepack-aliases <<<", text)
        # No hardcoded personal paths or local checkout paths
        self.assertIsNone(re.search(r"c:[/\\]users[/\\]dion", text, re.IGNORECASE))
        self.assertIsNone(re.search(r"c:[/\\]code[/\\]wolfepack", text, re.IGNORECASE))
        self.assertNotIn("/Users/dion", text)
        self.assertNotIn("/home/dion", text)

    def test_helper_encoding_clean(self) -> None:
        raw = HELPER_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)


class TestShellAliasDetect(unittest.TestCase):
    def test_detect_windows_dual_powershell_and_git_bash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ps5 = home / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"
            ps7 = home / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
            ps5.parent.mkdir(parents=True)
            ps7.parent.mkdir(parents=True)
            ps5.write_bytes(b"# ps5\n")
            ps7.write_bytes(b"# ps7\n")

            info = alias_mod.detect_environment(
                platform_name="win32",
                env={"USERPROFILE": str(home)},
                home=home,
            )
            self.assertEqual(info["os"], "windows")
            self.assertEqual(info["active_shell"], "powershell")
            self.assertTrue(info["both_powershell_exist"])
            shells = {p["shell"]: p for p in info["profiles"]}
            self.assertTrue(shells["powershell"]["exists"])
            self.assertTrue(shells["pwsh"]["exists"])
            self.assertFalse(shells["bash"]["exists"])
            self.assertTrue(any("both" in n.lower() for n in info["notes"]))

    def test_detect_windows_pwsh7_active_shell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            info = alias_mod.detect_environment(
                platform_name="win32",
                env={
                    "USERPROFILE": str(home),
                    "POWERSHELL_DISTRIBUTION_CHANNEL": "PSCore",
                },
                home=home,
            )
            self.assertEqual(info["active_shell"], "pwsh")

    def test_detect_macos_defaults_to_zsh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            info = alias_mod.detect_environment(
                platform_name="darwin",
                env={"HOME": str(home), "SHELL": "/bin/zsh"},
                home=home,
            )
            self.assertEqual(info["os"], "macos")
            self.assertEqual(info["active_shell"], "zsh")
            shells = {p["shell"]: p for p in info["profiles"]}
            self.assertEqual(Path(shells["zsh"]["path"]), home / ".zshrc")
            self.assertEqual(Path(shells["bash"]["path"]), home / ".bash_profile")
            self.assertEqual(Path(shells["fish"]["path"]), home / ".config" / "fish" / "functions")

    def test_detect_linux_defaults_to_bash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            info = alias_mod.detect_environment(
                platform_name="linux",
                env={"HOME": str(home), "SHELL": "/bin/bash"},
                home=home,
            )
            self.assertEqual(info["os"], "linux")
            self.assertEqual(info["active_shell"], "bash")
            shells = {p["shell"]: p for p in info["profiles"]}
            self.assertEqual(Path(shells["bash"]["path"]), home / ".bashrc")
            self.assertEqual(Path(shells["zsh"]["path"]), home / ".zshrc")
            self.assertEqual(Path(shells["fish"]["path"]), home / ".config" / "fish" / "functions")


class TestShellAliasInspectAndCheck(unittest.TestCase):
    def test_inspect_python_node_bash_ps1_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            py_script = root / "tool.py"
            py_script.write_text(
                "import argparse, os\n"
                "os.getenv('MY_TOKEN')\n"
                "p = argparse.ArgumentParser(description='Sample tool')\n"
                "p.add_argument('--port', default=4199)\n"
                "p.parse_args()\n",
                encoding="utf-8",
            )
            res_py = alias_mod.inspect_target(str(py_script))
            self.assertTrue(res_py["exists"])
            self.assertIn(res_py["interpreter"], ("python", "python3"))
            self.assertIn("MY_TOKEN", res_py["env_hints"])
            self.assertIn(4199, res_py["port_hints"])
            self.assertTrue(res_py["help_checked"])
            self.assertIn("--port", res_py["help_snippet"])

            js_script = root / "app.js"
            js_script.write_text("console.log(process.env.API_URL)\n", encoding="utf-8")
            res_js = alias_mod.inspect_target(str(js_script), no_exec=True)
            self.assertEqual(res_js["interpreter"], "node")
            self.assertIn("API_URL", res_js["env_hints"])
            self.assertFalse(res_js["help_checked"])

            sh_script = root / "run.sh"
            sh_script.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            res_sh = alias_mod.inspect_target(str(sh_script), no_exec=True)
            self.assertEqual(res_sh["interpreter"], "bash")

            ps_script = root / "run.ps1"
            ps_script.write_text("Write-Host $env:APP_MODE\n", encoding="utf-8")
            res_ps = alias_mod.inspect_target(str(ps_script), no_exec=True)
            self.assertIn(res_ps["interpreter"], ("powershell", "pwsh"))
            self.assertIn("APP_MODE", res_ps["env_hints"])

            missing = alias_mod.inspect_target(str(root / "does-not-exist.py"))
            self.assertFalse(missing["exists"])
            self.assertIn("error", missing)

    def test_check_detects_builtins_which_and_managed_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ps_profile = root / "profile.ps1"
            bash_profile = root / ".bashrc"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_cmd = fake_bin / ("mytool.cmd" if os.name == "nt" else "mytool")
            fake_cmd.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\necho hi\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(fake_cmd, 0o755)

            for name in ("cd", "ls", "dir"):
                chk = alias_mod.check_name(name, shell="powershell", profile=ps_profile)
                self.assertTrue(chk["has_builtin_collision"], f"Expected {name} builtin collision in PS")
                self.assertTrue(chk["has_collision"])

            chk_bash_cd = alias_mod.check_name("cd", shell="bash", profile=bash_profile)
            self.assertTrue(chk_bash_cd["has_builtin_collision"])

            chk_which = alias_mod.check_name(
                "mytool",
                shell="bash",
                profile=bash_profile,
                env={"PATH": str(fake_bin)},
            )
            self.assertTrue(chk_which["has_which_collision"])
            self.assertTrue(chk_which["has_collision"])

            # Add managed alias and verify collision detection
            script = root / "helper.py"
            script.write_text("print('hi')\n", encoding="utf-8")
            added = alias_mod.upsert_alias(
                "wp-custom-check",
                shell="powershell",
                profile=ps_profile,
                script=str(script),
                description="Custom helper",
            )
            self.assertTrue(added["ok"])
            chk_managed = alias_mod.check_name("wp-custom-check", shell="powershell", profile=ps_profile)
            self.assertTrue(chk_managed["has_managed_entry"])
            self.assertTrue(chk_managed["has_collision"])


class TestShellAliasLifecycle(unittest.TestCase):
    def test_invalid_alias_names_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.ps1"
            for bad in ("", "1abc", "bad name", "bad;rm", "a/b", "foo$bar", "-leading-dash", "foo\n", "foo\r\n"):
                with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                    alias_mod.upsert_alias(bad, shell="powershell", profile=profile, command="echo hi")

    def test_invalid_env_keys_rejected_including_trailing_newline(self) -> None:
        for bad_key in ("", "1FOO", "FOO-BAR", "FOO\n", "FOO\r\n"):
            with self.assertRaises(ValueError, msg=f"Should reject env key {bad_key!r}"):
                alias_mod.parse_env_pairs([f"{bad_key}=val"])
            with self.assertRaises(ValueError, msg=f"Should reject env key in render {bad_key!r}"):
                alias_mod.render_alias_entry("safe-name", "bash", command="echo hi", env_vars={bad_key: "val"})

    def test_metadata_comments_flatten_newlines(self) -> None:
        for shell_name in ("powershell", "bash", "fish"):
            snippet_cmd = alias_mod.render_alias_entry(
                "wp-safe-cmd",
                shell_name,
                command="echo ok\nINJECTED_LINE",
                cwd="/tmp/dir\nCWD_INJECTED\r\nCWD_CR",
                description="Line 1\nLine 2",
            )
            snippet_script = alias_mod.render_alias_entry(
                "wp-safe-script",
                shell_name,
                script="/tmp/nonexistent\nSCRIPT_INJECTED.py",
                cwd="/tmp/work\rWORK_CR",
                description="Desc\r\nNext",
            )
            for snippet in (snippet_cmd, snippet_script):
                lines = snippet.splitlines()
                # Every line before the function declaration must be a comment line
                fn_prefix = f"function " if shell_name in ("powershell", "fish") else "wp-safe-"
                header_lines = []
                for line in lines:
                    if line.startswith(fn_prefix):
                        break
                    header_lines.append(line)
                self.assertTrue(header_lines, f"Expected header lines for {shell_name}")
                for h in header_lines:
                    self.assertTrue(h.startswith("# "), f"Comment breakout in {shell_name}: {h!r}")
                header_text = "\n".join(header_lines)
                self.assertIn("# wolfepack-alias:", header_text)
                if "SCRIPT_INJECTED" in snippet:
                    self.assertIn("# wolfepack-alias:target ", header_text)
                    self.assertIn("SCRIPT_INJECTED", header_text)
                else:
                    self.assertIn("# wolfepack-alias:command echo ok INJECTED_LINE", header_text)
                    self.assertIn("# wolfepack-alias:cwd /tmp/dir CWD_INJECTED CWD_CR", header_text)
                # Ensure no raw CR or LF inside any individual header comment line
                for h in header_lines:
                    self.assertNotIn("\r", h)
                    self.assertNotIn("\n", h)

    def test_null_byte_in_script_or_cwd_rejected(self) -> None:
        with self.assertRaises(ValueError):
            alias_mod.render_alias_entry("wp-nul", "bash", script="/tmp/a\x00b.py")
        with self.assertRaises(ValueError):
            alias_mod.render_alias_entry("wp-nul", "bash", command="echo hi", cwd="/tmp/a\x00b")

    def test_update_upsert_enforces_collision_guard_unless_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile.ps1"
            profile.write_text("function my-custom { 'keep me' }\n", encoding="utf-8")

            # Builtin collision refused on update --upsert without force
            res_builtin = alias_mod.upsert_alias(
                "cd",
                shell="powershell",
                profile=profile,
                command="echo hijacked",
                is_update=True,
                upsert=True,
            )
            self.assertFalse(res_builtin["ok"])
            self.assertTrue(res_builtin["warnings"])

            # Unmanaged definition collision refused on update --upsert without force
            res_unmanaged = alias_mod.upsert_alias(
                "my-custom",
                shell="powershell",
                profile=profile,
                command="echo hijacked",
                is_update=True,
                upsert=True,
            )
            self.assertFalse(res_unmanaged["ok"])
            self.assertTrue(res_unmanaged["warnings"])

            # CLI update --upsert without --force fails, with --force succeeds
            p_fail = _run_helper(
                "update", "my-custom", "--command", "echo forced",
                "--shell", "powershell", "--profile", str(profile),
                "--upsert", "--json",
            )
            self.assertEqual(p_fail.returncode, 1)
            self.assertFalse(json.loads(p_fail.stdout)["ok"])

            p_ok = _run_helper(
                "update", "my-custom", "--command", "echo forced",
                "--shell", "powershell", "--profile", str(profile),
                "--upsert", "--force", "--json",
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
            self.assertTrue(json.loads(p_ok.stdout)["ok"])

    def test_powershell_push_location_inside_try_with_guard(self) -> None:
        snippet = alias_mod.render_alias_entry(
            "wp-ps-cwd",
            "powershell",
            command="echo hi",
            cwd=r"C:\some\dir",
            env_vars={"APP_MODE": "test"},
        )
        self.assertIn("$__wp_pushed = $false", snippet)
        self.assertIn("Push-Location 'C:\\some\\dir' -ErrorAction Stop", snippet)
        self.assertIn("$__wp_pushed = $true", snippet)
        self.assertIn("if ($__wp_pushed) { Pop-Location }", snippet)
        idx_try = snippet.index("try {")
        idx_push = snippet.index("Push-Location")
        idx_flag = snippet.index("$__wp_pushed = $true")
        idx_finally = snippet.index("finally {")
        idx_pop = snippet.index("if ($__wp_pushed) { Pop-Location }")
        self.assertLess(idx_try, idx_push)
        self.assertLess(idx_push, idx_flag)
        self.assertLess(idx_flag, idx_finally)
        self.assertLess(idx_finally, idx_pop)

    def test_powershell_lifecycle_preserves_user_content_and_no_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "Microsoft.PowerShell_profile.ps1"
            script = root / "demo.py"
            script.write_text("print('ok')\n", encoding="utf-8")
            prefix = "# User header — keep verbatim\nSet-StrictMode -Version Latest\n"
            profile.write_bytes(prefix.encode("utf-8"))

            # Dry run must not mutate file
            dry = alias_mod.upsert_alias(
                "den-demo",
                shell="powershell",
                profile=profile,
                script=str(script),
                cwd=str(root),
                env_vars={"APP_ENV": "it's dev"},
                description="Demo alias",
                dry_run=True,
            )
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(profile.read_bytes(), prefix.encode("utf-8"))
            self.assertIn("@args", dry["snippet"])
            self.assertIn("Push-Location", dry["snippet"])
            self.assertIn("Pop-Location", dry["snippet"])
            self.assertIn("'it''s dev'", dry["snippet"])
            self.assertIn("Remove-Item Env:APP_ENV", dry["snippet"])

            # Real add
            added = alias_mod.upsert_alias(
                "den-demo",
                shell="powershell",
                profile=profile,
                script=str(script),
                cwd=str(root),
                env_vars={"APP_ENV": "it's dev"},
                description="Demo alias",
            )
            self.assertTrue(added["ok"])
            raw = profile.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw)
            self.assertTrue(raw.decode("utf-8").startswith(prefix))

            # Duplicate add without --force refused
            dup = alias_mod.upsert_alias(
                "den-demo", shell="powershell", profile=profile, script=str(script)
            )
            self.assertFalse(dup["ok"])
            self.assertIn("update", dup["error"])

            # List shows den-demo
            listed = alias_mod.list_aliases(shell="powershell", profile=profile)
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["aliases"][0]["name"], "den-demo")
            self.assertEqual(listed["aliases"][0]["description"], "Demo alias")

            # Add second alias, then update first
            added2 = alias_mod.upsert_alias(
                "den-second", shell="powershell", profile=profile, command="git status"
            )
            self.assertTrue(added2["ok"])
            updated = alias_mod.upsert_alias(
                "den-demo",
                shell="powershell",
                profile=profile,
                script=str(script),
                description="Updated description",
                is_update=True,
            )
            self.assertTrue(updated["ok"])
            self.assertEqual(updated["action"], "updated")

            # Remove missing fails cleanly
            miss = alias_mod.remove_alias("does-not-exist", shell="powershell", profile=profile)
            self.assertFalse(miss["ok"])

            # Update missing without --upsert fails
            upd_miss = alias_mod.upsert_alias(
                "ghost-alias",
                shell="powershell",
                profile=profile,
                command="echo x",
                is_update=True,
            )
            self.assertFalse(upd_miss["ok"])

            # Remove first: outer block stays because den-second remains
            rem1 = alias_mod.remove_alias("den-demo", shell="powershell", profile=profile)
            self.assertTrue(rem1["ok"])
            self.assertFalse(rem1["block_removed"])
            text_mid = profile.read_text(encoding="utf-8")
            self.assertIn(alias_mod.BLOCK_START, text_mid)
            self.assertIn("den-second", text_mid)
            self.assertNotIn("den-demo", text_mid)

            # Remove second: outer block disappears and user prefix stays intact
            rem2 = alias_mod.remove_alias("den-second", shell="powershell", profile=profile)
            self.assertTrue(rem2["ok"])
            self.assertTrue(rem2["block_removed"])
            final_text = profile.read_text(encoding="utf-8")
            self.assertNotIn(alias_mod.BLOCK_START, final_text)
            self.assertNotIn(alias_mod.BLOCK_END, final_text)
            self.assertEqual(final_text, prefix)

    def test_bash_and_zsh_lifecycle_subshell_isolation_and_suffix_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for shell_name, fname in (("bash", ".bashrc"), ("zsh", ".zshrc")):
                profile = root / fname
                script = root / "worker's script.py"
                script.write_text("print('hi')\n", encoding="utf-8")
                prefix = "# top user line\nexport EDITOR=vim\n"
                suffix = "# bottom user line\nexport LANG=en_US.UTF-8\n"
                # Seed profile with prefix, an empty-after-remove test
                profile.write_bytes(prefix.encode("utf-8"))

                res = alias_mod.upsert_alias(
                    "wp-worker",
                    shell=shell_name,
                    profile=profile,
                    script=str(script),
                    cwd=str(root),
                    env_vars={"FOO": "bar baz"},
                    description="Run worker",
                )
                self.assertTrue(res["ok"])
                # Append user suffix after managed block to verify suffix preservation on update/remove
                content_with_suffix = profile.read_text(encoding="utf-8") + "\n" + suffix
                profile.write_bytes(content_with_suffix.encode("utf-8"))

                upd = alias_mod.upsert_alias(
                    "wp-worker",
                    shell=shell_name,
                    profile=profile,
                    script=str(script),
                    cwd=str(root),
                    env_vars={"FOO": "updated"},
                    description="Run worker v2",
                    is_update=True,
                )
                self.assertTrue(upd["ok"])
                body = profile.read_text(encoding="utf-8")
                self.assertTrue(body.startswith(prefix))
                self.assertTrue(body.endswith(suffix))
                self.assertIn('"$@"', body)
                self.assertIn("(\n", body)  # subshell isolation
                self.assertIn("FOO=updated", body)

                rem = alias_mod.remove_alias("wp-worker", shell=shell_name, profile=profile)
                self.assertTrue(rem["ok"])
                self.assertTrue(rem["block_removed"])
                after = profile.read_text(encoding="utf-8")
                self.assertNotIn(alias_mod.BLOCK_START, after)
                self.assertTrue(after.startswith(prefix))
                self.assertTrue(after.endswith(suffix))

    def test_fish_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fish_dir = root / "fish" / "functions"
            script = root / "hello.py"
            script.write_text("print('fish')\n", encoding="utf-8")

            added = alias_mod.upsert_alias(
                "wp-fish-demo",
                shell="fish",
                profile=fish_dir,
                script=str(script),
                cwd=str(root),
                env_vars={"MODE": "fast"},
                description="Fish demo",
            )
            self.assertTrue(added["ok"])
            func_file = fish_dir / "wp-fish-demo.fish"
            self.assertTrue(func_file.is_file())
            raw = func_file.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw)
            text = raw.decode("utf-8")
            self.assertIn(alias_mod.FISH_MANAGED_MARKER, text)
            self.assertIn("$argv", text)
            self.assertIn("set -lx MODE 'fast'", text)

            listed = alias_mod.list_aliases(shell="fish", profile=fish_dir)
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["aliases"][0]["name"], "wp-fish-demo")

            updated = alias_mod.upsert_alias(
                "wp-fish-demo",
                shell="fish",
                profile=fish_dir,
                script=str(script),
                description="Fish demo v2",
                is_update=True,
            )
            self.assertTrue(updated["ok"])
            self.assertIn("Fish demo v2", func_file.read_text(encoding="utf-8"))

            rem = alias_mod.remove_alias("wp-fish-demo", shell="fish", profile=fish_dir)
            self.assertTrue(rem["ok"])
            self.assertFalse(func_file.exists())

    def test_cli_json_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile.ps1"
            script = root / "cli_demo.py"
            script.write_text("import sys; print('ARGS:' + ' '.join(sys.argv[1:]))\n", encoding="utf-8")

            p_add = _run_helper(
                "add", "wp-cli-test", "--script", str(script),
                "--shell", "powershell", "--profile", str(profile), "--json",
            )
            self.assertEqual(p_add.returncode, 0, p_add.stderr)
            self.assertTrue(json.loads(p_add.stdout)["ok"])

            p_list = _run_helper(
                "list", "--shell", "powershell", "--profile", str(profile), "--json",
            )
            self.assertEqual(p_list.returncode, 0, p_list.stderr)
            self.assertEqual(json.loads(p_list.stdout)["count"], 1)

            p_rm = _run_helper(
                "remove", "wp-cli-test", "--shell", "powershell", "--profile", str(profile), "--json",
            )
            self.assertEqual(p_rm.returncode, 0, p_rm.stderr)
            self.assertTrue(json.loads(p_rm.stdout)["block_removed"])


class TestFreshSubshellVerification(unittest.TestCase):
    def test_fresh_subshell_loads_den_sandbox_and_forwards_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox_script = root / "mock-first-run-sandbox.py"
            sandbox_script.write_text(
                "import argparse\n"
                "p = argparse.ArgumentParser(description='Mock sandbox')\n"
                "p.add_argument('--desktop', action='store_true')\n"
                "p.add_argument('--port', type=int, default=4199)\n"
                "args = p.parse_args()\n"
                "print(f'DESKTOP={args.desktop} PORT={args.port}')\n",
                encoding="utf-8",
            )

            ps_exe = shutil.which("powershell") or shutil.which("pwsh")
            bash_exe = shutil.which("bash")

            if os.name == "nt" and ps_exe:
                profile = root / "temp_profile.ps1"
                res = alias_mod.upsert_alias(
                    "den-sandbox",
                    shell="powershell",
                    profile=profile,
                    script=str(sandbox_script),
                    description="Mock WolfeDen sandbox",
                )
                self.assertTrue(res["ok"])
                cmd = (
                    f". '{str(profile).replace(chr(39), chr(39)*2)}'; "
                    "$c = Get-Command den-sandbox; "
                    "if ($c.CommandType -ne 'Function') { exit 2 }; "
                    "den-sandbox --help; "
                    "den-sandbox --desktop --port 4210"
                )
                proc = subprocess.run(
                    [ps_exe, "-NoProfile", "-Command", cmd],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    stdin=subprocess.DEVNULL,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("--desktop", proc.stdout)
                self.assertIn("DESKTOP=True PORT=4210", proc.stdout)
            elif bash_exe:
                profile = root / ".bashrc"
                res = alias_mod.upsert_alias(
                    "den-sandbox",
                    shell="bash",
                    profile=profile,
                    script=str(sandbox_script),
                    description="Mock WolfeDen sandbox",
                )
                self.assertTrue(res["ok"])
                proc = subprocess.run(
                    [
                        bash_exe, "--noprofile", "--norc", "-c",
                        f"source '{profile}' && type den-sandbox && den-sandbox --help && den-sandbox --desktop --port 4210",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    stdin=subprocess.DEVNULL,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("--desktop", proc.stdout)
                self.assertIn("DESKTOP=True PORT=4210", proc.stdout)
            else:
                self.skipTest("Neither PowerShell nor bash found on PATH")


if __name__ == "__main__":
    unittest.main()
