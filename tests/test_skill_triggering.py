"""Hermetic tests for the wp-36c.4 deterministic skill triggering.

Covers all three layers of the skill-triggering stack inside
``tempfile.TemporaryDirectory`` fixtures (temp nudge state dir, temp Gate-0
audit log, temp fixture skill trees) -- the live ``~/.wolfepack`` and the real
system temp dir are never read or written:

* Layer 1 -- ``hooks/skill_nudge.py``: unit tests for the pure
  ``evaluate_bead_ref_nudge`` helper (``git commit`` / ``gh pr create``
  detection, Bead-ID and ``Bead:`` suppression, once-per-(session, kind)
  idempotence, state-dir resolution precedence, traversal-proof hashed
  filenames, fail-safe behavior), plus Gate-0 integration through
  ``evaluate_hook_payload``: an allowed commit without a Bead ref carries the
  non-blocking ``additionalContext`` nudge once per session, a Tier-3 denied
  ``gh pr create`` stays denied with no nudge, and a Pup-role git commit
  (Tier-2 deny) never nudges -- the nudge only ever rides ALLOW verdicts.
* Layer 2 -- ``packages/wolfeden/skill_catalog.py``: frontmatter parsing
  (inline list, comma string, block list, omitted-roles default-to-all),
  repo catalog load, and ``filter_skills_for_role`` role scoping -- the six
  Alpha-only skills never reach pup/beta/reviewer, while shared skills stay
  visible to everyone. ``scripts/sync-skills.py`` validation: every repo
  skill validates cleanly and unknown role names are rejected while omitted
  ``roles:`` stays 100% backward compatible.
* Layer 3 -- ``build_user_side_skill_hints``: deterministic Bead-label /
  prompt-intent mapping, the strict ``max_hints=2`` cap in trigger-map
  order, role filtering (a pup is never offered project-bridge /
  release-blog / retro), word-boundary label matching, and
  ``mutates_system_prompt`` always ``False`` (KV-cache-safe user-side
  prefixing only).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
HOOKS_DIR = ROOT / "hooks"
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
NUDGE_PATH = HOOKS_DIR / "skill_nudge.py"
CATALOG_PATH = WOLFEDEN_DIR / "skill_catalog.py"
SYNC_SKILLS_PATH = ROOT / "scripts" / "sync-skills.py"
HOOK_PATH = HOOKS_DIR / "pretooluse-gate0.py"
for _p in (str(WOLFEDEN_DIR), str(HOOKS_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_nudge = _load_module("skill_nudge_under_test", NUDGE_PATH)
_catalog = _load_module("skill_catalog_under_test", CATALOG_PATH)
sync_skills = _load_module("sync_skills_skill_triggering", SYNC_SKILLS_PATH)
_HOOK = _load_module("pretooluse_gate0_skill_nudge", HOOK_PATH)

#: The six skills whose ``roles:`` frontmatter scopes them to Alpha/Den Lead.
ALPHA_ONLY_SKILLS = frozenset(
    {
        "project-bridge",
        "init",
        "release-blog",
        "standing-rules",
        "retro",
        "wolfeden-cards-and-fleet",
    }
)
#: Sample of shared skills that carry no ``roles:`` field (visible to all).
SHARED_SKILL_SAMPLES = (
    "beads-tasks",
    "source-index",
    "delegate-worker",
    "faq",
    "glossary",
    "task-recovery",
    "ui-ux-deep-dive",
)
ALL_ROLES_SORTED = ["alpha", "beta", "den_lead", "pup", "reviewer"]

_HINT_LINE_RE = re.compile(
    r"^\[Skill Hint: load ([a-z0-9-]+) \(skills/([a-z0-9-]+)/SKILL\.md\) - .+: .+\]$"
)


def _write_project(projects_dir: pathlib.Path, project_id: str, root_cwd: pathlib.Path, presets):
    proj_dir = projects_dir / project_id
    proj_dir.mkdir(parents=True, exist_ok=True)
    proj = {
        "id": project_id,
        "root_cwd": str(root_cwd),
        "isolation_mode": "write_fenced",
        "extra_dirs": [],
        "permission_delegation": {"presets": list(presets)},
    }
    (proj_dir / "project.json").write_text(json.dumps(proj, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Layer 1: the pure skill_nudge helper
# ---------------------------------------------------------------------------


class Layer1BeadRefNudgeHelperTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.state_dir = self.tmp_path / "nudge-state"

    def tearDown(self):
        self._tmp.cleanup()

    def _evaluate(self, command, *, tool="Bash", session="unit-session", **kw):
        kw.setdefault("state_dir", self.state_dir)
        return _nudge.evaluate_bead_ref_nudge(tool, {"command": command}, session_key=session, **kw)

    def _state_files(self):
        if not self.state_dir.exists():
            return []
        return sorted(self.state_dir.iterdir())

    def _read_state(self):
        files = self._state_files()
        self.assertEqual(len(files), 1, f"expected exactly one state file, got {files}")
        return json.loads(files[0].read_text(encoding="utf-8"))

    # -- the nudge text is the documented one --------------------------------

    def test_nudge_text_matches_the_documented_string(self):
        self.assertEqual(
            _nudge.NUDGE_TEXT,
            "[SKILL NUDGE: beads-tasks] Consider referencing the active Bead ID "
            "(e.g. (wp-xxx) or Bead: wp-xxx) in your commit/PR message and linking it "
            "via POST /api/beads/<id>/links (see skills/beads-tasks/SKILL.md).",
        )

    # -- git commit detection and once-per-session idempotence ----------------

    def test_git_commit_without_bead_ref_nudges_once_then_silence(self):
        first = self._evaluate('git commit -m "fix the flake"', session="commit-s1")
        self.assertEqual(first, {"nudge": _nudge.NUDGE_TEXT, "kind": "git_commit"})
        # Second commit in the same session: allowed to nudge again? No -- silent.
        second = self._evaluate('git commit -m "polish docs"', session="commit-s1")
        self.assertIsNone(second)
        state = self._read_state()
        self.assertEqual(set(state.keys()), {"session_key", "updated_at", "nudged_kinds"})
        self.assertEqual(state["nudged_kinds"], ["git_commit"])
        self.assertEqual(state["session_key"], "commit-s1")

    def test_a_different_session_nudges_independently(self):
        self.assertIsNotNone(self._evaluate('git commit -m "fix the flake"', session="sess-a"))
        self.assertIsNotNone(self._evaluate('git commit -m "fix the flake"', session="sess-b"))
        self.assertIsNone(self._evaluate('git commit -m "fix the flake"', session="sess-a"))
        self.assertEqual(len(self._state_files()), 2)

    def test_git_commit_with_leading_flags_still_detected(self):
        # NOTE: the flag must not contain a bead-like token ("no-pager" would
        # match the Bead-ID regex and suppress the nudge by design).
        res = self._evaluate('git --paginate commit -m "fix the flake"', session="flags-s")
        self.assertIsNotNone(res)
        self.assertEqual(res["kind"], "git_commit")

    # -- gh pr create detection and per-kind independence ---------------------

    def test_gh_pr_create_nudges_as_its_own_kind(self):
        res = self._evaluate('gh pr create --title "ship it" --body "notes"', session="gh-s1")
        self.assertEqual(res, {"nudge": _nudge.NUDGE_TEXT, "kind": "gh_pr_create"})
        self.assertIsNone(self._evaluate('gh pr create --title "again"', session="gh-s1"))

    def test_kinds_are_independent_within_one_session(self):
        res_gh = self._evaluate('gh pr create --title "ship it" --body "notes"', session="kinds-s")
        self.assertEqual(res_gh["kind"], "gh_pr_create")
        res_git = self._evaluate('git commit -m "polish"', session="kinds-s")
        self.assertEqual(res_git["kind"], "git_commit")
        self.assertIsNone(self._evaluate('gh pr create --title "again"', session="kinds-s"))
        self.assertIsNone(self._evaluate('git commit -m "again"', session="kinds-s"))
        self.assertEqual(sorted(self._read_state()["nudged_kinds"]), ["gh_pr_create", "git_commit"])

    def test_both_kinds_in_one_command_emit_in_kind_order(self):
        cmd = 'git commit -m "ship" && gh pr create --title "t" --body "n"'
        first = self._evaluate(cmd, session="both-s")
        self.assertEqual(first["kind"], "git_commit")
        second = self._evaluate(cmd, session="both-s")
        self.assertEqual(second["kind"], "gh_pr_create")
        self.assertIsNone(self._evaluate(cmd, session="both-s"))

    # -- Bead ref suppression --------------------------------------------------

    def test_bead_id_in_command_suppresses_and_writes_no_state(self):
        for cmd in (
            'git commit -m "feat: parser for (wp-36c.4)"',
            'git commit -m "fix bs-doa.1"',
            'gh pr create --title "wp-8zf work" --body "n"',
        ):
            with self.subTest(cmd=cmd):
                session = "suppress-" + hashlib.sha256(cmd.encode()).hexdigest()[:8]
                self.assertIsNone(self._evaluate(cmd, session=session))
        self.assertEqual(self._state_files(), [], "suppressed nudges must not write state")

    def test_bead_label_marker_suppresses_even_without_an_id(self):
        self.assertIsNone(
            self._evaluate('git commit -m "note" -m "Bead: wp-36c.4"', session="label-s1")
        )
        self.assertIsNone(self._evaluate('git commit -m "cleanup" -m "Bead:"', session="label-s2"))
        self.assertEqual(self._state_files(), [])

    def test_plain_english_hyphenated_words_do_not_suppress_nudge(self):
        cmd = 'git commit -m "fix non-blocking fail-closed read-bloat sign-in per-row flow"'
        res = self._evaluate(cmd, session="hyphen-english-s")
        self.assertEqual(res, {"nudge": _nudge.NUDGE_TEXT, "kind": "git_commit"})

    # -- read-only inspection is ignored --------------------------------------

    def test_readonly_commands_never_nudge(self):
        for cmd in (
            "git status",
            "git log --oneline -5",
            "git diff --stat",
            "gh pr view 12",
            "gh pr list",
            "gh pr checks 5",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._evaluate(cmd, session="ro-s"))
        self.assertEqual(self._state_files(), [])

    # -- tool names and input shapes -------------------------------------------

    def test_shell_tool_aliases_and_case_all_work(self):
        for tool in ("Bash", "bash", "powershell", "PowerShell", "run_command"):
            with self.subTest(tool=tool):
                res = self._evaluate('git commit -m "fix the flake"', tool=tool, session=f"tool-{tool}")
                self.assertIsNotNone(res, tool)
                self.assertEqual(res["kind"], "git_commit")

    def test_non_shell_tools_are_ignored(self):
        for tool in ("Read", "Edit", "Grep", "Skill", "mcp__x__y", ""):
            with self.subTest(tool=tool):
                self.assertIsNone(
                    self._evaluate('git commit -m "fix the flake"', tool=tool, session=f"nt-{tool}")
                )
        self.assertEqual(self._state_files(), [])

    def test_cmd_key_is_accepted_when_command_absent(self):
        res = _nudge.evaluate_bead_ref_nudge(
            "Bash",
            {"command": "", "cmd": 'gh pr create --title "t"'},
            session_key="cmd-key-s",
            state_dir=self.state_dir,
        )
        self.assertEqual(res, {"nudge": _nudge.NUDGE_TEXT, "kind": "gh_pr_create"})

    def test_malformed_inputs_return_none_and_never_raise(self):
        cases = (
            ("Bash", None),
            ("Bash", "not-a-dict"),
            ("Bash", {}),
            ("Bash", {"command": "   "}),
            ("Bash", {"command": 123}),
            ("Bash", {"command": "git status"}),
            ("", {"command": 'git commit -m "x"'}),
            (None, {"command": 'git commit -m "x"'}),
        )
        for tool, tool_input in cases:
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertIsNone(
                    _nudge.evaluate_bead_ref_nudge(tool, tool_input, session_key="mal-s", state_dir=self.state_dir)
                )
        # A commit command but no session key: nothing to key state on -> skip.
        self.assertIsNone(
            _nudge.evaluate_bead_ref_nudge("Bash", {"command": 'git commit -m "x"'}, session_key="", state_dir=self.state_dir)
        )
        self.assertIsNone(
            _nudge.evaluate_bead_ref_nudge("Bash", {"command": 'git commit -m "x"'}, session_key=None, state_dir=self.state_dir)
        )
        self.assertEqual(self._state_files(), [])

    # -- state dir resolution precedence ---------------------------------------

    def test_explicit_state_dir_wins_over_env_var(self):
        env_dir = self.tmp_path / "env-state"
        res = _nudge.evaluate_bead_ref_nudge(
            "Bash",
            {"command": 'git commit -m "fix the flake"'},
            session_key="prec-s",
            env={"WOLFEPACK_SKILL_NUDGE_STATE_DIR": str(env_dir)},
            state_dir=self.state_dir,
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(self._state_files()), 1)
        self.assertFalse(env_dir.exists(), "explicit state_dir must win over the env var")

    def test_env_dict_state_dir_is_used_when_no_explicit_arg(self):
        env_dir = self.tmp_path / "env-state"
        res = _nudge.evaluate_bead_ref_nudge(
            "Bash",
            {"command": 'git commit -m "fix the flake"'},
            session_key="env-s",
            env={"WOLFEPACK_SKILL_NUDGE_STATE_DIR": str(env_dir)},
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(list(env_dir.iterdir())), 1)

    def test_os_environ_state_dir_used_when_env_is_none(self):
        os_env_dir = self.tmp_path / "os-env-state"
        with mock.patch.dict(os.environ, {"WOLFEPACK_SKILL_NUDGE_STATE_DIR": str(os_env_dir)}):
            res = _nudge.evaluate_bead_ref_nudge(
                "Bash", {"command": 'git commit -m "fix the flake"'}, session_key="osen-s", env=None
            )
        self.assertIsNotNone(res)
        self.assertEqual(len(list(os_env_dir.iterdir())), 1)

    def test_default_tempdir_fallback(self):
        fake_tmp = self.tmp_path / "fake-tmp"
        with mock.patch.object(_nudge.tempfile, "gettempdir", return_value=str(fake_tmp)):
            res = _nudge.evaluate_bead_ref_nudge(
                "Bash", {"command": 'gh pr create --title "t"'}, session_key="dflt-s", env={}
            )
        self.assertIsNotNone(res)
        default_dir = fake_tmp / "wolfepack-skill-nudge"
        self.assertTrue(default_dir.is_dir())
        self.assertEqual(len(list(default_dir.iterdir())), 1)

    # -- fail-safe behavior ------------------------------------------------------

    def test_unwritable_state_dir_still_nudges_and_never_raises(self):
        blocker = self.tmp_path / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        res = _nudge.evaluate_bead_ref_nudge(
            "Bash", {"command": 'git commit -m "fix the flake"'}, session_key="blk-s", state_dir=blocker
        )
        # The nudge itself still fires; only the once-per-session memory is lost.
        self.assertEqual(res, {"nudge": _nudge.NUDGE_TEXT, "kind": "git_commit"})

    def test_corrupt_state_file_recovers_by_nudging_again(self):
        self.assertIsNotNone(self._evaluate('git commit -m "fix the flake"', session="corrupt-s"))
        (self._state_files())[0].write_text("{not json", encoding="utf-8")
        self.assertIsNotNone(self._evaluate('git commit -m "fix the flake"', session="corrupt-s"))
        self.assertIsNone(self._evaluate('git commit -m "fix the flake"', session="corrupt-s"))

    def test_traversal_style_session_key_stays_inside_state_dir(self):
        session = "../../evil/key:x"
        res = self._evaluate('git commit -m "fix the flake"', session=session)
        self.assertIsNotNone(res)
        files = self._state_files()
        self.assertEqual(len(files), 1)
        digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(files[0].name, f"evil_key_x-{digest}.json")
        self.assertEqual(files[0].parent, self.state_dir)
        self.assertFalse((self.tmp_path / "evil").exists())
        meta = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertNotIn("/", meta["session_key"])
        self.assertNotIn(":", meta["session_key"])


# ---------------------------------------------------------------------------
# Layer 1: Gate-0 integration (nudge rides ALLOW verdicts only)
# ---------------------------------------------------------------------------


class Gate0BeadRefNudgeIntegrationTests(unittest.TestCase):
    PRESETS = ("git-local", "python-dev")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.proj_root = self.tmp_path / "repo"
        self.proj_root.mkdir()
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.project_id = "skill-nudge-proj"
        _write_project(self.projects_dir, self.project_id, self.proj_root, self.PRESETS)
        self.nudge_state = self.tmp_path / "nudge-state"
        # NOTE: WOLFEDEN_ROLE must NOT be a _PUP_ROLES member -- a pup/reviewer
        # session has git-local downgraded to git-readonly, which turns the
        # plain `git commit` allow path into a Tier-2 deny (covered separately).
        self.env = {
            "WOLFEDEN_PROJECT_ID": self.project_id,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEDEN_ROLE": "beta",
            # Keep every write inside the temp fixture, never live ~/.wolfepack.
            "WOLFEDEN_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
            "WOLFEPACK_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
            "WOLFEPACK_SKILL_NUDGE_STATE_DIR": str(self.nudge_state),
            "WOLFEPACK_READ_BLOAT_STATE_DIR": str(self.tmp_path / "read-bloat-state"),
            "WOLFEPACK_READ_BLOAT_LOG": str(self.tmp_path / "read-bloat.jsonl"),
        }

    def tearDown(self):
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------------------

    def _hook(self, tool_name, tool_input, *, session=None, env=None, cwd=None):
        payload = {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "cwd": str(cwd) if cwd is not None else str(self.proj_root),
        }
        if session is not None:
            payload["session_id"] = session
        return _HOOK.evaluate_hook_payload(payload, env=env if env is not None else self.env)

    def _decision(self, res):
        out = res["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        return out.get("permissionDecision"), out.get("permissionDecisionReason", "")

    def _additional(self, res):
        return res["hookSpecificOutput"].get("additionalContext")

    def _state_files(self):
        if not self.nudge_state.exists():
            return []
        return sorted(self.nudge_state.iterdir())

    def _allow_result(self, additional=None):
        res = _HOOK._allow("test allow")
        if additional is not None:
            res["hookSpecificOutput"]["additionalContext"] = additional
        return res

    # -- allowed commits carry the nudge once per session ------------------------

    def test_allowed_commit_without_bead_ref_gets_nudge_once(self):
        first = self._hook("Bash", {"command": 'git commit -m "fix the flake"'}, session="int-s1")
        decision, _reason = self._decision(first)
        self.assertEqual(decision, "allow")
        self.assertEqual(self._additional(first), _nudge.NUDGE_TEXT)
        second = self._hook("Bash", {"command": 'git commit -m "polish docs"'}, session="int-s1")
        self.assertEqual(self._decision(second)[0], "allow")
        self.assertFalse(self._additional(second))
        self.assertEqual(len(self._state_files()), 1)

    def test_bead_ref_commit_skips_nudge_and_keeps_the_session_budget(self):
        res_ref = self._hook(
            "Bash", {"command": 'git commit -m "feat: parser for (wp-36c.4)"'}, session="budget-s"
        )
        self.assertEqual(self._decision(res_ref)[0], "allow")
        self.assertFalse(self._additional(res_ref))
        self.assertEqual(self._state_files(), [], "a suppressed nudge must not consume the budget")
        res_plain = self._hook("Bash", {"command": 'git commit -m "fix the flake"'}, session="budget-s")
        self.assertEqual(self._additional(res_plain), _nudge.NUDGE_TEXT)

    def test_readonly_git_is_allowed_without_nudge(self):
        res = self._hook("Bash", {"command": "git status"}, session="ro-s")
        self.assertEqual(self._decision(res)[0], "allow")
        self.assertFalse(self._additional(res))
        res2 = self._hook("Bash", {"command": "git log --oneline -5"}, session="ro-s")
        self.assertEqual(self._decision(res2)[0], "allow")
        self.assertFalse(self._additional(res2))
        self.assertEqual(self._state_files(), [])

    def test_sessions_are_independent_through_gate0(self):
        a = self._hook("Bash", {"command": 'git commit -m "fix the flake"'}, session="sess-a")
        b = self._hook("Bash", {"command": 'git commit -m "fix the flake"'}, session="sess-b")
        self.assertEqual(self._additional(a), _nudge.NUDGE_TEXT)
        self.assertEqual(self._additional(b), _nudge.NUDGE_TEXT)
        a2 = self._hook("Bash", {"command": 'git commit -m "polish"'}, session="sess-a")
        self.assertFalse(self._additional(a2))

    def test_session_key_falls_back_to_thread_id_env(self):
        env2 = dict(self.env, WOLFEDEN_THREAD_ID="thread-fallback-1")
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": 'git commit -m "fix the flake"'},
            "cwd": str(self.proj_root),
        }
        res = _HOOK.evaluate_hook_payload(payload, env=env2)
        self.assertEqual(self._decision(res)[0], "allow")
        self.assertEqual(self._additional(res), _nudge.NUDGE_TEXT)
        files = self._state_files()
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.startswith("thread-fallback-1-"), files[0].name)
        # Second call keyed off the same thread id: silent.
        res2 = _HOOK.evaluate_hook_payload(payload, env=env2)
        self.assertFalse(self._additional(res2))

    # -- denies never carry a nudge ------------------------------------------------

    def test_denied_gh_pr_create_stays_denied_without_nudge(self):
        res = self._hook(
            "Bash",
            {"command": 'gh pr create --title "ship it" --body "notes"'},
            session="deny-gh",
        )
        decision, _reason = self._decision(res)
        self.assertEqual(decision, "deny", "gh pr create is Tier-3 human-only")
        self.assertFalse(self._additional(res), "a deny must never gain a nudge")
        self.assertEqual(self._state_files(), [])

    def test_pup_role_git_commit_deny_never_nudges(self):
        # A pup has git-local downgraded to git-readonly -> `git commit` falls
        # to Tier 2 -> deny. The nudge must not ride a non-allow verdict.
        env_pup = dict(self.env, WOLFEDEN_ROLE="pup")
        res = self._hook("Bash", {"command": 'git commit -m "fix the flake"'}, session="pup-s", env=env_pup)
        decision, _reason = self._decision(res)
        self.assertEqual(decision, "deny")
        self.assertFalse(self._additional(res))
        self.assertEqual(self._state_files(), [])

    # -- the attach helper directly (PowerShell variant + append semantics) -------

    def test_attach_appends_to_existing_additional_context(self):
        payload = {
            "toolName": "PowerShell",
            "toolInput": {"command": 'git commit -m "polish docs"'},
            "sessionId": "attach-ps",
        }
        res = self._allow_result("EXISTING")
        _HOOK._attach_skill_nudge(payload, res, env=self.env)
        self.assertEqual(
            res["hookSpecificOutput"]["additionalContext"],
            "EXISTING\n" + _nudge.NUDGE_TEXT,
        )

    def test_attach_sets_context_when_absent_or_empty(self):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": 'gh pr create --title "t"'},
            "session_id": "attach-empty",
        }
        res = self._allow_result("")
        _HOOK._attach_skill_nudge(payload, res, env=self.env)
        self.assertEqual(res["hookSpecificOutput"]["additionalContext"], _nudge.NUDGE_TEXT)

        res2 = self._allow_result()
        _HOOK._attach_skill_nudge(
            {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "x"'}, "session_id": "attach-fresh"},
            res2,
            env=self.env,
        )
        self.assertEqual(res2["hookSpecificOutput"]["additionalContext"], _nudge.NUDGE_TEXT)
        self.assertEqual(res2["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_attach_skips_silently_without_any_session_key(self):
        res = self._allow_result()
        payload = {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "x"'}}
        _HOOK._attach_skill_nudge(payload, res, env=self.env)
        self.assertNotIn("additionalContext", res["hookSpecificOutput"])
        self.assertEqual(self._state_files(), [])

    def test_attach_never_raises_on_garbage_payload(self):
        res = self._allow_result()
        for payload in (None, "not-a-dict", {}, {"tool_name": "   ", "tool_input": None}):
            with self.subTest(payload=payload):
                _HOOK._attach_skill_nudge(payload, res, env=self.env)
        self.assertNotIn("additionalContext", res["hookSpecificOutput"])

    # -- end-to-end subprocess hook invocation ------------------------------------

    def _run_hook_subprocess(self, raw_stdin: str):
        sub_env = os.environ.copy()
        sub_env.update(self.env)
        return subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=raw_stdin,
            text=True,
            capture_output=True,
            env=sub_env,
            timeout=15,
            check=False,
        )

    def test_subprocess_e2e_plain_commit_nudges_once_and_outputs_valid_json(self):
        payload = json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": {"command": 'git commit -m "fix non-blocking sign-in"'},
                "cwd": str(self.proj_root),
                "session_id": "subproc-plain-1",
            }
        )
        first = self._run_hook_subprocess(payload)
        self.assertEqual(first.returncode, 0, first.stderr)
        data1 = json.loads(first.stdout)
        self.assertEqual(data1["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertEqual(data1["hookSpecificOutput"].get("additionalContext"), _nudge.NUDGE_TEXT)

        second = self._run_hook_subprocess(payload)
        self.assertEqual(second.returncode, 0, second.stderr)
        data2 = json.loads(second.stdout)
        self.assertEqual(data2["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertFalse(data2["hookSpecificOutput"].get("additionalContext"))

    def test_subprocess_e2e_malformed_stdin_fails_closed_with_deny(self):
        proc = self._run_hook_subprocess("{not valid json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse(data["hookSpecificOutput"].get("additionalContext"))
        self.assertEqual(self._state_files(), [])

    def test_subprocess_e2e_traversal_session_id_writes_safe_hashed_state_file(self):
        session = "../../evil"
        payload = json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": {"command": 'git commit -m "tidy helper"'},
                "cwd": str(self.proj_root),
                "session_id": session,
            }
        )
        proc = self._run_hook_subprocess(payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertEqual(data["hookSpecificOutput"].get("additionalContext"), _nudge.NUDGE_TEXT)
        files = self._state_files()
        self.assertEqual(len(files), 1)
        digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(files[0].parent, self.nudge_state)
        self.assertEqual(files[0].name, f"evil-{digest}.json")
        self.assertFalse((self.tmp_path / "evil").exists())


# ---------------------------------------------------------------------------
# Layer 2: role-scoped catalog
# ---------------------------------------------------------------------------


class Layer2FrontmatterParsingTests(unittest.TestCase):
    def test_inline_list_roles(self):
        fm = _catalog.parse_skill_frontmatter(
            "---\nname: demo\ndescription: D.\nroles: [den_lead, alpha]\n---\nBody.\n"
        )
        self.assertEqual(sorted(fm["roles"]), ["alpha", "den_lead"])
        self.assertEqual(fm["tiers"], [])

    def test_comma_string_roles(self):
        fm = _catalog.parse_skill_frontmatter(
            "---\nname: demo\ndescription: D.\nroles: alpha, beta\n---\nBody.\n"
        )
        self.assertEqual(sorted(fm["roles"]), ["alpha", "beta"])

    def test_block_list_roles(self):
        fm = _catalog.parse_skill_frontmatter(
            "---\nname: demo\ndescription: D.\nroles:\n  - alpha\n  - beta\n---\nBody.\n"
        )
        self.assertEqual(sorted(fm["roles"]), ["alpha", "beta"])

    def test_omitted_or_empty_roles_default_to_all(self):
        for roles_line in (None, "roles: []", "roles:", 'roles: ""'):
            with self.subTest(roles_line=roles_line):
                text = "---\nname: demo\ndescription: D.\n"
                if roles_line:
                    text += f"{roles_line}\n"
                text += "---\nBody.\n"
                fm = _catalog.parse_skill_frontmatter(text)
                self.assertEqual(fm["roles"], ALL_ROLES_SORTED)

    def test_tiers_are_free_form(self):
        fm = _catalog.parse_skill_frontmatter(
            "---\nname: demo\ndescription: D.\ntiers: [sonnet, opus]\n---\nBody.\n"
        )
        self.assertEqual(fm["tiers"], ["sonnet", "opus"])
        self.assertEqual(fm["roles"], ALL_ROLES_SORTED)

    def test_block_scalar_description_folds_to_one_line(self):
        fm = _catalog.parse_skill_frontmatter(
            "---\nname: demo\ndescription: >-\n  First line of description.\n"
            "  Second line folds in.\nroles: [alpha]\n---\nBody.\n"
        )
        self.assertEqual(fm["name"], "demo")
        self.assertEqual(fm["description"], "First line of description. Second line folds in.")
        self.assertEqual(fm["roles"], ["alpha"])

    def test_missing_frontmatter_yields_defaults(self):
        fm = _catalog.parse_skill_frontmatter("Just a body, no frontmatter.\n")
        self.assertEqual(fm["name"], "")
        self.assertEqual(fm["description"], "")
        self.assertEqual(fm["roles"], ALL_ROLES_SORTED)

    def test_parse_role_list_forms(self):
        self.assertEqual(_catalog.parse_role_list("[den_lead, alpha]"), ["den_lead", "alpha"])
        self.assertEqual(_catalog.parse_role_list("alpha, beta"), ["alpha", "beta"])
        self.assertEqual(_catalog.parse_role_list(["Alpha", "BETA"]), ["alpha", "beta"])
        self.assertEqual(_catalog.parse_role_list("pup"), ["pup"])
        self.assertEqual(_catalog.parse_role_list(None), [])
        self.assertEqual(_catalog.parse_role_list("  "), [])


class Layer2RepoCatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = _catalog.load_skill_catalog()
        self.by_name = {e["name"]: e for e in self.catalog}

    def test_catalog_contains_every_repo_skill(self):
        names = set(self.by_name)
        self.assertTrue(ALPHA_ONLY_SKILLS <= names, f"missing alpha-only: {ALPHA_ONLY_SKILLS - names}")
        for name in SHARED_SKILL_SAMPLES:
            self.assertIn(name, names)

    def test_entry_paths_are_repo_relative_and_match_names(self):
        for entry in self.catalog:
            self.assertEqual(entry["path"], f"skills/{entry['name']}/SKILL.md")
            self.assertTrue(entry["description"], entry["name"])

    def test_the_six_alpha_only_skills_carry_their_roles(self):
        for name in sorted(ALPHA_ONLY_SKILLS):
            with self.subTest(skill=name):
                entry = self.by_name.get(name)
                self.assertIsNotNone(entry, f"{name} missing from catalog")
                self.assertEqual(sorted(entry["roles"]), ["alpha", "den_lead"])

    def test_shared_skills_default_to_all_roles(self):
        for name in SHARED_SKILL_SAMPLES:
            with self.subTest(skill=name):
                entry = self.by_name.get(name)
                self.assertIsNotNone(entry, f"{name} missing from catalog")
                self.assertEqual(entry["roles"], ALL_ROLES_SORTED)

    def test_pup_beta_reviewer_never_see_alpha_only_skills(self):
        for role in ("pup", "beta", "reviewer"):
            with self.subTest(role=role):
                names = {e["name"] for e in _catalog.filter_skills_for_role(role)}
                self.assertFalse(names & ALPHA_ONLY_SKILLS)
                for shared in SHARED_SKILL_SAMPLES:
                    self.assertIn(shared, names)

    def test_alpha_and_den_lead_see_the_full_catalog(self):
        full = {e["name"] for e in self.catalog}
        for role in ("alpha", "den_lead"):
            with self.subTest(role=role):
                self.assertEqual({e["name"] for e in _catalog.filter_skills_for_role(role)}, full)

    def test_unknown_or_empty_role_falls_back_to_full_catalog(self):
        full = {e["name"] for e in self.catalog}
        for role in ("wizard", "", None, "   "):
            with self.subTest(role=role):
                self.assertEqual({e["name"] for e in _catalog.filter_skills_for_role(role)}, full)

    def test_role_matching_is_case_insensitive(self):
        full = {e["name"] for e in self.catalog}
        self.assertEqual({e["name"] for e in _catalog.filter_skills_for_role("Alpha")}, full)
        pup_names = {e["name"] for e in _catalog.filter_skills_for_role("PUP")}
        self.assertFalse(pup_names & ALPHA_ONLY_SKILLS)

    def test_preloaded_catalog_and_missing_dirs(self):
        entries = [
            {"name": "x", "roles": ["pup"], "path": "skills/x/SKILL.md"},
            {"name": "y", "path": "skills/y/SKILL.md"},  # no roles -> everyone
        ]
        self.assertEqual(
            [e["name"] for e in _catalog.filter_skills_for_role("pup", catalog=entries)], ["x", "y"]
        )
        self.assertEqual([e["name"] for e in _catalog.filter_skills_for_role("beta", catalog=entries)], ["y"])
        missing = self._tmp_missing_dir()
        self.assertEqual(_catalog.load_skill_catalog(missing), [])
        self.assertEqual(_catalog.filter_skills_for_role("pup", skills_dir=missing), [])

    def _tmp_missing_dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return pathlib.Path(tmp.name) / "definitely-not-here"

    def test_dot_dirs_and_dirs_without_skill_md_are_skipped(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name) / "skills"
        (root / ".hidden").mkdir(parents=True)
        (root / ".hidden" / "SKILL.md").write_text("---\nname: hidden\ndescription: H.\n---\n", encoding="utf-8")
        (root / "no-skill-md").mkdir()
        (root / "no-skill-md" / "README.md").write_text("nothing here", encoding="utf-8")
        (root / "real-open").mkdir()
        (root / "real-open" / "SKILL.md").write_text(
            "---\nname: real-open\ndescription: R.\n---\nBody.\n", encoding="utf-8"
        )
        catalog = _catalog.load_skill_catalog(root)
        self.assertEqual([e["name"] for e in catalog], ["real-open"])
        self.assertEqual(catalog[0]["path"], "skills/real-open/SKILL.md")

    def test_bom_and_crlf_are_tolerated(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name) / "skills"
        (root / "bom-skill").mkdir(parents=True)
        (root / "bom-skill" / "SKILL.md").write_bytes(
            b"---\r\nname: bom-skill\r\ndescription: B.\r\nroles: [alpha]\r\n---\r\nBody.\r\n"
        )
        catalog = _catalog.load_skill_catalog(root)
        self.assertEqual([e["name"] for e in catalog], ["bom-skill"])
        self.assertEqual(catalog[0]["roles"], ["alpha"])


class SyncSkillsRoleValidationTests(unittest.TestCase):
    def _make_skill(self, root: pathlib.Path, name: str, extra_lines=()) -> pathlib.Path:
        skill_dir = root / name
        skill_dir.mkdir(parents=True)
        body = f"---\nname: {name}\ndescription: Fixture skill {name}.\n"
        body += "".join(f"{line}\n" for line in extra_lines)
        body += "---\n\nBody text.\n"
        # write_bytes: write_text would translate \n to CRLF on Windows, and
        # validate_skill_dir requires LF.
        (skill_dir / "SKILL.md").write_bytes(body.encode("utf-8"))
        return skill_dir

    def test_all_repo_skills_validate_cleanly(self):
        skills_dir = ROOT / "skills"
        found = sorted(p for p in skills_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        names = {p.name for p in found}
        self.assertTrue(ALPHA_ONLY_SKILLS <= names)
        for skill_dir in found:
            with self.subTest(skill=skill_dir.name):
                errs = sync_skills.validate_skill_dir(skill_dir)
                self.assertEqual(errs, [], f"validation failed for {skill_dir.name}: {errs}")

    def test_unknown_role_names_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            inline = self._make_skill(root, "role-inline-bad", ("roles: [alpha, wizard]",))
            errs = sync_skills.validate_skill_dir(inline)
            self.assertTrue(any("wizard" in e for e in errs), errs)
            self.assertTrue(any("unknown role" in e for e in errs), errs)

            comma = self._make_skill(root, "role-comma-bad", ("roles: beta, ghost",))
            errs2 = sync_skills.validate_skill_dir(comma)
            self.assertTrue(any("ghost" in e for e in errs2), errs2)

    def test_valid_role_forms_pass_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            forms = (
                ("role-inline-ok", ("roles: [den_lead, alpha]",)),
                ("role-comma-ok", ("roles: alpha, beta",)),
                ("role-all-ok", ()),
            )
            for name, extra in forms:
                with self.subTest(skill=name):
                    skill_dir = self._make_skill(root, name, extra)
                    self.assertEqual(sync_skills.validate_skill_dir(skill_dir), [])

    def test_block_list_roles_validate_like_inline(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            skill_dir = root / "role-block-ok"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_bytes(
                b"---\nname: role-block-ok\ndescription: Fixture skill.\nroles:\n  - alpha\n  - beta\n---\n\nBody.\n"
            )
            self.assertEqual(sync_skills.validate_skill_dir(skill_dir), [])

    def test_tiers_are_never_role_whitelisted(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            skill_dir = self._make_skill(root, "tier-free", ("tiers: [sonnet, opus, whatever]",))
            self.assertEqual(sync_skills.validate_skill_dir(skill_dir), [])

    def test_validate_optional_role_fields_directly(self):
        fn = sync_skills._validate_optional_role_fields
        errs = fn("demo", {"roles": "[alpha, wizard]"})
        self.assertEqual(len(errs), 1)
        self.assertIn("wizard", errs[0])
        self.assertIn("unknown role", errs[0])
        self.assertEqual(fn("demo", {"roles": ""}), [])
        self.assertEqual(fn("demo", {}), [])
        # tiers stay free-form metadata: never an error source.
        self.assertEqual(fn("demo", {"tiers": "[not a model, whatever]"}), [])

    def test_catalog_and_sync_parse_the_same_frontmatter(self):
        # sync-skills keeps raw frontmatter strings; _parse_role_tokens is its
        # canonical tokenizer. Both readers must see the same role set.
        text = "---\nname: role-block-ok\ndescription: Fixture skill.\nroles:\n  - alpha\n  - beta\n---\n\nBody.\n"
        fm_sync = sync_skills._parse_frontmatter(text)
        fm_catalog = _catalog.parse_skill_frontmatter(text)
        sync_roles = sync_skills._parse_role_tokens(str(fm_sync.get("roles", "")))
        self.assertEqual(sorted(sync_roles), sorted(fm_catalog["roles"]))

        inline = "---\nname: role-inline-ok\ndescription: D.\nroles: [den_lead, alpha]\n---\n"
        fm_sync2 = sync_skills._parse_frontmatter(inline)
        fm_catalog2 = _catalog.parse_skill_frontmatter(inline)
        sync_roles2 = sync_skills._parse_role_tokens(str(fm_sync2.get("roles", "")))
        self.assertEqual(sorted(sync_roles2), sorted(fm_catalog2["roles"]))


# ---------------------------------------------------------------------------
# Layer 3: KV-cache-safe user-side hints
# ---------------------------------------------------------------------------


class Layer3UserSideSkillHintTests(unittest.TestCase):
    def _hints(self, role, **kw):
        return _catalog.build_user_side_skill_hints(role, **kw)

    def _names(self, result):
        return [s["name"] for s in result["skills"]]

    def test_return_shape_and_kv_cache_flag(self):
        res = self._hints("pup", bead_labels=["ui"])
        self.assertEqual(set(res.keys()), {"skills", "hint_text", "mutates_system_prompt"})
        self.assertIs(res["mutates_system_prompt"], False)
        self.assertIsInstance(res["hint_text"], str)
        for entry in res["skills"]:
            self.assertIn("name", entry)
            self.assertIn("path", entry)

    def test_ui_bead_label_maps_to_ui_ux_skill_for_pup(self):
        res = self._hints("pup", bead_labels=["ui"])
        self.assertEqual(self._names(res), ["ui-ux-deep-dive"])
        self.assertEqual(
            res["hint_text"],
            "[Skill Hint: load ui-ux-deep-dive (skills/ui-ux-deep-dive/SKILL.md) "
            "- UI/UX/design intent: ui]",
        )

    def test_prompt_intent_matches_on_word_boundaries(self):
        res = self._hints("pup", prompt_text="polish the design of the settings page")
        self.assertEqual(self._names(res), ["ui-ux-deep-dive"])
        res2 = self._hints("pup", prompt_text="build a new mockup for the den cockpit")
        self.assertEqual(self._names(res2), ["ui-ux-deep-dive"])

    def test_word_boundary_blocks_substring_false_positives(self):
        res = self._hints("beta", prompt_text="the puppies played in the yard, participation too")
        self.assertEqual(res["skills"], [])
        self.assertEqual(res["hint_text"], "")

    def test_cap_is_two_and_trigger_map_order_wins(self):
        res = self._hints("alpha", bead_labels=["ui", "blog", "retro", "faq", "glossary"])
        self.assertEqual(self._names(res), ["ui-ux-deep-dive", "release-blog"])
        self.assertEqual(len(res["hint_text"].splitlines()), 2)
        for line in res["hint_text"].splitlines():
            self.assertRegex(line, _HINT_LINE_RE)

    def test_max_hints_is_honored_including_zero_and_garbage(self):
        one = self._hints("alpha", bead_labels=["ui", "blog"], max_hints=1)
        self.assertEqual(self._names(one), ["ui-ux-deep-dive"])
        zero = self._hints("alpha", bead_labels=["ui", "blog"], max_hints=0)
        self.assertEqual(zero["skills"], [])
        self.assertEqual(zero["hint_text"], "")
        neg = self._hints("alpha", bead_labels=["ui"], max_hints=-3)
        self.assertEqual(neg["skills"], [])
        garbage = self._hints("alpha", bead_labels=["ui"], max_hints="abc")
        self.assertEqual(self._names(garbage), ["ui-ux-deep-dive"])  # falls back to 2, no raise

    def test_pup_never_gets_an_alpha_only_skill(self):
        labels = [
            "ui", "blog", "release", "wiki", "retro", "audit", "faq", "glossary",
            "bridge", "cross-project", "recovery", "drop", "watchdog", "delegate", "pup",
        ]
        res = self._hints("pup", bead_labels=labels)
        names = self._names(res)
        self.assertFalse(set(names) & ALPHA_ONLY_SKILLS)
        self.assertLessEqual(len(names), 2)
        # Map order with release-blog/retro/project-bridge filtered out: ui first, then faq.
        self.assertEqual(names, ["ui-ux-deep-dive", "faq"])

    def test_pup_prompt_with_alpha_only_intents_yields_nothing(self):
        res = self._hints(
            "pup",
            prompt_text="write the release blog post, run the retro audit, and bridge the work",
        )
        self.assertEqual(res["skills"], [])
        self.assertEqual(res["hint_text"], "")

    def test_invisible_skills_never_consume_the_cap(self):
        # beta cannot see project-bridge (den_lead/alpha only), so the bridge
        # label is dropped and faq still fits under the cap of 2.
        res = self._hints("beta", bead_labels=["bridge", "faq"])
        self.assertEqual(self._names(res), ["faq"])

    def test_release_blog_for_alpha_and_den_lead_only(self):
        self.assertEqual(self._names(self._hints("alpha", bead_labels=["blog"])), ["release-blog"])
        self.assertEqual(
            self._names(self._hints("den_lead", bead_labels=["release"])), ["release-blog"]
        )
        self.assertEqual(self._names(self._hints("beta", bead_labels=["blog"])), [])

    def test_retro_for_den_lead_via_prompt(self):
        res = self._hints("den_lead", prompt_text="run the harness retro audit now")
        self.assertEqual(self._names(res), ["retro"])

    def test_project_bridge_role_scoping(self):
        self.assertEqual(self._names(self._hints("alpha", bead_labels=["bridge"])), ["project-bridge"])
        self.assertEqual(self._names(self._hints("beta", bead_labels=["bridge"])), [])

    def test_faq_and_glossary_for_pup(self):
        res = self._hints("pup", bead_labels=["faq", "glossary"])
        self.assertEqual(self._names(res), ["faq", "glossary"])

    def test_task_recovery_via_labels_and_prompt(self):
        self.assertEqual(self._names(self._hints("pup", bead_labels=["recovery"])), ["task-recovery"])
        res = self._hints("pup", prompt_text="run the recovery playbook for the watchdog")
        self.assertEqual(self._names(res), ["task-recovery"])

    def test_delegate_worker_for_beta_prompt(self):
        res = self._hints("beta", prompt_text="delegate this bead to a pup")
        self.assertEqual(self._names(res), ["delegate-worker"])

    def test_bare_string_labels_are_normalized(self):
        self.assertEqual(self._names(self._hints("pup", bead_labels="faq")), ["faq"])

    def test_label_token_and_case_matching(self):
        self.assertEqual(self._names(self._hints("pup", bead_labels=["ui-polish"])), ["ui-ux-deep-dive"])
        self.assertEqual(
            self._names(self._hints("alpha", bead_labels=["Cross-Project"])), ["project-bridge"]
        )

    def test_unknown_role_sees_the_whole_catalog(self):
        res = self._hints("wizard", bead_labels=["blog"])
        self.assertEqual(self._names(res), ["release-blog"])

    def test_no_match_returns_empty(self):
        res = self._hints("pup", bead_labels=["tech-debt"], prompt_text="refactor the parser")
        self.assertEqual(res["skills"], [])
        self.assertEqual(res["hint_text"], "")

    def test_determinism_same_inputs_same_output(self):
        kw = dict(bead_labels=["ui", "blog"], prompt_text="design a mockup")
        first = self._hints("alpha", **kw)
        second = self._hints("alpha", **kw)
        self.assertEqual(first, second)

    def test_garbage_inputs_never_raise(self):
        res = self._hints(None, bead_labels=None, prompt_text=None)
        self.assertEqual(set(res.keys()), {"skills", "hint_text", "mutates_system_prompt"})
        self.assertIs(res["mutates_system_prompt"], False)

    def test_fixture_skills_dir_role_scoping(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name) / "skills"
        fixtures = (
            ("ui-ux-deep-dive", "roles: [pup, beta]"),
            ("release-blog", "roles: [den_lead, alpha]"),
            ("faq", None),
        )
        for name, roles_line in fixtures:
            skill_dir = root / name
            skill_dir.mkdir(parents=True)
            body = f"---\nname: {name}\ndescription: Fixture {name}.\n"
            if roles_line:
                body += f"{roles_line}\n"
            body += "---\n\nBody.\n"
            (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")

        beta = self._hints("beta", bead_labels=["ui", "blog", "faq"], skills_dir=root)
        self.assertEqual(self._names(beta), ["ui-ux-deep-dive", "faq"])
        pup = self._hints("pup", bead_labels=["ui", "blog", "faq"], skills_dir=root)
        self.assertEqual(self._names(pup), ["ui-ux-deep-dive", "faq"])
        alpha = self._hints("alpha", bead_labels=["ui", "blog", "faq"], skills_dir=root)
        self.assertEqual(self._names(alpha), ["release-blog", "faq"])

    def test_skills_entries_are_detached_copies(self):
        res = self._hints("pup", bead_labels=["ui"])
        res["skills"][0]["name"] = "MUTATED"
        again = self._hints("pup", bead_labels=["ui"])
        self.assertEqual(self._names(again), ["ui-ux-deep-dive"])


if __name__ == "__main__":
    unittest.main()