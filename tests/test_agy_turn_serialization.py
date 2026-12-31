"""Hermetic regression tests for agy_cli turn serialization and burst bridge-reply coalescing (wp-4y0.71).

Part A exercises ``agy_turn_queue`` as a pure stdlib module: key normalization,
exclusive multi-key acquisition, stale-release immunity, FIFO ordering,
thread-name prefix, deferred conversation-id resolution, error/untransferred
release, collision-free bridge-reply callback items, and coalescing decisions.

Part B drives the real ``server._spawn_agy_turn_serialized`` +
``server._spawn_agy_run_thread`` with a gate-blocking fake ``agy`` subprocess:
proves ``max_concurrent_procs == 1`` across 5 concurrent turns, strict FIFO
completion, conversation-id refresh when Turn 2 wakes after Turn 1 establishes
``agy_conversation_id``, crash/EOF lock release, cross-session shared
conversation serialization, strict ``_is_session_busy`` coverage while ticketed,
and dynamic mock interception of ``_server._spawn_agy_run_thread``.

Part C exercises end-to-end burst bridge-reply coalescing through
``server._deliver_bridge_message_to_thread(..., is_bridge_reply=True)`` on an
``agy_cli`` thread both while active and starting from idle.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

os.environ.pop("WOLFEDEN_THREAD_ID", None)

import agy_turn_queue as _atq  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

AGY_CONV_1 = "11111111-2222-3333-4444-555555555555"
AGY_CONV_2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _wait_for(pred, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


def _agy_init_line(conv_id, model="gemini-4-helium"):
    return json.dumps({
        "event": "init",
        "conversation_id": conv_id,
        "init": {"model": model},
    }) + "\n"


def _agy_response_line(conv_id, text):
    return json.dumps({
        "event": "step_update",
        "conversation_id": conv_id,
        "step_update": {
            "step_type": "agent_response",
            "state": "DONE",
            "text_delta": text,
        },
    }) + "\n"


def _agy_result_line(conv_id, text, *, status="SUCCESS", error=""):
    return json.dumps({
        "event": "result",
        "conversation_id": conv_id,
        "result": {
            "status": status,
            "response": text,
            "error": error,
            "conversation_id": conv_id,
            "duration_seconds": 0.05,
            "num_turns": 1,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }) + "\n"


class _FakeStdin:
    def __init__(self):
        self._buf = io.StringIO()
        self._lock = threading.Lock()

    def write(self, data):
        with self._lock:
            self._buf.write(data)

    def flush(self):
        pass

    def close(self):
        pass

    def getvalue(self):
        with self._lock:
            return self._buf.getvalue()


class _BlockingStdout:
    def __init__(self, owner):
        self._owner = owner

    def __iter__(self):
        return self

    def __next__(self):
        owner = self._owner
        while True:
            with owner._lines_lock:
                if owner._lines:
                    return owner._lines.pop(0)
            if owner.gate.is_set():
                raise StopIteration
            if not owner.gate.wait(timeout=owner._idle_timeout):
                raise StopIteration

    def close(self):
        pass


class _BlockingAgyProc:
    def __init__(self, pid, argv, tracker, rc=0, idle_timeout=6.0):
        self.pid = pid
        self.argv = list(argv)
        self._tracker = tracker
        self._rc = rc
        self._lines = []
        self._lines_lock = threading.Lock()
        self.gate = threading.Event()
        self._idle_timeout = idle_timeout
        self.stdout = _BlockingStdout(self)
        self.stderr = io.StringIO("")
        self.stdin = _FakeStdin()
        self._closed = False
        self._tracker.on_start(self)

    def feed(self, *lines):
        with self._lines_lock:
            self._lines.extend(lines)

    def release(self, *lines):
        self.feed(*lines)
        self.gate.set()
        self._tracker.on_finish(self)

    def stop(self):
        self.gate.set()
        self._tracker.on_finish(self)

    def poll(self):
        return self._rc if self.gate.is_set() else None

    def wait(self, timeout=None):
        t = self._idle_timeout if timeout is None else min(timeout, self._idle_timeout)
        if not self.gate.wait(timeout=max(0.0, t)):
            return None
        return self._rc

    def terminate(self):
        self.stop()

    def kill(self):
        self.stop()


class _ProcTracker:
    def __init__(self):
        self._lock = threading.Lock()
        self.procs = []
        self.active = 0
        self.max_concurrent = 0
        self.started_order = []

    def on_start(self, proc):
        with self._lock:
            self.procs.append(proc)
            self.active += 1
            if self.active > self.max_concurrent:
                self.max_concurrent = self.active
            self.started_order.append(proc.pid)

    def on_finish(self, proc):
        with self._lock:
            if not proc._closed:
                proc._closed = True
                self.active = max(0, self.active - 1)


def _format_bridge_reply(bridge_id, reply_text, subject="Status check"):
    return "\n".join([
        "[Cross-Project Bridge Reply | do not loop-dispatch]",
        f"id: {bridge_id}",
        "to: Den (@sara)",
        f"subject: {subject}",
        "status: done",
        f"reply: {reply_text}",
    ])


# ---------------------------------------------------------------------------
# Part A: Pure agy_turn_queue module tests
# ---------------------------------------------------------------------------

class TestAgyTurnQueueUnit(unittest.TestCase):
    def test_agy_turn_keys_valid_and_invalid_uuid(self):
        self.assertEqual(
            _atq.agy_turn_keys("r1", None),
            ("harness:r1",),
        )
        self.assertEqual(
            _atq.agy_turn_keys("r1", "not-a-uuid"),
            ("harness:r1",),
        )
        self.assertEqual(
            _atq.agy_turn_keys("r1", AGY_CONV_1.upper()),
            ("harness:r1", f"agy:{AGY_CONV_1}"),
        )

    def test_exclusive_multi_key_and_stale_release_immunity(self):
        q = _atq.AgyTurnQueue()
        t1 = q.try_acquire(_atq.agy_turn_keys("r1", AGY_CONV_1))
        self.assertIsNotNone(t1)
        self.assertIsNone(q.try_acquire(("harness:r1",)))
        self.assertIsNone(q.try_acquire((f"agy:{AGY_CONV_1}",)))
        t_other = q.try_acquire(("harness:r2", f"agy:{AGY_CONV_2}"))
        self.assertIsNotNone(t_other)
        self.assertTrue(q.release(t1))
        self.assertFalse(q.release(t1))  # idempotent
        t2 = q.try_acquire(("harness:r1",))
        self.assertIsNotNone(t2)
        self.assertFalse(q.release(t1))  # stale ticket cannot free newer generation
        self.assertTrue(q.is_active(("harness:r1",)))
        self.assertTrue(q.release(t2))
        self.assertTrue(q.release(t_other))

    def test_fifo_ordering_and_agy_thread_name_prefix(self):
        q = _atq.AgyTurnQueue()
        order = []
        thread_names = []
        lock = threading.Lock()
        first = q.try_acquire(("harness:s1",))

        def make_work(lbl):
            def _work(tk):
                with lock:
                    order.append(lbl)
                    thread_names.append(threading.current_thread().name)
                q.release(tk)
            return _work

        q.defer(("harness:s1",), make_work("b"), label="harness:s1")
        q.defer(("harness:s1",), make_work("c"), label="harness:s1")
        q.release(first)
        self.assertTrue(_wait_for(lambda: order == ["b", "c"], timeout=5), order)
        self.assertTrue(all(name.startswith("agy-turn-") for name in thread_names), thread_names)

    def test_spawn_serialized_resolves_latest_conv_for_deferred_turn(self):
        q = _atq.AgyTurnQueue()
        calls = []
        first_ticket_holder = {}
        second_done = threading.Event()
        conv_state = {"id": None}

        def fake_spawn(run_id, existing_conversation_id=None, _turn_ticket=None):
            calls.append((run_id, existing_conversation_id))
            if len(calls) == 1:
                conv_state["id"] = AGY_CONV_1
                first_ticket_holder["tk"] = _turn_ticket
                _turn_ticket.transferred = True
            else:
                _turn_ticket.transferred = True
                q.release(_turn_ticket)
                second_done.set()

        _atq.spawn_agy_turn_serialized(
            q, fake_spawn, run_id="r1",
            existing_conversation_id=None,
            resolve_latest_conv_fn=lambda: conv_state["id"],
            call_kwargs={"run_id": "r1", "existing_conversation_id": None},
        )
        _atq.spawn_agy_turn_serialized(
            q, fake_spawn, run_id="r1",
            existing_conversation_id=None,
            resolve_latest_conv_fn=lambda: conv_state["id"],
            call_kwargs={"run_id": "r1", "existing_conversation_id": None},
        )
        self.assertEqual(len(calls), 1)
        q.release(first_ticket_holder["tk"])
        self.assertTrue(_wait_for(second_done.is_set, timeout=5))
        self.assertEqual(calls, [("r1", None), ("r1", AGY_CONV_1)])
        self.assertFalse(q.is_active(("harness:r1",)))

    def test_untransferred_and_raising_spawns_release_cleanly(self):
        q = _atq.AgyTurnQueue()
        errors = []
        ran = threading.Event()

        def untransferred(_turn_ticket=None):
            return "no-transfer"

        _atq.spawn_agy_turn_serialized(q, untransferred, run_id="r-u")
        self.assertFalse(q.is_active(("harness:r-u",)))

        def boom(_turn_ticket=None):
            raise OSError("boom")

        with self.assertRaises(OSError):
            _atq.spawn_agy_turn_serialized(q, boom, run_id="r-e")
        self.assertFalse(q.is_active(("harness:r-e",)))

        # Deferred error reports and wakes the next turn
        t1 = q.try_acquire(("harness:r-d",))
        _atq.spawn_agy_turn_serialized(
            q, boom, run_id="r-d",
            on_error=lambda lbl, exc: errors.append((lbl, type(exc).__name__)),
        )
        _atq.spawn_agy_turn_serialized(
            q, lambda _turn_ticket=None: ran.set(), run_id="r-d",
        )
        q.release(t1)
        self.assertTrue(_wait_for(ran.is_set, timeout=5))
        self.assertEqual(errors, [("harness:r-d", "OSError")])
        self.assertFalse(q.is_active(("harness:r-d",)))

    def test_reset_clears_state_and_invalidates_prior_ticket(self):
        q = _atq.AgyTurnQueue()
        t1 = q.try_acquire(("harness:r-x",))
        ran = threading.Event()
        q.defer(("harness:r-x",), lambda tk: ran.set(), label="harness:r-x")
        q.reset()
        self.assertFalse(q.is_active(("harness:r-x",)))
        self.assertEqual(q.pending_count(), 0)
        self.assertFalse(q.release(t1))
        self.assertFalse(ran.is_set())

    def test_bridge_reply_callback_items_never_collide(self):
        items = [
            _atq.build_bridge_reply_callback_item(
                "harness:sara",
                _format_bridge_reply(f"brg_msg_{i}", f"Reply {i}"),
                sender="alpha",
                sender_meta={"name": "Alpha", "kind": "bridge_reply"},
                finished_at="",
            )
            for i in range(6)
        ]
        # Same-second replies with no brg_ id must also get distinct child_ids
        no_id_items = [
            _atq.build_bridge_reply_callback_item(
                "harness:sara",
                "plain reply without id",
                sender="bridge_reply",
                finished_at="",
            )
            for _ in range(5)
        ]
        dedup_keys = {
            (it["parent_id"], it["child_id"], it["turn_seq"], it["finished_at"])
            for it in items + no_id_items
        }
        self.assertEqual(len(dedup_keys), 11)
        self.assertEqual(items[0]["child_id"], "brg_msg_0")
        self.assertEqual(items[0]["sender"], "alpha")
        self.assertEqual(items[0]["sender_meta"]["name"], "Alpha")
        self.assertEqual(items[0]["turn_seq"], 0)

    def test_should_coalesce_bridge_reply(self):
        self.assertFalse(_atq.should_coalesce_bridge_reply(False, is_busy=True, last_drain_at=10.0, now_mono=10.1, window_sec=2.5))
        self.assertTrue(_atq.should_coalesce_bridge_reply(True, is_busy=True, last_drain_at=None, now_mono=10.0, window_sec=0.0))
        self.assertTrue(_atq.should_coalesce_bridge_reply(True, is_busy=False, last_drain_at=10.0, now_mono=10.8, window_sec=2.5))
        self.assertFalse(_atq.should_coalesce_bridge_reply(True, is_busy=False, last_drain_at=10.0, now_mono=13.0, window_sec=2.5))
        self.assertFalse(_atq.should_coalesce_bridge_reply(True, is_busy=False, last_drain_at=None, now_mono=10.0, window_sec=2.5))
        self.assertFalse(_atq.should_coalesce_bridge_reply(True, is_busy=False, last_drain_at=10.0, now_mono=10.1, window_sec=0.0))


# ---------------------------------------------------------------------------
# Parts B & C: Server integration with gate-blocking fake agy subprocess
# ---------------------------------------------------------------------------

class _AgyServerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.runs_dir = self.root / "runs"
        self.cwd_dir = self.root / "repo"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        _server._AGY_TURN_QUEUE.reset()
        _server._reset_parent_wake_state()
        self._patches = [
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "_all_runs_dirs", return_value=[self.runs_dir]),
            mock.patch.object(_server, "_find_harness_files", side_effect=lambda rid: (
                self.runs_dir / f"{rid}.meta.json",
                self.runs_dir / f"{rid}.events.jsonl",
            )),
            mock.patch.object(_server, "_read_wolfeden_config", return_value={
                "warm_sessions_enabled": False,
                "routing_policy": {},
            }),
            mock.patch.object(_server, "_schedule_post_turn_auto_rotate"),
            mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value={"notified": False}),
            mock.patch.object(_server, "_capture_cards_from_assistant_text"),
            mock.patch.object(_server, "_scan_tool_use_for_fence"),
            mock.patch.object(_server, "_AGY_POST_RESULT_GRACE_S", 0.05),
            mock.patch.object(_server, "_AGY_TERMINATE_GRACE_S", 0.05),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        _server._AGY_TURN_QUEUE.reset()
        _server._reset_parent_wake_state()
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    def _seed_agy_session(self, run_id, *, conv_id=None, status="done", model="antigravity-pro"):
        meta = {
            "id": f"harness:{run_id}",
            "run_id": run_id,
            "source": "harness",
            "cwd": str(self.cwd_dir),
            "model": model,
            "transport": "agy_cli",
            "status": status,
            "permission_mode": "acceptEdits",
            "archived": False,
            "label": run_id,
        }
        if conv_id:
            meta["agy_conversation_id"] = conv_id
            meta["session_id"] = conv_id
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return meta

    def _read_meta(self, run_id):
        p = self.runs_dir / f"{run_id}.meta.json"
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    @contextlib.contextmanager
    def _fake_agy_popen(self, tracker):
        pid_seq = {"n": 8000}

        def _spawn(cmd_args, **kw):
            pid_seq["n"] += 1
            return _BlockingAgyProc(pid_seq["n"], cmd_args, tracker)

        with mock.patch.object(_providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=_spawn) as m_popen:
            yield m_popen


class TestAgyTurnSerializationServer(_AgyServerTestBase):
    def test_five_concurrent_turns_serialize_strictly_fifo(self):
        self._seed_agy_session("agy-ser-5", conv_id=AGY_CONV_1)
        tracker = _ProcTracker()
        prompts = [f"turn-{i}" for i in range(5)]

        with self._fake_agy_popen(tracker) as m_popen:
            for p in prompts:
                _server._spawn_agy_turn_serialized(
                    run_id="agy-ser-5",
                    model="antigravity-pro",
                    cwd=str(self.cwd_dir),
                    prompt_text=p,
                    existing_conversation_id=AGY_CONV_1,
                )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 1, timeout=5))
            time.sleep(0.15)
            self.assertEqual(m_popen.call_count, 1)
            self.assertEqual(_server._AGY_TURN_QUEUE.pending_count(("harness:agy-ser-5",)), 4)
            self.assertTrue(_server._is_session_busy("harness:agy-ser-5"))

            for idx, prompt in enumerate(prompts):
                self.assertTrue(_wait_for(lambda: len(tracker.procs) == idx + 1, timeout=5))
                proc = tracker.procs[idx]
                self.assertTrue(_wait_for(lambda: proc.stdin.getvalue() == prompt, timeout=5))
                proc.release(
                    _agy_init_line(AGY_CONV_1),
                    _agy_response_line(AGY_CONV_1, f"ok-{idx}"),
                    _agy_result_line(AGY_CONV_1, f"ok-{idx}"),
                )

            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active(("harness:agy-ser-5",)), timeout=5))
            self.assertEqual(tracker.max_concurrent, 1)
            self.assertEqual(m_popen.call_count, 5)
            self.assertEqual([p.stdin.getvalue() for p in tracker.procs], prompts)

    def test_turn_2_refreshes_conversation_id_established_by_turn_1(self):
        self._seed_agy_session("agy-conv-refresh", conv_id=None)
        tracker = _ProcTracker()

        with self._fake_agy_popen(tracker):
            _server._spawn_agy_turn_serialized(
                run_id="agy-conv-refresh",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="First turn",
                existing_conversation_id=None,
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 1, timeout=5))
            _server._spawn_agy_turn_serialized(
                run_id="agy-conv-refresh",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="Second turn",
                existing_conversation_id=None,
            )
            self.assertEqual(_server._AGY_TURN_QUEUE.pending_count(("harness:agy-conv-refresh",)), 1)
            proc1 = tracker.procs[0]
            proc1.release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "Created conv"),
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 2, timeout=5))
            proc2 = tracker.procs[1]
            self.assertIn("--conversation", proc2.argv)
            self.assertIn(AGY_CONV_1, proc2.argv)
            proc2.release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "Resumed conv"),
            )
            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active(("harness:agy-conv-refresh",)), timeout=5))
            self.assertEqual(tracker.max_concurrent, 1)

    def test_crash_and_eof_release_lock_and_wake_next_turn(self):
        self._seed_agy_session("agy-crash", conv_id=AGY_CONV_1)
        tracker = _ProcTracker()

        with self._fake_agy_popen(tracker):
            _server._spawn_agy_turn_serialized(
                run_id="agy-crash",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="Will fail",
                existing_conversation_id=AGY_CONV_1,
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 1, timeout=5))
            _server._spawn_agy_turn_serialized(
                run_id="agy-crash",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="After fail",
                existing_conversation_id=AGY_CONV_1,
            )
            tracker.procs[0].release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "boom", status="ERROR", error="transient error"),
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 2, timeout=5))
            self.assertTrue(_wait_for(lambda: tracker.procs[1].stdin.getvalue() == "After fail", timeout=5))
            tracker.procs[1].stop()  # abnormal EOF with no result event
            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active(("harness:agy-crash",)), timeout=5))
            self.assertEqual(tracker.max_concurrent, 1)

    def test_shared_agy_conversation_serializes_across_sessions(self):
        self._seed_agy_session("agy-a", conv_id=AGY_CONV_1)
        self._seed_agy_session("agy-b", conv_id=AGY_CONV_1)
        tracker = _ProcTracker()

        with self._fake_agy_popen(tracker):
            _server._spawn_agy_turn_serialized(
                run_id="agy-a",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="From A",
                existing_conversation_id=AGY_CONV_1,
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 1, timeout=5))
            _server._spawn_agy_turn_serialized(
                run_id="agy-b",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="From B",
                existing_conversation_id=AGY_CONV_1,
            )
            time.sleep(0.15)
            self.assertEqual(len(tracker.procs), 1)
            tracker.procs[0].release(_agy_init_line(AGY_CONV_1), _agy_result_line(AGY_CONV_1, "A done"))
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 2, timeout=5))
            tracker.procs[1].release(_agy_init_line(AGY_CONV_1), _agy_result_line(AGY_CONV_1, "B done"))
            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active((f"agy:{AGY_CONV_1}",)), timeout=5))
            self.assertEqual(tracker.max_concurrent, 1)

    def test_is_session_busy_is_true_strictly_while_ticket_held(self):
        tk = _server._AGY_TURN_QUEUE.try_acquire(("harness:agy-busy-check",))
        self.assertIsNotNone(tk)
        self.assertTrue(_server._is_session_busy("harness:agy-busy-check"))
        _server._AGY_TURN_QUEUE.release(tk)
        self.assertFalse(_server._is_session_busy("harness:agy-busy-check"))

    def test_dynamic_mock_patch_intercepts_spawn_and_releases_queue(self):
        with mock.patch.object(_server, "_spawn_agy_run_thread") as m_spawn:
            _server._spawn_agy_turn_serialized(
                run_id="agy-mocked",
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="hello",
            )
        self.assertEqual(m_spawn.call_count, 1)
        self.assertFalse(_server._AGY_TURN_QUEUE.is_active(("harness:agy-mocked",)))


class TestBridgeReplyBurstCoalescing(_AgyServerTestBase):
    def _list_sessions_fn(self, run_id):
        def _ls():
            m = self._read_meta(run_id)
            return [m] if m else []
        return _ls

    def _session_items_fn(self, run_id):
        def _si(src, key, limit):
            if src == "harness" and key == run_id:
                return self._read_meta(run_id), [], 0
            raise LookupError(f"{src}:{key}")
        return _si

    def test_burst_while_turn_active_coalesces_into_one_batched_envelope(self):
        run_id = "sara-burst-active"
        self._seed_agy_session(run_id, conv_id=AGY_CONV_1)
        tracker = _ProcTracker()

        with self._fake_agy_popen(tracker), \
             mock.patch.object(_server, "_session_items", side_effect=self._session_items_fn(run_id)), \
             mock.patch.object(_server, "_list_sessions", side_effect=self._list_sessions_fn(run_id)), \
             mock.patch.object(_providers, "resolve_execution_route", return_value={
                 "transport": "agy_cli", "effective_model": "antigravity-pro",
                 "blocked": False, "requires_confirmation": False,
             }):
            # Start Turn 1 directly on the thread
            _server._spawn_agy_turn_serialized(
                run_id=run_id,
                model="antigravity-pro",
                cwd=str(self.cwd_dir),
                prompt_text="Initial turn",
                existing_conversation_id=AGY_CONV_1,
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 1, timeout=5))

            # Fire 5 rapid bridge replies while Turn 1 is active
            bridge_ids = [f"brg_active_{i}" for i in range(1, 6)]
            for bid in bridge_ids:
                ok, err = _server._deliver_bridge_message_to_thread(
                    f"harness:{run_id}",
                    _format_bridge_reply(bid, f"Done {bid}"),
                    is_bridge_reply=True,
                )
                self.assertTrue(ok, err)

            time.sleep(0.15)
            self.assertEqual(len(tracker.procs), 1, "burst replies spawned concurrent agy processes")

            # Finish Turn 1 -> pump finally releases ticket and drains ONE batched envelope
            tracker.procs[0].release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "Turn 1 done"),
            )
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 2, timeout=5))
            batched_prompt = tracker.procs[1].stdin.getvalue()
            self.assertIn("[Batched Agent Updates (5)]", batched_prompt)
            for bid in bridge_ids:
                self.assertIn(bid, batched_prompt)

            tracker.procs[1].release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "Handled all 5"),
            )
            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active((f"harness:{run_id}",)), timeout=5))
            time.sleep(0.15)
            self.assertEqual(len(tracker.procs), 2)
            self.assertEqual(tracker.max_concurrent, 1)

    def test_burst_from_idle_delivers_first_and_coalesces_rest(self):
        run_id = "sara-burst-idle"
        self._seed_agy_session(run_id, conv_id=AGY_CONV_1)
        tracker = _ProcTracker()

        with mock.patch.dict(os.environ, {"WOLFEPACK_CALLBACK_BATCH_WINDOW_SEC": "0.6"}), \
             self._fake_agy_popen(tracker), \
             mock.patch.object(_server, "_session_items", side_effect=self._session_items_fn(run_id)), \
             mock.patch.object(_server, "_list_sessions", side_effect=self._list_sessions_fn(run_id)), \
             mock.patch.object(_providers, "resolve_execution_route", return_value={
                 "transport": "agy_cli", "effective_model": "antigravity-pro",
                 "blocked": False, "requires_confirmation": False,
             }):
            bridge_ids = [f"brg_idle_{i}" for i in range(1, 6)]
            # Reply 1 arrives on idle thread -> immediate delivery
            ok, err = _server._deliver_bridge_message_to_thread(
                f"harness:{run_id}",
                _format_bridge_reply(bridge_ids[0], "First reply"),
                is_bridge_reply=True,
            )
            self.assertTrue(ok, err)
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 1, timeout=5))
            first_prompt = tracker.procs[0].stdin.getvalue()
            self.assertNotIn("[Batched Agent Updates", first_prompt)
            self.assertIn(bridge_ids[0], first_prompt)

            # Finish Reply 1 fast (so thread is IDLE again, still inside 0.6s burst window)
            tracker.procs[0].release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "Ack 1"),
            )
            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active((f"harness:{run_id}",)), timeout=5))

            # Replies 2..5 arrive inside the burst window on an idle thread -> coalesce into ONE batch!
            for bid in bridge_ids[1:]:
                ok, err = _server._deliver_bridge_message_to_thread(
                    f"harness:{run_id}",
                    _format_bridge_reply(bid, f"Reply {bid}"),
                    is_bridge_reply=True,
                )
                self.assertTrue(ok, err)

            # Wait for the single delayed coalesced drain
            self.assertTrue(_wait_for(lambda: len(tracker.procs) == 2, timeout=5))
            batched_prompt = tracker.procs[1].stdin.getvalue()
            self.assertIn("[Batched Agent Updates (4)]", batched_prompt)
            for bid in bridge_ids[1:]:
                self.assertIn(bid, batched_prompt)

            tracker.procs[1].release(
                _agy_init_line(AGY_CONV_1),
                _agy_result_line(AGY_CONV_1, "Ack batch"),
            )
            self.assertTrue(_wait_for(lambda: not _server._AGY_TURN_QUEUE.is_active((f"harness:{run_id}",)), timeout=5))
            self.assertEqual(tracker.max_concurrent, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
