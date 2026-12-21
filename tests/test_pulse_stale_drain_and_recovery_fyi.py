#!/usr/bin/env python3
"""Hermetic tests for wp-mr4: Pulse stale/cold session drain & Task Recovery FYI exclusion.

Covers:
1. ``server._is_session_active_for_restart`` / ``server._collect_active_restart_runs`` /
   ``restart_drain.collect_active_runs_snapshot`` excluding stale/cold ``antigravity:*``
   transcripts and cold ``is_warm=False`` / ``status_preview_kind="done"`` ``harness:*``
   sessions while still blocking on genuinely live warm turns, active provider runs,
   and live headless ``howl``/harness Pups with a live PID.
2. ``antigravity_store._build_session_dict`` reconciling abandoned >5m transcripts
   to ``"idle"`` while preserving fresh active transcripts as ``"running"``.
3. ``task_recovery.TaskRecoveryService`` & ``task_ledger.capture_bridge_message``
   excluding expired Pulse ``lock_drain`` / ``Pulse checkpoint`` notices and pure
   informational/cheer ``kind="fyi"`` memos while still auto-recovering real
   ``request``, ``bug_report`` (including bug reports about Pulse!), ``handoff``,
   and ``question`` Bridge memos.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()
import antigravity_store as _agy_store  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import server as _server  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import task_recovery as _task_recovery  # noqa: E402


class _FakeWarmPool:
    def __init__(self, entries: dict[str, dict]):
        self._entries = dict(entries)

    def info(self, sid: str):
        return self._entries.get(sid)

    def is_busy(self, sid: str) -> bool:
        entry = self._entries.get(sid)
        return bool(entry and entry.get("busy"))


class _EmptyBgTasks:
    def __init__(self, oneshot_ids=()):
        self._ids = list(oneshot_ids)

    def active_oneshot_ids(self):
        return list(self._ids)

    def get_task(self, tid, **_kwargs):
        return {"task": {"id": tid, "label": f"bg {tid}", "status": "running", "project_id": ""}}


class TestPulseStaleColdSessionDrain(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-mr4-drain-"))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._stack = []
        _restart_drain.reset_drain_state()

    def tearDown(self):
        for p in reversed(self._stack):
            p.stop()
        _restart_drain.reset_drain_state()
        try:
            import shutil
            shutil.rmtree(self.tmp, ignore_errors=True)
        except OSError:
            pass

    def _patch(self, target, attr, value):
        p = mock.patch.object(target, attr, value)
        p.start()
        self._stack.append(p)
        return p

    def test_antigravity_store_reconciles_stale_abandoned_transcript_to_idle(self):
        now = 1_800_000_000.0
        old_stat = SimpleNamespace(st_mtime=now - 7200.0, st_ctime=now - 7200.0)
        fresh_stat = SimpleNamespace(st_mtime=now - 10.0, st_ctime=now - 60.0)
        recent_open_stat = SimpleNamespace(st_mtime=now - 90.0, st_ctime=now - 120.0)

        base_summary = {
            "conv_id": "b8c160e4-d62a-48c7-8f49-7d94c4349a7b",
            "model": "antigravity-pro",
            "label": "Neon old session",
            "last_status": "RUNNING",
            "started_at": "2026-12-21T11:05:45Z",
            "updated_at": "2026-12-21T11:06:06Z",
            "cwd": str(self.tmp),
            "stats": {},
        }
        stale_entry = _agy_store._build_session_dict(base_summary, old_stat, now_ts=now)
        self.assertEqual(stale_entry["status"], "idle")

        recent_open_entry = _agy_store._build_session_dict(base_summary, recent_open_stat, now_ts=now)
        self.assertEqual(recent_open_entry["status"], "running")

        done_but_fresh = dict(base_summary, last_status="DONE")
        fresh_entry = _agy_store._build_session_dict(done_but_fresh, fresh_stat, now_ts=now)
        self.assertEqual(fresh_entry["status"], "running")

    def test_collect_active_restart_runs_excludes_stale_cold_keeps_live_turns(self):
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        now_ts = now_dt.timestamp()
        old_iso = (now_dt - datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_iso = (now_dt - datetime.timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Write a real meta.json for a live headless howl Pup (current PID alive, fresh)
        live_pup_id = "20261221-live-pup"
        (self.runs_dir / f"{live_pup_id}.meta.json").write_text(
            json.dumps({
                "run_id": live_pup_id,
                "status": "running",
                "pid": os.getpid(),
                "started_at": recent_iso,
                "updated_at": recent_iso,
                "cwd": str(self.tmp),
            }),
            encoding="utf-8",
        )
        (self.runs_dir / f"{live_pup_id}.events.jsonl").write_text("", encoding="utf-8")

        # Write a meta.json for a dead/post-reboot harness session (dead PID)
        dead_harness_id = "20261221-dead-pup"
        (self.runs_dir / f"{dead_harness_id}.meta.json").write_text(
            json.dumps({
                "run_id": dead_harness_id,
                "status": "running",
                "pid": 999999999,
                "started_at": old_iso,
                "updated_at": old_iso,
                "cwd": str(self.tmp),
            }),
            encoding="utf-8",
        )
        (self.runs_dir / f"{dead_harness_id}.events.jsonl").write_text("", encoding="utf-8")

        # Write a meta.json for a lingering Vela-like agy_cli session (live PID but done preview!)
        vela_id = "20261219-094602-bac8e7"
        (self.runs_dir / f"{vela_id}.meta.json").write_text(
            json.dumps({
                "run_id": vela_id,
                "status": "running",
                "pid": os.getpid(),
                "started_at": old_iso,
                "updated_at": old_iso,
                "cwd": str(self.tmp),
            }),
            encoding="utf-8",
        )
        (self.runs_dir / f"{vela_id}.events.jsonl").write_text("", encoding="utf-8")

        fake_sessions = [
            # Stale cold Antigravity IDE transcripts (must be excluded)
            {
                "id": "antigravity:b8c160e4-d62a-48c7-8f49-7d94c4349a7b",
                "source": "antigravity",
                "status": "running",
                "is_warm": False,
                "updated_at": old_iso,
                "status_preview_kind": "",
            },
            {
                "id": "antigravity:e646b89f-612b-4e89-af70-effd2deba1c0",
                "source": "antigravity",
                "status": "running",
                "is_warm": False,
                "updated_at": old_iso,
                "status_preview_kind": "",
            },
            # Cold Vela session with status_preview_kind="done" (must be excluded)
            {
                "id": f"harness:{vela_id}",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "updated_at": old_iso,
                "status_preview_kind": "done",
            },
            # Dead-PID cold harness session (must be excluded)
            {
                "id": f"harness:{dead_harness_id}",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "updated_at": old_iso,
                "status_preview_kind": "working",
            },
            # Idle warm session (must be excluded even if status lagged)
            {
                "id": "harness:warm-idle-1",
                "source": "harness",
                "status": "running",
                "is_warm": True,
                "updated_at": recent_iso,
            },
            # Archived session (must be excluded)
            {
                "id": "harness:archived-1",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "archived": True,
                "updated_at": recent_iso,
            },
            # Genuinely live warm turn (MUST be included)
            {
                "id": "harness:warm-busy-1",
                "source": "harness",
                "status": "running",
                "is_warm": True,
                "updated_at": recent_iso,
                "status_preview_kind": "working",
            },
            # Genuinely live in-process provider run (MUST be included)
            {
                "id": "harness:provider-live-1",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "updated_at": recent_iso,
                "status_preview_kind": "working",
            },
            # Genuinely live external headless howl Pup (is_warm=False, live PID, fresh) (MUST be included)
            {
                "id": f"harness:{live_pup_id}",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "updated_at": recent_iso,
                "status_preview_kind": "",
            },
        ]

        fake_warm = _FakeWarmPool({
            "harness:warm-idle-1": {"busy": False, "turns": 3},
            "harness:warm-busy-1": {"busy": True, "turns": 2},
        })

        self._patch(_server, "_all_runs_dirs", lambda: [self.runs_dir])
        self._patch(_server, "_list_sessions", lambda **_kw: list(fake_sessions))
        self._patch(_server, "_WARM_POOL", fake_warm)
        self._patch(_server, "_ACTIVE_PROVIDER_RUNS", {"harness:provider-live-1"})
        self._patch(_server, "_DISPATCHING_SESSIONS", set())
        self._patch(_server, "_get_bg_tasks", lambda: _EmptyBgTasks(["bg_oneshot_1"]))

        active_ids = _server._collect_active_restart_runs()
        self.assertEqual(
            set(active_ids),
            {
                "harness:warm-busy-1",
                "harness:provider-live-1",
                f"harness:{live_pup_id}",
                "bg_oneshot_1",
            },
        )

        # Verify restart_drain.collect_active_runs_snapshot agrees identically!
        snap = _restart_drain.collect_active_runs_snapshot(
            _server, use_cache=True, sessions=fake_sessions
        )
        self.assertEqual(snap["active_count"], 4)
        self.assertEqual(
            set(snap["active_run_ids"]),
            {
                "harness:warm-busy-1",
                "harness:provider-live-1",
                f"harness:{live_pup_id}",
                "bg_oneshot_1",
            },
        )

    def test_pulse_drain_snapshot_zero_when_only_three_stale_cold_sessions_present(self):
        """Reproduces Sara's 6:30 AM PT report: 2 old antigravity:* + 1 done Vela -> active_count=0."""
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        old_iso = (now_dt - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        older_iso = (now_dt - datetime.timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_only = [
            {
                "id": "antigravity:b8c160e4-d62a-48c7-8f49-7d94c4349a7b",
                "source": "antigravity",
                "status": "running",
                "is_warm": False,
                "updated_at": old_iso,
                "status_preview_kind": "",
            },
            {
                "id": "antigravity:e646b89f-612b-4e89-af70-effd2deba1c0",
                "source": "antigravity",
                "status": "running",
                "is_warm": False,
                "updated_at": older_iso,
                "status_preview_kind": "",
            },
            {
                "id": "harness:20261219-094602-bac8e7",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "updated_at": old_iso,
                "status_preview_kind": "done",
            },
        ]
        self._patch(_server, "_all_runs_dirs", lambda: [self.runs_dir])
        self._patch(_server, "_list_sessions", lambda **_kw: list(stale_only))
        self._patch(_server, "_WARM_POOL", _FakeWarmPool({}))
        self._patch(_server, "_ACTIVE_PROVIDER_RUNS", set())
        self._patch(_server, "_DISPATCHING_SESSIONS", set())
        self._patch(_server, "_get_bg_tasks", lambda: _EmptyBgTasks([]))

        self.assertEqual(_server._collect_active_restart_runs(), [])
        snap = _restart_drain.collect_active_runs_snapshot(_server, use_cache=True, sessions=stale_only)
        self.assertEqual(snap["active_count"], 0)
        self.assertEqual(snap["active_run_ids"], [])

    def test_live_pid_quiet_long_turn_and_fresh_turn_with_prior_done_preview_still_block(self):
        """M2 & M3 regression: live headless Pup quiet >900s or freshly woken with older done preview blocks drain."""
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        now_ts = now_dt.timestamp()
        quiet_iso = (now_dt - datetime.timedelta(seconds=2000)).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev_done_iso = (now_dt - datetime.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_turn_iso = (now_dt - datetime.timedelta(seconds=15)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # M2: Live headless Pup running a 2000s quiet build/test turn with live PID
        quiet_id = "20261221-quiet-long-pup"
        (self.runs_dir / f"{quiet_id}.meta.json").write_text(
            json.dumps({
                "run_id": quiet_id,
                "status": "running",
                "pid": os.getpid(),
                "started_at": quiet_iso,
                "updated_at": quiet_iso,
                "cwd": str(self.tmp),
            }),
            encoding="utf-8",
        )
        ev_quiet = self.runs_dir / f"{quiet_id}.events.jsonl"
        ev_quiet.write_text("", encoding="utf-8")
        os.utime(ev_quiet, (now_ts - 2000, now_ts - 2000))

        # M3a: Live headless worker freshly started a new turn while carrying older "done" preview
        woken_id = "20261221-woken-worker"
        (self.runs_dir / f"{woken_id}.meta.json").write_text(
            json.dumps({
                "run_id": woken_id,
                "status": "running",
                "pid": os.getpid(),
                "started_at": prev_done_iso,
                "turn_started_at": fresh_turn_iso,
                "updated_at": fresh_turn_iso,
                "cwd": str(self.tmp),
            }),
            encoding="utf-8",
        )
        (self.runs_dir / f"{woken_id}.events.jsonl").write_text("", encoding="utf-8")

        # M3b: Lingering worker whose "done" preview was updated AFTER turn_started_at -> excluded
        lingering_id = "20261221-lingering-done"
        (self.runs_dir / f"{lingering_id}.meta.json").write_text(
            json.dumps({
                "run_id": lingering_id,
                "status": "running",
                "pid": os.getpid(),
                "started_at": prev_done_iso,
                "turn_started_at": prev_done_iso,
                "updated_at": prev_done_iso,
                "cwd": str(self.tmp),
            }),
            encoding="utf-8",
        )
        (self.runs_dir / f"{lingering_id}.events.jsonl").write_text("", encoding="utf-8")

        sessions = [
            {
                "id": f"harness:{quiet_id}",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "updated_at": quiet_iso,
                "status_preview_kind": "working",
            },
            {
                "id": f"harness:{woken_id}",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "turn_started_at": fresh_turn_iso,
                "updated_at": fresh_turn_iso,
                "status_preview_kind": "done",
                "status_preview_updated_at": prev_done_iso,
            },
            {
                "id": f"harness:{lingering_id}",
                "source": "harness",
                "status": "running",
                "is_warm": False,
                "turn_started_at": prev_done_iso,
                "updated_at": prev_done_iso,
                "status_preview_kind": "done",
                "status_preview_updated_at": fresh_turn_iso,
            },
        ]

        self._patch(_server, "_all_runs_dirs", lambda: [self.runs_dir])
        self._patch(_server, "_list_sessions", lambda **_kw: list(sessions))
        self._patch(_server, "_WARM_POOL", _FakeWarmPool({}))
        self._patch(_server, "_ACTIVE_PROVIDER_RUNS", set())
        self._patch(_server, "_DISPATCHING_SESSIONS", set())
        self._patch(_server, "_get_bg_tasks", lambda: _EmptyBgTasks([]))

        active = set(_server._collect_active_restart_runs())
        self.assertEqual(active, {f"harness:{quiet_id}", f"harness:{woken_id}"})


class TestTaskRecoveryPulseAndFyiExclusion(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-mr4-rec-"))
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.intake_path = self.tmp / "task-intake.jsonl"
        self.drops_path = self.tmp / "task-drops-ledger.jsonl"
        self.summary_path = self.tmp / "task-drops-summary.json"
        self.config_path = self.tmp / "task-recovery-config.json"
        self.ledger_path = self.tmp / "task-ledger.jsonl"
        self.now_dt = datetime.datetime(2026, 12, 21, 14, 0, 0, tzinfo=datetime.timezone.utc)
        self.created_beads: list[dict] = []

    def tearDown(self):
        try:
            import shutil
            shutil.rmtree(self.tmp, ignore_errors=True)
        except OSError:
            pass

    def _fake_create_bead(self, cwd, title, **kwargs):
        bid = f"wp-auto{len(self.created_beads) + 1:02d}"
        rec = {"id": bid, "cwd": cwd, "title": title, **kwargs}
        self.created_beads.append(rec)
        return {"ok": True, "id": bid, "bead": rec}

    def test_capture_bridge_message_skips_pulse_notices_and_cheer_fyis(self):
        # 1. Operational Pulse lock_drain FYI -> must NOT be captured
        res_pulse_fyi = _task_ledger.capture_bridge_message(
            {
                "id": "brg_pulse_330",
                "mode": "inbox",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "3:30 AM PT Pulse lock_drain active (grace 3:33 AM PT)",
                "body": "WolfeDen entered 3:30 AM PT Pulse lock_drain. Let in-flight reviewers finish cleanly.",
            },
            path=self.ledger_path,
        )
        self.assertIsNone(res_pulse_fyi)

        # 2. Pure cheer FYI -> must NOT be captured
        res_cheer = _task_ledger.capture_bridge_message(
            {
                "id": "brg_cheer_1",
                "mode": "inbox",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Great work tonight!",
                "body": "You crushed it today! Great work out there!",
            },
            path=self.ledger_path,
        )
        self.assertIsNone(res_cheer)

        # 3. Operational Pulse notice even if sent as handoff -> must NOT be captured
        res_pulse_handoff = _task_ledger.capture_bridge_message(
            {
                "id": "brg_pulse_handoff",
                "mode": "dispatch",
                "kind": "handoff",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Graceful Server Restart Requested (2 active runs)",
                "body": "WolfeDen has entered graceful restart drain mode.",
            },
            path=self.ledger_path,
        )
        self.assertIsNone(res_pulse_handoff)

        # 4. Real bug_report about Pulse -> MUST be captured
        res_bug = _task_ledger.capture_bridge_message(
            {
                "id": "brg_pulse_bug",
                "mode": "inbox",
                "kind": "bug_report",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Pulse lock_drain hygiene: stale cold sessions keep active_count>0",
                "body": "Stale sessions keep active_count=3 after restart.",
            },
            path=self.ledger_path,
        )
        self.assertIsNotNone(res_bug)
        self.assertEqual(res_bug["meta"].get("bridge_kind"), "bug_report")

        # 5. Explicit work-requesting non-Pulse FYIs -> captured (M4 plain-English asks)
        res_action_fyi = _task_ledger.capture_bridge_message(
            {
                "id": "brg_action_fyi",
                "mode": "inbox",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Staging deploy failed",
                "body": "The build is broken, fix it when you get a chance.",
            },
            path=self.ledger_path,
        )
        self.assertIsNotNone(res_action_fyi)

        res_needs_fixing = _task_ledger.capture_bridge_message(
            {
                "id": "brg_needs_fixing_fyi",
                "mode": "inbox",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Cache invalidation",
                "body": "Heads up: this needs fixing before v1.4.",
            },
            path=self.ledger_path,
        )
        self.assertIsNotNone(res_needs_fixing)

        # M4 false-positive guard: "mastodon" must NOT match "todo"
        res_mastodon = _task_ledger.capture_bridge_message(
            {
                "id": "brg_mastodon_fyi",
                "mode": "inbox",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Great post on mastodon!",
                "body": "Just sharing a nice community shoutout on mastodon.",
            },
            path=self.ledger_path,
        )
        self.assertIsNone(res_mastodon)

        # M1 regression: real Pulse bug_report / question memos MUST NOT be dropped
        self.assertFalse(
            _task_ledger.is_excluded_bridge_message(
                "bug_report", "Pulse lock_drain active for 20 minutes", "Stuck drain"
            )
        )
        self.assertFalse(
            _task_ledger.is_excluded_bridge_message(
                "question", "Pulse checkpoint restart loop", "Why did it retry twice?"
            )
        )
        self.assertFalse(
            _task_ledger.is_excluded_bridge_message(
                "request", "Pulse lock_drain hygiene: stale cold sessions keep active_count>0", ""
            )
        )

    def test_scan_skips_pulse_lock_drain_and_cheer_fyis_but_recovers_real_work(self):
        # Seed pre-existing legacy task-ledger.jsonl commitments (exactly like wp-ed7/wp-0f8/wp-484/wp-004!)
        # representing Bridge FYIs that were captured before capture_bridge_message filtered them.
        _task_ledger.record_commitment(
            title="3:30 AM PT Pulse lock_drain active (grace 3:33 AM PT)",
            kind="bridge_memo",
            summary="WolfeDen entered 3:30 AM PT Pulse lock_drain. Hold new spawns.",
            project_id="proj_1",
            thread_id="harness:alpha-1",
            source_id="brg_pulse_330",
            bridge_id="brg_pulse_330",
            meta={"from_alpha_handle": "sara"},
            path=self.ledger_path,
        )
        _task_ledger.record_commitment(
            title="4:00 AM PT Pulse lock_drain active (grace 4:03 AM PT)",
            kind="bridge_memo",
            summary="WolfeDen entered 4:00 AM PT Pulse lock_drain.",
            project_id="proj_1",
            thread_id="harness:alpha-1",
            source_id="brg_pulse_400",
            bridge_id="brg_pulse_400",
            meta={"from_alpha_handle": "sara"},
            path=self.ledger_path,
        )
        _task_ledger.record_commitment(
            title="Great work tonight!",
            kind="bridge_memo",
            summary="Awesome shipping today!",
            project_id="proj_1",
            thread_id="harness:alpha-1",
            source_id="brg_cheer_1",
            bridge_id="brg_cheer_1",
            meta={"from_alpha_handle": "human"},
            path=self.ledger_path,
        )

        # Backdate those commitment records so they are well past min_drop_age_minutes
        raw_lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        aged = []
        for ln in raw_lines:
            obj = json.loads(ln)
            obj["created_at"] = "2026-12-21T11:30:00Z"
            obj["updated_at"] = "2026-12-21T11:30:00Z"
            aged.append(json.dumps(obj, separators=(",", ":")))
        self.ledger_path.write_text("\n".join(aged) + "\n", encoding="utf-8")

        bridge_entries = [
            # Expired Pulse lock_drain FYI (must be skipped in Stage 1 AND Stage 2)
            {
                "id": "brg_pulse_330",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "3:30 AM PT Pulse lock_drain active (grace 3:33 AM PT)",
                "body": "WolfeDen entered 3:30 AM PT Pulse lock_drain. Please wrap WIP.",
                "created_at": "2026-12-21T11:30:44Z",
                "status": "unread",
            },
            # Note: brg_pulse_400 intentionally omitted from bridge_entries to simulate
            # bridge-log rollover — Stage 2 must still filter it by Pulse notice subject!
            # Pure cheer FYI (must be skipped in Stage 1 AND Stage 2)
            {
                "id": "brg_cheer_1",
                "kind": "fyi",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Great work tonight!",
                "body": "Awesome shipping today!",
                "created_at": "2026-12-21T11:24:29Z",
                "status": "unread",
            },
            # Operational Pulse checkpoint notice even with kind="handoff" (must be skipped)
            {
                "id": "brg_pulse_ckpt",
                "kind": "handoff",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "6:30 AM PT Pulse checkpoint complete",
                "body": "Live on latest HEAD.",
                "created_at": "2026-12-21T11:35:00Z",
                "status": "unread",
            },
            # Real unfiled bug_report ABOUT Pulse lock_drain (MUST be recovered!)
            {
                "id": "brg_real_bug",
                "kind": "bug_report",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Pulse lock_drain hygiene: stale cold sessions keep active_count>0",
                "body": "Fix _collect_active_restart_runs() counting stale cold sessions.",
                "created_at": "2026-12-21T12:00:00Z",
                "status": "unread",
            },
            # Real unfiled request (MUST be recovered!)
            {
                "id": "brg_real_req",
                "kind": "request",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Add dark-mode chart tooltips",
                "body": "Please add tooltips to scaling charts.",
                "created_at": "2026-12-21T12:05:00Z",
                "status": "unread",
            },
            # Real unfiled handoff (MUST be recovered!)
            {
                "id": "brg_real_handoff",
                "kind": "handoff",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Cut v1.4.0 release branch",
                "body": "Take over final changelog verification and tag.",
                "created_at": "2026-12-21T12:10:00Z",
                "status": "unread",
            },
            # Real unfiled question (MUST be recovered!)
            {
                "id": "brg_real_q",
                "kind": "question",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Should Basalt spillover default to Helium?",
                "body": "Confirm policy before merging fleet planner change.",
                "created_at": "2026-12-21T12:15:00Z",
                "status": "unread",
            },
        ]

        svc = _task_recovery.TaskRecoveryService(
            intake_path=self.intake_path,
            drops_ledger_path=self.drops_path,
            drops_summary_path=self.summary_path,
            config_path=self.config_path,
            task_ledger_path=self.ledger_path,
            projects_lister=lambda: [
                {"id": "proj_1", "slug": "wolfepack", "name": "WolfePack", "root_cwd": str(self.repo_dir)}
            ],
            bridge_log_lister=lambda **_kw: list(bridge_entries),
            bridge_inbox_lister=lambda _pid, **_kw: list(bridge_entries),
            sessions_lister=lambda: [{"id": "harness:alpha-1", "status": "idle", "shift_number": 1}],
            archived_ids_getter=set,
            beads_lister=lambda _cwd: [],
            bead_creator=self._fake_create_bead,
            now_fn=lambda: self.now_dt,
        )

        result = svc.run_scan(dry_run=False, trigger="test")
        self.assertTrue(result["ok"])

        filed_keys = {item["dedup_key"] for item in result["auto_filed"]}
        self.assertEqual(
            filed_keys,
            {
                "bridge:brg_real_bug",
                "bridge:brg_real_req",
                "bridge:brg_real_handoff",
                "bridge:brg_real_q",
            },
        )
        filed_titles = " | ".join(item["title"] for item in result["auto_filed"])
        self.assertNotIn("3:30 AM PT Pulse lock_drain", filed_titles)
        self.assertNotIn("4:00 AM PT Pulse lock_drain", filed_titles)
        self.assertNotIn("Great work tonight", filed_titles)
        self.assertNotIn("Pulse checkpoint complete", filed_titles)


if __name__ == "__main__":
    unittest.main()
