"""Wolfe Welcome Forge helpers for first-run Den Lead creation (wp-gwn.3).

Stdlib-only helper module kept cleanly outside the frozen ``server.py`` and
``index.html`` monoliths. Provides:

- Wolfe's canonical warm welcome greeting.
- Pronoun -> default emoji PFP mapping (``he/him`` -> ``🐺``,
  ``she/her`` -> ``🦊``, ``they/them`` / ``any`` -> ``🦝``).
- Strict 3-5 personality trait validation (hyphenated phrases supported;
  HTML/control characters rejected; max 40 chars each).
- 8 distinct, fun, high-agency starter personas + deterministic
  semi-randomized cycler with zero repeats before wraparound.
- Welcome Forge payload builder & submission validator returning Den Lead
  registration fields plus Shift 1 redirect metadata.
"""

from __future__ import annotations

import random
import re

__all__ = [
    "WOLFE_GREETING",
    "DEFAULT_DEN_LEAD_NAME",
    "DEFAULT_EMOJI",
    "SHIFT_1_REDIRECT",
    "MIN_TRAITS",
    "MAX_TRAITS",
    "MAX_TRAIT_LENGTH",
    "MAX_NAME_LENGTH",
    "PRONOUN_EMOJI_MAP",
    "PRONOUN_OPTIONS",
    "STARTER_PERSONAS",
    "pronoun_to_emoji",
    "validate_traits",
    "cycle_starter_persona",
    "build_welcome_forge_payload",
    "validate_and_normalize_forge_submission",
]

WOLFE_GREETING = (
    "Hi, welcome to WolfeDen! My name is Wolfe, the founding agent in WolfePack! "
    "I will help you get set up with your Den Lead agent!"
)
DEFAULT_DEN_LEAD_NAME = "Wolfe"
DEFAULT_EMOJI = "🐺"
SHIFT_1_REDIRECT = "den_lead_shift_1"

MIN_TRAITS = 3
MAX_TRAITS = 5
MAX_TRAIT_LENGTH = 40
MAX_NAME_LENGTH = 48
MAX_EMOJI_LENGTH = 16

PRONOUN_EMOJI_MAP: dict[str, str] = {
    "he/him": "🐺",
    "she/her": "🦊",
    "they/them": "🦝",
    "any": "🦝",
}

PRONOUN_OPTIONS: tuple[dict[str, str], ...] = (
    {"value": "he/him", "label": "he/him", "emoji": "🐺"},
    {"value": "she/her", "label": "she/her", "emoji": "🦊"},
    {"value": "they/them", "label": "they/them", "emoji": "🦝"},
    {"value": "any", "label": "any", "emoji": "🦝"},
)

_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_HTML_ANGLE_RE = re.compile(r"[<>]")

STARTER_PERSONAS: tuple[dict[str, object], ...] = (
    {
        "id": "wolfe",
        "name": "Wolfe",
        "pronouns": "he/him",
        "emoji": "🐺",
        "traits": ("calm-under-fire", "high-agency", "systems-minded", "plain-spoken"),
        "blurb": "Steady pack founder who breaks down big goals into crisp, shippable moves.",
    },
    {
        "id": "vega",
        "name": "Vega",
        "pronouns": "she/her",
        "emoji": "🦊",
        "traits": ("razor-sharp", "curious", "detail-oriented", "fast-moving"),
        "blurb": "Spots hidden edge cases early and keeps every thread crisp and verified.",
    },
    {
        "id": "rook",
        "name": "Rook",
        "pronouns": "they/them",
        "emoji": "🦝",
        "traits": ("strategic", "pragmatic", "zero-drama", "thorough"),
        "blurb": "Plans two moves ahead and clears blockers before they slow down your pack.",
    },
    {
        "id": "kestrel",
        "name": "Kestrel",
        "pronouns": "she/her",
        "emoji": "🦊",
        "traits": ("sharp-eyed", "relentless", "builder-first", "clear-headed"),
        "blurb": "Locks onto the highest-leverage task and drives it cleanly to completion.",
    },
    {
        "id": "orion",
        "name": "Orion",
        "pronouns": "any",
        "emoji": "🦝",
        "traits": ("big-picture", "resourceful", "steady-handed", "candid"),
        "blurb": "Balances speed with craft and gives honest, practical calls when trade-offs hit.",
    },
    {
        "id": "flint",
        "name": "Flint",
        "pronouns": "he/him",
        "emoji": "🐺",
        "traits": ("scrappy", "action-biased", "no-fluff", "ship-ready"),
        "blurb": "Turns rough ideas into working prototypes fast and trims every unnecessary step.",
    },
    {
        "id": "juniper",
        "name": "Juniper",
        "pronouns": "they/them",
        "emoji": "🦝",
        "traits": ("methodical", "warm", "root-cause-driven", "organized"),
        "blurb": "Keeps your Den calm, finds the real root cause, and writes notes anyone can follow.",
    },
    {
        "id": "ember",
        "name": "Ember",
        "pronouns": "she/her",
        "emoji": "🦊",
        "traits": ("bold", "inventive", "high-energy", "safety-first"),
        "blurb": "Brings fresh ideas to stuck problems while guarding tests and clean boundaries.",
    },
)

_PERSONA_IDS: frozenset[str] = frozenset(str(p["id"]) for p in STARTER_PERSONAS)


def _collapse_ws(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _normalize_pronouns(pronouns: str | None) -> str:
    if pronouns is None:
        return ""
    if not isinstance(pronouns, str):
        raise ValueError("pronouns must be a string")
    raw = _collapse_ws(pronouns).lower()
    if raw in ("he/him", "he", "him"):
        return "he/him"
    if raw in ("she/her", "she", "her"):
        return "she/her"
    if raw in ("they/them", "they", "them"):
        return "they/them"
    if raw in ("any", "any/all", "any pronouns"):
        return "any"
    return raw


def _copy_persona(persona: dict[str, object]) -> dict[str, object]:
    raw_traits = persona.get("traits") or ()
    return {
        "id": str(persona["id"]),
        "name": str(persona["name"]),
        "pronouns": str(persona["pronouns"]),
        "emoji": str(persona["emoji"]),
        "traits": list(raw_traits),
        "blurb": str(persona["blurb"]),
    }


def _check_safe_text(value: str, field_name: str) -> None:
    if _CONTROL_CHAR_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    if _HTML_ANGLE_RE.search(value):
        raise ValueError(f"{field_name} must not contain HTML tags or angle brackets")


def pronoun_to_emoji(pronouns: str | None) -> str:
    """Map normalized pronouns to their default emoji PFP (safe fallback ``🐺``)."""
    if not isinstance(pronouns, str):
        return DEFAULT_EMOJI
    norm = _normalize_pronouns(pronouns)
    return PRONOUN_EMOJI_MAP.get(norm, DEFAULT_EMOJI)


def validate_traits(traits: object) -> list[str]:
    """Validate 3-5 personality traits and return the normalized list.

    Hyphenated phrases (e.g. ``"calm-under-fire"``, ``"detail-oriented"``) are
    supported. Rejects fewer than 3 or more than 5 traits, empty entries,
    duplicates (case-insensitive), HTML angle brackets, control characters, and
    traits longer than 40 characters.
    """
    if isinstance(traits, str):
        raw_items = [item for item in traits.split(",") if item.strip()]
    elif isinstance(traits, (list, tuple)):
        raw_items = list(traits)
    else:
        raise ValueError("traits must be a list of 3 to 5 trait strings")

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError("each trait must be a string")
        # Check raw string for control chars/HTML before collapsing whitespace
        # so embedded CR/LF/TAB control bytes are rejected explicitly.
        _check_safe_text(item, "trait")
        text = _collapse_ws(item)
        if not text:
            raise ValueError("traits must not contain empty entries")
        if len(text) > MAX_TRAIT_LENGTH:
            raise ValueError(f"trait must be at most {MAX_TRAIT_LENGTH} characters")
        lowered = text.lower()
        if lowered in seen:
            raise ValueError(f"duplicate trait: {text!r}")
        seen.add(lowered)
        cleaned.append(text)

    if len(cleaned) < MIN_TRAITS or len(cleaned) > MAX_TRAITS:
        raise ValueError(f"please provide between {MIN_TRAITS} and {MAX_TRAITS} traits")
    return cleaned


def cycle_starter_persona(
    current_id: str | None = None,
    *,
    seed: int | str | None = None,
) -> dict[str, object]:
    """Return the next starter persona in a deterministic cycle.

    When ``seed`` is provided, the 8 personas are shuffled deterministically
    with ``random.Random(seed)``. Stepping with each returned persona's ``id``
    and the same ``seed`` visits all 8 personas without repeats before wrapping
    back to the start.
    """
    order = list(STARTER_PERSONAS)
    if seed is not None:
        random.Random(seed).shuffle(order)

    if current_id is None:
        return _copy_persona(order[0])
    target = str(current_id).strip().lower()
    if not target:
        return _copy_persona(order[0])

    for idx, persona in enumerate(order):
        if str(persona["id"]).lower() == target:
            return _copy_persona(order[(idx + 1) % len(order)])
    return _copy_persona(order[0])


def build_welcome_forge_payload() -> dict[str, object]:
    """Build the JSON-serializable payload describing Wolfe's Welcome Forge."""
    return {
        "greeting": WOLFE_GREETING,
        "default_name": DEFAULT_DEN_LEAD_NAME,
        "default_emoji": DEFAULT_EMOJI,
        "pronoun_options": [dict(opt) for opt in PRONOUN_OPTIONS],
        "pronoun_emoji_map": dict(PRONOUN_EMOJI_MAP),
        "trait_limits": {
            "min": MIN_TRAITS,
            "max": MAX_TRAITS,
            "max_length": MAX_TRAIT_LENGTH,
        },
        "starter_personas": [_copy_persona(p) for p in STARTER_PERSONAS],
        "redirect_to": SHIFT_1_REDIRECT,
    }


def validate_and_normalize_forge_submission(payload: dict) -> dict[str, object]:
    """Validate and normalize a Welcome Forge Den Lead submission.

    Returns normalized ``{name, pronouns, emoji, traits, persona_id,
    redirect_to}`` ready for Den Lead registration and Shift 1 redirect.
    """
    if not isinstance(payload, dict):
        raise ValueError("submission payload must be an object")

    raw_name = payload.get("name")
    if not isinstance(raw_name, str):
        raise ValueError("name is required")
    _check_safe_text(raw_name, "name")
    name = _collapse_ws(raw_name)
    if not name:
        raise ValueError("name is required")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"name must be at most {MAX_NAME_LENGTH} characters")

    raw_pronouns = payload.get("pronouns")
    if raw_pronouns is None or (isinstance(raw_pronouns, str) and not raw_pronouns.strip()):
        raise ValueError("pronouns is required")
    if not isinstance(raw_pronouns, str):
        raise ValueError("pronouns must be a string")
    _check_safe_text(raw_pronouns, "pronouns")
    pronouns = _normalize_pronouns(raw_pronouns)
    if pronouns not in PRONOUN_EMOJI_MAP:
        valid = ", ".join(PRONOUN_EMOJI_MAP.keys())
        raise ValueError(f"invalid pronouns {raw_pronouns!r}; choose one of: {valid}")

    traits = validate_traits(payload.get("traits"))

    raw_emoji = payload.get("emoji")
    if raw_emoji is None or (isinstance(raw_emoji, str) and not raw_emoji.strip()):
        emoji = pronoun_to_emoji(pronouns)
    else:
        if not isinstance(raw_emoji, str):
            raise ValueError("emoji must be a string")
        _check_safe_text(raw_emoji, "emoji")
        emoji = raw_emoji.strip()
        if len(emoji) > MAX_EMOJI_LENGTH:
            raise ValueError(f"emoji must be at most {MAX_EMOJI_LENGTH} characters")

    raw_persona_id = payload.get("persona_id")
    persona_id = ""
    if raw_persona_id is not None:
        if not isinstance(raw_persona_id, str):
            raise ValueError("persona_id must be a string")
        _check_safe_text(raw_persona_id, "persona_id")
        candidate = raw_persona_id.strip().lower()
        if candidate:
            if candidate in _PERSONA_IDS:
                persona_id = candidate
            else:
                slug = _SLUG_CLEAN_RE.sub("-", candidate).strip("-")
                if not slug:
                    raise ValueError(f"invalid persona_id: {raw_persona_id!r}")
                persona_id = slug

    return {
        "name": name,
        "pronouns": pronouns,
        "emoji": emoji,
        "traits": traits,
        "persona_id": persona_id,
        "redirect_to": SHIFT_1_REDIRECT,
    }
