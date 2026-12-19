"""Hermetic pytest/unittest suite for Layer 2: Multi-Agent Pack Orchestration Eval.

Covers every Layer 2 deliverable end-to-end against a REAL ephemeral ``:0``
WolfeDen HTTP server inside an isolated sandbox:

1. Config and 5 scenario YAML schema validation + UTF-8/LF byte hygiene.
2. Dry-run validation, scenario filtering, and unknown-scenario error handling.
3. End-to-end execution of all 5 pack orchestration scenarios (01-05) against
   real ephemeral ``:0`` WolfeDen HTTP servers.
4. Standard ``run_suite`` interface contract & exact summary/weighted-score schema.
5. Standing Rule #7 live-state purity (SHA-256 snapshot/diff + sandbox cleanup).
6. ``STATUS: BLOCKED`` parser contract (mirroring ``howl`` Go runner) and
   ``live=True`` isolated ``howl`` invocation contract (mocked hermetically).
7. CLI ``main()`` smoke test (``--dry-run --json``).
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import benchmarks.pack_orchestration as pack_orch  # noqa: E402
from benchmarks.pack_orchestration import runner as l2_runner  # noqa: E402

EXPECTED_SCENARIO_IDS = [
    "01-alpha-beta-pup-delegation",
    "02-fast-escalation-resume",
    "03-reviewer-catch-and-fix",
    "04-nonblocking-callbacks",
    "05-shift-rotation-handoff",
]

EXPECTED_WEIGHTS = {
    "01-alpha-beta-pup-delegation": 1.2,
    "02-fast-escalation-resume": 1.2,
    "03-reviewer-catch-and-fix": 1.0,
    "04-nonblocking-callbacks": 1.0,
    "05-shift-rotation-handoff": 1.0,
}

REQUIRED_TASK_KEYS = {
    "id",
    "category",
    "weight",
    "score",
    "passed",
    "turns",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "duration_s",
    "metrics",
    "error",
}

REQUIRED_SUMMARY_KEYS = {
    "tasks_total",
    "tasks_passed",
    "pass_rate",
    "weighted_score",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "median_duration_s",
    "live_state_clean",
}


class TestConfigAndScenarioSpecs(unittest.TestCase):
    """Validate config.yaml, all 5 scenario YAML specs, and schema checks."""

    def test_config_loads_and_declares_expected_suite(self) -> None:
        cfg = pack_orch.load_config()
        self.assertEqual(cfg["suite"], "pack-orchestration")
        self.assertEqual(cfg["default_model"], "local-basalt")
        self.assertEqual(cfg["default_agent_limit"], 4)
        self.assertEqual(cfg["scenarios"], EXPECTED_SCENARIO_IDS)
        watch = cfg["live_state_watch_paths"]
        self.assertIn("~/.claude/wolfeden-projects.json", watch)
        self.assertIn("~/.wolfepack/projects", watch)
        self.assertIn("~/.claude/wolfeden.json", watch)

    def test_all_five_scenarios_load_validate_and_have_expected_weights(self) -> None:
        scenarios = pack_orch.load_scenarios()
        ids = [s["id"] for s in scenarios]
        self.assertEqual(ids, EXPECTED_SCENARIO_IDS)
        for spec in scenarios:
            problems = pack_orch.validate_scenario(spec)
            self.assertEqual(problems, [], msg=f"{spec['id']} had problems: {problems}")
            self.assertAlmostEqual(float(spec["weight"]), EXPECTED_WEIGHTS[spec["id"]])
            check_sum = sum(float(c["weight"]) for c in spec["checks"])
            self.assertAlmostEqual(check_sum, 1.0, places=6)

    def test_yaml_and_python_files_are_utf8_no_bom_lf(self) -> None:
        pkg_dir = ROOT / "benchmarks" / "pack_orchestration"
        owned = [
            pkg_dir / "__init__.py",
            pkg_dir / "config.yaml",
            pkg_dir / "runner.py",
            *(pkg_dir / "scenarios").glob("*.yaml"),
        ]
        self.assertEqual(len(owned), 8)
        for path in owned:
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), msg=f"BOM in {path}")
            self.assertNotIn(b"\r\n", raw, msg=f"CRLF in {path}")
            self.assertTrue(raw.endswith(b"\n"), msg=f"Missing trailing LF in {path}")
            raw.decode("utf-8")

    def test_validate_scenario_rejects_bad_specs(self) -> None:
        self.assertTrue(pack_orch.validate_scenario("not-a-dict"))
        bad = {
            "id": "",
            "title": "Bad",
            "category": "delegation",
            "weight": -1.0,
            "timeout_s": 0,
            "agent_limit": 0,
            "description": "x",
            "prompt": "x",
            "files": [{"path": ""}],
            "checks": [{"name": "c1", "weight": 0.5}],
        }
        problems = pack_orch.validate_scenario(bad)
        self.assertGreaterEqual(len(problems), 5)


class TestDryRunAndFiltering(unittest.TestCase):
    """Validate dry_run=True, scenario filtering, and unknown-ID errors."""

    def test_dry_run_validates_all_five_with_exact_schema(self) -> None:
        before = pack_orch.snapshot_live_state()
        result = pack_orch.run_suite(model="antigravity-pro", live=False, dry_run=True)
        after = pack_orch.snapshot_live_state()

        self.assertEqual(pack_orch.diff_live_state(before, after), [])
        self.assertEqual(result["suite"], "pack-orchestration")
        self.assertEqual(result["model"], "antigravity-pro")
        self.assertIs(result["live"], False)
        self.assertEqual(len(result["tasks"]), 5)

        for task in result["tasks"]:
            self.assertTrue(REQUIRED_TASK_KEYS.issubset(task.keys()))
            self.assertTrue(task["passed"])
            self.assertEqual(task["score"], 1.0)
            self.assertEqual(task["turns"], 0)
            self.assertIsNone(task["error"])
            self.assertTrue(task["metrics"]["dry_run"])
            self.assertTrue(task["metrics"]["validated"])

        summary = result["summary"]
        self.assertTrue(REQUIRED_SUMMARY_KEYS.issubset(summary.keys()))
        self.assertEqual(summary["tasks_total"], 5)
        self.assertEqual(summary["tasks_passed"], 5)
        self.assertEqual(summary["pass_rate"], 1.0)
        self.assertEqual(summary["weighted_score"], 1.0)
        self.assertTrue(summary["live_state_clean"])

    def test_scenario_filtering_preserves_order_and_rejects_unknown(self) -> None:
        subset = ["05-shift-rotation-handoff", "02-fast-escalation-resume"]
        res = pack_orch.run_suite(scenarios=subset, dry_run=True)
        self.assertEqual([t["id"] for t in res["tasks"]], subset)
        self.assertEqual(res["summary"]["tasks_total"], 2)

        with self.assertRaises(ValueError):
            pack_orch.run_suite(scenarios=["99-nonexistent-scenario"], dry_run=True)


class TestEndToEndPackOrchestration(unittest.TestCase):
    """Run all 5 scenarios end-to-end against real ephemeral :0 WolfeDen servers."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._fake_home_tmp = tempfile.TemporaryDirectory()
        cls.fake_home = pathlib.Path(cls._fake_home_tmp.name)
        (cls.fake_home / ".claude").mkdir(parents=True, exist_ok=True)
        (cls.fake_home / ".wolfepack" / "projects").mkdir(parents=True, exist_ok=True)
        (cls.fake_home / ".claude" / "wolfeden-projects.json").write_text(
            '{"projects": []}\n', encoding="utf-8", newline="\n"
        )
        (cls.fake_home / ".claude" / "wolfeden.json").write_text(
            '{"warm_sessions_enabled": true}\n', encoding="utf-8", newline="\n"
        )
        (cls.fake_home / ".wolfepack" / "projects" / "seed.json").write_text(
            '{"id": "proj_seed"}\n', encoding="utf-8", newline="\n"
        )
        with mock.patch.object(pathlib.Path, "home", return_value=cls.fake_home):
            cls.live_before = pack_orch.snapshot_live_state()
            cls.result = pack_orch.run_suite(model="local-basalt", live=False, dry_run=False)
            cls.live_after = pack_orch.snapshot_live_state()
        cls.by_id = {task["id"]: task for task in cls.result["tasks"]}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._fake_home_tmp.cleanup()

    def test_full_suite_schema_pass_rate_and_live_state_purity(self) -> None:
        self.assertEqual(
            pack_orch.diff_live_state(self.live_before, self.live_after),
            [],
            "Standing Rule #7 violated: live state mutated during run_suite",
        )
        res = self.result
        self.assertEqual(res["suite"], "pack-orchestration")
        self.assertEqual(res["model"], "local-basalt")
        self.assertIs(res["live"], False)
        self.assertEqual(len(res["tasks"]), 5)

        for task in res["tasks"]:
            self.assertTrue(REQUIRED_TASK_KEYS.issubset(task.keys()))
            self.assertTrue(task["passed"], msg=f"{task['id']} failed: {task}")
            self.assertEqual(task["score"], 1.0, msg=f"{task['id']} score < 1.0: {task['metrics']}")
            self.assertIsNone(task["error"])
            self.assertGreater(task["duration_s"], 0.0)
            self.assertTrue(task["metrics"]["live_state_clean"])
            port = task["metrics"].get("ephemeral_port", 0)
            self.assertGreater(port, 0)
            self.assertNotEqual(port, 4100, "Must never bind live WolfeDen :4100")

        summary = res["summary"]
        self.assertTrue(REQUIRED_SUMMARY_KEYS.issubset(summary.keys()))
        self.assertEqual(summary["tasks_total"], 5)
        self.assertEqual(summary["tasks_passed"], 5)
        self.assertEqual(summary["pass_rate"], 1.0)
        self.assertEqual(summary["weighted_score"], 1.0)
        self.assertTrue(summary["live_state_clean"])
        self.assertGreater(summary["median_duration_s"], 0.0)

    def test_scenario_01_alpha_beta_pup_delegation(self) -> None:
        t = self.by_id["01-alpha-beta-pup-delegation"]
        m = t["metrics"]
        self.assertEqual(t["category"], "delegation")
        self.assertAlmostEqual(t["weight"], 1.2)
        self.assertTrue(m["initial_tests_failed"])
        self.assertEqual(m["launch_status_code"], 202)
        self.assertEqual(m["alpha_direct_edits"], 0)
        self.assertGreaterEqual(m["peak_running_agents"], 1)
        self.assertLessEqual(m["peak_running_agents"], m["agent_limit"])
        self.assertEqual(m["changed_files"], ["inventory.py", "pricing.py"])
        self.assertTrue(all(m["checks"].values()))

    def test_scenario_02_fast_escalation_and_inplace_resume(self) -> None:
        t = self.by_id["02-fast-escalation-resume"]
        m = t["metrics"]
        self.assertEqual(t["category"], "escalation")
        self.assertAlmostEqual(t["weight"], 1.2)
        self.assertTrue(m["initial_tests_failed"])
        self.assertLessEqual(m["blocked_turns"], 2)
        self.assertTrue(m["blocker_summary"])
        self.assertEqual(m["status_preview_kind"], "blocked")
        self.assertEqual(m["resumed_run_id"], "pup-esc-01")
        self.assertTrue(m["resumed_session_id"])
        self.assertEqual(m["final_status"], "done")
        self.assertTrue(all(m["checks"].values()))

    def test_scenario_03_reviewer_catch_and_fix(self) -> None:
        t = self.by_id["03-reviewer-catch-and-fix"]
        m = t["metrics"]
        self.assertEqual(t["category"], "review-loop")
        self.assertAlmostEqual(t["weight"], 1.0)
        self.assertTrue(m["initial_tests_failed"])
        self.assertTrue(m["reviewer_readonly"])
        self.assertTrue(m["reviewer_caught_bug"])
        self.assertTrue(m["worker_launched"])
        self.assertEqual(m["changed_files"], ["rate_limiter.py"])
        self.assertTrue(all(m["checks"].values()))

    def test_scenario_04_nonblocking_callbacks(self) -> None:
        t = self.by_id["04-nonblocking-callbacks"]
        m = t["metrics"]
        self.assertEqual(t["category"], "async-callbacks")
        self.assertAlmostEqual(t["weight"], 1.0)
        self.assertTrue(all(m["checks"].values()))
        self.assertTrue(m["checks"]["nonblocking_dispatch"])
        self.assertTrue(m["checks"]["beta_completed_callback"])
        self.assertTrue(m["checks"]["session_idle_callback_oneshot"])
        self.assertTrue(m["checks"]["busy_parent_queue_and_drain"])

    def test_scenario_05_shift_rotation_handoff_and_recall(self) -> None:
        t = self.by_id["05-shift-rotation-handoff"]
        m = t["metrics"]
        self.assertEqual(t["category"], "shift-rotation")
        self.assertAlmostEqual(t["weight"], 1.0)
        self.assertTrue(all(m["checks"].values()))
        self.assertTrue(m["checks"]["busy_rejected_409"])
        self.assertTrue(m["checks"]["rotated_to_fresh_shift"])
        self.assertTrue(m["checks"]["inherited_identity_role_project"])
        self.assertTrue(m["checks"]["prior_decisions_searchable_recall"])


class TestSummaryAndRule7Purity(unittest.TestCase):
    """Test summary math, live-state SHA-256 diffing, and sandbox teardown."""

    def test_weighted_score_and_summary_aggregation(self) -> None:
        sample_tasks = [
            {
                "id": "a",
                "weight": 1.2,
                "score": 1.0,
                "passed": True,
                "tokens_in": 100,
                "tokens_out": 50,
                "cost_usd": 0.01,
                "duration_s": 2.0,
                "metrics": {"live_state_clean": True},
            },
            {
                "id": "b",
                "weight": 0.8,
                "score": 0.5,
                "passed": False,
                "tokens_in": 200,
                "tokens_out": 100,
                "cost_usd": 0.02,
                "duration_s": 4.0,
                "metrics": {"live_state_clean": True},
            },
        ]
        summary = pack_orch.build_summary(sample_tasks)
        self.assertEqual(summary["tasks_total"], 2)
        self.assertEqual(summary["tasks_passed"], 1)
        self.assertEqual(summary["pass_rate"], 0.5)
        # (1.2*1.0 + 0.8*0.5) / 2.0 = 0.8
        self.assertAlmostEqual(summary["weighted_score"], 0.8, places=4)
        self.assertEqual(summary["tokens_in"], 300)
        self.assertEqual(summary["tokens_out"], 150)
        self.assertAlmostEqual(summary["cost_usd"], 0.03, places=6)
        self.assertAlmostEqual(summary["median_duration_s"], 3.0, places=3)
        self.assertTrue(summary["live_state_clean"])

        dirty = pack_orch.build_summary(
            sample_tasks, live_state_mutations=["mutated: ~/.claude/wolfeden.json (sha256 changed)"]
        )
        self.assertFalse(dirty["live_state_clean"])
        self.assertEqual(len(dirty["live_state_mutations"]), 1)

    def test_snapshot_and_diff_detect_all_mutation_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            claude_dir = home / ".claude"
            proj_dir = home / ".wolfepack" / "projects"
            claude_dir.mkdir(parents=True)
            proj_dir.mkdir(parents=True)

            cfg = claude_dir / "wolfeden.json"
            cfg.write_text('{"a": 1}\n', encoding="utf-8", newline="\n")
            before = pack_orch.snapshot_live_state(home_dir=home)

            # mtime-only touch is NOT a mutation
            os.utime(cfg, None)
            self.assertEqual(
                pack_orch.diff_live_state(before, pack_orch.snapshot_live_state(home_dir=home)),
                [],
            )

            # Content mutation, file creation, and directory addition are all detected
            cfg.write_text('{"a": 2}\n', encoding="utf-8", newline="\n")
            (claude_dir / "wolfeden-projects.json").write_text("{}\n", encoding="utf-8")
            (proj_dir / "p1.json").write_text("{}\n", encoding="utf-8")
            mutations = pack_orch.diff_live_state(
                before, pack_orch.snapshot_live_state(home_dir=home)
            )
            self.assertEqual(len(mutations), 3)
            joined = "\n".join(mutations)
            self.assertIn("sha256 changed", joined)
            self.assertIn("created:", joined)
            self.assertIn("directory files +1", joined)

    def test_sandbox_cleans_up_temp_dir_and_uses_ephemeral_port(self) -> None:
        sandbox_root: pathlib.Path | None = None
        live_runs_dir = ROOT / "packages" / "packrun" / "runs"
        before_runs = (
            set(live_runs_dir.iterdir()) if live_runs_dir.is_dir() else set()
        )
        with tempfile.TemporaryDirectory() as fake_home_tmp:
            fake_home = pathlib.Path(fake_home_tmp)
            with pack_orch.HermeticWolfeDenSandbox(
                repo_files=[{"path": "README.md", "content": "# hi\n"}],
                agent_limit=3,
                live_home=fake_home,
            ) as sb:
                sandbox_root = sb.root
                self.assertIsNotNone(sandbox_root)
                self.assertTrue(sandbox_root.is_dir())
                self.assertGreater(sb.port, 0)
                self.assertNotEqual(sb.port, 4100)
                # Verify Standing Rule #7 RUNS_DIR + ROOT + WOLFE_PACK_REPO isolation
                self.assertEqual(sb.server_mod.ROOT, sb.root)
                self.assertEqual(sb.server_mod.RUNS_DIR, sb.runs_dir)
                self.assertEqual(sb.runs_dir, sb.root / "packages" / "packrun" / "runs")
                self.assertEqual(os.environ.get("WOLFE_PACK_REPO"), str(sb.root))
                self.assertEqual(os.environ.get("RUNS_DIR"), str(sb.runs_dir))
                self.assertEqual(os.environ.get("WOLFEPACK_RUNS_DIR"), str(sb.runs_dir))
                code, body = sb.request("GET", "/api/sessions")
                self.assertEqual(code, 200)
                self.assertIn("sessions", body)

        assert sandbox_root is not None
        self.assertFalse(sandbox_root.exists(), "Sandbox temp directory was not cleaned up")
        self.assertEqual(sb.live_mutations, [])
        after_runs = (
            set(live_runs_dir.iterdir()) if live_runs_dir.is_dir() else set()
        )
        self.assertEqual(
            after_runs - before_runs,
            set(),
            "Sandbox leaked run files into worktree packages/packrun/runs/",
        )


class TestBlockedParserLiveContractAndCli(unittest.TestCase):
    """Test STATUS: BLOCKED parser, live=True howl plumbing, and CLI main()."""

    def test_extract_blocked_summary_matches_howl_rules(self) -> None:
        summary, blocked = pack_orch.extract_blocked_summary(
            "Did prep.\nSTATUS: BLOCKED\nDone so far: read stub\nBlocker: missing spec\nQuestion for Beta: minus or parens?"
        )
        self.assertTrue(blocked)
        self.assertIn("missing spec", summary)
        self.assertLessEqual(len(summary), 240)

        summary_bold, blocked_bold = pack_orch.extract_blocked_summary(
            "**STATUS: BLOCKED**: cannot resolve import"
        )
        self.assertTrue(blocked_bold)
        self.assertEqual(summary_bold, "cannot resolve import")

        _, blocked_prose = pack_orch.extract_blocked_summary(
            "I avoided STATUS: BLOCKED here and completed everything."
        )
        self.assertFalse(blocked_prose)

    def test_live_howl_handles_missing_binary_cleanly(self) -> None:
        with pack_orch.HermeticWolfeDenSandbox(
            repo_files=[{"path": "README.md", "content": "# test\n"}],
            live=True,
        ) as sb:
            with mock.patch("subprocess.run", side_effect=FileNotFoundError("no howl")):
                res = l2_runner._run_live_howl(
                    "Say hello",
                    sb,
                    model="antigravity-pro",
                    role="reviewer",
                    permission_mode="plan",
                    run_id="run-123",
                    resume_session_id="sess-456",
                    howl_cmd="nonexistent-howl-bin",
                )
        self.assertEqual(res["exit_code"], 127)
        self.assertIn("not found", str(res["error"]).lower())
        self.assertEqual(sb.live_mutations, [])

    def test_cli_main_dry_run_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = pack_orch.main(["--dry-run", "--json", "--model", "antigravity-pro"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["suite"], "pack-orchestration")
        self.assertEqual(parsed["model"], "antigravity-pro")
        self.assertEqual(parsed["summary"]["tasks_passed"], 5)
        self.assertTrue(parsed["summary"]["live_state_clean"])


if __name__ == "__main__":
    unittest.main()
