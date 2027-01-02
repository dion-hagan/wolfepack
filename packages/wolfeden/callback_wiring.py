"""wp-bl9.6 M3b: durable child-completion wiring for the callback outbox (adapter).

This module is the thin, dependency-injected adapter between the server's
child-done hooks (``_maybe_notify_parent_on_child_done`` and
``_scan_child_completions_and_drain_once``) and the frozen ``callback_outbox``
component. It exists so ``server.py`` stays inside the Monolith Freeze budget:
every rule below lives here and server.py contributes only small hook calls.

Wiring contract (mirrors the component module docstring):

* **Enqueue before stamp.** ``enqueue_child_done`` persists the finished
  child turn durably BEFORE the caller writes the notified-metadata stamp;
  a persist failure is reported (``reason == "persist_failed"``) and never
  raised, so the caller must not stamp. A crash between the two writes
  re-runs the enqueue: the stable dedup id (child + turn + finished_at)
  makes the second enqueue a safe ``duplicate`` - exactly one deliverable
  record either way.
* **Raw parent reference.** The child dict carries the RAW authoritative
  ``parent_id`` / ``parent_session_id`` from the child's stored metadata;
  rotation / successor routing belongs to the seat machinery inside the
  component, never to a pre-resolution here (a drained root must not be
  lost before the resolver sees it).
* **One delivery path, no dual delivery.** Child-done callbacks are
  delivered ONLY from the outbox (hot attempt at enqueue time + watcher
  replay), never from the legacy in-memory parent-wake queue, which keeps
  serving the non-child callback sources.
* **Drain protocol.** ONE active drainer per path (per-path lock). Per
  scope (bare first, then every project record): a FRESH own record+snapshot
  -> ``retry_pending`` -> ``claim(target, evidence=<the SAME fresh
  evidence>)`` immediately before send -> delivery-time rechecks ->
  ``ack`` on confirmed acceptance ONLY. Failed / busy / denied deliveries
  stay durable for safe retry (orphan TTL reclaim); nothing is dropped and
  nothing cross-project is ever delivered.
* **Delivery-time rechecks.** Before send the LIVE child meta is re-read:
  an UNVERIFIABLE meta (missing / corrupt / no finder) fails closed - the
  record stays durable for retry - and a current opt-out or a
  callback-loop guard disqualifies delivery. With a fresh
  ``sessions_provider`` injected, every claimed record is re-routed
  against a FRESH authority snapshot immediately before send: a changed
  target identity or a non-deliverable fresh decision holds (durable,
  audited) instead of sending, so ``deliver_fn``'s internal auto-rotation
  redirect can never escape the validated successor / project.
  ``deliver_fn`` is the server's existing delivery routing gate
  (authorization, archived/rotated re-resolution, busy, routing policy,
  paid-fallback confirmation) and is preserved unchanged.
* **Durable acceptance receipts (wp-bl9.7).** The transport admission is
  NOT atomic - the gate returns True only AFTER initiating a fire-and-forget
  side effect - so the receipt store (``callback_receipt``, same injected
  state_dir) is the durable proof around every send. A NEW valid
  ``begin_intent`` permit (atomic single-winner under the shared per-path
  lock) is the ONLY authorization to call ``deliver_fn``: an existing
  pending intent, an ambiguous/terminal receipt or an identity mismatch
  holds durably instead. A proven refusal (``deliver_fn`` False - every
  current False branch is pre-admission - or the busy-race RuntimeError)
  writes ``rejected`` (safe retry). Verified acceptance writes ``accepted``
  BEFORE the outbox ack, so a crash in that window replays as
  suppress-and-ack of the valid claim, never a duplicate wake. An
  exception that cannot rule out side effects, or a receipt persist failure
  after a possible side effect, holds (ambiguous / unproven) - never a
  blind retry. Unknown outcomes are resolved ONLY by explicit audited
  ``reconcile`` against the receipt's ORIGINAL identity (a cutover never
  overrides it); valid work is never auto-dropped. Delivery stays
  stable-dedup keyed by the outbox ``dedup_id`` (child + turn + finished_at)
  plus the claim receipt; the receipts suppress known duplicates and hold
  unknowns, but the adapter NEVER claims exactly-once - the transport
  boundary itself remains non-atomic.
* **Visibility / audit.** Held / released / inert-discarded records and
  every delivery outcome are returned in the hot/drain summaries
  (``discarded_records`` carries the component's inert-drop audit); failed
  deliveries to a harness parent surface the block reason on the parent
  meta + a ``callback_blocked`` system event (parity with the legacy
  memory-queue drain; the S1 guard dedups a repeated identical child+reason
  block event in a bounded tail scan, the meta stamp still refreshing).
  ``audit_view`` exposes the live undelivered set and the receipt-side
  durable holds.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import threading
from typing import Callable, Optional

import callback_outbox as co
import callback_receipt as cr

__all__ = [
    "OUTBOX_FILENAME",
    "WIRING_CLAIM_TTL_SECONDS",
    "audit_view",
    "attempt_hot_delivery",
    "drain_child_callbacks",
    "enqueue_child_done",
    "outbox_path_for",
]

OUTBOX_FILENAME = "callback-outbox.json"

# Orphan-claim TTL for wired stores: shorter than the component default
# (300s) because the wiring's own failed / busy-race deliveries leave a live
# claim until the next replay reclaims it; a transient failure should retry
# within tens of seconds, not minutes. A drainer that is genuinely mid-send
# never approaches this window (local transport hand-off is sub-second).
WIRING_CLAIM_TTL_SECONDS = 30.0

CLAIMED_BY_HOT = "child-done-hot"
CLAIMED_BY_WATCHER = "child-completion-watcher"

DELIVER_DECISIONS = frozenset({
    co.DECISION_DELIVER_ORIGINAL,
    co.DECISION_DELIVER_LEAF,
    co.DECISION_DELIVER_SUCCESSOR,
})

_DRAIN_LOCKS: dict = {}
_DRAIN_LOCKS_META = threading.Lock()


def _clean(val) -> str:
    return str(val).strip() if val is not None else ""


def _stopping(stop_check: Optional[Callable[[], bool]]) -> bool:
    if stop_check is None:
        return False
    try:
        return bool(stop_check())
    except Exception:
        return False


def _empty_summary(scopes_count: int = 0) -> dict:
    return {"scopes": scopes_count, "released": 0, "routed": 0, "deferred": 0,
            "held": 0, "changed": 0, "discarded": 0, "discarded_records": [],
            "targets": 0, "delivered": 0, "acked": 0, "delivery_audit": []}


def _has_pending_records(path: pathlib.Path, store: co.CallbackOutbox) -> bool:
    """True when the outbox file exists and holds at least one pending/delivering record."""
    if not path.is_file():
        return False
    return bool(store.pending())


def _now_iso_z() -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)


def outbox_path_for(state_dir) -> pathlib.Path:
    """The single injected outbox document under the server-owned state dir."""
    if not _clean(state_dir):
        raise ValueError("callback_wiring requires an explicit state_dir (no live default)")
    return pathlib.Path(str(state_dir)) / OUTBOX_FILENAME


def _drain_lock(path: pathlib.Path) -> threading.Lock:
    key = str(pathlib.Path(str(path)).resolve())
    with _DRAIN_LOCKS_META:
        lock = _DRAIN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DRAIN_LOCKS[key] = lock
        return lock


def _store(state_dir, claim_ttl=None) -> co.CallbackOutbox:
    ttl = WIRING_CLAIM_TTL_SECONDS if claim_ttl is None else claim_ttl
    return co.CallbackOutbox(outbox_path_for(state_dir), claim_ttl_seconds=ttl)


def _project_record(project_provider: Optional[Callable], project_id) -> Optional[dict]:
    """The authoritative project record for a child declaration (fail-closed None)."""
    pid = _clean(project_id)
    if not pid or project_provider is None:
        return None
    try:
        state = project_provider()
    except Exception:
        return None
    projects = state.get("projects") if isinstance(state, dict) else None
    for rec in projects or ():
        if isinstance(rec, dict) and _clean(rec.get("id")) == pid:
            return rec
    return None


def _project_list(project_provider: Optional[Callable]) -> list:
    if project_provider is None:
        return []
    try:
        state = project_provider()
    except Exception:
        return []
    projects = state.get("projects") if isinstance(state, dict) else None
    return [p for p in (projects or ()) if isinstance(p, dict)]


def _sessions_snapshot(sessions_provider: Optional[Callable]):
    """One fresh session snapshot for a scope (None -> evidence-unavailable holds)."""
    if sessions_provider is None:
        return None
    try:
        return sessions_provider()
    except Exception:
        return None


def _run_id_from_child_id(child_id) -> str:
    cid = _clean(child_id)
    return cid.split(":", 1)[1] if cid.startswith("harness:") else cid


def _read_live_child_meta(meta_finder: Optional[Callable], child_id):
    """Fresh live child meta for the delivery-time rechecks.

    Returns ``(meta, ok)``. ``ok`` is False whenever the live meta is
    UNVERIFIABLE - no finder, missing file, unreadable, corrupt JSON or
    non-dict - and the caller must then fail closed (durable hold + retry
    with audit), never deliver against stale or absent evidence. A verified
    meta of ANY turn is accepted: the rechecks judge the CURRENT opt-out and
    loop provenance only, so a legitimate late earlier-turn completion is
    never suppressed because the child already moved to its next turn.
    """
    if meta_finder is None:
        return {}, False
    try:
        meta_path, _ = meta_finder(_run_id_from_child_id(child_id))
        raw = json.loads(pathlib.Path(meta_path).read_text(encoding="utf-8"))
    except Exception:
        return {}, False
    if not isinstance(raw, dict):
        return {}, False
    return raw, True


# S1 spam guard: a bounded tail scan for event dedup, so a delivery that
# retries the SAME reason on the SAME child (claim TTL releases a failed
# delivery, replay re-attempts, the gate refuses identically) does not
# append an unbounded wall of duplicate ``callback_blocked`` lines. The
# parent-meta stamp (last_callback_blocked_*) still refreshes per refusal.
_BLOCKED_EVENT_SCAN_BYTES = 131072


def _duplicate_block_event(events_path, child_id, reason) -> bool:
    """True when the recent event tail already carries a callback_blocked
    line for the SAME child + reason. Bounded read (last 128 KiB, partial
    first line dropped); never raises - an unreadable tail appends (the old
    behaviour) rather than suppressing a visible block."""
    want_child = _clean(child_id)
    want_reason = _clean(reason)[:300]
    try:
        path = pathlib.Path(events_path)
        size = path.stat().st_size
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            if size > _BLOCKED_EVENT_SCAN_BYTES:
                fh.seek(size - _BLOCKED_EVENT_SCAN_BYTES)
                fh.readline()  # drop the partial line at the seek boundary
            for line in fh:
                if '"callback_blocked"' not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if (ev.get("subtype") == "callback_blocked"
                        and _clean(ev.get("child_id")) == want_child
                        and _clean(ev.get("reason")) == want_reason):
                    return True
    except Exception:
        return False
    return False


def _surface_blocked(meta_finder, meta_updater, target_id, rec, reason) -> None:
    """Parity with the legacy memory-queue drain: a failed delivery to a
    harness parent surfaces the block reason on the parent meta + a visible
    ``callback_blocked`` system event, so an operator immediately sees why a
    child completion was not delivered. Never raises; never surfaces for
    transient (busy-race) failures - those stay quietly durable for retry.
    S1 guard: a duplicate event (same child + same reason already present
    in the bounded tail) does not append again - the meta stamp still
    refreshes."""
    if meta_finder is None or meta_updater is None:
        return
    pid = _clean(target_id)
    if not pid.startswith("harness:"):
        return
    parent_key = pid.split(":", 1)[1]
    now_iso = _now_iso_z()
    try:
        p_meta_path, p_events_path = meta_finder(parent_key)
        if pathlib.Path(p_meta_path).is_file():
            meta_updater(pathlib.Path(p_meta_path), {
                "last_callback_blocked_reason": reason[:300],
                "last_callback_blocked_at": now_iso,
                "last_callback_blocked_child": _clean(rec.get("child_id")),
            }, run_id=parent_key)
        if (pathlib.Path(p_events_path).parent.is_dir()
                and not _duplicate_block_event(
                    p_events_path, _clean(rec.get("child_id")), reason)):
            ev_line = json.dumps(
                {
                    "type": "harness_system",
                    "subtype": "callback_blocked",
                    "timestamp": now_iso,
                    "child_id": _clean(rec.get("child_id")),
                    "sender": _clean(rec.get("sender")) or "beta_callback",
                    "reason": reason[:300],
                    "text": "[Callback delivery blocked] %s" % reason[:300],
                },
                ensure_ascii=False,
            )
            with pathlib.Path(p_events_path).open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(ev_line + "\n")
    except Exception:
        pass


def _note_receipt_persist(entry, res) -> None:
    """Audit a receipt write that FAILED. The durable hold stays truthful:
    the pending intent survives the failed write, so the replay decision
    holds (never a blind resend) while the operator investigates."""
    if isinstance(res, dict) and not res.get("ok"):
        entry["receipt_persist"] = _clean(res.get("reason")) or "refused"


def _deliver_target(store, target_id, *, project, sessions, is_busy, deliver_fn,
                    meta_finder, meta_updater, claimed_by, sessions_provider=None,
                    max_records=None, receipt_store=None, stop_check=None,
                    strict_scope=False, known_project_ids=None):
    """Claim -> delivery-time rechecks -> receipt gate -> deliver -> ack on
    acceptance ONLY.

    Returns ``(delivered_count, acked_count, audit_list)``. A claimed record
    is NEVER acked without confirmed acceptance from ``deliver_fn``; a
    failure leaves the record durable (the orphan TTL reclaims it for a safe
    retry). ``deliver_fn`` raising RuntimeError is the busy race (the
    transport raises when the target turned busy between claim and send):
    transient - the record stays durable with no blocked-surface write.
    wp-bl9.7: the receipt store gates every send (see the module docstring's
    receipt bullet). Default: derived from the outbox document's own
    state_dir - the SAME explicit directory the hot/watcher drains use, one
    active drainer per path. An unavailable receipt store is a hard stop:
    records hold, nothing sends.
    """
    audit: list = []
    if deliver_fn is None:
        return 0, 0, [{"outcome": "no_deliver_fn", "target_id": target_id}]
    try:
        rstore = (receipt_store if receipt_store is not None
                  else cr.ReceiptStore(store.path.parent))
    except Exception:
        rstore = None
    claimed = store.claim(target_id, claimed_by=claimed_by, max_records=max_records,
                          project=project, sessions=sessions, is_busy=is_busy,
                          strict_scope=strict_scope, known_project_ids=known_project_ids)
    # Identity safety: claim() re-routed with the SCOPE evidence; between
    # claim and send the target identity can move (rotation, archival, seat
    # cutover) and ``deliver_fn``'s internal auto-rotation redirect must not
    # silently escape the validated successor / project. When a fresh
    # authority is injected, every claimed record is re-routed against a FRESH
    # snapshot immediately before send; a changed identity or an unsafe target
    # holds (durable, audited) instead of sending.
    if _stopping(stop_check):
        return 0, 0, audit
    fresh = _sessions_snapshot(sessions_provider) if sessions_provider is not None else sessions
    delivered = acked = 0
    for rec in claimed:
        if _stopping(stop_check):
            break
        entry = {"dedup_id": rec.get("dedup_id", ""), "child_id": rec.get("child_id", ""),
                 "turn_seq": rec.get("turn_seq", ""), "target_id": target_id}
        # Delivery-time rechecks against the LIVE child meta: the durable
        # record was built at finish time; the current opt-out and the
        # callback-loop guard are re-verified now, before any send. An
        # UNVERIFIABLE live meta (missing / corrupt / no finder) fails closed:
        # the record stays durable for retry instead of delivering blind.
        live, ok_meta = _read_live_child_meta(meta_finder, rec.get("child_id"))
        if not ok_meta:
            entry["outcome"] = "held_meta_unavailable"
            audit.append(entry)
            continue
        if live.get("notify_parent_on_done") is False:
            entry["outcome"] = "skipped_opt_out"
            audit.append(entry)
            continue
        if (str(live.get("last_turn_sender") or "").strip().lower() == "beta_callback"
                or live.get("triggered_by_callback") is True):
            entry["outcome"] = "skipped_loop_guard"
            audit.append(entry)
            continue
        if sessions_provider is not None:
            # Re-route against the FRESH authority immediately before the
            # actual send: the decision must still be deliverable AND the
            # target must still match - otherwise hold (durable) and never
            # send from a stale validated target. ``_reconstructed_child`` is
            # the component's faithful replay reconstruction (the immutable
            # project declaration is restored, never invented).
            fresh_route = co.route_child_callback(
                project, fresh, co._reconstructed_child(rec), is_busy=is_busy)
            fresh_decision = _clean(fresh_route.get("decision"))
            fresh_target = _clean(fresh_route.get("target_id"))
            if fresh_decision not in DELIVER_DECISIONS or fresh_target != _clean(target_id):
                entry["outcome"] = ("deferred_fresh" if fresh_decision == co.DECISION_DEFER
                                    else "held_identity_changed")
                entry["fresh_decision"] = fresh_decision
                entry["fresh_target"] = fresh_target
                audit.append(entry)
                continue
        # wp-bl9.7 receipt gate: the durable acceptance lifecycle decides
        # BEFORE any send. ``begin_intent`` is the atomic single-winner
        # permit - only its NEW valid intent transition authorizes a send;
        # an existing pending intent, an ambiguous/terminal receipt or an
        # identity mismatch holds durably instead. A proven refusal
        # (``deliver_fn`` False - every current False branch is a pre-
        # admission refusal - or the busy-race RuntimeError) writes
        # ``rejected`` (safe retry). Verified acceptance writes ``accepted``
        # BEFORE the outbox ack, so a crash in that window replays as
        # suppress-and-ack of the valid claim, never a duplicate wake. An
        # exception that cannot rule out side effects, or a receipt persist
        # failure after a possible side effect, holds - never a blind retry.
        if rstore is None:
            entry["outcome"] = "held_receipt"
            entry["receipt_reason"] = "receipt_store_unavailable"
            audit.append(entry)
            continue
        dedup_id = _clean(rec.get("dedup_id"))
        receipt_project = _clean(rec.get("project_id"))
        audit_meta = {"child_id": rec.get("child_id", ""),
                      "turn_seq": rec.get("turn_seq", ""),
                      "finished_at": rec.get("finished_at", "")}
        dec = cr.replay_decision(rstore, dedup_id, target_id=target_id,
                                 project_id=receipt_project)
        action = _clean(dec.get("action"))
        if action == cr.ACTION_SUPPRESS:
            # The transport already accepted this exact immutable identity
            # (or the operator explicitly dropped it): never wake again.
            # Ack the valid claim citing the durable receipt.
            ackres = store.ack(dedup_id, claim_token=rec.get("claim_token") or "")
            entry["outcome"] = ("suppressed_accepted_receipt"
                                if _clean(dec.get("state")) == cr.STATE_ACCEPTED
                                else "suppressed_receipt_dropped")
            entry["acked"] = bool(ackres.get("ok"))
            if ackres.get("ok"):
                acked += 1
            audit.append(entry)
            continue
        if action != cr.ACTION_SEND:
            # pending_intent (crash mid-attempt), ambiguous, corrupt /
            # unsupported document, identity mismatch: durable hold.
            entry["outcome"] = "held_receipt"
            entry["receipt_reason"] = _clean(dec.get("reason")) or "unknown"
            entry["receipt_state"] = _clean(dec.get("state"))
            audit.append(entry)
            continue
        if _stopping(stop_check):
            break
        begin = rstore.begin_intent(dedup_id=dedup_id, target_id=target_id,
                                    project_id=receipt_project, **audit_meta)
        if not begin.get("ok"):
            # Single-winner race loser (already_pending_intent), terminal /
            # ambiguous receipt, identity mismatch or a persist fault: hard
            # stop BEFORE deliver_fn.
            entry["outcome"] = "held_receipt"
            entry["receipt_reason"] = ("begin:"
                                       + (_clean(begin.get("reason")) or "refused"))
            audit.append(entry)
            continue
        ok = False
        err = ""
        transient = ""
        try:
            ok, err = deliver_fn(target_id, rec.get("message") or "",
                                 sender=rec.get("sender") or "beta_callback")
            ok = bool(ok)
            err = _clean(err)
        except RuntimeError as exc:
            # The busy race: the transport refuses BEFORE any side effect
            # (the warm pool raises under its lock) - a PROVEN pre-admission
            # rejection, so the receipt says rejected (safe retry), never
            # ambiguous.
            transient = "runtime_error: %s" % exc
            _note_receipt_persist(
                entry, rstore.record_rejected(
                    dedup_id=dedup_id, target_id=target_id, project_id=receipt_project,
                    reason=("busy_race: %s" % exc)[:300], **audit_meta))
        except Exception as exc:
            # Side effects are NOT ruled out: an unknown outcome holds
            # ambiguously for explicit reconciliation - never a blind retry.
            transient = "error: %s: %s" % (type(exc).__name__, exc)
            _note_receipt_persist(
                entry, rstore.record_ambiguous(
                    dedup_id=dedup_id, target_id=target_id, project_id=receipt_project,
                    reason=transient[:300], **audit_meta))
        if ok:
            # Verified acceptance: the durable receipt is written BEFORE the
            # outbox ack, so a crash in that window replays as
            # suppress-and-ack instead of a duplicate wake.
            accres = rstore.record_accepted(
                dedup_id=dedup_id, target_id=target_id, project_id=receipt_project,
                proof="gate_returned_true", **audit_meta)
            if not accres.get("ok"):
                # Possible side effect + the proof could not be persisted:
                # best-effort ambiguous, then HOLD - never ack without a
                # durable acceptance receipt.
                _note_receipt_persist(
                    entry, rstore.record_ambiguous(
                        dedup_id=dedup_id, target_id=target_id, project_id=receipt_project,
                        reason=("accepted_receipt_unproven: %s"
                                % _clean(accres.get("reason")))[:300], **audit_meta))
                entry["outcome"] = "held_receipt"
                entry["receipt_reason"] = ("accept_unproven:%s"
                                           % _clean(accres.get("reason")))
                audit.append(entry)
                continue
            ackres = store.ack(rec.get("dedup_id", ""), claim_token=rec.get("claim_token") or "")
            if ackres.get("ok"):
                delivered += 1
                acked += 1
                entry["outcome"] = "delivered"
            else:
                entry["outcome"] = "delivered_ack_rejected"
                entry["reason"] = str(ackres.get("reason") or "")
        else:
            if err:
                # A False outcome with a reason is a PROVEN pre-admission
                # refusal (no side effects): safe retry, audited.
                _note_receipt_persist(
                    entry, rstore.record_rejected(
                        dedup_id=dedup_id, target_id=target_id, project_id=receipt_project,
                        reason=err[:300], **audit_meta))
            entry["outcome"] = "failed"
            entry["reason"] = err or transient
            if err:
                _surface_blocked(meta_finder, meta_updater, target_id, rec, err)
            else:
                entry["transient"] = transient
        audit.append(entry)
    return delivered, acked, audit


def enqueue_child_done(child, *, state_dir, project_provider=None, sessions_provider=None,
                       is_busy=None, claim_ttl=None) -> dict:
    """Persist one finished child turn durably. NEVER raises.

    ``reason == "persist_failed"`` (with ``error``) means the document was
    NOT persisted: the caller must not write the notified-metadata stamp.
    ``reason == "duplicate"`` means an identical stable dedup id already
    exists - safe by construction: the first enqueue owns the record.
    The child dict must carry the RAW parent reference and the stored child
    ``project_id`` declaration (empty keeps the record truly bare).
    """
    try:
        store = _store(state_dir, claim_ttl)
        child_dict = child if isinstance(child, dict) else {}
        project = _project_record(project_provider, child_dict.get("project_id"))
        sessions = _sessions_snapshot(sessions_provider)
        return dict(store.enqueue(child_dict, project=project, sessions=sessions, is_busy=is_busy))
    except Exception as exc:
        return {"queued": False, "reason": "persist_failed",
                "error": "%s: %s" % (type(exc).__name__, exc), "dedup_id": ""}


def attempt_hot_delivery(*, state_dir, child, project_provider=None, sessions_provider=None,
                         is_busy=None, deliver_fn=None, meta_finder=None, meta_updater=None,
                         claim_ttl=None) -> dict:
    """Deliver one just-enqueued child callback synchronously (best effort).

    Claims with the SAME fresh evidence immediately before send and acks on
    confirmed acceptance ONLY. Anything else (busy, deferred, held, skipped
    recheck, failed delivery) stays durable for the watcher replay. Returns
    ``{"delivered", "queued", "dedup_id", "decision", "reason",
    "delivery_audit"}`` where ``queued`` counts this child's own undelivered
    records (compat with the legacy return shape).
    """
    child_dict = child if isinstance(child, dict) else {}
    did = co.callback_dedup_id(child_dict.get("child_id", ""), child_dict.get("turn_seq"),
                               child_dict.get("finished_at"))
    out = {"delivered": False, "queued": 0, "dedup_id": did, "decision": "", "reason": "",
           "delivery_audit": []}
    try:
        store = _store(state_dir, claim_ttl)
    except Exception as exc:
        out["reason"] = "persist_failed"
        out["detail"] = "%s: %s" % (type(exc).__name__, exc)
        return out
    rec = None
    for candidate in store.snapshot():
        if candidate.get("dedup_id") == did:
            rec = candidate
            break
    if rec is None:
        out["reason"] = "not_persisted"
        return out
    if rec.get("state") == co.STATE_ACKED:
        out["reason"] = "already_acked"
        return out
    decision = _clean(rec.get("decision"))
    out["decision"] = decision
    out["reason"] = _clean(rec.get("reason"))
    if rec.get("state") in (co.STATE_PENDING, co.STATE_DELIVERING):
        out["queued"] = 1
    if decision in DELIVER_DECISIONS and _clean(rec.get("target_id")) and deliver_fn is not None:
        project = _project_record(project_provider, child_dict.get("project_id"))
        sessions = _sessions_snapshot(sessions_provider)
        _delivered, _acked, audit = _deliver_target(
            store, _clean(rec.get("target_id")), project=project, sessions=sessions,
            is_busy=is_busy, deliver_fn=deliver_fn, meta_finder=meta_finder,
            meta_updater=meta_updater, claimed_by=CLAIMED_BY_HOT,
            sessions_provider=sessions_provider)
        out["delivery_audit"] = audit
        out["delivered"] = any(e.get("outcome") == "delivered" and e.get("dedup_id") == did
                               for e in audit)
    for candidate in store.snapshot():
        if candidate.get("dedup_id") == did:
            out["queued"] = (1 if candidate.get("state") in (co.STATE_PENDING, co.STATE_DELIVERING)
                             else 0)
            break
    return out


def drain_child_callbacks(*, state_dir, project_provider=None, sessions_provider=None,
                          is_busy=None, deliver_fn=None, meta_finder=None, meta_updater=None,
                          claimed_by=CLAIMED_BY_WATCHER, max_records_per_target=None,
                          claim_ttl=None, stop_check=None) -> dict:
    """Watcher replay: ONE active drainer per path.

    Per scope (bare first, then every project record): a FRESH own
    record+snapshot -> ``retry_pending`` (orphan reclaim + inert-hold drop +
    affinity re-route) -> deliver every pending deliverable target with
    ``claim(..., evidence=<the SAME fresh evidence>)`` immediately before
    send. Held / deferred / skipped records stay durable; nothing is dropped
    and nothing is acked without confirmed acceptance. Returns the audit
    summary (``discarded_records`` carries the inert-drop audit entries).
    """
    if _stopping(stop_check):
        stopped = _empty_summary(0)
        stopped["stopped"] = True
        return stopped
    path = outbox_path_for(state_dir)
    lock = _drain_lock(path)
    if not lock.acquire(blocking=False):
        return {"reason": "drain_in_progress"}
    try:
        summary = _empty_summary(0)
        if _stopping(stop_check):
            summary["stopped"] = True
            return summary
        store = _store(state_dir, claim_ttl)
        if not _has_pending_records(path, store):
            return summary
        projects = _project_list(project_provider)
        known_project_ids = frozenset(
            _clean(p.get("id")) for p in projects if _clean(p.get("id"))
        )
        scopes: list = [None] + projects
        summary["scopes"] = len(scopes)
        for proj in scopes:
            if _stopping(stop_check):
                summary["stopped"] = True
                return summary
            sessions = _sessions_snapshot(sessions_provider)
            if _stopping(stop_check):
                summary["stopped"] = True
                return summary
            # wp-4y0.80: multi-scope sweeps MUST route each declared child only
            # under its own matching project scope (or recordless when that
            # project no longer exists), never clobbering another project's
            # pending/deferred record with child_project_mismatch.
            rr = store.retry_pending(
                project=proj,
                sessions=sessions,
                is_busy=is_busy,
                strict_scope=True,
                known_project_ids=known_project_ids,
            )
            summary["released"] += int(rr.get("released") or 0)
            summary["routed"] += int(rr.get("routed") or 0)
            summary["deferred"] += int(rr.get("deferred") or 0)
            summary["held"] += int(rr.get("held") or 0)
            summary["changed"] += int(rr.get("changed") or 0)
            summary["discarded"] += int(rr.get("discarded") or 0)
            summary["discarded_records"].extend(rr.get("discarded_records") or [])
            tried = set()
            for rec in store.pending():
                if _stopping(stop_check):
                    summary["stopped"] = True
                    return summary
                if rec.get("state") != co.STATE_PENDING:
                    continue
                if _clean(rec.get("decision")) not in DELIVER_DECISIONS:
                    continue
                if not co._anchor_allows_reroute(
                    rec,
                    proj,
                    strict_scope=True,
                    known_project_ids=known_project_ids,
                ):
                    continue
                target = _clean(rec.get("target_id"))
                if not target or target in tried:
                    continue
                tried.add(target)
                summary["targets"] += 1
                delivered, acked, audit = _deliver_target(
                    store, target, project=proj, sessions=sessions, is_busy=is_busy,
                    deliver_fn=deliver_fn, meta_finder=meta_finder,
                    meta_updater=meta_updater, claimed_by=claimed_by,
                    sessions_provider=sessions_provider,
                    max_records=max_records_per_target,
                    stop_check=stop_check,
                    strict_scope=True,
                    known_project_ids=known_project_ids)
                summary["delivered"] += delivered
                summary["acked"] += acked
                summary["delivery_audit"].extend(audit)
        return summary
    finally:
        lock.release()


def audit_view(*, state_dir, claim_ttl=None) -> dict:
    """Visibility snapshot: stats + every undelivered record's audit fields
    (held / released / discarded visibility for operators and tests) + the
    receipt-side durable holds (wp-bl9.7, for the future wp-d62 UI - no UI
    in this slice). Never raises on the receipt side: a corrupt or
    unsupported receipt document surfaces as ``receipt_holds_error``."""
    store = _store(state_dir, claim_ttl)
    undelivered = []
    for rec in store.pending():
        undelivered.append({k: rec.get(k, "") for k in
                            ("dedup_id", "child_id", "turn_seq", "state", "decision",
                             "reason", "original_parent_id", "target_id", "project_id",
                             "child_project_id", "anchor_project_id", "attempts",
                             "finished_at", "created_at", "updated_at", "message",
                             "sender")})
    receipt_holds: list = []
    receipt_error = ""
    try:
        rh = cr.ReceiptStore(state_dir).holds()
        receipt_holds = rh.get("holds") or []
        receipt_error = _clean(rh.get("error"))
    except Exception:
        receipt_error = "receipt_store_unavailable"
    out = {"path": str(store.path), "stats": store.stats(),
           "undelivered": undelivered, "receipt_holds": receipt_holds}
    if receipt_error:
        out["receipt_holds_error"] = receipt_error
    return out