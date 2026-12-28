"""wp-bl9.6 M2a: authenticated launch/claim seat guard (adapter).

Thin adapter over the pure :mod:`seat_authority` resolver for the two server
surfaces this milestone fences: ``POST /api/runs/launch`` and
``POST /api/beads/<id>/claim``. Everything decision-shaped lives here so the
server keeps 2-5 line delegations (Monolith Freeze).

What the adapter gathers — and what it never reads:

* the **authoritative project record** (injected loader — the server's
  ``_projects.get_project``);
* the **current session snapshot** (injected loader — the server's
  ``_list_sessions``);
* the **explicit seat bindings** — read by the resolver from the project
  record's own ``domain_alphas`` seats, lead mirrors and ``thread_packs``.

Request-payload ``thread_id`` / ``pack_id`` / ``parent_id`` fields are never
inputs here: the caller's resolved identity (Bearer token, or the registry-backed
``X-WolfeDen-Thread-Id`` channel) is the only identity the verdict is computed
from, so a payload naming another thread, Pack or parent cannot move the fence.

Verdict policy (wp-bl9.6):

* A **retired former Lead seat** — stale root after rotation/rebind, the
  current drained leaf, an archived holder — fences new launches and claims.
  Phase 1 only: successor availability (holding / ambiguous / unavailable)
  never re-admits a retired seat, so the fence holds while no successor is
  verified.
* **Confirmed but ambiguous** seat evidence (conflicting Pack claims over a
  seat-specific binding) fails closed.
* **Missing or corrupt authority evidence fails closed for known seat
  authority** (``seat_evidence_unavailable``): an authenticated project Alpha
  / seat-handle identity, or any thread the project record seat-binds (seat
  binding, lead mirror, handle match), is denied when the project record or
  the session snapshot cannot be gathered, when attribution itself raises, or
  when the caller's own session record is absent from an otherwise loaded
  snapshot — so a stale root or a live rotation leaf cannot slip through on a
  missing snapshot. The snapshot is gathered **fresh** (``use_cache=False``),
  never from the stale sessions cache.
* **Bare Pack membership** — a roster Pup/Beta, a stray ``thread_packs``
  entry, a legitimately **unbound** Alpha — is never seat evidence and is
  never fenced (the M1 F1 invariant), including when evidence is missing:
  bare callers stay under the routes' own tier / project / auth fences, and
  no false retirement is ever classified.
* **Humans are never fenced**: intentional human recovery stays open.
* A **configured standby** seat holds authority and passes (with a healthy
  snapshot; a missing snapshot takes the fail-closed path above).

The wp-bl9.5 busy guard (``projects._active_pack_session_threads``) counts
active in-flight sessions by status regardless of seat retirement, so
retiring a Lead never drops busy accounting; its provider-profile
attribution was corrected in M2b to authoritative project Pack attribution
(the resolver's channels) with every conservative fallback preserved. The
provider-profile session ``pack_id`` is never read as a project Pack id by
this adapter either (the resolver rejects that channel).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import seat_authority as sa

GUARD_ALLOW = "allow"
GUARD_DENY_RETIRED = "deny_retired"
GUARD_DENY_AMBIGUOUS = "deny_ambiguous"
GUARD_DENY_UNAVAILABLE = "deny_unavailable"

STATUS_DENIAL = 403

CODE_RETIRED = "seat_retired_denied"
CODE_AMBIGUOUS = "seat_ambiguous_denied"
CODE_UNAVAILABLE = "seat_evidence_unavailable"

__all__ = [
    "GUARD_ALLOW",
    "GUARD_DENY_RETIRED",
    "GUARD_DENY_AMBIGUOUS",
    "GUARD_DENY_UNAVAILABLE",
    "STATUS_DENIAL",
    "CODE_RETIRED",
    "CODE_AMBIGUOUS",
    "CODE_UNAVAILABLE",
    "evaluate_caller_seat",
    "evaluate_seat_gate",
]


def _clean(value) -> str:
    """Trim to a plain string; never raises, never returns non-str."""
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


def _allow(thread_id: str = "", project_id: str = "", pack_id: str = "") -> dict:
    return {
        "allowed": True,
        "status": None,
        "body": None,
        "decision": GUARD_ALLOW,
        "code": "",
        "thread_id": thread_id,
        "project_id": project_id,
        "pack_id": pack_id,
        "authority_state": "",
        "retirement_reason": "",
    }


def _deny(verdict: dict, *, code: str, error: str) -> dict:
    verdict["allowed"] = False
    verdict["status"] = STATUS_DENIAL
    verdict["code"] = code
    verdict["body"] = {
        "ok": False,
        "error": error,
        "code": code,
        "thread_id": verdict.get("thread_id") or "",
        "project_id": verdict.get("project_id") or "",
        "pack_id": verdict.get("pack_id") or "",
        "seat_handle": verdict.get("seat_handle") or "",
        "authority_state": verdict.get("authority_state") or "",
        "retirement_reason": verdict.get("retirement_reason") or "",
    }
    return verdict


def _iter_packs(project) -> list:
    """The project's own Pack records, in order (id-carrying dicts only)."""
    packs = project.get("packs") if isinstance(project, dict) else None
    if not isinstance(packs, list):
        return []
    return [p for p in packs if isinstance(p, dict) and _clean(p.get("id"))]


def _resolve_verdict(project, pack, thread_id: str, sessions) -> Optional[dict]:
    """One resolver call.

    Returns the verdict dict, ``{}`` when the resolver declined to judge this
    Pack, or ``None`` when it RAISED — a raise is corrupt evidence the caller
    must treat as unavailable (fail closed for known seat authority), never
    as "no verdict" (M2b reviewer should-fix 1)."""
    try:
        return sa.resolve_seat_authority(project, pack, thread_id=thread_id,
                                         sessions=sessions) or {}
    except Exception:  # noqa: BLE001 - signal failure, never break a route
        return None


def _identity_seat_signal(caller) -> bool:
    """Caller-asserted seat authority from resolved identity fields (channel a).

    An authenticated Alpha-tier caller, or any authenticated caller asserting
    a seat handle, is a known seat authority: its verdict depends on evidence
    that must be present and readable. Bare Betas/Pups (no Alpha tier, no
    handle) are not — bare membership is never seat evidence (M1 F1).
    """
    if not caller.get("authenticated"):
        return False
    if _clean(caller.get("tier")).lower() == "alpha":
        return True
    return bool(_clean(caller.get("alpha_handle")))


def _same_thread_alias(a: str, b: str) -> bool:
    """Thread equality mirroring the resolver's prefix aliases (``harness:x``
    == ``x``) — the record-side seat association must match exactly what the
    resolver matches (M2b reviewer should-fix 2). Falls back to plain
    equality if the resolver helper is unavailable."""
    if not a or not b:
        return False
    if a == b:
        return True
    same = getattr(sa, "_same_thread", None)
    if callable(same):
        try:
            return bool(same(a, b))
        except Exception:  # noqa: BLE001 - aliasing is best-effort
            return False
    return False


def _pack_seat_binds(pack, thread_id: str, alpha_handle: str = "") -> bool:
    """One Pack's record-side seat bindings (channel b): the Pack's lead
    mirror thread, a domain seat thread, or the caller's asserted handle
    matching the Pack/seat handle. Alias-aware on threads, case-insensitive
    on handles. Bare ``thread_packs`` / ``thread_ids`` membership is NOT a
    seat binding — that is F1 bare-membership noise, never fenced."""
    tid = _clean(thread_id)
    handle = _clean(alpha_handle).lower()
    if tid and _same_thread_alias(tid, _clean(pack.get("lead_thread_id"))):
        return True
    if handle and _clean(pack.get("lead_alpha_handle")).lower() == handle:
        return True
    seats = pack.get("domain_alphas")
    if isinstance(seats, list):
        for seat in seats:
            if not isinstance(seat, dict):
                continue
            if tid and _same_thread_alias(tid, _clean(seat.get("thread_id"))):
                return True
            if handle and _clean(seat.get("handle")).lower() == handle:
                return True
    return False


def _seat_associated(project, thread_id: str, alpha_handle: str = "") -> bool:
    """Record-side seat association (channel b): the caller's thread, or the
    seat handle it asserts, names a domain seat, a Pack lead mirror or the
    project lead. Provider-profile session ``pack_id`` is never consulted
    (channel (a)/(b) only: resolved identity fields + the project record)."""
    tid = _clean(thread_id)
    if tid and _same_thread_alias(tid, _clean(project.get("lead_thread_id"))):
        return True
    return any(_pack_seat_binds(p, thread_id, alpha_handle) for p in _iter_packs(project))


def _snapshot_has_record(sessions, thread_id: str) -> bool:
    """True when the snapshot carries the caller's own session record
    (id-variant aware, mirroring the resolver's session index)."""
    try:
        index = sa.build_session_index(sessions)
    except Exception:  # noqa: BLE001 - corrupt index: the record is unprovable
        return False
    return isinstance(index, dict) and _clean(thread_id) in index


def _deny_unavailable(thread_id: str, *, project_id: str = "", pack_id: str = "") -> dict:
    """Fail-closed verdict: seat evidence unreadable/missing for a known seat
    authority. Never classifies the caller as retired — the finding is the
    missing evidence itself (retry / human re-sync)."""
    verdict = _allow(thread_id=thread_id, project_id=project_id, pack_id=pack_id)
    return _deny(
        verdict,
        code=CODE_UNAVAILABLE,
        error=(
            "Seat authority evidence unavailable for this caller: the project "
            "record or session snapshot could not be read, or this seat's own "
            "session record is missing from it. Fencing closed is safe here — "
            "this is NOT a retirement finding: retry, or have a human operator "
            "re-sync the seat bindings."
        ),
    )


def evaluate_caller_seat(caller, *, project=None, sessions=None) -> dict:
    """Pure decision core: caller identity + project record + session snapshot.

    Returns the verdict dict documented on :func:`evaluate_seat_gate`. No I/O,
    no payload fields: ``caller`` is the server's resolved caller dict and
    ``project``/``sessions`` are the gathered authoritative evidence. When the
    evidence is missing or corrupt — the project record, the session snapshot,
    attribution itself, or the caller's own session record — the verdict fails
    closed for a **known seat authority** (an authenticated Alpha / seat-handle
    identity, or a thread the project record seat-binds), and stays lenient
    for bare membership: bare Pack membership is never seat evidence (M1 F1),
    so roster Pups/Betas, stray mirror entries and legitimately unbound
    Alphas are never fenced, and a healthy snapshot never invents a
    retirement.
    """
    caller = caller if isinstance(caller, dict) else {}
    kind = _clean(caller.get("kind")).lower()
    thread_id = _clean(caller.get("thread_id"))
    proj = project if isinstance(project, dict) else {}
    project_id = _clean(proj.get("id"))
    caller_project_id = _clean(caller.get("project_id"))

    # Intentional human recovery is never fenced; unauthenticated / invalid
    # callers are governed by the routes' own auth refusals, not this seat
    # fence. Only an agent identity carries a seat to evaluate.
    if kind != "agent" or not thread_id:
        return _allow(thread_id=thread_id,
                      project_id=project_id or caller_project_id)

    identity_signal = _identity_seat_signal(caller)

    if not project_id:
        # Project record missing or corrupt: an authenticated Alpha /
        # seat-handle identity cannot prove its seat authority -> fail
        # closed. Bare callers stay under the routes' own project fences.
        if identity_signal and caller_project_id:
            return _deny_unavailable(thread_id, project_id=caller_project_id)
        return _allow(thread_id=thread_id, project_id=caller_project_id)

    caller_handle = _clean(caller.get("alpha_handle"))
    seat_bound = _seat_associated(proj, thread_id, caller_handle)
    known_seat_authority = identity_signal or seat_bound

    if not isinstance(sessions, list):
        # Snapshot missing or corrupt: a seat-associated thread cannot prove
        # it is not a stale root or a live rotation leaf -> fail closed for
        # known seat authority; bare callers stay lenient (no false fences).
        if known_seat_authority:
            return _deny_unavailable(thread_id, project_id=project_id)
        return _allow(thread_id=thread_id, project_id=project_id)

    attribution = {}
    attribution_error = False
    try:
        attribution = sa.attribute_thread_to_pack(proj, thread_id, sessions=sessions) or {}
    except Exception:  # noqa: BLE001 - attribution failure is corrupt evidence
        attribution_error = True
    if attribution_error and known_seat_authority:
        return _deny_unavailable(thread_id, project_id=project_id)

    attributed_pack_id = _clean(attribution.get("pack_id"))
    conflict = bool(attribution.get("conflict"))

    if attributed_pack_id and not conflict:
        packs = [p for p in _iter_packs(proj) if _clean(p.get("id")) == attributed_pack_id]
        # M2b reviewer should-fix 3: a corrupt ``thread_packs`` mirror can
        # attribute the thread to a Pack that does not seat-bind the caller
        # while the Pack that actually seat-binds it (record-side channel b)
        # is another. The attributed-pack filter must never skip a
        # seat-binding Pack: the resolver still decides each Pack's verdict.
        if seat_bound:
            seen = {_clean(p.get("id")) for p in packs}
            for p in _iter_packs(proj):
                pid_ = _clean(p.get("id"))
                if pid_ and pid_ not in seen and _pack_seat_binds(p, thread_id, caller_handle):
                    packs.append(p)
    else:
        # No Pack identity, or the channels disagree. Bare-only ambiguity is
        # M1's UNATTRIBUTED case (never fence it), and a dropped stale root
        # can still carry a rotation-lineage tie into some seat — so the
        # resolver decides per Pack and the union fails closed on any
        # retired/ambiguous seat verdict.
        packs = _iter_packs(proj)
    if not packs:
        return _allow(thread_id=thread_id, project_id=project_id)

    retired_verdict: Optional[dict] = None
    ambiguous_verdict: Optional[dict] = None
    resolver_error = False
    for pack in packs:
        res = _resolve_verdict(proj, pack, thread_id, sessions)
        if res is None:
            # M2b reviewer should-fix 1: the resolver RAISED on this Pack —
            # corrupt evidence, never silently "no verdict". Collect and
            # fail closed below (after any retired/ambiguous finding wins).
            resolver_error = True
            continue
        if not res:
            continue
        if res.get("retired_authority"):
            retired_verdict = res
            break
        if _clean(res.get("authority_state")) == sa.AUTHORITY_AMBIGUOUS and ambiguous_verdict is None:
            ambiguous_verdict = res

    verdict = _allow(
        thread_id=thread_id,
        project_id=project_id,
        pack_id=attributed_pack_id or _clean((retired_verdict or ambiguous_verdict or {}).get("pack_id")),
    )
    holder = retired_verdict or ambiguous_verdict
    if holder:
        verdict["authority_state"] = _clean(holder.get("authority_state"))
        verdict["retirement_reason"] = _clean(holder.get("retirement_reason"))
        verdict["seat_handle"] = _clean(holder.get("seat_handle"))
    if retired_verdict is not None:
        handle = verdict.get("seat_handle") or "lead"
        reason = verdict["retirement_reason"] or "retired"
        return _deny(
            verdict,
            code=CODE_RETIRED,
            error=(
                "Retired former Lead seat authority: @%s seat of Pack '%s' is %s "
                "(%s). Launch/claim from this thread is fenced regardless of "
                "successor availability; coordinate via the successor seat or a "
                "human operator." % (handle, verdict.get("pack_id") or "?", reason,
                                     verdict.get("authority_state") or "?")
            ),
        )
    if ambiguous_verdict is not None:
        return _deny(
            verdict,
            code=CODE_AMBIGUOUS,
            error=(
                "Contested seat evidence for this thread (conflicting Pack "
                "attribution over a seat-specific binding); launch/claim is "
                "fenced safely until a human re-syncs the seat bindings."
            ),
        )

    if resolver_error and known_seat_authority:
        # M2b reviewer should-fix 1: the resolver could not judge the
        # evidence this known seat authority depends on -> fail closed as
        # unavailable, never silently allow. A retired/ambiguous finding
        # above wins first; bare callers stay lenient (F1).
        return _deny_unavailable(thread_id, project_id=project_id,
                                 pack_id=verdict.get("pack_id") or "")

    # Evidence completeness: a seat-associated caller whose own session
    # record is absent from an otherwise healthy snapshot cannot prove it is
    # not a stale/rotated former holder -> fail closed (a retired or
    # ambiguous finding above wins first). Bare callers need no record (F1).
    if seat_bound and not _snapshot_has_record(sessions, thread_id):
        return _deny_unavailable(thread_id, project_id=project_id,
                                 pack_id=verdict.get("pack_id") or "")
    return verdict


def evaluate_seat_gate(caller, *, project=None, project_loader: Optional[Callable] = None,
                       sessions=None, sessions_loader: Optional[Callable] = None) -> dict:
    """Live wrapper: gather the authoritative snapshot, then decide.

    ``project`` (already-resolved record) wins over ``project_loader(caller's
    project_id)``; ``sessions`` (snapshot) wins over ``sessions_loader()``.
    Collectors are lazy — a human caller, an identity-less caller or a caller
    without a project never touches the filesystem. Returns the verdict dict
    (see :func:`evaluate_caller_seat`); ``allowed=False`` carries the
    ``(status, body)`` pair the route should answer with.
    """
    caller = caller if isinstance(caller, dict) else {}
    kind = _clean(caller.get("kind")).lower()
    thread_id = _clean(caller.get("thread_id"))

    # Intentional human recovery is never fenced; unauthenticated / invalid
    # callers are governed by the routes' own auth refusals, not this seat
    # fence. Only an agent identity carries a seat to evaluate.
    if kind != "agent" or not thread_id:
        return _allow(thread_id=thread_id, project_id=_clean(caller.get("project_id")))

    proj = project if isinstance(project, dict) else None
    if proj is None:
        project_id = _clean(caller.get("project_id"))
        if project_id and project_loader is not None:
            try:
                proj = project_loader(project_id)
            except Exception:  # noqa: BLE001 - evidence unavailable; the core fails closed
                proj = None
    if proj is None:
        # Record missing or unreadable: let the core judge the caller
        # identity — fail closed for an authenticated Alpha / seat-handle
        # authority, lenient for bare callers (F1: bare membership is never
        # seat evidence, even when the evidence itself is missing).
        return evaluate_caller_seat(caller, project=None, sessions=None)

    if sessions is None and sessions_loader is not None:
        try:
            loaded = sessions_loader()
            # A non-list snapshot is corrupt evidence, not an empty one.
            sessions = loaded if isinstance(loaded, list) else None
        except Exception:  # noqa: BLE001 - snapshot unavailable; the core fails closed
            sessions = None

    return evaluate_caller_seat(caller, project=proj, sessions=sessions)