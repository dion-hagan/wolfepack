#!/usr/bin/env python3
"""Hermetic unit, HTTP API, guardrail, sovereignty & Playwright UI tests for wp-bl9.1.

Covers per-project Ready-Queue Auto-Wake for idle Lead Alphas:
1. ``TestReadyQueueWatcherGuardrails`` — opt-in default, empty queue, paused/archived,
   no live Lead Alpha, busy Lead Alpha, Beta cap full, fleet ceiling, quota pressure &
   maintenance mode, Pulse wind_down/lock_drain/restarting & server_draining, cooldown
   anti-spam, anti-loop signature dedupe & re-trigger, p0_p1 priority filter, epic
   exclusion, Lead Alpha Sovereignty (zero Beta/Pup spawns), rotated shift leaf
   resolution, and daemon thread start/trigger/stop lifecycle.
2. ``TestAutoWakeProjectSchemaAndAPI`` — ``POST /api/projects`` defaults, ``PATCH /api/projects/<id>``
   persistence & clamping (30..3600) + validation errors, ``GET /api/projects``,
   ``GET /api/projects/<id>``, ``GET /api/ready-queue-watcher/status``, and Bead
   create/update/close trigger wiring.
3. ``TestAutoWakePlaywrightUI`` — Dark + Light theme Playwright smoke test
   for Project Edit modal toggle/filter/cooldown persistence, Pack Bar ``Auto-Wake ON``
   live status badge + browser-local tooltip, WCAG AA contrast (>= 4.5:1), and zero
   console/page errors.
"""
from __future__ import annotations

import contextlib
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import ready_queue_watcher as _rqw  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _make_project(**overrides) -> dict:
    base = {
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
                "concurrency_cap": 2,
            }
        ],
    }
    base.update(overrides)
    return base


class _FakeWorld:
    """Deterministic fake environment for ReadyQueueWatcher unit tests."""

    def __init__(self, *, project=None, sessions=None, beads=None, t0=1766200000.0):
        self.now = float(t0)
        self.project = project if project is not None else _make_project()
        self.thread_projects = {
            "harness:lead-1": self.project["id"],
        }
        self.sessions = list(sessions) if sessions is not None else [
            {
                "id": "harness:lead-1",
                "source": "harness",
                "role": "alpha",
                "status": "done",
                "archived": False,
            }
        ]
        self.beads_result = (
            beads
            if isinstance(beads, dict)
            else {
                "ok": True,
                "beads": [
                    {"id": "wp-10", "priority": 1, "title": "Fix auth race", "issue_type": "task"},
                    {"id": "wp-11", "priority": 2, "title": "Add docs", "issue_type": "task"},
                ],
            }
        )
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

    def make_watcher(self, **kwargs) -> _rqw.ReadyQueueWatcher:
        def _ready(proj):
            self.ready_calls += 1
            return self.beads_result

        def _wake(tid, msg, meta):
            self.wakes.append((tid, msg, meta))
            return self.wake_return

        def _event(ev, payload):
            self.events.append((ev, payload))

        defaults = dict(
            clock=lambda: self.now,
            wake_fn=_wake,
            ready_beads_fn=_ready,
            sessions_fn=lambda: list(self.sessions),
            projects_state_fn=lambda: {
                "projects": [self.project],
                "thread_projects": dict(self.thread_projects),
            },
            spend_guard_fn=lambda: dict(self.spend_guard),
            fleet_policy_fn=lambda: dict(self.fleet_policy),
            pulse_status_fn=lambda: dict(self.pulse_status) if self.pulse_status is not None else None,
            is_draining_fn=lambda: self.draining,
            is_busy_fn=lambda sid: sid in self.busy_ids,
            on_event=_event,
        )
        defaults.update(kwargs)
        return _rqw.ReadyQueueWatcher(**defaults)


# ---------------------------------------------------------------------------
# 1. Unit tests for all 8 guardrails, anti-loop dedupe, priority & sovereignty
# ---------------------------------------------------------------------------


class TestReadyQueueWatcherGuardrails(unittest.TestCase):
    def test_disabled_by_default_skips_with_zero_beads_query(self) -> None:
        world = _FakeWorld(project=_make_project(auto_drain_ready=False))
        w = world.make_watcher()
        res = w.check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "disabled")
        self.assertEqual(world.ready_calls, 0)
        self.assertEqual(len(world.wakes), 0)

    def test_empty_ready_queue_skips_with_zero_wakes(self) -> None:
        world = _FakeWorld(beads={"ok": True, "beads": []})
        w = world.make_watcher()
        res = w.check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "queue_empty")
        self.assertEqual(world.ready_calls, 1)
        self.assertEqual(len(world.wakes), 0)

    def test_paused_and_archived_projects_are_skipped(self) -> None:
        for st in ("paused", "archived", "completed"):
            with self.subTest(status=st):
                world = _FakeWorld(project=_make_project(status=st))
                w = world.make_watcher()
                res = w.check_project("proj_demo")
                self.assertFalse(res["woke"])
                self.assertEqual(res["skip_reason"], "project_not_active")
                self.assertEqual(world.ready_calls, 0)
                self.assertEqual(len(world.wakes), 0)

    def test_no_live_lead_alpha_skips(self) -> None:
        cases = [
            ("missing", []),
            ("dead_status", [{"id": "harness:lead-1", "source": "harness", "status": "failed", "archived": False}]),
            ("archived", [{"id": "harness:lead-1", "source": "harness", "status": "done", "archived": True}]),
            ("antigravity_readonly", [{"id": "antigravity:lead-1", "source": "antigravity", "status": "done"}]),
        ]
        for label, sess in cases:
            with self.subTest(case=label):
                lead_tid = "antigravity:lead-1" if label == "antigravity_readonly" else "harness:lead-1"
                proj = _make_project(lead_thread_id=lead_tid)
                proj["packs"][0]["lead_thread_id"] = lead_tid
                world = _FakeWorld(project=proj, sessions=sess)
                w = world.make_watcher()
                res = w.check_project("proj_demo")
                self.assertFalse(res["woke"])
                self.assertEqual(res["skip_reason"], "no_live_lead_alpha")
                # wp-bl9.3 / CEO brg_00663fd37f: the seatless path verifies the
                # ready queue before alerting Den Lead, so the (injected,
                # zero-token) beads query now runs exactly once. These cases all
                # have ready Beads, so the skip and the alert still fire.
                self.assertEqual(world.ready_calls, 1)

    def test_busy_lead_alpha_skips(self) -> None:
        world = _FakeWorld(
            sessions=[{"id": "harness:lead-1", "source": "harness", "role": "alpha", "status": "running"}]
        )
        w = world.make_watcher()
        res = w.check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "lead_alpha_busy")
        self.assertEqual(world.ready_calls, 0)

        # Also when status is done/idle but warm pool / busy callback flags it busy.
        world2 = _FakeWorld()
        world2.busy_ids.add("harness:lead-1")
        w2 = world2.make_watcher()
        res2 = w2.check_project("proj_demo")
        self.assertFalse(res2["woke"])
        self.assertEqual(res2["skip_reason"], "lead_alpha_busy")
        self.assertEqual(world2.ready_calls, 0)

    def test_beta_cap_full_skips(self) -> None:
        world = _FakeWorld()
        world.sessions.extend([
            {"id": "harness:beta-1", "source": "harness", "role": "beta", "status": "running"},
            {"id": "harness:beta-2", "source": "harness", "tier": "beta", "status": "running"},
        ])
        world.thread_projects["harness:beta-1"] = "proj_demo"
        world.thread_projects["harness:beta-2"] = "proj_demo"
        w = world.make_watcher()
        res = w.check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "beta_cap_reached")
        self.assertEqual(world.ready_calls, 0)

    def test_fleet_ceiling_full_skips(self) -> None:
        world = _FakeWorld()
        world.fleet_policy = {"max_total_active_agents": 10}
        for i in range(10):
            world.sessions.append({
                "id": f"harness:other-{i}",
                "source": "harness",
                "role": "pup",
                "status": "running",
            })
        w = world.make_watcher()
        res = w.check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "fleet_ceiling_reached")
        self.assertEqual(world.ready_calls, 0)

    def test_quota_pressure_and_maintenance_skip(self) -> None:
        cases = [
            ("effective_low_spend", {"effective_low_spend": True}, None, "quota_pressure"),
            ("limit_reached", {"limit_reached": True}, None, "quota_pressure"),
            ("maintenance_mode", {"maintenance_mode": True}, None, "maintenance_mode"),
            ("sg_peak_over_threshold", {"peak_pct": 96.0, "failover_threshold_pct": 95.0}, None, "quota_pressure"),
            ("pack_quota_exhausted_state", {}, {"state": "quota_exhausted"}, "quota_pressure"),
            ("pack_peak_over_project_threshold", {}, {"quota": {"peak_pct": 92.0}}, "quota_pressure"),
        ]
        for label, sg_patch, pack_patch, expected_reason in cases:
            with self.subTest(case=label):
                proj = _make_project()
                if pack_patch:
                    proj["packs"][0].update(pack_patch)
                world = _FakeWorld(project=proj)
                world.spend_guard.update(sg_patch)
                w = world.make_watcher()
                res = w.check_project("proj_demo")
                self.assertFalse(res["woke"])
                self.assertEqual(res["skip_reason"], expected_reason)
                self.assertEqual(world.ready_calls, 0)

    def test_pulse_wind_down_lock_drain_restarting_and_server_draining_skip(self) -> None:
        for phase in ("wind_down", "lock_drain", "restarting"):
            with self.subTest(phase=phase):
                world = _FakeWorld()
                world.pulse_status = {"phase": phase}
                w = world.make_watcher()
                res = w.check_project("proj_demo")
                self.assertFalse(res["woke"])
                self.assertEqual(res["skip_reason"], f"pulse_{phase}")
                self.assertEqual(world.ready_calls, 0)

        world_drain = _FakeWorld()
        world_drain.draining = True
        w_drain = world_drain.make_watcher()
        res_drain = w_drain.check_project("proj_demo")
        self.assertFalse(res_drain["woke"])
        self.assertEqual(res_drain["skip_reason"], "server_draining")
        self.assertEqual(world_drain.ready_calls, 0)

    def test_cooldown_anti_spam_and_utc_next_eligible_at(self) -> None:
        world = _FakeWorld(project=_make_project(auto_drain_cooldown_sec=120))
        w = world.make_watcher()

        r1 = w.check_project("proj_demo")
        self.assertTrue(r1["woke"])
        self.assertEqual(len(world.wakes), 1)
        self.assertTrue(r1["status"]["last_wake_at"].endswith("Z"))
        self.assertTrue(r1["status"]["next_eligible_at"].endswith("Z"))

        # Within cooldown: skipped without querying beads even if queue changed.
        world.now += 50.0
        world.beads_result = {
            "ok": True,
            "beads": [{"id": "wp-99", "priority": 0, "title": "New P0"}],
        }
        r2 = w.check_project("proj_demo")
        self.assertFalse(r2["woke"])
        self.assertEqual(r2["skip_reason"], "cooldown_active")
        self.assertEqual(world.ready_calls, 1)
        self.assertTrue(r2["status"]["next_eligible_at"].endswith("Z"))

        # Past cooldown: allowed to query and wake for the new queue.
        world.now += 75.0
        r3 = w.check_project("proj_demo")
        self.assertTrue(r3["woke"])
        self.assertEqual(len(world.wakes), 2)
        self.assertEqual(r3["status"]["wake_count"], 2)

    def test_anti_loop_signature_dedupe_and_retrigger_on_new_bead(self) -> None:
        world = _FakeWorld()
        w = world.make_watcher()

        r1 = w.check_project("proj_demo")
        self.assertTrue(r1["woke"])
        self.assertEqual(r1["signature"], ["wp-10", "wp-11"])

        # Advance well past cooldown with identical set (even in reversed order) -> deduped!
        world.now += 300.0
        world.beads_result = {
            "ok": True,
            "beads": [
                {"id": "wp-11", "priority": 2, "title": "Add docs"},
                {"id": "wp-10", "priority": 1, "title": "Fix auth race"},
            ],
        }
        r2 = w.check_project("proj_demo")
        self.assertFalse(r2["woke"])
        self.assertEqual(r2["skip_reason"], "queue_unchanged")
        self.assertEqual(len(world.wakes), 1)

        # A new ready Bead arrives -> signature changes -> re-triggers wake!
        world.beads_result = {
            "ok": True,
            "beads": [
                {"id": "wp-10", "priority": 1, "title": "Fix auth race"},
                {"id": "wp-11", "priority": 2, "title": "Add docs"},
                {"id": "wp-12", "priority": 1, "title": "New P1 feature"},
            ],
        }
        r3 = w.check_project("proj_demo")
        self.assertTrue(r3["woke"])
        self.assertEqual(r3["signature"], ["wp-10", "wp-11", "wp-12"])
        self.assertEqual(len(world.wakes), 2)

        # Empty queue clears last_nudged_signature cleanly.
        world.now += 300.0
        world.beads_result = {"ok": True, "beads": []}
        r4 = w.check_project("proj_demo")
        self.assertFalse(r4["woke"])
        self.assertEqual(r4["skip_reason"], "queue_empty")
        self.assertEqual(r4["status"]["last_nudged_signature"], [])

    def test_p0_p1_priority_filter_and_epic_exclusion(self) -> None:
        world = _FakeWorld(
            project=_make_project(auto_drain_min_priority="p0_p1"),
            beads={
                "ok": True,
                "beads": [
                    {"id": "wp-epic", "priority": 0, "title": "Initiative", "issue_type": "epic"},
                    {"id": "wp-20", "priority": 2, "title": "P2 cleanup", "issue_type": "task"},
                    {"id": "wp-21", "priority": "P3", "title": "P3 polish", "issue_type": "task"},
                ],
            },
        )
        w = world.make_watcher()
        r1 = w.check_project("proj_demo")
        self.assertFalse(r1["woke"])
        self.assertEqual(r1["skip_reason"], "queue_empty")
        self.assertEqual(len(world.wakes), 0)

        # Add a P1 bead -> wakes with ONLY wp-1 (never epic or P2/P3).
        world.beads_result["beads"].append(
            {"id": "wp-1", "priority": "P1", "title": "Urgent P1 fix", "issue_type": "bug"}
        )
        r2 = w.check_project("proj_demo")
        self.assertTrue(r2["woke"])
        self.assertEqual(r2["signature"], ["wp-1"])
        tid, msg, meta = world.wakes[0]
        self.assertEqual(tid, "harness:lead-1")
        self.assertIn("wp-1", msg)
        self.assertNotIn("wp-20", msg)
        self.assertNotIn("wp-epic", msg)
        self.assertIn("filter: P0-P1 only", msg)
        self.assertEqual(meta["ready_count"], 1)

    def test_successful_autowake_dispatch_sovereignty_and_rotated_leaf(self) -> None:
        proj = _make_project(lead_thread_id="harness:lead-old")
        proj["packs"][0]["lead_thread_id"] = "harness:lead-old"
        world = _FakeWorld(
            project=proj,
            sessions=[
                {
                    "id": "harness:lead-old",
                    "source": "harness",
                    "role": "alpha",
                    "status": "done",
                    "rotated_to": "harness:lead-leaf",
                },
                {
                    "id": "harness:lead-leaf",
                    "source": "harness",
                    "role": "alpha",
                    "status": "done",
                },
                {
                    "id": "harness:beta-1",
                    "source": "harness",
                    "role": "beta",
                    "status": "running",
                },
            ],
        )
        world.thread_projects["harness:lead-leaf"] = "proj_demo"
        world.thread_projects["harness:beta-1"] = "proj_demo"
        w = world.make_watcher()

        def _forbid(*args, **kwargs):
            raise AssertionError("Ready-Queue Auto-Wake must NEVER spawn Betas/Pups directly!")

        with contextlib.ExitStack() as stack:
            for attr in (
                "_launch_worker",
                "_spawn_agy_run_thread",
                "_spawn_claude_reply",
                "_spawn_provider_run_thread",
                "_spawn_detached",
            ):
                if hasattr(_server, attr):
                    stack.enter_context(mock.patch.object(_server, attr, side_effect=_forbid))
            stack.enter_context(mock.patch.object(subprocess, "Popen", side_effect=_forbid))
            res = w.check_project("proj_demo", trigger="bead_created")

        self.assertTrue(res["woke"])
        self.assertEqual(res["lead_thread_id"], "harness:lead-leaf")
        self.assertEqual(res["free_beta_slots"], 1)
        self.assertEqual(len(world.wakes), 1)
        tid, msg, meta = world.wakes[0]
        self.assertEqual(tid, "harness:lead-leaf")
        self.assertTrue(msg.startswith("[Ready Queue Auto-Wake"))
        self.assertIn("project: #demo-proj", msg)
        self.assertIn("ready: 2", msg)
        self.assertIn("free Beta slots: 1/2", msg)
        self.assertIn("wp-10 [P1] Fix auth race", msg)
        self.assertIn("wp-11 [P2] Add docs", msg)
        self.assertIn("Lead Alpha Sovereignty", msg)
        self.assertEqual(len(world.events), 1)
        self.assertEqual(world.events[0][0], "ready_queue_wake")

    def test_daemon_lifecycle_start_trigger_stop(self) -> None:
        world = _FakeWorld()
        woke_ev = threading.Event()
        orig_wake = world.wakes

        def _wake(tid, msg, meta):
            orig_wake.append((tid, msg, meta))
            woke_ev.set()
            return True

        w = world.make_watcher(sweep_interval_sec=60.0, wake_fn=_wake)
        self.assertFalse(w.is_running())
        self.assertTrue(w.start())
        self.assertTrue(w.is_running())
        self.assertFalse(w.start())  # idempotent
        try:
            w.trigger_project_check("proj_demo", reason="bead_created", async_run=True)
            self.assertTrue(woke_ev.wait(timeout=3.0), "async trigger did not wake Lead Alpha")
            self.assertEqual(len(orig_wake), 1)
        finally:
            w.stop(timeout=2.0)
        self.assertFalse(w.is_running())

    def test_real_wake_fn_parent_busy_does_not_record_wake_or_signature(self) -> None:
        # Must-fix regression: when Lead Alpha turns busy right at delivery time,
        # _wake_thread_for_ready_queue (or a queued-only parent_busy response)
        # must NOT be recorded as a wake, must NOT arm cooldown, and must NOT
        # lock last_nudged_signature so the next sweep retries cleanly.
        world = _FakeWorld()
        w = world.make_watcher(
            wake_fn=_server._wake_thread_for_ready_queue,
            is_busy_fn=lambda _sid: False,  # passes pre-check, turns busy at delivery
        )
        with mock.patch.object(_server, "_is_session_busy", return_value=True):
            res = w.check_project("proj_demo", trigger="periodic")
        self.assertFalse(res["woke"])
        self.assertEqual(res["outcome"], "skipped")
        self.assertEqual(res["skip_reason"], "lead_alpha_busy")
        self.assertEqual(res["status"]["wake_count"], 0)
        self.assertEqual(res["status"]["last_nudged_signature"], [])
        self.assertIsNone(res["status"]["last_wake_at"])
        self.assertIsNone(res["status"]["next_eligible_at"])

        # Even if a wake_fn returns {"drained": 0, "queued": 1, "reason": "parent_busy"},
        # _is_delivery_ok must reject it and leave signature/cooldown untouched.
        world2 = _FakeWorld()
        world2.wake_return = {"drained": 0, "queued": 1, "reason": "parent_busy"}
        w2 = world2.make_watcher()
        res2 = w2.check_project("proj_demo", trigger="periodic")
        self.assertFalse(res2["woke"])
        self.assertEqual(res2["skip_reason"], "lead_alpha_busy")
        self.assertEqual(res2["status"]["wake_count"], 0)
        self.assertEqual(res2["status"]["last_nudged_signature"], [])
        self.assertIsNone(res2["status"]["last_wake_at"])

        # A duplicate callback response is also a clean skip (not wake_delivery_failed).
        world3 = _FakeWorld()
        world3.wake_return = {"drained": 0, "queued": 1, "reason": "duplicate"}
        w3 = world3.make_watcher()
        res3 = w3.check_project("proj_demo", trigger="periodic")
        self.assertFalse(res3["woke"])
        self.assertEqual(res3["outcome"], "skipped")
        self.assertEqual(res3["skip_reason"], "wake_already_queued")
        self.assertEqual(res3["status"]["wake_count"], 0)

    def test_wake_thread_dedupe_key_is_deterministic_per_signature(self) -> None:
        captured: list[dict] = []

        def _fake_enq(tid, item, *, attempt_drain=True):
            captured.append(dict(item))
            return {"queued": 0, "drained": 1}

        with (
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(_server, "_enqueue_parent_callback", side_effect=_fake_enq),
        ):
            _server._wake_thread_for_ready_queue(
                "harness:lead-1",
                "[Ready Queue Auto-Wake]",
                meta={"project_id": "proj_demo", "signature": ["wp-10", "wp-11"]},
            )
            _server._wake_thread_for_ready_queue(
                "harness:lead-1",
                "[Ready Queue Auto-Wake]",
                meta={"project_id": "proj_demo", "signature": ["wp-10", "wp-11"]},
            )
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["finished_at"], "ready_queue:wp-10,wp-11")
        self.assertEqual(captured[0]["finished_at"], captured[1]["finished_at"])

    def test_duplicate_enqueue_reply_is_clean_skip_and_never_builds_up_queue(self) -> None:
        # Exercise real _wake_thread_for_ready_queue + _enqueue_parent_callback when the
        # Lead Alpha turns busy between the initial check and _drain_parent_callback_queue:
        # check #1 queues 1 copy (parent_busy -> lead_alpha_busy), check #2 gets
        # reason="duplicate" -> clean skip (wake_already_queued, NOT error), queue stays len 1.
        lead_tid = "harness:lead-dedupe-test"
        proj = _make_project(lead_thread_id=lead_tid)
        proj["packs"][0]["lead_thread_id"] = lead_tid
        world = _FakeWorld(
            project=proj,
            sessions=[
                {"id": lead_tid, "source": "harness", "role": "alpha", "status": "done", "archived": False}
            ],
        )
        world.thread_projects = {lead_tid: proj["id"]}
        w = world.make_watcher(
            wake_fn=_server._wake_thread_for_ready_queue,
            is_busy_fn=lambda _sid: False,
        )

        # Sequence for _server._is_session_busy:
        # - call 1 (_wake_thread_for_ready_queue pre-check): False (idle)
        # - call 2 (_drain_parent_callback_queue): True (turned busy -> stays queued)
        # - call 3 (sweep 2 _wake_thread_for_ready_queue pre-check): False
        #   -> _enqueue_parent_callback hits duplicate immediately!
        busy_seq = iter([False, True, False, True])
        try:
            with (
                mock.patch.object(_server, "_get_session_rotated_to", return_value=""),
                mock.patch.object(_server, "_is_session_busy", side_effect=lambda _sid: next(busy_seq, True)),
            ):
                r1 = w.check_project("proj_demo", trigger="periodic")
                r2 = w.check_project("proj_demo", trigger="periodic")

            self.assertFalse(r1["woke"])
            self.assertEqual(r1["outcome"], "skipped")
            self.assertEqual(r1["skip_reason"], "lead_alpha_busy")

            self.assertFalse(r2["woke"])
            self.assertEqual(r2["outcome"], "skipped")
            self.assertEqual(r2["skip_reason"], "wake_already_queued")
            self.assertEqual(r2["status"]["wake_count"], 0)
            with _server._PARENT_WAKE_LOCK:
                queued_items = list(_server._PARENT_WAKE_QUEUES.get(lead_tid) or ())
            self.assertEqual(len(queued_items), 1)
        finally:
            with _server._PARENT_WAKE_LOCK:
                _server._PARENT_WAKE_QUEUES.pop(lead_tid, None)
                _server._PARENT_WAKE_QUEUED_KEYS = {
                    k for k in _server._PARENT_WAKE_QUEUED_KEYS if k[0] != lead_tid
                }


# ---------------------------------------------------------------------------
# 2. Hermetic HTTP API & Bead-trigger integration tests
# ---------------------------------------------------------------------------


class _HermeticWatcherHTTPMixin:
    def _setup_http(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.repo_dir = self.root / "repo_alpha_app"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"warm_sessions_enabled": True, "archived_ids": [], "pinned_ids": []})
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "torin", "name": "Torin", "gender": "he/him", "traits": [], "model": "claude-opus"}
            ]
        })
        _write_json(self.profiles_path, {
            "profiles": [
                {"id": "claude", "name": "Claude Pack", "slots": {}},
                {"id": "neon", "name": "Neon Pack", "slots": {}},
            ]
        })

        _server._reset_ready_queue_watcher_state()
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        if hasattr(_server, "RUNTIME_TOKENS_PATH"):
            self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", return_value=[]))
        self._stack.enter_context(
            mock.patch.object(_server, "_fetch_claude_code_quota", return_value={"live_available": False})
        )
        self._stack.enter_context(
            mock.patch.object(_server, "_fetch_all_provider_quotas", return_value={})
        )
        self._stack.enter_context(
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[])
        )

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()

    def _teardown_http(self):
        _server._reset_ready_queue_watcher_state()
        if hasattr(self, "httpd") and self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if hasattr(self, "_stack"):
            self._stack.close()
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            headers[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed


class TestAutoWakeProjectSchemaAndAPI(_HermeticWatcherHTTPMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_http()

    def tearDown(self) -> None:
        self._teardown_http()

    def test_project_schema_defaults_patch_clamping_and_validation(self) -> None:
        code, created = self._req("POST", "/api/projects", {
            "name": "Alpha App",
            "root_cwd": str(self.repo_dir),
        })
        self.assertEqual(code, 201)
        proj = created["project"]
        pid = proj["id"]
        self.assertIs(proj["auto_drain_ready"], False)
        self.assertEqual(proj["auto_drain_min_priority"], "all")
        self.assertEqual(proj["auto_drain_cooldown_sec"], 120)

        # Persist opt-in + p0_p1 + clamp low cooldown (5 -> 30).
        code, patched = self._req("PATCH", f"/api/projects/{pid}", {
            "auto_drain_ready": True,
            "auto_drain_min_priority": "p0_p1",
            "auto_drain_cooldown_sec": 5,
        })
        self.assertEqual(code, 200)
        self.assertIs(patched["project"]["auto_drain_ready"], True)
        self.assertEqual(patched["project"]["auto_drain_min_priority"], "p0_p1")
        self.assertEqual(patched["project"]["auto_drain_cooldown_sec"], 30)

        # Clamp high cooldown (9999 -> 3600).
        code, patched_hi = self._req("PATCH", f"/api/projects/{pid}", {
            "auto_drain_cooldown_sec": 9999,
        })
        self.assertEqual(code, 200)
        self.assertEqual(patched_hi["project"]["auto_drain_cooldown_sec"], 3600)

        # Validation rejections return 400.
        code_bad_prio, _ = self._req("PATCH", f"/api/projects/{pid}", {"auto_drain_min_priority": "p9"})
        self.assertEqual(code_bad_prio, 400)
        code_bad_bool, _ = self._req("PATCH", f"/api/projects/{pid}", {"auto_drain_ready": "yes"})
        self.assertEqual(code_bad_bool, 400)
        code_bad_cd_bool, _ = self._req("PATCH", f"/api/projects/{pid}", {"auto_drain_cooldown_sec": True})
        self.assertEqual(code_bad_cd_bool, 400)
        code_bad_cd_float, _ = self._req("PATCH", f"/api/projects/{pid}", {"auto_drain_cooldown_sec": 45.5})
        self.assertEqual(code_bad_cd_float, 400)

        # GET /api/projects, GET /api/projects/<id>, and GET /api/ready-queue-watcher/status all expose settings + state.
        code_list, listed = self._req("GET", "/api/projects")
        self.assertEqual(code_list, 200)
        found = next(p for p in listed["projects"] if p["id"] == pid)
        self.assertIs(found["auto_drain_ready"], True)
        self.assertEqual(found["auto_drain_min_priority"], "p0_p1")
        self.assertEqual(found["auto_drain_cooldown_sec"], 3600)
        self.assertIsInstance(found.get("ready_queue_watcher"), dict)

        code_one, one = self._req("GET", f"/api/projects/{pid}")
        self.assertEqual(code_one, 200)
        self.assertIs(one["project"]["auto_drain_ready"], True)
        self.assertEqual(one["project"]["auto_drain_cooldown_sec"], 3600)

        code_st, status_data = self._req("GET", f"/api/ready-queue-watcher/status?project_id={pid}")
        self.assertEqual(code_st, 200)
        self.assertTrue(status_data["ok"])
        self.assertIn(pid, status_data["projects"])
        self.assertIs(status_data["projects"][pid]["auto_drain_ready"], True)
        self.assertEqual(status_data["projects"][pid]["auto_drain_min_priority"], "p0_p1")
        self.assertEqual(status_data["projects"][pid]["auto_drain_cooldown_sec"], 3600)

        # Watch-state fields are always present; timestamps are strictly ...Z when set.
        entry = status_data["projects"][pid]
        for field in ("last_wake_at", "next_eligible_at", "last_nudged_signature", "skip_reason", "wake_count"):
            self.assertIn(field, entry)
        self.assertIsInstance(entry["wake_count"], int)
        for field in ("last_wake_at", "next_eligible_at"):
            val = entry[field]
            if val is not None:
                self.assertRegex(val, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        # The slug filters the same project by id.
        code_st_slug, status_slug = self._req(
            "GET", f"/api/ready-queue-watcher/status?project_id={proj['slug']}"
        )
        self.assertEqual(code_st_slug, 200)
        self.assertEqual(list(status_slug["projects"].keys()), [pid])

    def test_bead_mutations_trigger_watcher_hook(self) -> None:
        code, created = self._req("POST", "/api/projects", {
            "name": "Alpha App",
            "root_cwd": str(self.repo_dir),
            "auto_drain_ready": True,
        })
        self.assertEqual(code, 201)
        pid = created["project"]["id"]

        reasons: list[tuple[str, str]] = []

        class _FakeBeadsClient:
            def __init__(self, *args, **kwargs):
                pass

            def create_bead(self, cwd, title, **kwargs):
                return {"ok": True, "bead": {"id": "aa-1", "title": title, "status": "open"}}

            def update_bead(self, cwd, bead_id, **kwargs):
                return {"ok": True, "bead": {"id": bead_id, "status": kwargs.get("status") or "open"}}

            def close_bead(self, cwd, bead_id, **kwargs):
                return {"ok": True, "bead": {"id": bead_id, "status": "closed"}}

        with (
            mock.patch.object(_beads_store, "BeadsClient", _FakeBeadsClient),
            mock.patch.object(
                _server,
                "_notify_ready_queue_watcher",
                side_effect=lambda project_id, *, reason="bead_event": reasons.append((project_id, reason)),
            ),
        ):
            c1, _ = self._req("POST", "/api/beads", {"project_id": pid, "title": "Task A"})
            self.assertEqual(c1, 201)
            c2, _ = self._req("PATCH", f"/api/beads/aa-1?project_id={pid}", {"status": "open"})
            self.assertEqual(c2, 200)
            c3, _ = self._req("POST", f"/api/beads/aa-1/close?project_id={pid}", {"reason": "done"})
            self.assertEqual(c3, 200)

        self.assertEqual(
            reasons,
            [
                (pid, "bead_created"),
                (pid, "bead_updated"),
                (pid, "bead_closed"),
            ],
        )

    def test_failed_bead_mutation_does_not_notify_watcher(self) -> None:
        code, created = self._req("POST", "/api/projects", {
            "name": "Alpha App",
            "root_cwd": str(self.repo_dir),
            "auto_drain_ready": True,
        })
        self.assertEqual(code, 201)
        pid = created["project"]["id"]
        notified: list[str] = []

        class _FailingBeadsClient:
            def __init__(self, *args, **kwargs):
                pass

            def create_bead(self, cwd, title, **kwargs):
                return {"ok": False, "code": "bd_error", "error": "bd daemon unavailable"}

            def update_bead(self, cwd, bead_id, **kwargs):
                return {"ok": False, "code": "bd_error", "error": "bd daemon unavailable"}

            def close_bead(self, cwd, bead_id, **kwargs):
                return {"ok": False, "code": "bd_error", "error": "bd daemon unavailable"}

        with (
            mock.patch.object(_beads_store, "BeadsClient", _FailingBeadsClient),
            mock.patch.object(
                _server,
                "_notify_ready_queue_watcher",
                side_effect=lambda project_id, *, reason="bead_event": notified.append(project_id),
            ),
        ):
            c1, _ = self._req("POST", "/api/beads", {"project_id": pid, "title": "Task A"})
            self.assertEqual(c1, 502)
            c2, _ = self._req("PATCH", f"/api/beads/aa-9?project_id={pid}", {"status": "in_progress"})
            self.assertEqual(c2, 502)

        self.assertEqual(notified, [])


# ---------------------------------------------------------------------------
# 3. Playwright Dark + Light Smoke & WCAG AA Contrast Test
# ---------------------------------------------------------------------------


_WCAG_CONTRAST_JS = """() => {
  const el = document.getElementById("projAutoWakeBadge");
  if (!el || !el.isConnected) return null;
  function parseRgb(str) {
    const m = String(str || "").match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
    if (!m) return [0, 0, 0, 0];
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  }
  function blend(fg, bg) {
    const a = fg[3];
    return [
      fg[0] * a + bg[0] * (1 - a),
      fg[1] * a + bg[1] * (1 - a),
      fg[2] * a + bg[2] * (1 - a),
      1
    ];
  }
  function effectiveBg(node) {
    const layers = [];
    let cur = node;
    while (cur && cur.nodeType === 1) {
      const bg = parseRgb(getComputedStyle(cur).backgroundColor);
      if (bg[3] > 0) layers.push(bg);
      cur = cur.parentElement;
    }
    let acc = [22, 19, 17, 1];
    if (document.documentElement.getAttribute("data-theme") === "light") acc = [244, 238, 227, 1];
    for (let i = layers.length - 1; i >= 0; i--) {
      acc = blend(layers[i], acc);
    }
    return acc;
  }
  function relLum(rgb) {
    const ch = [rgb[0], rgb[1], rgb[2]].map((v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
  }
  const style = getComputedStyle(el);
  if (!style.color || !style.backgroundColor) return null;
  const fg = parseRgb(style.color);
  const bg = effectiveBg(el);
  const l1 = relLum(blend(fg, bg));
  const l2 = relLum(bg);
  const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  return { ratio: Number(ratio.toFixed(2)), fg: style.color, bg: style.backgroundColor };
}"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestAutoWakePlaywrightUI(_HermeticWatcherHTTPMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls._browser.close()
        finally:
            cls._pw.stop()

    def setUp(self) -> None:
        self._setup_http()
        # Seed a project with a live Lead Alpha seat so the workspace loads cleanly.
        _write_json(
            self.runs_dir / "demo-lead.meta.json",
            {
                "run_id": "demo-lead",
                "label": "Torin Lead Alpha",
                "cwd": str(self.repo_dir),
                "model": "claude-opus",
                "role": "alpha",
                "status": "done",
                "started_at": "2026-12-20T18:00:00Z",
                "updated_at": "2026-12-20T18:01:00Z",
            },
        )
        code, created = self._req("POST", "/api/projects", {
            "name": "Alpha App",
            "root_cwd": str(self.repo_dir),
            "lead_alpha_handle": "torin",
            "lead_thread_id": "harness:demo-lead",
        })
        self.assertEqual(code, 201)
        self.proj_id = created["project"]["id"]

    def tearDown(self) -> None:
        self._teardown_http()

    def test_project_edit_modal_toggle_and_pack_bar_badge_dark_and_light(self) -> None:
        context = self._browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page_errors: list[str] = []
        console_errors: list[str] = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text)
            if msg.type == "error" and "favicon" not in msg.text.lower()
            else None,
        )

        try:
            page.goto(self.base_url + "/", wait_until="domcontentloaded")
            page.wait_for_function("() => window._m4Helpers && typeof window._m4Helpers.openProjectModal === 'function'")
            # Wait for the project rail tile to load from /api/projects, then select it.
            tile = page.locator(f'.rail-tile[data-rail-project="{self.proj_id}"]')
            tile.wait_for(state="visible", timeout=10000)
            tile.click()
            page.wait_for_selector("#projectPackBar", state="visible", timeout=10000)
            # Disabled by default: badge must not exist yet.
            self.assertEqual(page.locator("#projAutoWakeBadge").count(), 0)

            page.evaluate(
                "(pid) => fetch('/api/projects/' + encodeURIComponent(pid))"
                ".then(r => r.json())"
                ".then(d => window._m4Helpers.openProjectModal(d.project))",
                self.proj_id,
            )
            page.wait_for_selector("#projectModal.open", state="visible")

            # Verify defaults inside modal.
            self.assertFalse(page.locator("#pmAutoDrainReadyToggle").is_checked())
            self.assertEqual(page.locator("#pmAutoDrainMinPrioritySelect").input_value(), "all")
            self.assertEqual(page.locator("#pmAutoDrainCooldownInput").input_value(), "120")

            # Enable Auto-Wake, choose P0-P1 Only, set cooldown 90s, save.
            page.locator("#pmAutoDrainReadyToggle").check()
            page.locator("#pmAutoDrainMinPrioritySelect").select_option("p0_p1")
            page.locator("#pmAutoDrainCooldownInput").fill("90")
            page.locator("#saveProjectModalBtn").click()
            page.wait_for_selector("#projectModal.open", state="hidden")

            # Verify Pack Bar badge appeared with expected label & tooltip.
            badge = page.locator("#projAutoWakeBadge")
            badge.wait_for(state="visible")
            badge_text = badge.inner_text()
            self.assertIn("Auto-Wake ON", badge_text)
            self.assertTrue(
                any(label in badge_text for label in ("P0–P1", "P0-P1")),
                f"badge label missing the P0-P1 filter text: {badge_text!r}",
            )
            tooltip = badge.get_attribute("title") or ""
            self.assertIn("Filter:", tooltip)
            self.assertIn("Cooldown: 90s", tooltip)
            self.assertIn("Last wake:", tooltip)

            # Dark mode WCAG AA contrast >= 4.5 (query live DOM atomically to avoid innerHTML refresh races).
            page.wait_for_function(
                "() => { const el = document.getElementById('projAutoWakeBadge'); "
                "return Boolean(el && el.isConnected && getComputedStyle(el).color); }"
            )
            dark_metrics = page.evaluate(_WCAG_CONTRAST_JS)
            self.assertIsNotNone(dark_metrics)
            self.assertGreaterEqual(
                dark_metrics["ratio"],
                4.5,
                f"Dark mode Auto-Wake badge contrast below WCAG AA: {dark_metrics}",
            )

            # Switch to Light theme and wait for light-theme styles to apply before measuring contrast.
            page.evaluate(
                "() => { document.documentElement.setAttribute('data-theme', 'light'); "
                "document.documentElement.classList.add('theme-light'); "
                "document.body.classList.add('theme-light'); }"
            )
            page.wait_for_function(
                "(darkFg) => { const el = document.getElementById('projAutoWakeBadge'); "
                "if (!el || !el.isConnected) return false; "
                "const fg = getComputedStyle(el).color; "
                "return Boolean(fg && fg !== darkFg); }",
                arg=dark_metrics["fg"],
            )
            light_metrics = page.evaluate(_WCAG_CONTRAST_JS)
            self.assertIsNotNone(light_metrics)
            self.assertGreaterEqual(
                light_metrics["ratio"],
                4.5,
                f"Light mode Auto-Wake badge contrast below WCAG AA: {light_metrics}",
            )

            # Clicking the Pack Bar badge reopens Project Edit modal with persisted settings.
            badge.click()
            page.wait_for_selector("#projectModal.open", state="visible")
            self.assertTrue(page.locator("#pmAutoDrainReadyToggle").is_checked())
            self.assertEqual(page.locator("#pmAutoDrainMinPrioritySelect").input_value(), "p0_p1")
            self.assertEqual(page.locator("#pmAutoDrainCooldownInput").input_value(), "90")
            page.locator("#cancelProjectModalBtn").click()
            page.wait_for_selector("#projectModal.open", state="hidden")

            # Verify persistence on the backend via API.
            code, proj_res = self._req("GET", f"/api/projects/{self.proj_id}")
            self.assertEqual(code, 200)
            self.assertIs(proj_res["project"]["auto_drain_ready"], True)
            self.assertEqual(proj_res["project"]["auto_drain_min_priority"], "p0_p1")
            self.assertEqual(proj_res["project"]["auto_drain_cooldown_sec"], 90)

            self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
