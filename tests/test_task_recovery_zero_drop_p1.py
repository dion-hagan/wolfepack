#!/usr/bin/env python3
"""Hermetic Phase-1 suite for the wp-4y0.25 Zero-Drop root-cause fixes.

Covers:
1. RC1 - #den dead-end: manual dismiss_drop/resolve_drop/dismiss_drops service
   methods (persistence, idempotency, project fencing) plus scan Stage 2.6
   card-TTL and archived-source-thread dismissal of den rows.
2. RC2 - commitments that left the ledger open state reconcile their stale open
   drop rows in Stage 2.5 (Bead-linked recovers the row, resolved closes it).
3. RC3 - #den bridge commitments reconcile from the aggregated Bridge state
   (acknowledged/replied/dismissed): rows recover via bridge_den_state and no
   new drop is ever created for a consumed den memo.
4. KPI separation - closed rows never drag the Zero-Drop KPI down; the den
   pending queue is counted apart from real project recovery.
5. HTTP - the drop dismiss/resolve/bulk-dismiss endpoints under
   /api/task-recovery and the /api/tasks alias: payload validation, auth
   fencing, DEMO_MODE, the 400/403/404/409 mapping and the new status and
   cockpit KPI keys.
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

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _srv  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import task_recovery as _tr  # noqa: E402

_ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
NOW = datetime.datetime(2026, 12, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _z(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    path.write_text(text, encoding="utf-8", newline="\n")


def _drop_row(drop_id, dedup_key, *, status="open", project_id="", project_slug="",
              origin=None, is_card=False, commitment_id="", bridge_id="",
              source_thread_id="", resurfaced_to=None, summary="seeded drop",
              recovered_bead_id=None):
    """One Day-0 shaped drops-ledger row for seeding."""
    origin_dt = origin if origin is not None else NOW - datetime.timedelta(hours=1)
    row = {
        "id": drop_id,
        "dedup_key": dedup_key,
        "detected_at": _z(origin_dt),
        "origin_at": _z(origin_dt),
        "recovered_at": _z(NOW) if status == "recovered" else None,
        "project_slug": project_slug,
        "project_id": project_id,
        "source_thread_id": source_thread_id,
        "source_shift": None,
        "drop_cause": "unbeaded_commitment",
        "summary": summary,
        "status": status,
        "recovery_mode": "manual" if status == "recovered" else None,
        "recovered_bead_id": recovered_bead_id,
        "bridge_id": bridge_id,
        "latency_min": None,
    }
    if is_card:
        row["is_card"] = True
        row["card_kind"] = "decision_card"
        row["card_key"] = "card_key_" + drop_id
    if commitment_id:
        row["commitment_id"] = commitment_id
    if resurfaced_to:
        row["resurfaced_to_thread_id"] = resurfaced_to
    return row


class _IsolatedRecoveryMixin:
    """Per-test temp directory and full env + singleton isolation."""

    def _setup_recovery_env(self):
        self._tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-zdr-p1-")).resolve()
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
        self.addCleanup(setattr, _srv, "_CRON_SCHEDULER", getattr(_srv, "_CRON_SCHEDULER", None))
        self.addCleanup(setattr, _srv, "DEMO_MODE", getattr(_srv, "DEMO_MODE", False))
        _srv.DEMO_MODE = False
        _srv._CRON_SCHEDULER = None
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


class TestZeroDropServiceClosures(_IsolatedRecoveryMixin, unittest.TestCase):
    """RC1 service level: dismiss_drop / resolve_drop / dismiss_drops."""

    def setUp(self):
        self._setup_recovery_env()

    def _seed(self, rows):
        _write_jsonl(self.drops_ledger_path, rows)

    def _rows_by_id(self):
        return {r["id"]: r for r in _tr.load_drops_ledger(self.drops_ledger_path)}

    def test_dismiss_drop_persists_terminal_state(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True,
                      source_thread_id="harness:den-live"),
            _drop_row("drop-proj-1", "commitment:p1", project_id="proj_1",
                      project_slug="wolfepack"),
        ])
        res = svc.dismiss_drop("drop-den-1", reason="audit sweep")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["action"], "dismissed")
        self.assertEqual(res["kpi"]["dismissed_count"], 1)
        self.assertEqual(res["kpi"]["closed_count"], 1)
        self.assertEqual(res["kpi"]["open_drops"], 1)
        rows = self._rows_by_id()
        row = rows["drop-den-1"]
        self.assertEqual(row["status"], "dismissed")
        self.assertRegex(row["resolved_at"], _ISO_UTC_Z_RE)
        self.assertEqual(row["resolution_reason"], "audit sweep")
        self.assertEqual(row["resolution_via"], "manual_dismissed")
        self.assertEqual(rows["drop-proj-1"]["status"], "open")
        summary = _tr.load_summary(self.drops_summary_path)
        self.assertEqual(summary["dismissed_count"], 1)
        self.assertEqual(summary["closed_count"], 1)
        self.assertEqual(summary["unrecovered"], 1)

    def test_dismiss_drop_is_idempotent(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([_drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True)])
        first = svc.dismiss_drop("drop-den-1", reason="sweep")
        self.assertEqual(first["count"], 1)
        resolved_at = self._rows_by_id()["drop-den-1"]["resolved_at"]
        second = svc.dismiss_drop("drop-den-1", reason="sweep again")
        self.assertTrue(second["ok"])
        self.assertEqual(second["count"], 0)
        self.assertTrue(second["already_closed"])
        row = self._rows_by_id()["drop-den-1"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolved_at"], resolved_at)  # first closure sticks

    def test_dismiss_drop_not_found_and_already_recovered(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-rec-1", "bridge:b-rec", project_id="proj_1",
                      status="recovered", recovered_bead_id="wp-zdr1"),
        ])
        missing = svc.dismiss_drop("drop-ghost", reason="x")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "not_found")
        rec = svc.dismiss_drop("drop-rec-1", reason="x")
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["code"], "already_recovered")
        # the recovered row is untouched
        self.assertEqual(self._rows_by_id()["drop-rec-1"]["status"], "recovered")

    def test_dismiss_drop_accepts_dedup_key(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([_drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True)])
        res = svc.dismiss_drop("card:den-1", reason="by dedup key")
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(self._rows_by_id()["drop-den-1"]["status"], "dismissed")

    def test_resolve_drop_plain_and_with_bead(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-a", "commitment:a", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("drop-b", "commitment:b", project_id="proj_1", project_slug="wolfepack"),
        ])
        plain = svc.resolve_drop("drop-a", reason="handled by hand")
        self.assertTrue(plain["ok"])
        row_a = self._rows_by_id()["drop-a"]
        self.assertEqual(row_a["status"], "resolved")
        self.assertEqual(row_a["resolution_via"], "manual_resolved")
        beaded = svc.resolve_drop("drop-b", bead_id="wp-zdr1")
        self.assertTrue(beaded["ok"])
        row_b = self._rows_by_id()["drop-b"]
        self.assertEqual(row_b["status"], "recovered")
        self.assertEqual(row_b["recovered_bead_id"], "wp-zdr1")
        summary = _tr.load_summary(self.drops_summary_path)
        self.assertEqual(summary["resolved_count"], 1)
        self.assertEqual(summary["recovered_total"], 1)
        self.assertEqual(summary["recovery_rate_pct"], 100.0)

    def test_bulk_dismiss_by_ids_with_skips(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-p1", "commitment:p1", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("drop-p2", "commitment:p2", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True),
            _drop_row("drop-rec", "bridge:rec", project_id="proj_1",
                      status="recovered", recovered_bead_id="wp-zdr2"),
        ])
        res = svc.dismiss_drops(
            drop_ids=["drop-p1", "drop-p2", "drop-den-1", "drop-rec", "drop-ghost"],
            reason="weekly sweep",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["count"], 3)
        self.assertEqual({c["id"] for c in res["changed"]},
                         {"drop-p1", "drop-p2", "drop-den-1"})
        skip_map = {s["drop_id"]: s["reason"] for s in res["skipped"]}
        self.assertEqual(skip_map["drop-rec"], "already_recovered")
        self.assertEqual(skip_map["drop-ghost"], "not_found")
        rows = self._rows_by_id()
        for rid in ("drop-p1", "drop-p2", "drop-den-1"):
            self.assertEqual(rows[rid]["status"], "dismissed")
            self.assertEqual(rows[rid]["resolution_via"], "bulk_dismissed")
            self.assertEqual(rows[rid]["resolution_reason"], "weekly sweep")
        self.assertEqual(res["kpi"]["dismissed_count"], 3)

    def test_bulk_scope_den_only_open(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True),
            _drop_row("drop-den-2", "bridge:den-2", project_id=""),
            _drop_row("drop-den-3", "bridge:den-3", project_id="den", status="dismissed"),
            _drop_row("drop-proj", "commitment:p", project_id="proj_1", project_slug="wolfepack"),
        ])
        res = svc.dismiss_drops(project_id="den", reason="den sweep")
        self.assertEqual(res["count"], 2)
        skip_map = {s["drop_id"]: s["reason"] for s in res["skipped"]}
        self.assertEqual(skip_map["drop-den-3"], "already_closed")
        rows = self._rows_by_id()
        self.assertEqual(rows["drop-den-1"]["status"], "dismissed")
        self.assertEqual(rows["drop-den-2"]["status"], "dismissed")
        self.assertEqual(rows["drop-proj"]["status"], "open")
        # second pass: nothing left to close in den scope
        again = svc.dismiss_drops(scope="den")
        self.assertEqual(again["count"], 0)
        self.assertEqual(len(again["skipped"]), 3)

    def test_bulk_validation_errors(self):
        svc = self._make_service(now_fn=lambda: NOW)
        with self.assertRaises(ValueError):
            svc.dismiss_drops()
        with self.assertRaises(ValueError):
            svc.dismiss_drops(drop_ids="drop-p1")
        with self.assertRaises(ValueError):
            svc.dismiss_drops(drop_ids=["drop-p1"] * (_tr.MAX_BULK_DROP_IDS + 1))
        with self.assertRaises(ValueError):
            svc.dismiss_drops(drop_ids=["drop-p1"], action="explode")

    def test_fencing_project_actor_and_den_rows(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-p1", "commitment:p1", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("drop-p2", "commitment:p2", project_id="proj_2", project_slug="other"),
            _drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True),
        ])
        denied_bulk = svc.dismiss_drops(
            drop_ids=["drop-p2", "drop-den-1"], actor_project_id="proj_1"
        )
        self.assertEqual(denied_bulk["count"], 0)
        skip_map = {s["drop_id"]: s["reason"] for s in denied_bulk["skipped"]}
        self.assertEqual(skip_map["drop-p2"], "cross_project_denied")
        self.assertEqual(skip_map["drop-den-1"], "cross_project_denied")
        denied_single = svc.dismiss_drop("drop-p2", actor_project_id="proj_1")
        self.assertFalse(denied_single["ok"])
        self.assertEqual(denied_single["code"], "cross_project_denied")
        allowed = svc.dismiss_drop("drop-p1", actor_project_id="proj_1")
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["count"], 1)
        # den rows belong to Den Lead + Human: a fenced actor is always refused
        den_refused = svc.dismiss_drop("drop-den-1", actor_project_id="proj_1")
        self.assertEqual(den_refused["code"], "cross_project_denied")
        # unrestricted (human/Den Lead) actor closes the den row
        den_ok = svc.dismiss_drop("drop-den-1")
        self.assertEqual(den_ok["count"], 1)

    def test_closed_rows_never_drag_the_kpi(self):
        svc = self._make_service(now_fn=lambda: NOW)
        self._seed([
            _drop_row("drop-rec", "commitment:r", project_id="proj_1",
                      status="recovered", recovered_bead_id="wp-zdr3"),
            _drop_row("drop-dis", "commitment:d", project_id="proj_1", status="dismissed"),
            _drop_row("drop-res", "commitment:s", project_id="proj_1", status="resolved"),
        ])
        summary = _tr.compute_summary(_tr.load_drops_ledger(self.drops_ledger_path), now=NOW)
        self.assertEqual(summary["dropped_total"], 3)
        self.assertEqual(summary["closed_count"], 2)
        self.assertEqual(summary["dismissed_count"], 1)
        self.assertEqual(summary["resolved_count"], 1)
        self.assertEqual(summary["unrecovered"], 0)
        self.assertEqual(summary["recovery_rate_pct"], 100.0)
        self.assertEqual(summary["project_recovery_rate_pct"], 100.0)
class TestZeroDropKpiSeparation(unittest.TestCase):
    """KPI separation: closed rows never drag; den queue counted apart."""

    def test_summary_separates_den_queue_from_project_recovery(self):
        rows = [
            _drop_row("d1", "commitment:c1", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("d2", "commitment:c2", project_id="proj_1", project_slug="wolfepack",
                      status="recovered", recovered_bead_id="wp-zdr4"),
            _drop_row("d3", "card:c3", project_id="den", is_card=True),
            _drop_row("d4", "bridge:c4", project_id="den", status="dismissed"),
            _drop_row("d5", "bridge:c5", project_id=""),
        ]
        summary = _tr.compute_summary(rows, now=NOW)
        # backward-compatible Day-0 keys all still present
        for key in ("dropped_24h", "dropped_total", "recovered_total", "unrecovered",
                    "recovery_rate_pct", "open_drops", "zero_drop_streak_hours",
                    "mean_recovery_min", "per_shift", "shift_attribution"):
            self.assertIn(key, summary, key)
        self.assertEqual(summary["dropped_total"], 5)
        self.assertEqual(summary["recovered_total"], 1)
        self.assertEqual(summary["unrecovered"], 3)
        self.assertEqual(summary["dismissed_count"], 1)
        self.assertEqual(summary["closed_count"], 1)
        # rate denominator excludes the deliberately closed row: 1 of 4
        self.assertEqual(summary["recovery_rate_pct"], 25.0)
        # den queue separated from project recovery
        self.assertEqual(summary["den_open_drops_count"], 2)
        self.assertEqual(summary["den_pending_cards_count"], 1)
        self.assertEqual(summary["project_open_drops_count"], 1)
        self.assertEqual([r["id"] for r in summary["project_open_drops"]], ["d1"])
        self.assertEqual(summary["project_recovery_rate_pct"], 50.0)

    def test_clean_project_reports_one_hundred_percent(self):
        rows = [
            _drop_row("d1", "commitment:c1", project_id="proj_1",
                      status="recovered", recovered_bead_id="wp-zdr5"),
            _drop_row("d2", "card:c2", project_id="den", is_card=True, status="dismissed"),
            _drop_row("d3", "commitment:c3", project_id="proj_1", status="resolved"),
        ]
        summary = _tr.compute_summary(rows, now=NOW)
        self.assertEqual(summary["unrecovered"], 0)
        self.assertEqual(summary["recovery_rate_pct"], 100.0)
        self.assertEqual(summary["project_recovery_rate_pct"], 100.0)
        self.assertEqual(summary["den_open_drops_count"], 0)
        self.assertEqual(summary["project_open_drops"], [])
class TestZeroDropCardTtlConfig(_IsolatedRecoveryMixin, unittest.TestCase):
    """card_ttl_hours: default, validation bounds, persistence, fallback."""

    def setUp(self):
        self._setup_recovery_env()

    def test_default_and_bounds(self):
        self.assertEqual(_tr.DEFAULT_RECOVERY_CONFIG["card_ttl_hours"], 72.0)
        cleaned = _tr.validate_config_updates({"card_ttl_hours": 120})
        self.assertEqual(cleaned["card_ttl_hours"], 120.0)
        for edge in (1.0, 720.0):
            self.assertEqual(
                _tr.validate_config_updates({"card_ttl_hours": edge})["card_ttl_hours"], edge
            )
        for bad in (0.5, 721.0, "x", True, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                _tr.validate_config_updates({"card_ttl_hours": bad})

    def test_persistence_and_invalid_fallback(self):
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "card_ttl_hours": 100}, self.recovery_config_path
        )
        self.assertEqual(
            _tr.load_config(self.recovery_config_path)["card_ttl_hours"], 100.0
        )
        # an out-of-range stored value falls back to the default on load
        self.recovery_config_path.write_text(
            json.dumps({"card_ttl_hours": -5}), encoding="utf-8", newline="\n"
        )
        self.assertEqual(
            _tr.load_config(self.recovery_config_path)["card_ttl_hours"], 72.0
        )

    def test_update_config_roundtrip_without_scheduler(self):
        svc = self._make_service(now_fn=lambda: NOW)
        merged = svc.update_config({"card_ttl_hours": 96})
        self.assertEqual(merged["card_ttl_hours"], 96.0)
        self.assertEqual(svc.get_config()["card_ttl_hours"], 96.0)
        self.assertEqual(
            _tr.load_config(self.recovery_config_path)["card_ttl_hours"], 96.0
        )
class TestZeroDropScanReconciliation(_IsolatedRecoveryMixin, unittest.TestCase):
    """Scan stages reconcile stale drops: RC1 stage 2.6, RC2 stage 2.5, RC3 stage 2."""

    def setUp(self):
        self._setup_recovery_env()
        # deterministic: no auto-filing during reconciliation tests
        _tr.save_config(
            {**_tr.DEFAULT_RECOVERY_CONFIG, "auto_file_beads": False},
            self.recovery_config_path,
        )

    def _rows_by_key(self):
        return {r.get("dedup_key"): r for r in _tr.load_drops_ledger(self.drops_ledger_path)}

    def test_den_card_past_ttl_is_dismissed_by_scan(self):
        svc = self._make_service(now_fn=lambda: NOW)
        stale = NOW - datetime.timedelta(hours=100)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-den-ttl", "card:den-ttl", project_id="den", is_card=True,
                      origin=stale, source_thread_id="harness:den-live"),
        ])
        res = svc.run_scan(dry_run=False, now=NOW)
        self.assertTrue(res["ok"])
        row = self._rows_by_key()["card:den-ttl"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolution_via"], "den_card_ttl")
        self.assertIn("card TTL", row["resolution_reason"])
        audits = [a for a in res["reconciled"] if a.get("id") == "drop-den-ttl"]
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["via"], "den_card_ttl")
        self.assertEqual(res["newly_detected"], [])
        self.assertEqual(res["open_drops"], [])
        summary = res["summary"]
        self.assertEqual(summary["dismissed_count"], 1)
        self.assertEqual(summary["unrecovered"], 0)
        self.assertEqual(summary["recovery_rate_pct"], 100.0)
        self.assertEqual(summary["den_pending_cards_count"], 0)

    def test_den_card_within_ttl_stays_open(self):
        svc = self._make_service(now_fn=lambda: NOW)
        fresh = NOW - datetime.timedelta(hours=1)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-den-fresh", "card:den-fresh", project_id="den", is_card=True,
                      origin=fresh, source_thread_id="harness:den-live"),
        ])
        res = svc.run_scan(dry_run=False, now=NOW)
        row = self._rows_by_key()["card:den-fresh"]
        self.assertEqual(row["status"], "open")
        self.assertEqual(res["reconciled"], [])
        self.assertEqual(len(res["open_drops"]), 1)
        self.assertEqual(res["summary"]["unrecovered"], 1)
        self.assertEqual(res["summary"]["recovery_rate_pct"], 0.0)

    def test_den_archived_source_thread_is_dismissed(self):
        svc = self._make_service(
            now_fn=lambda: NOW,
            sessions_lister=lambda: [],
            archived_ids_getter=lambda: {"harness:den-gone"},
        )
        origin = NOW - datetime.timedelta(hours=2)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-den-arch", "bridge:den-arch", project_id="den",
                      origin=origin, source_thread_id="harness:den-gone"),
            _drop_row("drop-den-live", "bridge:den-live", project_id="den",
                      origin=origin, source_thread_id="harness:den-alive"),
            _drop_row("drop-den-resurf", "card:den-resurf", project_id="den", is_card=True,
                      origin=origin, source_thread_id="harness:den-gone",
                      resurfaced_to="harness:den-alive"),
        ])
        res = svc.run_scan(dry_run=False, now=NOW)
        rows = self._rows_by_key()
        self.assertEqual(rows["bridge:den-arch"]["status"], "dismissed")
        self.assertEqual(rows["bridge:den-arch"]["resolution_via"], "den_thread_archived")
        # source thread still live -> untouched
        self.assertEqual(rows["bridge:den-live"]["status"], "open")
        # resurfaced to a live thread -> survives the archived source
        self.assertEqual(rows["card:den-resurf"]["status"], "open")
        self.assertEqual(res["summary"]["dismissed_count"], 1)
        self.assertEqual(res["summary"]["unrecovered"], 2)

    def test_resolved_commitment_reconciles_its_open_drop(self):
        svc = self._make_service(now_fn=lambda: NOW)
        cmt = _task_ledger.record_commitment(
            title="Ship the routing chart",
            kind="commitment",
            summary="Promised chart polish.",
            project_id="proj_1",
            thread_id="harness:zdr-t1",
            path=self.task_ledger_path,
        )
        cid = cmt["id"]
        origin = NOW - datetime.timedelta(hours=3)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-rc2", "commitment:" + cid, project_id="proj_1",
                      project_slug="wolfepack", origin=origin,
                      source_thread_id="harness:zdr-t1", commitment_id=cid),
        ])
        _task_ledger.update_commitment(
            cid, status="resolved", resolution="Handled directly in shift review.",
            path=self.task_ledger_path,
        )
        res = svc.run_scan(dry_run=False, now=NOW)
        row = self._rows_by_key()["commitment:" + cid]
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolution_via"], "commitment_ledger")
        self.assertIn("resolved in the task ledger", row["resolution_reason"])
        audits = [a for a in res["reconciled"] if a.get("id") == "drop-rc2"]
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["via"], "commitment_ledger")
        self.assertEqual(res["summary"]["resolved_count"], 1)
        self.assertEqual(res["summary"]["unrecovered"], 0)
        # idempotent: a second scan finds nothing left to reconcile
        res2 = svc.run_scan(dry_run=False, now=NOW)
        self.assertEqual(res2["reconciled"], [])
        self.assertEqual(self._rows_by_key()["commitment:" + cid]["status"], "resolved")

    def test_bead_linked_commitment_recovery_closes_the_drop(self):
        svc = self._make_service(now_fn=lambda: NOW)
        cmt = _task_ledger.record_commitment(
            title="Follow up on the launch note",
            kind="commitment",
            project_id="proj_1",
            thread_id="harness:zdr-t2",
            path=self.task_ledger_path,
        )
        cid = cmt["id"]
        origin = NOW - datetime.timedelta(hours=3)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-rc2b", "commitment:" + cid, project_id="proj_1",
                      origin=origin, commitment_id=cid,
                      source_thread_id="harness:zdr-t2"),
        ])
        _task_ledger.update_commitment(cid, status="resolved", bead_id="wp-zdr6",
                                       path=self.task_ledger_path)
        res = svc.run_scan(dry_run=False, now=NOW)
        row = self._rows_by_key()["commitment:" + cid]
        self.assertEqual(row["status"], "recovered")
        self.assertEqual(row["recovered_bead_id"], "wp-zdr6")
        audits = [a for a in res["reconciled"] if a.get("id") == "drop-rc2b"]
        self.assertEqual(audits[0]["via"], "commitment_ledger")
        self.assertEqual(res["summary"]["recovered_total"], 1)
        self.assertEqual(res["summary"]["recovery_rate_pct"], 100.0)

    def test_open_commitment_drop_row_is_left_alone(self):
        svc = self._make_service(now_fn=lambda: NOW)
        cmt = _task_ledger.record_commitment(
            title="Still-pending obligation",
            kind="commitment",
            project_id="proj_1",
            thread_id="harness:zdr-t3",
            path=self.task_ledger_path,
        )
        cid = cmt["id"]
        origin = NOW - datetime.timedelta(hours=3)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-open", "commitment:" + cid, project_id="proj_1",
                      origin=origin, commitment_id=cid,
                      source_thread_id="harness:zdr-t3"),
        ])
        res = svc.run_scan(dry_run=False, now=NOW)
        rows = _tr.load_drops_ledger(self.drops_ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "open")
        self.assertEqual(res["reconciled"], [])
        self.assertEqual(res["summary"]["unrecovered"], 1)

    def test_den_bridge_resolved_states_reconcile_and_never_refile(self):
        def _den_inbox(pid, status="all", limit=200):
            if pid != "den":
                return []
            return [
                {"id": "brg-zdr-ack", "kind": "memo", "to_project_id": "den",
                 "subject": "Den routing memo acknowledged", "status": "acknowledged",
                 "created_at": "2026-12-22T09:00:00Z"},
                {"id": "brg-zdr-reply", "kind": "dispatch", "to_project_id": "den",
                 "subject": "Den dispatch handled", "status": "replied",
                 "reply_text": "Handled - tracked in wp-zdr7",
                 "created_at": "2026-12-22T09:00:00Z"},
                {"id": "brg-zdr-dismiss", "kind": "memo", "to_project_id": "den",
                 "subject": "Den memo dismissed as noise", "status": "dismissed",
                 "created_at": "2026-12-22T09:00:00Z"},
                {"id": "brg-zdr-unread", "kind": "memo", "to_project_id": "den",
                 "subject": "Den memo still unread", "status": "unread",
                 "created_at": "2026-12-22T09:00:00Z"},
            ]

        svc = self._make_service(now_fn=lambda: NOW, bridge_inbox_lister=_den_inbox)
        made = {}
        seeds = (
            ("ack", "bridge_memo", "brg-zdr-ack", "Den routing memo follow-up"),
            ("reply", "bridge_dispatch", "brg-zdr-reply", "Den dispatch follow-up"),
            ("dismiss", "bridge_memo", "brg-zdr-dismiss", "Den dismissed memo follow-up"),
            ("unread", "bridge_memo", "brg-zdr-unread", "Den unread memo follow-up"),
        )
        for key, kind, bridge_id, title in seeds:
            made[key] = _task_ledger.record_commitment(
                title=title, kind=kind, summary="Seeded for RC3 reconciliation.",
                project_id="den", thread_id="harness:zdr-den", bridge_id=bridge_id,
                path=self.task_ledger_path,
            )
        origin = NOW - datetime.timedelta(hours=3)
        rows = []
        for i, (key, _kind, bridge_id, _title) in enumerate(seeds, start=1):
            cid = made[key]["id"]
            rows.append(_drop_row(
                "drop-rc3-%d" % i, "commitment:" + cid, project_id="den",
                origin=origin, source_thread_id="harness:zdr-den",
                commitment_id=cid, bridge_id=bridge_id,
            ))
        _write_jsonl(self.drops_ledger_path, rows)

        res = svc.run_scan(dry_run=False, now=NOW)
        by_key = self._rows_by_key()
        # acknowledged / replied / dismissed den obligations reconcile as recovered
        for key in ("ack", "reply", "dismiss"):
            row = by_key["commitment:" + made[key]["id"]]
            self.assertEqual(row["status"], "recovered", key)
        # the replied one carried a Bead id in the bridge reply text
        reply_row = by_key["commitment:" + made["reply"]["id"]]
        self.assertEqual(reply_row["recovered_bead_id"], "wp-zdr7")
        # the unread one is still pending: untouched, still open
        unread_row = by_key["commitment:" + made["unread"]["id"]]
        self.assertEqual(unread_row["status"], "open")
        # stage 1 never files a den bridge drop and no row count changed
        self.assertNotIn("bridge:brg-zdr-ack", by_key)
        self.assertNotIn("bridge:brg-zdr-unread", by_key)
        ledger = _tr.load_drops_ledger(self.drops_ledger_path)
        self.assertEqual(len(ledger), 4)
        self.assertEqual(len(res["reconciled"]), 3)
        self.assertEqual(res["summary"]["recovered_total"], 3)
        self.assertEqual(res["summary"]["unrecovered"], 1)

    def test_dry_run_persists_nothing(self):
        svc = self._make_service(now_fn=lambda: NOW)
        stale = NOW - datetime.timedelta(hours=100)
        _write_jsonl(self.drops_ledger_path, [
            _drop_row("drop-den-dry", "card:den-dry", project_id="den", is_card=True,
                      origin=stale, source_thread_id="harness:den-live"),
        ])
        res = svc.run_scan(dry_run=True, now=NOW)
        self.assertTrue(res["dry_run"])
        rows = _tr.load_drops_ledger(self.drops_ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "open")
class TestZeroDropHTTP(_IsolatedRecoveryMixin, unittest.TestCase):
    """HTTP surface: dismiss/resolve single + bulk-dismiss, auth fencing."""

    def setUp(self):
        self._setup_recovery_env()
        self.base_url = self._start_server()

    def _start_server(self):
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        t = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()

        def _stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(_stop)
        return "http://127.0.0.1:%d" % port

    @staticmethod
    def _req(base, method, path, body=None, timeout=10.0, headers=None):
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

    def _seed(self, rows):
        _write_jsonl(self.drops_ledger_path, rows)

    def _rows_by_id(self):
        return {r["id"]: r for r in _tr.load_drops_ledger(self.drops_ledger_path)}

    def _agent_headers(self, tid, **kw):
        tok = _srv._issue_thread_token(tid, **kw)
        return {"Authorization": "Bearer " + tok}

    def test_single_dismiss_resolve_and_aliases(self):
        self._seed([
            _drop_row("drop-a", "commitment:a", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("drop-b", "card:den-b", project_id="den", is_card=True),
            _drop_row("drop-c", "bridge:c", project_id="proj_1",
                      status="recovered", recovered_bead_id="wp-zdr8"),
        ])
        st, body = self._req(self.base_url, "POST", "/api/task-recovery/drops/drop-a/dismiss",
                             {"reason": "stale"})
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["action"], "dismissed")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["kpi"]["dismissed_count"], 1)
        row = self._rows_by_id()["drop-a"]
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["resolution_via"], "manual_dismissed")

        # alias + idempotent repeat
        st, body = self._req(self.base_url, "POST", "/api/tasks/drops/drop-a/dismiss",
                             {"reason": "again"})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 0)
        self.assertTrue(body["already_closed"])

        # already-recovered -> 409
        st, body = self._req(self.base_url, "POST", "/api/tasks/drops/drop-c/dismiss", {})
        self.assertEqual(st, 409, body)
        self.assertEqual(body.get("code"), "already_recovered")

        # unknown id -> 404
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/drop-ghost/dismiss", {})
        self.assertEqual(st, 404, body)
        self.assertEqual(body.get("code"), "not_found")

        # resolve alias on the den row
        st, body = self._req(self.base_url, "POST", "/api/tasks/drops/drop-b/resolve",
                             {"reason": "handled by den lead"})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["action"], "resolved")
        row = self._rows_by_id()["drop-b"]
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolution_via"], "manual_resolved")

        summary = _tr.load_summary(self.drops_summary_path)
        self.assertEqual(summary["dismissed_count"], 1)
        self.assertEqual(summary["resolved_count"], 1)
        self.assertTrue(self.drops_summary_path.is_file())

    def test_bulk_dismiss_ids_scope_and_resolve(self):
        self._seed([
            _drop_row("drop-den-c1", "card:den-c1", project_id="den", is_card=True),
            _drop_row("drop-den-b1", "bridge:den-b1", project_id=""),
            _drop_row("drop-proj-1", "commitment:p1", project_id="proj_1",
                      project_slug="wolfepack"),
            _drop_row("drop-den-rec", "bridge:den-rec", project_id="den",
                      status="recovered", recovered_bead_id="wp-zdr9"),
        ])
        st, body = self._req(
            self.base_url, "POST", "/api/task-recovery/drops/bulk-dismiss",
            {"project_id": "den", "only_open": True, "reason": "audit sweep"},
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 2)
        skip_map = {s["drop_id"]: s["reason"] for s in body["skipped"]}
        self.assertEqual(skip_map["drop-den-rec"], "already_recovered")
        rows = self._rows_by_id()
        self.assertEqual(rows["drop-den-c1"]["status"], "dismissed")
        self.assertEqual(rows["drop-den-c1"]["resolution_via"], "bulk_dismissed")
        self.assertEqual(rows["drop-den-b1"]["status"], "dismissed")
        self.assertEqual(rows["drop-proj-1"]["status"], "open")

        # alias with explicit ids: one fresh, one already closed, one ghost
        st, body = self._req(
            self.base_url, "POST", "/api/tasks/drops/bulk-dismiss",
            {"drop_ids": ["drop-proj-1", "drop-den-c1", "drop-ghost"]},
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 1)
        skip_map = {s["drop_id"]: s["reason"] for s in body["skipped"]}
        self.assertEqual(skip_map["drop-den-c1"], "already_closed")
        self.assertEqual(skip_map["drop-ghost"], "not_found")
        self.assertEqual(self._rows_by_id()["drop-proj-1"]["status"], "dismissed")

        # bulk resolve action
        self._seed([
            _drop_row("drop-proj-2", "commitment:p2", project_id="proj_1",
                      project_slug="wolfepack"),
        ])
        st, body = self._req(
            self.base_url, "POST", "/api/task-recovery/drops/bulk-dismiss",
            {"drop_ids": ["drop-proj-2"], "action": "resolve"},
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["action"], "resolved")
        self.assertEqual(body["count"], 1)
        self.assertEqual(self._rows_by_id()["drop-proj-2"]["status"], "resolved")

    def test_bulk_payload_validation(self):
        cases = [
            ({}, "drop_ids or project_id is required"),
            ({"bogus": 1}, "unknown drop action option"),
            ({"drop_ids": "drop-x"}, "drop_ids must be a list"),
            ({"drop_ids": [""]}, "non-empty strings"),
            ({"drop_ids": ["drop-x"] * (_tr.MAX_BULK_DROP_IDS + 1)}, "may not exceed"),
            ({"project_id": "den", "reason": 5}, "reason must be a string"),
            ({"project_id": "den", "action": "explode"}, "action must be dismiss or resolve"),
            ({"project_id": "den", "only_open": "yes"}, "only_open must be a boolean"),
        ]
        for payload, needle in cases:
            st, body = self._req(
                self.base_url, "POST", "/api/task-recovery/drops/bulk-dismiss", payload
            )
            self.assertEqual(st, 400, (payload, body))
            self.assertIn(needle, str(body.get("error", "")), payload)

        # invalid JSON body -> 400 from the route handler
        req = urllib.request.Request(
            self.base_url + "/api/task-recovery/drops/bulk-dismiss",
            data=b"{not json",
            method="POST",
            headers={
                _srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token(),
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.fail("expected 400 for invalid JSON, got %s" % resp.status)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)

    def test_auth_fencing(self):
        self._seed([
            _drop_row("drop-p1", "commitment:p1", project_id="proj_1", project_slug="wolfepack"),
            _drop_row("drop-p2", "commitment:p2", project_id="proj_2", project_slug="other"),
            _drop_row("drop-den-1", "card:den-1", project_id="den", is_card=True),
        ])
        # unauthenticated -> 401 at the central mutation gate
        st, body = self._req(self.base_url, "POST", "/api/task-recovery/drops/drop-p1/dismiss",
                             {}, headers={})
        self.assertEqual(st, 401, body)
        # invalid bearer token -> 401 invalid_thread_token
        st, body = self._req(self.base_url, "POST", "/api/task-recovery/drops/drop-p1/dismiss",
                             {}, headers={"Authorization": "Bearer " + "ab" * 32})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), "invalid_thread_token")

        # pups/workers/reviewers are refused on single and bulk routes
        for tier in ("pup", "worker", "reviewer"):
            hdrs = self._agent_headers("harness:zdr-http-" + tier, tier=tier,
                                       project_id="proj_test")
            st, body = self._req(self.base_url, "POST",
                                 "/api/task-recovery/drops/drop-p1/dismiss", {}, headers=hdrs)
            self.assertEqual(st, 403, (tier, body))
            self.assertEqual(body.get("code"), "pup_forbidden")
            st, body = self._req(self.base_url, "POST",
                                 "/api/task-recovery/drops/bulk-dismiss",
                                 {"project_id": "proj_1"}, headers=hdrs)
            self.assertEqual(st, 403, (tier, body))
            self.assertEqual(body.get("code"), "pup_forbidden")

        # Den Lead is unrestricted: closes den rows. The server fails closed on
        # unbound den_lead tokens (downgrades to pup), so bind the thread first.
        # resolve exactly where the server's load_den_lead() will look
        dl_path = _projects._resolve_den_lead_path()
        dl_backup = dl_path.read_text(encoding="utf-8") if dl_path.is_file() else None

        def _restore_dl():
            if dl_backup is None:
                try:
                    dl_path.unlink()
                except OSError:
                    pass
            else:
                dl_path.write_text(dl_backup, encoding="utf-8", newline="\n")

        self.addCleanup(_restore_dl)
        dl_path.parent.mkdir(parents=True, exist_ok=True)
        dl_path.write_text(
            json.dumps({"version": 1, "thread_id": "harness:zdr-denlead"}),
            encoding="utf-8", newline="\n",
        )
        dl_hdrs = self._agent_headers("harness:zdr-denlead", tier="den_lead", project_id="")
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/drop-den-1/dismiss",
                             {"reason": "den audit"}, headers=dl_hdrs)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 1)

        # project Alpha is fenced to its own project
        a1 = self._agent_headers("harness:zdr-alpha-1", tier="alpha", project_id="proj_1")
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/drop-p1/dismiss",
                             {"reason": "done"}, headers=a1)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 1)
        st, body = self._req(self.base_url, "POST",
                             "/api/tasks/drops/drop-p2/dismiss", {}, headers=a1)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        st, body = self._req(self.base_url, "POST",
                             "/api/tasks/drops/drop-den-1/dismiss", {}, headers=a1)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/bulk-dismiss",
                             {"project_id": "proj_2"}, headers=a1)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/bulk-dismiss",
                             {"project_id": "den"}, headers=a1)
        self.assertEqual(st, 403, body)
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/bulk-dismiss",
                             {"project_id": "proj_1"}, headers=a1)
        self.assertEqual(st, 200, body)
        # drop-p2 is still open (alpha could not touch it)
        self.assertEqual(self._rows_by_id()["drop-p2"]["status"], "open")

    def test_demo_mode_blocks_drop_mutations(self):
        self._seed([_drop_row("drop-demo", "commitment:demo", project_id="proj_1")])
        _srv.DEMO_MODE = True
        try:
            st, body = self._req(self.base_url, "POST",
                                 "/api/task-recovery/drops/drop-demo/dismiss", {})
            self.assertEqual(st, 403, body)
            self.assertEqual(body.get("error"), "demo_mode")
            st, _ = self._req(self.base_url, "GET", "/api/task-recovery/status")
            self.assertEqual(st, 200)
        finally:
            _srv.DEMO_MODE = False
        # once demo mode is off the mutation works again
        st, body = self._req(self.base_url, "POST",
                             "/api/task-recovery/drops/drop-demo/dismiss", {})
        self.assertEqual(st, 200, body)
        self.assertEqual(self._rows_by_id()["drop-demo"]["status"], "dismissed")

    def test_status_and_cockpit_expose_separated_kpis(self):
        self._seed([
            _drop_row("drop-den-dis", "card:den-dis", project_id="den", is_card=True,
                      status="dismissed"),
            _drop_row("drop-den-open", "card:den-open", project_id="den", is_card=True),
            _drop_row("drop-proj-open", "commitment:po", project_id="proj_1",
                      project_slug="wolfepack"),
            _drop_row("drop-proj-rec", "commitment:pr", project_id="proj_1",
                      project_slug="wolfepack", status="recovered",
                      recovered_bead_id="wp-zd10"),
        ])
        st, body = self._req(self.base_url, "GET", "/api/task-recovery/status")
        self.assertEqual(st, 200, body)
        self.assertEqual(body["dismissed_count"], 1)
        self.assertEqual(body["resolved_count"], 0)
        self.assertEqual(body["closed_count"], 1)
        self.assertEqual(body["den_open_drops_count"], 1)
        self.assertEqual(body["den_pending_cards_count"], 1)
        self.assertEqual(body["project_open_drops_count"], 1)
        self.assertEqual([r["id"] for r in body["project_open_drops"]], ["drop-proj-open"])
        # overall: 4 rows, 1 closed -> actionable 3, recovered 1 -> 33.3
        self.assertEqual(body["recovery_rate_pct"], 33.3)
        # project-only: 2 rows, 1 recovered -> 50.0
        self.assertEqual(body["project_recovery_rate_pct"], 50.0)
        self.assertIn("card_ttl_hours", body["config"])

        with mock.patch.object(
            _beads_store,
            "detect_beads_cli",
            return_value={"available": False, "path": None, "version": None,
                          "error": "mocked"},
        ):
            st, health = self._req(self.base_url, "GET", "/api/cockpit/health")
        self.assertEqual(st, 200, health)
        td = health["task_drops"]
        self.assertEqual(td["dismissed_count"], 1)
        self.assertEqual(td["closed_count"], 1)
        self.assertEqual(td["den_pending_cards_count"], 1)
        self.assertEqual(td["project_open_drops_count"], 1)
        self.assertEqual(td["project_recovery_rate_pct"], 50.0)


if __name__ == "__main__":
    unittest.main()