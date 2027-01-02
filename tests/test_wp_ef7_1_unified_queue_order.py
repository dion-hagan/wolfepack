"""Comprehensive unit & HTTP tests for wp-ef7.1:
Human-First Unified Queue Order, Reorder API & Enriched Source Metadata.

Covers:
1. Human ``q_*`` beats normal ``cb_*`` and ``ob_*`` by default in ``peek_queue``
   and ``server._drain_parent_callback_queue`` (callback stays queued for the
   next turn).
2. Explicit ``high``-priority callback still beats a normal human item when no
   manual drag order overrides it, while a normal callback behind that human
   item stays queued (no leapfrogging during callback batching).
3. ``POST /api/sessions/<id>/queue/reorder`` persists ``custom_order`` across
   process reloads, lets users drag a ``cb_*`` ahead of ``q_*`` (proven in
   ``_drain_parent_callback_queue`` and ``drain_thread_composer_queue``),
   auto-prunes stale IDs, and atomically resumes/holds items dragged across
   the Held divider (``resume_ids`` / ``hold_ids`` across ``q_*``, ``cb_*``,
   and ``ob_*``).
4. Enriched ``source_kind``, ``source_label``, ``can_edit``,
   ``can_interrupt_send``, and ``order_index`` metadata on human, Bridge
   (``Bridge · @handle`` / ``Bridge · #proj`` / ``Bridge``), Beta
   (``Beta · <name>`` / ``Beta``), and outbox (``Child update``) items.
5. Interrupt reservation hook (``srv._is_interrupt_reserved``) causes
   ``peek_next_drain_candidate``, ``_drain_parent_callback_queue``, and
   ``drain_thread_composer_queue`` to yield immediately.
6. HTTP demo-mode refusal (``403 demo_mode``), auth enforcement (``401``), and
   bad-body validation (``400``) on ``/queue/reorder``.
"""

from __future__ import annotations

import collections
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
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

import callback_wiring as _cw  # noqa: E402
import composer_queue_drain  # noqa: E402
import queue_triage  # noqa: E402
import server as _server  # noqa: E402


def _make_cb(
    parent_id: str,
    child_id: str,
    message: str,
    *,
    sender: str = "beta_callback",
    sender_meta: dict | None = None,
    priority: str = "normal",
    finished_at: str = "2027-01-02T00:00:01Z",
    turn_seq: int = 1,
    deferred: bool = False,
) -> dict:
    item = {
        "parent_id": parent_id,
        "child_id": child_id,
        "message": message,
        "sender": sender,
        "priority": priority,
        "finished_at": finished_at,
        "turn_seq": turn_seq,
        "deferred": deferred,
    }
    if sender_meta is not None:
        item["sender_meta"] = dict(sender_meta)
    return item


class _BaseQueueTest(unittest.TestCase):
    def setUp(self):
        self._orig_path = os.environ.get(queue_triage.QUEUE_PATH_ENV)
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wp-ef7-1-")
        self.addCleanup(self._tmpdir.cleanup)
        os.environ[queue_triage.QUEUE_PATH_ENV] = str(
            pathlib.Path(self._tmpdir.name) / "thread-queues.json"
        )
        queue_triage._reset_queue_triage_state()
        composer_queue_drain._reset_drain_state()
        _server._reset_parent_wake_state()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        composer_queue_drain._reset_drain_state()
        queue_triage._reset_queue_triage_state()
        _server._reset_parent_wake_state()
        if self._orig_path is None:
            os.environ.pop(queue_triage.QUEUE_PATH_ENV, None)
        else:
            os.environ[queue_triage.QUEUE_PATH_ENV] = self._orig_path

    def _enqueue_cb_on_server(self, pid: str, cb: dict) -> str:
        with _server._PARENT_WAKE_LOCK:
            q = _server._PARENT_WAKE_QUEUES.setdefault(pid, collections.deque())
            q.append(cb)
            _server._PARENT_WAKE_QUEUED_KEYS.add(
                (pid, cb.get("child_id"), cb.get("turn_seq"), cb.get("finished_at"))
            )
        return queue_triage.callback_item_id(cb)


class TestHumanFirstDefaultOrder(_BaseQueueTest):
    def test_human_beats_callback_and_outbox_in_peek_queue(self):
        tid = "harness:ef7-order"
        # Callback and outbox arrive EARLIER than human message.
        cb = _make_cb(tid, "harness:beta-1", "cb early", finished_at="2027-01-02T00:00:01Z")
        cb_id = self._enqueue_cb_on_server(tid, cb)
        ob_rec = {
            "dedup_id": "cb-ef7-outbox-1",
            "child_id": "harness:beta-ob",
            "original_parent_id": tid,
            "target_id": tid,
            "decision": "deliver_original",
            "state": "pending",
            "message": "ob earliest",
            "created_at": "2027-01-02T00:00:00Z",
        }
        ob_id = queue_triage._outbox_item_id(ob_rec["dedup_id"])
        q_item = queue_triage.enqueue_message(tid, "human latest", now="2027-01-02T00:00:05Z")

        peeked = queue_triage.peek_queue(
            tid, srv=_server, include_outbox=True, outbox_records=[ob_rec]
        )
        self.assertEqual(
            [it["id"] for it in peeked["items"]],
            [q_item["id"], cb_id, ob_id],
        )

        head = queue_triage.peek_next_drain_candidate(tid, srv=_server)
        self.assertIsNotNone(head)
        self.assertEqual(head["id"], q_item["id"])
        self.assertEqual(head["kind"], "composer")
        self.assertEqual(head["source_kind"], "human")

    def test_drain_parent_callback_queue_drains_human_first(self):
        pid = "harness:ef7-drain-human"
        cb = _make_cb(pid, "harness:beta-drain", "bg update", finished_at="2027-01-02T00:00:01Z")
        cb_id = self._enqueue_cb_on_server(pid, cb)
        q_item = queue_triage.enqueue_message(pid, "human reply", now="2027-01-02T00:00:05Z")

        delivered = []

        def _fake_deliver(tid, text, sender="beta_callback", sender_meta=None):
            delivered.append((tid, text, sender))
            return True, ""

        with mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_list_sessions", return_value=[{"id": pid}]), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver):
            res1 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(res1["reason"], "human_first")
            self.assertEqual(res1["composer_drained"], 1)
            self.assertEqual(res1["queued"], 1)
            self.assertEqual(delivered, [(pid, "human reply", "human")])
            # Callback stays queued for the subsequent turn.
            self.assertEqual(len(_server._PARENT_WAKE_QUEUES[pid]), 1)
            self.assertEqual(queue_triage.callback_item_id(_server._PARENT_WAKE_QUEUES[pid][0]), cb_id)

            # Second turn drains the callback.
            res2 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(res2["drained"], 1)
            self.assertEqual(res2["queued"], 0)
            self.assertEqual(delivered[1], (pid, "bg update", "beta_callback"))
        self.assertEqual(queue_triage.peek_queue(pid)["composer"], [])
        self.assertEqual(q_item["status"], "queued")

    def test_high_priority_callback_beats_normal_human_without_batching_normal_cb(self):
        pid = "harness:ef7-high-cb"
        cb_high = _make_cb(
            pid, "harness:beta-hi", "urgent escalation",
            priority="high", finished_at="2027-01-02T00:00:02Z", turn_seq=1,
        )
        cb_normal = _make_cb(
            pid, "harness:beta-norm", "routine note",
            priority="normal", finished_at="2027-01-02T00:00:01Z", turn_seq=2,
        )
        cb_hi_id = self._enqueue_cb_on_server(pid, cb_high)
        cb_norm_id = self._enqueue_cb_on_server(pid, cb_normal)
        q_item = queue_triage.enqueue_message(pid, "normal human", now="2027-01-02T00:00:03Z")

        peeked = queue_triage.peek_queue(pid, srv=_server)
        self.assertEqual(
            [it["id"] for it in peeked["items"]],
            [cb_hi_id, q_item["id"], cb_norm_id],
        )

        delivered = []

        def _fake_deliver(tid, text, sender="beta_callback", sender_meta=None):
            delivered.append((text, sender))
            return True, ""

        with mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_list_sessions", return_value=[{"id": pid}]), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver):
            # Turn 1: ONLY high-priority callback drains; normal callback must NOT jump human!
            res1 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(res1["drained"], 1)
            self.assertEqual(res1["queued"], 1)
            self.assertEqual(delivered, [("urgent escalation", "beta_callback")])

            # Turn 2: Human drains before normal callback!
            res2 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(res2["reason"], "human_first")
            self.assertEqual(res2["composer_drained"], 1)
            self.assertEqual(delivered[1], ("normal human", "human"))

            # Turn 3: Normal callback drains last!
            res3 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(res3["drained"], 1)
            self.assertEqual(delivered[2], ("routine note", "beta_callback"))


class TestCustomOrderAndInterruptHook(_BaseQueueTest):
    def test_dragged_callback_ahead_of_human_persists_and_drains_first(self):
        pid = "harness:ef7-drag-cb"
        cb = _make_cb(pid, "harness:beta-drag", "dragged bridge", sender="bridge_reply")
        cb_id = self._enqueue_cb_on_server(pid, cb)
        q_item = queue_triage.enqueue_message(pid, "human wait", now="2027-01-02T00:00:01Z")

        res = queue_triage.reorder_queue(
            pid, [cb_id, q_item["id"], "q_deadbeef0000"], srv=_server
        )
        self.assertEqual([it["id"] for it in res["items"]], [cb_id, q_item["id"]])
        self.assertEqual(res["items"][0]["order_index"], 0)
        self.assertEqual(res["items"][1]["order_index"], 1)

        # Persisted on disk (stale q_deadbeef0000 auto-pruned).
        raw = json.loads(queue_triage.resolve_queue_path().read_text(encoding="utf-8"))
        self.assertEqual(raw["custom_orders"][pid], [cb_id, q_item["id"]])

        # Simulate process reload.
        queue_triage._loaded = False
        queue_triage._thread_queues.clear()
        queue_triage._custom_orders.clear()
        reloaded = queue_triage.peek_queue(pid, srv=_server)
        self.assertEqual([it["id"] for it in reloaded["items"]], [cb_id, q_item["id"]])

        # composer_queue_drain yields when callback is dragged ahead of human.
        sched_calls = []
        with mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_list_sessions", return_value=[{"id": pid}]), \
             mock.patch.object(_server, "_schedule_parent_queue_drain", side_effect=lambda t, delay_sec=0.0: sched_calls.append(t)):
            cd_res = composer_queue_drain.drain_thread_composer_queue(pid, srv=_server)
            self.assertEqual(cd_res["drained"], 0)
            self.assertEqual(cd_res["reason"], "callback_ahead")
            self.assertEqual(sched_calls, [pid])

        # _drain_parent_callback_queue honors dragged order and delivers callback FIRST.
        delivered = []

        def _fake_deliver(tid, text, sender="beta_callback", sender_meta=None):
            delivered.append((text, sender))
            return True, ""

        with mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_list_sessions", return_value=[{"id": pid}]), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver):
            r1 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(r1["drained"], 1)
            self.assertEqual(delivered, [("dragged bridge", "bridge_reply")])
            r2 = _server._drain_parent_callback_queue(pid)
            self.assertEqual(r2["reason"], "human_first")
            self.assertEqual(delivered[1], ("human wait", "human"))

    def test_interrupt_reservation_yields_all_drainers(self):
        pid = "harness:ef7-reserved"
        self._enqueue_cb_on_server(pid, _make_cb(pid, "harness:beta-r", "wait"))
        queue_triage.enqueue_message(pid, "human wait")

        with mock.patch.object(_server, "_is_interrupt_reserved", create=True, return_value=True):
            self.assertIsNone(queue_triage.peek_next_drain_candidate(pid, srv=_server))
            self.assertEqual(
                _server._drain_parent_callback_queue(pid)["reason"],
                "interrupt_reserved",
            )
            self.assertEqual(
                composer_queue_drain.drain_thread_composer_queue(pid, srv=_server)["reason"],
                "interrupt_reserved",
            )

    def test_enriched_source_metadata_on_all_kinds(self):
        tid = "harness:ef7-meta"
        cb_bridge_handle = _make_cb(
            tid, "harness:br-1", "hi from lux", sender="bridge_reply",
            sender_meta={"kind": "bridge_reply", "from_handle": "@lux"},
            turn_seq=1,
        )
        cb_bridge_proj = _make_cb(
            tid, "harness:br-2", "hi from proj", sender="bridge_dispatch",
            sender_meta={"from_project_slug": "beatstash"},
            turn_seq=2,
        )
        cb_bridge_bare = _make_cb(
            tid, "harness:br-3", "hi bare bridge", sender="bridge_reply",
            turn_seq=3,
        )
        cb_beta_named = _make_cb(
            tid, "harness:bt-1", "done named", sender="beta_callback",
            sender_meta={"beta_label": "Forge"},
            turn_seq=4,
        )
        cb_beta_bare = _make_cb(
            tid, "harness:bt-2", "done bare", sender="beta_callback",
            turn_seq=5,
        )
        ids = {
            "bh": self._enqueue_cb_on_server(tid, cb_bridge_handle),
            "bp": self._enqueue_cb_on_server(tid, cb_bridge_proj),
            "bb": self._enqueue_cb_on_server(tid, cb_bridge_bare),
            "bn": self._enqueue_cb_on_server(tid, cb_beta_named),
            "bx": self._enqueue_cb_on_server(tid, cb_beta_bare),
        }
        q_item = queue_triage.enqueue_message(tid, "my msg")
        ob_rec = {
            "dedup_id": "cb-meta-ob",
            "original_parent_id": tid,
            "target_id": tid,
            "decision": "deliver_original",
            "state": "pending",
            "message": "ob",
        }
        ob_id = queue_triage._outbox_item_id("cb-meta-ob")

        peeked = queue_triage.peek_queue(
            tid, srv=_server, include_outbox=True, outbox_records=[ob_rec]
        )
        by_id = {it["id"]: it for it in peeked["items"]}

        self.assertEqual(by_id[q_item["id"]]["source_kind"], "human")
        self.assertEqual(by_id[q_item["id"]]["source_label"], "You")
        self.assertTrue(by_id[q_item["id"]]["can_edit"])
        self.assertTrue(by_id[q_item["id"]]["can_interrupt_send"])
        self.assertIsNone(by_id[q_item["id"]]["order_index"])

        self.assertEqual(by_id[ids["bh"]]["source_kind"], "bridge")
        self.assertEqual(by_id[ids["bh"]]["source_label"], "Bridge · @lux")
        self.assertFalse(by_id[ids["bh"]]["can_edit"])
        self.assertTrue(by_id[ids["bh"]]["can_interrupt_send"])

        self.assertEqual(by_id[ids["bp"]]["source_kind"], "bridge")
        self.assertEqual(by_id[ids["bp"]]["source_label"], "Bridge · #beatstash")

        self.assertEqual(by_id[ids["bb"]]["source_kind"], "bridge")
        self.assertEqual(by_id[ids["bb"]]["source_label"], "Bridge")

        self.assertEqual(by_id[ids["bn"]]["source_kind"], "beta_callback")
        self.assertEqual(by_id[ids["bn"]]["source_label"], "Beta · Forge")
        self.assertFalse(by_id[ids["bn"]]["can_edit"])
        self.assertTrue(by_id[ids["bn"]]["can_interrupt_send"])

        self.assertEqual(by_id[ids["bx"]]["source_kind"], "beta_callback")
        self.assertEqual(by_id[ids["bx"]]["source_label"], "Beta")

        self.assertEqual(by_id[ob_id]["source_kind"], "outbox")
        self.assertEqual(by_id[ob_id]["source_label"], "Child update")
        self.assertFalse(by_id[ob_id]["can_edit"])
        self.assertFalse(by_id[ob_id]["can_interrupt_send"])


class TestReorderHttpRoute(unittest.TestCase):
    ENV_KEYS = (
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_THREAD_QUEUES_PATH",
        "WOLFEPACK_PROJECTS_DIR",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        tmpdir = tempfile.TemporaryDirectory(prefix="wp-ef7-1-http-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = pathlib.Path(tmpdir.name).resolve()
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_THREAD_QUEUES_PATH"] = str(self.tmp / "thread-queues.json")
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        self.addCleanup(self._restore_env)
        queue_triage._reset_queue_triage_state()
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

        self.parent = "harness:ef7-http"
        res = _cw.enqueue_child_done(
            {
                "child_id": "harness:beta-ef7-http",
                "parent_id": self.parent,
                "turn_seq": 1,
                "finished_at": "2027-01-02T00:00:00Z",
                "message": "outbox child finished",
                "sender": "beta_callback",
                "status": "done",
            },
            state_dir=self.projects_dir,
            sessions_provider=lambda: [{"id": self.parent, "status": "busy", "archived": False}],
        )
        self.assertTrue(res.get("queued"), res)
        self.ob_id = queue_triage._outbox_item_id(res["dedup_id"])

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

    def test_reorder_atomic_resume_hold_and_persistence(self):
        pid = self.parent
        q_ready = queue_triage.enqueue_message(pid, "ready human")
        q_held = queue_triage.enqueue_message(pid, "held human", delivery_mode="send_later")
        cb = _make_cb(pid, "harness:beta-h", "cb ready")
        with _server._PARENT_WAKE_LOCK:
            _server._PARENT_WAKE_QUEUES.setdefault(pid, collections.deque()).append(cb)
        cb_id = queue_triage.callback_item_id(cb)

        path = f"/api/sessions/{self._enc(pid)}/queue/reorder"
        status, body = self._req(
            "POST",
            path,
            {
                "item_ids": [cb_id, q_held["id"], q_ready["id"], self.ob_id],
                "resume_ids": [q_held["id"]],
                "hold_ids": [q_ready["id"], self.ob_id],
            },
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        # Ready items sort first in dragged order (cb_id, q_held), held items last (q_ready, ob_id).
        self.assertEqual(
            [it["id"] for it in body["items"]],
            [cb_id, q_held["id"], q_ready["id"], self.ob_id],
        )
        by_id = {it["id"]: it for it in body["items"]}
        self.assertEqual(by_id[q_held["id"]]["status"], "queued")
        self.assertEqual(by_id[q_held["id"]]["delivery_mode"], "send_now")
        self.assertEqual(by_id[q_ready["id"]]["status"], "deferred")
        self.assertEqual(by_id[q_ready["id"]]["delivery_mode"], "send_later")
        self.assertEqual(by_id[self.ob_id]["status"], "deferred")

        # Hold callback & resume outbox via second reorder call.
        status2, body2 = self._req(
            "POST",
            path,
            {
                "item_ids": [q_held["id"], self.ob_id, cb_id, q_ready["id"]],
                "resume_ids": [self.ob_id],
                "hold_ids": [cb_id],
            },
        )
        self.assertEqual(status2, 200, body2)
        by_id2 = {it["id"]: it for it in body2["items"]}
        self.assertEqual(by_id2[cb_id]["status"], "deferred")
        self.assertEqual(by_id2[self.ob_id]["status"], "queued")

    def test_reorder_validation_errors_and_auth_and_demo_refusal(self):
        path = f"/api/sessions/{self._enc(self.parent)}/queue/reorder"

        # Missing auth -> 401
        st, body = self._req("POST", path, {"item_ids": []}, headers={})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")

        # Non-list item_ids -> 400
        st, body = self._req("POST", path, {"item_ids": "q_1234567890ab"})
        self.assertEqual(st, 400, body)
        self.assertEqual(body.get("code"), "invalid_request")

        # Oversized item_ids -> 400
        st, body = self._req("POST", path, {"item_ids": [f"q_{i:012x}" for i in range(501)]})
        self.assertEqual(st, 400, body)
        self.assertEqual(body.get("code"), "invalid_request")

        # Conflicting resume_ids + hold_ids -> 400
        st, body = self._req(
            "POST", path,
            {"item_ids": ["q_1234567890ab"], "resume_ids": ["q_1234567890ab"], "hold_ids": ["q_1234567890ab"]},
        )
        self.assertEqual(st, 400, body)

        # Demo mode -> 403 demo_mode
        with mock.patch.object(_server, "DEMO_MODE", new=True):
            st, body = self._req("POST", path, {"item_ids": []})
            self.assertEqual(st, 403, body)
            self.assertEqual(body.get("code"), "demo_mode")


if __name__ == "__main__":
    unittest.main()
