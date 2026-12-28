#!/usr/bin/env python3
"""Focused tests for wp-4y0.54: stale high-priority unread Bridge SLA & stalled P0 Beads.

Covers:
1. Config defaults, bounds validation, persistence, and invalid fallback for
   ``high_priority_bridge_sla_minutes`` and ``p0_stall_minutes``.
2. Stale high-priority / urgent / p0 / critical / CEO / Gate0 unread Bridge inbox
   memos with cross-project ``origin_bead_ids`` (e.g. ``brg_4e39f5c764`` and
   ``brg_6831143688``) sitting on a sleeping Lead Alpha:
   - Never suppressed by sender's cross-project ``origin_bead_ids``.
   - Recorded as ``CAUSE_BRIDGE_UNREAD_STALE`` with ``bridge_priority`` preserved.
   - Surfaced in ``open_drops`` and ``get_cockpit_health_counters``.
   - Bounded, strictly deduped auto-nudge (fail-open, skipped on dry run).
   - Suppressed while Lead Alpha is running or had a turn >5m after memo creation.
   - Reconciled when memo is acknowledged, replied, or dismissed.
   - Normal-priority memos with ``origin_bead_ids`` stay tracked as beaded.
   - Noise Pulse notices stay excluded even if marked high priority.
3. Stalled non-blocked ``in_progress`` P0 Beads with 0 active running sessions:
   - Surfaced in ``stalled_p0_beads`` / ``stalled_p0_count`` across scan result,
     summary, ``get_status``, and ``get_cockpit_health_counters`` (scoped too).
   - Never auto-files a duplicate ``[Auto-Recovered]`` Bead.
   - Respects active runs, blocked flags/deps, closed/parent-child deps,
     priority, status, and configurable ``p0_stall_minutes``.
   - Deduplicates escalations across scans and service restarts; dry run is silent.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import task_recovery as _tr  # noqa: E402

NOW = datetime.datetime(2026, 12, 27, 20, 0, 0, tzinfo=datetime.timezone.utc)


def _z(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _mins_ago(minutes: float) -> datetime.datetime:
    return NOW - datetime.timedelta(minutes=minutes)


class _IsolatedBridgeP0TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-brg-p0-")).resolve()
        self.addCleanup(shutil.rmtree, str(self._tmp), ignore_errors=True)
        self.intake_path = self._tmp / "task-intake.jsonl"
        self.drops_ledger_path = self._tmp / "task-drops-ledger.jsonl"
        self.drops_summary_path = self._tmp / "task-drops-summary.json"
        self.recovery_config_path = self._tmp / "task-recovery-config.json"
        self.task_ledger_path = self._tmp / "task-ledger.jsonl"
        self.proj1_cwd = self._tmp / "proj_wolfepack"
        self.proj2_cwd = self._tmp / "proj_beatstash"
        self.proj1_cwd.mkdir(parents=True, exist_ok=True)
        self.proj2_cwd.mkdir(parents=True, exist_ok=True)
        reset_server_caches()
        _tr._reset_task_recovery_state()
        self.addCleanup(_tr._reset_task_recovery_state)

        self.projects = [
            {
                "id": "proj_wp",
                "slug": "wolfepack",
                "name": "WolfePack",
                "root_cwd": str(self.proj1_cwd),
                "lead_thread_id": "claude:alpha-wp",
            },
            {
                "id": "proj_bs",
                "slug": "beatstash",
                "name": "BeatStash",
                "root_cwd": str(self.proj2_cwd),
                "lead_thread_id": "claude:alpha-bs",
            },
        ]

    def _make_service(self, **overrides) -> _tr.TaskRecoveryService:
        kwargs = {
            "intake_path": self.intake_path,
            "drops_ledger_path": self.drops_ledger_path,
            "drops_summary_path": self.drops_summary_path,
            "config_path": self.recovery_config_path,
            "task_ledger_path": self.task_ledger_path,
            "projects_lister": lambda: list(self.projects),
            "bridge_log_lister": lambda limit=250: [],
            "bridge_inbox_lister": lambda pid, **kw: [],
            "sessions_lister": lambda: [],
            "archived_ids_getter": lambda: set(),
            "beads_lister": lambda cwd: [],
            "now_fn": lambda: NOW,
        }
        kwargs.update(overrides)
        return _tr.TaskRecoveryService(**kwargs)

    def _cockpit(self, *, project_slug: str | None = None) -> dict:
        return _tr.get_cockpit_health_counters(
            project_slug=project_slug,
            drops_ledger_path=self.drops_ledger_path,
            drops_summary_path=self.drops_summary_path,
            config_path=self.recovery_config_path,
        )


class TestBridgeP0SlaConfig(_IsolatedBridgeP0TestCase):
    def test_defaults_validation_and_fallback(self) -> None:
        self.assertEqual(_tr.DEFAULT_RECOVERY_CONFIG["high_priority_bridge_sla_minutes"], 30.0)
        self.assertEqual(_tr.DEFAULT_RECOVERY_CONFIG["p0_stall_minutes"], 30.0)

        cleaned = _tr.validate_config_updates({
            "high_priority_bridge_sla_minutes": 45,
            "p0_stall_minutes": 15.5,
        })
        self.assertEqual(cleaned["high_priority_bridge_sla_minutes"], 45.0)
        self.assertEqual(cleaned["p0_stall_minutes"], 15.5)

        for key in ("high_priority_bridge_sla_minutes", "p0_stall_minutes"):
            for edge in (0, 1440):
                self.assertEqual(_tr.validate_config_updates({key: edge})[key], float(edge))
            for bad in (-1, 1441, True, "30"):
                with self.assertRaises(ValueError):
                    _tr.validate_config_updates({key: bad})

        self.recovery_config_path.write_text(
            json.dumps({
                "high_priority_bridge_sla_minutes": -10,
                "p0_stall_minutes": "bogus",
            }),
            encoding="utf-8",
            newline="\n",
        )
        loaded = _tr.load_config(self.recovery_config_path)
        self.assertEqual(loaded["high_priority_bridge_sla_minutes"], 30.0)
        self.assertEqual(loaded["p0_stall_minutes"], 30.0)


class TestStaleHighPriorityBridgeUnread(_IsolatedBridgeP0TestCase):
    def test_cross_project_origin_beads_do_not_suppress_stale_unread_high_pri(self) -> None:
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)
        nudges: list[dict] = []
        created_at = _z(_mins_ago(19 * 60))
        inbox = [
            {
                "id": "brg_4e39f5c764",
                "kind": "request",
                "priority": "high",
                "to_project_id": "proj_wp",
                "to_thread_id": "claude:alpha-wp",
                "subject": "CEO P0: verify bs-pkn.6 / bs-1yv rollout",
                "body": "Cross-project refs bs-pkn.6 and bs-1yv need Wolfepack action.",
                "refs": ["bs-pkn.6", "bs-1yv"],
                "created_at": created_at,
                "status": "unread",
            },
            {
                "id": "brg_6831143688",
                "kind": "fyi",
                "priority": "urgent",
                "to_project_id": "proj_wp",
                "to_thread_id": "claude:alpha-wp",
                "subject": "Gate0 blocker awaiting Alpha review",
                "body": "Sitting unread overnight.",
                "created_at": created_at,
                "status": "unread",
            },
            {
                "id": "brg_normal_with_ref",
                "kind": "request",
                "priority": "normal",
                "to_project_id": "proj_wp",
                "to_thread_id": "claude:alpha-wp",
                "subject": "Tracking wp-xyz.9 completed item",
                "refs": ["wp-xyz.9"],
                "created_at": created_at,
                "status": "unread",
            },
            {
                "id": "brg_pulse_noise",
                "kind": "fyi",
                "priority": "high",
                "to_project_id": "proj_wp",
                "subject": "Pulse 4:00 AM lock_drain active",
                "body": "Routine Pulse checkpoint.",
                "created_at": created_at,
                "status": "unread",
            },
        ]
        sessions = [
            {
                "id": "claude:alpha-wp",
                "project_id": "proj_wp",
                "role": "alpha",
                "status": "done",
                "last_turn_at": _z(_mins_ago(20 * 60)),  # older than memo
            }
        ]
        svc = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            sessions_lister=lambda: list(sessions),
            nudge_fn=nudges.append,
        )

        # Dry run must surface both stale unread high-pri memos without writing or nudging
        dry = svc.run_scan(dry_run=True, now=NOW)
        self.assertFalse(dry["clean"])
        dry_ids = {r["bridge_id"] for r in dry["open_drops"]}
        self.assertEqual(dry_ids, {"brg_4e39f5c764", "brg_6831143688"})
        self.assertEqual(nudges, [])
        self.assertFalse(self.drops_ledger_path.exists())

        # Live scan records drop rows, preserves bridge_priority, nudges once
        res1 = svc.run_scan(dry_run=False, now=NOW)
        self.assertFalse(res1["clean"])
        by_brg = {r["bridge_id"]: r for r in res1["open_drops"]}
        self.assertEqual(set(by_brg.keys()), {"brg_4e39f5c764", "brg_6831143688"})
        self.assertEqual(by_brg["brg_4e39f5c764"]["drop_cause"], _tr.CAUSE_BRIDGE_UNREAD_STALE)
        self.assertEqual(by_brg["brg_4e39f5c764"]["bridge_priority"], "high")
        self.assertEqual(by_brg["brg_6831143688"]["bridge_priority"], "urgent")
        self.assertIn("Stale unread", by_brg["brg_4e39f5c764"]["summary"])
        self.assertEqual(len(nudges), 2)
        self.assertEqual(len(res1["escalations"]), 2)

        cockpit = self._cockpit()
        self.assertEqual(cockpit["unrecovered"], 2)
        self.assertEqual(cockpit["project_open_drops_count"], 2)

        # Second scan MUST NOT spam duplicate nudges
        res2 = svc.run_scan(dry_run=False, now=NOW + datetime.timedelta(minutes=15))
        self.assertEqual(len(nudges), 2)
        self.assertEqual(res2["escalations"], [])

        # Acknowledge brg_4e39f5c764 (no bead ID) & dismiss brg_6831143688 -> closes both
        inbox[0]["status"] = "acknowledged"
        inbox[1]["status"] = "dismissed"
        res3 = svc.run_scan(dry_run=False, now=NOW + datetime.timedelta(minutes=30))
        self.assertEqual(len(res3["open_drops"]), 0)
        self.assertEqual(len(res3["reconciled"]), 2)
        self.assertEqual(self._cockpit()["unrecovered"], 0)

    def test_subject_cues_trigger_even_with_normal_priority(self) -> None:
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)
        subjects = [
            ("brg_c1", "CEO P0 rollout check"),
            ("brg_c2", "CEO P1 triage note"),
            ("brg_c3", "P0 auth regression"),
            ("brg_c4", "Gate0 signoff needed"),
            ("brg_c5", "Regular wp-p0 mention"),  # NOT a P0 cue
        ]
        inbox = [
            {
                "id": bid,
                "kind": "request",
                "priority": "normal",
                "to_project_id": "proj_wp",
                "subject": subj,
                "refs": ["bs-abc.1"],
                "created_at": _z(_mins_ago(60)),
                "status": "unread",
            }
            for bid, subj in subjects
        ]
        svc = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            sessions_lister=lambda: [],
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        flagged = {r["bridge_id"] for r in res["open_drops"]}
        self.assertEqual(flagged, {"brg_c1", "brg_c2", "brg_c3", "brg_c4"})

    def test_sla_age_lead_running_and_turn_grace_guards(self) -> None:
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False}, self.recovery_config_path)
        inbox = [
            {
                "id": "brg_sla",
                "kind": "request",
                "priority": "high",
                "to_project_id": "proj_wp",
                "to_thread_id": "claude:alpha-wp",
                "subject": "Urgent cross-project request",
                "refs": ["bs-pkn.6"],
                "created_at": _z(_mins_ago(20)),
                "status": "unread",
            }
        ]
        # 20m < 30m default SLA -> not yet flagged
        svc = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            sessions_lister=lambda: [
                {"id": "claude:alpha-wp", "project_id": "proj_wp", "role": "alpha", "status": "done",
                 "last_turn_at": _z(_mins_ago(60))}
            ],
        )
        r_young = svc.run_scan(dry_run=True, now=NOW)
        self.assertEqual(r_young["open_drops"], [])
        self.assertEqual(r_young["active_at_risk_extra"], 1)

        # Lower SLA to 10m -> now flagged
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False, "high_priority_bridge_sla_minutes": 10.0},
            self.recovery_config_path,
        )
        self.assertEqual(len(svc.run_scan(dry_run=True, now=NOW)["open_drops"]), 1)

        # Lead Alpha running -> NOT flagged
        svc_running = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            sessions_lister=lambda: [
                {"id": "claude:alpha-wp", "project_id": "proj_wp", "role": "alpha", "status": "running",
                 "last_turn_at": _z(_mins_ago(60))}
            ],
        )
        self.assertEqual(svc_running.run_scan(dry_run=True, now=NOW)["open_drops"], [])

        # Lead Alpha turned 10m after memo creation (>5m grace) -> NOT flagged
        svc_turned = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            sessions_lister=lambda: [
                {"id": "claude:alpha-wp", "project_id": "proj_wp", "role": "alpha", "status": "done",
                 "last_turn_at": _z(_mins_ago(10))}
            ],
        )
        self.assertEqual(svc_turned.run_scan(dry_run=True, now=NOW)["open_drops"], [])

        # Lead Alpha turned only 3m after memo creation (<=5m grace) -> STILL flagged
        svc_grace = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            sessions_lister=lambda: [
                {"id": "claude:alpha-wp", "project_id": "proj_wp", "role": "alpha", "status": "done",
                 "last_turn_at": _z(_mins_ago(17))}
            ],
        )
        self.assertEqual(len(svc_grace.run_scan(dry_run=True, now=NOW)["open_drops"]), 1)

    def test_nudge_failure_is_fail_open_and_auto_file_uses_p1(self) -> None:
        created_beads: list[dict] = []

        def boom(_payload):
            raise RuntimeError("sse down")

        def fake_create(cwd, title, **kwargs):
            bid = f"wp-auto.{len(created_beads) + 1}"
            created_beads.append({"id": bid, "title": title, **kwargs})
            return {"ok": True, "id": bid}

        inbox = [
            {
                "id": "brg_p0_failopen",
                "kind": "request",
                "priority": "p0",
                "to_project_id": "proj_wp",
                "subject": "Critical outage",
                "refs": ["bs-1yv"],
                "created_at": _z(_mins_ago(90)),
                "status": "unread",
            }
        ]
        svc = self._make_service(
            bridge_inbox_lister=lambda pid, **kw: list(inbox) if pid == "proj_wp" else [],
            beads_lister=lambda cwd: list(created_beads),
            bead_creator=fake_create,
            nudge_fn=boom,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(len(created_beads), 1)
        self.assertEqual(created_beads[0]["priority"], 1)


class TestStalledP0Beads(_IsolatedBridgeP0TestCase):
    def test_detects_stalled_non_blocked_p0_never_duplicates_and_scopes_cockpit(self) -> None:
        _tr.save_config({**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": True}, self.recovery_config_path)
        created_beads: list[dict] = []
        nudges: list[dict] = []

        wp_beads = [
            # Should be flagged (priority=0, in_progress, >30m old, no blocker)
            {"id": "wp-p0.1", "title": "Prod outage", "status": "in_progress", "priority": 0,
             "updated_at": _z(_mins_ago(95))},
            # Should be flagged (priority="P0", only parent-child dep)
            {"id": "wp-p0.2", "title": "Epic child P0", "status": "in_progress", "priority": "P0",
             "dependencies": [{"depends_on_id": "wp-epic", "type": "parent-child"}],
             "updated_at": _z(_mins_ago(45))},
            # Should be flagged (blocker is closed)
            {"id": "wp-p0.3", "title": "Unblocked P0", "status": "in_progress", "priority": 0,
             "blocked_by": ["wp-done"], "updated_at": _z(_mins_ago(40))},
            {"id": "wp-done", "title": "Closed blocker", "status": "closed", "priority": 1,
             "updated_at": _z(_mins_ago(120))},
            # Must NOT be flagged (open blocker)
            {"id": "wp-p0.blk1", "title": "Blocked by dep", "status": "in_progress", "priority": 0,
             "dependencies": [{"depends_on_id": "wp-open", "type": "blocks", "status": "open"}],
             "updated_at": _z(_mins_ago(90))},
            # Must NOT be flagged (blocked flag)
            {"id": "wp-p0.blk2", "title": "Blocked flag", "status": "in_progress", "priority": 0,
             "blocked": True, "updated_at": _z(_mins_ago(90))},
            # Must NOT be flagged (blocked label)
            {"id": "wp-p0.blk3", "title": "Blocked label", "status": "in_progress", "priority": 0,
             "labels": ["blocked"], "updated_at": _z(_mins_ago(90))},
            # Must NOT be flagged (too fresh: 5m at NOW, 20m at NOW+15m, both <= 30m)
            {"id": "wp-p0.fresh", "title": "Fresh P0", "status": "in_progress", "priority": 0,
             "updated_at": _z(_mins_ago(5))},
            # Must NOT be flagged (not P0 / not in_progress)
            {"id": "wp-p1.1", "title": "P1 work", "status": "in_progress", "priority": 1,
             "updated_at": _z(_mins_ago(200))},
            {"id": "wp-p0.open", "title": "Open P0", "status": "open", "priority": 0,
             "updated_at": _z(_mins_ago(200))},
        ]
        bs_beads = [
            {"id": "bs-p0.active", "title": "Active project P0", "status": "in_progress", "priority": 0,
             "updated_at": _z(_mins_ago(120))},
        ]
        # proj_bs has an active running session; proj_wp has 0 active running sessions
        sessions = [
            {"id": "claude:pup-bs", "project_id": "proj_bs", "role": "pup", "status": "running"},
            {"id": "claude:alpha-wp", "project_id": "proj_wp", "role": "alpha", "status": "done"},
        ]

        def beads_for(cwd: str) -> list[dict]:
            if cwd == str(self.proj1_cwd):
                return list(wp_beads)
            if cwd == str(self.proj2_cwd):
                return list(bs_beads)
            return []

        def fake_create(cwd, title, **kwargs):
            created_beads.append({"cwd": cwd, "title": title, **kwargs})
            return {"ok": True, "id": "wp-dup.1"}

        svc = self._make_service(
            beads_lister=beads_for,
            bead_creator=fake_create,
            sessions_lister=lambda: list(sessions),
            nudge_fn=nudges.append,
        )

        # Dry run surfaces stalled P0s without escalating or creating beads
        dry = svc.run_scan(dry_run=True, now=NOW)
        self.assertEqual(dry["stalled_p0_count"], 3)
        self.assertFalse(dry["clean"])
        self.assertEqual(created_beads, [])
        self.assertEqual(nudges, [])

        # Live scan persists stalled P0s, NEVER calls bead_creator, escalates once
        res1 = svc.run_scan(dry_run=False, now=NOW)
        self.assertEqual(res1["stalled_p0_count"], 3)
        self.assertEqual(
            {item["bead_id"] for item in res1["stalled_p0_beads"]},
            {"wp-p0.1", "wp-p0.2", "wp-p0.3"},
        )
        self.assertEqual(created_beads, [])
        self.assertEqual(res1["auto_filed"], [])
        self.assertEqual(len(nudges), 3)
        self.assertIn("3 stalled P0(s)", _tr._format_scan_summary(res1))

        # Cockpit health counters & get_status surface stalled_p0_count (and scope properly)
        cockpit_all = self._cockpit()
        self.assertEqual(cockpit_all["stalled_p0_count"], 3)
        self.assertEqual(len(cockpit_all["stalled_p0_beads"]), 3)
        self.assertEqual(self._cockpit(project_slug="wolfepack")["stalled_p0_count"], 3)
        self.assertEqual(self._cockpit(project_slug="beatstash")["stalled_p0_count"], 0)
        status = svc.get_status(project_slug="wolfepack")
        self.assertEqual(status["stalled_p0_count"], 3)

        # Dedup across consecutive scans AND across a fresh service instance (restart)
        svc_restarted = self._make_service(
            beads_lister=beads_for,
            bead_creator=fake_create,
            sessions_lister=lambda: list(sessions),
            nudge_fn=nudges.append,
        )
        res2 = svc_restarted.run_scan(dry_run=False, now=NOW + datetime.timedelta(minutes=15))
        self.assertEqual(res2["stalled_p0_count"], 3)
        self.assertEqual(len(nudges), 3)
        self.assertEqual(created_beads, [])

        # Once proj_wp gets an active running session, stalled P0 clears
        sessions.append({"id": "claude:pup-wp", "project_id": "proj_wp", "role": "pup", "status": "running"})
        res3 = svc_restarted.run_scan(dry_run=False, now=NOW + datetime.timedelta(minutes=30))
        self.assertEqual(res3["stalled_p0_count"], 0)
        self.assertTrue(res3["clean"])
        self.assertEqual(self._cockpit()["stalled_p0_count"], 0)


if __name__ == "__main__":
    unittest.main()
