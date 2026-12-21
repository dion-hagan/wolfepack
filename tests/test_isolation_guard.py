"""Regression guard: the test suite must never touch live home state.

Runs after :mod:`tests.__init__` has already installed the sandbox; the guard has
to be exercised from *inside* the sandbox, because its whole point is to notice a
path that escaped it.
"""

from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

try:
    from tests import _isolation
except ImportError:  # pragma: no cover - only when run as a bare script
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from tests import _isolation

install_test_sandbox = _isolation.install_test_sandbox
get_sandbox_root = _isolation.get_sandbox_root
is_under_live_home_state = _isolation.is_under_live_home_state
SANDBOXED_ATTRS = _isolation.SANDBOXED_ATTRS

# Live paths whose metadata must be byte-for-byte identical after a test writes.
_LIVE_SNAPSHOT_TARGETS = (
    _isolation.REAL_WOLFE_DIR / "runtime-tokens.json",
    _isolation.REAL_WOLFE_DIR / "projects",
    _isolation.REAL_CLAUDE_DIR / "wolfeden-projects.json",
    _isolation.REAL_WOLFE_DIR / "bridge-log.jsonl",
)

# A test module that imports a wolfeden backend module must activate the sandbox
# itself, so `python tests/test_x.py` is as hermetic as `python -m unittest`.
_WOLFEDEN_BACKEND_IMPORT = re.compile(
    r"^\s*(?:import|from)\s+"
    r"(?:server|projects|bridge|council|permissions|memory_store|skill_curator|"
    r"checkpoints|recall|scheduler|recommender|providers|antigravity_store|agy_reaper)\b",
    re.MULTILINE,
)


def _snapshot(path: pathlib.Path):
    """(exists, mtime_ns, size) plus a directory listing when ``path`` is a dir."""
    if not path.exists():
        return (False, None, None, None)
    stat = path.stat()
    listing = None
    if path.is_dir():
        listing = sorted(p.name for p in path.iterdir())
    return (True, stat.st_mtime_ns, stat.st_size, listing)


class TestSandboxIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.root = install_test_sandbox()

    def test_install_is_idempotent(self) -> None:
        first = install_test_sandbox()
        second = install_test_sandbox()
        self.assertIsInstance(first, pathlib.Path)
        self.assertEqual(first, second)
        self.assertEqual(first, get_sandbox_root())
        self.assertFalse(is_under_live_home_state(first))

    def test_all_module_state_paths_redirected_out_of_live_home(self) -> None:
        import importlib

        root = get_sandbox_root()
        self.assertIsNotNone(root)

        checked = 0
        missing = []
        for mod_name, attr_name, _rel in SANDBOXED_ATTRS:
            mod = importlib.import_module(mod_name)
            if not hasattr(mod, attr_name):
                missing.append(f"{mod_name}.{attr_name}")
                continue
            value = getattr(mod, attr_name)
            label = f"{mod_name}.{attr_name}"
            self.assertFalse(
                is_under_live_home_state(value),
                f"{label} still points at live home state: {value}",
            )
            resolved = pathlib.Path(value).resolve()
            self.assertTrue(
                resolved == root or root in resolved.parents,
                f"{label} escaped the sandbox: {resolved}",
            )
            checked += 1

        # The redirect map is a contract: a renamed/removed constant must fail here
        # rather than be silently skipped, or a path would quietly escape the sandbox.
        self.assertEqual(
            missing,
            [],
            f"sandboxed module attributes no longer exist: {missing}",
        )
        self.assertEqual(checked, len(SANDBOXED_ATTRS))

        # Runtime resolvers, not just the constants they read.
        import bridge
        import memory_store
        import permissions
        import projects
        import server
        import skill_curator

        resolved_paths = {
            "server._runtime_tokens_path": server._runtime_tokens_path(),
            "projects._resolve_path": projects._resolve_path(None),
            "projects._resolve_projects_dir": projects._resolve_projects_dir(),
            "bridge._resolve_bridge_log_path": bridge._resolve_bridge_log_path(),
            "permissions.project_permissions_path": permissions.project_permissions_path(
                "proj_probe"
            ),
            "memory_store.default_memory_dir": memory_store.default_memory_dir(),
            "skill_curator.default_proposals_dir": skill_curator.default_proposals_dir(),
        }

        for label, value in resolved_paths.items():
            self.assertFalse(
                is_under_live_home_state(value),
                f"{label}() resolves into live home state: {value}",
            )
            resolved = pathlib.Path(value).resolve()
            self.assertTrue(
                resolved == root or root in resolved.parents,
                f"{label}() escaped the sandbox: {resolved}",
            )

    def test_default_writes_never_touch_live_home(self) -> None:
        import bridge
        import projects
        import server

        root = get_sandbox_root()
        correct_cache = server._runtime_tokens_path()
        server._reset_runtime_tokens_cache()

        before = {str(p): _snapshot(p) for p in _LIVE_SNAPSHOT_TARGETS}

        # 1. token issuance
        server._issue_thread_token("harness:isolation-probe")

        # 2. project creation + deletion, run from a throwaway cwd
        with tempfile.TemporaryDirectory() as tmp:
            tmp_repo = pathlib.Path(tmp) / "repo"
            tmp_repo.mkdir()
            project, _state = projects.create_project(
                {"name": "Isolation Probe", "cwd": str(tmp_repo)}
            )
            try:
                self.assertFalse(
                    is_under_live_home_state(projects._resolve_path(None)),
                    "project registry moved under live home state",
                )
            finally:
                # Never leave a project behind in the sandbox either.
                projects.delete_project(project["id"])

        # 3. bridge log append
        bridge._append_log_unlocked(
            {"kind": "isolation_probe"},
            log_path=bridge._resolve_bridge_log_path(),
        )

        # Everything we wrote must live inside the sandbox.
        written = (
            server._runtime_tokens_path(),
            projects._resolve_path(None),
            projects._resolve_projects_dir(),
            bridge._resolve_bridge_log_path(),
        )
        for path in written:
            self.assertFalse(
                is_under_live_home_state(path),
                f"write target is live home state: {path}",
            )
            resolved = pathlib.Path(path).resolve()
            self.assertTrue(
                resolved == root or root in resolved.parents,
                f"write target escaped the sandbox: {resolved}",
            )

        server._reset_runtime_tokens_cache()
        self.assertEqual(
            correct_cache,
            server._runtime_tokens_path(),
            "token cache held a stale path after reset",
        )

        after = {str(p): _snapshot(p) for p in _LIVE_SNAPSHOT_TARGETS}
        self.assertEqual(before, after, "live home state changed during the test")

    def test_module_patch_precedence_preserved(self) -> None:
        import projects
        import server

        tmp_a = tempfile.TemporaryDirectory()
        tmp_b = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_a.cleanup)
        self.addCleanup(tmp_b.cleanup)

        patched_projects = pathlib.Path(tmp_a.name) / "p.json"
        patched_tokens = pathlib.Path(tmp_b.name) / "rt.json"

        with mock.patch.object(projects, "PROJECTS_PATH", patched_projects):
            with mock.patch.object(server, "RUNTIME_TOKENS_PATH", patched_tokens):
                self.assertEqual(projects._resolve_path(None), patched_projects)
                self.assertEqual(
                    projects._resolve_projects_dir(),
                    patched_projects.parent / "projects",
                )
                server._reset_runtime_tokens_cache()
                self.assertEqual(server._runtime_tokens_path(), patched_tokens)
                server._reset_runtime_tokens_cache()


    def test_every_wolfeden_test_file_activates_sandbox_for_standalone_runs(self) -> None:
        """Each test file that imports backend modules must bootstrap the sandbox.

        Otherwise `python tests/test_x.py` (no `tests/__init__.py` behind it) would
        import the backend against the live `~/.wolfepack` / `~/.claude` directories.
        """
        tests_dir = _isolation.REPO_ROOT / "tests"
        candidates = sorted(tests_dir.glob("test_*.py"))
        self.assertTrue(candidates, "no test files found to check")

        offending = []
        checked = 0
        for path in candidates:
            source = path.read_text(encoding="utf-8")
            if not _WOLFEDEN_BACKEND_IMPORT.search(source):
                continue
            checked += 1
            if "install_test_sandbox" not in source:
                offending.append(path.name)

        self.assertGreater(checked, 0, "no test file imports a wolfeden backend module")
        self.assertEqual(
            offending,
            [],
            "these test files import a wolfeden backend module but never call "
            f"install_test_sandbox() (standalone runs would touch live home state): {offending}",
        )


if __name__ == "__main__":  # pragma: no cover
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    unittest.main(verbosity=2)
