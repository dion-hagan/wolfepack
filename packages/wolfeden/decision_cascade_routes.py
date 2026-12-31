#!/usr/bin/env python3
"""wp-36c.8 Milestone 3: HTTP route wiring for the durable CEO decision cascade.

Three extracted routes (Monolith Freeze: ``server.py`` keeps only thin
delegations to the two entry points below):

* ``GET  /api/decisions/audit``
      Human owner or Den Lead seat sees every pending decision (aggregate den
      scope, optional project/status/scope/urgency filters); a project-scoped
      Alpha/Beta sees strictly its own project's rows and a mismatched
      ``project_id`` query is refused ``cross_project_denied``; Pups/Workers/
      Reviewers are refused ``pup_forbidden``; any other unscoped agent fails
      closed.
* ``POST /api/decisions/escalate``
      Human owner, Den Lead seat or Project Lead Alpha escalates one durable
      decision to the ``#den`` bridge inbox: either an existing
      ``commitment_id`` or full creation fields (routed through
      ``decision_cascade.dedup_or_record_decision``). The escalation memo is
      appended once; a retry without ``force`` returns the stored
      ``escalation_bridge_id`` with ``already_escalated: true`` and never
      double-spams #den. Routine or already-resolved records fail closed 400.
      An emission stating an explicit Tier-3 claim (``tier`` /
      ``human_only`` / ``requires_human_approval``) is recorded with the
      durable ``meta.tier3`` marker (wp-06a.94).
* ``POST /api/decisions/<commitment_id>/reconcile``
      Strictly the Human owner or Den Lead seat records the CEO's exact-ID
      answer (``answer_text``, optional ``chosen_option``) via
      ``decision_cascade.reconcile_ceo_decision_answer``. The durable ledger
      resolution is authoritative; a best-effort relay into the owner's live
      leaf thread never rolls it back (``relay_delivered`` reports the attempt).
      A replay of an already-resolved decision wakes nothing. An automated
      attempt (``auto_selected`` / ``action_card_auto`` / ``source=="auto"``)
      on a Tier-3 card is refused 403 ``tier3_autopick_forbidden`` -- even
      while Auto Decision-Card Mode is globally enabled (wp-06a.94).

Auth: every route calls ``handler._require_valid_caller()`` (401 for an
invalid bearer token) and then refuses any unauthenticated caller with 401.
POST mutations additionally refuse while ``srv.DEMO_MODE`` is on (403
``demo_mode``), matching the ``task_ledger`` route-handler convention. The
acting identity for reconciliation is derived strictly from the authenticated
caller; a payload-supplied ``actor`` is never trusted.

This module never imports ``server``; it only reads the server module (passed
in as ``srv``) for ``DEMO_MODE`` and the optional
``_deliver_bridge_message_to_thread`` helper.
"""
from __future__ import annotations

import urllib.parse
from typing import Any

import bridge as _bridge
import decision_cascade as _cascade
import task_ledger as _ledger

# Bounds mirroring the bridge module's own memo caps so a long title or option
# list can never raise inside the route: the subject and body are clipped.
_SUBJECT_MAX = 120
_BODY_MAX = 4000

_VALID_BRIDGE_PRIORITIES = frozenset(_bridge.VALID_PRIORITIES)

# Tiers that may not read the decision audit at all (same list the
# task_ledger card handlers use).
_LOW_TIERS = ("pup", "worker", "reviewer")

# wp-06a.94: the exact structured refusal for any automated attempt to
# auto-pick or auto-resolve a Tier-3 card. The card stays open for the
# human CEO; this code is the API contract (guide/glossary/faq/skills mirror
# it verbatim).
TIER3_AUTO_PICK_FORBIDDEN_CODE = "tier3_autopick_forbidden"
TIER3_AUTO_PICK_FORBIDDEN_ERROR = (
    "Tier-3 decisions require explicit human CEO approval and cannot be auto-picked"
)

__all__ = [
    "handle_get_decision_cascade",
    "handle_post_decision_cascade",
]


# ---------------------------------------------------------------------------
# Shared auth helpers
# ---------------------------------------------------------------------------


def _tier_of(caller: dict) -> str:
    return str(caller.get("tier") or "").strip().lower()


def _is_den_authority(caller: dict) -> bool:
    """Human owner or Den Lead seat: the cross-project den scope."""
    if str(caller.get("kind") or "") == "human":
        return True
    # An agent only ever carries scope "den" when its thread token resolved to
    # the configured Den Lead seat, so tier is the single fail-closed check.
    return _tier_of(caller) == "den_lead"


def _is_escalation_authority(caller: dict) -> bool:
    """Human owner, Den Lead seat, or Project Lead Alpha."""
    if str(caller.get("kind") or "") == "human":
        return True
    return _tier_of(caller) in ("alpha", "den_lead")


def _is_reconcile_authority(caller: dict) -> bool:
    """Strictly the Human owner or the Den Lead seat."""
    if str(caller.get("kind") or "") == "human":
        return True
    return _tier_of(caller) == "den_lead"


def _is_low_tier_agent(caller: dict) -> bool:
    if str(caller.get("kind") or "") != "agent":
        return False
    return _tier_of(caller) in _LOW_TIERS


def _demo_refusal(handler: Any, srv: Any) -> bool:
    """True (after a 403) when the server module is in demo mode."""
    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode", "code": "demo_mode"})
        return True
    return False


def _authenticated_caller(handler: Any) -> dict | None:
    """The authenticated caller dict, or None once a 401/403 was written."""
    caller = handler._require_valid_caller()
    if caller is None:  # invalid bearer token: 401 already written
        return None
    if not caller.get("authenticated"):
        handler._json(
            401,
            {"ok": False, "error": "Authentication required", "code": "auth_required"},
        )
        return None
    return caller


def _json_error(handler: Any, status: int, error: str, code: str = "") -> None:
    body: dict = {"ok": False, "error": error}
    if code:
        body["code"] = code
    handler._json(status, body)


# ---------------------------------------------------------------------------
# GET /api/decisions/audit
# ---------------------------------------------------------------------------


def _query_first(query: dict, key: str, default: str = "") -> str:
    try:
        raw = query.get(key) or [default]
        return str(raw[0] if raw else default).strip()
    except (AttributeError, IndexError, TypeError):
        return default


def _handle_get_audit(handler: Any, query: dict, *, srv: Any) -> bool:
    del srv  # read-only route: no server state is consulted
    caller = _authenticated_caller(handler)
    if caller is None:
        return True
    if _is_low_tier_agent(caller):
        _json_error(
            handler,
            403,
            "Pups may not read the decision audit",
            "pup_forbidden",
        )
        return True

    q_project = _query_first(query, "project_id")
    if _is_den_authority(caller):
        caller_scope = "den"
        project_filter = q_project
    elif _ledger._is_project_scoped_agent(caller):
        caller_scope = "project"
        caller_pid = str(caller.get("project_id") or "").strip()
        if q_project and q_project != caller_pid:
            # Fail closed without confirming the other project exists.
            _json_error(handler, 403, "cross_project_denied", "cross_project_denied")
            return True
        project_filter = caller_pid
    else:
        _json_error(
            handler,
            403,
            "Decision audit requires the Human owner, the Den Lead or a project-scoped Alpha/Beta",
            "den_lead_or_project_alpha_required",
        )
        return True

    status_filter = _query_first(query, "status", "open") or "open"
    scope_filter = _query_first(query, "scope")
    urgency_filter = _query_first(query, "urgency")
    try:
        items = _cascade.list_decisions_audit(
            caller_scope=caller_scope,
            project_id=project_filter,
            status=status_filter,
            scope=scope_filter or None,
            urgency=urgency_filter or None,
        )
    except ValueError as exc:
        _json_error(handler, 400, str(exc))
        return True
    handler._json(
        200,
        {
            "ok": True,
            "caller_scope": caller_scope,
            "count": len(items),
            "decisions": items,
        },
    )
    return True


# ---------------------------------------------------------------------------
# POST /api/decisions/escalate
# ---------------------------------------------------------------------------


def _memo_body(envelope: dict) -> str:
    """Readable, bounded memo text for the #den bridge inbox record."""
    options = envelope.get("options") or []
    option_lines = ["- {}".format(opt) for opt in options if str(opt).strip()]
    lines = [
        "Durable CEO decision escalation (wp-36c.8).",
        "",
        "Commitment: {}".format(envelope.get("commitment_id") or "-"),
        "Card key: {}".format(envelope.get("card_key") or "-"),
        "Project: {}".format(envelope.get("from_project_id") or "-"),
        "Origin thread: {}".format(envelope.get("source_thread") or "-"),
        "Title: {}".format(envelope.get("title") or "-"),
        "Summary: {}".format(envelope.get("summary") or "-"),
        "Urgency: {}".format(envelope.get("urgency") or "-"),
        "Deadline: {}".format(envelope.get("deadline") or "-"),
        "Reply route: {}".format(envelope.get("reply_route") or "-"),
        "Beads: {}".format(", ".join(str(b) for b in (envelope.get("bead_ids") or [])) or "-"),
        "Recommendation: {}".format(envelope.get("recommendation") or "-"),
        "Options:",
    ]
    lines.extend(option_lines or ["- (none recorded)"])
    return "\n".join(lines)[:_BODY_MAX]


def _write_den_memo(envelope: dict, *, caller: dict) -> str:
    """Append one audited escalation memo to the #den bridge inbox.

    Mirrors how ``POST /api/projects/<target>/bridge/inbox`` stores memos: the
    reserved ``#den`` target resolves to the virtual Den Lead project and
    ``create_bridge_message`` appends the record to that project's inbox file
    plus its audit log line. Returns the bridge record id.
    """
    target_proj, _pack, _seat = _bridge.resolve_bridge_target(_cascade.ESCALATION_TARGET)
    cid = str(envelope.get("commitment_id") or "")
    title = str(envelope.get("title") or "")
    subject = "[CEO decision] {} ({})".format(title[:80], cid)[:_SUBJECT_MAX]
    urgency = str(envelope.get("urgency") or "").strip().lower()
    priority = urgency if urgency in _VALID_BRIDGE_PRIORITIES else "normal"
    record = _bridge.create_bridge_message(
        target_proj,
        {
            "subject": subject,
            "body": _memo_body(envelope),
            "kind": "question",
            "priority": priority,
            "refs": list(envelope.get("bead_ids") or []),
        },
        mode="inbox",
        from_project_id=str(caller.get("project_id") or "").strip(),
        from_alpha_handle=str(caller.get("alpha_handle") or "").strip(),
        from_thread_id=str(caller.get("thread_id") or "").strip(),
        to_thread_id=_bridge.resolve_seat_thread(target_proj),
    )
    return str(record.get("id") or "")


def _handle_post_escalate(handler: Any, payload: Any, *, srv: Any) -> bool:
    if _demo_refusal(handler, srv):
        return True
    caller = _authenticated_caller(handler)
    if caller is None:
        return True
    if not _is_escalation_authority(caller):
        _json_error(
            handler,
            403,
            "Only the Human owner, the Den Lead or a Project Lead Alpha may escalate decisions to #den",
            "alpha_only",
        )
        return True
    data = payload if isinstance(payload, dict) else {}
    project_scoped = _ledger._is_project_scoped_agent(caller)
    caller_pid = str(caller.get("project_id") or "").strip()
    cid = str(data.get("commitment_id") or "").strip()

    if cid:
        rec = _ledger.get_commitment(cid)
        if rec is None:
            _json_error(handler, 404, "commitment not found", "not_found")
            return True
        if project_scoped and str(rec.get("project_id") or "").strip() != caller_pid:
            # Fail closed: no record contents leak across the project fence.
            _json_error(handler, 403, "cross_project_denied", "cross_project_denied")
            return True
    else:
        title = str(data.get("title") or "").strip()
        if not title:
            _json_error(handler, 400, "commitment_id or title is required")
            return True
        project_id = str(data.get("project_id") or "").strip()
        if project_scoped:
            if project_id and project_id != caller_pid:
                _json_error(handler, 403, "cross_project_denied", "cross_project_denied")
                return True
            project_id = caller_pid
        thread_id = str(data.get("thread_id") or "").strip() or str(
            caller.get("thread_id") or ""
        ).strip()
        try:
            outcome = _cascade.dedup_or_record_decision(
                title=title,
                kind="decision_card",
                project_id=project_id,
                thread_id=thread_id,
                card_key=str(data.get("card_key") or "").strip(),
                commitment_id="",
                scope=data.get("scope"),
                urgency=data.get("urgency"),
                deadline=data.get("deadline"),
                reply_route=data.get("reply_route"),
                bead_ids=data.get("bead_ids"),
                options=data.get("options"),
                recommendation=data.get("recommendation"),
                summary=data.get("summary"),
                # wp-06a.94: explicit Tier-3 claims flow through to the
                # created/matched record's durable meta.tier3 marker.
                tier=data.get("tier"),
                approval_tier=data.get("approval_tier"),
                human_only=data.get("human_only"),
                requires_human_approval=data.get("requires_human_approval"),
            )
        except ValueError as exc:
            _json_error(handler, 400, str(exc))
            return True
        rec = outcome["record"]

    # Fail closed on anything that must not reach #den (routine, resolved,
    # malformed) before any bridge write or ledger mutation happens.
    try:
        envelope = _cascade.build_den_escalation_payload(rec)
    except ValueError as exc:
        _json_error(handler, 400, str(exc))
        return True

    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    already = bool(str(meta.get("escalated_to_den_at") or "").strip())
    if already and data.get("force") is not True:
        # Idempotent retry: report the stored memo, never post a second one.
        handler._json(
            200,
            {
                "ok": True,
                "commitment_id": str(rec.get("id") or ""),
                "envelope": envelope,
                "bridge_id": str(meta.get("escalation_bridge_id") or ""),
                "already_escalated": True,
            },
        )
        return True

    try:
        bridge_id = _write_den_memo(envelope, caller=caller)
    except _bridge.BridgeError as exc:
        handler._json(
            exc.status_code,
            {
                "ok": False,
                "error": str(exc),
                "code": exc.code,
                **(getattr(exc, "extra", None) or {}),
            },
        )
        return True
    except ValueError as exc:
        _json_error(handler, 400, str(exc))
        return True
    except OSError:
        _json_error(handler, 500, "bridge inbox write failed", "bridge_write_failed")
        return True

    try:
        _ledger.update_commitment(
            str(rec.get("id") or ""),
            meta={
                "escalated_to_den_at": _ledger._now_iso_utc(),
                "escalation_bridge_id": bridge_id,
            },
        )
    except LookupError:
        _json_error(handler, 404, "commitment not found", "not_found")
        return True
    except ValueError as exc:
        _json_error(handler, 400, str(exc))
        return True

    handler._json(
        200,
        {
            "ok": True,
            "commitment_id": str(rec.get("id") or ""),
            "envelope": envelope,
            "bridge_id": bridge_id,
            "already_escalated": False,
        },
    )
    return True


# ---------------------------------------------------------------------------
# POST /api/decisions/<commitment_id>/reconcile
# ---------------------------------------------------------------------------


def _relay_to_live_leaf(result: dict, *, srv: Any) -> bool:
    """Best-effort delivery of the relay memo into the owner's live leaf thread.

    Uses the server's existing safe bridge delivery helper when it is live;
    any failure (helper absent, session gone, delivery refused) fails closed
    to ``False`` -- the durable ledger resolution already stands and is never
    rolled back by a relay attempt.
    """
    target = str(result.get("target_thread_id") or "").strip()
    message = str(result.get("relay_message") or "")
    if not target or not message:
        return False
    deliver = getattr(srv, "_deliver_bridge_message_to_thread", None) if srv is not None else None
    if not callable(deliver):
        return False
    try:
        outcome = deliver(target, message)
    except Exception:  # noqa: BLE001 - relay must never break the resolution
        return False
    if isinstance(outcome, tuple):
        return bool(outcome and outcome[0])
    return bool(outcome)


def _handle_post_reconcile(handler: Any, parts: list, payload: Any, *, srv: Any) -> bool:
    if _demo_refusal(handler, srv):
        return True
    caller = _authenticated_caller(handler)
    if caller is None:
        return True
    if not _is_reconcile_authority(caller):
        _json_error(
            handler,
            403,
            "CEO answer reconciliation is restricted to the Human owner or the Den Lead",
            "den_lead_or_human_required",
        )
        return True
    cid = urllib.parse.unquote(str(parts[2] if len(parts) > 2 else "")).strip()
    data = payload if isinstance(payload, dict) else {}
    # wp-06a.94 hard block: an automated attempt -- the >=10m sweep, an
    # auto-selected delivery, or any source=="auto" trigger -- may never
    # resolve a Tier-3 card, even while Auto Decision-Card Mode is globally
    # enabled. The exact structured body below is the API contract; the card
    # stays open for the human CEO, whose direct answer is unaffected.
    automated_attempt = (
        data.get("auto_selected") is True
        or data.get("action_card_auto") is True
        or str(data.get("source") or "").strip().lower() == "auto"
    )
    if automated_attempt and cid:
        attempt_rec = _ledger.get_commitment(cid)
        if attempt_rec is not None and _ledger.is_tier3_card(attempt_rec):
            _json_error(
                handler,
                403,
                TIER3_AUTO_PICK_FORBIDDEN_ERROR,
                TIER3_AUTO_PICK_FORBIDDEN_CODE,
            )
            return True
    answer_text = str(data.get("answer_text") or "").strip()
    if not answer_text:
        _json_error(handler, 400, "answer_text is required", "empty_answer")
        return True
    chosen_option = str(data.get("chosen_option") or "").strip()
    # Actor is derived strictly from the authenticated caller; a
    # payload-supplied role is never trusted.
    actor = "human" if str(caller.get("kind") or "") == "human" else "den_lead"
    result = _cascade.reconcile_ceo_decision_answer(
        commitment_id=cid,
        answer_text=answer_text,
        chosen_option=chosen_option,
        actor=actor,
        auto_selected=automated_attempt,
        srv=srv,
    )
    if not result.get("ok"):
        reason = str(result.get("reason") or "invalid")
        if reason == "not_found":
            _json_error(handler, 404, "commitment not found", "not_found")
        elif reason == TIER3_AUTO_PICK_FORBIDDEN_CODE:
            # Defence in depth: the cascade refused an automated Tier-3
            # attempt under its lock (the pre-check above already 403s the
            # common case); surface the same exact structured body.
            _json_error(
                handler,
                403,
                TIER3_AUTO_PICK_FORBIDDEN_ERROR,
                TIER3_AUTO_PICK_FORBIDDEN_CODE,
            )
        else:
            _json_error(handler, 400, reason, reason)
        return True
    relay_delivered = False
    if result.get("should_wake") and result.get("target_thread_id"):
        relay_delivered = _relay_to_live_leaf(result, srv=srv)
    handler._json(200, {"ok": True, **result, "relay_delivered": relay_delivered})
    return True


# ---------------------------------------------------------------------------
# Entry points (called by the thin server.py delegations)
# ---------------------------------------------------------------------------


def handle_get_decision_cascade(
    handler: Any, path: str, parts: list, query: dict, *, srv: Any = None
) -> bool:
    """Route ``GET /api/decisions/audit``; False for every other path."""
    if path == "/api/decisions/audit" and len(parts) == 3:
        return _handle_get_audit(handler, query, srv=srv)
    return False


def handle_post_decision_cascade(
    handler: Any, path: str, parts: list, payload: Any, *, srv: Any = None
) -> bool:
    """Route the ``/api/decisions/*`` POST namespace; False for every other path.

    ``server.py`` claims the whole namespace with a parts-prefix condition, so
    every matched shape must be answered here: unknown sub-paths get an
    explicit 404 rather than falling through silently.
    """
    del path
    if not (len(parts) >= 3 and parts[0] == "api" and parts[1] == "decisions"):
        return False
    if len(parts) == 3 and parts[2] == "escalate":
        return _handle_post_escalate(handler, payload, srv=srv)
    if len(parts) == 4 and parts[3] == "reconcile":
        return _handle_post_reconcile(handler, parts, payload, srv=srv)
    _json_error(handler, 404, "not found")
    return True