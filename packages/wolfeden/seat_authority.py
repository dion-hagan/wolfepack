"""wp-bl9.6 M1: the authoritative seat resolver (pure, no I/O).

When a Pack's lead or a registered domain-Alpha seat is *retired* — drained by
the quota engine, rotated onto a fresh shift, or cut over onto a new thread —
the system must answer two questions that wp-bl9.6 keeps deliberately apart:

1. **Retired authority** — is the thread being evaluated no longer the seat's
   authority holder, and *why*? This verdict is derived from the thread's and
   the seat's own facts (archive flag, ``rotated_to`` marker, seat rebind,
   Pack drain state) and **stands on its own**: a confirmed retirement is
   never reversed because the successor could not be resolved.
2. **Successor resolution** — which thread holds the seat now? The successor
   may be ``holding`` (a verified live leaf), ``ambiguous`` (conflicting
   candidates / cyclic chain) or ``unavailable`` (no verifiable holder). A
   missing successor is a *result*, not an error, and never demotes the
   retirement verdict above into "the old thread still holds authority"
   (that would fail open: a retired thread would be woken as if current).
   Candidates come from the same-seat channel first (the evaluated thread's
   verified rotation leaf, the seat binding, the lead mirror); when the
   seat's Pack has **drained** — or no same-seat candidate verifies — the
   fallback is the project's current **active primary** Pack lead, resolved
   from its authoritative bindings and walked to its verified rotation leaf.
   A drained Pack's own lineage is never a redirect, and ambiguity has one
   clearing path: id, session and verified flag clear together.

Pack identity rules (the wp-bl9.5 busy-guard attribution family, tightened):

* The project's Pack identity derives **only** from explicit project evidence:
  the project ``thread_packs`` map, registered seat ``thread_id`` bindings,
  the Pack ``lead_thread_id``, the Pack ``thread_ids`` roster, and — for
  project-level membership only — a session that declares the project itself.
* The rotation lineage is the **verified** leaf: the ``rotated_to`` chain is
  walked with the same cycle / missing-target / truncation guards as
  :func:`thread_rotation.resolve_live_shift_leaf` (reused here through an
  injected lookup so the walk semantics stay single-sourced). An unverifiable
  chain never crosses — absence of a mismatch is not proof (wp-bl9.3 M3).
* The session's provider-profile ``pack_id`` (``providers.session_pack_id``
  territory: ``claude`` / ``neon`` / ``codex`` / ``hybrid``) is **never**
  read. Two sessions can share one provider profile while sitting on distinct
  project seats; conflating them is exactly the ambiguity this resolver
  exists to prevent.

Design invariants:

* **Pure.** No disk, no network, no ``srv``, no mutation of the inputs: every
  entry point takes plain dicts/lists (plus an optional injectable
  ``leaf_lookup``) and returns a fresh dict. The only import from the rest of
  the package is :mod:`thread_rotation` (stdlib-only, no cycles) for the
  verified leaf walk.
* **Fail closed.** Unresolvable inputs (missing Pack, empty thread, corrupt
  records, ambiguous attribution, unverifiable chains) resolve to explicit
  ``unavailable`` / ``ambiguous`` / ``unattributed`` / ``seatless`` verdicts —
  never to a plausible-looking holder.
* **The registry never grants authority.** A seat binding alone does not make
  a thread the holder: the bound thread must survive the archive / rotation /
  drain checks above. Conversely, **bare Pack membership is never seat
  evidence**: a Pup on the roster, a sibling seat's holder or a stray
  ``thread_packs`` entry must never be evaluated — let alone labelled a
  superseded former holder — of a seat it does not belong to. Only the seat
  binding itself or a verified rotation-lineage tie into the seat admits a
  thread to evaluation; everything else is ``unattributed`` and never
  crosses.
* **M1 scope.** This module is deliberately unwired: no entrypoint, callback
  or store mutation consumes it yet (wp-bl9.6 M2+). It changes no existing
  behaviour — the wp-bl9.5 busy guard keeps its own attribution until the
  wiring milestone, and its contract is pinned by the M1 regression tests.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from thread_rotation import _leaf_id_keys, resolve_live_shift_leaf

# ---------------------------------------------------------------------------
# Authority classifications — the wp-bl9.6 M1 vocabulary.
# ---------------------------------------------------------------------------

#: The thread holds its Pack's live authority (Pack state ``active``).
AUTHORITY_ACTIVE_PRIMARY = "active_primary"
#: The thread holds its Pack's configured-but-not-active authority (state ``standby``).
AUTHORITY_CONFIGURED_STANDBY = "configured_standby"
#: The thread was the Pack's authority holder and the Pack is now drained
#: (``quota_exhausted`` / ``draining``); no structural supersession evidence.
AUTHORITY_DRAINED_FORMER_LEAD = "drained_former_lead"
#: The thread was replaced at the same seat — rotation leaf, seat rebind or
#: cut-over handoff moved the seat's authority to another thread.
AUTHORITY_SUPERSEDED_SAME_SEAT = "superseded_same_seat"
#: Generic retirement: archived with no rotation / rebind / drain evidence.
AUTHORITY_RETIRED_FORMER_LEAD = "retired_former_lead"
#: The thread positively belongs to a different project — excluded.
AUTHORITY_UNRELATED_PROJECT = "unrelated_project"
#: No explicit project/Pack evidence attributes the thread — excluded.
AUTHORITY_UNATTRIBUTED = "unattributed"
#: Conflicting Pack claims (or an ambiguous successor race) — fail closed.
AUTHORITY_AMBIGUOUS = "ambiguous"
#: The input cannot be resolved at all (missing Pack, empty thread, unknown
#: Pack state on a holder) — fail closed.
AUTHORITY_UNAVAILABLE = "unavailable"
#: The seat/Pack carries no bound thread to resolve — fail closed.
AUTHORITY_SEATLESS = "seatless"

# ---------------------------------------------------------------------------
# Retirement reasons (phase 1) and successor states (phase 2).
# ---------------------------------------------------------------------------

#: The seat rebind moved to another thread before any rotation marker.
RETIRED_SUPERSEDED = "superseded"
#: The thread carries a ``rotated_to`` marker (rotation / cut-over handoff).
RETIRED_ROTATED = "rotated"
#: The thread's session (or its resolved leaf) is archived.
RETIRED_ARCHIVED = "archived"
#: The Pack is drained and the thread was the seat's authority holder.
RETIRED_DRAINED_PACK = "drained_pack"

#: A verified, non-archived holder thread resolves the successor.
SUCCESSOR_HOLDING = "holding"
#: Conflicting successor candidates (distinct verified leaves, cyclic chain).
SUCCESSOR_AMBIGUOUS = "ambiguous"
#: No verifiable successor: no binding, missing session, broken chain.
SUCCESSOR_UNAVAILABLE = "unavailable"

#: Pack states that mark the Pack drained (mirrors
#: ``pack_failover._EXHAUSTED_PACK_STATES`` — this module must not import it).
DRAINED_PACK_STATES = ("quota_exhausted", "draining")

#: Attribution channels, strongest (explicit map) first.
SOURCE_THREAD_PACKS = "thread_packs"
SOURCE_SEAT_THREAD = "seat_thread"
SOURCE_LEAD_THREAD = "lead_thread"
SOURCE_PACK_THREAD_IDS = "pack_thread_ids"
SOURCE_PROJECT_DECLARED = "project_declared"

MAX_LEAF_HOPS = 16

__all__ = [
    "AUTHORITY_ACTIVE_PRIMARY",
    "AUTHORITY_CONFIGURED_STANDBY",
    "AUTHORITY_DRAINED_FORMER_LEAD",
    "AUTHORITY_SUPERSEDED_SAME_SEAT",
    "AUTHORITY_RETIRED_FORMER_LEAD",
    "AUTHORITY_UNRELATED_PROJECT",
    "AUTHORITY_UNATTRIBUTED",
    "AUTHORITY_AMBIGUOUS",
    "AUTHORITY_UNAVAILABLE",
    "AUTHORITY_SEATLESS",
    "RETIRED_SUPERSEDED",
    "RETIRED_ROTATED",
    "RETIRED_ARCHIVED",
    "RETIRED_DRAINED_PACK",
    "SUCCESSOR_HOLDING",
    "SUCCESSOR_AMBIGUOUS",
    "SUCCESSOR_UNAVAILABLE",
    "DRAINED_PACK_STATES",
    "SOURCE_THREAD_PACKS",
    "SOURCE_SEAT_THREAD",
    "SOURCE_LEAD_THREAD",
    "SOURCE_PACK_THREAD_IDS",
    "SOURCE_PROJECT_DECLARED",
    "MAX_LEAF_HOPS",
    "build_session_index",
    "resolve_verified_leaf",
    "attribute_thread_to_pack",
    "resolve_seat_authority",
]


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _clean_id(val) -> str:
    return str(val or "").strip()


def _session_ids(session) -> set:
    """Every id variant of one session dict (raw, ``harness:``-prefixed, bare)."""
    if not isinstance(session, dict):
        return set()
    return _leaf_id_keys(_clean_id(session.get("id")))


def _same_thread(a, b) -> bool:
    """True when two thread ids denote the same thread (prefix variants equal)."""
    ka = _leaf_id_keys(_clean_id(a))
    if not ka:
        return False
    return bool(ka & _leaf_id_keys(_clean_id(b)))


def _find_session(thread_id, sessions) -> Optional[dict]:
    """The session dict for ``thread_id`` in ``sessions`` (id-variant aware)."""
    tid = _clean_id(thread_id)
    if not tid:
        return None
    keys = _leaf_id_keys(tid)
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        sid = _clean_id(s.get("id"))
        if sid and (_leaf_id_keys(sid) & keys):
            return s
    return None


def _select_primary_pack(packs, primary_pack_id):
    """Mirror of ``projects._select_primary_pack`` (Pack dict, never raises).

    Preference: the explicit ``primary_pack_id`` while ``active``, then the
    lowest-priority ``active`` Pack, then the explicit id regardless of
    state, then finally the lowest-priority Pack. Kept local so this module
    stays dependency-light; the M1 tests pin agreement with the store's own
    picker so the two cannot drift.
    """
    if not isinstance(packs, list) or not packs:
        return None

    def _rank(entry):
        idx, pack = entry
        try:
            prio = int(pack.get("priority"))
        except (TypeError, ValueError):
            prio = 99
        return (prio, idx)

    if primary_pack_id:
        for idx, pack in enumerate(packs):
            if isinstance(pack, dict) and pack.get("id") == primary_pack_id and pack.get("state") == "active":
                return pack
    active = [entry for entry in enumerate(packs) if isinstance(entry[1], dict) and entry[1].get("state") == "active"]
    if active:
        return min(active, key=_rank)[1]
    if primary_pack_id:
        for pack in packs:
            if isinstance(pack, dict) and pack.get("id") == primary_pack_id:
                return pack
    return min(enumerate(packs), key=_rank)[1]


def _primary_lead_candidate(primary):
    """The project's ACTIVE primary Pack lead thread — wp-bl9.6 F3.

    The successor fallback for a retired seat: the authoritative lead binding
    of the project's current active primary Pack (``lead_thread_id``, or its
    first registered seat when the mirror is empty). The caller walks it to
    its verified rotation leaf and validates it like any other candidate.
    A primary that is not ``active`` yields nothing: with no verifiable
    successor the retirement persists and the cutover never redirects into a
    drained Pack's lineage.
    """
    if not isinstance(primary, dict):
        return ""
    if _clean_id(primary.get("state")).lower() != "active":
        return ""
    lead = _clean_id(primary.get("lead_thread_id"))
    if lead:
        return lead
    seats = primary.get("domain_alphas")
    if isinstance(seats, list):
        for seat in seats:
            if isinstance(seat, dict):
                thread = _clean_id(seat.get("thread_id"))
                if thread:
                    return thread
    return ""


# ---------------------------------------------------------------------------
# Verified rotation-leaf resolution
# ---------------------------------------------------------------------------


def build_session_index(sessions) -> dict:
    """Map every id variant of each session to its dict (first entry wins).

    The index lets :func:`resolve_verified_leaf` walk ``rotated_to`` chains
    purely in memory: a step id hits whether it is stored raw, ``harness:``-
    prefixed or bare, matching :func:`thread_rotation.resolve_live_shift_leaf`'s
    own variant fallbacks.
    """
    index: dict = {}
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        for key in _session_ids(s):
            index.setdefault(key, s)
    return index


def resolve_verified_leaf(thread_id, *, sessions=None, leaf_lookup=None,
                          start_record=None, max_hops=MAX_LEAF_HOPS) -> dict:
    """Walk the ``rotated_to`` chain from ``thread_id`` to its verified leaf.

    Delegates the walk to :func:`thread_rotation.resolve_live_shift_leaf` with
    an injected lookup (sessions index first, then ``leaf_lookup``, then
    ``start_record`` for the start id) so the cycle / missing-target /
    truncation guards are the rotation engine's own — never a reimplementation.

    ``start_record`` is the start thread's own record (typically its session
    dict): it is consulted only when the index and ``leaf_lookup`` cannot find
    the start id, so rotation detection still works for a lone session.

    Returns ``{thread_id, verified, rotated, target_id, hops, cycle_detected,
    missing_target, truncated, chain, reason_code}``. ``verified`` is True only
    for an intact chain that terminates (``is_live``): a cycle, a missing
    target or truncation leaves ``verified=False`` and the caller must fail
    closed rather than trust ``target_id``.
    """
    start = _clean_id(thread_id)
    out = {
        "thread_id": start,
        "verified": False,
        "rotated": False,
        "target_id": None,
        "hops": 0,
        "cycle_detected": False,
        "missing_target": False,
        "truncated": False,
        "chain": [],
        "reason_code": None,
    }
    if not start:
        return out

    index = build_session_index(sessions)

    def _lookup(sid):
        raw = _clean_id(sid)
        if not raw:
            return None
        rec = index.get(raw)
        if rec is not None:
            return rec
        if callable(leaf_lookup):
            try:
                found = leaf_lookup(raw)
            except Exception:
                found = None
            if found is not None:
                return found
        if start_record is not None and _same_thread(raw, start):
            return start_record
        return None

    try:
        leaf = resolve_live_shift_leaf(start, lookup_fn=_lookup, max_hops=max_hops)
    except Exception:
        return out  # a throwing lookup is a verification failure, never a pass
    out.update({
        "verified": bool(leaf.get("is_live")),
        "rotated": bool(leaf.get("rotated")),
        "target_id": _clean_id(leaf.get("target_id")) or None,
        "hops": int(leaf.get("hops") or 0),
        "cycle_detected": bool(leaf.get("cycle_detected")),
        "missing_target": bool(leaf.get("missing_target")),
        "truncated": bool(leaf.get("truncated")),
        "chain": [str(c) for c in (leaf.get("chain") or [])],
        "reason_code": leaf.get("reason_code"),
    })
    return out


def _resolve_leaf_or_self(thread_id, *, sessions=None, leaf_lookup=None,
                          start_record=None, max_hops=MAX_LEAF_HOPS) -> dict:
    """``resolve_verified_leaf`` with the fail-closed leaf id the caller wants.

    Returns the walk dict plus ``leaf_id``: the verified target when the chain
    verifies, the start id otherwise (a broken chain leaves the thread's own
    identity as the only honest answer — callers check ``verified`` before
    treating it as live).
    """
    walk = resolve_verified_leaf(thread_id, sessions=sessions, leaf_lookup=leaf_lookup,
                                 start_record=start_record, max_hops=max_hops)
    start = _clean_id(thread_id)
    target = _clean_id(walk.get("target_id"))
    walk["leaf_id"] = target if (walk.get("verified") and target) else start
    return walk


# ---------------------------------------------------------------------------
# Pack attribution — explicit project evidence only
# ---------------------------------------------------------------------------


def attribute_thread_to_pack(project, thread_id, *, sessions=None, leaf_lookup=None,
                             max_hops=MAX_LEAF_HOPS) -> dict:
    """Attribute a thread to a Pack through explicit project evidence ONLY.

    Channels, strongest first — each checked against the thread id *and* its
    verified rotation-leaf id (a rotated seat lineage carries its Pack with
    it):

    1. the project ``thread_packs`` map;
    2. a registered seat ``thread_id`` binding (``pack.domain_alphas``);
    3. the Pack ``lead_thread_id``;
    4. the Pack ``thread_ids`` roster;
    5. project-level membership only: a session that declares ``project_id``
       equal to this project (never grants a Pack).

    The session's provider-profile ``pack_id`` is never read (see the module
    docstring). Conflicting Pack claims across channels resolve to
    ``conflict=True`` with ``pack_id=None`` — ambiguity fails closed.

    Returns ``{thread_id, leaf_id, verified, pack_id, seat, seat_handle,
    is_lead_seat, source, conflict, project_match, foreign_project}``.
    """
    proj = project if isinstance(project, dict) else {}
    pid = _clean_id(proj.get("id"))
    tid = _clean_id(thread_id)
    out: dict = {
        "thread_id": tid,
        "leaf_id": tid,
        "verified": False,
        "pack_id": None,
        "seat": None,
        "seat_handle": "",
        "is_lead_seat": False,
        "source": None,
        "conflict": False,
        "project_match": False,
        "foreign_project": False,
    }
    if not tid or not pid:
        return out

    walk = _resolve_leaf_or_self(tid, sessions=sessions, leaf_lookup=leaf_lookup, max_hops=max_hops)
    leaf_id = _clean_id(walk.get("leaf_id")) or tid
    out["verified"] = bool(walk.get("verified"))
    out["leaf_id"] = leaf_id

    # Session facts: project membership and the foreign-project exclusion.
    thread_session = _find_session(tid, sessions)
    leaf_session = thread_session if _same_thread(leaf_id, tid) else _find_session(leaf_id, sessions)
    for sess in (thread_session, leaf_session):
        if isinstance(sess, dict):
            declared = _clean_id(sess.get("project_id"))
            if declared:
                if declared == pid:
                    out["project_match"] = True
                else:
                    out["foreign_project"] = True

    packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
    tp_map = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}

    claims: list = []  # (channel_rank, pack_id, seat, is_lead_seat)
    channel_rank = {SOURCE_THREAD_PACKS: 0, SOURCE_SEAT_THREAD: 1,
                    SOURCE_LEAD_THREAD: 2, SOURCE_PACK_THREAD_IDS: 3}

    # Channel 1: the explicit thread_packs map (project-synced mirror).
    for cand in (tid, leaf_id):
        owner = _clean_id(tp_map.get(cand))
        if owner:
            claims.append((channel_rank[SOURCE_THREAD_PACKS], owner, None, False))

    for pack in packs:
        if not isinstance(pack, dict):
            continue
        pack_id = _clean_id(pack.get("id"))
        if not pack_id:
            continue
        lead_tid = _clean_id(pack.get("lead_thread_id"))
        roster = {str(t).strip() for t in (pack.get("thread_ids") or []) if str(t or "").strip()}
        seats = pack.get("domain_alphas") if isinstance(pack.get("domain_alphas"), list) else []
        for seat in seats:
            if not isinstance(seat, dict):
                continue
            seat_tid = _clean_id(seat.get("thread_id"))
            if not seat_tid:
                continue
            if any(_same_thread(seat_tid, cand) for cand in (tid, leaf_id)):
                claims.append((channel_rank[SOURCE_SEAT_THREAD], pack_id, seat,
                               bool(lead_tid) and _same_thread(seat_tid, lead_tid)))
        if lead_tid and any(_same_thread(lead_tid, cand) for cand in (tid, leaf_id)):
            claims.append((channel_rank[SOURCE_LEAD_THREAD], pack_id, None, True))
        if any(_same_thread(cand, member) for cand in (tid, leaf_id) for member in roster):
            claims.append((channel_rank[SOURCE_PACK_THREAD_IDS], pack_id, None, False))

    pack_ids = {pack_id for _rank, pack_id, _seat, _lead in claims}
    if len(pack_ids) > 1:
        out["conflict"] = True  # channels disagree: no Pack identity, fail closed
        return out
    if pack_ids:
        chosen = min(claims, key=lambda c: c[0])
        out["pack_id"] = chosen[1]
        seat_claim = chosen[2] if isinstance(chosen[2], dict) else None
        is_lead_seat = bool(chosen[3])
        if seat_claim is None:
            # The strongest channel carries no seat object: still report the
            # seat binding this thread matches on the same Pack, if any.
            for _rank, claim_pack, claim_seat, claim_lead in claims:
                if claim_pack == chosen[1] and isinstance(claim_seat, dict):
                    seat_claim = claim_seat
                    is_lead_seat = is_lead_seat or bool(claim_lead)
                    break
        out["seat"] = dict(seat_claim) if isinstance(seat_claim, dict) else None
        out["seat_handle"] = _clean_id((seat_claim or {}).get("handle")) if isinstance(seat_claim, dict) else ""
        out["is_lead_seat"] = is_lead_seat
        out["source"] = next(
            (name for name, rank in channel_rank.items() if rank == chosen[0]), None
        )
        out["project_match"] = True  # Pack-level attribution implies membership
    return out


# ---------------------------------------------------------------------------
# Seat authority — phase 1 (retirement) and phase 2 (successor), kept apart
# ---------------------------------------------------------------------------


def _seat_facts(project, pack, seat, thread_id):
    """Normalise the seat/binding inputs into plain facts (never raises)."""
    pack_id = _clean_id((pack or {}).get("id")) if isinstance(pack, dict) else ""
    lead_tid = _clean_id((pack or {}).get("lead_thread_id")) if isinstance(pack, dict) else ""
    lead_handle = _clean_id((pack or {}).get("lead_alpha_handle")) if isinstance(pack, dict) else ""

    if isinstance(seat, dict):
        seat_handle = _clean_id(seat.get("handle"))
        seat_thread = _clean_id(seat.get("thread_id"))
        seat_role = _clean_id(seat.get("role"))
        is_derived_lead = False
    else:
        # No registered seat given: resolve the Pack's derived lead seat.
        seat_handle = lead_handle
        seat_thread = lead_tid
        seat_role = "lead"
        is_derived_lead = True

    resolved_thread = _clean_id(thread_id) or seat_thread
    is_lead_seat = is_derived_lead or (bool(lead_tid) and _same_thread(seat_thread, lead_tid))
    return {
        "pack_id": pack_id,
        "lead_thread_id": lead_tid,
        "seat_handle": seat_handle,
        "seat_thread": seat_thread,
        "seat_role": seat_role,
        "thread_id": resolved_thread,
        "is_lead_seat": is_lead_seat,
        "seatless": not resolved_thread,
        # Set by resolve_seat_authority: the evaluated thread holds the seat by
        # being its binding's verified rotation leaf (binding rebind pending).
        "holder_via_lineage": False,
    }


def _verdict(project, pack, facts, *, retired, retirement_reason, successor_thread_id,
             successor_state, successor_session, successor_verified, authority_state,
             leaf, thread_session, is_primary_pack, pack_state, pack_drained, reason):
    """Assemble the resolver's one result dict (phase 1 and 2 ride separately)."""
    return {
        "project_id": _clean_id((project or {}).get("id")),
        "pack_id": facts["pack_id"],
        "pack_state": pack_state,
        "is_primary_pack": is_primary_pack,
        "pack_drained": pack_drained,
        "seat_handle": facts["seat_handle"],
        "seat_role": facts["seat_role"],
        "is_lead_seat": facts["is_lead_seat"],
        "thread_id": facts["thread_id"],
        "registered_thread_id": facts["seat_thread"],
        "holder_via_lineage": bool(facts.get("holder_via_lineage")),
        "thread_session": thread_session,
        # Phase 1 — retired authority. Derived ONLY from thread/seat/Pack
        # facts; phase 2 never feeds it (a confirmed cutover must not fail
        # open when the successor is unavailable).
        "retired_authority": bool(retired),
        "retirement_reason": retirement_reason or "",
        # Phase 2 — successor resolution. Independent of phase 1.
        "successor_thread_id": successor_thread_id,
        "successor_state": successor_state,
        "successor_session": successor_session,
        "successor_verified": bool(successor_verified),
        # Overall classification.
        "authority_state": authority_state,
        "leaf": leaf,
        "reason": reason,
    }


def _excluded(authority_state, facts, project, pack, reason):
    """The fail-closed result for a thread this seat's resolver must exclude."""
    return _verdict(
        project, pack, facts,
        retired=False, retirement_reason="",
        successor_thread_id=None, successor_state=SUCCESSOR_UNAVAILABLE,
        successor_session=None, successor_verified=False,
        authority_state=authority_state, leaf={}, thread_session=None,
        is_primary_pack=False, pack_state="", pack_drained=False, reason=reason,
    )


def resolve_seat_authority(project, pack, *, seat=None, thread_id=None,
                           sessions=None, leaf_lookup=None,
                           max_hops=MAX_LEAF_HOPS) -> dict:
    """Resolve one seat's authority after a retirement / cut-over / rotation.

    Parameters:

    * ``project`` / ``pack`` — the project record and the Pack carrying the
      seat. A Pack missing from the project resolves ``unavailable`` (the
      resolver never trusts a Pack object the project does not list).
    * ``seat`` — a registered ``domain_alphas`` seat dict. ``None`` resolves
      the Pack's derived lead seat (``lead_thread_id`` / ``lead_alpha_handle``).
    * ``thread_id`` — the thread whose authority is being evaluated. Defaults
      to the seat's current binding. Passing an explicit former thread is how
      a cut-over asks "is *this* thread still the holder?".
    * ``sessions`` / ``leaf_lookup`` — session evidence for the rotation walk
      and the successor check. ``leaf_lookup`` (a callable thread-id → record)
      replaces the sessions index when given. Neither is required: a lone
      thread still gets archive / rotation-marker detection from its own
      ``rotated_to`` field, but an unverifiable successor fails closed.

    The result keeps the two wp-bl9.6 questions apart:

    * **phase 1** ``retired_authority`` / ``retirement_reason`` — the thread's
      own facts (seat rebind → ``rotated`` marker → archived → drained Pack)
      decide whether its authority is retired. Never consults phase 2, so a
      confirmed retirement is never reversed (fail-open) by an unresolvable
      successor. A thread that IS the seat binding's verified rotation leaf
      holds the seat by lineage (``holder_via_lineage``) — it is the holder,
      not a superseded thread, even while the binding record still names the
      pre-rotation thread. Symmetrically, the attribution gate admits a
      rotation-lineage tie: a thread whose own ``rotated_to`` record points
      into the seat's lineage is evaluated (``superseded_same_seat``) even
      after the cutover rebound dropped it from every mirror channel — the
      retirement stands on the tie and an unavailable successor never voids
      it. Bare Pack membership — a roster Pup, a sibling seat's holder, a
      stray ``thread_packs`` entry — carries no seat evidence and stays
      ``unattributed`` (wp-bl9.6 F1).
    * **phase 2** ``successor_thread_id`` / ``successor_state`` — the seat's
      current binding and the evaluated thread's own rotation leaf, each
      verified, resolve the successor; ``holding`` / ``ambiguous`` /
      ``unavailable``. A non-retired thread holds its own authority
      (successor = itself). Distinct verified candidates race →
      ``ambiguous`` — and ambiguity has ONE clearing path: id, session and
      verified flag clear together (wp-bl9.6 F2). When the seat's Pack has
      drained the same-seat channel is retired authority and is skipped; the
      successor fallback is then the project's active primary Pack lead
      (wp-bl9.6 F3). No verifiable successor means the retirement persists
      with no redirect.

    ``authority_state`` distinguishes: ``active_primary``,
    ``configured_standby``, ``drained_former_lead``, ``superseded_same_seat``,
    ``retired_former_lead`` (generic retirement), ``unrelated_project``,
    ``unattributed``, ``ambiguous``, ``unavailable``, ``seatless``.
    """
    proj = project if isinstance(project, dict) else {}
    pid = _clean_id(proj.get("id"))
    if not pid:
        return _excluded(AUTHORITY_UNAVAILABLE, _seat_facts(proj, {}, None, thread_id),
                         proj, {}, "project id missing")

    packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
    pack_rec = None
    pack_id = _clean_id((pack or {}).get("id")) if isinstance(pack, dict) else ""
    if pack_id:
        for candidate in packs:
            if isinstance(candidate, dict) and _clean_id(candidate.get("id")) == pack_id:
                pack_rec = candidate
                break
    if pack_rec is None:
        return _excluded(AUTHORITY_UNAVAILABLE, _seat_facts(proj, {}, None, thread_id),
                         proj, {}, "pack not listed in project")

    facts = _seat_facts(proj, pack_rec, seat, thread_id)
    thread_id = facts["thread_id"]
    if not thread_id:
        return _verdict(
            proj, pack_rec, facts,
            retired=False, retirement_reason="",
            successor_thread_id=None, successor_state=SUCCESSOR_UNAVAILABLE,
            successor_session=None, successor_verified=False,
            authority_state=AUTHORITY_SEATLESS, leaf={}, thread_session=None,
            is_primary_pack=False, pack_state="", pack_drained=False,
            reason="seat carries no bound thread",
        )

    pack_state = _clean_id(pack_rec.get("state")).lower()
    pack_drained = pack_state in DRAINED_PACK_STATES
    primary = _select_primary_pack(packs, proj.get("primary_pack_id"))
    is_primary = bool(primary) and _clean_id(primary.get("id")) == facts["pack_id"]

    # The evaluated thread's OWN session — never another thread's: the archive
    # and rotation facts below belong to ``thread_id``, full stop.
    thread_session = _find_session(thread_id, sessions)

    # Rotation lineage of the evaluated thread (verified where possible).
    walk = _resolve_leaf_or_self(thread_id, sessions=sessions, leaf_lookup=leaf_lookup,
                                 start_record=thread_session, max_hops=max_hops)
    leaf_id = _clean_id(walk.get("leaf_id")) or thread_id
    leaf_session = thread_session if _same_thread(leaf_id, thread_id) else _find_session(leaf_id, sessions)

    # --- Exclusions (positive evidence only; the registry never grants authority)
    for sess in (thread_session, leaf_session):
        if isinstance(sess, dict):
            declared = _clean_id(sess.get("project_id"))
            if declared and declared != pid:
                return _excluded(
                    AUTHORITY_UNRELATED_PROJECT, facts, proj, pack_rec,
                    "thread belongs to project '%s'" % declared,
                )

    attribution = attribute_thread_to_pack(proj, thread_id, sessions=sessions,
                                           leaf_lookup=leaf_lookup, max_hops=max_hops)

    # Rotation-lineage tie between the evaluated thread and the seat's binding.
    # A rotation record linking the two is positive attribution in its own
    # right — written by the rotation machinery, never self-asserted — and it
    # lets phase 1 evaluate threads the current mirrors no longer name: the
    # cutover-rebound former thread (dropped from every channel when the
    # binding moved, still carrying ``rotated_to`` into the lineage) and the
    # lineage holder (the binding record still names the pre-rotation thread
    # while its verified leaf already holds the seat). The tie only ever feeds
    # the retirement direction; phase 2 still fails closed on an unverifiable
    # successor.
    seat_bound = bool(facts["seat_thread"]) and _same_thread(thread_id, facts["seat_thread"])
    holder_via_lineage = False
    superseded_via_lineage = False
    if facts["seat_thread"] and not seat_bound:
        binding_walk = _resolve_leaf_or_self(
            facts["seat_thread"], sessions=sessions, leaf_lookup=leaf_lookup,
            start_record=_find_session(facts["seat_thread"], sessions), max_hops=max_hops)
        binding_leaf = (_clean_id(binding_walk.get("leaf_id"))
                        if binding_walk.get("verified") else "")
        # Direction 1 — the evaluated thread IS the binding's verified leaf:
        # holder by lineage, never "superseded".
        holder_via_lineage = bool(binding_leaf) and _same_thread(thread_id, binding_leaf)
        if not holder_via_lineage:
            # Direction 2 — the evaluated thread's own rotation record points
            # INTO the seat's lineage: superseded by the current holder. The
            # raw marker is the thread's own session fact; whether the target
            # is still live is phase 2's question (an unavailable successor
            # never voids the tie). A verified multi-hop chain ties through
            # its terminal leaf.
            marker = _clean_id((thread_session or {}).get("rotated_to"))
            own_leaf = _clean_id(walk.get("leaf_id")) if walk.get("verified") else ""
            tie_targets = [facts["seat_thread"]] + ([binding_leaf] if binding_leaf else [])
            for candidate in (own_leaf, marker):
                if candidate and any(_same_thread(candidate, t) for t in tie_targets):
                    superseded_via_lineage = True
                    break

    # --- Attribution gate: SEAT-SPECIFIC evidence only (wp-bl9.6 F1).
    # Bare Pack membership is NOT seat evidence: a Pup on the Pack roster, a
    # sibling seat's holder, or a thread merely mirrored into ``thread_packs``
    # must never be evaluated — let alone labelled a superseded former holder
    # — of a seat it does not belong to. A thread enters phase 1 only through
    # the seat binding itself (``seat_bound``), the binding's verified
    # rotation leaf (``holder_via_lineage``), or its own verified rotation
    # record pointing into the seat's lineage (``superseded_via_lineage``).
    # Project-level declaration alone never seats authority either (wp-bl9.3
    # M3: absence of a mismatch is not proof).
    seat_specific = seat_bound or holder_via_lineage or superseded_via_lineage
    if not seat_specific:
        if attribution.get("conflict"):
            reason = "contested Pack membership and no seat-specific evidence"
        elif attribution.get("pack_id"):
            if attribution["pack_id"] != facts["pack_id"]:
                reason = ("thread is attributed to Pack '%s', not this seat's Pack"
                          % attribution["pack_id"])
            else:
                reason = ("bare Pack membership (roster / mirror / sibling seat) "
                          "is not seat evidence")
        else:
            reason = "no seat-specific evidence for thread; bare membership never crosses"
        return _excluded(AUTHORITY_UNATTRIBUTED, facts, proj, pack_rec, reason)
    if attribution.get("conflict"):
        # The seat's own thread is claimed by more than one Pack: genuinely
        # contested, fail closed. (A seat-bound thread always carries its own
        # Pack's seat claim, so this needs a second explicit claim.)
        return _excluded(AUTHORITY_AMBIGUOUS, facts, proj, pack_rec,
                         "conflicting Pack attribution for the seat's thread")
    if attribution.get("pack_id") and attribution["pack_id"] != facts["pack_id"]:
        # A lineage tie, but every explicit channel says another Pack: the
        # evidence contradicts itself — fail closed rather than guess.
        return _excluded(AUTHORITY_UNATTRIBUTED, facts, proj, pack_rec,
                         "thread is attributed to Pack '%s', not this seat's Pack"
                         % attribution["pack_id"])

    # --- Phase 1: retired authority. Thread/seat/Pack facts ONLY.
    # (holder_via_lineage / superseded_via_lineage were computed above, with
    # the attribution gate: a lineage tie is evidence, and the gate decides
    # whether this resolver may evaluate the thread at all.)
    retired = False
    retirement_reason = ""
    facts["holder_via_lineage"] = holder_via_lineage
    rebound = (bool(facts["seat_thread"])
               and not _same_thread(thread_id, facts["seat_thread"])
               and not holder_via_lineage)
    rotated = bool(walk.get("rotated"))
    archived = any(
        isinstance(sess, dict) and bool(sess.get("archived"))
        for sess in (thread_session, leaf_session)
    )
    if rebound:
        retired, retirement_reason = True, RETIRED_SUPERSEDED
    elif rotated:
        retired, retirement_reason = True, RETIRED_ROTATED
    elif archived:
        retired, retirement_reason = True, RETIRED_ARCHIVED
    elif pack_drained:
        # The seat's binding thread on a drained Pack: the Pack stepped out of
        # rotation, so its authority holder is a drained former lead.
        retired, retirement_reason = True, RETIRED_DRAINED_PACK

    # --- Phase 2: successor resolution. Never feeds phase 1.
    successor_thread_id = None
    successor_state = SUCCESSOR_UNAVAILABLE
    successor_session = None
    successor_verified = False
    if not retired:
        # The evaluated thread holds its own authority.
        successor_thread_id = leaf_id
        successor_state = SUCCESSOR_HOLDING
        successor_verified = bool(walk.get("verified"))
        successor_session = leaf_session
    else:
        # Candidates, in the order the authority can move (wp-bl9.6 F3):
        #
        #   1. the same-seat channel — the evaluated thread's own verified
        #      rotation leaf (where its marker sent the seat), the seat's
        #      current binding, the Pack lead mirror — each walked to its
        #      verified leaf and validated (live, unarchived, same project);
        #   2. only when NO same-seat candidate verifies, the project's
        #      current ACTIVE primary Pack lead, resolved from its
        #      authoritative bindings and walked to its rotation leaf.
        #
        # A same-seat candidate on a drained Pack is itself retired authority:
        # the cutover never redirects inside the Pack that stepped out (the
        # old leaf is not the successor of its own drained Pack's seat). The
        # retired thread is never its own successor; duplicates collapse.
        candidates: list = []

        def _add_candidate(cand):
            cand = _clean_id(cand)
            if cand and not _same_thread(cand, thread_id) and not any(
                _same_thread(cand, existing) for existing in candidates
            ):
                candidates.append(cand)

        if not pack_drained:
            _add_candidate(leaf_id)
            _add_candidate(facts["seat_thread"])
            _add_candidate(facts["lead_thread_id"])
        primary_candidate = _primary_lead_candidate(primary)

        resolved: list = []
        ambiguous = False

        def _consider(cand):
            """Walk one candidate to its leaf, validate it, collect it."""
            nonlocal ambiguous
            cand_walk = _resolve_leaf_or_self(cand, sessions=sessions, leaf_lookup=leaf_lookup,
                                              start_record=_find_session(cand, sessions),
                                              max_hops=max_hops)
            if not cand_walk.get("verified"):
                # A cyclic chain is corrupt evidence: fail closed ambiguous. A
                # missing/truncated chain simply contributes no candidate.
                if cand_walk.get("cycle_detected"):
                    ambiguous = True
                return
            cand_leaf = _clean_id(cand_walk.get("leaf_id")) or cand
            if _same_thread(cand_leaf, thread_id):
                return  # the retired thread is never its own successor
            if any(_same_thread(cand_leaf, seen) for seen in resolved):
                return  # the same verified leaf reached twice: one candidate
            cand_sess = _find_session(cand_leaf, sessions) if sessions else None
            if sessions and cand_sess is None:
                return  # session evidence exists but not for this leaf: fail closed
            if cand_sess is not None and bool(cand_sess.get("archived")):
                return  # the candidate holder is archived: not a successor
            declared = _clean_id((cand_sess or {}).get("project_id"))
            if declared and declared != pid:
                # A successor sitting in another project is rejected as a
                # candidate — phase 1's retirement verdict stands on its own
                # facts and is never voided by phase 2 (no fail-open).
                return
            resolved.append(cand_leaf)

        for cand in candidates:
            _consider(cand)
        if not resolved and primary_candidate:
            # No same-seat successor verifies (or the Pack drained and the
            # same-seat channel is retired authority): the project's active
            # primary lead is the only remaining authoritative holder. When
            # it does not verify either, the retirement persists with NO
            # redirect — never back into a drained Pack's lineage.
            _consider(primary_candidate)

        # Single ambiguity-clearing path (wp-bl9.6 F2): ambiguous beats
        # everything the loop collected — id, session and verified flag clear
        # together no matter which candidate tripped it (a cyclic chain seen
        # AFTER a verified holder, distinct verified holders racing, or the
        # evaluated thread's own cyclic walk), and an ambiguous successor
        # never leaves a populated id/session behind.
        if ambiguous or walk.get("cycle_detected") or len(resolved) > 1:
            successor_state = SUCCESSOR_AMBIGUOUS
            successor_thread_id = None
            successor_session = None
            successor_verified = False
        elif resolved:
            successor_thread_id = resolved[0]
            successor_session = _find_session(resolved[0], sessions)
            successor_verified = True
            successor_state = SUCCESSOR_HOLDING

    # --- Overall classification.
    if retired:
        if retirement_reason in (RETIRED_SUPERSEDED, RETIRED_ROTATED) or not _same_thread(leaf_id, thread_id):
            authority_state = AUTHORITY_SUPERSEDED_SAME_SEAT
        elif retirement_reason == RETIRED_DRAINED_PACK:
            authority_state = AUTHORITY_DRAINED_FORMER_LEAD
        else:
            authority_state = AUTHORITY_RETIRED_FORMER_LEAD
    elif pack_state == "standby":
        authority_state = AUTHORITY_CONFIGURED_STANDBY
    elif pack_state == "active":
        authority_state = AUTHORITY_ACTIVE_PRIMARY
    else:
        # paused / unknown Pack state: a holder cannot be confirmed (fail closed).
        authority_state = AUTHORITY_UNAVAILABLE

    reason = "seat '%s' on Pack '%s': thread %s — %s" % (
        facts["seat_handle"] or "(lead)", facts["pack_id"], thread_id,
        "retired (%s)" % retirement_reason if retired else "holds authority",
    )
    if successor_state == SUCCESSOR_UNAVAILABLE and retired:
        reason += "; no verifiable successor"
    elif successor_state == SUCCESSOR_AMBIGUOUS:
        reason += "; successor ambiguous"

    return _verdict(
        proj, pack_rec, facts,
        retired=retired, retirement_reason=retirement_reason,
        successor_thread_id=successor_thread_id,
        successor_state=successor_state,
        successor_session=successor_session,
        successor_verified=successor_verified,
        authority_state=authority_state,
        leaf=walk, thread_session=thread_session,
        is_primary_pack=is_primary, pack_state=pack_state, pack_drained=pack_drained,
        reason=reason,
    )