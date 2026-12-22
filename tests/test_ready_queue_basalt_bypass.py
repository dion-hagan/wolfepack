#!/usr/bin/env python3
"""Hermetic unit tests for wp-4y0.41: Basalt quota soft-bypass, #den seatless
alerts, and the auto-failover seatless-standby guard.

Covers:
1. ``TestBasaltQuotaSoftBypass`` — a primary stack peak in the soft band
   (``[project failover threshold, HARD_QUOTA_BLOCK_PCT)``) with free
   ``$0 local-basalt`` slots wakes the idle Lead Alpha and appends the
   delegate-to-Basalt advisory to the Auto-Wake prompt; 0 free slots (or no
   fleet snapshot wired at all) keeps the classic ``quota_pressure`` skip;
   peaks >= 98%, ``exhausted`` Packs, the ``quota_exhausted`` Pack state and
   the spend-guard hard flags stay hard blocks even with free Basalt slots.
2. ``TestNoLeadDenAlert`` — an active ``auto_drain_ready`` project that skips
   with ``no_live_lead_alpha`` emits one rate-limited ``#den`` inbox alert per
   ``NO_LEAD_ALERT_COOLDOWN_SEC`` window; duplicates inside the window are
   suppressed; a raising alert callback never breaks the wake path.
3. ``TestAutoFailoverSeatlessGuard`` — ``maybe_auto_failover_project`` /
   ``evaluate_project_failover(require_pack_lead=True)`` refuse to auto-promote
   a standby Pack that cannot seat a Lead Alpha (no ``lead_thread_id`` and no
   ``lead_alpha_handle``), pick a healthy leaded standby instead, and leave the
   banner path (``require_pack_lead=False``) and manual failover untouched.
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import projects as _projects  # noqa: E402
import ready_queue_watcher as _rqw  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures (same shapes as tests/test_ready_queue_watcher.py)
# ---------------------------------------------------------------------------

FREE_BASALT_SNAPSHOT = {"workers": {"basalt_slots_available": 4, "basalt_slot_cap": 4}}
ZERO_BASALT_SNAPSHOT = {"workers": {"basalt_slots_available": 0, "basalt_slot_cap": 4}}


def _make_project(pack_quota: dict | None = None, **overrides) -> dict:
    """Active, opted-in auto-wake project with one leaded primary Pack."""
    base = {
        "id": "proj_basalt",
        "slug": "basalt-proj",
        "name": "Basalt Bypass Project",
        "status": "active",
        "root_cwd": str(ROOT),
        "lead_alpha_handle": "torin",
        "lead_thread_id": "harness:lead-1",
        "model_stack_id": "claude",
        "auto_drain_ready": True,
        "auto_drain_min_priority": "all",
        "auto_drain_cooldown_sec": 120,
        "pack_policy": {
            "mode": "single",
            "auto_failover": False,
            "failover_quota_pct": 90,
            "routing": "priority_or_label",
        },
        "primary_pack_id": "pack_claude",
        "packs": [
            {
                "id": "pack_claude",
                "slug": "claude",
                "name": "Claude",
                "model_stack_id": "claude",
                "lead_alpha_handle": "torin",
                "lead_thread_id": "harness:lead-1",
                "state": "active",
                "priority": 1,
                "concurrency_cap": 2,
            }
        ],
    }
    if pack_quota is not None:
        base["packs"][0]["quota"] = dict(pack_quota)
    base.update(overrides)
    return base


class _FakeWorld:
    """Deterministic fake environment for the Ready-Queue watcher tests."""

    def __init__(self, *, project=None, projects=None, sessions=None, t0=1766200000.0, fleet_snapshot=None):
        self.now = float(t0)
        self.project = project if project is not None else _make_project()
        self.projects = list(projects) if projects is not None else [self.project]
        self.thread_projects = {"harness:lead-1": self.project["id"]}
        self.sessions = list(sessions) if sessions is not None else [
            {
                "id": "harness:lead-1",
                "source": "harness",
                "role": "alpha",
                "status": "done",
                "archived": False,
            }
        ]
        self.beads_result = {
            "ok": True,
            "beads": [
                {"id": "wp-41", "priority": 1, "title": "Ship Basalt bypass", "issue_type": "task"},
            ],
        }
        self.spend_guard: dict = {
            "maintenance_mode": False,
            "effective_low_spend": False,
            "limit_reached": False,
            "chain_exhausted": False,
            "primary_exhausted": False,
            "peak_pct": 25.0,
            "failover_threshold_pct": 95.0,
        }
        self.fleet_policy: dict = {"max_total_active_agents": 10}
        self.pulse_status: dict = {"phase": "sprint", "drift_commits": 0}
        self.draining = False
        self.busy_ids: set[str] = set()
        self.wakes: list[tuple[str, str, dict]] = []
        self.events: list[tuple[str, dict]] = []
        self.ready_calls: int = 0
        self.wake_return: object = {"queued": 0, "drained": 1}
        # None -> no fleet_snapshot_fn wired (the watcher must default to 0 slots).
        self.fleet_snapshot = fleet_snapshot
        self.den_alerts: list[dict] = []

    def make_watcher(self, **kwargs) -> _rqw.ReadyQueueWatcher:
        def _ready(proj):
            self.ready_calls += 1
            return self.beads_result

        def _wake(tid, msg, meta):
            self.wakes.append((tid, msg, meta))
            return self.wake_return

        def _event(ev, payload):
            self.events.append((ev, payload))

        def _den_alert(payload):
            self.den_alerts.append(payload)

        defaults = dict(
            clock=lambda: self.now,
            wake_fn=_wake,
            ready_beads_fn=_ready,
            sessions_fn=lambda: list(self.sessions),
            projects_state_fn=lambda: {
                "projects": list(self.projects),
                "thread_projects": dict(self.thread_projects),
            },
            spend_guard_fn=lambda: dict(self.spend_guard),
            fleet_policy_fn=lambda: dict(self.fleet_policy),
            pulse_status_fn=lambda: dict(self.pulse_status) if self.pulse_status is not None else None,
            is_draining_fn=lambda: self.draining,
            is_busy_fn=lambda sid: sid in self.busy_ids,
            den_alert_fn=_den_alert,
            on_event=_event,
        )
        if self.fleet_snapshot is not None:
            defaults["fleet_snapshot_fn"] = lambda: dict(self.fleet_snapshot)
        defaults.update(kwargs)
        return _rqw.ReadyQueueWatcher(**defaults)


# ---------------------------------------------------------------------------
# 1. wp-4y0.41: Basalt soft-bypass on the quota guardrail
# ---------------------------------------------------------------------------


class TestBasaltQuotaSoftBypass(unittest.TestCase):
    def test_soft_breach_with_free_basalt_slots_wakes_with_advisory(self) -> None:
        # 91.8% primary (>= 90 project threshold, < 98 hard block) + 4 free
        # $0 local-basalt slots -> the wake is allowed and carries the advisory.
        world = _FakeWorld(
            project=_make_project(pack_quota={"peak_pct": 91.8}),
            fleet_snapshot=FREE_BASALT_SNAPSHOT,
        )
        w = world.make_watcher()
        res = w.check_project("proj_basalt")
        self.assertTrue(res["woke"], res)
        self.assertIsNone(res["skip_reason"])
        self.assertEqual(world.ready_calls, 1)
        self.assertEqual(len(world.wakes), 1)

        tid, msg, meta = world.wakes[0]
        self.assertEqual(tid, "harness:lead-1")
        self.assertIn("[Ready Queue Auto-Wake", msg)
        self.assertIn("$0 local-basalt", msg)
        self.assertIn("4/4 slots free", msg)

        advisory = meta.get("quota_advisory")
        self.assertIsInstance(advisory, str)
        self.assertIn("Primary stack at", advisory)
        self.assertIn("local-basalt", advisory)

        # The advisory is also carried on the watcher event for the cockpit.
        wakes = [payload for ev, payload in world.events if ev == "ready_queue_wake"]
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["quota_advisory"], advisory)

    def test_soft_breach_without_free_slots_keeps_quota_pressure(self) -> None:
        # 91.8% with 0 free Basalt slots -> classic skip, zero beads queries.
        world = _FakeWorld(
            project=_make_project(pack_quota={"peak_pct": 91.8}),
            fleet_snapshot=ZERO_BASALT_SNAPSHOT,
        )
        w = world.make_watcher()
        res = w.check_project("proj_basalt")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "quota_pressure")
        self.assertIn("no $0 local-basalt slots free", res["status"]["skip_detail"] or "")
        self.assertEqual(world.ready_calls, 0)
        self.assertEqual(len(world.wakes), 0)

        # No fleet snapshot wired at all -> defaults safely to 0 free slots, so
        # a watcher that cannot see Basalt never bypasses on a guess.
        world2 = _FakeWorld(project=_make_project(pack_quota={"peak_pct": 91.8}))
        w2 = world2.make_watcher()
        res2 = w2.check_project("proj_basalt")
        self.assertFalse(res2["woke"])
        self.assertEqual(res2["skip_reason"], "quota_pressure")
        self.assertEqual(world2.ready_calls, 0)
        self.assertEqual(len(world2.wakes), 0)

    def test_soft_breach_fallback_slot_sources(self) -> None:
        # builders+reviewers, local_engine and top-level keys all count as free.
        cases = [
            (
                "builders_reviewers",
                {"workers": {"basalt_builders_available": 2, "basalt_reviewers_available": 2}},
            ),
            ("local_engine", {"local_engine": {"local_slots_available": 3}}),
            ("top_level", {"basalt_slots_available": 1, "basalt_slot_cap": 8}),
        ]
        for label, snap in cases:
            with self.subTest(case=label):
                world = _FakeWorld(
                    project=_make_project(pack_quota={"peak_pct": 91.8}),
                    fleet_snapshot=snap,
                )
                res = world.make_watcher().check_project("proj_basalt")
                self.assertTrue(res["woke"], res)
                self.assertTrue(world.wakes[0][2]["quota_advisory"])

    def test_hard_blocks_stay_hard_with_free_slots(self) -> None:
        cases = [
            # (label, pack_quota, pack_state_patch, sg_patch, expected_reason)
            ("peak_above_hard_block", {"peak_pct": 98.5}, None, None, "quota_pressure"),
            ("peak_at_hard_block", {"peak_pct": 98.0}, None, None, "quota_pressure"),
            ("pack_exhausted_flag", {"peak_pct": 91.8, "exhausted": True}, None, None, "quota_pressure"),
            ("pack_state_exhausted", {"peak_pct": 91.8}, {"state": "quota_exhausted"}, None, "quota_pressure"),
            ("sg_peak_hard_block", {"peak_pct": 50.0}, None, {"peak_pct": 98.0}, "quota_pressure"),
            ("maintenance_mode", None, None, {"maintenance_mode": True}, "maintenance_mode"),
            ("low_spend_mode", None, None, {"effective_low_spend": True}, "quota_pressure"),
            ("limit_reached", None, None, {"limit_reached": True}, "quota_pressure"),
            ("chain_exhausted", None, None, {"chain_exhausted": True}, "quota_pressure"),
            ("primary_exhausted", None, None, {"primary_exhausted": True}, "quota_pressure"),
        ]
        for label, pack_quota, pack_patch, sg_patch, expected in cases:
            with self.subTest(case=label):
                proj = _make_project(pack_quota=pack_quota)
                if pack_patch:
                    proj["packs"][0].update(pack_patch)
                world = _FakeWorld(project=proj, fleet_snapshot=FREE_BASALT_SNAPSHOT)
                if sg_patch:
                    world.spend_guard.update(sg_patch)
                res = world.make_watcher().check_project("proj_basalt")
                self.assertFalse(res["woke"])
                self.assertEqual(res["skip_reason"], expected)
                self.assertEqual(world.ready_calls, 0)
                self.assertEqual(len(world.wakes), 0)

    def test_soft_band_boundaries(self) -> None:
        # 97.9 is still soft (bypassed with free slots); 98.0 is a hard block.
        world = _FakeWorld(
            project=_make_project(pack_quota={"peak_pct": 97.9}),
            fleet_snapshot=FREE_BASALT_SNAPSHOT,
        )
        res = world.make_watcher().check_project("proj_basalt")
        self.assertTrue(res["woke"], res)

        world2 = _FakeWorld(
            project=_make_project(pack_quota={"peak_pct": 98.0}),
            fleet_snapshot=FREE_BASALT_SNAPSHOT,
        )
        res2 = world2.make_watcher().check_project("proj_basalt")
        self.assertFalse(res2["woke"])
        self.assertEqual(res2["skip_reason"], "quota_pressure")

    def test_spend_guard_soft_breach_also_bypasses(self) -> None:
        # Healthy Pack + spend-guard peak in the soft band -> advisory wake.
        world = _FakeWorld(
            project=_make_project(pack_quota={"peak_pct": 50.0}),
            fleet_snapshot=FREE_BASALT_SNAPSHOT,
        )
        world.spend_guard.update({"peak_pct": 96.0, "failover_threshold_pct": 95.0})
        res = world.make_watcher().check_project("proj_basalt")
        self.assertTrue(res["woke"], res)
        self.assertIn("96%", world.wakes[0][2]["quota_advisory"])

        # Same breach with no snapshot wired -> classic skip (the pre-wp-4y0.41
        # behavior the existing quota-pressure tests lock in).
        world2 = _FakeWorld(project=_make_project(pack_quota={"peak_pct": 50.0}))
        world2.spend_guard.update({"peak_pct": 96.0, "failover_threshold_pct": 95.0})
        res2 = world2.make_watcher().check_project("proj_basalt")
        self.assertFalse(res2["woke"])
        self.assertEqual(res2["skip_reason"], "quota_pressure")

    def test_healthy_quota_wakes_without_advisory(self) -> None:
        world = _FakeWorld(fleet_snapshot=FREE_BASALT_SNAPSHOT)
        res = world.make_watcher().check_project("proj_basalt")
        self.assertTrue(res["woke"], res)
        self.assertIsNone(world.wakes[0][2]["quota_advisory"])
        self.assertNotIn("local-basalt", world.wakes[0][1])


# ---------------------------------------------------------------------------
# 2. wp-4y0.41: rate-limited #den alert for seatless opted-in projects
# ---------------------------------------------------------------------------


class TestNoLeadDenAlert(unittest.TestCase):
    def _seatless_world(self, **kwargs) -> _FakeWorld:
        return _FakeWorld(project=_make_project(), sessions=[], **kwargs)

    def test_alert_fires_once_per_cooldown_window(self) -> None:
        world = self._seatless_world()
        w = world.make_watcher()

        res = w.check_project("proj_basalt")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "no_live_lead_alpha")
        self.assertEqual(len(world.den_alerts), 1)

        alert = world.den_alerts[0]
        self.assertEqual(alert["project_id"], "proj_basalt")
        self.assertEqual(alert["slug"], "basalt-proj")
        self.assertEqual(alert["reason"], "no_live_lead_alpha")
        self.assertIn("basalt-proj", alert["subject"])
        self.assertTrue(alert["body"])
        self.assertEqual(alert["cooldown_sec"], _rqw.NO_LEAD_ALERT_COOLDOWN_SEC)
        self.assertEqual(alert["alerted_at_epoch"], world.now)

        # Duplicate skips inside the 30m window are suppressed.
        w.check_project("proj_basalt")
        w.check_project("proj_basalt")
        self.assertEqual(len(world.den_alerts), 1)

        # Just short of the cooldown boundary: still suppressed.
        world.now += _rqw.NO_LEAD_ALERT_COOLDOWN_SEC - 1
        w.check_project("proj_basalt")
        self.assertEqual(len(world.den_alerts), 1)

        # At the boundary: fires again for the same project.
        world.now += 1
        res3 = w.check_project("proj_basalt")
        self.assertEqual(res3["skip_reason"], "no_live_lead_alpha")
        self.assertEqual(len(world.den_alerts), 2)
        self.assertEqual(world.den_alerts[1]["alerted_at_epoch"], world.now)

    def test_alert_is_tracked_per_project(self) -> None:
        proj_a = _make_project()
        proj_b = _make_project(id="proj_b", slug="b-proj", lead_thread_id="harness:lead-b")
        world = _FakeWorld(projects=[proj_a, proj_b], sessions=[])
        w = world.make_watcher()

        w.check_project("proj_basalt")
        w.check_project("proj_b")
        self.assertEqual(len(world.den_alerts), 2)
        self.assertEqual({a["project_id"] for a in world.den_alerts}, {"proj_basalt", "proj_b"})

        # Immediate re-checks are suppressed for both projects independently.
        w.check_project("proj_basalt")
        w.check_project("proj_b")
        self.assertEqual(len(world.den_alerts), 2)

    def test_disabled_project_never_alerts_den(self) -> None:
        # The alert is scoped to opted-in (auto_drain_ready) projects; a
        # disabled project skips at guardrail 1 without touching #den.
        world = _FakeWorld(project=_make_project(auto_drain_ready=False), sessions=[])
        w = world.make_watcher()
        res = w.check_project("proj_basalt")
        self.assertEqual(res["skip_reason"], "disabled")
        self.assertEqual(len(world.den_alerts), 0)

    def test_unwired_alert_fn_is_safe_noop(self) -> None:
        # No den_alert_fn and no bridge.send_inbox: the skip stays clean.
        world = self._seatless_world()
        w = world.make_watcher(den_alert_fn=None)
        res = w.check_project("proj_basalt")
        self.assertEqual(res["skip_reason"], "no_live_lead_alpha")
        self.assertEqual(len(world.den_alerts), 0)

    def test_raising_alert_fn_never_breaks_the_wake_path(self) -> None:
        def _boom(payload):
            raise RuntimeError("bridge down")

        world = self._seatless_world()
        w = world.make_watcher(den_alert_fn=_boom)
        res = w.check_project("proj_basalt")  # must not raise
        self.assertEqual(res["skip_reason"], "no_live_lead_alpha")
        # wp-bl9.3 / CEO brg_00663fd37f: the seatless path verifies the ready
        # queue before alerting, so the injected beads query runs once; the
        # raising alert fn still never breaks the check path.
        self.assertEqual(world.ready_calls, 1)


# ---------------------------------------------------------------------------
# 3. wp-4y0.41: auto-failover never promotes a seatless standby Pack
# ---------------------------------------------------------------------------

_FAILOVER_QUOTAS = {
    "pack_neon": {"peak_pct": 93.0, "has_quota_cap": True, "exhausted": False},
    "pack_seatless": {"peak_pct": 25.0, "has_quota_cap": True, "exhausted": False},
    "pack_leaded": {"peak_pct": 30.0, "has_quota_cap": True, "exhausted": False},
    "pack_threaded": {"peak_pct": 40.0, "has_quota_cap": True, "exhausted": False},
}


def _fo_pack(
    pack_id: str, stack: str, state: str, priority: int, *, lead: str = "", thread: str | None = None
) -> dict:
    return {
        "id": pack_id,
        "slug": pack_id.removeprefix("pack_"),
        "name": pack_id,
        "model_stack_id": stack,
        "lead_alpha_handle": lead,
        "lead_thread_id": thread,
        "state": state,
        "priority": priority,
        "concurrency_cap": 3,
    }


def _fo_project(packs: list[dict]) -> dict:
    return {
        "id": "proj_fo",
        "slug": "fo-proj",
        "name": "Failover Project",
        "status": "active",
        "pack_policy": {
            "mode": "failover",
            "auto_failover": True,
            "failover_quota_pct": 90,
            "routing": "priority_or_label",
        },
        "primary_pack_id": "pack_neon",
        "packs": packs,
    }


class TestAutoFailoverSeatlessGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y041-fo-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- pure evaluation (shared by banners, cockpit and the engine) --------

    def test_pack_has_lead_helper(self) -> None:
        self.assertFalse(_projects._pack_has_lead({"lead_thread_id": None, "lead_alpha_handle": ""}))
        self.assertFalse(_projects._pack_has_lead({"lead_thread_id": "  ", "lead_alpha_handle": None}))
        self.assertTrue(_projects._pack_has_lead({"lead_thread_id": None, "lead_alpha_handle": "vela"}))
        self.assertTrue(_projects._pack_has_lead({"lead_thread_id": "harness:seat", "lead_alpha_handle": ""}))
        self.assertFalse(_projects._pack_has_lead("not-a-dict"))

    def test_seatless_only_standby_is_never_promoted(self) -> None:
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _fo_pack("pack_seatless", "claude", "standby", 2),
        ]
        res = _projects.evaluate_project_failover(
            _fo_project(packs), pack_quotas=_FAILOVER_QUOTAS, require_pack_lead=True
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["trigger_code"], "quota_threshold")
        self.assertIsNone(res["next_pack_id"])
        self.assertTrue(res["standby_pack_has_no_lead"])
        self.assertFalse(res["should_auto_failover"])
        self.assertFalse(res["show_banner"])

    def test_leaded_standby_wins_over_higher_priority_seatless(self) -> None:
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _fo_pack("pack_seatless", "claude", "standby", 2),
            _fo_pack("pack_leaded", "codex", "standby", 3, lead="vela"),
        ]
        res = _projects.evaluate_project_failover(
            _fo_project(packs), pack_quotas=_FAILOVER_QUOTAS, require_pack_lead=True
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["next_pack_id"], "pack_leaded")
        self.assertFalse(res["standby_pack_has_no_lead"])
        self.assertTrue(res["should_auto_failover"])

    def test_lead_thread_id_alone_counts_as_a_seat(self) -> None:
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin"),
            _fo_pack("pack_threaded", "claude", "standby", 2, thread="harness:seat-b"),
        ]
        res = _projects.evaluate_project_failover(
            _fo_project(packs), pack_quotas=_FAILOVER_QUOTAS, require_pack_lead=True
        )
        self.assertEqual(res["next_pack_id"], "pack_threaded")
        self.assertFalse(res["standby_pack_has_no_lead"])

    def test_banner_path_still_offers_seatless_packs(self) -> None:
        # require_pack_lead defaults to False: UI banners / the Den cockpit
        # keep their pre-wp-4y0.41 candidate selection.
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin"),
            _fo_pack("pack_seatless", "claude", "standby", 2),
        ]
        res = _projects.evaluate_project_failover(_fo_project(packs), pack_quotas=_FAILOVER_QUOTAS)
        self.assertTrue(res["triggered"])
        self.assertEqual(res["next_pack_id"], "pack_seatless")
        self.assertFalse(res["standby_pack_has_no_lead"])
        self.assertTrue(res["should_auto_failover"])

    # -- the auto-failover engine (on disk, hermetic tempfile state) --------

    def _create_project(self, packs: list[dict]) -> dict:
        proj, _state = _projects.create_project(
            {
                "name": "Failover App",
                "slug": "failover-app",
                "model_stack_id": "neon",
                "lead_alpha_handle": "",
                "lead_thread_id": "",
                "primary_pack_id": "pack_neon",
                "pack_policy": {
                    "mode": "failover",
                    "auto_failover": True,
                    "failover_quota_pct": 90,
                    "routing": "priority_or_label",
                },
                "packs": packs,
            },
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        return proj

    def test_engine_refuses_seatless_standby_without_mutation(self) -> None:
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _fo_pack("pack_seatless", "claude", "standby", 2),
        ]
        proj = self._create_project(packs)
        pid = proj["id"]

        event, eval_res, _updated, _state = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas=_FAILOVER_QUOTAS,
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertTrue(eval_res["triggered"])
        self.assertTrue(eval_res["standby_pack_has_no_lead"])
        self.assertEqual(eval_res["auto_failover_skip_reason"], "standby_pack_has_no_lead")
        self.assertFalse(eval_res["should_auto_failover"])

        # Nothing mutated: primary Pack untouched, no failover audit event.
        reloaded = _projects.get_project(pid, path=self.projects_path, projects_dir=self.projects_dir)
        self.assertEqual(reloaded["primary_pack_id"], "pack_neon")
        self.assertEqual(
            {p["id"]: p["state"] for p in reloaded["packs"]},
            {"pack_neon": "active", "pack_seatless": "standby"},
        )
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_engine_promotes_leaded_standby_over_seatless(self) -> None:
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _fo_pack("pack_seatless", "claude", "standby", 2),
            _fo_pack("pack_leaded", "codex", "standby", 3, lead="vela"),
        ]
        proj = self._create_project(packs)
        pid = proj["id"]

        event, eval_res, _updated, _state = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas=_FAILOVER_QUOTAS,
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["event"], "pack_failover")
        self.assertEqual(event["trigger"], "auto_failover")
        self.assertEqual(event["from_pack_id"], "pack_neon")
        self.assertEqual(event["to_pack_id"], "pack_leaded")
        self.assertEqual(eval_res["next_pack_id"], "pack_leaded")
        self.assertTrue(eval_res["should_auto_failover"])

        reloaded = _projects.get_project(pid, path=self.projects_path, projects_dir=self.projects_dir)
        self.assertEqual(reloaded["primary_pack_id"], "pack_leaded")
        states = {p["id"]: p["state"] for p in reloaded["packs"]}
        self.assertEqual(states["pack_leaded"], "active")
        self.assertEqual(states["pack_neon"], "draining")
        # The seatless Pack was skipped: never promoted, never drained.
        self.assertEqual(states["pack_seatless"], "standby")
        self.assertEqual(len(list(self.projects_dir.rglob("pack-events.jsonl"))), 1)

    def test_basalt_offline_zeros_free_slots_and_default_den_alert_uses_bridge(self) -> None:
        # SF-1: basalt_online=False must return 0 free slots even when counts look positive.
        w = _rqw.ReadyQueueWatcher(None)
        self.assertEqual(
            w._basalt_free_slots({"workers": {"basalt_online": False, "basalt_slots_available": 4}}),
            0,
        )
        self.assertEqual(
            w._basalt_free_slots({"workers": {"basalt_online": True, "basalt_slots_available": 4}}),
            4,
        )

        # MF-2: _default_den_alert delivers via bridge.build_den_virtual_project + create_bridge_message.
        sent = []
        class _FakeBridge:
            def build_den_virtual_project(self):
                return {"id": "den", "slug": "den", "is_den_virtual": True}
            def create_bridge_message(self, target, payload, **kwargs):
                sent.append((target, payload, kwargs))
                return {"id": "brg_test"}
        class _FakeSrv:
            _bridge = _FakeBridge()
        w2 = _rqw.ReadyQueueWatcher(_FakeSrv())
        w2._default_den_alert({
            "project_id": "proj_x",
            "project_name": "BeatStash",
            "slug": "beatstash",
            "reason": "no_live_lead_alpha",
            "subject": "BeatStash stuck in no_live_lead_alpha",
            "body": "No live Lead Alpha seat found.",
        })
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0]["id"], "den")
        self.assertEqual(sent[0][2]["mode"], "inbox")
        self.assertEqual(sent[0][2]["from_project_id"], "proj_x")

    def test_manual_failover_to_seatless_pack_still_allowed(self) -> None:
        # The guard is auto-only: an explicit manual failover to a seatless
        # Pack must keep working (wp-4y0.41 preserves manual failover).
        packs = [
            _fo_pack("pack_neon", "neon", "active", 1, lead="torin"),
            _fo_pack("pack_seatless", "claude", "standby", 2),
        ]
        proj = self._create_project(packs)
        pid = proj["id"]

        event, _proj, _state = _projects.failover_project_pack(
            pid,
            "pack_seatless",
            reason="manual operator failover",
            trigger="manual",
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["to_pack_id"], "pack_seatless")
        reloaded = _projects.get_project(pid, path=self.projects_path, projects_dir=self.projects_dir)
        self.assertEqual(reloaded["primary_pack_id"], "pack_seatless")


if __name__ == "__main__":
    unittest.main()