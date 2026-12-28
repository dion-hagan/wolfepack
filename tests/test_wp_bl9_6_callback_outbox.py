"""wp-bl9.6 M3a: durable child callback routing/outbox — hermetic tests.

Branch ``beta/wp-bl9-6-retirement``. Component-only slice: NO actual
server.py / thread_rotation.py hooks (bootstrap PR2 coordination required
before wiring). Covers:

  A. Pure routing decisions (:func:`callback_outbox.route_child_callback`):
     ordinary legitimate Beta/Pup/standby and active parents UNCHANGED;
     retired same-seat rotation -> verified leaf; drained former lead ->
     verified same-project active successor ONLY; unavailable/corrupt/
     ambiguous evidence -> durable hold (never a stale wake, never
     cross-project); opt-out skip; busy target deferral; stable normalized
     dedup id; B1 project isolation (immutable child declaration vs injected
     record — mismatch holds BEFORE routing); finished_at identity validation.
  B. Durable record lifecycle (:class:`callback_outbox.CallbackOutbox` on a
     per-test tempdir path): two late Beta callbacks; dedup id independent of
     parent reroutes; repeat delivery / restart replay / receipt ack;
     duplicate and CONCURRENT duplicate enqueues; successor unavailable then
     recovered; busy successor deferral; held record re-routed when evidence
     recovers; corrupt / unsupported-version document fails loudly; explicit
     path required (no live default); opt-out never persisted;
     provenance/message/status preserved AND refreshed on change; B2
     delivery lifecycle (crashed-claim orphan TTL reclaim + FRESH re-route
     before re-claim, cutover target change never claimed from a stale
     target, ack requires a valid current receipt, two instances sharing
     one per-path lock); R1 project affinity (immutable effective anchor:
     foreign or recordless evidence leaves a scoped record untouched, a
     bare scope is judged by bare evidence only); R2 inert missing-stamp
     hold dropped on retry with audit (repeated retries idempotent; a
     corrected re-enqueue yields exactly ONE deliverable record).

The live-evidence shapes mirror the M3a brief: both Betas remained parented
to the retired Neon lead despite the GPT primary (drained-successor tests),
and the Halo archived root with its idle unarchived leaf (rotation-leaf
tests). The router itself is pure: dict evidence only. Every store fixture
lives in a per-test ``tempfile.TemporaryDirectory`` with
``tests._isolation.install_test_sandbox()``; live ``~/.wolfepack`` /
``~/.claude`` state is never read or mutated.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import callback_outbox as co  # noqa: E402
import seat_authority as sa  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _seat(handle: str, thread: str) -> dict:
    return {"handle": handle, "thread_id": thread, "role": "alpha"}


def _halo_project() -> dict:
    """pack_codex active primary (lead + seat on the Halo root) + pack_neon standby."""
    return {
        "id": "proj_halo", "name": "Halo", "primary_pack_id": "pack_codex",
        "packs": [
            {"id": "pack_codex", "state": "active", "priority": 1,
             "lead_alpha_handle": "halo-lead", "lead_thread_id": "harness:halo-root",
             "domain_alphas": [_seat("halo-lead", "harness:halo-root")]},
            {"id": "pack_neon", "state": "standby", "priority": 2,
             "lead_alpha_handle": "neon-lead", "lead_thread_id": "harness:neon-t"},
        ],
        "thread_packs": {"harness:halo-root": "pack_codex", "harness:neon-t": "pack_neon"},
    }


def _halo_sessions(*, root_archived: bool = True, root_rotated: bool = True,
                   leaf_status: str = "idle") -> list:
    """The live-evidence Halo shape: archived root rotated to an idle
    unarchived leaf, plus the standby neon thread."""
    root = {"id": "harness:halo-root", "status": "idle", "pack_id": "codex",
            "project_id": "proj_halo"}
    if root_archived:
        root["archived"] = True
    if root_rotated:
        root["rotated_to"] = "harness:halo-leaf"
    return [
        root,
        {"id": "harness:halo-leaf", "status": leaf_status, "archived": False,
         "pack_id": "codex", "project_id": "proj_halo"},
        {"id": "harness:neon-t", "status": "idle", "archived": False,
         "pack_id": "codex", "project_id": "proj_halo"},
    ]


def _drained_project() -> dict:
    """The live-evidence cutover shape: Neon drained (quota_exhausted), the
    GPT Pack the active primary."""
    return {
        "id": "proj_halo", "name": "Halo", "primary_pack_id": "pack_gpt",
        "packs": [
            {"id": "pack_gpt", "state": "active", "priority": 1,
             "lead_alpha_handle": "gpt-lead", "lead_thread_id": "harness:gpt-root",
             "domain_alphas": [_seat("gpt-lead", "harness:gpt-root")]},
            {"id": "pack_neon", "state": "quota_exhausted", "priority": 2,
             "lead_alpha_handle": "neon-lead", "lead_thread_id": "harness:neon-root"},
        ],
        "thread_packs": {"harness:gpt-root": "pack_gpt", "harness:neon-root": "pack_neon"},
    }


def _drained_sessions(*, gpt_status: str = "idle", gpt_archived: bool = False,
                      gpt_declared: str = "proj_halo") -> list:
    neon = {"id": "harness:neon-root", "status": "idle", "archived": False,
            "pack_id": "codex", "project_id": "proj_halo"}
    gpt = {"id": "harness:gpt-root", "status": gpt_status, "archived": gpt_archived,
           "pack_id": "codex"}
    if gpt_declared:
        gpt["project_id"] = gpt_declared
    return [neon, gpt]


def _child(child_id: str, parent_id: str, *, turn=1,
           fin: str = "2026-12-23T10:00:00Z", **extra) -> dict:
    rec = {"child_id": child_id, "parent_id": parent_id, "turn_seq": turn,
           "finished_at": fin, "message": "[Beta Completed] %s" % child_id,
           "status": "done", "sender": "beta_callback"}
    rec.update(extra)
    return rec


def _route(project, sessions, child, **kw):
    return co.route_child_callback(project, sessions, child, **kw)


class _StoreMixin:
    """Per-test tempdir outbox path (explicit injected path, no live state)."""

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="cb-outbox-")
        self.addCleanup(td.cleanup)
        self.store_dir = pathlib.Path(td.name)
        self.path = self.store_dir / "callback-outbox.json"
        self.store = co.CallbackOutbox(self.path)

    def _records(self):
        return self.store.snapshot()

    def _backdate_claim(self, dedup_id: str,
                        stamp: str = "2020-01-01T00:00:00Z") -> None:
        """Simulate a crashed drainer: age the record's claim stamp in the
        durable document (the test owns the tempdir file)."""
        doc = json.loads(self.path.read_text(encoding="utf-8"))
        for rec in doc["records"].values():
            if rec.get("dedup_id") == dedup_id:
                rec["claimed_at"] = stamp
        self.path.write_text(json.dumps(doc), encoding="utf-8")


# ---------------------------------------------------------------------------
# A. Pure routing decisions.
# ---------------------------------------------------------------------------


class TestCallbackOutboxRouting(unittest.TestCase):

    def test_ordinary_parent_unchanged(self):
        # An ordinary legitimate Beta/Pup parent — bare (no project record)
        # and unbound-inside-project alike — receives the callback unchanged.
        bare_sessions = [{"id": "harness:beta-a", "status": "idle", "archived": False}]
        res = _route(None, bare_sessions, _child("harness:pup-1", "harness:beta-a"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:beta-a")
        proj = _halo_project()
        sessions = _halo_sessions() + [{"id": "harness:pup-x", "status": "idle",
                                        "archived": False}]
        res = _route(proj, sessions, _child("harness:pup-2", "harness:pup-x"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:pup-x")

    def test_standby_and_active_seat_parents_unchanged(self):
        # Standby seat parents and active primary parents are NOT retired:
        # unchanged delivery to the original parent.
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=False, root_rotated=False)
        res = _route(proj, sessions, _child("harness:pup-3", "harness:halo-root"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:halo-root")
        res = _route(proj, sessions, _child("harness:pup-4", "harness:neon-t"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:neon-t")
        self.assertEqual(res["provenance"].get("authority_state"),
                         sa.AUTHORITY_CONFIGURED_STANDBY)

    def test_retired_rotation_routes_to_verified_leaf(self):
        # The live-evidence Halo shape: archived root rotated to an idle
        # unarchived leaf. The callback for the retired root goes to the
        # VERIFIED LEAF, never to the stale root.
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=True, root_rotated=True)
        res = _route(proj, sessions, _child("harness:pup-5", "harness:halo-root"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(res["target_id"], "harness:halo-leaf")
        self.assertNotEqual(res["target_id"], "harness:halo-root")
        self.assertEqual(res["provenance"].get("retirement_reason"), sa.RETIRED_ROTATED)
        # Stale (rotated, NOT archived) root: same verified-leaf routing.
        sessions = _halo_sessions(root_archived=False, root_rotated=True)
        res = _route(proj, sessions, _child("harness:pup-6", "harness:halo-root"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(res["target_id"], "harness:halo-leaf")

    def test_rotation_cycle_holds_ambiguous(self):
        # A cyclic rotation chain is corrupt evidence: hold (never a stale
        # wake, never a guess).
        proj = _halo_project()
        sessions = [
            {"id": "harness:halo-root", "status": "idle", "archived": True,
             "rotated_to": "harness:halo-leaf", "project_id": "proj_halo"},
            {"id": "harness:halo-leaf", "status": "idle", "archived": False,
             "rotated_to": "harness:halo-root", "project_id": "proj_halo"},
        ]
        res = _route(proj, sessions, _child("harness:pup-7", "harness:halo-root"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_SUCCESSOR_AMBIGUOUS)
        self.assertEqual(res["target_id"], "")

    def test_drained_lead_routes_to_same_project_active_successor(self):
        # The live-evidence cutover: both Betas remained parented to the
        # retired Neon lead despite the GPT primary. The drained former lead
        # routes to the verified same-project ACTIVE successor only.
        proj = _drained_project()
        sessions = _drained_sessions()
        res = _route(proj, sessions, _child("harness:beta-1", "harness:neon-root"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_SUCCESSOR)
        self.assertEqual(res["target_id"], "harness:gpt-root")
        self.assertEqual(res["provenance"].get("retirement_reason"),
                         sa.RETIRED_DRAINED_PACK)

    def test_drained_lead_foreign_successor_never_crosses(self):
        # A successor candidate sitting in ANOTHER project is never used:
        # hold instead (never cross-project).
        proj = _drained_project()
        sessions = _drained_sessions(gpt_declared="proj_other")
        res = _route(proj, sessions, _child("harness:beta-2", "harness:neon-root"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_NO_SUCCESSOR)
        self.assertNotEqual(res["target_id"], "harness:gpt-root")

    def test_cross_project_parent_holds(self):
        # A parent declaring another project holds: the callback never
        # crosses projects in either direction.
        proj = _halo_project()
        sessions = [{"id": "harness:foreign-parent", "status": "idle",
                     "archived": False, "project_id": "proj_other"}]
        res = _route(proj, sessions, _child("harness:pup-8", "harness:foreign-parent"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_CROSS_PROJECT)

    def test_missing_evidence_holds(self):
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:pup-9", "harness:halo-root")
        # Snapshot missing or corrupt.
        self.assertEqual(_route(proj, None, child)["reason"],
                         co.HOLD_EVIDENCE_UNAVAILABLE)
        self.assertEqual(_route(proj, "garbage", child)["reason"],
                         co.HOLD_EVIDENCE_UNAVAILABLE)
        # Parent not in the snapshot.
        self.assertEqual(_route(proj, sessions,
                                _child("harness:pup-9", "harness:ghost"))["reason"],
                         co.HOLD_PARENT_MISSING)
        # No explicit parent ref at all.
        self.assertEqual(_route(proj, sessions,
                                _child("harness:pup-9", ""))["reason"],
                         co.HOLD_NO_PARENT_REF)
        # Corrupt child record.
        self.assertEqual(_route(proj, sessions, {})["reason"],
                         co.HOLD_CORRUPT_CHILD)
        # Project declared but its record not injected: the seat machinery
        # cannot run -> hold, never guess.
        declared = [{"id": "harness:beta-z", "status": "idle", "archived": False,
                     "project_id": "proj_halo"}]
        self.assertEqual(_route(None, declared,
                                _child("harness:pup-9", "harness:beta-z"))["reason"],
                         co.HOLD_PROJECT_RECORD)

    def test_resolver_failure_and_attribution_conflict_hold(self):
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:pup-10", "harness:halo-root")
        with mock.patch.object(sa, "resolve_seat_authority",
                               side_effect=RuntimeError("corrupt")):
            res = _route(proj, sessions, child)
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_AUTHORITY_UNAVAILABLE)
        # Contested Pack claims over the parent: ambiguous attribution holds.
        contested = _halo_project()
        contested["thread_packs"]["harness:halo-root"] = "pack_neon"  # stale mirror
        contested["packs"][1]["thread_ids"] = ["harness:halo-root"]   # roster claim
        res = _route(contested, _halo_sessions(), child)
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_ATTRIBUTION_AMBIGUOUS)

    def test_opt_out_skips(self):
        proj = _halo_project()
        sessions = _halo_sessions()
        res = _route(proj, sessions,
                     _child("harness:pup-11", "harness:halo-root",
                            notify_parent_on_done=False))
        self.assertEqual(res["decision"], co.DECISION_SKIP)
        self.assertEqual(res["reason"], co.SKIP_OPT_OUT)
        res = _route(proj, sessions, _child("harness:pup-11", "harness:halo-root",
                                            opt_out=True))
        self.assertEqual(res["decision"], co.DECISION_SKIP)

    def test_busy_target_defers(self):
        # A busy target defers (stays pending with the intended target
        # recorded) — delivery never lands inside a running turn.
        proj = _halo_project()
        sessions = _halo_sessions(leaf_status="running")
        res = _route(proj, sessions, _child("harness:pup-12", "harness:halo-root"))
        self.assertEqual(res["decision"], co.DECISION_DEFER)
        self.assertEqual(res["reason"], co.DEFER_TARGET_BUSY)
        self.assertEqual(res["target_id"], "harness:halo-leaf")
        # Bare running parent: defer as well.
        bare = [{"id": "harness:beta-busy", "status": "running", "archived": False}]
        res = _route(None, bare, _child("harness:pup-13", "harness:beta-busy"))
        self.assertEqual(res["decision"], co.DECISION_DEFER)
        self.assertEqual(res["target_id"], "harness:beta-busy")

    def test_bare_retired_parent_holds(self):
        # A rotated/archived parent WITHOUT seat machinery has no promised
        # leaf/successor redirect: hold, never stale-wake the old thread.
        bare = [
            {"id": "harness:beta-c", "status": "idle", "archived": False,
             "rotated_to": "harness:beta-d"},
            {"id": "harness:beta-d", "status": "idle", "archived": False},
        ]
        res = _route(None, bare, _child("harness:pup-14", "harness:beta-c"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_BARE_RETIRED)
        # Same inside a project: an archived unbound stray holds too.
        proj = _halo_project()
        sessions = [{"id": "harness:stray", "status": "idle", "archived": True}]
        res = _route(proj, sessions, _child("harness:pup-15", "harness:stray"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_BARE_RETIRED)

    def test_dedup_id_stable_and_normalized(self):
        # child + turn + finished_at ONLY: int/str turns normalize equal,
        # a different turn or finish time differs, and the parent (which may
        # reroute later) never enters the key.
        self.assertEqual(co.callback_dedup_id("harness:x", 3, "T"),
                         co.callback_dedup_id("harness:x", "3", "T"))
        self.assertNotEqual(co.callback_dedup_id("harness:x", 3, "T"),
                            co.callback_dedup_id("harness:x", 4, "T"))
        self.assertNotEqual(co.callback_dedup_id("harness:x", 3, "T"),
                            co.callback_dedup_id("harness:x", 3, "T2"))
        res_a = _route(None, [{"id": "harness:p", "status": "idle", "archived": False}],
                       _child("harness:c", "harness:p", turn=7))
        self.assertTrue(res_a["dedup_id"].startswith("cb-"))
        self.assertEqual(len(res_a["dedup_id"]), 35)

    def test_child_declaration_mismatch_holds_before_routing(self):
        # B1: the child's declaration is IMMUTABLE. A child declaring
        # proj_A judged against a proj_B record holds BEFORE any target
        # routing — B's contaminated bindings (mirror + seat over the
        # undeclared parent) never judge this callback — and the result's
        # project_id is the CHILD's declaration.
        proj_b = {"id": "proj_B", "name": "B", "primary_pack_id": "pack_b1",
                  "packs": [{"id": "pack_b1", "state": "active", "priority": 1,
                             "lead_alpha_handle": "lead-b",
                             "lead_thread_id": "harness:p",
                             "domain_alphas": [_seat("lead-b", "harness:p")]}],
                  "thread_packs": {"harness:p": "pack_b1"}}
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        child = _child("harness:pup-a", "harness:p", project_id="proj_A")
        res = _route(proj_b, sessions, child)
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_CHILD_PROJECT_MISMATCH)
        self.assertEqual(res["target_id"], "")
        self.assertEqual(res["project_id"], "proj_A")   # child declaration wins
        self.assertEqual(res["child_project_id"], "proj_A")
        # Without ANY record the declaration fails closed (durable hold).
        res = _route(None, sessions, child)
        self.assertEqual(res["reason"], co.HOLD_PROJECT_RECORD)
        # A MATCHING declaration routes normally.
        proj_a = {"id": "proj_A", "name": "A", "primary_pack_id": "pack_a1",
                  "packs": [{"id": "pack_a1", "state": "active", "priority": 1}],
                  "thread_packs": {}}
        res = _route(proj_a, sessions, child)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:p")

    def test_missing_finished_at_holds(self):
        # finished_at is part of the dedup id: an unstable completion stamp
        # holds (durable), never silently queued under a guess.
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        res = _route(None, sessions, _child("harness:c", "harness:p", fin=""))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_MISSING_FINISHED_AT)
        # Opt-out still wins over everything (never persisted, never held).
        res = _route(None, sessions,
                     _child("harness:c", "harness:p", fin="",
                            notify_parent_on_done=False))
        self.assertEqual(res["decision"], co.DECISION_SKIP)


class TestAliasAwareParentResolution(unittest.TestCase):
    """wp-bl9.15: the outbox resolver is alias-aware (server parity) and
    fail-closed ambiguous; the RAW ref stays the provenance while every
    downstream seat-authority lookup and the delivery target use the
    canonical session id."""

    def test_alias_ids_parent_resolves_to_canonical_target(self):
        sessions = [{"id": "harness:beta-a", "status": "idle", "archived": False,
                     "alias_ids": ["beta-alias-1"]}]
        res = _route(None, sessions, _child("harness:pup-a1", "beta-alias-1"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:beta-a")
        self.assertEqual(res["original_parent_id"], "beta-alias-1")

    def test_exact_id_wins_over_alias_and_sid(self):
        # Precedence: the exact id (tier 1) beats another session's alias/sid
        # for the same string.
        sessions = [
            {"id": "harness:exact", "status": "idle", "archived": False},
            {"id": "harness:other", "status": "idle", "archived": False,
             "alias_ids": ["harness:exact"], "session_id": "harness:exact"},
        ]
        res = _route(None, sessions, _child("harness:pup-a2", "harness:exact"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:exact")
        self.assertEqual(res["original_parent_id"], "harness:exact")

    def test_session_id_agy_and_prior_resolution(self):
        # Non-subagent session_id / agy_conversation_id / prior_session_ids
        # all resolve (server parity), the RAW ref kept as provenance.
        sessions = [
            {"id": "harness:sid-parent", "status": "idle", "archived": False,
             "session_id": "sid-12345"},
            {"id": "harness:agy-parent", "status": "idle", "archived": False,
             "agy_conversation_id": "agy-conv-9"},
            {"id": "harness:prior-parent", "status": "idle", "archived": False,
             "prior_session_ids": ["prior-a", "prior-b"]},
        ]
        for ref, expected in (("sid-12345", "harness:sid-parent"),
                              ("agy-conv-9", "harness:agy-parent"),
                              ("prior-b", "harness:prior-parent")):
            with self.subTest(ref=ref):
                res = _route(None, sessions, _child("harness:pup-x", ref))
                self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
                self.assertEqual(res["target_id"], expected)
                self.assertEqual(res["original_parent_id"], ref)

    def test_local_and_provider_prefix_stripping(self):
        # local_ / claude: / antigravity: prefix forms resolve like the
        # server's _resolve_child_parent_session key chain.
        sessions = [{"id": "harness:local-parent", "status": "idle",
                     "archived": False, "session_id": "abc-123"}]
        for ref in ("local_abc-123", "claude:abc-123", "antigravity:abc-123"):
            with self.subTest(ref=ref):
                res = _route(None, sessions, _child("harness:pup-y", ref))
                self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
                self.assertEqual(res["target_id"], "harness:local-parent")
                self.assertEqual(res["original_parent_id"], ref)

    def test_subagent_session_ids_never_resolve(self):
        # A subagent's session id is NOT parent-resolution evidence (server
        # parity): the ref stays missing -> durable hold.
        sessions = [{"id": "harness:sub-host", "status": "idle", "archived": False,
                     "is_subagent": True, "session_id": "sub-sid-1"}]
        res = _route(None, sessions, _child("harness:pup-z", "sub-sid-1"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_PARENT_MISSING)

    def test_ambiguous_alias_holds_fail_closed(self):
        # TWO distinct sessions answer ONE alias: hold ambiguous, never
        # guess. Duplicate snapshot entries sharing ONE canonical id are
        # NOT ambiguous.
        sessions = [
            {"id": "harness:one", "status": "idle", "archived": False,
             "alias_ids": ["shared-alias"]},
            {"id": "harness:two", "status": "idle", "archived": False,
             "alias_ids": ["shared-alias"]},
        ]
        res = _route(None, sessions, _child("harness:pup-amb", "shared-alias"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_AUTHORITY_AMBIGUOUS)
        self.assertEqual(res["target_id"], "")
        self.assertEqual(res["original_parent_id"], "shared-alias")
        dup = [{"id": "harness:same", "status": "idle", "archived": False,
                "alias_ids": ["a-alias"]},
               {"id": "harness:same", "status": "idle", "archived": False}]
        res = _route(None, dup, _child("harness:pup-dup", "a-alias"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:same")

    def test_ambiguous_sid_holds_fail_closed(self):
        # The same fail-closed rule on the sid tier: across fields and via
        # the local_ prefix variant.
        sessions = [
            {"id": "harness:one", "status": "idle", "archived": False,
             "session_id": "dup-sid"},
            {"id": "harness:two", "status": "idle", "archived": False,
             "prior_session_ids": ["dup-sid"]},
        ]
        res = _route(None, sessions, _child("harness:pup-amb2", "local_dup-sid"))
        self.assertEqual(res["decision"], co.DECISION_HOLD)
        self.assertEqual(res["reason"], co.HOLD_AUTHORITY_AMBIGUOUS)

    def test_alias_parent_routes_through_seat_machinery(self):
        # An alias-referenced RETIRED parent still routes to its verified
        # leaf: the canonical id feeds the seat authority, the RAW ref stays
        # the provenance.
        proj = _halo_project()
        sessions = _halo_sessions()
        sessions[0]["alias_ids"] = ["halo-root-old-alias"]
        res = _route(proj, sessions,
                     _child("harness:pup-seat", "halo-root-old-alias",
                            project_id="proj_halo"))
        self.assertEqual(res["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(res["target_id"], "harness:halo-leaf")
        self.assertEqual(res["original_parent_id"], "halo-root-old-alias")
        self.assertEqual(res["provenance"].get("retirement_reason"),
                         sa.RETIRED_ROTATED)


# ---------------------------------------------------------------------------
# B. Durable record lifecycle.
# ---------------------------------------------------------------------------


class TestCallbackOutboxStore(_StoreMixin, unittest.TestCase):

    def test_two_late_beta_callbacks(self):
        # Two Beta callbacks that finish LATE (the parent already rotated to
        # its leaf): both route to the verified leaf, both persist, both are
        # claimable in order.
        proj = _halo_project()
        sessions = _halo_sessions()
        c1 = _child("harness:beta-late-1", "harness:halo-root", turn=1)
        c2 = _child("harness:beta-late-2", "harness:halo-root", turn=2,
                    fin="2026-12-23T10:05:00Z")
        r1 = self.store.enqueue(c1, project=proj, sessions=sessions)
        r2 = self.store.enqueue(c2, project=proj, sessions=sessions)
        self.assertTrue(r1["queued"] and r2["queued"])
        self.assertEqual(r1["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(r1["target_id"], "harness:halo-leaf")
        self.assertNotEqual(r1["dedup_id"], r2["dedup_id"])
        claimed = self.store.claim("harness:halo-leaf")
        self.assertEqual([rec["child_id"] for rec in claimed],
                         ["harness:beta-late-1", "harness:beta-late-2"])
        self.assertEqual([rec["attempts"] for rec in claimed], [1, 1])
        for rec in claimed:
            self.assertEqual(rec["state"], co.STATE_DELIVERING)
            self.assertEqual(rec["message"], "[Beta Completed] %s" % rec["child_id"])

    def test_dedup_id_independent_of_parent_reroutes(self):
        # The SAME finished turn keeps ONE dedup id whether it routes to a
        # leaf, holds, or would have gone elsewhere: a duplicate enqueue
        # under different evidence never double-queues.
        proj = _halo_project()
        child = _child("harness:pup-r", "harness:halo-root", turn=3)
        r1 = self.store.enqueue(child, project=proj, sessions=_halo_sessions())
        self.assertTrue(r1["queued"])
        self.assertEqual(r1["target_id"], "harness:halo-leaf")
        # Same child, evidence now missing the leaf: the route WOULD hold,
        # but the dedup id collides with the routed record -> duplicate.
        leafless = [s for s in _halo_sessions() if s["id"] != "harness:halo-leaf"]
        r2 = self.store.enqueue(child, project=proj, sessions=leafless)
        self.assertFalse(r2["queued"])
        self.assertEqual(r2["reason"], "duplicate")
        self.assertEqual(r2["dedup_id"], r1["dedup_id"])
        self.assertEqual(len(self._records()), 1)
        # The original routing decision survives the duplicate attempt.
        self.assertEqual(self._records()[0]["decision"], co.DECISION_DELIVER_LEAF)

    def test_alias_parent_record_keeps_raw_provenance_canonical_target(self):
        # wp-bl9.15: an alias-referenced parent persists the RAW ref as
        # provenance and the CANONICAL session id as the delivery target.
        sessions = [{"id": "harness:alpha-alias", "status": "idle", "archived": False,
                     "alias_ids": ["alpha-old-alias"]}]
        res = self.store.enqueue(_child("harness:beta-alias", "alpha-old-alias"),
                                 sessions=sessions)
        self.assertTrue(res["queued"], res)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(res["target_id"], "harness:alpha-alias")
        rec = self._records()[0]
        self.assertEqual(rec["original_parent_id"], "alpha-old-alias")
        self.assertEqual(rec["target_id"], "harness:alpha-alias")

    def test_restart_replay_and_ack(self):
        # Repeat delivery + restart: a claimed (delivering) record is still
        # visible to a NEW store instance on the same path (restart replay);
        # after ack it is gone from pending, and a re-enqueue of the same
        # finished turn stays a duplicate.
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:pup-restart", "harness:halo-root", turn=1)
        res = self.store.enqueue(child, project=proj, sessions=sessions)
        claimed = self.store.claim("harness:halo-leaf")
        self.assertEqual(len(claimed), 1)
        token = claimed[0]["claim_token"]
        self.assertTrue(token)  # every claim issues a delivery receipt
        # "Restart": a fresh instance over the same durable document.
        restarted = co.CallbackOutbox(self.path)
        replay = restarted.pending("harness:halo-leaf")
        self.assertEqual(len(replay), 1)
        self.assertEqual(replay[0]["state"], co.STATE_DELIVERING)
        self.assertEqual(replay[0]["attempts"], 1)
        self.assertEqual(replay[0]["claim_token"], token)
        # Re-delivery after restart: claim again is empty (already delivering),
        # ack under the receipt completes it, pending drains.
        self.assertEqual(restarted.claim("harness:halo-leaf"), [])
        self.assertEqual(restarted.ack(res["dedup_id"], claim_token=token),
                         {"ok": True, "reason": ""})
        self.assertEqual(restarted.pending(), [])
        # The same finished turn can never be re-queued after ack.
        again = restarted.enqueue(child, project=proj, sessions=sessions)
        self.assertFalse(again["queued"])
        self.assertEqual(again["reason"], "duplicate")
        # Ack is idempotent; unknown ids are reported, not swallowed.
        self.assertEqual(restarted.ack(res["dedup_id"]),
                         {"ok": True, "reason": "already_acked"})
        self.assertEqual(restarted.ack("cb-nope"), {"ok": False, "reason": "unknown"})

    def test_duplicate_enqueue_is_idempotent(self):
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:pup-dup", "harness:halo-root")
        first = self.store.enqueue(child, project=proj, sessions=sessions)
        second = self.store.enqueue(child, project=proj, sessions=sessions)
        self.assertTrue(first["queued"])
        self.assertFalse(second["queued"])
        self.assertEqual(second["reason"], "duplicate")
        self.assertEqual(first["dedup_id"], second["dedup_id"])
        self.assertEqual(len(self._records()), 1)

    def test_concurrent_duplicates_single_record(self):
        # Concurrent duplicate enqueues (supported: the store serializes on
        # its RLock): exactly one record, every racer sees the same dedup id.
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:pup-race", "harness:halo-root")
        barrier = threading.Barrier(8)
        results: list = []
        lock = threading.Lock()

        def _race():
            barrier.wait()
            out = self.store.enqueue(child, project=proj, sessions=sessions)
            with lock:
                results.append(out)

        threads = [threading.Thread(target=_race) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        queued = [r for r in results if r["queued"]]
        self.assertEqual(len(queued), 1)
        self.assertEqual(len(results), 8)
        self.assertEqual({r["dedup_id"] for r in results if r["dedup_id"]},
                         {queued[0]["dedup_id"]})
        self.assertEqual(len(self._records()), 1)

    def test_successor_unavailable_then_recovered(self):
        # The drained Neon lead with NO verifiable successor (primary lead
        # archived): durable hold. When the successor recovers, retry_pending
        # routes the SAME record (dedup id unchanged) to it.
        proj = _drained_project()
        child = _child("harness:beta-neon-1", "harness:neon-root", turn=1)
        held = self.store.enqueue(child, project=proj,
                                  sessions=_drained_sessions(gpt_archived=True))
        self.assertTrue(held["queued"])
        self.assertEqual(held["decision"], co.DECISION_HOLD)
        self.assertEqual(held["reason"], co.HOLD_NO_SUCCESSOR)
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_PENDING)
        self.assertEqual(rec["original_parent_id"], "harness:neon-root")
        # A held record is never claimable while it holds.
        self.assertEqual(self.store.claim("harness:gpt-root"), [])
        # Recovery: the primary lead is live and idle again.
        summary = self.store.retry_pending(project=proj,
                                           sessions=_drained_sessions(gpt_status="idle"))
        self.assertEqual(summary["routed"], 1)
        self.assertEqual(summary["changed"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["dedup_id"], held["dedup_id"])  # stable across reroute
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_SUCCESSOR)
        self.assertEqual(rec["target_id"], "harness:gpt-root")
        claimed = self.store.claim("harness:gpt-root")
        self.assertEqual([r["child_id"] for r in claimed], ["harness:beta-neon-1"])

    def test_busy_successor_deferral(self):
        # The successor is mid-turn: the callback defers (stays pending with
        # the intended target), is not claimable, and routes once the target
        # frees up.
        proj = _drained_project()
        child = _child("harness:beta-neon-2", "harness:neon-root")
        res = self.store.enqueue(child, project=proj,
                                 sessions=_drained_sessions(gpt_status="running"))
        self.assertEqual(res["decision"], co.DECISION_DEFER)
        self.assertEqual(res["target_id"], "harness:gpt-root")
        self.assertEqual(self.store.claim("harness:gpt-root"), [])  # not claimable
        summary = self.store.retry_pending(
            project=proj, sessions=_drained_sessions(gpt_status="idle"))
        self.assertEqual(summary["routed"], 1)
        self.assertEqual(self._records()[0]["decision"], co.DECISION_DELIVER_SUCCESSOR)
        self.assertEqual(len(self.store.claim("harness:gpt-root")), 1)

    def test_held_record_reroutes_when_evidence_recovers(self):
        # A hold caused by missing evidence routes the moment the snapshot
        # carries it again — same dedup id, same original provenance.
        proj = _halo_project()
        child = _child("harness:pup-hold", "harness:halo-root", turn=2)
        leafless = [s for s in _halo_sessions() if s["id"] != "harness:halo-leaf"]
        held = self.store.enqueue(child, project=proj, sessions=leafless)
        self.assertEqual(held["decision"], co.DECISION_HOLD)
        summary = self.store.retry_pending(project=proj, sessions=_halo_sessions())
        self.assertEqual(summary["routed"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["dedup_id"], held["dedup_id"])
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(rec["original_parent_id"], "harness:halo-root")

    def test_corrupt_document_fails_loudly(self):
        # A corrupt outbox document must never be silently treated as empty
        # (that would drop durable pending callbacks): reads fail loudly.
        self.path.write_text("{not json at all", encoding="utf-8")
        with self.assertRaises(co.CallbackOutboxError):
            self.store.enqueue(_child("harness:pup-x", "harness:p"), project=None,
                               sessions=[])
        with self.assertRaises(co.CallbackOutboxError):
            self.store.pending()
        # A malformed (but parseable) document fails the same way.
        self.path.write_text('{"version": 1, "records": "nope"}', encoding="utf-8")
        with self.assertRaises(co.CallbackOutboxError):
            self.store.stats()

    def test_explicit_path_required(self):
        # No default location, no live writes: the path is injected.
        with self.assertRaises(TypeError):
            co.CallbackOutbox()
        for bad in ("", "   ", None):
            with self.assertRaises(ValueError):
                co.CallbackOutbox(bad)
        self.assertEqual(self.store.path, self.path)
        # Nothing on disk until the first durable put.
        self.assertFalse(self.path.exists())

    def test_opt_out_never_persisted(self):
        proj = _halo_project()
        sessions = _halo_sessions()
        res = self.store.enqueue(
            _child("harness:pup-opt", "harness:halo-root", notify_parent_on_done=False),
            project=proj, sessions=sessions)
        self.assertEqual(res, {"queued": False, "reason": co.SKIP_OPT_OUT,
                               "dedup_id": ""})
        self.assertFalse(self.path.exists())  # no durable record at all
        self.assertEqual(self.store.stats()["total"], 0)

    def test_provenance_and_message_preserved(self):
        # The record preserves the ORIGINAL parent/project provenance, the
        # message, status and sender even after rerouting to the leaf.
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:beta-prov", "harness:halo-root", turn=5,
                       fin="2026-12-23T12:00:00Z", status="partial",
                       message="[Beta Completed] beta-prov (partial)")
        res = self.store.enqueue(child, project=proj, sessions=sessions)
        rec = self._records()[0]
        self.assertEqual(rec["dedup_id"], res["dedup_id"])
        self.assertEqual(rec["child_id"], "harness:beta-prov")
        self.assertEqual(rec["original_parent_id"], "harness:halo-root")
        self.assertEqual(rec["target_id"], "harness:halo-leaf")
        self.assertEqual(rec["project_id"], "proj_halo")
        self.assertEqual(rec["message"], "[Beta Completed] beta-prov (partial)")
        self.assertEqual(rec["status"], "partial")
        self.assertEqual(rec["sender"], "beta_callback")
        self.assertEqual(rec["turn_seq"], "5")
        self.assertEqual(rec["finished_at"], "2026-12-23T12:00:00Z")
        self.assertEqual(rec["provenance"].get("authority_state"),
                         sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertEqual(rec["provenance"].get("retirement_reason"), sa.RETIRED_ROTATED)

    def test_child_project_declaration_isolates_contaminated_record(self):
        # B1 durable lifecycle: an A-child against the B record holds and
        # the hold PERSISTS; replay keeps the declaration faithful (stored
        # child_project_id, backfill only); retrying with B stays held; the
        # correct A record routes — same dedup id throughout.
        proj_a = {"id": "proj_A", "name": "A", "primary_pack_id": "pack_a1",
                  "packs": [{"id": "pack_a1", "state": "active", "priority": 1}],
                  "thread_packs": {}}
        proj_b = {"id": "proj_B", "name": "B", "primary_pack_id": "pack_b1",
                  "packs": [{"id": "pack_b1", "state": "active", "priority": 1,
                             "lead_alpha_handle": "lead-b",
                             "lead_thread_id": "harness:p",
                             "domain_alphas": [_seat("lead-b", "harness:p")]}],
                  "thread_packs": {"harness:p": "pack_b1"}}
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        child = _child("harness:pup-a", "harness:p", project_id="proj_A")
        held = self.store.enqueue(child, project=proj_b, sessions=sessions)
        self.assertTrue(held["queued"])
        self.assertEqual(held["reason"], co.HOLD_CHILD_PROJECT_MISMATCH)
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_PENDING)
        self.assertEqual(rec["project_id"], "proj_A")
        self.assertEqual(rec["child_project_id"], "proj_A")
        # Retry with the WRONG record B: stays held, declaration intact.
        summary = self.store.retry_pending(project=proj_b, sessions=sessions)
        self.assertEqual(summary["held"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_HOLD)
        self.assertEqual(rec["dedup_id"], held["dedup_id"])
        self.assertEqual(rec["child_project_id"], "proj_A")
        # Retry with the CORRECT record A: routes, provenance from A.
        summary = self.store.retry_pending(project=proj_a, sessions=sessions)
        self.assertEqual(summary["routed"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(rec["target_id"], "harness:p")
        self.assertEqual(rec["project_id"], "proj_A")
        self.assertEqual(rec["child_project_id"], "proj_A")
        # A no-record retry holds again (the declaration fails closed).
        summary = self.store.retry_pending(sessions=sessions)
        self.assertEqual(summary["held"], 1)
        self.assertEqual(self._records()[0]["reason"], co.HOLD_PROJECT_RECORD)

    def test_missing_finished_at_hold_persisted_then_discarded(self):
        # The unstable-identity hold is DURABLE at enqueue (no silent drop,
        # the stamp is never invented) and visible to the inspection view —
        # but on retry it is INERT: R2 drops it with an audit entry instead
        # of re-holding it forever.
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        res = self.store.enqueue(_child("harness:c", "harness:p", fin=""),
                                 project=None, sessions=sessions)
        self.assertTrue(res["queued"])
        self.assertEqual(res["reason"], co.HOLD_MISSING_FINISHED_AT)
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_PENDING)
        self.assertEqual(rec["finished_at"], "")
        self.assertEqual(len(self.store.pending()), 1)  # inspection sees it
        summary = self.store.retry_pending(sessions=sessions)
        self.assertEqual(summary["discarded"], 1)
        self.assertEqual(summary["discarded_records"][0]["dedup_id"],
                         res["dedup_id"])
        self.assertEqual(summary["held"], 0)
        self.assertEqual(self.store.pending(), [])

    def test_crashed_claimer_orphan_reclaimed_and_rerouted(self):
        # B2: a drainer crashes between claim and ack. The orphan stays in
        # pending() for INSPECTION only, is not re-claimable, and
        # retry_pending releases it past the claim TTL and re-routes it on
        # FRESH evidence (cutover: the claimed target rotated onward), so
        # the reclaimed record is claimable at the NEW target with a FRESH
        # receipt -> ack. The stale receipt is dead.
        proj = _halo_project()
        child = _child("harness:pup-crash", "harness:halo-root", turn=1)
        res = self.store.enqueue(child, project=proj, sessions=_halo_sessions())
        claimed = self.store.claim("harness:halo-leaf")
        self.assertEqual(len(claimed), 1)
        token = claimed[0]["claim_token"]
        # "Crash": the claim ages past the TTL (default 300s).
        self._backdate_claim(res["dedup_id"])
        # Wrong / missing receipt while delivering: rejected.
        self.assertEqual(self.store.ack(res["dedup_id"], claim_token="nope"),
                         {"ok": False, "reason": "bad_claim"})
        self.assertEqual(self.store.ack(res["dedup_id"]),
                         {"ok": False, "reason": "bad_claim"})
        # Orphan is never re-claimed while delivering; pending() shows it
        # for inspection only.
        self.assertEqual(self.store.claim("harness:halo-leaf"), [])
        self.assertEqual(len(self.store.pending()), 1)
        # Cutover evidence: the leaf rotated onward to a new leaf.
        rotated = _halo_sessions()
        rotated[1]["rotated_to"] = "harness:halo-leaf2"
        rotated.append({"id": "harness:halo-leaf2", "status": "idle",
                        "archived": False, "project_id": "proj_halo"})
        summary = self.store.retry_pending(project=proj, sessions=rotated)
        self.assertEqual(summary["released"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_PENDING)
        self.assertEqual(rec["attempts"], 1)       # the attempt is remembered
        self.assertEqual(rec["claim_token"], "")   # receipt cleared
        self.assertEqual(rec["target_id"], "harness:halo-leaf2")  # FRESH route
        # The stale receipt is dead against the released record.
        self.assertEqual(self.store.ack(res["dedup_id"], claim_token=token),
                         {"ok": False, "reason": "not_claimed"})
        # Re-claim at the NEW target only: the stale target claims nothing.
        self.assertEqual(self.store.claim("harness:halo-leaf"), [])
        reclaimed = self.store.claim("harness:halo-leaf2")
        self.assertEqual(len(reclaimed), 1)
        self.assertNotEqual(reclaimed[0]["claim_token"], token)
        self.assertEqual(self.store.ack(res["dedup_id"],
                                        claim_token=reclaimed[0]["claim_token"]),
                         {"ok": True, "reason": ""})
        self.assertEqual(self.store.pending(), [])

    def test_ack_requires_valid_current_receipt(self):
        # ack can never drop a never-claimed pending record, and a
        # delivering record needs its exact current receipt.
        proj = _halo_project()
        sessions = _halo_sessions()
        child = _child("harness:pup-ack", "harness:halo-root")
        res = self.store.enqueue(child, project=proj, sessions=sessions)
        # Pending (never claimed): rejected, record survives untouched.
        self.assertEqual(self.store.ack(res["dedup_id"]),
                         {"ok": False, "reason": "not_claimed"})
        self.assertEqual(self.store.ack(res["dedup_id"], claim_token="x"),
                         {"ok": False, "reason": "not_claimed"})
        self.assertEqual(self._records()[0]["state"], co.STATE_PENDING)
        # Claimed: a wrong or missing token is rejected.
        claimed = self.store.claim("harness:halo-leaf")
        self.assertEqual(len(claimed), 1)
        self.assertEqual(self.store.ack(res["dedup_id"], claim_token="wrong"),
                         {"ok": False, "reason": "bad_claim"})
        self.assertEqual(self.store.ack(res["dedup_id"]),
                         {"ok": False, "reason": "bad_claim"})
        self.assertEqual(self._records()[0]["state"], co.STATE_DELIVERING)
        # Valid receipt: acked, receipt consumed.
        self.assertEqual(self.store.ack(res["dedup_id"],
                                        claim_token=claimed[0]["claim_token"]),
                         {"ok": True, "reason": ""})
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_ACKED)
        self.assertEqual(rec["claim_token"], "")

    def test_cutover_target_change_not_claimed_from_stale_target(self):
        # A record pending for target T1; the world cuts over (T1 rotates
        # onward). claim(T1, fresh evidence) re-routes BEFORE matching: T1
        # claims NOTHING (no stale wake); the fresh target gets the record.
        proj = _halo_project()
        child = _child("harness:pup-cut", "harness:halo-root")
        res = self.store.enqueue(child, project=proj, sessions=_halo_sessions())
        self.assertEqual(res["target_id"], "harness:halo-leaf")
        rotated = _halo_sessions()
        rotated[1]["rotated_to"] = "harness:halo-leaf2"
        rotated.append({"id": "harness:halo-leaf2", "status": "idle",
                        "archived": False, "project_id": "proj_halo"})
        self.assertEqual(self.store.claim("harness:halo-leaf", project=proj,
                                          sessions=rotated), [])
        rec = self._records()[0]
        self.assertEqual(rec["state"], co.STATE_PENDING)        # still pending
        self.assertEqual(rec["target_id"], "harness:halo-leaf2")  # re-routed
        claimed = self.store.claim("harness:halo-leaf2", project=proj,
                                   sessions=rotated)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["target_id"], "harness:halo-leaf2")

    def test_successor_lost_after_route_holds_not_claimable(self):
        # Routed to the drained-pack successor; the successor is then lost
        # (archived): retry holds the record again and claim finds nothing.
        proj = _drained_project()
        child = _child("harness:beta-lost", "harness:neon-root")
        res = self.store.enqueue(child, project=proj, sessions=_drained_sessions())
        self.assertEqual(res["decision"], co.DECISION_DELIVER_SUCCESSOR)
        self.assertEqual(res["target_id"], "harness:gpt-root")
        summary = self.store.retry_pending(
            project=proj, sessions=_drained_sessions(gpt_archived=True))
        self.assertEqual(summary["held"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_HOLD)
        self.assertEqual(rec["reason"], co.HOLD_NO_SUCCESSOR)
        self.assertEqual(self.store.claim("harness:gpt-root"), [])

    def test_orphan_reclaim_survives_restart_instance(self):
        # Crash + restart: a NEW instance over the same path releases the
        # aged orphan and re-routes it — the durable document is everything.
        proj = _halo_project()
        child = _child("harness:pup-restart2", "harness:halo-root")
        res = self.store.enqueue(child, project=proj, sessions=_halo_sessions())
        claimed = self.store.claim("harness:halo-leaf")
        self.assertEqual(len(claimed), 1)
        self._backdate_claim(res["dedup_id"])
        restarted = co.CallbackOutbox(self.path)
        summary = restarted.retry_pending(project=proj, sessions=_halo_sessions())
        self.assertEqual(summary["released"], 1)
        self.assertEqual(summary["routed"], 1)
        self.assertEqual(restarted.pending("harness:halo-leaf")[0]["state"],
                         co.STATE_PENDING)
        fresh = restarted.claim("harness:halo-leaf")
        self.assertEqual(len(fresh), 1)
        self.assertEqual(restarted.ack(res["dedup_id"],
                                       claim_token=fresh[0]["claim_token"]),
                         {"ok": True, "reason": ""})
        self.assertEqual(restarted.pending(), [])

    def test_unsupported_version_and_malformed_records_rejected(self):
        # Reject future/unknown schema versions and malformed records —
        # loudly, never silently empty (that would drop durable callbacks).
        good = {"version": co.SCHEMA_VERSION, "updated_at": "2026-12-23T00:00:00Z",
                "records": {}}
        self.path.write_text(json.dumps(dict(good, version=999)), encoding="utf-8")
        with self.assertRaises(co.CallbackOutboxError):
            self.store.pending()
        bad_rec = {"child_id": "harness:x", "state": co.STATE_PENDING}
        self.path.write_text(json.dumps(dict(good, records={"cb-x": bad_rec})),
                             encoding="utf-8")
        with self.assertRaises(co.CallbackOutboxError):
            self.store.stats()
        mismatched = dict(bad_rec, dedup_id="cb-other")
        self.path.write_text(json.dumps(dict(good, records={"cb-x": mismatched})),
                             encoding="utf-8")
        with self.assertRaises(co.CallbackOutboxError):
            self.store.snapshot()
        weird = dict(bad_rec, dedup_id="cb-x", state="teleported")
        self.path.write_text(json.dumps(dict(good, records={"cb-x": weird})),
                             encoding="utf-8")
        with self.assertRaises(co.CallbackOutboxError):
            self.store.pending()

    def test_two_instances_share_one_lock_per_path(self):
        # Two instances over the SAME path share one in-process lock:
        # concurrent enqueues never lose updates, and a duplicate race
        # across instances still yields exactly one record.
        other = co.CallbackOutbox(self.path)
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        children = [_child("harness:c%d" % i, "harness:p", turn=i)
                    for i in range(8)]
        barrier = threading.Barrier(8)
        queued: list = []
        lock = threading.Lock()

        def _race(idx: int):
            store = self.store if idx % 2 == 0 else other
            barrier.wait()
            out = store.enqueue(children[idx], project=None, sessions=sessions)
            with lock:
                queued.append(out)

        threads = [threading.Thread(target=_race, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in queued if r["queued"]), 8)
        self.assertEqual(len(self._records()), 8)
        self.assertEqual(len(other.snapshot()), 8)
        # Duplicate race across the two instances: exactly one record.
        dup = _child("harness:race-dup", "harness:p", turn=99)
        barrier2 = threading.Barrier(2)
        results2: list = []
        lock2 = threading.Lock()

        def _dup_race(store):
            barrier2.wait()
            out = store.enqueue(dup, project=None, sessions=sessions)
            with lock2:
                results2.append(out)

        t1 = threading.Thread(target=_dup_race, args=(self.store,))
        t2 = threading.Thread(target=_dup_race, args=(other,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sum(1 for r in results2 if r["queued"]), 1)
        self.assertEqual(len(self._records()), 9)

    def test_provenance_refreshed_when_routing_facts_change(self):
        # Same decision, different routing facts (the parent moves from an
        # unbound stray to a seat-attributed thread): retry_pending refreshes
        # provenance and counts the change — decision and target stay.
        proj = _halo_project()
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        child = _child("harness:pup-prov2", "harness:p")
        res = self.store.enqueue(child, project=proj, sessions=sessions)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(self._records()[0]["provenance"].get("attributed_pack_id"), "")
        bound_proj = _halo_project()
        bound_proj["thread_packs"]["harness:p"] = "pack_codex"
        bound = _halo_sessions(root_archived=False, root_rotated=False) + [
            {"id": "harness:p", "status": "idle", "archived": False}]
        summary = self.store.retry_pending(project=bound_proj, sessions=bound)
        self.assertEqual(summary["changed"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(rec["target_id"], "harness:p")
        self.assertEqual(rec["provenance"].get("attributed_pack_id"), "pack_codex")

    def test_scoped_anchor_never_judged_by_foreign_record(self):
        # R1: an UNDECLARED child scoped/inferred under the halo record
        # (archived rotated root -> verified leaf) keeps its immutable
        # anchor. B's record with a CONTAMINATED mirror binding of the root
        # must never judge it: the B retry leaves the record untouched, the
        # B claim cannot take it under the cached foreign target, the
        # recordless retry cannot bare-flip it — and the A retry routes.
        proj_b = {"id": "proj_B", "name": "B", "primary_pack_id": "pack_b1",
                  "packs": [{"id": "pack_b1", "state": "active", "priority": 1,
                             "lead_alpha_handle": "lead-b",
                             "lead_thread_id": "harness:halo-root",
                             "domain_alphas": [_seat("lead-b", "harness:halo-root")]}],
                  "thread_packs": {"harness:halo-root": "pack_b1"}}
        sessions = _halo_sessions()
        child = _child("harness:pup-scoped", "harness:halo-root")
        res = self.store.enqueue(child, project=_halo_project(),
                                 sessions=sessions)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(res["target_id"], "harness:halo-leaf")
        rec = self._records()[0]
        self.assertEqual(rec["child_project_id"], "")          # declared nothing
        self.assertEqual(rec["anchor_project_id"], "proj_halo")  # inferred anchor
        # B retry: the record is untouched — not re-routed, not counted.
        summary = self.store.retry_pending(project=proj_b, sessions=sessions)
        self.assertEqual(
            (summary["routed"], summary["deferred"], summary["held"],
             summary["changed"]), (0, 0, 0, 0))
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(rec["target_id"], "harness:halo-leaf")
        self.assertEqual(rec["project_id"], "proj_halo")
        # B claim: mismatched evidence never takes the cached (foreign) target.
        self.assertEqual(self.store.claim("harness:halo-leaf", project=proj_b,
                                          sessions=sessions), [])
        self.assertEqual(self._records()[0]["state"], co.STATE_PENDING)
        # Recordless retry: bare rules would hold the archived rotated root
        # (retired_without_seat_evidence) — that bare flip must not happen.
        summary = self.store.retry_pending(sessions=sessions)
        self.assertEqual(
            (summary["routed"], summary["deferred"], summary["held"],
             summary["changed"]), (0, 0, 0, 0))
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(rec["project_id"], "proj_halo")
        # The A retry routes on A's own fresh evidence.
        summary = self.store.retry_pending(project=_halo_project(),
                                           sessions=sessions)
        self.assertEqual(summary["routed"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_LEAF)
        self.assertEqual(rec["target_id"], "harness:halo-leaf")
        self.assertEqual(rec["anchor_project_id"], "proj_halo")
        self.assertEqual(rec["project_id"], "proj_halo")

    def test_bare_scope_judged_by_bare_evidence_only(self):
        # R1: a TRULY bare record (no project anywhere at enqueue) has an
        # empty anchor: bare evidence judges it. A project-scoped retry/
        # claim does not judge the bare record (untouched); a bare retry
        # re-routes on session facts (busy -> defer, idle -> routes).
        proj = _halo_project()
        bare = [{"id": "harness:p", "status": "idle", "archived": False}]
        child = _child("harness:pup-bare", "harness:p")
        res = self.store.enqueue(child, project=None, sessions=bare)
        self.assertEqual(res["decision"], co.DECISION_DELIVER_ORIGINAL)
        rec = self._records()[0]
        self.assertEqual(rec["project_id"], "")
        self.assertEqual(rec["anchor_project_id"], "")
        # Project-scoped retry: not this scope's record — untouched.
        summary = self.store.retry_pending(project=proj, sessions=bare)
        self.assertEqual(
            (summary["routed"], summary["deferred"], summary["held"],
             summary["changed"]), (0, 0, 0, 0))
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(rec["target_id"], "harness:p")
        # Project-scoped claim: the bare record is never taken.
        self.assertEqual(self.store.claim("harness:p", project=proj,
                                          sessions=bare), [])
        self.assertEqual(self._records()[0]["state"], co.STATE_PENDING)
        # Bare retry: fresh session facts judge it — busy defers...
        busy = [{"id": "harness:p", "status": "running", "archived": False}]
        summary = self.store.retry_pending(sessions=busy)
        self.assertEqual(summary["deferred"], 1)
        self.assertEqual(self._records()[0]["decision"], co.DECISION_DEFER)
        # ...and idle routes again.
        summary = self.store.retry_pending(sessions=bare)
        self.assertEqual(summary["routed"], 1)
        rec = self._records()[0]
        self.assertEqual(rec["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(rec["target_id"], "harness:p")
        self.assertEqual(rec["anchor_project_id"], "")
        self.assertEqual(rec["project_id"], "")

    def test_inert_missing_stamp_hold_discarded_with_audit(self):
        # R2: an inert missing-finished_at hold (no stable stamp + the
        # explicit hold reason) is DROPPED on retry — counted and visible
        # in the summary audit (id/reason) — never re-routed, never
        # delivered; a VALID (stamped) callback is never discarded.
        # Repeated retries are idempotent (zero re-discards). A corrected
        # re-enqueue under a stable stamp yields exactly ONE deliverable
        # record: no inert duplicate. The component never invents a stamp.
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        inert = self.store.enqueue(_child("harness:c-inert", "harness:p", fin=""),
                                   project=None, sessions=sessions)
        self.assertTrue(inert["queued"])
        self.assertEqual(inert["reason"], co.HOLD_MISSING_FINISHED_AT)
        valid = self.store.enqueue(_child("harness:c-valid", "harness:p"),
                                   project=None, sessions=sessions)
        self.assertTrue(valid["queued"])
        summary = self.store.retry_pending(sessions=sessions)
        self.assertEqual(summary["discarded"], 1)
        self.assertEqual(summary["discarded_records"], [
            {"dedup_id": inert["dedup_id"], "child_id": "harness:c-inert",
             "turn_seq": "1", "reason": co.HOLD_MISSING_FINISHED_AT}])
        self.assertEqual(summary["routed"], 1)  # the valid record survives
        recs = self._records()
        self.assertEqual([r["dedup_id"] for r in recs], [valid["dedup_id"]])
        # Repeated retries: idempotent — nothing left to discard.
        again = self.store.retry_pending(sessions=sessions)
        self.assertEqual(again["discarded"], 0)
        self.assertEqual(again["discarded_records"], [])
        # Corrected re-enqueue under the child's real stable stamp: EXACTLY
        # ONE deliverable record for the turn (the inert id is gone for good).
        fixed = self.store.enqueue(_child("harness:c-inert", "harness:p",
                                          fin="2026-12-23T11:00:00Z"),
                                   project=None, sessions=sessions)
        self.assertTrue(fixed["queued"])
        recs = self._records()
        self.assertEqual(len(recs), 2)  # valid + corrected only
        corr = [r for r in recs if r["child_id"] == "harness:c-inert"]
        self.assertEqual(len(corr), 1)
        self.assertEqual(corr[0]["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(corr[0]["finished_at"], "2026-12-23T11:00:00Z")
        claimed = self.store.claim("harness:p")
        self.assertEqual([r["child_id"] for r in claimed],
                         ["harness:c-valid", "harness:c-inert"])
        # The post-correction retry discards nothing more.
        self.assertEqual(self.store.retry_pending(sessions=sessions)["discarded"], 0)

    def test_corrected_reenqueue_before_retry_leaves_one_deliverable(self):
        # Corrected re-enqueue BEFORE the retry: both records exist briefly
        # (different stable stamps -> different dedup ids); the retry drops
        # the inert hold so the corrected record is the ONLY survivor —
        # exactly one deliverable record for the turn, no inert duplicate.
        sessions = [{"id": "harness:p", "status": "idle", "archived": False}]
        inert = self.store.enqueue(_child("harness:c-order", "harness:p", fin=""),
                                   project=None, sessions=sessions)
        fixed = self.store.enqueue(_child("harness:c-order", "harness:p",
                                          fin="2026-12-23T12:00:00Z"),
                                   project=None, sessions=sessions)
        self.assertTrue(fixed["queued"])
        self.assertNotEqual(inert["dedup_id"], fixed["dedup_id"])
        self.assertEqual(len(self._records()), 2)
        summary = self.store.retry_pending(sessions=sessions)
        self.assertEqual(summary["discarded"], 1)
        self.assertEqual(summary["discarded_records"][0]["dedup_id"],
                         inert["dedup_id"])
        recs = self._records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["dedup_id"], fixed["dedup_id"])
        self.assertEqual(recs[0]["decision"], co.DECISION_DELIVER_ORIGINAL)
        self.assertEqual(recs[0]["finished_at"], "2026-12-23T12:00:00Z")
        # The inert slot stays inert: re-enqueueing the stampless turn is
        # held again and dropped again — counted, audited, never delivered.
        again = self.store.enqueue(_child("harness:c-order", "harness:p", fin=""),
                                   project=None, sessions=sessions)
        self.assertTrue(again["queued"])
        self.assertEqual(again["reason"], co.HOLD_MISSING_FINISHED_AT)
        summary2 = self.store.retry_pending(sessions=sessions)
        self.assertEqual(summary2["discarded"], 1)
        self.assertEqual([r["dedup_id"] for r in self._records()],
                         [fixed["dedup_id"]])


if __name__ == "__main__":
    unittest.main()
