"""Hermetic tests for wp-4y0.40 — Pulse wind_down Auto-Resume Paradox & interrupted-seat resume.

Closes the post-Pulse work drops from retro brg_1363139f78 (#1 & #2):

1. wind_down Auto-Resume Paradox: when Alphas obey ``wind_down`` and stop
   spawning, ``active_runs`` drops to 0 by ``lock_drain`` and the drain snapshot
   lists no affected projects. The restart manifest must still resume:
   - projects seen active earlier in the cycle (``_cycle_affected_projects``);
   - every active (non-archived) project with Ready-Queue Auto-Wake opted in
     (``auto_drain_ready``, default off) or unread Bridge inbox memos;
   - leadless-primary packs fall back to any Pack with a live
     ``lead_thread_id`` (leadless Packs are skipped).
2. Interrupted non-Lead Alphas/Betas: running ``alpha``/``beta``/``manager``
   seats that are not already a resumed Lead get ``interrupted_self`` entries so
   specialist Alphas (@vesper / @sable / @wren) are never silently killed, and
   per-project ``interrupted_runs`` ride on the project entry and render in the
   ``[Pulse Auto-Resume]`` wake message.
3. The manifest carries compact ``active_runs_at_restart`` summaries
   (``{id, role, label, parent_id, project_id}``).

Safety rails:
- NEVER runs a real process restart (restart executors are mocked recorders).
- NEVER touches live ``~/.claude`` or ``~/.wolfepack`` state (temp dir plus
  ``tests/_isolation.py`` sandbox). No HTTP server: all assertions go through
  direct ``tick()`` / ``collect_auto_resume_threads()`` calls and manifest reads.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    install_test_sandbox,
    reset_server_caches,
)

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import prompt_reminders  # noqa: E402
import providers as _providers  # noqa: E402
import pulse as _pulse  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc)


DEN_TID = "harness:den-lead-1"
ALPHA_TID = "harness:alpha-lead-1"
VESPER_TID = "harness:alpha-vesper-9"
SABLE_TID = "harness:beta-sable-3"
MGR_TID = "harness:manager-coord-2"
PUP_TID = "harness:pup-active-1"
REVIEWER_TID = "harness:reviewer-5"

WAKE_NOTE = "Your turn was interrupted by the Pulse restart — resume cleanly."


class _RetroMixin:
    """Isolated per-test temp dir + hermetic PulseController (no HTTP server).

    Mirrors ``tests/test_pulse_checkpoints.py::_PulseServerMixin``'s patch set
    minus the HTTP listener: this suite drives ``tick()`` and the resume
    helpers directly and reads ``pending-restart-resume.json`` from disk.
    """

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y040-retro-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir()
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.cfg_path = self.tmp / "wolfeden.json"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.den_lead_path = self.tmp / "den-lead.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.schedules_path = self.tmp / "wolfeden-schedules.json"
        self.resume_path = self.tmp / "pending-restart-resume.json"

        self.fake_now = _utc(2026, 12, 20, 14, 12, 0)
        self.fake_drift = 0
        self.fake_sessions: list[dict] = []
        self.restart_calls: list[dict] = []
        self.sse_events: list[tuple[str, dict]] = []

        os.environ.pop("WOLFEPACK_PENDING_RESTART_RESUME_PATH", None)

        self.cfg_path.write_text(json.dumps({
            "default_cwd": str(self.repo_dir),
            "pulse_enabled": True,
            "pulse_interval_min": 30,
            "pulse_wind_down_min": 5,
            "pulse_grace_sec": 180,
            "pulse_skip_if_clean": True,
        }), encoding="utf-8")
        self.alphas_path.write_text(json.dumps({"alphas": []}), encoding="utf-8")
        self.profiles_path.write_text(json.dumps(_providers._default_state()), encoding="utf-8")
        self.schedules_path.write_text("[]", encoding="utf-8")

        def _fake_schedule_restart(**kwargs):
            self.restart_calls.append(dict(kwargs))
            return None

        def _fake_publish(event_type, payload):
            self.sse_events.append((event_type, payload))

        def _fake_deliver_bridge(tid, envelope, is_bridge_reply=False):
            return True, ""

        def _fake_boot_den(dl, *, prompt_text="", payload=None):
            return 202, {"ok": True, "id": "harness:den-booted-1"}

        self._patches = [
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_restart_drain, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path),
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path),
            mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path),
            mock.patch.object(_scheduler, "DEFAULT_SCHEDULES_PATH", self.schedules_path),
            mock.patch.object(_server, "_schedule_server_restart", side_effect=_fake_schedule_restart),
            mock.patch.object(_server, "_execute_server_restart", side_effect=AssertionError("must never execute real restart")),
            mock.patch.object(_server, "_list_sessions", side_effect=lambda *_a, **_kw: list(self.fake_sessions)),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver_bridge),
            mock.patch.object(_server, "_boot_den_lead_seat", side_effect=_fake_boot_den),
            mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=_fake_publish),
        ]
        for p in self._patches:
            p.start()

        reset_server_caches()
        _server._RESTART_IN_PROGRESS = False
        if _server._RESTART_LOCK.locked():
            try:
                _server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        _restart_drain.reset_drain_state()

        self.pulse_ctrl = _pulse.PulseController(
            _server,
            repo_dir=self.repo_dir,
            boot_sha="bootsha111111111111111111111111111111111",
            now_fn=lambda: self.fake_now,
            drift_provider=lambda _boot: self.fake_drift,
            drift_cache_ttl_s=0.0,
        )
        _server._PULSE_SERVICE = self.pulse_ctrl

    def tearDown(self) -> None:
        _restart_drain.reset_drain_state()
        _server._reset_pulse_state()
        _server._RESTART_IN_PROGRESS = False
        if _server._RESTART_LOCK.locked():
            try:
                _server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        for p in reversed(self._patches):
            p.stop()
        reset_server_caches()
        self._tmp.cleanup()
        super().tearDown()

    # --- Seeding helpers ----------------------------------------------------

    def _proj(
        self,
        pid: str,
        slug: str,
        name: str,
        *,
        lead_thread_id: str | None = None,
        lead_alpha_handle: str | None = None,
        root_cwd=None,
        packs=None,
        thread_packs=None,
        primary_pack_id=None,
        auto_drain_ready: bool | None = None,
        status: str | None = None,
    ) -> dict:
        p: dict = {
            "id": pid,
            "slug": slug,
            "name": name,
            "root_cwd": str(root_cwd or self.tmp),
            "status": status or "active",
        }
        if lead_thread_id:
            p["lead_thread_id"] = lead_thread_id
        if lead_alpha_handle:
            p["lead_alpha_handle"] = lead_alpha_handle
        if packs is not None:
            p["packs"] = packs
        if thread_packs is not None:
            p["thread_packs"] = thread_packs
        if primary_pack_id:
            p["primary_pack_id"] = primary_pack_id
        if auto_drain_ready is not None:
            p["auto_drain_ready"] = bool(auto_drain_ready)
        return p

    def _seed_projects_state(self, projects: list[dict], thread_projects: dict | None = None) -> None:
        st = {
            "version": 3,
            "projects": projects,
            "thread_projects": dict(thread_projects or {}),
        }
        self.projects_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
        # Fresh-load guarantee: projects._load_unlocked prefers the per-project
        # manifest (projects_dir/<pid>/project.json) written during lazy
        # migration, which would shadow a re-seeded index record. Only the
        # manifest is removed — sibling files (e.g. inbox.json) are kept.
        for p in projects:
            pid = str((p or {}).get("id") or "").strip()
            if not pid:
                continue
            try:
                (self.projects_dir / pid / "project.json").unlink()
            except OSError:
                pass

    def _seed_den_lead(self, *, thread_id: str = DEN_TID, alpha_handle: str = "wolfe") -> None:
        self.alphas_path.write_text(
            json.dumps({
                "alphas": [
                    {
                        "handle": alpha_handle,
                        "name": "Wolfe",
                        "model": "claude-opus-4-6",
                        "pack_id": "claude",
                    }
                ]
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        self.den_lead_path.write_text(
            json.dumps({
                "version": 1,
                "alpha_handle": alpha_handle,
                "thread_id": thread_id,
                "model_stack_id": "claude",
                "scope": "den",
                "direct_wake_policy": "only_when_no_live_lead",
                "can_solve_alpha_permissions": True,
                "updated_at": "2026-12-21T09:00:00Z",
            }, indent=2) + "\n",
            encoding="utf-8",
        )

    def _seed_inbox(self, pid: str, messages: list[dict]) -> None:
        d = self.projects_dir / pid
        d.mkdir(parents=True, exist_ok=True)
        (d / "inbox.json").write_text(
            json.dumps({"version": 1, "messages": messages}, indent=2) + "\n",
            encoding="utf-8",
        )

    def _read_manifest(self) -> dict:
        return json.loads(self.resume_path.read_text(encoding="utf-8"))


# =============================================================================
# 1. wind_down Auto-Resume Paradox (retro brg_1363139f78 #1)
# =============================================================================


class TestWindDownParadox(_RetroMixin, unittest.TestCase):
    def test_obedient_wind_down_zero_active_runs_still_resumes_project(self):
        """An Alpha that obeys wind_down drains to 0 runs — the cycle tracking
        must still put its project (and the Den Lead) in the resume manifest."""
        self._seed_den_lead()
        self._seed_projects_state(
            [self._proj("proj-alpha", "alpha", "Alpha Project",
                        lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_dir)],
            {ALPHA_TID: "proj-alpha", PUP_TID: "proj-alpha"},
        )
        self.fake_drift = 2
        den = {"id": DEN_TID, "source": "harness", "role": "den_lead", "status": "running",
               "cwd": str(self.repo_dir), "label": "Den Lead"}
        self.fake_now = _utc(2026, 12, 20, 14, 26, 0)
        self.fake_sessions = [
            {"id": PUP_TID, "source": "harness", "role": "pup", "status": "running",
             "project_id": "proj-alpha", "cwd": str(self.repo_dir),
             "label": "Wrapping Pup", "parent_id": ALPHA_TID},
            den,
        ]
        res_wind = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_wind["status"]["phase"], "wind_down")
        # Cycle tracking saw proj-alpha while the Pup was still running.
        self.assertEqual([p["id"] for p in self.pulse_ctrl._cycle_affected_projects], ["proj-alpha"])

        # The Alpha obeys wind_down: the Pup finishes before the lock boundary.
        self.fake_sessions = [den]
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        res_drain = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_drain["action"], "entered_lock_drain")
        self.assertTrue(_restart_drain.is_draining())

        # The paradox: active_runs == 0 at lock_drain. Before wp-4y0.40 this
        # manifest carried only the Den Lead and dropped #wolfepack.
        self.fake_now = _utc(2026, 12, 20, 14, 30, 5)
        res_go = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_go["action"], "restarting")
        self.assertFalse(res_go["grace_elapsed"])
        self.assertEqual(len(self.restart_calls), 1)

        rec = self._read_manifest()
        self.assertEqual(rec["source"], "pulse")
        threads = rec["auto_resume_threads"]
        lead_ids = [t["lead_thread_id"] for t in threads]
        self.assertIn(ALPHA_TID, lead_ids)
        self.assertIn(DEN_TID, lead_ids)
        alpha_entry = next(t for t in threads if t["lead_thread_id"] == ALPHA_TID)
        self.assertEqual(alpha_entry["role"], "alpha")
        self.assertEqual(alpha_entry["project_id"], "proj-alpha")
        self.assertEqual(rec["active_runs_at_restart"], [])
        # The cycle's plan is consumed once the checkpoint restart executes.
        self.assertEqual(self.pulse_ctrl._cycle_affected_projects, [])

    def test_zero_run_scan_resumes_optin_and_unread_memo_projects(self):
        self._seed_projects_state([
            self._proj("proj-optin", "optin", "Opt-In Project",
                       lead_thread_id="harness:optin-lead-1", lead_alpha_handle="optlead",
                       auto_drain_ready=True),
            self._proj("proj-plain", "plain", "Plain Project",
                       lead_thread_id="harness:plain-lead-1", lead_alpha_handle="plainlead"),
            self._proj("proj-archived", "arch", "Archived Project",
                       lead_thread_id="harness:arch-lead-1", lead_alpha_handle="archlead",
                       status="archived", auto_drain_ready=True),
            self._proj("proj-memo", "memo", "Memo Project",
                       lead_thread_id="harness:memo-lead-1", lead_alpha_handle="memolead"),
        ])
        self._seed_inbox("proj-memo", [
            {"id": "m1", "status": "unread", "subject": "needs attention"},
            {"id": "m2", "status": "acknowledged", "subject": "old news"},
        ])
        self._seed_inbox("proj-archived", [
            {"id": "m3", "status": "unread", "subject": "archived memo"},
        ])

        out = _pulse.collect_auto_resume_threads(_server, [], active_runs=[])
        tids = [e["lead_thread_id"] for e in out]
        # Ready-Queue opt-in project + unread-memo project resume; the plain and
        # the archived (even with an unread memo) project never wake.
        self.assertEqual(sorted(tids), sorted(["harness:optin-lead-1", "harness:memo-lead-1"]))

        # Scan items dedupe against affected entries: proj-plain enters exactly
        # once, via the affected list.
        affected = [{"id": "proj-plain", "slug": "plain", "name": "Plain Project", "active_run_ids": []}]
        out2 = _pulse.collect_auto_resume_threads(_server, affected, active_runs=[])
        tids2 = [e["lead_thread_id"] for e in out2]
        self.assertEqual(tids2.count("harness:plain-lead-1"), 1)
        self.assertEqual(
            sorted(tids2),
            sorted(["harness:plain-lead-1", "harness:optin-lead-1", "harness:memo-lead-1"]),
        )

    def test_zero_run_scan_inactive_when_runs_present_or_legacy_call(self):
        self._seed_projects_state([
            self._proj("proj-optin", "optin", "Opt-In Project",
                       lead_thread_id="harness:optin-lead-1", lead_alpha_handle="optlead",
                       auto_drain_ready=True),
        ])
        # Legacy call without the active_runs kwarg: unchanged behaviour, no scan.
        out_legacy = _pulse.collect_auto_resume_threads(_server, [])
        self.assertEqual(out_legacy, [])
        # Non-empty active runs: the scan stays dormant (a pup run creates no lead).
        out_busy = _pulse.collect_auto_resume_threads(
            _server, [],
            active_runs=[{"id": "harness:pup-x", "role": "pup", "project_id": "proj-optin"}],
        )
        self.assertEqual(out_busy, [])
        # Contrast: an empty run list does trigger the opt-in scan.
        out_zero = _pulse.collect_auto_resume_threads(_server, [], active_runs=[])
        self.assertEqual([e["lead_thread_id"] for e in out_zero], ["harness:optin-lead-1"])

    def test_leadless_pack_skipped_for_live_pack_lead(self):
        affected = [{"id": "proj-multi", "slug": "multi", "name": "Multi Pack",
                     "active_run_ids": ["harness:run-1"]}]

        # Case 1: no primary configured and the active run maps to a leadless
        # pack — fall back to any Pack with a live lead_thread_id instead of
        # dropping the resume. (v3 note: projects._sync_project_pack_mirrors
        # mirrors the primary pack's seat onto the project top level, so a
        # project-level lead is only meaningful alongside primary_pack_id.)
        packs_ab = [
            {"id": "pack-a", "slug": "a", "name": "A Pack", "lead_alpha_handle": "alead"},
            {"id": "pack-b", "slug": "b", "name": "B Pack",
             "lead_thread_id": "harness:packb-lead-1", "lead_alpha_handle": "blead"},
        ]
        self._seed_projects_state([
            self._proj("proj-multi", "multi", "Multi Pack", packs=packs_ab,
                       thread_packs={"harness:run-1": "pack-a"}),
        ])
        out = _pulse.collect_auto_resume_threads(_server, affected)
        self.assertEqual([e["lead_thread_id"] for e in out], ["harness:packb-lead-1"])
        self.assertEqual(out[0]["lead_alpha_handle"], "blead")

        # Case 2: the primary pack holds the lead (mirrored to the project's
        # top level) and the active run maps to a leadless pack: the primary
        # Lead wins the fallback, not the first leadless-pack neighbour.
        packs_abc = packs_ab + [
            {"id": "pack-c", "slug": "c", "name": "C Pack",
             "lead_thread_id": "harness:packc-lead-1", "lead_alpha_handle": "clead"},
        ]
        self._seed_projects_state([
            self._proj("proj-multi", "multi", "Multi Pack", packs=packs_abc,
                       primary_pack_id="pack-c", thread_packs={"harness:run-1": "pack-a"}),
        ])
        out2 = _pulse.collect_auto_resume_threads(_server, affected)
        self.assertEqual([e["lead_thread_id"] for e in out2], ["harness:packc-lead-1"])


# =============================================================================
# 2. Interrupted non-Lead Alphas/Betas & child context (retro #2)
# =============================================================================


class TestInterruptedSeats(_RetroMixin, unittest.TestCase):
    def _run(self, rid: str, role: str, label: str, parent: str = "") -> dict:
        return {"id": rid, "kind": "session", "role": role, "status": "running",
                "project_id": "proj-alpha", "project_slug": "alpha",
                "project_name": "Alpha Project", "label": label, "title": label,
                "parent_id": parent}

    def test_interrupted_specialist_alpha_beta_manager_resume_on_own(self):
        self._seed_projects_state([
            self._proj("proj-alpha", "alpha", "Alpha Project",
                       lead_thread_id=ALPHA_TID, lead_alpha_handle="torin"),
        ])
        runs = [
            self._run(ALPHA_TID, "alpha", "torin (Lead)", parent=DEN_TID),
            self._run(VESPER_TID, "alpha", "@vesper", parent=DEN_TID),
            self._run(SABLE_TID, "beta", "sable (Design)"),
            self._run(MGR_TID, "manager", "mgr coord"),
            self._run(PUP_TID, "pup", "Wrapping Pup", parent=ALPHA_TID),
            self._run(REVIEWER_TID, "reviewer", "Code Reviewer"),
        ]
        affected = [{"id": "proj-alpha", "slug": "alpha", "name": "Alpha Project",
                     "active_run_ids": [r["id"] for r in runs]}]
        out = _pulse.collect_auto_resume_threads(_server, affected, active_runs=runs)
        by_tid = {e["lead_thread_id"]: e for e in out}

        # Lead + the three lead-role seats; Pups and Reviewers are context only.
        self.assertEqual(len(out), 4)
        self.assertNotIn("interrupted_self", by_tid[ALPHA_TID])
        self.assertEqual(by_tid[VESPER_TID]["role"], "alpha")
        self.assertTrue(by_tid[VESPER_TID]["interrupted_self"])
        self.assertEqual(by_tid[VESPER_TID]["lead_alpha_handle"], "@vesper")
        self.assertEqual(by_tid[VESPER_TID]["active_run_ids"], [VESPER_TID])
        self.assertEqual(by_tid[SABLE_TID]["role"], "beta")
        self.assertTrue(by_tid[SABLE_TID]["interrupted_self"])
        self.assertEqual(by_tid[MGR_TID]["role"], "manager")
        self.assertTrue(by_tid[MGR_TID]["interrupted_self"])
        self.assertNotIn(PUP_TID, by_tid)
        self.assertNotIn(REVIEWER_TID, by_tid)

        # The Lead entry carries the interrupted child/worker context.
        ir = by_tid[ALPHA_TID]["interrupted_runs"]
        self.assertEqual([r["id"] for r in ir], [VESPER_TID, SABLE_TID, MGR_TID, PUP_TID, REVIEWER_TID])
        pup_ir = next(r for r in ir if r["id"] == PUP_TID)
        self.assertEqual(pup_ir, {"id": PUP_TID, "role": "pup", "label": "Wrapping Pup"})

    def test_manifest_active_run_summaries_end_to_end(self):
        """Full cycle: summary dicts + interrupted specialist + child context land
        in ``pending-restart-resume.json``."""
        self._seed_den_lead()
        self._seed_projects_state(
            [self._proj("proj-alpha", "alpha", "Alpha Project",
                        lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_dir)],
            {ALPHA_TID: "proj-alpha", PUP_TID: "proj-alpha", VESPER_TID: "proj-alpha"},
        )
        self.fake_drift = 3
        den = {"id": DEN_TID, "source": "harness", "role": "den_lead", "status": "running",
               "cwd": str(self.repo_dir), "label": "Den Lead"}
        pup = {"id": PUP_TID, "source": "harness", "role": "pup", "status": "running",
               "project_id": "proj-alpha", "cwd": str(self.repo_dir),
               "label": "Wrapping Pup", "parent_id": ALPHA_TID}
        vesper = {"id": VESPER_TID, "source": "harness", "role": "alpha", "status": "running",
                  "project_id": "proj-alpha", "cwd": str(self.repo_dir),
                  "label": "@vesper", "parent_id": DEN_TID}
        self.fake_sessions = [pup, vesper, den]

        self.fake_now = _utc(2026, 12, 20, 14, 26, 0)
        self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.fake_now = _utc(2026, 12, 20, 14, 33, 0)
        res_go = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_go["action"], "restarting")
        self.assertTrue(res_go["grace_elapsed"])

        rec = self._read_manifest()
        summary = {str(s["id"]): s for s in rec["active_runs_at_restart"]}
        self.assertEqual(summary[PUP_TID], {
            "id": PUP_TID,
            "role": "pup",
            "label": "Wrapping Pup",
            "parent_id": ALPHA_TID,
            "project_id": "proj-alpha",
        })
        self.assertEqual(summary[VESPER_TID]["role"], "alpha")
        self.assertEqual(summary[VESPER_TID]["label"], "@vesper")

        by_tid = {t["lead_thread_id"]: t for t in rec["auto_resume_threads"]}
        self.assertIn(ALPHA_TID, by_tid)
        self.assertIn(VESPER_TID, by_tid)
        self.assertIn(DEN_TID, by_tid)
        vesper_entry = by_tid[VESPER_TID]
        self.assertTrue(vesper_entry["interrupted_self"])
        self.assertEqual(vesper_entry["role"], "alpha")
        self.assertNotIn("interrupted_self", by_tid[ALPHA_TID])
        ir_ids = [r["id"] for r in by_tid[ALPHA_TID].get("interrupted_runs", [])]
        self.assertIn(PUP_TID, ir_ids)
        self.assertIn(VESPER_TID, ir_ids)
        self.assertNotIn(ALPHA_TID, ir_ids)

    def test_wake_message_renders_interrupted_context_and_note(self):
        manifest = {"source": "pulse", "pulse_window": "2026-12-20T14:30:00Z", "drift_commits": 2}

        # Lead entry with 10 interrupted children: the message lists at most 8.
        entry = {
            "lead_thread_id": ALPHA_TID,
            "project_name": "Alpha Project",
            "interrupted_runs": [
                {"id": "harness:pup-%d" % i, "role": "pup", "label": "Pup %d" % i}
                for i in range(10)
            ],
        }
        with mock.patch.object(_server, "_enqueue_parent_callback") as enq:
            enq.return_value = {"drained": 1, "queued": 0}
            ok = _server._wake_pulse_auto_resume_thread(entry, manifest)
        self.assertTrue(ok)
        msg = enq.call_args[0][1]["message"]
        self.assertIn("[Pulse Auto-Resume | window: 2026-12-20T14:30:00Z | drift: 2]", msg)
        self.assertIn("Project: Alpha Project.", msg)
        self.assertIn("Interrupted runs at restart:", msg)
        self.assertIn("- harness:pup-0 (pup): Pup 0", msg)
        self.assertIn("- harness:pup-7 (pup): Pup 7", msg)
        self.assertNotIn("harness:pup-8", msg)
        # wp-4y0.46: the shared session-init reminder adds 2 bullet lines.
        self.assertEqual(msg.count("\n- "), 10)
        self.assertIn(prompt_reminders.REMINDER_MARKER, msg)
        self.assertNotIn(WAKE_NOTE, msg)

        # interrupted_self seat: own-interruption note, no child bullets.
        entry_self = {"lead_thread_id": VESPER_TID, "project_name": "Alpha Project",
                      "interrupted_self": True}
        with mock.patch.object(_server, "_enqueue_parent_callback") as enq2:
            enq2.return_value = {"drained": 1, "queued": 0}
            _server._wake_pulse_auto_resume_thread(entry_self, manifest)
        msg2 = enq2.call_args[0][1]["message"]
        self.assertIn(WAKE_NOTE, msg2)
        self.assertNotIn("Interrupted runs at restart:", msg2)

        # Plain entry: base message unchanged.
        entry_plain = {"lead_thread_id": ALPHA_TID, "project_name": "Alpha Project"}
        with mock.patch.object(_server, "_enqueue_parent_callback") as enq3:
            enq3.return_value = True
            _server._wake_pulse_auto_resume_thread(entry_plain, manifest)
        msg3 = enq3.call_args[0][1]["message"]
        self.assertNotIn("Interrupted runs at restart:", msg3)
        self.assertNotIn("interrupted by the Pulse restart", msg3)