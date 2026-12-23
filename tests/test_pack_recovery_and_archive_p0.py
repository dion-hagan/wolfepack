"""wp-4y0.47: Pack recovery lifecycle contract + archived-thread reconciliation.

Covers the three P0 bugs observed on live WolfeDen state (2026-12-23):

  A. ``recover_exhausted_packs`` reclassified EVERY non-primary
     ``quota_exhausted``/``draining`` Pack whose quota had healed — including
     manually drained Packs with no exhaustion evidence (``previous_exhausted_window:
     null``). Only Packs with recorded *automatic* exhaustion evidence AND a
     seated Lead Alpha may auto-recover; a manual drain stays parked.
  B. Automatic failover promoted a leadless Pack to primary through the
     banner one-click path (``enrich_projects`` evaluated without
     ``require_pack_lead``). A seatless Pack must never be an auto-promotion
     target, while an explicit human ``trigger="manual"`` stays allowed.
  C. ``paused``/``archived`` projects must be untouched by both the recovery
     sweep and the auto-failover engine.
  D. ``GET /api/sessions/<id>/status`` reported ``archived: false`` for
     sessions whose id sat past ``_clean_id_list``'s default 500-entry cap in
     the persisted ``archived_ids`` list, and ``enrich_projects`` counted
     archived threads in project/pack thread counts.

Every disk fixture lives in a per-test ``tempfile.TemporaryDirectory``; live
``~/.wolfepack`` / ``~/.claude`` state is never read or mutated (the
``tests._isolation`` sandbox is installed before the backend import).
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402

from tests.test_wp_bl9_4_failover_core import (  # noqa: E402
    NOW_ISO,
    PAST_ISO,
    _DiskMixin,
    _pack,
    _quota,
)


# ---------------------------------------------------------------------------
# A. Recovery lifecycle contract — evidence + lead required to auto-recover.
# ---------------------------------------------------------------------------


class TestRecoveryLifecycleContract(_DiskMixin, unittest.TestCase):
    def test_manual_drain_with_healed_quota_stays_draining(self):
        """The live 08:37Z bug shape: ``draining``, no window, 0% quota, led.

        ``recovery_eligible`` is True (peak below the hysteresis floor) but the
        Pack has NO recorded automatic exhaustion — the sweep must not touch it.
        """
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "draining", 2, lead="pup-c"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=0.0)}

        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "draining")
        # Sanity: the quota really was recovery-eligible — the evidence gate,
        # not the quota, is what kept the Pack parked.
        stored = _pack("pack_claude", "claude", "draining", 2, lead="pup-c")
        self.assertTrue(
            _projects._resolve_pack_quota(
                stored, pack_quotas=quotas, threshold_pct=90, now=NOW_ISO
            )["recovery_eligible"]
        )
        self.assertEqual(self._event_lines(pid), [])
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_auto_exhausted_pack_recovers_below_hysteresis_threshold(self):
        """Control: recorded ``five_hour`` window + healed quota still recovers."""
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "quota_exhausted", 2, lead="pup-c",
                  window="five_hour", resets_at=PAST_ISO),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=10.0)}

        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "pack_quota_recovered")
        self.assertEqual(events[0]["pack_id"], "pack_claude")
        self.assertEqual(events[0]["previous_exhausted_window"], "five_hour")
        beta = self._pack_state(pid, "pack_claude")
        self.assertEqual(beta["state"], "standby")
        self.assertIsNone(beta["exhausted_window"])

    def test_quota_exhausted_at_stamp_is_evidence_and_survives_reload(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "draining", 2, lead="pup-c"),
        ]
        packs[1]["quota_exhausted_at"] = PAST_ISO
        proj = self._create(packs)
        pid = proj["id"]
        # Normalization must carry the stamp through create/reload.
        self.assertEqual(self._pack_state(pid, "pack_claude")["quota_exhausted_at"], PAST_ISO)

        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=0.0)}
        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(len(events), 1)
        beta = self._pack_state(pid, "pack_claude")
        self.assertEqual(beta["state"], "standby")
        # The stale stamp is cleared so a LATER manual drain never inherits it.
        self.assertIsNone(beta["quota_exhausted_at"])

    def test_manual_window_is_never_auto_evidence(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "draining", 2, lead="pup-c", window="manual"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=0.0)}

        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "draining")

    def test_leadless_pack_with_evidence_stays_parked(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "quota_exhausted", 2, lead="",
                  window="five_hour", resets_at=PAST_ISO),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=5.0)}

        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "quota_exhausted")

    def test_engine_wont_promote_manually_drained_pack(self):
        """Primary over threshold: the manual-drain Pack is never the target."""
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "draining", 2, lead="pup-c"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=95.0), "pack_claude": _quota(peak=5.0)}

        eval_res = _projects.evaluate_project_failover(
            self._reload(pid), pack_quotas=quotas, require_pack_lead=True, now=NOW_ISO,
        )
        self.assertTrue(eval_res["triggered"])
        self.assertFalse(eval_res["should_auto_failover"])
        self.assertIsNone(eval_res["next_pack_id"])
        self.assertEqual(eval_res["recoverable_pack_ids"], [])

        event, _eval2, _p, _s = _projects.maybe_auto_failover_project(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "draining")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")
        self.assertEqual(self._event_lines(pid), [])

    # wp-4y0.47 review fix: the engine's quota_threshold drain writes no window
    # marker (the Pack peaked but never exhausted), so the drain itself must
    # carry provenance — a healed threshold drain recovers, a human-set drain
    # stays parked, and an unhealed threshold drain stays put.

    def _engine_threshold_drain(self, pid):
        """Tick the engine until the primary is threshold-drained.

        ``pack_neon`` peaks at 95% (over the 90% threshold, NOT exhausted): the
        engine fails over to ``pack_claude`` and leaves ``pack_neon``
        ``draining`` with no window marker — the shape the review flagged.
        """
        event, eval_res, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_neon": _quota(peak=95.0), "pack_claude": _quota(peak=20.0)},
            now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["event"], "pack_failover")
        self.assertEqual(eval_res["trigger_code"], "quota_threshold")
        self.assertEqual(eval_res["drain_recommended_state"], "draining")
        neon = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon["state"], "draining")
        # No window marker on a threshold drain (the Pack never exhausted).
        self.assertIsNone(neon["exhausted_window"])
        return eval_res

    def test_engine_threshold_drain_recovers_when_quota_heals(self):
        """The review's broken shape: threshold drain -> heal -> sweep.

        Before the fix the engine drain carried no evidence at all, the sweep
        read it as a human drain, and the Pack never returned to standby.
        """
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead="pup-c", thread="harness:lead-2"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        self._engine_threshold_drain(pid)

        # The engine drain now carries provenance the evidence gate accepts.
        neon = self._pack_state(pid, "pack_neon")
        self.assertTrue(neon["quota_exhausted_at"])

        # Ranking side: once healed, the Pack is a recoverable candidate again.
        healed = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=20.0)}
        eval_res = _projects.evaluate_project_failover(
            self._reload(pid), pack_quotas=healed, require_pack_lead=True, now=NOW_ISO,
        )
        self.assertEqual(eval_res["recoverable_pack_ids"], ["pack_neon"])

        # Sweep side: the healed Pack moves back to standby, stamp cleared.
        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=healed, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "pack_quota_recovered")
        self.assertEqual(events[0]["pack_id"], "pack_neon")
        neon_after = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon_after["state"], "standby")
        self.assertIsNone(neon_after["quota_exhausted_at"])

    def test_manual_failover_drain_stays_parked_when_quota_heals(self):
        """A HUMAN failover (default trigger) drains to ``draining`` with no
        engine provenance: even with fully healed quota the sweep must not
        re-seat it — that stays a human decision."""
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead="pup-c", thread="harness:lead-2"),
        ]
        proj = self._create(packs)
        pid = proj["id"]

        _projects.failover_project_pack(
            pid, "pack_claude",
            reason="human decision",
            drain_current_state="draining",
            actor="manager",
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        neon = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon["state"], "draining")
        self.assertIsNone(neon["quota_exhausted_at"])

        healed = {"pack_neon": _quota(peak=10.0), "pack_claude": _quota(peak=20.0)}
        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=healed, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_neon")["state"], "draining")

    def test_manual_redrain_clears_old_engine_stamp(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead="pup-c", thread="harness:lead-2"),
        ]
        # Persisted primary with provenance left over from an earlier engine drain.
        packs[0]["quota_exhausted_at"] = PAST_ISO
        pid = self._create(packs)["id"]
        self.assertEqual(self._pack_state(pid, "pack_neon")["quota_exhausted_at"], PAST_ISO)
        _projects.failover_project_pack(
            pid, "pack_claude", trigger="banner_1click", drain_current_state="draining",
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(self._pack_state(pid, "pack_neon")["quota_exhausted_at"])
        events, _, _ = _projects.recover_exhausted_packs(
            pid, pack_quotas={"pack_neon": _quota(peak=10.0), "pack_claude": _quota(peak=20.0)},
            now=NOW_ISO, path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_neon")["state"], "draining")

    def test_engine_threshold_drain_stays_parked_while_still_hot(self):
        """Threshold drain that has NOT healed: the stamp is evidence, but the
        quota is still over the hysteresis floor, so the sweep leaves it alone."""
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead="pup-c", thread="harness:lead-2"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        self._engine_threshold_drain(pid)

        # 80% sits in the hysteresis band: under the 90% threshold, over the
        # 75% recovery floor — recovery_eligible is False.
        still_hot = {"pack_neon": _quota(peak=80.0), "pack_claude": _quota(peak=20.0)}
        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=still_hot, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        neon = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon["state"], "draining")
        # The provenance stamp survives untouched for the next healed tick.
        self.assertTrue(neon["quota_exhausted_at"])


# ---------------------------------------------------------------------------
# B. Leadless Packs are never an automatic promotion target.
# ---------------------------------------------------------------------------


class TestLeadlessNeverAutoPromoted(_DiskMixin, unittest.TestCase):
    def test_engine_refuses_seatless_standby_over_threshold(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead=""),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=95.0), "pack_claude": _quota(peak=10.0)}

        event, eval_res, _p, _s = _projects.maybe_auto_failover_project(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertTrue(eval_res["triggered"])
        self.assertTrue(eval_res["standby_pack_has_no_lead"])
        self.assertIsNone(eval_res["next_pack_id"])
        self.assertEqual(eval_res["auto_failover_skip_reason"], "standby_pack_has_no_lead")
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_neon")
        self.assertEqual(
            next(p for p in reloaded["packs"] if p["id"] == "pack_claude")["state"], "standby"
        )

    def test_enrich_never_offers_seatless_next_pack_for_one_click(self):
        """The 08:51Z leak: the banner one-click posts ``failover_status.next_pack_id``."""
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead=""),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        state = _projects.load_projects_state(
            path=self.projects_path, projects_dir=self.projects_dir
        )
        quotas = {"pack_neon": _quota(peak=95.0), "pack_claude": _quota(peak=10.0)}
        enriched = _projects.enrich_projects(
            state, [], alphas=[], pack_quotas=quotas, projects_dir=self.projects_dir,
        )
        item = next(p for p in enriched if p["id"] == pid)
        fo = item["failover_status"]
        self.assertTrue(fo["triggered"])
        self.assertIsNone(fo["next_pack_id"])
        self.assertFalse(fo["should_auto_failover"])
        self.assertEqual(fo["auto_failover_skip_reason"], "standby_pack_has_no_lead")

    def test_auto_trigger_failover_rejects_seatless_target(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead=""),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        with self.assertRaises(ValueError) as ctx:
            _projects.failover_project_pack(
                pid, "pack_claude", trigger="auto_failover",
                path=self.projects_path, projects_dir=self.projects_dir,
            )
        self.assertIn("no lead", str(ctx.exception))
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")

    def test_manual_trigger_failover_to_seatless_stays_allowed(self):
        """wp-4y0.41 contract: a human may still seat a leadless Pack on purpose."""
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead=""),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        event, _p, _s = _projects.failover_project_pack(
            pid, "pack_claude", reason="manual operator failover", trigger="manual",
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(event["to_pack_id"], "pack_claude")
        self.assertFalse(event["to_lead_alpha_handle"])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_claude")


# ---------------------------------------------------------------------------
# C. paused / archived projects are never auto-mutated.
# ---------------------------------------------------------------------------


class TestPausedArchivedProjectsUntouched(_DiskMixin, unittest.TestCase):
    def _make_recoverable_project(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "quota_exhausted", 2, lead="pup-c",
                  window="five_hour", resets_at=PAST_ISO),
        ]
        proj = self._create(packs)
        return proj["id"]

    def _set_status(self, pid, status):
        _projects.update_project(
            pid, {"status": status},
            path=self.projects_path, projects_dir=self.projects_dir,
        )

    def test_paused_project_recovery_sweep_is_a_noop(self):
        pid = self._make_recoverable_project()
        self._set_status(pid, "paused")
        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=5.0)}
        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "quota_exhausted")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_archived_project_recovery_sweep_is_a_noop(self):
        pid = self._make_recoverable_project()
        self._set_status(pid, "archived")
        quotas = {"pack_neon": _quota(peak=40.0), "pack_claude": _quota(peak=5.0)}
        events, _res, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "quota_exhausted")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_paused_project_engine_never_promotes(self):
        pid = self._make_recoverable_project()
        self._set_status(pid, "paused")
        quotas = {"pack_neon": _quota(peak=95.0), "pack_claude": _quota(peak=5.0)}
        event, eval_res, _p, _s = _projects.maybe_auto_failover_project(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertFalse(eval_res["should_auto_failover"])
        self.assertEqual(eval_res["auto_failover_skip_reason"], "project_paused")
        self.assertEqual(eval_res["recovered_packs"], [])
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_neon")
        self.assertEqual(
            next(p for p in reloaded["packs"] if p["id"] == "pack_claude")["state"],
            "quota_exhausted",
        )

    def test_archived_project_engine_never_promotes(self):
        pid = self._make_recoverable_project()
        self._set_status(pid, "archived")
        quotas = {"pack_neon": _quota(peak=95.0), "pack_claude": _quota(peak=5.0)}
        event, eval_res, _p, _s = _projects.maybe_auto_failover_project(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertFalse(eval_res["should_auto_failover"])
        self.assertEqual(eval_res["auto_failover_skip_reason"], "project_archived")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")


# ---------------------------------------------------------------------------
# D. enrich_projects thread counts exclude archived threads (history intact).
# ---------------------------------------------------------------------------


class TestArchivedThreadCountReconciliation(_DiskMixin, unittest.TestCase):
    def _setup_project(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_claude", "claude", "standby", 2, lead="pup-c", thread="harness:lead-2"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        for tid in (
            "harness:live-1",
            "harness:arch-id-1",
            "harness:arch-alias-1",
            "harness:arch-flag-1",
        ):
            _projects.assign_thread_project(
                tid, pid, path=self.projects_path, projects_dir=self.projects_dir
            )
        return pid

    def _sessions(self):
        return [
            {"id": "harness:live-1", "status": "running",
             "updated_at": "2026-12-23T08:00:00Z",
             "stats": {"est_cost_usd": 1.5, "is_subscription": False, "is_local": False}},
            {"id": "harness:arch-id-1", "status": "completed",
             "updated_at": "2026-12-23T07:00:00Z",
             "stats": {"est_cost_usd": 0.5}},
            {"id": "harness:arch-alias-1", "status": "completed",
             "alias_ids": ["harness:alias-x"], "updated_at": "2026-12-23T06:00:00Z",
             "stats": {"est_cost_usd": 0.25}},
            {"id": "harness:arch-flag-1", "status": "completed", "archived": True,
             "updated_at": "2026-12-23T05:00:00Z",
             "stats": {"est_cost_usd": 0.25}},
        ]

    def _load_state_with_pack_map(self, pid):
        state = _projects.load_projects_state(
            path=self.projects_path, projects_dir=self.projects_dir
        )
        for p in state["projects"]:
            if p["id"] == pid:
                p["thread_packs"] = {
                    "harness:live-1": "pack_neon",
                    "harness:arch-id-1": "pack_claude",
                    "harness:arch-alias-1": "pack_claude",
                    "harness:arch-flag-1": "pack_claude",
                }
        return state

    def test_thread_counts_exclude_listed_aliased_and_flagged(self):
        pid = self._setup_project()
        state = self._load_state_with_pack_map(pid)
        enriched = _projects.enrich_projects(
            state, self._sessions(), alphas=[], projects_dir=self.projects_dir,
            archived_ids=["harness:arch-id-1", "harness:alias-x"],
        )
        item = next(p for p in enriched if p["id"] == pid)
        # Counts exclude every archived flavour...
        self.assertEqual(item["thread_count"], 1)
        self.assertEqual(item["thread_ids"], ["harness:live-1"])
        neon = next(p for p in item["packs"] if p["id"] == "pack_neon")
        claude = next(p for p in item["packs"] if p["id"] == "pack_claude")
        self.assertEqual(neon["thread_count"], 1)
        self.assertEqual(claude["thread_count"], 0)
        self.assertEqual(claude["thread_ids"], [])
        # ...while spend/running still reflect ALL assigned threads (history kept).
        self.assertEqual(item["running_count"], 1)
        self.assertEqual(item["spend_usd"], 2.5)
        self.assertEqual(claude["spend_usd"], 1.0)
        self.assertEqual(neon["spend_usd"], 1.5)

    def test_without_archived_ids_only_the_row_flag_filters(self):
        """No ``archived_ids`` passed -> list/alias filtering is OFF, but the
        row-level ``archived`` flag is ALWAYS honored (it predates this change).

        So ``arch-id-1`` and ``arch-alias-1`` count again, while the
        row-flagged ``arch-flag-1`` stays excluded.
        """
        pid = self._setup_project()
        state = self._load_state_with_pack_map(pid)
        enriched = _projects.enrich_projects(
            state, self._sessions(), alphas=[], projects_dir=self.projects_dir,
        )
        item = next(p for p in enriched if p["id"] == pid)
        self.assertEqual(item["thread_count"], 3)
        self.assertEqual(
            sorted(item["thread_ids"]),
            ["harness:arch-alias-1", "harness:arch-id-1", "harness:live-1"],
        )
        claude = next(p for p in item["packs"] if p["id"] == "pack_claude")
        self.assertEqual(claude["thread_count"], 2)


# ---------------------------------------------------------------------------
# E. GET /api/sessions/<id>/status honours the FULL persisted archived_ids.
# ---------------------------------------------------------------------------


class TestSessionStatusArchivedFlag(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(
            prefix="wp-4y047-status-", ignore_cleanup_errors=True
        )
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.cfg_path = self.tmp / "wolfeden.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_cfg(self, archived_ids):
        self.cfg_path.write_text(
            json.dumps({"archived_ids": archived_ids}), encoding="utf-8"
        )

    def _write_run(self, run_id, **extra):
        meta = {
            "id": "harness:%s" % run_id,
            "run_id": run_id,
            "status": "done",
            "model": "claude-opus-5-5",
            "started_at": "2026-12-23T07:00:00Z",
            "updated_at": "2026-12-23T08:00:00Z",
        }
        meta.update(extra)
        meta_path = self.runs_dir / ("%s.meta.json" % run_id)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        events_path = self.runs_dir / ("%s.events.jsonl" % run_id)
        events_path.write_text("", encoding="utf-8")
        return meta_path, events_path

    def _status(self, encoded_id):
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False):
            return _session_ops.get_session_status(
                encoded_id, caller={"kind": "human"}, srv=_server
            )

    def test_archived_beyond_legacy_500_cap_reports_true(self):
        """BeatStash shape: 1415 persisted ids, the thread at index ~732."""
        filler = ["harness:filler-%04d" % i for i in range(1414)]
        archived_ids = filler[:732] + ["harness:target-run"] + filler[732:]
        self.assertEqual(len(archived_ids), 1415)
        self.assertGreater(archived_ids.index("harness:target-run"), 500)
        self._write_cfg(archived_ids)
        meta_path, events_path = self._write_run("target-run")
        with mock.patch.object(_server, "_find_harness_files",
                               return_value=(meta_path, events_path)):
            code, body = self._status("harness:target-run")
        self.assertEqual(code, 200)
        self.assertEqual(body["id"], "harness:target-run")
        self.assertTrue(body["archived"])

    def test_alias_in_archived_list_reports_true(self):
        """The tri-check's alias branch: a PAST id in the list still archives.

        ``_enrich_harness_entry`` rebuilds the meta dict without ``alias_ids``
        (production rows get theirs from the alias map), so this test mocks the
        enrich step to isolate ``session_ops``' alias reconciliation. The
        un-mocked path is covered by ``TestArchivedThreadCountReconciliation``.
        """
        filler = ["harness:filler-%04d" % i for i in range(600)]
        archived_ids = filler[:550] + ["harness:old-alias"] + filler[550:]
        self._write_cfg(archived_ids)
        meta_path, events_path = self._write_run(
            "target-run", alias_ids=["harness:old-alias"]
        )
        with mock.patch.object(_server, "_find_harness_files",
                               return_value=(meta_path, events_path)), \
             mock.patch.object(_server, "_enrich_harness_entry",
                               side_effect=lambda m, k, events_path=None: dict(m)):
            code, body = self._status("harness:target-run")
        self.assertEqual(code, 200)
        self.assertTrue(body["archived"])

    def test_unlisted_session_reports_false(self):
        filler = ["harness:filler-%04d" % i for i in range(600)]
        self._write_cfg(filler)
        meta_path, events_path = self._write_run("target-run")
        with mock.patch.object(_server, "_find_harness_files",
                               return_value=(meta_path, events_path)):
            code, body = self._status("harness:target-run")
        self.assertEqual(code, 200)
        self.assertFalse(body["archived"])


# ---------------------------------------------------------------------------
# F. Server wiring: the uncapped archived_ids set reaches enrich_projects.
# ---------------------------------------------------------------------------


class TestServerArchivedIdsWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(
            prefix="wp-4y047-wiring-", ignore_cleanup_errors=True
        )
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.cfg_path = self.tmp / "wolfeden.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_active_archived_ids_is_uncapped(self):
        filler = ["harness:filler-%04d" % i for i in range(1414)]
        archived_ids = filler[:732] + ["harness:target-run"] + filler[732:]
        self.cfg_path.write_text(
            json.dumps({"archived_ids": archived_ids}), encoding="utf-8"
        )
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path):
            got = _server._active_archived_ids()
        self.assertEqual(len(got), 1415)
        self.assertIn("harness:target-run", got)

    def test_uncached_enrich_passes_uncapped_archived_ids(self):
        filler = ["harness:filler-%04d" % i for i in range(600)]
        archived_ids = filler[:550] + ["harness:target-run"] + filler[550:]
        self.cfg_path.write_text(
            json.dumps({"archived_ids": archived_ids}), encoding="utf-8"
        )
        captured = {}

        def _fake_enrich(state, sessions, **kwargs):
            captured["kwargs"] = kwargs
            return []

        fake_projects = mock.Mock()
        fake_projects.enrich_projects.side_effect = _fake_enrich
        watcher = mock.Mock()
        watcher.get_project_status.return_value = None
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server, "_projects", fake_projects), \
             mock.patch.object(_server, "_build_pack_quota_context",
                               return_value=({}, {}, {})), \
             mock.patch.object(_server, "_list_sessions_readonly", return_value=[]), \
             mock.patch.object(_server, "_get_ready_queue_watcher", return_value=watcher):
            out = _server._enrich_projects_with_quotas_uncached(
                {"projects": [], "thread_projects": {}}, sessions=[]
            )
        self.assertEqual(out, [])
        self.assertEqual(captured["kwargs"]["archived_ids"], set(archived_ids))


from tests.test_multipack_rail_failover import _HermeticHTTPBase


class TestFailoverTriggerBoundary(_HermeticHTTPBase):
    def test_http_rejects_engine_trigger_but_preserves_banner_label(self):
        caller = {"kind": "agent", "tier": "den_lead", "alpha_handle": "lead"}
        route = "/api/projects/proj_fo/failover"
        with mock.patch.object(_server.WolfeDenHandler, "_enforce_mutation_auth", return_value=True), \
             mock.patch.object(_server.WolfeDenHandler, "_require_valid_caller", return_value=caller), \
             mock.patch.object(_projects, "get_project", return_value={"id": "proj_fo"}), \
             mock.patch.object(_server, "_build_pack_quota_context", return_value=({}, {}, {})), \
             mock.patch.object(_projects, "evaluate_project_failover", return_value={}), \
             mock.patch.object(_projects, "failover_project_pack", side_effect=ValueError("stop after boundary")) as failover:
            for trigger in ("auto_failover", " AUTO_FAILOVER "):
                with self.subTest(trigger=trigger):
                    status, result = self._req("POST", route, {"target_pack_id": "pack_claude", "trigger": trigger})
                    self.assertEqual(status, 400)
                    self.assertIn("reserved for the quota engine", result["error"])
                    failover.assert_not_called()
            status, result = self._req("POST", route, {"target_pack_id": "pack_claude", "trigger": "banner_1click"})
            self.assertEqual(status, 400)
            self.assertEqual(result["error"], "stop after boundary")
            self.assertEqual(failover.call_args.kwargs["trigger"], "banner_1click")


if __name__ == "__main__":
    unittest.main(verbosity=2)