#!/usr/bin/env python3
"""wp-36c.8 Milestone 2: durable CEO decision-card cascade through the Den Lead.

A pure-stdlib module composed over :mod:`task_ledger` (the M1 durable decision
schema). It never imports ``server`` and never grows a route: every function
takes an explicit ledger ``path`` (resolved via :func:`task_ledger.resolve_ledger_path`
when absent) so callers -- and the hermetic test suite -- stay isolated.

The cascade covers the five M2 pieces:

* :func:`dedup_or_record_decision` -- cross-shift-rotation deduplication keyed
  ONLY on explicit identity (an exact ``commitment_id``, or an explicit
  ``(project_id, card_key)`` pair). Titles are never an identity: two records
  sharing a title are two records. A dedup match updates the current
  ``thread_id`` / ``last_seen_thread_id`` without ever losing the original
  ``origin_thread_id``, preserves the ``bead_ids`` union, and upgrades
  authority monotonically (a ``human`` record can never be downgraded to
  ``routine`` by a later re-emission).
* :func:`is_auto_decide_eligible` / :func:`filter_auto_decide_eligible` --
  the strict cascade exclusion guard: only OPEN ``routine`` action/decision
  cards are auto-decide eligible. ``human`` scope, unset (legacy) or
  malformed scope, resolved records and non-card kinds all fail closed.
  (Legacy unset-scope cards keep auto-deciding through the M1
  :func:`task_ledger.claim_auto_decide` path; this cascade guard is
  deliberately stricter for cascade consumers.)
* :func:`build_den_escalation_payload` -- the narrow audited ``#den`` Bridge
  escalation envelope. Fail closed: only an OPEN ``human``-scoped decision
  with a non-empty commitment id may escalate; routine or resolved decisions
  raise ``ValueError``.
* :func:`reconcile_ceo_decision_answer` -- exact-commitment-id CEO answer
  reconciliation. Idempotent on replay (an already-resolved decision never
  wakes a second session), durably stores the answer, and returns a relay
  plan targeting the origin thread's live leaf (shift-rotation safe).
* :func:`list_decisions_audit` -- project-fenced audit query: a ``project``
  caller sees only its own decisions (an empty ``project_id`` fails closed);
  a ``den`` caller sees the cross-project aggregate. Any other caller scope
  fails closed.

All timestamps are ISO-8601 UTC (owned by :mod:`task_ledger`). LF endings.
"""
from __future__ import annotations

import copy
from typing import Any

import task_ledger

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# The narrow audited escalation target and its envelope schema version.
ESCALATION_TARGET = "den"
ESCALATION_SCHEMA_VERSION = 1

# Accepted audit caller scopes (everything else fails closed).
_AUDIT_CALLER_PROJECT = "project"
_AUDIT_CALLER_DEN = "den"
_VALID_AUDIT_CALLER_SCOPES = frozenset({_AUDIT_CALLER_PROJECT, _AUDIT_CALLER_DEN})

# wp-06a.94: the canonical Tier-3 classifier lives in task_ledger (the M1
# durable schema owner); the cascade re-exports it so consumers may import
# from either module. Tier-3 cards are never auto-decided and every
# automated resolve attempt is refused ``tier3_autopick_forbidden``.
is_tier3_card = task_ledger.is_tier3_card
normalize_card_tier = task_ledger.normalize_card_tier

# Stored-text bounds for the reconciliation meta (the ledger's own record
# fields are bounded by task_ledger; these bound the CEO answer payload).
_ANSWER_TEXT_MAX = 2000
_RESOLUTION_MAX = 240  # parity with task_ledger.reconcile_card_decision
_RELAY_SUMMARY_MAX = 160

# Keys the cascade owns inside a record's ``meta`` dict.
_ORIGIN_THREAD_KEY = "origin_thread_id"
_LAST_SEEN_THREAD_KEY = "last_seen_thread_id"
_ANSWER_TEXT_META_KEY = "answer_text"
_CHOSEN_OPTION_META_KEY = "chosen_option"
_RESOLVED_BY_META_KEY = "resolved_by"


# ---------------------------------------------------------------------------
# Small normalisation helpers (mirroring task_ledger's conventions)
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    """Stripped string form of ``value``; never raises."""
    return str(value if value is not None else "").strip()


def _bead_token_list(value: Any) -> list[str]:
    """Coerce one bead-id argument into a list of stripped tokens."""
    if isinstance(value, str):
        tok = value.strip()
        return [tok] if tok else []
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item).strip() for item in value if str(item or "").strip()]
    return []


def _record_meta(rec: dict[str, Any]) -> dict[str, Any]:
    """The record's ``meta`` dict (empty when absent or malformed)."""
    meta = rec.get("meta")
    return meta if isinstance(meta, dict) else {}


def _normalize_options_field(options: Any) -> list[str]:
    """Option strings (reply texts / labels) for ``meta["option_replies"]``.

    Accepts ``None``, one string, or a list/tuple/set of strings or card-style
    dicts (``reply_text`` preferred, ``label`` as fallback -- the same field
    semantics :func:`task_ledger.extract_cards_from_text` stores). Stripped,
    order-preserving, deduplicated.
    """
    if options is None:
        return []
    if isinstance(options, str):
        items: list[Any] = [options]
    elif isinstance(options, (list, tuple)):
        items = list(options)
    elif isinstance(options, (set, frozenset)):
        items = sorted(options, key=str)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            tok = _clean_text(item.get("reply_text") or item.get("label"))
        else:
            tok = _clean_text(item)
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _normalize_recommendation_field(recommendation: Any) -> dict[str, Any]:
    """Recommended-option meta fields, mirroring the M1 capture shape.

    A dict uses ``id`` / ``label`` / ``reply_text`` / ``api_action`` exactly
    like a card's recommended option; a bare string becomes both the label
    and the reply text. An absent recommendation stays explicitly
    un-recommended (every field empty / ``False``).
    """
    out: dict[str, Any] = {
        "recommended_option_id": "",
        "recommended_label": "",
        "recommended_reply_text": "",
        "has_api_action": False,
        "recommended_api_action_path": "",
    }
    if isinstance(recommendation, dict):
        out["recommended_option_id"] = _clean_text(recommendation.get("id"))
        label = _clean_text(recommendation.get("label"))
        reply = _clean_text(recommendation.get("reply_text")) or label
        out["recommended_label"] = label
        out["recommended_reply_text"] = reply
        api_action = recommendation.get("api_action")
        if isinstance(api_action, dict):
            api_path = _clean_text(api_action.get("path"))
            api_method = _clean_text(api_action.get("method"))
            out["has_api_action"] = bool(api_path or api_method)
            out["recommended_api_action_path"] = api_path if out["has_api_action"] else ""
    else:
        tok = _clean_text(recommendation)
        if tok:
            out["recommended_label"] = tok
            out["recommended_reply_text"] = tok
    return out


def _origin_thread_id(rec: dict[str, Any]) -> str:
    """The record's origin thread: cascade ``meta`` first, legacy ``thread_id`` fallback."""
    return _clean_text(_record_meta(rec).get(_ORIGIN_THREAD_KEY)) or _clean_text(
        rec.get("thread_id")
    )


# ---------------------------------------------------------------------------
# 1. Explicit-identity dedup across shift rotations
# ---------------------------------------------------------------------------


def dedup_or_record_decision(
    *,
    title: str,
    kind: str = "decision_card",
    project_id: str = "",
    thread_id: str = "",
    card_key: str = "",
    commitment_id: str = "",
    scope: str = "routine",
    urgency: str = "normal",
    deadline: str = "",
    reply_route: str = "",
    bead_ids: Any = None,
    options: Any = None,
    recommendation: Any = "",
    tier: Any = None,
    approval_tier: Any = None,
    human_only: Any = None,
    requires_human_approval: Any = None,
    roles: Any = None,
    summary: str = "",
    path: Any = None,
) -> dict[str, Any]:
    """Record a durable decision card, deduplicating on explicit identity only.

    Returns ``{"record": <ledger record>, "deduplicated": bool, "created": bool}``.

    Dedup matches an existing ledger decision ONLY by:

    * an exact ``commitment_id`` (the strongest explicit identity -- it wins
      over the pair match, and a record already ``resolved`` under that id is
      returned as-is: never reopened, never duplicated); or
    * an explicit non-empty ``(project_id, card_key)`` pair. A generated
      title-hash key (``meta.card_key_explicit is False``) is never a stable
      cross-rotation identity (the M1 provenance rule), so a cross-thread
      pair match skips such records -- and only OPEN records dedup across
      threads: a resolved decision on another thread stays resolved while a
      fresh open instance is created for the new thread (matching
      :func:`task_ledger.record_commitment`'s same-thread semantics).

    Titles are never an identity: two emissions sharing a title with different
    (or absent) explicit keys are two distinct records.

    On a dedup match the update is conservative and durable (one update event
    under the ledger lock):

    * ``thread_id`` / ``meta.last_seen_thread_id`` follow the current
      emission; ``meta.origin_thread_id`` keeps the original thread forever
      (backfilled from the record's thread the first time a pre-cascade
      record is matched);
    * ``bead_ids`` grows as an ordered union (the existing primary bead is
      kept);
    * authority is monotone via :func:`task_ledger._scope_authority_rank`: a
      stricter emission (``human``, or a malformed token) upgrades the record
      durably, and no later routine emission can ever downgrade it;
    * content fields (title/summary/urgency/deadline/reply_route/roles) are
      immutable on a match -- the original decision text is what relays;
    * the ``meta["tier3"]`` marker is monotone (wp-06a.94): an emission
      stating an explicit Tier-3 claim (``tier`` / ``human_only`` /
      ``requires_human_approval``) durably raises the matched open record,
      and no later non-Tier-3 emission can downgrade it.

    When nothing changes (same-thread re-emission, no new beads, no upgrade)
    no event is written at all, so repeated identical emissions stay silent.
    """
    clean_title = _clean_text(title)
    if not clean_title:
        raise ValueError("title is required")
    norm_kind = task_ledger._normalize_kind(kind)
    clean_summary = _clean_text(summary)
    clean_project_id = _clean_text(project_id)
    clean_thread_id = _clean_text(thread_id)
    clean_card_key = _clean_text(card_key)
    clean_commitment_id = _clean_text(commitment_id)
    clean_scope = task_ledger._normalize_scope_token(scope)
    _, clean_bead_list = task_ledger._normalize_bead_ids("", bead_ids)
    # wp-06a.94: explicit Tier-3 claims from the emission are escalation-only
    # (same rule as the scope merge): they raise the record's durable
    # meta.tier3 marker and no later non-Tier-3 emission can downgrade it.
    tier3_claim = task_ledger.is_tier3_card(
        {
            "tier": tier,
            "approval_tier": approval_tier,
            "human_only": human_only,
            "requires_human_approval": requires_human_approval,
        }
    )

    target = task_ledger.resolve_ledger_path(path)
    with task_ledger._LEDGER_LOCK:
        records = task_ledger._load_reconciled_unlocked(target)

        matched: dict[str, Any] | None = None
        # (a) Exact commitment_id: the strongest explicit identity. It wins
        # over the pair scan; open -> conservative update, resolved ->
        # passthrough (never reopen, never duplicate an explicit id).
        if clean_commitment_id:
            candidate = records.get(clean_commitment_id)
            if isinstance(candidate, dict):
                matched = candidate
        # (b) Explicit (project_id, card_key) pair identity.
        if matched is None and clean_project_id and clean_card_key:
            for existing in records.values():
                if existing.get("kind") != norm_kind:
                    continue
                if _clean_text(existing.get("card_key")) != clean_card_key:
                    continue
                if _clean_text(existing.get("project_id")) != clean_project_id:
                    continue
                existing_thread = _clean_text(existing.get("thread_id"))
                if existing_thread != clean_thread_id:
                    # Cross-rotation: a generated (implicit) key is never a
                    # stable decision identity, and only open records dedup --
                    # a resolved record on another thread stays resolved while
                    # record_commitment creates a fresh instance here.
                    if _record_meta(existing).get("card_key_explicit") is False:
                        continue
                    if _clean_text(existing.get("status")).lower() != "open":
                        continue
                matched = existing
                break

        if matched is None:
            create_meta: dict[str, Any] = {
                "option_replies": _normalize_options_field(options),
                "card_key_explicit": bool(clean_card_key),
            }
            create_meta.update(_normalize_recommendation_field(recommendation))
            create_meta[_ORIGIN_THREAD_KEY] = clean_thread_id
            create_meta[_LAST_SEEN_THREAD_KEY] = clean_thread_id
            if tier3_claim:
                create_meta["tier3"] = True
            created = task_ledger.record_commitment(
                title=clean_title,
                kind=norm_kind,
                summary=clean_summary,
                project_id=clean_project_id,
                thread_id=clean_thread_id,
                card_key=clean_card_key,
                bead_ids=clean_bead_list,
                scope=clean_scope,
                urgency=urgency,
                deadline=deadline,
                reply_route=reply_route,
                roles=roles,
                card_key_explicit=True if clean_card_key else None,
                meta=create_meta,
                path=target,
            )
            return {"record": created, "deduplicated": False, "created": True}

        status = _clean_text(matched.get("status")).lower()
        if status != "open":
            # Resolved under an explicit identity: preserved untouched.
            return {
                "record": copy.deepcopy(matched),
                "deduplicated": True,
                "created": False,
            }

        # Open match: thread tracking + bead union + monotone authority.
        changes: dict[str, Any] = {}
        existing_meta = _record_meta(matched)
        meta_out = copy.deepcopy(existing_meta)
        if not _clean_text(meta_out.get(_ORIGIN_THREAD_KEY)):
            # Backfill the original thread the first time a pre-cascade record
            # is matched: the record's thread has never been cascade-updated,
            # so it is still the origin.
            meta_out[_ORIGIN_THREAD_KEY] = _clean_text(matched.get("thread_id"))
        if clean_thread_id:
            meta_out[_LAST_SEEN_THREAD_KEY] = clean_thread_id
        if tier3_claim and meta_out.get("tier3") is not True:
            # Monotone Tier-3 marker upgrade (wp-06a.94), same rule as the
            # scope authority below: the emission durably raises the match.
            meta_out["tier3"] = True
        if meta_out != existing_meta:
            changes["meta"] = meta_out
        if clean_thread_id and _clean_text(matched.get("thread_id")) != clean_thread_id:
            changes["thread_id"] = clean_thread_id

        existing_beads = _bead_token_list(matched.get("bead_ids"))
        _, merged_beads = task_ledger._normalize_bead_ids("", existing_beads + clean_bead_list)
        if merged_beads != existing_beads:
            changes["bead_ids"] = merged_beads
            existing_primary = _clean_text(matched.get("bead_id"))
            changes["bead_id"] = existing_primary or (merged_beads[0] if merged_beads else "")

        if task_ledger._scope_authority_rank(clean_scope) > task_ledger._scope_authority_rank(
            matched.get("scope")
        ):
            # Monotone authority upgrade (the M1 rule, cross-rotation): a
            # stricter emission raises the record durably; nothing lower can
            # downgrade it afterwards.
            changes["scope"] = clean_scope

        if changes:
            changes["updated_at"] = task_ledger._now_iso_utc()
            task_ledger._append_event_unlocked(
                target, {"op": "update", "id": matched["id"], **changes}
            )
            merged = copy.deepcopy(matched)
            merged.update(copy.deepcopy(changes))
        else:
            merged = copy.deepcopy(matched)
        return {"record": merged, "deduplicated": True, "created": False}


# ---------------------------------------------------------------------------
# 2. Strict auto-decide exclusion guard
# ---------------------------------------------------------------------------


def is_auto_decide_eligible(rec: Any) -> bool:
    """True only for an OPEN ``routine`` action/decision card (strict cascade guard).

    Excluded (fail closed): Tier-3 cards -- any explicit Tier-3 claim
    (wp-06a.94), whatever their scope; ``human`` scope; unset (legacy) or
    malformed scope -- legacy unset-scope cards keep auto-deciding through
    the M1 :func:`task_ledger.claim_auto_decide` path, but a cascade
    consumer may never treat them as cascade-eligible; non-auto-decide kinds
    (dispatch cards, commitments, bridge memos); and resolved records.
    """
    if not isinstance(rec, dict):
        return False
    if rec.get("kind") not in task_ledger.AUTO_DECIDE_CARD_KINDS:
        return False
    if _clean_text(rec.get("status")).lower() != "open":
        return False
    if task_ledger.is_tier3_card(rec):
        # wp-06a.94: a Tier-3 card is never cascade-auto-decide eligible,
        # whatever its scope says: it requires explicit human CEO approval.
        return False
    if task_ledger._normalize_scope_token(rec.get("scope")) != "routine":
        return False
    return True


def filter_auto_decide_eligible(records: Any) -> list[dict[str, Any]]:
    """Filter an iterable of records down to the cascade-auto-decide eligible ones.

    Input order is preserved; non-dict entries are ignored.
    """
    if records is None:
        return []
    try:
        iterator = iter(records)
    except TypeError:
        return []
    return [rec for rec in iterator if is_auto_decide_eligible(rec)]


# ---------------------------------------------------------------------------
# 3. Narrow audited #den escalation builder
# ---------------------------------------------------------------------------


def build_den_escalation_payload(
    rec: Any,
    *,
    from_project_id: str = "",
    source_thread: str = "",
    bead_ids: Any = None,
) -> dict[str, Any]:
    """Build the audited ``#den`` Bridge escalation envelope for one decision.

    Fail closed (``ValueError``): the record must be a dict carrying a
    non-empty ``id``, an open ``status``, and exactly ``human`` authority
    scope. A routine decision (auto-decidable) or a resolved decision never
    escalates to ``#den`` -- it would either bypass delegated authority or
    re-ask a closed question.

    ``from_project_id`` defaults to the record's project and ``source_thread``
    to the record's current thread; ``bead_ids`` unions with the record's own
    beads (ordered, deduplicated). ``options`` / ``recommendation`` are read
    from the record's M1 capture meta (``option_replies``,
    ``recommended_label`` / ``recommended_reply_text``).
    """
    if not isinstance(rec, dict):
        raise ValueError("escalation requires a decision record dict")
    cid = _clean_text(rec.get("id"))
    if not cid:
        raise ValueError("escalation requires a non-empty commitment_id")
    scope_tok = task_ledger._normalize_scope_token(rec.get("scope"))
    if scope_tok != "human":
        raise ValueError(
            f"only human-scoped decisions escalate to {ESCALATION_TARGET!r} "
            f"(got scope {scope_tok!r})"
        )
    status = _clean_text(rec.get("status")).lower()
    if status != "open":
        raise ValueError("only open decisions escalate; resolved decisions never do")

    meta = _record_meta(rec)
    option_replies = meta.get("option_replies")
    options = (
        [_clean_text(item) for item in option_replies if _clean_text(item)]
        if isinstance(option_replies, list)
        else []
    )
    recommendation = _clean_text(
        meta.get("recommended_label") or meta.get("recommended_reply_text")
    )
    _, envelope_beads = task_ledger._normalize_bead_ids(
        "", _bead_token_list(rec.get("bead_ids")) + _bead_token_list(bead_ids)
    )

    return {
        "target": ESCALATION_TARGET,
        "schema_version": ESCALATION_SCHEMA_VERSION,
        "commitment_id": cid,
        "card_key": _clean_text(rec.get("card_key")),
        "from_project_id": _clean_text(from_project_id) or _clean_text(rec.get("project_id")),
        "source_thread": _clean_text(source_thread) or _clean_text(rec.get("thread_id")),
        "bead_ids": envelope_beads,
        "scope": "human",
        "title": _clean_text(rec.get("title")),
        "summary": _clean_text(rec.get("summary")),
        "options": options,
        "recommendation": recommendation,
        "urgency": task_ledger._bounded_text(
            rec.get("urgency"), task_ledger._DECISION_URGENCY_MAX
        ),
        "deadline": task_ledger._normalize_deadline(rec.get("deadline")),
        "reply_route": task_ledger._bounded_text(
            rec.get("reply_route"), task_ledger._DECISION_REPLY_ROUTE_MAX
        ),
    }


# ---------------------------------------------------------------------------
# 4. Exact-ID CEO answer reconciliation
# ---------------------------------------------------------------------------


def _resolve_live_leaf(
    origin_thread: str, *, leaf_resolver: Any, srv: Any
) -> str:
    """Resolve the origin thread to its live leaf; ``""`` when unresolvable.

    Uses the caller-supplied ``leaf_resolver(origin_thread)`` when callable,
    otherwise the M1 default :func:`task_ledger.resolve_live_leaf_thread_id`.
    A raising or dead resolver fails closed to ``""`` (the relay is skipped,
    the durable resolution still stands).
    """
    if not origin_thread:
        return ""
    try:
        if callable(leaf_resolver):
            return _clean_text(leaf_resolver(origin_thread))
        return _clean_text(
            task_ledger.resolve_live_leaf_thread_id(origin_thread, srv=srv)
        )
    except Exception:
        return ""


def reconcile_ceo_decision_answer(
    *,
    commitment_id: str,
    answer_text: str,
    chosen_option: str = "",
    actor: str = "human",
    auto_selected: bool = False,
    path: Any = None,
    leaf_resolver: Any = None,
    srv: Any = None,
) -> dict[str, Any]:
    """Reconcile one CEO answer against the durable ledger, by exact id only.

    Refusals (``{"ok": False, "reason": ...}``, no ledger write):

    * ``invalid_id`` -- the commitment id is empty/whitespace;
    * ``not_found`` -- no ledger record carries that exact id;
    * ``empty_answer`` -- neither ``answer_text`` nor ``chosen_option``
      carries any content to record;
    * ``tier3_autopick_forbidden`` -- ``auto_selected`` is ``True`` and the
      record is a Tier-3 card (wp-06a.94): an automated attempt never
      resolves one, even while Auto Decision-Card Mode is globally enabled;
      the card stays open for the human CEO, whose direct answer is the
      approval path and is unaffected.

    On success the resolution is durable and atomic under the ledger lock
    (status ``resolved``, ``resolution`` text, ``meta.answer_text``,
    ``meta.chosen_option``, ``meta.resolved_by``), and the relay plan targets
    the origin thread's live leaf (``leaf_resolver(origin_thread)``, default
    :func:`task_ledger.resolve_live_leaf_thread_id`) -- shift-rotation safe.

    Idempotent on replay: a second call for an already-resolved decision
    returns ``{"ok": True, "reconciled": False, "already_resolved": True,
    "should_wake": False, ...}`` and writes nothing -- a duplicate delivery
    can never trigger a second pick or a second wake. ``should_wake`` is
    ``True`` only when a live relay target actually resolved.
    """
    cid = _clean_text(commitment_id)
    if not cid:
        return {"ok": False, "reason": "invalid_id"}
    answer = _clean_text(answer_text)
    chosen = _clean_text(chosen_option)
    if not answer and not chosen:
        return {"ok": False, "reason": "empty_answer"}
    clean_actor = _clean_text(actor) or "human"

    target = task_ledger.resolve_ledger_path(path)
    with task_ledger._LEDGER_LOCK:
        records = task_ledger._load_reconciled_unlocked(target)
        rec = records.get(cid)
        if not isinstance(rec, dict):
            return {"ok": False, "reason": "not_found"}

        if auto_selected and task_ledger.is_tier3_card(rec):
            # wp-06a.94 hard block: the >=10m sweep, an auto-selected
            # delivery or any source=="auto" actor may never resolve a
            # Tier-3 card. No ledger write happens and the card stays open
            # for the human CEO -- the structured refusal code is the API
            # contract the routes and docs mirror.
            return {"ok": False, "reason": "tier3_autopick_forbidden"}

        base = {
            "ok": True,
            "commitment_id": cid,
            "card_key": _clean_text(rec.get("card_key")),
            "project_id": _clean_text(rec.get("project_id")),
            "origin_thread_id": _origin_thread_id(rec),
        }
        if _clean_text(rec.get("status")).lower() == "resolved":
            # Duplicate replay: already resolved. Never re-pick, never wake.
            return {
                **base,
                "reconciled": False,
                "already_resolved": True,
                "should_wake": False,
                "target_thread_id": "",
                "relay_message": "",
                "decision": copy.deepcopy(rec),
            }

        target_thread = _resolve_live_leaf(
            base["origin_thread_id"], leaf_resolver=leaf_resolver, srv=srv
        )
        updated = task_ledger.update_commitment(
            cid,
            status="resolved",
            resolution=(answer or chosen)[:_RESOLUTION_MAX],
            meta={
                _ANSWER_TEXT_META_KEY: answer[:_ANSWER_TEXT_MAX],
                _CHOSEN_OPTION_META_KEY: chosen,
                _RESOLVED_BY_META_KEY: clean_actor,
            },
            path=target,
        )
        title = _clean_text(updated.get("title"))
        summary_bit = chosen or answer[:_RELAY_SUMMARY_MAX]
        relay_message = (
            f'[CEO decision] "{title}" ({cid}): {summary_bit} '
            f"- recorded by {clean_actor}."
        )
        return {
            **base,
            "reconciled": True,
            "already_resolved": False,
            "should_wake": bool(target_thread),
            "target_thread_id": target_thread,
            "relay_message": relay_message,
            "decision": updated,
        }


# ---------------------------------------------------------------------------
# 5. Project-fenced / Den-Lead audit filter
# ---------------------------------------------------------------------------


def list_decisions_audit(
    *,
    caller_scope: str = "project",
    project_id: str = "",
    status: str = "open",
    scope: Any = None,
    urgency: Any = None,
    path: Any = None,
) -> list[dict[str, Any]]:
    """Audit query over durable decision cards (action/decision kinds only).

    * ``caller_scope="project"`` -- fenced to one exact project: an empty
      ``project_id`` fails closed with ``ValueError``, and the result never
      contains another project's decisions.
    * ``caller_scope="den"`` -- the cross-project aggregate; ``project_id``,
      ``status``, ``scope`` and ``urgency`` narrow it optionally.
    * Any other ``caller_scope`` fails closed with ``ValueError``.

    ``status`` follows the ledger's ``open`` / ``resolved`` / ``all``
    vocabulary (an invalid value raises). ``scope`` / ``urgency`` filters are
    exact token matches (``None`` or empty means no filter). Results come
    newest-first (the ledger's listing order) and are read-only.
    """
    caller = _clean_text(caller_scope).lower()
    if caller not in _VALID_AUDIT_CALLER_SCOPES:
        raise ValueError(
            f"unknown audit caller_scope: {caller_scope!r} "
            "(expected 'project' or 'den')"
        )
    want_project = _clean_text(project_id)
    if caller == _AUDIT_CALLER_PROJECT and not want_project:
        raise ValueError(
            "project-scoped decision audit requires a non-empty project_id"
        )
    want_scope = _clean_text(scope).lower() if scope is not None else ""
    want_urgency = _clean_text(urgency).lower() if urgency is not None else ""

    rows = task_ledger.list_commitments(
        project_id=want_project or None,
        status=status,
        kinds=task_ledger.PENDING_DECISION_CARD_KINDS,
        limit=None,
        path=path,
    )
    out: list[dict[str, Any]] = []
    for rec in rows:
        if want_scope and task_ledger._normalize_scope_token(rec.get("scope")) != want_scope:
            continue
        if want_urgency and _clean_text(rec.get("urgency")).lower() != want_urgency:
            continue
        out.append(rec)
    return out


__all__ = [
    "ESCALATION_TARGET",
    "ESCALATION_SCHEMA_VERSION",
    "dedup_or_record_decision",
    "is_auto_decide_eligible",
    "filter_auto_decide_eligible",
    "build_den_escalation_payload",
    "reconcile_ceo_decision_answer",
    "list_decisions_audit",
    "is_tier3_card",
    "normalize_card_tier",
]