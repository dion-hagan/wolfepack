"""Unit tests for the wp-9be Gate0-safe helpers in :mod:`tests._isolation`.

Proves, under *simulated* Gate0 conditions (a dead ``sys.executable`` and a
redirected ``LOCALAPPDATA``), that:

* ``resolve_working_python()`` returns a spawnable interpreter, skips the
  Microsoft Store ``WindowsApps`` alias stubs, and prefers the newest
  ``Python3xx`` install dir;
* ``install_fake_bd_python_shim()`` swaps the dead interpreter for fake-bd
  ``.py`` spawns only (real ``bd`` resolution passes through untouched), is
  idempotent, and is a no-op on a healthy interpreter;
* ``launch_chromium_hermetic()`` passes kwargs through to the standard
  launch, falls back to an installed Chromium under a redirected
  ``LOCALAPPDATA``, honours ``PLAYWRIGHT_BROWSERS_PATH``, finds system Edge,
  re-raises when the caller pinned ``executable_path``, and raises
  ``unittest.SkipTest`` when nothing is installed.

Everything runs against temp dirs and in-memory patches: no live home state,
no real browser launch, no network.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

from tests import _isolation

import beads_store  # noqa: E402  (sandbox is already active via the tests bootstrap)


class _FakeChromium:
    """Stand-in for ``playwright.chromium`` (a BrowserType).

    ``fail_plain`` makes launches without an ``executable_path`` fail (the
    Gate0 "Executable doesn't exist" case); ``fail_all`` fails everything.
    Every call's kwargs are recorded in order.
    """

    def __init__(self, fail_plain: bool = False, fail_all: bool = False):
        self.calls: list[dict] = []
        self.fail_plain = fail_plain
        self.fail_all = fail_all

    def launch(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_all:
            raise RuntimeError("BrowserType.launch: Executable doesn't exist (simulated)")
        if self.fail_plain and "executable_path" not in kwargs:
            raise RuntimeError("BrowserType.launch: Executable doesn't exist (simulated)")
        return types.SimpleNamespace(launched_with=dict(kwargs))


def _fake_pw(chromium) -> types.SimpleNamespace:
    return types.SimpleNamespace(chromium=chromium)


def _touch(path: pathlib.Path) -> pathlib.Path:
    """Create ``path`` (parents included) as an empty file; return it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


class TestResolveWorkingPython(unittest.TestCase):
    def test_healthy_executable_is_returned_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            healthy = _touch(pathlib.Path(tmp) / "python.exe")
            with mock.patch.object(sys, "executable", str(healthy)):
                self.assertEqual(_isolation.resolve_working_python(), str(healthy))

    def test_dead_executable_falls_back_to_path_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            dead = tmp_path / "dead" / "python.exe"  # never created: does not exist
            found = _touch(tmp_path / "fallback" / "python.exe")
            with mock.patch.object(sys, "executable", str(dead)), mock.patch.object(
                _isolation.shutil,
                "which",
                side_effect=lambda name: str(found) if name == "python" else None,
            ):
                self.assertEqual(_isolation.resolve_working_python(), str(found))

    def test_real_python_wins_over_store_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            alias = _touch(tmp_path / "Microsoft" / "WindowsApps" / "python.exe")
            real = _touch(tmp_path / "real" / "python3.exe")
            by_name = {"python": str(alias), "python3": str(real)}
            with mock.patch.object(sys, "executable", str(tmp_path / "dead.exe")), mock.patch.object(
                _isolation.shutil, "which", side_effect=lambda name: by_name.get(name)
            ):
                # The alias exists but must not win: real installs are preferred.
                self.assertEqual(_isolation.resolve_working_python(), str(real))
            self.assertTrue(alias.is_file())

    def test_store_alias_is_the_last_resort(self):
        # The Gate0 dev-box case: the only Python on PATH is a (working) Store
        # WindowsApps alias -- it must still beat the dead sys.executable.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            alias = _touch(tmp_path / "Microsoft" / "WindowsApps" / "python.exe")
            with mock.patch.object(sys, "executable", str(tmp_path / "dead.exe")), mock.patch.object(
                _isolation.shutil,
                "which",
                side_effect=lambda name: str(alias) if name == "python" else None,
            ), mock.patch.object(_isolation, "REAL_OS_HOME", tmp_path / "real-home"), mock.patch.object(
                _isolation, "_WINDOWS_PYTHON_FALLBACK_GLOBS", ()
            ):
                self.assertEqual(_isolation.resolve_working_python(), str(alias))

    def test_windows_profile_glob_fallback_picks_newest_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            fake_home = tmp_path / "real-home"
            newest = _touch(
                fake_home / "AppData" / "Local" / "Programs" / "Python" / "Python312" / "python.exe"
            )
            _touch(
                fake_home / "AppData" / "Local" / "Programs" / "Python" / "Python39" / "python.exe"
            )
            with mock.patch.object(sys, "executable", str(tmp_path / "dead.exe")), mock.patch.object(
                _isolation, "REAL_OS_HOME", fake_home
            ), mock.patch.object(_isolation.shutil, "which", return_value=None), mock.patch.object(
                _isolation, "_WINDOWS_PYTHON_FALLBACK_GLOBS", ()
            ):
                # Lexicographic order would pick Python39; version order picks Python312.
                self.assertEqual(_isolation.resolve_working_python(), str(newest))

    def test_last_resort_is_sys_executable_when_nothing_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            dead = str(tmp_path / "dead.exe")
            with mock.patch.object(sys, "executable", dead), mock.patch.object(
                _isolation, "REAL_OS_HOME", tmp_path / "real-home"
            ), mock.patch.object(_isolation.shutil, "which", return_value=None), mock.patch.object(
                _isolation, "_WINDOWS_PYTHON_FALLBACK_GLOBS", ()
            ):
                self.assertEqual(_isolation.resolve_working_python(), dead)


class TestFakeBdPythonShim(unittest.TestCase):
    SHIM_ATTR = _isolation._FAKE_BD_SHIM_ATTR

    def setUp(self):
        # Snapshot the module state so each test starts from, and restores,
        # whatever the process had: a bare function on healthy machines, the
        # import-time shim wrapper under Gate0.
        self._orig_resolve = beads_store.resolve_bd_command
        self._had_attr = getattr(beads_store, self.SHIM_ATTR, False)
        self.addCleanup(self._restore_module)

    def _restore_module(self):
        beads_store.resolve_bd_command = self._orig_resolve
        setattr(beads_store, self.SHIM_ATTR, self._had_attr)

    def _prime_sentinel(self):
        """Install a stand-in mimicking resolve_bd_command's argv shapes.

        Returns the sentinel. Also clears the shim marker so ``install()``
        always re-wraps from this known state.
        """

        def _sentinel(bd_bin=None):
            if isinstance(bd_bin, (list, tuple)):
                return (list(bd_bin), bd_bin[0] if bd_bin else None)
            if bd_bin and str(bd_bin).endswith(".py"):
                return ([sys.executable, str(bd_bin)], str(bd_bin))
            return (["C:/fake/bd.exe"], "bd")

        beads_store.resolve_bd_command = _sentinel
        setattr(beads_store, self.SHIM_ATTR, False)
        return _sentinel

    def test_noop_when_executable_is_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            healthy = str(_touch(pathlib.Path(tmp) / "python.exe"))
            sentinel = self._prime_sentinel()
            with mock.patch.object(sys, "executable", healthy):
                self.assertFalse(_isolation.install_fake_bd_python_shim())
            self.assertIs(beads_store.resolve_bd_command, sentinel)

    def test_dead_executable_is_swapped_for_py_targets_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            dead = str(tmp_path / "dead" / "python.exe")
            script = str(_touch(tmp_path / "fake_bd.py"))
            working = str(_touch(tmp_path / "working" / "python.exe"))
            self._prime_sentinel()
            with mock.patch.object(sys, "executable", dead), mock.patch.object(
                _isolation.shutil,
                "which",
                side_effect=lambda name: working if name == "python" else None,
            ):
                self.assertTrue(_isolation.install_fake_bd_python_shim())

                # .py target: the dead interpreter is swapped for a working one.
                argv, display = beads_store.resolve_bd_command(script)
                self.assertEqual(argv, [working, script])
                self.assertEqual(display, script)

                # Explicit sequence spec with the dead interpreter at argv[0].
                argv, display = beads_store.resolve_bd_command([dead, script, "list"])
                self.assertEqual(argv, [working, script, "list"])
                self.assertEqual(display, dead)

                # Real bd binary resolution: untouched.
                argv, display = beads_store.resolve_bd_command()
                self.assertEqual(argv, ["C:/fake/bd.exe"])
                self.assertEqual(display, "bd")

    def test_second_install_is_a_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            dead = str(tmp_path / "dead.exe")
            working = str(_touch(tmp_path / "working.exe"))
            self._prime_sentinel()
            with mock.patch.object(sys, "executable", dead), mock.patch.object(
                _isolation.shutil, "which", return_value=working
            ):
                self.assertTrue(_isolation.install_fake_bd_python_shim())
                wrapped = beads_store.resolve_bd_command
                self.assertFalse(_isolation.install_fake_bd_python_shim())
                self.assertIs(beads_store.resolve_bd_command, wrapped)

    def test_real_resolver_py_target_uses_working_python(self):
        # Exercises the real beads_store.resolve_bd_command (not the sentinel):
        # its .py branch must emit the dead sys.executable at argv[0], which
        # the freshly installed shim then swaps. Skipped on machines where the
        # import-time shim already wraps the function (Gate0), because that
        # wrapper captured the process's real dead path, not this test's.
        if self._had_attr:
            self.skipTest("import-time shim already wraps resolve_bd_command here")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            script = str(_touch(tmp_path / "fake_bd.py"))
            working = str(_touch(tmp_path / "working.exe"))
            with mock.patch.object(sys, "executable", str(tmp_path / "dead.exe")), mock.patch.object(
                _isolation.shutil, "which", return_value=working
            ):
                self.assertTrue(_isolation.install_fake_bd_python_shim())
                argv, display = beads_store.resolve_bd_command(script)
            self.assertEqual(argv, [working, script])
            self.assertEqual(display, script)


class TestLaunchChromiumHermetic(unittest.TestCase):
    def test_standard_launch_passes_kwargs_through(self):
        chromium = _FakeChromium()
        browser = _isolation.launch_chromium_hermetic(_fake_pw(chromium), headless=True)
        self.assertEqual(chromium.calls, [{"headless": True}])
        self.assertEqual(browser.launched_with, {"headless": True})

    def test_redirecteds_localappdata_falls_back_to_real_profile_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            # Gate0 simulation: LOCALAPPDATA points at an empty redirected dir
            # while the real OS profile holds the installed browser.
            redirected = tmp_path / "redirected-local"
            redirected.mkdir()
            fake_home = tmp_path / "real-home"
            exe = _touch(
                fake_home / "AppData" / "Local" / "ms-playwright" / "chromium-1148" / "chrome-win" / "chrome.exe"
            )
            chromium = _FakeChromium(fail_plain=True)
            with mock.patch.object(_isolation, "REAL_OS_HOME", fake_home), mock.patch.dict(
                os.environ,
                {
                    "LOCALAPPDATA": str(redirected),
                    "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "absent"),
                },
            ):
                _isolation.launch_chromium_hermetic(_fake_pw(chromium), headless=True)
            self.assertEqual(chromium.calls[0], {"headless": True})
            self.assertEqual(
                chromium.calls[1], {"headless": True, "executable_path": str(exe)}
            )

    def test_playwright_browsers_path_env_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            cache = tmp_path / "custom" / "ms-playwright"
            if os.name == "nt":
                rel = "chromium_headless_shell-999/chrome-headless-shell-win64/chrome-headless-shell.exe"
            else:
                rel = "chromium_headless_shell-999/chrome-linux/headless_shell"
            exe = _touch(cache / rel)
            chromium = _FakeChromium(fail_plain=True)
            with mock.patch.dict(
                os.environ,
                {
                    "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "custom"),
                    "LOCALAPPDATA": str(tmp_path / "redirected"),
                },
            ), mock.patch.object(_isolation, "REAL_OS_HOME", tmp_path / "real-home"), mock.patch.object(
                _isolation, "_WINDOWS_EDGE_CANDIDATES", ()
            ):
                _isolation.launch_chromium_hermetic(_fake_pw(chromium), headless=True)
            self.assertEqual(chromium.calls[-1].get("executable_path"), str(exe))

    @unittest.skipUnless(os.name == "nt", "system Edge fallback is Windows-only")
    def test_system_edge_is_the_last_resort(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            edge = _touch(tmp_path / "msedge.exe")
            chromium = _FakeChromium(fail_plain=True)
            with mock.patch.dict(
                os.environ,
                {
                    "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "absent"),
                    "LOCALAPPDATA": str(tmp_path / "redirected"),
                },
            ), mock.patch.object(_isolation, "REAL_OS_HOME", tmp_path / "real-home"), mock.patch.object(
                _isolation, "_WINDOWS_EDGE_CANDIDATES", (str(edge),)
            ):
                _isolation.launch_chromium_hermetic(_fake_pw(chromium), headless=True)
            self.assertEqual(chromium.calls[-1].get("executable_path"), str(edge))

    def test_pinned_executable_path_error_is_raised_not_retried(self):
        chromium = _FakeChromium(fail_all=True)
        with self.assertRaises(RuntimeError):
            _isolation.launch_chromium_hermetic(
                _fake_pw(chromium), headless=True, executable_path="C:/pinned/chrome.exe"
            )
        self.assertEqual(len(chromium.calls), 1)

    def test_skip_when_no_browser_is_installed_anywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            chromium = _FakeChromium(fail_all=True)
            with mock.patch.dict(
                os.environ,
                {
                    "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "absent"),
                    "LOCALAPPDATA": str(tmp_path / "redirected"),
                },
            ), mock.patch.object(_isolation, "REAL_OS_HOME", tmp_path / "real-home"), mock.patch.object(
                _isolation, "_WINDOWS_EDGE_CANDIDATES", ()
            ):
                with self.assertRaises(unittest.SkipTest):
                    _isolation.launch_chromium_hermetic(_fake_pw(chromium), headless=True)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()