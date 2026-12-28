"""wp-bl9.6 M1: the authoritative seat resolver — hermetic attribution tests.

Branch ``beta/wp-bl9-6-retirement``. Covers:

  A. ``resolve_verified_leaf`` / ``build_session_index``: rotation-chain
     verification (single/multi-hop, cycle, self-loop, missing target,
     truncation, injected ``leaf_lookup``, throwing lookup, harness-prefix
     variants).
  B. ``attribute_thread_to_pack``: the explicit project channels only
     (thread_packs, seat binding, lead mirror, thread roster), the verified
     rotation leaf carrying its Pack with it, conflicts failing closed, and
     the provider-profile ``pack_id`` NEVER being read — two Packs whose
     sessions both say ``codex`` still attribute to distinct project seats.
  C. ``resolve_seat_authority`` states: active primary, configured standby,
     drained former lead, superseded same-seat (rebound / rotated / archived /
     lineage tie), unrelated project, unattributed stranger, ambiguous and
     unavailable successor, seatless — plus the wp-bl9.6 phase-separation
     guard (a confirmed retirement is never reversed, fail-open, by an
     unavailable / ambiguous / archived / foreign successor), the F1
     seat-specific-evidence counterexamples (roster Pup, sibling seat, stray
     mirror entry — bare membership is unattributed, never superseded) and
     the F2 single ambiguity-clearing path (verified-first / cyclic-later).
  D. The Halo scenarios end-to-end: archived root + unarchived idle leaf,
     both provider-profile IDs "codex" with distinct project seat IDs,
     explicit standby, stale (rotated, not archived) root, cross-project
     exclusion.
  D2. The wp-bl9.6 F3 drained-cutover regressions: the real shape — old Neon
     Pack draining, distinct GPT Pack the active primary, both provider
     profiles "codex". The Halo root AND leaf both retire; neither resolution
     may point at the old leaf as successor. The successor is the verified
     active primary Lead of the same project (unrotated draining lead, root +
     leaf cutover), or none: unavailable (no active primary), foreign
     candidate rejected, cyclic primary ambiguous, archived+drained, busy
     drained lead — with the wp-bl9.5 busy guard still counting it.
  E. wp-bl9.5 busy-guard regressions: the guard and the resolver agree on who
     holds authority (rotated/archived threads never pin and are retired; a
     busy holder pins and holds), and the documented M1 boundary — the
     guard's legacy provider-profile fallback can still pin a Pack, the
     resolver refuses that channel for seat authority.
  F. Store-backed hermetic checks (per-test tempdir): ``create_project``
     seat normalization + ``thread_packs`` mirror sync feeding the resolver,
     and ``is_primary_pack`` agreeing with ``projects._select_primary_pack``.

Every disk fixture lives in a per-test ``tempfile.TemporaryDirectory`` with
``tests._isolation.install_test_sandbox()``; live ``~/.wolfepack`` /
``~/.claude`` state is never read or mutated. The resolver itself is pure:
every other class passes in-memory dicts only.
"""

from __future__ import annotations

import os
import pathlib
import sys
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

import projects as _projects  # noqa: E402
import seat_authority as sa  # noqa: E402

from tests.test_wp_bl9_4_failover_core import (  # noqa: E402
    NOW_ISO,
    _DiskMixin,
    _pack,
    _project,
    _quota,
)


# ---------------------------------------------------------------------------
# Fixtures & helpers — the Halo shape from the wp-bl9.6 brief
# ---------------------------------------------------------------------------


def _seat(handle: str = "halo-lead", thread: str = "harness:halo-root") -> dict:
    return {"handle": handle, "thread_id": thread, "role": "alpha"}


def _halo_project(*, codex_state: str = "active", neon_state: str = "standby",
                  root_thread: str = "harness:halo-root") -> dict:
    """pack_codex (active primary, registered Halo lead seat) + pack_neon (standby)."""
    return {
        "id": "proj_halo", "name": "Halo", "primary_pack_id": "pack_codex",
        "packs": [
            {"id": "pack_codex", "state": codex_state, "priority": 1,
             "lead_alpha_handle": "halo-lead", "lead_thread_id": root_thread,
             "domain_alphas": [_seat("halo-lead", root_thread)]},
            {"id": "pack_neon", "state": neon_state, "priority": 2,
             "lead_alpha_handle": "neon-lead", "lead_thread_id": "harness:neon-t"},
        ],
        "thread_packs": {root_thread: "pack_codex", "harness:neon-t": "pack_neon"},
    }


def _halo_codex_pack(proj: dict) -> dict:
    return next(p for p in proj["packs"] if p["id"] == "pack_codex")


def _halo_sessions(*, root_archived: bool = True, root_rotated_to: str = "harness:halo-leaf",
                   leaf_archived: bool = False, leaf_status: str = "idle") -> list:
    """Archived+rotated Halo root, its unarchived idle leaf, and the neon thread.

    Every session carries the provider-profile ``pack_id`` "codex" — including
    the neon thread — on purpose: the resolver must never read it.
    """
    root = {"id": "harness:halo-root", "status": "idle", "archived": root_archived,
            "pack_id": "codex", "project_id": "proj_halo"}
    if root_rotated_to:
        root["rotated_to"] = root_rotated_to
    return [
        root,
        {"id": "harness:halo-leaf", "status": leaf_status, "archived": leaf_archived,
         "pack_id": "codex", "project_id": "proj_halo"},
        {"id": "harness:neon-t", "status": "idle", "archived": False,
         "pack_id": "codex", "project_id": "proj_halo"},
    ]


def _ids(sessions: list) -> list:
    return [s.get("id") for s in sessions]


# ---------------------------------------------------------------------------
# A. Rotation-leaf verification.
# ---------------------------------------------------------------------------


class TestLeafVerification(unittest.TestCase):
    def test_unrotated_thread_is_its_own_live_leaf(self):
        sessions = [{"id": "harness:a", "status": "idle"}]
        walk = sa.resolve_verified_leaf("harness:a", sessions=sessions)
        self.assertTrue(walk["verified"])
        self.assertFalse(walk["rotated"])
        self.assertEqual(walk["target_id"], "harness:a")
        leaf = sa._resolve_leaf_or_self("harness:a", sessions=sessions)
        self.assertEqual(leaf["leaf_id"], "harness:a")

    def test_single_and_multi_hop_chains(self):
        sessions = [
            {"id": "harness:a", "status": "idle", "rotated_to": "harness:b"},
            {"id": "harness:b", "status": "idle", "rotated_to": "harness:c"},
            {"id": "harness:c", "status": "idle"},
        ]
        one = sa._resolve_leaf_or_self("harness:a", sessions=sessions)
        self.assertTrue(one["verified"])
        self.assertEqual(one["leaf_id"], "harness:c")  # the terminal leaf, not b
        self.assertEqual(one["target_id"], "harness:c")
        self.assertEqual(one["hops"], 2)
        self.assertFalse(one["cycle_detected"])

    def test_cycle_detected_fails_closed(self):
        sessions = [
            {"id": "harness:a", "status": "idle", "rotated_to": "harness:b"},
            {"id": "harness:b", "status": "idle", "rotated_to": "harness:a"},
        ]
        walk = sa.resolve_verified_leaf("harness:a", sessions=sessions)
        self.assertFalse(walk["verified"])
        self.assertTrue(walk["cycle_detected"])
        # The marker still stands (the thread rotated away); the leaf does not
        # verify, so ``leaf_id`` falls back to the thread's own identity.
        self.assertTrue(walk["rotated"])
        self.assertEqual(sa._resolve_leaf_or_self("harness:a", sessions=sessions)["leaf_id"],
                         "harness:a")

    def test_self_loop_detected(self):
        sessions = [{"id": "harness:a", "status": "idle", "rotated_to": "harness:a"}]
        walk = sa.resolve_verified_leaf("harness:a", sessions=sessions)
        self.assertFalse(walk["verified"])
        self.assertTrue(walk["cycle_detected"])

    def test_missing_target_keeps_marker_but_unverified(self):
        sessions = [{"id": "harness:a", "status": "idle", "rotated_to": "harness:gone"}]
        walk = sa.resolve_verified_leaf("harness:a", sessions=sessions)
        self.assertFalse(walk["verified"])
        self.assertTrue(walk["missing_target"])
        self.assertTrue(walk["rotated"])
        self.assertEqual(sa._resolve_leaf_or_self("harness:a", sessions=sessions)["leaf_id"],
                         "harness:a")

    def test_truncation_at_max_hops(self):
        sessions = [
            {"id": "harness:n%d" % i, "status": "idle",
             **({"rotated_to": "harness:n%d" % (i + 1)} if i < 6 else {})}
            for i in range(7)
        ]
        walk = sa.resolve_verified_leaf("harness:n0", sessions=sessions, max_hops=3)
        self.assertFalse(walk["verified"])
        self.assertTrue(walk["truncated"])
        self.assertTrue(walk["rotated"])

    def test_injected_leaf_lookup_replaces_sessions(self):
        records = {"harness:a": {"rotated_to": "harness:b"}, "harness:b": {}}
        walk = sa.resolve_verified_leaf("harness:a", leaf_lookup=lambda sid: records.get(sid))
        self.assertTrue(walk["verified"])
        self.assertEqual(walk["target_id"], "harness:b")
        self.assertEqual(sa._resolve_leaf_or_self("harness:a", leaf_lookup=records.get)["leaf_id"],
                         "harness:b")

    def test_throwing_lookup_fails_closed_never_raises(self):
        def boom(_sid):
            raise RuntimeError("lookup exploded")

        walk = sa.resolve_verified_leaf("harness:a", leaf_lookup=boom)
        self.assertFalse(walk["verified"])
        self.assertTrue(walk["missing_target"])  # the record could not be read
        self.assertEqual(sa._resolve_leaf_or_self("harness:a", leaf_lookup=boom)["leaf_id"],
                         "harness:a")  # fail closed to the thread's own identity

    def test_start_record_consulted_when_index_misses(self):
        walk = sa.resolve_verified_leaf("harness:a", sessions=None,
                                        start_record={"id": "harness:a", "status": "idle"})
        self.assertTrue(walk["verified"])
        self.assertFalse(walk["rotated"])

    def test_harness_prefix_variants_resolve(self):
        # The root session is recorded WITHOUT the harness prefix; its marker
        # names the bare leaf id. The walk must still verify through the
        # prefix-variant index, and ``_same_thread`` must accept both spellings.
        sessions = [
            {"id": "halo-root", "status": "idle", "rotated_to": "leaf-1"},
            {"id": "harness:leaf-1", "status": "idle"},
        ]
        walk = sa._resolve_leaf_or_self("harness:halo-root", sessions=sessions)
        self.assertTrue(walk["verified"])
        self.assertEqual(walk["leaf_id"], "leaf-1")
        self.assertTrue(sa._same_thread("harness:leaf-1", "leaf-1"))
        self.assertTrue(sa._same_thread("halo-root", "harness:halo-root"))
        self.assertFalse(sa._same_thread("halo-root", "harness:other"))

    def test_build_session_index_exposes_id_variants(self):
        session = {"id": "halo-x", "status": "idle"}
        index = sa.build_session_index([session])
        self.assertIn("halo-x", index)
        self.assertIn("harness:halo-x", index)
        self.assertIs(sa._find_session("harness:halo-x", [session]), session)
        self.assertIsNone(sa._find_session("harness:missing", [session]))


# ---------------------------------------------------------------------------
# B. Pack attribution — explicit project evidence only.
# ---------------------------------------------------------------------------


class TestPackAttribution(unittest.TestCase):
    def test_thread_packs_channel_wins(self):
        proj = _halo_project()
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=_halo_sessions())
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_THREAD_PACKS)
        self.assertTrue(res["project_match"])
        self.assertFalse(res["conflict"])

    def test_seat_binding_channel(self):
        proj = _halo_project()
        proj["thread_packs"] = {}  # only the registered seat names the thread
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=_halo_sessions())
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_SEAT_THREAD)
        self.assertEqual(res["seat_handle"], "halo-lead")
        self.assertTrue(res["is_lead_seat"])  # the seat IS the lead binding

    def test_seat_handle_reported_when_stronger_channel_wins(self):
        # thread_packs outranks the seat channel, but the seat binding still
        # matches: the result reports both the winning source and the seat.
        proj = _halo_project()
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=_halo_sessions())
        self.assertEqual(res["source"], sa.SOURCE_THREAD_PACKS)
        self.assertEqual(res["seat_handle"], "halo-lead")

    def test_lead_mirror_channel(self):
        proj = _halo_project()
        proj["thread_packs"] = {}
        proj["packs"][0]["domain_alphas"] = []  # no registered seat: lead mirror only
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=_halo_sessions())
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_LEAD_THREAD)
        self.assertTrue(res["is_lead_seat"])

    def test_pack_thread_ids_roster_channel(self):
        proj = _halo_project()
        proj["thread_packs"] = {}
        proj["packs"][0]["thread_ids"] = ["harness:pup-1"]
        res = sa.attribute_thread_to_pack(proj, "harness:pup-1",
                                          sessions=[{"id": "harness:pup-1", "status": "idle"}])
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_PACK_THREAD_IDS)

    def test_verified_leaf_carries_its_pack(self):
        # The mirror names the LEAF (post-rebind shape); the root still carries
        # the rotation marker into it: the root attributes through its leaf.
        proj = _halo_project()
        proj["thread_packs"] = {"harness:halo-leaf": "pack_codex"}
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=_halo_sessions())
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_THREAD_PACKS)
        self.assertTrue(res["verified"])
        self.assertEqual(res["leaf_id"], "harness:halo-leaf")

    def test_conflicting_channels_fail_closed(self):
        proj = _halo_project()
        proj["thread_packs"] = {"harness:halo-root": "pack_codex"}
        proj["packs"][1]["domain_alphas"] = [_seat("neon-lead", "harness:halo-root")]
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=_halo_sessions())
        self.assertTrue(res["conflict"])
        self.assertIsNone(res["pack_id"])
        self.assertEqual(res["source"], None)

    def test_provider_profile_pack_id_is_never_read(self):
        # A session whose provider profile claims a Pack identity, with no
        # project channel naming it: attribution stays empty.
        proj = _halo_project()
        res = sa.attribute_thread_to_pack(
            proj, "harness:ghost",
            sessions=[{"id": "harness:ghost", "status": "idle", "pack_id": "pack_codex"}])
        self.assertIsNone(res["pack_id"])
        self.assertIsNone(res["source"])
        self.assertFalse(res["conflict"])

    def test_misleading_profile_does_not_override_channels(self):
        # The profile says "codex"; the explicit channel says pack_codex. The
        # channel wins — the profile is never consulted.
        proj = _halo_project()
        sessions = _halo_sessions()
        sessions[0]["pack_id"] = "neon"  # a lying provider profile
        res = sa.attribute_thread_to_pack(proj, "harness:halo-root", sessions=sessions)
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_THREAD_PACKS)

    def test_project_declaration_alone_never_grants_a_pack(self):
        proj = _halo_project()
        res = sa.attribute_thread_to_pack(
            proj, "harness:member",
            sessions=[{"id": "harness:member", "status": "idle", "project_id": "proj_halo"}])
        self.assertIsNone(res["pack_id"])
        self.assertTrue(res["project_match"])  # membership yes, Pack identity no

    def test_foreign_project_flag(self):
        proj = _halo_project()
        res = sa.attribute_thread_to_pack(
            proj, "harness:x",
            sessions=[{"id": "harness:x", "status": "idle", "project_id": "proj_other"}])
        self.assertTrue(res["foreign_project"])
        self.assertFalse(res["project_match"])

    def test_empty_thread_id_returns_defaults(self):
        res = sa.attribute_thread_to_pack(_halo_project(), "  ")
        self.assertIsNone(res["pack_id"])
        self.assertEqual(res["thread_id"], "")


# ---------------------------------------------------------------------------
# C. Seat-authority states — phase 1 (retirement) and phase 2 (successor).
# ---------------------------------------------------------------------------


class TestSeatAuthorityStates(unittest.TestCase):
    def _resolve(self, proj=None, pack=None, seat=None, **kw):
        proj = proj if proj is not None else _halo_project()
        pack = pack if pack is not None else _halo_codex_pack(proj)
        seat = seat if seat is not None else _seat()
        return sa.resolve_seat_authority(proj, pack, seat=seat, sessions=kw.pop("sessions", None), **kw)

    # --- holders ------------------------------------------------------------

    def test_live_binding_is_active_primary(self):
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        res = self._resolve(sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(res["retired_authority"])
        self.assertTrue(res["is_primary_pack"])
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], "harness:halo-root")
        self.assertTrue(res["successor_verified"])

    def test_binding_on_standby_pack_is_configured_standby(self):
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        proj = _halo_project()
        neon = proj["packs"][1]
        res = sa.resolve_seat_authority(proj, neon, sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_CONFIGURED_STANDBY)
        self.assertFalse(res["retired_authority"])
        self.assertFalse(res["is_primary_pack"])

    def test_is_primary_pack_false_when_another_pack_is_primary(self):
        proj = _halo_project()
        proj["primary_pack_id"] = "pack_neon"
        proj["packs"][1]["state"] = "active"  # explicit primary while active wins
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        res = self._resolve(proj=proj, sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(res["is_primary_pack"])

    def test_lineage_holder_is_active_primary_not_superseded(self):
        # The seat binding still names the pre-rotation root, but the queried
        # thread IS its verified leaf: the holder, never "superseded".
        res = self._resolve(thread_id="harness:halo-leaf", sessions=_halo_sessions())
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(res["retired_authority"])
        self.assertTrue(res["holder_via_lineage"])
        self.assertEqual(res["successor_thread_id"], "harness:halo-leaf")

    def test_registry_binding_seats_with_no_session_evidence(self):
        # sessions=None: the registered binding still seats the authority;
        # the unverifiable facts surface as successor_verified=False only.
        res = self._resolve(sessions=None)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(res["retired_authority"])
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertFalse(res["successor_verified"])

    # --- retired former leads ------------------------------------------------

    def test_drained_pack_former_lead(self):
        for state in ("quota_exhausted", "draining"):
            with self.subTest(state=state):
                proj = _halo_project(codex_state=state)
                sessions = _halo_sessions(root_archived=False, root_rotated_to="")
                res = self._resolve(proj=proj, sessions=sessions)
                self.assertEqual(res["authority_state"], sa.AUTHORITY_DRAINED_FORMER_LEAD)
                self.assertTrue(res["retired_authority"])
                self.assertEqual(res["retirement_reason"], sa.RETIRED_DRAINED_PACK)
                self.assertTrue(res["pack_drained"])

    def test_archived_without_rotation_is_retired_former_lead(self):
        sessions = _halo_sessions(root_rotated_to="")  # archived, never rotated
        res = self._resolve(sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_RETIRED_FORMER_LEAD)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ARCHIVED)
        # Nothing else is named: the successor fails closed unavailable.
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)

    def test_rotated_root_is_superseded(self):
        res = self._resolve(sessions=_halo_sessions())
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertFalse(res["holder_via_lineage"])

    def test_rebound_seat_supersedes_the_former_thread(self):
        proj = _halo_project()
        new = "harness:halo-new"
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", new)]
        proj["packs"][0]["lead_thread_id"] = new
        proj["thread_packs"] = {new: "pack_codex"}
        sessions = _halo_sessions(root_rotated_to=new)
        sessions = [s for s in sessions if s["id"] == "harness:halo-root"]  # new has none
        res = self._resolve(proj=proj, seat=_seat("halo-lead", new), thread_id="harness:halo-root",
                            sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_SUPERSEDED)

    def test_stale_root_rotated_but_not_archived_still_retires(self):
        sessions = _halo_sessions(root_archived=False)
        res = self._resolve(sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        # The unarchived idle leaf holds the seat as successor.
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], "harness:halo-leaf")
        self.assertFalse(res["successor_session"]["archived"])

    def test_retirement_reason_precedence(self):
        # rebound > rotated > archived > drained, all at once.
        proj = _halo_project(codex_state="quota_exhausted")
        new = "harness:halo-new"
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", new)]
        proj["packs"][0]["lead_thread_id"] = new
        proj["thread_packs"] = {new: "pack_codex"}
        root = {"id": "harness:halo-root", "status": "idle", "archived": True,
                "rotated_to": new, "project_id": "proj_halo"}
        res = self._resolve(proj=proj, seat=_seat("halo-lead", new), thread_id="harness:halo-root",
                            sessions=[root])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_SUPERSEDED)

    def test_former_thread_dropped_from_mirrors_ties_by_rotation_record(self):
        # The cutover rebound case: the former thread is in NO mirror channel,
        # but its own rotated_to points into the seat's lineage — the tie is
        # positive attribution and the retirement must still be evaluated.
        proj = _halo_project()
        new = "harness:halo-new"
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", new)]
        proj["packs"][0]["lead_thread_id"] = new
        proj["thread_packs"] = {new: "pack_codex"}
        root = {"id": "harness:halo-root", "status": "idle", "archived": False,
                "rotated_to": new, "project_id": "proj_halo"}
        res = self._resolve(proj=proj, seat=_seat("halo-lead", new), thread_id="harness:halo-root",
                            sessions=[root])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertTrue(res["retired_authority"])
        self.assertFalse(res["holder_via_lineage"])

    def test_multi_hop_chain_ties_through_terminal_leaf(self):
        # old -> mid -> binding: the verified terminal leaf is the seat binding.
        bind = "harness:bind"
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", bind)]
        proj["packs"][0]["lead_thread_id"] = bind
        proj["thread_packs"] = {bind: "pack_codex"}
        sessions = [
            {"id": "harness:old", "status": "idle", "rotated_to": "harness:mid",
             "project_id": "proj_halo"},
            {"id": "harness:mid", "status": "idle", "rotated_to": bind, "project_id": "proj_halo"},
            {"id": bind, "status": "idle", "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, seat=_seat("halo-lead", bind), thread_id="harness:old",
                            sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], bind)

    # --- the phase-separation guard: retirement never fails open --------------

    def test_confirmed_cutover_with_missing_successor_stays_retired(self):
        # THE wp-bl9.6 guard: a confirmed retirement is never reversed
        # (fail-open) by an unresolvable successor.
        proj = _halo_project()
        new = "harness:halo-new"
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", new)]
        proj["packs"][0]["lead_thread_id"] = new
        proj["thread_packs"] = {new: "pack_codex"}
        root = {"id": "harness:halo-root", "status": "idle", "archived": False,
                "rotated_to": new, "project_id": "proj_halo"}
        res = self._resolve(proj=proj, seat=_seat("halo-lead", new), thread_id="harness:halo-root",
                            sessions=[root])
        self.assertTrue(res["retired_authority"])  # stands on its own facts
        self.assertEqual(res["retirement_reason"], sa.RETIRED_SUPERSEDED)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)
        self.assertIsNone(res["successor_thread_id"])
        self.assertFalse(res["successor_verified"])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)

    def test_rotated_root_with_missing_leaf_stays_retired(self):
        sessions = _halo_sessions()
        sessions = [s for s in sessions if s["id"] == "harness:halo-root"]
        res = self._resolve(sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)

    def test_archived_successor_candidate_is_rejected(self):
        sessions = _halo_sessions(leaf_archived=True)
        res = self._resolve(sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)

    def test_foreign_successor_candidate_never_voids_retirement(self):
        # Phase separation: the retired thread's verdict stands on its own
        # facts; a successor candidate sitting in another project is rejected
        # as a candidate — it does NOT turn the result into unrelated_project.
        # The evaluated thread IS the seat binding (seat-specific evidence,
        # wp-bl9.6 F1); its marker points at a session that no longer exists,
        # and the divergent lead mirror names a foreign thread.
        proj = _halo_project()
        fresh = "harness:halo-fresh"
        proj["packs"][0]["lead_thread_id"] = fresh  # divergent lead mirror
        proj["thread_packs"] = {"harness:halo-root": "pack_codex", fresh: "pack_codex"}
        sessions = [
            {"id": "harness:halo-root", "status": "idle", "rotated_to": "harness:mid-gone",
             "project_id": "proj_halo"},
            {"id": fresh, "status": "idle", "project_id": "proj_other"},  # foreign lead candidate
        ]
        res = self._resolve(proj=proj, sessions=sessions)  # default seat: halo-lead @ root
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertNotEqual(res["authority_state"], sa.AUTHORITY_UNRELATED_PROJECT)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)
        self.assertIsNone(res["successor_thread_id"])

    # --- ambiguous successor --------------------------------------------------

    def test_distinct_verified_candidates_race_ambiguous(self):
        bind, lead = "harness:seatA", "harness:leadB"
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", bind)]
        proj["packs"][0]["lead_thread_id"] = lead
        proj["thread_packs"] = {}
        sessions = [
            {"id": bind, "status": "idle", "rotated_to": "harness:leafA2", "project_id": "proj_halo"},
            {"id": "harness:leafA2", "status": "idle", "project_id": "proj_halo"},
            {"id": lead, "status": "idle", "rotated_to": "harness:leafB2", "project_id": "proj_halo"},
            {"id": "harness:leafB2", "status": "idle", "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, seat=_seat("halo-lead", bind), thread_id=bind,
                            sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_AMBIGUOUS)
        self.assertIsNone(res["successor_thread_id"])
        self.assertIsNone(res["successor_session"])
        self.assertFalse(res["successor_verified"])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)

    def test_cyclic_chain_is_corrupt_evidence_ambiguous(self):
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", "harness:cycA")]
        proj["packs"][0]["lead_thread_id"] = ""
        proj["thread_packs"] = {}
        sessions = [
            {"id": "harness:cycA", "status": "idle", "rotated_to": "harness:cycB",
             "project_id": "proj_halo"},
            {"id": "harness:cycB", "status": "idle", "rotated_to": "harness:cycA",
             "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, seat=_seat("halo-lead", "harness:cycA"),
                            thread_id="harness:cycA", sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_AMBIGUOUS)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)

    def test_ambiguous_clears_every_field_verified_first_cyclic_later(self):
        # wp-bl9.6 F2: a cyclic candidate seen AFTER a verified holder must
        # not leave the verified candidate's id/session/verified populated.
        # Ambiguity has ONE clearing path: all three successor fields clear
        # together, whatever the collection order.
        proj = _halo_project()
        mid = "harness:mid-live"
        cyc = "harness:cycA"
        proj["packs"][0]["lead_thread_id"] = cyc  # the cyclic chain is the lead candidate
        proj["thread_packs"] = {}
        sessions = [
            {"id": "harness:halo-root", "status": "idle", "rotated_to": mid,
             "project_id": "proj_halo"},
            {"id": mid, "status": "idle", "project_id": "proj_halo"},
            {"id": cyc, "status": "idle", "rotated_to": "harness:cycB",
             "project_id": "proj_halo"},
            {"id": "harness:cycB", "status": "idle", "rotated_to": cyc,
             "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, sessions=sessions, thread_id="harness:halo-root")
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_AMBIGUOUS)
        self.assertIsNone(res["successor_thread_id"])
        self.assertIsNone(res["successor_session"])
        self.assertFalse(res["successor_verified"])

    # --- exclusions & fail-closed states --------------------------------------

    def test_foreign_thread_is_unrelated_project(self):
        sessions = _halo_sessions()
        sessions[0]["project_id"] = "proj_other"
        res = self._resolve(sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNRELATED_PROJECT)
        self.assertFalse(res["retired_authority"])

    def test_stranger_thread_is_unattributed(self):
        res = self._resolve(thread_id="harness:stranger", sessions=_halo_sessions())
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)
        self.assertFalse(res["retired_authority"])

    def test_lineage_without_evidence_is_unattributed(self):
        # The leaf is plausible only if the binding's chain VERIFIES; with no
        # sessions at all the tie is unverifiable and fails closed.
        res = self._resolve(thread_id="harness:halo-leaf", sessions=None)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)

    def test_thread_attributed_to_another_pack_is_unattributed(self):
        res = self._resolve(thread_id="harness:neon-t", sessions=_halo_sessions())
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)

    # --- wp-bl9.6 F1: bare Pack membership is NOT seat evidence --------------

    def test_roster_pup_is_unattributed_not_superseded(self):
        # A Pup on the Pack's thread roster: bare membership. The seat's
        # resolver must refuse it — never label it a superseded former holder.
        proj = _halo_project()
        proj["packs"][0]["thread_ids"] = ["harness:pup-1"]
        sessions = _halo_sessions() + [
            {"id": "harness:pup-1", "status": "running", "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, sessions=sessions, thread_id="harness:pup-1")
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)
        self.assertFalse(res["retired_authority"])
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)
        self.assertIn("not seat evidence", res["reason"])

    def test_sibling_seat_holder_is_unattributed_for_the_other_seat(self):
        # The sibling seat's binding attributes its own thread to the same
        # Pack — but for THIS seat's resolver it is bare membership:
        # unattributed, never "superseded". The sibling's own resolver still
        # seats it (legitimate simultaneous seats keep working).
        proj = _halo_project()
        sib = "harness:sib-thread"
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead"), _seat("halo-second", sib)]
        sessions = _halo_sessions(root_archived=False, root_rotated_to="") + [
            {"id": sib, "status": "idle", "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, sessions=sessions, thread_id=sib)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)
        self.assertFalse(res["retired_authority"])

        own = sa.resolve_seat_authority(proj, _halo_codex_pack(proj),
                                        seat=_seat("halo-second", sib), sessions=sessions)
        self.assertEqual(own["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(own["retired_authority"])

    def test_bare_thread_packs_membership_is_unattributed(self):
        # A stray thread_packs entry — no seat binding, no lead mirror, no
        # roster, no rotation tie — is bare membership: the seat's resolver
        # refuses to evaluate, let alone supersede, the thread.
        proj = _halo_project()
        loose = "harness:loose-thread"
        proj["thread_packs"][loose] = "pack_codex"
        sessions = _halo_sessions() + [
            {"id": loose, "status": "idle", "project_id": "proj_halo"},
        ]
        res = self._resolve(proj=proj, sessions=sessions, thread_id=loose)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)
        self.assertFalse(res["retired_authority"])

    def test_conflicting_attribution_is_ambiguous(self):
        proj = _halo_project()
        proj["thread_packs"] = {"harness:halo-root": "pack_codex"}
        proj["packs"][1]["domain_alphas"] = [_seat("neon-lead", "harness:halo-root")]
        res = self._resolve(proj=proj, sessions=_halo_sessions())
        self.assertEqual(res["authority_state"], sa.AUTHORITY_AMBIGUOUS)

    def test_pack_not_listed_in_project_is_unavailable(self):
        res = sa.resolve_seat_authority(_halo_project(), {"id": "pack_ghost", "state": "active"},
                                        seat=_seat(), sessions=[])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNAVAILABLE)
        self.assertFalse(res["retired_authority"])

    def test_project_without_id_is_unavailable(self):
        res = sa.resolve_seat_authority({"name": "no id"}, _halo_project()["packs"][0],
                                        seat=_seat(), sessions=[])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNAVAILABLE)

    def test_seatless_seat_is_seatless(self):
        proj = _halo_project()
        proj["packs"][0]["lead_thread_id"] = ""
        proj["thread_packs"] = {}
        res = sa.resolve_seat_authority(proj, proj["packs"][0], seat={"handle": "ghost"},
                                        sessions=[])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SEATLESS)

    def test_paused_pack_cannot_confirm_a_holder(self):
        proj = _halo_project(codex_state="paused")
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        res = self._resolve(proj=proj, sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNAVAILABLE)
        self.assertFalse(res["retired_authority"])

    def test_prefix_variant_binding_is_the_same_seat(self):
        # The registry spells the binding bare, the query carries the harness
        # prefix: same thread, not "unattributed" and not "superseded".
        proj = _halo_project(root_thread="halo-root")
        proj["thread_packs"] = {"halo-root": "pack_codex"}
        sessions = [{"id": "harness:halo-root", "status": "idle", "project_id": "proj_halo"}]
        res = sa.resolve_seat_authority(proj, _halo_codex_pack(proj),
                                        seat=_seat("halo-lead", "halo-root"),
                                        thread_id="harness:halo-root", sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(res["retired_authority"])

    def test_injected_leaf_lookup_drives_the_whole_resolver(self):
        # sessions=None + leaf_lookup: the pure path, end to end.
        records = {
            "harness:halo-root": {"rotated_to": "harness:halo-leaf", "project_id": "proj_halo"},
            "harness:halo-leaf": {"project_id": "proj_halo"},
        }
        res = sa.resolve_seat_authority(_halo_project(), _halo_codex_pack(_halo_project()),
                                        seat=_seat(), thread_id="harness:halo-root",
                                        leaf_lookup=lambda sid: records.get(sid))
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], "harness:halo-leaf")
        self.assertTrue(res["successor_verified"])
        # The leaf queried directly is the lineage holder on the same evidence.
        leaf_res = sa.resolve_seat_authority(_halo_project(), _halo_codex_pack(_halo_project()),
                                             seat=_seat(), thread_id="harness:halo-leaf",
                                             leaf_lookup=lambda sid: records.get(sid))
        self.assertEqual(leaf_res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertTrue(leaf_res["holder_via_lineage"])


# ---------------------------------------------------------------------------
# D. The Halo scenarios from the wp-bl9.6 brief, end to end.
# ---------------------------------------------------------------------------


class TestHaloScenarios(unittest.TestCase):
    def test_archived_root_unarchived_idle_leaf(self):
        proj = _halo_project()
        sessions = _halo_sessions()  # root archived+rotated; leaf idle, unarchived
        root = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                         thread_id="harness:halo-root", sessions=sessions)
        self.assertEqual(root["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertTrue(root["retired_authority"])
        self.assertEqual(root["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(root["successor_thread_id"], "harness:halo-leaf")
        self.assertEqual(root["successor_session"]["status"], "idle")
        self.assertFalse(root["successor_session"]["archived"])

        leaf = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                         thread_id="harness:halo-leaf", sessions=sessions)
        self.assertEqual(leaf["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertTrue(leaf["holder_via_lineage"])

        binding = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                            sessions=sessions)
        self.assertEqual(binding["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)

    def test_both_provider_profiles_codex_distinct_project_seats(self):
        # Both sessions claim provider profile "codex"; the project seats are
        # distinct (p1/s1 vs p2/s2). Authority must follow the project records.
        proj = {
            "id": "proj_two", "name": "Two", "primary_pack_id": "p1",
            "packs": [
                {"id": "p1", "state": "active", "priority": 1,
                 "lead_alpha_handle": "s1", "lead_thread_id": "harness:t1",
                 "domain_alphas": [_seat("s1", "harness:t1")]},
                {"id": "p2", "state": "active", "priority": 2,
                 "lead_alpha_handle": "s2", "lead_thread_id": "harness:t2",
                 "domain_alphas": [_seat("s2", "harness:t2")]},
            ],
            "thread_packs": {"harness:t1": "p1", "harness:t2": "p2"},
        }
        sessions = [
            {"id": "harness:t1", "status": "idle", "pack_id": "codex", "project_id": "proj_two"},
            {"id": "harness:t2", "status": "idle", "pack_id": "codex", "project_id": "proj_two"},
        ]
        a1 = sa.attribute_thread_to_pack(proj, "harness:t1", sessions=sessions)
        a2 = sa.attribute_thread_to_pack(proj, "harness:t2", sessions=sessions)
        self.assertEqual((a1["pack_id"], a1["seat_handle"]), ("p1", "s1"))
        self.assertEqual((a2["pack_id"], a2["seat_handle"]), ("p2", "s2"))

        r1 = sa.resolve_seat_authority(proj, proj["packs"][0], seat=_seat("s1", "harness:t1"),
                                       sessions=sessions)
        r2 = sa.resolve_seat_authority(proj, proj["packs"][1], seat=_seat("s2", "harness:t2"),
                                       sessions=sessions)
        self.assertEqual(r1["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertTrue(r1["is_primary_pack"])
        self.assertEqual(r2["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(r2["is_primary_pack"])
        self.assertNotEqual(r1["pack_id"], r2["pack_id"])

    def test_explicit_standby_holder(self):
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        neon = proj["packs"][1]
        res = sa.resolve_seat_authority(proj, neon, sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_CONFIGURED_STANDBY)
        self.assertFalse(res["retired_authority"])
        self.assertEqual(res["successor_thread_id"], "harness:neon-t")
        # The standby thread's provider profile says "codex"; irrelevant.
        self.assertEqual(res["thread_session"]["pack_id"], "codex")

    def test_stale_root_rotated_not_archived(self):
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=False)
        root = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                         thread_id="harness:halo-root", sessions=sessions)
        self.assertEqual(root["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertEqual(root["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(root["successor_thread_id"], "harness:halo-leaf")

        leaf = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                         thread_id="harness:halo-leaf", sessions=sessions)
        self.assertEqual(leaf["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertTrue(leaf["holder_via_lineage"])

    def test_cross_project_thread_excluded(self):
        proj = _halo_project()
        sessions = _halo_sessions()
        sessions[0]["project_id"] = "proj_other"
        res = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                        thread_id="harness:halo-root", sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNRELATED_PROJECT)
        self.assertFalse(res["retired_authority"])
        self.assertIn("proj_other", res["reason"])

    def test_cross_project_seat_binding_excluded(self):
        # The seat's OWN binding session belongs to another project.
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        sessions[0]["project_id"] = "proj_other"
        res = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                        sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNRELATED_PROJECT)


# ---------------------------------------------------------------------------
# D2. wp-bl9.6 F3: the real drained-Halo cutover, end to end.
# ---------------------------------------------------------------------------


def _drained_cutover_project(*, gpt_state: str = "active") -> dict:
    """The real F3 shape: old Neon Pack draining, distinct GPT (codex) Pack
    the project's active primary, Halo seat riding the draining Pack."""
    root = "harness:halo-root"
    return {
        "id": "proj_halo", "name": "Halo", "primary_pack_id": "pack_codex",
        "packs": [
            {"id": "pack_neon", "state": "draining", "priority": 1,
             "lead_alpha_handle": "halo-lead", "lead_thread_id": root,
             "domain_alphas": [_seat("halo-lead", root)]},
            {"id": "pack_codex", "state": gpt_state, "priority": 2,
             "lead_alpha_handle": "gpt-lead", "lead_thread_id": "harness:gpt-lead",
             "domain_alphas": [_seat("gpt-lead", "harness:gpt-lead")]},
        ],
        "thread_packs": {root: "pack_neon", "harness:halo-leaf": "pack_neon",
                         "harness:gpt-lead": "pack_codex"},
    }


def _drained_sessions(*, root_rotated_to: str = "", root_status: str = "idle",
                      root_archived: bool = False) -> list:
    """Halo root (and its leaf) on the draining Neon Pack, plus the GPT lead.

    Every session carries the provider-profile ``pack_id`` "codex" — on
    purpose: the project records, never the profile, separate the two Packs.
    """
    root = {"id": "harness:halo-root", "status": root_status, "archived": root_archived,
            "pack_id": "codex", "project_id": "proj_halo"}
    if root_rotated_to:
        root["rotated_to"] = root_rotated_to
    return [
        root,
        {"id": "harness:halo-leaf", "status": "idle", "archived": False,
         "pack_id": "codex", "project_id": "proj_halo"},
        {"id": "harness:gpt-lead", "status": "idle", "archived": False,
         "pack_id": "codex", "project_id": "proj_halo"},
    ]


class TestDrainedCutoverSuccessor(unittest.TestCase):
    """wp-bl9.6 F3: the drained Halo stale-root / unarchived idle-leaf
    cutover. The old Neon Pack drains while a distinct GPT Pack is the
    project's active primary; the Halo root AND leaf both retire, and
    neither resolution may point at the old leaf as successor: the
    successor is the verified active primary Lead of the same project, or
    — when none verifies — the retirement persists with no redirect."""

    def _neon(self, proj):
        return next(p for p in proj["packs"] if p["id"] == "pack_neon")

    def test_unrotated_draining_lead_with_actual_active_successor(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions()  # root never rotated
        res = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                        sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_DRAINED_PACK)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_DRAINED_FORMER_LEAD)
        self.assertTrue(res["pack_drained"])
        # The successor is the active primary Lead — resolved through the
        # project records, never the drained Pack's own lineage.
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], "harness:gpt-lead")
        self.assertTrue(res["successor_verified"])
        self.assertEqual(res["successor_session"]["project_id"], "proj_halo")

    def test_root_and_leaf_cutover_neither_redirects_to_old_leaf(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_rotated_to="harness:halo-leaf")
        leaf_id = "harness:halo-leaf"

        root = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                         thread_id="harness:halo-root", sessions=sessions)
        self.assertTrue(root["retired_authority"])
        self.assertEqual(root["retirement_reason"], sa.RETIRED_ROTATED)
        self.assertEqual(root["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        # Neither may point at the old leaf: it is retired authority on the
        # drained Pack, not a successor.
        self.assertNotEqual(root["successor_thread_id"], leaf_id)
        self.assertEqual(root["successor_thread_id"], "harness:gpt-lead")
        self.assertTrue(root["successor_verified"])

        leaf = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                         thread_id=leaf_id, sessions=sessions)
        self.assertTrue(leaf["retired_authority"])
        self.assertEqual(leaf["retirement_reason"], sa.RETIRED_DRAINED_PACK)
        self.assertEqual(leaf["authority_state"], sa.AUTHORITY_DRAINED_FORMER_LEAD)
        self.assertTrue(leaf["holder_via_lineage"])
        self.assertNotEqual(leaf["successor_thread_id"], leaf_id)
        self.assertEqual(leaf["successor_thread_id"], "harness:gpt-lead")

    def test_drained_no_active_primary_persists_without_redirect(self):
        # The GPT Pack is paused, not active: no verifiable successor exists.
        # The retirement persists — no redirect into any Pack's lineage.
        proj = _drained_cutover_project(gpt_state="paused")
        sessions = _drained_sessions(root_rotated_to="harness:halo-leaf")
        res = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                        thread_id="harness:halo-root", sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)
        self.assertIsNone(res["successor_thread_id"])
        self.assertFalse(res["successor_verified"])

    def test_archived_drained_seat_retires_and_redirects_to_active_primary(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_archived=True)  # archived + drained, never rotated
        res = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                        sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_ARCHIVED)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_RETIRED_FORMER_LEAD)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], "harness:gpt-lead")

    def test_busy_drained_lead_retires_but_guard_still_counts_it(self):
        # F3 + wp-bl9.5: a RUNNING lead on the draining Pack does not keep
        # authority (retirement is Pack-state driven), and the busy guard
        # still counts the thread — the guard pins in-flight work, not
        # authority.
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_status="running")
        busy = _projects._active_pack_session_threads(proj, "pack_neon", sessions)
        self.assertIn("harness:halo-root", _ids(busy))
        res = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                        sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_DRAINED_PACK)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_HOLDING)
        self.assertEqual(res["successor_thread_id"], "harness:gpt-lead")

    def test_foreign_lead_mirror_candidate_rejected_retirement_stands(self):
        # The active primary's lead mirror names a foreign thread: rejected
        # as a candidate — the retirement stands, successor unavailable, and
        # the result is NOT unrelated_project.
        proj = _drained_cutover_project()
        proj["packs"][1]["lead_thread_id"] = "harness:gpt-foreign"
        proj["thread_packs"]["harness:gpt-foreign"] = "pack_codex"
        sessions = _drained_sessions() + [
            {"id": "harness:gpt-foreign", "status": "idle", "project_id": "proj_other"},
        ]
        res = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                        sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_DRAINED_PACK)
        self.assertNotEqual(res["authority_state"], sa.AUTHORITY_UNRELATED_PROJECT)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)
        self.assertIsNone(res["successor_thread_id"])

    def test_cyclic_primary_lead_candidate_is_ambiguous_not_a_redirect(self):
        # The active primary's lead chain is cyclic (corrupt evidence):
        # ambiguous, fully cleared — never a redirect into the drained Pack.
        proj = _drained_cutover_project()
        proj["packs"][1]["lead_thread_id"] = "harness:gpt-cycA"
        proj["thread_packs"]["harness:gpt-cycA"] = "pack_codex"
        proj["thread_packs"]["harness:gpt-cycB"] = "pack_codex"
        sessions = _drained_sessions() + [
            {"id": "harness:gpt-cycA", "status": "idle", "rotated_to": "harness:gpt-cycB",
             "project_id": "proj_halo"},
            {"id": "harness:gpt-cycB", "status": "idle", "rotated_to": "harness:gpt-cycA",
             "project_id": "proj_halo"},
        ]
        res = sa.resolve_seat_authority(proj, self._neon(proj), seat=_seat(),
                                        sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_DRAINED_PACK)
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_AMBIGUOUS)
        self.assertIsNone(res["successor_thread_id"])
        self.assertIsNone(res["successor_session"])
        self.assertFalse(res["successor_verified"])


# ---------------------------------------------------------------------------
# E. wp-bl9.5 busy-guard regressions — guard and resolver must agree.
# ---------------------------------------------------------------------------


class TestBusyGuardRegression(unittest.TestCase):
    def test_rotated_archived_root_never_pins_even_when_running(self):
        # wp-bl9.5 regression: archived / rotated-away sessions never count,
        # whatever their status. wp-bl9.6: the resolver retires the same root.
        proj = _halo_project()
        sessions = _halo_sessions()
        sessions[0]["status"] = "running"  # archived + rotated_to root
        busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
        self.assertNotIn("harness:halo-root", _ids(busy))
        res = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                        thread_id="harness:halo-root", sessions=sessions)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)

    def test_busy_holder_pins_and_holds(self):
        # The leaf (post-cutover mirror shape) running: the guard pins the
        # primary Pack on it, and the resolver seats it as the live holder.
        proj = _halo_project()
        proj["thread_packs"]["harness:halo-leaf"] = "pack_codex"
        sessions = _halo_sessions(leaf_status="running")
        busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
        self.assertIn("harness:halo-leaf", _ids(busy))
        res = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                        thread_id="harness:halo-leaf", sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertFalse(res["retired_authority"])

    def test_idle_and_error_threads_never_pin(self):
        proj = _halo_project()
        proj["thread_packs"]["harness:halo-leaf"] = "pack_codex"
        for status in ("idle", "error", "done"):
            with self.subTest(status=status):
                sessions = _halo_sessions(leaf_status=status)
                busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
                self.assertNotIn("harness:halo-leaf", _ids(busy))

    def test_queued_thread_pins(self):
        proj = _halo_project()
        proj["thread_packs"]["harness:halo-leaf"] = "pack_codex"
        sessions = _halo_sessions(leaf_status="queued")
        busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
        self.assertIn("harness:halo-leaf", _ids(busy))

    def test_provider_profile_divergence_is_the_m1_boundary(self):
        # LEGACY COMPATIBILITY (not authority): the wp-bl9.5 guard keeps its
        # legacy provider-profile fallback for TRULY UNBOUND old fixtures — a
        # session with no project declaration whose ``pack_id`` happens to
        # equal a Pack id still pins it (conservative: over-pinning is the
        # safe direction). The profile value infers no authority: the wp-bl9.6
        # resolver refuses that channel outright (the same session is
        # unattributed and can never seat authority), and a session that
        # declares a FOREIGN project can never pin through a profile
        # collision (test_foreign_project_never_pins_via_profile_collision).
        proj = _halo_project()
        sessions = _halo_sessions() + [
            {"id": "harness:ghost", "status": "running", "pack_id": "pack_codex"},
        ]
        busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
        self.assertIn("harness:ghost", _ids(busy))  # guard: legacy channel pins
        res = sa.resolve_seat_authority(proj, _halo_codex_pack(proj), seat=_seat(),
                                        thread_id="harness:ghost", sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_UNATTRIBUTED)  # resolver: refuses
        self.assertFalse(res["retired_authority"])

    def test_profile_value_never_skips_a_project_declared_thread(self):
        # wp-bl9.5 fix (M2b): the Halo sessions all say profile "codex" — a
        # value matching no Pack id. It is never an attribution channel, and
        # it no longer SKIPS the thread either (the old mismatched-profile
        # skip was a wrong unpin of live work): authoritative attribution
        # finds no Pack for the leaf, so the conservative project-declared
        # fallback keeps the in-flight pin on pack_codex.
        proj = _halo_project()
        sessions = _halo_sessions(leaf_status="running")
        busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
        self.assertIn("harness:halo-leaf", _ids(busy))

    def test_thread_packs_channel_agreement(self):
        # Guard and resolver attribute through the SAME explicit channel.
        proj = _halo_project()
        proj["thread_packs"]["harness:halo-leaf"] = "pack_codex"
        sessions = _halo_sessions()
        del sessions[1]["pack_id"]  # no profile fallback: only the map names it
        sessions[1]["status"] = "thinking"
        busy = _projects._active_pack_session_threads(proj, "pack_codex", sessions)
        self.assertIn("harness:halo-leaf", _ids(busy))
        res = sa.attribute_thread_to_pack(proj, "harness:halo-leaf", sessions=sessions)
        self.assertEqual(res["pack_id"], "pack_codex")
        self.assertEqual(res["source"], sa.SOURCE_THREAD_PACKS)

    def test_two_provider_profiles_codex_distinct_pack_bindings(self):
        # wp-bl9.5 fix (M2b): two running/queued threads whose provider
        # profiles both say "codex" but whose authoritative bindings name
        # distinct Packs pin exactly their own Pack — never each other's,
        # never dropped. Before the fix both were attributed "codex",
        # matched no queried Pack id, and were skipped: a wrong unpin.
        proj = _halo_project()
        proj["thread_packs"]["harness:beta-a"] = "pack_codex"
        proj["thread_packs"]["harness:pup-b"] = "pack_neon"
        sessions = [
            {"id": "harness:beta-a", "status": "running", "pack_id": "codex",
             "project_id": "proj_halo"},
            {"id": "harness:pup-b", "status": "queued", "pack_id": "codex",
             "project_id": "proj_halo"},
        ]
        codex_busy = _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions))
        neon_busy = _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions))
        self.assertEqual(codex_busy, ["harness:beta-a"])
        self.assertEqual(neon_busy, ["harness:pup-b"])

    def test_roster_binding_pins_its_pack_despite_profile_value(self):
        # The actual running/queued Beta/Pup Pack binding: a Beta on
        # pack_codex's roster pins that Pack even though its profile says
        # "codex" (the pre-fix guard attributed it "codex", matched no Pack
        # id and skipped it entirely — a wrong unpin of a rostered Beta).
        proj = _halo_project()
        proj["packs"][0]["thread_ids"] = ["harness:beta-roster"]
        sessions = [{"id": "harness:beta-roster", "status": "running",
                     "pack_id": "codex"}]
        self.assertIn("harness:beta-roster",
                      _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions)))
        self.assertNotIn("harness:beta-roster",
                         _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions)))

    def test_ambiguous_attribution_falls_back_conservatively(self):
        # Conflicting resolver channels (a codex domain seat vs a neon
        # roster binding over the same thread): no Pack is guessed — the
        # ambiguous attribution degrades to "" and the conservative
        # fallbacks keep the in-flight pin on both sides (no wrong-pack
        # pin, no unpin of live work).
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"].append(_seat("halo-second", "harness:sib-amb"))
        proj["packs"][1]["thread_ids"] = ["harness:sib-amb"]
        sessions = [{"id": "harness:sib-amb", "status": "running", "pack_id": "codex",
                     "project_id": "proj_halo"}]
        codex_busy = _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions))
        neon_busy = _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions))
        self.assertIn("harness:sib-amb", codex_busy)
        self.assertIn("harness:sib-amb", neon_busy)

    def test_stale_mirror_conflict_pins_the_contended_worker(self):
        # Reviewer blocker regression: a STALE thread_packs mirror entry
        # claims pack_neon while the authoritative roster binding names
        # pack_codex. The mirror must not short-circuit the resolver's
        # conflict arbitration: the contested running worker pins BOTH
        # plausible Packs (conservative over-pin), and the queried
        # authoritative Pack is never under-pinned.
        proj = _halo_project()
        proj["thread_packs"]["harness:beta-c"] = "pack_neon"   # stale mirror -> neon
        proj["packs"][0]["thread_ids"] = ["harness:beta-c"]    # authoritative roster -> codex
        sessions = [{"id": "harness:beta-c", "status": "running", "pack_id": "codex"}]
        res = sa.attribute_thread_to_pack(proj, "harness:beta-c", sessions=sessions)
        self.assertTrue(res["conflict"])                       # resolver arbitrates: contested
        self.assertIn("harness:beta-c",
                      _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions)))
        self.assertIn("harness:beta-c",
                      _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions)))

    def test_foreign_project_never_pins_via_profile_collision(self):
        # A session explicitly declaring ANOTHER project can never pin this
        # project's Pack through a provider-profile collision: the profile
        # value is not a project Pack identifier and infers no authority.
        proj = _halo_project()
        sessions = [{"id": "harness:stranger", "status": "running",
                     "pack_id": "pack_codex", "project_id": "proj_other"}]
        self.assertNotIn("harness:stranger",
                         _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions)))
        self.assertNotIn("harness:stranger",
                         _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions)))

    def test_alias_seat_binding_and_queued_worker_pin_under_conflict(self):
        # Alias + queued coverage: the codex seat is recorded with the BARE
        # id "halo-leaf" while the queued worker's resolved id carries the
        # "harness:" prefix, and a stale mirror claims pack_neon. The
        # resolver finds a contested claim; the queried Pack that alias-binds
        # the worker still pins (truly unbound: no project declaration).
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"] = [_seat("halo-lead", "halo-leaf")]  # bare alias seat
        proj["thread_packs"]["harness:halo-leaf"] = "pack_neon"               # stale mirror -> neon
        sessions = _halo_sessions(leaf_status="queued")
        sessions[1].pop("project_id")
        self.assertIn("harness:halo-leaf",
                      _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions)))
        self.assertIn("harness:halo-leaf",
                      _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions)))

    def test_rotated_leaf_lead_binding_pins_under_stale_mirror_conflict(self):
        # Rotation-leaf coverage: post-cutover the codex lead mirror sits on
        # the LEAF while a stale mirror claims the leaf thread for pack_neon.
        # The resolver's conflict arbitration keeps the queried seat Pack
        # conservatively pinned for the running leaf holder.
        proj = _halo_project()
        proj["packs"][0]["lead_thread_id"] = "harness:halo-leaf"  # lead rebound to the leaf
        proj["thread_packs"]["harness:halo-leaf"] = "pack_neon"   # stale mirror -> neon
        sessions = _halo_sessions(leaf_status="running")
        sessions[1].pop("project_id")
        self.assertIn("harness:halo-leaf",
                      _ids(_projects._active_pack_session_threads(proj, "pack_codex", sessions)))
        self.assertIn("harness:halo-leaf",
                      _ids(_projects._active_pack_session_threads(proj, "pack_neon", sessions)))

    def test_resolver_failure_pins_plausible_bindings_conservatively(self):
        # Reviewer correction (narrow fail-closed under-pin): when the
        # resolver RAISES or returns malformed evidence, the queried Pack
        # that plausibly binds the thread — mirror entry, domain seat or
        # lead mirror, none of them with a project declaration — stays
        # conservatively pinned. The mirror is never exclusive attribution:
        # an unrelated unbound Pack does not pin. A same-project declaration
        # still pins, and a foreign profile collision never pins.
        proj = _halo_project()
        proj["thread_packs"]["harness:beta-d"] = "pack_codex"  # mirror-only binding
        proj["packs"][0]["domain_alphas"].append(
            _seat("halo-second", "harness:beta-e"))             # seat-only binding
        proj["packs"][0]["lead_thread_id"] = "harness:beta-f"   # lead-only binding
        sessions = [
            {"id": "harness:beta-d", "status": "running", "pack_id": "codex"},
            {"id": "harness:beta-e", "status": "running", "pack_id": "codex"},
            {"id": "harness:beta-f", "status": "running", "pack_id": "codex"},
            {"id": "harness:beta-g", "status": "running", "pack_id": "codex"},  # unrelated
        ]
        for shape in ("raise", "none", "garbage"):
            with self.subTest(resolver=shape):
                if shape == "raise":
                    fake = mock.patch.object(sa, "attribute_thread_to_pack",
                                             side_effect=RuntimeError("corrupt"))
                elif shape == "none":
                    fake = mock.patch.object(sa, "attribute_thread_to_pack",
                                             return_value=None)
                else:
                    fake = mock.patch.object(sa, "attribute_thread_to_pack",
                                             return_value="not-a-dict")
                with fake:
                    codex_busy = _ids(_projects._active_pack_session_threads(
                        proj, "pack_codex", sessions))
                    neon_busy = _ids(_projects._active_pack_session_threads(
                        proj, "pack_neon", sessions))
                # Plausibility pins the queried Pack (mirror/seat/lead); the
                # unrelated unbound thread pins nothing.
                self.assertEqual(codex_busy,
                                 ["harness:beta-d", "harness:beta-e", "harness:beta-f"])
                self.assertEqual(neon_busy, [])
        sessions_declared = [{"id": "harness:beta-d", "status": "running",
                              "pack_id": "codex", "project_id": "proj_halo"}]
        with mock.patch.object(sa, "attribute_thread_to_pack",
                               side_effect=RuntimeError("corrupt")):
            busy = _ids(_projects._active_pack_session_threads(
                proj, "pack_codex", sessions_declared))
        self.assertIn("harness:beta-d", busy)  # same-project declaration pins
        foreign = [{"id": "harness:stranger", "status": "running",
                    "pack_id": "pack_codex", "project_id": "proj_other"}]
        with mock.patch.object(sa, "attribute_thread_to_pack",
                               side_effect=RuntimeError("corrupt")):
            busy = _ids(_projects._active_pack_session_threads(
                proj, "pack_codex", foreign))
        self.assertNotIn("harness:stranger", busy)  # foreign never pins via profile collision

    def test_failback_engine_defers_on_busy_primary_holder(self):
        # evaluate_project_failback (the wp-bl9.5 engine) still defers on a
        # busy primary holder — the guard's behaviour is unchanged by M1.
        proj = _project(
            [_pack("pack_neon", "neon", "standby", 1, lead="neon-lead", thread="harness:neon-t"),
             _pack("pack_codex", "codex", "active", 2, lead="halo-lead", thread="harness:halo-root")],
            primary="pack_codex")
        quotas = {"pack_neon": _quota(peak=20.0), "pack_codex": _quota(peak=30.0)}
        busy = _projects.evaluate_project_failback(
            proj, pack_quotas=quotas, now=NOW_ISO,
            sessions=[{"id": "harness:halo-leaf", "status": "running", "pack_id": "pack_codex"}])
        self.assertFalse(busy["eligible"])
        self.assertEqual(busy["skip_reason"], "threads_busy")
        self.assertTrue(busy["threads_busy"])
        self.assertEqual(busy["busy_thread_ids"], ["harness:halo-leaf"])
        idle = _projects.evaluate_project_failback(
            proj, pack_quotas=quotas, now=NOW_ISO,
            sessions=[{"id": "harness:halo-leaf", "status": "idle", "pack_id": "pack_codex"}])
        self.assertTrue(idle["eligible"])
        self.assertEqual(idle["candidate_pack_id"], "pack_neon")


# ---------------------------------------------------------------------------
# F. Store-backed hermetic checks (per-test tempdir; never live state).
# ---------------------------------------------------------------------------


class TestStoreBackedHermetic(_DiskMixin, unittest.TestCase):
    def _halo_packs(self, seat_thread: str = "harness:halo-root") -> list:
        codex = _pack("pack_codex", "codex", "active", 1, lead="halo-lead",
                      thread=seat_thread)
        codex["domain_alphas"] = [_seat("halo-lead", seat_thread)]
        neon = _pack("pack_neon", "neon", "standby", 2, lead="neon-lead",
                     thread="harness:neon-t")
        return [codex, neon]

    def test_create_project_normalizes_seats_and_syncs_mirrors(self):
        proj = self._create(self._halo_packs(), primary="pack_codex")
        reloaded = self._reload(proj["id"])
        seats = reloaded["packs"][0]["domain_alphas"]
        self.assertEqual(len(seats), 1)
        self.assertEqual(seats[0]["handle"], "halo-lead")
        self.assertEqual(seats[0]["thread_id"], "harness:halo-root")
        # wp-bl9.3 mirror sync: the seat thread is attributed to its Pack.
        self.assertEqual(reloaded["thread_packs"].get("harness:halo-root"), "pack_codex")
        self.assertEqual(reloaded["thread_packs"].get("harness:neon-t"), "pack_neon")

        sessions = [{"id": "harness:halo-root", "status": "idle", "project_id": reloaded["id"]}]
        res = sa.resolve_seat_authority(reloaded, reloaded["packs"][0], seat=seats[0],
                                        sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_ACTIVE_PRIMARY)
        self.assertTrue(res["is_primary_pack"])

    def test_cutover_rebound_verdict_on_store_records(self):
        # The store record names the rebound seat; the former thread's session
        # carries the rotation marker. The resolver's verdict on the normalized
        # store record matches the hand-built dict verdict.
        new = "harness:halo-new"
        proj = self._create(self._halo_packs(seat_thread=new), primary="pack_codex")
        reloaded = self._reload(proj["id"])
        sessions = [{"id": "harness:halo-old", "status": "idle", "archived": False,
                     "rotated_to": new, "project_id": reloaded["id"]}]
        res = sa.resolve_seat_authority(
            reloaded, reloaded["packs"][0],
            seat=reloaded["packs"][0]["domain_alphas"][0],
            thread_id="harness:halo-old", sessions=sessions)
        self.assertEqual(res["authority_state"], sa.AUTHORITY_SUPERSEDED_SAME_SEAT)
        self.assertTrue(res["retired_authority"])
        self.assertEqual(res["retirement_reason"], sa.RETIRED_SUPERSEDED)
        # The successor (the rebound binding) has no session: unavailable —
        # the retirement stands regardless (no fail-open).
        self.assertEqual(res["successor_state"], sa.SUCCESSOR_UNAVAILABLE)

    def test_is_primary_pack_agrees_with_projects_picker(self):
        configs = [
            # (states, priorities, explicit primary, expected primary)
            (("active", "standby"), (1, 2), "pack_codex", "pack_codex"),
            (("active", "active"), (2, 1), "pack_neon", "pack_neon"),
            (("active", "standby"), (1, 2), "pack_neon", "pack_codex"),  # explicit not active
            (("paused", "standby"), (2, 1), "pack_codex", "pack_codex"),  # explicit regardless
        ]
        for states, prios, primary, expected in configs:
            with self.subTest(states=states, primary=primary):
                codex = _pack("pack_codex", "codex", states[0], prios[0],
                              lead="halo-lead", thread="harness:halo-root")
                neon = _pack("pack_neon", "neon", states[1], prios[1],
                             lead="neon-lead", thread="harness:neon-t")
                proj = {"id": "proj_sync", "packs": [codex, neon], "primary_pack_id": primary}
                picker = _projects._select_primary_pack(proj["packs"], primary)
                self.assertIsNotNone(picker)
                self.assertEqual(picker["id"], expected)
                for pack in proj["packs"]:
                    res = sa.resolve_seat_authority(proj, pack, sessions=[])
                    self.assertEqual(
                        res["is_primary_pack"], pack["id"] == expected,
                        "pack=%s states=%s primary=%s" % (pack["id"], states, primary))


if __name__ == "__main__":
    unittest.main()