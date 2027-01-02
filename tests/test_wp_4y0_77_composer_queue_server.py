"""Hermetic tests for wp-4y0.77: composer queue message swallowing & FIFO jumps.

Covers:
1. Idempotent enqueue by ``client_msg_id`` / ``local_id``.
2. Strict FIFO ``claim_next_for_drain`` (blocks leapfrogging while head is
   ``claimed``, skips ``send_later``).
3. Concurrent double-delivery prevention via ``claim_for_reply`` (``already_claimed``
   while drain owns item, ``already_delivered`` after confirm).
4. Failure/busy safety via ``release_claim`` preserving original ``created_at``
   and FIFO slot when delivery raises ``RuntimeError`` or returns ``(False, err)``.
5. Shift rotation transfer via ``transfer_thread_queue`` and
   ``drain_thread_composer_queue`` with zero loss and zero duplication.
6. Turn-idle drain when browser is closed + ``peek_queue`` excludes delivered
   items by default.
7. Orphan audit & dry-run-safe reconciliation (never deletes user messages).
8. Route dispatch tests for ``/transfer``, ``/drain``, ``/<item_id>/confirm``,
   ``/api/queue/audit``, and ``/api/queue/reconcile``.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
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
import queue_triage  # noqa: E402
import queue_triage_routes  # noqa: E402


class _FakeSrv:
    def __init__(self, *, sessions=None, busy_ids=None, archived_ids=None, deliver_fn=None, demo=False):
        self.DEMO_MODE = demo
        self._sessions = list(sessions or [])
        self._busy_ids = set(busy_ids or [])
        self._archived_ids = set(archived_ids or [])
        self._deliver_fn = deliver_fn
        self.delivered = []

    def _list_sessions(self):
        return list(self._sessions)

    def _is_session_busy(self, tid, meta=None):
        return str(tid) in self._busy_ids

    def _is_parent_archived(self, meta, cfg=None):
        return str((meta or {}).get("id") or "") in self._archived_ids

    def _resolve_live_shift_leaf_for_session(self, session_id, *, initial_meta=None, sessions=None, max_hops=16):
        by_id = {str(s.get("id")): s for s in (sessions or self._sessions) if isinstance(s, dict)}
        cur = str(session_id)
        seen = {cur}
        for _ in range(max_hops):
            meta = by_id.get(cur) or (initial_meta if cur == str(session_id) else None)
            if not isinstance(meta, dict):
                return {"is_live": False, "target_id": ""}
            rot = str(meta.get("rotated_to") or "").strip()
            if not rot:
                return {"is_live": cur in by_id, "target_id": cur}
            if rot in seen:
                return {"is_live": False, "target_id": ""}
            seen.add(rot)
            cur = rot
        return {"is_live": False, "target_id": ""}

    def _deliver_parent_callback_to_thread(self, tid, text, sender="human"):
        if self._deliver_fn is not None:
            return self._deliver_fn(tid, text, sender=sender)
        self.delivered.append((tid, text, sender))
        return True, ""


class _FakeHandler:
    def __init__(self, body=None, *, auth_ok=True):
        import io
        import json

        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        self._raw = raw
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.auth_ok = auth_ok
        self.status = None
        self.payload = None

    def _read_json_body(self, max_bytes=200_000):
        import json

        return json.loads(self._raw.decode("utf-8"))

    def _drain_unread_body(self, max_bytes=200_000):
        pass

    def _require_authenticated_caller(self, drain_body=False):
        if not self.auth_ok:
            self._json(401, {"ok": False, "code": "human_auth_required"})
            return None
        return {"role": "human"}

    def _json(self, status, payload):
        self.status = status
        self.payload = payload


class _ComposerQueueServerTestCase(unittest.TestCase):
    def setUp(self):
        self._orig_path = os.environ.get(queue_triage.QUEUE_PATH_ENV)
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wp-4y0-77-")
        self.addCleanup(self._tmpdir.cleanup)
        os.environ[queue_triage.QUEUE_PATH_ENV] = str(pathlib.Path(self._tmpdir.name) / "thread-queues.json")
        queue_triage._reset_queue_triage_state()
        composer_queue_drain._reset_drain_state()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        composer_queue_drain._reset_drain_state()
        queue_triage._reset_queue_triage_state()
        if self._orig_path is None:
            os.environ.pop(queue_triage.QUEUE_PATH_ENV, None)
        else:
            os.environ[queue_triage.QUEUE_PATH_ENV] = self._orig_path


class TestIdempotentEnqueueAndFifo(_ComposerQueueServerTestCase):
    def test_idempotent_enqueue_by_client_msg_id_and_local_id(self):
        tid = "harness:idem-1"
        first = queue_triage.enqueue_message(
            tid, "hello once", metadata={"client_msg_id": "cm_abc123", "local_id": "loc_1"}
        )
        dup_client = queue_triage.enqueue_message(
            tid, "hello twice", metadata={"client_msg_id": "cm_abc123"}
        )
        dup_local = queue_triage.enqueue_message(
            tid, "hello thrice", metadata={"local_id": "loc_1"}
        )
        self.assertEqual(dup_client["id"], first["id"])
        self.assertEqual(dup_local["id"], first["id"])
        self.assertEqual(dup_client["text"], "hello once")

        peek = queue_triage.peek_queue(tid)
        self.assertEqual(len(peek["composer"]), 1)

        # After confirmed delivery, re-enqueuing same id creates a new item
        queue_triage.confirm_delivered(tid, first["id"])
        after = queue_triage.enqueue_message(tid, "fresh send", metadata={"client_msg_id": "cm_abc123"})
        self.assertNotEqual(after["id"], first["id"])

    def test_claim_next_for_drain_strict_fifo_and_skips_send_later(self):
        tid = "harness:fifo-1"
        queue_triage.enqueue_message(
            tid, "hold me", delivery_mode="send_later", now="2026-12-22T00:00:01Z"
        )
        first = queue_triage.enqueue_message(tid, "first", now="2026-12-22T00:00:02Z")
        second = queue_triage.enqueue_message(tid, "second", now="2026-12-22T00:00:03Z")

        claimed_1 = queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:10Z")
        self.assertIsNotNone(claimed_1)
        self.assertEqual(claimed_1["id"], first["id"])

        # While head is unconfirmed claimed, nothing may leapfrog
        blocked = queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:11Z")
        self.assertIsNone(blocked)

        # After confirm, second becomes eligible
        queue_triage.confirm_delivered(tid, first["id"], now="2026-12-22T00:00:12Z")
        claimed_2 = queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:13Z")
        self.assertIsNotNone(claimed_2)
        self.assertEqual(claimed_2["id"], second["id"])

        # send_later remains untouched
        queue_triage.confirm_delivered(tid, second["id"], now="2026-12-22T00:00:14Z")
        self.assertIsNone(queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:15Z"))
        peek = queue_triage.peek_queue(tid, include_deferred=True)
        self.assertEqual([it["text"] for it in peek["composer"]], ["hold me"])

    def test_peek_queue_excludes_delivered_by_default(self):
        tid = "harness:peek-deliv"
        one = queue_triage.enqueue_message(tid, "done item")
        two = queue_triage.enqueue_message(tid, "pending item")
        queue_triage.confirm_delivered(tid, one["id"])

        default_peek = queue_triage.peek_queue(tid)
        self.assertEqual([it["id"] for it in default_peek["composer"]], [two["id"]])

        with_deliv = queue_triage.peek_queue(tid, include_delivered=True)
        self.assertEqual({it["id"] for it in with_deliv["composer"]}, {one["id"], two["id"]})


class TestConcurrencyAndRelease(_ComposerQueueServerTestCase):
    def test_claim_for_reply_prevents_double_delivery(self):
        tid = "harness:race-1"
        item = queue_triage.enqueue_message(
            tid, "single delivery", metadata={"client_msg_id": "cm_race", "local_id": "loc_race"}, now="2026-12-22T00:00:01Z"
        )
        # Missing id
        self.assertEqual(queue_triage.claim_for_reply(tid, "nope")["state"], "not_found")

        # Server drain claims head
        claimed = queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:02Z")
        self.assertEqual(claimed["id"], item["id"])

        # Concurrent reply sees already_claimed
        res_race = queue_triage.claim_for_reply(tid, "cm_race", now="2026-12-22T00:00:03Z")
        self.assertEqual(res_race["state"], "already_claimed")

        # Confirm delivered -> reply sees already_delivered
        queue_triage.confirm_delivered(tid, item["id"], now="2026-12-22T00:00:04Z")
        res_done = queue_triage.claim_for_reply(tid, "loc_race", now="2026-12-22T00:00:05Z")
        self.assertEqual(res_done["state"], "already_delivered")

    def test_release_claim_preserves_created_at_and_fifo_slot(self):
        tid = "harness:rel-1"
        first = queue_triage.enqueue_message(tid, "first", now="2026-12-22T00:00:01Z")
        second = queue_triage.enqueue_message(tid, "second", now="2026-12-22T00:00:02Z")

        claimed = queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:05Z")
        self.assertEqual(claimed["id"], first["id"])

        released = queue_triage.release_claim(tid, first["id"], error="busy: try later", now="2026-12-22T00:00:06Z")
        self.assertIsNotNone(released)
        self.assertEqual(released["status"], "queued")
        self.assertEqual(released["created_at"], "2026-12-22T00:00:01Z")
        self.assertEqual(released["requeue_count"], 1)
        self.assertEqual(released["last_error"], "busy: try later")
        self.assertIsNone(released["claimed_at"])

        # Next claim MUST still return first (not second)
        again = queue_triage.claim_next_for_drain(tid, now="2026-12-22T00:00:07Z")
        self.assertEqual(again["id"], first["id"])
        self.assertNotEqual(again["id"], second["id"])

    def test_drain_runtime_error_and_false_tuple_requeue_without_loss(self):
        tid = "harness:err-1"
        item = queue_triage.enqueue_message(tid, "must not drop", now="2026-12-22T00:00:01Z")

        def _raise_busy(t, text, sender="human"):
            raise RuntimeError("session busy")

        srv_busy = _FakeSrv(deliver_fn=_raise_busy)
        res1 = composer_queue_drain.drain_thread_composer_queue(tid, srv=srv_busy)
        self.assertFalse(res1["ok"])
        self.assertTrue(res1["requeued"])
        self.assertEqual(res1["drained"], 0)

        peek1 = queue_triage.peek_queue(tid)
        self.assertEqual(len(peek1["composer"]), 1)
        self.assertEqual(peek1["composer"][0]["id"], item["id"])
        self.assertEqual(peek1["composer"][0]["last_error"], "session busy")

        def _return_false(t, text, sender="human"):
            return False, "policy_blocked"

        srv_false = _FakeSrv(deliver_fn=_return_false)
        res2 = composer_queue_drain.drain_thread_composer_queue(tid, srv=srv_false)
        self.assertFalse(res2["ok"])
        self.assertTrue(res2["requeued"])
        self.assertEqual(queue_triage.peek_queue(tid)["composer"][0]["requeue_count"], 2)


class TestShiftTransferAndIdleDrain(_ComposerQueueServerTestCase):
    def test_transfer_thread_queue_dedups_and_resets_claimed(self):
        old_tid = "harness:shift-1"
        new_tid = "harness:shift-2"
        one = queue_triage.enqueue_message(
            old_tid, "first", metadata={"client_msg_id": "cm_1"}, now="2026-12-22T00:00:01Z"
        )
        two = queue_triage.enqueue_message(
            old_tid, "second", metadata={"client_msg_id": "cm_2"}, now="2026-12-22T00:00:02Z"
        )
        # Claim `one` before transfer
        queue_triage.claim_next_for_drain(old_tid, now="2026-12-22T00:00:03Z")
        # Already present duplicate on target
        queue_triage.enqueue_message(
            new_tid, "second already here", metadata={"client_msg_id": "cm_2"}, now="2026-12-22T00:00:04Z"
        )

        res = queue_triage.transfer_thread_queue(old_tid, new_tid, now="2026-12-22T00:00:05Z")
        self.assertTrue(res["ok"])
        self.assertEqual(res["moved_count"], 1)
        self.assertEqual(res["items"][0]["id"], one["id"])
        self.assertEqual(res["items"][0]["status"], "queued")
        self.assertEqual(res["items"][0]["thread_id"], new_tid)

        # Source cleaned empty; target has no duplicates
        self.assertEqual(queue_triage.peek_queue(old_tid)["composer"], [])
        dest = queue_triage.peek_queue(new_tid)["composer"]
        self.assertEqual(len(dest), 2)
        self.assertEqual({it["metadata"]["client_msg_id"] for it in dest}, {"cm_1", "cm_2"})
        self.assertNotEqual(two["id"], one["id"])

    def test_drain_follows_shift_rotation_and_delivers_on_idle(self):
        old_tid = "harness:rot-old"
        new_tid = "harness:rot-live"
        item = queue_triage.enqueue_message(old_tid, "hello rotated", now="2026-12-22T00:00:01Z")
        srv = _FakeSrv(
            sessions=[
                {"id": old_tid, "rotated_to": new_tid},
                {"id": new_tid},
            ]
        )
        res = composer_queue_drain.drain_thread_composer_queue(old_tid, srv=srv)
        self.assertTrue(res["ok"])
        self.assertEqual(res["drained"], 1)
        self.assertEqual(res["thread_id"], new_tid)
        self.assertEqual(res["item_id"], item["id"])
        self.assertEqual(srv.delivered, [(new_tid, "hello rotated", "human")])
        # Delivered excluded from default peek
        self.assertEqual(queue_triage.peek_queue(old_tid)["composer"], [])
        self.assertEqual(queue_triage.peek_queue(new_tid)["composer"], [])
        deliv = queue_triage.peek_queue(new_tid, include_delivered=True)["composer"]
        self.assertEqual(deliv[0]["status"], "delivered")


class TestOrphanAuditAndReconcile(_ComposerQueueServerTestCase):
    def test_audit_and_reconcile_dry_run_and_live(self):
        now = "2026-12-22T02:00:00Z"
        idle_item = queue_triage.enqueue_message("harness:idle", "idle msg", now="2026-12-22T01:55:00Z")
        busy_item = queue_triage.enqueue_message("harness:busy", "busy msg", now="2026-12-22T01:55:00Z")
        rot_item = queue_triage.enqueue_message("harness:rot", "rot msg", now="2026-12-22T01:55:00Z")
        miss_item = queue_triage.enqueue_message("harness:missing", "missing msg", now="2026-12-22T01:55:00Z")
        later_item = queue_triage.enqueue_message(
            "harness:idle", "later msg", delivery_mode="send_later", now="2026-12-22T01:55:00Z"
        )
        stale_item = queue_triage.enqueue_message("harness:stale", "stale msg", now="2026-12-22T00:00:00Z")
        queue_triage.claim_next_for_drain("harness:stale", now="2026-12-22T00:00:01Z")

        srv = _FakeSrv(
            sessions=[
                {"id": "harness:idle"},
                {"id": "harness:busy"},
                {"id": "harness:rot", "rotated_to": "harness:live"},
                {"id": "harness:live"},
                {"id": "harness:stale"},
            ],
            busy_ids={"harness:busy"},
        )
        audit = queue_triage.audit_orphaned_items(srv=srv, now=now, stale_age_sec=3600.0)
        by_id = {e["id"]: e for e in audit["items"]}
        self.assertEqual(by_id[idle_item["id"]]["classification"], "ready_idle")
        self.assertEqual(by_id[busy_item["id"]]["classification"], "thread_busy")
        self.assertEqual(by_id[rot_item["id"]]["classification"], "shift_rotated")
        self.assertEqual(by_id[rot_item["id"]]["live_target_id"], "harness:live")
        self.assertEqual(by_id[miss_item["id"]]["classification"], "thread_missing_or_archived")
        self.assertEqual(by_id[later_item["id"]]["classification"], "deferred_send_later")
        self.assertEqual(by_id[stale_item["id"]]["classification"], "stale_claimed")

        # Dry run performs zero mutations
        dry = queue_triage.reconcile_orphaned_items(srv=srv, dry_run=True, now=now)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["transferred_count"], 0)
        self.assertEqual(dry["recovered_count"], 0)
        self.assertEqual(len(queue_triage.peek_queue("harness:rot")["composer"]), 1)

        # Live reconcile transfers rotated & recovers stale, never deletes missing
        live = queue_triage.reconcile_orphaned_items(srv=srv, dry_run=False, now=now)
        self.assertFalse(live["dry_run"])
        self.assertEqual(live["transferred_count"], 1)
        self.assertEqual(live["recovered_count"], 1)
        self.assertEqual(queue_triage.peek_queue("harness:rot")["composer"], [])
        self.assertEqual(queue_triage.peek_queue("harness:live")["composer"][0]["id"], rot_item["id"])
        self.assertEqual(queue_triage.peek_queue("harness:stale")["composer"][0]["status"], "queued")
        self.assertEqual(queue_triage.peek_queue("harness:missing")["composer"][0]["id"], miss_item["id"])


class TestQueueTriageRoutes(_ComposerQueueServerTestCase):
    def test_new_routes_dispatch(self):
        old_tid = "harness:rt-old"
        new_tid = "harness:rt-new"
        item = queue_triage.enqueue_message(old_tid, "route payload")
        srv = _FakeSrv(sessions=[{"id": old_tid, "rotated_to": new_tid}, {"id": new_tid}])

        # GET /api/queue/audit
        h_audit = _FakeHandler()
        handled = queue_triage_routes.handle_get_queue_triage(
            h_audit, "/api/queue/audit", ["api", "queue", "audit"], {}, srv=srv
        )
        self.assertTrue(handled)
        self.assertEqual(h_audit.status, 200)
        self.assertEqual(h_audit.payload["total_actionable"], 1)

        # POST /api/queue/reconcile (dry_run)
        h_rec = _FakeHandler(body={"dry_run": True})
        self.assertTrue(
            queue_triage_routes.handle_post_queue_triage(
                h_rec, "/api/queue/reconcile", ["api", "queue", "reconcile"], {}, srv=srv
            )
        )
        self.assertEqual(h_rec.status, 200)
        self.assertTrue(h_rec.payload["dry_run"])
        self.assertEqual(len(h_rec.payload["actions"]), 1)

        # POST /api/sessions/<id>/queue/transfer
        h_tr = _FakeHandler(body={"target_thread_id": new_tid})
        self.assertTrue(
            queue_triage_routes.handle_post_queue_triage(
                h_tr,
                f"/api/sessions/{old_tid}/queue/transfer",
                ["api", "sessions", old_tid, "queue", "transfer"],
                {},
                srv=srv,
            )
        )
        self.assertEqual(h_tr.status, 200)
        self.assertEqual(h_tr.payload["moved_count"], 1)

        # POST /api/sessions/<id>/queue/drain
        h_dr = _FakeHandler(body={})
        self.assertTrue(
            queue_triage_routes.handle_post_queue_triage(
                h_dr,
                f"/api/sessions/{new_tid}/queue/drain",
                ["api", "sessions", new_tid, "queue", "drain"],
                {},
                srv=srv,
            )
        )
        self.assertEqual(h_dr.status, 200)
        self.assertEqual(h_dr.payload["drained"], 1)

        # POST /api/sessions/<id>/queue/<item_id>/confirm
        item2 = queue_triage.enqueue_message(new_tid, "confirm me")
        h_cf = _FakeHandler(body={"turn_seq": 3})
        self.assertTrue(
            queue_triage_routes.handle_post_queue_triage(
                h_cf,
                f"/api/sessions/{new_tid}/queue/{item2['id']}/confirm",
                ["api", "sessions", new_tid, "queue", item2["id"], "confirm"],
                {},
                srv=srv,
            )
        )
        self.assertEqual(h_cf.status, 200)
        self.assertEqual(h_cf.payload["item"]["status"], "delivered")


if __name__ == "__main__":
    unittest.main()
