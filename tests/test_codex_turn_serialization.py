"""Hermetic tests for per-thread Codex turn serialization (wp-36c.13).

Part A exercises ``codex_turn_queue`` as a pure stdlib module: exclusive
multi-key acquisition, FIFO wake-on-release, failure/cancel/reset semantics
and a concurrent-submission stress proving at most one writer per thread.

Part B drives the real ``server._spawn_codex_turn_serialized`` wrapper with
the wp-4y0.28 fake-Popen recipe: a gate-blocking fake ``codex.exe`` holds the
pump (and therefore the thread's turn lock) open for the whole test window,
so the second turn is observably queued instead of spawning a concurrent
``codex exec resume`` writer. On release the queued turn wakes, on failure or
stop the lock frees without deadlock, and ``reset()`` (restart semantics)
leaves no stuck lock.

Every path lives in a TemporaryDirectory sandbox (``tests._isolation``); no
test touches the live ~/.wolfepack, ~/.claude or ~/.codex.
"""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys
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

import codex_turn_queue as _ctq  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
from tests.test_codex_cli_transport import (  # noqa: E402
    CODEX_THREAD,
    _CodexTransportTestBase,
    _FakeStdin,
    _agent_message,
    _events_of,
    _read_json,
    _thread_started,
    _turn_completed,
    _turn_failed,
    _wait_for,
)

# A second, disjoint codex thread id for the cross-session serialization tests.
THREAD2 = "55555555-4444-3333-2222-111111111111"


# ---------------------------------------------------------------------------
# 1. Pure module: exclusive acquisition and stale-release safety
# ---------------------------------------------------------------------------

class TestTurnQueueAcquireExclusive(unittest.TestCase):
    def test_first_acquire_holds_every_key_exclusively(self):
        q = _ctq.CodexTurnQueue()
        t1 = q.try_acquire(("harness:s1", "codex:t1"))
        self.assertIsNotNone(t1)
        self.assertIsNone(q.try_acquire(("harness:s1",)))  # partial overlap refused
        self.assertIsNone(q.try_acquire(("codex:t1",)))
        self.assertIsNotNone(q.try_acquire(("harness:s2",)))  # disjoint keys proceed
        self.assertTrue(q.is_active(("harness:s1", "codex:t1")))
        self.assertEqual(q.active_count(), 2)
        self.assertTrue(q.release(t1))
        self.assertFalse(q.is_active(("harness:s1",)))
        self.assertIsNotNone(q.try_acquire(("codex:t1",)))  # freed with the ticket

    def test_release_none_and_empty_acquire_are_safe(self):
        q = _ctq.CodexTurnQueue()
        self.assertFalse(q.release(None))
        self.assertIsNone(q.try_acquire(()))
        self.assertEqual(q.active_count(), 0)

    def test_stale_release_cannot_poison_a_newer_generation(self):
        q = _ctq.CodexTurnQueue()
        t1 = q.try_acquire(("k",))
        self.assertTrue(q.release(t1))
        t2 = q.try_acquire(("k",))
        self.assertIsNotNone(t2)
        self.assertFalse(q.release(t1), "a late release from a superseded turn freed the live lock")
        self.assertTrue(q.is_active(("k",)))
        self.assertTrue(q.release(t2))
        self.assertFalse(q.release(t2))  # idempotent


# ---------------------------------------------------------------------------
# 2. Pure module: FIFO ordering and cross-thread concurrency
# ---------------------------------------------------------------------------

class TestTurnQueueFIFO(unittest.TestCase):
    def test_release_wakes_the_next_queued_turn_in_order(self):
        q = _ctq.CodexTurnQueue()
        order = []
        lock = threading.Lock()

        def make_work(label):
            def work(ticket):
                with lock:
                    order.append(label)
                q.release(ticket)
            return work

        first = q.try_acquire(("k",))
        self.assertIsNotNone(first)
        item_b = q.defer(("k",), make_work("b"), label="b")
        item_c = q.defer(("k",), make_work("c"), label="c")
        self.assertEqual(q.pending_count(("k",)), 2)
        self.assertLess(item_b.seq, item_c.seq)
        self.assertTrue(q.release(first))
        self.assertTrue(_wait_for(lambda: order == ["b", "c"], timeout=5), order)
        self.assertFalse(q.is_active(("k",)))

    def test_different_keys_run_concurrently(self):
        q = _ctq.CodexTurnQueue()
        barrier = threading.Barrier(2, timeout=5)
        state = {"now": 0, "peak": 0, "done": 0}
        lock = threading.Lock()

        def work(ticket):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            barrier.wait()  # passes only while BOTH turns are alive at once
            with lock:
                state["now"] -= 1
                state["done"] += 1
            q.release(ticket)

        q.defer(("k1",), work, label="a")
        q.defer(("k2",), work, label="b")
        self.assertTrue(_wait_for(lambda: state["done"] == 2, timeout=10))
        self.assertEqual(state["peak"], 2)


# ---------------------------------------------------------------------------
# 3. Pure module: a failing turn never strands its thread
# ---------------------------------------------------------------------------

class TestTurnQueueFailure(unittest.TestCase):
    def test_failed_turn_reports_and_wakes_the_next(self):
        q = _ctq.CodexTurnQueue()
        errors = []
        ran = threading.Event()
        first = q.try_acquire(("k",))

        def boom(ticket):
            raise OSError("codex CLI is not installed")

        def good(ticket):
            ran.set()
            q.release(ticket)

        q.defer(("k",), boom, label="harness:bad",
                on_error=lambda lbl, exc: errors.append((lbl, exc)))
        q.defer(("k",), good, label="harness:good")
        q.release(first)
        self.assertTrue(_wait_for(ran.is_set, timeout=5),
                        "a failed turn stranded the next queued turn")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][0], "harness:bad")
        self.assertIsInstance(errors[0][1], OSError)
        self.assertFalse(q.is_active(("k",)))

    def test_default_on_error_catches_unhandled_failures(self):
        seen = []
        q = _ctq.CodexTurnQueue(on_error=lambda lbl, exc: seen.append((lbl, type(exc).__name__)))

        def bad(ticket):
            raise ValueError("x")

        q.defer(("k",), bad, label="L")
        self.assertTrue(_wait_for(lambda: bool(seen), timeout=5))
        self.assertEqual(seen, [("L", "ValueError")])
        self.assertFalse(q.is_active(("k",)))

    def test_broken_error_handler_never_strands_the_queue(self):
        q = _ctq.CodexTurnQueue()
        ran = threading.Event()

        def bad(ticket):
            raise ValueError("x")

        def broken_handler(lbl, exc):
            raise RuntimeError("handler exploded")

        def good(ticket):
            ran.set()
            q.release(ticket)

        q.defer(("k",), bad, label="bad", on_error=broken_handler)
        q.defer(("k",), good, label="good")
        self.assertTrue(_wait_for(ran.is_set, timeout=5))


# ---------------------------------------------------------------------------
# 4. Pure module: deterministic cancel and restart reset
# ---------------------------------------------------------------------------

class TestTurnQueueCancel(unittest.TestCase):
    def test_cancel_pending_drops_queued_but_never_running(self):
        q = _ctq.CodexTurnQueue()
        first = q.try_acquire(("k",))
        ran_other = threading.Event()

        def idle(ticket):
            q.release(ticket)

        def other(ticket):
            ran_other.set()
            q.release(ticket)

        q.defer(("k",), idle, label="p1")
        q.defer(("k",), idle, label="p2")
        q.defer(("other",), other, label="p3")
        self.assertTrue(_wait_for(ran_other.is_set, timeout=5))  # p3 ran (disjoint key)
        self.assertEqual(q.pending_count(), 2)
        self.assertEqual(q.cancel_pending(("k",)), 2)
        self.assertEqual(q.pending_count(), 0)
        self.assertTrue(q.is_active(("k",)), "cancel must never touch the active turn")
        self.assertTrue(q.release(first))
        self.assertEqual(q.cancel_pending(), 0)


class TestTurnQueueReset(unittest.TestCase):
    def test_reset_clears_state_and_drops_queued_work(self):
        q = _ctq.CodexTurnQueue()
        first = q.try_acquire(("k",))
        ran = threading.Event()

        def never(ticket):
            ran.set()
            q.release(ticket)

        q.defer(("k",), never, label="p1")
        self.assertEqual(q.pending_count(), 1)
        q.reset()
        self.assertFalse(q.is_active(("k",)))
        self.assertEqual(q.pending_count(), 0)
        self.assertEqual(q.active_count(), 0)
        self.assertFalse(q.release(first), "a pre-reset ticket must not release post-reset state")
        second = q.try_acquire(("k",))
        self.assertIsNotNone(second)
        q.release(second)
        self.assertFalse(ran.is_set(), "pre-reset queued work ran after reset")


# ---------------------------------------------------------------------------
# 5. Pure module: stress — max one concurrent writer, zero lost turns
# ---------------------------------------------------------------------------

class TestTurnQueueStress(unittest.TestCase):
    def test_many_serialized_turns_never_exceed_one_writer(self):
        q = _ctq.CodexTurnQueue()
        total = 24
        state = {"now": 0, "peak": 0, "done": 0}
        lock = threading.Lock()
        order = []

        def make_work(i):
            def work(ticket):
                with lock:
                    state["now"] += 1
                    state["peak"] = max(state["peak"], state["now"])
                    order.append(i)
                time.sleep(0.001)
                with lock:
                    state["now"] -= 1
                    state["done"] += 1
                q.release(ticket)
            return work

        for i in range(total):
            q.defer(("harness:stress",), make_work(i), label="t%02d" % i)
        self.assertTrue(_wait_for(lambda: state["done"] == total, timeout=15),
                        "queued turns were lost: %d/%d ran" % (state["done"], total))
        self.assertEqual(state["peak"], 1, "two concurrent writers for one thread")
        self.assertEqual(order, list(range(total)), "FIFO order broke")
        self.assertEqual(q.pending_count(), 0)
        self.assertFalse(q.is_active(("harness:stress",)))

    def test_concurrent_submitters_stress(self):
        q = _ctq.CodexTurnQueue()
        n_threads, n_each = 8, 6
        total = n_threads * n_each
        state = {"now": 0, "peak": 0, "done": 0}
        lock = threading.Lock()
        start = threading.Barrier(n_threads)

        def work(ticket):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.001)
            with lock:
                state["now"] -= 1
                state["done"] += 1
            q.release(ticket)

        def submit(tid):
            start.wait(timeout=5)
            for i in range(n_each):
                q.defer(("harness:race",), work, label="t%d-%d" % (tid, i))

        threads = [threading.Thread(target=submit, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertTrue(_wait_for(lambda: state["done"] == total, timeout=15),
                        "turns were lost under concurrent submission: %d/%d"
                        % (state["done"], total))
        self.assertEqual(state["peak"], 1, "concurrent submitters exceeded one writer")
        self.assertEqual(q.pending_count(), 0)
        self.assertFalse(q.is_active(("harness:race",)))


# ---------------------------------------------------------------------------
# 6. Server integration: the real wrapper + real pump over a fake codex.exe
# ---------------------------------------------------------------------------

class _BlockingStdout:
    """A stdout pipe whose ``for line in proc.stdout`` blocks until the test
    feeds lines or opens the gate (EOF). Keeps the codex pump — and the
    per-thread turn lock — alive across the test window."""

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
            # Bounded: a stuck test can never hang the suite past its budget.
            if not owner.gate.wait(timeout=owner._idle_timeout):
                raise StopIteration

    def close(self):
        pass


class _BlockingProc:
    """Fake codex.exe that stays alive until the test releases it.

    ``poll()`` reports None (running) while the gate is closed and ``rc``
    after — what the reaper's ``finalize_agy_proc`` needs; ``terminate()``
    and ``kill()`` also open the gate so nothing can wedge. Duck-typed fakes
    never reach the reaper's host-wide tree logic (``tests._isolation``
    disables it and ``_tree_logic_enabled`` refuses non-real Popen).
    """

    def __init__(self, pid, rc=0, idle_timeout=5.0):
        self.pid = pid
        self._rc = rc
        self._lines = []
        self._lines_lock = threading.Lock()
        self.gate = threading.Event()
        self._idle_timeout = idle_timeout
        self.stdout = _BlockingStdout(self)
        self.stderr = io.StringIO("")
        self.stdin = _FakeStdin()
        self.killed = False

    def feed(self, *lines):
        with self._lines_lock:
            self._lines.extend(lines)

    def release(self, *lines):
        """Feed terminal lines and close the gate: the pump finishes."""
        self.feed(*lines)
        self.gate.set()

    def stop(self):
        """Simulate a cancel/stop: the pipe EOFs with no result event."""
        self.gate.set()

    def poll(self):
        return self._rc if self.gate.is_set() else None

    def wait(self, timeout=None):
        t = self._idle_timeout if timeout is None else min(timeout, self._idle_timeout)
        if not self.gate.wait(timeout=max(0.0, t)):
            return None
        return self._rc

    def terminate(self):
        self.killed = True
        self.gate.set()

    def kill(self):
        self.terminate()


class TestCodexTurnSerialization(_CodexTransportTestBase):
    """wp-36c.13 through the real ``_spawn_codex_turn_serialized`` wrapper.

    The queue is pure in-process module state; each test resets it in both
    directions so no run can leak a held key into another test.
    """

    def setUp(self):
        super().setUp()
        _server._CODEX_TURN_QUEUE.reset()

    def tearDown(self):
        _server._CODEX_TURN_QUEUE.reset()
        super().tearDown()

    @contextlib.contextmanager
    def _fake_codex(self, *procs):
        """Fake the codex binary + Popen; one blocking proc per expected spawn."""
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=list(procs)) as m_popen:
            yield m_popen

    def _spawn(self, run_id, prompt, **kwargs):
        kwargs.setdefault("model", "codex-mini")
        kwargs.setdefault("cwd", str(self.repo_dir))
        kwargs.setdefault("effort", "medium")
        return _server._spawn_codex_turn_serialized(run_id=run_id, prompt_text=prompt, **kwargs)

    def _meta(self, run_id):
        try:
            return _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        except (OSError, ValueError):
            return {}

    def _user_texts(self, run_id):
        return [ev.get("text") for ev in _events_of(self.runs_dir, run_id)
                if ev.get("type") == "harness_user"]

    def test_concurrent_second_turn_queues_instead_of_second_writer(self):
        self._harness_meta("ser-1", role="beta", status="running")
        proc1 = _BlockingProc(pid=101)
        proc2 = _BlockingProc(pid=102)
        with self._fake_codex(proc1, proc2) as m_popen:
            self._spawn("ser-1", "First turn")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            self.assertFalse(proc1.gate.is_set())  # turn 1 is live and blocking

            self._spawn("ser-1", "Second turn")
            time.sleep(0.25)
            self.assertEqual(m_popen.call_count, 1,
                             "a second concurrent writer spawned for the same thread")
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(("harness:ser-1",)), 1)

            proc1.release(_thread_started(CODEX_THREAD), _agent_message("First done"),
                          _turn_completed())
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 2, timeout=5),
                            "the queued turn never woke when the lock released")
            self.assertTrue(_wait_for(lambda: proc2.stdin.getvalue() == "Second turn", timeout=5),
                            "the queued turn lost its prompt")
            proc2.release(_thread_started(CODEX_THREAD), _agent_message("Second done"),
                          _turn_completed())
            self.assertTrue(_wait_for(lambda: self._meta("ser-1").get("status") == "done", timeout=5))

        # Zero lost replies: both prompts hit the harness event log, in FIFO order.
        self.assertEqual(self._user_texts("ser-1"), ["First turn", "Second turn"])
        argv1 = list(m_popen.call_args_list[0].args[0])
        self.assertEqual(argv1[:4], ["codex", "exec", "--skip-git-repo-check", "--json"])
        self.assertIn("-m", argv1)
        self.assertIn("gpt-6-luna", argv1)
        self.assertIn("model_reasoning_effort=medium", argv1)
        self.assertEqual(argv1[-1], "-")
        self.assertEqual(list(m_popen.call_args_list[1].args[0]), argv1)

    def test_four_turns_drain_in_fifo_order(self):
        self._harness_meta("ser-f", role="beta", status="running")
        procs = [_BlockingProc(pid=300 + i) for i in range(4)]
        prompts = ["turn-a", "turn-b", "turn-c", "turn-d"]
        with self._fake_codex(*procs) as m_popen:
            self._spawn("ser-f", prompts[0])
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            for p in prompts[1:]:
                self._spawn("ser-f", p)
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(("harness:ser-f",)), 3)
            self.assertEqual(m_popen.call_count, 1)
            for i, proc in enumerate(procs):
                self.assertTrue(
                    _wait_for(lambda: proc.stdin.getvalue() == prompts[i], timeout=5),
                    "turn %d lost its prompt" % i)
                proc.release(_thread_started(CODEX_THREAD), _turn_completed())
                if i < len(procs) - 1:
                    self.assertTrue(_wait_for(lambda: m_popen.call_count == i + 2, timeout=5),
                                    "FIFO broke before turn %d" % (i + 2))
            self.assertTrue(_wait_for(lambda: self._meta("ser-f").get("status") == "done", timeout=5))
        self.assertEqual(self._user_texts("ser-f"), prompts)

    def test_different_threads_spawn_concurrently(self):
        self._harness_meta("ser-a", role="beta", status="running")
        self._harness_meta("ser-b", role="beta", status="running")
        proc_a = _BlockingProc(pid=401)
        proc_b = _BlockingProc(pid=402)
        with self._fake_codex(proc_a, proc_b) as m_popen:
            self._spawn("ser-a", "Thread A")
            self._spawn("ser-b", "Thread B")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 2, timeout=5),
                            "different threads must never serialize against each other")
            self.assertFalse(proc_a.gate.is_set() or proc_b.gate.is_set())
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(), 0)
            self.assertEqual(_server._CODEX_TURN_QUEUE.active_count(), 2)
            proc_a.release(_thread_started(CODEX_THREAD), _turn_completed())
            proc_b.release(_thread_started(THREAD2), _turn_completed())
            self.assertTrue(_wait_for(
                lambda: self._meta("ser-a").get("status") == "done"
                and self._meta("ser-b").get("status") == "done", timeout=5))
        self.assertEqual(self._meta("ser-a").get("codex_thread_id"), CODEX_THREAD)
        self.assertEqual(self._meta("ser-b").get("codex_thread_id"), THREAD2)

    def test_shared_codex_thread_serializes_across_sessions(self):
        self._harness_meta("ser-c", role="beta", status="running")
        self._harness_meta("ser-d", role="beta", status="running")
        proc_c = _BlockingProc(pid=501)
        proc_d = _BlockingProc(pid=502)
        with self._fake_codex(proc_c, proc_d) as m_popen:
            self._spawn("ser-c", "C resume", existing_thread_id=CODEX_THREAD)
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            self._spawn("ser-d", "D resume", existing_thread_id=CODEX_THREAD)
            time.sleep(0.25)
            self.assertEqual(m_popen.call_count, 1,
                             "two sessions sharing one codex thread spawned concurrent writers")
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(("harness:ser-d",)), 1)
            proc_c.release(_thread_started(CODEX_THREAD), _turn_completed())
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 2, timeout=5),
                            "the shared-thread turn never woke")
            argv_d = list(m_popen.call_args_list[1].args[0])
            self.assertIn("resume", argv_d)
            self.assertIn(CODEX_THREAD, argv_d)
            proc_d.release(_thread_started(CODEX_THREAD), _turn_completed())
            self.assertTrue(_wait_for(lambda: self._meta("ser-d").get("status") == "done", timeout=5))
        self.assertEqual(self._user_texts("ser-c"), ["C resume"])
        self.assertEqual(self._user_texts("ser-d"), ["D resume"])

    def test_failed_turn_releases_lock_and_queued_turn_runs(self):
        self._harness_meta("ser-x", role="beta", status="running")
        proc1 = _BlockingProc(pid=601)
        proc2 = _BlockingProc(pid=602)
        with self._fake_codex(proc1, proc2) as m_popen:
            self._spawn("ser-x", "Will fail")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            self._spawn("ser-x", "Runs after the failure")
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(("harness:ser-x",)), 1)
            proc1.release(_thread_started(CODEX_THREAD), _turn_failed("stream disconnected"))
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 2, timeout=5),
                            "a failed turn stranded the queued turn (deadlock)")
            self.assertTrue(_wait_for(lambda: proc2.stdin.getvalue() == "Runs after the failure",
                                      timeout=5))
            proc2.release(_thread_started(CODEX_THREAD), _agent_message("Recovered"),
                          _turn_completed())
            self.assertTrue(_wait_for(lambda: self._meta("ser-x").get("status") == "done", timeout=5))
        self.assertEqual(self._user_texts("ser-x"), ["Will fail", "Runs after the failure"])

    def test_stop_style_eof_releases_lock_and_wakes_queued_turn(self):
        self._harness_meta("ser-s", role="beta", status="running")
        proc1 = _BlockingProc(pid=701, rc=1)
        proc2 = _BlockingProc(pid=702)
        with self._fake_codex(proc1, proc2) as m_popen:
            self._spawn("ser-s", "Cancelled turn")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            self._spawn("ser-s", "Next turn")
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(("harness:ser-s",)), 1)
            proc1.stop()  # cancel/stop: the pipe EOFs with no result event
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 2, timeout=5),
                            "stop left the queued turn stranded (deadlock)")
            proc2.release(_thread_started(CODEX_THREAD), _turn_completed())
            self.assertTrue(_wait_for(lambda: self._meta("ser-s").get("status") == "done", timeout=5))
        self.assertEqual(self._user_texts("ser-s"), ["Cancelled turn", "Next turn"])

    def test_cancel_pending_drops_queued_turns_deterministically(self):
        self._harness_meta("ser-k", role="beta", status="running")
        proc1 = _BlockingProc(pid=801)
        proc2 = _BlockingProc(pid=802)
        with self._fake_codex(proc1, proc2) as m_popen:
            self._spawn("ser-k", "Active turn")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            self._spawn("ser-k", "Dropped turn")
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(("harness:ser-k",)), 1)
            dropped = _server._CODEX_TURN_QUEUE.cancel_pending(("harness:ser-k",))
            self.assertEqual(dropped, 1)
            proc1.release(_thread_started(CODEX_THREAD), _turn_completed())
            time.sleep(0.25)
            self.assertEqual(m_popen.call_count, 1, "a cancelled turn still spawned")
            self.assertFalse(_server._CODEX_TURN_QUEUE.is_active(("harness:ser-k",)))
            self.assertEqual(_server._CODEX_TURN_QUEUE.pending_count(), 0)
        self.assertEqual(self._user_texts("ser-k"), ["Active turn"])

    def test_reset_leaves_no_stuck_lock_after_restart(self):
        self._harness_meta("ser-r", role="beta", status="running")
        proc1 = _BlockingProc(pid=901)
        proc2 = _BlockingProc(pid=902)
        with self._fake_codex(proc1, proc2) as m_popen:
            self._spawn("ser-r", "Pre-restart turn")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 1, timeout=5))
            self.assertTrue(_server._CODEX_TURN_QUEUE.is_active(("harness:ser-r",)))
            # Server-restart semantics: the queue is pure in-process state.
            _server._CODEX_TURN_QUEUE.reset()
            self.assertFalse(_server._CODEX_TURN_QUEUE.is_active(("harness:ser-r",)))
            self._spawn("ser-r", "Post-restart turn")
            self.assertTrue(_wait_for(lambda: m_popen.call_count == 2, timeout=5),
                            "a stuck lock survived the restart")
            self.assertEqual(self._user_texts("ser-r"),
                             ["Pre-restart turn", "Post-restart turn"])
            # The pre-restart pump's late release must not free the new turn's lock.
            proc1.release(_thread_started(CODEX_THREAD), _turn_completed())
            time.sleep(0.25)
            self.assertTrue(_server._CODEX_TURN_QUEUE.is_active(("harness:ser-r",)),
                            "a stale release freed the live turn's lock")
            proc2.release(_thread_started(CODEX_THREAD), _turn_completed())
            self.assertTrue(_wait_for(lambda: self._meta("ser-r").get("status") == "done", timeout=5))


if __name__ == "__main__":
    unittest.main(verbosity=2)