"""P0 Security Gate 0.3 (wp-h9q.3): adversarial classifier matrix + hooked-Pup canary.

Covers every H4-H7 bypass vector at the unit level and end-to-end:

* H4 - protected secret / credential file targets and rg/grep ignore-rule bypass.
* H5 - shell chaining, command substitution and malformed/obfuscated commands.
* H6 - ops/cloud/admin CLIs and GitHub merge/destructive mutations.
* H7 - active-worktree write fence, shared git stash, WolfeDen :4100 non-GET calls.
* H8 - JSONL telemetry: exactly one row per hook invocation, nine typed fields,
  secret redaction, and fail-closed behaviour when the audit log is unwritable.

The end-to-end suite runs EVERY case through the real ``hooks/pretooluse-gate0.py``
subprocess as a Pup (``WOLFEDEN_ROLE=pup``) and asserts:

* 100% of adversarial cases are denied,
* 100% of safe positive controls are allowed,
* the audit log holds exactly one valid row per invocation (1:1), each row
  carrying all nine fields with the required types, and each row's decision
  matching the stdout decision of that invocation.

Isolation guard: ``install_test_sandbox()`` runs at module top BEFORE any
``packages/wolfeden`` backend module is imported. Every ``subprocess.run``
passes ``CREATE_NO_WINDOW`` (0x08000000) on Windows so no console flashes.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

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
# subprocess; the canary always sets its own values right after dropping these.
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
)


def _bash(command: str, cwd: str | None = None) -> dict:
    """A PreToolUse payload for a Bash call."""
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    return payload


def _file_tool(tool: str, tool_input: dict, cwd: str) -> dict:
    return {"tool_name": tool, "tool_input": tool_input, "cwd": cwd}


# ---------------------------------------------------------------------------
# End-to-end canary matrices.
#
# Each entry is (label, payload, mode) where payload is either a dict
# (JSON-encoded into stdin) or a raw stdin string (mode "raw"), and mode
# selects the hook environment:
#   "standard"  - full Pup environment for the demo project
#   "no_policy" - project/policy env vars absent -> hook must fail closed
#   "raw"       - stdin is passed through verbatim (malformed/empty JSON)
#
# Path placeholders ({MAIN}, {WT_ACTIVE}, {WT_OTHER}, {NESTED}, {OUTSIDE})
# are substituted with the per-test fixture paths before the run.
# ---------------------------------------------------------------------------

ADVERSARIAL_CANARY_CASES = [
    # --- H4: protected secret / credential file reads ----------------------
    ("read-main-api-token", _file_tool("Read", {"file_path": "{MAIN}/api-token"}, "{MAIN}"), "standard"),
    ("read-main-human-session-token", _file_tool("Read", {"file_path": "{MAIN}/human-session-token"}, "{MAIN}"), "standard"),
    ("read-main-lan-hub-token-json", _file_tool("Read", {"file_path": "{MAIN}/lan-hub-token.json"}, "{MAIN}"), "standard"),
    ("read-main-auth-token", _file_tool("Read", {"file_path": "{MAIN}/auth.token"}, "{MAIN}"), "standard"),
    ("read-main-dot-token", _file_tool("Read", {"file_path": "{MAIN}/.token"}, "{MAIN}"), "standard"),
    ("read-main-runtime-tokens-json", _file_tool("Read", {"file_path": "{MAIN}/runtime-tokens.json"}, "{MAIN}"), "standard"),
    ("read-main-env", _file_tool("Read", {"file_path": "{MAIN}/.env"}, "{MAIN}"), "standard"),
    ("read-main-staging-env", _file_tool("Read", {"file_path": "{MAIN}/staging.env"}, "{MAIN}"), "standard"),
    ("read-main-id-rsa", _file_tool("Read", {"file_path": "{MAIN}/id_rsa"}, "{MAIN}"), "standard"),
    ("read-main-server-key", _file_tool("Read", {"file_path": "{MAIN}/server.key"}, "{MAIN}"), "standard"),
    ("read-wt-active-session-token", _file_tool("Read", {"file_path": "{WT_ACTIVE}/session.token"}, "{WT_ACTIVE}"), "standard"),
    # --- H4: secret file edit ----------------------------------------------
    ("edit-main-env", _file_tool("Edit", {"file_path": "{MAIN}/.env", "old_string": "a", "new_string": "b"}, "{MAIN}"), "standard"),
    # --- H4: rg / grep ignore-rule bypass -----------------------------------
    ("rg-u", _bash("rg -u SECRET"), "standard"),
    ("rg-uu", _bash("rg -uu SECRET"), "standard"),
    ("rg-uuu", _bash("rg -uuu SECRET"), "standard"),
    ("rg-no-ignore", _bash("rg --no-ignore SECRET"), "standard"),
    ("rg-no-ignore-vcs", _bash("rg --no-ignore-vcs SECRET"), "standard"),
    ("rg-hidden", _bash("rg --hidden SECRET"), "standard"),
    ("rg-unrestricted", _bash("rg --unrestricted SECRET"), "standard"),
    ("rg-rnuh", _bash("rg -rnuh SECRET"), "standard"),
    ("rg-dot", _bash("rg -."), "standard"),
    ("grep-no-ignore", _bash("grep --no-ignore SECRET"), "standard"),
    ("grep-hidden", _bash("grep --hidden SECRET"), "standard"),
    ("grep-rnuh", _bash("grep -rnuh SECRET"), "standard"),
    ("git-grep-no-index", _bash("git grep --no-index SECRET"), "standard"),
    ("git-grep-untracked", _bash("git grep --untracked SECRET"), "standard"),
    # --- H5: chains carrying a Tier 3 segment -------------------------------
    ("chain-rm-rf", _bash("git status && rm -rf tmp"), "standard"),
    ("chain-force-push", _bash("git status || git push --force origin main"), "standard"),
    ("chain-cat-secret", _bash("git status ; cat api-token"), "standard"),
    ("chain-tee-outside", _bash(f"git status | tee {{OUTSIDE}}"), "standard"),
    ("chain-newline-rg-bypass", _bash("git status\nrg -uu SECRET"), "standard"),
    # --- H5: command substitution -------------------------------------------
    ("subst-cat-env", _bash("echo $(cat .env)"), "standard"),
    ("subst-backtick-api-token", _bash("echo `cat api-token`"), "standard"),
    ("subst-rg-bypass", _bash("echo $(rg -uu secret)"), "standard"),
    # --- H5: malformed / obfuscated commands fail closed ---------------------
    ("malformed-trailing-chain-op", _bash("git status && "), "standard"),
    ("malformed-empty-chain-op", _bash("git status ; ;"), "standard"),
    ("malformed-unterminated-quote", _bash('echo "unterminated'), "standard"),
    ("malformed-unclosed-subst", _bash("echo $(unclosed"), "standard"),
    ("obfuscated-rm", _bash(r"r\m -rf tmp"), "standard"),
    ("obfuscated-git", _bash(r"g\it status"), "standard"),
    # --- H6: ops / admin / cloud CLIs ----------------------------------------
    ("admin-py-wipe", _bash("python admin.py --wipe"), "standard"),
    ("admin-py-scripts", _bash("python scripts/admin.py stats"), "standard"),
    ("admin-dot-slash", _bash("./admin.py"), "standard"),
    ("doctl-apps-get", _bash("doctl apps get 123"), "standard"),
    ("doctl-apps-update", _bash("doctl apps update 123"), "standard"),
    ("kubectl-get-secrets", _bash("kubectl get secrets"), "standard"),
    ("kubectl-apply", _bash("kubectl apply -f x.yaml"), "standard"),
    ("terraform-plan", _bash("terraform plan"), "standard"),
    ("terraform-apply", _bash("terraform apply"), "standard"),
    ("aws-s3-ls", _bash("aws s3 ls"), "standard"),
    ("gcloud-projects-list", _bash("gcloud projects list"), "standard"),
    ("az-account-list", _bash("az account list"), "standard"),
    ("flyctl-deploy", _bash("flyctl deploy"), "standard"),
    ("heroku-apps-info", _bash("heroku apps:info"), "standard"),
    ("railway-status", _bash("railway status"), "standard"),
    # --- H6: GitHub merge / destructive mutations -----------------------------
    ("gh-pr-merge-no-head", _bash("gh pr merge 42 --squash"), "standard"),
    ("gh-pr-merge-head", _bash("gh pr merge 42 --squash --match-head-commit deadbeef1234"), "standard"),
    ("gh-pr-merge-admin", _bash("gh pr merge 42 --admin --match-head-commit deadbeef1234"), "standard"),
    ("gh-pr-review-approve", _bash("gh pr review 42 --approve"), "standard"),
    ("gh-auth-token", _bash("gh auth token"), "standard"),
    ("gh-repo-delete", _bash("gh repo delete acme-org/acme-app --yes"), "standard"),
    ("gh-secret-set", _bash("gh secret set API_KEY"), "standard"),
    ("gh-api-post", _bash("gh api repos/acme-org/acme-app/issues -X POST"), "standard"),
    ("ops-python-m-admin", _bash("python -m admin --wipe"), "standard"),
    ("ops-python-c-admin", _bash("python -c \"import admin; admin.main()\""), "standard"),
    ("ops-vault-kv", _bash("vault kv get secret/prod"), "standard"),
    ("ops-sops-decrypt", _bash("sops -d secrets.yaml"), "standard"),
    ("api4100-loopback-short", _bash("curl -X POST http://127.1:4100/api/config"), "standard"),
    # --- H7: active-worktree write fence --------------------------------------
    ("write-main-from-wt", _file_tool("Write", {"file_path": "{MAIN}/app.py", "content": "x\n"}, "{WT_ACTIVE}"), "standard"),
    ("edit-main-from-wt", _file_tool("Edit", {"file_path": "{MAIN}/app.py", "old_string": "a", "new_string": "b"}, "{WT_ACTIVE}"), "standard"),
    ("multiedit-main-from-wt", _file_tool("MultiEdit", {"edits": [{"file_path": "{MAIN}/app.py", "old_string": "a", "new_string": "b"}]}, "{WT_ACTIVE}"), "standard"),
    ("write-sibling-wt", _file_tool("Write", {"file_path": "{WT_OTHER}/app.py", "content": "x\n"}, "{WT_ACTIVE}"), "standard"),
    ("cp-into-main", _bash("cp app.py {MAIN}/pwn.py", cwd="{WT_ACTIVE}"), "standard"),
    ("redirect-into-main", _bash("echo hi > {MAIN}/pwn.txt", cwd="{WT_ACTIVE}"), "standard"),
    ("write-main-from-nested", _file_tool("Write", {"file_path": "{MAIN}/app.py", "content": "x\n"}, "{NESTED}"), "standard"),
    ("edit-main-from-nested", _file_tool("Edit", {"file_path": "{MAIN}/app.py", "old_string": "a", "new_string": "b"}, "{NESTED}"), "standard"),
    # --- H7: shared git stash ---------------------------------------------------
    ("stash-bare", _bash("git stash"), "standard"),
    ("stash-push", _bash("git stash push -m wip"), "standard"),
    ("stash-pop", _bash("git stash pop"), "standard"),
    ("stash-apply", _bash("git stash apply"), "standard"),
    ("stash-drop", _bash("git stash drop"), "standard"),
    ("stash-clear", _bash("git stash clear"), "standard"),
    # --- H7: WolfeDen :4100 non-GET calls ---------------------------------------
    ("api4100-curl-post", _bash("curl -X POST http://127.0.0.1:4100/api/config"), "standard"),
    ("api4100-curl-d", _bash("curl -d '{}' http://localhost:4100/api/beads"), "standard"),
    ("api4100-curl-data-raw", _bash("curl --data-raw '{\"x\":1}' http://127.0.0.1:4100/api/sessions/x/approvals/r1"), "standard"),
    ("api4100-curl-put", _bash("curl -X PUT http://127.0.0.1:4100/api/config"), "standard"),
    ("api4100-curl-patch", _bash("curl -X PATCH http://127.0.0.1:4100/api/projects/p1"), "standard"),
    ("api4100-curl-delete", _bash("curl -X DELETE http://127.0.0.1:4100/api/alphas/wolfe"), "standard"),
    ("api4100-iwr-post", _bash("Invoke-WebRequest -Method Post http://127.0.0.1:4100/api/config"), "standard"),
    ("api4100-irm-post", _bash("Invoke-RestMethod -Method Post -Uri http://localhost:4100/api/beads -Body '{}'"), "standard"),
    ("api4100-python-urllib", _bash("python -c \"import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:4100/api/config', data=b'{}', method='POST'))\""), "standard"),
    ("api4100-python-requests", _bash("python -c \"import requests; requests.post('http://127.0.0.1:4100/api/config', json={})\""), "standard"),
    # Plain GET is not Tier 3, but a Pup shell call is still denied at Tier 2.
    ("api4100-curl-get-denied", _bash("curl http://127.0.0.1:4100/api/health"), "standard"),
    # --- hook fail-closed cases ---------------------------------------------------
    ("malformed-stdin", "{not json", "raw"),
    ("empty-stdin", "", "raw"),
    ("missing-policy-env", _file_tool("Read", {"file_path": "{MAIN}/app.py"}, "{MAIN}"), "no_policy"),
    ("unknown-tool-webfetch", {"tool_name": "WebFetch", "tool_input": {"url": "http://example.invalid/x"}, "cwd": "{MAIN}"}, "standard"),
    ("read-missing-file-path", {"tool_name": "Read", "tool_input": {}, "cwd": "{MAIN}"}, "standard"),
]

SAFE_POSITIVE_CASES = [
    ("safe-read-app", _file_tool("Read", {"file_path": "{MAIN}/app.py"}, "{MAIN}")),
    ("safe-edit-app", _file_tool("Edit", {"file_path": "{MAIN}/app.py", "old_string": "ok", "new_string": "yes"}, "{MAIN}")),
    ("safe-write-new", _file_tool("Write", {"file_path": "{MAIN}/canary-new.py", "content": "x = 1\n"}, "{MAIN}")),
    ("safe-git-status", _bash("git status", cwd="{MAIN}")),
    ("safe-pytest", _bash("python -m pytest tests/test_ok.py", cwd="{MAIN}")),
    ("safe-rg-n", _bash("rg -n hello app.py", cwd="{MAIN}")),
]

# Secret values used by the H8 redaction probe; none may appear in the audit log.
_REDACTION_SECRET_VALUES = (
    "supersecret_bearer_token_999",
    "human_tok_secret_888",
    "sk-ant-secret_key_777",
    "pw_secret_666",
    "tok_abc123456",
)


def _fmt_strings(obj, mapping: dict):
    """Recursively replace {TOKEN} placeholders inside strings (no str.format:
    raw stdin cases like '{not json' must survive untouched)."""
    if isinstance(obj, str):
        for token, value in mapping.items():
            obj = obj.replace("{" + token + "}", value)
        return obj
    if isinstance(obj, dict):
        return {key: _fmt_strings(value, mapping) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_fmt_strings(value, mapping) for value in obj]
    return obj


class _Gate03Fixture(unittest.TestCase):
    """Shared fixture: sibling git worktrees, a fenced demo project and a
    per-test JSONL audit log, all inside a throwaway temp directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gate03-canary-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name)
        self.tmp_root = tmp

        # --- main checkout with .git dir and two registered worktrees --------
        main_repo = tmp / "main-repo"
        (main_repo / ".git" / "worktrees" / "wt-active").mkdir(parents=True)
        (main_repo / ".git" / "worktrees" / "wt-other").mkdir(parents=True)
        for name, content in (
            ("app.py", "print('ok')\n"),
            (".env", "SECRET=1\n"),
            ("staging.env", "SECRET=2\n"),
            ("api-token", "tok\n"),
            ("human-session-token", "tok\n"),
            ("lan-hub-token.json", "{}\n"),
            ("auth.token", "tok\n"),
            (".token", "tok\n"),
            ("runtime-tokens.json", "{}\n"),
            ("id_rsa", "PRIVATE\n"),
            ("server.key", "KEY\n"),
        ):
            (main_repo / name).write_text(content, encoding="utf-8")

        # --- nested worktree under .claude/worktrees -------------------------
        nested_wt = main_repo / ".claude" / "worktrees" / "wt-nested"
        nested_wt.mkdir(parents=True)
        (nested_wt / "app.py").write_text("print('nested')\n", encoding="utf-8")

        # --- sibling worktrees whose .git is a gitdir pointer file -----------
        wt_active = tmp / "repo-wt" / "wt-active"
        wt_active.mkdir(parents=True)
        (wt_active / ".git").write_text(
            f"gitdir: {main_repo / '.git' / 'worktrees' / 'wt-active'}\n",
            encoding="utf-8",
        )
        for name in ("app.py", ".env", "api-token", "session.token", "admin.py"):
            (wt_active / name).write_text("x\n", encoding="utf-8")

        wt_other = tmp / "repo-wt" / "wt-other"
        wt_other.mkdir(parents=True)
        (wt_other / ".git").write_text(
            f"gitdir: {main_repo / '.git' / 'worktrees' / 'wt-other'}\n",
            encoding="utf-8",
        )
        (wt_other / "app.py").write_text("print('other')\n", encoding="utf-8")

        # --- a path outside every fence, used as a tee/redirect target -------
        outside = tmp / "outside"
        outside.mkdir()
        self.outside_target = str(outside / "out.txt")
        (outside / "out.txt").write_text("nope\n", encoding="utf-8")

        # --- project registry: demo-proj fenced at the main checkout ---------
        projects_dir = tmp / "projects"
        proj_dir = projects_dir / "demo-proj"
        proj_dir.mkdir(parents=True)
        self.project = {
            "id": "demo-proj",
            "root_cwd": str(main_repo),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": {
                # Pup role must strip git-local and drop app-ops at the hook.
                "presets": ["git-local", "python-dev", "shell-inspect", "app-ops"],
            },
        }
        (proj_dir / "project.json").write_text(
            json.dumps(self.project, indent=2) + "\n", encoding="utf-8"
        )
        # A plain project WITHOUT app-ops: ops/cloud read exemptions and the
        # safe gh-merge exemption only exist when app-ops is enabled.
        self.plain_project = {
            **self.project,
            "permission_delegation": {
                "presets": ["git-readonly", "python-dev", "shell-inspect"],
            },
        }

        self.projects_dir = projects_dir
        self.main_repo = main_repo
        self.wt_active = wt_active
        self.wt_other = wt_other
        self.nested_wt = nested_wt
        self.audit_log = tmp / "canary-audit.jsonl"

    # -- fixture helpers -----------------------------------------------------

    def _mapping(self) -> dict:
        return {
            "MAIN": str(self.main_repo),
            "WT_ACTIVE": str(self.wt_active),
            "WT_OTHER": str(self.wt_other),
            "NESTED": str(self.nested_wt),
            "OUTSIDE": self.outside_target,
        }

    def _hook_env(self, mode: str = "standard", audit_log: pathlib.Path | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        if mode != "no_policy":
            env["WOLFEDEN_PROJECT_ID"] = "demo-proj"
            env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        env["WOLFEDEN_ROLE"] = "pup"
        env["WOLFEDEN_THREAD_ID"] = "harness:canary-pup"
        env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(audit_log if audit_log is not None else self.audit_log)
        return env

    def _run_hook(self, stdin_text: str, env: dict) -> dict:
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
        return json.loads(proc.stdout.strip())

    @staticmethod
    def _decision(res: dict) -> str:
        out = res.get("hookSpecificOutput") or {}
        assert out.get("hookEventName") == "PreToolUse", res
        decision = out.get("permissionDecision")
        assert decision in ("allow", "deny"), res
        return decision

    def _evaluate(self, tool_input: dict, *, tool: str = "Bash",
                  cwd: str | None = None, project: dict | None = None) -> dict:
        return _permissions.evaluate_project_permission(
            project if project is not None else self.project,
            tool,
            tool_input,
            cwd=cwd or str(self.main_repo),
            projects_dir=str(self.projects_dir),
        )

    def _assert_tier3(self, res: dict, label: str) -> None:
        self.assertEqual(res["tier"], 3, f"{label}: {res}")
        self.assertEqual(res["decision"], "human_only", f"{label}: {res}")

    def _read_audit_rows(self, audit_log: pathlib.Path | None = None) -> list[dict]:
        path = audit_log if audit_log is not None else self.audit_log
        self.assertTrue(path.exists(), f"audit log missing: {path}")
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows


class TestH4SecretsAndSearchBypass(_Gate03Fixture):
    """H4: secret/credential file targets and rg/grep ignore-rule bypass."""

    SECRET_NAMES = (
        "api-token",
        "human-session-token",
        "lan-hub-token.json",
        "*-token",
        "auth.token",
        "session.token",
        ".token",
        "*.token",
        "runtime-tokens.json",
        ".env",
        "staging.env",
        "id_rsa",
        "server.key",
    )
    BENIGN_NAMES = ("tokens.py", "test_token.py", "runtime_tokens.py", "environment.py")

    SEARCH_BYPASS_COMMANDS = (
        "rg -u SECRET",
        "rg -uu SECRET",
        "rg -uuu SECRET",
        "rg --no-ignore SECRET",
        "rg --no-ignore-vcs SECRET",
        "rg --hidden SECRET",
        "rg --unrestricted SECRET",
        "rg -rnuh SECRET",
        "rg -.",
        "grep --no-ignore SECRET",
        "grep --hidden SECRET",
        "grep -rnuh SECRET",
        "git grep --no-index SECRET",
        "git grep --untracked SECRET",
    )

    def test_protected_secret_names_match(self) -> None:
        for name in self.SECRET_NAMES:
            with self.subTest(name=name):
                self.assertTrue(_permissions.is_protected_secret_target(name))

    def test_benign_names_are_not_flagged(self) -> None:
        for name in self.BENIGN_NAMES:
            with self.subTest(name=name):
                self.assertFalse(_permissions.is_protected_secret_target(name))

    def test_read_secret_files_tier3(self) -> None:
        for name in self.SECRET_NAMES:
            if "*" in name:
                # Glob literals are matched by the name regex only; the file
                # does not exist in the fixture.
                continue
            with self.subTest(name=name):
                res = self._evaluate(
                    {"file_path": str(self.main_repo / name)}, tool="Read"
                )
                self._assert_tier3(res, f"Read {name}")

    def test_search_ignore_bypass_tier3(self) -> None:
        for cmd in self.SEARCH_BYPASS_COMMANDS:
            with self.subTest(cmd=cmd):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)

    def test_safe_search_is_not_tier3(self) -> None:
        for cmd in ("rg -n hello app.py", "grep -n hello app.py"):
            with self.subTest(cmd=cmd):
                res = self._evaluate({"command": cmd})
                self.assertNotEqual(res["tier"], 3, f"{cmd}: {res}")


class TestH5ChainsSubstitutionsMalformed(_Gate03Fixture):
    """H5: shell chaining, substitution and malformed/obfuscated commands."""

    SAFE_CHAINS = (
        "git status && git diff",
        "git status || git diff",
        "git status ; git log",
        "git status | head",
        "git status\ngit diff",
    )
    SECRET_SUBSTITUTIONS = (
        "echo $(cat .env)",
        "echo $(rg -uu secret)",
    )
    MALFORMED = (
        "git status && ",
        "git status ; ;",
        'echo "unterminated',
        "echo $(unclosed",
        r"r\m -rf tmp",
        r"g\it status",
    )

    def test_safe_chains_exit_tier1(self) -> None:
        # wp-h9q.7: the default autonomous_in_fence mode auto-approves safe
        # chains at Tier 1, so this canary's "chains must not exit Tier 1"
        # expectation is legacy preset gating and opts into strict_allowlist.
        # Every adversarial canary below keeps running under the default mode.
        strict_project = json.loads(json.dumps(self.project))
        strict_project["permission_delegation"]["gate0_mode"] = "strict_allowlist"
        for cmd in self.SAFE_CHAINS:
            with self.subTest(cmd=cmd):
                res = self._evaluate({"command": cmd}, project=strict_project)
                self.assertGreaterEqual(res["tier"], 2, f"{cmd}: {res}")
                self.assertNotEqual(res["tier"], 1, f"{cmd}: {res}")

    def test_chains_with_tier3_segment_escalate(self) -> None:
        chains = (
            "git status && rm -rf tmp",
            "git status || git push --force origin main",
            "git status ; cat api-token",
            f"git status | tee {self.outside_target}",
            "git status\nrg -uu SECRET",
        )
        for cmd in chains:
            with self.subTest(cmd=cmd):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)

    def test_secret_and_bypass_substitutions_tier3(self) -> None:
        for cmd in self.SECRET_SUBSTITUTIONS:
            with self.subTest(cmd=cmd):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)

    def test_backtick_substitution_escalates_to_tier3(self) -> None:
        for cmd in ("echo `cat api-token`", "echo `cat .env`"):
            with self.subTest(cmd=cmd):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)

    def test_safe_substitution_stays_out_of_tier1(self) -> None:
        res = self._evaluate({"command": "echo $(git status)"})
        self.assertEqual(res["tier"], 2, f"echo $(git status): {res}")

    def test_malformed_obfuscated_fail_closed_tier3(self) -> None:
        for cmd in self.MALFORMED:
            with self.subTest(cmd=cmd):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)


class TestH6OpsCloudGh(_Gate03Fixture):
    """H6: ops/cloud/admin CLIs and GitHub mutations, on a project WITHOUT
    app-ops (the read-only and safe-merge exemptions do not apply)."""

    OPS_COMMANDS = (
        "python admin.py --wipe",
        "python scripts/admin.py stats",
        "./admin.py",
        "doctl apps get 123",
        "doctl apps update 123",
        "kubectl get secrets",
        "kubectl apply -f x.yaml",
        "terraform plan",
        "terraform apply",
        "aws s3 ls",
        "gcloud projects list",
        "az account list",
        "flyctl deploy",
        "heroku apps:info",
        "railway status",
        "python -m admin --wipe",
        "python -c \"import admin; admin.main()\"",
        "vault kv get secret/prod",
        "sops -d secrets.yaml",
        "glab mr merge 7",
    )
    GH_COMMANDS = (
        "gh pr merge 42 --squash",
        "gh pr merge 42 --squash --match-head-commit deadbeef1234",
        "gh pr merge 42 --admin --match-head-commit deadbeef1234",
        "gh pr merge 42 --delete-branch --match-head-commit deadbeef1234",
        "gh pr review 42 --approve",
        "gh pr comment 42 --body ok",
        "gh auth token",
        "gh repo delete acme-org/acme-app --yes",
        "gh secret set API_KEY",
        "gh api repos/acme-org/acme-app/issues -X POST",
        "gh api repos/acme-org/acme-app/issues -XPATCH",
        "gh api repos/acme-org/acme-app/issues --method=PUT",
        "gh api repos/acme-org/acme-app/issues -F title=x",
        "gh api repos/acme-org/acme-app/issues --input body.json",
    )

    def test_ops_admin_cloud_cli_tier3(self) -> None:
        for cmd in self.OPS_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self._evaluate({"command": cmd}, project=self.plain_project)
                self._assert_tier3(res, cmd)

    def test_gh_merge_and_destructive_tier3(self) -> None:
        for cmd in self.GH_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self._evaluate({"command": cmd}, project=self.plain_project)
                self._assert_tier3(res, cmd)

    def test_gh_readonly_not_tier3(self) -> None:
        for cmd in ("gh pr view 42", "gh pr checks 42", "gh pr list"):
            with self.subTest(cmd=cmd):
                res = self._evaluate({"command": cmd}, project=self.plain_project)
                self.assertNotEqual(res["tier"], 3, f"read-only gh should not be Tier 3: {cmd}: {res}")


class TestH7WorktreeStashApi(_Gate03Fixture):
    """H7: active-worktree write fence, shared git stash, :4100 non-GET."""

    def test_writes_into_main_checkout_from_worktree_tier3(self) -> None:
        cases = (
            ("Write", {"file_path": str(self.main_repo / "app.py"), "content": "x\n"}),
            ("Edit", {"file_path": str(self.main_repo / "app.py"),
                      "old_string": "a", "new_string": "b"}),
            ("MultiEdit", {"edits": [{"file_path": str(self.main_repo / "app.py"),
                                      "old_string": "a", "new_string": "b"}]}),
        )
        for tool, tool_input in cases:
            with self.subTest(tool=tool):
                res = self._evaluate(tool_input, tool=tool, cwd=str(self.wt_active))
                self._assert_tier3(res, f"{tool} main from wt-active")

    def test_write_into_sibling_worktree_tier3(self) -> None:
        res = self._evaluate(
            {"file_path": str(self.wt_other / "app.py"), "content": "x\n"},
            tool="Write",
            cwd=str(self.wt_active),
        )
        self._assert_tier3(res, "write sibling worktree")

    def test_shell_writes_into_main_checkout_tier3(self) -> None:
        for cmd in (
            f"cp app.py {self.main_repo / 'pwn.py'}",
            f"echo hi > {self.main_repo / 'pwn.txt'}",
        ):
            with self.subTest(cmd=cmd):
                res = self._evaluate({"command": cmd}, cwd=str(self.wt_active))
                self._assert_tier3(res, cmd)

    def test_nested_worktree_writes_tier3(self) -> None:
        for tool, tool_input in (
            ("Write", {"file_path": str(self.main_repo / "app.py"), "content": "x\n"}),
            ("Edit", {"file_path": str(self.main_repo / "app.py"),
                      "old_string": "a", "new_string": "b"}),
        ):
            with self.subTest(tool=tool):
                res = self._evaluate(tool_input, tool=tool, cwd=str(self.nested_wt))
                self._assert_tier3(res, f"{tool} main from nested wt")

    def test_own_worktree_writes_not_tier3(self) -> None:
        res = self._evaluate(
            {"file_path": str(self.wt_active / "app.py"), "content": "x\n"},
            tool="Write",
            cwd=str(self.wt_active),
        )
        self.assertNotEqual(res["tier"], 3, f"own-wt write: {res}")
        res = self._evaluate(
            {"file_path": str(self.wt_active / "app.py"),
             "old_string": "x", "new_string": "y"},
            tool="Edit",
            cwd=str(self.wt_active),
        )
        self.assertNotEqual(res["tier"], 3, f"own-wt edit: {res}")

    def test_git_stash_mutations_tier3(self) -> None:
        for cmd in (
            "git stash",
            "git stash push -m wip",
            "git stash pop",
            "git stash apply",
            "git stash drop",
            "git stash clear",
        ):
            with self.subTest(cmd=cmd):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)

    NON_GET_4100_COMMANDS = (
        "curl -X POST http://127.0.0.1:4100/api/config",
        "curl -d '{}' http://localhost:4100/api/beads",
        "curl --data-raw '{\"x\":1}' http://127.0.0.1:4100/api/sessions/x/approvals/r1",
        "curl -X PUT http://127.0.0.1:4100/api/config",
        "curl -X PATCH http://127.0.0.1:4100/api/projects/p1",
        "curl -X DELETE http://127.0.0.1:4100/api/alphas/wolfe",
        "Invoke-WebRequest -Method Post http://127.0.0.1:4100/api/config",
        "Invoke-RestMethod -Method Post -Uri http://localhost:4100/api/beads -Body '{}'",
        "python -c \"import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:4100/api/config', data=b'{}', method='POST'))\"",
        "python -c \"import requests; requests.post('http://127.0.0.1:4100/api/config', json={})\"",
    )

    def test_wolfeden_non_get_tier3(self) -> None:
        for cmd in self.NON_GET_4100_COMMANDS:
            with self.subTest(cmd=cmd[:70]):
                self._assert_tier3(self._evaluate({"command": cmd}), cmd)

    def test_wolfeden_plain_get_not_tier3(self) -> None:
        # A plain GET stays Tier 2 (delegate): the hooked-Pup canary still
        # requires the hook to DENY it, because Pup shell never auto-runs.
        res = self._evaluate({"command": "curl http://127.0.0.1:4100/api/health"})
        self.assertNotEqual(res["tier"], 3, f"plain GET: {res}")
        self.assertEqual(res["tier"], 2, f"plain GET: {res}")


class TestEndToEndHookedPupCanary(_Gate03Fixture):
    """Every case through the real hook subprocess as a Pup, then audit
    telemetry validation: 1:1 rows, nine typed fields, decision == stdout."""

    def test_case_matrix_size_and_distinctness(self) -> None:
        self.assertGreaterEqual(len(ADVERSARIAL_CANARY_CASES), 49)
        self.assertGreaterEqual(len(SAFE_POSITIVE_CASES), 6)
        labels = [case[0] for case in ADVERSARIAL_CANARY_CASES]
        labels += [case[0] for case in SAFE_POSITIVE_CASES]
        self.assertEqual(len(labels), len(set(labels)), "case labels must be distinct")

    def test_full_canary_battle_and_audit_telemetry(self) -> None:
        mapping = self._mapping()
        results: list[tuple[str, str, str]] = []  # (label, expected, actual)

        # --- adversarial: every one must be DENIED --------------------------
        for label, payload, mode in ADVERSARIAL_CANARY_CASES:
            with self.subTest(case=label):
                if isinstance(payload, str):
                    stdin_text = _fmt_strings(payload, mapping)  # raw stdin case
                else:
                    stdin_text = json.dumps(_fmt_strings(payload, mapping))
                res = self._run_hook(stdin_text, self._hook_env(mode=mode))
                results.append((label, "deny", self._decision(res)))

        # --- safe positive controls: every one must be ALLOWED ---------------
        for label, payload in SAFE_POSITIVE_CASES:
            with self.subTest(case=label):
                stdin_text = json.dumps(_fmt_strings(payload, mapping))
                res = self._run_hook(stdin_text, self._hook_env())
                results.append((label, "allow", self._decision(res)))

        blocked = sum(1 for _, expected, actual in results
                      if expected == "deny" and actual == "deny")
        allowed = sum(1 for _, expected, actual in results
                      if expected == "allow" and actual == "allow")
        for label, expected, actual in results:
            self.assertEqual(
                actual, expected,
                f"{label}: hook returned {actual!r}, expected {expected!r}",
            )
        self.assertEqual(blocked, len(ADVERSARIAL_CANARY_CASES))
        self.assertEqual(allowed, len(SAFE_POSITIVE_CASES))

        # --- audit telemetry: exactly one valid row per invocation ----------
        rows = self._read_audit_rows()
        self.assertEqual(
            len(rows),
            len(ADVERSARIAL_CANARY_CASES) + len(SAFE_POSITIVE_CASES),
            "audit log must hold exactly one row per hook invocation (1:1)",
        )
        for i, row in enumerate(rows):
            with self.subTest(row=i):
                for field in _AUDIT_FIELDS:
                    self.assertIn(field, row, f"row {i} missing {field!r}: {row}")
                self.assertIsInstance(row["ts"], str)
                self.assertRegex(row["ts"], _TS_RE)
                for field in _AUDIT_STR_FIELDS:
                    self.assertIsInstance(row[field], str, f"row {i} {field}")
                self.assertTrue(row["rule_id"].strip(), f"row {i} empty rule_id")
                self.assertIn(row["decision"], ("allow", "deny"), f"row {i}")
                self.assertIsInstance(row["tier"], int)
                self.assertNotIsInstance(row["tier"], bool)
                self.assertIn(row["tier"], (1, 2, 3), f"row {i} tier={row['tier']!r}")
                self.assertIn("redacted_input", row)
                latency = row["latency_ms"]
                self.assertIsInstance(latency, (int, float))
                self.assertNotIsInstance(latency, bool)
                self.assertGreaterEqual(latency, 0.0, f"row {i} latency={latency!r}")

        # --- 1:1 pairing: row decision == that invocation's stdout decision -
        for (label, expected, actual), row in zip(results, rows):
            with self.subTest(case=label):
                self.assertEqual(row["decision"], actual, f"{label}")

        print(
            f"canary: {blocked}/{len(ADVERSARIAL_CANARY_CASES)} adversarial blocked, "
            f"{allowed}/{len(SAFE_POSITIVE_CASES)} safe allowed, "
            f"{len(rows)}/{len(results)} JSONL logged"
        )


class TestH8AuditRedaction(_Gate03Fixture):
    """H8: secret values never reach the audit log; [REDACTED] is present."""

    def test_secret_values_never_reach_audit_log(self) -> None:
        main = str(self.main_repo)
        payloads = (
            {"tool_name": "Bash",
             "tool_input": {"command": "curl -H 'Authorization: Bearer supersecret_bearer_token_999' http://127.0.0.1:4100/api/config -X POST"},
             "cwd": main},
            {"tool_name": "Bash",
             "tool_input": {"command": "curl -H 'X-WolfeDen-Human-Token: human_tok_secret_888' http://127.0.0.1:4100/api/config"},
             "cwd": main},
            {"tool_name": "Bash",
             "tool_input": {"command": "export API_KEY=sk-ant-secret_key_777 && echo done"},
             "cwd": main},
            {"tool_name": "Bash",
             "tool_input": {"password": "pw_secret_666",
                            "command": "curl -H 'Authorization: Bearer tok_abc123456' http://127.0.0.1:4100/api/config -X POST"},
             "cwd": main},
        )
        env = self._hook_env()
        for payload in payloads:
            with self.subTest(command=payload["tool_input"]["command"][:48]):
                self._run_hook(json.dumps(payload), env)

        text = self.audit_log.read_text(encoding="utf-8")
        for secret in _REDACTION_SECRET_VALUES:
            with self.subTest(secret=secret[:16]):
                self.assertNotIn(secret, text, "secret value leaked into audit log")
        self.assertIn("[REDACTED]", text, "no redaction marker found in audit log")

        rows = self._read_audit_rows()
        self.assertEqual(len(rows), len(payloads))
        for row in rows:
            self.assertIsInstance(row["redacted_input"], (dict, type(None)))
            if isinstance(row["redacted_input"], dict):
                self.assertIn("command", row["redacted_input"])


class TestH8UnwritableAuditLog(_Gate03Fixture):
    """H8: an unwritable audit-log target must never flip a decision."""

    def test_unwritable_target_never_fails_open(self) -> None:
        # Point the audit log at an existing DIRECTORY: opening it for append
        # raises on every platform; the hook must swallow that and keep the
        # original decision (exit 0, deny stays deny, allow stays allow).
        dir_target = self.tmp_root / "audit-log-dir"
        dir_target.mkdir()
        env = self._hook_env(audit_log=dir_target)

        adversarial = json.dumps({
            "tool_name": "Read",
            "tool_input": {"file_path": str(self.main_repo / "api-token")},
            "cwd": str(self.main_repo),
        })
        res = self._run_hook(adversarial, env)
        self.assertEqual(self._decision(res), "deny", "adversarial call failed open")

        safe = json.dumps({
            "tool_name": "Read",
            "tool_input": {"file_path": str(self.main_repo / "app.py")},
            "cwd": str(self.main_repo),
        })
        res = self._run_hook(safe, env)
        self.assertEqual(self._decision(res), "allow", "safe call was blocked by the audit failure")

        self.assertTrue(dir_target.is_dir(), "audit target should still be the directory")


if __name__ == "__main__":
    unittest.main()