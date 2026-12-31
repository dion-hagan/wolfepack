#!/usr/bin/env python3
"""Hermetic regression tests for wp-4y0.73: cooperative quiesce for wolfeden-parent-wake."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import callback_outbox as co  # noqa: E402
import callback_wiring as cw  # noqa: E402
import server as _server  # noqa: E402


EXPECTED_SUMMARY_KEYS = {
    "scopes",
    "released",
    "routed",
    "deferred",
    "held",
    "changed",
    "discarded",
    "discarded_records",
    "targets",
    "delivered",
    "acked",
    "delivery_audit",
}
FIN = "2026-12-30T03:00:00Z"


def _write_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _child(child_id: str, parent_id: str, *, fin: str = FIN, turn_seq: int = 1) -> dict:
    return {
        "child_id": child_id,
        "parent_id": parent_id,
        "parent_session_id": "",
        "project_id": "",
        "turn_seq": turn_seq,
        "finished_at": fin,
        "message": f"done {child_id}",
        "sender": "beta_callback",
        "notify_parent_on_done": True,
        "triggered_by_callback": False,
        "last_turn_sender": "user",
    }


class TestParentWakeQuiesce(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.tmp_dir / "projects"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self._orig_loops_stop = _server._LOOPS_STOP_EVENT.is_set()
        self._orig_shutdown = _server._SHUTDOWN_EVENT.is_set()
        _server._LOOPS_STOP_EVENT.clear()
        _server._SHUTDOWN_EVENT.clear()
        self.addCleanup(self._restore_events)
        self.addCleanup(_server._reset_parent_wake_state)

        self._orig_poll = _server._PARENT_WAKE_POLL_INTERVAL_SECONDS
        _server._PARENT_WAKE_POLL_INTERVAL_SECONDS = 0.01
        self.addCleanup(self._restore_poll)

    def _restore_events(self):
        if self._orig_loops_stop:
            _server._LOOPS_STOP_EVENT.set()
        else:
            _server._LOOPS_STOP_EVENT.clear()
        if self._orig_shutdown:
            _server._SHUTDOWN_EVENT.set()
        else:
            _server._SHUTDOWN_EVENT.clear()

    def _restore_poll(self):
        _server._PARENT_WAKE_POLL_INTERVAL_SECONDS = self._orig_poll

    def _meta_finder(self, run_id: str):
        return (self.runs_dir / f"{run_id}.meta.json", self.runs_dir / f"{run_id}.events.jsonl")

    def _meta_updater(self, meta_path, update, run_id=None, blocking=True):
        path = pathlib.Path(meta_path)
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        data.update(update)
        path.write_text(json.dumps(data), encoding="utf-8")

    def _seed_child_meta(self, run_id: str, **extra):
        data = {
            "run_id": run_id,
            "status": "done",
            "notify_parent_on_done": True,
            "triggered_by_callback": False,
            "last_turn_sender": "user",
        }
        data.update(extra)
        _write_json(self.runs_dir / f"{run_id}.meta.json", data)

    def test_scan_bails_at_entry_when_stopping(self):
        _server._LOOPS_STOP_EVENT.set()
        with mock.patch.object(_server, "_all_runs_dirs", side_effect=AssertionError("should not scan")), \
             mock.patch.object(cw, "drain_child_callbacks", side_effect=AssertionError("should not drain")):
            _server._scan_child_completions_and_drain_once()

    def test_scan_bails_inside_parent_keys_loop_on_shutdown(self):
        drained = []
        with _server._PARENT_WAKE_LOCK:
            _server._PARENT_WAKE_QUEUES["harness:p1"] = [{"msg": "1"}]
            _server._PARENT_WAKE_QUEUES["harness:p2"] = [{"msg": "2"}]
            _server._PARENT_WAKE_QUEUES["harness:p3"] = [{"msg": "3"}]

        def _fake_drain_queue(pid):
            drained.append(pid)
            _server._SHUTDOWN_EVENT.set()

        with mock.patch.object(_server, "_all_runs_dirs", return_value=[]), \
             mock.patch.object(_server._session_ops, "poll_idle_waiters"), \
             mock.patch.object(_server, "_drain_parent_callback_queue", side_effect=_fake_drain_queue), \
             mock.patch.object(cw, "drain_child_callbacks", side_effect=AssertionError("should not call outbox drain")):
            _server._scan_child_completions_and_drain_once()

        self.assertEqual(len(drained), 1)

    def test_watcher_exits_quickly_when_stop_fires_during_runs_dir_scan(self):
        for i in range(6):
            self._seed_child_meta(f"run-{i}", status="running")

        seen_runs = []

        def _fake_reconcile(raw, events_path, canonical_id=None, warm_info=None):
            seen_runs.append(raw["run_id"])
            if len(seen_runs) == 1:
                _server._LOOPS_STOP_EVENT.set()
            return "running"

        with mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server, "_all_runs_dirs", return_value=[self.runs_dir]), \
             mock.patch.object(_server, "_find_harness_files", side_effect=self._meta_finder), \
             mock.patch.object(_server, "_reconcile_harness_status", side_effect=_fake_reconcile), \
             mock.patch.object(cw, "drain_child_callbacks", side_effect=AssertionError("must abort before drain")):
            t = threading.Thread(target=_server._parent_wake_watcher_loop, name="wolfeden-parent-wake", daemon=True)
            t0 = time.monotonic()
            t.start()
            t.join(timeout=0.5)
            elapsed = time.monotonic() - t0

        self.assertFalse(t.is_alive(), "wolfeden-parent-wake stayed alive after stop event")
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(seen_runs), 1)

    def test_watcher_exits_quickly_when_stop_fires_during_drain_and_list_sessions(self):
        parent_id = "harness:alpha-q1"
        child_id = "harness:beta-q1"
        sessions = [{"id": parent_id, "status": "idle", "archived": False}]
        self._seed_child_meta("beta-q1")
        cw.enqueue_child_done(
            _child(child_id, parent_id),
            state_dir=self.state_dir,
            sessions_provider=lambda: sessions,
        )
        for i in range(5):
            _write_json(self.runs_dir / f"sess-{i}.meta.json", {"run_id": f"sess-{i}", "status": "done"})

        enriched = []
        delivered = []

        def _fake_enrich(meta, run_id, events_path=None):
            enriched.append(run_id)
            if len(enriched) == 1:
                _server._LOOPS_STOP_EVENT.set()
            return {"id": f"harness:{run_id}", "run_id": run_id, "status": "done", "source": "harness"}

        def _fake_deliver(target_id, message, *, sender="beta_callback", **kw):
            delivered.append(target_id)
            return True, ""

        with mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server, "_all_runs_dirs", return_value=[self.runs_dir]), \
             mock.patch.object(_server._projects, "_resolve_projects_dir", return_value=self.state_dir), \
             mock.patch.object(_server._projects, "load_projects_state", return_value={"projects": []}), \
             mock.patch.object(_server, "_find_harness_files", side_effect=self._meta_finder), \
             mock.patch.object(_server, "_update_harness_meta_atomic", side_effect=self._meta_updater), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver), \
             mock.patch.object(_server, "_enrich_harness_entry", side_effect=_fake_enrich), \
             mock.patch.object(_server, "_list_claude_sessions", side_effect=AssertionError("must abort before claude scan")), \
             mock.patch.object(_server._agy_store, "list_antigravity_sessions", side_effect=AssertionError("must abort before agy scan")), \
             mock.patch.object(_server, "_HARNESS_ENTRY_CACHE", {}):
            # Force watcher straight into drain_child_callbacks without scanning runs_dir metas twice:
            with mock.patch.object(_server, "_drain_parent_callback_queue"):
                # Remove running flags; meta files have status=done with notify_armed=False so first loop skips them quickly.
                t = threading.Thread(target=_server._parent_wake_watcher_loop, name="wolfeden-parent-wake", daemon=True)
                t0 = time.monotonic()
                t.start()
                t.join(timeout=0.5)
                elapsed = time.monotonic() - t0

        self.assertFalse(t.is_alive(), "wolfeden-parent-wake stayed alive after stop event inside uncached scan")
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(enriched), 1)
        self.assertEqual(delivered, [])

    def test_drain_skips_sessions_provider_when_outbox_missing_or_empty(self):
        sessions_calls = []
        project_calls = []

        def _sessions_prov():
            sessions_calls.append(1)
            return []

        def _proj_prov():
            project_calls.append(1)
            return {"projects": []}

        # Case A: outbox file does not exist
        summary_missing = cw.drain_child_callbacks(
            state_dir=self.state_dir,
            project_provider=_proj_prov,
            sessions_provider=_sessions_prov,
            meta_finder=self._meta_finder,
            meta_updater=self._meta_updater,
        )
        self.assertEqual(set(summary_missing.keys()), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(sessions_calls, [])
        self.assertEqual(project_calls, [])
        self.assertEqual(summary_missing["delivered"], 0)

        # Case B: enqueue and deliver one record so outbox file exists with only acked records
        parent_id = "harness:alpha-e1"
        child_id = "harness:beta-e1"
        sessions = [{"id": parent_id, "status": "idle", "archived": False}]
        self._seed_child_meta("beta-e1")
        cw.enqueue_child_done(
            _child(child_id, parent_id),
            state_dir=self.state_dir,
            sessions_provider=lambda: sessions,
        )
        delivered = []

        def _deliver(target_id, message, *, sender="beta_callback", **kw):
            delivered.append(target_id)
            return True, ""

        summary_live = cw.drain_child_callbacks(
            state_dir=self.state_dir,
            project_provider=lambda: {"projects": []},
            sessions_provider=lambda: (sessions_calls.append(1) or sessions),
            deliver_fn=_deliver,
            meta_finder=self._meta_finder,
            meta_updater=self._meta_updater,
        )
        self.assertEqual(summary_live["delivered"], 1)
        self.assertEqual(summary_live["acked"], 1)
        self.assertEqual(delivered, [parent_id])
        self.assertGreater(len(sessions_calls), 0)

        # Now outbox exists with zero pending records — next drain must skip sessions_provider
        sessions_calls.clear()
        project_calls.clear()
        summary_acked_only = cw.drain_child_callbacks(
            state_dir=self.state_dir,
            project_provider=_proj_prov,
            sessions_provider=_sessions_prov,
            deliver_fn=_deliver,
            meta_finder=self._meta_finder,
            meta_updater=self._meta_updater,
        )
        self.assertEqual(set(summary_acked_only.keys()), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(sessions_calls, [])
        self.assertEqual(project_calls, [])
        self.assertEqual(summary_acked_only["delivered"], 0)

    def test_drain_stop_check_at_entry_and_mid_deliver(self):
        # At entry: never calls sessions_provider
        s = cw.drain_child_callbacks(
            state_dir=self.state_dir,
            sessions_provider=lambda: (_ for _ in ()).throw(AssertionError("must not call")),
            stop_check=lambda: True,
        )
        self.assertTrue(s.get("stopped"))
        self.assertTrue(EXPECTED_SUMMARY_KEYS.issubset(s.keys()))

        # Mid-deliver: second record must not be sent after stop flips
        parent_id = "harness:alpha-md"
        sessions = [{"id": parent_id, "status": "idle", "archived": False}]
        self._seed_child_meta("beta-md1")
        self._seed_child_meta("beta-md2")
        cw.enqueue_child_done(_child("harness:beta-md1", parent_id), state_dir=self.state_dir, sessions_provider=lambda: sessions)
        cw.enqueue_child_done(_child("harness:beta-md2", parent_id), state_dir=self.state_dir, sessions_provider=lambda: sessions)

        stop_flag = [False]
        sent = []

        def _deliver(target_id, message, *, sender="beta_callback", **kw):
            sent.append(message)
            stop_flag[0] = True
            return True, ""

        summary = cw.drain_child_callbacks(
            state_dir=self.state_dir,
            project_provider=lambda: {"projects": []},
            sessions_provider=lambda: sessions,
            deliver_fn=_deliver,
            meta_finder=self._meta_finder,
            meta_updater=self._meta_updater,
            stop_check=lambda: stop_flag[0],
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(summary["delivered"], 1)
        pending = co.CallbackOutbox(cw.outbox_path_for(self.state_dir)).pending()
        self.assertEqual(len(pending), 1)

    def test_aborted_list_sessions_does_not_poison_cache(self):
        sentinel = [{"id": "harness:sentinel-keep", "display_title": "Keep Me", "source": "harness"}]
        sentinel_names = {"harness:sentinel-keep": "Keep Me"}

        with _server._SESSIONS_CACHE_LOCK:
            orig_cache = dict(_server._SESSIONS_CACHE)
        orig_names = dict(_server._SESSION_NAME_MAP)
        orig_aliases = dict(_server._ALIAS_TO_CANONICAL)

        def _restore_caches():
            with _server._SESSIONS_CACHE_LOCK:
                _server._SESSIONS_CACHE.clear()
                _server._SESSIONS_CACHE.update(orig_cache)
            _server._SESSION_NAME_MAP = orig_names
            with _server._ALIAS_MAP_LOCK:
                _server._ALIAS_TO_CANONICAL.clear()
                _server._ALIAS_TO_CANONICAL.update(orig_aliases)

        self.addCleanup(_restore_caches)

        with _server._SESSIONS_CACHE_LOCK:
            _server._SESSIONS_CACHE["data"] = sentinel
            _server._SESSIONS_CACHE["key"] = "old-key"
            _server._SESSIONS_CACHE["ts"] = 0.0
            _server._SESSIONS_CACHE["stale_data"] = None
        _server._SESSION_NAME_MAP = dict(sentinel_names)

        # 1. Uncached scan with stop_check flipping mid-scan returns [] and preserves cache + name map.
        calls = [0]

        def _one_shot_stop():
            calls[0] += 1
            return calls[0] == 2

        with mock.patch.object(_server, "_list_harness_sessions", return_value=[{"id": "harness:partial"}]) as h_mock, \
             mock.patch.object(_server, "_list_claude_sessions", side_effect=AssertionError("must abort")), \
             mock.patch.object(_server._agy_store, "list_antigravity_sessions", side_effect=AssertionError("must abort")):
            res = _server._list_sessions(use_cache=False, stop_check=_one_shot_stop)

        self.assertEqual(res, [])
        self.assertEqual(h_mock.call_count, 0)
        with _server._SESSIONS_CACHE_LOCK:
            self.assertIs(_server._SESSIONS_CACHE["data"], sentinel)
        self.assertEqual(_server._SESSION_NAME_MAP, sentinel_names)

        # 2. Cached slow-path scan with one-shot stop_check firing during _list_sessions_uncached must NOT overwrite _SESSIONS_CACHE.
        stop_state = [False]

        def _fake_uncached(stop_check=None):
            stop_state[0] = True
            self.assertTrue(stop_check())
            stop_state[0] = False  # simulate transient/one-shot flip back to False
            return [{"id": "harness:partial-should-not-cache"}]

        with mock.patch.object(_server, "_list_sessions_uncached", side_effect=_fake_uncached), \
             mock.patch.object(_server, "_store_sessions_cache_if_valid", wraps=_server._store_sessions_cache_if_valid) as store_spy:
            res2 = _server._list_sessions(use_cache=True, stop_check=lambda: stop_state[0])

        self.assertEqual(res2, [])
        self.assertEqual(store_spy.call_count, 0)
        with _server._SESSIONS_CACHE_LOCK:
            self.assertIs(_server._SESSIONS_CACHE["data"], sentinel)
        self.assertEqual(_server._SESSION_NAME_MAP, sentinel_names)


if __name__ == "__main__":
    unittest.main()
