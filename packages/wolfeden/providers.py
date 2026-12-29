"""WolfeDen provider catalog, pack profiles, detection, and single-turn adapters.

Stdlib-only module; optional provider SDKs are imported lazily inside functions.
"""

import copy
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
import permissions as _permissions  # noqa: E402
import antigravity_store as _agy_store  # noqa: E402
import disabled_stack_guard as _disabled_stack_guard  # noqa: E402

PROFILES_PATH = pathlib.Path.home() / ".claude" / "wolfeden-profiles.json"

VALID_FAILOVERS = ("low_spend", "swap_neon", "swap_codex", "pause")
VALID_VIEW_MODES = ("all", "isolated")
VALID_EXHAUSTION_ACTIONS = ("handoff_and_stop", "continue_api")
VALID_NATIVE_UNAVAILABLE_ACTIONS = ("confirm_openrouter", "warn_and_openrouter", "block_api_fallback")
VALID_OPENROUTER_FAILURE_ACTIONS = ("fallback_closest_or", "fallback_local", "fail_stop")
SLOT_ROLES = ("alpha", "beta", "pup", "reviewer", "scout")

# Default cloud fallback chain, highest priority first.
DEFAULT_CLOUD_FALLBACK_CHAIN = ("qwen4", "deepseek", "glm")

DEFAULT_ROUTING_POLICY = {
    "on_native_unavailable": "confirm_openrouter",
    "on_openrouter_failure": "fallback_closest_or",
    "warn_on_api_credits": True,
    "warn_on_model_mismatch": True,
    "closest_model_order": [
        "OpenRouter/qwen/qwen4-35b-a3b",
        "OpenRouter/deepseek/deepseek-v4.1-flash",
        "OpenRouter/z-ai/glm-5.3-flash",
        "OpenRouter/z-ai/glm-5.4",
        "OpenRouter/google/gemini-4-neon",
        "OpenRouter/google/gemini-4-carbon",
        "OpenRouter/openai/gpt-6.2-sol",
        "OpenRouter/deepseek/deepseek-v4-pro",
        "basalt/qwen4-35b-a3b",
        "vLLM/qwen4-35b-a3b",
    ],
}

AGY_MODEL_MAP = {
    "antigravity-pro": "gemini-4-neon",
    "gemini-4-neon": "gemini-4-neon",
    "antigravity-carbon": "gemini-4-carbon",
    "antigravity-helium": "gemini-helium",
    "helium": "gemini-helium",
    "gemini-helium": "gemini-helium",
    "antigravity-flash": "gemini-4-hydrogen",
    "antigravity-flash-lite": "gemini-4-hydrogen",
}

# Fallbacks for `codex -m <model>` / `codex -c model_reasoning_effort=<effort>`
# (wp-4y0.28). resolve_codex_model prefers the tail of the alias's OpenRouter
# slug from PROVIDER_MODELS (e.g. "OpenRouter/openai/gpt-6.2-astra" ->
# "gpt-6.2-astra") and only consults this map when that is absent.
CODEX_MODEL_MAP = {
    "codex-astra": "gpt-6.2-astra",
    "codex-gpt": "gpt-6.2-sol",
    "codex-mini": "gpt-6-luna",
}
CODEX_EFFORT_MAP = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}

DEFAULT_FAILOVER_POLICY = {
    "enabled": True,
    "threshold_pct": 95,
    "exhaustion_action": "handoff_and_stop",
    "api_fallback_model": "qwen4",
    "cloud_fallback_chain": list(DEFAULT_CLOUD_FALLBACK_CHAIN),
    "active_failover": None,
}

PROVIDER_ORDER = (
    "claude",
    "antigravity",
    "codex",
    "openrouter",
    "local-basalt",
    "local-vllm",
    "lan-m4",
)

PROVIDER_LABELS = {
    "claude": "Claude Code",
    "antigravity": "Antigravity (Gemini)",
    "codex": "Codex (OpenAI)",
    "openrouter": "OpenRouter (CCR)",
    "local-basalt": "Local Basalt",
    "local-vllm": "Local vLLM",
    "lan-m4": "M4 MacBook LAN Compute",
}

PROVIDER_MODELS = {
    "claude-fable": {
        "id": "claude-fable",
        "label": "Claude Fable 5.2 (Orchestrator)",
        "provider_id": "claude",
        "family": "claude",
        "openrouter_model": None,
        "context_window": 1_000_000,
        "is_local": False,
        "is_subscription": True,
    },
    "claude-opus": {
        "id": "claude-opus",
        "label": "Claude Opus 5.5",
        "provider_id": "claude",
        "family": "claude",
        "openrouter_model": None,
        "context_window": 1_000_000,
        "is_local": False,
        "is_subscription": True,
    },
    "claude-sonnet": {
        "id": "claude-sonnet",
        "label": "Claude Sonnet 5.5",
        "provider_id": "claude",
        "family": "claude",
        "openrouter_model": None,
        "context_window": 1_000_000,
        "is_local": False,
        "is_subscription": True,
    },
    "antigravity-pro": {
        "id": "antigravity-pro",
        "label": "Gemini 4 Neon (Orchestrator)",
        "provider_id": "antigravity",
        "family": "antigravity",
        "openrouter_model": "OpenRouter/google/gemini-4-neon",
        "context_window": 1_048_576,
        "is_local": False,
        "is_subscription": False,
    },
    "antigravity-carbon": {
        "id": "antigravity-carbon",
        "label": "Gemini 4 Carbon",
        "provider_id": "antigravity",
        "family": "antigravity",
        "openrouter_model": "OpenRouter/google/gemini-4-carbon",
        "context_window": 1_048_576,
        "is_local": False,
        "is_subscription": False,
    },
    "antigravity-helium": {
        "id": "antigravity-helium",
        "label": "Gemini 4 Helium",
        "provider_id": "antigravity",
        "family": "antigravity",
        "agy_model": "gemini-helium-high",
        "effort_variants": [
            "gemini-helium-low",
            "gemini-helium-medium",
            "gemini-helium-high",
            "gemini-helium-xhigh",
        ],
        "openrouter_model": None,
        "context_window": 1_048_576,
        "is_local": False,
        "is_subscription": False,
        "billing_source": "plan",
        "billing_label": "Antigravity Plan",
    },
    "antigravity-flash": {
        "id": "antigravity-flash",
        "label": "Gemini 4 Argon",
        "provider_id": "antigravity",
        "family": "antigravity",
        "openrouter_model": "OpenRouter/google/gemini-4-argon",
        "context_window": 1_048_576,
        "is_local": False,
        "is_subscription": False,
    },
    "antigravity-flash-lite": {
        "id": "antigravity-flash-lite",
        "label": "Gemini 4 Hydrogen",
        "provider_id": "antigravity",
        "family": "antigravity",
        "openrouter_model": "OpenRouter/google/gemini-4-hydrogen",
        "context_window": 1_048_576,
        "is_local": False,
        "is_subscription": False,
    },
    "codex-astra": {
        "id": "codex-astra",
        "label": "GPT-6.2 Astra (Orchestrator)",
        "provider_id": "codex",
        "family": "codex",
        "openrouter_model": "OpenRouter/openai/gpt-6.2-astra",
        "context_window": 1_050_000,
        "is_local": False,
        "is_subscription": False,
    },
    "codex-gpt": {
        "id": "codex-gpt",
        "label": "GPT-6.2 Sol",
        "provider_id": "codex",
        "family": "codex",
        "openrouter_model": "OpenRouter/openai/gpt-6.2-sol",
        "context_window": 1_050_000,
        "is_local": False,
        "is_subscription": False,
    },
    "codex-mini": {
        "id": "codex-mini",
        "label": "GPT-6 Luna",
        "provider_id": "codex",
        "family": "codex",
        "openrouter_model": "OpenRouter/openai/gpt-6-luna",
        "context_window": 1_050_000,
        "is_local": False,
        "is_subscription": False,
    },
    "qwen4": {
        "id": "qwen4",
        "label": "Qwen4 35B-A3B (OpenRouter)",
        "provider_id": "openrouter",
        "family": "qwen",
        "openrouter_model": "OpenRouter/qwen/qwen4-35b-a3b",
        "context_window": 262_144,
        "input_per_m": 0.02,
        "output_per_m": 0.15,
        "is_local": False,
        "is_subscription": False,
    },
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek V4.1 Flash",
        "provider_id": "openrouter",
        "family": "deepseek",
        "openrouter_model": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
        "context_window": 1_000_000,
        "is_local": False,
        "is_subscription": False,
    },
    "glm": {
        "id": "glm",
        "label": "GLM-5.3 Flash",
        "provider_id": "openrouter",
        "family": "glm",
        "openrouter_model": "OpenRouter/z-ai/glm-5.3-flash[1m]",
        "context_window": 1_000_000,
        "is_local": False,
        "is_subscription": False,
    },
    "glm-pro": {
        "id": "glm-pro",
        "label": "GLM-5.4 Pro",
        "provider_id": "openrouter",
        "family": "glm",
        "openrouter_model": "OpenRouter/z-ai/glm-5.4",
        "context_window": 200_000,
        "is_local": False,
        "is_subscription": False,
    },
    "local-basalt": {
        "id": "local-basalt",
        "label": "Local Basalt (Qwen4 35B-A3B)",
        "provider_id": "local-basalt",
        "family": "qwen",
        "openrouter_model": "basalt/qwen4-35b-a3b",
        "context_window": 262_144,
        "is_local": True,
        "is_subscription": False,
        "billing_source": "local",
        "billing_label": "Local Basalt ($0)",
        "supports_anthropic_api": True,
    },
    "local-vllm": {
        "id": "local-vllm",
        "label": "Local vLLM (Qwen4 35B-A3B)",
        "provider_id": "local-vllm",
        "family": "qwen",
        "openrouter_model": "vLLM/qwen4-35b-a3b",
        "context_window": 65_536,
        "is_local": True,
        "is_subscription": False,
    },
    "lan-m4": {
        "id": "lan-m4",
        "label": "M4 MacBook LAN Compute (default-off)",
        "provider_id": "lan-m4",
        "family": "qwen",
        "openrouter_model": None,
        "context_window": 65_536,
        "is_local": True,
        "is_subscription": False,
        "billing_source": "local",
        "billing_label": "M4 LAN Compute ($0)",
        "default_off": True,
        "node_class": "lan_compute",
        "supports_anthropic_api": True,
    },
}

DEFAULT_PROFILES = [
    {
        "id": "claude",
        "name": "Wolfe \u00b7 Claude",
        "icon": "wolf",
        "color": "#e89c52",
        "slots": {
            "alpha": "claude-opus",
            "beta": "claude-sonnet",
            "pup": "qwen4",
            "reviewer": "glm-pro",
            "scout": "local-vllm",
        },
        "failover": "low_spend",
        "builtin": True,
        "isolated": False,
        "enabled": True,
    },
    {
        "id": "neon",
        "name": "Neon \u00b7 Antigravity",
        "icon": "spark",
        "color": "#5bc0eb",
        "slots": {
            "alpha": "antigravity-pro",
            "beta": "antigravity-helium",
            "pup": "antigravity-helium",
            "reviewer": "glm-pro",
            "scout": "local-vllm",
        },
        "failover": "swap_codex",
        "builtin": True,
        "isolated": True,
        "enabled": True,
    },
    {
        "id": "codex",
        "name": "Codex \u00b7 GPT",
        "icon": "bolt",
        "color": "#6bc48c",
        "slots": {
            "alpha": "codex-gpt",
            "beta": "codex-mini",
            "pup": "codex-mini",
            "reviewer": "local-basalt",
            "scout": "local-vllm",
        },
        "failover": "swap_neon",
        "builtin": True,
        "isolated": True,
        "enabled": True,
    },
    {
        "id": "hybrid",
        "name": "Hybrid Pack",
        "icon": "layers",
        "color": "#b494ef",
        "slots": {
            "alpha": "claude-opus",
            "beta": "antigravity-pro",
            "pup": "qwen4",
            "reviewer": "glm-pro",
            "scout": "local-vllm",
        },
        "failover": "low_spend",
        "builtin": True,
        "isolated": False,
        "enabled": True,
    },
]

_FAILOVER_MODEL_MAP = {
    "swap_neon": "antigravity-pro",
    "swap_codex": "codex-gpt",
    "low_spend": "qwen4",
    "pause": None,
}

_BUILTIN_BY_ID = {p["id"]: p for p in DEFAULT_PROFILES}
_PROFILE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_DYNAMIC_MODEL_RE = re.compile(
    r"^(?:OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(?:\[1m\])?|vLLM/[A-Za-z0-9._:-]+|basalt/[A-Za-z0-9._:-]+|Basalt/[A-Za-z0-9._:-]+|Qwen4-35B-A3B-NVFP4|qwen4-35b-a3b-nvfp4|helium|gemini-helium(?:-(?:low|medium|high|xhigh))?|gemini-4-neon(?:-(?:low|medium|high|xhigh))?)$"
)


def is_supported_model_id(val):
    """Return True for built-in alias keys or validated OpenRouter/local model routes."""
    if not isinstance(val, str):
        return False
    cleaned = val.strip()
    return cleaned in PROVIDER_MODELS or bool(_DYNAMIC_MODEL_RE.match(cleaned))
_PROFILES_LOCK = threading.Lock()
_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
_LOCAL_PROBE_TIMEOUT_S = 0.4


def win_no_flash_subprocess_kwargs(extra_flags=0):
    """Return Windows subprocess kwargs that suppress console window flashes.

    Sets ``CREATE_NO_WINDOW`` (explicitly stripping ``DETACHED_PROCESS`` if
    present in ``extra_flags``, since Windows rejects the pair and detached
    parents cause grandchild PowerShell/conhost popups) plus
    ``STARTUPINFO(STARTF_USESHOWWINDOW, SW_HIDE)`` when available.
    Returns ``{}`` on non-Windows platforms.
    """
    if os.name != "nt":
        return {}
    flags = (int(extra_flags or 0) & ~_DETACHED_PROCESS) | getattr(
        subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW
    )
    kw = {"creationflags": flags}
    si_cls = getattr(subprocess, "STARTUPINFO", None)
    startf = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    if si_cls is not None and startf:
        si = si_cls()
        si.dwFlags |= startf
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kw["startupinfo"] = si
    return kw


MODEL_ONBOARDING_REQUIRED_FIELDS = (
    "id",
    "label",
    "provider_id",
    "family",
    "context_window",
    "is_local",
    "is_subscription",
)

# Maps route-level transport IDs returned by resolve_execution_route() onto
# their canonical execution-level transport contract in TRANSPORT_ONBOARDING_CONTRACT.
ROUTE_TO_EXECUTION_TRANSPORT = {
    "claude_cli": "native",
    "agy_cli": "agy_cli",
    "codex_cli": "cli",
    "local_http": "local_basalt",
    "openrouter_ccr": "ccr",
}

TRANSPORT_ONBOARDING_CONTRACT = {
    "native": {
        "id": "native",
        "standing_rules_target": "~/.claude/rules/wolfepack-standing-rules.md",
        "no_flash_wrapper": "win_no_flash_subprocess_kwargs",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "agy_cli": {
        "id": "agy_cli",
        "standing_rules_target": "~/.gemini/config/plugins/wolfepack/rules/AGENTS.md",
        "no_flash_wrapper": "win_no_flash_subprocess_kwargs",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "sdk": {
        "id": "sdk",
        "standing_rules_target": "~/.gemini/config/plugins/wolfepack/rules/AGENTS.md",
        "no_flash_wrapper": "in_process_sdk",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "cli": {
        "id": "cli",
        "standing_rules_target": "~/.codex/AGENTS.md",
        "no_flash_wrapper": "win_no_flash_subprocess_kwargs",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "local_basalt": {
        "id": "local_basalt",
        "standing_rules_target": "~/.claude/rules/wolfepack-standing-rules.md",
        "no_flash_wrapper": "win_no_flash_subprocess_kwargs",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "local_basalt_http": {
        "id": "local_basalt_http",
        "standing_rules_target": "inline_system_prompt",
        "no_flash_wrapper": "http_no_subprocess",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "ccr": {
        "id": "ccr",
        "standing_rules_target": "~/.claude/rules/wolfepack-standing-rules.md",
        "no_flash_wrapper": "win_no_flash_subprocess_kwargs",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
    "openrouter": {
        "id": "openrouter",
        "standing_rules_target": "~/.claude/rules/wolfepack-standing-rules.md",
        "no_flash_wrapper": "win_no_flash_subprocess_kwargs",
        "permission_mode_enforced": True,
        "strips_claudecode_env": True,
    },
}


def _is_antigravity_model(model_id):
    """Return True for built-in or dynamic Antigravity/Gemini native CLI models."""
    raw = str(model_id or "").strip()
    low = raw.lower()
    return (
        raw.startswith("antigravity-")
        or low in ("helium", "gemini-helium", "gemini-4-neon")
        or low.startswith(("gemini-helium-", "gemini-4-neon-"))
    )


def expected_transports_for_model(model_id):
    """Return the non-empty tuple of registered transport IDs that serve ``model_id``."""
    raw = str(model_id or "").strip()
    meta = PROVIDER_MODELS.get(raw)
    if _is_antigravity_model(raw):
        transports = ["agy_cli", "sdk"]
        if meta and meta.get("openrouter_model"):
            transports.append("openrouter")
        return tuple(transports)
    if raw.startswith("codex-"):
        transports = ["cli"]
        if meta and meta.get("openrouter_model"):
            transports.append("openrouter")
        return tuple(transports)
    if raw.startswith("claude-"):
        return ("native",)
    if raw == "lan-m4":
        return ("local_basalt_http",)
    if _is_basalt_model(raw):
        return ("local_basalt", "local_basalt_http")
    if raw in ("qwen4", "deepseek", "glm", "glm-pro", "local-vllm") or raw.startswith(("OpenRouter/", "vLLM/")):
        return ("ccr",)
    return ()


def validate_model_onboarding(model_id):
    """Return a list of onboarding contract violations for ``model_id`` (empty == pass)."""
    issues = []
    entry = PROVIDER_MODELS.get(model_id)
    if not isinstance(entry, dict):
        return [f"model '{model_id}' is not registered in PROVIDER_MODELS"]

    for field in MODEL_ONBOARDING_REQUIRED_FIELDS:
        if field not in entry:
            issues.append(f"{model_id}: missing required catalog field '{field}'")

    if entry.get("id") != model_id:
        issues.append(f"{model_id}: entry['id']={entry.get('id')!r} does not match key")

    pid = entry.get("provider_id")
    if pid not in PROVIDER_ORDER:
        issues.append(f"{model_id}: provider_id {pid!r} not in PROVIDER_ORDER")

    mapped_provider = provider_for_model(model_id)
    if mapped_provider != pid:
        issues.append(f"{model_id}: provider_for_model() returned {mapped_provider!r}, expected {pid!r}")

    if not is_supported_model_id(model_id):
        issues.append(f"{model_id}: rejected by is_supported_model_id()")

    if not isinstance(entry.get("context_window"), int) or entry["context_window"] <= 0:
        issues.append(f"{model_id}: context_window must be a positive int")

    transports = expected_transports_for_model(model_id)
    if not transports:
        issues.append(f"{model_id}: has no execution transport handler in run_provider_prompt()")
    for t_id in transports:
        contract = TRANSPORT_ONBOARDING_CONTRACT.get(t_id)
        if not contract:
            issues.append(f"{model_id}: transport {t_id!r} missing from TRANSPORT_ONBOARDING_CONTRACT")
            continue
        if not contract.get("standing_rules_target"):
            issues.append(f"{model_id}: transport {t_id!r} missing standing_rules_target")
        if not contract.get("no_flash_wrapper"):
            issues.append(f"{model_id}: transport {t_id!r} missing no_flash_wrapper")
        if not contract.get("permission_mode_enforced"):
            issues.append(f"{model_id}: transport {t_id!r} does not enforce permission_mode")

    if pid == "antigravity":
        if model_id not in AGY_MODEL_MAP:
            issues.append(f"{model_id}: antigravity model missing from AGY_MODEL_MAP")
        elif not resolve_agy_model(model_id):
            issues.append(f"{model_id}: resolve_agy_model() returned empty slug")

    return issues


def validate_all_registered_models():
    """Validate every model in ``PROVIDER_MODELS`` against the onboarding gate."""
    violations = {}
    for model_id in sorted(PROVIDER_MODELS):
        errs = validate_model_onboarding(model_id)
        if errs:
            violations[model_id] = errs
    return violations
_VLLM_MODELS_URL = "http://127.0.0.1:8100/v1/models"
_BASALT_DEFAULT_URL = "http://127.0.0.1:8085"
_BASALT_MODELS_URL = f"{_BASALT_DEFAULT_URL}/v1/models"
# Basalt v0.9.0 serves both OpenAI-compatible endpoints (/v1/chat/completions,
# /v1/models) and native Anthropic endpoints (/v1/messages,
# /v1/messages/count_tokens) on the same port.


def _normalize_basalt_base_url(raw):
    """Normalize a Basalt server root URL (trailing / and /v1 stripped)."""
    base = str(raw or "").strip().rstrip("/")
    if base.lower().endswith("/v1"):
        base = base[:-3]
    return base or _BASALT_DEFAULT_URL


def get_basalt_base_url():
    """Return the Basalt server root URL (env override, trailing / and /v1 stripped)."""
    raw = (
        os.environ.get("WOLFEPACK_BASALT_URL")
        or os.environ.get("BASALT_BASE_URL")
        or os.environ.get("BASALT_URL")
        or _BASALT_DEFAULT_URL
    )
    return _normalize_basalt_base_url(raw)


def get_basalt_models_url():
    """Return the Basalt models endpoint; env override wins over the module default."""
    if (
        os.environ.get("WOLFEPACK_BASALT_URL")
        or os.environ.get("BASALT_BASE_URL")
        or os.environ.get("BASALT_URL")
    ):
        return f"{get_basalt_base_url()}/v1/models"
    return _BASALT_MODELS_URL


_BASALT_DISCOVERY_LOCK = threading.Lock()
_BASALT_DISCOVERY_CACHE = {"url": None, "at": 0.0, "info": None}
_BASALT_DISCOVERY_TTL_S = 20.0
_BASALT_DISCOVERY_TIMEOUT_S = 1.5
_BASALT_STATIC_DEFAULT_MODELS = ("qwen4-35b-a3b",)
_LAST_PROBED_MODELS = {}


def _parse_basalt_model_ids(parsed):
    """Extract stripped, deduplicated model IDs from a /v1/models JSON object."""
    if not isinstance(parsed, dict):
        return []
    items = parsed.get("data") if "data" in parsed else parsed.get("models")
    if not isinstance(items, list):
        return []
    out = []
    seen = set()
    for item in items:
        mid = item.get("id") if isinstance(item, dict) else item
        if not isinstance(mid, str):
            continue
        cleaned = mid.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def _copy_basalt_discovery_info(info, from_cache=None):
    copied = dict(info)
    copied["models"] = list(info.get("models") or [])
    copied["routes"] = list(info.get("routes") or [])
    if from_cache is not None:
        copied["from_cache"] = bool(from_cache)
    return copied


def invalidate_basalt_models_cache():
    """Clear the cached Basalt /v1/models discovery snapshot."""
    with _BASALT_DISCOVERY_LOCK:
        _BASALT_DISCOVERY_CACHE["url"] = None
        _BASALT_DISCOVERY_CACHE["at"] = 0.0
        _BASALT_DISCOVERY_CACHE["info"] = None
        _LAST_PROBED_MODELS.clear()


def discover_basalt_models_info(force=False, timeout=_BASALT_DISCOVERY_TIMEOUT_S, base_url=None):
    """Probe Basalt /v1/models with a short timeout and TTL cache, falling back offline."""
    root = _normalize_basalt_base_url(base_url) if base_url else get_basalt_base_url()
    models_url = f"{root}/v1/models"
    try:
        eff_timeout = float(timeout)
    except (TypeError, ValueError):
        eff_timeout = _BASALT_DISCOVERY_TIMEOUT_S
    if eff_timeout <= 0 or eff_timeout > _BASALT_DISCOVERY_TIMEOUT_S:
        eff_timeout = _BASALT_DISCOVERY_TIMEOUT_S

    now = time.monotonic()
    if not force:
        with _BASALT_DISCOVERY_LOCK:
            cached = _BASALT_DISCOVERY_CACHE["info"]
            if (
                cached is not None
                and _BASALT_DISCOVERY_CACHE["url"] == models_url
                and (now - _BASALT_DISCOVERY_CACHE["at"]) < _BASALT_DISCOVERY_TTL_S
            ):
                return _copy_basalt_discovery_info(cached, from_cache=True)

    req = urllib.request.Request(models_url, method="GET", headers={"Accept": "application/json"})
    info = None
    timed_out = False
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(262144).decode("utf-8", errors="replace")
            if status < 200 or status >= 300:
                raise urllib.error.HTTPError(models_url, status, f"HTTP {status}", None, None)
            parsed = json.loads(body) if body.strip() else None
            if not isinstance(parsed, dict):
                raise ValueError("Invalid /v1/models JSON payload")
            models_list = _parse_basalt_model_ids(parsed)
            info = {
                "online": True,
                "url": models_url,
                "base_url": root,
                "models": models_list,
                "routes": [f"basalt/{m}" for m in models_list],
                "from_cache": False,
                "fallback": False,
                "error": None,
            }
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        timed_out = isinstance(exc, TimeoutError) or (
            isinstance(exc, urllib.error.URLError)
            and isinstance(getattr(exc, "reason", None), TimeoutError)
        )
        fallback_models = list(_BASALT_STATIC_DEFAULT_MODELS)
        info = {
            "online": False,
            "url": models_url,
            "base_url": root,
            "models": fallback_models,
            "routes": [f"basalt/{m}" for m in fallback_models],
            "from_cache": False,
            "fallback": True,
            "error": str(exc),
        }

    if not timed_out:
        with _BASALT_DISCOVERY_LOCK:
            _BASALT_DISCOVERY_CACHE["url"] = models_url
            _BASALT_DISCOVERY_CACHE["at"] = time.monotonic()
            _BASALT_DISCOVERY_CACHE["info"] = _copy_basalt_discovery_info(info, from_cache=False)
            if info["online"]:
                _LAST_PROBED_MODELS[models_url] = list(info["models"])
    return _copy_basalt_discovery_info(info, from_cache=False)


def discover_basalt_models(force=False, timeout=_BASALT_DISCOVERY_TIMEOUT_S, base_url=None):
    """Return discovered Basalt model IDs, or static default IDs when offline or empty."""
    info = discover_basalt_models_info(force=force, timeout=timeout, base_url=base_url)
    models_list = info.get("models") or []
    return list(models_list) if models_list else list(_BASALT_STATIC_DEFAULT_MODELS)


def get_available_basalt_models(force=False, timeout=_BASALT_DISCOVERY_TIMEOUT_S, base_url=None):
    """Return catalog metadata for ``local-basalt`` plus each discovered/fallback alias."""
    info = discover_basalt_models_info(force=force, timeout=timeout, base_url=base_url)
    models = {"local-basalt": copy.deepcopy(PROVIDER_MODELS["local-basalt"])}
    discovered = bool(info.get("online"))
    for alias in info.get("models") or []:
        route_id = f"basalt/{alias}"
        models[route_id] = {
            "id": route_id,
            "alias": alias,
            "label": f"Local Basalt ({alias})",
            "provider_id": "local-basalt",
            "family": "qwen" if "qwen" in alias.lower() else "local",
            "openrouter_model": route_id,
            "context_window": 262_144,
            "is_local": True,
            "is_subscription": False,
            "billing_source": "local",
            "billing_label": "Local Basalt ($0)",
            "supports_anthropic_api": True,
            "discovered": discovered,
        }
    return models


def _find_claude_bin():
    found = shutil.which("claude")
    if found:
        return found
    local_bin = pathlib.Path.home() / ".local" / "bin"
    names = ("claude.exe", "claude") if os.name == "nt" else ("claude",)
    for name in names:
        cand = local_bin / name
        if cand.is_file():
            return str(cand)
    return None


def _find_agy_bin():
    found = shutil.which("agy")
    if found:
        return found
    cands = []
    if os.name == "nt":
        local_app = pathlib.Path(os.environ.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local"))
        cands.extend([
            local_app / "agy" / "bin" / "agy.exe",
            local_app / "agy" / "bin" / "agy.cmd",
        ])
    cands.extend([
        pathlib.Path.home() / ".local" / "bin" / "agy",
        pathlib.Path("/usr/local/bin/agy"),
    ])
    for cand in cands:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    return None


def _windowsapps_codex_cands():
    """WindowsApps codex.exe candidates, newest package version first (wp-4y0.28).

    The Windows Store package lives under
    ``%ProgramFiles%\\WindowsApps\\OpenAI.Codex_<version>_...\\app\\resources\\codex.exe``.
    That root is ACL-restricted on many machines, so every probe is wrapped and a
    PermissionError/OSError simply yields no candidate instead of breaking
    discovery.
    """
    if os.name != "nt":
        return []
    prog_files = pathlib.Path(os.environ.get("ProgramFiles") or "C:/Program Files")

    def _version_key(path):
        m = re.search(r"(\d+(?:\.\d+)*)", path.name)
        if not m:
            return (0,)
        try:
            return tuple(int(part) for part in m.group(1).split("."))
        except ValueError:
            return (0,)

    try:
        pkg_dirs = list(prog_files.glob("WindowsApps/OpenAI.Codex_*"))
    except (PermissionError, OSError):
        return []
    pkg_dirs.sort(key=_version_key, reverse=True)
    out = []
    for pkg in pkg_dirs:
        try:
            cand = pkg / "app" / "resources" / "codex.exe"
            if cand.is_file():
                out.append(cand)
        except (PermissionError, OSError):
            continue
    return out


def _find_codex_bin():
    found = shutil.which("codex")
    if found:
        return found
    cands = []
    if os.name == "nt":
        appdata = pathlib.Path(os.environ.get("APPDATA") or (pathlib.Path.home() / "AppData" / "Roaming"))
        local_app = pathlib.Path(os.environ.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local"))
        cands.extend([
            appdata / "npm" / "codex.cmd",
            appdata / "npm" / "codex.exe",
            # Windows Store app execution alias (wp-4y0.28).
            local_app / "Microsoft" / "WindowsApps" / "codex.exe",
        ])
        cands.extend(_windowsapps_codex_cands())
    cands.extend([
        pathlib.Path.home() / ".local" / "bin" / "codex",
        pathlib.Path("/usr/local/bin/codex"),
    ])
    for cand in cands:
        try:
            if cand.is_file():
                return str(cand)
        except (PermissionError, OSError):
            pass
    return None


def resolve_agy_model(model, effort=""):
    """Map an Antigravity alias key to a valid `agy --model` identifier."""
    raw = str(model or "antigravity-pro").strip()
    raw_low = raw.lower()
    eff = str(effort or "").strip().lower()
    base = AGY_MODEL_MAP.get(raw, AGY_MODEL_MAP.get(raw_low, raw))
    if base.startswith("gemini-pro-orchestrator"):
        return base
    if re.search(r"-(?:low|medium|high|xhigh)$", base):
        return base
    tier = "high"
    if eff == "low":
        tier = "low"
    elif eff == "medium":
        tier = "medium"
    elif eff in ("xhigh", "max") and base != "gemini-4-carbon":
        tier = "xhigh"
    return f"{base}-{tier}"


def resolve_codex_model(model, effort=""):
    """Map a codex-* alias key to a valid `codex -m` model identifier (wp-4y0.28).

    Prefers the tail of the alias's OpenRouter slug from PROVIDER_MODELS
    ("OpenRouter/openai/gpt-6.2-astra" -> "gpt-6.2-astra"), then
    CODEX_MODEL_MAP, then the key itself so a future codex model still runs.
    """
    raw = str(model or "").strip()
    if not raw:
        raw = "codex-mini"
    key = raw.lower()
    meta = PROVIDER_MODELS.get(key)
    if isinstance(meta, dict):
        or_model = str(meta.get("openrouter_model") or "")
        prefix = "OpenRouter/openai/"
        if or_model.startswith(prefix):
            tail = or_model[len(prefix):]
        else:
            tail = or_model.rsplit("/", 1)[-1]
        if tail:
            return tail
    return CODEX_MODEL_MAP.get(key, CODEX_MODEL_MAP.get(raw, key))


def resolve_codex_effort(effort):
    """Normalize a reasoning effort to what `codex -c model_reasoning_effort=` accepts.

    Returns "" when no flag should be passed (empty or unrecognized effort).
    """
    eff = str(effort or "").strip().lower()
    if not eff:
        return ""
    mapped = CODEX_EFFORT_MAP.get(eff)
    if mapped:
        return mapped
    return eff if eff in ("minimal", "low", "medium", "high") else ""


def resolve_seat_codex_effort(model, tier, effort):
    """Bounded Codex effort parity for lead seats (wp-36c.14).

    Alpha and Den Lead seats on a Codex-platform model launch with an
    explicit "high" reasoning effort when the launch carries no effort.
    An explicit effort always wins and passes through untouched --
    resolve_codex_effort then normalizes it to what codex-cli 0.179.0
    accepts (xhigh/max clamp to high at the CLI-flag boundary). Every
    other tier (beta/pup/reviewer) and every non-codex model is
    unchanged: no model-stack switch, no global config mutation.
    """
    eff = str(effort or "").strip()
    if eff:
        return effort
    if str(tier or "").strip().lower() not in ("alpha", "den_lead"):
        return effort
    if provider_for_model(model) != "codex":
        return effort
    return "high"


# wp-36c.9: the dedicated Codex Profile V2 file for headless WolfeDen launches.
# ``codex-cli 0.179.0`` reads ``-p wolfeden`` from
# ``<CODEX_HOME>/wolfeden.config.toml`` (Config Profile V2, verified against
# ``codex exec --help``) and hard-errors if legacy ``profile = "wolfeden"`` or
# ``[profiles.wolfeden]`` exists inside ``config.toml``. ``scripts/sync-skills.py``
# syncs ``wolfeden.config.toml`` (CLAUDE.md project-doc fallback + a 128 KiB
# project-doc cap) and leaves ``config.toml`` untouched. Interactive ``codex``
# usage never sees this flag.
CODEX_WOLFEDEN_PROFILE = "wolfeden"
CODEX_WOLFEDEN_PROFILE_FILENAME = f"{CODEX_WOLFEDEN_PROFILE}.config.toml"
# The sync marker substring (scripts/sync-skills.py writes
# ``# WOLFE_CODEX_PROFILE_START ...``) plus the two top-level keys the managed
# block sets. Ash should-fix: a profile file carrying NEITHER is not the
# wolfepack profile and must never activate ``-p wolfeden`` -- a user-owned
# ``wolfeden.config.toml`` stays the user's own file.
_CODEX_WOLFEDEN_PROFILE_MARKER = "WOLFE_CODEX_PROFILE_START"
_CODEX_WOLFEDEN_PROFILE_MANAGED_KEYS = (
    "project_doc_fallback_filenames",
    "project_doc_max_bytes",
)
_CODEX_WOLFEDEN_PROFILE_TABLE_RE = re.compile(
    r"^\s*\[\s*profiles\s*\.\s*" + re.escape(CODEX_WOLFEDEN_PROFILE) + r"\s*\]",
    re.MULTILINE | re.IGNORECASE,
)
_CODEX_WOLFEDEN_LEGACY_PROFILE_KEY_RE = re.compile(
    r"""^\s*profile\s*=\s*["']""" + re.escape(CODEX_WOLFEDEN_PROFILE) + r"""["']""",
    re.MULTILINE,
)


def resolve_codex_profile_home(env, pup_sandbox_home=None):
    """The codex home the child process will actually read for profile lookup (wp-36c.9).

    Precedence mirrors what the child sees: ``CODEX_HOME`` from *env* wins; a
    Pup sandbox home is next (``scrub_pup_env`` repoints ``HOME``/``USERPROFILE``
    at it, so the codex CLI would resolve ``~/.codex`` to ``<sandbox>/.codex``);
    ``None`` lets :func:`codex_wolfeden_profile_available` fall back to the
    process environment / ``~/.codex``. Shared by ``run_provider_prompt`` below
    and server.py's ``_spawn_codex_run_thread`` (one resolution rule, two call
    sites -- Ash should-fix).
    """
    home = str((env or {}).get("CODEX_HOME") or "").strip()
    if home:
        return home
    if pup_sandbox_home is not None:
        return str(pathlib.Path(pup_sandbox_home) / ".codex")
    return None


def _codex_config_has_legacy_profile_conflict(cfg_path):
    """True when ``config.toml`` contains a legacy ``wolfeden`` profile conflict.

    ``codex-cli 0.179.0`` rejects ``-p wolfeden`` whenever ``config.toml``
    defines top-level ``profile = "wolfeden"`` or ``[profiles.wolfeden]``
    (or any ``profiles.wolfeden`` key). Unreadable configs fail safe to True.
    """
    try:
        if not cfg_path.exists() or not cfg_path.is_file():
            return False
        cfg_text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
        return bool(
            _CODEX_WOLFEDEN_PROFILE_TABLE_RE.search(cfg_text)
            or _CODEX_WOLFEDEN_LEGACY_PROFILE_KEY_RE.search(cfg_text)
        )
    try:
        parsed = tomllib.loads(cfg_text)
    except ValueError:  # tomllib.TOMLDecodeError
        return bool(
            _CODEX_WOLFEDEN_PROFILE_TABLE_RE.search(cfg_text)
            or _CODEX_WOLFEDEN_LEGACY_PROFILE_KEY_RE.search(cfg_text)
        )
    if parsed.get("profile") == CODEX_WOLFEDEN_PROFILE:
        return True
    profiles = parsed.get("profiles")
    if isinstance(profiles, dict) and CODEX_WOLFEDEN_PROFILE in profiles:
        return True
    return False


def _codex_profile_text_is_managed(profile_text, parsed=None):
    """True when *profile_text* carries the sync marker or a managed top-level key.

    Ash should-fix (wp-36c.9): a user-owned ``wolfeden.config.toml`` that
    mentions neither the managed marker nor ``project_doc_fallback_filenames``
    / ``project_doc_max_bytes`` is not the wolfepack profile and must never
    flip ``-p wolfeden``. *parsed* is the already-validated tomllib dict when
    available (Python 3.11+); ``None`` falls back to a top-level line scan
    (keys before the first TOML table header).
    """
    if _CODEX_WOLFEDEN_PROFILE_MARKER in profile_text:
        return True
    if parsed is not None:
        return any(k in parsed for k in _CODEX_WOLFEDEN_PROFILE_MANAGED_KEYS)
    top_level = re.split(r"^\s*\[", profile_text, maxsplit=1, flags=re.MULTILINE)[0]
    key_pat = re.compile(
        r"^\s*(?:" + "|".join(re.escape(k) for k in _CODEX_WOLFEDEN_PROFILE_MANAGED_KEYS) + r")\s*=",
        re.MULTILINE,
    )
    return bool(key_pat.search(top_level))


def codex_wolfeden_profile_available(codex_home=None):
    """True when the dedicated Profile V2 ``wolfeden.config.toml`` is usable (wp-36c.9).

    Resolution mirrors the codex CLI: an explicit ``codex_home`` (the launch
    environment's ``CODEX_HOME``), else ``$CODEX_HOME``, else ``~/.codex``.
    Returns ``True`` only when ``wolfeden.config.toml`` is a readable, non-empty,
    valid TOML file that the wolfepack sync actually manages (it carries the
    ``WOLFE_CODEX_PROFILE_START`` marker or at least one managed key), AND
    ``config.toml`` (if present) defines no legacy ``wolfeden`` profile conflict.
    Any missing, unreadable, invalid, unmanaged or conflicting state fails open
    (False) so a launch keeps its exact pre-wp-36c.9 behaviour.
    """
    raw_home = str(codex_home or os.environ.get("CODEX_HOME") or "").strip()
    try:
        home = pathlib.Path(raw_home or (pathlib.Path.home() / ".codex")).expanduser()
        profile_path = home / CODEX_WOLFEDEN_PROFILE_FILENAME
        if not profile_path.is_file():
            return False
        profile_text = profile_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if not profile_text.strip():
        return False
    parsed = None
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
        pass
    else:
        try:
            parsed = tomllib.loads(profile_text)
        except ValueError:  # tomllib.TOMLDecodeError
            return False
    if not _codex_profile_text_is_managed(profile_text, parsed=parsed):
        return False
    if _codex_config_has_legacy_profile_conflict(home / "config.toml"):
        return False
    return True


def codex_profile_args(codex_home=None):
    """``["-p", "wolfeden"]`` when the dedicated profile is synced, else ``[]`` (wp-36c.9).

    Explicit per-turn overrides (``-m`` / ``-c`` flags) are unaffected: the
    profile only adds the project-doc fallback settings.
    """
    if codex_wolfeden_profile_available(codex_home):
        return ["-p", CODEX_WOLFEDEN_PROFILE]
    return []


_CLI_PROBE_LOCK = threading.Lock()
_CLI_PROBE_CACHE = {"at": 0.0, "data": None}
_CLI_PROBE_TTL_S = 60.0
_CLI_PROBE_REFRESH_LOCK = threading.Lock()
_CLI_PROBE_REFRESHING = False


def invalidate_cli_probe_cache():
    with _CLI_PROBE_LOCK:
        _CLI_PROBE_CACHE["at"] = 0.0
        _CLI_PROBE_CACHE["data"] = None


def _run_quick_cmd(cmd, timeout=4.0):
    kw = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    kw.update(win_no_flash_subprocess_kwargs())
    return subprocess.run(cmd, **kw)


def _cli_presence_snapshot():
    """Zero-subprocess snapshot: binary presence only, auth left unverified (None)."""
    claude_bin = _find_claude_bin()
    agy_bin = _find_agy_bin()
    codex_bin = _find_codex_bin()
    codex_auth = None
    if codex_bin:
        try:
            codex_auth = (pathlib.Path.home() / ".codex" / "auth.json").is_file()
        except OSError:
            codex_auth = None
    codex_detail = "codex CLI not installed"
    if codex_bin:
        codex_detail = "Installed (%s)" % ("auth found" if codex_auth else "check `codex login`")
    return {
        "claude": {
            "id": "claude",
            "name": "Claude CLI (claude)",
            "installed": bool(claude_bin),
            "authenticated": None,
            "bin_path": claude_bin or "",
            "version": "",
            "detail": claude_bin if claude_bin else "claude CLI not found",
        },
        "agy": {
            "id": "agy",
            "name": "Antigravity CLI (agy)",
            "installed": bool(agy_bin),
            "authenticated": None,
            "bin_path": agy_bin or "",
            "version": "",
            "detail": agy_bin or "agy CLI not installed",
        },
        "codex": {
            "id": "codex",
            "name": "Codex CLI (codex)",
            "installed": bool(codex_bin),
            "authenticated": codex_auth,
            "bin_path": codex_bin or "",
            "version": "",
            "detail": codex_detail,
        },
    }


def _kick_cli_probe_refresh():
    """Start at most one background full CLI probe (coalesced)."""
    global _CLI_PROBE_REFRESHING
    with _CLI_PROBE_REFRESH_LOCK:
        if _CLI_PROBE_REFRESHING:
            return
        _CLI_PROBE_REFRESHING = True

    def _refresh():
        global _CLI_PROBE_REFRESHING
        try:
            try:
                probe_native_cli_status(force=True)
            except Exception:
                pass
        finally:
            with _CLI_PROBE_REFRESH_LOCK:
                _CLI_PROBE_REFRESHING = False

    threading.Thread(target=_refresh, name="cli-probe-refresh", daemon=True).start()


def probe_native_cli_status(force=False, allow_stale=False):
    """Probe installed status and auth state of claude, agy, and codex CLIs (60s TTL).

    ``allow_stale=True`` (reply preflight) never blocks on subprocesses: a
    cached probe is served even when expired while one coalesced background
    refresh runs; a cold cache degrades to a binary-presence-only snapshot.
    """
    now = time.monotonic()
    with _CLI_PROBE_LOCK:
        cached_data = _CLI_PROBE_CACHE["data"]
        cached_at = _CLI_PROBE_CACHE["at"]
    if allow_stale and not force:
        if cached_data is not None:
            if (now - cached_at) >= _CLI_PROBE_TTL_S:
                _kick_cli_probe_refresh()
            return copy.deepcopy(cached_data)
        _kick_cli_probe_refresh()
        return _cli_presence_snapshot()
    if not force and cached_data is not None and (now - cached_at) < _CLI_PROBE_TTL_S:
        return copy.deepcopy(cached_data)

    claude_bin = _find_claude_bin()
    claude_ver = ""
    if claude_bin:
        try:
            r = _run_quick_cmd([claude_bin, "--version"], timeout=3.0)
            claude_ver = (r.stdout or "").strip().splitlines()[0][:60] if r.returncode == 0 and r.stdout else ""
        except (OSError, subprocess.SubprocessError):
            pass

    agy_bin = _find_agy_bin()
    agy_auth = False if agy_bin else None
    agy_ver = ""
    agy_detail = "agy CLI not installed (run `irm https://antigravity.google/cli/install.ps1 | iex` on Windows or `curl -fsSL https://antigravity.google/cli/install.sh | bash` on macOS/Linux)"
    if agy_bin:
        try:
            rv = _run_quick_cmd([agy_bin, "--version"], timeout=4.0)
            if rv.returncode == 0 and rv.stdout:
                agy_ver = rv.stdout.strip().splitlines()[0][:60]
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            rs = _run_quick_cmd([agy_bin, "login", "--status"], timeout=5.0)
            out_txt = ((rs.stdout or "") + " " + (rs.stderr or "")).strip()
            agy_auth = (rs.returncode == 0)
            if agy_auth:
                agy_detail = out_txt or "Signed in"
            else:
                agy_detail = out_txt or "Installed, login required (run `agy login`)"
        except (OSError, subprocess.SubprocessError) as exc:
            agy_auth = False
            agy_detail = f"Installed at {agy_bin}; auth check error: {exc}"

    codex_bin = _find_codex_bin()
    codex_auth = None
    codex_ver = ""
    codex_detail = "codex CLI not installed"
    if codex_bin:
        codex_auth = (pathlib.Path.home() / ".codex" / "auth.json").is_file()
        codex_detail = "Installed (%s)" % ("auth found" if codex_auth else "check `codex login`")
        try:
            rc = _run_quick_cmd([codex_bin, "--version"], timeout=3.0)
            if rc.returncode == 0 and rc.stdout:
                codex_ver = rc.stdout.strip().splitlines()[0][:60]
        except (OSError, subprocess.SubprocessError):
            pass

    data = {
        "claude": {
            "id": "claude",
            "name": "Claude CLI (claude)",
            "installed": bool(claude_bin),
            "authenticated": True if claude_bin else False,
            "bin_path": claude_bin or "",
            "version": claude_ver,
            "detail": claude_bin if claude_bin else "claude CLI not found",
        },
        "agy": {
            "id": "agy",
            "name": "Antigravity CLI (agy)",
            "installed": bool(agy_bin),
            "authenticated": agy_auth,
            "bin_path": agy_bin or "",
            "version": agy_ver,
            "detail": agy_detail,
        },
        "codex": {
            "id": "codex",
            "name": "Codex CLI (codex)",
            "installed": bool(codex_bin),
            "authenticated": codex_auth,
            "bin_path": codex_bin or "",
            "version": codex_ver,
            "detail": codex_detail,
        },
    }
    with _CLI_PROBE_LOCK:
        _CLI_PROBE_CACHE["at"] = time.monotonic()
        _CLI_PROBE_CACHE["data"] = copy.deepcopy(data)
    return data


def _find_ccr_wrapper():
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = pathlib.Path(appdata) / "claude-code-router" / "bin" / "ccr-claude-code-wrapper-claude-code.cmd"
        if cand.is_file():
            return str(cand)
    home_bin = pathlib.Path.home() / ".claude-code-router" / "bin"
    for name in ("ccr-claude-code-wrapper-claude-code.cmd", "ccr-claude-code-wrapper-claude-code"):
        cand = home_bin / name
        if cand.is_file():
            return str(cand)
    return shutil.which("ccr-claude-code-wrapper-claude-code")


def _find_ccr_codex_wrapper():
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = pathlib.Path(appdata) / "claude-code-router" / "bin" / "ccr-codex-cli-stdio-default-codex.cmd"
        if cand.is_file():
            return str(cand)
    return None


def _has_module(module_name):
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _probe_http_json(url, timeout=_LOCAL_PROBE_TIMEOUT_S):
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(65536).decode("utf-8", errors="replace")
            if status < 200 or status >= 300:
                return False, f"HTTP {status}"
            try:
                parsed = json.loads(body) if body.strip() else {}
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                model_ids = _parse_basalt_model_ids(parsed)
                with _BASALT_DISCOVERY_LOCK:
                    _LAST_PROBED_MODELS[url] = list(model_ids)
                items = parsed.get("data") if "data" in parsed else parsed.get("models")
                if isinstance(items, list):
                    return True, f"Listening ({len(items)} models)"
            return True, "Listening"
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        return False, str(exc)


def detect_providers(probe_local=True):
    """Detect available native, fallback, and local LLM providers."""
    ccr_wrapper = _find_ccr_wrapper()
    fallback_ok = bool(ccr_wrapper)

    claude_bin = _find_claude_bin()
    claude_ok = bool(claude_bin)

    has_agy_sdk = _has_module("google.antigravity")
    native_status = probe_native_cli_status(force=False)
    agy_info = native_status.get("agy") or {}
    agy_bin = agy_info.get("bin_path") or _find_agy_bin()
    agy_signed_in = bool(agy_info.get("installed") and agy_info.get("authenticated"))
    agy_native = bool(has_agy_sdk or agy_signed_in)
    agy_parts = []
    if has_agy_sdk:
        agy_parts.append("python SDK")
    if agy_info.get("installed"):
        agy_parts.append(f"agy CLI ({agy_info.get('detail') or 'installed'})")
    if has_agy_sdk:
        agy_transport = "sdk"
    elif agy_signed_in:
        agy_transport = "cli"
    elif fallback_ok:
        agy_transport = "openrouter"
    else:
        agy_transport = "unavailable"
    agy_detail = ", ".join(agy_parts) if agy_native else (
        (agy_info.get("detail") + " · OpenRouter fallback via CCR") if fallback_ok and agy_info.get("installed")
        else ("OpenRouter fallback via CCR (install agy CLI for plan credits)" if fallback_ok else (agy_info.get("detail") or "No SDK, agy CLI, or CCR wrapper found"))
    )

    codex_info = native_status.get("codex") or {}
    codex_bin = codex_info.get("bin_path") or _find_codex_bin()
    codex_ccr_cmd = _find_ccr_codex_wrapper()
    codex_native = bool(codex_bin and codex_info.get("authenticated") is not False)
    codex_parts = []
    if codex_bin:
        codex_parts.append(f"codex CLI ({codex_info.get('detail') or 'installed'})")
    if codex_ccr_cmd:
        codex_parts.append("CCR codex wrapper")
    if codex_native:
        codex_transport = "cli"
    elif fallback_ok:
        codex_transport = "openrouter"
    else:
        codex_transport = "unavailable"
    codex_detail = ", ".join(codex_parts) if codex_native else (
        "OpenRouter fallback via CCR (install codex CLI for plan credits)" if fallback_ok else "No CLI or CCR fallback found"
    )

    if probe_local:
        vllm_ok, vllm_detail = _probe_http_json(_VLLM_MODELS_URL)
        basalt_url = get_basalt_models_url()
        basalt_ok, basalt_detail = _probe_http_json(basalt_url)
    else:
        vllm_ok, vllm_detail = False, "Local probe skipped"
        basalt_url = get_basalt_models_url()
        basalt_ok, basalt_detail = False, "Local probe skipped"

    basalt_entry = {
        "id": "local-basalt",
        "name": PROVIDER_LABELS["local-basalt"],
        "url": basalt_url,
        "available": basalt_ok,
        "native_available": basalt_ok,
        "fallback_available": False,
        "supports_anthropic_api": True,
        "transport": "http" if basalt_ok else "unavailable",
        "detail": basalt_detail,
    }
    if basalt_ok:
        with _BASALT_DISCOVERY_LOCK:
            basalt_entry["models"] = list(_LAST_PROBED_MODELS.get(basalt_url, []))

    return {
        "claude": {
            "id": "claude",
            "name": PROVIDER_LABELS["claude"],
            "available": claude_ok,
            "native_available": claude_ok,
            "fallback_available": False,
            "transport": "native" if claude_ok else "unavailable",
            "detail": claude_bin if claude_ok else "claude CLI not found",
        },
        "antigravity": {
            "id": "antigravity",
            "name": PROVIDER_LABELS["antigravity"],
            "available": agy_native or fallback_ok,
            "native_available": agy_native,
            "fallback_available": fallback_ok,
            "transport": agy_transport,
            "detail": agy_detail,
        },
        "codex": {
            "id": "codex",
            "name": PROVIDER_LABELS["codex"],
            "available": codex_native or fallback_ok,
            "native_available": codex_native,
            "fallback_available": fallback_ok,
            "transport": codex_transport,
            "detail": codex_detail,
        },
        "openrouter": {
            "id": "openrouter",
            "name": PROVIDER_LABELS["openrouter"],
            "available": fallback_ok,
            "native_available": fallback_ok,
            "fallback_available": False,
            "transport": "ccr" if fallback_ok else "unavailable",
            "detail": ccr_wrapper if fallback_ok else "CCR wrapper not found",
        },
        "local-vllm": {
            "id": "local-vllm",
            "name": PROVIDER_LABELS["local-vllm"],
            "available": vllm_ok,
            "native_available": vllm_ok,
            "fallback_available": False,
            "transport": "http" if vllm_ok else "unavailable",
            "detail": vllm_detail,
        },
        "local-basalt": basalt_entry,
    }


def _resolve_path(path):
    return pathlib.Path(path) if path is not None else PROFILES_PATH


def _default_enabled_providers():
    return {pid: True for pid in PROVIDER_ORDER}


def _normalize_enabled_providers(raw):
    defaults = _default_enabled_providers()
    if isinstance(raw, dict):
        for pid in PROVIDER_ORDER:
            if pid in raw:
                defaults[pid] = bool(raw[pid])
    elif isinstance(raw, (list, tuple, set)):
        enabled_set = {str(item) for item in raw}
        for pid in PROVIDER_ORDER:
            defaults[pid] = pid in enabled_set
    return defaults


def _normalize_profile_dict(raw, fallback_builtin=None):
    if not isinstance(raw, dict):
        return None
    pid = str(raw.get("id") or "").strip()
    if not pid or not _PROFILE_ID_RE.match(pid):
        return None

    base = fallback_builtin or _BUILTIN_BY_ID.get(pid)
    default_slots = copy.deepcopy(base["slots"]) if base else copy.deepcopy(DEFAULT_PROFILES[0]["slots"])

    raw_slots = raw.get("slots")
    slots = dict(default_slots)
    if isinstance(raw_slots, dict):
        for role in SLOT_ROLES:
            val = raw_slots.get(role)
            if isinstance(val, str) and is_supported_model_id(val):
                slots[role] = val.strip()

    failover = raw.get("failover")
    if failover not in VALID_FAILOVERS:
        failover = base["failover"] if base else "low_spend"

    name = str(raw.get("name") or raw.get("label") or (base["name"] if base else pid)).strip() or pid
    icon = str(raw.get("icon") or (base["icon"] if base else "layers")).strip() or "layers"
    color = str(raw.get("color") or (base["color"] if base else "#e89c52")).strip() or "#e89c52"
    builtin = bool(base) or bool(raw.get("builtin", False))
    isolated = bool(raw.get("isolated", base["isolated"] if base else False))
    enabled = bool(raw.get("enabled", base.get("enabled", True) if base else True))

    return {
        "id": pid,
        "name": name,
        "icon": icon,
        "color": color,
        "slots": slots,
        "failover": failover,
        "builtin": builtin,
        "isolated": isolated,
        "enabled": enabled,
    }


def _normalize_failover_policy(raw):
    pol = copy.deepcopy(DEFAULT_FAILOVER_POLICY)
    if not isinstance(raw, dict):
        return pol
    if "enabled" in raw:
        pol["enabled"] = bool(raw.get("enabled"))
    if "threshold_pct" in raw and raw.get("threshold_pct") is not None:
        try:
            pct = float(raw["threshold_pct"])
            pct = max(50.0, min(100.0, pct))
            pol["threshold_pct"] = int(pct) if pct.is_integer() else round(pct, 1)
        except (TypeError, ValueError):
            pass
    action = str(raw.get("exhaustion_action") or "").strip()
    if action in VALID_EXHAUSTION_ACTIONS:
        pol["exhaustion_action"] = action
    fb_model = raw.get("api_fallback_model")
    if isinstance(fb_model, str) and is_supported_model_id(fb_model.strip()):
        pol["api_fallback_model"] = fb_model.strip()
    chain = raw.get("cloud_fallback_chain")
    if isinstance(chain, list):
        cleaned_chain = []
        seen_chain = set()
        for item in chain:
            if not isinstance(item, str):
                continue
            mid = item.strip()
            if mid and is_supported_model_id(mid) and mid not in seen_chain:
                cleaned_chain.append(mid)
                seen_chain.add(mid)
        if cleaned_chain:
            pol["cloud_fallback_chain"] = cleaned_chain
        else:
            pol["cloud_fallback_chain"] = list(DEFAULT_CLOUD_FALLBACK_CHAIN)
    else:
        pol["cloud_fallback_chain"] = list(DEFAULT_CLOUD_FALLBACK_CHAIN)
    act_fo = raw.get("active_failover")
    if isinstance(act_fo, dict):
        pol["active_failover"] = dict(act_fo)
    elif act_fo is None:
        pol["active_failover"] = None
    return pol


def _default_state():
    return {
        "active_profile_id": DEFAULT_PROFILES[0]["id"],
        "view_mode": "all",
        "enabled_providers": _default_enabled_providers(),
        "failover_policy": copy.deepcopy(DEFAULT_FAILOVER_POLICY),
        "profiles": copy.deepcopy(DEFAULT_PROFILES),
    }


def _normalize_state(raw):
    if not isinstance(raw, dict):
        return _default_state()

    profiles = []
    seen_ids = set()
    raw_profiles = raw.get("profiles")
    if isinstance(raw_profiles, list):
        for item in raw_profiles:
            norm = _normalize_profile_dict(item)
            if norm and norm["id"] not in seen_ids:
                profiles.append(norm)
                seen_ids.add(norm["id"])

    for builtin in DEFAULT_PROFILES:
        if builtin["id"] not in seen_ids:
            profiles.append(copy.deepcopy(builtin))
            seen_ids.add(builtin["id"])

    view_mode = raw.get("view_mode")
    if view_mode not in VALID_VIEW_MODES:
        view_mode = "all"

    active_id = str(raw.get("active_profile_id") or "").strip()
    if active_id not in seen_ids:
        active_id = profiles[0]["id"] if profiles else DEFAULT_PROFILES[0]["id"]

    return {
        "active_profile_id": active_id,
        "view_mode": view_mode,
        "enabled_providers": _normalize_enabled_providers(raw.get("enabled_providers")),
        "failover_policy": _normalize_failover_policy(raw.get("failover_policy")),
        "profiles": profiles,
    }


def _write_state_unlocked(target_path, state):
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp_path.write_text(payload, encoding="utf-8", newline="\n")
        tmp_path.replace(target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _load_state_unlocked(target_path):
    if not target_path.is_file():
        state = _default_state()
        _write_state_unlocked(target_path, state)
        return state
    try:
        raw_text = target_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text) if raw_text.strip() else None
    except (OSError, ValueError):
        parsed = None
    if not isinstance(parsed, dict):
        state = _default_state()
        _write_state_unlocked(target_path, state)
        return state
    return _normalize_state(parsed)


def load_profiles_state(path=None):
    """Load WolfeDen pack profiles state, seeding defaults when missing."""
    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        return copy.deepcopy(_load_state_unlocked(target_path))


def save_profile(payload, path=None):
    """Validate and upsert a pack profile, returning the updated state."""
    if not isinstance(payload, dict):
        raise ValueError("Profile payload must be a JSON object")

    raw_id = payload.get("id")
    if raw_id is not None:
        pid = str(raw_id).strip()
        if not pid or not _PROFILE_ID_RE.match(pid):
            raise ValueError("Invalid profile id; use 1-64 alphanumeric, '-' or '_' characters")
    else:
        raw_name = str(payload.get("name") or payload.get("label") or "").strip()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_name).strip("-_").lower()
        if not slug or not _PROFILE_ID_RE.match(slug):
            raise ValueError("Profile id is required")
        pid = slug[:64]

    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        state = _load_state_unlocked(target_path)
        profiles = state["profiles"]
        existing_idx = next((idx for idx, p in enumerate(profiles) if p["id"] == pid), None)
        existing = profiles[existing_idx] if existing_idx is not None else None
        builtin_base = _BUILTIN_BY_ID.get(pid)

        if "name" in payload or "label" in payload:
            name = str(payload.get("name") if "name" in payload else payload.get("label") or "").strip()
            if not name:
                raise ValueError("Profile name cannot be empty")
        elif existing is not None:
            name = existing["name"]
        else:
            raise ValueError("Profile name is required")

        if "icon" in payload:
            icon = str(payload.get("icon") or "").strip() or "layers"
        elif existing is not None:
            icon = existing["icon"]
        else:
            icon = "layers"

        if "color" in payload:
            color = str(payload.get("color") or "").strip()
            if not color:
                raise ValueError("Profile color cannot be empty")
        elif existing is not None:
            color = existing["color"]
        else:
            color = "#e89c52"

        base_slots = copy.deepcopy(existing["slots"]) if existing is not None else copy.deepcopy(DEFAULT_PROFILES[0]["slots"])
        if "slots" in payload and payload["slots"] is not None:
            raw_slots = payload["slots"]
            if not isinstance(raw_slots, dict):
                raise ValueError("Profile slots must be an object")
            for role, model_id in raw_slots.items():
                if role not in SLOT_ROLES:
                    raise ValueError(f"Unknown slot role: {role}")
                if model_id is None or str(model_id).strip() == "":
                    continue
                cleaned_model = str(model_id).strip()
                if not is_supported_model_id(cleaned_model):
                    raise ValueError(f"Unknown model id for slot '{role}': {cleaned_model}")
                base_slots[role] = cleaned_model

        if "failover" in payload and payload["failover"] is not None:
            failover = str(payload["failover"]).strip()
            if failover not in VALID_FAILOVERS:
                raise ValueError(f"Invalid failover '{failover}'; expected one of {VALID_FAILOVERS}")
        elif existing is not None:
            failover = existing["failover"]
        else:
            failover = "low_spend"

        is_builtin = bool(builtin_base) or (bool(existing.get("builtin")) if existing else False)
        if "isolated" in payload:
            isolated = bool(payload["isolated"])
        elif existing is not None:
            isolated = bool(existing["isolated"])
        else:
            isolated = False
        if "enabled" in payload:
            enabled = bool(payload["enabled"])
        elif existing is not None:
            enabled = bool(existing.get("enabled", True))
        else:
            enabled = True

        record = {
            "id": pid,
            "name": name,
            "icon": icon,
            "color": color,
            "slots": base_slots,
            "failover": failover,
            "builtin": is_builtin,
            "isolated": isolated,
            "enabled": enabled,
        }

        if existing_idx is not None:
            profiles[existing_idx] = record
        else:
            profiles.append(record)

        # wp-4y0.62: switching a Model Stack off must not strand the active seat
        # or leave its provider advertised as live. Only an *explicit* ``enabled``
        # write acts here, and only when it actually changes the stored value, so
        # an unrelated profile edit never rewrites provider state.
        was_enabled = bool(existing.get("enabled", True)) if existing is not None else None
        if "enabled" in payload and (was_enabled is None or was_enabled != enabled):
            if not enabled and state["active_profile_id"] == pid:
                fallback = _disabled_stack_guard.resolve_enabled_fallback_stack(
                    state, exclude_ids=(pid,)
                )
                if fallback is not None:
                    state["active_profile_id"] = fallback["id"]
            state = _disabled_stack_guard.sync_enabled_providers_for_profiles(
                state, provider_for_model=provider_for_model
            )

        _write_state_unlocked(target_path, state)
        return copy.deepcopy(state)


def delete_profile(profile_id, path=None):
    """Delete a custom pack profile; refuses deleting built-in packs."""
    pid = str(profile_id or "").strip()
    if not pid:
        raise ValueError("Profile id is required")

    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        state = _load_state_unlocked(target_path)
        profiles = state["profiles"]
        match = next((p for p in profiles if p["id"] == pid), None)
        if match is None:
            raise ValueError(f"Profile not found: {pid}")
        if match.get("builtin") or pid in _BUILTIN_BY_ID:
            raise ValueError(f"Cannot delete built-in profile: {pid}")

        state["profiles"] = [p for p in profiles if p["id"] != pid]
        if state["active_profile_id"] == pid:
            state["active_profile_id"] = state["profiles"][0]["id"] if state["profiles"] else "claude"

        _write_state_unlocked(target_path, state)
        return copy.deepcopy(state)


def set_active_profile(profile_id=None, view_mode=None, path=None):
    """Update active_profile_id and/or view_mode ('all' or 'isolated')."""
    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        state = _load_state_unlocked(target_path)
        if profile_id is not None:
            pid = str(profile_id).strip()
            if not any(p["id"] == pid for p in state["profiles"]):
                raise ValueError(f"Profile not found: {pid}")
            state["active_profile_id"] = pid

        if view_mode is not None:
            mode = str(view_mode).strip()
            if mode not in VALID_VIEW_MODES:
                raise ValueError(f"Invalid view_mode '{mode}'; expected 'all' or 'isolated'")
            state["view_mode"] = mode

        _write_state_unlocked(target_path, state)
        return copy.deepcopy(state)


def reorder_profiles(order_ids, path=None):
    """Reorder profiles according to priority list `order_ids`."""
    if not isinstance(order_ids, (list, tuple)):
        raise ValueError("order must be a list of profile ids")
    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        state = _load_state_unlocked(target_path)
        by_id = {p["id"]: p for p in state["profiles"]}
        reordered = []
        seen = set()
        for raw_pid in order_ids:
            pid = str(raw_pid or "").strip()
            if pid in by_id and pid not in seen:
                reordered.append(by_id[pid])
                seen.add(pid)
        for p in state["profiles"]:
            if p["id"] not in seen:
                reordered.append(p)
                seen.add(p["id"])
        state["profiles"] = reordered
        _write_state_unlocked(target_path, state)
        return copy.deepcopy(state)


def set_profile_enabled(profile_id, enabled, path=None):
    """Enable or disable a pack profile in priority order."""
    pid = str(profile_id or "").strip()
    if not pid:
        raise ValueError("Profile id is required")
    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        state = _load_state_unlocked(target_path)
        match = next((p for p in state["profiles"] if p["id"] == pid), None)
        if match is None:
            raise ValueError(f"Profile not found: {pid}")
        was_enabled = bool(match.get("enabled", True))
        new_enabled = bool(enabled)
        match["enabled"] = new_enabled
        if was_enabled != new_enabled:
            if not new_enabled and state["active_profile_id"] == pid:
                fallback = _disabled_stack_guard.resolve_enabled_fallback_stack(
                    state, exclude_ids=(pid,)
                )
                if fallback is not None:
                    state["active_profile_id"] = fallback["id"]
            state = _disabled_stack_guard.sync_enabled_providers_for_profiles(
                state, provider_for_model=provider_for_model
            )
        _write_state_unlocked(target_path, state)
        return copy.deepcopy(state)


def update_failover_policy(payload, path=None):
    """Update top-level priority failover & exhaustion policy settings."""
    if not isinstance(payload, dict):
        raise ValueError("Policy payload must be a JSON object")
    target_path = _resolve_path(path)
    with _PROFILES_LOCK:
        state = _load_state_unlocked(target_path)
        pol = copy.deepcopy(state.get("failover_policy") or DEFAULT_FAILOVER_POLICY)
        if "enabled" in payload:
            pol["enabled"] = bool(payload["enabled"])
        if "threshold_pct" in payload and payload["threshold_pct"] is not None:
            try:
                pct = float(payload["threshold_pct"])
            except (TypeError, ValueError) as exc:
                raise ValueError("threshold_pct must be numeric") from exc
            if pct < 50 or pct > 100:
                raise ValueError("threshold_pct must be between 50 and 100")
            pol["threshold_pct"] = int(pct) if pct.is_integer() else round(pct, 1)
        if "exhaustion_action" in payload and payload["exhaustion_action"] is not None:
            act = str(payload["exhaustion_action"]).strip()
            if act not in VALID_EXHAUSTION_ACTIONS:
                raise ValueError(f"Invalid exhaustion_action '{act}'; expected one of {VALID_EXHAUSTION_ACTIONS}")
            pol["exhaustion_action"] = act
        if "api_fallback_model" in payload and payload["api_fallback_model"] is not None:
            fbm = str(payload["api_fallback_model"]).strip()
            if not is_supported_model_id(fbm):
                raise ValueError(f"Unknown api_fallback_model '{fbm}'")
            pol["api_fallback_model"] = fbm
        if "cloud_fallback_chain" in payload and payload["cloud_fallback_chain"] is not None:
            chain = payload["cloud_fallback_chain"]
            if not isinstance(chain, list):
                raise ValueError("cloud_fallback_chain must be a list of model IDs")
            cleaned_chain = []
            seen_chain = set()
            for item in chain:
                if not isinstance(item, str):
                    raise ValueError("cloud_fallback_chain entries must be model ID strings")
                mid = item.strip()
                if not is_supported_model_id(mid):
                    raise ValueError(f"Unknown cloud_fallback_chain model '{mid}'")
                if mid not in seen_chain:
                    cleaned_chain.append(mid)
                    seen_chain.add(mid)
            if not cleaned_chain:
                raise ValueError("cloud_fallback_chain must contain at least one model ID")
            pol["cloud_fallback_chain"] = cleaned_chain
        if "active_failover" in payload:
            af = payload["active_failover"]
            if af is not None and not isinstance(af, dict):
                raise ValueError("active_failover must be an object or null")
            pol["active_failover"] = dict(af) if af is not None else None
        state["failover_policy"] = _normalize_failover_policy(pol)
        _write_state_unlocked(target_path, state)
        return copy.deepcopy(state)


def first_enabled_pack(state=None):
    """Return the highest-priority enabled pack profile."""
    active_state = state if isinstance(state, dict) else load_profiles_state()
    profiles = active_state.get("profiles") if isinstance(active_state, dict) else DEFAULT_PROFILES
    for p in profiles:
        if isinstance(p, dict) and p.get("enabled", True):
            return copy.deepcopy(p)
    return copy.deepcopy(profiles[0]) if profiles else None


def next_failover_pack(current_profile_id=None, state=None):
    """Return the next enabled pack profile after current_profile_id in priority order."""
    active_state = state if isinstance(state, dict) else load_profiles_state()
    profiles = active_state.get("profiles") if isinstance(active_state, dict) else []
    cur_id = str(current_profile_id or active_state.get("active_profile_id") or "").strip()
    found_idx = next(
        (i for i, p in enumerate(profiles) if isinstance(p, dict) and p.get("id") == cur_id),
        -1,
    )
    if found_idx < 0:
        return None
    for cand in profiles[found_idx + 1:]:
        if isinstance(cand, dict) and cand.get("enabled", True):
            return copy.deepcopy(cand)
    return None


def resolve_failover_model(profile_id, state=None):
    """Resolve the failover model id for a pack profile (or None for 'pause')."""
    active_state = state if isinstance(state, dict) else load_profiles_state()
    pid = str(profile_id or "").strip()
    profiles = active_state.get("profiles") if isinstance(active_state, dict) else None
    if not isinstance(profiles, list):
        profiles = DEFAULT_PROFILES
    profile = next((p for p in profiles if isinstance(p, dict) and p.get("id") == pid), None)
    if profile is None:
        return None
    return _FAILOVER_MODEL_MAP.get(profile.get("failover"))


def get_cloud_fallback_chain(failover_policy=None):
    """Return a fresh list of cloud fallback model IDs, highest priority first.

    Uses ``failover_policy["cloud_fallback_chain"]`` when present and falls back
    to ``DEFAULT_CLOUD_FALLBACK_CHAIN`` (qwen4 -> deepseek -> glm) otherwise.
    """
    pol = failover_policy if isinstance(failover_policy, dict) else DEFAULT_FAILOVER_POLICY
    chain = pol.get("cloud_fallback_chain")
    if not isinstance(chain, list):
        return list(DEFAULT_CLOUD_FALLBACK_CHAIN)
    cleaned = []
    seen = set()
    for item in chain:
        if not isinstance(item, str):
            continue
        mid = item.strip()
        if mid and is_supported_model_id(mid) and mid not in seen:
            cleaned.append(mid)
            seen.add(mid)
    return cleaned or list(DEFAULT_CLOUD_FALLBACK_CHAIN)


def resolve_safe_api_fallback_model(failover_policy=None, *, exhausted_platforms=None):
    """Return the API fallback model, never one whose platform just ran out (wp-4y0.32).

    ``continue_api`` must not loop back onto an exhausted platform: when the
    configured ``api_fallback_model`` resolves (via :func:`provider_for_model`)
    to a platform in ``exhausted_platforms``, walk ``cloud_fallback_chain`` and
    return the first model on a platform that is NOT exhausted. When every
    entry is exhausted the configured model is returned unchanged (degenerate
    case: the user's explicit pick beats silently spawning nothing).
    """
    pol = _normalize_failover_policy(failover_policy)
    exhausted = {
        str(x).strip().lower()
        for x in (exhausted_platforms or ())
        if str(x or "").strip()
    }
    candidate = str(pol.get("api_fallback_model") or "").strip() or "qwen4"
    if provider_for_model(candidate) not in exhausted:
        return candidate
    for model_id in get_cloud_fallback_chain(pol):
        if provider_for_model(model_id) not in exhausted:
            return model_id
    return candidate


def provider_for_model(model, resolved_model=None):
    """Return canonical provider id for a model or resolved OpenRouter/local identifier."""
    m = str(model or "").strip().lower()
    r = str(resolved_model or "").strip().lower()

    def _from_token(tok):
        if not tok:
            return None
        if tok in PROVIDER_MODELS:
            return PROVIDER_MODELS[tok]["provider_id"]
        if tok.startswith("openrouter/"):
            if tok.startswith("openrouter/google/"):
                return "antigravity"
            if tok.startswith("openrouter/openai/"):
                return "codex"
            return "openrouter"
        if tok.startswith("basalt/") or tok == "local-basalt" or tok == "qwen4-35b-a3b-nvfp4":
            return "local-basalt"
        if tok.startswith("vllm/") or tok == "local-vllm":
            return "local-vllm"
        if tok == "lan-m4" or tok.startswith("lan-m4/"):
            return "lan-m4"
        if tok.startswith("qwen") and "/" not in tok:
            return "local-vllm"
        if tok.startswith("antigravity") or tok == "helium" or any(w in tok for w in ("gemini", "neon", "carbon", "helium", "argon", "hydrogen")):
            return "antigravity"
        if tok.startswith("codex") or tok.startswith("gpt-") or tok.startswith("openai/") or any(w in tok for w in ("astra", "sol", "terra", "luna")):
            return "codex"
        if (
            tok in ("qwen4", "deepseek", "glm", "glm-pro")
            or tok.startswith(("deepseek/", "deepseek-", "z-ai/", "glm-", "glm/"))
            or ("/" in tok and not tok.startswith("anthropic/"))
        ):
            return "openrouter"
        if tok in ("opus", "sonnet", "haiku", "fable") or tok.startswith(("claude", "anthropic/")):
            return "claude"
        return None

    # Prefer explicit routed targets when a generic Claude alias wraps OpenRouter/local models.
    if r and (r.startswith("openrouter/") or r.startswith("vllm/") or r.startswith("basalt/")):
        routed = _from_token(r)
        if routed:
            return routed

    primary = _from_token(m)
    if primary:
        return primary

    fallback = _from_token(r)
    if fallback:
        return fallback

    return "claude"


def session_pack_id(session, state=None):
    """Infer the pack profile id for a session dict."""
    if not isinstance(session, dict):
        return "claude"

    explicit = session.get("pack_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()

    known_ids = {"claude", "neon", "codex", "hybrid"}
    if isinstance(state, dict) and isinstance(state.get("profiles"), list):
        for p in state["profiles"]:
            if isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"]:
                known_ids.add(p["id"])

    tag = session.get("tag")
    if isinstance(tag, str) and tag.strip().lower() in known_ids:
        return tag.strip().lower()

    tags = session.get("tags")
    if isinstance(tags, (list, tuple, set)):
        for item in tags:
            if isinstance(item, str) and item.strip().lower() in known_ids:
                return item.strip().lower()

    provider = provider_for_model(session.get("model"), session.get("resolved_model"))
    if provider == "antigravity":
        return "neon"
    if provider == "codex":
        return "codex"
    if provider == "claude":
        return "claude"

    if isinstance(state, dict):
        active_id = state.get("active_profile_id")
        model_id = str(session.get("model") or "").strip()
        profiles = state.get("profiles") or []
        active_profile = next((p for p in profiles if isinstance(p, dict) and p.get("id") == active_id), None)
        if active_profile and model_id and model_id in (active_profile.get("slots") or {}).values():
            return active_id

    return "claude"


def _extract_text_from_json_obj(obj):
    if not isinstance(obj, dict):
        return None
    for key in ("result", "text", "response", "content", "output_text"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val
    item = obj.get("item")
    if isinstance(item, dict) and item.get("type") == "agent_message":
        val = item.get("text")
        if isinstance(val, str) and val:
            return val
    msg = obj.get("message")
    if isinstance(msg, dict):
        val = msg.get("content")
        if isinstance(val, str) and val:
            return val
    return None


def _unwrap_cli_event(ev):
    """Unwrap the real Codex CLI's ``{"id": ..., "msg": {...}}`` envelope (wp-4y0.28).

    Codex JSONL notifications nest the actual event under ``msg``; flat shapes
    (and every other CLI's output) pass through untouched so both formats parse.
    """
    if isinstance(ev, dict):
        inner = ev.get("msg")
        if isinstance(inner, dict) and ("type" in inner or "thread_id" in inner):
            return inner
    return ev


def _codex_thread_id(ev):
    """Extract a valid Codex thread_id from an already-unwrapped event dict."""
    if not isinstance(ev, dict):
        return None
    for cand in (ev.get("thread_id"), ev.get("conversation_id")):
        if isinstance(cand, str) and is_valid_uuid(cand):
            return cand.strip()
    return None


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_PROVIDER_ALLOWED_TOOLS = (
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(git status*)", "Bash(git diff*)",
    "PowerShell(git status*)", "PowerShell(git diff*)",
)
_UNSET = object()


def is_valid_uuid(val):
    """Return True if val is a well-formed RFC 4122 UUID string."""
    return isinstance(val, str) and bool(_UUID_RE.match(val.strip()))


def _parse_json_cli_output(stdout, stderr, returncode):
    raw = (stdout or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                obj = _unwrap_cli_event(obj)
                sid = obj.get("session_id") or _codex_thread_id(obj)
                sid = sid.strip() if isinstance(sid, str) and is_valid_uuid(sid) else None
                is_err = bool(obj.get("is_error")) or (obj.get("type") == "error")
                text = _extract_text_from_json_obj(obj) or ""
                if is_err:
                    err_msg = text or str(obj.get("error") or stderr or "CLI returned an error").strip()
                    return False, text, err_msg, sid
                if returncode == 0:
                    return True, text, None, sid
                return False, text, (stderr or text or f"Exit code {returncode}").strip(), sid
        except ValueError:
            pass

        collected = []
        last_err = None
        last_sid = None
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                ev = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            ev = _unwrap_cli_event(ev)
            if not isinstance(ev, dict):
                continue
            cand_sid = ev.get("session_id") or _codex_thread_id(ev)
            if isinstance(cand_sid, str) and is_valid_uuid(cand_sid):
                last_sid = cand_sid.strip()
            if ev.get("is_error") or ev.get("type") == "error":
                last_err = str(ev.get("error") or ev.get("message") or ev.get("result") or "CLI error").strip()
            elif ev.get("type") == "turn.failed":
                err_obj = ev.get("error")
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else err_obj
                last_err = str(err_msg or "Codex turn failed").strip()
            extracted = _extract_text_from_json_obj(ev)
            if extracted:
                collected.append(extracted)
        if last_err:
            return False, "\n".join(collected), last_err, last_sid
        if collected and returncode == 0:
            return True, collected[-1], None, last_sid

    if returncode == 0:
        return True, raw, None, None
    err = (stderr or raw or f"Exit code {returncode}").strip()
    return False, "", err, None


def _wrap_cli_cmd(exe, args):
    exe_str = str(exe)
    if os.name == "nt" and exe_str.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", exe_str] + list(args)
    return [exe_str] + list(args)


def _kill_proc_tree(proc):
    """Best-effort termination of a subprocess and its children."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and isinstance(pid, int) and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=_CREATE_NO_WINDOW,
                check=False,
            )
            return
        except Exception:
            pass
    elif os.name != "nt" and isinstance(pid, int) and pid > 0:
        try:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _summarize_tool_use(name, inp):
    """Return a concise human-readable one-line description for a tool_use event."""
    return _agy_store.format_tool_summary(name, inp, max_len=90)


def _run_subprocess(cmd, cwd, env, timeout, input_text=None):
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if input_text is not None:
        kwargs["input"] = input_text
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    kwargs.update(win_no_flash_subprocess_kwargs())
    return subprocess.run(cmd, **kwargs)


def _agy_payload_text(obj, keys):
    """Return the first non-empty assistant text among ``obj``'s ``keys``.

    agy carries response bodies in different shapes depending on the event and
    CLI build: plain strings, ``{"content": ...}`` / ``{"text": ...}`` dicts and
    lists of ``{"type": "text", "text": ...}`` content blocks. wp-4y0.33.
    """
    if not isinstance(obj, dict):
        return ""
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str):
            if val.strip():
                return val
        elif isinstance(val, dict):
            inner = _agy_payload_text(val, ("content", "text", "response"))
            if inner:
                return inner
        elif isinstance(val, list):
            blocks = [
                blk.get("text")
                for blk in val
                if isinstance(blk, dict) and isinstance(blk.get("text"), str)
            ]
            joined = "".join(t for t in blocks if t)
            if joined.strip():
                return joined
    return ""


def _agy_step_full_text(su):
    """Full assistant body of an agy ``agent_response`` step_update, or ""."""
    return _agy_payload_text(su, ("text", "response", "content", "message"))


def _agy_transcript_final_text(conv_id, tail_bytes=262144):
    """Best-effort final assistant text from the agy brain transcript, or "".

    Mirrors the harness rule in server.py (``_agy_transcript_turn_done``): the
    last PLANNER_RESPONSE with non-empty ``content`` and no pending
    ``tool_calls`` after the last explicit USER_INPUT is the turn's final
    answer. Used only as a last-resort fallback when every stream capture path
    came up empty, and it must never raise: a missing/invalid conversation id
    or an unreadable (sandboxed) transcript all return "".
    """
    if not conv_id:
        return ""
    try:
        path = _agy_store._resolve_transcript_path(conv_id)
        ppath = pathlib.Path(path)
        size = ppath.stat().st_size
        with ppath.open("rb") as handle:
            if size > tail_bytes:
                handle.seek(size - tail_bytes)
            raw = handle.read()
    except Exception:
        return ""
    final_text = ""
    user_seen = False
    for line in raw.splitlines():
        if not line:
            continue
        if b'"PLANNER_RESPONSE"' not in line and b'"USER_INPUT"' not in line and b'"GENERIC"' not in line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        etype = str(obj.get("type") or "")
        if etype == "USER_INPUT":
            src = obj.get("source")
            if src not in (None, "", "USER_EXPLICIT"):
                continue
            content = obj.get("content")
            if not (isinstance(content, str) and content.strip()):
                continue
            user_seen = True
            final_text = ""
        elif etype == "GENERIC":
            if user_seen:
                final_text = ""
        elif etype == "PLANNER_RESPONSE":
            if not user_seen:
                continue
            content = obj.get("content")
            tool_calls = obj.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                final_text = ""
            elif isinstance(content, str) and content.strip():
                final_text = content
    return final_text.strip()


def _run_streaming_subprocess(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
    """Run a CLI subprocess with line-buffered stdout, emitting live events."""
    if stop_event is not None and stop_event.is_set():
        return False, "", "Stopped by user", None

    kwargs = {
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "env": env,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if os.name == "nt":
        kwargs.update(win_no_flash_subprocess_kwargs())
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)

    state_lock = threading.Lock()
    assistant_chunks = []
    delta_chunks = []
    plain_lines = []
    stderr_chunks = []
    last_sid = [None]
    result_info = {"text": "", "is_error": False, "error": None}
    agy_tool_seen = set()
    agy_pending_unindexed = [0]
    agy_thinking_seen = set()
    agy_resp_needs_sep = [False]
    # wp-4y0.33: per-segment agent_response capture state. ``agy_seg_deltas``
    # holds the text_delta chunks streamed for the current agent_response step
    # and ``agy_seg_start`` the delta_chunks index it begins at, so a full-body
    # DONE payload can be deduped or swapped in without duplicating the text.
    agy_seg_deltas = []
    agy_seg_start = [None]
    agy_resp_done_seen = set()
    codex_tool_seen = set()

    def _emit(payload):
        if callable(on_event):
            try:
                on_event(payload)
            except Exception:
                pass

    def _set_sid(cand):
        if isinstance(cand, str) and is_valid_uuid(cand):
            with state_lock:
                last_sid[0] = cand.strip()

    def _get_sid():
        with state_lock:
            return last_sid[0]

    def _writer():
        if proc.stdin is None:
            return
        try:
            if input_text is not None:
                proc.stdin.write(input_text)
                proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _read_stderr():
        if proc.stderr is None:
            return
        try:
            for chunk in proc.stderr:
                with state_lock:
                    stderr_chunks.append(chunk)
        except OSError:
            pass

    def _handle_json_ev(ev):
        if not isinstance(ev, dict):
            return
        ev = _unwrap_cli_event(ev)
        if not isinstance(ev, dict):
            return
        _set_sid(ev.get("session_id") or _codex_thread_id(ev))
        agy_event = ev.get("event")
        if agy_event == "step_update" and isinstance(ev.get("step_update"), dict):
            su = ev["step_update"]
            _set_sid(su.get("conversation_id"))
            st_type = str(su.get("step_type") or "")
            st_state = str(su.get("state") or "")
            delta = su.get("text_delta")
            # wp-4y0.33: response deltas belong to agent_response steps only —
            # a thinking step's text_delta must never leak into the captured
            # answer (mirrors the server.py harness rule that text_buf stays
            # reserved for agent_response).
            if isinstance(delta, str) and delta and st_type != "thinking":
                with state_lock:
                    if agy_resp_needs_sep[0] and delta_chunks:
                        delta_chunks.append("\n\n")
                        _emit({"kind": "text_delta", "text": "\n\n"})
                    agy_resp_needs_sep[0] = False
                    if not agy_seg_deltas:
                        agy_seg_start[0] = len(delta_chunks)
                    agy_seg_deltas.append(delta)
                    delta_chunks.append(delta)
                _emit({"kind": "text_delta", "text": delta})
            if st_type == "agent_response" and st_state == "DONE":
                # wp-4y0.33: some agy builds deliver the completed body on the
                # DONE step (text / response / content / message) instead of —
                # or in addition to — streaming text_delta chunks. Capture the
                # full body, deduplicating against the deltas already streamed
                # for the same step so the response is never doubled.
                full_txt = _agy_step_full_text(su)
                step_idx = su.get("step_index")
                if full_txt and step_idx is not None:
                    r_key = (_get_sid(), step_idx)
                    if r_key in agy_resp_done_seen:
                        full_txt = ""  # repeated DONE body for one step: already captured
                    else:
                        agy_resp_done_seen.add(r_key)
                with state_lock:
                    seg_txt = "".join(agy_seg_deltas)
                    if full_txt:
                        seg_norm = " ".join(seg_txt.split())
                        full_norm = " ".join(full_txt.split())
                        if not seg_norm:
                            # Nothing streamed for this step: the DONE body is it.
                            if delta_chunks:
                                delta_chunks.append("\n\n")
                                _emit({"kind": "text_delta", "text": "\n\n"})
                            delta_chunks.append(full_txt)
                            agy_seg_start[0] = len(delta_chunks) - 1
                            agy_seg_deltas.append(full_txt)
                            _emit({"kind": "text_delta", "text": full_txt})
                        elif full_norm == seg_norm or full_norm in seg_norm:
                            pass  # deltas already carried this text (or more of it)
                        elif seg_norm in full_norm:
                            # DONE body is the authoritative extended version of
                            # the streamed deltas: replace the segment, never append.
                            if agy_seg_start[0] is not None:
                                delta_chunks[agy_seg_start[0]:] = [full_txt]
                        else:
                            # Disjoint bodies: both are real text, keep them separated.
                            delta_chunks.append("\n\n")
                            _emit({"kind": "text_delta", "text": "\n\n"})
                            delta_chunks.append(full_txt)
                            agy_seg_start[0] = len(delta_chunks) - 1
                            agy_seg_deltas.append(full_txt)
                            _emit({"kind": "text_delta", "text": full_txt})
                    if delta_chunks:
                        agy_resp_needs_sep[0] = True
                    agy_seg_deltas[:] = []
                    agy_seg_start[0] = None
            elif st_type == "thinking":
                t_key = (_get_sid(), su.get("step_index"))
                if st_state == "DONE" or (su.get("step_index") is not None and t_key not in agy_thinking_seen):
                    t_txt = " ".join(str(su.get("thinking") or su.get("text") or "").split())[:140]
                    if t_txt:
                        if su.get("step_index") is not None:
                            agy_thinking_seen.add(t_key)
                        _emit({"kind": "thinking", "text": t_txt})
            elif st_type == "tool" and st_state in ("ACTIVE", "DONE", "ERROR"):
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                step_idx = su.get("step_index")
                should_emit = False
                if step_idx is None:
                    if st_state == "ACTIVE":
                        agy_pending_unindexed[0] += 1
                        should_emit = True
                    elif agy_pending_unindexed[0] > 0:
                        agy_pending_unindexed[0] -= 1
                    else:
                        should_emit = True
                else:
                    step_key = (_get_sid(), step_idx)
                    if step_key not in agy_tool_seen:
                        agy_tool_seen.add(step_key)
                        should_emit = True
                if should_emit:
                    nm = str(su.get("tool_name") or info.get("name") or su.get("name") or "Tool")
                    params = info.get("parameters")
                    if not isinstance(params, dict):
                        params = su.get("args") if isinstance(su.get("args"), dict) else {}
                    skill_name = _agy_store.detect_skill_invocation(nm, params)
                    payload = {
                        "kind": "tool",
                        "name": nm,
                        "summary": _summarize_tool_use(nm, params),
                    }
                    if skill_name:
                        payload["skill_name"] = skill_name
                    _emit(payload)
            return
        if agy_event == "result":
            res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
            _set_sid(res_obj.get("conversation_id"))
            r_status = str(res_obj.get("status") or "").upper()
            # wp-4y0.33: response is canonical, but some builds fill text /
            # output / message instead. An empty response must not blank a
            # stream that already captured deltas or full-body DONE text.
            r_text = _agy_payload_text(res_obj, ("response", "text", "output", "message")).strip()
            r_err = str(res_obj.get("error") or ev.get("error") or "").strip()
            is_err = (r_status != "SUCCESS") if r_status else bool(r_err)
            with state_lock:
                if r_text:
                    result_info["text"] = r_text
                if is_err:
                    result_info["is_error"] = True
                    result_info["error"] = r_err or r_text or "agy returned an error"
            return
        if agy_event == "error":
            err_msg = str(ev.get("error") or ev.get("message") or "agy error").strip()
            with state_lock:
                result_info["is_error"] = True
                result_info["error"] = err_msg
            return
        if agy_event == "init":
            return
        ev_type = ev.get("type")
        if ev_type in ("item.started", "item.completed") and isinstance(ev.get("item"), dict):
            item = ev["item"]
            i_type = item.get("type")
            i_id = item.get("id")
            if i_type == "agent_message" and ev_type == "item.completed":
                tx = str(item.get("text") or "").strip()
                if tx:
                    with state_lock:
                        assistant_chunks.append(tx)
                    _emit({"kind": "text", "text": tx})
            elif i_type == "reasoning" and ev_type == "item.completed":
                t_txt = " ".join(str(item.get("text") or "").split())[:140]
                if t_txt:
                    _emit({"kind": "thinking", "text": t_txt})
            elif i_type in ("command_execution", "mcp_tool_call", "file_change"):
                if i_id is None or i_id not in codex_tool_seen:
                    if i_id is not None:
                        codex_tool_seen.add(i_id)
                    nm = str(item.get("tool") or i_type)
                    summary_inp = {
                        "command": item.get("command") or "",
                        "path": item.get("path") or "",
                    }
                    skill_name = _agy_store.detect_skill_invocation(nm, summary_inp)
                    payload = {
                        "kind": "tool",
                        "name": nm,
                        "summary": _summarize_tool_use(nm, summary_inp),
                    }
                    if skill_name:
                        payload["skill_name"] = skill_name
                    _emit(payload)
            return
        if ev_type == "turn.failed":
            err_obj = ev.get("error")
            err_msg = (
                str(err_obj.get("message") or err_obj) if isinstance(err_obj, dict) else str(err_obj or "Codex turn failed")
            ).strip()
            with state_lock:
                result_info["is_error"] = True
                result_info["error"] = err_msg
            return
        if ev_type == "stream_event" and isinstance(ev.get("event"), dict):
            _handle_json_ev(ev["event"])
            return
        if ev_type == "assistant":
            msg = ev.get("message")
            content = msg.get("content") if isinstance(msg, dict) else ev.get("content")
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "thinking":
                        t_txt = " ".join(str(blk.get("thinking") or "").split())[:140]
                        if t_txt:
                            _emit({"kind": "thinking", "text": t_txt})
                    elif btype == "tool_use":
                        nm = str(blk.get("name") or "Tool")
                        tool_inp = blk.get("input")
                        skill_name = _agy_store.detect_skill_invocation(nm, tool_inp)
                        payload = {
                            "kind": "tool",
                            "name": nm,
                            "summary": _summarize_tool_use(nm, tool_inp),
                        }
                        if skill_name:
                            payload["skill_name"] = skill_name
                        _emit(payload)
                    elif btype == "text":
                        tx = str(blk.get("text") or "")
                        if tx:
                            with state_lock:
                                assistant_chunks.append(tx)
                            _emit({"kind": "text", "text": tx})
            elif isinstance(content, str) and content:
                with state_lock:
                    assistant_chunks.append(content)
                _emit({"kind": "text", "text": content})
            return
        if ev_type == "content_block_delta":
            delta = ev.get("delta") or {}
            if delta.get("type") == "text_delta":
                tx = str(delta.get("text") or "")
                if tx:
                    with state_lock:
                        delta_chunks.append(tx)
                    _emit({"kind": "text_delta", "text": tx})
            return
        if ev_type == "result":
            res_txt = _extract_text_from_json_obj(ev) or ""
            is_err = bool(ev.get("is_error"))
            err_msg = None
            if is_err:
                err_msg = str(ev.get("error") or res_txt or "CLI returned an error").strip()
            with state_lock:
                if res_txt:
                    result_info["text"] = res_txt
                if is_err:
                    result_info["is_error"] = True
                    result_info["error"] = err_msg
            return
        if ev_type == "error" or ev.get("is_error"):
            err_msg = str(ev.get("error") or ev.get("message") or ev.get("result") or "CLI error").strip()
            with state_lock:
                result_info["is_error"] = True
                result_info["error"] = err_msg

    def _read_stdout():
        if proc.stdout is None:
            return
        try:
            for raw_line in iter(proc.stdout.readline, ""):
                line = raw_line.rstrip("\r\n")
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("{"):
                    try:
                        obj = json.loads(stripped)
                        if isinstance(obj, dict):
                            _handle_json_ev(obj)
                            continue
                    except ValueError:
                        pass
                with state_lock:
                    plain_lines.append(line)
                _emit({"kind": "text", "text": line})
        except OSError:
            pass

    t_in = threading.Thread(target=_writer, daemon=True)
    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_in.start()
    t_out.start()
    t_err.start()

    deadline = None if (timeout is None or timeout <= 0) else (time.monotonic() + float(timeout))
    stopped = False
    timed_out = False
    try:
        while proc.poll() is None:
            if stop_event is not None and stop_event.is_set():
                stopped = True
                _kill_proc_tree(proc)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
                break
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                _kill_proc_tree(proc)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
                break
            time.sleep(0.15)
        t_out.join(timeout=2.0)
        t_err.join(timeout=1.0)
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    rc = proc.poll()
    with state_lock:
        stderr_txt = "".join(stderr_chunks).strip()
        streamed_deltas = "".join(delta_chunks).strip()
        res_text = (result_info["text"] or "").strip()
        preferred_text = (
            streamed_deltas
            if (streamed_deltas and len(streamed_deltas) > len(res_text))
            else (res_text or streamed_deltas)
        )
        final_text = (
            preferred_text
            or "\n\n".join(assistant_chunks)
            or "\n".join(plain_lines)
        ).strip()
        is_err = result_info["is_error"]
        res_err = result_info["error"]
        sid_val = last_sid[0]

    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout)
    if stopped:
        return False, final_text, "Stopped by user", sid_val
    if is_err or res_err:
        return False, final_text, (res_err or stderr_txt or "CLI error"), sid_val
    if rc == 0 and not final_text and sid_val:
        # wp-4y0.33: every capture path can come up empty on a multi-step agy
        # turn (no deltas, no full-body DONE text, no result response). Recover
        # the final assistant text from the brain transcript as a last resort
        # so a Council turn is never silently saved blank. Best-effort: never
        # raises, even in sandboxes without a readable transcript.
        try:
            final_text = _agy_transcript_final_text(sid_val)
        except Exception:
            final_text = ""
    if rc == 0:
        return True, final_text, None, sid_val
    return False, final_text, (stderr_txt or f"Exit code {rc}"), sid_val


def sanitize_routing_policy(raw):
    """Return a clean routing_policy dictionary merged with defaults."""
    pol = copy.deepcopy(DEFAULT_ROUTING_POLICY)
    if not isinstance(raw, dict):
        return pol
    na = str(raw.get("on_native_unavailable") or "").strip().lower()
    if na in VALID_NATIVE_UNAVAILABLE_ACTIONS:
        pol["on_native_unavailable"] = na
    of = str(raw.get("on_openrouter_failure") or "").strip().lower()
    if of in VALID_OPENROUTER_FAILURE_ACTIONS:
        pol["on_openrouter_failure"] = of
    if "warn_on_api_credits" in raw:
        pol["warn_on_api_credits"] = bool(raw.get("warn_on_api_credits"))
    if "warn_on_model_mismatch" in raw:
        pol["warn_on_model_mismatch"] = bool(raw.get("warn_on_model_mismatch"))
    raw_order = raw.get("closest_model_order")
    if isinstance(raw_order, list):
        cleaned = []
        seen = set()
        for item in raw_order:
            if not isinstance(item, str):
                continue
            s = item.strip()
            if s and is_supported_model_id(s) and s not in seen:
                cleaned.append(s)
                seen.add(s)
        if cleaned:
            pol["closest_model_order"] = cleaned
    return pol


def _load_ccr_status_safe():
    try:
        import ccr_manager as _ccr_mgr
        return _ccr_mgr.get_ccr_status(probe_gateway=True)
    except Exception:
        return None


def _strip_route_slug(route):
    text = str(route or "").strip()
    if text.startswith("OpenRouter/"):
        text = text[len("OpenRouter/"):]
    elif text.startswith("vLLM/"):
        text = text[len("vLLM/"):]
    if text.endswith("[1m]"):
        text = text[:-4]
    return text


def _openrouter_health(ccr_status, target_route):
    if not _find_ccr_wrapper():
        return False, "CCR wrapper not found"
    if not isinstance(ccr_status, dict):
        return False, "CCR status unavailable"
    gw = ccr_status.get("gateway") or {}
    if not gw.get("running"):
        return False, "CCR gateway is not running on port %s" % (gw.get("port") or 3456)
    or_prov = None
    for p in ccr_status.get("providers") or []:
        if str(p.get("name") or "").strip().lower() == "openrouter":
            or_prov = p
            break
    if not or_prov:
        return False, "OpenRouter provider is not configured in CCR"
    if not or_prov.get("has_key"):
        return False, "OpenRouter API key is missing in CCR"
    models = [str(m).strip().lower() for m in (or_prov.get("models") or []) if str(m).strip()]
    slug = _strip_route_slug(target_route).lower()
    if models and slug not in models:
        return False, f"Model '{_strip_route_slug(target_route)}' is not in CCR's configured OpenRouter model list"
    return True, "CCR gateway + OpenRouter API ready"


def _local_health(route, local_status):
    low = str(route or "").lower()
    if low == "local-basalt" or low.startswith("basalt/") or low == "qwen4-35b-a3b-nvfp4":
        info = (local_status or {}).get("local-basalt") or {}
        return bool(info.get("available")), str(info.get("detail") or "Basalt unavailable")
    if low == "local-vllm" or low.startswith("vllm/"):
        info = (local_status or {}).get("local-vllm") or {}
        return bool(info.get("available")), str(info.get("detail") or "vLLM unavailable")
    return False, "Not a local route"


_LOCAL_PROVIDERS_CACHE_LOCK = threading.Lock()
_LOCAL_PROVIDERS_CACHE = {"at": 0.0, "data": None}
_LOCAL_PROVIDERS_CACHE_TTL_S = 15.0
_LOCAL_PROVIDERS_REFRESHING = False


def _store_local_providers_cache(data):
    with _LOCAL_PROVIDERS_CACHE_LOCK:
        _LOCAL_PROVIDERS_CACHE["at"] = time.monotonic()
        _LOCAL_PROVIDERS_CACHE["data"] = data


def _start_local_providers_refresh():
    """Kick one coalesced background ``detect_providers(probe_local=True)`` refresh."""
    global _LOCAL_PROVIDERS_REFRESHING
    with _LOCAL_PROVIDERS_CACHE_LOCK:
        if _LOCAL_PROVIDERS_REFRESHING:
            return
        _LOCAL_PROVIDERS_REFRESHING = True

    def _refresh():
        global _LOCAL_PROVIDERS_REFRESHING
        try:
            fresh = detect_providers(probe_local=True)
            if isinstance(fresh, dict):
                _store_local_providers_cache(fresh)
        except Exception:
            pass
        finally:
            with _LOCAL_PROVIDERS_CACHE_LOCK:
                _LOCAL_PROVIDERS_REFRESHING = False

    threading.Thread(target=_refresh, name="local-providers-refresh", daemon=True).start()


def _local_providers_snapshot():
    """Cached local-endpoint status for route preflight (15s TTL, never blocks twice).

    A fresh cache is served as-is; an expired cache is served immediately while
    one coalesced background refresh runs; a cold cache pays the probe once
    synchronously so first-call local routing keeps its exact current semantics.
    """
    now = time.monotonic()
    with _LOCAL_PROVIDERS_CACHE_LOCK:
        data = _LOCAL_PROVIDERS_CACHE["data"]
        if data is not None and (now - _LOCAL_PROVIDERS_CACHE["at"]) < _LOCAL_PROVIDERS_CACHE_TTL_S:
            return data
        cold = data is None
    if cold:
        try:
            fresh = detect_providers(probe_local=True)
        except Exception:
            fresh = None
        if isinstance(fresh, dict):
            _store_local_providers_cache(fresh)
            return fresh
        return {}
    _start_local_providers_refresh()
    return data


def resolve_execution_route(
    model,
    routing_policy=None,
    ccr_status=None,
    local_status=None,
    native_status=None,
    allow_stale=False,
    effort="",
    engine_mode=None,
):
    """Evaluate the 3-stage routing state machine for a requested WolfeDen model."""
    req = str(model or "qwen4").strip()
    pol = sanitize_routing_policy(routing_policy)
    if allow_stale:
        cli = native_status if isinstance(native_status, dict) else probe_native_cli_status(force=False, allow_stale=True)
    else:
        cli = native_status if isinstance(native_status, dict) else probe_native_cli_status(force=False)
    ccr = ccr_status if isinstance(ccr_status, dict) else _load_ccr_status_safe()
    low_req = req.lower()
    needs_local = (
        req in ("local-vllm", "local-basalt")
        or low_req == "qwen4-35b-a3b-nvfp4"
        or req.startswith("vLLM/")
        or low_req.startswith("basalt/")
    )
    if isinstance(local_status, dict):
        loc = local_status
    elif needs_local:
        loc = _local_providers_snapshot()
    else:
        # Non-local models never pay for a local endpoint probe (wp-fat.3).
        loc = {}
    meta = PROVIDER_MODELS.get(req) or {}

    def _finish(
        effective_model,
        resolved_route,
        transport,
        billing_source,
        billing_label,
        fallback_level,
        requires_confirmation=False,
        blocked=False,
        warning="",
        reason="",
        steps=None,
    ):
        return {
            "requested_model": req,
            "effective_model": effective_model,
            "resolved_route": resolved_route,
            "transport": transport,
            "billing_source": billing_source,
            "billing_label": billing_label,
            "fallback_level": fallback_level,
            "requires_confirmation": bool(requires_confirmation),
            "blocked": bool(blocked),
            "warning": warning,
            "reason": reason,
            "steps": steps or [],
            "native_cli": {
                "claude": cli.get("claude", {}),
                "agy": cli.get("agy", {}),
                "codex": cli.get("codex", {}),
            },
        }

    low_req = req.lower()
    if low_req == "local-qwen" or low_req.startswith("ollama/"):
        return _finish(
            req, req, "blocked", "blocked", "Blocked", 2,
            blocked=True,
            reason="Ollama (local-qwen) is no longer supported; use local-basalt or local-vllm.",
            steps=[
                {
                    "stage": 1,
                    "name": "Ollama Route",
                    "status": "blocked",
                    "detail": "Ollama is no longer supported; use local-basalt or local-vllm.",
                }
            ],
        )
    if (
        req in ("local-vllm", "local-basalt")
        or low_req == "qwen4-35b-a3b-nvfp4"
        or req.startswith("vLLM/")
        or low_req.startswith("basalt/")
    ):
        is_basalt_req = req == "local-basalt" or low_req == "qwen4-35b-a3b-nvfp4" or low_req.startswith("basalt/")
        norm_em = str(engine_mode or "").strip().lower()
        preferred = req
        flip_notice = ""
        if norm_em in ("performance", "vllm", "local-vllm") and is_basalt_req:
            preferred = "local-vllm"
            flip_notice = (
                f"[engine-mode] Performance (vLLM) preset is active; routing {req} -> local-vllm (64k ctx)."
            )
        elif norm_em in ("quality", "basalt", "local-basalt") and not is_basalt_req:
            preferred = "local-basalt"
            flip_notice = (
                f"[engine-mode] Quality (Basalt) preset is active; routing {req} -> local-basalt (256k ctx)."
            )
        pref_is_basalt = preferred == "local-basalt" or preferred.lower() == "qwen4-35b-a3b-nvfp4" or preferred.lower().startswith("basalt/")
        pref_label = "Local Basalt ($0)" if pref_is_basalt else "Local · $0"
        ok_pref, pref_detail = _local_health(preferred, loc)
        if ok_pref:
            step_name = "Local GPU Endpoint (Engine Preset)" if flip_notice else "Local GPU Endpoint"
            return _finish(
                preferred, preferred, "local_http", "local", pref_label, 0,
                warning=flip_notice,
                steps=[{"stage": 1, "name": step_name, "status": "selected", "detail": pref_detail}],
            )
        alts = ("local-vllm",) if pref_is_basalt else ("local-basalt",)
        for alt in alts:
            ok_alt, alt_detail = _local_health(alt, loc)
            if ok_alt:
                alt_label = "Local Basalt ($0)" if alt == "local-basalt" else "Local · $0"
                return _finish(
                    alt, alt, "local_http", "local", alt_label, 2,
                    warning=f"Requested {preferred} was unavailable ({pref_detail}); fell back to {alt} ($0).",
                    steps=[
                        {"stage": 1, "name": "Requested Local GPU", "status": "failed", "detail": pref_detail},
                        {"stage": 3, "name": "Alternate Local GPU", "status": "selected", "detail": alt_detail},
                    ],
                )
        return _finish(
            preferred, preferred, "blocked", "blocked", "Blocked", 2,
            blocked=True,
            reason=f"{preferred} is not reachable ({pref_detail}) and no other local GPU server is running.",
            steps=[{"stage": 1, "name": "Local GPU Endpoint", "status": "blocked", "detail": pref_detail}],
        )

    if req.startswith("claude-"):
        c_info = cli.get("claude") or {}
        if c_info.get("installed") and c_info.get("authenticated") is not False:
            return _finish(
                req, req, "claude_cli", "plan", "Claude Plan", 0,
                steps=[{"stage": 1, "name": "Claude Native CLI (Plan Credits)", "status": "selected", "detail": c_info.get("detail") or "Ready"}],
            )
        return _finish(
            req, req, "blocked", "blocked", "Blocked", 0,
            blocked=True,
            reason=f"Claude CLI is not available ({c_info.get('detail') or 'missing'}).",
            steps=[{"stage": 1, "name": "Claude Native CLI", "status": "blocked", "detail": c_info.get("detail") or "Unavailable"}],
        )

    steps = []
    exact_or = meta.get("openrouter_model") if meta else (req if req.startswith("OpenRouter/") else None)

    is_antigravity_model = _is_antigravity_model(req)
    is_native_plan_family = is_antigravity_model or req.startswith("codex-")
    if is_antigravity_model:
        a_info = cli.get("agy") or {}
        has_sdk = _has_module("google.antigravity")
        if has_sdk or (a_info.get("installed") and a_info.get("authenticated")):
            agy_slug = resolve_agy_model(req, effort=effort)
            detail = "Python SDK" if has_sdk else f"agy CLI ({a_info.get('detail') or 'signed in'}) -> {agy_slug}"
            return _finish(
                req, agy_slug, "agy_cli", "plan", "Antigravity Plan", 0,
                steps=[{"stage": 1, "name": "Antigravity Native CLI (Plan Credits)", "status": "selected", "detail": detail}],
            )
        steps.append({
            "stage": 1,
            "name": "Antigravity Native CLI (Plan Credits)",
            "status": "failed",
            "detail": a_info.get("detail") or "agy CLI not installed or not signed in",
        })
    elif req.startswith("codex-"):
        x_info = cli.get("codex") or {}
        if x_info.get("installed") and x_info.get("authenticated") is not False:
            return _finish(
                req, req, "codex_cli", "plan", "Codex Plan", 0,
                steps=[{"stage": 1, "name": "Codex Native CLI (Plan Credits)", "status": "selected", "detail": x_info.get("detail") or "Ready"}],
            )
        steps.append({
            "stage": 1,
            "name": "Codex Native CLI (Plan Credits)",
            "status": "failed",
            "detail": x_info.get("detail") or "codex CLI not installed or not signed in",
        })

    if is_native_plan_family and pol["on_native_unavailable"] == "block_api_fallback":
        steps.append({
            "stage": 2,
            "name": "OpenRouter Exact Model (API)",
            "status": "blocked",
            "detail": "Blocked by policy ($0 API fallback guard active).",
        })
        reason = (
            f"Native CLI for '{req}' is unavailable ({steps[0]['detail']}), "
            "and your Routing Policy blocks falling back to paid OpenRouter API credits."
        )
        return _finish(req, exact_or or req, "blocked", "blocked", "Blocked", 1, blocked=True, reason=reason, steps=steps)

    if exact_or:
        or_ok, or_detail = _openrouter_health(ccr, exact_or)
        if or_ok:
            need_confirm = bool(is_native_plan_family and pol["on_native_unavailable"] == "confirm_openrouter")
            warn_msg = ""
            if is_native_plan_family:
                warn_msg = (
                    f"Native plan CLI unavailable ({steps[0]['detail']}). "
                    f"Running {exact_or} via CCR will use paid OpenRouter API credits."
                )
            steps.append({
                "stage": 2 if is_native_plan_family else 1,
                "name": "OpenRouter via CCR (Paid API)",
                "status": "selected",
                "detail": f"{exact_or} ({or_detail})",
            })
            return _finish(
                req, exact_or, "openrouter_ccr", "openrouter_api", "OpenRouter API",
                fallback_level=1 if is_native_plan_family else 0,
                requires_confirmation=need_confirm,
                warning=warn_msg,
                steps=steps,
            )
        steps.append({
            "stage": 2 if is_native_plan_family else 1,
            "name": "OpenRouter Exact Model (API)",
            "status": "failed",
            "detail": or_detail,
        })
    else:
        steps.append({
            "stage": 2,
            "name": "OpenRouter Exact Model (API)",
            "status": "failed",
            "detail": f"No OpenRouter route mapped for '{req}'",
        })

    fail_action = pol["on_openrouter_failure"]
    if fail_action == "fail_stop":
        steps.append({"stage": 3, "name": "Closest Working Fallback", "status": "blocked", "detail": "Disabled by policy (fail_stop)."})
        return _finish(
            req, exact_or or req, "blocked", "blocked", "Blocked", 2,
            blocked=True,
            reason=f"Requested model '{req}' unavailable ({steps[-2]['detail']}) and fallback is set to Fail & Stop.",
            steps=steps,
        )

    candidates = list(pol["closest_model_order"])
    if fail_action == "fallback_local":
        candidates = (
            [c for c in candidates if str(c).lower().startswith(("basalt/", "vllm/"))]
            + ["basalt/qwen4-35b-a3b", "vLLM/qwen4-35b-a3b"]
        )
    else:
        for p in (ccr or {}).get("providers") or []:
            if str(p.get("name") or "").strip().lower() == "openrouter" and p.get("has_key"):
                for m in p.get("models") or []:
                    cand_route = m if str(m).startswith("OpenRouter/") else f"OpenRouter/{m}"
                    if cand_route not in candidates:
                        candidates.append(cand_route)

    picked_route = None
    picked_transport = None
    picked_billing = None
    picked_label = None
    picked_detail = ""
    for cand in candidates:
        if cand.startswith("OpenRouter/"):
            if fail_action == "fallback_local":
                continue
            ok_c, det_c = _openrouter_health(ccr, cand)
            if ok_c:
                picked_route = cand
                picked_transport = "openrouter_ccr"
                picked_billing = "openrouter_api"
                picked_label = "OpenRouter API"
                picked_detail = det_c
                break
        elif cand.lower().startswith(("basalt/", "vllm/")):
            ok_c, det_c = _local_health(cand, loc)
            if ok_c:
                picked_route = cand
                picked_transport = "local_http"
                picked_billing = "local"
                picked_label = "Local Basalt ($0)" if cand.lower().startswith("basalt/") else "Local · $0"
                picked_detail = det_c
                break

    if picked_route:
        need_confirm = bool(
            picked_billing == "openrouter_api"
            and pol["on_native_unavailable"] == "confirm_openrouter"
            and (is_native_plan_family or exact_or)
        )
        warn_msg = (
            f"Requested {req} ({exact_or or 'native'}) could not be routed directly "
            f"({steps[-1]['detail']}). Closest working model: {picked_route} ({picked_label})."
        )
        steps.append({
            "stage": 3,
            "name": "Closest Working Fallback",
            "status": "selected",
            "detail": f"{picked_route} ({picked_detail})",
        })
        return _finish(
            picked_route, picked_route, picked_transport, picked_billing, picked_label, 2,
            requires_confirmation=need_confirm,
            warning=warn_msg,
            steps=steps,
        )

    steps.append({"stage": 3, "name": "Closest Working Fallback", "status": "blocked", "detail": "No working OpenRouter or local fallback model found."})
    return _finish(
        req, exact_or or req, "blocked", "blocked", "Blocked", 2,
        blocked=True,
        reason=f"Cannot run '{req}': {steps[-2]['detail']}, and no fallback OpenRouter or local GPU endpoint is available.",
        steps=steps,
    )


def _validate_ccr_api_key_helper(raw, expected_bin_dir):
    """Validate that *raw* names a real CCR apiKeyHelper inside *expected_bin_dir*."""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].strip()
    if not s or any(ch in s for ch in '&|;<>`$()%!\r\n"\''):
        return None
    cand = pathlib.Path(s)
    if not cand.is_absolute():
        return None
    want_bin = pathlib.Path(expected_bin_dir)
    if os.path.normcase(str(cand.parent)) != os.path.normcase(str(want_bin)):
        return None
    if not cand.name.lower().startswith("ccr-claude-code-api-key"):
        return None
    try:
        if not cand.is_file():
            return None
        real_parent = os.path.normcase(str(cand.resolve().parent))
        real_bin = os.path.normcase(str(want_bin.resolve()))
        if real_parent != real_bin:
            return None
    except OSError:
        return None
    return f'"{cand}"'


def _resolve_ccr_api_key_helper(wrapper_path):
    """Resolve and validate the local CCR apiKeyHelper for a CCR wrapper binary."""
    if not wrapper_path:
        return None
    wp = pathlib.Path(str(wrapper_path).strip())
    prefix = "ccr-claude-code-wrapper-"
    if not wp.name.lower().startswith(prefix):
        return None
    rest = wp.name[len(prefix):]
    if not rest:
        return None
    bin_dir = wp.parent
    ccr_root = bin_dir.parent
    profile = pathlib.Path(rest).stem
    if profile and ".." not in profile and "/" not in profile and "\\" not in profile:
        settings_file = ccr_root / "profiles" / profile / "claude" / "settings.json"
        try:
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("apiKeyHelper"):
                valid = _validate_ccr_api_key_helper(data["apiKeyHelper"], bin_dir)
                if valid:
                    return valid
        except (OSError, ValueError):
            pass
    sibling = bin_dir / f"ccr-claude-code-api-key-{rest}"
    return _validate_ccr_api_key_helper(str(sibling), bin_dir)


def build_ccr_settings_override(resolved_model, env=None, cwd=None, *, isolated=False, policy_path=None, wrapper_path=None):
    """Write a temp settings JSON file with CCR model env vars plus Gate 0 PreToolUse hook.

    When ``isolated=True`` (used by ``_run_ccr_turn``), builds a minimal isolated
    Gate 0 settings file without merging ambient ``~/.claude/settings.json`` or
    ``<cwd>/.claude/settings.local.json`` allow rules, preserving only CCR's
    validated local ``apiKeyHelper`` when available.
    """
    env_map = {
        "ANTHROPIC_MODEL": resolved_model,
        "CCR_CLAUDE_CODE_MODEL": resolved_model,
        "CODEXL_CLAUDE_CODE_MODEL": resolved_model,
    }
    if isinstance(env, dict):
        env.update(env_map)
    try:
        if isolated:
            api_key_helper = _resolve_ccr_api_key_helper(wrapper_path)
            return _permissions.write_isolated_gate0_settings(
                base_env=env_map, cwd=cwd, policy_path=policy_path, api_key_helper=api_key_helper
            )
        return _permissions.write_temp_permissions_settings(
            base_env=env_map, cwd=cwd, include_gate0_hook=True
        )
    except OSError:
        return None


def _run_ccr_turn(
    resolved_model,
    prompt,
    cwd,
    effort,
    permission_mode,
    timeout,
    env,
    session_id=None,
    new_session=False,
    ephemeral=False,
    on_event=None,
    stop_event=None,
    allowed_tools=_UNSET,
):
    wrapper = _find_ccr_wrapper()
    if not wrapper:
        if on_event is not None or stop_event is not None:
            return (False, "", "CCR wrapper not found", None), "CCR wrapper not found"
        return None, "CCR wrapper not found"

    streaming = on_event is not None or stop_event is not None
    mode = _permissions.normalize_claude_cli_permission_mode(permission_mode)
    sub_timeout = None if (timeout is None or timeout <= 0) else timeout
    env = dict(env)
    env["CCR_REMOTE_SYNC_ENABLED"] = "0"
    env["CCR_REMOTE_SYNC_INJECT_STDIN"] = "0"
    env["CODEXL_REMOTE_SYNC_ENABLED"] = "0"
    env["CODEXL_REMOTE_SYNC_INJECT_STDIN"] = "0"
    env["CCR_BOT_GATEWAY_ENABLED"] = "false"
    env["CODEXL_BOT_GATEWAY_ENABLED"] = "false"
    gate0_policy_path = None
    override_path = None
    try:
        if not str(env.get("WOLFEDEN_PROJECT_ID") or "").strip() and cwd:
            try:
                gate0_policy_path = _permissions.write_gate0_fallback_policy(cwd)
                env["WOLFEPACK_GATE0_POLICY_PATH"] = gate0_policy_path
            except OSError:
                gate0_policy_path = None
        override_path = build_ccr_settings_override(
            resolved_model, env, cwd=cwd, isolated=True, policy_path=gate0_policy_path, wrapper_path=wrapper
        )
        cli_args = [
            "--model",
            resolved_model,
            "-p",
            "--permission-mode",
            mode,
            "--output-format",
            "stream-json" if streaming else "json",
            "--setting-sources",
            "project",
        ]
        if override_path:
            cli_args += ["--settings", override_path]
        for extra_dir in _permissions.get_effective_additional_dirs(cwd=cwd):
            cli_args += ["--add-dir", extra_dir]
        if streaming:
            cli_args.append("--verbose")
        if is_valid_uuid(session_id):
            cli_args += ["--session-id" if new_session else "--resume", session_id.strip()]
        elif ephemeral:
            cli_args.append("--no-session-persistence")
        if effort:
            cli_args += ["--effort", effort]
        eff_tools = _PROVIDER_ALLOWED_TOOLS if allowed_tools is _UNSET else allowed_tools
        if mode != "plan" and eff_tools:
            cli_args += ["--allowedTools", ",".join(eff_tools)]

        if os.name == "nt" and str(wrapper).lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/d", "/c", str(wrapper)] + cli_args
        else:
            cmd = [str(wrapper)] + cli_args
        if streaming:
            return _run_streaming_subprocess(cmd, cwd, env, sub_timeout, input_text=prompt, on_event=on_event, stop_event=stop_event), None
        return _run_subprocess(cmd, cwd, env, sub_timeout, input_text=prompt), None
    finally:
        for _tmp_path in (override_path, gate0_policy_path):
            if _tmp_path:
                try:
                    os.unlink(_tmp_path)
                except OSError:
                    pass


def _try_antigravity_sdk(model, prompt, cwd, timeout):
    try:
        import asyncio
        import google.antigravity as antigravity
    except (ImportError, ModuleNotFoundError):
        return None

    async def _invoke():
        for fn_name in ("run_prompt", "generate", "prompt", "ask"):
            fn = getattr(antigravity, fn_name, None)
            if callable(fn):
                res = fn(prompt=prompt, model=model, cwd=str(cwd) if cwd is not None else None)
                if hasattr(res, "__await__"):
                    return await asyncio.wait_for(res, timeout=timeout)
                return res
        client_cls = getattr(antigravity, "Client", None) or getattr(antigravity, "AntigravityClient", None)
        if callable(client_cls):
            client = client_cls()
            for method_name in ("run_prompt", "generate", "prompt"):
                method = getattr(client, method_name, None)
                if callable(method):
                    res = method(prompt=prompt, model=model, cwd=str(cwd) if cwd is not None else None)
                    if hasattr(res, "__await__"):
                        return await asyncio.wait_for(res, timeout=timeout)
                    return res
        raise NotImplementedError("google.antigravity SDK exposes no compatible entrypoint")

    try:
        out = asyncio.run(_invoke())
    except NotImplementedError:
        return None
    except Exception as exc:
        return False, "", f"Antigravity SDK error: {exc}"

    if isinstance(out, dict):
        text = _extract_text_from_json_obj(out) or str(out.get("output") or "")
        return True, text, None
    return True, str(out or ""), None


# ---------------------------------------------------------------------------
# Gate 0.2 — Credential-less Pup / worker / reviewer sandbox.
#
# Owner (human) tokens must never reach ANY child subprocess, and a Pup (or any
# worker/reviewer role) must never see the operator's host credentials, cloud
# keys, git identity, or real home directory. These helpers scrub the ambient
# environment and point a child process at an isolated, per-run temp home.
# ---------------------------------------------------------------------------

# Tokens that authenticate the human owner / LAN control plane. Stripped from
# EVERY child subprocess env regardless of role.
HUMAN_ONLY_ENV_KEYS = frozenset({
    "WOLFEDEN_HUMAN_TOKEN",
    "WOLFEDEN_HUMAN_SESSION_TOKEN",
    "WOLFEDEN_LAN_TOKEN",
    "WOLFEPACK_LAN_TOKEN",
    "WOLFEDEN_PROXY_TOKEN",
    "WOLFEDEN_PROXY_CTL_URL",
})

# Host credentials scrubbed from a Pup/worker/reviewer env (exact-name match).
# Includes every human-only key. Provider API keys the active provider needs
# are re-allowed by scrub_pup_env() via its allow_* flags, so listing them here
# is safe: only the running provider's own key survives.
PUP_SCRUB_ENV_EXACT = frozenset(HUMAN_ONLY_ENV_KEYS | {
    "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "GH_ENTERPRISE_TOKEN",
    "GITLAB_TOKEN", "BITBUCKET_TOKEN",
    "NPM_TOKEN", "PYPI_TOKEN", "TWINE_PASSWORD", "DOCKER_PASSWORD", "DOCKER_TOKEN",
    "DO_TOKEN", "DIGITALOCEAN_ACCESS_TOKEN", "DIGITALOCEAN_TOKEN", "DOCTL_ACCESS_TOKEN",
    "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY", "FLY_API_TOKEN", "VERCEL_TOKEN",
    "NETLIFY_AUTH_TOKEN", "HEROKU_API_KEY", "RENDER_API_KEY", "RAILWAY_TOKEN",
    "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY", "DATABASE_URL", "POSTGRES_PASSWORD",
    "PGPASSWORD", "REDIS_PASSWORD", "REDIS_URL", "MONGO_URI", "MONGODB_URI",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENROUTER_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AZURE_OPENAI_API_KEY", "GROQ_API_KEY",
    "XAI_API_KEY", "DEEPSEEK_API_KEY",
    "SLACK_TOKEN", "SLACK_BOT_TOKEN", "DISCORD_TOKEN", "TELEGRAM_BOT_TOKEN",
    "TWILIO_AUTH_TOKEN", "SENDGRID_API_KEY", "RESEND_API_KEY", "SENTRY_AUTH_TOKEN",
    "DATADOG_API_KEY", "POSTHOG_API_KEY",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_CREDENTIALS",
    "NETRC", "GOOGLE_APPLICATION_CREDENTIALS",
    "KUBECONFIG", "DOCKER_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
    "NPM_CONFIG_TOKEN",
})

# Credential families scrubbed by prefix (covers vendor-specific key names).
PUP_SCRUB_ENV_PREFIXES = (
    "AWS_", "AZURE_", "GCP_", "DIGITALOCEAN_", "DOCTL_", "BUNNY_", "STRIPE_",
    "TRELLO_", "TWILIO_", "SENDGRID_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_",
)

# Roles that run credential-less inside an isolated temp home.
# Empty role fails closed into the Pup sandbox (parity with Go runner.IsPupSandboxRole).
PUP_SANDBOX_ROLES = frozenset({"", "pup", "worker", "reviewer"})


def is_pup_sandbox_role(role):
    """True when *role* names a credential-less sandbox tier (empty/pup/worker/reviewer)."""
    return str(role or "").strip().lower() in PUP_SANDBOX_ROLES


def strip_human_only_env(env):
    """Return a copy of *env* with every human/owner/LAN token removed.

    Never mutates the input. Applied to EVERY child subprocess env so owner
    credentials can never leak into a spawned agent.
    """
    out = {}
    for k, v in (env or {}).items():
        if str(k).upper() in HUMAN_ONLY_ENV_KEYS:
            continue
        out[k] = v
    return out


def create_pup_sandbox_home(run_id=None):
    """Create an isolated per-run temp home for a credential-less Pup.

    Returns the root ``pathlib.Path``. Permissions are best-effort 0700 (ignored
    on Windows / restricted filesystems). Callers MUST pair this with
    :func:`cleanup_pup_sandbox_home` in a ``finally`` block.
    """
    prefix = "wolfeden-pup-sandbox-"
    if run_id:
        prefix += f"{run_id}-"
    root = tempfile.mkdtemp(prefix=prefix)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass  # Windows / restricted fs: best-effort only
    for sub in ("appdata", "localappdata", "xdg-config", ".claude"):
        sub_path = os.path.join(root, sub)
        try:
            os.makedirs(sub_path, exist_ok=True)
            os.chmod(sub_path, 0o700)
        except OSError:
            pass
    # An empty global gitconfig so the child inherits no git identity or
    # credential helper, and cannot prompt on the terminal.
    try:
        with open(os.path.join(root, ".gitconfig"), "w", encoding="utf-8"):
            pass
    except OSError:
        pass
    # Minimal credential-less onboarding state so Claude CLI skips interactive
    # /login onboarding prompts inside the isolated sandbox home.
    try:
        with open(os.path.join(root, ".claude.json"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write('{"hasCompletedOnboarding":true}\n')
    except OSError:
        pass
    return pathlib.Path(root)


def cleanup_pup_sandbox_home(sandbox_home):
    """Best-effort removal of a home created by :func:`create_pup_sandbox_home`.

    Safe to call with ``None`` or an already-removed path.
    """
    if not sandbox_home:
        return
    shutil.rmtree(str(sandbox_home), ignore_errors=True)


def _is_loopback_anthropic_base_url(env):
    """Return True when *env* sets ANTHROPIC_BASE_URL to a loopback HTTP(S) URL.

    If duplicate case-variant ANTHROPIC_BASE_URL keys exist, every value must
    be a valid loopback URL (fail-closed against first-wins vs last-wins drift).
    """
    found = False
    for k, v in (env or {}).items():
        if str(k).upper() != "ANTHROPIC_BASE_URL":
            continue
        found = True
        base_url = str(v or "").strip()
        if not base_url:
            return False
        try:
            parsed = urllib.parse.urlparse(base_url)
        except ValueError:
            return False
        if parsed.scheme.lower() not in ("http", "https") or parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return False
    return found


def ensure_gate0_host_paths_before_sandbox(env):
    """Preserve real host WOLFEPACK_PROJECTS_DIR & H8 audit log before sandboxing HOME."""
    out = dict(env or {})
    keys_upper = {str(k).upper(): str(v or "").strip() for k, v in out.items()}
    host_home = pathlib.Path.home()
    if not keys_upper.get("WOLFEPACK_PROJECTS_DIR"):
        out["WOLFEPACK_PROJECTS_DIR"] = str(host_home / ".wolfepack" / "projects")
    if not keys_upper.get("WOLFEDEN_GATE0_AUDIT_LOG") and not keys_upper.get("WOLFEPACK_GATE0_AUDIT_LOG"):
        out["WOLFEDEN_GATE0_AUDIT_LOG"] = str(host_home / ".wolfepack" / "gate0-tool-audit.jsonl")
    return out


def scrub_pup_env(
    env,
    *,
    sandbox_home=None,
    allow_anthropic_auth=False,
    allow_local_ccr_auth_token=False,
    allow_openrouter_key=False,
    allow_openai_key=False,
    allow_gemini_key=False,
):
    """Return a copy of *env* with host credentials scrubbed for a Pup.

    Never mutates the input. Human/owner tokens are always dropped. Vendor and
    cloud credentials are dropped unless re-allowed for the active provider via
    the ``allow_*`` flags. When *sandbox_home* is given, the child's home /
    config / git-identity keys are repointed at the isolated temp home and
    terminal git prompts are disabled.
    """
    allowed_upper = set()
    if allow_anthropic_auth:
        allowed_upper.add("ANTHROPIC_API_KEY")
        allowed_upper.add("ANTHROPIC_AUTH_TOKEN")
    if allow_openrouter_key:
        allowed_upper.add("OPENROUTER_API_KEY")
    if allow_openai_key:
        allowed_upper.add("OPENAI_API_KEY")
    if allow_gemini_key:
        allowed_upper.add("GEMINI_API_KEY")
        allowed_upper.add("GOOGLE_API_KEY")
    keep_local_ccr_token = bool(allow_local_ccr_auth_token) and _is_loopback_anthropic_base_url(env)

    sandboxed = sandbox_home is not None
    home_keys_upper = {
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
        "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT",
    }

    out = {}
    for k, v in (env or {}).items():
        ku = str(k).upper()
        # Human/owner tokens are never allowed for a Pup.
        if ku in HUMAN_ONLY_ENV_KEYS:
            continue
        if ku == "ANTHROPIC_AUTH_TOKEN" and ku not in allowed_upper:
            val_s = str(v or "").strip()
            if keep_local_ccr_token and val_s and not val_s.lower().startswith("sk-ant-"):
                out[k] = v
            continue
        # Credentials scrubbed unless explicitly re-allowed for this provider.
        if ku not in allowed_upper and (
            ku in PUP_SCRUB_ENV_EXACT
            or any(ku.startswith(p) for p in PUP_SCRUB_ENV_PREFIXES)
        ):
            continue
        # Home / config / git-identity keys are replaced below when sandboxed.
        if sandboxed and ku in home_keys_upper:
            continue
        out[k] = v

    if sandboxed:
        sb = pathlib.Path(sandbox_home)
        sb_str = str(sb)
        out["HOME"] = sb_str
        out["USERPROFILE"] = sb_str
        out["APPDATA"] = str(sb / "appdata")
        out["LOCALAPPDATA"] = str(sb / "localappdata")
        out["XDG_CONFIG_HOME"] = str(sb / "xdg-config")
        out["GIT_CONFIG_GLOBAL"] = str(sb / ".gitconfig")
        out["GIT_TERMINAL_PROMPT"] = "0"
        if sb.drive:
            out["HOMEDRIVE"] = sb.drive
            out["HOMEPATH"] = sb_str[len(sb.drive):] or os.sep

    return out


def _is_basalt_model(model):
    """Return True when ``model`` targets the local Basalt runtime."""
    low = str(model or "").strip().lower()
    return low == "local-basalt" or low == "qwen4-35b-a3b-nvfp4" or low.startswith("basalt/")


# --- Node-agnostic compute selector grammar (wp-pi2.2) -------------------------
#
# ``--model`` selectors that route onto a local engine or a $0 ``lan_compute``
# node, mirroring Go ``ParseComputeModelSelector`` in
# ``packages/howl/internal/runner/lan_spillover.go``:
#
#   lan | lan-pool          best healthy $0 lan_compute node (least loaded)
#   node:<node_id>          pin one registered, enabled lan_compute node
#   node:<node_id>/<model>  pin one node + the explicit served model id
#   local | local-primary   highest-priority local engine; its own local->lan
#                           spillover still applies when caps bind
#   lan-m4 | lan-m4/<model> deprecated compat alias; resolves like ``lan`` but
#                           prefers the historical ``m4-pro-48g`` node
#
# The grammar is pure routing: it never bypasses the SSRF guard, the
# P0/security/auth/billing/migration workload block, the per-node slot cap, the
# health probe, the circuit breaker, or ``RENTED_GPU_SPEND_LOCKED``.

#: Selector kinds returned by :func:`parse_compute_model_selector`.
SELECTOR_KIND_LAN = "lan"
SELECTOR_KIND_LOCAL = "local"
SELECTOR_KIND_LAN_M4 = "lan_m4"
SELECTOR_KIND_NODE = "node"
SELECTOR_KIND_INVALID = "invalid"

LAN_POOL_ALIASES = frozenset({"lan", "lan-pool"})
LAN_LOCAL_ALIASES = frozenset({"local", "local-primary"})
LAN_M4_COMPAT_ALIAS = "lan-m4"
#: Deprecated ``lan-m4`` resolves here first when that node is registered+enabled.
LAN_M4_COMPAT_NODE_ID = "m4-pro-48g"
NODE_SELECTOR_PREFIX = "node:"

_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# Strict safe model-id characters: no whitespace, no control characters, no
# shell/URL metacharacters. A leading alnum keeps "qwen3-coder" / "llama-3.1-8b".
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")


def _selector_error(raw, error):
    return {"kind": SELECTOR_KIND_INVALID, "node_id": "", "model": "", "raw": raw, "error": error}


def parse_compute_model_selector(model):
    """Parse a node-agnostic compute model selector (wp-pi2.2). Never raises.

    Returns ``{kind, node_id, model, raw, error}``:

    * ``kind`` — ``lan`` / ``local`` / ``lan_m4`` / ``node`` / ``invalid``.
    * ``node_id`` — the pinned node id (``node:``) or the compat preference
      (``lan-m4`` -> ``m4-pro-48g``); ``""`` for pool/local selectors.
    * ``model`` — the explicit served-model id from ``<selector>/<model>``;
      ``""`` when absent.
    * ``error`` — non-empty only when ``kind == "invalid"``.
    """
    raw = str(model or "")
    stripped = raw.strip()
    if not stripped:
        return _selector_error(raw, "empty model selector")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return _selector_error(raw, "model selector must not contain whitespace or control characters")
    low = stripped.lower()
    if low in LAN_LOCAL_ALIASES:
        return {"kind": SELECTOR_KIND_LOCAL, "node_id": "", "model": "", "raw": raw, "error": ""}
    if low in LAN_POOL_ALIASES:
        return {"kind": SELECTOR_KIND_LAN, "node_id": "", "model": "", "raw": raw, "error": ""}
    if low == LAN_M4_COMPAT_ALIAS or low.startswith(LAN_M4_COMPAT_ALIAS + "/"):
        _head, sep, tail = stripped.partition("/")
        explicit = tail.strip() if sep else ""
        if sep and not _SAFE_MODEL_ID_RE.match(explicit):
            return _selector_error(raw, "unsafe model id in lan-m4/<model> selector")
        return {
            "kind": SELECTOR_KIND_LAN_M4,
            "node_id": LAN_M4_COMPAT_NODE_ID,
            "model": explicit,
            "raw": raw,
            "error": "",
        }
    if low.startswith(NODE_SELECTOR_PREFIX):
        rest = stripped[len(NODE_SELECTOR_PREFIX):]
        node_part, sep, model_part = rest.partition("/")
        node_id = node_part.strip().lower()
        if not node_id or not _NODE_ID_RE.match(node_id):
            return _selector_error(raw, "invalid node id in node:<node_id>[/model] selector")
        explicit = model_part.strip() if sep else ""
        if sep and not _SAFE_MODEL_ID_RE.match(explicit):
            return _selector_error(raw, "unsafe model id in node:<node_id>/<model> selector")
        return {"kind": SELECTOR_KIND_NODE, "node_id": node_id, "model": explicit, "raw": raw, "error": ""}
    return _selector_error(raw, "unknown model selector")


def is_lan_compute_model(model):
    """True when ``model`` routes onto a $0 ``lan_compute`` node (wp-pi2.2).

    Covers ``lan``, ``lan-pool``, ``node:<id>``, ``node:<id>/<model>`` and the
    deprecated ``lan-m4`` / ``lan-m4/<model>`` compat alias. ``local`` /
    ``local-primary`` are compute selectors too, but they may run on a local
    engine, so they are NOT ``lan_compute`` (use :func:`is_compute_model_selector`
    for the whole grammar).
    """
    kind = parse_compute_model_selector(model).get("kind")
    return kind in (SELECTOR_KIND_LAN, SELECTOR_KIND_LAN_M4, SELECTOR_KIND_NODE)


def is_lan_m4_model(model):
    """Deprecated compat alias for :func:`is_lan_compute_model` (wp-1j5.x callers)."""
    return is_lan_compute_model(model)


def is_compute_model_selector(model):
    """True for ANY well-formed compute selector, ``local``/``local-primary`` included."""
    return parse_compute_model_selector(model).get("kind") != SELECTOR_KIND_INVALID


def local_primary_model():
    """Highest-priority local engine for the ``local`` / ``local-primary`` selector.

    Performance mode runs vLLM; otherwise Basalt is the primary local engine.
    A local engine that is down/capped still falls back through the normal
    local->lan spillover chain (:func:`lan_spillover_launch`).
    """
    try:
        import basalt_slots

        mode, _explicit = basalt_slots.read_active_engine_mode()
        if mode == basalt_slots.ENGINE_MODE_PERFORMANCE:
            return "local-vllm"
    except Exception:  # noqa: BLE001 - a config read failure must not break a launch
        pass
    return "local-basalt"


def resolve_lan_compute_spillover(
    *,
    role="",
    label="",
    priority="",
    workload_class="",
    active_lan_slots=0,
    registry_path=None,
    probe_fn=None,
    probe_timeout_s=2.0,
    environ=None,
    require_health_probe=True,
    pin_node_id="",
    prefer_node_id="",
    explicit_model="",
    models_fn=None,
):
    """Select an eligible $0 ``lan_compute`` node or return a Helium fallback reason.

    wp-pi2.2 adds node-agnostic pinning (``pin_node_id`` — strict ``node:<id>``;
    ``prefer_node_id`` — the soft ``lan-m4`` compat preference), an explicit
    served ``model``, and ``models_fn`` for dynamic ``/v1/models`` discovery
    (``None`` disables discovery entirely).
    """
    import remote_basalt_adapter

    return remote_basalt_adapter.select_lan_compute_spillover_target(
        role=role,
        label=label,
        priority=priority,
        workload_class=workload_class,
        active_lan_slots=active_lan_slots,
        registry_path=registry_path,
        probe_fn=probe_fn,
        probe_timeout_s=probe_timeout_s,
        environ=environ,
        require_health_probe=require_health_probe,
        pin_node_id=pin_node_id,
        prefer_node_id=prefer_node_id,
        explicit_model=explicit_model,
        models_fn=models_fn,
    )


def _extract_basalt_alias(model):
    """Extract the model alias to send to Basalt's local endpoint."""
    raw = str(model or "").strip()
    low = raw.lower()
    if low == "local-basalt":
        return _BASALT_STATIC_DEFAULT_MODELS[0]
    if low.startswith("basalt/"):
        return raw[7:].strip()
    return raw


def _run_basalt_http_messages(base_url, alias, prompt, timeout, system_prompt=None):
    """POST directly to Basalt's Anthropic-compatible ``/v1/messages`` endpoint."""
    url = f"{_normalize_basalt_base_url(base_url)}/v1/messages"
    payload = {
        "model": alias,
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": prompt}],
    }
    if isinstance(system_prompt, str) and system_prompt.strip():
        payload["system"] = system_prompt.strip()
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": "basalt-local",
        },
    )
    urlopen_kwargs = {}
    if timeout is not None and timeout > 0:
        urlopen_kwargs["timeout"] = timeout
    try:
        with urllib.request.urlopen(req, **urlopen_kwargs) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace")
            if status < 200 or status >= 300:
                return False, "", f"HTTP {status}: {body[:300].strip()}", None
            parsed = json.loads(body) if body.strip() else {}
            text = ""
            if isinstance(parsed, dict) and isinstance(parsed.get("content"), list):
                parts = [
                    block.get("text")
                    for block in parsed["content"]
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ]
                text = "".join(parts)
            if not text and isinstance(parsed, dict):
                text = _extract_text_from_json_obj(parsed) or ""
            return True, text, None, None
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            err_body = ""
        detail = f"HTTP {exc.code}" + (f": {err_body[:300]}" if err_body else "")
        return False, "", detail, None
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        return False, "", str(exc), None


def _run_basalt_turn(
    model,
    prompt,
    cwd,
    effort,
    mode,
    sub_timeout,
    env,
    session_id=None,
    new_session=False,
    ephemeral=False,
    on_event=None,
    stop_event=None,
    eff_tools=_PROVIDER_ALLOWED_TOOLS,
):
    """Run a turn directly against local Basalt, refusing any cloud CCR fallback."""
    base_url = get_basalt_base_url()
    requested_alias = _extract_basalt_alias(model)
    info = discover_basalt_models_info(force=False, base_url=base_url)
    if not info.get("online"):
        return (
            False,
            "",
            f"Local Basalt server at {base_url} is offline/unreachable ({info.get('error')}); refusing to fall back to cloud CCR/API for '{model}'.",
            None,
            "local_basalt",
        )

    available = info.get("models") or []
    target_alias = requested_alias
    if available:
        if requested_alias in available:
            target_alias = requested_alias
        else:
            ci_match = next((m for m in available if m.lower() == requested_alias.lower()), None)
            if ci_match is not None:
                target_alias = ci_match
            elif str(model or "").strip().lower() == "local-basalt":
                target_alias = available[0]
            else:
                return (
                    False,
                    "",
                    f"Model '{requested_alias}' is not served by Local Basalt at {base_url} (available: {', '.join(available)}); refusing to fall back to cloud CCR/API.",
                    None,
                    "local_basalt",
                )

    claude_exe = _find_claude_bin()
    if claude_exe:
        streaming = on_event is not None or stop_event is not None
        cli_mode = _permissions.normalize_claude_cli_permission_mode(mode)
        basalt_env = dict(env)
        basalt_env["ANTHROPIC_BASE_URL"] = base_url
        basalt_env["ANTHROPIC_AUTH_TOKEN"] = "basalt-local"
        basalt_env["ANTHROPIC_API_KEY"] = "basalt-local"
        basalt_env["ANTHROPIC_MODEL"] = target_alias
        basalt_env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = target_alias
        basalt_env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = target_alias
        basalt_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = target_alias
        basalt_env.pop("CCR_CLAUDE_CODE_MODEL", None)
        basalt_env.pop("CODEXL_CLAUDE_CODE_MODEL", None)
        gate0_policy_path = None
        gate0_settings_path = None
        try:
            if not str(basalt_env.get("WOLFEDEN_PROJECT_ID") or "").strip() and cwd:
                gate0_policy_path = _permissions.write_gate0_fallback_policy(cwd)
            gate0_settings_path = _permissions.write_isolated_gate0_settings(
                cwd=cwd, policy_path=gate0_policy_path
            )
            cmd = [
                claude_exe,
                "-p",
                "--permission-mode",
                cli_mode,
                "--output-format",
                "stream-json" if streaming else "json",
                "--model",
                target_alias,
                "--settings",
                gate0_settings_path,
                "--setting-sources",
                "project",
            ]
            for extra_dir in _permissions.get_effective_additional_dirs(cwd=cwd):
                cmd += ["--add-dir", extra_dir]
            if streaming:
                cmd.append("--verbose")
            if is_valid_uuid(session_id):
                cmd += ["--session-id" if new_session else "--resume", session_id.strip()]
            elif ephemeral:
                cmd.append("--no-session-persistence")
            if effort:
                cmd += ["--effort", effort]
            if cli_mode != "plan" and eff_tools:
                cmd += ["--allowedTools", ",".join(eff_tools)]
            if streaming:
                ok, text, err, sid = _run_streaming_subprocess(
                    cmd, cwd, basalt_env, sub_timeout, input_text=prompt, on_event=on_event, stop_event=stop_event
                )
            else:
                proc = _run_subprocess(cmd, cwd, basalt_env, sub_timeout, input_text=prompt)
                ok, text, err, sid = _parse_json_cli_output(proc.stdout, proc.stderr, proc.returncode)
            return ok, text, err, sid, "local_basalt"
        finally:
            for _tmp_path in (gate0_settings_path, gate0_policy_path):
                if _tmp_path:
                    try:
                        os.unlink(_tmp_path)
                    except OSError:
                        pass

    ok, text, err, sid = _run_basalt_http_messages(base_url, target_alias, prompt, sub_timeout)
    return ok, text, err, sid, "local_basalt_http"


def run_provider_prompt(
    model,
    prompt,
    cwd,
    effort="",
    permission_mode="acceptEdits",
    timeout=180,
    session_id=None,
    new_session=False,
    ephemeral=False,
    on_event=None,
    stop_event=None,
    allowed_tools=_UNSET,
    extra_env=None,
):
    """Run a single-turn prompt across Claude, Antigravity, Codex, OpenRouter, or local.

    Pass ``timeout=None`` (or ``<= 0``) to disable the subprocess timeout, and
    ``allowed_tools=None`` to omit ``--allowedTools`` so the agent runs with its
    normal capabilities.
    """
    t0 = time.monotonic()
    streaming = on_event is not None or stop_event is not None
    sub_timeout = None if (timeout is None or timeout <= 0) else timeout
    eff_tools = _PROVIDER_ALLOWED_TOOLS if allowed_tools is _UNSET else allowed_tools

    def _result(ok, text="", transport="unavailable", error=None, sid=None):
        return {
            "ok": bool(ok),
            "text": text or "",
            "model": model,
            "transport": transport,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "error": error,
            "session_id": sid,
        }

    def _run_claude_like(cmd, input_text):
        if streaming:
            return _run_streaming_subprocess(
                cmd, cwd, env, sub_timeout, input_text=input_text, on_event=on_event, stop_event=stop_event
            )
        proc = _run_subprocess(cmd, cwd, env, sub_timeout, input_text=input_text)
        return _parse_json_cli_output(proc.stdout, proc.stderr, proc.returncode)

    if not isinstance(prompt, str) or not prompt.strip():
        return _result(False, error="Prompt must be a non-empty string")

    env = dict(os.environ)
    if isinstance(extra_env, dict):
        env.update(extra_env)
    env.pop("CLAUDECODE", None)
    # Gate 0.2: owner/LAN tokens must never reach ANY child subprocess.
    env = strip_human_only_env(env)
    mode = permission_mode or "acceptEdits"
    meta = PROVIDER_MODELS.get(model)

    # Gate 0.2: a Pup/worker/reviewer runs credential-less inside an isolated
    # per-run temp home so it cannot read the operator's real credentials, git
    # identity or cloud keys. Only the active provider's own API key is allowed.
    pup_sandbox_home = None

    try:
        eff_role = str(env.get("WOLFEDEN_TIER") or env.get("WOLFEDEN_ROLE") or "").strip().lower()
        if is_pup_sandbox_role(eff_role):
            prov = provider_for_model(model)
            pup_sandbox_home = create_pup_sandbox_home()
            env = ensure_gate0_host_paths_before_sandbox(env)
            env = scrub_pup_env(
                env,
                sandbox_home=pup_sandbox_home,
                allow_anthropic_auth=prov == "claude",
                allow_local_ccr_auth_token=prov not in ("claude", "codex", "antigravity"),
                allow_openai_key=prov == "codex",
                allow_gemini_key=prov == "antigravity",
            )
        if _is_antigravity_model(model):
            # Sandboxed Pups never run the in-process SDK (it would inherit the
            # host process's unsandboxed environment/credentials); they always
            # execute via the subprocess CLI with the scrubbed `env`.
            sdk_res = (
                _try_antigravity_sdk(model, prompt, cwd, sub_timeout)
                if (not is_valid_uuid(session_id) and pup_sandbox_home is None)
                else None
            )
            if sdk_res is not None:
                ok, text, err = sdk_res
                return _result(ok, text=text, transport="sdk", error=err)

            cli_status = probe_native_cli_status(force=False).get("agy") or {}
            agy_bin = cli_status.get("bin_path") or _find_agy_bin()
            if agy_bin and cli_status.get("authenticated"):
                agy_model = resolve_agy_model(model, effort=effort)
                agy_mode = "plan" if mode == "plan" else ("auto" if mode in ("bypassPermissions", "dontAsk", "auto") else "accept-edits")
                # wp-4y0.34: deliver the prompt via `--input-format text` on stdin
                # (never `-p <prompt>` on argv, which overflows Windows CreateProcess's
                # 32,767-char limit with `OSError: [WinError 206]`; note bare `-p` is
                # rejected by `agy` because `-p` requires an argument).
                agy_args = [
                    "--model", agy_model, "--mode", agy_mode,
                    "--output-format", "stream-json" if streaming else "json",
                    "--input-format", "text",
                ]
                for extra_dir in _permissions.get_effective_additional_dirs(cwd=cwd):
                    agy_args += ["--add-dir", extra_dir]
                if mode not in ("plan", "manual", "default"):
                    agy_args.append("--dangerously-skip-permissions")
                if is_valid_uuid(session_id) and not new_session:
                    agy_args += ["--conversation", str(session_id).strip()]
                cmd = _wrap_cli_cmd(agy_bin, agy_args)
                if streaming:
                    ok_a, txt_a, err_a, cid_a = _run_streaming_subprocess(
                        cmd, cwd, env, sub_timeout, input_text=prompt, on_event=on_event, stop_event=stop_event
                    )
                    return _result(ok_a, text=txt_a, transport="agy_cli", error=err_a, sid=cid_a)
                proc = _run_subprocess(cmd, cwd, env, sub_timeout, input_text=prompt)
                try:
                    obj = json.loads((proc.stdout or "").strip())
                except ValueError:
                    obj = None
                if isinstance(obj, dict):
                    ok_a = str(obj.get("status") or "").upper() == "SUCCESS"
                    # wp-4y0.33: response is canonical; text / output / message
                    # carry the body on some builds, and an empty payload after
                    # a multi-step turn falls back to the brain transcript.
                    txt_a = _agy_payload_text(obj, ("response", "text", "output", "message")).strip()
                    err_a = str(obj.get("error") or proc.stderr or "").strip() or None
                    cid_a = obj.get("conversation_id")
                    if ok_a and not txt_a and isinstance(cid_a, str) and cid_a.strip():
                        try:
                            txt_a = _agy_transcript_final_text(cid_a.strip())
                        except Exception:
                            txt_a = ""
                    return _result(ok_a, text=txt_a, transport="agy_cli", error=None if ok_a else err_a, sid=cid_a)
                return _result(proc.returncode == 0, text=(proc.stdout or "").strip(), transport="agy_cli", error=(proc.stderr or "").strip() or None)

            resolved = meta["openrouter_model"] if meta else None
            if not resolved:
                return _result(False, error=f"No OpenRouter mapping for {model}")
            out_obj, wrap_err = _run_ccr_turn(
                resolved, prompt, cwd, effort, mode, sub_timeout, env,
                session_id=session_id, new_session=new_session, ephemeral=ephemeral,
                on_event=on_event, stop_event=stop_event, allowed_tools=allowed_tools,
            )
            if wrap_err:
                return _result(False, error=wrap_err)
            if streaming:
                ok, text, err, sid = out_obj
            else:
                ok, text, err, sid = _parse_json_cli_output(out_obj.stdout, out_obj.stderr, out_obj.returncode)
            return _result(ok, text=text, transport="openrouter", error=err, sid=sid)

        if model.startswith("codex-"):
            # wp-4y0.28: native Codex CLI is the ONLY codex path. A codex-*
            # model on a codex_cli route bills ChatGPT Pro plan credits and must
            # NEVER silently fall through to OpenRouter/CCR — not even when the
            # session already carries a UUID (that UUID is the Codex thread_id
            # and feeds `codex exec resume <thread_id>` instead).
            codex_bin = _find_codex_bin()
            if not codex_bin:
                return _result(
                    False,
                    transport="cli",
                    error=(
                        f"codex CLI not found; refusing to bill OpenRouter for {model}. "
                        "Install and sign in to the Codex CLI (npm or Windows Store), then retry."
                    ),
                )
            resume_thread = None if new_session else (
                str(session_id).strip() if is_valid_uuid(session_id) else None
            )
            # codex-cli 0.179.0 (wp-4y0.32): `--full-auto` was REMOVED. Approval
            # is `-s read-only` for plan mode and `--approve-for-me` for the
            # interactive tiers; manual/default get neither. A resume must carry
            # those exec-level flags BEFORE `resume` (`codex exec resume` does
            # not accept --approve-for-me/-s), while --skip-git-repo-check and
            # --json follow the thread id there but lead a fresh run.
            if mode == "plan":
                codex_approval = ["-s", "read-only"]
            elif mode in ("manual", "default"):
                codex_approval = []
            else:
                codex_approval = ["--approve-for-me"]
            codex_model = resolve_codex_model(model)
            codex_effort = resolve_codex_effort(effort)
            codex_model_args = []
            if codex_model:
                codex_model_args.extend(["-m", codex_model])
            if codex_effort:
                codex_model_args.extend(["-c", f"model_reasoning_effort={codex_effort}"])
            # wp-36c.9: the dedicated headless profile, but only when the
            # synced block is visible in the codex config this turn's child
            # process will actually read (CODEX_HOME; a Pup sandbox's own
            # .codex otherwise -- resolve_codex_profile_home mirrors what the
            # scrubbed env hands the child). Without it argv stays byte-identical.
            codex_profile = codex_profile_args(
                codex_home=resolve_codex_profile_home(env, pup_sandbox_home=pup_sandbox_home)
            )
            if resume_thread:
                codex_args = (
                    ["exec"] + codex_profile + codex_approval
                    + ["resume", resume_thread, "--skip-git-repo-check", "--json"]
                    + codex_model_args + ["-"]
                )
            else:
                codex_args = (
                    ["exec"] + codex_profile + ["--skip-git-repo-check", "--json"] + codex_approval
                    + codex_model_args + ["-"]
                )
            cmd = _wrap_cli_cmd(codex_bin, codex_args)
            ok, text, err, sid = _run_claude_like(cmd, prompt)
            return _result(ok, text=text, transport="cli", error=err, sid=sid)

        if model.startswith("claude-"):
            claude_exe = _find_claude_bin()
            if not claude_exe:
                return _result(False, error="claude CLI not found")
            claude_alias_map = {
                "claude-fable": "fable",
                "claude-opus": "opus",
                "claude-sonnet": "sonnet",
                "claude-haiku": "haiku",
            }
            cli_model = claude_alias_map.get(model, model)
            cli_mode = _permissions.normalize_claude_cli_permission_mode(mode)
            gate0_policy_path = None
            gate0_settings_path = None
            try:
                if not str(env.get("WOLFEDEN_PROJECT_ID") or "").strip() and cwd:
                    gate0_policy_path = _permissions.write_gate0_fallback_policy(cwd)
                gate0_settings_path = _permissions.write_isolated_gate0_settings(
                    cwd=cwd, policy_path=gate0_policy_path
                )
                cmd = [
                    claude_exe,
                    "-p",
                    "--permission-mode",
                    cli_mode,
                    "--output-format",
                    "stream-json" if streaming else "json",
                    "--model",
                    cli_model,
                    "--settings",
                    gate0_settings_path,
                    "--setting-sources",
                    "project",
                ]
                for extra_dir in _permissions.get_effective_additional_dirs(cwd=cwd):
                    cmd += ["--add-dir", extra_dir]
                if streaming:
                    cmd.append("--verbose")
                if is_valid_uuid(session_id):
                    cmd += ["--session-id" if new_session else "--resume", session_id.strip()]
                elif ephemeral:
                    cmd.append("--no-session-persistence")
                if effort:
                    cmd += ["--effort", effort]
                if cli_mode != "plan" and eff_tools:
                    cmd += ["--allowedTools", ",".join(eff_tools)]
                ok, text, err, sid = _run_claude_like(cmd, prompt)
                return _result(ok, text=text, transport="native", error=err, sid=sid)
            finally:
                for _tmp_path in (gate0_settings_path, gate0_policy_path):
                    if _tmp_path:
                        try:
                            os.unlink(_tmp_path)
                        except OSError:
                            pass

        if _is_basalt_model(model):
            ok, text, err, sid, transport = _run_basalt_turn(
                model, prompt, cwd, effort, mode, sub_timeout, env,
                session_id=session_id, new_session=new_session, ephemeral=ephemeral,
                on_event=on_event, stop_event=stop_event, eff_tools=eff_tools,
            )
            return _result(ok, text=text, transport=transport, error=err, sid=sid)

        if (
            model in ("qwen4", "deepseek", "glm", "glm-pro", "local-vllm")
            or model.startswith(("OpenRouter/", "vLLM/"))
        ):
            resolved = meta["openrouter_model"] if meta else model
            out_obj, wrap_err = _run_ccr_turn(
                resolved, prompt, cwd, effort, mode, sub_timeout, env,
                session_id=session_id, new_session=new_session, ephemeral=ephemeral,
                on_event=on_event, stop_event=stop_event, allowed_tools=allowed_tools,
            )
            if wrap_err:
                return _result(False, error=wrap_err)
            if streaming:
                ok, text, err, sid = out_obj
            else:
                ok, text, err, sid = _parse_json_cli_output(out_obj.stdout, out_obj.stderr, out_obj.returncode)
            return _result(ok, text=text, transport="ccr", error=err, sid=sid)

        return _result(False, error=f"Unsupported model: {model}")
    except subprocess.TimeoutExpired:
        return _result(False, transport="timeout", error=f"Timed out after {timeout}s")
    except OSError as exc:
        return _result(False, error=str(exc))
    finally:
        cleanup_pup_sandbox_home(pup_sandbox_home)


__all__ = [
    "AGY_MODEL_MAP",
    "CODEX_EFFORT_MAP",
    "CODEX_MODEL_MAP",
    "DEFAULT_CLOUD_FALLBACK_CHAIN",
    "DEFAULT_FAILOVER_POLICY",
    "DEFAULT_PROFILES",
    "DEFAULT_ROUTING_POLICY",
    "HUMAN_ONLY_ENV_KEYS",
    "MODEL_ONBOARDING_REQUIRED_FIELDS",
    "PROFILES_PATH",
    "PROVIDER_MODELS",
    "PUP_SANDBOX_ROLES",
    "PUP_SCRUB_ENV_EXACT",
    "PUP_SCRUB_ENV_PREFIXES",
    "ROUTE_TO_EXECUTION_TRANSPORT",
    "TRANSPORT_ONBOARDING_CONTRACT",
    "VALID_EXHAUSTION_ACTIONS",
    "VALID_FAILOVERS",
    "VALID_NATIVE_UNAVAILABLE_ACTIONS",
    "VALID_OPENROUTER_FAILURE_ACTIONS",
    "build_ccr_settings_override",
    "cleanup_pup_sandbox_home",
    "codex_profile_args",
    "codex_wolfeden_profile_available",
    "create_pup_sandbox_home",
    "delete_profile",
    "detect_providers",
    "discover_basalt_models",
    "discover_basalt_models_info",
    "expected_transports_for_model",
    "first_enabled_pack",
    "get_available_basalt_models",
    "get_basalt_base_url",
    "get_basalt_models_url",
    "get_cloud_fallback_chain",
    "invalidate_basalt_models_cache",
    "invalidate_cli_probe_cache",
    "is_pup_sandbox_role",
    "is_valid_uuid",
    "load_profiles_state",
    "next_failover_pack",
    "probe_native_cli_status",
    "provider_for_model",
    "reorder_profiles",
    "resolve_agy_model",
    "resolve_codex_effort",
    "resolve_codex_model",
    "resolve_codex_profile_home",
    "resolve_execution_route",
    "resolve_failover_model",
    "resolve_safe_api_fallback_model",
    "resolve_seat_codex_effort",
    "run_provider_prompt",
    "sanitize_routing_policy",
    "save_profile",
    "scrub_pup_env",
    "session_pack_id",
    "set_active_profile",
    "set_profile_enabled",
    "strip_human_only_env",
    "update_failover_policy",
    "validate_all_registered_models",
    "validate_model_onboarding",
    "win_no_flash_subprocess_kwargs",
]
