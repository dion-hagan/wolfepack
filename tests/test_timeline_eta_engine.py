#!/usr/bin/env python3
"""Hermetic tests for wp-fqr.1: Aggressive p35 Bead ETA Engine & What-If Critical-Path Forecast.

Covers:
1. Empty history priors (bug 6m, task 18m, feature 26m) and empty calibration stats.
2. Rolling 60d winsorized p35 outlier rejection (10h idle / 10s typo / >60d stale).
3. Complexity multiplier cap (0.6x-1.8x), manual estimated_minutes override, and
   live Basalt saturation / TPS speed_factor scaling.
4. Dependency chains (A -> B -> C critical path vs parallel D, E), blocked_by_ids,
   schedule_state classification, epic rollups, and cycle safety.
5. What-If +1 / N Beta pull-forward deltas (parallel queue vs serialized DAG chain,
   default current_betas + 1, cap at 12, invalid ValueError, what_if < current).
6. Calibration ratio (median actual / est, outlier resistance, ignores >60d and epics).
7. Strict ISO-8601 UTC Z formatting on every emitted timestamp field.
8. Live hermetic HTTP tests via _BeadShowHttpHarness (GET /api/beads?enriched=1,
   GET /api/beads/<id>, key-set preservation, timeline_summary schema, HTTP 400s).

Hermeticity: installs ``tests._isolation`` sandbox before importing any WolfeDen
backend module; never touches live ``~/.wolfepack`` or ``:4100``.
"""
from __future__ import annotations

import copy
import datetime
import pathlib
import re
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)

LIST_WOLFEDEN_KEYS = frozenset(
    {"link", "threads", "active_beta", "pr", "pack_id", "epic_rollup", "eta"}
)
SINGLE_WOLFEDEN_KEYS = LIST_WOLFEDEN_KEYS | frozenset({"logstat"})
TIMELINE_SUMMARY_KEYS = frozenset(
    {
        "generated_at_utc",
        "current_betas",
        "what_if_betas",
        "current_finish_utc",
        "what_if_finish_utc",
        "total_pull_forward_min",
        "horizon_min",
        "calibration_ratio",
        "calibration_samples",
        "critical_path_ids",
    }
)

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402

from tests.test_bead_show_page import _BeadShowHttpHarness  # noqa: E402
from tests.test_beads_store import _fake_bead  # noqa: E402


def _iso(dt: datetime.datetime) -> str:
    return (
        dt.astimezone(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _neutral_bead(
    bead_id: str,
    *,
    issue_type: str = "task",
    status: str = "open",
    priority: int = 2,
    depends_on: list[str] | None = None,
    dependencies: list[dict] | None = None,
    estimated_minutes: float | None = None,
    started_at: str | None = None,
    closed_at: str | None = None,
    created_at: str = "2026-12-20T10:00:00Z",
    labels: list[str] | None = None,
    description: str | None = None,
    project_id: str = "proj-tl",
) -> dict:
    # 300 chars lands cleanly in the 0.0 description-size bucket (neutral 1.0x multiplier).
    desc = description if description is not None else ("x" * 300)
    b = _fake_bead(
        bead_id,
        status=status,
        issue_type=issue_type,
        priority=priority,
        depends_on=depends_on,
        dependencies=dependencies,
        created_at=created_at,
        description=desc,
        labels=labels or [],
    )
    if estimated_minutes is not None:
        b["estimated_minutes"] = estimated_minutes
    if started_at is not None:
        b["started_at"] = started_at
    if closed_at is not None:
        b["closed_at"] = closed_at
    b["_project_id"] = project_id
    return b


def _closed_sample(
    bead_id: str,
    *,
    minutes: float,
    issue_type: str = "task",
    days_ago: float = 2.0,
    estimated_minutes: float | None = None,
    project_id: str = "proj-tl",
    description: str | None = None,
) -> dict:
    closed_dt = NOW - datetime.timedelta(days=days_ago)
    started_dt = closed_dt - datetime.timedelta(minutes=minutes)
    return _neutral_bead(
        bead_id,
        issue_type=issue_type,
        status="closed",
        started_at=_iso(started_dt),
        closed_at=_iso(closed_dt),
        estimated_minutes=estimated_minutes,
        project_id=project_id,
        description=description,
    )


def _assert_iso_z(tc: unittest.TestCase, val: object, field: str) -> None:
    tc.assertIsInstance(val, str, f"{field} must be str, got {type(val).__name__}")
    tc.assertRegex(str(val), Z_RE, f"{field} must be strict ISO-8601 UTC Z, got {val!r}")


# ---------------------------------------------------------------------------
# 1. Priors, p35 outlier rejection, complexity, manual override, fleet speed
# ---------------------------------------------------------------------------


class TestPriorsP35ComplexityAndFleetSpeed(unittest.TestCase):
    def test_empty_history_priors_and_empty_calibration(self):
        bug = _neutral_bead("wp-b1", issue_type="bug")
        task = _neutral_bead("wp-t1", issue_type="task")
        feat = _neutral_bead("wp-f1", issue_type="feature")
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}

        etas = _beads_store.compute_beads_eta(
            [bug, task, feat], fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        self.assertEqual(etas["wp-b1"]["baseline_minutes"], 6.0)
        self.assertEqual(etas["wp-t1"]["baseline_minutes"], 18.0)
        self.assertEqual(etas["wp-f1"]["baseline_minutes"], 26.0)
        self.assertEqual(etas["wp-b1"]["baseline_source"], "prior")
        self.assertEqual(etas["wp-b1"]["duration_min"], 6.0)

        cal = _beads_store.compute_calibration_stats(
            [bug, task, feat], project_key="proj-tl", now=NOW
        )
        self.assertIsNone(cal["calibration_ratio"])
        self.assertEqual(cal["calibration_samples"], 0)
        self.assertEqual(cal["sample_count"], 0)

    def test_rolling_60d_winsorized_p35_rejects_outliers_and_stale(self):
        samples = [
            _closed_sample(f"wp-ok-{i}", minutes=12.0 + i, issue_type="task", days_ago=i + 1)
            for i in range(8)
        ]
        # Extreme outliers (10h overnight idle, 10s typo) and >60d stale sample
        samples.append(_closed_sample("wp-idle", minutes=600.0, issue_type="task", days_ago=3))
        samples.append(_closed_sample("wp-typo", minutes=0.17, issue_type="task", days_ago=4))
        samples.append(_closed_sample("wp-stale", minutes=200.0, issue_type="task", days_ago=65))

        baselines = _beads_store.build_eta_baselines(
            samples, project_key="proj-tl", now=NOW
        )
        key = ("proj-tl", "task")
        self.assertIn(key, baselines)
        row = baselines[key]
        # Stale >60d bead excluded -> 10 samples (8 normal + 2 extreme)
        self.assertEqual(row["sample_count"], 10)
        self.assertEqual(row["source"], "p35")
        # Winsorized p35 stays tightly clustered with the real samples, not pulled by 600m or 0.17m
        self.assertGreater(row["p35_minutes"], 10.0)
        self.assertLess(row["p35_minutes"], 20.0)

    def test_complexity_cap_manual_override_and_fleet_speed_scaling(self):
        tiny = _neutral_bead(
            "wp-tiny",
            issue_type="task",
            description="tiny",
            labels=["trivial", "typo"],
        )
        huge = _neutral_bead(
            "wp-huge",
            issue_type="task",
            description=("deep architecture spec " * 200)
            + "\n"
            + "\n".join(f"- [ ] item {i}" for i in range(12)),
            labels=["complex", "architecture", "ui", "backend"],
        )
        mult_tiny, _ = _beads_store.compute_bead_complexity_multiplier(tiny)
        mult_huge, _ = _beads_store.compute_bead_complexity_multiplier(
            huge, blockers_count=3, dependents_count=3
        )
        self.assertEqual(mult_tiny, 0.6)
        self.assertEqual(mult_huge, 1.8)

        # Live Basalt saturation + TPS telemetry -> speed_factor > 1.0
        saturated_sessions = [
            {
                "id": f"p-{i}",
                "role": "pup",
                "status": "running",
                "model": "qwen-nvfp4",
                "stats": {"tokens_per_sec": 45.0},
            }
            for i in range(4)
        ]
        fleet_ctx = _fleet_planner.compute_fleet_eta_context(
            sessions=saturated_sessions,
            basalt_online=True,
            policy={"basalt_pup_cap": 4, "allow_openrouter_spillover": False},
            now_epoch=NOW.timestamp(),
        )
        self.assertIn("current_betas", fleet_ctx)
        self.assertIn("default_what_if_betas", fleet_ctx)
        self.assertEqual(fleet_ctx["max_what_if_betas"], _fleet_planner.MAX_WHAT_IF_BETAS)
        self.assertGreater(fleet_ctx["speed_factor"], 1.0)

        normal = _neutral_bead("wp-norm", issue_type="task")
        manual = _neutral_bead("wp-man", issue_type="task", estimated_minutes=33.0)
        etas = _beads_store.compute_beads_eta(
            [normal, manual], fleet_ctx=fleet_ctx, project_id="proj-tl", now=NOW
        )
        self.assertAlmostEqual(
            etas["wp-norm"]["duration_min"],
            round(18.0 * fleet_ctx["speed_factor"], 1),
            places=1,
        )
        # Manual override bypasses both model baseline and fleet speed_factor
        self.assertTrue(etas["wp-man"]["manual_override"])
        self.assertEqual(etas["wp-man"]["duration_min"], 33.0)
        self.assertEqual(etas["wp-man"]["active_minutes"], 33.0)


# ---------------------------------------------------------------------------
# 2. Critical-path DAG, states, rollups, cycle safety
# ---------------------------------------------------------------------------


class TestCriticalPathDagAndStates(unittest.TestCase):
    def test_chain_critical_path_vs_parallel_and_states(self):
        # Closed dep should NOT appear in blocked_by_ids or keep A blocked
        done_dep = _neutral_bead("wp-done", status="closed")
        # Chain A -> B -> C (60m critical path)
        a = _neutral_bead(
            "wp-a",
            estimated_minutes=20.0,
            status="in_progress",
            started_at=_iso(NOW),
            dependencies=[
                {"type": "blocks", "depends_on_id": "wp-done"},
                {"type": "parent-child", "depends_on_id": "wp-ep"},
            ],
        )
        b = _neutral_bead("wp-b", estimated_minutes=20.0, depends_on=["wp-a"])
        c = _neutral_bead("wp-c", estimated_minutes=20.0, depends_on=["wp-b"])
        # Shorter parallelizable beads D, E
        d = _neutral_bead("wp-d", estimated_minutes=10.0)
        e = _neutral_bead("wp-e", estimated_minutes=15.0)
        epic = _fake_bead("wp-ep", issue_type="epic", title="Initiative: Chain")
        rows = [epic, done_dep, a, b, c, d, e]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}

        etas = _beads_store.compute_beads_eta(
            rows, all_beads=rows, fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        for cid in ("wp-a", "wp-b", "wp-c"):
            self.assertTrue(etas[cid]["is_critical_path"], cid)
        for pid in ("wp-d", "wp-e"):
            self.assertFalse(etas[pid]["is_critical_path"], pid)

        self.assertEqual(etas["wp-a"]["blocked_by_ids"], [])
        self.assertEqual(etas["wp-b"]["blocked_by_ids"], ["wp-a"])
        self.assertEqual(etas["wp-c"]["blocked_by_ids"], ["wp-b"])

        self.assertEqual(etas["wp-done"]["schedule_state"], "closed")
        self.assertIsNone(etas["wp-done"]["current_finish_utc"])
        self.assertIsNone(etas["wp-done"]["what_if_finish_utc"])
        self.assertEqual(etas["wp-a"]["schedule_state"], "in_flight")
        self.assertEqual(etas["wp-b"]["schedule_state"], "blocked")
        self.assertEqual(etas["wp-d"]["schedule_state"], "queued")

        # Epic rollup sees critical child wp-a
        self.assertTrue(etas["wp-ep"]["is_critical_path"])
        self.assertEqual(etas["wp-ep"]["schedule_state"], "in_flight")

        # Summary critical_path_ids ordered deterministically
        enriched = []
        for r in rows:
            rc = copy.deepcopy(r)
            rc["wolfeden"] = {"eta": etas[r["id"]]}
            enriched.append(rc)
        summary = _beads_store.build_timeline_summary(
            enriched, all_beads=rows, fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        self.assertEqual(summary["critical_path_ids"], ["wp-a", "wp-b", "wp-c"])
        self.assertEqual(set(summary.keys()), TIMELINE_SUMMARY_KEYS)

    def test_cycle_safe_dag_scheduler(self):
        x = _neutral_bead("wp-x", estimated_minutes=15.0, depends_on=["wp-y"])
        y = _neutral_bead("wp-y", estimated_minutes=20.0, depends_on=["wp-x"])
        rows = [x, y]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta(
            rows, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=3
        )
        for bid in ("wp-x", "wp-y"):
            e = etas[bid]
            self.assertGreaterEqual(e["current_end_offset_min"], e["current_start_offset_min"])
            self.assertGreaterEqual(e["what_if_end_offset_min"], e["what_if_start_offset_min"])
            _assert_iso_z(self, e["current_finish_utc"], "current_finish_utc")
            _assert_iso_z(self, e["what_if_finish_utc"], "what_if_finish_utc")

    def test_explicit_blocked_status_without_deps(self):
        solo_blocked = _neutral_bead("wp-blk", status="blocked", estimated_minutes=12.0)
        etas = _beads_store.compute_beads_eta(
            [solo_blocked], fleet_ctx={"speed_factor": 1.0, "current_betas": 2}, now=NOW
        )
        self.assertEqual(etas["wp-blk"]["schedule_state"], "blocked")
        self.assertEqual(etas["wp-blk"]["blocked_by_ids"], [])

    def test_contention_aware_critical_path_equal_and_uneven_independent_beads(self):
        # 4 equal-length independent beads under current_betas=2 -> one makespan lane
        # (2 beads, NOT all 4) is flagged critical; non-critical epic stays False.
        ep_crit = _fake_bead("wp-ep-crit", issue_type="epic", title="Initiative: Lane 0")
        ep_slack = _fake_bead("wp-ep-slack", issue_type="epic", title="Initiative: Lane 1")
        eq_rows = [
            ep_crit,
            ep_slack,
            _neutral_bead(
                "wp-eq0",
                estimated_minutes=20.0,
                priority=0,
                dependencies=[{"type": "parent-child", "depends_on_id": "wp-ep-crit"}],
            ),
            _neutral_bead(
                "wp-eq1",
                estimated_minutes=20.0,
                priority=1,
                dependencies=[{"type": "parent-child", "depends_on_id": "wp-ep-slack"}],
            ),
            _neutral_bead(
                "wp-eq2",
                estimated_minutes=20.0,
                priority=2,
                dependencies=[{"type": "parent-child", "depends_on_id": "wp-ep-crit"}],
            ),
            _neutral_bead(
                "wp-eq3",
                estimated_minutes=20.0,
                priority=3,
                dependencies=[{"type": "parent-child", "depends_on_id": "wp-ep-slack"}],
            ),
        ]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta(
            eq_rows, all_beads=eq_rows, fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        crit_non_epics = [
            bid
            for bid in ("wp-eq0", "wp-eq1", "wp-eq2", "wp-eq3")
            if etas[bid]["is_critical_path"]
        ]
        self.assertEqual(crit_non_epics, ["wp-eq0", "wp-eq2"])
        self.assertTrue(etas["wp-ep-crit"]["is_critical_path"])
        self.assertFalse(etas["wp-ep-slack"]["is_critical_path"])

        # Uneven independent beads [20, 20, 20, 10] at M=2 -> 40m lane critical, 30m lane slack
        uneven = [
            _neutral_bead("wp-u0", estimated_minutes=20.0, priority=0),
            _neutral_bead("wp-u1", estimated_minutes=20.0, priority=1),
            _neutral_bead("wp-u2", estimated_minutes=20.0, priority=2),
            _neutral_bead("wp-u3", estimated_minutes=10.0, priority=3),
        ]
        u_etas = _beads_store.compute_beads_eta(
            uneven, all_beads=uneven, fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        self.assertTrue(u_etas["wp-u0"]["is_critical_path"])
        self.assertTrue(u_etas["wp-u2"]["is_critical_path"])
        self.assertFalse(u_etas["wp-u1"]["is_critical_path"])
        self.assertFalse(u_etas["wp-u3"]["is_critical_path"])

        # Diamond DAG: A(10) -> B1(30) -> D(10) vs A(10) -> B2(15) -> D(10)
        da = _neutral_bead("wp-da", estimated_minutes=10.0, priority=0)
        db1 = _neutral_bead("wp-db1", estimated_minutes=30.0, priority=1, depends_on=["wp-da"])
        db2 = _neutral_bead("wp-db2", estimated_minutes=15.0, priority=1, depends_on=["wp-da"])
        dd = _neutral_bead("wp-dd", estimated_minutes=10.0, priority=2, depends_on=["wp-db1", "wp-db2"])
        d_rows = [da, db1, db2, dd]
        d_etas = _beads_store.compute_beads_eta(
            d_rows, all_beads=d_rows, fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        d_enriched = [dict(r, wolfeden={"eta": d_etas[r["id"]]}) for r in d_rows]
        d_summary = _beads_store.build_timeline_summary(
            d_enriched, all_beads=d_rows, fleet_ctx=fleet, project_id="proj-tl", now=NOW
        )
        self.assertEqual(d_summary["critical_path_ids"], ["wp-da", "wp-db1", "wp-dd"])
        self.assertFalse(d_etas["wp-db2"]["is_critical_path"])


# ---------------------------------------------------------------------------
# 3. What-If +1 / N Beta pull-forward & validation
# ---------------------------------------------------------------------------


class TestWhatIfPullForwardAndValidation(unittest.TestCase):
    def test_parallel_queue_pull_forward_and_horizon(self):
        rows = [
            _neutral_bead(f"wp-p{i}", estimated_minutes=20.0, priority=i)
            for i in range(4)
        ]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta(
            rows, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=4
        )
        # First 2 run at 0..20 under both; tail 2 pull forward from 20..40 to 0..20
        self.assertEqual(etas["wp-p0"]["pull_forward_min"], 0.0)
        self.assertEqual(etas["wp-p1"]["pull_forward_min"], 0.0)
        self.assertEqual(etas["wp-p2"]["pull_forward_min"], 20.0)
        self.assertEqual(etas["wp-p3"]["pull_forward_min"], 20.0)

        enriched = [dict(r, wolfeden={"eta": etas[r["id"]]}) for r in rows]
        summary = _beads_store.build_timeline_summary(
            enriched, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=4
        )
        self.assertEqual(summary["current_betas"], 2)
        self.assertEqual(summary["what_if_betas"], 4)
        self.assertEqual(summary["total_pull_forward_min"], 20.0)
        self.assertEqual(summary["horizon_min"], 40.0)

    def test_serialized_chain_has_zero_pull_forward(self):
        a = _neutral_bead("wp-s1", estimated_minutes=20.0)
        b = _neutral_bead("wp-s2", estimated_minutes=20.0, depends_on=["wp-s1"])
        c = _neutral_bead("wp-s3", estimated_minutes=20.0, depends_on=["wp-s2"])
        rows = [a, b, c]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta(
            rows, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=4
        )
        for bid in ("wp-s1", "wp-s2", "wp-s3"):
            self.assertEqual(etas[bid]["pull_forward_min"], 0.0)
        enriched = [dict(r, wolfeden={"eta": etas[r["id"]]}) for r in rows]
        summary = _beads_store.build_timeline_summary(
            enriched, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=4
        )
        self.assertEqual(summary["total_pull_forward_min"], 0.0)
        self.assertEqual(summary["horizon_min"], 60.0)

    def test_what_if_defaults_cap_and_invalid_values(self):
        self.assertIsNone(_beads_store.validate_what_if_betas(None))
        self.assertIsNone(_beads_store.validate_what_if_betas("   "))
        self.assertEqual(_beads_store.validate_what_if_betas("4"), 4)
        self.assertEqual(_beads_store.validate_what_if_betas(99), 12)
        self.assertEqual(_fleet_planner.normalize_what_if_betas(None, 2), 3)
        self.assertEqual(_fleet_planner.normalize_what_if_betas(None, 12), 12)
        self.assertEqual(_fleet_planner.normalize_what_if_betas(99, 2), 12)

        for bad in (0, -1, "0", "-5", "abc", "2.5", 1.5, True, False):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    _beads_store.validate_what_if_betas(bad)
                with self.assertRaises(ValueError):
                    _fleet_planner.normalize_what_if_betas(bad, 2)

        # Default what_if_betas is min(12, current_betas + 1)
        row = _neutral_bead("wp-d1", estimated_minutes=10.0)
        etas = _beads_store.compute_beads_eta(
            [row], fleet_ctx={"speed_factor": 1.0, "current_betas": 3}, now=NOW
        )
        self.assertEqual(etas["wp-d1"]["current_betas"], 3)
        self.assertEqual(etas["wp-d1"]["what_if_betas"], 4)

    def test_what_if_lower_than_current_clamps_pull_forward_and_extends_horizon(self):
        rows = [
            _neutral_bead(f"wp-l{i}", estimated_minutes=20.0, priority=i)
            for i in range(4)
        ]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta(
            rows, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=1
        )
        for bid in ("wp-l0", "wp-l1", "wp-l2", "wp-l3"):
            self.assertEqual(etas[bid]["pull_forward_min"], 0.0)
        enriched = [dict(r, wolfeden={"eta": etas[r["id"]]}) for r in rows]
        summary = _beads_store.build_timeline_summary(
            enriched, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=1
        )
        self.assertEqual(summary["total_pull_forward_min"], 0.0)
        # current makespan = 40m, what_if makespan (1 worker) = 80m
        self.assertEqual(summary["horizon_min"], 80.0)


# ---------------------------------------------------------------------------
# 4. Calibration ratio & strict UTC Z formatting
# ---------------------------------------------------------------------------


class TestCalibrationAndUtcFormatting(unittest.TestCase):
    def test_calibration_median_outlier_resistance_and_filters(self):
        rows = [
            # Manual estimate 10m, actual 12m -> ratio 1.2
            _closed_sample("wp-c1", minutes=12.0, estimated_minutes=10.0, days_ago=1),
            # Manual estimate 10m, actual 15m -> ratio 1.5
            _closed_sample("wp-c2", minutes=15.0, estimated_minutes=10.0, days_ago=2),
            # Manual estimate 10m, actual 10m -> ratio 1.0
            _closed_sample("wp-c3", minutes=10.0, estimated_minutes=10.0, days_ago=3),
            # Huge outlier (actual 200m vs est 10m -> ratio 20.0) shouldn't dominate median
            _closed_sample("wp-c4", minutes=200.0, estimated_minutes=10.0, days_ago=4),
            # Tiny outlier (actual 1m vs est 10m -> ratio 0.1)
            _closed_sample("wp-c5", minutes=1.0, estimated_minutes=10.0, days_ago=5),
            # Ignored: >60d stale
            _closed_sample("wp-stale", minutes=99.0, estimated_minutes=10.0, days_ago=62),
            # Ignored: epic
            _closed_sample(
                "wp-epic", issue_type="epic", minutes=50.0, estimated_minutes=10.0, days_ago=1
            ),
        ]
        # Sorted ratios of the 5 included beads: [0.1, 1.0, 1.2, 1.5, 20.0] -> median 1.2
        cal = _beads_store.compute_calibration_stats(rows, project_key="proj-tl", now=NOW)
        self.assertEqual(cal["calibration_samples"], 5)
        self.assertEqual(cal["sample_count"], 5)
        self.assertEqual(cal["calibration_ratio"], 1.2)

    def test_all_emitted_timestamps_are_strict_iso_utc_z(self):
        rows = [
            _neutral_bead("wp-u1", estimated_minutes=15.0),
            _neutral_bead("wp-u2", estimated_minutes=20.0, depends_on=["wp-u1"]),
            _closed_sample("wp-u3", minutes=18.0, estimated_minutes=18.0, days_ago=1),
        ]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta(
            rows, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=3
        )
        for bid in ("wp-u1", "wp-u2"):
            e = etas[bid]
            for key in (
                "computed_at",
                "estimated_landing_at",
                "current_finish_utc",
                "what_if_finish_utc",
            ):
                _assert_iso_z(self, e[key], f"{bid}.{key}")

        enriched = [dict(r, wolfeden={"eta": etas[r["id"]]}) for r in rows]
        summary = _beads_store.build_timeline_summary(
            enriched, all_beads=rows, fleet_ctx=fleet, now=NOW, what_if_betas=3
        )
        for key in ("generated_at_utc", "current_finish_utc", "what_if_finish_utc"):
            _assert_iso_z(self, summary[key], f"timeline_summary.{key}")


# ---------------------------------------------------------------------------
# 5. Live hermetic HTTP tests
# ---------------------------------------------------------------------------


class TestTimelineHttpRoutes(_BeadShowHttpHarness):
    def test_list_and_single_bead_what_if_parity_and_validation(self):
        rows = [
            _neutral_bead(f"wp-h{i}", estimated_minutes=20.0, priority=i, project_id=self.pid)
            for i in range(4)
        ]
        rows.append(
            _closed_sample(
                "wp-hcl",
                minutes=15.0,
                estimated_minutes=10.0,
                days_ago=1,
                project_id=self.pid,
            )
        )
        self._seed_beads(rows)

        # GET /api/beads?enriched=1&what_if_betas=4
        st, body = self._req(
            "GET",
            "/api/beads?" + self._q(project_id=self.pid, enriched="1", what_if_betas="4"),
        )
        self.assertEqual(st, 200)
        self.assertIn("timeline_summary", body)
        ts = body["timeline_summary"]
        self.assertEqual(set(ts.keys()), TIMELINE_SUMMARY_KEYS)
        self.assertEqual(ts["what_if_betas"], 4)
        self.assertEqual(ts["calibration_samples"], 1)
        self.assertEqual(ts["calibration_ratio"], 1.5)
        for key in ("generated_at_utc", "current_finish_utc", "what_if_finish_utc"):
            _assert_iso_z(self, ts[key], f"timeline_summary.{key}")

        by_id = {b["id"]: b for b in body["beads"]}
        for bid, b in by_id.items():
            self.assertEqual(set(b["wolfeden"].keys()), LIST_WOLFEDEN_KEYS, bid)
            eta = b["wolfeden"]["eta"]
            self.assertEqual(eta["what_if_betas"], 4)
            for f in (
                "duration_min",
                "current_start_offset_min",
                "current_end_offset_min",
                "current_finish_utc",
                "what_if_start_offset_min",
                "what_if_end_offset_min",
                "what_if_finish_utc",
                "pull_forward_min",
                "is_critical_path",
                "blocked_by_ids",
                "schedule_state",
                "current_betas",
                "what_if_betas",
            ):
                self.assertIn(f, eta, f"{bid}.{f}")

        # Invalid what_if_betas -> HTTP 400 on both list and single GET
        for bad in ("0", "bad", "-2", "2.5"):
            st_b, _ = self._req(
                "GET",
                "/api/beads?" + self._q(project_id=self.pid, enriched="1", what_if_betas=bad),
            )
            self.assertEqual(st_b, 400, f"list bad={bad!r}")
            st_s, _ = self._req(
                "GET",
                "/api/beads/wp-h0?" + self._q(project_id=self.pid, what_if_betas=bad),
            )
            self.assertEqual(st_s, 400, f"single bad={bad!r}")

        # GET /api/beads/<id>?what_if_betas=4 -> identical timeline fields and preserved key-set
        st_one, body_one = self._req(
            "GET",
            "/api/beads/wp-h2?" + self._q(project_id=self.pid, what_if_betas="4"),
        )
        self.assertEqual(st_one, 200)
        one_we = body_one["bead"]["wolfeden"]
        self.assertEqual(set(one_we.keys()), SINGLE_WOLFEDEN_KEYS)
        one_eta = one_we["eta"]
        list_eta = by_id["wp-h2"]["wolfeden"]["eta"]
        for f in (
            "duration_min",
            "current_start_offset_min",
            "current_end_offset_min",
            "what_if_start_offset_min",
            "what_if_end_offset_min",
            "pull_forward_min",
            "is_critical_path",
            "blocked_by_ids",
            "schedule_state",
            "current_betas",
            "what_if_betas",
        ):
            self.assertEqual(one_eta[f], list_eta[f], f"parity mismatch on {f}")
        _assert_iso_z(self, one_eta["current_finish_utc"], "one.current_finish_utc")
        _assert_iso_z(self, one_eta["what_if_finish_utc"], "one.what_if_finish_utc")

    def test_filtered_http_view_preserves_pool_wide_timeline_summary(self):
        # 4-bead DAG chain + independent ready bead; ?ready=1 only returns 2 ready beads
        # but timeline_summary must still report the full pool-wide schedule and path.
        a1 = _neutral_bead("wp-f1", estimated_minutes=20.0, priority=0, project_id=self.pid)
        a2 = _neutral_bead(
            "wp-f2", estimated_minutes=20.0, priority=1, depends_on=["wp-f1"], project_id=self.pid
        )
        a3 = _neutral_bead(
            "wp-f3", estimated_minutes=20.0, priority=2, depends_on=["wp-f2"], project_id=self.pid
        )
        side = _neutral_bead("wp-fside", estimated_minutes=10.0, priority=3, project_id=self.pid)
        self._seed_beads([a1, a2, a3, side])

        st_all, body_all = self._req(
            "GET",
            "/api/beads?" + self._q(project_id=self.pid, enriched="1", what_if_betas="4"),
        )
        self.assertEqual(st_all, 200)
        ts_all = body_all["timeline_summary"]
        self.assertEqual(ts_all["horizon_min"], 60.0)
        self.assertEqual(ts_all["critical_path_ids"], ["wp-f1", "wp-f2", "wp-f3"])

        st_ready, body_ready = self._req(
            "GET",
            "/api/beads?"
            + self._q(project_id=self.pid, ready="1", enriched="1", what_if_betas="4"),
        )
        self.assertEqual(st_ready, 200)
        ready_ids = {b["id"] for b in body_ready["beads"]}
        self.assertEqual(ready_ids, {"wp-f1", "wp-fside"})
        ts_ready = body_ready["timeline_summary"]
        self.assertEqual(ts_ready["horizon_min"], ts_all["horizon_min"])
        self.assertEqual(ts_ready["total_pull_forward_min"], ts_all["total_pull_forward_min"])
        self.assertEqual(ts_ready["critical_path_ids"], ts_all["critical_path_ids"])
        self.assertEqual(ts_ready["current_betas"], ts_all["current_betas"])
        self.assertEqual(ts_ready["what_if_betas"], ts_all["what_if_betas"])

    def test_filtered_view_detects_out_of_view_in_review_bead(self):
        # Pure + HTTP parity when an in_progress bead outside ?status=open has an open PR
        # (4m in_review tail instead of 30m raw remaining).
        rv = _neutral_bead(
            "wp-rv",
            status="in_progress",
            estimated_minutes=60.0,
            started_at=_iso(NOW - datetime.timedelta(minutes=30)),
            priority=0,
            project_id=self.pid,
        )
        q1 = _neutral_bead("wp-rq1", status="open", estimated_minutes=10.0, priority=1, project_id=self.pid)
        q2 = _neutral_bead("wp-rq2", status="open", estimated_minutes=10.0, priority=2, project_id=self.pid)
        pool = [rv, q1, q2]
        link_map = {
            "wp-rv": {
                "bead_id": "wp-rv",
                "thread_ids": [],
                "active_beta_id": None,
                "pr_number": 77,
                "pr_repo": "wolfepack/demo",
                "pr_url": "https://github.com/wolfepack/demo/pull/77",
                "branch": "rowan/rv",
                "ci_status": "pass",
                "pack_id": None,
                "estimated_minutes": None,
            }
        }
        pr_bindings = [{"repo": "wolfepack/demo", "pr_number": 77, "pr_state": "OPEN", "ci_state": "pass"}]
        fleet = {"speed_factor": 1.0, "current_betas": 2, "beta_parallelism": 2}

        # Pure parity: unfiltered vs filtered [q1, q2]
        full_etas = _beads_store.compute_beads_eta(
            pool, all_beads=pool, link_map=link_map, pr_states=pr_bindings, fleet_ctx=fleet, project_id=self.pid, now=NOW, what_if_betas=3
        )
        filt_etas = _beads_store.compute_beads_eta(
            [q1, q2], all_beads=pool, link_map=link_map, pr_states=pr_bindings, fleet_ctx=fleet, project_id=self.pid, now=NOW, what_if_betas=3
        )
        self.assertEqual(full_etas["wp-rv"]["duration_min"], 4.0)
        self.assertEqual(filt_etas["wp-rq2"]["current_start_offset_min"], 4.0)
        self.assertEqual(filt_etas["wp-rq2"]["current_end_offset_min"], 14.0)
        self.assertTrue(filt_etas["wp-rq2"]["is_critical_path"])

        full_enriched = [dict(r, wolfeden={"eta": full_etas[r["id"]]}) for r in pool]
        filt_enriched = [dict(r, wolfeden={"eta": filt_etas[r["id"]]}) for r in (q1, q2)]
        sum_full = _beads_store.build_timeline_summary(
            full_enriched, all_beads=pool, link_map=link_map, pr_states=pr_bindings, fleet_ctx=fleet, project_id=self.pid, now=NOW, what_if_betas=3
        )
        sum_filt = _beads_store.build_timeline_summary(
            filt_enriched, all_beads=pool, link_map=link_map, pr_states=pr_bindings, fleet_ctx=fleet, project_id=self.pid, now=NOW, what_if_betas=3
        )
        self.assertEqual(sum_full["horizon_min"], 14.0)
        self.assertEqual(sum_full["total_pull_forward_min"], 4.0)
        self.assertEqual(sum_full["critical_path_ids"], ["wp-rv", "wp-rq2"])
        self.assertEqual(sum_filt, sum_full)

        # HTTP parity: link PR #77 to wp-rv, pin fleet current_betas=2 so wp-rq2 queues
        # behind wp-rv (4m tail, NOT 30m raw remaining), and verify unfiltered,
        # ?status=open&enriched=1, and GET /api/beads/wp-rq2 all assert exact values.
        self._seed_beads(pool)
        st_l, _ = self._req(
            "POST",
            "/api/beads/wp-rv/links",
            body={
                "project_id": self.pid,
                "pr_number": 77,
                "pr_repo": "wolfepack/demo",
                "pr_url": "https://github.com/wolfepack/demo/pull/77",
            },
        )
        self.assertEqual(st_l, 200)

        import server as _server

        fake_planner = mock.Mock()
        fake_planner.get_eta_context.return_value = dict(fleet)
        with mock.patch.object(_server, "_get_fleet_planner", return_value=fake_planner):
            st_all, body_all = self._req(
                "GET",
                "/api/beads?" + self._q(project_id=self.pid, enriched="1", what_if_betas="3"),
            )
            self.assertEqual(st_all, 200)
            st_open, body_open = self._req(
                "GET",
                "/api/beads?" + self._q(project_id=self.pid, status="open", enriched="1", what_if_betas="3"),
            )
            self.assertEqual(st_open, 200)
            st_one, body_one = self._req(
                "GET",
                "/api/beads/wp-rq2?" + self._q(project_id=self.pid, what_if_betas="3"),
            )
            self.assertEqual(st_one, 200)

        self.assertEqual({b["id"] for b in body_open["beads"]}, {"wp-rq1", "wp-rq2"})
        all_by_id = {b["id"]: b for b in body_all["beads"]}
        open_by_id = {b["id"]: b for b in body_open["beads"]}
        self.assertEqual(all_by_id["wp-rv"]["wolfeden"]["eta"]["duration_min"], 4.0)
        # Exact contention-dependent values that only hold when out-of-view wp-rv uses the 4m review tail:
        self.assertEqual(open_by_id["wp-rq2"]["wolfeden"]["eta"]["current_start_offset_min"], 4.0)
        self.assertEqual(open_by_id["wp-rq2"]["wolfeden"]["eta"]["current_end_offset_min"], 14.0)
        self.assertTrue(open_by_id["wp-rq2"]["wolfeden"]["eta"]["is_critical_path"])
        self.assertEqual(body_one["bead"]["wolfeden"]["eta"]["current_start_offset_min"], 4.0)
        self.assertEqual(body_one["bead"]["wolfeden"]["eta"]["current_end_offset_min"], 14.0)
        self.assertTrue(body_one["bead"]["wolfeden"]["eta"]["is_critical_path"])
        for bid in ("wp-rq1", "wp-rq2"):
            self.assertEqual(
                open_by_id[bid]["wolfeden"]["eta"]["current_start_offset_min"],
                all_by_id[bid]["wolfeden"]["eta"]["current_start_offset_min"],
            )
            self.assertEqual(
                open_by_id[bid]["wolfeden"]["eta"]["current_end_offset_min"],
                all_by_id[bid]["wolfeden"]["eta"]["current_end_offset_min"],
            )
            self.assertEqual(
                open_by_id[bid]["wolfeden"]["eta"]["is_critical_path"],
                all_by_id[bid]["wolfeden"]["eta"]["is_critical_path"],
            )
        self.assertEqual(body_open["timeline_summary"]["horizon_min"], 14.0)
        self.assertEqual(body_open["timeline_summary"]["total_pull_forward_min"], 4.0)
        self.assertEqual(body_open["timeline_summary"]["critical_path_ids"], ["wp-rv", "wp-rq2"])
        self.assertEqual(body_open["timeline_summary"]["horizon_min"], body_all["timeline_summary"]["horizon_min"])
        self.assertEqual(
            body_open["timeline_summary"]["total_pull_forward_min"],
            body_all["timeline_summary"]["total_pull_forward_min"],
        )
        self.assertEqual(
            body_open["timeline_summary"]["critical_path_ids"],
            body_all["timeline_summary"]["critical_path_ids"],
        )


if __name__ == "__main__":
    unittest.main()
