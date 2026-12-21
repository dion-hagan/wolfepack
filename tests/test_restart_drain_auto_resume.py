"""Hermetic tests for wp-4y0.12 — auto-resume persistence on Den-Lead / API restarts.

Covers the ``wp-4y0.12`` fix across ``restart_drain.py``, ``pulse.py`` and ``server.py``:

1. Den-Lead ``POST /api/server/restart`` after a clean graceful drain (``server_restart_mode='ask'``,
   ``active_count == 0``): the persisted ``pending-restart-resume.json`` records
   ``mode='graceful'``, ``source='den_lead'``, only the projects affected when the drain began
   (idle projects excluded), ``auto_resume_consumed=False`` and an ``auto_resume_threads`` list
   covering the yielded Project Lead Alphas plus the Den Lead; ``run_boot_auto_resume`` then
   wakes exactly those Leads on "boot".
2. Multi-project graceful drain preserves EVERY project that was active when the drain began,
   even after some of them yield mid-drain, with zero duplicate resume threads.
3. Immediate (non-draining) ``POST /api/server/restart``: ``force=True`` over active runs and an
   explicit ``affected_project_ids`` payload both persist ``auto_resume_threads`` with
   ``source='api'``; a bare reason-only restart (zero active runs, zero affected projects)
   persists the record WITHOUT ``auto_resume_threads`` so unrelated idle projects are never woken.
4. Explicit ``extra_fields['auto_resume_threads']`` (Pulse compatibility) is preserved verbatim —
   including an explicit empty list — instead of being clobbered by auto-collection.
5. ``run_boot_auto_resume`` safety: duplicate thread IDs woken once, busy Leads skipped,
   partial-spawn-failure rollback + retry without double-waking, ``max_retries`` exhaustion,
   and a manifest dismissed mid-wake is never resurrected.
6. ``_wake_pulse_auto_resume_thread`` maps the ``_enqueue_parent_callback`` delivery-status dict
   (``drained``/``queued``) to a bool, a False result triggers rollback via the default wake fn,
   and a non-pulse ``source='den_lead'`` manifest keeps the ``[Pulse Auto-Resume`` prefix while
   reflecting the server-restart reason.
7. v3 multi-pack ``collect_auto_resume_threads`` targets the Pack whose threads were active
   (via ``thread_packs``) without waking an idle Pack's Lead.

Safety rails:
- NEVER runs a real process restart inside the test process (``_schedule_server_restart`` and
  ``_execute_server_restart`` are patched to in-memory recorders).
- NEVER reads or mutates live ``~/.claude`` or ``~/.wolfepack`` state (per-test temp dir plus
  ``tests/_isolation.py`` sandbox; ``WOLFEPACK_PENDING_RESTART_RESUME_PATH`` and
  ``WOLFEPACK_TASKS_LOG_DIR`` are pinned to the sandbox for the duration of each test).
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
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

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import pulse as _pulse  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

# Canonical harness thread IDs used across the suite.
DEN_TID = "harness:den-lead-1"
ALPHA_TID = "harness:alpha-lead-1"
BETA_TID = "harness:beta-lead-1"
IDLE_TID = "harness:idle-lead-1"


class _WakeRecorder:
    """Stand-in ``wake_lead_fn`` recording every wake and returning canned outcomes."""

    def __init__(self, results=None):
        # tid -> True | False | Exception instance (anything else defaults to True).
        self.results = dict(results or {})
        self.calls: list[str] = []
        self.entries: list[dict] = []
        self.manifests: list[dict] = []

    def __call__(self, entry, manifest):
        tid = str((entry or {}).get("lead_thread_id") or "")
        self.calls.append(tid)
        self.entries.append(entry)
        self.manifests.append(manifest)
        behavior = self.results.get(tid, True)
        if isinstance(behavior, BaseException):
            raise behavior
        return bool(behavior)


class _AutoResumeServerMixin:
    """Isolated per-test temp dir + hermetic WolfeDen HTTP server with mocked restart."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y012-auto-resume-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo_a = self.tmp / "repo-alpha"
        self.repo_b = self.tmp / "repo-beta"
        self.repo_a.mkdir()
        self.repo_b.mkdir()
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
        self.tasks_log_dir = self.tmp / "task-logs"
        self.tasks_log_dir.mkdir()

        # Env hygiene: pin the resume manifest + bg-task log dir into the sandbox so
        # nothing (not even a leaked env var) can redirect writes to the live home.
        self._saved_env: dict[str, str | None] = {}
        for key in ("WOLFEPACK_PENDING_RESTART_RESUME_PATH", "WOLFEPACK_TASKS_LOG_DIR"):
            self._saved_env[key] = os.environ.get(key)
            if key in os.environ:
                os.environ.pop(key)
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(self.tasks_log_dir)

        self.restart_schedule_calls = []
        self.restart_execute_calls = []
        self.bridge_deliveries = []
        self.den_boot_calls = []
        self.fake_sessions: list[dict] = []

        def _fake_execute(**kwargs):
            self.restart_execute_calls.append(kwargs)

        def _fake_schedule(**kwargs):
            self.restart_schedule_calls.append(kwargs)
            _server._RESTART_IN_PROGRESS = True
            _fake_execute(**kwargs)

        def _fake_deliver(tid, envelope, is_bridge_reply=False):
            self.bridge_deliveries.append({
                "thread_id": tid,
                "envelope": envelope,
                "is_bridge_reply": is_bridge_reply,
            })
            return True, ""

        def _fake_boot_den(dl, *, prompt_text="", payload=None):
            self.den_boot_calls.append({"den_lead": dl, "prompt_text": prompt_text, "payload": payload})
            return 202, {"ok": True, "id": "harness:den-booted-1"}

        self._patchers = [
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            mock.patch.object(_server, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_restart_drain, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path),
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path),
            mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path),
            mock.patch.object(_scheduler, "DEFAULT_SCHEDULES_PATH", self.schedules_path),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            mock.patch.object(_server, "_list_sessions", side_effect=lambda *a, **k: list(self.fake_sessions)),
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(_server, "_execute_server_restart", side_effect=_fake_execute),
            mock.patch.object(_server, "_schedule_server_restart", side_effect=_fake_schedule),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver),
            mock.patch.object(_server, "_boot_den_lead_seat", side_effect=_fake_boot_den),
            mock.patch.object(_server.WolfeDenHandler, "log_message"),
        ]
        for p in self._patchers:
            p.start()

        _server._CRON_SCHEDULER = None
        _restart_drain.reset_drain_state()
        _server._RESTART_IN_PROGRESS = False
        try:
            _server._RESTART_LOCK.release()
        except RuntimeError:
            pass
        reset_server_caches()

        # Issue a test runtime token for the authenticated Den Lead caller.
        self.tok_den = _server._issue_thread_token(
            DEN_TID, tier="den_lead", project_id="", alpha_handle="wolfe"
        )

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._http_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._http_thread.start()
        self.addCleanup(self._cleanup_hermetic)

    def _cleanup_hermetic(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        if _server._CRON_SCHEDULER is not None:
            try:
                _server._CRON_SCHEDULER.stop()
            except Exception:
                pass
            _server._CRON_SCHEDULER = None
        mgr = getattr(_server, "_BG_TASKS", None)
        if mgr is not None and pathlib.Path(mgr.log_dir) == self.tasks_log_dir:
            try:
                mgr.shutdown_all()
            except Exception:
                pass
            _server._BG_TASKS = None
        _restart_drain.reset_drain_state()
        _server._RESTART_IN_PROGRESS = False
        try:
            _server._RESTART_LOCK.release()
        except RuntimeError:
            pass
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass
        for key, old in self._saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        reset_server_caches()
        self._tmp.cleanup()

    # --- HTTP helpers -------------------------------------------------------

    def _auth(self, token: str) -> dict:
        return {"Authorization": "Bearer " + token}

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        if headers is not None:
            hdrs = dict(headers)
        else:
            hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(data) if data else {}
            except ValueError:
                parsed = {"_raw": data}
            return resp.status, parsed, dict(resp.getheaders())
        finally:
            conn.close()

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
    ) -> dict:
        p: dict = {
            "id": pid,
            "slug": slug,
            "name": name,
            "root_cwd": str(root_cwd or self.tmp),
            "status": "active",
        }
        if lead_thread_id:
            p["lead_thread_id"] = lead_thread_id
        if lead_alpha_handle:
            p["lead_alpha_handle"] = lead_alpha_handle
        if packs is not None:
            p["packs"] = packs
        if thread_packs is not None:
            p["thread_packs"] = thread_packs
        return p

    def _seed_projects_state(self, projects: list[dict], thread_projects: dict | None = None):
        st = {
            "version": 3,
            "projects": projects,
            "thread_projects": dict(thread_projects or {}),
        }
        self.projects_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")

    def _seed_den_lead(self, *, thread_id: str = DEN_TID, alpha_handle: str = "wolfe"):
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

    # --- Manifest helpers ----------------------------------------------------

    def _write_manifest(self, threads: list[dict], **extra) -> dict:
        rec: dict = {
            "saved_at": "2026-12-21T09:00:00Z",
            "previous_pid": os.getpid(),
            "mode": "graceful",
            "drain_mode": "den_lead",
            "force": False,
            "reason": "Harness restart",
            "affected_project_ids": [],
            "affected_projects": [],
            "active_runs_at_restart": [],
            "source": "api",
            "auto_resume_threads": threads,
            "auto_resume_consumed": False,
        }
        rec.update(extra)
        self.resume_path.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
        return rec

    def _read_manifest(self) -> dict | None:
        if not self.resume_path.is_file():
            return None
        return json.loads(self.resume_path.read_text(encoding="utf-8"))

    @staticmethod
    def _thread_entry(tid: str, pid: str = "proj-alpha", handle: str = "torin", role: str = "alpha") -> dict:
        return {
            "project_id": pid,
            "project_slug": "alpha-app",
            "project_name": "Alpha App",
            "lead_thread_id": tid,
            "lead_alpha_handle": handle,
            "active_run_ids": [],
            "role": role,
        }


# =============================================================================
# 1-2. Den-Lead graceful drain -> restart -> boot auto-resume (end to end)
# =============================================================================


class TestDenLeadGracefulAutoResume(_AutoResumeServerMixin, unittest.TestCase):
    def test_den_lead_restart_after_clean_drain_persists_and_boot_resumes(self):
        self._seed_den_lead(thread_id=DEN_TID, alpha_handle="wolfe")
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
                self._proj(
                    "proj-idle", "idle-app", "Idle App",
                    lead_thread_id=IDLE_TID, lead_alpha_handle="idlelead", root_cwd=self.repo_b,
                ),
            ],
            {ALPHA_TID: "proj-alpha", IDLE_TID: "proj-idle"},
        )

        # Default restart mode for a fresh harness config is 'ask'.
        st_cfg, cfg, _ = self._req("GET", "/api/config")
        self.assertEqual(st_cfg, 200)
        self.assertEqual(cfg.get("server_restart_mode"), "ask")

        self.fake_sessions = [
            {"id": ALPHA_TID, "status": "running", "role": "alpha", "cwd": str(self.repo_a)},
            {"id": IDLE_TID, "status": "idle", "role": "alpha", "cwd": str(self.repo_b)},
            {"id": DEN_TID, "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
        ]

        # 1) Start the graceful drain while proj-alpha is still working; proj-idle is idle.
        st, body, _ = self._req(
            "POST", "/api/server/restart/graceful", {"reason": "wp-4y0.12 checkpoint"}
        )
        self.assertEqual(st, 202, body)
        self.assertTrue(body["draining"])
        self.assertEqual(body["affected_project_ids"], ["proj-alpha"])

        # 2) proj-alpha yields cleanly; only the (excluded) Den Lead keeps running.
        self.fake_sessions = [
            {"id": IDLE_TID, "status": "idle", "role": "alpha", "cwd": str(self.repo_b)},
            {"id": DEN_TID, "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
        ]
        st_s, status, _ = self._req("GET", "/api/server/restart/status")
        self.assertEqual(st_s, 200)
        self.assertTrue(status["draining"])
        self.assertEqual(status["active_count"], 0)
        self.assertEqual(status["affected_project_ids"], ["proj-alpha"])

        # 3) Den Lead triggers the restart with force=False (its own thread never self-blocks).
        st_r, body_r, _ = self._req(
            "POST", "/api/server/restart", {"force": False}, headers=self._auth(self.tok_den)
        )
        self.assertEqual(st_r, 202, body_r)
        self.assertTrue(body_r["ok"])
        self.assertEqual(body_r["active_runs_at_restart"], [])
        self.assertEqual(len(self.restart_schedule_calls), 1)
        self.assertEqual(len(self.restart_execute_calls), 1)  # recorder only; no real restart

        # 4) The manifest lands in the sandbox (never live home) with the full resume plan.
        self.assertTrue(self.resume_path.is_file())
        self.assertFalse(is_under_live_home_state(self.resume_path))
        rec = self._read_manifest()
        self.assertEqual(rec["mode"], "graceful")
        self.assertEqual(rec["source"], "den_lead")
        self.assertEqual(rec["affected_project_ids"], ["proj-alpha"])
        self.assertIs(rec["auto_resume_consumed"], False)
        by_tid = {t["lead_thread_id"]: t for t in rec["auto_resume_threads"]}
        self.assertIn(ALPHA_TID, by_tid)
        self.assertEqual(by_tid[ALPHA_TID]["project_id"], "proj-alpha")
        self.assertEqual(by_tid[ALPHA_TID]["lead_alpha_handle"], "torin")
        self.assertIn(DEN_TID, by_tid)
        self.assertEqual(by_tid[DEN_TID]["project_id"], "den")
        self.assertEqual(by_tid[DEN_TID]["lead_alpha_handle"], "wolfe")
        # The idle project's Lead must NOT be in the resume plan.
        self.assertNotIn(IDLE_TID, by_tid)

        # 5) "Boot": consume the manifest and wake exactly the planned Leads.
        wake = _WakeRecorder()
        res = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake)
        self.assertTrue(res["ran"])
        self.assertFalse(res["already_consumed"])
        self.assertFalse(res["rolled_back"])
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["skipped"], [])
        self.assertEqual(wake.calls, [ALPHA_TID, DEN_TID])
        self.assertNotIn(IDLE_TID, wake.calls)

        rec2 = self._read_manifest()
        self.assertIs(rec2["auto_resume_consumed"], True)
        self.assertEqual(rec2["auto_resume_woken_ids"], [ALPHA_TID, DEN_TID])
        # The manifest stays on disk for the UI resume banner until dismissed.
        self.assertTrue(self.resume_path.is_file())

    def test_multi_project_drain_preserves_every_project_active_at_drain_start(self):
        self._seed_den_lead(thread_id=DEN_TID, alpha_handle="wolfe")
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
                self._proj(
                    "proj-beta", "beta-app", "Beta App",
                    lead_thread_id=BETA_TID, lead_alpha_handle="bren", root_cwd=self.repo_b,
                ),
                self._proj(
                    "proj-idle", "idle-app", "Idle App",
                    lead_thread_id=IDLE_TID, lead_alpha_handle="idlelead",
                ),
            ],
            {ALPHA_TID: "proj-alpha", BETA_TID: "proj-beta", IDLE_TID: "proj-idle"},
        )
        self.fake_sessions = [
            {"id": ALPHA_TID, "status": "running", "role": "alpha", "cwd": str(self.repo_a)},
            {"id": BETA_TID, "status": "running", "role": "beta", "cwd": str(self.repo_b)},
            {"id": IDLE_TID, "status": "idle", "role": "alpha", "cwd": str(self.tmp)},
            {"id": DEN_TID, "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
        ]

        # Drain begins with BOTH proj-alpha and proj-beta active.
        st, body, _ = self._req("POST", "/api/server/restart/graceful", {})
        self.assertEqual(st, 202, body)
        self.assertEqual(body["affected_project_ids"], ["proj-alpha", "proj-beta"])

        # proj-alpha yields first: mid-drain status must still remember BOTH projects.
        self.fake_sessions = [
            {"id": BETA_TID, "status": "running", "role": "beta", "cwd": str(self.repo_b)},
            {"id": IDLE_TID, "status": "idle", "role": "alpha", "cwd": str(self.tmp)},
            {"id": DEN_TID, "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
        ]
        st_s, status, _ = self._req("GET", "/api/server/restart/status")
        self.assertEqual(st_s, 200)
        self.assertEqual(status["active_count"], 1)
        self.assertEqual(status["affected_project_ids"], ["proj-alpha", "proj-beta"])

        # proj-beta yields too -> active_count 0, affected list still complete.
        self.fake_sessions = [
            {"id": IDLE_TID, "status": "idle", "role": "alpha", "cwd": str(self.tmp)},
            {"id": DEN_TID, "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
        ]
        st_s2, status2, _ = self._req("GET", "/api/server/restart/status")
        self.assertEqual(st_s2, 200)
        self.assertEqual(status2["active_count"], 0)
        self.assertEqual(status2["affected_project_ids"], ["proj-alpha", "proj-beta"])

        # Den Lead restarts once everything has yielded.
        st_r, body_r, _ = self._req(
            "POST", "/api/server/restart", {"force": False}, headers=self._auth(self.tok_den)
        )
        self.assertEqual(st_r, 202, body_r)

        rec = self._read_manifest()
        self.assertEqual(rec["mode"], "graceful")
        self.assertEqual(rec["source"], "den_lead")
        # EVERY project active when the drain began is preserved; the idle one never appears.
        self.assertEqual(rec["affected_project_ids"], ["proj-alpha", "proj-beta"])
        tids = [t["lead_thread_id"] for t in rec["auto_resume_threads"]]
        self.assertEqual(len(tids), len(set(tids)), "resume threads must have zero duplicates")
        self.assertEqual(tids, [ALPHA_TID, BETA_TID, DEN_TID])
        self.assertNotIn(IDLE_TID, tids)


# =============================================================================
# 3. Immediate (non-draining) POST /api/server/restart behavior
# =============================================================================


class TestImmediateRestartAutoResume(_AutoResumeServerMixin, unittest.TestCase):
    def test_immediate_force_restart_persists_auto_resume_threads(self):
        self._seed_den_lead(thread_id=DEN_TID, alpha_handle="wolfe")
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
            ],
            {ALPHA_TID: "proj-alpha"},
        )
        self.fake_sessions = [
            {"id": ALPHA_TID, "status": "running", "role": "alpha", "cwd": str(self.repo_a)},
        ]

        # Human-triggered immediate restart with force=True over a still-active Lead.
        st, body, _ = self._req("POST", "/api/server/restart", {"force": True})
        self.assertEqual(st, 202, body)
        self.assertEqual(body["active_runs_at_restart"], [ALPHA_TID])

        rec = self._read_manifest()
        self.assertEqual(rec["mode"], "immediate")
        self.assertEqual(rec["source"], "api")
        self.assertTrue(rec["force"])
        self.assertEqual(rec["affected_project_ids"], ["proj-alpha"])
        self.assertIs(rec["auto_resume_consumed"], False)
        tids = {t["lead_thread_id"] for t in rec["auto_resume_threads"]}
        self.assertEqual(tids, {ALPHA_TID, DEN_TID})

    def test_immediate_restart_with_explicit_affected_projects_persists_threads(self):
        self._seed_den_lead(thread_id=DEN_TID, alpha_handle="wolfe")
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
            ],
            {ALPHA_TID: "proj-alpha"},
        )
        self.fake_sessions = []  # nothing running at restart time

        st, body, _ = self._req(
            "POST",
            "/api/server/restart",
            {"affected_project_ids": ["proj-alpha"], "reason": "Rollout window"},
        )
        self.assertEqual(st, 202, body)

        rec = self._read_manifest()
        self.assertEqual(rec["mode"], "immediate")
        self.assertEqual(rec["source"], "api")
        self.assertEqual(rec["reason"], "Rollout window")
        self.assertEqual(rec["affected_project_ids"], ["proj-alpha"])
        self.assertIs(rec["auto_resume_consumed"], False)
        tids = {t["lead_thread_id"] for t in rec["auto_resume_threads"]}
        self.assertEqual(tids, {ALPHA_TID, DEN_TID})

    def test_immediate_restart_without_affected_projects_omits_auto_resume_threads(self):
        self._seed_den_lead(thread_id=DEN_TID, alpha_handle="wolfe")
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
                self._proj(
                    "proj-idle", "idle-app", "Idle App",
                    lead_thread_id=IDLE_TID, lead_alpha_handle="idlelead",
                ),
            ],
            {ALPHA_TID: "proj-alpha", IDLE_TID: "proj-idle"},
        )
        self.fake_sessions = []  # zero active runs, zero affected projects

        st, body, _ = self._req(
            "POST", "/api/server/restart", {"reason": "Manual config reload"}
        )
        self.assertEqual(st, 202, body)

        rec = self._read_manifest()
        self.assertIsNotNone(rec, "reason-only restart still persists the resume record")
        self.assertEqual(rec["mode"], "immediate")
        self.assertEqual(rec["source"], "api")
        self.assertEqual(rec["reason"], "Manual config reload")
        self.assertEqual(rec["affected_project_ids"], [])
        # No affected projects -> no auto-resume plan: unrelated idle Leads are never woken.
        self.assertNotIn("auto_resume_threads", rec)
        self.assertNotIn("auto_resume_consumed", rec)

        wake = _WakeRecorder()
        res = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake)
        self.assertFalse(res["ran"])
        self.assertFalse(res["already_consumed"])
        self.assertEqual(wake.calls, [])
        self.assertEqual(self._read_manifest(), rec)  # boot left the record untouched


# =============================================================================
# 4. Explicit extra_fields['auto_resume_threads'] (Pulse compatibility)
# =============================================================================


class TestExplicitAutoResumeFields(_AutoResumeServerMixin, unittest.TestCase):
    def test_explicit_auto_resume_threads_are_preserved_verbatim(self):
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
            ],
            {ALPHA_TID: "proj-alpha"},
        )
        self.fake_sessions = []
        drain = _restart_drain.enter_graceful_drain(_server, reason="Explicit threads check")
        self.assertTrue(drain["draining"])

        custom = [{
            "project_id": "proj-alpha",
            "project_slug": "alpha-app",
            "project_name": "Alpha App",
            "lead_thread_id": "harness:custom-lead-9",
            "lead_alpha_handle": "customlead",
            "active_run_ids": [],
            "role": "alpha",
        }]
        rec = _restart_drain.save_pending_restart_resume(
            _server,
            active_run_ids=[],
            reason="",
            force=False,
            extra_fields={"source": "pulse", "auto_resume_threads": custom, "auto_resume_consumed": False},
        )
        self.assertIsNotNone(rec)

        disk = self._read_manifest()
        # The caller-provided list survives verbatim; auto-collection never clobbers it.
        self.assertEqual(disk["auto_resume_threads"], custom)
        self.assertNotIn(ALPHA_TID, {t["lead_thread_id"] for t in disk["auto_resume_threads"]})
        self.assertIs(disk["auto_resume_consumed"], False)
        self.assertEqual(disk["source"], "pulse")
        self.assertEqual(disk["mode"], "graceful")

    def test_explicit_empty_auto_resume_threads_defaults_consumed_false(self):
        self._seed_projects_state(
            [
                self._proj(
                    "proj-alpha", "alpha-app", "Alpha App",
                    lead_thread_id=ALPHA_TID, lead_alpha_handle="torin", root_cwd=self.repo_a,
                ),
            ],
            {ALPHA_TID: "proj-alpha"},
        )
        self.fake_sessions = []
        drain = _restart_drain.enter_graceful_drain(_server, reason="Empty threads check")
        self.assertTrue(drain["draining"])

        rec = _restart_drain.save_pending_restart_resume(
            _server,
            extra_fields={"auto_resume_threads": []},
        )
        self.assertIsNotNone(rec)

        disk = self._read_manifest()
        self.assertEqual(disk["auto_resume_threads"], [])
        self.assertIs(disk["auto_resume_consumed"], False)
        self.assertNotIn("source", disk)  # only the keys the caller provided


# =============================================================================
# 5. run_boot_auto_resume safety: duplicates, busy skip, rollback & retries
# =============================================================================


class TestBootAutoResumeSafety(_AutoResumeServerMixin, unittest.TestCase):
    def test_duplicate_thread_ids_woken_once_and_second_call_is_idempotent(self):
        a_entry = self._thread_entry(ALPHA_TID)
        b_entry = self._thread_entry(BETA_TID, pid="proj-beta", handle="bren", role="beta")
        self._write_manifest([a_entry, dict(a_entry), b_entry])

        wake = _WakeRecorder()
        res = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake)
        self.assertTrue(res["ran"])
        self.assertEqual(res["woken"], [ALPHA_TID, BETA_TID])
        # The duplicate appears in skipped and is woken exactly once.
        self.assertIn(ALPHA_TID, res["skipped"])
        self.assertEqual(wake.calls, [ALPHA_TID, BETA_TID])
        self.assertEqual(res["errors"], [])

        rec = self._read_manifest()
        self.assertIs(rec["auto_resume_consumed"], True)
        self.assertEqual(rec["auto_resume_woken_ids"], [ALPHA_TID, BETA_TID])

        # Second call after clean consumption: zero additional wakes.
        wake2 = _WakeRecorder()
        res2 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake2)
        self.assertFalse(res2["ran"])
        self.assertTrue(res2["already_consumed"])
        self.assertEqual(wake2.calls, [])

    def test_busy_lead_is_skipped_and_idle_lead_woken(self):
        a_entry = self._thread_entry(ALPHA_TID)
        b_entry = self._thread_entry(BETA_TID, pid="proj-beta", handle="bren", role="beta")
        self._write_manifest([a_entry, b_entry])

        def busy_side(tid, *args, **kwargs):
            return str(tid) == ALPHA_TID

        wake = _WakeRecorder()
        with mock.patch.object(_server, "_is_session_busy", side_effect=busy_side):
            res = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake)

        # The already-active Lead is skipped (not woken, not an error); the idle one wakes.
        self.assertEqual(res["skipped"], [ALPHA_TID])
        self.assertEqual(res["woken"], [BETA_TID])
        self.assertEqual(res["errors"], [])
        self.assertEqual(wake.calls, [BETA_TID])

        rec = self._read_manifest()
        self.assertIs(rec["auto_resume_consumed"], True)
        self.assertEqual(rec["auto_resume_woken_ids"], [BETA_TID])

    def test_partial_wake_failure_rolls_back_then_retries_without_double_wake(self):
        a_entry = self._thread_entry(ALPHA_TID)
        b_entry = self._thread_entry(BETA_TID, pid="proj-beta", handle="bren", role="beta")
        self._write_manifest([a_entry, b_entry])

        # Attempt 1: Lead A wakes, Lead B's spawn raises.
        wake1 = _WakeRecorder(results={BETA_TID: RuntimeError("spawn failed")})
        res1 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake1)
        self.assertTrue(res1["ran"])
        self.assertTrue(res1["rolled_back"])
        self.assertEqual(res1["retry_count"], 1)
        self.assertEqual(res1["woken"], [ALPHA_TID])
        self.assertEqual(res1["errors"], [{"thread_id": BETA_TID, "error": "spawn failed"}])

        rec1 = self._read_manifest()
        self.assertIs(rec1["auto_resume_consumed"], False)
        self.assertEqual(rec1["auto_resume_woken_ids"], [ALPHA_TID])
        self.assertEqual(rec1["auto_resume_retry_count"], 1)
        self.assertEqual(rec1["auto_resume_errors"], [{"thread_id": BETA_TID, "error": "spawn failed"}])

        # Attempt 2: Lead A must NOT be woken again; Lead B now succeeds.
        wake2 = _WakeRecorder()
        res2 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake2)
        self.assertTrue(res2["ran"])
        self.assertFalse(res2["rolled_back"])
        self.assertEqual(res2["errors"], [])
        self.assertEqual(wake2.calls, [BETA_TID], "retry must wake ONLY the failed Lead (zero double-wake)")
        self.assertIn(ALPHA_TID, res2["skipped"])
        self.assertEqual(res2["woken"], [BETA_TID])

        rec2 = self._read_manifest()
        self.assertIs(rec2["auto_resume_consumed"], True)
        self.assertEqual(rec2["auto_resume_woken_ids"], [ALPHA_TID, BETA_TID])
        self.assertNotIn("auto_resume_errors", rec2)

        # Attempt 3: fully consumed, nothing runs.
        wake3 = _WakeRecorder()
        res3 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake3)
        self.assertFalse(res3["ran"])
        self.assertTrue(res3["already_consumed"])
        self.assertEqual(wake3.calls, [])

    def test_wake_false_exhausts_max_retries_and_stops_rolling_back(self):
        b_entry = self._thread_entry(BETA_TID, pid="proj-beta", handle="bren", role="beta")
        self._write_manifest([b_entry])
        wake = _WakeRecorder(results={BETA_TID: False})

        # Failure #1 (cap=2): rolls back so the next boot can retry.
        res1 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake, max_retries=2)
        self.assertTrue(res1["ran"])
        self.assertTrue(res1["rolled_back"])
        self.assertEqual(res1["retry_count"], 1)
        self.assertEqual(res1["errors"], [{"thread_id": BETA_TID, "error": "wake returned False"}])
        rec1 = self._read_manifest()
        self.assertIs(rec1["auto_resume_consumed"], False)
        self.assertEqual(rec1["auto_resume_retry_count"], 1)
        self.assertIs(rec1["auto_resume_exhausted"], False)

        # Failure #2 hits the cap: consumed stays True, marked exhausted, no rollback.
        res2 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake, max_retries=2)
        self.assertTrue(res2["ran"])
        self.assertFalse(res2["rolled_back"])
        self.assertEqual(res2["retry_count"], 2)
        rec2 = self._read_manifest()
        self.assertIs(rec2["auto_resume_consumed"], True)
        self.assertIs(rec2["auto_resume_exhausted"], True)
        self.assertEqual(rec2["auto_resume_retry_count"], 2)
        self.assertEqual(wake.calls, [BETA_TID, BETA_TID])  # exactly one wake attempt per boot

    def test_dismissed_manifest_mid_wake_is_never_resurrected(self):
        a_entry = self._thread_entry(ALPHA_TID)
        self._write_manifest([a_entry])

        def dismiss_then_raise(entry, manifest):
            # Simulate the operator dismissing the resume banner mid-wake.
            self.resume_path.unlink()
            raise RuntimeError("dismissed mid-wake")

        res = _pulse.run_boot_auto_resume(_server, wake_lead_fn=dismiss_then_raise)
        self.assertTrue(res["ran"])
        self.assertEqual(res["errors"], [{"thread_id": ALPHA_TID, "error": "dismissed mid-wake"}])
        self.assertFalse(res["rolled_back"])
        self.assertFalse(self.resume_path.exists(), "rollback must NOT recreate a dismissed manifest")

        # Direct rollback against a dismissed file returns None without recreating it.
        rb = _restart_drain.rollback_pending_restart_resume_consumed(_server)
        self.assertIsNone(rb)
        self.assertFalse(self.resume_path.exists())


# =============================================================================
# 6. _wake_pulse_auto_resume_thread delivery-status handling
# =============================================================================


class TestWakeDeliveryStatus(_AutoResumeServerMixin, unittest.TestCase):
    def test_wake_maps_callback_delivery_status_to_bool(self):
        entry = {"lead_thread_id": ALPHA_TID, "project_name": "Alpha App"}
        manifest = {"pulse_window": "2026-12-21T09:00:00Z", "drift_commits": 2}
        cases = [
            ({"drained": 1, "queued": 0}, True),
            ({"drained": 0, "queued": 1, "reason": "parent_busy"}, True),
            ({"drained": 0, "queued": 0}, False),
        ]
        for result, expected in cases:
            with mock.patch.object(_server, "_enqueue_parent_callback", return_value=result):
                got = _server._wake_pulse_auto_resume_thread(entry, manifest)
            self.assertIs(got, expected, "callback result %r must map to %r" % (result, expected))

    def test_wake_false_via_default_fn_triggers_rollback(self):
        a_entry = self._thread_entry(ALPHA_TID)
        self._write_manifest([a_entry])

        with mock.patch.object(
            _server, "_enqueue_parent_callback", return_value={"drained": 0, "queued": 0}
        ):
            res = _pulse.run_boot_auto_resume(_server)  # default wake_lead_fn

        self.assertTrue(res["ran"])
        self.assertTrue(res["rolled_back"])
        self.assertEqual(res["errors"], [{"thread_id": ALPHA_TID, "error": "wake returned False"}])
        rec = self._read_manifest()
        self.assertIs(rec["auto_resume_consumed"], False)
        self.assertEqual(rec["auto_resume_retry_count"], 1)

    def test_den_lead_source_message_keeps_prefix_and_reflects_reason(self):
        entry = {"lead_thread_id": DEN_TID, "project_name": "Den Lead", "role": "den_lead"}
        manifest = {
            "source": "den_lead",
            "reason": "Apply wp-4y0.12 rollout",
            "saved_at": "2026-12-21T09:30:00Z",
            "pulse_window": "2026-12-21T09:00:00Z",
        }
        with mock.patch.object(_server, "_enqueue_parent_callback") as enq:
            enq.return_value = {"drained": 1, "queued": 0}
            got = _server._wake_pulse_auto_resume_thread(entry, manifest)
        self.assertTrue(got)
        self.assertEqual(enq.call_args[0][0], DEN_TID)
        self.assertTrue(enq.call_args.kwargs.get("attempt_drain"))
        item = enq.call_args[0][1]
        self.assertEqual(item["parent_id"], DEN_TID)
        self.assertEqual(item["sender"], "pulse_resume")
        msg = item["message"]
        self.assertTrue(msg.startswith("[Pulse Auto-Resume"), msg)
        self.assertIn("source: den_lead", msg)
        self.assertIn("saved_at: 2026-12-21T09:00:00Z", msg)
        self.assertEqual(msg.splitlines()[1], "WolfeDen completed a server restart (Apply wp-4y0.12 rollout) and is back online.")
        self.assertNotIn("latest HEAD", msg)

        # A Pulse-source manifest keeps the classic window/drift header.
        pulse_manifest = {
            "source": "pulse",
            "pulse_window": "2026-12-21T08:00:00Z",
            "drift_commits": 3,
        }
        with mock.patch.object(_server, "_enqueue_parent_callback") as enq2:
            enq2.return_value = {"drained": 1, "queued": 0}
            _server._wake_pulse_auto_resume_thread(
                {"lead_thread_id": ALPHA_TID, "project_name": "Alpha App"}, pulse_manifest
            )
        msg2 = enq2.call_args[0][1]["message"]
        self.assertTrue(msg2.startswith("[Pulse Auto-Resume"), msg2)
        self.assertIn("window: 2026-12-21T08:00:00Z", msg2)
        self.assertIn("drift: 3", msg2)
        self.assertIn("Pulse checkpoint restart", msg2)


# =============================================================================
# 7. v3 multi-pack collect_auto_resume_threads
# =============================================================================


class TestMultiPackAutoResumeCollect(_AutoResumeServerMixin, unittest.TestCase):
    def test_multi_pack_collect_targets_active_pack_lead_only(self):
        packs = [
            {
                "id": "pack-claude", "slug": "claude", "name": "Claude Pack",
                "model_stack_id": "claude", "lead_alpha_handle": "claudlead",
                "lead_thread_id": "harness:claude-lead-1", "state": "active", "priority": 1,
            },
            {
                "id": "pack-neon", "slug": "neon", "name": "Neon Pack",
                "model_stack_id": "neon", "lead_alpha_handle": "neonlead",
                "lead_thread_id": "harness:neon-lead-1", "state": "active", "priority": 2,
            },
        ]
        self._seed_projects_state(
            [
                self._proj(
                    "proj-multi", "multi-pack", "Multi Pack", root_cwd=self.repo_a,
                    packs=packs, thread_packs={"harness:neon-run-9": "pack-neon"},
                ),
            ],
            {
                "harness:claude-lead-1": "proj-multi",
                "harness:neon-lead-1": "proj-multi",
                "harness:neon-run-9": "proj-multi",
            },
        )

        # Only pack-neon's thread was active; pack-claude's Lead is idle.
        affected = [{
            "id": "proj-multi",
            "slug": "multi-pack",
            "name": "Multi Pack",
            "active_run_ids": ["harness:neon-run-9"],
        }]
        out = _pulse.collect_auto_resume_threads(_server, affected)

        self.assertEqual(len(out), 1)
        entry = out[0]
        self.assertEqual(entry["project_id"], "proj-multi")
        self.assertEqual(entry["lead_thread_id"], "harness:neon-lead-1")
        self.assertEqual(entry["lead_alpha_handle"], "neonlead")
        self.assertEqual(entry["active_run_ids"], ["harness:neon-run-9"])
        self.assertEqual(entry["role"], "alpha")
        # The idle pack's Lead must not be woken on boot.
        self.assertNotIn("harness:claude-lead-1", [e["lead_thread_id"] for e in out])

    def test_multi_pack_mixed_mapped_and_unmapped_runs_includes_primary_lead(self):
        packs = [
            {
                "id": "pack-claude", "slug": "claude", "name": "Claude Pack",
                "model_stack_id": "claude", "lead_alpha_handle": "claudlead",
                "lead_thread_id": "harness:claude-lead-1", "state": "active", "priority": 1,
            },
            {
                "id": "pack-neon", "slug": "neon", "name": "Neon Pack",
                "model_stack_id": "neon", "lead_alpha_handle": "neonlead",
                "lead_thread_id": "harness:neon-lead-1", "state": "active", "priority": 2,
            },
            {
                "id": "pack-codex", "slug": "codex", "name": "Codex Pack",
                "model_stack_id": "codex", "lead_alpha_handle": "codexlead",
                "lead_thread_id": "harness:codex-lead-1", "state": "active", "priority": 3,
            },
        ]
        self._seed_projects_state(
            [
                self._proj(
                    "proj-multi", "multi-pack", "Multi Pack",
                    lead_thread_id="harness:claude-lead-1", lead_alpha_handle="claudlead",
                    root_cwd=self.repo_a,
                    packs=packs, thread_packs={"harness:neon-run-9": "pack-neon"},
                ),
            ],
            {
                "harness:claude-lead-1": "proj-multi",
                "harness:neon-lead-1": "proj-multi",
                "harness:codex-lead-1": "proj-multi",
                "harness:neon-run-9": "proj-multi",
                "harness:unmapped-run-7": "proj-multi",
            },
        )

        affected = [{
            "id": "proj-multi",
            "slug": "multi-pack",
            "name": "Multi Pack",
            "active_run_ids": ["harness:neon-run-9", "harness:unmapped-run-7"],
        }]
        out = _pulse.collect_auto_resume_threads(_server, affected)
        tids = [e["lead_thread_id"] for e in out]
        self.assertEqual(tids, ["harness:neon-lead-1", "harness:claude-lead-1"])
        self.assertNotIn("harness:codex-lead-1", tids)

    def test_den_lead_immediate_restart_excludes_own_running_thread_from_affected_projects(self):
        self._seed_den_lead(thread_id=DEN_TID, alpha_handle="wolfe")
        self._seed_projects_state(
            [
                self._proj(
                    "proj-idle", "idle-app", "Idle App",
                    lead_thread_id=IDLE_TID, lead_alpha_handle="idlelead", root_cwd=self.repo_b,
                ),
            ],
            {DEN_TID: "proj-idle", IDLE_TID: "proj-idle"},
        )
        self.fake_sessions = [
            {"id": DEN_TID, "status": "running", "role": "den_lead", "cwd": str(self.repo_b)},
            {"id": IDLE_TID, "status": "idle", "role": "alpha", "cwd": str(self.repo_b)},
        ]

        st, body, _ = self._req(
            "POST",
            "/api/server/restart",
            {"force": False, "reason": "Den Lead quick restart"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 202, body)
        rec = self._read_manifest()
        self.assertIsNotNone(rec)
        self.assertEqual(rec["source"], "den_lead")
        self.assertEqual(rec["affected_project_ids"], [])
        self.assertNotIn("auto_resume_threads", rec)

    def test_missing_wake_fn_rolls_back_and_reports_ran_false(self):
        self._write_manifest([self._thread_entry(ALPHA_TID)])
        with mock.patch.object(_server, "_wake_pulse_auto_resume_thread", None):
            res = _pulse.run_boot_auto_resume(_server)
        self.assertFalse(res["ran"])
        self.assertTrue(res["rolled_back"])
        self.assertEqual(res["retry_count"], 1)
        self.assertEqual(res["errors"], [{"thread_id": "", "error": "wake_lead_fn unavailable"}])
        rec = self._read_manifest()
        self.assertIs(rec["auto_resume_consumed"], False)
        self.assertEqual(rec["auto_resume_retry_count"], 1)

    def test_concurrent_boot_auto_resume_calls_wake_each_lead_once(self):
        self._write_manifest([
            self._thread_entry(ALPHA_TID),
            self._thread_entry(BETA_TID, pid="proj-beta", handle="bren", role="beta"),
        ])
        barrier = threading.Barrier(2)
        wake = _WakeRecorder()
        results: list[dict] = []
        results_lock = threading.Lock()

        def _worker():
            barrier.wait(timeout=5)
            r = _pulse.run_boot_auto_resume(_server, wake_lead_fn=wake)
            with results_lock:
                results.append(r)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(len(results), 2)
        ran_flags = sorted(bool(r["ran"]) for r in results)
        consumed_flags = sorted(bool(r["already_consumed"]) for r in results)
        self.assertEqual(ran_flags, [False, True])
        self.assertEqual(consumed_flags, [False, True])
        self.assertEqual(wake.calls, [ALPHA_TID, BETA_TID])


if __name__ == "__main__":
    unittest.main(verbosity=2)
