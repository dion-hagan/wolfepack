#!/usr/bin/env python3
"""Fleet Capacity & Two-Pass What-If Playground engine for WolfeDen (wp-4yc.2).

Bounded, read-only capacity planning over the priority-pack chain, the Beta/Pup
roster and the bead backlog:

- :func:`compute_worker_split` places requested Pup demand on local Basalt slots
  first (safe cap 4 — more shares the primary local compute KV cache and thrashes),
  then on OpenRouter spillover models, queueing the rest when spillover is off.
- :func:`compute_fleet_pace` turns the spend-guard priority chain into per-pack
  runway math (used %, burn rate, days to reset, days to 100 %) and a
  recommended / conservative Beta cap per pack.
- :func:`build_fleet_snapshot` folds sessions, quota, backlog and policy into
  one deterministic, disk-free snapshot for the UI.
- :func:`simulate_fleet_scenario` runs the two-pass what-if: Pass 1 capacity
  (coordination efficiency, KV-thrash penalty, ETA, spillover cost) and Pass 2
  quota runway (projected burn, pace status, failover).
- :func:`build_fleet_quote` answers "what does adding this work item cost?"
  with guardrails and a dispatch / queue recommendation.
- :class:`FleetPlannerService` wires the pure functions to injected WolfeDen
  adapters (sessions, spend guard, projects, beads, Basalt liveness), the same
  shape as :class:`janitor.JanitorService`.

Safety model
------------
- Everything except the policy file is pure: no disk reads, no network, no
  subprocess, no writes. Policy persistence is one atomic JSON write under an
  :class:`threading.RLock` (temp file + ``os.replace``, UTF-8, LF, no BOM).
- ``basalt_pup_cap`` above the safe 4 slots requires the explicit
  ``allow_unsafe_basalt_cap`` control flag in the patch; the flag is a gate only
  and is never persisted. Overshooting the safe cap is always surfaced as a
  warning, never hidden.
- Strict ``ValueError`` validation on malformed policy patches and scenario
  input; corrupt or missing policy files fall back to defaults per key.

Stdlib-only. Never reads ``.env`` or credential files.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import threading
import time
import uuid
from typing import Any, Callable, Sequence

try:
    import swr_cache as _swr_cache
except ImportError:
    from packages.wolfeden import swr_cache as _swr_cache  # type: ignore

DEFAULT_SNAPSHOT_FRESH_TTL_S = 15.0
DEFAULT_SNAPSHOT_STALE_TTL_S = 120.0

# --- paths & constants ---------------------------------------------------------

DEFAULT_FLEET_POLICY_PATH = pathlib.Path.home() / ".claude" / "wolfeden-fleet-policy.json"


def default_fleet_policy_path() -> pathlib.Path:
    """Fleet policy path, overridable via ``WOLFEPACK_FLEET_POLICY_FILE``."""
    env = os.environ.get("WOLFEPACK_FLEET_POLICY_FILE", "").strip()
    if env:
        return pathlib.Path(env)
    return DEFAULT_FLEET_POLICY_PATH


# --- quote contract & apply audit (wp-4yc.4) ---------------------------------------

# Stateless quote contract version: quotes are pure, deterministic and read-only.
FLEET_QUOTE_SCHEMA_VERSION = "fleet_quote.v1"

# How long a quote stays valid before it must be regenerated (seconds).
DEFAULT_QUOTE_TTL_SECONDS = 900

# Immutable JSONL audit trail for human-confirmed fleet applies (Tier-3).
DEFAULT_FLEET_AUDIT_PATH = pathlib.Path.home() / ".wolfepack" / "fleet-apply-audit.jsonl"


def default_fleet_audit_path() -> pathlib.Path:
    """Fleet apply audit path, overridable via ``WOLFEPACK_FLEET_AUDIT_FILE``."""
    env = os.environ.get("WOLFEPACK_FLEET_AUDIT_FILE", "").strip()
    if env:
        return pathlib.Path(env)
    return DEFAULT_FLEET_AUDIT_PATH


# Local Basalt safe seat cap: more than 4 Pups share the primary local compute
# KV cache and each extra Pup degrades all of them (KV thrash). Role-aware budget
# splits the 4 safe slots into 2 Builders + 2 Reviewers (hard combined cap <=4).
# 5..12 is only reachable with the explicit ``allow_unsafe_basalt_cap`` gate.
SAFE_BASALT_PUP_CAP = 4
SAFE_BASALT_BUILDERS_CAP = 2
SAFE_BASALT_REVIEWERS_CAP = 2
SAFE_VLLM_PUP_CAP = 6
SAFE_VLLM_BUILDERS_CAP = 5
SAFE_VLLM_REVIEWERS_CAP = 2
VLLM_MAX_NUM_SEQS = 8
QUALITY_CONTEXT_WINDOW = 262144
PERFORMANCE_CONTEXT_WINDOW = 65536
VLLM_CONTEXT_GUARDRAIL_TOKENS = 48000
DEFAULT_MAX_TOTAL_ACTIVE_AGENTS = 10
MAX_UNSAFE_BASALT_PUP_CAP = 12
MAX_WHAT_IF_BETAS = 12

# --- rented-node (wp-1j5.7, RFC-001 seam S8) ---------------------------------
# The rented GPU node is a *second* Basalt-class pool that adds capacity
# INSIDE the existing 10-agent envelope; it never raises the ceiling. It is
# opt-in and OFF by default (``rented_node_policy: "off"``), so every existing
# workflow and test is unchanged until someone turns it on.
RENTED_NODE_POLICIES = ("off", "overflow", "parallel")
DEFAULT_RENTED_NODE_POLICY = "off"
SAFE_RENTED_BASALT_PUP_CAP = 4
SAFE_RENTED_BASALT_BUILDERS_CAP = 2
SAFE_RENTED_BASALT_REVIEWERS_CAP = 2
DEFAULT_RENTED_BUDGET_CAP_USD = 20.0
DEFAULT_RENTED_MAX_WALL_HOURS = 24.0
#: Config/env alias accepted anywhere ``rented_node_policy`` is: True -> overflow.
_RENTED_ENABLED_ALIAS_TRUE = "overflow"

DEFAULT_SPILLOVER_CHAIN = ("helium", "qwen4", "deepseek", "glm")
DEFAULT_OPENROUTER_SPILLOVER_CHAIN = ("qwen4", "deepseek", "glm")
DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT = 95.0
ALLOWED_SPILLOVER_MODELS = ("helium", "antigravity-helium", "qwen4", "deepseek", "glm", "glm-pro")
ALLOWED_BUILDER_SPILLOVER_POLICIES = ("queue", "spillover")
_OPENROUTER_MODEL_RE = re.compile(r"^OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:\[\]-]+$")

DEFAULT_FLEET_POLICY: dict[str, Any] = {
    "basalt_pup_cap": SAFE_BASALT_PUP_CAP,
    "max_basalt_builders": SAFE_BASALT_BUILDERS_CAP,
    "max_basalt_reviewers": SAFE_BASALT_REVIEWERS_CAP,
    "max_total_active_agents": DEFAULT_MAX_TOTAL_ACTIVE_AGENTS,
    "builder_spillover_policy": "queue",
    "allow_openrouter_spillover": True,
    "allow_den_lead_engine_switch": False,
    "spillover_model": "helium",
    "spillover_chain": list(DEFAULT_SPILLOVER_CHAIN),
    "target_beta_cap": 3,
    "max_total_seats": 20,
    "max_pups_per_beta": 2,
    "tight_headroom_ratio": 1.15,
    # Rented-node (wp-1j5.7): off by default, 2B/2R per node, inside the 10 ceiling.
    "rented_node_policy": DEFAULT_RENTED_NODE_POLICY,
    "rented_basalt_pup_cap": SAFE_RENTED_BASALT_PUP_CAP,
    "rented_basalt_builders": SAFE_RENTED_BASALT_BUILDERS_CAP,
    "rented_basalt_reviewers": SAFE_RENTED_BASALT_REVIEWERS_CAP,
    "rented_budget_cap_usd": DEFAULT_RENTED_BUDGET_CAP_USD,
    "rented_max_wall_hours": DEFAULT_RENTED_MAX_WALL_HOURS,
}

# Control keys a patch may carry that are gates only and are never persisted.
_POLICY_CONTROL_KEYS = ("allow_unsafe_basalt_cap",)

# Legacy keys still validated for backwards-safe patches (so old clients get a
# clear error on malformed values) but never persisted or used: the planner has
# no synthetic off-peak discount (wp-e3l.27).
_DEPRECATED_POLICY_KEYS = ("off_peak_discount_factor",)

WORK_SIZE_DEFAULTS: dict[str, dict[str, int]] = {
    "quick_fix": {"bead_count": 1, "est_pups": 1, "est_betas": 1},
    "task": {"bead_count": 1, "est_pups": 1, "est_betas": 1},
    "feature": {"bead_count": 3, "est_pups": 2, "est_betas": 1},
    "epic": {"bead_count": 6, "est_pups": 4, "est_betas": 2},
    "initiative": {"bead_count": 12, "est_pups": 6, "est_betas": 3},
}

# Transparent pricing priors, USD per Pup task. Local runtimes are $0; custom
# ``OpenRouter/<provider>/<model>`` strings fall back to DEFAULT_SPILLOVER_COST.
# ``glm-pro`` is calibrated to real OpenRouter GLM-5.4 pricing (~$0.60/1M in,
# ~$2.20/1M out) running at the --effort medium --max-turns 12 reviewer default
# (reserved strictly for P0/security/auth/billing/migrations).
MODEL_COST_USD_PER_PUP_TASK: dict[str, float] = {
    "local-basalt": 0.0,
    "local-vllm": 0.0,
    "helium": 0.0,
    "antigravity-helium": 0.0,
    "gemini-helium": 0.0,
    "qwen4": 0.012,
    "deepseek": 0.035,
    "glm": 0.025,
    "glm-pro": 0.12,
}
DEFAULT_SPILLOVER_COST_USD = 0.03

# Tiered Reviewer routing priors (wp-4yc.7 / wp-vvg.8): routine/P1/P2/P3 diffs
# route to $0 local-basalt (--effort max) and spill to $0 helium (native agy)
# when Basalt 2R slots are full; paid glm-pro (--effort medium, --max-turns 12)
# is reserved strictly for P0/security/auth/billing/migrations.
REVIEWER_ROUTING_PRIORS: dict[str, dict[str, Any]] = {
    "routine": {
        "model": "local-basalt",
        "spillover_model": "helium",
        "effort": "max",
        "spillover_effort": "medium",
        "max_turns": 50,
        "est_cost_usd": 0.0,
        "criteria": "routine/P1/P2/P3 diffs (any size/LOC) -> $0 local-basalt (--effort max), spilling to $0 helium (native agy) when Basalt 2R slots are full",
    },
    "deep": {
        "model": "glm-pro",
        "effort": "medium",
        "max_turns": 12,
        "est_cost_usd": MODEL_COST_USD_PER_PUP_TASK["glm-pro"],
        "criteria": "strictly P0, security, auth, oauth, billing, payment, stripe, migration, secret, credential, cve, rbac, or tier-3",
    },
}

DEFAULT_AVG_HOURS_PER_BEAD = 0.65

# Baseline quota burn, %/day, per platform when no live burn reading exists.
DEFAULT_BETA_BURN_PCT_PER_DAY: dict[str, float] = {
    "antigravity": 7.0,
    "claude": 9.5,
    "codex": 8.0,
    "openrouter": 0.0,
    "local-basalt": 0.0,
    "local-vllm": 0.0,
}

# Platforms whose packs carry a subscription quota cap.
_CAPPED_PLATFORMS = ("claude", "antigravity", "codex")

# --- small helpers ---------------------------------------------------------------


def _is_finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def _coerce_int(value: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
    """Best-effort int for tolerant read paths; never raises."""
    num: int | None = None
    try:
        if isinstance(value, bool):
            num = None
        elif isinstance(value, int):
            num = value
        elif isinstance(value, float) and value.is_integer():
            num = int(value)
        elif isinstance(value, str) and value.strip():
            num = int(value.strip())
    except (TypeError, ValueError):
        num = None
    if num is None:
        num = default
    if lo is not None and num < lo:
        num = lo
    if hi is not None and num > hi:
        num = hi
    return num


def _coerce_float(value: Any, default: float, lo: float | None = None, hi: float | None = None) -> float:
    """Best-effort finite float for tolerant read paths; never raises."""
    num: float | None = None
    try:
        if isinstance(value, bool):
            num = None
        elif isinstance(value, (int, float)):
            candidate = float(value)
            num = candidate if _is_finite(candidate) else None
        elif isinstance(value, str) and value.strip():
            candidate = float(value.strip())
            num = candidate if _is_finite(candidate) else None
    except (TypeError, ValueError):
        num = None
    if num is None:
        num = default
    if lo is not None and num < lo:
        num = lo
    if hi is not None and num > hi:
        num = hi
    return num


def _utc_now_iso(now_epoch: float | None = None) -> str:
    ts = time.time() if now_epoch is None else float(now_epoch)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso_epoch(value: Any) -> float | None:
    """Best-effort epoch seconds from an ISO-8601 string or a raw number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if _is_finite(num) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _session_role(sess: dict) -> str:
    """Lowercased role token from whichever key carries it (janitor convention)."""
    for key in ("role", "tier", "type", "kind", "agent_type", "thread_type"):
        val = sess.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _session_platform(sess: dict) -> str:
    """Best-effort platform id ('claude', 'local-basalt', ...) for a session row."""
    pid = str(sess.get("provider_id") or "").strip().lower()
    if pid in _CAPPED_PLATFORMS or pid in ("openrouter", "local-basalt", "local-vllm"):
        return pid
    for key in ("model", "resolved_model", "actual_model", "billing_label", "openrouter_model"):
        text = str(sess.get(key) or "").strip().lower()
        if not text:
            continue
        if "basalt" in text or "nvfp4" in text:
            return "local-basalt"
        if "vllm" in text:
            return "local-vllm"
        if "claude" in text:
            return "claude"
        if "gemini" in text or "antigravity" in text or "helium" in text or "agy" in text:
            return "antigravity"
        if "codex" in text or text.startswith("gpt") or "openai" in text:
            return "codex"
        if text.startswith("openrouter"):
            return "openrouter"
    return ""


def _model_platform_hint(model: Any) -> str:
    """Platform id inferred from a model id, for burn baselines; '' when unknown."""
    text = str(model or "").strip().lower()
    if not text:
        return ""
    if "antigravity" in text or "gemini" in text or "helium" in text:
        return "antigravity"
    if "codex" in text or text.startswith("gpt") or "openai" in text:
        return "codex"
    if "claude" in text:
        return "claude"
    return ""


_TERMINAL_USAGE_SUBTYPES = frozenset({
    "success", "error", "error_max_turns", "error_during_execution",
    "failed", "cancelled", "canceled",
})


def _session_usage_sources(sess: dict) -> list[dict]:
    """Candidate usage dicts on a session row (wrapper, inner usage, top level)."""
    out: list[dict] = []
    usage = sess.get("usage")
    if isinstance(usage, dict):
        out.append(usage)
        inner = usage.get("usage")
        if isinstance(inner, dict):
            out.append(inner)
    out.append(sess)
    return out


def _session_has_terminal_usage(sess: dict) -> bool:
    """Mirror of the server ghost rule: terminal usage subtype or an is_error flag."""
    for src in _session_usage_sources(sess):
        subtype = str(src.get("subtype") or "").strip().lower()
        if subtype in _TERMINAL_USAGE_SUBTYPES:
            return True
        if "is_error" in src:
            return True
    return False


def _session_is_actively_running(sess: Any) -> bool:
    """True when a 'running' label carries no terminal evidence behind it.

    Same rule as ``server._is_session_actively_running``: status must be
    'running', no ``finished_at``, not archived, and an exit code alone does not
    disqualify a row unless terminal usage evidence backs it.
    """
    if not isinstance(sess, dict):
        return False
    if str(sess.get("status") or "").strip().lower() != "running":
        return False
    if str(sess.get("finished_at") or "").strip():
        return False
    if bool(sess.get("archived")) or str(sess.get("archived_at") or "").strip():
        return False
    ec = sess.get("exit_code")
    has_exit = isinstance(ec, int) and not isinstance(ec, bool)
    if has_exit and _session_has_terminal_usage(sess):
        return False
    return True


def _running_sessions(sessions: Sequence[dict] | None) -> list[dict]:
    if not isinstance(sessions, (list, tuple)):
        return []
    return [s for s in sessions if isinstance(s, dict) and _session_is_actively_running(s)]


# --- policy validation & persistence ---------------------------------------------

_POLICY_LOCK = threading.RLock()


def _validate_bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _validate_int_range(value: Any, key: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and value.is_integer() and _is_finite(value):
        num = int(value)
    else:
        raise ValueError(f"{key} must be an integer")
    if not (lo <= num <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def _validate_float_range(value: Any, key: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    num = float(value)
    if not _is_finite(num):
        raise ValueError(f"{key} must be a finite number")
    if not (lo <= num <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def _is_valid_spillover_model(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    return text in ALLOWED_SPILLOVER_MODELS or bool(_OPENROUTER_MODEL_RE.match(text))


def _validate_spillover_model(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    text = value.strip()
    if not _is_valid_spillover_model(text):
        raise ValueError(
            f"{key} must be one of {', '.join(ALLOWED_SPILLOVER_MODELS)} "
            "or an 'OpenRouter/<provider>/<model>' string"
        )
    return text


def _validate_spillover_chain(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("spillover_chain must be a non-empty list of model ids")
    out: list[str] = []
    for item in value:
        token = _validate_spillover_model(item, "spillover_chain item")
        if token not in out:
            out.append(token)
    return out


def _validate_builder_spillover_policy(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"builder_spillover_policy must be one of: {', '.join(ALLOWED_BUILDER_SPILLOVER_POLICIES)}"
        )
    text = value.strip().lower()
    if text not in ALLOWED_BUILDER_SPILLOVER_POLICIES:
        raise ValueError(
            f"builder_spillover_policy must be one of: {', '.join(ALLOWED_BUILDER_SPILLOVER_POLICIES)}"
        )
    return text


def normalize_rented_node_policy(value: Any) -> str:
    """Normalize one raw ``rented_node_policy`` value — conservative, fail closed.

    The one parsing rule set shared by every surface that reads the key: the
    strict patch validator (:func:`_validate_rented_node_policy`), the config
    layering chain (``basalt_slots.read_rented_basalt_cap_config``) and the
    dispatch gate (``remote_basalt_adapter.adapter_enabled``). Always returns
    one of ``RENTED_NODE_POLICIES`` (wp-1j5.10 truth table):

    - ``True``/``False`` map through the legacy alias (``True`` -> ``overflow``,
      ``False`` -> ``off``) — the alias is accepted *anywhere* the key is;
    - a string is strip/lower-cased and must match the vocabulary verbatim;
    - **anything else present — blank, a typo, a wrong type, ``None`` — reads
      as ``"off"``**: a garbled policy never enables the node and never falls
      through to another statement that would. Callers that need to treat a
      key as *absent* (to defer to a lower-precedence layer) check presence
      themselves (``key in mapping`` / ``var in environ``); this function only
      ever decides the value of a value that was handed to it.

    Unlike the patch validator — which raises, because patch input is for a
    human or agent to fix — gate surfaces must never raise on garbage: they
    fail closed.
    """
    if isinstance(value, bool):
        return _RENTED_ENABLED_ALIAS_TRUE if value else DEFAULT_RENTED_NODE_POLICY
    if isinstance(value, str):
        text = value.strip().lower()
        if text in RENTED_NODE_POLICIES:
            return text
    return DEFAULT_RENTED_NODE_POLICY


def _validate_rented_node_policy(value: Any) -> str:
    """Validate ``rented_node_policy``; booleans map to overflow/off (wp-1j5.7).

    The strict sibling of :func:`normalize_rented_node_policy`: the same
    mapping rules, but patch input that a human or agent should fix raises
    instead of failing closed.
    """
    if isinstance(value, bool):
        return normalize_rented_node_policy(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"rented_node_policy must be one of: {', '.join(RENTED_NODE_POLICIES)}")
    text = value.strip().lower()
    if text not in RENTED_NODE_POLICIES:
        raise ValueError(f"rented_node_policy must be one of: {', '.join(RENTED_NODE_POLICIES)}")
    return text


def _validate_rented_basalt_cap(value: Any, key: str) -> int:
    """Validate a rented-node cap; it can never exceed the safe per-node 4 slots."""
    num = _validate_int_range(value, key, 1, MAX_UNSAFE_BASALT_PUP_CAP)
    if num > SAFE_RENTED_BASALT_PUP_CAP:
        raise ValueError(
            f"{key}={num} exceeds the safe per-node {SAFE_RENTED_BASALT_PUP_CAP}-slot rented cap "
            "(a second node adds capacity inside the existing envelope, it does not enlarge it)."
        )
    return num


def _validate_basalt_pup_cap(value: Any, allow_unsafe: bool) -> tuple[int, list[dict[str, Any]]]:
    """Cap validation with the unsafe-cap gate; returns (cap, warnings)."""
    num = _validate_int_range(value, "basalt_pup_cap", 1, MAX_UNSAFE_BASALT_PUP_CAP)
    warnings: list[dict[str, Any]] = []
    if num > SAFE_BASALT_PUP_CAP:
        if not allow_unsafe:
            raise ValueError(
                f"basalt_pup_cap={num} is above the safe {SAFE_BASALT_PUP_CAP}-slot cap: more than "
                f"{SAFE_BASALT_PUP_CAP} local Pups share the primary local compute KV cache and thrash it. "
                f"Pass allow_unsafe_basalt_cap=true to override (max {MAX_UNSAFE_BASALT_PUP_CAP})."
            )
        warnings.append({
            "code": "basalt_kv_thrash",
            "severity": "warn",
            "message": (
                f"basalt_pup_cap={num} is above the safe {SAFE_BASALT_PUP_CAP}-slot cap "
                f"(primary local compute KV thrash risk); accepted because allow_unsafe_basalt_cap=true."
            ),
        })
    return num, warnings


def validate_policy_patch(patch: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate a policy patch; returns (clean known keys, warnings).

    Raises ``ValueError`` for non-dict patches, unknown keys, wrong types,
    NaN/Inf, empty or invalid spill models, and unsafe Basalt caps without the
    explicit ``allow_unsafe_basalt_cap`` gate. The control flag itself is never
    returned as a policy field.
    """
    if not isinstance(patch, dict):
        raise ValueError("policy patch must be a dict")
    known = set(DEFAULT_FLEET_POLICY) | set(_POLICY_CONTROL_KEYS) | set(_DEPRECATED_POLICY_KEYS)
    unknown = [str(k) for k in patch if k not in known]
    if unknown:
        raise ValueError(f"unknown policy keys: {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    warnings: list[dict[str, Any]] = []

    allow_unsafe = patch.get("allow_unsafe_basalt_cap")
    if allow_unsafe is not None and not isinstance(allow_unsafe, bool):
        raise ValueError("allow_unsafe_basalt_cap must be a boolean")

    if "basalt_pup_cap" in patch:
        cap, cap_warnings = _validate_basalt_pup_cap(patch["basalt_pup_cap"], allow_unsafe is True)
        out["basalt_pup_cap"] = cap
        warnings.extend(cap_warnings)
    if "max_basalt_builders" in patch:
        bcap = _validate_int_range(patch["max_basalt_builders"], "max_basalt_builders", 1, MAX_UNSAFE_BASALT_PUP_CAP)
        out["max_basalt_builders"] = bcap
        if bcap > SAFE_BASALT_BUILDERS_CAP:
            warnings.append({
                "code": "basalt_builder_cap_unsafe",
                "severity": "warn",
                "message": (
                    f"max_basalt_builders={bcap} exceeds the Retro #2 safe {SAFE_BASALT_BUILDERS_CAP}-Builder "
                    "cap (Builder Done% drops sharply at 3-4 concurrent local-Basalt Builders)."
                ),
            })
    if "max_basalt_reviewers" in patch:
        rcap = _validate_int_range(patch["max_basalt_reviewers"], "max_basalt_reviewers", 1, MAX_UNSAFE_BASALT_PUP_CAP)
        out["max_basalt_reviewers"] = rcap
        if rcap > SAFE_BASALT_REVIEWERS_CAP:
            warnings.append({
                "code": "basalt_reviewer_cap_unsafe",
                "severity": "warn",
                "message": (
                    f"max_basalt_reviewers={rcap} exceeds the safe {SAFE_BASALT_REVIEWERS_CAP}-Reviewer "
                    "budget inside the 4-slot local-Basalt cap."
                ),
            })
    if "max_total_active_agents" in patch:
        acap = _validate_int_range(patch["max_total_active_agents"], "max_total_active_agents", 1, 50)
        out["max_total_active_agents"] = acap
        if acap > 12:
            warnings.append({
                "code": "active_agents_ceiling_unsafe",
                "severity": "warn",
                "message": (
                    f"max_total_active_agents={acap} exceeds 12: Retro #1 evidence shows fleet "
                    "Stopped% jumps 5.3x above 12 active agents (recommended ceiling: 10)."
                ),
            })
    if "builder_spillover_policy" in patch:
        out["builder_spillover_policy"] = _validate_builder_spillover_policy(patch["builder_spillover_policy"])
    if "allow_openrouter_spillover" in patch:
        out["allow_openrouter_spillover"] = _validate_bool(
            patch["allow_openrouter_spillover"], "allow_openrouter_spillover"
        )
    if "allow_den_lead_engine_switch" in patch:
        out["allow_den_lead_engine_switch"] = _validate_bool(
            patch["allow_den_lead_engine_switch"], "allow_den_lead_engine_switch"
        )
    if "spillover_model" in patch:
        out["spillover_model"] = _validate_spillover_model(patch["spillover_model"], "spillover_model")
    if "spillover_chain" in patch:
        out["spillover_chain"] = _validate_spillover_chain(patch["spillover_chain"])
    if "target_beta_cap" in patch:
        out["target_beta_cap"] = _validate_int_range(patch["target_beta_cap"], "target_beta_cap", 1, 12)
    if "max_total_seats" in patch:
        out["max_total_seats"] = _validate_int_range(patch["max_total_seats"], "max_total_seats", 1, 50)
    if "max_pups_per_beta" in patch:
        out["max_pups_per_beta"] = _validate_int_range(patch["max_pups_per_beta"], "max_pups_per_beta", 1, 6)
    if "off_peak_discount_factor" in patch:
        # Deprecated (wp-e3l.27): still validated so malformed legacy values keep
        # raising ValueError, but never persisted and never used in any math.
        _validate_float_range(
            patch["off_peak_discount_factor"], "off_peak_discount_factor", 0.5, 1.0
        )
        warnings.append({
            "code": "deprecated_policy_key",
            "severity": "info",
            "message": (
                "off_peak_discount_factor is deprecated and ignored: Fleet Planner uses "
                "live burn telemetry with no synthetic off-peak discount."
            ),
        })
    if "tight_headroom_ratio" in patch:
        out["tight_headroom_ratio"] = _validate_float_range(
            patch["tight_headroom_ratio"], "tight_headroom_ratio", 1.01, 2.0
        )
    if "rented_node_policy" in patch:
        out["rented_node_policy"] = _validate_rented_node_policy(patch["rented_node_policy"])
    for key in ("rented_basalt_pup_cap", "rented_basalt_builders", "rented_basalt_reviewers"):
        if key in patch:
            out[key] = _validate_rented_basalt_cap(patch[key], key)
    if "rented_budget_cap_usd" in patch:
        out["rented_budget_cap_usd"] = _validate_float_range(
            patch["rented_budget_cap_usd"], "rented_budget_cap_usd", 0.0, 1000.0
        )
    if "rented_max_wall_hours" in patch:
        out["rented_max_wall_hours"] = _validate_float_range(
            patch["rented_max_wall_hours"], "rented_max_wall_hours", 0.0, 720.0
        )
    return out, warnings


def _fresh_default_policy() -> dict[str, Any]:
    cfg = dict(DEFAULT_FLEET_POLICY)
    cfg["spillover_chain"] = list(DEFAULT_SPILLOVER_CHAIN)
    return cfg


def normalize_policy(raw: Any) -> dict[str, Any]:
    """Merge ``raw`` over the defaults, falling back per-key on invalid values."""
    cfg = _fresh_default_policy()
    if not isinstance(raw, dict):
        return cfg
    try:
        if "basalt_pup_cap" in raw:
            cfg["basalt_pup_cap"] = _validate_int_range(
                raw["basalt_pup_cap"], "basalt_pup_cap", 1, MAX_UNSAFE_BASALT_PUP_CAP
            )
    except ValueError:
        pass
    try:
        if "allow_openrouter_spillover" in raw:
            cfg["allow_openrouter_spillover"] = _validate_bool(
                raw["allow_openrouter_spillover"], "allow_openrouter_spillover"
            )
    except ValueError:
        pass
    try:
        if "allow_den_lead_engine_switch" in raw:
            cfg["allow_den_lead_engine_switch"] = _validate_bool(
                raw["allow_den_lead_engine_switch"], "allow_den_lead_engine_switch"
            )
    except ValueError:
        pass
    try:
        if "spillover_model" in raw:
            cfg["spillover_model"] = _validate_spillover_model(raw["spillover_model"], "spillover_model")
    except ValueError:
        pass
    try:
        if "spillover_chain" in raw:
            cfg["spillover_chain"] = _validate_spillover_chain(raw["spillover_chain"])
    except ValueError:
        pass
    for key, lo, hi in (
        ("max_basalt_builders", 1, MAX_UNSAFE_BASALT_PUP_CAP),
        ("max_basalt_reviewers", 1, MAX_UNSAFE_BASALT_PUP_CAP),
        ("max_total_active_agents", 1, 50),
        ("target_beta_cap", 1, 12),
        ("max_total_seats", 1, 50),
        ("max_pups_per_beta", 1, 6),
        ("rented_basalt_pup_cap", 1, SAFE_RENTED_BASALT_PUP_CAP),
        ("rented_basalt_builders", 1, SAFE_RENTED_BASALT_BUILDERS_CAP),
        ("rented_basalt_reviewers", 1, SAFE_RENTED_BASALT_REVIEWERS_CAP),
    ):
        try:
            if key in raw:
                cfg[key] = _validate_int_range(raw[key], key, lo, hi)
        except ValueError:
            pass
    try:
        if "rented_node_policy" in raw:
            cfg["rented_node_policy"] = _validate_rented_node_policy(raw["rented_node_policy"])
    except ValueError:
        pass
    try:
        if "rented_budget_cap_usd" in raw:
            cfg["rented_budget_cap_usd"] = _validate_float_range(
                raw["rented_budget_cap_usd"], "rented_budget_cap_usd", 0.0, 1000.0
            )
    except ValueError:
        pass
    try:
        if "rented_max_wall_hours" in raw:
            cfg["rented_max_wall_hours"] = _validate_float_range(
                raw["rented_max_wall_hours"], "rented_max_wall_hours", 0.0, 720.0
            )
    except ValueError:
        pass
    try:
        if "builder_spillover_policy" in raw:
            cfg["builder_spillover_policy"] = _validate_builder_spillover_policy(
                raw["builder_spillover_policy"]
            )
    except ValueError:
        pass
    # Deprecated keys (``off_peak_discount_factor``) are intentionally absent:
    # legacy disk files carrying them are safely ignored and never returned.
    try:
        if "tight_headroom_ratio" in raw:
            cfg["tight_headroom_ratio"] = _validate_float_range(
                raw["tight_headroom_ratio"], "tight_headroom_ratio", 1.01, 2.0
            )
    except ValueError:
        pass
    return cfg


def _read_json_file(path: pathlib.Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: pathlib.Path, data: Any) -> bool:
    """Write JSON atomically (temp file + ``os.replace``), UTF-8, LF, no BOM."""
    tmp: pathlib.Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, default=str)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except (OSError, ValueError):
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def get_fleet_policy(path: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Current fleet policy; never fails on a corrupt or missing file."""
    target = pathlib.Path(path) if path else default_fleet_policy_path()
    return normalize_policy(_read_json_file(target))


def update_fleet_policy(
    patch: Any, path: pathlib.Path | str | None = None
) -> dict[str, Any]:
    """Validate ``patch``, merge onto the current policy and persist atomically."""
    clean, warnings = validate_policy_patch(patch)
    target = pathlib.Path(path) if path else default_fleet_policy_path()
    with _POLICY_LOCK:
        current = normalize_policy(_read_json_file(target))
        current.update(clean)
        if not _atomic_write_json(target, current):
            raise RuntimeError(f"could not write fleet policy to {target}")
        updated = normalize_policy(current)
        return {
            "ok": True,
            "policy": updated,
            "defaults": _fresh_default_policy(),
            "warnings": warnings,
        }


# --- quote contract helpers & apply audit (wp-4yc.4) --------------------------------

_AUDIT_LOCK = threading.RLock()

# Read-time alias for the canonical ``basalt_pup_cap`` policy key. Accepted in
# proposed patches for quotes and applies; never persisted under its own name.
_BASALT_CAP_ALIAS = "local_basalt_max_concurrent"


class FleetApplyError(Exception):
    """A structured fleet-apply failure with an HTTP status and error code."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details) if isinstance(details, dict) else {}


def compute_policy_fingerprint(policy: dict[str, Any] | None) -> str:
    """Stable 16-hex fingerprint of a normalized policy (deterministic, pure)."""
    pol = normalize_policy(policy)
    blob = json.dumps(pol, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def compute_policy_quote_hash(
    policy: dict[str, Any] | None, proposed_patch: dict[str, Any] | None = None
) -> str:
    """Full 64-hex SHA-256 over the canonical (schema, fingerprint, patch) dict.

    ``proposed_patch`` must already be a clean, control-key-free patch; control
    keys such as ``allow_unsafe_basalt_cap`` are never part of the hash.
    """
    canonical_patch: dict[str, Any] = {}
    if isinstance(proposed_patch, dict):
        for key, value in proposed_patch.items():
            if key in _POLICY_CONTROL_KEYS or key in _DEPRECATED_POLICY_KEYS or key == _BASALT_CAP_ALIAS:
                continue
            canonical_patch[str(key)] = value
    canonical = {
        "schema_version": FLEET_QUOTE_SCHEMA_VERSION,
        "policy_fingerprint": compute_policy_fingerprint(policy),
        "proposed_policy_patch": canonical_patch,
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def append_fleet_audit_entry(
    entry: dict[str, Any], path: pathlib.Path | str | None = None
) -> dict[str, Any]:
    """Append one immutable JSONL audit line; returns the entry. Creates dirs."""
    target = pathlib.Path(path) if path else default_fleet_audit_path()
    with _AUDIT_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
    return entry


def read_fleet_audit_entries(
    limit: int = 50, path: pathlib.Path | str | None = None
) -> list[dict[str, Any]]:
    """Newest-first audit entries; strictly read-only (never creates anything)."""
    target = pathlib.Path(path) if path else default_fleet_audit_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    entries: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    if limit <= 0:
        return []
    return entries[-limit:][::-1]


def _normalize_proposed_patch_for_quote(raw_patch: Any) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Validate a proposed patch for a read-only quote.

    Returns ``(clean_patch, tier3_flags, requires_unsafe_basalt_ack)``. Unlike
    :func:`validate_policy_patch` an above-safe ``basalt_pup_cap`` is allowed
    (the quote is read-only) but recorded as a Tier-3 warning flag. Unknown
    keys and wrong types still raise ``ValueError``.
    """
    if raw_patch is None:
        return {}, [], False
    if not isinstance(raw_patch, dict):
        raise ValueError("proposed_policy_patch must be a dict")

    patch: dict[str, Any] = {}
    for key, value in raw_patch.items():
        k = str(key)
        if k == _BASALT_CAP_ALIAS:
            if "basalt_pup_cap" in raw_patch and raw_patch["basalt_pup_cap"] != value:
                raise ValueError(
                    f"{_BASALT_CAP_ALIAS} and basalt_pup_cap disagree; provide one of them"
                )
            patch["basalt_pup_cap"] = value
        else:
            patch[k] = value

    known = set(DEFAULT_FLEET_POLICY) | set(_POLICY_CONTROL_KEYS) | set(_DEPRECATED_POLICY_KEYS)
    unknown = sorted(str(k) for k in patch if k not in known)
    if unknown:
        raise ValueError(f"unknown policy keys: {', '.join(unknown)}")

    allow_unsafe = patch.get("allow_unsafe_basalt_cap")
    if allow_unsafe is not None and not isinstance(allow_unsafe, bool):
        raise ValueError("allow_unsafe_basalt_cap must be a boolean")

    clean: dict[str, Any] = {}
    tier3_flags: list[dict[str, Any]] = []
    requires_ack = False

    if "basalt_pup_cap" in patch:
        # Read-only: allow 1..MAX without raising, but flag above-safe caps.
        cap_val = patch["basalt_pup_cap"]
        if isinstance(cap_val, bool):
            raise ValueError("basalt_pup_cap must be an integer")
        if isinstance(cap_val, int):
            cap_num = cap_val
        elif isinstance(cap_val, float) and cap_val.is_integer() and _is_finite(cap_val):
            cap_num = int(cap_val)
        else:
            raise ValueError("basalt_pup_cap must be an integer")
        if not (1 <= cap_num <= MAX_UNSAFE_BASALT_PUP_CAP):
            raise ValueError(f"basalt_pup_cap must be between 1 and {MAX_UNSAFE_BASALT_PUP_CAP}")
        clean["basalt_pup_cap"] = cap_num
        if cap_num > SAFE_BASALT_PUP_CAP:
            requires_ack = True
            tier3_flags.append({
                "code": "tier3_unsafe_basalt_cap",
                "severity": "warn",
                "tier": 3,
                "requires_flag": "allow_unsafe_basalt_cap",
                "message": (
                    f"basalt_pup_cap={cap_num} is above the safe {SAFE_BASALT_PUP_CAP}-slot cap: "
                    f"Pups past slot {SAFE_BASALT_PUP_CAP} share the primary local compute KV cache and "
                    "thrash it. Applying requires the explicit allow_unsafe_basalt_cap gate."
                ),
            })
    if "max_basalt_builders" in patch:
        clean["max_basalt_builders"] = _validate_int_range(
            patch["max_basalt_builders"], "max_basalt_builders", 1, MAX_UNSAFE_BASALT_PUP_CAP
        )
        if clean["max_basalt_builders"] > SAFE_BASALT_BUILDERS_CAP:
            tier3_flags.append({
                "code": "tier3_unsafe_basalt_builders",
                "severity": "warn",
                "tier": 3,
                "message": (
                    f"max_basalt_builders={clean['max_basalt_builders']} exceeds the safe "
                    f"{SAFE_BASALT_BUILDERS_CAP}-Builder local-Basalt cap."
                ),
            })
    if "max_basalt_reviewers" in patch:
        clean["max_basalt_reviewers"] = _validate_int_range(
            patch["max_basalt_reviewers"], "max_basalt_reviewers", 1, MAX_UNSAFE_BASALT_PUP_CAP
        )
    if "max_total_active_agents" in patch:
        clean["max_total_active_agents"] = _validate_int_range(
            patch["max_total_active_agents"], "max_total_active_agents", 1, 50
        )
        if clean["max_total_active_agents"] > 12:
            tier3_flags.append({
                "code": "tier3_high_max_total_active_agents",
                "severity": "warn",
                "tier": 3,
                "message": (
                    f"max_total_active_agents={clean['max_total_active_agents']} exceeds 12 "
                    "(Stopped% jumps 5.3x above 12 active agents; default ceiling is 10)."
                ),
            })
    if "builder_spillover_policy" in patch:
        clean["builder_spillover_policy"] = _validate_builder_spillover_policy(
            patch["builder_spillover_policy"]
        )
    if "allow_openrouter_spillover" in patch:
        clean["allow_openrouter_spillover"] = _validate_bool(
            patch["allow_openrouter_spillover"], "allow_openrouter_spillover"
        )
    if "spillover_model" in patch:
        clean["spillover_model"] = _validate_spillover_model(
            patch["spillover_model"], "spillover_model"
        )
    if "spillover_chain" in patch:
        clean["spillover_chain"] = _validate_spillover_chain(patch["spillover_chain"])
    if "target_beta_cap" in patch:
        clean["target_beta_cap"] = _validate_int_range(
            patch["target_beta_cap"], "target_beta_cap", 1, 12
        )
        if clean["target_beta_cap"] > 6:
            tier3_flags.append({
                "code": "tier3_high_target_beta_cap",
                "severity": "warn",
                "tier": 3,
                "message": (
                    f"target_beta_cap={clean['target_beta_cap']} is above 6: a large Beta roster "
                    "consumes quota fast; confirm this is intended."
                ),
            })
    if "max_total_seats" in patch:
        clean["max_total_seats"] = _validate_int_range(
            patch["max_total_seats"], "max_total_seats", 1, 50
        )
        if clean["max_total_seats"] > 20:
            tier3_flags.append({
                "code": "tier3_high_max_total_seats",
                "severity": "warn",
                "tier": 3,
                "message": (
                    f"max_total_seats={clean['max_total_seats']} is above 20: a large seat cap "
                    "can oversubscribe the fleet; confirm this is intended."
                ),
            })
    if "max_pups_per_beta" in patch:
        clean["max_pups_per_beta"] = _validate_int_range(
            patch["max_pups_per_beta"], "max_pups_per_beta", 1, 6
        )
    if "off_peak_discount_factor" in patch:
        # Deprecated (wp-e3l.27): validated for backwards safety but never
        # included in ``clean``, so it can never change quote_hash/changed_keys.
        _validate_float_range(
            patch["off_peak_discount_factor"], "off_peak_discount_factor", 0.5, 1.0
        )
    if "tight_headroom_ratio" in patch:
        clean["tight_headroom_ratio"] = _validate_float_range(
            patch["tight_headroom_ratio"], "tight_headroom_ratio", 1.01, 2.0
        )
    if "rented_node_policy" in patch:
        clean["rented_node_policy"] = _validate_rented_node_policy(patch["rented_node_policy"])
    for key in ("rented_basalt_pup_cap", "rented_basalt_builders", "rented_basalt_reviewers"):
        if key in patch:
            clean[key] = _validate_rented_basalt_cap(patch[key], key)
    if "rented_budget_cap_usd" in patch:
        clean["rented_budget_cap_usd"] = _validate_float_range(
            patch["rented_budget_cap_usd"], "rented_budget_cap_usd", 0.0, 1000.0
        )
    if "rented_max_wall_hours" in patch:
        clean["rented_max_wall_hours"] = _validate_float_range(
            patch["rented_max_wall_hours"], "rented_max_wall_hours", 0.0, 720.0
        )
    return clean, tier3_flags, requires_ack


def _snapshot_target_is_human_only(snapshot: dict[str, Any] | None, target_project: str | None) -> bool:
    """True when the snapshot marks ``target_project`` as human-only (Tier-3)."""
    if not isinstance(snapshot, dict) or not target_project:
        return False
    projects = snapshot.get("projects")
    if not isinstance(projects, (list, tuple)):
        return False
    want = str(target_project).strip().lower()
    if not want:
        return False
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        keys = {
            str(proj.get("id") or "").strip().lower(),
            str(proj.get("slug") or "").strip().lower(),
            str(proj.get("project_id") or "").strip().lower(),
        }
        if want not in keys:
            continue
        if proj.get("human_only") is True:
            return True
        delegation = proj.get("permission_delegation")
        if isinstance(delegation, dict) and str(delegation.get("mode") or "").strip().lower() == "human_only":
            return True
    return False


# --- core worker split -----------------------------------------------------------


def _is_helium_spillover_model(model: Any) -> bool:
    """True when a spillover model string targets Gemini 4 Helium ($0 Antigravity Plan)."""
    text = str(model or "").strip().lower()
    return text in ("helium", "antigravity-helium", "gemini-helium") or text.startswith("gemini-helium-")


def _antigravity_quota_pct_from_pace(pace: Any) -> float | None:
    """Extract live Antigravity quota utilization (%) from a fleet pace payload, or None."""
    if not isinstance(pace, dict):
        return None
    packs = pace.get("packs")
    if not isinstance(packs, (list, tuple)):
        return None
    found: list[float] = []
    for entry in packs:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("platform") or "").strip().lower() != "antigravity":
            continue
        if bool(entry.get("exhausted")):
            found.append(100.0)
            continue
        used = _coerce_float(entry.get("used_pct"), -1.0)
        if used >= 0.0:
            found.append(min(100.0, used))
    return max(found) if found else None


def _resolve_antigravity_spillover_max_pct(env: dict[str, str] | None = None) -> float:
    environ = os.environ if env is None else env
    raw = str(environ.get("ANTIGRAVITY_SPILLOVER_MAX_PCT", "") or "").strip()
    if raw:
        val = _coerce_float(raw, DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT, 1.0, 100.0)
        return val
    return DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT


def compute_worker_split(
    desired_pups: int,
    *,
    basalt_cap: int = SAFE_BASALT_PUP_CAP,
    allow_openrouter_spillover: bool = True,
    spillover_model: str = "helium",
    spillover_chain: Sequence[str] = DEFAULT_SPILLOVER_CHAIN,
    basalt_online: bool = True,
    max_basalt_builders: int | None = None,
    max_basalt_reviewers: int | None = None,
    desired_reviewers: int = 0,
    builder_spillover_policy: str | None = None,
    antigravity_quota_pct: float | None = None,
    antigravity_spillover_max_pct: float | None = None,
    agy_available: bool = True,
) -> dict[str, Any]:
    """Place ``desired_pups`` on Basalt slots first, then spillover, then queue.

    Pure and deterministic: local Basalt seats are free and fast but bounded by
    the safe slot cap (2 Builders + 2 Reviewers <= 4; KV thrash above it).
    When ``spillover_model`` is Gemini 4 Helium (``helium`` / ``antigravity-helium``),
    the quota-aware gate automatically skips Helium and falls through to the
    OpenRouter chain (``qwen4 -> deepseek -> glm``) when Antigravity quota is
    ``>= antigravity_spillover_max_pct`` (default 95%) or ``agy`` CLI is unavailable.
    When ``builder_spillover_policy="queue"`` is selected, excess Builders past
    ``max_basalt_builders`` queue for $0 local-basalt rather than spilling big
    monolith edits to Flash models.
    """
    desired = max(0, _coerce_int(desired_pups, 0, 0))
    desired_rev = max(0, _coerce_int(desired_reviewers, 0, 0))
    cap = max(0, _coerce_int(basalt_cap, SAFE_BASALT_PUP_CAP, 0, MAX_UNSAFE_BASALT_PUP_CAP))
    eff_builder_cap = min(
        cap,
        max(0, _coerce_int(max_basalt_builders, SAFE_BASALT_BUILDERS_CAP, 0, MAX_UNSAFE_BASALT_PUP_CAP)),
    )
    eff_reviewer_cap = min(
        cap,
        max(0, _coerce_int(max_basalt_reviewers, SAFE_BASALT_REVIEWERS_CAP, 0, MAX_UNSAFE_BASALT_PUP_CAP)),
    )
    policy_mode = (
        str(builder_spillover_policy).strip().lower()
        if isinstance(builder_spillover_policy, str) and builder_spillover_policy.strip().lower() in ALLOWED_BUILDER_SPILLOVER_POLICIES
        else "spillover"
    )
    online = bool(basalt_online)

    raw_chain = [str(m) for m in (spillover_chain or ()) if str(m).strip()] or list(DEFAULT_SPILLOVER_CHAIN)
    requested_spillover_model = str(spillover_model or "").strip() or raw_chain[0]
    eff_chain: list[str] = [requested_spillover_model]
    for item in raw_chain:
        if item not in eff_chain:
            eff_chain.append(item)

    threshold_pct = (
        _coerce_float(antigravity_spillover_max_pct, DEFAULT_ANTIGRAVITY_SPILLOVER_MAX_PCT, 1.0, 100.0)
        if antigravity_spillover_max_pct is not None
        else _resolve_antigravity_spillover_max_pct()
    )
    agy_pct = (
        _coerce_float(antigravity_quota_pct, -1.0, 0.0, 100.0)
        if antigravity_quota_pct is not None
        else None
    )
    if agy_pct is not None and agy_pct < 0.0:
        agy_pct = None

    spillover_skipped: list[str] = []
    spillover_skip_reason = ""
    if _is_helium_spillover_model(requested_spillover_model):
        if not agy_available:
            spillover_skip_reason = "agy_cli_unavailable"
        elif agy_pct is not None and agy_pct >= threshold_pct:
            spillover_skip_reason = "antigravity_quota_exhausted"
    if spillover_skip_reason:
        spillover_skipped = [m for m in eff_chain if _is_helium_spillover_model(m)]
        eff_chain = [m for m in eff_chain if not _is_helium_spillover_model(m)]
        if not eff_chain:
            eff_chain = list(DEFAULT_OPENROUTER_SPILLOVER_CHAIN)
    effective_spillover_model = eff_chain[0]
    spillover_is_plan = _is_helium_spillover_model(effective_spillover_model)
    spillover_billing_source = "plan" if spillover_is_plan else "openrouter_api"
    spillover_billing_label = (
        "Antigravity Plan ($0 API cash · shared quota)" if spillover_is_plan else "OpenRouter API"
    )

    warnings: list[dict[str, Any]] = []
    if spillover_skip_reason:
        if spillover_skip_reason == "agy_cli_unavailable":
            skip_detail = "agy CLI is unavailable"
        else:
            skip_detail = f"Antigravity quota is {agy_pct:.1f}% (>= {threshold_pct:.0f}% gate)"
        warnings.append({
            "code": "helium_spillover_skipped",
            "severity": "info",
            "message": (
                f"Skipped {requested_spillover_model} spillover ({skip_detail}); "
                f"falling through to {effective_spillover_model} (OpenRouter)."
            ),
        })

    if policy_mode == "queue":
        basalt_builders = min(desired, eff_builder_cap) if online else 0
        remaining_for_rev = max(0, cap - basalt_builders) if online else 0
        basalt_reviewers = min(desired_rev, min(eff_reviewer_cap, remaining_for_rev)) if online else 0
        basalt_pups = basalt_builders
        queued_builders = max(0, desired - basalt_builders)
        spillover_pups = 0
        queued_pups = queued_builders
        effective_pups = basalt_pups
        if queued_builders > 0 and online:
            warnings.append({
                "code": "builder_queue_first",
                "severity": "info",
                "message": (
                    f"Queue-first Builder policy: {queued_builders} excess Builder(s) beyond the "
                    f"{eff_builder_cap}-Builder local-Basalt cap queue for $0 local-basalt rather "
                    f"than spilling big edits to {effective_spillover_model}."
                ),
            })
    else:
        basalt_pups = min(desired, cap) if online else 0
        basalt_builders = min(basalt_pups, eff_builder_cap)
        remaining_for_rev = max(0, cap - basalt_pups) if online else 0
        basalt_reviewers = min(desired_rev, min(eff_reviewer_cap, remaining_for_rev)) if online else 0
        overflow = max(0, desired - basalt_pups)
        if allow_openrouter_spillover:
            spillover_pups = overflow
            queued_pups = 0
        else:
            spillover_pups = 0
            queued_pups = overflow
        queued_builders = queued_pups
        effective_pups = basalt_pups + spillover_pups

    kv_thrash_risk = cap > SAFE_BASALT_PUP_CAP

    if kv_thrash_risk:
        warnings.append({
            "code": "basalt_kv_thrash",
            "severity": "warn" if cap <= 6 else "critical",
            "message": (
                f"Basalt slot cap {cap} is above the safe {SAFE_BASALT_PUP_CAP}: Pups past slot "
                f"{SAFE_BASALT_PUP_CAP} share the primary local compute KV cache and each extra Pup "
                "degrades the rest (local KV thrash). Prefer spillover models for the overflow."
            ),
        })
    if not online and desired > 0:
        tail = "" if (allow_openrouter_spillover and policy_mode != "queue") else " Excess Builders queue until Basalt returns."
        if not allow_openrouter_spillover:
            tail = " Spillover is disabled, so they queue."
        warnings.append({
            "code": "basalt_offline",
            "severity": "warn",
            "message": (
                f"Local Basalt is offline: {desired} requested Pup(s) cannot use the $0 local "
                f"seats.{tail}"
            ),
        })
    if queued_pups > 0 and not allow_openrouter_spillover:
        warnings.append({
            "code": "spillover_disabled_throttled",
            "severity": "warn",
            "message": (
                f"OpenRouter spillover is disabled: {queued_pups} Pup(s) beyond the {basalt_pups} "
                "Basalt seat(s) are queued instead of running."
            ),
        })

    return {
        "desired_pups": desired,
        "desired_reviewers": desired_rev,
        "effective_pups": effective_pups,
        "basalt_pups": basalt_pups,
        "basalt_builders": basalt_builders,
        "basalt_reviewers": basalt_reviewers,
        "basalt_slot_cap": cap,
        "safe_basalt_slot_cap": SAFE_BASALT_PUP_CAP,
        "max_basalt_builders": eff_builder_cap,
        "max_basalt_reviewers": eff_reviewer_cap,
        "basalt_online": online,
        "spillover_pups": spillover_pups,
        "spillover_model": effective_spillover_model,
        "requested_spillover_model": requested_spillover_model,
        "spillover_chain": eff_chain,
        "spillover_skipped": spillover_skipped,
        "spillover_skip_reason": spillover_skip_reason,
        "spillover_billing_source": spillover_billing_source,
        "spillover_billing_label": spillover_billing_label,
        "spillover_uses_antigravity_quota": spillover_is_plan,
        "allow_openrouter_spillover": bool(allow_openrouter_spillover),
        "builder_spillover_policy": policy_mode,
        "queued_pups": queued_pups,
        "queued_builders": queued_builders,
        "kv_thrash_risk": kv_thrash_risk,
        "warnings": warnings,
    }


def compute_worker_split_multi_node(
    desired_pups: int,
    *,
    local_cap: int = SAFE_BASALT_PUP_CAP,
    local_builders: int = SAFE_BASALT_BUILDERS_CAP,
    local_reviewers: int = SAFE_BASALT_REVIEWERS_CAP,
    rented_policy: str = DEFAULT_RENTED_NODE_POLICY,
    rented_cap: int = SAFE_RENTED_BASALT_PUP_CAP,
    rented_builders: int = SAFE_RENTED_BASALT_BUILDERS_CAP,
    rented_reviewers: int = SAFE_RENTED_BASALT_REVIEWERS_CAP,
    rented_healthy: bool = True,
    rented_budget_ok: bool = True,
    desired_reviewers: int = 0,
    max_total_active_agents: int = DEFAULT_MAX_TOTAL_ACTIVE_AGENTS,
    **local_kwargs: Any,
) -> dict[str, Any]:
    """Place Pups across the local node and the opt-in rented node (wp-1j5.7).

    Routing order (spec §3.1): 1) ``rented_policy == "off"`` -> local only, exactly
    today's behaviour; 2) local slots first; 3) overflow to the rented node only
    when it is enabled + healthy + within budget; 4) the existing OpenRouter/queue
    chain handles whatever neither node can take. ``parallel`` fills both nodes.

    The two nodes never add up past ``max_total_active_agents``: the returned
    ``basalt_pups`` + ``rented_pups`` is capped at the remaining global headroom,
    so a second node adds capacity *inside* the existing envelope.
    """
    desired = max(0, _coerce_int(desired_pups, 0, 0))
    desired_rev = max(0, _coerce_int(desired_reviewers, 0, 0))
    # wp-1j5.10: the one conservative parser — a garbled policy reads as "off",
    # never as "something other than off".
    policy_mode = normalize_rented_node_policy(rented_policy)
    # The rented node is eligible only when it is turned on AND healthy AND funded.
    rented_eligible = policy_mode != "off" and bool(rented_healthy) and bool(rented_budget_ok)
    rcap = max(0, min(SAFE_RENTED_BASALT_PUP_CAP, _coerce_int(rented_cap, SAFE_RENTED_BASALT_PUP_CAP, 0)))
    rbuild = max(0, min(rcap, _coerce_int(rented_builders, SAFE_RENTED_BASALT_BUILDERS_CAP, 0)))
    rrev = max(0, min(rcap, _coerce_int(rented_reviewers, SAFE_RENTED_BASALT_REVIEWERS_CAP, 0)))

    # Local node placement (unchanged single-node math, reused).
    local = compute_worker_split(
        desired,
        basalt_cap=local_cap,
        max_basalt_builders=local_builders,
        max_basalt_reviewers=local_reviewers,
        desired_reviewers=desired_rev,
        **local_kwargs,
    )
    local_pups = int(local["basalt_pups"])
    local_builders_n = int(local["basalt_builders"])
    local_reviewers_n = int(local["basalt_reviewers"])

    global_ceiling = max(0, _coerce_int(max_total_active_agents, DEFAULT_MAX_TOTAL_ACTIVE_AGENTS, 0, 50))
    headroom = max(0, global_ceiling - local_pups)

    # How many of the un-placed Pups the rented node may take (up to its own cap).
    remaining = max(0, desired - local_pups)
    rented_want = min(remaining, rcap)
    rented_pups = min(rented_want, headroom) if rented_eligible else 0
    # Builders are a subset of the node's total: place up to the node's builder cap.
    rented_builders_n = min(rented_pups, rbuild)
    rented_reviewers_n = min(max(0, rented_pups - rented_builders_n), rrev)

    # Whatever neither node placed falls through to the existing spillover/queue.
    residual = max(0, desired - local_pups - rented_pups)
    spill = compute_worker_split(residual, basalt_cap=0, basalt_online=False, **local_kwargs)
    spillover_pups = int(spill["spillover_pups"])
    queued_pups = int(spill["queued_pups"])
    spillover_model = spill["spillover_model"]

    # Any excess above the global ceiling is queued, never run, on either node.
    over_ceiling = max(0, (local_pups + rented_pups) - global_ceiling)
    if over_ceiling:
        if policy_mode == "parallel":
            cut = min(over_ceiling, rented_pups)
            rented_pups -= cut
            over_ceiling -= cut
        if over_ceiling:
            cut = min(over_ceiling, local_pups)
            local_pups -= cut
            local_builders_n = min(local_builders_n, local_pups)
            local_reviewers_n = min(local_reviewers_n, local_pups)
            queued_pups += cut
    total_active = local_pups + rented_pups

    warnings = list(local["warnings"])
    if policy_mode != "off" and not rented_healthy:
        warnings.append({
            "code": "rented_node_unhealthy",
            "severity": "warn",
            "message": "Rented node is unhealthy: its Pups fall back to the local node and spillover chain.",
        })
    if policy_mode != "off" and not rented_budget_ok:
        warnings.append({
            "code": "rented_budget_exhausted",
            "severity": "warn",
            "message": "Rented node budget is exhausted: no new dispatch until the pilot ledger allows it.",
        })
    if total_active >= global_ceiling and (remaining or residual):
        warnings.append({
            "code": "global_agent_ceiling_reached",
            "severity": "warn",
            "message": (
                f"{total_active} workers meet the {global_ceiling}-agent ceiling: excess Pups queue "
                "rather than run on either node (the rented node adds capacity inside the envelope)."
            ),
        })

    return {
        "desired_pups": desired,
        "desired_reviewers": desired_rev,
        "rented_node_policy": policy_mode,
        "rented_node_eligible": rented_eligible,
        "local_node_id": "local-basalt",
        "rented_node_id": "rented-basalt",
        "local_pups": local_pups,
        "local_builders": local_builders_n,
        "local_reviewers": local_reviewers_n,
        "local_slot_cap": int(local["basalt_slot_cap"]),
        "rented_pups": rented_pups,
        "rented_builders": rented_builders_n,
        "rented_reviewers": rented_reviewers_n,
        "rented_slot_cap": rcap,
        "rented_slots_available": max(0, rcap - rented_pups),
        "total_active_workers": total_active,
        "max_total_active_agents": global_ceiling,
        "global_ceiling_headroom": max(0, global_ceiling - total_active),
        "basalt_pups": local_pups,
        "spillover_pups": spillover_pups,
        "spillover_model": spillover_model,
        "queued_pups": queued_pups,
        "effective_pups": local_pups + rented_pups + spillover_pups,
        "warnings": warnings,
    }


def _cost_per_pup_task(model: Any) -> float:
    """Transparent per-task USD prior; unknown models fall back to the default."""
    text = str(model or "").strip()
    if not text:
        return DEFAULT_SPILLOVER_COST_USD
    if text in MODEL_COST_USD_PER_PUP_TASK:
        return MODEL_COST_USD_PER_PUP_TASK[text]
    if _is_valid_spillover_model(text):
        return DEFAULT_SPILLOVER_COST_USD
    return DEFAULT_SPILLOVER_COST_USD


# --- pace & runway engine -----------------------------------------------------------


def _resolve_default_platform_fallback() -> str:
    """Provider-agnostic platform fallback (wp-4y0.70).

    Resolves from config/env/detected provider CLIs via the sibling resolver;
    returns the neutral ``"auto"`` when there is no evidence — never a blind
    ``"claude"``. Quota/usage maps simply do not match ``"auto"``, so such an
    entry reads as uncapped instead of charging Claude's quota.
    """
    try:
        import provider_defaults as _pd  # local import: sibling module, optional in isolation
        return _pd.resolve_default_platform() or "auto"
    except Exception:
        return "auto"


def _default_chain_entry(spend_guard: dict) -> dict:
    """Single priority-chain entry built from ``active_pack`` or the resolved default platform."""
    active = spend_guard.get("active_pack")
    active = active if isinstance(active, dict) else {}
    platform = str(
        active.get("platform") or spend_guard.get("active_platform") or ""
    ).strip().lower() or _resolve_default_platform_fallback()
    pack_id = str(active.get("id") or "").strip() or platform
    entry = {
        "pack_id": pack_id,
        "pack_name": str(active.get("name") or "").strip() or pack_id,
        "platform": platform,
        "platform_label": str(active.get("platform_label") or "").strip() or platform,
        "priority": 1,
        "is_active": True,
        "is_primary": True,
        "enabled": True,
        "alpha_model": str(active.get("alpha_model") or "").strip(),
    }
    # Mirror top-level quota readings onto the synthetic entry so a spend guard
    # without a priority_chain still yields the primary pack's pace.
    for key in (
        "seven_day_pct", "seven_day_resets_at", "peak_pct", "five_hour_pct",
        "five_hour_resets_at", "has_quota_cap", "exhausted", "warning_95",
    ):
        if key in spend_guard:
            entry[key] = spend_guard[key]
    return entry


def _pct_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if _is_finite(num) else None


def _evaluate_pack(
    entry: dict,
    *,
    spend_guard: dict,
    running: list[dict],
    pol: dict[str, Any],
    now_epoch: float,
    current_betas_override: int | None,
) -> dict[str, Any]:
    """Quota metrics + recommended Beta caps for one priority-chain entry."""
    platform = (
        str(entry.get("platform") or "").strip().lower()
        or str(spend_guard.get("active_platform") or "").strip().lower()
        or _resolve_default_platform_fallback()
    )
    cu_map = spend_guard.get("cloud_usage")
    cu = cu_map.get(platform) if isinstance(cu_map, dict) else None
    cu = cu if isinstance(cu, dict) else {}
    pq_map = spend_guard.get("provider_quotas")
    pq = pq_map.get(platform) if isinstance(pq_map, dict) else None
    pq = pq if isinstance(pq, dict) else {}

    # used %: seven-day reading first, then the cloud-usage estimate, then peak.
    used_pct = _pct_or_none(entry.get("seven_day_pct"))
    if used_pct is None:
        used_pct = _pct_or_none(cu.get("total_weekly_pct"))
    if used_pct is None:
        used_pct = _pct_or_none(entry.get("peak_pct"))
    if used_pct is None:
        used_pct = _pct_or_none(pq.get("seven_day_pct")) or _pct_or_none(pq.get("five_hour_pct"))
    if used_pct is None:
        used_pct = 0.0
    used_pct = max(0.0, used_pct)

    has_cap_raw = entry.get("has_quota_cap")
    has_cap = bool(has_cap_raw) if has_cap_raw is not None else platform in _CAPPED_PLATFORMS
    exhausted = bool(entry.get("exhausted")) or used_pct >= 100.0

    burn = _pct_or_none(entry.get("burn_rate_pct_per_day"))
    if burn is None:
        burn = _pct_or_none(cu.get("burn_rate_pct_per_day"))
    if burn is None:
        burn = 0.0
    burn = max(0.0, burn)

    resets_at = entry.get("seven_day_resets_at") or cu.get("resets_at")
    if not (isinstance(resets_at, str) and resets_at.strip()):
        resets_at = None

    explicit_days = _pct_or_none(entry.get("days_to_reset"))
    if explicit_days is not None:
        days_to_reset = round(max(0.0, explicit_days), 2)
    else:
        reset_ts = _parse_iso_epoch(resets_at)
        if reset_ts is not None:
            days_to_reset = round(max(0.0, (reset_ts - now_epoch) / 86400.0), 2)
        else:
            days_to_reset = None

    if exhausted or used_pct >= 100.0:
        days_to_100 = 0.0
        raw_days_to_100 = 0.0
    elif burn > 0:
        raw_days_to_100 = max(0.0, 100.0 - used_pct) / burn
        days_to_100 = round(raw_days_to_100, 2)
    else:
        raw_days_to_100 = None
        days_to_100 = None

    # Pace status. The ratio check uses the unrounded days-to-100 figure.
    if not has_cap:
        pace_status = "sustainable"
    elif exhausted:
        pace_status = "exhausted"
    elif days_to_100 is None:
        pace_status = "sustainable"
    elif days_to_reset is not None and days_to_reset > 0:
        ratio = (raw_days_to_100 if raw_days_to_100 is not None else days_to_100) / days_to_reset
        if ratio < 1.0:
            pace_status = "overshooting"
        elif ratio < _coerce_float(pol.get("tight_headroom_ratio"), 1.15):
            pace_status = "tight"
        else:
            pace_status = "sustainable"
    else:
        if used_pct >= 95.0:
            pace_status = "overshooting"
        elif used_pct >= 80.0:
            pace_status = "tight"
        else:
            pace_status = "sustainable"

    sustainable_burn: float | None = None
    if days_to_reset is not None and days_to_reset > 0:
        sustainable_burn = round(max(0.0, 100.0 - used_pct) / days_to_reset, 2)

    # Active/reference Beta count on this platform.
    observed_active_betas = 0
    pack_id = str(entry.get("pack_id") or "").strip()
    for sess in running:
        role = _session_role(sess)
        if role not in ("beta", "manager"):
            continue
        if pack_id and str(sess.get("pack_id") or "").strip() == pack_id:
            observed_active_betas += 1
        elif _session_platform(sess) == platform:
            observed_active_betas += 1

    target_beta_cap = max(1, _coerce_int(pol.get("target_beta_cap"), 3, 1, 12))
    if current_betas_override is not None:
        ref_betas = max(1, _coerce_int(current_betas_override, target_beta_cap, 1, 12))
    elif observed_active_betas > 0:
        ref_betas = observed_active_betas
    else:
        ref_betas = target_beta_cap

    if pace_status == "exhausted":
        recommended_beta_cap = 0
        conservative_beta_cap = 0
    elif not has_cap:
        recommended_beta_cap = target_beta_cap
        conservative_beta_cap = target_beta_cap
    elif (
        pace_status == "overshooting"
        and days_to_reset is not None
        and days_to_reset > 0
        and burn > 0
    ):
        raw_days = max(0.0, 100.0 - used_pct) / burn
        ratio = raw_days / days_to_reset
        scaled = ref_betas * ratio
        conservative_beta_cap = max(1, int(math.floor(scaled)))
        if ref_betas > 1:
            recommended_beta_cap = min(ref_betas - 1, max(1, int(scaled + 0.5)))
        else:
            recommended_beta_cap = 1
    elif pace_status == "overshooting":
        recommended_beta_cap = max(1, ref_betas - 1)
        conservative_beta_cap = max(1, ref_betas - 1)
    elif pace_status == "tight":
        recommended_beta_cap = ref_betas
        conservative_beta_cap = max(1, ref_betas - 1)
    else:  # sustainable
        recommended_beta_cap = max(ref_betas, target_beta_cap)
        if burn > 0 and days_to_reset is not None and days_to_reset > 0 and sustainable_burn is not None:
            per_beta_burn = burn / max(1, ref_betas)
            if per_beta_burn > 0:
                max_sustainable = int(math.floor(sustainable_burn / per_beta_burn))
                recommended_beta_cap = min(recommended_beta_cap, max(1, max_sustainable))
        recommended_beta_cap = max(1, min(recommended_beta_cap, 12))
        conservative_beta_cap = recommended_beta_cap

    name = str(entry.get("pack_name") or entry.get("platform") or platform)
    if not has_cap:
        recommendation = (
            f"{name} has no quota cap (pay-as-you-go or local): up to "
            f"{recommended_beta_cap} Beta(s) can run here."
        )
    elif pace_status == "exhausted":
        recommendation = (
            f"{name} quota is exhausted: run no Betas on this pack until the "
            "window resets or the chain fails over."
        )
    elif pace_status == "overshooting":
        recommendation = (
            f"{name} burns out in ~{days_to_100} day(s) but the window resets in "
            f"~{days_to_reset if days_to_reset is not None else '?'} day(s): cut Betas from "
            f"{ref_betas} to {recommended_beta_cap} (conservative {conservative_beta_cap}) "
            "or queue non-urgent work until the quota window resets."
        )
    elif pace_status == "tight":
        recommendation = (
            f"{name} headroom is thin (~{days_to_100} day(s) to 100% vs "
            f"~{days_to_reset if days_to_reset is not None else '?'} to reset): hold at "
            f"{recommended_beta_cap} Beta(s), {conservative_beta_cap} conservative."
        )
    else:
        recommendation = (
            f"{name} pace is sustainable: keep up to {recommended_beta_cap} Beta(s) "
            f"({conservative_beta_cap} conservative)."
        )

    return {
        "pack_id": pack_id,
        "pack_name": str(entry.get("pack_name") or "").strip() or pack_id,
        "platform": platform,
        "platform_label": str(entry.get("platform_label") or "").strip() or platform,
        "priority": _coerce_int(entry.get("priority"), 1, 1),
        "is_active": bool(entry.get("is_active")),
        "is_primary": bool(entry.get("is_primary", entry.get("is_active"))),
        "enabled": bool(entry.get("enabled", True)),
        "has_quota_cap": has_cap,
        "exhausted": exhausted,
        "used_pct": round(used_pct, 2),
        "burn_rate_pct_per_day": round(burn, 2),
        "resets_at": resets_at,
        "days_to_reset": days_to_reset,
        "days_to_100pct": days_to_100,
        "pace_status": pace_status,
        "sustainable_burn_pct_per_day": sustainable_burn,
        "observed_active_betas": observed_active_betas,
        "reference_beta_count": ref_betas,
        "recommended_beta_cap": recommended_beta_cap,
        "conservative_beta_cap": conservative_beta_cap,
        "recommendation": recommendation,
    }


def compute_fleet_pace(
    *,
    spend_guard: dict[str, Any] | None = None,
    sessions: Sequence[dict[str, Any]] | None = None,
    policy: dict[str, Any] | None = None,
    now_epoch: float | None = None,
    current_betas_override: int | None = None,
) -> dict[str, Any]:
    """Per-pack runway math over the spend-guard priority chain. Pure, read-only."""
    sg = spend_guard if isinstance(spend_guard, dict) else {}
    pol = normalize_policy(policy)
    now = time.time() if now_epoch is None else float(now_epoch)
    running = _running_sessions(sessions)

    raw_chain = sg.get("priority_chain")
    chain = [e for e in raw_chain if isinstance(e, dict)] if isinstance(raw_chain, list) else []
    if not chain:
        chain = [_default_chain_entry(sg)]

    packs = [
        _evaluate_pack(
            entry,
            spend_guard=sg,
            running=running,
            pol=pol,
            now_epoch=now,
            current_betas_override=current_betas_override,
        )
        for entry in chain
    ]

    active_eval = next((p for p in packs if p["is_active"]), None) or packs[0]

    active_pack_raw = sg.get("active_pack")
    if isinstance(active_pack_raw, dict) and str(active_pack_raw.get("id") or "").strip():
        active_pack = dict(active_pack_raw)
        active_pack_id = str(active_pack.get("id") or "").strip()
    else:
        active_pack_id = active_eval["pack_id"]
        active_pack = {
            "id": active_pack_id,
            "name": active_eval["pack_name"],
            "platform": active_eval["platform"],
            "platform_label": active_eval["platform_label"],
            "alpha_model": "",
        }

    healthy_raw = sg.get("healthy_failover_packs")
    if isinstance(healthy_raw, list):
        healthy_failover_packs = [e for e in healthy_raw if isinstance(e, dict)]
    else:
        healthy_failover_packs = [
            {
                "id": p["pack_id"],
                "name": p["pack_name"],
                "platform": p["platform"],
                "platform_label": p["platform_label"],
            }
            for p in packs
            if p["pack_id"] != active_pack_id and not p["exhausted"]
        ]

    recommended_failover_pack = sg.get("recommended_failover_pack")
    if not isinstance(recommended_failover_pack, dict) or not str(
        recommended_failover_pack.get("id") or ""
    ).strip():
        recommended_failover_pack = (
            dict(healthy_failover_packs[0]) if active_eval["exhausted"] and healthy_failover_packs else None
        )
    failover_recommended_raw = sg.get("failover_recommended")
    if isinstance(failover_recommended_raw, bool):
        failover_recommended = failover_recommended_raw
    else:
        failover_recommended = bool(active_eval["exhausted"] and recommended_failover_pack)

    chain_exhausted_raw = sg.get("chain_exhausted")
    chain_exhausted = (
        bool(chain_exhausted_raw)
        if isinstance(chain_exhausted_raw, bool)
        else bool(active_eval["exhausted"] and not healthy_failover_packs)
    )

    warnings: list[dict[str, Any]] = []
    if chain_exhausted:
        warnings.append({
            "code": "chain_exhausted",
            "severity": "critical",
            "message": (
                f"Primary pack '{active_pack.get('name') or active_pack_id}' is exhausted and no "
                "healthy failover pack remains: new work should queue until the window resets."
            ),
        })
    elif active_eval["pace_status"] == "overshooting":
        warnings.append({
            "code": "pace_overshooting",
            "severity": "warn",
            "message": (
                f"Primary pack '{active_pack.get('name') or active_pack_id}' burns out before its "
                "quota window resets: trim Betas or queue work until the quota window resets."
            ),
        })
    elif active_eval["pace_status"] == "tight":
        warnings.append({
            "code": "pace_tight",
            "severity": "info",
            "message": (
                f"Primary pack '{active_pack.get('name') or active_pack_id}' quota headroom is "
                "tight: hold the current Beta count."
            ),
        })
    if bool(sg.get("effective_low_spend")):
        warnings.append({
            "code": "low_spend_active",
            "severity": "info",
            "message": "Low-Spend Mode is active: Betas stay parked and only the Alpha gate runs.",
        })

    return {
        "ok": True,
        "generated_at": _utc_now_iso(now),
        "active_pack_id": active_pack_id,
        "active_pack": active_pack,
        "packs": packs,
        "healthy_failover_packs": healthy_failover_packs,
        "recommended_failover_pack": recommended_failover_pack,
        "failover_recommended": failover_recommended,
        "chain_exhausted": chain_exhausted,
        "effective_low_spend": bool(sg.get("effective_low_spend")),
        "policy": pol,
        "warnings": warnings,
    }


# --- bead & backlog aggregation ------------------------------------------------------

_CLOSED_BEAD_STATUSES = frozenset({"closed", "done", "completed", "finished"})


def _bead_id_of(bead: dict) -> str:
    for key in ("id", "bead_id"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _bead_title_of(bead: dict) -> str:
    for key in ("title", "summary", "name"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _bead_status_of(bead: dict) -> str:
    return str(bead.get("status") or "").strip().lower()


def _bead_priority_of(bead: dict) -> int:
    val = bead.get("priority")
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return 0
    return 0


def _bead_issue_type(bead: dict) -> str:
    return str(bead.get("issue_type") or bead.get("type") or "task").strip().lower() or "task"


def _bead_dep_ids(bead: dict) -> list[str]:
    """Dependency ids listed on a bead row (beads_store convention).

    String items and dict items both count; dict items already marked closed and
    ``parent-child`` links (a child of an open epic is not blocked by its epic)
    are skipped.
    """
    ids: list[str] = []
    for key in ("dependencies", "depends_on", "deps"):
        raw = bead.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip():
                ids.append(item.strip())
            elif isinstance(item, dict):
                item_status = str(item.get("status") or "").strip().lower()
                if item_status in _CLOSED_BEAD_STATUSES:
                    continue
                dep_kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
                if dep_kind == "parent-child":
                    continue
                for dep_key in ("depends_on_id", "bead_id", "id", "target"):
                    val = item.get(dep_key)
                    if isinstance(val, str) and val.strip():
                        ids.append(val.strip())
                        break
    return ids


def _bead_parent_ids(bead: dict) -> set[str]:
    """Parent/epic ids this bead hangs under (explicit fields + parent-child deps)."""
    out: set[str] = set()
    for key in ("parent", "parent_id", "epic_id"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            out.add(val.strip())
    deps = bead.get("dependencies")
    if isinstance(deps, list):
        for item in deps:
            if not isinstance(item, dict):
                continue
            dep_kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
            if dep_kind != "parent-child":
                continue
            for dep_key in ("depends_on_id", "id", "target"):
                val = item.get(dep_key)
                if isinstance(val, str) and val.strip():
                    out.add(val.strip())
                    break
    return out


def _bead_is_ready(bead: dict, statuses: dict[str, str]) -> bool:
    """Open bead whose blocking dependencies are all closed (unresolved deps count
    as unmet, matching the conservative ``bd ready`` fallback)."""
    if _bead_status_of(bead) != "open":
        return False
    for dep_id in _bead_dep_ids(bead):
        dep_status = statuses.get(dep_id)
        if dep_status is None or dep_status not in _CLOSED_BEAD_STATUSES:
            return False
    return True


def _aggregate_backlog(beads: Any) -> dict[str, Any]:
    """Counts + open-epic rollups for one project's bead list (read-only)."""
    if not isinstance(beads, (list, tuple)):
        return {
            "available": False,
            "open": 0,
            "ready": 0,
            "in_progress": 0,
            "blocked": 0,
            "closed": 0,
            "epic_count": 0,
            "open_epics": [],
        }
    rows = [b for b in beads if isinstance(b, dict)]
    statuses: dict[str, str] = {}
    for b in rows:
        bid = _bead_id_of(b)
        if bid:
            statuses[bid] = _bead_status_of(b)

    open_count = 0
    ready_count = 0
    in_progress_count = 0
    blocked_count = 0
    closed_count = 0
    epic_count = 0
    open_epics: list[dict[str, Any]] = []
    for b in rows:
        status = _bead_status_of(b)
        is_closed = status in _CLOSED_BEAD_STATUSES
        if status == "open":
            open_count += 1
            if _bead_is_ready(b, statuses):
                ready_count += 1
        elif status == "in_progress":
            in_progress_count += 1
        elif status == "blocked":
            blocked_count += 1
        elif is_closed:
            closed_count += 1
        if _bead_issue_type(b) == "epic":
            epic_count += 1
            if not is_closed:
                bid = _bead_id_of(b)
                children = [
                    c for c in rows
                    if c is not b and bid and bid in _bead_parent_ids(c)
                ]
                open_children = sum(
                    1 for c in children if _bead_status_of(c) not in _CLOSED_BEAD_STATUSES
                )
                open_epics.append({
                    "id": bid,
                    "title": _bead_title_of(b),
                    "status": status or "open",
                    "priority": _bead_priority_of(b),
                    "open_children": open_children,
                    "total_children": len(children),
                })
    open_epics.sort(key=lambda e: (-e["priority"], e["id"]))
    return {
        "available": True,
        "open": open_count,
        "ready": ready_count,
        "in_progress": in_progress_count,
        "blocked": blocked_count,
        "closed": closed_count,
        "epic_count": epic_count,
        "open_epics": open_epics,
    }


def _lead_thread_status(lead_tid: str, all_sessions: Sequence[dict] | None) -> str:
    """'running' / 'idle' / 'offline' for a project's lead Alpha thread."""
    tid = str(lead_tid or "").strip()
    if not tid:
        return "offline"
    if isinstance(all_sessions, (list, tuple)):
        for sess in all_sessions:
            if not isinstance(sess, dict):
                continue
            for key in ("id", "thread_id", "session_id"):
                if str(sess.get(key) or "").strip() == tid:
                    return "running" if _session_is_actively_running(sess) else "idle"
    return "offline"


def _session_project_keys(sess: dict) -> set[str]:
    """Lowercased project attributions carried on a session row."""
    keys: set[str] = set()
    for key in ("project_id", "project", "cwd", "root_cwd"):
        val = sess.get(key)
        if isinstance(val, str) and val.strip():
            keys.add(val.strip().lower())
    return keys


def _normalize_projects(projects: Any) -> tuple[list[dict], dict[str, str]]:
    """Accept a project list or a ``load_projects_state()`` dict."""
    state = projects if isinstance(projects, dict) else {}
    raw_list = projects if isinstance(projects, (list, tuple)) else state.get("projects")
    plist = [p for p in raw_list if isinstance(p, dict)] if isinstance(raw_list, (list, tuple)) else []
    thread_projects = state.get("thread_projects")
    tmap = thread_projects if isinstance(thread_projects, dict) else {}
    return plist, tmap


def _project_beads(proj: dict, beads_by_project: Any) -> Any:
    """Bead rows for a project, keyed by id, cwd or slug in ``beads_by_project``."""
    if not isinstance(beads_by_project, dict):
        return None
    keys = []
    for field in ("id", "cwd", "root_cwd", "slug"):
        val = str(proj.get(field) or "").strip()
        if val:
            keys.append(val)
    for key in keys:
        if key in beads_by_project:
            return beads_by_project[key]
    return None


def _worker_model_text(sess: dict) -> str:
    parts: list[str] = []
    for key in ("model", "resolved_model", "actual_model", "provider_id", "billing_label"):
        val = sess.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip().lower())
    return " ".join(parts)


def _is_basalt_worker(sess: dict) -> bool:
    text = _worker_model_text(sess)
    return "basalt" in text or "qwen4-35b-a3b-nvfp4" in text


def _is_vllm_worker(sess: dict) -> bool:
    return "vllm" in _worker_model_text(sess)


def _is_cap_spillover_session(sess: dict) -> bool:
    """True when a session row records a local-Basalt cap spillover (wp-4yc.1).

    A row counts when its ``meta.json``/session payload carries the cap-reached
    ``spillover_reason`` or any non-empty ``spillover_from`` model.
    """
    if not isinstance(sess, dict):
        return False
    return (
        str(sess.get("spillover_reason") or "").strip().lower() == "local_basalt_cap_reached"
        or bool(str(sess.get("spillover_from") or "").strip())
    )


# --- live fleet snapshot ----------------------------------------------------------------

_ALPHA_ROLES = ("alpha", "orchestrator", "wolfe", "den_lead")
_BETA_ROLES = ("beta", "manager")
_PUP_ROLES = ("pup", "worker", "scout")
_REVIEWER_ROLES = ("reviewer",)


def normalize_what_if_betas(
    what_if_betas: Any,
    current_betas: int,
    *,
    max_betas: int = MAX_WHAT_IF_BETAS,
) -> int:
    """Validate and clamp a what-if Beta count to ``[1, max_betas]``.

    When ``what_if_betas`` is None or a blank string, defaults to
    ``min(max_betas, max(1, int(current_betas)) + 1)``.
    """
    cur = max(1, int(current_betas))
    cap = max(1, int(max_betas))
    if what_if_betas is None or (isinstance(what_if_betas, str) and not what_if_betas.strip()):
        return min(cap, cur + 1)
    if isinstance(what_if_betas, bool):
        raise ValueError("what_if_betas must be a positive integer")
    if isinstance(what_if_betas, int):
        val = what_if_betas
    elif isinstance(what_if_betas, float):
        if not _is_finite(what_if_betas) or what_if_betas != int(what_if_betas):
            raise ValueError("what_if_betas must be a positive integer")
        val = int(what_if_betas)
    elif isinstance(what_if_betas, str):
        text = what_if_betas.strip()
        try:
            val = int(text)
        except ValueError:
            raise ValueError("what_if_betas must be a positive integer") from None
    else:
        raise ValueError("what_if_betas must be a positive integer")
    if val < 1:
        raise ValueError("what_if_betas must be a positive integer")
    return min(cap, val)


def compute_fleet_eta_context(
    *,
    sessions: Sequence[dict[str, Any]] | None = None,
    spend_guard: dict[str, Any] | None = None,
    basalt_online: bool = True,
    policy: dict[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Deterministic ETA multipliers for the live fleet (wp-ff2).

    Pure: never touches disk or network. All inputs are injected.

    Two independent multipliers are folded into ``speed_factor``:

    * ``saturation_factor`` -- how loaded the local-Basalt pup pool is, from the
      count of running Basalt workers against ``basalt_pup_cap`` (and whether
      OpenRouter spillover is allowed when the pool is full or offline).
    * ``model_speed_factor`` -- how fast the live workers are actually running,
      from their reported tokens/sec telemetry (median-based, clamped, with a
      neutral ``1.0`` when there are fewer than three samples).
    """
    pol = normalize_policy(policy)
    now = time.time() if now_epoch is None else float(now_epoch)

    running = _running_sessions(sessions)
    active_betas = [s for s in running if _session_role(s) in _BETA_ROLES]
    active_workers = [
        s
        for s in running
        if _session_role(s) in _PUP_ROLES or _session_role(s) in _REVIEWER_ROLES
    ]
    active_basalt_pups = sum(1 for w in active_workers if _is_basalt_worker(w))
    basalt_slot_cap = max(1, int(pol["basalt_pup_cap"]))
    allow_spillover = bool(pol["allow_openrouter_spillover"])

    # --- Basalt saturation -------------------------------------------------------
    if not basalt_online:
        if allow_spillover:
            saturation_factor = 1.15
            saturation_status = "spillover_offline"
        else:
            saturation_factor = 1.50
            saturation_status = "basalt_offline_queued"
    elif active_basalt_pups <= max(1, basalt_slot_cap // 2):
        saturation_factor = 1.0
        saturation_status = "healthy"
    elif active_basalt_pups < basalt_slot_cap:
        saturation_factor = 1.08
        saturation_status = "warm"
    elif active_basalt_pups == basalt_slot_cap:
        if allow_spillover:
            saturation_factor = 1.18
            saturation_status = "saturated_spillover"
        else:
            saturation_factor = 1.35
            saturation_status = "saturated_queued"
    else:
        saturation_factor = round(
            min(1.85, 1.30 + 0.15 * (active_basalt_pups - basalt_slot_cap)), 3
        )
        saturation_status = "kv_thrash"

    # --- Live model speed --------------------------------------------------------
    tps_samples: list[float] = []
    for sess in sessions or ():
        if not isinstance(sess, dict):
            continue
        stats = sess.get("stats")
        stats = stats if isinstance(stats, dict) else {}
        for source in (stats, sess):
            for key in ("tokens_per_sec", "output_tps", "tps"):
                val = source.get(key)
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    continue
                num = float(val)
                if _is_finite(num) and 0 < num <= 2000:
                    tps_samples.append(num)
                    break
            else:
                continue
            break

    if len(tps_samples) >= 3:
        ordered = sorted(tps_samples)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            median_tps = ordered[mid]
        else:
            median_tps = (ordered[mid - 1] + ordered[mid]) / 2.0
        model_speed_factor = round(max(0.75, min(1.35, 60.0 / median_tps)), 3)
        speed_source = "telemetry"
    else:
        median_tps = None
        model_speed_factor = 1.0
        speed_source = "neutral_default"

    speed_factor = round(
        max(0.70, min(2.0, saturation_factor * model_speed_factor)), 3
    )

    pace = compute_fleet_pace(
        spend_guard=spend_guard, sessions=sessions, policy=pol, now_epoch=now
    )
    packs = pace.get("packs") or []
    active_pack = next(
        (p for p in packs if p.get("is_active")), packs[0] if packs else {}
    )
    if pace.get("effective_low_spend"):
        beta_parallelism = 1
        current_betas = max(1, len(active_betas))
    else:
        beta_parallelism = max(
            1,
            int(
                active_pack.get("recommended_beta_cap")
                or pol.get("target_beta_cap")
                or 2
            ),
        )
        current_betas = max(1, beta_parallelism, len(active_betas))

    return {
        "speed_factor": speed_factor,
        "saturation_factor": saturation_factor,
        "saturation_status": saturation_status,
        "model_speed_factor": model_speed_factor,
        "speed_source": speed_source,
        "speed_sample_count": len(tps_samples),
        "median_tps": round(median_tps, 1) if median_tps is not None else None,
        "active_betas": len(active_betas),
        "active_basalt_pups": active_basalt_pups,
        "basalt_slot_cap": basalt_slot_cap,
        "basalt_slots_available": max(0, basalt_slot_cap - active_basalt_pups),
        "basalt_online": bool(basalt_online),
        "allow_openrouter_spillover": allow_spillover,
        "beta_parallelism": beta_parallelism,
        "current_betas": current_betas,
        "default_what_if_betas": min(MAX_WHAT_IF_BETAS, current_betas + 1),
        "max_what_if_betas": MAX_WHAT_IF_BETAS,
        "computed_at": _utc_now_iso(now),
    }


def build_fleet_snapshot(
    *,
    sessions: Sequence[dict[str, Any]] | None = None,
    spend_guard: dict[str, Any] | None = None,
    projects: Sequence[dict[str, Any]] | None = None,
    beads_by_project: dict[str, Sequence[dict[str, Any]] | None] | None = None,
    basalt_online: bool = True,
    policy: dict[str, Any] | None = None,
    project_id: str | None = None,
    now_epoch: float | None = None,
    engine_mode: str | None = None,
    engine_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One deterministic, disk-free snapshot of seats, workers, quota and backlog.

    Pure: never touches disk or network. All inputs are injected.
    """
    pol = normalize_policy(policy)
    now = time.time() if now_epoch is None else float(now_epoch)
    generated_at = _utc_now_iso(now)

    raw_mode = (
        engine_mode
        if engine_mode is not None
        else ((engine_status or {}).get("mode") if isinstance(engine_status, dict) else None)
    )
    norm_mode = str(raw_mode or "quality").strip().lower()
    if norm_mode in ("performance", "vllm", "local-vllm"):
        eff_engine_mode = "performance"
    else:
        eff_engine_mode = "quality"
    is_perf_mode = eff_engine_mode == "performance"

    running = _running_sessions(sessions)
    active_alphas: list[dict] = []
    active_betas: list[dict] = []
    active_pups: list[dict] = []
    active_reviewers: list[dict] = []
    for sess in running:
        role = _session_role(sess)
        if role in _ALPHA_ROLES:
            active_alphas.append(sess)
        elif role in _BETA_ROLES:
            active_betas.append(sess)
        elif role in _PUP_ROLES:
            active_pups.append(sess)
        elif role in _REVIEWER_ROLES:
            active_reviewers.append(sess)
    active_workers = active_pups + active_reviewers

    basalt_workers = [w for w in active_workers if _is_basalt_worker(w)]
    basalt_builders = [w for w in active_pups if _is_basalt_worker(w)]
    basalt_reviewers = [w for w in active_reviewers if _is_basalt_worker(w)]
    vllm_workers = [w for w in active_workers if not _is_basalt_worker(w) and _is_vllm_worker(w)]
    vllm_builders = [w for w in active_pups if not _is_basalt_worker(w) and _is_vllm_worker(w)]
    vllm_reviewers = [w for w in active_reviewers if not _is_basalt_worker(w) and _is_vllm_worker(w)]
    spillover_workers = [
        w for w in active_workers if not _is_basalt_worker(w) and not _is_vllm_worker(w)
    ]

    # Local-Basalt cap spillover telemetry (wp-4yc.1): live workers carrying the
    # cap marker, plus every session in the payload (finished runs included).
    active_cap_spillover_pups = sum(1 for w in active_workers if _is_cap_spillover_session(w))
    total_spillover_runs = sum(
        1 for s in (sessions or ()) if isinstance(s, dict) and _is_cap_spillover_session(s)
    )

    pace = compute_fleet_pace(
        spend_guard=spend_guard,
        sessions=sessions,
        policy=pol,
        now_epoch=now,
    )

    if is_perf_mode:
        es = engine_status if isinstance(engine_status, dict) else {}
        raw_vllm_cap = es.get("vllm_pup_cap") if es.get("vllm_pup_cap") is not None else (
            policy.get("vllm_pup_cap") if isinstance(policy, dict) else None
        )
        raw_vllm_b = es.get("max_vllm_builders") if es.get("max_vllm_builders") is not None else (
            policy.get("max_vllm_builders") if isinstance(policy, dict) else None
        )
        raw_vllm_r = es.get("max_vllm_reviewers") if es.get("max_vllm_reviewers") is not None else (
            policy.get("max_vllm_reviewers") if isinstance(policy, dict) else None
        )
        eff_local_cap = _coerce_int(raw_vllm_cap, SAFE_VLLM_PUP_CAP, 1, VLLM_MAX_NUM_SEQS)
        max_basalt_builders = min(
            eff_local_cap,
            _coerce_int(raw_vllm_b, SAFE_VLLM_BUILDERS_CAP, 1, VLLM_MAX_NUM_SEQS),
        )
        max_basalt_reviewers = min(
            eff_local_cap,
            _coerce_int(raw_vllm_r, SAFE_VLLM_REVIEWERS_CAP, 1, VLLM_MAX_NUM_SEQS),
        )
        builder_spillover_policy = "spillover"
        local_workers_for_cap = basalt_workers + vllm_workers
        local_builders_for_cap = basalt_builders + vllm_builders
        local_reviewers_for_cap = basalt_reviewers + vllm_reviewers
    else:
        eff_local_cap = pol["basalt_pup_cap"]
        max_basalt_builders = min(pol["basalt_pup_cap"], pol["max_basalt_builders"])
        max_basalt_reviewers = min(pol["basalt_pup_cap"], pol["max_basalt_reviewers"])
        builder_spillover_policy = str(pol.get("builder_spillover_policy") or "queue")
        local_workers_for_cap = basalt_workers
        local_builders_for_cap = basalt_builders
        local_reviewers_for_cap = basalt_reviewers

    split = compute_worker_split(
        len(local_builders_for_cap),
        basalt_cap=eff_local_cap,
        allow_openrouter_spillover=pol["allow_openrouter_spillover"],
        spillover_model=pol["spillover_model"],
        spillover_chain=pol["spillover_chain"],
        basalt_online=basalt_online,
        max_basalt_builders=max_basalt_builders,
        max_basalt_reviewers=max_basalt_reviewers,
        desired_reviewers=len(local_reviewers_for_cap),
        builder_spillover_policy=builder_spillover_policy,
        antigravity_quota_pct=_antigravity_quota_pct_from_pace(pace),
    )

    cap = eff_local_cap if is_perf_mode else split["basalt_slot_cap"]
    active_basalt_count = len(local_workers_for_cap)
    active_basalt_builders = len(local_builders_for_cap)
    active_basalt_reviewers = len(local_reviewers_for_cap)
    basalt_slots_available = max(0, cap - active_basalt_count)
    basalt_builders_available = max(0, min(max_basalt_builders - active_basalt_builders, basalt_slots_available))
    basalt_reviewers_available = max(0, min(max_basalt_reviewers - active_basalt_reviewers, basalt_slots_available))
    basalt_role_split_label = (
        f"{active_basalt_builders}/{max_basalt_builders} Builders · "
        f"{active_basalt_reviewers}/{max_basalt_reviewers} Reviewers "
        f"(total {active_basalt_count}/{cap})"
    )
    if is_perf_mode:
        if basalt_slots_available == 0 and active_basalt_count > 0:
            slot_label = f"Full: {active_basalt_count} of {cap} vLLM slots in use (max-num-seqs {VLLM_MAX_NUM_SEQS})"
        else:
            slot_label = f"{active_basalt_count} of {cap} vLLM slots in use ({basalt_slots_available} free, 64k ctx)"
    elif cap > SAFE_BASALT_PUP_CAP:
        slot_label = (
            f"UNSAFE: {active_basalt_count} of {cap} Basalt slots in use "
            f"(KV thrash above {SAFE_BASALT_PUP_CAP})"
        )
    elif basalt_slots_available == 0 and active_basalt_count > 0:
        slot_label = f"Full: {active_basalt_count} of {cap} Basalt slots in use"
    else:
        slot_label = f"{active_basalt_count} of {cap} Basalt slots in use ({basalt_slots_available} free)"

    local_engine_info: dict[str, Any] = {
        "mode": eff_engine_mode,
        "active_local_model": "local-vllm" if is_perf_mode else "local-basalt",
        "context_window": PERFORMANCE_CONTEXT_WINDOW if is_perf_mode else QUALITY_CONTEXT_WINDOW,
        "context_guardrail_tokens": VLLM_CONTEXT_GUARDRAIL_TOKENS if is_perf_mode else None,
        "slot_cap": cap,
        "builders_cap": max_basalt_builders,
        "reviewers_cap": max_basalt_reviewers,
        "max_num_seqs": VLLM_MAX_NUM_SEQS if is_perf_mode else None,
        "spillover_strategy": "optional_burst" if is_perf_mode else "active_plan",
        "active_local_workers": active_basalt_count,
        "local_slots_available": basalt_slots_available,
        "low_spend_notice": (
            (engine_status or {}).get("low_spend_notice")
            if isinstance(engine_status, dict)
            else None
        ),
        "low_spend_docker_offline_fallback": bool(
            (engine_status or {}).get("low_spend_docker_offline_fallback", False)
            if isinstance(engine_status, dict)
            else False
        ),
        "autostart_status": (
            (engine_status or {}).get("autostart_status")
            if isinstance(engine_status, dict)
            else None
        ),
        "autostart_error": (
            (engine_status or {}).get("autostart_error")
            if isinstance(engine_status, dict)
            else None
        ),
        "autostart_error_code": (
            (engine_status or {}).get("autostart_error_code")
            if isinstance(engine_status, dict)
            else None
        ),
        "autostart_checked_at": (
            (engine_status or {}).get("autostart_checked_at")
            if isinstance(engine_status, dict)
            else None
        ),
    }

    # --- projects & backlog ---------------------------------------------------------
    proj_list, thread_map = _normalize_projects(projects)
    want_project = str(project_id or "").strip().lower()
    if want_project:
        proj_list = [
            p for p in proj_list
            if want_project in (str(p.get("id") or "").strip().lower(),
                                str(p.get("slug") or "").strip().lower())
        ]

    project_entries: list[dict[str, Any]] = []
    totals = {"open": 0, "ready": 0, "in_progress": 0, "blocked": 0, "closed": 0, "epic": 0}
    beads_available_any = False
    for proj in proj_list:
        pid = str(proj.get("id") or "").strip()
        slug = str(proj.get("slug") or "").strip()
        cwd = str(proj.get("cwd") or proj.get("root_cwd") or "").strip()
        beads = _project_beads(proj, beads_by_project)
        agg = _aggregate_backlog(beads)
        if agg["available"]:
            beads_available_any = True

        proj_keys = {k.lower() for k in (pid, slug, cwd) if k}
        project_betas = 0
        project_pups = 0
        for sess in running:
            role = _session_role(sess)
            attributed = bool(proj_keys & _session_project_keys(sess))
            if not attributed:
                mapped_pack_thread = str(sess.get("id") or "").strip()
                attributed = bool(mapped_pack_thread and thread_map.get(mapped_pack_thread) == pid)
            if not attributed:
                continue
            if role in _BETA_ROLES:
                project_betas += 1
            elif role in _PUP_ROLES:
                project_pups += 1

        project_entries.append({
            "project_id": pid or slug or cwd,
            "name": str(proj.get("name") or slug or pid or "").strip(),
            "slug": slug,
            "lead_alpha_handle": str(proj.get("lead_alpha_handle") or "").strip(),
            "lead_thread_id": str(proj.get("lead_thread_id") or "").strip() or None,
            "lead_status": _lead_thread_status(str(proj.get("lead_thread_id") or ""), sessions),
            "active_betas": project_betas,
            "active_pups": project_pups,
            "open_count": agg["open"],
            "ready_count": agg["ready"],
            "in_progress_count": agg["in_progress"],
            "blocked_count": agg["blocked"],
            "closed_count": agg["closed"],
            "epic_count": agg["epic_count"],
            "open_epics": agg["open_epics"],
            "beads_available": agg["available"],
        })
        if agg["available"]:
            totals["open"] += agg["open"]
            totals["ready"] += agg["ready"]
            totals["in_progress"] += agg["in_progress"]
            totals["blocked"] += agg["blocked"]
            totals["closed"] += agg["closed"]
            totals["epic"] += agg["epic_count"]

    backlog = {
        "projects_count": len(project_entries),
        "beads_available": beads_available_any,
        "open": totals["open"],
        "ready": totals["ready"],
        "in_progress": totals["in_progress"],
        "blocked": totals["blocked"],
        "closed": totals["closed"],
        "epic_count": totals["epic"],
    }

    active_pack_entry = next((p for p in pace["packs"] if p["is_active"]), pace["packs"][0] if pace["packs"] else {})
    quota = {
        "pack_id": active_pack_entry.get("pack_id"),
        "pack_name": active_pack_entry.get("pack_name"),
        "platform": active_pack_entry.get("platform"),
        "platform_label": active_pack_entry.get("platform_label"),
        "has_quota_cap": active_pack_entry.get("has_quota_cap"),
        "exhausted": active_pack_entry.get("exhausted"),
        "used_pct": active_pack_entry.get("used_pct"),
        "burn_rate_pct_per_day": active_pack_entry.get("burn_rate_pct_per_day"),
        "days_to_reset": active_pack_entry.get("days_to_reset"),
        "days_to_100pct": active_pack_entry.get("days_to_100pct"),
        "pace_status": active_pack_entry.get("pace_status"),
        "sustainable_burn_pct_per_day": active_pack_entry.get("sustainable_burn_pct_per_day"),
        "recommended_beta_cap": active_pack_entry.get("recommended_beta_cap"),
        "conservative_beta_cap": active_pack_entry.get("conservative_beta_cap"),
    }

    max_seats = pol["max_total_seats"]
    max_active_agents = pol["max_total_active_agents"]
    # Seats count every running session; the worker ceiling counts execution
    # workers only (Betas + Pups + Reviewers) — Alpha/lead seats never consume it.
    active_worker_agents = len(active_betas) + len(active_workers)
    available_seats = max(0, max_seats - len(running))
    active_agents_available = max(0, max_active_agents - active_worker_agents)
    active_agents_ceiling_exceeded = active_worker_agents > max_active_agents
    seat_label = f"{len(running)}/{max_seats}"
    seats = {
        "alphas": len(active_alphas),
        "betas": len(active_betas),
        "pups": len(active_pups),
        "reviewers": len(active_reviewers),
        "workers": len(active_workers),
        "total": len(running),
        "active_alphas": len(active_alphas),
        "active_betas": len(active_betas),
        "active_pups": len(active_pups),
        "active_reviewers": len(active_reviewers),
        "active_workers": active_worker_agents,
        "active_total": len(running),
        "max_total_seats": max_seats,
        "available_seats": available_seats,
        "max_total_active_agents": max_active_agents,
        "active_agents_available": active_agents_available,
        "active_agents_ceiling_exceeded": active_agents_ceiling_exceeded,
        "seat_label": seat_label,
        "target_beta_cap": pol["target_beta_cap"],
    }

    glm_pro_cost = _cost_per_pup_task("glm-pro")
    reviewer_routing = {
        "routine_model": "local-basalt",
        "routine_spillover_model": "helium",
        "routine_effort": "max",
        "routine_est_cost_usd": 0.0,
        "deep_model": "glm-pro",
        "deep_effort": "medium",
        "deep_max_turns": 12,
        "deep_est_cost_usd": glm_pro_cost,
        "basalt_reviewers_available": basalt_reviewers_available,
        "max_basalt_reviewers": max_basalt_reviewers,
        "note": (
            f"Tiered reviewers: routine/P1/P2/P3 diffs -> $0 local-basalt "
            f"(--effort max, {basalt_reviewers_available}/{max_basalt_reviewers} free) "
            f"with $0 helium spillover; P0/security/auth/billing/migrations -> "
            f"glm-pro (--effort medium, --max-turns 12, ~${glm_pro_cost:.2f}/review)."
        ),
    }

    workers_section = {
        "engine_mode": eff_engine_mode,
        "active_local_model": local_engine_info["active_local_model"],
        "local_context_window": local_engine_info["context_window"],
        "local_context_guardrail_tokens": local_engine_info["context_guardrail_tokens"],
        "active_pups": len(active_pups),
        "active_reviewers": len(active_reviewers),
        "active_workers": len(active_workers),
        "active_basalt_pups": active_basalt_count,
        "active_basalt_builders": active_basalt_builders,
        "active_basalt_reviewers": active_basalt_reviewers,
        "active_vllm_pups": len(vllm_workers),
        "active_spillover_pups": len(spillover_workers),
        "active_cap_spillover_pups": active_cap_spillover_pups,
        "total_spillover_runs": total_spillover_runs,
        "basalt_slot_cap": cap,
        "safe_basalt_slot_cap": SAFE_VLLM_PUP_CAP if is_perf_mode else SAFE_BASALT_PUP_CAP,
        "max_basalt_builders": max_basalt_builders,
        "max_basalt_reviewers": max_basalt_reviewers,
        "basalt_slots_available": basalt_slots_available,
        "basalt_builders_available": basalt_builders_available,
        "basalt_reviewers_available": basalt_reviewers_available,
        "basalt_slot_label": slot_label,
        "basalt_role_split_label": basalt_role_split_label,
        "basalt_online": bool(basalt_online),
        "spillover_pups": split["spillover_pups"],
        "spillover_model": split["spillover_model"],
        "requested_spillover_model": split["requested_spillover_model"],
        "spillover_chain": split["spillover_chain"],
        "spillover_skipped": split["spillover_skipped"],
        "spillover_skip_reason": split["spillover_skip_reason"],
        "spillover_billing_source": split["spillover_billing_source"],
        "spillover_billing_label": split["spillover_billing_label"],
        "spillover_uses_antigravity_quota": split["spillover_uses_antigravity_quota"],
        "allow_openrouter_spillover": split["allow_openrouter_spillover"],
        "builder_spillover_policy": builder_spillover_policy,
        "queued_pups": split["queued_pups"],
        "queued_builders": split["queued_builders"],
        "kv_thrash_risk": False if is_perf_mode else split["kv_thrash_risk"],
        "reviewer_routing": reviewer_routing,
        "rented_node_policy": str(pol.get("rented_node_policy") or DEFAULT_RENTED_NODE_POLICY),
        "rented_node_enabled": str(pol.get("rented_node_policy") or DEFAULT_RENTED_NODE_POLICY) != "off",
        "rented_basalt_pup_cap": _coerce_int(pol.get("rented_basalt_pup_cap"), SAFE_RENTED_BASALT_PUP_CAP, 0, SAFE_RENTED_BASALT_PUP_CAP),
        "rented_basalt_builders": _coerce_int(pol.get("rented_basalt_builders"), SAFE_RENTED_BASALT_BUILDERS_CAP, 0, SAFE_RENTED_BASALT_PUP_CAP),
        "rented_basalt_reviewers": _coerce_int(pol.get("rented_basalt_reviewers"), SAFE_RENTED_BASALT_REVIEWERS_CAP, 0, SAFE_RENTED_BASALT_PUP_CAP),
        "rented_budget_cap_usd": _coerce_float(pol.get("rented_budget_cap_usd"), DEFAULT_RENTED_BUDGET_CAP_USD, 0.0, 1000.0),
        "rented_max_wall_hours": _coerce_float(pol.get("rented_max_wall_hours"), DEFAULT_RENTED_MAX_WALL_HOURS, 0.0, 720.0),
        "warnings": (
            [w for w in split["warnings"] if w.get("code") != "basalt_kv_thrash"]
            if is_perf_mode
            else list(split["warnings"])
        ),
    }

    warnings: list[dict[str, Any]] = list(workers_section["warnings"])
    warnings.extend(pace.get("warnings") or [])
    if active_basalt_count > cap:
        warnings.append({
            "code": "basalt_slots_overcommitted",
            "severity": "critical",
            "message": (
                f"{active_basalt_count} live Basalt Pups exceed the configured slot cap {cap}; "
                "KV cache thrash is happening now."
            ),
        })
    if active_basalt_builders > max_basalt_builders:
        warnings.append({
            "code": "basalt_builders_over_cap",
            "severity": "warn",
            "message": (
                f"{active_basalt_builders} live local-Basalt Builders exceed the {max_basalt_builders}-Builder "
                "budget (queue excess Builders for $0 local-basalt to preserve Done%)."
            ),
        })
    if active_basalt_reviewers > max_basalt_reviewers:
        warnings.append({
            "code": "basalt_reviewers_over_cap",
            "severity": "warn",
            "message": (
                f"{active_basalt_reviewers} live local-Basalt Reviewers exceed the {max_basalt_reviewers}-Reviewer "
                "budget; spill overflow routine reviews to $0 helium (native agy) and reserve glm-pro (--effort medium, --max-turns 12) strictly for P0/security/auth/billing/migrations."
            ),
        })
    if active_agents_ceiling_exceeded:
        warnings.append({
            "code": "active_agents_ceiling_exceeded",
            "severity": "critical" if active_worker_agents > 12 else "warn",
            "message": (
                f"{active_worker_agents} active workers exceed the {max_active_agents}-agent workstation ceiling "
                "(Stopped% jumps 5.3x above 12 active workers; keep 2-3 Betas and queue excess Builders)."
            ),
        })

    open_epics_total = sum(len(p.get("open_epics") or []) for p in project_entries)
    target_alpha = None
    if want_project and len(project_entries) == 1:
        pe0 = project_entries[0]
        target_alpha = {
            "handle": pe0.get("lead_alpha_handle") or "",
            "thread_id": pe0.get("lead_thread_id"),
            "status": pe0.get("lead_status") or "offline",
            "project_id": pe0.get("project_id"),
            "project_name": pe0.get("name"),
        }

    mini_summary = {
        "seats_label": seat_label,
        "basalt_label": f"{active_basalt_count}/{cap}",
        "basalt_role_split_label": basalt_role_split_label,
        "active_total": len(running),
        "max_total_seats": max_seats,
        "max_total_active_agents": max_active_agents,
        "active_agents_ceiling_exceeded": active_agents_ceiling_exceeded,
        "active_alphas": len(active_alphas),
        "active_betas": len(active_betas),
        "active_pups": len(active_pups),
        "active_reviewers": len(active_reviewers),
        "active_basalt_pups": active_basalt_count,
        "active_basalt_builders": active_basalt_builders,
        "active_basalt_reviewers": active_basalt_reviewers,
        "max_basalt_builders": max_basalt_builders,
        "max_basalt_reviewers": max_basalt_reviewers,
        "builder_spillover_policy": builder_spillover_policy,
        "reviewer_routing_note": reviewer_routing["note"],
        "active_spillover_pups": len(spillover_workers),
        "basalt_slot_cap": cap,
        "basalt_slots_available": basalt_slots_available,
        "basalt_online": bool(basalt_online),
        "open_beads": totals["open"],
        "ready_beads": totals["ready"],
        "in_progress_beads": totals["in_progress"],
        "blocked_beads": totals["blocked"],
        "open_epics": open_epics_total,
        "active_pack_id": pace["active_pack_id"],
        "active_pack_name": quota.get("pack_name"),
        "pace_status": quota.get("pace_status"),
        "used_pct": quota.get("used_pct"),
        "days_to_100pct": quota.get("days_to_100pct"),
        "days_to_reset": quota.get("days_to_reset"),
        "recommended_beta_cap": quota.get("recommended_beta_cap"),
        "low_spend_active": pace["effective_low_spend"],
        "target_alpha": target_alpha,
        "generated_at": generated_at,
    }

    return {
        "ok": True,
        "generated_at": generated_at,
        "local_engine": local_engine_info,
        "seats": seats,
        "workers": workers_section,
        "quota": quota,
        "pace": pace,
        "backlog": backlog,
        "projects": project_entries,
        "mini_summary": mini_summary,
        "policy": pol,
        "warnings": warnings,
    }


# --- two-pass what-if simulator ------------------------------------------------------

_SCENARIO_KEYS = frozenset({
    "beta_count", "pups_per_beta", "total_pups", "desired_pups", "basalt_cap",
    "allow_openrouter_spillover", "spillover_model", "bead_count", "target_epics",
    "avg_hours_per_bead", "pack_id", "pack_stack", "beta_model",
    "horizon_hours", "off_peak", "basalt_online", "project_id",
})


def _scenario_int(value: Any, key: str, lo: int, hi: int | None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and value.is_integer() and _is_finite(value):
        num = int(value)
    else:
        raise ValueError(f"{key} must be an integer")
    if num < lo:
        raise ValueError(f"{key} must be >= {lo}")
    if hi is not None and num > hi:
        raise ValueError(f"{key} must be <= {hi}")
    return num


def _scenario_float(value: Any, key: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    num = float(value)
    if not _is_finite(num):
        raise ValueError(f"{key} must be a finite number")
    if num < lo or num > hi:
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def _scenario_bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _scenario_str(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


def _resolve_epic_index(snapshot: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Lowercased epic-id index over every project's open_epics in a snapshot."""
    index: dict[str, dict[str, Any]] = {}
    projects = snapshot.get("projects") if isinstance(snapshot, dict) else None
    if not isinstance(projects, (list, tuple)):
        return index
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        epics = proj.get("open_epics")
        if not isinstance(epics, (list, tuple)):
            continue
        for ep in epics:
            if isinstance(ep, dict) and str(ep.get("id") or "").strip():
                index.setdefault(str(ep["id"]).strip().lower(), ep)
    return index


def simulate_fleet_scenario(
    scenario: dict[str, Any] | None = None,
    *,
    snapshot: dict[str, Any] | None = None,
    pace: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Two-pass what-if: Pass 1 capacity/ETA, Pass 2 quota runway. Pure.

    Raises ``ValueError`` on malformed scenario input (unknown keys, wrong
    types, negative counts, non-finite numbers).
    """
    pol = normalize_policy(policy)
    snap = snapshot if isinstance(snapshot, dict) else None
    now = time.time() if now_epoch is None else float(now_epoch)

    if scenario is not None and not isinstance(scenario, dict):
        raise ValueError("scenario must be a dict")
    scen: dict[str, Any] = scenario if isinstance(scenario, dict) else {}
    unknown = sorted(str(k) for k in scen if k not in _SCENARIO_KEYS)
    if unknown:
        raise ValueError(f"unknown scenario keys: {', '.join(unknown)}")

    warnings: list[dict[str, Any]] = []

    # --- scenario normalization -------------------------------------------------
    if scen.get("beta_count") is None:
        beta_count = max(0, min(12, _coerce_int(pol.get("target_beta_cap"), 3, 0, 12)))
    else:
        beta_count = _scenario_int(scen["beta_count"], "beta_count", 0, 12)
    if scen.get("pups_per_beta") is None:
        pups_per_beta = max(0, min(6, _coerce_int(pol.get("max_pups_per_beta"), 2, 0, 6)))
    else:
        pups_per_beta = _scenario_int(scen["pups_per_beta"], "pups_per_beta", 0, 6)

    total_pups_raw = scen.get("total_pups")
    desired_pups_raw = scen.get("desired_pups")
    if total_pups_raw is not None and desired_pups_raw is not None:
        tp = _scenario_int(total_pups_raw, "total_pups", 0, 48)
        dp = _scenario_int(desired_pups_raw, "desired_pups", 0, 48)
        if tp != dp:
            raise ValueError("total_pups and desired_pups disagree; provide one of them")
        desired_pups = tp
    elif total_pups_raw is not None:
        desired_pups = _scenario_int(total_pups_raw, "total_pups", 0, 48)
    elif desired_pups_raw is not None:
        desired_pups = _scenario_int(desired_pups_raw, "desired_pups", 0, 48)
    else:
        desired_pups = beta_count * pups_per_beta

    if scen.get("basalt_cap") is None:
        basalt_cap = max(
            0, min(MAX_UNSAFE_BASALT_PUP_CAP, _coerce_int(pol.get("basalt_pup_cap"), SAFE_BASALT_PUP_CAP, 0, MAX_UNSAFE_BASALT_PUP_CAP))
        )
    else:
        basalt_cap = _scenario_int(scen["basalt_cap"], "basalt_cap", 0, MAX_UNSAFE_BASALT_PUP_CAP)

    if scen.get("allow_openrouter_spillover") is None:
        allow_spill = bool(pol.get("allow_openrouter_spillover"))
    else:
        allow_spill = _scenario_bool(scen["allow_openrouter_spillover"], "allow_openrouter_spillover")
    if scen.get("spillover_model") is None:
        spillover_model = str(pol.get("spillover_model") or "helium")
    else:
        spillover_model = _validate_spillover_model(scen["spillover_model"], "spillover_model")

    resolved_epics: list[dict[str, Any]] = []
    target_epics_out: Any = None
    if scen.get("bead_count") is not None:
        bead_count = _scenario_int(scen["bead_count"], "bead_count", 0, 100_000)
    elif scen.get("target_epics") is not None:
        target_epics_raw = scen["target_epics"]
        if isinstance(target_epics_raw, bool):
            raise ValueError("target_epics must be a list of epic ids or an integer count")
        epic_default = WORK_SIZE_DEFAULTS["epic"]["bead_count"]
        if isinstance(target_epics_raw, int):
            n = _scenario_int(target_epics_raw, "target_epics", 0, 10_000)
            target_epics_out = n
            bead_count = n * epic_default
        elif isinstance(target_epics_raw, (list, tuple)):
            epic_index = _resolve_epic_index(snap)
            bead_count = 0
            epic_ids: list[str] = []
            for item in target_epics_raw:
                eid = str(item or "").strip()
                if not eid:
                    raise ValueError("target_epics entries must be non-empty epic id strings")
                epic_ids.append(eid)
                ep = epic_index.get(eid.lower())
                if ep is None:
                    warnings.append({
                        "code": "epic_not_found",
                        "severity": "warn",
                        "message": (
                            f"epic '{eid}' was not found in the snapshot backlog; using the epic "
                            f"work-size default ({epic_default} beads)."
                        ),
                    })
                    bead_count += epic_default
                    resolved_epics.append({"epic_id": eid, "title": "", "open_children": epic_default})
                    continue
                children = ep.get("open_children")
                total_children = ep.get("total_children") or 0
                if not isinstance(children, int):
                    children = total_children if total_children else epic_default
                if children == 0 and not total_children:
                    # Empty rollup with no bead data behind it: assume the default.
                    children = epic_default
                bead_count += children
                resolved_epics.append({
                    "epic_id": eid,
                    "title": str(ep.get("title") or ""),
                    "open_children": children,
                })
            target_epics_out = epic_ids
        else:
            raise ValueError("target_epics must be a list of epic ids or an integer count")
    else:
        backlog = snap.get("backlog") if isinstance(snap, dict) else None
        backlog = backlog if isinstance(backlog, dict) else {}
        bead_count = _coerce_int(backlog.get("open"), 0, 0) + _coerce_int(backlog.get("in_progress"), 0, 0)

    if scen.get("avg_hours_per_bead") is None:
        avg_hours = DEFAULT_AVG_HOURS_PER_BEAD
    else:
        avg_hours = _scenario_float(scen["avg_hours_per_bead"], "avg_hours_per_bead", 0.05, 24.0)

    if scen.get("horizon_hours") is None:
        horizon_hours = 24.0
    else:
        horizon_hours = _scenario_float(scen["horizon_hours"], "horizon_hours", 1.0, 720.0)

    if scen.get("off_peak") is not None:
        # Legacy scenario toggle (wp-e3l.27): still validated so invalid types keep
        # raising ValueError, then completely ignored — no off-peak discount exists.
        _scenario_bool(scen["off_peak"], "off_peak")

    if scen.get("basalt_online") is None:
        workers_section = snap.get("workers") if isinstance(snap, dict) else None
        if isinstance(workers_section, dict) and workers_section.get("basalt_online") is not None:
            basalt_online = bool(workers_section["basalt_online"])
        else:
            basalt_online = True
    else:
        basalt_online = _scenario_bool(scen["basalt_online"], "basalt_online")

    beta_model = str(scen.get("beta_model") or "").strip() or None
    project_id = str(scen.get("project_id") or "").strip() or None
    pack_key = str(scen.get("pack_id") or scen.get("pack_stack") or "").strip()

    # --- pack resolution -----------------------------------------------------------
    if pace is None:
        pace_snap = snap.get("pace") if isinstance(snap, dict) else None
        pace = pace_snap if isinstance(pace_snap, dict) else None
    if pace is None:
        pace = compute_fleet_pace(spend_guard=None, sessions=None, policy=pol, now_epoch=now)
    pace_packs = [p for p in (pace.get("packs") or []) if isinstance(p, dict)]

    selected_pack: dict[str, Any] | None = None
    if pack_key:
        low = pack_key.lower()
        for p in pace_packs:
            if low in (
                str(p.get("pack_id") or "").strip().lower(),
                str(p.get("platform") or "").strip().lower(),
                str(p.get("pack_name") or "").strip().lower(),
            ):
                selected_pack = p
                break
        if selected_pack is None:
            warnings.append({
                "code": "unknown_pack_ignored",
                "severity": "warn",
                "message": f"pack '{pack_key}' is not in the priority chain; simulating against the active pack.",
            })
            pack_key = ""
    if selected_pack is None:
        selected_pack = next((p for p in pace_packs if p.get("is_active")), None) or (
            pace_packs[0] if pace_packs else None
        )
    if selected_pack is None:
        selected_pack = {
            "pack_id": "default",
            "pack_name": "Default",
            "platform": "claude",
            "platform_label": "Claude",
            "has_quota_cap": True,
            "exhausted": False,
            "used_pct": 0.0,
            "burn_rate_pct_per_day": 0.0,
            "days_to_reset": None,
            "pace_status": "sustainable",
            "reference_beta_count": 0,
            "recommended_beta_cap": _coerce_int(pol.get("target_beta_cap"), 3, 1, 12),
        }

    # --- Pass 1: capacity ----------------------------------------------------------
    split = compute_worker_split(
        desired_pups,
        basalt_cap=basalt_cap,
        allow_openrouter_spillover=allow_spill,
        spillover_model=spillover_model,
        spillover_chain=pol.get("spillover_chain") or DEFAULT_SPILLOVER_CHAIN,
        basalt_online=basalt_online,
        antigravity_quota_pct=_antigravity_quota_pct_from_pace(pace),
    )
    effective_spillover_model = split["spillover_model"]
    warnings.extend(split.get("warnings") or [])

    seats_section = snap.get("seats") if isinstance(snap, dict) else None
    seats_section = seats_section if isinstance(seats_section, dict) else {}
    active_alphas = _coerce_int(seats_section.get("alphas"), 0, 0)
    max_total_seats = max(1, _coerce_int(seats_section.get("max_total_seats"), pol["max_total_seats"], 1))
    max_total_active_agents = max(
        1,
        _coerce_int(
            seats_section.get("max_total_active_agents"),
            pol.get("max_total_active_agents", DEFAULT_MAX_TOTAL_ACTIVE_AGENTS),
            1,
        ),
    )
    projected_total_seats = max(1, active_alphas) + beta_count + split["effective_pups"]
    projected_worker_agents = beta_count + split["effective_pups"]
    seat_cap_exceeded = projected_total_seats > max_total_seats
    active_agents_ceiling_exceeded = projected_worker_agents > max_total_active_agents

    effective_pups = split["effective_pups"]
    streams = max(1, min(effective_pups, beta_count * max(1, pups_per_beta)))
    coord_eff = max(0.65, 1.0 - 0.04 * max(0, beta_count - 1))
    kv_factor = (
        0.70
        if (basalt_cap > SAFE_BASALT_PUP_CAP and split["basalt_pups"] > SAFE_BASALT_PUP_CAP)
        else 1.0
    )
    effective_parallelism = round(streams * coord_eff * kv_factor, 2)
    spillover_share = round(
        (split["spillover_pups"] / effective_pups) if effective_pups > 0 else 0.0, 4
    )

    stalled = False
    if bead_count == 0:
        beads_per_hour = 0.0
        beads_per_day = 0.0
        estimated_clear_hours: float | None = 0.0
        estimated_clear_days: float | None = 0.0
        spillover_beads = 0.0
        estimated_spillover_usd = 0.0
    elif beta_count == 0 or effective_pups == 0:
        stalled = True
        beads_per_hour = 0.0
        beads_per_day = 0.0
        estimated_clear_hours = None
        estimated_clear_days = None
        spillover_beads = 0.0
        estimated_spillover_usd = 0.0
    else:
        beads_per_hour = round(effective_parallelism / avg_hours, 2)
        if beads_per_hour <= 0:
            stalled = True
            beads_per_hour = 0.0
            beads_per_day = 0.0
            estimated_clear_hours = None
            estimated_clear_days = None
            spillover_beads = 0.0
            estimated_spillover_usd = 0.0
        else:
            beads_per_day = round(beads_per_hour * 24.0, 2)
            estimated_clear_hours = round(bead_count / beads_per_hour, 2)
            estimated_clear_days = round(estimated_clear_hours / 24.0, 2)
            spillover_beads = round(bead_count * spillover_share, 2)
            estimated_spillover_usd = round(spillover_beads * _cost_per_pup_task(effective_spillover_model), 4)

    epic_etas: list[dict[str, Any]] = []
    for ep in resolved_epics:
        if beads_per_hour > 0:
            eta_hours = round(ep["open_children"] / beads_per_hour, 2)
            epic_etas.append({
                "epic_id": ep["epic_id"],
                "title": ep["title"],
                "open_children": ep["open_children"],
                "eta_hours": eta_hours,
                "eta_days": round(eta_hours / 24.0, 2),
            })
        else:
            epic_etas.append({
                "epic_id": ep["epic_id"],
                "title": ep["title"],
                "open_children": ep["open_children"],
                "eta_hours": None,
                "eta_days": None,
            })

    pass1 = {
        "bead_count": bead_count,
        "avg_hours_per_bead": avg_hours,
        "desired_pups": desired_pups,
        "worker_split": split,
        "active_alphas": active_alphas,
        "projected_total_seats": projected_total_seats,
        "projected_worker_agents": projected_worker_agents,
        "max_total_seats": max_total_seats,
        "max_total_active_agents": max_total_active_agents,
        "seat_cap_exceeded": seat_cap_exceeded,
        "active_agents_ceiling_exceeded": active_agents_ceiling_exceeded,
        "streams": streams,
        "coordination_efficiency": round(coord_eff, 4),
        "kv_factor": kv_factor,
        "effective_parallelism": effective_parallelism,
        "spillover_billing_source": split["spillover_billing_source"],
        "spillover_billing_label": split["spillover_billing_label"],
        "spillover_uses_antigravity_quota": split["spillover_uses_antigravity_quota"],
        "beads_per_hour": beads_per_hour,
        "beads_per_day": beads_per_day,
        "estimated_clear_hours": estimated_clear_hours,
        "estimated_clear_days": estimated_clear_days,
        "stalled": stalled,
        "spillover_share": spillover_share,
        "spillover_beads": spillover_beads,
        "estimated_spillover_usd": estimated_spillover_usd,
        "local_basalt_usd": 0.0,
        "epic_etas": epic_etas,
    }

    # --- Pass 2: quota runway --------------------------------------------------------
    platform = str(selected_pack.get("platform") or "").strip().lower() or _resolve_default_platform_fallback()
    has_cap = bool(selected_pack.get("has_quota_cap"))
    used_pct = max(0.0, _coerce_float(selected_pack.get("used_pct"), 0.0))
    days_to_reset_raw = selected_pack.get("days_to_reset")
    days_to_reset = _coerce_float(days_to_reset_raw, 0.0) if days_to_reset_raw is not None else None
    burn_total = max(0.0, _coerce_float(selected_pack.get("burn_rate_pct_per_day"), 0.0))
    ref_pack_betas = max(0, _coerce_int(selected_pack.get("reference_beta_count"), 0))
    pack_exhausted = bool(selected_pack.get("exhausted")) or used_pct >= 100.0

    if not has_cap:
        per_beta_burn = 0.0
    elif burn_total > 0 and ref_pack_betas > 0:
        per_beta_burn = burn_total / ref_pack_betas
    else:
        hint = _model_platform_hint(beta_model) if beta_model else ""
        per_beta_burn = DEFAULT_BETA_BURN_PCT_PER_DAY.get(hint or platform, 0.0)

    # No off-peak discount: projected burn is live telemetry, full rate (wp-e3l.27).
    projected_burn = round(per_beta_burn * beta_count, 2)
    horizon_delta = round(projected_burn * (horizon_hours / 24.0), 2)
    clear_delta = (
        round(projected_burn * (estimated_clear_hours / 24.0), 2)
        if estimated_clear_hours is not None
        else 0.0
    )

    if pack_exhausted:
        projected_days_to_100: float | None = 0.0
        raw_projected_days: float | None = 0.0
    elif projected_burn > 0:
        raw_projected_days = max(0.0, 100.0 - used_pct) / projected_burn
        projected_days_to_100 = round(raw_projected_days, 2)
    else:
        raw_projected_days = None
        projected_days_to_100 = None

    if pack_exhausted:
        projected_pace_status = "exhausted"
    elif not has_cap:
        projected_pace_status = "sustainable"
    elif projected_days_to_100 is None:
        projected_pace_status = "sustainable"
    elif days_to_reset is not None and days_to_reset > 0:
        ratio = (
            raw_projected_days if raw_projected_days is not None else projected_days_to_100
        ) / days_to_reset
        if ratio < 1.0:
            projected_pace_status = "overshooting"
        elif ratio < _coerce_float(pol.get("tight_headroom_ratio"), 1.15):
            projected_pace_status = "tight"
        else:
            projected_pace_status = "sustainable"
    else:
        if used_pct >= 95.0:
            projected_pace_status = "overshooting"
        elif used_pct >= 80.0:
            projected_pace_status = "tight"
        else:
            projected_pace_status = "sustainable"

    will_exhaust_before_reset = projected_pace_status in ("exhausted", "overshooting")

    healthy_failover = [
        e for e in (pace.get("healthy_failover_packs") or []) if isinstance(e, dict)
    ]
    recommended_failover = pace.get("recommended_failover_pack")
    if not isinstance(recommended_failover, dict):
        recommended_failover = None
    failover_available = bool(healthy_failover) or recommended_failover is not None
    failover_chain = [
        {"id": e.get("id"), "name": e.get("name"), "platform": e.get("platform")}
        for e in healthy_failover
    ]
    chain_exhausted = bool(pace.get("chain_exhausted")) or (pack_exhausted and not failover_available)

    pass2 = {
        "pack_id": selected_pack.get("pack_id"),
        "pack_name": selected_pack.get("pack_name"),
        "platform": platform,
        "platform_label": selected_pack.get("platform_label"),
        "has_quota_cap": has_cap,
        "exhausted": pack_exhausted,
        "used_pct": round(used_pct, 2),
        "days_to_reset": days_to_reset,
        "current_burn_rate_pct_per_day": round(burn_total, 2),
        "reference_beta_count": ref_pack_betas,
        "per_beta_burn_pct_per_day": round(per_beta_burn, 2),
        "beta_model": beta_model,
        "projected_burn_pct_per_day": projected_burn,
        "projected_horizon_quota_delta_pct": horizon_delta,
        "projected_clear_quota_delta_pct": clear_delta,
        "projected_days_to_100pct": projected_days_to_100,
        "projected_pace_status": projected_pace_status,
        "will_exhaust_before_reset": will_exhaust_before_reset,
        "failover_available": failover_available,
        "failover_chain": failover_chain,
        "recommended_failover_pack": recommended_failover,
        "chain_exhausted": chain_exhausted,
    }

    # --- aggregated warnings & bottlenecks ---------------------------------------------
    bottlenecks: list[dict[str, Any]] = []
    if seat_cap_exceeded:
        warnings.append({
            "code": "seat_cap_exceeded",
            "severity": "warn",
            "message": (
                f"projected {projected_total_seats} seats exceeds the max_total_seats cap "
                f"{max_total_seats}: trim Betas or Pups."
            ),
        })
        bottlenecks.append({
            "code": "seat_cap",
            "message": f"{projected_total_seats} projected seats vs a {max_total_seats}-seat cap.",
        })
    elif active_agents_ceiling_exceeded:
        warnings.append({
            "code": "active_agents_ceiling_exceeded",
            "severity": "critical" if projected_worker_agents > 12 else "warn",
            "message": (
                f"projected {projected_worker_agents} active workers exceeds the "
                f"max_total_active_agents ceiling {max_total_active_agents}: keep 2-3 Betas "
                "and queue excess Builders for $0 local-basalt."
            ),
        })
        bottlenecks.append({
            "code": "active_agents_ceiling",
            "message": f"{projected_worker_agents} projected workers vs {max_total_active_agents}-agent ceiling.",
        })
    if stalled:
        reason = (
            "no Betas in the scenario"
            if beta_count == 0
            else "no effective Pup capacity (Basalt offline, spillover disabled or zero demand)"
        )
        warnings.append({
            "code": "scenario_stalled",
            "severity": "warn",
            "message": f"the scenario is stalled: {reason}; {bead_count} bead(s) have no ETA.",
        })
        bottlenecks.append({"code": "no_effective_workers", "message": reason + "."})
    if split.get("queued_pups"):
        bottlenecks.append({
            "code": "spillover_disabled",
            "message": f"{split['queued_pups']} Pup(s) are queued because spillover is disabled.",
        })
    if kv_factor < 1.0:
        bottlenecks.append({
            "code": "kv_thrash",
            "message": (
                f"Basalt cap {basalt_cap} with {split['basalt_pups']} local Pup(s) past slot "
                f"{SAFE_BASALT_PUP_CAP}: throughput multiplied by {kv_factor} (KV cache thrash)."
            ),
        })
    if will_exhaust_before_reset:
        warnings.append({
            "code": "quota_runway_short",
            "severity": "critical" if projected_pace_status == "exhausted" else "warn",
            "message": (
                f"at the projected {projected_burn}%/day burn the quota window on "
                f"'{selected_pack.get('pack_name')}' is hit before it resets "
                f"(~{projected_days_to_100} day(s) to 100%)."
            ),
        })
        bottlenecks.append({
            "code": "quota_runway",
            "message": (
                f"projected pace '{projected_pace_status}' on '{selected_pack.get('pack_name')}' "
                f"with {beta_count} Beta(s)."
            ),
        })
    if chain_exhausted:
        warnings.append({
            "code": "chain_exhausted",
            "severity": "critical",
            "message": "the whole priority chain is exhausted; new work should queue.",
        })
        bottlenecks.append({"code": "chain_exhausted", "message": "no healthy pack left in the chain."})

    seen_codes: set[str] = set()
    deduped_warnings: list[dict[str, Any]] = []
    for w in warnings:
        code = str(w.get("code") or "")
        if code and code in seen_codes:
            continue
        seen_codes.add(code)
        deduped_warnings.append(w)

    # --- recommended settings & summary ---------------------------------------------------
    safe_beta = _coerce_int(selected_pack.get("recommended_beta_cap"), _coerce_int(pol.get("target_beta_cap"), 3), 0, 12)
    seat_headroom = max(1, max_total_seats - max(1, active_alphas))
    safe_beta = min(safe_beta, seat_headroom)
    pol_chain = [str(m) for m in (pol.get("spillover_chain") or []) if str(m).strip()]
    rec_spillover_model = (
        str(pol.get("spillover_model"))
        if _is_valid_spillover_model(pol.get("spillover_model"))
        else (pol_chain[0] if pol_chain else "helium")
    )
    recommended_settings = {
        "basalt_cap": SAFE_BASALT_PUP_CAP,
        "max_basalt_builders": SAFE_BASALT_BUILDERS_CAP,
        "max_basalt_reviewers": SAFE_BASALT_REVIEWERS_CAP,
        "max_total_active_agents": DEFAULT_MAX_TOTAL_ACTIVE_AGENTS,
        "builder_spillover_policy": "queue",
        "beta_count": safe_beta,
        "allow_openrouter_spillover": True,
        "spillover_model": rec_spillover_model,
        "rationale": (
            f"Keep Basalt at {SAFE_BASALT_BUILDERS_CAP} Builders + {SAFE_BASALT_REVIEWERS_CAP} Reviewers "
            f"(hard cap {SAFE_BASALT_PUP_CAP}, no primary local compute KV thrash) within the "
            f"{DEFAULT_MAX_TOTAL_ACTIVE_AGENTS}-agent ceiling, queue excess Builders for $0 local-basalt "
            f"rather than spilling big edits to Flash, run {safe_beta} Beta(s) on "
            f"'{selected_pack.get('pack_name')}' ({selected_pack.get('pace_status')} pace), and route "
            "routine/P1/P2/P3 reviews to $0 local-basalt (spilling to $0 helium) and reserve glm-pro (--effort medium, --max-turns 12) strictly for P0/security/auth/billing/migrations."
            if not stalled
            else f"Fix the stall first ({beta_count} Beta(s), {effective_pups} effective Pup(s)), then keep Basalt at 2B/2R (cap {SAFE_BASALT_PUP_CAP}) and queue excess Builders."
        ),
    }

    if bead_count == 0:
        summary = "No beads in the scenario: nothing to clear (ETA 0 h)."
    elif stalled:
        summary = (
            f"Stalled: {bead_count} bead(s) requested but the scenario has {beta_count} Beta(s) and "
            f"{effective_pups} effective Pup(s) — no throughput."
        )
    else:
        summary = (
            f"Clearing {bead_count} bead(s) with {beta_count} Beta(s) and {effective_pups} effective "
            f"Pup(s) takes ~{estimated_clear_hours} h (~{estimated_clear_days} d) at ~{beads_per_hour} "
            f"bead(s)/h; {spillover_beads} bead(s) ride spillover (~${estimated_spillover_usd}); "
            f"projected quota pace on '{selected_pack.get('pack_name')}': {projected_pace_status}."
        )

    normalized_scenario = {
        "beta_count": beta_count,
        "pups_per_beta": pups_per_beta,
        "total_pups": desired_pups,
        "basalt_cap": basalt_cap,
        "allow_openrouter_spillover": allow_spill,
        "spillover_model": spillover_model,
        "bead_count": bead_count,
        "target_epics": target_epics_out,
        "avg_hours_per_bead": avg_hours,
        "pack_id": selected_pack.get("pack_id"),
        "pack_stack": pack_key or None,
        "beta_model": beta_model,
        "horizon_hours": horizon_hours,
        "basalt_online": basalt_online,
        "project_id": project_id,
    }

    return {
        "ok": True,
        "read_only": True,
        "generated_at": _utc_now_iso(now),
        "scenario": normalized_scenario,
        "pass1_capacity": pass1,
        "pass2_quota_runway": pass2,
        "warnings": deduped_warnings,
        "bottlenecks": bottlenecks,
        "recommended_settings": recommended_settings,
        "summary": summary,
    }


# --- dispatch quote ----------------------------------------------------------------------

_QUOTE_KEYS = frozenset({
    "work_size", "bead_count", "est_pups", "target_project",
    "pack_id", "priority", "off_peak_eligible",
    "proposed_policy_patch", "ttl_seconds",
})


def _build_dispatch_cost_estimate(
    *,
    projected_quota_delta_pct: float,
    projected_cost_usd: float,
    review_cash_usd_est: float,
    review_cash_max_usd: float = 0.0,
    review_model: str,
    projected_eta_hours: float | None,
    worker_split: dict[str, Any],
    spillover_model: str,
    plan_platform: str,
    plan_has_quota_cap: bool,
) -> dict[str, Any]:
    """Compact rough cost summary for dispatch-card UI hydration (wp-e3l.21).

    Strictly separates subscription plan quota % (Claude/Antigravity/Codex)
    from paid API cash USD (OpenRouter spillover + optional glm-pro review).
    """
    plan_pct = round(max(0.0, float(projected_quota_delta_pct)), 2)
    api_cash = round(max(0.0, float(projected_cost_usd)), 4)
    review_cash = round(max(0.0, float(review_cash_usd_est)), 4)
    review_cash_max = round(max(review_cash, float(review_cash_max_usd)), 4)
    total_cash = round(api_cash + review_cash, 4)
    total_cash_max = round(api_cash + review_cash_max, 4)

    basalt_pups = _coerce_int(worker_split.get("basalt_pups"), 0, 0)
    spillover_pups = _coerce_int(worker_split.get("spillover_pups"), 0, 0)
    queued_pups = _coerce_int(worker_split.get("queued_pups"), 0, 0)
    eff_spill = str(worker_split.get("spillover_model") or spillover_model or "")
    spill_is_helium = bool(worker_split.get("spillover_uses_antigravity_quota")) or _is_helium_spillover_model(eff_spill)

    worker_parts: list[str] = []
    if basalt_pups > 0:
        worker_parts.append(f"{basalt_pups} Basalt Pup{'s' if basalt_pups != 1 else ''} ($0)")
    if spillover_pups > 0:
        if spill_is_helium:
            worker_parts.append(f"{spillover_pups} Helium Pup{'s' if spillover_pups != 1 else ''}")
        else:
            worker_parts.append(f"{spillover_pups} OpenRouter Pup{'s' if spillover_pups != 1 else ''}")
    if queued_pups > 0:
        worker_parts.append(f"{queued_pups} queued Pup{'s' if queued_pups != 1 else ''}")
    worker_summary = " + ".join(worker_parts) if worker_parts else "0 Pups"

    if plan_pct <= 0.0:
        plan_part = "+0% plan quota"
    elif plan_pct < 0.1:
        plan_part = f"+{plan_pct:.2f}% plan quota"
    elif plan_pct < 10.0 and not float(plan_pct).is_integer():
        plan_part = f"+{plan_pct:.1f}% plan quota"
    else:
        plan_part = f"+{plan_pct:.0f}% plan quota"

    if review_cash > 0.0:
        amt = f"{total_cash:.3f}" if total_cash < 0.01 else f"{total_cash:.2f}"
        suffix = " (glm-pro review)" if api_cash <= 0.0 else ""
        cash_part = f"~${amt} cash{suffix}"
    elif review_cash_max > 0.0:
        rev_max_amt = f"{review_cash_max:.3f}" if review_cash_max < 0.01 else f"{review_cash_max:.2f}"
        if api_cash <= 0.0:
            cash_part = f"$0 cash (up to ~${rev_max_amt} review)"
        else:
            api_amt = f"{api_cash:.3f}" if api_cash < 0.01 else f"{api_cash:.2f}"
            cash_part = f"~${api_amt} cash (+up to ~${rev_max_amt} review)"
    elif total_cash <= 0.0:
        cash_part = "$0 cash"
    else:
        # No review tier at all (bead_count <= 0): spillover cash only.
        api_amt = f"{api_cash:.3f}" if api_cash < 0.01 else f"{api_cash:.2f}"
        cash_part = f"~${api_amt} cash"

    if not isinstance(projected_eta_hours, (int, float)):
        eta_part = "ETA unknown"
    elif projected_eta_hours <= 0.0:
        eta_part = "~0m ETA"
    elif projected_eta_hours < 1.0:
        eta_part = f"~{max(1, round(float(projected_eta_hours) * 60))}m ETA"
    elif float(projected_eta_hours).is_integer():
        eta_part = f"~{int(projected_eta_hours)}h ETA"
    else:
        eta_part = f"~{float(projected_eta_hours):.1f}h ETA"

    return {
        "plan_quota_delta_pct": plan_pct,
        "plan_platform": str(plan_platform or ""),
        "plan_has_quota_cap": bool(plan_has_quota_cap),
        "api_cash_usd": api_cash,
        "review_cash_usd_est": review_cash,
        "review_cash_max_usd": review_cash_max,
        "total_cash_usd_est": total_cash,
        "total_cash_max_usd": total_cash_max,
        "review_model": str(review_model or "none"),
        "eta_hours": projected_eta_hours,
        "worker_summary": worker_summary,
        "spillover_uses_plan_quota": bool(spill_is_helium and spillover_pups > 0),
        "display_label": f"{plan_part} · {cash_part} · {eta_part}",
    }


def build_fleet_quote(
    request: dict[str, Any] | None = None,
    *,
    snapshot: dict[str, Any] | None = None,
    pace: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
    now_epoch: float | None = None,
    actor_scope: str | None = None,
) -> dict[str, Any]:
    """What would this work item cost the fleet right now? Pure and read-only.

    Raises ``ValueError`` on malformed request input.
    """
    pol = normalize_policy(policy)
    now = time.time() if now_epoch is None else float(now_epoch)

    if request is not None and not isinstance(request, dict):
        raise ValueError("quote request must be a dict")
    req: dict[str, Any] = request if isinstance(request, dict) else {}
    unknown = sorted(str(k) for k in req if k not in _QUOTE_KEYS)
    if unknown:
        raise ValueError(f"unknown quote keys: {', '.join(unknown)}")

    # --- quote contract fields (wp-4yc.4) -------------------------------------------
    ttl_seconds = DEFAULT_QUOTE_TTL_SECONDS
    if req.get("ttl_seconds") is not None:
        ttl_seconds = _validate_int_range(req["ttl_seconds"], "ttl_seconds", 60, 86400)
    expires_at = _utc_now_iso(now + ttl_seconds)
    scope = str(actor_scope or "human").strip().lower() or "human"

    proposed_clean_patch, tier3_flags, requires_unsafe_basalt_ack = (
        _normalize_proposed_patch_for_quote(req.get("proposed_policy_patch"))
    )

    work_size = str(req.get("work_size") or "task").strip().lower() or "task"
    if work_size not in WORK_SIZE_DEFAULTS:
        raise ValueError(
            f"work_size must be one of: {', '.join(sorted(WORK_SIZE_DEFAULTS))}"
        )
    size_defaults = WORK_SIZE_DEFAULTS[work_size]

    bead_count = (
        _scenario_int(req["bead_count"], "bead_count", 0, 100_000)
        if req.get("bead_count") is not None
        else int(size_defaults["bead_count"])
    )
    est_pups = (
        _scenario_int(req["est_pups"], "est_pups", 0, 48)
        if req.get("est_pups") is not None
        else int(size_defaults["est_pups"])
    )
    target_project = str(req.get("target_project") or "").strip() or None
    pack_id = str(req.get("pack_id") or "").strip() or None
    priority = _scenario_int(req["priority"], "priority", 0, 4) if req.get("priority") is not None else 2
    if req.get("off_peak_eligible") is not None:
        # Legacy request field (wp-e3l.27): still validated so malformed values keep
        # raising ValueError (400 at the HTTP layer), then completely ignored — it
        # never feeds recommended_action, quote_id_payload or any output field.
        _scenario_bool(req["off_peak_eligible"], "off_peak_eligible")

    if not isinstance(snapshot, dict):
        snapshot = build_fleet_snapshot(
            spend_guard=None, sessions=None, projects=None, policy=pol, now_epoch=now
        )
    if pace is None:
        pace_snap = snapshot.get("pace")
        pace = pace_snap if isinstance(pace_snap, dict) else None
    if pace is None:
        pace = compute_fleet_pace(spend_guard=None, sessions=None, policy=pol, now_epoch=now)

    seats = snapshot.get("seats")
    seats = seats if isinstance(seats, dict) else {}
    workers = snapshot.get("workers")
    workers = workers if isinstance(workers, dict) else {}
    active_total = _coerce_int(seats.get("total"), 0, 0)
    active_betas = _coerce_int(seats.get("betas"), 0, 0)
    # seats["workers"] counts pups + reviewers; Betas are execution workers too.
    # Prefer seats["active_workers"] when present, else betas + workers, else total - alphas.
    if seats.get("active_workers") is not None:
        active_worker_agents = _coerce_int(seats.get("active_workers"), 0, 0)
    elif seats.get("workers") is not None:
        active_worker_agents = active_betas + _coerce_int(seats.get("workers"), 0, 0)
    else:
        active_worker_agents = max(0, active_total - _coerce_int(seats.get("alphas"), 0, 0))
    active_basalt_pups = _coerce_int(workers.get("active_basalt_pups"), 0, 0)
    active_basalt_builders = _coerce_int(workers.get("active_basalt_builders"), active_basalt_pups, 0)
    active_basalt_reviewers = _coerce_int(workers.get("active_basalt_reviewers"), 0, 0)
    basalt_cap = _coerce_int(
        workers.get("basalt_slot_cap"), pol["basalt_pup_cap"], 0, MAX_UNSAFE_BASALT_PUP_CAP
    )
    max_basalt_builders = min(
        basalt_cap,
        _coerce_int(workers.get("max_basalt_builders"), pol["max_basalt_builders"], 0, MAX_UNSAFE_BASALT_PUP_CAP),
    )
    max_basalt_reviewers = min(
        basalt_cap,
        _coerce_int(workers.get("max_basalt_reviewers"), pol["max_basalt_reviewers"], 0, MAX_UNSAFE_BASALT_PUP_CAP),
    )
    builder_spillover_policy = str(
        workers.get("builder_spillover_policy") or pol.get("builder_spillover_policy") or "queue"
    )
    allow_spill = bool(workers.get("allow_openrouter_spillover", pol["allow_openrouter_spillover"]))
    spillover_model = str(workers.get("spillover_model") or pol["spillover_model"])
    basalt_online = bool(workers.get("basalt_online", True))
    low_spend_active = bool(pace.get("effective_low_spend"))
    max_total_seats = max(1, _coerce_int(seats.get("max_total_seats"), pol["max_total_seats"], 1))
    max_total_active_agents = max(
        1,
        _coerce_int(
            seats.get("max_total_active_agents"),
            pol.get("max_total_active_agents", DEFAULT_MAX_TOTAL_ACTIVE_AGENTS),
            1,
        ),
    )

    needed_beta = 0
    if est_pups > 0 and bead_count > 0:
        needed_beta = max(1, math.ceil(est_pups / max(1, _coerce_int(pol.get("max_pups_per_beta"), 2))))

    # Simulate adding this batch into the remaining free Basalt slots so
    # incremental spillover cost reflects live GPU occupancy.
    available_basalt_slots = max(0, basalt_cap - active_basalt_pups)
    sim = simulate_fleet_scenario(
        {
            "beta_count": needed_beta,
            "total_pups": est_pups,
            "bead_count": bead_count,
            "basalt_cap": available_basalt_slots,
            "allow_openrouter_spillover": allow_spill,
            "spillover_model": spillover_model,
            "basalt_online": basalt_online,
            "pack_id": pack_id or "",
        },
        snapshot=snapshot,
        pace=pace,
        policy=pol,
        now_epoch=now,
    )

    pass1 = sim.get("pass1_capacity") if isinstance(sim.get("pass1_capacity"), dict) else {}
    pass2 = sim.get("pass2_quota_runway") if isinstance(sim.get("pass2_quota_runway"), dict) else {}
    worker_split = pass1.get("worker_split")
    if not isinstance(worker_split, dict):
        worker_split = compute_worker_split(
            est_pups,
            basalt_cap=basalt_cap,
            allow_openrouter_spillover=allow_spill,
            spillover_model=spillover_model,
            spillover_chain=pol.get("spillover_chain") or DEFAULT_SPILLOVER_CHAIN,
            basalt_online=basalt_online,
            antigravity_quota_pct=_antigravity_quota_pct_from_pace(pace),
        )
    projected_eta_hours = pass1.get("estimated_clear_hours")
    projected_cost_usd = _coerce_float(pass1.get("estimated_spillover_usd"), 0.0, 0.0)
    projected_quota_delta_pct = _coerce_float(pass2.get("projected_clear_quota_delta_pct"), 0.0)

    # --- guardrails -----------------------------------------------------------------
    guardrails: list[dict[str, Any]] = []

    def _add(code: str, severity: str, message: str) -> None:
        guardrails.append({"code": code, "severity": severity, "message": message})

    chain_exhausted = bool(pass2.get("chain_exhausted"))
    if chain_exhausted:
        _add(
            "chain_exhausted",
            "critical",
            "The whole priority chain is exhausted; queue this work until a quota window resets.",
        )

    primary_entry = next(
        (p for p in (pace.get("packs") or []) if isinstance(p, dict) and p.get("is_active")),
        None,
    )
    primary_exhausted = bool((primary_entry or {}).get("exhausted"))
    failover_available = bool(pass2.get("failover_available"))
    if primary_exhausted:
        if failover_available:
            _add(
                "primary_pack_exhausted",
                "warn",
                f"Primary pack '{(primary_entry or {}).get('pack_name')}' is exhausted, but a "
                "healthy failover pack exists.",
            )
        else:
            _add(
                "primary_pack_exhausted",
                "critical",
                f"Primary pack '{(primary_entry or {}).get('pack_name')}' is exhausted and no "
                "healthy failover pack remains.",
            )

    if low_spend_active:
        _add(
            "low_spend_active",
            "warn",
            "Low-Spend Mode is active: Pups run on deep/glm/local tiers and Betas stay parked.",
        )

    projected_seats = active_total + est_pups + needed_beta
    projected_worker_agents = active_worker_agents + est_pups + needed_beta
    if projected_seats > max_total_seats:
        severity = "warn" if projected_seats <= max_total_seats + 1 else "critical"
        _add(
            "seats_at_cap",
            severity,
            f"Adding this work projects {projected_seats} seats, above the max_total_seats cap "
            f"{max_total_seats}.",
        )
    elif projected_worker_agents > max_total_active_agents:
        severity = "critical" if projected_worker_agents > 12 else "warn"
        _add(
            "active_agents_ceiling_exceeded",
            severity,
            f"Adding this work projects {projected_worker_agents} active workers, above the "
            f"{max_total_active_agents}-agent workstation ceiling (keep 2-3 Betas and queue excess Builders).",
        )

    projected_basalt_pups = active_basalt_pups + est_pups
    projected_basalt_builders = active_basalt_builders + est_pups
    if projected_basalt_pups > basalt_cap:
        if not allow_spill:
            _add(
                "basalt_slots_full_no_spillover",
                "warn",
                f"{projected_basalt_pups} Pup(s) would want the {basalt_cap} Basalt slot(s) but "
                f"spillover is disabled: {projected_basalt_pups - basalt_cap} would queue.",
            )
        else:
            spill_tier = (
                "Antigravity Plan · $0 API cash, shared quota"
                if _is_helium_spillover_model(worker_split.get("spillover_model") or spillover_model)
                else "OpenRouter"
            )
            eff_sp_model = str(worker_split.get("spillover_model") or spillover_model)
            _add(
                "basalt_spillover_active",
                "info",
                f"Pup #{SAFE_BASALT_PUP_CAP + 1}+ of this plan ({projected_basalt_pups} total vs "
                f"{basalt_cap} Basalt slot(s)) spills to {eff_sp_model} ({spill_tier}) instead "
                "of the local Basalt slots.",
            )
    if (
        allow_spill
        and builder_spillover_policy == "queue"
        and est_pups > 0
        and projected_basalt_builders > max_basalt_builders
        and projected_seats <= max_total_seats
    ):
        excess_b = projected_basalt_builders - max_basalt_builders
        _add(
            "basalt_builder_queue_first",
            "info",
            f"Queue-first Builder policy: {excess_b} Builder(s) past the {max_basalt_builders}-Builder "
            f"local-Basalt cap ({active_basalt_builders} active + {est_pups} requested) queue for "
            f"$0 local-basalt rather than spilling big monolith edits to Flash ({spillover_model}).",
        )

    active_pace_status = str((primary_entry or {}).get("pace_status") or "")
    projected_status = str(pass2.get("projected_pace_status") or "")
    # Live quota-reset horizon (days) from the simulation, falling back to the
    # active pack entry; drives the "queue until quota resets (~Nd)" guidance
    # (wp-e3l.27 replaced the fabricated off-peak discount with real telemetry).
    def _sanitize_positive_days(val: Any) -> float | None:
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            f = float(val)
            if math.isfinite(f) and f > 0:
                return round(f, 2) if f >= 0.01 else round(f, 4)
        return None

    days_to_reset = _sanitize_positive_days(pass2.get("days_to_reset"))
    if days_to_reset is None:
        days_to_reset = _sanitize_positive_days((primary_entry or {}).get("days_to_reset"))

    def _reset_days_positive() -> bool:
        return days_to_reset is not None and days_to_reset > 0

    def reset_days_str() -> str:
        """Short day count for messages; "" when there is no positive horizon."""
        if not _reset_days_positive():
            return ""
        assert days_to_reset is not None
        if days_to_reset < 0.01:
            return "<0.01"
        return f"{days_to_reset:.2f}".rstrip("0").rstrip(".")

    quota_overshooting = (
        active_pace_status in ("overshooting", "exhausted")
        or projected_status in ("overshooting", "exhausted")
    )
    if quota_overshooting:
        _rd = reset_days_str()
        _reset_note = f": queue until quota resets (~{_rd} day(s))" if _rd else ": queue until quota resets"
        _add(
            "quota_overshooting",
            "warn",
            f"Quota pace is overshooting (active: {active_pace_status or 'unknown'}, projected "
            f"with this batch: {projected_status or 'unknown'}){_reset_note}.",
        )
    quota_tight = active_pace_status == "tight" or projected_status == "tight"
    if quota_tight and not quota_overshooting:
        severity = "warn" if work_size in ("epic", "initiative") else "info"
        _rd = reset_days_str()
        _reset_note = f" until quota resets (~{_rd} day(s))" if _rd else " until quota resets"
        _add(
            "quota_tight",
            severity,
            f"Quota headroom is tight (active: {active_pace_status or 'unknown'}, projected: "
            f"{projected_status or 'unknown'}): queue large work{_reset_note} "
            "or route excess Builders to local-Basalt queue.",
        )

    # --- recommended action -------------------------------------------------------------
    # Only "dispatch" or "queue" (wp-e3l.27 removed the fabricated "off_peak"
    # action; quota pressure now queues until the live quota window resets).
    codes = {str(g.get("code")) for g in guardrails}
    large_work = work_size in ("epic", "initiative")
    quota_queue_trigger = (
        "chain_exhausted" in codes
        or "quota_overshooting" in codes
        or (primary_exhausted and not failover_available)
        or ("quota_tight" in codes and large_work)
    )
    capacity_queue_trigger = (
        "seats_at_cap" in codes
        or "active_agents_ceiling_exceeded" in codes
        or "basalt_slots_full_no_spillover" in codes
        or (low_spend_active and large_work)
    )
    if quota_queue_trigger or capacity_queue_trigger:
        recommended_action = "queue"
    else:
        recommended_action = "dispatch"

    queue_strategy: str | None = None
    if recommended_action == "dispatch":
        recommended_action_label = "Dispatch Now"
    elif quota_queue_trigger:
        _rd = reset_days_str()
        recommended_action_label = (
            f"Queue Until Quota Reset (~{_rd}d)" if _rd else "Queue Until Quota Reset"
        )
        queue_strategy = "quota_reset"
    elif basalt_online and (
        "basalt_slots_full_no_spillover" in codes
        or "basalt_builder_queue_first" in codes
        or (low_spend_active and large_work)
    ):
        recommended_action_label = "Local-Basalt Queue"
        queue_strategy = "local_basalt"
    else:
        recommended_action_label = "Queue"
        queue_strategy = "capacity"

    eta_txt = (
        f"~{projected_eta_hours} h"
        if isinstance(projected_eta_hours, (int, float))
        else "unknown (stalled)"
    )
    basalt_reviewers_free = max(
        0, min(max_basalt_reviewers - active_basalt_reviewers, max(0, basalt_cap - active_basalt_pups))
    )
    glm_pro_review_cost = _cost_per_pup_task("glm-pro")
    # Mirror the real reviewer router (howl reviewer_routing.go, wp-vvg.8):
    # routine/P1/P2/P3 diffs route to $0 local-basalt and spill to $0 helium
    # when Basalt 2R slots are full; only P0 or security/auth/billing/migration
    # diffs escalate to paid glm-pro (--effort medium, --max-turns 12).
    if bead_count <= 0:
        review_model = "none"
        review_cash_usd_est = 0.0
        review_cash_max_usd = 0.0
    elif priority == 0:
        review_model = "glm-pro"
        review_cash_usd_est = round(float(glm_pro_review_cost), 4)
        review_cash_max_usd = review_cash_usd_est
    else:
        review_model = "auto"
        review_cash_usd_est = 0.0
        review_cash_max_usd = round(float(glm_pro_review_cost), 4)

    if recommended_action == "queue":
        _rd = reset_days_str()
        _reset_note = f" (~{_rd} day(s) to reset)" if _rd else ""
        reasons = [
            "the quota chain is exhausted" if "chain_exhausted" in codes else "",
            "the primary pack is exhausted with no healthy failover"
            if (primary_exhausted and not failover_available and "chain_exhausted" not in codes)
            else "",
            f"quota pace is overshooting{_reset_note}"
            if "quota_overshooting" in codes
            else "",
            f"quota headroom is tight for large work{_reset_note}"
            if ("quota_tight" in codes and large_work)
            else "",
            "the seat cap would be exceeded" if "seats_at_cap" in codes else "",
            f"the {max_total_active_agents}-agent workstation ceiling would be exceeded"
            if "active_agents_ceiling_exceeded" in codes
            else "",
            "Basalt slots are full and spillover is disabled"
            if "basalt_slots_full_no_spillover" in codes
            else "",
            "Low-Spend Mode is active for large work"
            if (low_spend_active and large_work)
            else "",
        ]
        if review_cash_usd_est > 0:
            review_note = f" + ~${review_cash_usd_est:.2f} glm-pro review"
        elif review_cash_max_usd > 0:
            review_note = f" (+ up to ~${review_cash_max_usd:.2f} if glm-pro review)"
        else:
            review_note = ""
        rationale = (
            f"Queue this {work_size} ({bead_count} bead(s), ~{est_pups} Pup(s)): "
            + "; ".join(r for r in reasons if r)
            + f". If dispatched now: ETA {eta_txt}, ~${projected_cost_usd:.4f} spillover{review_note}, "
            + f"+{projected_quota_delta_pct:.2f}% quota over the batch."
        )
    else:
        rationale = (
            f"Dispatch now: {bead_count} bead(s) with ~{est_pups} Pup(s) fits current capacity "
            f"(ETA {eta_txt}, ~${projected_cost_usd:.4f} spillover, "
            f"+{projected_quota_delta_pct:.2f}% quota over the batch)."
        )

    # --- Tier-3 human-only project detection (wp-4yc.4) ------------------------------
    is_human_only_project = _snapshot_target_is_human_only(snapshot, target_project)
    if is_human_only_project:
        tier3_flags.append({
            "code": "tier3_human_only_project",
            "severity": "warn",
            "tier": 3,
            "message": (
                f"Target project '{target_project}' is human-only: applying any fleet policy "
                "change for it requires explicit Human/CEO approval (Tier-3)."
            ),
        })

    # --- before/after policy comparison (wp-4yc.4) ------------------------------------
    after_pol = normalize_policy({**pol, **proposed_clean_patch})
    changed_keys = sorted(k for k in after_pol if pol.get(k) != after_pol.get(k))

    if changed_keys:
        after_available_basalt = max(0, after_pol["basalt_pup_cap"] - active_basalt_pups)
        after_sim = simulate_fleet_scenario(
            {
                "beta_count": needed_beta,
                "total_pups": est_pups,
                "bead_count": bead_count,
                "basalt_cap": after_available_basalt,
                "allow_openrouter_spillover": after_pol["allow_openrouter_spillover"],
                "spillover_model": after_pol["spillover_model"],
                "basalt_online": basalt_online,
                "pack_id": pack_id or "",
            },
            snapshot=snapshot,
            pace=pace,
            policy=after_pol,
            now_epoch=now,
        )
    else:
        after_sim = sim

    after_pass1 = after_sim.get("pass1_capacity") if isinstance(after_sim.get("pass1_capacity"), dict) else {}
    after_pass2 = after_sim.get("pass2_quota_runway") if isinstance(after_sim.get("pass2_quota_runway"), dict) else {}
    after_eta_hours = after_pass1.get("estimated_clear_hours")
    after_quota_delta_pct = _coerce_float(after_pass2.get("projected_clear_quota_delta_pct"), 0.0)
    after_split = after_pass1.get("worker_split")
    after_split = after_split if isinstance(after_split, dict) else {}

    def _reset_window_safe(pass2_section: dict[str, Any]) -> bool:
        status = str(pass2_section.get("projected_pace_status") or "")
        return status not in ("overshooting", "exhausted") and not bool(pass2_section.get("chain_exhausted"))

    before_split = worker_split if isinstance(worker_split, dict) else {}
    before_usd = round(float(projected_cost_usd), 4)
    after_usd = round(float(_coerce_float(after_pass1.get("estimated_spillover_usd"), 0.0, 0.0)), 4)

    policy_fingerprint = compute_policy_fingerprint(pol)
    quote_hash = compute_policy_quote_hash(pol, proposed_clean_patch)
    quote_id_payload = {
        "quote_hash": quote_hash,
        "work_size": work_size,
        "bead_count": bead_count,
        "est_pups": est_pups,
        "target_project": target_project,
        "pack_id": pack_id,
        "priority": priority,
        "generated_at": _utc_now_iso(now),
        "ttl_seconds": ttl_seconds,
    }
    quote_id = "fq_" + hashlib.sha256(
        json.dumps(quote_id_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]

    eta_delta = (
        round(float(after_eta_hours) - float(projected_eta_hours), 2)
        if isinstance(projected_eta_hours, (int, float))
        and isinstance(after_eta_hours, (int, float))
        else None
    )
    quota_delta_diff = round(float(after_quota_delta_pct) - float(projected_quota_delta_pct), 2)
    before_days_100 = (primary_entry or {}).get("days_to_100pct")
    after_days_100 = after_pass2.get("projected_days_to_100pct")
    days_100_delta = (
        round(float(after_days_100) - float(before_days_100), 2)
        if isinstance(before_days_100, (int, float))
        and isinstance(after_days_100, (int, float))
        else None
    )

    before_vs_after = {
        "current_policy": pol,
        "proposed_policy": after_pol,
        "changed_keys": changed_keys,
        "eta_hours": {
            "before": projected_eta_hours,
            "after": after_eta_hours,
            "delta": eta_delta,
        },
        "quota_runway": {
            "before_pace_status": projected_status or None,
            "after_pace_status": str(after_pass2.get("projected_pace_status") or "") or None,
            "before_quota_delta_pct": round(float(projected_quota_delta_pct), 2),
            "after_quota_delta_pct": round(float(after_quota_delta_pct), 2),
            "quota_delta_pct_diff": quota_delta_diff,
            "before_days_to_100pct": before_days_100,
            "after_days_to_100pct": after_days_100,
            "days_to_100pct_delta": days_100_delta,
            "reset_window_safe_before": _reset_window_safe(pass2),
            "reset_window_safe_after": _reset_window_safe(after_pass2),
        },
        "workers": {
            "safe_basalt_cap": SAFE_BASALT_PUP_CAP,
            "basalt_cap_before": basalt_cap,
            "basalt_cap_after": after_pol["basalt_pup_cap"],
            "basalt_pups_before": active_basalt_pups,
            "basalt_pups_after": active_basalt_pups,
            "spillover_pups_before": _coerce_int(before_split.get("spillover_pups"), 0, 0),
            "spillover_pups_after": _coerce_int(after_split.get("spillover_pups"), 0, 0),
            "spillover_model_before": str(before_split.get("spillover_model") or spillover_model),
            "spillover_model_after": str(after_split.get("spillover_model") or after_pol["spillover_model"]),
            "spillover_usd_before": before_usd,
            "spillover_usd_after": after_usd,
            "spillover_usd_delta": round(after_usd - before_usd, 4),
            "within_safe_basalt_cap": after_pol["basalt_pup_cap"] <= SAFE_BASALT_PUP_CAP,
            "kv_thrash_risk": bool(after_pol["basalt_pup_cap"] > SAFE_BASALT_PUP_CAP),
        },
    }

    # --- combined warnings, guardrails object, Sara brief & dispatch card --------------
    warnings: list[dict[str, Any]] = []
    seen_warning_codes: set[str] = set()
    for item in list(guardrails) + list(tier3_flags):
        code = str(item.get("code") or "")
        if code and code in seen_warning_codes:
            continue
        if code:
            seen_warning_codes.add(code)
        warnings.append(item)

    guardrails_obj = {
        "triggered": list(guardrails),
        "tier3_flags": list(tier3_flags),
        "requires_human_confirmation": True,
        "requires_unsafe_basalt_ack": bool(requires_unsafe_basalt_ack),
        "human_only_project": bool(is_human_only_project),
        "safe_basalt_cap": SAFE_BASALT_PUP_CAP,
    }

    has_policy_changes = bool(changed_keys)
    if has_policy_changes:
        headline = (
            f"Fleet quote: {work_size} ({bead_count} bead(s), ~{est_pups} Pup(s)) "
            f"with {len(changed_keys)} policy change(s) proposed"
        )
    else:
        headline = (
            f"Fleet quote: {work_size} ({bead_count} bead(s), ~{est_pups} Pup(s)) "
            f"-> {recommended_action}"
        )
    reviewer_routing_summary = {
        "routine_model": "local-basalt",
        "routine_spillover_model": "helium",
        "routine_effort": "max",
        "routine_est_cost_usd": 0.0,
        "deep_model": "glm-pro",
        "deep_effort": "medium",
        "deep_max_turns": 12,
        "deep_est_cost_usd": glm_pro_review_cost,
        "basalt_reviewers_available": basalt_reviewers_free,
        "max_basalt_reviewers": max_basalt_reviewers,
        "note": (
            f"Routine/P1/P2/P3 diffs -> $0 local-basalt (--effort max, "
            f"{basalt_reviewers_free}/{max_basalt_reviewers} free) with $0 helium spillover; "
            f"P0/security/auth/billing/migrations -> glm-pro (--effort medium, --max-turns 12, ~${glm_pro_review_cost:.2f}/review)."
        ),
    }

    dispatch_cost_estimate = _build_dispatch_cost_estimate(
        projected_quota_delta_pct=projected_quota_delta_pct,
        projected_cost_usd=projected_cost_usd,
        review_cash_usd_est=review_cash_usd_est,
        review_cash_max_usd=review_cash_max_usd,
        review_model=review_model,
        projected_eta_hours=projected_eta_hours,
        worker_split=worker_split,
        spillover_model=spillover_model,
        plan_platform=str(pass2.get("platform") or ""),
        plan_has_quota_cap=bool(pass2.get("has_quota_cap")),
    )

    md_lines = [
        f"**{headline}**",
        f"- Recommended action: **{recommended_action}**",
        f"- ETA: {eta_txt}; spillover ~${projected_cost_usd:.4f}; "
        f"+{projected_quota_delta_pct:.2f}% quota over the batch",
        f"- Basalt slots: {active_basalt_pups} active of {basalt_cap} "
        f"({max(0, basalt_cap - active_basalt_pups)} free; "
        f"{active_basalt_builders}/{max_basalt_builders} Builders, "
        f"{active_basalt_reviewers}/{max_basalt_reviewers} Reviewers; "
        f"builder policy: {builder_spillover_policy})",
        f"- Reviewer routing: {reviewer_routing_summary['note']}",
        f"- Reset window safe: {'yes' if _reset_window_safe(pass2) else 'no'}",
    ]
    if has_policy_changes:
        md_lines.append(f"- Policy changes proposed: {', '.join(changed_keys)}")
    if tier3_flags:
        md_lines.append("- Tier-3 flags: " + ", ".join(str(f.get("code")) for f in tier3_flags))
    md_lines.append("- **Human/CEO confirmation required to apply** (POST /api/fleet/apply)")
    sara_brief = {
        "headline": headline,
        "summary": rationale,
        "recommended_action": recommended_action,
        "recommended_action_label": recommended_action_label,
        "queue_strategy": queue_strategy,
        "eta_hours": projected_eta_hours,
        "basalt_slots": {
            "active": active_basalt_pups,
            "cap": basalt_cap,
            "available": max(0, basalt_cap - active_basalt_pups),
            "builders_active": active_basalt_builders,
            "builders_cap": max_basalt_builders,
            "reviewers_active": active_basalt_reviewers,
            "reviewers_cap": max_basalt_reviewers,
            "builder_spillover_policy": builder_spillover_policy,
        },
        "reviewer_routing": reviewer_routing_summary,
        "spillover": {
            "enabled": allow_spill,
            "model": spillover_model,
            "usd": round(float(projected_cost_usd), 4),
        },
        "reset_window_safe": _reset_window_safe(pass2),
        "has_policy_changes": has_policy_changes,
        "changed_keys": changed_keys,
        "requires_human_confirmation": True,
        "quote_id": quote_id,
        "quote_hash": quote_hash,
        "markdown": "\n".join(md_lines),
    }

    dispatch_metrics = [
        {"label": "Work size", "value": work_size},
        {"label": "Beads", "value": str(bead_count)},
        {"label": "Est. Pups", "value": str(est_pups)},
        {"label": "Recommended action", "value": recommended_action},
        {"label": "ETA", "value": eta_txt},
        {"label": "Spillover cost", "value": f"~${projected_cost_usd:.4f}"},
        {"label": "Quota delta", "value": f"+{projected_quota_delta_pct:.2f}%"},
        {"label": "Basalt slots", "value": f"{active_basalt_pups}/{basalt_cap} ({active_basalt_builders}/{max_basalt_builders}B · {active_basalt_reviewers}/{max_basalt_reviewers}R)"},
        {"label": "Reviewer tiering", "value": f"routine: local-basalt/helium ($0) · deep (P0/sec): glm-pro 12t (~${glm_pro_review_cost:.2f})"},
    ]
    if has_policy_changes:
        dispatch_metrics.append({"label": "Policy changes", "value": ", ".join(changed_keys)})
    dispatch_card = {
        "title": headline,
        "badge": recommended_action,
        "action_label": recommended_action_label,
        "read_only": True,
        "metrics": dispatch_metrics,
        "warnings": [str(w.get("message") or "") for w in warnings if w.get("message")],
        "apply_hint": "Explicit Human/CEO confirmation required via POST /api/fleet/apply",
    }

    return {
        "ok": True,
        "read_only": True,
        "schema_version": FLEET_QUOTE_SCHEMA_VERSION,
        "quote_id": quote_id,
        "quote_hash": quote_hash,
        "policy_fingerprint": policy_fingerprint,
        "ttl_seconds": ttl_seconds,
        "expires_at": expires_at,
        "actor_scope": scope,
        "proposed_policy_patch": proposed_clean_patch,
        "generated_at": _utc_now_iso(now),
        "work_size": work_size,
        "bead_count": bead_count,
        "est_pups": est_pups,
        "target_project": target_project,
        "pack_id": pack_id,
        "priority": priority,
        "recommended_action": recommended_action,
        "recommended_action_label": recommended_action_label,
        "queue_strategy": queue_strategy,
        "days_to_reset": days_to_reset,
        "rationale": rationale,
        "projected_eta_hours": projected_eta_hours,
        "projected_cost_usd": round(float(projected_cost_usd), 4),
        "projected_quota_delta_pct": round(float(projected_quota_delta_pct), 2),
        "dispatch_cost_estimate": dispatch_cost_estimate,
        "worker_split": worker_split,
        "before_vs_after": before_vs_after,
        "warnings": warnings,
        "guardrails": guardrails_obj,
        "sara_brief": sara_brief,
        "dispatch_card": dispatch_card,
        "guardrails_triggered": guardrails,
        "snapshot_summary": {
            "active_total": active_total,
            "active_betas": active_betas,
            "active_basalt_pups": active_basalt_pups,
            "basalt_slot_cap": basalt_cap,
            "basalt_slots_available": max(0, basalt_cap - active_basalt_pups),
            "low_spend_active": low_spend_active,
            "active_pack_id": pace.get("active_pack_id"),
            "pace_status": active_pace_status or None,
            "days_to_reset": days_to_reset,
            "generated_at": _utc_now_iso(now),
        },
    }


# --- human-confirmed fleet apply (wp-4yc.4, Tier-3) --------------------------------------

def apply_fleet_policy(
    request: dict[str, Any],
    *,
    policy_path: pathlib.Path | str | None = None,
    audit_path: pathlib.Path | str | None = None,
    actor: str = "human",
    actor_scope: str = "human",
    now_epoch: float | None = None,
    demo_mode: bool = False,
    demo_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a validated policy patch with an immutable audit trail. Tier-3.

    Pure orchestration: the only side effects are one atomic policy write plus
    one appended JSONL audit line (``demo_mode`` keeps everything in memory with
    zero disk writes). Raises :class:`FleetApplyError` on structured failures.
    """
    if not isinstance(request, dict):
        raise FleetApplyError(400, "invalid_request", "apply request must be a dict")

    dry_run = request.get("dry_run", False)
    if dry_run is not None and not isinstance(dry_run, bool):
        raise FleetApplyError(400, "invalid_request", "dry_run must be a boolean")
    dry_run = bool(dry_run)

    confirm = request.get("confirm", False)
    if confirm is not None and not isinstance(confirm, bool):
        raise FleetApplyError(400, "invalid_request", "confirm must be a boolean")
    confirm = bool(confirm)

    raw_patch = request.get("patch")
    if raw_patch is None:
        raw_patch = request.get("proposed_policy_patch")
    if not isinstance(raw_patch, dict):
        raise FleetApplyError(400, "invalid_request", "patch must be a dict")

    # Accept the read alias, mapping it onto the canonical persisted key.
    patch_for_val: dict[str, Any] = {}
    for key, value in raw_patch.items():
        k = str(key)
        if k == _BASALT_CAP_ALIAS:
            if "basalt_pup_cap" in raw_patch and raw_patch["basalt_pup_cap"] != value:
                raise FleetApplyError(
                    400, "invalid_policy_patch",
                    f"{_BASALT_CAP_ALIAS} and basalt_pup_cap disagree; provide one of them",
                )
            patch_for_val["basalt_pup_cap"] = value
        else:
            patch_for_val[k] = value

    # Merge a top-level control flag into the patch copy for validation only.
    allow_unsafe_flag = patch_for_val.get("allow_unsafe_basalt_cap")
    if "allow_unsafe_basalt_cap" in request and "allow_unsafe_basalt_cap" not in patch_for_val:
        top_flag = request.get("allow_unsafe_basalt_cap")
        if not isinstance(top_flag, bool):
            raise FleetApplyError(400, "invalid_request", "allow_unsafe_basalt_cap must be a boolean")
        patch_for_val["allow_unsafe_basalt_cap"] = top_flag
    if allow_unsafe_flag is not None and not isinstance(allow_unsafe_flag, bool):
        raise FleetApplyError(400, "invalid_request", "allow_unsafe_basalt_cap must be a boolean")

    try:
        clean_patch, guardrail_warnings = validate_policy_patch(patch_for_val)
    except ValueError as exc:
        msg = str(exc)
        if "allow_unsafe_basalt_cap" in msg or "thrash" in msg.lower():
            raise FleetApplyError(400, "unsafe_basalt_cap_requires_ack", msg) from exc
        raise FleetApplyError(400, "invalid_policy_patch", msg) from exc

    quote_hash = str(request.get("quote_hash") or request.get("expected_quote_hash") or "").strip()
    quote_id = str(request.get("quote_id") or "").strip() or None
    reason = str(request.get("reason") or "").strip()[:500]

    if not dry_run and confirm is not True:
        raise FleetApplyError(
            400,
            "confirmation_required",
            "Explicit human confirmation (confirm: true) is required to apply fleet policy changes",
        )
    if not dry_run and not quote_hash:
        raise FleetApplyError(
            400,
            "quote_hash_required",
            "A matching quote_hash from /api/fleet/quote is required to apply fleet policy changes",
        )

    now = time.time() if now_epoch is None else float(now_epoch)
    target_policy = pathlib.Path(policy_path) if policy_path else default_fleet_policy_path()
    target_audit = pathlib.Path(audit_path) if audit_path else default_fleet_audit_path()

    with _POLICY_LOCK:
        if demo_mode and demo_state is not None:
            if demo_state.get("policy") is None:
                demo_state["policy"] = get_fleet_policy(target_policy)
            current = normalize_policy(demo_state.get("policy"))
        else:
            current = get_fleet_policy(target_policy)

        fp_before = compute_policy_fingerprint(current)
        expected_exact_hash = compute_policy_quote_hash(current, clean_patch)

        if quote_hash and quote_hash != expected_exact_hash:
            raise FleetApplyError(
                409,
                "stale_quote_hash",
                "Quote hash does not match current fleet policy or proposed patch; "
                "regenerate quote before applying.",
                details={
                    "expected_quote_hash": expected_exact_hash,
                    "received_quote_hash": quote_hash,
                    "policy_fingerprint": fp_before,
                },
            )

        after = normalize_policy({**current, **clean_patch})
        changed_keys = sorted(k for k in after if current.get(k) != after.get(k))
        diff = {k: {"before": current.get(k), "after": after.get(k)} for k in changed_keys}

        if dry_run:
            return {
                "ok": True,
                "applied": False,
                "dry_run": True,
                "demo_mode": bool(demo_mode),
                "before": current,
                "after": after,
                "changed_keys": changed_keys,
                "diff": diff,
                "guardrail_warnings": guardrail_warnings,
                "warnings": guardrail_warnings,
                "policy": current,
                "quote_hash": expected_exact_hash,
                "policy_fingerprint": fp_before,
            }

        fp_after = compute_policy_fingerprint(after)
        audit_entry = {
            "audit_id": f"fa_{uuid.uuid4().hex[:12]}",
            "timestamp": _utc_now_iso(now),
            "actor": str(actor or "human"),
            "actor_scope": str(actor_scope or "human"),
            "quote_id": quote_id,
            "quote_hash": quote_hash,
            "policy_fingerprint_before": fp_before,
            "policy_fingerprint_after": fp_after,
            "before": current,
            "after": after,
            "changed_keys": changed_keys,
            "diff": diff,
            "warnings": guardrail_warnings,
            "allow_unsafe_basalt_cap": bool(allow_unsafe_flag is True),
            "reason": reason,
            "demo_mode": bool(demo_mode),
        }

        if demo_mode:
            if demo_state is not None:
                demo_state["policy"] = after
                audit_list = demo_state.get("audit")
                if not isinstance(audit_list, list):
                    audit_list = []
                    demo_state["audit"] = audit_list
                audit_list.append(audit_entry)
            return {
                "ok": True,
                "applied": True,
                "dry_run": False,
                "demo_mode": True,
                "policy": after,
                "defaults": _fresh_default_policy(),
                "audit_entry": audit_entry,
                "diff": diff,
                "before": current,
                "after": after,
                "changed_keys": changed_keys,
                "guardrail_warnings": guardrail_warnings,
                "warnings": guardrail_warnings,
            }

        prior_exists = target_policy.exists()
        prior_raw = target_policy.read_bytes() if prior_exists else None
        if not _atomic_write_json(target_policy, after):
            raise RuntimeError(f"could not write fleet policy to {target_policy}")
        try:
            append_fleet_audit_entry(audit_entry, target_audit)
        except OSError as exc:
            # Roll back so no policy mutation stands without an audit trail.
            try:
                if prior_exists and prior_raw is not None:
                    tmp_rb = target_policy.with_name(
                        f".{target_policy.name}.rb.{os.getpid()}.{threading.get_ident()}"
                    )
                    tmp_rb.write_bytes(prior_raw)
                    os.replace(tmp_rb, target_policy)
                else:
                    target_policy.unlink(missing_ok=True)
            except OSError as rb_exc:
                raise RuntimeError(
                    f"could not append fleet audit entry to {target_audit} ({exc}); "
                    f"rollback of {target_policy} also failed ({rb_exc}) — "
                    "policy may have changed without an audit entry"
                ) from exc
            raise RuntimeError(f"could not append fleet audit entry to {target_audit}: {exc}") from exc
        return {
            "ok": True,
            "applied": True,
            "dry_run": False,
            "demo_mode": False,
            "policy": after,
            "defaults": _fresh_default_policy(),
            "audit_entry": audit_entry,
            "diff": diff,
            "before": current,
            "after": after,
            "changed_keys": changed_keys,
            "guardrail_warnings": guardrail_warnings,
            "warnings": guardrail_warnings,
        }


# --- service wrapper (mirrors JanitorService) ----------------------------------------------

class FleetPlannerService:
    """Read-only fleet planner over injected WolfeDen adapters (janitor style).

    Every adapter is optional; a missing or failing adapter degrades the
    corresponding section to defaults instead of raising.
    """

    def __init__(
        self,
        *,
        policy_path: Any = None,
        audit_path: Any = None,
        adapters: dict[str, Any] | None = None,
    ):
        self._policy_path_override = pathlib.Path(policy_path) if policy_path else None
        self._audit_path_override = pathlib.Path(audit_path) if audit_path else None
        self._adapters: dict[str, Any] = dict(adapters) if isinstance(adapters, dict) else {}
        self._lock = threading.RLock()
        # Demo Mode keeps an in-memory policy + audit trail; zero disk writes.
        self._demo_state: dict[str, Any] = {"policy": None, "audit": []}
        # Singleflight SWR cache for get_snapshot (wp-fat.6: fresh=15s, stale=120s).
        self._snapshot_swr = _swr_cache.SingleflightSWRCache(
            fresh_ttl_s=DEFAULT_SNAPSHOT_FRESH_TTL_S,
            stale_ttl_s=DEFAULT_SNAPSHOT_STALE_TTL_S,
            max_entries=32,
            name="fleet-snapshot",
        )

    def invalidate_snapshot_cache(self) -> None:
        """Drop cached fleet snapshots and fence any in-flight SWR refresh."""
        self._snapshot_swr.invalidate()

    def _policy_file_sig(self) -> tuple[str, int, int]:
        p = self._policy_path()
        try:
            st = os.stat(p)
            return (str(p), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (str(p), 0, 0)

    def _policy_path(self) -> pathlib.Path:
        return self._policy_path_override or default_fleet_policy_path()

    def _audit_path(self) -> pathlib.Path:
        return self._audit_path_override or default_fleet_audit_path()

    def _adapter(self, name: str) -> Callable[..., Any] | None:
        fn = self._adapters.get(name)
        return fn if callable(fn) else None

    def _safe_call(self, fn: Callable[..., Any] | None, default: Any, *args: Any, **kwargs: Any) -> Any:
        if fn is None:
            return default
        try:
            return fn(*args, **kwargs)
        except Exception:
            return default

    def _sessions(self) -> list[dict[str, Any]]:
        out = self._safe_call(self._adapter("list_sessions"), [])
        if isinstance(out, (list, tuple)):
            return [s for s in out if isinstance(s, dict)]
        return []

    def _spend_guard(self) -> dict[str, Any]:
        out = self._safe_call(self._adapter("get_spend_guard"), {})
        return out if isinstance(out, dict) else {}

    def _now_epoch(self) -> float:
        val = self._safe_call(self._adapter("now_fn"), None)
        if val is None:
            return time.time()
        return _coerce_float(val, time.time())

    def _basalt_online(self) -> bool:
        val = self._safe_call(self._adapter("is_basalt_online"), True)
        if val is None:
            return True
        return bool(val)

    def _policy(self, *, demo_mode: bool = False) -> dict[str, Any]:
        if demo_mode and self._demo_state.get("policy") is not None:
            return normalize_policy(self._demo_state.get("policy"))
        return get_fleet_policy(self._policy_path())

    def _engine_status(self) -> dict[str, Any]:
        val = self._safe_call(self._adapter("get_engine_mode"), None)
        if isinstance(val, dict):
            return val
        if isinstance(val, str) and val.strip():
            return {"mode": val.strip().lower()}
        return {"mode": "quality"}

    def get_policy(self, *, demo_mode: bool = False) -> dict[str, Any]:
        return {
            "ok": True,
            "policy": self._policy(demo_mode=demo_mode),
            "defaults": _fresh_default_policy(),
            "guardrails": {
                "safe_basalt_pup_cap": SAFE_BASALT_PUP_CAP,
                "safe_basalt_builders_cap": SAFE_BASALT_BUILDERS_CAP,
                "safe_basalt_reviewers_cap": SAFE_BASALT_REVIEWERS_CAP,
                "safe_vllm_pup_cap": SAFE_VLLM_PUP_CAP,
                "safe_vllm_builders_cap": SAFE_VLLM_BUILDERS_CAP,
                "safe_vllm_reviewers_cap": SAFE_VLLM_REVIEWERS_CAP,
                "vllm_max_num_seqs": VLLM_MAX_NUM_SEQS,
                "vllm_context_guardrail_tokens": VLLM_CONTEXT_GUARDRAIL_TOKENS,
                "default_max_total_active_agents": DEFAULT_MAX_TOTAL_ACTIVE_AGENTS,
                "max_unsafe_basalt_pup_cap": MAX_UNSAFE_BASALT_PUP_CAP,
                "default_spillover_chain": list(DEFAULT_SPILLOVER_CHAIN),
                "reviewer_routing_priors": REVIEWER_ROUTING_PRIORS,
            },
        }

    def update_policy(self, patch: Any) -> dict[str, Any]:
        with self._lock:
            res = update_fleet_policy(patch, self._policy_path())
            self.invalidate_snapshot_cache()
            return res

    def get_pace(
        self, *, current_betas_override: int | None = None, demo_mode: bool = False
    ) -> dict[str, Any]:
        return compute_fleet_pace(
            spend_guard=self._spend_guard(),
            sessions=self._sessions(),
            policy=self._policy(demo_mode=demo_mode),
            now_epoch=self._now_epoch(),
            current_betas_override=current_betas_override,
        )

    def get_eta_context(self, *, demo_mode: bool = False) -> dict[str, Any]:
        return compute_fleet_eta_context(
            sessions=self._sessions(),
            spend_guard=self._spend_guard(),
            basalt_online=self._basalt_online(),
            policy=self._policy(demo_mode=demo_mode),
            now_epoch=self._now_epoch(),
        )

    def _compute_snapshot(self, *, project_id: str | None = None, demo_mode: bool = False) -> dict[str, Any]:
        state = self._safe_call(self._adapter("load_projects_state"), {})
        state = state if isinstance(state, dict) else {}
        projects = state.get("projects") if isinstance(state.get("projects"), list) else []
        beads_by_project: dict[str, Any] = {}
        list_beads = self._adapter("list_beads_for_project")
        want_proj = str(project_id or "").strip().lower()
        if list_beads is not None:
            for proj in projects:
                if not isinstance(proj, dict):
                    continue
                if want_proj and want_proj not in (
                    str(proj.get("id") or "").strip().lower(),
                    str(proj.get("slug") or "").strip().lower(),
                ):
                    continue
                cwd = str(proj.get("cwd") or proj.get("root_cwd") or "").strip()
                if not cwd:
                    continue
                beads = self._safe_call(list_beads, None, cwd)
                if not isinstance(beads, (list, tuple)):
                    beads = None
                key = str(proj.get("id") or "").strip() or cwd
                beads_by_project[key] = beads
                beads_by_project[cwd] = beads
        eng_status = self._engine_status()
        return build_fleet_snapshot(
            sessions=self._sessions(),
            spend_guard=self._spend_guard(),
            projects=state,
            beads_by_project=beads_by_project or None,
            basalt_online=self._basalt_online(),
            policy=self._policy(demo_mode=demo_mode),
            project_id=project_id,
            now_epoch=self._now_epoch(),
            engine_mode=eng_status.get("mode"),
            engine_status=eng_status,
        )

    def get_snapshot(
        self,
        *,
        project_id: str | None = None,
        demo_mode: bool = False,
        force: bool = False,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        if not use_cache or self._adapter("now_fn") is not None:
            return self._compute_snapshot(project_id=project_id, demo_mode=demo_mode)
        sessions_sig = self._safe_call(self._adapter("sessions_sig"), None)
        demo_sig = id(self._demo_state.get("policy")) if demo_mode else 0
        eng_st = self._engine_status()
        eng_mode_sig = (
            str(eng_st.get("mode") or "quality"),
            str(eng_st.get("autostart_status") or ""),
            str(eng_st.get("autostart_error_code") or ""),
        )
        cache_key = (
            str(project_id or "").strip().lower(),
            bool(demo_mode),
            self._policy_file_sig(),
            sessions_sig,
            demo_sig,
            eng_mode_sig,
        )
        return self._snapshot_swr.get_or_compute(
            cache_key,
            lambda: self._compute_snapshot(project_id=project_id, demo_mode=demo_mode),
            force=bool(force),
        )

    def simulate(self, scenario: dict[str, Any] | None = None, *, demo_mode: bool = False) -> dict[str, Any]:
        proj_id = None
        if isinstance(scenario, dict) and isinstance(scenario.get("project_id"), str):
            proj_id = scenario.get("project_id").strip() or None
        snapshot = self.get_snapshot(project_id=proj_id, demo_mode=demo_mode)
        pace_snap = snapshot.get("pace")
        return simulate_fleet_scenario(
            scenario,
            snapshot=snapshot,
            pace=pace_snap if isinstance(pace_snap, dict) else None,
            policy=self._policy(demo_mode=demo_mode),
            now_epoch=self._now_epoch(),
        )

    def quote(
        self,
        request: dict[str, Any] | None = None,
        *,
        actor_scope: str | None = None,
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        proj_id = None
        if isinstance(request, dict) and isinstance(request.get("target_project"), str):
            proj_id = request.get("target_project").strip() or None
        snapshot = self.get_snapshot(project_id=proj_id, demo_mode=demo_mode)
        pace_snap = snapshot.get("pace")
        return build_fleet_quote(
            request,
            snapshot=snapshot,
            pace=pace_snap if isinstance(pace_snap, dict) else None,
            policy=self._policy(demo_mode=demo_mode),
            now_epoch=self._now_epoch(),
            actor_scope=actor_scope,
        )

    def apply(
        self,
        request: Any,
        *,
        actor: str = "human",
        actor_scope: str = "human",
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        """Tier-3 human-confirmed fleet apply (delegates to :func:`apply_fleet_policy`)."""
        with self._lock:
            res = apply_fleet_policy(
                request,
                policy_path=self._policy_path(),
                audit_path=self._audit_path(),
                actor=actor,
                actor_scope=actor_scope,
                demo_mode=demo_mode,
                demo_state=self._demo_state if demo_mode else None,
            )
            if isinstance(res, dict) and res.get("applied"):
                self.invalidate_snapshot_cache()
            return res

    def get_audit(self, *, limit: int = 20, demo_mode: bool = False) -> dict[str, Any]:
        """Read-only fleet apply audit trail (Demo Mode reads the in-memory log)."""
        if demo_mode:
            entries = list(self._demo_state.get("audit") or [])
        else:
            entries = read_fleet_audit_entries(limit=limit, path=self._audit_path())
        if limit > 0:
            entries = entries[:limit]
        return {
            "ok": True,
            "entries": entries,
            "count": len(entries),
            "demo_mode": bool(demo_mode),
        }


__all__ = [
    "DEFAULT_FLEET_POLICY_PATH",
    "default_fleet_policy_path",
    "FLEET_QUOTE_SCHEMA_VERSION",
    "DEFAULT_QUOTE_TTL_SECONDS",
    "DEFAULT_FLEET_AUDIT_PATH",
    "default_fleet_audit_path",
    "SAFE_BASALT_PUP_CAP",
    "SAFE_BASALT_BUILDERS_CAP",
    "SAFE_BASALT_REVIEWERS_CAP",
    "DEFAULT_MAX_TOTAL_ACTIVE_AGENTS",
    "MAX_UNSAFE_BASALT_PUP_CAP",
    "MAX_WHAT_IF_BETAS",
    "DEFAULT_SPILLOVER_CHAIN",
    "ALLOWED_SPILLOVER_MODELS",
    "ALLOWED_BUILDER_SPILLOVER_POLICIES",
    "DEFAULT_FLEET_POLICY",
    "WORK_SIZE_DEFAULTS",
    "MODEL_COST_USD_PER_PUP_TASK",
    "REVIEWER_ROUTING_PRIORS",
    "DEFAULT_SPILLOVER_COST_USD",
    "DEFAULT_AVG_HOURS_PER_BEAD",
    "DEFAULT_BETA_BURN_PCT_PER_DAY",
    "validate_policy_patch",
    "normalize_policy",
    "normalize_rented_node_policy",
    "get_fleet_policy",
    "update_fleet_policy",
    "compute_policy_fingerprint",
    "compute_policy_quote_hash",
    "FleetApplyError",
    "append_fleet_audit_entry",
    "read_fleet_audit_entries",
    "compute_worker_split",
    "compute_worker_split_multi_node",
    "compute_fleet_pace",
    "normalize_what_if_betas",
    "compute_fleet_eta_context",
    "build_fleet_snapshot",
    "simulate_fleet_scenario",
    "build_fleet_quote",
    "apply_fleet_policy",
    "FleetPlannerService",
]
