"""Hermetic tests for the pre-release benchmark runner and the release gate.

Covers the five verification areas of the Queue #10 spec (section 4):

1. YAML task schema loading/validation and ``--dry-run`` for every suite
   (zero files written, zero model spend).
2. The fallback executor with a mock ``howl`` executable: sandbox env
   isolation, telemetry extraction, weighted scoring, scorecard JSON,
   baseline recording and the Markdown report.
3. The regression gate (min_pass_rate, max_pass_rate_drop,
   max_token_inflation_ratio) and Standing Rule #7 live-state purity
   (snapshot / diff / end-to-end leak detection).
4. FrontierHarness preflight failure modes and ``harbor run`` argv
   construction.
5. ``scripts/release.py`` gate integration: blocked / stale / failing /
   passing scorecards, ``--skip-bench`` bypass, ``--dry-run`` previews and
   ``--run-bench``.

Hermeticity: every fixture lives in a ``tempfile.TemporaryDirectory()``.
Live ``~/.claude`` / ``~/.wolfepack`` state, the real ``VERSION`` /
``CHANGELOG.md`` and the real ``benchmarks/results``, ``benchmarks/baselines``
and ``docs/benchmarks`` trees are never mutated: benchmark runs get
``--home-dir`` / ``--config`` / results-dir overrides into temp dirs,
``git_metadata`` and ``read_repo_version`` are patched, and the release
tests redirect ``VERSION_PATH`` / ``CHANGELOG_PATH`` / ``RESULTS_DIR`` (plus
the functions whose default arguments bind them at def time) at temp paths.
Git tagging and the benchmark subprocess are mocked. No test opens a network
connection or spends a token.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

# Standalone-run bootstrap: activate the shared sandbox before anything else
# imports repo code (same pattern as tests/test_sync_skills.py).
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import (  # noqa: E402
    get_sandbox_root,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

SCRIPTS_DIR = REPO_ROOT / "scripts"
BENCHMARK_SCRIPT_PATH = SCRIPTS_DIR / "benchmark.py"
RELEASE_SCRIPT_PATH = SCRIPTS_DIR / "release.py"
ADAPTER_PATH = REPO_ROOT / "benchmarks" / "coder_eval" / "howl_adapter.py"
HARBOR_AGENT_PATH = (
    REPO_ROOT / "benchmarks" / "frontier_harness" / "howl_harbor_agent.py"
)
PINNED_SUBSET_PATH = (
    REPO_ROOT / "benchmarks" / "frontier_harness" / "pinned-subset.yaml"
)
CODER_EVAL_TASKS_DIR = REPO_ROOT / "benchmarks" / "coder_eval" / "tasks"

TEST_VERSION = "9.9.9"
HEAD_SHA = "1234567890abcdef1234567890abcdef12345678"
STALE_SHA = "fedcba0987654321fedcba0987654321fedcba09"
RELEASE_BASE_VERSION = "1.2.3"
RELEASE_NEXT_VERSION = "1.2.4"

DATASET = "frontier-harness-eval/frontier-harness-eval"
AGENT_IMPORT_PATH = "benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent"
PINNED_IDS = [
    "terminal-bench/batched-eval-parity",
    "terminal-bench/ontology-kg-querying",
    "terminal-bench/wal-recovery-ordering",
    "terminal-bench/sqlite-db-truncate",
    "terminal-bench/fix-code-vulnerability",
    "terminal-bench/mvcc-lsm-compaction",
    "terminal-bench/bun-sourcemap-leak",
    "terminal-bench/session-window-debug",
]
STARTER_TASK_IDS = [
    "01-bugfix-python",
    "02-refactor-large-file",
    "03-go-cli-flag",
    "04-debug-failing-test",
    "05-doc-and-schema-sync",
    "06-harness-token-budget",
]

GATE_CFG = {
    "min_pass_rate": 0.80,
    "max_pass_rate_drop": 0.05,
    "max_token_inflation_ratio": 1.25,
}

# benchmark.run_coder_eval_task throws every workspace under these prefixes
# and removes it in ``finally``; the end-to-end tests assert none survive.
BENCH_TEMP_PREFIXES = (
    "wolfepack-bench-ws-",
    "wolfepack-bench-env-",
    "wolfepack-bench-harbor-",
)

ORIGINAL_CHANGELOG = (
    "# Changelog\n"
    "\n"
    "All notable changes to WolfePack are documented in this file.\n"
    "\n"
    "## [1.2.2] - 2026-01-01\n"
    "\n"
    "### Changed\n"
    "\n"
    "- Previous release entry.\n"
)


def _load_module(name: str, path: pathlib.Path):
    """Load a repo script as a module without putting scripts/ on sys.path.

    The module is registered in ``sys.modules`` for the load: ``release.py``
    defines a ``@dataclass``, and ``dataclasses`` resolves ``cls.__module__``
    through ``sys.modules`` during class creation. The unique ``prb_*`` names
    keep the registrations from clashing with anything else.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load_module("prb_benchmark_under_test", BENCHMARK_SCRIPT_PATH)
RELEASE = _load_module("prb_release_under_test", RELEASE_SCRIPT_PATH)
ADAPTER = _load_module("prb_adapter_under_test", ADAPTER_PATH)
HARBOR_AGENT = _load_module("prb_harbor_agent_under_test", HARBOR_AGENT_PATH)

# ---------------------------------------------------------------------------
# Mock howl executable and synthetic task fixtures
# ---------------------------------------------------------------------------

# The mock is written into a temp dir and executed as
# [sys.executable, mock_howl_path, ...] — list form works on Windows, where
# CreateProcess cannot exec a bare .py path as argv[0]. The raw string keeps
# the "\n" escapes inside the mock's own source intact.
MOCK_HOWL_SOURCE = r'''"""Mock howl executable for hermetic WolfePack benchmark tests.

Invoked as:  <this> run --model M --cwd C --effort E --permission-mode P
                 --task-file T [--max-turns N]

Environment controls (all optional):
  MOCK_HOWL_MODE       "fix" (default) rewrites the task target file in the
                       workspace with the corrected content; "break" keeps
                       it broken so the grading unittest fails.
  MOCK_HOWL_RECORD_DIR where an isolation record JSON is dumped so the test
                       can assert env isolation.
  MOCK_HOWL_LEAK       "1" simulates a Standing Rule #7 violation by
                       mutating live-state-looking paths under
                       MOCK_HOWL_LEAK_HOME.
  MOCK_HOWL_LEAK_HOME  root of the simulated live home for the leak.

Always writes a synthetic run log (<RUNS_DIR>/<id>.meta.json plus
<id>.events.jsonl) so the real adapter telemetry extraction has something
to read, then exits 0. Stdlib only.
"""
import json
import os
import pathlib
import sys

FIXED_CALC = "def add(a, b):\n    return a + b\n"
BROKEN_CALC = "def add(a, b):\n    return a - b  # FIX THE BUG: subtraction\n"


def _fail(message):
    print("mock_howl: " + message, file=sys.stderr)
    sys.exit(2)


def _option(argv, name):
    for index, item in enumerate(argv):
        if item == name and index + 1 < len(argv):
            return argv[index + 1]
    return None


def main():
    argv = sys.argv[1:]
    if not argv or argv[0] != "run":
        _fail("expected the 'run' subcommand, got: " + repr(argv[:1]))
    cwd = _option(argv, "--cwd")
    task_file = _option(argv, "--task-file")
    model = _option(argv, "--model") or "local-basalt"
    if not cwd or not os.path.isdir(cwd):
        _fail("--cwd is missing or not a directory")
    if not task_file or not os.path.isfile(task_file):
        _fail("--task-file is missing")
    prompt = pathlib.Path(task_file).read_text(encoding="utf-8")
    if "FIX THE BUG" not in prompt:
        _fail("task prompt is missing the FIX THE BUG marker")

    mode = os.environ.get("MOCK_HOWL_MODE", "fix")
    target = pathlib.Path(cwd) / "calc.py"
    target.write_text(
        FIXED_CALC if mode == "fix" else BROKEN_CALC,
        encoding="utf-8",
        newline="\n",
    )

    record_dir = os.environ.get("MOCK_HOWL_RECORD_DIR")
    if record_dir:
        keys = (
            "CLAUDE_HOME",
            "WOLFE_DIR",
            "RUNS_DIR",
            "WOLFE_PACK_REPO",
            "WOLFEPACK_PROJECTS_DIR",
            "WOLFEPACK_MEMORY_DIR",
            "WOLFEPACK_BENCHMARK_MODE",
        )
        record = {
            "argv": argv,
            "cwd": cwd,
            "thread_id": os.environ.get("WOLFEDEN_THREAD_ID"),
            "env": {key: os.environ.get(key) for key in keys},
        }
        pathlib.Path(record_dir).mkdir(parents=True, exist_ok=True)
        (pathlib.Path(record_dir) / "isolation-record.json").write_text(
            json.dumps(record), encoding="utf-8", newline="\n"
        )

    if os.environ.get("MOCK_HOWL_LEAK") == "1":
        leak_home = os.environ.get("MOCK_HOWL_LEAK_HOME")
        if not leak_home:
            _fail("MOCK_HOWL_LEAK=1 but MOCK_HOWL_LEAK_HOME is unset")
        stray = pathlib.Path(leak_home) / ".wolfepack" / "projects" / "benchmark-leak.json"
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text('{"leaked": true}\n', encoding="utf-8", newline="\n")
        watched = pathlib.Path(leak_home) / ".claude" / "wolfeden-projects.json"
        if watched.is_file():
            watched.write_text(
                '{"projects": [{"id": "leaked-by-benchmark"}]}\n',
                encoding="utf-8",
                newline="\n",
            )

    runs_dir = os.environ.get("RUNS_DIR")
    if not runs_dir:
        _fail("RUNS_DIR was not set by the isolated env")
    pathlib.Path(runs_dir).mkdir(parents=True, exist_ok=True)
    run_id = "20261219-000000-mock0001"
    meta = {
        "run_id": run_id,
        "resolved_model": model,
        "status": "success",
        "usage": {
            "num_turns": 3,
            "usage": {
                "input_tokens": 1200,
                "cache_read_input_tokens": 100,
                "output_tokens": 340,
            },
            "total_cost_usd": 0.0,
        },
    }
    (pathlib.Path(runs_dir) / (run_id + ".meta.json")).write_text(
        json.dumps(meta), encoding="utf-8", newline="\n"
    )
    event = {
        "type": "result",
        "subtype": "success",
        "num_turns": 3,
        "usage": {
            "input_tokens": 1200,
            "cache_read_input_tokens": 100,
            "output_tokens": 340,
        },
        "total_cost_usd": 0.0,
    }
    (pathlib.Path(runs_dir) / (run_id + ".events.jsonl")).write_text(
        json.dumps(event) + "\n", encoding="utf-8", newline="\n"
    )

    print("mock howl: task complete (mode=" + mode + ")")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

# A synthetic coder-eval task: a broken Python file (add() subtracts), a
# unittest oracle, a file_hygiene check. The mock howl fixes (or leaves
# broken) calc.py depending on MOCK_HOWL_MODE.
SYNTHETIC_TASK_YAML = """\
id: "synthetic-math-fix"
title: "Fix the addition bug"
category: bugfix
weight: 1.0
timeout_s: 120
max_turns: 10
prompt: |
  The workspace contains calc.py and test_calc.py.

  calc.py has one defect marked with FIX THE BUG: add() subtracts
  instead of adding, so test_calc.py fails.

  Fix calc.py so the whole unittest suite passes, then verify with:
      python -m unittest test_calc.py

  Do not edit test_calc.py; it is the grading oracle.
files:
  - path: calc.py
    content: |
      def add(a, b):
          return a - b  # FIX THE BUG: subtraction instead of addition
  - path: test_calc.py
    content: |
      import unittest

      import calc


      class CalcTests(unittest.TestCase):
          def test_add(self):
              self.assertEqual(5, calc.add(2, 3))


      if __name__ == "__main__":
          unittest.main()
checks:
  - name: unit-tests
    weight: 0.8
    type: command
    command: ["python", "-m", "unittest", "test_calc.py"]
  - name: file_hygiene
    weight: 0.2
    type: file_hygiene
    paths: ["calc.py", "test_calc.py"]
"""


def _write_temp_config(root, *, results, baselines, reports, tasks_dir=None):
    """A config.yaml pointing every output dir and the task dir at temp paths.

    Output dirs live under temp roots so write_outputs can never touch the
    real benchmarks/results, benchmarks/baselines or docs/benchmarks trees.
    """
    lines = [
        "default_model: local-basalt",
        "default_suite: coder-eval",
        f"results_dir: {pathlib.Path(results).as_posix()}",
        f"baselines_dir: {pathlib.Path(baselines).as_posix()}",
        f"reports_dir: {pathlib.Path(reports).as_posix()}",
        "gate:",
        "  min_pass_rate: 0.80",
        "  max_pass_rate_drop: 0.05",
        "  max_token_inflation_ratio: 1.25",
        "live_state_watch_paths:",
        "  - ~/.claude/wolfeden-projects.json",
        "  - ~/.wolfepack/projects",
        "  - ~/.claude/wolfeden.json",
        "suites:",
        "  coder_eval:",
    ]
    if tasks_dir is not None:
        lines.append(f"    tasks_dir: {pathlib.Path(tasks_dir).as_posix()}")
    lines += [
        "  frontier_harness:",
        f"    dataset: {DATASET}",
        f"    pinned_subset: {PINNED_SUBSET_PATH.as_posix()}",
        f"    agent: {HARBOR_AGENT_PATH.as_posix()}",
    ]
    config = pathlib.Path(root) / "config.yaml"
    config.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return config


def _assert_dir_empty_or_absent(test, path):
    path = pathlib.Path(path)
    if path.exists():
        entries = list(path.iterdir())
        test.assertEqual(entries, [], f"{path} should hold no files")


def _bench_dir_snapshot():
    """Existing wolfepack-bench-* entries in the system temp dir."""
    tmp = pathlib.Path(tempfile.gettempdir())
    return {
        entry.name
        for entry in tmp.iterdir()
        if entry.name.startswith(BENCH_TEMP_PREFIXES)
    }


def _release_scorecard(**overrides):
    """A passing coder-eval scorecard recorded at HEAD_SHA."""
    scorecard = {
        "version": TEST_VERSION,
        "git_sha": HEAD_SHA,
        "git_short_sha": HEAD_SHA[:7],
        "git_dirty": False,
        "timestamp_utc": "2026-12-19T00:00:00Z",
        "suite": "coder-eval",
        "model_alias": "local-basalt",
        "resolved_model": "local-basalt",
        "dry_run": False,
        "summary": {
            "tasks_total": 4,
            "tasks_passed": 4,
            "pass_rate": 1.0,
            "weighted_score": 0.97,
            "total_input_tokens": 12000,
            "total_output_tokens": 3400,
            "median_total_tokens": 3850.0,
            "total_cost_usd": 0.0,
            "cost_per_pass_usd": 0.0,
            "median_duration_s": 12.5,
            "p95_duration_s": 20.0,
        },
        "tasks": [],
        "baseline_diff": {
            "baseline_version": "1.2.3",
            "pass_rate_delta": 0.0,
            "score_delta": 0.01,
            "tokens_ratio": 1.02,
            "duration_ratio": 1.0,
            "live_state_clean": True,
            "live_state_mutations": [],
            "gate_passed": True,
            "gate_failures": [],
        },
    }
    scorecard.update(overrides)
    return scorecard


# ---------------------------------------------------------------------------
# Area 0: isolation bootstrap
# ---------------------------------------------------------------------------


class TestSandboxBootstrap(unittest.TestCase):
    def test_install_test_sandbox_is_idempotent_and_active(self):
        # Importing tests.conftest already installed the sandbox; calling
        # again must be a no-op and the sandbox must stay active.
        root_before = get_sandbox_root()
        self.assertTrue(root_before)
        install_test_sandbox()
        install_test_sandbox()
        self.assertEqual(get_sandbox_root(), root_before)

    def test_get_sandbox_root_is_not_live_home(self):
        root = get_sandbox_root()
        self.assertFalse(is_under_live_home_state(root))
        self.assertFalse(
            is_under_live_home_state(root / ".claude" / "wolfeden-projects.json")
        )


# ---------------------------------------------------------------------------
# Area 1a: YAML task schema loading and validation
# ---------------------------------------------------------------------------


class TestTaskSchemaValidation(unittest.TestCase):
    def test_all_six_starter_tasks_load_and_validate(self):
        tasks = BENCH.load_tasks(CODER_EVAL_TASKS_DIR)
        self.assertEqual(len(tasks), 6)
        self.assertEqual([task["id"] for task in tasks], STARTER_TASK_IDS)
        for task in tasks:
            with self.subTest(task=task["id"]):
                # load_tasks derives the id from the file stem when absent.
                self.assertEqual(
                    task["id"], pathlib.Path(task["_source"]).stem
                )
                errors = BENCH.validate_task(task)
                self.assertEqual(errors, [], f"{task['id']}: {errors}")
                total_weight = sum(
                    float(check.get("weight", 0.0)) for check in task["checks"]
                )
                self.assertAlmostEqual(total_weight, 1.0, delta=0.011)
                self.assertTrue(task.get("prompt"))
                self.assertTrue(task.get("files"))
                self.assertTrue(task.get("title"))
                self.assertTrue(task.get("category"))
                self.assertGreater(float(task.get("weight", 0.0)), 0.0)

    def test_missing_required_field_is_rejected(self):
        task = {
            "id": "bad-task",
            "title": "Missing prompt on purpose",
            "category": "bugfix",
            "weight": 1.0,
            "files": [{"path": "a.py"}],
            "checks": [
                {
                    "name": "only-check",
                    "type": "command",
                    "command": ["true"],
                    "weight": 1.0,
                }
            ],
        }
        errors = BENCH.validate_task(task)
        self.assertTrue(
            any("missing required field 'prompt'" in error for error in errors),
            errors,
        )

    def test_check_weights_must_sum_to_one(self):
        task = {
            "id": "bad-task",
            "title": "Weights do not sum",
            "category": "bugfix",
            "weight": 1.0,
            "prompt": "Do a thing.",
            "files": [{"path": "a.py"}],
            "checks": [
                {"name": "half", "type": "command", "command": ["true"], "weight": 0.5},
                {"name": "rest", "type": "file_hygiene", "paths": ["a.py"], "weight": 0.3},
            ],
        }
        errors = BENCH.validate_task(task)
        self.assertTrue(
            any("check weights sum to 0.800" in error for error in errors), errors
        )

    def test_task_weight_must_be_positive_numeric(self):
        base = {
            "id": "bad-task",
            "title": "t",
            "category": "bugfix",
            "prompt": "p",
            "files": [{"path": "a.py"}],
            "checks": [
                {"name": "c", "type": "command", "command": ["true"], "weight": 1.0}
            ],
        }
        for bad_weight in (0, -1, "abc"):
            with self.subTest(weight=bad_weight):
                task = dict(base, weight=bad_weight)
                errors = BENCH.validate_task(task)
                self.assertTrue(errors, f"weight {bad_weight!r} was accepted")
                self.assertTrue(
                    any("weight" in error for error in errors), errors
                )

    def test_checks_must_be_a_non_empty_list_of_maps(self):
        task = {
            "id": "bad-task",
            "title": "t",
            "category": "bugfix",
            "weight": 1.0,
            "prompt": "p",
            "files": [{"path": "a.py"}],
            "checks": [],
        }
        errors = BENCH.validate_task(task)
        self.assertTrue(errors, "empty checks list was accepted")
        task["checks"] = "not-a-list"
        self.assertTrue(BENCH.validate_task(task))

    def test_files_entries_need_a_path(self):
        task = {
            "id": "bad-task",
            "title": "t",
            "category": "bugfix",
            "weight": 1.0,
            "prompt": "p",
            "files": [{"content": "x"}],
            "checks": [
                {"name": "c", "type": "command", "command": ["true"], "weight": 1.0}
            ],
        }
        errors = BENCH.validate_task(task)
        self.assertTrue(any("path" in error for error in errors), errors)

    def test_load_tasks_rejects_non_mapping_yaml(self):
        with tempfile.TemporaryDirectory(prefix="prb-loadtasks-") as tmp:
            bad = pathlib.Path(tmp) / "bad.yaml"
            bad.write_text("- just\n- a list\n", encoding="utf-8", newline="\n")
            with self.assertRaises(ValueError):
                BENCH.load_tasks(pathlib.Path(tmp))

    def test_load_tasks_missing_dir_yields_no_tasks(self):
        # glob() on a nonexistent directory is silent; prepare_coder_eval
        # surfaces the missing dir separately, load_tasks just returns [].
        with tempfile.TemporaryDirectory(prefix="prb-loadtasks-") as tmp:
            missing = pathlib.Path(tmp) / "nope"
            self.assertEqual(BENCH.load_tasks(missing), [])


# ---------------------------------------------------------------------------
# Area 1b: --dry-run validation for every suite
# ---------------------------------------------------------------------------


class TestDryRunValidation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-dryrun-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.config = _write_temp_config(
            self.root,
            results=self.root / "results",
            baselines=self.root / "baselines",
            reports=self.root / "reports",
        )

    def _run_dry(self, suite):
        out = io.StringIO()
        with mock.patch("shutil.which", return_value=None), mock.patch.object(
            BENCH, "read_repo_version", return_value=TEST_VERSION
        ), contextlib.redirect_stdout(out):
            rc = BENCH.main(
                ["--suite", suite, "--dry-run", "--config", str(self.config)]
            )
        return rc, out.getvalue()

    def _assert_nothing_written(self):
        for name in ("results", "baselines", "reports"):
            _assert_dir_empty_or_absent(self, self.root / name)

    def test_dry_run_exit_zero_for_every_suite(self):
        for suite in ("all", "coder-eval", "frontier-harness"):
            with self.subTest(suite=suite):
                rc, text = self._run_dry(suite)
                self.assertEqual(rc, 0, text)
                self.assertIn("Dry-run validation: OK", text)
                self._assert_nothing_written()

    def test_dry_run_reports_six_coder_eval_tasks(self):
        rc, text = self._run_dry("coder-eval")
        self.assertEqual(rc, 0, text)
        self.assertIn("6 task(s) loaded, all schemas valid", text)
        self.assertNotIn("pinned subset OK", text)

    def test_dry_run_reports_eight_pinned_frontier_tasks(self):
        rc, text = self._run_dry("frontier-harness")
        self.assertEqual(rc, 0, text)
        self.assertIn("pinned subset OK (8 tasks, default_limit=5)", text)
        self.assertIn(DATASET, text)
        # The sample command pins exactly default_limit (5) tasks.
        self.assertEqual(text.count("--include-task-name"), 5)
        self.assertNotIn("task(s) loaded", text)

    def test_dry_run_all_suites_reports_both_tiers(self):
        rc, text = self._run_dry("all")
        self.assertEqual(rc, 0, text)
        self.assertIn("6 task(s) loaded, all schemas valid", text)
        self.assertIn("pinned subset OK (8 tasks, default_limit=5)", text)
        self.assertEqual(text.count("--include-task-name"), 5)
        # A dev box without harbor/docker must not fail the dry run.
        self.assertIn("preflight: NOT READY (informational", text)

    def test_dry_run_writes_zero_files(self):
        for suite in ("all", "coder-eval", "frontier-harness"):
            with self.subTest(suite=suite):
                rc, _text = self._run_dry(suite)
                self.assertEqual(rc, 0)
        # Nothing was created anywhere under the temp root besides the config.
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()),
            ["config.yaml"],
        )

    def test_dry_run_rejects_invalid_task_yaml(self):
        bad_dir = self.root / "bad_tasks"
        bad_dir.mkdir()
        (bad_dir / "bad.yaml").write_text(
            'id: "bad-task"\n'
            'title: "Invalid on purpose"\n'
            "category: bugfix\n"
            "weight: 1.0\n"
            "files:\n"
            "  - path: a.py\n"
            "checks:\n"
            "  - name: one\n"
            "    weight: 0.5\n"
            "    type: command\n"
            '    command: ["true"]\n'
            "  - name: two\n"
            "    weight: 0.3\n"
            "    type: file_hygiene\n"
            '    paths: ["a.py"]\n',
            encoding="utf-8",
            newline="\n",
        )
        config = _write_temp_config(
            self.root,
            results=self.root / "results",
            baselines=self.root / "baselines",
            reports=self.root / "reports",
            tasks_dir=bad_dir,
        )
        out = io.StringIO()
        with mock.patch("shutil.which", return_value=None), mock.patch.object(
            BENCH, "read_repo_version", return_value=TEST_VERSION
        ), contextlib.redirect_stdout(out):
            rc = BENCH.main(
                ["--suite", "coder-eval", "--dry-run", "--config", str(config)]
            )
        text = out.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("Dry-run validation FAILED:", text)
        self.assertIn("missing required field 'prompt'", text)
        self.assertIn("check weights sum to 0.800", text)
        self._assert_nothing_written()

    def test_dry_run_rejects_missing_tasks_dir(self):
        config = _write_temp_config(
            self.root,
            results=self.root / "results",
            baselines=self.root / "baselines",
            reports=self.root / "reports",
            tasks_dir=self.root / "no-such-tasks",
        )
        out = io.StringIO()
        with mock.patch("shutil.which", return_value=None), mock.patch.object(
            BENCH, "read_repo_version", return_value=TEST_VERSION
        ), contextlib.redirect_stdout(out):
            rc = BENCH.main(
                ["--suite", "coder-eval", "--dry-run", "--config", str(config)]
            )
        self.assertEqual(rc, 1)
        self.assertIn("tasks dir not found", out.getvalue())


# ---------------------------------------------------------------------------
# Area 2a: adapter isolation, howl argv construction and telemetry parsing
# (unit level, no subprocesses)
# ---------------------------------------------------------------------------


class TestAdapterIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-adapter-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)

    def test_build_isolated_env_redirects_every_state_path(self):
        sandbox = self.root / "sandbox"
        env = ADAPTER.build_isolated_env(sandbox)
        self.assertEqual(env["CLAUDE_HOME"], str(sandbox / ".claude"))
        self.assertEqual(env["WOLFE_DIR"], str(sandbox / ".wolfepack"))
        self.assertEqual(env["RUNS_DIR"], str(sandbox / "runs"))
        self.assertEqual(env["WOLFEPACK_RUNS_DIR"], str(sandbox / "runs"))
        self.assertEqual(
            env["WOLFEPACK_PROJECTS_DIR"], str(sandbox / ".wolfepack" / "projects")
        )
        self.assertEqual(
            env["WOLFEPACK_MEMORY_DIR"], str(sandbox / ".wolfepack" / "memory")
        )
        self.assertEqual(env["WOLFEPACK_BENCHMARK_MODE"], "1")
        self.assertEqual(env["WOLFE_PACK_REPO"], str(sandbox))
        # The live WolfeDen thread id must never reach a benchmark run.
        self.assertNotIn("WOLFEDEN_THREAD_ID", env)
        # Directories and repo markers are created for howl's root discovery.
        self.assertTrue((sandbox / ".claude").is_dir())
        self.assertTrue((sandbox / ".wolfepack" / "projects").is_dir())
        self.assertTrue((sandbox / "runs").is_dir())
        self.assertTrue((sandbox / "CLAUDE.md").is_file())
        self.assertTrue((sandbox / "packages" / "wolfeden" / "server.py").is_file())
        # Nothing points at the live home.
        for key in (
            "CLAUDE_HOME",
            "WOLFE_DIR",
            "RUNS_DIR",
            "WOLFEPACK_PROJECTS_DIR",
            "WOLFEPACK_MEMORY_DIR",
            "WOLFE_PACK_REPO",
        ):
            self.assertFalse(
                is_under_live_home_state(env[key]), f"{key} escapes the sandbox"
            )
            self.assertTrue(
                pathlib.Path(env[key]).is_relative_to(sandbox),
                f"{key} is outside the sandbox: {env[key]}",
            )

    def test_build_isolated_env_honours_base_env_and_pops_thread_id(self):
        sandbox = self.root / "sandbox2"
        env = ADAPTER.build_isolated_env(
            sandbox,
            base_env={"FOO": "bar", "WOLFEDEN_THREAD_ID": "live-thread", "PATH": os.environ.get("PATH", "")},
        )
        self.assertEqual(env["FOO"], "bar")
        self.assertNotIn("WOLFEDEN_THREAD_ID", env)
        self.assertEqual(env["CLAUDE_HOME"], str(sandbox / ".claude"))

    def test_build_howl_command_exact_argv(self):
        workspace = self.root / "ws"
        prompt = workspace / "prompt.md"
        cmd = ADAPTER.build_howl_command(
            "local-basalt", workspace, prompt, howl_cmd="howl"
        )
        self.assertEqual(
            cmd,
            [
                "howl",
                "run",
                "--model",
                "local-basalt",
                "--cwd",
                str(workspace),
                "--effort",
                "max",
                "--permission-mode",
                "acceptEdits",
                "--task-file",
                str(prompt),
            ],
        )

    def test_build_howl_command_max_turns_and_prefixes(self):
        cmd = ADAPTER.build_howl_command(
            "glm-5",
            self.root,
            self.root / "p.md",
            effort="low",
            permission_mode="plan",
            max_turns=7,
            howl_cmd="myhowl",
        )
        self.assertEqual(cmd[0], "myhowl")
        self.assertEqual(cmd[-2:], ["--max-turns", "7"])
        self.assertIn("low", cmd)
        self.assertIn("plan", cmd)

    def test_build_howl_command_accepts_list_prefix(self):
        prefix = [sys.executable, str(self.root / "mock_howl.py")]
        cmd = ADAPTER.build_howl_command(
            "local-basalt", self.root, self.root / "p.md", howl_cmd=prefix
        )
        self.assertEqual(cmd[: len(prefix)], prefix)
        self.assertEqual(cmd[len(prefix)], "run")

    def test_build_howl_command_runs_dir_does_not_change_argv(self):
        base = ADAPTER.build_howl_command("m", self.root, self.root / "p.md")
        with_runs = ADAPTER.build_howl_command(
            "m", self.root, self.root / "p.md", runs_dir=self.root / "elsewhere"
        )
        self.assertEqual(base, with_runs)


class TestTelemetryExtraction(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-telemetry-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def _write_run_log(self, *, meta, events=None, run_id="20261219-000000-mock0001"):
        (self.runs / f"{run_id}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8", newline="\n"
        )
        if events is not None:
            (self.runs / f"{run_id}.events.jsonl").write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
                newline="\n",
            )

    def test_events_are_authoritative_over_meta(self):
        self._write_run_log(
            meta={
                "run_id": "20261219-000000-mock0001",
                "resolved_model": "gpt-5",
                "status": "success",
                "usage": {
                    "num_turns": 2,
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                    "total_cost_usd": 0.05,
                },
            },
            events=[
                {
                    "type": "result",
                    "subtype": "success",
                    "num_turns": 5,
                    "usage": {
                        "input_tokens": 800,
                        "cache_read_input_tokens": 30,
                        "output_tokens": 200,
                    },
                    "total_cost_usd": 0.03,
                }
            ],
        )
        telemetry = ADAPTER.extract_run_telemetry(self.runs)
        self.assertEqual(telemetry["turns"], 5)
        self.assertEqual(telemetry["input_tokens"], 800)
        self.assertEqual(telemetry["cache_read_tokens"], 30)
        self.assertEqual(telemetry["output_tokens"], 200)
        # Events beat the meta counters: 0.03 from the result event, not 0.05.
        self.assertEqual(telemetry["cost_usd"], 0.03)
        self.assertEqual(telemetry["resolved_model"], "gpt-5")
        self.assertEqual(telemetry["status"], "success")
        self.assertEqual(telemetry["run_id"], "20261219-000000-mock0001")
        self.assertTrue(pathlib.Path(telemetry["meta_path"]).is_file())
        self.assertTrue(pathlib.Path(telemetry["events_path"]).is_file())

    def test_local_models_always_cost_zero(self):
        for model in ("local-basalt", "local-vllm", "basalt/qwen4", "vllm/mixtral"):
            with self.subTest(model=model):
                run_id = "20261219-000000-local0001"
                self.runs.joinpath(f"{run_id}.meta.json").unlink(missing_ok=True)
                self.runs.joinpath(f"{run_id}.events.jsonl").unlink(missing_ok=True)
                self._write_run_log(
                    run_id=run_id,
                    meta={
                        "run_id": run_id,
                        "resolved_model": model,
                        "status": "success",
                        "usage": {"num_turns": 1, "total_cost_usd": 0.42},
                    },
                )
                telemetry = ADAPTER.extract_run_telemetry(self.runs)
                self.assertEqual(telemetry["cost_usd"], 0.0)

    def test_non_local_model_keeps_meta_cost_without_events(self):
        self._write_run_log(
            meta={
                "run_id": "20261219-000000-paid0001",
                "model": "gpt-5",
                "status": "success",
                "usage": {"num_turns": 4, "usage": {"input_tokens": 7}, "total_cost_usd": 0.01},
            }
        )
        telemetry = ADAPTER.extract_run_telemetry(self.runs)
        self.assertEqual(telemetry["resolved_model"], "gpt-5")
        self.assertEqual(telemetry["cost_usd"], 0.01)
        self.assertEqual(telemetry["input_tokens"], 7)
        self.assertEqual(telemetry["turns"], 4)

    def test_missing_dir_and_malformed_logs_never_raise(self):
        missing = self.runs.parent / "nope"
        telemetry = ADAPTER.extract_run_telemetry(missing)
        self.assertEqual(
            telemetry,
            {
                "run_id": None,
                "turns": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "resolved_model": None,
                "status": None,
                "meta_path": None,
                "events_path": None,
            },
        )
        (self.runs / "20261219-000000-bad00001.meta.json").write_text(
            "{not json", encoding="utf-8", newline="\n"
        )
        telemetry = ADAPTER.extract_run_telemetry(self.runs)
        self.assertEqual(telemetry["turns"], 0)
        self.assertEqual(telemetry["cost_usd"], 0.0)

    def test_effective_runs_dir_prefers_directory_with_meta(self):
        sandbox = self.root / "sandbox3"
        empty = sandbox / "runs"
        empty.mkdir(parents=True)
        # candidates[0] exists but has no run log: fall back to it anyway
        # only when nothing else matches; give packages/packrun a log.
        packed = sandbox / "packages" / "packrun" / "runs"
        packed.mkdir(parents=True)
        (packed / "20261219-000000-mock0001.meta.json").write_text(
            "{}", encoding="utf-8", newline="\n"
        )
        self.assertEqual(
            ADAPTER._effective_runs_dir(sandbox),
            packed,
        )
        # An empty sandbox returns the first candidate.
        fresh = self.root / "sandbox4"
        self.assertEqual(
            ADAPTER._effective_runs_dir(fresh), fresh / "runs"
        )


# ---------------------------------------------------------------------------
# Area 2b: the fallback executor end-to-end with a mock howl executable
# ---------------------------------------------------------------------------


class _TaskFixtureMixin:
    """Shared temp-dir fixtures: synthetic task, mock howl, record dir."""

    def setUp_fixtures(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-task-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.tasks_dir = self.root / "tasks"
        self.tasks_dir.mkdir()
        (self.tasks_dir / "synthetic-math-fix.yaml").write_text(
            SYNTHETIC_TASK_YAML, encoding="utf-8", newline="\n"
        )
        self.mock_howl = self.root / "mock_howl.py"
        self.mock_howl.write_text(
            MOCK_HOWL_SOURCE, encoding="utf-8", newline="\n"
        )
        self.record_dir = self.root / "record"
        self.home = self.root / "home"
        self.home.mkdir()

    def _bench_dirs(self):
        return _bench_dir_snapshot()

    def _mock_env(self, *, mode="fix", leak=False):
        env = {
            "MOCK_HOWL_MODE": mode,
            "MOCK_HOWL_RECORD_DIR": str(self.record_dir),
            # build_isolated_env copies os.environ, so these reach the mock;
            # the thread-id sentinel must be popped by the adapter.
            "WOLFEDEN_THREAD_ID": "live-thread-sentinel",
        }
        if leak:
            env["MOCK_HOWL_LEAK"] = "1"
            env["MOCK_HOWL_LEAK_HOME"] = str(self.home)
        return env

    def _load_task(self):
        tasks = BENCH.load_tasks(self.tasks_dir)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(BENCH.validate_task(tasks[0]), [])
        return tasks[0]


class TestFallbackExecutor(_TaskFixtureMixin, unittest.TestCase):
    def setUp(self):
        self.setUp_fixtures()

    def _run_task(self, *, mode="fix", leak=False):
        task = self._load_task()
        before = self._bench_dirs()
        with mock.patch.dict(os.environ, self._mock_env(mode=mode, leak=leak), clear=False):
            result = BENCH.run_coder_eval_task(
                task,
                model="local-basalt",
                howl_cmd=[sys.executable, str(self.mock_howl)],
                adapter=ADAPTER,
                effort="max",
                permission_mode="acceptEdits",
                timeout_s=120,
                pass_threshold=0.80,
            )
        after = self._bench_dirs()
        self.assertEqual(
            after - before, set(), "benchmark temp dirs were not cleaned up"
        )
        return result

    def test_full_pass_scores_one_and_telemetry_matches_run_log(self):
        result = self._run_task()
        self.assertEqual(result["id"], "synthetic-math-fix")
        self.assertEqual(result["suite"], "coder-eval")
        self.assertEqual(result["category"], "bugfix")
        self.assertEqual(result["weight"], 1.0)
        self.assertEqual(result["error"], "")
        self.assertTrue(result["passed"])
        self.assertEqual(result["score"], 1.0)
        # Telemetry came from the mock's run log (events summed).
        self.assertEqual(result["turns"], 3)
        self.assertEqual(result["input_tokens"], 1200)
        self.assertEqual(result["output_tokens"], 340)
        self.assertEqual(result["cost_usd"], 0.0)
        self.assertGreater(result["duration_s"], 0.0)
        # The internal key survives run_coder_eval_task but never the scorecard.
        self.assertEqual(result["_resolved_model"], "local-basalt")
        self.assertEqual(
            BENCH._public_task(result)["id"], "synthetic-math-fix"
        )
        self.assertFalse(
            any(key.startswith("_") for key in BENCH._public_task(result))
        )

    def test_partial_score_when_unit_test_fails_but_hygiene_passes(self):
        result = self._run_task(mode="break")
        self.assertFalse(result["passed"])
        self.assertEqual(result["score"], 0.2)
        self.assertEqual(result["error"], "failed checks: unit-tests")

    def test_mock_env_is_fully_sandboxed(self):
        self._run_task()
        record = json.loads(
            (self.record_dir / "isolation-record.json").read_text(encoding="utf-8")
        )
        env = record["env"]
        sandbox = pathlib.Path(env["WOLFE_PACK_REPO"])
        tmp_root = pathlib.Path(tempfile.gettempdir())
        self.assertTrue(sandbox.is_relative_to(tmp_root))
        self.assertEqual(env["CLAUDE_HOME"], str(sandbox / ".claude"))
        self.assertEqual(env["WOLFE_DIR"], str(sandbox / ".wolfepack"))
        self.assertEqual(env["RUNS_DIR"], str(sandbox / "runs"))
        self.assertEqual(
            env["WOLFEPACK_PROJECTS_DIR"], str(sandbox / ".wolfepack" / "projects")
        )
        for key in (
            "CLAUDE_HOME",
            "WOLFE_DIR",
            "RUNS_DIR",
            "WOLFE_PACK_REPO",
            "WOLFEPACK_PROJECTS_DIR",
            "WOLFEPACK_MEMORY_DIR",
        ):
            value = env.get(key)
            self.assertTrue(value, f"{key} missing from the isolated env")
            self.assertFalse(
                is_under_live_home_state(value),
                f"{key} points at live home state: {value}",
            )
        self.assertEqual(env["WOLFEPACK_BENCHMARK_MODE"], "1")
        # WOLFEDEN_THREAD_ID was popped even though the parent env had it.
        self.assertIsNone(record["thread_id"])
        argv = record["argv"]
        self.assertEqual(argv[0], "run")
        self.assertEqual(argv[argv.index("--model") + 1], "local-basalt")
        self.assertIn("--cwd", argv)
        self.assertIn("--task-file", argv)
        self.assertEqual(argv[argv.index("--cwd") + 1], record["cwd"])

    def test_prompt_and_run_log_land_in_the_sandbox(self):
        # The mock records its cwd (the throwaway workspace) and writes the
        # run log to RUNS_DIR; a successful run proves both wired up, and the
        # workspace is gone afterwards.
        result = self._run_task()
        self.assertEqual(result["error"], "")
        self.assertEqual(result["turns"], 3)
        record = json.loads(
            (self.record_dir / "isolation-record.json").read_text(encoding="utf-8")
        )
        workspace = pathlib.Path(record["cwd"])
        sandbox = pathlib.Path(record["env"]["WOLFE_PACK_REPO"])
        self.assertTrue(workspace.is_relative_to(pathlib.Path(tempfile.gettempdir())))
        self.assertTrue(sandbox.is_relative_to(pathlib.Path(tempfile.gettempdir())))
        self.assertFalse(workspace.exists(), "workspace survived the run")
        self.assertFalse(sandbox.exists(), "sandbox survived the run")

    def test_missing_howl_fails_gracefully_without_traceback(self):
        task = self._load_task()
        before = self._bench_dirs()
        # argv[0] itself does not exist -> subprocess raises FileNotFoundError
        # (unlike [sys.executable, "missing.py"], which would just exit 2).
        missing_exe = self.root / "definitely-not-howl"
        result = BENCH.run_coder_eval_task(
            task,
            model="local-basalt",
            howl_cmd=[str(missing_exe)],
            adapter=ADAPTER,
            effort="max",
            permission_mode="acceptEdits",
            timeout_s=30,
            pass_threshold=0.80,
        )
        self.assertFalse(result["passed"])
        # Hygiene still passes (fixture files are LF), the unit test cannot.
        self.assertEqual(result["score"], 0.2)
        self.assertIn("howl executable not found", result["error"])
        # The task crashed internally but the run itself never raised, and
        # the workspace/sandbox were still cleaned up.
        self.assertEqual(self._bench_dirs() - before, set())


# ---------------------------------------------------------------------------
# Area 2c/3: benchmark.main() end-to-end (scorecard, baseline, report, gate,
# Standing Rule #7 leak detection) with the mock howl
# ---------------------------------------------------------------------------


class _MainRunHarness(_TaskFixtureMixin):
    def setUp(self):
        self.setUp_fixtures()
        self.results_dir = self.root / "results"
        self.baselines_dir = self.root / "baselines"
        self.reports_dir = self.root / "reports"
        self.config = _write_temp_config(
            self.root,
            results=self.results_dir,
            baselines=self.baselines_dir,
            reports=self.reports_dir,
            tasks_dir=self.tasks_dir,
        )

    def _invoke_main(self, *, mode="fix", leak=False, extra_argv=()):
        before = self._bench_dirs()
        out, err = io.StringIO(), io.StringIO()
        original_parse = BENCH._parse_args

        def _listify_howl(argv=None):
            args = original_parse(argv)
            if isinstance(args.howl_cmd, str) and args.howl_cmd:
                # Windows cannot exec a bare .py path as argv[0]; the adapter
                # officially accepts a list, so run the mock via this
                # interpreter. Everything else in argv parsing is real.
                args.howl_cmd = [sys.executable, args.howl_cmd]
            return args

        argv = [
            "--suite", "coder-eval",
            "--config", str(self.config),
            "--results-dir", str(self.results_dir),
            "--baselines-dir", str(self.baselines_dir),
            "--reports-dir", str(self.reports_dir),
            "--home-dir", str(self.home),
            "--record-baseline",
            "--howl-cmd", str(self.mock_howl),
            *extra_argv,
        ]
        with mock.patch.dict(os.environ, self._mock_env(mode=mode, leak=leak), clear=False), \
             mock.patch.object(BENCH, "_parse_args", _listify_howl), \
             mock.patch.object(
                 BENCH,
                 "git_metadata",
                 return_value={
                     "git_sha": HEAD_SHA,
                     "git_short_sha": HEAD_SHA[:7],
                     "git_dirty": False,
                 },
             ), \
             mock.patch.object(
                 BENCH, "read_repo_version", return_value=TEST_VERSION
             ), \
             contextlib.redirect_stdout(out), \
             contextlib.redirect_stderr(err):
            rc = BENCH.main(argv)
        after = self._bench_dirs()
        return {
            "rc": rc,
            "out": out.getvalue(),
            "err": err.getvalue(),
            "leaked_dirs": sorted(after - before),
        }

    def _load_result_json(self):
        files = sorted(self.results_dir.glob("*.json"))
        self.assertEqual(len(files), 1, f"expected one results file, got {files}")
        self.assertTrue(files[0].name.endswith(f"-{HEAD_SHA[:7]}-coder-eval.json"))
        return json.loads(files[0].read_text(encoding="utf-8"))

    def _load_report(self):
        files = sorted(self.reports_dir.glob(f"v{TEST_VERSION}-*.md"))
        self.assertEqual(len(files), 1, f"expected one report, got {files}")
        return files[0].read_text(encoding="utf-8")

    def _load_baseline_json(self):
        path = self.baselines_dir / f"v{TEST_VERSION}.json"
        self.assertTrue(path.is_file(), "baseline was not recorded")
        return json.loads(path.read_text(encoding="utf-8"))


class TestBenchmarkMainEndToEnd(_MainRunHarness, unittest.TestCase):
    def test_full_pass_run_writes_scorecard_baseline_and_report(self):
        run = self._invoke_main()
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertEqual(run["leaked_dirs"], [])
        self.assertIn("regression gate: PASSED", run["out"])
        self.assertIn("wrote ", run["out"])

        scorecard = self._load_result_json()
        self.assertEqual(scorecard["version"], TEST_VERSION)
        self.assertEqual(scorecard["git_sha"], HEAD_SHA)
        self.assertEqual(scorecard["git_short_sha"], HEAD_SHA[:7])
        self.assertFalse(scorecard["git_dirty"])
        self.assertRegex(
            scorecard["timestamp_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
        )
        self.assertEqual(scorecard["suite"], "coder-eval")
        self.assertEqual(scorecard["model_alias"], "local-basalt")
        self.assertEqual(scorecard["resolved_model"], "local-basalt")
        self.assertFalse(scorecard["dry_run"])
        self.assertEqual(
            set(scorecard),
            {
                "version",
                "git_sha",
                "git_short_sha",
                "git_dirty",
                "timestamp_utc",
                "suite",
                "model_alias",
                "resolved_model",
                "dry_run",
                "summary",
                "tasks",
                "baseline_diff",
            },
        )
        summary = scorecard["summary"]
        self.assertEqual(summary["tasks_total"], 1)
        self.assertEqual(summary["tasks_passed"], 1)
        self.assertEqual(summary["pass_rate"], 1.0)
        self.assertEqual(summary["weighted_score"], 1.0)
        self.assertEqual(summary["total_input_tokens"], 1200)
        self.assertEqual(summary["total_output_tokens"], 340)
        self.assertEqual(summary["median_total_tokens"], 1540.0)
        self.assertEqual(summary["total_cost_usd"], 0.0)
        self.assertEqual(summary["cost_per_pass_usd"], 0.0)

        (task,) = scorecard["tasks"]
        self.assertEqual(task["id"], "synthetic-math-fix")
        self.assertEqual(task["category"], "bugfix")
        self.assertEqual(task["weight"], 1.0)
        self.assertTrue(task["passed"])
        self.assertEqual(task["score"], 1.0)
        self.assertEqual(task["error"], "")
        self.assertEqual(task["turns"], 3)
        self.assertEqual(task["input_tokens"], 1200)
        self.assertEqual(task["output_tokens"], 340)
        self.assertEqual(task["cost_usd"], 0.0)
        # Internal keys never enter the public scorecard schema.
        self.assertFalse(any(key.startswith("_") for key in task))

        diff = scorecard["baseline_diff"]
        self.assertTrue(diff["gate_passed"])
        self.assertTrue(diff["live_state_clean"])
        self.assertIsNone(diff["baseline_version"])
        self.assertEqual(diff["gate_failures"], [])
        self.assertEqual(diff["live_state_mutations"], [])

        baseline = self._load_baseline_json()
        self.assertEqual(baseline, scorecard)

        report = self._load_report()
        self.assertIn("# Benchmark report: coder-eval suite", report)
        self.assertIn("| Tasks passed | 1 / 1 |", report)
        self.assertIn("| Pass rate | 100.0% |", report)
        self.assertIn("| synthetic-math-fix |", report)
        self.assertIn("Status: **PASSED**", report)
        self.assertIn("Live state (Standing Rule #7): clean", report)
        self.assertNotIn("### Gate failures", report)

    def test_partial_pass_fails_the_gate_and_still_records(self):
        run = self._invoke_main(mode="break")
        self.assertEqual(run["rc"], 1)
        self.assertIn("gate failure:", run["err"])
        self.assertIn("min_pass_rate", run["err"])
        self.assertIn("regression gate: FAILED", run["out"])

        scorecard = self._load_result_json()
        (task,) = scorecard["tasks"]
        self.assertEqual(task["score"], 0.2)
        self.assertFalse(task["passed"])
        self.assertEqual(task["error"], "failed checks: unit-tests")
        summary = scorecard["summary"]
        self.assertEqual(summary["tasks_passed"], 0)
        self.assertEqual(summary["pass_rate"], 0.0)
        diff = scorecard["baseline_diff"]
        self.assertFalse(diff["gate_passed"])
        self.assertEqual(len(diff["gate_failures"]), 1)
        self.assertIn("min_pass_rate", diff["gate_failures"][0])
        # --record-baseline records regardless of the gate outcome.
        self._load_baseline_json()
        report = self._load_report()
        self.assertIn("Status: **FAILED**", report)
        self.assertIn("### Gate failures", report)

    def test_live_state_mutation_fails_the_gate_as_a_leak(self):
        claude_dir = self.home / ".claude"
        claude_dir.mkdir()
        watched = claude_dir / "wolfeden-projects.json"
        watched.write_text('{"projects": []}\n', encoding="utf-8", newline="\n")

        run = self._invoke_main(leak=True)
        self.assertEqual(run["rc"], 1)
        self.assertIn("live_state_leak", run["err"])

        scorecard = self._load_result_json()
        # The task itself passed: the leak is the only failure source.
        summary = scorecard["summary"]
        self.assertEqual(summary["pass_rate"], 1.0)
        diff = scorecard["baseline_diff"]
        self.assertFalse(diff["gate_passed"])
        self.assertFalse(diff["live_state_clean"])
        self.assertEqual(len(diff["gate_failures"]), 2)
        joined = "\n".join(diff["gate_failures"])
        self.assertIn("created:", joined)  # .wolfepack/projects appeared
        self.assertIn("mutated:", joined)  # wolfeden-projects.json changed
        self.assertIn("wolfeden-projects.json", joined)
        report = self._load_report()
        self.assertIn("Live state (Standing Rule #7): LEAK DETECTED", report)
        self.assertIn("### Gate failures", report)


# ---------------------------------------------------------------------------
# Area 3a: Standing Rule #7 live-state snapshot / diff (unit level)
# ---------------------------------------------------------------------------


class TestLiveStatePurity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-live-")
        self.addCleanup(self._tmp.cleanup)
        self.home = pathlib.Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.watch = ["~/.watched/state.json", "~/.watched/projects"]

    def _snapshot(self):
        return BENCH.snapshot_live_state(self.home, self.watch)

    def test_absent_paths_report_missing_and_diff_is_empty(self):
        before = self._snapshot()
        self.assertEqual(len(before), 2)
        for entry in before.values():
            self.assertFalse(entry["exists"])
        self.assertEqual(BENCH.diff_live_state(before, before), [])

    def test_watch_keys_resolve_against_the_home_override(self):
        snapshot = self._snapshot()
        keys = sorted(pathlib.Path(key) for key in snapshot)
        self.assertEqual(
            keys,
            sorted(
                [
                    self.home / ".watched" / "state.json",
                    self.home / ".watched" / "projects",
                ]
            ),
        )
        for key in snapshot:
            self.assertFalse(is_under_live_home_state(key))

    def test_created_file_is_detected(self):
        before = self._snapshot()
        target = self.home / ".watched" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"a": 1}\n', encoding="utf-8", newline="\n")
        mutations = BENCH.diff_live_state(before, self._snapshot())
        self.assertEqual(len(mutations), 1)
        self.assertTrue(mutations[0].startswith("created:"), mutations[0])
        self.assertIn("state.json", mutations[0])

    def test_deleted_file_is_detected(self):
        target = self.home / ".watched" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"a": 1}\n', encoding="utf-8", newline="\n")
        before = self._snapshot()
        target.unlink()
        mutations = BENCH.diff_live_state(before, self._snapshot())
        self.assertEqual(len(mutations), 1)
        self.assertTrue(mutations[0].startswith("deleted:"), mutations[0])

    def test_content_change_is_detected_but_mtime_alone_is_not(self):
        target = self.home / ".watched" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"a": 1}\n', encoding="utf-8", newline="\n")
        before = self._snapshot()
        # Rewrite with identical content: only mtime changes.
        target.write_text('{"a": 1}\n', encoding="utf-8", newline="\n")
        self.assertEqual(BENCH.diff_live_state(before, self._snapshot()), [])
        # Now change the content.
        target.write_text('{"a": 2}\n', encoding="utf-8", newline="\n")
        mutations = BENCH.diff_live_state(before, self._snapshot())
        self.assertEqual(len(mutations), 1)
        self.assertIn("mutated:", mutations[0])
        self.assertIn("sha256 changed", mutations[0])

    def test_directory_file_addition_is_detected(self):
        projects = self.home / ".watched" / "projects"
        projects.mkdir(parents=True)
        (projects / "one.json").write_text("{}", encoding="utf-8", newline="\n")
        before = self._snapshot()
        (projects / "two.json").write_text("{}", encoding="utf-8", newline="\n")
        mutations = BENCH.diff_live_state(before, self._snapshot())
        self.assertEqual(len(mutations), 1)
        self.assertIn("mutated:", mutations[0])
        self.assertIn("+1", mutations[0])

    def test_type_change_is_detected(self):
        target = self.home / ".watched" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text("{}", encoding="utf-8", newline="\n")
        before = self._snapshot()
        target.unlink()
        target.mkdir()
        mutations = BENCH.diff_live_state(before, self._snapshot())
        self.assertEqual(len(mutations), 1)
        self.assertIn("type file -> dir", mutations[0])

    def test_snapshot_hashes_file_content(self):
        target = self.home / ".watched" / "state.json"
        target.parent.mkdir(parents=True)
        payload = '{"live": true}\n'
        target.write_text(payload, encoding="utf-8", newline="\n")
        entry = self._snapshot()[str(target)]
        self.assertTrue(entry["exists"])
        self.assertEqual(entry["type"], "file")
        self.assertEqual(entry["sha256"], hashlib.sha256(payload.encode("utf-8")).hexdigest())
        self.assertEqual(entry["size"], len(payload.encode("utf-8")))

    def test_absolute_watch_path_is_used_verbatim(self):
        elsewhere = self.home.parent / "elsewhere.json"
        elsewhere.write_text("{}", encoding="utf-8", newline="\n")
        snapshot = BENCH.snapshot_live_state(self.home, [str(elsewhere)])
        self.assertIn(str(elsewhere), snapshot)


# ---------------------------------------------------------------------------
# Area 3b: regression gate thresholds
# ---------------------------------------------------------------------------


def _gate_scorecard(pass_rate=1.0, tokens=10000.0, score=0.95, duration=10.0):
    return {
        "summary": {
            "pass_rate": pass_rate,
            "median_total_tokens": tokens,
            "weighted_score": score,
            "median_duration_s": duration,
        }
    }


def _gate_baseline(version="1.2.3", pass_rate=1.0, tokens=10000.0, score=0.95, duration=10.0):
    return {
        "version": version,
        "summary": {
            "pass_rate": pass_rate,
            "median_total_tokens": tokens,
            "weighted_score": score,
            "median_duration_s": duration,
        },
    }


class TestRegressionGate(unittest.TestCase):
    def _gate(self, scorecard, baseline=None, mutations=(), extra=()):
        return BENCH.evaluate_regression_gate(
            scorecard, baseline, list(mutations), list(extra), GATE_CFG
        )

    def test_clean_run_within_tolerance_passes(self):
        result = self._gate(
            _gate_scorecard(pass_rate=1.0, tokens=11000.0),
            _gate_baseline(pass_rate=0.9375, tokens=10000.0),
        )
        self.assertTrue(result["gate_passed"])
        self.assertEqual(result["gate_failures"], [])
        self.assertTrue(result["live_state_clean"])
        self.assertEqual(result["baseline_version"], "1.2.3")
        self.assertEqual(result["pass_rate_delta"], 0.0625)
        self.assertEqual(result["tokens_ratio"], 1.1)
        self.assertEqual(result["score_delta"], 0.0)
        self.assertEqual(result["duration_ratio"], 1.0)

    def test_boundaries_are_inclusive(self):
        # pass_rate exactly at min; drop exactly at max; ratio exactly at cap.
        result = self._gate(
            _gate_scorecard(pass_rate=0.90625, tokens=12500.0),
            _gate_baseline(pass_rate=0.9375, tokens=10000.0),
        )
        self.assertTrue(result["gate_passed"], result["gate_failures"])
        self.assertEqual(result["tokens_ratio"], 1.25)
        # round(-0.03125, 4) is -0.0312: banker's rounding on the exact half.
        self.assertEqual(result["pass_rate_delta"], -0.0312)

    def test_fails_below_min_pass_rate(self):
        result = self._gate(_gate_scorecard(pass_rate=0.75))
        self.assertFalse(result["gate_passed"])
        self.assertEqual(len(result["gate_failures"]), 1)
        self.assertIn("min_pass_rate", result["gate_failures"][0])
        self.assertIn("pass_rate 0.7500", result["gate_failures"][0])
        # No baseline: deltas are neutral and baseline_version stays None.
        self.assertIsNone(result["baseline_version"])
        self.assertEqual(result["pass_rate_delta"], 0.0)
        self.assertEqual(result["tokens_ratio"], 1.0)

    def test_fails_on_pass_rate_drop_beyond_tolerance(self):
        result = self._gate(
            _gate_scorecard(pass_rate=0.875),
            _gate_baseline(pass_rate=1.0),
        )
        self.assertFalse(result["gate_passed"])
        self.assertEqual(len(result["gate_failures"]), 1)
        self.assertIn("pass_rate dropped 0.1250", result["gate_failures"][0])
        self.assertIn("max 0.05", result["gate_failures"][0])
        self.assertEqual(result["pass_rate_delta"], -0.125)

    def test_fails_on_token_inflation_beyond_ratio(self):
        result = self._gate(
            _gate_scorecard(pass_rate=1.0, tokens=15000.0),
            _gate_baseline(pass_rate=1.0, tokens=10000.0),
        )
        self.assertFalse(result["gate_passed"])
        self.assertEqual(len(result["gate_failures"]), 1)
        self.assertIn("token inflation x1.500", result["gate_failures"][0])
        self.assertEqual(result["tokens_ratio"], 1.5)

    def test_live_state_mutations_fail_the_gate(self):
        result = self._gate(
            _gate_scorecard(),
            _gate_baseline(),
            mutations=["created: C:\\live\\.wolfepack\\projects", "mutated: C:\\live\\x.json (sha256 changed)"],
        )
        self.assertFalse(result["gate_passed"])
        self.assertFalse(result["live_state_clean"])
        self.assertEqual(result["live_state_mutations"], [
            "created: C:\\live\\.wolfepack\\projects",
            "mutated: C:\\live\\x.json (sha256 changed)",
        ])
        self.assertEqual(len(result["gate_failures"]), 2)
        for failure in result["gate_failures"]:
            self.assertTrue(failure.startswith("live_state_leak: "), failure)

    def test_extra_failures_are_forwarded(self):
        result = self._gate(
            _gate_scorecard(), _gate_baseline(), extra=["frontier-harness preflight failed: no harbor"]
        )
        self.assertFalse(result["gate_passed"])
        self.assertEqual(
            result["gate_failures"],
            ["frontier-harness preflight failed: no harbor"],
        )

    def test_zero_baseline_tokens_fall_back_to_ratio_one(self):
        result = self._gate(
            _gate_scorecard(tokens=10000.0),
            _gate_baseline(tokens=0.0),
        )
        self.assertEqual(result["tokens_ratio"], 1.0)
        self.assertTrue(result["gate_passed"], result["gate_failures"])


# ---------------------------------------------------------------------------
# Area 4: FrontierHarness preflight + harbor argv construction
# ---------------------------------------------------------------------------


class TestFrontierPreflight(unittest.TestCase):
    def test_harbor_missing_message_is_actionable(self):
        with mock.patch("shutil.which", return_value=None):
            report = HARBOR_AGENT.check_preflight()
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], "harbor")
        self.assertIn("not found on PATH", report["message"])
        self.assertIn("uv tool install harbor", report["message"])

    def test_docker_missing_message_points_at_docker_desktop(self):
        def fake_which(name):
            return "/opt/homebrew/bin/harbor" if name == "harbor" else None

        with mock.patch("shutil.which", side_effect=fake_which):
            report = HARBOR_AGENT.check_preflight()
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], "docker")
        self.assertEqual(report["harbor_path"], "/opt/homebrew/bin/harbor")
        self.assertIn("Docker Desktop", report["message"])

    def test_docker_daemon_not_running(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tool"), \
             mock.patch(
                 "subprocess.run",
                 return_value=subprocess.CompletedProcess(
                     ["docker", "info"], 1, "", "Cannot connect to the Docker daemon"
                 ),
             ):
            report = HARBOR_AGENT.check_preflight()
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], "docker")
        self.assertIn("daemon is not running", report["message"])
        self.assertIn("Docker Desktop", report["message"])

    def test_docker_info_timeout_is_reported_cleanly(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tool"), \
             mock.patch(
                 "subprocess.run",
                 side_effect=subprocess.TimeoutExpired(cmd=["docker", "info"], timeout=10),
             ):
            report = HARBOR_AGENT.check_preflight()
        self.assertFalse(report["ok"])
        self.assertIn("timed out", report["message"])
        self.assertIn("Docker Desktop", report["message"])

    def test_docker_info_os_error_is_reported_cleanly(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tool"), \
             mock.patch("subprocess.run", side_effect=OSError(2, "No such file")):
            report = HARBOR_AGENT.check_preflight()
        self.assertFalse(report["ok"])
        self.assertIn("could not run", report["message"])
        self.assertIn("Docker Desktop", report["message"])

    def test_preflight_ok_when_both_present(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tool"), \
             mock.patch(
                 "subprocess.run",
                 return_value=subprocess.CompletedProcess(["docker", "info"], 0, "ok", ""),
             ):
            report = HARBOR_AGENT.check_preflight()
        self.assertTrue(report["ok"])
        self.assertEqual(report["message"], "Preflight passed")
        self.assertEqual(report["harbor_path"], "/usr/bin/tool")
        self.assertEqual(report["docker_path"], "/usr/bin/tool")


class TestHarborCommandConstruction(unittest.TestCase):
    def test_pinned_subset_with_limit_five_builds_exact_argv(self):
        cmd = HARBOR_AGENT.build_harbor_command(
            model="local-basalt",
            dataset=DATASET,
            task_ids=PINNED_IDS,
            limit=5,
            full=False,
        )
        expected = [
            "harbor",
            "run",
            "-d",
            DATASET,
            "--agent",
            AGENT_IMPORT_PATH,
            "--model",
            "local-basalt",
        ]
        for task_id in PINNED_IDS[:5]:
            expected += ["--include-task-name", task_id]
        self.assertEqual(cmd, expected)
        self.assertEqual(cmd.count("--include-task-name"), 5)

    def test_pinned_subset_without_limit_uses_all_eight_ids(self):
        cmd = HARBOR_AGENT.build_harbor_command(
            model="local-basalt",
            dataset=DATASET,
            task_ids=PINNED_IDS,
            limit=None,
            full=False,
        )
        self.assertEqual(cmd.count("--include-task-name"), 8)
        for task_id in PINNED_IDS:
            self.assertIn(task_id, cmd)
        self.assertNotIn("--n-tasks", cmd)

    def test_full_mode_caps_with_n_tasks_and_drops_task_ids(self):
        cmd = HARBOR_AGENT.build_harbor_command(
            model="local-basalt",
            dataset=DATASET,
            task_ids=PINNED_IDS,
            limit=3,
            full=True,
        )
        self.assertNotIn("--include-task-name", cmd)
        self.assertEqual(cmd[-2:], ["--n-tasks", "3"])

    def test_full_mode_without_limit_runs_whole_dataset(self):
        cmd = HARBOR_AGENT.build_harbor_command(
            model="local-basalt",
            dataset=DATASET,
            task_ids=None,
            limit=None,
            full=True,
        )
        self.assertNotIn("--include-task-name", cmd)
        self.assertNotIn("--n-tasks", cmd)
        self.assertEqual(
            cmd,
            [
                "harbor",
                "run",
                "-d",
                DATASET,
                "--agent",
                AGENT_IMPORT_PATH,
                "--model",
                "local-basalt",
            ],
        )

    def test_output_dir_appends_jobs_dir(self):
        jobs = pathlib.Path("C:/tmp/harbor-jobs")
        cmd = HARBOR_AGENT.build_harbor_command(
            model="m",
            dataset=DATASET,
            task_ids=PINNED_IDS,
            limit=5,
            full=False,
            output_dir=jobs,
        )
        self.assertEqual(cmd[-2:], ["--jobs-dir", str(jobs)])

    def test_custom_binaries_and_agent_path(self):
        cmd = HARBOR_AGENT.build_harbor_command(
            model="glm-5",
            dataset="other/dataset@v9",
            task_ids=["t1"],
            limit=None,
            full=False,
            agent_path="pkg.mod:Agent",
            harbor_bin="harbor-x",
        )
        self.assertEqual(cmd[0], "harbor-x")
        self.assertIn("pkg.mod:Agent", cmd)
        self.assertIn("other/dataset@v9", cmd)
        self.assertEqual(cmd[cmd.index("--include-task-name") + 1], "t1")

    def test_load_pinned_subset_reads_the_real_file(self):
        task_ids, default_limit = HARBOR_AGENT.load_pinned_subset(PINNED_SUBSET_PATH)
        self.assertEqual(task_ids, PINNED_IDS)
        self.assertEqual(default_limit, 5)
        # The default (no argument) points at the same pinned subset.
        self.assertEqual(HARBOR_AGENT.load_pinned_subset(), (PINNED_IDS, 5))

    def test_load_pinned_subset_missing_file_degrades(self):
        self.assertEqual(
            HARBOR_AGENT.load_pinned_subset(pathlib.Path("no-such-subset.yaml")),
            ([], None),
        )


class TestFrontierLiveExit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-frontier-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.results_dir = self.root / "results"
        self.baselines_dir = self.root / "baselines"
        self.reports_dir = self.root / "reports"
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = _write_temp_config(
            self.root,
            results=self.results_dir,
            baselines=self.baselines_dir,
            reports=self.reports_dir,
        )

    def test_frontier_suite_exits_one_cleanly_when_harbor_missing(self):
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "--suite", "frontier-harness",
            "--config", str(self.config),
            "--results-dir", str(self.results_dir),
            "--baselines-dir", str(self.baselines_dir),
            "--reports-dir", str(self.reports_dir),
            "--home-dir", str(self.home),
        ]
        with mock.patch("shutil.which", return_value=None), \
             mock.patch.object(
                 BENCH,
                 "git_metadata",
                 return_value={"git_sha": HEAD_SHA, "git_short_sha": HEAD_SHA[:7], "git_dirty": False},
             ), \
             mock.patch.object(BENCH, "read_repo_version", return_value=TEST_VERSION), \
             contextlib.redirect_stdout(out), \
             contextlib.redirect_stderr(err):
            rc = BENCH.main(argv)
        self.assertEqual(rc, 1)
        self.assertIn("frontier-harness preflight failed", err.getvalue())
        self.assertIn("uv tool install harbor", err.getvalue())
        # A clean error, never a raw traceback.
        combined = out.getvalue() + err.getvalue()
        self.assertNotIn("Traceback", combined)
        # The failed run wrote nothing anywhere.
        _assert_dir_empty_or_absent(self, self.results_dir)
        _assert_dir_empty_or_absent(self, self.baselines_dir)
        _assert_dir_empty_or_absent(self, self.reports_dir)


# ---------------------------------------------------------------------------
# Area 5a: release.py helper functions (pure, no filesystem writes)
# ---------------------------------------------------------------------------


class TestReleaseHelpers(unittest.TestCase):
    def test_bump_semver_patch_minor_major_beta(self):
        current = RELEASE.parse_semver("1.2.3")
        self.assertEqual(RELEASE.bump_semver(current, "patch").tag, "v1.2.4")
        self.assertEqual(RELEASE.bump_semver(current, "minor").tag, "v1.3.0")
        self.assertEqual(RELEASE.bump_semver(current, "major").tag, "v2.0.0")
        self.assertEqual(RELEASE.bump_semver(current, "beta").tag, "v1.2.4-beta.1")
        # Patch on a prerelease promotes to the release.
        beta = RELEASE.parse_semver("1.2.4-beta.1")
        self.assertEqual(RELEASE.bump_semver(beta, "patch").tag, "v1.2.4")
        self.assertEqual(RELEASE.bump_semver(beta, "beta").tag, "v1.2.4-beta.2")

    def test_load_scorecard_rejects_bad_files(self):
        with tempfile.TemporaryDirectory(prefix="prb-release-") as tmp:
            missing = pathlib.Path(tmp) / "nope.json"
            with self.assertRaises(ValueError) as ctx:
                RELEASE.load_scorecard(missing)
            self.assertIn("not found", str(ctx.exception))

            bad = pathlib.Path(tmp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8", newline="\n")
            with self.assertRaises(ValueError) as ctx:
                RELEASE.load_scorecard(bad)
            self.assertIn("not valid JSON", str(ctx.exception))

            incomplete = pathlib.Path(tmp) / "partial.json"
            incomplete.write_text(
                json.dumps({"git_sha": HEAD_SHA}), encoding="utf-8", newline="\n"
            )
            with self.assertRaises(ValueError) as ctx:
                RELEASE.load_scorecard(incomplete)
            self.assertIn("missing required key", str(ctx.exception))

    def test_scorecard_matches_head_rules(self):
        self.assertTrue(RELEASE.scorecard_matches_head({"git_sha": HEAD_SHA}, HEAD_SHA))
        # Case-insensitive.
        self.assertTrue(
            RELEASE.scorecard_matches_head({"git_sha": HEAD_SHA.upper()}, HEAD_SHA)
        )
        # A >=7-char prefix of HEAD matches.
        self.assertTrue(
            RELEASE.scorecard_matches_head({"git_sha": HEAD_SHA[:7]}, HEAD_SHA)
        )
        self.assertFalse(
            RELEASE.scorecard_matches_head({"git_sha": STALE_SHA}, HEAD_SHA)
        )
        self.assertFalse(RELEASE.scorecard_matches_head({"git_sha": ""}, HEAD_SHA))
        # Dry runs never match, whatever the sha.
        self.assertFalse(
            RELEASE.scorecard_matches_head(
                {"git_sha": HEAD_SHA, "dry_run": True}, HEAD_SHA
            )
        )

    def test_scorecard_gate_passed_and_failure_lines(self):
        self.assertTrue(
            RELEASE.scorecard_gate_passed(
                {"baseline_diff": {"gate_passed": True, "gate_failures": []}}
            )
        )
        self.assertFalse(
            RELEASE.scorecard_gate_passed(
                {"baseline_diff": {"gate_passed": False, "gate_failures": ["x"]}}
            )
        )
        self.assertFalse(RELEASE.scorecard_gate_passed({}))
        self.assertEqual(
            RELEASE._gate_failure_lines(
                {"baseline_diff": {"gate_failures": ["a", "  ", 3]}}
            ),
            ["a", "3"],
        )
        self.assertEqual(RELEASE._gate_failure_lines({}), [])

    def test_format_benchmark_changelog_section_empty(self):
        self.assertEqual(RELEASE.format_benchmark_changelog_section(), "")
        self.assertEqual(RELEASE.format_benchmark_changelog_section(None), "")

    def test_format_benchmark_changelog_section_skip_reason(self):
        section = RELEASE.format_benchmark_changelog_section(
            skip_reason="docs-only hotfix"
        )
        self.assertIn("### Benchmark Verification", section)
        self.assertIn("**Bypassed** (`--skip-bench`): docs-only hotfix", section)

    def test_format_benchmark_changelog_section_scorecard(self):
        section = RELEASE.format_benchmark_changelog_section(_release_scorecard())
        self.assertIn("### Benchmark Verification", section)
        self.assertIn("- Suite: coder-eval", section)
        self.assertIn("- Model: local-basalt", section)
        self.assertIn("- Tasks passed: 100.0% (4/4)", section)
        self.assertIn("- Weighted score: 0.970", section)
        self.assertIn("- Cost per pass: $0.00", section)
        self.assertIn("- Median duration: 12.5s", section)
        self.assertIn(
            "- vs baseline v1.2.3: pass rate +0.0000, tokens x1.020", section
        )

    def test_format_benchmark_changelog_section_alias_vs_resolved(self):
        scorecard = _release_scorecard(model_alias="glm", resolved_model="glm-5")
        section = RELEASE.format_benchmark_changelog_section(scorecard)
        self.assertIn("- Model: glm (glm-5)", section)


# ---------------------------------------------------------------------------
# Area 5b: scripts/release.py gate integration (temp VERSION/CHANGELOG/results
# dirs; git tagging and the benchmark subprocess fully mocked)
# ---------------------------------------------------------------------------


class _ReleaseHarness(unittest.TestCase):
    """Drives RELEASE.main() against temp files, never the real repo files.

    ``read_version`` / ``write_version`` / ``prepend_changelog`` /
    ``find_passing_scorecard`` bind their paths as *default arguments* at def
    time, so patching the module constants alone would not redirect them:
    each one is wrapped to point at the temp fixture paths. ``CHANGELOG_PATH``
    is also patched directly because ``main`` reads the attribute at call
    time (``CHANGELOG_PATH.write_text(...)``).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="prb-release-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.version_path = self.root / "VERSION"
        self.version_path.write_text(
            RELEASE_BASE_VERSION + "\n", encoding="utf-8", newline="\n"
        )
        self.changelog_path = self.root / "CHANGELOG.md"
        self.changelog_path.write_text(
            ORIGINAL_CHANGELOG, encoding="utf-8", newline="\n"
        )
        self.results_dir = self.root / "results"
        self.commit_mock = mock.MagicMock()

    def _write_results_scorecard(self, name="20261219T000000Z-0123456-coder-eval.json",
                                 mutate=None, **overrides):
        self.results_dir.mkdir(parents=True, exist_ok=True)
        scorecard = _release_scorecard(**overrides)
        if mutate is not None:
            mutate(scorecard)
        path = self.results_dir / name
        path.write_text(
            json.dumps(scorecard, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        return path

    def _invoke(self, argv, *, bench_rc=0, bench_write=None):
        real_read_version = RELEASE.read_version
        real_write_version = RELEASE.write_version
        real_prepend_changelog = RELEASE.prepend_changelog
        real_find_passing_scorecard = RELEASE.find_passing_scorecard
        out, err = io.StringIO(), io.StringIO()
        bench_calls = []

        def bench_run(cmd, **kwargs):
            bench_calls.append((cmd, kwargs))
            if bench_write is not None:
                bench_write()
            return subprocess.CompletedProcess(cmd, bench_rc)

        with mock.patch.object(RELEASE, "VERSION_PATH", self.version_path), \
             mock.patch.object(RELEASE, "CHANGELOG_PATH", self.changelog_path), \
             mock.patch.object(RELEASE, "RESULTS_DIR", self.results_dir), \
             mock.patch.object(
                 RELEASE,
                 "read_version",
                 lambda path=None: real_read_version(self.version_path),
             ), \
             mock.patch.object(
                 RELEASE,
                 "write_version",
                 lambda version, path=None: real_write_version(
                     version, self.version_path
                 ),
             ), \
             mock.patch.object(
                 RELEASE,
                 "prepend_changelog",
                 lambda version, notes=None, path=None, release_date=None,
                        benchmark_section="": real_prepend_changelog(
                     version,
                     notes=notes,
                     path=self.changelog_path,
                     release_date=release_date,
                     benchmark_section=benchmark_section,
                 ),
             ), \
             mock.patch.object(
                 RELEASE,
                 "find_passing_scorecard",
                 lambda head_sha, *, report_path=None: (
                     real_find_passing_scorecard(
                         head_sha, report_path=report_path,
                         results_dir=self.results_dir,
                     )
                 ),
             ), \
             mock.patch.object(RELEASE, "get_head_sha", return_value=HEAD_SHA), \
             mock.patch.object(RELEASE, "_commit_and_tag", self.commit_mock), \
             mock.patch("subprocess.run", side_effect=bench_run), \
             contextlib.redirect_stdout(out), \
             contextlib.redirect_stderr(err):
            rc = RELEASE.main(argv)
        return {
            "rc": rc,
            "out": out.getvalue(),
            "err": err.getvalue(),
            "version": self.version_path.read_text(encoding="utf-8"),
            "changelog": self.changelog_path.read_text(encoding="utf-8"),
            "bench_calls": bench_calls,
        }

    def _assert_untouched(self, run):
        self.assertEqual(run["version"], RELEASE_BASE_VERSION + "\n")
        self.assertEqual(run["changelog"], ORIGINAL_CHANGELOG)
        self.commit_mock.assert_not_called()

    def _assert_tagged_bump(self, run):
        self.assertEqual(run["version"], RELEASE_NEXT_VERSION + "\n")
        changelog = run["changelog"]
        self.assertIn("## [1.2.4]", changelog)
        self.assertIn("### Benchmark Verification", changelog)
        self.assertIn("- Suite: coder-eval", changelog)
        self.assertIn("- Model: local-basalt", changelog)
        self.assertIn("- Tasks passed: 100.0% (4/4)", changelog)
        self.assertIn("- Weighted score: 0.970", changelog)
        self.assertIn("- Cost per pass: $0.00", changelog)
        self.assertIn("- Median duration: 12.5s", changelog)
        self.assertIn(
            "- vs baseline v1.2.3: pass rate +0.0000, tokens x1.020", changelog
        )
        # The new entry is prepended above the previous release.
        self.assertLess(changelog.index("## [1.2.4]"), changelog.index("## [1.2.2]"))
        self.assertIn("[release] Updated VERSION: 1.2.3 -> 1.2.4", run["out"])
        self.commit_mock.assert_called_once()
        call = self.commit_mock.call_args
        self.assertEqual(str(call.args[0]), "1.2.4")
        self.assertTrue(call.kwargs["create_tag"])
        self.assertFalse(call.kwargs["push"])


class TestReleaseGate(_ReleaseHarness):
    # ---- blocked cuts -----------------------------------------------------

    def test_missing_results_dir_blocks_tagged_cut(self):
        run = self._invoke(["--bump", "patch", "--tag"])
        self.assertEqual(run["rc"], 1)
        self.assertIn("Benchmark gate blocked", run["err"])
        self.assertIn("no benchmark results directory", run["err"])
        self._assert_untouched(run)

    def test_empty_results_dir_blocks_tagged_cut(self):
        self.results_dir.mkdir()
        run = self._invoke(["--bump", "patch", "--tag"])
        self.assertEqual(run["rc"], 1)
        self.assertIn("no passing benchmark scorecard found", run["err"])
        self.assertIn(HEAD_SHA, run["err"])
        self._assert_untouched(run)

    def test_stale_sha_scorecard_blocks_tagged_cut(self):
        self._write_results_scorecard(
            mutate=lambda scorecard: scorecard.update(git_sha=STALE_SHA)
        )
        run = self._invoke(["--bump", "patch", "--tag"])
        self.assertEqual(run["rc"], 1)
        self.assertIn("no passing benchmark scorecard found", run["err"])
        self._assert_untouched(run)

    def test_failing_gate_scorecard_blocks_tagged_cut(self):
        def fail_gate(scorecard):
            scorecard["baseline_diff"]["gate_passed"] = False
            scorecard["baseline_diff"]["gate_failures"] = [
                "pass_rate 0.5000 < min_pass_rate 0.8"
            ]

        self._write_results_scorecard(mutate=fail_gate)
        run = self._invoke(["--bump", "patch", "--tag"])
        self.assertEqual(run["rc"], 1)
        self.assertIn("failed the regression gate", run["err"])
        self.assertIn("pass_rate 0.5000 < min_pass_rate 0.8", run["err"])
        self._assert_untouched(run)

    def test_stale_report_via_bench_report_blocks(self):
        path = self._write_results_scorecard(
            mutate=lambda scorecard: scorecard.update(git_sha=STALE_SHA)
        )
        run = self._invoke(["--bump", "patch", "--tag", "--bench-report", str(path)])
        self.assertEqual(run["rc"], 1)
        self.assertIn("was recorded at", run["err"])
        self.assertIn("not HEAD", run["err"])
        self._assert_untouched(run)

    def test_dry_run_report_via_bench_report_blocks(self):
        path = self._write_results_scorecard(
            mutate=lambda scorecard: scorecard.update(dry_run=True)
        )
        run = self._invoke(["--bump", "patch", "--tag", "--bench-report", str(path)])
        self.assertEqual(run["rc"], 1)
        self.assertIn("dry-run scorecard", run["err"])
        self.assertIn("never satisfy the release gate", run["err"])
        self._assert_untouched(run)

    def test_missing_bench_report_blocks(self):
        missing = self.root / "no-such-report.json"
        run = self._invoke(["--bump", "patch", "--tag", "--bench-report", str(missing)])
        self.assertEqual(run["rc"], 1)
        self.assertIn("benchmark report not found", run["err"])
        self._assert_untouched(run)

    def test_require_bench_forces_the_gate_even_untagged(self):
        run = self._invoke(["--bump", "patch", "--require-bench"])
        self.assertEqual(run["rc"], 1)
        self.assertIn("Benchmark gate blocked", run["err"])
        self._assert_untouched(run)

    # ---- passing cuts ------------------------------------------------------

    def test_passing_scorecard_autodiscovered_bumps_and_tags(self):
        self._write_results_scorecard()
        run = self._invoke(["--bump", "patch", "--tag"])
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertIn("Created annotated tag v1.2.4", run["out"])
        self._assert_tagged_bump(run)

    def test_passing_scorecard_via_bench_report_bumps_and_tags(self):
        path = self._write_results_scorecard()
        run = self._invoke(["--bump", "patch", "--tag", "--bench-report", str(path)])
        self.assertEqual(run["rc"], 0, run["err"])
        self._assert_tagged_bump(run)

    def test_untagged_bump_skips_the_gate(self):
        # No --tag, no flags: the gate is not required and nothing is blocked.
        run = self._invoke(["--bump", "patch"])
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertEqual(run["version"], RELEASE_NEXT_VERSION + "\n")
        self.assertIn("## [1.2.4]", run["changelog"])
        self.assertNotIn("### Benchmark Verification", run["changelog"])
        self.commit_mock.assert_not_called()

    # ---- deliberate bypass --------------------------------------------------

    def test_skip_bench_without_reason_exits_one(self):
        run = self._invoke(["--bump", "patch", "--tag", "--skip-bench"])
        self.assertEqual(run["rc"], 1)
        self.assertIn(
            "--skip-bench requires a non-empty --skip-bench-reason", run["err"]
        )
        self._assert_untouched(run)

    def test_skip_bench_with_reason_records_bypass(self):
        run = self._invoke(
            [
                "--bump", "patch", "--tag",
                "--skip-bench", "--skip-bench-reason", "docs-only hotfix",
            ]
        )
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertEqual(run["version"], RELEASE_NEXT_VERSION + "\n")
        self.assertIn("### Benchmark Verification", run["changelog"])
        self.assertIn("**Bypassed** (`--skip-bench`): docs-only hotfix", run["changelog"])
        self.assertNotIn("Tasks passed:", run["changelog"])
        self.commit_mock.assert_called_once()

    # ---- dry runs ------------------------------------------------------------

    def test_dry_run_without_tag_writes_nothing(self):
        run = self._invoke(["--bump", "patch", "--dry-run"])
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertIn("[release] Dry run: 1.2.3 -> 1.2.4 (tag v1.2.4)", run["out"])
        self.assertIn("[release] Changelog entry preview:", run["out"])
        self._assert_untouched(run)

    def test_dry_run_with_tag_previews_without_writing(self):
        # A dry run never executes the benchmark nor enforces the gate, even
        # though the real cut would require one.
        run = self._invoke(["--bump", "patch", "--tag", "--dry-run"])
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertIn(
            "[release] Would commit VERSION & CHANGELOG.md and create annotated tag v1.2.4",
            run["out"],
        )
        self.assertEqual(run["bench_calls"], [])
        self._assert_untouched(run)

    # ---- --run-bench ----------------------------------------------------------

    def test_run_bench_success_invokes_benchmark_and_gates(self):
        def bench_write():
            self._write_results_scorecard()

        run = self._invoke(
            ["--bump", "patch", "--tag", "--run-bench", "coder-eval"],
            bench_rc=0,
            bench_write=bench_write,
        )
        self.assertEqual(run["rc"], 0, run["err"])
        self.assertIn("Running benchmark suite 'coder-eval'", run["out"])
        (cmd, kwargs), = run["bench_calls"]
        self.assertEqual(
            cmd,
            [sys.executable, str(RELEASE.BENCHMARK_SCRIPT), "--suite", "coder-eval"],
        )
        self.assertEqual(kwargs.get("cwd"), str(RELEASE.REPO_DIR))
        self._assert_tagged_bump(run)

    def test_run_bench_failure_blocks_release(self):
        run = self._invoke(
            ["--bump", "patch", "--tag", "--run-bench", "coder-eval"], bench_rc=1
        )
        self.assertEqual(run["rc"], 1)
        self.assertIn("benchmark suite 'coder-eval' failed (exit 1)", run["err"])
        self.assertIn("release blocked", run["err"])
        self.assertEqual(len(run["bench_calls"]), 1)
        self._assert_untouched(run)


if __name__ == "__main__":
    unittest.main()