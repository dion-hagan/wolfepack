"""wp-bl9.4: Multi-Pack auto-failover core — hermetic tests.

Covers:

  A. ``_resolve_pack_quota``: window reset propagation, live-vs-stale
     exhaustion separation, hysteresis + reset-time recovery,
     ``exhausted_window`` / ``exhausted_resets_at`` precedence and ``now``
     determinism (ISO string, epoch, datetime).
  B. ``recover_exhausted_packs``: the on-disk recovery sweep (state moves,
     ``pack_quota_recovered`` audit events, primary immunity, no-op writes).
  C. ``evaluate_project_failover``: single-pack / single-mode diagnostics,
     emergency standby, ping-pong cooldown, and the new UI fields.
  D. ``failover_project_pack``: drain-window persistence, promoted-marker
     clearing and event extras.
  E. ``maybe_auto_failover_project``: recovery-then-failover in one tick,
     event-log-driven cooldown, and single-pack immutability.

Every disk fixture lives in a per-test ``tempfile.TemporaryDirectory``; live
``~/.wolfepack`` / ``~/.claude`` state is never read or mutated (the
``tests._isolation`` sandbox is installed before the backend import).
"""

from __future__ import annotations

import datetime
import json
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

# ---------------------------------------------------------------------------
# Fixed clock: reset-time recovery must be deterministic, never wall-clock.
# ---------------------------------------------------------------------------

NOW = datetime.datetime(2026, 12, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)
NOW_ISO = NOW.isoformat().replace("+00:00", "Z")
PAST_ISO = (NOW - datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
FUTURE_ISO = (NOW + datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
PAST_EPOCH = (NOW - datetime.timedelta(hours=2)).timestamp()


def _iso(dt: datetime.datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _seconds_before_now(seconds: float) -> str:
    return _iso(NOW - datetime.timedelta(seconds=seconds))


def _quota(*, peak=None, five=None, seven=None, quota_live=True, exhausted=False,
           has_cap=True, fh_reset=None, sv_reset=None) -> dict:
    """A ``pack_quotas`` entry carrying live quota data (recovery-evaluable)."""
    entry: dict = {"quota_live": quota_live, "has_quota_cap": has_cap, "exhausted": exhausted}
    if peak is not None:
        entry["peak_pct"] = peak
    if five is not None:
        entry["five_hour_pct"] = five
    if seven is not None:
        entry["seven_day_pct"] = seven
    if fh_reset is not None:
        entry["five_hour_resets_at"] = fh_reset
    if sv_reset is not None:
        entry["seven_day_resets_at"] = sv_reset
    return entry


def _pack(pack_id: str, stack: str, state: str, priority: int, *, lead: str = "",
          thread=None, window=None, resets_at=None) -> dict:
    pack = {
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
    if window is not None:
        pack["exhausted_window"] = window
    if resets_at is not None:
        pack["exhausted_resets_at"] = resets_at
    return pack


def _project(packs: list[dict], *, mode: str = "failover", auto_failover: bool = True,
             threshold: int = 90, primary: str = "pack_neon", cooldown=None,
             delegation: str = "beta_delegated") -> dict:
    policy = {
        "mode": mode,
        "auto_failover": auto_failover,
        "failover_quota_pct": threshold,
        "routing": "priority_or_label",
    }
    if cooldown is not None:
        policy["failover_cooldown_seconds"] = cooldown
    return {
        "id": "proj_fo",
        "slug": "fo-proj",
        "name": "Failover Project",
        "status": "active",
        "pack_policy": policy,
        "permission_delegation": {"mode": delegation},
        "primary_pack_id": primary,
        "packs": packs,
    }


class _DiskMixin:
    """Per-test tempdir project state (hermetic; never touches live home)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-bl94-fo-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create(self, packs: list[dict], *, primary: str = "pack_neon",
                mode: str = "failover", auto_failover: bool = True,
                threshold: int = 90, cooldown=None) -> dict:
        policy = {
            "mode": mode,
            "auto_failover": auto_failover,
            "failover_quota_pct": threshold,
            "routing": "priority_or_label",
        }
        if cooldown is not None:
            policy["failover_cooldown_seconds"] = cooldown
        proj, _state = _projects.create_project(
            {
                "name": "Failover App",
                "slug": "failover-app",
                "model_stack_id": "neon",
                "lead_alpha_handle": "",
                "lead_thread_id": "",
                "primary_pack_id": primary,
                "pack_policy": policy,
                "packs": packs,
            },
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        return proj

    def _reload(self, pid: str) -> dict:
        return _projects.get_project(pid, path=self.projects_path, projects_dir=self.projects_dir)

    def _pack_state(self, pid: str, pack_id: str) -> dict:
        proj = self._reload(pid)
        return next(p for p in proj["packs"] if p["id"] == pack_id)

    def _event_lines(self, pid: str) -> list[dict]:
        log_path = self.projects_dir / pid / "pack-events.jsonl"
        if not log_path.is_file():
            return []
        return [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


# ---------------------------------------------------------------------------
# A. _resolve_pack_quota — windows, live-vs-stale exhaustion, recovery, now.
# ---------------------------------------------------------------------------


class TestResolvePackQuotaWindows(unittest.TestCase):
    def _pack(self, **kw):
        return _pack("pack_a", "claude", kw.pop("state", "active"), 1, **kw)

    def test_reset_timestamps_propagate_from_pack_quotas(self):
        pack = self._pack()
        res = _projects._resolve_pack_quota(
            pack,
            pack_quotas={"pack_a": _quota(peak=100.0, five=100.0, seven=80.0,
                                          fh_reset="2026-12-22T17:00:00Z",
                                          sv_reset="2026-12-29T12:00:00Z")},
            threshold_pct=90,
            now=NOW_ISO,
        )
        self.assertTrue(res["exhausted"])
        self.assertTrue(res["live_exhausted"])
        self.assertEqual(res["five_hour_resets_at"], "2026-12-22T17:00:00Z")
        self.assertEqual(res["seven_day_resets_at"], "2026-12-29T12:00:00Z")
        self.assertEqual(res["exhausted_window"], "five_hour")
        self.assertEqual(res["exhausted_resets_at"], "2026-12-22T17:00:00Z")

    def test_seven_day_window_wins_at_100(self):
        res = _projects._resolve_pack_quota(
            self._pack(),
            pack_quotas={"pack_a": _quota(peak=100.0, five=95.0, seven=100.0,
                                          fh_reset="2026-12-22T17:00:00Z",
                                          sv_reset="2026-12-29T12:00:00Z")},
            now=NOW_ISO,
        )
        self.assertEqual(res["exhausted_window"], "seven_day")
        self.assertEqual(res["exhausted_resets_at"], "2026-12-29T12:00:00Z")

    def test_spend_guard_fallback_carries_window_resets(self):
        sg = {
            "active_platform": "claude",
            "daily_pct": 100.0,
            "weekly_pct": 99.0,
            "limit_reached": True,
            "five_hour_resets_at": "2026-12-22T17:00:00Z",
            "seven_day_resets_at": "2026-12-29T12:00:00Z",
        }
        res = _projects._resolve_pack_quota(self._pack(), spend_guard=sg, now=NOW_ISO)
        self.assertEqual(res["five_hour_resets_at"], "2026-12-22T17:00:00Z")
        self.assertEqual(res["seven_day_resets_at"], "2026-12-29T12:00:00Z")
        self.assertTrue(res["exhausted"])
        self.assertEqual(res["exhausted_window"], "five_hour")
        self.assertEqual(res["exhausted_resets_at"], "2026-12-22T17:00:00Z")

    def test_stale_marker_does_not_poison_recovered_quota(self):
        pack = self._pack(state="quota_exhausted")
        res = _projects._resolve_pack_quota(
            pack, pack_quotas={"pack_a": _quota(peak=40.0)}, threshold_pct=90, now=NOW_ISO
        )
        self.assertFalse(res["live_exhausted"])
        self.assertFalse(res["exhausted"])
        self.assertTrue(res["recovery_eligible"])
        self.assertTrue(res["healthy"])
        self.assertIsNone(res["exhausted_window"])

    def test_hysteresis_band_and_reset_time_recovery(self):
        # threshold 90 -> recovery floor 75 (hysteresis), reset-time clause at < 90.
        cases = [
            # (peak, stored reset, now, expected recovery_eligible)
            (74.9, None, NOW_ISO, True),
            (76.0, None, NOW_ISO, False),
            (88.0, PAST_ISO, NOW_ISO, True),
            (88.0, FUTURE_ISO, NOW_ISO, False),
            (88.0, "not-a-date", NOW_ISO, False),  # corrupt marker fails safe
            (100.0, PAST_ISO, NOW_ISO, False),     # still live-exhausted
        ]
        for peak, stored_reset, now, expected in cases:
            pack = self._pack(state="quota_exhausted")
            if stored_reset is not None:
                pack["exhausted_resets_at"] = stored_reset
            res = _projects._resolve_pack_quota(
                pack, pack_quotas={"pack_a": _quota(peak=peak)}, threshold_pct=90, now=now
            )
            self.assertEqual(
                res["recovery_eligible"], expected,
                f"peak={peak} stored_reset={stored_reset!r} now={now}",
            )

    def test_uncapped_pack_is_always_recovery_eligible(self):
        pack = _pack("pack_local", "local-basalt", "quota_exhausted", 1)
        res = _projects._resolve_pack_quota(
            pack, pack_quotas={"pack_local": _quota(has_cap=False)}, now=NOW_ISO
        )
        self.assertFalse(res["has_quota_cap"])
        self.assertTrue(res["recovery_eligible"])
        self.assertFalse(res["exhausted"])

    def test_now_accepts_iso_epoch_and_datetime(self):
        pack = self._pack(state="quota_exhausted")
        pack["exhausted_resets_at"] = PAST_ISO
        # Peak sits in the dead band (76..89): only a passed reset recovers it.
        quotas = {"pack_a": _quota(peak=88.0)}
        for now in (PAST_ISO, PAST_EPOCH, NOW - datetime.timedelta(hours=2)):
            res = _projects._resolve_pack_quota(pack, pack_quotas=quotas, now=now)
            self.assertTrue(res["recovery_eligible"], f"now={now!r}")
        res = _projects._resolve_pack_quota(
            pack, pack_quotas=quotas, now=NOW - datetime.timedelta(hours=3)
        )
        self.assertFalse(res["recovery_eligible"])

    def test_stored_window_preserved_else_manual(self):
        # No live quota data at all -> stale marker keeps exhausted, window from record.
        stored = self._pack(state="quota_exhausted", window="seven_day")
        res = _projects._resolve_pack_quota(stored, now=NOW_ISO)
        self.assertTrue(res["exhausted"])
        self.assertFalse(res["recovery_eligible"])  # quota_live is False
        self.assertEqual(res["exhausted_window"], "seven_day")

        bogus = self._pack(state="quota_exhausted", window="bogus", resets_at=PAST_ISO)
        res = _projects._resolve_pack_quota(bogus, now=NOW_ISO)
        self.assertEqual(res["exhausted_window"], "manual")
        # Non-window-specific fallback surfaces the stored reset time.
        self.assertEqual(res["exhausted_resets_at"], PAST_ISO)

        bare = self._pack(state="quota_exhausted")
        res = _projects._resolve_pack_quota(bare, now=NOW_ISO)
        self.assertEqual(res["exhausted_window"], "manual")
        self.assertIsNone(res["exhausted_resets_at"])

    def test_legacy_quota_keys_preserved(self):
        res = _projects._resolve_pack_quota(
            self._pack(), pack_quotas={"pack_a": _quota(peak=42.0, five=40.0, seven=10.0)}, now=NOW_ISO
        )
        for key in (
            "platform", "quota_live", "source_label", "five_hour_pct", "seven_day_pct",
            "peak_pct", "has_quota_cap", "exhausted", "threshold_hit", "warning",
            "healthy", "status", "five_hour_resets_at", "seven_day_resets_at",
            "live_exhausted", "recovery_eligible", "exhausted_window", "exhausted_resets_at",
        ):
            self.assertIn(key, res)


# ---------------------------------------------------------------------------
# B. recover_exhausted_packs — the on-disk recovery sweep.
# ---------------------------------------------------------------------------


class TestRecoverExhaustedPacks(_DiskMixin, unittest.TestCase):
    def test_recovery_moves_pack_to_standby_and_writes_event(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b",
                  window="five_hour", resets_at=PAST_ISO),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=40.0), "pack_beta": _quota(peak=30.0)}

        events, res_proj, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertTrue(event["id"].startswith("evt_"))
        self.assertEqual(event["event"], "pack_quota_recovered")
        self.assertEqual(event["project_id"], pid)
        self.assertEqual(event["pack_id"], "pack_beta")
        self.assertEqual(event["pack_slug"], "beta")
        self.assertEqual(event["previous_state"], "quota_exhausted")
        self.assertEqual(event["new_state"], "standby")
        self.assertEqual(event["previous_exhausted_window"], "five_hour")
        self.assertEqual(event["peak_pct"], 30.0)
        self.assertEqual(event["threshold_pct"], 90)
        self.assertEqual(event["recovery_threshold_pct"], 75)

        beta = self._pack_state(pid, "pack_beta")
        self.assertEqual(beta["state"], "standby")
        self.assertIsNone(beta["exhausted_window"])
        self.assertIsNone(beta["exhausted_resets_at"])
        # The returned project reflects the recovery.
        returned_beta = next(p for p in res_proj["packs"] if p["id"] == "pack_beta")
        self.assertEqual(returned_beta["state"], "standby")
        # Persisted: one audit line on disk.
        lines = self._event_lines(pid)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["event"], "pack_quota_recovered")

    def test_primary_pack_is_never_recovered(self):
        packs = [
            _pack("pack_neon", "neon", "quota_exhausted", 1, lead="torin",
                  window="five_hour", resets_at=PAST_ISO),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {"pack_neon": _quota(peak=20.0), "pack_beta": _quota(peak=30.0)}

        events, _res_proj, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_neon")["state"], "quota_exhausted")
        self.assertEqual(self._event_lines(pid), [])
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_ineligible_pack_stays_parked_and_writes_nothing(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b",
                  window="seven_day", resets_at=FUTURE_ISO),
            _pack("pack_gamma", "codex", "draining", 3, lead="pup-c"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        # pack_beta: 95% peak is above the 75% recovery floor and its reset has
        # not passed. pack_gamma: no quota data at all (quota_live False).
        quotas = {"pack_neon": _quota(peak=40.0), "pack_beta": _quota(peak=95.0)}

        events, _res_proj, _state = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events, [])
        self.assertEqual(self._pack_state(pid, "pack_beta")["state"], "quota_exhausted")
        self.assertEqual(self._pack_state(pid, "pack_gamma")["state"], "draining")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_now_controls_reset_time_recovery(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b", resets_at=FUTURE_ISO),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        # Peak 88 sits in the dead band: recovery hinges on the reset time vs ``now``.
        quotas = {"pack_neon": _quota(peak=40.0), "pack_beta": _quota(peak=88.0)}

        events_before, _p, _s = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=PAST_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(events_before, [])
        self.assertEqual(self._pack_state(pid, "pack_beta")["state"], "quota_exhausted")

        events_after, _p, _s = _projects.recover_exhausted_packs(
            pid, pack_quotas=quotas, now=FUTURE_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertEqual(len(events_after), 1)
        self.assertEqual(self._pack_state(pid, "pack_beta")["state"], "standby")


# ---------------------------------------------------------------------------
# C. evaluate_project_failover — diagnostics, emergency standby, cooldown.
# ---------------------------------------------------------------------------


class TestEvaluateFailoverDiagnostics(unittest.TestCase):
    def test_single_pack_gets_config_warning_and_banner(self):
        packs = [_pack("pack_neon", "neon", "active", 1, lead="torin")]
        res = _projects.evaluate_project_failover(
            _project(packs), pack_quotas={"pack_neon": _quota(peak=95.0)}, now=NOW_ISO
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["trigger_code"], "quota_threshold")
        self.assertIsNone(res["next_pack_id"])
        self.assertTrue(res["show_banner"])
        self.assertFalse(res["should_auto_failover"])
        self.assertEqual(res["auto_failover_skip_reason"], "single_pack_no_standby")
        self.assertEqual(
            res["config_warning"],
            "Auto-failover is enabled, but this project only has 1 pack. "
            "Add a standby pack to enable automatic failover.",
        )

    def test_single_pack_hard_exhaustion_still_shows_banner(self):
        packs = [_pack("pack_neon", "neon", "active", 1, lead="torin")]
        res = _projects.evaluate_project_failover(
            _project(packs), pack_quotas={"pack_neon": _quota(peak=100.0, five=100.0)}, now=NOW_ISO
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["trigger_code"], "quota_exhausted")
        self.assertTrue(res["show_banner"])
        self.assertEqual(res["exhausted_window"], "five_hour")
        self.assertEqual(res["auto_failover_skip_reason"], "single_pack_no_standby")

    def test_healthy_single_pack_has_warning_but_no_banner(self):
        packs = [_pack("pack_neon", "neon", "active", 1, lead="torin")]
        res = _projects.evaluate_project_failover(
            _project(packs), pack_quotas={"pack_neon": _quota(peak=20.0)}, now=NOW_ISO
        )
        self.assertFalse(res["triggered"])
        self.assertFalse(res["show_banner"])
        self.assertEqual(res["auto_failover_skip_reason"], "single_pack_no_standby")
        self.assertIn("only has 1 pack", res["config_warning"])

    def test_policy_mode_single_warning(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs, mode="single"),
            pack_quotas={"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)},
            now=NOW_ISO,
        )
        self.assertTrue(res["triggered"])
        self.assertIsNone(res["next_pack_id"])
        self.assertTrue(res["show_banner"])
        self.assertEqual(res["auto_failover_skip_reason"], "policy_mode_single")
        self.assertEqual(
            res["config_warning"],
            "Auto-failover is enabled, but pack policy mode is 'single'. "
            "Switch policy mode to 'failover' to enable automatic failover.",
        )

    def test_policy_mode_simultaneous_skip_reason(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs, mode="simultaneous"),
            pack_quotas={"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)},
            now=NOW_ISO,
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["auto_failover_skip_reason"], "policy_mode_simultaneous")
        self.assertEqual(res["config_warning"], "")
        # Simultaneous mode never auto-fails over (mode gate), even though the
        # candidate search still runs and the banner keeps the option visible.
        self.assertFalse(res["should_auto_failover"])
        self.assertEqual(res["next_pack_id"], "pack_beta")
        self.assertTrue(res["show_banner"])

    def test_human_only_skip_reason(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs, delegation="human_only"),
            pack_quotas={"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)},
            now=NOW_ISO,
        )
        self.assertTrue(res["triggered"])
        self.assertTrue(res["human_only_blocked"])
        self.assertFalse(res["should_auto_failover"])
        self.assertEqual(res["next_pack_id"], "pack_beta")
        self.assertTrue(res["show_banner"])
        self.assertEqual(res["auto_failover_skip_reason"], "human_only")

    def test_seatless_only_standby_populates_reason_without_banner(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_seatless", "claude", "standby", 2),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs),
            pack_quotas={"pack_neon": _quota(peak=93.0), "pack_seatless": _quota(peak=25.0)},
            require_pack_lead=True,
            now=NOW_ISO,
        )
        self.assertTrue(res["triggered"])
        self.assertIsNone(res["next_pack_id"])
        self.assertTrue(res["standby_pack_has_no_lead"])
        self.assertFalse(res["show_banner"])
        self.assertEqual(res["auto_failover_skip_reason"], "standby_pack_has_no_lead")
        # reason is populated even without a candidate (wp-bl9.4).
        self.assertEqual(
            res["reason"], "Primary pack pack_neon hit 93.0% quota (threshold 90%)"
        )

    def test_cooldown_blocks_soft_failover(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        quotas = {"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)}
        res = _projects.evaluate_project_failover(
            _project(packs), pack_quotas=quotas,
            now=NOW_ISO, last_failover_at=_seconds_before_now(60),
        )
        self.assertTrue(res["triggered"])
        self.assertTrue(res["cooldown_active"])
        self.assertFalse(res["should_auto_failover"])
        self.assertEqual(res["auto_failover_skip_reason"], "cooldown_active")
        # The banner still offers the candidate to a human.
        self.assertEqual(res["next_pack_id"], "pack_beta")
        self.assertTrue(res["show_banner"])
        # No recent failover -> the same evaluation fires.
        res2 = _projects.evaluate_project_failover(_project(packs), pack_quotas=quotas, now=NOW_ISO)
        self.assertFalse(res2["cooldown_active"])
        self.assertTrue(res2["should_auto_failover"])
        self.assertEqual(res2["auto_failover_skip_reason"], "")

    def test_cooldown_seconds_configurable(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        quotas = {"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)}
        res = _projects.evaluate_project_failover(
            _project(packs, cooldown=60), pack_quotas=quotas,
            now=NOW_ISO, last_failover_at=_seconds_before_now(90),
        )
        self.assertFalse(res["cooldown_active"])
        self.assertTrue(res["should_auto_failover"])
        res = _projects.evaluate_project_failover(
            _project(packs, cooldown=60), pack_quotas=quotas,
            now=NOW_ISO, last_failover_at=_seconds_before_now(30),
        )
        self.assertTrue(res["cooldown_active"])
        self.assertFalse(res["should_auto_failover"])

    def test_unparseable_last_failover_fails_open(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs),
            pack_quotas={"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)},
            now=NOW_ISO, last_failover_at="not-a-timestamp",
        )
        self.assertFalse(res["cooldown_active"])
        self.assertTrue(res["should_auto_failover"])

    def test_hard_exhaustion_bypasses_cooldown(self):
        packs = [
            _pack("pack_neon", "neon", "quota_exhausted", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs),
            pack_quotas={"pack_neon": _quota(peak=100.0), "pack_beta": _quota(peak=20.0)},
            now=NOW_ISO, last_failover_at=_seconds_before_now(10),
        )
        self.assertFalse(res["cooldown_active"])
        self.assertEqual(res["next_pack_id"], "pack_beta")
        self.assertTrue(res["should_auto_failover"])
        self.assertEqual(res["auto_failover_skip_reason"], "")

    def test_emergency_standby_when_no_pack_below_threshold(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_hi", "claude", "standby", 2, lead="pup-b"),    # 99%: over threshold, >= 98
            _pack("pack_em", "codex", "standby", 3, lead="pup-c"),     # 95%: < 98 headroom
        ]
        quotas = {
            "pack_neon": _quota(peak=100.0, five=100.0),
            "pack_hi": _quota(peak=99.0),
            "pack_em": _quota(peak=95.0),
        }
        res = _projects.evaluate_project_failover(_project(packs), pack_quotas=quotas, now=NOW_ISO)
        self.assertTrue(res["triggered"])
        self.assertTrue(res["emergency_standby"])
        self.assertEqual(res["next_pack_id"], "pack_em")
        self.assertTrue(res["should_auto_failover"])
        self.assertIn("emergency standby", res["reason"])
        self.assertEqual(res["drain_recommended_state"], "quota_exhausted")

    def test_emergency_respects_require_pack_lead(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_hi", "claude", "standby", 2, lead="pup-b"),     # 99%: >= 98
            _pack("pack_seatless", "codex", "standby", 3),              # 95% but seatless
            _pack("pack_ok", "claude", "standby", 4, lead="pup-d"),     # 90%: < 98, leaded
        ]
        quotas = {
            "pack_neon": _quota(peak=100.0, five=100.0),
            "pack_hi": _quota(peak=99.0),
            "pack_seatless": _quota(peak=95.0),
            "pack_ok": _quota(peak=90.0),
        }
        res = _projects.evaluate_project_failover(
            _project(packs), pack_quotas=quotas, require_pack_lead=True, now=NOW_ISO
        )
        self.assertTrue(res["emergency_standby"])
        self.assertEqual(res["next_pack_id"], "pack_ok")
        self.assertFalse(res["standby_pack_has_no_lead"])

    def test_emergency_skips_packs_at_or_above_98(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_hi", "claude", "standby", 2, lead="pup-b"),  # 99%: >= 98 headroom
        ]
        quotas = {"pack_neon": _quota(peak=100.0, five=100.0), "pack_hi": _quota(peak=99.0)}
        res = _projects.evaluate_project_failover(_project(packs), pack_quotas=quotas, now=NOW_ISO)
        self.assertTrue(res["triggered"])
        self.assertFalse(res["emergency_standby"])
        self.assertIsNone(res["next_pack_id"])
        # Hard exhaustion keeps the banner up even without a candidate.
        self.assertTrue(res["show_banner"])
        self.assertFalse(res["should_auto_failover"])

    def test_recoverable_pack_ids_and_selection(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_rec", "claude", "quota_exhausted", 2, lead="pup-b"),  # 30%: recovered
            _pack("pack_dri", "codex", "draining", 3, lead="pup-c"),          # 95%: still out
        ]
        quotas = {
            "pack_neon": _quota(peak=95.0),
            "pack_rec": _quota(peak=30.0),
            "pack_dri": _quota(peak=95.0),
        }
        res = _projects.evaluate_project_failover(_project(packs), pack_quotas=quotas, now=NOW_ISO)
        self.assertEqual(res["recoverable_pack_ids"], ["pack_rec"])
        # The recovered standby is selectable; the still-draining one is not.
        self.assertEqual(res["next_pack_id"], "pack_rec")
        self.assertFalse(res["emergency_standby"])

    def test_primary_window_fields_surfaced(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        quotas = {
            "pack_neon": _quota(peak=100.0, five=100.0, seven=80.0,
                                fh_reset="2026-12-22T17:00:00Z", sv_reset="2026-12-29T12:00:00Z"),
            "pack_beta": _quota(peak=20.0),
        }
        res = _projects.evaluate_project_failover(_project(packs), pack_quotas=quotas, now=NOW_ISO)
        self.assertEqual(res["primary_five_hour_pct"], 100.0)
        self.assertEqual(res["primary_seven_day_pct"], 80.0)
        self.assertEqual(res["primary_five_hour_resets_at"], "2026-12-22T17:00:00Z")
        self.assertEqual(res["primary_seven_day_resets_at"], "2026-12-29T12:00:00Z")
        self.assertEqual(res["exhausted_window"], "five_hour")
        self.assertEqual(res["exhausted_resets_at"], "2026-12-22T17:00:00Z")
        self.assertEqual(res["trigger_code"], "quota_exhausted")

    def test_legacy_result_keys_preserved(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        res = _projects.evaluate_project_failover(
            _project(packs),
            pack_quotas={"pack_neon": _quota(peak=95.0), "pack_beta": _quota(peak=20.0)},
            now=NOW_ISO,
        )
        for key in (
            "triggered", "trigger_code", "reason", "policy_mode", "auto_failover",
            "threshold_pct", "human_only_blocked", "should_auto_failover",
            "standby_pack_has_no_lead", "show_banner", "primary_pack_id", "primary_pack_name",
            "primary_pack_slug", "primary_peak_pct", "next_pack_id", "next_pack_name",
            "next_pack_slug", "next_pack_color", "next_pack_peak_pct",
            "drain_recommended_state", "pack_quotas",
            "primary_five_hour_pct", "primary_seven_day_pct", "primary_five_hour_resets_at",
            "primary_seven_day_resets_at", "exhausted_window", "exhausted_resets_at",
            "emergency_standby", "cooldown_active", "recoverable_pack_ids",
            "auto_failover_skip_reason", "config_warning",
        ):
            self.assertIn(key, res)


# ---------------------------------------------------------------------------
# D. failover_project_pack — drain windows, promoted markers, event extras.
# ---------------------------------------------------------------------------


class TestFailoverProjectPackWindows(_DiskMixin, unittest.TestCase):
    def test_drain_persists_window_and_resets(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        proj = self._create(packs)
        pid = proj["id"]

        event, _updated_proj, _state = _projects.failover_project_pack(
            pid, "pack_beta",
            reason="primary at 100%",
            drain_current_state="quota_exhausted",
            actor="test",
            exhausted_window="five_hour",
            exhausted_resets_at=PAST_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        neon = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon["state"], "quota_exhausted")
        self.assertEqual(neon["exhausted_window"], "five_hour")
        self.assertEqual(neon["exhausted_resets_at"], PAST_ISO)
        self.assertEqual(event["exhausted_window"], "five_hour")
        self.assertEqual(event["exhausted_resets_at"], PAST_ISO)
        self.assertNotIn("emergency_standby", event)

    def test_promotion_clears_stale_markers(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b",
                  window="five_hour", resets_at=PAST_ISO),
        ]
        proj = self._create(packs)
        pid = proj["id"]

        _projects.failover_project_pack(
            pid, "pack_beta",
            drain_current_state="draining",
            exhausted_window="five_hour",
            exhausted_resets_at=PAST_ISO,
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        beta = self._pack_state(pid, "pack_beta")
        self.assertEqual(beta["state"], "active")
        # The promoted Pack never carries exhaustion markers.
        self.assertIsNone(beta["exhausted_window"])
        self.assertIsNone(beta["exhausted_resets_at"])
        # A soft drain ("draining") does not write window markers on the drained Pack.
        neon = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon["state"], "draining")
        self.assertIsNone(neon["exhausted_window"])
        self.assertIsNone(neon["exhausted_resets_at"])

    def test_event_records_emergency_standby(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        proj = self._create(packs)
        pid = proj["id"]

        event, _p, _s = _projects.failover_project_pack(
            pid, "pack_beta",
            drain_current_state="quota_exhausted",
            exhausted_window="spend_guard",
            emergency_standby=True,
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.assertTrue(event["emergency_standby"])
        self.assertEqual(event["exhausted_window"], "spend_guard")
        self.assertNotIn("exhausted_resets_at", event)
        neon = self._pack_state(pid, "pack_neon")
        self.assertEqual(neon["exhausted_window"], "spend_guard")


# ---------------------------------------------------------------------------
# E. Normalization preserves the window markers across reloads/updates.
# ---------------------------------------------------------------------------


class TestNormalizationPreservation(_DiskMixin, unittest.TestCase):
    def test_markers_survive_reload_and_pack_update(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b",
                  window="seven_day", resets_at=PAST_ISO),
        ]
        proj = self._create(packs)
        pid = proj["id"]

        beta = self._pack_state(pid, "pack_beta")
        self.assertEqual(beta["exhausted_window"], "seven_day")
        self.assertEqual(beta["exhausted_resets_at"], PAST_ISO)

        _projects.update_project_pack(
            pid, "pack_beta", {"state": "standby"},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        beta = self._pack_state(pid, "pack_beta")
        self.assertEqual(beta["state"], "standby")
        self.assertEqual(beta["exhausted_window"], "seven_day")
        self.assertEqual(beta["exhausted_resets_at"], PAST_ISO)

    def test_invalid_window_normalizes_to_none(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b", window="bogus"),
        ]
        proj = self._create(packs)
        beta = self._pack_state(proj["id"], "pack_beta")
        self.assertIsNone(beta["exhausted_window"])


# ---------------------------------------------------------------------------
# F. maybe_auto_failover_project — one engine tick.
# ---------------------------------------------------------------------------


class TestMaybeAutoFailoverEngine(_DiskMixin, unittest.TestCase):
    def test_recovery_then_failover_in_one_tick(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin", thread="harness:lead-1"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b",
                  window="five_hour", resets_at=PAST_ISO),
            _pack("pack_gamma", "codex", "standby", 3, lead="pup-c"),
        ]
        proj = self._create(packs)
        pid = proj["id"]
        quotas = {
            "pack_neon": _quota(peak=100.0, five=100.0, fh_reset="2026-12-22T17:00:00Z"),
            "pack_beta": _quota(peak=30.0),
            "pack_gamma": _quota(peak=40.0),
        }

        event, eval_res, _updated, _state = _projects.maybe_auto_failover_project(
            pid, pack_quotas=quotas, now=NOW_ISO,
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        # Step 1 recovered pack_beta; step 3 then failed the project over to it.
        self.assertEqual(eval_res["recovered_packs"], ["pack_beta"])
        self.assertEqual(eval_res["next_pack_id"], "pack_beta")
        self.assertIsNotNone(event)
        self.assertEqual(event["event"], "pack_failover")
        self.assertEqual(event["to_pack_id"], "pack_beta")
        self.assertEqual(event["exhausted_window"], "five_hour")
        self.assertEqual(event["exhausted_resets_at"], "2026-12-22T17:00:00Z")
        self.assertNotIn("emergency_standby", event)

        lines = self._event_lines(pid)
        self.assertEqual([line["event"] for line in lines],
                         ["pack_quota_recovered", "pack_failover"])

        reloaded = self._reload(pid)
        self.assertEqual(reloaded["primary_pack_id"], "pack_beta")
        states = {p["id"]: p["state"] for p in reloaded["packs"]}
        self.assertEqual(states, {"pack_neon": "quota_exhausted", "pack_beta": "active",
                                  "pack_gamma": "standby"})
        neon = next(p for p in reloaded["packs"] if p["id"] == "pack_neon")
        self.assertEqual(neon["exhausted_window"], "five_hour")
        self.assertEqual(neon["exhausted_resets_at"], "2026-12-22T17:00:00Z")

    def test_event_log_cooldown_blocks_ping_pong(self):
        packs = [
            _pack("pack_a", "neon", "active", 1, lead="torin"),
            _pack("pack_b", "claude", "standby", 2, lead="pup-b"),
            _pack("pack_c", "codex", "standby", 3, lead="pup-c"),
        ]
        proj = self._create(packs, primary="pack_a")
        pid = proj["id"]

        # Tick 1: pack_a crosses the threshold -> failover to pack_b.
        event1, eval1, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_a": _quota(peak=95.0), "pack_b": _quota(peak=20.0),
                         "pack_c": _quota(peak=35.0)},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNotNone(event1)
        self.assertEqual(event1["to_pack_id"], "pack_b")
        self.assertFalse(eval1["cooldown_active"])

        # Tick 2 (moments later): the new primary is also hot, but the engine
        # reads its own recent pack_failover from the audit log and holds.
        event2, eval2, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_a": _quota(peak=95.0), "pack_b": _quota(peak=95.0),
                         "pack_c": _quota(peak=35.0)},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event2)
        self.assertTrue(eval2["cooldown_active"])
        self.assertFalse(eval2["should_auto_failover"])
        self.assertEqual(eval2["auto_failover_skip_reason"], "cooldown_active")
        self.assertEqual(len(self._event_lines(pid)), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_b")

    def test_hard_exhaustion_bypasses_event_log_cooldown(self):
        packs = [
            _pack("pack_a", "neon", "active", 1, lead="torin"),
            _pack("pack_b", "claude", "standby", 2, lead="pup-b"),
            _pack("pack_c", "codex", "standby", 3, lead="pup-c"),
        ]
        proj = self._create(packs, primary="pack_a")
        pid = proj["id"]

        _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_a": _quota(peak=95.0), "pack_b": _quota(peak=20.0),
                         "pack_c": _quota(peak=35.0)},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        # Tick 2: the new primary is hard-exhausted (100%) — the cooldown must
        # not strand the project even though a failover just happened.
        event2, eval2, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_a": _quota(peak=95.0),
                         "pack_b": _quota(peak=100.0, five=100.0,
                                          fh_reset="2026-12-22T17:00:00Z"),
                         "pack_c": _quota(peak=35.0)},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNotNone(event2)
        self.assertFalse(eval2["cooldown_active"])
        self.assertEqual(event2["to_pack_id"], "pack_c")
        self.assertEqual(event2["exhausted_window"], "five_hour")
        self.assertEqual(len(self._event_lines(pid)), 2)

    def test_single_pack_never_mutates(self):
        packs = [_pack("pack_solo", "neon", "active", 1, lead="torin")]
        proj = self._create(packs, primary="pack_solo")
        pid = proj["id"]

        event, eval_res, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_solo": _quota(peak=100.0, five=100.0)},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertTrue(eval_res["triggered"])
        self.assertTrue(eval_res["show_banner"])
        self.assertEqual(eval_res["auto_failover_skip_reason"], "single_pack_no_standby")
        self.assertEqual(eval_res["recovered_packs"], [])
        # model_stack_id and the pack state are untouched.
        reloaded = self._reload(pid)
        self.assertEqual(reloaded["model_stack_id"], "neon")
        solo = reloaded["packs"][0]
        self.assertEqual(solo["state"], "active")
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])

    def test_idle_project_writes_no_events(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ]
        proj = self._create(packs)
        pid = proj["id"]

        event, eval_res, _p, _s = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas={"pack_neon": _quota(peak=20.0), "pack_beta": _quota(peak=30.0)},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.assertIsNone(event)
        self.assertFalse(eval_res["triggered"])
        self.assertFalse(eval_res["show_banner"])
        self.assertEqual(eval_res["recovered_packs"], [])
        self.assertEqual(list(self.projects_dir.rglob("pack-events.jsonl")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)