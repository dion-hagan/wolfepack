#!/usr/bin/env python3
"""Hermetic tests for the wp-ff2 Aggressive Self-Calibrating Bead ETA Engine.

Six coverage groups:

1. ``TestWinsorizedP35AndPriors`` -- tight priors (bug 6m, task 18m, feature 26m,
   default 18m), rolling 60-day window filtering, winsorized p35 outlier
   resistance (10h overnight idle & 10s typo), small-sample Bayesian shrinkage
   (prior -> p35_blended -> p35), and per-(project, issue_type) isolation.
2. ``TestComplexityManualAndFleetSpeed`` -- deterministic complexity multiplier
   clamped to [0.6, 1.8], manual ``estimated_minutes`` validation/persistence
   taking precedence over model estimates, and ``fleet_planner.compute_fleet_eta_context``
   Basalt saturation (healthy / warm / saturated_spillover / saturated_queued /
   kv_thrash / offline) + live TPS telemetry + neutral 1.0x fallback.
3. ``TestActiveQueueCountdownReviewAndRollups`` -- Active Build Time vs Queue /
   Blocker Wait split, heapq M-slot pack queue simulation, cycle-safe blocker
   DAG wait, ``in_progress`` elapsed countdown with smooth 2m floor (never
   negative/0m), ``in_review`` ~4m tail (explicit status, open PR, or active
   reviewer thread), parallel Initiative/Epic DAG rollup vs naive serial sum,
   strict ISO-8601 UTC (Z) timestamps, and input purity.
4. ``TestCalibrationAndHttpRoutes`` -- real in-process WolfeDen HTTP server on
   an ephemeral loopback port: ``GET /api/beads?enriched=1`` (unfiltered &
   filtered ``?ready=1``), ``GET /api/beads/<id>`` with closed-bead
   ``wolfeden.logstat.est_vs_actual`` calibration vs ``None`` on open beads,
   ``PATCH /api/beads/<id>`` link-only manual ``estimated_minutes`` set/clear/400,
   and ``POST /api/beads`` with ``estimated_minutes``.
5. ``TestFrontendEtaPureJsNode`` -- verbatim pure JS fence sliced out of
   ``packages/wolfeden/index.html`` executed under Node.js: duration/pill/source
   formatting, breakdown rows, Est-vs-Actual summaries, virtual initiative
   parallel rollup fallback, and Global TZ Rule (``brg_e1ee2d4907``) via
   ``Intl.DateTimeFormat`` with ``timeZoneName: "short"`` across multiple time
   zones (zero hardcoded PT).
6. ``TestFrontendEtaUiCssRoutingAndHygiene`` -- static gates over
   ``packages/wolfeden/index.html``: LF-only/no-BOM, ``node --check`` on every
   inline script block, CSS markers & selectors, Kanban pill / Initiative badge /
   LOGSTAT ETA & calibration DOM hooks, ``esc()`` XSS escaping, and zero
   hardcoded PT / ``America/Los_Angeles`` in the ETA engine code.

Hermeticity: installs ``tests._isolation`` sandbox before importing any
WolfeDen module; all state lives inside TemporaryDirectory or cleaned up
``.wolfepack-tmp/`` runners; never touches live ``~/.wolfepack`` or ``:4100``.
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
TMP_DIR = ROOT / ".wolfepack-tmp"

JS_FENCE_START = "// --- Bead ETA Engine pure helpers (wp-ff2) ---"
JS_FENCE_END = "// --- End Bead ETA Engine pure helpers (wp-ff2) ---"
CSS_START = "/* Bead ETA Engine UI (wp-ff2) */"
CSS_END = "/* End Bead ETA Engine UI (wp-ff2) */"

Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import server as _server  # noqa: E402

from tests.test_bead_show_page import (  # noqa: E402
    _BeadShowHttpHarness,
    _extract_between,
    _run_node,
)
from tests.test_beads_store import _fake_bead  # noqa: E402


def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _closed_sample(
    bead_id: str,
    *,
    minutes: float,
    issue_type: str = "bug",
    days_ago: float = 2.0,
    project_id: str = "proj-a",
) -> dict:
    closed_dt = NOW - datetime.timedelta(days=days_ago)
    started_dt = closed_dt - datetime.timedelta(minutes=minutes)
    b = _fake_bead(
        bead_id,
        status="closed",
        issue_type=issue_type,
        started_at=_iso(started_dt),
        closed_at=_iso(closed_dt),
        updated_at=_iso(closed_dt),
    )
    b["_project_id"] = project_id
    return b


def _neutral_bead(
    bead_id: str,
    *,
    issue_type: str = "task",
    status: str = "open",
    priority: int = 2,
    description: str | None = None,
    labels: list[str] | None = None,
    **extra,
) -> dict:
    # ~300 chars, 0 checkboxes, 0 labels, 0 deps -> complexity multiplier == 1.0
    desc = description if description is not None else ("Standard implementation scope. " * 12)
    b = _fake_bead(
        bead_id,
        status=status,
        priority=priority,
        issue_type=issue_type,
        description=desc,
        labels=labels if labels is not None else [],
        created_at=_iso(NOW - datetime.timedelta(hours=1)),
        updated_at=_iso(NOW - datetime.timedelta(minutes=30)),
        **extra,
    )
    return b


# ---------------------------------------------------------------------------
# 1. Winsorized 60d p35, tight priors, outlier resistance & shrinkage
# ---------------------------------------------------------------------------


class TestWinsorizedP35AndPriors(unittest.TestCase):
    def test_tight_priors_with_zero_history(self):
        beads = [
            _neutral_bead("wp-b1", issue_type="bug"),
            _neutral_bead("wp-t1", issue_type="task"),
            _neutral_bead("wp-f1", issue_type="feature"),
            _neutral_bead("wp-o1", issue_type="unknown_kind"),
        ]
        eta_map = _beads_store.compute_beads_eta(beads, project_id="proj-a", now=NOW)
        self.assertEqual(eta_map["wp-b1"]["prior_minutes"], 6.0)
        self.assertEqual(eta_map["wp-b1"]["baseline_minutes"], 6.0)
        self.assertEqual(eta_map["wp-b1"]["baseline_source"], "prior")
        self.assertEqual(eta_map["wp-b1"]["sample_count"], 0)
        self.assertEqual(eta_map["wp-t1"]["prior_minutes"], 18.0)
        self.assertEqual(eta_map["wp-t1"]["baseline_minutes"], 18.0)
        self.assertEqual(eta_map["wp-f1"]["prior_minutes"], 26.0)
        self.assertEqual(eta_map["wp-f1"]["baseline_minutes"], 26.0)
        self.assertEqual(eta_map["wp-o1"]["prior_minutes"], 18.0)

    def test_winsorized_p35_resists_10h_idle_and_10s_typo(self):
        # 8 normal bugs (7m..10m) + 1 typo (0.17m = 10s) + 1 overnight idle (600m = 10h).
        raw = [0.17, 7.0, 7.5, 8.0, 8.0, 8.5, 9.0, 9.5, 10.0, 600.0]
        p35 = _beads_store.winsorized_percentile(raw, 0.35)
        self.assertIsNotNone(p35)
        self.assertGreaterEqual(p35, 7.0)
        self.assertLessEqual(p35, 9.0)

        history = [
            _closed_sample(f"wp-h{i}", minutes=m, issue_type="bug", days_ago=i + 1)
            for i, m in enumerate(raw)
        ]
        target = _neutral_bead("wp-live", issue_type="bug")
        eta_map = _beads_store.compute_beads_eta(
            [target], all_beads=history + [target], project_id="proj-a", now=NOW
        )
        eta = eta_map["wp-live"]
        self.assertEqual(eta["baseline_source"], "p35")
        self.assertEqual(eta["sample_count"], 10)
        # Baseline stays tightly anchored near ~7-8m, unaffected by 600m or 10s.
        self.assertGreaterEqual(eta["baseline_minutes"], 6.5)
        self.assertLessEqual(eta["baseline_minutes"], 8.5)

    def test_60d_window_excludes_stale_epics_and_invalid_timestamps(self):
        history = [
            # Stale: 75 days ago -> ignored
            _closed_sample("wp-old", minutes=50.0, issue_type="bug", days_ago=75),
            # Epic: excluded from cycle-time samples
            _closed_sample("wp-ep", minutes=90.0, issue_type="epic", days_ago=3),
            # Valid: 3 recent samples at 12m -> blended toward 6m prior
            _closed_sample("wp-r1", minutes=12.0, issue_type="bug", days_ago=2),
            _closed_sample("wp-r2", minutes=12.0, issue_type="bug", days_ago=4),
            _closed_sample("wp-r3", minutes=12.0, issue_type="bug", days_ago=6),
        ]
        # Missing started_at -> ignored
        no_start = _fake_bead("wp-nostart", status="closed", issue_type="bug", closed_at=_iso(NOW - datetime.timedelta(days=1)))
        no_start["_project_id"] = "proj-a"
        # Reversed timestamps -> ignored
        bad_order = _fake_bead(
            "wp-bad",
            status="closed",
            issue_type="bug",
            started_at=_iso(NOW - datetime.timedelta(days=1)),
            closed_at=_iso(NOW - datetime.timedelta(days=2)),
        )
        bad_order["_project_id"] = "proj-a"
        history.extend([no_start, bad_order])

        baselines = _beads_store.build_eta_baselines(history, project_key="proj-a", now=NOW)
        bucket = baselines[("proj-a", "bug")]
        self.assertEqual(bucket["sample_count"], 3)
        self.assertEqual(bucket["source"], "p35_blended")
        # w = 3 / (3 + 5) = 0.375; 0.375 * 12 + 0.625 * 6 = 8.25 -> 8.2 or 8.3
        self.assertAlmostEqual(bucket["baseline_minutes"], 8.2, delta=0.15)
        self.assertNotIn(("proj-a", "epic"), baselines)

    def test_project_and_type_isolation(self):
        history = [
            _closed_sample(f"wp-pa{i}", minutes=40.0, issue_type="task", project_id="proj-a")
            for i in range(10)
        ]
        b_proj_a = _neutral_bead("wp-ta", issue_type="task")
        b_proj_a["_project_id"] = "proj-a"
        b_proj_b = _neutral_bead("wp-tb", issue_type="task")
        b_proj_b["_project_id"] = "proj-b"
        eta_map = _beads_store.compute_beads_eta(
            [b_proj_a, b_proj_b], all_beads=history + [b_proj_a, b_proj_b], project_id="proj-b", now=NOW
        )
        self.assertEqual(eta_map["wp-ta"]["baseline_source"], "p35")
        self.assertGreater(eta_map["wp-ta"]["baseline_minutes"], 30.0)
        self.assertEqual(eta_map["wp-tb"]["baseline_source"], "prior")
        self.assertEqual(eta_map["wp-tb"]["baseline_minutes"], 18.0)


# ---------------------------------------------------------------------------
# 2. Complexity multiplier, manual override, and fleet/Basalt speed factor
# ---------------------------------------------------------------------------


class TestComplexityManualAndFleetSpeed(unittest.TestCase):
    def test_complexity_multiplier_clamped_0_6_to_1_8(self):
        tiny = _fake_bead("wp-tiny", description="Fix typo", labels=["trivial", "typo"])
        m_low, f_low = _beads_store.compute_bead_complexity_multiplier(tiny)
        self.assertEqual(m_low, 0.6)
        self.assertIn("trivial", f_low["labels"])

        huge_desc = ("Long architectural specification line.\n" * 120) + "\n".join(
            f"- [ ] acceptance criterion {i}" for i in range(12)
        )
        huge = _fake_bead(
            "wp-huge",
            description=huge_desc,
            labels=["complex", "architecture", "ui", "backend"],
        )
        m_hi, f_hi = _beads_store.compute_bead_complexity_multiplier(
            huge, blockers_count=3, dependents_count=4
        )
        self.assertEqual(m_hi, 1.8)
        self.assertEqual(f_hi["checklist_count"], 12)
        self.assertEqual(f_hi["blockers_count"], 3)
        self.assertEqual(f_hi["dependents_count"], 4)

    def test_manual_override_validation_store_and_precedence(self):
        self.assertIsNone(_beads_store.validate_estimated_minutes(None))
        self.assertIsNone(_beads_store.validate_estimated_minutes(""))
        self.assertEqual(_beads_store.validate_estimated_minutes(45), 45.0)
        self.assertEqual(_beads_store.validate_estimated_minutes("12.5"), 12.5)
        for bad in (True, False, 0, -3, 10081, "abc", float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                _beads_store.validate_estimated_minutes(bad)

        with tempfile.TemporaryDirectory(prefix="eta-link-store-") as td:
            store = _beads_store.TaskLinkStore("proj-x", state_dir=td)
            rec = store.set_estimated_minutes("wp-m1", 42)
            self.assertEqual(rec["estimated_minutes"], 42.0)
            self.assertEqual(store.get_link("wp-m1")["estimated_minutes"], 42.0)

            bead = _neutral_bead("wp-m1", issue_type="bug", labels=["complex"])
            enriched = store.enrich_beads(
                [bead],
                fleet_ctx={"speed_factor": 1.5, "saturation_status": "kv_thrash", "beta_parallelism": 2},
                now=NOW,
            )
            eta = enriched[0]["wolfeden"]["eta"]
            self.assertTrue(eta["manual_override"])
            self.assertEqual(eta["manual_estimated_minutes"], 42.0)
            self.assertEqual(eta["baseline_source"], "manual")
            self.assertEqual(eta["active_minutes"], 42.0)
            self.assertEqual(eta["estimated_active_minutes"], 42.0)

            # Clearing restores auto calibration
            cleared = store.set_estimated_minutes("wp-m1", None)
            self.assertIsNone(cleared["estimated_minutes"])
            enriched2 = store.enrich_beads([bead], now=NOW)
            self.assertFalse(enriched2[0]["wolfeden"]["eta"]["manual_override"])
            self.assertEqual(enriched2[0]["wolfeden"]["eta"]["baseline_source"], "prior")

    def test_fleet_eta_context_basalt_saturation_and_tps(self):
        def _basalt_pup(i: int, *, tps: float | None = None) -> dict:
            s = {
                "id": f"pup-{i}",
                "role": "pup",
                "status": "running",
                "model": "local-basalt",
            }
            if tps is not None:
                s["stats"] = {"tokens_per_sec": tps}
            return s

        now_ep = NOW.timestamp()
        # Healthy: 2/4 Basalt, sparse TPS (<3 samples) -> neutral 1.0x
        ctx_ok = _fleet_planner.compute_fleet_eta_context(
            sessions=[_basalt_pup(1, tps=30.0), _basalt_pup(2, tps=30.0)],
            basalt_online=True,
            now_epoch=now_ep,
        )
        self.assertEqual(ctx_ok["saturation_status"], "healthy")
        self.assertEqual(ctx_ok["saturation_factor"], 1.0)
        self.assertEqual(ctx_ok["model_speed_factor"], 1.0)
        self.assertEqual(ctx_ok["speed_source"], "neutral_default")
        self.assertEqual(ctx_ok["speed_factor"], 1.0)
        self.assertRegex(ctx_ok["computed_at"], Z_RE)

        # Warm: 3/4 Basalt + 3 slow TPS samples (30 tok/s -> 60/30 capped at 1.35x)
        ctx_warm = _fleet_planner.compute_fleet_eta_context(
            sessions=[_basalt_pup(1, tps=30.0), _basalt_pup(2, tps=30.0), _basalt_pup(3, tps=30.0)],
            basalt_online=True,
            now_epoch=now_ep,
        )
        self.assertEqual(ctx_warm["saturation_status"], "warm")
        self.assertEqual(ctx_warm["saturation_factor"], 1.08)
        self.assertEqual(ctx_warm["speed_source"], "telemetry")
        self.assertEqual(ctx_warm["model_speed_factor"], 1.35)
        self.assertAlmostEqual(ctx_warm["speed_factor"], round(1.08 * 1.35, 3))

        # Saturated 4/4 spillover vs queued
        four = [_basalt_pup(i) for i in range(4)]
        ctx_sat_sp = _fleet_planner.compute_fleet_eta_context(
            sessions=four, policy={"basalt_pup_cap": 4, "allow_openrouter_spillover": True}, now_epoch=now_ep
        )
        self.assertEqual(ctx_sat_sp["saturation_status"], "saturated_spillover")
        self.assertEqual(ctx_sat_sp["saturation_factor"], 1.18)

        ctx_sat_q = _fleet_planner.compute_fleet_eta_context(
            sessions=four, policy={"basalt_pup_cap": 4, "allow_openrouter_spillover": False}, now_epoch=now_ep
        )
        self.assertEqual(ctx_sat_q["saturation_status"], "saturated_queued")
        self.assertEqual(ctx_sat_q["saturation_factor"], 1.35)

        # KV thrash: 6/4 Basalt
        six = [_basalt_pup(i) for i in range(6)]
        ctx_thrash = _fleet_planner.compute_fleet_eta_context(
            sessions=six, policy={"basalt_pup_cap": 4}, now_epoch=now_ep
        )
        self.assertEqual(ctx_thrash["saturation_status"], "kv_thrash")
        self.assertGreater(ctx_thrash["saturation_factor"], 1.35)

        # Offline spillover vs offline queued
        ctx_off_sp = _fleet_planner.compute_fleet_eta_context(
            sessions=[], basalt_online=False, policy={"allow_openrouter_spillover": True}, now_epoch=now_ep
        )
        self.assertEqual(ctx_off_sp["saturation_status"], "spillover_offline")
        self.assertEqual(ctx_off_sp["saturation_factor"], 1.15)

        ctx_off_q = _fleet_planner.compute_fleet_eta_context(
            sessions=[], basalt_online=False, policy={"allow_openrouter_spillover": False}, now_epoch=now_ep
        )
        self.assertEqual(ctx_off_q["saturation_status"], "basalt_offline_queued")
        self.assertEqual(ctx_off_q["saturation_factor"], 1.5)

        # FleetPlannerService.get_eta_context integration
        svc = _fleet_planner.FleetPlannerService(
            adapters={
                "list_sessions": lambda: four,
                "get_spend_guard": lambda: {},
                "is_basalt_online": lambda: True,
                "now_fn": lambda: now_ep,
            }
        )
        svc_ctx = svc.get_eta_context()
        self.assertEqual(svc_ctx["active_basalt_pups"], 4)
        self.assertEqual(svc_ctx["saturation_status"], "saturated_spillover")

        # Speed factor scales non-manual active estimate
        b = _neutral_bead("wp-spd", issue_type="task")
        e_fast = _beads_store.compute_beads_eta([b], fleet_ctx={"speed_factor": 1.0}, now=NOW)["wp-spd"]
        e_slow = _beads_store.compute_beads_eta([b], fleet_ctx={"speed_factor": 1.5}, now=NOW)["wp-spd"]
        self.assertGreater(e_slow["active_minutes"], e_fast["active_minutes"])


# ---------------------------------------------------------------------------
# 3. Active vs Queue/Blocker Wait, Countdown, Review Tail & Parallel Rollup
# ---------------------------------------------------------------------------


class TestActiveQueueCountdownReviewAndRollups(unittest.TestCase):
    def test_pack_queue_wait_m_slot_simulation(self):
        # 2 Betas; 2 in_progress beads finishing at ~8m and ~14m; 2 ready tasks.
        r1 = _neutral_bead(
            "wp-run1",
            issue_type="task",
            status="in_progress",
            started_at=_iso(NOW - datetime.timedelta(minutes=10)),  # 18 - 10 = 8m left
        )
        r2 = _neutral_bead(
            "wp-run2",
            issue_type="task",
            status="in_progress",
            started_at=_iso(NOW - datetime.timedelta(minutes=4)),  # 18 - 4 = 14m left
        )
        q1 = _neutral_bead("wp-q1", issue_type="task", status="open", priority=1)
        q2 = _neutral_bead("wp-q2", issue_type="task", status="open", priority=2)
        fleet_ctx = {"speed_factor": 1.0, "beta_parallelism": 2}
        etas = _beads_store.compute_beads_eta([r1, r2, q1, q2], fleet_ctx=fleet_ctx, now=NOW)
        self.assertEqual(etas["wp-run1"]["active_minutes"], 8.0)
        self.assertEqual(etas["wp-run1"]["queue_wait_minutes"], 0.0)
        self.assertIn("left", etas["wp-run1"]["label"])
        self.assertEqual(etas["wp-run2"]["active_minutes"], 14.0)
        # q1 takes earliest free slot (8m); q2 takes next free slot (14m)
        self.assertEqual(etas["wp-q1"]["pack_queue_wait_minutes"], 8.0)
        self.assertEqual(etas["wp-q1"]["queue_wait_minutes"], 8.0)
        self.assertEqual(etas["wp-q1"]["total_eta_minutes"], 26.0)
        self.assertEqual(etas["wp-q2"]["pack_queue_wait_minutes"], 14.0)
        self.assertEqual(etas["wp-q2"]["total_eta_minutes"], 32.0)

    def test_blocker_dag_wait_and_cycle_safety(self):
        a = _neutral_bead("wp-a", issue_type="bug", status="open", priority=1)
        b = _neutral_bead("wp-b", issue_type="bug", status="open", priority=2, depends_on=["wp-a"])
        c = _neutral_bead("wp-c", issue_type="bug", status="open", priority=2, depends_on=["wp-b"])
        # Cyclic pair
        x = _neutral_bead("wp-x", issue_type="bug", status="open", depends_on=["wp-y"])
        y = _neutral_bead("wp-y", issue_type="bug", status="open", depends_on=["wp-x"])

        etas = _beads_store.compute_beads_eta(
            [a, b, c, x, y], fleet_ctx={"speed_factor": 1.0, "beta_parallelism": 4}, now=NOW
        )
        self.assertEqual(etas["wp-a"]["blocker_wait_minutes"], 0.0)
        self.assertEqual(etas["wp-b"]["phase"], "blocked")
        self.assertAlmostEqual(etas["wp-b"]["blocker_wait_minutes"], etas["wp-a"]["total_eta_minutes"])
        self.assertAlmostEqual(etas["wp-c"]["blocker_wait_minutes"], etas["wp-b"]["total_eta_minutes"])
        self.assertGreater(etas["wp-c"]["total_eta_minutes"], etas["wp-b"]["total_eta_minutes"])
        # Cyclic pair terminates cleanly with finite non-negative wait
        self.assertGreaterEqual(etas["wp-x"]["total_eta_minutes"], etas["wp-x"]["active_minutes"])
        self.assertGreaterEqual(etas["wp-y"]["total_eta_minutes"], etas["wp-y"]["active_minutes"])

    def test_in_progress_overrun_floor_and_in_review_tail(self):
        overrun = _neutral_bead(
            "wp-over",
            issue_type="bug",  # 6m prior
            status="in_progress",
            started_at=_iso(NOW - datetime.timedelta(minutes=45)),
        )
        rev_status = _neutral_bead("wp-rev1", issue_type="feature", status="in_review")
        rev_pr = _neutral_bead("wp-rev2", issue_type="feature", status="in_progress")
        rev_pr["wolfeden"] = {"pr": {"pr_number": 99, "pr_state": "OPEN"}, "threads": []}
        rev_thread = _neutral_bead("wp-rev3", issue_type="feature", status="in_progress")
        rev_thread["wolfeden"] = {
            "pr": None,
            "threads": [{"id": "rev-1", "role": "reviewer", "status": "running"}],
        }

        etas = _beads_store.compute_beads_eta([overrun, rev_status, rev_pr, rev_thread], now=NOW)
        ov = etas["wp-over"]
        self.assertTrue(ov["overrun"])
        self.assertEqual(ov["active_minutes"], 2.0)  # never negative or 0m
        self.assertEqual(ov["total_eta_minutes"], 2.0)
        self.assertEqual(ov["label"], "~2m left")

        for rid in ("wp-rev1", "wp-rev2", "wp-rev3"):
            with self.subTest(bead=rid):
                re_eta = etas[rid]
                self.assertEqual(re_eta["phase"], "in_review")
                self.assertEqual(re_eta["active_minutes"], 4.0)
                self.assertEqual(re_eta["total_eta_minutes"], 4.0)
                self.assertEqual(re_eta["label"], "~4m review")
                self.assertRegex(re_eta["estimated_landing_at"], Z_RE)

    def test_parallel_initiative_rollup_vs_serial_and_critical_path(self):
        epic_par = _fake_bead("wp-ep1", issue_type="epic", title="Initiative: Parallel")
        par_children = [
            _neutral_bead(
                f"wp-p{i}",
                issue_type="task",
                estimated_minutes=20.0,
                dependencies=[{"type": "parent-child", "depends_on_id": "wp-ep1"}],
            )
            for i in range(4)
        ]
        epic_ser = _fake_bead("wp-ep2", issue_type="epic", title="Initiative: Chained")
        c1 = _neutral_bead(
            "wp-s1",
            issue_type="task",
            estimated_minutes=20.0,
            dependencies=[{"type": "parent-child", "depends_on_id": "wp-ep2"}],
        )
        c2 = _neutral_bead(
            "wp-s2",
            issue_type="task",
            estimated_minutes=20.0,
            dependencies=[
                {"type": "parent-child", "depends_on_id": "wp-ep2"},
                {"type": "blocks", "depends_on_id": "wp-s1"},
            ],
        )
        c3 = _neutral_bead(
            "wp-s3",
            issue_type="task",
            estimated_minutes=20.0,
            dependencies=[
                {"type": "parent-child", "depends_on_id": "wp-ep2"},
                {"type": "blocks", "depends_on_id": "wp-s2"},
            ],
        )
        epic_done = _fake_bead("wp-ep3", issue_type="epic", title="Initiative: Done")
        done_child = _closed_sample("wp-d1", minutes=10.0)
        done_child["dependencies"] = [{"type": "parent-child", "depends_on_id": "wp-ep3"}]

        all_items = [epic_par, *par_children, epic_ser, c1, c2, c3, epic_done, done_child]
        snapshot = copy.deepcopy(all_items)
        etas = _beads_store.compute_beads_eta(
            all_items, fleet_ctx={"speed_factor": 1.0, "beta_parallelism": 2}, now=NOW
        )
        # Purity: inputs never mutated
        self.assertEqual(all_items, snapshot)

        # 4 independent 20m children with 2 Betas -> 40m parallel vs 80m serial
        ep1 = etas["wp-ep1"]
        self.assertTrue(ep1["is_rollup"])
        self.assertEqual(ep1["serial_sum_minutes"], 80.0)
        self.assertEqual(ep1["total_eta_minutes"], 40.0)
        self.assertEqual(ep1["parallel_workers"], 2)
        self.assertEqual(ep1["open_children_count"], 4)
        self.assertRegex(ep1["estimated_landing_at"], Z_RE)

        # 3 chained 20m children -> 60m critical path even with 2 Betas
        ep2 = etas["wp-ep2"]
        self.assertTrue(ep2["is_rollup"])
        self.assertEqual(ep2["critical_path_minutes"], 60.0)
        self.assertEqual(ep2["total_eta_minutes"], 60.0)
        self.assertRegex(ep2["estimated_landing_at"], Z_RE)

        # Done epic -> 0m, no landing timestamp
        ep3 = etas["wp-ep3"]
        self.assertTrue(ep3["is_rollup"])
        self.assertEqual(ep3["phase"], "closed")
        self.assertEqual(ep3["total_eta_minutes"], 0.0)
        self.assertIsNone(ep3["estimated_landing_at"])


# ---------------------------------------------------------------------------
# 4. Calibration (est_vs_actual) & live HTTP routes
# ---------------------------------------------------------------------------


class TestCalibrationAndHttpRoutes(_BeadShowHttpHarness):
    def test_enriched_list_filtered_ready_and_strict_utc(self):
        # Seed 8 closed bugs (~10m each) + 1 open ready bug.
        history = [
            _closed_sample(f"wp-hb{i}", minutes=10.0, issue_type="bug", days_ago=i + 1, project_id=self.pid)
            for i in range(8)
        ]
        ready_bug = _neutral_bead("wp-open1", issue_type="bug", status="open")
        self._seed_beads(history + [ready_bug])

        st, body = self._req("GET", "/api/beads?" + self._q(project_id=self.pid, enriched="1"))
        self.assertEqual(st, 200)
        by_id = {b["id"]: b for b in body["beads"]}
        eta = by_id["wp-open1"]["wolfeden"]["eta"]
        self.assertEqual(eta["baseline_source"], "p35")
        self.assertEqual(eta["sample_count"], 8)
        self.assertRegex(eta["estimated_landing_at"], Z_RE)
        self.assertRegex(eta["computed_at"], Z_RE)

        # Filtered ?ready=1&enriched=1 still pulls closed history for p35!
        st2, body2 = self._req("GET", "/api/beads?" + self._q(project_id=self.pid, ready="1", enriched="1"))
        self.assertEqual(st2, 200)
        self.assertEqual([b["id"] for b in body2["beads"]], ["wp-open1"])
        eta2 = body2["beads"][0]["wolfeden"]["eta"]
        self.assertEqual(eta2["baseline_source"], "p35")
        self.assertEqual(eta2["sample_count"], 8)

    def test_show_route_est_vs_actual_calibration_and_patch_override(self):
        open_task = _neutral_bead("wp-op1", issue_type="task", status="open")
        closed_task = _closed_sample("wp-cl1", minutes=14.0, issue_type="task", days_ago=1, project_id=self.pid)
        closed_task["description"] = "Standard implementation scope. " * 12
        self._seed_beads([open_task, closed_task])

        # Open bead: eta present, est_vs_actual is None
        st_op, body_op = self._req("GET", "/api/beads/wp-op1?" + self._q(project_id=self.pid))
        self.assertEqual(st_op, 200)
        we_op = body_op["bead"]["wolfeden"]
        self.assertIn("eta", we_op)
        self.assertIsNone(we_op["logstat"]["est_vs_actual"])
        self.assertRegex(we_op["eta"]["estimated_landing_at"], Z_RE)

        # Closed bead: est_vs_actual populated on wolfeden.logstat
        st_cl, body_cl = self._req("GET", "/api/beads/wp-cl1?" + self._q(project_id=self.pid))
        self.assertEqual(st_cl, 200)
        eva = body_cl["bead"]["wolfeden"]["logstat"]["est_vs_actual"]
        self.assertIsInstance(eva, dict)
        self.assertEqual(eva["actual_minutes"], 14.0)
        self.assertGreater(eva["estimated_minutes"], 0.0)
        self.assertIn(eva["verdict"], ("faster", "on_target", "slightly_over", "overrun"))
        self.assertIn("accuracy_pct", eva)
        self.assertIn("delta_minutes", eva)

        # PATCH manual override (link-store only) -> takes precedence on GET
        st_p, body_p = self._req(
            "PATCH",
            "/api/beads/wp-op1",
            body={"project_id": self.pid, "estimated_minutes": 37},
        )
        self.assertEqual(st_p, 200)
        self.assertTrue(body_p["ok"])
        self.assertEqual(body_p["link"]["estimated_minutes"], 37.0)

        st_op2, body_op2 = self._req("GET", "/api/beads/wp-op1?" + self._q(project_id=self.pid))
        self.assertEqual(st_op2, 200)
        eta_man = body_op2["bead"]["wolfeden"]["eta"]
        self.assertTrue(eta_man["manual_override"])
        self.assertEqual(eta_man["baseline_source"], "manual")
        self.assertEqual(eta_man["active_minutes"], 37.0)

        # PATCH invalid value -> 400 (and mixed PATCH pre-validates before mutating bd)
        st_bad, _ = self._req(
            "PATCH",
            "/api/beads/wp-op1",
            body={"project_id": self.pid, "estimated_minutes": -10},
        )
        self.assertEqual(st_bad, 400)

        st_mixed_bad, _ = self._req(
            "PATCH",
            "/api/beads/wp-op1",
            body={"project_id": self.pid, "title": "Should Not Persist", "estimated_minutes": -10},
        )
        self.assertEqual(st_mixed_bad, 400)
        st_chk, body_chk = self._req("GET", "/api/beads/wp-op1?" + self._q(project_id=self.pid))
        self.assertEqual(st_chk, 200)
        self.assertNotEqual(body_chk["bead"].get("title"), "Should Not Persist")

        # PATCH null -> clears manual override
        st_clr, body_clr = self._req(
            "PATCH",
            "/api/beads/wp-op1",
            body={"project_id": self.pid, "estimated_minutes": None},
        )
        self.assertEqual(st_clr, 200)
        self.assertIsNone(body_clr["link"]["estimated_minutes"])
        st_op3, body_op3 = self._req("GET", "/api/beads/wp-op1?" + self._q(project_id=self.pid))
        self.assertEqual(st_op3, 200)
        self.assertFalse(body_op3["bead"]["wolfeden"]["eta"]["manual_override"])


# ---------------------------------------------------------------------------
# 5. Frontend pure JS ETA helpers executed in Node.js (Global TZ Rule)
# ---------------------------------------------------------------------------


class TestFrontendEtaPureJsNode(unittest.TestCase):
    def test_pure_js_helpers_and_global_tz_formatting(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        fence = _extract_between(html, JS_FENCE_START, JS_FENCE_END)

        # Zero hardcoded PT / fixed timezone inside the pure ETA fence.
        for forbidden in ("America/Los_Angeles", '"PT"', "'PT'", '"PST"', "'PST'", '"PDT"', "'PDT'"):
            self.assertNotIn(forbidden, fence)

        runner = fence + r"""
const assert = require("assert");

// 1. Duration & pill formatting
assert.strictEqual(formatEtaDurationShort(18), "~18m");
assert.strictEqual(formatEtaDurationShort(75), "~1h 15m");
assert.strictEqual(formatEtaDurationShort(120), "~2h");
assert.strictEqual(formatEtaDurationShort(-1), "");

assert.strictEqual(formatEtaPillText({ phase: "open", total_eta_minutes: 18 }, "ready"), "~18m");
assert.strictEqual(formatEtaPillText({ phase: "in_progress", total_eta_minutes: 11 }, "in_progress"), "~11m left");
assert.strictEqual(formatEtaPillText({ phase: "in_review", total_eta_minutes: 4 }, "in_review"), "~4m review");
assert.strictEqual(formatEtaPillText({ phase: "closed", total_eta_minutes: 0 }, "closed"), "");

// 2. Global TZ Rule (brg_e1ee2d4907): Intl.DateTimeFormat honors caller/browser TZ with short zone name
const utcIso = "2026-12-20T12:00:00Z";
const tokyo = formatEtaClockLocal(utcIso, { locale: "en-US", timeZone: "Asia/Tokyo" });
const london = formatEtaClockLocal(utcIso, { locale: "en-US", timeZone: "Europe/London" });
const ny = formatEtaClockLocal(utcIso, { locale: "en-US", timeZone: "America/New_York" });
assert.ok(tokyo.length > 0 && london.length > 0 && ny.length > 0);
assert.notStrictEqual(tokyo, london);
assert.notStrictEqual(london, ny);
assert.ok(/9:00/.test(tokyo), "Tokyo 12:00Z should show 9:00 PM: " + tokyo);
assert.ok(/12:00/.test(london), "London 12:00Z should show 12:00 PM: " + london);
assert.ok(/7:00/.test(ny), "NY 12:00Z should show 7:00 AM: " + ny);
// Next-day landing includes date
const nextDay = formatEtaClockLocal("2026-12-21T02:00:00Z", {
  locale: "en-US",
  timeZone: "UTC",
  nowIso: "2026-12-20T23:00:00Z",
});
assert.ok(/Dec/.test(nextDay), "Cross-day landing should include date: " + nextDay);

// 3. Breakdown rows & tooltip text (regular + rollup)
const regularEta = {
  active_minutes: 18,
  queue_wait_minutes: 6,
  total_eta_minutes: 24,
  speed_factor: 1.08,
  saturation_status: "warm",
  complexity_multiplier: 1.15,
  baseline_source: "p35_blended",
  sample_count: 4,
  estimated_landing_at: utcIso,
  is_rollup: false,
};
const tip = buildEtaTooltipText(regularEta, { locale: "en-US", timeZone: "UTC" });
assert.ok(tip.includes("Active build: ~18m"));
assert.ok(tip.includes("Queue / blockers: ~6m"));
assert.ok(tip.includes("1.08x (warm)"));
assert.ok(tip.includes("p35 blend (n=4)"));
assert.ok(tip.includes("Est. landing:"));

const rollupEta = {
  is_rollup: true,
  total_eta_minutes: 40,
  critical_path_minutes: 20,
  serial_sum_minutes: 80,
  parallel_workers: 2,
  open_children_count: 4,
  estimated_landing_at: utcIso,
};
const rTip = buildEtaTooltipText(rollupEta, { locale: "en-US", timeZone: "UTC" });
assert.ok(rTip.includes("Parallel ETA: ~40m"));
assert.ok(rTip.includes("Serial sum: ~1h 20m"));
assert.ok(rTip.includes("Open beads: 4"));

// 4. Est vs Actual summary
const evaFast = formatEstVsActualSummary({
  estimated_minutes: 20,
  actual_minutes: 14,
  delta_minutes: -6,
  ratio: 0.7,
  accuracy_pct: 70,
  verdict: "faster",
  baseline_source: "p35",
  sample_count: 10,
});
assert.strictEqual(evaFast.verdict, "faster");
assert.strictEqual(evaFast.badgeClass, "is-faster");
assert.strictEqual(evaFast.accuracyText, "70%");

// 5. Virtual initiative parallel rollup fallback (not naive sum!)
const virtItems = [
  { id: "c1", epic_id: "initiative:demo", status: "open", wolfeden: { eta: { active_minutes: 20, total_eta_minutes: 20, beta_parallelism: 2, estimated_landing_at: "2026-12-20T12:20:00Z" } } },
  { id: "c2", epic_id: "initiative:demo", status: "open", wolfeden: { eta: { active_minutes: 20, total_eta_minutes: 20, beta_parallelism: 2, estimated_landing_at: "2026-12-20T12:20:00Z" } } },
  { id: "c3", epic_id: "initiative:demo", status: "open", wolfeden: { eta: { active_minutes: 20, total_eta_minutes: 20, beta_parallelism: 2, estimated_landing_at: "2026-12-20T12:40:00Z" } } },
  { id: "c4", epic_id: "initiative:demo", status: "open", wolfeden: { eta: { active_minutes: 20, total_eta_minutes: 20, beta_parallelism: 2, estimated_landing_at: "2026-12-20T12:40:00Z" } } },
];
const virtRollup = resolveInitiativeEta({ id: "initiative:demo", bead: null }, virtItems);
assert.strictEqual(virtRollup.is_rollup, true);
assert.strictEqual(virtRollup.total_eta_minutes, 40);
assert.strictEqual(virtRollup.serial_sum_minutes, 80);

// 6. End-to-end backend -> frontend fleet saturation contract (no synthetic fixture drift)
const realBackendEta = __REAL_BACKEND_ETA__;
const realTip = buildEtaTooltipText(realBackendEta, { locale: "en-US", timeZone: "UTC" });
assert.ok(realTip.includes("kv_thrash"), "Tooltip must surface real backend kv_thrash status: " + realTip);
assert.ok(!realTip.includes("1.00x (healthy)"), "Tooltip must not fall back to 1.00x (healthy): " + realTip);
assert.ok(realTip.includes(Number(realBackendEta.speed_factor).toFixed(2) + "x (kv_thrash)"), "Tooltip must show real speed_factor: " + realTip);

console.log("OK_ETA_PURE_JS");
"""
        # Compute a real backend ETA under kv_thrash saturation (6/4 Basalt Pups)
        six_basalt = [
            {"id": f"pup-{i}", "role": "pup", "status": "running", "model": "local-basalt"}
            for i in range(6)
        ]
        real_fleet_ctx = _fleet_planner.compute_fleet_eta_context(
            sessions=six_basalt, policy={"basalt_pup_cap": 4}, now_epoch=NOW.timestamp()
        )
        real_eta = _beads_store.compute_beads_eta(
            [_neutral_bead("wp-e2e-fleet", issue_type="task")],
            fleet_ctx=real_fleet_ctx,
            project_id="proj-a",
            now=NOW,
        )["wp-e2e-fleet"]
        self.assertEqual(real_eta["saturation_status"], "kv_thrash")
        self.assertEqual(real_eta["basalt_slots_used"], 6)
        self.assertEqual(real_eta["speed_factor"], real_fleet_ctx["speed_factor"])
        self.assertEqual(real_eta["beta_parallelism"], real_fleet_ctx["beta_parallelism"])
        self.assertGreater(real_eta["speed_factor"], 1.35)
        runner = runner.replace("__REAL_BACKEND_ETA__", json.dumps(real_eta))
        out = _run_node(runner, "test_eta_pure_js_runner.cjs")
        self.assertIn("OK_ETA_PURE_JS", out)


# ---------------------------------------------------------------------------
# 6. Static UI / CSS / XSS / Hygiene / node --check gates
# ---------------------------------------------------------------------------


class TestFrontendEtaUiCssRoutingAndHygiene(unittest.TestCase):
    def test_index_html_lf_no_bom_and_node_check(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must be LF-only")

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        html = raw.decode("utf-8")
        scripts = re.findall(r"<script(?:\s+[^>]*)?>([\s\S]*?)</script>", html, re.IGNORECASE)
        self.assertGreater(len(scripts), 0)
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        for idx, body in enumerate(scripts):
            if not body.strip():
                continue
            tmp_js = TMP_DIR / f"eta_syntax_check_{idx}.js"
            tmp_js.write_text(body, encoding="utf-8", newline="\n")
            try:
                proc = subprocess.run(
                    [node, "--check", str(tmp_js)],
                    capture_output=True, text=True, timeout=60,
                )
            finally:
                tmp_js.unlink(missing_ok=True)
            self.assertEqual(proc.returncode, 0, f"node --check failed on script {idx}: {proc.stderr}")

    def test_css_markers_dom_hooks_xss_and_tz_hygiene(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        css_block = _extract_between(html, CSS_START, CSS_END)
        for selector in (
            ".bead-eta-wrap",
            ".bead-eta-pill",
            ".bead-eta-tooltip",
            ".beads-init-eta",
            ".logstat-eta-override",
            ".logstat-eva-badge",
        ):
            self.assertIn(selector, css_block)

        # DOM hooks across Kanban cards, Initiative pills, and LOGSTAT rail
        for hook in (
            'data-bead-eta-pill="1"',
            "beads-init-eta",
            'data-logstat-eta-card="1"',
            'data-logstat-eva-card="1"',
            'data-eta-override-save="1"',
            'data-eta-override-clear="1"',
            "Intl.DateTimeFormat",
            'timeZoneName: "short"',
        ):
            self.assertIn(hook, html)

        # Verify tooltip/pill renderer escapes dynamic text with esc()
        self.assertIn("esc(tip || text)", html)
        self.assertIn("esc(r.key)", html)
        self.assertIn("esc(r.value)", html)


if __name__ == "__main__":
    unittest.main()
