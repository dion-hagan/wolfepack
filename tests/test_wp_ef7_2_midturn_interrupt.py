"""Comprehensive hermetic unit & HTTP tests for wp-ef7.2:
Atomic Real Mid-Turn Interrupt & Send Now.

Covers:
1. Per-thread interrupt reservation lock: mutual exclusion (409), independent
   threads, idempotent token-matched release, TTL expiry, and yielding by
   ``_drain_parent_callback_queue``, ``drain_thread_composer_queue``,
   ``peek_next_drain_candidate``, and ``_schedule_parent_queue_drain``.
2. ``stop_active_turn_for_interrupt``: idle no-op, busy harness stop +
   meta update + ``turn_interrupted`` JSONL event + SSE broadcast (without
   scheduling background queue drain), busy claude stop, timeout handling, and
   antigravity read-only refusal.
3. ``POST /api/sessions/<id>/interrupt`` (draft interrupt): busy & idle paths,
   preserved reply fields, single HTTP response (no double headers), SSE
   ``queue_updated``, concurrent ``409``, ``400`` validation, ``401`` auth,
   ``403 demo_mode``, and ``409`` antigravity read-only.
4. ``POST /api/sessions/<id>/queue/<item_id>/send-now``: exact ``q_*``
   promotion (including #3 and Held items), exact ``cb_*`` promotion,
   ``interrupt: false``, zero-loss rollback to front ``#1`` on BOTH ``q_*``
   and ``cb_*`` delivery failures, ``404`` / ``409`` without killing a busy
   turn, ``401`` / ``403 demo_mode`` / ``409`` antigravity guards.
"""

from __future__ import annotations

import base64
import collections
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(ROOT))
    from tests import _isolation

_isolation.install_test_sandbox()

import composer_queue_drain  # noqa: E402
import queue_interrupt  # noqa: E402
import queue_triage  # noqa: E402
import server as _server  # noqa: E402


def _make_cb(
    parent_id: str,
    child_id: str,
    message: str,
    *,
    sender: str = "beta_callback",
    sender_meta: dict | None = None,
    finished_at: str = "2027-01-02T00:00:01Z",
    turn_seq: int = 1,
) -> dict:
    item = {
        "parent_id": parent_id,
        "child_id": child_id,
        "message": message,
        "sender": sender,
        "priority": "normal",
        "finished_at": finished_at,
        "turn_seq": turn_seq,
        "deferred": False,
    }
    if sender_meta is not None:
        item["sender_meta"] = dict(sender_meta)
    return item


class _BaseInterruptTest(unittest.TestCase):
    def setUp(self):
        self._orig_qpath = os.environ.get(queue_triage.QUEUE_PATH_ENV)
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wp-ef7-2-")
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = pathlib.Path(self._tmpdir.name).resolve()
        os.environ[queue_triage.QUEUE_PATH_ENV] = str(self.tmp / "thread-queues.json")
        queue_triage._reset_queue_triage_state()
        composer_queue_drain._reset_drain_state()
        queue_interrupt._reset_interrupt_state()
        _server._reset_parent_wake_state()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        queue_interrupt._reset_interrupt_state()
        composer_queue_drain._reset_drain_state()
        queue_triage._reset_queue_triage_state()
        _server._reset_parent_wake_state()
        if self._orig_qpath is None:
            os.environ.pop(queue_triage.QUEUE_PATH_ENV, None)
        else:
            os.environ[queue_triage.QUEUE_PATH_ENV] = self._orig_qpath

    def _enqueue_cb(self, pid: str, cb: dict) -> str:
        with _server._PARENT_WAKE_LOCK:
            q = _server._PARENT_WAKE_QUEUES.setdefault(pid, collections.deque())
            q.append(cb)
            _server._PARENT_WAKE_QUEUED_KEYS.add(
                (pid, cb.get("child_id"), cb.get("turn_seq"), cb.get("finished_at"))
            )
        return queue_triage.callback_item_id(cb)


class TestInterruptReservationLock(_BaseInterruptTest):
    def test_reserve_release_ttl_and_mutual_exclusion(self):
        tid = "harness:res-1"
        other = "harness:res-2"
        self.assertFalse(queue_interrupt.is_interrupt_reserved(tid))

        tok = queue_interrupt.reserve_interrupt(tid, ttl_sec=5.0)
        self.assertTrue(queue_interrupt.is_interrupt_reserved(tid))
        self.assertTrue(_server._is_interrupt_reserved(tid))
        self.assertFalse(queue_interrupt.is_interrupt_reserved(other))

        # Second reservation on same thread -> InterruptBusyError.
        with self.assertRaises(queue_interrupt.InterruptBusyError):
            queue_interrupt.reserve_interrupt(tid)

        # Different thread can reserve independently.
        tok_other = queue_interrupt.reserve_interrupt(other)
        self.assertTrue(queue_interrupt.is_interrupt_reserved(other))

        # Wrong token does NOT release.
        queue_interrupt.release_interrupt(tid, "wrong-token")
        self.assertTrue(queue_interrupt.is_interrupt_reserved(tid))

        # Matching token releases idempotently.
        queue_interrupt.release_interrupt(tid, tok)
        self.assertFalse(queue_interrupt.is_interrupt_reserved(tid))
        queue_interrupt.release_interrupt(tid, tok)
        queue_interrupt.release_interrupt(other, tok_other)

        # TTL expiry auto-prunes.
        short_tok = queue_interrupt.reserve_interrupt(tid, ttl_sec=0.04)
        self.assertTrue(queue_interrupt.is_interrupt_reserved(tid))
        time.sleep(0.08)
        self.assertFalse(queue_interrupt.is_interrupt_reserved(tid))
        # Re-reserving succeeds after expiry.
        tok2 = queue_interrupt.reserve_interrupt(tid, ttl_sec=5.0)
        self.assertNotEqual(short_tok, tok2)
        queue_interrupt.release_interrupt(tid, tok2)

    def test_reservation_blocks_all_background_drainers(self):
        pid = "harness:res-drain"
        self._enqueue_cb(pid, _make_cb(pid, "harness:beta-1", "cb wait"))
        queue_triage.enqueue_message(pid, "human wait")

        tok = queue_interrupt.reserve_interrupt(pid)
        try:
            self.assertIsNone(queue_triage.peek_next_drain_candidate(pid, srv=_server))
            self.assertEqual(
                _server._drain_parent_callback_queue(pid)["reason"],
                "interrupt_reserved",
            )
            self.assertEqual(
                composer_queue_drain.drain_thread_composer_queue(pid, srv=_server)["reason"],
                "interrupt_reserved",
            )
            # _schedule_parent_queue_drain must return without starting a thread.
            with mock.patch.object(_server.threading, "Thread") as mock_thread:
                _server._schedule_parent_queue_drain(pid, delay_sec=0.0)
                mock_thread.assert_not_called()
        finally:
            queue_interrupt.release_interrupt(pid, tok)

        self.assertIsNotNone(queue_triage.peek_next_drain_candidate(pid, srv=_server))


class TestStopActiveTurnHelper(_BaseInterruptTest):
    def test_idle_thread_skips_stop_and_event(self):
        tid = "harness:idle-1"
        meta_path = self.tmp / "idle-1.meta.json"
        events_path = self.tmp / "idle-1.events.jsonl"
        meta_path.write_text(json.dumps({"status": "idle"}), encoding="utf-8")

        with mock.patch.object(_server, "_find_harness_files", return_value=(meta_path, events_path)), \
             mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "stop") as mock_stop, \
             mock.patch.object(_server, "_kill_pid_tree") as mock_kill:
            res = queue_interrupt.stop_active_turn_for_interrupt(tid, srv=_server)

        self.assertEqual(res["was_busy"], False)
        self.assertEqual(res["stopped"], False)
        self.assertEqual(res["timed_out"], False)
        mock_stop.assert_not_called()
        mock_kill.assert_not_called()
        self.assertFalse(events_path.exists())

    def test_busy_harness_stops_kills_writes_event_and_broadcasts_sse(self):
        tid = "harness:busy-1"
        meta_path = self.tmp / "busy-1.meta.json"
        events_path = self.tmp / "busy-1.events.jsonl"
        meta_path.write_text(json.dumps({"status": "running", "pid": 42424}), encoding="utf-8")

        busy_checks = iter([True, True, False])
        pid_checks = iter([True, False, False])
        sse_events = []

        with mock.patch.object(_server, "_find_harness_files", return_value=(meta_path, events_path)), \
             mock.patch.object(_server, "_is_session_busy", side_effect=lambda _t: next(busy_checks, False)), \
             mock.patch.object(_server, "_pid_alive", side_effect=lambda _p: next(pid_checks, False)), \
             mock.patch.object(_server._WARM_POOL, "stop", return_value=False) as mock_stop, \
             mock.patch.object(_server._APPROVALS, "clear_session") as mock_clear, \
             mock.patch.object(_server, "_kill_pid_tree") as mock_kill, \
             mock.patch.object(_server, "_schedule_parent_queue_drain") as mock_sched, \
             mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=lambda e, p: sse_events.append((e, p))):
            res = queue_interrupt.stop_active_turn_for_interrupt(
                tid, srv=_server, wait_timeout_sec=1.0, poll_interval_sec=0.01
            )

        self.assertTrue(res["was_busy"])
        self.assertTrue(res["stopped"])
        self.assertFalse(res["timed_out"])
        mock_stop.assert_called_once_with(tid)
        mock_clear.assert_called_once_with(tid)
        mock_kill.assert_called_once_with(42424)
        mock_sched.assert_not_called()

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "stopped")
        self.assertTrue(meta.get("finished_at"))

        lines = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["type"], "harness_system")
        self.assertEqual(lines[0]["subtype"], "turn_interrupted")
        self.assertEqual(lines[0]["text"], "Interrupted active turn to send a new message.")

        self.assertTrue(any(ev == "turn_interrupted" and pl.get("thread_id") == tid for ev, pl in sse_events))

    def test_busy_claude_stops_and_antigravity_refuses(self):
        b64_rel = base64.urlsafe_b64encode(b"proj/session-1.jsonl").decode("ascii").rstrip("=")
        tid = f"claude:{b64_rel}"
        sse_events = []
        with mock.patch.object(_server, "_is_session_busy", side_effect=[True, False]), \
             mock.patch.object(_server, "_claude_active_pid", return_value=7777), \
             mock.patch.object(_server._WARM_POOL, "stop", return_value=False), \
             mock.patch.object(_server, "_kill_pid_tree") as mock_kill, \
             mock.patch.object(_server, "_ACTIVE_CLAUDE_PROCS", {tid: 7777}), \
             mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=lambda e, p: sse_events.append((e, p))):
            res = queue_interrupt.stop_active_turn_for_interrupt(
                tid, srv=_server, wait_timeout_sec=0.5, poll_interval_sec=0.01
            )
            self.assertNotIn(tid, _server._ACTIVE_CLAUDE_PROCS)
        self.assertTrue(res["was_busy"])
        self.assertTrue(res["stopped"])
        self.assertEqual(res["thread_id"], tid)
        mock_kill.assert_called_once_with(7777)
        self.assertTrue(any(ev == "turn_interrupted" and pl.get("thread_id") == tid for ev, pl in sse_events))

        with self.assertRaises(queue_interrupt.InterruptReadOnlyError):
            queue_interrupt.stop_active_turn_for_interrupt("antigravity:ide-1", srv=_server)

    def test_timeout_when_session_stays_busy(self):
        tid = "harness:stuck-1"
        meta_path = self.tmp / "stuck-1.meta.json"
        events_path = self.tmp / "stuck-1.events.jsonl"
        meta_path.write_text(json.dumps({"status": "running"}), encoding="utf-8")
        with mock.patch.object(_server, "_find_harness_files", return_value=(meta_path, events_path)), \
             mock.patch.object(_server, "_is_session_busy", return_value=True), \
             mock.patch.object(_server._WARM_POOL, "stop", return_value=True), \
             mock.patch.object(_server._APPROVALS, "clear_session"):
            res = queue_interrupt.stop_active_turn_for_interrupt(
                tid, srv=_server, wait_timeout_sec=0.04, poll_interval_sec=0.01
            )
        self.assertTrue(res["was_busy"])
        self.assertTrue(res["stopped"])
        self.assertTrue(res["timed_out"])


class TestInterruptHttpRoutes(unittest.TestCase):
    ENV_KEYS = (
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_THREAD_QUEUES_PATH",
        "WOLFEPACK_PROJECTS_DIR",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        tmpdir = tempfile.TemporaryDirectory(prefix="wp-ef7-2-http-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = pathlib.Path(tmpdir.name).resolve()
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_THREAD_QUEUES_PATH"] = str(self.tmp / "thread-queues.json")
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        self.addCleanup(self._restore_env)

        queue_triage._reset_queue_triage_state()
        composer_queue_drain._reset_drain_state()
        queue_interrupt._reset_interrupt_state()
        _server._reset_parent_wake_state()

        self._patchers = []

        def _patch(target, attr, **kwargs):
            p = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(p)
            return p.start()

        _patch(_server, "DEMO_MODE", new=False)
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_list_sessions", return_value=[])
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._teardown)

        self.tid = "harness:ef7-2-http"
        self.meta_path = self.tmp / "ef7-2-http.meta.json"
        self.events_path = self.tmp / "ef7-2-http.events.jsonl"
        self.meta_path.write_text(json.dumps({"status": "running", "pid": 99999}), encoding="utf-8")

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _teardown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self._thread.join(timeout=5)
        except Exception:
            pass
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass
        queue_interrupt._reset_interrupt_state()
        composer_queue_drain._reset_drain_state()
        queue_triage._reset_queue_triage_state()
        _server._reset_parent_wake_state()

    @staticmethod
    def _enc(tid: str) -> str:
        return urllib.parse.quote(str(tid), safe="")

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            hdrs = (
                {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
                if headers is None
                else dict(headers)
            )
            data = None
            if body is not None:
                data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return status, parsed

    def test_post_interrupt_busy_thread_stops_delivers_and_broadcasts(self):
        captured_payloads = []
        sse_events = []
        busy_state = {"val": True}

        def _fake_stop(_tid):
            busy_state["val"] = False
            return True

        def _fake_reply(handler_self, encoded, payload):
            # Inside reply dispatch, reservation MUST still be held!
            self.assertTrue(queue_interrupt.is_interrupt_reserved(self.tid))
            captured_payloads.append((encoded, dict(payload)))
            handler_self._json(202, {"ok": True, "id": self.tid, "warm": True})

        with mock.patch.object(_server, "_find_harness_files", return_value=(self.meta_path, self.events_path)), \
             mock.patch.object(_server, "_is_session_busy", side_effect=lambda _t: busy_state["val"]), \
             mock.patch.object(_server, "_pid_alive", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "stop", side_effect=_fake_stop), \
             mock.patch.object(_server._APPROVALS, "clear_session"), \
             mock.patch.object(_server.WolfeDenHandler, "_post_reply_impl", new=_fake_reply), \
             mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=lambda e, p: sse_events.append((e, p))):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/interrupt",
                {
                    "message": "Pivot to Option B",
                    "client_msg_id": "cmsg_pivot_1",
                    "model": "claude-sonnet",
                    "effort": "high",
                    "permission_mode": "acceptEdits",
                    "attachments": [{"name": "spec.md"}],
                },
            )

        self.assertEqual(st, 202, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["interrupted"])
        self.assertEqual(body["thread_id"], self.tid)
        # Reservation released cleanly in finally.
        self.assertFalse(queue_interrupt.is_interrupt_reserved(self.tid))
        # Payload preserved.
        self.assertEqual(len(captured_payloads), 1)
        sent = captured_payloads[0][1]
        self.assertEqual(sent["message"], "Pivot to Option B")
        self.assertEqual(sent["client_msg_id"], "cmsg_pivot_1")
        self.assertEqual(sent["model"], "claude-sonnet")
        self.assertEqual(sent["effort"], "high")
        self.assertEqual(sent["permission_mode"], "acceptEdits")
        self.assertEqual(sent["attachments"], [{"name": "spec.md"}])
        # Transcript event + SSE events emitted.
        ev_names = [e for e, _ in sse_events]
        self.assertIn("turn_interrupted", ev_names)
        self.assertIn("queue_updated", ev_names)
        lines = [json.loads(ln) for ln in self.events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(lines[0]["subtype"], "turn_interrupted")

    def test_post_interrupt_idle_thread_delivers_directly(self):
        def _fake_reply(handler_self, _encoded, payload):
            handler_self._json(202, {"ok": True, "echo": payload["message"]})

        with mock.patch.object(_server, "_find_harness_files", return_value=(self.meta_path, self.events_path)), \
             mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_pid_alive", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "stop") as mock_stop, \
             mock.patch.object(_server.WolfeDenHandler, "_post_reply_impl", new=_fake_reply):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/interrupt",
                {"message": "Hello idle"},
            )
        self.assertEqual(st, 202, body)
        self.assertFalse(body["interrupted"])
        self.assertEqual(body["echo"], "Hello idle")
        mock_stop.assert_not_called()

    def test_post_interrupt_guards(self):
        path = f"/api/sessions/{self._enc(self.tid)}/interrupt"

        # 401 unauthenticated
        st, _ = self._req("POST", path, {"message": "hi"}, headers={})
        self.assertEqual(st, 401)

        # 403 demo mode
        with mock.patch.object(_server, "DEMO_MODE", new=True):
            st, body = self._req("POST", path, {"message": "hi"})
            self.assertEqual(st, 403, body)
            self.assertEqual(body["code"], "demo_mode")

        # 409 antigravity read-only
        st, body = self._req("POST", f"/api/sessions/{self._enc('antigravity:ide-9')}/interrupt", {"message": "hi"})
        self.assertEqual(st, 409, body)
        self.assertEqual(body["code"], "read_only")

        # 400 empty message / invalid JSON
        st, body = self._req("POST", path, {"message": "   "})
        self.assertEqual(st, 400, body)
        st, body = self._req("POST", path, b"{not-json")
        self.assertEqual(st, 400, body)

        # 409 concurrent reservation in flight
        tok = queue_interrupt.reserve_interrupt(self.tid)
        try:
            st, body = self._req("POST", path, {"message": "competing"})
            self.assertEqual(st, 409, body)
            self.assertEqual(body["code"], "interrupt_in_progress")
        finally:
            queue_interrupt.release_interrupt(self.tid, tok)

    def test_send_now_promotes_third_and_held_composer_items(self):
        q1 = queue_triage.enqueue_message(self.tid, "first", now="2027-01-02T00:00:01Z")
        q2 = queue_triage.enqueue_message(self.tid, "second", now="2027-01-02T00:00:02Z")
        q3 = queue_triage.enqueue_message(self.tid, "third", now="2027-01-02T00:00:03Z")
        q_held = queue_triage.enqueue_message(
            self.tid, "held urgent", delivery_mode="send_later", now="2027-01-02T00:00:04Z"
        )
        delivered = []
        busy_state = {"val": True}

        def _fake_stop(_tid):
            busy_state["val"] = False
            return True

        def _fake_deliver(tid, text, sender="beta_callback", sender_meta=None):
            self.assertTrue(queue_interrupt.is_interrupt_reserved(tid))
            delivered.append((text, sender))
            return True, ""

        with mock.patch.object(_server, "_find_harness_files", return_value=(self.meta_path, self.events_path)), \
             mock.patch.object(_server, "_is_session_busy", side_effect=lambda _t: busy_state["val"]), \
             mock.patch.object(_server, "_pid_alive", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "stop", side_effect=_fake_stop), \
             mock.patch.object(_server._APPROVALS, "clear_session"), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{q3['id']}/send-now",
                {"interrupt": True},
            )
            self.assertEqual(st, 200, body)
            self.assertTrue(body["ok"])
            self.assertTrue(body["interrupted"])
            self.assertEqual(body["item_id"], q3["id"])
            self.assertEqual(delivered, [("third", "human")])
            remaining_ids = [it["id"] for it in body["queue"]["composer"]]
            self.assertEqual(remaining_ids, [q1["id"], q2["id"], q_held["id"]])

            # Held item can also be promoted directly without interrupting when interrupt=false.
            st2, body2 = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{q_held['id']}/send-now",
                {"interrupt": False},
            )
            self.assertEqual(st2, 200, body2)
            self.assertFalse(body2["interrupted"])
            self.assertEqual(delivered[1], ("held urgent", "human"))
            self.assertEqual([it["id"] for it in body2["queue"]["composer"]], [q1["id"], q2["id"]])
        self.assertFalse(queue_interrupt.is_interrupt_reserved(self.tid))

    def test_send_now_promotes_exact_callback_item(self):
        cb1 = _make_cb(self.tid, "harness:b1", "cb one", turn_seq=1)
        cb2 = _make_cb(
            self.tid, "harness:b2", "cb two",
            sender="bridge_reply", sender_meta={"from_handle": "@lux"}, turn_seq=2,
        )
        with _server._PARENT_WAKE_LOCK:
            q = _server._PARENT_WAKE_QUEUES.setdefault(self.tid, collections.deque())
            q.extend([cb1, cb2])
            _server._PARENT_WAKE_QUEUED_KEYS.add((self.tid, "harness:b1", 1, cb1["finished_at"]))
            _server._PARENT_WAKE_QUEUED_KEYS.add((self.tid, "harness:b2", 2, cb2["finished_at"]))
        cb1_id = queue_triage.callback_item_id(cb1)
        cb2_id = queue_triage.callback_item_id(cb2)

        delivered = []

        def _fake_deliver(tid, text, sender="beta_callback", sender_meta=None):
            delivered.append((text, sender, sender_meta))
            return True, ""

        with mock.patch.object(_server, "_find_harness_files", return_value=(self.meta_path, self.events_path)), \
             mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_pid_alive", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{cb2_id}/send-now",
                {"interrupt": True},
            )
        self.assertEqual(st, 200, body)
        self.assertEqual(delivered, [("cb two", "bridge_reply", {"from_handle": "@lux"})])
        self.assertEqual([it["id"] for it in body["queue"]["callbacks"]], [cb1_id])

    def test_send_now_zero_loss_rollback_on_composer_and_callback_failure(self):
        # Composer rollback -> restored to #1 ahead of q1.
        q1 = queue_triage.enqueue_message(self.tid, "first", now="2027-01-02T00:00:01Z")
        q2 = queue_triage.enqueue_message(self.tid, "second", now="2027-01-02T00:00:02Z")

        with mock.patch.object(_server, "_find_harness_files", return_value=(self.meta_path, self.events_path)), \
             mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_pid_alive", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=RuntimeError("boom")):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{q2['id']}/send-now",
                {"interrupt": True},
            )
        self.assertEqual(st, 502, body)
        self.assertFalse(body["ok"])
        self.assertTrue(body["rolled_back"])
        peeked = queue_triage.peek_queue(self.tid, srv=_server)
        self.assertEqual([it["id"] for it in peeked["composer"]], [q1["id"], q2["id"]])
        # Unified order puts rolled-back q2 at #1!
        self.assertEqual(peeked["items"][0]["id"], q2["id"])
        self.assertEqual(peeked["items"][0]["status"], "queued")
        self.assertEqual(peeked["items"][0]["last_error"], "boom")
        self.assertFalse(queue_interrupt.is_interrupt_reserved(self.tid))

        # Callback rollback -> restored to front [0] + dedup key restored!
        cb1 = _make_cb(self.tid, "harness:r1", "cb one", turn_seq=1)
        cb2 = _make_cb(self.tid, "harness:r2", "cb two", turn_seq=2)
        cb1_key = (self.tid, "harness:r1", 1, cb1["finished_at"])
        cb2_key = (self.tid, "harness:r2", 2, cb2["finished_at"])
        with _server._PARENT_WAKE_LOCK:
            q = _server._PARENT_WAKE_QUEUES.setdefault(self.tid, collections.deque())
            q.extend([cb1, cb2])
            _server._PARENT_WAKE_QUEUED_KEYS.update({cb1_key, cb2_key})
        cb2_id = queue_triage.callback_item_id(cb2)

        with mock.patch.object(_server, "_find_harness_files", return_value=(self.meta_path, self.events_path)), \
             mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_pid_alive", return_value=False), \
             mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", return_value=(False, "backend_down")):
            st_cb, body_cb = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{cb2_id}/send-now",
                {"interrupt": True},
            )
        self.assertEqual(st_cb, 502, body_cb)
        self.assertTrue(body_cb["rolled_back"])
        with _server._PARENT_WAKE_LOCK:
            q_after = list(_server._PARENT_WAKE_QUEUES[self.tid])
            self.assertEqual(len(q_after), 2)
            self.assertEqual(queue_triage.callback_item_id(q_after[0]), cb2_id)
            self.assertIn(cb2_key, _server._PARENT_WAKE_QUEUED_KEYS)

    def test_send_now_missing_or_delivered_does_not_stop_busy_turn_and_guards(self):
        q_done = queue_triage.enqueue_message(self.tid, "already done")
        queue_triage.confirm_delivered(self.tid, q_done["id"])

        with mock.patch.object(_server._WARM_POOL, "stop") as mock_stop:
            # 404 missing item
            st, body = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/q_deadbeef0000/send-now",
                {},
            )
            self.assertEqual(st, 404, body)
            # 409 already delivered
            st2, body2 = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{q_done['id']}/send-now",
                {},
            )
            self.assertEqual(st2, 409, body2)
            mock_stop.assert_not_called()

        # 401 unauthenticated
        st3, _ = self._req(
            "POST",
            f"/api/sessions/{self._enc(self.tid)}/queue/{q_done['id']}/send-now",
            {},
            headers={},
        )
        self.assertEqual(st3, 401)

        # 403 demo mode
        with mock.patch.object(_server, "DEMO_MODE", new=True):
            st4, body4 = self._req(
                "POST",
                f"/api/sessions/{self._enc(self.tid)}/queue/{q_done['id']}/send-now",
                {},
            )
            self.assertEqual(st4, 403, body4)
            self.assertEqual(body4["code"], "demo_mode")

        # 409 antigravity read-only
        st5, body5 = self._req(
            "POST",
            f"/api/sessions/{self._enc('antigravity:ide-1')}/queue/q_deadbeef0000/send-now",
            {},
        )
        self.assertEqual(st5, 409, body5)
        self.assertEqual(body5["code"], "read_only")


if __name__ == "__main__":
    unittest.main()
