"""wp-bl9.6 M2a: authenticated launch/claim seat guard — hermetic tests.

Branch ``beta/wp-bl9-6-retirement``. The guard (``packages/wolfeden/seat_guard.py``)
adapts the pure M1 resolver (``seat_authority``) to the two fenced server
surfaces. Covers:

  A. Pure verdicts over the real Halo shapes: a retired former Lead — the
     stale root after rotation/rebind, the current drained leaf, the drained
     root, an archived holder — fences BOTH ``/api/runs/launch`` and
     ``/api/beads/<id>/claim`` verdicts regardless of successor availability
     (no active primary, ambiguous successor, verified successor: the fence
     never consults phase 2). Legitimate sessions are never fenced: active
     primary lead, configured standby, sibling seat holder, roster Pup,
     stray ``thread_packs`` entry, bare-only conflicts, cross-project (other
     people's) threads, and humans (intentional recovery).
  B. Seat-evidence rules: the provider-profile session ``pack_id`` is never
     an attribution channel (both Packs' sessions say "codex"; verdicts carry
     project Pack ids); a dropped stale root with a rotation-lineage tie and
     no mirror channel is still fenced (the union path); seat-specific
     conflicting evidence fails closed as ambiguous.
  C. Caller-identity rules: the verdict reads the caller's resolved identity
     only — misleading tier/handle/project fields on the caller never move
     it; the unauthenticated ``X-WolfeDen-Thread-Id`` channel is fenced too
     (no channel-switch bypass); collectors are lazy (a human never touches
     the session snapshot); bare membership degrades to allow on loader
     failure (known seat authority fails closed instead — see E).
  D. Route-level wiring (hermetic HTTP + fake-bd harness): the launch and
     claim fences answer 403 ``seat_retired_denied`` before any side effect;
     payload thread/parent/pack overrides cannot move the fence or stamp the
     claim; an active Beta's claim stamps its caller thread and the
     authoritative Pack attribution (payload overrides ignored); close/link
     updates still work; human recovery claims still honour payload fields;
     cross-project payloads stay behind the existing ``cross_project_denied``
     fence; an allowed launch reaches ``_execute_launch`` (mocked); the live
     caller contract is spy-verified; both hooks gather the snapshot fresh
     (``use_cache=False``); a seat-bound caller is fenced when the snapshot
     is unreadable; a retired parent stays fenced while its active successor
     completes the claim/link/close flow.
  E. Fail-closed evidence (wp-bl9.6 correction): known seat authority — an
     authenticated Alpha / seat-handle identity, or a thread the record
     seat-binds — denies ``seat_evidence_unavailable`` when the project
     record, the session snapshot, attribution itself, or the caller's own
     session record is missing/corrupt, so a stale root or a live rotation
     leaf never slips through on a missing snapshot. Bare members, unbound
     Alphas with healthy evidence, siblings, standby and human recovery are
     never falsely fenced; precedence is retired > ambiguous > unavailable.

Every disk fixture lives in a per-test tempdir under
``tests._isolation.install_test_sandbox()``; live ``~/.wolfepack`` /
``~/.claude`` state is never read or mutated. Pure classes pass in-memory
dicts only; route classes reuse ``_HermeticMultipackBase`` (patched paths,
fake ``bd``, ephemeral loopback server).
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
import seat_guard as sg  # noqa: E402
import server as _server  # noqa: E402

from tests.test_wp_bl9_6_seat_authority import (  # noqa: E402
    _drained_cutover_project,
    _drained_sessions,
    _halo_project,
    _halo_sessions,
    _seat,
)
from tests.test_multipack_projects_and_epics import _HermeticMultipackBase  # noqa: E402

ROOT_THREAD = "harness:halo-root"
LEAF_THREAD = "harness:halo-leaf"
GPT_THREAD = "harness:gpt-lead"
NEON_THREAD = "harness:neon-t"


def _caller(thread_id, *, kind="agent", authenticated=True, tier="beta",
            project_id="proj_halo", alpha_handle=""):
    """The server's resolved-caller shape (never a payload)."""
    return {
        "kind": kind,
        "authenticated": authenticated,
        "thread_id": thread_id,
        "tier": tier,
        "project_id": project_id,
        "alpha_handle": alpha_handle,
        "scope": "project" if project_id else "",
    }


def _gate(caller, proj, sessions):
    """Run the live wrapper with injected collectors (no disk, no server)."""
    return sg.evaluate_seat_gate(
        caller,
        project_loader=lambda pid: proj,
        sessions_loader=lambda: sessions,
    )


class TestPureGuardVerdicts(unittest.TestCase):
    """A/B/C — the pure adapter over the real Halo shapes."""

    # -- A. retired former Lead fences, successor-independent --------------

    def test_drained_root_and_leaf_are_fenced(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_rotated_to=LEAF_THREAD)
        for tid in (ROOT_THREAD, LEAF_THREAD):
            with self.subTest(thread=tid):
                v = _gate(_caller(tid, tier="alpha", alpha_handle="halo-lead"), proj, sessions)
                self.assertFalse(v["allowed"])
                self.assertEqual(v["status"], 403)
                self.assertEqual(v["code"], sg.CODE_RETIRED)
                self.assertEqual(v["body"]["code"], sg.CODE_RETIRED)
                self.assertTrue(v["body"]["retirement_reason"])
                self.assertEqual(v["body"]["thread_id"], tid)
                self.assertEqual(v["body"]["project_id"], "proj_halo")
                # The old Pack is fenced by its project id, never the profile.
                self.assertEqual(v["body"]["pack_id"], "pack_neon")

    def test_retirement_stands_when_no_successor_exists(self):
        # No ACTIVE primary Pack: phase 2 can resolve nothing, yet the
        # fence still holds (phase separation — never fail open).
        proj = _drained_cutover_project(gpt_state="paused")
        sessions = _drained_sessions()
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)

    def test_retirement_stands_when_successor_is_verified(self):
        # The successor being a verified, holding lead does NOT re-admit the
        # retired seat: the fence is phase 1 only.
        proj = _drained_cutover_project(gpt_state="active")
        sessions = _drained_sessions(root_rotated_to=LEAF_THREAD)
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)

    def test_stale_root_after_rebind_is_fenced(self):
        # The Halo rebound/rotation shape: binding moved to the leaf, the
        # old root rotated toward it and is no longer the holder.
        proj = _halo_project(root_thread=LEAF_THREAD)
        sessions = _halo_sessions(root_archived=False, root_rotated_to=LEAF_THREAD)
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)

    def test_archived_holder_is_fenced(self):
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=True, root_rotated_to="")
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)
        self.assertIn("archived", v["body"]["retirement_reason"])

    # -- A. legitimate sessions are never fenced ----------------------------

    def test_active_primary_lead_is_allowed(self):
        proj = _halo_project()
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"), proj, sessions)
        self.assertTrue(v["allowed"])
        self.assertEqual(v["decision"], sg.GUARD_ALLOW)
        self.assertEqual(v["pack_id"], "pack_codex")

    def test_configured_standby_seat_is_allowed(self):
        proj = _halo_project(neon_state="standby")
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller(NEON_THREAD, tier="alpha", alpha_handle="neon-lead"), proj, sessions)
        self.assertTrue(v["allowed"])

    def test_sibling_seat_holder_is_not_classified_retired(self):
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"].append(_seat("halo-second", "harness:sib-thread"))
        proj["thread_packs"]["harness:sib-thread"] = "pack_codex"
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        sessions.append({"id": "harness:sib-thread", "status": "idle", "archived": False,
                         "pack_id": "codex", "project_id": "proj_halo"})
        v = _gate(_caller("harness:sib-thread", tier="beta"), proj, sessions)
        self.assertTrue(v["allowed"])

    def test_roster_pup_is_not_fenced(self):
        proj = _halo_project()
        proj["packs"][1]["thread_ids"] = ["harness:pup-1"]
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        sessions.append({"id": "harness:pup-1", "status": "running", "archived": False,
                         "pack_id": "codex", "project_id": "proj_halo"})
        v = _gate(_caller("harness:pup-1", tier="pup", project_id="proj_halo"), proj, sessions)
        self.assertTrue(v["allowed"])

    def test_stray_thread_packs_entry_is_not_fenced(self):
        proj = _halo_project()
        proj["thread_packs"]["harness:stray"] = "pack_codex"
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller("harness:stray", tier="pup"), proj, sessions)
        self.assertTrue(v["allowed"])

    def test_bare_only_conflict_is_not_fenced(self):
        # A Pup rosters in two Packs: conflicting bare claims are M1's
        # UNATTRIBUTED case — never fence legitimate membership noise.
        proj = _halo_project()
        proj["packs"][0]["thread_ids"] = ["harness:pup-2"]
        proj["packs"][1]["thread_ids"] = ["harness:pup-2"]
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller("harness:pup-2", tier="pup"), proj, sessions)
        self.assertTrue(v["allowed"])

    def test_human_caller_is_never_fenced_and_collectors_stay_lazy(self):
        proj = _drained_cutover_project()
        boom = mock.Mock(side_effect=AssertionError("collectors must stay lazy"))
        v = sg.evaluate_seat_gate(
            _caller("", kind="human"), project=proj,
            project_loader=boom, sessions_loader=boom,
        )
        self.assertTrue(v["allowed"])
        boom.assert_not_called()

    def test_cross_project_thread_is_not_this_projects_retired_lead(self):
        # The thread's session declares another project: unrelated, not
        # retired — the routes' own cross-project fences own that case.
        proj = _drained_cutover_project()
        sessions = [{"id": ROOT_THREAD, "status": "idle", "archived": False,
                     "pack_id": "codex", "project_id": "proj_other"}]
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertTrue(v["allowed"])

    # -- B. seat-evidence rules ---------------------------------------------

    def test_provider_profile_pack_id_is_never_the_attribution(self):
        # Both Packs' sessions carry provider-profile pack_id "codex" on
        # purpose; the fence verdicts must carry project Pack ids.
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_rotated_to=LEAF_THREAD)
        denied = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["body"]["pack_id"], "pack_neon")
        allowed = _gate(_caller(GPT_THREAD, tier="alpha"), proj, sessions)
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["pack_id"], "pack_codex")

    def test_dropped_stale_root_lineage_tie_is_still_fenced(self):
        # The binding rebound to the leaf and the old root was dropped from
        # every mirror channel: attribution finds nothing, but the root's
        # rotation-lineage tie into the seat still retires it (union path).
        proj = _halo_project(root_thread=LEAF_THREAD)
        proj["thread_packs"].pop(ROOT_THREAD, None)
        sessions = _halo_sessions(root_archived=False, root_rotated_to=LEAF_THREAD)
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)

    def test_seat_specific_conflict_denies_ambiguously(self):
        # Seat-bound on pack_codex while thread_packs claims pack_neon:
        # confirmed seat evidence, conflicting channels -> fail closed.
        proj = _halo_project()
        proj["thread_packs"][ROOT_THREAD] = "pack_neon"
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller(ROOT_THREAD, tier="alpha"), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_AMBIGUOUS)
        self.assertEqual(v["status"], 403)
        self.assertEqual(v["body"]["code"], sg.CODE_AMBIGUOUS)

    # -- C. caller-identity rules --------------------------------------------

    def test_misleading_caller_fields_never_move_the_fence(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions()
        caller = _caller(ROOT_THREAD, tier="alpha", alpha_handle="gpt-lead",
                         project_id="proj_elsewhere")
        v = _gate(caller, proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)
        # The verdict speaks the authoritative project record, not the
        # caller-supplied project hint.
        self.assertEqual(v["body"]["project_id"], "proj_halo")

    def test_unauthenticated_header_channel_is_fenced_too(self):
        # X-WolfeDen-Thread-Id carries no Bearer token, but the thread
        # identity is what is fenced — channel-switch must not bypass.
        proj = _drained_cutover_project()
        sessions = _drained_sessions()
        v = _gate(_caller(ROOT_THREAD, authenticated=False), proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)

    def test_identityless_or_unprojected_callers_are_allowed(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions()
        self.assertTrue(_gate(_caller(""), proj, sessions)["allowed"])
        self.assertTrue(_gate(_caller(ROOT_THREAD, kind="unauthenticated"), proj, sessions)["allowed"])
        # Unknown project (loader returns None) -> nothing to evaluate.
        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD), project_loader=lambda pid: None,
                                  sessions_loader=lambda: sessions)
        self.assertTrue(v["allowed"])

    def test_bare_callers_degrade_to_allow_on_loader_failure(self):
        # F1: bare membership is never seat evidence — even when the record
        # itself cannot be read, there is nothing for this fence to judge.
        # (A KNOWN seat authority fails closed instead: see
        # TestFailClosedEvidence.)
        sessions = _drained_sessions()

        def _boom(pid):
            raise OSError("state unreadable")

        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD), project_loader=_boom,
                                  sessions_loader=lambda: sessions)
        self.assertTrue(v["allowed"])
        # A roster Pup on a readable record with a broken snapshot loader:
        # bare membership needs no session facts -> allow.
        halo = _halo_project()
        halo["packs"][1]["thread_ids"] = ["harness:pup-9"]

        def _sessions_boom():
            raise OSError("scan failed")

        v = sg.evaluate_seat_gate(_caller("harness:pup-9", tier="pup"),
                                  project=halo, sessions_loader=_sessions_boom)
        self.assertTrue(v["allowed"])


class TestFailClosedEvidence(unittest.TestCase):
    """E — known seat authority fails closed on missing/corrupt evidence;
    bare members, unbound Alphas with healthy evidence, siblings, standby and
    humans are never falsely fenced."""

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    def _sessions_boom():
        def _boom():
            raise OSError("scan failed")
        return _boom

    # -- project record unavailable ---------------------------------------------

    def test_project_loader_failure_denies_known_seat_authority(self):
        def _boom(pid):
            raise OSError("state unreadable")

        v = sg.evaluate_seat_gate(
            _caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
            project_loader=_boom, sessions_loader=lambda: _drained_sessions())
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)
        self.assertEqual(v["status"], 403)
        self.assertEqual(v["body"]["code"], sg.CODE_UNAVAILABLE)
        self.assertEqual(v["body"]["project_id"], "proj_halo")
        # Never classified as a retirement: the finding is the missing evidence.
        self.assertEqual(v["body"]["retirement_reason"], "")
        self.assertEqual(v["body"]["authority_state"], "")

    def test_missing_project_record_denies_alpha_but_allows_bare(self):
        sessions = _drained_sessions()
        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD, tier="alpha"),
                                  project_loader=lambda pid: None,
                                  sessions_loader=lambda: sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)
        # Same missing record, bare caller: nothing this fence may judge.
        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD), project_loader=lambda pid: None,
                                  sessions_loader=lambda: sessions)
        self.assertTrue(v["allowed"])

    # -- session snapshot unavailable --------------------------------------------

    def test_missing_snapshot_denies_seat_bound_thread(self):
        # The stale root / live rotation leaf cannot slip through a missing
        # snapshot: the record seat-binds the thread, the snapshot is unreadable.
        halo = _halo_project()
        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD, tier="alpha"),
                                  project=halo, sessions_loader=self._sessions_boom())
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)

    def test_missing_snapshot_denies_identity_even_when_unbound(self):
        # An authenticated project Alpha without a seat binding: still cannot
        # prove liveness without a snapshot -> fail closed (Pulse: fail safely
        # on missing/corrupt authority evidence for an authenticated Alpha).
        halo = _halo_project()
        v = sg.evaluate_seat_gate(_caller("harness:unbound-alpha", tier="alpha"),
                                  project=halo, sessions_loader=self._sessions_boom())
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)

    def test_unbound_alpha_with_healthy_snapshot_is_never_fenced(self):
        # "Distinguish unbound legitimate Alpha": with healthy evidence the
        # resolver holds no seat facts about this thread -> allow, no false
        # retirement is ever classified.
        halo = _halo_project()
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller("harness:unbound-alpha", tier="alpha"), halo, sessions)
        self.assertTrue(v["allowed"])

    def test_missing_snapshot_stays_lenient_for_bare_callers(self):
        halo = _halo_project()
        halo["packs"][1]["thread_ids"] = ["harness:pup-9"]
        v = sg.evaluate_seat_gate(_caller("harness:pup-9", tier="pup"),
                                  project=halo, sessions_loader=self._sessions_boom())
        self.assertTrue(v["allowed"])

    def test_corrupt_snapshot_is_unavailable_not_empty(self):
        # A non-list snapshot is corrupt evidence, not an empty one.
        halo = _halo_project()
        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD, tier="alpha"),
                                  project=halo, sessions_loader=lambda: None)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)

    def test_human_never_fenced_even_with_broken_evidence(self):
        def _boom(*args, **kwargs):
            raise OSError("everything broken")

        v = sg.evaluate_seat_gate(_caller(ROOT_THREAD, kind="human"),
                                  project_loader=_boom, sessions_loader=_boom)
        self.assertTrue(v["allowed"])

    # -- caller's own record absent from an otherwise healthy snapshot ------------

    def test_seat_bound_thread_missing_own_record_denied(self):
        halo = _halo_project()
        sessions = [s for s in _halo_sessions(root_archived=False, root_rotated_to="")
                    if s.get("id") != ROOT_THREAD]
        v = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
                  halo, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)

    def test_bare_thread_missing_own_record_allowed(self):
        # A stray/roster thread needs no session record (F1) — bare noise is
        # never seat evidence, even when absent from the snapshot.
        halo = _halo_project()
        halo["thread_packs"]["harness:stray"] = "pack_codex"
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        v = _gate(_caller("harness:stray", tier="pup"), halo, sessions)
        self.assertTrue(v["allowed"])

    def test_sibling_seat_missing_own_record_denied_but_healthy_allowed(self):
        proj = _halo_project()
        proj["packs"][0]["domain_alphas"].append(_seat("halo-second", "harness:sib-thread"))
        proj["thread_packs"]["harness:sib-thread"] = "pack_codex"
        sessions = _halo_sessions(root_archived=False, root_rotated_to="")
        sessions.append({"id": "harness:sib-thread", "status": "idle", "archived": False,
                         "pack_id": "codex", "project_id": "proj_halo"})
        v = _gate(_caller("harness:sib-thread", tier="beta"), proj, sessions)
        self.assertTrue(v["allowed"])
        pruned = [s for s in sessions if s.get("id") != "harness:sib-thread"]
        v = _gate(_caller("harness:sib-thread", tier="beta"), proj, pruned)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)

    # -- stale rotation leaf --------------------------------------------------------

    def test_stale_rotation_leaf_fenced_with_healthy_snapshot(self):
        # Halo default binding: seat halo-lead@ROOT; the root rotated toward
        # the leaf. The stale root retires; the leaf holds via lineage.
        halo = _halo_project()
        sessions = _halo_sessions(root_archived=False, root_rotated_to=LEAF_THREAD)
        root = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
                     halo, sessions)
        self.assertFalse(root["allowed"])
        self.assertEqual(root["code"], sg.CODE_RETIRED)
        leaf = _gate(_caller(LEAF_THREAD, tier="alpha", alpha_handle="halo-lead"),
                     halo, sessions)
        self.assertTrue(leaf["allowed"])

    def test_rotation_leaf_missing_snapshot_handle_denies_bare_allows(self):
        # Seat-handle leaf, snapshot unreadable: the asserted handle names
        # the seat -> fail closed. A handleless bare leaf thread carries no
        # seat evidence (F1) -> allow.
        halo = _halo_project()
        v = sg.evaluate_seat_gate(
            _caller(LEAF_THREAD, tier="beta", alpha_handle="halo-lead"),
            project=halo, sessions_loader=self._sessions_boom())
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)
        v = sg.evaluate_seat_gate(_caller(LEAF_THREAD, tier="pup"),
                                  project=halo, sessions_loader=self._sessions_boom())
        self.assertTrue(v["allowed"])

    # -- attribution failure ----------------------------------------------------------

    def test_attribution_failure_denies_known_authority_allows_bare(self):
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_rotated_to=LEAF_THREAD)
        with mock.patch.object(sa, "attribute_thread_to_pack",
                               side_effect=RuntimeError("corrupt channels")):
            v = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
                      proj, sessions)
            self.assertFalse(v["allowed"])
            self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)
            # Bare caller: corrupt attribution degrades to the union path —
            # bare membership is still never fenced (no seat facts anywhere).
            v = _gate(_caller("harness:pup-1", tier="pup"), proj, sessions)
            self.assertTrue(v["allowed"])

    # -- precedence ------------------------------------------------------------------------

    def test_retirement_finding_wins_over_missing_own_record(self):
        # The drained-Pack retirement is record-side (Pack state + seat
        # binding): even with the caller's own session record pruned from
        # the snapshot, the retired verdict stands — precedence is
        # retired > ambiguous > unavailable.
        proj = _drained_cutover_project()
        sessions = [s for s in _drained_sessions() if s.get("id") != ROOT_THREAD]
        v = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
                  proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_RETIRED)

    # -- M2b reviewer should-fixes ---------------------------------------------------

    def test_resolver_exception_denies_known_seat_allows_bare(self):
        # Should-fix 1: a resolver RAISE is corrupt evidence, never silently
        # "no verdict" — a known seat authority fails closed as unavailable.
        # A bare caller stays lenient (F1) under the routes' own fences.
        proj = _drained_cutover_project()
        sessions = _drained_sessions(root_rotated_to=LEAF_THREAD)
        with mock.patch.object(sa, "resolve_seat_authority",
                               side_effect=RuntimeError("corrupt resolver")):
            v = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
                      proj, sessions)
            self.assertFalse(v["allowed"])
            self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)
            v = _gate(_caller("harness:pup-1", tier="pup"), proj, sessions)
            self.assertTrue(v["allowed"])

    def test_seat_association_matches_resolver_prefix_aliases(self):
        # Should-fix 2: the record seat-binds the BARE id "halo-root" while
        # the caller's resolved identity carries the "harness:" prefix. The
        # record-side association must match through the resolver's prefix
        # aliases, so a missing snapshot still fails closed for the seat
        # thread instead of treating it as bare.
        halo = _halo_project()
        halo["packs"][0]["domain_alphas"] = [_seat("halo-lead", "halo-root")]
        halo["packs"][0]["lead_thread_id"] = "halo-root"
        v = sg.evaluate_seat_gate(
            _caller(ROOT_THREAD, tier="beta"),
            project=halo, sessions_loader=self._sessions_boom())
        self.assertFalse(v["allowed"])
        self.assertEqual(v["code"], sg.CODE_UNAVAILABLE)

    def test_attributed_filter_never_skips_the_seat_binding_pack(self):
        # Should-fix 3 (mechanism): a corrupt thread_packs entry attributes
        # the caller's thread to pack_neon (single channel, no conflict),
        # while the record-side seat binding — the asserted handle — names
        # pack_codex's seat. The attributed-pack filter must still CONSULT
        # pack_codex: the real seat is never skipped by attribution. The
        # resolver's own F1 seat-specific gate then decides (a thread with
        # no seat-specific tie to codex is not fenced — no false retirement).
        proj = _halo_project()
        proj["thread_packs"]["harness:beta-x"] = "pack_neon"  # corrupt mirror entry
        sessions = _halo_sessions(root_archived=False, root_rotated_to="") + [
            {"id": "harness:beta-x", "status": "idle", "archived": False,
             "pack_id": "codex", "project_id": "proj_halo"},
        ]
        real = sa.resolve_seat_authority
        calls = []

        def _spy(project, pack, **kw):
            calls.append((pack or {}).get("id"))
            return real(project, pack, **kw)

        with mock.patch.object(sa, "resolve_seat_authority", side_effect=_spy):
            v = _gate(_caller("harness:beta-x", tier="beta", alpha_handle="halo-lead"),
                      proj, sessions)
        self.assertIn("pack_neon", calls)   # the corrupt attribution's Pack ...
        self.assertIn("pack_codex", calls)  # ... AND the seat-binding Pack
        self.assertTrue(v["allowed"])       # no seat-specific tie -> no fence

    def test_corrupt_mirror_with_real_seat_lineage_fails_closed(self):
        # Should-fix 3 (fail-closed shape): the rebound seat lineage lives on
        # pack_codex (seat halo-lead@LEAF) but a corrupt mirror attributes the
        # stale ROOT thread to pack_neon; ROOT's leaf walk re-claims codex, so
        # the resolver's conflicting-claims gate denies (ambiguous) and the
        # seat-bound caller is never silently allowed through a corrupt mirror.
        proj = _halo_project(root_thread=LEAF_THREAD)    # codex seat/lead rebound -> LEAF
        proj["thread_packs"][ROOT_THREAD] = "pack_neon"  # corrupt mirror: root -> neon
        sessions = _halo_sessions(root_archived=False, root_rotated_to=LEAF_THREAD)
        v = _gate(_caller(ROOT_THREAD, tier="alpha", alpha_handle="halo-lead"),
                  proj, sessions)
        self.assertFalse(v["allowed"])
        self.assertIn(v["code"], (sg.CODE_RETIRED, sg.CODE_AMBIGUOUS, sg.CODE_UNAVAILABLE))


# ---------------------------------------------------------------------------
# D. Route-level wiring: hermetic HTTP + fake-bd (shared multipack harness).
# ---------------------------------------------------------------------------


class TestRouteGuards(_HermeticMultipackBase):
    def setUp(self):
        super().setUp()
        self.proj, _ = _projects.create_project({
            "name": "Halo",
            "slug": "halo",
            "root_cwd": str(self.repo_acme),
            "primary_pack_id": "pack_claude",
            "pack_policy": {"mode": "failover", "auto_failover": True,
                            "failover_quota_pct": 90, "routing": "priority_or_label"},
            "packs": [
                {"name": "Neon", "slug": "neon", "model_stack_id": "neon",
                 "state": "draining", "priority": 1,
                 "lead_alpha_handle": "halo-lead", "lead_thread_id": ROOT_THREAD,
                 "domain_alphas": [_seat("halo-lead", ROOT_THREAD)]},
                {"name": "Claude", "slug": "claude", "model_stack_id": "claude",
                 "state": "active", "priority": 2,
                 "lead_alpha_handle": "gpt-lead", "lead_thread_id": GPT_THREAD,
                 "domain_alphas": [_seat("gpt-lead", GPT_THREAD)]},
            ],
        })
        self.pid = self.proj["id"]
        packs = {p.get("slug"): p for p in self.proj.get("packs") or []}
        self.neon_id = str(packs["neon"].get("id") or "")
        self.claude_id = str(packs["claude"].get("id") or "")
        self.assertTrue(self.neon_id and self.claude_id)
        # Authoritative thread_packs mirrors (seat threads ride their Pack).
        _projects.assign_thread_project(ROOT_THREAD, self.pid, pack_id=self.neon_id)
        _projects.assign_thread_project(GPT_THREAD, self.pid, pack_id=self.claude_id)
        # Harness meta so the registry-backed header channel resolves the
        # retired root's tier/project without a Bearer token.
        self._seed_harness_session("halo-root", cwd=self.repo_acme, role="beta",
                                   project_id=self.pid, pack_id=self.neon_id)
        self._seed_harness_session("gpt-lead", cwd=self.repo_acme, role="beta",
                                   project_id=self.pid, pack_id=self.claude_id)
        # Deterministic session snapshot: BOTH sessions carry the provider
        # profile pack_id "codex" — attribution must use project records.
        self.snap = [
            {"id": ROOT_THREAD, "status": "idle", "archived": False,
             "project_id": self.pid, "pack_id": "codex"},
            {"id": GPT_THREAD, "status": "idle", "archived": False,
             "project_id": self.pid, "pack_id": "codex"},
        ]
        self._sessions_patch = mock.patch.object(_server, "_list_sessions",
                                                 return_value=self.snap)
        self._sessions_patch.start()
        self.addCleanup(self._sessions_patch.stop)

    # -- helpers -------------------------------------------------------------

    def _root_header(self):
        return self._auth_header(ROOT_THREAD, project_id=self.pid, tier="beta",
                                 alpha_handle="halo-lead")

    def _active_header(self):
        return self._auth_header(GPT_THREAD, project_id=self.pid, tier="beta",
                                 alpha_handle="gpt-lead")

    def _human_header(self):
        return {"X-WolfeDen-Human-Token": _server.get_human_session_token()}

    def _create_bead(self, headers, *, title="Retirement fence bead"):
        st, body = self._req("POST", "/api/beads",
                             {"project_id": self.pid, "title": title, "priority": 2},
                             headers=headers)
        self.assertEqual(st, 201, body)
        return str((body.get("bead") or {}).get("id"))

    def _runs_meta_count(self):
        return len(list(self.runs_dir.glob("*.meta.json")))

    # -- launch fence ----------------------------------------------------------

    def test_launch_denied_for_retired_drained_lead(self):
        before = self._runs_meta_count()
        st, body = self._req("POST", "/api/runs/launch",
                             {"tier": "pup", "label": "sneaky-pup"},
                             headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), sg.CODE_RETIRED)
        self.assertEqual(self._runs_meta_count(), before)  # no side effect

    def test_launch_denial_ignores_payload_parent_thread_pack_overrides(self):
        # The fence reads the caller identity only: naming a live parent,
        # thread or Pack in the payload cannot move it.
        st, body = self._req("POST", "/api/runs/launch", {
            "tier": "pup", "label": "bypass-attempt",
            "parent_id": GPT_THREAD,
            "parent_session_id": GPT_THREAD,
            "thread_id": GPT_THREAD,
            "pack_id": self.claude_id,
        }, headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), sg.CODE_RETIRED)

    def test_launch_allowed_for_active_lead_reaches_execute(self):
        # The pup storm guard is patched out: this test is about the seat
        # fence letting an active lead through, not about capacity.
        with mock.patch.object(_server._pup_guard, "check_and_reserve_pup_launch",
                               return_value=(None, None, None)), \
             mock.patch.object(_server, "_execute_launch",
                               return_value=(202, {"run_id": "r-fence", "id": "s-fence"})) as m:
            st, body = self._req("POST", "/api/runs/launch",
                                 {"tier": "pup", "label": "legit-pup"},
                                 headers=self._active_header())
        self.assertEqual(st, 202, body)
        self.assertTrue(m.called)

    def test_launch_header_channel_is_refused_before_the_seat_fence(self):
        # An unauthenticated X-WolfeDen-Thread-Id caller cannot even reach the
        # seat fence on /api/runs/launch: the route's auth fence answers first.
        # (The guard itself still fences such a caller wherever it is reached —
        # see TestPureGuardVerdicts.test_unauthenticated_header_channel_is_fenced_too.)
        st, body = self._req("POST", "/api/runs/launch",
                             {"tier": "pup", "label": "header-bypass"},
                             headers={"X-WolfeDen-Thread-Id": ROOT_THREAD})
        self.assertEqual(st, 401)
        self.assertEqual(body.get("code"), "human_auth_required")

    # -- claim fence -----------------------------------------------------------

    def test_claim_denied_for_retired_lead(self):
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim",
                             {"project_id": self.pid}, headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), sg.CODE_RETIRED)

    def test_claim_denial_ignores_payload_thread_pack_assignee_overrides(self):
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim", {
            "project_id": self.pid,
            "thread_id": GPT_THREAD,          # impersonate the live seat
            "pack_id": self.claude_id,        # impersonate the active Pack
            "assignee": "gpt-lead",
            "force": True,
        }, headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), sg.CODE_RETIRED)

    def test_claim_header_channel_bypass_is_refused(self):
        # An unauthenticated X-WolfeDen-Thread-Id caller cannot reach the claim
        # handler at all: the central fail-closed mutation-auth gate (H9)
        # answers 401 first. The seat guard still fences such a caller
        # wherever it IS reached (defense in depth — see
        # TestPureGuardVerdicts.test_unauthenticated_header_channel_is_fenced_too).
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim",
                             {"project_id": self.pid},
                             headers={"X-WolfeDen-Thread-Id": ROOT_THREAD})
        self.assertEqual(st, 401)
        self.assertEqual(body.get("code"), "human_auth_required")

    def test_cross_project_claim_stays_behind_the_existing_fence(self):
        other, _ = _projects.create_project({
            "name": "Nova", "slug": "nova", "model_stack_id": "claude",
            "root_cwd": str(self.repo_nova),
        })
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim",
                             {"project_id": other["id"]}, headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), "cross_project_denied")

    # -- claim identity + attribution, and untouched flows ----------------------

    def test_active_claim_stamps_caller_identity_not_payload(self):
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim", {
            "project_id": self.pid,
            "thread_id": ROOT_THREAD,       # bypass attempt: claim as the retired root
            "pack_id": self.neon_id,        # bypass attempt: claim into the draining Pack
            "assignee": "halo-lead",
        }, headers=self._active_header())
        self.assertEqual(st, 200, body)
        # The claim is stamped with the CALLER's resolved identity ...
        self.assertEqual(body.get("thread_id"), GPT_THREAD)
        self.assertEqual((body.get("link") or {}).get("claimed_by_thread_id"), GPT_THREAD)
        # ... and the authoritative Pack attribution (thread_packs mirror of
        # the caller thread), never the payload's pack_id.
        self.assertEqual(body.get("pack_id"), self.claude_id)

    def test_close_and_link_updates_still_work(self):
        bid = self._create_bead(self._active_header())
        st, _ = self._req("POST", f"/api/beads/{bid}/claim",
                          {"project_id": self.pid}, headers=self._active_header())
        self.assertEqual(st, 200)
        st, body = self._req("POST", f"/api/beads/{bid}/close",
                             {"project_id": self.pid, "reason": "done"},
                             headers=self._active_header())
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"))
        st, body = self._req("POST", f"/api/beads/{bid}/links",
                             {"project_id": self.pid, "pr_number": 42,
                              "pr_url": "https://github.com/example/repo/pull/42"},
                             headers=self._active_header())
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"))

    def test_human_recovery_claim_honours_payload_identity(self):
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim", {
            "project_id": self.pid,
            "thread_id": "harness:human-proxy",
            "pack_id": self.neon_id,
            "assignee": "recovery",
        }, headers=self._human_header())
        self.assertEqual(st, 200, body)
        # Intentional human recovery keeps payload-driven identity.
        self.assertEqual(body.get("thread_id"), "harness:human-proxy")
        self.assertEqual(body.get("pack_id"), self.neon_id)

    # -- fail-closed evidence + live caller contract --------------------------------

    def test_missing_snapshot_fences_seat_bound_caller_at_route(self):
        # The session snapshot is unreadable: a seat-bound caller cannot
        # prove it is not a stale root -> the route fails closed with the
        # evidence code (never a retirement), and human recovery is untouched.
        bid = self._create_bead(self._active_header())

        def _boom():
            raise OSError("scan failed")

        with mock.patch.object(_server, "_list_sessions", side_effect=_boom):
            st, body = self._req("POST", f"/api/beads/{bid}/claim",
                                 {"project_id": self.pid}, headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), sg.CODE_UNAVAILABLE)
        st, body = self._req("POST", f"/api/beads/{bid}/claim",
                             {"project_id": self.pid}, headers=self._human_header())
        self.assertEqual(st, 200, body)

    def test_guard_reads_real_resolved_caller_not_payload(self):
        # Verify the live caller contract: the guard sees the server-resolved
        # identity (Bearer thread token) — never payload thread/pack fields.
        bid = self._create_bead(self._active_header())
        real = _server._seat_guard.evaluate_seat_gate
        captured = {}

        def _spy(caller, **kwargs):
            captured["caller"] = dict(caller)
            captured["kwargs"] = kwargs
            return real(caller, **kwargs)

        with mock.patch.object(_server._seat_guard, "evaluate_seat_gate",
                               side_effect=_spy):
            st, body = self._req("POST", f"/api/beads/{bid}/claim", {
                "project_id": self.pid,
                "thread_id": ROOT_THREAD,   # impersonation attempt via payload
                "pack_id": self.neon_id,
            }, headers=self._active_header())
        self.assertEqual(st, 200, body)
        caller = captured.get("caller") or {}
        self.assertEqual(caller.get("kind"), "agent")
        self.assertTrue(caller.get("authenticated"))
        self.assertEqual(caller.get("thread_id"), GPT_THREAD)
        self.assertEqual(caller.get("project_id"), self.pid)
        # The live hook hands the guard a sessions_loader (per-request gather).
        self.assertTrue(callable((captured.get("kwargs") or {}).get("sessions_loader")))

    def test_hooks_gather_fresh_snapshot_never_stale_cache(self):
        # Both M2a hooks gather the authoritative snapshot fresh
        # (use_cache=False) — never from the stale sessions cache.
        bid = self._create_bead(self._active_header())
        with mock.patch.object(_server, "_list_sessions", return_value=self.snap) as ls:
            st, body = self._req("POST", f"/api/beads/{bid}/claim",
                                 {"project_id": self.pid}, headers=self._active_header())
            self.assertEqual(st, 200, body)
            ls.assert_any_call(use_cache=False)
        with mock.patch.object(_server._pup_guard, "check_and_reserve_pup_launch",
                               return_value=(None, None, None)), \
             mock.patch.object(_server, "_execute_launch",
                               return_value=(202, {"run_id": "r-fresh", "id": "s-fresh"})), \
             mock.patch.object(_server, "_list_sessions", return_value=self.snap) as ls2:
            st, body = self._req("POST", "/api/runs/launch",
                                 {"tier": "pup", "label": "fresh-snap"},
                                 headers=self._active_header())
            self.assertEqual(st, 202, body)
            ls2.assert_any_call(use_cache=False)

    def test_retired_parent_stays_fenced_while_successor_completes(self):
        # Hermetic evidence fixture: retired parent (draining Neon root) vs
        # active successor (Claude gpt-lead). The successor's existing
        # completion/link behavior is admitted; the parent stays fenced
        # throughout. Durable callback re-routing is M3, not this milestone.
        bid = self._create_bead(self._active_header())
        st, body = self._req("POST", f"/api/beads/{bid}/claim",
                             {"project_id": self.pid}, headers=self._active_header())
        self.assertEqual(st, 200, body)
        st, body = self._req("POST", f"/api/beads/{bid}/links",
                             {"project_id": self.pid, "pr_number": 7,
                              "pr_url": "https://github.com/example/repo/pull/7"},
                             headers=self._active_header())
        self.assertEqual(st, 200, body)
        st, body = self._req("POST", f"/api/beads/{bid}/close",
                             {"project_id": self.pid, "reason": "done"},
                             headers=self._active_header())
        self.assertEqual(st, 200, body)
        # The retired parent is still fenced after the successor's activity.
        st, body = self._req("POST", f"/api/beads/{bid}/claim",
                             {"project_id": self.pid}, headers=self._root_header())
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), sg.CODE_RETIRED)


if __name__ == "__main__":
    unittest.main(verbosity=2)