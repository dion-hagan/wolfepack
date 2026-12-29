#!/usr/bin/env python3
"""Tests for the Copy Hygiene gate ``scripts/check-generic-copy.py`` (wp-pi2.4).

Proves, against temporary fixture trees (never the live repo):

* clean copy exits 0 under ``--strict``;
* every banned pattern fails with the exact rule id, 1-based line number and
  matched text in the ``--json`` report (one violation per file/line/rule);
* the ``copy-hygiene:allow-start`` / ``copy-hygiene:allow-end`` block markers
  and the single-line ``copy-hygiene:allow`` marker work identically in the
  Python ``#``, HTML ``<!-- -->`` and Go ``//`` comment forms, an unterminated
  block is allowed to end of file, and unmarked lines in the same file still
  fail;
* excluded paths never false-positive: nested ``tests/`` directories,
  ``*_test.go`` fixtures, ``docs/wiki/`` (via ``--paths``), ``ALLOWED_FILES``
  entries - while a visible dirty file in the same tree IS reported;
* the real repo's user-facing trees (packages/howl, templates, scripts,
  packages/wolfeden *.py / js / css) scan clean with 0 violations.

The gate runs as a subprocess (same harness as ``test_monolith_freeze.py``);
no gate internals are imported.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check-generic-copy.py"

#: Scan-root directories every fixture tree gets (the gate skips missing
#: roots, but the fixtures also prove default-root discovery works).
FIXTURE_ROOTS = ("packages/wolfeden", "packages/howl", "templates", "scripts")


def run_gate(*args: str, root: pathlib.Path | None = None) -> subprocess.CompletedProcess:
    """Run the gate script as a subprocess and return its CompletedProcess."""
    cmd = [sys.executable, str(SCRIPT), *args]
    if root is not None:
        cmd += ["--root", str(root)]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        timeout=120,
    )


def write_fixture(path: pathlib.Path, content: str) -> None:
    """Write one fixture file with LF endings and no BOM (repo convention)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def violation_keys(report: dict) -> set:
    """(file, line, rule, match) tuples of a JSON report."""
    return {
        (v["file"], v["line"], v["rule"], v["match"])
        for v in report["violations"]
    }


class FixtureRootMixin:
    """Builds a temporary fixture root with the four scan-root directories."""

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory(prefix="wolfepack-copy-gate-")
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve()
        for rel in FIXTURE_ROOTS:
            (self.root / rel).mkdir(parents=True, exist_ok=True)

    def put(self, rel: str, content: str) -> None:
        write_fixture(self.root / rel, content)


class TestCleanFixture(FixtureRootMixin, unittest.TestCase):
    """Clean copy exits 0 under --strict and reports every scanned file."""

    def test_clean_tree_strict_json_is_ok(self) -> None:
        self.put("packages/wolfeden/clean.py", 'PROFILE = "local GPU"\nNODE = "LAN Compute node"\n')
        self.put("packages/howl/clean.go", 'package runner\n\n// Local GPU copy is fine.\nconst X = 4\n')
        self.put("templates/clean.md", "# Guide\n\nName the hardware class, not one machine.\n")
        self.put("scripts/clean.py", '# Generic example: acme-app\n')
        proc = run_gate("--strict", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["schema"], "generic-copy/v1")
        self.assertEqual(report["violations"], [])
        self.assertEqual(report["scanned_files"], 4)
        self.assertEqual(report["scope"], "default-roots")

    def test_clean_tree_text_report_passes(self) -> None:
        self.put("packages/wolfeden/clean.py", 'PROFILE = "local GPU"\n')
        proc = run_gate("--strict", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK: no copy-hygiene violations", proc.stdout)
        self.assertIn("RESULT: 0 violation(s) - strict: PASS (exit 0)", proc.stdout)


class TestBannedPatterns(FixtureRootMixin, unittest.TestCase):
    """Every banned string fails with the exact rule id, line and match."""

    def setUp(self) -> None:
        super().setUp()
        # packages/wolfeden/hw.py - single_hardware_name lines 2-7.
        self.put("packages/wolfeden/hw.py", "\n".join([
            'NAME = "local GPU"',                    # line 1: clean
            'A = "RTX 5090"',                        # line 2
            'B = "Apple M4 Pro"',                    # line 3
            'C = "48 GB unified memory"',            # line 4
            'D = "32 GB VRAM"',                      # line 5
            'E = "Slot 2 KV thrash"',                # line 6
            'F = "RTX5090"',                         # line 7 (no space)
            "",
        ]))
        # scripts/paths.py - personal_drive_path lines 1-3.
        self.put("scripts/paths.py", "\n".join([
            'P1 = "C:\\Users\\Dion\\tools"',         # line 1
            'P2 = "D:\\Basalt\\models"',             # line 2
            'P3 = "C:/Users/Dion/repo"',             # line 3
            "",
        ]))
        # templates/apps.md - private_app_name lines 1-2.
        self.put("templates/apps.md", "\n".join([
            "Example: BeatStash migration",          # line 1
            "Example: dual-video-wall",              # line 2
            "",
        ]))

    def test_every_banned_string_reports_exact_rule_line_and_match(self) -> None:
        proc = run_gate("--strict", "--json", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(
            violation_keys(report),
            {
                ("packages/wolfeden/hw.py", 2, "single_hardware_name", "RTX 5090"),
                ("packages/wolfeden/hw.py", 3, "single_hardware_name", "Apple M4 Pro"),
                ("packages/wolfeden/hw.py", 4, "single_hardware_name", "48 GB unified"),
                ("packages/wolfeden/hw.py", 5, "single_hardware_name", "32 GB VRAM"),
                ("packages/wolfeden/hw.py", 6, "single_hardware_name", "Slot 2 KV thrash"),
                ("packages/wolfeden/hw.py", 7, "single_hardware_name", "RTX5090"),
                ("scripts/paths.py", 1, "personal_drive_path", "C:\\Users\\Dion\\"),
                ("scripts/paths.py", 2, "personal_drive_path", "D:\\Basalt\\"),
                ("scripts/paths.py", 3, "personal_drive_path", "C:/Users/Dion/"),
                ("templates/apps.md", 1, "private_app_name", "BeatStash"),
                ("templates/apps.md", 2, "private_app_name", "dual-video-wall"),
            },
        )

    def test_one_violation_per_line_per_rule(self) -> None:
        # "Apple M4 Pro" matches two single_hardware_name patterns; the
        # earliest-declared pattern wins and the line is reported once.
        proc = run_gate("--json", root=self.root)
        report = json.loads(proc.stdout)
        hw_lines = [v for v in report["violations"] if v["file"] == "packages/wolfeden/hw.py"]
        by_line: dict[int, int] = {}
        for v in hw_lines:
            by_line[v["line"]] = by_line.get(v["line"], 0) + 1
        self.assertEqual(by_line.get(3), 1)
        self.assertEqual(hw_lines[1]["match"], "Apple M4 Pro")


class TestReportModes(FixtureRootMixin, unittest.TestCase):
    """Report modes on an otherwise clean tree: exact lists, warn-only, text."""

    def test_case_insensitive_match(self) -> None:
        self.put("packages/wolfeden/lower.py", 'X = "rtx 5090 and apple m4 pro"\n')
        proc = run_gate("--json", root=self.root)
        report = json.loads(proc.stdout)
        # One violation for the line (earliest pattern wins), match keeps the
        # file's original casing.
        self.assertEqual(
            [(v["file"], v["line"], v["rule"], v["match"]) for v in report["violations"]],
            [("packages/wolfeden/lower.py", 1, "single_hardware_name", "rtx 5090")],
        )

    def test_warn_only_mode_still_reports_but_exits_zero(self) -> None:
        self.put("packages/wolfeden/dirty.py", 'X = "RTX 5090"\n')
        proc = run_gate("--strict", root=self.root)
        self.assertEqual(proc.returncode, 1)
        proc = run_gate(root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("RESULT: 1 violation(s) - warn-only: PASS (exit 0)", proc.stdout)

    def test_text_report_names_file_line_and_rule(self) -> None:
        self.put("packages/wolfeden/dirty.py", 'X = "local GPU"\nY = "Slot 2 KV thrash"\n')
        proc = run_gate(root=self.root)
        self.assertEqual(proc.returncode, 0)
        self.assertIn(
            "VIOLATION packages/wolfeden/dirty.py:2 [single_hardware_name] matched 'Slot 2 KV thrash'",
            proc.stdout,
        )


class TestMarkerForms(FixtureRootMixin, unittest.TestCase):
    """Block and single-line markers work identically in every comment form."""

    def test_python_hash_marker_forms(self) -> None:
        self.put("packages/wolfeden/markers_py.py", "\n".join([
            "# copy-hygiene:allow-start",            # line 1
            'REFERENCE = "Apple M4 Pro 48 GB"',      # line 2: in block
            "# copy-hygiene:allow-end",              # line 3
            'ALIAS = "lan-m4"  # copy-hygiene:allow',  # line 4: single-line
            'DIRT = "RTX 5090"',                     # line 5: still fails
            "",
        ]))
        proc = run_gate("--json", root=self.root)
        report = json.loads(proc.stdout)
        self.assertEqual(
            [(v["file"], v["line"], v["rule"], v["match"]) for v in report["violations"]],
            [("packages/wolfeden/markers_py.py", 5, "single_hardware_name", "RTX 5090")],
        )

    def test_html_comment_marker_forms(self) -> None:
        self.put("packages/wolfeden/markers.html", "\n".join([
            "<!-- copy-hygiene:allow-start -->",       # line 1
            "<td>RTX 5090 reference</td>",             # line 2: in block
            "<!-- copy-hygiene:allow-end -->",         # line 3
            "<li>beatstash alias <!-- copy-hygiene:allow --></li>",  # line 4
            "<p>Slot 2 KV thrash</p>",                 # line 5: still fails
            "",
        ]))
        proc = run_gate("--json", root=self.root)
        report = json.loads(proc.stdout)
        self.assertEqual(
            [(v["file"], v["line"], v["rule"], v["match"]) for v in report["violations"]],
            [("packages/wolfeden/markers.html", 5, "single_hardware_name", "Slot 2 KV thrash")],
        )

    def test_go_slash_marker_forms(self) -> None:
        self.put("packages/howl/markers.go", "\n".join([
            "package markers",                                    # line 1
            "",                                                   # line 2
            "// copy-hygiene:allow-start",                        # line 3
            "// const docs mention RTX 5090 here",                # line 4: in block
            "// copy-hygiene:allow-end",                          # line 5
            "const X = 4 // copy-hygiene:allow (M4 Pro compat)",  # line 6
            "",
        ]))
        proc = run_gate("--strict", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["violations"], [])

    def test_unterminated_block_is_allowed_to_end_of_file(self) -> None:
        self.put("packages/wolfeden/tail.py", "\n".join([
            "# copy-hygiene:allow-start",     # line 1
            'TAIL = "32 GB VRAM"',            # line 2: in block until EOF
            'MORE = "dual-video-wall"',       # line 3: still in block
            "",
        ]))
        proc = run_gate("--strict", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["violations"], [])

    def test_marker_lines_never_scan_even_with_banned_text(self) -> None:
        # A marker line that also carries banned copy is a marker, not a hit.
        self.put("packages/howl/weird.go", "\n".join([
            "// copy-hygiene:allow-start (RTX 5090 note)",  # line 1
            "package markers",                              # line 2
            "",
        ]))
        proc = run_gate("--strict", "--json", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestExclusions(FixtureRootMixin, unittest.TestCase):
    """Excluded paths never false-positive; visible dirty files still fail."""

    def setUp(self) -> None:
        super().setUp()
        # Nested tests/ directory under a scan root.
        self.put("packages/wolfeden/tests/nested_leak.py", 'X = "RTX 5090"\n')
        # Go test fixture.
        self.put("packages/howl/runner_test.go", 'package runner\n\nconst leak = "RTX 5090"\n')
        # ALLOWED_FILES compat entry.
        self.put("scripts/m4-lan-server.py", '# historical recipe: Apple M4 Pro\n')
        # Excluded docs prefix (not a scan root; reachable via --paths).
        self.put("docs/wiki/leak.md", "Wiki note: RTX 5090\n")
        # Control: a visible dirty file that MUST be reported.
        self.put("packages/wolfeden/visible.py", 'X = "RTX 5090"\n')

    def test_default_root_scan_skips_exclusions_and_reports_visible(self) -> None:
        proc = run_gate("--strict", "--json", root=self.root)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(
            violation_keys(report),
            {("packages/wolfeden/visible.py", 1, "single_hardware_name", "RTX 5090")},
        )
        # Only the visible file was scanned: nested tests/, *_test.go and the
        # ALLOWED_FILES entry are all skipped before discovery.
        self.assertEqual(report["scanned_files"], 1)
        # The report always carries the policy allowlist size.
        self.assertIsInstance(report["allowlist_skipped"], int)
        self.assertGreaterEqual(report["allowlist_skipped"], 1)

    def test_paths_excluded_directory_is_skipped(self) -> None:
        # docs/wiki/ and packages/wolfeden/tests/ already exist from setUp.
        write_fixture(self.root / "packages/packrun/runs/leak.js", 'X = "RTX 5090"\n')
        proc = run_gate("--strict", "--json", "--paths",
                        "docs/wiki", "docs/wiki/leak.md", "packages/wolfeden/tests",
                        "packages/packrun/runs", root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["scanned_files"], 0)
        self.assertEqual(report["violations"], [])

    def test_paths_allowed_file_is_skipped(self) -> None:
        proc = run_gate("--strict", "--json", "--paths", "scripts/m4-lan-server.py",
                        root=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["scanned_files"], 0)

    def test_missing_path_is_usage_error(self) -> None:
        proc = run_gate("--paths", "scripts/does_not_exist.py", root=self.root)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("check-generic-copy:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_path_escaping_root_is_usage_error(self) -> None:
        proc = run_gate("--paths", "../escape.py", root=self.root)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("check-generic-copy:", proc.stderr)


class TestRealRepoScan(unittest.TestCase):
    """The live repo's user-facing trees scan clean (wp-pi2.4 deliverable)."""

    def test_user_facing_trees_have_zero_violations(self) -> None:
        # packages/wolfeden/*.html is covered by the default-root CI scan;
        # guide.html copy cleanup is tracked separately, so this test pins the
        # code / template / script trees explicitly.
        wolfeden_py = sorted(
            str(p.relative_to(REPO_ROOT)).replace("\\", "/")
            for p in (REPO_ROOT / "packages/wolfeden").glob("*.py")
        )
        proc = run_gate(
            "--strict", "--json", "--paths",
            "packages/howl", "templates", "scripts",
            "packages/wolfeden/js", "packages/wolfeden/css",
            *wolfeden_py,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["violations"], [])
        self.assertGreater(report["scanned_files"], 200)