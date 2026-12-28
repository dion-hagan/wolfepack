"""wp-bl9.7: durable transport-acceptance receipts for child callbacks.

Audit context (M3b FINAL, commit cfd982b): the server's delivery gate
(``_deliver_parent_callback_to_thread``) returns ``(True, "")`` only AFTER it
has already initiated the side effect - a warm-pool hand-off under the pool
lock, a cold worker spawn with its pid stamped to the child meta, or an
agy/codex spawn thread. No transport in the fleet offers atomic or
idempotent admission, and ``deliver_fn`` can also raise AFTER a side effect
has been kicked off (e.g. the meta stamp failing after a successful cold
spawn). The adapter's outbox ack is the only durability write and it happens
strictly after acceptance, so a crash between acceptance and ack leaves the
record ``delivering`` until the claim TTL releases it - and the replay then
re-sends: a duplicate wake (second worker, second warm message).

This module adds the missing durable layer: a small receipt document keyed
by the STABLE outbox dedup id (child + turn + finished_at) plus the
IMMUTABLE target/project identity the acceptance was validated for.

Admission lifecycle
-------------------

    pending_intent   the transport call was initiated; outcome unproven
    accepted         the verified acceptance boundary was reached and a
                     non-empty proof is carried; replay must never re-send
    ambiguous        the outcome is unknown (crash mid-call, an exception
                     that cannot rule out side effects, or a transport that
                     cannot prove acceptance): held for EXPLICIT
                     reconciliation - never fabricated, never silently
                     dropped, never unconditionally retried
    rejected         a pre-admission failure was PROVEN (no side effects):
                     retry is safe
    dropped          an operator explicitly decided this callback must
                     never be delivered again (reconciliation outcome)

Unknown-state policy: the ABSENCE of a rejection is never an acceptance. A
``pending_intent`` with no terminal write (the process died mid-call)
replays as a HOLD, not a resend.

Persistence
-----------

Reuses the frozen outbox component's persistence idiom verbatim (sibling
temp + ``os.replace``, UTF-8 LF no BOM, via ``callback_outbox.
_atomic_write_json``) under the shared per-path lock (``_path_lock``), so
two store instances over one directory serialize their read-modify-write
cycles in-process. Cross-process is the server's documented single-drainer
boundary, same as the outbox. Every operation is never-raise: a persist
fault or a corrupt / unreadable document returns ``{"ok": False,
"reason": ...}`` and NEVER overwrites the unreadable document (fail
closed). ``replay_decision`` maps a receipt to the wired adapter's
send / suppress / hold contract and is the hermetic integration surface.
Every record operation returning ``{"ok": False, "reason":
"persist_failed"}`` is a HARD STOP for the wired adapter: an unpersisted
intent must never gate a ``deliver_fn`` call.

Wired adapter semantics (``callback_wiring._deliver_target``)
-------------------------------------------------------------

``begin_intent`` is the ATOMIC SINGLE-WINNER permit and the only
authorization to call the transport: ``ok`` True ONLY when this call made
the NEW valid intent transition (an absent receipt, or a proven
``rejected`` receipt starting a safe retry). An existing ``pending_intent``
refuses (``already_pending_intent``): a separate lookup, or a successful
re-intent, NEVER authorizes a second send - so a claim-TTL release and a
hot/watcher re-entry cannot duplicate the wake.

Operator reconciliation path (explicit, audited, never automatic): a
receipt held ``ambiguous`` or ``pending_intent`` is resolved ONLY by
``reconcile(dedup_id, resolution, reason=...)`` with a logged reason.
Reconcile against the receipt's ORIGINAL identity - a cutover (rotated or
archived target, changed project scope) never overrides the stored
identity: ``reconcile(..., target_id=..., project_id=...)`` accepts only
the ORIGINAL values, and a mismatch stays a durable auditable hold until
the operator resolves it. Valid work is never auto-dropped: no timeout,
re-route or retry policy may move an ambiguous/pending receipt to
``dropped`` by itself - only an explicit reconcile reason does.

SF1: the document carries an EXACT schema-version gate - a document from
another version (or one with a malformed receipt entry) is never trusted,
never overwritten, and fails closed (hold) instead of sending.

Minimal future server wiring (NOT this slice; current M3b behaviour is
preserved until the receipt is actually wired)
----------------------------------------------

In the adapter's ``_deliver_target``, around the existing ``deliver_fn``
call ONLY (the server's gate itself is never edited):

    decision = replay_decision(store, rec["dedup_id"],
                               target_id=target_id, project_id=project_id)
    if decision["action"] == "suppress":   # accepted or dropped
        -> do not send; a later wired slice acks the record citing
           the receipt (the receipt then survives an ack-crash)
    if decision["action"] == "hold":
        -> durable hold + audit; explicit ``reconcile`` only
    store.record_intent(dedup_id=..., target_id=..., project_id=...)
    try:
        ok, err = deliver_fn(...)          # the existing gate, unchanged
    except Exception as exc:               # side effects NOT ruled out
        store.record_ambiguous(..., reason=str(exc)[:300])
        raise                              # existing transient handling
    if ok:
        store.record_accepted(..., proof="gate_returned_true")
    else:                                  # every False is pre-admission
        store.record_rejected(..., reason=err)
    ...then the existing ack write (unchanged)

Record the accepted receipt BEFORE the ack: the receipt then survives an
ack-crash and the replay sees ``accepted`` and suppresses the duplicate
wake - the exact window this bead was filed for.

Real transport limitation (do not over-claim): acceptance is
fire-and-forget at every point in the current fleet. ``gate_returned_true``
proves the gate returned True after initiating the spawn/hand-off - it is
NOT an atomic idempotent admission key. This component therefore claims
durable DUPLICATE SUPPRESSION at the acceptance boundary and a truthful
unknown state, NEVER exactly-once delivery. A transport that later grows
an idempotent admission key would carry that key as the ``proof`` and
would be the only path to an exactly-once claim.
"""
from __future__ import annotations

import json
import pathlib

import callback_outbox as co

__all__ = [
    "RECEIPT_FILENAME",
    "RECEIPT_SCHEMA_VERSION",
    "STATE_PENDING_INTENT",
    "STATE_ACCEPTED",
    "STATE_AMBIGUOUS",
    "STATE_REJECTED",
    "STATE_DROPPED",
    "ACTION_SEND",
    "ACTION_SUPPRESS",
    "ACTION_HOLD",
    "RECONCILE_CONFIRM_ACCEPTED",
    "RECONCILE_CONFIRM_REJECTED",
    "RECONCILE_DROP",
    "ReceiptStore",
    "receipt_path_for",
    "replay_decision",
]

RECEIPT_FILENAME = "callback-receipts.json"
RECEIPT_SCHEMA_VERSION = 1

STATE_PENDING_INTENT = "pending_intent"
STATE_ACCEPTED = "accepted"
STATE_AMBIGUOUS = "ambiguous"
STATE_REJECTED = "rejected"
STATE_DROPPED = "dropped"

# Replay decisions for the (future) wired adapter.
ACTION_SEND = "send"          # no receipt or a proven rejection: safe retry
ACTION_SUPPRESS = "suppress"  # accepted / dropped: never re-send
ACTION_HOLD = "hold"          # unknown outcome: durable hold, reconcile only

# Explicit reconciliation outcomes (``ReceiptStore.reconcile``).
RECONCILE_CONFIRM_ACCEPTED = "confirm_accepted"
RECONCILE_CONFIRM_REJECTED = "confirm_rejected"
RECONCILE_DROP = "drop"

_RECONCILIATIONS = frozenset({
    RECONCILE_CONFIRM_ACCEPTED,
    RECONCILE_CONFIRM_REJECTED,
    RECONCILE_DROP,
})

# Bounded per-receipt audit trail; the live state is the record itself.
_HISTORY_CAP = 8

# Legal automatic transitions out of each state. ``pending_intent`` may
# terminalize; ``rejected`` may start a fresh safe retry; accepted /
# ambiguous / dropped only move through explicit ``reconcile``.
_LEGAL_TRANSITIONS = {
    STATE_PENDING_INTENT: {STATE_ACCEPTED, STATE_AMBIGUOUS, STATE_REJECTED},
    STATE_REJECTED: {STATE_PENDING_INTENT},
    STATE_ACCEPTED: frozenset(),
    STATE_AMBIGUOUS: frozenset(),
    STATE_DROPPED: frozenset(),
}

# States that explicit reconciliation may resolve.
_RECONCILABLE = frozenset({STATE_PENDING_INTENT, STATE_AMBIGUOUS, STATE_REJECTED})


def _clean(val) -> str:
    return str(val).strip() if val is not None else ""


def receipt_path_for(state_dir) -> pathlib.Path:
    """The single injected receipt document; strict like the outbox path."""
    if not _clean(state_dir):
        raise ValueError("callback_receipt requires an explicit state_dir (no live default)")
    return pathlib.Path(str(state_dir)) / RECEIPT_FILENAME


def _empty_document() -> dict:
    return {"version": RECEIPT_SCHEMA_VERSION, "updated_at": "", "receipts": {}}


def _load_document(path: pathlib.Path):
    """(doc, "") on missing/valid; (None, reason) on unreadable/corrupt.

    A zero-byte or unparseable file is corruption, never a fresh document:
    callers must fail closed instead of overwriting the lost receipts.
    """
    if not path.is_file():
        return _empty_document(), ""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None, "document_unreadable"
    if not raw.strip():
        return None, "document_corrupt"
    try:
        doc = json.loads(raw)
    except ValueError:
        return None, "document_corrupt"
    if not isinstance(doc, dict) or not isinstance(doc.get("receipts"), dict):
        return None, "document_corrupt"
    # SF1: exact schema-version gate + malformed-entry validation. A
    # document from another schema version, or one carrying a malformed
    # receipt entry, is NEVER trusted as valid: fail closed (the wired
    # adapter holds instead of sending) and never overwrite the file.
    if doc.get("version") != RECEIPT_SCHEMA_VERSION:
        return None, "unsupported_schema_version"
    for key, value in doc["receipts"].items():
        if not _clean(key) or not isinstance(value, dict):
            return None, "document_corrupt"
    return doc, ""


def _identity_mismatch(rec: dict, given: dict) -> dict:
    return {
        "ok": False,
        "reason": "identity_mismatch",
        "existing": {"target_id": rec.get("target_id"),
                     "project_id": rec.get("project_id")},
        "given": dict(given),
    }


class ReceiptStore:
    """Durable acceptance receipts for one injected state directory.

    Never raises: every operation returns a result dict (``ok`` plus
    ``reason`` when refused). Identity (dedup_id + target_id + project_id)
    is IMMUTABLE per receipt: any operation naming a different identity for
    an existing dedup id is refused (``identity_mismatch``) and never
    overwrites. Writes serialize on the shared per-path lock, so two store
    instances over one directory are safe in-process; cross-process stays
    the server's documented single-drainer boundary (same as the outbox).
    """

    def __init__(self, state_dir):
        self._path = receipt_path_for(state_dir)
        self._lock = co._path_lock(self._path)

    @property
    def path(self) -> pathlib.Path:
        return self._path

    # --- admission-lifecycle operations --------------------------------------

    def record_intent(self, *, dedup_id, target_id, project_id="",
                      child_id="", turn_seq="", finished_at="") -> dict:
        """Mark 'transport call initiated' durably BEFORE calling deliver_fn.

        Idempotent: re-intending the same identity while pending bumps
        ``attempts``; a re-intent over a ``rejected`` record starts the safe
        retry as a fresh pending attempt. accepted / ambiguous / dropped
        refuse it (reconcile-only).
        """
        return self._record(STATE_PENDING_INTENT, dedup_id=dedup_id,
                            target_id=target_id, project_id=project_id,
                            child_id=child_id, turn_seq=turn_seq,
                            finished_at=finished_at)

    def begin_intent(self, *, dedup_id, target_id, project_id="",
                     child_id="", turn_seq="", finished_at="") -> dict:
        """ATOMIC SINGLE-WINNER intent permit - the ONLY authorization for
        the wired adapter to call the transport (``deliver_fn``).

        ``ok`` is True ONLY when THIS call made the new valid intent
        transition: an absent receipt (first attempt) or a proven
        ``rejected`` receipt (safe retry). An existing ``pending_intent``
        refuses (``already_pending_intent``): a separate lookup or a
        successful re-intent must NEVER authorize a second send, so a
        claim-TTL release or a hot/watcher re-entry cannot duplicate the
        wake. Every other refusal (terminal receipt, ambiguous, identity
        mismatch, persist fault, corrupt / unsupported document) is a HARD
        STOP: the wired adapter holds durably instead of sending.
        """
        return self._record(STATE_PENDING_INTENT, dedup_id=dedup_id,
                            target_id=target_id, project_id=project_id,
                            child_id=child_id, turn_seq=turn_seq,
                            finished_at=finished_at, permit_gate=True)

    def record_accepted(self, *, dedup_id, target_id, project_id="", proof="",
                        child_id="", turn_seq="", finished_at="") -> dict:
        """Persist the verified acceptance boundary. ``proof`` is REQUIRED
        non-empty: an acceptance without proof would be a fabricated
        receipt. Terminal except for explicit reconciliation."""
        if not _clean(proof):
            return {"ok": False, "reason": "proof_required"}
        return self._record(STATE_ACCEPTED, dedup_id=dedup_id,
                            target_id=target_id, project_id=project_id,
                            proof=proof, child_id=child_id, turn_seq=turn_seq,
                            finished_at=finished_at)

    def record_ambiguous(self, *, dedup_id, target_id, project_id="", reason="",
                         child_id="", turn_seq="", finished_at="") -> dict:
        """Unknown outcome: crash mid-call, an exception that cannot rule
        out side effects, or a transport that cannot prove acceptance.
        ``reason`` is REQUIRED (audit). Terminal except for explicit
        reconciliation: never retried, never dropped silently."""
        if not _clean(reason):
            return {"ok": False, "reason": "reason_required"}
        return self._record(STATE_AMBIGUOUS, dedup_id=dedup_id,
                            target_id=target_id, project_id=project_id,
                            reason=reason, child_id=child_id,
                            turn_seq=turn_seq, finished_at=finished_at)

    def record_rejected(self, *, dedup_id, target_id, project_id="", reason="",
                        child_id="", turn_seq="", finished_at="") -> dict:
        """A PROVEN pre-admission failure (the gate refused before any side
        effect): retry is safe. ``reason`` is REQUIRED (audit)."""
        if not _clean(reason):
            return {"ok": False, "reason": "reason_required"}
        return self._record(STATE_REJECTED, dedup_id=dedup_id,
                            target_id=target_id, project_id=project_id,
                            reason=reason, child_id=child_id,
                            turn_seq=turn_seq, finished_at=finished_at)

    # --- read path ------------------------------------------------------------

    def lookup(self, dedup_id, *, target_id=None, project_id=None) -> dict:
        """The stored receipt for ``dedup_id``, or an explicit not-found.

        ``identity_match`` is True/False when the caller supplied the
        expected target/project, None when not checked. On a corrupt or
        unreadable document the result is ``ok=False`` (NEVER reported as
        not-found: an absent receipt would mean "safe to send").
        """
        dedup = _clean(dedup_id)
        if not dedup:
            return {"ok": False, "found": False, "state": None,
                    "identity_match": None, "receipt": None,
                    "reason": "bad_identity"}
        try:
            with self._lock:
                doc, err = _load_document(self._path)
                if err:
                    return {"ok": False, "found": False, "state": None,
                            "identity_match": None, "receipt": None,
                            "reason": err}
                rec = doc["receipts"].get(dedup)
        except Exception as exc:  # never raises: fail closed
            return {"ok": False, "found": False, "state": None,
                    "identity_match": None, "receipt": None,
                    "reason": "persist_failed", "error": str(exc)[:200]}
        if rec is None:
            return {"ok": True, "found": False, "state": None,
                    "identity_match": None, "receipt": None}
        checks = []
        if target_id is not None:
            checks.append(_clean(target_id) == _clean(rec.get("target_id")))
        if project_id is not None:
            checks.append(_clean(project_id) == _clean(rec.get("project_id")))
        return {"ok": True, "found": True, "state": _clean(rec.get("state")),
                "identity_match": (all(checks) if checks else None),
                "receipt": rec}

    # --- explicit reconciliation ----------------------------------------------

    def reconcile(self, dedup_id, resolution, *, reason,
                  target_id=None, project_id=None) -> dict:
        """Explicit, audited resolution of a held receipt.

        Resolves ``pending_intent`` (crash mid-attempt), ``ambiguous`` and
        ``rejected`` records only; accepted / dropped are terminal.
        ``reason`` is REQUIRED and is kept as the audit proof text.
        Outcomes: ``confirm_accepted`` -> accepted, ``confirm_rejected`` ->
        rejected (retry safe), ``drop`` -> dropped (never delivered again,
        by explicit decision - never silently).
        """
        resolution = _clean(resolution)
        reason = _clean(reason)
        dedup = _clean(dedup_id)
        if resolution not in _RECONCILIATIONS:
            return {"ok": False, "reason": "bad_resolution"}
        if not reason:
            return {"ok": False, "reason": "bad_reason"}
        if not dedup:
            return {"ok": False, "reason": "bad_identity"}
        target_want = _clean(target_id)
        project_want = _clean(project_id)

        def decide(receipts, rec):
            if rec is None:
                return {"ok": False, "reason": "not_found", "dedup_id": dedup}
            given = {"target_id": target_want, "project_id": project_want}
            if target_want and _clean(rec.get("target_id")) != target_want:
                return _identity_mismatch(rec, given)
            if project_want and _clean(rec.get("project_id")) != project_want:
                return _identity_mismatch(rec, given)
            current = _clean(rec.get("state"))
            if current not in _RECONCILABLE:
                return {"ok": False, "reason": "not_reconcilable",
                        "state": current, "dedup_id": dedup}
            now = co._now_iso()
            if resolution == RECONCILE_DROP:
                new_state, proof = STATE_DROPPED, rec.get("proof", "")
            elif resolution == RECONCILE_CONFIRM_ACCEPTED:
                new_state, proof = STATE_ACCEPTED, "reconcile:" + reason
            else:
                new_state, proof = STATE_REJECTED, rec.get("proof", "")
            rec["state"] = new_state
            rec["proof"] = proof
            rec["reason"] = reason
            rec["updated_at"] = now
            history = list(rec.get("history") or [])
            history.append({"state": new_state, "at": now,
                            "reason": "%s: %s" % (resolution, reason)})
            rec["history"] = history[-_HISTORY_CAP:]
            return {"ok": True, "changed": True, "state": new_state,
                    "dedup_id": dedup, "resolution": resolution}

        return self._mutate(dedup, decide)

    def holds(self) -> dict:
        """Receipt-side durable holds for operator visibility: the wired
        ``audit_view`` exposes them (and a future wp-d62 UI reads the same
        shape - no UI in this slice). ``pending_intent`` (crash mid-attempt)
        and ``ambiguous`` (unknown outcome) are holds; ``rejected`` is
        retry-safe and ``accepted``/``dropped`` are resolved, so they are
        not listed. Never raises: a corrupt / unsupported document is
        reported as ``error`` with an empty list, never as "no holds".
        """
        try:
            with self._lock:
                doc, err = _load_document(self._path)
                if err:
                    return {"ok": False, "holds": [], "error": err}
                receipts = doc["receipts"]
        except Exception as exc:
            return {"ok": False, "holds": [], "error": "persist_failed",
                    "detail": str(exc)[:200]}
        holds = []
        for dedup_id, rec in sorted(receipts.items()):
            state = _clean(rec.get("state")) if isinstance(rec, dict) else ""
            if state in (STATE_PENDING_INTENT, STATE_AMBIGUOUS):
                holds.append({
                    "dedup_id": dedup_id,
                    "state": state,
                    "target_id": _clean(rec.get("target_id")),
                    "project_id": _clean(rec.get("project_id")),
                    "reason": _clean(rec.get("reason")),
                    "updated_at": _clean(rec.get("updated_at")),
                })
        return {"ok": True, "holds": holds}

    # --- internals --------------------------------------------------------------

    def _record(self, new_state, *, dedup_id, target_id, project_id,
                proof="", reason="", child_id="", turn_seq="", finished_at="",
                permit_gate=False):
        dedup = _clean(dedup_id)
        target = _clean(target_id)
        project = _clean(project_id)
        if not dedup or not target:
            return {"ok": False, "reason": "bad_identity"}
        audit = {k: v for k, v in (
            ("child_id", _clean(child_id)),
            ("turn_seq", _clean(turn_seq)),
            ("finished_at", _clean(finished_at)),
        ) if v}

        def decide(receipts, rec):
            return self._apply(receipts, rec, dedup_id=dedup, target_id=target,
                               project_id=project, new_state=new_state,
                               proof=_clean(proof), reason=_clean(reason),
                               audit=audit, permit_gate=permit_gate)

        return self._mutate(dedup, decide)

    def _mutate(self, dedup_id, decide) -> dict:
        """Serialized read-modify-write; ``decide(receipts, rec_or_None)``
        returns the result. The document is written ONLY when the result is
        ok AND changed - a refused transition never touches the file, and a
        corrupt document is never overwritten."""
        try:
            with self._lock:
                doc, err = _load_document(self._path)
                if err:
                    return {"ok": False, "reason": err}
                receipts = doc["receipts"]
                result = decide(receipts, receipts.get(dedup_id))
                if result.get("ok") and result.get("changed"):
                    doc["updated_at"] = co._now_iso()
                    co._atomic_write_json(self._path, doc)
                return result
        except Exception as exc:  # never raises: report the persist fault
            return {"ok": False, "reason": "persist_failed",
                    "error": str(exc)[:200]}

    def _apply(self, receipts, rec, *, dedup_id, target_id, project_id,
               new_state, proof, reason, audit, permit_gate=False) -> dict:
        now = co._now_iso()
        if rec is None:
            fresh = {
                "dedup_id": dedup_id,
                "target_id": target_id,
                "project_id": project_id,
                "state": new_state,
                "proof": proof,
                "reason": reason,
                "attempts": 1 if new_state == STATE_PENDING_INTENT else 0,
                "created_at": now,
                "updated_at": now,
                "history": [{"state": new_state, "at": now, "reason": reason}],
            }
            fresh.update(audit)
            receipts[dedup_id] = fresh
            return {"ok": True, "changed": True, "state": new_state,
                    "dedup_id": dedup_id, "attempts": fresh["attempts"]}
        given = {"target_id": target_id, "project_id": project_id}
        if (_clean(rec.get("target_id")) != target_id
                or _clean(rec.get("project_id")) != project_id):
            # Same dedup id, different immutable identity: refuse, never
            # overwrite. The outbox dedup id is stable per (child, turn,
            # finished_at); a second validated target under it is a
            # contradiction the operator must reconcile.
            return _identity_mismatch(rec, given)
        current = _clean(rec.get("state"))
        if permit_gate and current == STATE_PENDING_INTENT:
            # Atomic single-winner permit: an EXISTING pending intent means
            # another winner already holds the only send authorization. A
            # successful re-intent (or a separate lookup) must NEVER
            # authorize a second send - refuse without touching the record.
            return {"ok": False, "reason": "already_pending_intent",
                    "state": current, "dedup_id": dedup_id}
        if current == STATE_PENDING_INTENT and new_state == STATE_PENDING_INTENT:
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            rec["updated_at"] = now
            return {"ok": True, "changed": True, "state": current,
                    "dedup_id": dedup_id, "attempts": rec["attempts"]}
        if current == new_state:
            # Idempotent re-record of the same terminal state: no-op, the
            # stored receipt is kept exactly as first written.
            return {"ok": True, "changed": False, "state": current,
                    "dedup_id": dedup_id}
        if new_state not in _LEGAL_TRANSITIONS.get(current, frozenset()):
            if current == STATE_AMBIGUOUS:
                refusal = "ambiguous_requires_reconcile"
            elif current in (STATE_ACCEPTED, STATE_DROPPED):
                refusal = "terminal_receipt"
            else:
                refusal = "illegal_transition"
            return {"ok": False, "reason": refusal, "state": current,
                    "dedup_id": dedup_id}
        if new_state == STATE_PENDING_INTENT:
            # A fresh safe retry after a proven rejection: count the attempt.
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["state"] = new_state
        rec["proof"] = proof or rec.get("proof", "")
        rec["reason"] = reason
        rec["updated_at"] = now
        history = list(rec.get("history") or [])
        history.append({"state": new_state, "at": now, "reason": reason})
        rec["history"] = history[-_HISTORY_CAP:]
        for key, val in audit.items():
            if not rec.get(key):
                rec[key] = val
        return {"ok": True, "changed": True, "state": new_state,
                "dedup_id": dedup_id,
                "attempts": int(rec.get("attempts") or 0)}


def replay_decision(store, dedup_id, *, target_id, project_id="") -> dict:
    """The hermetic integration contract: what may the adapter do on replay?

    Returns ``{"action": "send" | "suppress" | "hold", "state", "reason",
    "identity_match", "dedup_id", "target_id", "project_id"}``.

    send     - no receipt, or a PROVEN pre-admission rejection: safe retry.
    suppress - an accepted receipt (never re-send; a later wired slice acks
               the record citing it) or an explicit reconciliation drop.
    hold     - ambiguous / pending_intent (crash mid-attempt) / identity
               mismatch / unreadable document: durable hold + audit,
               explicit reconciliation only.

    Fail closed everywhere: this function never returns ``send`` without a
    proven-safe receipt state and never fabricates an acceptance.
    """
    dedup = _clean(dedup_id)
    target = _clean(target_id)
    project = _clean(project_id)
    base = {"dedup_id": dedup, "target_id": target, "project_id": project,
            "state": None, "identity_match": None}
    if not dedup or not target:
        return dict(base, action=ACTION_HOLD, reason="bad_identity")
    try:
        lk = store.lookup(dedup, target_id=target, project_id=project)
    except Exception as exc:  # defensive: lookup is never-raise by contract
        return dict(base, action=ACTION_HOLD, reason="lookup_failed",
                    error=str(exc)[:200])
    if not lk.get("ok"):
        return dict(base, action=ACTION_HOLD,
                    reason=_clean(lk.get("reason")) or "lookup_failed")
    if not lk.get("found"):
        return dict(base, action=ACTION_SEND, reason="no_receipt")
    if lk.get("identity_match") is False:
        return dict(base, action=ACTION_HOLD, reason="identity_mismatch",
                    state=lk.get("state"))
    state = lk.get("state")
    out = dict(base, state=state, identity_match=lk.get("identity_match"))
    if state == STATE_ACCEPTED:
        return dict(out, action=ACTION_SUPPRESS, reason="accepted_receipt")
    if state == STATE_DROPPED:
        return dict(out, action=ACTION_SUPPRESS,
                    reason="dropped_by_reconciliation")
    if state == STATE_REJECTED:
        return dict(out, action=ACTION_SEND, reason="rejected_retry_safe")
    if state == STATE_AMBIGUOUS:
        return dict(out, action=ACTION_HOLD,
                    reason="ambiguous_reconciliation_required")
    if state == STATE_PENDING_INTENT:
        return dict(out, action=ACTION_HOLD, reason="pending_intent_hold")
    return dict(out, action=ACTION_HOLD, reason="unknown_receipt_state")