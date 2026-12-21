#!/usr/bin/env python3
"""Comprehensive hermetic verification suite for Task Recovery Watchdog (wp-ynv.2).

Covers:
1. Test sandbox isolation (never touches live ~/.wolfepack or ~/.claude state).
2. Day-0 backward schema compatibility (task-drops-ledger.jsonl + summary KPIs + per-shift attribution).
3. Bridge reply Bead ID extraction, grace-window active_at_risk tracking, noise/dismissed filtering, and reconciliation.
4. Idempotent [Auto-Recovered] Bead auto-filing (zero duplicates across repeated scans & pre-existing Bead dedup).
5. dry_run=True (zero disk writes, zero Bead mutations) vs dry_run=False (atomic persistence).
6. Orphaned pending decision cards & post-rotation hook (idempotent resurfacing + source_shift attribution + fail-open).
7. Built-in 15-min zero-token CRON (`builtin-task-recovery`) with `skipped_zero_token` ("Clean (0 tokens)"),
   sidecar diagnostic run logs, slim `/api/schedules` payloads, and 0 LLM tokens spent.
8. REST APIs (`GET /api/task-recovery/status`, `GET /api/tasks/drops`, `POST /api/task-recovery/scan`,
   `POST /api/tasks/drops/scan`, `PATCH /api/task-recovery/config`), validation/DEMO_MODE guards,
   and `GET /api/cockpit/health` `task_recovery`/`task_drops` counters & unrecovered alerts.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import shutil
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

from tests._isolation import (  # noqa: E402
    install_test_sandbox,
    is_under_live_home_state,
    reset_server_caches,
)

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import projects as _projects  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _srv  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import task_recovery as _tr  # noqa: E402
import thread_rotation as _rot  # noqa: E402

_ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    path.write_text(text, encoding="utf-8", newline="\n")


class _IsolatedRecoveryMixin:
    """Per-test temp directory and full env + singleton isolation."""

    def _setup_recovery_env(self) -> None:
        self._tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-task-recovery-")).resolve()
        self.addCleanup(shutil.rmtree, str(self._tmp), ignore_errors=True)

        self.intake_path = self._tmp / "task-intake.jsonl"
        self.drops_ledger_path = self._tmp / "task-drops-ledger.jsonl"
        self.drops_summary_path = self._tmp / "task-drops-summary.json"
        self.recovery_config_path = self._tmp / "task-recovery-config.json"
        self.task_ledger_path = self._tmp / "task-ledger.jsonl"
        self.schedules_path = self._tmp / "schedules.json"
        self.schedule_logs_dir = self._tmp / "schedule-logs"
        self.projects_dir = self._tmp / "projects"
        self.bridge_log_path = self._tmp / "bridge-log.jsonl"
        self.proj_root = self._tmp / "demo-repo"
        self.proj_root.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)

        env_updates = {
            "WOLFEPACK_TASK_INTAKE_PATH": str(self.intake_path),
            "WOLFEPACK_TASK_DROPS_LEDGER_PATH": str(self.drops_ledger_path),
            "WOLFEPACK_TASK_DROPS_SUMMARY_PATH": str(self.drops_summary_path),
            "WOLFEPACK_TASK_RECOVERY_CONFIG_PATH": str(self.recovery_config_path),
            "WOLFEPACK_TASK_LEDGER_PATH": str(self.task_ledger_path),
            "WOLFEPACK_SCHEDULES_FILE": str(self.schedules_path),
            "WOLFEPACK_SCHEDULE_LOGS_DIR": str(self.schedule_logs_dir),
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
        }
        self._env_backup = {k: os.environ.get(k) for k in env_updates}
        os.environ.update(env_updates)

        def _restore_env() -> None:
            for k, old in self._env_backup.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old
            _tr._reset_task_recovery_state()
            reset_server_caches()

        self.addCleanup(_restore_env)
        self.addCleanup(setattr, _srv, "_CRON_SCHEDULER", getattr(_srv, "_CRON_SCHEDULER", None))
        self.addCleanup(setattr, _srv, "DEMO_MODE", getattr(_srv, "DEMO_MODE", False))
        _srv.DEMO_MODE = False
        _srv._CRON_SCHEDULER = None
        _tr._reset_task_recovery_state()
        reset_server_caches()

    def _make_service(self, **kwargs) -> _tr.TaskRecoveryService:
        defaults = {
            "intake_path": self.intake_path,
            "drops_ledger_path": self.drops_ledger_path,
            "drops_summary_path": self.drops_summary_path,
            "config_path": self.recovery_config_path,
            "task_ledger_path": self.task_ledger_path,
            "projects_lister": lambda: [
                {
                    "id": "proj_1",
                    "slug": "wolfepack",
                    "name": "WolfePack",
                    "status": "active",
                    "root_cwd": str(self.proj_root),
                }
            ],
            "bridge_log_lister": lambda limit=250: [],
            "bridge_inbox_lister": lambda pid, status="all", limit=200: [],
            "sessions_lister": lambda: [],
            "archived_ids_getter": lambda: set(),
            "beads_lister": lambda cwd: [],
        }
        defaults.update(kwargs)
        return _tr.TaskRecoveryService(**defaults)


class TestTaskRecoveryCore(_IsolatedRecoveryMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_recovery_env()

    def test_sandbox_isolation_never_touches_live_home(self) -> None:
        saved = {}
        keys = (
            _tr.INTAKE_PATH_ENV,
            _tr.DROPS_LEDGER_PATH_ENV,
            _tr.DROPS_SUMMARY_PATH_ENV,
            _tr.RECOVERY_CONFIG_PATH_ENV,
        )
        for k in keys:
            saved[k] = os.environ.pop(k, None)
        try:
            for resolver in (
                _tr.resolve_intake_path,
                _tr.resolve_drops_ledger_path,
                _tr.resolve_drops_summary_path,
                _tr.resolve_recovery_config_path,
            ):
                resolved = resolver()
                self.assertFalse(
                    is_under_live_home_state(resolved),
                    f"Sandbox path leaked into live home state: {resolved}",
                )
        finally:
            for k, val in saved.items():
                if val is not None:
                    os.environ[k] = val

    def test_day0_schema_backward_compatibility_and_summary_kpis(self) -> None:
        now = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        seeded = [
            {
                "id": "drop-20261220-01",
                "dedup_key": "shift12:four-page-nav-visual-inbox",
                "detected_at": "2026-12-19T22:14:00Z",
                "origin_at": "2026-12-19T09:27:47Z",
                "recovered_at": "2026-12-19T22:27:22Z",
                "project_slug": "wolfepack",
                "source_thread_id": "harness:20261219-092746-f59d33",
                "source_shift": 12,
                "drop_cause": "compaction_truncation",
                "summary": "4-Page Top-Level Shell",
                "status": "recovered",
                "recovery_mode": "manual",
                "recovered_bead_id": "wp-dop",
                "bridge_id": "brg_977c039a36",
                "latency_min": 779.6,
                "legacy_note": "keep-me-verbatim",
            },
            {
                "id": "drop-20261220-02",
                "dedup_key": "shift17:benchmark-case-study",
                "detected_at": "2026-12-21T03:38:00Z",
                "origin_at": "2026-12-20T22:18:52Z",
                "recovered_at": "2026-12-21T03:40:51Z",
                "project_slug": "wolfepack",
                "source_thread_id": "harness:20261220-151932-a1fcbc",
                "source_shift": 17,
                "drop_cause": "scope_pivot_unbeaded",
                "summary": "Local Model Benchmark Case Study",
                "status": "recovered",
                "recovery_mode": "auto",
                "recovered_bead_id": "wp-643.7",
                "bridge_id": "brg_c0d65d582b",
                "latency_min": 320.0,
            },
            {
                "id": "drop-20261221-03",
                "dedup_key": "shift18:open-unfiled-followup",
                "detected_at": "2026-12-21T10:00:00Z",
                "origin_at": "2026-12-21T09:30:00Z",
                "recovered_at": None,
                "project_slug": "wolfepack",
                "source_thread_id": "harness:20261221-090000-aa1122",
                "source_shift": 18,
                "drop_cause": "shift_rotation",
                "summary": "Follow-up task awaiting recovery",
                "status": "open",
                "recovery_mode": "auto",
                "recovered_bead_id": None,
                "bridge_id": "",
                "latency_min": None,
            },
        ]
        _write_jsonl(self.drops_ledger_path, seeded)

        svc = self._make_service(now_fn=lambda: now)
        res = svc.run_scan(dry_run=True, now=now)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["llm_tokens_used"], 0)
        self.assertFalse(res["clean"])

        summary = res["summary"]
        self.assertRegex(summary["last_scan_at"], _ISO_UTC_Z_RE)
        self.assertEqual(summary["dropped_total"], 3)
        self.assertEqual(summary["dropped_tasks_total"], 3)
        self.assertEqual(summary["dropped_24h"], 2)
        self.assertEqual(summary["recovered_total"], 2)
        self.assertEqual(summary["recovered_tasks_total"], 2)
        self.assertEqual(summary["recovered_auto"], 1)
        self.assertEqual(summary["auto_recovered_count"], 1)
        self.assertEqual(summary["recovering_count"], 0)
        self.assertEqual(summary["unrecovered"], 1)
        self.assertEqual(summary["unrecovered_count"], 1)
        self.assertGreaterEqual(summary["active_at_risk_count"], 1)
        self.assertEqual(summary["recovery_rate_pct"], 66.7)
        self.assertAlmostEqual(summary["mean_recovery_min"], 549.8, places=1)
        self.assertAlmostEqual(summary["zero_drop_streak_hours"], 2.5, places=1)
        self.assertEqual(len(summary["open_drops"]), 1)
        self.assertIn("orphaned_cards", summary)
        self.assertIn("orphaned_cards_count", summary)
        self.assertIn("intake_count", summary)

        # Per-shift attribution
        per_shift = summary["per_shift"]
        self.assertIn("shift-12", per_shift)
        self.assertIn("shift-17", per_shift)
        self.assertIn("shift-18", per_shift)
        self.assertEqual(per_shift["shift-18"]["unrecovered"], 1)
        self.assertEqual(per_shift["shift-17"]["auto_recovered"], 1)
        shifts_order = [entry["shift"] for entry in summary["shift_attribution"]]
        self.assertEqual(shifts_order, [18, 17, 12])

        # Reloading live with auto_file_beads=False preserves legacy_note verbatim
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)
        svc.run_scan(dry_run=False, now=now)
        reloaded = _tr.load_drops_ledger(self.drops_ledger_path)
        self.assertEqual(len(reloaded), 3)
        by_id = {r["id"]: r for r in reloaded}
        self.assertEqual(by_id["drop-20261220-01"]["legacy_note"], "keep-me-verbatim")

    def test_bridge_reply_bead_id_extraction_and_reconciliation(self) -> None:
        now = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)

        bridge_log: list[dict] = [
            {
                "id": "brg_old_work",
                "kind": "request",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:alpha-1",
                "subject": "Investigate cache eviction stall",
                "body": "Please file a task for the cache eviction stall.",
                "created_at": "2026-12-21T11:20:00Z",
                "status": "unread",
            },
            {
                "id": "brg_fresh_work",
                "kind": "handoff",
                "to_project_id": "proj_1",
                "subject": "Fresh handoff in grace window",
                "body": "Just arrived 5 minutes ago.",
                "created_at": "2026-12-21T11:55:00Z",
                "status": "unread",
            },
            {
                "id": "brg_dismissed",
                "kind": "bug_report",
                "to_project_id": "proj_1",
                "subject": "Old dismissed bug",
                "body": "Dismissed already.",
                "created_at": "2026-12-21T10:00:00Z",
                "status": "dismissed",
            },
            {
                "id": "brg_noise_pulse",
                "kind": "request",
                "to_project_id": "proj_1",
                "subject": "Pulse 4:00 AM lock_drain active",
                "body": "Routine Pulse checkpoint.",
                "created_at": "2026-12-21T10:00:00Z",
                "status": "unread",
            },
        ]

        svc = self._make_service(
            bridge_log_lister=lambda limit=250: list(bridge_log),
            now_fn=lambda: now,
        )

        res1 = svc.run_scan(dry_run=False, now=now)
        self.assertTrue(res1["ok"])
        self.assertEqual(len(res1["newly_detected"]), 1)
        self.assertEqual(res1["newly_detected"][0]["bridge_id"], "brg_old_work")
        self.assertEqual(res1["newly_detected"][0]["drop_cause"], "bridge_unfiled")
        self.assertEqual(res1["summary"]["unrecovered"], 1)
        # Fresh memo is tracked in active_at_risk_count (1 open drop + 1 in-grace = 2)
        self.assertEqual(res1["summary"]["active_at_risk_count"], 2)
        intake = _tr.load_intake(self.intake_path)
        intake_keys = {r["dedup_key"]: r for r in intake}
        self.assertIn("bridge:brg_fresh_work", intake_keys)
        self.assertEqual(intake_keys["bridge:brg_fresh_work"]["status"], "tracked")
        self.assertNotIn("bridge:brg_dismissed", intake_keys)
        self.assertNotIn("bridge:brg_noise_pulse", intake_keys)

        # Now a Bridge reply arrives with a canonical Bead ID
        bridge_log.append({
            "id": "brg_old_work",
            "to_project_id": "proj_1",
            "status": "replied",
            "reply": "Acknowledged and filed as wp-abc.42",
            "ts": "2026-12-21T12:05:00Z",
        })
        now2 = now + datetime.timedelta(minutes=5)
        res2 = svc.run_scan(dry_run=False, now=now2)
        self.assertTrue(res2["ok"])
        self.assertEqual(len(res2["reconciled"]), 1)
        self.assertEqual(res2["summary"]["unrecovered"], 0)
        self.assertEqual(res2["summary"]["recovery_rate_pct"], 100.0)

        rows = _tr.load_drops_ledger(self.drops_ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "recovered")
        self.assertEqual(rows[0]["recovered_bead_id"], "wp-abc.42")
        self.assertRegex(rows[0]["recovered_at"], _ISO_UTC_Z_RE)
        self.assertAlmostEqual(rows[0]["latency_min"], 45.0, places=1)

    def test_idempotent_auto_recovered_bead_filing_zero_duplicates(self) -> None:
        now = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        created_beads: list[dict] = []

        def fake_create_bead(cwd, title, *, description="", priority=2, labels=None, issue_type="task"):
            bid = f"wp-auto.{len(created_beads) + 1}"
            bead = {
                "id": bid,
                "cwd": cwd,
                "title": title,
                "description": description,
                "priority": priority,
                "labels": list(labels or []),
                "issue_type": issue_type,
                "status": "open",
            }
            created_beads.append(bead)
            return {"ok": True, "bead": bead}

        bridge_log = [
            {
                "id": "brg_drop_once",
                "kind": "bug_report",
                "to_project_id": "proj_1",
                "to_thread_id": "harness:shift9-alpha",
                "subject": "Fix stale sidebar badge count",
                "body": "Unread badge does not reset after clear.",
                "created_at": "2026-12-21T11:00:00Z",
                "status": "unread",
            }
        ]

        svc = self._make_service(
            bridge_log_lister=lambda limit=250: list(bridge_log),
            beads_lister=lambda cwd: list(created_beads),
            bead_creator=fake_create_bead,
            now_fn=lambda: now,
        )

        # Run live scan 3 times consecutively -> MUST create exactly 1 Bead!
        r1 = svc.run_scan(dry_run=False, now=now)
        r2 = svc.run_scan(dry_run=False, now=now + datetime.timedelta(minutes=15))
        r3 = svc.run_scan(dry_run=False, now=now + datetime.timedelta(minutes=30))

        self.assertEqual(len(created_beads), 1)
        self.assertEqual(len(r1["auto_filed"]), 1)
        self.assertEqual(len(r2["auto_filed"]), 0)
        self.assertEqual(len(r3["auto_filed"]), 0)
        self.assertTrue(r2["clean"])
        self.assertTrue(r3["clean"])

        bead = created_beads[0]
        self.assertTrue(bead["title"].startswith("[Auto-Recovered]"))
        self.assertIn("auto-recovered", bead["labels"])
        self.assertIn("[recovery-key:", bead["description"])

        rows = _tr.load_drops_ledger(self.drops_ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "recovered")
        self.assertEqual(rows[0]["recovery_mode"], "auto")
        self.assertEqual(rows[0]["recovered_bead_id"], "wp-auto.1")

        # Even if the drop ledger row is reset to open, existing Bead [recovery-key:<fp>] prevents duplication!
        rows[0]["status"] = "open"
        rows[0]["recovered_bead_id"] = None
        rows[0]["recovered_at"] = None
        _tr.save_drops_ledger(rows, self.drops_ledger_path)

        r4 = svc.run_scan(dry_run=False, now=now + datetime.timedelta(minutes=45))
        self.assertEqual(len(created_beads), 1, "Must link existing Bead instead of duplicating")
        self.assertEqual(len(r4["auto_filed"]), 1)
        self.assertEqual(r4["auto_filed"][0]["mode"], "linked_existing")
        self.assertEqual(r4["auto_filed"][0]["bead_id"], "wp-auto.1")

    def test_dry_run_makes_zero_disk_writes_vs_live_persists(self) -> None:
        now = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        created: list[dict] = []

        def fake_create_bead(cwd, title, **kwargs):
            bid = f"wp-dry.{len(created) + 1}"
            bead = {"id": bid, "title": title, **kwargs}
            created.append(bead)
            return {"ok": True, "bead": bead}

        bridge_log = [
            {
                "id": "brg_dry_test",
                "kind": "request",
                "to_project_id": "proj_1",
                "subject": "Dry run detection check",
                "body": "Ensure dry_run never writes files.",
                "created_at": "2026-12-21T11:00:00Z",
                "status": "unread",
            }
        ]
        svc = self._make_service(
            bridge_log_lister=lambda limit=250: list(bridge_log),
            beads_lister=lambda cwd: list(created),
            bead_creator=fake_create_bead,
            now_fn=lambda: now,
        )

        self.assertFalse(self.intake_path.exists())
        self.assertFalse(self.drops_ledger_path.exists())
        self.assertFalse(self.drops_summary_path.exists())

        res_dry = svc.run_scan(dry_run=True, now=now)
        self.assertTrue(res_dry["ok"])
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(len(res_dry["would_auto_file"]), 1)
        self.assertEqual(len(res_dry["auto_filed"]), 0)
        self.assertEqual(len(created), 0)
        self.assertFalse(self.intake_path.exists())
        self.assertFalse(self.drops_ledger_path.exists())
        self.assertFalse(self.drops_summary_path.exists())

        res_live = svc.run_scan(dry_run=False, now=now)
        self.assertTrue(res_live["ok"])
        self.assertFalse(res_live["dry_run"])
        self.assertEqual(len(res_live["auto_filed"]), 1)
        self.assertEqual(len(created), 1)
        self.assertTrue(self.intake_path.is_file())
        self.assertTrue(self.drops_ledger_path.is_file())
        self.assertTrue(self.drops_summary_path.is_file())
        self.assertNotIn(b"\r", self.drops_ledger_path.read_bytes())
        self.assertNotIn(b"\r", self.drops_summary_path.read_bytes())

    def test_orphaned_decision_cards_and_post_rotation_hook(self) -> None:
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)

        old_tid = "harness:shift5-old"
        new_tid = "harness:shift6-new"
        card_rec = _task_ledger.record_commitment(
            title="Approve model routing fallback?",
            kind="decision_card",
            summary="Choose primary fallback chain.",
            project_id="proj_1",
            thread_id=old_tid,
            card_key="card_route_fallback",
            path=self.task_ledger_path,
        )
        cmt_rec = _task_ledger.record_commitment(
            title="Follow up on benchmark chart polish",
            kind="commitment",
            summary="Promised chart legend tweak.",
            project_id="proj_1",
            thread_id=old_tid,
            path=self.task_ledger_path,
        )

        published_sse: list[tuple[str, dict]] = []

        class _FakeHub:
            def publish(self, evt, payload):
                published_sse.append((evt, payload))

        class _FakeSrv:
            _SIDEBAR_SSE_HUB = _FakeHub()

            def _list_sessions(self):
                return [
                    {"id": old_tid, "shift_number": 5, "rotated_to": new_tid, "status": "done"},
                    {"id": new_tid, "shift_number": 6, "status": "done"},
                ]

            def _read_wolfeden_config(self):
                return {"archived_ids": [old_tid]}

        fake_srv = _FakeSrv()
        svc = self._make_service(
            srv=fake_srv,
            sessions_lister=fake_srv._list_sessions,
            archived_ids_getter=lambda: {old_tid},
        )

        with mock.patch.object(_tr, "get_task_recovery_service", return_value=svc):
            rot_res = _tr.on_thread_rotated(
                fake_srv,
                old_id=old_tid,
                new_id=new_tid,
                old_shift_number=5,
                new_shift_number=6,
                project_id="proj_1",
                cwd=str(self.proj_root),
            )

        self.assertTrue(rot_res["ok"], rot_res)
        self.assertFalse(rot_res["skipped"])
        scan = rot_res["scan"]
        self.assertEqual(len(scan["resurfaced_cards"]), 1)
        self.assertEqual(scan["resurfaced_cards"][0]["commitment_id"], card_rec["id"])
        self.assertEqual(scan["resurfaced_cards"][0]["to_thread_id"], new_tid)

        # Verify source_shift=5 attribution is preserved (not overwritten to 6)
        per_shift = scan["summary"]["per_shift"]
        self.assertIn("shift-5", per_shift)
        self.assertEqual(per_shift["shift-5"]["dropped"], 2)
        rows = _tr.load_drops_ledger(self.drops_ledger_path)
        by_key = {r["dedup_key"]: r for r in rows}
        self.assertEqual(by_key[f"commitment:{cmt_rec['id']}"]["drop_cause"], "shift_rotation")
        self.assertEqual(by_key[f"commitment:{cmt_rec['id']}"]["source_shift"], 5)
        self.assertEqual(by_key[f"card:{card_rec['id']}"]["resurfaced_to_thread_id"], new_tid)

        # SSE events published for card resurfacing + shift rotation check
        evt_names = [e[0] for e in published_sse]
        self.assertIn("task_recovery_card_resurfaced", evt_names)

        # Second scan is idempotent: does NOT double-resurface the card to new_tid
        scan2 = svc.run_scan(
            dry_run=False,
            project_id="proj_1",
            thread_id=old_tid,
            min_age_minutes=0.0,
            rotated_to_override={old_tid: new_tid},
            shift_override={old_tid: 5},
        )
        self.assertEqual(scan2["resurfaced_cards"], [])

        # Fail-open guard: on_thread_rotated catches exceptions cleanly
        with mock.patch.object(svc, "run_scan", side_effect=RuntimeError("disk full")):
            with mock.patch.object(_tr, "get_task_recovery_service", return_value=svc):
                err_res = _tr.on_thread_rotated(
                    fake_srv,
                    old_id=old_tid,
                    new_id=new_tid,
                    old_shift_number=5,
                )
        self.assertFalse(err_res["ok"])
        self.assertIn("disk full", err_res["error"])

    def test_review_must_fixes_body_mention_card_bead_ref_and_link_retry(self) -> None:
        now = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)

        # Must-Fix #1: Unread Bridge memo mentioning a Bead ONLY in body prose is NOT recovered!
        bridge_log = [
            {
                "id": "brg_body_mention",
                "kind": "request",
                "to_project_id": "proj_1",
                "subject": "Follow-up task needed",
                "body": "Please file a new task to follow up on wp-abc.1 after launch.",
                "created_at": "2026-12-21T11:00:00Z",
                "status": "unread",
            }
        ]
        # Must-Fix #2: Open decision_card whose title mentions a Bead ID MUST still be resurfaced!
        card_with_bead = _task_ledger.record_commitment(
            title="Approve closing wp-dop?",
            kind="decision_card",
            summary="Confirm final sign-off on wp-dop.",
            project_id="proj_1",
            thread_id="harness:shift7-old",
            card_key="approve_close_wp_dop",
            bead_ids=["wp-dop"],
            path=self.task_ledger_path,
        )
        # Non-card obligation mentioning a Bead in title (no explicit bead_id) is also still un-beaded!
        cmt_mention = _task_ledger.record_commitment(
            title="Write follow-up doc for wp-abc.1",
            kind="commitment",
            summary="Promised follow-up.",
            project_id="proj_1",
            thread_id="harness:shift7-old",
            path=self.task_ledger_path,
        )

        svc = self._make_service(
            bridge_log_lister=lambda limit=250: list(bridge_log),
            sessions_lister=lambda: [
                {"id": "harness:shift7-old", "shift_number": 7, "rotated_to": "harness:shift8-new", "status": "done"},
                {"id": "harness:shift8-new", "shift_number": 8, "status": "done"},
            ],
            now_fn=lambda: now,
        )
        res = svc.run_scan(dry_run=False, now=now)
        self.assertTrue(res["ok"])
        open_keys = {r["dedup_key"] for r in res["open_drops"]}
        self.assertIn("bridge:brg_body_mention", open_keys)
        self.assertIn(f"card:{card_with_bead['id']}", open_keys)
        self.assertIn(f"commitment:{cmt_mention['id']}", open_keys)
        self.assertEqual(len(res["resurfaced_cards"]), 1)
        self.assertEqual(res["resurfaced_cards"][0]["commitment_id"], card_with_bead["id"])
        self.assertEqual(res["resurfaced_cards"][0]["to_thread_id"], "harness:shift8-new")

        # Must-Fix #3: Failed _link_commitment sets commitment_link_pending and retries next scan!
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": True}, self.recovery_config_path)
        created: list[dict] = []

        def fake_create(cwd, title, **kwargs):
            bid = f"wp-rec.{len(created) + 1}"
            rec = {"id": bid, "title": title, "description": kwargs.get("description", "")}
            created.append(rec)
            return {"ok": True, "bead": rec}

        svc_retry = self._make_service(
            bridge_log_lister=lambda limit=250: [],
            beads_lister=lambda cwd: list(created),
            bead_creator=fake_create,
            now_fn=lambda: now,
        )
        with mock.patch.object(_task_ledger, "update_commitment", side_effect=OSError("locked")):
            res_fail = svc_retry.run_scan(dry_run=False, now=now)
        self.assertTrue(res_fail["ok"])
        rows_after_fail = {r["dedup_key"]: r for r in _tr.load_drops_ledger(self.drops_ledger_path)}
        self.assertTrue(rows_after_fail[f"commitment:{cmt_mention['id']}"].get("commitment_link_pending"))

        # Next scan succeeds and clears commitment_link_pending + resolves commitment in task_ledger!
        res_retry = svc_retry.run_scan(dry_run=False, now=now + datetime.timedelta(minutes=5))
        self.assertTrue(res_retry["ok"])
        rows_after_retry = {r["dedup_key"]: r for r in _tr.load_drops_ledger(self.drops_ledger_path)}
        self.assertNotIn("commitment_link_pending", rows_after_retry[f"commitment:{cmt_mention['id']}"])
        reloaded_cmt = _task_ledger.get_commitment(cmt_mention["id"], path=self.task_ledger_path)
        self.assertEqual(reloaded_cmt["status"], "resolved")
        self.assertTrue(bool(reloaded_cmt["bead_id"]))

    def test_builtin_task_recovery_cron_zero_token(self) -> None:
        action_calls: list[tuple] = []
        clean_svc = self._make_service()

        with mock.patch.object(_tr, "get_task_recovery_service", return_value=clean_svc):
            with mock.patch.object(
                _srv,
                "_run_scheduled_action",
                side_effect=lambda s, out: action_calls.append((s, out)) or {"ok": True},
            ):
                sched = _srv._get_cron_scheduler()
                items = {it["id"]: it for it in sched.list_schedules()}
                self.assertIn("builtin-task-recovery", items)
                rec = items["builtin-task-recovery"]
                self.assertEqual(rec["cron"], "*/15 * * * *")
                self.assertEqual(rec["action_type"], "task_recovery")
                self.assertTrue(rec["builtin"])
                self.assertTrue(rec["has_zero_token_check"])
                self.assertTrue(rec["enabled"])

                # Clean run -> skipped_zero_token (Clean 0 tokens), zero LLM action_runner calls!
                res_clean = sched.execute_schedule("builtin-task-recovery", manual=True)
                self.assertTrue(res_clean["ok"], res_clean)
                run_clean = res_clean["run"]
                self.assertEqual(run_clean["status"], "skipped_zero_token")
                self.assertTrue(run_clean["has_log"])
                self.assertIn("0", run_clean["reason"])
                self.assertNotIn("output", run_clean)
                self.assertEqual(action_calls, [])

                after_clean = {it["id"]: it for it in sched.list_schedules()}["builtin-task-recovery"]
                self.assertEqual(after_clean["zero_token_skips"], 1)
                self.assertEqual(after_clean["triggered_runs"], 0)
                self.assertNotIn("output", after_clean["runs"][0])

                # Sidecar diagnostic log has full output blob
                detail = sched.get_run_detail("builtin-task-recovery", run_clean["run_id"])
                self.assertIsNotNone(detail)
                self.assertEqual(detail["status"], "skipped_zero_token")
                self.assertTrue(bool(detail.get("output")))

        # Run with an un-beaded work memo -> status == "ok" and still 0 LLM tokens!
        now = datetime.datetime(2026, 12, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)
        busy_svc = self._make_service(
            bridge_log_lister=lambda limit=250: [
                {
                    "id": "brg_cron_drop",
                    "kind": "request",
                    "to_project_id": "proj_1",
                    "subject": "Cron detected un-beaded memo",
                    "body": "Needs filing.",
                    "created_at": "2026-12-21T10:30:00Z",
                    "status": "unread",
                }
            ],
            now_fn=lambda: now,
        )
        with mock.patch.object(_tr, "get_task_recovery_service", return_value=busy_svc):
            res_busy = sched.execute_schedule("builtin-task-recovery", manual=True)
        self.assertTrue(res_busy["ok"], res_busy)
        self.assertEqual(res_busy["run"]["status"], "ok")
        self.assertIn("0 LLM tokens", res_busy["run"]["reason"])
        after_busy = {it["id"]: it for it in sched.list_schedules()}["builtin-task-recovery"]
        self.assertEqual(after_busy["triggered_runs"], 1)


class TestTaskRecoveryHTTPAndCockpit(_IsolatedRecoveryMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_recovery_env()
        self.base_url = self._start_server()

    def _start_server(self) -> str:
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        t = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()

        def _stop() -> None:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(_stop)
        return f"http://127.0.0.1:{port}"

    @staticmethod
    def _req(base: str, method: str, path: str, body=None, timeout: float = 10.0, headers=None):
        url = base + path
        data = None
        if headers is not None:
            req_headers = dict(headers)
        else:
            req_headers = {_srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token()}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def test_http_endpoints_aliases_validation_and_demo_mode(self) -> None:
        # 1. GET /api/task-recovery/status
        st, body = self._req(self.base_url, "GET", "/api/task-recovery/status")
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])
        for key in (
            "summary",
            "config",
            "schedule",
            "dropped_24h",
            "dropped_total",
            "dropped_tasks_total",
            "recovered_auto",
            "recovered_tasks_total",
            "active_at_risk_count",
            "unrecovered",
            "recovery_rate_pct",
            "zero_drop_streak_hours",
        ):
            self.assertIn(key, body)
        self.assertEqual(body["schedule"]["id"], "builtin-task-recovery")
        self.assertEqual(body["schedule"]["cron"], "*/15 * * * *")

        # 2. GET /api/tasks/drops alias
        st, drops_body = self._req(self.base_url, "GET", "/api/tasks/drops?status=all")
        self.assertEqual(st, 200, drops_body)
        self.assertTrue(drops_body["ok"])
        self.assertIn("drops", drops_body)
        self.assertIn("count", drops_body)
        self.assertIn("summary", drops_body)
        self.assertIn("dropped_total", drops_body)

        # 3. POST /api/task-recovery/scan (dry_run=True -> no disk writes)
        st, dry = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dry_run": True})
        self.assertEqual(st, 200, dry)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["llm_tokens_used"], 0)
        self.assertFalse(self.drops_summary_path.exists())

        # Invalid dry_run type, unknown key typo, and out-of-range min_age_minutes -> 400
        st, bad_dry = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dry_run": "yes"})
        self.assertEqual(st, 400, bad_dry)
        self.assertFalse(bad_dry["ok"])
        st, bad_typo = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dryrun": True})
        self.assertEqual(st, 400, bad_typo)
        st, bad_age = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"min_age_minutes": 9999})
        self.assertEqual(st, 400, bad_age)

        # 4. POST /api/tasks/drops/scan alias (live -> writes summary)
        st, live = self._req(self.base_url, "POST", "/api/tasks/drops/scan", {"dry_run": False})
        self.assertEqual(st, 200, live)
        self.assertTrue(live["ok"])
        self.assertFalse(live["dry_run"])
        self.assertTrue(self.drops_summary_path.is_file())

        # 5. PATCH /api/task-recovery/config syncs built-in cron schedule
        st, cfg_res = self._req(
            self.base_url,
            "PATCH",
            "/api/task-recovery/config",
            {"enabled": False, "interval_minutes": 30, "auto_file_beads": False},
        )
        self.assertEqual(st, 200, cfg_res)
        self.assertTrue(cfg_res["ok"])
        self.assertFalse(cfg_res["config"]["enabled"])
        self.assertEqual(cfg_res["config"]["interval_minutes"], 30)
        self.assertEqual(cfg_res["config"]["cron"], "*/30 * * * *")
        self.assertFalse(cfg_res["config"]["auto_file_beads"])
        self.assertEqual(cfg_res["schedule"]["cron"], "*/30 * * * *")
        self.assertFalse(cfg_res["schedule"]["enabled"])

        # Validation errors -> 400
        st, bad1 = self._req(self.base_url, "PATCH", "/api/task-recovery/config", {"interval_minutes": 0})
        self.assertEqual(st, 400, bad1)
        st, bad2 = self._req(self.base_url, "PATCH", "/api/task-recovery/config", {"enabled": "nope"})
        self.assertEqual(st, 400, bad2)

        # 6. DEMO_MODE blocks mutations (403) while keeping GET status read-only (200)
        _srv.DEMO_MODE = True
        try:
            st, demo_get = self._req(self.base_url, "GET", "/api/task-recovery/status")
            self.assertEqual(st, 200, demo_get)
            st, demo_post = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dry_run": True})
            self.assertEqual(st, 403, demo_post)
            st, demo_patch = self._req(self.base_url, "PATCH", "/api/task-recovery/config", {"enabled": True})
            self.assertEqual(st, 403, demo_patch)
        finally:
            _srv.DEMO_MODE = False

    def test_cockpit_health_includes_task_recovery_and_unrecovered_alert(self) -> None:
        # Clean state: both task_recovery & task_drops present, 0 unrecovered
        with mock.patch.object(
            _beads_store,
            "detect_beads_cli",
            return_value={"available": False, "path": None, "version": None, "error": "mocked"},
        ):
            st, health_clean = self._req(self.base_url, "GET", "/api/cockpit/health")
        self.assertEqual(st, 200, health_clean)
        self.assertIn("task_recovery", health_clean)
        self.assertIn("task_drops", health_clean)
        self.assertEqual(health_clean["task_recovery"], health_clean["task_drops"])
        self.assertEqual(health_clean["task_drops"]["unrecovered"], 0)
        self.assertEqual(health_clean["task_drops"]["recovery_rate_pct"], 100.0)

        # Seed an open unrecovered drop -> cockpit health exposes count + warn alert
        _write_jsonl(
            self.drops_ledger_path,
            [
                {
                    "id": "drop-20261221-99",
                    "dedup_key": "bridge:brg_unrecovered_1",
                    "detected_at": "2026-12-21T11:30:00Z",
                    "origin_at": "2026-12-21T11:00:00Z",
                    "recovered_at": None,
                    "project_slug": "wolfepack",
                    "source_thread_id": "harness:alpha-99",
                    "source_shift": 9,
                    "drop_cause": "bridge_unfiled",
                    "summary": "Unrecovered memo visible in cockpit health",
                    "status": "open",
                    "recovery_mode": "auto",
                    "recovered_bead_id": None,
                    "bridge_id": "brg_unrecovered_1",
                    "latency_min": None,
                }
            ],
        )

        with mock.patch.object(
            _beads_store,
            "detect_beads_cli",
            return_value={"available": False, "path": None, "version": None, "error": "mocked"},
        ):
            st, health_warn = self._req(self.base_url, "GET", "/api/cockpit/health")
        self.assertEqual(st, 200, health_warn)
        self.assertEqual(health_warn["task_drops"]["unrecovered"], 1)
        self.assertEqual(health_warn["task_drops"]["dropped_total"], 1)
        alert_codes = {a["code"]: a for a in health_warn["health"]["alerts"]}
        self.assertIn("task_drops_unrecovered", alert_codes)
        self.assertEqual(alert_codes["task_drops_unrecovered"]["severity"], "warn")
        self.assertEqual(health_warn["health"]["status"], "attention")

    def test_h9_pup_and_unauthenticated_fencing_on_task_recovery_mutations(self) -> None:
        # Unauthenticated mutations are rejected 401 (H9 fail-closed).
        st_u1, b_u1 = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dry_run": True}, headers={})
        self.assertEqual(st_u1, 401, b_u1)
        st_u2, b_u2 = self._req(self.base_url, "PATCH", "/api/task-recovery/config", {"enabled": False}, headers={})
        self.assertEqual(st_u2, 401, b_u2)

        # Authenticated Pup/worker/reviewer cannot disable watchdog or run live scans,
        # but may still run read-only dry_run=True scans.
        for tier in ("pup", "worker", "reviewer"):
            tok = _srv._issue_thread_token(f"harness:tr-{tier}", tier=tier, project_id="proj_test")
            hdrs = {"Authorization": f"Bearer {tok}"}
            st_cfg, b_cfg = self._req(self.base_url, "PATCH", "/api/task-recovery/config", {"enabled": False}, headers=hdrs)
            self.assertEqual(st_cfg, 403, (tier, b_cfg))
            self.assertEqual(b_cfg.get("code"), "pup_forbidden")

            st_live, b_live = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dry_run": False}, headers=hdrs)
            self.assertEqual(st_live, 403, (tier, b_live))
            self.assertEqual(b_live.get("code"), "pup_forbidden")

            st_default, b_default = self._req(self.base_url, "POST", "/api/task-recovery/scan", {}, headers=hdrs)
            self.assertEqual(st_default, 403, (tier, b_default))
            self.assertEqual(b_default.get("code"), "pup_forbidden")

            st_dry, b_dry = self._req(self.base_url, "POST", "/api/task-recovery/scan", {"dry_run": True}, headers=hdrs)
            self.assertEqual(st_dry, 200, (tier, b_dry))
            self.assertTrue(b_dry.get("dry_run"))


if __name__ == "__main__":
    unittest.main()
