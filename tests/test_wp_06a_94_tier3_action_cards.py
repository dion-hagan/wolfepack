#!/usr/bin/env python3
"""Hermetic tests for Tier-3 Action Cards (wp-06a.94).

Proves the whole Tier-3 hard lock end to end, with zero live state:

* classifier: ``task_ledger.is_tier3_card`` / ``normalize_card_tier`` accept
  every Tier-3 claim token (``tier``/``approval_tier`` in
  ``tier3|tier_3|tier-3|3|"3"``, ``human_only: True``,
  ``requires_human_approval: True``, captured ``meta.tier3``) and the
  ``decision_cascade`` re-exports are the same functions;
* capture & guards: fence extraction marks ``tier3``, capture stores the
  durable ``meta.tier3`` marker, the shared auto-decide guard refuses it,
  ``find_due_auto_decide_cards`` never lists it, ``claim_auto_decide``
  returns None for it, escalate/dedup passthrough is monotone (upgrade
  only), and ``reconcile_ceo_decision_answer`` refuses automated attempts
  (``tier3_autopick_forbidden``) while a human answer still resolves;
* sweep: a due Tier-3 card is never delivered or auto-resolved even with
  Auto Decision-Card Mode enabled, and the in-loop tripwire counts
  ``tier3_blocked`` if a scan bug ever leaks one;
* HTTP: a real loopback server refuses every automated reconcile attempt on
  a Tier-3 card with the exact structured body
  ``403 {"ok": false, "code": "tier3_autopick_forbidden", "error": ...}``
  (auth gate untouched), resolves the human CEO answer, and leaves
  non-Tier-3 cards unaffected;
* UI: the Node behavioral tests for ``js/action-card-tier3.js`` (classifier
  parity with Python, badge HTML, ``shouldSuppressAutoPick`` always true for
  Tier-3) plus index.html chunk tests proving the badge renders, the
  countdown/auto-pick chip is suppressed, non-Tier-3 rendering is byte-for-
  byte unchanged, and the module-less degradation is graceful;
* docs/skills sync: every doc target mentions the badge and the
  ``403 tier3_autopick_forbidden`` block, and
  ``templates/antigravity-plugin-AGENTS.md`` stays < 24,576 bytes.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
TIER3_JS = WOLFEDEN_DIR / "js" / "action-card-tier3.js"
TIER3_CSS = WOLFEDEN_DIR / "css" / "action-card-tier3.css"
SKILL_MD = ROOT / "skills" / "wolfeden-cards-and-fleet" / "SKILL.md"
AGENTS_MD = ROOT / "templates" / "antigravity-plugin-AGENTS.md"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import decision_cascade as _dc  # noqa: E402
import decision_cascade_routes as _dcr  # noqa: E402
import server as _server  # noqa: E402
import task_ledger as _tl  # noqa: E402
from tests.test_zero_drop_compaction import (  # noqa: E402
    _HermeticLedgerMixin,
    _write_harness_session,
)
from tests.test_wp_36c_8_decision_cascade_http import (  # noqa: E402
    _DecisionCascadeHttpTestCase,
)

# The exact API contract (wp-06a.94 deliverable).
EXPECTED_403_BODY = {
    "ok": False,
    "error": "Tier-3 decisions require explicit human CEO approval and cannot be auto-picked",
    "code": "tier3_autopick_forbidden",
}
TIER3_BADGE_LABEL = "Tier-3 · Human Only"
_MARKER_REPORT_WIRING = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"


def _card_block(kind: str, payload: dict) -> str:
    return f"```{kind}\n{json.dumps(payload, indent=2)}\n```"


def _backdate_commitment(ledger_path: pathlib.Path, commitment_id: str, created_at: str) -> None:
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("op") == "create" and ev.get("id") == commitment_id:
            ev["created_at"] = created_at
            ev["updated_at"] = created_at
        out.append(json.dumps(ev))
    ledger_path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


def _past_iso(seconds_ago: int) -> str:
    import datetime

    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _node() -> str | None:
    return shutil.which("node")


# ---------------------------------------------------------------------------
# 1. Classifier (pure, no ledger)
# ---------------------------------------------------------------------------


class TestTier3CardClassifier(unittest.TestCase):
    """task_ledger.is_tier3_card / normalize_card_tier + cascade re-exports."""

    POSITIVES = [
        {"tier": "tier3"},
        {"tier": "tier_3"},
        {"tier": "tier-3"},
        {"tier": "TIER_3"},
        {"tier": " Tier-3 "},
        {"tier": 3},
        {"tier": "3"},
        {"approval_tier": "tier3"},
        {"approval_tier": 3},
        {"approval_tier": 3.0},
        {"approval_tier": "Tier_3"},
        {"human_only": True},
        {"requires_human_approval": True},
        {"meta": {"tier3": True}},
        {"kind": "action_card", "status": "open", "scope": "routine",
         "meta": {"tier3": True, "recommended_option_id": "x"}},
    ]

    NEGATIVES = [
        {},
        None,
        "tier3",
        [],
        42,
        {"tier": "routine"},
        {"tier": 2},
        {"tier": 3.5},
        {"tier": True},
        {"tier": False},
        {"approval_tier": "2"},
        {"human_only": "true"},
        {"human_only": 1},
        {"human_only": False},
        {"requires_human_approval": 1},
        {"requires_human_approval": "yes"},
        {"meta": {}},
        {"meta": {"tier3": "yes"}},
        {"meta": None},
        {"tier": "tier-4"},
        {"scope": "human"},
    ]

    def test_positive_claims_are_tier3(self):
        for card in self.POSITIVES:
            self.assertEqual(
                _tl.normalize_card_tier(card), "tier3", f"normalize failed for {card!r}"
            )
            self.assertTrue(_tl.is_tier3_card(card), f"expected tier3 for {card!r}")

    def test_negative_claims_are_not_tier3(self):
        for card in self.NEGATIVES:
            self.assertEqual(
                _tl.normalize_card_tier(card), "", f"normalize failed for {card!r}"
            )
            self.assertFalse(_tl.is_tier3_card(card), f"expected non-tier3 for {card!r}")

    def test_cascade_reexports_are_the_same_functions(self):
        self.assertIs(_dc.is_tier3_card, _tl.is_tier3_card)
        self.assertIs(_dc.normalize_card_tier, _tl.normalize_card_tier)
        self.assertIn("is_tier3_card", _tl.__all__)
        self.assertIn("normalize_card_tier", _tl.__all__)
        self.assertIn("is_tier3_card", _dc.__all__)
        self.assertIn("normalize_card_tier", _dc.__all__)

    def test_shared_guard_and_eligibility_refuse_tier3(self):
        self.assertFalse(_tl._scope_allows_auto_decide({"scope": "routine", "meta": {"tier3": True}}))
        self.assertFalse(_tl._scope_allows_auto_decide({"scope": "routine", "human_only": True}))
        self.assertTrue(_tl._scope_allows_auto_decide({"scope": "routine"}))
        self.assertFalse(
            _dc.is_auto_decide_eligible(
                {"kind": "action_card", "status": "open", "scope": "routine",
                 "meta": {"tier3": True}}
            )
        )
        self.assertTrue(
            _dc.is_auto_decide_eligible({"kind": "action_card", "status": "open", "scope": "routine"})
        )

    def test_routes_contract_constants(self):
        self.assertEqual(_dcr.TIER3_AUTO_PICK_FORBIDDEN_CODE, EXPECTED_403_BODY["code"])
        self.assertEqual(_dcr.TIER3_AUTO_PICK_FORBIDDEN_ERROR, EXPECTED_403_BODY["error"])


# ---------------------------------------------------------------------------
# 2. Capture, guards, reconcile & dedup (hermetic ledger)
# ---------------------------------------------------------------------------


class TestTier3CaptureAndGuards(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env()

    def tearDown(self):
        self._teardown_env()

    def _capture(self, text: str, thread_id: str = "thr_t3", **kwargs):
        return _tl.capture_emitted_cards(
            text, project_id="proj_t3", thread_id=thread_id, path=self.ledger_path, **kwargs
        )

    def test_extract_marks_tier3_field(self):
        tier3_md = _card_block(
            "action-card",
            {"id": "k1", "title": "T", "tier": "tier3",
             "options": [{"id": "a", "label": "A"}]},
        )
        plain_md = _card_block(
            "action-card",
            {"id": "k2", "title": "T2",
             "options": [{"id": "a", "label": "A"}]},
        )
        cards = _tl.extract_cards_from_text(tier3_md + "\n" + plain_md)
        by_id = {str(c.get("payload", {}).get("id") if isinstance(c.get("payload"), dict) else c.get("id")): c for c in cards}
        self.assertTrue(any(c.get("tier3") is True for c in cards))
        self.assertTrue(any(c.get("tier3") is False for c in cards))

    def test_capture_stores_durable_meta_tier3(self):
        md = _card_block(
            "action-card",
            {"id": "cap-t3", "title": "Rotate secret?", "tier": "tier3",
             "recommended_option_id": "opt_a",
             "options": [{"id": "opt_a", "label": "Rotate", "reply_text": "Rotate now"}]},
        )
        rec = self._capture(md)[0]
        self.assertIs(rec["meta"].get("tier3"), True)
        self.assertTrue(_tl.is_tier3_card(rec))

        md_plain = _card_block(
            "action-card",
            {"id": "cap-plain", "title": "Pick region?", "recommended_option_id": "opt_a",
             "options": [{"id": "opt_a", "label": "us-west", "reply_text": "Use us-west"}]},
        )
        rec_plain = self._capture(md_plain)[0]
        self.assertFalse(rec_plain["meta"].get("tier3"))

    def test_find_due_and_claim_exclude_tier3(self):
        # A Tier-3 card that is otherwise fully auto-decide eligible (due,
        # routine scope, recommended option + reply text) must never be
        # listed by the scan nor claimable at the atomic delivery point.
        md = _card_block(
            "action-card",
            {"id": "due-t3", "title": "Approve billing change?", "human_only": True,
             "recommended_option_id": "opt_a",
             "options": [{"id": "opt_a", "label": "Approve", "reply_text": "Approved"}]},
        )
        rec = self._capture(md)[0]
        _backdate_commitment(self.ledger_path, rec["id"], _past_iso(720))

        due = _tl.find_due_auto_decide_cards(path=self.ledger_path)
        self.assertEqual([r["id"] for r in due], [])
        self.assertIsNone(_tl.claim_auto_decide(rec["id"], path=self.ledger_path))

        # Control: an identical routine card IS due and claimable.
        md_plain = _card_block(
            "action-card",
            {"id": "due-plain", "title": "Pick color?",
             "recommended_option_id": "opt_a",
             "options": [{"id": "opt_a", "label": "Amber", "reply_text": "Use amber"}]},
        )
        rec_plain = self._capture(md_plain)[0]
        _backdate_commitment(self.ledger_path, rec_plain["id"], _past_iso(720))
        due_plain = _tl.find_due_auto_decide_cards(path=self.ledger_path)
        self.assertIn(rec_plain["id"], [r["id"] for r in due_plain])
        claimed = _tl.claim_auto_decide(rec_plain["id"], path=self.ledger_path)
        self.assertIsNotNone(claimed)

    def test_reconcile_refuses_auto_selected_but_allows_human(self):
        seeded = _dc.dedup_or_record_decision(
            title="Rotate the signing secret?",
            project_id="proj_t3",
            thread_id="",
            card_key="ceo:t3-reconcile",
            scope="human",
            urgency="critical",
            tier="tier3",
        )
        rec = seeded["record"]
        cid = rec["id"]
        self.assertTrue(_tl.is_tier3_card(rec))

        refused = _dc.reconcile_ceo_decision_answer(
            commitment_id=cid, answer_text="auto pick", auto_selected=True
        )
        self.assertFalse(refused.get("ok"))
        self.assertEqual(refused.get("reason"), "tier3_autopick_forbidden")
        still_open = _tl.get_commitment(cid, path=self.ledger_path)
        self.assertEqual(still_open.get("status"), "open")

        resolved = _dc.reconcile_ceo_decision_answer(
            commitment_id=cid, answer_text="CEO approves the rotation.", auto_selected=False
        )
        self.assertTrue(resolved.get("ok"))
        after = _tl.get_commitment(cid, path=self.ledger_path)
        self.assertEqual(after.get("status"), "resolved")

    def test_dedup_tier3_passthrough_is_monotone(self):
        # Create path: explicit claims land in the durable meta marker.
        rec_t3 = _dc.dedup_or_record_decision(
            title="Wipe the prod cache?", project_id="proj_t3", thread_id="thr_t3",
            card_key="ceo:t3-create", scope="human", urgency="high",
            human_only=True,
        )["record"]
        self.assertIs(rec_t3["meta"].get("tier3"), True)

        rec_req = _dc.dedup_or_record_decision(
            title="Drain the GPU node?", project_id="proj_t3", thread_id="thr_t3",
            card_key="ceo:t3-req", scope="human", urgency="high",
            requires_human_approval=True,
        )["record"]
        self.assertIs(rec_req["meta"].get("tier3"), True)

        # Upgrade path: an open non-Tier-3 record with the same identity is
        # upgraded (never downgraded) when a Tier-3 claim arrives.
        rec_plain = _dc.dedup_or_record_decision(
            title="Routine cleanup?", project_id="proj_t3", thread_id="thr_t3",
            card_key="ceo:t3-upgrade", scope="routine", urgency="normal",
        )["record"]
        self.assertFalse(_tl.is_tier3_card(rec_plain))
        _dc.dedup_or_record_decision(
            title="Routine cleanup?", project_id="proj_t3", thread_id="thr_t3",
            card_key="ceo:t3-upgrade", scope="routine", urgency="normal",
            tier="tier3",
        )
        upgraded = _tl.get_commitment(rec_plain["id"], path=self.ledger_path)
        self.assertIs(upgraded["meta"].get("tier3"), True)

        # Downgrade attempt: a later non-Tier-3 dedup never un-marks it.
        _dc.dedup_or_record_decision(
            title="Routine cleanup?", project_id="proj_t3", thread_id="thr_t3",
            card_key="ceo:t3-upgrade", scope="routine", urgency="normal",
        )
        still = _tl.get_commitment(rec_plain["id"], path=self.ledger_path)
        self.assertIs(still["meta"].get("tier3"), True)

    def test_record_commitment_match_path_upgrades_tier3(self):
        md_plain = _card_block(
            "action-card",
            {"id": "shared-key", "title": "Pick rollout?",
             "recommended_option_id": "a",
             "options": [{"id": "a", "label": "A", "reply_text": "Pick A"}]},
        )
        rec1 = self._capture(md_plain)[0]
        self.assertFalse(rec1["meta"].get("tier3"))

        md_t3 = _card_block(
            "action-card",
            {"id": "shared-key", "title": "Pick rollout?", "tier": "tier3",
             "recommended_option_id": "a",
             "options": [{"id": "a", "label": "A", "reply_text": "Pick A"}]},
        )
        self._capture(md_t3)
        stored = _tl.get_commitment(rec1["id"], path=self.ledger_path)
        self.assertIs(stored["meta"].get("tier3"), True)


# ---------------------------------------------------------------------------
# 3. Sweep hard block (real _run_auto_decide_sweep_once)
# ---------------------------------------------------------------------------


class TestTier3SweepHardBlock(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env()

    def tearDown(self):
        self._teardown_env()

    def _make_idle_session(self, run_id: str) -> str:
        meta = {
            "id": f"harness:{run_id}",
            "run_id": run_id,
            "source": "harness",
            "status": "idle",
            "archived": False,
            "cwd": str(self.repo_a),
            "title": run_id,
        }
        _write_harness_session(self.runs_dir, run_id, meta, events=[])
        _server._invalidate_sessions_cache()
        return f"harness:{run_id}"

    def _capture_due_card(self, thread_id: str, payload_extra: dict, *, card_key: str, seconds_ago: int = 720):
        payload = {
            "id": card_key,
            "title": "Approve the fleet policy?",
            "recommended_option_id": "opt_a",
            "options": [{"id": "opt_a", "label": "Apply policy", "reply_text": "Apply the policy"}],
        }
        payload.update(payload_extra)
        md = _card_block("action-card", payload)
        rec = _tl.capture_emitted_cards(
            md, project_id="proj_t3", thread_id=thread_id, path=self.ledger_path
        )[0]
        _backdate_commitment(self.ledger_path, rec["id"], _past_iso(seconds_ago))
        return rec

    def _sweep(self, delivered, published):
        def fake_deliver(target_tid, text, sender=""):
            delivered.append((target_tid, text, sender))
            return (True, "")

        with mock.patch.object(
            _server._SIDEBAR_SSE_HUB,
            "publish",
            side_effect=lambda event, data: published.append((event, data)),
        ):
            return _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path, deliver_fn=fake_deliver
            )

    def test_due_tier3_card_never_auto_decided(self):
        tid = self._make_idle_session("run-t3-due")
        rec = self._capture_due_card(tid, {"tier": "tier3"}, card_key="sweep-t3")

        delivered, published = [], []
        res = self._sweep(delivered, published)

        # Auto Decision-Card Mode is ON (default), yet nothing was decided.
        self.assertTrue(res.get("enabled", True))
        self.assertEqual(res.get("decided"), 0)
        self.assertEqual(res.get("tier3_blocked"), 0)  # scan-level exclusion
        self.assertEqual(delivered, [])
        self.assertEqual(
            [e for e, _ in published if e == "action_card_auto_decided"], []
        )
        stored = _tl.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored.get("status"), "open")
        self.assertIs(stored["meta"].get("tier3"), True)

    def test_tripwire_counts_blocked_when_scan_leaks_one(self):
        tid = self._make_idle_session("run-t3-trip")
        rec = self._capture_due_card(tid, {"human_only": True}, card_key="sweep-t3-trip")

        delivered, published = [], []
        with mock.patch.object(
            _tl, "find_due_auto_decide_cards", return_value=[rec]
        ):
            res = self._sweep(delivered, published)

        self.assertEqual(res.get("decided"), 0)
        self.assertEqual(res.get("tier3_blocked"), 1)
        self.assertEqual(delivered, [])
        stored = _tl.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored.get("status"), "open")

    def test_routine_control_still_auto_decides(self):
        tid = self._make_idle_session("run-t3-control")
        rec = self._capture_due_card(tid, {}, card_key="sweep-plain")

        delivered, published = [], []
        res = self._sweep(delivered, published)

        self.assertEqual(res.get("decided"), 1)
        self.assertEqual(res.get("tier3_blocked"), 0)
        self.assertEqual(len(delivered), 1)
        self.assertIn("[Auto-selected after 10m]", delivered[0][1])
        stored = _tl.get_commitment(rec["id"], path=self.ledger_path)
        self.assertEqual(stored.get("status"), "resolved")
        self.assertEqual(stored.get("resolution"), "auto_decided")


# ---------------------------------------------------------------------------
# 4. HTTP hard block (real loopback server, decision-cascade routes)
# ---------------------------------------------------------------------------


class TestTier3HttpHardBlock(_DecisionCascadeHttpTestCase):
    PROJECT = "proj_t3_http"
    THREAD = "harness:t-t3-http-thread"
    BEAD = "wp-06a.94"

    def _escalate_body(self, **overrides):
        body = {
            "title": "Approve the signing-secret rotation?",
            "project_id": self.PROJECT,
            "thread_id": self.THREAD,
            "card_key": "ceo:tier3-rotation",
            "scope": "human",
            "urgency": "critical",
            "options": ["Rotate now", "Defer to the maintenance window"],
            "recommendation": "Rotate now",
            "bead_ids": [self.BEAD],
            "summary": "Tier-3: only the human CEO may approve this rotation.",
            "deadline": "2026-12-31",
            "reply_route": "#den",
            "tier": "tier3",
        }
        body.update(overrides)
        return body

    def _create_via_escalate(self, **overrides):
        status, body = self._request(
            "POST", "/api/decisions/escalate", self._escalate_body(**overrides), self._human_headers()
        )
        self.assertEqual(status, 200, body)
        cid = body.get("commitment_id", "")
        self.assertTrue(cid.startswith("cmt_"), body)
        return cid

    def _reconcile(self, cid, payload, headers=None):
        return self._request(
            "POST", "/api/decisions/%s/reconcile" % cid, payload,
            headers if headers is not None else self._den_lead_headers(),
        )

    def test_escalate_persists_tier3_marker(self):
        cid = self._create_via_escalate()
        rec = _tl.get_commitment(cid)
        self.assertEqual(rec.get("status"), "open")
        self.assertIs(rec["meta"].get("tier3"), True)
        self.assertTrue(_tl.is_tier3_card(rec))

    def test_auto_selected_attempt_gets_exact_403_body(self):
        cid = self._create_via_escalate()
        status, body = self._reconcile(
            cid, {"answer_text": "auto pick", "auto_selected": True}
        )
        self.assertEqual(status, 403)
        self.assertEqual(body, EXPECTED_403_BODY)
        # The card stays open for the human CEO.
        rec = _tl.get_commitment(cid)
        self.assertEqual(rec.get("status"), "open")

    def test_action_card_auto_attempt_gets_403(self):
        cid = self._create_via_escalate()
        status, body = self._reconcile(
            cid, {"answer_text": "auto pick", "action_card_auto": True}
        )
        self.assertEqual(status, 403)
        self.assertEqual(body, EXPECTED_403_BODY)

    def test_source_auto_attempt_gets_403_case_and_space_insensitive(self):
        cid = self._create_via_escalate()
        for source in ("auto", "AUTO", " auto "):
            status, body = self._reconcile(
                cid, {"answer_text": "auto pick", "source": source}
            )
            self.assertEqual(status, 403, source)
            self.assertEqual(body, EXPECTED_403_BODY)
        self.assertEqual(_tl.get_commitment(cid).get("status"), "open")

    def test_human_ceo_answer_resolves_the_tier3_card(self):
        cid = self._create_via_escalate()
        status, body = self._reconcile(
            cid,
            {"answer_text": "CEO approves the rotation."},
            headers=self._human_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        rec = _tl.get_commitment(cid)
        self.assertEqual(rec.get("status"), "resolved")

    def test_non_tier3_control_with_auto_flag_is_not_blocked(self):
        body = self._escalate_body(card_key="ceo:t3-http-control")
        body.pop("tier")
        status, created = self._request(
            "POST", "/api/decisions/escalate", body, self._human_headers()
        )
        self.assertEqual(status, 200, created)
        cid = created["commitment_id"]
        self.assertFalse(_tl.is_tier3_card(_tl.get_commitment(cid)))

        status, body = self._reconcile(
            cid, {"answer_text": "control answer", "auto_selected": True}
        )
        self.assertNotEqual(status, 403)
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertNotEqual(body.get("code"), EXPECTED_403_BODY["code"])

    def test_auth_gate_runs_before_the_tier3_block(self):
        cid = self._create_via_escalate()
        # Unauthenticated: 401, not the tier3 403.
        status, body = self._reconcile(
            cid, {"answer_text": "x", "auto_selected": True}, headers={}
        )
        self.assertEqual(status, 401)
        # A Pup (no reconcile authority): the authority 403, not tier3.
        pup_headers = self._agent_headers("harness:t-t3-pup", tier="pup", project_id=self.PROJECT)
        status, body = self._reconcile(
            cid, {"answer_text": "x", "auto_selected": True}, headers=pup_headers
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "den_lead_or_human_required")

    def test_escalate_with_approval_tier_3_persists_meta_tier3_and_blocks_autopick(self):
        body = self._escalate_body(card_key="ceo:t3-http-approval-tier")
        body.pop("tier")
        body["approval_tier"] = 3
        status, created = self._request(
            "POST", "/api/decisions/escalate", body, self._human_headers()
        )
        self.assertEqual(status, 200, created)
        cid = created["commitment_id"]
        rec = _tl.get_commitment(cid)
        self.assertTrue(rec.get("meta", {}).get("tier3"))
        self.assertTrue(_tl.is_tier3_card(rec))
        r_status, r_body = self._reconcile(
            cid, {"answer_text": "auto", "auto_selected": True}
        )
        self.assertEqual(r_status, 403)
        self.assertEqual(r_body, EXPECTED_403_BODY)


# ---------------------------------------------------------------------------
# 5. UI module behavioral tests (Node)
# ---------------------------------------------------------------------------


def _node_js_path(path: pathlib.Path) -> str:
    return str(path).replace("\\", "/")


_JS_TIER3_UNIT_TEST = r'''
const assert = require("assert");
const mod = require("__MOD_PATH__");

// UMD contract: module.exports (Node) and the browser global are the same API.
assert.strictEqual(globalThis.WolfeDenActionCardTier3, mod);
assert.strictEqual(mod.TIER3_BADGE_LABEL, "Tier-3 · Human Only");

// Classifier parity with task_ledger.is_tier3_card (same token set, same
// strict-boolean rules, booleans skipped for tier tokens).
const POSITIVES = [
  { tier: "tier3" }, { tier: "tier_3" }, { tier: "tier-3" }, { tier: "TIER_3" },
  { tier: " Tier-3 " }, { tier: 3 }, { tier: "3" },
  { approval_tier: "tier3" }, { approval_tier: 3 }, { approval_tier: "Tier_3" },
  { human_only: true }, { requires_human_approval: true },
  { meta: { tier3: true } },
  { kind: "action_card", status: "open", scope: "routine",
    meta: { tier3: true, recommended_option_id: "x" } },
];
const NEGATIVES = [
  {}, null, "tier3", [], 42,
  { tier: "routine" }, { tier: 2 }, { tier: 3.5 }, { tier: true }, { tier: false },
  { approval_tier: "2" },
  { human_only: "true" }, { human_only: 1 }, { human_only: false },
  { requires_human_approval: 1 }, { requires_human_approval: "yes" },
  { meta: {} }, { meta: { tier3: "yes" } }, { meta: null },
  { tier: "tier-4" }, { scope: "human" },
];
for (const c of POSITIVES) {
  assert.strictEqual(mod.isTier3Card(c), true, "expected tier3: " + JSON.stringify(c));
  assert.strictEqual(mod.normalizeCardTier(c), "tier3", JSON.stringify(c));
  // shouldSuppressAutoPick is ALWAYS true for a Tier-3 card.
  assert.strictEqual(mod.shouldSuppressAutoPick(c), true, JSON.stringify(c));
}
for (const c of NEGATIVES) {
  assert.strictEqual(mod.isTier3Card(c), false, "expected non-tier3: " + JSON.stringify(c));
  assert.strictEqual(mod.normalizeCardTier(c), "", JSON.stringify(c));
  assert.strictEqual(mod.shouldSuppressAutoPick(c), false, JSON.stringify(c));
}

// Badge HTML: one static, escaped pill (no DOM sinks inside the module).
assert.strictEqual(
  mod.renderTier3BadgeHtml(),
  '<span class="action-card-tier3-badge" role="note" title="Tier-3 · Human Only">Tier-3 · Human Only</span>'
);

console.log("TIER3_NODE_OK");
'''

_JS_CHUNK_WITH_MODULE = r'''
// Tier-3 module present: badge renders, chip suppressed, DOM loss zero.
clearActionCardStates();
const nowMs = Date.UTC(2026, 11, 31, 12, 0, 0);
const tier3Card = {
  id: "t3-chunk", title: "Approve secret rotation?", category: "decision",
  recommended_option_id: "approve",
  options: [{ id: "approve", label: "Approve rotation", reply_text: "Approved - rotate now" }],
  tier: "tier3",
};

// 1. The auto-pick chip state is suppressed for Tier-3 (both signatures).
const chip = getActionCardAutoChipState(tier3Card, {
  stateObj: null, autoEnabled: true, timeoutSec: 600,
  createdAtMs: nowMs - 48000, nowMs, cancelled: false,
});
assert.deepStrictEqual(chip, { visible: false, text: "", paused: false });
const chip2 = getActionCardAutoChipState({
  card: tier3Card, autoEnabled: true, timeoutSec: 600,
  createdAtMs: nowMs - 48000, nowMs,
});
assert.strictEqual(chip2.visible, false);

// 2. parseActionCardJson preserves the claims + the canonical flag.
const parsed = parseActionCardJson(JSON.stringify(tier3Card));
assert.strictEqual(parsed.ok, true);
assert.strictEqual(parsed.card.isTier3, true);
assert.strictEqual(parsed.card.tier, "tier3");
assert.strictEqual(parsed.card.human_only, false);
assert.strictEqual(parsed.card.requires_human_approval, false);

// 3. buildActionCardHtml: is-tier3 class + badge pill, no auto chip.
const html = buildActionCardHtml({
  rawCode: JSON.stringify(tier3Card), isClosed: true, threadId: "t-1",
  createdAtMs: nowMs, nowMs: nowMs + 10000, autoEnabled: true, timeoutSec: 600,
});
assert.ok(html.includes('class="action-card is-tier3"'), "is-tier3 class missing");
assert.ok(html.includes("action-card-tier3-badge"), "badge class missing");
assert.ok(html.includes("Tier-3 · Human Only"), "badge label missing");
assert.strictEqual(html.includes("action-card-auto-chip"), false, "Tier-3 must not render an auto chip");
assert.ok(html.includes("Approve secret rotation?"), "card title lost");
assert.ok(html.includes("data-action-card-option="), "option controls lost");

// 4. Non-Tier-3 control: rendering unchanged (zero DOM loss).
clearActionCardStates();
const plainCard = {
  id: "plain-chunk", title: "Pick rollout region?", category: "decision",
  recommended_option_id: "usw",
  options: [{ id: "usw", label: "us-west-2", reply_text: "Use us-west-2" }],
};
const html2 = buildActionCardHtml({
  rawCode: JSON.stringify(plainCard), isClosed: true, threadId: "t-1",
  createdAtMs: nowMs, nowMs: nowMs + 10000, autoEnabled: true, timeoutSec: 600,
});
assert.strictEqual(html2.includes("is-tier3"), false);
assert.strictEqual(html2.includes("action-card-tier3-badge"), false);
assert.ok(html2.includes("action-card-auto-chip"), "control card should still show the chip");
assert.ok(html2.includes('class="action-card"'), "control card classes unchanged");

console.log("TIER3_CHUNK_NODE_OK");
'''

_JS_CHUNK_WITHOUT_MODULE = r'''
// Graceful degradation: module absent -> card renders as non-Tier-3, the
// server hard-block (403 tier3_autopick_forbidden) stays authoritative.
const lsMap = new Map();
global.localStorage = {
  getItem: (k) => (lsMap.has(k) ? lsMap.get(k) : null),
  setItem: (k, v) => lsMap.set(k, String(v)),
  removeItem: (k) => lsMap.delete(k),
  clear: () => lsMap.clear(),
};
clearActionCardStates();
const nowMs = Date.UTC(2026, 11, 31, 12, 0, 0);
const tier3Raw = JSON.stringify({
  id: "t3-degrade", title: "Approve secret rotation?", category: "decision",
  recommended_option_id: "approve",
  options: [{ id: "approve", label: "Approve rotation", reply_text: "Approved" }],
  tier: "tier3",
});
const parsed = parseActionCardJson(tier3Raw);
assert.strictEqual(parsed.ok, true);
assert.strictEqual(parsed.card.isTier3, false);   // no module -> graceful
assert.strictEqual(parsed.card.tier, "tier3");    // claim preserved verbatim
const html = buildActionCardHtml({
  rawCode: tier3Raw, isClosed: true, threadId: "t-1",
  createdAtMs: nowMs, nowMs: nowMs + 10000, autoEnabled: true, timeoutSec: 600,
});
assert.strictEqual(html.includes("is-tier3"), false);
assert.strictEqual(html.includes("action-card-tier3-badge"), false);
assert.ok(html.includes("action-card-auto-chip"));
console.log("TIER3_CHUNK_DEGRADE_OK");
'''


def _chunk_harness(prefix_js: str, test_js: str) -> str:
    """Same extraction the existing auto-decision UI tests use, plus prefix."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    copy_start = html.index("const COPY_ICON_SVG =")
    copy_src = html[copy_start : html.index("\n", copy_start)]
    esc_src = html[html.index("function esc(str) {") : html.index("const ANSI_ESCAPE_RE")]
    hl_src = html[html.index("const _HL_KEYWORDS = new Set([") : html.index("window._onChatImgError = function")]
    card_src = html[html.index("function splitTableRow(") : html.index(_MARKER_REPORT_WIRING)]
    return "\n".join((prefix_js, copy_src, esc_src, hl_src, card_src, test_js))


def _run_node_script(script: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        runner = pathlib.Path(tmpdir) / "tier3_run.js"
        runner.write_text(script, encoding="utf-8", newline="\n")
        return subprocess.run(
            [shutil.which("node"), str(runner)], capture_output=True, text=True, timeout=120
        )


class TestTier3UiModule(unittest.TestCase):
    def test_module_passes_node_check(self):
        node = _node()
        if not node:
            self.skipTest("node not available on PATH")
        proc = subprocess.run([node, "--check", str(TIER3_JS)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_classifier_parity_badge_and_suppression(self):
        node = _node()
        if not node:
            self.skipTest("node not available on PATH")
        script = _JS_TIER3_UNIT_TEST.replace("__MOD_PATH__", _node_js_path(TIER3_JS))
        proc = _run_node_script(script)
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("TIER3_NODE_OK", proc.stdout)


class TestTier3UiStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.index_html = cls.index_bytes.decode("utf-8")
        cls.js_bytes = TIER3_JS.read_bytes()
        cls.css_bytes = TIER3_CSS.read_bytes()

    def test_module_files_lf_and_no_bom(self):
        for label, raw in (
            ("packages/wolfeden/js/action-card-tier3.js", self.js_bytes),
            ("packages/wolfeden/css/action-card-tier3.css", self.css_bytes),
        ):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{label} must not have a BOM")
            self.assertNotIn(b"\r\n", raw, f"{label} must use LF line endings")

    def test_index_html_wiring_needles(self):
        for needle in (
            '<link rel="stylesheet" href="/css/action-card-tier3.css">',
            '<script src="/js/action-card-tier3.js"></script>',
            "const _actionCardIsTier3 = (card) =>",
            "const _actionCardTier3Badge = () =>",
            "window.WolfeDenActionCardTier3",
            "tier: parsed.tier === undefined ? null : parsed.tier,",
            "approval_tier: parsed.approval_tier === undefined ? null : parsed.approval_tier,",
            "human_only: parsed.human_only === true,",
            "requires_human_approval: parsed.requires_human_approval === true,",
            "isTier3: _actionCardIsTier3(parsed),",
            'if (_actionCardIsTier3(c)) return { visible: false, text: "", paused: false };',
            "if (_actionCardIsTier3(card)) headRightHtml += _actionCardTier3Badge();",
            '(_actionCardIsTier3(card) ? " is-tier3" : "")',
            'if (cardEl.classList.contains("is-tier3")) continue;',
            'if (cardEl.classList && cardEl.classList.contains("is-tier3")) continue;',
        ):
            self.assertIn(needle, self.index_html, f"index.html missing {needle!r}")

    def test_css_is_theme_variable_safe(self):
        css = self.css_bytes.decode("utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertIn("var(--danger)", stripped)
        self.assertIn("var(--warn)", stripped)
        self.assertIsNone(
            re.search(r"#[0-9a-fA-F]{3,8}\b", stripped),
            "CSS must not hardcode hex colors outside comments (dark+light safety)",
        )
        self.assertIn(".action-card.is-tier3", stripped)
        self.assertIn(".action-card-tier3-badge", stripped)

    def test_chunk_with_module_renders_badge_and_suppresses_chip(self):
        node = _node()
        if not node:
            self.skipTest("node not available on PATH")
        prefix = (
            'const tier3mod = require("%s");\n'
            "global.window = { WolfeDenActionCardTier3: tier3mod };\n"
            "const lsMap = new Map();\n"
            "global.localStorage = {\n"
            "  getItem: (k) => (lsMap.has(k) ? lsMap.get(k) : null),\n"
            "  setItem: (k, v) => lsMap.set(k, String(v)),\n"
            "  removeItem: (k) => lsMap.delete(k),\n"
            "  clear: () => lsMap.clear(),\n"
            "};\n"
            'const assert = require("assert");\n'
        ) % _node_js_path(TIER3_JS)
        proc = _run_node_script(_chunk_harness(prefix, _JS_CHUNK_WITH_MODULE))
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("TIER3_CHUNK_NODE_OK", proc.stdout)

    def test_chunk_without_module_degrades_gracefully(self):
        node = _node()
        if not node:
            self.skipTest("node not available on PATH")
        # No global.window at all (the environment the existing Node chunk
        # suites run in): the index.html delegation consts (wp-06a.94) must
        # degrade to non-Tier-3 without throwing.
        prefix = 'const assert = require("assert");\n'
        proc = _run_node_script(_chunk_harness(prefix, _JS_CHUNK_WITHOUT_MODULE))
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("TIER3_CHUNK_DEGRADE_OK", proc.stdout)


# ---------------------------------------------------------------------------
# 6. Docs / skills sync
# ---------------------------------------------------------------------------


class TestTier3DocsSync(unittest.TestCase):
    DOC_NEEDLES = {
        SKILL_MD: [
            "Tier-3 · Human Only",
            "tier3_autopick_forbidden",
            "even when Auto Decision-Card Mode is globally enabled",
            "| `tier` / `approval_tier` |",
            "| `human_only` / `requires_human_approval` |",
        ],
        AGENTS_MD: [
            "Tier-3 · Human Only",
            "403 tier3_autopick_forbidden",
            "Auto Decision-Card Mode ON",
        ],
        GUIDE_HTML: [
            "tier3_autopick_forbidden",
            "Human Only",
            'tier: "tier3"',
        ],
        GUIDE_APP_JS: [
            "Tier-3 · Human Only",
            "tier3_autopick_forbidden",
        ],
        GLOSSARY_MD: [
            "Tier-3 · Human Only",
            "tier3_autopick_forbidden",
            "globally ON",
        ],
        FAQ_MD: [
            "Tier-3 · Human Only",
            "tier3_autopick_forbidden",
            "Auto Decision-Card Mode ON",
        ],
    }

    def test_every_doc_documents_badge_and_403_block(self):
        for path, needles in self.DOC_NEEDLES.items():
            text = path.read_text(encoding="utf-8")
            for needle in needles:
                self.assertIn(needle, text, f"{path.name} missing {needle!r}")

    def test_doc_files_lf_and_no_bom(self):
        for path in self.DOC_NEEDLES:
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_agents_md_stays_under_byte_budget(self):
        raw = AGENTS_MD.read_bytes()
        self.assertLess(len(raw), 24576, f"AGENTS.md is {len(raw)} bytes (budget 24576)")


if __name__ == "__main__":
    unittest.main(verbosity=2)