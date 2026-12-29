"""Safe, automated Claude Code Router (CCR) provider and profile manager.

Stdlib-only module for inspecting and updating CCR's ``config.sqlite``
``app_config`` state without ever exposing provider API keys or modifying
``cfg["profile"]["claudeCode"]`` or ``~/.claude/settings.json``.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
import pathlib
import re
import shutil
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request

# OpenRouter default model pack. The first three entries are the default cloud
# fallback chain (qwen4 -> deepseek -> glm); the rest are frontier models.
FRONTIER_GEMINI_PACK: list[str] = [
    "qwen/qwen4-35b-a3b",
    "deepseek/deepseek-v4.1-flash",
    "z-ai/glm-5.3-flash",
    "google/gemini-4-neon",
    "google/gemini-4-carbon",
    "google/gemini-4-argon",
    "google/gemini-4-hydrogen",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.1-terra",
    "openai/gpt-6-luna",
    "deepseek/deepseek-v4-pro",
]

# OpenRouter Cloud Flash provider routing (wp-8zf.3): pins parameter-supporting
# tool-call providers and prefers throughput ordering, which stops the 502s and
# malformed-XML tool-call leaks seen when OpenRouter silently falls back to a
# provider that does not fully support the request parameters. allow_fallbacks
# stays on so a healthy provider is still used when the pinned set is busy.
DEFAULT_OPENROUTER_PROVIDER_ROUTING: dict = {
    "require_parameters": True,
    "allow_fallbacks": True,
    "sort": "throughput",
}

# CCR Desktop modelMetadata defaults for the non-GPU OpenRouter Cloud Flash
# Builder pack (the qwen4 -> deepseek -> glm spillover chain). Keys are bare
# OpenRouter model ids, lowercased with any [1m] context suffix stripped.
# glm-pro / GLM-5.4 and the frontier models are deliberately absent so their
# existing (possibly user-tuned) metadata is never touched.
_OPENROUTER_CLOUD_FLASH_MODELS: dict[str, dict] = {
    "qwen/qwen4-35b-a3b": {"contextWindow": 262144, "maxContextWindow": 262144},
    "deepseek/deepseek-v4.1-flash": {"contextWindow": 131072, "maxContextWindow": 131072},
    "z-ai/glm-5.3-flash": {"contextWindow": 131072, "maxContextWindow": 131072},
}

PROVIDER_PRESETS: dict[str, dict] = {
    "openrouter": {
        "name": "OpenRouter",
        "api_base_url": "https://openrouter.ai/api/v1",
        "default_models": list(FRONTIER_GEMINI_PACK),
        "requires_key": True,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": True,
        "default_provider_routing": copy.deepcopy(DEFAULT_OPENROUTER_PROVIDER_ROUTING),
    },
    "google_gemini": {
        "name": "Google Gemini",
        "api_base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "default_models": [
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-4-hydrogen",
        ],
        "requires_key": True,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": False,
    },
    "openai": {
        "name": "OpenAI",
        "api_base_url": "https://api.openai.com/v1",
        "default_models": [
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6-luna",
        ],
        "requires_key": True,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": False,
    },
    "vllm": {
        "name": "vLLM",
        "api_base_url": "http://127.0.0.1:8100/v1",
        "default_models": ["qwen4-35b-a3b"],
        "requires_key": False,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": True,
    },
    # Basalt v0.9.0 exposes OpenAI-compatible (/v1/chat/completions, /v1/models)
    # and native Anthropic (/v1/messages, /v1/messages/count_tokens) APIs.
    "basalt": {
        "name": "Basalt",
        "api_base_url": "http://127.0.0.1:8085/v1",
        "default_models": ["qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4"],
        "requires_key": False,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": True,
    },
    # Default-off LAN compute node (e.g., Apple Silicon M4 MacBook over LAN/Tailscale).
    # Placeholder loopback URL only; configure actual LAN/Tailscale host via registry.
    "lan-m4": {
        "name": "M4 LAN Compute",
        "api_base_url": "http://127.0.0.1:8086/v1",
        "default_models": ["qwen4-35b-a3b"],
        "requires_key": False,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": True,
    },
    "custom": {
        "name": "Custom",
        "api_base_url": "",
        "default_models": [],
        "requires_key": True,
        "type": "openai_chat_completions",
        "supports_anthropic_messages": False,
    },
}

_SHORTHAND_ROUTES: dict[str, tuple[str, str]] = {
    "antigravity-pro": ("OpenRouter", "google/gemini-4-neon"),
    "antigravity-flash": ("OpenRouter", "google/gemini-4-argon"),
    "antigravity-flash-lite": ("OpenRouter", "google/gemini-4-hydrogen"),
    "codex-gpt": ("OpenRouter", "openai/gpt-6.2-sol"),
    "codex-mini": ("OpenRouter", "openai/gpt-6-luna"),
    "qwen4": ("OpenRouter", "qwen/qwen4-35b-a3b"),
    "deepseek": ("OpenRouter", "deepseek/deepseek-v4.1-flash"),
    "glm": ("OpenRouter", "z-ai/glm-5.3-flash"),
    "glm-pro": ("OpenRouter", "z-ai/glm-5.4"),
    "local-basalt": ("Basalt", "qwen4-35b-a3b"),
    "local-vllm": ("vLLM", "qwen4-35b-a3b"),
    "lan-m4": ("M4 LAN Compute", "qwen4-35b-a3b"),
    "qwen4-35b-a3b-nvfp4": ("Basalt", "Qwen4-35B-A3B-NVFP4"),
}

_BASALT_DEFAULT_URL = "http://127.0.0.1:8085"


def get_basalt_api_base_url() -> str:
    """Return the Basalt OpenAI-compatible API base (env override, /v1 appended)."""
    base = (
        os.environ.get("WOLFEPACK_BASALT_URL")
        or os.environ.get("BASALT_URL")
        or _BASALT_DEFAULT_URL
    ).strip()
    base = base.rstrip("/")
    if base.lower().endswith("/v1"):
        base = base[:-3]
    return f"{base or _BASALT_DEFAULT_URL}/v1"

_VALID_SLOT_KEYS = frozenset({"alpha", "beta", "pup", "reviewer", "scout"})
_BRACKET_SUFFIX_RE = re.compile(r"\[[^\]]+\]$")
_WRITE_LOCK = threading.Lock()
_MAX_BACKUPS = 5
_SQLITE_TIMEOUT_SEC = 5.0
_GATEWAY_PROBE_TIMEOUT_SEC = 0.4


def find_ccr_config_db(override_path: str | os.PathLike | None = None) -> pathlib.Path | None:
    """Locate CCR's ``config.sqlite`` across platforms, or verify ``override_path``."""
    if override_path is not None:
        candidate = pathlib.Path(override_path).expanduser()
        return candidate if candidate.is_file() else None

    candidates: list[pathlib.Path] = []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(pathlib.Path(appdata) / "claude-code-router" / "config.sqlite")

    home = pathlib.Path.home()
    candidates.extend([
        home / "Library" / "Application Support" / "claude-code-router" / "config.sqlite",
        home / ".config" / "claude-code-router" / "config.sqlite",
        home / ".claude-code-router" / "config.sqlite",
    ])

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


_DEFAULT_REASONING_LEVELS: list[dict] = [
    {"description": "Low", "effort": "low"},
    {"description": "Medium", "effort": "medium"},
    {"description": "High", "effort": "high"},
    {"description": "Max", "effort": "max"},
]

_ANTHROPIC_MESSAGES_PROVIDERS = frozenset({"basalt", "vllm", "openrouter"})


def _strip_v1_suffix(url: str) -> str:
    """Strip trailing slashes and a trailing ``/v1`` segment to reach the provider root URL."""
    text = str(url or "").strip().rstrip("/")
    if text.lower().endswith("/v1"):
        text = text[:-3]
    return text


def _build_default_capabilities(provider_name: str, api_base_url: str) -> list[dict]:
    """Default CCR Desktop capability entries for a provider's detected endpoints."""
    base = str(api_base_url or "").strip().rstrip("/")
    caps: list[dict] = [
        {
            "baseUrl": base,
            "endpoint": f"{base}/chat/completions",
            "source": "detected",
            "type": "openai_chat_completions",
        }
    ]
    if str(provider_name or "").strip().lower() in _ANTHROPIC_MESSAGES_PROVIDERS:
        root_base = _strip_v1_suffix(base)
        caps.append(
            {
                "baseUrl": root_base,
                "endpoint": f"{root_base}/v1/messages",
                "source": "detected",
                "type": "anthropic_messages",
            }
        )
    return caps


def _default_provider_type(provider_name: str) -> str:
    """Default CCR provider transport type; every provider speaks OpenAI chat completions."""
    return "openai_chat_completions"


def _default_model_metadata_for(provider_name: str, model_id: str) -> dict | None:
    """Default CCR Desktop ``modelMetadata`` for known local runtimes and the
    OpenRouter Cloud Flash pack, else ``None``.

    The OpenRouter branch only knows the three non-GPU Cloud Flash Builder
    models (case-insensitive, ``[1m]`` suffix stripped). Frontier and glm-pro
    models return ``None`` so ``_ensure_provider_schema`` leaves any existing
    (possibly user-tuned) metadata untouched.
    """
    name = str(provider_name or "").strip().lower()
    if name == "basalt":
        return {
            "contextWindow": 262144,
            "contextWindowPinned": True,
            "maxContextWindow": 262144,
            "supportedReasoningLevels": copy.deepcopy(_DEFAULT_REASONING_LEVELS),
            "supportsReasoningSummaries": True,
        }
    if name == "vllm":
        return {
            "contextWindow": 65536,
            "contextWindowPinned": True,
            "maxContextWindow": 65536,
            "supportedReasoningLevels": copy.deepcopy(_DEFAULT_REASONING_LEVELS),
            "supportsReasoningSummaries": True,
        }
    if name == "openrouter":
        key = _strip_bracket_suffix(str(model_id or "")).strip().lower()
        pack = _OPENROUTER_CLOUD_FLASH_MODELS.get(key)
        if pack is None:
            return None
        return {
            "contextWindow": pack["contextWindow"],
            "maxContextWindow": pack["maxContextWindow"],
            "supportedReasoningLevels": copy.deepcopy(_DEFAULT_REASONING_LEVELS),
            "supportsReasoningSummaries": True,
            "providerRouting": copy.deepcopy(DEFAULT_OPENROUTER_PROVIDER_ROUTING),
        }
    return None


_VALID_PROVIDER_TYPES = frozenset(
    {"openai_chat_completions", "openai_responses", "anthropic_messages"}
)


def _ensure_provider_schema(
    provider: dict,
    *,
    api_base_url: str | None = None,
    explicit_type: str | None = None,
    explicit_capabilities: list | None = None,
    explicit_model_metadata: dict | None = None,
    explicit_enabled: bool | None = None,
    url_changed: bool = False,
) -> None:
    """Backfill CCR Desktop's required provider fields in place.

    CCR Desktop skips providers that lack ``type``, ``capabilities`` or
    ``modelMetadata`` until they are patched by hand and CCR is restarted, so
    every automated provider write runs this first. Existing non-empty values
    are preserved unless the caller passes an explicit override.
    """
    if not isinstance(provider, dict):
        raise ValueError("provider must be a dict.")

    name = str(provider.get("name") or "")
    if api_base_url is not None:
        effective_url = str(api_base_url).strip().rstrip("/")
    else:
        effective_url = str(provider.get("api_base_url") or "").strip().rstrip("/")

    existing_type = provider.get("type")
    if explicit_type is not None:
        if not isinstance(explicit_type, str) or not explicit_type.strip():
            raise ValueError("type must be a non-empty string.")
        cleaned_type = explicit_type.strip()
        if cleaned_type not in _VALID_PROVIDER_TYPES:
            raise ValueError(
                f"Invalid provider type {cleaned_type!r}; expected one of {sorted(_VALID_PROVIDER_TYPES)}."
            )
        provider["type"] = cleaned_type
    elif isinstance(existing_type, str) and existing_type.strip():
        provider["type"] = existing_type.strip()
    else:
        provider["type"] = _default_provider_type(name)

    if explicit_enabled is not None:
        if not isinstance(explicit_enabled, bool):
            raise ValueError("enabled must be a boolean.")
        provider["enabled"] = explicit_enabled
    elif "enabled" in provider:
        provider["enabled"] = bool(provider.get("enabled"))
    else:
        provider["enabled"] = True

    if explicit_capabilities is not None:
        if (
            not isinstance(explicit_capabilities, list)
            or len(explicit_capabilities) == 0
            or not all(isinstance(item, dict) for item in explicit_capabilities)
        ):
            raise ValueError("capabilities must be a non-empty list of dicts.")
        provider["capabilities"] = copy.deepcopy(explicit_capabilities)
    else:
        existing_caps = provider.get("capabilities")
        defaults = _build_default_capabilities(name, effective_url)
        if (
            url_changed
            or not isinstance(existing_caps, list)
            or len(existing_caps) == 0
        ):
            provider["capabilities"] = defaults
        else:
            # Merge any missing required default capability types (e.g. a legacy
            # entry that only had anthropic_messages or only openai_chat_completions).
            merged_caps = [copy.deepcopy(c) for c in existing_caps if isinstance(c, dict)]
            present_types = {str(c.get("type") or "").strip() for c in merged_caps}
            for default_cap in defaults:
                if default_cap["type"] not in present_types:
                    merged_caps.append(default_cap)
                    present_types.add(default_cap["type"])
            provider["capabilities"] = merged_caps

    meta = provider.get("modelMetadata")
    meta = dict(meta) if isinstance(meta, dict) else {}
    for model in provider.get("models") or []:
        if not isinstance(model, str) or not model.strip():
            continue
        if model in meta:
            continue
        default_meta = _default_model_metadata_for(name, model)
        if default_meta is not None:
            meta[model] = default_meta
    if explicit_model_metadata is not None:
        if not isinstance(explicit_model_metadata, dict):
            raise ValueError("modelMetadata must be a dict.")
        for key, value in explicit_model_metadata.items():
            meta[str(key)] = copy.deepcopy(value)
    provider["modelMetadata"] = meta


def _sanitize_provider(provider: dict) -> dict:
    """Return a public provider summary without ever exposing ``api_key``."""
    raw_models = provider.get("models")
    models = (
        [str(m) for m in raw_models if m is not None and str(m).strip()]
        if isinstance(raw_models, list)
        else []
    )
    caps = provider.get("capabilities")
    model_meta = provider.get("modelMetadata")
    return {
        "name": str(provider.get("name") or ""),
        "api_base_url": str(provider.get("api_base_url") or ""),
        "models": models,
        "type": str(provider.get("type") or ""),
        "enabled": bool(provider.get("enabled", True)),
        "capabilities": copy.deepcopy(caps) if isinstance(caps, list) else [],
        "modelMetadata": copy.deepcopy(model_meta) if isinstance(model_meta, dict) else {},
        "has_key": bool(str(provider.get("api_key") or "").strip()),
        "has_transformer": bool(provider.get("transformer")),
    }


def _sanitize_profile(profile: dict) -> dict:
    """Return a safe profile summary without exposing ``env`` values."""
    env = profile.get("env")
    env_keys = sorted(str(k) for k in env.keys()) if isinstance(env, dict) else []
    return {
        "id": str(profile.get("id") or ""),
        "name": str(profile.get("name") or ""),
        "agent": str(profile.get("agent") or ""),
        "scope": str(profile.get("scope") or ""),
        "enabled": bool(profile.get("enabled", False)),
        "model": str(profile.get("model") or ""),
        "opusModel": str(profile.get("opusModel") or ""),
        "sonnetModel": str(profile.get("sonnetModel") or ""),
        "haikuModel": str(profile.get("haikuModel") or ""),
        "fableModel": str(profile.get("fableModel") or ""),
        "settingsFile": str(profile.get("settingsFile") or ""),
        "env_keys": env_keys,
    }


def _backup_sqlite(db_path: pathlib.Path) -> pathlib.Path:
    """Copy ``db_path`` to a timestamped backup and prune to the 5 newest."""
    utc_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%fZ")
    bak_path = db_path.with_name(f"config.sqlite.wolfeden-bak-{utc_stamp}")
    shutil.copy2(db_path, bak_path)

    backups = sorted(
        db_path.parent.glob("*.wolfeden-bak-*"),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    for stale in backups[_MAX_BACKUPS:]:
        try:
            stale.unlink()
        except OSError:
            pass
    return bak_path


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "lock" in msg or "busy" in msg


def _read_config_ro(db_path: pathlib.Path) -> dict:
    """Read and parse ``app_config`` row ``key = 'default'`` in read-only URI mode."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_SEC)
    try:
        row = conn.execute(
            "SELECT value_json FROM app_config WHERE key = 'default'"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_locked_error(exc):
            raise RuntimeError(
                f"CCR config database is locked; retry shortly: {exc}"
            ) from exc
        raise
    finally:
        conn.close()

    if row is None or row[0] is None:
        raise ValueError("CCR config database is missing the 'default' app_config row.")
    cfg = json.loads(row[0])
    if not isinstance(cfg, dict):
        raise ValueError("CCR 'default' app_config value is not a JSON object.")
    return cfg


def _probe_gateway(host: str, port: int) -> bool:
    """Return True if the CCR gateway responds over HTTP within 0.4s."""
    target_host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    url = f"http://{target_host}:{port}/"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=_GATEWAY_PROBE_TIMEOUT_SEC):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return False


def get_ccr_status(
    db_path: str | os.PathLike | None = None,
    probe_gateway: bool = True,
) -> dict:
    """Return sanitized CCR gateway, provider, and profile status."""
    target = find_ccr_config_db(db_path)
    if target is None:
        return {
            "installed": False,
            "db_path": None,
            "gateway": {
                "enabled": False,
                "host": "127.0.0.1",
                "port": 3456,
                "running": False,
            },
            "providers": [],
            "profiles": [],
            "presets": copy.deepcopy(PROVIDER_PRESETS),
            "frontier_pack": list(FRONTIER_GEMINI_PACK),
        }

    cfg = _read_config_ro(target)
    gw_raw = cfg.get("gateway")
    gw = gw_raw if isinstance(gw_raw, dict) else {}
    host = str(gw.get("host") or cfg.get("HOST") or "127.0.0.1")
    try:
        port = int(gw.get("port") or cfg.get("PORT") or 3456)
    except (TypeError, ValueError):
        port = 3456
    enabled = bool(gw.get("enabled", False))
    running = _probe_gateway(host, port) if probe_gateway else False

    raw_providers = cfg.get("Providers")
    providers = (
        [_sanitize_provider(p) for p in raw_providers if isinstance(p, dict)]
        if isinstance(raw_providers, list)
        else []
    )

    profile_section = cfg.get("profile")
    raw_profiles = (
        profile_section.get("profiles") if isinstance(profile_section, dict) else None
    )
    profiles = (
        [_sanitize_profile(pr) for pr in raw_profiles if isinstance(pr, dict)]
        if isinstance(raw_profiles, list)
        else []
    )

    return {
        "installed": True,
        "db_path": str(target),
        "gateway": {
            "enabled": enabled,
            "host": host,
            "port": port,
            "running": running,
        },
        "providers": providers,
        "profiles": profiles,
        "presets": copy.deepcopy(PROVIDER_PRESETS),
        "frontier_pack": list(FRONTIER_GEMINI_PACK),
    }


def _strip_bracket_suffix(model_id: str) -> str:
    return _BRACKET_SUFFIX_RE.sub("", model_id).strip()


def normalize_route_to_provider_model(route_key: str) -> tuple[str, str] | None:
    """Normalize a WolfeDen model key or route into ``(provider_name, model_id)``.

    Returns ``None`` for native ``claude-*`` models or unprefixed single-segment
    model slugs.
    """
    if not isinstance(route_key, str):
        return None
    raw = _strip_bracket_suffix(route_key.strip())
    if not raw:
        return None

    lowered = raw.lower()
    if lowered.startswith("claude-"):
        return None

    if lowered in _SHORTHAND_ROUTES:
        return _SHORTHAND_ROUTES[lowered]

    if "/" in raw:
        prefix, rest = raw.split("/", 1)
        prefix_l = prefix.strip().lower()
        rest_clean = _strip_bracket_suffix(rest.strip())
        if not rest_clean:
            return None
        if prefix_l == "openrouter":
            return ("OpenRouter", rest_clean)
        if prefix_l == "ollama":
            # Ollama is no longer a supported CCR provider; reject explicitly so
            # the route is not silently caught by the generic OpenRouter fallback.
            return None
        if prefix_l == "vllm":
            return ("vLLM", rest_clean)
        if prefix_l == "basalt":
            return ("Basalt", rest_clean)
        if prefix.strip():
            return ("OpenRouter", raw)

    return None


def _resolve_existing_db(db_path: str | os.PathLike | None) -> pathlib.Path:
    if db_path is not None:
        target = pathlib.Path(db_path).expanduser()
        if not target.is_file():
            raise FileNotFoundError(f"CCR config database not found: {target}")
        return target
    target = find_ccr_config_db()
    if target is None:
        raise FileNotFoundError("CCR config database not found.")
    return target


def _find_provider(providers: list, name: str) -> dict | None:
    needle = name.strip().lower()
    for provider in providers:
        if isinstance(provider, dict) and str(provider.get("name") or "").strip().lower() == needle:
            return provider
    return None


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _resolve_route_with_fallback(
    raw_model: str,
    provider_name: str | None,
) -> tuple[str, str] | None:
    """Resolve a model route, falling back to ``provider_name`` for single-segment slugs."""
    if not isinstance(raw_model, str):
        raise ValueError(f"Model identifier must be a string, got {type(raw_model).__name__}.")
    cleaned = _strip_bracket_suffix(raw_model.strip())
    if not cleaned:
        return None
    if cleaned.lower().startswith("claude-"):
        return None

    resolved = normalize_route_to_provider_model(cleaned)
    if resolved is not None:
        return resolved

    if "/" not in cleaned and provider_name and provider_name.strip():
        return (provider_name.strip(), cleaned)

    raise ValueError(f"Unable to resolve model route: {raw_model!r}")


def _upsert_isolated_ccr_profile(
    cfg: dict,
    profile_name: str | None,
    slot_routes: dict[str, str],
) -> str:
    """Create or update an isolated ``scope='ccr'`` profile without touching ``claudeCode``."""
    profile_section = cfg.get("profile")
    if not isinstance(profile_section, dict):
        profile_section = {}
        cfg["profile"] = profile_section

    profiles = profile_section.get("profiles")
    if not isinstance(profiles, list):
        profiles = []
        profile_section["profiles"] = profiles

    target_name = (profile_name or "").strip() or "WolfeDen"
    target_id = _slugify(target_name) or "wolfeden-ccr"
    if target_name == "WolfeDen":
        target_id = "wolfeden-ccr"

    existing: dict | None = None
    for entry in profiles:
        if not isinstance(entry, dict) or entry.get("scope") != "ccr":
            continue
        entry_id = str(entry.get("id") or "").strip().lower()
        entry_name = str(entry.get("name") or "").strip().lower()
        if entry_id == target_id.lower() or entry_name == target_name.lower():
            existing = entry
            break

    if existing is None:
        existing = {
            "id": target_id,
            "name": target_name,
            "agent": "claude-code",
            "scope": "ccr",
            "enabled": True,
            "settingsFile": "~/.claude/settings.json",
            "env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"},
        }
        profiles.append(existing)
    else:
        existing["name"] = target_name
        existing["agent"] = "claude-code"
        existing["scope"] = "ccr"
        existing["enabled"] = True
        existing["settingsFile"] = existing.get("settingsFile") or "~/.claude/settings.json"
        if not isinstance(existing.get("env"), dict):
            existing["env"] = {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"}

    for field, route in slot_routes.items():
        if route:
            existing[field] = route

    return str(existing["id"])


def _build_slot_routes_from_pack(
    profile_slots: dict,
    providers: list,
    default_provider_name: str | None,
) -> dict[str, str]:
    """Map WolfeDen pack slots to CCR ``<ProviderName>,<model_id>`` profile fields."""
    if not isinstance(profile_slots, dict):
        raise ValueError("profile_slots must be a dict.")
    unknown_keys = set(profile_slots.keys()) - _VALID_SLOT_KEYS
    if unknown_keys:
        raise ValueError(f"Invalid profile_slots keys: {sorted(unknown_keys)}")

    resolved_slots: dict[str, str] = {}
    for slot_key, raw_val in profile_slots.items():
        if raw_val is None or not str(raw_val).strip():
            continue
        pair = _resolve_route_with_fallback(str(raw_val), default_provider_name)
        if pair is None:
            continue
        prov_name, model_id = pair
        matched = _find_provider(providers, prov_name)
        canonical_prov = str(matched["name"]) if matched is not None else prov_name
        resolved_slots[slot_key] = f"{canonical_prov},{model_id}"

    field_candidates = (
        ("opusModel", ("alpha", "reviewer")),
        ("sonnetModel", ("beta", "pup")),
        ("haikuModel", ("scout",)),
        ("model", ("pup", "beta")),
        ("fableModel", ("alpha",)),
    )
    mapped: dict[str, str] = {}
    for field, keys in field_candidates:
        for key in keys:
            if key in resolved_slots:
                mapped[field] = resolved_slots[key]
                break
    return mapped


def _run_locked_config_update(db_path: pathlib.Path, mutator) -> tuple[pathlib.Path, object]:
    """Backup ``db_path`` and execute an atomic ``BEGIN IMMEDIATE`` update on ``app_config``."""
    with _WRITE_LOCK:
        bak_path = _backup_sqlite(db_path)
        conn = sqlite3.connect(
            str(db_path),
            timeout=_SQLITE_TIMEOUT_SEC,
            isolation_level=None,
        )
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value_json FROM app_config WHERE key = 'default'"
            ).fetchone()
            if row is None or row[0] is None:
                raise ValueError(
                    "CCR config database is missing the 'default' app_config row."
                )
            cfg = json.loads(row[0])
            if not isinstance(cfg, dict):
                raise ValueError("CCR 'default' app_config value is not a JSON object.")

            result = mutator(cfg)

            updated_at = (
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            )
            new_json = json.dumps(cfg, ensure_ascii=False)
            conn.execute(
                "UPDATE app_config SET value_json = ?, updated_at = ? WHERE key = 'default'",
                (new_json, updated_at),
            )
            conn.execute("COMMIT")
            return bak_path, result
        except sqlite3.OperationalError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            if _is_locked_error(exc):
                raise RuntimeError(
                    f"CCR config database is locked; retry shortly: {exc}"
                ) from exc
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def sync_models_to_ccr(
    models: list[str] | tuple[str, ...],
    provider_name: str = "OpenRouter",
    profile_slots: dict[str, str] | None = None,
    profile_name: str | None = None,
    db_path: str | os.PathLike | None = None,
) -> dict:
    """Register missing models on matching CCR providers and optionally sync a CCR profile."""
    if not isinstance(models, (list, tuple)):
        raise ValueError("models must be a list or tuple of model identifiers.")
    if not models and not profile_slots:
        raise ValueError("Provide at least one model or profile_slots to sync.")

    resolved_targets: list[tuple[str, str]] = []
    for item in models:
        pair = _resolve_route_with_fallback(item, provider_name)
        if pair is not None:
            resolved_targets.append(pair)

    if profile_slots is not None:
        if not isinstance(profile_slots, dict):
            raise ValueError("profile_slots must be a dict.")
        unknown_keys = set(profile_slots.keys()) - _VALID_SLOT_KEYS
        if unknown_keys:
            raise ValueError(f"Invalid profile_slots keys: {sorted(unknown_keys)}")

    target_db = _resolve_existing_db(db_path)

    def _mutate(cfg: dict) -> tuple[list[str], str | None]:
        providers = cfg.get("Providers")
        if not isinstance(providers, list):
            providers = []
            cfg["Providers"] = providers

        matched_pairs: list[tuple[dict, str]] = []
        for target_prov_name, model_id in resolved_targets:
            matched = _find_provider(providers, target_prov_name)
            if matched is None:
                raise ValueError(
                    f"CCR provider {target_prov_name!r} is not configured; add it first."
                )
            matched_pairs.append((matched, model_id))

        added_models: list[str] = []
        for matched, model_id in matched_pairs:
            existing_models = matched.get("models")
            if not isinstance(existing_models, list):
                existing_models = []
                matched["models"] = existing_models
            if model_id not in existing_models:
                existing_models.append(model_id)
                added_models.append(f"{matched['name']}/{model_id}")
            # Backfill CCR Desktop's required schema fields so legacy providers
            # (written before type/capabilities/modelMetadata existed) load cleanly.
            _ensure_provider_schema(matched)

        updated_profile: str | None = None
        if profile_slots is not None:
            slot_routes = _build_slot_routes_from_pack(
                profile_slots,
                providers,
                provider_name,
            )
            if slot_routes:
                updated_profile = _upsert_isolated_ccr_profile(
                    cfg,
                    profile_name,
                    slot_routes,
                )

        return added_models, updated_profile

    bak_path, (added_models, updated_profile) = _run_locked_config_update(
        target_db,
        _mutate,
    )
    return {
        "ok": True,
        "added_models": added_models,
        "updated_profile": updated_profile,
        "backup_path": str(bak_path),
        "status": get_ccr_status(db_path=target_db, probe_gateway=False),
        "note": "Restart or reload CCR gateway if new models don't appear immediately.",
    }


def _parse_models_input(raw_models: object) -> list[str]:
    if raw_models is None:
        return []
    if isinstance(raw_models, str):
        parts = [p.strip() for p in re.split(r"[,\n]+", raw_models)]
    elif isinstance(raw_models, (list, tuple)):
        parts = []
        for item in raw_models:
            if not isinstance(item, str):
                raise ValueError("Every model entry must be a string.")
            parts.append(item.strip())
    else:
        raise ValueError("models must be a list of strings or a comma-separated string.")

    deduped: list[str] = []
    seen: set[str] = set()
    for part in parts:
        clean = _strip_bracket_suffix(part)
        if clean and clean not in seen:
            seen.add(clean)
            deduped.append(clean)
    return deduped


def _validate_api_base_url(raw_url: object) -> str:
    url = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "api_base_url must be a valid http:// or https:// URL."
        )
    return url


def upsert_ccr_provider(
    payload: dict,
    db_path: str | os.PathLike | None = None,
) -> dict:
    """Create or update a CCR provider entry safely without ever returning ``api_key``."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict.")

    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 64:
        raise ValueError("Provider name must be between 1 and 64 characters.")

    raw_api_base_url = str(payload.get("api_base_url") or "").strip()
    has_basalt_env = bool(
        (os.environ.get("WOLFEPACK_BASALT_URL") or os.environ.get("BASALT_URL") or "").strip()
    )
    is_default_basalt_url = raw_api_base_url.rstrip("/").lower() == f"{_BASALT_DEFAULT_URL}/v1"
    if name.lower() == "basalt" and (not raw_api_base_url or (has_basalt_env and is_default_basalt_url)):
        # Let WOLFEPACK_BASALT_URL / BASALT_URL override the Basalt endpoint dynamically.
        api_base_url = _validate_api_base_url(get_basalt_api_base_url())
    else:
        api_base_url = _validate_api_base_url(raw_api_base_url)
    parsed_models = _parse_models_input(payload.get("models"))
    raw_api_key = (
        str(payload.get("api_key")).strip()
        if payload.get("api_key") is not None
        else ""
    )
    create_profile = bool(payload.get("create_profile"))
    profile_name = payload.get("profile_name")

    target_db = _resolve_existing_db(db_path)

    def _mutate(cfg: dict) -> tuple[dict, bool]:
        providers = cfg.get("Providers")
        if not isinstance(providers, list):
            providers = []
            cfg["Providers"] = providers

        existing = _find_provider(providers, name)
        created = existing is None
        url_changed = False

        if existing is not None:
            old_url = str(existing.get("api_base_url") or "").strip().rstrip("/")
            norm_url = api_base_url.rstrip("/")
            url_changed = old_url != norm_url
            existing["api_base_url"] = norm_url
            current_models = existing.get("models")
            merged_models = (
                [str(m) for m in current_models if m is not None and str(m).strip()]
                if isinstance(current_models, list)
                else []
            )
            seen = set(merged_models)
            for model_id in parsed_models:
                if model_id not in seen:
                    seen.add(model_id)
                    merged_models.append(model_id)
            existing["models"] = merged_models
            if raw_api_key:
                existing["api_key"] = raw_api_key
            if "transformer" in payload:
                existing["transformer"] = payload["transformer"]
            target_provider = existing
        else:
            target_provider = {
                "id": _slugify(name) or "custom-provider",
                "name": name,
                "api_base_url": api_base_url.rstrip("/"),
                "api_key": raw_api_key,
                "models": list(parsed_models),
                "transformer": payload.get("transformer") if "transformer" in payload else None,
            }
            providers.append(target_provider)

        _ensure_provider_schema(
            target_provider,
            api_base_url=api_base_url,
            explicit_type=payload.get("type"),
            explicit_capabilities=payload.get("capabilities"),
            explicit_model_metadata=payload.get("modelMetadata"),
            explicit_enabled=payload.get("enabled"),
            url_changed=url_changed,
        )

        profile_models = target_provider.get("models") or []
        if create_profile and profile_models:
            prov_label = str(target_provider["name"])
            primary = f"{prov_label},{profile_models[0]}"
            secondary = f"{prov_label},{profile_models[1 if len(profile_models) > 1 else 0]}"
            fast = f"{prov_label},{profile_models[-1]}"
            slot_routes = {
                "opusModel": primary,
                "sonnetModel": secondary,
                "haikuModel": fast,
                "model": primary,
                "fableModel": primary,
            }
            _upsert_isolated_ccr_profile(
                cfg,
                str(profile_name) if profile_name else prov_label,
                slot_routes,
            )

        return _sanitize_provider(target_provider), created

    bak_path, (sanitized_provider, created) = _run_locked_config_update(
        target_db,
        _mutate,
    )
    return {
        "ok": True,
        "provider": sanitized_provider,
        "created": created,
        "backup_path": str(bak_path),
        "status": get_ccr_status(db_path=target_db, probe_gateway=False),
    }
