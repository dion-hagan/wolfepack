#!/usr/bin/env python3
"""Hermetic HTTP tests for the wp-36c.8 M3 decision-cascade HTTP routes.

Boots a real WolfeDen server on an ephemeral port inside the throwaway test
sandbox (no live state, no network) and exercises the three extracted routes
end to end:

* auth matrix: 401 for unauthenticated and invalid-bearer callers; 403
  ``pup_forbidden`` for Pups on the audit; 403 ``alpha_only`` for Pups/Betas
  on escalate; 403 ``den_lead_or_human_required`` for a Project Alpha on
  reconcile; 403 ``cross_project_denied`` for cross-project audit and
  escalate (without leaking the other project's record); fail-closed 403 for
  an unscoped agent on the audit;
* ``GET /api/decisions/audit``: Human/Den-Lead aggregate (den scope) with
  project/status/scope/urgency filters; the project-scoped Alpha fenced to
  its own project; invalid status 400;
* ``POST /api/decisions/escalate``: one audited #den inbox memo persisted
  (subject/body/kind/priority/from-stamps/refs); idempotent retry (exact-id
  and creation pair-dedup) with zero double-memo; ``force`` re-memo; the
  alpha-only tier gate; routine/resolved fail-closed 400; missing identity
  400; unknown id 404; ledger escalation metadata; demo-mode refusal;
* ``POST /api/decisions/<id>/reconcile``: the strictly den-lead/human gate;
  exact-ID durable resolution; rotated live-leaf relay delivery; the actor
  derived from the caller (a payload-supplied role is ignored); dead leaf
  resolves without wake; duplicate replay with zero double-wake; 404/400
  refusals; a raising delivery helper never rolls back the durable
  resolution; demo-mode refusal.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import get_sandbox_root, install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import decision_cascade as _dc  # noqa: E402
import server as _server  # noqa: E402
import task_ledger as _tl  # noqa: E402

# --- seeded fixtures (deterministic; no private names or paths) -----------------

PROJECT_A = "proj_alpha"
PROJECT_B = "proj_beta"
THREAD_A = "harness:t-alpha-a-thread"
THREAD_B = "harness:t-beta-b-thread"
THREAD_LEAF = "harness:t-alpha-a-leaf"  # stubbed live leaf target
TID_ALPHA_A = "harness:t-alpha-a"
TID_PUP = "harness:t-pup-a"
TID_BETA = "harness:t-beta-a"
TID_UNSCOPED = "harness:t-unscoped"
TID_DEN_LEAD = "harness:t-den-lead"
CARD_KEY_ONE = "ceo:deploy-window"
CARD_KEY_TWO = "ceo:theme-default"
CARD_KEY_THREE = "ceo:rollout-plan"
BEAD_ONE = "wp-36c.8"
UNKNOWN_CID = "cmt_0000000000"


def _decode_body(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"raw": raw.decode("utf-8", "replace")}


class _DecisionCascadeHttpTestCase(unittest.TestCase):
    """Boots one hermetic WolfeDen server per test inside the sandbox."""

    def setUp(self):
        root = get_sandbox_root()
        self.assertIsNotNone(root, "install_test_sandbox() must have run at import")
        # Per-test ledger through the env override (resolve_ledger_path reads
        # it per call, so the in-process server and the test share it).
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self._prev_ledger_env = os.environ.get(_tl.LEDGER_PATH_ENV)
        os.environ[_tl.LEDGER_PATH_ENV] = str(pathlib.Path(tmp.name) / "task-ledger.jsonl")
        self.addCleanup(self._restore_ledger_env)
        # Fresh bridge / den-lead / token state for this test.
        self.den_inbox_path = root / ".wolfepack" / "projects" / "den" / "inbox.json"
        self.den_inbox_path.unlink(missing_ok=True)
        self.den_lead_path = root / ".wolfepack" / "den-lead.json"
        self.den_lead_path.unlink(missing_ok=True)
        (root / ".wolfepack" / "runtime-tokens.json").unlink(missing_ok=True)
        _server._reset_runtime_tokens_cache()
        self.addCleanup(setattr, _server, "DEMO_MODE", _server.DEMO_MODE)
        self.addCleanup(
            setattr,
            _server,
            "_deliver_bridge_message_to_thread",
            _server._deliver_bridge_message_to_thread,
        )
        self._start_server()

    def _restore_ledger_env(self):
        if self._prev_ledger_env is None:
            os.environ.pop(_tl.LEDGER_PATH_ENV, None)
        else:
            os.environ[_tl.LEDGER_PATH_ENV] = self._prev_ledger_env

    def _start_server(self):
        httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % httpd.server_address[1]
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self.addCleanup(self._stop_server, httpd, thread)

    @staticmethod
    def _stop_server(httpd, thread):
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    # --- request helpers -------------------------------------------------------

    def _request(self, method, path, payload=None, headers=None, timeout=30):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        hdrs = dict(headers or {})
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=hdrs, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, _decode_body(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, _decode_body(exc.read())

    def _human_headers(self):
        return {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}

    def _agent_headers(self, tid, *, tier=None, project_id=None, alpha_handle=None):
        token = _server._issue_thread_token(
            tid, tier=tier, project_id=project_id, alpha_handle=alpha_handle
        )
        return {"Authorization": "Bearer " + token}

    def _den_lead_headers(self, tid=TID_DEN_LEAD, handle="sara"):
        self.den_lead_path.parent.mkdir(parents=True, exist_ok=True)
        self.den_lead_path.write_text(
            json.dumps({"alpha_handle": handle, "thread_id": tid}), encoding="utf-8"
        )
        return self._agent_headers(tid, tier="den_lead", alpha_handle=handle)

    # --- seeding / inspection helpers -------------------------------------------

    def _seed_decision(self, **overrides):
        """Seed one durable decision record into the per-test ledger."""
        kwargs = dict(
            title="Deploy window?",
            project_id=PROJECT_A,
            thread_id=THREAD_A,
            card_key=CARD_KEY_ONE,
            bead_ids=[BEAD_ONE],
            scope="human",
            urgency="high",
        )
        kwargs.update(overrides)
        return _dc.dedup_or_record_decision(**kwargs)["record"]

    def _den_inbox(self):
        if not self.den_inbox_path.is_file():
            return []
        raw = json.loads(self.den_inbox_path.read_text(encoding="utf-8"))
        messages = raw.get("messages") if isinstance(raw, dict) else raw
        return [m for m in (messages or []) if isinstance(m, dict)]

    def _stub_leaf_resolver(self, leaf):
        """Patch the M1 leaf resolver; returns the list of origin threads seen."""
        calls = []

        def _stub(thread_id, *, srv=None):
            calls.append(thread_id)
            return leaf

        orig = _tl.resolve_live_leaf_thread_id
        setattr(_tl, "resolve_live_leaf_thread_id", _stub)
        self.addCleanup(setattr, _tl, "resolve_live_leaf_thread_id", orig)
        return calls

    def _stub_delivery(self, error=None):
        """Patch the server delivery helper; returns the list of (tid, msg)."""
        calls = []

        def _stub(thread_id, message_text, **kwargs):
            if error is not None:
                raise error
            calls.append((thread_id, message_text))
            return (True, "")

        orig = _server._deliver_bridge_message_to_thread
        setattr(_server, "_deliver_bridge_message_to_thread", _stub)
        self.addCleanup(setattr, _server, "_deliver_bridge_message_to_thread", orig)
        return calls


# ---------------------------------------------------------------------------
# Auth matrix
# ---------------------------------------------------------------------------


class DecisionCascadeAuthMatrixTests(_DecisionCascadeHttpTestCase):
    def test_unauthenticated_get_audit_401(self):
        status, body = self._request("GET", "/api/decisions/audit")
        self.assertEqual(status, 401)
        self.assertFalse(body.get("ok"))

    def test_invalid_bearer_get_audit_401(self):
        headers = {"Authorization": "Bearer " + "ab" * 32}
        status, body = self._request("GET", "/api/decisions/audit", headers=headers)
        self.assertEqual(status, 401)
        self.assertFalse(body.get("ok"))

    def test_unauthenticated_post_escalate_401(self):
        status, body = self._request("POST", "/api/decisions/escalate", {"title": "x"})
        self.assertEqual(status, 401)
        self.assertFalse(body.get("ok"))

    def test_pup_post_escalate_403_alpha_only(self):
        headers = self._agent_headers(TID_PUP, tier="pup", project_id=PROJECT_A)
        status, body = self._request(
            "POST", "/api/decisions/escalate", {"commitment_id": UNKNOWN_CID}, headers
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "alpha_only")

    def test_beta_post_escalate_403_alpha_only(self):
        headers = self._agent_headers(TID_BETA, tier="beta", project_id=PROJECT_A)
        status, body = self._request(
            "POST", "/api/decisions/escalate", {"commitment_id": UNKNOWN_CID}, headers
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "alpha_only")

    def test_pup_get_audit_403_pup_forbidden(self):
        headers = self._agent_headers(TID_PUP, tier="pup", project_id=PROJECT_A)
        status, body = self._request("GET", "/api/decisions/audit", headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "pup_forbidden")

    def test_unscoped_agent_get_audit_403(self):
        headers = self._agent_headers(TID_UNSCOPED, tier="alpha")
        status, body = self._request("GET", "/api/decisions/audit", headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "den_lead_or_project_alpha_required")

    def test_project_alpha_post_reconcile_403(self):
        headers = self._agent_headers(TID_ALPHA_A, tier="alpha", project_id=PROJECT_A)
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % UNKNOWN_CID,
            {"answer_text": "go"},
            headers,
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "den_lead_or_human_required")

    def test_cross_project_audit_403(self):
        headers = self._agent_headers(TID_ALPHA_A, tier="alpha", project_id=PROJECT_A)
        status, body = self._request(
            "GET", "/api/decisions/audit?project_id=" + PROJECT_B, headers=headers
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "cross_project_denied")

    def test_cross_project_escalate_403_without_leak(self):
        rec_b = self._seed_decision(
            title="SECRET B rollout",
            project_id=PROJECT_B,
            thread_id=THREAD_B,
            card_key=CARD_KEY_TWO,
        )
        cid_b = rec_b["id"]
        headers = self._agent_headers(TID_ALPHA_A, tier="alpha", project_id=PROJECT_A)
        status, body = self._request(
            "POST", "/api/decisions/escalate", {"commitment_id": cid_b}, headers
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "cross_project_denied")
        dumped = json.dumps(body)
        self.assertNotIn("SECRET B rollout", dumped)
        self.assertNotIn(cid_b, dumped)


# ---------------------------------------------------------------------------
# GET /api/decisions/audit
# ---------------------------------------------------------------------------


class DecisionCascadeAuditRouteTests(_DecisionCascadeHttpTestCase):
    def test_human_aggregate_audit_sees_every_project(self):
        self._seed_decision()
        self._seed_decision(
            title="Theme default?",
            project_id=PROJECT_B,
            thread_id=THREAD_B,
            card_key=CARD_KEY_TWO,
        )
        status, body = self._request(
            "GET", "/api/decisions/audit", headers=self._human_headers()
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body.get("caller_scope"), "den")
        self.assertEqual(body.get("count"), 2)
        projects = {d.get("project_id") for d in body.get("decisions", [])}
        self.assertEqual(projects, {PROJECT_A, PROJECT_B})

    def test_den_lead_aggregate_audit(self):
        self._seed_decision()
        self._seed_decision(
            title="Rollout plan?",
            project_id=PROJECT_B,
            thread_id=THREAD_B,
            card_key=CARD_KEY_THREE,
        )
        status, body = self._request(
            "GET", "/api/decisions/audit", headers=self._den_lead_headers()
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("caller_scope"), "den")
        self.assertEqual(body.get("count"), 2)

    def test_den_lead_audit_project_filter(self):
        self._seed_decision()
        self._seed_decision(
            title="Rollout plan?",
            project_id=PROJECT_B,
            thread_id=THREAD_B,
            card_key=CARD_KEY_THREE,
        )
        status, body = self._request(
            "GET",
            "/api/decisions/audit?project_id=" + PROJECT_A,
            headers=self._den_lead_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("count"), 1)
        self.assertEqual(body["decisions"][0]["project_id"], PROJECT_A)

    def test_project_alpha_sees_only_own_project(self):
        self._seed_decision()
        self._seed_decision(title="Theme default?", card_key=CARD_KEY_TWO)
        self._seed_decision(
            title="Rollout plan?",
            project_id=PROJECT_B,
            thread_id=THREAD_B,
            card_key=CARD_KEY_THREE,
        )
        headers = self._agent_headers(TID_ALPHA_A, tier="alpha", project_id=PROJECT_A)
        status, body = self._request("GET", "/api/decisions/audit", headers=headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("caller_scope"), "project")
        self.assertEqual(body.get("count"), 2)
        for dec in body.get("decisions", []):
            self.assertEqual(dec.get("project_id"), PROJECT_A)

    def test_audit_status_filter_default_open(self):
        rec_open = self._seed_decision()
        rec_done = self._seed_decision(title="Theme default?", card_key=CARD_KEY_TWO)
        _tl.update_commitment(rec_done["id"], status="resolved", resolution="shipped default")
        headers = self._human_headers()
        status, body = self._request("GET", "/api/decisions/audit", headers=headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("count"), 1)
        self.assertEqual(body["decisions"][0]["id"], rec_open["id"])
        status, body = self._request(
            "GET", "/api/decisions/audit?status=resolved", headers=headers
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("count"), 1)
        self.assertEqual(body["decisions"][0]["id"], rec_done["id"])
        status, body = self._request("GET", "/api/decisions/audit?status=all", headers=headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("count"), 2)

    def test_audit_scope_and_urgency_filters(self):
        self._seed_decision(scope="routine", urgency="low", card_key=CARD_KEY_ONE)
        self._seed_decision(
            title="Theme default?",
            card_key=CARD_KEY_TWO,
            scope="human",
            urgency="high",
        )
        status, body = self._request(
            "GET",
            "/api/decisions/audit?scope=human&urgency=high",
            headers=self._human_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("count"), 1)
        self.assertEqual(body["decisions"][0]["card_key"], CARD_KEY_TWO)

    def test_audit_invalid_status_400(self):
        status, body = self._request(
            "GET", "/api/decisions/audit?status=bogus", headers=self._human_headers()
        )
        self.assertEqual(status, 400)
        self.assertFalse(body.get("ok"))


# ---------------------------------------------------------------------------
# POST /api/decisions/escalate
# ---------------------------------------------------------------------------


class DecisionCascadeEscalateRouteTests(_DecisionCascadeHttpTestCase):
    def _create_body(self, **overrides):
        body = {
            "title": "Rollout plan?",
            "project_id": PROJECT_A,
            "thread_id": THREAD_A,
            "card_key": CARD_KEY_THREE,
            "scope": "human",
            "urgency": "high",
            "options": ["ship now", "ship next week"],
            "recommendation": "ship now",
            "bead_ids": [BEAD_ONE],
            "summary": "CEO must pick the rollout window.",
            "deadline": "2026-12-30",
            "reply_route": "#den",
        }
        body.update(overrides)
        return body

    def test_create_fields_post_den_memo(self):
        status, body = self._request(
            "POST",
            "/api/decisions/escalate",
            self._create_body(),
            self._human_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertFalse(body.get("already_escalated"))
        cid = body.get("commitment_id", "")
        self.assertTrue(cid.startswith("cmt_"))
        bridge_id = body.get("bridge_id", "")
        self.assertTrue(bridge_id.startswith("brg_"))
        env = body.get("envelope", {})
        self.assertEqual(env.get("target"), "den")
        self.assertEqual(env.get("schema_version"), 1)
        self.assertEqual(env.get("scope"), "human")
        self.assertEqual(env.get("title"), "Rollout plan?")
        self.assertEqual(env.get("from_project_id"), PROJECT_A)
        self.assertEqual(env.get("source_thread"), THREAD_A)
        self.assertEqual(env.get("options"), ["ship now", "ship next week"])
        self.assertEqual(env.get("recommendation"), "ship now")
        self.assertEqual(env.get("urgency"), "high")
        self.assertIn(BEAD_ONE, env.get("bead_ids", []))
        # One audited memo landed on the #den inbox.
        inbox = self._den_inbox()
        self.assertEqual(len(inbox), 1)
        memo = inbox[0]
        self.assertEqual(memo.get("mode"), "inbox")
        self.assertEqual(memo.get("kind"), "question")
        self.assertEqual(memo.get("priority"), "high")
        self.assertEqual(memo.get("to_project_id"), "den")
        # The human sender carries no project/thread stamp (bridge convention:
        # an empty from_project_id means a human/top-level sender); the
        # decision's project lives in the envelope and the memo body.
        self.assertEqual(memo.get("from_project_id"), "")
        self.assertEqual(memo.get("from_thread_id"), "")
        self.assertIn("Project: " + PROJECT_A, memo.get("body", ""))
        self.assertIn(cid, memo.get("subject", ""))
        self.assertIn("Rollout plan?", memo.get("subject", ""))
        self.assertIn(cid, memo.get("body", ""))
        self.assertIn("ship now", memo.get("body", ""))
        self.assertIn(BEAD_ONE, memo.get("refs", []))
        self.assertEqual(memo.get("status"), "unread")
        # The ledger record is stamped with the escalation and stays open.
        rec = _tl.get_commitment(cid)
        self.assertEqual(rec.get("status"), "open")
        self.assertTrue(rec["meta"].get("escalated_to_den_at"))
        self.assertEqual(rec["meta"].get("escalation_bridge_id"), bridge_id)

    def test_retry_by_commitment_id_is_idempotent(self):
        headers = self._human_headers()
        status, first = self._request(
            "POST", "/api/decisions/escalate", self._create_body(), headers
        )
        self.assertEqual(status, 200, first)
        cid = first["commitment_id"]
        status, second = self._request(
            "POST", "/api/decisions/escalate", {"commitment_id": cid}, headers
        )
        self.assertEqual(status, 200, second)
        self.assertTrue(second.get("already_escalated"))
        self.assertEqual(second.get("bridge_id"), first.get("bridge_id"))
        self.assertEqual(second.get("commitment_id"), cid)
        self.assertEqual(len(self._den_inbox()), 1)  # never double-spams #den

    def test_creation_retry_dedups_to_the_same_record(self):
        headers = self._human_headers()
        status, first = self._request(
            "POST", "/api/decisions/escalate", self._create_body(), headers
        )
        self.assertEqual(status, 200, first)
        status, second = self._request(
            "POST", "/api/decisions/escalate", self._create_body(), headers
        )
        self.assertEqual(status, 200, second)
        self.assertEqual(second.get("commitment_id"), first.get("commitment_id"))
        self.assertTrue(second.get("already_escalated"))
        self.assertEqual(len(self._den_inbox()), 1)

    def test_alpha_escalates_own_project_record(self):
        rec = self._seed_decision()
        headers = self._agent_headers(
            TID_ALPHA_A, tier="alpha", project_id=PROJECT_A, alpha_handle="rio"
        )
        status, body = self._request(
            "POST", "/api/decisions/escalate", {"commitment_id": rec["id"]}, headers
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("already_escalated"))
        inbox = self._den_inbox()
        self.assertEqual(len(inbox), 1)
        memo = inbox[0]
        self.assertEqual(memo.get("from_project_id"), PROJECT_A)
        self.assertEqual(memo.get("from_thread_id"), TID_ALPHA_A)
        self.assertEqual(memo.get("from_alpha_handle"), "rio")

    def test_routine_record_refused_400(self):
        status, body = self._request(
            "POST",
            "/api/decisions/escalate",
            self._create_body(scope="routine"),
            self._human_headers(),
        )
        self.assertEqual(status, 400)
        self.assertFalse(body.get("ok"))
        self.assertEqual(self._den_inbox(), [])

    def test_resolved_record_refused_400(self):
        rec = self._seed_decision()
        _tl.update_commitment(rec["id"], status="resolved", resolution="decided earlier")
        status, body = self._request(
            "POST",
            "/api/decisions/escalate",
            {"commitment_id": rec["id"]},
            self._human_headers(),
        )
        self.assertEqual(status, 400)
        self.assertFalse(body.get("ok"))
        self.assertEqual(self._den_inbox(), [])

    def test_missing_identity_refused_400(self):
        headers = self._human_headers()
        status, _ = self._request("POST", "/api/decisions/escalate", {}, headers)
        self.assertEqual(status, 400)
        status, _ = self._request(
            "POST", "/api/decisions/escalate", {"title": "   "}, headers
        )
        self.assertEqual(status, 400)

    def test_unknown_commitment_404(self):
        status, body = self._request(
            "POST",
            "/api/decisions/escalate",
            {"commitment_id": UNKNOWN_CID},
            self._human_headers(),
        )
        self.assertEqual(status, 404)
        self.assertEqual(body.get("code"), "not_found")

    def test_force_posts_a_second_memo(self):
        headers = self._human_headers()
        status, first = self._request(
            "POST", "/api/decisions/escalate", self._create_body(), headers
        )
        self.assertEqual(status, 200, first)
        cid = first["commitment_id"]
        status, second = self._request(
            "POST",
            "/api/decisions/escalate",
            {"commitment_id": cid, "force": True},
            headers,
        )
        self.assertEqual(status, 200, second)
        self.assertFalse(second.get("already_escalated"))
        self.assertNotEqual(second.get("bridge_id"), first.get("bridge_id"))
        self.assertEqual(len(self._den_inbox()), 2)
        rec = _tl.get_commitment(cid)
        self.assertEqual(rec["meta"].get("escalation_bridge_id"), second.get("bridge_id"))

    def test_demo_mode_refuses_403(self):
        orig = _server.DEMO_MODE
        setattr(_server, "DEMO_MODE", True)
        self.addCleanup(setattr, _server, "DEMO_MODE", orig)
        status, body = self._request(
            "POST", "/api/decisions/escalate", self._create_body(), self._human_headers()
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "demo_mode")
        self.assertEqual(self._den_inbox(), [])

    def test_unknown_namespace_post_404(self):
        headers = self._human_headers()
        status, _ = self._request("POST", "/api/decisions/nope", {}, headers)
        self.assertEqual(status, 404)
        status, _ = self._request("POST", "/api/decisions/escalate/extra", {}, headers)
        self.assertEqual(status, 404)


# ---------------------------------------------------------------------------
# POST /api/decisions/<commitment_id>/reconcile
# ---------------------------------------------------------------------------


class DecisionCascadeReconcileRouteTests(_DecisionCascadeHttpTestCase):
    def test_den_lead_reconciles_exact_id_and_relays_to_live_leaf(self):
        rec = self._seed_decision()
        cid = rec["id"]
        resolver_calls = self._stub_leaf_resolver(THREAD_LEAF)
        delivery_calls = self._stub_delivery()
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % cid,
            {"answer_text": "Ship it Thursday.", "chosen_option": "thursday"},
            self._den_lead_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertTrue(body.get("reconciled"))
        self.assertFalse(body.get("already_resolved"))
        self.assertTrue(body.get("should_wake"))
        self.assertEqual(body.get("target_thread_id"), THREAD_LEAF)
        self.assertTrue(body.get("relay_delivered"))
        # The origin thread was resolved to its (possibly rotated) live leaf.
        self.assertEqual(resolver_calls, [THREAD_A])
        self.assertEqual(len(delivery_calls), 1)
        tid, message = delivery_calls[0]
        self.assertEqual(tid, THREAD_LEAF)
        self.assertIn(cid, message)
        rec_after = _tl.get_commitment(cid)
        self.assertEqual(rec_after.get("status"), "resolved")
        self.assertEqual(rec_after.get("resolution"), "Ship it Thursday.")
        self.assertEqual(rec_after["meta"].get("resolved_by"), "den_lead")
        self.assertEqual(rec_after["meta"].get("answer_text"), "Ship it Thursday.")
        self.assertEqual(rec_after["meta"].get("chosen_option"), "thursday")

    def test_human_actor_is_derived_not_trusted_from_payload(self):
        rec = self._seed_decision()
        self._stub_leaf_resolver("")  # dead leaf: nothing to deliver
        delivery_calls = self._stub_delivery()
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % rec["id"],
            {"answer_text": "Yes.", "actor": "den_lead"},  # spoofed role: ignored
            self._human_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("reconciled"))
        self.assertFalse(body.get("should_wake"))
        self.assertFalse(body.get("relay_delivered"))
        self.assertEqual(delivery_calls, [])
        rec_after = _tl.get_commitment(rec["id"])
        self.assertEqual(rec_after["meta"].get("resolved_by"), "human")

    def test_dead_leaf_resolves_without_wake(self):
        rec = self._seed_decision()
        self._stub_leaf_resolver("")
        delivery_calls = self._stub_delivery()
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % rec["id"],
            {"answer_text": "Ship it."},
            self._den_lead_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("reconciled"))
        self.assertFalse(body.get("should_wake"))
        self.assertEqual(body.get("target_thread_id"), "")
        self.assertFalse(body.get("relay_delivered"))
        self.assertEqual(delivery_calls, [])
        self.assertEqual(_tl.get_commitment(rec["id"]).get("status"), "resolved")

    def test_duplicate_replay_wakes_nothing_a_second_time(self):
        rec = self._seed_decision()
        self._stub_leaf_resolver(THREAD_LEAF)
        delivery_calls = self._stub_delivery()
        headers = self._den_lead_headers()
        path = "/api/decisions/%s/reconcile" % rec["id"]
        status, first = self._request("POST", path, {"answer_text": "Ship it."}, headers)
        self.assertEqual(status, 200, first)
        self.assertTrue(first.get("should_wake"))
        self.assertTrue(first.get("relay_delivered"))
        first_resolved_at = _tl.get_commitment(rec["id"]).get("resolved_at")
        status, second = self._request("POST", path, {"answer_text": "Ship it."}, headers)
        self.assertEqual(status, 200, second)
        self.assertFalse(second.get("reconciled"))
        self.assertTrue(second.get("already_resolved"))
        self.assertFalse(second.get("should_wake"))
        self.assertEqual(second.get("target_thread_id"), "")
        self.assertFalse(second.get("relay_delivered"))
        self.assertEqual(len(delivery_calls), 1)  # zero double-wake
        self.assertEqual(
            _tl.get_commitment(rec["id"]).get("resolved_at"), first_resolved_at
        )

    def test_unknown_commitment_404(self):
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % UNKNOWN_CID,
            {"answer_text": "Ship it."},
            self._den_lead_headers(),
        )
        self.assertEqual(status, 404)
        self.assertEqual(body.get("code"), "not_found")

    def test_missing_answer_refused_400(self):
        rec = self._seed_decision()
        headers = self._den_lead_headers()
        path = "/api/decisions/%s/reconcile" % rec["id"]
        status, body = self._request("POST", path, {"answer_text": "   "}, headers)
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "empty_answer")
        status, body = self._request("POST", path, {"chosen_option": "thursday"}, headers)
        self.assertEqual(status, 400)
        self.assertEqual(_tl.get_commitment(rec["id"]).get("status"), "open")

    def test_delivery_failure_never_rolls_back_the_resolution(self):
        rec = self._seed_decision()
        self._stub_leaf_resolver(THREAD_LEAF)
        self._stub_delivery(error=RuntimeError("relay boom"))
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % rec["id"],
            {"answer_text": "Ship it."},
            self._den_lead_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("reconciled"))
        self.assertFalse(body.get("relay_delivered"))
        self.assertEqual(_tl.get_commitment(rec["id"]).get("status"), "resolved")

    def test_real_delivery_helper_missing_session_fails_closed(self):
        rec = self._seed_decision()
        self._stub_leaf_resolver(THREAD_LEAF)  # no delivery stub: the real helper runs
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % rec["id"],
            {"answer_text": "Ship it."},
            self._den_lead_headers(),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("reconciled"))
        # The stubbed leaf thread has no live session: delivery fails closed.
        self.assertFalse(body.get("relay_delivered"))
        self.assertEqual(_tl.get_commitment(rec["id"]).get("status"), "resolved")

    def test_demo_mode_refuses_403(self):
        rec = self._seed_decision()
        orig = _server.DEMO_MODE
        setattr(_server, "DEMO_MODE", True)
        self.addCleanup(setattr, _server, "DEMO_MODE", orig)
        status, body = self._request(
            "POST",
            "/api/decisions/%s/reconcile" % rec["id"],
            {"answer_text": "Ship it."},
            self._den_lead_headers(),
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "demo_mode")
        self.assertEqual(_tl.get_commitment(rec["id"]).get("status"), "open")


if __name__ == "__main__":
    unittest.main()