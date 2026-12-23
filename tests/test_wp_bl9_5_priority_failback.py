"""wp-bl9.5: automatic priority failback on a recovered eligible pack — hermetic tests.

Bead brg_c5960ca17a. Covers:

  A. ``evaluate_project_failback`` (pure, no disk): strict opt-in guards
     (mode / auto_failover / human_only / paused / archived / single-pack),
     triggered-primary deferral, manual-switch lock, ping-pong cooldown (never
     bypassed on failback), busy-thread deferral, and candidate eligibility —
     highest priority wins; leadless, paused, manually drained, stale, unknown,
     exhausted and above-hysteresis-floor quota all refuse; uncapped runtimes
     always pass. Plus the diagnostics surface.
  B. ``maybe_auto_failback_project`` engine (per-test tempdir): quiet-state
     promotion with durable context preserved, the full exhaustion → recovery
     → failback cycle, highest-priority selection, engine-side refusals
     (stale quota, leadless + ``auto_failback`` target guard, manual drain,
     spend-guard exhausted platform), cooldown block/expiry, manual-switch
     lock and clearing, busy-thread deferral, restart durability &
     idempotence, and a correctly-ordered idle project staying quiet.
  C. ``sweep_non_primary_exhausted_projects`` / ``apply_project_auto_eval``
     orchestration: the sweep fails back with zero exhaustion markers and no
     browser activity; the ungated full tick still fails over on the primary's
     own threshold; sweep/enrich busy-thread deferral; and the enrich-path
     full cycle (failover → recovery → failback) through the server
     delegation path.

Every disk fixture lives in a per-test ``tempfile.TemporaryDirectory`` with
``tests._isolation.install_test_sandbox()``; live ``~/.wolfepack`` /
``~/.claude`` state is never read or mutated.
"""

from __future__ import annotations

import datetime
import os
import pathlib
import sys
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

import pack_failover as _pf  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

from tests.test_wp_bl9_4_failover_core import (  # noqa: E402
    FUTURE_ISO,
    NOW,
    NOW_ISO,
    PAST_ISO,
    _DiskMixin,
    _iso,
    _pack,
    _project,
    _quota,
)
from tests.test_wp_bl9_4_server_failover import _FakeSrv, _SrvDiskMixin  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _alpha(state: str = "standby", prio: int = 1, **kw) -> dict:
    """The higher-priority (priority 1) claude Pack — the usual failback candidate."""
    return _pack("pack_alpha", "claude", state, prio, lead="torin",
                 thread="harness:lead-a", **kw)


def _beta(state: str = "active", prio: int = 2, **kw) -> dict:
    """The lower-priority (priority 2) neon Pack — the usual failover fallback."""
    return _pack("pack_beta", "neon", state, prio, lead="pup-b",
                 thread="harness:lead-b", **kw)


def _base_project(*, alpha_state: str = "standby", beta_state: str = "active", **policy) -> dict:
    """pack_alpha (prio 1) + pack_beta (prio 2, primary): the failback shape."""
    return _project([_alpha(state=alpha_state), _beta(state=beta_state)],
                    primary="pack_beta", **policy)


def _fresh_quotas(*, alpha_peak: float = 20.0, beta_peak: float = 25.0) -> dict:
    return {"pack_alpha": _quota(peak=alpha_peak), "pack_beta": _quota(peak=beta_peak)}


def _blockers(eval_res: dict) -> list:
    return [(b.get("pack_id"), b.get("blocker")) for b in eval_res.get("candidate_blockers") or []]


# ---------------------------------------------------------------------------
# A. evaluate_project_failback — pure evaluation, no disk.
# ---------------------------------------------------------------------------


class TestEvaluateFailbackPure(unittest.TestCase):
    def test_recovered_higher_priority_standby_is_eligible(self):
        proj = _base_project()
        res = _projects.evaluate_project_failback(proj, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["skip_reason"], "")
        self.assertEqual(res["candidate_pack_id"], "pack_alpha")
        self.assertEqual(res["candidate_priority"], 1)
        self.assertEqual(res["candidate_peak_pct"], 20.0)
        self.assertEqual(res["threshold_pct"], 90)
        self.assertEqual(res["recovery_threshold_pct"], 75)
        self.assertFalse(res["cooldown_active"])
        self.assertFalse(res["manual_switch_locked"])
        self.assertTrue(res["reason"].startswith("Priority failback:"))
        self.assertIn("outranks primary", res["reason"])
        self.assertIn("20.0%", res["reason"])

    def test_picks_highest_priority_eligible_candidate(self):
        packs = [
            _alpha(state="standby"),                                  # prio 1, quota 40
            _pack("pack_top2", "codex", "standby", 2, lead="pup-2"),  # prio 2, quota 20
            _beta(state="active", prio=3),                            # primary, prio 3
        ]
        proj = _project(packs, primary="pack_beta")
        quotas = {"pack_alpha": _quota(peak=40.0), "pack_top2": _quota(peak=20.0),
                  "pack_beta": _quota(peak=30.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertTrue(res["eligible"])
        # Both are eligible; priority 1 wins even though its quota is hotter.
        self.assertEqual(res["candidate_pack_id"], "pack_alpha")
        self.assertEqual(res["candidate_priority"], 1)

    def test_equal_or_lower_priority_never_a_candidate(self):
        packs = [
            _alpha(state="active", prio=1),   # primary
            _beta(state="standby", prio=2),
            _pack("pack_gamma", "codex", "standby", 3, lead="pup-c"),
        ]
        proj = _project(packs, primary="pack_alpha")
        quotas = {"pack_alpha": _quota(peak=30.0), "pack_beta": _quota(peak=20.0),
                  "pack_gamma": _quota(peak=30.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertIsNone(res["candidate_pack_id"])
        # Priority order already prefers the current Pack: not even a blocker entry.
        self.assertEqual(res["candidate_blockers"], [])

    def test_priority_tie_breaks_by_listed_order(self):
        packs = [
            _pack("pack_top1", "claude", "standby", 1, lead="torin"),
            _pack("pack_top2", "codex", "standby", 1, lead="pup-2"),
            _pack("pack_low", "neon", "active", 2, lead="pup-low"),
        ]
        proj = _project(packs, primary="pack_low")
        quotas = {"pack_top1": _quota(peak=40.0), "pack_top2": _quota(peak=20.0),
                  "pack_low": _quota(peak=30.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["candidate_pack_id"], "pack_top1")

    def test_stale_reading_refused(self):
        proj = _base_project()
        quotas = {"pack_alpha": _quota(quota_live=False, peak=20.0),
                  "pack_beta": _quota(peak=25.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertEqual(_blockers(res), [("pack_alpha", "quota_stale")])

    def test_missing_reading_refused(self):
        proj = _base_project()
        # No entry at all for pack_alpha: an absent reading is not fresh data.
        res = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(_blockers(res), [("pack_alpha", "quota_stale")])

    def test_unknown_peak_refused(self):
        proj = _base_project()
        quotas = {"pack_alpha": _quota(), "pack_beta": _quota(peak=25.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(_blockers(res), [("pack_alpha", "quota_unknown")])

    def test_exhausted_reading_refused(self):
        proj = _base_project()
        quotas = {"pack_alpha": _quota(peak=100.0, five=100.0, exhausted=True),
                  "pack_beta": _quota(peak=25.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(_blockers(res), [("pack_alpha", "quota_exhausted")])

    def test_recovery_floor_boundary(self):
        # threshold 90 -> hysteresis floor 75: >= 75 refuses, < 75 passes.
        proj = _base_project()
        at_floor = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=75.0),
                               "pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertFalse(at_floor["eligible"])
        self.assertEqual(_blockers(at_floor), [("pack_alpha", "quota_above_recovery_floor")])
        below = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=74.0),
                               "pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertTrue(below["eligible"])

    def test_custom_threshold_shifts_recovery_floor(self):
        proj = _base_project(threshold=60)
        res = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=50.0),
                               "pack_beta": _quota(peak=30.0)}, now=NOW_ISO)
        self.assertEqual(res["threshold_pct"], 60)
        self.assertEqual(res["recovery_threshold_pct"], 45)
        self.assertFalse(res["eligible"])
        self.assertEqual(_blockers(res), [("pack_alpha", "quota_above_recovery_floor")])
        ok = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=40.0),
                               "pack_beta": _quota(peak=30.0)}, now=NOW_ISO)
        self.assertTrue(ok["eligible"])

    def test_uncapped_candidates_always_eligible(self):
        # Explicitly uncapped reading: no cap to recover past.
        proj = _base_project()
        res = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=95.0, has_cap=False),
                               "pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["candidate_pack_id"], "pack_alpha")
        # A ``local`` Pack with no reading at all is uncapped by platform.
        proj2 = _project([_pack("pack_local", "local", "standby", 1, lead="loc"),
                          _beta(state="active")], primary="pack_beta")
        res2 = _projects.evaluate_project_failback(
            proj2, pack_quotas={"pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertTrue(res2["eligible"])
        self.assertEqual(res2["candidate_pack_id"], "pack_local")

    def test_leadless_candidate_refused(self):
        packs = [_pack("pack_alpha", "claude", "standby", 1), _beta(state="active")]
        proj = _project(packs, primary="pack_beta")
        res = _projects.evaluate_project_failback(proj, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "standby_pack_has_no_lead")
        self.assertEqual(_blockers(res), [("pack_alpha", "leadless")])

    def test_mixed_blockers_use_generic_reason(self):
        packs = [
            _pack("pack_alpha", "claude", "standby", 1),               # leadless
            _pack("pack_top2", "codex", "standby", 2, lead="pup-2"),   # stale quota
            _beta(state="active", prio=3),                             # primary
        ]
        proj = _project(packs, primary="pack_beta")
        quotas = {"pack_top2": _quota(quota_live=False, peak=20.0),
                  "pack_beta": _quota(peak=30.0)}
        res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertEqual(
            _blockers(res),
            [("pack_alpha", "leadless"), ("pack_top2", "quota_stale")],
        )

    def test_require_pack_lead_false_admits_leadless(self):
        packs = [_pack("pack_alpha", "claude", "standby", 1), _beta(state="active")]
        proj = _project(packs, primary="pack_beta")
        res = _projects.evaluate_project_failback(
            proj, pack_quotas=_fresh_quotas(), require_pack_lead=False, now=NOW_ISO)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["candidate_pack_id"], "pack_alpha")

    def test_paused_pack_refused(self):
        proj = _project([_alpha(state="paused"), _beta(state="active")], primary="pack_beta")
        res = _projects.evaluate_project_failback(proj, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(_blockers(res), [("pack_alpha", "pack_paused")])

    def test_manual_drain_stays_parked(self):
        # ``draining`` without automatic-exhaustion evidence is a human decision.
        packs = [_pack("pack_alpha", "claude", "draining", 1, lead="torin"),
                 _beta(state="active")]
        proj = _project(packs, primary="pack_beta")
        res = _projects.evaluate_project_failback(proj, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(_blockers(res), [("pack_alpha", "manual_drain_parked")])
        # A ``manual`` window marker is human provenance, not auto evidence.
        packs2 = [_alpha(state="draining", window="manual"), _beta(state="active")]
        proj2 = _project(packs2, primary="pack_beta")
        res2 = _projects.evaluate_project_failback(proj2, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertEqual(_blockers(res2), [("pack_alpha", "manual_drain_parked")])

    def test_auto_drained_pack_needs_recovered_quota(self):
        drained = _alpha(state="quota_exhausted", window="five_hour", resets_at=FUTURE_ISO)
        proj = _project([drained, _beta(state="active")], primary="pack_beta")
        # Automatic evidence, but the reading is not recovery-eligible yet
        # (above the hysteresis floor, reset still in the future).
        hot = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=80.0),
                               "pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertFalse(hot["eligible"])
        self.assertEqual(_blockers(hot), [("pack_alpha", "quota_not_recovered")])
        # Recovered below the floor: eligible for promotion.
        healed = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_alpha": _quota(peak=30.0),
                               "pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertTrue(healed["eligible"])
        self.assertEqual(healed["candidate_pack_id"], "pack_alpha")
        # Recovery-eligible via a passed reset but still above the failback
        # floor: the two-stage gate refuses it at the floor stage.
        past_reset = _alpha(state="quota_exhausted", window="five_hour", resets_at=PAST_ISO)
        proj2 = _project([past_reset, _beta(state="active")], primary="pack_beta")
        above = _projects.evaluate_project_failback(
            proj2, pack_quotas={"pack_alpha": _quota(peak=80.0),
                                "pack_beta": _quota(peak=25.0)}, now=NOW_ISO)
        self.assertFalse(above["eligible"])
        self.assertEqual(_blockers(above), [("pack_alpha", "quota_above_recovery_floor")])

    def test_single_pack_never_fails_back(self):
        proj = _project([_pack("pack_solo", "neon", "active", 1, lead="torin")],
                        primary="pack_solo")
        res = _projects.evaluate_project_failback(
            proj, pack_quotas={"pack_solo": _quota(peak=20.0)}, now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "single_pack_no_standby")

    def test_policy_mode_and_opt_in_guards(self):
        single = _base_project(mode="single")
        res = _projects.evaluate_project_failback(single, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "policy_mode_single")
        sim = _base_project(mode="simultaneous")
        res2 = _projects.evaluate_project_failback(sim, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertEqual(res2["skip_reason"], "policy_mode_simultaneous")
        opt_out = _base_project(auto_failover=False)
        res3 = _projects.evaluate_project_failback(opt_out, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertFalse(res3["eligible"])
        self.assertEqual(res3["skip_reason"], "auto_failover_disabled")
        self.assertFalse(res3["auto_failover"])

    def test_human_only_refused(self):
        proj = _base_project(delegation="human_only")
        res = _projects.evaluate_project_failback(proj, pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "human_only")
        self.assertTrue(res["human_only_blocked"])

    def test_paused_and_archived_projects_refused(self):
        for status, expected in (("paused", "project_paused"), ("archived", "project_archived")):
            proj = _base_project()
            proj["status"] = status
            res = _projects.evaluate_project_failback(proj, pack_quotas=_fresh_quotas(), now=NOW_ISO)
            self.assertFalse(res["eligible"], status)
            self.assertEqual(res["skip_reason"], expected)
            self.assertEqual(res["project_status"], status)

    def test_triggered_primary_defers_to_failover_path(self):
        # A primary in trouble is the failover path's job, never a silent promotion.
        cases = [
            ("state", _base_project(beta_state="quota_exhausted"), _fresh_quotas()),
            ("exhausted", _base_project(),
             {"pack_alpha": _quota(peak=20.0),
              "pack_beta": _quota(peak=100.0, five=100.0, exhausted=True)}),
            ("threshold", _base_project(),
             {"pack_alpha": _quota(peak=20.0), "pack_beta": _quota(peak=95.0)}),
        ]
        for label, proj, quotas in cases:
            res = _projects.evaluate_project_failback(proj, pack_quotas=quotas, now=NOW_ISO)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["skip_reason"], "primary_not_healthy", label)
        # Boundary: 89% is warning-zone but NOT triggered -> failback may proceed.
        ok = _projects.evaluate_project_failback(
            _base_project(), pack_quotas={"pack_alpha": _quota(peak=20.0),
                                          "pack_beta": _quota(peak=89.0)}, now=NOW_ISO)
        self.assertTrue(ok["eligible"])

    def test_manual_switch_lock_semantics(self):
        base = dict(pack_quotas=_fresh_quotas(), now=NOW_ISO, last_failover_at=PAST_ISO)
        locked = _projects.evaluate_project_failback(
            _base_project(), last_failover_trigger="manual", **base)
        self.assertFalse(locked["eligible"])
        self.assertEqual(locked["skip_reason"], "manual_switch_locked")
        self.assertTrue(locked["manual_switch_locked"])
        # An unknown non-engine trigger is equally a human decision.
        other = _projects.evaluate_project_failback(
            _base_project(), last_failover_trigger="usage_limit_hook", **base)
        self.assertEqual(other["skip_reason"], "manual_switch_locked")
        # Engine triggers are the project's own history: no lock.
        for trigger in ("auto_failover", "auto_failback", ""):
            res = _projects.evaluate_project_failback(
                _base_project(), last_failover_trigger=trigger, **base)
            self.assertTrue(res["eligible"], trigger)
            self.assertFalse(res["manual_switch_locked"], trigger)

    def test_cooldown_blocks_and_expires(self):
        # Failback never bypasses the ping-pong cooldown (unlike hard exhaustion).
        recent = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            last_failover_at=_iso(NOW - datetime.timedelta(seconds=60)))
        self.assertFalse(recent["eligible"])
        self.assertTrue(recent["cooldown_active"])
        self.assertEqual(recent["skip_reason"], "cooldown_active")
        expired = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            last_failover_at=_iso(NOW - datetime.timedelta(seconds=400)))
        self.assertTrue(expired["eligible"])
        self.assertFalse(expired["cooldown_active"])
        # cooldown=0 disables the wait entirely.
        zero = _projects.evaluate_project_failback(
            _base_project(cooldown=0), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            last_failover_at=NOW_ISO)
        self.assertTrue(zero["eligible"])
        self.assertEqual(zero["cooldown_seconds"], 0)
        # A longer custom cooldown still holds.
        long_cd = _projects.evaluate_project_failback(
            _base_project(cooldown=600), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            last_failover_at=_iso(NOW - datetime.timedelta(seconds=400)))
        self.assertEqual(long_cd["skip_reason"], "cooldown_active")

    def test_busy_threads_defer(self):
        primary_busy = [{"id": "t-run", "title": "R", "status": "running",
                         "pack_id": "pack_beta"}]
        res = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO, sessions=primary_busy)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["skip_reason"], "threads_busy")
        self.assertTrue(res["threads_busy"])
        self.assertEqual(res["busy_thread_ids"], ["t-run"])
        # Only ACTIVE statuses pin the project: an error thread must not.
        for status in ("error", "idle", "done"):
            idle = _projects.evaluate_project_failback(
                _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO,
                sessions=[{"id": "t-x", "status": status, "pack_id": "pack_beta"}])
            self.assertTrue(idle["eligible"], status)
        # Archived / rotated-away sessions never count.
        for extra in ({"archived": True}, {"rotated_to": "elsewhere"}):
            sess = {"id": "t-y", "status": "running", "pack_id": "pack_beta"}
            sess.update(extra)
            cleared = _projects.evaluate_project_failback(
                _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO, sessions=[sess])
            self.assertTrue(cleared["eligible"], extra)
        # "queued" counts as active.
        queued = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            sessions=[{"id": "t-q", "status": "queued", "pack_id": "pack_beta"}])
        self.assertEqual(queued["skip_reason"], "threads_busy")
        # thread_packs-map and project_id attribution (mirror find_interrupted_pack_threads).
        proj_map = _base_project()
        proj_map["thread_packs"] = {"t-map": "pack_beta"}
        mapped = _projects.evaluate_project_failback(
            proj_map, pack_quotas=_fresh_quotas(), now=NOW_ISO,
            sessions=[{"id": "t-map", "status": "thinking"}])
        self.assertEqual(mapped["skip_reason"], "threads_busy")
        proj_owner = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            sessions=[{"id": "t-proj", "status": "running", "project_id": "proj_fo"}])
        self.assertEqual(proj_owner["skip_reason"], "threads_busy")
        # A session on the standby Pack never pins the primary.
        other = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO,
            sessions=[{"id": "t-s", "status": "running", "pack_id": "pack_alpha"}])
        self.assertTrue(other["eligible"])
        # sessions=None leaves the guard inactive (no live session tracking).
        none_sess = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO, sessions=None)
        self.assertTrue(none_sess["eligible"])
        self.assertFalse(none_sess["threads_busy"])

    def test_diagnostics_fields(self):
        res = _projects.evaluate_project_failback(
            _base_project(), pack_quotas=_fresh_quotas(), now=NOW_ISO)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["policy_mode"], "failover")
        self.assertTrue(res["auto_failover"])
        self.assertEqual(res["project_status"], "active")
        self.assertFalse(res["human_only_blocked"])
        self.assertFalse(res["threads_busy"])
        self.assertEqual(res["busy_thread_ids"], [])
        self.assertEqual(res["primary_pack_id"], "pack_beta")
        self.assertEqual(res["primary_priority"], 2)
        self.assertEqual(res["candidate_pack_id"], "pack_alpha")
        self.assertEqual(res["candidate_pack_name"], "pack_alpha")
        self.assertEqual(res["candidate_pack_slug"], "alpha")
        self.assertEqual(res["candidate_peak_pct"], 20.0)
        self.assertEqual(res["cooldown_seconds"], 300)
        self.assertEqual(set(res["pack_quotas"]), {"pack_alpha", "pack_beta"})


# ---------------------------------------------------------------------------
# B. maybe_auto_failback_project — the engine, on per-test disk.
# ---------------------------------------------------------------------------


class TestFailbackEngine(_DiskMixin, unittest.TestCase):
    def test_quiet_state_failback_preserves_context(self):
        """No exhaustion markers anywhere: the recovered priority-1 Pack still
        fails back, the demoted primary keeps its seat, threads and mirrors."""
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta")
        pid = proj["id"]
        event, eval_res, _updated, _state = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["event"], "pack_failover")
        self.assertEqual(event["trigger"], "auto_failback")
        self.assertEqual(event["from_pack_id"], "pack_beta")
        self.assertEqual(event["to_pack_id"], "pack_alpha")
        self.assertEqual(event["drain_current_state"], "standby")
        self.assertEqual(event["actor"], "quota_failover_engine")
        self.assertEqual(event["threshold_pct"], 90)
        self.assertTrue(event["reason"].startswith("Priority failback:"))
        self.assertEqual(eval_res["event_id"], event["id"])

        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_alpha")
        states = {p["id"]: p["state"] for p in reloaded["packs"]}
        self.assertEqual(states, {"pack_alpha": "active", "pack_beta": "standby"})
        # Exactly one active Pack: no duplicate seats.
        self.assertEqual(sum(1 for p in reloaded["packs"] if p["state"] == "active"), 1)
        # Durable context on the demoted primary survives the handoff.
        demoted = next(p for p in reloaded["packs"] if p["id"] == "pack_beta")
        self.assertEqual(demoted["lead_thread_id"], "harness:lead-b")
        self.assertEqual(demoted["lead_alpha_handle"], "pup-b")
        # Project mirrors follow the new primary.
        self.assertEqual(reloaded["model_stack_id"], "claude")
        self.assertEqual(reloaded["lead_thread_id"], "harness:lead-a")
        thread_packs = reloaded.get("thread_packs") or {}
        self.assertEqual(thread_packs.get("harness:lead-a"), "pack_alpha")
        self.assertEqual(thread_packs.get("harness:lead-b"), "pack_beta")
        lines = self._event_lines(pid)
        self.assertEqual([ln["event"] for ln in lines], ["pack_failover"])
        self.assertEqual(lines[0]["trigger"], "auto_failback")

    def test_full_cycle_exhaustion_recovery_failback(self):
        """Tick 1 fails over on exhaustion; tick 2 recovers the healed Pack and
        the wp-bl9.5 engine promotes it back — all without browser activity."""
        proj = self._create([_alpha(state="active"), _beta(state="standby")],
                            primary="pack_alpha", cooldown=0)
        pid = proj["id"]
        # Tick 1: pack_alpha hard-exhausts -> failover to pack_beta.
        event1, eval1, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_alpha": _quota(peak=100.0, five=100.0, exhausted=True,
                                              fh_reset=FUTURE_ISO),
                         "pack_beta": _quota(peak=20.0)},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertIsNotNone(event1)
        self.assertEqual(event1["to_pack_id"], "pack_beta")
        self.assertEqual(event1["trigger"], "auto_failover")
        self.assertEqual(event1["exhausted_window"], "five_hour")
        alpha = self._pack_state(pid, "pack_alpha")
        self.assertEqual(alpha["state"], "quota_exhausted")
        self.assertEqual(alpha["exhausted_window"], "five_hour")

        # Tick 2: quota heals (subscription upgrade / window reset). The recovery
        # step returns pack_alpha to standby; nothing else triggers.
        healed = {"pack_alpha": _quota(peak=20.0), "pack_beta": _quota(peak=25.0)}
        event2a, eval2, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas=healed,
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertIsNone(event2a)
        self.assertEqual(eval2["recovered_packs"], ["pack_alpha"])
        self.assertEqual(self._pack_state(pid, "pack_alpha")["state"], "standby")

        # The wp-bl9.5 half: recovered alpha (priority 1) outranks beta (priority 2).
        event2, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=healed,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNotNone(event2)
        self.assertEqual(event2["trigger"], "auto_failback")
        self.assertEqual(event2["to_pack_id"], "pack_alpha")
        self.assertEqual(event2["drain_current_state"], "standby")
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_alpha")
        self.assertEqual(
            {p["id"]: p["state"] for p in reloaded["packs"]},
            {"pack_alpha": "active", "pack_beta": "standby"},
        )
        lines = self._event_lines(pid)
        self.assertEqual(
            [ln["event"] for ln in lines],
            ["pack_failover", "pack_quota_recovered", "pack_failover"],
        )
        self.assertEqual(
            [ln.get("trigger") for ln in lines if ln["event"] == "pack_failover"],
            ["auto_failover", "auto_failback"],
        )

    def test_engine_picks_highest_priority_candidate(self):
        packs = [
            _alpha(state="standby"),                                  # prio 1
            _pack("pack_top2", "codex", "standby", 2, lead="pup-2"),  # prio 2
            _beta(state="active", prio=3),                            # primary
        ]
        proj = self._create(packs, primary="pack_beta")
        pid = proj["id"]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas={"pack_alpha": _quota(peak=40.0), "pack_top2": _quota(peak=20.0),
                         "pack_beta": _quota(peak=30.0)},
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["to_pack_id"], "pack_alpha")
        self.assertEqual(eval_res["candidate_priority"], 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_alpha")

    def test_stale_quota_refused_without_mutation(self):
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta")
        pid = proj["id"]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas={"pack_alpha": _quota(quota_live=False, peak=20.0),
                         "pack_beta": _quota(peak=25.0)},
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertEqual(eval_res["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertEqual(_blockers(eval_res), [("pack_alpha", "quota_stale")])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_leadless_refused_and_engine_trigger_guard(self):
        packs = [_pack("pack_alpha", "claude", "standby", 1), _beta(state="active")]
        proj = self._create(packs, primary="pack_beta")
        pid = proj["id"]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertEqual(eval_res["skip_reason"], "standby_pack_has_no_lead")
        self.assertEqual(_blockers(eval_res), [("pack_alpha", "leadless")])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])
        # Defense in depth: the engine trigger itself refuses a leadless target.
        with self.assertRaises(ValueError):
            _projects.failover_project_pack(
                pid, "pack_alpha", trigger="auto_failback",
                path=self.projects_path, projects_dir=self.projects_dir,
            )
        # An explicit human failover stays allowed.
        event_m, _p2, _s2 = _projects.failover_project_pack(
            pid, "pack_alpha", trigger="manual",
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(event_m["to_pack_id"], "pack_alpha")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_alpha")

    def test_manual_drain_parked_refused(self):
        packs = [_pack("pack_alpha", "claude", "draining", 1, lead="torin"),
                 _beta(state="active")]
        proj = self._create(packs, primary="pack_beta")
        pid = proj["id"]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertEqual(_blockers(eval_res), [("pack_alpha", "manual_drain_parked")])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_cooldown_blocks_failback(self):
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta")  # default cooldown: 300s
        pid = proj["id"]
        _projects.append_pack_event(
            pid,
            {"event": "pack_failover", "trigger": "auto_failover", "timestamp": NOW_ISO,
             "from_pack_id": "pack_beta", "to_pack_id": "pack_alpha"},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertTrue(eval_res["cooldown_active"])
        self.assertEqual(eval_res["skip_reason"], "cooldown_active")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        # Only the synthetic event exists: the refusal wrote nothing.
        self.assertEqual(len(self._event_lines(pid)), 1)

    def test_cooldown_expiry_allows_failback(self):
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta")
        pid = proj["id"]
        _projects.append_pack_event(
            pid,
            {"event": "pack_failover", "trigger": "auto_failover", "timestamp": PAST_ISO,
             "from_pack_id": "pack_beta", "to_pack_id": "pack_alpha"},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,  # 2h after the recorded switch: cooldown expired
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNotNone(event)
        self.assertFalse(eval_res["cooldown_active"])
        self.assertEqual(event["to_pack_id"], "pack_alpha")
        lines = self._event_lines(pid)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["trigger"], "auto_failback")

    def test_manual_switch_lock_engine_and_clearing(self):
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta", cooldown=0)
        pid = proj["id"]
        # A human switched the project over 2h ago: failback must not override it.
        _projects.append_pack_event(
            pid,
            {"event": "pack_failover", "trigger": "manual", "timestamp": PAST_ISO,
             "from_pack_id": "pack_alpha", "to_pack_id": "pack_beta"},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertTrue(eval_res["manual_switch_locked"])
        self.assertEqual(eval_res["skip_reason"], "manual_switch_locked")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        # Any later engine event clears the lock: priority order resumes.
        _projects.append_pack_event(
            pid,
            {"event": "pack_failover", "trigger": "auto_failover", "timestamp": NOW_ISO,
             "from_pack_id": "pack_beta", "to_pack_id": "pack_alpha"},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        event2, eval2, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNotNone(event2)
        self.assertFalse(eval2["manual_switch_locked"])
        self.assertEqual(event2["to_pack_id"], "pack_alpha")
        triggers = [ln.get("trigger") for ln in self._event_lines(pid)
                    if ln["event"] == "pack_failover"]
        self.assertEqual(triggers, ["manual", "auto_failover", "auto_failback"])

    def test_busy_threads_defer_then_proceed(self):
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta")
        pid = proj["id"]
        busy = [{"id": "t-run", "title": "In-flight turn", "status": "running",
                 "pack_id": "pack_beta"}]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=busy,
        )
        self.assertIsNone(event)
        self.assertEqual(eval_res["skip_reason"], "threads_busy")
        self.assertEqual(eval_res["busy_thread_ids"], ["t-run"])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])
        # Next sweep, primary idle: the handoff proceeds cleanly.
        event2, _e2, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=None,  # guard inactive without session tracking
        )
        self.assertIsNotNone(event2)
        self.assertEqual(event2["to_pack_id"], "pack_alpha")

    def test_restart_durability_and_idempotence(self):
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta", cooldown=0)
        pid = proj["id"]
        event, _eval, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNotNone(event)
        # "Restart": reload the durable state and run the engine again.
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_alpha")
        self.assertEqual(
            {p["id"]: p["state"] for p in reloaded["packs"]},
            {"pack_alpha": "active", "pack_beta": "standby"},
        )
        demoted = next(p for p in reloaded["packs"] if p["id"] == "pack_beta")
        self.assertEqual(demoted["lead_thread_id"], "harness:lead-b")
        event3, eval3, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event3)
        self.assertEqual(eval3["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertEqual(len(self._event_lines(pid)), 1)

    def test_idle_correctly_ordered_project_stays_quiet(self):
        # Primary is already the highest priority: a healthy standby must not churn.
        proj = self._create([_alpha(state="active"), _beta(state="standby")],
                            primary="pack_alpha")
        pid = proj["id"]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas={"pack_alpha": _quota(peak=30.0), "pack_beta": _quota(peak=25.0)},
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertEqual(eval_res["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_alpha")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_spend_guard_exhausted_platform_refused(self):
        # The candidate's platform is globally exhausted: its fresh-looking
        # reading is not promotable while the spend guard says the platform is down.
        proj = self._create([_alpha(state="standby"), _beta(state="active")],
                            primary="pack_beta")
        pid = proj["id"]
        sg = {"exhausted_platforms": ["claude"]}
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            spend_guard=sg,
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertEqual(eval_res["skip_reason"], "no_eligible_higher_priority_pack")
        self.assertEqual(_blockers(eval_res), [("pack_alpha", "quota_exhausted")])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])


class TestFailbackPolicyGates(_SrvDiskMixin, unittest.TestCase):
    def test_human_only_engine_refuses(self):
        proj = self._create_proj([_alpha(state="standby"), _beta(state="active")],
                                 primary="pack_beta", delegation="human_only")
        pid = proj["id"]
        event, eval_res, _p, _s = _projects.maybe_auto_failback_project(
            pid,
            pack_quotas=_fresh_quotas(),
            now=NOW_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
            sessions=[],
        )
        self.assertIsNone(event)
        self.assertTrue(eval_res["human_only_blocked"])
        self.assertEqual(eval_res["skip_reason"], "human_only")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])


# ---------------------------------------------------------------------------
# C. Sweep & enrich orchestration (pack_failover.apply_project_auto_eval).
# ---------------------------------------------------------------------------


class TestFailbackSweep(_SrvDiskMixin, unittest.TestCase):
    def _srv(self, sg, quotas):
        return _FakeSrv(spend_guard=sg, quota_ctx=(quotas, sg, {}), sessions=[])

    def test_sweep_failbacks_in_quiet_state(self):
        """No exhausted platform, no exhausted markers, no browser: the sweep
        still evaluates and fails back."""
        proj = self._create_proj([_alpha(state="standby"), _beta(state="active")],
                                 primary="pack_beta")
        pid = proj["id"]
        sg = {"exhausted_platforms": []}
        srv = self._srv(sg, _fresh_quotas())
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["projects"], 1)
        self.assertEqual(report["failovers"], [])
        self.assertEqual(report["recovered"], [])
        self.assertEqual(len(report["failbacks"]), 1)
        self.assertEqual(report["failbacks"][0]["project_id"], pid)
        self.assertTrue(report["failbacks"][0]["event_id"])
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_alpha")
        self.assertEqual(
            {p["id"]: p["state"] for p in reloaded["packs"]},
            {"pack_alpha": "active", "pack_beta": "standby"},
        )
        self.assertEqual(len(srv.wake_calls), 1)
        bodies = [m.get("body") or "" for m in self._pulse_messages(pid)]
        self.assertTrue(any("pack_beta -> alpha" in b for b in bodies))
        lines = self._event_lines(pid)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["trigger"], "auto_failback")
        self.assertEqual(lines[0]["drain_current_state"], "standby")

    def test_sweep_full_tick_fails_over_on_own_threshold(self):
        """The ungated tick: the primary trips its own quota threshold and the
        sweep fails over even though no platform is exhausted."""
        proj = self._create_proj([_alpha(state="active"), _beta(state="standby")],
                                 primary="pack_alpha")
        pid = proj["id"]
        sg = {"exhausted_platforms": []}
        srv = self._srv(sg, {"pack_alpha": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)})
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(len(report["failovers"]), 1)
        self.assertEqual(report["failovers"][0]["project_id"], pid)
        # A failover fired: the failback half must not also run this tick.
        self.assertEqual(report["failbacks"], [])
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_beta")
        alpha = self._pack_state(pid, "pack_alpha")
        self.assertEqual(alpha["state"], "draining")
        self.assertTrue(alpha.get("quota_exhausted_at"))  # wp-4y0.47 drain provenance
        self.assertEqual(len(srv.wake_calls), 1)

    def test_sweep_defers_failback_while_primary_busy(self):
        proj = self._create_proj([_alpha(state="standby"), _beta(state="active")],
                                 primary="pack_beta")
        pid = proj["id"]
        sg = {"exhausted_platforms": []}
        srv = self._srv(sg, _fresh_quotas())
        busy = [{"id": "t1", "title": "T", "status": "running", "pack_id": "pack_beta"}]
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=busy,
        )
        self.assertEqual(report["failbacks"], [])
        self.assertEqual(report["failovers"], [])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        self.assertEqual(srv.wake_calls, [])
        # The next poll, primary idle: the handoff proceeds.
        report2 = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(len(report2["failbacks"]), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_alpha")


class TestFailbackEnrich(_SrvDiskMixin, unittest.TestCase):
    def _run_enrich(self, st_proj, quotas, sg=None, sessions=None):
        sg = sg if sg is not None else {"exhausted_platforms": []}
        wake = mock.Mock(return_value=(True, "notified_live"))
        watcher = mock.Mock()
        watcher.get_project_status.return_value = None
        with mock.patch.object(_server, "_build_pack_quota_context", lambda **kw: (quotas, sg, {})), \
                mock.patch.object(_server, "_wake_failover_lead_alpha", wake), \
                mock.patch.object(_server, "_get_ready_queue_watcher", lambda: watcher):
            enriched = _server._enrich_projects_with_quotas_uncached(
                st_proj,
                sessions=sessions if sessions is not None else [],
                auto_eval=True,
                spend_guard=sg,
            )
        return enriched, wake

    def _load(self):
        return _projects.load_projects_state(
            path=self.projects_path, projects_dir=self.projects_dir
        )

    def test_enrich_priority_failback_in_quiet_state(self):
        self.assertFalse(_server.DEMO_MODE)
        proj = self._create_proj([_alpha(state="standby"), _beta(state="active")],
                                 primary="pack_beta")
        pid = proj["id"]
        enriched, wake = self._run_enrich(self._load(), _fresh_quotas())
        self.assertEqual(len(enriched), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_alpha")
        wake.assert_called_once()
        lines = self._event_lines(pid)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["trigger"], "auto_failback")

    def test_enrich_defers_failback_while_primary_busy(self):
        proj = self._create_proj([_alpha(state="standby"), _beta(state="active")],
                                 primary="pack_beta")
        pid = proj["id"]
        quotas = _fresh_quotas()
        busy = [{"id": "t1", "title": "T", "status": "running", "pack_id": "pack_beta"}]
        enriched, wake = self._run_enrich(self._load(), quotas, sessions=busy)
        self.assertEqual(len(enriched), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        wake.assert_not_called()
        # The next projects-list poll, primary idle: failback proceeds.
        enriched2, wake2 = self._run_enrich(self._load(), quotas, sessions=[])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_alpha")
        wake2.assert_called_once()

    def test_enrich_full_cycle_failover_then_failback(self):
        self.assertFalse(_server.DEMO_MODE)
        proj = self._create_proj([_alpha(state="active"), _beta(state="standby")],
                                 primary="pack_alpha", cooldown=0)
        pid = proj["id"]
        # Poll 1: alpha hard-exhausts -> the enrich auto-eval fails over to beta.
        quotas1 = {
            "pack_alpha": _quota(peak=100.0, five=100.0, exhausted=True, fh_reset=FUTURE_ISO),
            "pack_beta": _quota(peak=20.0),
        }
        enriched, wake = self._run_enrich(self._load(), quotas1)
        self.assertEqual(len(enriched), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_beta")
        wake.assert_called_once()
        # Poll 2: alpha's quota heals -> recovered to standby, then failed back.
        quotas2 = _fresh_quotas()
        enriched2, wake2 = self._run_enrich(self._load(), quotas2)
        self.assertEqual(len(enriched2), 1)
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_alpha")
        self.assertEqual(
            {p["id"]: p["state"] for p in reloaded["packs"]},
            {"pack_alpha": "active", "pack_beta": "standby"},
        )
        wake2.assert_called_once()
        lines = self._event_lines(pid)
        self.assertEqual(
            [ln["event"] for ln in lines],
            ["pack_failover", "pack_quota_recovered", "pack_failover"],
        )
        self.assertEqual(
            [ln.get("trigger") for ln in lines if ln["event"] == "pack_failover"],
            ["auto_failover", "auto_failback"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)