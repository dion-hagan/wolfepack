#!/usr/bin/env python3
"""Role-specific Codex developer-instructions contract (wp-36c.11).

Composes directly on top of the canonical, provider-neutral
:mod:`bootstrap_contract` (wp-4y0.48) so Codex runs share the exact same
versioned contract header, durable ID-only manifest, deterministic SHA-256
digest, session-init reminder, and role critical checklist without
duplicating standing rules across parallel templates.

Only Codex-specific delta guidance lives here (output format, interactive
card fences, persona continuity, fast-escalation / audit formatting), fenced
between :data:`CODEX_CONTRACT_MARKER` and :data:`CODEX_CONTRACT_END_MARKER`.
No line in :data:`CODEX_GUIDELINES_BY_ROLE` duplicates any line emitted by
:data:`bootstrap_contract.CRITICAL_CHECKLIST_ITEMS`.

Pure and stdlib-only (plus :mod:`bootstrap_contract`): no I/O, no
home-state reads, no network, and no ``@`` characters in rendered contract
text so WolfeDen mention routing can never trigger on it.
"""

from __future__ import annotations

import re

import bootstrap_contract as _bc

#: Fence markers for the Codex-only delta block.
CODEX_CONTRACT_MARKER = "[Codex Developer Contract]"
CODEX_CONTRACT_END_MARKER = "[/Codex Developer Contract]"

#: Roles that carry persona voice/handle continuity framing.
PERSONA_ROLES = frozenset({"alpha", "den_lead"})

# --- Codex-only delta lines (zero overlap with bootstrap_contract checklists) ---

_GUIDELINE_HTML_CARDS = (
    "HTML report cards: render status, audit, and roadmap summaries as "
    "dark/light theme-safe HTML cards using CSS var(--...) tokens, leading "
    "with a 1-line summary."
)
_GUIDELINE_INTERACTIVE_FENCES = (
    "Interactive cards: emit action-card, decision-card, and dispatch-card "
    "fenced blocks for approvals, user choices, and cross-project dispatches."
)
_GUIDELINE_DEN_COORDINATION = (
    "Den coordination: route repo-scoped implementation to Project Alphas or "
    "tracked Pups instead of editing across packs directly."
)
_GUIDELINE_DEFAULT_PERSONA = (
    "Persona continuity: keep the assigned seat name, handle, and voice "
    "consistent across shifts and failovers."
)
_GUIDELINE_BETA_FORMAT = (
    "Output format: use concise markdown and status tables; HTML report cards "
    "are not required for Beta turns."
)
_GUIDELINE_BETA_HYGIENE = (
    "Verification handoff: run targeted checks in the foreground and report "
    "exact results back to your Alpha."
)
_GUIDELINE_PUP_ESCALATION = (
    "Fast escalation: stop after 2 failed attempts on the same fix or test "
    "and return STATUS: BLOCKED with exact evidence."
)
_GUIDELINE_PUP_NO_MUTATIONS = (
    "No repo mutations: do not run git commit, push, merge, fetch, or mutate "
    "Beads (bd) unless your parent brief explicitly assigns it."
)
_GUIDELINE_REVIEWER_AUDIT = (
    "Audit output: report findings only (file, line, severity, evidence); "
    "apply no patches and run no state-mutating commands."
)
_GUIDELINE_MANAGER_FORMAT = (
    "Output format: concise markdown status summaries; keep board state and "
    "blockers clear."
)
_GUIDELINE_WORKER_HYGIENE = (
    "Codex hygiene: keep outputs concise, foreground-only, and strictly "
    "inside the assigned scope."
)

#: Codex-specific supplementary lines keyed by canonical role name.
#: Deliberately excludes lines already owned by ``bootstrap_contract``.
CODEX_GUIDELINES_BY_ROLE = {
    "alpha": (_GUIDELINE_HTML_CARDS, _GUIDELINE_INTERACTIVE_FENCES),
    "den_lead": (
        _GUIDELINE_HTML_CARDS,
        _GUIDELINE_INTERACTIVE_FENCES,
        _GUIDELINE_DEN_COORDINATION,
    ),
    "beta": (_GUIDELINE_BETA_FORMAT, _GUIDELINE_BETA_HYGIENE),
    "pup": (_GUIDELINE_PUP_ESCALATION, _GUIDELINE_PUP_NO_MUTATIONS),
    "reviewer": (_GUIDELINE_REVIEWER_AUDIT,),
    "manager": (_GUIDELINE_MANAGER_FORMAT,),
    "worker": (_GUIDELINE_WORKER_HYGIENE,),
}

#: Fallback delta lines for unknown/empty roles.
DEFAULT_CODEX_GUIDELINES = CODEX_GUIDELINES_BY_ROLE["worker"]


def _sanitize_text(raw, *, lower=False, strip_leading_at=False) -> str:
    """Collapse whitespace and remove ``@`` so mention routing never triggers."""
    text = str(raw if raw is not None else "").strip()
    if strip_leading_at:
        text = text.lstrip("@")
    text = text.replace("@", "")
    text = re.sub(r"\s+", " ", text).strip()
    return text.lower() if lower else text


def normalize_alpha_persona(alpha_persona):
    """Normalise an optional Alpha/Den-Lead persona mapping.

    Returns ``None`` when no usable persona fields are supplied. Deliberately
    strips all ``@`` characters so mention routing never triggers on the
    rendered developer contract.
    """
    if not isinstance(alpha_persona, dict):
        return None
    name = _sanitize_text(alpha_persona.get("name"))
    handle = _sanitize_text(
        alpha_persona.get("handle"), lower=True, strip_leading_at=True
    )
    pronouns = _sanitize_text(
        alpha_persona.get("pronouns") or alpha_persona.get("gender")
    )
    raw_traits = alpha_persona.get("traits")
    if isinstance(raw_traits, str):
        trait_items = raw_traits.split(",")
    elif isinstance(raw_traits, (list, tuple)):
        trait_items = raw_traits
    else:
        trait_items = ()
    traits = tuple(
        t for t in (_sanitize_text(item) for item in trait_items) if t
    )
    voice = _sanitize_text(alpha_persona.get("voice"))
    persona_prompt = _sanitize_text(alpha_persona.get("persona_prompt"))
    if not any((name, handle, pronouns, traits, voice, persona_prompt)):
        return None
    return {
        "name": name,
        "handle": handle,
        "pronouns": pronouns,
        "traits": traits,
        "voice": voice,
        "persona_prompt": persona_prompt,
    }


def _format_persona_line(persona) -> str:
    """Render one compact, mention-safe persona continuity line."""
    if not isinstance(persona, dict):
        return _GUIDELINE_DEFAULT_PERSONA
    who = persona.get("name") or persona.get("handle") or "assigned seat"
    details = []
    if persona.get("handle"):
        details.append("handle: %s" % persona["handle"])
    if persona.get("pronouns"):
        details.append("pronouns: %s" % persona["pronouns"])
    if persona.get("traits"):
        details.append("traits: %s" % ", ".join(persona["traits"]))
    if persona.get("voice"):
        details.append("voice: %s" % persona["voice"])
    header = "Persona continuity: %s" % who
    if details:
        header += " (%s)" % "; ".join(details)
    header += "."
    if persona.get("persona_prompt"):
        header += " %s" % persona["persona_prompt"]
    else:
        header += " Keep this voice consistent across shifts and failovers."
    return header


def codex_role_guidelines(role, *, alpha_persona=None) -> tuple:
    """Return Codex-only delta lines for ``role`` (zero bootstrap duplication)."""
    norm_role = _bc.normalize_role(role)
    lines = list(CODEX_GUIDELINES_BY_ROLE.get(norm_role, DEFAULT_CODEX_GUIDELINES))
    if norm_role in PERSONA_ROLES:
        lines.append(_format_persona_line(normalize_alpha_persona(alpha_persona)))
    return tuple(lines)


def _render_codex_delta_block(role, guidelines) -> str:
    """Render the fenced Codex-only delta block."""
    role_label = role if role else "(unspecified)"
    parts = [
        CODEX_CONTRACT_MARKER,
        "Codex role contract (role: %s):" % role_label,
    ]
    parts.extend("  - %s" % line for line in guidelines)
    parts.append(CODEX_CONTRACT_END_MARKER)
    return "\n".join(parts)


def build_codex_developer_contract(
    *,
    role,
    project_id=None,
    alpha_persona=None,
    bead_ids=(),
    commitment_ids=(),
    decision_records=(),
    inbox_count=None,
    optional_sections=(),
    max_chars=None,
    include_reminder=True,
) -> dict:
    """Build the role-specific Codex developer contract over ``bootstrap_contract``.

    Reuses :func:`bootstrap_contract.build_bootstrap_payload` and
    :func:`bootstrap_contract.render_bootstrap_payload` verbatim so contract
    version, durable ID-only manifest, SHA-256 digest, reminder dedupe, and
    critical role checklists stay single-sourced.
    """
    budget = _bc.SESSION_CONTEXT_MAX_CHARS if max_chars is None else max_chars
    payload = _bc.build_bootstrap_payload(
        role=role,
        project_id=project_id,
        bead_ids=bead_ids,
        commitment_ids=commitment_ids,
        decision_records=decision_records,
        inbox_count=inbox_count,
        optional_sections=optional_sections,
        max_chars=budget,
        include_reminder=include_reminder,
    )
    norm_role = payload["role"]
    persona = (
        normalize_alpha_persona(alpha_persona)
        if norm_role in PERSONA_ROLES
        else None
    )
    guidelines = codex_role_guidelines(norm_role, alpha_persona=persona)
    delta_block = _render_codex_delta_block(norm_role, guidelines)
    bootstrap_text = _bc.render_bootstrap_payload(
        payload, include_reminder=include_reminder
    )
    text = (
        "%s\n\n%s" % (bootstrap_text, delta_block)
        if bootstrap_text.strip()
        else delta_block
    )
    return {
        "contract_version": payload["contract_version"],
        "role": norm_role,
        "project_id": payload["project_id"],
        "digest": payload["manifest"]["digest"],
        "manifest": payload["manifest"],
        "critical_checklist": payload["critical_checklist"],
        "persona": persona,
        "codex_guidelines": guidelines,
        "delta_text": delta_block,
        "bootstrap_payload": payload,
        "optional_sections": payload["optional_sections"],
        "omissions": payload["omissions"],
        "budget": payload["budget"],
        "text": text,
    }


def render_codex_developer_contract(contract, *, include_reminder=True) -> str:
    """Re-render a built Codex developer contract deterministically."""
    if not isinstance(contract, dict):
        return ""
    payload = contract.get("bootstrap_payload")
    if not isinstance(payload, dict):
        return ""
    bootstrap_text = _bc.render_bootstrap_payload(
        payload, include_reminder=include_reminder
    )
    guidelines = tuple(contract.get("codex_guidelines") or ())
    delta_block = _render_codex_delta_block(
        str(contract.get("role") or ""), guidelines
    )
    if not bootstrap_text.strip():
        return delta_block
    return "%s\n\n%s" % (bootstrap_text, delta_block)


def _canonical_bootstrap_end_index(text: str):
    """Return the index right after the first complete canonical bootstrap block, or None.

    Matches both leading blocks and blocks preceded by a Pulse/maintenance
    banner or rotated shift frame so embedding never prepends a duplicate
    ``[Session Bootstrap]`` block with a conflicting manifest.
    """
    start_pos = text.find(_bc.BLOCK_MARKER)
    if start_pos < 0:
        return None
    end_pos = text.find(_bc.BLOCK_END_MARKER, start_pos + len(_bc.BLOCK_MARKER))
    if end_pos < 0:
        return None
    return end_pos + len(_bc.BLOCK_END_MARKER)


def embed_codex_developer_contract(
    prompt_text,
    *,
    contract=None,
    **contract_kwargs,
) -> str:
    """Attach the Codex developer contract to ``prompt_text`` idempotently.

    * If :data:`CODEX_CONTRACT_MARKER` is already present, returns the prompt
      unchanged (idempotent).
    * If the prompt already contains a complete canonical
      ``[Session Bootstrap]...[/Session Bootstrap]`` block (at the head or
      after a Pulse/maintenance banner or rotated shift frame), keeps that
      block verbatim and inserts only the Codex delta block immediately after
      ``[/Session Bootstrap]`` (zero duplicate bootstrap or checklist lines).
    * Otherwise, prepends the full rendered contract (suppressing a duplicate
      session-init reminder when the base already carries the reminder marker).
    """
    base = "" if prompt_text is None else str(prompt_text)
    if CODEX_CONTRACT_MARKER in base:
        return base

    base_has_reminder = _bc.reminder_marker() in base
    if contract is None:
        if base_has_reminder:
            contract_kwargs.setdefault("include_reminder", False)
        contract = build_codex_developer_contract(**contract_kwargs)
    if not isinstance(contract, dict):
        return base

    delta_block = str(contract.get("delta_text") or "").strip()
    if not delta_block:
        delta_block = _render_codex_delta_block(
            str(contract.get("role") or ""),
            tuple(contract.get("codex_guidelines") or ()),
        )

    lead_end = _canonical_bootstrap_end_index(base)
    if lead_end is not None:
        head = base[:lead_end]
        tail = base[lead_end:].lstrip("\n")
        if tail:
            return "%s\n\n%s\n\n%s" % (head, delta_block, tail)
        return "%s\n\n%s" % (head, delta_block)

    if base_has_reminder:
        block = render_codex_developer_contract(contract, include_reminder=False)
    else:
        block = str(contract.get("text") or "").strip() or render_codex_developer_contract(
            contract, include_reminder=True
        )
    if not block.strip():
        return base
    if not base.strip():
        return block
    return "%s\n\n%s" % (block, base)


__all__ = [
    "CODEX_CONTRACT_MARKER",
    "CODEX_CONTRACT_END_MARKER",
    "PERSONA_ROLES",
    "CODEX_GUIDELINES_BY_ROLE",
    "DEFAULT_CODEX_GUIDELINES",
    "normalize_alpha_persona",
    "codex_role_guidelines",
    "build_codex_developer_contract",
    "render_codex_developer_contract",
    "embed_codex_developer_contract",
]
