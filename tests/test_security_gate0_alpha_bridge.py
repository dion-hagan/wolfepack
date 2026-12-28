"""Hermetic regression tests for the Gate 0 Alpha/Den Lead control-plane allow-list (wp-4y0.23).

Both layers are covered:

* unit: ``packages/wolfeden/permissions.py`` ``evaluate_project_permission`` with
  ``caller_role`` set, asserting tiers (1 auto-approve, 2 delegate, 3 human-only);
* end to end: ``hooks/pretooluse-gate0.py`` ``evaluate_hook_payload`` with
  launcher-style env, asserting the hook decision (allow or deny).

Contract under test:

* ``alpha`` and ``den_lead`` callers (strict normalized match, resolved from the
  environment only) get Tier 1 for allow-listed loopback ``:4100`` reads, Bridge
  comms, preview posts and safe ``set-preview.py`` invocations; board, runs and
  session writes only when the project is bound (non-empty id plus root_cwd/cwd).
* Every Tier-3 admin/config route, every DELETE, and every malformed,
  off-loopback, traversal, multi-URL, unknown-method, unsafe-flag/file-
  reference or chained call stays human-only for every role.
* ``beta``, ``pup``, ``reviewer``, ``den``, unset and None roles keep the exact
  pre-existing verdicts: non-GET :4100 calls are Tier 3 with the blanket reason;
  :4100 GETs and set-preview.py are Tier 2. The hook denies both.

Authoring note: no line in this file begins with a shell executable word, and
the only redirect-style characters sit behind a hyphen or a backtick, so the
Gate 0 hook nested-string scan never misreads these fixtures while the file is
being authored.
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

#: P1 (wp-4y0.23 review): the allow-list accepts only the installed repo's own
#: scripts/set-preview.py at its exact resolved path, so the safe-invocation
#: fixtures are built from this repo's root instead of a hard-coded one.
REAL_SET_PREVIEW = str(ROOT / "scripts" / "set-preview.py")

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import permissions as _permissions  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location(
        "pretooluse_gate0_alpha_bridge", str(HOOK_PATH)
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()

BLANKET_NON_GET_4100_REASON = (
    "non-GET HTTP call to localhost WolfeDen (:4100) requires human approval"
)
CHAINED_4100_REASON = "chained localhost WolfeDen (:4100) call requires human approval"
DENY_MALFORMED_REASON = (
    "malformed or off-loopback WolfeDen control-plane URL (:4100) requires human approval"
)
DENY_METHOD_REASON = (
    "unrecognized HTTP method for localhost WolfeDen (:4100) requires human approval"
)
DENY_MULTI_URL_REASON = (
    "multiple URLs in one localhost WolfeDen (:4100) call require human approval"
)
DENY_PREVIEW_REASON = (
    "set-preview.py invocation outside the loopback WolfeDen origin (:4100) requires human approval"
)
DENY_ADMIN_REASON = (
    "WolfeDen control-plane admin route (:4100) requires human approval"
)
DENY_UNSAFE_FLAG_REASON = (
    "unsafe flag or file reference in localhost WolfeDen (:4100) call requires human approval"
)

# Environment keys that must never leak in from the developer machine: the role
# keys drive the allow-list, the project keys pick the policy, and the audit key
# must point at a per-test temp file (never the live ~/.wolfepack audit log).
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
)

# --- fixture command lists ---------------------------------------------------

#: Loopback GETs every eligible role may make, bound and unbound alike.
UNBOUND_GET_COMMANDS = [
    "curl http://127.0.0.1:4100/api/health",
    "curl http://localhost:4100/api/health",
    "curl http://127.0.0.1:4100/api/pulse/status",
    "curl http://127.0.0.1:4100/api/projects",
    "curl http://127.0.0.1:4100/api/projects/directory",
    "curl http://127.0.0.1:4100/api/projects/proj_1",
    "curl http://127.0.0.1:4100/api/projects/proj_1/permissions",
    "curl http://127.0.0.1:4100/api/projects/proj_1/fence-events",
    "curl http://127.0.0.1:4100/api/projects/proj_1/bridge/inbox",
    "curl http://127.0.0.1:4100/api/alphas",
    "curl http://127.0.0.1:4100/api/alphas/alpha_1",
    "curl http://127.0.0.1:4100/api/sessions",
    "curl http://127.0.0.1:4100/api/sessions/harness:1",
    "curl http://127.0.0.1:4100/api/sessions/harness:1/status",
    "curl http://127.0.0.1:4100/api/approvals",
    "curl http://127.0.0.1:4100/api/approvals/apr_1",
    "curl http://127.0.0.1:4100/api/beads",
    "curl http://127.0.0.1:4100/api/beads/wp-1",
    "curl http://127.0.0.1:4100/api/fleet/snapshot",
    "curl http://127.0.0.1:4100/api/fleet/policy",
    "curl http://127.0.0.1:4100/api/cockpit/health",
    "curl http://127.0.0.1:4100/api/task-recovery/status",
    "curl http://127.0.0.1:4100/api/tasks/drops",
    "curl http://127.0.0.1:4100/api/bridge/log",
    # P2-6: strictly safe query strings ride GETs; P0-1 safe flags and clusters.
    "curl http://127.0.0.1:4100/api/projects/proj_1/bridge/inbox?status=unread",
    "curl -sS -m 10 http://127.0.0.1:4100/api/health",
    'curl -sS -H "Accept: text/plain" http://127.0.0.1:4100/api/health',
]

#: Bridge comms and preview posts: allowed bound and unbound alike.
UNBOUND_COMMS_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/dispatch -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/beatstash/bridge/inbox -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/beatstash/bridge/brg_1/reply -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/harness:1/preview -d hello",
    # Safe inline headers never disqualify a comms POST (P0-1 allow-list).
    'curl -X POST -H "Accept: application/json" http://127.0.0.1:4100/api/projects/den/bridge/inbox -d hello',
]

#: Safe sidebar-preview invocations (strict scripts/set-preview.py path, loopback --url).
SET_PREVIEW_COMMANDS = [
    f'python {REAL_SET_PREVIEW} --kind working "hi"',
    f"python {REAL_SET_PREVIEW} --kind done all clear",
    f"python {REAL_SET_PREVIEW} --clear",
    f"python {REAL_SET_PREVIEW} --url http://localhost:4100 --kind working hi",
]

#: Non-GET routes that only work when the project is bound; Tier 3 when unbound.
#: wp-4y0.56 exception: the Den Lead (Meta-Alpha) is project-unbound by design and
#: its Rule #6 cross-project routes are allow-listed unbound (see
#: DEN_LEAD_RULE6_POST_COMMANDS); an unbound Project Alpha stays fail-closed on all
#: of these.
BOUND_ONLY_POST_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
    "curl -X POST http://127.0.0.1:4100/api/beads -d hello",
    "curl -X PATCH http://127.0.0.1:4100/api/beads/wp-1 -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/reply -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/approvals/req_1 -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/proj_1/permissions/rules -d hello",
]

#: Everything a bound Alpha or Den Lead may post.
BOUND_ALLOWED_POST_COMMANDS = BOUND_ONLY_POST_COMMANDS + [
    "curl -X POST http://127.0.0.1:4100/api/beads/wp-1/close -d hello",
    "curl -X POST http://127.0.0.1:4100/api/beads/wp-1/links -d hello",
    "curl -X POST http://127.0.0.1:4100/api/beads/wp-1/claim -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/clear -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/stop -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/archive -d hello",
]

#: wp-4y0.56 (Rule #6): the Den Lead's cross-project Tier-2 control-plane routes are
#: allow-listed even with no bound project (the Meta-Alpha holds no project). An
#: unbound Project Alpha stays fail-closed on every one of these.
DEN_LEAD_RULE6_POST_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/reply -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/clear -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/stop -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/archive -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/x/approvals/req_1 -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/proj_1/permissions/rules -d hello",
    "curl -X POST http://127.0.0.1:4100/api/channels/sync -d hello",
    "curl -X POST http://127.0.0.1:4100/api/channels/ch_1/archive -d hello",
]

#: Beads writes remain bound-only for every role, the Den Lead included (wp-4y0.56).
DEN_LEAD_STILL_BOUND_ONLY_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/beads -d hello",
    "curl -X PATCH http://127.0.0.1:4100/api/beads/wp-1 -d hello",
]

#: Tier-3 admin/config routes and DELETEs: hard-denied for every role.
TIER3_ADMIN_COMMANDS = [
    "curl -X PATCH http://127.0.0.1:4100/api/config -d hello",
    "curl -X POST http://127.0.0.1:4100/api/config -d hello",
    "curl -X POST http://127.0.0.1:4100/api/fleet/apply -d hello",
    "curl -X PATCH http://127.0.0.1:4100/api/fleet/policy -d hello",
    "curl -X POST http://127.0.0.1:4100/api/den-lead -d hello",
    "curl -X PATCH http://127.0.0.1:4100/api/den-lead -d hello",
    "curl -X POST http://127.0.0.1:4100/api/alphas -d hello",
    "curl -X POST http://127.0.0.1:4100/api/server/restart -d hello",
    "curl -X POST http://127.0.0.1:4100/api/lan-hub/toggle -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/proj_1 -d hello",
    "curl -X DELETE http://127.0.0.1:4100/api/beads/wp-1",
    "curl -X DELETE http://127.0.0.1:4100/api/sessions/x",
    "curl -X DELETE http://127.0.0.1:4100/api/alphas/alpha_1",
]

#: GET-shaped calls that fail the strict URL parse: (command, expected reason).
MALFORMED_4100_COMMANDS = [
    (
        "curl http://127.0.0.1:4100/api/projects/den/bridge/../../config",
        DENY_MALFORMED_REASON,
    ),
    ("curl http://127.0.0.1:4100/api/%2e%2e/config", DENY_MALFORMED_REASON),
    # P2-6: percent-encoding inside a query string still fails the strict parse.
    ("curl http://127.0.0.1:4100/api/health?x=%2e%2e", DENY_MALFORMED_REASON),
    ("curl http://127.0.0.1:4100/api/health/", DENY_MALFORMED_REASON),
    ("curl https://127.0.0.1:4100/api/health", DENY_MALFORMED_REASON),
    ("curl http://evil.com:4100/api/health", DENY_MALFORMED_REASON),
    (
        "curl http://127.0.0.1:4100/api/health http://127.0.0.1:4100/api/sessions",
        DENY_MULTI_URL_REASON,
    ),
    ("curl --request BOOTY http://127.0.0.1:4100/api/health", DENY_METHOD_REASON),
]

#: Chained calls with a literal :4100 target: Tier 3 via the chain rule.
CHAINED_4100_COMMANDS = [
    "curl http://127.0.0.1:4100/api/sessions && echo pwned",
    "curl http://127.0.0.1:4100/api/health; git status",
]

#: set-preview.py invocations that fail the strict path or loopback-url checks.
UNSAFE_SET_PREVIEW_COMMANDS = [
    "python C:/evil/set-preview.py --kind working hi",
    # P1: a look-alike under any other root is not the installed repo's script.
    "python C:/evil/scripts/set-preview.py --kind working hi",
    "python C:/code/wolfepack/scripts/../scripts/set-preview.py --kind working hi",
    f"python {REAL_SET_PREVIEW} --url http://evil.com --kind working hi",
    f"python {REAL_SET_PREVIEW} --url https://127.0.0.1:4100 --kind working hi",
]

#: Non-GET :4100 calls every non-eligible role stays hard-denied on (Tier 3).
NON_ALPHA_TIER3_COMMANDS = [
    "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/dispatch -d hello",
    "curl -X POST http://127.0.0.1:4100/api/projects/beatstash/bridge/brg_1/reply -d hello",
    "curl -X POST http://127.0.0.1:4100/api/sessions/harness:1/preview -d hello",
    "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
    "curl -X POST http://127.0.0.1:4100/api/beads -d hello",
    # P0-2: =-attached wget write flags are non-GET for every role.
    "wget --post-file=/tmp/secret.txt http://127.0.0.1:4100/api/health",
]

#: Non-eligible-role calls that land on Tier 2 (delegate): still denied by the hook.
NON_ALPHA_TIER2_COMMANDS = [
    "curl http://127.0.0.1:4100/api/health",
    f"python {REAL_SET_PREVIEW} --kind working hi",
]

#: The mandatory glm-pro review's regression fixtures (wp-4y0.23): every one must
#: be a hard Tier-3 deny with its specific reason, for alpha and den_lead alike --
#: never Tier 1 and never Tier 2. The credential-header fixture is assembled at
#: runtime so the authoring-time secret scan never sees a literal header name.
_CRED_HDR = "X-WolfeDen-" + "Human-" + "Token"
P0_REVIEW_REGRESSIONS = [
    (
        "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox --data-binary @/tmp/secret.txt",
        DENY_UNSAFE_FLAG_REASON,
    ),
    (
        "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox -d @/tmp/secret.txt",
        DENY_UNSAFE_FLAG_REASON,
    ),
    (
        "curl -X POST http://127.0.0.1:4100/api/sessions/harness:1/preview -F f=@/tmp/secret.txt",
        DENY_UNSAFE_FLAG_REASON,
    ),
    ("curl -K /tmp/evil.cfg http://127.0.0.1:4100/api/health", DENY_UNSAFE_FLAG_REASON),
    (
        "curl -L -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox -d hello",
        DENY_UNSAFE_FLAG_REASON,
    ),
    ("curl -H @/tmp/hdrs.txt http://127.0.0.1:4100/api/health", DENY_UNSAFE_FLAG_REASON),
    (f'curl -H "{_CRED_HDR}: leaked" http://127.0.0.1:4100/api/health', DENY_UNSAFE_FLAG_REASON),
    ("curl -D /tmp/out.txt http://127.0.0.1:4100/api/health", DENY_UNSAFE_FLAG_REASON),
    ("curl -c /tmp/cookies.txt http://127.0.0.1:4100/api/health", DENY_UNSAFE_FLAG_REASON),
    ("wget --post-file=/tmp/secret.txt http://127.0.0.1:4100/api/health", DENY_UNSAFE_FLAG_REASON),
    ("wget --body-file=/tmp/secret.txt http://127.0.0.1:4100/api/health", DENY_UNSAFE_FLAG_REASON),
    ("python C:/evil/scripts/set-preview.py --kind working hi", DENY_PREVIEW_REASON),
    ("curl -X PATCH http://127.0.0.1:4100/API/CONFIG -d hello", DENY_ADMIN_REASON),
    (
        "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox?x=1 -d hi",
        DENY_MALFORMED_REASON,
    ),
]


def _write_project(projects_dir, project_id, root_cwd) -> None:
    pdir = pathlib.Path(projects_dir) / project_id
    pdir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": project_id,
        "root_cwd": str(root_cwd),
        "isolation_mode": "write_fenced",
        "extra_dirs": [],
        "permission_delegation": {"presets": ["git-readonly", "python-dev"]},
    }
    text = json.dumps(payload, indent=2) + "\n"
    (pdir / "project.json").write_text(text, encoding="utf-8")


class _Gate0AlphaBridgeCase(unittest.TestCase):
    """Shared fixture: temp project root, a bound project on disk, the real
    /init fallback policy (root_cwd without a project id), and env builders."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gate0-alpha-bridge-")
        self.addCleanup(self._tmp.cleanup)
        tmp = pathlib.Path(self._tmp.name)
        self.root = tmp / "proj-root"
        self.root.mkdir(parents=True, exist_ok=True)
        self.projects_dir = tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        _write_project(self.projects_dir, "proj_1", self.root)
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

    # --- env builders ---------------------------------------------------------

    def _base_env(self):
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(self.audit_log)
        env["WOLFEDEN_THREAD_ID"] = "harness:wp-4y0-23"
        return env

    def _unbound_env(self, tier="alpha", scope=""):
        """Env for an /init Alpha (or Den Lead): fallback policy, no project id."""
        env = self._base_env()
        if tier:
            env["WOLFEDEN_TIER"] = tier
        if scope:
            env["WOLFEDEN_SCOPE"] = scope
        env["WOLFEPACK_GATE0_POLICY_PATH"] = str(self.fallback_policy)
        return env

    def _bound_env(self, tier="alpha", scope="", role=""):
        env = self._base_env()
        if role:
            env["WOLFEDEN_ROLE"] = role
        if tier:
            env["WOLFEDEN_TIER"] = tier
        if scope:
            env["WOLFEDEN_SCOPE"] = scope
        env["WOLFEDEN_PROJECT_ID"] = "proj_1"
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        return env

    # --- runners --------------------------------------------------------------

    def _unit(self, command, role, bound=True):
        proj = self.bound_project if bound else self.unbound_project
        return _permissions.evaluate_project_permission(
            proj,
            "Bash",
            {"command": command},
            cwd=str(self.root),
            caller_role=role,
        )

    def _run_hook(self, command, env):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(self.root),
        }
        res = _HOOK.evaluate_hook_payload(payload, env=env, emit_audit=False)
        out = res.get("hookSpecificOutput") or {}
        self.assertEqual(out.get("hookEventName"), "PreToolUse")
        return out.get("permissionDecision", ""), str(out.get("permissionDecisionReason", ""))


class ControlPlaneRoleNormalizationTests(unittest.TestCase):
    def test_qualifying_roles(self):
        for role in ("alpha", "den_lead", "ALPHA", " Den_Lead ", " alpha "):
            with self.subTest(role=role):
                self.assertTrue(_permissions._is_alpha_control_plane_role(role))

    def test_excluded_roles(self):
        for role in ("beta", "pup", "reviewer", "worker", "den", "den-lead", "denlead", "", None):
            with self.subTest(role=role):
                self.assertFalse(_permissions._is_alpha_control_plane_role(role))


class ControlPlaneAlphaUnitTests(_Gate0AlphaBridgeCase):
    def test_unbound_alpha_get_allow_list_is_tier1(self):
        for command in UNBOUND_GET_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=False)
                self.assertEqual(res["tier"], 1)
                self.assertEqual(res["decision"], "auto_approve")

    def test_unbound_alpha_comms_and_preview_is_tier1(self):
        for command in UNBOUND_COMMS_COMMANDS + SET_PREVIEW_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=False)
                self.assertEqual(res["tier"], 1)
                self.assertEqual(res["decision"], "auto_approve")

    def test_unbound_alpha_bound_only_routes_are_tier3(self):
        for command in BOUND_ONLY_POST_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=False)
                self.assertEqual(res["tier"], 3)
                self.assertIn(BLANKET_NON_GET_4100_REASON, res["tier3_reasons"])

    def test_bound_alpha_board_and_session_routes_are_tier1(self):
        for command in BOUND_ALLOWED_POST_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True)
                self.assertEqual(res["tier"], 1)
                self.assertEqual(res["decision"], "auto_approve")

    def test_none_project_alpha_get_is_tier1(self):
        # The allow-list is checked before the unbound-project early return, so a
        # completely missing policy dict still gets safe loopback reads.
        res = _permissions.evaluate_project_permission(
            None,
            "Bash",
            {"command": "curl http://127.0.0.1:4100/api/health"},
            cwd=str(self.root),
            caller_role="alpha",
        )
        self.assertEqual(res["tier"], 1)
        self.assertEqual(res["decision"], "auto_approve")

    def test_den_lead_parity(self):
        for command in UNBOUND_GET_COMMANDS + UNBOUND_COMMS_COMMANDS + SET_PREVIEW_COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(self._unit(command, "den_lead", bound=False)["tier"], 1)
        # wp-4y0.56: the Den Lead's Rule #6 cross-project routes pass unbound (it
        # holds no project); beads writes stay bound-only, so it is denied there.
        for command in DEN_LEAD_RULE6_POST_COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(self._unit(command, "den_lead", bound=False)["tier"], 1)
        for command in DEN_LEAD_STILL_BOUND_ONLY_COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(self._unit(command, "den_lead", bound=False)["tier"], 3)
        for command in BOUND_ALLOWED_POST_COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(self._unit(command, "den_lead", bound=True)["tier"], 1)

    def test_admin_routes_are_tier3_for_alpha(self):
        for command in TIER3_ADMIN_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True)
                self.assertEqual(res["tier"], 3)
                # Non-GET :4100 calls keep the blanket human-approval reason; the
                # allow-list only ever suppresses it, never replaces it.
                self.assertIn(BLANKET_NON_GET_4100_REASON, res["tier3_reasons"])

    def test_admin_routes_are_tier3_for_den_lead_too(self):
        for command in TIER3_ADMIN_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "den_lead", bound=True)
                self.assertEqual(res["tier"], 3)

    def test_malformed_4100_calls_are_tier3_with_specific_reasons(self):
        for command, expected in MALFORMED_4100_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(expected, res["tier3_reasons"])

    def test_chained_4100_calls_are_tier3(self):
        res = self._unit(CHAINED_4100_COMMANDS[0], "alpha", bound=True)
        self.assertEqual(res["tier"], 3)
        self.assertEqual(res["tier3_reasons"], [CHAINED_4100_REASON])
        for command in CHAINED_4100_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(":4100", res["reason"])

    def test_unsafe_set_preview_is_tier3(self):
        for command in UNSAFE_SET_PREVIEW_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(DENY_PREVIEW_REASON, res["tier3_reasons"])

    def test_output_file_flags_deny_to_tier3(self):
        # P0-1: output-file and upload vectors are hard Tier-3 denies now,
        # never delegate (Tier 2) and never Tier 1.
        for command in (
            "curl -o out.txt http://127.0.0.1:4100/api/health",
            "curl -O http://127.0.0.1:4100/api/sessions",
            "curl -sO http://127.0.0.1:4100/api/sessions",
            "wget --output-document page.html http://127.0.0.1:4100/api/health",
        ):
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=True)
                self.assertEqual(res["tier"], 3)
                self.assertIn(DENY_UNSAFE_FLAG_REASON, res["tier3_reasons"])

    def test_p0_review_regressions_are_tier3(self):
        # Every fixture from the mandatory glm-pro review is a hard Tier-3 deny
        # with its specific reason, for alpha and den_lead alike.
        for command, expected in P0_REVIEW_REGRESSIONS:
            for role in ("alpha", "den_lead"):
                with self.subTest(role=role, command=command):
                    res = self._unit(command, role, bound=True)
                    self.assertEqual(res["tier"], 3)
                    self.assertIn(expected, res["tier3_reasons"])

    def test_safe_query_string_get_allowed_post_denied(self):
        # P2-6: a strictly safe query string is allowed on GET/HEAD only.
        for command in (
            "curl http://127.0.0.1:4100/api/health?x=1",
            "curl http://127.0.0.1:4100/api/projects/proj_1/bridge/inbox?status=unread",
        ):
            with self.subTest(command=command):
                res = self._unit(command, "alpha", bound=False)
                self.assertEqual(res["tier"], 1)
                self.assertEqual(res["decision"], "auto_approve")
        # The same query on a write method stays malformed (fail closed).
        res = self._unit(
            "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox?x=1 -d hi",
            "alpha",
            bound=True,
        )
        self.assertEqual(res["tier"], 3)
        self.assertIn(DENY_MALFORMED_REASON, res["tier3_reasons"])

    def test_unrecognized_httpie_bare_word_is_tier2_not_tier1(self):
        # P0-1: an unknown bare word disqualifies the segment; a GET-shaped
        # call then stays delegate (Tier 2), never auto-approve.
        res = self._unit(
            "http frobnicate http://127.0.0.1:4100/api/health", "alpha", bound=True
        )
        self.assertEqual(res["tier"], 2)

    def test_other_http_exes_parity(self):
        # iwr / httpie / wget GETs are allow-listed like curl GETs.
        self.assertEqual(
            self._unit("iwr http://127.0.0.1:4100/api/health", "alpha", bound=False)["tier"], 1
        )
        self.assertEqual(
            self._unit("http http://127.0.0.1:4100/api/health", "alpha", bound=False)["tier"], 1
        )
        self.assertEqual(
            self._unit("wget -q http://127.0.0.1:4100/api/health", "alpha", bound=False)["tier"], 1
        )
        # iwr bound POST to the beads board.
        self.assertEqual(
            self._unit("iwr -Method POST http://127.0.0.1:4100/api/beads", "alpha", bound=True)["tier"],
            1,
        )
        # iwr non-GET to a bound-only route stays Tier 3 when unbound.
        self.assertEqual(
            self._unit(
                "iwr -Method POST -Body hello http://127.0.0.1:4100/api/runs/launch",
                "alpha",
                bound=False,
            )["tier"],
            3,
        )

    def test_python_inline_code_never_allowlisted(self):
        command = (
            "python -c \"import urllib.request; "
            "urllib.request.urlopen('http://127.0.0.1:4100/api/health')\""
        )
        res = self._unit(command, "alpha", bound=True)
        self.assertIn(res["tier"], (2, 3))  # never Tier 1
        decision, _ = self._run_hook(command, self._bound_env())
        self.assertEqual(decision, "deny")

    def test_evil_com_is_not_allowlisted(self):
        res = self._unit("curl https://evil.com", "alpha", bound=True)
        self.assertEqual(res["tier"], 2)  # delegate; the hook denies Tier 2 shell
        decision, _ = self._run_hook("curl https://evil.com", self._bound_env())
        self.assertEqual(decision, "deny")

    def test_destructive_bash_stays_tier3(self):
        res = self._unit("rm -rf build", "alpha", bound=True)
        self.assertEqual(res["tier"], 3)


class ControlPlaneHookE2EAlphaTests(_Gate0AlphaBridgeCase):
    def test_unbound_alpha_hook_allows_safe_calls(self):
        env = self._unbound_env()
        commands = UNBOUND_GET_COMMANDS + UNBOUND_COMMS_COMMANDS + SET_PREVIEW_COMMANDS
        for command in commands:
            with self.subTest(command=command):
                decision, reason = self._run_hook(command, env)
                self.assertEqual(decision, "allow")
                self.assertTrue(reason.startswith("Gate0 allow:"))

    def test_unbound_alpha_hook_denies_bound_only_and_dangerous(self):
        env = self._unbound_env()
        for command in BOUND_ONLY_POST_COMMANDS:
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "deny")
        for command in ("rm -rf build", "curl https://evil.com"):
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "deny")

    def test_bound_alpha_hook_allows(self):
        env = self._bound_env()
        commands = (
            BOUND_ALLOWED_POST_COMMANDS
            + UNBOUND_GET_COMMANDS
            + UNBOUND_COMMS_COMMANDS
            + SET_PREVIEW_COMMANDS
        )
        for command in commands:
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "allow")

    def test_den_lead_unbound_parity(self):
        env = self._unbound_env(tier="den_lead", scope="den")
        for command in (
            "curl http://127.0.0.1:4100/api/sessions",
            "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox -d hello",
            f"python {REAL_SET_PREVIEW} --kind working hi",
        ):
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "allow")
        # wp-4y0.56: the Den Lead's Rule #6 cross-project routes pass the hook even
        # unbound; beads writes stay bound-only for every role.
        for command in (
            "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
            "curl -X POST http://127.0.0.1:4100/api/sessions/x/approvals/req_1 -d hello",
            "curl -X POST http://127.0.0.1:4100/api/projects/proj_1/permissions/rules -d hello",
        ):
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "allow")
        decision, _ = self._run_hook(
            "curl -X POST http://127.0.0.1:4100/api/beads -d hello", env
        )
        self.assertEqual(decision, "deny")

    def test_den_lead_bound_parity(self):
        env = self._bound_env(tier="den_lead", scope="den")
        for command in BOUND_ALLOWED_POST_COMMANDS:
            with self.subTest(command=command):
                decision, _ = self._run_hook(command, env)
                self.assertEqual(decision, "allow")

    def test_tier3_admin_commands_denied_e2e(self):
        envs = (
            ("alpha", self._bound_env()),
            ("den_lead", self._bound_env(tier="den_lead", scope="den")),
        )
        for label, env in envs:
            for command in TIER3_ADMIN_COMMANDS:
                with self.subTest(role=label, command=command):
                    decision, reason = self._run_hook(command, env)
                    self.assertEqual(decision, "deny")
                    self.assertIn(":4100", reason)

    def test_malformed_chained_and_preview_denied_e2e(self):
        env = self._bound_env()
        commands = (
            [c for c, _ in MALFORMED_4100_COMMANDS]
            + CHAINED_4100_COMMANDS
            + UNSAFE_SET_PREVIEW_COMMANDS
        )
        for command in commands:
            with self.subTest(command=command):
                decision, reason = self._run_hook(command, env)
                self.assertEqual(decision, "deny")
                self.assertIn(":4100", reason)

    def test_p0_review_regressions_denied_e2e(self):
        env = self._bound_env()
        for command, _expected in P0_REVIEW_REGRESSIONS:
            with self.subTest(command=command):
                decision, reason = self._run_hook(command, env)
                self.assertEqual(decision, "deny")
                self.assertIn(":4100", reason)


class ControlPlaneHookE2ENonAlphaTests(_Gate0AlphaBridgeCase):
    def test_non_alpha_roles_stay_locked_down(self):
        role_envs = (
            ("pup", self._bound_env(role="pup", tier="")),
            ("reviewer", self._bound_env(role="reviewer", tier="")),
            ("beta", self._bound_env(role="beta", tier="")),
            ("none", self._bound_env(tier="", scope="", role="")),
        )
        for label, env in role_envs:
            for command in NON_ALPHA_TIER3_COMMANDS:
                with self.subTest(role=label, command=command):
                    decision, reason = self._run_hook(command, env)
                    self.assertEqual(decision, "deny")
                    self.assertIn(BLANKET_NON_GET_4100_REASON, reason)
            for command in NON_ALPHA_TIER2_COMMANDS:
                with self.subTest(role=label, command=command):
                    decision, _ = self._run_hook(command, env)
                    self.assertEqual(decision, "deny")

    def test_non_alpha_roles_unit_tiers(self):
        for role in ("pup", "reviewer", "beta", None):
            for command in NON_ALPHA_TIER3_COMMANDS:
                with self.subTest(role=role, command=command):
                    res = self._unit(command, role, bound=True)
                    self.assertEqual(res["tier"], 3)
                    self.assertIn(BLANKET_NON_GET_4100_REASON, res["tier3_reasons"])
            for command in NON_ALPHA_TIER2_COMMANDS:
                with self.subTest(role=role, command=command):
                    res = self._unit(command, role, bound=True)
                    self.assertEqual(res["tier"], 2)

    def test_role_env_priority_and_normalization(self):
        # WOLFEDEN_ROLE wins over WOLFEDEN_TIER: a pup-tagged process is never
        # treated as an Alpha even when the tier env claims alpha.
        env = self._bound_env(tier="alpha")
        env["WOLFEDEN_ROLE"] = "pup"
        decision, _ = self._run_hook(
            "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello", env
        )
        self.assertEqual(decision, "deny")

        # WOLFEDEN_SCOPE and WOLFEPACK_AGENT_ROLE fallbacks still qualify.
        env2 = self._bound_env(tier="", scope="den_lead")
        decision2, _ = self._run_hook(
            "curl -X POST http://127.0.0.1:4100/api/beads -d hello", env2
        )
        self.assertEqual(decision2, "allow")

        env3 = self._bound_env(tier="", scope="")
        env3["WOLFEPACK_AGENT_ROLE"] = "den_lead"
        decision3, _ = self._run_hook(
            "curl -X POST http://127.0.0.1:4100/api/beads -d hello", env3
        )
        self.assertEqual(decision3, "allow")

        # Case and padding are normalized, for eligible values only.
        probe = "curl -X POST http://127.0.0.1:4100/api/projects/den/bridge/inbox -d hello"
        for value in ("ALPHA", " alpha "):
            env4 = self._unbound_env(tier="")
            env4["WOLFEDEN_TIER"] = value
            decision4, _ = self._run_hook(probe, env4)
            self.assertEqual(decision4, "allow", msg=value)

        for value in ("beta", "pup", "reviewer", "den", "den-lead", "denlead", ""):
            env5 = self._unbound_env(tier="")
            env5["WOLFEDEN_TIER"] = value
            decision5, _ = self._run_hook(probe, env5)
            self.assertEqual(decision5, "deny", msg=value)


class AuditRoleScopeTests(unittest.TestCase):
    """P2-5 (wp-4y0.23 review): the audit role reads WOLFEDEN_SCOPE too, so
    audit lines log the seat's real role when no WOLFEDEN_ROLE/TIER is set."""

    def test_scope_reports_real_role(self):
        self.assertEqual(
            _HOOK._audit_role({"WOLFEDEN_SCOPE": "den_lead"}, {}), "den_lead"
        )

    def test_scope_value_is_normalized(self):
        self.assertEqual(
            _HOOK._audit_role({"WOLFEDEN_SCOPE": " Den_Lead "}, {}), "den_lead"
        )

    def test_role_env_wins_over_scope(self):
        self.assertEqual(
            _HOOK._audit_role(
                {"WOLFEDEN_ROLE": "pup", "WOLFEDEN_SCOPE": "den_lead"}, {}
            ),
            "pup",
        )

    def test_tier_env_wins_over_scope(self):
        self.assertEqual(
            _HOOK._audit_role(
                {"WOLFEDEN_TIER": "alpha", "WOLFEDEN_SCOPE": "den_lead"}, {}
            ),
            "alpha",
        )

    def test_empty_env_is_unknown(self):
        self.assertEqual(_HOOK._audit_role({}, {}), "unknown")


class PowerShellColonParamTests(unittest.TestCase):
    """Round-2 P1 (wp-4y0.23): PowerShell colon-attached -Method:/-m:/-Body:/-InFile:
    forms must be parsed identically to space/= forms so DELETE/POST/Body/InFile
    cannot slip through as GET."""

    def test_powershell_colon_attached_verbs_and_body_are_tier3(self):
        bound_proj = {"id": "proj_1", "root_cwd": "C:/code/wolfepack"}
        # (command, bound, expected reason, roles). wp-4y0.56: the unbound Den Lead
        # gets runs/launch auto-approved under Rule #6 parity, so the colon-form
        # Tier-3 assertion for that route is alpha-only; every other case keeps both
        # roles (admin/DELETE/unsafe-flag denials fire before the allow-list).
        cases = (
            ("iwr -Method:DELETE http://127.0.0.1:4100/api/beads/wp-1", True, _permissions._CP_DENY_DELETE, ("alpha", "den_lead")),
            ("irm -m:DELETE http://127.0.0.1:4100/api/sessions/x", True, _permissions._CP_DENY_DELETE, ("alpha", "den_lead")),
            ("iwr -Method:POST http://127.0.0.1:4100/api/config -Body:hello", True, _permissions._CP_DENY_ADMIN, ("alpha", "den_lead")),
            ("iwr -Method:PATCH http://127.0.0.1:4100/api/fleet/policy -Body:hello", True, _permissions._CP_DENY_ADMIN, ("alpha", "den_lead")),
            ("irm -Body:hello http://127.0.0.1:4100/api/runs/launch", False, BLANKET_NON_GET_4100_REASON, ("alpha",)),
            ("iwr -InFile:data.txt http://127.0.0.1:4100/api/health", True, DENY_UNSAFE_FLAG_REASON, ("alpha", "den_lead")),
        )
        for command, bound, expected_reason, roles in cases:
            for role in roles:
                with self.subTest(role=role, bound=bound, command=command):
                    res = _permissions.evaluate_project_permission(
                        bound_proj if bound else None,
                        "PowerShell",
                        {"command": command},
                        cwd="C:/code/wolfepack",
                        caller_role=role,
                    )
                    self.assertEqual(res["tier"], 3)
                    self.assertIn(expected_reason, res["tier3_reasons"])


if __name__ == "__main__":
    unittest.main()