#!/usr/bin/env python3
"""Hermetic suite for the wp-4y0.38 (Retro #2 #5) Zero-Drop churn reduction.

Covers:
1. Superseded card churn guard - an open unclicked decision card the thread has
   already moved past (a newer card, or a later answered card, on the SAME
   thread) is auto-cleared (``resolution_reason="superseded_decision_card"``,
   ``resolution_via="churn_guard"``), never counted as an open drop and never
   auto-filed as an ``[Auto-Recovered]`` Bead. An OLDER sibling never
   supersedes (ordering is pinned).
2. Stale card churn guard - a card older than ``stale_decision_card_hours``
   (default 24, clamped 1.0..720.0) on an archived or rotated thread is
   auto-cleared (``"stale_decision_card"``), while a fresh (<24h) card on a
   live or rotated thread is still detected/resurfaced normally.
3. Operational noise suppression - transient telemetry subjects (``pulse ``
   window notices, ``ready queue auto-wake``, ``fleet standstill``, ``model
   stack switch proposed``) never become Bridge unfiled drops or telemetry-
   titled commitments become drops, while bug_report/question memos about
   Pulse and pulse-prefixed work topics stay preserved (task_ledger M1).
4. ``pre_rotation_sweep`` - the zero-token idempotent pre-rotation helper
   clears already-Beaded and superseded commitments/cards bound to the thread
   and surfaces only genuine remaining un-Beaded work.
5. ``stale_decision_card_hours`` config - default, PATCH validation bounds,
   persistence and invalid-stored-value fallback.

All ledger fixtures are written as raw JSONL events with explicit timestamps so
every age computation is deterministic regardless of the machine clock.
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
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import task_ledger as _task_ledger  # noqa: E402
import task_recovery as _tr  # noqa: E402

NOW = datetime.datetime(2026, 12, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)
_ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _hours(n):
    return datetime.timedelta(hours=n)


def _z(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    path.write_text(text, encoding="utf-8", newline="\n")


def _create_event(cid, *, kind, title, created_at, thread_id, project_id="proj_1",
                  card_key="", bead_id="", bead_ids=None, resolution="", status="open",
                  updated_at=None, summary=""):
    """One task-ledger ``create`` event with an explicit, deterministic clock."""
    return {
        "op": "create",
        "id": cid,
        "kind": kind,
        "status": status,
        "title": title,
        "summary": summary,
        "project_id": project_id,
        "thread_id": thread_id,
        "source_id": "",
        "card_key": card_key,
        "bridge_id": "",
        "bead_id": bead_id,
        "bead_ids": list(bead_ids or []),
        "resolution": resolution,
        "created_at": created_at,
        "updated_at": updated_at or created_at,
        "resolved_at": None,
        "meta": {},
    }


def _resolve_event(cid, *, resolved_at, resolution="", status="resolved"):
    """One task-ledger ``update`` event moving a record to ``status``."""
    return {
        "op": "update",
        "id": cid,
        "status": status,
        "resolved_at": resolved_at,
        "resolution": resolution,
    }


def _drop_row(drop_id, dedup_key, *, status="open", project_id="proj_1",
              project_slug="wolfepack", origin=None, is_card=False,
              commitment_id="", bridge_id="", source_thread_id="",
              summary="seeded drop"):
    """One Day-0 shaped drops-ledger row for seeding."""
    origin_dt = origin if origin is not None else NOW - _hours(1)
    row = {
        "id": drop_id,
        "dedup_key": dedup_key,
        "detected_at": _z(origin_dt),
        "origin_at": _z(origin_dt),
        "recovered_at": None,
        "project_slug": project_slug,
        "project_id": project_id,
        "source_thread_id": source_thread_id,
        "source_shift": None,
        "drop_cause": "unclicked_decision_card" if is_card else "unbeaded_commitment",
        "summary": summary,
        "status": status,
        "recovery_mode": None,
        "recovered_bead_id": None,
        "bridge_id": bridge_id,
        "latency_min": None,
    }
    if is_card:
        row["is_card"] = True
        row["card_kind"] = "decision_card"
        row["card_key"] = "card_key_" + drop_id
    if commitment_id:
        row["commitment_id"] = commitment_id
    return row


class _IsolatedRecoveryMixin:
    """Per-test temp directory and full env + singleton isolation."""

    def _setup_recovery_env(self):
        self._tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-churn-")).resolve()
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

        def _restore_env():
            for k, old in self._env_backup.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old
            _tr._reset_task_recovery_state()
            reset_server_caches()

        self.addCleanup(_restore_env)
        _tr._reset_task_recovery_state()
        reset_server_caches()

    def _make_service(self, **kwargs):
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

    def _rows_by_key(self):
        return {r.get("dedup_key"): r for r in _tr.load_drops_ledger(self.drops_ledger_path)}

    def _recording_bead_creator(self):
        created: list[dict] = []

        def fake_create(cwd, title, **kwargs):
            bid = f"wp-churn.{len(created) + 1}"
            bead = {"id": bid, "title": title, "description": kwargs.get("description", "")}
            created.append(bead)
            return {"ok": True, "bead": bead}

        return created, fake_create


class TestStaleDecisionCardHoursConfig(_IsolatedRecoveryMixin, unittest.TestCase):
    """stale_decision_card_hours: default, validation bounds, persistence, fallback."""

    def setUp(self):
        self._setup_recovery_env()

    def test_default_and_bounds(self):
        self.assertEqual(_tr.DEFAULT_RECOVERY_CONFIG["stale_decision_card_hours"], 24.0)
        cleaned = _tr.validate_config_updates({"stale_decision_card_hours": 48})
        self.assertEqual(cleaned["stale_decision_card_hours"], 48.0)
        for edge in (1.0, 720.0):
            self.assertEqual(
                _tr.validate_config_updates({"stale_decision_card_hours": edge})["stale_decision_card_hours"],
                edge,
            )
        for bad in (0.5, 721.0, "x", True, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                _tr.validate_config_updates({"stale_decision_card_hours": bad})

    def test_persistence_and_invalid_fallback(self):
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "stale_decision_card_hours": 30},
            self.recovery_config_path,
        )
        self.assertEqual(
            _tr.load_config(self.recovery_config_path)["stale_decision_card_hours"], 30.0
        )
        # an out-of-range stored value falls back to the default on load
        self.recovery_config_path.write_text(
            json.dumps({"stale_decision_card_hours": -5}), encoding="utf-8", newline="\n"
        )
        self.assertEqual(
            _tr.load_config(self.recovery_config_path)["stale_decision_card_hours"], 24.0
        )

    def test_update_config_roundtrip_without_scheduler(self):
        svc = self._make_service(now_fn=lambda: NOW)
        merged = svc.update_config({"stale_decision_card_hours": 12})
        self.assertEqual(merged["stale_decision_card_hours"], 12.0)
        self.assertEqual(svc.get_config()["stale_decision_card_hours"], 12.0)
        self.assertEqual(
            _tr.load_config(self.recovery_config_path)["stale_decision_card_hours"], 12.0
        )


class TestSupersededCardChurnGuard(_IsolatedRecoveryMixin, unittest.TestCase):
    """A newer/resolved card on the same thread clears the older unclicked card."""

    def setUp(self):
        self._setup_recovery_env()
        # auto-filing stays ON: the guard must suppress the drop AND the Bead.
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": True},
            self.recovery_config_path,
        )

    def test_superseded_card_row_is_cleared_and_never_filed(self):
        tid = "harness:churn-sup"
        old_cid = "cmt_sup_old"
        new_cid = "cmt_sup_new"
        _write_jsonl(self.task_ledger_path, [
            _create_event(old_cid, kind="decision_card", title="Approve old routing?",
                          created_at=_z(NOW - _hours(3)), thread_id=tid, card_key="k_old"),
            # the newer card supersedes the old one; it is itself too fresh to drop
            _create_event(new_cid, kind="decision_card", title="Approve new routing?",
                          created_at=_z(NOW - datetime.timedelta(minutes=5)),
                          thread_id=tid, card_key="k_new"),
        ])
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-sup-1", f"card:{old_cid}", is_card=True,
                      origin=NOW - _hours(3), commitment_id=old_cid,
                      source_thread_id=tid, summary="Approve old routing?"),
        ])
        created, fake_create = self._recording_bead_creator()
        svc = self._make_service(
            now_fn=lambda: NOW,
            sessions_lister=lambda: [{"id": tid, "shift_number": 9, "status": "active"}],
            bead_creator=fake_create,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        # the seeded drop row was auto-cleared, not counted and not resurfaced
        row = self._rows_by_key()[f"card:{old_cid}"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolution_reason"], "superseded_decision_card")
        self.assertEqual(row["resolution_via"], "churn_guard")
        self.assertRegex(row["resolved_at"], _ISO_UTC_Z_RE)
        # additive counters
        self.assertEqual(res["auto_cleared_cards"], 1)
        self.assertEqual(res["auto_cleared_superseded"], 1)
        self.assertEqual(res["auto_cleared_stale"], 0)
        self.assertEqual(len(res["auto_cleared"]), 1)
        self.assertEqual(res["auto_cleared"][0]["dedup_key"], f"card:{old_cid}")
        self.assertEqual(res["auto_cleared"][0]["resolution_reason"], "superseded_decision_card")
        # never an open drop, never an [Auto-Recovered] Bead, nothing resurfaced
        self.assertEqual(res["open_drops"], [])
        self.assertEqual(res["auto_filed"], [])
        self.assertEqual(created, [])
        self.assertEqual(res["resurfaced_cards"], [])
        # the scan did work (one churn row closed), so it is not a clean no-op
        self.assertFalse(res["clean"])
        # a second scan is a cheap no-op (the row is terminal, counters stay 0)
        res2 = svc.run_scan(dry_run=False, now=NOW)
        self.assertEqual(res2["auto_cleared_cards"], 0)
        self.assertEqual(self._rows_by_key()[f"card:{old_cid}"]["status"], "dismissed")

    def test_superseded_by_resolved_card_creates_no_row_or_bead(self):
        tid = "harness:churn-sup2"
        old_cid = "cmt_sup2_old"
        new_cid = "cmt_sup2_new"
        _write_jsonl(self.task_ledger_path, [
            _create_event(old_cid, kind="decision_card", title="Approve old rollout?",
                          created_at=_z(NOW - _hours(3)), thread_id=tid, card_key="k2_old"),
            # a later card on the thread was answered: the old unclicked card is churn
            _create_event(new_cid, kind="decision_card", title="Approve new rollout?",
                          created_at=_z(NOW - _hours(2)), thread_id=tid, card_key="k2_new"),
            _resolve_event(new_cid, resolved_at=_z(NOW - _hours(1)),
                           resolution="User picked option B"),
        ])
        created, fake_create = self._recording_bead_creator()
        svc = self._make_service(
            now_fn=lambda: NOW,
            sessions_lister=lambda: [{"id": tid, "shift_number": 9, "status": "active"}],
            bead_creator=fake_create,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        # the superseded card never became a drop row at all
        self.assertNotIn(f"card:{old_cid}", self._rows_by_key())
        self.assertEqual(_tr.load_drops_ledger(self.drops_ledger_path), [])
        self.assertEqual(res["open_drops"], [])
        self.assertEqual(res["auto_filed"], [])
        self.assertEqual(created, [])
        self.assertEqual(res["auto_cleared_cards"], 0)  # nothing existed to clear
        self.assertTrue(res["clean"])

    def test_older_sibling_does_not_supersede(self):
        tid = "harness:churn-sup3"
        old_cid = "cmt_sup3_a"
        late_cid = "cmt_sup3_b"
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False},
            self.recovery_config_path,
        )
        _write_jsonl(self.task_ledger_path, [
            # card A is the drop candidate; card B is OLDER, so A is genuine work
            _create_event(old_cid, kind="decision_card", title="Approve A?",
                          created_at=_z(NOW - _hours(2)), thread_id=tid, card_key="k3_a"),
            _create_event(late_cid, kind="decision_card", title="Approve B (older)?",
                          created_at=_z(NOW - _hours(4)), thread_id=tid, card_key="k3_b"),
        ])
        svc = self._make_service(
            now_fn=lambda: NOW,
            sessions_lister=lambda: [{"id": tid, "shift_number": 9, "status": "active"}],
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        # A is the NEWER card: the older sibling B must not supersede it, so A
        # is detected normally as an open unclicked-card drop.
        rows = self._rows_by_key()
        self.assertIn(f"card:{old_cid}", rows)
        self.assertEqual(rows[f"card:{old_cid}"]["status"], "open")
        self.assertEqual(len(res["open_drops"]), 1)
        # B is the OLDER card: the thread has moved past it, so the guard skips
        # it (no row is ever created; no counters move without a closed row).
        self.assertNotIn(f"card:{late_cid}", rows)
        self.assertEqual(res["auto_cleared_cards"], 0)
        self.assertEqual(res["auto_cleared_superseded"], 0)


class TestStaleCardChurnGuard(_IsolatedRecoveryMixin, unittest.TestCase):
    """Rotated/archived threads clear cards older than the configured threshold."""

    OLD_TID = "harness:churn-rot-old"
    NEW_TID = "harness:churn-rot-new"

    def setUp(self):
        self._setup_recovery_env()
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": True},
            self.recovery_config_path,
        )

    def _rotated_sessions(self):
        return [
            {"id": self.OLD_TID, "shift_number": 5, "rotated_to": self.NEW_TID, "status": "done"},
            {"id": self.NEW_TID, "shift_number": 6, "status": "done"},
        ]

    def test_rotated_thread_old_card_is_cleared_not_resurfaced_or_filed(self):
        cid = "cmt_stale_rot"
        _write_jsonl(self.task_ledger_path, [
            _create_event(cid, kind="decision_card", title="Approve stale routing?",
                          created_at=_z(NOW - _hours(25)), thread_id=self.OLD_TID,
                          card_key="k_stale_rot"),
        ])
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-stale-1", f"card:{cid}", is_card=True,
                      origin=NOW - _hours(25), commitment_id=cid,
                      source_thread_id=self.OLD_TID, summary="Approve stale routing?"),
        ])
        created, fake_create = self._recording_bead_creator()
        svc = self._make_service(
            now_fn=lambda: NOW,
            sessions_lister=self._rotated_sessions,
            bead_creator=fake_create,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        row = self._rows_by_key()[f"card:{cid}"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolution_reason"], "stale_decision_card")
        self.assertEqual(row["resolution_via"], "churn_guard")
        self.assertEqual(res["auto_cleared_cards"], 1)
        self.assertEqual(res["auto_cleared_stale"], 1)
        self.assertEqual(res["auto_cleared_superseded"], 0)
        # no resurface churn, no open drop, no [Auto-Recovered] Bead
        self.assertEqual(res["resurfaced_cards"], [])
        self.assertEqual(res["open_drops"], [])
        self.assertEqual(res["auto_filed"], [])
        self.assertEqual(created, [])

    def test_archived_thread_old_card_is_cleared(self):
        tid = "harness:churn-arch"
        cid = "cmt_stale_arch"
        _write_jsonl(self.task_ledger_path, [
            _create_event(cid, kind="decision_card", title="Approve archived decision?",
                          created_at=_z(NOW - _hours(25)), thread_id=tid,
                          card_key="k_stale_arch"),
        ])
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-stale-2", f"card:{cid}", is_card=True,
                      origin=NOW - _hours(25), commitment_id=cid,
                      source_thread_id=tid, summary="Approve archived decision?"),
        ])
        created, fake_create = self._recording_bead_creator()
        svc = self._make_service(
            now_fn=lambda: NOW,
            archived_ids_getter=lambda: {tid},
            bead_creator=fake_create,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        row = self._rows_by_key()[f"card:{cid}"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolution_reason"], "stale_decision_card")
        self.assertEqual(res["auto_cleared_stale"], 1)
        self.assertEqual(res["open_drops"], [])
        self.assertEqual(created, [])

    def test_fresh_rotated_card_still_resurfaces(self):
        cid = "cmt_fresh_rot"
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False},
            self.recovery_config_path,
        )
        _write_jsonl(self.task_ledger_path, [
            # 2h old: past min_drop_age but well inside the 24h stale threshold
            _create_event(cid, kind="decision_card", title="Approve fresh routing?",
                          created_at=_z(NOW - _hours(2)), thread_id=self.OLD_TID,
                          card_key="k_fresh_rot"),
        ])
        svc = self._make_service(now_fn=lambda: NOW, sessions_lister=self._rotated_sessions)
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["auto_cleared_cards"], 0)
        self.assertEqual(res["auto_cleared_stale"], 0)
        self.assertEqual(len(res["resurfaced_cards"]), 1)
        self.assertEqual(res["resurfaced_cards"][0]["commitment_id"], cid)
        self.assertEqual(res["resurfaced_cards"][0]["to_thread_id"], self.NEW_TID)
        row = self._rows_by_key()[f"card:{cid}"]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["drop_cause"], "shift_rotation")
        self.assertEqual(row["resurfaced_to_thread_id"], self.NEW_TID)
        self.assertEqual(len(res["open_drops"]), 1)

    def test_fresh_card_on_live_thread_still_detected(self):
        tid = "harness:churn-live"
        cid = "cmt_fresh_live"
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False},
            self.recovery_config_path,
        )
        _write_jsonl(self.task_ledger_path, [
            _create_event(cid, kind="decision_card", title="Approve live decision?",
                          created_at=_z(NOW - _hours(2)), thread_id=tid,
                          card_key="k_fresh_live"),
        ])
        svc = self._make_service(
            now_fn=lambda: NOW,
            sessions_lister=lambda: [{"id": tid, "shift_number": 7, "status": "active"}],
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["auto_cleared_cards"], 0)
        self.assertEqual(len(res["open_drops"]), 1)
        row = self._rows_by_key()[f"card:{cid}"]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["drop_cause"], "unclicked_decision_card")

    def test_configurable_threshold_shortens_the_window(self):
        cid = "cmt_stale_cfg"
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False,
             "stale_decision_card_hours": 1.0},
            self.recovery_config_path,
        )
        _write_jsonl(self.task_ledger_path, [
            # 2h old: fresh under the 24h default, stale under a 1h window
            _create_event(cid, kind="decision_card", title="Approve under tight window?",
                          created_at=_z(NOW - _hours(2)), thread_id=self.OLD_TID,
                          card_key="k_stale_cfg"),
        ])
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-stale-3", f"card:{cid}", is_card=True,
                      origin=NOW - _hours(2), commitment_id=cid,
                      source_thread_id=self.OLD_TID),
        ])
        svc = self._make_service(now_fn=lambda: NOW, sessions_lister=self._rotated_sessions)
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["auto_cleared_stale"], 1)
        row = self._rows_by_key()[f"card:{cid}"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolution_reason"], "stale_decision_card")


class TestOperationalNoiseSuppression(_IsolatedRecoveryMixin, unittest.TestCase):
    """Transient telemetry never becomes a drop; filed Pulse work always survives."""

    def setUp(self):
        self._setup_recovery_env()
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False},
            self.recovery_config_path,
        )

    def test_operational_noise_matrix(self):
        # unambiguous telemetry tokens suppress every kind
        for kind in ("request", "fyi", "handoff", "bug_report", "question"):
            self.assertTrue(
                _tr._is_operational_noise_subject("Ready Queue Auto-Wake fired", bridge_kind=kind),
                kind,
            )
            self.assertTrue(
                _tr._is_operational_noise_subject("Fleet standstill: no progress", bridge_kind=kind),
                kind,
            )
            self.assertTrue(
                _tr._is_operational_noise_subject("Model stack switch proposed: a to b", bridge_kind=kind),
                kind,
            )
        # pulse-prefixed TRANSIENT window notices are noise for non-work kinds
        self.assertTrue(_tr._is_operational_noise_subject(
            "Pulse auto-resume started for 3 sessions", bridge_kind="request"))
        self.assertTrue(_tr._is_operational_noise_subject(
            "Pulse checkpoint complete", bridge_kind="handoff"))
        self.assertTrue(_tr._is_operational_noise_subject(
            "Pulse 4:00 AM lock_drain active", bridge_kind="request"))
        # M1: memos a human filed as work about Pulse are NEVER operational noise
        self.assertFalse(_tr._is_operational_noise_subject(
            "Pulse lock_drain active for 20 minutes", bridge_kind="bug_report"))
        self.assertFalse(_tr._is_operational_noise_subject(
            "Pulse checkpoint restart loop", bridge_kind="question"))
        # a pulse-prefixed work TOPIC (not a status shape) stays work, every kind
        self.assertFalse(_tr._is_operational_noise_subject(
            "Pulse lock_drain hygiene: stale cold sessions keep active_count>0",
            bridge_kind="request"))
        # ordinary work subjects are untouched
        self.assertFalse(_tr._is_operational_noise_subject(
            "Add dark-mode chart tooltips", bridge_kind="request"))
        self.assertFalse(_tr._is_operational_noise_subject("Great work tonight!", bridge_kind="fyi"))

    def test_excluded_bridge_message_pins(self):
        # M1 pins, now also through the task_recovery wrapper
        self.assertFalse(_tr._is_excluded_bridge_message(
            "bug_report", "Pulse lock_drain active for 20 minutes", "Stuck drain"))
        self.assertFalse(_tr._is_excluded_bridge_message(
            "question", "Pulse checkpoint restart loop", "Why did it retry twice?"))
        self.assertFalse(_tr._is_excluded_bridge_message(
            "request", "Pulse lock_drain hygiene: stale cold sessions keep active_count>0", ""))
        # transient telemetry is excluded for every kind
        for kind in ("request", "fyi", "handoff"):
            self.assertTrue(_tr._is_excluded_bridge_message(
                kind, "Ready Queue Auto-Wake fired for session alpha", "routine"))
            self.assertTrue(_tr._is_excluded_bridge_message(
                kind, "Fleet standstill: three windows without progress", "routine"))
            self.assertTrue(_tr._is_excluded_bridge_message(
                kind, "Model stack switch proposed: deepseek to glm", "routine"))
        # canonical Pulse notices and cheers stay excluded (task_ledger rules)
        self.assertTrue(_tr._is_excluded_bridge_message(
            "fyi", "3:30 AM PT Pulse lock_drain active (grace 3:33 AM PT)", "wrap WIP"))
        self.assertTrue(_tr._is_excluded_bridge_message("fyi", "Great work tonight!", "cheer"))
        # real work survives
        self.assertFalse(_tr._is_excluded_bridge_message(
            "request", "Add dark-mode chart tooltips", "Please add tooltips."))
        self.assertFalse(_tr._is_excluded_bridge_message(
            "handoff", "Cut v1.4.0 release branch", "Take over changelog."))

    def test_scan_ignores_telemetry_memos_and_keeps_real_work(self):
        bridge_log = [
            {"id": "brg_noise_wake", "kind": "request", "to_project_id": "proj_1",
             "subject": "Ready Queue Auto-Wake fired for session alpha",
             "body": "Routine wake.", "created_at": _z(NOW - _hours(2)), "status": "unread"},
            {"id": "brg_noise_standstill", "kind": "request", "to_project_id": "proj_1",
             "subject": "Fleet standstill: three windows without progress",
             "body": "Routine alert.", "created_at": _z(NOW - _hours(2)), "status": "unread"},
            {"id": "brg_noise_stack", "kind": "handoff", "to_project_id": "proj_1",
             "subject": "Model stack switch proposed: deepseek to glm",
             "body": "Routine proposal.", "created_at": _z(NOW - _hours(2)), "status": "unread"},
            {"id": "brg_noise_pulse", "kind": "request", "to_project_id": "proj_1",
             "subject": "Pulse auto-resume started for 3 sessions",
             "body": "Routine notice.", "created_at": _z(NOW - _hours(2)), "status": "unread"},
            # M1: a real bug_report ABOUT Pulse must still drop and be recoverable
            {"id": "brg_pulse_bug", "kind": "bug_report", "to_project_id": "proj_1",
             "subject": "Pulse lock_drain hygiene: stale cold sessions keep active_count>0",
             "body": "Fix the counting.", "created_at": _z(NOW - _hours(2)), "status": "unread"},
            {"id": "brg_real_req", "kind": "request", "to_project_id": "proj_1",
             "subject": "Add dark-mode chart tooltips",
             "body": "Please add tooltips.", "created_at": _z(NOW - _hours(2)), "status": "unread"},
        ]
        # a plain commitment titled with telemetry is not work either
        _write_jsonl(self.task_ledger_path, [
            _create_event("cmt_noise_title", kind="commitment",
                          title="Fleet standstill: waiting on the ready queue",
                          created_at=_z(NOW - _hours(2)), thread_id="harness:noise-1"),
        ])
        svc = self._make_service(
            bridge_log_lister=lambda limit=250: list(bridge_log),
            bridge_inbox_lister=lambda pid, status="all", limit=200: list(bridge_log),
            now_fn=lambda: NOW,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        rows = _tr.load_drops_ledger(self.drops_ledger_path)
        drop_bridge_ids = {r.get("bridge_id") for r in rows if r.get("bridge_id")}
        self.assertEqual(drop_bridge_ids, {"brg_pulse_bug", "brg_real_req"})
        self.assertEqual(len(rows), 2)  # the telemetry-titled commitment dropped nothing
        intake_keys = {r["dedup_key"] for r in _tr.load_intake(self.intake_path)}
        for noisy in ("brg_noise_wake", "brg_noise_standstill", "brg_noise_stack", "brg_noise_pulse"):
            self.assertNotIn(f"bridge:{noisy}", intake_keys)
        self.assertEqual(res["auto_cleared_cards"], 0)


class TestPreRotationSweep(_IsolatedRecoveryMixin, unittest.TestCase):
    """The zero-token, idempotent pre-rotation commitment/card sweep."""

    TID = "harness:churn-rot-sweep"

    def setUp(self):
        self._setup_recovery_env()
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False},
            self.recovery_config_path,
        )

    def _seed_sweep_ledger(self):
        _write_jsonl(self.task_ledger_path, [
            # already tracked by a Bead -> cleared
            _create_event("cmt_sw_card_a", kind="decision_card", title="Approve routing fallback?",
                          created_at=_z(NOW - _hours(5)), thread_id=self.TID,
                          card_key="k_sw_a", bead_ids=["wp-sweep9"]),
            # superseded by the newer card below -> cleared
            _create_event("cmt_sw_card_b", kind="decision_card", title="Approve old rollout?",
                          created_at=_z(NOW - _hours(6)), thread_id=self.TID,
                          card_key="k_sw_b"),
            # genuine unclicked card -> remaining
            _create_event("cmt_sw_card_c", kind="action_card", title="Sign off the churn report",
                          created_at=_z(NOW - _hours(1)), thread_id=self.TID,
                          card_key="k_sw_c"),
            # resolution text already carries a Bead ID -> cleared
            _create_event("cmt_sw_x", kind="commitment", title="Follow up on chart legend",
                          created_at=_z(NOW - _hours(4)), thread_id=self.TID,
                          resolution="Tracked as wp-sweep3"),
            # genuine un-Beaded obligation -> remaining
            _create_event("cmt_sw_y", kind="commitment", title="Write the follow-up doc",
                          created_at=_z(NOW - _hours(2)), thread_id=self.TID),
        ])

    def test_sweep_clears_beaded_and_superseded_items(self):
        self._seed_sweep_ledger()
        svc = self._make_service(now_fn=lambda: NOW)
        res = _tr.pre_rotation_sweep(self.TID, "proj_1", service=svc, now=NOW)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["thread_id"], self.TID)
        self.assertEqual(res["project_id"], "proj_1")
        self.assertEqual(res["cleared_cards"], 2)      # beaded A + superseded B
        self.assertEqual(res["cleared_commitments"], 1)  # resolution-tracked X
        self.assertEqual(res["llm_tokens_used"], 0)
        remaining = {entry["id"]: entry for entry in res["remaining_unbeaded"]}
        self.assertEqual(set(remaining), {"cmt_sw_card_c", "cmt_sw_y"})
        self.assertTrue(remaining["cmt_sw_card_c"]["is_card"])
        self.assertFalse(remaining["cmt_sw_y"]["is_card"])
        self.assertEqual(remaining["cmt_sw_card_c"]["title"], "Sign off the churn report")
        # ledger state: cleared records are resolved, genuine work stays open
        rec_a = _task_ledger.get_commitment("cmt_sw_card_a", path=self.task_ledger_path)
        rec_b = _task_ledger.get_commitment("cmt_sw_card_b", path=self.task_ledger_path)
        rec_x = _task_ledger.get_commitment("cmt_sw_x", path=self.task_ledger_path)
        rec_c = _task_ledger.get_commitment("cmt_sw_card_c", path=self.task_ledger_path)
        rec_y = _task_ledger.get_commitment("cmt_sw_y", path=self.task_ledger_path)
        self.assertEqual(rec_a["status"], "resolved")
        self.assertIn("wp-sweep9", rec_a["resolution"])
        self.assertEqual(rec_b["status"], "resolved")
        self.assertIn("Superseded", rec_b["resolution"])
        self.assertEqual(rec_x["status"], "resolved")
        self.assertEqual(rec_c["status"], "open")
        self.assertEqual(rec_y["status"], "open")

    def test_sweep_is_idempotent(self):
        self._seed_sweep_ledger()
        svc = self._make_service(now_fn=lambda: NOW)
        first = _tr.pre_rotation_sweep(self.TID, "proj_1", service=svc, now=NOW)
        self.assertEqual(first["cleared_cards"], 2)
        self.assertEqual(first["cleared_commitments"], 1)
        second = _tr.pre_rotation_sweep(self.TID, "proj_1", service=svc, now=NOW)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["cleared_cards"], 0)
        self.assertEqual(second["cleared_commitments"], 0)
        self.assertEqual(
            {entry["id"] for entry in second["remaining_unbeaded"]},
            {"cmt_sw_card_c", "cmt_sw_y"},
        )

    def test_sweep_singleton_lookup_and_edge_cases(self):
        self._seed_sweep_ledger()
        svc = self._make_service(now_fn=lambda: NOW)
        # the default path resolves the service singleton itself
        with mock.patch.object(_tr, "get_task_recovery_service", return_value=svc):
            res = _tr.pre_rotation_sweep(self.TID, now=NOW)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["cleared_cards"], 2)
        self.assertEqual(res["project_id"], "")
        # an unknown thread sweeps nothing and breaks nothing
        ghost = _tr.pre_rotation_sweep("harness:ghost-thread", "proj_1", service=svc, now=NOW)
        self.assertTrue(ghost["ok"], ghost)
        self.assertEqual(ghost["cleared_cards"], 0)
        self.assertEqual(ghost["cleared_commitments"], 0)
        self.assertEqual(ghost["remaining_unbeaded"], [])
        # a missing thread id is a clean error, never an exception
        bad = _tr.pre_rotation_sweep("", service=svc, now=NOW)
        self.assertFalse(bad["ok"])
        self.assertIn("thread_id", bad["error"])


if __name__ == "__main__":
    unittest.main()