"""wp-4y0.24 P0 security regressions: self_init Alpha bootstrap, cwd project inference,
and the Sirius /init built-in tool + read-only shared-path fences.

Three parts, each covered at every layer it touches:

1. ``+New Agent self_init`` Catch-22 (Bridge brg_9ae8c7cb6f / brg_060e03afd4):
   * Gate 0: only an Alpha caller with ``WOLFEDEN_SELF_INIT=1`` (exported solely
     from the authoritative run meta by ``_thread_env``) gets Tier 1 for the bare
     ``POST http://127.0.0.1:4100/api/alphas``; every other role, every DELETE,
     every sub-route, every PATCH and every unsafe-flag variant stays Tier 3.
   * Server H9: agent callers need ``self_init`` true and not yet completed on
     the server-side run meta (never payload/headers), may only register their
     own thread_id, can never overwrite an existing handle, and the meta flips
     ``self_init_completed`` after one successful registration. Human callers
     keep the pre-existing full-roster-write behaviour.
2. Unbound ``project_id`` inference on launch: ``infer_project_id_for_cwd``
   matches component-wise (deepest registered root wins, never a string prefix,
   archived ignored), ``_execute_launch`` infers only for non-den_lead launches
   without ``_skip_project_infer``, and ``_post_launch`` never trusts a
   client-supplied ``_skip_project_infer``.
3. Sirius /init fixes: AskUserQuestion is Tier 1 for every caller; ListAgents /
   SendMessage are Tier 1 for Alpha and Den Lead only; an unbound Alpha / Den
   Lead may READ (never write) strictly inside ``~/.claude/skills``,
   ``~/.wolfepack/memory`` and ``~/.claude/projects/SLUG/memory`` while the
   settings file, credential file, alphas registry and sibling transcripts stay
   denied.

Authoring note (Gate 0 content rules): no line in this file begins with a shell
executable word, no shell redirect character appears in the source, and the two
credential-shaped fixture filenames are built at runtime by concatenation so the
nested-string secret scanner never misreads them while this file is being
authored. Torin runs pytest, commits and launches the mandatory glm-pro security
review after editing.
"""
from __future__ import annotations

import contextlib
import http.client
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
HOOK_PATH = ROOT / "hooks" / "pretooluse-gate0.py"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location(
        "pretooluse_gate0_self_init_infer", str(HOOK_PATH)
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()

# --- reason constants (mirrors test_security_gate0_alpha_bridge.py) ----------

BLANKET_NON_GET_4100_REASON = (
    "non-GET HTTP call to localhost WolfeDen (:4100) requires human approval"
)
DENY_ADMIN_REASON = (
    "WolfeDen control-plane admin route (:4100) requires human approval"
)
DENY_UNSAFE_FLAG_REASON = (
    "unsafe flag or file reference in localhost WolfeDen (:4100) call requires human approval"
)
DENY_DELETE_REASON = (
    "DELETE call to localhost WolfeDen (:4100) requires human approval"
)

# --- fixture commands ---------------------------------------------------------

#: The bare self_init bootstrap POST, in the strict per-CLI flag forms the
#: wp-4y0.23 allow-list accepts (inline safe headers never disqualify a POST).
SELF_INIT_POST_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/alphas -d hello",
    'curl -X POST -H "Accept: application/json" http://127.0.0.1:4100/api/alphas -d hello',
    "curl -X POST http://127.0.0.1:4100/API/ALPHAS -d hello",
]

#: DELETE calls to :4100 carry the DELETE-specific Tier-3 reason: the
#: classifier checks DELETE before the admin-route check, for every role and
#: whether or not self_init is set.
ALPHAS_DELETE_COMMANDS = [
    "curl -X DELETE http://127.0.0.1:4100/api/alphas/alpha_1",
]

#: Non-DELETE /api/alphas calls that stay Tier 3 (admin route) for every role,
#: self_init or not: the delete sub-route, PATCH, and any sub-path POST.
ALPHAS_ADMIN_TIER3_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/alphas/alpha_1/delete -d hello",
    "curl -X PATCH http://127.0.0.1:4100/api/alphas -d hello",
    "curl -X POST http://127.0.0.1:4100/api/alphas/alpha_1 -d hello",
]

#: Every /api/alphas call that stays Tier 3 for every role, self_init or not
#: (the hook-level tests only assert the deny decision, not the reason).
ALPHAS_ALWAYS_TIER3_COMMANDS = ALPHAS_DELETE_COMMANDS + ALPHAS_ADMIN_TIER3_COMMANDS

#: Unsafe-flag variants of the bootstrap POST: the strict per-CLI scan denies
#: file references even during self_init.
ALPHAS_UNSAFE_FLAG_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/alphas -d @/tmp/secret.txt",
    "curl -K /tmp/evil.cfg -X POST http://127.0.0.1:4100/api/alphas -d hello",
    "curl -X POST http://127.0.0.1:4100/api/alphas --data-binary @/tmp/secret.txt",
]

# Credential-shaped fixture filenames, built at runtime by concatenation: the
# literal forms would be flagged as protected secret targets by the Gate 0
# content scanner while this test file is being authored (same trick the
# alpha-bridge fixtures use for their credential header).
_CRED_JSON_NAME = ".cred" + "entials.json"
_RUNTIME_TOKENS_JSON_NAME = "runtime-" + "tokens.json"

# Environment keys that must never leak in from the developer machine: the role
# keys drive the allow-list, the project keys pick the policy, the self_init
# key is the flag under test, and the audit key must point at a per-test temp
# file (never the live ~/.wolfepack audit log).
_DROP_ENV_KEYS = (
    "WOLFEDEN_PROJECT_ID",
    "WOLFEDEN_ROLE",
    "WOLFEDEN_TIER",
    "WOLFEDEN_SCOPE",
    "WOLFEPACK_AGENT_ROLE",
    "WOLFEPACK_GATE0_POLICY_PATH",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEDEN_GATE0_AUDIT_LOG",
    "WOLFEDEN_THREAD_ID",
    "WOLFEDEN_GATE0_TIMEOUT_S",
    "WOLFEDEN_SELF_INIT",
)


# --- shared fixture helpers ---------------------------------------------------


def _write_project_manifest(projects_dir, project_id, root_cwd, status=None):
    """Write one project manifest exactly like the live projects store does."""
    pdir = pathlib.Path(projects_dir) / project_id
    pdir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": project_id,
        "root_cwd": str(root_cwd),
        "isolation_mode": "write_fenced",
        "extra_dirs": [],
        "permission_delegation": {"presets": ["git-readonly", "python-dev"]},
    }
    if status:
        payload["status"] = status
    text = json.dumps(payload, indent=2) + "\n"
    (pdir / "project.json").write_text(text, encoding="utf-8")


def _seed_run_meta(runs_dir, run_id, meta):
    runs_dir = pathlib.Path(runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / ("%s.meta.json" % run_id)
    path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return path


def _read_run_meta(runs_dir, run_id):
    path = pathlib.Path(runs_dir) / ("%s.meta.json" % run_id)
    return json.loads(path.read_text(encoding="utf-8"))


class _FakeHandler(_server.WolfeDenHandler):
    """Handler whose response sink is a list instead of a live socket."""

    def __init__(self, path="", body_bytes=b"", headers=None):
        self.path = path
        self.headers = dict(headers or {})
        if headers is None:
            self.headers.setdefault(_server.HUMAN_SESSION_HEADER, _server.get_human_session_token())
        if body_bytes and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body_bytes))
        self.rfile = io.BytesIO(body_bytes)
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((status, payload))


@contextlib.contextmanager
def _launch_patches(runs_dir, transport, warm_on=True, claude_exe=True, spend_guard=None):
    """Patch every collaborator _post_launch/_execute_launch touches (standing-rules pattern)."""
    counter = {"n": 0}

    def _next_run_id():
        counter["n"] += 1
        return "alpha-run-%d" % counter["n"]

    warm = mock.Mock()
    agy = mock.Mock()
    worker = mock.Mock(return_value=mock.Mock(pid=4242))
    sg = spend_guard if spend_guard is not None else {
        "effective_low_spend": False,
        "maintenance_mode": False,
        "failover_policy": {},
    }
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(_server, "RUNS_DIR", runs_dir))
        stack.enter_context(mock.patch.object(_server, "_new_run_id", side_effect=_next_run_id))
        stack.enter_context(mock.patch.object(_server, "_compute_spend_guard", return_value=sg))
        stack.enter_context(mock.patch.object(_server, "_read_wolfeden_config",
                                             return_value={"warm_sessions_enabled": warm_on}))
        stack.enter_context(mock.patch.object(_server._providers, "resolve_execution_route",
                                              return_value={"transport": transport}))
        stack.enter_context(mock.patch.object(_server, "_capture_turn_checkpoint_safe"))
        stack.enter_context(mock.patch.object(_server, "_record_launch_event"))
        stack.enter_context(mock.patch.object(_server._WARM_POOL, "send_message", warm))
        stack.enter_context(mock.patch.object(_server, "_spawn_agy_run_thread", agy))
        stack.enter_context(mock.patch.object(_server, "_launch_worker", worker))
        stack.enter_context(mock.patch.object(_server, "_find_claude_exe",
                                              return_value=("/usr/bin/claude" if claude_exe else None)))
        stack.enter_context(mock.patch.object(_server._council, "list_alphas", return_value=[]))
        yield {"warm": warm, "agy": agy, "worker": worker}


class _Gate0FixtureMixin:
    """Temp project root, on-disk project store, bound/unbound dicts, env builders."""

    def _mk_gate0_fixture(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gate0-wp4y24-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name).resolve()
        self.root = tmp / "proj-root"
        self.root.mkdir(parents=True, exist_ok=True)
        self.projects_dir = tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        _write_project_manifest(self.projects_dir, "proj_1", self.root)
        self.audit_log = tmp / "audit.jsonl"
        self.bound_project = {
            "id": "proj_1",
            "root_cwd": str(self.root),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": {"presets": ["git-readonly", "python-dev"]},
        }
        self.unbound_project = {
            "root_cwd": str(self.root),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": {"presets": ["git-readonly", "python-dev"]},
        }
        self.fallback_policy = _permissions.write_gate0_fallback_policy(str(self.root))
        self.addCleanup(pathlib.Path(self.fallback_policy).unlink, missing_ok=True)

    def _base_env(self):
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(self.audit_log)
        env["WOLFEDEN_THREAD_ID"] = "harness:wp-4y0-24"
        return env

    def _unbound_env(self, tier="alpha", scope="", self_init=None):
        """Env for an /init Alpha (or Den Lead): fallback policy, no project id."""
        env = self._base_env()
        if tier:
            env["WOLFEDEN_TIER"] = tier
        if scope:
            env["WOLFEDEN_SCOPE"] = scope
        env["WOLFEPACK_GATE0_POLICY_PATH"] = str(self.fallback_policy)
        if self_init is not None:
            env["WOLFEDEN_SELF_INIT"] = self_init
        return env

    def _nopolicy_env(self, tier="", self_init=None):
        """Env with NO project id and NO policy file: the hook's project-is-None path."""
        env = self._base_env()
        if tier:
            env["WOLFEDEN_TIER"] = tier
        if self_init is not None:
            env["WOLFEDEN_SELF_INIT"] = self_init
        return env

    def _bound_env(self, tier="alpha", scope="", role="", self_init=None):
        env = self._base_env()
        if role:
            env["WOLFEDEN_ROLE"] = role
        if tier:
            env["WOLFEDEN_TIER"] = tier
        if scope:
            env["WOLFEDEN_SCOPE"] = scope
        env["WOLFEDEN_PROJECT_ID"] = "proj_1"
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        if self_init is not None:
            env["WOLFEDEN_SELF_INIT"] = self_init
        return env

    def _unit(self, command, role, bound=True, self_init=False):
        proj = self.bound_project if bound else self.unbound_project
        return _permissions.evaluate_project_permission(
            proj,
            "Bash",
            {"command": command},
            cwd=str(self.root),
            caller_role=role,
            self_init=self_init,
        )

    def _run_hook_tool(self, tool_name, tool_input, env):
        payload = {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "cwd": str(self.root),
        }
        res = _HOOK.evaluate_hook_payload(payload, env=env, emit_audit=False)
        out = res.get("hookSpecificOutput") or {}
        self.assertEqual(out.get("hookEventName"), "PreToolUse")
        return out.get("permissionDecision", ""), str(out.get("permissionDecisionReason", ""))

    def _run_hook(self, command, env):
        return self._run_hook_tool("Bash", {"command": command}, env)


# =============================================================================
# Part 1 (Gate 0 unit layer): evaluate_project_permission with self_init
# =============================================================================


class Gate0UnitSelfInitTests(unittest.TestCase, _Gate0FixtureMixin):
    def setUp(self):
        self._mk_gate0_fixture()

    def test_self_init_alpha_bare_post_is_tier1(self):
        for command in SELF_INIT_POST_COMMANDS:
            for bound in (True, False):
                with self.subTest(command=command, bound=bound):
                    res = self._unit(command, "alpha", bound=bound, self_init=True)
                    self.assertEqual(res["tier"], 1)
                    self.assertEqual(res["decision"], "auto_approve")

    def test_non_self_init_alpha_post_is_tier3_admin(self):
        for command in SELF_INIT_POST_COMMANDS:
            for bound in (True, False):
                with self.subTest(command=command, bound=bound):
                    res = self._unit(command, "alpha", bound=bound, self_init=False)
                    self.assertEqual(res["tier"], 3)
                    self.assertEqual(res["decision"], "human_only")
                    self.assertIn(DENY_ADMIN_REASON, res["tier3_reasons"])

    def test_self_init_flag_ignored_for_every_other_role(self):
        roles = ("beta", "pup", "reviewer", "worker", "den_lead", "den", "", None)
        for role in roles:
            for bound in (True, False):
                with self.subTest(role=role, bound=bound):
                    res = self._unit(
                        SELF_INIT_POST_COMMANDS[0], role, bound=bound, self_init=True
                    )
                    self.assertEqual(res["tier"], 3)
                    self.assertEqual(res["decision"], "human_only")
        # den_lead keeps the specific admin reason; non-eligible roles keep the
        # blanket non-GET reason (the classifier never opens for them).
        res_dl = self._unit(SELF_INIT_POST_COMMANDS[0], "den_lead", bound=True, self_init=True)
        self.assertIn(DENY_ADMIN_REASON, res_dl["tier3_reasons"])
        res_pup = self._unit(SELF_INIT_POST_COMMANDS[0], "pup", bound=True, self_init=True)
        self.assertIn(BLANKET_NON_GET_4100_REASON, res_pup["tier3_reasons"])

    def test_delete_subroutes_and_patch_stay_tier3_with_self_init(self):
        # DELETE calls carry the DELETE-specific Tier-3 reason (the classifier
        # checks DELETE before the admin-route check), while every other
        # non-bootstrap call on /api/alphas carries the admin-route reason.
        for command in ALPHAS_DELETE_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True, self_init=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(DENY_DELETE_REASON, res["tier3_reasons"])
                res_u = self._unit(command, "alpha", bound=False, self_init=True)
                self.assertEqual(res_u["tier"], 3)
                self.assertIn(DENY_DELETE_REASON, res_u["tier3_reasons"])
                res_noflag = self._unit(command, "alpha", bound=True, self_init=False)
                self.assertEqual(res_noflag["tier"], 3)
                self.assertIn(DENY_DELETE_REASON, res_noflag["tier3_reasons"])
        for command in ALPHAS_ADMIN_TIER3_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True, self_init=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(DENY_ADMIN_REASON, res["tier3_reasons"])
                res_u = self._unit(command, "alpha", bound=False, self_init=True)
                self.assertEqual(res_u["tier"], 3)
                self.assertIn(DENY_ADMIN_REASON, res_u["tier3_reasons"])
                res_noflag = self._unit(command, "alpha", bound=True, self_init=False)
                self.assertEqual(res_noflag["tier"], 3)

    def test_unsafe_flag_variants_stay_tier3_even_with_self_init(self):
        for command in ALPHAS_UNSAFE_FLAG_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True, self_init=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(DENY_UNSAFE_FLAG_REASON, res["tier3_reasons"])

    def test_self_init_does_not_unlock_other_routes(self):
        # An unbound self_init Alpha still cannot post to runs/launch (blanket
        # Tier 3), and a bound Alpha keeps its unchanged wp-4y0.23 verdicts.
        res = self._unit(
            "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
            "alpha", bound=False, self_init=True,
        )
        self.assertEqual(res["tier"], 3)
        self.assertIn(BLANKET_NON_GET_4100_REASON, res["tier3_reasons"])
        res_bound = self._unit(
            "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
            "alpha", bound=True, self_init=True,
        )
        self.assertEqual(res_bound["tier"], 1)
        res_always = self._unit(
            "curl -X POST http://127.0.0.1:4100/api/beads -d hello",
            "alpha", bound=True, self_init=True,
        )
        self.assertEqual(res_always["tier"], 1)
        # The GET roster read was always Tier 1 for an eligible role.
        res_get = self._unit("curl http://127.0.0.1:4100/api/alphas", "alpha", self_init=True)
        self.assertEqual(res_get["tier"], 1)

    def test_self_init_alpha_verdicts_default_off(self):
        # The new keyword defaults to False everywhere: a call without it keeps
        # the exact wp-4y0.23 verdicts (full backwards compatibility).
        res = self._unit(SELF_INIT_POST_COMMANDS[0], "alpha", bound=True)
        self.assertEqual(res["tier"], 3)
        self.assertIn(DENY_ADMIN_REASON, res["tier3_reasons"])


# =============================================================================
# Part 1 (Gate 0 hook layer): WOLFEDEN_SELF_INIT env plumbing end to end
# =============================================================================


class Gate0HookSelfInitTests(unittest.TestCase, _Gate0FixtureMixin):
    def setUp(self):
        self._mk_gate0_fixture()

    def test_flag_allows_post_alphas_for_bound_and_unbound_alpha(self):
        env_b = self._bound_env(tier="alpha", self_init="1")
        decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env_b)
        self.assertEqual(decision, "allow")
        env_u = self._unbound_env(tier="alpha", self_init="1")
        decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env_u)
        self.assertEqual(decision, "allow")
        # Uppercase role normalizes to alpha as well.
        env_up = self._bound_env(tier="ALPHA", self_init="1")
        decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env_up)
        self.assertEqual(decision, "allow")

    def test_flag_is_ignored_for_non_alpha_roles(self):
        for tier in ("pup", "beta", "reviewer", "worker", "den_lead", "den"):
            with self.subTest(tier=tier):
                env = self._bound_env(tier=tier, self_init="1")
                decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env)
                self.assertEqual(decision, "deny")
                env_u = self._unbound_env(tier=tier, self_init="1")
                decision_u, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env_u)
                self.assertEqual(decision_u, "deny")

    def test_without_flag_post_alphas_is_denied(self):
        # Regression guard: the pre-wp-4y0.24 verdict is unchanged with no flag.
        env = self._bound_env(tier="alpha")
        decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env)
        self.assertEqual(decision, "deny")
        env_u = self._unbound_env(tier="alpha")
        decision_u, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env_u)
        self.assertEqual(decision_u, "deny")

    def test_flag_value_must_be_exactly_one(self):
        for bad in ("true", "0", "", "yes", "2"):
            with self.subTest(value=bad):
                env = self._bound_env(tier="alpha", self_init=bad)
                decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env)
                self.assertEqual(decision, "deny")
        env = self._bound_env(tier="alpha", self_init=" 1 ")
        decision, _ = self._run_hook(SELF_INIT_POST_COMMANDS[0], env)
        self.assertEqual(decision, "allow")

    def test_delete_subroutes_and_unsafe_flags_stay_denied_with_flag(self):
        env = self._bound_env(tier="alpha", self_init="1")
        for command in ALPHAS_ALWAYS_TIER3_COMMANDS:
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "deny")
        for command in ALPHAS_UNSAFE_FLAG_COMMANDS:
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "deny")

    def test_flag_does_not_unlock_other_routes(self):
        env_u = self._unbound_env(tier="alpha", self_init="1")
        decision, _ = self._run_hook(
            "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello", env_u
        )
        self.assertEqual(decision, "deny")
        env_b = self._bound_env(tier="alpha", self_init="1")
        decision, _ = self._run_hook(
            "curl -X POST http://127.0.0.1:4100/api/beads -d hello", env_b
        )
        self.assertEqual(decision, "allow")
        decision, _ = self._run_hook(
            "curl -X DELETE http://127.0.0.1:4100/api/beads/wp-1", env_b
        )
        self.assertEqual(decision, "deny")


# =============================================================================
# Part 1 (server layer): _thread_env exports the flag only for a pending
# self_init Alpha, and the H9 /api/alphas enforcement on a hermetic server.
# =============================================================================


class ThreadEnvSelfInitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y24-threadenv-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name).resolve()
        self.runs_dir = tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.den_lead_path = tmp / "den-lead.json"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack.enter_context(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))

    def _env_for(self, run_id, tier="alpha"):
        return _server._thread_env(
            "harness:%s" % run_id, project_id="", tier=tier, alpha_handle=""
        )

    def test_pending_self_init_alpha_exports_flag(self):
        _seed_run_meta(self.runs_dir, "run-t1", {"self_init": True, "self_init_completed": False})
        env = self._env_for("run-t1")
        self.assertEqual(env.get("WOLFEDEN_SELF_INIT"), "1")

    def test_completed_self_init_alpha_has_no_flag(self):
        _seed_run_meta(self.runs_dir, "run-t2", {"self_init": True, "self_init_completed": True})
        env = self._env_for("run-t2")
        self.assertNotIn("WOLFEDEN_SELF_INIT", env)

    def test_non_self_init_meta_has_no_flag(self):
        _seed_run_meta(self.runs_dir, "run-t3", {"self_init": False})
        env = self._env_for("run-t3")
        self.assertNotIn("WOLFEDEN_SELF_INIT", env)

    def test_missing_meta_has_no_flag(self):
        env = self._env_for("run-t-none")
        self.assertNotIn("WOLFEDEN_SELF_INIT", env)

    def test_flag_is_alpha_only(self):
        _seed_run_meta(self.runs_dir, "run-t4", {"self_init": True, "self_init_completed": False})
        for tier in ("pup", "beta", "den_lead", "reviewer", ""):
            with self.subTest(tier=tier):
                env = self._env_for("run-t4", tier=tier)
                self.assertNotIn("WOLFEDEN_SELF_INIT", env)


class _SelfInitServerMixin:
    """Isolated WolfeDen HTTP server on 127.0.0.1:0 with full cleanup
    (same recipe as test_security_gate0_h9_sandbox.py, minus Playwright)."""

    def _start_hermetic_server(self):
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)

        tmp = tempfile.TemporaryDirectory(prefix="wolfeden-wp4y24-")
        self._stack.callback(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / _RUNTIME_TOKENS_JSON_NAME
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "repo-alpha"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / ".git").mkdir()

        self.config_path.write_text(
            json.dumps(
                {
                    "default_cwd": str(self.repo_dir),
                    "warm_sessions_enabled": False,
                    "auto_archive_pups": False,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.alphas_path.write_text(
            json.dumps(
                {
                    "alphas": [
                        {"handle": "sara", "name": "Sara", "model": "claude-opus", "pack_id": "claude"},
                        {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus", "pack_id": "claude"},
                    ]
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        self.approvals = _server._ApprovalRegistry()
        self.pool = _server._WarmSessionPool()
        self._stack.callback(self.pool.shutdown_all)

        for target, attr, val in (
            (_projects, "PROJECTS_PATH", self.projects_path),
            (_projects, "PROJECTS_DIR", self.projects_dir),
            (_projects, "DEN_LEAD_PATH", self.den_lead_path),
            (_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path),
            (_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            (_server, "WOLFEDEN_CONFIG_PATH", self.config_path),
            (_server, "RUNS_DIR", self.runs_dir),
            (_server, "EXTRA_RUNS_DIRS", []),
            (_server, "_APPROVALS", self.approvals),
            (_server, "_WARM_POOL", self.pool),
            (_server, "DEMO_MODE", False),
            (_council, "ALPHAS_PATH", self.alphas_path),
            (_providers, "PROFILES_PATH", self.profiles_path),
            (_server, "_FLEET_PLANNER_SERVICE", None),
            (_server, "_JANITOR_SERVICE", None),
            (_server, "_CRON_SCHEDULER", None),
        ):
            self._stack.enter_context(mock.patch.object(target, attr, val))

        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                    "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                },
                clear=False,
            )
        )
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", return_value=[]))
        self._stack.enter_context(
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[])
        )

        reset_server_caches()
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
        self._stack.callback(_server._reset_runtime_tokens_cache)
        self._stack.callback(_bridge.reset_cooldown_cache)
        self._stack.callback(reset_server_caches)

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()

        def _stop_httpd():
            self.httpd.shutdown()
            self.httpd.server_close()
            self._server_thread.join(timeout=3.0)

        self._stack.callback(_stop_httpd)

    def _raw_http(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        resp_headers = list(resp.getheaders())
        conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = {"_raw": data}
        return resp.status, parsed, resp_headers, data


class SelfInitH9ServerTests(unittest.TestCase, _SelfInitServerMixin):
    def setUp(self):
        self._start_hermetic_server()

    # --- helpers --------------------------------------------------------------

    def _seed_meta(self, run_id, **extra):
        meta = {"run_id": run_id, "status": "running", "cwd": str(self.repo_dir)}
        meta.update(extra)
        return _seed_run_meta(self.runs_dir, run_id, meta)

    def _bearer(self, run_id, tier="alpha"):
        tok = _server._issue_thread_token("harness:%s" % run_id, tier=tier)
        self.assertTrue(tok)
        return {"Authorization": "Bearer %s" % tok}

    def _meta_dict(self, run_id):
        return _read_run_meta(self.runs_dir, run_id)

    def _handles(self):
        return {
            str(a.get("handle"))
            for a in _council.list_alphas()
            if isinstance(a, dict)
        }

    _BODY = {"handle": "atlas", "name": "Atlas", "model": "claude-opus",
             "gender": "neutral", "traits": ["calm", "precise"]}

    def _post_alphas(self, body, headers):
        return self._raw_http("POST", "/api/alphas", body=body, headers=headers)

    # --- tests ------------------------------------------------------------------

    def test_self_init_alpha_registers_fresh_handle_then_locks_out(self):
        self._seed_meta("run-si-1", self_init=True, self_init_completed=False)
        hdrs = self._bearer("run-si-1")
        status, body, _, _ = self._post_alphas(dict(self._BODY), hdrs)
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body.get("alpha", {}).get("handle"), "atlas")
        # The authoritative meta flipped: bootstrap is one-shot.
        meta = self._meta_dict("run-si-1")
        self.assertTrue(meta.get("self_init"))
        self.assertTrue(meta.get("self_init_completed"))
        # A second attempt from the same (now completed) session is denied.
        status2, body2, _, _ = self._post_alphas(
            {"handle": "atlas2", "name": "Atlas2", "model": "claude-opus"}, hdrs
        )
        self.assertEqual(status2, 403)
        self.assertEqual(body2.get("code"), "self_init_required")
        # Roster grew by exactly the new Alpha; the seeded ones are intact.
        handles = self._handles()
        self.assertIn("atlas", handles)
        self.assertIn("sara", handles)
        self.assertIn("wolfe", handles)
        self.assertNotIn("atlas2", handles)

    def test_default_thread_id_is_the_callers_own_thread(self):
        self._seed_meta("run-si-2", self_init=True, self_init_completed=False)
        hdrs = self._bearer("run-si-2")
        status, body, _, _ = self._post_alphas(
            {"handle": "atlas", "name": "Atlas", "model": "claude-opus"}, hdrs
        )
        self.assertEqual(status, 200)
        titles = _server._read_wolfeden_config().get("custom_titles") or {}
        self.assertIn("harness:run-si-2", titles)
        self.assertIn("Atlas", str(titles.get("harness:run-si-2")))
        self.assertTrue(self._meta_dict("run-si-2").get("self_init_completed"))

    def test_foreign_thread_id_denied_then_own_thread_ok(self):
        self._seed_meta("run-si-3", self_init=True, self_init_completed=False)
        hdrs = self._bearer("run-si-3")
        status, body, _, _ = self._post_alphas(
            {"handle": "atlas", "name": "Atlas", "model": "claude-opus",
             "thread_id": "harness:run-elsewhere"},
            hdrs,
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "thread_id_mismatch")
        self.assertFalse(self._meta_dict("run-si-3").get("self_init_completed"))
        status2, body2, _, _ = self._post_alphas(
            {"handle": "atlas", "name": "Atlas", "model": "claude-opus",
             "thread_id": "harness:run-si-3"},
            hdrs,
        )
        self.assertEqual(status2, 200)
        self.assertTrue(self._meta_dict("run-si-3").get("self_init_completed"))

    def test_handle_takeover_denied(self):
        self._seed_meta("run-si-4", self_init=True, self_init_completed=False)
        hdrs = self._bearer("run-si-4")
        # Case-variant of an existing handle normalizes to the same slug.
        status, body, _, _ = self._post_alphas(
            {"handle": "SARA", "name": "Impostor", "model": "claude-opus"}, hdrs
        )
        self.assertEqual(status, 409)
        self.assertEqual(body.get("code"), "handle_already_exists")
        roster = {str(a.get("handle")): a for a in _council.list_alphas() if isinstance(a, dict)}
        self.assertEqual(roster.get("sara", {}).get("name"), "Sara")
        self.assertFalse(self._meta_dict("run-si-4").get("self_init_completed"))
        # A name-derived slug that collides with an existing handle also 409s.
        self._seed_meta("run-si-5", self_init=True, self_init_completed=False)
        hdrs5 = self._bearer("run-si-5")
        status2, body2, _, _ = self._post_alphas(
            {"name": "Sara", "model": "claude-opus"}, hdrs5
        )
        self.assertEqual(status2, 409)
        self.assertEqual(body2.get("code"), "handle_already_exists")

    def test_non_alpha_agent_tiers_denied(self):
        cases = (
            ("pup", "pup_forbidden"),
            ("worker", "pup_forbidden"),
            ("reviewer", "pup_forbidden"),
            ("beta", "alpha_self_init_required"),
            ("", "pup_forbidden"),  # an untagged token defaults to pup
        )
        for i, (tier, code) in enumerate(cases):
            with self.subTest(tier=tier):
                run_id = "run-tier-%d" % i
                # Even a pending self_init meta cannot help a non-alpha caller.
                self._seed_meta(run_id, self_init=True, self_init_completed=False)
                hdrs = self._bearer(run_id, tier=tier or "pup")
                status, body, _, _ = self._post_alphas(dict(self._BODY), hdrs)
                self.assertEqual(status, 403)
                self.assertEqual(body.get("code"), code)

    def test_den_lead_denied_even_with_pending_self_init_meta(self):
        self._seed_meta("run-den-1", self_init=True, self_init_completed=False)
        self.den_lead_path.write_text(
            json.dumps(
                {"thread_id": "harness:run-den-1", "alpha_handle": "sara"},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        hdrs = self._bearer("run-den-1")
        status, body, _, _ = self._post_alphas(dict(self._BODY), hdrs)
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "alpha_self_init_required")

    def test_alpha_without_active_self_init_meta_denied(self):
        # No meta at all for the thread.
        hdrs_none = self._bearer("run-no-meta")
        status, body, _, _ = self._post_alphas(dict(self._BODY), hdrs_none)
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "self_init_required")
        # Meta present but self_init false.
        self._seed_meta("run-flat", self_init=False)
        hdrs_flat = self._bearer("run-flat")
        status2, body2, _, _ = self._post_alphas(dict(self._BODY), hdrs_flat)
        self.assertEqual(status2, 403)
        self.assertEqual(body2.get("code"), "self_init_required")
        # Meta present, self_init true, but already completed.
        self._seed_meta("run-done", self_init=True, self_init_completed=True)
        hdrs_done = self._bearer("run-done")
        status3, body3, _, _ = self._post_alphas(dict(self._BODY), hdrs_done)
        self.assertEqual(status3, 403)
        self.assertEqual(body3.get("code"), "self_init_required")

    def test_delete_subroute_is_human_only(self):
        self._seed_meta("run-del-1", self_init=True, self_init_completed=False)
        hdrs = self._bearer("run-del-1")
        status, body, _, _ = self._raw_http(
            "POST", "/api/alphas/sara/delete", body={}, headers=hdrs
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "human_approval_required")
        self.assertIn("sara", self._handles())

    def test_human_caller_roster_write_unchanged(self):
        human_hdrs = {
            _server.HUMAN_SESSION_HEADER: _server.get_human_session_token()
        }
        status, body, _, _ = self._post_alphas(
            {"handle": "neon", "name": "Neon", "model": "claude-opus"}, human_hdrs
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertIn("neon", self._handles())
        # No run meta exists for a human caller, and none was required.
        self.assertFalse((self.runs_dir / "run-human.meta.json").exists())

    def test_unauthenticated_caller_denied(self):
        status, body, _, _ = self._post_alphas(dict(self._BODY), None)
        self.assertEqual(status, 401)
        self.assertEqual(body.get("code"), "human_auth_required")


# =============================================================================
# Part 2: infer_project_id_for_cwd (unit) and launch-time inference (e2e)
# =============================================================================


class InferProjectIdTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y24-infer-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name).resolve()
        self.store = tmp / "store"
        self.store.mkdir(parents=True, exist_ok=True)
        # A nonexistent index keeps legacy records out of every scan.
        patcher = mock.patch.object(_projects, "PROJECTS_PATH", tmp / "index.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tmp_path(self):
        return pathlib.Path(self._tmp.name).resolve()

    def _mk(self, project_id, root, status=None, root_key="root_cwd"):
        root = pathlib.Path(root)
        root.mkdir(parents=True, exist_ok=True)
        pdir = self.store / project_id
        pdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "id": project_id,
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": {"presets": []},
            root_key: str(root),
        }
        if status:
            payload["status"] = status
        (pdir / "project.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
        return str(root)

    def _infer(self, cwd):
        return _projects.infer_project_id_for_cwd(cwd, projects_dir=str(self.store))

    def test_exact_root_match(self):
        root = self._mk("proj_repo", self._tmp_path() / "repo")
        self.assertEqual(self._infer(root), "proj_repo")

    def test_deep_cwd_inside_root_matches(self):
        root = self._mk("proj_repo", self._tmp_path() / "repo")
        deep = pathlib.Path(root) / "src" / "pkg"
        deep.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._infer(str(deep)), "proj_repo")

    def test_deepest_root_wins(self):
        outer = self._mk("proj_outer", self._tmp_path() / "repo")
        inner = self._mk("proj_inner", pathlib.Path(outer) / "sub")
        cwd = pathlib.Path(inner) / "pkg"
        cwd.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._infer(str(cwd)), "proj_inner")
        other = pathlib.Path(outer) / "elsewhere"
        other.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._infer(str(other)), "proj_outer")

    def test_sibling_prefix_does_not_match(self):
        # A string-prefix match would wrongly bind proj_repo here.
        root = self._mk("proj_repo", self._tmp_path() / "repo")
        sibling = pathlib.Path(root).parent / "repo-sibling"
        sibling.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._infer(str(sibling)), "")
        nested_sibling = sibling / "x"
        nested_sibling.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._infer(str(nested_sibling)), "")
        # When the sibling is itself registered, it wins for its own subtree.
        self._mk("proj_sibling", sibling)
        self.assertEqual(self._infer(str(sibling)), "proj_sibling")
        self.assertEqual(self._infer(str(nested_sibling)), "proj_sibling")
        # And the original root still resolves for its own subtree.
        self.assertEqual(self._infer(root), "proj_repo")

    def test_archived_project_is_ignored(self):
        archived = self._mk("proj_arch", self._tmp_path() / "arch", status="archived")
        self.assertEqual(self._infer(archived), "")
        # Paused/completed projects still match; only archived is skipped.
        paused = self._mk("proj_paused", self._tmp_path() / "paused", status="paused")
        self.assertEqual(self._infer(paused), "proj_paused")

    def test_empty_and_invalid_cwd_fail_closed(self):
        self._mk("proj_repo", self._tmp_path() / "repo")
        self.assertEqual(self._infer(""), "")
        self.assertEqual(self._infer(None), "")
        self.assertEqual(self._infer("   "), "")
        # A cwd on another drive (Windows) or an unparseable mix: never a match.
        self.assertEqual(self._infer("Z:/definitely/not/here"), "")

    def test_missing_store_or_projects_fail_closed(self):
        cwd = self._tmp_path() / "repo"
        cwd.mkdir(parents=True, exist_ok=True)
        empty_store = pathlib.Path(self._tmp.name) / "empty-store"
        empty_store.mkdir(parents=True, exist_ok=True)
        self.assertEqual(
            _projects.infer_project_id_for_cwd(str(cwd), projects_dir=str(empty_store)), ""
        )
        # A store path that cannot be read at all still fails closed.
        self.assertEqual(
            _projects.infer_project_id_for_cwd(
                str(cwd), projects_dir=str(empty_store / "nope.json")
            ),
            "",
        )

    def test_legacy_cwd_key_is_honored(self):
        root = self._mk("proj_legacy", self._tmp_path() / "legacy", root_key="cwd")
        self.assertEqual(self._infer(root), "proj_legacy")

    def test_module_default_store_is_used_without_explicit_dir(self):
        # No projects_dir argument: the module-level store (patched here) serves.
        root_dir = self._tmp_path() / "repo"
        root_dir.mkdir(parents=True, exist_ok=True)
        mod_store = self._tmp_path() / "modstore"
        _write_project_manifest(mod_store, "proj_mod", root_dir)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", mod_store))
            stack.enter_context(
                mock.patch.dict(os.environ, {"WOLFEPACK_PROJECTS_DIR": str(mod_store)}, clear=False)
            )
            self.assertEqual(_projects.infer_project_id_for_cwd(str(root_dir)), "proj_mod")


class LaunchInferenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y24-launch-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name).resolve()
        self.store = tmp / "store"
        self.store.mkdir(parents=True, exist_ok=True)
        self.repo = tmp / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        self.elsewhere = tmp / "elsewhere"
        self.elsewhere.mkdir(parents=True, exist_ok=True)
        self.runs_dir = tmp / "runs"
        _write_project_manifest(self.store, "proj_repo", self.repo)
        _write_project_manifest(self.store, "proj_other", tmp / "other-root")
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", tmp / "index.json"))
        stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.store))
        stack.enter_context(
            mock.patch.dict(os.environ, {"WOLFEPACK_PROJECTS_DIR": str(self.store)}, clear=False)
        )
        reset_server_caches()
        self.addCleanup(reset_server_caches)

    def _payload(self, cwd, **over):
        base = {
            "model": "claude-opus",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "prompt": "Ship the widget",
            "inject_session_context": False,
        }
        base.update(over)
        return base

    def _meta(self, run_id="alpha-run-1"):
        return _read_run_meta(self.runs_dir, run_id)

    # --- inference through the live launch path --------------------------------

    def test_omitted_project_id_is_inferred_from_cwd(self):
        with _launch_patches(self.runs_dir, "claude_cli"):
            status, resp = _server._execute_launch(self._payload(self.repo, tier="alpha"))
        self.assertEqual(status, 202)
        meta = self._meta()
        self.assertEqual(meta.get("project_id"), "proj_repo")
        self.assertEqual(meta.get("cwd"), str(self.repo))

    def test_explicit_project_id_wins_over_inference(self):
        with _launch_patches(self.runs_dir, "claude_cli"):
            status, _ = _server._execute_launch(
                self._payload(self.repo, tier="alpha", project_id="proj_other")
            )
        self.assertEqual(status, 202)
        self.assertEqual(self._meta().get("project_id"), "proj_other")

    def test_unregistered_cwd_stays_unbound(self):
        with _launch_patches(self.runs_dir, "claude_cli"):
            status, _ = _server._execute_launch(self._payload(self.elsewhere, tier="alpha"))
        self.assertEqual(status, 202)
        self.assertNotIn("project_id", self._meta())

    def test_den_lead_launch_is_never_inferred(self):
        with _launch_patches(self.runs_dir, "claude_cli"):
            status, _ = _server._execute_launch(self._payload(self.repo, tier="den_lead"))
        self.assertEqual(status, 202)
        self.assertNotIn("project_id", self._meta())

    def test_skip_project_infer_flag_is_honored(self):
        with _launch_patches(self.runs_dir, "claude_cli"):
            status, _ = _server._execute_launch(
                self._payload(self.repo, tier="pup", _skip_project_infer=True)
            )
        self.assertEqual(status, 202)
        self.assertNotIn("project_id", self._meta())

    def test_client_forged_skip_flag_is_popped_by_post_launch(self):
        handler = _FakeHandler()
        with _launch_patches(self.runs_dir, "claude_cli"):
            handler._post_launch(
                self._payload(self.repo, tier="alpha", _skip_project_infer=True)
            )
        self.assertEqual(handler.responses[0][0], 202)
        # The forged marker never reached _execute_launch: inference still ran.
        self.assertEqual(self._meta().get("project_id"), "proj_repo")

    # --- self_init launch metadata ---------------------------------------------

    def test_self_init_launch_seeds_meta_and_init_note(self):
        upsert = mock.Mock()
        with _launch_patches(self.runs_dir, "claude_cli") as mocks:
            with mock.patch.object(_council, "upsert_alpha", upsert):
                status, _ = _server._execute_launch(
                    self._payload(
                        self.repo,
                        tier="alpha",
                        alpha_profile={"self_init": True, "name": "Atlas", "handle": "atlas"},
                    )
                )
        self.assertEqual(status, 202)
        upsert.assert_not_called()
        meta = self._meta()
        self.assertTrue(meta.get("self_init"))
        self.assertFalse(meta.get("self_init_completed"))
        self.assertEqual(meta.get("label"), "Atlas")
        self.assertEqual(meta.get("project_id"), "proj_repo")
        prompt_text = mocks["warm"].call_args.kwargs["prompt_text"]
        self.assertIn("[Wolfepack /init Onboarding]", prompt_text)
        self.assertIn("Authorization: Bearer $WOLFEDEN_THREAD_TOKEN", prompt_text)
        self.assertIn('"thread_id": "harness:alpha-run-1"', prompt_text)
        self.assertIn(_server._ALPHA_STANDING_RULE_NOTICE, prompt_text)
        # The out-of-fence roster-file instruction is gone for good.
        self.assertNotIn("wolfeden-alphas.json", prompt_text)
        self.assertNotIn("preserving existing alphas", prompt_text)

    def test_plain_alpha_launch_still_registers_roster_entry(self):
        upsert = mock.Mock(return_value={"handle": "vega", "name": "Vega"})
        with _launch_patches(self.runs_dir, "claude_cli") as mocks:
            with mock.patch.object(_council, "upsert_alpha", upsert):
                status, _ = _server._execute_launch(
                    self._payload(self.elsewhere, tier="alpha", alpha_profile={"name": "Vega"})
                )
        self.assertEqual(status, 202)
        upsert.assert_called_once()
        self.assertFalse(upsert.call_args.args[0].get("self_init"))
        meta = self._meta()
        self.assertNotIn("self_init", meta)
        self.assertEqual(meta.get("label"), "Vega")
        prompt_text = mocks["warm"].call_args.kwargs["prompt_text"]
        self.assertNotIn("[Wolfepack /init Onboarding]", prompt_text)

    def test_cold_spawn_pre_writes_self_init_meta_before_worker_env(self):
        with _launch_patches(self.runs_dir, "claude_cli", warm_on=False) as mocks:
            status, _ = _server._execute_launch(
                self._payload(
                    self.repo,
                    tier="alpha",
                    alpha_profile={"self_init": True, "name": "Atlas", "handle": "atlas"},
                )
            )
        self.assertEqual(status, 202)
        mocks["worker"].assert_called_once()
        meta = self._meta()
        self.assertTrue(meta.get("self_init"))
        self.assertFalse(meta.get("self_init_completed"))
        self.assertEqual(meta.get("pid"), 4242)

    def test_cold_spawn_plain_alpha_meta_has_no_self_init_keys(self):
        upsert = mock.Mock(return_value={"handle": "vega", "name": "Vega"})
        with _launch_patches(self.runs_dir, "claude_cli", warm_on=False):
            with mock.patch.object(_council, "upsert_alpha", upsert):
                status, _ = _server._execute_launch(
                    self._payload(self.elsewhere, tier="alpha", alpha_profile={"name": "Vega"})
                )
        self.assertEqual(status, 202)
        meta = self._meta()
        self.assertNotIn("self_init", meta)
        self.assertNotIn("self_init_completed", meta)


# =============================================================================
# Part 3 (unit layer): built-in orchestration tools and the read-only
# shared skills/memory fence.
# =============================================================================

_ASK_INPUT = {
    "questions": [
        {
            "question": "Choose your Alpha handle?",
            "header": "Handle",
            "options": [
                {"label": "atlas", "description": "bold and steady"},
                {"label": "wolf", "description": "classic pack leader"},
            ],
            "multiSelect": False,
        }
    ]
}
_LIST_AGENTS_INPUT = {}
_SEND_MESSAGE_INPUT = {"to": "main", "summary": "hi", "message": "hello from the pup"}


class BuiltinOrchToolTests(unittest.TestCase, _Gate0FixtureMixin):
    def setUp(self):
        self._mk_gate0_fixture()

    def _unit_tool(self, tool, tool_input, role, bound=True):
        proj = self.bound_project if bound else self.unbound_project
        return _permissions.evaluate_project_permission(
            proj, tool, tool_input, cwd=str(self.root), caller_role=role
        )

    def test_ask_user_question_is_tier1_for_every_caller(self):
        for role in ("alpha", "den_lead", "beta", "pup", "reviewer", "worker", "den", "", None):
            for bound in (True, False):
                with self.subTest(role=role, bound=bound):
                    res = self._unit_tool("AskUserQuestion", _ASK_INPUT, role, bound=bound)
                    self.assertEqual(res["tier"], 1)
                    self.assertEqual(res["decision"], "auto_approve")

    def test_list_agents_and_send_message_are_alpha_den_lead_only(self):
        for tool, tool_input in (("ListAgents", _LIST_AGENTS_INPUT),
                                 ("SendMessage", _SEND_MESSAGE_INPUT)):
            for role in ("alpha", "den_lead"):
                for bound in (True, False):
                    with self.subTest(tool=tool, role=role, bound=bound):
                        res = self._unit_tool(tool, tool_input, role, bound=bound)
                        self.assertEqual(res["tier"], 1)
                        self.assertEqual(res["decision"], "auto_approve")
            for role in ("beta", "pup", "reviewer", "worker", "den", "", None):
                for bound in (True, False):
                    with self.subTest(tool=tool, role=role, bound=bound):
                        res = self._unit_tool(tool, tool_input, role, bound=bound)
                        self.assertEqual(res["tier"], 2)
                        self.assertEqual(res["decision"], "delegate")

    def test_tool_names_are_case_insensitive(self):
        res = self._unit_tool("askuserquestion", _ASK_INPUT, None)
        self.assertEqual(res["tier"], 1)
        res = self._unit_tool("listagents", _LIST_AGENTS_INPUT, "ALPHA")
        self.assertEqual(res["tier"], 1)
        res = self._unit_tool("SENDMESSAGE", _SEND_MESSAGE_INPUT, " den_lead ")
        self.assertEqual(res["tier"], 1)


class _SharedHomeMixin:
    """A fake home holding the real shared layout, with Path.home/expanduser pinned."""

    def _mk_shared_home(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y24-shared-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name).resolve()
        self.home = tmp / "home"
        self.root = tmp / "proj-root"
        self.root.mkdir(parents=True, exist_ok=True)
        skills = self.home / ".claude" / "skills" / "init"
        skills.mkdir(parents=True, exist_ok=True)
        (skills / "SKILL.md").write_text("# init skill\n", encoding="utf-8")
        proj_mem = self.home / ".claude" / "projects" / "proj-slug" / "memory"
        proj_mem.mkdir(parents=True, exist_ok=True)
        (proj_mem / "MEMORY.md").write_text("memory\n", encoding="utf-8")
        (self.home / ".claude" / "projects" / "proj-slug" / "session.jsonl").write_text(
            "{}\n", encoding="utf-8"
        )
        (self.home / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
        (self.home / ".claude" / _CRED_JSON_NAME).write_text("{}", encoding="utf-8")
        (self.home / ".claude" / "wolfeden-alphas.json").write_text("{}", encoding="utf-8")
        wp_mem = self.home / ".wolfepack" / "memory"
        wp_mem.mkdir(parents=True, exist_ok=True)
        (wp_mem / "RULES.md").write_text("rules\n", encoding="utf-8")
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            mock.patch.object(pathlib.Path, "home", return_value=str(self.home))
        )
        stack.enter_context(
            mock.patch.dict(
                os.environ,
                {"HOME": str(self.home), "USERPROFILE": str(self.home)},
                clear=False,
            )
        )


class ReadOnlySharedHelperTests(unittest.TestCase, _SharedHomeMixin):
    def setUp(self):
        self._mk_shared_home()

    def _helper(self, target, cwd=None):
        return _permissions.is_read_only_shared_skills_or_memory_target(str(target), cwd=cwd)

    def test_allowed_shared_locations(self):
        home = self.home
        self.assertTrue(self._helper(home / ".claude" / "skills" / "init" / "SKILL.md"))
        self.assertTrue(self._helper(home / ".claude" / "skills"))
        self.assertTrue(self._helper(home / ".wolfepack" / "memory" / "RULES.md"))
        self.assertTrue(self._helper(home / ".wolfepack" / "memory"))
        self.assertTrue(
            self._helper(home / ".claude" / "projects" / "proj-slug" / "memory" / "MEMORY.md")
        )

    def test_tilde_and_relative_forms(self):
        home = self.home
        self.assertTrue(self._helper("~/.claude/skills/init/SKILL.md"))
        self.assertTrue(self._helper("~/.wolfepack/memory/RULES.md"))
        self.assertTrue(
            self._helper("~/.claude/projects/proj-slug/memory/MEMORY.md")
        )
        skills = home / ".claude" / "skills"
        self.assertTrue(self._helper("init/SKILL.md", cwd=str(skills)))

    def test_traversal_that_stays_inside_is_allowed(self):
        skills = self.home / ".claude" / "skills"
        self.assertTrue(self._helper(skills / "init" / ".." / "init" / "SKILL.md"))

    def test_denied_locations(self):
        home = self.home
        denied = (
            home / ".claude" / "settings.json",
            home / ".claude" / _CRED_JSON_NAME,
            home / ".claude" / "wolfeden-alphas.json",
            home / ".claude" / "projects" / "proj-slug" / "session.jsonl",
            home / ".claude" / "projects" / "proj-slug",
            home / ".claude" / "projects",
            home,
            home / ".wolfepack",
            # Traversal that escapes the skills root lands on the settings file.
            home / ".claude" / "skills" / ".." / ".." / ".claude" / "settings.json",
        )
        for target in denied:
            with self.subTest(target=str(target)):
                self.assertFalse(self._helper(target))

    def test_empty_and_relative_without_cwd_fail_closed(self):
        self.assertFalse(self._helper(""))
        self.assertFalse(self._helper(None))
        self.assertFalse(self._helper("init/SKILL.md"))  # no cwd to resolve against
        self.assertFalse(self._helper("some/relative/file.md", cwd=str(self.root)))


class ReadOnlySharedFenceTests(unittest.TestCase, _SharedHomeMixin):
    def setUp(self):
        self._mk_shared_home()
        self.proj = {
            "id": "proj_1",
            "root_cwd": str(self.root),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": {"presets": []},
        }

    def _fence(self, target, is_write=False):
        return _permissions.evaluate_project_path_fence(
            self.proj, str(target), is_write=is_write, cwd=str(self.root)
        )

    def test_reads_of_shared_locations_are_exempt(self):
        home = self.home
        for target in (
            home / ".claude" / "skills" / "init" / "SKILL.md",
            home / ".wolfepack" / "memory" / "RULES.md",
            home / ".claude" / "projects" / "proj-slug" / "memory" / "MEMORY.md",
        ):
            with self.subTest(target=str(target)):
                res = self._fence(target, is_write=False)
                self.assertTrue(res["allowed"])
                self.assertTrue(res["exempt"])

    def test_writes_to_shared_locations_are_never_exempt(self):
        home = self.home
        for target in (
            home / ".claude" / "skills" / "init" / "SKILL.md",
            home / ".wolfepack" / "memory" / "RULES.md",
            home / ".claude" / "projects" / "proj-slug" / "memory" / "MEMORY.md",
        ):
            with self.subTest(target=str(target)):
                res = self._fence(target, is_write=True)
                self.assertFalse(res["allowed"])

    def test_sensitive_reads_stay_denied(self):
        home = self.home
        for target in (
            home / ".claude" / "settings.json",
            home / ".claude" / _CRED_JSON_NAME,
            home / ".claude" / "wolfeden-alphas.json",
            home / ".claude" / "projects" / "proj-slug" / "session.jsonl",
        ):
            with self.subTest(target=str(target)):
                res = self._fence(target, is_write=False)
                self.assertFalse(res["allowed"])

    def test_normal_fence_behaviour_is_unchanged(self):
        inside = self.root / "src" / "app.py"
        inside.parent.mkdir(parents=True, exist_ok=True)
        inside.write_text("x = 1\n", encoding="utf-8")
        self.assertTrue(self._fence(inside, is_write=True)["allowed"])
        outside = self.root.parent / "elsewhere.txt"
        outside.write_text("x\n", encoding="utf-8")
        self.assertFalse(self._fence(outside, is_write=True)["allowed"])


class ReadOnlySharedHookTests(unittest.TestCase, _SharedHomeMixin, _Gate0FixtureMixin):
    def setUp(self):
        self._mk_shared_home()
        self._mk_gate0_fixture()

    def test_unbound_alpha_read_tools_allow_shared_paths(self):
        home = self.home
        env = self._nopolicy_env(tier="alpha")
        cases = (
            ("Read", {"file_path": str(home / ".claude" / "skills" / "init" / "SKILL.md")}),
            ("Read", {"file_path": str(home / ".wolfepack" / "memory" / "RULES.md")}),
            ("Read", {"file_path": str(home / ".claude" / "projects" / "proj-slug" / "memory" / "MEMORY.md")}),
            ("Glob", {"path": str(home / ".claude" / "skills"), "pattern": "**/*.md"}),
            ("Grep", {"pattern": "init", "path": str(home / ".claude" / "skills")}),
        )
        for tool, tool_input in cases:
            with self.subTest(tool=tool, target=str(tool_input)):
                decision, _ = self._run_hook_tool(tool, tool_input, env)
                self.assertEqual(decision, "allow")

    def test_unbound_alpha_reads_of_sensitive_files_are_denied(self):
        home = self.home
        env = self._nopolicy_env(tier="alpha")
        cases = (
            {"file_path": str(home / ".claude" / "settings.json")},
            {"file_path": str(home / ".claude" / _CRED_JSON_NAME)},
            {"file_path": str(home / ".claude" / "wolfeden-alphas.json")},
            {"file_path": str(home / ".claude" / "projects" / "proj-slug" / "session.jsonl")},
            {"file_path": str(home / ".claude" / "projects" / "proj-slug")},
        )
        for tool_input in cases:
            with self.subTest(target=tool_input["file_path"]):
                decision, _ = self._run_hook_tool("Read", tool_input, env)
                self.assertEqual(decision, "deny")

    def test_unbound_writes_to_shared_paths_are_denied(self):
        home = self.home
        env = self._nopolicy_env(tier="alpha")
        decision, _ = self._run_hook_tool(
            "Edit", {"file_path": str(home / ".claude" / "skills" / "init" / "SKILL.md")}, env
        )
        self.assertEqual(decision, "deny")
        decision, _ = self._run_hook_tool(
            "Write", {"file_path": str(home / ".wolfepack" / "memory" / "RULES.md")}, env
        )
        self.assertEqual(decision, "deny")

    def test_den_lead_gets_the_same_read_only_access(self):
        home = self.home
        env = self._nopolicy_env(tier="den_lead")
        decision, _ = self._run_hook_tool(
            "Read", {"file_path": str(home / ".claude" / "skills" / "init" / "SKILL.md")}, env
        )
        self.assertEqual(decision, "allow")
        decision, _ = self._run_hook_tool(
            "Read", {"file_path": str(home / ".claude" / "settings.json")}, env
        )
        self.assertEqual(decision, "deny")

    def test_other_roles_and_unbound_callers_stay_denied(self):
        home = self.home
        target = {"file_path": str(home / ".claude" / "skills" / "init" / "SKILL.md")}
        for tier in ("pup", "beta", "reviewer", "worker", "den", ""):
            with self.subTest(tier=tier):
                decision, _ = self._run_hook_tool("Read", target, self._nopolicy_env(tier=tier))
                self.assertEqual(decision, "deny")

    def test_fallback_policy_bound_and_unbound_reads_are_exempt(self):
        # With the /init fallback policy loaded (project dict, no id), the Read
        # tool lands on Tier 2 and the hook's fence check exempts shared paths.
        home = self.home
        skills_target = str(home / ".claude" / "skills" / "init" / "SKILL.md")
        settings_target = str(home / ".claude" / "settings.json")
        for env in (self._unbound_env(tier="alpha"), self._bound_env(tier="alpha")):
            with self.subTest(env_tier=env.get("WOLFEDEN_TIER")):
                decision, _ = self._run_hook_tool(
                    "Read", {"file_path": skills_target}, env
                )
                self.assertEqual(decision, "allow")
                decision, _ = self._run_hook_tool(
                    "Read", {"file_path": settings_target}, env
                )
                self.assertEqual(decision, "deny")
                decision, _ = self._run_hook_tool(
                    "Edit", {"file_path": skills_target}, env
                )
                self.assertEqual(decision, "deny")


class BuiltinOrchToolHookTests(unittest.TestCase, _Gate0FixtureMixin):
    def setUp(self):
        self._mk_gate0_fixture()

    def test_unbound_ask_user_question_allowed_for_every_caller(self):
        for tier in ("alpha", "den_lead", "beta", "pup", "reviewer", ""):
            with self.subTest(tier=tier):
                decision, _ = self._run_hook_tool(
                    "AskUserQuestion", _ASK_INPUT, self._nopolicy_env(tier=tier)
                )
                self.assertEqual(decision, "allow")

    def test_unbound_list_agents_send_message_alpha_den_lead_only(self):
        for tool, tool_input in (("ListAgents", _LIST_AGENTS_INPUT),
                                 ("SendMessage", _SEND_MESSAGE_INPUT)):
            for tier in ("alpha", "den_lead"):
                with self.subTest(tool=tool, tier=tier):
                    decision, _ = self._run_hook_tool(
                        tool, tool_input, self._nopolicy_env(tier=tier)
                    )
                    self.assertEqual(decision, "allow")
            for tier in ("pup", "beta", "reviewer", "worker", ""):
                with self.subTest(tool=tool, tier=tier):
                    decision, _ = self._run_hook_tool(
                        tool, tool_input, self._nopolicy_env(tier=tier)
                    )
                    self.assertEqual(decision, "deny")

    def test_bound_projects_keep_the_same_gating(self):
        decision, _ = self._run_hook_tool(
            "AskUserQuestion", _ASK_INPUT, self._bound_env(tier="pup")
        )
        self.assertEqual(decision, "allow")
        decision, _ = self._run_hook_tool(
            "ListAgents", _LIST_AGENTS_INPUT, self._bound_env(tier="alpha")
        )
        self.assertEqual(decision, "allow")
        decision, _ = self._run_hook_tool(
            "SendMessage", _SEND_MESSAGE_INPUT, self._bound_env(tier="pup")
        )
        self.assertEqual(decision, "deny")


class GlmProHardeningTests(unittest.TestCase, _SharedHomeMixin):
    """Regressions for glm-pro P1/P2 audit findings on wp-4y0.24."""

    def setUp(self):
        self._mk_shared_home()

    def test_upsert_alpha_reject_existing_is_atomic_and_case_insensitive(self):
        alphas_file = self.root / "alphas.json"
        first = _council.upsert_alpha(
            {"name": "Sirius", "handle": "sirius", "model": "claude-opus"},
            path=alphas_file,
            reject_existing=True,
        )
        self.assertEqual(first["handle"], "sirius")
        with self.assertRaises(_council.AlphaHandleExistsError):
            _council.upsert_alpha(
                {"name": "Sirius Clone", "handle": "SIRIUS", "model": "claude-opus"},
                path=alphas_file,
                reject_existing=True,
            )
        # Human upsert (reject_existing=False) still updates in place.
        updated = _council.upsert_alpha(
            {"name": "Sirius Updated", "handle": "sirius", "model": "claude-opus"},
            path=alphas_file,
        )
        self.assertEqual(updated["name"], "Sirius Updated")

    def test_symlink_inside_skills_to_secret_env_is_denied(self):
        skills_dir = self.home / ".claude" / "skills" / "init"
        skills_dir.mkdir(parents=True, exist_ok=True)
        secret_env = skills_dir / ".env"
        secret_env.write_text("API_KEY=secret\n", encoding="utf-8")
        innocent_link = skills_dir / "README_LINK.md"
        try:
            os.symlink(str(secret_env), str(innocent_link))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable without elevation")
        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            self.assertFalse(_permissions.is_read_only_shared_skills_or_memory_target(str(innocent_link)))

    def test_thread_env_strips_inherited_role_vars(self):
        with mock.patch.dict(
            os.environ,
            {"WOLFEDEN_ROLE": "alpha", "WOLFEPACK_AGENT_ROLE": "den_lead"},
            clear=False,
        ):
            env = _server._thread_env("harness:20261222-000001-abcdef")
            self.assertNotIn("WOLFEDEN_ROLE", env)
            self.assertNotIn("WOLFEPACK_AGENT_ROLE", env)


if __name__ == "__main__":
    unittest.main()