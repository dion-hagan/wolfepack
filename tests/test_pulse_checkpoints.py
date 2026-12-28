"""Hermetic tests for Pulse Release-Window Checkpoints (wp-4y0.7).

Covers:
1. Clock-aligned release-window math (hourly :00 shipped default, 30m/15m/custom
   intervals, UTC ISO-8601 Z).
2. Config persistence & strict validation via ``GET/PATCH /api/config`` for all 5 keys:
   ``pulse_enabled``, ``pulse_interval_min``, ``pulse_wind_down_min``,
   ``pulse_grace_sec``, ``pulse_skip_if_clean``.
3. Pulse phase state machine (``sprint -> wind_down -> lock_drain -> restarting``
   and ``skip_if_clean`` -> ``skipped``), soft-grace deferral, manual skip with
   automatic post-window reset, manual trigger (with/without ``force``), and
   SSE ``pulse_tick`` / ``pulse_phase`` events.
4. Integration with ``restart_drain`` (wp-17n): ``503 server_draining`` on new
   launches and cron ticks during ``lock_drain``, cancel-drain recovery, and
   extended ``pending-restart-resume.json`` auto-resume manifest + idempotent
   single-fire ``run_boot_auto_resume`` hook.
5. Agent awareness ``format_pulse_banner`` / ``inject_pulse_banner`` (idempotent,
   zero-token when clean in sprint, wired into launch and reply paths).
6. UI DOM/CSS/JS invariants (dark + light parity across all 3 light selectors,
   ``Intl.DateTimeFormat`` local TZ with zero hardcoded PT, UTF-8/LF/no-BOM,
   ``node --check``) and live Playwright Chromium interaction test.

Safety rails:
- NEVER triggers a real process restart (all restart executors are mocked).
- NEVER touches live ``~/.claude`` or ``~/.wolfepack`` state.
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
    install_test_sandbox,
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

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

_PW_BROWSER_MISSING = None  # cached result of _playwright_browser_missing()


def _playwright_browser_missing() -> bool:
    """True only when the headless chromium executable itself is not installed.

    Sandboxed runs can have the playwright package but no browser download
    (``playwright install``), so launch raises "Executable doesn't exist ...
    chrome-headless-shell.exe". Probe once (result cached): a successful probe
    launch is closed again immediately; ONLY the missing-executable error
    counts as unavailable, so any other launch failure still surfaces as a
    real test error instead of a silent skip.
    """
    global _PW_BROWSER_MISSING
    if _PW_BROWSER_MISSING is None:
        if sync_playwright is None:
            _PW_BROWSER_MISSING = False
        else:
            try:
                with sync_playwright() as pw:
                    pw.chromium.launch(headless=True).close()
                _PW_BROWSER_MISSING = False
            except Exception as exc:
                _PW_BROWSER_MISSING = "Executable doesn't exist" in str(exc)
    return _PW_BROWSER_MISSING


INDEX_HTML = WOLFEDEN_DIR / "index.html"


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc)


class TestPulseClockAndConfigMath(unittest.TestCase):
    """Pure unit tests for clock alignment, config validation, and banner formatting."""

    def test_clock_aligned_30m_windows(self) -> None:
        prev_dt, next_dt, sec = _pulse.compute_window_bounds(_utc(2026, 12, 20, 14, 12, 0), 30)
        self.assertEqual(_pulse.to_utc_iso(prev_dt), "2026-12-20T14:00:00Z")
        self.assertEqual(_pulse.to_utc_iso(next_dt), "2026-12-20T14:30:00Z")
        self.assertEqual(sec, 18 * 60)

        prev_dt2, next_dt2, sec2 = _pulse.compute_window_bounds(_utc(2026, 12, 20, 14, 30, 0), 30)
        self.assertEqual(_pulse.to_utc_iso(prev_dt2), "2026-12-20T14:30:00Z")
        self.assertEqual(_pulse.to_utc_iso(next_dt2), "2026-12-20T15:00:00Z")
        self.assertEqual(sec2, 30 * 60)

    def test_clock_aligned_15m_and_custom_interval(self) -> None:
        prev_15, next_15, sec_15 = _pulse.compute_window_bounds(_utc(2026, 12, 20, 9, 17, 30), 15)
        self.assertEqual(_pulse.to_utc_iso(prev_15), "2026-12-20T09:15:00Z")
        self.assertEqual(_pulse.to_utc_iso(next_15), "2026-12-20T09:30:00Z")
        self.assertEqual(sec_15, 12 * 60 + 30)

        prev_25, next_25, sec_25 = _pulse.compute_window_bounds(_utc(2026, 12, 20, 9, 17, 0), 25)
        self.assertEqual(int((next_25 - prev_25).total_seconds()), 25 * 60)
        self.assertGreater(sec_25, 0)
        self.assertLessEqual(sec_25, 25 * 60)

    def test_normalize_and_validate_config_bounds(self) -> None:
        norm = _pulse.normalize_pulse_config({
            "pulse_interval_min": 5,
            "pulse_wind_down_min": 50,
            "pulse_grace_sec": 9999,
            "pulse_enabled": "not-a-bool",
            "pulse_skip_if_clean": False,
        })
        self.assertTrue(norm["pulse_enabled"])
        self.assertEqual(norm["pulse_interval_min"], 10)
        self.assertEqual(norm["pulse_wind_down_min"], 9)  # clamped < interval
        self.assertEqual(norm["pulse_grace_sec"], 600)
        self.assertFalse(norm["pulse_skip_if_clean"])

        valid = _pulse.validate_pulse_config_updates({
            "pulse_enabled": False,
            "pulse_interval_min": 20,
            "pulse_wind_down_min": 4,
            "pulse_grace_sec": 120,
            "pulse_skip_if_clean": False,
        })
        self.assertEqual(valid["pulse_interval_min"], 20)
        self.assertEqual(valid["pulse_wind_down_min"], 4)

        for bad in (
            {"pulse_enabled": "yes"},
            {"pulse_interval_min": 9},
            {"pulse_interval_min": 61},
            {"pulse_interval_min": True},
            {"pulse_wind_down_min": 0},
            {"pulse_wind_down_min": 16},
            {"pulse_interval_min": 10, "pulse_wind_down_min": 10},
            {"pulse_grace_sec": 29},
            {"pulse_grace_sec": 601},
            {"pulse_skip_if_clean": 1},
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                _pulse.validate_pulse_config_updates(bad)

    def test_hourly_shipped_default_window_math(self) -> None:
        # wp-4y0.49: the shipped default is now 60 minutes -> hourly :00 windows.
        self.assertEqual(_pulse.DEFAULT_PULSE_INTERVAL_MIN, 60)

        prev_dt, next_dt, sec = _pulse.compute_window_bounds(_utc(2026, 12, 20, 14, 12, 0), 60)
        self.assertEqual(_pulse.to_utc_iso(prev_dt), "2026-12-20T14:00:00Z")
        self.assertEqual(_pulse.to_utc_iso(next_dt), "2026-12-20T15:00:00Z")
        self.assertEqual(sec, 48 * 60)

        # Exactly on a lock boundary: the window starts at :00, a full hour to lock.
        prev_dt2, next_dt2, sec2 = _pulse.compute_window_bounds(_utc(2026, 12, 20, 14, 0, 0), 60)
        self.assertEqual(_pulse.to_utc_iso(prev_dt2), "2026-12-20T14:00:00Z")
        self.assertEqual(_pulse.to_utc_iso(next_dt2), "2026-12-20T15:00:00Z")
        self.assertEqual(sec2, 60 * 60)

    def test_hourly_default_and_explicit_override_precedence(self) -> None:
        # Fresh config (no pulse_* keys) -> hourly default; wind-down/grace/skip preserved.
        fresh = _pulse.normalize_pulse_config(None)
        self.assertEqual(fresh["pulse_interval_min"], 60)
        self.assertEqual(fresh["pulse_wind_down_min"], 5)
        self.assertEqual(fresh["pulse_grace_sec"], 180)
        self.assertTrue(fresh["pulse_skip_if_clean"])
        self.assertTrue(fresh["pulse_enabled"])

        # Existing installs keep their explicit override; it wins over the new default.
        overridden = _pulse.normalize_pulse_config({"pulse_interval_min": 30})
        self.assertEqual(overridden["pulse_interval_min"], 30)
        overridden60 = _pulse.normalize_pulse_config({"pulse_interval_min": 60})
        self.assertEqual(overridden60["pulse_interval_min"], 60)

        # Invalid/missing values fall back to the 60-minute shipped default.
        junk = _pulse.normalize_pulse_config({"pulse_interval_min": "abc", "pulse_wind_down_min": None})
        self.assertEqual(junk["pulse_interval_min"], 60)

        # 60 remains a valid explicit value at the top of the 10-60 bound.
        valid = _pulse.validate_pulse_config_updates({"pulse_interval_min": 60, "pulse_wind_down_min": 5})
        self.assertEqual(valid["pulse_interval_min"], 60)

        # Demo mode status ships the hourly default too.
        demo = _pulse.demo_pulse_status()
        self.assertEqual(demo["interval_min"], 60)
        self.assertTrue(demo["clock_aligned"])

    def test_format_and_inject_pulse_banner(self) -> None:
        # Clean in sprint -> empty banner (0 extra tokens).
        self.assertEqual(
            _pulse.format_pulse_banner({"enabled": True, "phase": "sprint", "drift_commits": 0, "seconds_to_lock": 900}),
            "",
        )
        # Disabled -> empty banner.
        self.assertEqual(
            _pulse.format_pulse_banner({"enabled": False, "phase": "wind_down", "drift_commits": 4, "seconds_to_lock": 120}),
            "",
        )
        # Sprint with drift -> concise 1-line banner.
        b_sprint = _pulse.format_pulse_banner({"enabled": True, "phase": "sprint", "drift_commits": 3, "seconds_to_lock": 1080})
        self.assertEqual(b_sprint, "[Pulse: 18m to lock | drift: 3 commits | phase: sprint]")

        # Wind-down -> warns to wrap/commit WIP and hold new Pup spawns.
        b_wd = _pulse.format_pulse_banner({"enabled": True, "phase": "wind_down", "drift_commits": 1, "seconds_to_lock": 240})
        self.assertIn("4m to lock", b_wd)
        self.assertIn("1 commit", b_wd)
        self.assertIn("phase: wind_down", b_wd)
        self.assertIn("hold new Pup spawns", b_wd)

        # Lock drain -> mentions soft grace.
        b_ld = _pulse.format_pulse_banner({"enabled": True, "phase": "lock_drain", "drift_commits": 2, "seconds_to_lock": 0, "grace_sec": 180})
        self.assertIn("LOCK DRAIN", b_ld)
        self.assertIn("soft grace 180s", b_ld)

        # Idempotent injection.
        once = _pulse.inject_pulse_banner("Hello agent", {"enabled": True, "phase": "wind_down", "drift_commits": 2, "seconds_to_lock": 180})
        twice = _pulse.inject_pulse_banner(once, {"enabled": True, "phase": "wind_down", "drift_commits": 2, "seconds_to_lock": 180})
        self.assertEqual(once, twice)
        self.assertTrue(once.startswith("[Pulse:"))
        self.assertTrue(once.endswith("\n\nHello agent"))

    def test_isolation_disables_background_pulse_by_default(self) -> None:
        self.assertTrue(_pulse.is_pulse_disabled_by_env())


class _PulseServerMixin:
    """Isolated per-test temp dir + hermetic WolfeDen HTTP server with mocked restart."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y07-pulse-")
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
        self.woken_leads: list[tuple[dict, dict]] = []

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

        self.projects_path.write_text(json.dumps({
            "projects": [
                {
                    "id": "proj-alpha",
                    "slug": "alpha",
                    "name": "Alpha Project",
                    "root_cwd": str(self.repo_dir),
                    "lead_thread_id": "harness:alpha-lead-1",
                    "lead_alpha_handle": "torin",
                    "extra_dirs": [],
                },
            ],
            "thread_projects": {
                "harness:alpha-lead-1": "proj-alpha",
                "harness:pup-active-1": "proj-alpha",
            },
        }), encoding="utf-8")
        self.den_lead_path.write_text(json.dumps({
            "alpha_handle": "wolfe",
            "thread_id": "harness:den-lead-1",
            "model": "claude-opus-4-6",
        }), encoding="utf-8")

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

        # Install a deterministic PulseController on the server singleton.
        self.pulse_ctrl = _pulse.PulseController(
            _server,
            repo_dir=self.repo_dir,
            boot_sha="bootsha111111111111111111111111111111111",
            now_fn=lambda: self.fake_now,
            drift_provider=lambda _boot: self.fake_drift,
            drift_cache_ttl_s=0.0,
        )
        _server._PULSE_SERVICE = self.pulse_ctrl

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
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

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        if headers is None:
            # headers=None models a Human/CEO browser request; agents pass explicit
            # headers. H9 gates every mutating route behind the human session token
            # (or a Bearer agent token), so tokenless mutations would 401.
            hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        else:
            hdrs = dict(headers)
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = {"raw": data}
        return resp.status, parsed


class TestPulseStateMachineAndAPI(_PulseServerMixin, unittest.TestCase):
    """End-to-end API, phase state machine, wp-17n drain, soft grace & auto-resume tests."""

    def test_config_roundtrip_and_validation(self) -> None:
        st, cfg = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertTrue(cfg["pulse_enabled"])
        self.assertEqual(cfg["pulse_interval_min"], 30)
        self.assertEqual(cfg["pulse_wind_down_min"], 5)
        self.assertEqual(cfg["pulse_grace_sec"], 180)
        self.assertTrue(cfg["pulse_skip_if_clean"])

        st, updated = self._req("PATCH", "/api/config", {
            "pulse_interval_min": 15,
            "pulse_wind_down_min": 3,
            "pulse_grace_sec": 90,
            "pulse_skip_if_clean": False,
        })
        self.assertEqual(st, 200)
        self.assertEqual(updated["pulse_interval_min"], 15)
        self.assertEqual(updated["pulse_wind_down_min"], 3)
        self.assertEqual(updated["pulse_grace_sec"], 90)
        self.assertFalse(updated["pulse_skip_if_clean"])

        # Reject invalid wind_down >= interval
        st, err = self._req("PATCH", "/api/config", {"pulse_interval_min": 10, "pulse_wind_down_min": 10})
        self.assertEqual(st, 400)
        self.assertIn("pulse_wind_down_min", err.get("error", ""))

        # Reject out-of-range grace
        st, _ = self._req("PATCH", "/api/config", {"pulse_grace_sec": 10})
        self.assertEqual(st, 400)

    def test_phase_state_machine_drift_soft_grace_and_auto_resume(self) -> None:
        self.fake_drift = 3
        self.fake_sessions = [
            {
                "id": "harness:pup-active-1",
                "source": "harness",
                "role": "pup",
                "status": "running",
                "project_id": "proj-alpha",
                "cwd": str(self.repo_dir),
                "label": "Active Pup",
            },
            {
                "id": "harness:den-lead-1",
                "source": "harness",
                "role": "den_lead",
                "status": "running",
                "cwd": str(self.repo_dir),
                "label": "Den Lead",
            },
        ]

        # 14:12 -> sprint (18m to :30)
        st, snap = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(snap["phase"], "sprint")
        self.assertEqual(snap["next_lock_at"], "2026-12-20T14:30:00Z")
        self.assertEqual(snap["drift_commits"], 3)
        self.assertTrue(snap["next_lock_at"].endswith("Z"))

        # 14:26 -> wind_down (4m to :30)
        self.fake_now = _utc(2026, 12, 20, 14, 26, 0)
        res_wd = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_wd["status"]["phase"], "wind_down")

        # 14:30:00 -> boundary crossed -> enters lock_drain via wp-17n!
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        res_ld = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_ld["action"], "entered_lock_drain")
        self.assertEqual(res_ld["status"]["phase"], "lock_drain")
        self.assertTrue(_restart_drain.is_draining())

        # During lock_drain, new launches are blocked with 503 server_draining.
        st_l, body_l = self._req("POST", "/api/runs/launch", {
            "model": "qwen4",
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "prompt": "blocked launch",
        })
        self.assertEqual(st_l, 503)
        self.assertEqual(body_l.get("code"), "server_draining")

        # 14:31:30 (90s < 180s grace) with 1 active pup -> MUST stay in lock_drain (no early kill!).
        self.fake_now = _utc(2026, 12, 20, 14, 31, 30)
        res_wait = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_wait["action"], "draining")
        self.assertEqual(res_wait["status"]["phase"], "lock_drain")
        self.assertEqual(len(self.restart_calls), 0)

        # 14:33:00 (180s soft grace elapsed) -> safe checkpointed restart proceeds!
        self.fake_now = _utc(2026, 12, 20, 14, 33, 0)
        res_go = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_go["action"], "restarting")
        self.assertTrue(res_go["grace_elapsed"])
        self.assertEqual(len(self.restart_calls), 1)
        self.assertEqual(res_go["status"]["phase"], "restarting")

        # Verify extended pending-restart-resume.json written with auto_resume_threads.
        st_res, resume_resp = self._req("GET", "/api/server/restart/resume")
        self.assertEqual(st_res, 200)
        self.assertTrue(resume_resp["pending"])
        rec = resume_resp["resume"]
        self.assertEqual(rec["source"], "pulse")
        self.assertEqual(rec["pulse_window"], "2026-12-20T14:30:00Z")
        self.assertEqual(rec["drift_commits"], 3)
        self.assertFalse(rec["auto_resume_consumed"])
        lead_ids = [t["lead_thread_id"] for t in rec["auto_resume_threads"]]
        self.assertIn("harness:alpha-lead-1", lead_ids)
        self.assertIn("harness:den-lead-1", lead_ids)

        # Boot auto-resume runs ONCE and marks consumed so a second call never double-wakes.
        woken_ids: list[str] = []

        def _fake_wake(entry, manifest):
            woken_ids.append(entry["lead_thread_id"])
            return True

        boot1 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=_fake_wake)
        self.assertTrue(boot1["ran"])
        self.assertFalse(boot1["already_consumed"])
        self.assertEqual(set(woken_ids), {"harness:alpha-lead-1", "harness:den-lead-1"})

        boot2 = _pulse.run_boot_auto_resume(_server, wake_lead_fn=_fake_wake)
        self.assertFalse(boot2["ran"])
        self.assertTrue(boot2["already_consumed"])
        self.assertEqual(len(woken_ids), 2)  # strictly idempotent!

        # Manifest file stays present for the UI resume banner until explicitly dismissed.
        self.assertTrue(self.resume_path.is_file())
        loaded = _restart_drain.load_pending_restart_resume(_server)
        self.assertTrue(loaded["auto_resume_consumed"])

        # Verify SSE events were emitted for phase transitions.
        ev_names = [e[0] for e in self.sse_events]
        self.assertIn("pulse_phase", ev_names)
        self.assertIn("pulse_tick", ev_names)

    def test_skip_if_clean_skips_boundary_without_restart(self) -> None:
        self.fake_drift = 0
        # 14:27 (inside wind-down, 0 drift, skip_if_clean=True) -> phase is skipped
        self.fake_now = _utc(2026, 12, 20, 14, 27, 0)
        st, snap = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(snap["phase"], "skipped")

        # 14:30:00 boundary with 0 drift -> skipped_clean, zero drain, zero restart!
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        res = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res["action"], "skipped_clean")
        self.assertFalse(_restart_drain.is_draining())
        self.assertEqual(len(self.restart_calls), 0)

    def test_manual_skip_endpoint_and_auto_reset_after_window(self) -> None:
        self.fake_drift = 4
        # 14:20 -> skip upcoming 14:30 window
        st, body = self._req("POST", "/api/pulse/skip", {})
        self.assertEqual(st, 200)
        self.assertTrue(body["skipped"])
        self.assertEqual(body["skipped_window_at"], "2026-12-20T14:30:00Z")
        self.assertEqual(body["phase"], "skipped")

        # 14:30:00 -> boundary passes cleanly without draining and clears skipped_window_at!
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        res = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res["action"], "skipped_manual")
        self.assertFalse(_restart_drain.is_draining())
        self.assertIsNone(res["status"]["skipped_window_at"])
        self.assertEqual(res["status"]["next_lock_at"], "2026-12-20T15:00:00Z")
        self.assertEqual(res["status"]["phase"], "sprint")

    def test_manual_trigger_respects_skip_if_clean_and_force_override(self) -> None:
        self.fake_drift = 0
        # Without force when clean -> 200 skipped, no drain.
        st, body = self._req("POST", "/api/pulse/trigger", {})
        self.assertEqual(st, 200)
        self.assertFalse(body["triggered"])
        self.assertTrue(body["skipped"])
        self.assertFalse(_restart_drain.is_draining())

        # With force=True -> 202 lock_drain even when clean!
        st2, body2 = self._req("POST", "/api/pulse/trigger", {"force": True, "reason": "Manual release check"})
        self.assertEqual(st2, 202)
        self.assertTrue(body2["triggered"])
        self.assertEqual(body2["phase"], "lock_drain")
        self.assertTrue(_restart_drain.is_draining())

        # Cancel drain exits lock_drain cleanly.
        st_c, _ = self._req("POST", "/api/server/restart/cancel-drain", {})
        self.assertEqual(st_c, 200)
        res_after = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_after["action"], "drain_cancelled")
        self.assertEqual(res_after["status"]["phase"], "sprint")

    def test_trigger_immediate_restart_when_active_runs_zero(self) -> None:
        self.fake_drift = 2
        self.fake_sessions = []  # 0 active runs
        st, body = self._req("POST", "/api/pulse/trigger", {})
        self.assertEqual(st, 202)
        self.assertTrue(body["triggered"])
        # Next tick immediately executes restart since active_count == 0 (no need to wait 180s!).
        res = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res["action"], "restarting")
        self.assertFalse(res["grace_elapsed"])
        self.assertEqual(len(self.restart_calls), 1)

    def test_non_den_lead_agent_forbidden_from_pulse_mutations(self) -> None:
        tok = _server._issue_thread_token("harness:beta-1", tier="beta", project_id="proj-alpha")
        hdrs = {
            "X-WolfeDen-Thread-Id": "harness:beta-1",
            "Authorization": f"Bearer {tok}",
        }
        st1, body1 = self._req("POST", "/api/pulse/trigger", {"force": True}, headers=hdrs)
        self.assertEqual(st1, 403)
        self.assertEqual(body1.get("code"), "restart_forbidden")

        st2, body2 = self._req("POST", "/api/pulse/skip", {}, headers=hdrs)
        self.assertEqual(st2, 403)
        self.assertEqual(body2.get("code"), "restart_forbidden")

    def test_pulse_banner_injected_into_launch_when_drifted(self) -> None:
        self.fake_drift = 3
        self.fake_now = _utc(2026, 12, 20, 14, 26, 0)  # wind_down
        captured: list[str] = []

        def _fake_spawn_agy(**kwargs):
            captured.append(str(kwargs.get("prompt_text") or ""))
            return None

        with mock.patch.object(_server, "_spawn_agy_run_thread", side_effect=_fake_spawn_agy), \
             mock.patch.object(_providers, "resolve_execution_route", return_value={
                 "ok": True,
                 "effective_model": "gemini-3-flash",
                 "resolved_route": "antigravity/gemini-3-flash",
                 "transport": "agy_cli",
                 "billing_source": "antigravity",
                 "billing_label": "Antigravity",
                 "fallback_level": 0,
                 "warning": "",
             }), \
             mock.patch.object(_server, "_is_valid_run_model", return_value=True):
            status, _resp = _server._execute_launch({
                "model": "gemini-3-flash",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "prompt": "Implement feature X",
                "tier": "pup",
                "inject_session_context": False,
            })
        self.assertEqual(status, 202)
        self.assertEqual(len(captured), 1)
        self.assertIn("[Pulse: 4m to lock | drift: 3 commits | phase: wind_down", captured[0])
        self.assertTrue(captured[0].endswith("Implement feature X"))

    def test_failed_restart_sync_clears_pulse_and_drain(self) -> None:
        self.fake_drift = 2
        self.fake_sessions = []
        # Enter lock_drain at 14:30:00
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        res_ld = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_ld["action"], "entered_lock_drain")
        self.assertTrue(_restart_drain.is_draining())

        # Next tick attempts restart, but _schedule_server_restart raises synchronously!
        self.fake_now = _utc(2026, 12, 20, 14, 30, 5)
        with mock.patch.object(_server, "_schedule_server_restart", side_effect=RuntimeError("boom")):
            res_fail = self.pulse_ctrl.tick(allow_when_env_disabled=True)

        self.assertFalse(res_fail["ok"])
        self.assertEqual(res_fail["action"], "restart_failed")
        self.assertIn("status", res_fail)
        self.assertEqual(res_fail["status"]["phase"], "sprint")
        self.assertFalse(res_fail["status"]["restarting"])
        self.assertFalse(res_fail["status"]["draining"])
        self.assertFalse(_restart_drain.is_draining())
        # Prompt banner must NOT stay stuck on RESTARTING.
        banner = _pulse.format_pulse_banner(self.pulse_ctrl.get_status())
        self.assertNotIn("RESTARTING", banner)

    def test_failed_restart_async_reconciles_pulse_and_drain(self) -> None:
        self.fake_drift = 2
        self.fake_sessions = []
        # Enter lock_drain at 14:30:00, then trigger restart at 14:30:05.
        self.fake_now = _utc(2026, 12, 20, 14, 30, 0)
        self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.fake_now = _utc(2026, 12, 20, 14, 30, 5)
        res_go = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_go["action"], "restarting")
        self.assertEqual(self.pulse_ctrl.get_status()["phase"], "restarting")

        # Simulate async spawn failure in _execute_server_restart thread:
        # rollback_failed_restart restores drain, _RESTART_IN_PROGRESS -> False, _RESTART_LOCK released.
        _restart_drain.rollback_failed_restart(_server)
        _server._RESTART_IN_PROGRESS = False
        if _server._RESTART_LOCK.locked():
            _server._RESTART_LOCK.release()
        self.assertTrue(_restart_drain.is_draining())

        # Belt-and-suspenders reconcile in tick() clears Pulse + drain even without direct callback.
        self.fake_now = _utc(2026, 12, 20, 14, 30, 10)
        res_rec = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_rec["action"], "restart_recovered")
        self.assertEqual(res_rec["status"]["phase"], "sprint")
        self.assertFalse(res_rec["status"]["restarting"])
        self.assertFalse(_restart_drain.is_draining())
        self.assertFalse(self.resume_path.is_file())

        # Subsequent boundary (15:00) can enter lock_drain normally again.
        self.fake_now = _utc(2026, 12, 20, 15, 0, 0)
        res_next = self.pulse_ctrl.tick(allow_when_env_disabled=True)
        self.assertEqual(res_next["action"], "entered_lock_drain")
        self.assertTrue(_restart_drain.is_draining())


class TestPulseHourlyDefaultsLifecycle(_PulseServerMixin, unittest.TestCase):
    """wp-4y0.49: fresh installs ship hourly :00; existing explicit overrides win.

    Hermetic only: each test rewrites its own per-test temp ``cfg_path`` (no live
    settings, no shared fixture mutation). Config is read fresh from disk on every
    request and pulse mutations sit behind human auth, so these checks use GET only.
    """

    def _write_config(self, pulse_keys: dict) -> None:
        cfg = {"default_cwd": str(self.repo_dir)}
        cfg.update(pulse_keys)
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    def test_fresh_config_ships_hourly_default(self) -> None:
        # Fresh install: no pulse_* keys on disk at all.
        self._write_config({})

        st, cfg = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertTrue(cfg["pulse_enabled"])
        self.assertEqual(cfg["pulse_interval_min"], 60)
        self.assertEqual(cfg["pulse_wind_down_min"], 5)
        self.assertEqual(cfg["pulse_grace_sec"], 180)
        self.assertTrue(cfg["pulse_skip_if_clean"])

        st, pulse = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(pulse["interval_min"], 60)
        self.assertEqual(pulse["wind_down_min"], 5)
        self.assertEqual(pulse["grace_sec"], 180)
        self.assertTrue(pulse["skip_if_clean"])
        self.assertTrue(pulse["clock_aligned"], "60-minute default must be clock aligned")

        # Fixed fake clock 14:12: the hourly window locks at 15:00, mid-sprint.
        self.assertEqual(pulse["next_lock_at"], "2026-12-20T15:00:00Z")
        self.assertEqual(pulse["seconds_to_lock"], 48 * 60)
        self.assertEqual(pulse["phase"], "sprint")

    def test_existing_explicit_override_takes_precedence(self) -> None:
        # Existing install with an explicit 45-minute override: it wins over the new default.
        self._write_config({"pulse_enabled": True, "pulse_interval_min": 45})

        st, cfg = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertEqual(cfg["pulse_interval_min"], 45)

        st, pulse = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(pulse["interval_min"], 45)
        self.assertFalse(pulse["clock_aligned"], "45 % 60 != 0: a 30m-style override is not hourly aligned")
        # Untouched by this bead: wind-down, grace and skip-if-clean keep shipped defaults.
        self.assertEqual(pulse["wind_down_min"], 5)
        self.assertEqual(pulse["grace_sec"], 180)
        self.assertTrue(pulse["skip_if_clean"])

    def test_config_rewrite_between_requests_is_picked_up(self) -> None:
        # Same temp config file flipped fresh -> override -> fresh; each GET sees disk state.
        self._write_config({})
        st, pulse = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(pulse["interval_min"], 60)

        self._write_config({"pulse_interval_min": 30})
        st, pulse = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(pulse["interval_min"], 30)
        self.assertTrue(pulse["clock_aligned"])

        self._write_config({})
        st, pulse = self._req("GET", "/api/pulse/status")
        self.assertEqual(st, 200)
        self.assertEqual(pulse["interval_min"], 60)


class TestPulseUIStaticAndPlaywright(_PulseServerMixin, unittest.TestCase):
    """Static DOM/CSS/JS hygiene checks + live Playwright Chromium dark & light test."""

    def test_index_html_pulse_dom_css_tz_and_node_check(self) -> None:
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings")
        html = raw.decode("utf-8")

        for dom_id in (
            "pulsePillWrap",
            "pulsePillBtn",
            "pulsePillLabel",
            "pulsePillDrift",
            "pulsePopover",
            "pulsePopoverPhase",
            "pulsePopoverNextLock",
            "pulsePopoverDrift",
            "pulsePopoverPolicy",
            "pulseSkipBtn",
            "pulseTriggerBtn",
            "pulseEnabledToggle",
            "pulseSkipCleanToggle",
            "pulseIntervalInput",
            "pulseWindDownInput",
            "pulseGraceInput",
        ):
            self.assertIn(f'id="{dom_id}"', html, f"missing DOM element #{dom_id}")

        # Dark + light theme parity across all 3 selectors.
        for sel in (':root[data-theme="light"] .pulse-pill', "body.theme-light .pulse-pill", "body.light .pulse-pill"):
            self.assertIn(sel, html, f"missing light-theme CSS parity selector: {sel}")
        for sel in (':root[data-theme="light"] .pulse-popover', "body.theme-light .pulse-popover", "body.light .pulse-popover"):
            self.assertIn(sel, html, f"missing light-theme CSS parity selector: {sel}")

        # Local timezone formatting via Intl.DateTimeFormat with timeZoneName: 'short' (no hardcoded PT!).
        m = re.search(
            r"/\* --- Pulse Release-Window Checkpoints UI Helpers \(wp-4y0\.7\) --- \*/(.*?)"
            r"/\* --- End Pulse Release-Window Checkpoints UI Helpers \(wp-4y0\.7\) --- \*/",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "missing Pulse JS helper block")
        js_block = m.group(1)
        self.assertIn("Intl.DateTimeFormat", js_block)
        self.assertIn('timeZoneName: "short"', js_block)
        self.assertNotIn("America/Los_Angeles", js_block)
        self.assertNotIn("PST", js_block)
        self.assertNotIn("PDT", js_block)

        # node --check on every inline <script> block in index.html.
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL)
            self.assertGreater(len(scripts), 0)
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                tmp_js = self.tmp / f"inline-{idx}.js"
                tmp_js.write_text(body, encoding="utf-8")
                proc = subprocess.run([node_bin, "--check", str(tmp_js)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"node --check failed on script #{idx}: {proc.stderr}")

    def test_index_html_hourly_ui_fallbacks(self) -> None:
        # wp-4y0.49: the settings input default and every client fallback ship 60 minutes.
        html = INDEX_HTML.read_bytes().decode("utf-8")

        m = re.search(r'<input\s+id="pulseIntervalInput"[^>]*>', html)
        self.assertIsNotNone(m, "missing #pulseIntervalInput")
        self.assertIn('value="60"', m.group(0), "interval input default must be 60")

        # Hydrate fallback when the server payload omits the value.
        self.assertIn("pulse_interval_min: Number(data.pulse_interval_min || 60)", html)
        # Manual-entry fallbacks when the field is empty or unparseable.
        self.assertIn("parseInt(el.pulseIntervalInput.value, 10) || 60", html)
        self.assertIn('|| "60", 10) || 60', html)
        # User-facing copy says hourly :00.
        self.assertIn("(default: hourly at :00)", html)
        self.assertIn("(default: every hour at :00)", html)

    @unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
    def test_playwright_pulse_pill_popover_and_settings_dark_and_light(self) -> None:
        if _playwright_browser_missing():
            self.skipTest("chromium headless shell not installed (run `playwright install`)")
        self.fake_drift = 3
        self.fake_now = _utc(2026, 12, 20, 14, 12, 0)
        url = f"http://127.0.0.1:{self.port}/"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                for theme in ("dark", "light"):
                    ctx = browser.new_context(viewport={"width": 1360, "height": 840})
                    page = ctx.new_page()
                    page_errors: list[str] = []
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    if theme == "light":
                        page.add_init_script(
                            "document.addEventListener('DOMContentLoaded', () => {"
                            " document.documentElement.setAttribute('data-theme', 'light');"
                            " document.body.classList.add('theme-light', 'light');"
                            "});"
                        )
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    page.wait_for_selector("#pulsePillBtn", state="visible", timeout=10000)
                    page.wait_for_function(
                        "() => (document.getElementById('pulsePillDrift')?.textContent || '').includes('3 commits')",
                        timeout=10000,
                    )

                    # Click pill -> opens popover with local TZ next lock + Skip/Trigger buttons.
                    page.click("#pulsePillBtn")
                    page.wait_for_selector("#pulsePopover", state="visible", timeout=5000)
                    drift_txt = page.locator("#pulsePopoverDrift").inner_text()
                    self.assertIn("3 commits", drift_txt)

                    if theme == "dark":
                        # Click Skip Next -> calls POST /api/pulse/skip and updates pill label.
                        page.click("#pulseSkipBtn")
                        page.wait_for_function(
                            "() => (document.getElementById('pulseSkipBtn')?.textContent || '').trim() === 'Skipped'",
                            timeout=5000,
                        )

                        # Open Settings view and verify Pulse controls exist & update /api/config.
                        page.click('.nav-tab[data-view="settings"]')
                        page.wait_for_selector("#pulseIntervalInput", state="visible", timeout=5000)
                        page.fill("#pulseIntervalInput", "20")
                        page.locator("#pulseIntervalInput").dispatch_event("change")
                        page.wait_for_function(
                            "() => window._wolfedenPulseHelpers && true",
                            timeout=3000,
                        )
                    self.assertEqual(page_errors, [], f"unexpected page errors in {theme}: {page_errors}")
                    ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
