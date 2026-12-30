"""Provider-agnostic default resolution for WolfeDen (wp-4y0.70).

Historically ~20 sites across WolfeDen fell back to a hardcoded ``"claude"``
when no provider was configured, which forced Claude on Neon/Antigravity and
Codex users and mis-attributed spend to the wrong provider. This module is the
single source of truth for "what provider should we assume when nothing was
explicitly configured".

Resolution order (first evidence wins — explicit configuration always beats
detection):

1. explicit config: ``default_provider`` / ``active_platform`` / ``model_stack_id``
2. profiles state: the active (primary) profile's slot models / profile id
3. Den Lead config: ``model_stack_id``
4. environment: ``WOLFEPACK_DEFAULT_PROVIDER``
5. fast local detection: provider CLIs on PATH plus their config dirs
   (``agy``/~/.gemini, ``codex``/~/.codex, ``claude``/~/.claude) — plain
   filesystem stats, never a subprocess
6. the neutral ``"auto"`` / ``"actual"`` / ``"unknown"`` — never ``"claude"``

Claude stays a 100% supported provider: whenever it is explicitly configured,
selected, or is the only CLI present, every resolver still yields Claude. It
is simply no longer the *blind* default.

Pure stdlib. Detection results are cached for a short TTL so hot request paths
stay fast; every resolver accepts explicit ``cfg`` / ``profiles_state`` /
``den_lead`` / ``env`` arguments so tests can drive it hermetically without
touching the real machine.
"""

import os
import pathlib
import re
import shutil
import time

__all__ = [
    "DEFAULT_PLATFORM",
    "DEFAULT_MODEL_STACK_ID",
    "DEFAULT_DISPLAY_MODE",
    "ALLOWED_DISPLAY_MODES",
    "UNKNOWN_PROVIDER",
    "ENV_DEFAULT_PROVIDER",
    "is_neutral_stack_id",
    "resolve_default_platform",
    "resolve_default_model_stack_id",
    "resolve_effective_model_stack_id",
    "resolve_default_alpha_model",
    "resolve_default_display_mode",
    "resolve_default_permission_target",
    "infer_provider_from_meta",
    "reset_detection_cache",
]

#: Neutral platform when nothing is configured, detected, or requested.
#: Deliberately NOT "claude" — a machine with no provider evidence gets "auto".
DEFAULT_PLATFORM = "auto"
#: Neutral model-stack id for unconfigured machines (see resolve_default_model_stack_id).
DEFAULT_MODEL_STACK_ID = "auto"
#: Provider label for metadata that carries no provider evidence at all.
UNKNOWN_PROVIDER = "unknown"
#: Env var a user/ops can set to pin the default provider explicitly.
ENV_DEFAULT_PROVIDER = "WOLFEPACK_DEFAULT_PROVIDER"

_STACK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

# --- display mode --------------------------------------------------------------------

#: Hardware/provider-agnostic display default: show what actually ran instead
#: of assuming one vendor's transcript format. Explicit modes still win.
DEFAULT_DISPLAY_MODE = "actual"
ALLOWED_DISPLAY_MODES = ("claude", "codex", "gemini", "actual")

# --- platform mapping ------------------------------------------------------------------

#: Canonical platform ids (mirrors projects.VALID_PACK_PLATFORMS) plus the
#: neutral "auto". Aliases accepted in config / env / profile hints.
_PLATFORM_ALIASES = {
    "claude": "claude",
    "anthropic": "claude",
    "claude-code": "claude",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "neon": "antigravity",
    "gemini": "antigravity",
    "codex": "codex",
    "openai": "codex",
    "openrouter": "openrouter",
    "local": "local",
    "basalt": "local",
    "vllm": "local",
}
#: Prefix rules for model-style ids (antigravity-*, gemini-*, codex-*, gpt-*,
#: claude*, opus/sonnet/haiku/fable*, local-basalt, basalt/*, lan*, node:*).
#: Checked in order after the exact aliases above.
_PLATFORM_PREFIXES = (
    ("antigravity", "antigravity"),
    ("gemini", "antigravity"),
    ("neon", "antigravity"),
    ("agy", "antigravity"),
    ("codex", "codex"),
    ("gpt-", "codex"),
    ("gpt_", "codex"),
    ("claude", "claude"),
    ("anthropic", "claude"),
    ("opus", "claude"),
    ("sonnet", "claude"),
    ("haiku", "claude"),
    ("fable", "claude"),
    ("local", "local"),
    ("basalt", "local"),
    ("lan", "local"),
    ("node:", "local"),
    ("openrouter", "openrouter"),
)
#: Values that mean "nothing configured" rather than a provider hint.
_NEUTRAL_HINTS = frozenset({"", "auto", "unknown", "none", "default", "unset"})

#: platform id -> canonical model-stack id (projects/pack stack space).
_PLATFORM_TO_STACK = {
    "antigravity": "neon",
    "codex": "codex",
    "claude": "claude",
}

#: Detected CLI key -> canonical platform id.
_CLI_TO_PLATFORM = {
    "agy": "antigravity",
    "codex": "codex",
    "claude": "claude",
}

#: Permission targets understood by permissions.add_permission/remove_permission.
_VALID_PERMISSION_TARGETS = ("claude", "agy")

#: Model-stack ids that carry no real stack identity. A fresh install seeds
#: ``"model_stack_id": "auto"``, which is *truthy*, so an ``a or b`` chain keeps
#: the literal placeholder and never reaches the resolver. ``None`` cleans to
#: ``""``. Anything else (``claude`` / ``neon`` / ``codex`` / a custom id) is a
#: real stack and passes through resolution untouched.
_NEUTRAL_STACK_IDS = frozenset({"", "auto", "unknown", "default"})

#: Default Alpha-slot model per canonical platform when no profile pins one.
#: A seat launch must never fall through to a blind ``claude-opus`` on a Neon
#: or Codex machine, so each platform maps to its own provider's Alpha model.
_PLATFORM_DEFAULT_ALPHA_MODEL = {
    "antigravity": "antigravity-pro",
    "codex": "codex-gpt",
    "claude": "claude-opus",
}
#: Last-resort Alpha model when no platform and no provider CLI is detected.
_FALLBACK_ALPHA_MODEL = "antigravity-pro"


def _clean(val) -> str:
    try:
        return str(val or "").strip()
    except Exception:
        return ""


def _is_dir(path) -> bool:
    try:
        return pathlib.Path(path).is_dir()
    except (OSError, ValueError):
        return False


def _is_file(path) -> bool:
    try:
        return pathlib.Path(path).is_file()
    except (OSError, ValueError):
        return False


def _normalize_platform_hint(val) -> str:
    """Map a provider/platform/stack/model hint to a canonical platform id.

    Returns "" for empty, neutral (``auto``/``unknown``/...) or unrecognized
    hints so the caller can keep walking the resolution chain. Never returns
    "claude" unless the hint actually says Claude.
    """
    text = _clean(val).lower()
    if text in _NEUTRAL_HINTS:
        return ""
    if text in _PLATFORM_ALIASES:
        return _PLATFORM_ALIASES[text]
    for prefix, platform in _PLATFORM_PREFIXES:
        if text.startswith(prefix):
            return platform
    return ""


# --- fast local detection ---------------------------------------------------------------

_DETECT_CACHE_TTL_SEC = 30.0
_DETECT_CACHE: dict = {}


def reset_detection_cache() -> None:
    """Drop cached CLI-detection results (used by hermetic tests)."""
    _DETECT_CACHE.clear()


def _home_dir() -> str:
    try:
        return str(pathlib.Path.home())
    except Exception:
        return ""


def _which(cli: str, env) -> str:
    try:
        # An explicitly passed env without PATH means "no PATH" (hermetic
        # tests), so never fall back to os.environ here.
        path = str(env.get("PATH") or "")
        return shutil.which(cli, path=path) or ""
    except Exception:
        return ""


def _standard_bin_candidates(cli: str, env, home: str) -> list:
    """Fast stat-only candidates for natively installed CLIs (no subprocess)."""
    out = []
    if home:
        h = pathlib.Path(home)
        local_bin = h / ".local" / "bin"
        if os.name == "nt":
            out.append(local_bin / (cli + ".exe"))
        out.append(local_bin / cli)
        if cli == "agy":
            local_app = _clean(env.get("LOCALAPPDATA")) or str(h / "AppData" / "Local")
            out.append(pathlib.Path(local_app) / "agy" / "bin" / "agy.exe")
            out.append(pathlib.Path(local_app) / "agy" / "bin" / "agy.cmd")
    if os.name != "nt":
        out.append(pathlib.Path("/usr/local/bin") / cli)
    return out


def _claude_config_evidence(home: str) -> bool:
    """Claude-specific artifacts only — a bare ~/.claude holding just the
    WolfeDen JSON files is NOT evidence that the Claude CLI is configured."""
    if not home:
        return False
    claude_home = pathlib.Path(home) / ".claude"
    if not _is_dir(claude_home):
        return False
    return (
        _is_file(claude_home / ".credentials.json")
        or _is_file(claude_home / "settings.json")
        or _is_dir(claude_home / "projects")
    )


def _cli_evidence(cli: str, env, home: str) -> bool:
    if _which(cli, env):
        return True
    for cand in _standard_bin_candidates(cli, env, home):
        if _is_file(cand):
            return True
    if cli == "agy":
        return bool(home) and _is_dir(pathlib.Path(home) / ".gemini")
    if cli == "codex":
        return bool(home) and _is_dir(pathlib.Path(home) / ".codex")
    return _claude_config_evidence(home)


def _detect_providers(env=None, home=None) -> tuple:
    """Detected provider CLI keys in priority order: agy, codex, claude.

    Priority puts the provider-diverse CLIs first and Claude last: Claude is
    chosen by detection only when it is the sole evidence, so a Neon- or
    Codex-only machine can never be silently defaulted to it. Cached for a
    short TTL keyed on home + PATH-ish env so hot paths stay cheap.
    """
    env = os.environ if env is None else env
    home = _home_dir() if home is None else home
    key = (
        home,
        str(env.get("PATH") or ""),
        str(env.get("LOCALAPPDATA") or ""),
    )
    now = time.monotonic()
    cached = _DETECT_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _DETECT_CACHE_TTL_SEC:
        return cached[1]
    found = tuple(cli for cli in ("agy", "codex", "claude") if _cli_evidence(cli, env, home))
    _DETECT_CACHE[key] = (now, found)
    return found


# --- resolvers ---------------------------------------------------------------------------


def _platform_from_profiles_state(profiles_state) -> str:
    """Platform of the active (primary) profile: slot models first, id second."""
    if not isinstance(profiles_state, dict):
        return ""
    profiles = profiles_state.get("profiles")
    by_id: dict = {}
    if isinstance(profiles, list):
        for p in profiles:
            if isinstance(p, dict):
                pid = _clean(p.get("id")).lower()
                if pid:
                    by_id[pid] = p
    active_id = _clean(profiles_state.get("active_profile_id")).lower()
    active = by_id.get(active_id) if active_id else None
    if active is None and active_id and len(by_id) == 1:
        active = next(iter(by_id.values()))
    if active is not None:
        slots = active.get("slots")
        if isinstance(slots, dict):
            for role in ("alpha", "beta", "pup", "reviewer", "scout"):
                platform = _normalize_platform_hint(slots.get(role))
                if platform:
                    return platform
    platform = _normalize_platform_hint(active_id)
    if platform:
        return platform
    for key in ("active_platform", "default_provider"):
        platform = _normalize_platform_hint(profiles_state.get(key))
        if platform:
            return platform
    return ""


def resolve_default_platform(cfg=None, profiles_state=None, den_lead=None, env=None) -> str:
    """The provider platform to assume when nothing more specific is known.

    Returns one of ``claude`` / ``antigravity`` / ``codex`` / ``openrouter`` /
    ``local`` when configuration, profiles, Den Lead, env or local detection
    says so — otherwise the neutral ``"auto"``. Never blindly ``"claude"``.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    for key in ("default_provider", "active_platform", "model_stack_id"):
        platform = _normalize_platform_hint(cfg.get(key))
        if platform:
            return platform
    platform = _platform_from_profiles_state(profiles_state)
    if platform:
        return platform
    if isinstance(den_lead, dict):
        platform = _normalize_platform_hint(den_lead.get("model_stack_id"))
        if platform:
            return platform
    env = os.environ if env is None else env
    platform = _normalize_platform_hint(env.get(ENV_DEFAULT_PROVIDER))
    if platform:
        return platform
    for cli in _detect_providers(env=env):
        return _CLI_TO_PLATFORM[cli]
    return DEFAULT_PLATFORM


def resolve_default_model_stack_id(
    cfg=None, profiles_state=None, den_lead=None, env=None, *, platform=None
) -> str:
    """Canonical model-stack id (``neon`` / ``codex`` / ``claude`` / custom) to
    assume for new records when ``model_stack_id`` was omitted.

    An explicit, well-formed stack id in ``cfg`` wins; so does an explicit
    ``platform=`` keyword. Unconfigured machines get the neutral ``"auto"`` —
    never a blind ``"claude"``.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    stack = _clean(cfg.get("model_stack_id")).lower()
    if stack and _STACK_ID_RE.match(stack):
        return stack
    plat_raw = _clean(platform).lower()
    if plat_raw:
        plat = _normalize_platform_hint(plat_raw)
        if plat:
            return _PLATFORM_TO_STACK.get(plat, DEFAULT_MODEL_STACK_ID)
        if _STACK_ID_RE.match(plat_raw):
            return plat_raw
    plat = resolve_default_platform(cfg, profiles_state, den_lead, env)
    if not plat or plat == DEFAULT_PLATFORM:
        return DEFAULT_MODEL_STACK_ID
    return _PLATFORM_TO_STACK.get(plat, DEFAULT_MODEL_STACK_ID)


def is_neutral_stack_id(value) -> bool:
    """True when ``value`` carries no real model-stack identity.

    ``None``, the empty string and the placeholder ids ``"auto"`` /
    ``"unknown"`` / ``"default"`` (case-insensitive, surrounding whitespace
    stripped) are neutral. A fresh install seeds ``"model_stack_id": "auto"``,
    which is truthy, so a plain ``a or b`` chain keeps it and never resolves the
    machine's actual stack. Anything else — ``"claude"``, ``"neon"``,
    ``"codex"``, a custom stack id — is a real value.
    """
    return _clean(value).lower() in _NEUTRAL_STACK_IDS


def resolve_effective_model_stack_id(
    *candidates, cfg=None, profiles_state=None, den_lead=None, env=None
) -> str:
    """The first real (non-neutral) model-stack id among ``candidates``.

    Fresh installs seed ``"model_stack_id": "auto"``, which is truthy, so a
    plain ``pack.get(...) or proj.get(...) or resolve_default()`` chain keeps the
    literal ``"auto"`` and never reaches the resolver — downstream
    ``find_profile("auto")`` then misses and the seat launch falls through to a
    blind vendor default. This helper skips neutral candidates (``None`` / ``""``
    / ``"auto"`` / ``"unknown"`` / ``"default"``) and returns the first real one
    (stripped, case preserved); when *every* candidate is neutral it falls
    through to :func:`resolve_default_model_stack_id` (config -> profiles -> Den
    Lead -> env -> detection), so an unconfigured machine still gets the neutral
    ``"auto"`` rather than a blind vendor default.
    """
    for cand in candidates:
        text = _clean(cand)
        if text and text.lower() not in _NEUTRAL_STACK_IDS:
            return text
    return resolve_default_model_stack_id(
        cfg=cfg, profiles_state=profiles_state, den_lead=den_lead, env=env
    )


def _profile_alpha_model(profiles_state, stack_id) -> str:
    """The Alpha-slot model of the profile whose id is ``stack_id`` (or ``""``).

    Mirrors ``disabled_stack_guard._alpha_model_of`` / ``find_profile`` but stays
    inside this pure-stdlib module (no cross-module import) so the seat-launch
    last resort can read the pinned profile without coupling the two.
    """
    if not isinstance(profiles_state, dict):
        return ""
    want = _clean(stack_id).lower()
    if not want:
        return ""
    profiles = profiles_state.get("profiles")
    if not isinstance(profiles, list):
        return ""
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        if _clean(profile.get("id")).lower() != want:
            continue
        slots = profile.get("slots")
        if isinstance(slots, dict):
            return _clean(slots.get("alpha"))
        return ""
    return ""


def resolve_default_alpha_model(
    stack_id=None, *, cfg=None, profiles_state=None, den_lead=None, env=None
) -> str:
    """The Alpha-slot model to seat when nothing more specific resolved.

    Resolves the effective stack first (a seeded ``"auto"`` becomes the
    machine's real stack via :func:`resolve_effective_model_stack_id`), then:

    1. the matching profile's Alpha-slot model, when ``profiles_state`` pins one;
    2. else the platform default — ``neon`` / ``gemini`` -> ``antigravity-pro``,
       ``codex`` -> ``codex-gpt``, ``claude`` -> ``claude-opus``;
    3. else the detected provider CLI's default, falling back to
       ``antigravity-pro``.

    This is the seat-launch last resort and deliberately NEVER returns a blind
    ``"claude-opus"`` on a Neon or Codex machine: the platform is resolved from
    real evidence first, so a Codex-only box seats ``codex-gpt`` and a Neon-only
    box seats ``antigravity-pro``. Claude stays fully supported — an explicit
    Claude stack or the only detected CLI still yields ``claude-opus``.
    """
    effective = resolve_effective_model_stack_id(
        stack_id, cfg=cfg, profiles_state=profiles_state, den_lead=den_lead, env=env
    )
    pinned = _profile_alpha_model(profiles_state, effective)
    if pinned:
        return pinned
    platform = _normalize_platform_hint(effective)
    if platform in _PLATFORM_DEFAULT_ALPHA_MODEL:
        return _PLATFORM_DEFAULT_ALPHA_MODEL[platform]
    # Unknown / custom stack id: fall back to whatever provider CLI this machine
    # actually has, rather than assuming Claude.
    env = os.environ if env is None else env
    for cli in _detect_providers(env=env):
        cli_platform = _CLI_TO_PLATFORM.get(cli)
        if cli_platform in _PLATFORM_DEFAULT_ALPHA_MODEL:
            return _PLATFORM_DEFAULT_ALPHA_MODEL[cli_platform]
    return _FALLBACK_ALPHA_MODEL


def resolve_default_display_mode(cfg=None, env=None, *, mode=None) -> str:
    """Model display mode to assume when the UI config did not set one.

    ``"actual"`` is the hardware/provider-agnostic default; an explicit
    ``"claude"`` / ``"codex"`` / ``"gemini"`` / ``"actual"`` from ``mode=``,
    ``cfg["model_display_mode"]`` or ``WOLFEDEN_MODEL_DISPLAY_MODE`` still wins.
    """
    env = env if isinstance(env, dict) else {}
    candidates = (
        mode,
        cfg.get("model_display_mode") if isinstance(cfg, dict) else None,
        env.get("WOLFEDEN_MODEL_DISPLAY_MODE"),
    )
    for cand in candidates:
        text = _clean(cand).lower()
        if text in ALLOWED_DISPLAY_MODES:
            return text
    return DEFAULT_DISPLAY_MODE


def resolve_default_permission_target(
    cfg=None, profiles_state=None, den_lead=None, env=None, *, target=None
) -> str:
    """Permission-target (``"agy"`` or ``"claude"``) to assume when the caller
    passed no explicit target.

    Antigravity/Neon active -> ``"agy"``. ``"claude"`` is returned only when
    Claude is explicitly configured/requested or its CLI/config is detected —
    never blindly. Returns ``""`` when there is no evidence at all so the
    caller can decide (permissions.py surfaces it as an invalid-target error
    instead of silently writing another vendor's settings file).
    """
    explicit = _clean(target).lower()
    if explicit in _VALID_PERMISSION_TARGETS:
        return explicit
    plat = resolve_default_platform(cfg, profiles_state, den_lead, env)
    if plat == "antigravity":
        return "agy"
    if plat == "claude":
        return "claude"
    # codex / openrouter / local / auto: no dedicated permission target file.
    # Prefer whichever CLI this machine actually has, rather than assuming.
    detected = _detect_providers(env=os.environ if env is None else env)
    if "agy" in detected:
        return "agy"
    if "claude" in detected:
        return "claude"
    return ""


def infer_provider_from_meta(meta) -> str:
    """Infer the provider platform of a session/transcript from its metadata.

    Explicit provider labels (``provider_id`` / ``provider`` / ``source``) pass
    through unchanged — they are already provider identities such as
    ``openrouter-fast`` or ``local-basalt`` and recall filters match on them
    verbatim. Otherwise the ``model`` string is mapped through the known
    patterns (antigravity-*/gemini-*/neon -> antigravity, codex-*/gpt-* ->
    codex, local-basalt/basalt/*/lan*/node:* -> local, claude*/opus/sonnet/
    haiku -> claude). Returns ``"unknown"`` — never ``"claude"`` — when the
    metadata carries no provider evidence.
    """
    if not isinstance(meta, dict):
        return UNKNOWN_PROVIDER
    for key in ("provider_id", "provider", "source"):
        text = _clean(meta.get(key))
        if text:
            return text
    model = _clean(meta.get("model"))
    if model:
        platform = _normalize_platform_hint(model)
        if platform:
            return platform
    return UNKNOWN_PROVIDER