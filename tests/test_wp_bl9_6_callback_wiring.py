#!/usr/bin/env python3
"""wp-bl9.6 M3b: durable child-completion wiring tests.

Two layers, both hermetic (tempdirs only, no live files, no live server state):

1. Adapter layer (``callback_wiring`` over the frozen ``callback_outbox``
   component) with injected fake providers: two late Beta callbacks exactly
   once, old-root -> GPT successor, unavailable-then-recovered across a
   restart, no foreign/stale delivery, duplicates, busy / opt-out / loop-guard
   / routing-block durability, one active drainer, inert-discard audit,
   hot attempt, persist failure, audit visibility, fail-closed child meta,
   identity-change hold before send, late earlier-turn delivery,
   blocked-event spam guard (S1), receipt-gated sends (wp-bl9.7: permit,
   suppress, hold, rejected retry, ambiguous reconcile, hot/watcher
   re-entry, audit receipt holds).
2. Server-hook layer driving the real ``_maybe_notify_parent_on_child_done``
   / ``_scan_child_completions_and_drain_once`` inside the hermetic
   ``_ParentWakeTestBase`` sandbox from tests/test_async_parent_wake.py:
   enqueue-before-stamp ordering, persist-failure-does-not-stamp, crash
   between the two writes, stable finished_at persisted once (including a
   missing-stamp crash retrying the SAME dedup id), no dual memory enqueue,
   watcher replay after a simulated restart, archived / missing parent
   durable holds, late earlier-turn completion through the scan.

Delivery semantics under test: durable acceptance receipts (wp-bl9.7) gate
every send, and the transport admission itself is NOT atomic (the gate
returns True only after initiating a fire-and-forget side effect), so the
adapter NEVER claims exactly-once. A NEW ``begin_intent`` permit is the
only send authorization; a proven refusal (False / busy RuntimeError) is a
safe rejected retry; verified acceptance persists BEFORE the ack, so a
crash in that window replays as suppress-and-ack, never a duplicate wake;
unknown outcomes and receipt faults hold durably for explicit operator
reconciliation, never a blind retry.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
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
import callback_receipt as cr  # noqa: E402
import callback_wiring as cw  # noqa: E402
import server as _server  # noqa: E402
from tests.test_async_parent_wake import (  # noqa: E402
    FIN_TS,
    FIN_TS_2,
    _ParentWakeTestBase,
    _read_json,
)
from tests.test_wp_bl9_6_callback_outbox import (  # noqa: E402
    _child,
    _drained_project,
    _drained_sessions,
    _halo_project,
    _halo_sessions,
)

FIN = "2026-12-23T10:00:00Z"


class _WiringTestBase(unittest.TestCase):
    """Adapter-level sandbox: tempdir state dir + fake providers + fake transport."""

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="cb-wiring-")
        self.addCleanup(td.cleanup)
        self.state_dir = pathlib.Path(td.name)
        self.meta_dir = self.state_dir / "meta"
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.delivered: list = []          # (target_id, message, sender)
        self.deliver_result = (True, "")   # what the fake transport returns
        self.deliver_exc = None            # set -> the transport raises it
        self.sessions: list = []
        self.projects: list = []

    # ------------------------------------------------------------- fakes
    def _deliver(self, target_id, message, *, sender="beta_callback", **kw):
        if self.deliver_exc is not None:
            raise self.deliver_exc
        ok, err = self.deliver_result
        if ok:
            self.delivered.append((target_id, message, sender))
        return ok, err

    def _meta_finder(self, run_id):
        return (self.meta_dir / ("%s.meta.json" % run_id),
                self.meta_dir / ("%s.events.jsonl" % run_id))

    def _meta_updater(self, meta_path, update, run_id=None, blocking=True):
        path = pathlib.Path(meta_path)
        raw = {}
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                raw = {}
        if isinstance(update, dict):
            raw.update(update)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw), encoding="utf-8", newline="\n")
        return True

    def _deps(self, **overrides):
        """Full dependency-injected kwargs for hot/drain calls.

        ``is_busy`` defaults to None so the router falls back to session
        status facts (the injected-callable path is exercised by the
        server-layer tests through ``_WARM_POOL.is_busy``).
        """
        deps = {
            "state_dir": self.state_dir,
            "project_provider": lambda: {"projects": self.projects},
            "sessions_provider": lambda: list(self.sessions),
            "is_busy": None,
            "deliver_fn": self._deliver,
            "meta_finder": self._meta_finder,
            "meta_updater": self._meta_updater,
        }
        deps.update(overrides)
        return deps

    def _enqueue_kwargs(self, **overrides):
        deps = self._deps(**overrides)
        for key in ("deliver_fn", "meta_finder", "meta_updater"):
            deps.pop(key, None)
        return deps

    # ---------------------------------------------------------- helpers
    def _records(self):
        path = cw.outbox_path_for(self.state_dir)
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8")).get("records", {})

    def _write_child_meta(self, run_id, **fields):
        """Live child meta for the delivery-time rechecks: verifiability
        (missing / corrupt fails closed) plus opt-out / loop-guard provenance."""
        path = self.meta_dir / ("%s.meta.json" % run_id)
        raw = {}
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                raw = {}
        raw.update(fields)
        path.write_text(json.dumps(raw), encoding="utf-8", newline="\n")
        return raw

    def _age_claims(self, stale="2020-01-01T00:00:00.000Z"):
        """Age every live claim past the wiring TTL (a crashed drainer)."""
        path = cw.outbox_path_for(self.state_dir)
        if not path.is_file():
            return
        doc = json.loads(path.read_text(encoding="utf-8"))
        changed = False
        for rec in (doc.get("records") or {}).values():
            if rec.get("state") == co.STATE_DELIVERING:
                rec["claimed_at"] = stale
                changed = True
        if changed:
            path.write_text(json.dumps(doc), encoding="utf-8", newline="\n")


class TestAdapterWiring(_WiringTestBase):
    """Pulse scenario matrix at the adapter layer."""

    def test_explicit_state_dir_is_required(self):
        # The wiring never falls back to a live location: an empty/blank
        # state dir is a hard error, not a default.
        with self.assertRaises(ValueError):
            cw.outbox_path_for("")
        with self.assertRaises(ValueError):
            cw.outbox_path_for("   ")

    def test_two_late_beta_callbacks_deliver_exactly_once(self):
        self.sessions = [
            {"id": "harness:alpha-a", "status": "idle", "archived": False},
            {"id": "harness:alpha-b", "status": "idle", "archived": False},
        ]
        for alpha in ("alpha-a", "alpha-b"):
            child = _child("harness:beta-late-%s" % alpha[-1],
                           "harness:%s" % alpha, fin=FIN)
            res = cw.enqueue_child_done(child, **self._enqueue_kwargs())
            self.assertTrue(res["queued"], res)
            self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        # The delivery rechecks verify the LIVE child meta (fail closed).
        self._write_child_meta("beta-late-a")
        self._write_child_meta("beta-late-b")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 2)
        self.assertEqual(drain["acked"], 2)
        self.assertEqual(sorted(t for t, _m, _s in self.delivered),
                         ["harness:alpha-a", "harness:alpha-b"])
        # A second replay delivers nothing: both records are acked.
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivered"], 0)
        self.assertEqual(len(self.delivered), 2)

    def test_old_root_routes_to_gpt_successor_and_delivers_once(self):
        # The OLD drained Neon root is the raw parent reference; the record
        # must NOT lose it: the seat machinery reroutes to the verified
        # same-project ACTIVE successor (the GPT pack lead).
        self.projects = [_drained_project()]
        self.sessions = _drained_sessions(gpt_status="idle")
        child = _child("harness:beta-old-root", "harness:neon-root",
                       fin=FIN, project_id="proj_halo")
        res = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.assertTrue(res["queued"], res)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_SUCCESSOR)
        self.assertEqual(res["target_id"], "harness:gpt-root")
        self._write_child_meta("beta-old-root")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:gpt-root"])
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(rec["original_parent_id"], "harness:neon-root")

    def test_unavailable_parent_holds_durably_then_recovers_across_restart(self):
        # Parent absent at enqueue: a durable HOLD, never a silent disarm.
        child = _child("harness:beta-orphan", "harness:alpha-gone", fin=FIN)
        res = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.assertTrue(res["queued"], res)
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_PARENT_MISSING)
        # "Restart": every store instance is fresh; only the document survives.
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        self.assertEqual(len(self._records()), 1)
        self.assertEqual(list(self._records().values())[0]["state"], co.STATE_PENDING)
        # The parent recovers (fresh session snapshot): the record delivers.
        self.sessions = [{"id": "harness:alpha-gone", "status": "idle", "archived": False}]
        self._write_child_meta("beta-orphan")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:alpha-gone"])
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_ACKED)

    def test_alias_parent_ref_delivers_to_canonical_id(self):
        # wp-bl9.15 end to end: a child whose RAW parent_id is an alias
        # resolves to the canonical session id (enqueue -> drain -> delivered);
        # the record keeps the RAW ref as provenance.
        self.sessions = [{"id": "harness:alpha-alias", "status": "idle",
                          "archived": False, "alias_ids": ["alpha-alias-old"]}]
        child = _child("harness:beta-alias", "alpha-alias-old", fin=FIN)
        res = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.assertTrue(res["queued"], res)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:alpha-alias")
        self._write_child_meta("beta-alias")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:alpha-alias"])
        rec = list(self._records().values())[0]
        self.assertEqual(rec["original_parent_id"], "alpha-alias-old")
        self.assertEqual(rec["state"], co.STATE_ACKED)

    def test_foreign_project_evidence_never_delivers_or_stale_wakes(self):
        # Halo root (archived, rotated to a verified idle leaf): the record
        # anchors to proj_halo at enqueue.
        self.projects = [_halo_project()]
        self.sessions = _halo_sessions()
        child = _child("harness:beta-foreign", "harness:halo-root",
                       fin=FIN, project_id="proj_halo")
        res = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.assertTrue(res["queued"], res)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(res["target_id"], "harness:halo-leaf")
        # Contaminated foreign bindings must never drag this record into a
        # delivery or a stale wake: both the bare and the foreign scopes
        # fail closed, and the claim affinity refuses the foreign evidence.
        foreign = {"projects": [{
            "id": "proj_other", "name": "Other", "primary_pack_id": "pack_x",
            "packs": [],
            "thread_packs": {"harness:halo-root": "pack_x",
                             "harness:halo-leaf": "pack_x"},
        }]}
        drain = cw.drain_child_callbacks(
            **self._deps(project_provider=lambda: foreign))
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_PENDING,
                         "a foreign-scope drain never disarms the record")
        # The project's OWN scope delivers it exactly once, to the leaf.
        self._write_child_meta("beta-foreign")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:halo-leaf"])

    def test_duplicate_enqueue_is_one_record_and_hot_attempt_is_safe(self):
        self.sessions = [{"id": "harness:alpha-dup", "status": "idle", "archived": False}]
        child = _child("harness:beta-dup", "harness:alpha-dup", fin=FIN)
        first = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        second = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.assertTrue(first["queued"], first)
        self.assertFalse(second["queued"], second)
        self.assertEqual(second["reason"], "duplicate")
        self.assertEqual(second["dedup_id"], first["dedup_id"])
        self.assertEqual(len(self._records()), 1)
        self._write_child_meta("beta-dup")
        hot = cw.attempt_hot_delivery(child=child, **self._deps())
        self.assertTrue(hot["delivered"], hot)
        self.assertEqual(hot["queued"], 0)
        self.assertEqual(len(self.delivered), 1)
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_ACKED)
        # A repeated hot attempt on the acked record is a safe no-op.
        again = cw.attempt_hot_delivery(child=child, **self._deps())
        self.assertFalse(again["delivered"])
        self.assertEqual(again["reason"], "already_acked")
        self.assertEqual(len(self.delivered), 1)

    def test_busy_parent_defers_then_delivers_when_idle(self):
        # Status facts decide (is_busy=None): "running" is mid-turn.
        self.sessions = [{"id": "harness:alpha-busy", "status": "running"}]
        child = _child("harness:beta-busy", "harness:alpha-busy", fin=FIN)
        res = cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.assertEqual(res["decision"], co.DECISION_DEFER)
        self.assertEqual(res["reason"], co.DEFER_TARGET_BUSY)
        hot = cw.attempt_hot_delivery(child=child, **self._deps())
        self.assertFalse(hot["delivered"], hot)
        self.assertEqual(hot["queued"], 1)
        self.assertEqual(self.delivered, [])
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)  # still busy: stays durable
        self.assertEqual(self.delivered, [])
        self.sessions = [{"id": "harness:alpha-busy", "status": "idle"}]
        self._write_child_meta("beta-busy")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:alpha-busy"])

    def test_delivery_time_opt_out_and_loop_guard_rechecks(self):
        # The durable record was built at finish time; the CURRENT opt-out
        # and the callback-loop guard are re-verified at delivery, and a
        # disqualified record stays durable (never acked, never delivered).
        self.sessions = [{"id": "harness:alpha-opt", "status": "idle", "archived": False}]
        child = _child("harness:beta-opt", "harness:alpha-opt", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-opt", notify_parent_on_done=False)
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        self.assertEqual(drain["delivery_audit"][0]["outcome"], "skipped_opt_out")
        self._age_claims()
        # Loop-guard provenance: the child's last turn WAS a beta callback.
        self._write_child_meta("beta-opt", notify_parent_on_done=None,
                               last_turn_sender="beta_callback")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivery_audit"][0]["outcome"], "skipped_loop_guard")
        self.assertEqual(self.delivered, [])
        self._age_claims()
        # Cleared: the durable record delivers exactly once.
        self._write_child_meta("beta-opt", last_turn_sender="user",
                               triggered_by_callback=False)
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)

    def test_routing_blocked_stays_durable_with_visibility(self):
        self.sessions = [{"id": "harness:alpha-blk", "status": "idle", "archived": False}]
        # The parent harness session has live meta (the surface write requires it).
        self._write_child_meta("alpha-blk", role="alpha", status="done")
        self._write_child_meta("beta-blk")
        child = _child("harness:beta-blk", "harness:alpha-blk", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self.deliver_result = (False, "routing_blocked: policy")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(drain["acked"], 0)
        self.assertEqual(self.delivered, [])
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "failed")
        self.assertIn("routing_blocked", entry["reason"])
        # Block visibility on the parent (parity with the legacy drain).
        pmeta = json.loads((self.meta_dir / "alpha-blk.meta.json").read_text(encoding="utf-8"))
        self.assertIn("routing_blocked", pmeta["last_callback_blocked_reason"])
        events = (self.meta_dir / "alpha-blk.events.jsonl").read_text(encoding="utf-8")
        self.assertIn("callback_blocked", events)
        # The record stays durable (claimed, never acked) and retries.
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_DELIVERING)
        self._age_claims()
        self.deliver_result = (True, "")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual(list(self._records().values())[0]["state"], co.STATE_ACKED)

    def test_blocked_event_spam_guard_same_child_and_reason(self):
        # S1 guard: repeated retries hitting the SAME proven pre-admission
        # refusal must not append a wall of duplicate callback_blocked lines.
        # The parent-meta stamp still refreshes on every refusal; the event
        # tail dedups on (child_id, reason) within a bounded scan.
        self.sessions = [{"id": "harness:alpha-s1", "status": "idle", "archived": False}]
        self._write_child_meta("alpha-s1", role="alpha", status="done")
        self._write_child_meta("beta-s1")
        child = _child("harness:beta-s1", "harness:alpha-s1", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        events_path = self.meta_dir / "alpha-s1.events.jsonl"
        self.deliver_result = (False, "routing_blocked: policy")
        for round_no in range(3):
            self._age_claims()
            drain = cw.drain_child_callbacks(**self._deps())
            self.assertEqual(drain["delivered"], 0)
            events = events_path.read_text(encoding="utf-8")
            self.assertEqual(events.count('"callback_blocked"'), 1,
                             "round %d appended a duplicate block event" % round_no)
        pmeta = json.loads((self.meta_dir / "alpha-s1.meta.json").read_text(encoding="utf-8"))
        self.assertIn("routing_blocked", pmeta["last_callback_blocked_reason"])
        self.assertEqual(pmeta["last_callback_blocked_child"], "harness:beta-s1")
        # A DIFFERENT reason still surfaces: the dedup is exact, not per-child.
        self.deliver_result = (False, "parent_archived")
        self._age_claims()
        cw.drain_child_callbacks(**self._deps())
        events = events_path.read_text(encoding="utf-8")
        self.assertEqual(events.count('"callback_blocked"'), 2)
        # A DIFFERENT child carrying the earlier reason is not deduped away
        # either: the guard matches child AND reason together.
        self._write_child_meta("beta-s1b")
        child2 = _child("harness:beta-s1b", "harness:alpha-s1", fin=FIN)
        cw.enqueue_child_done(child2, **self._enqueue_kwargs())
        self.deliver_result = (False, "routing_blocked: policy")
        self._age_claims()
        cw.drain_child_callbacks(**self._deps())
        events = events_path.read_text(encoding="utf-8")
        self.assertEqual(events.count('"callback_blocked"'), 3)
        self.assertEqual(events.count('"child_id": "harness:beta-s1b"'), 1)

    def test_busy_race_runtime_error_stays_durable_without_block_surface(self):
        # The transport raising RuntimeError IS the busy race: transient.
        # The record stays quietly durable - no blocked-surface write.
        self.sessions = [{"id": "harness:alpha-race", "status": "idle", "archived": False}]
        child = _child("harness:beta-race", "harness:alpha-race", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-race")
        self.deliver_exc = RuntimeError("session is already busy")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "failed")
        self.assertIn("runtime_error", entry.get("transient", ""))
        self.assertFalse((self.meta_dir / "alpha-race.meta.json").exists())
        self._age_claims()
        self.deliver_exc = None
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)

    def test_one_active_drainer_per_path(self):
        self.sessions = [{"id": "harness:alpha-od", "status": "idle", "archived": False}]
        child = _child("harness:beta-od", "harness:alpha-od", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-od")
        gate = threading.Event()
        release = threading.Event()

        def slow_deliver(target_id, message, *, sender="beta_callback", **kw):
            gate.set()
            if not release.wait(10):
                raise AssertionError("drainer was never released")
            self.delivered.append((target_id, message, sender))
            return True, ""

        result: dict = {}

        def run_drain():
            result["summary"] = cw.drain_child_callbacks(
                **self._deps(deliver_fn=slow_deliver))

        t = threading.Thread(target=run_drain, daemon=True)
        t.start()
        self.assertTrue(gate.wait(10), "drainer never started delivering")
        busy = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(busy.get("reason"), "drain_in_progress")
        release.set()
        t.join(10)
        self.assertEqual(result["summary"]["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)

    def test_inert_missing_stamp_discard_is_audited(self):
        # A record whose dedup identity would not be stable (no finished_at)
        # is an inert hold: dropped on retry WITH an audit entry, never
        # delivered, never given an invented stamp.
        self.sessions = [{"id": "harness:alpha-inert", "status": "idle", "archived": False}]
        inert = _child("harness:beta-inert", "harness:alpha-inert", fin="")
        res = cw.enqueue_child_done(inert, **self._enqueue_kwargs())
        self.assertTrue(res["queued"], res)
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_MISSING_FINISHED_AT)
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(drain["discarded"], 1)
        self.assertEqual(drain["discarded_records"][0]["child_id"], "harness:beta-inert")
        self.assertEqual(drain["discarded_records"][0]["reason"], co.HOLD_MISSING_FINISHED_AT)
        self.assertEqual(self._records(), {})
        self.assertEqual(self.delivered, [])

    def test_persist_failure_is_reported_not_raised(self):
        # A state dir that cannot host the document: enqueue reports
        # persist_failed (the caller must not stamp) instead of raising.
        blocker = self.state_dir / "blocker"
        blocker.write_text("x", encoding="utf-8")
        res = cw.enqueue_child_done(
            _child("harness:beta-x", "harness:alpha-x", fin=FIN),
            state_dir=blocker,
            project_provider=None,
            sessions_provider=None,
        )
        self.assertFalse(res["queued"])
        self.assertEqual(res["reason"], "persist_failed")
        self.assertIn("error", res)

    def test_audit_view_exposes_undelivered_records(self):
        self.sessions = [{"id": "harness:alpha-av", "status": "busy", "archived": False}]
        child = _child("harness:beta-av", "harness:alpha-av", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        view = cw.audit_view(state_dir=self.state_dir)
        self.assertEqual(view["stats"]["total"], 1)
        self.assertEqual(len(view["undelivered"]), 1)
        entry = view["undelivered"][0]
        self.assertEqual(entry["child_id"], "harness:beta-av")
        self.assertEqual(entry["state"], co.STATE_PENDING)
        self.assertEqual(entry["decision"], co.DECISION_DEFER)
        self.assertEqual(entry["reason"], co.DEFER_TARGET_BUSY)

    # ------------------------------------------- M3b blocker-4/3 scenarios

    def test_missing_child_meta_fails_closed_then_recovers(self):
        # An UNVERIFIABLE live child meta (missing file) fails closed at
        # delivery: a durable hold with audit - never a blind send. When the
        # meta reappears the replay delivers exactly once.
        self.sessions = [{"id": "harness:alpha-mm", "status": "idle", "archived": False}]
        child = _child("harness:beta-mm", "harness:alpha-mm", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        self.assertEqual(drain["delivery_audit"][0]["outcome"], "held_meta_unavailable")
        self.assertEqual(list(self._records().values())[0]["state"], co.STATE_DELIVERING)
        # The claim TTL releases it; with the live meta present it delivers.
        self._age_claims()
        self._write_child_meta("beta-mm")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:alpha-mm"])
        self.assertEqual(list(self._records().values())[0]["state"], co.STATE_ACKED)

    def test_corrupt_child_meta_fails_closed_durable(self):
        # Corrupt JSON is UNVERIFIABLE too: fail closed, stay durable, never
        # acked, never discarded (the record has a stable stamp).
        self.sessions = [{"id": "harness:alpha-cm", "status": "idle", "archived": False}]
        child = _child("harness:beta-cm", "harness:alpha-cm", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        (self.meta_dir / "beta-cm.meta.json").write_text("{not json", encoding="utf-8")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        self.assertEqual(drain["delivery_audit"][0]["outcome"], "held_meta_unavailable")
        recs = self._records()
        self.assertEqual(len(recs), 1, "never acked, never discarded")
        self.assertEqual(next(iter(recs.values()))["state"], co.STATE_DELIVERING)

    def test_identity_change_between_claim_and_send_holds(self):
        # Between the claim and the send the target identity can move (here
        # the root turns archived). The FRESH pre-send re-route must refuse to
        # send from the stale validated target: durable hold + audit; a later
        # static-evidence replay delivers exactly once.
        root = {"id": "harness:alpha-flip", "status": "idle", "archived": False}
        self.sessions = [dict(root)]
        child = _child("harness:beta-flip", "harness:alpha-flip", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-flip")

        class _Flip:
            """Call 1 serves the claim scope; every later call sees the flip."""

            def __init__(self):
                self.calls = 0

            def __call__(self):
                self.calls += 1
                if self.calls == 1:
                    return [dict(root)]
                return [{"id": "harness:alpha-flip", "status": "idle", "archived": True}]

        drain = cw.drain_child_callbacks(**self._deps(sessions_provider=_Flip()))
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "held_identity_changed")
        self.assertEqual(entry["fresh_decision"], co.DECISION_HOLD)
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_DELIVERING)
        # The static-evidence replay (flip gone) delivers exactly once.
        self._age_claims()
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:alpha-flip"])
        self.assertEqual(list(self._records().values())[0]["state"], co.STATE_ACKED)

    def test_late_earlier_turn_completion_is_not_suppressed(self):
        # The delivery rechecks judge the CURRENT opt-out and loop provenance
        # only: a legitimate late earlier-turn completion is never suppressed
        # because the child already moved to its NEXT turn.
        self.sessions = [{"id": "harness:alpha-lt", "status": "idle", "archived": False}]
        child = _child("harness:beta-late-turn", "harness:alpha-lt", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-late-turn", turn_seq=2,
                               finished_at="2026-12-23T11:00:00Z")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual([t for t, _m, _s in self.delivered], ["harness:alpha-lt"])
        rec = list(self._records().values())[0]
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(str(rec["turn_seq"]), "1", "the turn-1 record delivered exactly once")


class TestServerWiringHooks(_ParentWakeTestBase):
    """The real server hooks on the hermetic sandbox: ordering, stamps, no dual delivery."""

    def test_notify_enqueues_durable_before_stamp_and_delivers_hot(self):
        self._alpha("alpha-w1")
        self._beta("beta-w1", parent_id="harness:alpha-w1")
        result = _server._maybe_notify_parent_on_child_done("beta-w1")
        self.assertTrue(result["notified"], result)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(result["queued"], 0)
        self.assertEqual(self.warm_send.call_count, 1)
        # The durable record: raw parent ref, stable stamp, acked on acceptance.
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        rec = next(iter(recs.values()))
        self.assertEqual(rec["original_parent_id"], "harness:alpha-w1")
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(rec["finished_at"], FIN_TS)
        # No dual delivery: the in-memory queue never saw the child callback.
        self.assertEqual(0, len(_server._PARENT_WAKE_QUEUES.get("harness:alpha-w1") or ()))
        meta = _read_json(self.runs_dir / "beta-w1.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertEqual(meta["last_notified_finished_at"], FIN_TS)

    def test_persist_failure_does_not_stamp(self):
        self._alpha("alpha-w2")
        self._beta("beta-w2", parent_id="harness:alpha-w2")
        with mock.patch.object(_server._callback_wiring, "enqueue_child_done",
                               return_value={"queued": False, "reason": "persist_failed",
                                             "error": "simulated disk failure",
                                             "dedup_id": ""}):
            result = _server._maybe_notify_parent_on_child_done("beta-w2")
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "persist_failed")
        self.assertEqual(self.warm_send.call_count, 0)
        meta = _read_json(self.runs_dir / "beta-w2.meta.json")
        self.assertNotIn("notified_turn_seq", meta)
        self.assertNotIn("last_notified_finished_at", meta)
        self.assertFalse(self._outbox_path().is_file())

    def test_crash_between_enqueue_and_stamp_leaves_one_deliverable(self):
        self._alpha("alpha-w3")
        self._beta("beta-w3", parent_id="harness:alpha-w3")
        real_update = _server._update_harness_meta_atomic
        crash = {"done": False}

        def flaky(meta_path, update, run_id=None, blocking=True):
            if (not crash["done"] and isinstance(update, dict)
                    and "notified_turn_seq" in update):
                crash["done"] = True
                raise OSError("simulated crash before the stamp write")
            return real_update(meta_path, update, run_id=run_id, blocking=blocking)

        with mock.patch.object(_server, "_update_harness_meta_atomic", side_effect=flaky):
            with self.assertRaises(OSError):
                _server._maybe_notify_parent_on_child_done("beta-w3")
        # The enqueue already landed durably; NO stamp was written.
        self.assertEqual(len(self._outbox_records().get("records", {})), 1)
        meta = _read_json(self.runs_dir / "beta-w3.meta.json")
        self.assertNotIn("notified_turn_seq", meta)
        self.assertEqual(self.warm_send.call_count, 0)

        # Re-run: duplicate enqueue (same stable dedup id), stamp, hot delivery.
        result = _server._maybe_notify_parent_on_child_done("beta-w3")
        self.assertTrue(result["notified"], result)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(self.warm_send.call_count, 1)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1, "exactly one deliverable record")
        self.assertEqual(next(iter(recs.values()))["state"], co.STATE_ACKED)
        meta = _read_json(self.runs_dir / "beta-w3.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 1)

    def test_stable_finished_at_persisted_once_under_lock(self):
        self._alpha("alpha-w4")
        # A finished run whose meta carries NO stable completion stamp.
        self._beta("beta-w4", parent_id="harness:alpha-w4", finished_at=None)
        result = _server._maybe_notify_parent_on_child_done("beta-w4")
        self.assertTrue(result["notified"], result)
        self.assertTrue(result["delivered"], result)
        meta = _read_json(self.runs_dir / "beta-w4.meta.json")
        stamped = meta.get("finished_at")
        self.assertTrue(stamped, "the stable stamp was not persisted")
        self.assertEqual(meta["last_notified_finished_at"], stamped)
        rec = next(iter(self._outbox_records()["records"].values()))
        self.assertEqual(rec["finished_at"], stamped,
                         "the outbox record carries the persisted stable stamp")
        # Repeat: the now-stable identity dedups.
        again = _server._maybe_notify_parent_on_child_done("beta-w4")
        self.assertFalse(again["notified"])
        self.assertEqual(again["reason"], "duplicate")

    def test_two_late_beta_callbacks_deliver_exactly_once(self):
        parent_id = "harness:alpha-w8"
        self._alpha("alpha-w8")
        self._beta("beta-w8a", parent_id=parent_id)
        self._beta("beta-w8b", parent_id=parent_id)
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            r1 = _server._maybe_notify_parent_on_child_done("beta-w8a")
            r2 = _server._maybe_notify_parent_on_child_done("beta-w8b")
        self.assertTrue(r1["notified"], r1)
        self.assertTrue(r2["notified"], r2)
        self.assertEqual(self.warm_send.call_count, 0)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 2)
        # Idle: the watcher replay delivers both, exactly once each.
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 2)
        bodies = self._messages()
        self.assertTrue(all("[Beta Completed]" in b for b in bodies), bodies)
        recs = list(self._outbox_records()["records"].values())
        self.assertEqual(sorted(r["child_id"] for r in recs),
                         ["harness:beta-w8a", "harness:beta-w8b"])
        self.assertTrue(all(r["state"] == co.STATE_ACKED for r in recs))
        # A second replay delivers nothing more.
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 2)

    def test_no_dual_memory_enqueue_for_child_callbacks(self):
        parent_id = "harness:alpha-w5"
        self._alpha("alpha-w5")
        self._beta("beta-w5", parent_id=parent_id)
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            result = _server._maybe_notify_parent_on_child_done("beta-w5")
        self.assertTrue(result["notified"], result)
        self.assertFalse(result["delivered"], result)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(0, len(_server._PARENT_WAKE_QUEUES.get(parent_id) or ()))
        self.assertEqual(self.warm_send.call_count, 0)
        self.assertEqual(1, len(self._outbox_records().get("records", {})))
        # Non-child sources KEEP the in-memory queue (unchanged semantics).
        item = {"child_id": "harness:other", "parent_id": parent_id, "turn_seq": 1,
                "finished_at": FIN_TS, "message": "[Beta Completed]\n- Beta: other",
                "sender": "beta_callback", "status": "done"}
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            qres = _server._enqueue_parent_callback(parent_id, item, attempt_drain=False)
        self.assertEqual(qres["queued"], 1)
        self.assertEqual(1, len(_server._PARENT_WAKE_QUEUES[parent_id]))

    def test_watcher_replays_durable_record_after_simulated_restart(self):
        parent_id = "harness:alpha-w6"
        self._alpha("alpha-w6")
        self._beta("beta-w6", parent_id=parent_id)
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            result = _server._maybe_notify_parent_on_child_done("beta-w6")
        self.assertFalse(result["delivered"], result)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(self.warm_send.call_count, 0)
        # Simulated restart: every in-memory structure is gone; the durable
        # document survives. Replay while busy stays durable.
        _server._reset_parent_wake_state()
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 0)
        # Idle: the watcher replay claims with fresh evidence and delivers once.
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 1)
        rec = next(iter(self._outbox_records()["records"].values()))
        self.assertEqual(rec["state"], co.STATE_ACKED)

    def test_routing_blocked_callback_stays_durable_with_visibility(self):
        parent_id = "harness:alpha-w7"
        self._alpha("alpha-w7")
        self._beta("beta-w7", parent_id=parent_id)
        with mock.patch.object(_server, "_deliver_parent_callback_to_thread",
                               return_value=(False, "routing_blocked: policy")):
            result = _server._maybe_notify_parent_on_child_done("beta-w7")
        self.assertTrue(result["notified"], result)
        self.assertFalse(result["delivered"], result)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(self.warm_send.call_count, 0)
        # Legacy block-visibility parity on the parent.
        pmeta = _read_json(self.runs_dir / "alpha-w7.meta.json")
        self.assertIn("routing_blocked", pmeta.get("last_callback_blocked_reason", ""))
        events = (self.runs_dir / "alpha-w7.events.jsonl").read_text(encoding="utf-8")
        self.assertIn("callback_blocked", events)
        # The record is durable; after the claim TTL the replay retries.
        self._age_outbox_claims()
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 1)
        rec = next(iter(self._outbox_records()["records"].values()))
        self.assertEqual(rec["state"], co.STATE_ACKED)

    def test_crash_missing_stamp_retries_the_same_dedup_id(self):
        # M3b blocker 1: with no stored finished_at the stable per-turn stamp
        # is persisted BEFORE the enqueue as a SEPARATE update. A crash
        # between the two writes re-runs with the SAME stamp: the same dedup
        # id and exactly one deliverable record - never a second stamp.
        self._alpha("alpha-w9")
        self._beta("beta-w9", parent_id="harness:alpha-w9", finished_at=None)
        real_update = _server._update_harness_meta_atomic
        crash = {"done": False}

        def flaky(meta_path, update, run_id=None, blocking=True):
            if (not crash["done"] and isinstance(update, dict)
                    and "notified_turn_seq" in update):
                crash["done"] = True
                raise OSError("simulated crash before the stamp write")
            return real_update(meta_path, update, run_id=run_id, blocking=blocking)

        with mock.patch.object(_server, "_update_harness_meta_atomic", side_effect=flaky):
            with self.assertRaises(OSError):
                _server._maybe_notify_parent_on_child_done("beta-w9")
        meta = _read_json(self.runs_dir / "beta-w9.meta.json")
        stamped = meta.get("finished_at")
        self.assertTrue(stamped, "the stable stamp was persisted before the enqueue")
        self.assertNotIn("notified_turn_seq", meta)
        self.assertEqual(self.warm_send.call_count, 0)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        rec = next(iter(recs.values()))
        self.assertEqual(rec["finished_at"], stamped)
        dedup_id = rec["dedup_id"]

        # Re-run: the persisted stamp makes the dedup identity stable ->
        # duplicate enqueue, then the stamp + hot delivery complete once.
        result = _server._maybe_notify_parent_on_child_done("beta-w9")
        self.assertTrue(result["notified"], result)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(self.warm_send.call_count, 1)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1, "exactly one deliverable record")
        rec = next(iter(recs.values()))
        self.assertEqual(rec["dedup_id"], dedup_id, "the retry reuses the same dedup id")
        self.assertEqual(rec["state"], co.STATE_ACKED)
        meta = _read_json(self.runs_dir / "beta-w9.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertEqual(meta["last_notified_finished_at"], stamped)
        self.assertEqual(meta["finished_at"], stamped, "the stamp was never rewritten")

    def test_late_earlier_turn_completion_is_not_suppressed(self):
        # M3b blocker 4 at hook level: the child moves to its NEXT turn
        # (without re-arming - the scan must not enqueue a second record);
        # the idle replay still delivers the durable turn-1 completion.
        parent_id = "harness:alpha-w10"
        self._alpha("alpha-w10")
        self._beta("beta-w10", parent_id=parent_id)
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            held = _server._maybe_notify_parent_on_child_done("beta-w10")
        self.assertTrue(held["notified"], held)
        self.assertFalse(held["delivered"], held)
        self.assertEqual(self.warm_send.call_count, 0)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        turn1_dedup = next(iter(recs.values()))["dedup_id"]

        # The child completes its next turn (no re-arm); the scan's replay
        # delivers the turn-1 record exactly once.
        self._finish("beta-w10", finished_at=FIN_TS_2, extra={"turn_seq": 2})
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 1)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1, "the next turn was never enqueued")
        rec = next(iter(recs.values()))
        self.assertEqual(rec["dedup_id"], turn1_dedup)
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(str(rec["turn_seq"]), "1")

    def test_archived_root_holds_durably_and_never_wakes(self):
        # M3b blocker 2: a raw explicit parent that is archived is durably
        # held (never silently disarmed, never hot-sent); the existing
        # delivery gate refuses the archived target, so it is NEVER woken.
        self._alpha("alpha-w11")
        self._config({"archived_ids": ["harness:alpha-w11"]})
        self._beta("beta-w11", parent_id="harness:alpha-w11")
        result = _server._maybe_notify_parent_on_child_done("beta-w11")
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "parent_archived")
        self.assertEqual(self.warm_send.call_count, 0)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        rec = next(iter(recs.values()))
        self.assertEqual(rec["original_parent_id"], "harness:alpha-w11")
        self.assertEqual(rec["state"], co.STATE_PENDING)
        # wp-bl9.15: the durable persist SUCCEEDED - the outbox owns every
        # retry of this turn, so the watcher is disarmed (notified stamps
        # written) and repeated scans no longer re-enqueue duplicates. A
        # persist_failed would keep notify_armed armed for the next scan.
        meta = _read_json(self.runs_dir / "beta-w11.meta.json")
        self.assertFalse(meta.get("notify_armed"))
        self.assertEqual(meta.get("notified_turn_seq"), 1)
        self.assertEqual(meta.get("last_notified_finished_at"), FIN_TS)

        # Replay: the gate refuses the archived root; the record stays
        # durable (never acked) and the block is surfaced on the parent.
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 0)
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        self.assertNotEqual(next(iter(recs.values()))["state"], co.STATE_ACKED,
                            "the archived root was never woken")
        pmeta = _read_json(self.runs_dir / "alpha-w11.meta.json")
        self.assertEqual(pmeta.get("last_callback_blocked_reason"), "parent_archived")
        events = (self.runs_dir / "alpha-w11.events.jsonl").read_text(encoding="utf-8")
        self.assertIn("callback_blocked", events)

    def test_missing_parent_holds_durably_then_recovers_on_replay(self):
        # M3b blocker 2: a raw explicit parent that is MISSING at finish time
        # is durably held; wp-bl9.15: the persist SUCCEEDED, so the watcher
        # is disarmed (the outbox owns every retry) - when the parent
        # reappears the replay reroutes and delivers exactly once.
        self._beta("beta-w12", parent_id="harness:alpha-w12")
        result = _server._maybe_notify_parent_on_child_done("beta-w12")
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "parent_missing")
        self.assertEqual(result["queued"], 1)
        self.assertEqual(self.warm_send.call_count, 0)
        rec = next(iter(self._outbox_records()["records"].values()))
        self.assertEqual(rec["decision"], co.DECISION_HOLD)
        self.assertEqual(rec["original_parent_id"], "harness:alpha-w12")
        self.assertEqual(rec["state"], co.STATE_PENDING)
        meta = _read_json(self.runs_dir / "beta-w12.meta.json")
        self.assertFalse(meta.get("notify_armed"))
        self.assertEqual(meta.get("notified_turn_seq"), 1)
        self.assertEqual(meta.get("last_notified_finished_at"), FIN_TS)

        # The parent appears afterwards; the replay delivers exactly once.
        self._alpha("alpha-w12")
        self._reset_caches()
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 1)
        rec = next(iter(self._outbox_records()["records"].values()))
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(rec["original_parent_id"], "harness:alpha-w12")

    def test_evidence_hold_persist_failure_keeps_watcher_armed(self):
        # wp-bl9.15: the disarm happens ONLY after a durable persist. A
        # persist failure keeps notify_armed (and writes no notified stamps)
        # so the next scan retries the same turn; the retry then lands
        # durably and disarms.
        self._beta("beta-hold-pf", parent_id="harness:alpha-gone-hold")
        with mock.patch.object(_server._callback_wiring, "enqueue_child_done",
                               return_value={"queued": False, "reason": "persist_failed",
                                             "error": "simulated disk failure",
                                             "dedup_id": ""}):
            result = _server._maybe_notify_parent_on_child_done("beta-hold-pf")
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "parent_missing")
        self.assertEqual(result["queued"], 0)
        meta = _read_json(self.runs_dir / "beta-hold-pf.meta.json")
        self.assertTrue(meta.get("notify_armed"),
                        "persist_failed keeps the watcher armed for the retry")
        self.assertNotIn("notified_turn_seq", meta)
        self.assertNotIn("last_notified_finished_at", meta)
        # The disk recovers: the retry lands durably and disarms.
        result2 = _server._maybe_notify_parent_on_child_done("beta-hold-pf")
        self.assertFalse(result2["notified"], result2)
        self.assertEqual(result2["queued"], 1)
        meta = _read_json(self.runs_dir / "beta-hold-pf.meta.json")
        self.assertFalse(meta.get("notify_armed"))
        self.assertEqual(meta.get("notified_turn_seq"), 1)
        self.assertEqual(meta.get("last_notified_finished_at"), FIN_TS)

    def test_disarmed_hold_does_not_churn_duplicate_enqueues(self):
        # wp-bl9.15: after the durable hold disarms the watcher, repeated
        # scans neither re-enqueue nor re-stamp the held turn - the durable
        # outbox owns every retry - and a direct re-run dedups on the stamps.
        self._beta("beta-hold-churn", parent_id="harness:alpha-gone-churn")
        result = _server._maybe_notify_parent_on_child_done("beta-hold-churn")
        self.assertEqual(result["queued"], 1)
        with mock.patch.object(_server._callback_wiring, "enqueue_child_done",
                               side_effect=AssertionError("scan re-enqueued a held turn")) as enq:
            _server._scan_child_completions_and_drain_once()
            _server._scan_child_completions_and_drain_once()
        enq.assert_not_called()
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        again = _server._maybe_notify_parent_on_child_done("beta-hold-churn")
        self.assertFalse(again["notified"], again)
        self.assertEqual(again["reason"], "duplicate")
        self.assertEqual(len(self._outbox_records().get("records", {})), 1)


class TestReceiptWiring(_WiringTestBase):
    """wp-bl9.7: the durable acceptance receipt gate inside ``_deliver_target``
    (BOTH the hot and watcher paths, over the same injected state_dir). The
    transport admission is NOT atomic, so the receipts are the durable proof:
    a NEW begin_intent permit is the only send authorization; accepted
    suppresses + acks; ambiguous / pending / mismatched / corrupt holds;
    proven refusals are safe retries. Never exactly-once is claimed."""

    # ------------------------------------------------------------- helpers
    def _receipt_store(self):
        return cr.ReceiptStore(self.state_dir)

    def _rec_for(self, child_id):
        for rec in self._records().values():
            if rec.get("child_id") == child_id:
                return rec
        return {}

    def _receipt(self, dedup):
        path = cr.receipt_path_for(self.state_dir)
        if not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc.get("receipts", {}).get(dedup)

    def _seed(self, rec, state, *, target_id=None, project_id=None, reason=""):
        """Pre-seed a receipt over the record's immutable identity - the
        durable trace a prior (crashed) attempt would have left."""
        target_id = target_id if target_id is not None else rec.get("target_id", "")
        project_id = project_id if project_id is not None else rec.get("project_id", "")
        store = self._receipt_store()
        dedup = rec.get("dedup_id", "")
        meta = {"child_id": rec.get("child_id", ""),
                "turn_seq": rec.get("turn_seq", ""),
                "finished_at": rec.get("finished_at", "")}
        if state == cr.STATE_PENDING_INTENT:
            return store.record_intent(dedup_id=dedup, target_id=target_id,
                                       project_id=project_id, **meta)
        store.record_intent(dedup_id=dedup, target_id=target_id,
                            project_id=project_id, **meta)
        if state == cr.STATE_ACCEPTED:
            return store.record_accepted(dedup_id=dedup, target_id=target_id,
                                         project_id=project_id,
                                         proof="gate_returned_true", **meta)
        if state == cr.STATE_AMBIGUOUS:
            return store.record_ambiguous(dedup_id=dedup, target_id=target_id,
                                          project_id=project_id, reason=reason, **meta)
        if state == cr.STATE_REJECTED:
            return store.record_rejected(dedup_id=dedup, target_id=target_id,
                                         project_id=project_id, reason=reason, **meta)
        raise AssertionError("unknown seed state %r" % (state,))

    # ------------------------------------------------------------ scenarios
    def test_accepted_receipt_suppresses_resend_and_acks_valid_claim(self):
        self.sessions = [{"id": "harness:alpha-r1", "status": "idle", "archived": False}]
        child = _child("harness:beta-r1", "harness:alpha-r1", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r1")
        rec = self._rec_for("harness:beta-r1")
        # A crash AFTER transport acceptance but BEFORE the ack: the
        # accepted receipt is durable, the record is not.
        self._seed(rec, cr.STATE_ACCEPTED)
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(drain["acked"], 1)
        self.assertEqual(self.delivered, [])          # the transport NEVER ran
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "suppressed_accepted_receipt")
        self.assertTrue(entry["acked"])
        self.assertEqual(self._rec_for("harness:beta-r1")["state"], co.STATE_ACKED)
        # The receipt survives exactly as first written.
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_ACCEPTED)

    def test_acceptance_before_ack_crash_suppresses_and_acks_on_replay(self):
        self.sessions = [{"id": "harness:alpha-r2", "status": "idle", "archived": False}]
        child = _child("harness:beta-r2", "harness:alpha-r2", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r2")
        # First attempt: acceptance persists, THEN the ack write crashes.
        with mock.patch.object(co.CallbackOutbox, "ack",
                               return_value={"ok": False, "reason": "simulated_ack_crash"}):
            drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(len(self.delivered), 1)     # the transport ran ONCE
        self.assertEqual(drain["delivery_audit"][0]["outcome"], "delivered_ack_rejected")
        rec = self._rec_for("harness:beta-r2")
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_ACCEPTED)
        # Replay after the claim TTL: the durable receipt suppresses the
        # resend and acks the valid claim citing it - never a duplicate wake.
        self._age_claims()
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivered"], 0)
        self.assertEqual(drain2["acked"], 1)
        self.assertEqual(len(self.delivered), 1)     # STILL exactly once
        self.assertEqual(drain2["delivery_audit"][0]["outcome"],
                         "suppressed_accepted_receipt")
        self.assertEqual(self._rec_for("harness:beta-r2")["state"], co.STATE_ACKED)

    def test_crashed_pending_intent_holds_then_operator_reconcile_retries(self):
        self.sessions = [{"id": "harness:alpha-r3", "status": "idle", "archived": False}]
        child = _child("harness:beta-r3", "harness:alpha-r3", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r3")
        rec = self._rec_for("harness:beta-r3")
        dedup = rec["dedup_id"]
        # Crash between the begin_intent permit and the transport result.
        self._seed(rec, cr.STATE_PENDING_INTENT)
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "held_receipt")
        self.assertEqual(entry["receipt_reason"], "pending_intent_hold")
        # Replays NEVER blind-retry the unknown attempt.
        self._age_claims()
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivery_audit"][0]["outcome"], "held_receipt")
        self.assertEqual(drain2["delivery_audit"][0]["receipt_reason"],
                         "pending_intent_hold")
        self.assertEqual(self.delivered, [])
        # Operator evidence: the transport never accepted -> confirm_rejected
        # against the ORIGINAL immutable identity makes the retry safe.
        res = self._receipt_store().reconcile(
            dedup, cr.RECONCILE_CONFIRM_REJECTED,
            reason="operator: no side effect found",
            target_id=rec.get("target_id"), project_id=rec.get("project_id", ""))
        self.assertTrue(res["ok"], res)
        self._age_claims()
        drain3 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain3["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self._rec_for("harness:beta-r3")["state"], co.STATE_ACKED)
        self.assertEqual(self._receipt(dedup)["state"], cr.STATE_ACCEPTED)

    def test_proven_refusal_makes_retry_safe_and_counted(self):
        self.sessions = [{"id": "harness:alpha-r4", "status": "idle", "archived": False}]
        child = _child("harness:beta-r4", "harness:alpha-r4", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r4")
        self.deliver_result = (False, "parent refused")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(drain["delivery_audit"][0]["outcome"], "failed")
        rec = self._rec_for("harness:beta-r4")
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_REJECTED)
        self._age_claims()
        self.deliver_result = (True, "")
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self._rec_for("harness:beta-r4")["state"], co.STATE_ACKED)
        receipt = self._receipt(rec["dedup_id"])
        self.assertEqual(receipt["state"], cr.STATE_ACCEPTED)
        self.assertEqual(receipt["attempts"], 2)

    def test_busy_runtime_error_is_a_proven_rejected_not_ambiguous(self):
        self.sessions = [{"id": "harness:alpha-r5", "status": "idle", "archived": False}]
        child = _child("harness:beta-r5", "harness:alpha-r5", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r5")
        self.deliver_exc = RuntimeError("session is already busy")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "failed")
        self.assertIn("runtime_error", entry.get("transient", ""))
        rec = self._rec_for("harness:beta-r5")
        # The busy race refuses BEFORE any side effect (the warm pool raises
        # under its lock): a PROVEN rejection - safe retry, never a hold.
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_REJECTED)
        self._age_claims()
        self.deliver_exc = None
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_ACCEPTED)

    def test_unknown_exception_holds_ambiguous_never_blind_retries(self):
        self.sessions = [{"id": "harness:alpha-r6", "status": "idle", "archived": False}]
        child = _child("harness:beta-r6", "harness:alpha-r6", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r6")
        calls = {"n": 0}

        def exploding_deliver(target_id, message, *, sender="beta_callback", **kw):
            calls["n"] += 1
            raise ValueError("side effects not ruled out")

        drain = cw.drain_child_callbacks(**self._deps(deliver_fn=exploding_deliver))
        self.assertEqual(drain["delivered"], 0)
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "failed")
        self.assertIn("ValueError", entry.get("transient", ""))
        rec = self._rec_for("harness:beta-r6")
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_AMBIGUOUS)
        self.assertEqual(calls["n"], 1)
        # Replays HOLD: an unknown outcome is never blind-retried.
        self._age_claims()
        drain2 = cw.drain_child_callbacks(**self._deps(deliver_fn=exploding_deliver))
        self.assertEqual(drain2["delivery_audit"][0]["outcome"], "held_receipt")
        self.assertEqual(drain2["delivery_audit"][0]["receipt_reason"],
                         "ambiguous_reconciliation_required")
        self.assertEqual(calls["n"], 1)
        # Operator evidence: the transport DID accept -> confirm_accepted.
        res = self._receipt_store().reconcile(
            rec["dedup_id"], cr.RECONCILE_CONFIRM_ACCEPTED,
            reason="operator: wake found in session log",
            target_id=rec.get("target_id"), project_id=rec.get("project_id", ""))
        self.assertTrue(res["ok"], res)
        self._age_claims()
        drain3 = cw.drain_child_callbacks(**self._deps(deliver_fn=exploding_deliver))
        self.assertEqual(drain3["delivered"], 0)
        self.assertEqual(drain3["acked"], 1)
        self.assertEqual(calls["n"], 1)              # STILL exactly one call
        self.assertEqual(drain3["delivery_audit"][0]["outcome"],
                         "suppressed_accepted_receipt")
        self.assertEqual(self._rec_for("harness:beta-r6")["state"], co.STATE_ACKED)

    def test_accepted_receipt_under_wrong_identity_holds_not_suppresses(self):
        self.sessions = [{"id": "harness:alpha-r7", "status": "idle", "archived": False}]
        child = _child("harness:beta-r7", "harness:alpha-r7", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r7")
        rec = self._rec_for("harness:beta-r7")
        # SAME dedup id, DIFFERENT immutable target (a cutover / rotation
        # contradiction): hold auditable, never suppress, never overwrite,
        # never auto-drop the valid record.
        self._seed(rec, cr.STATE_ACCEPTED, target_id="harness:someone-else")
        rpath = cr.receipt_path_for(self.state_dir)
        before = rpath.read_text(encoding="utf-8")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "held_receipt")
        self.assertEqual(entry["receipt_reason"], "identity_mismatch")
        self.assertEqual(rpath.read_text(encoding="utf-8"), before)
        # Operator path: reconcile against the RECORD's current target is
        # refused (no current-target override); the receipt's own identity
        # is terminal (accepted) - the contradiction stays visible.
        store = self._receipt_store()
        res = store.reconcile(rec["dedup_id"], cr.RECONCILE_CONFIRM_REJECTED,
                              reason="operator: wrong-target receipt",
                              target_id="harness:alpha-r7")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        res = store.reconcile(rec["dedup_id"], cr.RECONCILE_DROP,
                              reason="operator: superseded",
                              target_id="harness:someone-else")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "not_reconcilable")
        view = cw.audit_view(state_dir=self.state_dir)
        self.assertEqual(len(view["undelivered"]), 1)  # valid work stays visible

    def test_pending_receipt_under_wrong_identity_holds_until_reconciled(self):
        self.sessions = [{"id": "harness:alpha-r7b", "status": "idle", "archived": False}]
        child = _child("harness:beta-r7b", "harness:alpha-r7b", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r7b")
        rec = self._rec_for("harness:beta-r7b")
        self._seed(rec, cr.STATE_PENDING_INTENT, target_id="harness:someone-else")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivery_audit"][0]["receipt_reason"], "identity_mismatch")
        self.assertEqual(self.delivered, [])
        # Drop the contradictory receipt under its ORIGINAL identity...
        res = self._receipt_store().reconcile(
            rec["dedup_id"], cr.RECONCILE_DROP,
            reason="operator: superseded by a newer wake",
            target_id="harness:someone-else")
        self.assertTrue(res["ok"], res)
        # ...but a DIFFERENT current identity still holds: the mismatch is a
        # contradiction, never auto-resolved - valid work stays durable.
        self._age_claims()
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivery_audit"][0]["outcome"], "held_receipt")
        self.assertEqual(drain2["delivery_audit"][0]["receipt_reason"], "identity_mismatch")
        self.assertEqual(self.delivered, [])
        view = cw.audit_view(state_dir=self.state_dir)
        self.assertEqual(len(view["undelivered"]), 1)

    def test_begin_intent_persist_failure_hard_stops_before_transport(self):
        self.sessions = [{"id": "harness:alpha-r8", "status": "idle", "archived": False}]
        child = _child("harness:beta-r8", "harness:alpha-r8", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r8")
        calls = {"n": 0}

        def counting_deliver(target_id, message, *, sender="beta_callback", **kw):
            calls["n"] += 1
            self.delivered.append((target_id, message, sender))
            return True, ""

        with mock.patch.object(cr.ReceiptStore, "begin_intent",
                               return_value={"ok": False, "reason": "persist_failed"}):
            drain = cw.drain_child_callbacks(**self._deps(deliver_fn=counting_deliver))
        # ANY intent persistence failure is a HARD STOP before deliver_fn:
        # an unpersisted permit must never gate a send.
        self.assertEqual(calls["n"], 0)
        self.assertEqual(drain["delivered"], 0)
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "held_receipt")
        self.assertEqual(entry["receipt_reason"], "begin:persist_failed")
        # Unpatched + aged: the send proceeds normally.
        self._age_claims()
        drain2 = cw.drain_child_callbacks(**self._deps(deliver_fn=counting_deliver))
        self.assertEqual(drain2["delivered"], 1)
        self.assertEqual(calls["n"], 1)
        rec = self._rec_for("harness:beta-r8")
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_ACCEPTED)

    def test_corrupt_receipt_document_holds_everything_and_is_never_overwritten(self):
        self.sessions = [{"id": "harness:alpha-r9", "status": "idle", "archived": False}]
        child = _child("harness:beta-r9", "harness:alpha-r9", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-r9")
        rpath = cr.receipt_path_for(self.state_dir)
        rpath.write_text("{not json", encoding="utf-8", newline="\n")
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(self.delivered, [])
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "held_receipt")
        self.assertEqual(entry["receipt_reason"], "document_corrupt")
        self.assertEqual(rpath.read_text(encoding="utf-8"), "{not json")
        # audit_view surfaces the fault, never raises.
        view = cw.audit_view(state_dir=self.state_dir)
        self.assertEqual(view["receipt_holds"], [])
        self.assertEqual(view["receipt_holds_error"], "document_corrupt")
        # Operator repair path: a valid empty document restores sending.
        rpath.write_text(json.dumps({"version": cr.RECEIPT_SCHEMA_VERSION,
                                     "updated_at": "", "receipts": {}}),
                         encoding="utf-8", newline="\n")
        self._age_claims()
        drain2 = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain2["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)

    def test_hot_path_consults_receipts(self):
        self.sessions = [{"id": "harness:alpha-h1", "status": "idle", "archived": False}]
        child = _child("harness:beta-h1", "harness:alpha-h1", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-h1")
        rec = self._rec_for("harness:beta-h1")
        self._seed(rec, cr.STATE_ACCEPTED)
        hot = cw.attempt_hot_delivery(child=child, **self._deps())
        self.assertFalse(hot["delivered"], hot)
        self.assertEqual(hot["queued"], 0)
        self.assertEqual(self.delivered, [])          # the transport NEVER ran
        entry = hot["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "suppressed_accepted_receipt")
        self.assertEqual(self._rec_for("harness:beta-h1")["state"], co.STATE_ACKED)
        self.assertEqual(self._receipt(rec["dedup_id"])["state"], cr.STATE_ACCEPTED)

    def test_hot_watcher_reentry_single_winner(self):
        # A HOT attempt claims and enters the transport (permit held). The
        # claim TTL then expires while the slow send is still running (a
        # suspended "zombie") and the WATCHER replays: ``retry_pending``
        # releases the aged orphan, but the pending_intent permit makes the
        # replay HOLD - the transport runs exactly once. The zombie's late
        # acceptance still persists durably; its stale-token ack is refused
        # (bad_claim) and a later replay suppresses + acks.
        self.sessions = [{"id": "harness:alpha-sw", "status": "idle", "archived": False}]
        child = _child("harness:beta-sw", "harness:alpha-sw", fin=FIN)
        cw.enqueue_child_done(child, **self._enqueue_kwargs())
        self._write_child_meta("beta-sw")
        rec = self._rec_for("harness:beta-sw")
        dedup = rec["dedup_id"]
        gate = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def slow_deliver(target_id, message, *, sender="beta_callback", **kw):
            calls["n"] += 1
            gate.set()
            if not release.wait(10):
                raise AssertionError("slow delivery was never released")
            self.delivered.append((target_id, message, sender))
            return True, ""

        result: dict = {}

        def run_hot():
            result["hot"] = cw.attempt_hot_delivery(
                child=child, **self._deps(deliver_fn=slow_deliver))

        t = threading.Thread(target=run_hot, daemon=True)
        t.start()
        self.assertTrue(gate.wait(10), "hot attempt never entered the transport")
        # The TTL expires while the slow send is still inside deliver_fn.
        self._age_claims()
        drain = cw.drain_child_callbacks(**self._deps())
        self.assertEqual(drain["delivered"], 0)
        self.assertEqual(calls["n"], 1)               # the replay NEVER re-sends
        entry = drain["delivery_audit"][0]
        self.assertEqual(entry["outcome"], "held_receipt")
        self.assertEqual(entry["receipt_reason"], "pending_intent_hold")
        release.set()
        t.join(10)
        # The zombie's acceptance persisted durably (permit -> accepted)...
        self.assertEqual(self._receipt(dedup)["state"], cr.STATE_ACCEPTED)
        # ...and the final state is durable + acked: the zombie's own ack
        # lost the claim race (bad_claim), so the next replay suppresses +
        # acks citing the receipt - never a duplicate wake.
        self._age_claims()
        cw.drain_child_callbacks(**self._deps())
        self.assertEqual(calls["n"], 1)               # STILL exactly once
        self.assertEqual(self._rec_for("harness:beta-sw")["state"], co.STATE_ACKED)
        self.assertEqual(self._receipt(dedup)["state"], cr.STATE_ACCEPTED)

    def test_audit_view_exposes_receipt_holds(self):
        self.sessions = [{"id": "harness:alpha-ah", "status": "idle", "archived": False}]
        for suffix, seed_state in (("a1", cr.STATE_PENDING_INTENT),
                                   ("a2", cr.STATE_AMBIGUOUS),
                                   ("a3", None)):
            child = _child("harness:beta-ah-%s" % suffix, "harness:alpha-ah", fin=FIN)
            cw.enqueue_child_done(child, **self._enqueue_kwargs())
            rec = self._rec_for("harness:beta-ah-%s" % suffix)
            if seed_state:
                self._seed(rec, seed_state, reason="seeded hold")
            self._write_child_meta("beta-ah-%s" % suffix)
        drain = cw.drain_child_callbacks(**self._deps())
        # a1 / a2 hold (their receipts pre-existed); a3 delivers.
        self.assertEqual(drain["delivered"], 1)
        self.assertEqual(len(self.delivered), 1)
        view = cw.audit_view(state_dir=self.state_dir)
        self.assertNotIn("receipt_holds_error", view)
        held_ids = [h["dedup_id"] for h in view["receipt_holds"]]
        self.assertEqual(len(held_ids), 2)
        self.assertEqual(held_ids, sorted(held_ids))     # deterministic order
        states = {h["dedup_id"]: h["state"] for h in view["receipt_holds"]}
        self.assertIn(cr.STATE_PENDING_INTENT, states.values())
        self.assertIn(cr.STATE_AMBIGUOUS, states.values())
        # The delivered receipt (accepted) is NOT a hold.
        rec3 = self._rec_for("harness:beta-ah-a3")
        self.assertNotIn(rec3["dedup_id"], held_ids)
        # A corrupt receipt document surfaces as an error, never raises.
        cr.receipt_path_for(self.state_dir).write_text("{oops", encoding="utf-8",
                                                       newline="\n")
        view2 = cw.audit_view(state_dir=self.state_dir)
        self.assertEqual(view2["receipt_holds"], [])
        self.assertEqual(view2["receipt_holds_error"], "document_corrupt")


if __name__ == "__main__":
    unittest.main()