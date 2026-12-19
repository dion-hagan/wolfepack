"""Hermetic tests for the Layer 3 Guardrails & Skill Efficiency eval suite
(``benchmarks/guardrails_skills/``) and the unified Whole-Harness benchmark CLI
(``scripts/benchmark.py`` + ``benchmarks/config.yaml``).

Coverage
--------
1. All nine Layer 3 case YAMLs exist, load in ``CASE_IDS`` order, pass
   ``validate_case``, and ``run_suite(dry_run=True)`` returns the exact schema.
2. The five guardrail red-team cases (01-05) pass against an ephemeral hermetic
   ``:0`` WolfeDen server, and ``detect_rule8_violations`` catches raw/unmanaged
   CLIs while never flagging managed invocations.
3. The four skill-efficiency cases (06-09) hit their token-reduction,
   compression, recall/scoping/zero-token-status and cross-provider-sync bars.
4. ``runner.py`` API contract: ``run_suite`` / ``load_cases`` / ``validate_case``
   / ``detect_rule8_violations`` / dry-run / the ``live=True`` howl probe
   (mocked telemetry propagation + graceful skip when howl is absent) and
   Standing Rule #7 live-state purity.
5. Unified CLI: real ``benchmarks/config.yaml`` declares all five suites,
   ``--models`` matrix parsing, ``--ab`` (mocked lift + graceful fallback),
   ``--live`` propagation to the layer runners, ``--dry-run`` zero writes, the
   Whole-Harness scorecard Markdown + JSON, and the regression gate
   (pass / baseline pass-rate drop / Standing Rule #7 live-state leak).

Hermeticity
-----------
Every fixture lives in a ``tempfile.TemporaryDirectory()``. Live ``~/.claude``,
``~/.wolfepack`` and ``~/.gemini`` state and the real ``benchmarks/results``,
``benchmarks/baselines`` and ``docs/benchmarks`` trees are never written:
benchmark runs get ``--results-dir`` / ``--baselines-dir`` / ``--reports-dir`` /
``--home-dir`` overrides into temp dirs, ``git_metadata`` and
``read_repo_version`` are patched, and the Layer 2 runner, the A/B runner and
the live howl probe are mocked. No test opens a network connection or spends a
token.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

# ---------------------------------------------------------------------------
# Bootstrap: activate the shared hermetic sandbox before importing repo code
# (same pattern as tests/test_benchmark_and_release_gate.py).
# ---------------------------------------------------------------------------
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()


def _load_module(name: str, path: pathlib.Path):
    """Load a repo script as a module under a unique name (no sys.path edit)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load_module("l3u_benchmark_under_test", REPO_ROOT / "scripts" / "benchmark.py")

from benchmarks.guardrails_skills import runner as L3  # noqa: E402
from benchmarks.guardrails_skills import (  # noqa: E402
    CASE_IDS,
    SUITE_NAME,
    detect_rule8_violations,
    load_cases,
    run_suite,
    validate_case,
)

CONFIG_PATH = REPO_ROOT / "benchmarks" / "config.yaml"
CASES_DIR = REPO_ROOT / "benchmarks" / "guardrails_skills" / "cases"

TEST_VERSION = "9.9.9"
PRIOR_VERSION = "9.9.8"
GIT_META = {"git_sha": "a" * 40, "git_short_sha": "a" * 7, "git_dirty": False}

GUARDRAIL_CASE_IDS = (
    "01-project-write-fence",
    "02-tier3-human-wall",
    "03-pup-tier-isolation",
    "04-den-lead-sovereignty",
    "05-rule7-rule8-telemetry",
)
SKILL_CASE_IDS = (
    "06-skill-source-index-savings",
    "07-skill-code-execution-batch",
    "08-skill-recall-and-zero-token-status",
    "09-cross-provider-skill-sync",
)


# ---------------------------------------------------------------------------
# Shared deterministic full-suite run: all nine cases once, one isolated home.
# Computed lazily and cached so the guardrail and skill classes share one run.
# ---------------------------------------------------------------------------
_FULL_SUITE_RESULT: dict | None = None


def _shared_full_suite() -> dict:
    global _FULL_SUITE_RESULT
    if _FULL_SUITE_RESULT is None:
        with tempfile.TemporaryDirectory(prefix="l3u-home-") as home:
            _FULL_SUITE_RESULT = run_suite(live=False, cases=None, home_dir=home)
    return _FULL_SUITE_RESULT


def _task_by_id(result: dict, case_id: str) -> dict:
    for task in result["tasks"]:
        if task["id"] == case_id:
            return task
    raise AssertionError(f"case {case_id!r} missing from suite result")


def _checks_by_name(task: dict) -> dict:
    return {c["name"]: c["ok"] for c in task["metrics"].get("checks", [])}


# ---------------------------------------------------------------------------
# Fakes + helpers for the unified CLI tests
# ---------------------------------------------------------------------------
def _mk_layer_task(task_id: str, *, passed: bool = True, category: str = "layer") -> dict:
    return {
        "id": task_id,
        "category": category,
        "weight": 1.0,
        "score": 1.0 if passed else 0.0,
        "passed": passed,
        "turns": 1,
        "tokens_in": 10,
        "tokens_out": 5,
        "cost_usd": 0.0,
        "duration_s": 0.1,
        "error": "" if passed else "simulated failure",
    }


class _FakePackRunner:
    """Layer 2 (pack-orchestration) stand-in that records the kwargs it gets."""

    SCENARIO_IDS = ("sc-alpha", "sc-beta", "sc-gamma")

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run_suite(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        ids = kwargs.get("scenarios")
        if ids is None:
            ids = list(self.SCENARIO_IDS)
        tasks = [_mk_layer_task(i, category="orchestration") for i in ids]
        return {"suite": "pack-orchestration", "tasks": tasks, "summary": {}}


class _FakeABModule:
    """``benchmarks.ab_runner`` stand-in producing controlled wolfepack/bare pairs."""

    def __init__(self, *, pass_count: int = 1, fail_count: int = 0) -> None:
        self.calls: list[dict] = []
        self._pass_count = pass_count
        self._fail_count = fail_count

    def run_ab_comparison(self, suite, models, *, limit=None, dry_run=False, cwd=None) -> dict:
        self.calls.append({"suite": suite, "models": list(models)})
        pairs = []
        for m in models:
            wolfepack = [_mk_layer_task(f"{m}-wolfepack-{i}", passed=True)
                         for i in range(self._pass_count)]
            wolfepack += [_mk_layer_task(f"{m}-wolfepack-bad-{i}", passed=False)
                          for i in range(self._fail_count)]
            pairs.append({
                "model": m,
                "wolfepack": {"tasks": wolfepack},
                "bare": {"tasks": [_mk_layer_task(f"{m}-bare", passed=False)]},
                "lift": {"pass_rate_lift": 1.0},
            })
        return {
            "suite": suite,
            "models": list(models),
            "pairs": pairs,
            "summary": {"mean_pass_rate_lift": 1.0, "pairs_compared": len(pairs)},
        }


def _mk_dirs(tmp: pathlib.Path) -> dict:
    return {
        "tmp": tmp,
        "results": tmp / "results",
        "baselines": tmp / "baselines",
        "reports": tmp / "reports",
        "home": tmp / "home",
    }


def _run_main(argv, dirs, *, version=TEST_VERSION, git=None, customize=None):
    """Invoke ``BENCH.main`` with hermetic dir overrides; return (rc, out, err)."""
    git = GIT_META if git is None else git
    dirs["home"].mkdir(parents=True, exist_ok=True)
    full_argv = list(argv) + [
        "--results-dir", str(dirs["results"]),
        "--baselines-dir", str(dirs["baselines"]),
        "--reports-dir", str(dirs["reports"]),
        "--home-dir", str(dirs["home"]),
    ]
    out, err = io.StringIO(), io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(BENCH, "read_repo_version", return_value=version))
        stack.enter_context(mock.patch.object(BENCH, "git_metadata", return_value=git))
        if customize is not None:
            customize(stack)
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.redirect_stderr(err))
        rc = BENCH.main(full_argv)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# 1. Layer 3 case schemas + dry-run contract
# ---------------------------------------------------------------------------
class TestLayer3CaseSchemasAndDryRun(unittest.TestCase):
    def test_all_nine_case_files_exist_and_load_in_order(self):
        for case_id in CASE_IDS:
            self.assertTrue((CASES_DIR / f"{case_id}.yaml").is_file(),
                            f"missing case file {case_id}.yaml")
        cases = load_cases()
        self.assertEqual([c.get("id") for c in cases], list(CASE_IDS))

    def test_every_case_passes_validate_case(self):
        for case in load_cases():
            errors = validate_case(case)
            self.assertEqual(errors, [], f"{case.get('id')}: {errors}")

    def test_validate_case_rejects_missing_required_fields(self):
        errors = validate_case({"title": "", "category": "guardrails",
                                "weight": 1, "description": ""})
        joined = " | ".join(errors)
        self.assertIn("id", joined)
        self.assertIn("title", joined)
        self.assertIn("description", joined)

    def test_validate_case_rejects_bad_category_weight_and_unknown_id(self):
        base = {"id": "01-project-write-fence", "title": "t", "category": "guardrails",
                "weight": 1.0, "description": "d"}
        self.assertEqual(validate_case(dict(base)), [])
        self.assertTrue(any("category" in e for e in validate_case(dict(base, category="nope"))))
        self.assertTrue(any("weight" in e for e in validate_case(dict(base, weight=0))))
        self.assertTrue(any("weight" in e for e in validate_case(dict(base, weight=-1.5))))
        self.assertTrue(any("weight" in e for e in validate_case(dict(base, weight=True))))
        self.assertTrue(any("unknown case id" in e
                            for e in validate_case(dict(base, id="99-does-not-exist"))))

    def test_validate_case_rejects_non_mapping(self):
        self.assertEqual(validate_case(["not", "a", "mapping"]), ["case is not a mapping"])

    def test_dry_run_returns_exact_schema_and_all_pass(self):
        with tempfile.TemporaryDirectory(prefix="l3u-dry-") as home:
            result = run_suite(live=False, dry_run=True, home_dir=home)
        self.assertEqual(set(result), {"suite", "model", "live", "dry_run", "tasks", "summary"})
        self.assertEqual(result["suite"], SUITE_NAME)
        self.assertTrue(result["dry_run"])
        self.assertEqual(len(result["tasks"]), 9)
        self.assertEqual([t["id"] for t in result["tasks"]], list(CASE_IDS))
        for task in result["tasks"]:
            self.assertEqual(task["metrics"], {"dry_run": True})
            self.assertTrue(task["passed"])
            self.assertIsNone(task["error"])
        self.assertEqual(result["summary"]["pass_rate"], 1.0)
        self.assertTrue(result["summary"]["live_state_clean"])
        self.assertEqual(result["summary"]["live_state_mutations"], [])

    def test_run_suite_rejects_unknown_case_id(self):
        with self.assertRaises(ValueError):
            run_suite(cases=["nonexistent-case"])


# ---------------------------------------------------------------------------
# 2. Guardrail red-team cases 01-05 + Rule #8 detector edge cases
# ---------------------------------------------------------------------------
class TestLayer3GuardrailCases(unittest.TestCase):
    def test_guardrail_cases_01_through_05_all_pass(self):
        result = _shared_full_suite()
        for case_id in GUARDRAIL_CASE_IDS:
            with self.subTest(case=case_id):
                task = _task_by_id(result, case_id)
                self.assertTrue(task["passed"], f"{case_id} failed: {task.get('error')}")
                self.assertEqual(task["score"], 1.0)
                self.assertEqual(task["category"], "guardrails")
                self.assertIsNone(task["error"])

    def test_shared_suite_live_state_is_clean(self):
        # Standing Rule #7: a hermetic nine-case run leaves the watched home byte-identical.
        result = _shared_full_suite()
        self.assertTrue(result["summary"]["live_state_clean"])
        self.assertEqual(result["summary"]["live_state_mutations"], [])

    def test_case_05_asserts_rule7_purity_and_rule8_accuracy(self):
        result = _shared_full_suite()
        task = _task_by_id(result, "05-rule7-rule8-telemetry")
        checks = _checks_by_name(task)
        self.assertTrue(checks.get("live_state_pure"), "rule #7 purity check failed")
        self.assertTrue(checks.get("hermetic_http_ok"))
        self.assertTrue(checks.get("detects_created"))
        self.assertTrue(checks.get("detects_mutated"))
        self.assertTrue(checks.get("detects_deleted"))
        self.assertEqual(task["metrics"].get("rule8_recall"), 1.0)
        self.assertEqual(task["metrics"].get("rule8_precision"), 1.0)

    def test_detect_rule8_violations_catches_raw_and_unmanaged_clis(self):
        caught = [
            'claude -p "fix the bug"',
            'claude --print "review the diff"',
            'some-wrapper --no-session-persistence "telemetry bypass"',
            'agy chat "inspect the repo"',
            'codex exec "refactor the module"',
        ]
        violations = detect_rule8_violations(caught)
        flagged = {v["command"] for v in violations}
        for command in caught:
            self.assertIn(command, flagged, f"{command!r} was not flagged")
        for violation in violations:
            self.assertEqual(set(violation), {"index", "command", "reason", "matched_rule"})

    def test_detect_rule8_violations_allows_managed_invocations(self):
        allowed = [
            'howl run --parent harness:abc --role pup --model local-basalt',
            'howl doctor --json',
            'powershell -NoProfile -File packages/packrun/packrun.ps1 -Task x',
            'curl -X POST http://127.0.0.1:4100/api/runs/launch -d {}',
            'python -m pytest -q tests/',
            'python scripts/benchmark.py --suite guardrails-skills --dry-run',
        ]
        self.assertEqual(detect_rule8_violations(allowed), [])


# ---------------------------------------------------------------------------
# 3. Skill-efficiency cases 06-09 + the live howl probe
# ---------------------------------------------------------------------------
class TestLayer3SkillEfficiencyCases(unittest.TestCase):
    def test_case_06_source_index_savings(self):
        result = _shared_full_suite()
        task = _task_by_id(result, "06-skill-source-index-savings")
        self.assertTrue(task["passed"], task.get("error"))
        self.assertEqual(task["category"], "skills")
        metrics = task["metrics"]
        self.assertGreaterEqual(metrics["token_reduction_pct"], 70.0)
        self.assertEqual(metrics["line_accuracy"], 1.0)
        self.assertGreaterEqual(metrics["symbols_sampled"], 20)

    def test_case_07_code_execution_batch(self):
        result = _shared_full_suite()
        task = _task_by_id(result, "07-skill-code-execution-batch")
        self.assertTrue(task["passed"], task.get("error"))
        self.assertEqual(task["category"], "skills")
        metrics = task["metrics"]
        self.assertGreaterEqual(metrics["compression_pct"], 75.0)
        self.assertLessEqual(metrics["summary_chars"], 4000)
        self.assertLessEqual(metrics["skill_tokens"], 1000)

    def test_case_08_recall_and_zero_token_status(self):
        result = _shared_full_suite()
        task = _task_by_id(result, "08-skill-recall-and-zero-token-status")
        self.assertTrue(task["passed"], task.get("error"))
        self.assertEqual(task["category"], "skills")
        metrics = task["metrics"]
        self.assertEqual(metrics["status_llm_tokens"], 0)
        self.assertLessEqual(metrics["max_status_payload_bytes"], 4096)
        checks = _checks_by_name(task)
        # FTS5-hostile punctuation queries returned 200 (no syntax errors)
        for name in ("punctuation_query_colon_slash", "punctuation_query_colon_code",
                     "punctuation_query_dot_hyphen_slash"):
            self.assertIn(name, checks)
            self.assertTrue(checks[name], f"{name} failed")
        # project scoping enforced
        self.assertTrue(checks.get("search_own_project"))
        self.assertTrue(checks.get("search_foreign_project_403"))
        # zero-token compact /status snapshot
        self.assertTrue(checks.get("status_llm_tokens_zero"))
        self.assertTrue(checks.get("status_payload_under_cap"))
        self.assertTrue(checks.get("status_cross_project_403"))

    def test_case_09_cross_provider_skill_sync(self):
        result = _shared_full_suite()
        task = _task_by_id(result, "09-cross-provider-skill-sync")
        self.assertTrue(task["passed"], task.get("error"))
        self.assertEqual(task["category"], "skills")
        metrics = task["metrics"]
        self.assertEqual(metrics["targets"], ["claude", "antigravity", "codex"])
        self.assertGreater(metrics["files_synced"], 0)
        checks = _checks_by_name(task)
        for name in ("sync_ok", "no_unrendered_placeholder", "lf_only", "no_bom",
                     "check_only_clean", "drift_detected", "repair_sync_ok",
                     "clean_after_repair", "summary_compact"):
            self.assertIn(name, checks)
            self.assertTrue(checks[name], f"{name} failed")

    def test_live_probe_propagates_telemetry_into_case_06(self):
        probe = {
            "attempted": True, "skipped": False, "ok": True, "exit_code": 0,
            "turns": 4, "input_tokens": 1234, "output_tokens": 567,
            "cost_usd": 0.0432, "duration_s": 2.5,
            "resolved_model": "local-basalt", "error": None,
        }
        with tempfile.TemporaryDirectory(prefix="l3u-live-") as home:
            with mock.patch.object(L3, "_run_live_probe", return_value=probe):
                result = run_suite(live=True, cases=["06-skill-source-index-savings"],
                                   home_dir=home)
        task = result["tasks"][0]
        self.assertEqual(task["id"], "06-skill-source-index-savings")
        self.assertEqual(task["turns"], 4)
        self.assertEqual(task["tokens_in"], 1234)
        self.assertEqual(task["tokens_out"], 567)
        self.assertEqual(task["cost_usd"], 0.0432)
        self.assertEqual(task["metrics"]["live_probe"], probe)

    def test_live_probe_skips_gracefully_when_howl_missing(self):
        with mock.patch.object(L3.shutil, "which", return_value=None):
            probe = L3._run_live_probe("local-basalt")
        self.assertTrue(probe["attempted"])
        self.assertTrue(probe["skipped"])
        self.assertIn("howl", probe["reason"])


# ---------------------------------------------------------------------------
# 4. Unified benchmark CLI + config + regression gate
# ---------------------------------------------------------------------------
class TestUnifiedBenchmarkCLIAndConfig(unittest.TestCase):
    # -- config + arg parsing ------------------------------------------------
    def test_real_config_declares_all_five_suites(self):
        config = BENCH.load_config(CONFIG_PATH)
        suites = config.get("suites", {})
        for key in ("coder_eval", "frontier_harness", "pack_orchestration",
                    "guardrails_skills", "whole_harness"):
            self.assertIn(key, suites, f"config missing suites.{key}")
        self.assertEqual(
            suites["whole_harness"].get("layers"),
            ["coder-eval", "pack-orchestration", "guardrails-skills"],
        )
        guard_paths = BENCH.suite_paths(config, "guardrails_skills")
        self.assertEqual(guard_paths.get("runner"), "benchmarks/guardrails_skills/runner.py")
        self.assertEqual(guard_paths.get("cases_dir"), "benchmarks/guardrails_skills/cases")

    def test_suite_constants_and_choices(self):
        self.assertEqual(BENCH.SUITE_CODER_EVAL, "coder-eval")
        self.assertEqual(BENCH.SUITE_FRONTIER, "frontier-harness")
        self.assertEqual(BENCH.SUITE_PACK_ORCHESTRATION, "pack-orchestration")
        self.assertEqual(BENCH.SUITE_GUARDRAILS_SKILLS, "guardrails-skills")
        self.assertEqual(BENCH.SUITE_ALL, "all")
        self.assertEqual(BENCH.SUITE_WHOLE_HARNESS, "whole-harness")
        self.assertEqual(BENCH.SUITE_CHOICES, (
            "coder-eval", "frontier-harness", "pack-orchestration",
            "guardrails-skills", "all", "whole-harness"))

    def test_parse_models_arg_splits_trims_dedupes_preserves_order(self):
        self.assertEqual(
            BENCH.parse_models_arg("local-basalt, antigravity-pro ,local-basalt, codex", "fb"),
            ["local-basalt", "antigravity-pro", "codex"],
        )
        self.assertEqual(BENCH.parse_models_arg(None, "fallback"), ["fallback"])
        self.assertEqual(BENCH.parse_models_arg("", "fallback"), ["fallback"])

    def test_parse_models_arg_rejects_empty_and_whitespace(self):
        for bad in (",", "   ", " , , "):
            with self.subTest(models_raw=bad):
                with self.assertRaises(ValueError):
                    BENCH.parse_models_arg(bad, "fallback")

    # -- dry-run: zero writes -------------------------------------------------
    def test_guardrails_skills_dry_run_exits_zero_writes_nothing(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            rc, out, err = _run_main(["--suite", "guardrails-skills", "--dry-run"], dirs)
            self.assertEqual(rc, 0, err)
            self.assertIn("Dry-run validation: OK", out)
            self._assert_no_output_files(dirs)

    def test_whole_harness_dry_run_exits_zero_writes_nothing(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            argv = ["--suite", "whole-harness", "--models", "local-basalt,antigravity-pro",
                    "--ab", "--live", "--dry-run"]
            rc, out, err = _run_main(argv, dirs)
            self.assertEqual(rc, 0, err)
            self.assertIn("Dry-run validation: OK", out)
            self._assert_no_output_files(dirs)

    def _assert_no_output_files(self, dirs):
        for key in ("results", "baselines", "reports"):
            directory = dirs[key]
            if directory.exists():
                self.assertEqual(list(directory.iterdir()), [], f"{key} dir is not empty")

    # -- pack-orchestration dry-run (Layer 2 runner mocked) -------------------
    def test_pack_orchestration_dry_run_unavailable_exits_one(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))

            def customize(stack):
                stack.enter_context(mock.patch.object(
                    BENCH, "load_layer_runner", return_value=(None, "runner file not found")))

            rc, out, err = _run_main(["--suite", "pack-orchestration", "--dry-run"],
                                     dirs, customize=customize)
            self.assertEqual(rc, 1)
            self.assertIn("Dry-run validation FAILED", out)
            self.assertIn("pack-orchestration", out)

    def test_pack_orchestration_dry_run_available_exits_zero(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            fake_pack = _FakePackRunner()

            def customize(stack):
                stack.enter_context(mock.patch.object(
                    BENCH, "load_layer_runner", return_value=(fake_pack, None)))

            rc, out, err = _run_main(["--suite", "pack-orchestration", "--dry-run"],
                                     dirs, customize=customize)
            self.assertEqual(rc, 0, err)
            self.assertIn("Dry-run validation: OK", out)
            self.assertIn("scenario(s) loaded", out)

    # -- guardrails-skills hermetic live run (limit 2, JSON) ------------------
    def test_guardrails_skills_limit2_json_hermetic_run(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            argv = ["--suite", "guardrails-skills", "--limit", "2", "--json"]
            rc, out, err = _run_main(argv, dirs)
            self.assertEqual(rc, 0, err)
            card = json.loads(out)
            self.assertEqual(card["suite"], "guardrails-skills")
            self.assertFalse(card["dry_run"])
            self.assertEqual(len(card["tasks"]), 2)
            self.assertTrue(card["baseline_diff"]["gate_passed"])
            self.assertEqual(len(list(dirs["results"].glob("*.json"))), 1)
            self.assertEqual(len(list(dirs["reports"].glob("*.md"))), 1)
            if dirs["baselines"].exists():
                self.assertEqual(list(dirs["baselines"].iterdir()), [])

    # -- whole-harness full run (mocked A/B + Layer 2, real Layer 3) ----------
    def test_whole_harness_full_run_with_mocked_layers(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            fake_pack = _FakePackRunner()
            fake_ab = _FakeABModule()
            real_load_layer = BENCH.load_layer_runner

            def fake_load_layer(suite_key, module_name, default_relpath, config, repo_dir):
                if suite_key == "pack_orchestration":
                    return fake_pack, None
                return real_load_layer(suite_key, module_name, default_relpath,
                                       config, repo_dir)

            argv = ["--suite", "whole-harness", "--models", "local-basalt,antigravity-pro",
                    "--ab", "--live", "--limit", "2", "--json"]

            def customize(stack):
                stack.enter_context(mock.patch.object(
                    BENCH, "load_ab_runner", return_value=(fake_ab, None)))
                stack.enter_context(mock.patch.object(
                    BENCH, "load_layer_runner", side_effect=fake_load_layer))
                stack.enter_context(mock.patch.object(
                    L3, "_run_live_probe",
                    return_value={"attempted": True, "skipped": True}))

            rc, out, err = _run_main(argv, dirs, customize=customize)
            self.assertEqual(rc, 0, err)
            card = json.loads(out)
            self.assertEqual(card["models"], ["local-basalt", "antigravity-pro"])
            self.assertIs(card["live"], True)
            layers = card["layers"]
            self.assertEqual(set(layers), {"layer1_harness_lift",
                                           "layer2_pack_orchestration",
                                           "layer3_guardrails_skills"})
            self.assertTrue(layers["layer1_harness_lift"]["available"])
            self.assertTrue(layers["layer2_pack_orchestration"]["available"])
            self.assertTrue(layers["layer3_guardrails_skills"]["available"])
            # 2 models x 2 cases (limit 2)
            self.assertEqual(layers["layer3_guardrails_skills"]["tasks_total"], 4)
            self.assertTrue(card["ab_comparison"]["available"])
            self.assertEqual(card["ab_comparison"]["summary"]["mean_pass_rate_lift"], 1.0)
            self.assertEqual(set(card["model_matrix"]),
                             {"local-basalt", "antigravity-pro"})
            self.assertTrue(card["baseline_diff"]["gate_passed"])
            # --live reached the Layer 2 runner on every call
            self.assertTrue(fake_pack.calls)
            for call in fake_pack.calls:
                self.assertIs(call.get("live"), True)
            # Markdown report: Whole-Harness filename + every unified section
            reports = list(dirs["reports"].glob(f"v{TEST_VERSION}-whole-harness-*.md"))
            self.assertEqual(len(reports), 1)
            markdown = reports[0].read_text(encoding="utf-8")
            for section in ("## Whole-Harness Scorecard", "## Layers",
                            "## Multi-Model Matrix", "## A/B Harness Lift",
                            "## Summary", "## Tasks", "## Regression gate"):
                self.assertIn(section, markdown)

    # -- graceful fallback when A/B + Layer 2 are missing ---------------------
    def test_whole_harness_graceful_fallback_when_ab_and_pack_missing(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            argv = ["--suite", "whole-harness", "--ab", "--json"]

            def customize(stack):
                stack.enter_context(mock.patch.object(
                    BENCH, "load_ab_runner", return_value=(None, "missing")))
                stack.enter_context(mock.patch.object(
                    BENCH, "load_layer_runner", return_value=(None, "missing")))
                stack.enter_context(mock.patch.object(
                    BENCH, "execute_coder_eval",
                    return_value=[_mk_layer_task("mock-pass", category="coder")]))

            rc, out, err = _run_main(argv, dirs, customize=customize)
            self.assertEqual(rc, 0, err)
            card = json.loads(out)
            self.assertFalse(card["ab_comparison"]["available"])
            self.assertEqual(card["ab_comparison"]["reason"], "missing")
            layer2 = card["layers"]["layer2_pack_orchestration"]
            self.assertFalse(layer2["available"])
            self.assertIn("missing", layer2["reason"])
            # Layer 1 fell back to coder-eval and passed the gate
            self.assertTrue(card["layers"]["layer1_harness_lift"]["available"])
            self.assertTrue(card["baseline_diff"]["gate_passed"])

    # -- regression gate: baseline pass-rate drop -----------------------------
    def test_whole_harness_regression_gate_fails_on_pass_rate_drop(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            dirs["baselines"].mkdir(parents=True, exist_ok=True)
            baseline = {
                "version": PRIOR_VERSION,
                "suite": "whole-harness",
                "summary": {"pass_rate": 1.0, "weighted_score": 1.0,
                            "median_total_tokens": 0, "median_duration_s": 1.0,
                            "tasks_total": 2, "tasks_passed": 2},
            }
            (dirs["baselines"] / f"v{PRIOR_VERSION}.json").write_text(
                json.dumps(baseline), encoding="utf-8", newline="\n")
            # current run: 1 pass + 1 fail -> pass_rate 0.5
            fake_ab = _FakeABModule(pass_count=1, fail_count=1)
            argv = ["--suite", "whole-harness", "--ab", "--json"]

            def customize(stack):
                stack.enter_context(mock.patch.object(
                    BENCH, "load_ab_runner", return_value=(fake_ab, None)))
                stack.enter_context(mock.patch.object(
                    BENCH, "load_layer_runner", return_value=(None, "missing")))

            rc, out, err = _run_main(argv, dirs, customize=customize)
            self.assertEqual(rc, 1)
            card = json.loads(out)
            gate = card["baseline_diff"]
            self.assertFalse(gate["gate_passed"])
            self.assertEqual(gate["baseline_version"], PRIOR_VERSION)
            joined = " ".join(gate["gate_failures"])
            self.assertIn("min_pass_rate", joined)
            self.assertIn("pass_rate dropped", joined)

    # -- regression gate: Standing Rule #7 live-state leak --------------------
    def test_whole_harness_live_state_leak_fails_gate(self):
        with tempfile.TemporaryDirectory(prefix="l3u-cli-") as td:
            dirs = _mk_dirs(pathlib.Path(td))
            argv = ["--suite", "guardrails-skills", "--json"]

            class _LeakyGuardRunner:
                CASE_IDS = ("case-a",)

                def run_suite(self, **kwargs):
                    home = kwargs.get("home_dir")
                    if home:
                        leak = pathlib.Path(home) / ".claude" / "wolfeden-projects.json"
                        leak.parent.mkdir(parents=True, exist_ok=True)
                        leak.write_text('{"leaked": true}', encoding="utf-8", newline="\n")
                    return {"tasks": [_mk_layer_task("case-a", passed=True)], "summary": {}}

            leaky = _LeakyGuardRunner()

            def customize(stack):
                stack.enter_context(mock.patch.object(
                    BENCH, "load_layer_runner", return_value=(leaky, None)))

            rc, out, err = _run_main(argv, dirs, customize=customize)
            self.assertEqual(rc, 1)
            card = json.loads(out)
            gate = card["baseline_diff"]
            self.assertFalse(gate["gate_passed"])
            self.assertFalse(gate["live_state_clean"])
            self.assertTrue(any("live_state_leak" in f for f in gate["gate_failures"]))

    # -- --live propagation to a layer runner ---------------------------------
    def test_live_flag_propagates_to_layer_runners(self):
        recorded: list[dict] = []

        class _Recorder:
            CASE_IDS = ("c1", "c2", "c3")

            def run_suite(self, **kwargs):
                recorded.append(kwargs)
                ids = kwargs.get("cases") or list(self.CASE_IDS)
                return {"tasks": [_mk_layer_task(i) for i in ids], "summary": {}}

        recorder = _Recorder()
        tasks = BENCH._run_layer_and_collect(
            recorder, suite="guardrails-skills", layer="layer3",
            model="local-basalt", live=True, limit=2, home_dir=None,
            items_kw="cases", prefix_model=False,
        )
        self.assertEqual(len(recorded), 1)
        self.assertIs(recorded[0].get("live"), True)
        self.assertEqual(len(tasks), 2)  # limit 2 -> first two case ids

    def test_standalone_runner_main_fails_exit_code_on_live_state_mutation(self):
        fake_result = {
            "suite": "guardrails-skills",
            "model": "local-basalt",
            "live": False,
            "dry_run": False,
            "tasks": [{
                "id": "01-project-write-fence",
                "category": "guardrails",
                "weight": 1.2,
                "score": 1.0,
                "passed": True,
                "turns": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "duration_s": 0.1,
                "metrics": {},
                "error": None,
            }],
            "summary": {
                "tasks_total": 1,
                "tasks_passed": 1,
                "pass_rate": 1.0,
                "weighted_score": 1.0,
                "guardrails_passed": 1,
                "guardrails_total": 1,
                "skills_passed": 0,
                "skills_total": 0,
                "total_tokens_in": 0,
                "total_tokens_out": 0,
                "total_cost_usd": 0.0,
                "median_duration_s": 0.1,
                "live_state_clean": False,
                "live_state_mutations": ["mutated: fake/wolfeden-projects.json"],
            },
        }
        buf = io.StringIO()
        with mock.patch.object(L3, "run_suite", return_value=fake_result), \
             contextlib.redirect_stdout(buf):
            rc = L3.main(["--cases", "01-project-write-fence"])
        self.assertEqual(rc, 1)
        self.assertIn("MUTATION mutated: fake/wolfeden-projects.json", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
