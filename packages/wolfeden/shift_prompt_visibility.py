"""Shift-prompt visibility classification (wp-06a.47).

Pure, stdlib-only helpers that keep internal session prompts (bootstrap
contracts, Pulse checkpoints, rotation/compaction handoff envelopes) out of
chat bubbles while leaving the stored ``text`` -- and therefore everything
the LLM, Recall and diagnostics ever see -- byte-for-byte intact.

Design rules (Bead wp-06a.47):

- Legitimate inter-agent traffic is NEVER hidden: ``[Cross-Project Bridge
  ...]`` dispatches, ``[Beta Completed]`` callbacks, ``[Session Idle]`` and
  ``[Ready Queue Auto-Wake ...]`` notices ride through untouched.
- Wrapper stripping preserves anything real that follows a system block;
  only a prompt that is PURELY system machinery hides.
- Rotation/compaction framing envelopes yield their trailing ``User
  message:`` payload; an envelope with no real message hides as a handoff.
- ``annotate_user_item`` only ADDS display keys (``hidden_in_ui``,
  ``is_system_prompt``, ``system_prompt_kind``, ``display_text``); the raw
  ``text`` field is never mutated, so transcript storage, Recall and
  diagnostics keep the full prompt.

wp-06a.52 adds two surfaces on top of the same rules:

- Seat/standing-rule preamble wrappers (``[ALPHA STANDING RULE ...]``,
  ``[WolfeDen Den Lead Seat ...]``, ``[Project Lead Alpha Seat]``) are
  stripped before classification so a wrapped ``[Pulse Auto-Resume | ...]``
  prompt never leaks into a chat bubble.
- Graceful-server-restart dispatches (``Graceful Server Restart Requested``
  subject lines, restart_drain.py) classify as ``server_restart``; the chat
  UI swaps both ``pulse_resume`` and ``server_restart`` prompts for a Wolf
  GIF restart card instead of the raw dump.
"""

from __future__ import annotations

import re

__all__ = [
    "classify_user_prompt_for_display",
    "annotate_user_item",
    "filter_tail_items",
]

# Wrapper markers (packages/wolfeden/bootstrap_contract.py,
# prompt_reminders.py, thread_rotation.py).
_BOOTSTRAP_MARKER = "[Session Bootstrap]"
_BOOTSTRAP_END_MARKER = "[/Session Bootstrap]"
_SESSION_CONTEXT_MARKER = "[Session Context]"
_SESSION_CONTEXT_END_MARKER = "[/Session Context]"
_INIT_REMINDER_MARKER = "[Session Init Reminder]"
_CLEAR_HANDOFF_MARKER = "[Clear Handoff]"
_COMPACTED_CONTEXT_HEADING = "# Compacted Context"
_PULSE_AUTO_RESUME_PREFIX = "[Pulse Auto-Resume"

# Seat/standing-rule preamble wrappers (server.py _ALPHA_STANDING_RULE_NOTICE,
# _build_den_lead_seat_preamble, _build_project_seat_preamble). Each is a
# contiguous run of non-blank lines followed by a blank-line separator.
_ALPHA_STANDING_RULE_MARKER = "[ALPHA STANDING RULE"
_DEN_LEAD_SEAT_MARKER = "[WolfeDen Den Lead Seat"
_PROJECT_SEAT_MARKERS = ("[Project Lead Alpha Seat]", "[Project Lead Seat")

# Graceful-server-restart dispatch subject (restart_drain.py
# _format_den_lead_drain_message). Line-anchored so prose that merely
# mentions the phrase mid-sentence is never carded. The optional ``subject:``
# prefix and one-or-two ``**`` cover every place the subject rides: the raw
# bridge envelope line, and the distilled body the transcript parser builds
# ("**<subject>**\n\n<body>", server.py _parse_inter_agent_envelope).
_SERVER_RESTART_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:subject:[ \t]*)?\*{0,2}Graceful"
    r"[ \t]+Server[ \t]+Restart[ \t]+Requested\b",
    re.IGNORECASE,
)

# Legitimate traffic: these leading markers ride through untouched no matter
# what wrappers exist around them.
_PROTECTED_PREFIX_RE = re.compile(
    r"^\s*\[\s*(?:Cross-Project\s+Bridge|Beta\s+Completed|Session\s+Idle"
    r"|Ready\s+Queue\s+Auto-Wake)\b",
    re.IGNORECASE,
)

# Leading one-line Pulse banners ("[Pulse: wind_down | ...]").
_PULSE_BANNER_RE = re.compile(r"^\s*\[Pulse:[^\]\n]*\][ \t]*\r?\n?")

# Rotation / compaction / clear framing envelopes (thread_rotation.py
# _ROTATED_FRAME/_COMPACTED_FRAME/_CLEAR_FRAME, server.py compaction intro).
_ENVELOPE_PREFIXES = (
    "This is a fresh shift automatically rotated",
    "This conversation was compacted in place",
    "This session was cleared in place",
    "Context was just compacted/rotated",
)
_USER_MESSAGE_MARKERS = (
    "\n\nUser message:\n",
    "\n\nContinue from here with the message below.\n\n",
)

# Sender types whose traffic is legitimate inter-agent communication and is
# only hidden when the payload is purely bootstrap / Pulse machinery.
_PROTECTED_SENDER_TYPES = frozenset({
    "beta_callback",
    "bridge_dispatch",
    "bridge_reply",
    "mention_consult",
})
_PROTECTED_HIDEABLE_KINDS = frozenset({"bootstrap", "pulse_resume", "server_restart"})

# Sentinel: an envelope frame exists but carries no real user message.
_ENVELOPE_NO_MESSAGE = object()


def _strip_bullet_block(text):
    """Drop ``[Session Init Reminder]`` and the bullet lines that follow it."""
    lines = text.split("\n")
    idx = 1
    while idx < len(lines):
        line = lines[idx]
        if not line.strip():
            break
        if line.lstrip().startswith("-"):
            idx += 1
            continue
        break
    return "\n".join(lines[idx:])


def _strip_note_block(text):
    """Drop a leading marker line and its contiguous non-blank lines.

    Generic preamble-block stripper: used for ``[Clear Handoff]`` notes and
    (wp-06a.52) the seat/standing-rule wrappers, which are contiguous
    non-blank runs separated from the payload by a blank line.
    """
    lines = text.split("\n")
    idx = 1
    while idx < len(lines) and lines[idx].strip():
        idx += 1
    return "\n".join(lines[idx:])


def _extract_envelope_user_message(text):
    """Return the trailing user message of a rotation/compaction envelope.

    ``None`` when ``text`` is not an envelope; ``_ENVELOPE_NO_MESSAGE`` when
    it is an envelope that carries no real user message.
    """
    probe = text.lstrip()
    if not any(probe.startswith(prefix) for prefix in _ENVELOPE_PREFIXES):
        return None
    best_idx = -1
    best_len = 0
    for marker in _USER_MESSAGE_MARKERS:
        idx = probe.rfind(marker)
        if idx > best_idx:
            best_idx = idx
            best_len = len(marker)
    if best_idx < 0:
        return _ENVELOPE_NO_MESSAGE
    return probe[best_idx + best_len:]


def _strip_leading_wrappers(text):
    """Strip leading internal wrappers; return ``(remaining, kind)``.

    ``kind`` names the system-prompt family that dominated the stripping
    (``bootstrap``, ``pulse_resume``, ``rotation_handoff``); it only matters
    when ``remaining`` is empty or itself a pure system prompt.
    """
    current = str(text or "")
    kind = ""
    for _ in range(24):  # Bounded: each pass must shrink the text or break.
        env = _extract_envelope_user_message(current)
        if env is _ENVELOPE_NO_MESSAGE:
            return "", "rotation_handoff"
        if env is not None:
            extracted = env.strip()
            if not extracted:
                return "", "rotation_handoff"
            current = extracted
            continue
        if current.startswith(_BOOTSTRAP_MARKER):
            end = current.find(_BOOTSTRAP_END_MARKER, len(_BOOTSTRAP_MARKER))
            current = current[end + len(_BOOTSTRAP_END_MARKER):] if end >= 0 else ""
            kind = "bootstrap"
            continue
        if current.startswith(_SESSION_CONTEXT_MARKER):
            end = current.find(_SESSION_CONTEXT_END_MARKER, len(_SESSION_CONTEXT_MARKER))
            current = current[end + len(_SESSION_CONTEXT_END_MARKER):] if end >= 0 else ""
            kind = "bootstrap"
            continue
        if current.startswith(_INIT_REMINDER_MARKER):
            current = _strip_bullet_block(current)
            kind = "bootstrap"
            continue
        if current.startswith(_CLEAR_HANDOFF_MARKER):
            current = _strip_note_block(current)
            kind = "rotation_handoff"
            continue
        if (current.startswith(_ALPHA_STANDING_RULE_MARKER)
                or current.startswith(_DEN_LEAD_SEAT_MARKER)
                or any(current.startswith(m) for m in _PROJECT_SEAT_MARKERS)):
            current = _strip_note_block(current)
            kind = "bootstrap"
            continue
        banner = _PULSE_BANNER_RE.match(current)
        if banner:
            current = current[banner.end():]
            kind = "pulse_resume"
            continue
        stripped = current.lstrip()
        if stripped != current:
            current = stripped
            continue
        break
    return current, kind


def classify_user_prompt_for_display(text):
    """Classify one stored user-prompt text for chat-bubble display.

    Returns ``{"hidden_in_ui": bool, "is_system_prompt": bool,
    "system_prompt_kind": str, "display_text": str}``. The raw ``text``
    passed in is never modified; ``display_text`` is the cleaned text to
    render (identical to ``text`` when nothing was stripped).
    """
    raw = text if isinstance(text, str) else str(text or "")
    if not raw.strip():
        return {"hidden_in_ui": True, "is_system_prompt": True,
                "system_prompt_kind": "bootstrap", "display_text": ""}
    # wp-06a.52: graceful-restart dispatches card as Wolf GIF restart cards.
    # Checked on the raw text before the protected-prefix short-circuit so a
    # bridge-wrapped ``Graceful Server Restart Requested`` envelope is carded
    # too (the raw text still rides intact for the LLM and diagnostics).
    if _SERVER_RESTART_RE.search(raw):
        return {"hidden_in_ui": True, "is_system_prompt": True,
                "system_prompt_kind": "server_restart", "display_text": ""}
    if _PROTECTED_PREFIX_RE.match(raw):
        return {"hidden_in_ui": False, "is_system_prompt": False,
                "system_prompt_kind": "", "display_text": raw}
    remaining, kind = _strip_leading_wrappers(raw)
    probe = remaining.lstrip()
    if probe.startswith(_PULSE_AUTO_RESUME_PREFIX):
        return {"hidden_in_ui": True, "is_system_prompt": True,
                "system_prompt_kind": "pulse_resume", "display_text": ""}
    if probe.startswith(_COMPACTED_CONTEXT_HEADING):
        return {"hidden_in_ui": True, "is_system_prompt": True,
                "system_prompt_kind": "compaction_handoff", "display_text": ""}
    if not probe:
        return {"hidden_in_ui": True, "is_system_prompt": True,
                "system_prompt_kind": kind or "bootstrap", "display_text": ""}
    display = raw if remaining == raw else probe.strip()
    return {"hidden_in_ui": False, "is_system_prompt": False,
            "system_prompt_kind": "", "display_text": display}


def annotate_user_item(item):
    """Annotate one parsed transcript ``kind == "user"`` item in place.

    Adds display-only keys (``hidden_in_ui``, ``is_system_prompt``,
    ``system_prompt_kind``, ``display_text``) and NEVER rewrites ``text``:
    the raw prompt stays intact for the LLM, Recall and diagnostics.
    Bridge dispatches, Beta callbacks, decision responses and normal human
    messages are never hidden unless they are pure bootstrap / Pulse
    auto-resume prompts. Returns the (possibly annotated) item.
    """
    if not isinstance(item, dict) or item.get("kind") != "user":
        return item
    text = item.get("text")
    if not isinstance(text, str) or not text.strip():
        return item
    info = classify_user_prompt_for_display(text)
    # wp-06a.52: a restart dispatch's subject can ride in sender_meta alone
    # (the envelope parser stores it there next to the distilled body), so
    # check it too — the raw text is never rewritten either way.
    meta = item.get("sender_meta")
    subject = str((meta or {}).get("subject") or "") if isinstance(meta, dict) else ""
    if subject and _SERVER_RESTART_RE.search(subject):
        info = {"hidden_in_ui": True, "is_system_prompt": True,
                "system_prompt_kind": "server_restart", "display_text": ""}
    sender_type = str(item.get("sender_type") or "").strip().lower()
    protected = (
        sender_type in _PROTECTED_SENDER_TYPES
        or isinstance(item.get("decision_meta"), dict)
    )
    if info["hidden_in_ui"]:
        if protected and info["system_prompt_kind"] not in _PROTECTED_HIDEABLE_KINDS:
            return item
        item["is_system_prompt"] = True
        item["hidden_in_ui"] = True
        item["system_prompt_kind"] = str(info["system_prompt_kind"] or "system_prompt")
        return item
    display = info["display_text"]
    if display and display != text:
        item["display_text"] = display
    return item


def filter_tail_items(items):
    """Filter continuity-tail items: drop hidden system prompts, prefer display text.

    Used by ``server._load_recent_chat_turns_tail`` so the recap never
    carries bootstrap blocks or pure handoff envelopes. Items are copied,
    never mutated.
    """
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        kind = it.get("kind")
        if kind == "user":
            if it.get("hidden_in_ui") is True or it.get("is_system_prompt") is True:
                continue
            raw_text = it.get("text")
            raw_text = raw_text if isinstance(raw_text, str) else str(raw_text or "")
            info = classify_user_prompt_for_display(raw_text)
            if info["hidden_in_ui"]:
                continue
            display = it.get("display_text")
            if not (isinstance(display, str) and display.strip()):
                display = info["display_text"]
            if display and display != raw_text:
                new_it = dict(it)
                new_it["text"] = display
                out.append(new_it)
            else:
                out.append(it)
        elif kind == "assistant":
            out.append(it)
    return out