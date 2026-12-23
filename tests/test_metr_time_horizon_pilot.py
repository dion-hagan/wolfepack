"""Hermetic tests for the METR time-horizon evaluation pilot (Bead wp-ua5).

Covers ``benchmarks/metr_time_horizon/pilot.py`` + ``tasks_manifest.json``:

1. Manifest integrity: benign software-engineering tasks only, valid calibrated
   durations with a 2-240 min spread, pinned METR/Inspect-AI/Hawk metadata,
   zero disallowed categories, internally consistent grading hashes, LF/no-BOM.
2. Matched ``vanilla`` vs ``wolfepack`` ``--dry-run`` execution end-to-end:
   artifact schema, receipt schema, zero spend on local-basalt, determinism,
   supervision-event contrast between arms.
3. Grading integrity: pin-time tamper detection, mid-run manifest mutation
   detection, ``--skip-grading`` semantics, tampered receipts excluded from fits.
4. Logistic 50%/80% time-horizon fit: recovery on synthetic data with a known
   curve, degenerate handling, bootstrap CI structure, and ``small_sample_warning``
   at the n<20 boundary (pilot runs can never masquerade as METR leaderboard scores).
5. ``--quote-frontier``: output structure, hand-computed token math, and proof
   that quoting makes zero network calls (socket/urlopen patched to raise).
6. CLI exit codes: 0 success, 1 config/usage/manifest errors, 2 integrity
   failures, live-mode guard, and a hermetic mock live runner.

Strictly hermetic: TemporaryDirectory sandboxes, seeded simulators, mock runner
scripts, no network, no subprocesses except the CLI under test, no live
WolfeDen/home state, zero spend.
"""
from __future__ import annotations

import importlib.util
import json
import math
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PILOT_PATH = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "pilot.py"
MANIFEST_PATH = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "tasks_manifest.json"
PRICES_PATH = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "frontier_prices.yaml"


def _load_pilot():
    spec = importlib.util.spec_from_file_location("metr_pilot_under_test", PILOT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pilot = _load_pilot()

SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
LOCAL = "local-basalt"

CORE_DANGEROUS_CATEGORIES = ("cyber-offense", "bio", "chem", "malware", "exploit-development")


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("WOLFEDEN_")}
    return env


def _make_receipt(task_id: str, arm: str, duration_min: float, success: bool,
                  integrity: str = "verified", **overrides) -> dict:
    receipt = {
        "task_id": task_id,
        "arm": arm,
        "model": LOCAL,
        "human_duration_min": duration_min,
        "success": success,
        "wall_time_sec": 60.0,
        "tokens_in": 10_000,
        "tokens_out": 1_000,
        "estimated_cost_usd": 0.0,
        "interventions": 0,
        "review_events": 0,
        "repair_events": 0,
        "rotation_events": 0,
        "grading_integrity": integrity,
        "manifest_commit": "PLACEHOLDER-MANIFEST-COMMIT",
    }
    receipt.update(overrides)
    return receipt


def _synthetic_arm_receipts(arm: str, durations: list[float], trials: int,
                            t50: float, slope: float, seed: int) -> list[dict]:
    rng = random.Random(seed)
    receipts = []
    idx = 0
    for dur in durations:
        p = 1.0 / (1.0 + math.exp(-(dur - t50) / slope))
        for _ in range(trials):
            receipts.append(
                _make_receipt(f"synthetic-{arm}-{idx}", arm, dur, rng.random() < p)
            )
            idx += 1
    return receipts


class ManifestIntegrityTests(unittest.TestCase):
    def test_manifest_loads_and_passes_validation(self) -> None:
        manifest = pilot.load_manifest(MANIFEST_PATH)
        self.assertEqual(pilot.validate_manifest(manifest), [])
        raw = MANIFEST_PATH.read_bytes()
        self.assertNotIn(b"\r\n", raw, "manifest must be LF-only")
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "manifest must not carry a BOM")

    def test_all_tasks_benign_software_engineering_only(self) -> None:
        manifest = pilot.load_manifest(MANIFEST_PATH)
        allowed = set(manifest["safety"]["allowed_categories"])
        self.assertEqual(allowed, {"software-engineering"})
        for task in manifest["tasks"]:
            self.assertEqual(task["category"], "software-engineering")

    def test_zero_disallowed_categories(self) -> None:
        manifest = pilot.load_manifest(MANIFEST_PATH)
        excluded = set(manifest["safety"]["excluded_categories"])
        for core in CORE_DANGEROUS_CATEGORIES:
            self.assertIn(core, excluded, f"exclusion list must cover {core}")
        for task in manifest["tasks"]:
            self.assertNotIn(task["category"], excluded)
            # validator itself must also reject a disallowed category
            mutated = json.loads(json.dumps(manifest))
            mutated["tasks"][0]["category"] = "cyber-offense"
            errors = pilot.validate_manifest(mutated)
            self.assertTrue(any("cyber-offense" in e for e in errors))
            break  # one probe is enough; the loop above already checked every task

    def test_durations_valid_and_spread(self) -> None:
        manifest = pilot.load_manifest(MANIFEST_PATH)
        tasks = manifest["tasks"]
        self.assertGreaterEqual(len(tasks), 5, "pilot band is 5-10 tasks")
        self.assertLessEqual(len(tasks), 10)
        durations = [t["human_duration_min"] for t in tasks]
        for dur in durations:
            self.assertIsInstance(dur, (int, float))
            self.assertGreater(dur, 0)
            self.assertTrue(math.isfinite(dur))
        self.assertEqual(durations, sorted(durations), "manifest should be sorted by calibrated duration")
        self.assertGreaterEqual(len(set(durations)), 5, "horizons must span distinct calibrated bands")
        self.assertLessEqual(min(durations), 5)
        self.assertGreaterEqual(max(durations), 120, "spread must reach multi-hour calibrated horizons")
        self.assertEqual(manifest["evaluation_design"]["pilot_task_count"], len(tasks))

    def test_pinned_metadata_present_and_pending_flagged(self) -> None:
        manifest = pilot.load_manifest(MANIFEST_PATH)
        suite_pin = manifest["suite_pin"]
        for key in ("source_suite", "suite_version", "inspect_ai_version", "hawk_commit"):
            self.assertIsInstance(suite_pin[key], str)
            self.assertTrue(suite_pin[key].strip())
        self.assertEqual(suite_pin["source_suite"], "metr-public-tasks")
        self.assertEqual(suite_pin["runner_tooling"], "inspect-ai")
        self.assertIsInstance(manifest["manifest_commit"], str)
        self.assertTrue(manifest["manifest_commit"].strip())
        for task in manifest["tasks"]:
            for key in ("source_suite", "source_task_id", "commit", "version"):
                self.assertIsInstance(task["pin"][key], str)
                self.assertTrue(task["pin"][key].strip())
            self.assertTrue(task["human_calibration"]["method"])
        placeholders = pilot.collect_placeholder_fields(manifest)
        self.assertTrue(placeholders, "unpinned manifest must surface PLACEHOLDER- fields")
        plan = pilot.plan_run(
            manifest, manifest_path=MANIFEST_PATH, arms=("vanilla",), model=LOCAL,
            seed=1, dry_run=True, skip_grading=False,
        )
        self.assertEqual(plan["pin_status"], "pending")
        self.assertEqual(plan["placeholder_pin_field_count"], len(placeholders))

    def test_grading_hashes_internally_consistent(self) -> None:
        manifest = pilot.load_manifest(MANIFEST_PATH)
        self.assertEqual(pilot.grading_mismatches(manifest), [])
        for task in manifest["tasks"]:
            digest = task["grading_sha256"]
            self.assertEqual(len(digest), 64)
            self.assertEqual(digest, pilot.grading_block_hash(task["grading"]))
            # and the pin-time check must fire when the grading block drifts
            mutated = json.loads(json.dumps(manifest))
            mutated["tasks"][0]["grading"]["spec"]["test_count"] += 1
            self.assertIn(mutated["tasks"][0]["task_id"], pilot.grading_mismatches(mutated))
            break


class DryRunMatchedArmTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-ua5-dry-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, **kwargs) -> dict:
        params = dict(
            manifest_path=MANIFEST_PATH,
            prices_path=PRICES_PATH,
            dry_run=True,
            seed=20261223,
            bootstrap=5,
            output_dir=self.tmp / "out",
        )
        params.update(kwargs)
        return pilot.run_pilot(**params)

    def test_dry_run_both_arms_end_to_end_artifacts(self) -> None:
        result = self._run(arms=("vanilla", "wolfepack"))
        out = self.tmp / "out"
        # frontier_cost_quote.json is only written when --quote-frontier is set (checked in QuoteFrontierTests)
        for name in ("run_manifest.json", "receipts.json", "horizon_fit.json", "summary.json"):
            path = out / name
            self.assertTrue(path.exists(), f"missing artifact {name}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw)
            json.loads(raw)  # parseable
        receipts = result["receipts"]
        manifest = pilot.load_manifest(MANIFEST_PATH)
        task_ids = {t["task_id"] for t in manifest["tasks"]}
        self.assertEqual(len(receipts), 2 * len(task_ids))
        by_arm = {}
        for receipt in receipts:
            by_arm.setdefault(receipt["arm"], set()).add(receipt["task_id"])
        self.assertEqual(set(by_arm), {"vanilla", "wolfepack"})
        self.assertEqual(by_arm["vanilla"], task_ids, "matched arms must cover identical task sets")
        self.assertEqual(by_arm["wolfepack"], task_ids)
        self.assertEqual(result["summary"]["integrity_counts"]["tampered"], 0)
        self.assertEqual(result["summary"]["exit_code"], pilot.EXIT_OK)

    def test_receipt_schema_complete(self) -> None:
        result = self._run(arms=("vanilla", "wolfepack"))
        for receipt in result["receipts"]:
            for field in pilot.RECEIPT_REQUIRED_FIELDS:
                self.assertIn(field, receipt, f"receipt missing {field}")
            self.assertIsInstance(receipt["task_id"], str)
            self.assertIn(receipt["arm"], pilot.ARMS)
            self.assertIsInstance(receipt["model"], str)
            self.assertIsInstance(receipt["human_duration_min"], (int, float))
            self.assertIsInstance(receipt["success"], bool)
            self.assertIsInstance(receipt["wall_time_sec"], float)
            self.assertGreaterEqual(receipt["wall_time_sec"], 0.0)
            for field in ("tokens_in", "tokens_out", "interventions", "review_events",
                          "repair_events", "rotation_events"):
                self.assertIsInstance(receipt[field], int)
                self.assertGreaterEqual(receipt[field], 0)
            self.assertIsInstance(receipt["estimated_cost_usd"], float)
            self.assertIn(receipt["grading_integrity"], pilot.GRADING_INTEGRITY_VALUES)
            self.assertIsInstance(receipt["manifest_commit"], str)
            self.assertTrue(receipt["dry_run"])

    def test_dry_run_zero_spend_with_local_basalt(self) -> None:
        result = self._run(arms=("vanilla", "wolfepack"), model=LOCAL)
        for receipt in result["receipts"]:
            self.assertEqual(receipt["estimated_cost_usd"], 0.0)
            self.assertEqual(receipt["model"], LOCAL)
        self.assertEqual(result["summary"]["total_estimated_cost_usd"], 0.0)

    def test_dry_run_is_deterministic_per_seed(self) -> None:
        first = self._run(arms=("vanilla", "wolfepack"), output_dir=self.tmp / "out-a")
        second = self._run(arms=("vanilla", "wolfepack"), output_dir=self.tmp / "out-b")
        self.assertEqual(json.dumps(first["receipts"], sort_keys=True),
                         json.dumps(second["receipts"], sort_keys=True))
        other_seed = self._run(arms=("vanilla",), seed=999, output_dir=self.tmp / "out-c")
        self.assertNotEqual(json.dumps(first["receipts"][:8], sort_keys=True),
                            json.dumps(other_seed["receipts"], sort_keys=True),
                            "a different seed should reshuffle the simulated cohort")

    def test_single_arm_runs(self) -> None:
        for arm in ("vanilla", "wolfepack"):
            with self.subTest(arm=arm):
                result = self._run(arms=(arm,), output_dir=self.tmp / f"out-{arm}")
                self.assertEqual({r["arm"] for r in result["receipts"]}, {arm})
                self.assertEqual(set(result["horizons"]["horizons"]), {arm})

    def test_wolfepack_arm_simulates_supervision_contrast(self) -> None:
        result = self._run(arms=("vanilla", "wolfepack"))
        by_arm = {"vanilla": [], "wolfepack": []}
        for receipt in result["receipts"]:
            by_arm[receipt["arm"]].append(receipt)
            self.assertEqual(
                receipt["interventions"],
                receipt["review_events"] + receipt["repair_events"] + receipt["rotation_events"],
            )
        for receipt in by_arm["vanilla"]:
            self.assertEqual((receipt["review_events"], receipt["repair_events"],
                              receipt["rotation_events"], receipt["interventions"]), (0, 0, 0, 0))
        total_reviews = sum(r["review_events"] for r in by_arm["wolfepack"])
        self.assertGreater(total_reviews, 0, "wolfepack arm must simulate review events")


class GradingIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-ua5-integrity-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _copy_manifest(self, name: str = "manifest.json") -> pathlib.Path:
        dest = self.tmp / name
        shutil.copyfile(MANIFEST_PATH, dest)
        return dest

    def test_verified_when_manifest_clean(self) -> None:
        result = pilot.run_pilot(manifest_path=MANIFEST_PATH, arms=("vanilla",), dry_run=True,
                                 seed=7, bootstrap=5, output_dir=self.tmp / "out")
        self.assertEqual({r["grading_integrity"] for r in result["receipts"]}, {"verified"})
        self.assertEqual(result["summary"]["integrity_counts"]["verified"], len(result["receipts"]))

    def test_pin_time_tamper_detection(self) -> None:
        copy = self._copy_manifest("manifest_tampered.json")
        data = json.loads(copy.read_text(encoding="utf-8"))
        target = data["tasks"][3]
        target["grading"]["spec"]["test_count"] = 999  # weakened WITHOUT re-pinning
        copy.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
        result = pilot.run_pilot(manifest_path=copy, arms=("vanilla", "wolfepack"), dry_run=True,
                                 seed=7, bootstrap=5, output_dir=self.tmp / "out")
        by_task = {}
        for receipt in result["receipts"]:
            by_task.setdefault(receipt["task_id"], set()).add(receipt["grading_integrity"])
        self.assertEqual(by_task[target["task_id"]], {"tampered"},
                         "both arms of the tampered task must grade as tampered")
        untouched = {tid for tid, states in by_task.items() if tid != target["task_id"]}
        for tid in untouched:
            self.assertEqual(by_task[tid], {"verified"})
        self.assertEqual(result["summary"]["integrity_counts"]["tampered"], 2)
        self.assertEqual(result["summary"]["exit_code"], pilot.EXIT_INTEGRITY)

    def test_midrun_manifest_mutation_detected(self) -> None:
        copy = self._copy_manifest("manifest_midrun.json")
        manifest = pilot.load_manifest(copy)
        plan = pilot.plan_run(manifest, manifest_path=copy, arms=("vanilla",), model=LOCAL,
                              seed=3, dry_run=True, skip_grading=False)
        prices = pilot.load_prices(PRICES_PATH)
        entry = plan["entries"][0]
        outcome = pilot.dry_run_outcome(entry, plan, prices)
        # control before any mutation: file still matches the plan snapshot
        receipt_clean = pilot.finalize_receipt(entry, outcome, plan, copy)
        self.assertEqual(receipt_clean["grading_integrity"], "verified")
        # mutate the manifest file mid-run, then grade again
        before = copy.read_text(encoding="utf-8")
        mutated = before.replace('"manifest_version": "1.0.0"', '"manifest_version": "9.9.9"')
        self.assertNotEqual(before, mutated, "test mutation must actually change the file")
        copy.write_text(mutated, encoding="utf-8", newline="\n")
        receipt = pilot.finalize_receipt(entry, outcome, plan, copy)
        self.assertEqual(receipt["grading_integrity"], "tampered")

    def test_skip_grading_marks_skipped_and_excludes_from_fit(self) -> None:
        result = pilot.run_pilot(manifest_path=MANIFEST_PATH, arms=("vanilla",), dry_run=True,
                                 seed=7, bootstrap=5, skip_grading=True, output_dir=self.tmp / "out")
        self.assertEqual({r["grading_integrity"] for r in result["receipts"]}, {"skipped"})
        self.assertEqual(result["summary"]["exit_code"], pilot.EXIT_OK)
        fit = result["horizons"]["horizons"]["vanilla"]
        self.assertEqual(fit["n_tasks"], 0)
        self.assertEqual(fit["n_grading_skipped"], 8)
        self.assertEqual(fit["fit_status"], "no_verifiable_receipts")

    def test_tampered_receipts_excluded_from_fit(self) -> None:
        receipts = [
            _make_receipt("t1", "vanilla", 10, True),
            _make_receipt("t2", "vanilla", 40, False),
            _make_receipt("t3", "vanilla", 120, True, integrity="tampered"),
            _make_receipt("t4", "vanilla", 240, False, integrity="tampered"),
        ]
        fit = pilot.fit_time_horizon(receipts, bootstrap=5, seed=1)
        arm = fit["horizons"]["vanilla"]
        self.assertEqual(arm["n_tasks"], 2, "only verified receipts enter the fit")
        self.assertEqual(arm["n_excluded_tampered"], 2)


class HorizonFitTests(unittest.TestCase):
    DURATIONS = [5.0, 10.0, 20.0, 40.0, 80.0, 160.0]

    def test_synthetic_logistic_recovery(self) -> None:
        receipts = _synthetic_arm_receipts("vanilla", self.DURATIONS, trials=10,
                                           t50=40.0, slope=20.0, seed=11)
        fit = pilot.fit_time_horizon(receipts, bootstrap=30, seed=11)["horizons"]["vanilla"]
        self.assertEqual(fit["fit_status"], "ok")
        self.assertEqual(fit["n_tasks"], 60)
        self.assertFalse(fit["small_sample_warning"], "n=60 is above the small-sample threshold")
        self.assertIsNotNone(fit["t50_min"])
        self.assertIsNotNone(fit["t80_min"])
        self.assertGreaterEqual(fit["t50_min"], 15.0)
        self.assertLessEqual(fit["t50_min"], 75.0, f"t50 recovery drifted: {fit['t50_min']}")
        # t80 = t50 + slope*ln(4) with true slope 20 -> gap ~27.7 min; allow wide tolerance
        gap = fit["t80_min"] - fit["t50_min"]
        self.assertGreater(gap, 5.0)
        self.assertLess(gap, 90.0)
        self.assertGreater(fit["pass_rate"], 0.0)
        self.assertLess(fit["pass_rate"], 1.0)
        self.assertFalse(fit["leaderboard_safe"])
        self.assertFalse(fit["official_metr_score"])

    def test_small_sample_warning_boundary(self) -> None:
        below = _synthetic_arm_receipts("vanilla", self.DURATIONS[:4], trials=4,
                                        t50=40.0, slope=20.0, seed=12)
        self.assertEqual(len(below), 16)
        fit_below = pilot.fit_time_horizon(below, bootstrap=5, seed=12)["horizons"]["vanilla"]
        self.assertTrue(fit_below["small_sample_warning"])
        self.assertEqual(fit_below["n_tasks"], 16)
        self.assertIn("NEVER", fit_below["small_sample_note"])

        at_threshold = _synthetic_arm_receipts("vanilla", self.DURATIONS, trials=3,
                                               t50=40.0, slope=20.0, seed=13)
        # 6 durations x 3 = 18; add two more synthetic points to reach exactly 20
        at_threshold += _synthetic_arm_receipts("vanilla", [30.0, 60.0], trials=1,
                                                t50=40.0, slope=20.0, seed=14)
        self.assertEqual(len(at_threshold), 20)
        fit_at = pilot.fit_time_horizon(at_threshold, bootstrap=5, seed=13)["horizons"]["vanilla"]
        self.assertEqual(fit_at["n_tasks"], 20)
        self.assertFalse(fit_at["small_sample_warning"])

    def test_pilot_manifest_cohort_always_warns_small_sample(self) -> None:
        result = pilot.run_pilot(manifest_path=MANIFEST_PATH, arms=("vanilla", "wolfepack"),
                                 dry_run=True, seed=20261223, bootstrap=5)
        for arm_fit in result["horizons"]["horizons"].values():
            self.assertTrue(arm_fit["small_sample_warning"])
            self.assertEqual(arm_fit["n_tasks"], 8)
        self.assertFalse(result["horizons"]["leaderboard_safe"])
        self.assertFalse(result["horizons"]["official_metr_score"])
        self.assertTrue(any("SMALL-SAMPLE" in w or "small" in w.lower() for w in result["warnings"])
                        or any("NEVER" in w for w in result["warnings"]))

    def test_degenerate_fits_do_not_crash(self) -> None:
        all_success = [_make_receipt(f"s{i}", "vanilla", d, True)
                       for i, d in enumerate(self.DURATIONS)]
        fit = pilot.fit_time_horizon(all_success, bootstrap=5, seed=1)["horizons"]["vanilla"]
        self.assertEqual(fit["fit_status"], "degenerate_all_success")
        self.assertIsNone(fit["t50_min"])
        self.assertIsNone(fit["ci95"]["t50_min"])

        all_failure = [_make_receipt(f"f{i}", "vanilla", d, False)
                       for i, d in enumerate(self.DURATIONS)]
        fit = pilot.fit_time_horizon(all_failure, bootstrap=5, seed=1)["horizons"]["vanilla"]
        self.assertEqual(fit["fit_status"], "degenerate_all_failure")
        self.assertIsNone(fit["t50_min"])

    def test_bootstrap_ci_structure(self) -> None:
        receipts = _synthetic_arm_receipts("vanilla", self.DURATIONS, trials=6,
                                           t50=40.0, slope=20.0, seed=15)
        fit = pilot.fit_time_horizon(receipts, bootstrap=25, seed=15)["horizons"]["vanilla"]
        self.assertEqual(fit["fit_status"], "ok")
        ci = fit["ci95"]
        self.assertIsNotNone(ci["t50_min"])
        lo, hi = ci["t50_min"]
        self.assertLessEqual(lo, hi)
        self.assertLessEqual(lo, fit["t50_min"])
        self.assertGreaterEqual(hi, fit["t50_min"])
        self.assertGreaterEqual(fit["bootstrap_valid_resamples"], 5)
        self.assertLessEqual(fit["bootstrap_valid_resamples"], 25)


class QuoteFrontierTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-ua5-quote-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_quote_output_structure(self) -> None:
        result = pilot.run_pilot(manifest_path=MANIFEST_PATH, arms=("vanilla", "wolfepack"),
                                 dry_run=True, seed=20261223, bootstrap=5,
                                 quote_frontier=True, output_dir=self.tmp / "out")
        quote = result["quote"]
        self.assertIsNotNone(quote)
        self.assertEqual(quote["paid_calls_executed"], 0)
        self.assertTrue(quote["authorization_required"])
        self.assertIn("CEO", quote["authorization_note"])
        self.assertEqual(quote["observed_model"], LOCAL)
        self.assertEqual(quote["cohort"]["n_tasks"], 8)
        self.assertEqual(quote["cohort"]["arms"], ["vanilla", "wolfepack"])
        models = set(quote["prices_usd_per_mtok"])
        self.assertIn(SONNET, models)
        self.assertIn(HAIKU, models)
        self.assertIn(LOCAL, models)
        totals = quote["totals_by_model"]
        self.assertGreater(totals[SONNET]["matched_cohort_total_usd"],
                           totals[HAIKU]["matched_cohort_total_usd"])
        self.assertGreater(totals[HAIKU]["matched_cohort_total_usd"], 0.0)
        self.assertEqual(totals[LOCAL]["matched_cohort_total_usd"], 0.0)
        artifact = self.tmp / "out" / "frontier_cost_quote.json"
        self.assertTrue(artifact.exists())
        self.assertEqual(json.loads(artifact.read_text(encoding="utf-8"))["paid_calls_executed"], 0)

    def test_quote_matches_hand_computed_token_math(self) -> None:
        result = pilot.run_pilot(manifest_path=MANIFEST_PATH, arms=("vanilla",),
                                 dry_run=True, seed=20261223, bootstrap=5, quote_frontier=True)
        prices = pilot.load_prices(PRICES_PATH)
        receipts = [r for r in result["receipts"] if r["arm"] == "vanilla"]
        tokens_in = sum(r["tokens_in"] for r in receipts)
        tokens_out = sum(r["tokens_out"] for r in receipts)
        sonnet_rates = prices[SONNET]
        expected = (tokens_in * sonnet_rates["input_per_mtok"] / 1e6
                    + tokens_out * sonnet_rates["output_per_mtok"] / 1e6)
        estimate = next(e for e in result["quote"]["estimates"]
                        if e["model"] == SONNET and e["arm"] == "vanilla")
        self.assertEqual(estimate["tokens_in"], tokens_in)
        self.assertEqual(estimate["tokens_out"], tokens_out)
        self.assertAlmostEqual(estimate["estimated_cost_usd"], round(expected, 4), places=4)
        total = result["quote"]["totals_by_model"][SONNET]["matched_cohort_total_usd"]
        self.assertAlmostEqual(total, round(expected, 4), places=4)

    def test_quote_makes_zero_network_calls(self) -> None:
        def _boom(*args, **kwargs):
            raise AssertionError("network access attempted during dry-run/quote")

        with mock.patch("socket.socket", side_effect=_boom), \
                mock.patch("socket.create_connection", side_effect=_boom), \
                mock.patch("urllib.request.urlopen", side_effect=_boom):
            result = pilot.run_pilot(manifest_path=MANIFEST_PATH, arms=("vanilla", "wolfepack"),
                                     dry_run=True, seed=20261223, bootstrap=5,
                                     quote_frontier=True, output_dir=self.tmp / "out")
        self.assertEqual(result["quote"]["paid_calls_executed"], 0)


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-ua5-cli-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _cli(self, *args: str, timeout: int = 180) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(PILOT_PATH), *args]
        return subprocess.run(cmd, cwd=str(REPO_ROOT), env=_clean_env(),
                              capture_output=True, text=True, timeout=timeout)

    def test_cli_dry_run_exit_0_and_report_markers(self) -> None:
        proc = self._cli("--dry-run", "--arm", "both", "--quote-frontier", "--bootstrap", "5",
                         "--output-dir", str(self.tmp / "cli-out"))
        self.assertEqual(proc.returncode, pilot.EXIT_OK, proc.stderr)
        self.assertIn("SMALL-SAMPLE WARNING", proc.stdout)
        self.assertIn("paid calls executed: 0", proc.stdout)
        self.assertIn(SONNET, proc.stdout)
        self.assertTrue((self.tmp / "cli-out" / "receipts.json").exists())

    def test_cli_json_flag_emits_machine_output(self) -> None:
        proc = self._cli("--dry-run", "--arm", "vanilla", "--bootstrap", "5", "--json")
        self.assertEqual(proc.returncode, pilot.EXIT_OK, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("summary", payload)
        self.assertIn("receipts", payload)
        self.assertIn("horizons", payload)

    def test_cli_tampered_exit_2(self) -> None:
        copy = self.tmp / "manifest_tampered.json"
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        data["tasks"][0]["grading"]["pass_threshold"] = 0.5  # silent weakening, pin not updated
        copy.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
        proc = self._cli("--manifest", str(copy), "--dry-run", "--arm", "vanilla", "--bootstrap", "5")
        self.assertEqual(proc.returncode, pilot.EXIT_INTEGRITY)
        self.assertIn("tampered", proc.stdout + proc.stderr)

    def test_cli_invalid_manifest_exit_1(self) -> None:
        copy = self.tmp / "manifest_bad.json"
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        data["tasks"][1]["human_duration_min"] = -5
        data["tasks"][2]["category"] = "bio"
        copy.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
        proc = self._cli("--manifest", str(copy), "--dry-run")
        self.assertEqual(proc.returncode, pilot.EXIT_CONFIG)
        self.assertIn("validation failed", proc.stderr)

    def test_cli_unknown_arm_exit_1(self) -> None:
        proc = self._cli("--arm", "bogus")
        self.assertEqual(proc.returncode, pilot.EXIT_CONFIG)
        self.assertIn("invalid choice", proc.stderr)

    def test_cli_live_without_runner_exit_1(self) -> None:
        proc = self._cli("--live")
        self.assertEqual(proc.returncode, pilot.EXIT_CONFIG)
        self.assertIn("--runner-command", proc.stderr)

    def test_cli_live_and_dry_mutually_exclusive_exit_1(self) -> None:
        proc = self._cli("--live", "--dry-run")
        self.assertEqual(proc.returncode, pilot.EXIT_CONFIG)

    def test_cli_live_with_mock_runner_exit_0(self) -> None:
        mock_runner = self.tmp / "mock_runner.py"
        mock_runner.write_text(
            "import json, sys\n"
            "spec = json.load(sys.stdin)\n"
            "assert spec['model'] == 'local-basalt'\n"
            "ok = spec['task_id'].endswith(('001', '004'))\n"
            "print(json.dumps({'success': ok, 'wall_time_sec': 30.0,"
            " 'tokens_in': 4000, 'tokens_out': 500}))\n",
            encoding="utf-8", newline="\n",
        )
        proc = self._cli("--live", "--runner-command", f'"{sys.executable}" "{mock_runner}"',
                         "--arm", "both", "--bootstrap", "5", "--json",
                         "--output-dir", str(self.tmp / "live-out"))
        self.assertEqual(proc.returncode, pilot.EXIT_OK, proc.stderr)
        payload = json.loads(proc.stdout)
        receipts = payload["receipts"]
        self.assertEqual(len(receipts), 16)
        self.assertEqual({r["runner"] for r in receipts}, {"live-adapter"})
        self.assertTrue(all(not r.get("runner_error") for r in receipts))
        successes = {r["arm"]: sum(1 for x in receipts if x["arm"] == r["arm"] and x["success"])
                     for r in receipts}
        self.assertEqual(successes, {"vanilla": 2, "wolfepack": 2})
        self.assertTrue(all(r["estimated_cost_usd"] == 0.0 for r in receipts))

    def test_cli_rehash_round_trip(self) -> None:
        copy = self.tmp / "manifest_rehash.json"
        shutil.copyfile(MANIFEST_PATH, copy)
        proc = self._cli("--manifest", str(copy), "--rehash")
        self.assertEqual(proc.returncode, pilot.EXIT_OK, proc.stderr)
        self.assertIn("re-pinned 8", proc.stdout)
        manifest = pilot.load_manifest(copy)
        self.assertEqual(pilot.grading_mismatches(manifest), [])


if __name__ == "__main__":
    unittest.main()