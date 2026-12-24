#!/usr/bin/env python3
"""Shared local-Basalt slot manager (wp-4yc.1).

The one place the local-Basalt Pup concurrency cap lives, so that ``howl`` (Go),
``packrun.ps1`` (PowerShell) and WolfeDen's ``server.py`` all agree on the same
on-disk protocol:

- **Slot locks** — ``<runs_dir>/.local-basalt-slots/slot-<1..cap>.lock``, each an
  atomically created (``O_CREAT | O_EXCL``) JSON document::

      {"slot": 1, "pid": 12345, "run_id": "20261220-070000-abcdef",
       "model": "local-basalt", "acquired_at": "2026-12-20T07:00:00.000Z"}

  Because creation is exclusive, two processes racing for slot 3 can never both
  win: the loser sees ``FileExistsError`` and moves to the next free slot.
- **Stale reaping** — a lock whose ``pid`` is dead (or ``<= 0``) is removed
  before acquisition, so a killed Pup never wedges the fleet.
- **Write grace** — an empty or unparseable lock younger than
  :data:`SLOT_WRITE_GRACE_S` is a contender caught between ``open`` and ``write``,
  so it counts as active instead of being reaped.
- **Legacy safeguard** — a ``<runs_dir>/*.meta.json`` still ``running`` on a
  Basalt model with a live PID and no matching slot lock also counts, so Pups
  started before this protocol existed are not oversubscribed.
- **Cap configuration** — one 5-layer precedence chain (default ``4``, clamped
  ``1..12``) shared by every runner, ending in the environment variables
  ``WOLFE_LOCAL_BASALT_MAX_CONCURRENT`` / ``LOCAL_BASALT_MAX_CONCURRENT_PUPS``.

Where the cap is exceeded, callers spill the Pup over to an OpenRouter model
(default ``qwen4``, then the ``qwen4 -> deepseek -> glm`` chain) and record the
spillover in ``meta.json`` with :func:`spillover_meta_fields`.

Why 4: more than four local Pups share the RTX 5090 Slot 2 KV cache and each
extra one degrades all of them (KV thrash).

Stdlib-only; never reads ``.env`` or credential files, never spawns a
subprocess (a dead-PID probe is an in-process Win32/``os.kill`` call), and never
writes outside ``<runs_dir>/.local-basalt-slots/``.
"""
from __future__ import annotations

import ctypes
import datetime
import json
import os
import pathlib
import re
import threading
import time
from typing import Any, Callable, Mapping

import fleet_planner

__all__ = [
    "ENGINE_MODE_QUALITY",
    "ENGINE_MODE_PERFORMANCE",
    "DEFAULT_LOCAL_BASALT_MAX_CONCURRENT",
    "DEFAULT_LOCAL_BASALT_MAX_BUILDERS",
    "DEFAULT_LOCAL_BASALT_MAX_REVIEWERS",
    "QUALITY_RECOMMENDED_CONCURRENT",
    "QUALITY_RECOMMENDED_BUILDERS",
    "QUALITY_RECOMMENDED_REVIEWERS",
    "DEFAULT_LOCAL_VLLM_MAX_CONCURRENT",
    "DEFAULT_LOCAL_VLLM_MAX_BUILDERS",
    "DEFAULT_LOCAL_VLLM_MAX_REVIEWERS",
    "VLLM_MAX_NUM_SEQS",
    "QUALITY_CONTEXT_WINDOW",
    "PERFORMANCE_CONTEXT_WINDOW",
    "DEFAULT_VLLM_CONTEXT_GUARDRAIL_TOKENS",
    "DEFAULT_TOOL_LOOP_OVERHEAD_TOKENS",
    "MAX_LOCAL_BASALT_CONCURRENT",
    "DEFAULT_SPILLOVER_MODEL",
    "DEFAULT_SPILLOVER_CHAIN",
    "DEFAULT_OPENROUTER_SPILLOVER_CHAIN",
    "DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT",
    "SLOTS_DIRNAME",
    "SLOT_WRITE_GRACE_S",
    "SWAP_HOLD_FILENAME",
    "SWAP_HOLD_MAX_AGE_S",
    "SPILLOVER_REASON_CAP_REACHED",
    "SPILLOVER_REASON_BUILDER_CAP_REACHED",
    "SPILLOVER_REASON_REVIEWER_CAP_REACHED",
    "SPILLOVER_REASON_ENGINE_SWAP_DRAINING",
    "SPILLOVER_REASON_VLLM_CAP_REACHED",
    "SPILLOVER_REASON_VLLM_CONTEXT_GUARDRAIL",
    "SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED",
    "SPILLOVER_SKIP_REASON_AGY_UNAVAILABLE",
    "SPILLOVER_SKIP_REASON_AUTH_EXPIRED",
    "NODE_ID_LOCAL",
    "NODE_ID_RENTED",
    "RENTED_SLOTS_DIRNAME",
    "DEFAULT_RENTED_BASALT_MAX_CONCURRENT",
    "DEFAULT_RENTED_BASALT_MAX_BUILDERS",
    "DEFAULT_RENTED_BASALT_MAX_REVIEWERS",
    "SPILLOVER_REASON_RENTED_BASALT_CAP_REACHED",
    "SPILLOVER_REASON_RENTED_NODE_UNHEALTHY",
    "SPILLOVER_REASON_RENTED_BUDGET_EXHAUSTED",
    "SPILLOVER_REASON_RENTED_NODE_DISABLED",
    "BasaltSlotLease",
    "acquire_slot",
    "acquire_slot_detailed",
    "clear_swap_hold",
    "default_antigravity_quota_path",
    "default_engine_mode_state_path",
    "default_repo_root",
    "default_fleet_policy_path",
    "effective_spillover_chain",
    "estimate_pup_context_tokens",
    "evaluate_helium_spillover_gate",
    "evaluate_vllm_context_guardrail",
    "has_free_reviewer_slot",
    "inspect_active_slots",
    "is_basalt_class_model",
    "is_basalt_model",
    "is_helium_model",
    "is_local_gpu_model",
    "is_pid_alive",
    "is_rented_basalt_model",
    "is_swap_hold_active",
    "is_vllm_model",
    "node_slots_dirname",
    "normalize_slot_role",
    "read_active_engine_mode",
    "read_antigravity_quota_snapshot",
    "read_local_basalt_cap_config",
    "read_local_slot_cap_config",
    "read_rented_basalt_cap_config",
    "read_swap_hold",
    "resolve_active_local_model",
    "resolve_antigravity_spillover_threshold",
    "resolve_node_id",
    "select_quota_aware_spillover_chain",
    "set_swap_hold",
    "spillover_meta_fields",
]

# --- constants -----------------------------------------------------------------

ENGINE_MODE_QUALITY = "quality"
ENGINE_MODE_PERFORMANCE = "performance"

#: Concurrent local-Basalt Pups allowed by default (the RTX 5090 Slot 2 safe cap).
DEFAULT_LOCAL_BASALT_MAX_CONCURRENT = 4
#: Default per-role cap for local-Basalt Builder Pups (pup/worker).
DEFAULT_LOCAL_BASALT_MAX_BUILDERS = 2
#: Default per-role cap for local-Basalt Reviewer Pups (reviewer).
DEFAULT_LOCAL_BASALT_MAX_REVIEWERS = 2
#: Quality preset recommended profile (2B+1R within Basalt's 4-slot safe cap).
QUALITY_RECOMMENDED_CONCURRENT = 3
QUALITY_RECOMMENDED_BUILDERS = 2
QUALITY_RECOMMENDED_REVIEWERS = 1
#: Performance (vLLM) concurrent Pup defaults (5-6 concurrent Pups within --max-num-seqs 8).
DEFAULT_LOCAL_VLLM_MAX_CONCURRENT = 6
DEFAULT_LOCAL_VLLM_MAX_BUILDERS = 5
DEFAULT_LOCAL_VLLM_MAX_REVIEWERS = 2
#: Hard vLLM continuous-batching ceiling (--max-num-seqs 8).
VLLM_MAX_NUM_SEQS = 8
#: Engine context windows (tokens).
QUALITY_CONTEXT_WINDOW = 262144
PERFORMANCE_CONTEXT_WINDOW = 65536
#: Performance Mode (vLLM 64k) estimated-context safety-net threshold (tokens).
DEFAULT_VLLM_CONTEXT_GUARDRAIL_TOKENS = 48000
#: Baseline system prompt + tool-loop headroom added when estimating Pup context.
DEFAULT_TOOL_LOOP_OVERHEAD_TOKENS = 4000
#: Hard ceiling; anything higher is clamped down to this.
MAX_LOCAL_BASALT_CONCURRENT = 12
#: Default spillover model ahead of OpenRouter: Gemini 4 Helium ($0 Antigravity Plan credits).
DEFAULT_SPILLOVER_MODEL = "helium"
#: Fallback order: Helium ($0 Antigravity Plan while quota < threshold) -> OpenRouter chain.
DEFAULT_SPILLOVER_CHAIN = ("helium", "qwen4", "deepseek", "glm")
#: OpenRouter-only fallback chain used when Helium is skipped (quota >= threshold or agy unavailable).
DEFAULT_OPENROUTER_SPILLOVER_CHAIN = ("qwen4", "deepseek", "glm")
#: Default Antigravity 5h/7d utilization ceiling (%) at or above which Helium spillover is skipped.
DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT = 95.0
#: Sub-directory of ``runs/`` holding the slot lock files.
SLOTS_DIRNAME = ".local-basalt-slots"
#: Marker file inside ``SLOTS_DIRNAME`` holding new local Pup leases during engine swaps.
SWAP_HOLD_FILENAME = ".engine-swap-hold.json"
#: Maximum age (seconds) for a swap hold before it is treated as stale even if its owner PID is alive.
SWAP_HOLD_MAX_AGE_S = 900.0
#: A lock younger than this that is empty/unparseable is mid-write, not stale.
SLOT_WRITE_GRACE_S = 2.0
#: ``meta.json`` value of ``spillover_reason`` when the combined cap forced the spill.
SPILLOVER_REASON_CAP_REACHED = "local_basalt_cap_reached"
#: ``meta.json`` value of ``spillover_reason`` when the Builder cap forced queue/spill.
SPILLOVER_REASON_BUILDER_CAP_REACHED = "local_basalt_builder_cap_reached"
#: ``meta.json`` value of ``spillover_reason`` when the Reviewer cap forced fallback.
SPILLOVER_REASON_REVIEWER_CAP_REACHED = "local_basalt_reviewer_cap_reached"
#: ``meta.json`` value of ``spillover_reason`` when a Basalt <-> vLLM swap holds new leases.
SPILLOVER_REASON_ENGINE_SWAP_DRAINING = "local_engine_swap_draining"
#: ``meta.json`` value of ``spillover_reason`` when Performance (vLLM) burst cap forced spill.
SPILLOVER_REASON_VLLM_CAP_REACHED = "local_vllm_cap_reached"
#: ``meta.json`` value of ``spillover_reason`` when the 64k vLLM context guardrail routed to spillover.
SPILLOVER_REASON_VLLM_CONTEXT_GUARDRAIL = "vllm_context_guardrail_64k"

# --- per-node slot namespaces (wp-1j5.7, RFC-001 seam S8) ---------------------
# A Basalt-class *node* owns its own 4-slot pool (2 Builders + 2 Reviewers). The
# default node is the local RTX 5090 (``local-basalt``); ``rented-basalt`` is the
# opt-in second node from the $20 pilot and is **disabled by default**, so every
# existing workflow keeps exactly today's single-node behaviour.
NODE_ID_LOCAL = "local-basalt"
NODE_ID_RENTED = "rented-basalt"
#: Slot-lock directory per node; the local one (:data:`SLOTS_DIRNAME`) is unchanged.
RENTED_SLOTS_DIRNAME = ".rented-basalt-slots"
#: Default per-node caps for the rented node (mirror the local 2B/2R / 4 slots).
DEFAULT_RENTED_BASALT_MAX_CONCURRENT = 4
DEFAULT_RENTED_BASALT_MAX_BUILDERS = 2
DEFAULT_RENTED_BASALT_MAX_REVIEWERS = 2
#: ``meta.json`` ``spillover_reason`` values for the rented node (RFC seam S8).
SPILLOVER_REASON_RENTED_BASALT_CAP_REACHED = "rented_basalt_cap_reached"
SPILLOVER_REASON_RENTED_NODE_UNHEALTHY = "rented_node_unhealthy"
SPILLOVER_REASON_RENTED_BUDGET_EXHAUSTED = "rented_budget_exhausted"
SPILLOVER_REASON_RENTED_NODE_DISABLED = "rented_node_disabled"
#: The rented node's model route strings (``rented-basalt`` / ``rented-basalt/<alias>``).
_RENTED_BASALT_MODEL_NAMES = ("rented-basalt",)
_RENTED_BASALT_MODEL_PREFIXES = ("rented-basalt/",)

#: Reasons Helium was skipped in quota-aware spillover selection.
SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED = "antigravity_quota_exhausted"
SPILLOVER_SKIP_REASON_AGY_UNAVAILABLE = "agy_cli_unavailable"
SPILLOVER_SKIP_REASON_AUTH_EXPIRED = "antigravity_auth_expired"

#: Exclusive-create retries when every free slot name is lost to a race.
_ACQUIRE_MAX_ATTEMPTS = 6
#: Pause between those retries, seconds.
_ACQUIRE_RETRY_SLEEP_S = 0.01

_SLOT_LOCK_GLOB = "slot-*.lock"
_META_GLOB = "*.meta.json"
#: Top-level YAML keys accepted from a hand-edited ``wolfepack.config.yaml``.
_FLAT_KEY_RE = re.compile(r"[A-Za-z0-9_.-]+")

#: Exact Basalt model spellings, compared case-insensitively.
_BASALT_MODEL_NAMES = ("local-basalt", "qwen4-35b-a3b-nvfp4")
#: Basalt model prefixes (the alias map resolves local-basalt to ``basalt/...``).
_BASALT_MODEL_PREFIXES = ("basalt/",)
#: vLLM model spellings & prefixes.
_VLLM_MODEL_NAMES = ("local-vllm",)
_VLLM_MODEL_PREFIXES = ("vllm/",)

_ENGINE_MODE_ALIASES = {
    "quality": ENGINE_MODE_QUALITY,
    "basalt": ENGINE_MODE_QUALITY,
    "local-basalt": ENGINE_MODE_QUALITY,
    "performance": ENGINE_MODE_PERFORMANCE,
    "vllm": ENGINE_MODE_PERFORMANCE,
    "local-vllm": ENGINE_MODE_PERFORMANCE,
}

#: Text/code extensions eligible for file-size context estimation (skips binaries).
_CTX_FILE_EXTS = (
    ".py", ".html", ".htm", ".js", ".jsx", ".ts", ".tsx", ".go", ".md",
    ".json", ".yaml", ".yml", ".ps1", ".css", ".txt", ".sql", ".sh", ".toml",
)
_CTX_TOKEN_SPLIT_RE = re.compile(r"[\s`\"'()\[\]{}<>,;]+")
_CTX_LINE_RANGE_RE = re.compile(
    r"^(?P<path>.+?)(?:(?::(?P<l1>\d+)(?:-(?P<l2>\d+))?)|(?:#L(?P<h1>\d+)(?:-L?(?P<h2>\d+))?))?$",
    re.IGNORECASE,
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5

#: Serializes release() across threads (acquisition uses _ACQUIRE_LOCK + filesystem).
_RELEASE_LOCK = threading.RLock()
#: Serializes role-aware scan+claim inside one process.
_ACQUIRE_LOCK = threading.RLock()


# --- small helpers -------------------------------------------------------------


def normalize_slot_role(role: Any) -> str:
    """Map a Pup/CLI role onto its Basalt slot bucket: 'builder', 'reviewer', or ''."""
    if not isinstance(role, str):
        return ""
    low = role.strip().lower()
    if low == "reviewer":
        return "reviewer"
    if low in ("pup", "worker", "builder"):
        return "builder"
    return ""


def is_basalt_model(model: Any) -> bool:
    """True for an explicit or resolved local-Basalt model string.

    Matches ``local-basalt``, anything starting with ``basalt/`` and the bare
    NVFP4 quant name ``qwen4-35b-a3b-nvfp4``, ignoring case and padding.
    """
    if not isinstance(model, str):
        return False
    text = model.strip().lower()
    if not text:
        return False
    return text in _BASALT_MODEL_NAMES or text.startswith(_BASALT_MODEL_PREFIXES)


def is_vllm_model(model: Any) -> bool:
    """True for an explicit or resolved local-vLLM model string (``local-vllm`` or ``vllm/...``)."""
    if not isinstance(model, str):
        return False
    text = model.strip().lower()
    if not text:
        return False
    return text in _VLLM_MODEL_NAMES or text.startswith(_VLLM_MODEL_PREFIXES)


def is_local_gpu_model(model: Any) -> bool:
    """True for either single-GPU local engine route (``local-basalt`` or ``local-vllm``)."""
    return is_basalt_model(model) or is_vllm_model(model)


def is_rented_basalt_model(model: Any) -> bool:
    """True for the opt-in rented-node route (``rented-basalt`` or ``rented-basalt/<alias>``).

    The rented node (wp-1j5.7) is a Basalt-class endpoint reached over the WAN;
    it is never a *local* GPU model, so it must not match :func:`is_basalt_model`
    (that would let it consume local RTX 5090 slots).
    """
    if not isinstance(model, str):
        return False
    text = model.strip().lower()
    if not text:
        return False
    return text in _RENTED_BASALT_MODEL_NAMES or text.startswith(_RENTED_BASALT_MODEL_PREFIXES)


def is_basalt_class_model(model: Any) -> bool:
    """True for either Basalt node (local RTX 5090 or the opt-in rented node)."""
    return is_basalt_model(model) or is_rented_basalt_model(model)


def resolve_node_id(model: Any = None, node_id: Any = None) -> str:
    """Resolve the node namespace for a slot request.

    An explicit ``node_id`` wins; otherwise the model string decides
    (``rented-basalt*`` -> :data:`NODE_ID_RENTED`, everything else ->
    :data:`NODE_ID_LOCAL`). Unknown values fall back to the local node so a
    typo can never silently open the rented pool.
    """
    if isinstance(node_id, str) and node_id.strip():
        candidate = node_id.strip().lower()
        if candidate == NODE_ID_RENTED:
            return NODE_ID_RENTED
        if candidate == NODE_ID_LOCAL:
            return NODE_ID_LOCAL
    return NODE_ID_RENTED if is_rented_basalt_model(model) else NODE_ID_LOCAL


def node_slots_dirname(node_id: Any = None) -> str:
    """Slot-lock directory name for ``node_id`` (local keeps :data:`SLOTS_DIRNAME`)."""
    return RENTED_SLOTS_DIRNAME if resolve_node_id(node_id=node_id) == NODE_ID_RENTED else SLOTS_DIRNAME


def default_engine_mode_state_path(env: Mapping[str, str] | None = None) -> pathlib.Path:
    """Engine mode state file path, overridable via ``WOLFEPACK_ENGINE_MODE_STATE_FILE``."""
    environ = os.environ if env is None else env
    raw = str(environ.get("WOLFEPACK_ENGINE_MODE_STATE_FILE", "") or "").strip()
    if raw:
        return pathlib.Path(raw)
    return pathlib.Path.home() / ".wolfepack" / "engine-mode-state.json"


def read_active_engine_mode(
    *,
    env: Mapping[str, str] | None = None,
    state_path: Any = None,
) -> tuple[str, bool]:
    """Read active local GPU engine preset from ``engine-mode-state.json``.

    Returns ``(mode, explicit)`` where ``mode`` is ``"quality"`` or
    ``"performance"``, and ``explicit`` is ``True`` iff a valid state file was
    present on disk. Missing/unreadable files safely default to ``("quality", False)``.
    """
    path = (
        pathlib.Path(state_path)
        if state_path is not None
        else default_engine_mode_state_path(env=env)
    )
    data = _read_json_dict(path)
    if not data:
        return ENGINE_MODE_QUALITY, False
    raw_mode = str(data.get("mode") or "").strip().lower()
    resolved = _ENGINE_MODE_ALIASES.get(raw_mode)
    if resolved:
        return resolved, True
    return ENGINE_MODE_QUALITY, False


def resolve_active_local_model(
    requested_model: Any,
    *,
    engine_mode: str | None = None,
    engine_mode_explicit: bool | None = None,
    max_concurrent: int | None = None,
    force_model: bool = False,
    env: Mapping[str, str] | None = None,
    state_path: Any = None,
) -> tuple[str, bool, str]:
    """Dynamically flip a local GPU route to match the active engine preset.

    Returns ``(effective_model, flipped, notice)``.
    - In ``performance`` mode, ``local-basalt`` flips to ``local-vllm``.
    - In explicitly-persisted ``quality`` mode, ``local-vllm`` flips to ``local-basalt``.
    - ``force_model=True`` or non-local models pass through untouched.
    """
    req = str(requested_model or "").strip()
    if not req or force_model or not is_local_gpu_model(req):
        return req, False, ""

    if engine_mode is None:
        eff_mode, explicit = read_active_engine_mode(env=env, state_path=state_path)
    else:
        eff_mode = _ENGINE_MODE_ALIASES.get(str(engine_mode).strip().lower(), ENGINE_MODE_QUALITY)
        explicit = True if engine_mode_explicit is None else bool(engine_mode_explicit)

    if eff_mode == ENGINE_MODE_PERFORMANCE and is_basalt_model(req):
        eff_cap = (
            _clamp_vllm_cap(max_concurrent)
            if max_concurrent is not None
            else read_local_basalt_cap_config(
                engine_mode=ENGINE_MODE_PERFORMANCE, env=env
            )["max_concurrent"]
        )
        return (
            "local-vllm",
            True,
            "[engine-mode] Performance (vLLM) preset is active; routing %s -> local-vllm (64k ctx, cap %d/%d seqs)."
            % (req, eff_cap, VLLM_MAX_NUM_SEQS),
        )
    if eff_mode == ENGINE_MODE_QUALITY and explicit and is_vllm_model(req):
        eff_cap = (
            _clamp_cap(max_concurrent)
            if max_concurrent is not None
            else read_local_basalt_cap_config(
                engine_mode=ENGINE_MODE_QUALITY, env=env
            )["max_concurrent"]
        )
        return (
            "local-basalt",
            True,
            "[engine-mode] Quality (Basalt) preset is active; routing %s -> local-basalt (256k ctx, cap %d)."
            % (req, eff_cap),
        )
    return req, False, ""


def is_helium_model(model: Any) -> bool:
    """True for Gemini 4 Helium alias/model spellings (case-insensitive)."""
    if not isinstance(model, str):
        return False
    text = model.strip().lower()
    if not text:
        return False
    return (
        text in ("helium", "gemini-helium", "antigravity-helium")
        or text.startswith("gemini-helium-")
    )


def is_pid_alive(pid: Any) -> bool:
    """True while the process for ``pid`` still runs; never spawns a subprocess.

    Windows uses ``OpenProcess`` + ``GetExitCodeProcess == STILL_ACTIVE``; a
    denied handle means the process exists under another account, so it counts
    as alive. Unix uses the ``os.kill(pid, 0)`` probe.
    """
    try:
        pid_value = int(pid)
    except (TypeError, ValueError):
        return False
    if isinstance(pid, bool) or pid_value <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid_value, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_exit_code.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
    except (AttributeError, OSError):
        return False
    handle = open_process(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_value)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_uint32()
        if not get_exit_code(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        close_handle(handle)


def _utc_now_iso_ms() -> str:
    """UTC timestamp with millisecond precision, e.g. ``2026-12-20T07:00:00.000Z``."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _claude_home_dir(claude_home: Any = None) -> pathlib.Path:
    if claude_home is not None:
        return pathlib.Path(claude_home)
    return pathlib.Path.home() / ".claude"


def default_repo_root() -> pathlib.Path:
    """The wolfepack repo root this module ships inside (``<repo>/packages/wolfeden``)."""
    return pathlib.Path(__file__).resolve().parents[2]


def default_fleet_policy_path(
    claude_home: Any = None, env: Mapping[str, str] | None = None
) -> pathlib.Path:
    """Fleet policy path: ``$WOLFEPACK_FLEET_POLICY_FILE``, else ``~/.claude/...``."""
    environ = os.environ if env is None else env
    raw = str(environ.get("WOLFEPACK_FLEET_POLICY_FILE", "") or "").strip()
    if raw:
        return pathlib.Path(raw)
    return _claude_home_dir(claude_home) / "wolfeden-fleet-policy.json"


def default_antigravity_quota_path(
    claude_home: Any = None, env: Mapping[str, str] | None = None
) -> pathlib.Path:
    """Antigravity quota cache path: ``$WOLFEPACK_ANTIGRAVITY_QUOTA_FILE``, else ``~/.claude/...``."""
    environ = os.environ if env is None else env
    raw = str(environ.get("WOLFEPACK_ANTIGRAVITY_QUOTA_FILE", "") or "").strip()
    if raw:
        return pathlib.Path(raw)
    return _claude_home_dir(claude_home) / "wolfeden-antigravity-quota.json"


def _coerce_pct(value: Any) -> float | None:
    """Coerce a percentage scalar to a finite float in [0, 100], else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return max(0.0, min(100.0, num))


def _coerce_threshold_pct(value: Any) -> float | None:
    num = _coerce_pct(value)
    if num is None or num <= 0.0:
        return None
    return max(1.0, min(100.0, num))


def _clamp_cap(value: Any) -> int:
    """Coerce ``value`` to the cap range, falling back to the default."""
    num = _coerce_cap(value)
    if num is None:
        num = DEFAULT_LOCAL_BASALT_MAX_CONCURRENT
    return max(1, min(MAX_LOCAL_BASALT_CONCURRENT, num))


def _coerce_cap(value: Any) -> int | None:
    """Best-effort positive int for a cap setting; ``None`` when non-positive or invalid."""
    if value is None or isinstance(value, bool):
        return None
    num: int | None = None
    if isinstance(value, int):
        num = value
    elif isinstance(value, float):
        num = int(value) if value.is_integer() else None
    elif isinstance(value, str):
        text = value.strip().strip("'\"")
        if not text:
            return None
        try:
            num = int(text)
        except ValueError:
            return None
    if num is None or num <= 0:
        return None
    return num


def _coerce_bool(value: Any) -> bool | None:
    """Best-effort bool for a TOML/YAML/JSON scalar; ``None`` when unreadable."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0"):
            return False
    return None


def _coerce_model(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _coerce_chain(value: Any) -> list[str] | None:
    """Deduplicated list of non-empty model ids, or ``None`` when unusable."""
    if not isinstance(value, (list, tuple)):
        return None
    out: list[str] = []
    for item in value:
        token = _coerce_model(item)
        if token and token not in out:
            out.append(token)
    return out or None


def _strip_inline_comment(text: str) -> str:
    stripped = text.strip()
    if stripped[:1] in ("'", '"'):
        end = stripped.find(stripped[0], 1)
        if end > 0:
            return stripped[: end + 1]
    idx = text.find("#")
    return text if idx < 0 else text[:idx]


def _parse_flat_yaml(text: str) -> dict[str, str]:
    """Parse a flat top-level ``key: value`` YAML document, stdlib-only.

    Comments, blank lines, quoted scalars and document markers are handled;
    nested blocks and list items are skipped (never a top-level setting).
    """
    result: dict[str, str] = {}
    if not isinstance(text, str):
        return result
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        if line[:1] in (" ", "\t") or stripped.startswith("- "):
            continue
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        if not key or not _FLAT_KEY_RE.match(key):
            continue
        value = _strip_inline_comment(rest).strip()
        if not value:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
        result.setdefault(key, value)
    return result


def _read_json_dict(path: pathlib.Path) -> dict[str, Any]:
    """Read a JSON object; any missing/corrupt/non-object file yields ``{}``."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_flat_yaml(path: pathlib.Path) -> dict[str, str]:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return _parse_flat_yaml(fh.read())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


# --- cap configuration ---------------------------------------------------------


def _clamp_vllm_cap(value: Any, default: int = DEFAULT_LOCAL_VLLM_MAX_CONCURRENT) -> int:
    num = _coerce_cap(value)
    if num is None:
        num = default
    return max(1, min(VLLM_MAX_NUM_SEQS, num))


def read_local_basalt_cap_config(
    *,
    claude_home: Any = None,
    repo_root: Any = None,
    wolfeden_cfg: Mapping[str, Any] | None = None,
    fleet_policy_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    engine_mode: str | None = None,
    engine_mode_state_path: Any = None,
) -> dict[str, Any]:
    """Resolve the dynamic local GPU slot cap settings, lowest precedence first.

    Adapts automatically to the active local GPU engine preset:
    - ``quality`` (``local-basalt``, 256k ctx): 2B+1R recommended / 4-slot safe
      cap + active plan spillover.
    - ``performance`` (``local-vllm``, 64k ctx): 5-6 concurrent Pups (default 6
      total, 5B+2R within ``--max-num-seqs 8``) + optional burst spillover.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    home = _claude_home_dir(claude_home)
    repo = pathlib.Path(repo_root) if repo_root is not None else default_repo_root()

    if engine_mode is None:
        eff_mode, mode_explicit = read_active_engine_mode(
            env=environ, state_path=engine_mode_state_path
        )
    else:
        eff_mode = _ENGINE_MODE_ALIASES.get(str(engine_mode).strip().lower(), ENGINE_MODE_QUALITY)
        mode_explicit = True

    is_perf = eff_mode == ENGINE_MODE_PERFORMANCE

    cfg: dict[str, Any] = {
        "engine_mode": eff_mode,
        "engine_mode_explicit": bool(mode_explicit),
        "active_local_model": "local-vllm" if is_perf else "local-basalt",
        "context_window": PERFORMANCE_CONTEXT_WINDOW if is_perf else QUALITY_CONTEXT_WINDOW,
        "context_guardrail_tokens": DEFAULT_VLLM_CONTEXT_GUARDRAIL_TOKENS if is_perf else None,
        "max_num_seqs": VLLM_MAX_NUM_SEQS if is_perf else None,
        "preset_profile": "5-6 Pups (max-num-seqs 8)" if is_perf else "2B+1R",
        "spillover_strategy": "optional_burst" if is_perf else "active_plan",
        "max_concurrent": DEFAULT_LOCAL_VLLM_MAX_CONCURRENT if is_perf else DEFAULT_LOCAL_BASALT_MAX_CONCURRENT,
        "max_builders": DEFAULT_LOCAL_VLLM_MAX_BUILDERS if is_perf else DEFAULT_LOCAL_BASALT_MAX_BUILDERS,
        "max_reviewers": DEFAULT_LOCAL_VLLM_MAX_REVIEWERS if is_perf else DEFAULT_LOCAL_BASALT_MAX_REVIEWERS,
        "allow_openrouter_spillover": True,
        "builder_spillover_policy": "spillover" if is_perf else "queue",
        "spillover_model": DEFAULT_SPILLOVER_MODEL,
        "spillover_chain": list(DEFAULT_SPILLOVER_CHAIN),
        "antigravity_spillover_max_pct": DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT,
        "source": "default",
    }

    # 2. wolfepack.config.yaml: the user's file, then the project's (which wins).
    for yaml_path in (home / "wolfepack.config.yaml", repo / "wolfepack.config.yaml"):
        fields = _read_flat_yaml(yaml_path)
        if not fields:
            continue
        lowered = {str(key).strip().lower(): value for key, value in fields.items()}
        if is_perf:
            for key in ("local_vllm_max_concurrent_pups", "max_local_vllm_pups", "vllm_pup_cap"):
                if key not in lowered:
                    continue
                cap = _coerce_cap(lowered[key])
                if cap is not None:
                    cfg["max_concurrent"] = _clamp_vllm_cap(cap)
                    cfg["source"] = "wolfepack.config.yaml"
                    break
            for key in ("local_vllm_max_builders", "max_vllm_builders"):
                if key not in lowered:
                    continue
                cap = _coerce_cap(lowered[key])
                if cap is not None:
                    cfg["max_builders"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_BUILDERS)
                    break
            for key in ("local_vllm_max_reviewers", "max_vllm_reviewers"):
                if key not in lowered:
                    continue
                cap = _coerce_cap(lowered[key])
                if cap is not None:
                    cfg["max_reviewers"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_REVIEWERS)
                    break
        else:
            for key in ("local_basalt_max_concurrent_pups", "max_local_basalt_pups"):
                if key not in lowered:
                    continue
                cap = _coerce_cap(lowered[key])
                if cap is not None:
                    cfg["max_concurrent"] = _clamp_cap(cap)
                    cfg["source"] = "wolfepack.config.yaml"
                    break
            for key in ("local_basalt_max_builders", "max_basalt_builders"):
                if key not in lowered:
                    continue
                cap = _coerce_cap(lowered[key])
                if cap is not None:
                    cfg["max_builders"] = _clamp_cap(cap)
                    break
            for key in ("local_basalt_max_reviewers", "max_basalt_reviewers"):
                if key not in lowered:
                    continue
                cap = _coerce_cap(lowered[key])
                if cap is not None:
                    cfg["max_reviewers"] = _clamp_cap(cap)
                    break

    # 3. ~/.claude/wolfeden.json
    wolfeden = (
        wolfeden_cfg if wolfeden_cfg is not None else _read_json_dict(home / "wolfeden.json")
    )
    if isinstance(wolfeden, Mapping):
        if is_perf:
            for key in ("local_vllm_max_concurrent_pups", "max_local_vllm_pups", "vllm_pup_cap"):
                if key not in wolfeden:
                    continue
                cap = _coerce_cap(wolfeden[key])
                if cap is not None:
                    cfg["max_concurrent"] = _clamp_vllm_cap(cap)
                    cfg["source"] = "wolfeden.json"
                    break
            for key in ("max_vllm_builders", "local_vllm_max_builders"):
                if key not in wolfeden:
                    continue
                cap = _coerce_cap(wolfeden[key])
                if cap is not None:
                    cfg["max_builders"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_BUILDERS)
                    break
            for key in ("max_vllm_reviewers", "local_vllm_max_reviewers"):
                if key not in wolfeden:
                    continue
                cap = _coerce_cap(wolfeden[key])
                if cap is not None:
                    cfg["max_reviewers"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_REVIEWERS)
                    break
        else:
            for key in ("local_basalt_max_concurrent_pups", "max_local_basalt_pups", "basalt_pup_cap"):
                if key not in wolfeden:
                    continue
                cap = _coerce_cap(wolfeden[key])
                if cap is not None:
                    cfg["max_concurrent"] = _clamp_cap(cap)
                    cfg["source"] = "wolfeden.json"
                    break
            for key in ("max_basalt_builders", "local_basalt_max_builders"):
                if key not in wolfeden:
                    continue
                cap = _coerce_cap(wolfeden[key])
                if cap is not None:
                    cfg["max_builders"] = _clamp_cap(cap)
                    break
            for key in ("max_basalt_reviewers", "local_basalt_max_reviewers"):
                if key not in wolfeden:
                    continue
                cap = _coerce_cap(wolfeden[key])
                if cap is not None:
                    cfg["max_reviewers"] = _clamp_cap(cap)
                    break

    # 4. Fleet policy (the only layer that also carries the spillover settings).
    policy = (
        fleet_policy_cfg
        if fleet_policy_cfg is not None
        else _read_json_dict(default_fleet_policy_path(home, environ))
    )
    if isinstance(policy, Mapping) and policy:
        if is_perf:
            if "vllm_pup_cap" in policy:
                cap = _coerce_cap(policy["vllm_pup_cap"])
                if cap is not None:
                    cfg["max_concurrent"] = _clamp_vllm_cap(cap)
                    cfg["source"] = "fleet_policy"
            if "max_vllm_builders" in policy:
                cap = _coerce_cap(policy["max_vllm_builders"])
                if cap is not None:
                    cfg["max_builders"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_BUILDERS)
            if "max_vllm_reviewers" in policy:
                cap = _coerce_cap(policy["max_vllm_reviewers"])
                if cap is not None:
                    cfg["max_reviewers"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_REVIEWERS)
        else:
            if "basalt_pup_cap" in policy:
                cap = _coerce_cap(policy["basalt_pup_cap"])
                if cap is not None:
                    cfg["max_concurrent"] = _clamp_cap(cap)
                    cfg["source"] = "fleet_policy"
            if "max_basalt_builders" in policy:
                cap = _coerce_cap(policy["max_basalt_builders"])
                if cap is not None:
                    cfg["max_builders"] = _clamp_cap(cap)
            if "max_basalt_reviewers" in policy:
                cap = _coerce_cap(policy["max_basalt_reviewers"])
                if cap is not None:
                    cfg["max_reviewers"] = _clamp_cap(cap)
        if "allow_openrouter_spillover" in policy:
            allow = _coerce_bool(policy["allow_openrouter_spillover"])
            if allow is not None:
                cfg["allow_openrouter_spillover"] = allow
        bsp = policy.get("builder_spillover_policy")
        if not is_perf and isinstance(bsp, str) and bsp.strip().lower() in ("queue", "spillover"):
            cfg["builder_spillover_policy"] = bsp.strip().lower()
        model = _coerce_model(policy.get("spillover_model"))
        if model:
            cfg["spillover_model"] = model
        chain = _coerce_chain(policy.get("spillover_chain"))
        if chain:
            cfg["spillover_chain"] = chain
        agy_max_pct = _coerce_threshold_pct(policy.get("antigravity_spillover_max_pct"))
        if agy_max_pct is not None:
            cfg["antigravity_spillover_max_pct"] = agy_max_pct

    # 5. Environment variables (highest precedence).
    if is_perf:
        for var in ("WOLFE_LOCAL_VLLM_MAX_CONCURRENT", "LOCAL_VLLM_MAX_CONCURRENT_PUPS"):
            if var not in environ:
                continue
            cap = _coerce_cap(environ.get(var))
            if cap is not None:
                cfg["max_concurrent"] = _clamp_vllm_cap(cap)
                cfg["source"] = "env"
                break
        if "WOLFE_LOCAL_VLLM_MAX_BUILDERS" in environ:
            cap = _coerce_cap(environ.get("WOLFE_LOCAL_VLLM_MAX_BUILDERS"))
            if cap is not None:
                cfg["max_builders"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_BUILDERS)
        if "WOLFE_LOCAL_VLLM_MAX_REVIEWERS" in environ:
            cap = _coerce_cap(environ.get("WOLFE_LOCAL_VLLM_MAX_REVIEWERS"))
            if cap is not None:
                cfg["max_reviewers"] = _clamp_vllm_cap(cap, DEFAULT_LOCAL_VLLM_MAX_REVIEWERS)
        if "WOLFE_VLLM_CTX_GUARDRAIL_TOKENS" in environ:
            thr = _coerce_cap(environ.get("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS"))
            if thr is not None:
                cfg["context_guardrail_tokens"] = max(1000, min(PERFORMANCE_CONTEXT_WINDOW, thr))
    else:
        for var in ("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "LOCAL_BASALT_MAX_CONCURRENT_PUPS"):
            if var not in environ:
                continue
            cap = _coerce_cap(environ.get(var))
            if cap is not None:
                cfg["max_concurrent"] = _clamp_cap(cap)
                cfg["source"] = "env"
                break
        if "WOLFE_LOCAL_BASALT_MAX_BUILDERS" in environ:
            cap = _coerce_cap(environ.get("WOLFE_LOCAL_BASALT_MAX_BUILDERS"))
            if cap is not None:
                cfg["max_builders"] = _clamp_cap(cap)
        if "WOLFE_LOCAL_BASALT_MAX_REVIEWERS" in environ:
            cap = _coerce_cap(environ.get("WOLFE_LOCAL_BASALT_MAX_REVIEWERS"))
            if cap is not None:
                cfg["max_reviewers"] = _clamp_cap(cap)
    if "WOLFE_LOCAL_BASALT_SPILLOVER_MODEL" in environ:
        model = _coerce_model(environ.get("WOLFE_LOCAL_BASALT_SPILLOVER_MODEL"))
        if model:
            cfg["spillover_model"] = model
    if "WOLFE_LOCAL_BASALT_SPILLOVER_CHAIN" in environ:
        raw_chain = str(environ.get("WOLFE_LOCAL_BASALT_SPILLOVER_CHAIN") or "").strip()
        if raw_chain:
            parts = [part.strip() for part in raw_chain.split(",") if part.strip()]
            chain = _coerce_chain(parts)
            if chain:
                cfg["spillover_chain"] = chain
    if "ANTIGRAVITY_SPILLOVER_MAX_PCT" in environ:
        agy_max_pct = _coerce_threshold_pct(environ.get("ANTIGRAVITY_SPILLOVER_MAX_PCT"))
        if agy_max_pct is not None:
            cfg["antigravity_spillover_max_pct"] = agy_max_pct

    return cfg


read_local_slot_cap_config = read_local_basalt_cap_config


def read_rented_basalt_cap_config(
    *,
    claude_home: Any = None,
    repo_root: Any = None,
    wolfeden_cfg: Mapping[str, Any] | None = None,
    fleet_policy_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve the opt-in rented-node slot caps (wp-1j5.7, RFC-001 seam S8).

    The rented node is a **second, isolated** 4-slot Basalt-class pool beside the
    local RTX 5090. It is disabled by default: ``enabled`` is ``False`` unless the
    fleet policy (or ``WOLFEPACK_RENTED_BASALT_ENABLED``) explicitly turns it on,
    so every existing workflow keeps exactly today's single-node behaviour. The
    *global* ``max_total_active_agents`` ceiling is a separate fleet-planner
    concern and is never raised here.

    Precedence (lowest first): defaults -> ``wolfepack.config.yaml`` (user, then
    project) -> ``wolfeden.json`` -> fleet policy -> environment.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    home = _claude_home_dir(claude_home)
    repo = pathlib.Path(repo_root) if repo_root is not None else default_repo_root()

    cfg: dict[str, Any] = {
        "node_id": NODE_ID_RENTED,
        "enabled": False,
        "max_concurrent": DEFAULT_RENTED_BASALT_MAX_CONCURRENT,
        "max_builders": DEFAULT_RENTED_BASALT_MAX_BUILDERS,
        "max_reviewers": DEFAULT_RENTED_BASALT_MAX_REVIEWERS,
        "slots_dirname": RENTED_SLOTS_DIRNAME,
        "source": "default",
    }

    def _apply(source: str, mapping: Mapping[str, Any]) -> None:
        """Fold one config layer's rented-node keys onto ``cfg`` (absent keys skip)."""
        # ``rented_node_policy`` is the canonical fleet-policy surface (off by
        # default); ``rented_basalt_enabled`` is the boolean alias accepted in the
        # hand-edited YAML layers, where a policy string reads poorly.
        # wp-1j5.10: the value goes through the one conservative parser
        # (``fleet_planner.normalize_rented_node_policy``) — a present-but-garbled
        # policy reads as "off" (fail closed) instead of being skipped and
        # deferring to a lower layer that might say "on".
        if "rented_node_policy" in mapping:
            policy = fleet_planner.normalize_rented_node_policy(mapping["rented_node_policy"])
            cfg["enabled"] = policy != "off"
            cfg["source"] = source
        if "rented_basalt_enabled" in mapping:
            enabled = _coerce_bool(mapping["rented_basalt_enabled"])
            if enabled is not None:
                cfg["enabled"] = enabled
                cfg["source"] = source
        for key, dest in (
            ("rented_basalt_pup_cap", "max_concurrent"),
            ("rented_basalt_max_concurrent_pups", "max_concurrent"),
            ("rented_basalt_max_builders", "max_builders"),
            ("rented_basalt_max_reviewers", "max_reviewers"),
        ):
            if key in mapping:
                cap = _coerce_cap(mapping[key])
                if cap is not None:
                    cfg[dest] = cap
                    cfg["source"] = source

    # 2. wolfepack.config.yaml: the user's file, then the project's (which wins).
    for yaml_path in (home / "wolfepack.config.yaml", repo / "wolfepack.config.yaml"):
        fields = _read_flat_yaml(yaml_path)
        if not fields:
            continue
        lowered = {str(key).strip().lower(): value for key, value in fields.items()}
        _apply("wolfepack.config.yaml", lowered)

    # 3. ~/.claude/wolfeden.json
    wolfeden = wolfeden_cfg if wolfeden_cfg is not None else _read_json_dict(home / "wolfeden.json")
    if isinstance(wolfeden, Mapping):
        _apply("wolfeden.json", wolfeden)

    # 4. Fleet policy (the surface the planner and WolfeDen both read).
    policy = (
        fleet_policy_cfg
        if fleet_policy_cfg is not None
        else _read_json_dict(default_fleet_policy_path(home, environ))
    )
    if isinstance(policy, Mapping) and policy:
        _apply("fleet_policy", policy)

    # 5. Environment variables (highest precedence).
    if "WOLFEPACK_RENTED_NODE_POLICY" in environ:
        # wp-1j5.10: presence means this layer is speaking — a blank or garbled
        # env value reads as "off" (fail closed) instead of silently deferring
        # to a lower layer that might say "on".
        policy = fleet_planner.normalize_rented_node_policy(environ.get("WOLFEPACK_RENTED_NODE_POLICY"))
        cfg["enabled"] = policy != "off"
        cfg["source"] = "env"
    if "WOLFEPACK_RENTED_BASALT_ENABLED" in environ:
        enabled = _coerce_bool(environ.get("WOLFEPACK_RENTED_BASALT_ENABLED"))
        if enabled is not None:
            cfg["enabled"] = enabled
            cfg["source"] = "env"
    for var, dest in (
        ("WOLFE_RENTED_BASALT_MAX_CONCURRENT", "max_concurrent"),
        ("WOLFE_RENTED_BASALT_MAX_BUILDERS", "max_builders"),
        ("WOLFE_RENTED_BASALT_MAX_REVIEWERS", "max_reviewers"),
    ):
        if var in environ:
            cap = _coerce_cap(environ.get(var))
            if cap is not None:
                cfg[dest] = cap
                cfg["source"] = "env"

    # The rented pool can never exceed the safe per-node 4-slot envelope — the
    # clamp is the *rented* default, not the 12-slot local ceiling (M1: clamping
    # at MAX_LOCAL_BASALT_CONCURRENT would let env/YAML quietly widen the rented
    # pool past its envelope) — and the role caps can never exceed the node
    # total (mirrors the local 2B/2R <= 4 rule).
    cfg["max_concurrent"] = max(1, min(DEFAULT_RENTED_BASALT_MAX_CONCURRENT, cfg["max_concurrent"]))
    cfg["max_builders"] = max(1, min(cfg["max_concurrent"], cfg["max_builders"]))
    cfg["max_reviewers"] = max(1, min(cfg["max_concurrent"], cfg["max_reviewers"]))
    return cfg


def resolve_antigravity_spillover_threshold(
    cfg: Mapping[str, Any] | None = None, *, env: Mapping[str, str] | None = None
) -> float:
    """Resolve the Antigravity quota ceiling (%) for Helium spillover (default 95%)."""
    environ: Mapping[str, str] = os.environ if env is None else env
    env_pct = _coerce_threshold_pct(environ.get("ANTIGRAVITY_SPILLOVER_MAX_PCT"))
    if env_pct is not None:
        return env_pct
    if isinstance(cfg, Mapping):
        cfg_pct = _coerce_threshold_pct(cfg.get("antigravity_spillover_max_pct"))
        if cfg_pct is not None:
            return cfg_pct
    return DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT


def read_antigravity_quota_snapshot(
    *, claude_home: Any = None, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Read the cached WolfeDen Antigravity quota snapshot (pure disk read, never fails)."""
    path = default_antigravity_quota_path(claude_home, env)
    raw = _read_json_dict(path)
    if not raw:
        return {
            "available": False,
            "five_hour_pct": None,
            "seven_day_pct": None,
            "max_pct": None,
            "auth_expired": False,
            "source": None,
        }
    five_h = _coerce_pct(raw.get("five_hour_pct"))
    if five_h is None:
        rem_5h = _coerce_pct(raw.get("five_hour_remaining_pct"))
        if rem_5h is not None:
            five_h = round(max(0.0, min(100.0, 100.0 - rem_5h)), 2)
    seven_d = _coerce_pct(raw.get("seven_day_pct"))
    if seven_d is None:
        rem_7d = _coerce_pct(raw.get("seven_day_remaining_pct"))
        if rem_7d is not None:
            seven_d = round(max(0.0, min(100.0, 100.0 - rem_7d)), 2)
    pcts = [p for p in (five_h, seven_d) if p is not None]
    max_pct = max(pcts) if pcts else None
    auth_expired = bool(raw.get("auth_expired"))
    return {
        "available": max_pct is not None or auth_expired,
        "five_hour_pct": five_h,
        "seven_day_pct": seven_d,
        "max_pct": max_pct,
        "auth_expired": auth_expired,
        "source": raw.get("source"),
    }


def _find_agy_cli_available(env: Mapping[str, str]) -> bool:
    disable = str(env.get("WOLFE_AGY_DISABLE", "") or "").strip().lower()
    if disable in ("1", "true", "yes"):
        return False
    override = str(env.get("WOLFE_AGY_BIN", "") or "").strip()
    if override:
        return pathlib.Path(override).is_file()
    try:
        import shutil

        if shutil.which("agy"):
            return True
    except Exception:
        pass
    cands: list[pathlib.Path] = []
    if os.name == "nt":
        local_app = pathlib.Path(
            env.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local")
        )
        cands.extend([
            local_app / "agy" / "bin" / "agy.exe",
            local_app / "agy" / "bin" / "agy.cmd",
        ])
    cands.extend([
        pathlib.Path.home() / ".local" / "bin" / "agy",
        pathlib.Path("/usr/local/bin/agy"),
    ])
    return any(c.is_file() for c in cands)


def evaluate_helium_spillover_gate(
    *,
    antigravity_quota_pct: float | None = None,
    quota_snapshot: Mapping[str, Any] | None = None,
    threshold_pct: float | None = None,
    agy_available: bool | None = None,
    low_spend_exhausted_platforms: Any = None,
    claude_home: Any = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check whether Gemini 4 Helium is eligible for local-basalt spillover.

    Skips Helium cleanly when:
    - ``agy`` CLI is unavailable (or disabled via ``WOLFE_AGY_DISABLE=1``),
    - Antigravity is marked exhausted in ``low_spend_exhausted_platforms``,
    - Cached Antigravity quota marks ``auth_expired: true``, or
    - Antigravity 5h/7d utilization ``>= threshold_pct`` (default 95%).
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    eff_threshold = (
        _coerce_threshold_pct(threshold_pct)
        if threshold_pct is not None
        else resolve_antigravity_spillover_threshold(env=environ)
    )
    if eff_threshold is None:
        eff_threshold = DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT

    cli_ok = bool(agy_available) if agy_available is not None else _find_agy_cli_available(environ)
    if not cli_ok:
        return {
            "eligible": False,
            "reason": SPILLOVER_SKIP_REASON_AGY_UNAVAILABLE,
            "quota_pct": None,
            "threshold_pct": eff_threshold,
            "agy_available": False,
        }

    if isinstance(low_spend_exhausted_platforms, (list, tuple, set)):
        exhausted_low = {str(p).strip().lower() for p in low_spend_exhausted_platforms}
        if "antigravity" in exhausted_low:
            return {
                "eligible": False,
                "reason": SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED,
                "quota_pct": 100.0,
                "threshold_pct": eff_threshold,
                "agy_available": True,
            }

    used_pct = _coerce_pct(antigravity_quota_pct)
    if used_pct is None and "WOLFE_ANTIGRAVITY_QUOTA_PCT" in environ:
        used_pct = _coerce_pct(environ.get("WOLFE_ANTIGRAVITY_QUOTA_PCT"))

    snap = (
        dict(quota_snapshot)
        if isinstance(quota_snapshot, Mapping)
        else (read_antigravity_quota_snapshot(claude_home=claude_home, env=environ) if used_pct is None else {})
    )
    if bool(snap.get("auth_expired")):
        return {
            "eligible": False,
            "reason": SPILLOVER_SKIP_REASON_AUTH_EXPIRED,
            "quota_pct": used_pct if used_pct is not None else _coerce_pct(snap.get("max_pct")),
            "threshold_pct": eff_threshold,
            "agy_available": True,
        }
    if used_pct is None:
        pcts = [
            p
            for p in (
                _coerce_pct(snap.get("max_pct")),
                _coerce_pct(snap.get("five_hour_pct")),
                _coerce_pct(snap.get("seven_day_pct")),
            )
            if p is not None
        ]
        if not pcts:
            for rem_key in ("five_hour_remaining_pct", "seven_day_remaining_pct"):
                rem = _coerce_pct(snap.get(rem_key))
                if rem is not None:
                    pcts.append(round(max(0.0, min(100.0, 100.0 - rem)), 2))
        if pcts:
            used_pct = max(pcts)

    if used_pct is not None and used_pct >= eff_threshold:
        return {
            "eligible": False,
            "reason": SPILLOVER_SKIP_REASON_QUOTA_EXHAUSTED,
            "quota_pct": used_pct,
            "threshold_pct": eff_threshold,
            "agy_available": True,
        }

    return {
        "eligible": True,
        "reason": "",
        "quota_pct": used_pct,
        "threshold_pct": eff_threshold,
        "agy_available": True,
    }


def select_quota_aware_spillover_chain(
    cfg: Mapping[str, Any] | None = None,
    *,
    antigravity_quota_pct: float | None = None,
    quota_snapshot: Mapping[str, Any] | None = None,
    threshold_pct: float | None = None,
    agy_available: bool | None = None,
    low_spend_exhausted_platforms: Any = None,
    claude_home: Any = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Filter ``effective_spillover_chain`` with the Antigravity quota & CLI gate.

    When Helium is ineligible (Antigravity quota ``>= threshold_pct`` or ``agy``
    CLI unavailable), Helium entries are skipped cleanly and OpenRouter
    (``qwen4 -> deepseek -> glm``) takes over with skip telemetry recorded.
    """
    raw_chain = effective_spillover_chain(cfg)
    has_helium = any(is_helium_model(m) for m in raw_chain)
    if not has_helium:
        return {
            "chain": raw_chain,
            "selected": raw_chain[0],
            "skipped": [],
            "skip_reason": "",
            "gate": None,
        }

    eff_threshold = (
        threshold_pct
        if threshold_pct is not None
        else resolve_antigravity_spillover_threshold(cfg, env=env)
    )
    gate = evaluate_helium_spillover_gate(
        antigravity_quota_pct=antigravity_quota_pct,
        quota_snapshot=quota_snapshot,
        threshold_pct=eff_threshold,
        agy_available=agy_available,
        low_spend_exhausted_platforms=low_spend_exhausted_platforms,
        claude_home=claude_home,
        env=env,
    )
    if gate["eligible"]:
        return {
            "chain": raw_chain,
            "selected": raw_chain[0],
            "skipped": [],
            "skip_reason": "",
            "gate": gate,
        }

    skipped = [m for m in raw_chain if is_helium_model(m)]
    remaining = [m for m in raw_chain if not is_helium_model(m)]
    if not remaining:
        remaining = list(DEFAULT_OPENROUTER_SPILLOVER_CHAIN)
    return {
        "chain": remaining,
        "selected": remaining[0],
        "skipped": skipped,
        "skip_reason": gate["reason"],
        "gate": gate,
    }


def effective_spillover_chain(cfg: Mapping[str, Any] | None) -> list[str]:
    """``spillover_model`` followed by the chain, deduplicated."""
    settings: Mapping[str, Any] = cfg or {}
    out: list[str] = []
    model = _coerce_model(settings.get("spillover_model")) or DEFAULT_SPILLOVER_MODEL
    out.append(model)
    for item in _coerce_chain(settings.get("spillover_chain")) or list(DEFAULT_SPILLOVER_CHAIN):
        if item not in out:
            out.append(item)
    return out


def spillover_meta_fields(
    *,
    spillover_from: str,
    spillover_to: str,
    active_at_launch: int,
    cap: int,
    chain_attempted: Any = None,
    reason: str = SPILLOVER_REASON_CAP_REACHED,
    skipped: Any = None,
    skip_reason: str | None = None,
) -> dict[str, Any]:
    """The ``meta.json`` telemetry block written only when a spillover happens."""
    attempted = _coerce_chain(chain_attempted) or [_coerce_model(spillover_to) or spillover_to]
    fields: dict[str, Any] = {
        "spillover_from": str(spillover_from),
        "spillover_to": str(spillover_to),
        "spillover_reason": str(reason),
        "local_basalt_active_at_launch": int(active_at_launch),
        "local_basalt_cap": int(cap),
        "spillover_chain_attempted": attempted,
    }
    skipped_list = _coerce_chain(skipped)
    if skipped_list:
        fields["spillover_skipped"] = skipped_list
    if isinstance(skip_reason, str) and skip_reason.strip():
        fields["spillover_skip_reason"] = skip_reason.strip()
    return fields


# --- slot locks ----------------------------------------------------------------


def _slot_index_from_name(name: str) -> int | None:
    """``"slot-3.lock"`` -> ``3``, anything else -> ``None``."""
    if not name.startswith("slot-") or not name.endswith(".lock"):
        return None
    middle = name[len("slot-") : -len(".lock")]
    if not middle.isdigit():
        return None
    index = int(middle)
    return index if index >= 1 else None


def _read_lock_payload(path: pathlib.Path) -> dict[str, Any] | None:
    """Parsed lock JSON, or ``None`` when the file is missing/empty/unparseable."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _payload_pid(payload: Mapping[str, Any]) -> int:
    try:
        value = int(payload.get("pid"))
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _file_mtime(path: pathlib.Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _remove_file(path: pathlib.Path) -> bool:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _scan_slot_locks(
    slots_dir: pathlib.Path, pid_checker: Callable[[int], bool], *, reap_stale: bool = False
) -> list[dict[str, Any]]:
    """Live slot locks, optionally deleting the ones whose owner PID is gone."""
    active: list[dict[str, Any]] = []
    try:
        entries = sorted(slots_dir.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return active

    now = time.time()
    for entry in entries:
        slot_index = _slot_index_from_name(entry.name)
        if slot_index is None:
            continue
        payload = _read_lock_payload(entry)
        if payload is None:
            # Empty or corrupt: a live contender mid-write, or a dead leftover.
            mtime = _file_mtime(entry)
            if mtime is None:
                continue  # vanished under us
            if (now - mtime) < SLOT_WRITE_GRACE_S:
                active.append({
                    "slot": slot_index,
                    "path": str(entry),
                    "pid": 0,
                    "run_id": "",
                    "model": "",
                    "role": "",
                    "acquired_at": None,
                    "pending_write": True,
                })
                continue
            if reap_stale:
                _remove_file(entry)
            continue
        owner_pid = _payload_pid(payload)
        if owner_pid <= 0 or not pid_checker(owner_pid):
            if reap_stale:
                _remove_file(entry)
            continue
        active.append({
            "slot": slot_index,
            "path": str(entry),
            "pid": owner_pid,
            "run_id": str(payload.get("run_id") or ""),
            "model": str(payload.get("model") or ""),
            "role": normalize_slot_role(payload.get("role")),
            "acquired_at": payload.get("acquired_at"),
            "pending_write": False,
        })
    return active


def _count_external_running_basalt_by_role(
    runs_dir: pathlib.Path,
    current_run_id: str,
    claimed_run_ids: set[str],
    pid_checker: Callable[[int], bool],
    *,
    include_vllm: bool | None = None,
    node_id: str = NODE_ID_LOCAL,
) -> tuple[int, int, int]:
    """Running local-GPU ``meta.json`` files no slot lock accounts for: (total, builders, reviewers).

    In Quality Mode (Basalt), counts Basalt metas only (preserving legacy test
    semantics). In Performance Mode (vLLM) or when ``include_vllm=True``, counts
    both Basalt and vLLM metas in the shared single-GPU slot pool.

    ``node_id`` scopes the matcher to one node's metas so a rented-node meta is
    never charged against the local RTX 5090 pool (or vice versa).
    """
    if include_vllm is None:
        eff_mode, _ = read_active_engine_mode()
        include_vllm = eff_mode == ENGINE_MODE_PERFORMANCE
    total = 0
    builders = 0
    reviewers = 0
    try:
        metas = sorted(runs_dir.glob(_META_GLOB))
    except OSError:
        return 0, 0, 0
    rented_node = resolve_node_id(node_id=node_id) == NODE_ID_RENTED
    if rented_node:
        matcher = is_rented_basalt_model
    else:
        matcher = is_local_gpu_model if include_vllm else is_basalt_model
    for meta_path in metas:
        data = _read_json_dict(meta_path)
        if not data:
            continue
        if str(data.get("status") or "").strip().lower() != "running":
            continue
        run_id = str(data.get("run_id") or "")
        if run_id and (run_id == current_run_id or run_id in claimed_run_ids):
            continue
        if not (matcher(data.get("model")) or matcher(data.get("resolved_model"))):
            continue
        owner_pid = _payload_pid(data)
        if owner_pid <= 0 or not pid_checker(owner_pid):
            continue
        total += 1
        bucket = normalize_slot_role(data.get("role"))
        if bucket == "builder":
            builders += 1
        elif bucket == "reviewer":
            reviewers += 1
    return total, builders, reviewers


def _count_external_running_basalt(
    runs_dir: pathlib.Path,
    current_run_id: str,
    claimed_run_ids: set[str],
    pid_checker: Callable[[int], bool],
) -> int:
    """Running Basalt ``meta.json`` files no slot lock accounts for (the legacy path)."""
    total, _builders, _reviewers = _count_external_running_basalt_by_role(
        runs_dir, current_run_id, claimed_run_ids, pid_checker
    )
    return total


class BasaltSlotLease:
    """One held slot lock; :meth:`release` deletes only this owner's file."""

    __slots__ = ("path", "slot", "pid", "run_id", "role", "acquired_at", "_released")

    def __init__(
        self,
        path: Any,
        slot: int,
        pid: int,
        run_id: str,
        acquired_at: str | None = None,
        *,
        role: str = "",
    ) -> None:
        self.path = pathlib.Path(path)
        self.slot = int(slot)
        self.pid = int(pid)
        self.run_id = str(run_id)
        self.role = normalize_slot_role(role)
        self.acquired_at = acquired_at or _utc_now_iso_ms()
        self._released = False

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"BasaltSlotLease(slot={self.slot}, pid={self.pid}, "
            f"run_id={self.run_id!r}, role={self.role!r}, path={str(self.path)!r})"
        )

    def __enter__(self) -> "BasaltSlotLease":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.release()
        return False

    def release(self) -> bool:
        """Delete the lock file, but only while it is still ours; idempotent.

        Returns ``True`` once nothing of ours is left on disk, ``False`` when the
        lock was taken over (or the delete failed) so a caller can log it.
        """
        with _RELEASE_LOCK:
            if self._released:
                return True
            payload = _read_lock_payload(self.path)
            if payload is None:
                # Already gone (or unreadable): never delete a lock we cannot read.
                if not self.path.exists():
                    self._released = True
                    return True
                return False
            if _payload_pid(payload) != self.pid or str(payload.get("run_id") or "") != self.run_id:
                return False
            if not _remove_file(self.path):
                return False
            self._released = True
            return True


def _acquire_claim_lock(
    slots_dir: pathlib.Path, owner_pid: int, pid_checker: Callable[[int], bool]
) -> Callable[[], None]:
    """Transient ``.acquire.lock`` cross-process claim mutex (always unlinked)."""
    lock_path = slots_dir / ".acquire.lock"
    deadline = time.monotonic() + 0.5
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            payload = _read_lock_payload(lock_path)
            stale = False
            if payload is not None:
                pid_val = _payload_pid(payload)
                if pid_val > 0 and not pid_checker(pid_val):
                    stale = True
            if not stale:
                mtime = _file_mtime(lock_path)
                if mtime is not None and (time.time() - mtime) >= SLOT_WRITE_GRACE_S:
                    stale = True
            if stale:
                _remove_file(lock_path)
                continue
            if time.monotonic() >= deadline:
                return lambda: None
            time.sleep(0.005)
            continue
        except OSError:
            return lambda: None

        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump({"pid": int(owner_pid), "acquired_at": _utc_now_iso_ms()}, fh)
                fh.write("\n")
        except OSError:
            _remove_file(lock_path)
            return lambda: None

        def _release() -> None:
            _remove_file(lock_path)

        return _release


def _try_create_lock(
    slots_dir: pathlib.Path,
    slot_index: int,
    run_id: str,
    model: str,
    owner_pid: int,
    *,
    role: str = "",
) -> BasaltSlotLease | None:
    """Atomically claim ``slot-<index>.lock``; ``None`` when it is already taken."""
    path = slots_dir / f"slot-{slot_index}.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except (FileExistsError, OSError):
        return None
    acquired_at = _utc_now_iso_ms()
    role_bucket = normalize_slot_role(role)
    payload: dict[str, Any] = {
        "slot": int(slot_index),
        "pid": int(owner_pid),
        "run_id": str(run_id),
        "model": str(model),
        "acquired_at": acquired_at,
    }
    if role_bucket:
        payload["role"] = role_bucket
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.write("\n")
    except OSError:
        _remove_file(path)
        return None
    return BasaltSlotLease(path, slot_index, owner_pid, run_id, acquired_at, role=role_bucket)


def _resolve_role_cap(
    role_bucket: str, total_cap: int, builder_cap: int | None, reviewer_cap: int | None
) -> int:
    if role_bucket == "builder":
        raw = DEFAULT_LOCAL_BASALT_MAX_BUILDERS if builder_cap is None else builder_cap
        return min(_clamp_cap(raw), total_cap)
    if role_bucket == "reviewer":
        raw = DEFAULT_LOCAL_BASALT_MAX_REVIEWERS if reviewer_cap is None else reviewer_cap
        return min(_clamp_cap(raw), total_cap)
    return total_cap


# --- engine swap drain/hold queue (wp-vvg.1) -----------------------------------


def _swap_hold_path(runs_dir: Any, node_id: str = NODE_ID_LOCAL) -> pathlib.Path:
    return pathlib.Path(runs_dir) / node_slots_dirname(node_id) / SWAP_HOLD_FILENAME


def _parse_iso_utc_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def read_swap_hold(
    runs_dir: Any,
    *,
    pid_checker: Callable[[int], bool] | None = None,
    reap_stale: bool = True,
    max_age_s: float = SWAP_HOLD_MAX_AGE_S,
    now_epoch: float | None = None,
    node_id: str = NODE_ID_LOCAL,
) -> dict[str, Any] | None:
    """Return the active engine-swap hold payload, or ``None`` if no hold is live.

    A hold whose owner ``pid`` is dead OR whose age exceeds ``max_age_s`` (default
    15 minutes) is reaped automatically when ``reap_stale`` is true, so neither a
    crashed server nor a wedged background thread can permanently block local slots.

    ``node_id`` scopes the hold to one node's slot directory: a local engine swap
    must never block the rented node (and vice versa).
    """
    checker = pid_checker or is_pid_alive
    hold_path = _swap_hold_path(runs_dir, node_id)
    payload = _read_lock_payload(hold_path)
    if payload is None:
        return None
    if not bool(payload.get("active", True)):
        return None
    owner_pid = _payload_pid(payload)
    if owner_pid > 0 and not checker(owner_pid):
        if reap_stale:
            _remove_file(hold_path)
        return None
    if max_age_s is not None and max_age_s > 0:
        now_ts = time.time() if now_epoch is None else float(now_epoch)
        started_ts = _parse_iso_utc_epoch(payload.get("started_at"))
        if started_ts is None:
            started_ts = _file_mtime(hold_path)
        if started_ts is not None and (now_ts - started_ts) >= float(max_age_s):
            if reap_stale:
                _remove_file(hold_path)
            return None
    return {
        "active": True,
        "target_mode": str(payload.get("target_mode") or ""),
        "state": str(payload.get("state") or ""),
        "transition_id": str(payload.get("transition_id") or ""),
        "pid": owner_pid,
        "started_at": payload.get("started_at"),
        "reason": str(payload.get("reason") or ""),
    }


def is_swap_hold_active(
    runs_dir: Any,
    *,
    pid_checker: Callable[[int], bool] | None = None,
    max_age_s: float = SWAP_HOLD_MAX_AGE_S,
    now_epoch: float | None = None,
    node_id: str = NODE_ID_LOCAL,
) -> bool:
    """True while an active Basalt <-> vLLM engine swap is holding new local leases."""
    return (
        read_swap_hold(
            runs_dir,
            pid_checker=pid_checker,
            max_age_s=max_age_s,
            now_epoch=now_epoch,
            node_id=node_id,
        )
        is not None
    )


def set_swap_hold(
    runs_dir: Any,
    *,
    target_mode: str,
    transition_id: str = "",
    state: str = "",
    pid: int | None = None,
    reason: str = "",
    node_id: str = NODE_ID_LOCAL,
) -> dict[str, Any]:
    """Atomically write the cross-process engine-swap hold marker in ``runs_dir``."""
    slots_dir = pathlib.Path(runs_dir) / node_slots_dirname(node_id)
    slots_dir.mkdir(parents=True, exist_ok=True)
    hold_path = slots_dir / SWAP_HOLD_FILENAME
    owner_pid = os.getpid() if pid is None else int(pid)
    payload: dict[str, Any] = {
        "active": True,
        "target_mode": str(target_mode or ""),
        "state": str(state or ""),
        "transition_id": str(transition_id or ""),
        "pid": owner_pid,
        "started_at": _utc_now_iso_ms(),
        "reason": str(reason or ""),
    }
    tmp_path = hold_path.with_name(
        f".{SWAP_HOLD_FILENAME}.tmp.{os.getpid()}.{threading.get_ident()}"
    )
    with _ACQUIRE_LOCK:
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp_path, hold_path)
        except OSError:
            _remove_file(tmp_path)
            raise
    return payload


def clear_swap_hold(runs_dir: Any, *, transition_id: str = "", node_id: str = NODE_ID_LOCAL) -> bool:
    """Remove the engine-swap hold marker (optionally scoped to ``transition_id``)."""
    hold_path = _swap_hold_path(runs_dir, node_id)
    with _ACQUIRE_LOCK:
        if transition_id:
            payload = _read_lock_payload(hold_path)
            if payload is None:
                return not hold_path.exists()
            existing_tid = str(payload.get("transition_id") or "")
            if existing_tid and existing_tid != str(transition_id):
                return False
        return _remove_file(hold_path)


def _try_acquire_once(
    slots_dir: pathlib.Path,
    runs_path: pathlib.Path,
    run_id_text: str,
    model: str,
    owner_pid: int,
    checker: Callable[[int], bool],
    role_bucket: str,
    total_cap: int,
    role_cap: int,
    node_id: str = NODE_ID_LOCAL,
) -> dict[str, Any]:
    with _ACQUIRE_LOCK:
        release_claim = _acquire_claim_lock(slots_dir, owner_pid, checker)
        try:
            active_total = 0
            active_role = 0
            swap_hold = read_swap_hold(runs_path, pid_checker=checker, reap_stale=True, node_id=node_id)
            if swap_hold is not None:
                active = _scan_slot_locks(slots_dir, checker, reap_stale=True)
                claimed = {entry["run_id"] for entry in active if entry.get("run_id")}
                ext_total, ext_builders, ext_reviewers = _count_external_running_basalt_by_role(
                    runs_path, run_id_text, claimed, checker, node_id=node_id
                )
                active_total = len(active) + ext_total
                live_builders = sum(
                    1 for e in active if e.get("role") == "builder" or e.get("pending_write")
                )
                live_reviewers = sum(
                    1 for e in active if e.get("role") == "reviewer" or e.get("pending_write")
                )
                if role_bucket == "builder":
                    active_role = live_builders + ext_builders
                elif role_bucket == "reviewer":
                    active_role = live_reviewers + ext_reviewers
                else:
                    active_role = active_total
                return {
                    "lease": None,
                    "acquired": False,
                    "role_bucket": role_bucket,
                    "active_total": active_total,
                    "active_role": active_role,
                    "total_cap": total_cap,
                    "role_cap": role_cap,
                    "denied_reason": SPILLOVER_REASON_ENGINE_SWAP_DRAINING,
                    "swap_hold": swap_hold,
                }
            for attempt in range(_ACQUIRE_MAX_ATTEMPTS):
                active = _scan_slot_locks(slots_dir, checker, reap_stale=True)
                claimed = {entry["run_id"] for entry in active if entry.get("run_id")}
                ext_total, ext_builders, ext_reviewers = _count_external_running_basalt_by_role(
                    runs_path,
                    run_id_text,
                    claimed,
                    checker,
                    include_vllm=is_vllm_model(model) or None,
                    node_id=node_id,
                )
                active_total = len(active) + ext_total
                live_builders = sum(
                    1 for e in active if e.get("role") == "builder" or e.get("pending_write")
                )
                live_reviewers = sum(
                    1 for e in active if e.get("role") == "reviewer" or e.get("pending_write")
                )
                if role_bucket == "builder":
                    active_role = live_builders + ext_builders
                elif role_bucket == "reviewer":
                    active_role = live_reviewers + ext_reviewers
                else:
                    active_role = active_total

                if role_bucket == "builder" and active_role >= role_cap:
                    return {
                        "lease": None,
                        "acquired": False,
                        "role_bucket": role_bucket,
                        "active_total": active_total,
                        "active_role": active_role,
                        "total_cap": total_cap,
                        "role_cap": role_cap,
                        "denied_reason": SPILLOVER_REASON_BUILDER_CAP_REACHED,
                    }
                if role_bucket == "reviewer" and active_role >= role_cap:
                    return {
                        "lease": None,
                        "acquired": False,
                        "role_bucket": role_bucket,
                        "active_total": active_total,
                        "active_role": active_role,
                        "total_cap": total_cap,
                        "role_cap": role_cap,
                        "denied_reason": SPILLOVER_REASON_REVIEWER_CAP_REACHED,
                    }
                if active_total >= total_cap:
                    return {
                        "lease": None,
                        "acquired": False,
                        "role_bucket": role_bucket,
                        "active_total": active_total,
                        "active_role": active_role,
                        "total_cap": total_cap,
                        "role_cap": role_cap,
                        "denied_reason": SPILLOVER_REASON_CAP_REACHED,
                    }

                max_slot = max(1, total_cap - ext_total)
                for slot_index in range(1, max_slot + 1):
                    lease = _try_create_lock(
                        slots_dir, slot_index, run_id_text, model, owner_pid, role=role_bucket
                    )
                    if lease is not None:
                        return {
                            "lease": lease,
                            "acquired": True,
                            "role_bucket": role_bucket,
                            "active_total": active_total,
                            "active_role": active_role,
                            "total_cap": total_cap,
                            "role_cap": role_cap,
                            "denied_reason": "",
                        }

                if attempt + 1 < _ACQUIRE_MAX_ATTEMPTS:
                    time.sleep(_ACQUIRE_RETRY_SLEEP_S)

            reason = SPILLOVER_REASON_CAP_REACHED
            if role_bucket == "builder" and active_role >= role_cap:
                reason = SPILLOVER_REASON_BUILDER_CAP_REACHED
            elif role_bucket == "reviewer" and active_role >= role_cap:
                reason = SPILLOVER_REASON_REVIEWER_CAP_REACHED
            return {
                "lease": None,
                "acquired": False,
                "role_bucket": role_bucket,
                "active_total": active_total,
                "active_role": active_role,
                "total_cap": total_cap,
                "role_cap": role_cap,
                "denied_reason": reason,
            }
        finally:
            release_claim()


def acquire_slot_detailed(
    runs_dir: Any,
    run_id: str,
    model: str = "local-basalt",
    *,
    role: str | None = None,
    cap: int | None = None,
    builder_cap: int | None = None,
    reviewer_cap: int | None = None,
    wait_timeout_s: float = 0.0,
    poll_interval_s: float = 0.05,
    pid: int | None = None,
    pid_checker: Callable[[int], bool] | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    """Role-aware slot acquisition with optional queueing and structured denial telemetry.

    ``node_id`` selects the node namespace: ``local-basalt`` (default) keeps the
    RTX 5090 pool exactly as before; ``rented-basalt`` uses its own slot directory
    and the opt-in rented caps. When omitted it is inferred from ``model``.
    """
    checker = pid_checker or is_pid_alive
    runs_path = pathlib.Path(runs_dir)
    run_id_text = str(run_id)
    owner_pid = os.getpid() if pid is None else int(pid)
    node = resolve_node_id(model, node_id)
    cfg = None
    if cap is None or (role is not None and (builder_cap is None or reviewer_cap is None)):
        cfg = read_rented_basalt_cap_config() if node == NODE_ID_RENTED else read_local_basalt_cap_config()
    total_cap = _clamp_cap(cfg["max_concurrent"] if cap is None else cap)
    role_bucket = normalize_slot_role(role)
    eff_builder_cap = cfg["max_builders"] if (builder_cap is None and cfg is not None) else builder_cap
    eff_reviewer_cap = cfg["max_reviewers"] if (reviewer_cap is None and cfg is not None) else reviewer_cap
    role_cap = _resolve_role_cap(role_bucket, total_cap, eff_builder_cap, eff_reviewer_cap)

    slots_dir = runs_path / node_slots_dirname(node)
    try:
        slots_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    start = time.monotonic()
    outcome = _try_acquire_once(
        slots_dir, runs_path, run_id_text, model, owner_pid, checker,
        role_bucket, total_cap, role_cap, node,
    )
    if outcome["acquired"] or wait_timeout_s <= 0:
        outcome["waited_s"] = round(time.monotonic() - start, 4)
        outcome["node_id"] = node
        return outcome

    poll = max(0.01, float(poll_interval_s))
    deadline = start + float(wait_timeout_s)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            outcome["waited_s"] = round(time.monotonic() - start, 4)
            outcome["node_id"] = node
            return outcome
        time.sleep(min(poll, remaining))
        outcome = _try_acquire_once(
            slots_dir, runs_path, run_id_text, model, owner_pid, checker,
            role_bucket, total_cap, role_cap, node,
        )
        if outcome["acquired"]:
            outcome["waited_s"] = round(time.monotonic() - start, 4)
            outcome["node_id"] = node
            return outcome


def acquire_slot(
    runs_dir: Any,
    run_id: str,
    model: str = "local-basalt",
    *,
    role: str | None = None,
    cap: int | None = None,
    builder_cap: int | None = None,
    reviewer_cap: int | None = None,
    wait_timeout_s: float = 0.0,
    poll_interval_s: float = 0.05,
    pid: int | None = None,
    pid_checker: Callable[[int], bool] | None = None,
    node_id: str | None = None,
) -> tuple[BasaltSlotLease | None, int, bool]:
    """Claim a local-Basalt slot, or report that the cap is already reached.

    Returns ``(lease, active_at_launch, acquired)``. ``active_at_launch`` is the
    live Basalt count seen when the decision was made — the number to record as
    ``local_basalt_active_at_launch`` when the caller spills over instead.

    ``cap`` defaults to :func:`read_local_basalt_cap_config` (or
    :func:`read_rented_basalt_cap_config` for the rented node); ``pid`` defaults
    to this process; ``pid_checker`` lets tests inject liveness without real PIDs.
    """
    outcome = acquire_slot_detailed(
        runs_dir,
        run_id,
        model,
        role=role,
        cap=cap,
        builder_cap=builder_cap,
        reviewer_cap=reviewer_cap,
        wait_timeout_s=wait_timeout_s,
        poll_interval_s=poll_interval_s,
        pid=pid,
        pid_checker=pid_checker,
        node_id=node_id,
    )
    if outcome["denied_reason"] in (
        SPILLOVER_REASON_BUILDER_CAP_REACHED,
        SPILLOVER_REASON_REVIEWER_CAP_REACHED,
    ):
        active_at_launch = outcome["active_role"]
    else:
        active_at_launch = outcome["active_total"]
    return outcome["lease"], active_at_launch, outcome["acquired"]


def has_free_reviewer_slot(
    runs_dir: Any,
    *,
    cap: int | None = None,
    reviewer_cap: int | None = None,
    pid_checker: Callable[[int], bool] | None = None,
    node_id: str | None = None,
) -> bool:
    """True when a local-Basalt reviewer slot is free under combined + reviewer caps."""
    node = resolve_node_id(node_id=node_id)
    cfg = None
    if cap is None or reviewer_cap is None:
        cfg = read_rented_basalt_cap_config() if node == NODE_ID_RENTED else read_local_basalt_cap_config()
    total_cap = _clamp_cap(cfg["max_concurrent"] if cap is None else cap)
    default_rev_cap = (
        DEFAULT_RENTED_BASALT_MAX_REVIEWERS if node == NODE_ID_RENTED else DEFAULT_LOCAL_BASALT_MAX_REVIEWERS
    )
    rev_cap = min(
        _clamp_cap(cfg["max_reviewers"] if (reviewer_cap is None and cfg is not None) else (reviewer_cap or default_rev_cap)),
        total_cap,
    )
    view = inspect_active_slots(runs_dir, pid_checker=pid_checker, reap_stale=False, node_id=node)
    return view["total_active"] < total_cap and view["active_reviewers"] < rev_cap


def inspect_active_slots(
    runs_dir: Any,
    *,
    pid_checker: Callable[[int], bool] | None = None,
    reap_stale: bool = False,
    node_id: str | None = None,
) -> dict[str, Any]:
    """Diagnostics view: live slot locks plus unaccounted running Basalt metas."""
    checker = pid_checker or is_pid_alive
    runs_path = pathlib.Path(runs_dir)
    node = resolve_node_id(node_id=node_id)
    active = _scan_slot_locks(runs_path / node_slots_dirname(node), checker, reap_stale=reap_stale)
    claimed = {entry["run_id"] for entry in active if entry.get("run_id")}
    ext_total, ext_builders, ext_reviewers = _count_external_running_basalt_by_role(
        runs_path, "", claimed, checker, node_id=node
    )
    live_builders = sum(1 for e in active if e.get("role") == "builder")
    live_reviewers = sum(1 for e in active if e.get("role") == "reviewer")
    swap_hold = read_swap_hold(runs_path, pid_checker=checker, reap_stale=reap_stale, node_id=node)
    return {
        "node_id": node,
        "active_slots": active,
        "external_active_count": ext_total,
        "total_active": len(active) + ext_total,
        "active_builders": live_builders + ext_builders,
        "active_reviewers": live_reviewers + ext_reviewers,
        "swap_hold_active": swap_hold is not None,
        "swap_hold": swap_hold,
    }


# --- 64k Context Safety Net for Performance Mode (vLLM) (wp-vvg.2) -------------


def estimate_pup_context_tokens(
    prompt_text: Any,
    *,
    cwd: Any = None,
    explicit_tokens: int | None = None,
) -> dict[str, Any]:
    """Deterministically estimate total Pup working context tokens (prompt + referenced files + overhead).

    Purely reads ``os.stat().st_size`` on referenced text/code files inside ``cwd``
    (never reads file contents, never walks directories, skips binaries/huge files).
    """
    text = str(prompt_text or "")
    prompt_tokens = (len(text) + 3) // 4
    overhead_tokens = DEFAULT_TOOL_LOOP_OVERHEAD_TOKENS
    ref_files_tokens = 0
    referenced_files: list[str] = []

    base_dir: pathlib.Path | None = None
    if cwd:
        try:
            cand = pathlib.Path(cwd)
            if cand.is_dir():
                base_dir = cand.resolve()
        except OSError:
            base_dir = None

    seen_paths: set[str] = set()
    for raw_tok in _CTX_TOKEN_SPLIT_RE.split(text):
        tok = raw_tok.strip().rstrip(".:!?")
        if not tok or len(tok) > 320 or "." not in tok:
            continue
        m = _CTX_LINE_RANGE_RE.match(tok)
        if not m:
            continue
        rel_or_abs = (m.group("path") or "").strip()
        if not rel_or_abs:
            continue
        low_path = rel_or_abs.lower()
        if not any(low_path.endswith(ext) for ext in _CTX_FILE_EXTS):
            continue
        resolved: pathlib.Path | None = None
        if base_dir is not None:
            try:
                p = pathlib.Path(rel_or_abs)
                cand = p.resolve() if p.is_absolute() else (base_dir / p).resolve()
                # Fence both relative and absolute lookups strictly inside cwd so no
                # prompt can probe existence or size of host files outside the workspace.
                try:
                    cand.relative_to(base_dir)
                except ValueError:
                    cand = None
                if cand is not None and cand.is_file():
                    resolved = cand
            except OSError:
                resolved = None
        if resolved is None:
            continue
        norm_key = str(resolved).lower()
        if norm_key in seen_paths:
            continue
        seen_paths.add(norm_key)

        l1 = m.group("l1") or m.group("h1")
        l2 = m.group("l2") or m.group("h2")
        if l1:
            try:
                start_ln = max(1, int(l1))
                end_ln = max(start_ln, int(l2)) if l2 else start_ln + 40
                est_file_tok = min(262144, (end_ln - start_ln + 1) * 15)
            except ValueError:
                est_file_tok = 0
        else:
            try:
                size_bytes = resolved.stat().st_size
            except OSError:
                continue
            if size_bytes <= 0:
                continue
            if size_bytes > 64 * 1024 * 1024:
                # Oversized files (>64 MiB) always count at the per-file ceiling
                # so a brief pointing at a giant file never reads as small.
                est_file_tok = 262144
            else:
                est_file_tok = min(262144, (size_bytes + 3) // 4)
        ref_files_tokens += est_file_tok
        referenced_files.append(rel_or_abs)

    total_tokens = prompt_tokens + ref_files_tokens + overhead_tokens
    if isinstance(explicit_tokens, int) and not isinstance(explicit_tokens, bool) and explicit_tokens > 0:
        total_tokens = max(total_tokens, explicit_tokens)

    return {
        "total_tokens": int(total_tokens),
        "prompt_tokens": int(prompt_tokens),
        "referenced_files_tokens": int(ref_files_tokens),
        "overhead_tokens": int(overhead_tokens),
        "referenced_files": referenced_files,
    }


def evaluate_vllm_context_guardrail(
    model: Any,
    prompt_text: Any,
    *,
    cwd: Any = None,
    cfg: Mapping[str, Any] | None = None,
    engine_mode: str | None = None,
    low_spend_active: bool = False,
    force_model: bool = False,
    antigravity_quota_pct: float | None = None,
    quota_snapshot: Mapping[str, Any] | None = None,
    agy_available: bool | None = None,
    low_spend_exhausted_platforms: Any = None,
    claude_home: Any = None,
    env: Mapping[str, str] | None = None,
    explicit_tokens: int | None = None,
) -> dict[str, Any]:
    """64k Context Safety Net for Performance Mode (vLLM).

    Detects oversized or monolith-referencing Pup briefs (>48k estimated context
    tokens) when targeting ``local-vllm`` in Performance Mode:
    - Normal mode: routes cleanly to Helium / plan spillover (or OpenRouter chain
      when Helium is ineligible) so vLLM never truncates mid-loop.
    - Low-Spend mode: emits a clear warning + targeted-read prompt prefix without
      silently burning paid/plan spillover quota.
    - Quality mode (Basalt 256k) or ``force_model=True``: never triggers.
    """
    req_model = str(model or "").strip()
    eff_cfg = dict(cfg) if isinstance(cfg, Mapping) else read_local_basalt_cap_config(
        claude_home=claude_home, env=env, engine_mode=engine_mode
    )
    eff_mode = (
        _ENGINE_MODE_ALIASES.get(str(engine_mode).strip().lower(), ENGINE_MODE_QUALITY)
        if engine_mode is not None
        else str(eff_cfg.get("engine_mode") or ENGINE_MODE_QUALITY)
    )
    threshold = _coerce_cap(eff_cfg.get("context_guardrail_tokens")) or DEFAULT_VLLM_CONTEXT_GUARDRAIL_TOKENS
    environ: Mapping[str, str] = os.environ if env is None else env
    if "WOLFE_VLLM_CTX_GUARDRAIL_TOKENS" in environ:
        env_thr = _coerce_cap(environ.get("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS"))
        if env_thr is not None:
            threshold = max(1000, min(PERFORMANCE_CONTEXT_WINDOW, env_thr))

    applies = (
        not force_model
        and (
            is_vllm_model(req_model)
            or (eff_mode == ENGINE_MODE_PERFORMANCE and is_local_gpu_model(req_model))
        )
    )
    est = estimate_pup_context_tokens(prompt_text, cwd=cwd, explicit_tokens=explicit_tokens)
    if not applies or est["total_tokens"] <= threshold:
        return {
            "triggered": False,
            "action": "allow",
            "estimated_tokens": est["total_tokens"],
            "threshold_tokens": threshold,
            "context_window": PERFORMANCE_CONTEXT_WINDOW if applies else QUALITY_CONTEXT_WINDOW,
            "estimate": est,
            "target_model": req_model,
            "spillover_reason": "",
            "spillover_chain": [],
            "spillover_skipped": [],
            "spillover_skip_reason": "",
            "warning": "",
            "prompt_prefix": "",
        }

    est_k = (est["total_tokens"] + 999) // 1000
    thr_k = threshold // 1000
    ref_note = ""
    if est["referenced_files"]:
        ref_note = " (referenced: %s)" % ", ".join(est["referenced_files"][:3])

    if low_spend_active:
        warning = (
            f"[vllm-ctx-guardrail] WARNING (Low-Spend): Estimated Pup context ~{est_k}k tokens "
            f"exceeds {thr_k}k Performance (vLLM 64k) safety net{ref_note}; trim file scope or "
            "switch to Quality (Basalt 256k) to avoid mid-loop truncation."
        )
        prefix = (
            "[VLLM 64K CONTEXT GUARDRAIL: Active local engine is vLLM (64k ctx). "
            "Use targeted line ranges or source-index instead of reading entire monolith files "
            "to avoid context truncation.]"
        )
        return {
            "triggered": True,
            "action": "warned_low_spend",
            "estimated_tokens": est["total_tokens"],
            "threshold_tokens": threshold,
            "context_window": PERFORMANCE_CONTEXT_WINDOW,
            "estimate": est,
            "target_model": req_model,
            "spillover_reason": "",
            "spillover_chain": [],
            "spillover_skipped": [],
            "spillover_skip_reason": "",
            "warning": warning,
            "prompt_prefix": prefix,
        }

    sel = select_quota_aware_spillover_chain(
        eff_cfg,
        antigravity_quota_pct=antigravity_quota_pct,
        quota_snapshot=quota_snapshot,
        agy_available=agy_available,
        low_spend_exhausted_platforms=low_spend_exhausted_platforms,
        claude_home=claude_home,
        env=environ,
    )
    target = sel["selected"]
    warning = (
        f"[vllm-ctx-guardrail] Estimated Pup context ~{est_k}k tokens exceeds {thr_k}k "
        f"Performance (vLLM 64k) safety net{ref_note}; routing {req_model} -> {target} "
        f"to prevent mid-loop truncation (chain: {' -> '.join(sel['chain'])})."
    )
    return {
        "triggered": True,
        "action": "routed_to_spillover",
        "estimated_tokens": est["total_tokens"],
        "threshold_tokens": threshold,
        "context_window": PERFORMANCE_CONTEXT_WINDOW,
        "estimate": est,
        "target_model": target,
        "spillover_reason": SPILLOVER_REASON_VLLM_CONTEXT_GUARDRAIL,
        "spillover_chain": list(sel["chain"]),
        "spillover_skipped": list(sel["skipped"]),
        "spillover_skip_reason": str(sel["skip_reason"] or ""),
        "warning": warning,
        "prompt_prefix": "",
    }
