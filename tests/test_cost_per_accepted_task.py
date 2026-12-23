"""Hermetic tests for the cost-per-accepted-task comparison (Bead wp-oki / brg_17237b9892).

Covers ``benchmarks/metr_time_horizon/cost_comparison.py`` + the ``frontier_prices.yaml``
Starter/price extensions, extending the wp-ua5 pilot test conventions:

1. Exact cost-per-accepted-task math: failed attempts, rework/repair loops and
   escalation spend all ride in the numerator while only accepted tasks count in
   the denominator; review/repair/rotation supervision overhead from matched
   vanilla/wolfepack pairs; zero-accepted cohorts yield ``null`` (never 0, never
   ``Infinity``).
2. Cloud Pup Starter entitlement: 40h nominal vs 65% utilization bands, metered
   burst overage, and the hard separation of ``cash_overage_usd`` (incremental
   cash) from ``amortized_entitlement_usd`` (already-paid subscription share).
3. Quality-parity gating: acceptance-rate deltas in percentage points, tolerance
   boundaries, reference-arm selection.
4. Price table: ``claude-sonnet-5-6`` / ``claude-haiku-5-5`` entries present and
   ordered; local-basalt stays $0.
5. CLI: ``--dry-run --quote-frontier`` end-to-end (exit 0, Markdown + ``--json``),
   ``--receipts`` analysis of a real $0 cohort (JSONL), tampered-receipt exclusion
   (exit 2), config errors (exit 1), and proof that quoting makes zero network
   calls and zero paid calls (socket/urlopen patched to raise).

Strictly hermetic: TemporaryDirectory sandboxes, synthetic receipts, seeded
simulators, no network, no live WolfeDen/home state, zero spend.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
COST_COMPARISON_PATH = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "cost_comparison.py"
PRICES_PATH = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "frontier_prices.yaml"


def _load_module():
    spec = importlib.util.spec_from_file_location("metr_cost_comparison_under_test", COST_COMPARISON_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cc = _load_module()

LOCAL = "local-basalt"
SONNET56 = "claude-sonnet-5-6"
HAIKU = "claude-haiku-5-5"
PUP = "cloud-pup-starter"

# Sonnet-tier rates from frontier_prices.yaml (2.0 / 10.0 USD per 1M tokens).
SONNET_RATES = {"input_per_mtok": 2.0, "output_per_mtok": 10.0, "cache_read_per_mtok": 0.1}
# Starter entitlement params mirroring frontier_prices.yaml (29 / 40h / 0.65 / $0.75 per h).
STARTER = {
    "monthly_price_usd": 29.0,
    "included_hours_per_month": 40.0,
    "utilization_band": 0.65,
    "metered_burst_per_hour_usd": 0.75,
}


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("WOLFEDEN_")}
    return env


def _make_receipt(task_id: str, arm: str, success: bool, *, model: str = LOCAL,
                  tokens_in: int = 10_000, tokens_out: int = 1_000,
                  wall_time_sec: float = 60.0, duration_min: float = 10.0,
                  integrity: str = "verified", **overrides) -> dict:
    receipt = {
        "task_id": task_id,
        "arm": arm,
        "model": model,
        "human_duration_min": duration_min,
        "success": success,
        "wall_time_sec": wall_time_sec,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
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


def _api_arm(receipts: list[dict], rates: dict = SONNET_RATES, *, arm: str = "test-api",
             basis: str = "observed") -> dict:
    return cc.compute_api_arm(arm, receipts, rates, basis=basis)


class CostPerAcceptedTaskMathTests(unittest.TestCase):
    """Exact CPT math: failed attempts, rework, escalation folded into the denominator."""

    def test_failed_attempts_fold_into_accepted_task_denominator(self) -> None:
        receipts = [
            _make_receipt("t1", "vanilla", True),    # 10k in / 1k out, accepted
            _make_receipt("t2", "vanilla", True),    # accepted
            _make_receipt("t3", "vanilla", False),   # failed attempt: still spend
        ]
        stats = _api_arm(receipts)
        # per receipt: 10_000*2/1e6 + 1_000*10/1e6 = 0.03; three receipts -> 0.09
        self.assertAlmostEqual(stats["total_cost_usd"], 0.09, places=6)
        self.assertEqual(stats["n_accepted"], 2)
        # CPT = total / accepted (2), NOT total / attempts (3): failed spend rides along.
        self.assertAlmostEqual(stats["cost_per_accepted_task_usd"], 0.045, places=6)
        self.assertAlmostEqual(stats["cost_per_attempt_usd"], 0.03, places=6)
        self.assertAlmostEqual(stats["accepted_attempt_cost_usd"], 0.06, places=6)
        self.assertAlmostEqual(stats["failed_attempt_cost_usd"], 0.03, places=6)

    def test_zero_accepted_tasks_is_null_never_zero_or_infinity(self) -> None:
        receipts = [_make_receipt(f"t{i}", "vanilla", False, tokens_in=50_000) for i in range(3)]
        stats = _api_arm(receipts)
        self.assertEqual(stats["n_accepted"], 0)
        self.assertIsNone(stats["cost_per_accepted_task_usd"])
        # JSON-safe: null, not Infinity (RFC 8259) and not a misleading 0.
        payload = json.dumps(stats)
        self.assertIn('"cost_per_accepted_task_usd": null', payload)
        self.assertNotIn("Infinity", payload)
        # The spend is still accounted in the numerator fields.
        self.assertGreater(stats["total_cost_usd"], 0.0)
        self.assertIn("undefined (null)", cc.NO_ACCEPTED_NOTE)

    def test_safe_cost_per_accepted_edge_cases(self) -> None:
        self.assertIsNone(cc.safe_cost_per_accepted(12.5, 0))
        self.assertIsNone(cc.safe_cost_per_accepted(12.5, -3))
        self.assertEqual(cc.safe_cost_per_accepted(12.5, 5), 2.5)
        self.assertEqual(cc.safe_cost_per_accepted(0.0, 4), 0.0)
        self.assertIsNone(cc.safe_rate(1.0, 0))
        self.assertEqual(cc.safe_rate(1.0, 4), 0.25)

    def test_rework_repair_loop_spend_is_accounted(self) -> None:
        clean = _make_receipt("t1", "wolfepack", True)
        repair_fail = _make_receipt("t2", "wolfepack", False, repair_events=2,
                                    tokens_in=30_000, tokens_out=3_000)
        repair_pass = _make_receipt("t3", "wolfepack", True, repair_events=1)
        receipts = [clean, repair_fail, repair_pass]
        stats = _api_arm(receipts)
        self.assertEqual(stats["n_repair_loop_attempts"], 2)
        # repair_fail: 30k*2/1e6 + 3k*10/1e6 = 0.09; repair_pass: 0.03
        self.assertAlmostEqual(stats["spend_on_repair_loop_attempts_usd"], 0.12, places=6)
        self.assertEqual(stats["repair_events_total"], 3)
        # total = 0.03 + 0.09 + 0.03; CPT over 2 accepted folds the failed loop in.
        self.assertAlmostEqual(stats["total_cost_usd"], 0.15, places=6)
        self.assertAlmostEqual(stats["cost_per_accepted_task_usd"], 0.075, places=6)

    def test_escalation_rate_and_escalated_spend(self) -> None:
        receipts = [
            _make_receipt("t1", "wolfepack", True, rotation_events=1),
            _make_receipt("t2", "wolfepack", False, rotation_events=1, tokens_in=20_000),
            _make_receipt("t3", "wolfepack", True),
        ]
        stats = _api_arm(receipts)
        self.assertEqual(stats["n_escalated_attempts"], 2)
        self.assertAlmostEqual(stats["escalation_rate"], 2.0 / 3.0, places=6)
        # t1: 0.03 + t2: 20k*2/1e6 + 1k*10/1e6 = 0.05 -> 0.08
        self.assertAlmostEqual(stats["spend_on_escalated_attempts_usd"], 0.08, places=6)
        self.assertEqual(stats["rotation_events_total"], 2)

    def test_review_supervision_overhead_from_matched_pairs(self) -> None:
        vanilla = _make_receipt("t1", "vanilla", True, tokens_in=10_000, tokens_out=1_000,
                                review_events=1)
        wolfepack = _make_receipt("t1", "wolfepack", True, tokens_in=14_000, tokens_out=1_250,
                                  review_events=2)
        stats = _api_arm([vanilla, wolfepack])
        overhead = stats["supervision_overhead"]
        self.assertEqual(overhead["matched_pairs"], 1)
        self.assertEqual(overhead["tokens_in"], 4_000)
        self.assertEqual(overhead["tokens_out"], 250)
        expected = 4_000 * 2.0 / 1e6 + 250 * 10.0 / 1e6
        self.assertAlmostEqual(overhead["cost_usd"], round(expected, 6), places=6)

    def test_single_arm_cohort_overhead_is_zero_with_note(self) -> None:
        receipts = [_make_receipt("t1", "vanilla", True), _make_receipt("t2", "vanilla", True)]
        stats = _api_arm(receipts)
        overhead = stats["supervision_overhead"]
        self.assertEqual(overhead["matched_pairs"], 0)
        self.assertEqual(overhead["tokens_in"], 0)
        self.assertEqual(overhead["tokens_out"], 0)
        self.assertIn("not measurable", overhead["note"])

    def test_api_arm_matches_pilot_token_cost_convention(self) -> None:
        receipts = [
            _make_receipt("t1", "vanilla", True, tokens_in=123_456, tokens_out=7_890),
            _make_receipt("t2", "wolfepack", False, tokens_in=65_432, tokens_out=1_234),
        ]
        stats = _api_arm(receipts)
        tokens_in = sum(r["tokens_in"] for r in receipts)
        tokens_out = sum(r["tokens_out"] for r in receipts)
        expected = cc.pilot.token_cost_usd(tokens_in, tokens_out, SONNET_RATES)
        self.assertAlmostEqual(stats["total_cost_usd"], round(expected, 6), places=6)


class CloudPupStarterEntitlementTests(unittest.TestCase):
    """40h vs 65% bands, metered burst, subscription-vs-cash separation."""

    def test_yaml_starter_params_match_bead_spec(self) -> None:
        params = cc.load_starter_params(PRICES_PATH)
        self.assertEqual(params["monthly_price_usd"], 29.0)
        self.assertEqual(params["included_hours_per_month"], 40.0)
        self.assertEqual(params["utilization_band"], 0.65)
        self.assertGreater(params["metered_burst_per_hour_usd"], 0.0)

    def test_nominal_40h_band_within_entitlement_is_pure_subscription(self) -> None:
        band = cc.cloud_pup_band_cost(10.0, STARTER, band_factor=1.0, band_label="nominal")
        self.assertEqual(band["included_hours"], 40.0)
        # amortized = 29 * 10/40 = 7.25; no overage -> zero incremental cash.
        self.assertAlmostEqual(band["amortized_entitlement_usd"], 7.25, places=6)
        self.assertEqual(band["cash_overage_usd"], 0.0)
        self.assertEqual(band["overage_hours"], 0.0)
        self.assertAlmostEqual(band["total_economic_cost_usd"], 7.25, places=6)

    def test_65_utilization_band_bursts_earlier_and_charges_cash(self) -> None:
        hours = 30.0
        nominal = cc.cloud_pup_band_cost(hours, STARTER, band_factor=1.0, band_label="nominal")
        util = cc.cloud_pup_band_cost(hours, STARTER, band_factor=0.65, band_label="utilization-0.65")
        # nominal: 30h <= 40h -> amortized 29*30/40 = 21.75, no cash.
        self.assertAlmostEqual(nominal["amortized_entitlement_usd"], 21.75, places=6)
        self.assertEqual(nominal["cash_overage_usd"], 0.0)
        # util: included = 40*0.65 = 26h; 30h bursts 4h -> cash 4*0.75 = 3.0,
        # entitlement fully consumed -> amortized = full 29.
        self.assertEqual(util["included_hours"], 26.0)
        self.assertAlmostEqual(util["overage_hours"], 4.0, places=6)
        self.assertAlmostEqual(util["cash_overage_usd"], 3.0, places=6)
        self.assertAlmostEqual(util["amortized_entitlement_usd"], 29.0, places=6)
        self.assertAlmostEqual(util["total_economic_cost_usd"], 32.0, places=6)

    def test_subscription_vs_cash_overage_are_separate_fields(self) -> None:
        receipts = [
            _make_receipt("t1", "vanilla", True, wall_time_sec=3600.0),   # 1h
            _make_receipt("t2", "wolfepack", True, wall_time_sec=3600.0),  # 1h
            _make_receipt("t3", "vanilla", False, wall_time_sec=1800.0),   # 0.5h
        ]
        stats = cc.compute_cloud_pup_arm(receipts, STARTER, basis="modeled-entitlement")
        self.assertAlmostEqual(stats["wall_time_hours"], 2.5, places=6)
        # headline (nominal band): amortized 29*2.5/40 = 1.8125, zero cash overage.
        self.assertAlmostEqual(stats["amortized_entitlement_usd"], 1.8125, places=6)
        self.assertEqual(stats["cash_overage_usd"], 0.0)
        # The two concepts never collapse into one field:
        self.assertIn("cash_overage_usd", stats)
        self.assertIn("amortized_entitlement_usd", stats)
        self.assertEqual(len(stats["entitlement_bands"]), 2)
        self.assertEqual([b["band"] for b in stats["entitlement_bands"]], ["nominal", "utilization-0.65"])
        # per-accepted split of both concepts:
        self.assertAlmostEqual(stats["cost_per_accepted_task_usd"], 1.8125 / 2.0, places=6)

    def test_entitlement_is_hours_based_not_token_based(self) -> None:
        small_tokens = _make_receipt("t1", "vanilla", True, wall_time_sec=600.0,
                                     tokens_in=100, tokens_out=10)
        huge_tokens = _make_receipt("t1", "vanilla", True, wall_time_sec=600.0,
                                    tokens_in=10_000_000, tokens_out=1_000_000)
        cheap = cc.compute_cloud_pup_arm([small_tokens], STARTER, basis="x")
        pricey = cc.compute_cloud_pup_arm([huge_tokens], STARTER, basis="x")
        self.assertEqual(cheap["total_cost_usd"], pricey["total_cost_usd"])
        # tokens are still reported for cross-reference:
        self.assertEqual(pricey["tokens_in"], 10_000_000)

    def test_utilization_band_is_never_cheaper_than_nominal(self) -> None:
        for hours in (5.0, 20.0, 26.0, 30.0, 45.0):
            nominal = cc.cloud_pup_band_cost(hours, STARTER, band_factor=1.0, band_label="nominal")
            util = cc.cloud_pup_band_cost(hours, STARTER, band_factor=0.65, band_label="util")
            self.assertGreaterEqual(util["total_economic_cost_usd"],
                                    nominal["total_economic_cost_usd"],
                                    f"hours={hours}")

    def test_zero_accepted_entitlement_arm_is_null_too(self) -> None:
        receipts = [_make_receipt("t1", "vanilla", False, wall_time_sec=60.0)]
        stats = cc.compute_cloud_pup_arm(receipts, STARTER, basis="x")
        self.assertIsNone(stats["cost_per_accepted_task_usd"])
        self.assertGreater(stats["wall_time_hours"], 0.0)


class QualityParityGateTests(unittest.TestCase):
    """Acceptance-rate parity deltas and the comparability gate."""

    @staticmethod
    def _arm(name: str, rate: float) -> dict:
        return {"arm": name, "accept_rate": rate}

    def test_parity_gate_flags_arms_outside_tolerance(self) -> None:
        arms = [self._arm("strong", 0.90), self._arm("weak", 0.50)]
        reference = cc.apply_parity_gate(arms, tolerance_pp=10.0)
        self.assertEqual(reference, "strong")
        strong, weak = arms
        self.assertAlmostEqual(strong["quality_parity_delta_pp"], 0.0, places=6)
        self.assertTrue(strong["quality_parity_ok"])
        self.assertTrue(strong["comparable"])
        self.assertAlmostEqual(weak["quality_parity_delta_pp"], -40.0, places=6)
        self.assertFalse(weak["quality_parity_ok"])
        self.assertFalse(weak["comparable"])

    def test_parity_gate_within_tolerance_passes(self) -> None:
        arms = [self._arm("a", 0.90), self._arm("b", 0.85)]
        cc.apply_parity_gate(arms, tolerance_pp=10.0)
        self.assertTrue(all(a["quality_parity_ok"] and a["comparable"] for a in arms))

    def test_parity_delta_is_percentage_points(self) -> None:
        arms = [self._arm("ref", 0.9375), self._arm("other", 0.5625)]
        cc.apply_parity_gate(arms, tolerance_pp=50.0)
        self.assertAlmostEqual(arms[1]["quality_parity_delta_pp"], -37.5, places=6)

    def test_reference_defaults_to_best_rate_then_alphabetical(self) -> None:
        self.assertEqual(cc.quality_reference_arm([self._arm("b", 0.5), self._arm("a", 0.8)]), "a")
        self.assertEqual(cc.quality_reference_arm([self._arm("z", 0.7), self._arm("y", 0.7)]), "y")

    def test_unknown_reference_arm_raises(self) -> None:
        with self.assertRaises(cc.PilotError):
            cc.apply_parity_gate([self._arm("a", 0.5)], tolerance_pp=10.0, reference="ghost")

    def test_parity_failure_surfaces_in_comparison_warnings(self) -> None:
        # Zero tolerance + dry-run replay: arms with different simulated acceptance
        # rates must each raise a "not comparable as equivalent work" warning.
        result = cc.run_comparison(quote_frontier=True, seed=20261223, parity_tolerance_pp=0.0)
        joined = "\n".join(result["warnings"])
        self.assertIn("quality parity FAILED", joined)
        self.assertIn("not comparable as equivalent work", joined)
        self.assertIn("small sample", joined)
        self.assertFalse(all(a["comparable"] for a in result["arms"] if a["arm"] != result["quality_reference_arm"]))


class PriceTableTests(unittest.TestCase):
    """frontier_prices.yaml carries the wp-oki arms explicitly."""

    def setUp(self) -> None:
        self.prices = cc.pilot.load_prices(PRICES_PATH)

    def test_sonnet_5_6_and_haiku_5_5_present_and_ordered(self) -> None:
        self.assertIn(SONNET56, self.prices)
        self.assertIn(HAIKU, self.prices)
        # Pilot compatibility: the wp-ua5 arms must survive the extension.
        self.assertIn("claude-sonnet-5-5", self.prices)
        sonnet, haiku = self.prices[SONNET56], self.prices[HAIKU]
        self.assertGreater(sonnet["input_per_mtok"], haiku["input_per_mtok"])
        self.assertGreater(sonnet["output_per_mtok"], haiku["output_per_mtok"])
        self.assertGreater(sonnet["input_per_mtok"], 0.0)
        self.assertGreater(sonnet["output_per_mtok"], 0.0)

    def test_local_basalt_stays_zero_marginal(self) -> None:
        rates = self.prices[LOCAL]
        self.assertEqual(rates["input_per_mtok"], 0.0)
        self.assertEqual(rates["output_per_mtok"], 0.0)

    def test_yaml_documents_sources_and_verification_dates(self) -> None:
        text = PRICES_PATH.read_text(encoding="utf-8")
        self.assertIn("2026-12-23", text)  # verification date note
        self.assertIn("recommender.py", text)  # catalog source note
        self.assertNotIn("\r", text)  # LF endings
        self.assertFalse(text.startswith("﻿"))  # no BOM


class DryRunCliTests(unittest.TestCase):
    """--dry-run / --quote-frontier / --receipts CLI behavior, zero spend."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-oki-cli-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _cli(self, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(COST_COMPARISON_PATH), *args]
        return subprocess.run(cmd, cwd=str(REPO_ROOT), env=_clean_env(),
                              capture_output=True, text=True, timeout=timeout)

    def test_cli_dry_run_quote_frontier_exit_0_markdown_table(self) -> None:
        proc = self._cli("--dry-run", "--quote-frontier", "--seed", "20261223",
                         "--output-dir", str(self.tmp / "out"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for marker in ("paid calls executed: 0", "$ / accepted task", LOCAL, PUP,
                       SONNET56, HAIKU, "Cash overage"):
            self.assertIn(marker, proc.stdout)
        self.assertIn("Amortized entitlement", proc.stdout)
        self.assertTrue((self.tmp / "out" / "cost_comparison.json").exists())

    def test_cli_json_flag_machine_output(self) -> None:
        proc = self._cli("--dry-run", "--quote-frontier", "--json", "--seed", "7")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["paid_calls_executed"], 0)
        self.assertEqual(payload["mode"], "dry-run")
        arm_names = {a["arm"] for a in payload["arms"]}
        for canonical in cc.CANONICAL_ARMS:
            self.assertIn(canonical, arm_names)
        pup = next(a for a in payload["arms"] if a["arm"] == PUP)
        self.assertEqual(len(pup["entitlement_bands"]), 2)
        self.assertIn("quality_reference_arm", payload)
        self.assertEqual(payload["summary"]["exit_code"], 0)

    def test_cli_dry_run_and_receipts_mutually_exclusive_exit_1(self) -> None:
        proc = self._cli("--dry-run", "--receipts", "nonexistent.jsonl")
        self.assertEqual(proc.returncode, cc.EXIT_CONFIG)
        self.assertIn("mutually exclusive", proc.stderr)

    def test_cli_missing_receipts_file_exit_1(self) -> None:
        proc = self._cli("--receipts", str(self.tmp / "nope.jsonl"))
        self.assertEqual(proc.returncode, cc.EXIT_CONFIG)
        self.assertIn("not found", proc.stderr)

    def test_cli_receipts_jsonl_real_cohort_analysis(self) -> None:
        receipts = [
            _make_receipt("wp-ua5-se-001", "vanilla", True, wall_time_sec=120.0,
                          tokens_in=20_000, tokens_out=2_000),
            _make_receipt("wp-ua5-se-001", "wolfepack", True, wall_time_sec=180.0,
                          tokens_in=28_000, tokens_out=2_500, review_events=1),
            _make_receipt("wp-ua5-se-002", "vanilla", False, wall_time_sec=900.0,
                          tokens_in=30_000, tokens_out=3_000),
            _make_receipt("wp-ua5-se-002", "wolfepack", True, wall_time_sec=300.0,
                          tokens_in=42_000, tokens_out=3_500, repair_events=1),
        ]
        path = self.tmp / "cohort.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in receipts) + "\n",
                        encoding="utf-8", newline="\n")
        proc = self._cli("--receipts", str(path), "--quote-frontier", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "receipts")
        arms = {a["arm"]: a for a in payload["arms"]}
        local = arms[LOCAL]
        # observed local arm: 4 attempts, 3 accepted, $0 marginal.
        self.assertEqual(local["basis"], "observed")
        self.assertEqual(local["n_attempts"], 4)
        self.assertEqual(local["n_accepted"], 3)
        self.assertAlmostEqual(local["total_cost_usd"], 0.0, places=6)
        self.assertAlmostEqual(local["cost_per_accepted_task_usd"], 0.0, places=6)
        # capability-neutral quote: frontier acceptance equals observed acceptance.
        sonnet = arms[SONNET56]
        self.assertEqual(sonnet["basis"], "modeled-quote")
        self.assertEqual(sonnet["n_accepted"], local["n_accepted"])
        # hand-computed sonnet quote: total tokens x 2.0/10.0 per M.
        tokens_in = sum(r["tokens_in"] for r in receipts)
        tokens_out = sum(r["tokens_out"] for r in receipts)
        expected = tokens_in * 2.0 / 1e6 + tokens_out * 10.0 / 1e6
        self.assertAlmostEqual(sonnet["total_cost_usd"], round(expected, 6), places=6)
        self.assertAlmostEqual(sonnet["cost_per_accepted_task_usd"],
                               round(expected / 3.0, 6), places=6)
        # cloud-pup entitlement over observed hours: (120+180+900+300)/3600 = 0.4166h.
        pup = arms[PUP]
        self.assertEqual(pup["basis"], "modeled-entitlement")
        self.assertAlmostEqual(pup["wall_time_hours"], 1500.0 / 3600.0, places=4)
        self.assertAlmostEqual(pup["amortized_entitlement_usd"],
                               round(29.0 * (1500.0 / 3600.0) / 40.0, 6), places=6)
        self.assertEqual(pup["cash_overage_usd"], 0.0)

    def test_cli_tampered_receipt_excluded_and_exit_2(self) -> None:
        receipts = [
            _make_receipt("t1", "vanilla", True),
            _make_receipt("t2", "vanilla", True, integrity="tampered", tokens_in=999_999),
        ]
        path = self.tmp / "tampered.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in receipts) + "\n",
                        encoding="utf-8", newline="\n")
        proc = self._cli("--receipts", str(path), "--json")
        self.assertEqual(proc.returncode, cc.EXIT_INTEGRITY)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["integrity_counts"]["tampered"], 1)
        local = next(a for a in payload["arms"] if a["arm"] == LOCAL)
        # tampered receipt excluded: 1 attempt, 1 accepted — the 999_999 tokens never count.
        self.assertEqual(local["n_attempts"], 1)
        self.assertEqual(local["tokens_in"], 10_000)

    def test_cli_unpriced_model_in_receipts_exit_1(self) -> None:
        path = self.tmp / "unpriced.jsonl"
        path.write_text(json.dumps(_make_receipt("t1", "vanilla", True, model="gpt-9-unpriced")) + "\n",
                        encoding="utf-8", newline="\n")
        proc = self._cli("--receipts", str(path))
        self.assertEqual(proc.returncode, cc.EXIT_CONFIG)
        self.assertIn("price table", proc.stderr)

    def test_cli_all_receipts_unverified_exit_1(self) -> None:
        path = self.tmp / "skipped.jsonl"
        path.write_text(json.dumps(_make_receipt("t1", "vanilla", True, integrity="skipped")) + "\n",
                        encoding="utf-8", newline="\n")
        proc = self._cli("--receipts", str(path))
        self.assertEqual(proc.returncode, cc.EXIT_CONFIG)
        self.assertIn("no verified receipts", proc.stderr)


class HermeticAndDeterminismTests(unittest.TestCase):
    """Zero network, zero paid calls, seeded determinism."""

    def test_comparison_makes_zero_network_calls(self) -> None:
        def _boom(*args, **kwargs):
            raise AssertionError("network access attempted during cost comparison")

        with mock.patch("socket.socket", side_effect=_boom), \
                mock.patch("socket.create_connection", side_effect=_boom), \
                mock.patch("urllib.request.urlopen", side_effect=_boom):
            result = cc.run_comparison(quote_frontier=True, seed=20261223)
        self.assertEqual(result["paid_calls_executed"], 0)
        self.assertTrue(result["authorization_required"])
        self.assertIn("CEO", result["authorization_note"])

    def test_dry_run_deterministic_per_seed(self) -> None:
        def _stable(payload: dict) -> str:
            payload.pop("generated_utc", None)
            # the pilot run_id embeds a wall-clock timestamp; it is metadata, not economics
            payload["cohort"].pop("run_id", None)
            return json.dumps(payload, sort_keys=True)

        first = cc.run_comparison(quote_frontier=True, seed=4242)
        second = cc.run_comparison(quote_frontier=True, seed=4242)
        self.assertEqual(_stable(first), _stable(second))
        # a different seed re-draws the simulated acceptance (fixtures only):
        other = cc.run_comparison(quote_frontier=True, seed=99)
        accepted_a = {a["arm"]: a["n_accepted"] for a in first["arms"]}
        accepted_b = {a["arm"]: a["n_accepted"] for a in other["arms"]}
        self.assertEqual(sorted(accepted_a), sorted(accepted_b))

    def test_dry_run_result_schema_complete(self) -> None:
        result = cc.run_comparison(quote_frontier=True, seed=20261223)
        for key in ("generated_utc", "bead", "mode", "cohort", "integrity_counts",
                    "prices_usd_per_mtok", "cloud_pup_starter_params", "quality_reference_arm",
                    "arms", "warnings", "small_sample_warning", "methodology_doc", "summary"):
            self.assertIn(key, result)
        self.assertEqual(result["bead"], "wp-oki")
        self.assertTrue(result["small_sample_warning"])  # 8-task pilot manifest
        for arm in result["arms"]:
            for field in ("arm", "kind", "basis", "n_attempts", "n_accepted", "accept_rate",
                          "total_cost_usd", "cost_per_accepted_task_usd", "quality_parity_delta_pp",
                          "quality_parity_ok", "comparable", "review_events_total",
                          "escalation_rate", "supervision_overhead"):
                self.assertIn(field, arm)
        json.dumps(result)  # fully JSON-serializable (no Infinity/NaN)

    def test_cloud_pup_reuses_served_model_horizon_factor(self) -> None:
        self.assertIn(cc.ARM_CLOUD_PUP, cc.MODEL_HORIZON_FACTOR)
        self.assertEqual(
            cc.MODEL_HORIZON_FACTOR[cc.ARM_CLOUD_PUP],
            cc.MODEL_HORIZON_FACTOR[cc.CLOUD_PUP_SERVED_MODEL],
        )


if __name__ == "__main__":
    unittest.main()