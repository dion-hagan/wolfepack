"""Onboarding dependency readiness diagnostic API and persisted skip confirmations (wp-gwn.4).

Stdlib only; mirrors ``onboarding.py`` (no ``server`` import; ``srv`` passed lazily).

Endpoints (wired into ``server.py`` on merge — zero route literals here):
    GET   /api/onboarding/dependencies       -> live diagnostic status + summary (no-store)
    POST  /api/onboarding/dependencies/skip  -> persist or clear an acknowledged skip (auth required)
    PATCH /api/onboarding/dependencies/skip  -> same as POST
"""

from __future__ import annotations

import copy
import os
import shutil
from typing import Callable

import onboarding as _onboarding
import projects as _projects

__all__ = [
    "DEPS_SCHEMA",
    "DEPENDENCY_CATALOG",
    "ConsequenceAckRequiredError",
    "UnknownDependencyError",
    "probe_dependencies",
    "record_dependency_skip",
    "clear_dependency_skip",
    "handle_get_onboarding_deps",
    "handle_post_onboarding_deps",
]

DEPS_SCHEMA = "wolfeden-onboarding-deps.v1"
_BODY_MAX_BYTES = 16_384
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
_LOCAL_GPU_ENV_KEYS = (
    "BASALT_URL",
    "VLLM_URL",
    "VLLM_BASE_URL",
    "OLLAMA_HOST",
    "MLX_URL",
    "LOCAL_LLM_URL",
)


class UnknownDependencyError(ValueError):
    """Raised when a dependency id is not present in ``DEPENDENCY_CATALOG``."""


class ConsequenceAckRequiredError(ValueError):
    """Raised when attempting to skip a dependency without explicit acknowledgment."""


DEPENDENCY_CATALOG: tuple[dict, ...] = (
    {
        "id": "git",
        "name": "Git",
        "required": True,
        "probes": ("git",),
        "description": "Version control and isolated agent worktrees so parallel tasks never collide.",
        "install_guidance": "Install Git from https://git-scm.com/downloads (macOS: brew install git, Windows: winget install Git.Git, Linux: sudo apt install git).",
        "skip_consequence": "Skipping Git means version control, isolated agent worktrees, and branch reviews will not work until installed.",
    },
    {
        "id": "python",
        "name": "Python 3.11+",
        "required": True,
        "probes": ("python3", "python"),
        "description": "Runtime for the WolfeDen server, local lifecycle hooks, and repository tooling.",
        "install_guidance": "Install Python 3.11+ from https://www.python.org/downloads/ (macOS: brew install python@3.12, Windows: winget install Python.Python.3.12, Linux: sudo apt install python3).",
        "skip_consequence": "Skipping Python 3.11+ means the WolfeDen server, hooks, and helper scripts will not work until installed.",
    },
    {
        "id": "bd",
        "name": "Beads CLI (bd)",
        "required": False,
        "probes": ("bd",),
        "description": "Git-native task DAG and initiative board used to track, link, and close multi-step work.",
        "install_guidance": "Install the Beads CLI (`bd`) from your WolfePack toolchain setup or verify `bd` is on your PATH.",
        "skip_consequence": "Skipping Beads CLI (bd) means the git-native task DAG, dependency tracking, and initiative board will not work until installed.",
    },
    {
        "id": "claude",
        "name": "Claude Code CLI",
        "required": False,
        "probes": ("claude",),
        "description": "Frontier Claude agent provider for planning, orchestration, and complex coding tasks.",
        "install_guidance": "Install Claude Code CLI (npm install -g @anthropic-ai/claude-code) and sign in with `claude`.",
        "skip_consequence": "Skipping Claude Code CLI means frontier Claude agents and Claude-backed tasks will not work until installed.",
    },
    {
        "id": "agy",
        "name": "Antigravity CLI (agy)",
        "required": False,
        "probes": ("agy",),
        "description": "Gemini, Neon, and Helium agent provider for native Antigravity orchestration and fast workers.",
        "install_guidance": "Install the Antigravity CLI (`agy`) and complete sign-in so `agy` is available on your PATH.",
        "skip_consequence": "Skipping Antigravity CLI (agy) means Gemini, Neon, and Helium agent runs will not work until installed.",
    },
    {
        "id": "codex",
        "name": "Codex CLI",
        "required": False,
        "probes": ("codex",),
        "description": "OpenAI GPT and Codex agent provider for coding, review, and fallback execution.",
        "install_guidance": "Install Codex CLI (npm install -g @openai/codex) and sign in with `codex`.",
        "skip_consequence": "Skipping Codex CLI means OpenAI GPT and Codex agent runs will not work until installed.",
    },
    {
        "id": "local_gpu",
        "name": "Local GPU / Inference Engine",
        "required": False,
        "probes": ("basalt", "llama-server", "vllm", "ollama", "mlx_lm.server"),
        "description": "Local inference engine (Basalt, vLLM, Ollama, or MLX) for free local workers and reviews.",
        "install_guidance": "Install a local inference server such as Ollama (https://ollama.com), vLLM, Basalt, or MLX, or configure BASALT_URL / OLLAMA_HOST / VLLM_BASE_URL.",
        "skip_consequence": "Skipping Local GPU / Inference Engine means free local worker models (Basalt, vLLM, Ollama, or MLX) will not work until installed.",
    },
    {
        "id": "docker",
        "name": "Docker",
        "required": False,
        "probes": ("docker",),
        "description": "Optional container runtime for isolated local stacks, databases, and sandboxed services.",
        "install_guidance": "Install Docker Desktop from https://www.docker.com/products/docker-desktop/ or Docker Engine on Linux.",
        "skip_consequence": "Skipping Docker means optional isolated container stacks and sandboxed local services will not work until installed.",
    },
)

_CATALOG_BY_ID: dict[str, dict] = {entry["id"]: entry for entry in DEPENDENCY_CATALOG}


def _is_deps_get_path(parts: list) -> bool:
    return list(parts) == ["api", "onboarding", "dependencies"]


def _is_deps_skip_path(parts: list) -> bool:
    return list(parts) == ["api", "onboarding", "dependencies", "skip"]


def _redact_detected_path(raw_path: str | None) -> str | None:
    """Return only the executable basename so local home/user paths never leak."""
    if not raw_path:
        return None
    normalized = str(raw_path).strip().replace("\\", "/").rstrip("/")
    if not normalized:
        return None
    base = normalized.rsplit("/", 1)[-1]
    return base or None


def _detect_spec(spec: dict, which_fn: Callable[[str], str | None], env_map: dict) -> str | None:
    for candidate in spec.get("probes") or ():
        found = which_fn(candidate)
        if found:
            return _redact_detected_path(found)
    if spec.get("id") == "local_gpu":
        for env_key in _LOCAL_GPU_ENV_KEYS:
            val = str(env_map.get(env_key) or "").strip()
            if val:
                return f"env:{env_key}"
    return None


def _load_state_record(state_path=None) -> tuple[dict, bool]:
    """Read onboarding state JSON if present; returns ``(record, existed)``."""
    target = _onboarding._resolve_onboarding_path(state_path=state_path)
    existing = _onboarding._read_json_file(target)
    if existing is None:
        return {}, False
    return copy.deepcopy(existing), True


def _get_skipped_map(record: dict) -> dict[str, dict]:
    raw = record.get("skipped_dependencies")
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, dict] = {}
    for dep_id, meta in raw.items():
        if dep_id not in _CATALOG_BY_ID or not isinstance(meta, dict):
            continue
        cleaned[dep_id] = {
            "skipped_at": str(meta.get("skipped_at") or "").strip(),
            "consequence": str(meta.get("consequence") or _CATALOG_BY_ID[dep_id]["skip_consequence"]),
        }
    return cleaned


def _build_dependency_row(spec: dict, detected_path: str | None, skip_meta: dict | None) -> dict:
    if detected_path is not None:
        status = "installed"
        skipped_at = None
    elif skip_meta is not None:
        status = "skipped"
        skipped_at = skip_meta.get("skipped_at") or None
    else:
        status = "missing"
        skipped_at = None
    return {
        "id": spec["id"],
        "name": spec["name"],
        "required": bool(spec["required"]),
        "description": spec["description"],
        "status": status,
        "detected_path": detected_path,
        "install_guidance": spec["install_guidance"],
        "skip_consequence": spec["skip_consequence"],
        "skipped_at": skipped_at,
    }


def _require_spec(dep_id: str) -> dict:
    norm_id = str(dep_id or "").strip()
    spec = _CATALOG_BY_ID.get(norm_id)
    if spec is None:
        raise UnknownDependencyError(f"unknown dependency: {norm_id!r}")
    return spec


def probe_dependencies(*, which_fn=None, env=None, state_path=None) -> dict:
    """Inspect all catalog dependencies and merge persisted skip confirmations."""
    probe = which_fn if callable(which_fn) else shutil.which
    env_map = env if env is not None else os.environ
    with _onboarding._ONBOARDING_LOCK:
        record, _ = _load_state_record(state_path=state_path)
    skipped_map = _get_skipped_map(record)

    rows: list[dict] = []
    counts = {"installed": 0, "missing": 0, "skipped": 0}
    for spec in DEPENDENCY_CATALOG:
        detected = _detect_spec(spec, probe, env_map)
        row = _build_dependency_row(spec, detected, skipped_map.get(spec["id"]))
        counts[row["status"]] += 1
        rows.append(row)

    return {
        "ok": True,
        "schema": DEPS_SCHEMA,
        "dependencies": rows,
        "summary": {
            "installed": counts["installed"],
            "missing": counts["missing"],
            "skipped": counts["skipped"],
            "total": len(rows),
        },
    }


def record_dependency_skip(
    dep_id: str,
    *,
    acknowledged_consequence: bool = False,
    state_path=None,
) -> dict:
    """Persist an explicitly acknowledged dependency skip into ``onboarding-state.json``."""
    spec = _require_spec(dep_id)
    if acknowledged_consequence is not True:
        raise ConsequenceAckRequiredError(
            f"Must acknowledge skip consequence for '{spec['id']}' before skipping: "
            f"{spec['skip_consequence']}"
        )

    now = _onboarding._now_iso()
    target = _onboarding._resolve_onboarding_path(state_path=state_path)
    with _onboarding._ONBOARDING_LOCK:
        record, _ = _load_state_record(state_path=target)
        skipped_map = _get_skipped_map(record)
        skipped_map[spec["id"]] = {
            "skipped_at": now,
            "consequence": spec["skip_consequence"],
        }
        record["skipped_dependencies"] = skipped_map
        record["updated_at"] = now
        _projects._atomic_write_json(target, record)

    row = _build_dependency_row(spec, None, skipped_map[spec["id"]])
    return {
        "ok": True,
        "dependency": row,
        "skipped_dependencies": copy.deepcopy(skipped_map),
    }


def clear_dependency_skip(dep_id: str, *, state_path=None) -> dict:
    """Remove a previously persisted skip confirmation for ``dep_id``."""
    spec = _require_spec(dep_id)
    now = _onboarding._now_iso()
    target = _onboarding._resolve_onboarding_path(state_path=state_path)
    with _onboarding._ONBOARDING_LOCK:
        record, existed = _load_state_record(state_path=target)
        skipped_map = _get_skipped_map(record)
        skipped_map.pop(spec["id"], None)
        if existed:
            record["skipped_dependencies"] = skipped_map
            record["updated_at"] = now
            _projects._atomic_write_json(target, record)

    row = _build_dependency_row(spec, None, None)
    return {
        "ok": True,
        "dependency": row,
        "skipped_dependencies": copy.deepcopy(skipped_map),
    }


def handle_get_onboarding_deps(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Handle ``GET /api/onboarding/dependencies`` with ``Cache-Control: no-store``."""
    if not _is_deps_get_path(parts):
        return False
    try:
        payload = probe_dependencies()
    except (OSError, ValueError) as exc:
        handler._json(
            500,
            {"ok": False, "error": str(exc), "code": "onboarding_deps_probe_failed"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True
    handler._json(200, payload, extra_headers=_NO_STORE_HEADERS)
    return True


def handle_post_onboarding_deps(handler, path: str, parts: list, *, srv=None) -> bool:
    """Handle ``POST``/``PATCH /api/onboarding/dependencies/skip`` (authenticated callers only)."""
    if not _is_deps_skip_path(parts):
        return False
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(
            403,
            {
                "ok": False,
                "error": "Dependency skip state is read-only in demo mode",
                "code": "demo_mode",
            },
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True

    try:
        body = handler._read_json_body(max_bytes=_BODY_MAX_BYTES)
    except (ValueError, UnicodeDecodeError):
        handler._json(
            400,
            {"ok": False, "error": "invalid JSON body", "code": "invalid_body"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True
    if not isinstance(body, dict):
        handler._json(
            400,
            {"ok": False, "error": "JSON body must be an object", "code": "invalid_body"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    dep_id = body.get("dependency_id")
    if not isinstance(dep_id, str) or not dep_id.strip():
        handler._json(
            400,
            {"ok": False, "error": "dependency_id is required", "code": "invalid_body"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    try:
        if body.get("clear") is True:
            result = clear_dependency_skip(dep_id)
        else:
            ack = body.get("acknowledged_consequence") is True
            result = record_dependency_skip(dep_id, acknowledged_consequence=ack)
    except UnknownDependencyError as exc:
        handler._json(
            400,
            {"ok": False, "error": str(exc), "code": "unknown_dependency"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True
    except ConsequenceAckRequiredError as exc:
        handler._json(
            400,
            {"ok": False, "error": str(exc), "code": "consequence_ack_required"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True
    except (OSError, ValueError) as exc:
        handler._json(
            500,
            {"ok": False, "error": str(exc), "code": "onboarding_deps_save_failed"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    handler._json(200, result, extra_headers=_NO_STORE_HEADERS)
    return True
