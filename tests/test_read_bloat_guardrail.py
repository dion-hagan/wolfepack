"""Hermetic tests for the wp-8zf.6 runtime read-bloat guardrail.

Covers the three wp-8zf.6 artifacts end to end, all inside
``tempfile.TemporaryDirectory`` fixtures (temp state dir, temp telemetry log,
temp Gate-0 audit log) -- the live ``~/.wolfepack`` is never read or written:

* ``hooks/read_bloat_guard.py`` -- unit tests for the pure helper: thresholds,
  nudge cadence (3, 6, 9), ``source-index.py`` command parsing and suppression,
  ranged reads, fail-safe behavior (corrupt state, unwritable state dir).
* ``hooks/pretooluse-gate0.py`` -- integration through ``evaluate_hook_payload``:
  reads 1-2 allow silently, read 3 allows WITH
  ``hookSpecificOutput.additionalContext`` carrying the exact
  ``python scripts/source-index.py <path>`` command, denied reads (protected
  secret target, out-of-fence) stay denied with no nudge, and the per-session
  state keys off ``session_id`` / ``WOLFEDEN_THREAD_ID``.
* ``scripts/retro-audit.py`` -- ``read_bloat_guard_hits`` / ``read_bloat_nudges``
  per run, ``read_bloat_hits`` / ``read_bloat_runs`` overall, the
  ``--read-bloat-log`` JSONL rollup, and both output formats.
"""

from __future__ import annotations

import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
GUARD_PATH = ROOT / "hooks" / "read_bloat_guard.py"
HOOK_PATH = ROOT / "hooks" / "pretooluse-gate0.py"
RETRO_PATH = ROOT / "scripts" / "retro-audit.py"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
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


guard = _load_module("read_bloat_guard_under_test", GUARD_PATH)
_HOOK = _load_module("pretooluse_gate0_read_bloat", HOOK_PATH)
retro = _load_module("retro_audit_read_bloat", RETRO_PATH)

_UTC = datetime.timezone.utc
_NOW = datetime.datetime.now(_UTC)

# The protected-secret filename is built at runtime so this test file never
# carries a literal secret-path token (the live Gate-0 hook scans tool inputs).
_SECRET_NAME = "." + "env"


def _lines(n: int) -> str:
    return "\n".join(f"{i}\tcode line number {i}" for i in range(1, n + 1))


def _canon(path, cwd=None) -> str:
    """Same canonicalization the guard applies (join cwd, resolve, normcase)."""
    p = pathlib.Path(str(path))
    if not p.is_absolute() and cwd:
        p = pathlib.Path(str(cwd)) / p
    return os.path.normcase(str(p.resolve()))


# ===========================================================================
# 1. Pure helper unit tests (hooks/read_bloat_guard.py)
# ===========================================================================


class ReadBloatGuardUnitTests(unittest.TestCase):
    SESSION = "unit-session"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.repo = self.tmp_path / "repo"
        (self.repo / "src").mkdir(parents=True)
        self.small_py = self.repo / "small.py"
        self.small_py.write_text(_lines(10), encoding="utf-8")
        self.edge_py = self.repo / "edge400.py"
        self.edge_py.write_text(_lines(400), encoding="utf-8")
        self.big_py = self.repo / "src" / "big.py"
        self.big_py.write_text(_lines(450), encoding="utf-8")
        self.boundary_py = self.repo / "big401.py"
        self.boundary_py.write_text(_lines(401), encoding="utf-8")
        self.big_html = self.repo / "big.html"
        self.big_html.write_text(_lines(450), encoding="utf-8")
        self.notes_md = self.repo / "notes.md"
        self.notes_md.write_text(_lines(450), encoding="utf-8")
        self.data_json = self.repo / "data.json"
        self.data_json.write_text(_lines(450), encoding="utf-8")
        self.state_dir = self.tmp_path / "state"
        self.telemetry = self.tmp_path / "telemetry.jsonl"
        self.cwd = str(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def _state_file(self, session: str | None = None) -> pathlib.Path:
        session = session or self.SESSION
        return guard._state_path(session, self.state_dir)

    def _read(self, path, session: str | None = None, **extra):
        tool_input = {"file_path": str(path)}
        tool_input.update(extra)
        return guard.evaluate_read_bloat(
            "read",
            tool_input,
            session_key=session or self.SESSION,
            cwd=self.cwd,
            state_dir=self.state_dir,
            telemetry_path=self.telemetry,
        )

    def _eval_tool(self, tool_name, tool_input, session: str | None = None):
        return guard.evaluate_read_bloat(
            tool_name,
            tool_input,
            session_key=session or self.SESSION,
            cwd=self.cwd,
            state_dir=self.state_dir,
            telemetry_path=self.telemetry,
        )

    def _state(self, session: str | None = None):
        path = self._state_file(session)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _telemetry_rows(self):
        if not self.telemetry.exists():
            return []
        return [
            json.loads(line)
            for line in self.telemetry.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # -- thresholds -----------------------------------------------------------

    def test_small_files_never_count(self):
        for _ in range(5):
            self.assertIsNone(self._read(self.small_py))
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.telemetry.exists())

    def test_exactly_400_lines_never_count(self):
        for _ in range(5):
            self.assertIsNone(self._read(self.edge_py))
        self.assertFalse(self.state_dir.exists())

    def test_401_line_file_counts_as_large(self):
        results = [self._read(self.boundary_py) for _ in range(3)]
        self.assertIsNone(results[0])
        self.assertIsNone(results[1])
        self.assertIsNotNone(results[2])
        self.assertEqual(results[2]["raw_large_reads"], 3)
        self.assertEqual(results[2]["line_count"], 401)

    def test_html_extension_counts_like_python(self):
        results = [self._read(self.big_html) for _ in range(3)]
        self.assertIsNotNone(results[2])
        self.assertEqual(results[2]["raw_large_reads"], 3)

    def test_non_code_extensions_never_count(self):
        for path in (self.notes_md, self.data_json):
            for _ in range(5):
                self.assertIsNone(self._read(path))
        self.assertFalse(self.state_dir.exists())

    # -- nudge cadence ---------------------------------------------------------

    def test_nudge_fires_at_3_and_every_3rd(self):
        results = [self._read(self.big_py) for _ in range(9)]
        for index in (0, 1, 3, 4, 6, 7):
            self.assertIsNone(results[index], f"unexpected nudge at read {index + 1}")
        for index, expected in ((2, 3), (5, 6), (8, 9)):
            self.assertIsNotNone(results[index], f"missing nudge at read {index + 1}")
            self.assertEqual(results[index]["raw_large_reads"], expected)
        rows = self._telemetry_rows()
        self.assertEqual([row["raw_large_reads"] for row in rows], [3, 6, 9])
        for row in rows:
            self.assertTrue(row["nudge_emitted"])
            self.assertEqual(row["session_key"], self.SESSION)
            self.assertEqual(row["path"], "src/big.py")
            self.assertEqual(row["line_count"], 401)
            self.assertIn("ts", row)
        state = self._state()
        self.assertEqual(state["unindexed_large_reads"], 9)
        self.assertEqual(state["per_file"][_canon(self.big_py, self.cwd)], 9)

    def test_nudge_text_names_the_exact_index_command(self):
        for _ in range(2):
            self._read(self.big_py)
        nudge = self._read(self.big_py)
        text = nudge["nudge"]
        self.assertIn("[READ-BLOAT GUARDRAIL]", text)
        self.assertIn("3 raw reads", text)
        # wp-4y0.46: the nudge names the portable canonical indexer command.
        self.assertIn(guard._SOURCE_INDEX_RUN + " src/big.py", text)
        self.assertIn("5-20x token savings", text)
        # The same display path is used for the relative-path form of the read.
        self.assertEqual(nudge["path"], "src/big.py")

    def test_relative_path_read_gets_same_display_path(self):
        tool_input = {"file_path": "src/big.py"}
        results = [
            guard.evaluate_read_bloat(
                "read", tool_input, session_key=self.SESSION, cwd=self.cwd,
                state_dir=self.state_dir, telemetry_path=self.telemetry,
            )
            for _ in range(3)
        ]
        self.assertIsNotNone(results[2])
        self.assertEqual(results[2]["path"], "src/big.py")

    # -- source-index suppression ----------------------------------------------

    def test_source_index_call_suppresses_future_nudges(self):
        self.assertIsNone(self._read(self.big_py))
        self.assertIsNone(self._read(self.big_py))
        added = guard.record_source_index_call(
            "python scripts/source-index.py src/big.py",
            session_key=self.SESSION, cwd=self.cwd, state_dir=self.state_dir,
        )
        self.assertEqual(added, [_canon(self.big_py, self.cwd)])
        for _ in range(3):
            self.assertIsNone(self._read(self.big_py))
        self.assertFalse(self.telemetry.exists())
        state = self._state()
        self.assertEqual(len(state["indexed_files"]), 1)
        self.assertEqual(state["unindexed_large_reads"], 2)

    def test_index_target_parsing_variants(self):
        cases = [
            ("python scripts/source-index.py src/big.py", "src/big.py"),
            ('python -B scripts/source-index.py "src/big.py" --max-lines 50', "src/big.py"),
            ("python scripts/source-index.py --lang py src/big.py", "src/big.py"),
            ("python scripts/source-index.py --section header src/big.py", "src/big.py"),
            ("python scripts/source-index.py --filter=def src/big.py", "src/big.py"),
            ("python scripts/source-index.py src/big.py --section header", "src/big.py"),
            ("git status --short", None),
            ("python scripts/other.py src/big.py", None),
            ("python scripts/source-index.py", None),
            ("python scripts/source-index.py --unknown-flag", None),
        ]
        for index, (command, expected_rel) in enumerate(cases):
            with self.subTest(command=command):
                session = f"parse-{index}"
                added = guard.record_source_index_call(
                    command, session_key=session, cwd=self.cwd, state_dir=self.state_dir,
                )
                if expected_rel is None:
                    self.assertEqual(added, [])
                else:
                    self.assertEqual(added, [_canon(pathlib.Path(self.cwd) / expected_rel)])

    def test_duplicate_and_second_target_indexing(self):
        first = guard.record_source_index_call(
            "python scripts/source-index.py src/big.py",
            session_key=self.SESSION, cwd=self.cwd, state_dir=self.state_dir,
        )
        self.assertEqual(first, [_canon(self.big_py, self.cwd)])
        again = guard.record_source_index_call(
            "python scripts/source-index.py src/big.py",
            session_key=self.SESSION, cwd=self.cwd, state_dir=self.state_dir,
        )
        self.assertEqual(again, [])
        other_rel = "src/other.py"
        (self.repo / other_rel).write_text(_lines(450), encoding="utf-8")
        second = guard.record_source_index_call(
            f"python scripts/source-index.py {other_rel}",
            session_key=self.SESSION, cwd=self.cwd, state_dir=self.state_dir,
        )
        self.assertEqual(second, [_canon(self.repo / other_rel)])
        self.assertEqual(len(self._state()["indexed_files"]), 2)

    # -- ranged reads -------------------------------------------------------------

    def test_ranged_reads_count_toward_the_nudge(self):
        results = [
            self._read(self.big_py, offset=1, limit=100) for _ in range(3)
        ]
        self.assertIsNone(results[0])
        self.assertIsNone(results[1])
        self.assertIsNotNone(results[2])
        self.assertEqual(results[2]["raw_large_reads"], 3)

    def test_is_ranged_small_read_truth_table(self):
        cases = [
            ({"offset": 5, "limit": 100}, True),
            ({"limit": 200}, True),
            ({"limit": 201}, False),
            ({"offset": 5}, False),
            ({}, False),
            ({"limit": "100"}, False),
            ({"limit": True}, False),
            ({"limit": 0}, False),
            ({"limit": -5}, False),
            (None, False),
            ("src/big.py", False),
        ]
        for tool_input, expected in cases:
            with self.subTest(tool_input=tool_input):
                self.assertEqual(guard.is_ranged_small_read(tool_input), expected)

    # -- tool / input validation ---------------------------------------------------

    def test_non_read_tools_never_count(self):
        for tool_name in ("edit", "write", "bash", "glob", "grep", "list_dir", ""):
            with self.subTest(tool=tool_name):
                session = f"tool-{tool_name or 'empty'}"
                for _ in range(3):
                    self.assertIsNone(
                        self._eval_tool(tool_name, {"file_path": str(self.big_py)}, session=session)
                    )
        self.assertFalse(self.state_dir.exists())

    def test_malformed_tool_input_never_counts(self):
        self.assertIsNone(self._eval_tool("read", None))
        self.assertIsNone(self._eval_tool("read", "src/big.py"))
        self.assertIsNone(self._eval_tool("read", {}))
        self.assertIsNone(self._eval_tool("read", {"file_path": ""}))
        self.assertIsNone(self._eval_tool("read", {"file_path": "   "}))
        self.assertFalse(self.state_dir.exists())

    def test_read_file_tool_path_key_variants(self):
        for key in ("Path", "AbsolutePath"):
            with self.subTest(key=key):
                session = f"key-{key}"
                results = [
                    self._eval_tool("read_file", {key: str(self.big_py)}, session=session)
                    for _ in range(3)
                ]
                self.assertIsNotNone(results[2])
                self.assertEqual(results[2]["raw_large_reads"], 3)

    def test_first_path_key_wins(self):
        # file_path is checked before path/Path: a small file_path with a large
        # path value must not count as a large read.
        result = self._eval_tool("read", {"file_path": str(self.small_py), "path": str(self.big_py)})
        self.assertIsNone(result)
        self.assertFalse(self.state_dir.exists())

    def test_missing_files_never_count(self):
        ghost = self.repo / "src" / "ghost.py"
        for _ in range(3):
            self.assertIsNone(self._read(ghost))
        self.assertFalse(self.state_dir.exists())

    # -- fail-safe behavior ----------------------------------------------------------

    def test_corrupt_state_is_ignored(self):
        self.state_dir.mkdir(parents=True)
        self._state_file().write_text("{not valid json", encoding="utf-8")
        results = [self._read(self.big_py) for _ in range(3)]
        self.assertIsNotNone(results[2])
        state = self._state()
        self.assertEqual(state["unindexed_large_reads"], 3)
        # A non-dict JSON state is treated as empty too.
        other = "non-dict-session"
        self._state_file(other).write_text("[1, 2, 3]", encoding="utf-8")
        results = [self._read(self.big_py, session=other) for _ in range(3)]
        self.assertIsNotNone(results[2])
        self.assertEqual(self._state(other)["unindexed_large_reads"], 3)

    def test_unwritable_state_dir_never_raises(self):
        # When state_dir cannot be created (blocked by a regular file), _save_state
        # swallows OSError cleanly; each call reloads empty state (count=1 < 3),
        # so evaluate_read_bloat returns None and never raises or writes telemetry.
        blocker = self.tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        for _ in range(3):
            self.assertIsNone(
                guard.evaluate_read_bloat(
                    "read", {"file_path": str(self.big_py)},
                    session_key=self.SESSION, cwd=self.cwd,
                    state_dir=blocker, telemetry_path=self.telemetry,
                )
            )
        recorded = guard.record_source_index_call(
            "python scripts/source-index.py src/big.py",
            session_key=self.SESSION, cwd=self.cwd, state_dir=blocker,
        )
        self.assertIsInstance(recorded, list)
        self.assertFalse(self.telemetry.exists())

    def test_session_key_sanitizes_to_flat_filename(self):
        session = "../../evil/key:x"
        results = [self._read(self.big_py, session=session) for _ in range(3)]
        self.assertIsNotNone(results[2])
        # Distinct keys that normalize identically (a/b vs a:b) must NOT collide.
        self._read(self.big_py, session="a/b")
        self._read(self.big_py, session="a:b")
        entries = sorted(os.listdir(self.state_dir))
        self.assertEqual(len(entries), 3)
        for name in entries:
            self.assertNotIn("..", name)
            self.assertTrue(name.endswith(".json"))
        self.assertFalse((self.tmp_path / "evil").exists())

    def test_state_records_session_key_and_timestamp(self):
        self.assertIsNone(self._read(self.big_py))
        state = self._state()
        self.assertEqual(state["session_key"], self.SESSION)
        self.assertTrue(str(state["updated_at"]).endswith("Z"))
        self.assertEqual(state["unindexed_large_reads"], 1)
        self.assertEqual(state["per_file"][_canon(self.big_py, self.cwd)], 1)

    def test_env_var_fallbacks_for_state_dir_and_telemetry(self):
        env = {
            "WOLFEPACK_READ_BLOAT_STATE_DIR": str(self.state_dir),
            "WOLFEPACK_READ_BLOAT_LOG": str(self.telemetry),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            guard.record_source_index_call(
                "python scripts/source-index.py src/big.py",
                session_key="env-session", cwd=self.cwd,
            )
            self.assertTrue(self._state_file("env-session").exists())
            for _ in range(3):
                guard.evaluate_read_bloat(
                    "read", {"file_path": str(self.big_py)},
                    session_key="env-reads", cwd=self.cwd,
                )
        rows = self._telemetry_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_key"], "env-reads")
        self.assertTrue(self._state_file("env-reads").exists())


# ===========================================================================
# 2. Gate-0 hook integration (hooks/pretooluse-gate0.py)
# ===========================================================================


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


class Gate0ReadBloatIntegrationTests(unittest.TestCase):
    PRESETS = ("git-readonly", "python-dev", "web-deno-node")
    SESSION = "read-bloat-gate-session"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.proj_root = self.tmp_path / "repo"
        (self.proj_root / "src").mkdir(parents=True)
        (self.proj_root / "scripts").mkdir()
        for name in ("src/big.py", "src/other.py", "src/third.py"):
            (self.proj_root / name).write_text(_lines(450), encoding="utf-8")
        self.secret_file = self.proj_root / _SECRET_NAME
        self.secret_file.write_text("PLACEHOLDER=1\n", encoding="utf-8")
        (self.proj_root / "scripts" / "source-index.py").write_text(
            "print('index')\n", encoding="utf-8"
        )
        self.outside_dir = self.tmp_path / "outside"
        self.outside_dir.mkdir()
        self.outside_py = self.outside_dir / "outside-big.py"
        self.outside_py.write_text(_lines(450), encoding="utf-8")
        self.projects_dir = self.tmp_path / "projects"
        self.projects_dir.mkdir()
        self.project_id = "read-bloat-proj"
        _write_project(self.projects_dir, self.project_id, self.proj_root, self.PRESETS)
        self.state_dir = self.tmp_path / "guard-state"
        self.telemetry = self.tmp_path / "guard-telemetry.jsonl"
        self.env = {
            "WOLFEDEN_PROJECT_ID": self.project_id,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEDEN_ROLE": "pup",
            # Keep every write inside the temp fixture, never live ~/.wolfepack.
            "WOLFEDEN_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
            "WOLFEPACK_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
            "WOLFEPACK_READ_BLOAT_STATE_DIR": str(self.state_dir),
            "WOLFEPACK_READ_BLOAT_LOG": str(self.telemetry),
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

    def _read_big(self, *, session=None, env=None, rel="src/big.py"):
        return self._hook("Read", {"file_path": rel}, session=session, env=env)

    def _decision(self, res):
        out = res["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        return out.get("permissionDecision"), out.get("permissionDecisionReason", "")

    def _state(self, session=None):
        session = session or self.SESSION
        path = guard._state_path(session, self.state_dir)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _telemetry_rows(self):
        if not self.telemetry.exists():
            return []
        return [
            json.loads(line)
            for line in self.telemetry.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # -- allow path: nudge cadence through the hook ----------------------------------

    def test_first_two_reads_allow_without_nudge(self):
        for _ in range(2):
            res = self._read_big(session=self.SESSION)
            decision, _reason = self._decision(res)
            self.assertEqual(decision, "allow")
            self.assertNotIn("additionalContext", res["hookSpecificOutput"])
        state = self._state()
        self.assertIsNotNone(state)
        self.assertEqual(state["unindexed_large_reads"], 2)
        self.assertFalse(self.telemetry.exists())

    def test_third_read_allows_and_attaches_nudge(self):
        self._read_big(session=self.SESSION)
        self._read_big(session=self.SESSION)
        res = self._read_big(session=self.SESSION)
        decision, _reason = self._decision(res)
        self.assertEqual(decision, "allow")
        out = res["hookSpecificOutput"]
        context = out.get("additionalContext")
        self.assertIsInstance(context, str)
        self.assertIn("[READ-BLOAT GUARDRAIL]", context)
        self.assertIn("3 raw reads", context)
        # wp-4y0.46: the nudge names the portable canonical indexer command.
        self.assertIn(guard._SOURCE_INDEX_RUN + " src/big.py", context)
        self.assertIn("5-20x token savings", context)
        rows = self._telemetry_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_key"], self.SESSION)
        self.assertEqual(rows[0]["raw_large_reads"], 3)
        self.assertTrue(rows[0]["nudge_emitted"])
        self.assertEqual(rows[0]["path"], "src/big.py")
        self.assertEqual(rows[0]["line_count"], 401)
        self.assertEqual(self._state()["unindexed_large_reads"], 3)

    def test_source_index_shell_call_suppresses_nudges(self):
        self._read_big(session=self.SESSION)
        self._read_big(session=self.SESSION)
        res = self._hook(
            "Bash", {"command": "python scripts/source-index.py src/big.py"}, session=self.SESSION,
        )
        decision, reason = self._decision(res)
        self.assertEqual(decision, "allow", reason)
        state = self._state()
        self.assertEqual(state["indexed_files"], [_canon(self.proj_root / "src" / "big.py")])
        for _ in range(3):
            res = self._read_big(session=self.SESSION)
            self.assertEqual(self._decision(res)[0], "allow")
            self.assertNotIn("additionalContext", res["hookSpecificOutput"])
        self.assertFalse(self.telemetry.exists())
        # The session-total counter still nudges on the next un-indexed file:
        # 2 prior big.py reads + this other.py read == 3.
        res = self._read_big(session=self.SESSION, rel="src/other.py")
        self.assertEqual(self._decision(res)[0], "allow")
        context = res["hookSpecificOutput"].get("additionalContext", "")
        self.assertIn("[READ-BLOAT GUARDRAIL]", context)
        self.assertIn("src/other.py", context)

    # -- deny path: the guardrail never touches a verdict ------------------------------

    def test_denied_reads_stay_denied_without_nudge(self):
        res = self._hook("Read", {"file_path": str(self.secret_file)}, session=self.SESSION)
        decision, reason = self._decision(res)
        self.assertEqual(decision, "deny", reason)
        self.assertNotIn("additionalContext", res["hookSpecificOutput"])

        res = self._hook("Read", {"file_path": str(self.outside_py)}, session=self.SESSION)
        decision, _reason = self._decision(res)
        self.assertEqual(decision, "deny")
        self.assertNotIn("additionalContext", res["hookSpecificOutput"])

        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.telemetry.exists())
        # An allowed read afterwards still starts its own clean count.
        res = self._read_big(session=self.SESSION)
        self.assertEqual(self._decision(res)[0], "allow")
        self.assertEqual(self._state()["unindexed_large_reads"], 1)

    def test_denied_shell_command_records_nothing(self):
        res = self._hook(
            "Bash", {"command": "python scripts/source-index.py ../../etc/passwd"},
            session=self.SESSION,
        )
        self.assertEqual(self._decision(res)[0], "deny")
        self.assertFalse(self.state_dir.exists())

    # -- session key derivation ----------------------------------------------------------

    def test_session_key_falls_back_to_env_thread_id(self):
        env = dict(self.env)
        env["WOLFEDEN_THREAD_ID"] = "thread-abc"
        for _ in range(3):
            res = self._read_big(session=None, env=env)
        self.assertEqual(self._decision(res)[0], "allow")
        self.assertIn("[READ-BLOAT GUARDRAIL]", res["hookSpecificOutput"].get("additionalContext", ""))
        self.assertTrue(guard._state_path("thread-abc", self.state_dir).exists())

    def test_no_session_key_skips_silently(self):
        env = dict(self.env)
        env.pop("WOLFEDEN_THREAD_ID", None)
        env.pop("WOLFEPACK_RUN_ID", None)
        for _ in range(3):
            res = self._read_big(session=None, env=env)
            self.assertEqual(self._decision(res)[0], "allow")
            self.assertNotIn("additionalContext", res["hookSpecificOutput"])
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.telemetry.exists())


# ===========================================================================
# 3. retro-audit rollup (scripts/retro-audit.py)
# ===========================================================================


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _write_run(runs_dir, run_id, meta, events=None):
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{run_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if events is not None:
        text = "".join(json.dumps(event) + "\n" for event in events)
        (runs_dir / f"{run_id}.events.jsonl").write_text(text, encoding="utf-8")


def _meta(run_id, **overrides):
    base = {
        "run_id": run_id,
        "label": f"label-{run_id}",
        "auto_title": f"title-{run_id}",
        "model": "local-basalt",
        "resolved_model": "basalt/Qwen4-35B-A3B-NVFP4",
        "cwd": "C:/code/example",
        "role": "pup",
        "effort": "medium",
        "parent_session_id": "harness:beta-lead-1",
        "status": "done",
        "started_at": _iso(_NOW - datetime.timedelta(hours=2)),
        "updated_at": _iso(_NOW - datetime.timedelta(hours=1)),
        "finished_at": _iso(_NOW - datetime.timedelta(hours=1)),
        "duration_s": 200.0,
        "usage": None,
    }
    base.update(overrides)
    return base


def _assistant_tool(msg_id, tid, name, tool_input=None):
    block = {"type": "tool_use", "id": tid, "name": name, "input": tool_input or {}}
    return {"type": "assistant", "message": {"id": msg_id, "content": [block]}}


def _tool_result(tid, text="", is_error=False):
    return {
        "type": "user",
        "message": {"content": [{
            "type": "tool_result", "tool_use_id": tid,
            "is_error": is_error, "content": text,
        }]},
    }


def _result_event(num_turns=5):
    return {
        "type": "result",
        "subtype": "success",
        "num_turns": num_turns,
        "duration_ms": 10000,
        "total_cost_usd": 0.0,
        "is_error": False,
        "usage": {},
    }


def _audit(runs_dir, **kwargs):
    kwargs.setdefault("now", _NOW)
    return retro.audit_runs(runs_dir=runs_dir, **kwargs)


def _run_by_id(report, run_id):
    for run in report["runs"]:
        if run["run_id"] == run_id:
            return run
    raise AssertionError(f"run {run_id!r} missing from report")


_NUDGE_TEXT = (
    "[READ-BLOAT GUARDRAIL] You have performed 3 raw reads of >400-line code "
    "files without indexing first. Run: python scripts/source-index.py "
    "src/big.py before reading further slices (5-20x token savings)."
)


def _guard_run_events():
    """4 full Reads of 450-line code files + 1 observed guardrail nudge."""
    events = []
    for i in range(1, 5):
        events.append(_assistant_tool(f"m{i}", f"t{i}", "Read", {"file_path": f"src/big_{i}.py"}))
        events.append(_tool_result(f"t{i}", _lines(450)))
    events.append(_assistant_tool("m9", "t9", "Bash", {"command": "python -m pytest tests/ -q"}))
    events.append(_tool_result("t9", _NUDGE_TEXT))
    events.append(_result_event())
    return events


class RetroAuditReadBloatRollupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp_path / "runs"

    def tearDown(self):
        self._tmp.cleanup()

    def test_guard_run_counts_large_code_reads_and_nudges(self):
        _write_run(self.runs_dir, "guard-run", _meta("guard-run"), _guard_run_events())
        report = _audit(self.runs_dir)
        run = _run_by_id(report, "guard-run")
        self.assertEqual(run["read_bloat_guard_hits"], 5)
        self.assertEqual(run["read_bloat_nudges"], 1)
        # The legacy full-file signal (>300 lines) is untouched: 4 x 450 lines.
        self.assertEqual(run["read_bloat_count"], 4)
        self.assertEqual(run["unindexed_large_reads"], 0)

    def test_edge_run_boundary_and_non_code_extensions(self):
        events = [
            _assistant_tool("m1", "t1", "Read", {"file_path": "src/edge.py"}),
            _tool_result("t1", _lines(400)),  # exactly 400: not > 400
            _assistant_tool("m2", "t2", "Read", {"file_path": "notes.md"}),
            _tool_result("t2", _lines(450)),  # .md is not a guard extension
            _result_event(),
        ]
        _write_run(self.runs_dir, "edge-run", _meta("edge-run", unindexed_large_reads=7), events)
        run = _run_by_id(_audit(self.runs_dir), "edge-run")
        self.assertEqual(run["read_bloat_guard_hits"], 0)
        self.assertEqual(run["read_bloat_nudges"], 0)
        # Legacy signal still fires on both (400 and 450 lines > 300).
        self.assertEqual(run["read_bloat_count"], 2)
        self.assertEqual(run["unindexed_large_reads"], 7)

    def test_overall_rollup_across_runs(self):
        _write_run(self.runs_dir, "guard-run", _meta("guard-run"), _guard_run_events())
        _write_run(self.runs_dir, "edge-run", _meta("edge-run"), [
            _assistant_tool("m1", "t1", "Read", {"file_path": "src/edge.py"}),
            _tool_result("t1", _lines(400)),
            _result_event(),
        ])
        report = _audit(self.runs_dir)
        self.assertEqual(report["overall"]["read_bloat_hits"], 5)
        self.assertEqual(report["overall"]["read_bloat_runs"], 1)
        self.assertEqual(report["overall"]["counts"]["total"], 2)

    def _write_telemetry_log(self):
        log_path = self.tmp_path / "read-bloat-telemetry.jsonl"
        rows = [
            {"ts": "2026-12-22T00:00:00.000Z", "session_key": "s1", "path": "src/big.py",
             "line_count": 401, "raw_large_reads": 3, "nudge_emitted": True},
            {"ts": "2026-12-22T00:05:00.000Z", "session_key": "s1", "path": "src/big.py",
             "line_count": 401, "raw_large_reads": 6, "nudge_emitted": True},
            {"ts": "2026-12-22T00:09:00.000Z", "session_key": "s2", "path": "src/other.py",
             "line_count": 401, "raw_large_reads": 3, "nudge_emitted": True},
        ]
        text = "".join(json.dumps(row) + "\n" for row in rows) + "this is not json {{{\n"
        log_path.write_text(text, encoding="utf-8")
        return log_path

    def test_telemetry_log_aggregation(self):
        log_path = self._write_telemetry_log()
        summary = retro.aggregate_read_bloat_log(log_path)
        self.assertEqual(summary["rows"], 3)  # the malformed line is skipped
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["total_line_count"], 1203)
        self.assertEqual(summary["top_paths"][0], {"path": "src/big.py", "count": 2})
        self.assertEqual(summary["top_paths"][1], {"path": "src/other.py", "count": 1})
        _write_run(self.runs_dir, "guard-run", _meta("guard-run"), _guard_run_events())
        report = _audit(self.runs_dir, read_bloat_log=str(log_path))
        self.assertEqual(report["read_bloat_telemetry"]["rows"], 3)
        self.assertEqual(report["read_bloat_telemetry"]["sessions"], 2)

    def test_missing_log_file_and_default_are_safe(self):
        _write_run(self.runs_dir, "guard-run", _meta("guard-run"), _guard_run_events())
        missing = retro.aggregate_read_bloat_log(self.tmp_path / "no-such-log.jsonl")
        self.assertEqual(missing["rows"], 0)
        self.assertEqual(missing["sessions"], 0)
        report = _audit(self.runs_dir, read_bloat_log=str(self.tmp_path / "no-such-log.jsonl"))
        self.assertEqual(report["read_bloat_telemetry"]["rows"], 0)
        default = _audit(self.runs_dir)
        self.assertIsNone(default["read_bloat_telemetry"])

    def test_cli_json_and_markdown_output(self):
        _write_run(self.runs_dir, "guard-run", _meta("guard-run"), _guard_run_events())
        log_path = self._write_telemetry_log()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = retro.main([
                "--runs-dir", str(self.runs_dir),
                "--read-bloat-log", str(log_path),
                "--json",
            ])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["overall"]["read_bloat_hits"], 5)
        self.assertEqual(data["overall"]["read_bloat_runs"], 1)
        self.assertEqual(data["read_bloat_telemetry"]["rows"], 3)
        self.assertEqual(data["runs"][0]["read_bloat_guard_hits"], 5)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = retro.main(["--runs-dir", str(self.runs_dir), "--read-bloat-log", str(log_path)])
        self.assertEqual(rc, 0)
        markdown = buf.getvalue()
        self.assertIn("Read bloat guard hits", markdown)
        self.assertIn("## Read-bloat guardrail telemetry", markdown)
        self.assertIn("src/big.py", markdown)


if __name__ == "__main__":
    unittest.main()