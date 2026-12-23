#!/usr/bin/env python3
"""Hermetic tests for the wp-36c.8 M1 decision schema, capture and producer.

Covers, all against throwaway temp ledger files (no live state, no server):

* the new decision-record fields (scope/urgency/deadline/reply_route/roles)
  through ``record_commitment``, ``extract_cards_from_text`` and
  ``capture_emitted_cards``, including normalisation and malformed input;
* legacy compatibility: pre-schema records load with unset decision fields,
  still auto-decide, still reconcile, and render the same Zero-Drop anchor;
* the fail-closed auto-decide guard (human / malformed scope never claimed);
* ``collect_pending_decisions`` fencing: exact project, exact origin thread,
  explicit role eligibility, fail-closed on absent identity, read-only;
* the producer -> ``bootstrap_contract.gate_decision_records`` handshake with
  exactly the seeded durable ids.
"""
from __future__ import annotations

import datetime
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

import bootstrap_contract as bc  # noqa: E402
import task_ledger as tl  # noqa: E402

# --- seeded fixtures (deterministic; no private names or paths) -----------------

PROJECT_A = "proj_alpha"
PROJECT_B = "proj_beta"
THREAD_A = "harness:t-alpha"
THREAD_B = "harness:t-beta"
CARD_KEY_ONE = "ceo:deploy-window"
CARD_KEY_TWO = "ceo:theme-default"

SENTINEL_TITLE = "SENTINEL-TITLE-DO-NOT-SURFACE"
SENTINEL_URG = "SENTINEL-URGENCY"
SENTINEL_DEADLINE = "2026-12-24T12:00:00Z"
SENTINEL_ROUTE = "#den"


def _session(role="alpha", *, project_id=PROJECT_A, thread_id=THREAD_A, **extra):
    session = {"project_id": project_id, "thread_id": thread_id, "role": role}
    session.update(extra)
    return session


def _card_block(kind: str, payload: dict) -> str:
    return f"```{kind}\n{json.dumps(payload, indent=2)}\n```"


def _past_iso(seconds_ago: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_events(path: pathlib.Path, events: list[dict]) -> None:
    text = "".join(json.dumps(ev) + "\n" for ev in events)
    path.write_text(text, encoding="utf-8", newline="\n")


def _backdate_create(path: pathlib.Path, commitment_id: str, created_at: str) -> None:
    """Rewrite one create event's timestamps so the auto-decide window expires."""
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    out = []
    for line in lines:
        ev = json.loads(line)
        if ev.get("op") == "create" and ev.get("id") == commitment_id:
            ev["created_at"] = created_at
            ev["updated_at"] = created_at
        out.append(ev)
    _write_events(path, out)


def _legacy_create_event(commitment_id: str, **overrides) -> dict:
    """A pre-wp-36c.8 create event: no scope/urgency/deadline/route/roles keys."""
    event = {
        "op": "create",
        "id": commitment_id,
        "kind": "decision_card",
        "status": "open",
        "title": "Legacy Deploy Window",
        "summary": "Legacy card written before the decision schema.",
        "project_id": PROJECT_A,
        "thread_id": THREAD_A,
        "source_id": "",
        "card_key": "legacy:deploy",
        "bridge_id": "",
        "bead_id": "",
        "bead_ids": [],
        "resolution": "",
        "created_at": _past_iso(3600),
        "updated_at": _past_iso(3600),
        "resolved_at": None,
        "meta": {
            "option_replies": ["Roll out canary to 10% traffic"],
            "recommended_option_id": "opt_safe",
            "recommended_label": "Canary first",
            "recommended_reply_text": "Roll out canary to 10% traffic",
            "has_api_action": False,
            "recommended_api_action_path": "",
        },
    }
    event.update(overrides)
    return event


class _LedgerTestCase(unittest.TestCase):
    """Throwaway temp-dir ledger; every call passes ``path`` explicitly."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.ledger_path = self.root / "task-ledger.jsonl"


# ---------------------------------------------------------------------------
# A. Decision-record schema and capture.
# ---------------------------------------------------------------------------


class DecisionSchemaCaptureTests(_LedgerTestCase):
    def test_record_commitment_persists_decision_fields(self):
        rec = tl.record_commitment(
            title="Deploy window?",
            kind="decision_card",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            card_key=CARD_KEY_ONE,
            scope="human",
            urgency="high",
            deadline=SENTINEL_DEADLINE,
            reply_route=SENTINEL_ROUTE,
            roles=["alpha", "den_lead"],
            path=self.ledger_path,
        )
        back = tl.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(back["scope"], "human")
        self.assertEqual(back["urgency"], "high")
        self.assertEqual(back["deadline"], SENTINEL_DEADLINE)
        self.assertEqual(back["reply_route"], "#den")
        self.assertEqual(back["roles"], ["alpha", "den_lead"])

    def test_scope_normalisation_and_invalid_tokens(self):
        rec_norm = tl.record_commitment(
            title="Norm", kind="decision_card", scope="  Human ", path=self.ledger_path
        )
        self.assertEqual(rec_norm["scope"], "human")
        # An invalid token is stored as-is (capped), never silently relaxed:
        # the auto-decide guard and the producer both fail closed on it.
        rec_bad = tl.record_commitment(
            title="Bad", kind="decision_card", scope="Supervisor", path=self.ledger_path
        )
        self.assertEqual(rec_bad["scope"], "supervisor")
        self.assertNotIn(rec_bad["scope"], tl.VALID_DECISION_SCOPES)
        # Unset stays unset (legacy shape).
        rec_unset = tl.record_commitment(title="Unset", kind="commitment", path=self.ledger_path)
        self.assertEqual(rec_unset["scope"], "")
        self.assertEqual(rec_unset["roles"], [])

    def test_scope_token_is_length_capped(self):
        rec = tl.record_commitment(
            title="Cap", kind="decision_card", scope="x" * 200, path=self.ledger_path
        )
        self.assertEqual(len(rec["scope"]), tl._DECISION_SCOPE_MAX)

    def test_roles_normalisation_aliases_unknowns_and_dedupe(self):
        rec = tl.record_commitment(
            title="Roles",
            kind="decision_card",
            roles=["Wolfe", "den lead", "banana", "alpha", "  ", "DEN_LEAD"],
            path=self.ledger_path,
        )
        self.assertEqual(rec["roles"], ["alpha", "den_lead"])
        # A single string is accepted; unknown-only input yields no eligibility.
        rec2 = tl.record_commitment(
            title="Roles2", kind="decision_card", roles="alpha", path=self.ledger_path
        )
        self.assertEqual(rec2["roles"], ["alpha"])
        rec3 = tl.record_commitment(
            title="Roles3", kind="decision_card", roles=["janitor"], path=self.ledger_path
        )
        self.assertEqual(rec3["roles"], [])

    def test_deadline_fail_closed_on_garbage(self):
        rec = tl.record_commitment(
            title="Deadline",
            kind="decision_card",
            deadline="soon-ish",
            path=self.ledger_path,
        )
        self.assertEqual(rec["deadline"], "")
        rec2 = tl.record_commitment(
            title="Deadline2",
            kind="decision_card",
            deadline=SENTINEL_DEADLINE,
            path=self.ledger_path,
        )
        self.assertEqual(rec2["deadline"], SENTINEL_DEADLINE)

    def test_urgency_and_reply_route_capped(self):
        rec = tl.record_commitment(
            title="Caps",
            kind="decision_card",
            urgency="u" * 200,
            reply_route="r" * 400,
            path=self.ledger_path,
        )
        self.assertEqual(len(rec["urgency"]), tl._DECISION_URGENCY_MAX)
        self.assertEqual(len(rec["reply_route"]), tl._DECISION_REPLY_ROUTE_MAX)

    def test_extract_cards_reads_decision_fields(self):
        text = _card_block(
            "decision-card",
            {
                "id": CARD_KEY_ONE,
                "title": "Deploy window?",
                "scope": "Human",
                "urgency": SENTINEL_URG,
                "deadline": SENTINEL_DEADLINE,
                "reply_route": SENTINEL_ROUTE,
                "roles": ["alpha", "den_lead"],
            },
        )
        cards = tl.extract_cards_from_text(text)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["scope"], "human")
        self.assertEqual(card["urgency"], SENTINEL_URG)
        self.assertEqual(card["deadline"], SENTINEL_DEADLINE)
        self.assertEqual(card["reply_route"], SENTINEL_ROUTE)
        self.assertEqual(card["roles"], ["alpha", "den_lead"])

    def test_capture_emitted_cards_persists_json_fields(self):
        text = _card_block(
            "decision-card",
            {
                "id": CARD_KEY_ONE,
                "title": "Deploy window?",
                "scope": "human",
                "urgency": "high",
                "deadline": SENTINEL_DEADLINE,
                "reply_route": SENTINEL_ROUTE,
                "roles": ["alpha", "den_lead"],
                "options": [{"id": "opt_a", "label": "Option A"}],
            },
        )
        recs = tl.capture_emitted_cards(
            text, project_id=PROJECT_A, thread_id=THREAD_A, path=self.ledger_path
        )
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["scope"], "human")
        self.assertEqual(rec["roles"], ["alpha", "den_lead"])
        self.assertEqual(rec["deadline"], SENTINEL_DEADLINE)
        self.assertEqual(rec["reply_route"], SENTINEL_ROUTE)
        # Legacy option capture is untouched.
        self.assertEqual(rec["meta"]["option_replies"], [])

    def test_capture_kwarg_overrides_card_json(self):
        text = _card_block(
            "decision-card",
            {"id": CARD_KEY_ONE, "title": "T", "scope": "routine", "roles": ["pup"]},
        )
        recs = tl.capture_emitted_cards(
            text,
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            scope="human",
            roles=["den_lead"],
            path=self.ledger_path,
        )
        self.assertEqual(recs[0]["scope"], "human")
        self.assertEqual(recs[0]["roles"], ["den_lead"])
        # Untouched kwargs let the card's own values through.
        text2 = _card_block(
            "decision-card",
            {"id": CARD_KEY_TWO, "title": "T2", "scope": "routine", "roles": ["alpha"]},
        )
        recs2 = tl.capture_emitted_cards(
            text2, project_id=PROJECT_A, thread_id=THREAD_A, path=self.ledger_path
        )
        self.assertEqual(recs2[0]["scope"], "routine")
        self.assertEqual(recs2[0]["roles"], ["alpha"])

    def test_update_event_decision_values_normalised_on_load(self):
        rec = tl.record_commitment(
            title="Update", kind="decision_card", path=self.ledger_path
        )
        tl.update_commitment(rec["id"], status="open", path=self.ledger_path)
        # A hand-written update event with raw values: the load pass must
        # normalise them like create events.
        raw_update = {
            "op": "update",
            "id": rec["id"],
            "scope": "  HUMAN ",
            "roles": ["Wolfe", "janitor"],
            "deadline": "garbage",
        }
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(raw_update) + "\n")
        back = tl.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(back["scope"], "human")
        self.assertEqual(back["roles"], ["alpha"])
        self.assertEqual(back["deadline"], "")


# ---------------------------------------------------------------------------
# B. Legacy compatibility.
# ---------------------------------------------------------------------------


class LegacyCompatibilityTests(_LedgerTestCase):
    def test_legacy_record_loads_with_unset_decision_fields(self):
        _write_events(self.ledger_path, [_legacy_create_event("cmt_legacy0001")])
        rec = tl.get_commitment("cmt_legacy0001", path=self.ledger_path)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["scope"], "")
        self.assertEqual(rec["urgency"], "")
        self.assertEqual(rec["deadline"], "")
        self.assertEqual(rec["reply_route"], "")
        self.assertEqual(rec["roles"], [])
        # Legacy behaviour: a record without scope is auto-decide eligible.
        self.assertTrue(tl._scope_allows_auto_decide(rec))

    def test_legacy_card_still_auto_decides_and_claims(self):
        _write_events(self.ledger_path, [_legacy_create_event("cmt_legacy0002")])
        _backdate_create(self.ledger_path, "cmt_legacy0002", _past_iso(700))
        due = tl.find_due_auto_decide_cards(
            timeout_sec=600, now=_past_iso(0), path=self.ledger_path
        )
        self.assertEqual([r["id"] for r in due], ["cmt_legacy0002"])
        claimed = tl.claim_auto_decide("cmt_legacy0002", path=self.ledger_path)
        self.assertIsNotNone(claimed)

    def test_legacy_capture_shape_unchanged(self):
        # A card without the new JSON fields captures exactly as before:
        # same meta, same hash-fallback key, decision fields unset.
        text = _card_block(
            "action-card",
            {
                "title": "Legacy Card",
                "options": [{"id": "a", "label": "Go", "reply_text": "Go ahead now"}],
            },
        )
        recs = tl.capture_emitted_cards(
            text, project_id=PROJECT_A, thread_id=THREAD_A, path=self.ledger_path
        )
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["scope"], "")
        self.assertEqual(rec["roles"], [])
        self.assertEqual(rec["meta"]["option_replies"], ["Go ahead now"])
        # The hash-fallback key (kind:title) is legacy behaviour: keep it.
        import hashlib

        expected = hashlib.sha256(
            f"action_card:legacy card".encode("utf-8")
        ).hexdigest()[:12]
        self.assertEqual(rec["card_key"], expected)

    def test_legacy_reconcile_by_title_still_works(self):
        _write_events(self.ledger_path, [_legacy_create_event("cmt_legacy0003")])
        resolved = tl.reconcile_card_decision(
            "Decision (Legacy Deploy Window): canary",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            path=self.ledger_path,
        )
        self.assertEqual([r["id"] for r in resolved], ["cmt_legacy0003"])
        back = tl.get_commitment("cmt_legacy0003", path=self.ledger_path)
        self.assertEqual(back["status"], "resolved")

    def test_anchor_rendering_unchanged_by_new_fields(self):
        core = {
            "kind": "decision_card",
            "id": "cmt_anchor0001",
            "title": "Anchor Card",
            "thread_id": THREAD_A,
            "card_key": CARD_KEY_ONE,
        }
        with_fields = dict(core, scope="human", urgency="high", roles=["alpha"])
        plain = tl.build_zero_drop_anchor(open_commitments=[core])
        enriched = tl.build_zero_drop_anchor(open_commitments=[with_fields])
        self.assertEqual(plain, enriched)


# ---------------------------------------------------------------------------
# C. Fail-closed auto-decide guard (wp-36c.8).
# ---------------------------------------------------------------------------


def _recommended_card_payload(card_id: str, title: str, **extra) -> dict:
    payload = {
        "id": card_id,
        "title": title,
        "recommended_option_id": "opt_a",
        "options": [
            {"id": "opt_a", "label": "Go", "reply_text": "Go ahead with the rollout"},
        ],
    }
    payload.update(extra)
    return payload


class AutoDecideGuardTests(_LedgerTestCase):
    def _seed_due_card(self, commitment_title: str, card_id: str, **extra) -> str:
        text = _card_block("decision-card", _recommended_card_payload(card_id, commitment_title, **extra))
        recs = tl.capture_emitted_cards(
            text, project_id=PROJECT_A, thread_id=THREAD_A, path=self.ledger_path
        )
        cid = recs[0]["id"]
        _backdate_create(self.ledger_path, cid, _past_iso(700))
        return cid

    def _due_ids(self) -> list[str]:
        due = tl.find_due_auto_decide_cards(
            timeout_sec=600, now=_past_iso(0), path=self.ledger_path
        )
        return [r["id"] for r in due]

    def test_human_scope_never_listed_never_claimed(self):
        cid = self._seed_due_card("Human Decision", "ceo:human-1", scope="human")
        self.assertEqual(self._due_ids(), [])
        self.assertIsNone(tl.claim_auto_decide(cid, path=self.ledger_path))

    def test_malformed_scope_fails_closed(self):
        cid = self._seed_due_card("Bad Scope", "ceo:bad-1", scope="supervisor")
        self.assertEqual(self._due_ids(), [])
        self.assertIsNone(tl.claim_auto_decide(cid, path=self.ledger_path))

    def test_routine_scope_auto_decides(self):
        cid = self._seed_due_card("Routine Decision", "ceo:routine-1", scope="routine")
        self.assertEqual(self._due_ids(), [cid])
        self.assertIsNotNone(tl.claim_auto_decide(cid, path=self.ledger_path))

    def test_guard_holds_when_scope_set_after_capture(self):
        # A card captured without scope, then updated to human: the atomic
        # claim must still refuse it (the guard reads the reconciled record).
        text = _card_block(
            "decision-card", _recommended_card_payload("ceo:late-1", "Late Human")
        )
        recs = tl.capture_emitted_cards(
            text, project_id=PROJECT_A, thread_id=THREAD_A, path=self.ledger_path
        )
        cid = recs[0]["id"]
        _backdate_create(self.ledger_path, cid, _past_iso(700))
        # Simulate a later trusted update writing scope=human.
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"op": "update", "id": cid, "scope": "human"}) + "\n")
        self.assertEqual(self._due_ids(), [])
        self.assertIsNone(tl.claim_auto_decide(cid, path=self.ledger_path))


# ---------------------------------------------------------------------------
# D. Producer fencing: collect_pending_decisions.
# ---------------------------------------------------------------------------


def _seed_record(
    path: pathlib.Path,
    *,
    title: str,
    card_key: str,
    project_id: str = PROJECT_A,
    thread_id: str = THREAD_A,
    kind: str = "decision_card",
    scope: str = "routine",
    roles=("alpha",),
) -> str:
    rec = tl.record_commitment(
        title=title,
        kind=kind,
        project_id=project_id,
        thread_id=thread_id,
        card_key=card_key,
        scope=scope,
        roles=list(roles),
        urgency=SENTINEL_URG,
        deadline=SENTINEL_DEADLINE,
        reply_route=SENTINEL_ROUTE,
        path=path,
    )
    return rec["id"]


class ProducerFencingTests(_LedgerTestCase):
    def test_exact_project_fence(self):
        # Same thread id in two projects: each session sees only its own.
        id_a = _seed_record(self.ledger_path, title="A", card_key="ceo:a")
        id_b = _seed_record(
            self.ledger_path,
            title="B",
            card_key="ceo:b",
            project_id=PROJECT_B,
            thread_id=THREAD_A,
        )
        out_a = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertEqual([r["commitment_id"] for r in out_a], [id_a])
        out_b = tl.collect_pending_decisions(
            _session(project_id=PROJECT_B), path=self.ledger_path
        )
        self.assertEqual([r["commitment_id"] for r in out_b], [id_b])
        # A record with no project id is never eligible (fail closed).
        id_nopid = _seed_record(
            self.ledger_path, title="N", card_key="ceo:n", project_id=""
        )
        out = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertNotIn(id_nopid, [r["commitment_id"] for r in out])

    def test_exact_thread_fence(self):
        id_here = _seed_record(self.ledger_path, title="Here", card_key="ceo:here")
        id_elsewhere = _seed_record(
            self.ledger_path,
            title="Elsewhere",
            card_key="ceo:elsewhere",
            thread_id=THREAD_B,
        )
        out = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertEqual([r["commitment_id"] for r in out], [id_here])
        self.assertNotIn(id_elsewhere, [r["commitment_id"] for r in out])
        # A record without an origin thread is never eligible.
        id_rootless = _seed_record(
            self.ledger_path, title="Rootless", card_key="ceo:rootless", thread_id=""
        )
        out2 = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertNotIn(id_rootless, [r["commitment_id"] for r in out2])

    def test_absent_session_identity_fails_closed(self):
        _seed_record(self.ledger_path, title="T", card_key="ceo:t")
        for bad_session in (
            None,
            "not-a-dict",
            {},
            {"project_id": PROJECT_A},                       # no thread/role
            {"thread_id": THREAD_A, "role": "alpha"},        # no project
            {"project_id": PROJECT_A, "thread_id": THREAD_A},  # no role
            {"project_id": PROJECT_A, "thread_id": "", "role": "alpha"},
            {"project_id": PROJECT_A, "thread_id": THREAD_A, "role": "janitor"},
            {"project_id": PROJECT_A, "thread_id": THREAD_A, "role": ""},
        ):
            self.assertEqual(
                tl.collect_pending_decisions(bad_session, path=self.ledger_path),
                [],
                bad_session,
            )

    def test_role_eligibility_from_record_and_session(self):
        id_alpha = _seed_record(
            self.ledger_path, title="Alpha only", card_key="ceo:alpha", roles=("alpha",)
        )
        id_both = _seed_record(
            self.ledger_path,
            title="Both",
            card_key="ceo:both",
            roles=("alpha", "den_lead"),
        )
        out_alpha = tl.collect_pending_decisions(_session(role="alpha"), path=self.ledger_path)
        self.assertEqual(
            sorted(r["commitment_id"] for r in out_alpha), sorted([id_alpha, id_both])
        )
        out_den = tl.collect_pending_decisions(
            _session(role="den_lead"), path=self.ledger_path
        )
        self.assertEqual([r["commitment_id"] for r in out_den], [id_both])
        out_pup = tl.collect_pending_decisions(_session(role="pup"), path=self.ledger_path)
        self.assertEqual(out_pup, [])
        # The session role may arrive as ``tier``; aliases fold (Wolfe->alpha).
        out_tier = tl.collect_pending_decisions(
            {"project_id": PROJECT_A, "thread_id": THREAD_A, "tier": "Wolfe"},
            path=self.ledger_path,
        )
        self.assertEqual(
            sorted(r["commitment_id"] for r in out_tier), sorted([id_alpha, id_both])
        )
        # ``id`` is accepted as the thread field.
        out_id = tl.collect_pending_decisions(
            {"project_id": PROJECT_A, "id": THREAD_A, "role": "alpha"},
            path=self.ledger_path,
        )
        self.assertEqual(
            sorted(r["commitment_id"] for r in out_id), sorted([id_alpha, id_both])
        )

    def test_record_without_roles_or_valid_scope_excluded(self):
        id_noroles = _seed_record(
            self.ledger_path, title="No roles", card_key="ceo:noroles", roles=()
        )
        id_noscope = _seed_record(
            self.ledger_path, title="No scope", card_key="ceo:noscope", scope=""
        )
        id_badscope = _seed_record(
            self.ledger_path, title="Bad scope", card_key="ceo:badscope", scope="supervisor"
        )
        id_human = _seed_record(
            self.ledger_path, title="Human", card_key="ceo:human", scope="human"
        )
        out = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        emitted = [r["commitment_id"] for r in out]
        self.assertNotIn(id_noroles, emitted)
        self.assertNotIn(id_noscope, emitted)
        self.assertNotIn(id_badscope, emitted)
        # Human scope is a *valid* authority scope: emitted to eligible seats
        # (the #den escalation route arrives with a later milestone).
        self.assertIn(id_human, emitted)

    def test_resolved_and_dispatch_records_excluded(self):
        id_open = _seed_record(self.ledger_path, title="Open", card_key="ceo:open")
        id_resolved = _seed_record(self.ledger_path, title="Done", card_key="ceo:done")
        tl.update_commitment(id_resolved, status="resolved", path=self.ledger_path)
        id_dispatch = _seed_record(
            self.ledger_path,
            title="Dispatch",
            card_key="ceo:dispatch",
            kind="dispatch_card",
        )
        out = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        emitted = [r["commitment_id"] for r in out]
        self.assertEqual(emitted, [id_open])
        self.assertNotIn(id_dispatch, emitted)

    def test_no_title_based_identity_inference(self):
        # Two records sharing a title are two records: the producer never
        # collapses them (cross-rotation dedup is a later milestone).
        id_one = _seed_record(
            self.ledger_path, title=SENTINEL_TITLE, card_key="ceo:one", thread_id=THREAD_A
        )
        id_two = _seed_record(
            self.ledger_path, title=SENTINEL_TITLE, card_key="ceo:two", thread_id=THREAD_A
        )
        out = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertEqual(
            sorted(r["commitment_id"] for r in out), sorted([id_one, id_two])
        )
        self.assertEqual(len({r["commitment_id"] for r in out}), 2)

    def test_output_field_shape_and_determinism(self):
        _seed_record(self.ledger_path, title="Shape", card_key=CARD_KEY_ONE)
        out = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertEqual(len(out), 1)
        self.assertEqual(
            set(out[0]),
            {
                "commitment_id",
                "card_key",
                "title",
                "urgency",
                "scope",
                "deadline",
                "reply_route",
                "project_id",
                "roles",
            },
        )
        self.assertEqual(out[0]["project_id"], PROJECT_A)
        self.assertEqual(out[0]["scope"], "routine")
        # Sorted by commitment id: run twice, identical order.
        out2 = tl.collect_pending_decisions(_session(), path=self.ledger_path)
        self.assertEqual(
            [r["commitment_id"] for r in out], [r["commitment_id"] for r in out2]
        )

    def test_producer_is_read_only(self):
        _seed_record(self.ledger_path, title="RO", card_key="ceo:ro")
        before = self.ledger_path.read_text(encoding="utf-8")
        tl.collect_pending_decisions(_session(), path=self.ledger_path)
        tl.collect_pending_decisions(_session(role="den_lead"), path=self.ledger_path)
        self.assertEqual(self.ledger_path.read_text(encoding="utf-8"), before)


# ---------------------------------------------------------------------------
# E. Producer -> consumer handshake (wp-4y0.48 gate_decision_records).
# ---------------------------------------------------------------------------


class ProducerConsumerHandshakeTests(_LedgerTestCase):
    def _seed_handshake_ledger(self):
        text = (
            _card_block(
                "decision-card",
                {
                    "id": CARD_KEY_ONE,
                    "title": "Deploy window?",
                    "scope": "human",
                    "urgency": SENTINEL_URG,
                    "deadline": SENTINEL_DEADLINE,
                    "reply_route": SENTINEL_ROUTE,
                    "roles": ["alpha", "den_lead"],
                },
            )
            + "\n"
            + _card_block(
                "decision-card",
                {
                    "id": CARD_KEY_TWO,
                    "title": "Default theme?",
                    "scope": "routine",
                    "roles": ["alpha"],
                },
            )
        )
        recs = tl.capture_emitted_cards(
            text, project_id=PROJECT_A, thread_id=THREAD_A, path=self.ledger_path
        )
        return {rec["card_key"]: rec["id"] for rec in recs}

    def test_seeded_ids_flow_from_producer_to_consumer_exactly(self):
        seeded = self._seed_handshake_ledger()
        out = tl.collect_pending_decisions(
            _session(role="alpha"), path=self.ledger_path
        )
        kept, diagnostics = bc.gate_decision_records(
            out, project_id=PROJECT_A, role="alpha"
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(
            kept,
            sorted(
                [
                    {"commitment_id": seeded[CARD_KEY_ONE], "card_key": CARD_KEY_ONE},
                    {"commitment_id": seeded[CARD_KEY_TWO], "card_key": CARD_KEY_TWO},
                ],
                key=lambda item: (item["commitment_id"], item["card_key"]),
            ),
        )

    def test_consumer_double_gates_role_and_project_of_producer_output(self):
        self._seed_handshake_ledger()
        out = tl.collect_pending_decisions(
            _session(role="alpha"), path=self.ledger_path
        )
        # A pup seat is not in any record's roles: the consumer gates it out.
        kept_pup, diag_pup = bc.gate_decision_records(
            out, project_id=PROJECT_A, role="pup"
        )
        self.assertEqual(kept_pup, [])
        self.assertTrue(diag_pup)
        # The producer already fenced cross-project records, but the consumer
        # must still reject them if they ever leak in.
        kept_other, diag_other = bc.gate_decision_records(
            out, project_id=PROJECT_B, role="alpha"
        )
        self.assertEqual(kept_other, [])
        self.assertEqual(
            [d["reason"] for d in diag_other], ["cross_project_record"] * len(out)
        )

    def test_human_scope_record_reaches_den_lead_seat(self):
        seeded = self._seed_handshake_ledger()
        out = tl.collect_pending_decisions(
            _session(role="den_lead"), path=self.ledger_path
        )
        emitted = {r["card_key"] for r in out}
        # den_lead is eligible for the human card only (alpha-only card stays
        # gated): authority scope survives the handshake unchanged.
        self.assertEqual(emitted, {CARD_KEY_ONE})
        kept, diagnostics = bc.gate_decision_records(
            out, project_id=PROJECT_A, role="den_lead"
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(
            kept, [{"commitment_id": seeded[CARD_KEY_ONE], "card_key": CARD_KEY_ONE}]
        )
        self.assertEqual(kept[0]["commitment_id"], seeded[CARD_KEY_ONE])


if __name__ == "__main__":
    unittest.main(verbosity=2)