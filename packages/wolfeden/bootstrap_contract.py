#!/usr/bin/env python3
"""Provider-neutral versioned session bootstrap contract (wp-4y0.48 PR1).

One canonical, versioned contract every prompt builder assembles a fresh
seat's bootstrap from -- fresh launch, clear/rotation, failover/failback,
Pulse resume -- so behavioural parity no longer depends on which provider
adapter happens to be driving. The contract is **pure**: stdlib only, no
I/O, no home-state reads or writes, no sibling-module imports beyond the
guarded ``prompt_reminders`` reminder (wp-4y0.46), and no provider knowledge.
Adapter wiring lives in the callers (later PRs of the wp-4y0.48 sequence);
this module only defines and renders the contract.

Payload shape (see :func:`build_bootstrap_payload`):

* **identity + scope** -- contract version, normalised role, project id;
* **durable ID-only manifest** (:func:`build_durable_manifest`) -- Bead ids,
  commitment ids (``cmt_*``), decision-card ids and the Project Inbox count.
  Only durable ids and counts are emitted, never titles, bodies, paths or
  personal names, so the manifest is safe to render into any provider prompt
  and safe to surface in session telemetry;
* **critical role checklist** -- the non-truncatable workflow lines for the
  seat's role (bead refs/cards, oversight, delegation, source index,
  previews). Optional context is bounded and may be clipped or dropped; the
  critical sections always survive in full;
* **exactly one session-init reminder** -- the shared wp-4y0.46 wording,
  embedded once and idempotent (a prompt that already carries the reminder
  marker never receives a second copy);
* **explicit omission diagnostics** -- every dropped or clipped optional
  section, every gated decision record and every invalid id is reported with
  a stable reason code, never silently. Decision-record diagnostics are
  positional only (record index + reason): an excluded record's commitment
  id never appears in them.

Budgets: ``SESSION_CONTEXT_MAX_CHARS`` (1500, fresh/shift contexts) and
``ROTATION_SESSION_CONTEXT_MAX_CHARS`` (2800, rotation contexts) --
mirroring :mod:`thread_rotation` -- bound the **optional context only**.
Callers pass ``max_chars`` and the contract reports what it had to omit.
The critical sections (header, reminder, manifest, checklist) sit outside
the budget and always render in full.

Manifest handshake with wp-36c.8: the decision lifecycle and the
``collect_pending_decisions(session)`` producer are owned by wp-36c.8. This
module is the **consumer**: :func:`gate_decision_records` accepts
pre-scoped decision records with the producer fields ``commitment_id``,
``card_key``, ``title``, ``urgency``, ``project_id``, ``scope``,
``deadline`` and ``reply_route``, plus an explicit ``roles`` scoping. In the
producer's vocabulary ``scope`` is the decision's **authority** (routine vs
human -- see :data:`VALID_DECISION_SCOPES`), never a project; project
identity is the record's own ``project_id``, which must match the
requesting project exactly (fail-closed: zero cross-project exposure). A
record is eligible only when its scope is a valid authority scope and its
explicit ``roles`` include the seat's role; an unknown or unstated seat
role is rejected. Bead and commitment ids handed to
:func:`build_durable_manifest` are **pre-scoped upstream** (the producer
scopes them to this seat and project); the consumer validates their shape,
deduplicates, sorts and carries them as opaque durable ids.

Determinism: id lists are normalised, deduplicated and sorted; the manifest
digest is a SHA-256 over canonical JSON (sorted keys, tight separators) of
the manifest core, so the same inputs always produce byte-identical
manifests and digests across runs and platforms.
"""

from __future__ import annotations

import hashlib
import json
import re

try:
    # wp-4y0.46: the shared concise session-init reminder. Stdlib-only sibling
    # in this package (no cycles); tolerated-missing so the contract module
    # stays importable and pure in any context.
    import prompt_reminders as _prompt_reminders
except ImportError:  # pragma: no cover - always ships with this package
    _prompt_reminders = None

# --- contract identity ---------------------------------------------------------

#: Version of this bootstrap contract. Bump when the payload shape changes;
#: the version is part of the manifest digest input, so a bump changes every
#: digest (telemetry can tell contract generations apart).
BOOTSTRAP_CONTRACT_VERSION = 1

#: Fence markers of the rendered block. ``BLOCK_MARKER`` is also the
#: idempotence key for :func:`embed_bootstrap`: a prompt that already carries
#: one never receives a second block.
BLOCK_MARKER = "[Session Bootstrap]"
BLOCK_END_MARKER = "[/Session Bootstrap]"

# --- budgets (the existing optional-context budgets; the critical sections are
# excluded from them and always render in full) ----------------------------------

#: Fresh-launch / shift-context budget for **optional** context; mirrors
#: ``thread_rotation.SESSION_CONTEXT_MAX_CHARS``.
SESSION_CONTEXT_MAX_CHARS = 1500
#: Rotation-context budget for optional context; mirrors
#: ``thread_rotation.ROTATION_SESSION_CONTEXT_MAX_CHARS``.
ROTATION_SESSION_CONTEXT_MAX_CHARS = 2800
#: A clipped optional section must still have this much room to be worth
#: keeping; below it the section is dropped with a diagnostic.
MIN_CLIP_ROOM = 24

# --- roles -----------------------------------------------------------------------

#: Roles this contract models explicitly.
KNOWN_ROLES = ("alpha", "den_lead", "beta", "pup", "reviewer", "manager", "worker")

#: Spelling variants folded onto a known role (case/separator-insensitive).
ROLE_ALIASES = {
    "wolfe": "alpha",
    "lead_alpha": "alpha",
    "lead": "alpha",
    "denlead": "den_lead",
}

#: Valid decision-record authority scopes (the wp-36c.8 producer's ``scope``
#: field): a pending decision is either routine (resolvable by the seat) or
#: human-only. ``scope`` never carries a project -- project identity is the
#: record's separate ``project_id`` field.
VALID_DECISION_SCOPES = frozenset({"routine", "human"})

# --- durable id patterns ----------------------------------------------------------

#: Bead ids look like ``wp-4y0.48`` / ``brg_ff1ddb32b2``: a leading letter,
#: then letters/digits/dot/underscore/hyphen, bounded length.
BEAD_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")
#: Commitment ids come from ``task_ledger.record_commitment``: ``cmt_`` + hex.
COMMITMENT_ID_RE = re.compile(r"^cmt_[0-9a-fA-F]{6,32}$")
#: Decision card keys are stable semantic keys (``ceo:deploy-window`` style).
CARD_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# --- critical role checklist -------------------------------------------------------

# Canonical, bounded, generic wording: no private names, no paths, no
# provider specifics. Every line is one bounded sentence; the whole checklist
# is non-truncatable -- optional context gives way first.
CHECKLIST_SOURCE_INDEX = (
    "Source-index first: index source files over ~400 lines before reading; "
    "read only the indexed ranges."
)
CHECKLIST_LIVE_STEPS = (
    "Emit live plain-English step checklists (update_steps / TodoWrite / "
    "update_plan) on multi-tool turns (>=2 tools) and update status live."
)
CHECKLIST_INIT_RULES = (
    "On init, rotation, failover or resume: read AGENTS.md, RULES.md and "
    "MEMORY.md before acting."
)
CHECKLIST_BEAD_REFS = (
    "Cite Bead IDs inline; file bead-cards for new or changed Beads; acks "
    "quote the Bead ID."
)
CHECKLIST_OVERSIGHT = (
    "Keep the board current: claim, note and close Beads; check overlapping "
    "work before starting."
)
# Routing to specialists belongs to the Lead Alpha alone; the generic alpha
# checklist must not imply every Alpha is a lead router.
CHECKLIST_DELEGATION = (
    "Delegate domain work to eligible specialists before building; only the "
    "Lead Alpha routes to specialists; own durable Bead ownership; fall back "
    "to own Betas/Pups."
)
CHECKLIST_DEN_CARDS = (
    "Surface CEO-level decisions via #den with stable card/commitment IDs; "
    "reconcile duplicates."
)
CHECKLIST_INTERACTIVE_CARDS = (
    'When asking to pick/approve, emit ```action-card JSON '
    '({"id":"...","title":"...","options":[{"label":"...","value":"..."}]}; '
    '"tier":"tier3" for human gates) - never plain-text "Reply with 1, 2, or 3" menus.'
)
CHECKLIST_BETA_TEAM = (
    "Manage team Beads; staff Pups within fleet limits; report as a status "
    "table."
)
# Pup work ends at the parent boundary: commits, PRs and merges belong to
# the parent unless the parent explicitly assigns them to the Pup.
CHECKLIST_PUP_SCOPE = (
    "Build only the assigned Bead in your own worktree; defer commits, PRs "
    "and merges to your parent unless it assigns you one; report completion."
)
CHECKLIST_REVIEWER_READONLY = (
    "Review read-only: report findings; never edit, commit or push."
)
CHECKLIST_PREVIEWS = (
    "Keep the session preview current on milestones, blockers and asks."
)
CHECKLIST_SCOPE_DISCIPLINE = (
    "Stay inside the assigned scope; report blockers to your lead instead of "
    "working around them."
)
# Headless seats own their turn end: ending a turn exits the process, so a
# backgrounded task can never call back afterwards (wp-4y0.53).
CHECKLIST_HEADLESS_NO_BG = (
    "Never end a headless turn with a background task: a run_in_background "
    "task never calls back after end_turn; run it in the foreground or "
    "dispatch a tracked Pup instead."
)

CRITICAL_CHECKLIST_ITEMS = {
    "source_index": CHECKLIST_SOURCE_INDEX,
    "live_steps": CHECKLIST_LIVE_STEPS,
    "init_rules": CHECKLIST_INIT_RULES,
    "bead_refs": CHECKLIST_BEAD_REFS,
    "oversight": CHECKLIST_OVERSIGHT,
    "delegation": CHECKLIST_DELEGATION,
    "den_cards": CHECKLIST_DEN_CARDS,
    "interactive_cards": CHECKLIST_INTERACTIVE_CARDS,
    "beta_team": CHECKLIST_BETA_TEAM,
    "pup_scope": CHECKLIST_PUP_SCOPE,
    "reviewer_readonly": CHECKLIST_REVIEWER_READONLY,
    "previews": CHECKLIST_PREVIEWS,
    "scope_discipline": CHECKLIST_SCOPE_DISCIPLINE,
    "headless_no_bg": CHECKLIST_HEADLESS_NO_BG,
}

#: Core lines every role carries.
CORE_CHECKLIST_KEYS = ("source_index", "init_rules", "bead_refs", "live_steps")

#: Role-specific critical checklists (core keys are prepended by
#: :func:`critical_checklist`). An unknown or empty role falls back to
#: :data:`DEFAULT_CHECKLIST_KEYS`.
ROLE_CRITICAL_CHECKLISTS = {
    "alpha": CORE_CHECKLIST_KEYS + ("delegation", "oversight", "den_cards", "interactive_cards", "previews", "headless_no_bg"),
    "den_lead": CORE_CHECKLIST_KEYS + ("oversight", "den_cards", "interactive_cards", "previews", "headless_no_bg"),
    "beta": CORE_CHECKLIST_KEYS + ("oversight", "beta_team", "previews", "headless_no_bg"),
    "pup": CORE_CHECKLIST_KEYS + ("pup_scope",),
    "reviewer": CORE_CHECKLIST_KEYS + ("reviewer_readonly",),
    "manager": CORE_CHECKLIST_KEYS + ("oversight",),
    "worker": CORE_CHECKLIST_KEYS + ("scope_discipline",),
}
DEFAULT_CHECKLIST_KEYS = ROLE_CRITICAL_CHECKLISTS["worker"]

# --- reminder fallback (wp-4y0.46 owns the canonical wording) ----------------------

_FALLBACK_REMINDER_MARKER = "[Session Init Reminder]"
_FALLBACK_REMINDER = "\n".join((
    _FALLBACK_REMINDER_MARKER,
    "- Source-index first: index large source files before reading them.",
    "- Fresh init, shift rotation, failover or resume: read AGENTS.md, "
    "RULES.md and MEMORY.md before acting.",
))


def reminder_marker() -> str:
    """The marker line a prompt already carrying the init reminder contains."""
    if _prompt_reminders is not None:
        try:
            return str(_prompt_reminders.REMINDER_MARKER)
        except Exception:
            pass
    return _FALLBACK_REMINDER_MARKER


def session_init_reminder() -> str:
    """The shared session-init reminder block (wp-4y0.46 wording, fallback copy)."""
    if _prompt_reminders is not None:
        try:
            text = str(_prompt_reminders.session_init_reminder())
            if text.strip():
                return text
        except Exception:
            pass
    return _FALLBACK_REMINDER


# --- normalisation helpers -----------------------------------------------------------


def normalize_role(role) -> str:
    """Normalise a role spelling: strip, lower, fold separators, apply aliases.

    ``"Den Lead"`` -> ``"den_lead"``, ``"Wolfe"`` -> ``"alpha"``. Unknown
    spellings pass through unchanged (lower-cased) so the header can stay
    transparent; :func:`critical_checklist` falls back to the default keys.
    """
    raw = str(role if role is not None else "").strip().lower()
    raw = re.sub(r"[\s]+", "_", raw)
    raw = raw.replace("-", "_")
    return ROLE_ALIASES.get(raw, raw)


def normalize_project_id(project_id) -> str:
    """Normalise a project id for storage/comparison: stripped, as given.

    Decision-record project identity is compared exactly after stripping
    (see :func:`_project_matches`); the normalised id is what the payload
    and manifest carry.
    """
    return str(project_id if project_id is not None else "").strip()


def _project_matches(record_project_id, project_id) -> bool:
    """True when a record's ``project_id`` is exactly the requesting project.

    Fail-closed: an empty id on either side never matches, so a caller that
    cannot state its project emits no decision ids. Comparison is an exact
    string match after stripping -- no case folding, no prefix matching.
    """
    record_n = normalize_project_id(record_project_id)
    project_n = normalize_project_id(project_id)
    return bool(record_n) and record_n == project_n


def _normalize_scope(scope) -> str:
    """Normalise an authority-scope token: stripped, lower-cased."""
    return str(scope if scope is not None else "").strip().lower()


def _clean_id(raw) -> str:
    """Strip an id and collapse interior whitespace runs to single spaces' worth.

    Ids never contain whitespace in practice; collapsing keeps look-alike
    junk from sneaking through while remaining total (never raises).
    """
    text = str(raw if raw is not None else "").strip()
    return re.sub(r"\s+", " ", text)


def _id_list(raw) -> list:
    """Accept ``None``, a single string or an iterable of strings as a list."""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    try:
        return list(raw)
    except TypeError:
        return []


def _normalize_id_field(raw, pattern, field_name, diagnostics) -> list:
    """Normalise, validate and dedupe one id list; record diagnostics.

    Invalid entries are dropped with an ``invalid_id_format`` diagnostic that
    cites the list name and position -- never the raw value, which could
    carry private content. Output is sorted for determinism.
    """
    seen = set()
    kept = []
    for index, item in enumerate(_id_list(raw)):
        cleaned = _clean_id(item)
        if not cleaned:
            continue
        if not pattern.match(cleaned):
            diagnostics.append({
                "list": field_name,
                "index": index,
                "reason": "invalid_id_format",
            })
            continue
        if cleaned in seen:
            diagnostics.append({
                "list": field_name,
                "index": index,
                "reason": "duplicate_id",
            })
            continue
        seen.add(cleaned)
        kept.append(cleaned)
    kept.sort()
    return kept


def _normalize_inbox_count(raw, diagnostics):
    """Normalise the Project Inbox count: ``None`` (unknown), int >= 0, else drop."""
    if raw is None:
        return None
    try:
        count = int(raw)
    except (TypeError, ValueError):
        diagnostics.append({"field": "inbox_count", "reason": "invalid_inbox_count"})
        return None
    if count < 0:
        diagnostics.append({"field": "inbox_count", "reason": "negative_inbox_count"})
        return None
    return count


# --- decision-record consumer (wp-36c.8 producer fields) ------------------------------


def _card_key_rank(key):
    """Sort rank for the canonical card-key choice: a non-empty key beats an
    empty one; among non-empty keys the lexicographically smallest wins."""
    return (0, key) if key else (1, "")


def _canonical_card_key(left, right):
    """Pick deterministically between two candidate card keys for one
    commitment id, independent of input order."""
    return left if _card_key_rank(left) <= _card_key_rank(right) else right


def gate_decision_records(records, *, project_id, role=None):
    """Consume pre-scoped decision records; emit durable-id projections only.

    ``records`` is the output of wp-36c.8's ``collect_pending_decisions``
    producer: dicts with ``commitment_id``, ``card_key``, ``title``,
    ``urgency``, ``project_id``, ``scope`` (authority: routine/human),
    ``deadline``, ``reply_route`` and an explicit ``roles`` scoping.
    Returns ``(kept, diagnostics)`` where ``kept`` is a deterministic list
    of ``{"commitment_id", "card_key"}`` projections -- titles, urgency,
    deadlines and reply routes are used for nothing downstream and never
    leave this function -- and ``diagnostics`` cites every exclusion with a
    stable reason code. Diagnostics are positional only (record ``index`` +
    ``reason``): an excluded record's commitment id never appears in them.

    Fail-closed checks, in order:

    * ``malformed_record`` -- the record is not a dict;
    * ``missing_durable_id`` -- no valid ``cmt_*`` id;
    * ``cross_project_record`` -- the record's ``project_id`` is not exactly
      the requesting project (an empty id on either side fails closed; the
      record's ``scope`` is authority, never project identity);
    * ``invalid_scope`` -- the record's ``scope`` is missing or not a valid
      authority scope (:data:`VALID_DECISION_SCOPES`);
    * ``unknown_role`` -- the seat's role is unstated or unknown, so role
      eligibility cannot be proven;
    * ``missing_role_scope`` -- the record carries no explicit ``roles``
      scoping;
    * ``role_gated`` -- the record's explicit roles do not include the
      seat's role;
    * ``duplicate_record`` -- the same ``commitment_id`` was already kept.

    Duplicate commitment ids with conflicting card keys resolve
    deterministically via :func:`_canonical_card_key`, never by input order.
    """
    kept = []
    index_by_cmt = {}
    diagnostics = []
    pid = normalize_project_id(project_id)
    norm_role = normalize_role(role)
    seat_role_known = bool(norm_role) and norm_role in KNOWN_ROLES
    for index, record in enumerate(_id_list(records)):
        if not isinstance(record, dict):
            diagnostics.append({"index": index, "reason": "malformed_record"})
            continue
        commitment_id = _clean_id(record.get("commitment_id"))
        if not COMMITMENT_ID_RE.match(commitment_id):
            diagnostics.append({"index": index, "reason": "missing_durable_id"})
            continue
        if not _project_matches(record.get("project_id"), pid):
            diagnostics.append({"index": index, "reason": "cross_project_record"})
            continue
        if _normalize_scope(record.get("scope")) not in VALID_DECISION_SCOPES:
            diagnostics.append({"index": index, "reason": "invalid_scope"})
            continue
        if not seat_role_known:
            diagnostics.append({"index": index, "reason": "unknown_role"})
            continue
        roles = record.get("roles")
        if isinstance(roles, (list, tuple, set)):
            role_items = roles
        elif roles is None:
            role_items = []
        else:
            role_items = [roles]
        allowed = {normalize_role(item) for item in role_items if str(item or "").strip()}
        if not allowed:
            diagnostics.append({"index": index, "reason": "missing_role_scope"})
            continue
        if norm_role not in allowed:
            diagnostics.append({"index": index, "reason": "role_gated"})
            continue
        card_key = _clean_id(record.get("card_key"))
        if not CARD_KEY_RE.match(card_key):
            card_key = ""
        if commitment_id in index_by_cmt:
            diagnostics.append({"index": index, "reason": "duplicate_record"})
            previous = index_by_cmt[commitment_id]
            kept[previous]["card_key"] = _canonical_card_key(
                kept[previous]["card_key"], card_key
            )
            continue
        index_by_cmt[commitment_id] = len(kept)
        kept.append({"commitment_id": commitment_id, "card_key": card_key})
    kept.sort(key=lambda item: (item["commitment_id"], item["card_key"]))
    return kept, diagnostics


# --- durable manifest ------------------------------------------------------------------


def _digest_input(version, role, project_id, bead_ids, commitment_ids, decisions, inbox_count):
    """The canonical structure the manifest digest is computed over."""
    return {
        "contract_version": int(version),
        "role": role,
        "project_id": project_id,
        "bead_ids": list(bead_ids),
        "commitment_ids": list(commitment_ids),
        "decisions": [dict(item) for item in decisions],
        "inbox_count": inbox_count,
    }


def manifest_digest(manifest_core) -> str:
    """SHA-256 digest of a manifest core over canonical JSON.

    ``sort_keys=True`` and tight separators make the digest byte-stable
    across runs, platforms and key-insertion order. Returned as
    ``"sha256:<hex>"`` so telemetry can prefix-algorithm-detect it.
    """
    canonical = json.dumps(
        manifest_core,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_durable_manifest(
    *,
    bead_ids=(),
    commitment_ids=(),
    decision_ids=(),
    inbox_count=None,
    project_id=None,
    role=None,
):
    """Build the versioned durable ID-only manifest and its digest.

    ``bead_ids`` / ``commitment_ids`` are raw id collections (normalised,
    validated and deduplicated here). They are **pre-scoped upstream**: the
    producer scopes them to this seat and project, and this consumer
    validates their shape but never re-derives their scoping.
    ``decision_ids`` is the ``kept`` projection list from
    :func:`gate_decision_records` (already fenced and deduped; re-sorted
    here for determinism); duplicate projections with conflicting card keys
    resolve canonically (:func:`_canonical_card_key`), independent of input
    order. ``inbox_count`` is the unread Project Inbox memo count
    (``None`` = unknown). Only ids and counts are carried -- never titles
    or bodies; diagnostics cite positions, never raw values. Returns
    ``(manifest, diagnostics)``.
    """
    diagnostics = []
    norm_beads = _normalize_id_field(bead_ids, BEAD_ID_RE, "bead_ids", diagnostics)
    norm_commitments = _normalize_id_field(
        commitment_ids, COMMITMENT_ID_RE, "commitment_ids", diagnostics
    )
    norm_inbox = _normalize_inbox_count(inbox_count, diagnostics)

    decisions = []
    index_by_cmt = {}
    for index, item in enumerate(_id_list(decision_ids)):
        if not isinstance(item, dict):
            diagnostics.append({
                "list": "decision_ids",
                "index": index,
                "reason": "malformed_record",
            })
            continue
        commitment_id = _clean_id(item.get("commitment_id"))
        if not COMMITMENT_ID_RE.match(commitment_id):
            diagnostics.append({
                "list": "decision_ids",
                "index": index,
                "reason": "missing_durable_id",
            })
            continue
        card_key = _clean_id(item.get("card_key"))
        if not CARD_KEY_RE.match(card_key):
            card_key = ""
        if commitment_id in index_by_cmt:
            diagnostics.append({
                "list": "decision_ids",
                "index": index,
                "reason": "duplicate_id",
            })
            previous = index_by_cmt[commitment_id]
            decisions[previous]["card_key"] = _canonical_card_key(
                decisions[previous]["card_key"], card_key
            )
            continue
        index_by_cmt[commitment_id] = len(decisions)
        decisions.append({"commitment_id": commitment_id, "card_key": card_key})
    decisions.sort(key=lambda item: (item["commitment_id"], item["card_key"]))

    role_n = normalize_role(role)
    project_n = normalize_project_id(project_id)
    core = _digest_input(
        BOOTSTRAP_CONTRACT_VERSION,
        role_n,
        project_n,
        norm_beads,
        norm_commitments,
        decisions,
        norm_inbox,
    )
    manifest = {
        "contract_version": BOOTSTRAP_CONTRACT_VERSION,
        "role": role_n,
        "project_id": project_n,
        "bead_ids": norm_beads,
        "commitment_ids": norm_commitments,
        "decisions": decisions,
        "inbox_count": norm_inbox,
        "counts": {
            "beads": len(norm_beads),
            "commitments": len(norm_commitments),
            "decisions": len(decisions),
            "inbox": norm_inbox if norm_inbox is not None else 0,
        },
        "digest": manifest_digest(core),
    }
    return manifest, diagnostics


def _render_manifest(manifest) -> str:
    """Deterministic multi-line rendering of the manifest (ids and counts only)."""
    counts = manifest["counts"]
    header = "Durable manifest: beads=%d commitments=%d decisions=%d" % (
        counts["beads"],
        counts["commitments"],
        counts["decisions"],
    )
    if manifest["inbox_count"] is None:
        header += " inbox=unknown"
    else:
        header += " inbox=%d unread" % manifest["inbox_count"]
    lines = [header]
    if manifest["bead_ids"]:
        lines.append("  beads: %s" % ", ".join(manifest["bead_ids"]))
    if manifest["commitment_ids"]:
        lines.append("  commitments: %s" % ", ".join(manifest["commitment_ids"]))
    for decision in manifest["decisions"]:
        suffix = " (card %s)" % decision["card_key"] if decision["card_key"] else ""
        lines.append("  decision: %s%s" % (decision["commitment_id"], suffix))
    lines.append("  digest: %s" % manifest["digest"])
    return "\n".join(lines)


# --- critical checklist ------------------------------------------------------------------


def critical_checklist(role) -> tuple:
    """The role's non-truncatable critical checklist lines.

    Core lines first, then the role-specific lines. An unknown or empty role
    gets :data:`DEFAULT_CHECKLIST_KEYS` (core + scope discipline) so the
    contract degrades to the safest generic checklist, never to nothing.
    """
    norm = normalize_role(role)
    keys = ROLE_CRITICAL_CHECKLISTS.get(norm, DEFAULT_CHECKLIST_KEYS)
    return tuple(CRITICAL_CHECKLIST_ITEMS[key] for key in keys)


# --- payload assembly --------------------------------------------------------------------


def _normalize_optional_sections(optional_sections):
    """Accept ``(name, text)`` pairs or ``{"name", "text"}`` dicts, in priority order.

    Returns ``(sections, diagnostics)``. An item that is neither a pair nor a
    dict is reported as ``malformed_section``; a pair/dict whose name is
    missing or blank is reported as ``unnamed_section`` -- both positional
    only (``list`` + ``index``, never the raw value), so no optional section
    is ever dropped silently (wp-4y0.48 PR1 follow-up).
    """
    sections = []
    diagnostics = []
    for index, item in enumerate(_id_list(optional_sections)):
        if isinstance(item, dict):
            name = _clean_id(item.get("name"))
            text = str(item.get("text") or "")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            name = _clean_id(item[0])
            text = str(item[1] or "")
        else:
            diagnostics.append({
                "list": "optional_sections",
                "index": index,
                "reason": "malformed_section",
            })
            continue
        if not name:
            diagnostics.append({
                "list": "optional_sections",
                "index": index,
                "reason": "unnamed_section",
            })
            continue
        sections.append((name, text))
    return sections, diagnostics


def _clamp_max_chars(max_chars) -> int:
    """Normalise ``max_chars``: invalid -> the session budget; else >= 0.

    The budget bounds optional context only, so a tiny or zero bound simply
    means less (or no) optional room -- no floor is needed, and negative
    bounds clamp to zero.
    """
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        return SESSION_CONTEXT_MAX_CHARS
    return max(0, limit)


def build_bootstrap_payload(
    *,
    role,
    project_id=None,
    bead_ids=(),
    commitment_ids=(),
    decision_records=(),
    inbox_count=None,
    optional_sections=(),
    max_chars=SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
) -> dict:
    """Assemble the versioned bootstrap payload for one seat.

    Pure and deterministic: the same inputs always produce an identical
    payload dict (including ``text`` and the manifest digest). Sections are
    assembled in priority order:

    1. the contract header (version, role, project scope) -- critical;
    2. the shared session-init reminder, exactly once when
       ``include_reminder`` -- critical;
    3. the durable ID-only manifest -- critical;
    4. the critical role checklist -- critical, non-truncatable;
    5. the caller's optional sections (role summary, rules excerpt, log
       tails, ...) -- bounded: they share the ``max_chars`` budget (the
       critical sections are excluded from it), in the order given (first =
       highest priority). A section that no longer fits whole is clipped to
       the remaining room (when at least :data:`MIN_CLIP_ROOM` chars remain)
       or dropped; every clip/drop is an explicit omission diagnostic.

    The critical sections always render in full -- they are not counted
    against ``max_chars``, so the payload text may exceed it; ``budget``
    reports the optional-context usage and the critical-section size.
    """
    diagnostics = []
    limit = _clamp_max_chars(max_chars)
    role_n = normalize_role(role)
    project_n = normalize_project_id(project_id)

    decisions, gate_diagnostics = gate_decision_records(
        decision_records, project_id=project_n, role=role_n
    )
    diagnostics.extend(gate_diagnostics)
    manifest, manifest_diagnostics = build_durable_manifest(
        bead_ids=bead_ids,
        commitment_ids=commitment_ids,
        decision_ids=decisions,
        inbox_count=inbox_count,
        project_id=project_n,
        role=role_n,
    )
    diagnostics.extend(manifest_diagnostics)

    checklist = critical_checklist(role_n)

    # Critical sections (never truncated, excluded from the budget): marker,
    # header, reminder, manifest, checklist. ``critical_chars`` counts the
    # closing marker and its newline too, for telemetry.
    scope_label = project_n if project_n else "(none)"
    role_label = role_n if role_n else "(unspecified)"
    header = "Bootstrap contract v%d | role: %s | project: %s" % (
        BOOTSTRAP_CONTRACT_VERSION,
        role_label,
        scope_label,
    )
    reminder_text = session_init_reminder() if include_reminder else ""
    critical_lines = [BLOCK_MARKER, header]
    if reminder_text.strip():
        critical_lines.append(reminder_text)
    critical_lines.append(_render_manifest(manifest))
    critical_lines.append("Critical checklist (role: %s):" % role_label)
    critical_lines.extend("  - %s" % line for line in checklist)
    critical_chars = (
        len("\n".join(critical_lines)) + 1 + len(BLOCK_END_MARKER)
    )

    # Optional sections share the whole budget (the critical sections are
    # excluded from it), in priority order. Malformed/unnamed items are
    # diagnosed positionally, never dropped silently.
    room = limit
    sections, section_diagnostics = _normalize_optional_sections(optional_sections)
    diagnostics.extend(section_diagnostics)
    rendered_sections = []
    used = 0
    for name, text in sections:
        if not text.strip():
            diagnostics.append({"section": name, "reason": "empty_section"})
            continue
        need = len(text) + 1  # + the newline separator
        if used + need <= room:
            rendered_sections.append({"name": name, "text": text, "status": "included"})
            used += need
            continue
        available = room - used
        if available >= MIN_CLIP_ROOM:
            # The clipped section plus its separator newline must fit exactly
            # in ``available``: len(clipped) = available - 1 (3 chars for the
            # ellipsis, so the clip point is available - 4).
            clipped = text[: available - 4].rstrip() + "..."
            rendered_sections.append({"name": name, "text": clipped, "status": "clipped"})
            diagnostics.append({
                "section": name,
                "reason": "budget_clipped",
                "omitted_chars": len(text) - len(clipped),
            })
            used = room
        else:
            diagnostics.append({
                "section": name,
                "reason": "budget_exhausted",
                "omitted_chars": len(text),
            })

    # Render the final text deterministically: critical lines, then the
    # optional sections that survived the budget, then the closing marker.
    parts = list(critical_lines)
    for section in rendered_sections:
        parts.append(section["text"])
    parts.append(BLOCK_END_MARKER)
    text = "\n".join(parts)

    payload = {
        "contract_version": BOOTSTRAP_CONTRACT_VERSION,
        "role": role_n,
        "project_id": project_n,
        "manifest": manifest,
        "critical_checklist": checklist,
        "reminder": reminder_text,
        "optional_sections": rendered_sections,
        "omissions": diagnostics,
        "budget": {
            "max_chars": limit,
            "critical_chars": critical_chars,
            "optional_chars": used,
        },
        "text": text,
    }
    return payload


def render_bootstrap_payload(payload, *, include_reminder=True) -> str:
    """Re-render a payload's ``text`` from its parts (deterministic; for telemetry).

    ``include_reminder=False`` suppresses the reminder copy -- used by
    :func:`embed_bootstrap` when the base prompt already carries one, so the
    final prompt never holds two.
    """
    if not isinstance(payload, dict):
        return ""
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        return ""
    role_label = str(payload.get("role") or "(unspecified)")
    project_label = str(payload.get("project_id") or "(none)")
    parts = [BLOCK_MARKER]
    parts.append("Bootstrap contract v%d | role: %s | project: %s" % (
        int(payload.get("contract_version") or BOOTSTRAP_CONTRACT_VERSION),
        role_label,
        project_label,
    ))
    reminder_text = str(payload.get("reminder") or "") if include_reminder else ""
    if reminder_text.strip():
        parts.append(reminder_text)
    parts.append(_render_manifest(manifest))
    parts.append("Critical checklist (role: %s):" % role_label)
    parts.extend("  - %s" % line for line in (payload.get("critical_checklist") or ()))
    for section in (payload.get("optional_sections") or []):
        if isinstance(section, dict) and str(section.get("text") or "").strip():
            parts.append(str(section["text"]))
    parts.append(BLOCK_END_MARKER)
    return "\n".join(parts)


def embed_bootstrap(prompt_text, *, payload=None, **payload_kwargs) -> str:
    """Prefix a prompt with the bootstrap block, at most once (idempotent).

    Mirrors ``thread_rotation.inject_session_start_context``: a prompt that
    already carries :data:`BLOCK_MARKER` is returned unchanged; a prompt that
    already carries the session-init reminder marker is built with
    ``include_reminder=False`` so the final prompt carries exactly one
    reminder. Pass a prebuilt ``payload`` or the :func:`build_bootstrap_payload`
    keyword arguments.
    """
    base = "" if prompt_text is None else str(prompt_text)
    if BLOCK_MARKER in base:
        return base
    base_has_reminder = reminder_marker() in base
    if payload is None:
        if base_has_reminder:
            payload_kwargs.setdefault("include_reminder", False)
        payload = build_bootstrap_payload(**payload_kwargs)
    if not isinstance(payload, dict):
        return base
    if base_has_reminder:
        # The base prompt already carries one reminder: render the block
        # without its own copy so the final prompt holds exactly one.
        block = render_bootstrap_payload(payload, include_reminder=False)
    else:
        block = payload.get("text") or render_bootstrap_payload(payload)
    if not str(block).strip():
        return base
    if not base.strip():
        return str(block)
    return "%s\n\n%s" % (block, base)


__all__ = [
    "BOOTSTRAP_CONTRACT_VERSION",
    "BLOCK_MARKER",
    "BLOCK_END_MARKER",
    "SESSION_CONTEXT_MAX_CHARS",
    "ROTATION_SESSION_CONTEXT_MAX_CHARS",
    "MIN_CLIP_ROOM",
    "KNOWN_ROLES",
    "ROLE_ALIASES",
    "VALID_DECISION_SCOPES",
    "BEAD_ID_RE",
    "COMMITMENT_ID_RE",
    "CARD_KEY_RE",
    "CRITICAL_CHECKLIST_ITEMS",
    "ROLE_CRITICAL_CHECKLISTS",
    "DEFAULT_CHECKLIST_KEYS",
    "normalize_role",
    "normalize_project_id",
    "reminder_marker",
    "session_init_reminder",
    "gate_decision_records",
    "manifest_digest",
    "build_durable_manifest",
    "critical_checklist",
    "build_bootstrap_payload",
    "render_bootstrap_payload",
    "embed_bootstrap",
]