"""Hermetic unit tests for packages/wolfeden/onboarding.py (wp-06a.35 Phase 2A).

Covers spec §8.1 rows BE-1..BE-5, BE-7..BE-11, plus CEO decisions D-1/D-2
and amendments G5 (exact counting) and G6 (deterministic project slug).
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from tests import _isolation

_isolation.install_test_sandbox()

if str(_isolation.WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(_isolation.WOLFEDEN_DIR))

import onboarding  # noqa: E402
import projects  # noqa: E402


class _FakeSrv:
    def __init__(self, *, sessions=None, app_version="1.4.0"):
        self._sessions = list(sessions or [])
        self._app_version = app_version

    def _list_sessions_readonly(self):
        return list(self._sessions)

    def _read_app_version(self):
        return self._app_version


class OnboardingStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-06a-35-state-")
        self.root = pathlib.Path(self.tmp.name)
        self.state_path = self.root / ".wolfepack" / "onboarding-state.json"
        self.den_lead_path = self.root / ".wolfepack" / "den-lead.json"
        self.projects_path = self.root / ".claude" / "wolfeden-projects.json"
        self.projects_dir = self.root / ".wolfepack" / "projects"

        self.patchers = [
            mock.patch.object(onboarding, "ONBOARDING_STATE_PATH", self.state_path),
            mock.patch.object(projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(projects, "PROJECTS_DIR", self.projects_dir),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    # BE-1: Fresh install detection
    def test_be1_fresh_install_detection(self):
        srv = _FakeSrv(sessions=[], app_version="1.5.0")
        rec = onboarding.detect_and_load_onboarding(srv=srv)
        self.assertEqual(rec["install_profile"], "fresh")
        self.assertEqual(rec["state"], "not_started")
        self.assertEqual(rec["version"], 1)
        self.assertEqual(rec["detected_app_version"], "1.5.0")
        self.assertTrue(self.state_path.exists())
        self.assertIsNone(onboarding.compute_nudge(rec))
        # Verify UTF-8 no BOM and LF line endings (BE-8 format contract)
        raw_bytes = self.state_path.read_bytes()
        self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw_bytes)

    # BE-2: Existing complete install (projects + den-lead handle)
    def test_be2_existing_complete_detection(self):
        self.projects_path.parent.mkdir(parents=True, exist_ok=True)
        self.projects_path.write_text(
            json.dumps({"projects": [{"id": "proj_1", "slug": "demo"}]}),
            encoding="utf-8",
        )
        self.den_lead_path.parent.mkdir(parents=True, exist_ok=True)
        self.den_lead_path.write_text(
            json.dumps({"version": 1, "alpha_handle": "@sara"}),
            encoding="utf-8",
        )
        rec = onboarding.detect_and_load_onboarding(srv=_FakeSrv())
        self.assertEqual(rec["install_profile"], "existing_complete")
        self.assertEqual(rec["state"], "migrated_complete")
        self.assertIsNone(onboarding.compute_nudge(rec))

    # BE-3: Existing install missing Den Lead (including G5 unfiltered sessions count)
    def test_be3_existing_missing_den_lead_via_archived_session(self):
        srv = _FakeSrv(sessions=[{"id": "sess_old", "archived": True}])
        rec = onboarding.detect_and_load_onboarding(srv=srv)
        self.assertEqual(rec["install_profile"], "existing_missing_den_lead")
        self.assertEqual(rec["state"], "recovery_missing_den_lead")
        nudge = onboarding.compute_nudge(rec)
        self.assertIsNotNone(nudge)
        self.assertEqual(nudge["kind"], "recovery_missing_den_lead")

    # BE-4: Detection idempotency (second call never rewrites; completed never overwritten)
    def test_be4_detection_idempotency(self):
        srv = _FakeSrv(sessions=[], app_version="1.5.0")
        first = onboarding.detect_and_load_onboarding(srv=srv)
        self.assertEqual(first["state"], "not_started")
        sentinel_bytes = self.state_path.read_bytes()

        # Even if a project appears later, existing state file is honored without rewrite.
        self.projects_path.parent.mkdir(parents=True, exist_ok=True)
        self.projects_path.write_text(
            json.dumps({"projects": [{"id": "proj_late", "slug": "late"}]}),
            encoding="utf-8",
        )
        second = onboarding.detect_and_load_onboarding(srv=_FakeSrv(app_version="1.6.0"))
        self.assertEqual(second["state"], "not_started")
        self.assertEqual(second["install_profile"], "fresh")
        self.assertEqual(self.state_path.read_bytes(), sentinel_bytes)

    # BE-5: State transitions + D-1 skip parks with nudge, celebration requires task done
    def test_be5_transitions_and_d1_enforcement(self):
        srv = _FakeSrv()
        onboarding.detect_and_load_onboarding(srv=srv)

        # Illegal jump from not_started -> celebration_complete
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state({"state": "celebration_complete"}, srv=srv)

        # T1: not_started -> welcome
        r = onboarding.patch_onboarding_state({"state": "welcome"}, srv=srv)
        self.assertEqual(r["state"], "welcome")

        # T2s: welcome can be skipped + dismissed
        r = onboarding.patch_onboarding_state(
            {"step": "welcome", "status": "skipped", "dismissed": True}, srv=srv
        )
        self.assertEqual(r["steps"]["welcome"]["status"], "skipped")
        self.assertTrue(r["dismissed"])
        self.assertEqual(onboarding.compute_nudge(r)["kind"], "resume_onboarding")

        # T2: welcome -> den_lead_setup
        r = onboarding.patch_onboarding_state(
            {"state": "den_lead_setup", "dismissed": False, "step": "den_lead_setup", "status": "in_progress", "client_key": "aaaa1111bbbb2222"},
            srv=srv,
        )
        self.assertEqual(r["state"], "den_lead_setup")
        self.assertTrue(r["steps"]["den_lead_setup"]["entered_at"])

        # den_lead_setup cannot be skipped
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state(
                {"step": "den_lead_setup", "status": "skipped"}, srv=srv
            )

        # T3: den_lead_setup -> first_project_pack
        onboarding.patch_onboarding_state(
            {"step": "den_lead_setup", "status": "done", "alpha_handle": "@sara"}, srv=srv
        )
        r = onboarding.patch_onboarding_state({"state": "first_project_pack"}, srv=srv)
        self.assertEqual(r["state"], "first_project_pack")

        # first_project_pack cannot be skipped; deterministic slug auto-derived (G6)
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state(
                {"step": "first_project_pack", "status": "skipped"}, srv=srv
            )
        r = onboarding.patch_onboarding_state(
            {"step": "first_project_pack", "status": "in_progress", "client_key": "deadbeef12345678"},
            srv=srv,
        )
        self.assertEqual(r["steps"]["first_project_pack"]["project_slug"], "first-project-deadbeef")

        # T4: first_project_pack -> first_task_launch
        onboarding.patch_onboarding_state(
            {"step": "first_project_pack", "status": "done", "created_project_slug": "first-project-deadbeef-1"},
            srv=srv,
        )
        r = onboarding.patch_onboarding_state({"state": "first_task_launch"}, srv=srv)
        self.assertEqual(r["state"], "first_task_launch")

        # T5s (D-1): skip parks with nudge; CANNOT reach celebration_complete while skipped
        r = onboarding.patch_onboarding_state(
            {"step": "first_task_launch", "status": "skipped"}, srv=srv
        )
        self.assertEqual(r["state"], "first_task_launch")
        nudge = onboarding.compute_nudge(r)
        self.assertIsNotNone(nudge)
        self.assertEqual(nudge["kind"], "first_task_nudge")
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state({"state": "celebration_complete"}, srv=srv)

        # T5 (D-1): only successful task (status == done) permits celebration_complete
        onboarding.patch_onboarding_state(
            {"step": "first_task_launch", "status": "done", "bead_id": "wp-test.1"}, srv=srv
        )
        r = onboarding.patch_onboarding_state({"state": "celebration_complete"}, srv=srv)
        self.assertEqual(r["state"], "celebration_complete")
        self.assertIsNone(onboarding.compute_nudge(r))

        # T6: celebration_complete is terminal
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state({"state": "welcome"}, srv=srv)

    # BE-7: Merge semantics & unknown key rejection
    def test_be7_merge_semantics_and_allowlist(self):
        srv = _FakeSrv()
        onboarding.detect_and_load_onboarding(srv=srv)
        onboarding.patch_onboarding_state(
            {"state": "welcome"}, srv=srv
        )
        onboarding.patch_onboarding_state(
            {
                "state": "den_lead_setup",
                "step": "den_lead_setup",
                "client_key": "ck123456",
                "alpha_handle": "@sara",
            },
            srv=srv,
        )
        # Second partial patch preserves client_key and alpha_handle
        r = onboarding.patch_onboarding_state(
            {"step": "den_lead_setup", "launched_thread_id": "thr_99", "attempts": 9},
            srv=srv,
        )
        step = r["steps"]["den_lead_setup"]
        self.assertEqual(step["client_key"], "ck123456")
        self.assertEqual(step["alpha_handle"], "@sara")
        self.assertEqual(step["launched_thread_id"], "thr_99")
        self.assertEqual(step["attempts"], onboarding.MAX_STEP_ATTEMPTS)

        # Unknown key rejected
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state(
                {"step": "den_lead_setup", "rogue_field": "nope"}, srv=srv
            )

        # tour_runs capped at MAX_TOUR_RUNS
        r = onboarding.patch_onboarding_state(
            {"tour_runs": [{"run_id": f"r{i}"} for i in range(8)]}, srv=srv
        )
        self.assertEqual(len(r["tour_runs"]), onboarding.MAX_TOUR_RUNS)
        self.assertEqual(r["tour_runs"][0]["run_id"], "r3")

    # BE-9: Forward migration & newer-version read-only degrade
    def test_be9_forward_migration_and_newer_version_readonly(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps({"version": 0, "state": "welcome", "custom_legacy": "keep-me"}),
            encoding="utf-8",
        )
        migrated = onboarding.detect_and_load_onboarding(srv=_FakeSrv(app_version="2.0.0"))
        self.assertEqual(migrated["version"], 1)
        self.assertEqual(migrated["custom_legacy"], "keep-me")
        self.assertIn("first_project_pack", migrated["steps"])

        # Newer version: read-only degrade (GET works, PATCH refused)
        future_payload = {"version": 99, "state": "welcome", "future_flag": True}
        self.state_path.write_text(json.dumps(future_payload), encoding="utf-8")
        loaded = onboarding.detect_and_load_onboarding(srv=_FakeSrv())
        self.assertEqual(loaded["version"], 99)
        self.assertTrue(loaded["future_flag"])
        with self.assertRaises(ValueError):
            onboarding.patch_onboarding_state({"dismissed": True}, srv=_FakeSrv())

    # BE-10: Reconciliation helpers
    def test_be10_reconciliation_helpers(self):
        # Den Lead adopt vs launch vs confirm_persona_change
        plan = onboarding.reconcile_den_lead_step(
            {"alpha_handle": "@sara"},
            {"alpha_handle": "@sara", "seat_status": "idle", "thread_id": "t_dl"},
        )
        self.assertEqual(plan["action"], "adopt")
        self.assertEqual(plan["thread_id"], "t_dl")
        self.assertFalse(plan["force_new"])

        plan_off = onboarding.reconcile_den_lead_step(
            {"alpha_handle": "@sara"},
            {"alpha_handle": "@sara", "seat_status": "offline", "thread_id": "t_dl"},
        )
        self.assertEqual(plan_off["action"], "launch")
        self.assertFalse(plan_off["force_new"])

        plan_diff = onboarding.reconcile_den_lead_step(
            {"alpha_handle": "@wolfe"},
            {"alpha_handle": "@sara", "seat_status": "idle", "thread_id": "t_dl"},
        )
        self.assertEqual(plan_diff["action"], "confirm_persona_change")

        # Project adopt on server-deduplicated created_project_slug (G6)
        proj_plan = onboarding.reconcile_project_step(
            {
                "client_key": "cafebabe00112233",
                "project_slug": "first-project-cafebabe",
                "created_project_slug": "first-project-cafebabe-1",
            },
            [{"id": "proj_abc", "slug": "first-project-cafebabe-1", "packs": [{"id": "pack_1"}]}],
        )
        self.assertEqual(proj_plan["action"], "adopt")
        self.assertEqual(proj_plan["project_id"], "proj_abc")
        self.assertEqual(proj_plan["pack_id"], "pack_1")

        # Project create when missing
        proj_missing = onboarding.reconcile_project_step(
            {"client_key": "cafebabe00112233"},
            [{"id": "proj_other", "slug": "other"}],
        )
        self.assertEqual(proj_missing["action"], "create")
        self.assertEqual(proj_missing["project_slug"], "first-project-cafebabe")

        # Task bead fingerprint + session label match
        task_plan = onboarding.reconcile_task_step(
            {"client_key": "beadkey123", "bead_title": "Explore repo"},
            [{"id": "wp-99.1", "title": "Explore repo", "description": "Hi [first-run:beadkey123]"}],
            [{"id": "sess_pup_1", "label": "pup wp-99.1 explore"}],
        )
        self.assertEqual(task_plan["action"], "adopt_all")
        self.assertEqual(task_plan["bead_id"], "wp-99.1")
        self.assertEqual(task_plan["launched_thread_id"], "sess_pup_1")

        task_no_run = onboarding.reconcile_task_step(
            {"client_key": "beadkey123", "bead_title": "Explore repo"},
            [{"id": "wp-99.1", "title": "Explore repo", "description": "Hi [first-run:beadkey123]"}],
            [],
        )
        self.assertEqual(task_no_run["action"], "launch_run")
        self.assertEqual(task_no_run["bead_id"], "wp-99.1")

        task_missing = onboarding.reconcile_task_step(
            {"client_key": "beadkey123", "bead_title": "Explore repo"},
            [],
            [],
        )
        self.assertEqual(task_missing["action"], "create_bead")

    # BE-11: Concurrency merge preserves both fields
    def test_be11_concurrent_patch_no_lost_client_key(self):
        srv = _FakeSrv()
        onboarding.detect_and_load_onboarding(srv=srv)
        onboarding.patch_onboarding_state({"state": "welcome"}, srv=srv)
        onboarding.patch_onboarding_state({"state": "den_lead_setup"}, srv=srv)

        errors: list[Exception] = []

        def _patch(payload):
            try:
                onboarding.patch_onboarding_state(payload, srv=srv)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(
            target=_patch,
            args=({"step": "den_lead_setup", "client_key": "concurrent-key-1"},),
        )
        t2 = threading.Thread(
            target=_patch,
            args=({"step": "den_lead_setup", "alpha_handle": "@sara"},),
        )
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(errors, [])

        final = onboarding.detect_and_load_onboarding(srv=srv)
        step = final["steps"]["den_lead_setup"]
        self.assertEqual(step["client_key"], "concurrent-key-1")
        self.assertEqual(step["alpha_handle"], "@sara")


if __name__ == "__main__":
    unittest.main()
