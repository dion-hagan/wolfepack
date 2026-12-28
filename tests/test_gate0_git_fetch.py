"""Focused Gate 0 security regression tests for wp-4y0.59 (brg_3bf0cf5185).

Safe non-force, non-prune, non-URL ``git fetch`` for Alpha / Beta / Den Lead in
``autonomous_in_fence`` mode, mirroring the wp-4y0.57 ``git push`` discipline.
This suite is the security regression net for the glm-pro audit: every unsafe
fetch shape must stay denied, Pups must stay read-only, and ``strict_allowlist``
mode must be untouched.

Policy under test (``_git_fetch_autonomous_denial`` in permissions.py):

* Non-Pup roles may ``git fetch`` ONLY when EVERY rule holds:
    - every flag is on the strict safe allow-list (``-q``/``--quiet``,
      ``-v``/``--verbose``, ``--no-tags``, ``--no-auto-gc``,
      ``--no-recurse-submodules``, ``--dry-run``, ``-n``, ``--porcelain``,
      ``--atomic``) or is ``--depth=<N>`` / ``--depth <N>`` with a positive
      integer;
    - after an optional ``--`` separator (review S2: every token past it is a
      positional name, never a flag), positional args are none — a bare
      ``git fetch`` fetches ONLY the current branch's single configured
      upstream remote (default ``origin``), never every remote — or one safe
      remote NAME (``_GIT_PUSH_REMOTE_NAME_RE`` — never a URL / path /
      traversal), optionally followed by plain ref names (no ``+`` force,
      no ``:`` refmap, no ``..`` revision range);
    - a ``git -C <dir>`` / ``--work-tree <dir>`` target is fence-checked as a
      WRITE (review M3): fetch writes ``FETCH_HEAD`` / ``refs/remotes/*`` /
      the object store into the target repo, so an out-of-fence target fails
      closed while an in-fence one stays allowed.
* Everything else is a Tier-2 delegate (out-of-fence ``-C`` targets are Tier-3
  fence violations). ``--force``/``-f``/``--mirror``/``--upload-pack``/``-o``
  and unsafe global flags (``-c``, ``--git-dir``, ``--exec-path``,
  ``--config-env``) are already denied upstream; Pups never reach the fetch
  branch (the read-only guard gates them).
* ``strict_allowlist`` mode is NOT touched by this change (fetch there is
  governed solely by the legacy preset/allow-list path).

Isolation: ``install_test_sandbox()`` runs BEFORE any wolfeden import; every
hook-level evaluation redirects both audit-log env keys into its temp fixture
so the live ``~/.wolfepack/gate0-tool-audit.jsonl`` is never touched. Follows
the hermetic pattern of ``tests/test_gate0_alpha_friction.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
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

#: Environment variables that could leak host/session state into a hook
#: evaluation; the hook-level tests always set their own values right after
#: dropping these (same list as the wp-4y0.51 / wp-4y0.57 acceptance suites).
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
    spec = importlib.util.spec_from_file_location("pretooluse_gate0_wp4y059", str(HOOK_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load hook module from {HOOK_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()


class _Wp4y059Fixture(unittest.TestCase):
    """Shared sandbox: a project repo root, an out-of-fence dir and a store dir.

    Layout::

        {TMP}/repo         app.py, .git/config
        {TMP}/outside      secret.txt (out of fence)
        {TMP}/projects     persisted permissions store dir
    """

    PRESETS = ("git-local", "python-dev", "shell-inspect", "app-ops")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gate0-wp4y059-")
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir(parents=True)
        (self.repo / ".git").mkdir()
        (self.repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        self.outside = self.tmp_path / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("top secret\n", encoding="utf-8")
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.audit_log = self.tmp_path / "gate0-audit.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def _record(
        self,
        pid: str = "wp4y059-proj",
        *,
        gate0_mode: str | None = None,
        presets: tuple | None = None,
    ) -> dict:
        delegation: dict = {"presets": list(self.PRESETS if presets is None else presets)}
        if gate0_mode is not None:
            delegation["gate0_mode"] = gate0_mode
        return {
            "id": pid,
            "root_cwd": str(self.repo),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": delegation,
        }

    def _eval(
        self,
        cmd: str,
        *,
        role: str | None,
        record: dict | None,
        cwd: pathlib.Path | None = None,
    ) -> dict:
        return _permissions.evaluate_project_permission(
            record,
            "Bash",
            {"command": cmd},
            cwd=str(cwd if cwd is not None else self.repo),
            projects_dir=str(self.projects_dir),
            caller_role=role,
        )

    def _write_project_file(self, pid: str, record: dict):
        pdir = self.projects_dir / pid
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "project.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )

    def _hook_bash(self, cmd: str, *, role: str, pid: str, record: dict | None = None):
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        env["WOLFEDEN_PROJECT_ID"] = pid
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        env["WOLFEDEN_ROLE"] = role
        env["WOLFEDEN_THREAD_ID"] = f"harness:wp-4y0-59-{role}"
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


# Roles that are NOT Pups — every one may run a safe fetch autonomously.
LEAD_ROLES = ("alpha", "den_lead", "beta")
# Roles the read-only guard must keep blocking from ANY network git.
PUP_ROLES = ("pup", "reviewer", "worker")


# ---------------------------------------------------------------------------
# Positive cases — safe fetch shapes ride Tier 1 for every non-Pup role
# ---------------------------------------------------------------------------
class TestGitFetchSafeAllowlist(_Wp4y059Fixture):
    """Safe non-force fetch shapes are auto-approved for Alpha/Beta/Den Lead."""

    SAFE_COMMANDS = (
        "git fetch",
        "git fetch origin",
        "git fetch origin main",
        "git fetch --quiet origin",
        "git fetch -q origin",
        "git fetch -v origin",
        "git fetch --verbose origin",
        "git fetch --no-tags origin",
        "git fetch --no-auto-gc origin",
        "git fetch --no-recurse-submodules origin",
        "git fetch --dry-run origin",
        "git fetch -n origin",
        "git fetch --porcelain origin",
        "git fetch --atomic origin",
        "git fetch --depth=1 origin",
        "git fetch --depth 5 origin",
        "git fetch --depth=3 origin main",
        "git fetch --quiet --no-tags --dry-run origin main",
        "git fetch origin torin/wp-4y0-59-feat",
        "git fetch origin refs/heads/main",
        "git fetch origin refs/tags/v1",
        "git fetch origin main torin/feat",
        "git fetch upstream",
        "git fetch origin --depth=1",
    )

    def test_safe_fetch_is_tier1_for_every_lead_role(self):
        rec = self._record()
        for cmd in self.SAFE_COMMANDS:
            for role in LEAD_ROLES:
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertEqual(res["tier"], 1, res.get("reason"))
                    self.assertEqual(res["decision"], "auto_approve")

    def test_safe_fetch_is_tier1_without_app_ops_preset(self):
        # The whole point of wp-4y0.59: a Lead Alpha on a project WITHOUT the
        # app-ops preset can still run a safe fetch (Vela / #beatstash friction).
        rec = self._record("wp4y059-noapp", presets=("git-local", "python-dev", "shell-inspect"))
        for cmd in ("git fetch", "git fetch origin", "git fetch origin main"):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 1, res.get("reason"))


# ---------------------------------------------------------------------------
# Pups / reviewers / workers stay read-only — NO network fetch for them
# ---------------------------------------------------------------------------
class TestGitFetchPupBlocked(_Wp4y059Fixture):
    """The Pup read-only guard fires before the fetch branch for every role."""

    def test_pup_roles_cannot_fetch(self):
        rec = self._record()
        for cmd in (
            "git fetch",
            "git fetch origin",
            "git fetch --quiet origin",
            "git fetch --dry-run origin",
            "git fetch origin main",
        ):
            for role in PUP_ROLES:
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertNotEqual(res["tier"], 1, res.get("reason"))
                    self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# Unsafe flags stay denied (Tier 2 delegate)
# ---------------------------------------------------------------------------
class TestGitFetchUnsafeFlagsDenied(_Wp4y059Fixture):
    """Every dangerous / unrecognized fetch flag is a Tier-2 delegate."""

    def test_force_and_dangerous_flags_denied(self):
        rec = self._record()
        for cmd in (
            "git fetch --force origin",
            "git fetch -f origin",
            "git fetch --prune origin",
            "git fetch -p origin",
            "git fetch --prune-tags origin",
            "git fetch -P origin",
            "git fetch --all",
            "git fetch --multiple origin main",
            "git fetch --mirror origin",
            "git fetch --tags origin",
            "git fetch -t origin",
            "git fetch --update-head-ok origin",
            "git fetch -u origin",
            "git fetch --write-fetch-head origin",
            "git fetch --jobs=4 origin",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)

    def test_external_program_and_server_flags_denied(self):
        rec = self._record()
        for cmd in (
            "git fetch --upload-pack=evil origin",
            "git fetch --exec=evil origin",
            "git fetch --receive-pack=evil origin",
            "git fetch -o ci.skip origin",
            "git fetch --server-option=x origin",
            "git fetch --config=x origin",
            "git fetch --filter=blob:none origin",
            "git fetch --refmap=x origin",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)

    def test_unrecognized_flags_denied(self):
        rec = self._record()
        for cmd in (
            "git fetch --foo origin",
            "git fetch -x origin",
            "git fetch --shallow-since=1.day origin",
            "git fetch -qn origin",  # short-flag cluster is not on the allow-list
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# Unsafe remotes stay denied (Tier 2 delegate / Tier 3 fence)
# ---------------------------------------------------------------------------
class TestGitFetchUnsafeRemotesDenied(_Wp4y059Fixture):
    """URL / path / traversal remotes are never an autonomous fetch source."""

    def test_url_and_path_remotes_denied(self):
        rec = self._record()
        for cmd in (
            "git fetch https://github.com/x/y.git",
            "git fetch http://evil.com/x.git",
            "git fetch ssh://evil.com/x.git",
            "git fetch git@evil.com:x/y.git",
            "git fetch file:///etc/passwd",
            "git fetch ../evil.git",
            "git fetch ./rel/evil.git",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# Unsafe refspecs stay denied (Tier 2 delegate)
# ---------------------------------------------------------------------------
class TestGitFetchUnsafeRefspecsDenied(_Wp4y059Fixture):
    """Force / refmap / revision-range refspecs could rewrite a local ref."""

    def test_force_and_refmap_refspecs_denied(self):
        rec = self._record()
        for cmd in (
            "git fetch origin +main:main",
            "git fetch origin +refs/heads/*:refs/remotes/origin/*",
            "git fetch origin HEAD:main",
            "git fetch origin main:main",
            "git fetch origin main:torin/feat",
            "git fetch origin torin/feat:main",
            "git fetch origin :main",
            "git fetch origin main..feat",
            "git fetch origin HEAD~1",
            "git fetch origin feature^",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# --depth value validation
# ---------------------------------------------------------------------------
class TestGitFetchDepthValidation(_Wp4y059Fixture):
    """--depth is safe ONLY with a positive-integer value."""

    def test_valid_depth_is_tier1(self):
        rec = self._record()
        for cmd in (
            "git fetch --depth=1 origin",
            "git fetch --depth 1 origin",
            "git fetch --depth 5 origin",
            "git fetch --depth=42",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertEqual(res["tier"], 1, res.get("reason"))

    def test_invalid_depth_denied(self):
        rec = self._record()
        for cmd in (
            "git fetch --depth=0 origin",
            "git fetch --depth=-1 origin",
            "git fetch --depth=abc origin",
            "git fetch --depth origin",  # missing value
            "git fetch --depth= origin",
            "git fetch --depth 0 origin",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# Review M3: the -C / --work-tree fence — fetch WRITES FETCH_HEAD /
# refs/remotes/* / the object store into the target repo, so an out-of-fence
# target must fail the WRITE fence, not the (weaker) read fence.
# ---------------------------------------------------------------------------
class TestGitFetchCDirWriteFence(_Wp4y059Fixture):
    """``git -C <dir> fetch`` with an out-of-fence <dir> is never auto-approved."""

    def test_out_of_fence_c_dir_fetch_denied(self):
        rec = self._record()
        outside = str(self.outside)
        for cmd in (
            f"git -C {outside} fetch",
            f"git -C {outside} fetch origin",
            f"git -C {outside} fetch origin main",
            f"git --work-tree={outside} fetch origin",
            f"git --work-tree {outside} fetch origin",
        ):
            for role in ("alpha", "beta"):
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    # Fence violations surface as tier 3 (human_only); either
                    # way an out-of-fence fetch target must NEVER ride tier 1.
                    self.assertNotEqual(res["tier"], 1, res.get("reason"))
                    self.assertGreaterEqual(res["tier"], 2)

    def test_in_fence_c_dir_fetch_allowed(self):
        # The project root and relative in-fence paths stay tier 1: a fetch
        # inside the fence only writes the project's own FETCH_HEAD / refs.
        rec = self._record()
        for cmd in (
            f"git -C {self.repo} fetch origin",
            f"git -C {self.repo} fetch",
            "git -C . fetch origin",
        ):
            for role in LEAD_ROLES:
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertEqual(res["tier"], 1, res.get("reason"))


# ---------------------------------------------------------------------------
# Review S2: the ``--`` positional separator
# ---------------------------------------------------------------------------
class TestGitFetchPositionalSeparator(_Wp4y059Fixture):
    """``git fetch -- <name>``: everything past ``--`` is a positional name."""

    def test_separator_with_safe_remote_allowed(self):
        rec = self._record()
        for cmd in (
            "git fetch -- origin",
            "git fetch --quiet -- origin",
            "git fetch -- origin main",
        ):
            for role in LEAD_ROLES:
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertEqual(res["tier"], 1, res.get("reason"))

    def test_separator_does_not_smuggle_flags_or_urls(self):
        rec = self._record()
        for cmd in (
            "git fetch -- --prune",
            "git fetch -- --prune origin",
            "git fetch -- --all",
            "git fetch -- https://example.com/r.git",
            "git fetch -- ../evil.git",
            "git fetch -- +main:main",
        ):
            for role in ("alpha", "beta"):
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertNotEqual(res["tier"], 1, res.get("reason"))
                    self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# Unsafe GLOBAL flags before ``fetch`` (upstream deny — regression pins)
# ---------------------------------------------------------------------------
class TestGitFetchUnsafeGlobalFlagsDenied(_Wp4y059Fixture):
    """``-c`` / ``--git-dir`` / ``--exec-path`` / ``--config-env`` before
    ``fetch`` can escape the repository or execute arbitrary code — always
    denied upstream, for every role, before the fetch allow-list is reached."""

    def test_unsafe_global_flags_before_fetch_denied(self):
        rec = self._record()
        for cmd in (
            "git -c core.sshCommand=evil fetch origin",
            "git --git-dir=/tmp/evil.git fetch origin",
            "git --exec-path=/usr/libexec/git-core fetch origin",
            "git --config-env=http.proxy=EVIL fetch origin",
        ):
            for role in ("alpha", "beta"):
                with self.subTest(cmd=cmd, role=role):
                    res = self._eval(cmd, role=role, record=rec)
                    self.assertNotEqual(res["tier"], 1, res.get("reason"))
                    self.assertGreaterEqual(res["tier"], 2)


# ---------------------------------------------------------------------------
# strict_allowlist mode is UNCHANGED by wp-4y0.59
# ---------------------------------------------------------------------------
class TestGitFetchStrictModeUnchanged(_Wp4y059Fixture):
    """The autonomous fetch branch never runs under strict_allowlist."""

    def test_strict_without_git_preset_denies_fetch(self):
        rec = self._record(
            "wp4y059-strict",
            gate0_mode="strict_allowlist",
            presets=("shell-inspect", "python-dev"),  # no git-local / app-ops
        )
        for cmd in ("git fetch", "git fetch origin", "git fetch origin main"):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="alpha", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertEqual(res["decision"], "delegate")

    def test_strict_with_git_local_preset_unchanged(self):
        # git-local already allow-lists fetch in strict mode (legacy path); this
        # must be IDENTICAL before and after wp-4y0.59 (preset match, not the
        # autonomous branch).
        rec = self._record(
            "wp4y059-strict-gitlocal",
            gate0_mode="strict_allowlist",
            presets=("git-local",),
        )
        res = self._eval("git fetch origin", role="alpha", record=rec)
        self.assertEqual(res["tier"], 1, res.get("reason"))
        self.assertEqual(res.get("matched_preset"), "git-local")


# ---------------------------------------------------------------------------
# app-ops no longer grants UNSAFE fetch in autonomous mode (hardening)
# ---------------------------------------------------------------------------
class TestGitFetchAppOpsHardening(_Wp4y059Fixture):
    """The strict allow-list is stricter than app-ops: unsafe fetch is denied
    even on a project that has the app-ops preset."""

    def test_unsafe_fetch_denied_even_with_app_ops(self):
        rec = self._record()  # PRESETS includes app-ops
        self.assertIn("app-ops", rec["permission_delegation"]["presets"])
        for cmd in (
            "git fetch --prune origin",
            "git fetch --all",
            "git fetch --tags origin",
            "git fetch https://evil.com/x.git",
            "git fetch origin +main:main",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd, role="beta", record=rec)
                self.assertNotEqual(res["tier"], 1, res.get("reason"))
                self.assertGreaterEqual(res["tier"], 2)

    def test_pull_still_app_ops_gated(self):
        # wp-4y0.59 only carves out `fetch`; `pull` stays app-ops-gated.
        with_app = self._record("wp4y059-app")
        no_app = self._record(
            "wp4y059-noapp", presets=("git-local", "python-dev", "shell-inspect")
        )
        res = self._eval("git pull", role="beta", record=with_app)
        self.assertEqual(res["tier"], 1, res.get("reason"))
        res = self._eval("git pull", role="beta", record=no_app)
        self.assertNotEqual(res["tier"], 1, res.get("reason"))


# ---------------------------------------------------------------------------
# Hook-level end-to-end
# ---------------------------------------------------------------------------
class TestGitFetchHookEndToEnd(_Wp4y059Fixture):
    """The real hooked-Pup subprocess path allows safe fetch and denies the rest."""

    def test_safe_fetch_allowed_and_unsafe_denied(self):
        self._write_project_file("wp4y059-proj", self._record())
        dec, reason, _row = self._hook_bash(
            "git fetch origin main", role="alpha", pid="wp4y059-proj"
        )
        self.assertEqual(dec, "allow", reason)
        dec, reason, _row = self._hook_bash(
            "git fetch --prune origin", role="alpha", pid="wp4y059-proj"
        )
        self.assertEqual(dec, "deny", reason)
        dec, reason, _row = self._hook_bash(
            "git fetch origin +main:main", role="den_lead", pid="wp4y059-proj"
        )
        self.assertEqual(dec, "deny", reason)

    def test_pup_fetch_denied_at_hook(self):
        self._write_project_file("wp4y059-proj", self._record())
        dec, reason, _row = self._hook_bash(
            "git fetch origin", role="pup", pid="wp4y059-proj"
        )
        self.assertEqual(dec, "deny", reason)


if __name__ == "__main__":
    unittest.main()