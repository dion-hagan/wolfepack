"""Hermetic tests for the unified OOB bootstrap, ``install.ps1`` Steps 4-6,
and the cross-provider bounded-memory fan-out.

Every test runs inside a ``tempfile.TemporaryDirectory()`` sandbox: the live
``~/.claude``, ``~/.gemini``, ``~/.codex`` and ``~/.wolfepack`` directories are
never read or written, and child processes get an env scrubbed of every path
override (``CLAUDE_HOME`` / ``GEMINI_CONFIG_DIR`` / ``CODEX_HOME`` /
``WOLFEPACK_DIR`` / ``WOLFEPACK_MEMORY_DIR``) with explicit path flags passed
instead.

The shared test-state sandbox is activated BEFORE any ``packages/wolfeden``
module is imported, so module-level constants are already redirected when
``memory_store`` / ``permissions`` / ``projects`` load.
"""

from __future__ import annotations

import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Activate the shared sandbox BEFORE importing any packages/wolfeden module.
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import memory_store  # noqa: E402  (packages/wolfeden is on sys.path via _isolation)
import permissions  # noqa: E402
import projects  # noqa: E402
import setup as _setup  # noqa: E402  (repo root is on sys.path)

SYNC_MEMORY = REPO_ROOT / "scripts" / "sync-memory.py"
SETUP_PY = REPO_ROOT / "setup.py"
INSTALL_PS1 = REPO_ROOT / "install.ps1"

IS_WINDOWS = platform.system() == "Windows"

# Strict guard: no shipped file may hardcode a local wolfepack checkout.
HARDCODED_CHECKOUT_RE = re.compile(rb"c:[/\\]code[/\\]wolfepack", re.IGNORECASE)

# A sibling worktree checkout: rendering must NEVER rewrite this.
SIBLING_WORKTREE = "C:/code/wolfepack-wt/some-branch"

HOOK_BASENAMES = ("wolfeden-spend-guard.py", "project-fence-hook.py", "block-python-stdin.py")

# Env vars that could redirect a child process at the live home; scrubbed from
# every subprocess env so tests pass explicit path flags instead.
_LIVE_ENV_VARS = (
    "CLAUDE_HOME",
    "GEMINI_CONFIG_DIR",
    "CODEX_HOME",
    "WOLFEPACK_DIR",
    "WOLFEPACK_MEMORY_DIR",
)


def _clean_env(**overrides) -> dict[str, str]:
    env = dict(os.environ)
    for key in _LIVE_ENV_VARS:
        env.pop(key, None)
    env.update({str(k): str(v) for k, v in overrides.items()})
    return env


def _run(cmd: list[str], *, env: dict[str, str] | None = None, timeout: int = 300, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env if env is not None else _clean_env(),
        cwd=str(cwd) if cwd is not None else None,
    )


def _sync_memory(args: list[str], *, cwd: pathlib.Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return _run([str(SYNC_MEMORY), *args], cwd=cwd, timeout=timeout)


def _hook_command_counts(settings: dict) -> dict[str, int]:
    """Count registered hook commands per shipped hook basename."""
    counts: dict[str, int] = {}
    hooks = settings.get("hooks") or {}
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for entry in groups:
            if not isinstance(entry, dict):
                continue
            for h in entry.get("hooks") or []:
                if not isinstance(h, dict):
                    continue
                cmd = str(h.get("command") or "")
                for base in HOOK_BASENAMES:
                    if base in cmd:
                        counts[base] = counts.get(base, 0) + 1
    return counts


def _files_under(root: pathlib.Path) -> list[pathlib.Path]:
    if not root.exists():
        return []
    return [p for p in sorted(root.rglob("*")) if p.is_file()]


def _assert_no_placeholder_leaks(root: pathlib.Path) -> None:
    """No text file under ``root`` may still hold a raw ``<wolfepack-path>`` token."""
    offenders: list[str] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() not in (".md", ".txt", ".json", ".yaml", ".yml", ".py", ".ps1", ".sh", ".toml"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "<wolfepack-path>" in text:
            offenders.append(str(p))
    _assert_no_offenders(offenders)


def _assert_no_offenders(offenders: list[str]) -> None:
    assert offenders == [], "placeholder leaks found:\n" + "\n".join(offenders)


# ---------------------------------------------------------------------------
# 1. Cross-provider memory sync via scripts/sync-memory.py
# ---------------------------------------------------------------------------


class TestSyncMemoryCrossProvider(unittest.TestCase):
    """Bounded USER.md + MEMORY.md fan-out, fully hermetic via path flags."""

    def _sandbox(self, tmp: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
        home = tmp / "home"
        home.mkdir(parents=True, exist_ok=True)
        repo = tmp / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        return home, repo

    def _sync_args(self, home: pathlib.Path, repo: pathlib.Path) -> list[str]:
        return ["--repo", str(repo), "--home", str(home), "--all-targets"]

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory([*self._sync_args(home, repo), "--dry-run", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertTrue(report["dry_run"])
            self.assertEqual(len(report["written"]), 3)
            self.assertTrue(all(not w["written"] for w in report["written"]))
            # Zero files anywhere under the fake home: no canonical store, no
            # provider rules, no plugin dirs.
            self.assertEqual(_files_under(home), [])

    def test_full_run_creates_canonical_store_and_three_provider_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory([*self._sync_args(home, repo), "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual([w["provider"] for w in report["written"]], ["claude", "antigravity", "codex"])
            self.assertTrue(all(w["written"] for w in report["written"]))

            mem = home / ".wolfepack" / "memory"
            self.assertTrue((mem / "USER.md").is_file())
            self.assertTrue((mem / "MEMORY.md").is_file())
            self.assertTrue((mem / "config.json").is_file())
            self.assertTrue((home / ".claude" / "rules" / "wolfepack-memory.md").is_file())
            self.assertTrue((home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules" / "MEMORY.md").is_file())
            self.assertTrue((home / ".codex" / "AGENTS.md").is_file())
            self.assertTrue(report["sync"]["in_sync"])

            _assert_no_placeholder_leaks(home)

    def test_placeholder_rendering_generic_and_sibling_worktree_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # Write generic tokens + a sibling worktree literal into the canonical
            # MEMORY.md, then re-sync: every provider file must render against
            # this repo, keep the backslash form native, and never rewrite the
            # sibling checkout.
            canon_memory = home / ".wolfepack" / "memory" / "MEMORY.md"
            canon_memory.write_text(
                "- recall: python <wolfepack-path>/scripts/recall.py\n"
                "- dispatch: <wolfepack-path>\\packages\\packrun\\packrun.ps1\n"
                f"- sibling worktree: {SIBLING_WORKTREE} stays untouched\n",
                encoding="utf-8",
                newline="\n",
            )
            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            recall_posix = (repo / "scripts" / "recall.py").as_posix()
            packrun_native = str(repo / "packages" / "packrun" / "packrun.ps1")
            provider_files = [
                home / ".claude" / "rules" / "wolfepack-memory.md",
                home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules" / "MEMORY.md",
                home / ".codex" / "AGENTS.md",
            ]
            for path in provider_files:
                text = path.read_text(encoding="utf-8")
                self.assertIn(recall_posix, text, f"{path.name}: posix recall path not rendered")
                self.assertIn(packrun_native, text, f"{path.name}: native backslash packrun path not rendered")
                self.assertIn(SIBLING_WORKTREE, text, f"{path.name}: sibling worktree path was rewritten")
                self.assertNotIn("<wolfepack-path>", text, f"{path.name}: placeholder leaked")

    def test_non_destructive_merge_and_exactly_one_managed_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)

            # Pre-seed user-owned provider files (notes + a standing-rules block).
            claude_rules = home / ".claude" / "rules"
            claude_rules.mkdir(parents=True)
            (claude_rules / "wolfepack-memory.md").write_text(
                "# My Claude Notes\n\n- keep this note\n", encoding="utf-8", newline="\n"
            )
            agy_rules = home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules"
            agy_rules.mkdir(parents=True)
            (agy_rules / "MEMORY.md").write_text("- keep my agy note\n", encoding="utf-8", newline="\n")
            codex_home = home / ".codex"
            codex_home.mkdir(parents=True)
            (codex_home / "AGENTS.md").write_text(
                "# Codex Agents\n\n- USER NOTE: keep commits small.\n\n"
                "<!-- WOLFE_STANDING_RULES_START -->\n- Standing rule fixture.\n<!-- WOLFE_STANDING_RULES_END -->\n",
                encoding="utf-8",
                newline="\n",
            )

            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            paths = [
                claude_rules / "wolfepack-memory.md",
                agy_rules / "MEMORY.md",
                codex_home / "AGENTS.md",
            ]
            for path in paths:
                text = path.read_text(encoding="utf-8")
                self.assertEqual(text.count(memory_store.MARKER_START), 1, f"{path}: expected exactly one managed block")
                self.assertEqual(text.count(memory_store.MARKER_END), 1, f"{path}: unbalanced managed block")
            self.assertIn("keep this note", paths[0].read_text(encoding="utf-8"))
            self.assertIn("keep my agy note", paths[1].read_text(encoding="utf-8"))
            codex_text = paths[2].read_text(encoding="utf-8")
            self.assertIn("USER NOTE: keep commits small.", codex_text)
            self.assertIn("- Standing rule fixture.", codex_text)

            # --check passes: managed blocks match the canonical render.
            proc = _sync_memory([*self._sync_args(home, repo), "--check", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["sync"]["in_sync"])

            # Sync twice more: still exactly one managed block per file.
            for _ in range(2):
                proc = _sync_memory(self._sync_args(home, repo))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for path in paths:
                text = path.read_text(encoding="utf-8")
                self.assertEqual(text.count(memory_store.MARKER_START), 1, f"{path}: block duplicated after re-sync")

    def test_drift_detected_then_resynced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            claude_file = home / ".claude" / "rules" / "wolfepack-memory.md"
            claude_file.write_text(claude_file.read_text(encoding="utf-8") + "\ndrifted line\n", encoding="utf-8", newline="\n")
            proc = _sync_memory([*self._sync_args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 1, "drifted sync must fail --check")

            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._sync_args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_over_budget_user_md_fails_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            user_md = home / ".wolfepack" / "memory" / "USER.md"
            user_md.write_text("# Over Budget\n\n" + "word " * 600, encoding="utf-8", newline="\n")
            proc = _sync_memory([*self._sync_args(home, repo), "--check", "--json"])
            self.assertEqual(proc.returncode, 1, "over-budget USER.md must fail --check")
            state = json.loads(proc.stdout)
            self.assertEqual(state["user"]["status"], "over")
            self.assertGreater(state["user"]["tokens"], state["user"]["budget"])

            # Back within budget: check passes again after a re-sync.
            user_md.write_text("# User Profile\n\n- short and within budget\n", encoding="utf-8", newline="\n")
            proc = _sync_memory(self._sync_args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._sync_args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


# ---------------------------------------------------------------------------
# 2. Unified bootstrap in setup.py
# ---------------------------------------------------------------------------


class TestSetupUnifiedBootstrap(unittest.TestCase):
    """run_unified_bootstrap + preset seeders, hermetic via ``home_dir``."""

    EXPECTED_STEPS = [
        "howl_binary",
        "beads_cli",
        "skills_sync",
        "hooks_install",
        "den_lead_config",
        "starter_permissions",
        "memory_sync",
    ]

    def _isolated_home(self, tmp: pathlib.Path) -> pathlib.Path:
        home = tmp / "home"
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".codex").mkdir(parents=True)
        return home

    def test_dry_run_writes_zero_files_and_reports_seven_steps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home = tmp / "home"
            home.mkdir()
            steps = _setup.run_unified_bootstrap(dry_run=True, home_dir=home, all_targets=True)
            self.assertEqual([s["step"] for s in steps], self.EXPECTED_STEPS)
            self.assertTrue(all(bool(s["ok"]) for s in steps), [(s["step"], s.get("detail")) for s in steps if not s["ok"]])
            self.assertEqual(_files_under(home), [], "dry-run bootstrap wrote files")

    def test_full_isolated_run_installs_hooks_presets_skills_and_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home = self._isolated_home(tmp)
            project_dir = tmp / "project"
            project_dir.mkdir()

            steps = _setup.run_unified_bootstrap(
                dry_run=False, home_dir=home, project_dir=project_dir, all_targets=True
            )
            self.assertEqual([s["step"] for s in steps], self.EXPECTED_STEPS)
            self.assertTrue(
                all(bool(s["ok"]) for s in steps),
                [(s["step"], s.get("detail")) for s in steps if not s["ok"]],
            )

            # --- hooks staged + registered -----------------------------------
            scripts = home / ".claude" / "scripts"
            self.assertTrue((scripts / "wolfeden-spend-guard.py").is_file())
            self.assertTrue((scripts / "project-fence-hook.py").is_file())
            if IS_WINDOWS:
                self.assertTrue((scripts / "block-python-stdin.py").is_file())

            settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            counts = _hook_command_counts(settings)
            self.assertEqual(counts.get("wolfeden-spend-guard.py"), 1)
            self.assertEqual(counts.get("project-fence-hook.py"), 1)
            if IS_WINDOWS:
                self.assertEqual(counts.get("block-python-stdin.py"), 1)
            # spend-guard registered under UserPromptSubmit, fence under PreToolUse.
            ups = settings["hooks"].get("UserPromptSubmit") or []
            self.assertTrue(
                any("wolfeden-spend-guard.py" in str(h.get("command")) for e in ups for h in e.get("hooks", []))
            )
            pre = settings["hooks"].get("PreToolUse") or []
            fence_groups = [
                e for e in pre
                if e.get("matcher") == "Edit|Write|MultiEdit|NotebookEdit|Read|Glob|Grep|Bash"
                and any("project-fence-hook.py" in str(h.get("command")) for h in e.get("hooks", []))
            ]
            self.assertEqual(len(fence_groups), 1)
            for groups in settings["hooks"].values():
                for e in groups:
                    for h in e.get("hooks", []):
                        self.assertEqual(h["timeout"], 5)
                        self.assertEqual(h["type"], "command")
                        self.assertTrue(str(h["command"]).startswith("python "))

            # --- starter permissions (every ALLOW rule must validate) ---------
            perms = settings["permissions"]
            self.assertEqual(perms["allow"], _setup.STARTER_PERMISSIONS_ALLOW)
            self.assertEqual(perms["deny"], _setup.STARTER_PERMISSIONS_DENY)
            self.assertIn("Read(//**/.env)", perms["deny"])
            self.assertIn("Read(//**/staging.env)", perms["deny"])
            for rule in _setup.STARTER_PERMISSIONS_ALLOW:
                permissions.validate_rule(rule)

            # --- Den Lead config matches projects.default_den_lead() ----------
            den = json.loads((home / ".wolfepack" / "den-lead.json").read_text(encoding="utf-8"))
            self.assertEqual(den, projects.default_den_lead())

            # --- memory fan-out across all three providers --------------------
            mem = home / ".wolfepack" / "memory"
            self.assertTrue((mem / "USER.md").is_file())
            self.assertTrue((mem / "MEMORY.md").is_file())
            self.assertTrue((home / ".claude" / "rules" / "wolfepack-memory.md").is_file())
            self.assertTrue((home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules" / "MEMORY.md").is_file())
            self.assertTrue((home / ".codex" / "AGENTS.md").is_file())

            # --- skills synced for Claude + Antigravity + Codex ---------------
            self.assertTrue((home / ".claude" / "skills" / "delegate-worker" / "SKILL.md").is_file())
            self.assertTrue((home / ".claude" / "skills" / "beads-tasks" / "SKILL.md").is_file())
            self.assertTrue((home / ".gemini" / "config" / "plugins" / "wolfepack" / "skills" / "delegate-worker" / "SKILL.md").is_file())

            # --- zero placeholder leaks; paths resolve to canonical checkout ---
            _assert_no_placeholder_leaks(home)
            canonical_posix = memory_store.resolve_canonical_repo_root(REPO_ROOT).as_posix()
            rules_text = (home / ".claude" / "rules" / "wolfepack-standing-rules.md").read_text(encoding="utf-8")
            self.assertIn(f"{canonical_posix}/scripts/sync-skills.py", rules_text)

            # --- howl / bd checks are non-fatal and informative ---------------
            by_step = {str(s["step"]): s for s in steps}
            hw = by_step["howl_binary"]
            self.assertTrue(hw["ok"])
            self.assertIn(hw["status"], ("ok", "missing"))
            self.assertIn("go_available", hw)
            bd = by_step["beads_cli"]
            self.assertTrue(bd["ok"])
            self.assertIn(bd["status"], ("ok", "warning", "missing"))

    def test_second_run_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home = self._isolated_home(tmp)

            steps1 = _setup.run_unified_bootstrap(dry_run=False, home_dir=home, all_targets=True)
            self.assertTrue(all(bool(s["ok"]) for s in steps1))
            settings_before = (home / ".claude" / "settings.json").read_bytes()
            den_before = (home / ".wolfepack" / "den-lead.json").read_bytes()

            steps2 = _setup.run_unified_bootstrap(dry_run=False, home_dir=home, all_targets=True)
            self.assertTrue(all(bool(s["ok"]) for s in steps2))
            self.assertEqual((home / ".claude" / "settings.json").read_bytes(), settings_before)
            self.assertEqual((home / ".wolfepack" / "den-lead.json").read_bytes(), den_before)

            settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            counts = _hook_command_counts(settings)
            for base in ("wolfeden-spend-guard.py", "project-fence-hook.py"):
                self.assertEqual(counts.get(base), 1, f"{base} registered more than once")
            if IS_WINDOWS:
                self.assertEqual(counts.get("block-python-stdin.py"), 1)

            by_step = {str(s["step"]): s for s in steps2}
            self.assertIn("already staged & registered", str(by_step["hooks_install"]["detail"]))
            self.assertIn("already exists", str(by_step["den_lead_config"]["detail"]))
            self.assertIn("already configured", str(by_step["starter_permissions"]["detail"]))

    def test_preserves_existing_user_settings_and_den_lead(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home = tmp / "home"
            (home / ".claude").mkdir(parents=True)
            (home / ".claude" / "settings.json").write_text(
                json.dumps(
                    {
                        "env": {"MY_CUSTOM_VAR": "keep-me"},
                        "apiKeyHelper": "C:/tools/keep/helper.exe",
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "matcher": "Bash",
                                    "hooks": [{"type": "command", "command": "python my-own-hook.py", "timeout": 3}],
                                }
                            ]
                        },
                        "permissions": {"allow": ["Bash(echo:*)"], "deny": []},
                    },
                    indent=2,
                ) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            wp = home / ".wolfepack"
            wp.mkdir()
            custom_den = {
                "version": 1,
                "alpha_handle": "custom",
                "thread_id": None,
                "model_stack_id": "claude",
                "scope": "den",
                "direct_wake_policy": "only_when_no_live_lead",
                "can_solve_alpha_permissions": False,
                "updated_at": "2025-01-01T00:00:00Z",
            }
            (wp / "den-lead.json").write_text(json.dumps(custom_den, indent=2) + "\n", encoding="utf-8", newline="\n")

            steps = _setup.run_unified_bootstrap(dry_run=False, home_dir=home, all_targets=True)
            self.assertTrue(all(bool(s["ok"]) for s in steps), [(s["step"], s.get("detail")) for s in steps if not s["ok"]])

            settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings["env"], {"MY_CUSTOM_VAR": "keep-me"})
            self.assertEqual(settings["apiKeyHelper"], "C:/tools/keep/helper.exe")
            # User hook survives AND the shipped hooks are added beside it.
            all_cmds = [
                str(h.get("command"))
                for groups in settings["hooks"].values()
                for e in groups
                for h in e.get("hooks", [])
            ]
            self.assertTrue(any("my-own-hook.py" in c for c in all_cmds))
            self.assertTrue(any("project-fence-hook.py" in c for c in all_cmds))
            # Existing permissions are never replaced by the starter preset.
            self.assertEqual(settings["permissions"], {"allow": ["Bash(echo:*)"], "deny": []})
            # Existing den-lead record is left alone.
            self.assertEqual(json.loads((wp / "den-lead.json").read_text(encoding="utf-8")), custom_den)

    def test_corrupt_settings_never_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home = tmp / "home"
            (home / ".claude").mkdir(parents=True)
            settings_path = home / ".claude" / "settings.json"
            settings_path.write_text("{broken", encoding="utf-8")

            ok_hooks, msg_hooks = _setup.install_hooks(claude_home=str(home / ".claude"))
            self.assertFalse(ok_hooks)
            self.assertIn("could not parse existing", msg_hooks)

            ok_perms, msg_perms = _setup.seed_starter_permissions(claude_home=str(home / ".claude"))
            self.assertFalse(ok_perms)
            self.assertIn("could not parse existing", msg_perms)
            self.assertIn("permissions left untouched", msg_perms)

            steps = _setup.run_unified_bootstrap(dry_run=False, home_dir=home, all_targets=True)
            by_step = {str(s["step"]): s for s in steps}
            self.assertFalse(by_step["hooks_install"]["ok"])
            self.assertFalse(by_step["starter_permissions"]["ok"])
            # Unrelated steps still succeed; the corrupt file is untouched.
            self.assertTrue(by_step["den_lead_config"]["ok"])
            self.assertEqual(settings_path.read_text(encoding="utf-8"), "{broken")

    def test_bootstrap_presets_cli_json_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home = tmp / "home"
            (home / ".claude").mkdir(parents=True)
            wp = tmp / "wolfepack"
            base_cmd = [
                str(SETUP_PY),
                "--bootstrap-hooks-and-presets",
                "--claude-home", str(home / ".claude"),
                "--wolfepack-dir", str(wp),
                "--json",
            ]

            # Dry run: rc 0, JSON report, zero files written.
            proc = _run([*base_cmd, "--dry-run"], cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(
                [r["step"] for r in payload["results"]],
                ["install_hooks", "seed_den_lead_config", "seed_starter_permissions"],
            )
            self.assertEqual(_files_under(home), [])
            self.assertFalse(wp.exists())

            # Real run: rc 0, hooks + presets on disk.
            proc = _run(base_cmd, cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue((home / ".claude" / "scripts" / "project-fence-hook.py").is_file())
            self.assertTrue((home / ".claude" / "scripts" / "wolfeden-spend-guard.py").is_file())
            self.assertTrue((wp / "den-lead.json").is_file())
            self.assertEqual(json.loads((wp / "den-lead.json").read_text(encoding="utf-8")), projects.default_den_lead())
            settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("hooks", settings)
            self.assertIn("permissions", settings)
            self.assertEqual(settings["permissions"]["allow"], _setup.STARTER_PERMISSIONS_ALLOW)

            # Corrupt settings: rc 1, file never overwritten.
            settings_path = home / ".claude" / "settings.json"
            settings_path.write_text("{broken", encoding="utf-8")
            proc = _run(base_cmd, cwd=tmp)
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(settings_path.read_text(encoding="utf-8"), "{broken")

    def test_no_hardcoded_checkout_literals_in_setup_or_installer(self) -> None:
        for rel in ("setup.py", "install.ps1"):
            data = (REPO_ROOT / rel).read_bytes()
            self.assertIsNone(
                HARDCODED_CHECKOUT_RE.search(data),
                f"{rel} must not hardcode a local wolfepack checkout path",
            )


# ---------------------------------------------------------------------------
# 3. install.ps1, hermetic (Windows + PowerShell only)
# ---------------------------------------------------------------------------


def _powershell_exe() -> str | None:
    return shutil.which("powershell")


@unittest.skipUnless(
    IS_WINDOWS and _powershell_exe(),
    "install.ps1 hermetic tests require Windows PowerShell",
)
class TestInstallPs1Hermetic(unittest.TestCase):
    """install.ps1 Steps 1-6 against a fully redirected temp home."""

    def _sandbox_env(self, tmp: pathlib.Path):
        dest = tmp / "claude"
        gemini = tmp / "gemini-config"
        codex = tmp / "codex"
        wp = tmp / "wolfepack"
        for d in (dest, gemini, codex):
            d.mkdir(parents=True, exist_ok=True)
        env = _clean_env(
            CLAUDE_HOME=str(dest),
            GEMINI_CONFIG_DIR=str(gemini),
            CODEX_HOME=str(codex),
            WOLFEPACK_DIR=str(wp),
        )
        return dest, gemini, codex, wp, env

    def _run_install(self, env: dict[str, str], *, dry_run: bool) -> subprocess.CompletedProcess:
        cmd = [_powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_PS1)]
        if dry_run:
            cmd.append("-DryRun")
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            env=env,
            cwd=str(REPO_ROOT),
        )

    def test_dry_run_exits_zero_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            dest, gemini, codex, wp, env = self._sandbox_env(tmp)
            proc = self._run_install(env, dry_run=True)
            self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])
            for d in (dest, gemini, codex):
                self.assertEqual(_files_under(d), [], f"dry run wrote files under {d}")
            self.assertFalse(wp.exists(), "dry run must not create the wolfepack dir")

    def test_real_run_installs_everything_then_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            dest, gemini, codex, wp, env = self._sandbox_env(tmp)

            proc = self._run_install(env, dry_run=False)
            self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])

            # Step 1: CLAUDE.md.
            self.assertTrue((dest / "CLAUDE.md").is_file())
            # Step 2 / 2b: skills for Claude + cross-provider sync.
            self.assertTrue((dest / "skills" / "delegate-worker" / "SKILL.md").is_file())
            self.assertTrue((gemini / "plugins" / "wolfepack" / "plugin.json").is_file())
            self.assertTrue((gemini / "plugins" / "wolfepack" / "skills" / "delegate-worker" / "SKILL.md").is_file())
            # Step 3: config example.
            self.assertTrue((dest / "wolfepack.config.yaml").is_file())
            # Step 4: hooks + presets via setup.py --bootstrap-hooks-and-presets.
            scripts = dest / "scripts"
            self.assertTrue((scripts / "wolfeden-spend-guard.py").is_file())
            self.assertTrue((scripts / "project-fence-hook.py").is_file())
            self.assertTrue((scripts / "block-python-stdin.py").is_file())
            settings = json.loads((dest / "settings.json").read_text(encoding="utf-8"))
            counts = _hook_command_counts(settings)
            for base in HOOK_BASENAMES:
                self.assertEqual(counts.get(base), 1, f"{base} not registered exactly once")
            self.assertEqual(settings["permissions"]["allow"], _setup.STARTER_PERMISSIONS_ALLOW)
            self.assertIn("Read(//**/.env)", settings["permissions"]["deny"])
            self.assertEqual(
                json.loads((wp / "den-lead.json").read_text(encoding="utf-8")),
                projects.default_den_lead(),
            )
            # Step 5: memory fan-out across the three providers.
            self.assertTrue((wp / "memory" / "USER.md").is_file())
            self.assertTrue((wp / "memory" / "MEMORY.md").is_file())
            self.assertTrue((dest / "rules" / "wolfepack-memory.md").is_file())
            self.assertTrue((gemini / "plugins" / "wolfepack" / "rules" / "MEMORY.md").is_file())
            self.assertTrue((codex / "AGENTS.md").is_file())
            for path in (
                dest / "rules" / "wolfepack-memory.md",
                gemini / "plugins" / "wolfepack" / "rules" / "MEMORY.md",
                codex / "AGENTS.md",
            ):
                self.assertNotIn("<wolfepack-path>", path.read_text(encoding="utf-8", errors="replace"))

            # Idempotency: second run leaves settings/presets/CLAUDE.md byte-identical.
            settings_before = (dest / "settings.json").read_bytes()
            den_before = (wp / "den-lead.json").read_bytes()
            claude_before = (dest / "CLAUDE.md").read_bytes()

            proc2 = self._run_install(env, dry_run=False)
            self.assertEqual(proc2.returncode, 0, proc2.stdout[-4000:] + proc2.stderr[-2000:])
            self.assertEqual((dest / "settings.json").read_bytes(), settings_before)
            self.assertEqual((wp / "den-lead.json").read_bytes(), den_before)
            self.assertEqual((dest / "CLAUDE.md").read_bytes(), claude_before)
            counts2 = _hook_command_counts(json.loads((dest / "settings.json").read_text(encoding="utf-8")))
            for base in HOOK_BASENAMES:
                self.assertEqual(counts2.get(base), 1, f"{base} duplicated after second run")


if __name__ == "__main__":
    unittest.main(verbosity=2)
