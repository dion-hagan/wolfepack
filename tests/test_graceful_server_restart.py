"""Hermetic tests for Den-Lead-Orchestrated Graceful Server Restart (wp-17n).

Covers:
1. ``server_restart_mode`` ('ask' | 'graceful' | 'immediate') GET/PATCH validation.
2. Graceful drain mode (``POST /api/server/restart/graceful``), ``503 server_draining``
   blocking new Pup/run launches and cron ticks while leaving wrap-up routes open
   (``/api/server/restart*``, ``/api/projects/*/bridge/*``), Den Lead ``#den`` handoff
   (live seat + offline boot) and automatic passive-drain fallback, plus cancel-drain
   and SSE ``server_draining`` broadcasts.
3. Den Lead thread self-exclusion from the ``409`` active-run check in
   ``POST /api/server/restart`` (while preserving non-Den-Lead active run blocks).
4. ``pending-restart-resume.json`` atomic persistence, boot ``GET /api/server/restart/resume``,
   ``POST /api/server/restart/resume/dismiss``, and ``tests/_isolation.py`` sandboxing.
5. UI DOM/CSS/JS invariants (dark + light parity, ``Intl.DateTimeFormat`` local TZ,
   UTF-8/LF/no-BOM, ``node --check``) and live Playwright Chromium interaction test.

Safety rails:
- NEVER runs a real process restart inside the test process (``_schedule_server_restart``
  and ``_execute_server_restart`` are patched to in-memory recorders).
- NEVER reads or mutates live ``~/.claude`` or ``~/.wolfepack`` state.
"""
from __future__ import annotations

import datetime
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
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
    SANDBOXED_ATTRS,
    install_test_sandbox,
    is_under_live_home_state,
    reset_server_caches,
)

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

INDEX_HTML = WOLFEDEN_DIR / "index.html"


def _function_body(js: str, name: str):
    m = re.search(r"function\s+%s\s*\(" % re.escape(name), js)
    if not m:
        return None
    start = js.find("{", m.end())
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(js)):
        ch = js[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return js[start:i + 1]
    return None


class _GracefulRestartServerMixin:
    """Isolated per-test temp dir + hermetic WolfeDen HTTP server."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp17n-graceful-restart-")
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

        self.restart_schedule_calls = []
        self.restart_execute_calls = []
        self.bridge_deliveries = []
        self.den_boot_calls = []
        self.fake_sessions = []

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

        # Issue test runtime tokens for Den Lead, Project Alpha, and Pup callers.
        self.tok_den = _server._issue_thread_token(
            "harness:den-lead-1", tier="den_lead", project_id="", alpha_handle="coordinator"
        )
        self.tok_alpha = _server._issue_thread_token(
            "harness:alpha-1", tier="alpha", project_id="proj-alpha", alpha_handle="leadalpha"
        )
        self.tok_pup = _server._issue_thread_token(
            "harness:pup-1", tier="pup", project_id="proj-alpha"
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
        reset_server_caches()
        self._tmp.cleanup()

    def _auth(self, token: str) -> dict:
        return {"Authorization": "Bearer " + token}

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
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

    def _seed_projects(self):
        st = {
            "version": 3,
            "projects": [
                {
                    "id": "proj-alpha",
                    "slug": "alpha-app",
                    "name": "Alpha App",
                    "root_cwd": str(self.repo_a),
                    "status": "active",
                    "color": "#e89c52",
                },
                {
                    "id": "proj-beta",
                    "slug": "beta-service",
                    "name": "Beta Service",
                    "root_cwd": str(self.repo_b),
                    "status": "active",
                    "color": "#4ab680",
                },
            ],
            "thread_projects": {
                "harness:alpha-1": "proj-alpha",
                "harness:beta-1": "proj-beta",
            },
        }
        self.projects_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")

    def _seed_den_lead(self, *, thread_id="harness:den-lead-1", alpha_handle="coordinator"):
        self.alphas_path.write_text(
            json.dumps({
                "alphas": [
                    {
                        "handle": alpha_handle,
                        "name": "Coordinator",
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
                "updated_at": "2026-12-20T12:00:00Z",
            }, indent=2) + "\n",
            encoding="utf-8",
        )


# =============================================================================
# 1. Config setting: server_restart_mode
# =============================================================================


class TestServerRestartModeConfig(_GracefulRestartServerMixin, unittest.TestCase):
    def test_default_is_ask_and_patch_validates(self):
        st, cfg, _ = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertEqual(cfg.get("server_restart_mode"), "ask")

        for mode in ("graceful", "immediate", "ask"):
            st, updated, _ = self._req("PATCH", "/api/config", {"server_restart_mode": mode})
            self.assertEqual(st, 200, updated)
            self.assertEqual(updated.get("server_restart_mode"), mode)
            st2, status_body, _ = self._req("GET", "/api/server/restart/status")
            self.assertEqual(st2, 200)
            self.assertEqual(status_body.get("server_restart_mode"), mode)

        # Case-insensitive string trimmed cleanly.
        st, updated, _ = self._req("PATCH", "/api/config", {"server_restart_mode": "  Graceful  "})
        self.assertEqual(st, 200)
        self.assertEqual(updated.get("server_restart_mode"), "graceful")

    def test_invalid_server_restart_mode_rejected(self):
        for bad in ("fast", "", 42, True, ["graceful"], {"mode": "ask"}):
            st, body, _ = self._req("PATCH", "/api/config", {"server_restart_mode": bad})
            self.assertEqual(st, 400, (bad, body))
            self.assertIn("server_restart_mode", body.get("error", ""))

    def test_corrupt_stored_mode_coerces_to_ask(self):
        self.cfg_path.write_text(json.dumps({"server_restart_mode": "invalid-legacy"}), encoding="utf-8")
        st, cfg, _ = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertEqual(cfg.get("server_restart_mode"), "ask")


# =============================================================================
# 2. Drain mode, 503 server_draining gate, Den Lead handoff & passive fallback
# =============================================================================


class TestGracefulDrainAndHandoff(_GracefulRestartServerMixin, unittest.TestCase):
    def test_auth_and_demo_mode_guards(self):
        for path in (
            "/api/server/restart/graceful",
            "/api/server/restart/cancel-drain",
            "/api/server/restart/resume/dismiss",
        ):
            st, body, _ = self._req("POST", path, {}, headers=self._auth(self.tok_alpha))
            self.assertEqual(st, 403, (path, body))
            self.assertEqual(body.get("code"), "restart_forbidden")

            st, body, _ = self._req("POST", path, {}, headers=self._auth(self.tok_pup))
            self.assertEqual(st, 403, (path, body))
            self.assertEqual(body.get("code"), "restart_forbidden")

            with mock.patch.object(_server, "DEMO_MODE", True):
                st, body, _ = self._req("POST", path, {})
                self.assertEqual(st, 403, (path, body))
                self.assertEqual(body.get("code"), "demo_mode")

        # Read-only status & resume endpoints stay 200 even in DEMO_MODE.
        with mock.patch.object(_server, "DEMO_MODE", True):
            st1, b1, _ = self._req("GET", "/api/server/restart/status")
            self.assertEqual(st1, 200)
            self.assertFalse(b1.get("draining"))
            st2, b2, _ = self._req("GET", "/api/server/restart/resume")
            self.assertEqual(st2, 200)
            self.assertFalse(b2.get("pending"))

    def test_den_lead_handoff_live_seat_and_sse_broadcast(self):
        self._seed_projects()
        self._seed_den_lead(thread_id="harness:den-lead-1")
        self.fake_sessions = [
            {
                "id": "harness:den-lead-1",
                "status": "idle",
                "role": "den_lead",
                "display_title": "Coordinator · Den Lead",
                "cwd": str(self.tmp),
            },
            {
                "id": "harness:alpha-1",
                "status": "running",
                "role": "alpha",
                "display_title": "Alpha App Lead",
                "cwd": str(self.repo_a),
            },
            {
                "id": "harness:beta-1",
                "status": "running",
                "role": "beta",
                "display_title": "Beta Worker",
                "cwd": str(self.repo_b),
            },
        ]

        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            st, body, _ = self._req(
                "POST", "/api/server/restart/graceful", {"reason": "Apply v1.3 update"}
            )
        self.assertEqual(st, 202, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["draining"])
        self.assertEqual(body["mode"], "den_lead")
        self.assertTrue(body["handoff_dispatched"])
        self.assertTrue(str(body.get("started_at") or "").endswith("Z"))
        self.assertEqual(body["active_count"], 2)
        self.assertEqual(set(body["affected_project_ids"]), {"proj-alpha", "proj-beta"})
        self.assertTrue(str(body.get("bridge_id") or "").startswith("brg_"))

        # SSE server_draining event published with expected schema.
        pub.assert_called_once()
        evt_name, evt_data = pub.call_args[0]
        self.assertEqual(evt_name, "server_draining")
        self.assertTrue(evt_data["draining"])
        self.assertEqual(evt_data["mode"], "den_lead")
        self.assertEqual(evt_data["active_count"], 2)
        self.assertTrue(evt_data["started_at"].endswith("Z"))
        self.assertEqual(set(evt_data["affected_project_ids"]), {"proj-alpha", "proj-beta"})

        # #den bridge dispatch delivered to live Den Lead seat listing active runs & projects.
        self.assertEqual(len(self.bridge_deliveries), 1)
        delivery = self.bridge_deliveries[0]
        self.assertEqual(delivery["thread_id"], "harness:den-lead-1")
        self.assertIn("harness:alpha-1", delivery["envelope"])
        self.assertIn("harness:beta-1", delivery["envelope"])
        self.assertIn("Alpha App", delivery["envelope"])
        self.assertIn("Beta Service", delivery["envelope"])
        self.assertIn("/api/server/restart", delivery["envelope"])

    def test_den_lead_handoff_boots_offline_seat_despite_drain(self):
        self._seed_projects()
        self._seed_den_lead(thread_id=None)
        self.fake_sessions = [
            {
                "id": "harness:alpha-1",
                "status": "running",
                "role": "alpha",
                "cwd": str(self.repo_a),
            }
        ]
        st, body, _ = self._req("POST", "/api/server/restart/graceful", {})
        self.assertEqual(st, 202, body)
        self.assertTrue(body["draining"])
        self.assertEqual(body["mode"], "den_lead")
        self.assertTrue(body["handoff_dispatched"])
        self.assertEqual(len(self.den_boot_calls), 1)
        self.assertIn("harness:alpha-1", self.den_boot_calls[0]["prompt_text"])

    def test_passive_fallback_when_no_den_lead_configured(self):
        self._seed_projects()
        self.fake_sessions = [
            {
                "id": "harness:alpha-1",
                "status": "running",
                "role": "alpha",
                "cwd": str(self.repo_a),
            }
        ]
        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            st, body, _ = self._req("POST", "/api/server/restart/graceful")
        self.assertEqual(st, 202, body)
        self.assertTrue(body["draining"])
        self.assertEqual(body["mode"], "passive")
        self.assertFalse(body["handoff_dispatched"])
        self.assertEqual(body["active_count"], 1)
        self.assertEqual(body["affected_project_ids"], ["proj-alpha"])
        self.assertEqual(self.bridge_deliveries, [])
        self.assertEqual(self.den_boot_calls, [])
        pub.assert_called_once()
        self.assertEqual(pub.call_args[0][0], "server_draining")
        self.assertEqual(pub.call_args[0][1]["mode"], "passive")

    def test_drain_blocks_spawns_and_cron_with_503_and_cancel_restores(self):
        self._seed_projects()
        # Create an enabled cron schedule that matches every minute.
        sched_obj = _server._get_cron_scheduler().create_schedule({
            "name": "Every minute test watcher",
            "cron": "* * * * *",
            "action_type": "command",
            "action_cmd": "echo hi",
            "trigger_on": "always",
            "cwd": str(self.repo_a),
        })
        sched_id = sched_obj["id"]

        # Enter graceful drain.
        st, body, _ = self._req("POST", "/api/server/restart/graceful", {"reason": "Drain gate test"})
        self.assertEqual(st, 202, body)
        self.assertTrue(_restart_drain.is_draining())

        # 1) New Pup/run launch blocked with 503 server_draining (Human and Alpha).
        for hdrs in ({}, self._auth(self.tok_alpha)):
            st_l, body_l, _ = self._req(
                "POST",
                "/api/runs/launch",
                {
                    "model": "deepseek",
                    "cwd": str(self.repo_a),
                    "permission_mode": "acceptEdits",
                    "label": "Blocked pup",
                    "prompt": "Should be blocked while draining",
                },
                headers=hdrs,
            )
            self.assertEqual(st_l, 503, body_l)
            self.assertFalse(body_l.get("ok"))
            self.assertEqual(body_l.get("error"), "server_draining")
            self.assertEqual(body_l.get("code"), "server_draining")
            self.assertTrue(body_l.get("draining"))

        # 2) Manual cron trigger blocked with 503 server_draining.
        st_c, body_c, _ = self._req("POST", f"/api/schedules/{sched_id}/run", {})
        self.assertEqual(st_c, 503, body_c)
        self.assertFalse(body_c.get("ok"))
        self.assertEqual(body_c.get("error"), "server_draining")

        # 3) Automatic CronScheduler.tick() skips cleanly while draining.
        fired = _server._get_cron_scheduler().tick(
            now=datetime.datetime(2026, 12, 20, 14, 30, 0),
            async_dispatch=False,
        )
        self.assertEqual(fired, [])

        # 4) Direct scheduled action & janitor hooks also return server_draining.
        act_res = _server._run_scheduled_action({"action_type": "run_pup", "prompt": "hi"}, "")
        self.assertFalse(act_res["ok"])
        self.assertEqual(act_res["error"], "server_draining")
        jan_res = _server._run_scheduled_janitor({"id": "builtin-janitor"})
        self.assertFalse(jan_res["ok"])
        self.assertEqual(jan_res["error"], "server_draining")

        # 5) Wrap-up routes remain OPEN: bridge inbox + restart status.
        st_s, body_s, _ = self._req("GET", "/api/server/restart/status")
        self.assertEqual(st_s, 200)
        self.assertTrue(body_s["draining"])

        st_b, body_b, _ = self._req(
            "POST",
            "/api/projects/alpha-app/bridge/inbox",
            {"subject": "Wrap up WIP", "body": "Please commit before restart."},
        )
        self.assertEqual(st_b, 201, body_b)
        self.assertTrue(body_b.get("ok"))

        # 6) Cancel drain clears gate and broadcasts SSE server_draining (draining=False).
        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish") as pub:
            st_x, body_x, _ = self._req("POST", "/api/server/restart/cancel-drain", {})
        self.assertEqual(st_x, 200, body_x)
        self.assertTrue(body_x["ok"])
        self.assertFalse(body_x["draining"])
        self.assertTrue(body_x["was_draining"])
        self.assertFalse(_restart_drain.is_draining())
        pub.assert_called_once()
        self.assertEqual(pub.call_args[0][0], "server_draining")
        self.assertFalse(pub.call_args[0][1]["draining"])

        # After cancel-drain, /api/runs/launch passes the drain gate (hits 400 validation, not 503).
        st_after, body_after, _ = self._req("POST", "/api/runs/launch", {"model": "invalid-model"})
        self.assertEqual(st_after, 400, body_after)

    def test_project_seat_launch_blocked_with_503_while_draining(self):
        self._seed_projects()
        st, body, _ = self._req("POST", "/api/server/restart/graceful", {})
        self.assertEqual(st, 202, body)
        st_seat, body_seat, _ = self._req(
            "POST", "/api/projects/proj-alpha/seat/launch", {"lead_alpha_handle": "leadalpha"}
        )
        self.assertEqual(st_seat, 503, body_seat)
        self.assertFalse(body_seat.get("ok"))
        self.assertEqual(body_seat.get("error"), "server_draining")
        self.assertEqual(body_seat.get("code"), "server_draining")

    def test_bg_task_project_id_captured_in_drain_status(self):
        self._seed_projects()
        log_dir = self.tmp / "task-logs"
        log_dir.mkdir(exist_ok=True)
        old_log_dir = os.environ.get("WOLFEPACK_TASKS_LOG_DIR")
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(log_dir)
        _server._BG_TASKS = None
        try:
            st_t, body_t, _ = self._req(
                "POST",
                "/api/tasks/start",
                {
                    "command": [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
                    "cwd": str(self.repo_a),
                    "project_id": "proj-alpha",
                    "kind": "oneshot",
                    "label": "Alpha long task",
                    "timeout_s": 60,
                },
            )
            self.assertEqual(st_t, 202, body_t)
            tid = body_t["task"]["id"]

            st_g, body_g, _ = self._req("POST", "/api/server/restart/graceful", {"reason": "BG task test"})
            self.assertEqual(st_g, 202, body_g)
            self.assertEqual(body_g["active_count"], 1)
            self.assertEqual(body_g["affected_project_ids"], ["proj-alpha"])
            self.assertEqual(body_g["affected_projects"][0]["name"], "Alpha App")
            self.assertIn(tid, body_g["affected_projects"][0]["active_run_ids"])
            bg_entries = [r for r in body_g["active_runs"] if r["id"] == tid]
            self.assertEqual(len(bg_entries), 1)
            self.assertEqual(bg_entries[0]["project_id"], "proj-alpha")
            self.assertEqual(bg_entries[0]["title"], "Alpha long task")
        finally:
            if _server._BG_TASKS is not None:
                try:
                    _server._BG_TASKS.shutdown_all(include_daemons=True)
                except Exception:
                    pass
                _server._BG_TASKS = None
            if old_log_dir is None:
                os.environ.pop("WOLFEPACK_TASKS_LOG_DIR", None)
            else:
                os.environ["WOLFEPACK_TASKS_LOG_DIR"] = old_log_dir


# =============================================================================
# 3. Den Lead self-exclusion from 409 active-run guard
# =============================================================================


class TestDenLeadSelfExclusionFrom409(_GracefulRestartServerMixin, unittest.TestCase):
    def test_den_lead_own_running_thread_never_self_blocks_restart(self):
        self._seed_den_lead(thread_id="harness:den-lead-1")
        self.fake_sessions = [
            {
                "id": "harness:den-lead-1",
                "status": "running",
                "role": "den_lead",
                "cwd": str(self.tmp),
            }
        ]
        # Human with force=False STILL gets 409 because Den Lead is running.
        st_h, body_h, _ = self._req("POST", "/api/server/restart", {"force": False})
        self.assertEqual(st_h, 409, body_h)
        self.assertEqual(body_h.get("code"), "active_runs_in_progress")
        self.assertEqual(body_h.get("active_run_ids"), ["harness:den-lead-1"])
        self.assertEqual(self.restart_schedule_calls, [])

        # Authenticated Den Lead with force=False excludes its own thread -> 202!
        st_d, body_d, _ = self._req(
            "POST",
            "/api/server/restart",
            {"force": False},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st_d, 202, body_d)
        self.assertTrue(body_d["ok"])
        self.assertTrue(body_d["restarting"])
        self.assertEqual(body_d["active_runs_at_restart"], [])
        self.assertEqual(len(self.restart_schedule_calls), 1)

    def test_den_lead_still_blocked_by_other_active_runs_excluding_itself(self):
        self._seed_den_lead(thread_id="harness:den-lead-1")
        self.fake_sessions = [
            {
                "id": "harness:den-lead-1",
                "alias_ids": ["claude:den-alias-1"],
                "status": "running",
                "role": "den_lead",
                "cwd": str(self.tmp),
            },
            {
                "id": "harness:alpha-1",
                "status": "running",
                "role": "alpha",
                "cwd": str(self.repo_a),
            },
        ]
        st, body, _ = self._req(
            "POST",
            "/api/server/restart",
            {"force": False},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 409, body)
        self.assertEqual(body.get("code"), "active_runs_in_progress")
        # Den Lead's own thread is excluded; only the other active run remains.
        self.assertEqual(body.get("active_run_ids"), ["harness:alpha-1"])
        self.assertEqual(self.restart_schedule_calls, [])


# =============================================================================
# 4. Post-restart resume persistence (pending-restart-resume.json)
# =============================================================================


class TestPendingRestartResumeRoundTrip(_GracefulRestartServerMixin, unittest.TestCase):
    def test_resume_file_saved_on_graceful_restart_read_and_dismissed(self):
        self._seed_projects()
        self._seed_den_lead(thread_id="harness:den-lead-1")

        # Initially nothing pending.
        st0, b0, _ = self._req("GET", "/api/server/restart/resume")
        self.assertEqual(st0, 200)
        self.assertFalse(b0["pending"])
        self.assertIsNone(b0["resume"])

        # Step 1: Enter graceful drain while Alpha App has an active run.
        self.fake_sessions = [
            {"id": "harness:den-lead-1", "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
            {"id": "harness:alpha-1", "status": "running", "role": "alpha", "cwd": str(self.repo_a)},
        ]
        st_g, b_g, _ = self._req(
            "POST", "/api/server/restart/graceful", {"reason": "Wave 2 checkpoint"}
        )
        self.assertEqual(st_g, 202, b_g)
        self.assertEqual(b_g["affected_project_ids"], ["proj-alpha"])

        # Step 2: Alpha App finishes its run; only Den Lead remains active, then Den Lead restarts.
        self.fake_sessions = [
            {"id": "harness:den-lead-1", "status": "running", "role": "den_lead", "cwd": str(self.tmp)},
        ]
        st_r, b_r, _ = self._req(
            "POST",
            "/api/server/restart",
            {"force": False},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st_r, 202, b_r)

        # Verify pending-restart-resume.json exists in sandbox (never live home).
        self.assertTrue(self.resume_path.is_file())
        self.assertFalse(is_under_live_home_state(self.resume_path))

        # Step 3: On "boot", GET /api/server/restart/resume returns saved metadata.
        st_res, b_res, _ = self._req("GET", "/api/server/restart/resume")
        self.assertEqual(st_res, 200, b_res)
        self.assertTrue(b_res["pending"])
        resume = b_res["resume"]
        self.assertTrue(str(resume["saved_at"]).endswith("Z"))
        self.assertEqual(resume["mode"], "graceful")
        self.assertEqual(resume["reason"], "Wave 2 checkpoint")
        self.assertEqual(resume["affected_project_ids"], ["proj-alpha"])
        self.assertEqual(len(resume["affected_projects"]), 1)
        self.assertEqual(resume["affected_projects"][0]["name"], "Alpha App")
        self.assertEqual(resume["affected_projects"][0]["slug"], "alpha-app")

        # Step 4: Dismiss removes the file cleanly and is idempotent.
        st_d1, b_d1, _ = self._req("POST", "/api/server/restart/resume/dismiss", {})
        self.assertEqual(st_d1, 200, b_d1)
        self.assertTrue(b_d1["dismissed"])
        self.assertTrue(b_d1["existed"])
        self.assertFalse(self.resume_path.exists())

        st_d2, b_d2, _ = self._req("POST", "/api/server/restart/resume/dismiss", {})
        self.assertEqual(st_d2, 200, b_d2)
        self.assertTrue(b_d2["dismissed"])
        self.assertFalse(b_d2["existed"])

        st_after, b_after, _ = self._req("GET", "/api/server/restart/resume")
        self.assertEqual(st_after, 200)
        self.assertFalse(b_after["pending"])
        self.assertIsNone(b_after["resume"])

    def test_isolation_sandboxes_pending_restart_resume_path(self):
        sandbox_pairs = {(m, a) for m, a, _ in SANDBOXED_ATTRS}
        self.assertIn(("server", "PENDING_RESTART_RESUME_PATH"), sandbox_pairs)
        self.assertIn(("restart_drain", "PENDING_RESTART_RESUME_PATH"), sandbox_pairs)

    def test_failed_restart_rolls_back_resume_file_and_restores_drain(self):
        self._seed_projects()
        self.fake_sessions = [
            {"id": "harness:alpha-1", "status": "running", "role": "alpha", "cwd": str(self.repo_a)}
        ]

        class _DeadProc:
            pid = 54321

            def poll(self):
                return 1

        fake_home = self.tmp / "fake-home"
        fake_home.mkdir()

        for spawn_effect in (OSError(13, "Access is denied"), lambda *a, **k: _DeadProc()):
            _restart_drain.reset_drain_state()
            self.fake_sessions = [
                {"id": "harness:alpha-1", "status": "running", "role": "alpha", "cwd": str(self.repo_a)}
            ]
            st_g, b_g, _ = self._req("POST", "/api/server/restart/graceful", {"reason": "Rollback check"})
            self.assertEqual(st_g, 202, b_g)
            self.assertTrue(_restart_drain.is_draining())

            # Clear active runs so restart proceeds, then run real _execute_server_restart failing at spawn.
            self.fake_sessions = []
            exec_patcher = next(
                p for p in self._patchers if getattr(p, "attribute", None) == "_execute_server_restart"
            )
            exec_patcher.stop()
            try:
                with (
                    mock.patch.object(_server, "_ACTIVE_SERVER", None),
                    mock.patch.object(_server, "_RESTART_SPAWN_VERIFY_S", 0.0),
                    mock.patch.object(_server.pathlib.Path, "home", return_value=fake_home),
                    mock.patch.object(_server, "_spawn_restart_replacement", side_effect=spawn_effect),
                    mock.patch.object(_server, "_schedule_server_restart", side_effect=lambda **kw: _server._execute_server_restart(**kw)),
                ):
                    st_r, b_r, _ = self._req("POST", "/api/server/restart", {"force": False})
                self.assertEqual(st_r, 202, b_r)
                # Failed spawn must remove the stale resume file and restore drain state.
                self.assertFalse(self.resume_path.exists(), "stale pending-restart-resume.json must be removed on failed restart")
                self.assertTrue(_restart_drain.is_draining(), "drain mode must be restored on failed restart")
                st_s, b_s, _ = self._req("GET", "/api/server/restart/status")
                self.assertEqual(st_s, 200)
                self.assertTrue(b_s["draining"])
                self.assertEqual(b_s["reason"], "Rollback check")
                self.assertEqual(b_s["affected_project_ids"], ["proj-alpha"])
                self.assertFalse(_server._RESTART_IN_PROGRESS)
            finally:
                exec_patcher.start()

        # Verify rollback never deletes a resume file belonging to a different previous_pid.
        self.resume_path.write_text(
            json.dumps({"saved_at": "2026-12-20T12:00:00Z", "previous_pid": os.getpid() + 99999}),
            encoding="utf-8",
        )
        _restart_drain.prepare_restart_rollback(
            prior_drain_state=None, wrote_resume=True, previous_pid=os.getpid()
        )
        _restart_drain.rollback_failed_restart(_server)
        self.assertTrue(self.resume_path.is_file(), "rollback must not delete resume file from another pid")


# =============================================================================
# 5. UI DOM/JS markers, node --check, and live Playwright interaction
# =============================================================================


class TestGracefulRestartUIStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_raw = INDEX_HTML.read_bytes()
        cls.html_text = cls.html_raw.decode("utf-8")
        cls.js = "\n".join(re.findall(r"<script>(.*?)</script>", cls.html_text, re.S))

    def test_index_html_encoding_and_node_check(self):
        self.assertFalse(self.html_raw.startswith(b"\xef\xbb\xbf"), "index.html must not have BOM")
        self.assertNotIn(b"\r\n", self.html_raw, "index.html must stay LF-only")
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        with tempfile.TemporaryDirectory(prefix="wp17n-node-check-") as tmp:
            js_path = pathlib.Path(tmp) / "inline.js"
            js_path.write_text(self.js, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace")[:2000])

    def test_ui_markers_local_tz_and_light_dark_css(self):
        for marker in (
            'id="serverRestartModeSelect"',
            'id="restartChoiceModal"',
            'id="restartChoiceGracefulBtn"',
            'id="restartChoiceImmediateBtn"',
            'id="restartChoiceRememberCb"',
            'id="serverDrainingBanner"',
            'id="serverResumeBanner"',
            "Restart Gracefully (Recommended)",
            "Restart Now",
            "Remember as default",
            "/api/server/restart/graceful",
            "/api/server/restart/cancel-drain",
            "/api/server/restart/status",
            "/api/server/restart/resume",
            "/api/server/restart/resume/dismiss",
            'addEventListener("server_draining"',
            ':root[data-theme="light"] .restart-drain-banner',
            ':root[data-theme="light"] .restart-resume-banner',
        ):
            self.assertIn(marker, self.html_text, marker)

        fmt_body = _function_body(self.js, "formatRestartLocalTime")
        self.assertIsNotNone(fmt_body, "formatRestartLocalTime missing")
        self.assertIn("Intl.DateTimeFormat", fmt_body)
        self.assertIn("timeZoneName", fmt_body)
        self.assertNotIn("America/Los_Angeles", fmt_body)
        self.assertNotIn("PST", fmt_body)
        self.assertNotIn("PDT", fmt_body)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestGracefulRestartPlaywrightUI(_GracefulRestartServerMixin, unittest.TestCase):
    def test_choice_modal_remember_draining_banner_and_resume_banner(self):
        self._seed_projects()
        # Write a real harness meta/events pair so auto-selecting the active session returns 200.
        (self.runs_dir / "alpha-1.meta.json").write_text(
            json.dumps({
                "run_id": "alpha-1",
                "label": "Alpha App Lead",
                "role": "alpha",
                "model": "claude-opus-4-6",
                "cwd": str(self.repo_a),
                "status": "running",
                "started_at": "2026-12-20T14:00:00Z",
                "updated_at": "2026-12-20T14:00:00Z",
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        (self.runs_dir / "alpha-1.events.jsonl").write_text("", encoding="utf-8")
        self.fake_sessions = [
            {
                "id": "harness:alpha-1",
                "status": "running",
                "role": "alpha",
                "display_title": "Alpha App Lead",
                "cwd": str(self.repo_a),
            }
        ]
        url = f"http://127.0.0.1:{self.port}/"
        console_errors = []
        page_errors = []
        bad_responses = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 1366, "height": 860})
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "response",
                    lambda resp: bad_responses.append((resp.status, resp.url))
                    if resp.status >= 400
                    else None,
                )

                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_selector("#hdrRestartBtn", state="visible", timeout=15000)

                # 1) Verify Settings -> 7. Workspace & Alerts selector defaults to 'ask'.
                page.click('.nav-tab[data-view="settings"]')
                page.wait_for_selector("#serverRestartModeSelect", state="visible", timeout=10000)
                self.assertEqual(page.locator("#serverRestartModeSelect").input_value(), "ask")

                # 2) Click #hdrRestartBtn in 'ask' mode -> Choice Modal opens.
                page.click("#hdrRestartBtn")
                page.wait_for_selector("#restartChoiceModal.open", state="visible", timeout=5000)
                self.assertIn("Restart Gracefully (Recommended)", page.locator("#restartChoiceGracefulBtn").inner_text())
                self.assertIn("Restart Now", page.locator("#restartChoiceImmediateBtn").inner_text())

                # 3) Check 'Remember as default' and click Graceful -> saves 'graceful' & shows amber Draining Banner.
                page.check("#restartChoiceRememberCb")
                page.click("#restartChoiceGracefulBtn")
                page.wait_for_selector("#serverDrainingBanner", state="visible", timeout=10000)
                drain_text = page.locator("#serverDrainingBanner").inner_text()
                self.assertIn("Draining for restart", drain_text)
                self.assertIn("1 active run remaining", drain_text)
                self.assertIn("passive drain", drain_text.lower())

                # Verify 'graceful' persisted via PATCH /api/config.
                st_cfg, cfg_body, _ = self._req("GET", "/api/config")
                self.assertEqual(st_cfg, 200)
                self.assertEqual(cfg_body.get("server_restart_mode"), "graceful")

                # 4) Cancel Drain button hides the amber draining banner cleanly.
                page.click("#cancelDrainBtn")
                page.wait_for_selector("#serverDrainingBanner", state="hidden", timeout=10000)
                self.assertFalse(_restart_drain.is_draining())

                # 5) Seed pending-restart-resume.json and reload in Light theme -> Resume Banner renders & dismisses.
                self.resume_path.write_text(
                    json.dumps({
                        "saved_at": "2026-12-20T14:25:00Z",
                        "previous_pid": 99999,
                        "mode": "graceful",
                        "drain_mode": "den_lead",
                        "reason": "Graceful rollout check",
                        "affected_project_ids": ["proj-alpha"],
                        "affected_projects": [
                            {"id": "proj-alpha", "slug": "alpha-app", "name": "Alpha App", "active_run_ids": ["harness:alpha-1"]}
                        ],
                    }, indent=2) + "\n",
                    encoding="utf-8",
                )
                page.reload(wait_until="domcontentloaded")
                page.evaluate(
                    "() => { document.documentElement.setAttribute('data-theme', 'light'); }"
                )
                page.wait_for_selector("#serverResumeBanner", state="visible", timeout=10000)
                resume_text = page.locator("#serverResumeBanner").inner_text()
                self.assertIn("graceful restart complete", resume_text.lower())
                self.assertIn("Alpha App", resume_text)
                self.assertIn("Graceful rollout check", resume_text)

                # Dismiss removes banner and deletes file.
                page.click("#dismissResumeBannerBtn")
                page.wait_for_selector("#serverResumeBanner", state="hidden", timeout=10000)
                self.assertFalse(self.resume_path.exists())

                ctx.close()
            finally:
                browser.close()

        self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
        self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
        self.assertEqual(bad_responses, [], f"Unexpected HTTP >= 400 responses: {bad_responses}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
