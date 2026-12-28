"""Focused Gate 0 tests for wp-4y0.51 (brg_6831143688 + brg_4e39f5c764).

Fix 1 — ``python -m <non-admin module> ... admin.py`` false positive
(brg_6831143688): ``python -m ruff check admin.py`` passes ``admin.py`` to ruff
as an argument; it is NOT a script Python executes. The Tier-3 admin scan must
stop at the ``-m`` module (and at the ``-c`` code string) instead of
false-positiving on later tokens, while every real admin.py invocation stays
blocked: ``python admin.py``, ``python scripts/admin.py stats``,
``python -m admin``, ``python -m foo.admin``, ``python -c "...admin.py..."``.

Fix 2 — safe ``gh pr create`` allow-list for Alphas (brg_4e39f5c764): an
``alpha``/``den_lead`` caller on a project whose resolved Gate 0 mode is
``autonomous_in_fence`` may run ``gh pr create`` with standard safe flags only
(``--repo``/``-R``, ``--base``/``-B``, ``--head``/``-H``, ``--title``/``-t``,
``--body``/``-b``, ``--body-file``/``-F`` (in-fence or safe scratch only),
``--label``/``-l``, ``--draft``/``-d``, ``--assignee``/``-a``, ``--reviewer``/
``-r``, ``--fill``, ``--fill-first``, ``--fill-verbose``). Every other shape
fails closed exactly as before: unknown/unsafe flags (``--web``, ``--recover``,
attached short forms, escapes), out-of-fence or secret body files, missing
values, stray positionals, ``gh pr merge``/``close``/``edit``, unbound projects,
invalid modes and every non-Alpha role.

Security review (glm-pro a1679d -> CHANGES_REQUESTED): must-fix 1 tightened the
``python -m``/``-c`` scan — trailing positionals are skipped ONLY for the
explicit safe non-executing module allow-list, ``admin.*`` submodule forms and
clustered short options (``-um``, ``-madmin``, ``-c'...'``) are parsed, and
remaining tokens keep being scanned for a sneaky ``-m admin`` / ``-c
...admin...``. Must-fix 2 rejects ``$``-expansion and Windows ``%VAR%`` in
every ``gh pr create`` flag value. Hardening 3 rejects ``~`` paths, existing
directories and ``.git/``/``.claude/`` config as ``--body-file`` targets.
Hardening 4 binds ``--repo``/``-R`` to the project's ``repo_slug``
case-insensitively when one is declared.

Isolation: ``install_test_sandbox()`` runs BEFORE any wolfeden import; every
hook-level evaluation redirects both audit-log env keys into its temp fixture
so the live ``~/.wolfepack/gate0-tool-audit.jsonl`` is never touched. Follows
the hermetic pattern of ``tests/test_security_gate0_autonomous_infence.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shlex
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

# Environment variables that could leak host/session state into a hook
# evaluation; the hook-level tests always set their own values right after
# dropping these (same list as the wp-h9q.7 acceptance suite).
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
    spec = importlib.util.spec_from_file_location("pretooluse_gate0_wp4y051", str(HOOK_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load hook module from {HOOK_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()


def _admin_reasons(cmd: str) -> list[str]:
    """Only the admin-CLI reasons from the Tier-3 segment scan (fix-1 target)."""
    return [
        r
        for r in _permissions._eval_segment_shell_reasons(cmd)
        if "admin" in r.lower()
    ]


class _Wp4y051Fixture(unittest.TestCase):
    """Shared sandbox: a project repo root, an out-of-fence dir and a store dir.

    Layout::

        {TMP}/repo         app.py, .env (protected secret),
                           .wolfepack-tmp/pr-body.md (in-fence PR body)
        {TMP}/outside      secret.txt (out of fence)
        {TMP}/projects     persisted permissions store dir
        {tempdir}/wolfepack-wp4y051-pr-body.md  safe scratch body file
    """

    PRESETS = ("git-local", "python-dev", "shell-inspect", "app-ops")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.repo = self.tmp_path / "repo"
        (self.repo / ".wolfepack-tmp").mkdir(parents=True)
        (self.repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.repo / ".wolfepack-tmp" / "pr-body.md").write_text(
            "## Summary\n", encoding="utf-8"
        )
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        self.outside = self.tmp_path / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("top secret\n", encoding="utf-8")
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.audit_log = self.tmp_path / "gate0-audit.jsonl"
        # A safe scratch location: directly in the temp dir with a wolfepack-
        # prefix, which the fence exempts even though it is outside the repo.
        import uuid as _uuid
        self.scratch_body = (
            pathlib.Path(tempfile.gettempdir()) / f"wolfepack-wp4y051-pr-body-{_uuid.uuid4().hex[:8]}.md"
        )
        self.scratch_body.write_text("## Scratch body\n", encoding="utf-8")

    def tearDown(self):
        try:
            self.scratch_body.unlink()
        except OSError:
            pass
        self._tmp.cleanup()

    def _record(
        self,
        pid: str = "wp4y051-proj",
        *,
        gate0_mode: str | None = None,
        presets: tuple | None = None,
        repo_slug: str | None = None,
    ) -> dict:
        delegation: dict = {"presets": list(self.PRESETS if presets is None else presets)}
        if gate0_mode is not None:
            delegation["gate0_mode"] = gate0_mode
        record = {
            "id": pid,
            "root_cwd": str(self.repo),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": delegation,
        }
        if repo_slug is not None:
            record["repo_slug"] = repo_slug
        return record

    def _eval(
        self,
        cmd: str,
        *,
        role: str | None,
        record: dict | None,
        cwd: pathlib.Path | None = None,
        tool: str = "Bash",
    ) -> dict:
        return _permissions.evaluate_project_permission(
            record,
            tool,
            {"command": cmd},
            cwd=str(cwd if cwd is not None else self.repo),
            projects_dir=str(self.projects_dir),
            caller_role=role,
        )

    def _write_project_file(self, pid: str, record: dict, store: dict | None = None):
        pdir = self.projects_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "project.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        if store is not None:
            (pdir / "permissions.json").write_text(
                json.dumps(store, indent=2) + "\n", encoding="utf-8"
            )

    def _hook(self, cmd: str, *, role: str, pid: str) -> tuple[str, str, dict]:
        """Evaluate through the in-process hook module; return (dec, reason, row)."""
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        env["WOLFEDEN_PROJECT_ID"] = pid
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        env["WOLFEDEN_ROLE"] = role
        env["WOLFEDEN_THREAD_ID"] = f"harness:wp-4y0-51-{role}"
        # ALWAYS redirect both audit-log env keys into the temp fixture.
        env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(self.audit_log)
        env["WOLFEPACK_GATE0_AUDIT_LOG"] = str(self.audit_log)
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "cwd": str(self.repo),
        }
        res = _HOOK.evaluate_hook_payload(payload, env=env)
        out = res.get("hookSpecificOutput") or {}
        dec = str(out.get("permissionDecision") or "")
        reason = str(out.get("permissionDecisionReason") or "")
        row: dict = {}
        if self.audit_log.exists():
            lines = [
                ln
                for ln in self.audit_log.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            if lines:
                row = json.loads(lines[-1])
        return dec, reason, row


class TestPythonModuleScan(unittest.TestCase):
    """Fix 1 (brg_6831143688): module arguments are not script paths."""

    # ``python -m <non-admin-module>`` runs the module: every later token is an
    # argument to it, never a script Python executes. ``-c`` checks the code
    # string only; later tokens are sys.argv for it. And only the FIRST
    # positional is the executed script.
    FALSE_POSITIVE_CASES = (
        "python -m ruff check admin.py",
        "python3 -m ruff format .",
        "python -m mypy admin.py",
        "python -m pytest tests/test_mod.py",
        "python -m unittest discover -s tests",
        "python -m py_compile admin.py",
        "python run_tests.py admin.py",
        "python scripts/run_tests.py admin.py --verbose",
        'python -c "print(1)" admin.py',
    )

    def test_non_admin_module_arguments_do_not_false_positive(self):
        for cmd in self.FALSE_POSITIVE_CASES:
            with self.subTest(cmd=cmd):
                self.assertEqual(_admin_reasons(cmd), [], f"false positive: {cmd}")

    # Every real admin.py execution shape stays blocked as Tier 3.
    ADMIN_BLOCKED_CASES = (
        "python admin.py",
        "python admin.py --wipe",
        "python3 admin.py",
        "python scripts/admin.py stats",
        "python ./admin.py",
        "python -m admin",
        "python -m foo.admin",
        'python -c "import admin"',
        "python -c \"print('admin.py')\"",
        "python -X faulthandler -m admin",
        "python -X faulthandler admin.py",
        "python -X faulthandler scripts/admin.py run",
        "python -W ignore admin.py",
        "python -u admin.py",
    )

    def test_real_admin_invocations_stay_blocked(self):
        for cmd in self.ADMIN_BLOCKED_CASES:
            with self.subTest(cmd=cmd):
                self.assertTrue(_admin_reasons(cmd), f"lost admin block: {cmd}")

    # glm-pro a1679d must-fix 1: module-exec bypass shapes. A non-allow-listed
    # module (runpy/pdb/trace/doctest/foo) EXECUTES what it is handed, so its
    # trailing args stay under the scan; clustered short options hide -m/-c;
    # admin.* submodule forms count; and a sneaky second -m/-c after an
    # allow-listed tool still hits.
    MODULE_EXEC_BYPASS_CASES = (
        "python -m runpy admin.py",
        "python -m trace admin.py",
        "python -m trace --count admin.py",
        "python -m doctest admin.py",
        "python -m pdb admin.py",
        "python -m foo admin.py",
        "python -m foo -m admin",
        "python -m foo -c 'import admin'",
        "python -m ruff -m admin",
        "python -m ruff -c 'import admin'",
        "python -um admin",
        "python -madmin",
        "python -mpkg.admin",
        "python -m admin.cli",
        "python -m pkg.admin.sub",
        "python -c'import admin'",
        "python -uc 'import admin'",
    )

    def test_module_exec_bypass_shapes_stay_blocked(self):
        for cmd in self.MODULE_EXEC_BYPASS_CASES:
            with self.subTest(cmd=cmd):
                self.assertTrue(_admin_reasons(cmd), f"lost admin block: {cmd}")

    # The safe non-executing allow-list keeps its false-positive immunity even
    # with trailing positionals (glm-pro a1679d must-fix 1, allow-list clause).
    def test_allow_listed_modules_keep_argument_immunity(self):
        for cmd in (
            "python -m flake8 admin.py",
            "python -m black admin.py",
            "python -m isort admin.py",
            "python -m pyright admin.py",
            "python -m pylint admin.py",
            "python -m coverage report admin.py",
            "python -m compileall admin.py",
            "python -m json.tool admin.py",
            "python -m pip install -r admin.py",
            "python -m ruff check admin.py",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(_admin_reasons(cmd), [], f"false positive: {cmd}")


class TestGhPrCreateSegmentHelper(_Wp4y051Fixture):
    """Fix 2 helper: ``_is_safe_gh_pr_create_segment`` structural validation."""

    def _safe(self, cmd: str, *, project: dict | None, cwd: pathlib.Path | None = None) -> bool:
        return _permissions._is_safe_gh_pr_create_segment(
            shlex.split(cmd),
            project=project if project is not None else self._record(),
            cwd=str(cwd if cwd is not None else self.repo),
        )

    def test_safe_invocations_pass(self):
        in_fence_body = str(self.repo / ".wolfepack-tmp" / "pr-body.md").replace("\\", "/")
        scratch_body = str(self.scratch_body).replace("\\", "/")
        cases = (
            'gh pr create --title "Fix bug" --body "Details" --draft',
            "gh pr create --base main --head torin/fix --fill",
            "gh pr create -R owner/repo -B main -t T -b Body -l bug -d",
            "gh pr create --repo=owner/repo --title=T --label=bug --fill-first --fill-verbose",
            "gh pr create --assignee user1 --reviewer user2",
            "gh pr create --body-file .wolfepack-tmp/pr-body.md --title T",
            f"gh pr create --body-file {in_fence_body} --title T",
            # Safe scratch/temp location: exempt from the write fence.
            f"gh pr create --body-file {scratch_body} --title T",
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                self.assertTrue(self._safe(cmd, project=self._record()), cmd)

    def test_unsafe_invocations_fail_closed(self):
        outside_secret = str(self.outside / "secret.txt").replace("\\", "/")
        string_cases = (
            "gh pr create --web",
            "gh pr create --recover --title T",
            "gh pr create --title T extra-positional",
            "gh pr create --title",  # value flag missing its value
            "gh pr create --body-file",  # value flag missing its value at end
            "gh pr create -tFix",  # attached short-flag value
            "gh pr create --draft=yes",  # boolean flag given a value
            "gh pr create --body-file .env",  # protected secret target
            f"gh pr create --body-file {outside_secret}",  # out of fence
            "gh pr create --body-file ../outside/secret.txt",  # traversal out of fence
            'gh pr create --title "a`b"',  # backtick escape in a value
            "gh pr merge 5 --admin",  # wrong subcommand
            "gh pr close 5",  # wrong subcommand
            "git pr create --title T",  # wrong exe
            "gh pr",  # too short
        )
        for cmd in string_cases:
            with self.subTest(cmd=cmd):
                self.assertFalse(self._safe(cmd, project=self._record()), cmd)
        # Token-level shapes (quotes/escapes shlex would mangle in a command
        # string): shell metacharacters and empty values never pass.
        token_cases = (
            ["gh", "pr", "create", "--body-file", "a;b"],
            ["gh", "pr", "create", "--title", "a$(b)"],
            ["gh", "pr", "create", "--title", ""],
            ["gh", "pr", "create", "--body-file", "x.md\n"],
            ["gh", "pr", "create", "--unknown-flag", "x"],
        )
        for toks in token_cases:
            with self.subTest(toks=toks):
                self.assertFalse(
                    _permissions._is_safe_gh_pr_create_segment(
                        toks, project=self._record(), cwd=str(self.repo)
                    ),
                    toks,
                )

    def test_body_file_requires_a_bound_project(self):
        toks = shlex.split("gh pr create --body-file some-body.md --title T")
        self.assertFalse(
            _permissions._is_safe_gh_pr_create_segment(toks, project=None, cwd=str(self.repo))
        )
        self.assertFalse(
            _permissions._is_safe_gh_pr_create_segment(toks, project={}, cwd=str(self.repo))
        )
        # Without a body file no fence validation is needed: project=None is fine.
        self.assertTrue(
            _permissions._is_safe_gh_pr_create_segment(
                shlex.split("gh pr create --title T"), project=None, cwd=str(self.repo)
            )
        )


class TestGhPrCreateGate0Integration(_Wp4y051Fixture):
    """Fix 2 end-to-end through ``evaluate_project_permission``."""

    SAFE_CREATE = 'gh pr create --title "Fix the thing" --body "Details" --draft --base main'

    def test_alpha_roles_autonomous_safe_create_is_tier1(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        for role in ("alpha", "den_lead"):
            with self.subTest(role=role):
                res = self._eval(self.SAFE_CREATE, role=role, record=rec)
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res["decision"], "auto_approve", res)
                self.assertEqual(res.get("rule_id"), "tier1:autonomous_in_fence", res)

    def test_in_fence_and_scratch_body_files_are_tier1(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        scratch_body = str(self.scratch_body).replace("\\", "/")
        cases = (
            "gh pr create --title T --body-file .wolfepack-tmp/pr-body.md",
            f"gh pr create --title T --body-file {scratch_body}",
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res.get("rule_id"), "tier1:autonomous_in_fence", res)

    def test_non_alpha_roles_stay_tier3(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        for role in ("pup", "beta", "reviewer", "worker", None, ""):
            with self.subTest(role=role):
                res = self._eval(self.SAFE_CREATE, role=role, record=rec)
                self.assertEqual(res["tier"], 3, res)
                self.assertEqual(res["decision"], "human_only", res)
                self.assertIn("gh command requires human approval", res["reason"])

    def test_other_modes_and_invalid_mode_stay_tier3(self):
        for mode in ("strict_allowlist", "yolo"):
            with self.subTest(mode=mode):
                rec = self._record(gate0_mode=mode)
                res = self._eval(self.SAFE_CREATE, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)

    def test_default_mode_is_autonomous(self):
        # No gate0_mode key anywhere: DEFAULT_GATE0_MODE (autonomous) applies,
        # so the Alpha exemption fires exactly as in an explicit autonomous project.
        rec = self._record()
        res = self._eval(self.SAFE_CREATE, role="alpha", record=rec)
        self.assertEqual(res["tier"], 1, res)

    def test_persisted_store_mode_is_honoured(self):
        # Proves projects_dir threading: the exemption must resolve the mode from
        # the persisted permissions.json store under projects_dir, not a default.
        pid = "wp4y051-store"
        rec = self._record(pid=pid)  # no gate0_mode in the record
        self._write_project_file(pid, rec, store={"gate0_mode": "strict_allowlist"})
        res = self._eval(self.SAFE_CREATE, role="alpha", record=rec)
        self.assertEqual(res["tier"], 3, f"store-strict: {res}")
        self._write_project_file(pid, rec, store={"gate0_mode": "autonomous_in_fence"})
        res = self._eval(self.SAFE_CREATE, role="alpha", record=rec)
        self.assertEqual(res["tier"], 1, f"store-autonomous: {res}")

    def test_unbound_projects_fail_closed(self):
        for label, rec in (
            ("none", None),
            ("empty-dict", {}),
            ("no-id", {"root_cwd": str(self.repo)}),
            ("no-root", {"id": "wp4y051-proj"}),
        ):
            with self.subTest(label=label):
                res = self._eval(self.SAFE_CREATE, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)

    def test_unsafe_shapes_stay_tier3(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        outside_secret = str(self.outside / "secret.txt").replace("\\", "/")
        cases = (
            "gh pr create --web --title T",
            "gh pr create --title T --body-file .env",
            f"gh pr create --title T --body-file {outside_secret}",
            "gh pr create --title T --body-file ../outside/secret.txt",
            "gh pr create --title",
            "gh pr create -tFix",
            "gh pr create --draft=yes",
            "gh pr create --title T extra-positional",
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)

    def test_merge_close_edit_stay_tier3(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        cases = (
            ("gh pr merge 5 --admin", "--admin"),
            ("gh pr merge 5 --auto", "--auto"),
            ("gh pr merge 5", "without --match-head-commit"),
            ("gh pr close 5", "gh command requires human approval"),
            ("gh pr edit 5 --title T", "gh command requires human approval"),
        )
        for cmd, frag in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)
                self.assertIn(frag, res["reason"])

    def test_readonly_gh_untouched(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        for cmd in ("gh pr view 5", "gh pr list", "gh pr checks 5", "gh repo view owner/repo"):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 3, res)


class TestGhPrCreateSecurityReview(_Wp4y051Fixture):
    """glm-pro a1679d fixes 2-4: value expansion, body-file hardening, repo binding."""

    def _seg_safe(self, cmd: str, record: dict) -> bool:
        return _permissions._is_safe_gh_pr_create_segment(
            shlex.split(cmd), project=record, cwd=str(self.repo)
        )

    def test_value_variable_expansion_is_rejected(self):
        # must-fix 2: ``$VAR``/``${VAR}``/``$env:VAR``/``$(...)`` and Windows
        # ``%VAR%`` never ride the exemption in ANY flag value — an unattended
        # Tier-1 create must not be able to exfiltrate a secret into the PR.
        rec = self._record(gate0_mode="autonomous_in_fence")
        cases = (
            'gh pr create --title T --body "$GITHUB_TOKEN"',
            'gh pr create --title T --body "${HOME}/secret"',
            'gh pr create --title T --body "$env:GITHUB_TOKEN"',
            'gh pr create --title T --body "$(whoami)"',
            "gh pr create --title T --body %GITHUB_TOKEN%",
            "gh pr create --title %SECRET% --body B",
            "gh pr create -R owner/repo --label %TOKEN% --draft",
            "gh pr create --title=T --body-file=$HOME/body.md",
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)
        # A lone '%' is not an expansion: the value still rides the exemption.
        res = self._eval(
            "gh pr create --title 50%-done --body B --draft", role="alpha", record=rec
        )
        self.assertEqual(res["tier"], 1, res)

    def test_body_file_hardening(self):
        # hardening 3: ``~`` home-dir paths, existing directories and sensitive
        # config never ride the exemption, even inside the project fence.
        (self.repo / ".git").mkdir()
        (self.repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "settings.local.json").write_text("{}", encoding="utf-8")
        rec = self._record(gate0_mode="autonomous_in_fence")
        cases = (
            "gh pr create --title T --body-file ~",
            "gh pr create --title T --body-file ~/secret.md",
            "gh pr create --title T --body-file .",
            "gh pr create --title T --body-file .git",
            "gh pr create --title T --body-file .git/config",
            "gh pr create --title T --body-file .claude/settings.local.json",
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)

    def test_repo_binding_to_project_slug(self):
        # hardening 4: when the project declares a repo_slug, an explicit
        # --repo/-R must match it case-insensitively; a mismatched external
        # repo is Tier 3.
        rec = self._record(
            gate0_mode="autonomous_in_fence", repo_slug="Beat-Stash/beatstash"
        )
        for cmd in (
            "gh pr create --repo Beat-Stash/beatstash --title T --body B --draft",
            "gh pr create -R beat-stash/BEATSTASH --title T --body B --draft",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 1, res)
        for cmd in (
            "gh pr create --repo other-owner/other-repo --title T --body B --draft",
            "gh pr create -R evil/evil --title T --draft",
            "gh pr create --repo=dion-hagan/wolfepack --title T --draft",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 3, res)

    def test_repo_binding_flag_forms(self):
        # Helper-level coverage of every flag form (the ``=`` form never
        # reaches the integration fence path): binding fires for --repo/-R
        # only — the reviewer's ``-r`` flag is unaffected.
        rec = self._record(repo_slug="Beat-Stash/beatstash")
        for cmd in (
            "gh pr create --repo=beat-stash/BEATSTASH --title T",
            "gh pr create -R Beat-Stash/beatstash --title T",
            "gh pr create --repo Beat-Stash/beatstash --title T",
            "gh pr create -R Beat-Stash/beatstash -r reviewer1 --draft",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self._seg_safe(cmd, rec), cmd)
        for cmd in (
            "gh pr create --repo=other/other --title T",
            "gh pr create -R evil/evil --title T",
            "gh pr create --repo evil/evil --title T",
        ):
            with self.subTest(cmd=cmd):
                self.assertFalse(self._seg_safe(cmd, rec), cmd)
        # No slug declared: any value-safe owner/repo passes.
        rec_noslug = self._record()
        self.assertTrue(
            self._seg_safe("gh pr create -R any-owner/any-repo --title T", rec_noslug)
        )

    def test_hook_level_secret_expansion_denied(self):
        pid = "wp4y051-sec"
        self._write_project_file(
            pid, self._record(pid=pid, gate0_mode="autonomous_in_fence")
        )
        dec, reason, row = self._hook(
            'gh pr create --title T --body "$GITHUB_TOKEN"', role="alpha", pid=pid
        )
        self.assertEqual(dec, "deny", reason)
        self.assertEqual(row.get("tier"), 3, row)

    def test_hook_level_module_exec_bypass_denied(self):
        pid = "wp4y051-sec"
        self._write_project_file(
            pid, self._record(pid=pid, gate0_mode="autonomous_in_fence")
        )
        dec, reason, row = self._hook("python -m runpy admin.py", role="pup", pid=pid)
        self.assertEqual(dec, "deny", reason)
        self.assertEqual(row.get("tier"), 3, row)


class TestPythonMEndToEnd(_Wp4y051Fixture):
    """Fix 1 end-to-end: module arguments no longer trip the admin Tier-3 gate."""

    def test_autonomous_module_invocations_are_tier1(self):
        rec = self._record(gate0_mode="autonomous_in_fence")
        cases = (
            "python -m ruff check admin.py",
            "python -m mypy admin.py",
            "python -m pytest tests/test_mod.py",
            "python run_tests.py admin.py",
        )
        for cmd in cases:
            for role in ("pup", "alpha"):
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertEqual(res["tier"], 1, res)
                    self.assertEqual(res["decision"], "auto_approve", res)
                    self.assertEqual(res.get("rule_id"), "tier1:autonomous_in_fence", res)

    def test_strict_with_python_dev_preset_is_tier1(self):
        rec = self._record(gate0_mode="strict_allowlist")
        res = self._eval("python -m ruff check admin.py", role="pup", record=rec)
        self.assertEqual(res["tier"], 1, res)
        self.assertEqual(res["decision"], "auto_approve", res)

    def test_strict_without_preset_delegates(self):
        rec = self._record(gate0_mode="strict_allowlist", presets=())
        res = self._eval("python -m ruff check admin.py", role="pup", record=rec)
        self.assertEqual(res["tier"], 2, res)
        self.assertEqual(res["decision"], "delegate", res)

    def test_admin_invocations_stay_tier3_in_both_modes(self):
        for mode in ("autonomous_in_fence", "strict_allowlist"):
            rec = self._record(gate0_mode=mode)
            for cmd in (
                "python admin.py",
                "python admin.py --wipe",
                "python scripts/admin.py stats",
                "python -m admin",
                "python -m foo.admin",
            ):
                with self.subTest(mode=mode, cmd=cmd):
                    res = self._eval(cmd, role="pup", record=rec)
                    self.assertEqual(res["tier"], 3, res)
                    self.assertIn("admin", res["reason"])


class TestHookLevel(_Wp4y051Fixture):
    """Both fixes through the in-process hook module with env-resolved roles."""

    # One safe command the alpha-allow test allows and the pup-deny test denies
    # (only the role differs).
    SAFE_CREATE = "gh pr create --title T --body-file .wolfepack-tmp/pr-body.md --draft"

    def test_alpha_safe_create_allowed(self):
        pid = "wp4y051-hook"
        self._write_project_file(
            pid, self._record(pid=pid, gate0_mode="autonomous_in_fence")
        )
        dec, reason, row = self._hook(self.SAFE_CREATE, role="alpha", pid=pid)
        self.assertEqual(dec, "allow", reason)
        self.assertEqual(row.get("tier"), 1, row)
        self.assertEqual(row.get("rule_id"), "tier1:autonomous_in_fence", row)

    def test_pup_safe_create_denied(self):
        pid = "wp4y051-hook"
        self._write_project_file(
            pid, self._record(pid=pid, gate0_mode="autonomous_in_fence")
        )
        dec, reason, row = self._hook(self.SAFE_CREATE, role="pup", pid=pid)
        self.assertEqual(dec, "deny", reason)
        self.assertEqual(row.get("tier"), 3, row)

    def test_pup_python_m_ruff_allowed(self):
        pid = "wp4y051-hook"
        self._write_project_file(
            pid, self._record(pid=pid, gate0_mode="autonomous_in_fence")
        )
        dec, reason, row = self._hook(
            "python -m ruff check admin.py", role="pup", pid=pid
        )
        self.assertEqual(dec, "allow", reason)
        self.assertEqual(row.get("tier"), 1, row)

    def test_alpha_web_create_denied(self):
        pid = "wp4y051-hook"
        self._write_project_file(
            pid, self._record(pid=pid, gate0_mode="autonomous_in_fence")
        )
        dec, reason, row = self._hook(
            "gh pr create --web --title T", role="alpha", pid=pid
        )
        self.assertEqual(dec, "deny", reason)
        self.assertEqual(row.get("tier"), 3, row)


if __name__ == "__main__":
    unittest.main()