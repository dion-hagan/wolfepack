"""Hermetic tests for Safe Janitor's read-only Initiative Hygiene Audit phase (wp-4y0.2).

Covers:
  - Clean project (0 findings, checked_projects == 1)
  - Orphaned non-epic Beads (open / in_progress / blocked; closed & epics excluded)
  - Drifted Initiatives:
      * open / in_progress Initiative whose children are ALL closed -> closed
      * closed Initiative with >= 1 non-closed child -> reopen (open / in_progress)
      * open Initiative with >= 1 in_progress child -> in_progress
      * grandchild rollup & cycle safety
  - Missing ``.beads/`` graceful skip (zero errors/crashes, zero subprocesses)
  - Both ``dry_run=True`` and live runs expose structured counts + bounded samples
    in ``summary``, ``phases["initiatives"]``, ``get_status()["last_run"]``,
    and the audit JSONL without mutating Beads or consuming tick budget.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import janitor as _jan  # noqa: E402


class TestJanitorInitiativesAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-janitor-init-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.cfg_path = self.tmp / "janitor-config.json"
        self.audit_path = self.tmp / "janitor-audit.jsonl"
        self.now = time.time()

    def _make_service(self, *, projects, beads_by_cwd=None, omit_beads_adapter=False):
        wolfeden_conf = {"archived_ids": []}
        adapters = {
            "list_sessions": lambda: [],
            "read_config": lambda: dict(wolfeden_conf),
            "write_config": lambda patch: True,
            "load_projects_state": lambda: dict(projects),
            "load_den_lead": lambda: {},
            "active_provider_run_ids": lambda: set(),
            "unread_inbox_count": lambda pid: 0,
            "git_runner": lambda args, cwd, timeout: None,
        }
        if not omit_beads_adapter:
            mapping = dict(beads_by_cwd or {})

            def _loader(cwd):
                val = mapping.get(str(cwd))
                if callable(val):
                    return val(cwd)
                return val

            adapters["list_beads_for_project"] = _loader
        return _jan.JanitorService(
            config_path=self.cfg_path,
            audit_path=self.audit_path,
            adapters=adapters,
        )

    def _read_audit_lines(self):
        if not self.audit_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # -- 1. Clean project -----------------------------------------------------

    def test_clean_project_reports_zero_findings(self):
        proj = self.tmp / "clean-repo"
        proj.mkdir()
        beads = [
            {"id": "wp-e1", "title": "Initiative: Active", "issue_type": "epic", "status": "in_progress", "labels": ["initiative"]},
            {"id": "wp-e1.1", "title": "In flight", "issue_type": "task", "status": "in_progress", "parent": "wp-e1"},
            {"id": "wp-e1.2", "title": "Done child", "issue_type": "task", "status": "closed", "parent": "wp-e1"},
            {"id": "wp-e2", "title": "Initiative: Shipped", "issue_type": "epic", "status": "closed"},
            {"id": "wp-e2.1", "title": "Shipped child", "issue_type": "task", "status": "closed", "parent": "wp-e2"},
            {"id": "wp-e3", "title": "Initiative: Empty", "issue_type": "epic", "status": "open"},
        ]
        svc = self._make_service(
            projects={"proj-clean": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        self.assertTrue(res["ok"])
        self.assertEqual(res["summary"]["phase_errors"], [])
        self.assertEqual(res["actions"], [])
        self.assertEqual(res["budget"]["used"], 0)
        init = res["phases"]["initiatives"]
        self.assertEqual(init["checked_projects"], 1)
        self.assertEqual(init["skipped_projects"], 0)
        self.assertEqual(init["orphaned_beads_count"], 0)
        self.assertEqual(init["drifted_initiatives_count"], 0)
        self.assertEqual(init["orphaned_beads"], [])
        self.assertEqual(init["drifted_initiatives"], [])
        self.assertTrue(init["read_only"])

    # -- 2. Orphaned non-epic Beads ------------------------------------------

    def test_flags_orphaned_non_epic_beads_only(self):
        proj = self.tmp / "orphan-repo"
        proj.mkdir()
        beads = [
            {"id": "wp-e1", "title": "Initiative: Core", "issue_type": "epic", "status": "in_progress", "labels": ["initiative", "initiative:core"]},
            {"id": "wp-o1", "title": "Open orphan", "issue_type": "task", "status": "open", "parent": None},
            {"id": "wp-o2", "title": "Active orphan", "issue_type": "bug", "status": "in_progress", "parent": ""},
            {"id": "wp-o3", "title": "Blocked orphan", "issue_type": "feature", "status": "blocked"},
            {"id": "wp-o4", "title": "Self-parented orphan", "issue_type": "task", "status": "open", "parent": "wp-o4"},
            {"id": "wp-o5-cyc-a", "title": "Cycle orphan A", "issue_type": "task", "status": "open", "parent": "wp-o6-cyc-b"},
            {"id": "wp-o6-cyc-b", "title": "Cycle orphan B", "issue_type": "task", "status": "open", "parent": "wp-o5-cyc-a"},
            {"id": "wp-o7-dangling", "title": "Dangling parent orphan", "issue_type": "task", "status": "open", "parent": "wp-missing-999"},
            {"id": "wp-o8-sub", "title": "Subtask of orphan", "issue_type": "task", "status": "open", "parent": "wp-o1"},
            # Non-orphans / excluded:
            {"id": "wp-c1", "title": "Closed standalone", "issue_type": "task", "status": "closed"},
            {"id": "wp-l1", "title": "Linked via parent_id", "issue_type": "task", "status": "open", "parent_id": "wp-e1"},
            {"id": "wp-l2", "title": "Linked via epic_id", "issue_type": "task", "status": "in_progress", "epic_id": "wp-e1"},
            {"id": "wp-l3", "title": "Linked via dep", "issue_type": "task", "status": "open", "dependencies": [{"type": "parent-child", "depends_on_id": "wp-e1"}]},
            {"id": "wp-l4", "title": "Linked via slug label", "issue_type": "task", "status": "open", "labels": ["initiative:core"]},
            {"id": "wp-init-lbl", "title": "Initiative via label only", "issue_type": "task", "status": "open", "labels": ["Initiative"]},
        ]
        svc = self._make_service(
            projects={"proj-orph": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        init = res["phases"]["initiatives"]
        self.assertEqual(init["checked_projects"], 1)
        self.assertEqual(init["orphaned_beads_count"], 8)
        ids = [item["bead_id"] for item in init["orphaned_beads"]]
        self.assertEqual(
            ids,
            [
                "wp-o1",
                "wp-o2",
                "wp-o3",
                "wp-o4",
                "wp-o5-cyc-a",
                "wp-o6-cyc-b",
                "wp-o7-dangling",
                "wp-o8-sub",
            ],
        )
        for item in init["orphaned_beads"]:
            self.assertEqual(item["project_id"], "proj-orph")
            self.assertEqual(item["reason"], "missing_parent_initiative")
        self.assertEqual(init["drifted_initiatives_count"], 0)

    # -- 3. All-children-closed Initiative drift -----------------------------

    def test_flags_all_children_closed_initiative_drift(self):
        proj = self.tmp / "all-closed-repo"
        proj.mkdir()
        beads = [
            {"id": "wp-e-open", "title": "Initiative: Open Done", "issue_type": "epic", "status": "open"},
            {"id": "wp-e-open.1", "title": "Child 1", "status": "closed", "parent": "wp-e-open"},
            {"id": "wp-e-open.2", "title": "Child 2", "status": "closed", "parent": "wp-e-open"},
            {"id": "wp-e-ip", "title": "Initiative: Labelled Done", "issue_type": "task", "labels": ["initiative"], "status": "in_progress"},
            {"id": "wp-e-ip.1", "title": "Child 3", "status": "closed", "parent": "wp-e-ip"},
        ]
        svc = self._make_service(
            projects={"proj-closed": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        init = res["phases"]["initiatives"]
        self.assertEqual(init["drifted_initiatives_count"], 2)
        by_id = {d["bead_id"]: d for d in init["drifted_initiatives"]}
        self.assertEqual(by_id["wp-e-open"]["drift_reason"], "all_children_closed")
        self.assertEqual(by_id["wp-e-open"]["expected_status"], "closed")
        self.assertEqual(by_id["wp-e-open"]["children_total"], 2)
        self.assertEqual(by_id["wp-e-open"]["children_closed"], 2)
        self.assertEqual(by_id["wp-e-ip"]["drift_reason"], "all_children_closed")
        self.assertEqual(by_id["wp-e-ip"]["expected_status"], "closed")

    # -- 4. Closed Initiative with open / in_progress / blocked child --------

    def test_flags_closed_initiative_with_non_closed_children(self):
        proj = self.tmp / "reopen-repo"
        proj.mkdir()
        beads = [
            {"id": "wp-e-o", "title": "Closed with open", "issue_type": "epic", "status": "closed"},
            {"id": "wp-e-o.1", "title": "Still open", "status": "open", "parent": "wp-e-o"},
            {"id": "wp-e-ip", "title": "Closed with active", "issue_type": "epic", "status": "closed"},
            {"id": "wp-e-ip.1", "title": "In progress", "status": "in_progress", "parent": "wp-e-ip"},
            {"id": "wp-e-blk", "title": "Closed with blocked", "issue_type": "epic", "status": "closed"},
            {"id": "wp-e-blk.1", "title": "Blocked", "status": "blocked", "parent": "wp-e-blk"},
        ]
        svc = self._make_service(
            projects={"proj-reopen": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        init = res["phases"]["initiatives"]
        self.assertEqual(init["drifted_initiatives_count"], 3)
        by_id = {d["bead_id"]: d for d in init["drifted_initiatives"]}
        self.assertEqual(by_id["wp-e-o"]["drift_reason"], "closed_with_open_children")
        self.assertEqual(by_id["wp-e-o"]["expected_status"], "open")
        self.assertEqual(by_id["wp-e-ip"]["drift_reason"], "closed_with_open_children")
        self.assertEqual(by_id["wp-e-ip"]["expected_status"], "in_progress")
        self.assertEqual(by_id["wp-e-blk"]["drift_reason"], "closed_with_open_children")
        self.assertEqual(by_id["wp-e-blk"]["expected_status"], "open")

    # -- 5. Open Initiative with in_progress child (+ grandchild rollup) -----

    def test_flags_open_initiative_with_in_progress_child_and_grandchild(self):
        proj = self.tmp / "active-drift-repo"
        proj.mkdir()
        beads = [
            {"id": "wp-e1", "title": "Open epic direct", "issue_type": "epic", "status": "open"},
            {"id": "wp-e1.1", "title": "Active child", "status": "in_progress", "parent": "wp-e1"},
            {"id": "wp-e1.2", "title": "Open child", "status": "open", "parent": "wp-e1"},
            {"id": "wp-e2", "title": "Open epic nested", "issue_type": "epic", "status": "open"},
            {"id": "wp-e2.1", "title": "Closed sub-task", "status": "closed", "parent": "wp-e2"},
            {"id": "wp-e2.1.1", "title": "Active leaf", "status": "in_progress", "parent": "wp-e2.1"},
        ]
        svc = self._make_service(
            projects={"proj-drift": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        init = res["phases"]["initiatives"]
        self.assertEqual(init["drifted_initiatives_count"], 2)
        by_id = {d["bead_id"]: d for d in init["drifted_initiatives"]}
        self.assertEqual(by_id["wp-e1"]["drift_reason"], "open_with_in_progress_children")
        self.assertEqual(by_id["wp-e1"]["expected_status"], "in_progress")
        self.assertEqual(by_id["wp-e1"]["children_in_progress"], 1)
        self.assertEqual(by_id["wp-e2"]["drift_reason"], "open_with_in_progress_children")
        self.assertEqual(by_id["wp-e2"]["expected_status"], "in_progress")
        self.assertEqual(by_id["wp-e2"]["children_total"], 2)
        self.assertEqual(by_id["wp-e2"]["children_closed"], 1)

    # -- 6. Missing .beads/ graceful skip ------------------------------------

    def test_missing_beads_dir_skips_gracefully_without_errors(self):
        no_beads = self.tmp / "plain-project-no-beads"
        no_beads.mkdir()
        # Case A: no adapter injected -> fallback sees missing .beads/ and skips without spawning bd.
        svc_fallback = self._make_service(
            projects={"proj-nobeads": {"root_cwd": str(no_beads)}},
            omit_beads_adapter=True,
        )
        res_a = svc_fallback.run_tick(dry_run=True, now_ts=self.now)
        self.assertTrue(res_a["ok"])
        self.assertEqual(res_a["summary"]["phase_errors"], [])
        self.assertEqual(res_a["phases"]["initiatives"]["checked_projects"], 0)
        self.assertEqual(res_a["phases"]["initiatives"]["skipped_projects"], 1)

        # Case B: adapter returns None or raises -> graceful skip alongside healthy project.
        broken_dir = self.tmp / "broken-project"
        broken_dir.mkdir()
        good_dir = self.tmp / "good-project"
        good_dir.mkdir()

        def _boom(_cwd):
            raise RuntimeError("bd unavailable")

        svc_mixed = self._make_service(
            projects={
                "p-none": {"root_cwd": str(no_beads)},
                "p-err": {"root_cwd": str(broken_dir)},
                "p-good": {"root_cwd": str(good_dir)},
            },
            beads_by_cwd={
                str(no_beads): None,
                str(broken_dir): _boom,
                str(good_dir): [{"id": "wp-solo", "title": "Orphan", "status": "open"}],
            },
        )
        res_b = svc_mixed.run_tick(dry_run=False, now_ts=self.now)
        self.assertTrue(res_b["ok"])
        self.assertEqual(res_b["summary"]["phase_errors"], [])
        init = res_b["phases"]["initiatives"]
        self.assertEqual(init["checked_projects"], 1)
        self.assertEqual(init["skipped_projects"], 2)
        self.assertEqual(init["orphaned_beads_count"], 1)

    # -- 7. Dry-run & live summary, status endpoint, audit log, read-only ----

    def test_dry_run_and_live_expose_same_audit_without_mutation(self):
        proj = self.tmp / "both-modes-repo"
        beads_dir = proj / ".beads"
        beads_dir.mkdir(parents=True)
        marker = beads_dir / "sentinel.db"
        marker.write_bytes(b"UNCHANGED-BEADS-BYTES")
        beads = [
            {"id": "wp-e1", "title": "Done epic", "issue_type": "epic", "status": "open"},
            {"id": "wp-e1.1", "title": "Closed task", "status": "closed", "parent": "wp-e1"},
            {"id": "wp-orphan", "title": "Loose task", "status": "open"},
        ]
        svc = self._make_service(
            projects={"proj-both": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res_dry = svc.run_tick(dry_run=True, now_ts=self.now)
        res_live = svc.run_tick(dry_run=False, now_ts=self.now)

        for res in (res_dry, res_live):
            self.assertTrue(res["ok"])
            self.assertEqual(res["actions"], [])
            self.assertEqual(res["budget"]["used"], 0)
            self.assertEqual(res["summary"]["initiatives_checked_projects"], 1)
            self.assertEqual(res["summary"]["orphaned_beads_count"], 1)
            self.assertEqual(res["summary"]["drifted_initiatives_count"], 1)
            self.assertEqual(res["summary"]["initiatives"], res["phases"]["initiatives"])
            self.assertEqual(res["initiatives"], res["phases"]["initiatives"])
        self.assertEqual(res_dry["phases"]["initiatives"], res_live["phases"]["initiatives"])
        # .beads/ untouched byte-for-byte
        self.assertEqual(marker.read_bytes(), b"UNCHANGED-BEADS-BYTES")

        # get_status() exposes initiatives via last_run
        status = svc.get_status()
        self.assertEqual(status["last_run"]["phases"]["initiatives"]["orphaned_beads_count"], 1)
        self.assertEqual(status["last_run"]["summary"]["drifted_initiatives_count"], 1)

        # Audit JSONL records the initiatives summary on both runs
        audit_lines = self._read_audit_lines()
        self.assertEqual(len(audit_lines), 2)
        self.assertEqual(audit_lines[-1]["summary"]["orphaned_beads_count"], 1)
        self.assertEqual(audit_lines[-1]["summary"]["drifted_initiatives_count"], 1)

    # -- 8. Sample bounding & cycle safety -----------------------------------

    def test_samples_are_bounded_and_cycles_do_not_loop(self):
        proj = self.tmp / "large-repo"
        proj.mkdir()
        beads = []
        cap = _jan.MAX_INITIATIVE_AUDIT_SAMPLES
        for i in range(cap + 10):
            beads.append({"id": f"wp-orph-{i:03d}", "title": f"Orphan {i}", "status": "open"})
        for i in range(cap + 5):
            eid = f"wp-epic-{i:03d}"
            beads.append({"id": eid, "title": f"Epic {i}", "issue_type": "epic", "status": "open"})
            beads.append({"id": f"{eid}.1", "title": "Closed", "status": "closed", "parent": eid})
        # Add a non-epic parent cycle to confirm termination.
        beads.append({"id": "wp-cyc-a", "title": "Cycle A", "status": "open", "parent": "wp-cyc-b"})
        beads.append({"id": "wp-cyc-b", "title": "Cycle B", "status": "open", "parent": "wp-cyc-a"})

        svc = self._make_service(
            projects={"proj-big": {"root_cwd": str(proj)}},
            beads_by_cwd={str(proj): beads},
        )
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        init = res["phases"]["initiatives"]
        # Parent cycle beads also have no Initiative ancestor -> counted as orphans too.
        self.assertEqual(init["orphaned_beads_count"], cap + 12)
        self.assertEqual(len(init["orphaned_beads"]), cap)
        self.assertEqual(init["drifted_initiatives_count"], cap + 5)
        self.assertEqual(len(init["drifted_initiatives"]), cap)
        self.assertTrue(init["samples_truncated"])


if __name__ == "__main__":
    unittest.main()
