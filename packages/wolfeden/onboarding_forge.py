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
- Async Den Lead portrait job (wp-gwn.1): style/prompt cue derivation from
  the forged profile and a never-raises ``pfp.generate`` enqueue on the Core
  SQLite WAL job runner (``avatar_jobs.enqueue_pfp_generate``), reported as a
  ``pfp_job`` descriptor with the pronoun-emoji fallback and the
  ``#settings-pfp`` settings deep link.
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
    "PFP_SETTINGS_URL",
    "PFP_SETTINGS_HASH",
    "PFP_JOB_STATUS_QUEUED",
    "PFP_JOB_STATUS_SKIPPED",
    "pronoun_to_emoji",
    "validate_traits",
    "cycle_starter_persona",
    "build_welcome_forge_payload",
    "validate_and_normalize_forge_submission",
    "derive_den_lead_handle",
    "pronouns_to_gender",
    "build_den_lead_pfp_cues",
    "enqueue_den_lead_pfp_job",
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


# ---------------------------------------------------------------------------
# Async Den Lead portrait job (wp-gwn.1)
# ---------------------------------------------------------------------------

#: Deep link the success banner points at (Settings -> Den Lead PFP).
PFP_SETTINGS_URL = "/#settings-pfp"
PFP_SETTINGS_HASH = "#settings-pfp"

#: ``pfp_job.status`` values. ``queued`` means a render is on the runner;
#: ``skipped`` means the pronoun-emoji PFP stays and nothing was queued.
PFP_JOB_STATUS_QUEUED = "queued"
PFP_JOB_STATUS_SKIPPED = "skipped"

#: Handle slugs accepted by the avatar pipeline (mirrors its ``_HANDLE_RE``).
_PFP_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

#: Fallback handle when a name cannot be sluged (mirrors the wizard).
_PFP_HANDLE_FALLBACK = "wolfe"

#: Local mirrors of the pipeline's style-word sanitizer, kept here so this
#: module stays stdlib-only and importable even if the avatar stack is broken.
_PFP_HTML_TAG_RE = re.compile(r"<[^>]*>")
_PFP_STYLE_UNSAFE_RE = re.compile(r"[^a-z0-9 _-]+")
_PFP_WS_RE = re.compile(r"\s+")
_PFP_MAX_STYLE_WORDS = 3
_PFP_MAX_STYLE_WORD_CHARS = 32

#: Pronouns -> roster ``gender`` field (mirrors the wizard's pronounsToGender).
_PRONOUN_GENDER_MAP = {"he/him": "male", "she/her": "female"}


def derive_den_lead_handle(name: str) -> str:
    """Slug a Den Lead name into an Alpha handle (mirrors the wizard's
    ``deriveAlphaHandle``): lowercase, ``[^a-z0-9_-]`` -> ``-``, trimmed,
    clipped to 24 chars; a name that cannot start with ``[a-z0-9]`` falls
    back to ``wolfe``."""
    slug = _SLUG_CLEAN_RE.sub("-", _collapse_ws(str(name or "")).lower())
    slug = slug.strip("-")[:24].rstrip("-")
    if not slug or slug[0] not in "abcdefghijklmnopqrstuvwxyz0123456789":
        return _PFP_HANDLE_FALLBACK
    return slug


def pronouns_to_gender(pronouns: str) -> str:
    """Map pronouns to the roster ``gender`` field (mirrors the wizard):
    ``he/him`` -> ``male``, ``she/her`` -> ``female``, everything else
    (including ``they/them`` and ``any``) -> ``neutral``."""
    return _PRONOUN_GENDER_MAP.get(_normalize_pronouns(pronouns), "neutral")


def _sanitize_pfp_style_words(raw: object) -> list[str]:
    """Dependency-free mirror of ``avatar_pipeline.sanitize_style_words``:
    lowercase, strip HTML tags, control chars -> space, drop unsafe
    punctuation, dedupe, clip each word to 32 chars, keep at most 3."""
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates: list[object] = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        candidates = list(raw)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        if item is None:
            continue
        text = _PFP_HTML_TAG_RE.sub(" ", str(item))
        text = "".join(ch if ch.isprintable() else " " for ch in text)
        text = _PFP_STYLE_UNSAFE_RE.sub(" ", text.lower())
        text = _PFP_WS_RE.sub(" ", text).strip(" -_")
        if not text:
            continue
        text = text[:_PFP_MAX_STYLE_WORD_CHARS].strip(" -_")
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= _PFP_MAX_STYLE_WORDS:
            break
    return out


def build_den_lead_pfp_cues(profile: dict) -> dict:
    """Derive portrait style/prompt cues from a forged Den Lead profile.

    Accepts the Welcome Forge submission shape (``name``, ``pronouns``,
    ``emoji``, ``traits``, optional ``alpha_handle`` / ``persona_id``) and
    returns the cue bundle the async ``pfp.generate`` payload carries:
    a pipeline-ready ``alpha_rec`` (the Den Lead's name, pronouns and 3-5
    traits drive the derived prompt) plus sanitized ``style_words``.
    Defensive by design: unusable input degrades to defaults instead of
    raising, so cue building can never break Den Lead creation.
    """
    src = profile if isinstance(profile, dict) else {}

    name = _collapse_ws(str(src.get("name") or ""))[:MAX_NAME_LENGTH]
    if not name:
        name = DEFAULT_DEN_LEAD_NAME

    raw_pronouns = src.get("pronouns")
    pronouns = _normalize_pronouns(raw_pronouns) if isinstance(raw_pronouns, str) else ""
    if pronouns not in PRONOUN_EMOJI_MAP:
        pronouns = ""

    raw_traits = src.get("traits")
    # Style words sanitize from the RAW traits: the trait loop below turns
    # angle brackets into spaces, which would shred ``<b>calm</b>`` into
    # ``b calm b`` before the tag stripper ever saw it.
    style_source = raw_traits
    if isinstance(raw_traits, str):
        raw_traits = [part for part in raw_traits.split(",") if part.strip()]
    elif not isinstance(raw_traits, (list, tuple)):
        raw_traits = []
    traits: list[str] = []
    seen: set[str] = set()
    for item in raw_traits:
        text = _collapse_ws(str(item or ""))
        if not text:
            continue
        text = _CONTROL_CHAR_RE.sub(" ", text)
        text = _HTML_ANGLE_RE.sub(" ", text)
        text = text[:MAX_TRAIT_LENGTH]
        lowered = text.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        traits.append(text)
        if len(traits) >= MAX_TRAITS:
            break

    raw_emoji = src.get("emoji")
    emoji = _collapse_ws(str(raw_emoji)) if isinstance(raw_emoji, str) else ""
    if not emoji or len(emoji) > MAX_EMOJI_LENGTH:
        emoji = pronoun_to_emoji(pronouns)

    raw_handle = src.get("alpha_handle")
    if not isinstance(raw_handle, str) or not raw_handle.strip():
        raw_handle = src.get("handle")
    handle = raw_handle.strip().lstrip("@").lower() if isinstance(raw_handle, str) else ""
    if not _PFP_HANDLE_RE.match(handle):
        handle = derive_den_lead_handle(name)

    raw_gender = _collapse_ws(str(src.get("gender") or "")).lower()
    if raw_gender and not any(ch in raw_gender for ch in "<>\"'&") and not _CONTROL_CHAR_RE.search(raw_gender):
        raw_gender = raw_gender[:32]
    else:
        raw_gender = ""
    gender = pronouns_to_gender(pronouns) if pronouns else raw_gender
    return {
        "handle": handle,
        "name": name,
        "pronouns": pronouns,
        "gender": gender,
        "emoji": emoji,
        "traits": traits,
        "style_words": _sanitize_pfp_style_words(style_source),
        "alpha_rec": {
            "handle": handle,
            "name": name,
            "gender": gender,
            "traits": list(traits),
            "pronouns": pronouns,
            "emoji": emoji,
        },
    }


def _skipped_pfp_job(reason: str, fallback_emoji: str) -> dict:
    return {
        "status": PFP_JOB_STATUS_SKIPPED,
        "reason": reason,
        "fallback_emoji": fallback_emoji,
    }


def enqueue_den_lead_pfp_job(
    profile: dict,
    *,
    handle: str | None = None,
    runner=None,
    srv=None,
    skip_pfp: bool = False,
    demo: bool | None = None,
) -> dict:
    """Queue the Den Lead's async ``pfp.generate`` portrait render (wp-gwn.1).

    Non-blocking and never raises: every failure mode — ``skip_pfp``, demo
    mode, a missing/unusable handle, a broken runner — degrades to
    ``{"status": "skipped", "reason": ..., "fallback_emoji": ...}`` so the
    pronoun-emoji PFP stays and Den Lead creation is never blocked. On
    success returns the ``pfp_job`` descriptor the frontend watches::

        {"job_id", "stream_url", "status": "queued", "fallback_emoji",
         "settings_url", "handle", "name", "avatar_url"}

    Style/prompt cues come from :func:`build_den_lead_pfp_cues` (name,
    pronouns and the 3-5 traits). Dedupe is the runner's per-handle
    idempotency key: a second forge while a render is active re-attaches to
    the same job instead of stacking a duplicate render.
    """
    cues = build_den_lead_pfp_cues(profile)
    emoji = cues["emoji"] or DEFAULT_EMOJI

    is_demo = bool(demo) if demo is not None else bool(getattr(srv, "DEMO_MODE", False))
    if skip_pfp:
        return _skipped_pfp_job("skip_pfp", emoji)
    if is_demo:
        return _skipped_pfp_job("demo_mode", emoji)

    target = str(handle or "").strip().lstrip("@").lower() or cues["handle"]
    if not target:
        return _skipped_pfp_job("missing_handle", emoji)
    if not _PFP_HANDLE_RE.match(target):
        return _skipped_pfp_job("invalid_handle", emoji)

    try:
        import avatar_jobs as _avatar_jobs
    except Exception:
        return _skipped_pfp_job("avatar_jobs_unavailable", emoji)

    payload = {
        "alpha_rec": cues["alpha_rec"],
        "style_words": cues["style_words"],
    }
    try:
        job = _avatar_jobs.enqueue_pfp_generate(target, payload=payload, runner=runner)
    except Exception:
        return _skipped_pfp_job("enqueue_failed", emoji)

    job_id = str((job or {}).get("id") or "").strip()
    if not job_id:
        return _skipped_pfp_job("enqueue_failed", emoji)

    return {
        "job_id": job_id,
        "stream_url": "/api/jobs/%s/stream" % job_id,
        "status": PFP_JOB_STATUS_QUEUED,
        "fallback_emoji": emoji,
        "settings_url": PFP_SETTINGS_URL,
        "handle": target,
        "name": cues["name"],
        "avatar_url": "/api/alphas/%s/avatar" % target,
    }
