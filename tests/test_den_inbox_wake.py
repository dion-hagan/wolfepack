"""Hermetic tests for wp-bl9.13 — Den Lead post-Pulse resume & #den inbox auto-wake.

Reproduces retro incident ``brg_e498f76092`` (2:01 AM PT Bridge memo to #den
sat unread until a human nudge at 3 AM) and pins the reliability contract:

1. Pulse boot resume: an OFFLINE Den Lead seat listed in the auto-resume
   manifest is booted fresh carrying the ``[Pulse Auto-Resume]`` message plus
   a digest of unread #den memos (the incident's dead-end was ``parent_missing``
   through the parent-callback queue and retry exhaustion). A LIVE seat keeps
   the normal queue wake — no boot.
2. Immediate wake: a ``high``/``urgent`` inbox memo to #den delivered through
   the HTTP handler's record wakes the live seat (one envelope) or boots the
   offline seat. Other projects, other modes and low/normal priorities stay
   async by design.
3. Sweeper: unread #den INBOX-MODE memos batch into ONE turn, oldest first
   across the whole store (cap ``MAX_MEMOS_PER_TURN``); ``dispatch`` memos
   never ride a sweep or a boot digest (they own their creation-time wake).
   Deferrals consume no attempts: busy seat, failed busy probe (F4), failed
   seat probe (F2, never boots on error), Pulse pause phases, draining
   server (F7), DEMO_MODE, unconfigured Den Lead (F5).
4. Durable dedup: the ``den-inbox-wakes.json`` ledger is the authority —
   woken memos are never re-woken across restarts, failures retry on the
   backoff schedule, and permanent failures exhaust after
   ``MAX_WAKE_ATTEMPTS``. The honest guarantee is AT-LEAST-ONCE wake with
   durable dedup: a crash between a delivered turn and its ledger save can
   replay the memo once (F8); exactly-once acceptance is wp-bl9.7's leg.
5. Single-turn serialization: the in-flight guard serializes concurrent
   memos into a single boot AND is held until the ledger outcome is durably
   saved (F3); the pulse-boot digest marks exactly the snapshot it digested.
6. Permission boundaries: the module never bypasses bridge auth (the hook runs
   inside the already-authenticated handler), never boots without the
   established internal ``_boot_den_lead_seat`` precedent, and respects
   ``WOLFEDEN_DISABLE_DEN_INBOX_WAKE``.

Safety rails:
- NEVER runs a real process restart (restart executors are mocked recorders).
- NEVER boots a real seat (``_boot_den_lead_seat`` is a recording fake).
- NEVER touches live ``~/.claude`` or ``~/.wolfepack`` state (temp dir plus
  ``tests/_isolation.py`` sandbox). No HTTP server.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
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
import den_inbox_wake as _den_inbox_wake  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import pulse as _pulse  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

DEN_TID = "harness:den-lead-1"
BOOTED_TID = "harness:den-booted-1"
ALPHA_TID = "harness:alpha-lead-1"

#: Fixed epoch base for deterministic ``now=`` wake calls.
T0 = 1798000000.0


class _DenWakeMixin:
    """Isolated per-test temp dir + hermetic Den Lead seat fakes (no HTTP server).

    Mirrors ``tests/test_pulse_autoresume_retro.py::_RetroMixin``'s patch set:
    the Den Lead boot and bridge delivery are recording fakes, the session list
    is a plain list, and the wake ledger lives in the temp dir.
    """

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="wpbl913-denwake-")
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
        self.ledger_path = self.tmp / "den-inbox-wakes.json"

        self.fake_sessions: list[dict] = []
        self.deliver_calls: list[tuple[str, str]] = []
        self.deliver_result = (True, "")
        self.boot_calls: list[str] = []
        self.boot_result = (202, {"ok": True, "id": BOOTED_TID})
        self.boot_effect = None
        self.busy_tids: set[str] = set()
        self.pulse_phase = ""
        self.restart_calls: list[dict] = []

        for var in (
            "WOLFEDEN_DISABLE_DEN_INBOX_WAKE",
            "WOLFEPACK_DEN_INBOX_WAKE_PATH",
            "WOLFEPACK_PENDING_RESTART_RESUME_PATH",
        ):
            os.environ.pop(var, None)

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

        def _fake_deliver_bridge(tid, envelope, is_bridge_reply=False):
            self.deliver_calls.append((str(tid), str(envelope)))
            return self.deliver_result

        def _fake_boot_den(dl, *, prompt_text="", payload=None):
            self.boot_calls.append(str(prompt_text or ""))
            if self.boot_effect is not None:
                self.boot_effect()
            status, body = self.boot_result
            if int(status or 0) == 202:
                # Mirror the real _boot_den_lead_seat contract: the config is
                # re-pointed at the fresh seat and the seat is live.
                new_tid = str((body or {}).get("id") or "").strip()
                if new_tid:
                    try:
                        _projects.update_den_lead({"thread_id": new_tid})
                    except Exception:
                        pass
                    self.fake_sessions.append(self._live_session(new_tid))
            return int(status or 0), dict(body or {})

        pulse_stub = SimpleNamespace(
            get_status=lambda include_active_count=False: {"phase": self.pulse_phase}
        )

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
            mock.patch.object(_server, "_is_session_busy", side_effect=lambda tid, *a, **kw: str(tid or "") in self.busy_tids),
            mock.patch.object(_server, "_get_pulse_service", side_effect=lambda: pulse_stub),
            mock.patch.object(_den_inbox_wake, "LEDGER_PATH", self.ledger_path),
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
        _den_inbox_wake._WAKE_IN_FLIGHT["active"] = False

    def tearDown(self) -> None:
        _restart_drain.reset_drain_state()
        _server._reset_pulse_state()
        _server._RESTART_IN_PROGRESS = False
        if _server._RESTART_LOCK.locked():
            try:
                _server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        _den_inbox_wake._WAKE_IN_FLIGHT["active"] = False
        for var in (
            "WOLFEDEN_DISABLE_DEN_INBOX_WAKE",
            "WOLFEPACK_DEN_INBOX_WAKE_PATH",
        ):
            os.environ.pop(var, None)
        for p in reversed(self._patches):
            p.stop()
        reset_server_caches()
        self._tmp.cleanup()
        super().tearDown()

    # --- Seeding helpers ----------------------------------------------------

    def _live_session(self, tid: str, status: str = "idle") -> dict:
        return {
            "id": tid,
            "status": status,
            "source": "harness",
            "cwd": str(self.repo_dir),
            "alias_ids": [],
        }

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
                "updated_at": "2026-12-25T02:00:00Z",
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

    def _make_memo(self, *, priority: str = "high", subject: str = "memo", body: str = "body",
                   to_project: dict | None = None) -> dict:
        """Create one real inbox memo through the bridge (same call the HTTP handler makes)."""
        proj = to_project if to_project is not None else _bridge.build_den_virtual_project()
        return _bridge.create_bridge_message(
            proj,
            {"subject": subject, "body": body, "priority": priority, "kind": "request"},
            mode="inbox",
            from_project_id="wolfepack",
            from_project_name="WolfPack",
            from_alpha_handle="atlas",
            from_thread_id=ALPHA_TID,
            alphas=_council.list_alphas(),
        )

    def _write_manifest(self, threads: list[dict]) -> None:
        self.resume_path.write_text(json.dumps({
            "version": 1,
            "source": "pulse",
            "pulse_window": "2026-12-25T02:00:00Z",
            "drift_commits": 0,
            "auto_resume_consumed": False,
            "auto_resume_woken_ids": [],
            "auto_resume_retry_count": 0,
            "auto_resume_threads": threads,
        }, indent=2) + "\n", encoding="utf-8")

    def _den_manifest_entry(self, tid: str = DEN_TID) -> dict:
        return {
            "project_id": "den",
            "project_slug": "den",
            "project_name": "Den Lead",
            "lead_thread_id": tid,
            "lead_alpha_handle": "wolfe",
            "active_run_ids": [],
            "role": "den_lead",
        }

    def _read_ledger(self) -> dict:
        try:
            return json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return {"version": 1, "entries": {}}

    @staticmethod
    def _raw_memo(bridge_id: str, *, mode: str = "inbox", priority: str = "normal",
                  subject: str = "s") -> dict:
        """One raw inbox-store record (no bridge write path) for seeding."""
        return {
            "id": bridge_id, "mode": mode, "status": "unread", "priority": priority,
            "kind": "fyi", "subject": subject, "body": "body %s" % bridge_id,
            "from_project_id": "p", "from_project_name": "P",
            "to_project_id": "den", "created_at": "2026-12-25T02:00:00Z",
        }

    @staticmethod
    def _bare_rec(bridge_id: str = "brg_bare1", **overrides) -> dict:
        rec = {
            "id": bridge_id,
            "mode": "inbox",
            "to_project_id": _bridge.DEN_PROJECT_ID,
            "priority": "high",
            "kind": "fyi",
            "subject": "bare",
            "body": "bare body",
            "from_project_id": "p",
            "from_project_name": "P",
        }
        rec.update(overrides)
        return rec


# =============================================================================
# 1. Incident reproduction (brg_e498f76092) + Pulse boot resume
# =============================================================================


class TestPulseBootResumeDenLead(_DenWakeMixin, unittest.TestCase):

    def test_incident_reproduction_pulse_restart_then_morning_memo(self):
        """brg_e498f76092 end to end: 2:00 Pulse restart with an offline Den Lead,
        a pre-restart unread memo, then a 2:01 high memo. Before wp-bl9.13 the
        memo sat unread until a human nudge at 3 AM."""
        self._seed_den_lead()
        # One unread memo predating the restart (rides the boot digest).
        pre_memo = self._make_memo(priority="high", subject="pre-restart handoff", body="overnight context")
        self._write_manifest([self._den_manifest_entry()])

        wake_calls: list[dict] = []

        def fake_wake(entry, manifest):
            wake_calls.append(entry)
            return True

        result = _pulse.run_boot_auto_resume(_server, wake_lead_fn=fake_wake)

        # The offline seat was booted with the resume message + digest.
        self.assertEqual(len(self.boot_calls), 1)
        self.assertIn("[Pulse Auto-Resume", self.boot_calls[0])
        self.assertIn(pre_memo["id"], self.boot_calls[0])
        self.assertEqual(result["woken"], [DEN_TID])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["rolled_back"], False)
        self.assertEqual(wake_calls, [])  # the queue wake was not needed

        # The pre-restart memo is ledgered exactly once (source: pulse_boot).
        ledger = self._read_ledger()
        self.assertEqual(ledger["entries"][pre_memo["id"]]["state"], "woken")
        self.assertEqual(ledger["entries"][pre_memo["id"]]["source"], "pulse_boot")

        # The 2:01 memo arrives after the seat is back: one delivery, no boot.
        post_memo = self._make_memo(priority="high", subject="2:01 AM memo", body="urgent overnight item")
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, post_memo, now=T0)
        self.assertTrue(report["attempted"])
        self.assertEqual(report["state"], "woken")
        self.assertEqual(report["thread_id"], BOOTED_TID)
        self.assertEqual(len(self.boot_calls), 1)  # no second boot
        self.assertEqual(len(self.deliver_calls), 1)  # exactly one turn
        self.assertEqual(self.deliver_calls[0][0], BOOTED_TID)
        self.assertIn(post_memo["id"], self.deliver_calls[0][1])

        # A duplicate attempt and a later sweep both stay quiet: no duplicate turns.
        again = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, post_memo, now=T0 + 3600)
        self.assertFalse(again["attempted"])
        self.assertEqual(again["reason"], "already_woken")
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 7200)
        self.assertTrue(sweep["ran"])
        self.assertEqual(sweep["reason"], "all_ledgered")
        self.assertEqual(len(self.deliver_calls), 1)
        self.assertEqual(len(self.boot_calls), 1)

    def test_pulse_boot_live_den_seat_uses_normal_queue_wake(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        self._write_manifest([self._den_manifest_entry()])

        wake_calls: list[dict] = []

        def fake_wake(entry, manifest):
            wake_calls.append(entry)
            return True

        result = _pulse.run_boot_auto_resume(_server, wake_lead_fn=fake_wake)
        self.assertEqual(self.boot_calls, [])  # a live seat is never re-booted
        self.assertEqual(len(wake_calls), 1)
        self.assertEqual(result["woken"], [DEN_TID])
        self.assertEqual(result["errors"], [])

    def test_non_den_manifest_entries_unaffected_by_boot_fallback(self):
        self._seed_den_lead()
        entry = {
            "project_id": "wolfepack",
            "project_slug": "wolfepack",
            "project_name": "WolfPack",
            "lead_thread_id": ALPHA_TID,
            "lead_alpha_handle": "atlas",
            "active_run_ids": [],
            "role": "lead",
        }
        self._write_manifest([entry])
        wake_calls: list[str] = []

        def fake_wake(e, m):
            wake_calls.append(e["lead_thread_id"])
            return True

        result = _pulse.run_boot_auto_resume(_server, wake_lead_fn=fake_wake)
        self.assertEqual(wake_calls, [ALPHA_TID])
        self.assertEqual(result["woken"], [ALPHA_TID])
        self.assertEqual(self.boot_calls, [])

    def test_boot_digest_marks_exactly_the_snapshot_it_digested(self):
        """A memo created mid-boot stays un-ledgered for the sweeper instead of
        being silently marked woken without appearing in the digest."""
        self._seed_den_lead()
        pre_memo = self._make_memo(priority="normal", subject="pre", body="x")
        gate = threading.Event()
        started = threading.Event()

        def mid_boot():
            started.set()
            gate.wait(5.0)

        self.boot_effect = mid_boot
        results: dict = {}

        def run_boot():
            results["boot"] = _den_inbox_wake.resume_den_lead_seat_if_offline(
                _server, self._den_manifest_entry(), {"source": "pulse", "pulse_window": "w1"},
            )

        thread = threading.Thread(target=run_boot, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5.0))
        # Created while the boot is in flight: NOT in the digest snapshot.
        late_memo = self._make_memo(priority="normal", subject="late", body="y")
        gate.set()
        thread.join(5.0)
        self.assertTrue(results["boot"])
        entries = self._read_ledger()["entries"]
        self.assertEqual(entries[pre_memo["id"]]["state"], "woken")
        self.assertNotIn(late_memo["id"], entries)
        self.assertIn(pre_memo["id"], self.boot_calls[0])
        self.assertNotIn(late_memo["id"], self.boot_calls[0])
        # The sweeper delivers the late memo to the now-live seat.
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertEqual(sweep["woken"], [late_memo["id"]])
        self.assertEqual(len(self.deliver_calls), 1)

    def test_boot_digest_skips_dispatch_mode_memos(self):
        """F1: a dispatch memo already rode its own creation-time live wake;
        the boot digest and its ledger marking must ignore it."""
        self._seed_den_lead()  # offline
        self._seed_inbox("den", [
            self._raw_memo("brg_in01", mode="inbox", priority="urgent", subject="inbox one"),
            self._raw_memo("brg_disp01", mode="dispatch", priority="urgent", subject="dispatched"),
        ])
        resumed = _den_inbox_wake.resume_den_lead_seat_if_offline(
            _server, self._den_manifest_entry(), {"source": "pulse", "pulse_window": "w1"},
        )
        self.assertTrue(resumed)
        self.assertEqual(len(self.boot_calls), 1)
        self.assertIn("brg_in01", self.boot_calls[0])
        self.assertNotIn("brg_disp01", self.boot_calls[0])
        entries = self._read_ledger()["entries"]
        self.assertEqual(entries["brg_in01"]["state"], "woken")
        self.assertEqual(entries["brg_in01"]["source"], "pulse_boot")
        self.assertNotIn("brg_disp01", entries)

    def test_boot_digest_carries_oldest_memos_when_backlog_exceeds_cap(self):
        """F6: with a backlog past the digest cap the OLDEST memos lead the
        boot digest and the ledger marking; the overflow rides the sweeper."""
        self._seed_den_lead()  # offline
        ids = ["brg_old%02d" % i for i in range(13)]
        self._seed_inbox("den", [self._raw_memo(bid) for bid in ids])
        resumed = _den_inbox_wake.resume_den_lead_seat_if_offline(
            _server, self._den_manifest_entry(), {"source": "pulse", "pulse_window": "w1"},
        )
        self.assertTrue(resumed)
        digest = self.boot_calls[0]
        for bid in ids[:10]:
            self.assertIn(bid, digest)
        for bid in ids[10:]:
            self.assertNotIn(bid, digest)
        entries = self._read_ledger()["entries"]
        for bid in ids[:10]:
            self.assertEqual(entries[bid]["state"], "woken")
            self.assertEqual(entries[bid]["source"], "pulse_boot")
        for bid in ids[10:]:
            self.assertNotIn(bid, entries)
        # The seat is live now: the sweeper drains the overflow oldest-first.
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertEqual(sweep["woken"], ids[10:])
        self.assertEqual(len(self.deliver_calls), 1)
        self.assertIn(ids[10], self.deliver_calls[0][1])


# =============================================================================
# 2. Immediate wake (high/urgent inbox memos to #den)
# =============================================================================


class TestImmediateWake(_DenWakeMixin, unittest.TestCase):

    def test_high_priority_den_memo_wakes_live_seat_once(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        memo = self._make_memo(priority="urgent", subject="deploy blocker", body="prod is down")

        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertTrue(report["attempted"])
        self.assertEqual(report["reason"], "")
        self.assertEqual(report["state"], "woken")
        self.assertEqual(report["thread_id"], DEN_TID)
        self.assertEqual(len(self.deliver_calls), 1)
        self.assertEqual(self.deliver_calls[0][0], DEN_TID)
        self.assertIn(memo["id"], self.deliver_calls[0][1])
        self.assertIn("[Cross-Project Bridge Inbox | #den]", self.deliver_calls[0][1])
        self.assertEqual(self.boot_calls, [])

        entries = self._read_ledger()["entries"]
        self.assertEqual(entries[memo["id"]]["state"], "woken")
        self.assertEqual(entries[memo["id"]]["source"], "immediate")
        self.assertEqual(entries[memo["id"]]["seat_tid"], DEN_TID)

        # Durable dedup: a second attempt (post-restart replay) never re-delivers.
        report2 = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0 + 86400)
        self.assertFalse(report2["attempted"])
        self.assertEqual(report2["reason"], "already_woken")
        self.assertEqual(len(self.deliver_calls), 1)

    def test_urgent_den_memo_boots_offline_seat_with_envelope(self):
        self._seed_den_lead()  # seat offline: no live session
        memo = self._make_memo(priority="urgent", subject="incident", body="needs Den Lead now")

        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertTrue(report["attempted"])
        self.assertEqual(report["state"], "woken")
        self.assertEqual(report["thread_id"], BOOTED_TID)
        self.assertEqual(len(self.boot_calls), 1)
        self.assertIn(memo["id"], self.boot_calls[0])
        self.assertIn("[Cross-Project Bridge Inbox | #den]", self.boot_calls[0])
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self._read_ledger()["entries"][memo["id"]]["seat_tid"], BOOTED_TID)

    def test_low_priority_memo_defers_to_sweeper(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        memo = self._make_memo(priority="normal", subject="fyi", body="no rush")

        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertFalse(report["attempted"])
        self.assertEqual(report["reason"], "priority_deferred_to_sweep")
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})

        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertTrue(sweep["ran"])
        self.assertEqual(sweep["woken"], [memo["id"]])
        self.assertEqual(len(self.deliver_calls), 1)
        self.assertIn(memo["id"], self.deliver_calls[0][1])

    def test_non_den_targets_and_dispatch_mode_never_wake_den(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        other = {"id": "wolfepack", "slug": "wolfepack", "name": "WolfPack"}
        other_memo = self._make_memo(priority="urgent", subject="other project", body="not for den",
                                     to_project=other)
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, other_memo, now=T0)
        self.assertEqual(report["reason"], "not_den_target")

        den_memo = self._make_memo(priority="urgent", subject="den memo", body="x")
        dispatched = dict(den_memo)
        dispatched["mode"] = "dispatch"  # dispatch mode wakes through its own path
        report2 = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, dispatched, now=T0)
        self.assertEqual(report2["reason"], "not_inbox_mode")

        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})

    def test_immediate_hook_defers_when_den_unconfigured(self):
        """F5: with no Den Lead configured the hook stays ledger-clean, so the
        first sweep after configuration wakes the memo."""
        memo = self._make_memo(priority="urgent", subject="nobody home", body="x")
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertFalse(report["attempted"])
        self.assertEqual(report["reason"], "den_unconfigured")
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})

        # Once configured, the sweeper picks the memo up (no stale ledger gate).
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertEqual(sweep["woken"], [memo["id"]])
        self.assertEqual(len(self.deliver_calls), 1)


# =============================================================================
# 3. Concurrency: one boot, never two
# =============================================================================


class TestConcurrentWake(_DenWakeMixin, unittest.TestCase):

    def test_concurrent_memos_produce_a_single_boot(self):
        self._seed_den_lead()  # offline
        gate = threading.Event()
        started = threading.Event()

        def slow_boot():
            started.set()
            gate.wait(5.0)

        self.boot_effect = slow_boot
        memo_a = self._make_memo(priority="urgent", subject="A", body="first")
        results: dict = {}

        def run_a():
            results["a"] = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo_a, now=T0)

        thread = threading.Thread(target=run_a, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5.0))

        memo_b = self._make_memo(priority="high", subject="B", body="second")
        results["b"] = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo_b, now=T0)
        self.assertFalse(results["b"]["attempted"])
        self.assertEqual(results["b"]["reason"], "wake_in_flight")

        gate.set()
        thread.join(5.0)
        self.assertEqual(results["a"]["state"], "woken")
        self.assertEqual(len(self.boot_calls), 1)  # the guard allowed exactly one boot

        # Memo B rides the next sweep into the now-live seat — no second boot.
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 5)
        self.assertEqual(sweep["woken"], [memo_b["id"]])
        self.assertEqual(len(self.boot_calls), 1)
        self.assertEqual(len(self.deliver_calls), 1)
        self.assertIn(memo_b["id"], self.deliver_calls[0][1])

    def test_boot_exception_is_contained_and_resets_in_flight(self):
        self._seed_den_lead()

        def boom():
            raise RuntimeError("launch exploded")

        self.boot_effect = boom
        memo = self._make_memo(priority="high", subject="x", body="y")
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertTrue(report["attempted"])
        self.assertIn("boot_raised", report["reason"])
        self.assertEqual(report["state"], "pending")
        self.assertFalse(_den_inbox_wake._WAKE_IN_FLIGHT["active"])
        self.assertEqual(self._read_ledger()["entries"][memo["id"]]["attempts"], 1)

    def test_in_flight_guard_holds_until_ledger_saved(self):
        """F3: the guard is released only AFTER the outcome is durably saved,
        so a concurrent caller can never slip past a stale ledger read."""
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        memo = self._make_memo(priority="urgent", subject="race", body="x")
        observed: list[bool] = []
        real_save = _den_inbox_wake._save_ledger_unlocked

        def spy_save(ledger, *a, **kw):
            observed.append(bool(_den_inbox_wake._WAKE_IN_FLIGHT["active"]))
            return real_save(ledger, *a, **kw)

        with mock.patch.object(_den_inbox_wake, "_save_ledger_unlocked", side_effect=spy_save):
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
            self.assertEqual(report["state"], "woken")
            memo2 = self._make_memo(priority="normal", subject="sweep race", body="y")
            sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 1)
            self.assertEqual(sweep["woken"], [memo2["id"]])
        # Both ledger saves happened while the guard was still held.
        self.assertEqual(observed, [True, True])
        self.assertFalse(_den_inbox_wake._WAKE_IN_FLIGHT["active"])
        self.assertEqual(len(self.deliver_calls), 2)


# =============================================================================
# 4. Sweeper behaviour
# =============================================================================


class TestSweeper(_DenWakeMixin, unittest.TestCase):

    def test_sweeper_batches_unread_memos_into_one_turn(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        m1 = self._make_memo(priority="normal", subject="one", body="b1")
        m2 = self._make_memo(priority="low", subject="two", body="b2")
        m3 = self._make_memo(priority="normal", subject="three", body="b3")

        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertTrue(sweep["ran"])
        self.assertEqual(sweep["woken"], [m1["id"], m2["id"], m3["id"]])  # oldest first
        self.assertEqual(len(self.deliver_calls), 1)  # ONE turn for all three
        envelope = self.deliver_calls[0][1]
        self.assertIn("Sweep", envelope)
        for m in (m1, m2, m3):
            self.assertIn(m["id"], envelope)
        entries = self._read_ledger()["entries"]
        for m in (m1, m2, m3):
            self.assertEqual(entries[m["id"]]["state"], "woken")
            self.assertEqual(entries[m["id"]]["source"], "sweep")

        sweep2 = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertEqual(sweep2["reason"], "all_ledgered")
        self.assertEqual(len(self.deliver_calls), 1)

    def test_sweeper_batch_cap_defers_overflow(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        messages = []
        ids = []
        for i in range(12):
            bid = "brg_cap%02d" % i
            ids.append(bid)
            messages.append({
                "id": bid, "mode": "inbox", "status": "unread", "priority": "normal",
                "kind": "fyi", "subject": "memo %d" % i, "body": "body %d" % i,
                "from_project_id": "p", "from_project_name": "P",
                "to_project_id": "den", "created_at": "2026-12-25T02:00:00Z",
            })
        self._seed_inbox("den", messages)

        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertEqual(sweep["woken"], ids[:10])
        self.assertEqual(len(self.deliver_calls), 1)
        sweep2 = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertEqual(sweep2["woken"], ids[10:])
        self.assertEqual(len(self.deliver_calls), 2)

    def test_sweeper_ignores_dispatch_mode_memos(self):
        """F1: a dispatch memo owns its creation-time live wake; the sweeper
        must never re-deliver it in a second turn."""
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        self._seed_inbox("den", [
            self._raw_memo("brg_in01", mode="inbox", subject="inbox one"),
            self._raw_memo("brg_disp01", mode="dispatch", priority="urgent", subject="dispatched"),
        ])
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertTrue(sweep["ran"])
        self.assertEqual(sweep["woken"], ["brg_in01"])
        self.assertEqual(len(self.deliver_calls), 1)
        self.assertIn("brg_in01", self.deliver_calls[0][1])
        self.assertNotIn("brg_disp01", self.deliver_calls[0][1])

        # A dispatch-only inbox reports cleanly and never wakes.
        self._seed_inbox("den", [self._raw_memo("brg_disp02", mode="dispatch")])
        sweep2 = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertTrue(sweep2["ran"])
        self.assertEqual(sweep2["reason"], "no_inbox_mode_memos")
        self.assertEqual(len(self.deliver_calls), 1)

    def test_sweeper_reaches_oldest_memos_beyond_the_100_window(self):
        """F6: the read window covers the whole store, so a backlog past the
        old 100-record window still sweeps OLDEST-first — no starvation."""
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        ids = ["brg_big%03d" % i for i in range(120)]
        self._seed_inbox("den", [self._raw_memo(bid) for bid in ids])
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertEqual(sweep["woken"], ids[:10])
        self.assertIn(ids[0], self.deliver_calls[0][1])
        sweep2 = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
        self.assertEqual(sweep2["woken"], ids[10:20])

    def test_sweeper_defers_without_consuming_attempts_when_seat_busy(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        self.busy_tids.add(DEN_TID)
        memo = self._make_memo(priority="high", subject="busy", body="x")

        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertTrue(sweep["ran"])
        self.assertEqual(sweep["reason"], "seat_busy")
        self.assertEqual(sweep["deferred"], [memo["id"]])
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})  # no attempt consumed

        # The immediate path defers the same way.
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertFalse(report["attempted"])
        self.assertEqual(report["reason"], "seat_busy_deferred")
        self.assertEqual(self._read_ledger()["entries"], {})

    def test_sweeper_retries_pending_memo_after_backoff(self):
        self._seed_den_lead()  # offline
        self.boot_result = (500, {"error": "temporarily unavailable"})
        memo = self._make_memo(priority="high", subject="retry me", body="x")
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertEqual(report["state"], "pending")
        self.assertEqual(len(self.boot_calls), 1)

        # Before the backoff elapses the sweeper excludes the memo.
        early = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 10)
        self.assertEqual(early["reason"], "all_ledgered")
        self.assertEqual(len(self.boot_calls), 1)

        # After it: the seat recovered and the memo is woken on retry.
        self.boot_result = (202, {"ok": True, "id": BOOTED_TID})
        late = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 61)
        self.assertEqual(late["woken"], [memo["id"]])
        self.assertEqual(len(self.boot_calls), 2)
        self.assertEqual(self._read_ledger()["entries"][memo["id"]]["state"], "woken")

    def test_sweeper_and_hook_skip_during_pulse_pause_phases(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        rec = self._bare_rec()
        for phase in ("wind_down", "lock_drain", "restarting"):
            self.pulse_phase = phase
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, rec, now=T0)
            self.assertEqual(report["reason"], "pulse_" + phase)
            sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
            self.assertEqual(sweep["reason"], "pulse_" + phase)
            self.assertFalse(_den_inbox_wake.resume_den_lead_seat_if_offline(
                _server, self._den_manifest_entry(), {}))
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])

    def test_sweeper_skips_when_den_unconfigured(self):
        # No den-lead.json: no alpha_handle configured.
        self._seed_inbox("den", [{
            "id": "brg_unconf1", "mode": "inbox", "status": "unread", "priority": "urgent",
            "kind": "fyi", "subject": "s", "body": "b",
            "from_project_id": "p", "from_project_name": "P", "to_project_id": "den",
            "created_at": "2026-12-25T02:00:00Z",
        }])
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
        self.assertFalse(sweep["ran"])
        self.assertEqual(sweep["reason"], "den_unconfigured")
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])

    def test_demo_mode_is_read_only(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        with mock.patch.object(_server, "DEMO_MODE", True):
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, self._bare_rec(), now=T0)
            self.assertEqual(report["reason"], "demo_mode")
            sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0)
            self.assertEqual(sweep["reason"], "demo_mode")
            self.assertFalse(_den_inbox_wake.resume_den_lead_seat_if_offline(
                _server, self._den_manifest_entry(), {}))
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])

    def test_env_kill_switch_disables_all_wake_paths(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        os.environ["WOLFEDEN_DISABLE_DEN_INBOX_WAKE"] = "1"
        try:
            self.assertEqual(
                _den_inbox_wake.maybe_wake_den_inbox_memo(_server, self._bare_rec(), now=T0)["reason"],
                "disabled_by_env",
            )
            self.assertEqual(
                _den_inbox_wake.sweep_den_inbox(_server, now=T0)["reason"],
                "disabled_by_env",
            )
            self.assertFalse(_den_inbox_wake.resume_den_lead_seat_if_offline(
                _server, self._den_manifest_entry(), {}))
        finally:
            os.environ.pop("WOLFEDEN_DISABLE_DEN_INBOX_WAKE", None)
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])

    def test_sweeper_loop_stops_on_loops_stop_event(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        calls: list = []

        def fake_sweep(srv, **kw):
            calls.append(srv)
            return {"ran": True}

        stop = threading.Event()
        with mock.patch.object(_den_inbox_wake, "sweep_den_inbox", side_effect=fake_sweep):
            thread = threading.Thread(
                target=_den_inbox_wake.run_sweeper_loop,
                args=(_server,),
                kwargs={"interval": 0.01, "stop_event": stop},
                daemon=True,
            )
            thread.start()
            deadline = time.monotonic() + 5.0
            while len(calls) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            stop.set()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(calls), 2)


# =============================================================================
# 4b. Wake safety gates: F2 unknown seat, F7 draining, F4 busy-probe failure
# =============================================================================


class TestWakeSafetyGates(_DenWakeMixin, unittest.TestCase):

    def test_seat_resolution_unknown_defers_every_path_never_boots(self):
        """F2: a failing seat probe is ``unknown``, never ``offline`` — no path
        may boot on it, and no ledger attempt is consumed."""
        self._seed_den_lead()
        memo = self._raw_memo("brg_unk01", priority="urgent", subject="probe down")
        self._seed_inbox("den", [memo])
        with mock.patch.object(
            _server, "_find_live_den_lead_seat",
            side_effect=RuntimeError("session store unreachable"),
        ):
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
            self.assertFalse(report["attempted"])
            self.assertEqual(report["reason"], "seat_resolution_unknown")

            sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
            self.assertTrue(sweep["ran"])
            self.assertEqual(sweep["reason"], "seat_resolution_unknown")
            self.assertEqual(sweep["deferred"], ["brg_unk01"])

            self.assertFalse(_den_inbox_wake.resume_den_lead_seat_if_offline(
                _server, self._den_manifest_entry(), {}))
        self.assertEqual(self.boot_calls, [])
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})

    def test_wake_paths_skip_while_draining(self):
        """F7: every wake path stays inert while the server is draining, and
        the drain flag alone (or the restart_drain probe) is enough."""
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        memo = self._raw_memo("brg_drain01", priority="urgent", subject="during drain")
        self._seed_inbox("den", [memo])
        _server._RESTART_IN_PROGRESS = True
        try:
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
            self.assertFalse(report["attempted"])
            self.assertEqual(report["reason"], "draining")

            sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
            self.assertFalse(sweep["ran"])
            self.assertEqual(sweep["reason"], "draining")

            self.assertFalse(_den_inbox_wake.resume_den_lead_seat_if_offline(
                _server, self._den_manifest_entry(), {}))
        finally:
            _server._RESTART_IN_PROGRESS = False
        # The restart_drain probe alone also gates the paths.
        self.assertEqual(
            _den_inbox_wake._server_skip_reason(SimpleNamespace(
                DEMO_MODE=False,
                _RESTART_IN_PROGRESS=False,
                _restart_drain=SimpleNamespace(is_draining=lambda: True),
            )),
            "draining",
        )
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})

    def test_busy_probe_failure_defers_rather_than_risking_a_duplicate_turn(self):
        """F4: a failing busy probe defers the wake (wp-fat.3: a duplicate send
        to a mid-turn seat can double-spawn); no ledger attempt is consumed."""
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        memo = self._raw_memo("brg_busy01", priority="urgent", subject="probe the busy seat")
        self._seed_inbox("den", [memo])
        with mock.patch.object(
            _server, "_is_session_busy",
            side_effect=RuntimeError("busy probe exploded"),
        ):
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
            self.assertFalse(report["attempted"])
            self.assertEqual(report["reason"], "seat_busy_deferred")

            sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 60)
            self.assertTrue(sweep["ran"])
            self.assertEqual(sweep["reason"], "seat_busy")
            self.assertEqual(sweep["deferred"], ["brg_busy01"])
        self.assertEqual(self.deliver_calls, [])
        self.assertEqual(self.boot_calls, [])
        self.assertEqual(self._read_ledger()["entries"], {})


# =============================================================================
# 5. Durable ledger: retries, exhaustion, corruption
# =============================================================================


class TestDurableLedger(_DenWakeMixin, unittest.TestCase):

    def test_repeated_boot_failure_exhausts_after_max_attempts(self):
        self._seed_den_lead()  # offline; boot always fails
        self.boot_result = (500, {"error": "alpha persona not found"})
        memo = self._make_memo(priority="urgent", subject="doomed", body="x")

        ts = T0
        # Backoff schedule: 60 / 120 / 300 / 600 between attempts, exhaust at 5.
        for attempt in range(1, _den_inbox_wake.MAX_WAKE_ATTEMPTS + 1):
            report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=ts)
            self.assertTrue(report["attempted"])
            self.assertEqual(len(self.boot_calls), attempt)
            if attempt >= _den_inbox_wake.MAX_WAKE_ATTEMPTS:
                self.assertEqual(report["state"], "exhausted")
                break
            self.assertEqual(report["state"], "pending")
            # An immediate retry at the same instant is not due yet.
            blocked = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=ts)
            self.assertEqual(blocked["reason"], "retry_scheduled")
            self.assertFalse(blocked["attempted"])
            self.assertEqual(len(self.boot_calls), attempt)
            ts = ts + _den_inbox_wake.RETRY_BACKOFF_SEC[attempt - 1] + 1

        self.assertEqual(len(self.boot_calls), _den_inbox_wake.MAX_WAKE_ATTEMPTS)
        entries = self._read_ledger()["entries"]
        self.assertEqual(entries[memo["id"]]["state"], "exhausted")
        self.assertEqual(entries[memo["id"]]["attempts"], _den_inbox_wake.MAX_WAKE_ATTEMPTS)

        final = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=ts + 999999)
        self.assertFalse(final["attempted"])
        self.assertEqual(final["reason"], "exhausted")
        self.assertEqual(len(self.boot_calls), _den_inbox_wake.MAX_WAKE_ATTEMPTS)

    def test_corrupt_ledger_file_is_replaced(self):
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        self.ledger_path.write_text("{not json!!", encoding="utf-8")
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, self._bare_rec("brg_corr1"), now=T0)
        self.assertEqual(report["state"], "woken")
        entries = self._read_ledger()["entries"]
        self.assertEqual(entries["brg_corr1"]["state"], "woken")

    def test_ledger_survives_simulated_restart(self):
        """The ledger is the dedup authority across a restart: no in-memory
        state, the file on disk decides."""
        self._seed_den_lead()
        self.fake_sessions.append(self._live_session(DEN_TID))
        memo = self._make_memo(priority="urgent", subject="overnight", body="x")
        report = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0)
        self.assertEqual(report["state"], "woken")
        on_disk = self._read_ledger()
        self.assertEqual(on_disk["entries"][memo["id"]]["state"], "woken")

        # Simulated restart: fresh in-flight state, same ledger file.
        _den_inbox_wake._WAKE_IN_FLIGHT["active"] = False
        replay = _den_inbox_wake.maybe_wake_den_inbox_memo(_server, memo, now=T0 + 60)
        self.assertEqual(replay["reason"], "already_woken")
        self.assertEqual(len(self.deliver_calls), 1)
        # The sweeper agrees: the memo is ledgered, not re-delivered.
        sweep = _den_inbox_wake.sweep_den_inbox(_server, now=T0 + 120)
        self.assertEqual(sweep["reason"], "all_ledgered")
        self.assertEqual(len(self.deliver_calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)