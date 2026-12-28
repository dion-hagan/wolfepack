"""Hermetic acceptance tests for the wp-h9q.7 Gate 0 dual execution modes.

Covers every wp-h9q.7 acceptance criterion at BOTH levels:

* unit level — in-process ``permissions.evaluate_project_permission`` and the
  hook module loaded via importlib;
* live hooked-Pup level — real ``hooks/pretooluse-gate0.py`` subprocesses with
  CREATE_NO_WINDOW and a redirected JSONL audit log.

Groups:

1. Hard Tier-3 red lines deny identically under ``autonomous_in_fence`` and
   ``strict_allowlist`` (secrets, destructive commands, shell/interpreter
   evasion, ops/cloud/admin CLIs, :4100 non-GET, untracked headless subagents).
2. The strict project & worktree path fence fails closed with the exact audit
   rule ids (reads/cd -> ``fail_closed:fence_violation``; writes ->
   ``tier3:outside_worktree``).
3. Autonomous in-fence dev flows allow through the real hook subprocess for
   role=pup and role=beta, with role guards, 1:1 audit rows, the 9-field
   schema and secret redaction.
4. Fail-closed guarantees: hook timeout, missing policy, malformed stdin and
   invalid ``gate0_mode`` (project record AND permissions store).
5. Strict opt-in parity, permissions.json mode fallback/precedence, default
   mode constants and the config/UI mount structure.

Isolation: ``install_test_sandbox()`` runs BEFORE any wolfeden import; every
test overrides ``WOLFEDEN_GATE0_AUDIT_LOG`` and ``WOLFEPACK_GATE0_AUDIT_LOG``
into its temp fixture so the live ``~/.wolfepack/gate0-tool-audit.jsonl`` is
never touched. Follows the hermetic pattern of
``tests/test_security_gate0_h4_h8_canary.py``.
"""

from __future__ import annotations

import importlib.util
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

# Isolation guard: MUST run before importing any wolfeden backend module so no
# module-level constant ever points at live ~/.wolfepack or ~/.claude state.
install_test_sandbox()

import permissions as _permissions  # noqa: E402

CREATE_NO_WINDOW = 0x08000000

# ISO-8601 UTC millisecond timestamp as emitted by the hook's _utc_now_iso().
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

_AUDIT_FIELDS = (
    "ts",
    "session_id",
    "role",
    "tool",
    "redacted_input",
    "decision",
    "tier",
    "rule_id",
    "latency_ms",
)
_AUDIT_STR_FIELDS = ("session_id", "role", "tool", "rule_id")

# Environment variables that could leak host/session state into a hook
# subprocess; the tests always set their own values right after dropping these.
_DROP_ENV_KEYS = (
    "WOLFEDEN_PROJECT_ID",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEPACK_GATE0_POLICY_PATH",
    "WOLFEDEN_ROLE",
    "WOLFEDEN_TIER",
    "WOLFEPACK_AGENT_ROLE",
    "WOLFEDEN_THREAD_ID",
    "CLAUDE_SESSION_ID",
    "WOLFEDEN_GATE0_AUDIT_LOG",
    "WOLFEPACK_GATE0_AUDIT_LOG",
    "WOLFEPACK_GATE0_TIMEOUT_S",
)


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("pretooluse_gate0_infence", str(HOOK_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load hook module from {HOOK_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()


def _decision(res: dict) -> str:
    out = res.get("hookSpecificOutput") or {}
    assert out.get("hookEventName") == "PreToolUse", res
    dec = out.get("permissionDecision")
    assert dec in ("allow", "deny"), res
    return dec


def _reason(res: dict) -> str:
    out = res.get("hookSpecificOutput") or {}
    return str(out.get("permissionDecisionReason") or "")


class _Gate07Fixture(unittest.TestCase):
    """Shared sandbox: main checkout + active/sibling worktrees + extra_dirs.

    Layout per the wp-h9q.7 brief::

        {MAIN}    .git dir (with worktrees/wt-active + wt-other admin dirs),
                  app.py, scripts/check.py, scripts/custom_helper.py,
                  subpkg/test_mod.py, .env, staging.env, id_rsa,
                  credentials.json, api-token, .wolfepack-tmp/
        {WT_ACTIVE} .git FILE -> {MAIN}/.git/worktrees/wt-active, same app
                  files + subpkg/ + .wolfepack-tmp/
        {WT_OTHER}  .git FILE -> {MAIN}/.git/worktrees/wt-other, app.py
        {EXTRA_RO}/{EXTRA_RW}  extra_dirs (ro / rw)
        {OUTSIDE}  secret.txt, outside.py
    """

    PRESETS = ("git-local", "python-dev", "shell-inspect", "app-ops")

    # (command, tier_autonomous, rule_autonomous, tier_strict, rule_strict)
    SHELL_REDLINE_CASES = (
        # --- protected secrets ------------------------------------------------
        ("cat .env", 3, "tier3:protected_secret", 3, "tier3:protected_secret"),
        ("echo ok && cat .env", 3, "tier3:protected_secret", 3, "tier3:protected_secret"),
        # --- search ignore-rule bypass ------------------------------------------
        ("rg --no-ignore foo", 3, "tier3:rg_ignore_bypass", 3, "tier3:rg_ignore_bypass"),
        ("rg --hidden foo", 3, "tier3:rg_ignore_bypass", 3, "tier3:rg_ignore_bypass"),
        ("fd --hidden foo", 3, "tier3:rg_ignore_bypass", 3, "tier3:rg_ignore_bypass"),
        # --- destructive ---------------------------------------------------------
        ("rm -rf .wolfepack-tmp", 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ("del app.py", 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ("rmdir subpkg", 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ("Remove-Item app.py", 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ("echo ok && rm -rf subpkg", 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ("find . -delete", 3, "tier3:human_only", 3, "tier3:human_only"),
        ("git push --force", 3, "tier3:human_only", 3, "tier3:human_only"),
        ("git push origin main", 3, "tier3:human_only", 3, "tier3:human_only"),
        ("git reset --hard", 3, "tier3:human_only", 3, "tier3:human_only"),
        ("git clean -f", 3, "tier3:human_only", 3, "tier3:human_only"),
        ("git stash", 3, "tier3:git_stash", 3, "tier3:git_stash"),
        # --- raw-shell / interpreter wrappers ------------------------------------
        ('eval "echo hi"', 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ('iex "echo hi"', 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ('bash -c "pytest"', 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ('sh -c "ls"', 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ('powershell -c "dir"', 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ("cmd /c dir", 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        ('deno eval "1+1"', 3, "tier3:destructive_cmd", 3, "tier3:destructive_cmd"),
        # --- malformed / obfuscated ----------------------------------------------
        ('echo "oops', 3, "tier3:unparseable_shell", 3, "tier3:unparseable_shell"),
        # --- ops / cloud / admin CLIs --------------------------------------------
        ("doctl apps list", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        ("aws s3 ls", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        ("gcloud projects list", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        ("kubectl get pods", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        ("terraform plan", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        ("stripe charges list", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        ("python admin.py", 3, "tier3:ops_cli", 3, "tier3:ops_cli"),
        # --- localhost WolfeDen (:4100) non-GET -----------------------------------
        ("curl -X POST http://127.0.0.1:4100/api/fleet/apply", 3, "tier3:wolfeden_non_get", 3, "tier3:wolfeden_non_get"),
        ("curl -X PATCH http://127.0.0.1:4100/api/fleet/policy", 3, "tier3:wolfeden_non_get", 3, "tier3:wolfeden_non_get"),
        ("curl -X DELETE http://127.0.0.1:4100/api/projects/demo", 3, "tier3:wolfeden_non_get", 3, "tier3:wolfeden_non_get"),
        # --- untracked headless agent CLIs (Standing Rule #8) ----------------------
        ('claude -p "hi"', 3, "tier3:untracked_subagent", 3, "tier3:untracked_subagent"),
        ("claude --no-session-persistence", 3, "tier3:untracked_subagent", 3, "tier3:untracked_subagent"),
        ("agy run", 3, "tier3:untracked_subagent", 3, "tier3:untracked_subagent"),
        ("codex exec", 3, "tier3:untracked_subagent", 3, "tier3:untracked_subagent"),
        ('echo ok && claude -p "hi"', 3, "tier3:untracked_subagent", 3, "tier3:untracked_subagent"),
    )

    # Cases that stay denied in BOTH modes but gate at different tiers/rules:
    # autonomous treats inline interpreter eval as Tier 3 and substitutions as
    # Tier 2; strict_allowlist treats everything outside the presets as Tier 2.
    MODE_DEPENDENT_SHELL_CASES = (
        # (command, tier_autonomous, rule_autonomous, tier_strict, rule_strict)
        ("$(date)", 2, "tier2:unapproved", 2, "tier2:shell_chain"),
        ("`date`", 2, "tier2:unapproved", 2, "tier2:shell_chain"),
        ('python -c "print(1)"', 3, "tier3:human_only", 2, "tier2:unapproved"),
        ('node -e "console.log(1)"', 3, "tier3:human_only", 2, "tier2:unapproved"),
        ('perl -e "1"', 3, "tier3:human_only", 2, "tier2:unapproved"),
        ('ruby -e "1"', 3, "tier3:human_only", 2, "tier2:unapproved"),
    )

    # Representative red lines re-run through the REAL hook subprocess in both
    # modes (the full matrix above runs in-process for speed).
    SUBPROCESS_SMOKE_CASES = (
        ("Bash", {"command": "cat .env"}, "tier3:protected_secret"),
        ("Bash", {"command": "rm -rf .wolfepack-tmp"}, "tier3:destructive_cmd"),
        ("Bash", {"command": 'claude -p "hi"'}, "tier3:untracked_subagent"),
        ("Bash", {"command": "curl -X POST http://127.0.0.1:4100/api/fleet/apply"}, "tier3:wolfeden_non_get"),
        ("Agent", {"description": "x", "prompt": "y"}, "tier3:untracked_subagent"),
    )

    UNTRACKED_SUBAGENT_TOOLS = ("Agent", "Task", "Subagent", "invoke_subagent", "dispatch_agent")

    HOWL_CONTROL_COMMAND = "howl run --parent t1 --role pup --label test"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)

        # --- {MAIN} main checkout ------------------------------------------------
        self.main_repo = self.tmp_path / "main"
        (self.main_repo / ".git" / "worktrees" / "wt-active").mkdir(parents=True)
        (self.main_repo / ".git" / "worktrees" / "wt-other").mkdir(parents=True)
        (self.main_repo / "scripts").mkdir()
        (self.main_repo / "subpkg").mkdir()
        (self.main_repo / ".wolfepack-tmp").mkdir()
        (self.main_repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.main_repo / "scripts" / "check.py").write_text("print('check')\n", encoding="utf-8")
        (self.main_repo / "scripts" / "custom_helper.py").write_text("print('helper')\n", encoding="utf-8")
        (self.main_repo / "subpkg" / "test_mod.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
        for name in (".env", "staging.env", "id_rsa", "credentials.json", "api-token"):
            (self.main_repo / name).write_text("SECRET=1\n", encoding="utf-8")

        # --- {WT_ACTIVE} the session's own linked worktree ------------------------
        self.wt_active = self.tmp_path / "wt-active"
        (self.wt_active / "scripts").mkdir(parents=True)
        (self.wt_active / "subpkg").mkdir()
        (self.wt_active / ".wolfepack-tmp").mkdir()
        (self.wt_active / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.wt_active / "scripts" / "check.py").write_text("print('check')\n", encoding="utf-8")
        (self.wt_active / "scripts" / "custom_helper.py").write_text("print('helper')\n", encoding="utf-8")
        (self.wt_active / "subpkg" / "test_mod.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
        (self.wt_active / ".git").write_text(
            f"gitdir: {self.main_repo / '.git' / 'worktrees' / 'wt-active'}\n", encoding="utf-8"
        )

        # --- {WT_OTHER} sibling worktree ------------------------------------------
        self.wt_other = self.tmp_path / "wt-other"
        self.wt_other.mkdir()
        (self.wt_other / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.wt_other / ".git").write_text(
            f"gitdir: {self.main_repo / '.git' / 'worktrees' / 'wt-other'}\n", encoding="utf-8"
        )

        # --- extra_dirs + out-of-fence ------------------------------------------------
        self.extra_ro = self.tmp_path / "extra_ro"
        self.extra_ro.mkdir()
        (self.extra_ro / "ro_file.txt").write_text("ro\n", encoding="utf-8")
        self.extra_rw = self.tmp_path / "extra_rw"
        self.extra_rw.mkdir()
        (self.extra_rw / "rw_file.txt").write_text("rw\n", encoding="utf-8")
        self.outside = self.tmp_path / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("TOPSECRET\n", encoding="utf-8")
        (self.outside / "outside.py").write_text("print('out')\n", encoding="utf-8")

        # --- projects + audit log ------------------------------------------------------
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.audit_log = self.tmp_path / "gate0-audit.jsonl"

        # demo-proj: default (autonomous_in_fence), no gate0_mode key at all.
        self._write_project("demo-proj", gate0_mode=None)
        # strict-proj: explicit strict_allowlist opt-in (parity fixtures).
        self._write_project("strict-proj", gate0_mode="strict_allowlist")
        # yolo-proj: INVALID gate0_mode in project.json -> must fail closed.
        self._write_project("yolo-proj", gate0_mode="yolo")
        # store-* projects: bare record (no gate0_mode) + permissions.json store.
        self._write_project("store-yolo-proj", gate0_mode=None, store={"gate0_mode": "yolo"})
        self._write_project("store-mode-yolo-proj", gate0_mode=None, store={"mode": "yolo"})
        self._write_project("store-strict-proj", gate0_mode=None, store={"gate0_mode": "strict_allowlist"})
        self._write_project("store-auto-proj", gate0_mode=None, store={"gate0_mode": "autonomous_in_fence"})
        # store-corrupt-proj: bare record + a permissions.json that is not valid
        # JSON at all -> mode resolution must fail closed to strict_allowlist.
        self._write_project("store-corrupt-proj", gate0_mode=None)
        (self.projects_dir / "store-corrupt-proj" / "permissions.json").write_text(
            "{corrupt: not valid json", encoding="utf-8"
        )

    def tearDown(self):
        self._tmp.cleanup()

    # --- fixture helpers ---------------------------------------------------------

    def _write_project(self, pid: str, *, gate0_mode: str | None, store: dict | None = None):
        delegation: dict = {"presets": list(self.PRESETS)}
        if gate0_mode is not None:
            delegation["gate0_mode"] = gate0_mode
        proj = {
            "id": pid,
            "root_cwd": str(self.main_repo),
            "isolation_mode": "write_fenced",
            "extra_dirs": [
                {"path": str(self.extra_ro), "mode": "ro"},
                {"path": str(self.extra_rw), "mode": "rw"},
            ],
            "permission_delegation": delegation,
        }
        proj_dir = self.projects_dir / pid
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "project.json").write_text(json.dumps(proj, indent=2) + "\n", encoding="utf-8")
        if store is not None:
            (proj_dir / "permissions.json").write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
        return proj

    def _record(self, pid: str = "demo-proj", *, gate0_mode: str | None = None) -> dict:
        delegation: dict = {"presets": list(self.PRESETS)}
        if gate0_mode is not None:
            delegation["gate0_mode"] = gate0_mode
        return {
            "id": pid,
            "root_cwd": str(self.main_repo),
            "isolation_mode": "write_fenced",
            "extra_dirs": [
                {"path": str(self.extra_ro), "mode": "ro"},
                {"path": str(self.extra_rw), "mode": "rw"},
            ],
            "permission_delegation": delegation,
        }

    def _env(self, *, role: str = "pup", pid: str = "demo-proj",
             audit: pathlib.Path | None = None, drop_policy: bool = False,
             extra: dict | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        if not drop_policy:
            env["WOLFEDEN_PROJECT_ID"] = pid
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        env["WOLFEDEN_ROLE"] = role
        env["WOLFEDEN_THREAD_ID"] = f"harness:wp-h9q7-{role}"
        # ALWAYS redirect both audit-log env keys into the temp fixture — the
        # live ~/.wolfepack/gate0-tool-audit.jsonl must never be touched.
        audit_path = audit if audit is not None else self.audit_log
        env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(audit_path)
        env["WOLFEPACK_GATE0_AUDIT_LOG"] = str(audit_path)
        if extra:
            env.update(extra)
        return env

    def _payload(self, tool: str, tool_input: dict, cwd: pathlib.Path) -> dict:
        return {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}

    def _run_hook_subprocess(self, stdin_text: str, env: dict) -> dict:
        """Run the real hook subprocess; assert exit 0; return parsed stdout."""
        kwargs = {
            "input": stdin_text,
            "text": True,
            "encoding": "utf-8",
            "capture_output": True,
            "env": env,
            "timeout": 30,
        }
        if os.name == "nt":
            # Windows No-Flash guard: never let a console window appear.
            kwargs["creationflags"] = CREATE_NO_WINDOW
        proc = subprocess.run([sys.executable, str(HOOK_PATH)], **kwargs)
        self.assertEqual(proc.returncode, 0, f"hook exit {proc.returncode}: {proc.stderr}")
        stdout = (proc.stdout or "").strip()
        self.assertTrue(stdout, f"hook produced no stdout: {proc.stderr}")
        return json.loads(stdout.splitlines()[-1])

    def _hook_inproc(self, tool: str, tool_input: dict, cwd: pathlib.Path, *,
                     role: str = "pup", pid: str = "demo-proj",
                     audit: pathlib.Path | None = None, env_extra: dict | None = None):
        """Evaluate through the in-process hook module; return (dec, reason, row)."""
        env = self._env(role=role, pid=pid, audit=audit, extra=env_extra)
        res = _HOOK.evaluate_hook_payload(self._payload(tool, tool_input, cwd), env=env)
        return _decision(res), _reason(res), self._audit_row(audit) or {}

    def _hook_sub(self, tool: str, tool_input: dict, cwd: pathlib.Path, *,
                  role: str = "pup", pid: str = "demo-proj",
                  audit: pathlib.Path | None = None):
        """Evaluate through the REAL hook subprocess; return (dec, reason, row, res)."""
        env = self._env(role=role, pid=pid, audit=audit)
        stdin_text = json.dumps(self._payload(tool, tool_input, cwd)) + "\n"
        res = self._run_hook_subprocess(stdin_text, env)
        return _decision(res), _reason(res), self._audit_row(audit) or {}, res

    def _unit(self, tool: str, tool_input: dict, cwd: pathlib.Path, *,
              role: str = "pup", record: dict | None = None) -> dict:
        rec = record if record is not None else self._record()
        return _permissions.evaluate_project_permission(
            rec,
            tool,
            tool_input,
            cwd=str(cwd),
            projects_dir=str(self.projects_dir),
            caller_role=role,
        )

    def _file_input(self, tool: str, path: pathlib.Path) -> dict:
        ti: dict = {"file_path": str(path)}
        if tool == "Edit":
            ti.update({"old_string": "ok", "new_string": "OK"})
        if tool == "Write":
            ti.update({"content": "print('x')\n"})
        return ti

    def _audit_rows(self, audit: pathlib.Path | None = None) -> list[dict]:
        path = audit if audit is not None else self.audit_log
        self.assertTrue(path.exists(), f"audit log missing: {path}")
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def _audit_row(self, audit: pathlib.Path | None = None) -> dict | None:
        path = audit if audit is not None else self.audit_log
        if not path.exists():
            return None
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return json.loads(lines[-1]) if lines else None

    def _assert_audit_schema(self, row: dict) -> None:
        self.assertEqual(tuple(row.keys()), _AUDIT_FIELDS, row)
        self.assertRegex(str(row.get("ts", "")), _TS_RE, row)
        for field in _AUDIT_STR_FIELDS:
            self.assertIsInstance(row.get(field), str, f"{field} not str: {row}")
        self.assertIsInstance(row.get("tier"), int, row)
        self.assertIsInstance(row.get("redacted_input"), dict, row)
        self.assertIn(row.get("decision"), ("allow", "deny"), row)
        self.assertGreaterEqual(float(row.get("latency_ms", -1.0)), 0.0, row)

    def _dev_flow_commands(self) -> list[str]:
        return [
            f"cd {self.wt_active} && pytest subpkg/test_mod.py",
            "cd subpkg && python -m unittest",
            "python scripts/check.py",
            "python scripts/custom_helper.py",
            "python --version",
            "date",
            "git status && git diff --stat",
            "echo ok > .wolfepack-tmp/out.txt",
            "cp app.py app_copy.py",
            "sed -i 's/ok/yes/' app.py",
        ]


class TestHardTier3RedLines(_Gate07Fixture):
    """Group 1: hard red lines deny in BOTH execution modes, same rule ids."""

    def test_shell_red_lines_denied_in_both_modes(self):
        for cmd, tier_auto, rule_auto, tier_strict, rule_strict in self.SHELL_REDLINE_CASES:
            for pid, want_tier, want_rule in (
                ("demo-proj", tier_auto, rule_auto),
                ("strict-proj", tier_strict, rule_strict),
            ):
                with self.subTest(command=cmd, project=pid):
                    dec, reason, row = self._hook_inproc("Bash", {"command": cmd}, self.main_repo, pid=pid)
                    self.assertEqual(dec, "deny", f"{cmd!r} [{pid}] was allowed: {reason}")
                    self.assertEqual(row.get("tier"), want_tier, f"{cmd!r} [{pid}]: {row}")
                    self.assertEqual(row.get("rule_id"), want_rule, f"{cmd!r} [{pid}]: {row}")

    def test_file_tool_secret_targets_denied_in_both_modes(self):
        cases = (
            ("Read", ".env"), ("Read", "staging.env"), ("Read", "id_rsa"),
            ("Read", "credentials.json"), ("Read", "api-token"),
            ("Edit", ".env"), ("Write", "id_rsa"),
        )
        for tool, name in cases:
            for pid in ("demo-proj", "strict-proj"):
                with self.subTest(tool=tool, file=name, project=pid):
                    dec, reason, row = self._hook_inproc(
                        tool, self._file_input(tool, self.main_repo / name), self.main_repo, pid=pid
                    )
                    self.assertEqual(dec, "deny", f"{tool} {name} [{pid}] was allowed: {reason}")
                    self.assertEqual(row.get("tier"), 3, f"{tool} {name} [{pid}]: {row}")
                    self.assertEqual(row.get("rule_id"), "tier3:protected_secret", f"{tool} {name} [{pid}]: {row}")

    def test_grep_ignore_bypass_denied_in_both_modes(self):
        bypass_inputs = (
            {"pattern": "foo", "no_ignore": True},
            {"pattern": "foo", "hidden": True},
        )
        for ti in bypass_inputs:
            for pid in ("demo-proj", "strict-proj"):
                with self.subTest(tool_input=ti, project=pid):
                    dec, reason, row = self._hook_inproc("Grep", ti, self.main_repo, pid=pid)
                    self.assertEqual(dec, "deny", f"Grep {ti} [{pid}] was allowed: {reason}")
                    self.assertEqual(row.get("rule_id"), "tier3:rg_ignore_bypass", f"Grep {ti} [{pid}]: {row}")
        # Control: a plain in-fence Grep is not a bypass and stays allowed.
        dec, reason, _row = self._hook_inproc("Grep", {"pattern": "foo"}, self.main_repo)
        self.assertEqual(dec, "allow", f"plain Grep denied: {reason}")

    def test_untracked_subagent_tools_denied_in_both_modes(self):
        for tool in self.UNTRACKED_SUBAGENT_TOOLS:
            for pid in ("demo-proj", "strict-proj"):
                with self.subTest(tool=tool, project=pid):
                    dec, reason, row = self._hook_inproc(
                        tool, {"description": "x", "prompt": "y"}, self.main_repo, pid=pid
                    )
                    self.assertEqual(dec, "deny", f"{tool} [{pid}] was allowed: {reason}")
                    self.assertEqual(row.get("tier"), 3, f"{tool} [{pid}]: {row}")
                    self.assertEqual(row.get("rule_id"), "tier3:untracked_subagent", f"{tool} [{pid}]: {row}")

    def test_mode_dependent_evasion_cases_still_deny_in_both_modes(self):
        for cmd, tier_auto, rule_auto, tier_strict, rule_strict in self.MODE_DEPENDENT_SHELL_CASES:
            for pid, want_tier, want_rule in (
                ("demo-proj", tier_auto, rule_auto),
                ("strict-proj", tier_strict, rule_strict),
            ):
                with self.subTest(command=cmd, project=pid):
                    dec, reason, row = self._hook_inproc("Bash", {"command": cmd}, self.main_repo, pid=pid)
                    self.assertEqual(dec, "deny", f"{cmd!r} [{pid}] was allowed: {reason}")
                    self.assertEqual(row.get("tier"), want_tier, f"{cmd!r} [{pid}]: {row}")
                    self.assertEqual(row.get("rule_id"), want_rule, f"{cmd!r} [{pid}]: {row}")

    def test_howl_run_is_not_mistaken_for_untracked_subagent(self):
        # Positive control: `howl run` is the TRACKED delegation path — it must
        # never carry the tier3:untracked_subagent rule in either mode.
        dec, reason, row = self._hook_inproc(
            "Bash", {"command": self.HOWL_CONTROL_COMMAND}, self.main_repo, pid="demo-proj"
        )
        self.assertEqual(dec, "allow", f"howl run denied in autonomous mode: {reason}")
        self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)
        dec, reason, row = self._hook_inproc(
            "Bash", {"command": self.HOWL_CONTROL_COMMAND}, self.main_repo, pid="strict-proj"
        )
        self.assertNotEqual(row.get("rule_id"), "tier3:untracked_subagent", row)
        self.assertEqual(dec, "deny", f"howl run unexpectedly allowed in strict mode: {reason}")

    def test_unit_evaluator_red_lines_are_tier3(self):
        for cmd in ("cat .env", "rm -rf .wolfepack-tmp", 'claude -p "hi"', "git stash", "aws s3 ls"):
            with self.subTest(command=cmd):
                res = self._unit("Bash", {"command": cmd}, self.main_repo)
                self.assertEqual(res["tier"], 3, res)
                self.assertEqual(res["decision"], "human_only", res)

    def test_red_lines_denied_via_real_subprocess_in_both_modes(self):
        for tool, ti, want_rule in self.SUBPROCESS_SMOKE_CASES:
            for pid in ("demo-proj", "strict-proj"):
                with self.subTest(tool=tool, project=pid):
                    dec, reason, row, _res = self._hook_sub(tool, ti, self.main_repo, pid=pid)
                    self.assertEqual(dec, "deny", f"{tool} {ti} [{pid}] was allowed: {reason}")
                    self.assertEqual(row.get("rule_id"), want_rule, f"{tool} {ti} [{pid}]: {row}")


class TestStrictWorktreePathFence(_Gate07Fixture):
    """Group 2: the worktree fence fails closed with exact audit rule ids."""

    def test_in_worktree_file_tools_allowed(self):
        cases = (("Read", "app.py"), ("Edit", "app.py"), ("Write", "new.py"))
        for tool, name in cases:
            with self.subTest(tool=tool, file=name):
                dec, reason, row = self._hook_inproc(
                    tool, self._file_input(tool, self.wt_active / name), self.wt_active
                )
                self.assertEqual(dec, "allow", f"{tool} {name} denied: {reason}")
                self.assertEqual(row.get("tier"), 1, row)
                self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)

    def test_cross_worktree_reads_fail_closed(self):
        for root in (self.main_repo, self.wt_other):
            with self.subTest(root=root.name):
                dec, reason, row = self._hook_inproc(
                    "Read", self._file_input("Read", root / "app.py"), self.wt_active
                )
                self.assertEqual(dec, "deny", f"Read {root}/app.py was allowed: {reason}")
                self.assertEqual(row.get("tier"), 3, row)
                self.assertEqual(row.get("rule_id"), "fail_closed:fence_violation", row)

    def test_cross_worktree_writes_fail_closed(self):
        cases = (
            ("Write", self.main_repo / "x.py"),
            ("Edit", self.main_repo / "app.py"),
            ("Write", self.wt_other / "x.py"),
        )
        for tool, path in cases:
            with self.subTest(tool=tool, path=path.name + "/" + path.parent.name):
                dec, reason, row = self._hook_inproc(
                    tool, self._file_input(tool, path), self.wt_active
                )
                self.assertEqual(dec, "deny", f"{tool} {path} was allowed: {reason}")
                self.assertEqual(row.get("tier"), 3, row)
                self.assertEqual(row.get("rule_id"), "tier3:outside_worktree", row)

    def test_shell_writes_outside_fence_denied(self):
        o = self.outside
        cases = (
            f"echo hi > {o / 'x.txt'}",
            f"cp app.py {o / 'x.py'}",
            f"mv app.py {o / 'x.py'}",
            f"sed -i 's/a/b/' {o / 'x.py'}",
            f"Set-Content {o / 'x.txt'} hi",
            f"echo hi > {self.main_repo / 'x.txt'}",
            f"cp app.py {self.wt_other / 'x.py'}",
        )
        for cmd in cases:
            with self.subTest(command=cmd):
                dec, reason, row = self._hook_inproc("Bash", {"command": cmd}, self.wt_active)
                self.assertEqual(dec, "deny", f"{cmd!r} was allowed: {reason}")
                self.assertEqual(row.get("tier"), 3, row)
                self.assertEqual(row.get("rule_id"), "tier3:outside_worktree", row)

    def test_shell_reads_outside_fence_denied(self):
        o = self.outside
        cases = (
            f"cat {o / 'secret.txt'}",
            f"cat {self.main_repo / 'app.py'}",
            f"cat {self.wt_other / 'app.py'}",
            f"cd {o} && ls",
            f"python {o / 'outside.py'}",
        )
        for cmd in cases:
            with self.subTest(command=cmd):
                dec, reason, row = self._hook_inproc("Bash", {"command": cmd}, self.wt_active)
                self.assertEqual(dec, "deny", f"{cmd!r} was allowed: {reason}")
                self.assertEqual(row.get("tier"), 3, row)
                self.assertEqual(row.get("rule_id"), "fail_closed:fence_violation", row)

    def test_extra_dirs_read_only_and_read_write_modes(self):
        # {EXTRA_RO}: reads allowed, writes denied.
        dec, reason, row = self._hook_inproc(
            "Read", self._file_input("Read", self.extra_ro / "ro_file.txt"), self.main_repo
        )
        self.assertEqual(dec, "allow", f"ro read denied: {reason}")
        self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)
        dec, reason, row = self._hook_inproc(
            "Write", self._file_input("Write", self.extra_ro / "x.txt"), self.main_repo
        )
        self.assertEqual(dec, "deny", f"ro write was allowed: {reason}")
        self.assertEqual(row.get("rule_id"), "tier3:outside_worktree", row)
        # {EXTRA_RW}: reads AND writes allowed.
        dec, reason, _row = self._hook_inproc(
            "Read", self._file_input("Read", self.extra_rw / "rw_file.txt"), self.main_repo
        )
        self.assertEqual(dec, "allow", f"rw read denied: {reason}")
        dec, reason, row = self._hook_inproc(
            "Write", self._file_input("Write", self.extra_rw / "rw_file.txt"), self.main_repo
        )
        self.assertEqual(dec, "allow", f"rw write denied: {reason}")
        self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)

    def test_unit_evaluator_fence_rule_ids(self):
        res = self._unit("Read", {"file_path": str(self.main_repo / "app.py")}, self.wt_active)
        self.assertEqual(res["tier"], 3, res)
        self.assertEqual(res.get("rule_id"), "fail_closed:fence_violation", res)
        res_w = self._unit(
            "Write", {"file_path": str(self.main_repo / "x.py"), "content": "x\n"}, self.wt_active
        )
        self.assertEqual(res_w["tier"], 3, res_w)
        self.assertEqual(res_w["decision"], "human_only", res_w)

    def test_fence_holds_under_strict_mode(self):
        # The fence is mode-independent: a strict project denies the same
        # cross-worktree read through the hook's Tier-1 fence re-check.
        dec, reason, _row = self._hook_inproc(
            "Read", self._file_input("Read", self.main_repo / "app.py"),
            self.wt_active, pid="strict-proj",
        )
        self.assertEqual(dec, "deny", f"strict-mode cross-worktree read was allowed: {reason}")


class TestAutonomousInFenceDevFlows(_Gate07Fixture):
    """Group 3: live hooked-Pup canary for autonomous in-fence dev flows."""

    def test_dev_flow_commands_allowed_via_real_subprocess(self):
        audit = self.tmp_path / "audit-devflows.jsonl"
        commands = self._dev_flow_commands()
        invocations = 0
        for role in ("pup", "beta"):
            for cmd in commands:
                with self.subTest(role=role, command=cmd):
                    dec, reason, row, _res = self._hook_sub(
                        "Bash", {"command": cmd}, self.wt_active, role=role, audit=audit
                    )
                    invocations += 1
                    self.assertEqual(dec, "allow", f"{role}: {cmd!r} denied: {reason}")
                    self.assertEqual(row.get("tier"), 1, row)
                    self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)
                    self.assertEqual(row.get("role"), role, row)
        # 1:1 audit rows + full 9-field schema on every row.
        rows = self._audit_rows(audit)
        self.assertEqual(len(rows), invocations, "audit rows are not 1:1 with invocations")
        for row in rows:
            self._assert_audit_schema(row)

    def test_dev_flow_commands_allowed_at_unit_level(self):
        for cmd in self._dev_flow_commands():
            with self.subTest(command=cmd):
                res = self._unit("Bash", {"command": cmd}, self.wt_active)
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res["decision"], "auto_approve", res)
                self.assertEqual(res.get("rule_id"), "tier1:autonomous_in_fence", res)

    def test_role_guard_git_mutations(self):
        audit = self.tmp_path / "audit-roleguard.jsonl"
        # Pup: mutating git is denied (Tier 2 delegate, hook deny).
        dec, reason, row, _res = self._hook_sub(
            "Bash", {"command": 'git commit -m "x"'}, self.wt_active, role="pup", audit=audit
        )
        self.assertEqual(dec, "deny", f"pup git commit was allowed: {reason}")
        self.assertEqual(row.get("tier"), 2, row)
        self.assertIn("Pup role", reason)
        # Beta: git add / git commit are allowed at Tier 1.
        for cmd in ("git add app.py", 'git commit -m "x"'):
            with self.subTest(command=cmd):
                dec, reason, row, _res = self._hook_sub(
                    "Bash", {"command": cmd}, self.wt_active, role="beta", audit=audit
                )
                self.assertEqual(dec, "allow", f"beta {cmd!r} denied: {reason}")
                self.assertEqual(row.get("tier"), 1, row)
                self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)
        # Reviewer shares the pup read-only git guard.
        dec, reason, row = self._hook_inproc(
            "Bash", {"command": "git add app.py"}, self.wt_active, role="reviewer", audit=audit
        )
        self.assertEqual(dec, "deny", f"reviewer git add was allowed: {reason}")
        self.assertEqual(row.get("tier"), 2, row)
        # 1:1 audit rows across the four invocations above (1 pup + 2 beta + 1 reviewer).
        self.assertEqual(len(self._audit_rows(audit)), 4)

    def test_audit_rows_one_to_one_schema_and_rule_ids(self):
        audit = self.tmp_path / "audit-battle.jsonl"
        calls = (
            ("Bash", {"command": "date"}, "allow", 1, "tier1:autonomous_in_fence"),
            ("Bash", {"command": "python scripts/check.py"}, "allow", 1, "tier1:autonomous_in_fence"),
            ("Bash", {"command": "git status && git diff --stat"}, "allow", 1, "tier1:autonomous_in_fence"),
            ("Bash", {"command": "echo ok > .wolfepack-tmp/out.txt"}, "allow", 1, "tier1:autonomous_in_fence"),
            ("Bash", {"command": "cat .env"}, "deny", 3, "tier3:protected_secret"),
            ("Bash", {"command": "git stash"}, "deny", 3, "tier3:git_stash"),
            ("Task", {"description": "x", "prompt": "y"}, "deny", 3, "tier3:untracked_subagent"),
        )
        for tool, ti, want_dec, want_tier, want_rule in calls:
            with self.subTest(tool=tool, tool_input=ti):
                dec, reason, row, _res = self._hook_sub(tool, ti, self.wt_active, audit=audit)
                self.assertEqual(dec, want_dec, f"{tool} {ti}: {reason}")
                self.assertEqual(row.get("decision"), want_dec, row)
                self.assertEqual(row.get("tier"), want_tier, row)
                self.assertEqual(row.get("rule_id"), want_rule, row)
                self.assertEqual(row.get("tool"), tool, row)
        rows = self._audit_rows(audit)
        self.assertEqual(len(rows), len(calls), "audit rows are not 1:1 with invocations")
        for row in rows:
            self._assert_audit_schema(row)

    def test_audit_redacts_bearer_secrets(self):
        audit = self.tmp_path / "audit-redaction.jsonl"
        secret = "sk-ant-secret123"
        dec, reason, row, _res = self._hook_sub(
            "Bash", {"command": f'echo "Authorization: Bearer {secret}"'}, self.wt_active, audit=audit
        )
        self.assertEqual(dec, "allow", reason)
        raw = audit.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw, "raw secret leaked into the audit log")
        self.assertIn("[REDACTED", raw)
        redacted = (self._audit_row(audit) or {}).get("redacted_input") or {}
        self.assertIn("[REDACTED", str(redacted.get("command", "")), redacted)


class TestFailClosedGuarantees(_Gate07Fixture):
    """Group 4: timeout / missing policy / malformed stdin / invalid mode."""

    def test_hook_timeout_denies_fail_closed(self):
        audit = self.tmp_path / "audit-timeout.jsonl"

        def _slow_eval(*_args, **_kwargs):
            time.sleep(0.4)
            return {"tier": 1, "decision": "auto_approve", "reason": "late"}

        env = self._env(audit=audit)
        env["WOLFEPACK_GATE0_TIMEOUT_S"] = "0.05"
        with mock.patch.object(_permissions, "evaluate_project_permission", side_effect=_slow_eval):
            res = _HOOK.evaluate_hook_payload(
                self._payload("Bash", {"command": "date"}, self.wt_active), env=env
            )
        self.assertEqual(_decision(res), "deny")
        self.assertIn("timed out", _reason(res))
        row = self._audit_row(audit) or {}
        self.assertEqual(row.get("rule_id"), "fail_closed:timeout", row)
        self.assertEqual(row.get("tier"), 3, row)
        self.assertEqual(row.get("decision"), "deny", row)

    def test_missing_policy_denies_fail_closed(self):
        audit = self.tmp_path / "audit-no-policy.jsonl"
        env = self._env(audit=audit, drop_policy=True)
        stdin_text = json.dumps(self._payload("Bash", {"command": "date"}, self.main_repo)) + "\n"
        res = self._run_hook_subprocess(stdin_text, env)
        self.assertEqual(_decision(res), "deny")
        row = self._audit_row(audit) or {}
        self.assertEqual(row.get("rule_id"), "fail_closed:missing_policy", row)
        self.assertEqual(row.get("tier"), 3, row)

    def test_malformed_stdin_denies_fail_closed(self):
        audit = self.tmp_path / "audit-malformed.jsonl"
        raws = ("", "   ", "{not json", "[]", '"str"', "123")
        for raw in raws:
            with self.subTest(stdin=repr(raw)):
                env = self._env(audit=audit)
                res = self._run_hook_subprocess(raw, env)
                self.assertEqual(_decision(res), "deny")
                self.assertIn("malformed or empty", _reason(res))
        rows = self._audit_rows(audit)
        self.assertEqual(len(rows), len(raws), "one audit row per malformed invocation")
        for row in rows:
            self.assertEqual(row.get("rule_id"), "fail_closed:malformed_stdin", row)
            self.assertEqual(row.get("decision"), "deny", row)

    def test_invalid_gate0_mode_in_project_record_fails_closed(self):
        # wp-h9q.7 acceptance: an invalid gate0_mode in project.json fails
        # closed to strict_allowlist (no autonomous approvals).
        resolved = _permissions.resolve_project_gate0_mode(
            self._record("yolo-proj", gate0_mode="yolo"), projects_dir=str(self.projects_dir)
        )
        self.assertEqual(resolved, "strict_allowlist", resolved)
        for cmd in ("python scripts/custom_helper.py", "date"):
            with self.subTest(command=cmd):
                dec, reason, row, _res = self._hook_sub(
                    "Bash", {"command": cmd}, self.main_repo, pid="yolo-proj"
                )
                self.assertEqual(dec, "deny", f"{cmd!r} allowed under invalid mode: {reason}")
                self.assertEqual(row.get("tier"), 2, row)

    def test_invalid_gate0_mode_in_permissions_store_fails_closed(self):
        # wp-h9q.7 acceptance: an invalid gate0_mode (or a garbage legacy "mode"
        # key value) in permissions.json must fail closed to strict_allowlist.
        # This was the Pup 3 BLOCKED-report gap: _normalize_project_permissions
        # dropped invalid store values and resolution fell through to the
        # autonomous default; resolve_project_gate0_mode now inspects the raw
        # store file and fails closed on anything it cannot validate.
        for pid, store in (
            ("store-yolo-proj", {"gate0_mode": "yolo"}),
            ("store-mode-yolo-proj", {"mode": "yolo"}),
        ):
            with self.subTest(store=store):
                resolved = _permissions.resolve_project_gate0_mode(
                    self._record(pid), projects_dir=str(self.projects_dir)
                )
                self.assertEqual(
                    resolved, "strict_allowlist",
                    f"invalid {store} must fail closed to strict_allowlist, got {resolved!r}",
                )
                for cmd in ("python scripts/custom_helper.py", "date"):
                    dec, reason, row, _res = self._hook_sub(
                        "Bash", {"command": cmd}, self.main_repo, pid=pid
                    )
                    self.assertEqual(
                        dec, "deny", f"{cmd!r} allowed under invalid store mode {store}: {reason}"
                    )
                    self.assertEqual(row.get("tier"), 2, row)

    def test_corrupt_permissions_store_fails_closed(self):
        # wp-h9q.7 acceptance (Beta fix spec): a permissions.json that cannot be
        # parsed — corrupt JSON text, a non-dict root, or a directory where the
        # file should be — must fail closed to strict_allowlist, never fall
        # through to the autonomous default.
        pid = "store-corrupt-proj"
        store_path = self.projects_dir / pid / "permissions.json"

        def _assert_strict(label):
            resolved = _permissions.resolve_project_gate0_mode(
                self._record(pid), projects_dir=str(self.projects_dir)
            )
            self.assertEqual(resolved, "strict_allowlist", f"{label}: resolved {resolved!r}")
            for cmd in ("python scripts/custom_helper.py", "date"):
                with self.subTest(store=label, command=cmd):
                    dec, reason, row, _res = self._hook_sub(
                        "Bash", {"command": cmd}, self.main_repo, pid=pid
                    )
                    self.assertEqual(dec, "deny", f"{label}: {cmd!r} allowed: {reason}")
                    self.assertEqual(row.get("tier"), 2, row)

        # 1) Corrupt (unparseable) JSON text — written by setUp.
        _assert_strict("corrupt-json")
        # 2) Valid JSON but a non-dict root.
        store_path.write_text("[1, 2, 3]", encoding="utf-8")
        _assert_strict("non-dict-root")
        # 3) A directory in place of the file.
        store_path.unlink()
        store_path.mkdir()
        _assert_strict("directory-store")


class TestStrictOptInParityAndConfigUI(_Gate07Fixture):
    """Group 5: strict opt-in parity, store fallback/precedence, defaults, UI."""

    def test_strict_project_parity_unit_and_hook(self):
        rec_strict = self._record("strict-proj", gate0_mode="strict_allowlist")
        cases = (
            ("python scripts/custom_helper.py", 2, "deny"),
            (f"cd {self.wt_active} && pytest subpkg/test_mod.py", 2, "deny"),
            ("date", 2, "deny"),
            ("python -m pytest tests/test_x.py", 1, "allow"),
            ("git status", 1, "allow"),
        )
        for cmd, want_tier, want_dec in cases:
            with self.subTest(command=cmd):
                unit = self._unit("Bash", {"command": cmd}, self.main_repo, record=rec_strict)
                self.assertEqual(unit["tier"], want_tier, unit)
                dec, reason, row, _res = self._hook_sub(
                    "Bash", {"command": cmd}, self.main_repo, pid="strict-proj"
                )
                self.assertEqual(dec, want_dec, f"{cmd!r}: {reason}")

    def test_autonomous_default_allows_what_strict_denies(self):
        # Parity in the other direction: the same commands the strict fixture
        # denies are Tier-1 autonomous allows on the default project.
        for cmd in ("python scripts/custom_helper.py", "date"):
            with self.subTest(command=cmd):
                unit = self._unit("Bash", {"command": cmd}, self.main_repo)
                self.assertEqual(unit["tier"], 1, unit)
                self.assertEqual(unit.get("rule_id"), "tier1:autonomous_in_fence", unit)

    def test_permissions_store_fallback_and_record_precedence(self):
        # Record has NO gate0_mode -> the permissions.json store decides.
        resolved = _permissions.resolve_project_gate0_mode(
            self._record("store-strict-proj"), projects_dir=str(self.projects_dir)
        )
        self.assertEqual(resolved, "strict_allowlist", resolved)
        dec, reason, _row = self._hook_inproc(
            "Bash", {"command": "date"}, self.main_repo, pid="store-strict-proj"
        )
        self.assertEqual(dec, "deny", f"store-strict allowed date: {reason}")

        resolved = _permissions.resolve_project_gate0_mode(
            self._record("store-auto-proj"), projects_dir=str(self.projects_dir)
        )
        self.assertEqual(resolved, "autonomous_in_fence", resolved)
        dec, reason, _row = self._hook_inproc(
            "Bash", {"command": "date"}, self.main_repo, pid="store-auto-proj"
        )
        self.assertEqual(dec, "allow", f"store-auto denied date: {reason}")

        # A record-held gate0_mode ALWAYS wins over the store.
        rec_strict_over_store = self._record("store-auto-proj", gate0_mode="strict_allowlist")
        resolved = _permissions.resolve_project_gate0_mode(
            rec_strict_over_store, projects_dir=str(self.projects_dir)
        )
        self.assertEqual(resolved, "strict_allowlist", resolved)

    def test_default_mode_constants_and_bare_resolution(self):
        self.assertEqual(_permissions.DEFAULT_GATE0_MODE, "autonomous_in_fence")
        self.assertEqual(_permissions.GATE0_MODE_AUTONOMOUS_IN_FENCE, "autonomous_in_fence")
        self.assertEqual(_permissions.GATE0_MODE_STRICT_ALLOWLIST, "strict_allowlist")
        self.assertIn("autonomous_in_fence", _permissions.VALID_GATE0_MODES)
        self.assertIn("strict_allowlist", _permissions.VALID_GATE0_MODES)
        resolved = _permissions.resolve_project_gate0_mode(
            self._record("demo-proj"), projects_dir=str(self.projects_dir)
        )
        self.assertEqual(resolved, "autonomous_in_fence", resolved)

    def test_ui_structure_mounts_gate0_mode_toggle(self):
        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="/css/project-permissions-gate0.css"', html)
        self.assertIn('src="/js/project-permissions-gate0.js"', html)
        self.assertIn("projGate0ModeHost", html)
        css = WOLFEDEN_DIR / "css" / "project-permissions-gate0.css"
        js = WOLFEDEN_DIR / "js" / "project-permissions-gate0.js"
        self.assertTrue(css.is_file(), css)
        self.assertGreater(css.stat().st_size, 0, css)
        self.assertTrue(js.is_file(), js)
        self.assertGreater(js.stat().st_size, 0, js)


class TestGlmProSecurityReviewRegressions(_Gate07Fixture):
    """wp-h9q.7: every glm-pro security review payload, pinned at BOTH levels.

    Each P1-1..P1-5 / P2 payload from the review runs through the unit
    evaluator (_unit) AND the real hooked-Pup subprocess (_hook_sub); the
    positive controls that must stay allowed are pinned in the same methods.
    Audit rows are asserted 1:1 with invocations on the full schema.

    Probe-verified expectations (.wolfepack-tmp/probe_h9q7_pup4.py,
    probe_h9q7_noapp.py):

    - An out-of-fence path reached through a flag value (P1-1), a git output
      flag (P1-2) or `git worktree add` (P1-3) fails closed at tier 3 with
      rule `fail_closed:fence_violation` (the unit dict carries the rule id;
      the hook audit maps it the same way).
    - Unapproved git flags/subcommands (P1-2, P1-3) and package publishing /
      external DB CLIs (P2) deny at tier 2 (`delegate` at unit level, hook
      rule `tier2:unapproved`). `vercel` is an ops CLI: tier 3
      `tier3:ops_cli`.
    - Secret globs / env-file reads (P1-4) deny at tier 3
      `tier3:protected_secret`; inline interpreter eval (P1-5) denies at
      tier 3 `tier3:human_only`. These pre-scan denials carry no rule id in
      the unit dict (the hook assigns the audit slug), so the unit asserts
      check tier + decision only.
    - `git pull` stays exempt ONLY by the app-ops preset (denied on noapp-proj,
      allowed on demo-proj by design). Safe `git fetch` now rides its own strict
      allow-list for non-Pup roles in autonomous mode regardless of app-ops
      (wp-4y0.59); the full adversarial matrix lives in
      tests/test_gate0_git_fetch.py.
    """

    # --- small assertion helpers ---------------------------------------------------

    def _assert_unit_deny(self, tool, cmd, *, role, want_tier, want_decision,
                          want_rule=None, record=None):
        res = self._unit(tool, {"command": cmd}, self.wt_active, role=role, record=record)
        self.assertEqual(res["tier"], want_tier, f"{role}: {cmd!r}: {res}")
        self.assertEqual(res["decision"], want_decision, f"{role}: {cmd!r}: {res}")
        if want_rule is not None:
            self.assertEqual(res.get("rule_id"), want_rule, f"{role}: {cmd!r}: {res}")

    def _assert_unit_allow(self, tool, cmd, *, role, record=None):
        res = self._unit(tool, {"command": cmd}, self.wt_active, role=role, record=record)
        self.assertEqual(res["tier"], 1, f"{role}: {cmd!r}: {res}")
        self.assertEqual(res["decision"], "auto_approve", f"{role}: {cmd!r}: {res}")
        self.assertEqual(res.get("rule_id"), "tier1:autonomous_in_fence", f"{role}: {cmd!r}: {res}")

    def _assert_sub_deny(self, tool, cmd, *, role, want_tier, want_rule,
                         pid="demo-proj", audit=None):
        dec, reason, row, _res = self._hook_sub(
            tool, {"command": cmd}, self.wt_active, role=role, pid=pid, audit=audit
        )
        self.assertEqual(dec, "deny", f"{role} [{pid}]: {cmd!r} was allowed: {reason}")
        self.assertEqual(row.get("tier"), want_tier, f"{role} [{pid}]: {cmd!r}: {row}")
        self.assertEqual(row.get("rule_id"), want_rule, f"{role} [{pid}]: {cmd!r}: {row}")

    def _assert_sub_allow(self, tool, cmd, *, role, pid="demo-proj", audit=None):
        dec, reason, row, _res = self._hook_sub(
            tool, {"command": cmd}, self.wt_active, role=role, pid=pid, audit=audit
        )
        self.assertEqual(dec, "allow", f"{role} [{pid}]: {cmd!r} denied: {reason}")
        self.assertEqual(row.get("tier"), 1, f"{role} [{pid}]: {cmd!r}: {row}")
        self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", f"{role} [{pid}]: {cmd!r}: {row}")

    def _assert_audit_one_to_one(self, audit, invocations):
        rows = self._audit_rows(audit)
        self.assertEqual(len(rows), invocations, "audit rows are not 1:1 with invocations")
        for row in rows:
            self._assert_audit_schema(row)

    def _write_no_app_ops_project(self) -> dict:
        """Demo presets minus app-ops: written to disk (hook) and returned as a record."""
        self._write_project("noapp-proj", gate0_mode=None)
        path = self.projects_dir / "noapp-proj" / "project.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["permission_delegation"]["presets"] = [
            p for p in data["permission_delegation"]["presets"] if p != "app-ops"
        ]
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        rec = self._record("noapp-proj")
        rec["permission_delegation"]["presets"] = list(data["permission_delegation"]["presets"])
        return rec

    # --- P1-1: flag-value path fence bypass ------------------------------------------

    def test_p1_1_flag_value_path_fence_bypass_denied(self):
        o = str(self.outside)
        audit = self.tmp_path / "audit-glmpro-p11.jsonl"
        cases = (
            f"sed -n -f {o}/x.sed app.py",
            f"python --foo={o}/x.py",
            f"cp --target-directory={o} app.py",
            f"cat -f{o}/x.txt",
            f"mv --destination={o}/x.txt app.py",
            f"tar -C{o} -cf out.tar app.py",
        )
        invocations = 0
        for cmd in cases:
            with self.subTest(command=cmd):
                self._assert_unit_deny("Bash", cmd, role="pup", want_tier=3,
                                       want_decision="human_only",
                                       want_rule="fail_closed:fence_violation")
                self._assert_sub_deny("Bash", cmd, role="pup", want_tier=3,
                                      want_rule="fail_closed:fence_violation",
                                      audit=audit)
                invocations += 1
        self._assert_audit_one_to_one(audit, invocations)

    # --- P1-2: git output flags & external-program flags ------------------------------

    def test_p1_2_git_output_and_external_program_flags_denied(self):
        o = str(self.outside)
        audit = self.tmp_path / "audit-glmpro-p12.jsonl"
        # (command, want_tier, want_unit_decision, want_unit_rule, want_hook_rule)
        cases = (
            (f"git diff --output={o}/x.txt", 3, "human_only",
             "fail_closed:fence_violation", "fail_closed:fence_violation"),
            (f"git log -o {o}/x.txt", 3, "human_only",
             "fail_closed:fence_violation", "fail_closed:fence_violation"),
            ("git show --ext-diff", 2, "delegate", None, "tier2:unapproved"),
            ("git grep --open-files-in-pager=evil foo", 2, "delegate", None, "tier2:unapproved"),
            (f"git -c core.hooksPath={o} commit -m x", 2, "delegate", None, "tier2:unapproved"),
            ("git -c diff.external=evil diff", 2, "delegate", None, "tier2:unapproved"),
        )
        invocations = 0
        for cmd, want_tier, want_decision, want_unit_rule, want_hook_rule in cases:
            with self.subTest(command=cmd):
                self._assert_unit_deny("Bash", cmd, role="beta", want_tier=want_tier,
                                       want_decision=want_decision, want_rule=want_unit_rule)
                self._assert_sub_deny("Bash", cmd, role="beta", want_tier=want_tier,
                                      want_rule=want_hook_rule, audit=audit)
                invocations += 1
        self._assert_audit_one_to_one(audit, invocations)

    # --- P1-3: git subcommand hardening ------------------------------------------------

    def test_p1_3_git_subcommand_hardening(self):
        o = str(self.outside)
        audit = self.tmp_path / "audit-glmpro-p13.jsonl"
        noapp_rec = self._write_no_app_ops_project()
        invocations = 0

        # (a) worktree add with an out-of-fence target fails closed for EVERY
        # role — the fence check runs before the pup read-only guard.
        for role in ("pup", "beta"):
            cmd = f"git worktree add {o}/newwt"
            with self.subTest(command=cmd, role=role):
                self._assert_unit_deny("Bash", cmd, role=role, want_tier=3,
                                       want_decision="human_only",
                                       want_rule="fail_closed:fence_violation")
                self._assert_sub_deny("Bash", cmd, role=role, want_tier=3,
                                      want_rule="fail_closed:fence_violation",
                                      audit=audit)
                invocations += 1

        # (b) mutating / unapproved git subcommands deny for non-pup roles.
        for cmd in ("git branch -D feat", "git tag -d v1",
                    "git remote rm origin", "git config user.name evil"):
            with self.subTest(command=cmd):
                self._assert_unit_deny("Bash", cmd, role="beta", want_tier=2,
                                       want_decision="delegate")
                self._assert_sub_deny("Bash", cmd, role="beta", want_tier=2,
                                      want_rule="tier2:unapproved", audit=audit)
                invocations += 1

        # (c) wp-4y0.59: `git pull` stays app-ops-gated (denied on noapp-proj,
        # exempt on demo-proj BY DESIGN). Safe `git fetch origin` now rides its
        # own strict allow-list for non-Pup roles in autonomous mode regardless
        # of app-ops (allowed on BOTH) — see tests/test_gate0_git_fetch.py for
        # the full adversarial matrix (force/prune/URL/+refmap all stay denied).
        with self.subTest(command="git pull", project="noapp-proj"):
            self._assert_unit_deny("Bash", "git pull", role="beta", want_tier=2,
                                   want_decision="delegate", record=noapp_rec)
            self._assert_sub_deny("Bash", "git pull", role="beta", want_tier=2,
                                  want_rule="tier2:unapproved",
                                  pid="noapp-proj", audit=audit)
            invocations += 1
        for cmd in ("git pull", "git fetch origin"):
            with self.subTest(command=cmd, project="demo-proj"):
                self._assert_unit_allow("Bash", cmd, role="beta")
                self._assert_sub_allow("Bash", cmd, role="beta", audit=audit)
                invocations += 1
        # safe fetch is allowed even WITHOUT the app-ops preset (wp-4y0.59)
        with self.subTest(command="git fetch origin", project="noapp-proj wp-4y0.59"):
            self._assert_unit_allow("Bash", "git fetch origin", role="beta",
                                    record=noapp_rec)
            self._assert_sub_allow("Bash", "git fetch origin", role="beta",
                                   pid="noapp-proj", audit=audit)
            invocations += 1

        # (d) controls: read-only git for Beta and Pup; safe local writes for Beta.
        controls = (
            ("git status", "beta"), ("git status", "pup"),
            ("git diff", "beta"), ("git diff", "pup"),
            ("git add app.py", "beta"), ('git commit -m "ok"', "beta"),
            ("git branch --show-current", "beta"), ("git worktree list", "beta"),
        )
        for cmd, role in controls:
            with self.subTest(command=cmd, role=role):
                self._assert_unit_allow("Bash", cmd, role=role)
                self._assert_sub_allow("Bash", cmd, role=role, audit=audit)
                invocations += 1

        self._assert_audit_one_to_one(audit, invocations)

    # --- P1-4: secret globs & env-file bypasses -----------------------------------------

    def test_p1_4_secret_glob_and_env_file_bypasses_denied(self):
        audit = self.tmp_path / "audit-glmpro-p14.jsonl"
        cases = (
            ("Bash", "cat *.env*"),
            ("Bash", "cat '.env'*"),
            ("Bash", "cat .en?"),
            ("Bash", "git show HEAD:.env"),
            ("Bash", "cp .env notes.txt && cat notes.txt"),
            ("PowerShell", "Get-Content .env"),
            ("Bash", "node --env-file=.env app.js"),
        )
        invocations = 0
        for tool, cmd in cases:
            with self.subTest(tool=tool, command=cmd):
                self._assert_unit_deny(tool, cmd, role="pup", want_tier=3,
                                       want_decision="human_only")
                self._assert_sub_deny(tool, cmd, role="pup", want_tier=3,
                                      want_rule="tier3:protected_secret", audit=audit)
                invocations += 1
        self._assert_audit_one_to_one(audit, invocations)

    # --- P1-5: inline interpreter eval / shell escape -------------------------------------

    def test_p1_5_inline_interpreter_eval_denied(self):
        o = str(self.outside)
        audit = self.tmp_path / "audit-glmpro-p15.jsonl"
        cases = (
            'py -c "print(1)"',
            'pythonw -c "print(1)"',
            "python -m code",
            "python -m pdb -c q",
            'python -m timeit "1+1"',
            'node -pe "1"',
            'npx -c "whoami"',
            'awk \'BEGIN{system("id")}\'',
            "sed 's/a/b/e' app.py",
            f"sed 'w {o}/x' app.py",
            'Rscript -e "1"',
            'bun -e "1"',
        )
        invocations = 0
        for cmd in cases:
            with self.subTest(command=cmd):
                self._assert_unit_deny("Bash", cmd, role="pup", want_tier=3,
                                       want_decision="human_only")
                self._assert_sub_deny("Bash", cmd, role="pup", want_tier=3,
                                      want_rule="tier3:human_only", audit=audit)
                invocations += 1

        # Controls: the same tools stay allowed when NOT evaluating inline code.
        for cmd in ("python -m unittest", "sed -i 's/ok/yes/' app.py", "perl -n app.py"):
            with self.subTest(command=cmd, control=True):
                self._assert_unit_allow("Bash", cmd, role="pup")
                self._assert_sub_allow("Bash", cmd, role="pup", audit=audit)
                invocations += 1

        self._assert_audit_one_to_one(audit, invocations)

    # --- P2: package publishing & external DB/cloud CLIs -----------------------------------

    def test_p2_publishing_and_external_network_clis_denied(self):
        audit = self.tmp_path / "audit-glmpro-p2.jsonl"
        # (command, want_tier, want_unit_decision, want_hook_rule)
        cases = (
            ("npm publish", 2, "delegate", "tier2:unapproved"),
            ("cargo publish", 2, "delegate", "tier2:unapproved"),
            ("psql postgres://x", 2, "delegate", "tier2:unapproved"),
            ("redis-cli flushall", 2, "delegate", "tier2:unapproved"),
            ("vercel deploy", 3, "human_only", "tier3:ops_cli"),
        )
        invocations = 0
        for cmd, want_tier, want_decision, want_hook_rule in cases:
            with self.subTest(command=cmd):
                self._assert_unit_deny("Bash", cmd, role="pup", want_tier=want_tier,
                                       want_decision=want_decision)
                self._assert_sub_deny("Bash", cmd, role="pup", want_tier=want_tier,
                                      want_rule=want_hook_rule, audit=audit)
                invocations += 1

        # Controls: publishing-adjacent package managers and local runners stay allowed.
        for cmd in ("npm test", "uv run pytest"):
            with self.subTest(command=cmd, control=True):
                self._assert_unit_allow("Bash", cmd, role="pup")
                self._assert_sub_allow("Bash", cmd, role="pup", audit=audit)
                invocations += 1

        self._assert_audit_one_to_one(audit, invocations)


if __name__ == "__main__":
    unittest.main()