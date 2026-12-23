"""Hermetic tests for the wp-8zf.1 bounded Pup verification allow-list.

Retro #2 P0 (#1 Ship First, brg_53564cb3d1): 68 Gate 0 / Pup permission
denials in 48h dropped the post-`source-index` Pup cohort to 36.9% Done.
These tests prove for role="pup" through BOTH ``evaluate_project_permission()``
and the Gate 0 hook (``hooks/pretooluse-gate0.py``) that the three bounded
verification commands reach Tier 1 auto-approve:

* ``python [-B] scripts/source-index.py <in-fence args>``
* ``python [-B] .wolfepack-tmp/<...>.py`` scratch scripts
* ``node --check <in-fence files>``

and that every escape hatch still fails closed: protected secrets (Tier 3),
``..`` traversal outside the project fence, structural ``.wolfepack-tmp``
escapes, inline ``python -c`` / ``node -e``, arbitrary scripts outside the
bounded families, unlisted interpreter flags, compound chains, and presets
that are not enabled for the project.
"""

from __future__ import annotations

import importlib.util
import json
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

install_test_sandbox()

import permissions as _permissions  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("pretooluse_gate0_pup_allowlist", str(HOOK_PATH))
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


def _write_project(projects_dir: pathlib.Path, project_id: str, root_cwd: pathlib.Path, presets):
    proj_dir = projects_dir / project_id
    proj_dir.mkdir(parents=True, exist_ok=True)
    proj = {
        "id": project_id,
        "root_cwd": str(root_cwd),
        "isolation_mode": "write_fenced",
        "extra_dirs": [],
        # wp-h9q.7: the allow/deny tier expectations below are the legacy
        # preset gating, so this fixture opts explicitly into strict_allowlist.
        "permission_delegation": {"presets": list(presets), "gate0_mode": "strict_allowlist"},
    }
    (proj_dir / "project.json").write_text(json.dumps(proj, indent=2) + "\n", encoding="utf-8")
    return proj_dir / "project.json"


class PupAllowlistTests(unittest.TestCase):
    """role="pup" through the evaluator and the Gate 0 hook, in a temp sandbox."""

    PRESETS = ("git-readonly", "python-dev", "web-deno-node")

    ALLOW_CASES = [
        # (command, preset expected to match at Tier 1)
        ("python scripts/source-index.py packages/wolfeden/server.py", "python-dev"),
        ("python -B scripts/source-index.py packages/wolfeden/index.html", "python-dev"),
        ("python .wolfepack-tmp/verify.py", "python-dev"),
        ("python -B .wolfepack-tmp/sub/check.py", "python-dev"),
        ("node --check packages/wolfeden/js/team-den-phase2.js", "web-deno-node"),
    ]

    # (command, expected evaluator tier). Tier 2 (delegate) and Tier 3
    # (human_only) are both denied by the Gate 0 hook; only Tier 1 passes.
    DENY_CASES = [
        ("python scripts/source-index.py ../../etc/passwd", 2),  # fence escape
        ("python scripts/source-index.py .env", 3),  # protected secret
        ("python .wolfepack-tmp/../evil.py", 2),  # structural .. rejection
        ("python .wolfepack-tmp/script.sh", 2),  # not a .py scratch script
        ("python -c \"print(1)\"", 2),  # inline eval
        ("python scripts/other.py", 2),  # arbitrary script family
        ("node -e \"process.exit(0)\"", 2),  # inline eval
        ("node --require ./x.js --check a.js", 2),  # flag before --check
        ("node --check ../../outside.js", 2),  # fence escape
        ("node --check .env", 3),  # protected secret
        ("python scripts/source-index.py a.py && whoami", 2),  # compound chain
    ]

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.proj_root = self.tmp_path / "repo"
        pkg = self.proj_root / "packages" / "wolfeden"
        (pkg / "js").mkdir(parents=True)
        (self.proj_root / "scripts").mkdir()
        (self.proj_root / ".wolfepack-tmp" / "sub").mkdir(parents=True)
        (self.proj_root / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.proj_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.proj_root / "scripts" / "source-index.py").write_text("print('index')\n", encoding="utf-8")
        (self.proj_root / ".wolfepack-tmp" / "verify.py").write_text("print('v')\n", encoding="utf-8")
        (self.proj_root / ".wolfepack-tmp" / "sub" / "check.py").write_text("print('c')\n", encoding="utf-8")
        (pkg / "server.py").write_text("print('server')\n", encoding="utf-8")
        (pkg / "index.html").write_text("<html></html>\n", encoding="utf-8")
        (pkg / "js" / "team-den-phase2.js").write_text("export const x = 1;\n", encoding="utf-8")
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.project_id = "pup-allowlist-proj"
        _write_project(self.projects_dir, self.project_id, self.proj_root, self.PRESETS)
        self.project = {
            "id": self.project_id,
            "root_cwd": str(self.proj_root),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            # wp-h9q.7: legacy preset-gating expectations -> strict opt-in.
            "permission_delegation": {"presets": list(self.PRESETS), "gate0_mode": "strict_allowlist"},
        }
        self.env = {
            "WOLFEDEN_PROJECT_ID": self.project_id,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEDEN_ROLE": "pup",
            # Keep the H8 telemetry row inside the temp fixture, never in the
            # live ~/.wolfepack audit log (the hook reads the env it is given).
            "WOLFEDEN_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
            "WOLFEPACK_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _eval(self, command: str, *, presets=None):
        proj = json.loads(json.dumps(self.project))
        if presets is not None:
            proj["permission_delegation"]["presets"] = list(presets)
        return _permissions.evaluate_project_permission(
            proj,
            "Bash",
            {"command": command},
            cwd=str(self.proj_root),
            projects_dir=str(self.projects_dir),
            caller_role="pup",
        )

    def _hook(self, command: str) -> tuple[str, str]:
        res = _HOOK.evaluate_hook_payload(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.proj_root)},
            env=self.env,
        )
        return _decision(res)

    # --- ALLOW: the bounded verification surface reaches Tier 1 -------------

    def test_allow_commands_reach_tier1_for_pup(self):
        for command, preset in self.ALLOW_CASES:
            with self.subTest(command=command):
                res = self._eval(command)
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res["decision"], "auto_approve", res)
                self.assertEqual(res["matched_preset"], preset, res)

    def test_allow_commands_pass_gate0_hook_for_pup(self):
        for command, _preset in self.ALLOW_CASES:
            with self.subTest(command=command):
                dec, reason = self._hook(command)
                self.assertEqual(dec, "allow", f"{command!r} denied: {reason}")

    # --- DENY: every escape hatch fails closed -------------------------------

    def test_deny_commands_fail_closed_in_evaluator(self):
        for command, want_tier in self.DENY_CASES:
            with self.subTest(command=command):
                res = self._eval(command)
                self.assertEqual(res["tier"], want_tier, res)
                self.assertNotEqual(res["decision"], "auto_approve", res)

    def test_deny_commands_hit_gate0_hook_for_pup(self):
        for command, _tier in self.DENY_CASES:
            with self.subTest(command=command):
                dec, reason = self._hook(command)
                self.assertEqual(dec, "deny", f"{command!r} was allowed: {reason}")

    # --- Boundary extras ------------------------------------------------------

    def test_unlisted_flags_never_ride_the_optional_dash_b(self):
        for command in (
            "python -I scripts/source-index.py packages/wolfeden/server.py",
            "python -e scripts/source-index.py packages/wolfeden/server.py",
            "python -B -B scripts/source-index.py packages/wolfeden/server.py",
            "python scripts/other.py packages/wolfeden/server.py",
            "node --check --eval x.js",
            "node --check a.js -p",
            "node --check",
        ):
            with self.subTest(command=command):
                res = self._eval(command)
                self.assertNotEqual(res["tier"], 1, res)

    def test_traversal_and_absolute_arguments_stay_denied(self):
        outside = self.tmp_path / "outside.py"
        outside.write_text("print('nope')\n", encoding="utf-8")
        for command in (
            f"python scripts/source-index.py {outside}",
            "python scripts/source-index.py ../outside.py",
            f"node --check {outside}",
            "python .wolfepack-tmp/../../evil.py",
            "python .wolfepack-tmp/sub/../../evil.py",
            "python .wolfepack-tmp/",
            "python .wolfepack-tmp/script.sh packages/wolfeden/server.py",
        ):
            with self.subTest(command=command):
                res = self._eval(command)
                self.assertNotEqual(res["tier"], 1, res)

    def test_preset_gating_is_the_enforcement_path(self):
        # python-dev off: the python families fall to Tier 2 (hook deny).
        for command in (
            "python scripts/source-index.py packages/wolfeden/server.py",
            "python .wolfepack-tmp/verify.py",
        ):
            with self.subTest(command=command):
                res = self._eval(command, presets=("web-deno-node",))
                self.assertEqual(res["tier"], 2, res)
        # web-deno-node off: node --check falls to Tier 2 (hook deny).
        res = self._eval("node --check packages/wolfeden/js/team-den-phase2.js", presets=("python-dev",))
        self.assertEqual(res["tier"], 2, res)

    def test_preset_samples_document_the_new_safe_forms(self):
        py_samples = _permissions.PROJECT_PERMISSION_PRESETS["python-dev"]["samples"]
        node_samples = _permissions.PROJECT_PERMISSION_PRESETS["web-deno-node"]["samples"]
        self.assertIn("Bash(python scripts/source-index.py:*)", py_samples)
        self.assertIn("Bash(python .wolfepack-tmp/*.py:*)", py_samples)
        self.assertIn("Bash(node --check:*)", node_samples)

    def test_project_none_fails_closed_for_new_presets(self):
        # SF-4: calling preset helpers directly with project=None must fail closed.
        self.assertFalse(
            _permissions._preset_script_tokens_safe(["packages/wolfeden/server.py"], project=None)
        )
        segs = [_permissions._parse_shell_segment("node --check packages/wolfeden/js/team-den-phase2.js")]
        self.assertFalse(_permissions._preset_match_web_deno_node(segs, project=None))

    def test_source_index_rejects_unlisted_flags_and_secret_flag_values(self):
        # SF-3: unknown flags and secret-bearing --flag=value stay out of Tier 1.
        for command in (
            "python scripts/source-index.py --unknown-flag packages/wolfeden/server.py",
            "python scripts/source-index.py --filter=.env packages/wolfeden/server.py",
        ):
            with self.subTest(command=command):
                res = self._eval(command)
                self.assertNotEqual(res["tier"], 1, res)

    def test_symlink_escape_inside_wolfepack_tmp_stays_denied(self):
        # SF-8: a symlink inside .wolfepack-tmp pointing outside the project fence must be denied.
        outside = self.tmp_path / "outside_escape.py"
        outside.write_text("print('escaped')\n", encoding="utf-8")
        tmp_dir = self.proj_root / ".wolfepack-tmp"
        tmp_dir.mkdir(exist_ok=True)
        link_path = tmp_dir / "escape_link.py"
        try:
            link_path.symlink_to(outside)
        except OSError:
            self.skipTest("OS/user lacks symlink privilege")
        res = self._eval("python .wolfepack-tmp/escape_link.py")
        self.assertNotEqual(res["tier"], 1, res)
        dec, _ = self._hook("python .wolfepack-tmp/escape_link.py")
        self.assertEqual(dec, "deny")


if __name__ == "__main__":
    unittest.main()