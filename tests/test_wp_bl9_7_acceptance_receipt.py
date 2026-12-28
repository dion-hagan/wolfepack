#!/usr/bin/env python3
"""wp-bl9.7: durable transport-acceptance receipt tests (hermetic, component-only).

Covers the ``callback_receipt`` admission lifecycle: pending intent vs
accepted vs ambiguous vs rejected vs dropped; the immutable dedup +
target/project identity (a mismatch is refused, never overwritten);
explicit audited reconciliation; the fail-closed ``replay_decision``
contract (send / suppress / hold); the bead's crash-window matrix
(before-admission failure -> safe retry; verified acceptance before the
ack -> the receipt suppresses the duplicate across a restart; unknown
outcome -> durable hold, never a blind resend); restart persistence via
fresh store instances; concurrency over two store instances on one
directory; never-fabricate rules (proof required; a corrupt document is
never treated as absent); persist faults; and strict path validation.

The end-to-end tests drive a fake ``deliver_fn`` through the exact
minimal future-wiring sequence documented in the module docstring. This
slice touches NO server.py or callback_wiring.py hook, so current M3b
behaviour is unchanged until the receipt is actually wired.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import callback_receipt as cr  # noqa: E402

T1 = "harness:beta-t1"
P1 = "proj-one"


class _ReceiptTestBase(unittest.TestCase):

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="cb-receipt-")
        self.addCleanup(td.cleanup)
        self.state_dir = pathlib.Path(td.name)
        self.store = cr.ReceiptStore(self.state_dir)

    def _doc(self):
        path = cr.receipt_path_for(self.state_dir)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _raw_doc_text(self):
        path = cr.receipt_path_for(self.state_dir)
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")

    def _rec(self, dedup):
        doc = self._doc()
        return (doc or {}).get("receipts", {}).get(dedup)

    def _fresh_store(self):
        """A brand-new store instance over the same directory: the restart."""
        return cr.ReceiptStore(self.state_dir)

    def _replay(self, dedup, *, target_id=T1, project_id=P1, store=None):
        return cr.replay_decision(store or self.store, dedup,
                                  target_id=target_id, project_id=project_id)


class TestIdentityAndValidation(_ReceiptTestBase):

    def test_strict_path_validation(self):
        with self.assertRaises(ValueError):
            cr.receipt_path_for("")
        with self.assertRaises(ValueError):
            cr.receipt_path_for("   ")
        path = cr.receipt_path_for(self.state_dir)
        self.assertEqual(path, self.state_dir / cr.RECEIPT_FILENAME)
        self.assertEqual(self.store.path, path)

    def test_bad_identity_refused_and_no_document_written(self):
        for kwargs in ({"dedup_id": "", "target_id": T1},
                       {"dedup_id": "cb-a", "target_id": ""},
                       {"dedup_id": "  ", "target_id": T1}):
            res = self.store.record_intent(**kwargs)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "bad_identity")
        self.assertIsNone(self._doc())

    def test_same_dedup_different_target_refused_never_overwritten(self):
        self.assertTrue(self.store.record_intent(
            dedup_id="cb-i", target_id=T1, project_id=P1)["ok"])
        res = self.store.record_accepted(
            dedup_id="cb-i", target_id="harness:beta-t2", project_id=P1,
            proof="gate_returned_true")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        self.assertEqual(res["existing"]["target_id"], T1)
        self.assertEqual(res["given"]["target_id"], "harness:beta-t2")
        rec = self._rec("cb-i")
        self.assertEqual(rec["target_id"], T1)
        self.assertEqual(rec["state"], cr.STATE_PENDING_INTENT)

    def test_same_dedup_different_project_refused(self):
        self.assertTrue(self.store.record_intent(
            dedup_id="cb-ip", target_id=T1, project_id=P1)["ok"])
        res = self.store.record_accepted(
            dedup_id="cb-ip", target_id=T1, project_id="proj-two",
            proof="gate_returned_true")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        # An empty project against a declared one is also a mismatch.
        res = self.store.record_ambiguous(
            dedup_id="cb-ip", target_id=T1, project_id="",
            reason="spawn thread died before pid stamp")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        self.assertEqual(self._rec("cb-ip")["project_id"], P1)

    def test_replay_with_mismatched_identity_holds(self):
        self.store.record_intent(dedup_id="cb-id", target_id=T1, project_id=P1)
        self.store.record_accepted(dedup_id="cb-id", target_id=T1,
                                   project_id=P1, proof="gate_returned_true")
        dec = self._replay("cb-id", target_id="harness:beta-t9")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "identity_mismatch")
        dec = self._replay("cb-id", target_id=T1, project_id="proj-x")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "identity_mismatch")
        # The matching identity still sees the accepted receipt.
        dec = self._replay("cb-id")
        self.assertEqual(dec["action"], cr.ACTION_SUPPRESS)


class TestAdmissionLifecycle(_ReceiptTestBase):

    def test_pending_intent_terminalizes_all_ways(self):
        self.assertTrue(self.store.record_intent(
            dedup_id="cb-t-a", target_id=T1, project_id=P1,
            child_id="harness:beta-t1", turn_seq=1,
            finished_at="2026-12-23T10:00:00Z")["ok"])
        rec = self._rec("cb-t-a")
        self.assertEqual(rec["state"], cr.STATE_PENDING_INTENT)
        self.assertEqual(rec["child_id"], "harness:beta-t1")
        self.assertEqual(rec["turn_seq"], "1")
        self.assertEqual(rec["attempts"], 1)
        self.assertTrue(self.store.record_accepted(
            dedup_id="cb-t-a", target_id=T1, project_id=P1,
            proof="gate_returned_true")["ok"])
        self.assertEqual(self._rec("cb-t-a")["state"], cr.STATE_ACCEPTED)

        self.store.record_intent(dedup_id="cb-t-b", target_id=T1)
        self.assertTrue(self.store.record_ambiguous(
            dedup_id="cb-t-b", target_id=T1,
            reason="cold spawn raised after _launch_worker")["ok"])
        self.assertEqual(self._rec("cb-t-b")["state"], cr.STATE_AMBIGUOUS)

        self.store.record_intent(dedup_id="cb-t-c", target_id=T1)
        self.assertTrue(self.store.record_rejected(
            dedup_id="cb-t-c", target_id=T1,
            reason="parent_missing")["ok"])
        self.assertEqual(self._rec("cb-t-c")["state"], cr.STATE_REJECTED)

    def test_rejected_retry_is_safe_and_counted(self):
        self.store.record_intent(dedup_id="cb-r", target_id=T1, project_id=P1)
        self.store.record_rejected(dedup_id="cb-r", target_id=T1,
                                   project_id=P1, reason="parent_missing")
        dec = self._replay("cb-r")
        self.assertEqual(dec["action"], cr.ACTION_SEND)
        self.assertEqual(dec["reason"], "rejected_retry_safe")
        # The safe retry starts a fresh pending attempt on the same dedup.
        res = self.store.record_intent(dedup_id="cb-r", target_id=T1,
                                       project_id=P1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 2)
        rec = self._rec("cb-r")
        self.assertEqual(rec["state"], cr.STATE_PENDING_INTENT)
        self.assertEqual(rec["reason"], "")  # the refusal reason is history
        states = [h["state"] for h in rec["history"]]
        self.assertEqual(states, [cr.STATE_PENDING_INTENT, cr.STATE_REJECTED,
                                  cr.STATE_PENDING_INTENT])
        self.assertTrue(self.store.record_accepted(
            dedup_id="cb-r", target_id=T1, project_id=P1,
            proof="gate_returned_true")["ok"])
        self.assertEqual(self._replay("cb-r")["action"], cr.ACTION_SUPPRESS)

    def test_accepted_is_terminal_and_rerecord_is_a_noop(self):
        self.store.record_intent(dedup_id="cb-acc", target_id=T1)
        self.store.record_accepted(dedup_id="cb-acc", target_id=T1,
                                   proof="gate_returned_true")
        res = self.store.record_ambiguous(dedup_id="cb-acc", target_id=T1,
                                          reason="late doubt")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "terminal_receipt")
        res = self.store.record_rejected(dedup_id="cb-acc", target_id=T1,
                                         reason="reconsidered")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "terminal_receipt")
        res = self.store.record_intent(dedup_id="cb-acc", target_id=T1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "terminal_receipt")
        # Idempotent re-record of the SAME terminal state: harmless no-op,
        # the first-written proof and receipt are kept exactly as-is.
        res = self.store.record_accepted(dedup_id="cb-acc", target_id=T1,
                                         proof="second proof")
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("changed"))
        self.assertEqual(self._rec("cb-acc")["proof"], "gate_returned_true")

    def test_ambiguous_is_reconcile_only(self):
        self.store.record_intent(dedup_id="cb-amb", target_id=T1, project_id=P1)
        self.store.record_ambiguous(dedup_id="cb-amb", target_id=T1,
                                    project_id=P1,
                                    reason="exception with side effects unruled")
        for res in (self.store.record_accepted(dedup_id="cb-amb", target_id=T1,
                                               project_id=P1, proof="p"),
                    self.store.record_rejected(dedup_id="cb-amb", target_id=T1,
                                               project_id=P1, reason="r"),
                    self.store.record_intent(dedup_id="cb-amb", target_id=T1,
                                             project_id=P1)):
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "ambiguous_requires_reconcile")
        dec = self._replay("cb-amb")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "ambiguous_reconciliation_required")

    def test_dropped_is_explicit_and_terminal(self):
        self.store.record_intent(dedup_id="cb-drop", target_id=T1, project_id=P1)
        self.store.record_ambiguous(dedup_id="cb-drop", target_id=T1,
                                    project_id=P1, reason="unknown")
        res = self.store.reconcile("cb-drop", cr.RECONCILE_DROP,
                                   reason="operator: child cancelled")
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], cr.STATE_DROPPED)
        dec = self._replay("cb-drop")
        self.assertEqual(dec["action"], cr.ACTION_SUPPRESS)
        self.assertEqual(dec["reason"], "dropped_by_reconciliation")
        res = self.store.record_intent(dedup_id="cb-drop", target_id=T1,
                                       project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "terminal_receipt")
        # The drop is audited, never silent.
        rec = self._rec("cb-drop")
        self.assertEqual(rec["history"][-1]["state"], cr.STATE_DROPPED)
        self.assertIn("operator: child cancelled", rec["history"][-1]["reason"])

    def test_attempts_and_bounded_history(self):
        dedup = "cb-hist"
        self.store.record_intent(dedup_id=dedup, target_id=T1)
        for _ in range(5):
            self.store.record_rejected(dedup_id=dedup, target_id=T1,
                                       reason="parent_missing")
            res = self.store.record_intent(dedup_id=dedup, target_id=T1)
            self.assertTrue(res["ok"])
        rec = self._rec(dedup)
        self.assertEqual(rec["attempts"], 6)  # first + five retries
        self.assertEqual(rec["state"], cr.STATE_PENDING_INTENT)
        self.assertLessEqual(len(rec["history"]), cr._HISTORY_CAP)
        self.assertGreaterEqual(len(rec["history"]), 2)


class TestReconcile(_ReceiptTestBase):

    def test_confirm_accepted_from_ambiguous(self):
        self.store.record_intent(dedup_id="cb-ra", target_id=T1, project_id=P1)
        self.store.record_ambiguous(dedup_id="cb-ra", target_id=T1,
                                    project_id=P1,
                                    reason="spawn thread died unproven")
        res = self.store.reconcile("cb-ra", cr.RECONCILE_CONFIRM_ACCEPTED,
                                   reason="worker pid observed running")
        self.assertTrue(res["ok"])
        rec = self._rec("cb-ra")
        self.assertEqual(rec["state"], cr.STATE_ACCEPTED)
        self.assertEqual(rec["proof"], "reconcile:worker pid observed running")
        self.assertEqual(self._replay("cb-ra")["action"], cr.ACTION_SUPPRESS)

    def test_crashed_pending_intent_holds_then_reconciles(self):
        # Crash mid-attempt: the intent is durable, no terminal write ever
        # lands. Replay must HOLD, never resend.
        self.store.record_intent(dedup_id="cb-crash", target_id=T1, project_id=P1)
        store2 = self._fresh_store()  # the restart
        dec = self._replay("cb-crash", store=store2)
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "pending_intent_hold")
        # The operator proves the spawn never happened -> retry is safe.
        res = store2.reconcile("cb-crash", cr.RECONCILE_CONFIRM_REJECTED,
                               reason="no worker process ever spawned")
        self.assertTrue(res["ok"])
        dec = self._replay("cb-crash", store=store2)
        self.assertEqual(dec["action"], cr.ACTION_SEND)

    def test_reconcile_validates_resolution_reason_and_identity(self):
        self.store.record_intent(dedup_id="cb-rv", target_id=T1)
        res = self.store.reconcile("cb-rv", "confirm_maybe", reason="x")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "bad_resolution")
        res = self.store.reconcile("cb-rv", cr.RECONCILE_DROP, reason="  ")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "bad_reason")
        res = self.store.reconcile("cb-nope", cr.RECONCILE_DROP, reason="x")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "not_found")
        res = self.store.reconcile("cb-rv", cr.RECONCILE_DROP, reason="x",
                                   target_id="harness:beta-other")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        # The record is untouched by every refusal.
        self.assertEqual(self._rec("cb-rv")["state"], cr.STATE_PENDING_INTENT)

    def test_accepted_is_not_reconcilable(self):
        self.store.record_intent(dedup_id="cb-rn", target_id=T1)
        self.store.record_accepted(dedup_id="cb-rn", target_id=T1,
                                   proof="gate_returned_true")
        res = self.store.reconcile("cb-rn", cr.RECONCILE_CONFIRM_REJECTED,
                                   reason="reconsidered")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "not_reconcilable")
        self.assertEqual(self._rec("cb-rn")["state"], cr.STATE_ACCEPTED)


class TestReplayDecisionContract(_ReceiptTestBase):

    def test_no_receipt_sends(self):
        dec = self._replay("cb-never-seen")
        self.assertEqual(dec["action"], cr.ACTION_SEND)
        self.assertEqual(dec["reason"], "no_receipt")
        self.assertIsNone(dec["state"])

    def test_bad_identity_holds(self):
        dec = cr.replay_decision(self.store, "", target_id=T1)
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "bad_identity")
        dec = cr.replay_decision(self.store, "cb-x", target_id="  ")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "bad_identity")

    def test_corrupt_document_fails_closed_and_is_never_overwritten(self):
        path = cr.receipt_path_for(self.state_dir)
        path.write_text("{not json", encoding="utf-8", newline="\n")
        lk = self.store.lookup("cb-x", target_id=T1)
        self.assertFalse(lk["ok"])
        self.assertEqual(lk["reason"], "document_corrupt")
        res = self.store.record_intent(dedup_id="cb-x", target_id=T1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "document_corrupt")
        dec = self._replay("cb-x")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        # Fail closed: a corrupt receipt document is NEVER read as
        # "no receipt" (which would mean safe to send).
        self.assertNotEqual(dec["action"], cr.ACTION_SEND)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_empty_file_is_corrupt_not_fresh(self):
        path = cr.receipt_path_for(self.state_dir)
        path.write_text("", encoding="utf-8", newline="\n")
        dec = self._replay("cb-x")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "document_corrupt")

    def test_unknown_state_holds(self):
        doc = {"version": cr.RECEIPT_SCHEMA_VERSION, "updated_at": "",
               "receipts": {"cb-u": {"dedup_id": "cb-u", "target_id": T1,
                                     "project_id": P1, "state": "weird"}}}
        path = cr.receipt_path_for(self.state_dir)
        path.write_text(json.dumps(doc), encoding="utf-8", newline="\n")
        dec = self._replay("cb-u")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "unknown_receipt_state")
        self.assertEqual(dec["state"], "weird")


class TestWiredCrashWindows(_ReceiptTestBase):
    """The bead's acceptance matrix through the documented future wiring."""

    def _wired_attempt(self, deliver_fn, dedup, *, target_id=T1, project_id=P1,
                       child_id="harness:beta-w", store=None):
        """The module docstring's minimal future wiring, hermetically:
        replay decision first; then intent; then the gate call; then the
        receipt (accepted BEFORE any ack write, which this test simulates
        by never writing one)."""
        store = store or self.store
        decision = cr.replay_decision(store, dedup, target_id=target_id,
                                      project_id=project_id)
        if decision["action"] != cr.ACTION_SEND:
            return decision
        store.record_intent(dedup_id=dedup, target_id=target_id,
                            project_id=project_id, child_id=child_id)
        try:
            ok, err = deliver_fn(dedup)
        except Exception as exc:
            store.record_ambiguous(dedup_id=dedup, target_id=target_id,
                                   project_id=project_id,
                                   reason=str(exc)[:300], child_id=child_id)
            return {"sent": True, "exception": str(exc)}
        if ok:
            store.record_accepted(dedup_id=dedup, target_id=target_id,
                                  project_id=project_id,
                                  proof="gate_returned_true", child_id=child_id)
        else:
            store.record_rejected(dedup_id=dedup, target_id=target_id,
                                  project_id=project_id, reason=err,
                                  child_id=child_id)
        return {"sent": True, "ok": ok, "err": err}

    def test_pre_admission_failure_then_safe_retry(self):
        calls = []

        def deliver(dedup):
            calls.append(dedup)
            return (False, "parent_missing") if len(calls) == 1 else (True, "")

        out = self._wired_attempt(deliver, "cb-w1")
        self.assertEqual(out["ok"], False)
        self.assertEqual(self._rec("cb-w1")["state"], cr.STATE_REJECTED)
        dec = self._replay("cb-w1")
        self.assertEqual(dec["action"], cr.ACTION_SEND)  # safe retry
        out = self._wired_attempt(deliver, "cb-w1")
        self.assertEqual(out["ok"], True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._rec("cb-w1")["state"], cr.STATE_ACCEPTED)
        self.assertEqual(self._rec("cb-w1")["attempts"], 2)  # retry counted

    def test_acceptance_before_ack_suppresses_duplicate_across_restart(self):
        calls = []

        def deliver(dedup):
            calls.append(dedup)
            return (True, "")

        out = self._wired_attempt(deliver, "cb-w2")
        self.assertEqual(out["ok"], True)
        # CRASH WINDOW: the process dies after transport acceptance and
        # BEFORE the outbox ack write. The receipt is already durable.
        store2 = self._fresh_store()  # the restart
        dec = self._replay("cb-w2", store=store2)
        self.assertEqual(dec["action"], cr.ACTION_SUPPRESS)
        self.assertEqual(dec["reason"], "accepted_receipt")
        self.assertEqual(dec["state"], cr.STATE_ACCEPTED)
        # A wired replay consults the decision and never calls the gate.
        dec2 = self._wired_attempt(deliver, "cb-w2", store=store2)
        self.assertEqual(dec2["action"], cr.ACTION_SUPPRESS)
        self.assertEqual(len(calls), 1)  # NO duplicate wake
        self.assertEqual(self._rec("cb-w2")["proof"], "gate_returned_true")

    def test_mid_call_crash_holds_and_never_blind_resends(self):
        # The process dies BETWEEN record_intent and any terminal write:
        # the outcome is unknown. Replay holds; only reconciliation moves.
        self.store.record_intent(dedup_id="cb-w3", target_id=T1, project_id=P1)
        store2 = self._fresh_store()
        for _ in range(3):  # repeated replays keep holding, never resend
            dec = self._replay("cb-w3", store=store2)
            self.assertEqual(dec["action"], cr.ACTION_HOLD)
            self.assertEqual(dec["reason"], "pending_intent_hold")
        # Reconcile proves rejection -> only THEN is the retry safe.
        store2.reconcile("cb-w3", cr.RECONCILE_CONFIRM_REJECTED,
                         reason="spawn never reached the pool")
        dec = self._replay("cb-w3", store=store2)
        self.assertEqual(dec["action"], cr.ACTION_SEND)

    def test_exception_after_kickoff_is_ambiguous_not_rejected(self):
        def deliver(dedup):
            raise RuntimeError("meta stamp failed after _launch_worker")

        out = self._wired_attempt(deliver, "cb-w4")
        self.assertIn("exception", out)
        rec = self._rec("cb-w4")
        self.assertEqual(rec["state"], cr.STATE_AMBIGUOUS)
        self.assertNotEqual(rec["state"], cr.STATE_REJECTED)
        self.assertIn("_launch_worker", rec["reason"])
        # Unknown outcome: durable hold, never an unconditional retry.
        for _ in range(2):
            dec = self._replay("cb-w4")
            self.assertEqual(dec["action"], cr.ACTION_HOLD)
        # The operator confirms the spawn DID happen -> suppress forever.
        self.store.reconcile("cb-w4", cr.RECONCILE_CONFIRM_ACCEPTED,
                             reason="pid 4242 observed in the pool")
        self.assertEqual(self._replay("cb-w4")["action"], cr.ACTION_SUPPRESS)

    def test_never_fabricates_acceptance(self):
        res = self.store.record_accepted(dedup_id="cb-w5", target_id=T1,
                                         proof="")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "proof_required")
        res = self.store.record_ambiguous(dedup_id="cb-w5", target_id=T1,
                                          reason="")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "reason_required")
        res = self.store.record_rejected(dedup_id="cb-w5", target_id=T1,
                                         reason="")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "reason_required")
        self.assertIsNone(self._rec("cb-w5"))
        # No receipt at all -> send (the absence is never an acceptance,
        # and never a suppression either).
        self.assertEqual(self._replay("cb-w5")["action"], cr.ACTION_SEND)


class TestPersistenceAndConcurrency(_ReceiptTestBase):

    def test_all_states_survive_restart(self):
        self.store.record_intent(dedup_id="cb-p1", target_id=T1, project_id=P1)
        self.store.record_intent(dedup_id="cb-p2", target_id=T1, project_id=P1)
        self.store.record_accepted(dedup_id="cb-p2", target_id=T1,
                                   project_id=P1, proof="gate_returned_true")
        self.store.record_intent(dedup_id="cb-p3", target_id=T1, project_id=P1)
        self.store.record_ambiguous(dedup_id="cb-p3", target_id=T1,
                                    project_id=P1, reason="unknown")
        self.store.record_intent(dedup_id="cb-p4", target_id=T1, project_id=P1)
        self.store.record_rejected(dedup_id="cb-p4", target_id=T1,
                                   project_id=P1, reason="parent_archived")
        self.store.record_intent(dedup_id="cb-p5", target_id=T1, project_id=P1)
        self.store.reconcile("cb-p5", cr.RECONCILE_DROP, reason="cancelled")
        store2 = self._fresh_store()
        doc = store2.lookup("cb-p1")["receipt"]
        self.assertIsNotNone(doc)
        expected = {"cb-p1": cr.STATE_PENDING_INTENT,
                    "cb-p2": cr.STATE_ACCEPTED,
                    "cb-p3": cr.STATE_AMBIGUOUS,
                    "cb-p4": cr.STATE_REJECTED,
                    "cb-p5": cr.STATE_DROPPED}
        for dedup, state in expected.items():
            lk = store2.lookup(dedup, target_id=T1, project_id=P1)
            self.assertTrue(lk["ok"], dedup)
            self.assertTrue(lk["found"], dedup)
            self.assertEqual(lk["state"], state, dedup)
            self.assertTrue(lk["identity_match"], dedup)
        full = json.loads(cr.receipt_path_for(self.state_dir)
                          .read_text(encoding="utf-8"))
        self.assertEqual(full["version"], cr.RECEIPT_SCHEMA_VERSION)
        self.assertEqual(len(full["receipts"]), 5)

    def test_two_instances_one_directory_share_state(self):
        store_a = cr.ReceiptStore(self.state_dir)
        store_b = self._fresh_store()
        store_a.record_intent(dedup_id="cb-two", target_id=T1, project_id=P1)
        lk = store_b.lookup("cb-two", target_id=T1)
        self.assertEqual(lk["state"], cr.STATE_PENDING_INTENT)
        res = store_b.record_accepted(dedup_id="cb-two", target_id=T1,
                                      project_id=P1, proof="gate_returned_true")
        self.assertTrue(res["ok"])
        self.assertEqual(store_a.lookup("cb-two")["state"], cr.STATE_ACCEPTED)

    def test_concurrent_threads_stay_consistent(self):
        errors = []
        barrier = threading.Barrier(13)

        def own(dedup):
            try:
                barrier.wait(timeout=10)
                self.store.record_intent(dedup_id=dedup, target_id=T1)
                res = self.store.record_accepted(dedup_id=dedup, target_id=T1,
                                                 proof="gate_returned_true")
                assert res["ok"], res
            except Exception as exc:  # pragma: no cover - test diagnostic
                errors.append(exc)

        def shared_intent():
            try:
                barrier.wait(timeout=10)
                res = self.store.record_intent(dedup_id="cb-shared",
                                               target_id=T1)
                assert res["ok"], res
            except Exception as exc:  # pragma: no cover - test diagnostic
                errors.append(exc)

        threads = [threading.Thread(target=own, args=("cb-c%d" % i,))
                   for i in range(8)]
        threads += [threading.Thread(target=shared_intent) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        doc = json.loads(cr.receipt_path_for(self.state_dir)
                         .read_text(encoding="utf-8"))
        receipts = doc["receipts"]
        self.assertEqual(len(receipts), 9)
        for i in range(8):
            self.assertEqual(receipts["cb-c%d" % i]["state"],
                             cr.STATE_ACCEPTED)
        shared = receipts["cb-shared"]
        self.assertEqual(shared["state"], cr.STATE_PENDING_INTENT)
        self.assertEqual(shared["attempts"], 5)  # serialized re-intents

    def test_persist_failure_reported_not_raised(self):
        # A state_dir blocked by a regular file: every write path must
        # report the fault and never raise; the adapter's contract treats
        # persist_failed on record_intent as a hard stop before deliver_fn.
        blocker = self.state_dir / "blocked"
        blocker.write_text("x", encoding="utf-8", newline="\n")
        store = cr.ReceiptStore(blocker)
        res = store.record_intent(dedup_id="cb-pf", target_id=T1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "persist_failed")
        res = store.record_accepted(dedup_id="cb-pf", target_id=T1,
                                    proof="gate_returned_true")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "persist_failed")
        res = store.reconcile("cb-pf", cr.RECONCILE_DROP, reason="x")
        # No document can exist under a file-as-parent, so reconcile tells
        # the truth (not_found); the create-and-write record ops above are
        # the ones that surface the persist fault itself.
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "not_found")
        dec = cr.replay_decision(store, "cb-pf", target_id=T1)
        # Read-side degradation is explicit: no document exists, so the
        # contract stays truthful (send) while every WRITE is refused.
        # The wired adapter treats persist_failed on record_intent as a
        # hard stop before calling deliver_fn - an unpersisted intent must
        # never gate a send.
        self.assertEqual(dec["action"], cr.ACTION_SEND)
        self.assertTrue(blocker.is_file())  # the fault is reported, not forced


class TestBeginIntentPermit(_ReceiptTestBase):
    """wp-bl9.7 wiring: ``begin_intent`` is the atomic single-winner permit -
    the ONLY durable authorization for a wired send. A separate lookup (or
    an existing pending intent) must NEVER authorize a second send."""

    def test_new_intent_permits_exactly_one_send(self):
        first = self.store.begin_intent(dedup_id="cb-perm", target_id=T1, project_id=P1,
                                        child_id="harness:beta-p", turn_seq="3",
                                        finished_at="2026-12-23T10:00:00Z")
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["state"], cr.STATE_PENDING_INTENT)
        self.assertEqual(first["attempts"], 1)
        before = self._raw_doc_text()
        # The EXISTING pending intent never authorizes a second send.
        second = self.store.begin_intent(dedup_id="cb-perm", target_id=T1, project_id=P1)
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "already_pending_intent")
        # The refusal did not touch the record.
        self.assertEqual(self._raw_doc_text(), before)
        self.assertEqual(self._rec("cb-perm")["attempts"], 1)
        dec = self._replay("cb-perm")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "pending_intent_hold")

    def test_rejected_intent_permits_a_fresh_counted_retry(self):
        self.store.begin_intent(dedup_id="cb-perm2", target_id=T1, project_id=P1)
        rej = self.store.record_rejected(dedup_id="cb-perm2", target_id=T1, project_id=P1,
                                         reason="proven pre-admission refusal")
        self.assertTrue(rej["ok"], rej)
        second = self.store.begin_intent(dedup_id="cb-perm2", target_id=T1, project_id=P1)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["state"], cr.STATE_PENDING_INTENT)
        self.assertEqual(second["attempts"], 2)
        # The permit authorizes the SEND; replaying the still-pending record
        # holds (the send authorization is the permit itself).
        dec = self._replay("cb-perm2")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "pending_intent_hold")

    def test_terminal_and_ambiguous_states_refuse_the_permit(self):
        # accepted: terminal.
        self.store.begin_intent(dedup_id="cb-perm3", target_id=T1, project_id=P1)
        self.store.record_accepted(dedup_id="cb-perm3", target_id=T1, project_id=P1,
                                   proof="gate_returned_true")
        res = self.store.begin_intent(dedup_id="cb-perm3", target_id=T1, project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "terminal_receipt")
        # ambiguous: reconciliation-only.
        self.store.begin_intent(dedup_id="cb-perm4", target_id=T1, project_id=P1)
        self.store.record_ambiguous(dedup_id="cb-perm4", target_id=T1, project_id=P1,
                                    reason="side effects not ruled out")
        res = self.store.begin_intent(dedup_id="cb-perm4", target_id=T1, project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "ambiguous_requires_reconcile")
        # dropped (via explicit reconciliation): terminal.
        self.store.begin_intent(dedup_id="cb-perm5", target_id=T1, project_id=P1)
        self.store.reconcile("cb-perm5", cr.RECONCILE_DROP, reason="operator decision")
        res = self.store.begin_intent(dedup_id="cb-perm5", target_id=T1, project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "terminal_receipt")

    def test_permit_identity_mismatch_refused_and_never_overwrites(self):
        self.store.begin_intent(dedup_id="cb-perm6", target_id=T1, project_id=P1)
        before = self._raw_doc_text()
        res = self.store.begin_intent(dedup_id="cb-perm6", target_id="harness:other",
                                      project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        res = self.store.begin_intent(dedup_id="cb-perm6", target_id=T1,
                                      project_id="proj-two")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "identity_mismatch")
        self.assertEqual(self._raw_doc_text(), before)

    def test_permit_persist_failure_is_a_hard_stop(self):
        # Same fault shape as the record ops: an unpersisted permit NEVER
        # authorizes a send (the wired adapter hard-stops on this result).
        blocker = self.state_dir / "blocked"
        blocker.write_text("x", encoding="utf-8", newline="\n")
        store = cr.ReceiptStore(blocker)
        res = store.begin_intent(dedup_id="cb-perm7", target_id=T1, project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "persist_failed")

    def test_concurrent_begin_intent_single_winner(self):
        # N independent store instances over one directory: exactly ONE
        # winner holds the send authorization; every loser is told so and
        # the record is untouched by the losers.
        n = 8
        barrier = threading.Barrier(n)
        results: list = []
        results_lock = threading.Lock()

        def worker():
            store = cr.ReceiptStore(self.state_dir)
            barrier.wait()
            res = store.begin_intent(dedup_id="cb-race", target_id=T1, project_id=P1)
            with results_lock:
                results.append(res)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(len(results), n)
        self.assertEqual(len([r for r in results if r["ok"]]), 1)
        for r in results:
            if not r["ok"]:
                self.assertEqual(r["reason"], "already_pending_intent")
        self.assertEqual(self._rec("cb-race")["attempts"], 1)


class TestSchemaGateSF1(_ReceiptTestBase):
    """SF1: exact schema-version gate + malformed-entry validation. A
    document from another version, or carrying a malformed entry, is never
    trusted: every operation fails closed and the file is never overwritten
    (it is evidence, not a cache)."""

    def _write_raw(self, text):
        cr.receipt_path_for(self.state_dir).write_text(text, encoding="utf-8",
                                                       newline="\n")
        return text

    def test_wrong_schema_version_fails_closed_and_never_overwrites(self):
        raw = self._write_raw(json.dumps({"version": 2, "updated_at": "",
                                          "receipts": {}}))
        lk = self.store.lookup("cb-sf", target_id=T1, project_id=P1)
        self.assertFalse(lk["ok"])
        self.assertEqual(lk["reason"], "unsupported_schema_version")
        dec = self._replay("cb-sf")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "unsupported_schema_version")
        res = self.store.begin_intent(dedup_id="cb-sf", target_id=T1, project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "unsupported_schema_version")
        res = self.store.record_accepted(dedup_id="cb-sf", target_id=T1, project_id=P1,
                                         proof="x")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "unsupported_schema_version")
        res = self.store.reconcile("cb-sf", cr.RECONCILE_CONFIRM_ACCEPTED, reason="r")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "unsupported_schema_version")
        holds = self.store.holds()
        self.assertFalse(holds["ok"])
        self.assertEqual(holds["holds"], [])
        self.assertEqual(holds["error"], "unsupported_schema_version")
        # The foreign document is evidence: never overwritten.
        self.assertEqual(self._raw_doc_text(), raw)

    def test_missing_version_fails_closed(self):
        raw = self._write_raw(json.dumps({"updated_at": "", "receipts": {}}))
        res = self.store.begin_intent(dedup_id="cb-sf2", target_id=T1, project_id=P1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "unsupported_schema_version")
        dec = self._replay("cb-sf2")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "unsupported_schema_version")
        self.assertEqual(self._raw_doc_text(), raw)

    def test_malformed_receipt_entry_is_corrupt(self):
        raw = self._write_raw(json.dumps(
            {"version": cr.RECEIPT_SCHEMA_VERSION, "updated_at": "",
             "receipts": {"cb-sf3": "not-a-dict"}}))
        lk = self.store.lookup("cb-sf3", target_id=T1, project_id=P1)
        self.assertFalse(lk["ok"])
        self.assertEqual(lk["reason"], "document_corrupt")
        dec = self._replay("cb-sf3")
        self.assertEqual(dec["action"], cr.ACTION_HOLD)
        self.assertEqual(dec["reason"], "document_corrupt")
        res = self.store.record_rejected(dedup_id="cb-sf4", target_id=T1, project_id=P1,
                                         reason="r")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "document_corrupt")
        holds = self.store.holds()
        self.assertFalse(holds["ok"])
        self.assertEqual(holds["error"], "document_corrupt")
        self.assertEqual(self._raw_doc_text(), raw)

    def test_malformed_state_fails_closed_not_as_absent(self):
        # An entry whose state is unusable must NEVER read as "no receipt"
        # (which would mean "safe to send"): every path holds or refuses.
        raw = self._write_raw(json.dumps({
            "version": cr.RECEIPT_SCHEMA_VERSION, "updated_at": "",
            "receipts": {
                "cb-sf5": {"dedup_id": "cb-sf5", "target_id": T1, "project_id": P1,
                           "state": "weird_state", "attempts": 1},
                "cb-sf6": {"dedup_id": "cb-sf6", "target_id": T1, "project_id": P1,
                           "attempts": 1},
            }}))
        for dedup in ("cb-sf5", "cb-sf6"):
            lk = self.store.lookup(dedup, target_id=T1, project_id=P1)
            self.assertTrue(lk["ok"], dedup)
            self.assertTrue(lk["found"], dedup)
            dec = self._replay(dedup)
            self.assertEqual(dec["action"], cr.ACTION_HOLD, dedup)
            self.assertEqual(dec["reason"], "unknown_receipt_state", dedup)
            res = self.store.begin_intent(dedup_id=dedup, target_id=T1, project_id=P1)
            self.assertFalse(res["ok"], dedup)
            self.assertEqual(res["reason"], "illegal_transition", dedup)
        # holds() never lists a malformed state as a pending/ambiguous hold
        # and never raises.
        holds = self.store.holds()
        self.assertTrue(holds["ok"])
        self.assertEqual(holds["holds"], [])
        self.assertEqual(self._raw_doc_text(), raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)