#!/usr/bin/env python3
"""Zero-Drop Compaction Recovery commitment ledger and brief-hardening helpers.

Stores un-beaded commitments (action cards, decision cards, dispatch cards,
un-beaded Bridge memos/dispatches, and explicit commitments) in an append-only,
reconcilable JSONL ledger so compaction and fresh-shift rotation never drop
pending decisions or active obligations.

Also provides pure compaction-hardening helpers used by ``server.py`` and
``thread_rotation.py``: automated-noise filtering, HTML/SVG boilerplate
stripping, single-level prior-summary flattening, live Zero-Drop Anchor
collection/rendering, and anchor-preserving budget truncation.

Stdlib only. Never imports ``server`` (passed lazily as ``srv``). LF endings.
All timestamps are strictly ISO-8601 UTC ending in ``Z``.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import html
import json
import os
import pathlib
import re
import threading
import urllib.parse
import uuid
from typing import Any

# ---------------------------------------------------------------------------
# Storage & schema constants
# ---------------------------------------------------------------------------

DEFAULT_LEDGER_PATH = pathlib.Path.home() / ".wolfepack" / "task-ledger.jsonl"
LEDGER_PATH_ENV = "WOLFEPACK_TASK_LEDGER_PATH"

VALID_KINDS = frozenset({
    "action_card",
    "decision_card",
    "dispatch_card",
    "bridge_memo",
    "bridge_dispatch",
    "commitment",
})
CARD_KINDS = frozenset({"action_card", "decision_card", "dispatch_card"})
VALID_STATUSES = frozenset({"open", "resolved"})
VALID_LIST_STATUSES = frozenset({"open", "resolved", "all"})
RESOLVED_BRIDGE_STATUSES = frozenset({"done", "resolved", "replied", "dismissed", "closed"})

# Auto Decision-Card Mode: only interactive cards carrying a recommended option
# may be auto-decided. Dispatch cards are never auto-decided.
AUTO_DECIDE_CARD_KINDS = frozenset({"action_card", "decision_card"})

# wp-36c.8 M1 decision-record schema. ``VALID_DECISION_SCOPES`` mirrors
# ``bootstrap_contract.VALID_DECISION_SCOPES`` (the authority scope of a
# pending decision: ``routine`` is resolvable within delegated authority,
# ``human`` is manager-only and never auto-decided). Dispatch cards are
# dispatches, never decisions, so the pending-decision producer and the
# auto-decide guard both exclude them.
VALID_DECISION_SCOPES = frozenset({"routine", "human"})
PENDING_DECISION_CARD_KINDS = frozenset({"action_card", "decision_card"})

# Bounds for the decision-record fields (values are stored stripped).
_DECISION_SCOPE_MAX = 32
_DECISION_URGENCY_MAX = 40
_DECISION_DEADLINE_MAX = 40
_DECISION_REPLY_ROUTE_MAX = 120
_DECISION_ROLES_MAX = 8

ZERO_DROP_ANCHOR_HEADING = "## Live Task & Queue State (Zero-Drop Anchor)"
UNBEADED_COMMITMENTS_HEADING = "## Active Un-Beaded Commitments & Pending Cards"

AUTOMATED_NOISE_PREFIXES = (
    "[Pulse Auto-Resume",
    "[Cross-Project Bridge",
    "[Beta Completed]",
    "[Ready Queue Auto-Wake]",
    "[Session Idle]",
    "[Blocked Escalation]",
)
AUTOMATED_NOISE_SENDERS = frozenset({
    "beta_callback",
    "bridge_dispatch",
    "bridge_reply",
    "mention_consult",
    "pulse_resume",
    "ready_queue_wake",
    "ready_queue_watcher",
    "session_idle",
    "blocked_escalation",
    "system",
})

_LEDGER_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# Regexes for Bead ID extraction, cards, and markup stripping
# ---------------------------------------------------------------------------

_BEAD_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"("
    r"wp-[a-z0-9]{2,8}(?:\.[0-9]+)*"
    r"|[a-z]{2,4}-[a-z0-9]{2,6}\.[0-9]+(?:\.[0-9]+)*"
    r"|[a-z]{2,4}-[0-9][a-z0-9]{1,7}"
    r"|[a-z]{2,3}-[a-z0-9]{3}"
    r")"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

_EXCLUDED_BEAD_PREFIXES = frozenset({
    "utf",
    "iso",
    "sha",
    "md5",
    "tls",
    "ssl",
    "http",
    "brg",
    "cmt",
    "proj",
    "prj",
    "rfc",
    "cve",
    "non",
    "pre",
    "auto",
    "zero",
    "one",
    "dry",
    "read",
    "post",
})

_EXCLUDED_BEAD_TOKENS = frozenset({
    "in-use",
    "no-op",
    "re-run",
    "co-op",
    "up-to",
    "by-id",
    "on-it",
    "to-do",
    "ad-hoc",
    "go-to",
    "as-is",
    "at-all",
    "do-not",
    "re-use",
    "re-add",
    "re-set",
    "re-try",
    "re-map",
    "re-tag",
    "de-dup",
    "to-fix",
    "to-run",
    "to-add",
    "to-set",
    "to-use",
    "to-try",
    "to-log",
    "to-map",
    "up-set",
    "at-end",
    "at-top",
    "by-key",
    "by-tag",
    "by-ref",
    "no-ids",
    "no-key",
    "no-log",
    "no-ref",
    "in-out",
    "on-off",
    "add-on",
    "fix-it",
    "fix-up",
    "get-it",
    "set-up",
    "put-in",
    "log-in",
    "log-id",
    "run-id",
    "job-id",
    "req-id",
    "msg-id",
    "err-id",
    "row-id",
    "col-id",
    "tab-id",
    "doc-id",
    "key-id",
    "ref-id",
    "src-id",
    "dst-id",
    "tmp-id",
    "old-id",
    "new-id",
    "bad-id",
    "own-id",
    "git-id",
    "use-it",
    "use-id",
    "api-key",
    "api-url",
    "api-v1",
    "api-v2",
    "en-us",
    "en-gb",
    "en-au",
    "fr-fr",
    "de-de",
    "es-es",
    "ja-jp",
    "zh-cn",
    "pt-br",
    "ui-kit",
    "ci-cd",
    "os-env",
    "db-url",
    "go-mod",
    "go-sum",
    "py-doc",
    "js-doc",
    "ts-doc",
    "md-doc",
    "all-ok",
    "not-ok",
    "is-set",
    "id-map",
    "for-all",
    "for-now",
})

_CARD_FENCE_RE = re.compile(
    r"(?:^|\n)[ \t]*(`{3,})[ \t]*(action-card|decision-card|dispatch-card)[ \t]*\r?\n"
    r"(.*?)"
    r"\r?\n[ \t]*\1[ \t]*(?=\r?\n|$)",
    re.DOTALL | re.IGNORECASE,
)

_DECISION_REPLY_RE = re.compile(r"decision\s*\(([^)]+)\)\s*:", re.IGNORECASE)
_DISMISS_REPLY_RE = re.compile(r"^\s*dismiss(?:ed)?\b", re.IGNORECASE)
_NOTE_SPLIT_RE = re.compile(r"\r?\n[ \t]*note\s*:", re.IGNORECASE)

_STYLE_SCRIPT_RE = re.compile(r"<(style|script)\b[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_CLOSED_MARKUP_FENCE_RE = re.compile(
    r"(?m)^[ \t]*(`{3,})[ \t]*(?:html|svg)\b[^\n]*\r?\n.*?^[ \t]*\1[ \t]*\r?$",
    re.DOTALL | re.IGNORECASE,
)
_UNCLOSED_MARKUP_FENCE_RE = re.compile(
    r"(?m)^[ \t]*`{3,}[ \t]*(?:html|svg)\b[^\n]*\r?\n.*\Z",
    re.DOTALL | re.IGNORECASE,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_HORIZONTAL_WS_RE = re.compile(r"[ \t]+")
_PRIOR_SUMMARY_HEADING_RE = re.compile(r"^#{1,6}[ \t]+prior compaction summary\b", re.IGNORECASE)
_COMPACTED_META_RE = re.compile(
    r"^-\s+(?:thread|role|working directory|project|generated|shift|compactions?)\s*:",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _now_iso_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_epoch(raw: Any) -> float | None:
    """Parse a stored ISO-8601 timestamp into an epoch second, or ``None``."""
    text = str(raw or "").strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.datetime.fromisoformat(candidate)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def resolve_ledger_path(path: Any = None) -> pathlib.Path:
    """Resolve the JSONL ledger path: explicit arg, env var, or default."""
    if path is not None and str(path).strip():
        return pathlib.Path(str(path).strip())
    env_val = os.environ.get(LEDGER_PATH_ENV, "").strip()
    if env_val:
        return pathlib.Path(env_val)
    return DEFAULT_LEDGER_PATH


def _normalize_kind(kind: Any, *, default: str = "commitment") -> str:
    raw = str(kind or "").strip().lower().replace("-", "_")
    if not raw:
        return default
    return raw if raw in VALID_KINDS else default


def _normalize_bead_ids(bead_id: Any = "", bead_ids: Any = None) -> tuple[str, list[str]]:
    primary = str(bead_id or "").strip()
    merged: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        tok = str(val or "").strip()
        if tok and tok not in seen:
            seen.add(tok)
            merged.append(tok)

    if primary:
        _add(primary)
    if isinstance(bead_ids, str):
        _add(bead_ids)
    elif isinstance(bead_ids, (list, tuple, set)):
        for item in bead_ids:
            _add(item)
    if not primary and merged:
        primary = merged[0]
    return primary, merged


# --- wp-36c.8 decision-record field normalisation ---------------------------------
# The shared role vocabulary and aliases live in ``bootstrap_contract`` (the
# consumer side of the handshake). It is imported lazily with a local fallback
# so this module keeps working standalone, mirroring the lazy sibling-import
# idiom used by :func:`resolve_live_leaf_thread_id`.


def _known_decision_roles() -> frozenset:
    """The role vocabulary shared with ``bootstrap_contract.KNOWN_ROLES``."""
    try:
        import bootstrap_contract as _bc

        return frozenset(_bc.KNOWN_ROLES)
    except ImportError:
        return frozenset({"alpha", "den_lead", "beta", "pup", "reviewer", "manager", "worker"})


def _normalize_role_token(role: Any) -> str:
    """Normalise one role spelling onto the shared contract vocabulary."""
    raw = str(role if role is not None else "").strip().lower()
    if not raw:
        return ""
    try:
        import bootstrap_contract as _bc

        return _bc.normalize_role(raw)
    except ImportError:
        return re.sub(r"\s+", "_", raw).replace("-", "_")


def _bounded_text(value: Any, limit: int) -> str:
    """Strip a stored text value and cap it; never raises."""
    raw = str(value if value is not None else "").strip()
    return raw[:limit]


def _normalize_scope_token(scope: Any) -> str:
    """Authority-scope token: stripped, lower-cased, length-capped.

    An empty token means unset (a legacy record). Invalid tokens are kept
    as-is (capped) rather than silently dropped, so the fail-closed
    auto-decide guard and the pending-decision producer can reject them;
    only the exact :data:`VALID_DECISION_SCOPES` spellings pass either gate.
    """
    return _bounded_text(scope, _DECISION_SCOPE_MAX).lower()


def _normalize_deadline(value: Any) -> str:
    """ISO-8601 deadline text, or ``""`` when absent or unparseable.

    Fail closed on garbage: a deadline the ledger cannot read back as a
    timestamp is dropped instead of being relayed downstream verbatim.
    """
    raw = _bounded_text(value, _DECISION_DEADLINE_MAX)
    if not raw:
        return ""
    return raw if _parse_iso_epoch(raw) is not None else ""


def _normalize_roles_list(roles: Any) -> list[str]:
    """Explicit role-eligibility list: known, normalised, deduped tokens.

    Accepts ``None``, a single string or a list/tuple/set of strings.
    Unknown or empty tokens are dropped (eligibility must be provable),
    duplicates collapse, and sets are sorted first so the result never
    depends on hash order.
    """
    if roles is None:
        return []
    if isinstance(roles, str):
        items: list[Any] = [roles]
    elif isinstance(roles, (list, tuple)):
        items = list(roles)
    elif isinstance(roles, (set, frozenset)):
        items = sorted(roles, key=str)
    else:
        return []
    known = _known_decision_roles()
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        tok = _normalize_role_token(item)
        if not tok or tok not in known or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
        if len(out) >= _DECISION_ROLES_MAX:
            break
    return out


# ---------------------------------------------------------------------------
# Tier-3 card classification (wp-06a.94)
# ---------------------------------------------------------------------------

# Canonical spellings of an explicit Tier-3 authority claim. Any of these as
# a card's ``tier`` / ``approval_tier`` (or ``human_only`` /
# ``requires_human_approval`` set to ``True``, or a captured ``meta.tier3``
# marker) marks the card human-only forever: the >=10m auto-pick sweep and
# every automated resolve attempt must refuse it with the structured error
# code ``tier3_autopick_forbidden`` (wp-06a.94).
_TIER3_CARD_TOKENS = frozenset({"tier3", "tier_3", "tier-3", "3"})


def normalize_card_tier(card: Any) -> str:
    """Canonical Tier-3 token for one card payload or ledger record, else ``""``.

    Reads the explicit Tier-3 claims of a raw card JSON dict or a loaded
    ledger record and returns ``"tier3"`` when any of them is present:

    * ``tier`` / ``approval_tier`` normalising to a member of
      :data:`_TIER3_CARD_TOKENS` (``"tier3"``, ``"tier_3"``, ``"tier-3"``,
      the numeric ``3`` / ``"3"``);
    * ``human_only`` or ``requires_human_approval`` set to ``True``;
    * a captured record whose ``meta["tier3"]`` marker is ``True``.

    Like the wp-36c.8 scope helpers this is escalation-only and monotone: an
    untrusted card may raise a record to Tier-3 but never lower one, and the
    check never raises on garbage input.
    """
    if not isinstance(card, dict):
        return ""
    for field in ("tier", "approval_tier"):
        raw = card.get(field)
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)) and raw == 3:
            return "tier3"
        if _normalize_scope_token(raw) in _TIER3_CARD_TOKENS:
            return "tier3"
    for field in ("human_only", "requires_human_approval"):
        if card.get(field) is True:
            return "tier3"
    meta = card.get("meta")
    if isinstance(meta, dict) and meta.get("tier3") is True:
        return "tier3"
    return ""


def is_tier3_card(card: Any) -> bool:
    """True when the card/record carries an explicit Tier-3 claim (wp-06a.94).

    Tier-3 cards need explicit human CEO approval: they are never auto-picked
    or auto-resolved by the >=10m sweep, and every automated attempt to
    resolve one is refused with ``tier3_autopick_forbidden`` -- even while
    Auto Decision-Card Mode is globally enabled. A human CEO answering the
    card directly is the approval path and stays unaffected.
    """
    return normalize_card_tier(card) == "tier3"


def _scope_allows_auto_decide(rec: dict[str, Any]) -> bool:
    """Fail-closed auto-decide guard (wp-36c.8 + wp-06a.94): routine only.

    A record whose authority scope is ``human`` -- or any malformed token
    that cannot be proven routine -- is never auto-decided; it waits for a
    human (the #den escalation route arrives with a later milestone).

    wp-06a.94: a Tier-3 card (any explicit Tier-3 claim, see
    :func:`is_tier3_card`) is never auto-decided whatever its scope says and
    even when Auto Decision-Card Mode is enabled -- the automated paths must
    refuse it with ``tier3_autopick_forbidden`` instead.
    """
    if is_tier3_card(rec):
        return False
    return _normalize_scope_token(rec.get("scope")) in ("", "routine")


def _scope_authority_rank(scope: Any) -> int:
    """Conservatism rank of one scope token: higher is stricter (wp-36c.8).

    ``0`` -- unset (legacy) or ``routine``: auto-decide eligible;
    ``1`` -- ``human``: manager-only, never auto-decided;
    ``2`` -- any malformed token: fail closed everywhere, and strictly
    stricter than ``human`` because an uninterpretable claim is also
    excluded from the pending-decision producer.

    Authority merges are monotone: the higher rank wins, so a routine (or
    unset) value can never downgrade human or malformed authority.
    """
    tok = _normalize_scope_token(scope)
    if tok in ("", "routine"):
        return 0
    if tok == "human":
        return 1
    return 2


def _merge_capture_scope(trusted_scope: Any, card_scope: Any) -> str:
    """Conservative authority merge for one captured card (wp-36c.8).

    The trusted caller's ``scope`` keyword argument is the baseline. The
    raw card JSON is untrusted and may only *escalate* conservatively:
    ``human`` raises authority to human, and a malformed (non-empty,
    non-valid) token fails closed. A card claiming ``routine`` -- or
    stating an explicitly blank scope -- establishes nothing: routine
    authority is granted only by a trusted caller, never claimed by card
    text, and a truly absent scope keeps the legacy auto-decide shape.
    The merge is monotone (:func:`_scope_authority_rank`): no routine
    value can downgrade human or malformed authority in either direction.
    """
    trusted_tok = _normalize_scope_token(trusted_scope) if trusted_scope is not None else ""
    trusted_rank = _scope_authority_rank(trusted_tok)
    card_tok = _normalize_scope_token(card_scope)
    if card_tok == "human":
        card_rank = 1
    elif card_tok and card_tok not in VALID_DECISION_SCOPES:
        card_rank = 2
    else:
        # ``routine``, explicitly blank or absent: the untrusted card
        # establishes nothing.
        card_tok, card_rank = "", 0
    if card_rank > trusted_rank:
        return card_tok
    return trusted_tok


def _record_is_decision_scoped(rec: dict[str, Any]) -> bool:
    """True when a loaded record states any wp-36c.8 decision field."""
    return bool(
        str(rec.get("scope") or "").strip()
        or rec.get("roles")
        or str(rec.get("reply_route") or "").strip()
        or str(rec.get("urgency") or "").strip()
        or str(rec.get("deadline") or "").strip()
    )


def _append_event_unlocked(target: pathlib.Path, event: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()


def _load_reconciled_unlocked(target: pathlib.Path) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    if not target.is_file():
        return records
    try:
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                op = str(ev.get("op") or "").strip().lower()
                cid = str(ev.get("id") or "").strip()
                if not cid:
                    continue
                if op == "create":
                    primary_bead, bead_list = _normalize_bead_ids(
                        ev.get("bead_id"), ev.get("bead_ids")
                    )
                    records[cid] = {
                        "id": cid,
                        "kind": _normalize_kind(ev.get("kind")),
                        "status": str(ev.get("status") or "open").strip().lower()
                        if str(ev.get("status") or "").strip().lower() in VALID_STATUSES
                        else "open",
                        "title": str(ev.get("title") or "").strip(),
                        "summary": str(ev.get("summary") or "").strip(),
                        "project_id": str(ev.get("project_id") or "").strip(),
                        "thread_id": str(ev.get("thread_id") or "").strip(),
                        "source_id": str(ev.get("source_id") or "").strip(),
                        "card_key": str(ev.get("card_key") or "").strip(),
                        "bridge_id": str(ev.get("bridge_id") or "").strip(),
                        "bead_id": primary_bead,
                        "bead_ids": bead_list,
                        "resolution": str(ev.get("resolution") or "").strip(),
                        "created_at": str(ev.get("created_at") or ""),
                        "updated_at": str(ev.get("updated_at") or ev.get("created_at") or ""),
                        "resolved_at": ev.get("resolved_at"),
                        "scope": _normalize_scope_token(ev.get("scope")),
                        "urgency": _bounded_text(ev.get("urgency"), _DECISION_URGENCY_MAX),
                        "deadline": _normalize_deadline(ev.get("deadline")),
                        "reply_route": _bounded_text(
                            ev.get("reply_route"), _DECISION_REPLY_ROUTE_MAX
                        ),
                        "roles": _normalize_roles_list(ev.get("roles")),
                        "meta": copy.deepcopy(ev.get("meta")) if isinstance(ev.get("meta"), dict) else {},
                    }
                elif op == "update" and cid in records:
                    rec = records[cid]
                    for key, val in ev.items():
                        if key in ("op", "id"):
                            continue
                        if key == "meta" and isinstance(val, dict):
                            rec["meta"] = copy.deepcopy(val)
                        elif key == "bead_ids" and isinstance(val, list):
                            rec["bead_ids"] = [str(x).strip() for x in val if str(x).strip()]
                        else:
                            rec[key] = val
    except OSError:
        pass
    # Guarantee every loaded record carries the decision-record fields in
    # normalised shape, whichever event wrote them: update events pass
    # unknown keys through generically, so a raw ``scope``/``roles`` written
    # by an update is normalised here too.
    for rec in records.values():
        rec["scope"] = _normalize_scope_token(rec.get("scope"))
        rec["urgency"] = _bounded_text(rec.get("urgency"), _DECISION_URGENCY_MAX)
        rec["deadline"] = _normalize_deadline(rec.get("deadline"))
        rec["reply_route"] = _bounded_text(rec.get("reply_route"), _DECISION_REPLY_ROUTE_MAX)
        rec["roles"] = _normalize_roles_list(rec.get("roles"))
    return records


def _is_project_scoped_agent(caller: Any) -> bool:
    if not isinstance(caller, dict):
        return False
    if caller.get("kind") != "agent":
        return False
    tier = str(caller.get("tier") or "").strip().lower()
    if tier not in ("alpha", "beta", "pup", "worker", "reviewer"):
        return False
    return bool(str(caller.get("project_id") or "").strip())


# ---------------------------------------------------------------------------
# Core Ledger CRUD
# ---------------------------------------------------------------------------


def record_commitment(
    *,
    title: str,
    kind: str = "commitment",
    summary: str = "",
    project_id: str = "",
    thread_id: str = "",
    source_id: str = "",
    card_key: str = "",
    bridge_id: str = "",
    bead_id: str = "",
    bead_ids: Any = None,
    scope: Any = None,
    urgency: Any = None,
    deadline: Any = None,
    reply_route: Any = None,
    roles: Any = None,
    card_key_explicit: bool | None = None,
    meta: dict[str, Any] | None = None,
    path: Any = None,
) -> dict[str, Any]:
    """Append a new open commitment, or return an existing matching one.

    ``scope``, ``urgency``, ``deadline``, ``reply_route`` and ``roles`` are
    the wp-36c.8 decision-record fields. They are normalised here (see the
    ``_normalize_*`` helpers) and written on the create event; legacy callers
    that pass none of them keep the previous record shape with unset
    decision fields (``scope=""``, ``roles=[]``).

    Authority is monotone (wp-36c.8): when an emission states an explicitly
    ``human`` or malformed ``scope`` and matches an **open** record on the
    same-thread ``card_key`` path, the matched record is upgraded to that
    stricter authority under this call's lock (a durable update event), and
    no later lower-rank emission can downgrade it. The same monotone rule
    covers the captured ``meta['tier3']`` marker (wp-06a.94): a re-emission
    stating an explicit Tier-3 claim durably upgrades the matching open
    record, and no later emission can downgrade it. Resolved records and the
    bridge/source (cross-rotation) matches keep their legacy shape. Scoped
    same-thread matches never cross projects: when either side states
    decision fields, both project ids must be stated and exactly equal.

    ``card_key_explicit`` states whether ``card_key`` came from an explicit
    card ``id``/``key``/``card_key`` (``True``, or ``None`` when unknown) or
    from the legacy ``kind:title`` hash fallback (``False``). A generated
    hash key is never a stable decision identity: a decision-scoped emission
    whose key is implicit does not match-merge, so distinct scoped cards
    sharing a title stay distinct records. Unscoped (legacy) matching,
    including its title-hash reconciliation, is unchanged.
    """
    clean_title = str(title if title is not None else "").strip()
    if not clean_title:
        raise ValueError("title is required")

    norm_kind = _normalize_kind(kind)
    clean_summary = str(summary or "").strip()
    clean_project_id = str(project_id or "").strip()
    clean_thread_id = str(thread_id or "").strip()
    clean_source_id = str(source_id or "").strip()
    clean_card_key = str(card_key or "").strip()
    clean_bridge_id = str(bridge_id or "").strip()
    primary_bead, bead_list = _normalize_bead_ids(bead_id, bead_ids)
    clean_scope = _normalize_scope_token(scope)
    clean_urgency = _bounded_text(urgency, _DECISION_URGENCY_MAX)
    clean_deadline = _normalize_deadline(deadline)
    clean_reply_route = _bounded_text(reply_route, _DECISION_REPLY_ROUTE_MAX)
    clean_roles = _normalize_roles_list(roles)
    clean_meta = copy.deepcopy(meta) if isinstance(meta, dict) else {}

    target = resolve_ledger_path(path)
    incoming_scoped = bool(
        clean_scope or clean_roles or clean_reply_route or clean_urgency or clean_deadline
    )
    with _LEDGER_LOCK:
        records = _load_reconciled_unlocked(target)
        matched: dict[str, Any] | None = None
        for existing in records.values():
            if existing.get("kind") != norm_kind:
                continue
            if clean_bridge_id and existing.get("bridge_id") == clean_bridge_id:
                return copy.deepcopy(existing)
            if (
                clean_card_key
                and existing.get("card_key") == clean_card_key
                and existing.get("thread_id", "") == clean_thread_id
            ):
                # wp-36c.8 review fixes on the same-thread card_key match:
                # (a) a generated (implicit) title-hash key is never a stable
                #     decision identity: a decision-scoped emission whose key
                #     is implicit does not match-merge, so distinct scoped
                #     cards sharing a title stay distinct records. Legacy
                #     unscoped reconciliation is unchanged.
                # (b) no cross-project matching for scoped cards: when either
                #     side states decision fields, both project ids must be
                #     stated and exactly equal (fail closed).
                if card_key_explicit is False and incoming_scoped:
                    continue
                if incoming_scoped or _record_is_decision_scoped(existing):
                    existing_pid = str(existing.get("project_id") or "").strip()
                    if not clean_project_id or existing_pid != clean_project_id:
                        continue
                matched = existing
                break
            if clean_source_id and existing.get("source_id") == clean_source_id:
                return copy.deepcopy(existing)

        if matched is not None:
            if str(matched.get("status") or "").strip().lower() != "open":
                # Resolved records are preserved untouched: a re-emission
                # never reopens, downgrades or upgrades a resolved record.
                return copy.deepcopy(matched)
            if _scope_authority_rank(clean_scope) > _scope_authority_rank(matched.get("scope")):
                # Monotone authority upgrade (wp-36c.8): an explicitly human
                # or malformed emission raises the matching open record under
                # this same lock, via a durable update event. A lower-rank
                # emission can never downgrade it afterwards, and the
                # upgraded record is refused by the auto-decide guard.
                _append_event_unlocked(target, {
                    "op": "update",
                    "id": matched["id"],
                    "scope": clean_scope,
                    "updated_at": _now_iso_utc(),
                })
                matched = dict(matched, scope=clean_scope)
            if bool(clean_meta.get("tier3")) and not is_tier3_card(matched):
                # Monotone Tier-3 marker upgrade (wp-06a.94), same rule as
                # the scope upgrade above: a re-emission whose card states an
                # explicit Tier-3 claim durably raises the matching open
                # record, and no later emission can downgrade it. The
                # auto-decide guards then refuse the record.
                existing_meta = (
                    matched.get("meta") if isinstance(matched.get("meta"), dict) else {}
                )
                upgraded_meta = dict(copy.deepcopy(existing_meta), tier3=True)
                _append_event_unlocked(target, {
                    "op": "update",
                    "id": matched["id"],
                    "meta": upgraded_meta,
                    "updated_at": _now_iso_utc(),
                })
                matched = dict(matched, meta=upgraded_meta)
            return copy.deepcopy(matched)

        cmt_id = "cmt_" + uuid.uuid4().hex[:10]
        while cmt_id in records:
            cmt_id = "cmt_" + uuid.uuid4().hex[:10]

        now = _now_iso_utc()
        event: dict[str, Any] = {
            "op": "create",
            "id": cmt_id,
            "kind": norm_kind,
            "status": "open",
            "title": clean_title,
            "summary": clean_summary,
            "project_id": clean_project_id,
            "thread_id": clean_thread_id,
            "source_id": clean_source_id,
            "card_key": clean_card_key,
            "bridge_id": clean_bridge_id,
            "bead_id": primary_bead,
            "bead_ids": bead_list,
            "resolution": "",
            "created_at": now,
            "updated_at": now,
            "resolved_at": None,
            "scope": clean_scope,
            "urgency": clean_urgency,
            "deadline": clean_deadline,
            "reply_route": clean_reply_route,
            "roles": clean_roles,
            "meta": clean_meta,
        }
        _append_event_unlocked(target, event)
        rec = {k: v for k, v in event.items() if k != "op"}
        return copy.deepcopy(rec)


def get_commitment(commitment_id: str, *, path: Any = None) -> dict[str, Any] | None:
    """Return a single reconciled commitment record by ID, or ``None``."""
    cid = str(commitment_id or "").strip()
    if not cid:
        return None
    target = resolve_ledger_path(path)
    with _LEDGER_LOCK:
        records = _load_reconciled_unlocked(target)
        rec = records.get(cid)
        return copy.deepcopy(rec) if rec is not None else None


def list_commitments(
    *,
    project_id: str | None = None,
    status: str = "open",
    kind: str | None = None,
    kinds: Any = None,
    thread_id: str | None = None,
    limit: int | None = 200,
    path: Any = None,
) -> list[dict[str, Any]]:
    """Return filtered reconciled commitments, newest first.

    Pass ``limit=None`` to return every matching commitment without truncation.
    """
    norm_status = str(status if status is not None else "open").strip().lower()
    if norm_status not in VALID_LIST_STATUSES:
        raise ValueError(f"invalid status: {status!r}")

    want_proj = str(project_id).strip() if project_id is not None else ""
    want_kind = str(kind).strip().lower().replace("-", "_") if kind is not None and str(kind).strip() else ""
    want_kinds: set[str] = set()
    if kinds is not None and not isinstance(kinds, (str, bytes)):
        for k in kinds:
            norm_k = str(k or "").strip().lower().replace("-", "_")
            if norm_k:
                want_kinds.add(norm_k)
    want_thread = str(thread_id).strip() if thread_id is not None else ""

    cap: int | None
    if limit is None:
        cap = None
    else:
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = 200
        if cap <= 0:
            return []

    target = resolve_ledger_path(path)
    with _LEDGER_LOCK:
        records = _load_reconciled_unlocked(target)

    matched: list[tuple[int, dict[str, Any]]] = []
    for idx, rec in enumerate(records.values()):
        if norm_status != "all" and rec.get("status") != norm_status:
            continue
        if want_proj and rec.get("project_id") != want_proj:
            continue
        if want_kind and rec.get("kind") != want_kind:
            continue
        if want_kinds and rec.get("kind") not in want_kinds:
            continue
        if want_thread and rec.get("thread_id") != want_thread:
            continue
        matched.append((idx, rec))

    matched.sort(
        key=lambda pair: (
            str(pair[1].get("updated_at") or ""),
            str(pair[1].get("created_at") or ""),
            pair[0],
        ),
        reverse=True,
    )
    selected = matched if cap is None else matched[:cap]
    return [copy.deepcopy(rec) for _, rec in selected]


def update_commitment(
    commitment_id: str,
    *,
    status: str | None = None,
    bead_id: str | None = None,
    bead_ids: Any = None,
    resolution: str | None = None,
    summary: str | None = None,
    title: str | None = None,
    meta: dict[str, Any] | None = None,
    path: Any = None,
) -> dict[str, Any]:
    """Append an update event to an existing commitment and return the merged record.

    ``meta`` is shallow-merged into the record's existing ``meta`` dict, so a
    caller can set one key (e.g. ``auto_decide_cancelled``) without dropping
    ``option_replies`` or any other key written by an earlier event.
    """
    cid = str(commitment_id or "").strip()
    target = resolve_ledger_path(path)

    with _LEDGER_LOCK:
        records = _load_reconciled_unlocked(target)
        rec = records.get(cid)
        if rec is None:
            raise LookupError("commitment not found")

        changes: dict[str, Any] = {}
        now = _now_iso_utc()

        if status is not None:
            norm_status = str(status).strip().lower()
            if norm_status not in VALID_STATUSES:
                raise ValueError(f"invalid status: {status!r}")
            changes["status"] = norm_status
            changes["resolved_at"] = now if norm_status == "resolved" else None

        if bead_id is not None or bead_ids is not None:
            existing_list = rec.get("bead_ids") if isinstance(rec.get("bead_ids"), list) else []
            existing_primary = str(rec.get("bead_id") or "").strip()
            new_primary = str(bead_id or "").strip() if bead_id is not None else ""
            _, merged_list = _normalize_bead_ids(
                new_primary or existing_primary,
                list(existing_list) + (
                    [bead_ids]
                    if isinstance(bead_ids, str)
                    else list(bead_ids)
                    if isinstance(bead_ids, (list, tuple, set))
                    else []
                ),
            )
            changes["bead_ids"] = merged_list
            if new_primary:
                changes["bead_id"] = new_primary
            elif existing_primary:
                changes["bead_id"] = existing_primary
            elif merged_list:
                changes["bead_id"] = merged_list[0]
            else:
                changes["bead_id"] = ""

        if resolution is not None:
            changes["resolution"] = str(resolution).strip()

        if summary is not None:
            changes["summary"] = str(summary).strip()

        if title is not None:
            clean_title = str(title).strip()
            if not clean_title:
                raise ValueError("title must not be empty")
            changes["title"] = clean_title

        if isinstance(meta, dict):
            existing_meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
            merged_meta = copy.deepcopy(existing_meta)
            merged_meta.update(copy.deepcopy(meta))
            changes["meta"] = merged_meta

        changes["updated_at"] = now
        event: dict[str, Any] = {"op": "update", "id": cid, **changes}
        _append_event_unlocked(target, event)

        updated = copy.deepcopy(rec)
        updated.update(copy.deepcopy(changes))
        return updated


# ---------------------------------------------------------------------------
# Card & Bridge auto-capture and reconciliation
# ---------------------------------------------------------------------------


def extract_bead_ids(text_or_refs: Any) -> list[str]:
    """Extract deduplicated Bead IDs from text or an iterable of strings."""
    if text_or_refs is None:
        return []
    chunks: list[str]
    if isinstance(text_or_refs, str):
        chunks = [text_or_refs]
    elif isinstance(text_or_refs, (list, tuple, set)):
        chunks = [str(item) for item in text_or_refs if item is not None]
    else:
        chunks = [str(text_or_refs)]

    found: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        for match in _BEAD_TOKEN_RE.finditer(chunk):
            token = match.group(1).lower()
            prefix = token.split("-", 1)[0]
            if prefix in _EXCLUDED_BEAD_PREFIXES:
                continue
            base_token = token.split(".", 1)[0]
            if token in _EXCLUDED_BEAD_TOKENS or base_token in _EXCLUDED_BEAD_TOKENS:
                continue
            if token not in seen:
                seen.add(token)
                found.append(token)
    return found


def extract_cards_from_text(text: str) -> list[dict[str, Any]]:
    """Parse fenced action-card, decision-card, and dispatch-card JSON blocks."""
    raw_text = "" if text is None else str(text)
    if not raw_text:
        return []

    cards: list[dict[str, Any]] = []
    for match in _CARD_FENCE_RE.finditer(raw_text):
        kind = match.group(2).lower().replace("-", "_")
        body = match.group(3).strip()
        if not body:
            continue
        try:
            data = json.loads(body)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue

        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        if kind == "dispatch_card":
            title = str(data.get("title") or payload.get("subject") or data.get("subject") or "").strip()
            summary = str(data.get("summary") or data.get("description") or payload.get("body") or "").strip()
        else:
            title = str(data.get("title") or "").strip()
            summary = str(data.get("summary") or data.get("description") or data.get("prompt") or "").strip()
        if not title:
            continue

        explicit_key = str(data.get("id") or data.get("key") or data.get("card_key") or "").strip()
        card_key = explicit_key
        # wp-36c.8: the kind:title hash fallback below is a legacy
        # compatibility key, never a stable decision identity. Track the
        # provenance so capture records it (meta.card_key_explicit) and any
        # later cross-rotation dedup can only key off explicit card ids.
        card_key_explicit = bool(explicit_key)
        if not card_key:
            card_key = hashlib.sha256(f"{kind}:{title.lower()}".encode("utf-8")).hexdigest()[:12]

        option_replies: list[str] = []
        seen_replies: set[str] = set()

        def _add_reply(val: Any) -> None:
            s = str(val or "").strip()
            if s and s not in seen_replies:
                seen_replies.add(s)
                option_replies.append(s)

        options = data.get("options")
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict):
                    # Store explicit reply_text only (never bare option labels like
                    # "Yes"/"No"); label clicks post "Decision (<title>): <label>".
                    _add_reply(opt.get("reply_text"))
        if isinstance(data.get("reply_text"), str):
            _add_reply(data.get("reply_text"))

        recommended_option_id = ""
        recommended_label = ""
        recommended_reply_text = ""
        has_api_action = False
        recommended_api_action_path = ""

        # Auto Decision-Card Mode: only interactive cards may nominate a
        # recommended option, and only when the card actually points at one of
        # its own options by id. Anything else (dispatch cards, a dangling id, a
        # card with no recommendation) stays explicitly un-auto-decidable.
        if kind in AUTO_DECIDE_CARD_KINDS:
            wanted_id = str(data.get("recommended_option_id") or "").strip()
            if wanted_id and isinstance(options, list):
                for opt in options:
                    if not isinstance(opt, dict):
                        continue
                    if str(opt.get("id") or "").strip() != wanted_id:
                        continue
                    recommended_option_id = wanted_id
                    recommended_label = str(opt.get("label") or "").strip()
                    recommended_reply_text = (
                        str(opt.get("reply_text") or "").strip() or recommended_label
                    )
                    api_action = opt.get("api_action")
                    if isinstance(api_action, dict):
                        api_path = str(api_action.get("path") or "").strip()
                        api_method = str(api_action.get("method") or "").strip()
                        has_api_action = bool(api_path or api_method)
                        recommended_api_action_path = api_path if has_api_action else ""
                    break

        cards.append({
            "kind": kind,
            "title": title,
            "summary": summary,
            "card_key": card_key,
            "card_key_explicit": card_key_explicit,
            "option_replies": option_replies,
            "recommended_option_id": recommended_option_id,
            "recommended_label": recommended_label,
            "recommended_reply_text": recommended_reply_text,
            "has_api_action": has_api_action,
            "recommended_api_action_path": recommended_api_action_path,
            # wp-36c.8 decision-record fields, read from the card JSON when
            # the emitting card states them explicitly (trusted caller
            # overrides arrive through capture_emitted_cards' kwargs).
            "scope": _normalize_scope_token(data.get("scope")),
            "urgency": _bounded_text(data.get("urgency"), _DECISION_URGENCY_MAX),
            "deadline": _normalize_deadline(data.get("deadline")),
            "reply_route": _bounded_text(data.get("reply_route"), _DECISION_REPLY_ROUTE_MAX),
            "roles": _normalize_roles_list(data.get("roles")),
            # wp-06a.94: explicit Tier-3 claim read from the untrusted card
            # JSON (escalation-only, like scope): capture stores it as the
            # durable meta.tier3 marker and every auto-decide guard refuses.
            "tier3": is_tier3_card(data),
            "raw": data,
        })
    return cards


def capture_emitted_cards(
    text: str,
    *,
    project_id: str = "",
    thread_id: str = "",
    scope: Any = None,
    urgency: Any = None,
    deadline: Any = None,
    reply_route: Any = None,
    roles: Any = None,
    path: Any = None,
) -> list[dict[str, Any]]:
    """Record every valid fenced card found in ``text`` into the ledger.

    Trust boundary for the wp-36c.8 decision fields (M1 review fix):

    * ``roles`` and ``reply_route`` come **only** from the trusted caller's
      keyword arguments (wired later from the emitting session's identity).
      The raw card JSON is untrusted text: a card's own ``roles`` /
      ``reply_route`` claims never reach the record, so a forged eligibility
      list or reply route cannot be captured. With no trusted ``roles``, the
      record stays producer-ineligible.
    * ``scope`` is merged conservatively (:func:`_merge_capture_scope`): the
      trusted keyword argument is the baseline and the untrusted card JSON
      may only *escalate* -- ``human`` raises authority to human and a
      malformed token fails closed. A card claiming ``routine``, an
      explicitly blank one, or an absent one establishes nothing: routine
      authority requires a trusted caller, and truly absent scope keeps the
      legacy auto-decide shape. The merge never downgrades human or
      malformed authority with a routine value.
    * ``urgency`` and ``deadline`` are inert presentation fields: the
      trusted keyword argument overrides the card's value, and the card's
      own deadline still fails closed on unparseable text.
    * Key provenance (M1 review fix): ``meta["card_key_explicit"]`` records
      whether the ledger key came from the card's explicit ``id``/``key``/
      ``card_key`` or from the legacy ``kind:title`` hash fallback. A
      generated hash key is never a stable decision identity, so a scoped
      capture with an implicit key does not match-merge (see
      :func:`record_commitment`).
    * Tier-3 marker (wp-06a.94): an explicit Tier-3 claim on the untrusted
      card JSON (``tier`` / ``approval_tier`` / ``human_only`` /
      ``requires_human_approval``) is stored as ``meta["tier3"]`` and makes
      the record permanently auto-decide-ineligible; like scope it is
      escalation-only -- a card can never remove or downgrade the marker.
    """
    recorded: list[dict[str, Any]] = []
    for card in extract_cards_from_text(text):
        card_key_explicit = bool(card.get("card_key_explicit"))
        rec = record_commitment(
            title=card["title"],
            kind=card["kind"],
            summary=card["summary"],
            project_id=project_id,
            thread_id=thread_id,
            card_key=card["card_key"],
            card_key_explicit=card_key_explicit,
            bead_ids=extract_bead_ids(f"{card['title']} {card['summary']}"),
            scope=_merge_capture_scope(scope, card.get("scope")),
            urgency=urgency if urgency is not None else card.get("urgency"),
            deadline=deadline if deadline is not None else card.get("deadline"),
            reply_route=reply_route,
            roles=roles,
            meta={
                "option_replies": list(card["option_replies"]),
                "recommended_option_id": card["recommended_option_id"],
                "recommended_label": card["recommended_label"],
                "recommended_reply_text": card["recommended_reply_text"],
                "has_api_action": bool(card["has_api_action"]),
                "recommended_api_action_path": card["recommended_api_action_path"],
                "card_key_explicit": card_key_explicit,
                # wp-06a.94: the Tier-3 marker is written only when the
                # emitted card states an explicit Tier-3 claim; absence
                # means non-Tier-3.
                **({"tier3": True} if card.get("tier3") else {}),
            },
            path=path,
        )
        recorded.append(rec)
    return recorded


def reconcile_card_decision(
    reply_text: str = "",
    *,
    project_id: str = "",
    thread_id: str = "",
    card_key: str = "",
    title: str = "",
    resolution: str = "",
    srv: Any = None,
    path: Any = None,
) -> list[dict[str, Any]]:
    """Resolve matching open card commitments based on a decision/reply."""
    reply_str = str(reply_text or "").strip()
    reply_lower = reply_str.lower()
    reply_prefix = _NOTE_SPLIT_RE.split(reply_str, maxsplit=1)[0].strip().lower()
    want_key = str(card_key or "").strip()
    want_title = str(title or "").strip().lower()
    want_proj = str(project_id or "").strip()
    want_thread = str(thread_id or "").strip()

    decision_titles = {
        m.group(1).strip().lower()
        for m in _DECISION_REPLY_RE.finditer(reply_str)
        if m.group(1).strip()
    }
    is_dismiss = bool(_DISMISS_REPLY_RE.match(reply_str))
    linked_beads = extract_bead_ids(reply_str)
    final_resolution = str(resolution or "").strip() or reply_str[:240]

    candidates = list_commitments(status="open", kinds=CARD_KINDS, limit=None, path=path)
    resolved: list[dict[str, Any]] = []
    leaf_cache: dict[str, str] = {}

    for rec in candidates:
        if rec.get("kind") not in CARD_KINDS:
            continue
        if want_thread:
            rec_tid = str(rec.get("thread_id") or "").strip()
            if rec_tid != want_thread:
                if srv is None or not rec_tid:
                    continue
                if rec_tid not in leaf_cache:
                    leaf_cache[rec_tid] = resolve_live_leaf_thread_id(rec_tid, srv=srv)
                if leaf_cache[rec_tid] != want_thread:
                    continue
            if want_proj and rec.get("project_id") and rec.get("project_id") != want_proj:
                continue
        elif want_proj:
            if rec.get("project_id") != want_proj:
                continue

        rec_title = str(rec.get("title") or "").strip()
        rec_title_lower = rec_title.lower()
        option_replies = (
            rec.get("meta", {}).get("option_replies", [])
            if isinstance(rec.get("meta"), dict)
            else []
        )

        matched = False
        if want_key and (want_key == rec.get("card_key") or want_key == rec.get("id")):
            matched = True
        elif want_title and rec_title_lower == want_title:
            matched = True
        elif rec_title_lower and rec_title_lower in decision_titles:
            matched = True
        elif reply_str and option_replies:
            for opt in option_replies:
                opt_norm = str(opt or "").strip().lower()
                # Require a specific explicit reply_text (>= 12 chars and multi-word)
                # so short conversational replies like "No" or "Yes" cannot close a card.
                if (
                    opt_norm
                    and len(opt_norm) >= 12
                    and " " in opt_norm
                    and (reply_lower == opt_norm or reply_prefix == opt_norm)
                ):
                    matched = True
                    break
        if not matched and is_dismiss and rec_title_lower and rec_title_lower in reply_lower:
            matched = True

        if matched:
            updated = update_commitment(
                rec["id"],
                status="resolved",
                bead_ids=linked_beads or None,
                resolution=final_resolution,
                path=path,
            )
            resolved.append(updated)

    return resolved


# ---------------------------------------------------------------------------
# Pending-decision producer (wp-36c.8 M1)
# ---------------------------------------------------------------------------


def _session_pending_decision_context(session: Any) -> tuple[str, str, str] | None:
    """Trusted session context for :func:`collect_pending_decisions`.

    Returns ``(project_id, thread_id, role)`` or ``None`` when the seat
    cannot state a complete identity. Only the session dict itself is
    trusted -- no environment variable, ledger field or title is consulted
    (fail closed). The role is read from ``role`` or ``tier`` and must
    normalise onto a :data:`bootstrap_contract.KNOWN_ROLES` spelling.
    """
    if not isinstance(session, dict):
        return None
    pid = str(session.get("project_id") or "").strip()
    tid = str(session.get("thread_id") or session.get("id") or "").strip()
    role = _normalize_role_token(session.get("role") or session.get("tier") or "")
    if not pid or not tid or not role:
        return None
    if role not in _known_decision_roles():
        return None
    return pid, tid, role


def collect_pending_decisions(session: Any, *, path: Any = None) -> list[dict[str, Any]]:
    """Collect the pending decision records one trusted session may act on.

    Read-only producer (wp-36c.8 M1): it never writes the ledger, never
    wakes a session and never performs a live lookup. It emits exactly the
    field shape ``bootstrap_contract.gate_decision_records`` consumes::

        {"commitment_id", "card_key", "title", "urgency", "scope",
         "deadline", "reply_route", "project_id", "roles"}

    Fail-closed rules:

    * the session must state a project, a thread and a known role; anything
      else yields an empty result;
    * only open ``action_card`` / ``decision_card`` records qualify
      (dispatch cards are not decisions);
    * the record's ``project_id`` must be exactly the session's project and
      its origin ``thread_id`` must be exactly the session's thread: no
      cross-project or cross-thread exposure, and a record without an
      origin thread is never eligible;
    * the record must carry an explicit ``roles`` scoping that includes the
      seat's role, and a valid authority ``scope``
      (:data:`VALID_DECISION_SCOPES`); records without either cannot prove
      eligibility and are excluded;
    * identity is never inferred from titles: two records sharing a title
      are two records (cross-rotation dedup is a later milestone, and it
      may key only off explicit card ids -- a generated title-hash key,
      recorded as ``meta.card_key_explicit == False``, is never a stable
      decision identity).

    Output is sorted by ``commitment_id`` for determinism.
    """
    ctx = _session_pending_decision_context(session)
    if ctx is None:
        return []
    pid, tid, seat_role = ctx

    emitted: list[dict[str, Any]] = []
    for rec in list_commitments(
        status="open", kinds=PENDING_DECISION_CARD_KINDS, limit=None, path=path
    ):
        if rec.get("kind") not in PENDING_DECISION_CARD_KINDS:
            continue
        rec_pid = str(rec.get("project_id") or "").strip()
        if not rec_pid or rec_pid != pid:
            continue
        rec_tid = str(rec.get("thread_id") or "").strip()
        if not rec_tid or rec_tid != tid:
            continue
        roles = _normalize_roles_list(rec.get("roles"))
        if not roles or seat_role not in roles:
            continue
        scope = _normalize_scope_token(rec.get("scope"))
        if scope not in VALID_DECISION_SCOPES:
            continue
        emitted.append(
            {
                "commitment_id": str(rec.get("id") or "").strip(),
                "card_key": str(rec.get("card_key") or "").strip(),
                "title": str(rec.get("title") or "").strip(),
                "urgency": _bounded_text(rec.get("urgency"), _DECISION_URGENCY_MAX),
                "scope": scope,
                "deadline": _normalize_deadline(rec.get("deadline")),
                "reply_route": _bounded_text(rec.get("reply_route"), _DECISION_REPLY_ROUTE_MAX),
                "project_id": pid,
                "roles": list(roles),
            }
        )
    emitted.sort(key=lambda item: item["commitment_id"])
    return emitted


# ---------------------------------------------------------------------------
# Auto Decision-Card Mode (pure helpers)
# ---------------------------------------------------------------------------


DEFAULT_AUTO_DECIDE_TIMEOUT_SEC = 600


def format_auto_decision_reply(
    title: str,
    recommended_reply_text: str,
    *,
    timeout_sec: int = DEFAULT_AUTO_DECIDE_TIMEOUT_SEC,
    api_action_skipped: bool = False,
    api_action_path: str = "",
) -> str:
    """Render the decision reply posted when a card's deadline expires.

    The text is the *only* thing the sweep ever delivers: auto-decide never
    performs the recommended option's ``api_action``. When the recommended
    option carried an ``api_action``, the reply explicitly notes that the
    endpoint was not executed so the receiving agent is never misled.
    """
    clean_title = str(title or "").strip()
    clean_reply = str(recommended_reply_text or "").strip()
    try:
        total = max(0, int(timeout_sec))
    except (TypeError, ValueError):
        total = DEFAULT_AUTO_DECIDE_TIMEOUT_SEC
    if total >= 60 and total % 60 == 0:
        age_label = f"{total // 60}m"
    elif total >= 60:
        age_label = f"{total // 60}m {total % 60}s"
    else:
        age_label = f"{total}s"
    if api_action_skipped:
        if is_tier3_or_destructive_api_action(api_action_path):
            return (
                f"Decision ({clean_title}): {clean_reply} "
                f"[Auto-selected after {age_label} — Tier-3 api_action not auto-executed; confirm manually]"
            )
        return (
            f"Decision ({clean_title}): {clean_reply} "
            f"[Auto-selected after {age_label} — api_action not auto-executed; run manually if needed]"
        )
    return f"Decision ({clean_title}): {clean_reply} [Auto-selected after {age_label}]"


_TIER3_API_ACTION_PREFIXES = (
    "/api/fleet/apply",
    "/api/fleet/policy",
    "/api/den-lead",
    "/api/server/restart",
    "/api/permissions",
)
_TIER3_API_ACTION_SUBSTRINGS = ("/failover", "/delete", "/purge")


def is_tier3_or_destructive_api_action(api_path: str) -> bool:
    """True when ``api_path`` is a Tier-3 / destructive endpoint auto-decide must never call."""
    clean = str(api_path or "").strip().lower()
    if not clean:
        return False
    # A trailing slash (or query string) is not an escape hatch.
    clean = clean.split("?", 1)[0].rstrip("/")
    if not clean:
        return False
    if any(clean.startswith(prefix) for prefix in _TIER3_API_ACTION_PREFIXES):
        return True
    return any(marker in clean for marker in _TIER3_API_ACTION_SUBSTRINGS)


def resolve_live_leaf_thread_id(thread_id: str, *, srv: Any = None) -> str:
    """Resolve a possibly-rotated thread id to its live terminal leaf thread id.

    Returns the normalized ``thread_id`` when the shift never rotated, ``""``
    when it rotated to a thread that is not live (or cannot be found), and the
    leaf id otherwise. ``srv`` is the ``server`` module, passed lazily so this
    module keeps zero top-level imports of ``server``/``thread_rotation``.
    """
    raw = str(thread_id or "").strip()
    if not raw:
        return ""

    leaf = None
    resolver = getattr(srv, "_resolve_live_shift_leaf_for_session", None) if srv is not None else None
    if callable(resolver):
        try:
            leaf = resolver(raw)
        except Exception:
            return ""
    if not isinstance(leaf, dict):
        try:
            import thread_rotation  # lazy: sibling module, optional dependency
        except ImportError:
            return raw
        try:
            leaf = thread_rotation.resolve_live_shift_leaf(raw, srv=srv)
        except Exception:
            return ""
        if not isinstance(leaf, dict):
            return ""

    target_id = str(leaf.get("target_id") or "").strip()
    if leaf.get("is_live"):
        return target_id or raw
    # Rotated but dead/unavailable: an explicit "" tells the sweep to skip.
    if leaf.get("rotated"):
        return ""
    return target_id or raw


def find_due_auto_decide_cards(
    *,
    timeout_sec: int = DEFAULT_AUTO_DECIDE_TIMEOUT_SEC,
    now: Any = None,
    path: Any = None,
) -> list[dict[str, Any]]:
    """Return open cards whose recommended option may now be auto-selected, oldest first.

    wp-36c.8 fail-closed guard: records whose authority ``scope`` is
    ``human`` -- or any malformed token that cannot be proven routine -- are
    never returned; only unset (legacy) and ``routine`` scopes qualify.
    """
    try:
        window = max(0, int(timeout_sec))
    except (TypeError, ValueError):
        window = DEFAULT_AUTO_DECIDE_TIMEOUT_SEC

    if now is None:
        now_epoch = datetime.datetime.now(datetime.timezone.utc).timestamp()
    elif isinstance(now, datetime.datetime):
        now_dt = now if now.tzinfo else now.replace(tzinfo=datetime.timezone.utc)
        now_epoch = now_dt.timestamp()
    elif isinstance(now, str):
        parsed_now = _parse_iso_epoch(now)
        now_epoch = (
            parsed_now
            if parsed_now is not None
            else datetime.datetime.now(datetime.timezone.utc).timestamp()
        )
    else:
        try:
            now_epoch = float(now)
        except (TypeError, ValueError):
            now_epoch = datetime.datetime.now(datetime.timezone.utc).timestamp()

    due: list[dict[str, Any]] = []
    for rec in list_commitments(status="open", kinds=AUTO_DECIDE_CARD_KINDS, limit=None, path=path):
        if rec.get("kind") not in AUTO_DECIDE_CARD_KINDS:
            continue
        if not _scope_allows_auto_decide(rec):
            continue
        meta = rec.get("meta")
        if not isinstance(meta, dict):
            continue
        if not str(meta.get("recommended_option_id") or "").strip():
            continue
        if not (
            str(meta.get("recommended_reply_text") or "").strip()
            or str(meta.get("recommended_label") or "").strip()
        ):
            continue
        if (
            meta.get("auto_decide_cancelled")
            or meta.get("auto_decided_at")
            or meta.get("auto_decide_in_flight")
        ):
            continue
        if not str(rec.get("thread_id") or "").strip():
            continue
        created_epoch = _parse_iso_epoch(rec.get("created_at"))
        if created_epoch is None:
            continue
        if (now_epoch - created_epoch) >= window:
            due.append(rec)

    due.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
    return due


def claim_auto_decide(
    commitment_id: str,
    *,
    path: Any = None,
) -> dict[str, Any] | None:
    """Atomically claim an open card commitment for auto-decide delivery.

    Runs under ``_LEDGER_LOCK`` so a concurrent manual reply, option click, or
    dismiss cannot race with the sweep's delivery. Persisting
    ``auto_decide_in_flight`` *before* delivery also prevents duplicate posts
    if the post-delivery ledger write later fails with an ``OSError``.

    Re-checks the wp-36c.8 guards inside the lock: only interactive card
    kinds (:data:`AUTO_DECIDE_CARD_KINDS`) may ever be claimed, and a
    ``human``-scoped or malformed-scope record can never be claimed even if
    a sweep bug ever listed it -- the guards hold at the one atomic delivery
    point.
    """
    cid = str(commitment_id or "").strip()
    if not cid:
        return None
    target = resolve_ledger_path(path)
    with _LEDGER_LOCK:
        records = _load_reconciled_unlocked(target)
        rec = records.get(cid)
        if not isinstance(rec, dict) or rec.get("status") != "open":
            return None
        if rec.get("kind") not in AUTO_DECIDE_CARD_KINDS:
            # M1 review fix: commitments, bridge memos and dispatch cards are
            # never auto-decided, whatever a buggy sweep might pass in.
            return None
        if not _scope_allows_auto_decide(rec):
            return None
        meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
        if (
            meta.get("auto_decide_cancelled")
            or meta.get("auto_decided_at")
            or meta.get("auto_decide_in_flight")
        ):
            return None
        try:
            return update_commitment(
                cid,
                meta={
                    "auto_decide_in_flight": True,
                    "auto_decide_claimed_at": _now_iso_utc(),
                },
                path=target,
            )
        except (LookupError, ValueError, OSError):
            return None


def release_auto_decide_claim(
    commitment_id: str,
    *,
    path: Any = None,
) -> bool:
    """Release an ``auto_decide_in_flight`` claim when delivery did not succeed."""
    cid = str(commitment_id or "").strip()
    if not cid:
        return False
    target = resolve_ledger_path(path)
    with _LEDGER_LOCK:
        records = _load_reconciled_unlocked(target)
        rec = records.get(cid)
        if not isinstance(rec, dict) or rec.get("status") != "open":
            return False
        meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
        if not meta.get("auto_decide_in_flight"):
            return False
        try:
            update_commitment(cid, meta={"auto_decide_in_flight": False}, path=target)
            return True
        except (LookupError, ValueError, OSError):
            return False


def cancel_auto_decide_for_thread(
    thread_id: str,
    *,
    reason: str = "manual_reply",
    srv: Any = None,
    path: Any = None,
) -> list[dict[str, Any]]:
    """Cancel pending auto-decide for every open card targeting ``thread_id``.

    When ``srv`` is provided, open cards emitted on a pre-rotation ancestor
    whose live leaf resolves to ``thread_id`` are also cancelled so a manual
    reply on the live leaf always cancels rotated cards.

    The commitment keeps ``status="open"``: a human replying is not necessarily a
    card decision (short replies like "Yes"/"No" must stay non-resolving), but the
    card must never be auto-decided behind them.
    """
    want_thread = str(thread_id or "").strip()
    if not want_thread:
        return []

    target = resolve_ledger_path(path)
    cancelled: list[dict[str, Any]] = []
    leaf_cache: dict[str, str] = {}
    with _LEDGER_LOCK:
        candidates = list_commitments(
            status="open",
            kinds=AUTO_DECIDE_CARD_KINDS,
            thread_id=want_thread if srv is None else None,
            limit=None,
            path=target,
        )
        for rec in candidates:
            if rec.get("kind") not in AUTO_DECIDE_CARD_KINDS:
                continue
            rec_tid = str(rec.get("thread_id") or "").strip()
            if rec_tid != want_thread:
                if srv is None or not rec_tid:
                    continue
                if rec_tid not in leaf_cache:
                    leaf_cache[rec_tid] = resolve_live_leaf_thread_id(rec_tid, srv=srv)
                if leaf_cache[rec_tid] != want_thread:
                    continue
            meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
            if meta.get("auto_decide_cancelled") is True:
                continue
            try:
                updated = update_commitment(
                    rec["id"],
                    meta={
                        "auto_decide_cancelled": True,
                        "auto_decide_cancel_reason": str(reason or "manual_reply"),
                        "auto_decide_cancelled_at": _now_iso_utc(),
                    },
                    path=target,
                )
            except (LookupError, ValueError, OSError):
                continue
            cancelled.append(updated)
    return cancelled


# Bridge message kinds that represent work a human or agent still owes.
BRIDGE_WORK_KINDS = frozenset({"request", "bug_report", "handoff", "question"})
# Day-0 automated-noise subject filters shared by task_ledger and task_recovery.
BRIDGE_IGNORE_SUBJ_PREFIXES = (
    "graceful server restart",
    "quick dedup",
    "duplicate bead",
    "reopen ",
    "read-only audit:",
)
BRIDGE_IGNORE_SUBJ_CONTAINS = ("incident watch",)

# Clock-stamped or server-emitted operational Pulse notices (e.g.,
# "3:30 AM PT Pulse lock_drain active (grace 3:33 AM PT)",
# "Pulse 4:00 AM lock_drain active", "6:30 AM PT Pulse checkpoint complete",
# "Graceful Server Restart Requested (2 active runs)").
_PULSE_CLOCK_NOTICE_RE = re.compile(
    r"(?:"
    r"\bpulse\s+\d{1,2}:\d{2}(?:\s*(?:am|pm))?(?:\s+[a-z]{2,4})?\s+(?:lock[_ -]?drain|checkpoint|wind[_ -]?down)\b"
    r"|\b\d{1,2}:\d{2}(?:\s*(?:am|pm))?(?:\s+[a-z]{2,4})?\s+pulse\s+(?:lock[_ -]?drain|checkpoint|wind[_ -]?down)\b"
    r"|^\s*pulse\s+(?:lock[_ -]?drain|checkpoint|wind[_ -]?down|auto[- ]?resume)\s+"
    r"(?:active|started|starting|entered|triggered|complete|completed|finished|skipped|window|grace|notice)\s*(?:\(|$)"
    r"|\bgraceful\s+server\s+restart\s+requested\b"
    r")",
    re.IGNORECASE,
)
_PULSE_FYI_SUBJ_RE = re.compile(
    r"\bpulse\s+(?:lock[_ -]?drain|checkpoint|wind[_ -]?down|auto[- ]?resume)\b",
    re.IGNORECASE,
)
_FYI_EXPLICIT_WORK_RE = re.compile(
    r"(?:"
    r"\baction\s+required\b"
    r"|\bfollow[- ]?up\s+required\b"
    r"|\btodo\s*:"
    r"|\bplease\s+(?!note\b|disregard\b|ignore\b)[a-z]{3,}\b"
    r"|\b(?:can|could|would)\s+you\s+[a-z]{3,}\b"
    r"|\bneeds?\s+(?:a\s+)?(?:fix|fixing|bead|review|patch|patching|update|updating|investigation|investigating|triage|attention)\b"
    r"|\b(?:fix\s+it|fix\s+this|file\s+a\s+bead|create\s+a\s+bead|open\s+a\s+bead)\b"
    r")",
    re.IGNORECASE,
)


def is_pulse_notice_subject(subject: str, *, bridge_kind: str = "") -> bool:
    """True when ``subject`` is an operational Pulse lock_drain/checkpoint notice.

    Real ``bug_report`` and ``question`` memos about Pulse (e.g.,
    ``"Pulse lock_drain active for 20 minutes"`` or ``"Pulse checkpoint restart loop"``)
    are preserved; operational ``fyi`` notices and server-emitted restart/clock notices
    are excluded.
    """
    text = re.sub(r"\s+", " ", str(subject or "")).strip().lower()
    if not text:
        return False
    norm_kind = str(bridge_kind or "").strip().lower()
    if norm_kind in ("bug_report", "question"):
        return "graceful server restart requested" in text
    if norm_kind == "fyi":
        return bool(_PULSE_FYI_SUBJ_RE.search(text) or _PULSE_CLOCK_NOTICE_RE.search(text))
    return bool(_PULSE_CLOCK_NOTICE_RE.search(text))


def fyi_explicitly_requests_work(subject: str, body: str = "") -> bool:
    """True when a non-Pulse ``kind == 'fyi'`` memo explicitly requests work."""
    blob = f"{subject or ''}\n{body or ''}"
    return bool(_FYI_EXPLICIT_WORK_RE.search(blob))


def is_non_actionable_bridge_fyi(kind: str, subject: str, body: str = "") -> bool:
    """True for informational/cheer ``kind == 'fyi'`` memos that do not request work."""
    norm_kind = str(kind or "").strip().lower()
    if norm_kind != "fyi":
        return False
    if is_pulse_notice_subject(subject, bridge_kind="fyi"):
        return True
    return not fyi_explicitly_requests_work(subject, body)


def is_noise_bridge_subject(subject: str, *, bridge_kind: str = "") -> bool:
    """Canonical Day-0 + Pulse operational noise subject check."""
    text = re.sub(r"\s+", " ", str(subject or "")).strip().lower()
    if not text:
        return True
    if is_pulse_notice_subject(text, bridge_kind=bridge_kind):
        return True
    if any(text.startswith(prefix) for prefix in BRIDGE_IGNORE_SUBJ_PREFIXES):
        return True
    return any(token in text for token in BRIDGE_IGNORE_SUBJ_CONTAINS)


def is_excluded_bridge_message(kind: str, subject: str, body: str = "") -> bool:
    """True when a Bridge memo should never be auto-recovered into a drop or Bead."""
    norm_kind = str(kind or "").strip().lower()
    if is_noise_bridge_subject(subject, bridge_kind=norm_kind):
        return True
    if norm_kind in BRIDGE_WORK_KINDS:
        return False
    if norm_kind == "fyi":
        return is_non_actionable_bridge_fyi(norm_kind, subject, body)
    return True


def capture_bridge_message(record: dict[str, Any], *, path: Any = None) -> dict[str, Any] | None:
    """Record an un-beaded Bridge memo/dispatch; return ``None`` if already beaded or excluded."""
    if not isinstance(record, dict):
        return None
    bridge_id = str(record.get("id") or "").strip()
    if not bridge_id:
        return None

    _, explicit_beads = _normalize_bead_ids("", record.get("bead_ids"))
    ref_beads = extract_bead_ids(record.get("refs") or [])
    subject = str(record.get("subject") or "").strip()
    body = str(record.get("body") or "").strip()
    bridge_kind = str(record.get("kind") or "").strip().lower()
    subj_beads = extract_bead_ids(subject)
    if explicit_beads or ref_beads or subj_beads:
        return None
    if is_pulse_notice_subject(subject, bridge_kind=bridge_kind):
        return None
    if bridge_kind and is_non_actionable_bridge_fyi(bridge_kind, subject, body):
        return None

    mode = str(record.get("mode") or "inbox").strip().lower()
    kind = "bridge_dispatch" if mode == "dispatch" else "bridge_memo"
    meta: dict[str, Any] = {}
    if record.get("from_project_name"):
        meta["from_project_name"] = str(record.get("from_project_name")).strip()
    if record.get("from_alpha_handle"):
        meta["from_alpha_handle"] = str(record.get("from_alpha_handle")).strip()
    if bridge_kind:
        meta["bridge_kind"] = bridge_kind

    return record_commitment(
        title=subject or "Bridge memo",
        kind=kind,
        summary=body,
        project_id=str(record.get("to_project_id") or "").strip(),
        thread_id=str(record.get("to_thread_id") or "").strip(),
        source_id=bridge_id,
        bridge_id=bridge_id,
        meta=meta,
        path=path,
    )


def reconcile_bridge_reply(
    bridge_id: str,
    *,
    reply_text: str = "",
    status: str = "",
    bead_ids: Any = None,
    project_id: str = "",
    path: Any = None,
) -> list[dict[str, Any]]:
    """Resolve open Bridge commitments when a reply links Beads or completes them."""
    bid = str(bridge_id or "").strip()
    if not bid:
        return []

    _, explicit_beads = _normalize_bead_ids("", bead_ids)
    extracted_beads = extract_bead_ids(reply_text)
    _, linked_beads = _normalize_bead_ids("", explicit_beads + extracted_beads)
    norm_status = str(status or "").strip().lower()

    if not linked_beads and norm_status not in RESOLVED_BRIDGE_STATUSES:
        return []

    candidates = list_commitments(
        project_id=str(project_id).strip() if project_id else None,
        status="open",
        limit=500,
        path=path,
    )
    resolution = str(reply_text or status or "replied").strip()[:240]
    updated_records: list[dict[str, Any]] = []
    for rec in candidates:
        if rec.get("bridge_id") == bid or rec.get("source_id") == bid:
            updated = update_commitment(
                rec["id"],
                status="resolved",
                bead_ids=linked_beads or None,
                resolution=resolution,
                path=path,
            )
            updated_records.append(updated)
    return updated_records


# ---------------------------------------------------------------------------
# Compaction brief hardening helpers
# ---------------------------------------------------------------------------


def is_automated_noise_turn(item_or_text: Any, *, sender: str | None = None) -> bool:
    """Return ``True`` for automated wake/callback turns rather than human turns."""
    candidates: list[Any] = []
    explicit_human = False
    if isinstance(item_or_text, dict):
        explicit_human = item_or_text.get("explicit_human") is True
        if sender is not None:
            candidates.append(sender)
        candidates.append(item_or_text.get("sender_type"))
        candidates.append(item_or_text.get("sender"))
        text = str(item_or_text.get("text") or item_or_text.get("content") or "")
    else:
        if sender is not None:
            candidates.append(sender)
        text = str(item_or_text or "")

    for cand in candidates:
        norm_sender = str(cand or "").strip().lower()
        if norm_sender in AUTOMATED_NOISE_SENDERS:
            return True

    if explicit_human:
        return False

    stripped_lower = text.lstrip().lower()
    return any(stripped_lower.startswith(prefix.lower()) for prefix in AUTOMATED_NOISE_PREFIXES)


def strip_markup_boilerplate(text: str) -> str:
    """Remove HTML/SVG fenced blocks and style/script tags, preserving plain text."""
    raw = "" if text is None else str(text)
    if not raw.strip():
        return ""

    cleaned = _STYLE_SCRIPT_RE.sub("", raw)
    cleaned = _CLOSED_MARKUP_FENCE_RE.sub("", cleaned)
    cleaned = _UNCLOSED_MARKUP_FENCE_RE.sub("", cleaned)
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned).strip()
    if cleaned:
        return cleaned

    # Fallback for pure-HTML/SVG responses so their text summary is not lost.
    fallback = re.sub(r"(?m)^[ \t]*`{3,}[^\n]*$", "", raw)
    fallback = _STYLE_SCRIPT_RE.sub(" ", fallback)
    fallback = _TAG_STRIP_RE.sub(" ", fallback)
    fallback = html.unescape(fallback)
    lines = [_HORIZONTAL_WS_RE.sub(" ", ln).strip() for ln in fallback.replace("\r\n", "\n").splitlines()]
    fallback = "\n".join(ln for ln in lines if ln)
    return _MULTI_BLANK_RE.sub("\n\n", fallback).strip()


def flatten_prior_compaction_summary(raw_summary: str, *, max_chars: int = 600) -> str:
    """Strip headers, metadata bullets, and stale anchors; flatten nested summaries."""
    raw = "" if raw_summary is None else str(raw_summary)
    if not raw.strip():
        return ""

    lines = raw.replace("\r\n", "\n").splitlines()
    out_lines: list[str] = []
    in_header_meta = True
    skip_section = False

    anchor_lower = ZERO_DROP_ANCHOR_HEADING.lower()
    cmt_lower = UNBEADED_COMMITMENTS_HEADING.lower()

    for line in lines:
        stripped = line.strip()
        stripped_lower = stripped.lower()

        if in_header_meta:
            if not stripped:
                continue
            if stripped_lower.startswith("# compacted context"):
                continue
            if _COMPACTED_META_RE.match(stripped):
                continue
            in_header_meta = False

        if stripped_lower.startswith(anchor_lower) or stripped_lower.startswith(cmt_lower):
            skip_section = True
            continue

        if skip_section:
            if not stripped or stripped.startswith("- "):
                continue
            if stripped == "---":
                skip_section = False
                continue
            # Any non-bullet, non-blank line (another heading or trailing prose)
            # terminates the skipped anchor section and is kept normally.
            skip_section = False
            if _PRIOR_SUMMARY_HEADING_RE.match(stripped):
                continue
            out_lines.append(line)
            continue

        if _PRIOR_SUMMARY_HEADING_RE.match(stripped):
            continue

        out_lines.append(line)

    result = _MULTI_BLANK_RE.sub("\n\n", "\n".join(out_lines)).strip()
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 600
    if limit <= 0:
        return ""
    if len(result) <= limit:
        return result
    if limit <= 3:
        return result[:limit]
    return result[: limit - 3].rstrip() + "..."


def build_zero_drop_anchor(
    *,
    open_beads: Any = None,
    unread_inbox: Any = None,
    open_commitments: Any = None,
) -> str:
    """Render both Zero-Drop Anchor markdown sections from live snapshot lists."""
    anchor_lines = [ZERO_DROP_ANCHOR_HEADING]

    beads_list = list(open_beads) if isinstance(open_beads, (list, tuple)) else []
    if beads_list:
        for bead in beads_list[:15]:
            if not isinstance(bead, dict):
                continue
            status = str(bead.get("status") or "open").strip()
            pri = bead.get("priority")
            pri_str = f"P{pri}" if pri is not None and str(pri).strip() != "" else "P?"
            bid = str(bead.get("id") or "?").strip()
            title = str(bead.get("title") or "").strip()
            anchor_lines.append(f"- [{status}|{pri_str}] {bid}: {title}")
    else:
        anchor_lines.append("- Beads: none open")

    inbox_list = list(unread_inbox) if isinstance(unread_inbox, (list, tuple)) else []
    if inbox_list:
        for msg in inbox_list[:10]:
            if not isinstance(msg, dict):
                continue
            mode = str(msg.get("mode") or "inbox").strip()
            mid = str(msg.get("id") or "?").strip()
            sender = str(
                msg.get("from_alpha_handle")
                or msg.get("from_project_name")
                or msg.get("from_project_id")
                or "unknown"
            ).strip()
            subject = str(msg.get("subject") or "").strip()
            anchor_lines.append(f"- [{mode}] {mid} ({sender}): {subject}")
    else:
        anchor_lines.append("- Unread Bridge Inbox: 0")

    cmt_lines = [UNBEADED_COMMITMENTS_HEADING]
    cmt_list = list(open_commitments) if isinstance(open_commitments, (list, tuple)) else []
    rendered_cmts = 0
    for cmt in cmt_list[:15]:
        if not isinstance(cmt, dict):
            continue
        ckind = str(cmt.get("kind") or "commitment").strip()
        cid = str(cmt.get("id") or "?").strip()
        ctitle = str(cmt.get("title") or "").strip()
        extras: list[str] = []
        if cmt.get("thread_id"):
            extras.append(f"thread={cmt['thread_id']}")
        if cmt.get("bridge_id"):
            extras.append(f"bridge={cmt['bridge_id']}")
        elif cmt.get("card_key"):
            extras.append(f"card={cmt['card_key']}")
        suffix = f" ({', '.join(extras)})" if extras else ""
        cmt_lines.append(f"- [{ckind}] {cid}: {ctitle}{suffix}")
        rendered_cmts += 1
    if rendered_cmts == 0:
        cmt_lines.append("- None")

    return "\n".join(anchor_lines) + "\n\n" + "\n".join(cmt_lines)


def apply_budget_preserving_anchor(
    body_text: str,
    anchor_text: str,
    *,
    max_chars: int | None = None,
) -> str:
    """Combine body and anchor, clipping only ``body_text`` when over budget.

    Zero-Drop guarantee: ``anchor_text`` is never clipped, even if ``anchor_text``
    alone exceeds ``max_chars`` (in which case ``body_text`` is dropped and
    ``anchor_text`` is returned intact).
    """
    body = "" if body_text is None else str(body_text).rstrip()
    anchor = "" if anchor_text is None else str(anchor_text).strip()

    if not anchor:
        if max_chars is None:
            return body
        try:
            limit = int(max_chars)
        except (TypeError, ValueError):
            return body
        if limit <= 0:
            return ""
        if len(body) <= limit:
            return body
        return (body[: limit - 3].rstrip() + "...") if limit > 3 else body[:limit]

    if not body:
        return anchor

    combined = body + "\n\n" + anchor
    if max_chars is None:
        return combined
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        return combined
    if len(combined) <= limit:
        return combined

    room = limit - len(anchor) - 2
    if room < 20:
        return anchor
    clipped_body = body[: room - 3].rstrip() + "..."
    return clipped_body + "\n\n" + anchor


def scope_durable_snapshot_commitments(
    records: Any,
    *,
    project_id: str = "",
    thread_id: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split one scoped commitment snapshot into manifest-generic and anchor lists.

    Pure and read-only: it never writes the ledger and never consults the live
    server. ``records`` is the raw open-commitment list of a durable snapshot
    (:func:`collect_scoped_durable_snapshot`, or a caller-supplied snapshot
    dict); ``project_id`` / ``thread_id`` are the seat's trusted identity from
    session meta -- never from record fields.

    Returns ``(generic, anchor)``:

    * ``generic`` -- the records the wp-4y0.48 bootstrap manifest may carry as
      plain commitment ids. Interactive decision records (``action_card`` /
      ``decision_card``) never ride it: an eligible scoped decision reaches the
      seat only through the wp-36c.8 ``collect_pending_decisions`` producer, so
      a wrong-role or foreign decision id can never leak through the generic id
      list -- even when it was supplied in the snapshot.
    * ``anchor`` -- ``generic`` plus genuinely legacy *unscoped* decision
      records: origin ``thread_id`` exactly the trusted thread, project
      compatible (the record states the trusted project, or is projectless),
      scope unset and no explicit roles. A scoped record -- an explicit
      authority scope (including ``human`` or a malformed token) or explicit
      roles -- never surfaces here: it belongs only on the gated
      ``collect_pending_decisions`` producer path. Role-gated and foreign-
      origin decision records never surface in the rendered anchor, and an
      unscoped decision is never gathered project-wide.

    Conflict rules (fail closed -- a record whose identity cannot be proven
    against the trusted seat is dropped):

    * with a trusted project, a record must state exactly that project, or be
      projectless and originate from the trusted thread;
    * without a trusted project (projectless seat), a record must be
      projectless and thread-exact -- a nonempty pid is a foreign conflict
      even when the thread is exact;
    * a decision record rides the anchor only when genuinely legacy: unset
      scope, no roles, thread-exact and project-compatible as above;
    * with neither trusted project nor trusted thread, nothing is accepted.
    """
    pid = str(project_id or "").strip()
    tid = str(thread_id or "").strip()
    generic: list[dict[str, Any]] = []
    anchor: list[dict[str, Any]] = []
    if (not pid and not tid) or not isinstance(records, (list, tuple)):
        return generic, anchor
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec_pid = str(rec.get("project_id") or "").strip()
        rec_tid = str(rec.get("thread_id") or "").strip()
        if _normalize_kind(rec.get("kind")) in PENDING_DECISION_CARD_KINDS:
            # Interactive decision record: only a GENUINELY legacy record
            # survives for the rendered anchor -- thread-exact, project-
            # compatible (the record states the trusted project, or is
            # projectless; a projectless seat never accepts a nonempty pid),
            # scope unset and no explicit roles. Any scoped record (an
            # explicit -- human or malformed -- scope, or explicit roles)
            # belongs only on the gated producer path; the generic id list
            # never carries a decision record either way.
            if (
                tid
                and rec_tid == tid
                and (not rec_pid or rec_pid == pid)
                and not _normalize_scope_token(rec.get("scope"))
                and not _normalize_roles_list(rec.get("roles"))
            ):
                anchor.append(rec)
            continue
        if pid:
            if rec_pid and rec_pid != pid:
                continue  # a foreign project's record
            if not rec_pid and not (tid and rec_tid == tid):
                continue  # a projectless record must originate from this thread
        else:
            if rec_pid or rec_tid != tid:
                continue  # projectless seat: projectless + thread-exact only
        generic.append(rec)
        anchor.append(rec)
    return generic, anchor


def scope_durable_snapshot_beads(records: Any, *, project_id: str = "") -> list[dict[str, Any]]:
    """Trusted-provenance fence for one scoped snapshot bead list.

    Pure and read-only. A bead row rides the wp-4y0.48 bootstrap manifest or
    the rendered anchor only when its stated provenance -- the row's
    ``project_id`` -- is exactly the seat's trusted project id.

    This is the enforcement half of the trusted internal snapshot contract
    documented on :func:`collect_scoped_durable_snapshot`: the scoped gather
    probes under a trusted project binding and stamps every row it returns
    with that project id, so gathered rows always pass. Externally supplied
    snapshot rows carry no provenance of their own -- one that conflicts with
    the trusted seat, or is missing entirely, is rejected (fail closed) -- and
    without a trusted project id no bead row is accepted at all.
    """
    pid = str(project_id or "").strip()
    out: list[dict[str, Any]] = []
    if not pid or not isinstance(records, (list, tuple)):
        return out
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec_pid = str(rec.get("project_id") or "").strip()
        if rec_pid != pid:
            continue  # conflicting or missing provenance: fail closed
        out.append(rec)
    return out


def _trusted_project_binding_roots(project: Any) -> list[str]:
    """Absolute binding roots of one project record: its root plus extra_dirs.

    ``root_cwd`` (or the legacy ``cwd`` alias) is the trusted project root;
    every ``extra_dirs`` entry with an absolute ``path``/``dir`` is an allowed
    worktree binding (the team's git-worktree parent folders). Relative or
    unparseable entries are skipped -- provenance is never guessed.
    """
    proj = project if isinstance(project, dict) else {}
    roots: list[str] = []
    for key in ("root_cwd", "cwd"):
        val = str(proj.get(key) or "").strip()
        if val:
            roots.append(val)
    extra = proj.get("extra_dirs")
    if isinstance(extra, (list, tuple)):
        for entry in extra:
            if isinstance(entry, str):
                val = entry.strip()
            elif isinstance(entry, dict):
                val = str(entry.get("path") or entry.get("dir") or "").strip()
            else:
                continue
            if not val:
                continue
            try:
                if not pathlib.PurePath(val).is_absolute():
                    continue
            except (TypeError, ValueError):
                continue
            roots.append(val)
    return roots


def _cwd_within_trusted_project_binding(cwd: str, project: Any) -> bool:
    """True when ``cwd`` resolves inside the project's trusted binding roots.

    Component-wise containment on resolved, case-normalised paths (the same
    pattern as ``projects.infer_project_id_for_cwd``): never a string prefix,
    so a sibling directory whose name merely starts with a binding root does
    not match. Any resolution failure returns False (fail closed).
    """
    cwd_raw = str(cwd or "").strip()
    if not cwd_raw:
        return False
    try:
        cwd_norm = os.path.normcase(os.path.realpath(cwd_raw))
    except (OSError, ValueError):
        return False
    if not cwd_norm:
        return False
    for root in _trusted_project_binding_roots(project):
        try:
            root_norm = os.path.normcase(os.path.realpath(root))
        except (OSError, ValueError):
            continue
        if not root_norm:
            continue
        try:
            common = os.path.commonpath([cwd_norm, root_norm])
        except ValueError:
            continue  # different drives or mixed abs/rel: never a match
        if common == root_norm:
            return True
    return False


def _probe_open_beads(srv: Any, target_cwd: str) -> list[dict[str, Any]]:
    """Fail-open open-beads probe for one cwd; shared by both snapshot gathers."""
    open_beads: list[dict[str, Any]] = []
    if not target_cwd:
        return open_beads
    try:
        import beads_store

        if beads_store.has_beads_dir(target_cwd):
            raw_beads = None
            fleet_fn = getattr(srv, "_list_beads_for_fleet", None) if srv is not None else None
            if callable(fleet_fn):
                raw_beads = fleet_fn(target_cwd)
            else:
                client = beads_store.BeadsClient(allowed_roots=[target_cwd], timeout=2.0)
                res = client.list_beads(target_cwd)
                if isinstance(res, dict) and res.get("ok"):
                    raw_beads = res.get("beads")
            if isinstance(raw_beads, list):
                open_beads = [
                    b
                    for b in raw_beads
                    if isinstance(b, dict)
                    and str(b.get("status") or "").strip().lower() in ("open", "in_progress", "blocked")
                ]
    except Exception:
        open_beads = []
    return open_beads


def _probe_unread_inbox(srv: Any, pid: str) -> list[dict[str, Any]]:
    """Fail-open unread Project Inbox probe for one project; shared by both gathers."""
    unread_inbox: list[dict[str, Any]] = []
    if not pid:
        return unread_inbox
    try:
        bridge_mod = getattr(srv, "_bridge", None) if srv is not None else None
        if bridge_mod is None:
            import bridge as bridge_mod
        items = bridge_mod.list_inbox(pid, status="unread", limit=10)
        if isinstance(items, list):
            unread_inbox = [m for m in items if isinstance(m, dict)]
    except Exception:
        unread_inbox = []
    return unread_inbox


def collect_live_durable_snapshot(
    *,
    srv: Any = None,
    project_id: str = "",
    cwd: str = "",
    thread_id: str = "",
    ledger_path: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    """Read-only snapshot of the live durable state behind the Zero-Drop Anchor.

    Gathers exactly what :func:`collect_live_anchor_for_session` renders -- the
    open beads for the project cwd, the unread Project Inbox mail and the open
    commitment records -- but returns the structured lists so a consumer (the
    wp-4y0.48 bootstrap manifest) can reuse the same pre-scoped gathering
    instead of parsing rendered anchor text. Commitment scoping is unchanged:
    project-scoped plus this thread's projectless records; a projectless seat
    (Den Lead) only ever sees its own thread's records, never another
    project's. Never writes the ledger, never wakes a session; every probe is
    individually fail-open, so a broken backend simply yields an empty list.
    """
    pid = str(project_id or "").strip()
    target_cwd = str(cwd or "").strip()
    tid = str(thread_id or "").strip()

    if not target_cwd and pid and srv is not None:
        try:
            projects_mod = getattr(srv, "_projects", None)
            if projects_mod is not None:
                proj = projects_mod.get_project(pid) or {}
                target_cwd = str(proj.get("root_cwd") or "").strip()
        except Exception:
            target_cwd = ""

    open_beads = _probe_open_beads(srv, target_cwd)
    unread_inbox = _probe_unread_inbox(srv, pid)

    open_commitments: list[dict[str, Any]] = []
    try:
        merged_cmts: dict[str, dict[str, Any]] = {}
        if pid:
            for rec in list_commitments(project_id=pid, status="open", path=ledger_path):
                merged_cmts[rec["id"]] = rec
            if tid:
                for rec in list_commitments(status="open", thread_id=tid, path=ledger_path):
                    if not rec.get("project_id") or rec.get("project_id") == pid:
                        merged_cmts[rec["id"]] = rec
        elif tid:
            for rec in list_commitments(status="open", thread_id=tid, path=ledger_path):
                merged_cmts[rec["id"]] = rec
        else:
            for rec in list_commitments(status="open", path=ledger_path):
                merged_cmts[rec["id"]] = rec
        open_commitments = list(merged_cmts.values())
    except Exception:
        open_commitments = []

    return {
        "open_beads": open_beads,
        "unread_inbox": unread_inbox,
        "open_commitments": open_commitments,
    }


def collect_scoped_durable_snapshot(
    *,
    srv: Any = None,
    project_id: str = "",
    cwd: str = "",
    thread_id: str = "",
    ledger_path: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    """Trusted-identity-scoped durable snapshot for the bootstrap consumer.

    The wp-4y0.48 counterpart of :func:`collect_live_durable_snapshot`, for
    consumers that must never carry state the seat cannot prove:

    * **fail closed on missing trusted identity** -- with neither a project nor
      a thread the snapshot is empty: the legacy global gathering (every open
      record in the ledger) never reaches a bootstrap consumer;
    * **no projectless cwd-derived ids** -- the beads and inbox probes require
      a trusted project id, so a projectless seat (Den Lead) never carries
      bead/inbox ids derived from its cwd;
    * **cwd provenance is validated against the trusted binding** -- the
      supplied cwd is probed only when it resolves inside the project's
      trusted root or an absolute ``extra_dirs`` worktree binding
      (component-wise containment, never a string prefix, no path guesses);
      on an explicit conflict -- or when no binding proves it -- the gather
      falls back to the trusted root where one exists and otherwise fails
      closed with no cwd-derived beads;
    * **gathered bead rows carry their provenance** -- every row is stamped
      with the project id of the binding it was probed under. That stamp is
      the trusted internal snapshot contract: consumers hold rows to it via
      :func:`scope_durable_snapshot_beads`, so a supplied row that conflicts
      with -- or states no -- trusted project id is rejected;
    * **exact thread scoping when projectless** -- a projectless seat sees only
      its own thread's projectless records;
    * **no arbitrary caps** -- every ``list_commitments`` call passes
      ``limit=None``: the manifest carries every scoped id. The legacy anchor
      rendering keeps its own small bounds, and the legacy gathering keeps the
      200-record default for unmigrated callers.

    Never writes the ledger, never wakes a session; every probe is individually
    fail-open, so a broken backend simply yields an empty list. The rendered
    anchor and the manifest id lists fence the commitment and bead records
    further via :func:`scope_durable_snapshot_commitments` and
    :func:`scope_durable_snapshot_beads`.
    """
    pid = str(project_id or "").strip()
    target_cwd = str(cwd or "").strip()
    tid = str(thread_id or "").strip()

    if not pid and not tid:
        return {"open_beads": [], "unread_inbox": [], "open_commitments": []}

    open_beads: list[dict[str, Any]] = []
    if pid:
        binding: dict[str, Any] = {}
        trusted_root = ""
        try:
            projects_mod = getattr(srv, "_projects", None)
            if projects_mod is not None:
                proj = projects_mod.get_project(pid) or {}
                if isinstance(proj, dict):
                    binding = proj
                    trusted_root = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
        except Exception:
            binding = {}
            trusted_root = ""
        # Probe target is always a trusted binding: the supplied cwd only when
        # it resolves inside the project root or an allowed worktree binding,
        # else the trusted root where one exists (fail closed without it).
        if target_cwd and _cwd_within_trusted_project_binding(target_cwd, binding):
            probe_cwd = target_cwd
        else:
            probe_cwd = trusted_root
        open_beads = [
            dict(bead, project_id=pid) for bead in _probe_open_beads(srv, probe_cwd)
        ]

    unread_inbox = _probe_unread_inbox(srv, pid)

    open_commitments: list[dict[str, Any]] = []
    try:
        merged_cmts: dict[str, dict[str, Any]] = {}
        if pid:
            for rec in list_commitments(project_id=pid, status="open", limit=None, path=ledger_path):
                merged_cmts[rec["id"]] = rec
            if tid:
                for rec in list_commitments(status="open", thread_id=tid, limit=None, path=ledger_path):
                    if not str(rec.get("project_id") or "").strip():
                        merged_cmts[rec["id"]] = rec
        elif tid:
            for rec in list_commitments(status="open", thread_id=tid, limit=None, path=ledger_path):
                if not str(rec.get("project_id") or "").strip():
                    merged_cmts[rec["id"]] = rec
        open_commitments = list(merged_cmts.values())
    except Exception:
        open_commitments = []

    return {
        "open_beads": open_beads,
        "unread_inbox": unread_inbox,
        "open_commitments": open_commitments,
    }


def collect_live_anchor_for_session(
    *,
    srv: Any = None,
    project_id: str = "",
    cwd: str = "",
    thread_id: str = "",
    ledger_path: Any = None,
) -> str:
    """Fail-open zero-token collector for the live Zero-Drop Anchor block."""
    snapshot = collect_live_durable_snapshot(
        srv=srv,
        project_id=project_id,
        cwd=cwd,
        thread_id=thread_id,
        ledger_path=ledger_path,
    )
    return build_zero_drop_anchor(
        open_beads=snapshot["open_beads"],
        unread_inbox=snapshot["unread_inbox"],
        open_commitments=snapshot["open_commitments"],
    )


# ---------------------------------------------------------------------------
# Thin HTTP handler helpers (delegated from server.py)
# ---------------------------------------------------------------------------


def handle_get_commitments(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``GET /api/commitments``."""
    del srv
    if not (path == "/api/commitments" and len(parts) == 2):
        return False

    caller = handler._require_valid_caller()
    if caller is None:
        return True

    project_id = str((query.get("project_id") or [""])[0] or "").strip()
    status = str((query.get("status") or ["open"])[0] or "open").strip()
    kind = str((query.get("kind") or [""])[0] or "").strip()
    thread_id = str((query.get("thread_id") or [""])[0] or "").strip()
    raw_limit = (query.get("limit") or ["200"])[0]
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        limit = 200

    if _is_project_scoped_agent(caller):
        caller_pid = str(caller["project_id"]).strip()
        if project_id and project_id != caller_pid:
            handler._json(
                403,
                {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"},
            )
            return True
        project_id = caller_pid

    try:
        items = list_commitments(
            project_id=project_id or None,
            status=status,
            kind=kind or None,
            thread_id=thread_id or None,
            limit=limit,
        )
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    handler._json(200, {"ok": True, "commitments": items, "count": len(items)})
    return True


def handle_post_commitments(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``POST /api/commitments``."""
    if not (path == "/api/commitments" and len(parts) == 2):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True

    data = payload if isinstance(payload, dict) else {}
    project_id = str(data.get("project_id") or "").strip()

    if _is_project_scoped_agent(caller):
        caller_pid = str(caller["project_id"]).strip()
        if project_id and project_id != caller_pid:
            handler._json(
                403,
                {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"},
            )
            return True
        project_id = caller_pid

    try:
        rec = record_commitment(
            title=data.get("title", ""),
            kind=data.get("kind", "commitment"),
            summary=data.get("summary", ""),
            project_id=project_id,
            thread_id=data.get("thread_id", ""),
            source_id=data.get("source_id", ""),
            card_key=data.get("card_key", ""),
            bridge_id=data.get("bridge_id", ""),
            bead_id=data.get("bead_id", ""),
            bead_ids=data.get("bead_ids"),
            meta=data.get("meta") if isinstance(data.get("meta"), dict) else None,
        )
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    handler._json(201, {"ok": True, "commitment": rec})
    return True


def handle_post_dismiss_card(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``POST /api/commitments/dismiss-card``: resolve one card on one thread."""
    if not (path == "/api/commitments/dismiss-card" and len(parts) == 3):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True
    if caller.get("kind") == "agent" and str(caller.get("tier") or "").strip().lower() in (
        "pup",
        "worker",
        "reviewer",
    ):
        handler._json(
            403,
            {
                "ok": False,
                "code": "pup_forbidden",
                "error": "Pups may not dismiss decision or dispatch cards",
            },
        )
        return True

    data = payload if isinstance(payload, dict) else {}
    thread_id = str(data.get("thread_id") or "").strip()
    title = str(data.get("title") or "").strip()
    card_key = str(data.get("card_key") or "").strip()
    if not thread_id and not card_key:
        handler._json(400, {"ok": False, "error": "thread_id or card_key is required"})
        return True

    project_id = str(data.get("project_id") or "").strip()
    if _is_project_scoped_agent(caller):
        caller_pid = str(caller["project_id"]).strip()
        if project_id and project_id != caller_pid:
            handler._json(
                403,
                {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"},
            )
            return True
        project_id = caller_pid

    try:
        resolved = reconcile_card_decision(
            "",
            project_id=project_id,
            thread_id=thread_id,
            card_key=card_key,
            title=title,
            resolution="dismissed",
            srv=srv,
        )
    except (LookupError, ValueError) as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    handler._json(200, {"ok": True, "resolved": len(resolved)})
    return True


def handle_post_cancel_auto_decide(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``POST /api/commitments/cancel-auto-decide``: cancel pending auto-decide on a thread.

    Used when a human clicks an ``api_action``-only option (no chat reply sent)
    so the clicked card resolves cleanly and any sibling open cards on that
    thread have their auto-decide timer cancelled immediately.
    """
    if not (path == "/api/commitments/cancel-auto-decide" and len(parts) == 3):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True
    if caller.get("kind") == "agent" and str(caller.get("tier") or "").strip().lower() in (
        "pup",
        "worker",
        "reviewer",
    ):
        handler._json(
            403,
            {
                "ok": False,
                "code": "pup_forbidden",
                "error": "Pups may not cancel auto-decide timers",
            },
        )
        return True

    data = payload if isinstance(payload, dict) else {}
    thread_id = str(data.get("thread_id") or "").strip()
    if not thread_id:
        handler._json(400, {"ok": False, "error": "thread_id is required"})
        return True

    project_id = str(data.get("project_id") or "").strip()
    if _is_project_scoped_agent(caller):
        caller_pid = str(caller["project_id"]).strip()
        if project_id and project_id != caller_pid:
            handler._json(
                403,
                {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"},
            )
            return True
        project_id = caller_pid

    reason = str(data.get("reason") or "card_action").strip() or "card_action"
    resolved_count = 0
    if bool(data.get("resolve_card")):
        card_key = str(data.get("card_key") or "").strip()
        title = str(data.get("title") or "").strip()
        resolution = str(data.get("resolution") or "decided").strip() or "decided"
        if card_key or title:
            try:
                resolved = reconcile_card_decision(
                    "",
                    project_id=project_id,
                    thread_id=thread_id,
                    card_key=card_key,
                    title=title,
                    resolution=resolution,
                    srv=srv,
                )
                resolved_count = len(resolved)
            except (LookupError, ValueError):
                resolved_count = 0

    cancelled = cancel_auto_decide_for_thread(thread_id, reason=reason, srv=srv)
    handler._json(
        200,
        {"ok": True, "cancelled": len(cancelled), "resolved": resolved_count},
    )
    return True


def handle_patch_commitments(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``PATCH /api/commitments/<id>``."""
    del path
    if not (len(parts) == 3 and parts[:2] == ["api", "commitments"]):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True

    commitment_id = urllib.parse.unquote(parts[2]).strip()
    if _is_project_scoped_agent(caller):
        existing = get_commitment(commitment_id)
        if existing is None:
            handler._json(404, {"ok": False, "error": "commitment not found"})
            return True
        caller_pid = str(caller["project_id"]).strip()
        if str(existing.get("project_id") or "").strip() != caller_pid:
            handler._json(
                403,
                {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"},
            )
            return True

    data = payload if isinstance(payload, dict) else {}
    try:
        rec = update_commitment(
            commitment_id,
            status=data.get("status") if "status" in data else None,
            bead_id=data.get("bead_id") if "bead_id" in data else None,
            bead_ids=data.get("bead_ids") if "bead_ids" in data else None,
            resolution=data.get("resolution") if "resolution" in data else None,
            summary=data.get("summary") if "summary" in data else None,
            title=data.get("title") if "title" in data else None,
        )
    except LookupError as exc:
        handler._json(404, {"ok": False, "error": str(exc)})
        return True
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    handler._json(200, {"ok": True, "commitment": rec})
    return True


__all__ = [
    "DEFAULT_LEDGER_PATH",
    "LEDGER_PATH_ENV",
    "VALID_KINDS",
    "CARD_KINDS",
    "AUTO_DECIDE_CARD_KINDS",
    "VALID_DECISION_SCOPES",
    "PENDING_DECISION_CARD_KINDS",
    "DEFAULT_AUTO_DECIDE_TIMEOUT_SEC",
    "VALID_STATUSES",
    "ZERO_DROP_ANCHOR_HEADING",
    "UNBEADED_COMMITMENTS_HEADING",
    "AUTOMATED_NOISE_PREFIXES",
    "AUTOMATED_NOISE_SENDERS",
    "resolve_ledger_path",
    "record_commitment",
    "get_commitment",
    "list_commitments",
    "update_commitment",
    "extract_bead_ids",
    "extract_cards_from_text",
    "capture_emitted_cards",
    "reconcile_card_decision",
    "collect_pending_decisions",
    "format_auto_decision_reply",
    "is_tier3_or_destructive_api_action",
    "normalize_card_tier",
    "is_tier3_card",
    "resolve_live_leaf_thread_id",
    "find_due_auto_decide_cards",
    "claim_auto_decide",
    "release_auto_decide_claim",
    "cancel_auto_decide_for_thread",
    "capture_bridge_message",
    "reconcile_bridge_reply",
    "is_automated_noise_turn",
    "strip_markup_boilerplate",
    "flatten_prior_compaction_summary",
    "build_zero_drop_anchor",
    "apply_budget_preserving_anchor",
    "scope_durable_snapshot_commitments",
    "scope_durable_snapshot_beads",
    "collect_live_durable_snapshot",
    "collect_scoped_durable_snapshot",
    "collect_live_anchor_for_session",
    "handle_get_commitments",
    "handle_post_commitments",
    "handle_post_dismiss_card",
    "handle_post_cancel_auto_decide",
    "handle_patch_commitments",
]
