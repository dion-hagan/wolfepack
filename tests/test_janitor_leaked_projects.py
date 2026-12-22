"""Hermetic tests for wp-4y0.31: leaked/non-user project sweeping + origin provenance.

Covers:
  - ``projects.is_temp_or_test_cwd`` detection (Windows Temp/CreatorTemp, POSIX
    /tmp and /var/folders, pytest basetemp trees, bgtasks-restart smoke dirs,
    tempfile ``tmpXXXXXX`` segments; empty and real cwds are NOT temp).
  - ``origin`` provenance: legacy records default to ``user`` (real/empty cwd)
    or ``test`` (temp cwd); explicit valid origins always win; ``create_project``
    infers ``test``/``api`` when the origin is omitted under strict mode.
  - Manifest-first ``delete_project``: the per-project manifest is unlinked
    BEFORE the index rewrite, so ``load_projects_state`` can never resurrect a
    deleted project from a stale manifest.
  - The janitor ``leaked_projects`` phase: dry-run vs live pruning, the strict
    guardrails (user origin absolutely protected, attached live threads, live
    lead seats, real non-temp cwds), ``prune_non_user_projects=False``, the
    per-tick budget, ``phase_budget_s`` truncation and the JSONL audit trail.

Every test installs ``tests._isolation.install_test_sandbox()`` (already done at
import below) and works inside its own ``tempfile.mkdtemp`` root. No live home
state is read or mutated.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import REPO_ROOT, install_test_sandbox  # noqa: E402

install_test_sandbox()

import janitor as _jan  # noqa: E402
import projects as _projects  # noqa: E402

#: A real, existing, non-temp directory for the guardrail-5 matrix.
REAL_DIR = str(REPO_ROOT)


def _missing_non_temp_dir() -> str:
    """A path that does not exist and is not inside any temp directory."""
    return str(REPO_ROOT / "zz-missing-dir-9x7")


class _JanitorLeakedBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-leaked-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.index = self.tmp / "wolfeden-projects.json"
        self.pdir = self.tmp / "projects"
        self.cfg_path = self.tmp / "janitor-config.json"
        self.audit_path = self.tmp / "janitor-audit.jsonl"
        self.now = time.time()

    # -- store helpers ---------------------------------------------------------

    def _seed(self, name: str, cwd: str, origin: str | None = None):
        payload = {"name": name, "root_cwd": cwd}
        if origin is not None:
            payload["origin"] = origin
        proj, _state = _projects.create_project(payload, path=self.index, projects_dir=self.pdir)
        return proj

    def _store_ids(self) -> set:
        st = _projects.load_projects_state(path=self.index, projects_dir=self.pdir)
        return {p["id"] for p in st["projects"]}

    # -- service helpers -------------------------------------------------------

    def _base_adapters(self, *, sessions=None) -> dict:
        return {
            "list_sessions": lambda: list(sessions or []),
            "read_config": lambda: {"archived_ids": []},
            "write_config": lambda patch: True,
            "load_den_lead": lambda: {},
            "active_provider_run_ids": lambda: set(),
            "unread_inbox_count": lambda pid: 0,
            "git_runner": lambda args, cwd, timeout: None,
        }

    def _service(self, adapters: dict) -> _jan.JanitorService:
        return _jan.JanitorService(
            config_path=self.cfg_path,
            audit_path=self.audit_path,
            adapters=adapters,
        )

    def _store_service(self, *, sessions=None, delete_project=None) -> _jan.JanitorService:
        adapters = self._base_adapters(sessions=sessions)
        adapters["load_projects_state"] = lambda: _projects.load_projects_state(
            path=self.index, projects_dir=self.pdir
        )
        if delete_project is not None:
            adapters["delete_project"] = delete_project
        return self._service(adapters)

    def _raw_state_service(
        self,
        projects_list: list,
        thread_projects: dict | None = None,
        *,
        sessions=None,
        delete_project=None,
    ) -> _jan.JanitorService:
        state = {"projects": projects_list, "thread_projects": dict(thread_projects or {})}
        adapters = self._base_adapters(sessions=sessions)
        adapters["load_projects_state"] = lambda: state
        if delete_project is not None:
            adapters["delete_project"] = delete_project
        return self._service(adapters)

    def _recording_delete(self):
        """A real delete adapter over the temp store plus a call recorder."""
        calls = []

        def delete_fn(pid):
            calls.append(pid)
            return _projects.delete_project(pid, path=self.index, projects_dir=self.pdir)

        return calls, delete_fn

    def _read_audit(self) -> list:
        if not self.audit_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    @staticmethod
    def _leaked_skips(res) -> list:
        return [s for s in res.get("skipped", []) if s.get("phase") == "leaked_projects"]

    @staticmethod
    def _leaked_actions(res) -> list:
        return [a for a in res.get("actions", []) if a.get("phase") == "leaked_projects"]


# ---------------------------------------------------------------------------
# 1. is_temp_or_test_cwd
# ---------------------------------------------------------------------------


class TestIsTempOrTestCwd(unittest.TestCase):
    def test_detects_windows_temp_segments(self):
        self.assertTrue(_projects.is_temp_or_test_cwd(tempfile.gettempdir()))
        self.assertTrue(
            _projects.is_temp_or_test_cwd("C:\\Users\\dion\\AppData\\Local\\Temp\\project-x")
        )
        self.assertTrue(
            _projects.is_temp_or_test_cwd(
                "C:\\Users\\dion\\AppData\\Local\\Temp\\CreatorTemp\\tmp3x7k9qab"
            )
        )
        # Case-insensitive segment matching.
        self.assertTrue(_projects.is_temp_or_test_cwd("C:\\TEMP\\scratch"))

    def test_detects_posix_temp_and_test_dirs(self):
        self.assertTrue(_projects.is_temp_or_test_cwd("/tmp/pytest-123/test_case0"))
        self.assertTrue(_projects.is_temp_or_test_cwd("/var/folders/abc/T/xyz"))

    def test_detects_pytest_and_bgtasks_and_mkdtemp_segments(self):
        self.assertTrue(_projects.is_temp_or_test_cwd("C:\\x\\pytest-of-dion\\pytest-12\\test_y0"))
        self.assertTrue(_projects.is_temp_or_test_cwd("C:\\x\\bgtasks-restart-abc123"))
        self.assertTrue(_projects.is_temp_or_test_cwd("C:\\Users\\d\\scratch\\tmp3x7k9qab"))
        self.assertTrue(_projects.is_temp_or_test_cwd("/home/d/tmp_ab12cd34"))

    def test_empty_and_real_dirs_are_not_temp(self):
        self.assertFalse(_projects.is_temp_or_test_cwd(""))
        self.assertFalse(_projects.is_temp_or_test_cwd(None))
        self.assertFalse(_projects.is_temp_or_test_cwd("   "))
        self.assertFalse(_projects.is_temp_or_test_cwd("C:\\code\\myrepo"))
        self.assertFalse(_projects.is_temp_or_test_cwd(REAL_DIR))
        # Exact-segment matching only: lookalikes are real directories.
        self.assertFalse(_projects.is_temp_or_test_cwd("C:\\Users\\d\\tempered"))
        self.assertFalse(_projects.is_temp_or_test_cwd("C:\\Users\\d\\tmpabc"))  # too short
        self.assertFalse(_projects.is_temp_or_test_cwd("C:\\Users\\d\\Temp2"))


# ---------------------------------------------------------------------------
# 2. Origin provenance in projects.py
# ---------------------------------------------------------------------------


class TestProjectOriginProvenance(unittest.TestCase):
    def test_valid_origins_exported(self):
        self.assertEqual(_projects.VALID_PROJECT_ORIGINS, ("user", "api", "test", "system"))
        self.assertIn("VALID_PROJECT_ORIGINS", _projects.__all__)
        self.assertIn("is_temp_or_test_cwd", _projects.__all__)
        self.assertIn("origin", _projects.PROTECTED_PROJECT_FIELDS)

    def test_legacy_records_default_by_cwd(self):
        # A virtual project with an empty cwd (e.g. "Media Server") stays user.
        rec = _projects._normalize_project_record({"id": "proj_a", "name": "Media Server", "root_cwd": ""})
        self.assertEqual(rec["origin"], "user")
        # A real repo cwd (e.g. "Den HQ" at C:\code) stays user.
        rec = _projects._normalize_project_record({"id": "proj_b", "name": "Den HQ", "root_cwd": REAL_DIR})
        self.assertEqual(rec["origin"], "user")
        # A temp cwd marks a leaked legacy record as test.
        rec = _projects._normalize_project_record(
            {"id": "proj_c", "name": "Leak", "root_cwd": tempfile.gettempdir()}
        )
        self.assertEqual(rec["origin"], "test")

    def test_explicit_valid_origin_wins_over_inference(self):
        rec = _projects._normalize_project_record(
            {"id": "proj_d", "name": "D", "root_cwd": tempfile.gettempdir(), "origin": "user"}
        )
        self.assertEqual(rec["origin"], "user")
        rec = _projects._normalize_project_record(
            {"id": "proj_e", "name": "E", "root_cwd": REAL_DIR, "origin": "TEST"}
        )
        self.assertEqual(rec["origin"], "test")

    def test_invalid_origin_falls_back_to_inference(self):
        rec = _projects._normalize_project_record(
            {"id": "proj_f", "name": "F", "root_cwd": tempfile.gettempdir(), "origin": "bogus"}
        )
        self.assertEqual(rec["origin"], "test")
        rec = _projects._normalize_project_record(
            {"id": "proj_g", "name": "G", "root_cwd": REAL_DIR, "origin": "bogus"}, strict=True
        )
        self.assertEqual(rec["origin"], "api")

    def test_strict_create_infers_api_without_origin(self):
        rec = _projects._normalize_project_record(
            {"id": "proj_h", "name": "H", "root_cwd": REAL_DIR}, strict=True
        )
        self.assertEqual(rec["origin"], "api")

    def test_create_project_respects_and_infers_origin(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-origin-"))
        self.addCleanup(shutil.rmtree, str(tmp), ignore_errors=True)
        index = tmp / "wolfeden-projects.json"
        pdir = tmp / "projects"
        p1, _ = _projects.create_project(
            {"name": "Explicit", "root_cwd": tempfile.gettempdir(), "origin": "user"},
            path=index, projects_dir=pdir,
        )
        self.assertEqual(p1["origin"], "user")
        p2, _ = _projects.create_project(
            {"name": "Omitted temp", "root_cwd": tempfile.gettempdir()},
            path=index, projects_dir=pdir,
        )
        self.assertEqual(p2["origin"], "test")
        p3, _ = _projects.create_project(
            {"name": "Omitted real", "root_cwd": REAL_DIR},
            path=index, projects_dir=pdir,
        )
        self.assertEqual(p3["origin"], "api")

    def test_update_project_preserves_origin(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-origin-"))
        self.addCleanup(shutil.rmtree, str(tmp), ignore_errors=True)
        index = tmp / "wolfeden-projects.json"
        pdir = tmp / "projects"
        proj, _ = _projects.create_project(
            {"name": "U", "root_cwd": REAL_DIR, "origin": "api"},
            path=index, projects_dir=pdir,
        )
        updated, _ = _projects.update_project(proj["id"], {"name": "U2"}, path=index, projects_dir=pdir)
        self.assertEqual(updated["origin"], "api")
        # A user-created project keeps its absolute protection through renames.
        proj2, _ = _projects.create_project(
            {"name": "V", "root_cwd": "", "origin": "user"},
            path=index, projects_dir=pdir,
        )
        updated2, _ = _projects.update_project(proj2["id"], {"name": "V2"}, path=index, projects_dir=pdir)
        self.assertEqual(updated2["origin"], "user")


# ---------------------------------------------------------------------------
# 3. Manifest-first delete_project
# ---------------------------------------------------------------------------


class TestManifestFirstDelete(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-del-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.index = self.tmp / "wolfeden-projects.json"
        self.pdir = self.tmp / "projects"

    def test_delete_leaves_zero_trace_and_never_resurrects(self):
        proj, _ = _projects.create_project(
            {"name": "Leaky", "root_cwd": tempfile.gettempdir()},
            path=self.index, projects_dir=self.pdir,
        )
        pid = proj["id"]
        manifest = self.pdir / pid / "project.json"
        self.assertTrue(manifest.is_file())

        removed, state = _projects.delete_project(pid, path=self.index, projects_dir=self.pdir)
        self.assertEqual(removed["id"], pid)
        self.assertNotIn(pid, {p["id"] for p in state["projects"]})
        # Zero trace: manifest gone, empty project dir removed, index entry gone.
        self.assertFalse(manifest.is_file())
        self.assertFalse((self.pdir / pid).exists())
        # Reload can never resurrect the project from a stale manifest.
        for _ in range(2):
            reloaded = _projects.load_projects_state(path=self.index, projects_dir=self.pdir)
            self.assertNotIn(pid, {p["id"] for p in reloaded["projects"]})

    def test_manifest_is_unlinked_before_the_index_write(self):
        proj, _ = _projects.create_project(
            {"name": "Race", "root_cwd": tempfile.gettempdir()},
            path=self.index, projects_dir=self.pdir,
        )
        pid = proj["id"]
        manifest = self.pdir / pid / "project.json"
        seen = []
        real_write = _projects._atomic_write_json

        def spy(target, data, *args, **kwargs):
            # At index-write time the manifest must already be gone (manifest-first).
            seen.append(manifest.is_file())
            return real_write(target, data, *args, **kwargs)

        with mock.patch.object(_projects, "_atomic_write_json", side_effect=spy):
            _projects.delete_project(pid, path=self.index, projects_dir=self.pdir)
        self.assertEqual(seen, [False])


# ---------------------------------------------------------------------------
# 4. Janitor leaked-projects phase
# ---------------------------------------------------------------------------


class TestJanitorLeakedProjectsPhase(_JanitorLeakedBase):
    def test_default_config_enables_pruning(self):
        self.assertIs(_jan.DEFAULT_JANITOR_CONFIG["prune_non_user_projects"], True)
        self.assertIn("prune_non_user_projects", _jan._BOOL_KEYS)
        cleaned = _jan.validate_config_patch({"prune_non_user_projects": False})
        self.assertEqual(cleaned, {"prune_non_user_projects": False})
        cfg = _jan.normalize_config({"prune_non_user_projects": "yes"})
        self.assertIs(cfg["prune_non_user_projects"], True)  # invalid value falls back

    def test_dry_run_reports_without_deleting(self):
        user = self._seed("User Proj", str(self.tmp), origin="user")
        leak_a = self._seed("Leak A", str(self.tmp), origin="test")
        leak_b = self._seed("Leak B", str(self.tmp))  # omitted origin + temp cwd -> test
        calls, delete_fn = self._recording_delete()
        svc = self._store_service(sessions=[], delete_project=delete_fn)
        before_ids = self._store_ids()
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        self.assertTrue(res["ok"])
        report = res["phases"]["leaked_projects"]
        self.assertTrue(report["enabled"])
        self.assertEqual(report["checked"], 3)
        self.assertEqual(report["would_prune"], 2)
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(report["skipped_protected"], 1)
        actions = self._leaked_actions(res)
        self.assertEqual(len(actions), 2)
        for action in actions:
            self.assertEqual(action["kind"], "would_prune_project")
            self.assertEqual(action["action"], "would_prune_project")
            self.assertTrue(action["dry_run"])
            self.assertEqual(action["reason"], "temp_test_cwd")
        targets = {a["target"] for a in actions}
        self.assertEqual(targets, {leak_a["id"], leak_b["id"]})
        self.assertEqual(leak_b["origin"], "test")
        # Nothing was deleted: the store is byte-for-byte intact.
        self.assertEqual(calls, [])
        self.assertEqual(self._store_ids(), before_ids)
        # Audit summary carries the phase counters.
        lines = self._read_audit()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["summary"]["leaked_projects_would_prune"], 2)
        self.assertEqual(lines[0]["summary"]["leaked_projects_pruned"], 0)
        self.assertEqual(lines[0]["summary"]["leaked_projects_checked"], 3)

    def test_live_tick_prunes_leaked_keeps_user_and_audits(self):
        user = self._seed("User Proj", str(self.tmp), origin="user")
        leak_a = self._seed("Leak A", str(self.tmp), origin="test")
        leak_b = self._seed("Leak B", str(self.tmp))
        calls, delete_fn = self._recording_delete()
        svc = self._store_service(sessions=[], delete_project=delete_fn)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        self.assertTrue(res["ok"])
        report = res["leaked_projects"]
        self.assertEqual(report["checked"], 3)
        self.assertEqual(report["pruned"], 2)
        self.assertEqual(report["would_prune"], 0)
        self.assertEqual(report["skipped_protected"], 1)
        self.assertEqual(report["errors"], [])
        self.assertFalse(report["truncated"])
        self.assertEqual(sorted(calls), sorted([leak_a["id"], leak_b["id"]]))
        # The store now holds only the user project; manifests are gone.
        self.assertEqual(self._store_ids(), {user["id"]})
        self.assertFalse((self.pdir / leak_a["id"]).exists())
        self.assertFalse((self.pdir / leak_b["id"]).exists())
        self.assertTrue((self.pdir / user["id"] / "project.json").is_file())
        # Audit trail: one JSONL line with the action entries.
        actions = self._leaked_actions(res)
        self.assertEqual(len(actions), 2)
        for action in actions:
            self.assertEqual(action["kind"], "prune_non_user_project")
            self.assertEqual(action["action"], "prune_non_user_project")
            self.assertFalse(action["dry_run"])
            self.assertEqual(action["origin"], "test")
            self.assertEqual(action["reason"], "temp_test_cwd")
            self.assertIn("root_cwd", action)
            self.assertIn("name", action)
        lines = self._read_audit()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["summary"]["leaked_projects_pruned"], 2)
        audited_kinds = {a.get("kind") for a in lines[0]["actions"] if a.get("phase") == "leaked_projects"}
        self.assertEqual(audited_kinds, {"prune_non_user_project"})
        self.assertEqual(lines[0]["summary"]["truncated"], False)
        self.assertEqual(res["summary"]["leaked_projects_pruned"], 2)
        self.assertEqual(res["summary"]["leaked_projects_checked"], 3)

    def test_user_origin_is_absolute_even_with_temp_cwd(self):
        # Documented wp-4y0.31 decision: origin == "user" is NEVER pruned, even
        # when the cwd looks temp (guardrail 1 outranks the temp-cwd criterion).
        user = self._seed("User In Temp", str(self.tmp), origin="user")
        calls, delete_fn = self._recording_delete()
        svc = self._store_service(sessions=[], delete_project=delete_fn)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(report["would_prune"], 0)
        self.assertEqual(report["skipped_protected"], 1)
        skips = self._leaked_skips(res)
        self.assertEqual([s["reason"] for s in skips], ["user_project_protected"])
        self.assertEqual(skips[0]["project_id"], user["id"])
        self.assertEqual(calls, [])
        self.assertEqual(self._store_ids(), {user["id"]})

    def test_empty_cwd_user_project_is_never_deleted(self):
        user = self._seed("Media Server", "", origin="user")
        calls, delete_fn = self._recording_delete()
        svc = self._store_service(sessions=[], delete_project=delete_fn)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)
        skips = self._leaked_skips(res)
        self.assertEqual([s["reason"] for s in skips], ["user_project_protected"])
        self.assertEqual(calls, [])
        self.assertIn(user["id"], self._store_ids())

    def test_missing_origin_is_treated_as_user_fail_safe(self):
        # Records seeded by legacy adapters carry no origin at all; with a temp
        # cwd they must still be protected so existing fixtures never change.
        raw = [{"id": "proj-raw", "name": "Raw", "root_cwd": str(self.tmp)}]
        calls = []

        def delete_fn(pid):
            calls.append(pid)

        svc = self._raw_state_service(raw, sessions=[], delete_project=delete_fn)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(report["skipped_protected"], 1)
        skips = self._leaked_skips(res)
        self.assertEqual([s["reason"] for s in skips], ["user_project_protected"])
        self.assertEqual(calls, [])

    def test_active_session_attached_to_project_blocks_prune(self):
        raw = [{"id": "proj-leak", "name": "Leak", "root_cwd": str(self.tmp), "origin": "test"}]
        sessions = [{"id": "s-run", "project_id": "proj-leak", "status": "running"}]
        calls = []

        def delete_fn(pid):
            calls.append(pid)

        svc = self._raw_state_service(raw, sessions=sessions, delete_project=delete_fn)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        skips = self._leaked_skips(res)
        self.assertEqual([s["reason"] for s in skips], ["project_thread_active"])
        self.assertEqual(calls, [])
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)

    def test_thread_projects_mapping_blocks_only_when_thread_is_live(self):
        rec = {"id": "proj-leak", "name": "Leak", "root_cwd": str(self.tmp), "origin": "test"}
        # A live (running) thread mapped to the project blocks the prune.
        svc = self._raw_state_service(
            [rec], {"t1": "proj-leak"}, sessions=[{"id": "t1", "status": "running"}], delete_project=lambda pid: None
        )
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual([s["reason"] for s in self._leaked_skips(res)], ["project_thread_active"])
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)
        # The same mapping with an ARCHIVED thread does not block.
        svc2 = self._raw_state_service(
            [dict(rec)],
            {"t2": "proj-leak"},
            sessions=[{"id": "t2", "status": "running", "archived": True}],
            delete_project=lambda pid: None,
        )
        res2 = svc2.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual(self._leaked_skips(res2), [])
        self.assertEqual(res2["phases"]["leaked_projects"]["pruned"], 1)

    def test_live_lead_seat_blocks_but_dead_seat_does_not(self):
        # A non-archived session bound to the project's Lead seat blocks.
        rec = {
            "id": "proj-leak",
            "name": "Leak",
            "root_cwd": str(self.tmp),
            "origin": "test",
            "lead_thread_id": "lead-1",
        }
        svc = self._raw_state_service(
            [rec], sessions=[{"id": "lead-1", "status": "done"}], delete_project=lambda pid: None
        )
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual([s["reason"] for s in self._leaked_skips(res)], ["project_lead_seat_live"])
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)
        # A lead seat with no session record at all (dead seat) does not block.
        svc2 = self._raw_state_service([dict(rec)], sessions=[], delete_project=lambda pid: None)
        res2 = svc2.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual(self._leaked_skips(res2), [])
        self.assertEqual(res2["phases"]["leaked_projects"]["pruned"], 1)
        # An ARCHIVED lead session does not block either.
        svc3 = self._raw_state_service(
            [dict(rec)],
            sessions=[{"id": "lead-1", "status": "done", "archived": True}],
            delete_project=lambda pid: None,
        )
        res3 = svc3.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual(res3["phases"]["leaked_projects"]["pruned"], 1)

    def test_pack_lead_seat_blocks_too(self):
        rec = {
            "id": "proj-leak",
            "name": "Leak",
            "root_cwd": str(self.tmp),
            "origin": "test",
            "packs": [{"id": "pack_1", "lead_thread_id": "pack-lead-1"}],
        }
        svc = self._raw_state_service(
            [rec], sessions=[{"id": "pack-lead-1", "status": "queued"}], delete_project=lambda pid: None
        )
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual([s["reason"] for s in self._leaked_skips(res)], ["project_lead_seat_live"])
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)

    def test_config_off_disables_the_phase(self):
        self._seed("Leak A", str(self.tmp), origin="test")
        svc = self._store_service(sessions=[], delete_project=lambda pid: None)
        res = svc.run_tick(dry_run=False, now_ts=self.now, overrides={"prune_non_user_projects": False})
        report = res["phases"]["leaked_projects"]
        self.assertFalse(report["enabled"])
        self.assertEqual(report["checked"], 0)
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(self._leaked_skips(res), [])
        self.assertEqual(self._leaked_actions(res), [])

    def test_max_items_per_tick_truncates_pruning(self):
        self._seed("Leak A", str(self.tmp), origin="test")
        self._seed("Leak B", str(self.tmp), origin="test")
        svc = self._store_service(sessions=[], delete_project=lambda pid: None)
        res = svc.run_tick(
            dry_run=True, now_ts=self.now, overrides={"max_items_per_tick": 1}
        )
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["would_prune"], 1)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["truncated_reason"], "max_items_per_tick")
        skips = self._leaked_skips(res)
        exhausted = [s for s in skips if s.get("reason") == "budget_exhausted"]
        self.assertEqual(len(exhausted), 1)
        self.assertTrue(res["summary"]["truncated"])

    def test_phase_budget_s_truncates_and_stops(self):
        self._seed("Leak A", str(self.tmp), origin="test")
        self._seed("Leak B", str(self.tmp), origin="test")
        svc = self._store_service(sessions=[])
        counter = {"n": 0}

        def fake_monotonic():
            counter["n"] += 1
            # worktrees phase_start (1), leaked phase_start (2), project A check (3)
            # stay at 0.0; the project B check (4) blows the budget.
            return 0.0 if counter["n"] <= 3 else 100.0

        with mock.patch.object(_jan.time, "monotonic", side_effect=fake_monotonic):
            res = svc.run_tick(dry_run=True, now_ts=self.now, overrides={"phase_budget_s": 0.1})
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["would_prune"], 1)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["truncated_reason"], "phase_budget_s")
        skips = self._leaked_skips(res)
        self.assertEqual([s.get("reason") for s in skips], ["project_phase_budget_exceeded"])

    def test_real_directory_guardrail_matrix(self):
        missing = _missing_non_temp_dir()
        p_api_real = self._seed("Api real dir", REAL_DIR, origin="api")
        p_test_real = self._seed("Test real dir", REAL_DIR, origin="test")
        p_api_gone = self._seed("Api gone dir", missing, origin="api")
        p_sys_temp = self._seed("System temp dir", str(self.tmp), origin="system")
        p_sys_gone = self._seed("System gone dir", missing, origin="system")
        p_test_nocwd = self._seed("Test no cwd", "", origin="test")
        svc = self._store_service(sessions=[])
        res = svc.run_tick(dry_run=True, now_ts=self.now)
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["checked"], 6)
        self.assertEqual(report["would_prune"], 5)
        self.assertEqual(report["skipped_protected"], 1)
        actions = {a["target"]: a for a in self._leaked_actions(res)}
        self.assertEqual(actions[p_api_gone["id"]]["reason"], "api_origin_cwd_gone")
        self.assertEqual(actions[p_sys_temp["id"]]["reason"], "temp_test_cwd")
        self.assertEqual(actions[p_sys_gone["id"]]["reason"], "system_origin_cwd_gone")
        self.assertEqual(actions[p_test_nocwd["id"]]["reason"], "missing_cwd")
        self.assertEqual(actions[p_test_real["id"]]["reason"], "test_origin")
        skips = {s["project_id"]: s for s in self._leaked_skips(res)}
        self.assertEqual(skips[p_api_real["id"]]["reason"], "project_cwd_real_directory")
        # The protected real-directory project survives the dry run untouched.
        self.assertIn(p_api_real["id"], self._store_ids())

    def test_live_mode_without_delete_adapter_reports_and_skips(self):
        self._seed("Leak A", str(self.tmp), origin="test")
        svc = self._store_service(sessions=[])  # no delete_project adapter
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(report["would_prune"], 0)
        self.assertEqual(self._leaked_actions(res), [])
        skips = self._leaked_skips(res)
        self.assertEqual([s.get("reason") for s in skips], ["delete_adapter_unavailable"])
        # The store is untouched and no budget was consumed by the phase.
        self.assertEqual(len(self._store_ids()), 1)
        self.assertEqual(res["budget"]["used"], 0)

    def test_delete_failure_is_audited_and_contained(self):
        self._seed("Leak A", str(self.tmp), origin="test")

        def boom(pid):
            raise RuntimeError("store exploded")

        svc = self._store_service(sessions=[], delete_project=boom)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        report = res["phases"]["leaked_projects"]
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["pruned"], 0)
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("store exploded", report["errors"][0])
        skips = self._leaked_skips(res)
        self.assertEqual([s.get("reason") for s in skips], ["delete_project_failed"])
        self.assertEqual(self._leaked_actions(res), [])
        self.assertTrue(res["ok"])  # a failed delete never crashes the tick

    def test_phase_never_touches_den_lead_or_unrelated_state(self):
        # The den lead's own cwd is protected via the safety context; a leaked
        # project pointing at the same real directory is still guarded by 5.
        den_cwd = REAL_DIR
        adapters = self._base_adapters(sessions=[])
        adapters["load_den_lead"] = lambda: {"thread_id": "den-1", "cwd": den_cwd}
        adapters["load_projects_state"] = lambda: _projects.load_projects_state(
            path=self.index, projects_dir=self.pdir
        )
        self._seed("Api real dir", den_cwd, origin="api")
        svc = self._service(adapters)
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        skips = self._leaked_skips(res)
        self.assertEqual([s.get("reason") for s in skips], ["project_cwd_real_directory"])
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)

    def test_update_project_cannot_demote_user_origin(self):
        # Must-fix #1 regression: PATCH payload with empty/bogus/non-user origin
        # must NEVER demote a user project (e.g. Media Server with empty root_cwd).
        proj, _ = _projects.create_project(
            {"name": "Media Server", "root_cwd": "", "origin": "user"},
            path=self.index,
            projects_dir=self.pdir,
        )
        self.assertEqual(proj["origin"], "user")
        for bad_origin in ("", None, "bogus", "test", "api", "system"):
            updated, _ = _projects.update_project(
                proj["id"],
                {"description": "updated", "origin": bad_origin},
                path=self.index,
                projects_dir=self.pdir,
            )
            self.assertEqual(updated["origin"], "user", f"demoted on origin={bad_origin!r}")
        svc = self._store_service(
            sessions=[],
            delete_project=lambda pid: _projects.delete_project(
                pid, path=self.index, projects_dir=self.pdir
            ),
        )
        res = svc.run_tick(dry_run=False, now_ts=self.now)
        self.assertEqual(res["phases"]["leaked_projects"]["pruned"], 0)
        self.assertIn(proj["id"], self._store_ids())


if __name__ == "__main__":
    unittest.main(verbosity=2)