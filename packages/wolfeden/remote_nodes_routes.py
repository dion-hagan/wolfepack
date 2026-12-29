"""HTTP routes for Compute Nodes (hardware-neutral: LAN, local, Ollama, LM Studio, etc.) — wp-pi2.1.

Thin delegation targets for ``server.py`` (Monolith Freeze safe): every handler
returns ``True`` when it produced a response and ``False`` otherwise. Pure stdlib
plus ``remote_node_registry``; never imports ``server``.

Security invariants
-------------------
1. **Strictly ``$0 lan_compute`` ONLY** — ``RENTED_GPU_SPEND_LOCKED`` is never
   weakened. Any attempt to create, enable, unlock, or probe a ``rented_gpu``
   node returns HTTP 403 ``rented_gpu_spend_locked``.
2. **SSRF fail-closed** — delegates URL validation to
   ``remote_node_registry.validate_remote_node_url(..., node_class="lan_compute")``.
   Public IPs, arbitrary hostnames, cloud metadata endpoints, link-local, ULA,
   obfuscated IPv4, userinfo credentials, query/fragment strings, and HTTP
   redirects (``_NoRedirectHandler``) are all rejected.
3. **Env-var-name-only secrets** — raw secret fields (``token``, ``api_key``,
   ``auth_token``, ``bearer_token``, ``secret``, ``password``) are rejected
   with HTTP 400. Only uppercase env var names matching
   ``^[A-Z][A-Z0-9_]{1,63}$`` are accepted and persisted. Responses only ever
   expose ``token_env_present: bool`` and redact any accidental token echo.
4. **Human-only mutations & probes** — all POST/PATCH/DELETE and ``/probe``
   routes reject ``DEMO_MODE`` (403) and non-human callers (403).

Routes
------
``GET    /api/remote-nodes``                  list sanitized nodes + spend-lock flag + default LAN template
``POST   /api/remote-nodes``                  add/upsert a ``lan_compute`` node
``POST   /api/remote-nodes/probe``            SSRF-safe probe for an unsaved draft URL
``PATCH  /api/remote-nodes/<node_id>``        edit or toggle ``enabled`` on a ``lan_compute`` node
``DELETE /api/remote-nodes/<node_id>``        remove a ``lan_compute`` node
``POST   /api/remote-nodes/<node_id>/probe``  SSRF-safe probe for a saved ``lan_compute`` node
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence

import lan_spillover_launch as _lsl  # wp-1j5.15: live lan-m4 slot counts for fleet telemetry
import remote_node_registry as _reg

__all__ = [
    "CONTEXT_PRESETS",
    "DEFAULT_M4_PROFILE",
    "DEFAULT_PROFILE",
    "DEFAULT_PROBE_TIMEOUT_S",
    "HARDWARE_PRESETS",
    "MAX_BODY_BYTES",
    "MAX_LAN_SLOTS_CAP",
    "SLOT_SPLIT_ENGINES",
    "COMPUTE_MODE_HYBRID",
    "COMPUTE_MODE_LOCAL_ONLY",
    "COMPUTE_MODE_LAN_ONLY",
    "COMPUTE_MODE_CLOUD_ONLY",
    "build_compute_pool_summary",
    "build_fleet_lan_summary",
    "compute_memory_advisory",
    "compute_pool_mode",
    "handle_delete_remote_nodes",
    "handle_get_remote_nodes",
    "handle_patch_remote_nodes",
    "handle_post_remote_nodes",
    "probe_lan_endpoint",
]

MAX_BODY_BYTES = 16_384
DEFAULT_PROBE_TIMEOUT_S = 3.0
MIN_LAN_SLOTS = 1
MAX_LAN_SLOTS_CAP = 16
MIN_CONTEXT_LENGTH = 2048
MAX_CONTEXT_LENGTH = 262_144

# wp-pi2.3: unified compute-pool topologies, derived from the enabled nodes'
# ``location`` (see remote_node_registry.VALID_LOCATIONS). ``cloud_only`` is the
# zero-local-GPU state: nothing local or LAN is enabled, so the fleet runs on
# subscriptions / rented capacity alone.
COMPUTE_MODE_HYBRID = "hybrid"
COMPUTE_MODE_LOCAL_ONLY = "local_only"
COMPUTE_MODE_LAN_ONLY = "lan_only"
COMPUTE_MODE_CLOUD_ONLY = "cloud_only"

#: Locations a client may ask for on a lan_compute node. ``rented`` is never a
#: client choice — it maps to the spend-lock refusal.
_CLIENT_LOCATIONS: frozenset[str] = frozenset({
    _reg.LOCATION_LOCAL,
    _reg.LOCATION_LAN,
})

# wp-1j5.16: canonical context-size presets for LAN Compute (48 GB class nodes).
# Each preset includes per-slot math (total // 2 for llama.cpp 2-slot config).
CONTEXT_PRESETS: list[dict[str, Any]] = [
    {"value": 32_768, "label": "32K", "short_label": "32K", "per_slot_2": 16_384, "hint": "Fast & cool"},
    {"value": 65_536, "label": "64K · Recommended", "short_label": "64K", "per_slot_2": 32_768, "hint": "Balanced default for 48GB nodes"},
    {"value": 98_304, "label": "96K", "short_label": "96K", "per_slot_2": 49_152, "hint": "Roomier context"},
    {"value": 131_072, "label": "128K", "short_label": "128K", "per_slot_2": 65_536, "hint": "Heavy KV — watch RAM at 2 slots"},
    {"value": 196_608, "label": "192K", "short_label": "192K", "per_slot_2": 98_304, "hint": "1-slot recommended on 48GB"},
    {"value": 262_144, "label": "256K", "short_label": "256K", "per_slot_2": 131_072, "hint": "Max KV — 1 slot only on 48GB"},
]

_STRICT_TOKEN_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_FORBIDDEN_SECRET_KEYS = frozenset({
    "token",
    "api_key",
    "apikey",
    "auth_token",
    "bearer_token",
    "secret",
    "password",
    "credential",
    "raw_token",
    "access_token",
})

# copy-hygiene:allow-start (reference LAN hardware default; the exact profile
# text is pinned by tests/test_wp_pi2_1_hardware_agnostic_presets.py and
# tests/test_wp_1j5_12_lan_compute_ui_api.py — wp-pi2.4 copy-hygiene gate)
DEFAULT_M4_PROFILE: dict[str, Any] = {
    "node_kind": _reg.NODE_CLASS_LAN_COMPUTE,
    "node_class": _reg.NODE_CLASS_LAN_COMPUTE,
    "engine": "llama-cpp",
    "port": 8086,
    "max_slots": 2,
    "context_length": 65536,
    "context_ceiling": 65536,
    "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
    "hardware_profile": "Apple M4 Pro · 48 GB",
    "api_surfaces": ["openai"],
    "cost_tier": "$0 LAN",
}
# copy-hygiene:allow-end

# wp-pi2.1: backward-compatible alias — DEFAULT_M4_PROFILE is still exported.
DEFAULT_PROFILE = DEFAULT_M4_PROFILE

# wp-pi2.1: engines that split a shared context across slots (llama.cpp -np, etc.).
# Paged-KV engines (basalt, vllm) give each slot its own independent KV pool.
SLOT_SPLIT_ENGINES: frozenset[str] = frozenset({
    "llama-cpp", "mlx-lm", "ollama", "lmstudio",
})

# wp-pi2.1: hardware-neutral starter preset catalog for Compute Nodes UI.
# copy-hygiene:allow-start (starter preset catalog: reference hardware examples)
HARDWARE_PRESETS: list[dict[str, Any]] = [
    {
        "id": "custom",
        "label": "Custom / Auto-Detect",
        "engine": "llama-cpp",
        "port": 8086,
        "max_slots": 2,
        "context_length": 65536,
        "memory_gb": None,
        "hardware_profile": "Custom",
    },
    {
        "id": "apple-silicon-48g",
        "label": "Apple Silicon · 48 GB",
        "engine": "llama-cpp",
        "port": 8086,
        "max_slots": 2,
        "context_length": 98304,
        "memory_gb": 48,
        "unified_memory": True,
        "hardware_profile": "Apple Silicon · 48 GB",
    },
    {
        "id": "apple-silicon-128g",
        "label": "Mac Studio · 128 GB+",
        "engine": "llama-cpp",
        "port": 8086,
        "max_slots": 4,
        "context_length": 131072,
        "memory_gb": 128,
        "unified_memory": True,
        "hardware_profile": "Mac Studio · 128 GB+",
    },
    {
        "id": "nvidia-24g",
        "label": "NVIDIA GPU · 24 GB",
        "engine": "vllm",
        "port": 8000,
        "max_slots": 2,
        "context_length": 65536,
        "memory_gb": 24,
        "hardware_profile": "NVIDIA GPU · 24 GB",
    },
    {
        "id": "nvidia-32g",
        "label": "NVIDIA GPU · 32 GB+",
        "engine": "basalt",
        "port": 8085,
        "max_slots": 4,
        "context_length": 131072,
        "memory_gb": 32,
        "hardware_profile": "NVIDIA GPU · 32 GB+",
    },
    {
        "id": "amd-unified-64g",
        "label": "AMD Unified · 64–128 GB",
        "engine": "llama-cpp",
        "port": 8086,
        "max_slots": 3,
        "context_length": 98304,
        "memory_gb": 64,
        "unified_memory": True,
        "hardware_profile": "AMD Unified · 64–128 GB",
    },
    {
        "id": "ollama",
        "label": "Connect Existing: Ollama",
        "engine": "ollama",
        "port": 11434,
        "max_slots": 2,
        "context_length": 65536,
        "api_surfaces": ["openai"],
        "hardware_profile": "Ollama",
    },
    {
        "id": "lmstudio",
        "label": "Connect Existing: LM Studio",
        "engine": "lmstudio",
        "port": 1234,
        "max_slots": 2,
        "context_length": 65536,
        "api_surfaces": ["openai"],
        "hardware_profile": "LM Studio",
    },
]
# copy-hygiene:allow-end


def compute_memory_advisory(
    engine: str,
    max_slots: int,
    context_length: int,
    memory_gb: int | None,
) -> dict[str, Any]:
    """Compute a dynamic memory-aware advisory for a compute node.

    Returns a dict with keys: status, message, per_slot_ctx, slot_splitting.
    ``status`` is one of ``healthy``, ``tight``, ``swap_risk``, ``unknown``.
    """
    slot_splitting = engine in SLOT_SPLIT_ENGINES
    per_slot_ctx = context_length // max(max_slots, 1)

    if memory_gb is None or memory_gb <= 0:
        return {
            "status": "unknown",
            "message": "Memory size not configured — set Memory (GB) for a tailored advisory.",
            "per_slot_ctx": per_slot_ctx,
            "slot_splitting": slot_splitting,
        }

    # Effective context that must fit in KV cache.
    # Slot-splitting engines share context across slots; paged-KV engines
    # give each slot its own independent KV pool.
    effective_ctx = context_length if slot_splitting else context_length * max_slots

    # Rough KV-cache estimate: ~0.1 GB per 1K tokens (scales with model size).
    estimated_kv_gb = effective_ctx / 1024 * 0.1

    # Assume ~60% of declared memory goes to model weights; 40% is available
    # for KV cache + OS overhead.
    available_gb = memory_gb * 0.4

    if estimated_kv_gb > available_gb:
        status = "swap_risk"
        message = (
            f"KV cache (~{estimated_kv_gb:.1f} GB) may exceed available memory "
            f"(~{available_gb:.1f} GB). Reduce context length or slots to avoid swap."
        )
    elif estimated_kv_gb > available_gb * 0.5:
        status = "tight"
        message = (
            f"KV cache (~{estimated_kv_gb:.1f} GB) uses most of available memory "
            f"(~{available_gb:.1f} GB). Monitor for swap pressure."
        )
    else:
        status = "healthy"
        message = (
            f"KV cache (~{estimated_kv_gb:.1f} GB) fits comfortably "
            f"in available memory (~{available_gb:.1f} GB)."
        )

    return {
        "status": status,
        "message": message,
        "per_slot_ctx": per_slot_ctx,
        "slot_splitting": slot_splitting,
    }


TransportResponse = tuple[int, dict[str, str], bytes]
TransportFn = Callable[[str, str, dict[str, str], bytes | None, float], TransportResponse]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects so SSRF validation cannot be bypassed via 30x."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect blocked ({msg})", headers, fp
        )


def _default_probe_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> TransportResponse:
    opener = urllib.request.build_opener(_NoRedirectHandler)
    req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, resp.read(65_536)
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        payload = exc.read(16_384) if exc.fp is not None else b""
        return int(exc.code), resp_headers, payload


def _redact(text: str, secret: str) -> str:
    if not text or not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _get_router(srv: Any) -> _reg.RemoteNodeRouter:
    injected = getattr(srv, "_remote_nodes_router", None)
    if isinstance(injected, _reg.RemoteNodeRouter):
        return injected
    return _reg.RemoteNodeRouter(load_from_disk=True)


def _get_environ(srv: Any) -> Mapping[str, str]:
    injected = getattr(srv, "_remote_nodes_environ", None)
    if isinstance(injected, Mapping):
        return injected
    return os.environ


def _get_transport(srv: Any) -> TransportFn:
    injected = getattr(srv, "_remote_node_probe_transport", None)
    if callable(injected):
        return injected
    return _default_probe_transport


def _read_json_object(handler: Any) -> dict[str, Any]:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        return {}
    if length > MAX_BODY_BYTES:
        handler._drain_unread_body()
        raise ValueError("request body too large")
    body = handler._read_json_body(max_bytes=MAX_BODY_BYTES)
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")
    return body


def _reject_raw_secret_fields(body: Mapping[str, Any]) -> str | None:
    for key in body:
        low = str(key or "").strip().lower()
        if low in _FORBIDDEN_SECRET_KEYS:
            return (
                f"raw secret field '{key}' is forbidden; "
                "pass an env var name in 'auth_token_env' instead"
            )
    return None


def _validate_token_env_name(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("auth_token_env must be a string env var name or null")
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _STRICT_TOKEN_ENV_RE.match(cleaned):
        raise ValueError(
            "auth_token_env must match ^[A-Z][A-Z0-9_]{1,63}$ (env var name only, never a raw token)"
        )
    return cleaned


def _strict_int(value: Any, name: str, lo: int, hi: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an integer between {lo} and {hi}")
    if value < lo or value > hi:
        raise ValueError(f"{name} must be between {lo} and {hi} (got {value})")
    return value


def _normalize_client_location(raw: Any) -> str:
    """Normalise a client-supplied pool location for a ``lan_compute`` node.

    Returns ``""`` when the client did not declare one (the registry then applies
    its own backward-compatible default), otherwise the validated location.
    Raises ``ValueError`` for a non-string or an unknown value. ``"rented"`` is
    filtered out earlier by :func:`_is_spend_lock_violation`, so it can never
    reach a node here.
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("location must be a string")
    loc = raw.strip().lower()
    if not loc:
        return ""
    if loc not in _CLIENT_LOCATIONS:
        raise ValueError(
            f"location must be one of {sorted(_CLIENT_LOCATIONS)} (got {raw!r})"
        )
    return loc


def _is_spend_lock_violation(body: Mapping[str, Any], *, existing: _reg.RemoteNodeSpec | None = None) -> bool:
    # wp-pi2.3: asking for a billed location is asking for rented compute — the
    # spend lock answers it, whatever else the body says.
    raw_loc = body.get("location")
    if raw_loc is not None and str(raw_loc or "").strip().lower() == _reg.LOCATION_RENTED:
        return True
    if existing is not None and existing.node_class == _reg.NODE_CLASS_RENTED_GPU:
        if body.get("enabled") is True:
            return True
        if body.get("spend_locked") is False:
            return True
    raw_kind = body.get("node_kind", body.get("node_class"))
    if raw_kind is not None:
        kind = str(raw_kind or "").strip().lower()
        if kind == _reg.NODE_CLASS_RENTED_GPU:
            return True
    if body.get("spend_locked") is False:
        if existing is not None and existing.node_class == _reg.NODE_CLASS_RENTED_GPU:
            return True
        if raw_kind is not None and str(raw_kind).strip().lower() == _reg.NODE_CLASS_RENTED_GPU:
            return True
        return True
    return False


def _send_spend_locked(handler: Any) -> None:
    handler._json(403, {
        "ok": False,
        "error": _reg.RENTED_SPEND_LOCK_REASON,
        "code": "rented_gpu_spend_locked",
        "rented_gpu_spend_locked": True,
    })


def _sanitize_node(spec: _reg.RemoteNodeSpec, environ: Mapping[str, str]) -> dict[str, Any]:
    env_name = spec.credential_env_ref
    token_present = bool(env_name and str(environ.get(env_name) or "").strip())
    is_rented = spec.node_class == _reg.NODE_CLASS_RENTED_GPU
    # wp-pi2.1: hardware_profile uses the spec's own label when available,
    # falling back to the legacy DEFAULT_M4_PROFILE for backward compat.
    hw_profile = (
        spec.label
        if spec.node_class == _reg.NODE_CLASS_LAN_COMPUTE
        else "Rented Cloud GPU"
    )
    # wp-pi2.1: dynamic memory advisory (only for lan_compute nodes).
    advisory = None
    if not is_rented:
        advisory = compute_memory_advisory(
            spec.engine, spec.max_slots, spec.context_ceiling, spec.memory_gb,
        )
    return {
        "node_id": spec.node_id,
        "label": spec.label,
        "node_class": spec.node_class,
        "node_kind": spec.node_class,
        "base_url": spec.base_url,
        "engine": spec.engine,
        "api_surfaces": list(spec.api_surfaces),
        "max_slots": spec.max_slots,
        "context_ceiling": spec.context_ceiling,
        "context_length": spec.context_ceiling,
        "credential_env_ref": env_name,
        "auth_token_env": env_name,
        "token_env_present": token_present,
        "enabled": False if is_rented else bool(spec.enabled),
        "spend_locked": True if is_rented else bool(spec.spend_locked),
        "fallback_route": spec.fallback_route,
        # wp-pi2.3: where the compute runs, and what it costs to use it.
        "location": spec.location,
        "cost_tier": (
            "rented (locked)" if is_rented
            else "$0 Local" if spec.location == _reg.LOCATION_LOCAL
            else "$0 LAN"
        ),
        "hardware_profile": hw_profile,
        "memory_gb": spec.memory_gb,
        "memory_advisory": advisory,
    }


def _slugify_node_id(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(label or "").strip().lower()).strip("-")
    slug = slug[:48].strip("-") or "lan-node"
    if not _NODE_ID_RE.match(slug):
        slug = "lan-" + slug
    return slug[:64]


def _extract_models(raw_bytes: bytes) -> list[str]:
    if not raw_bytes:
        return []
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return []
    items = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return []
    models: list[str] = []
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            mid = entry["id"].strip()
            if mid:
                models.append(mid[:128])
    return models[:32]


def _extract_slots(raw_bytes: bytes, fallback_slots: int | None = None) -> int | None:
    if raw_bytes:
        try:
            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("slots_idle", "slots_total", "total_slots", "max_slots", "slots"):
                val = parsed.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    return val
                if isinstance(val, list):
                    return len(val)
    return fallback_slots


def _extract_props(raw_bytes: bytes, node_max_slots: int | None = None) -> tuple[int | None, int | None, int | None]:
    """Extract live context length, total slots, and per-slot context from /props response.

    Returns (live_context_length, live_total_slots, live_per_slot_ctx).

    Real llama.cpp /props contract (probed against the reference LAN llama-server
    launched with ``-c 65536 -np 2``): ``default_generation_settings.n_ctx`` is
    ALREADY the per-slot context (n_ctx_total / total_slots), and ``total_slots``
    carries the slot count. That server reports
    ``{"default_generation_settings": {"n_ctx": 32768}, "total_slots": 2}``
    -> live total 65536, per-slot 32768, so a saved context_length of 65536
    produces no false-positive drift banner.

    Cases:
    1. ``default_generation_settings.n_ctx`` + ``total_slots`` (>= 1):
       per_slot = n_ctx; live_context_length = n_ctx * total_slots.
    2. ``default_generation_settings.n_ctx`` without a slot count in the payload:
       per_slot = n_ctx; live_context_length = n_ctx * max(1, node_max_slots).
    3. Top-level ``n_ctx`` only (no ``default_generation_settings``): older
       servers report the ``-c`` total here, so it is treated as the TOTAL
       context length; per-slot divides it by the payload slot count, falling
       back to node_max_slots (or 1).
    """
    if not raw_bytes:
        return (None, None, None)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return (None, None, None)
    if not isinstance(parsed, dict):
        return (None, None, None)

    def _pos_int(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

    # Slot count from the payload (total_slots preferred; n_parallel is llama.cpp's -np).
    live_slots: int | None = None
    for key in ("total_slots", "n_parallel"):
        live_slots = _pos_int(parsed.get(key))
        if live_slots is not None:
            break

    # Cases 1 & 2: nested default_generation_settings.n_ctx is already per-slot.
    dgs = parsed.get("default_generation_settings")
    if isinstance(dgs, dict):
        nested_ctx = _pos_int(dgs.get("n_ctx"))
        if nested_ctx is not None:
            if live_slots is not None:
                return (nested_ctx * live_slots, live_slots, nested_ctx)
            fallback_slots = _pos_int(node_max_slots) or 1
            return (nested_ctx * fallback_slots, None, nested_ctx)

    # Case 3: top-level n_ctx is the TOTAL context (older servers report -c here).
    top_ctx = _pos_int(parsed.get("n_ctx"))
    if top_ctx is None:
        return (None, None, None)
    slots_for_div = live_slots if live_slots is not None else (_pos_int(node_max_slots) or 1)
    return (top_ctx, live_slots, top_ctx // slots_for_div)


def probe_lan_endpoint(
    base_url: str,
    *,
    auth_token_env: str | None = None,
    max_slots: int | None = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    environ: Mapping[str, str] | None = None,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Run an SSRF-safe GET /health + GET /v1/models probe against a LAN compute URL."""
    validated_url = _reg.validate_remote_node_url(
        base_url,
        node_class=_reg.NODE_CLASS_LAN_COMPUTE,
        allowed_hosts=(),
    )
    env_name = _validate_token_env_name(auth_token_env)
    env_map = environ if environ is not None else os.environ
    raw_token = str(env_map.get(env_name) or "").strip() if env_name else ""
    token_present = bool(raw_token)

    headers: dict[str, str] = {"Accept": "application/json"}
    if raw_token:
        headers["Authorization"] = f"Bearer {raw_token}"

    fn = transport or _default_probe_transport
    health_ok = False
    health_status: int | None = None
    health_body = b""
    models_ok = False
    models_status: int | None = None
    models: list[str] = []
    errors: list[str] = []

    t0 = time.perf_counter()
    try:
        health_status, _, health_body = fn("GET", f"{validated_url}/health", headers, None, timeout_s)
        health_ok = 200 <= health_status < 300
        if not health_ok:
            errors.append(f"/health returned HTTP {health_status}")
    except Exception as exc:
        errors.append(_redact(f"/health: {type(exc).__name__}: {exc}", raw_token))

    try:
        models_status, _, models_body = fn("GET", f"{validated_url}/v1/models", headers, None, timeout_s)
        models_ok = 200 <= models_status < 300
        if models_ok:
            models = [_redact(m, raw_token) for m in _extract_models(models_body)]
        else:
            errors.append(f"/v1/models returned HTTP {models_status}")
    except Exception as exc:
        errors.append(_redact(f"/v1/models: {type(exc).__name__}: {exc}", raw_token))

    # wp-1j5.16: non-fatal /props probe for live llama.cpp context length & slots.
    # Never fails the probe if /props returns 404/405/timeout (e.g. mlx-lm or ollama).
    live_context_length: int | None = None
    live_total_slots: int | None = None
    live_per_slot_ctx: int | None = None
    if models_ok:
        try:
            props_status, _, props_body = fn("GET", f"{validated_url}/props", headers, None, timeout_s)
            if 200 <= props_status < 300:
                live_context_length, live_total_slots, live_per_slot_ctx = _extract_props(
                    props_body, node_max_slots=max_slots
                )
        except Exception:
            # Non-fatal: /props may not exist or may timeout
            pass

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    reachable = health_status is not None or models_status is not None
    ok = models_ok or (health_ok and models_status is None)
    slots = _extract_slots(health_body, fallback_slots=max_slots)

    return {
        "ok": bool(ok),
        "reachable": bool(reachable),
        "url": validated_url,
        "latency_ms": latency_ms,
        "models": models,
        "slots": slots,
        "health_status": health_status,
        "models_status": models_status,
        "token_env_name": env_name,
        "token_env_present": token_present,
        "live_context_length": live_context_length,
        "live_total_slots": live_total_slots,
        "live_per_slot_ctx": live_per_slot_ctx,
        "error": _redact("; ".join(errors), raw_token) if errors and not ok else None,
    }


def _persist_router_without(router: _reg.RemoteNodeRouter, node_id: str) -> bool:
    nid = str(node_id or "").strip().lower()
    with router._lock:
        if nid not in router._nodes:
            return False
        del router._nodes[nid]
        router._save_locked()
        return True


def _lan_active_slot_counts(srv: Any = None) -> dict[str, int]:
    """Live lan-m4 slot counts keyed by ``node_id`` (wp-1j5.15 fleet telemetry).

    Graceful empty dict when no server handle is available (unit tests, CLI
    previews) or counting fails: callers then report 0 active slots and full
    availability, exactly like the pre-wp-1j5.15 payloads.
    """
    if srv is None:
        return {}
    try:
        return _lsl.count_active_lan_slots(
            getattr(srv, "RUNS_DIR", None),
            warm_workers=getattr(srv, "_WARM_POOL", None),
        )
    except Exception:  # noqa: BLE001 - telemetry must never break a snapshot
        return {}


def compute_pool_mode(local_nodes: int, lan_nodes: int) -> str:
    """Unified compute-pool topology from its enabled node counts (wp-pi2.3)."""
    local = max(0, int(local_nodes or 0))
    lan = max(0, int(lan_nodes or 0))
    if local > 0 and lan > 0:
        return COMPUTE_MODE_HYBRID
    if local > 0:
        return COMPUTE_MODE_LOCAL_ONLY
    if lan > 0:
        return COMPUTE_MODE_LAN_ONLY
    return COMPUTE_MODE_CLOUD_ONLY


def _local_runtime_available(srv: Any = None) -> bool | None:
    """Whether this machine has a local runtime, read without any network I/O.

    Evidence order (Rowan SF-1 — never a live HTTP probe on ``GET
    /api/remote-nodes``):

    1. an injected hook/flag on the server handle (``LOCAL_RUNTIME_AVAILABLE``
       and friends) — tests, demos and embedders set this;
    2. the server's cached Basalt liveness (``_BASALT_ONLINE_CACHE``), which
       only the fleet poller's own fast probe populates — a plain dict read;
    3. a slot-lock scan of ``RUNS_DIR`` via ``basalt_slots.inspect_active_slots``
       — local file I/O only; active slots are positive proof the runtime is up.

    ``None`` means unknown (unit tests, CLI previews, cold caches): an idle
    engine is not evidence of absence, and callers must treat it as "not a
    reason to alarm the operator".
    """
    if srv is None:
        return None
    for attr in ("LOCAL_RUNTIME_AVAILABLE", "local_runtime_available", "_local_runtime_available"):
        val = getattr(srv, attr, None)
        if val is not None:
            return bool(val)
    cache = getattr(srv, "_BASALT_ONLINE_CACHE", None)
    if isinstance(cache, dict):
        online = cache.get("online")
        if online is not None:
            return bool(online)
    runs_dir = getattr(srv, "RUNS_DIR", None)
    if runs_dir is not None:
        try:
            import basalt_slots as _bs

            state = _bs.inspect_active_slots(runs_dir, node_id=_bs.NODE_ID_LOCAL)
            if int(state.get("total_active", 0) or 0) > 0:
                return True
        except Exception:  # noqa: BLE001 - telemetry must never break a snapshot
            pass
    return None


def build_compute_pool_summary(
    srv: Any = None,
    *,
    specs: Sequence[_reg.RemoteNodeSpec] | None = None,
) -> dict[str, Any]:
    """Topology of the unified local + LAN compute pool (wp-pi2.3).

    ``compute_mode`` counts *enabled* nodes only: a disabled node contributes no
    capacity, so the fleet never reports a topology it cannot dispatch to.
    ``local_runtime_available`` rides along (and is never required) so a
    zero-node fleet can tell "no nodes configured" apart from "no nodes and no
    local engine either".

    ``specs`` lets a caller that already holds the registry snapshot (the GET
    handler) pass it in instead of triggering a second router read.
    """
    if specs is None:
        try:
            router = _get_router(srv) if srv is not None else _reg.RemoteNodeRouter(load_from_disk=True)
            specs = router.list_nodes(node_class=_reg.NODE_CLASS_LAN_COMPUTE, enabled_only=True)
        except Exception:
            specs = []
    local_nodes = sum(1 for s in specs if s.location == _reg.LOCATION_LOCAL)
    lan_nodes = sum(1 for s in specs if s.location == _reg.LOCATION_LAN)
    return {
        "compute_mode": compute_pool_mode(local_nodes, lan_nodes),
        "local_nodes": local_nodes,
        "lan_nodes": lan_nodes,
        "local_runtime_available": _local_runtime_available(srv),
    }


def build_fleet_lan_summary(srv: Any = None) -> list[dict[str, Any]]:
    """Compact sanitized ``lan_compute`` node list for ``/api/fleet/snapshot``.

    Each entry carries its pool ``location`` so the Fleet UI can label a node
    ``$0 Local`` or ``$0 LAN`` without a second request. The pool topology
    itself (``compute_mode`` / ``local_nodes`` / ``lan_nodes``) lives in
    :func:`build_compute_pool_summary`, which keeps this payload a plain list.
    """
    try:
        router = _get_router(srv) if srv is not None else _reg.RemoteNodeRouter(load_from_disk=True)
        environ = _get_environ(srv) if srv is not None else os.environ
        specs = router.list_nodes(node_class=_reg.NODE_CLASS_LAN_COMPUTE)
    except Exception:
        return []
    active_counts = _lan_active_slot_counts(srv)
    out: list[dict[str, Any]] = []
    for spec in specs:
        s = _sanitize_node(spec, environ)
        node_key = str(s["node_id"] or "").strip().lower()
        active_slots = int(active_counts.get(node_key, 0) or 0)
        out.append({
            "node_id": s["node_id"],
            "label": s["label"],
            "node_kind": s["node_kind"],
            "engine": s["engine"],
            "base_url": s["base_url"],
            "location": s["location"],
            "max_slots": s["max_slots"],
            "context_length": s["context_length"],
            "enabled": s["enabled"],
            "token_env_present": s["token_env_present"],
            "hardware_profile": s["hardware_profile"],
            "cost_tier": s["cost_tier"],
            "active_slots": active_slots,
            "available_slots": max(0, int(s["max_slots"] or 0) - active_slots),
        })
    return out


def _require_human_non_demo(handler: Any, srv: Any, *, action_msg: str) -> dict[str, Any] | None:
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "error": "Remote compute node mutations and probes are disabled in demo mode",
            "code": "demo_mode_readonly",
        })
        return None
    return handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg=action_msg,
        drain_body=True,
    )


def handle_get_remote_nodes(handler: Any, path: str, parts: list[str], query: dict, *, srv: Any) -> bool:
    if path != "/api/remote-nodes" or len(parts) != 2:
        return False
    caller = handler._require_authenticated_caller()
    if caller is None:
        return True
    demo = bool(getattr(srv, "DEMO_MODE", False))
    environ = _get_environ(srv)
    try:
        router = _get_router(srv)
        specs = router.list_nodes()
        nodes = [_sanitize_node(spec, environ) for spec in specs]
    except Exception as exc:
        handler._json(500, {"ok": False, "error": f"Failed to load remote node registry: {exc}"})
        return True
    lan_nodes = [n for n in nodes if n["node_class"] == _reg.NODE_CLASS_LAN_COMPUTE]
    lan_enabled = [n for n in lan_nodes if n["enabled"]]
    # wp-1j5.15: live active/available slot counts on each lan_compute node.
    active_counts = _lan_active_slot_counts(srv)
    for n in lan_nodes:
        n["active_slots"] = int(active_counts.get(str(n["node_id"] or "").strip().lower(), 0) or 0)
        n["available_slots"] = max(0, int(n["max_slots"] or 0) - n["active_slots"])
    # wp-pi2.3: unified pool topology from the specs already in hand (no second
    # router read), so the UI learns the fleet shape in the same response.
    pool = build_compute_pool_summary(
        srv,
        specs=[
            s for s in specs
            if s.node_class == _reg.NODE_CLASS_LAN_COMPUTE and s.enabled
        ],
    )
    handler._json(200, {
        "ok": True,
        "demo_mode": demo,
        "rented_gpu_spend_locked": bool(_reg.RENTED_GPU_SPEND_LOCKED),
        "rented_gpu_spend_lock_reason": _reg.RENTED_SPEND_LOCK_REASON,
        "default_profile": dict(DEFAULT_M4_PROFILE),
        "context_presets": CONTEXT_PRESETS,  # wp-1j5.16: canonical context presets for UI
        "hardware_presets": list(HARDWARE_PRESETS),  # wp-pi2.1: starter template catalog
        # wp-pi2.3: compute_mode is hybrid | local_only | lan_only | cloud_only.
        "compute_mode": pool["compute_mode"],
        "local_nodes_count": pool["local_nodes"],
        "lan_nodes_count": pool["lan_nodes"],
        "local_runtime_available": pool["local_runtime_available"],
        "nodes": nodes,
        "summary": {
            "total": len(nodes),
            "lan_total": len(lan_nodes),
            "lan_enabled": len(lan_enabled),
            "lan_slots_total": sum(int(n["max_slots"]) for n in lan_enabled),
        },
    })
    return True


def handle_post_remote_nodes(handler: Any, path: str, parts: list[str], query: dict, *, srv: Any) -> bool:
    is_root = path == "/api/remote-nodes" and len(parts) == 2
    is_draft_probe = path == "/api/remote-nodes/probe" and len(parts) == 3
    is_node_probe = (
        len(parts) == 4
        and parts[:2] == ["api", "remote-nodes"]
        and parts[3] == "probe"
    )
    if not (is_root or is_draft_probe or is_node_probe):
        return False

    caller = _require_human_non_demo(
        handler,
        srv,
        action_msg="Managing or probing remote compute nodes is restricted to Human/CEO",
    )
    if caller is None:
        return True

    try:
        body = _read_json_object(handler)
    except (ValueError, UnicodeDecodeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_json"})
        return True

    secret_err = _reject_raw_secret_fields(body)
    if secret_err:
        handler._json(400, {"ok": False, "error": secret_err, "code": "raw_token_forbidden"})
        return True

    router = _get_router(srv)
    environ = _get_environ(srv)

    if is_draft_probe:
        if _is_spend_lock_violation(body):
            _send_spend_locked(handler)
            return True
        raw_url = str(body.get("base_url") or body.get("url") or "").strip()
        try:
            env_name = _validate_token_env_name(body.get("auth_token_env", body.get("credential_env_ref")))
            max_slots = _strict_int(
                body.get("max_slots", DEFAULT_M4_PROFILE["max_slots"]),
                "max_slots",
                MIN_LAN_SLOTS,
                MAX_LAN_SLOTS_CAP,
            )
            result = probe_lan_endpoint(
                raw_url,
                auth_token_env=env_name,
                max_slots=max_slots,
                timeout_s=DEFAULT_PROBE_TIMEOUT_S,
                environ=environ,
                transport=_get_transport(srv),
            )
        except (_reg.RemoteNodeUrlError, ValueError) as exc:
            handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_probe_target"})
            return True
        handler._json(200, result)
        return True

    if is_node_probe:
        node_id = str(parts[2] or "").strip().lower()
        try:
            spec = router.get_node(node_id)
        except _reg.RemoteNodeNotFoundError:
            handler._json(404, {"ok": False, "error": f"Remote node '{node_id}' not found", "code": "not_found"})
            return True
        if spec.node_class == _reg.NODE_CLASS_RENTED_GPU:
            _send_spend_locked(handler)
            return True
        try:
            result = probe_lan_endpoint(
                spec.base_url,
                auth_token_env=spec.credential_env_ref,
                max_slots=spec.max_slots,
                timeout_s=DEFAULT_PROBE_TIMEOUT_S,
                environ=environ,
                transport=_get_transport(srv),
            )
        except (_reg.RemoteNodeUrlError, ValueError) as exc:
            handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_probe_target"})
            return True
        result["node_id"] = spec.node_id
        handler._json(200, result)
        return True

    # POST /api/remote-nodes — add/upsert a lan_compute node
    if _is_spend_lock_violation(body):
        _send_spend_locked(handler)
        return True

    raw_kind = body.get("node_kind", body.get("node_class", _reg.NODE_CLASS_LAN_COMPUTE))
    node_class = str(raw_kind or "").strip().lower()
    if node_class != _reg.NODE_CLASS_LAN_COMPUTE:
        handler._json(400, {
            "ok": False,
            "error": f"Only '{_reg.NODE_CLASS_LAN_COMPUTE}' nodes can be registered via this endpoint",
            "code": "invalid_node_kind",
        })
        return True

    label = str(body.get("label") or DEFAULT_M4_PROFILE["hardware_profile"]).strip()
    node_id = str(body.get("node_id") or "").strip().lower() or _slugify_node_id(label)
    if not _NODE_ID_RE.match(node_id):
        handler._json(400, {"ok": False, "error": "Invalid node_id format", "code": "invalid_node_id"})
        return True

    # wp-pi2.3: pool location ("local" = this machine, "lan" = another machine).
    # An undeclared location keeps the registry's backward-compatible default;
    # "rented" was already answered by the spend-lock guard above.
    try:
        location = _normalize_client_location(body.get("location"))
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_location"})
        return True

    raw_url = str(body.get("base_url") or body.get("url") or "").strip()
    engine = str(body.get("engine") or DEFAULT_M4_PROFILE["engine"]).strip().lower()
    raw_surfaces = body.get("api_surfaces") or DEFAULT_M4_PROFILE["api_surfaces"]
    if not isinstance(raw_surfaces, (list, tuple)):
        handler._json(400, {"ok": False, "error": "api_surfaces must be an array", "code": "invalid_api_surfaces"})
        return True
    enabled_raw = body.get("enabled", False)
    if not isinstance(enabled_raw, bool):
        handler._json(400, {"ok": False, "error": "enabled must be a boolean", "code": "invalid_enabled"})
        return True

    try:
        # Preserve rented_gpu lock if an existing node_id collides with a rented_gpu entry.
        try:
            existing = router.get_node(node_id)
            if existing.node_class == _reg.NODE_CLASS_RENTED_GPU:
                _send_spend_locked(handler)
                return True
        except _reg.RemoteNodeNotFoundError:
            pass

        max_slots = _strict_int(
            body.get("max_slots", DEFAULT_M4_PROFILE["max_slots"]),
            "max_slots",
            MIN_LAN_SLOTS,
            MAX_LAN_SLOTS_CAP,
        )
        ctx_len = _strict_int(
            body.get("context_length", body.get("context_ceiling", DEFAULT_M4_PROFILE["context_length"])),
            "context_length",
            MIN_CONTEXT_LENGTH,
            MAX_CONTEXT_LENGTH,
        )
        env_name = _validate_token_env_name(body.get("auth_token_env", body.get("credential_env_ref")))
        # wp-pi2.1: optional memory_gb (int 4..2048 or null)
        raw_mem = body.get("memory_gb")
        memory_gb: int | None = None
        if raw_mem is not None:
            memory_gb = _strict_int(raw_mem, "memory_gb", 4, 2048)
        spec = _reg.RemoteNodeSpec(
            node_id=node_id,
            label=label,
            node_class=_reg.NODE_CLASS_LAN_COMPUTE,
            base_url=raw_url,
            engine=engine,
            api_surfaces=tuple(str(s).strip().lower() for s in raw_surfaces),
            max_slots=max_slots,
            context_ceiling=ctx_len,
            credential_env_ref=env_name,
            enabled=enabled_raw,
            spend_locked=False,
            allowed_hosts=(),
            memory_gb=memory_gb,
            location=location,
        )
        saved = router.register_node(spec, persist=True)
    except (_reg.RemoteNodeUrlError, ValueError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_node_config"})
        return True

    handler._json(200, {
        "ok": True,
        "node": _sanitize_node(saved, environ),
        "rented_gpu_spend_locked": bool(_reg.RENTED_GPU_SPEND_LOCKED),
    })
    return True


def handle_patch_remote_nodes(handler: Any, path: str, parts: list[str], *, srv: Any) -> bool:
    if len(parts) != 3 or parts[:2] != ["api", "remote-nodes"]:
        return False
    caller = _require_human_non_demo(
        handler,
        srv,
        action_msg="Updating remote compute nodes is restricted to Human/CEO",
    )
    if caller is None:
        return True

    try:
        body = _read_json_object(handler)
    except (ValueError, UnicodeDecodeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_json"})
        return True

    secret_err = _reject_raw_secret_fields(body)
    if secret_err:
        handler._json(400, {"ok": False, "error": secret_err, "code": "raw_token_forbidden"})
        return True

    router = _get_router(srv)
    environ = _get_environ(srv)
    node_id = str(parts[2] or "").strip().lower()
    try:
        existing = router.get_node(node_id)
    except _reg.RemoteNodeNotFoundError:
        handler._json(404, {"ok": False, "error": f"Remote node '{node_id}' not found", "code": "not_found"})
        return True

    if _is_spend_lock_violation(body, existing=existing):
        _send_spend_locked(handler)
        return True
    if existing.node_class == _reg.NODE_CLASS_RENTED_GPU:
        _send_spend_locked(handler)
        return True

    # wp-pi2.3: pool location, validated up front so an unknown value gets the
    # same 400 code as POST. An undeclared location keeps the node's current one.
    try:
        location = _normalize_client_location(body.get("location"))
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_location"})
        return True
    if not location:
        location = existing.location

    try:
        label = str(body["label"]).strip() if "label" in body else existing.label
        base_url = str(body.get("base_url", body.get("url", existing.base_url))).strip()
        engine = str(body["engine"]).strip().lower() if "engine" in body else existing.engine
        if "api_surfaces" in body:
            if not isinstance(body["api_surfaces"], (list, tuple)):
                raise ValueError("api_surfaces must be an array")
            api_surfaces = tuple(str(s).strip().lower() for s in body["api_surfaces"])
        else:
            api_surfaces = existing.api_surfaces
        max_slots = (
            _strict_int(body["max_slots"], "max_slots", MIN_LAN_SLOTS, MAX_LAN_SLOTS_CAP)
            if "max_slots" in body
            else existing.max_slots
        )
        if "context_length" in body or "context_ceiling" in body:
            raw_ctx = body.get("context_length", body.get("context_ceiling"))
            ctx_len = _strict_int(raw_ctx, "context_length", MIN_CONTEXT_LENGTH, MAX_CONTEXT_LENGTH)
        else:
            ctx_len = existing.context_ceiling
        if "auth_token_env" in body or "credential_env_ref" in body:
            raw_env = body.get("auth_token_env", body.get("credential_env_ref"))
            env_name = _validate_token_env_name(raw_env)
        else:
            env_name = existing.credential_env_ref
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise ValueError("enabled must be a boolean")
            enabled = body["enabled"]
        else:
            enabled = existing.enabled
        # wp-pi2.1: optional memory_gb (int 4..2048 or null)
        if "memory_gb" in body:
            raw_mem = body["memory_gb"]
            memory_gb: int | None = None
            if raw_mem is not None:
                memory_gb = _strict_int(raw_mem, "memory_gb", 4, 2048)
        else:
            memory_gb = existing.memory_gb

        updated = _reg.RemoteNodeSpec(
            node_id=existing.node_id,
            label=label,
            node_class=_reg.NODE_CLASS_LAN_COMPUTE,
            base_url=base_url,
            engine=engine,
            api_surfaces=api_surfaces,
            max_slots=max_slots,
            context_ceiling=ctx_len,
            credential_env_ref=env_name,
            enabled=enabled,
            spend_locked=False,
            fallback_route=existing.fallback_route,
            allowed_hosts=(),
            memory_gb=memory_gb,
            # wp-pi2.2: carry the routing fields through a PATCH. This handler
            # rebuilds the spec field by field, so omitting them would silently
            # reset an operator's priority / model_id (set in the registry file)
            # back to the defaults on every edit.
            priority=existing.priority,
            model_id=existing.model_id,
            # wp-pi2.3: same for the pool location — an edit that does not mention
            # it must not silently move the node between Local and LAN.
            location=location,
        )
        saved = router.register_node(updated, persist=True)
    except (_reg.RemoteNodeUrlError, ValueError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_node_config"})
        return True

    handler._json(200, {
        "ok": True,
        "node": _sanitize_node(saved, environ),
        "rented_gpu_spend_locked": bool(_reg.RENTED_GPU_SPEND_LOCKED),
    })
    return True


def handle_delete_remote_nodes(handler: Any, path: str, parts: list[str], *, srv: Any) -> bool:
    if len(parts) != 3 or parts[:2] != ["api", "remote-nodes"]:
        return False
    caller = _require_human_non_demo(
        handler,
        srv,
        action_msg="Removing remote compute nodes is restricted to Human/CEO",
    )
    if caller is None:
        return True

    router = _get_router(srv)
    node_id = str(parts[2] or "").strip().lower()
    if not _persist_router_without(router, node_id):
        handler._json(404, {"ok": False, "error": f"Remote node '{node_id}' not found", "code": "not_found"})
        return True
    handler._json(200, {"ok": True, "deleted": node_id})
    return True
