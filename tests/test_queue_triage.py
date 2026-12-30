"""Tests for the server-backed Smart Queue Triage (wp-06a.6 Phase 1).

Unit tests cover :mod:`queue_triage` (enqueue / peek / priority order, atomic
disk persistence across reload, batch claim, defer/undefer with auto-expiry,
cancel, the zero-token context preamble and ready-callback selection). HTTP
integration tests run the real ``WolfeDenHandler`` over an ephemeral localhost
server against ``queue_triage_routes`` (human + agent-bearer auth, demo
fencing, URL-encoded session ids, error mapping). A final regression class
proves ``_drain_parent_callback_queue`` skips a deferred callback and drains
the next ready one without losing the deferred item.

Hermetic: ``install_test_sandbox()`` runs before any backend import, and the
HTTP harness points ``WOLFEPACK_THREAD_QUEUES_PATH`` at a per-test temp file.
"""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.parse
from collections import deque
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover - only when run as a bare script
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from tests import _isolation

install_test_sandbox = _isolation.install_test_sandbox
install_test_sandbox()

import queue_triage  # noqa: E402
import server as _server  # noqa: E402


FIN_TS = "2026-12-22T00:00:00Z"


def _callback_item(
    pid: str,
    message: str,
    *,
    child_id: str = "harness:beta-x",
    turn_seq: int = 1,
    **extra,
) -> dict:
    """A raw parent-wake callback dict shaped like ``_enqueue_parent_callback``'s input."""
    item = {
        "child_id": child_id,
        "parent_id": pid,
        "turn_seq": turn_seq,
        "finished_at": FIN_TS,
        "message": message,
        "sender": "beta_callback",
        "status": "done",
    }
    item.update(extra)
    return item


class _FakeSrv:
    """Minimal stand-in for the server module's parent-wake collections.

    ``queue_triage`` reaches the wake state only through ``getattr`` (the module
    never imports ``server``), so a duck-typed object is enough and the unit
    tests stay independent of the live server state.
    """

    def __init__(self) -> None:
        self._PARENT_WAKE_LOCK = threading.RLock()
        self._PARENT_WAKE_QUEUES: dict = {}
        self._PARENT_WAKE_QUEUED_KEYS: set = set()

    def add_callback(self, pid: str, item: dict) -> str:
        with self._PARENT_WAKE_LOCK:
            q = self._PARENT_WAKE_QUEUES.setdefault(pid, deque())
            q.append(item)
            qid = queue_triage.callback_item_id(item)
            self._PARENT_WAKE_QUEUED_KEYS.add(
                (pid, item.get("child_id"), item.get("turn_seq"), item.get("finished_at"))
            )
        return qid


class _QueueTriageTestCase(unittest.TestCase):
    """Base: an empty persisted store and empty in-memory state around each test."""

    def setUp(self) -> None:
        queue_triage._reset_queue_triage_state()
        self.addCleanup(queue_triage._reset_queue_triage_state)


# ---------------------------------------------------------------------------
# Unit: enqueue / peek / priority
# ---------------------------------------------------------------------------


class TestEnqueueAndPeek(_QueueTriageTestCase):
    def test_enqueue_then_peek(self):
        tid = "harness:qt-enqueue"
        item = queue_triage.enqueue_message(
            tid, "first message", sender="alpha", priority="high", metadata={"k": "v"}
        )
        self.assertRegex(item["id"], r"^q_[0-9a-f]{12}$")
        self.assertEqual(item["thread_id"], tid)
        self.assertEqual(item["source"], "composer")
        self.assertEqual(item["status"], "queued")
        self.assertEqual(item["sender"], "alpha")
        self.assertEqual(item["priority"], "high")
        self.assertEqual(item["metadata"], {"k": "v"})
        self.assertEqual(item["defer_reason"], "")
        self.assertIsNone(item["defer_until"])
        self.assertTrue(item["created_at"].endswith("Z"))
        peeked = queue_triage.peek_queue(tid)
        self.assertTrue(peeked["ok"])
        self.assertEqual(peeked["counts"]["total"], 1)
        self.assertEqual(peeked["composer"][0]["id"], item["id"])
        self.assertTrue(peeked["preamble"].startswith("[Queue Triage: 1 queued, 0 deferred]"))

    def test_peek_empty_thread(self):
        peeked = queue_triage.peek_queue("harness:qt-peek-empty")
        self.assertEqual(peeked["composer"], [])
        self.assertEqual(peeked["callbacks"], [])
        self.assertEqual(peeked["items"], [])
        self.assertEqual(peeked["preamble"], "")
        self.assertEqual(
            peeked["counts"],
            {"total": 0, "queued": 0, "deferred": 0, "composer": 0, "callbacks": 0},
        )

    def test_priority_order_in_claim(self):
        tid = "harness:qt-prio"
        queue_triage.enqueue_message(tid, "normal one", priority="normal")
        queue_triage.enqueue_message(tid, "low one", priority="low")
        queue_triage.enqueue_message(tid, "high one", priority="high")
        claimed = queue_triage.batch_claim(tid, max_items=3)["claimed"]
        self.assertEqual([it["text"] for it in claimed], ["high one", "normal one", "low one"])

    def test_fifo_within_same_priority(self):
        tid = "harness:qt-fifo"
        for i in range(3):
            queue_triage.enqueue_message(tid, f"m{i}", priority="normal")
        claimed = queue_triage.batch_claim(tid, max_items=3)["claimed"]
        self.assertEqual([it["text"] for it in claimed], ["m0", "m1", "m2"])

    def test_invalid_priority_falls_back_to_normal(self):
        item = queue_triage.enqueue_message("harness:qt-prio2", "x", priority="urgent")
        self.assertEqual(item["priority"], "normal")

    def test_blank_text_rejected(self):
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message("harness:qt-blank", "")
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message("harness:qt-blank", "   ")
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message("harness:qt-blank", None)

    def test_blank_thread_id_rejected(self):
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message("", "x")

    def test_long_text_truncated(self):
        item = queue_triage.enqueue_message(
            "harness:qt-trunc", "a" * (queue_triage.MAX_TEXT_LEN + 500)
        )
        self.assertEqual(len(item["text"]), queue_triage.MAX_TEXT_LEN)

    def test_metadata_roundtrip_and_rejection(self):
        tid = "harness:qt-meta"
        item = queue_triage.enqueue_message(tid, "x", metadata={"kind": "note"})
        self.assertEqual(item["metadata"], {"kind": "note"})
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message(tid, "y", metadata="not-a-dict")
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message(
                tid, "z", metadata={"blob": "a" * (queue_triage.MAX_METADATA_BYTES + 10)}
            )

    def test_claimed_hidden_by_default(self):
        tid = "harness:qt-claimed"
        item = queue_triage.enqueue_message(tid, "claim me")
        queue_triage.batch_claim(tid, item_ids=[item["id"]])
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], 0)
        peeked = queue_triage.peek_queue(tid, include_claimed=True)
        self.assertEqual(peeked["counts"]["total"], 1)
        self.assertEqual(peeked["composer"][0]["status"], "claimed")

    def test_concurrent_enqueues_are_serialised(self):
        tid = "harness:qt-concurrent"
        errors: list = []

        def _worker(n: int) -> None:
            try:
                for i in range(10):
                    queue_triage.enqueue_message(tid, f"w{n}-m{i}")
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], 40)


# ---------------------------------------------------------------------------
# Unit: atomic disk persistence
# ---------------------------------------------------------------------------


class TestPersistence(_QueueTriageTestCase):
    def test_enqueue_writes_disk(self):
        tid = "harness:qt-persist"
        queue_triage.enqueue_message(tid, "persisted message")
        path = queue_triage.resolve_queue_path()
        self.assertTrue(path.exists())
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], queue_triage.SCHEMA_VERSION)
        self.assertIn(tid, raw["threads"])
        self.assertEqual(raw["threads"][tid][0]["text"], "persisted message")

    def test_items_survive_a_fresh_reload(self):
        tid = "harness:qt-reload"
        queue_triage.enqueue_message(tid, "before restart")
        # Simulate a fresh process: drop the in-memory store, force a disk reload.
        with queue_triage._QUEUE_LOCK:
            queue_triage._thread_queues.clear()
            queue_triage._loaded = False
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], 1)
        self.assertEqual(peeked["composer"][0]["text"], "before restart")

    def test_corrupt_file_does_not_clobber_or_crash(self):
        path = queue_triage.resolve_queue_path()
        path.write_text("{not json", encoding="utf-8")
        with queue_triage._QUEUE_LOCK:
            queue_triage._thread_queues.clear()
            queue_triage._loaded = False
        peeked = queue_triage.peek_queue("harness:qt-corrupt")
        self.assertEqual(peeked["counts"]["total"], 0)
        # The store still works after a corrupt load, and the next write is valid JSON.
        item = queue_triage.enqueue_message("harness:qt-corrupt", "still works")
        self.assertEqual(item["text"], "still works")
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("harness:qt-corrupt", raw["threads"])

    def test_queue_cap_enforced(self):
        tid = "harness:qt-cap"
        for i in range(queue_triage.MAX_THREAD_QUEUE_ITEMS):
            queue_triage.enqueue_message(tid, f"m{i}")
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message(tid, "overflow")

    def test_queue_cap_prunes_claimed_to_make_room(self):
        tid = "harness:qt-cap-prune"
        n = queue_triage.MAX_THREAD_QUEUE_ITEMS
        for i in range(n):
            queue_triage.enqueue_message(tid, f"m{i}")
        queue_triage.batch_claim(tid, max_items=1)  # mark one claimed
        new_item = queue_triage.enqueue_message(tid, "fresh")
        self.assertEqual(new_item["text"], "fresh")
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], n)


# ---------------------------------------------------------------------------
# Unit: batch_claim (composer side)
# ---------------------------------------------------------------------------


class TestBatchClaim(_QueueTriageTestCase):
    def test_claim_max_items(self):
        tid = "harness:qt-claim1"
        for i in range(4):
            queue_triage.enqueue_message(tid, f"m{i}")
        result = queue_triage.batch_claim(tid, max_items=2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["claimed_count"], 2)
        self.assertEqual(len(result["claimed"]), 2)
        self.assertEqual(result["remaining_counts"]["composer"], 2)
        self.assertIn("m0", result["combined_text"])
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], 2)

    def test_claim_explicit_item_ids(self):
        tid = "harness:qt-claim2"
        first = queue_triage.enqueue_message(tid, "first")
        queue_triage.enqueue_message(tid, "second")
        third = queue_triage.enqueue_message(tid, "third")
        result = queue_triage.batch_claim(tid, item_ids=[third["id"], first["id"]])
        self.assertEqual(result["claimed_count"], 2)
        self.assertEqual([it["text"] for it in result["claimed"]], ["third", "first"])
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual([it["text"] for it in peeked["composer"]], ["second"])

    def test_missing_ids_are_skipped(self):
        tid = "harness:qt-claim3"
        item = queue_triage.enqueue_message(tid, "only one")
        result = queue_triage.batch_claim(tid, item_ids=[item["id"], "q_deadbeefdead"])
        self.assertEqual(result["claimed_count"], 1)

    def test_claimed_items_cannot_be_claimed_twice(self):
        tid = "harness:qt-claim4"
        item = queue_triage.enqueue_message(tid, "once")
        queue_triage.batch_claim(tid, item_ids=[item["id"]])
        again = queue_triage.batch_claim(tid, item_ids=[item["id"]])
        self.assertEqual(again["claimed_count"], 0)

    def test_max_items_clamped(self):
        tid = "harness:qt-claim5"
        for i in range(30):
            queue_triage.enqueue_message(tid, f"m{i}")
        result = queue_triage.batch_claim(tid, max_items=999)
        self.assertEqual(result["claimed_count"], queue_triage.MAX_BATCH_CLAIM)
        # Non-numeric limit falls back to the default of 5.
        result = queue_triage.batch_claim(tid, max_items="nonsense")
        self.assertEqual(result["claimed_count"], queue_triage.DEFAULT_BATCH_CLAIM)

    def test_deferred_items_not_claimed_by_default(self):
        tid = "harness:qt-claim6"
        item = queue_triage.enqueue_message(tid, "hold")
        queue_triage.enqueue_message(tid, "go")
        queue_triage.defer_item(tid, item["id"], reason="wait")
        result = queue_triage.batch_claim(tid, max_items=5)
        self.assertEqual([it["text"] for it in result["claimed"]], ["go"])

    def test_invalid_item_ids_type(self):
        with self.assertRaises(ValueError):
            queue_triage.batch_claim("harness:qt-claim7", item_ids="not-a-list")


# ---------------------------------------------------------------------------
# Unit: defer / undefer / cancel (composer side)
# ---------------------------------------------------------------------------


class TestDeferCancel(_QueueTriageTestCase):
    def test_defer_and_undefer_composer(self):
        tid = "harness:qt-defer-c"
        item = queue_triage.enqueue_message(tid, "hold on")
        res = queue_triage.defer_item(tid, item["id"], reason="later", defer_seconds=300)
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertEqual(res["item"]["defer_reason"], "later")
        self.assertIsNotNone(res["item"]["defer_until"])
        peeked = queue_triage.peek_queue(tid, include_deferred=False)
        self.assertEqual(peeked["counts"]["total"], 0)
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["deferred"], 1)
        res = queue_triage.defer_item(tid, item["id"], undefer=True)
        self.assertTrue(res["undefered"])
        self.assertEqual(res["item"]["status"], "queued")
        self.assertIsNone(res["item"]["defer_until"])
        self.assertEqual(res["item"]["defer_reason"], "")

    def test_indefinite_defer(self):
        tid = "harness:qt-defer-inf"
        item = queue_triage.enqueue_message(tid, "x")
        res = queue_triage.defer_item(tid, item["id"], reason="parked")
        self.assertIsNone(res["item"]["defer_until"])
        self.assertEqual(res["item"]["status"], "deferred")

    def test_defer_validation(self):
        tid = "harness:qt-defer-val"
        item = queue_triage.enqueue_message(tid, "x")
        with self.assertRaises(ValueError):
            queue_triage.defer_item(tid, item["id"], defer_seconds=0)
        with self.assertRaises(ValueError):
            queue_triage.defer_item(tid, item["id"], defer_seconds=-5)
        with self.assertRaises(ValueError):
            queue_triage.defer_item(tid, item["id"], defer_seconds="soon")
        with self.assertRaises(ValueError):
            queue_triage.defer_item(tid, item["id"], defer_until="not-a-date")
        with self.assertRaises(ValueError):
            queue_triage.defer_item(tid, "")

    def test_defer_unknown_item_raises_lookup(self):
        with self.assertRaises(LookupError):
            queue_triage.defer_item("harness:qt-nope", "q_000000000000")

    def test_defer_until_expiry_revives_on_peek(self):
        tid = "harness:qt-expire"
        item = queue_triage.enqueue_message(tid, "expire me")
        queue_triage.defer_item(tid, item["id"], defer_until="2020-01-01T00:00:00Z")
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["queued"], 1)
        self.assertEqual(peeked["counts"]["deferred"], 0)
        self.assertEqual(peeked["composer"][0]["status"], "queued")
        self.assertIsNone(peeked["composer"][0]["defer_until"])
        # The revival is persisted, not just an in-memory view.
        raw = json.loads(queue_triage.resolve_queue_path().read_text(encoding="utf-8"))
        self.assertEqual(raw["threads"][tid][0]["status"], "queued")

    def test_future_defer_until_stays_deferred(self):
        tid = "harness:qt-future"
        item = queue_triage.enqueue_message(tid, "future")
        queue_triage.defer_item(tid, item["id"], defer_until="2999-01-01T00:00:00Z")
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["deferred"], 1)
        self.assertEqual(peeked["composer"][0]["status"], "deferred")

    def test_cancel_composer(self):
        tid = "harness:qt-cancel-c"
        first = queue_triage.enqueue_message(tid, "one")
        queue_triage.enqueue_message(tid, "two")
        res = queue_triage.cancel_item(tid, first["id"])
        self.assertEqual(res["source"], "composer")
        self.assertEqual(res["cancelled"], first["id"])
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual([it["text"] for it in peeked["composer"]], ["two"])
        with self.assertRaises(LookupError):
            queue_triage.cancel_item(tid, first["id"])

    def test_cancel_last_item_clears_thread_entry(self):
        tid = "harness:qt-cancel-last"
        item = queue_triage.enqueue_message(tid, "only")
        queue_triage.cancel_item(tid, item["id"])
        with queue_triage._QUEUE_LOCK:
            self.assertNotIn(tid, queue_triage._thread_queues)
        path = queue_triage.resolve_queue_path()
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn(tid, raw.get("threads", {}))


# ---------------------------------------------------------------------------
# Unit: select_next_ready_callback
# ---------------------------------------------------------------------------


class TestSelectNextReadyCallback(unittest.TestCase):
    def test_skips_deferred_and_pops_ready(self):
        q = deque()
        a = {"message": "A", "deferred": True}
        b = {"message": "B"}
        q.extend([a, b])
        self.assertIs(queue_triage.select_next_ready_callback(q), b)
        self.assertEqual(list(q), [a])

    def test_all_deferred_returns_none_and_keeps_items(self):
        a = {"message": "A", "deferred": True}
        q = deque([a])
        self.assertIsNone(queue_triage.select_next_ready_callback(q))
        self.assertIs(q[0], a)

    def test_expired_defer_until_is_revived_and_popped(self):
        a = {"message": "A", "defer_until": "2020-01-01T00:00:00Z"}
        q = deque([a])
        popped = queue_triage.select_next_ready_callback(q)
        self.assertIs(popped, a)
        self.assertIsNone(a["defer_until"])
        self.assertFalse(a["deferred"])
        self.assertEqual(a["defer_reason"], "")
        self.assertEqual(len(q), 0)

    def test_future_defer_until_stays(self):
        a = {"message": "A", "defer_until": "2999-01-01T00:00:00Z"}
        q = deque([a])
        self.assertIsNone(queue_triage.select_next_ready_callback(q))
        self.assertEqual(len(q), 1)
        self.assertEqual(a["defer_until"], "2999-01-01T00:00:00Z")

    def test_empty_deque_returns_none(self):
        self.assertIsNone(queue_triage.select_next_ready_callback(deque()))

    def test_non_dict_legacy_item_is_popped(self):
        legacy = "legacy-string-item"
        q = deque([legacy])
        self.assertIs(queue_triage.select_next_ready_callback(q), legacy)
        self.assertEqual(len(q), 0)


# ---------------------------------------------------------------------------
# Unit: callback queue operations (peek / claim / defer / cancel via fake srv)
# ---------------------------------------------------------------------------


class TestCallbackQueueOps(unittest.TestCase):
    def setUp(self):
        queue_triage._reset_queue_triage_state()
        self.addCleanup(queue_triage._reset_queue_triage_state)
        self.srv = _FakeSrv()

    def test_peek_includes_callbacks(self):
        pid = "harness:qt-cb-peek"
        item = _callback_item(pid, "[Beta Completed]\n- Beta: x")
        qid = self.srv.add_callback(pid, item)
        peeked = queue_triage.peek_queue(pid, srv=self.srv)
        self.assertEqual(peeked["counts"]["callbacks"], 1)
        self.assertEqual(peeked["counts"]["total"], 1)
        shown = peeked["callbacks"][0]
        self.assertEqual(shown["id"], qid)
        self.assertEqual(shown["source"], "callback")
        self.assertEqual(shown["sender"], "beta_callback")
        self.assertEqual(shown["text"], "[Beta Completed]\n- Beta: x")
        self.assertEqual(shown["child_id"], "harness:beta-x")
        self.assertEqual(shown["status"], "queued")

    def test_peek_include_deferred_false_hides_deferred_callbacks(self):
        pid = "harness:qt-cb-hide"
        item = _callback_item(pid, "cb")
        self.srv.add_callback(pid, item)
        queue_triage.defer_item(pid, queue_triage.callback_item_id(item), reason="hold", srv=self.srv)
        peeked = queue_triage.peek_queue(pid, srv=self.srv)
        self.assertEqual(peeked["counts"]["callbacks"], 1)
        self.assertEqual(peeked["counts"]["deferred"], 1)
        peeked = queue_triage.peek_queue(pid, srv=self.srv, include_deferred=False)
        self.assertEqual(peeked["counts"]["callbacks"], 0)
        self.assertEqual(peeked["counts"]["total"], 0)

    def test_batch_claim_pops_callbacks_and_discards_dedup_key(self):
        pid = "harness:qt-cb-claim"
        a = _callback_item(pid, "cb A", child_id="harness:beta-a", turn_seq=1)
        self.srv.add_callback(pid, a)
        queue_triage.enqueue_message(pid, "composer msg")
        result = queue_triage.batch_claim(pid, max_items=5, include_callbacks=True, srv=self.srv)
        self.assertEqual(result["claimed_count"], 2)
        self.assertEqual([it["source"] for it in result["claimed"]], ["composer", "callback"])
        self.assertIn("composer msg", result["combined_text"])
        self.assertIn("cb A", result["combined_text"])
        self.assertEqual(len(self.srv._PARENT_WAKE_QUEUES[pid]), 0)
        self.assertNotIn((pid, "harness:beta-a", 1, FIN_TS), self.srv._PARENT_WAKE_QUEUED_KEYS)
        self.assertEqual(result["remaining_counts"]["callbacks"], 0)
        self.assertEqual(result["remaining_counts"]["composer"], 0)

    def test_batch_claim_callbacks_need_srv(self):
        pid = "harness:qt-cb-nosrv"
        item = _callback_item(pid, "cb")
        self.srv.add_callback(pid, item)
        queue_triage.enqueue_message(pid, "composer msg")
        result = queue_triage.batch_claim(pid, max_items=5, include_callbacks=True)
        self.assertEqual(result["claimed_count"], 1)
        self.assertEqual(len(self.srv._PARENT_WAKE_QUEUES[pid]), 1)

    def test_defer_and_undefer_callback(self):
        pid = "harness:qt-cb-defer"
        item = _callback_item(pid, "cb")
        qid = self.srv.add_callback(pid, item)
        res = queue_triage.defer_item(pid, qid, reason="waiting on beta", srv=self.srv)
        self.assertTrue(res["ok"])
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertEqual(res["item"]["defer_reason"], "waiting on beta")
        self.assertTrue(item["deferred"])
        res = queue_triage.defer_item(pid, qid, undefer=True, srv=self.srv)
        self.assertFalse(item["deferred"])
        self.assertEqual(res["item"]["status"], "queued")

    def test_defer_callback_defer_until_expiry(self):
        pid = "harness:qt-cb-secs"
        item = _callback_item(pid, "cb")
        qid = self.srv.add_callback(pid, item)
        queue_triage.defer_item(pid, qid, defer_seconds=60, srv=self.srv)
        self.assertIsNotNone(item["defer_until"])
        queue_triage.defer_item(pid, qid, defer_until="2020-01-01T00:00:00Z", srv=self.srv)
        peeked = queue_triage.peek_queue(pid, srv=self.srv)
        self.assertEqual(peeked["counts"]["queued"], 1)
        self.assertFalse(item["deferred"])
        self.assertIsNone(item["defer_until"])

    def test_cancel_callback_discards_dedup_key(self):
        pid = "harness:qt-cb-cancel"
        item = _callback_item(pid, "cb")
        qid = self.srv.add_callback(pid, item)
        res = queue_triage.cancel_item(pid, qid, srv=self.srv)
        self.assertEqual(res["source"], "callback")
        self.assertEqual(res["cancelled"], qid)
        self.assertEqual(len(self.srv._PARENT_WAKE_QUEUES[pid]), 0)
        self.assertNotIn((pid, "harness:beta-x", 1, FIN_TS), self.srv._PARENT_WAKE_QUEUED_KEYS)
        with self.assertRaises(LookupError):
            queue_triage.cancel_item(pid, qid, srv=self.srv)

    def test_callback_item_id_is_stable_and_prefers_existing(self):
        item = {"message": "x", "queue_id": "cb_" + "a" * 12}
        self.assertEqual(queue_triage.callback_item_id(item), "cb_" + "a" * 12)
        other = {"message": "y"}
        first = queue_triage.callback_item_id(other)
        self.assertRegex(first, r"^cb_[0-9a-f]{12}$")
        self.assertEqual(queue_triage.callback_item_id(other), first)
        self.assertEqual(other["queue_id"], first)
        self.assertEqual(queue_triage.callback_item_id("not-a-dict"), "")


# ---------------------------------------------------------------------------
# Unit: build_queue_context_preamble
# ---------------------------------------------------------------------------


class TestQueueContextPreamble(unittest.TestCase):
    def test_empty_cases(self):
        self.assertEqual(queue_triage.build_queue_context_preamble([]), "")
        self.assertEqual(queue_triage.build_queue_context_preamble(None), "")
        self.assertEqual(
            queue_triage.build_queue_context_preamble(
                [{"source": "composer", "status": "claimed", "text": "done"}]
            ),
            "",
        )

    def test_header_and_preview_lines(self):
        items = [
            {
                "source": "composer",
                "status": "queued",
                "priority": "high",
                "sender": "human",
                "text": "urgent thing",
            },
            {
                "source": "callback",
                "status": "deferred",
                "priority": "normal",
                "sender": "beta_callback",
                "text": "beta done",
            },
        ]
        pre = queue_triage.build_queue_context_preamble(items)
        lines = pre.split("\n")
        self.assertEqual(lines[0], "[Queue Triage: 1 queued, 1 deferred]")
        self.assertEqual(lines[1], "- [composer/queued/high/human] urgent thing")
        self.assertEqual(lines[2], "- [callback/deferred/normal/beta_callback] beta done")

    def test_overflow_shows_remaining_count(self):
        items = [{"source": "composer", "status": "queued", "text": f"m{i}"} for i in range(12)]
        pre = queue_triage.build_queue_context_preamble(items, max_preview_items=4)
        lines = pre.split("\n")
        self.assertEqual(lines[0], "[Queue Triage: 12 queued, 0 deferred]")
        self.assertEqual(len(lines), 6)  # header + 4 previews + overflow line
        self.assertEqual(lines[5], "... and 8 more")

    def test_long_text_is_flattened_and_cut(self):
        items = [{"source": "composer", "status": "queued", "text": "word " * 60}]
        pre = queue_triage.build_queue_context_preamble(items)
        preview = pre.split("\n")[1]
        self.assertTrue(preview.endswith("..."))
        prefix = "- [composer/queued/normal/human] "
        self.assertTrue(preview.startswith(prefix))
        self.assertLessEqual(len(preview), len(prefix) + queue_triage.PREVIEW_TEXT_LEN)


# ---------------------------------------------------------------------------
# HTTP integration: real WolfeDenHandler over an ephemeral localhost server
# ---------------------------------------------------------------------------


class _QueueHttpHarness(unittest.TestCase):
    """Spins up a real ``WolfeDenServer`` on an ephemeral port per test."""

    ENV_KEYS = (
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_THREAD_QUEUES_PATH",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        tmpdir = tempfile.TemporaryDirectory(prefix="queue-triage-http-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = pathlib.Path(tmpdir.name).resolve()
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_THREAD_QUEUES_PATH"] = str(self.tmp / "thread-queues.json")
        self.addCleanup(self._restore_env)
        self.addCleanup(self._reset_state)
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
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _reset_state(self):
        queue_triage._reset_queue_triage_state()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _teardown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self._server_thread.join(timeout=5)
        except Exception:
            pass
        for p in reversed(self._patchers):
            try:
                p.stop()
            except Exception:
                pass

    # -- request helpers -----------------------------------------------------

    @staticmethod
    def _enc(tid: str) -> str:
        return urllib.parse.quote(str(tid), safe="")

    def _queue_path(self, tid: str) -> str:
        return f"/api/sessions/{self._enc(tid)}/queue"

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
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
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed

    def _human(self):
        return {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}

    def _auth(self, token):
        return {"Authorization": "Bearer " + str(token)}

    def _enqueue(self, tid: str, text: str, **kw) -> dict:
        status, body = self._req(
            "POST", self._queue_path(tid), {"text": text, **kw}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        return body["item"]


class TestQueueHttpRoutes(_QueueHttpHarness):
    def test_get_empty_queue(self):
        status, body = self._req("GET", self._queue_path("harness:qt-http-empty"), headers=self._human())
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["counts"]["total"], 0)

    def test_enqueue_peek_roundtrip(self):
        tid = "harness:qt-http-roundtrip"
        item = self._enqueue(tid, "hello queue", priority="high", sender="tester", metadata={"kind": "note"})
        self.assertEqual(item["priority"], "high")
        self.assertEqual(item["sender"], "tester")
        self.assertEqual(item["metadata"], {"kind": "note"})
        self.assertRegex(item["id"], r"^q_[0-9a-f]{12}$")
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(status, 200, body)
        # thread_id comes back decoded even though the path was percent-encoded.
        self.assertEqual(body["thread_id"], tid)
        self.assertEqual(
            body["counts"],
            {"total": 1, "queued": 1, "deferred": 0, "composer": 1, "callbacks": 0},
        )
        self.assertEqual(body["composer"][0]["text"], "hello queue")
        self.assertIn("[Queue Triage: 1 queued, 0 deferred]", body["preamble"])

    def test_peek_query_params(self):
        tid = "harness:qt-http-params"
        first = self._enqueue(tid, "first")
        self._enqueue(tid, "second")
        status, body = self._req(
            "POST", f"{self._queue_path(tid)}/{first['id']}/defer", {"reason": "hold"}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(body["counts"]["total"], 2)
        self.assertEqual(body["counts"]["deferred"], 1)
        status, body = self._req("GET", self._queue_path(tid) + "?include_deferred=0", headers=self._human())
        self.assertEqual(body["counts"]["total"], 1)
        self.assertEqual(body["counts"]["deferred"], 0)
        status, body = self._req(
            "POST", self._queue_path(tid) + "/batch-claim", {"max_items": 1}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["claimed"][0]["text"], "second")
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(body["counts"]["total"], 1)  # claimed hidden by default
        status, body = self._req("GET", self._queue_path(tid) + "?include_claimed=1", headers=self._human())
        self.assertEqual(body["counts"]["total"], 2)

    def test_get_shows_injected_callback(self):
        tid = "harness:qt-http-cb"
        item = _callback_item(tid, "[Beta Completed]\n- Beta: z", child_id="harness:beta-z", turn_seq=7)
        with _server._PARENT_WAKE_LOCK:
            _server._PARENT_WAKE_QUEUES[tid] = deque([item])
            _server._PARENT_WAKE_QUEUED_KEYS.add((tid, "harness:beta-z", 7, FIN_TS))
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["counts"]["callbacks"], 1)
        self.assertEqual(body["callbacks"][0]["child_id"], "harness:beta-z")

    def test_batch_claim_http(self):
        tid = "harness:qt-http-claim"
        for i in range(4):
            self._enqueue(tid, f"m{i}")
        status, body = self._req(
            "POST", self._queue_path(tid) + "/batch-claim", {"max_items": 2}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["claimed_count"], 2)
        self.assertEqual(body["remaining_counts"]["composer"], 2)
        self.assertIn("m0", body["combined_text"])
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(body["counts"]["total"], 2)

    def test_batch_claim_by_ids_http(self):
        tid = "harness:qt-http-claimids"
        first = self._enqueue(tid, "first")
        second = self._enqueue(tid, "second")
        status, body = self._req(
            "POST",
            self._queue_path(tid) + "/batch-claim",
            {"item_ids": [second["id"], first["id"]]},
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["claimed_count"], 2)
        self.assertEqual([it["text"] for it in body["claimed"]], ["second", "first"])
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(body["counts"]["total"], 0)

    def test_batch_claim_include_callbacks_http(self):
        tid = "harness:qt-http-cbclaim"
        self._enqueue(tid, "composer msg")
        cb = _callback_item(tid, "cb msg", child_id="harness:beta-c", turn_seq=3)
        with _server._PARENT_WAKE_LOCK:
            _server._PARENT_WAKE_QUEUES[tid] = deque([cb])
            _server._PARENT_WAKE_QUEUED_KEYS.add((tid, "harness:beta-c", 3, FIN_TS))
        status, body = self._req(
            "POST",
            self._queue_path(tid) + "/batch-claim",
            {"max_items": 5, "include_callbacks": True},
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["claimed_count"], 2)
        self.assertEqual([it["source"] for it in body["claimed"]], ["composer", "callback"])
        self.assertIn("cb msg", body["combined_text"])
        with _server._PARENT_WAKE_LOCK:
            self.assertEqual(len(_server._PARENT_WAKE_QUEUES.get(tid, deque())), 0)
            self.assertNotIn((tid, "harness:beta-c", 3, FIN_TS), _server._PARENT_WAKE_QUEUED_KEYS)

    def test_defer_and_undefer_http(self):
        tid = "harness:qt-http-defer"
        item = self._enqueue(tid, "hold me")
        defer_path = f"{self._queue_path(tid)}/{item['id']}/defer"
        status, body = self._req(
            "POST", defer_path, {"reason": "waiting", "defer_seconds": 300}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["status"], "deferred")
        self.assertEqual(body["item"]["defer_reason"], "waiting")
        self.assertIsNotNone(body["item"]["defer_until"])
        status, body = self._req("GET", self._queue_path(tid) + "?include_deferred=0", headers=self._human())
        self.assertEqual(body["counts"]["total"], 0)
        status, body = self._req("POST", defer_path, {"undefer": True}, headers=self._human())
        self.assertEqual(status, 200, body)
        self.assertTrue(body["undefered"])
        self.assertEqual(body["item"]["status"], "queued")
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(body["counts"]["total"], 1)

    def test_delete_item_http(self):
        tid = "harness:qt-http-delete"
        item = self._enqueue(tid, "delete me")
        status, body = self._req("DELETE", f"{self._queue_path(tid)}/{item['id']}", headers=self._human())
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["source"], "composer")
        status, body = self._req("GET", self._queue_path(tid), headers=self._human())
        self.assertEqual(body["counts"]["total"], 0)

    def test_url_encoded_session_id(self):
        tid = "harness:qt-encoded"
        enc = self._enc(tid)
        self.assertEqual(enc, "harness%3Aqt-encoded")
        status, body = self._req(
            "POST", f"/api/sessions/{enc}/queue", {"text": "via encoded path"}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        # The store key is the decoded thread id...
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], 1)
        # ...and the encoded path reads it back.
        status, body = self._req("GET", f"/api/sessions/{enc}/queue", headers=self._human())
        self.assertEqual(body["composer"][0]["text"], "via encoded path")

    def test_unauthenticated_requests_401(self):
        tid = "harness:qt-http-auth"
        status, body = self._req("GET", self._queue_path(tid), headers={})
        self.assertEqual(status, 401)
        self.assertEqual(body.get("code"), "human_auth_required")
        status, body = self._req("POST", self._queue_path(tid), {"text": "x"}, headers={})
        self.assertEqual(status, 401)
        self.assertEqual(body.get("code"), "human_auth_required")
        status, body = self._req("DELETE", f"{self._queue_path(tid)}/q_000000000000", headers={})
        self.assertEqual(status, 401)
        self.assertEqual(body.get("code"), "human_auth_required")

    def test_invalid_bearer_401(self):
        status, body = self._req(
            "GET",
            self._queue_path("harness:qt-http-auth2"),
            headers={"Authorization": "Bearer " + "deadbeef" * 8},
        )
        self.assertEqual(status, 401)
        self.assertEqual(body.get("code"), "invalid_thread_token")

    def test_agent_bearer_auth(self):
        tid = "harness:qt-agent-http"
        token = _server._issue_thread_token(tid, tier="beta")
        auth = self._auth(token)
        status, body = self._req("GET", self._queue_path(tid), headers=auth)
        self.assertEqual(status, 200, body)
        status, body = self._req("POST", self._queue_path(tid), {"text": "from agent"}, headers=auth)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["text"], "from agent")

    def test_demo_mode_blocks_mutations_allows_reads(self):
        tid = "harness:qt-demo"
        item = self._enqueue(tid, "before demo")
        with mock.patch.object(_server, "DEMO_MODE", new=True):
            status, body = self._req("POST", self._queue_path(tid), {"text": "nope"}, headers=self._human())
            self.assertEqual(status, 403)
            self.assertEqual(body.get("code"), "demo_mode")
            status, body = self._req(
                "DELETE", f"{self._queue_path(tid)}/{item['id']}", headers=self._human()
            )
            self.assertEqual(status, 403)
            self.assertEqual(body.get("code"), "demo_mode")
            # Reads stay available in demo mode (still auth-fenced).
            status, body = self._req("GET", self._queue_path(tid), headers=self._human())
            self.assertEqual(status, 200)
            self.assertEqual(body["counts"]["total"], 1)
        status, body = self._req("POST", self._queue_path(tid), {"text": "ok now"}, headers=self._human())
        self.assertEqual(status, 200)

    def test_unknown_item_404(self):
        tid = "harness:qt-http-404"
        status, body = self._req(
            "POST", f"{self._queue_path(tid)}/q_000000000000/defer", {"reason": "x"}, headers=self._human()
        )
        self.assertEqual(status, 404)
        self.assertEqual(body.get("code"), "not_found")
        status, body = self._req("DELETE", f"{self._queue_path(tid)}/q_000000000000", headers=self._human())
        self.assertEqual(status, 404)
        self.assertEqual(body.get("code"), "not_found")

    def test_bad_body_400(self):
        tid = "harness:qt-http-400"
        item = self._enqueue(tid, "defer-target")
        # Missing / blank text
        status, body = self._req("POST", self._queue_path(tid), {}, headers=self._human())
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "invalid_request")
        status, body = self._req("POST", self._queue_path(tid), {"text": "   "}, headers=self._human())
        self.assertEqual(status, 400)
        # Invalid JSON
        status, body = self._req("POST", self._queue_path(tid), b"{not json", headers=self._human())
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "invalid_body")
        # Non-object JSON
        status, body = self._req("POST", self._queue_path(tid), b"[1, 2]", headers=self._human())
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "invalid_body")
        # Bad defer window
        status, body = self._req(
            "POST", f"{self._queue_path(tid)}/{item['id']}/defer", {"defer_seconds": -1}, headers=self._human()
        )
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "invalid_request")
        status, body = self._req(
            "POST", f"{self._queue_path(tid)}/{item['id']}/defer", {"defer_until": "tomorrow"}, headers=self._human()
        )
        self.assertEqual(status, 400)
        # Bad item_ids type on batch-claim
        status, body = self._req(
            "POST", self._queue_path(tid) + "/batch-claim", {"item_ids": "nope"}, headers=self._human()
        )
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "invalid_request")


# ---------------------------------------------------------------------------
# Regression: the parent-wake drain must skip deferred callbacks, not lose them
# ---------------------------------------------------------------------------


class TestDrainSkipsDeferredCallbacks(unittest.TestCase):
    def setUp(self):
        _server._reset_parent_wake_state()
        queue_triage._reset_queue_triage_state()
        self.addCleanup(_server._reset_parent_wake_state)
        self.addCleanup(queue_triage._reset_queue_triage_state)

    def _queue(self, pid: str, items) -> None:
        with _server._PARENT_WAKE_LOCK:
            q = _server._PARENT_WAKE_QUEUES.setdefault(pid, deque())
            q.extend(items)
            for it in items:
                _server._PARENT_WAKE_QUEUED_KEYS.add(
                    (pid, it.get("child_id"), it.get("turn_seq"), it.get("finished_at"))
                )

    def _drain(self, pid: str):
        delivered = []

        def _fake_deliver(parent, message, *, sender="beta_callback", sender_meta=None):
            delivered.append((parent, message, sender))
            return (True, "")

        with mock.patch.object(_server, "_is_session_busy", return_value=False):
            with mock.patch.object(
                _server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver
            ):
                result = _server._drain_parent_callback_queue(pid)
        return result, delivered

    def test_drain_skips_deferred_and_delivers_ready(self):
        pid = "harness:qt-drain-skip"
        a = _callback_item(pid, "[Beta Completed]\n- Beta: A", child_id="harness:beta-a", turn_seq=1)
        b = _callback_item(pid, "[Beta Completed]\n- Beta: B", child_id="harness:beta-b", turn_seq=2)
        self._queue(pid, [a, b])
        qid_a = queue_triage.callback_item_id(a)
        res = queue_triage.defer_item(pid, qid_a, reason="hold", srv=_server)
        self.assertEqual(res["item"]["status"], "deferred")

        result, delivered = self._drain(pid)
        self.assertEqual(result, {"drained": 1, "queued": 1})
        self.assertEqual(delivered, [(pid, "[Beta Completed]\n- Beta: B", "beta_callback")])
        with _server._PARENT_WAKE_LOCK:
            q = _server._PARENT_WAKE_QUEUES.get(pid)
            self.assertIsNotNone(q)
            self.assertEqual(len(q), 1)
            self.assertIs(q[0], a)
            self.assertTrue(a.get("deferred"))
            self.assertEqual(a.get("defer_reason"), "hold")
            # The delivered item's dedup key was discarded; the deferred one was kept.
            self.assertNotIn((pid, "harness:beta-b", 2, FIN_TS), _server._PARENT_WAKE_QUEUED_KEYS)
            self.assertIn((pid, "harness:beta-a", 1, FIN_TS), _server._PARENT_WAKE_QUEUED_KEYS)

    def test_drain_all_deferred_reports_reason_and_keeps_items(self):
        pid = "harness:qt-drain-all"
        a = _callback_item(pid, "A", child_id="harness:beta-a", turn_seq=1)
        b = _callback_item(pid, "B", child_id="harness:beta-b", turn_seq=2)
        self._queue(pid, [a, b])
        for it in (a, b):
            queue_triage.defer_item(
                pid, queue_triage.callback_item_id(it), reason="hold", srv=_server
            )
        with mock.patch.object(_server, "_is_session_busy", return_value=False):
            result = _server._drain_parent_callback_queue(pid)
        self.assertEqual(result, {"drained": 0, "queued": 2, "reason": "all_deferred"})
        with _server._PARENT_WAKE_LOCK:
            self.assertEqual(len(_server._PARENT_WAKE_QUEUES[pid]), 2)
            self.assertTrue(a.get("deferred"))
            self.assertTrue(b.get("deferred"))

    def test_drain_without_deferrals_still_works(self):
        pid = "harness:qt-drain-plain"
        a = _callback_item(pid, "plain A", child_id="harness:beta-a", turn_seq=1)
        self._queue(pid, [a])
        result, delivered = self._drain(pid)
        self.assertEqual(result, {"drained": 1, "queued": 0})
        self.assertEqual(delivered, [(pid, "plain A", "beta_callback")])
        with _server._PARENT_WAKE_LOCK:
            self.assertNotIn(pid, _server._PARENT_WAKE_QUEUES)
            self.assertNotIn((pid, "harness:beta-a", 1, FIN_TS), _server._PARENT_WAKE_QUEUED_KEYS)


# ---------------------------------------------------------------------------
# Unit: Send Now / Send Later delivery modes & live update_item (wp-06a.43)
# ---------------------------------------------------------------------------


class TestSendNowSendLater(_QueueTriageTestCase):
    def test_enqueue_defaults_to_send_now(self):
        tid = "harness:qt-sn-default"
        item = queue_triage.enqueue_message(tid, "default mode")
        self.assertEqual(item["delivery_mode"], "send_now")
        self.assertEqual(item["delivery_state"], "queued_next_turn")
        self.assertEqual(item["delivery_label"], "Sending on next turn")
        self.assertEqual(item["status"], "queued")

    def test_enqueue_send_later_holds_and_skips_auto_claim(self):
        tid = "harness:qt-sl-hold"
        held = queue_triage.enqueue_message(tid, "hold this", delivery_mode="send_later")
        ready = queue_triage.enqueue_message(tid, "send this", delivery_mode="send_now")
        self.assertEqual(held["delivery_mode"], "send_later")
        self.assertEqual(held["status"], "deferred")
        self.assertEqual(held["delivery_state"], "held_send_later")
        self.assertEqual(held["delivery_label"], "Held (Send Later)")
        self.assertIsNone(held["defer_until"])

        claimed = queue_triage.batch_claim(tid, max_items=5)
        self.assertEqual([it["id"] for it in claimed["claimed"]], [ready["id"]])
        self.assertEqual(claimed["claimed"][0]["delivery_state"], "delivering")
        self.assertEqual(claimed["claimed"][0]["delivery_label"], "Sending now...")

        # Held item remains untouched and deferred.
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["deferred"], 1)
        self.assertEqual(peeked["composer"][0]["id"], held["id"])
        self.assertEqual(peeked["composer"][0]["delivery_state"], "held_send_later")

    def test_enqueue_rejects_invalid_delivery_mode(self):
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message("harness:qt-sl-bad", "hi", delivery_mode="whenever")
        with self.assertRaises(ValueError):
            queue_triage.enqueue_message("harness:qt-sl-bad", "hi", delivery_mode="")

    def test_update_item_edit_prompt_and_toggle_modes(self):
        tid = "harness:qt-update-toggle"
        item = queue_triage.enqueue_message(tid, "initial prompt", delivery_mode="send_now")

        # Switch to send_later with timed hold.
        res = queue_triage.update_item(tid, item["id"], delivery_mode="send_later", defer_seconds=600)
        self.assertTrue(res["ok"])
        self.assertEqual(res["item"]["delivery_mode"], "send_later")
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertEqual(res["item"]["delivery_state"], "held_send_later")
        self.assertEqual(res["item"]["delivery_label"], "Held (Send Later)")
        self.assertIsNotNone(res["item"]["defer_until"])
        saved_defer_until = res["item"]["defer_until"]

        # Edit prompt only: preserves hold and defer_until.
        res = queue_triage.update_item(tid, item["id"], prompt="edited while held")
        self.assertEqual(res["item"]["text"], "edited while held")
        self.assertEqual(res["item"]["delivery_mode"], "send_later")
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertEqual(res["item"]["defer_until"], saved_defer_until)

        # Toggle back to send_now: clears hold and deferral, ready for next turn.
        res = queue_triage.update_item(tid, item["id"], delivery_mode="send_now")
        self.assertEqual(res["item"]["text"], "edited while held")
        self.assertEqual(res["item"]["delivery_mode"], "send_now")
        self.assertEqual(res["item"]["status"], "queued")
        self.assertIsNone(res["item"]["defer_until"])
        self.assertEqual(res["item"]["defer_reason"], "")
        self.assertEqual(res["item"]["delivery_state"], "queued_next_turn")
        self.assertEqual(res["item"]["delivery_label"], "Sending on next turn")

        claimed = queue_triage.batch_claim(tid, max_items=1)
        self.assertEqual([it["text"] for it in claimed["claimed"]], ["edited while held"])

    def test_update_item_survives_disk_reload(self):
        tid = "harness:qt-update-reload"
        item = queue_triage.enqueue_message(tid, "before edit")
        queue_triage.update_item(
            tid, item["id"], prompt="after edit", delivery_mode="send_later"
        )
        with queue_triage._QUEUE_LOCK:
            queue_triage._thread_queues.clear()
            queue_triage._loaded = False

        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["deferred"], 1)
        reloaded = peeked["composer"][0]
        self.assertEqual(reloaded["text"], "after edit")
        self.assertEqual(reloaded["delivery_mode"], "send_later")
        self.assertEqual(reloaded["delivery_state"], "held_send_later")
        self.assertEqual(reloaded["delivery_label"], "Held (Send Later)")

    def test_update_item_validation_and_conflicts(self):
        tid = "harness:qt-update-err"
        item = queue_triage.enqueue_message(tid, "valid")

        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"])
        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"], prompt="")
        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"], prompt="   ")
        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"], prompt=123)
        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"], delivery_mode="someday")
        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"], delivery_mode="send_now", defer_seconds=30)
        with self.assertRaises(ValueError):
            queue_triage.update_item(tid, item["id"], defer_seconds=-10)
        with self.assertRaises(LookupError):
            queue_triage.update_item(tid, "q_000000000000", prompt="nope")

        # Claimed -> QueueConflictError.
        queue_triage.batch_claim(tid, item_ids=[item["id"]])
        with self.assertRaises(queue_triage.QueueConflictError):
            queue_triage.update_item(tid, item["id"], prompt="too late")

        # Delivered -> QueueConflictError + delivered delivery_state.
        delivered = queue_triage.confirm_delivered(tid, item["id"])
        self.assertEqual(delivered["item"]["delivery_state"], "delivered")
        self.assertEqual(delivered["item"]["delivery_label"], "Delivered")
        with self.assertRaises(queue_triage.QueueConflictError):
            queue_triage.update_item(tid, item["id"], delivery_mode="send_later")

        # Cancelled -> QueueConflictError.
        cancelled_item = queue_triage.enqueue_message(tid, "was cancelled")
        with queue_triage._QUEUE_LOCK:
            for it in queue_triage._thread_queues[tid]:
                if it["id"] == cancelled_item["id"]:
                    it["status"] = "cancelled"
        with self.assertRaises(queue_triage.QueueConflictError):
            queue_triage.update_item(tid, cancelled_item["id"], prompt="cannot edit")

    def test_legacy_deferred_item_maps_to_held_send_later(self):
        tid = "harness:qt-legacy-deferred"
        path = queue_triage.resolve_queue_path()
        path.write_text(
            json.dumps({
                "version": 1,
                "threads": {
                    tid: [{
                        "id": "q_111111111111",
                        "thread_id": tid,
                        "source": "composer",
                        "sender": "human",
                        "text": "legacy held",
                        "priority": "normal",
                        "status": "deferred",
                        "defer_reason": "later",
                        "defer_until": None,
                        "metadata": {},
                    }]
                },
            }),
            encoding="utf-8",
        )
        with queue_triage._QUEUE_LOCK:
            queue_triage._thread_queues.clear()
            queue_triage._loaded = False
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["deferred"], 1)
        item = peeked["composer"][0]
        self.assertEqual(item["delivery_mode"], "send_later")
        self.assertEqual(item["delivery_state"], "held_send_later")
        self.assertEqual(item["delivery_label"], "Held (Send Later)")


class TestQueueSendNowLaterHttp(_QueueHttpHarness):
    def test_post_send_later_and_patch_toggle_roundtrip(self):
        tid = "harness:qt-http-sl"
        status, body = self._req(
            "POST",
            self._queue_path(tid),
            {"text": "draft later", "delivery_mode": "send_later"},
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        item_id = body["item"]["id"]
        self.assertEqual(body["item"]["delivery_mode"], "send_later")
        self.assertEqual(body["item"]["delivery_state"], "held_send_later")
        self.assertEqual(body["item"]["delivery_label"], "Held (Send Later)")

        # Auto batch-claim skips held item.
        status, claimed = self._req(
            "POST", self._queue_path(tid) + "/batch-claim", {"max_items": 5}, headers=self._human()
        )
        self.assertEqual(status, 200, claimed)
        self.assertEqual(claimed["claimed_count"], 0)

        # PATCH edits prompt via `prompt` and preserves send_later hold.
        patch_path = f"{self._queue_path(tid)}/{item_id}"
        status, body = self._req(
            "PATCH", patch_path, {"prompt": "revised draft"}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["text"], "revised draft")
        self.assertEqual(body["item"]["delivery_mode"], "send_later")

        # PATCH promotes send_later -> send_now.
        status, body = self._req(
            "PATCH", patch_path, {"delivery_mode": "send_now"}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["delivery_mode"], "send_now")
        self.assertEqual(body["item"]["status"], "queued")
        self.assertEqual(body["item"]["delivery_state"], "queued_next_turn")
        self.assertEqual(body["item"]["delivery_label"], "Sending on next turn")

        # PATCH supports `text` alias as well.
        status, body = self._req(
            "PATCH", patch_path, {"text": "final text"}, headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["item"]["text"], "final text")

        # Claim now picks it up; subsequent PATCH returns 409 conflict.
        status, claimed = self._req(
            "POST", self._queue_path(tid) + "/batch-claim", {"max_items": 1}, headers=self._human()
        )
        self.assertEqual(status, 200, claimed)
        self.assertEqual(claimed["claimed_count"], 1)
        self.assertEqual(claimed["claimed"][0]["text"], "final text")
        self.assertEqual(claimed["claimed"][0]["delivery_state"], "delivering")

        status, err = self._req(
            "PATCH", patch_path, {"prompt": "too late"}, headers=self._human()
        )
        self.assertEqual(status, 409, err)
        self.assertEqual(err.get("code"), "conflict")

        # Delivered item also returns 409 conflict.
        queue_triage.confirm_delivered(tid, item_id)
        status, err = self._req(
            "PATCH", patch_path, {"delivery_mode": "send_later"}, headers=self._human()
        )
        self.assertEqual(status, 409, err)
        self.assertEqual(err.get("code"), "conflict")

    def test_patch_errors_auth_and_demo_mode(self):
        tid = "harness:qt-http-patch-err"
        item = self._enqueue(tid, "editable")
        patch_path = f"{self._queue_path(tid)}/{item['id']}"

        # Unauthenticated -> 401
        status, body = self._req("PATCH", patch_path, {"prompt": "x"}, headers={})
        self.assertEqual(status, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")

        # Demo mode -> 403
        with mock.patch.object(_server, "DEMO_MODE", new=True):
            status, body = self._req("PATCH", patch_path, {"prompt": "x"}, headers=self._human())
            self.assertEqual(status, 403, body)
            self.assertEqual(body.get("code"), "demo_mode")

        # Unknown item -> 404
        status, body = self._req(
            "PATCH", f"{self._queue_path(tid)}/q_000000000000", {"prompt": "x"}, headers=self._human()
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "not_found")

        # Bad input -> 400
        status, body = self._req("PATCH", patch_path, {}, headers=self._human())
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "invalid_request")
        status, body = self._req("PATCH", patch_path, {"prompt": "   "}, headers=self._human())
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "invalid_request")
        status, body = self._req("PATCH", patch_path, {"delivery_mode": "invalid"}, headers=self._human())
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "invalid_request")
        status, body = self._req("PATCH", patch_path, b"{bad json", headers=self._human())
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "invalid_body")
        status, body = self._req("POST", self._queue_path(tid), {"text": "x", "delivery_mode": "bad"}, headers=self._human())
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "invalid_request")


if __name__ == "__main__":  # pragma: no cover
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    unittest.main(verbosity=2)