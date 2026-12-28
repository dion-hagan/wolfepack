#!/usr/bin/env python3
"""Hermetic tests for the wp-36c.8 M2 decision cascade (decision_cascade.py).

Covers, all against throwaway temp ledger files (no live state, no server):

* explicit-identity dedup across shift rotations: exact ``commitment_id`` and
  explicit ``(project_id, card_key)`` pairs match; titles never collapse;
  generated title-hash keys are never cross-rotation identities;
* monotone authority: ``human`` is never downgraded to ``routine`` on a
  re-emission, upgrades are durable single events, and no-op re-emissions
  write nothing;
* the strict auto-decide exclusion guard (human / legacy / malformed scope,
  resolved records and non-card kinds all excluded);
* the narrow audited ``#den`` escalation envelope: complete for an open
  human decision, fail-closed (``ValueError``) for routine / resolved /
  missing-id / malformed-scope records;
* exact-ID CEO answer reconciliation: unknown and empty ids refused, a valid
  answer resolves durably and relays to the origin's live leaf, duplicate
  replay is idempotent with zero double-wake;
* the project-fenced / Den-Lead audit filter;
* the M1 handshake regression: records created by the cascade stay visible
  to ``collect_pending_decisions`` and the capture pipeline.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
import os  # noqa: E402

os.environ.pop("WOLFEDEN_THREAD_ID", None)

import decision_cascade as dc  # noqa: E402
import task_ledger as tl  # noqa: E402

# --- seeded fixtures (deterministic; no private names or paths) -----------------

PROJECT_A = "proj_alpha"
PROJECT_B = "proj_beta"
THREAD_A = "harness:t-alpha"
THREAD_B = "harness:t-beta"
THREAD_ROT = "harness:t-alpha-rot2"  # a later shift-rotation thread
THREAD_LEAF = "harness:t-alpha-leaf"  # stubbed live leaf target
CARD_KEY_ONE = "ceo:deploy-window"
CARD_KEY_TWO = "ceo:theme-default"
CARD_KEY_GEN = "a1b2c3d4e5f6"  # stands in for a generated title-hash key
TITLE_ONE = "Deploy window?"
BEAD_ONE = "wp-36c.8"
BEAD_TWO = "wp-1j5.2"
DEADLINE_ONE = "2026-12-30T00:00:00Z"


class _LedgerTestCase(unittest.TestCase):
    """Throwaway temp-dir ledger; every call passes ``path`` explicitly."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.ledger_path = self.root / "task-ledger.jsonl"

    def _emit(self, **overrides) -> dict:
        kwargs = dict(
            title=TITLE_ONE,
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            card_key=CARD_KEY_ONE,
            bead_ids=[BEAD_ONE],
        )
        kwargs.update(overrides)
        return dc.dedup_or_record_decision(**kwargs, path=self.ledger_path)

    def _events(self) -> list[dict]:
        if not self.ledger_path.is_file():
            return []
        lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(ln) for ln in lines if ln.strip()]

    def _record(self, cid: str) -> dict | None:
        return tl.get_commitment(cid, path=self.ledger_path)


# ---------------------------------------------------------------------------
# A. Explicit-identity dedup across shift rotations.
# ---------------------------------------------------------------------------


class ExplicitIdentityDedupTests(_LedgerTestCase):
    def test_commitment_id_dedups_across_rotation(self):
        first = self._emit()
        cid = first["record"]["id"]
        # A rotated seat re-emits with a different title AND card key: the
        # exact commitment_id is the identity, and it wins.
        second = dc.dedup_or_record_decision(
            title="Totally different wording",
            project_id=PROJECT_A,
            thread_id=THREAD_ROT,
            card_key=CARD_KEY_TWO,
            commitment_id=cid,
            path=self.ledger_path,
        )
        self.assertTrue(second["deduplicated"])
        self.assertFalse(second["created"])
        self.assertEqual(second["record"]["id"], cid)
        rec = self._record(cid)
        self.assertEqual(rec["thread_id"], THREAD_ROT)
        self.assertEqual(rec["meta"]["origin_thread_id"], THREAD_A)
        self.assertEqual(rec["meta"]["last_seen_thread_id"], THREAD_ROT)
        # Content is immutable on a dedup match: the original text relays.
        self.assertEqual(rec["title"], TITLE_ONE)
        self.assertEqual(
            len(tl.list_commitments(status="all", limit=None, path=self.ledger_path)), 1
        )

    def test_project_card_key_dedups_across_rotation(self):
        first = self._emit()
        cid = first["record"]["id"]
        second = self._emit(thread_id=THREAD_B)
        self.assertTrue(second["deduplicated"])
        self.assertFalse(second["created"])
        self.assertEqual(second["record"]["id"], cid)
        rec = self._record(cid)
        self.assertEqual(rec["thread_id"], THREAD_B)
        self.assertEqual(rec["meta"]["origin_thread_id"], THREAD_A)
        self.assertEqual(rec["meta"]["last_seen_thread_id"], THREAD_B)

    def test_unknown_commitment_id_falls_through(self):
        first = self._emit()
        cid = first["record"]["id"]
        # Unknown id + matching explicit pair: the pair decides (dedup).
        second = dc.dedup_or_record_decision(
            title=TITLE_ONE,
            project_id=PROJECT_A,
            thread_id=THREAD_B,
            card_key=CARD_KEY_ONE,
            commitment_id="cmt_deadbeef12",
            path=self.ledger_path,
        )
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["record"]["id"], cid)
        # Unknown id + no pair match: a fresh record is created.
        third = dc.dedup_or_record_decision(
            title=TITLE_ONE,
            project_id=PROJECT_A,
            thread_id=THREAD_B,
            card_key=CARD_KEY_TWO,
            commitment_id="cmt_deadbeef12",
            path=self.ledger_path,
        )
        self.assertFalse(third["deduplicated"])
        self.assertTrue(third["created"])
        self.assertNotEqual(third["record"]["id"], cid)

    def test_same_title_different_card_keys_stay_distinct(self):
        first = self._emit(card_key=CARD_KEY_ONE)
        second = self._emit(card_key=CARD_KEY_TWO)
        self.assertTrue(first["created"])
        self.assertTrue(second["created"])
        self.assertNotEqual(first["record"]["id"], second["record"]["id"])
        self.assertEqual(
            len(tl.list_commitments(status="all", limit=None, path=self.ledger_path)), 2
        )

    def test_same_title_empty_card_key_never_collapses(self):
        # Titles are never an identity: an emission without an explicit key
        # is a second, distinct record -- even with the identical title.
        first = self._emit(card_key=CARD_KEY_ONE)
        second = self._emit(card_key="")
        self.assertTrue(first["created"])
        self.assertTrue(second["created"])
        self.assertNotEqual(first["record"]["id"], second["record"]["id"])
        self.assertEqual(
            len(tl.list_commitments(status="all", limit=None, path=self.ledger_path)), 2
        )

    def test_card_key_without_project_does_not_dedup(self):
        # The pair identity needs BOTH ids: same thread, same key, but no
        # project fence on the re-emission -> a second distinct record.
        first = self._emit(project_id=PROJECT_A)
        second = self._emit(project_id="", thread_id=THREAD_A)
        self.assertTrue(second["created"])
        self.assertNotEqual(first["record"]["id"], second["record"]["id"])

    def test_origin_thread_survives_double_rotation(self):
        first = self._emit(thread_id=THREAD_A)
        cid = first["record"]["id"]
        second = self._emit(thread_id=THREAD_B)
        third = self._emit(thread_id=THREAD_ROT)
        self.assertEqual(second["record"]["id"], cid)
        self.assertEqual(third["record"]["id"], cid)
        rec = self._record(cid)
        self.assertEqual(rec["thread_id"], THREAD_ROT)
        self.assertEqual(rec["meta"]["origin_thread_id"], THREAD_A)
        self.assertEqual(rec["meta"]["last_seen_thread_id"], THREAD_ROT)

    def test_bead_ids_union_on_dedup(self):
        first = self._emit(bead_ids=[BEAD_ONE])
        cid = first["record"]["id"]
        second = self._emit(thread_id=THREAD_B, bead_ids=[BEAD_TWO])
        self.assertTrue(second["deduplicated"])
        rec = self._record(cid)
        self.assertEqual(rec["bead_ids"], [BEAD_ONE, BEAD_TWO])
        # The original primary bead is kept.
        self.assertEqual(rec["bead_id"], BEAD_ONE)
        # A re-emission adding nothing new writes no event.
        events_after = len(self._events())
        third = self._emit(thread_id=THREAD_ROT, bead_ids=[BEAD_ONE, BEAD_TWO])
        self.assertTrue(third["deduplicated"])
        self.assertEqual(len(self._events()), events_after + 1)  # thread move only

    def test_identical_rereemit_writes_no_event(self):
        self._emit()
        self.assertEqual(len(self._events()), 1)  # the create only
        second = self._emit()
        self.assertTrue(second["deduplicated"])
        self.assertFalse(second["created"])
        self.assertEqual(len(self._events()), 1)  # nothing appended

    def test_pair_scan_requires_same_kind(self):
        first = self._emit(kind="decision_card")
        second = self._emit(kind="action_card", thread_id=THREAD_B)
        self.assertTrue(second["created"])
        self.assertNotEqual(first["record"]["id"], second["record"]["id"])

    def test_generated_key_never_dedups_across_rotation(self):
        seeded = tl.record_commitment(
            title=TITLE_ONE,
            kind="decision_card",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            card_key=CARD_KEY_GEN,
            scope="routine",
            meta={"card_key_explicit": False},
            path=self.ledger_path,
        )
        # Cross-rotation with the generated key: never a stable identity.
        rotated = self._emit(card_key=CARD_KEY_GEN, thread_id=THREAD_B)
        self.assertTrue(rotated["created"])
        self.assertNotEqual(rotated["record"]["id"], seeded["id"])
        # Same-thread re-emission still mirrors record_commitment: it dedups
        # onto the original generated-key record within its own thread.
        same_thread = self._emit(card_key=CARD_KEY_GEN, thread_id=THREAD_A)
        self.assertTrue(same_thread["deduplicated"])
        self.assertEqual(same_thread["record"]["id"], seeded["id"])
        self.assertEqual(
            len(tl.list_commitments(status="all", limit=None, path=self.ledger_path)), 2
        )

    def test_resolved_commitment_id_not_reopened(self):
        first = self._emit()
        cid = first["record"]["id"]
        tl.update_commitment(cid, status="resolved", resolution="done", path=self.ledger_path)
        second = dc.dedup_or_record_decision(
            title=TITLE_ONE,
            project_id=PROJECT_A,
            thread_id=THREAD_ROT,
            card_key=CARD_KEY_ONE,
            commitment_id=cid,
            path=self.ledger_path,
        )
        self.assertTrue(second["deduplicated"])
        self.assertFalse(second["created"])
        self.assertEqual(second["record"]["status"], "resolved")
        back = self._record(cid)
        self.assertEqual(back["status"], "resolved")
        self.assertEqual(
            len(tl.list_commitments(status="all", limit=None, path=self.ledger_path)), 1
        )


# ---------------------------------------------------------------------------
# B. Monotone authority on re-emission.
# ---------------------------------------------------------------------------


class ScopeAuthorityMonotonicityTests(_LedgerTestCase):
    def test_human_never_downgraded_to_routine(self):
        first = self._emit(scope="human")
        cid = first["record"]["id"]
        second = self._emit(scope="routine", thread_id=THREAD_B)
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["record"]["scope"], "human")
        self.assertEqual(self._record(cid)["scope"], "human")
        # No scope event was written by the downgrade attempt.
        scope_events = [
            ev for ev in self._events() if ev.get("op") == "update" and "scope" in ev
        ]
        self.assertEqual(scope_events, [])

    def test_routine_upgraded_to_human_durably(self):
        first = self._emit(scope="routine")
        cid = first["record"]["id"]
        second = self._emit(scope="human", thread_id=THREAD_B)
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["record"]["scope"], "human")
        upgrades = [
            ev for ev in self._events() if ev.get("op") == "update" and "scope" in ev
        ]
        self.assertEqual(len(upgrades), 1)
        self.assertEqual(upgrades[0]["id"], cid)
        self.assertEqual(upgrades[0]["scope"], "human")
        # A later routine emission cannot downgrade the upgraded record.
        third = self._emit(scope="routine", thread_id=THREAD_ROT)
        self.assertEqual(third["record"]["scope"], "human")
        scope_events = [
            ev for ev in self._events() if ev.get("op") == "update" and "scope" in ev
        ]
        self.assertEqual(len(scope_events), 1)

    def test_malformed_scope_upgrade_blocks_auto_decide(self):
        self._emit(scope="routine")
        second = self._emit(scope="supervisor", thread_id=THREAD_B)
        self.assertEqual(second["record"]["scope"], "supervisor")
        self.assertFalse(dc.is_auto_decide_eligible(second["record"]))

    def test_pre_cascade_record_gets_origin_backfilled(self):
        seeded = tl.record_commitment(
            title=TITLE_ONE,
            kind="decision_card",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            card_key=CARD_KEY_ONE,
            scope="routine",
            path=self.ledger_path,
        )
        second = self._emit(thread_id=THREAD_B)
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["record"]["id"], seeded["id"])
        rec = self._record(seeded["id"])
        # The original thread is recovered; the record follows the rotation.
        self.assertEqual(rec["meta"]["origin_thread_id"], THREAD_A)
        self.assertEqual(rec["meta"]["last_seen_thread_id"], THREAD_B)
        self.assertEqual(rec["thread_id"], THREAD_B)


# ---------------------------------------------------------------------------
# C. Strict auto-decide exclusion guard.
# ---------------------------------------------------------------------------


class AutoDecideEligibilityTests(_LedgerTestCase):
    def test_routine_open_cards_are_eligible(self):
        decision = self._emit(kind="decision_card", scope="routine")
        action = self._emit(kind="action_card", scope="routine", card_key=CARD_KEY_TWO)
        self.assertTrue(dc.is_auto_decide_eligible(decision["record"]))
        self.assertTrue(dc.is_auto_decide_eligible(action["record"]))

    def test_human_scope_always_excluded(self):
        rec = self._emit(scope="human")["record"]
        self.assertFalse(dc.is_auto_decide_eligible(rec))

    def test_resolved_record_excluded(self):
        rec = self._emit(scope="routine")["record"]
        tl.update_commitment(rec["id"], status="resolved", path=self.ledger_path)
        back = self._record(rec["id"])
        self.assertFalse(dc.is_auto_decide_eligible(back))

    def test_legacy_unset_scope_excluded(self):
        # The cascade guard is strictly routine: a legacy (unset) record is
        # not cascade-eligible even though the M1 claim path still allows it.
        rec = self._emit(scope=None)["record"]
        self.assertEqual(rec["scope"], "")
        self.assertTrue(tl._scope_allows_auto_decide(rec))  # M1 path unchanged
        self.assertFalse(dc.is_auto_decide_eligible(rec))

    def test_malformed_scope_excluded(self):
        rec = self._emit(scope="supervisor")["record"]
        self.assertFalse(dc.is_auto_decide_eligible(rec))

    def test_non_card_kinds_excluded(self):
        dispatch = self._emit(kind="dispatch_card", scope="routine")["record"]
        commitment = self._emit(kind="commitment", scope="routine", card_key=CARD_KEY_TWO)["record"]
        self.assertFalse(dc.is_auto_decide_eligible(dispatch))
        self.assertFalse(dc.is_auto_decide_eligible(commitment))

    def test_filter_preserves_input_order(self):
        routine_a = self._emit(scope="routine")["record"]
        human = self._emit(scope="human", card_key=CARD_KEY_TWO)["record"]
        routine_b = self._emit(scope="routine", card_key="ceo:third")["record"]
        mixed = [human, routine_a, routine_b]
        out = dc.filter_auto_decide_eligible(mixed)
        self.assertEqual([r["id"] for r in out], [routine_a["id"], routine_b["id"]])

    def test_non_dict_and_empty_inputs(self):
        self.assertFalse(dc.is_auto_decide_eligible("not-a-record"))
        self.assertFalse(dc.is_auto_decide_eligible(None))
        self.assertEqual(dc.filter_auto_decide_eligible(None), [])
        routine = self._emit()["record"]
        self.assertEqual(
            dc.filter_auto_decide_eligible([None, "x", routine]), [routine]
        )


# ---------------------------------------------------------------------------
# D. Narrow audited #den escalation builder.
# ---------------------------------------------------------------------------


class DenEscalationPayloadTests(_LedgerTestCase):
    def _human_rec(self, **overrides) -> dict:
        kwargs = dict(
            title=TITLE_ONE,
            summary="Pick the deploy window for Friday.",
            scope="human",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            card_key=CARD_KEY_ONE,
            bead_ids=[BEAD_ONE],
            options=["Canary first", "Full rollout"],
            recommendation="Canary first",
            urgency="urgent",
            deadline=DEADLINE_ONE,
            reply_route="#den",
            roles=["den_lead"],
        )
        kwargs.update(overrides)
        return self._emit(**kwargs)["record"]

    def test_complete_audited_envelope(self):
        rec = self._human_rec()
        payload = dc.build_den_escalation_payload(rec, bead_ids=[BEAD_TWO])
        self.assertEqual(
            set(payload),
            {
                "target",
                "schema_version",
                "commitment_id",
                "card_key",
                "from_project_id",
                "source_thread",
                "bead_ids",
                "scope",
                "title",
                "summary",
                "options",
                "recommendation",
                "urgency",
                "deadline",
                "reply_route",
            },
        )
        self.assertEqual(payload["target"], dc.ESCALATION_TARGET)
        self.assertEqual(payload["target"], "den")
        self.assertEqual(payload["schema_version"], dc.ESCALATION_SCHEMA_VERSION)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["commitment_id"], rec["id"])
        self.assertEqual(payload["card_key"], CARD_KEY_ONE)
        self.assertEqual(payload["from_project_id"], PROJECT_A)
        self.assertEqual(payload["source_thread"], THREAD_A)
        self.assertEqual(payload["bead_ids"], [BEAD_ONE, BEAD_TWO])
        self.assertEqual(payload["scope"], "human")
        self.assertEqual(payload["title"], TITLE_ONE)
        self.assertEqual(payload["summary"], "Pick the deploy window for Friday.")
        self.assertEqual(payload["options"], ["Canary first", "Full rollout"])
        self.assertEqual(payload["recommendation"], "Canary first")
        self.assertEqual(payload["urgency"], "urgent")
        self.assertEqual(payload["deadline"], DEADLINE_ONE)
        self.assertEqual(payload["reply_route"], "#den")

    def test_explicit_from_project_and_source_thread_override(self):
        rec = self._human_rec()
        payload = dc.build_den_escalation_payload(
            rec, from_project_id="proj_relay", source_thread="harness:t-relay"
        )
        self.assertEqual(payload["from_project_id"], "proj_relay")
        self.assertEqual(payload["source_thread"], "harness:t-relay")

    def test_recommendation_dict_shape(self):
        rec = self._human_rec(
            recommendation={
                "id": "opt_canary",
                "label": "Canary first",
                "reply_text": "Roll out canary to 10% traffic",
            }
        )
        payload = dc.build_den_escalation_payload(rec)
        self.assertEqual(payload["recommendation"], "Canary first")
        self.assertEqual(rec["meta"]["recommended_option_id"], "opt_canary")
        self.assertEqual(
            rec["meta"]["recommended_reply_text"], "Roll out canary to 10% traffic"
        )

    def test_routine_decision_refuses(self):
        rec = self._human_rec(scope="routine")
        with self.assertRaises(ValueError):
            dc.build_den_escalation_payload(rec)

    def test_resolved_decision_refuses(self):
        rec = self._human_rec()
        tl.update_commitment(rec["id"], status="resolved", path=self.ledger_path)
        with self.assertRaises(ValueError):
            dc.build_den_escalation_payload(self._record(rec["id"]))

    def test_missing_id_refuses(self):
        with self.assertRaises(ValueError):
            dc.build_den_escalation_payload({"scope": "human", "status": "open"})

    def test_malformed_scope_refuses(self):
        with self.assertRaises(ValueError):
            dc.build_den_escalation_payload(
                {"id": "cmt_abc123", "scope": "supervisor", "status": "open"}
            )

    def test_non_dict_refuses(self):
        with self.assertRaises(ValueError):
            dc.build_den_escalation_payload("not-a-record")
        with self.assertRaises(ValueError):
            dc.build_den_escalation_payload(None)

    def test_payload_is_json_serializable(self):
        rec = self._human_rec()
        payload = dc.build_den_escalation_payload(rec)
        round_tripped = json.loads(json.dumps(payload))
        self.assertEqual(round_tripped, payload)


# ---------------------------------------------------------------------------
# E. Exact-ID CEO answer reconciliation.
# ---------------------------------------------------------------------------


class CeoAnswerReconciliationTests(_LedgerTestCase):
    def test_empty_id_rejected(self):
        for bad in ("", "   ", None):
            out = dc.reconcile_ceo_decision_answer(
                commitment_id=bad, answer_text="yes", path=self.ledger_path
            )
            self.assertEqual(out, {"ok": False, "reason": "invalid_id"})

    def test_unknown_id_rejected(self):
        out = dc.reconcile_ceo_decision_answer(
            commitment_id="cmt_nosuchrecord", answer_text="yes", path=self.ledger_path
        )
        self.assertEqual(out, {"ok": False, "reason": "not_found"})

    def test_empty_answer_rejected_without_write(self):
        rec = self._emit(scope="human")["record"]
        before = self.ledger_path.read_text(encoding="utf-8")
        out = dc.reconcile_ceo_decision_answer(
            commitment_id=rec["id"],
            answer_text="",
            chosen_option="",
            path=self.ledger_path,
        )
        self.assertEqual(out, {"ok": False, "reason": "empty_answer"})
        self.assertEqual(self.ledger_path.read_text(encoding="utf-8"), before)

    def test_valid_answer_resolves_durably_and_relays(self):
        rec = self._emit(scope="human")["record"]
        cid = rec["id"]
        out = dc.reconcile_ceo_decision_answer(
            commitment_id=cid,
            answer_text="Deploy at 02:00 PT with canary first.",
            chosen_option="Canary first",
            actor="den_lead",
            path=self.ledger_path,
            leaf_resolver=lambda tid: THREAD_LEAF,
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["reconciled"])
        self.assertFalse(out["already_resolved"])
        self.assertTrue(out["should_wake"])
        self.assertEqual(out["commitment_id"], cid)
        self.assertEqual(out["card_key"], CARD_KEY_ONE)
        self.assertEqual(out["project_id"], PROJECT_A)
        self.assertEqual(out["origin_thread_id"], THREAD_A)
        self.assertEqual(out["target_thread_id"], THREAD_LEAF)
        self.assertIn(TITLE_ONE, out["relay_message"])
        self.assertIn(cid, out["relay_message"])
        self.assertIn("Canary first", out["relay_message"])
        decision = out["decision"]
        self.assertEqual(decision["status"], "resolved")
        self.assertEqual(decision["resolution"], "Deploy at 02:00 PT with canary first.")
        self.assertEqual(decision["meta"]["answer_text"], "Deploy at 02:00 PT with canary first.")
        self.assertEqual(decision["meta"]["chosen_option"], "Canary first")
        self.assertEqual(decision["meta"]["resolved_by"], "den_lead")
        # The durable record agrees, with the resolution timestamp set.
        back = self._record(cid)
        self.assertEqual(back["status"], "resolved")
        self.assertTrue(back["resolved_at"])
        # Cascade meta survives the shallow meta merge.
        self.assertEqual(back["meta"]["origin_thread_id"], THREAD_A)

    def test_resolver_receives_the_origin_thread(self):
        rec = self._emit(scope="human", thread_id=THREAD_A)["record"]
        # Rotate the record to a later thread; the origin stays THREAD_A.
        self._emit(scope="human", thread_id=THREAD_ROT)
        calls: list[str] = []

        def resolver(tid: str) -> str:
            calls.append(tid)
            return THREAD_LEAF

        out = dc.reconcile_ceo_decision_answer(
            commitment_id=rec["id"],
            answer_text="go",
            path=self.ledger_path,
            leaf_resolver=resolver,
        )
        self.assertEqual(calls, [THREAD_A])
        self.assertEqual(out["origin_thread_id"], THREAD_A)
        self.assertEqual(out["target_thread_id"], THREAD_LEAF)

    def test_default_resolver_used_when_none_supplied(self):
        rec = self._emit(scope="human")["record"]
        calls: list[str] = []
        original = tl.resolve_live_leaf_thread_id

        def stub(thread_id: str, *, srv=None) -> str:
            calls.append(thread_id)
            return THREAD_LEAF

        tl.resolve_live_leaf_thread_id = stub
        self.addCleanup(setattr, tl, "resolve_live_leaf_thread_id", original)
        out = dc.reconcile_ceo_decision_answer(
            commitment_id=rec["id"], answer_text="go", path=self.ledger_path
        )
        self.assertTrue(out["ok"])
        self.assertEqual(calls, [THREAD_A])
        self.assertEqual(out["target_thread_id"], THREAD_LEAF)

    def test_dead_leaf_resolves_without_wake(self):
        rec = self._emit(scope="human")["record"]
        out = dc.reconcile_ceo_decision_answer(
            commitment_id=rec["id"],
            answer_text="go",
            path=self.ledger_path,
            leaf_resolver=lambda tid: "",
        )
        # The durable resolution stands; only the wake is skipped.
        self.assertTrue(out["ok"])
        self.assertTrue(out["reconciled"])
        self.assertFalse(out["should_wake"])
        self.assertEqual(out["target_thread_id"], "")
        self.assertEqual(self._record(rec["id"])["status"], "resolved")

    def test_duplicate_replay_is_idempotent_zero_double_wake(self):
        rec = self._emit(scope="human")["record"]
        cid = rec["id"]
        calls: list[str] = []

        def resolver(tid: str) -> str:
            calls.append(tid)
            return THREAD_LEAF

        first = dc.reconcile_ceo_decision_answer(
            commitment_id=cid, answer_text="go", path=self.ledger_path, leaf_resolver=resolver
        )
        self.assertTrue(first["should_wake"])
        second = dc.reconcile_ceo_decision_answer(
            commitment_id=cid, answer_text="go", path=self.ledger_path, leaf_resolver=resolver
        )
        self.assertTrue(second["ok"])
        self.assertFalse(second["reconciled"])
        self.assertTrue(second["already_resolved"])
        self.assertFalse(second["should_wake"])
        self.assertEqual(second["target_thread_id"], "")
        # The replay wrote nothing and resolved no leaf a second time.
        self.assertEqual(calls, [THREAD_A])
        updates = [ev for ev in self._events() if ev.get("op") == "update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["status"], "resolved")
        self.assertEqual(self._record(cid)["status"], "resolved")

    def test_chosen_option_only_and_actor_default(self):
        rec = self._emit(scope="human")["record"]
        out = dc.reconcile_ceo_decision_answer(
            commitment_id=rec["id"],
            answer_text="",
            chosen_option="Full rollout",
            path=self.ledger_path,
            leaf_resolver=lambda tid: THREAD_LEAF,
        )
        self.assertTrue(out["ok"])
        decision = out["decision"]
        self.assertEqual(decision["resolution"], "Full rollout")
        self.assertEqual(decision["meta"]["chosen_option"], "Full rollout")
        self.assertEqual(decision["meta"]["answer_text"], "")
        self.assertEqual(decision["meta"]["resolved_by"], "human")

    def test_raising_resolver_fails_closed_to_no_wake(self):
        rec = self._emit(scope="human")["record"]

        def boom(tid: str) -> str:
            raise RuntimeError("relay lookup down")

        out = dc.reconcile_ceo_decision_answer(
            commitment_id=rec["id"], answer_text="go", path=self.ledger_path, leaf_resolver=boom
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["reconciled"])
        self.assertFalse(out["should_wake"])
        self.assertEqual(self._record(rec["id"])["status"], "resolved")


# ---------------------------------------------------------------------------
# F. Project-fenced / Den-Lead audit filter.
# ---------------------------------------------------------------------------


class DecisionAuditFilterTests(_LedgerTestCase):
    def _seed(self) -> dict:
        a_open = self._emit(scope="routine", urgency="normal")["record"]
        a_human = self._emit(
            scope="human", card_key=CARD_KEY_TWO, urgency="urgent"
        )["record"]
        b_open = self._emit(
            project_id=PROJECT_B, thread_id=THREAD_B, urgency="normal"
        )["record"]
        dispatch = tl.record_commitment(
            title="Dispatch only",
            kind="dispatch_card",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            path=self.ledger_path,
        )
        return {
            "a_open": a_open,
            "a_human": a_human,
            "b_open": b_open,
            "dispatch": dispatch,
        }

    def test_project_scope_sees_only_own_project(self):
        seeded = self._seed()
        rows = dc.list_decisions_audit(
            caller_scope="project", project_id=PROJECT_A, status="all", path=self.ledger_path
        )
        ids = {row["id"] for row in rows}
        self.assertEqual(ids, {seeded["a_open"]["id"], seeded["a_human"]["id"]})
        self.assertNotIn(seeded["b_open"]["id"], ids)
        # Non-decision kinds never appear in a decision audit.
        self.assertNotIn(seeded["dispatch"]["id"], ids)

    def test_project_scope_requires_non_empty_project_id(self):
        with self.assertRaises(ValueError):
            dc.list_decisions_audit(caller_scope="project", project_id="", path=self.ledger_path)
        with self.assertRaises(ValueError):
            dc.list_decisions_audit(caller_scope="project", project_id="  ", path=self.ledger_path)

    def test_den_scope_cross_project_aggregate(self):
        seeded = self._seed()
        rows = dc.list_decisions_audit(
            caller_scope="den", status="all", path=self.ledger_path
        )
        ids = {row["id"] for row in rows}
        self.assertEqual(
            ids,
            {seeded["a_open"]["id"], seeded["a_human"]["id"], seeded["b_open"]["id"]},
        )

    def test_den_scope_optional_project_filter(self):
        seeded = self._seed()
        rows = dc.list_decisions_audit(
            caller_scope="den", project_id=PROJECT_B, status="all", path=self.ledger_path
        )
        self.assertEqual([row["id"] for row in rows], [seeded["b_open"]["id"]])

    def test_status_scope_and_urgency_filters(self):
        seeded = self._seed()
        tl.update_commitment(
            seeded["a_human"]["id"], status="resolved", path=self.ledger_path
        )
        open_rows = dc.list_decisions_audit(
            caller_scope="den", status="open", path=self.ledger_path
        )
        self.assertEqual(
            {row["id"] for row in open_rows},
            {seeded["a_open"]["id"], seeded["b_open"]["id"]},
        )
        human_rows = dc.list_decisions_audit(
            caller_scope="den", status="all", scope="human", path=self.ledger_path
        )
        self.assertEqual([row["id"] for row in human_rows], [seeded["a_human"]["id"]])
        urgent_rows = dc.list_decisions_audit(
            caller_scope="den", status="all", urgency="urgent", path=self.ledger_path
        )
        self.assertEqual([row["id"] for row in urgent_rows], [seeded["a_human"]["id"]])
        combined = dc.list_decisions_audit(
            caller_scope="den",
            status="all",
            scope="human",
            urgency="urgent",
            project_id=PROJECT_A,
            path=self.ledger_path,
        )
        self.assertEqual([row["id"] for row in combined], [seeded["a_human"]["id"]])

    def test_malformed_scope_record_never_matches_valid_filters(self):
        self._seed()
        self._emit(scope="supervisor", card_key="ceo:malformed")
        rows = dc.list_decisions_audit(
            caller_scope="den", status="all", scope="routine", path=self.ledger_path
        )
        for row in rows:
            self.assertEqual(row["scope"], "routine")

    def test_unknown_caller_scope_fails_closed(self):
        self._seed()
        # Case variants of the two valid scopes are accepted (same token);
        # anything else fails closed.
        for bad in ("alpha", "den_lead", "pup", "", None, "ceo"):
            with self.assertRaises(ValueError):
                dc.list_decisions_audit(
                    caller_scope=bad, project_id=PROJECT_A, path=self.ledger_path
                )

    def test_invalid_status_raises(self):
        self._seed()
        with self.assertRaises(ValueError):
            dc.list_decisions_audit(
                caller_scope="den", status="bogus", path=self.ledger_path
            )

    def test_audit_is_read_only(self):
        self._seed()
        before = self.ledger_path.read_text(encoding="utf-8")
        dc.list_decisions_audit(
            caller_scope="project", project_id=PROJECT_A, status="all", path=self.ledger_path
        )
        dc.list_decisions_audit(caller_scope="den", status="all", path=self.ledger_path)
        self.assertEqual(self.ledger_path.read_text(encoding="utf-8"), before)


# ---------------------------------------------------------------------------
# G. M1 handshake regression: cascade records stay producer-visible.
# ---------------------------------------------------------------------------


class M1HandshakeRegressionTests(_LedgerTestCase):
    def test_m1_producer_sees_cascade_record(self):
        rec = self._emit(
            scope="routine",
            roles=["alpha"],
            project_id=PROJECT_A,
            thread_id=THREAD_A,
        )["record"]
        session = {"project_id": PROJECT_A, "thread_id": THREAD_A, "role": "alpha"}
        out = tl.collect_pending_decisions(session, path=self.ledger_path)
        self.assertEqual([item["commitment_id"] for item in out], [rec["id"]])

    def test_rotated_record_visible_to_new_seat_session(self):
        # After cross-rotation dedup the record follows the live thread, so
        # the rotated seat's producer still surfaces it.
        rec = self._emit(
            scope="routine", roles=["den_lead"], thread_id=THREAD_A
        )["record"]
        self._emit(scope="routine", roles=["den_lead"], thread_id=THREAD_ROT)
        session = {"project_id": PROJECT_A, "thread_id": THREAD_ROT, "role": "den_lead"}
        out = tl.collect_pending_decisions(session, path=self.ledger_path)
        self.assertEqual([item["commitment_id"] for item in out], [rec["id"]])

    def test_capture_pipeline_record_escalates(self):
        # A card captured through the M1 pipeline (no cascade meta) is still
        # a valid human-scope escalation source.
        card = {
            "title": TITLE_ONE,
            "summary": "Pick the deploy window.",
            "id": CARD_KEY_ONE,
            "options": [
                {"id": "opt_canary", "label": "Canary", "reply_text": "Roll out canary first"}
            ],
            "recommended_option_id": "opt_canary",
        }
        text = f"```decision-card\n{json.dumps(card)}\n```"
        captured = tl.capture_emitted_cards(
            text,
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            scope="human",
            path=self.ledger_path,
        )
        self.assertEqual(len(captured), 1)
        payload = dc.build_den_escalation_payload(captured[0])
        self.assertEqual(payload["commitment_id"], captured[0]["id"])
        self.assertEqual(payload["options"], ["Roll out canary first"])
        self.assertEqual(payload["recommendation"], "Canary")
        # And the same record reconciles with the thread-id origin fallback.
        out = dc.reconcile_ceo_decision_answer(
            commitment_id=captured[0]["id"],
            answer_text="go",
            path=self.ledger_path,
            leaf_resolver=lambda tid: THREAD_LEAF,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["origin_thread_id"], THREAD_A)


if __name__ == "__main__":
    unittest.main()