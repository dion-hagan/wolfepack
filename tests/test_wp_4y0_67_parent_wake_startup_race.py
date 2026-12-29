#!/usr/bin/env python3
"""Hermetic regression tests for wp-4y0.67: premature ``[Beta Completed]``
callback race on freshly launched warm Pups/Reviewers.

The incident (4 occurrences in one day: Birch 1.3s, Spruce 1.4s, Quartz 0.8s,
Cedar 2.1s): ``/api/runs/launch`` seeds ``meta.json`` (status running, pid
None, turn_seq 1, notify_armed True) BEFORE the warm worker's CLI process
finishes spawning. The parent-wake watcher (2s poll) scanned that 0.8-2.1s
boot window and ``_reconcile_harness_status`` mis-read it as terminal -- the
bare "done" of the idle-warm branch (worker registered, busy still False) or
the "stopped" of the dead-pid check on the not-yet-spawned pid -- so the
watcher rewrote meta to a terminal status, fired a bogus "[Beta Completed]"
(Duration: 1.4s, Summary: (no output captured)) and stamped
``notified_turn_seq=1`` / ``notify_armed=False``. Half a second later the
warm worker re-stamped status running and ran for minutes -- but the dedup
stamps were already burned, so the REAL completion never woke the parent.

The fix is layered:
1. ``_reconcile_harness_status`` keeps a young warm-context run (dispatch
   stamp within ``_WARM_STARTUP_GRACE_S`` and zero terminal evidence) out of
   every terminal branch.
2. The warm launch branch seeds ``warm: True`` + ``turn_started_at`` markers
   BEFORE the meta hits disk, so the watcher can identify the boot window.
3. ``_maybe_notify_parent_on_child_done`` refuses to fire (or burn stamps)
   while the run's warm worker reports busy.

Sections:
1. Unit: the startup-grace oracle in ``_reconcile_harness_status``.
2. Watcher: ``_scan_child_completions_and_drain_once`` holds the boot window
   silent, fires the REAL completion exactly once, and still heals
   dead/stale runs past the grace (zero regression on ghost healing).
3. Notify defense: ``warm_worker_busy`` defers without burning stamps.
4. Launch: the warm branch seeds the markers; end-to-end production repro.

Every test is hermetic: all WolfeDen/Bridge/Council/Provider state lives in
a ``TemporaryDirectory`` and nothing under ``~/.claude``, ``~/.wolfepack``,
``~/.gemini`` or ``~/.codex`` is read or written.
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

OLD_TS = "2026-12-01T00:00:00.000Z"
# Fixed epoch for deterministic grace-boundary unit tests (no wall-clock race).
FIXED_EPOCH = 1767000000.0

ROUTE = {
    "effective_model": "claude-sonnet",
    "resolved_route": "Anthropic/claude-sonnet",
    "transport": "claude_cli",
    "billing_source": "subscription",
    "billing_label": "Max Plan",
    "fallback_level": 0,
    "warning": "",
    "blocked": False,
    "requires_confirmation": False,
}


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _write_events(runs_dir, run_id, events):
    path = pathlib.Path(runs_dir) / ("%s.events.jsonl" % run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(ev, ensure_ascii=False) for ev in events]
    path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return path


def _iso_from_epoch(epoch_s):
    return datetime.datetime.fromtimestamp(epoch_s, tz=datetime.timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _assistant_event(text, model="claude-sonnet"):
    return {
        "type": "assistant",
        "timestamp": _iso_from_epoch(FIXED_EPOCH),
        "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "message": {
            "id": "msg_test",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }


def _booting_worker_info(sid, target="harness:pup-boot"):
    """A registered warm worker mid-boot: alive, but busy still False
    (send_turn has not flipped it yet). Mirrors _WarmSessionPool.info()."""
    if sid != target:
        return None
    return {"busy": False, "turns": 0, "pid": 4242, "model": "claude-sonnet"}


class _WarmRaceTestBase(unittest.TestCase):
    """Hermetic base mirroring tests/test_async_parent_wake.py's sandbox."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_projects = self.root / "claude-projects"
        self.claude_projects.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.index_path = self.root / "wolfeden-projects.json"
        self.bridge_log = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(
            self.alphas_path,
            {"alphas": [{"handle": "wolfe", "name": "Wolfe", "gender": "he/him",
                         "traits": ["direct"], "model": "claude-opus"}]},
        )

        self.prev_name_map = dict(_server._SESSION_NAME_MAP)
        self.warm_send = mock.Mock(return_value=None)

        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        stack(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        stack(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log))
        stack(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(_server, "PROJECTS_DIR", self.claude_projects))
        stack(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        stack(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        stack(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        stack(mock.patch.object(_server, "DEMO_MODE", False))
        stack(mock.patch.object(_server, "_router_profiles_dirs", return_value=[]))
        stack(mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]))
        stack(mock.patch.object(_server, "_compute_spend_guard", return_value={}))
        stack(mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s))
        stack(mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s))
        stack(mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")))
        stack(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        stack(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        stack(mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None))
        stack(mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}))
        stack(mock.patch.object(_providers, "resolve_execution_route", return_value=dict(ROUTE)))
        # Never the real ~/.claude/projects: only this run's isolated transcript root.
        # No warm worker may ever start a real process from these tests.
        stack(mock.patch.object(_server._WARM_POOL, "send_message", new=self.warm_send))
        stack(mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log),
                "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                "WOLFEDEN_PROJECTS_DIRS": "",
            },
        ))

        self._reset_caches()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()

    def tearDown(self):
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _server._ACTIVE_CLAUDE_PROCS.clear()
        _server._SESSION_NAME_MAP = self.prev_name_map
        self._reset_caches()
        self._stack.close()
        self._tmp.cleanup()

    def _reset_caches(self):
        _server._roots_cache["roots"] = []
        _server._roots_cache["at"] = 0.0
        _server._walk_cache["files"] = []
        _server._walk_cache["at"] = 0.0
        _server._scan_cache.clear()
        _server._harness_snippet_cache.clear()
        with _server._HARNESS_FILE_CACHE_LOCK:
            _server._harness_last_result_cache.clear()
        reset_server_caches()

    # ------------------------------------------------------------------ helpers

    def _iso(self, age_s=0.0):
        return _server._iso(_server._utcnow() - datetime.timedelta(seconds=age_s))

    def _alpha(self, run_id, **extra):
        meta = {
            "run_id": run_id,
            "label": "Wolfe",
            "role": "alpha",
            "model": "claude-opus",
            "transport": "claude_cli",
            "cwd": str(self.repo_dir),
            "status": "done",
            "pid": None,
            "started_at": OLD_TS,
            "updated_at": OLD_TS,
            "finished_at": OLD_TS,
            "session_id": str(uuid.uuid4()),
        }
        meta.update(extra)
        _write_json(self.runs_dir / ("%s.meta.json" % run_id), meta)
        return meta

    def _seed_warm_run(self, run_id, *, parent_id, age_s=0.0, warm=True, pid=None,
                       status="running", role="beta", label=None, events=(),
                       write_events=True, **extra):
        """A meta.json exactly as the warm launch branch seeds it (post-fix):
        status running, pid None, warm + turn_started_at markers, turn_seq 1,
        notify_armed True, and an empty events file (the CLI has not emitted
        anything yet)."""
        stamp = self._iso(age_s)
        meta = {
            "run_id": run_id,
            "label": label or "Pup: fix the boot race",
            "role": role,
            "model": "claude-sonnet",
            "requested_model": "claude-sonnet",
            "resolved_model": "Anthropic/claude-sonnet",
            "transport": "claude_cli",
            "billing_source": "subscription",
            "billing_label": "Max Plan",
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "effort": "high",
            "status": status,
            "pid": pid,
            "started_at": stamp,
            "updated_at": stamp,
            "turn_started_at": stamp,
            "finished_at": None,
            "exit_code": None,
            "duration_s": None,
            "session_id": str(uuid.uuid4()),
            "parent_id": parent_id,
            "usage": None,
            "notify_parent_on_done": None,
            "turn_seq": 1,
            "notify_armed": True,
            "last_turn_sender": "user",
            "triggered_by_callback": False,
            "notified_turn_seq": None,
            "last_notified_finished_at": None,
        }
        if warm:
            meta["warm"] = True
        meta.update(extra)
        _write_json(self.runs_dir / ("%s.meta.json" % run_id), meta)
        if write_events:
            _write_events(self.runs_dir, run_id, list(events))
        return meta

    def _finish_warm_run(self, run_id, *, summary="Shipped the warm-pool fix; all tests green.",
                         duration_s=845.2, status="done"):
        """What the warm worker's reader loop writes when the turn REALLY ends:
        a result event + terminal meta with usage and duration."""
        fin = self._iso(0.0)
        meta_path = self.runs_dir / ("%s.meta.json" % run_id)
        meta = _read_json(meta_path)
        meta.update({
            "status": status,
            "finished_at": fin,
            "updated_at": fin,
            "duration_s": duration_s,
            "usage": {
                "usage": {"input_tokens": 120, "output_tokens": 800},
                "total_cost_usd": 0.42,
                "num_turns": 3,
                "duration_ms": int(duration_s * 1000),
                "is_error": False,
                "subtype": "success",
            },
        })
        _write_json(meta_path, meta)
        _write_events(self.runs_dir, run_id, [
            {"type": "harness_user", "timestamp": self._iso(900.0), "sender": "user",
             "text": "Fix the boot race."},
            _assistant_event(summary),
            {"type": "result", "subtype": "success", "is_error": False,
             "duration_ms": int(duration_s * 1000), "num_turns": 3,
             "usage": {"input_tokens": 120, "output_tokens": 800}},
        ])
        with _server._HARNESS_FILE_CACHE_LOCK:
            _server._harness_last_result_cache.clear()
        return meta

    def _messages(self):
        """Every callback body handed to the (mocked) warm pool, in call order."""
        out = []
        for call in self.warm_send.call_args_list:
            if "prompt_text" in call.kwargs:
                out.append(call.kwargs["prompt_text"])
            elif len(call.args) >= 5:
                out.append(call.args[4])
            else:
                out.append(str(call.args))
        return out

    def _completed_callbacks(self):
        return [m for m in self._messages() if "[Beta Completed]" in m]


class TestReconcileStartupGrace(_WarmRaceTestBase):
    """Section 1: the _reconcile_harness_status oracle holds the boot window."""

    def _meta(self, run_id="pup-unit", age_s=0.0, warm=True, **extra):
        stamp = _iso_from_epoch(FIXED_EPOCH - age_s)
        meta = {
            "run_id": run_id,
            "status": "running",
            "pid": None,
            "started_at": stamp,
            "updated_at": stamp,
            "turn_started_at": stamp,
            "finished_at": None,
            "exit_code": None,
            "usage": None,
        }
        if warm:
            meta["warm"] = True
        meta.update(extra)
        return meta

    def test_fresh_warm_seed_without_registered_worker_stays_running(self):
        # Window A of the race: meta seeded, warm worker not registered yet.
        self.assertEqual(
            _server._reconcile_harness_status(self._meta(), None, now_ts=FIXED_EPOCH + 1.0),
            "running",
        )

    def test_fresh_warm_seed_with_idle_registered_worker_stays_running(self):
        # Window B of the race: worker registered, busy still False pre-send_turn.
        info = _booting_worker_info("harness:pup-unit", "harness:pup-unit")
        self.assertIsNotNone(info, "the booting-worker fixture must match the run id")
        self.assertEqual(
            _server._reconcile_harness_status(
                self._meta(), None, warm_info=info,
                now_ts=FIXED_EPOCH + 1.4,
            ),
            "running",
        )

    def test_busy_worker_passthrough_still_running(self):
        self.assertEqual(
            _server._reconcile_harness_status(
                self._meta(), None,
                warm_info={"busy": True, "turns": 1, "pid": 4242, "model": "claude-sonnet"},
                now_ts=FIXED_EPOCH + 1.0,
            ),
            "running",
        )

    def test_open_turn_without_result_stays_running_during_grace(self):
        # send_turn appended the harness_user line; the turn is in flight.
        ev_path = _write_events(self.runs_dir, "pup-unit", [
            {"type": "harness_user", "timestamp": _iso_from_epoch(FIXED_EPOCH),
             "sender": "user", "text": "do the task"},
        ])
        self.assertEqual(
            _server._reconcile_harness_status(
                self._meta(), ev_path, now_ts=FIXED_EPOCH + 2.0,
            ),
            "running",
        )

    def test_grace_boundary_is_exclusive_at_the_configured_window(self):
        dispatch = self._meta()
        within = FIXED_EPOCH + _server._WARM_STARTUP_GRACE_S - 0.1
        at_and_past = FIXED_EPOCH + _server._WARM_STARTUP_GRACE_S
        self.assertEqual(
            _server._reconcile_harness_status(dispatch, None, now_ts=within), "running")
        # Past the grace the legacy passes take over untouched: no pid -> stopped.
        self.assertEqual(
            _server._reconcile_harness_status(dispatch, None, now_ts=at_and_past), "stopped")
        # ... and an idle registered worker heals to done, as before.
        self.assertEqual(
            _server._reconcile_harness_status(
                dispatch, None,
                warm_info=_booting_worker_info("harness:pup-unit", "harness:pup-unit"),
                now_ts=at_and_past),
            "done",
        )

    def test_terminal_evidence_beats_the_grace(self):
        ev_path = _write_events(self.runs_dir, "pup-unit", [
            {"type": "result", "subtype": "success", "is_error": False},
        ])
        # A real result event ends the grace immediately (idle warm worker).
        self.assertEqual(
            _server._reconcile_harness_status(
                self._meta(), ev_path,
                warm_info=_booting_worker_info("harness:pup-unit", "harness:pup-unit"),
                now_ts=FIXED_EPOCH + 1.0),
            "done",
        )
        # Terminal usage in meta likewise outranks the grace.
        self.assertEqual(
            _server._reconcile_harness_status(
                self._meta(usage={"usage": {}, "total_cost_usd": 0.01,
                                  "subtype": "success", "is_error": False}),
                None, now_ts=FIXED_EPOCH + 1.0),
            "done",
        )
        # An exit code likewise.
        self.assertEqual(
            _server._reconcile_harness_status(
                self._meta(exit_code=0), None, now_ts=FIXED_EPOCH + 1.0),
            "done",
        )

    def test_non_warm_bare_ghost_is_unchanged(self):
        # No warm context -> the legacy dead-pid healing still fires instantly.
        meta = self._meta(warm=False)
        self.assertEqual(
            _server._reconcile_harness_status(meta, None, now_ts=FIXED_EPOCH + 1.0),
            "stopped",
        )

    def test_stale_warm_run_heals_past_the_grace(self):
        stale = self._meta(age_s=120.0)
        self.assertEqual(
            _server._reconcile_harness_status(stale, None, now_ts=FIXED_EPOCH + 1.0),
            "stopped",
        )


class TestWatcherHoldsBootWindow(_WarmRaceTestBase):
    """Section 2: the 2s watcher scan must not touch a booting warm run."""

    def test_scan_never_heals_or_notifies_freshly_seeded_warm_run(self):
        self._alpha("alpha-boot")
        self._seed_warm_run("pup-boot", parent_id="harness:alpha-boot")

        for _ in range(3):  # several 2s polls inside the 0.8-2.1s boot window
            _server._scan_child_completions_and_drain_once()

        meta = _read_json(self.runs_dir / "pup-boot.meta.json")
        self.assertEqual(meta["status"], "running")
        self.assertIsNone(meta["finished_at"])
        self.assertIsNone(meta["notified_turn_seq"])
        self.assertTrue(meta["notify_armed"], "the real completion must still be able to wake")
        self.assertEqual(self.warm_send.call_count, 0)
        self.assertEqual(self._completed_callbacks(), [])
        # The watcher tracked it as observed-running (ghost-heal readiness).
        self.assertIn("pup-boot", _server._OBSERVED_RUNNING_CHILDREN)

    def test_scan_holds_running_while_registered_worker_is_booting_idle(self):
        self._alpha("alpha-boot2")
        self._seed_warm_run("pup-boot2", parent_id="harness:alpha-boot2")

        with mock.patch.object(_server._WARM_POOL, "info",
                               side_effect=lambda sid: _booting_worker_info(sid, "harness:pup-boot2")):
            for _ in range(3):
                _server._scan_child_completions_and_drain_once()

        meta = _read_json(self.runs_dir / "pup-boot2.meta.json")
        self.assertEqual(meta["status"], "running")
        self.assertIsNone(meta["notified_turn_seq"])
        self.assertTrue(meta["notify_armed"])
        self.assertEqual(self._completed_callbacks(), [])

    def test_real_completion_wakes_parent_exactly_once_after_boot(self):
        self._alpha("alpha-real")
        run_id = "pup-real"
        self._seed_warm_run(run_id, parent_id="harness:alpha-real")

        # Boot window: scans stay silent, no stamps burned.
        _server._scan_child_completions_and_drain_once()
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self._completed_callbacks(), [])

        # The turn REALLY finishes minutes later (worker writes its result).
        self._finish_warm_run(run_id)
        _server._scan_child_completions_and_drain_once()

        self.assertEqual(len(self._completed_callbacks()), 1, "exactly one real callback")
        text = self._completed_callbacks()[-1]
        self.assertIn("- Status: done", text)
        self.assertIn("Shipped the warm-pool fix", text)
        self.assertNotIn("(no output captured)", text)
        self.assertIn("- Duration:", text)
        meta = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertFalse(meta["notify_armed"])
        self.assertEqual(meta["status"], "done")

        # Repeats dedup: no second callback ever.
        _server._scan_child_completions_and_drain_once()
        _server._maybe_notify_parent_on_child_done(run_id, observed_running=True)
        self.assertEqual(len(self._completed_callbacks()), 1)

    def test_dead_warm_run_past_grace_still_heals_and_notifies(self):
        self._alpha("alpha-dead")
        self._seed_warm_run("pup-dead", parent_id="harness:alpha-dead", age_s=120.0)

        _server._scan_child_completions_and_drain_once()

        meta = _read_json(self.runs_dir / "pup-dead.meta.json")
        self.assertEqual(meta["status"], "stopped")
        self.assertTrue(meta["finished_at"])
        self.assertEqual(len(self._completed_callbacks()), 1)
        self.assertIn("[Beta Completed]", self._completed_callbacks()[-1])

    def test_warm_run_with_dead_stamped_pid_heals_past_grace(self):
        self._alpha("alpha-deadpid")
        self._seed_warm_run("pup-deadpid", parent_id="harness:alpha-deadpid",
                            age_s=120.0, pid=424242)
        with mock.patch.object(_server, "_pid_alive", lambda pid: False):
            _server._scan_child_completions_and_drain_once()
        meta = _read_json(self.runs_dir / "pup-deadpid.meta.json")
        self.assertEqual(meta["status"], "stopped")
        self.assertEqual(len(self._completed_callbacks()), 1)

    def test_fresh_warm_run_with_live_pid_is_not_touched(self):
        # A young warm run whose pid is genuinely alive stays running even
        # without the grace guard (pre-existing liveness pass).
        self._alpha("alpha-live")
        self._seed_warm_run("pup-live", parent_id="harness:alpha-live", pid=4242)
        with mock.patch.object(_server, "_pid_alive", lambda pid: True):
            _server._scan_child_completions_and_drain_once()
        meta = _read_json(self.runs_dir / "pup-live.meta.json")
        self.assertEqual(meta["status"], "running")
        self.assertEqual(self._completed_callbacks(), [])


class TestNotifyWarmBusyDefense(_WarmRaceTestBase):
    """Section 3: _maybe_notify_parent_on_child_done never burns a live turn."""

    def test_notify_defers_while_warm_worker_busy_without_burning_stamps(self):
        self._alpha("alpha-notify")
        # A stale terminal meta line (e.g. an older heal) while the worker
        # is mid-turn RIGHT NOW.
        self._seed_warm_run("pup-notify", parent_id="harness:alpha-notify",
                            status="done", finished_at=self._iso(5.0))

        with mock.patch.object(_server._WARM_POOL, "info",
                               side_effect=lambda sid: (
                                   {"busy": True, "turns": 1, "pid": 4242, "model": "claude-sonnet"}
                                   if sid == "harness:pup-notify" else None)):
            result = _server._maybe_notify_parent_on_child_done("pup-notify")
        self.assertFalse(result["notified"])
        self.assertEqual(result["reason"], "warm_worker_busy")
        self.assertEqual(self.warm_send.call_count, 0)

        meta = _read_json(self.runs_dir / "pup-notify.meta.json")
        self.assertIsNone(meta["notified_turn_seq"], "the turn stamp must NOT be burned")
        self.assertTrue(meta["notify_armed"], "the wake must stay armed for the real end")

        # The worker idles for real: the next attempt fires and stamps once.
        with mock.patch.object(_server._WARM_POOL, "info",
                               side_effect=lambda sid: (
                                   {"busy": False, "turns": 1, "pid": 4242, "model": "claude-sonnet"}
                                   if sid == "harness:pup-notify" else None)):
            result2 = _server._maybe_notify_parent_on_child_done("pup-notify")
        self.assertTrue(result2["notified"], result2)
        self.assertEqual(len(self._completed_callbacks()), 1)
        meta = _read_json(self.runs_dir / "pup-notify.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertFalse(meta["notify_armed"])

    def test_cold_terminal_run_is_unaffected_by_the_defense(self):
        self._alpha("alpha-cold")
        self._seed_warm_run("pup-cold", parent_id="harness:alpha-cold",
                            status="done", finished_at=self._iso(5.0), warm=False)
        # No pool worker exists for a cold run: info() is None, defense no-ops.
        result = _server._maybe_notify_parent_on_child_done("pup-cold")
        self.assertTrue(result["notified"], result)
        self.assertEqual(len(self._completed_callbacks()), 1)


class TestWarmLaunchSeeding(_WarmRaceTestBase):
    """Section 4: the launch branch seeds the markers; end-to-end repro."""

    def _launch_beta(self, run_parent):
        with mock.patch.object(_server, "_find_claude_exe",
                               return_value="C:/fake/bin/claude.exe"):
            status, resp = _server._execute_launch({
                "model": "claude-sonnet",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "effort": "",
                "prompt": "Fix the parent-wake startup race",
                "label": "Pup boot race",
                "tier": "beta",
                "parent_id": run_parent,
            })
        self.assertEqual(status, 202, resp)
        return resp

    def test_warm_launch_seeds_startup_markers(self):
        self._alpha("alpha-seed")
        resp = self._launch_beta("harness:alpha-seed")
        run_id = resp["run_id"]
        seeded = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertTrue(seeded.get("warm"), "the warm launch must stamp warm=True in the seed")
        self.assertIn("turn_started_at", seeded)
        age = (_server._utcnow() - _server._parse_ts(seeded["turn_started_at"])).total_seconds()
        self.assertGreaterEqual(age, 0.0)
        self.assertLess(age, _server._WARM_STARTUP_GRACE_S)
        self.assertEqual(seeded["status"], "running")
        self.assertIsNone(seeded["pid"])
        self.assertTrue(seeded["notify_armed"])
        self.assertEqual(seeded["turn_seq"], 1)
        # The warm branch took the pool (mocked send_message recorded the call).
        self.assertEqual(self.warm_send.call_count, 1)

    def test_production_repro_boot_scan_silent_then_real_wake_once(self):
        self._alpha("alpha-repro")
        resp = self._launch_beta("harness:alpha-repro")
        run_id = resp["run_id"]

        # The watcher polls through the whole boot window (worker never
        # registers because send_message is mocked): never a bogus callback,
        # never a burned stamp.
        for _ in range(4):
            _server._scan_child_completions_and_drain_once()
        meta = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertEqual(meta["status"], "running")
        self.assertIsNone(meta["notified_turn_seq"])
        self.assertTrue(meta["notify_armed"])
        self.assertEqual(self._completed_callbacks(), [])

        # Minutes later the warm worker really finishes: ONE real callback.
        self._finish_warm_run(run_id, duration_s=912.7)
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(len(self._completed_callbacks()), 1)
        text = self._completed_callbacks()[-1]
        self.assertIn("- Status: done", text)
        self.assertNotIn("(no output captured)", text)
        meta = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertFalse(meta["notify_armed"])

    def test_cold_launch_seed_carries_no_warm_markers(self):
        # The cold path is untouched: no warm flag, no pre-spawn turn stamp.
        # (_find_claude_exe() is truthy even as a fallback string, so force the
        # cold branch with an explicit falsy patch.)
        self._alpha("alpha-coldseed")
        with mock.patch.object(_server, "_find_claude_exe", return_value=None), \
             mock.patch.object(_server, "_launch_worker",
                               return_value=types.SimpleNamespace(pid=4242)):
            status, resp = _server._execute_launch({
                "model": "claude-sonnet",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "effort": "",
                "prompt": "Cold path check",
                "label": "Pup cold",
                "tier": "beta",
                "parent_id": "harness:alpha-coldseed",
            })
        self.assertEqual(status, 202, resp)
        seeded = _read_json(self.runs_dir / ("%s.meta.json" % resp["run_id"]))
        self.assertNotIn("warm", seeded)
        self.assertNotIn("turn_started_at", seeded)
        self.assertEqual(seeded["pid"], 4242)


if __name__ == "__main__":
    unittest.main()