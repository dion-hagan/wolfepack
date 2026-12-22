#!/usr/bin/env python3
"""wp-4y0.39 — Alpha/Den Lead seats are excluded from the max_total_active_agents worker ceiling.

Covers all four enforcement & planning sites with the bead's canonical scenarios:

1. ``fleet_planner.build_fleet_snapshot`` — ``max_total_seats`` counts every running
   session; the ``max_total_active_agents`` ceiling counts execution workers only
   (Betas + Pups + Reviewers). ``DEFAULT_FLEET_POLICY["max_total_seats"]`` is 20.
2. ``pup_guard.check_and_reserve_pup_launch`` — Check #3 counts workers only; the
   duplicate-label and per-Beta checks are untouched.
3. ``ready_queue_watcher`` — Guardrail 5 counts workers only and keeps the
   ``fleet_ceiling_reached`` skip code.
4. ``server._compute_workload_guard`` — the ``running_agents`` overload reason counts
   workers only; Alpha/Den Lead/Wolfe/Orchestrator seats never trip it.

Canonical scenarios (worker ceiling 10, seat cap 20):
- 7 Alphas + 0 Betas + 4 Pups  (11 seats, 4 workers) -> ALLOWED.
- 7 Alphas + 2 Betas + 4 Pups  (13 seats, 6 workers) -> ALLOWED.
- 7 Alphas + 3 Betas + 7 Pups  (17 seats, 10 workers) -> hits the 10-worker ceiling.
- 16 Alphas + 5 Workers        (21 seats)            -> hits max_total_seats=20
  even though workers (5) < 10.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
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

import fleet_planner as fp  # noqa: E402
import pup_guard as pg  # noqa: E402
import ready_queue_watcher as rqw  # noqa: E402
import server as srv  # noqa: E402

# Fixed epoch so every time-derived field is deterministic.
NOW = 1_760_000_000.0

# The canonical worker ceiling and (new) seat cap under test.
WORKER_CEILING = 10
SEAT_CAP = 20


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _fleet_session(sid: str, role: str, **extra) -> dict:
    """A fleet_planner/server session row: ``status='running'`` == active."""
    row = {"id": sid, "status": "running", "role": role}
    row.update(extra)
    return row


def _mixed_sessions(n_alphas: int, n_betas: int, n_pups: int, n_reviewers: int = 0) -> list[dict]:
    rows = []
    for i in range(n_alphas):
        rows.append(_fleet_session(f"claude:alpha-{i}", "alpha", provider_id="claude"))
    for i in range(n_betas):
        rows.append(_fleet_session(f"antigravity:beta-{i}", "beta", provider_id="antigravity"))
    for i in range(n_pups):
        rows.append(
            _fleet_session(f"openrouter:pup-{i}", "pup", provider_id="openrouter", model="qwen4")
        )
    for i in range(n_reviewers):
        rows.append(
            _fleet_session(f"openrouter:rev-{i}", "reviewer", provider_id="openrouter",
                           model="glm-pro")
        )
    return rows


def _chain_entry(pack_id: str, platform: str, *, active: bool = False, used_pct=None,
                 burn=None, days_to_reset=None) -> dict:
    entry = {
        "pack_id": pack_id,
        "pack_name": pack_id.replace("-", " ").title(),
        "platform": platform,
        "platform_label": platform,
        "priority": 1,
        "is_active": active,
        "is_primary": active,
        "enabled": True,
        "exhausted": False,
        "healthy": True,
    }
    if used_pct is not None:
        entry["seven_day_pct"] = used_pct
    if burn is not None:
        entry["burn_rate_pct_per_day"] = burn
    if days_to_reset is not None:
        entry["days_to_reset"] = days_to_reset
    return entry


def _healthy_guard() -> dict:
    """A calm capped Claude pack with plenty of quota headroom."""
    return {
        "active_pack": {
            "id": "claude-main",
            "name": "Claude Main",
            "platform": "claude",
            "platform_label": "Claude",
        },
        "priority_chain": [
            _chain_entry("claude-main", "claude", active=True,
                         used_pct=12.0, burn=3.0, days_to_reset=6.0),
        ],
        "effective_low_spend": False,
    }


def _codes(rows) -> list[str]:
    return [str(r.get("code")) for r in rows or []]


# ---------------------------------------------------------------------------
# 1. fleet_planner: seats vs the worker ceiling
# ---------------------------------------------------------------------------


class TestFleetPlannerWorkerCeiling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp4y039-fleet-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.policy_path = self.tmp / "fleet-policy.json"
        patcher = mock.patch.dict(os.environ, {"WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _snapshot(self, sessions: list[dict]) -> dict:
        return fp.build_fleet_snapshot(
            sessions=sessions, spend_guard=_healthy_guard(), now_epoch=NOW
        )

    def test_default_seat_cap_is_twenty(self) -> None:
        self.assertEqual(fp.DEFAULT_FLEET_POLICY["max_total_seats"], SEAT_CAP)
        self.assertEqual(fp.DEFAULT_FLEET_POLICY["max_total_active_agents"], WORKER_CEILING)

    def test_seven_alphas_four_pups_allowed(self) -> None:
        # 11 seats, 4 workers: the 7 Alpha seats must not eat the worker ceiling.
        snap = self._snapshot(_mixed_sessions(7, 0, 4))
        seats = snap["seats"]
        self.assertEqual(seats["active_total"], 11)
        self.assertEqual(seats["alphas"], 7)
        self.assertEqual(seats["active_workers"], 4)
        self.assertEqual(seats["active_agents_available"], WORKER_CEILING - 4)
        self.assertIs(seats["active_agents_ceiling_exceeded"], False)
        self.assertEqual(seats["seat_label"], f"11/{SEAT_CAP}")
        self.assertEqual(seats["available_seats"], SEAT_CAP - 11)
        self.assertNotIn("active_agents_ceiling_exceeded", _codes(snap["warnings"]))

    def test_seven_alphas_two_betas_four_pups_allowed(self) -> None:
        # 13 seats, 6 workers: still under the ceiling; Betas are workers.
        snap = self._snapshot(_mixed_sessions(7, 2, 4))
        seats = snap["seats"]
        self.assertEqual(seats["active_total"], 13)
        self.assertEqual(seats["active_workers"], 6)
        self.assertEqual(seats["active_agents_available"], WORKER_CEILING - 6)
        self.assertIs(seats["active_agents_ceiling_exceeded"], False)
        self.assertEqual(seats["seat_label"], f"13/{SEAT_CAP}")
        self.assertNotIn("active_agents_ceiling_exceeded", _codes(snap["warnings"]))

    def test_ten_workers_hit_ceiling_with_seven_alphas_present(self) -> None:
        # 17 seats, 10 workers: the ceiling is exactly full — zero worker slots
        # left. The snapshot's exceeded flag is `>` (planning surface), so the
        # enforcement points (pup_guard, watcher) block at 10 while the flag
        # itself trips at 11+.
        snap = self._snapshot(_mixed_sessions(7, 3, 7))
        seats = snap["seats"]
        self.assertEqual(seats["active_total"], 17)
        self.assertEqual(seats["active_workers"], 10)
        self.assertEqual(seats["active_agents_available"], 0)
        self.assertIs(seats["active_agents_ceiling_exceeded"], False)
        self.assertEqual(seats["seat_label"], f"17/{SEAT_CAP}")
        self.assertNotIn("active_agents_ceiling_exceeded", _codes(snap["warnings"]))

    def test_eleven_workers_exceed_ceiling_with_alphas_excluded(self) -> None:
        # One worker past the ceiling: the exceeded flag and warning now fire.
        snap = self._snapshot(_mixed_sessions(7, 4, 7))
        seats = snap["seats"]
        self.assertEqual(seats["active_workers"], 11)
        self.assertIs(seats["active_agents_ceiling_exceeded"], True)
        self.assertIn("active_agents_ceiling_exceeded", _codes(snap["warnings"]))

    def test_sixteen_alphas_five_workers_hit_seat_cap_not_worker_ceiling(self) -> None:
        # 21 seats (16 Alphas + 5 Workers): seats blow the 20-seat cap while the
        # worker ceiling (5 < 10) stays clear.
        sessions = _mixed_sessions(16, 2, 3)
        snap = self._snapshot(sessions)
        seats = snap["seats"]
        self.assertEqual(seats["active_total"], 21)
        self.assertEqual(seats["alphas"], 16)
        self.assertEqual(seats["active_workers"], 5)
        self.assertEqual(seats["available_seats"], 0)
        self.assertEqual(seats["seat_label"], f"21/{SEAT_CAP}")
        self.assertIs(seats["active_agents_ceiling_exceeded"], False)
        self.assertEqual(seats["active_agents_available"], WORKER_CEILING - 5)
        self.assertNotIn("active_agents_ceiling_exceeded", _codes(snap["warnings"]))

        # The quote surfaces the seat cap (seats_at_cap outranks the worker
        # ceiling in the guardrail chain) for an epic-sized batch.
        quote = fp.build_fleet_quote(
            {"work_size": "epic", "est_pups": 4, "bead_count": 6},
            snapshot=snap,
            pace=snap["pace"],
            now_epoch=NOW,
        )
        codes = {g["code"] for g in quote["guardrails_triggered"]}
        self.assertIn("seats_at_cap", codes)
        self.assertIn("seat cap", quote["rationale"])


# ---------------------------------------------------------------------------
# 2. pup_guard: Check #3 counts workers only
# ---------------------------------------------------------------------------


class TestPupGuardWorkerCeiling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp4y039-pup-guard-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.policy_file = self.tmp / "fleet-policy.json"
        self._write_policy()
        pg.reset_guard_state()

    def tearDown(self) -> None:
        pg.reset_guard_state()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_policy(self) -> None:
        self.policy_file.write_text(
            json.dumps({"max_pups_per_beta": 5, "max_total_active_agents": WORKER_CEILING}) + "\n",
            encoding="utf-8",
        )

    def _active_sessions(self, n_alphas: int, n_betas: int, n_pups: int) -> list[dict]:
        rows = []
        for i in range(n_alphas):
            rows.append({"id": f"claude:alpha-{i}", "role": "alpha", "status": "running"})
        for i in range(n_betas):
            rows.append({"id": f"antigravity:beta-{i}", "role": "beta", "status": "running"})
        for i in range(n_pups):
            rows.append({"id": f"harness:pup-{i}", "run_id": f"pup-{i}",
                         "role": "pup", "status": "running"})
        return rows

    def _launch(self, sessions: list[dict]):
        return pg.check_and_reserve_pup_launch(
            {
                "tier": "pup",
                "parent_id": "harness:beta-fresh",
                "label": "wp-4y0.39 distinct Pup",
                "prompt": "Do distinct work",
            },
            runs_dir=self.runs_dir,
            policy_path=self.policy_file,
            env={},
            active_sessions=sessions,
        )

    def test_seven_alphas_four_pups_allowed(self) -> None:
        st, body, res = self._launch(self._active_sessions(7, 0, 4))
        self.assertIsNone(st, body)
        self.assertIsNone(body)
        self.assertIsNotNone(res)

    def test_seven_alphas_two_betas_four_pups_allowed(self) -> None:
        st, body, res = self._launch(self._active_sessions(7, 2, 4))
        self.assertIsNone(st, body)
        self.assertIsNone(body)
        self.assertIsNotNone(res)

    def test_ten_workers_blocked_and_alphas_not_counted(self) -> None:
        # 7 Alphas + 3 Betas + 7 Pups = 10 workers >= 10: blocked with the worker
        # count in the payload. Were Alphas counted, active_agents would be 17.
        st, body, res = self._launch(self._active_sessions(7, 3, 7))
        self.assertEqual(st, 429)
        self.assertIsNone(res)
        assert body is not None
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], pg.CODE_MAX_TOTAL_ACTIVE_AGENTS)
        self.assertEqual(body["active_agents"], WORKER_CEILING)
        self.assertEqual(body["active_workers"], WORKER_CEILING)
        self.assertEqual(body["limit"], WORKER_CEILING)

    def test_nine_workers_allowed_with_seven_alphas(self) -> None:
        # One worker of headroom: 7 Alphas + 2 Betas + 7 Pups = 9 workers.
        st, body, res = self._launch(self._active_sessions(7, 2, 7))
        self.assertIsNone(st, body)
        self.assertIsNotNone(res)


# ---------------------------------------------------------------------------
# 3. ready_queue_watcher: Guardrail 5 counts workers only
# ---------------------------------------------------------------------------


def _watcher_project() -> dict:
    return {
        "id": "proj_demo",
        "slug": "demo-proj",
        "name": "Demo Project",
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
                # Above the 3 Betas of scenario C so Guardrail 4 stays out of the way.
                "concurrency_cap": 5,
            }
        ],
    }


class _WatcherWorld:
    """Deterministic fake environment for the watcher guardrail tests."""

    def __init__(self, sessions: list[dict]):
        self.project = _watcher_project()
        self.sessions = [
            {
                "id": "harness:lead-1",
                "source": "harness",
                "role": "alpha",
                "status": "done",
                "archived": False,
            }
        ] + list(sessions)
        self.thread_projects = {"harness:lead-1": "proj_demo"}
        for s in self.sessions:
            if str(s.get("role") or "") in ("beta", "manager"):
                self.thread_projects[str(s.get("id"))] = "proj_demo"
        self.beads_result = {
            "ok": True,
            "beads": [
                {"id": "wp-10", "priority": 1, "title": "Fix auth race", "issue_type": "task"},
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
        self.fleet_policy: dict = {"max_total_active_agents": WORKER_CEILING}
        self.pulse_status: dict = {"phase": "sprint", "drift_commits": 0}
        self.busy_ids: set[str] = set()
        self.wakes: list[tuple[str, str, dict]] = []
        self.ready_calls = 0

    def make_watcher(self) -> rqw.ReadyQueueWatcher:
        def _ready(_proj):
            self.ready_calls += 1
            return self.beads_result

        def _wake(tid, msg, meta):
            self.wakes.append((tid, msg, meta))
            return {"queued": 0, "drained": 1}

        return rqw.ReadyQueueWatcher(
            clock=lambda: NOW,
            wake_fn=_wake,
            ready_beads_fn=_ready,
            sessions_fn=lambda: list(self.sessions),
            projects_state_fn=lambda: {
                "projects": [self.project],
                "thread_projects": dict(self.thread_projects),
            },
            spend_guard_fn=lambda: dict(self.spend_guard),
            fleet_policy_fn=lambda: dict(self.fleet_policy),
            pulse_status_fn=lambda: dict(self.pulse_status),
            is_draining_fn=lambda: False,
            is_busy_fn=lambda sid: sid in self.busy_ids,
            on_event=lambda ev, payload: None,
        )


class TestReadyQueueWatcherWorkerCeiling(unittest.TestCase):
    def _watcher_sessions(self, n_alphas: int, n_betas: int, n_pups: int) -> list[dict]:
        rows = []
        for i in range(n_alphas):
            rows.append({"id": f"claude:alpha-{i}", "source": "claude",
                         "role": "alpha", "status": "running"})
        for i in range(n_betas):
            rows.append({"id": f"antigravity:beta-{i}", "source": "antigravity",
                         "role": "beta", "status": "running"})
        for i in range(n_pups):
            rows.append({"id": f"harness:pup-{i}", "source": "harness",
                         "role": "pup", "status": "running"})
        return rows

    def _check(self, sessions: list[dict]):
        world = _WatcherWorld(self._watcher_sessions(*sessions))
        w = world.make_watcher()
        return world, w.check_project("proj_demo")

    def test_seven_alphas_four_pups_wakes(self) -> None:
        # 4 workers << 10: the 7 running Alpha seats must not throttle the wake.
        world, res = self._check((7, 0, 4))
        self.assertTrue(res["woke"], res)
        self.assertNotEqual(res.get("skip_reason"), "fleet_ceiling_reached")
        self.assertEqual(len(world.wakes), 1)

    def test_seven_alphas_two_betas_four_pups_wakes(self) -> None:
        world, res = self._check((7, 2, 4))
        self.assertTrue(res["woke"], res)
        self.assertNotEqual(res.get("skip_reason"), "fleet_ceiling_reached")
        self.assertEqual(len(world.wakes), 1)

    def test_ten_workers_skip_with_worker_wording(self) -> None:
        # 3 Betas + 7 Pups = 10 workers >= 10 -> skip; the detail names workers.
        world, res = self._check((7, 3, 7))
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "fleet_ceiling_reached")
        self.assertEqual(
            (res.get("status") or {}).get("skip_detail"),
            f"Fleet active workers {WORKER_CEILING}/{WORKER_CEILING} at ceiling",
        )
        self.assertEqual(world.ready_calls, 0)
        self.assertEqual(len(world.wakes), 0)

    def test_nine_workers_with_seven_alphas_wakes(self) -> None:
        # 2 Betas + 7 Pups = 9 workers: one headroom slot, Alphas excluded.
        world, res = self._check((7, 2, 7))
        self.assertTrue(res["woke"], res)
        self.assertEqual(len(world.wakes), 1)


# ---------------------------------------------------------------------------
# 4. server._compute_workload_guard: the running_agents reason counts workers
# ---------------------------------------------------------------------------


class TestWorkloadGuardWorkerCeiling(unittest.TestCase):
    def _guard(self, sessions: list[dict], max_running: int = 6) -> dict:
        return srv._compute_workload_guard(
            cfg={
                "overload_guard_enabled": True,
                "overload_max_running": max_running,
            },
            sessions=sessions,
            tasks_payload={"tasks": []},
            spend_guard={
                "daily_claude_usd": 0.0,
                "peak_pct": 0.0,
                "effective_low_spend": False,
            },
            now_epoch=NOW,
        )

    @staticmethod
    def _reason_codes(guard: dict) -> list[str]:
        return [str(r.get("code")) for r in guard.get("reasons") or []]

    def test_seven_alphas_five_workers_never_trip_the_guard(self) -> None:
        # 12 seats total, but only 5 workers: under the 6-running limit the
        # Alphas must not push it over.
        guard = self._guard(_mixed_sessions(7, 2, 3))
        counts = guard["counts"]
        self.assertEqual(counts["running_agents"], 12)
        self.assertEqual(counts["running_alphas"], 7)
        self.assertEqual(counts["running_workers"], 5)
        self.assertNotIn("running_agents", self._reason_codes(guard))

    def test_six_workers_trip_the_guard_with_alphas_excluded(self) -> None:
        # 7 Alphas + 6 workers at the 6-running limit: the reason fires on the
        # worker count, and its message must not claim 13 running agents.
        guard = self._guard(_mixed_sessions(7, 2, 4))
        counts = guard["counts"]
        self.assertEqual(counts["running_agents"], 13)
        self.assertEqual(counts["running_alphas"], 7)
        self.assertEqual(counts["running_workers"], 6)
        codes = self._reason_codes(guard)
        self.assertIn("running_agents", codes)
        reason = next(r for r in guard["reasons"] if r.get("code") == "running_agents")
        self.assertIn("6 workers running concurrently (limit 6)", reason["message"])
        self.assertNotIn("13 agents running", reason["message"])

    def test_den_lead_wolfe_and_orchestrator_count_as_alphas(self) -> None:
        sessions = [
            _fleet_session("claude:alpha-0", "alpha"),
            _fleet_session("claude:alpha-1", "alpha"),
            _fleet_session("claude:den-0", "den_lead"),
            _fleet_session("claude:den-1", "den_lead"),
            _fleet_session("claude:wolfe", "wolfe"),
            _fleet_session("claude:orch", "orchestrator"),
        ] + _mixed_sessions(0, 0, 4)
        guard = self._guard(sessions)
        counts = guard["counts"]
        self.assertEqual(counts["running_agents"], 10)
        self.assertEqual(counts["running_alphas"], 6)
        self.assertEqual(counts["running_workers"], 4)
        self.assertNotIn("running_agents", self._reason_codes(guard))


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)