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
import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
SCRIPTS_DIR = ROOT / "scripts"
HOOKS_DIR = ROOT / "hooks"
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
import providers as _providers  # noqa: E402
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
_FORBIDDEN_OS_FUNCS = frozenset({"system", "popen"})
_FLAG_MARKERS = ("CREATE_NO_WINDOW", "_detached_flags", "win_no_flash_subprocess_kwargs")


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


def _is_forbidden_os_shell_call(node):
    f = node.func
    return (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
            and f.value.id == "os" and f.attr in _FORBIDDEN_OS_FUNCS)


def _value_has_marker(value):
    """AST-level verification that ``value`` references CREATE_NO_WINDOW,
    _detached_flags, or win_no_flash_subprocess_kwargs as an actual symbol/call
    (never fooled by an arbitrary string literal or unrelated substring)."""
    for node in ast.walk(value):
        if isinstance(node, ast.Name) and node.id in (
            "CREATE_NO_WINDOW",
            "_CREATE_NO_WINDOW",
            "_detached_flags",
            "win_no_flash_subprocess_kwargs",
        ):
            return True
        if isinstance(node, ast.Attribute) and node.attr in (
            "CREATE_NO_WINDOW",
            "_CREATE_NO_WINDOW",
            "_detached_flags",
            "win_no_flash_subprocess_kwargs",
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "CREATE_NO_WINDOW"
        ):
            return True
    return False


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
            elif not posix_only and _is_forbidden_os_shell_call(node):
                fname = getattr(func, "name", "<module>")
                self.problems.append(
                    "%s:%d %s(): os.%s() can flash a Windows console; use subprocess with CREATE_NO_WINDOW"
                    % (self.name, node.lineno, fname, node.func.attr)
                )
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
        with a CREATE_NO_WINDOW-flavoured value (subscript, dict-literal, or
        ``<dict>.update(win_no_flash_subprocess_kwargs(...))``)."""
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
            elif isinstance(node, ast.Call):
                f = node.func
                if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                        and f.value.id in names and f.attr == "update"
                        and node.args and _value_has_marker(node.args[0])):
                    return True
        return False


class TestSubprocessCreationFlagsAudit(unittest.TestCase):
    def _audit_dir(self, base_dir, label):
        problems = []
        files = sorted(base_dir.rglob("*.py"))
        self.assertTrue(files, "no python files found under %s" % label)
        for path in files:
            if "__pycache__" in path.parts:
                continue
            rel = str(path.relative_to(ROOT)).replace("\\", "/")
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            audit = _SubprocessAudit(rel)
            audit.scan_stmts(tree.body, False, None)
            problems.extend(audit.problems)
        return problems

    def test_reachable_subprocess_calls_pass_creationflags(self):
        problems = []
        problems.extend(self._audit_dir(WOLFEDEN_DIR, "packages/wolfeden"))
        problems.extend(self._audit_dir(SCRIPTS_DIR, "scripts"))
        problems.extend(self._audit_dir(HOOKS_DIR, "hooks"))
        self.assertEqual(
            problems, [],
            "subprocess calls that can flash a Windows console:\n  " + "\n  ".join(problems),
        )

    def test_no_detached_process_globally_across_python_trees(self):
        # Global DETACHED_PROCESS guard across packages/wolfeden/, scripts/, hooks/:
        # DETACHED_PROCESS must never be passed to subprocess creationflags (Windows
        # rejects DETACHED_PROCESS | CREATE_NO_WINDOW, and detached parents cause
        # grandchild console/PowerShell popups). Only the constant definition and
        # the explicit strip/fallback sites below are allowlisted.
        allowed = {
            "packages/wolfeden/providers.py:win_no_flash_subprocess_kwargs",  # explicitly strips ~_DETACHED_PROCESS
            "packages/wolfeden/server.py:_detached_flags",  # legacy pre-3.7 fallback; runtime test below asserts CREATE_NO_WINDOW on 3.13
            "packages/wolfeden/bg_tasks.py:<module>",  # module-level constant only
            "packages/wolfeden/providers.py:<module>",  # module-level constant only
            "packages/wolfeden/server.py:<module>",  # module-level constant only
        }
        violations = []
        for base in (WOLFEDEN_DIR, SCRIPTS_DIR, HOOKS_DIR):
            for path in sorted(base.rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                rel = str(path.relative_to(ROOT)).replace("\\", "/")
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for scope_name, scope_nodes in self._iter_scopes(tree):
                    key = f"{rel}:{scope_name}"
                    if key in allowed:
                        continue
                    for node in scope_nodes:
                        if (isinstance(node, ast.Name) and node.id in ("DETACHED_PROCESS", "_DETACHED_PROCESS")) or (
                            isinstance(node, ast.Attribute) and node.attr in ("DETACHED_PROCESS", "_DETACHED_PROCESS")
                        ):
                            violations.append(f"{rel}:{getattr(node, 'lineno', '?')} {scope_name}()")
        self.assertEqual(
            violations,
            [],
            "Forbidden DETACHED_PROCESS references found:\n  " + "\n  ".join(violations),
        )

    @staticmethod
    def _iter_scopes(tree):
        module_nodes = []
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield stmt.name, list(ast.walk(stmt))
            elif isinstance(stmt, ast.ClassDef):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        yield f"{stmt.name}.{item.name}", list(ast.walk(item))
                    else:
                        module_nodes.extend(ast.walk(item))
            else:
                module_nodes.extend(ast.walk(stmt))
        yield "<module>", module_nodes

    def test_server_detached_flags_never_uses_detached_process_on_windows(self):
        with mock.patch.object(os, "name", "nt"):
            flags = _server._detached_flags()
        self.assertTrue(flags & CREATE_NO_WINDOW, "server._detached_flags() missing CREATE_NO_WINDOW")
        self.assertTrue(flags & CREATE_NEW_PROCESS_GROUP)
        self.assertFalse(flags & DETACHED_PROCESS, "server._detached_flags() must not set DETACHED_PROCESS")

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


class TestScriptsAndProvidersNoFlash(unittest.TestCase):
    def _load_script_module(self, rel_path, mod_name):
        spec = importlib.util.spec_from_file_location(mod_name, ROOT / rel_path)
        self.assertIsNotNone(spec, rel_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        self.addCleanup(sys.modules.pop, mod_name, None)
        spec.loader.exec_module(mod)
        return mod

    def test_providers_win_no_flash_helper_windows_and_posix(self):
        with mock.patch.object(os, "name", "nt"):
            kw = _providers.win_no_flash_subprocess_kwargs(
                extra_flags=CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
            )
        flags = kw.get("creationflags", 0)
        self.assertTrue(flags & CREATE_NO_WINDOW)
        self.assertTrue(flags & CREATE_NEW_PROCESS_GROUP)
        self.assertFalse(flags & DETACHED_PROCESS)
        if hasattr(subprocess, "STARTUPINFO") and hasattr(subprocess, "STARTF_USESHOWWINDOW"):
            si = kw.get("startupinfo")
            self.assertIsNotNone(si)
            self.assertTrue(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
            self.assertEqual(si.wShowWindow, getattr(subprocess, "SW_HIDE", 0))

        with mock.patch.object(os, "name", "posix"):
            self.assertEqual(_providers.win_no_flash_subprocess_kwargs(), {})

    def test_scripts_update_git_windows_and_posix(self):
        mod = self._load_script_module("scripts/update.py", "_test_update_noflash")
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            rc, out, _ = mod._git(["status"])
        self.assertEqual((rc, out), (0, "ok"))
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            mod._git(["status"])
        self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_scripts_sync_skills_windows_and_posix(self):
        mod = self._load_script_module("scripts/sync-skills.py", "_test_sync_skills_noflash")
        with tempfile.TemporaryDirectory(prefix="noflash-sync-") as td:
            repo = pathlib.Path(td) / "repo"
            repo.mkdir()
            (repo / ".git").write_text("gitdir: ../real/.git/worktrees/repo\n", encoding="utf-8")
            real_path_cls = type(repo)
            with mock.patch.object(mod, "Path", real_path_cls), \
                    mock.patch.object(os, "name", "nt"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=str(repo / ".git") + "\n", stderr="")
                mod.resolve_canonical_repo_root(repo)
            self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

            with mock.patch.object(mod, "Path", real_path_cls), \
                    mock.patch.object(os, "name", "posix"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=str(repo / ".git") + "\n", stderr="")
                mod.resolve_canonical_repo_root(repo)
            self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_scripts_codeexec_run_windows_and_posix(self):
        mod = self._load_script_module("scripts/codeexec/__init__.py", "_test_codeexec_noflash")
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            mod.run(["git", "status"])
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            mod.run(["git", "status"])
        self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_scripts_retro_audit_windows_and_posix(self):
        mod = self._load_script_module("scripts/retro-audit.py", "_test_retro_audit_noflash")
        with tempfile.TemporaryDirectory(prefix="noflash-retro-") as td:
            repo = pathlib.Path(td) / "wt"
            repo.mkdir()
            (repo / ".git").write_text("gitdir: ../real/.git/worktrees/wt\n", encoding="utf-8")
            real_path_cls = type(repo)
            with mock.patch.object(mod.pathlib, "Path", real_path_cls), \
                    mock.patch.object(os, "name", "nt"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=str(repo / ".git") + "\n", stderr="")
                mod._resolve_default_runs_dir(repo)
            self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

            with mock.patch.object(mod.pathlib, "Path", real_path_cls), \
                    mock.patch.object(os, "name", "posix"), \
                    mock.patch.object(subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout=str(repo / ".git") + "\n", stderr="")
                mod._resolve_default_runs_dir(repo)
            self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_scripts_publish_wiki_windows_and_posix(self):
        mod = self._load_script_module("scripts/publish-wiki.py", "_test_publish_wiki_noflash")
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="https://github.com/org/repo.git\n", stderr="")
            url = mod.derive_wiki_url(ROOT)
            mod.run_git(ROOT, "status")
        self.assertEqual(url, "https://github.com/org/repo.wiki.git")
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="https://github.com/org/repo.git\n", stderr="")
            mod.derive_wiki_url(ROOT)
            mod.run_git(ROOT, "status")
        for call in run.call_args_list:
            self.assertNotIn("creationflags", call.kwargs)

    def test_scripts_release_windows_and_posix(self):
        mod = self._load_script_module("scripts/release.py", "_test_release_noflash")
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")
            self.assertEqual(mod.get_head_sha(ROOT), "deadbeef")
            mod._git(["status"])
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")
            mod.get_head_sha(ROOT)
            mod._git(["status"])
        for call in run.call_args_list:
            self.assertNotIn("creationflags", call.kwargs)

    def test_scripts_benchmark_windows_and_posix(self):
        mod = self._load_script_module("scripts/benchmark.py", "_test_benchmark_noflash")
        with mock.patch.object(os, "name", "nt"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")
            mod.git_metadata(ROOT)
        self.assertTrue(run.called)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs.get("creationflags"), CREATE_NO_WINDOW)

        with mock.patch.object(os, "name", "posix"), mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")
            mod.git_metadata(ROOT)
        for call in run.call_args_list:
            self.assertNotIn("creationflags", call.kwargs)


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
        self.assertIn("DetachedProcess = 0x00000008", win)
        self.assertIn("&^= DetachedProcess", win)
        self.assertIn("func HideWindow(cmd *exec.Cmd)", win)
        other = other_path.read_text(encoding="utf-8")
        self.assertIn("//go:build !windows", other)

    def test_den_detach_cmd_has_no_detached_process(self):
        text = (GO_INTERNAL / "den" / "proc_windows.go").read_text(encoding="utf-8")
        self.assertNotIn("detachedProcess", text)
        self.assertIn("procutil.HideWindow(cmd)", text)

    def test_all_go_internal_exec_files_hide_window(self):
        exec_re = re.compile(r"\bexec\.Command(?:Context)?\s*\(")
        go_files = sorted(
            p for p in GO_INTERNAL.rglob("*.go")
            if not p.name.endswith("_test.go")
            and not p.name.endswith("_unix.go")
            and not p.name.endswith("_other.go")
        )
        self.assertTrue(go_files, "no Go source files found under packages/howl/internal")
        missing = []
        checked = 0
        for path in go_files:
            text = path.read_text(encoding="utf-8")
            if not exec_re.search(text):
                continue
            checked += 1
            rel = str(path.relative_to(GO_INTERNAL)).replace("\\", "/")
            if "procutil.HideWindow(" not in text and "detachCmd(" not in text:
                missing.append(rel)
        self.assertGreaterEqual(checked, 9, "expected at least 9 Go files using exec.Command")
        self.assertEqual(
            missing,
            [],
            "Go files calling exec.Command without procutil.HideWindow/detachCmd: %s" % missing,
        )


if __name__ == "__main__":
    unittest.main()