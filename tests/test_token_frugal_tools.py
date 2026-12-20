"""Hermetic unit tests for the token-frugal tooling.

Covers:
* ``scripts/source-index.py``       -- structural indexer (API + CLI subprocess)
* ``scripts/codeexec/__init__.py``  -- read / grep / glob / index / run helpers
* ``skills/source-index`` and ``skills/code-execution`` -- skill hygiene plus
  cross-provider validation/sync through ``scripts/sync-skills.py``.

Hermeticity: every fixture lives in a ``tempfile.TemporaryDirectory()``; the
sync test passes throwaway ``claude_home`` / ``gemini_config`` / ``codex_home``
paths, so live ``~/.claude``, ``~/.gemini``, ``~/.codex`` and repo files are
never mutated. Hyphenated scripts are loaded with ``importlib.util`` so
``sys.path`` stays clean.
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
SOURCE_INDEX_SCRIPT = SCRIPTS_DIR / "source-index.py"
CODEEXEC_PKG_DIR = SCRIPTS_DIR / "codeexec"


def _load_module(name: str, path: pathlib.Path, **kwargs):
    """Load a module from an absolute path (hyphenated filenames included)."""
    spec = importlib.util.spec_from_file_location(name, path, **kwargs)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SOURCE_INDEX = _load_module("tf_token_frugal_source_index", SOURCE_INDEX_SCRIPT)
SYNC_SKILLS = _load_module("tf_token_frugal_sync_skills", SCRIPTS_DIR / "sync-skills.py")
CODEEXEC = _load_module(
    "tf_token_frugal_codeexec",
    CODEEXEC_PKG_DIR / "__init__.py",
    submodule_search_locations=[str(CODEEXEC_PKG_DIR)],
)

# A fixture exercising every documented index construct. Line numbers are
# resolved at runtime via TestSourceIndex._lineno, so the literal can move.
SAMPLE_SOURCE = '''\
"""Sample module for indexing tests.

Second paragraph that must not leak into the DOC line.
"""
import os, sys
from pathlib import Path
from .sub import helper
import os

MAX_RETRY = 3
LONG_VALUE = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
VERSION: str = "1.0"
FLAG: bool
A, B = 1, 2


def sync(repo_dir, *, dry_run=False, timeout=30.0) -> bool:
    return True


async def fetch(url, retries=3) -> str:
    return url


class Parent:
    pass


class Solo(BaseOnly):
    pass


class Child(BaseA, BaseB):
    def method(self):
        pass

    async def amethod(self):
        pass

    class Inner:
        def inner_method(self):
            pass
'''

SKIP_SENTINEL = "SKIP_SENTINEL_XYZ"


def _verbose_source(n_funcs: int = 30) -> str:
    """A Python module with verbose function bodies (index must shrink a lot)."""
    parts = [
        '"""Verbose module used to prove the structural index is materially smaller."""',
        "import json",
        "import os",
        "",
    ]
    for i in range(n_funcs):
        parts += [
            f"def handler_{i}(request, context=None):",
            f'    """Handle request {i} with a long descriptive docstring."""',
            "    result = compute_something(request, context, extra=1234567890)",
            "    if result is not None:",
            '        log_message("processed", request.trace_id, result)',
            "        return finalize_result(result, request, context)",
            '    log_message("missing", request.trace_id, None)',
            "    return None",
            "",
        ]
    return "\n".join(parts) + "\n"


class TestSourceIndex(unittest.TestCase):
    """scripts/source-index.py: format contract, determinism, loud failures."""

    def _write(self, directory: pathlib.Path, name: str, data) -> pathlib.Path:
        target = directory / name
        if isinstance(data, str):
            data = data.encode("utf-8")
        target.write_bytes(data)
        return target

    def _run_cli(self, *args: str, as_text: bool = True, timeout: float = 60.0):
        return subprocess.run(
            [sys.executable, str(SOURCE_INDEX_SCRIPT), *args],
            capture_output=True,
            text=as_text,
            encoding="utf-8" if as_text else None,
            errors="replace" if as_text else None,
            timeout=timeout,
        )

    def _index_lines(self, source: str = SAMPLE_SOURCE) -> list[str]:
        return SOURCE_INDEX.extract_python_index(source, display_path="sample.py").splitlines()

    def _lineno(self, needle: str) -> int:
        for idx, line in enumerate(SAMPLE_SOURCE.splitlines(), 1):
            if needle in line:
                return idx
        self.fail(f"fixture line not found: {needle!r}")

    # -- format contract (API) ------------------------------------------------

    def test_module_docstring_first_line_only(self):
        lines = self._index_lines()
        self.assertEqual(lines[0], f"# sample.py ({len(SAMPLE_SOURCE.splitlines())} lines)")
        self.assertIn("DOC: Sample module for indexing tests.", lines)
        self.assertNotIn("Second paragraph", "\n".join(lines))

    def test_imports_sorted_and_deduplicated(self):
        lines = self._index_lines()
        # ``os`` is imported twice (combined statement + standalone) and must be
        # deduplicated; the relative import keeps its leading dot and sorts
        # first because "." < any letter.
        self.assertIn("IMPORTS: .sub, os, pathlib, sys", lines)

    def test_top_level_assignments(self):
        lines = self._index_lines()

        ln = self._lineno("MAX_RETRY")
        self.assertIn(f"{ln}: MAX_RETRY = 3", lines)

        # Long RHS (> 60 chars) is truncated to exactly 60 chars ending "...".
        # (Quote style is whatever ast.unparse picks, so assert shape, not glyphs.)
        prefix = f"{self._lineno('LONG_VALUE')}: LONG_VALUE = "
        rhs_line = next(line for line in lines if line.startswith(prefix))
        rhs = rhs_line[len(prefix):]
        a_run = re.search(r'LONG_VALUE = "(a+)"', SAMPLE_SOURCE).group(1)
        self.assertGreater(len(a_run), 58)  # sanity: the RHS really exceeds the limit
        self.assertEqual(len(rhs), 60)
        self.assertTrue(rhs.endswith("..."))
        self.assertEqual(rhs.count("a"), 56)  # 56 chars of the run survive the cut
        self.assertNotIn(a_run, "\n".join(lines))  # the full RHS never leaks

        # Annotated with value; ast.unparse picks the quote glyphs, so match shape.
        ln = self._lineno("VERSION:")
        self.assertRegex(
            next(line for line in lines if line.startswith(f"{ln}: VERSION:")),
            rf"^{ln}: VERSION: str = ['\"]1\.0['\"]$",
        )

        ln = self._lineno("FLAG:")
        self.assertIn(f"{ln}: FLAG: bool", lines)  # annotated, no value

        # Tuple unpack: one line per name, both sharing the same RHS.
        ln = self._lineno("A, B = 1, 2")
        a_lines = [line for line in lines if line.startswith(f"{ln}: A = ")]
        b_lines = [line for line in lines if line.startswith(f"{ln}: B = ")]
        self.assertEqual(len(a_lines), 1)
        self.assertEqual(len(b_lines), 1)
        a_rhs = a_lines[0][len(f"{ln}: A = "):]
        self.assertEqual(b_lines[0][len(f"{ln}: B = "):], a_rhs)
        self.assertIn("1", a_rhs)
        self.assertIn("2", a_rhs)

    def test_function_signatures_exact(self):
        lines = self._index_lines()
        ln = self._lineno("def sync(")
        self.assertIn(f"{ln}: def sync(repo_dir, *, dry_run=False, timeout=30.0) -> bool", lines)
        ln = self._lineno("async def fetch(")
        self.assertIn(f"{ln}: async def fetch(url, retries=3) -> str", lines)

    def test_class_bases_comma_separated_and_nesting(self):
        out = SOURCE_INDEX.extract_python_index(SAMPLE_SOURCE, display_path="sample.py")
        lines = out.splitlines()

        ln = self._lineno("class Parent")
        self.assertIn(f"{ln}: class Parent", lines)  # no bases
        ln = self._lineno("class Solo(")
        self.assertIn(f"{ln}: class Solo(BaseOnly)", lines)  # single base
        ln = self._lineno("class Child(")
        self.assertIn(f"{ln}: class Child(BaseA, BaseB)", lines)  # multiple bases
        self.assertNotIn("BaseAB", out)  # bases must not be concatenated

        ln = self._lineno("def method(self):")
        self.assertIn(f"  {ln}: def method(self)", lines)  # nested def, 2 spaces
        ln = self._lineno("async def amethod(self):")
        self.assertIn(f"  {ln}: async def amethod(self)", lines)  # nested async def
        ln = self._lineno("class Inner:")
        self.assertIn(f"  {ln}: class Inner", lines)  # inner class, 2 spaces
        ln = self._lineno("def inner_method(self):")
        self.assertIn(f"    {ln}: def inner_method(self)", lines)  # inner method, 4

    def test_deterministic_byte_identical_lf_output(self):
        api_first = SOURCE_INDEX.extract_python_index(SAMPLE_SOURCE, display_path="sample.py")
        api_second = SOURCE_INDEX.extract_python_index(SAMPLE_SOURCE, display_path="sample.py")
        self.assertEqual(api_first, api_second)
        self.assertNotIn("\r", api_first)
        self.assertTrue(api_first.endswith("\n"))

        with tempfile.TemporaryDirectory() as td:
            fixture = self._write(pathlib.Path(td), "sample.py", SAMPLE_SOURCE)
            cli_first = self._run_cli(str(fixture), as_text=False)
            cli_second = self._run_cli(str(fixture), as_text=False)
            self.assertEqual(cli_first.returncode, 0, cli_first.stderr)
            self.assertEqual(cli_second.returncode, 0, cli_second.stderr)
            self.assertEqual(cli_first.stdout, cli_second.stdout)  # byte-identical
            self.assertNotIn(b"\r", cli_first.stdout)
            self.assertTrue(cli_first.stdout.endswith(b"\n"))

    def test_cli_output_matches_api(self):
        with tempfile.TemporaryDirectory() as td:
            fixture = self._write(pathlib.Path(td), "sample.py", SAMPLE_SOURCE)
            proc = self._run_cli(str(fixture))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, SOURCE_INDEX.extract_index(fixture))
            lines = proc.stdout.splitlines()
            self.assertIn("DOC: Sample module for indexing tests.", lines)
            self.assertIn("IMPORTS: .sub, os, pathlib, sys", lines)

    def test_index_is_materially_smaller_than_source(self):
        source = _verbose_source()
        index = SOURCE_INDEX.extract_python_index(source, display_path="verbose.py")
        handler_lines = sum(1 for line in index.splitlines() if ": def handler_" in line)
        self.assertEqual(handler_lines, 30)
        self.assertLessEqual(len(index), 0.30 * len(source))  # >= 70% smaller

    def test_real_repo_server_py_is_fast_and_small(self):
        server_py = REPO_ROOT / "packages" / "wolfeden" / "server.py"
        if not server_py.is_file():
            self.skipTest("packages/wolfeden/server.py not present in this checkout")
        source_bytes = server_py.read_bytes()
        started = time.monotonic()
        proc = self._run_cli(str(server_py), as_text=False, timeout=60.0)
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace")[:400])
        self.assertLess(elapsed, 5.0, f"indexing took {elapsed:.2f}s")
        index_len = len(proc.stdout)
        self.assertLessEqual(
            index_len, 0.10 * len(source_bytes),
            f"index {index_len} bytes vs source {len(source_bytes)} bytes",
        )

    # -- loud failure contract (CLI + API) -------------------------------------

    def _assert_cli_fails_loudly(self, target: pathlib.Path, *extra: str):
        proc = self._run_cli(str(target), *extra)
        self.assertNotEqual(proc.returncode, 0, f"expected failure for {target}")
        self.assertEqual(proc.stdout, "", f"stdout must stay empty for {target}")
        self.assertTrue(proc.stderr.strip(), f"stderr must explain the failure for {target}")
        self.assertNotIn("Traceback", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)
        return proc

    def test_go_file_fails_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            go_file = self._write(pathlib.Path(td), "main.go", "package main\n\nfunc main() {}\n")
            self._assert_cli_fails_loudly(go_file)                    # --lang auto
            self._assert_cli_fails_loudly(go_file, "--lang", "go")    # explicit go
            with self.assertRaises(SOURCE_INDEX.SourceIndexError):
                SOURCE_INDEX.extract_index(go_file)
            with self.assertRaises(SOURCE_INDEX.SourceIndexError):
                SOURCE_INDEX.extract_index(go_file, lang="go")

    def test_unsupported_files_fail_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            targets = (
                self._write(root, "notes.md", "# Notes\n"),
                self._write(root, "data.json", '{"key": "value"}\n'),
                self._write(root, "tool", "echo hello\n"),  # no suffix, no shebang
            )
            for target in targets:
                self._assert_cli_fails_loudly(target)
                with self.assertRaises(SOURCE_INDEX.SourceIndexError):
                    SOURCE_INDEX.extract_index(target)

    def test_extensionless_python_shebang_is_indexed(self):
        with tempfile.TemporaryDirectory() as td:
            script = self._write(
                pathlib.Path(td), "run_tool", "#!/usr/bin/env python3\nVALUE = 1\n"
            )
            proc = self._run_cli(str(script))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("VALUE = 1", proc.stdout)
            self.assertIn("VALUE = 1", SOURCE_INDEX.extract_index(script))

    def test_syntax_error_reports_line_number_without_traceback(self):
        with tempfile.TemporaryDirectory() as td:
            bad = self._write(pathlib.Path(td), "broken.py", '"""doc"""\ndef broken(:\n    pass\n')
            proc = self._assert_cli_fails_loudly(bad)
            self.assertIn("syntax error", proc.stderr)
            self.assertIn(":2:", proc.stderr)  # the offending line number
            with self.assertRaises(SOURCE_INDEX.SourceIndexError) as ctx:
                SOURCE_INDEX.extract_index(bad)
            self.assertIn(":2:", str(ctx.exception))

    def test_missing_directory_and_binary_fail_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            missing = root / "missing.py"
            self._assert_cli_fails_loudly(missing)
            with self.assertRaises(SOURCE_INDEX.SourceIndexError):
                SOURCE_INDEX.extract_index(missing)

            sub = root / "adir"
            sub.mkdir()
            self._assert_cli_fails_loudly(sub)
            with self.assertRaises(SOURCE_INDEX.SourceIndexError):
                SOURCE_INDEX.extract_index(sub)

            binary = self._write(root, "binary.py", b"def ok():\n    pass\n\x80\x81\x82\n")
            proc = self._assert_cli_fails_loudly(binary)
            self.assertIn("not valid UTF-8", proc.stderr)
            with self.assertRaises(SOURCE_INDEX.SourceIndexError):
                SOURCE_INDEX.extract_index(binary)


class TestCodeExec(unittest.TestCase):
    """scripts/codeexec helpers on a hermetic fixture tree."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self._build_fixture()

    def _write(self, path: pathlib.Path, data) -> pathlib.Path:
        if isinstance(data, str):
            data = data.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def _build_fixture(self):
        root = self.root
        self._write(root / "root.py", (
            "# root probe file\n"
            "PROBE_ROOT = 1\n"
            'LIMITME_ONE = "limitme root one filler filler filler"\n'
            'LIMITME_TWO = "limitme root two filler filler filler"\n'
        ))
        pkg = root / "pkg"
        self._write(pkg / "alpha.py", (
            "# alpha probe file\n"
            "PROBE_ALPHA = 2\n"
            'LIMITME_THREE = "limitme alpha three filler filler filler"\n'
            'NEEDLE_ALPHA = "needle in alpha"\n'
        ))
        self._write(pkg / "beta.txt", 'NEEDLE_BETA = "needle in beta txt"\n')
        self._write(pkg / "bin.dat", b"\x00\x01\x02NEEDLE_BINARY\x00tail\n")
        self._write(pkg / "long.txt", "\n".join(
            f"row {i:02d} xxxxxxxxxxxxxxxxxxxxxxxxxx" for i in range(1, 51)
        ) + "\n")
        # Skip-listed directories, each carrying the sentinel that must never
        # leak into grep/glob output.
        self._write(root / ".git" / "HEAD", "ref: refs/heads/main (SKIP_SENTINEL_XYZ)\n")
        self._write(root / "__pycache__" / "alpha.cpython-313.pyc", "SKIP_SENTINEL_XYZ bytecode\n")
        self._write(root / "node_modules" / "dep" / "index.js", "// SKIP_SENTINEL_XYZ\n")
        self._write(root / "runs" / "trace.jsonl", '{"msg": "SKIP_SENTINEL_XYZ"}\n')
        self._write(
            root / "packages" / "packrun" / "runs" / "20261219-000000-test.jsonl",
            '{"msg": "SKIP_SENTINEL_XYZ"}\n',
        )
        # Filler files so the character-cap assertions truncate for real.
        for i in range(30):
            self._write(root / "bulk" / f"file_{i:02d}.txt", "bulk filler\n")

    # -- read() ----------------------------------------------------------------

    def test_read_to_eof_with_line_numbers(self):
        long_txt = self.root / "pkg" / "long.txt"
        out = CODEEXEC.read(long_txt, offset=1, limit=0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 50)
        self.assertEqual(lines[0], "1: row 01 xxxxxxxxxxxxxxxxxxxxxxxxxx")
        self.assertEqual(lines[49], "50: row 50 xxxxxxxxxxxxxxxxxxxxxxxxxx")
        for line in lines:
            self.assertRegex(line, r"^\d+: ")

    def test_read_exact_window(self):
        long_txt = self.root / "pkg" / "long.txt"
        out = CODEEXEC.read(long_txt, offset=3, limit=2)
        self.assertEqual(out.splitlines(), [
            "3: row 03 xxxxxxxxxxxxxxxxxxxxxxxxxx",
            "4: row 04 xxxxxxxxxxxxxxxxxxxxxxxxxx",
        ])

    def test_read_offset_past_eof_is_empty(self):
        long_txt = self.root / "pkg" / "long.txt"
        self.assertEqual(CODEEXEC.read(long_txt, offset=51), "")
        self.assertEqual(CODEEXEC.read(long_txt, offset=999, limit=5), "")

    def test_read_max_chars_truncation(self):
        long_txt = self.root / "pkg" / "long.txt"
        out = CODEEXEC.read(long_txt, max_chars=120)
        self.assertLessEqual(len(out), 120)
        self.assertIn("...[truncated read:", out)

    def test_read_very_small_max_chars(self):
        long_txt = self.root / "pkg" / "long.txt"
        out = CODEEXEC.read(long_txt, max_chars=30)
        self.assertLessEqual(len(out), 30)

    # -- grep() ----------------------------------------------------------------

    def test_grep_deterministic_format(self):
        first = CODEEXEC.grep("PROBE_", self.root)
        second = CODEEXEC.grep("PROBE_", self.root)
        self.assertEqual(first, second)
        lines = first.splitlines()
        # Deterministic walk: sorted directories/files; root files first.
        self.assertEqual(lines, [
            "root.py:2: PROBE_ROOT = 1",
            "pkg/alpha.py:2: PROBE_ALPHA = 2",
        ])
        for line in lines:
            self.assertRegex(line, r"^\S+:\d+: ")

    def test_grep_include_filters_by_glob(self):
        everything = CODEEXEC.grep("needle", self.root)
        self.assertEqual(everything.splitlines(), [
            'pkg/alpha.py:4: NEEDLE_ALPHA = "needle in alpha"',
            'pkg/beta.txt:1: NEEDLE_BETA = "needle in beta txt"',
        ])
        filtered = CODEEXEC.grep("needle", self.root, include="*.py")
        self.assertNotIn(".txt", filtered)
        self.assertIn('pkg/alpha.py:4: NEEDLE_ALPHA = "needle in alpha"', filtered)

    def test_grep_never_leaves_skip_dirs(self):
        self.assertEqual(CODEEXEC.grep(SKIP_SENTINEL, self.root), "")
        skip_starts = (
            self.root / ".git",
            self.root / "__pycache__",
            self.root / "node_modules",
            self.root / "runs",
            self.root / "packages" / "packrun" / "runs",
        )
        for start in skip_starts:
            self.assertEqual(CODEEXEC.grep(SKIP_SENTINEL, start), "", f"leak via {start}")

    def test_grep_skips_binary_files(self):
        # bin.dat holds ASCII match bytes *after* a NUL; the binary sniff must
        # skip the file whether it is reached by a walk or named directly.
        self.assertEqual(CODEEXEC.grep("NEEDLE_BINARY", self.root), "")
        self.assertEqual(CODEEXEC.grep("NEEDLE_BINARY", self.root / "pkg" / "bin.dat"), "")

    def test_grep_limit_appends_notice(self):
        out = CODEEXEC.grep("LIMITME", self.root, limit=2)
        self.assertEqual(out.splitlines(), [
            'root.py:3: LIMITME_ONE = "limitme root one filler filler filler"',
            'root.py:4: LIMITME_TWO = "limitme root two filler filler filler"',
            "...[truncated grep: limit=2 matches reached]",
        ])

    def test_grep_max_chars_cap(self):
        out = CODEEXEC.grep("LIMITME", self.root, max_chars=150)
        self.assertTrue(out)
        self.assertLessEqual(len(out), 150)
        self.assertIn("...[truncated grep:", out)

    # -- glob() ----------------------------------------------------------------

    def test_glob_doublestar_matches_any_depth(self):
        first = CODEEXEC.glob("**/*.py", self.root)
        second = CODEEXEC.glob("**/*.py", self.root)
        self.assertEqual(first, second)
        # Deterministic walk order: root-level file, then sorted subdirs.
        self.assertEqual(first.splitlines(), ["root.py", "pkg/alpha.py"])

    def test_glob_never_returns_skip_dir_paths(self):
        entries = CODEEXEC.glob("*", self.root).splitlines()
        self.assertIn("root.py", entries)
        self.assertIn("pkg/alpha.py", entries)
        self.assertIn("bulk/file_00.txt", entries)
        for entry in entries:
            self.assertNotIn("\\", entry)  # posix separators only
            self.assertFalse(
                entry.startswith((".git/", "__pycache__/", "node_modules/", "runs/")),
                f"skip dir leaked: {entry}",
            )
            self.assertNotIn("packages/packrun/runs/", entry)

    def test_glob_starting_at_skip_dir_is_empty(self):
        self.assertEqual(CODEEXEC.glob("*", self.root / "packages" / "packrun" / "runs"), "")
        self.assertEqual(CODEEXEC.glob("*", self.root / ".git"), "")

    def test_glob_limit_appends_notice(self):
        out = CODEEXEC.glob("*", self.root, limit=1)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "root.py")
        self.assertEqual(lines[1], "...[truncated glob: limit=1 paths reached]")

    def test_glob_max_chars_cap(self):
        out = CODEEXEC.glob("*", self.root, max_chars=100)
        self.assertTrue(out)
        self.assertLessEqual(len(out), 100)
        self.assertIn("...[truncated glob:", out)

    # -- index() ----------------------------------------------------------------

    def test_index_matches_source_index_output(self):
        fixture = self._write(self.root / "idx_sample.py", SAMPLE_SOURCE)
        self.assertEqual(CODEEXEC.index(fixture), SOURCE_INDEX.extract_index(fixture))
        self.assertEqual(CODEEXEC.index(str(fixture)), SOURCE_INDEX.extract_index(str(fixture)))

    def test_index_fails_loudly_on_unsupported_files(self):
        go_file = self._write(self.root / "probe.go", "package main\n")
        with self.assertRaises(CODEEXEC.SourceIndexError):
            CODEEXEC.index(go_file)
        md_file = self._write(self.root / "probe.md", "# Notes\n")
        with self.assertRaises(CODEEXEC.SourceIndexError):
            CODEEXEC.index(md_file)
        broken = self._write(self.root / "probe_broken.py", "def broken(:\n    pass\n")
        with self.assertRaises(CODEEXEC.SourceIndexError):
            CODEEXEC.index(broken)
        with self.assertRaises(CODEEXEC.SourceIndexError):
            CODEEXEC.index(self.root / "probe_missing.py")

    def test_index_max_chars_cap(self):
        fixture = self._write(self.root / "idx_sample.py", SAMPLE_SOURCE)
        out = CODEEXEC.index(fixture, max_chars=120)
        self.assertLessEqual(len(out), 120)
        self.assertIn("...[truncated index:", out)

    # -- run() ------------------------------------------------------------------

    def test_run_captures_stdout(self):
        out = CODEEXEC.run([sys.executable, "-c", "print('ok')"])
        self.assertEqual(out, "ok")

    def test_run_captures_stderr_and_exit_code(self):
        out = CODEEXEC.run([
            sys.executable, "-c",
            "import sys; print('boom', file=sys.stderr); sys.exit(3)",
        ])
        self.assertIn("[stderr]", out)
        self.assertIn("boom", out)
        self.assertIn("[exit_code: 3]", out)

    def test_run_timeout_marker(self):
        out = CODEEXEC.run([sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.1)
        self.assertIn("[timeout after", out)
        self.assertIn("0.1s", out)

    def test_run_max_chars_cap(self):
        out = CODEEXEC.run([sys.executable, "-c", "print('x' * 5000)"], max_chars=120)
        self.assertLessEqual(len(out), 120)
        self.assertIn("...[truncated run:", out)


class TestTokenFrugalSkills(unittest.TestCase):
    """skills/source-index + skills/code-execution: hygiene and cross-provider sync."""

    SKILL_NAMES = ("source-index", "code-execution")

    def test_skill_files_are_clean_and_valid(self):
        for name in self.SKILL_NAMES:
            with self.subTest(skill=name):
                skill_dir = REPO_ROOT / "skills" / name
                self.assertTrue(skill_dir.is_dir(), f"missing skill dir: {skill_dir}")
                raw = (skill_dir / "SKILL.md").read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md carries a UTF-8 BOM")
                self.assertNotIn(b"\r\n", raw, "SKILL.md uses CRLF line endings")
                text = raw.decode("utf-8")  # raises on invalid UTF-8
                self.assertIn("<wolfepack-path>", text, "missing <wolfepack-path> placeholder")
                self.assertNotIn("C:/code/wolfepack", text)
                self.assertNotIn("C:\\code\\wolfepack", text)
                errors = SYNC_SKILLS.validate_skill_dir(skill_dir)
                self.assertEqual(errors, [], f"validation errors for {name}: {errors}")

    def test_hermetic_sync_then_check_reports_up_to_date(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_config = tmp / "gemini"
            codex_home = tmp / "codex"
            report = SYNC_SKILLS.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_config,
                codex_home=codex_home,
                all_targets=True,
            )
            self.assertTrue(report["ok"], f"validation errors: {report['validation_errors']}")
            self.assertEqual(report["targets"], ["claude", "antigravity", "codex"])

            skill_roots = {
                "claude": claude_home / "skills",
                "antigravity": gemini_config / "plugins" / "wolfepack" / "skills",
                "codex": codex_home / "skills",
            }
            for target, skills_root in skill_roots.items():
                for name in self.SKILL_NAMES:
                    with self.subTest(target=target, skill=name):
                        installed = skills_root / name / "SKILL.md"
                        self.assertTrue(installed.is_file(), f"{target}: {installed} was not synced")
                        status = report["results"][target]["skills"][name]["status"]
                        self.assertEqual(status, "installed")

            # The synced copy renders the placeholder away to the canonical repo
            # root: in a linked git worktree that is the main checkout, not this
            # worktree, so resolve it the same way sync-skills does.
            rendered = (skill_roots["codex"] / "source-index" / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("<wolfepack-path>", rendered)
            canonical_root = SYNC_SKILLS.resolve_canonical_repo_root(REPO_ROOT).as_posix()
            self.assertIn(canonical_root, rendered)

            # Re-running in check-only mode must report everything up to date.
            check = SYNC_SKILLS.sync_skills(
                repo_dir=REPO_ROOT,
                claude_home=claude_home,
                gemini_config=gemini_config,
                codex_home=codex_home,
                all_targets=True,
                check_only=True,
            )
            self.assertTrue(check["ok"], f"drift after sync: {check['validation_errors']}")
            for target in ("claude", "antigravity", "codex"):
                for name in self.SKILL_NAMES:
                    with self.subTest(target=target, skill=name):
                        status = check["results"][target]["skills"][name]["status"]
                        self.assertEqual(status, "up_to_date")


SAMPLE_JS_SOURCE = '''\
(function () {
  "use strict";

  // --- Formatting Helpers ---
  const MAX_ITEMS = 42;
  const API_BASE = "https://example.com/api";
  const TRICKY_REGEX = /[{}]/g;
  const TRICKY_TPL = `hello ${"{not-a-block}"} world`;

  function fmtCount(n) {
    /* block comment with } brace */
    return String(n) + " items";
  }

  async function fetchFleet(url, opts) {
    const res = await fetch(url, opts);
    return res.json();
  }

  /* ===== Controller Section ===== */
  class PanelController extends BasePanel {
    constructor(root) {
      super(root);
    }

    async refresh(force) {
      return force ? 1 : 0;
    }
  }

  let activePanel = null;
  window.initPanel = function (root) {
    activePanel = new PanelController(root);
    return activePanel;
  };
})();
'''

SAMPLE_HTML_SOURCE = '''\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <style>
    body { margin: 0; }
    .panel { color: #fff; }
  </style>
</head>
<body>
  <!-- === Main Workspace Views === -->
  <section id="projectsView">
    <div id="projectsToolbar"></div>
  </section>
  <aside id="fleetWhatIfDrawer">
    <div id="fleetPanel"></div>
  </aside>
  <div id="recallModal"></div>

  <script src="/js/recall-modal.js"></script>
  <script>
  (function () {
    // --- Fleet Helpers ---
    const FLEET_CAP = 2;

    function computeFleetMix(items) {
      return items.length;
    }

    // --- Recall Wiring ---
    async function loadRecall(query) {
      return query;
    }
  })();
  </script>
</body>
</html>
'''


class TestSourceIndexHtmlAndJs(unittest.TestCase):
    """scripts/source-index.py: .html and .js indexing, filtering, and real index.html."""

    def _write(self, directory: pathlib.Path, name: str, data: str) -> pathlib.Path:
        target = directory / name
        target.write_bytes(data.encode("utf-8"))
        return target

    def _run_cli(self, *args: str, as_text: bool = True, timeout: float = 60.0):
        return subprocess.run(
            [sys.executable, str(SOURCE_INDEX_SCRIPT), *args],
            capture_output=True,
            text=as_text,
            encoding="utf-8" if as_text else None,
            errors="replace" if as_text else None,
            timeout=timeout,
        )

    def _lineno(self, source: str, needle: str) -> int:
        for idx, line in enumerate(source.splitlines(), 1):
            if needle in line:
                return idx
        self.fail(f"fixture line not found: {needle!r}")

    def test_js_synthetic_iife_symbols_classes_and_ranges(self):
        out = SOURCE_INDEX.extract_js_index(SAMPLE_JS_SOURCE, display_path="app.js")
        lines = out.splitlines()
        self.assertEqual(lines[0], f"# app.js ({len(SAMPLE_JS_SOURCE.splitlines())} lines)")
        self.assertNotIn("\r", out)
        self.assertTrue(out.endswith("\n"))

        # Sections extracted cleanly
        self.assertIn("[SECTIONS]", lines)
        fmt_sec_ln = self._lineno(SAMPLE_JS_SOURCE, "Formatting Helpers")
        ctrl_sec_ln = self._lineno(SAMPLE_JS_SOURCE, "Controller Section")
        self.assertTrue(any(l.startswith(f"{fmt_sec_ln}-") and "Formatting Helpers" in l for l in lines))
        self.assertTrue(any(l.startswith(f"{ctrl_sec_ln}-") and "Controller Section" in l for l in lines))

        # Top-level symbols inside the outer IIFE are indexed with accurate start-end ranges
        self.assertIn("[JS]", lines)
        max_ln = self._lineno(SAMPLE_JS_SOURCE, "const MAX_ITEMS")
        self.assertIn(f"{max_ln}: const MAX_ITEMS = 42;", lines)
        api_ln = self._lineno(SAMPLE_JS_SOURCE, "const API_BASE")
        self.assertIn(f'{api_ln}: const API_BASE = "https://example.com/api";', lines)

        fmt_start = self._lineno(SAMPLE_JS_SOURCE, "function fmtCount")
        fmt_end = fmt_start + 3
        self.assertIn(f"{fmt_start}-{fmt_end}: function fmtCount(n)", lines)

        fetch_start = self._lineno(SAMPLE_JS_SOURCE, "async function fetchFleet")
        fetch_end = fetch_start + 3
        self.assertIn(f"{fetch_start}-{fetch_end}: async function fetchFleet(url, opts)", lines)

        cls_start = self._lineno(SAMPLE_JS_SOURCE, "class PanelController")
        self.assertTrue(any(l.startswith(f"{cls_start}-") and "class PanelController extends BasePanel" in l for l in lines))
        ref_start = self._lineno(SAMPLE_JS_SOURCE, "async refresh(force)")
        self.assertTrue(any(l.startswith(f"  {ref_start}-") and "async refresh(force)" in l for l in lines))

        win_start = self._lineno(SAMPLE_JS_SOURCE, "window.initPanel")
        self.assertTrue(any(l.startswith(f"{win_start}-") and "window.initPanel =" in l for l in lines))

    def test_js_section_filter_max_lines_and_shebang_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            js_file = self._write(root, "mod.js", SAMPLE_JS_SOURCE)
            cli1 = self._run_cli(str(js_file), as_text=False)
            cli2 = self._run_cli(str(js_file), as_text=False)
            self.assertEqual(cli1.returncode, 0, cli1.stderr)
            self.assertEqual(cli1.stdout, cli2.stdout)  # deterministic bytes
            self.assertNotIn(b"\r", cli1.stdout)

            # --section <named>
            sec_proc = self._run_cli(str(js_file), "--section", "controller")
            self.assertEqual(sec_proc.returncode, 0, sec_proc.stderr)
            self.assertIn("class PanelController", sec_proc.stdout)
            self.assertNotIn("function fmtCount", sec_proc.stdout)

            # --filter
            filt_proc = self._run_cli(str(js_file), "--filter", "fetchFleet")
            self.assertEqual(filt_proc.returncode, 0, filt_proc.stderr)
            self.assertIn("async function fetchFleet", filt_proc.stdout)
            self.assertNotIn("PanelController", filt_proc.stdout)

            # --max-lines
            cap_proc = self._run_cli(str(js_file), "--max-lines", "5")
            self.assertEqual(cap_proc.returncode, 0, cap_proc.stderr)
            cap_lines = cap_proc.stdout.splitlines()
            self.assertEqual(len(cap_lines), 5)
            self.assertIn("truncated:", cap_lines[-1])

            # Extensionless Node shebang detection + --lang javascript alias
            node_bin = self._write(root, "cli_tool", "#!/usr/bin/env node\nfunction run() {\n  return 1;\n}\n")
            node_proc = self._run_cli(str(node_bin))
            self.assertEqual(node_proc.returncode, 0, node_proc.stderr)
            self.assertIn("2-4: function run()", node_proc.stdout)
            js_alias_proc = self._run_cli(str(node_bin), "--lang", "javascript")
            self.assertEqual(js_alias_proc.returncode, 0, js_alias_proc.stderr)
            self.assertEqual(js_alias_proc.stdout, node_proc.stdout)

            # codeexec.index() supports .js files too
            ce_out = CODEEXEC.index(js_file)
            self.assertIn("function fmtCount(n)", ce_out)

    def test_html_synthetic_blocks_landmarks_sections_and_js(self):
        out = SOURCE_INDEX.extract_html_index(SAMPLE_HTML_SOURCE, display_path="page.html")
        lines = out.splitlines()
        self.assertEqual(lines[0], f"# page.html ({len(SAMPLE_HTML_SOURCE.splitlines())} lines)")

        # [BLOCKS]: <style>, external <script src=...>, inline <script>
        self.assertIn("[BLOCKS]", lines)
        style_start = self._lineno(SAMPLE_HTML_SOURCE, "<style>")
        style_end = self._lineno(SAMPLE_HTML_SOURCE, "</style>")
        self.assertIn(f"{style_start}-{style_end}: <style> ({style_end - style_start + 1} lines)", lines)

        ext_ln = self._lineno(SAMPLE_HTML_SOURCE, 'src="/js/recall-modal.js"')
        self.assertIn(f'{ext_ln}: <script src="/js/recall-modal.js">', lines)

        scr_start = self._lineno(SAMPLE_HTML_SOURCE, "  <script>")
        scr_end = self._lineno(SAMPLE_HTML_SOURCE, "  </script>")
        self.assertIn(f"{scr_start}-{scr_end}: <script> ({scr_end - scr_start + 1} lines)", lines)

        # [LANDMARKS]: HTML comment banner + landmark elements
        self.assertIn("[LANDMARKS]", lines)
        cm_ln = self._lineno(SAMPLE_HTML_SOURCE, "Main Workspace Views")
        self.assertIn(f"{cm_ln}: <!-- Main Workspace Views -->", lines)
        pv_ln = self._lineno(SAMPLE_HTML_SOURCE, 'id="projectsView"')
        self.assertIn(f'{pv_ln}: <section id="projectsView">', lines)
        dr_ln = self._lineno(SAMPLE_HTML_SOURCE, 'id="fleetWhatIfDrawer"')
        self.assertIn(f'{dr_ln}: <aside id="fleetWhatIfDrawer">', lines)
        md_ln = self._lineno(SAMPLE_HTML_SOURCE, 'id="recallModal"')
        self.assertIn(f'{md_ln}: <div id="recallModal">', lines)

        # [JS]: file-absolute line numbers inside inline <script>
        fn_start = self._lineno(SAMPLE_HTML_SOURCE, "function computeFleetMix")
        fn_end = fn_start + 2
        self.assertIn(f"{fn_start}-{fn_end}: function computeFleetMix(items)", lines)

        # Named --section jumps directly to Fleet landmarks + Fleet JS only
        fleet_out = SOURCE_INDEX.extract_html_index(
            SAMPLE_HTML_SOURCE, display_path="page.html", section="fleet"
        )
        self.assertIn("fleetWhatIfDrawer", fleet_out)
        self.assertIn("function computeFleetMix(items)", fleet_out)
        self.assertNotIn("loadRecall", fleet_out)

    def test_real_repo_index_html_is_fast_compact_and_accurate(self):
        index_html = REPO_ROOT / "packages" / "wolfeden" / "index.html"
        if not index_html.is_file():
            self.skipTest("packages/wolfeden/index.html not present in this checkout")

        started = time.monotonic()
        proc = self._run_cli(str(index_html), as_text=False, timeout=60.0)
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace")[:400])
        self.assertLess(elapsed, 5.0, f"indexing index.html took {elapsed:.2f}s")
        self.assertNotIn(b"\r", proc.stdout)

        source_bytes = index_html.read_bytes()
        self.assertLessEqual(
            len(proc.stdout), 0.10 * len(source_bytes),
            f"HTML index {len(proc.stdout)} bytes vs source {len(source_bytes)} bytes",
        )
        text = proc.stdout.decode("utf-8")
        self.assertIn("[BLOCKS]", text)
        self.assertIn("<style>", text)
        self.assertIn('<script src="/js/recall-modal.js">', text)
        self.assertIn('<script src="/js/memory-skills.js">', text)
        self.assertIn("[LANDMARKS]", text)
        self.assertIn('id="projectsView"', text)
        self.assertIn('id="fleetWhatIfDrawer"', text)
        self.assertIn("[SECTIONS]", text)
        self.assertIn("[JS]", text)

        # Named section + max-lines cap returns a compact slice in one call
        fleet_proc = self._run_cli(str(index_html), "--section", "fleet", "--max-lines", "30")
        self.assertEqual(fleet_proc.returncode, 0, fleet_proc.stderr)
        fleet_lines = fleet_proc.stdout.splitlines()
        self.assertLessEqual(len(fleet_lines), 30)
        self.assertIn("fleetWhatIfDrawer", fleet_proc.stdout)
        self.assertIn("fleetFetchJson", fleet_proc.stdout)

        # codeexec.index() supports real index.html with section/max_lines
        ce_blocks = CODEEXEC.index(index_html, section="blocks")
        self.assertIn("<style>", ce_blocks)
        self.assertIn('<script src="/js/recall-modal.js">', ce_blocks)

        # Also index the extracted static JS modules cleanly
        for mod_name in ("recall-modal.js", "memory-skills.js"):
            mod_path = REPO_ROOT / "packages" / "wolfeden" / "js" / mod_name
            if mod_path.is_file():
                mod_out = SOURCE_INDEX.extract_index(mod_path)
                self.assertIn("[JS]", mod_out)


if __name__ == "__main__":
    unittest.main()
