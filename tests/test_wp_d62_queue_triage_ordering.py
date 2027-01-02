"""Tests for wp-d62: unified queue-triage ordering + defer/dismiss across the
three record classes -- composer (``q_*``), callback (``cb_*``) and the durable
child-completion outbox (``ob_*``).

Covers the Bead's Done-When:

* the spec ``docs/specs/queue-triage-outbox-ordering.md`` exists and documents
  all three record classes, the exact ordering key and the defer/dismiss
  guarantee (including "the overlay never mutates ``callback-outbox.json``");
* :func:`queue_triage.order_triage_items` orders a mixed composer/callback/outbox
  list deterministically (status -> priority -> record-class band -> created_at
  -> id) without mutating its input;
* :func:`queue_triage.project_outbox_records` is a pure, deterministic projection
  (stable ``ob_<12 hex>`` ids, derived status/priority, dismissed filtered out);
* user ``defer`` (with expiry revival) and ``dismiss`` work for ALL THREE classes
  at the store level and over HTTP, and deferring/dismissing an ``ob_*`` record
  leaves ``callback-outbox.json`` byte-identical;
* full regression of ``tests.test_queue_triage`` and
  ``tests.test_composer_queue_ui`` (run separately by the harness).

Hermetic: ``install_test_sandbox()`` runs before any backend import; the HTTP
harness points ``WOLFEPACK_THREAD_QUEUES_PATH`` and ``WOLFEPACK_PROJECTS_DIR`` at
per-test temp paths.
"""

from __future__ import annotations

import hashlib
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
except ImportError:  # pragma: no cover - only when run as a bare script
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from tests import _isolation

install_test_sandbox = _isolation.install_test_sandbox
install_test_sandbox()

import callback_wiring as _cw  # noqa: E402
import queue_triage  # noqa: E402
import server as _server  # noqa: E402


SPEC_PATH = ROOT / "docs" / "specs" / "queue-triage-outbox-ordering.md"


def _child(parent: str, child: str = "harness:beta-d62", fin: str = "2026-12-28T00:00:00Z") -> dict:
    return {
        "child_id": child,
        "parent_id": parent,
        "turn_seq": 1,
        "finished_at": fin,
        "message": "child finished",
        "sender": "beta_callback",
        "status": "done",
    }


def _busy_sessions(parent: str) -> list:
    return [{"id": parent, "status": "busy", "archived": False}]


# ---------------------------------------------------------------------------
# 1. The spec document
# ---------------------------------------------------------------------------


class TestSpecDoc(unittest.TestCase):
    def test_spec_exists_and_names_all_three_record_classes(self):
        self.assertTrue(SPEC_PATH.exists(), f"missing spec: {SPEC_PATH}")
        text = SPEC_PATH.read_text(encoding="utf-8")
        for needle in ("composer", "callback", "outbox", "q_", "cb_", "ob_"):
            self.assertIn(needle, text, f"spec must mention {needle!r}")

    def test_spec_documents_ordering_rules(self):
        text = SPEC_PATH.read_text(encoding="utf-8")
        for needle in ("status_rank", "priority_rank", "record_class_rank",
                       "created_at", "order_triage_items"):
            self.assertIn(needle, text, f"spec must document ordering key {needle!r}")

    def test_spec_documents_defer_dismiss_and_immutability(self):
        text = SPEC_PATH.read_text(encoding="utf-8")
        for needle in ("defer", "dismiss", "defer_until", "overlay",
                       "callback-outbox.json", "project_outbox_records"):
            self.assertIn(needle, text, f"spec must document {needle!r}")
        # The central guarantee: the overlay never mutates the dedup record.
        self.assertIn("never", text.lower())


# ---------------------------------------------------------------------------
# 2. Pure ordering helper
# ---------------------------------------------------------------------------


class TestOrderTriageItems(unittest.TestCase):
    def _mixed(self):
        return [
            # audit-only outbox: status queued(0), priority low(2), band 2
            {"id": "ob_audit", "record_class": "outbox", "status": "queued",
             "priority": "low", "decision": "skip", "state": "pending",
             "created_at": "2026-01-01T00:00:00Z"},
            # held outbox: status held(1), priority high(0), band 0
            {"id": "ob_hold", "record_class": "outbox", "status": "held",
             "priority": "high", "decision": "hold", "state": "pending",
             "created_at": "2026-01-02T00:00:00Z"},
            # high composer: status queued(0), priority high(0), band 0
            {"id": "q_high", "record_class": "composer", "status": "queued",
             "priority": "high", "created_at": "2026-01-03T00:00:00Z"},
            # deliverable outbox: status queued(0), priority normal(1), band 1
            {"id": "ob_deliver", "record_class": "outbox", "status": "queued",
             "priority": "normal", "decision": "deliver_original", "state": "pending",
             "created_at": "2026-01-04T00:00:00Z"},
            # active callback: status queued(0), priority normal(1), band 1
            {"id": "cb_active", "record_class": "callback", "status": "queued",
             "priority": "normal", "created_at": "2026-01-05T00:00:00Z"},
            # normal composer: status queued(0), priority normal(1), band 1
            {"id": "q_normal", "record_class": "composer", "status": "queued",
             "priority": "normal", "created_at": "2026-01-06T00:00:00Z"},
            # deferred composer: status deferred(2) -> always last
            {"id": "q_deferred", "record_class": "composer", "status": "deferred",
             "priority": "high", "created_at": "2026-01-07T00:00:00Z"},
        ]

    def test_mixed_class_ordering(self):
        ordered = queue_triage.order_triage_items(self._mixed())
        # wp-ef7.1: at equal status and priority, human composer < callback < outbox.
        self.assertEqual([it["id"] for it in ordered], [
            "q_high",                                   # status 0, prio 0
            "q_normal", "cb_active", "ob_deliver",      # status 0, prio 1 (composer < callback < outbox)
            "ob_audit",                                 # status 0, prio 2
            "ob_hold",                                  # status 1
            "q_deferred",                               # status 2
        ])

    def test_deferred_always_last(self):
        items = self._mixed()
        ordered = queue_triage.order_triage_items(items)
        self.assertEqual(ordered[-1]["id"], "q_deferred")

    def test_is_deterministic_and_does_not_mutate_input(self):
        items = self._mixed()
        snapshot = json.dumps(items, sort_keys=True)
        first = [it["id"] for it in queue_triage.order_triage_items(items)]
        second = [it["id"] for it in queue_triage.order_triage_items(items)]
        self.assertEqual(first, second)
        self.assertEqual(json.dumps(items, sort_keys=True), snapshot)
        self.assertEqual(len(items), 7)

    def test_empty_and_non_list(self):
        self.assertEqual(queue_triage.order_triage_items([]), [])
        self.assertEqual(queue_triage.order_triage_items(None), [])

    def test_id_tiebreak_when_created_at_equal(self):
        a = {"id": "q_b", "record_class": "composer", "status": "queued",
             "priority": "normal", "created_at": "2026-01-01T00:00:00Z"}
        b = {"id": "q_a", "record_class": "composer", "status": "queued",
             "priority": "normal", "created_at": "2026-01-01T00:00:00Z"}
        ordered = queue_triage.order_triage_items([a, b])
        self.assertEqual([it["id"] for it in ordered], ["q_a", "q_b"])


# ---------------------------------------------------------------------------
# 3. Pure outbox projection helper
# ---------------------------------------------------------------------------


class TestProjectOutboxRecords(unittest.TestCase):
    def test_maps_all_fields_and_derives_ob_id(self):
        rec = {
            "dedup_id": "cb-abcdef0123456789",
            "child_id": "harness:beta-x",
            "turn_seq": 2,
            "decision": "hold",
            "reason": "no_parent_reference",
            "state": "pending",
            "original_parent_id": "harness:alpha",
            "target_id": "",
            "message": "some message",
            "sender": "beta_callback",
            "created_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:00:00Z",
            "delivery_audit": [{"outcome": "delivered", "dedup_id": "cb-abcdef0123456789"}],
        }
        items = queue_triage.project_outbox_records([rec], thread_id="harness:alpha", overlay={})
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["record_class"], "outbox")
        self.assertEqual(it["source"], "outbox")
        self.assertEqual(it["thread_id"], "harness:alpha")
        self.assertRegex(it["id"], r"^ob_[0-9a-f]{12}$")
        self.assertEqual(it["dedup_id"], rec["dedup_id"])
        self.assertEqual(it["decision"], "hold")
        self.assertEqual(it["reason"], "no_parent_reference")
        self.assertEqual(it["original_parent_id"], "harness:alpha")
        self.assertEqual(it["state"], "pending")
        self.assertEqual(it["delivery_audit"], rec["delivery_audit"])
        self.assertEqual(it["text"], "some message")
        self.assertEqual(it["status"], "held")
        self.assertEqual(it["priority"], "high")
        self.assertTrue(it["can_defer"])
        self.assertTrue(it["can_dismiss"])
        expected_id = "ob_" + hashlib.sha256(rec["dedup_id"].encode("utf-8")).hexdigest()[:12]
        self.assertEqual(it["id"], expected_id)

    def test_ob_id_is_stable_across_calls(self):
        rec = {"dedup_id": "cb-stable", "decision": "deliver_original", "state": "pending"}
        first = queue_triage.project_outbox_records([rec], overlay={})[0]["id"]
        second = queue_triage.project_outbox_records([rec], overlay={})[0]["id"]
        self.assertEqual(first, second)

    def test_missing_fields_fall_back_to_defaults(self):
        rec = {"dedup_id": "cb-bare"}  # minimal audit_view-shaped record
        items = queue_triage.project_outbox_records([rec], overlay={})
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["original_parent_id"], "")
        self.assertEqual(it["delivery_audit"], [])
        self.assertEqual(it["decision"], "")
        self.assertEqual(it["status"], "queued")  # no hold/skip -> active
        self.assertEqual(it["priority"], "normal")

    def test_dismissed_record_is_filtered_out(self):
        rec = {"dedup_id": "cb-dismiss", "decision": "deliver_original", "state": "pending"}
        ob_id = queue_triage._outbox_item_id("cb-dismiss")
        overlay = {ob_id: {"dismissed": True}}
        self.assertEqual(queue_triage.project_outbox_records([rec], overlay=overlay), [])

    def test_overlay_deferral_marks_status_deferred(self):
        rec = {"dedup_id": "cb-defer", "decision": "deliver_original", "state": "pending"}
        ob_id = queue_triage._outbox_item_id("cb-defer")
        overlay = {ob_id: {"deferred": True, "defer_until": None}}
        items = queue_triage.project_outbox_records([rec], overlay=overlay)
        self.assertEqual(items[0]["status"], "deferred")

    def test_expired_overlay_deferral_is_not_applied(self):
        rec = {"dedup_id": "cb-exp", "decision": "deliver_original", "state": "pending"}
        ob_id = queue_triage._outbox_item_id("cb-exp")
        overlay = {ob_id: {"deferred": True, "defer_until": "2020-01-01T00:00:00Z"}}
        items = queue_triage.project_outbox_records(
            [rec], overlay=overlay, now="2026-01-01T00:00:00Z"
        )
        self.assertEqual(items[0]["status"], "queued")

    def test_projection_does_not_mutate_input(self):
        rec = {"dedup_id": "cb-pure", "decision": "hold", "state": "pending"}
        snapshot = json.dumps(rec, sort_keys=True)
        queue_triage.project_outbox_records([rec], overlay={})
        self.assertEqual(json.dumps(rec, sort_keys=True), snapshot)


# ---------------------------------------------------------------------------
# 4. Store-level defer / dismiss for all three classes
# ---------------------------------------------------------------------------


class _StoreBase(unittest.TestCase):
    def setUp(self):
        queue_triage._reset_queue_triage_state()
        self.addCleanup(queue_triage._reset_queue_triage_state)


class TestComposerAndCallbackDeferDismissStillWork(_StoreBase):
    def test_composer_defer_and_cancel(self):
        tid = "d62:composer"
        item = queue_triage.enqueue_message(tid, "hold me")
        res = queue_triage.defer_item(tid, item["id"], reason="later", defer_seconds=300)
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertTrue(res["item"]["can_defer"])
        self.assertTrue(res["item"]["can_dismiss"])
        self.assertEqual(res["item"]["record_class"], "composer")
        queue_triage.cancel_item(tid, item["id"])
        peeked = queue_triage.peek_queue(tid)
        self.assertEqual(peeked["counts"]["total"], 0)

    def test_callback_defer_and_cancel(self):
        from collections import deque
        tid = "d62:callback"
        srv = mock.Mock()
        srv._PARENT_WAKE_LOCK = threading.RLock()
        srv._PARENT_WAKE_QUEUES = {tid: deque()}
        srv._PARENT_WAKE_QUEUED_KEYS = set()
        cb = {"child_id": "harness:beta", "parent_id": tid, "turn_seq": 1,
              "finished_at": "2026-12-28T00:00:00Z", "message": "cb msg",
              "sender": "beta_callback", "status": "done"}
        srv._PARENT_WAKE_QUEUES[tid].append(cb)
        qid = queue_triage.callback_item_id(cb)
        res = queue_triage.defer_item(tid, qid, reason="wait", srv=srv)
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertTrue(res["item"]["can_defer"])
        self.assertTrue(res["item"]["can_dismiss"])
        self.assertEqual(res["item"]["record_class"], "callback")
        queue_triage.cancel_item(tid, qid, srv=srv)
        self.assertEqual(list(srv._PARENT_WAKE_QUEUES[tid]), [])


class TestOutboxStoreDeferDismiss(_StoreBase):
    def setUp(self):
        super().setUp()
        self.rec = {
            "dedup_id": "cb-d62-store",
            "child_id": "harness:beta",
            "turn_seq": 1,
            "decision": "deliver_original",
            "original_parent_id": "d62:outbox",
            "target_id": "d62:outbox",
            "state": "pending",
            "created_at": "2026-01-01T00:00:00Z",
        }
        self.ob_id = queue_triage._outbox_item_id("cb-d62-store")
        self.tid = "d62:outbox"

    def _peek(self, **kw):
        return queue_triage.peek_queue(self.tid, include_outbox=True,
                                       outbox_records=[self.rec], **kw)

    def test_defer_ob_writes_overlay_and_shows_deferred(self):
        res = queue_triage.defer_item(self.tid, self.ob_id, reason="later", defer_seconds=300)
        self.assertTrue(res["ok"])
        self.assertEqual(res["record_class"], "outbox")
        self.assertEqual(res["item"]["status"], "deferred")
        self.assertTrue(res["item"]["can_defer"])
        self.assertTrue(res["item"]["can_dismiss"])
        peeked = self._peek()
        self.assertEqual(peeked["counts"]["outbox"], 1)
        self.assertEqual(peeked["outbox"][0]["status"], "deferred")

    def test_dismiss_ob_hides_from_view(self):
        res = queue_triage.cancel_item(self.tid, self.ob_id)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "outbox")
        self.assertTrue(res["dismissed"])
        peeked = self._peek()
        self.assertEqual(peeked["counts"]["outbox"], 0)
        self.assertEqual(peeked["outbox"], [])

    def test_undefer_ob_restores_record(self):
        queue_triage.defer_item(self.tid, self.ob_id, reason="parked")
        res = queue_triage.defer_item(self.tid, self.ob_id, undefer=True)
        self.assertTrue(res["undefered"])
        peeked = self._peek()
        self.assertEqual(peeked["outbox"][0]["status"], "queued")

    def test_ob_defer_expiry_revives_on_peek(self):
        queue_triage.defer_item(self.tid, self.ob_id, defer_until="2020-01-01T00:00:00Z")
        peeked = self._peek(now="2026-01-01T00:00:00Z")
        self.assertEqual(peeked["outbox"][0]["status"], "queued")
        # The revival is persisted in the overlay, not just the view.
        raw = json.loads(queue_triage.resolve_queue_path().read_text(encoding="utf-8"))
        overlay = raw.get("outbox_overlay", {})
        self.assertFalse(overlay.get(self.ob_id, {}).get("deferred"))

    def test_ob_dismiss_is_persisted(self):
        queue_triage.cancel_item(self.tid, self.ob_id)
        raw = json.loads(queue_triage.resolve_queue_path().read_text(encoding="utf-8"))
        self.assertTrue(raw.get("outbox_overlay", {}).get(self.ob_id, {}).get("dismissed"))

    def test_unknown_composer_id_still_raises_lookup(self):
        with self.assertRaises(LookupError):
            queue_triage.defer_item("d62:nope", "q_000000000000")


class TestOutboxImmutable(unittest.TestCase):
    """Deferring / dismissing an ``ob_*`` record NEVER touches callback-outbox.json."""

    def setUp(self):
        queue_triage._reset_queue_triage_state()
        self.addCleanup(queue_triage._reset_queue_triage_state)
        tmpdir = tempfile.TemporaryDirectory(prefix="d62-immutable-")
        self.addCleanup(tmpdir.cleanup)
        self.state_dir = pathlib.Path(tmpdir.name)
        parent = "harness:alpha-imm"
        res = _cw.enqueue_child_done(
            _child(parent), state_dir=self.state_dir,
            sessions_provider=lambda: _busy_sessions(parent),
        )
        self.assertTrue(res.get("queued"), res)
        self.dedup_id = res["dedup_id"]
        self.ob_id = queue_triage._outbox_item_id(self.dedup_id)
        self.outbox_path = self.state_dir / "callback-outbox.json"
        self.assertTrue(self.outbox_path.exists())
        self.before = self.outbox_path.read_bytes()

    def test_defer_ob_does_not_mutate_outbox(self):
        queue_triage.defer_item("t1", self.ob_id, reason="later", defer_seconds=300)
        self.assertEqual(self.outbox_path.read_bytes(), self.before)

    def test_dismiss_ob_does_not_mutate_outbox(self):
        queue_triage.cancel_item("t1", self.ob_id)
        self.assertEqual(self.outbox_path.read_bytes(), self.before)

    def test_peek_with_outbox_does_not_mutate_outbox(self):
        records = _cw.audit_view(state_dir=self.state_dir)["undelivered"]
        queue_triage.peek_queue("t1", include_outbox=True, outbox_records=records)
        queue_triage.defer_item("t1", self.ob_id, reason="x")
        queue_triage.cancel_item("t1", self.ob_id)
        self.assertEqual(self.outbox_path.read_bytes(), self.before)


# ---------------------------------------------------------------------------
# 5. HTTP routes
# ---------------------------------------------------------------------------


class _OutboxHttpHarness(unittest.TestCase):
    """Real ``WolfeDenServer`` on an ephemeral port + a durable outbox record."""

    ENV_KEYS = (
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_THREAD_QUEUES_PATH",
        "WOLFEPACK_PROJECTS_DIR",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        tmpdir = tempfile.TemporaryDirectory(prefix="d62-http-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = pathlib.Path(tmpdir.name).resolve()
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_THREAD_QUEUES_PATH"] = str(self.tmp / "thread-queues.json")
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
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

        # Seed one durable outbox record routed to a busy parent (defer decision).
        self.parent = "harness:alpha-http"
        res = _cw.enqueue_child_done(
            _child(self.parent), state_dir=self.projects_dir,
            sessions_provider=lambda: _busy_sessions(self.parent),
        )
        self.assertTrue(res.get("queued"), res)
        self.dedup_id = res["dedup_id"]
        self.ob_id = queue_triage._outbox_item_id(self.dedup_id)
        self.outbox_path = self.projects_dir / "callback-outbox.json"
        self.outbox_before = self.outbox_path.read_bytes()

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


class TestOutboxHttpRoutes(_OutboxHttpHarness):
    def test_get_without_include_outbox_unchanged_shape(self):
        status, body = self._req("GET", self._queue_path(self.parent), headers=self._human())
        self.assertEqual(status, 200, body)
        self.assertNotIn("outbox", body["counts"])
        self.assertNotIn("outbox", body)

    def test_get_include_outbox_merges_ob_records(self):
        status, body = self._req(
            "GET", self._queue_path(self.parent) + "?include_outbox=1", headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["counts"]["outbox"], 1)
        self.assertEqual(len(body["outbox"]), 1)
        ob = body["outbox"][0]
        self.assertEqual(ob["id"], self.ob_id)
        self.assertEqual(ob["record_class"], "outbox")
        self.assertTrue(ob["can_defer"])
        self.assertTrue(ob["can_dismiss"])
        # The ob record also appears in the unified ordered items list.
        self.assertIn(self.ob_id, [it["id"] for it in body["items"]])

    def test_http_defer_ob_roundtrip(self):
        status, body = self._req(
            "POST", self._queue_path(self.parent) + f"/{self._enc(self.ob_id)}/defer",
            {"reason": "later", "defer_seconds": 300}, headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["record_class"], "outbox")
        self.assertEqual(body["item"]["status"], "deferred")
        status, body = self._req(
            "GET", self._queue_path(self.parent) + "?include_outbox=1", headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["outbox"][0]["status"], "deferred")
        # The immutable dedup record is untouched.
        self.assertEqual(self.outbox_path.read_bytes(), self.outbox_before)

    def test_http_dismiss_ob_roundtrip(self):
        status, body = self._req(
            "DELETE", self._queue_path(self.parent) + f"/{self._enc(self.ob_id)}",
            headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["source"], "outbox")
        self.assertTrue(body["dismissed"])
        status, body = self._req(
            "GET", self._queue_path(self.parent) + "?include_outbox=1", headers=self._human()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["counts"]["outbox"], 0)
        self.assertEqual(self.outbox_path.read_bytes(), self.outbox_before)

    def test_http_undefer_ob_restores(self):
        self._req("POST", self._queue_path(self.parent) + f"/{self._enc(self.ob_id)}/defer",
                  {"reason": "parked"}, headers=self._human())
        status, body = self._req(
            "POST", self._queue_path(self.parent) + f"/{self._enc(self.ob_id)}/defer",
            {"undefer": True}, headers=self._human(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["undefered"])

    def test_outbox_http_requires_auth(self):
        status, body = self._req(
            "GET", self._queue_path(self.parent) + "?include_outbox=1", headers={}
        )
        self.assertEqual(status, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")


if __name__ == "__main__":
    unittest.main()