"""wp-bl9.6 M3a: durable child callback routing + outbox (component only).

Branch ``beta/wp-bl9-6-retirement``. NO actual server.py /
thread_rotation.py hooks in this slice (bootstrap PR2 coordination is
required before wiring): this module is the routing-decision +
durable-record component the future integration will call.

What the existing in-memory mechanism does (server.py, read-only reference):
``_maybe_notify_parent_on_child_done`` stamps the child meta as notified
BEFORE enqueueing into ``_PARENT_WAKE_QUEUES`` — a plain dict of deques with a
50-item cap and oldest-eviction — so a crash between the stamp and the drain,
a restart, or queue overflow loses the callback permanently.

What this component provides:

* **Pure routing decision** (:func:`route_child_callback`) for the ORIGINAL
  callback parent, reusing the wp-bl9.6 :mod:`seat_authority` resolver
  (verified rotation leaves, seat retirement, same-project successor rules)
  and the seat_guard fail-closed discipline:

  - an ordinary legitimate Beta / Pup / standby and active parent is
    UNCHANGED (``deliver_original``);
  - retired same-seat rotation -> the resolver's verified same-seat successor
    (the verified rotation leaf) — ``deliver_verified_leaf``;
  - drained former lead -> the verified same-project ACTIVE successor only —
    ``deliver_successor`` (cross-project candidates are rejected by the
    resolver and re-checked here);
  - unavailable / corrupt / ambiguous evidence -> ``hold``: the record stays
    durable pending — never a stale wake, never cross-project.

* **Durable record lifecycle** (:class:`CallbackOutbox`): one JSON document
  at an EXPLICIT injected path (no default, no live writes), mutated only
  under an RLock with the repo's atomic idiom (sibling temp + ``fsync`` +
  ``os.replace``, UTF-8 LF no BOM). Every callback gets a STABLE dedup id
  derived from child + turn_seq + finished_at ONLY — independent of any
  parent reroute — so replays and reroutes can never double-queue a turn.
  ``enqueue`` (idempotent put) / ``retry_pending`` (re-route update) /
  ``claim`` + ``ack`` (idempotent delivery handshake) / ``pending``
  (restart replay view).

Delivery-semantics boundary (reported, not promised): AT-LEAST-ONCE with
dedup and claim receipts. ``claim`` issues a per-record receipt
(``claim_token``); ``ack`` accepts ONLY a valid current receipt, so an
undelivered record can never be acked away. A drainer that crashes between
claim and ack leaves an orphan: ``retry_pending`` releases records
``delivering`` for longer than ``claim_ttl_seconds`` back to pending and
re-routes them on FRESH evidence before any re-claim — a reclaimed record
is never delivered from a stale cached target. The bounded limitation that
REMAINS: a crash inside the claim->ack window can still redeliver once
(at-least-once). EXACTLY-ONCE across crashes would need a durable per-parent
delivery-receipt log — a future integration concern, explicitly NOT promised
here. ``pending()`` is an inspection/replay view: NEVER deliver from it.

Project affinity (immutable effective anchor): every record stores the
project it was scoped/inferred under at enqueue time — the child's
declaration when it declared one, the injected record's id otherwise, or
``""`` for a truly bare callback (``anchor_project_id``). ``retry_pending``
and evidence-carrying ``claim`` re-route a record ONLY against evidence
from its own scope: an A-scoped inferred record is never judged by B's
record (even with contaminated bindings of the parent) and never by
recordless evidence (which would bare-flip the scoped anchor); a truly
bare record is judged by bare evidence only. A mismatched claim never
takes a record under its cached foreign target. ``project_id`` is
backfilled ONLY when genuinely absent — never overwritten (an anchor
cannot move A -> B) — and the raw ``child_project_id`` declaration is
preserved.

Inert-hold drop: a callback persisted WITHOUT its stable completion stamp
(hold ``missing_finished_at``) can never be delivered — its dedup identity
is unstable — so ``retry_pending`` DROPS those inert holds: counted in
``discarded`` and listed with id/reason in ``discarded_records`` (audit),
never touching a valid (stamped) callback. A corrected re-enqueue under
the child's real stable stamp then yields exactly ONE deliverable record
and no inert duplicate. The component NEVER invents a timestamp: the
actual wiring must persist the child's stable completion stamp once under
the meta lock before send, and must never discard a valid callback.

Concurrency: every ``CallbackOutbox`` instance sharing one normalized path
shares one in-process lock, so two instances inside one server process
serialize their read-modify-write cycles. ONE active drainer per path is the
server's responsibility (the in-process lock cannot arbitrate across
processes); a cross-process lock file is a future integration concern.

Future wiring plan (minimal, for bootstrap PR2a / Beta to schedule):

1. ``_maybe_notify_parent_on_child_done``: keep the existing terminal /
   loop / role / opt-out checks before enqueue, but never drop a callback
   because its parent is retired or archived — the outbox routes or holds
   it durably. ``outbox.enqueue(child, ...)`` REPLACES the stamp-then-
   enqueue pair; ``finished_at`` must be the child meta's STABLE
   completion stamp — the wiring persists it ONCE under the meta lock
   before the send (the dedup id includes it; the component never invents
   a stamp, and re-enqueueing the same turn under a different stamp would
   create a second record).
2. Boot / pulse drain — MANDATORY wiring contract: ONE project's fresh
   evidence reroute (``retry_pending(project, sessions)``: reclaims
   crashed-claim orphans past the TTL, drops inert missing-stamp holds with
   an audit entry, re-routes only that scope's pending records), then
   IMMEDIATELY BEFORE delivery ``claim(target, project=<the SAME fresh
   record>, sessions=<the SAME snapshot>, ...)`` -> deliver through the
   existing message path, RE-CHECKING the opt-out flags against the live
   child meta -> ``ack(dedup_id, claim_token=<receipt>)`` on success. ONE
   active drainer per path. The in-memory ``_PARENT_WAKE_QUEUES`` becomes a
   hot-path mirror or is retired; the 50-item eviction no longer loses
   callbacks.
3. Overflow / restart: the document IS the queue — nothing to reconstruct,
   nothing evicted.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import tempfile
import threading
import uuid
from typing import Any, Callable, Optional

import seat_authority as sa

# --- Routing decisions -----------------------------------------------------

DECISION_DELIVER_ORIGINAL = "deliver_original"
DECISION_DELIVER_LEAF = "deliver_verified_leaf"
DECISION_DELIVER_SUCCESSOR = "deliver_successor"
DECISION_DEFER = "defer"  # routed target is mid-turn: stays pending, retried later
DECISION_HOLD = "hold"    # evidence unavailable/corrupt/ambiguous: durable pending hold
DECISION_SKIP = "skip"    # opt-out: never persisted, never delivered

_DELIVER_DECISIONS = frozenset(
    {DECISION_DELIVER_ORIGINAL, DECISION_DELIVER_LEAF, DECISION_DELIVER_SUCCESSOR}
)

# --- Hold / defer / skip reasons --------------------------------------------

HOLD_CORRUPT_CHILD = "corrupt_child_record"
HOLD_NO_PARENT_REF = "no_parent_reference"
HOLD_EVIDENCE_UNAVAILABLE = "evidence_unavailable"      # session snapshot missing/corrupt
HOLD_PARENT_MISSING = "parent_session_missing"          # parent not in the snapshot
HOLD_CROSS_PROJECT = "cross_project_parent"             # never reroute across projects
HOLD_PROJECT_RECORD = "project_record_unavailable"      # project declared, record not injected
HOLD_CHILD_PROJECT_MISMATCH = "child_project_mismatch"  # child declaration vs injected record
HOLD_MISSING_FINISHED_AT = "missing_finished_at"        # dedup identity would not be stable
HOLD_AUTHORITY_UNAVAILABLE = "authority_unavailable"    # resolver raised / malformed / pack missing
HOLD_AUTHORITY_AMBIGUOUS = "authority_ambiguous"
HOLD_ATTRIBUTION_AMBIGUOUS = "attribution_ambiguous"   # contested Pack claims
HOLD_LEAF_UNVERIFIED = "leaf_unverified"                # rotation chain did not verify
HOLD_NO_SUCCESSOR = "no_verifiable_successor"
HOLD_SUCCESSOR_AMBIGUOUS = "successor_ambiguous"
HOLD_RETIREMENT_NOT_PROMISED = "retired_no_promised_redirect"  # e.g. archived former lead
HOLD_BARE_RETIRED = "retired_without_seat_evidence"     # rotated/archived with no seat machinery
DEFER_TARGET_BUSY = "target_busy"
SKIP_OPT_OUT = "opt_out"

# Sessions mid-turn for the default busy check (the injected ``is_busy``
# callable — the server's own ``_is_session_busy`` — wins when supplied).
# "queued"/"waiting" are deliberately NOT busy: a callback message is exactly
# what unblocks those threads.
DEFER_BUSY_STATUSES = frozenset(
    {"running", "busy", "working", "thinking", "streaming", "in_progress"}
)

SCHEMA_VERSION = 1

# A claim older than this belongs to a crashed drainer: retry_pending
# releases it back to pending and re-routes it on fresh evidence before any
# re-claim. The server wiring keeps ONE active drainer per path (documented
# boundary — the in-process lock cannot arbitrate across processes).
DEFAULT_CLAIM_TTL_SECONDS = 300.0

STATE_PENDING = "pending"
STATE_DELIVERING = "delivering"
STATE_ACKED = "acked"

__all__ = [
    "DECISION_DELIVER_ORIGINAL",
    "DECISION_DELIVER_LEAF",
    "DECISION_DELIVER_SUCCESSOR",
    "DECISION_DEFER",
    "DECISION_HOLD",
    "DECISION_SKIP",
    "CallbackOutbox",
    "CallbackOutboxError",
    "callback_dedup_id",
    "route_child_callback",
]


def _clean(val) -> str:
    return str(val or "").strip()


def _now_iso() -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds").replace("+00:00", "Z"))


def _parse_iso(ts: str) -> Optional[datetime.datetime]:
    """Parse the component's UTC ISO stamps ("...Z"); None when unparseable."""
    try:
        clean = str(ts or "").strip()
        if clean.endswith("Z"):
            clean = clean[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def _norm_turn(val) -> str:
    """Canonical turn token for the dedup id: ints normalize ("3" == 3)."""
    try:
        return str(int(val))
    except (TypeError, ValueError):
        return str(val or "").strip()


def callback_dedup_id(child_id, turn_seq, finished_at) -> str:
    """STABLE dedup id from child + turn + finished_at ONLY.

    Independent of any parent reroute: the same finished child turn always
    maps to the same id, whether the callback later routes to the original
    parent, a verified leaf, a successor, or a hold.
    """
    canonical = json.dumps(
        [_clean(child_id), _norm_turn(turn_seq), _clean(finished_at)],
        ensure_ascii=False, separators=(",", ":"),
    )
    return "cb-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


# wp-bl9.15: parent-ref resolution statuses for _find_session_with_status.
_FIND_FOUND = "found"
_FIND_MISSING = "missing"
_FIND_AMBIGUOUS = "ambiguous"


def _sid_ref_keys(ref: str) -> list:
    """Ordered sid lookup keys for one raw ref, mirroring the server's
    ``_resolve_child_parent_session``: the raw key, its ``local_``-stripped
    form, and - for ``claude:`` / ``antigravity:`` refs - the tail itself
    local-strippable."""
    keys: list = []

    def _add(val) -> None:
        val = _clean(val)
        if val and val not in keys:
            keys.append(val)

    def _chain(val: str) -> None:
        _add(val)
        if val.startswith("local_") and len(val) > 6:
            _add(val[6:])

    _chain(ref)
    if ref.startswith("claude:") or ref.startswith("antigravity:"):
        _chain(ref.split(":", 1)[1])
    return keys


def _find_session_with_status(thread_id: str, sessions):
    """Resolve one raw parent ref to ``(status, session)``; never raises.

    ``status`` is ``_FIND_FOUND`` / ``_FIND_MISSING`` / ``_FIND_AMBIGUOUS``.
    Precedence mirrors ``server._resolve_child_parent_session``:

    1. the exact ``id`` (``harness:``-prefix variants) - highest precedence;
    2. ``alias_ids`` (the RAW ref only, as the server indexes them);
    3. NON-subagent ``session_id`` / ``agy_conversation_id`` /
       ``prior_session_ids`` under the server's key chain (raw,
       ``local_``-stripped, ``claude:`` / ``antigravity:`` tail).

    FAIL-CLOSED ambiguity (wp-bl9.15): when ONE fallback key answers with TWO
    DISTINCT sessions (different canonical ``id``s) the status is
    ``_FIND_AMBIGUOUS`` - the router holds instead of guessing which thread
    to wake. (The server resolver picks the first match there; the durable
    path never does.)
    """
    try:
        tid = _clean(thread_id)
        if not tid:
            return _FIND_MISSING, None
        rows = [s for s in (sessions or []) if isinstance(s, dict)]
        # Tier 1: exact id, harness:-prefix variants (seat_authority parity).
        hit = sa._find_session(tid, rows)
        if hit is not None:
            return _FIND_FOUND, hit
        # Tiers 2-3: one bucket per fallback key -> {canonical id: session}.
        alias_map: dict = {}
        sid_map: dict = {}
        for s in rows:
            cid = _clean(s.get("id"))
            if not cid:
                continue
            for aid in (s.get("alias_ids") or ()):
                akey = _clean(aid)
                if akey:
                    alias_map.setdefault(akey, {}).setdefault(cid, s)
            if s.get("is_subagent"):
                continue
            sid_vals = [s.get("session_id"), s.get("agy_conversation_id")]
            sid_vals.extend(s.get("prior_session_ids") or ())
            for val in sid_vals:
                key = _clean(val)
                if key:
                    sid_map.setdefault(key, {}).setdefault(cid, s)

        def _match(key_map: dict, key: str):
            bucket = key_map.get(key)
            if not bucket:
                return _FIND_MISSING, None
            if len(bucket) > 1:
                return _FIND_AMBIGUOUS, None
            return _FIND_FOUND, next(iter(bucket.values()))

        status, sess = _match(alias_map, tid)
        if status != _FIND_MISSING:
            return status, sess
        for key in _sid_ref_keys(tid):
            status, sess = _match(sid_map, key)
            if status != _FIND_MISSING:
                return status, sess
        return _FIND_MISSING, None
    except Exception:  # noqa: BLE001 - corrupt evidence is a hold, never a crash
        return _FIND_MISSING, None


def _find_session(thread_id: str, sessions) -> Optional[dict]:
    """Resolver session lookup, alias-aware; never raises (None on any failure
    OR ambiguity - callers that must tell an ambiguous ref apart use
    :func:`_find_session_with_status`)."""
    status, sess = _find_session_with_status(thread_id, sessions or [])
    return sess if status == _FIND_FOUND else None


def _target_busy(thread_id: str, sessions, is_busy: Optional[Callable[[str], bool]]) -> bool:
    """True when the routed target is mid-turn (defer, never deliver into a run)."""
    if not thread_id:
        return False
    if callable(is_busy):
        try:
            return bool(is_busy(thread_id))
        except Exception:  # noqa: BLE001 - a throwing check falls back to status facts
            pass
    sess = _find_session(thread_id, sessions)
    if sess is None:
        return False
    return _clean(sess.get("status")).lower() in DEFER_BUSY_STATUSES


# ---------------------------------------------------------------------------
# Pure routing decision (no I/O, no store: dict evidence in, decision out)
# ---------------------------------------------------------------------------


def route_child_callback(project, sessions, child, *,
                         is_busy: Optional[Callable[[str], bool]] = None) -> dict:
    """Resolve the ORIGINAL callback parent for a finished child turn.

    ``project`` — the authoritative project record (or ``None``); ``sessions``
    — the session snapshot (a list; anything else is evidence-unavailable);
    ``child`` — the finished child's record: ``child_id``, ``parent_id`` /
    ``parent_session_id`` (the explicit parent ref), ``turn_seq``,
    ``finished_at``, ``message``, ``status``, ``sender`` and the opt-out
    fields (``notify_parent_on_done`` / ``opt_out``). ``is_busy`` — optional
    injected busy check (the server's own); defaults to status facts.

    Parent refs resolve alias-aware (exact ``id`` first, then ``alias_ids`` /
    non-subagent session ids — server parity, wp-bl9.15): the RAW ref stays
    ``original_parent_id``, delivery targets are canonical session ids, and
    two DISTINCT sessions answering one fallback key hold
    ``authority_ambiguous`` instead of guessing.

    Never raises. Returns ``{decision, reason, child_id, turn_seq,
    finished_at, dedup_id, original_parent_id, project_id,
    child_project_id, target_id, provenance}`` — ``project_id`` prefers the
    IMMUTABLE child declaration over the injected record:

    * ``deliver_original`` — ordinary legitimate Beta/Pup/standby and active
      parents are unchanged; ``target_id`` is the original parent ref.
    * ``deliver_verified_leaf`` — retired same-seat rotation: the resolver's
      verified same-seat successor (the verified rotation leaf).
    * ``deliver_successor`` — drained former lead: the verified
      same-project ACTIVE successor only.
    * ``defer`` — the target is mid-turn: the record stays pending (with the
      intended target recorded) and :meth:`CallbackOutbox.retry_pending`
      re-routes it when the target frees up.
    * ``hold`` — unavailable/corrupt/ambiguous evidence, a child declaration
      that MISMATCHES the injected project record (project isolation: the
      child's declaration is compared BEFORE any target routing, so another
      project's contaminated bindings can never judge this callback), or a
      missing ``finished_at`` (the dedup identity would not be stable):
      durable pending hold, never a stale wake, never cross-project.
    * ``skip`` — opt-out: nothing is persisted.
    """
    child = child if isinstance(child, dict) else {}
    child_id = _clean(child.get("child_id"))
    turn_seq = _norm_turn(child.get("turn_seq"))
    finished_at = _clean(child.get("finished_at"))
    dedup = callback_dedup_id(child_id, turn_seq, finished_at)
    parent_ref = _clean(child.get("parent_id")) or _clean(child.get("parent_session_id"))
    child_declared = _clean(child.get("project_id"))
    proj = project if isinstance(project, dict) else None
    proj_id = _clean(proj.get("id")) if proj else ""

    def _result(decision: str, reason: str = "", target: str = "",
               provenance: Optional[dict] = None) -> dict:
        return {
            "decision": decision,
            "reason": reason,
            "child_id": child_id,
            "turn_seq": turn_seq,
            "finished_at": finished_at,
            "dedup_id": dedup,
            "original_parent_id": parent_ref,
            # The child's own declaration is IMMUTABLE and wins: the record's
            # project identity is the child's, not whatever record was
            # injected around it.
            "project_id": child_declared or proj_id,
            "child_project_id": child_declared,
            "target_id": target,
            "provenance": dict(provenance or {}),
        }

    def _hold(reason: str, provenance: Optional[dict] = None) -> dict:
        return _result(DECISION_HOLD, reason, "", provenance)

    # --- Corrupt / opted-out / unparented children.
    if not child_id:
        return _hold(HOLD_CORRUPT_CHILD)
    if child.get("notify_parent_on_done") is False or child.get("opt_out") is True:
        return _result(DECISION_SKIP, SKIP_OPT_OUT)
    if not finished_at:
        # finished_at is part of the dedup id: without a stable completion
        # stamp the identity of the finished turn is not stable, and a
        # re-enqueue could double-queue the same callback.
        return _hold(HOLD_MISSING_FINISHED_AT)
    if not parent_ref:
        return _hold(HOLD_NO_PARENT_REF)
    if not isinstance(sessions, list):
        return _hold(HOLD_EVIDENCE_UNAVAILABLE)
    # Project isolation: the child's declaration is immutable. Compare it
    # against the injected record BEFORE any target routing — a record that
    # would bind this parent through ANOTHER project's machinery must never
    # judge this callback.
    if child_declared and proj_id and child_declared != proj_id:
        return _hold(HOLD_CHILD_PROJECT_MISMATCH)

    lookup_status, parent_session = _find_session_with_status(parent_ref, sessions)
    if lookup_status == _FIND_AMBIGUOUS:
        # wp-bl9.15: TWO distinct sessions answer the same alias/sid fallback:
        # fail closed (durable hold), never guess which thread to wake.
        return _hold(HOLD_AUTHORITY_AMBIGUOUS)
    if parent_session is None:
        return _hold(HOLD_PARENT_MISSING)
    # wp-bl9.15: the RAW ref stays the provenance (original_parent_id), but
    # every downstream seat-authority lookup and the delivery target address
    # the session's OWN canonical id (the transport matches ids exactly; an
    # alias / sid ref would otherwise miss it).
    parent_canonical = _clean(parent_session.get("id")) or parent_ref
    parent_declared = _clean(parent_session.get("project_id"))

    # --- Project context. A declared project whose record was not injected
    # cannot run the seat machinery: hold (fail closed), never guess.
    if (child_declared or parent_declared) and not proj_id:
        return _hold(HOLD_PROJECT_RECORD)
    # Never cross-project: the parent declaring another project holds.
    if proj_id and parent_declared and parent_declared != proj_id:
        return _hold(HOLD_CROSS_PROJECT)

    retired_facts = (bool(parent_session.get("archived"))
                     or bool(_clean(parent_session.get("rotated_to"))))

    if not proj_id:
        # No project machinery: the parent's OWN session facts decide. A
        # legitimate ordinary parent is unchanged; a retired bare parent has
        # no promised leaf/successor redirect (never a stale wake).
        if retired_facts:
            return _hold(HOLD_BARE_RETIRED)
        target = parent_canonical
        if _target_busy(target, sessions, is_busy):
            return _result(DECISION_DEFER, DEFER_TARGET_BUSY, target)
        return _result(DECISION_DELIVER_ORIGINAL, "", target)

    # --- Seat machinery: the resolver arbitrates every explicit channel.
    try:
        attribution = sa.attribute_thread_to_pack(proj, parent_canonical, sessions=sessions)
    except Exception:  # noqa: BLE001 - corrupt evidence is a hold, never a crash
        return _hold(HOLD_AUTHORITY_UNAVAILABLE)
    if not isinstance(attribution, dict):
        return _hold(HOLD_AUTHORITY_UNAVAILABLE)
    if attribution.get("conflict"):
        return _hold(HOLD_ATTRIBUTION_AMBIGUOUS)
    pack_id = _clean(attribution.get("pack_id"))
    provenance: dict = {"attributed_pack_id": pack_id}
    if not pack_id:
        # Truly unbound parent inside a project: same session-facts rules.
        if retired_facts:
            return _hold(HOLD_BARE_RETIRED, provenance)
        target = parent_canonical
        if _target_busy(target, sessions, is_busy):
            return _result(DECISION_DEFER, DEFER_TARGET_BUSY, target, provenance)
        return _result(DECISION_DELIVER_ORIGINAL, "", target, provenance)

    pack_rec = None
    for cand in proj.get("packs") or []:
        if isinstance(cand, dict) and _clean(cand.get("id")) == pack_id:
            pack_rec = cand
            break
    if pack_rec is None:
        return _hold(HOLD_AUTHORITY_UNAVAILABLE, provenance)

    try:
        verdict = sa.resolve_seat_authority(proj, pack_rec, thread_id=parent_canonical,
                                            sessions=sessions)
    except Exception:  # noqa: BLE001
        return _hold(HOLD_AUTHORITY_UNAVAILABLE, provenance)
    if not isinstance(verdict, dict):
        return _hold(HOLD_AUTHORITY_UNAVAILABLE, provenance)

    authority_state = _clean(verdict.get("authority_state"))
    retirement_reason = _clean(verdict.get("retirement_reason"))
    successor_state = _clean(verdict.get("successor_state"))
    provenance.update({
        "authority_state": authority_state,
        "retirement_reason": retirement_reason,
        "successor_state": successor_state,
        "successor_verified": bool(verdict.get("successor_verified")),
        "pack_state": _clean(verdict.get("pack_state")),
    })

    if authority_state == sa.AUTHORITY_AMBIGUOUS:
        return _hold(HOLD_AUTHORITY_AMBIGUOUS, provenance)
    if authority_state in (sa.AUTHORITY_UNAVAILABLE, sa.AUTHORITY_SEATLESS):
        return _hold(HOLD_AUTHORITY_UNAVAILABLE, provenance)
    if authority_state == sa.AUTHORITY_UNRELATED_PROJECT:
        return _hold(HOLD_CROSS_PROJECT, provenance)
    if authority_state == sa.AUTHORITY_UNATTRIBUTED:
        # Bare membership (roster / stray mirror) is never seat evidence
        # (wp-bl9.6 F1): the parent's own session facts decide.
        if retired_facts:
            return _hold(HOLD_BARE_RETIRED, provenance)
        target = parent_canonical
        if _target_busy(target, sessions, is_busy):
            return _result(DECISION_DEFER, DEFER_TARGET_BUSY, target, provenance)
        return _result(DECISION_DELIVER_ORIGINAL, "", target, provenance)

    if not verdict.get("retired_authority"):
        # active_primary / configured_standby / lineage holder: legitimate —
        # unchanged, straight to the original parent.
        target = parent_canonical
        if _target_busy(target, sessions, is_busy):
            return _result(DECISION_DEFER, DEFER_TARGET_BUSY, target, provenance)
        return _result(DECISION_DELIVER_ORIGINAL, "", target, provenance)

    # --- Retired: the promised redirects only.
    successor_id = _clean(verdict.get("successor_thread_id"))
    successor_ok = (bool(verdict.get("successor_verified"))
                    and successor_state == sa.SUCCESSOR_HOLDING
                    and bool(successor_id)
                    and not sa._same_thread(successor_id, parent_canonical))
    if successor_state == sa.SUCCESSOR_AMBIGUOUS:
        return _hold(HOLD_SUCCESSOR_AMBIGUOUS, provenance)

    if retirement_reason in (sa.RETIRED_SUPERSEDED, sa.RETIRED_ROTATED):
        # Retired same-seat rotation -> the verified leaf channel.
        if successor_ok:
            target = successor_id
            if _target_busy(target, sessions, is_busy):
                return _result(DECISION_DEFER, DEFER_TARGET_BUSY, target, provenance)
            return _result(DECISION_DELIVER_LEAF, "", target, provenance)
        return _hold(HOLD_LEAF_UNVERIFIED if retirement_reason == sa.RETIRED_ROTATED
                     else HOLD_NO_SUCCESSOR, provenance)

    if retirement_reason == sa.RETIRED_DRAINED_PACK:
        # Drained former lead -> the verified same-project ACTIVE successor
        # ONLY. The resolver already rejects foreign/archived candidates;
        # re-check the successor's own declaration as belt-and-braces.
        if successor_ok:
            succ_sess = _find_session(successor_id, sessions)
            if succ_sess is not None:
                succ_declared = _clean(succ_sess.get("project_id"))
                if succ_declared and succ_declared != proj_id:
                    return _hold(HOLD_CROSS_PROJECT, provenance)
            target = successor_id
            if _target_busy(target, sessions, is_busy):
                return _result(DECISION_DEFER, DEFER_TARGET_BUSY, target, provenance)
            return _result(DECISION_DELIVER_SUCCESSOR, "", target, provenance)
        return _hold(HOLD_NO_SUCCESSOR, provenance)

    # Archived (or any other retirement with no promised redirect): hold.
    # The record stays durable pending — retry_pending re-routes it if the
    # evidence or the policy gains a verifiable successor later.
    return _hold(HOLD_RETIREMENT_NOT_PROMISED, provenance)


# ---------------------------------------------------------------------------
# Durable record lifecycle
# ---------------------------------------------------------------------------


class CallbackOutboxError(RuntimeError):
    """The outbox document exists but is corrupt: fail loudly, never silently
    drop durable pending callbacks."""


def _atomic_write_json(path: pathlib.Path, payload: dict) -> None:
    """Repo atomic idiom: sibling temp + fsync + os.replace (UTF-8, LF, no BOM)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _empty_doc() -> dict:
    return {"version": SCHEMA_VERSION, "updated_at": _now_iso(), "records": {}}


# Per-path shared locks: every instance constructed over the SAME normalized
# path shares one RLock, so two CallbackOutbox objects inside one process
# serialize their read-modify-write cycles ("two instances, one server").
# Cross-process singleton drainer is the server's responsibility (documented
# boundary — the in-process lock cannot arbitrate across processes).
_PATH_LOCKS: dict = {}
_PATH_LOCKS_META = threading.Lock()


def _path_lock(path: pathlib.Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _PATH_LOCKS_META:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _reconstructed_child(rec: dict) -> dict:
    """Rebuild the routing child from a durable record (replay fidelity).

    The child's project declaration is restored from the immutable stored
    ``child_project_id``; only when that key is MISSING (legacy record) is it
    backfilled from the stored ``project_id`` — never overwritten, never
    invented for a child that declared nothing.
    """
    declared = rec.get("child_project_id")
    if declared is None:
        declared = rec.get("project_id", "")
    return {
        "child_id": rec.get("child_id", ""),
        "parent_id": rec.get("original_parent_id", ""),
        "turn_seq": rec.get("turn_seq", ""),
        # Replay reuses the STORED finished_at: the dedup identity of the
        # finished turn is stable across retries by construction.
        "finished_at": rec.get("finished_at", ""),
        "message": rec.get("message", ""),
        "status": rec.get("status", ""),
        "sender": rec.get("sender", ""),
        "project_id": declared or "",
    }


def _anchor_allows_reroute(
    rec: dict,
    project,
    *,
    strict_scope: bool = False,
    known_project_ids=None,
) -> bool:
    """R1 affinity gate: may the evidence injected here judge this record?

    The record's immutable effective anchor is its ``anchor_project_id``
    (the project it was scoped/inferred under at enqueue; legacy records
    without the key fall back to ``project_id``).

    * Declared child (``child_project_id``):
      - Single-scope callers (``strict_scope=False``, default): always YES —
        the router itself holds the mismatch against an injected foreign
        record and fails closed recordless (B1 behaviour, unchanged).
      - Multi-scope drainers (``strict_scope=True``): ONLY the child's own
        matching project record may judge it — preventing a subsequent
        foreign scope in a sweep loop from overwriting a pending/deferred
        record with ``child_project_mismatch``. When ``known_project_ids`` is
        supplied and the declared project is absent from it (deleted/missing),
        the recordless (``project=None``) scope judges it so it fails closed
        as ``project_record_unavailable`` instead of staying stale.
    * Undeclared child scoped under project A: ONLY A's own record may
      judge it — never another project's record (even with contaminated
      bindings of the parent), never recordless evidence (which would
      bare-flip a scoped anchor).
    * Truly bare record (empty anchor): bare evidence only — a
      project-scoped reroute/claim is not this record's scope.
    """
    child_declared = _clean(rec.get("child_project_id"))
    proj = project if isinstance(project, dict) else None
    injected = _clean(proj.get("id")) if proj else ""
    if child_declared:
        if not strict_scope:
            return True
        if injected == child_declared:
            return True
        if (not injected and known_project_ids is not None
                and child_declared not in known_project_ids):
            return True
        return False
    anchor = _clean(rec.get("anchor_project_id") or rec.get("project_id", ""))
    if anchor:
        return injected == anchor
    return not injected


class CallbackOutbox:
    """Durable child-callback outbox at an EXPLICIT injected path.

    The path is required (no default, no live location): tests inject a
    tempdir, the future server wiring injects its state path. Every mutation
    is a whole-document read-modify-write under an RLock, persisted atomically
    (temp + fsync + ``os.replace``), so concurrent enqueues dedup, a restart
    replays everything durable, and a mid-write crash can never leave a
    partial document.

    Record lifecycle: ``pending`` (routed/deferred/held — undelivered) ->
    ``delivering`` (claimed by a drainer, holding a ``claim_token`` receipt)
    -> ``acked`` (delivered under a valid receipt). A drainer that crashes
    mid-delivery leaves an orphan ``delivering`` record: :meth:`retry_pending`
    releases claims older than ``claim_ttl_seconds`` back to ``pending`` and
    re-routes them on fresh evidence, so an orphan is never re-claimed from
    a stale cached target. Every record carries its immutable effective
    project anchor (``anchor_project_id``): retry/claim re-route a record
    only against evidence from its own scope, and inert missing-stamp
    holds are dropped on retry with an audit entry (the component never
    invents a timestamp). ``pending()`` is inspection/replay only — never
    deliver from it. See the module docstring for the bounded at-least-once
    (explicitly NOT exactly-once) crash window.

    Concurrency: instances sharing one normalized path share one in-process
    lock; ONE active drainer per path is the server's responsibility.
    """

    def __init__(self, path, *, claim_ttl_seconds: float = DEFAULT_CLAIM_TTL_SECONDS):
        if path is None or not str(path).strip():
            raise ValueError("CallbackOutbox requires an explicit path (no live default)")
        try:
            ttl = float(claim_ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("claim_ttl_seconds must be a number") from exc
        if ttl < 0:
            raise ValueError("claim_ttl_seconds must be >= 0")
        self._path = pathlib.Path(str(path))
        self._claim_ttl = ttl
        # Shared per normalized path: two instances over one document
        # serialize instead of interleaving read-modify-write cycles.
        self._lock = _path_lock(self._path)

    @property
    def path(self) -> pathlib.Path:
        return self._path

    # -- internals (callers hold the lock) ----------------------------------

    def _read(self) -> dict:
        if not self._path.exists():
            return _empty_doc()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CallbackOutboxError(
                "callback outbox document is corrupt: %s" % exc) from exc
        if not isinstance(raw, dict):
            raise CallbackOutboxError(
                "callback outbox document is malformed: %s" % self._path)
        version = raw.get("version")
        if version != SCHEMA_VERSION:
            raise CallbackOutboxError(
                "callback outbox document has unsupported version %r (this "
                "component reads/writes %r): %s"
                % (version, SCHEMA_VERSION, self._path))
        records = raw.get("records")
        if not isinstance(records, dict):
            raise CallbackOutboxError(
                "callback outbox document is malformed: %s" % self._path)
        for key, rec in records.items():
            if not isinstance(rec, dict):
                raise CallbackOutboxError(
                    "callback outbox record %r is malformed: %s" % (key, self._path))
            for field in ("dedup_id", "child_id", "state"):
                if not isinstance(rec.get(field), str):
                    raise CallbackOutboxError(
                        "callback outbox record %r lacks %r: %s"
                        % (key, field, self._path))
            if rec["dedup_id"] != key:
                raise CallbackOutboxError(
                    "callback outbox record key %r != dedup_id %r: %s"
                    % (key, rec["dedup_id"], self._path))
            if rec["state"] not in (STATE_PENDING, STATE_DELIVERING, STATE_ACKED):
                raise CallbackOutboxError(
                    "callback outbox record %r has unknown state %r: %s"
                    % (key, rec["state"], self._path))
        return raw

    def _write(self, doc: dict) -> None:
        doc["version"] = SCHEMA_VERSION
        doc["updated_at"] = _now_iso()
        _atomic_write_json(self._path, doc)

    # -- public API ----------------------------------------------------------

    def enqueue(self, child, *, project=None, sessions=None,
                is_busy: Optional[Callable[[str], bool]] = None) -> dict:
        """Route + durably put one finished child turn (idempotent).

        ``skip`` (opt-out) is never persisted. An existing record with the
        same stable dedup id is never overwritten: the second enqueue reports
        ``duplicate`` regardless of where the first one routed — the dedup id
        is independent of parent reroutes. ``finished_at`` must be the child
        meta's STABLE completion stamp (it is part of the dedup id): passing
        a different stamp for the same turn would create a second record.
        Each record also stores its immutable effective project anchor
        (``anchor_project_id``): the project it was scoped/inferred under
        here — the child's declaration wins — which later retries and
        claims enforce (the module docstring's affinity rules).
        """
        route = route_child_callback(project, sessions, child, is_busy=is_busy)
        if route["decision"] == DECISION_SKIP:
            return {"queued": False, "reason": route["reason"], "dedup_id": ""}
        did = route["dedup_id"]
        now = _now_iso()
        with self._lock:
            doc = self._read()
            existing = doc["records"].get(did)
            if existing is not None:
                return {"queued": False, "reason": "duplicate", "dedup_id": did,
                        "state": existing.get("state", "")}
            record = {
                "dedup_id": did,
                "child_id": route["child_id"],
                "turn_seq": route["turn_seq"],
                # The child meta's stable completion stamp: replay reuses
                # this value, so the dedup identity never drifts on retry.
                "finished_at": route["finished_at"],
                "original_parent_id": route["original_parent_id"],
                # project_id prefers the immutable child declaration;
                # child_project_id keeps the raw declaration so replay
                # reconstruction is faithful (backfill only, never overwrite).
                "project_id": route["project_id"],
                "child_project_id": route.get("child_project_id", ""),
                # Immutable effective project anchor (R1): the project this
                # record was scoped/inferred under at enqueue — the child's
                # declaration, the injected record's id, or "" when truly
                # bare. Never overwritten afterwards.
                "anchor_project_id": route["project_id"],
                "message": _clean(child.get("message")) if isinstance(child, dict) else "",
                "status": _clean(child.get("status")) if isinstance(child, dict) else "",
                "sender": _clean(child.get("sender")) if isinstance(child, dict) else "",
                "decision": route["decision"],
                "reason": route["reason"],
                "target_id": route["target_id"],
                "provenance": route["provenance"],
                "state": STATE_PENDING,
                "attempts": 0,
                "claimed_by": "",
                "claimed_at": "",
                "claim_token": "",
                "created_at": now,
                "updated_at": now,
            }
            doc["records"][did] = record
            self._write(doc)
        return {"queued": True, "dedup_id": did, "decision": route["decision"],
                "reason": route["reason"], "target_id": route["target_id"]}

    def _claim_is_stale(self, rec: dict, now_dt: datetime.datetime) -> bool:
        """A ``delivering`` record is an orphan when its claim is older than
        the TTL, or its claim stamp is missing/corrupt. Fail-safe direction:
        release to pending and re-route — never strand the callback, never
        trust the old cached target."""
        ts = _clean(rec.get("claimed_at"))
        if not ts:
            return True
        claimed = _parse_iso(ts)
        if claimed is None:
            return True
        return (now_dt - claimed).total_seconds() > self._claim_ttl

    def retry_pending(self, *, project=None, sessions=None,
                      is_busy: Optional[Callable[[str], bool]] = None,
                      strict_scope: bool = False,
                      known_project_ids=None) -> dict:
        """Reclaim orphans + drop inert holds + re-route the scope's records.

        Three jobs, in order:

        1. **Orphan reclaim** — a ``delivering`` record whose claim is older
           than ``claim_ttl_seconds`` (or carries a missing/corrupt claim
           stamp) belongs to a drainer that crashed before ack: release it
           back to ``pending`` with the receipt cleared (``attempts`` is
           kept — the delivery WAS attempted).
        2. **Inert-hold drop** — a PENDING record with no stable completion
           stamp and the explicit ``missing_finished_at`` hold reason can
           never be delivered (its dedup identity is unstable): drop it. A
           valid (stamped) callback is never touched and NO timestamp is
           ever invented. Every drop is counted in ``discarded`` and listed
           in ``discarded_records`` (``dedup_id``/``child_id``/``turn_seq``/
           ``reason``) so the wiring can log the audit; a corrected
           re-enqueue under the child's real stable stamp then yields
           exactly ONE deliverable record and no inert duplicate.
        3. **Fresh re-route (scope affinity)** — every remaining pending
           record whose OWN scope matches the evidence passed here is
           re-routed in place, so a reclaimed record is never re-claimed
           from a stale cached target. A record anchored to another project
           (an A-scoped inferred record against B's record, even with
           contaminated bindings, or against recordless evidence, which
           would bare-flip the scoped anchor) or a truly bare record against
           project evidence is left UNTOUCHED — not re-routed, not counted,
           anchor preserved. The wiring reroutes per project: ONE call
           refreshes ONE scope.

        The dedup id and the original provenance never change — only the
        decision/reason/target/provenance are updated when a re-route
        happens (provenance is refreshed whenever ANY routing fact changed,
        including attribution under the same decision) — and ``project_id``
        is backfilled ONLY when genuinely absent (never overwritten: an
        anchor cannot move A -> B). The raw ``child_project_id``
        declaration is preserved untouched.
        """
        now = _now_iso()
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        with self._lock:
            doc = self._read()
            released = 0
            for rec in doc["records"].values():
                if rec.get("state") != STATE_DELIVERING:
                    continue
                if self._claim_is_stale(rec, now_dt):
                    rec["state"] = STATE_PENDING
                    rec["claim_token"] = ""
                    rec["claimed_by"] = ""
                    rec["claimed_at"] = ""
                    rec["updated_at"] = now
                    released += 1
            # Inert-hold drop (audit): missing stamp + the explicit hold
            # reason only. Never a valid callback; never an invented stamp.
            dropped: list = []
            for did in [k for k, rec in doc["records"].items()
                        if rec.get("state") == STATE_PENDING
                        and not _clean(rec.get("finished_at"))
                        and rec.get("decision") == DECISION_HOLD
                        and rec.get("reason") == HOLD_MISSING_FINISHED_AT]:
                gone = doc["records"].pop(did)
                dropped.append({"dedup_id": did,
                                "child_id": gone.get("child_id", ""),
                                "turn_seq": gone.get("turn_seq", ""),
                                "reason": HOLD_MISSING_FINISHED_AT})
            routed = deferred = held = changed = 0
            for rec in doc["records"].values():
                if rec.get("state") != STATE_PENDING:
                    continue
                if not _anchor_allows_reroute(
                    rec,
                    project,
                    strict_scope=strict_scope,
                    known_project_ids=known_project_ids,
                ):
                    # Affinity: not this scope's evidence — untouched,
                    # uncounted, anchor preserved.
                    continue
                child = _reconstructed_child(rec)
                new_route = route_child_callback(project, sessions, child, is_busy=is_busy)
                old = (rec.get("decision"), rec.get("target_id"), rec.get("reason"),
                       rec.get("provenance"))
                new = (new_route["decision"], new_route["target_id"],
                       new_route["reason"], new_route["provenance"])
                if new_route["decision"] in _DELIVER_DECISIONS:
                    routed += 1
                elif new_route["decision"] == DECISION_DEFER:
                    deferred += 1
                else:
                    held += 1
                if new != old:
                    changed += 1
                    rec["decision"], rec["target_id"], rec["reason"] = new[:3]
                    rec["provenance"] = new_route["provenance"]
                    # Backfill ONLY when genuinely absent — the anchor is
                    # immutable; never overwrite A with B.
                    if not _clean(rec.get("project_id")):
                        rec["project_id"] = new_route["project_id"]
                    rec["updated_at"] = now
            if released or changed or dropped:
                self._write(doc)
        return {"routed": routed, "deferred": deferred, "held": held,
                "changed": changed, "released": released,
                "discarded": len(dropped), "discarded_records": dropped}

    def claim(self, parent_id: str, *, claimed_by: str = "",
              max_records: Optional[int] = None, project=None, sessions=None,
              is_busy: Optional[Callable[[str], bool]] = None,
              strict_scope: bool = False,
              known_project_ids=None) -> list:
        """Idempotent delivery handshake, step 1: take PENDING records routed
        to ``parent_id`` (deliver decisions only) into ``delivering``, bump
        ``attempts`` and issue a per-record ``claim_token`` receipt.

        NEVER deliver from a stale cached target: when fresh evidence is
        passed here (``project``/``sessions``/``is_busy``), every candidate
        record is re-routed in place BEFORE matching, so a record whose
        target changed (rotation, cutover, successor loss) is not claimed
        under the old parent. Scope affinity (R1): a record whose anchor
        does not match the evidence passed here is skipped ENTIRELY — a
        mismatched claim never re-routes it and never takes it under a
        cached foreign target. Without evidence the caller must run
        :meth:`retry_pending` first (the drain protocol: per-project reroute,
        then claim with the SAME fresh evidence immediately before
        delivery). Held/deferred records are never claimable; ``delivering``
        records are never re-claimed here — aged orphans are released by
        :meth:`retry_pending`.
        """
        pid = _clean(parent_id)
        if not pid:
            return []
        reroute = (project is not None or sessions is not None
                   or is_busy is not None)
        now = _now_iso()
        out: list = []
        with self._lock:
            doc = self._read()
            touched = False
            for rec in doc["records"].values():
                if max_records is not None and len(out) >= max_records:
                    break
                if rec.get("state") != STATE_PENDING:
                    continue
                if reroute and not _anchor_allows_reroute(
                    rec,
                    project,
                    strict_scope=strict_scope,
                    known_project_ids=known_project_ids,
                ):
                    # Affinity: mismatched evidence never re-routes this
                    # record NOR takes it under a cached (foreign) target.
                    continue
                if reroute:
                    fresh = route_child_callback(project, sessions,
                                                 _reconstructed_child(rec),
                                                 is_busy=is_busy)
                    old = (rec.get("decision"), rec.get("target_id"),
                           rec.get("reason"), rec.get("provenance"))
                    new = (fresh["decision"], fresh["target_id"],
                           fresh["reason"], fresh["provenance"])
                    if new != old:
                        touched = True
                        rec["decision"], rec["target_id"], rec["reason"] = new[:3]
                        rec["provenance"] = fresh["provenance"]
                        # Backfill ONLY when genuinely absent — never
                        # overwrite the immutable anchor (A -> B is impossible).
                        if not _clean(rec.get("project_id")):
                            rec["project_id"] = fresh["project_id"]
                        rec["updated_at"] = now
                if rec.get("decision") not in _DELIVER_DECISIONS:
                    continue
                if _clean(rec.get("target_id")) != pid:
                    continue
                rec["state"] = STATE_DELIVERING
                rec["attempts"] = int(rec.get("attempts") or 0) + 1
                rec["claimed_by"] = claimed_by
                rec["claimed_at"] = now
                rec["claim_token"] = uuid.uuid4().hex
                rec["updated_at"] = now
                touched = True
                out.append(dict(rec))
            if touched:
                self._write(doc)
        return out

    def ack(self, dedup_id: str, *, claim_token: str = "") -> dict:
        """Idempotent delivery handshake, step 2: mark one record ``acked``
        under the receipt its claim issued.

        A valid CURRENT receipt is REQUIRED: ``ack`` rejects a record that
        was never claimed (``not_claimed`` — a pending record must never be
        acked away undelivered) and a ``delivering`` record whose current
        claim token is missing or does not match (``bad_claim`` — a stale
        receipt from a reclaimed orphan, or a wrong one). Unknown id ->
        ``{"ok": False, "reason": "unknown"}``; an already acked record is a
        no-op success (a redelivered callback may ack twice).
        """
        did = _clean(dedup_id)
        token = _clean(claim_token)
        with self._lock:
            doc = self._read()
            rec = doc["records"].get(did)
            if rec is None:
                return {"ok": False, "reason": "unknown"}
            if rec.get("state") == STATE_ACKED:
                return {"ok": True, "reason": "already_acked"}
            if rec.get("state") != STATE_DELIVERING:
                return {"ok": False, "reason": "not_claimed"}
            current = _clean(rec.get("claim_token"))
            if not current or not token or token != current:
                return {"ok": False, "reason": "bad_claim"}
            now = _now_iso()
            rec["state"] = STATE_ACKED
            rec["acked_at"] = now
            rec["claim_token"] = ""  # the receipt is consumed with the ack
            rec["updated_at"] = now
            self._write(doc)
        return {"ok": True, "reason": ""}

    def pending(self, parent_id: str = "") -> list:
        """Restart replay view: every undelivered record (``pending`` +
        ``delivering``), in enqueue order; ``parent_id`` filters on the
        routed target when given.

        INSPECTION ONLY — never deliver from this view. A ``delivering``
        record shown here may be an orphan of a crashed drainer carrying a
        stale cached target: run :meth:`retry_pending` (orphan reclaim +
        fresh re-route) and deliver only from a :meth:`claim` receipt.
        """
        pid = _clean(parent_id)
        with self._lock:
            doc = self._read()
            out = []
            for rec in doc["records"].values():
                state = rec.get("state")
                if state not in (STATE_PENDING, STATE_DELIVERING):
                    continue
                if pid and _clean(rec.get("target_id")) != pid:
                    continue
                out.append(dict(rec))
        return out

    def snapshot(self) -> list:
        """Every record (any state), in enqueue order — read-only view."""
        with self._lock:
            doc = self._read()
            return [dict(rec) for rec in doc["records"].values()]

    def stats(self) -> dict:
        with self._lock:
            doc = self._read()
        by_state: dict = {}
        by_decision: dict = {}
        for rec in doc["records"].values():
            by_state[rec.get("state", "?")] = by_state.get(rec.get("state", "?"), 0) + 1
            by_decision[rec.get("decision", "?")] = by_decision.get(rec.get("decision", "?"), 0) + 1
        return {"total": len(doc["records"]), "by_state": by_state,
                "by_decision": by_decision}