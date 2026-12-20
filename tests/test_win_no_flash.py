"""Regression tests for the Windows no-flash console work (Fix 2).

Every console child process WolfeDen (Python) and howl (Go) starts must not
flash a transient console window on Windows. Three layers keep it that way:

  1. A static AST audit of every ``packages/wolfeden/*.py`` file: each
     ``subprocess.run`` / ``Popen`` / ``call`` / ``check_*`` call site must be
     Windows-reachable-safe -- it passes ``creationflags`` directly, or through
     a kwargs dict that the enclosing function fills with a
     CREATE_NO_WINDOW / _detached_flags value. Strictly POSIX-only branches
     (the ``else`` of an ``os.name == "nt"`` test, or statements after an
     nt-guarded If that always returns) are exempt.
  2. Runtime unit tests: with ``os.name`` patched and ``subprocess`` mocked,
     each fixed call site passes CREATE_NO_WINDOW on Windows and never a
     creationflags on POSIX.
  3. Go source guards: howl's Windows command paths call
     ``procutil.HideWindow``, and ``detachCmd`` never sets DETACHED_PROCESS
     alongside CREATE_NO_WINDOW (Windows rejects the pair).

Hermeticity: state paths are redirected by ``tests/_isolation.py``; no test
here spawns a real process -- ``subprocess`` is always mocked on the paths
under test.
"""
from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
GO_INTERNAL = ROOT / "packages" / "howl" / "internal"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bg_tasks as _bg_tasks  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import checkpoints as _checkpoints  # noqa: E402
import memory_store as _memory_store  # noqa: E402
import pr_monitor as _pr_monitor  # noqa: E402
import pulse as _pulse  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402
import skill_curator as _skill_curator  # noqa: E402

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


# ---------------------------------------------------------------------------
# 1. Static AST audit
# ---------------------------------------------------------------------------

_SUBPROCESS_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_FLAG_MARKERS = ("CREATE_NO_WINDOW", "_detached_flags")


def _nt_test_kind(test):
    """Classify an ``If.test``: 'win' (body runs on Windows only), 'notwin'
    (body runs off Windows only), or None when unclassifiable."""
    if isinstance(test, ast.BoolOp):
        if not isinstance(test.op, ast.And):
            return None
        kinds = {k for k in (_nt_test_kind(v) for v in test.values) if k}
        return kinds.pop() if len(kinds) == 1 else None
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    op = test.ops[0]
    if not isinstance(op, (ast.Eq, ast.NotEq)):
        return None
    left, right = test.left, test.comparators[0]
    if not (isinstance(left, ast.Attribute) and isinstance(left.value, ast.Name)
            and isinstance(right, ast.Constant) and isinstance(right.value, str)):
        return None
    eq = isinstance(op, ast.Eq)
    if left.value.id == "os" and left.attr == "name" and right.value.lower() == "nt":
        return "win" if eq else "notwin"
    if left.value.id == "sys" and left.attr == "platform" and right.value.lower() == "win32":
        return "win" if eq else "notwin"
    return None


def _always_exits(stmts):
    """True when a block's last statement unconditionally exits, so control
    never falls through to statements after the enclosing If."""
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
        return True
    if isinstance(last, ast.If) and last.orelse:
        return _always_exits(last.body) and _always_exits(last.orelse)
    return False


def _is_subprocess_call(node):
    f = node.func
    return (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
            and f.value.id == "subprocess" and f.attr in _SUBPROCESS_FUNCS)


def _value_has_marker(value):
    try:
        text = ast.unparse(value)
    except Exception:
        text = ""
    return any(marker in text for marker in _FLAG_MARKERS)


def _is_cf_subscript(target, names):
    return (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
            and target.value.id in names and isinstance(target.slice, ast.Constant)
            and target.slice.value == "creationflags")


def _dict_has_cf_marker(d):
    return any(isinstance(k, ast.Constant) and k.value == "creationflags" and _value_has_marker(v)
               for k, v in zip(d.keys, d.values))


class _SubprocessAudit:
    """Walks one module's AST; records subprocess calls that could flash a
    Windows console window because they never pass creationflags."""

    def __init__(self, name):
        self.name = name
        self.problems = []

    def scan_stmts(self, stmts, posix_only, func):
        dead = posix_only
        for stmt in stmts:
            if not dead and isinstance(stmt, ast.If):
                kind = _nt_test_kind(stmt.test)
                if kind == "win":
                    self.visit(stmt.test, False, func)
                    self.scan_stmts(stmt.body, False, func)
                    self.scan_stmts(stmt.orelse, True, func)
                    if not stmt.orelse and _always_exits(stmt.body):
                        # The nt branch always exits: anything after it in this
                        # statement list only runs on POSIX.
                        dead = True
                    continue
                if kind == "notwin":
                    self.visit(stmt.test, True, func)
                    self.scan_stmts(stmt.body, True, func)
                    self.scan_stmts(stmt.orelse, False, func)
                    continue
            self.visit(stmt, dead, func)

    def visit(self, node, posix_only, func):
        if isinstance(node, ast.If):
            kind = _nt_test_kind(node.test)
            self.visit(node.test, posix_only, func)
            if kind == "win":
                self.scan_stmts(node.body, posix_only, func)
                self.scan_stmts(node.orelse, True, func)
            elif kind == "notwin":
                self.scan_stmts(node.body, True, func)
                self.scan_stmts(node.orelse, posix_only, func)
            else:
                self.scan_stmts(node.body, posix_only, func)
                self.scan_stmts(node.orelse, posix_only, func)
            return
        if isinstance(node, ast.Call):
            if _is_subprocess_call(node):
                self.check_call(node, func, posix_only)
            for child in ast.iter_child_nodes(node):
                self.visit(child, posix_only, func)
            return
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            head = node.test if isinstance(node, ast.While) else node.iter
            self.visit(head, posix_only, func)
            self.scan_stmts(node.body, posix_only, func)
            self.scan_stmts(node.orelse, posix_only, func)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self.visit(item.context_expr, posix_only, func)
            self.scan_stmts(node.body, posix_only, func)
            return
        if isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            self.scan_stmts(node.body, posix_only, func)
            for handler in node.handlers:
                if handler.type is not None:
                    self.visit(handler.type, posix_only, func)
                self.scan_stmts(handler.body, posix_only, func)
            self.scan_stmts(node.orelse, posix_only, func)
            self.scan_stmts(node.finalbody, posix_only, func)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                self.visit(dec, posix_only, func)
            self.visit(node.args, posix_only, func)
            self.scan_stmts(node.body, posix_only, node)
            return
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                self.visit(dec, posix_only, func)
            self.scan_stmts(node.body, posix_only, func)
            return
        if isinstance(node, ast.Lambda):
            self.visit(node.body, posix_only, func)
            return
        for child in ast.iter_child_nodes(node):
            self.visit(child, posix_only, func)

    def check_call(self, call, func, posix_only):
        if posix_only:
            return
        if any(kw.arg == "creationflags" for kw in call.keywords):
            return
        names = [kw.value.id for kw in call.keywords
                 if kw.arg is None and isinstance(kw.value, ast.Name)]
        if names and func is not None and self._func_sets_flag(func, names):
            return
        fname = getattr(func, "name", "<module>")
        self.problems.append(
            "%s:%d %s(): subprocess call without creationflags" % (self.name, call.lineno, fname)
        )

    @staticmethod
    def _func_sets_flag(func, names):
        """True when func fills one of the ``names`` dicts' creationflags entry
        with a CREATE_NO_WINDOW-flavoured value (subscript or dict-literal)."""
        for node in ast.walk(func):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if _is_cf_subscript(tgt, names) and _value_has_marker(node.value):
                        return True
                if isinstance(node.value, ast.Dict):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id in names and _dict_has_cf_marker(node.value):
                            return True
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                if _is_cf_subscript(node.target, names) and _value_has_marker(node.value):
                    return True
                if (isinstance(node.target, ast.Name) and node.target.id in names
                        and isinstance(node.value, ast.Dict) and _dict_has_cf_marker(node.value)):
                    return True
        return False


class TestSubprocessCreationFlagsAudit(unittest.TestCase):
    def test_reachable_subprocess_calls_pass_creationflags(self):
        problems = []
        files = sorted(WOLFEDEN_DIR.glob("*.py"))
        self.assertTrue(files, "no python files found under packages/wolfeden")
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            audit = _SubprocessAudit(path.name)
            audit.scan_stmts(tree.body, False, None)
            problems.extend(audit.problems)
        self.assertEqual(
            problems, [],
            "subprocess calls that can flash a Windows console:\n  " + "\n  ".join(problems),
        )

    def test_no_detached_process_in_restart_and_spawn(self):
        # CREATE_NO_WINDOW must never be combined with DETACHED_PROCESS:
        # Windows rejects the pair and the detached flag is what flashes.
        targets = (
            (WOLFEDEN_DIR / "server.py", "_execute_server_restart"),
            (WOLFEDEN_DIR / "bg_tasks.py", "_spawn_process"),
        )
        for path, fname in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            fn = None
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fname:
                    fn = node
                    break
            self.assertIsNotNone(fn, "%s() not found in %s" % (fname, path.name))
            for node in ast.walk(fn):
                bad = ((isinstance(node, ast.Attribute) and node.attr == "DETACHED_PROCESS")
                       or (isinstance(node, ast.Name) and node.id == "DETACHED_PROCESS"))
                self.assertFalse(
                    bad,
                    "%s() in %s must not use DETACHED_PROCESS (line %s)"
                    % (fname, path.name, getattr(node, "lineno", "?")),
                )


# ---------------------------------------------------------------------------
# 2. Runtime unit tests
# ---------------------------------------------------------------------------

def _completed():
    return subprocess.CompletedProcess([], 0, "", "")


class TestCheckpointsNoFlash(unittest.TestCase):
    def test_run_git_windows_passes_create_no_window(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = _completed()
            _checkpoints._run_git(["status"], ROOT)
        self.assertTrue(run.called)
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_run_git_posix_gets_no_creationflags(self):
        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = _completed()
            _checkpoints._run_git(["status"], ROOT)
        self.assertNotIn("creationflags", run.call_args.kwargs)


class TestPrMonitorNoFlash(unittest.TestCase):
    def test_gh_runner_windows(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            rc, _out, _err = _pr_monitor._default_gh_runner(["pr", "list"])
        self.assertEqual(rc, 0)
        self.assertEqual(list(run.call_args.args[0])[:1], ["gh"])
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_gh_runner_posix(self):
        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            _pr_monitor._default_gh_runner(["pr", "list"])
        self.assertNotIn("creationflags", run.call_args.kwargs)


class TestSchedulerNoFlash(unittest.TestCase):
    def test_shell_cmd_windows(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            res = _scheduler._run_shell_cmd("echo hi", "")
        self.assertTrue(res["ok"])
        args, kwargs = run.call_args
        self.assertEqual(args[0], "echo hi")
        self.assertTrue(kwargs.get("shell"))
        self.assertEqual(kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_shell_cmd_posix(self):
        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            _scheduler._run_shell_cmd("echo hi", "")
        self.assertNotIn("creationflags", run.call_args.kwargs)


class TestSkillCuratorNoFlash(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="noflash-skills-")
        self.addCleanup(self._tmp.cleanup)
        self.repo = pathlib.Path(self._tmp.name)
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "sync-skills.py").write_text("# stub\n", encoding="utf-8")

    def test_sync_skills_windows(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            res = _skill_curator._run_sync_skills(self.repo)
        self.assertTrue(res["ok"])
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_sync_skills_posix(self):
        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            _skill_curator._run_sync_skills(self.repo)
        self.assertNotIn("creationflags", run.call_args.kwargs)


class TestBeadsStoreNoFlash(unittest.TestCase):
    def test_runner_windows(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            rc, _out, _err = _beads_store._default_runner(["bd", "--version"], None, 5.0)
        self.assertEqual(rc, 0)
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_runner_posix(self):
        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            _beads_store._default_runner(["bd", "--version"], None, 5.0)
        self.assertNotIn("creationflags", run.call_args.kwargs)


class TestBgTasksNoFlash(unittest.TestCase):
    def _fake_proc(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.pid = 4321
        proc.wait.return_value = 0
        return proc

    def test_terminate_taskkill_windows(self):
        proc = self._fake_proc()
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            _bg_tasks._terminate_process_tree(proc)
        self.assertTrue(run.called)
        args, kwargs = run.call_args
        self.assertEqual(list(args[0])[:1], ["taskkill"])
        self.assertEqual(kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_terminate_posix_spawns_nothing(self):
        proc = self._fake_proc()
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "getpgid", create=True, return_value=4321), \
                mock.patch.object(os, "killpg", create=True), \
                mock.patch.object(subprocess, "run") as run:
            _bg_tasks._terminate_process_tree(proc)
        self.assertFalse(run.called)

    def test_spawn_windows_flags_for_both_keep_values(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "Popen") as popen:
            popen.return_value = mock.Mock()
            for keep in (False, True):
                _bg_tasks._spawn_process([sys.executable, "-c", "pass"], False, str(ROOT), keep)
        self.assertEqual(popen.call_count, 2)
        for call in popen.call_args_list:
            flags = call.kwargs.get("creationflags")
            self.assertIsNotNone(flags, "creationflags missing on Windows")
            self.assertTrue(flags & CREATE_NO_WINDOW, "CREATE_NO_WINDOW missing: %#x" % flags)
            self.assertTrue(flags & CREATE_NEW_PROCESS_GROUP)
            self.assertFalse(flags & DETACHED_PROCESS,
                             "DETACHED_PROCESS must not be combined: %#x" % flags)

    def test_spawn_posix(self):
        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "Popen") as popen:
            popen.return_value = mock.Mock()
            _bg_tasks._spawn_process([sys.executable, "-c", "pass"], False, str(ROOT), True)
        kw = popen.call_args.kwargs
        self.assertNotIn("creationflags", kw)
        self.assertTrue(kw.get("start_new_session"))


class TestServerNoFlash(unittest.TestCase):
    def test_kill_pid_tree_windows(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            _server._kill_pid_tree(4321)
        args, kwargs = run.call_args
        self.assertEqual(list(args[0])[:1], ["taskkill"])
        self.assertEqual(kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_kill_pid_tree_posix(self):
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "getpgid", create=True, return_value=4321), \
                mock.patch.object(os, "killpg", create=True), \
                mock.patch.object(subprocess, "run") as run:
            _server._kill_pid_tree(4321)
        self.assertFalse(run.called)

    def _update_script(self):
        tmp = tempfile.TemporaryDirectory(prefix="noflash-update-")
        self.addCleanup(tmp.cleanup)
        script = pathlib.Path(tmp.name) / "update.py"
        script.write_text("# stub\n", encoding="utf-8")
        return script

    def test_run_repo_update_windows(self):
        script = self._update_script()
        with mock.patch.object(_server, "UPDATE_SCRIPT", script), \
                mock.patch.object(_server, "_UPDATE_STATUS", dict(_server._UPDATE_STATUS)), \
                mock.patch.object(os, "name", "nt"), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="{}", stderr="")
            _server._run_repo_update()
        self.assertTrue(run.called)
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_run_repo_update_posix(self):
        script = self._update_script()
        with mock.patch.object(_server, "UPDATE_SCRIPT", script), \
                mock.patch.object(_server, "_UPDATE_STATUS", dict(_server._UPDATE_STATUS)), \
                mock.patch.object(os, "name", "posix"), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="{}", stderr="")
            _server._run_repo_update()
        self.assertNotIn("creationflags", run.call_args.kwargs)

    def _handoff_meta(self, cwd):
        return {"id": "t1", "display_title": "Thread", "label": "", "cwd": cwd,
                "model": "m", "stats": {}}

    def test_draft_handoff_brief_windows(self):
        with tempfile.TemporaryDirectory(prefix="noflash-handoff-") as td:
            with mock.patch.object(_server, "_session_items",
                                   return_value=(self._handoff_meta(td), [], 0)), \
                    mock.patch.object(_server, "_git_branch_for", return_value=("ok", "main")), \
                    mock.patch.object(os, "name", "nt"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=" M a.py\n", stderr="")
                res = _server._draft_handoff_brief("claude", "t1")
            self.assertIn("M a.py", res["draft_text"])
            self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_draft_handoff_brief_posix(self):
        with tempfile.TemporaryDirectory(prefix="noflash-handoff-") as td:
            with mock.patch.object(_server, "_session_items",
                                   return_value=(self._handoff_meta(td), [], 0)), \
                    mock.patch.object(_server, "_git_branch_for", return_value=("ok", "main")), \
                    mock.patch.object(os, "name", "posix"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=" M a.py\n", stderr="")
                _server._draft_handoff_brief("claude", "t1")
            self.assertNotIn("creationflags", run.call_args.kwargs)


class TestMemoryStoreAndPulseNoFlash(unittest.TestCase):
    def test_memory_store_resolve_canonical_repo_root_windows(self):
        with tempfile.TemporaryDirectory(prefix="noflash-mem-") as td:
            repo = pathlib.Path(td) / "repo"
            (repo / ".git").mkdir(parents=True)
            real_path_cls = type(repo)
            with mock.patch.object(pathlib, "Path", real_path_cls), \
                    mock.patch.object(os, "name", "nt"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=str(repo / ".git") + "\n", stderr="")
                resolved = _memory_store.resolve_canonical_repo_root(repo)
            self.assertEqual(resolved, repo.resolve())
            self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_memory_store_resolve_canonical_repo_root_posix(self):
        with tempfile.TemporaryDirectory(prefix="noflash-mem-") as td:
            repo = pathlib.Path(td) / "repo"
            (repo / ".git").mkdir(parents=True)
            real_path_cls = type(repo)
            with mock.patch.object(pathlib, "Path", real_path_cls), \
                    mock.patch.object(os, "name", "posix"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=str(repo / ".git") + "\n", stderr="")
                _memory_store.resolve_canonical_repo_root(repo)
            self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_pulse_detect_git_head_windows_and_posix(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")
            sha = _pulse.detect_git_head(ROOT)
        self.assertEqual(sha, "deadbeef")
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")
            _pulse.detect_git_head(ROOT)
        self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_pulse_count_git_drift_windows_and_posix(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="3\n", stderr="")
            drift = _pulse.count_git_drift(ROOT, "deadbeef")
        self.assertEqual(drift, 3)
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="3\n", stderr="")
            _pulse.count_git_drift(ROOT, "deadbeef")
        self.assertNotIn("creationflags", run.call_args.kwargs)


# ---------------------------------------------------------------------------
# 3. Go source guards
# ---------------------------------------------------------------------------

class TestGoNoFlashGuards(unittest.TestCase):
    def test_procutil_package_present(self):
        win_path = GO_INTERNAL / "procutil" / "hide_windows.go"
        other_path = GO_INTERNAL / "procutil" / "hide_other.go"
        self.assertTrue(win_path.is_file(), "hide_windows.go missing")
        self.assertTrue(other_path.is_file(), "hide_other.go missing")
        win = win_path.read_text(encoding="utf-8")
        self.assertIn("//go:build windows", win)
        self.assertIn("CreateNoWindow = 0x08000000", win)
        self.assertIn("func HideWindow(cmd *exec.Cmd)", win)
        other = other_path.read_text(encoding="utf-8")
        self.assertIn("//go:build !windows", other)

    def test_den_detach_cmd_has_no_detached_process(self):
        text = (GO_INTERNAL / "den" / "proc_windows.go").read_text(encoding="utf-8")
        self.assertNotIn("detachedProcess", text)
        self.assertIn("createNewProcessGroup | createNoWindow", text)

    def test_console_paths_hide_window(self):
        for rel in ("runner/runner.go", "doctor/doctor.go", "hardware/hardware.go",
                    "updater/updater.go", "cli/harness.go", "den/proc_windows.go"):
            path = GO_INTERNAL / rel
            self.assertTrue(path.is_file(), rel)
            self.assertIn("procutil.HideWindow(", path.read_text(encoding="utf-8"),
                          "%s must hide its console windows" % rel)


if __name__ == "__main__":
    unittest.main()