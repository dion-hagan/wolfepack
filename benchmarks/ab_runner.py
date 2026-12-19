"""WolfePack multi-model A/B harness lift runner (eval layer 1, deliverable 4).

Runs one pinned task list twice per model - once through the full WolfePack
harness (the ``wolfepack`` arm) and once through a bare-CLI baseline (the
``bare`` arm) - and reports the lift: pass-rate delta, token ratio, cost ratio
and duration ratio per model, plus an aggregate summary across models.

Suites
------
``coder-eval``
    The YAML task suite in ``benchmarks/coder_eval/tasks``. Tasks are
    materialized into throwaway workspaces; the ``wolfepack`` arm runs them
    through ``howl run`` (with WolfePack standing rules and skill manifests
    staged into the sandbox) and the ``bare`` arm through the raw ``claude``
    CLI. Both arms are graded with the identical checks from
    ``scripts/benchmark.py``.
``tb21``
    The curated Terminal-Bench 2.1 subset (``subsets.tb21`` of
    ``benchmarks/frontier_harness/pinned-subset.yaml``) via Harbor. The
    ``wolfepack`` arm uses ``HowlHarborAgent``; the ``bare`` arm uses
    Harbor's built-in ``claude-code`` agent with no WolfePack prompt.
``frontier-harness``
    The pinned top-level subset of ``pinned-subset.yaml`` via Harbor, with the
    same two arms.

Standing Rule #7 (isolation)
----------------------------
Every execution happens inside throwaway sandboxes: ``CLAUDE_HOME``,
``WOLFE_DIR``, ``RUNS_DIR`` and the ``WOLFEPACK_*`` state directories point
inside a temp dir, every ``WOLFEDEN_*`` variable is stripped, and the live
state trio (``~/.claude/wolfeden-projects.json``, ``~/.wolfepack/projects``,
``~/.claude/wolfeden.json``) is SHA-256 fingerprinted before and after the
run. Any mutation is reported in ``live_mutations`` and fails the summary.

Result schema (``run_ab_comparison`` return value)
--------------------------------------------------
The runner returns one dict with the keys ``suite``, ``models``, ``dry_run``,
``generated_at`` (UTC ISO-8601), ``repo_root``, ``dataset`` (Harbor suites
only, else None), ``task_count``, ``tasks`` (the shared task descriptors,
identical across models and arms), ``pairs`` (one entry per model),
``summary`` (the ``compute_summary`` shape), ``live_mutations`` and
``problems`` (a non-empty list forces ``summary.passed`` False).

Each pair holds ``model``, ``model_spec``, ``is_local``, ``tasks`` (per-task
entries), ``wolfepack`` and ``bare`` (the ``aggregate_arm_metrics`` shapes)
and ``lift`` (the ``compute_lift`` shape). A per-task entry carries the
identity keys ``id``, ``suite``, ``category`` and ``weight`` plus, in dry
runs, ``validation_errors``, ``planned_wolfepack_command``,
``planned_bare_command`` and zeroed ``wolfepack`` / ``bare`` result stubs;
in live runs it carries the executed ``wolfepack`` / ``bare`` result dicts
(``passed``, ``score``, ``turns``, ``input_tokens``, ``cache_read_tokens``,
``output_tokens``, ``cost_usd``, ``duration_s``, ``error``).

CLI
---
::

    python benchmarks/ab_runner.py --suite coder-eval --models local-basalt,antigravity-pro [--limit 2] [--dry-run] [--json]

Exits 0 when ``summary.passed`` is true, 1 otherwise. Stdlib only;
Python 3.11+.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

__version__ = "0.1.0"

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

SUPPORTED_SUITES = ("coder-eval", "tb21", "frontier-harness")
ARM_WOLFE = "wolfepack"
ARM_BARE = "bare"
ARMS = (ARM_WOLFE, ARM_BARE)

# Standing Rule #7: the live state a benchmark run must never mutate.
DEFAULT_LIVE_STATE_WATCH_PATHS = (
    "~/.claude/wolfeden-projects.json",
    "~/.wolfepack/projects",
    "~/.claude/wolfeden.json",
)

DEFAULT_PERMISSION_MODE = "acceptEdits"
DEFAULT_TIMEOUT_S = 300        # per coder-eval task, mirrors the howl adapter
HARBOR_TIMEOUT_S = 3600        # one harbor run covers the whole subset
HARBOR_PASS_THRESHOLD = 0.8    # mirrors scripts/benchmark.py DEFAULT_PASS_THRESHOLD

SANDBOX_PREFIX = "wolfepack-ab-"
WORKSPACE_PREFIX = "wolfepack-ab-ws-"
HARBOR_PREFIX = "wolfepack-ab-harbor-"

AGENT_IMPORT_PATH_FALLBACK = (
    "benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent"
)
STANDING_RULES_NAME = "wolfepack-standing-rules.md"

# Route prefixes ``resolve_model_spec`` synthesizes a spec from. Matching is
# case-insensitive on the prefix; the original spelling is preserved.
_ROUTE_PREFIXES = (
    ("openrouter/", "openrouter", False, None, None),
    ("basalt/", "basalt", True, "http://127.0.0.1:8085",
     "http://host.docker.internal:8085"),
    ("vllm/", "vllm", True, "http://127.0.0.1:8100", None),
    ("anthropic/", "anthropic", False, None, None),
)

# The model matrix: how each alias reaches the model through howl, through
# the bare ``claude`` CLI, and through Harbor's agents. ``is_local`` models
# are served on this machine and cost nothing per token, so the runner forces
# their aggregate ``cost_usd`` to 0.0 (mirrors the howl adapter convention).
MODEL_SPECS: dict[str, dict[str, Any]] = {
    "local-basalt": {
        "howl_model": "local-basalt",
        "resolved_route": "basalt/qwen4-35b-a3b",
        "provider": "basalt",
        "is_local": True,
        "bare_cli": "claude",
        "bare_model": "qwen4-35b-a3b",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "basalt/qwen4-35b-a3b",
        "default_base_url": "http://127.0.0.1:8085",
        "docker_base_url": "http://host.docker.internal:8085",
    },
    "local-vllm": {
        "howl_model": "local-vllm",
        "resolved_route": "vLLM/qwen4-35b-a3b",
        "provider": "vllm",
        "is_local": True,
        "bare_cli": "claude",
        "bare_model": "qwen4-35b-a3b",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "vLLM/qwen4-35b-a3b",
        "default_base_url": "http://127.0.0.1:8100",
    },
    "antigravity-pro": {
        "howl_model": "antigravity-pro",
        "resolved_route": "OpenRouter/google/gemini-4-neon",
        "provider": "openrouter",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "OpenRouter/google/gemini-4-neon",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "OpenRouter/google/gemini-4-neon",
    },
    "antigravity-flash": {
        "howl_model": "antigravity-flash",
        "resolved_route": "OpenRouter/google/gemini-4-argon",
        "provider": "openrouter",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "OpenRouter/google/gemini-4-argon",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "OpenRouter/google/gemini-4-argon",
    },
    "antigravity-flash-lite": {
        "howl_model": "antigravity-flash-lite",
        "resolved_route": "OpenRouter/google/gemini-4-hydrogen",
        "provider": "openrouter",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "OpenRouter/google/gemini-4-hydrogen",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "OpenRouter/google/gemini-4-hydrogen",
    },
    "deepseek": {
        "howl_model": "deepseek",
        "resolved_route": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
        "provider": "openrouter",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
    },
    "glm": {
        "howl_model": "glm",
        "resolved_route": "OpenRouter/z-ai/glm-5.3-flash[1m]",
        "provider": "openrouter",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "OpenRouter/z-ai/glm-5.3-flash[1m]",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "OpenRouter/z-ai/glm-5.3-flash[1m]",
    },
    "glm-pro": {
        "howl_model": "glm-pro",
        "resolved_route": "OpenRouter/z-ai/glm-5.4",
        "provider": "openrouter",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "OpenRouter/z-ai/glm-5.4",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "OpenRouter/z-ai/glm-5.4",
    },
    "claude-sonnet": {
        "howl_model": "claude-sonnet",
        "resolved_route": "anthropic/claude-sonnet-4-6",
        "provider": "anthropic",
        "is_local": False,
        "bare_cli": "claude",
        "bare_model": "claude-sonnet-4-6",
        "harbor_bare_agent": "claude-code",
        "harbor_model": "anthropic/claude-sonnet-4-6",
    },
}

# ---------------------------------------------------------------------------
# Lazy module loading (benchmarks/* and scripts/* are not importable packages)
# ---------------------------------------------------------------------------

# ``benchmarks/coder_eval/howl_adapter.py``, ``benchmarks/frontier_harness/
# howl_harbor_agent.py`` and ``scripts/benchmark.py`` are plain scripts, not
# packages on ``sys.path``. They are loaded by file path exactly the way
# ``scripts/benchmark.py`` loads its own adapters, so this module works under
# ``python benchmarks/ab_runner.py``, ``python -m benchmarks.ab_runner`` and
# ``importlib`` file-path loading alike. Lookups prefer the ``repo_root``
# being benchmarked and fall back to this checkout, so a test fixture root
# with its own task data still gets the real harness modules.

_MODULE_CACHE: dict[tuple[str, str], Any] = {}


def _load_module(name: str, relpath: str, repo_root: pathlib.Path) -> Any:
    """Import one repo script by file path, cached per (name, repo_root)."""
    cache_key = (name, str(repo_root))
    cached = _MODULE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    candidates: list[pathlib.Path] = []
    primary = pathlib.Path(repo_root) / relpath
    if primary.is_file():
        candidates.append(primary)
    fallback = REPO_ROOT / relpath
    if fallback.is_file() and fallback != primary:
        candidates.append(fallback)
    if not candidates:
        raise RuntimeError(
            f"harness module not found: {relpath} (looked under {repo_root} "
            f"and {REPO_ROOT})"
        )
    spec = importlib.util.spec_from_file_location(name, str(candidates[0]))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module spec from {candidates[0]}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _MODULE_CACHE[cache_key] = module
    return module


def _benchmark_module(repo_root: pathlib.Path) -> Any:
    """``scripts/benchmark.py``: task loading, validation and grading."""
    return _load_module("wolfepack_ab_benchmark", "scripts/benchmark.py", repo_root)


def _adapter_module(repo_root: pathlib.Path) -> Any:
    """``benchmarks/coder_eval/howl_adapter.py``: the howl task runner."""
    return _load_module(
        "wolfepack_ab_howl_adapter", "benchmarks/coder_eval/howl_adapter.py", repo_root
    )


def _harbor_module(repo_root: pathlib.Path) -> Any:
    """``benchmarks/frontier_harness/howl_harbor_agent.py``: Harbor wiring."""
    return _load_module(
        "wolfepack_ab_harbor_agent",
        "benchmarks/frontier_harness/howl_harbor_agent.py",
        repo_root,
    )


# ---------------------------------------------------------------------------
# Small numeric helpers (never raise; benchmark garbage must not crash a run)
# ---------------------------------------------------------------------------

def _num(value: Any, default: float = 0.0) -> float:
    """Coerce ``value`` to a finite float, else ``default``."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return default
    if not math.isfinite(number):
        return default
    return number


def _as_int(value: Any) -> int:
    """Coerce ``value`` to an int (mirrors the howl adapter's helper)."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else 0
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _median(values: Sequence[float]) -> float:
    """Plain median: middle value, or the mean of the two middle values."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _pick_any(keys: Sequence[str], *sources: Mapping[str, Any]) -> Any:
    """First non-None value for any of ``keys`` across ``sources`` (in order)."""
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in keys:
            value = source.get(key)
            if value is not None:
                return value
    return None


def _cmd_prefix(cmd: str | Sequence[str] | None) -> list[str]:
    if cmd is None:
        return []
    if isinstance(cmd, str):
        return [cmd]
    return [str(part) for part in cmd]


# ---------------------------------------------------------------------------
# Model matrix resolution
# ---------------------------------------------------------------------------

def resolve_model_spec(model: str) -> dict[str, Any]:
    """Resolve one model name to its spec: a fresh copy for a known alias.

    Custom routes (``OpenRouter/...``, ``basalt/...``, ``vLLM/...``,
    ``anthropic/...``, case-insensitive) synthesize a spec with the same
    keys: the route passes through verbatim as the howl model, the bare CLI
    model and the Harbor model, and local providers (basalt, vLLM) carry
    their default endpoint URLs. Blank names and names that are neither a
    known alias nor a recognized route raise ``ValueError`` - a typo must
    fail loudly here, not as forty failed benchmark tasks later.
    """
    name = "" if model is None else str(model).strip()
    if not name:
        raise ValueError(
            "model name must be a non-empty string; known aliases: "
            + ", ".join(sorted(MODEL_SPECS))
        )
    known = MODEL_SPECS.get(name)
    if known is not None:
        return dict(known)
    lowered = name.lower()
    for prefix, provider, is_local, base_url, docker_url in _ROUTE_PREFIXES:
        if not lowered.startswith(prefix):
            continue
        spec: dict[str, Any] = {
            "howl_model": name,
            "resolved_route": name,
            "provider": provider,
            "is_local": is_local,
            "bare_cli": "claude",
            "bare_model": name,
            "harbor_bare_agent": "claude-code",
            "harbor_model": name,
        }
        if base_url:
            spec["default_base_url"] = base_url
        if docker_url:
            spec["docker_base_url"] = docker_url
        return spec
    raise ValueError(
        f"unknown model '{name}': not a known alias "
        f"({', '.join(sorted(MODEL_SPECS))}) and not a recognized route "
        "(OpenRouter/..., basalt/..., vLLM/..., anthropic/...)"
    )

# ---------------------------------------------------------------------------
# Standing Rule #7: sandboxed environment per arm
# ---------------------------------------------------------------------------

def build_ab_sandbox_env(
    sandbox_root: pathlib.Path | str,
    *,
    arm: str,
    model_spec: Mapping[str, Any],
    repo_root: pathlib.Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the environment for one A/B arm execution, all state sandboxed.

    Creates throwaway ``.claude``, ``.wolfepack/projects``, ``.wolfepack/
    memory`` and ``runs`` directories under ``sandbox_root`` and points every
    state variable at them (mirrors ``howl_adapter.build_isolated_env``).
    Every ``WOLFEDEN_*`` variable is stripped so benchmark traffic can never
    post sidebar previews, wake parent sessions or hit live APIs.

    ``arm == "wolfepack"`` additionally writes the WolfePack repo markers
    howl's repo-root discovery looks for and stages the standing rules
    (``templates/antigravity-plugin-AGENTS.md``, falling back to the repo
    ``CLAUDE.md``) into ``<sandbox>/.claude/rules/`` and the skill manifests
    (``skills/<name>/SKILL.md``) into ``<sandbox>/.claude/skills/`` - both
    best-effort from ``repo_root``.

    ``arm == "bare"`` stages no skills and no rules (a clean baseline) and
    sets ``WOLFEPACK_DISABLE_SKILLS=1``. For the local basalt route it wires
    the bare ``claude`` CLI at the local server: ``ANTHROPIC_BASE_URL`` from
    ``WOLFEPACK_BASALT_URL`` / ``BASALT_URL`` / the spec's default,
    ``ANTHROPIC_API_KEY=basalt-local`` and ``ANTHROPIC_MODEL`` at the bare
    model name.
    """
    arm_name = str(arm or "").strip()
    if arm_name not in ARMS:
        raise ValueError(f"arm must be one of {', '.join(ARMS)}; got '{arm}'")
    root = pathlib.Path(sandbox_root)
    claude_home = root / ".claude"
    wolfepack_dir = root / ".wolfepack"
    runs_dir = root / "runs"

    env: dict[str, str] = dict(base_env) if base_env is not None else dict(os.environ)

    env["CLAUDE_HOME"] = str(claude_home)
    env["WOLFE_DIR"] = str(wolfepack_dir)
    env["RUNS_DIR"] = str(runs_dir)
    env["WOLFEPACK_RUNS_DIR"] = str(runs_dir)
    env["WOLFEPACK_PROJECTS_DIR"] = str(wolfepack_dir / "projects")
    env["WOLFEPACK_MEMORY_DIR"] = str(wolfepack_dir / "memory")
    env["WOLFEPACK_BENCHMARK_MODE"] = "1"
    # Standing Rule #7: strip every WOLFEDEN_* variable, whatever its name.
    for key in [name for name in env if name.startswith("WOLFEDEN_")]:
        env.pop(key, None)
    # Pin howl's repo-root discovery at the sandbox so run logs never land in
    # a live checkout (mirrors the coder-eval and harbor adapters).
    env["WOLFE_PACK_REPO"] = str(root)

    for directory in (
        claude_home,
        wolfepack_dir / "projects",
        wolfepack_dir / "memory",
        runs_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    if arm_name == ARM_WOLFE:
        _write_repo_markers(root)
        _stage_wolfepack_assets(root, repo_root or REPO_ROOT)
    else:
        env["WOLFEPACK_DISABLE_SKILLS"] = "1"
        if str(model_spec.get("provider") or "") == "basalt":
            base_url = (
                env.get("WOLFEPACK_BASALT_URL")
                or env.get("BASALT_URL")
                or str(model_spec.get("default_base_url") or "")
            )
            if base_url:
                env["ANTHROPIC_BASE_URL"] = base_url
            env["ANTHROPIC_API_KEY"] = "basalt-local"
            bare_model = str(model_spec.get("bare_model") or "")
            if bare_model:
                env["ANTHROPIC_MODEL"] = bare_model
    return env


def _write_repo_markers(root: pathlib.Path) -> None:
    """Create the stub files howl's ``isWolfePackRoot`` check looks for."""
    claude_md = root / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text(
            "# Benchmark sandbox stub\n\n"
            "Created by benchmarks/ab_runner.py so `howl run`\n"
            "resolves its run-log directory inside the throwaway sandbox.\n",
            encoding="utf-8",
            newline="\n",
        )
    marker_dir = root / "packages" / "wolfeden"
    marker_dir.mkdir(parents=True, exist_ok=True)
    server_stub = marker_dir / "server.py"
    if not server_stub.exists():
        server_stub.write_text(
            "# Benchmark sandbox stub: see CLAUDE.md in the sandbox root.\n",
            encoding="utf-8",
            newline="\n",
        )


def _stage_wolfepack_assets(root: pathlib.Path, repo_root: pathlib.Path) -> None:
    """Best-effort staging of standing rules + skill manifests into the sandbox.

    Mirrors the Harbor container staging plan (rules under a ``rules``
    directory, skills as ``skills/<name>/SKILL.md`` manifests) but for the
    local sandbox: ``<root>/.claude/rules/wolfepack-standing-rules.md`` and
    ``<root>/.claude/skills/<name>/SKILL.md``. A missing piece is skipped;
    staging never raises.
    """
    rules_dir = root / ".claude" / "rules"
    skills_dir = root / ".claude" / "skills"
    rules_source = pathlib.Path(repo_root) / "templates" / "antigravity-plugin-AGENTS.md"
    if not rules_source.is_file():
        fallback = pathlib.Path(repo_root) / "CLAUDE.md"
        if fallback.is_file():
            rules_source = fallback
    if rules_source.is_file():
        try:
            rules_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(rules_source, rules_dir / STANDING_RULES_NAME)
        except OSError:
            pass
    skills_source = pathlib.Path(repo_root) / "skills"
    if skills_source.is_dir():
        for child in sorted(skills_source.iterdir(), key=lambda item: item.name):
            manifest = child / "SKILL.md"
            if not child.is_dir() or not manifest.is_file():
                continue
            try:
                target_dir = skills_dir / child.name
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(manifest, target_dir / "SKILL.md")
            except OSError:
                continue


# ---------------------------------------------------------------------------
# Bare baseline command construction
# ---------------------------------------------------------------------------

def build_bare_command(
    prompt: str,
    *,
    model_spec: Mapping[str, Any],
    bare_cmd: str | Sequence[str] | None = None,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    max_turns: int | None = None,
) -> list[str]:
    """Build the bare ``claude`` argv for the A/B baseline arm.

    The baseline must run *without* session persistence and *without*
    WolfePack skills or slash commands, so the flags are fixed:
    ``--no-session-persistence``, ``--print``, ``--output-format json``,
    ``--permission-mode``, ``--disable-slash-commands`` and ``--model`` at
    the spec's bare model. ``--max-turns`` is appended only when given; the
    prompt is the final positional argument.
    """
    prefix = _cmd_prefix(bare_cmd)
    if not prefix:
        prefix = [str(model_spec.get("bare_cli") or "claude")]
    cmd = [
        *prefix,
        "--no-session-persistence",
        "--print",
        "--output-format",
        "json",
        "--permission-mode",
        str(permission_mode),
        "--disable-slash-commands",
        "--model",
        str(model_spec.get("bare_model") or ""),
    ]
    if max_turns is not None:
        cmd.extend(["--max-turns", str(max_turns)])
    cmd.append(str(prompt or ""))
    return cmd


# ---------------------------------------------------------------------------
# Standing Rule #7: live-state snapshots and diffs
# ---------------------------------------------------------------------------
# Self-contained mirrors of the ``scripts/benchmark.py`` helpers with the
# identical snapshot schema, so the two tools interoperate and the isolation
# check never depends on another module loading.

def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_watch_path(raw: str, home: pathlib.Path) -> pathlib.Path:
    """Resolve one watched path (``~/...`` or relative) against ``home``."""
    text = str(raw)
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    path = pathlib.Path(text)
    if not path.is_absolute():
        path = home / path
    return path


def _snapshot_one(path: pathlib.Path) -> dict[str, Any]:
    """Fingerprint one watched path: file hash, directory listing, or absent."""
    try:
        if path.is_file():
            stat = path.stat()
            return {
                "exists": True,
                "type": "file",
                "sha256": _sha256_file(path),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        if path.is_dir():
            files: dict[str, Any] = {}
            for child in sorted(path.rglob("*")):
                if not child.is_file():
                    continue
                try:
                    stat = child.stat()
                    files[str(child.relative_to(path))] = {
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "sha256": _sha256_file(child),
                    }
                except OSError:
                    continue
            return {"exists": True, "type": "dir", "files": files}
    except OSError:
        pass
    return {"exists": False}


def snapshot_live_state(
    home_dir: pathlib.Path | str | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Fingerprint every live-state path an A/B run must never mutate.

    ``home_dir`` overrides ``Path.home()`` (tests point it at a sandbox).
    ``watch_paths`` defaults to the Standing Rule #7 trio; each entry may be
    ``~/...``, relative (resolved against the home dir) or absolute. Missing
    paths snapshot as ``{"exists": False}`` - absence is a valid baseline.
    """
    home = pathlib.Path(home_dir) if home_dir else pathlib.Path.home()
    paths = watch_paths if watch_paths is not None else DEFAULT_LIVE_STATE_WATCH_PATHS
    snapshot: dict[str, Any] = {}
    for raw in paths:
        resolved = _resolve_watch_path(str(raw), home)
        snapshot[str(resolved)] = _snapshot_one(resolved)
    return snapshot


def diff_live_state(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Human-readable list of created / deleted / mutated paths.

    An empty list means the run left live state pure. Content (SHA-256) is
    the mutation signal; mtime alone is recorded for forensics only.
    """
    mutations: list[str] = []
    for key in sorted(set(before or {}) | set(after or {})):
        old = (before or {}).get(key) or {"exists": False}
        new = (after or {}).get(key) or {"exists": False}
        old_exists = bool(old.get("exists"))
        new_exists = bool(new.get("exists"))
        if not old_exists and new_exists:
            mutations.append(f"created: {key}")
            continue
        if old_exists and not new_exists:
            mutations.append(f"deleted: {key}")
            continue
        if not old_exists:
            continue
        if old.get("type") != new.get("type"):
            mutations.append(
                f"mutated: {key} (type {old.get('type')} -> {new.get('type')})"
            )
        elif old.get("type") == "file":
            if old.get("sha256") != new.get("sha256"):
                mutations.append(f"mutated: {key} (sha256 changed)")
        elif old.get("type") == "dir":
            old_files = old.get("files") or {}
            new_files = new.get("files") or {}
            added = sorted(set(new_files) - set(old_files))
            removed = sorted(set(old_files) - set(new_files))
            changed = sorted(
                name
                for name in set(old_files) & set(new_files)
                if (old_files[name] or {}).get("sha256")
                != (new_files[name] or {}).get("sha256")
            )
            if added or removed or changed:
                detail = []
                if added:
                    detail.append(f"+{len(added)}")
                if removed:
                    detail.append(f"-{len(removed)}")
                if changed:
                    detail.append(f"~{len(changed)}")
                mutations.append(
                    f"mutated: {key} (directory files {', '.join(detail)})"
                )
    return mutations

# ---------------------------------------------------------------------------
# Pure aggregation and lift math (no I/O, no processes; fully unit-testable)
# ---------------------------------------------------------------------------

def safe_ratio(numerator: float, denominator: float) -> float:
    """Divide without ever raising or emitting JSON-invalid values.

    A zero (or non-positive, non-finite) denominator returns ``1.0`` - the
    same zero-baseline convention ``scripts/benchmark.py`` uses - which also
    yields 1.0 when both arms of a local model cost $0.00. Otherwise the
    ratio rounds to 4 decimals.
    """
    denom = _num(denominator)
    if denom <= 0:
        return 1.0
    numer = _num(numerator)
    return round(numer / denom, 4)


def aggregate_arm_metrics(
    tasks: Sequence[Mapping[str, Any]],
    *,
    is_local: bool = False,
) -> dict[str, Any]:
    """Aggregate one arm's per-task results into the arm metrics block.

    ``pass_rate`` and ``weighted_score`` mirror ``build_summary`` in
    ``scripts/benchmark.py`` (weights default to 0 when absent, so a
    weightless task set scores 0.0 rather than crashing). ``cache_hit_rate``
    sums ``cache_read_tokens`` (also accepting ``cache_tokens`` /
    ``n_cache_tokens``): the share of input tokens served from cache, or -
    when cache reads exceed the reported input tokens (the Anthropic
    non-cached + cache-read split) - the cache share of in + cache. Local
    models force ``cost_usd`` to 0.0: they are served on this machine.
    """
    entries = [task for task in (tasks or []) if isinstance(task, Mapping)]
    total = len(entries)
    passed = sum(1 for task in entries if task.get("passed"))
    pass_rate = round(passed / total, 4) if total else 0.0

    weight_sum = 0.0
    weighted_sum = 0.0
    for task in entries:
        weight = _num(task.get("weight"), 0.0)
        weight_sum += weight
        weighted_sum += weight * _num(task.get("score"))
    weighted_score = round(weighted_sum / weight_sum, 4) if weight_sum > 0 else 0.0

    tokens_in = sum(_as_int(task.get("input_tokens")) for task in entries)
    tokens_out = sum(_as_int(task.get("output_tokens")) for task in entries)

    cache_read = 0
    for task in entries:
        for key in ("cache_read_tokens", "cache_tokens", "n_cache_tokens"):
            if task.get(key) is not None:
                cache_read += _as_int(task.get(key))
                break
    if cache_read == 0:
        cache_hit_rate = 0.0
    elif tokens_in > 0 and cache_read <= tokens_in:
        cache_hit_rate = cache_read / tokens_in
    else:
        cache_hit_rate = cache_read / (tokens_in + cache_read)
    cache_hit_rate = min(1.0, max(0.0, round(cache_hit_rate, 4)))

    cost_usd = 0.0 if is_local else round(
        sum(_num(task.get("cost_usd")) for task in entries), 6
    )
    durations = [_num(task.get("duration_s")) for task in entries]
    median_duration = round(_median(durations), 3) if durations else 0.0

    return {
        "pass_rate": pass_rate,
        "weighted_score": weighted_score,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cache_hit_rate": cache_hit_rate,
        "cost_usd": cost_usd,
        "median_duration_s": median_duration,
        "tasks": [dict(task) for task in entries],
    }


def compute_lift(
    wolfepack: Mapping[str, Any], bare: Mapping[str, Any]
) -> dict[str, float]:
    """Per-model lift: pass-rate delta plus token / cost / duration ratios.

    Ratios are wolfepack-over-bare, so a value below 1.0 means the
    WolfePack arm spent less; the pass-rate delta is wolfepack minus bare,
    so a value at or above 0.0 means no regression.
    """
    wp = wolfepack if isinstance(wolfepack, Mapping) else {}
    br = bare if isinstance(bare, Mapping) else {}
    wp_total = _as_int(wp.get("tokens_in")) + _as_int(wp.get("tokens_out"))
    bare_total = _as_int(br.get("tokens_in")) + _as_int(br.get("tokens_out"))
    return {
        "pass_rate_delta": round(_num(wp.get("pass_rate")) - _num(br.get("pass_rate")), 4),
        "token_ratio": safe_ratio(wp_total, bare_total),
        "cost_ratio": safe_ratio(_num(wp.get("cost_usd")), _num(br.get("cost_usd"))),
        "duration_ratio": safe_ratio(
            _num(wp.get("median_duration_s")), _num(br.get("median_duration_s"))
        ),
    }


def _pairs_valid(pairs: Sequence[Mapping[str, Any]]) -> bool:
    """True when every pair has both arm metrics and no task failed validation.

    Used by ``compute_summary`` in dry-run mode: a dry run passes only when
    the plan itself is clean, since no task actually executed.
    """
    for pair in pairs:
        if not isinstance(pair, Mapping):
            return False
        for arm in (ARM_WOLFE, ARM_BARE):
            metrics = pair.get(arm)
            if not isinstance(metrics, Mapping):
                return False
        for task in pair.get("tasks") or []:
            if not isinstance(task, Mapping):
                return False
            if task.get("validation_errors"):
                return False
    return True


def compute_summary(
    pairs: Sequence[Mapping[str, Any]],
    *,
    live_mutations: Sequence[str] = (),
    dry_run: bool = False,
) -> dict[str, Any]:
    """Aggregate the per-model pairs into the run summary.

    ``passed`` is False when the run mutated live state or produced no
    pairs; in dry-run mode it is True only when every pair validated
    cleanly; otherwise the gate is ``pass_rate_lift >= 0.0`` - the WolfePack
    harness must not regress pass rate against the bare baseline.
    """
    entries = [pair for pair in (pairs or []) if isinstance(pair, Mapping)]
    wolfepack_rates = [
        _num((pair.get("wolfepack") or {}).get("pass_rate"))
        if isinstance(pair.get("wolfepack"), Mapping)
        else 0.0
        for pair in entries
    ]
    bare_rates = [
        _num((pair.get("bare") or {}).get("pass_rate"))
        if isinstance(pair.get("bare"), Mapping)
        else 0.0
        for pair in entries
    ]

    def arm_total(pair: Mapping[str, Any], arm: str, key: str) -> float:
        metrics = pair.get(arm)
        if not isinstance(metrics, Mapping):
            return 0.0
        return _num(metrics.get(key))

    wolfepack_tokens = sum(
        arm_total(pair, ARM_WOLFE, "tokens_in") + arm_total(pair, ARM_WOLFE, "tokens_out")
        for pair in entries
    )
    bare_tokens = sum(
        arm_total(pair, ARM_BARE, "tokens_in") + arm_total(pair, ARM_BARE, "tokens_out")
        for pair in entries
    )
    wolfepack_cost = sum(arm_total(pair, ARM_WOLFE, "cost_usd") for pair in entries)
    bare_cost = sum(arm_total(pair, ARM_BARE, "cost_usd") for pair in entries)

    wolfepack_pass_rate = round(
        sum(wolfepack_rates) / len(wolfepack_rates), 4
    ) if wolfepack_rates else 0.0
    bare_pass_rate = round(sum(bare_rates) / len(bare_rates), 4) if bare_rates else 0.0
    pass_rate_lift = round(wolfepack_pass_rate - bare_pass_rate, 4)

    mutations = list(live_mutations or [])
    if mutations or not entries:
        passed = False
    elif dry_run:
        passed = _pairs_valid(entries)
    else:
        passed = pass_rate_lift >= 0.0

    return {
        "wolfepack_pass_rate": wolfepack_pass_rate,
        "bare_pass_rate": bare_pass_rate,
        "pass_rate_lift": pass_rate_lift,
        "token_ratio": safe_ratio(wolfepack_tokens, bare_tokens),
        "cost_ratio": safe_ratio(wolfepack_cost, bare_cost),
        "passed": passed,
    }

# ---------------------------------------------------------------------------
# Suite task loading (identical task list for every model and both arms)
# ---------------------------------------------------------------------------

def _load_suite_tasks(
    suite: str,
    repo_root: pathlib.Path,
    limit: int | None,
    problems: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Load the suite's tasks, their descriptors and the Harbor dataset name.

    Never raises: every failure becomes a ``problems`` entry so a dry run
    reports what is wrong instead of crashing. Returns ``(tasks,
    descriptors, dataset)`` where ``tasks`` is the sliced task list handed to
    the executors (and to ``arm_runner``), ``descriptors`` the normalized
    per-task report entries and ``dataset`` the Harbor dataset (None for
    coder-eval).
    """
    if suite == "coder-eval":
        return _load_coder_eval_tasks(repo_root, limit, problems)
    return _load_subset_tasks(suite, repo_root, limit, problems)


def _load_coder_eval_tasks(
    repo_root: pathlib.Path, limit: int | None, problems: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], None]:
    tasks_dir = repo_root / "benchmarks" / "coder_eval" / "tasks"
    bench = None
    try:
        bench = _benchmark_module(repo_root)
    except Exception as exc:  # noqa: BLE001 - reported as a validation problem
        problems.append(f"coder-eval: benchmark module unavailable: {exc}")
    all_tasks: list[dict[str, Any]] = []
    if bench is not None:
        if not tasks_dir.is_dir():
            problems.append(f"coder-eval: tasks directory not found: {tasks_dir}")
        else:
            try:
                loaded = bench.load_tasks(tasks_dir)
                all_tasks = [task for task in loaded if isinstance(task, dict)]
            except Exception as exc:  # noqa: BLE001
                problems.append(
                    f"coder-eval: task load failed: {type(exc).__name__}: {exc}"
                )
    tasks = all_tasks[:limit] if limit is not None else all_tasks
    validate = getattr(bench, "validate_task", None) if bench is not None else None
    descriptors: list[dict[str, Any]] = []
    for task in tasks:
        errors: list[str] = []
        if callable(validate):
            try:
                errors = [str(item) for item in (validate(task) or [])]
            except Exception:  # noqa: BLE001 - validation must never sink the run
                errors = []
        descriptors.append(
            {
                "id": str(task.get("id") or "unknown"),
                "title": str(task.get("title") or ""),
                "category": str(task.get("category") or ""),
                "weight": _num(task.get("weight"), 1.0),
                "validation_errors": errors,
            }
        )
    if not tasks:
        problems.append("coder-eval: no tasks selected")
    return tasks, descriptors, None


def _load_subset_tasks(
    suite: str,
    repo_root: pathlib.Path,
    limit: int | None,
    problems: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    subset = "tb21" if suite == "tb21" else "frontier-harness"
    pinned_path = repo_root / "benchmarks" / "frontier_harness" / "pinned-subset.yaml"
    harbor = None
    try:
        harbor = _harbor_module(repo_root)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"{suite}: harbor agent module unavailable: {exc}")
    metadata: dict[str, Any] = {"dataset": None, "default_limit": None, "tasks": []}
    if not pinned_path.is_file():
        problems.append(f"{suite}: pinned subset not found: {pinned_path}")
    elif harbor is not None:
        try:
            loaded = harbor.load_subset_metadata(pinned_path, subset=subset)
            if isinstance(loaded, dict):
                metadata = loaded
        except Exception as exc:  # noqa: BLE001
            problems.append(
                f"{suite}: pinned subset load failed: {type(exc).__name__}: {exc}"
            )
    default_dataset: str | None = None
    if harbor is not None:
        attr = "TB21_DATASET" if subset == "tb21" else "DEFAULT_DATASET"
        default_dataset = str(getattr(harbor, attr, "") or "") or None
    dataset_meta = metadata.get("dataset")
    dataset = (
        dataset_meta.strip()
        if isinstance(dataset_meta, str) and dataset_meta.strip()
        else None
    ) or default_dataset
    task_list = [
        task for task in (metadata.get("tasks") or []) if isinstance(task, dict)
    ]
    default_limit = metadata.get("default_limit")
    effective = limit
    if effective is None and isinstance(default_limit, int) and not isinstance(
        default_limit, bool
    ):
        effective = default_limit
    if effective is not None:
        task_list = task_list[:effective]
    descriptors = [
        {
            "id": str(task.get("id") or f"task-{index + 1}"),
            "category": str(task.get("category") or ""),
            "description": str(task.get("description") or ""),
            "weight": 1.0,
            "validation_errors": [],
        }
        for index, task in enumerate(task_list)
    ]
    if not task_list:
        problems.append(f"{suite}: no tasks selected from {pinned_path}")
    return task_list, descriptors, dataset


# ---------------------------------------------------------------------------
# Per-task result schema (shared by every executor and arm)
# ---------------------------------------------------------------------------

def _new_task_result(
    suite: str, arm: str, task: Mapping[str, Any]
) -> dict[str, Any]:
    """A zeroed per-task result: the schema every arm result must satisfy."""
    return {
        "id": str(task.get("id") or "unknown"),
        "suite": suite,
        "arm": arm,
        "category": str(task.get("category") or ""),
        "weight": _num(task.get("weight"), 1.0),
        "passed": False,
        "score": 0.0,
        "turns": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "duration_s": 0.0,
        "error": "",
    }


def _error_result(
    suite: str, arm: str, task_id: str, message: str
) -> dict[str, Any]:
    result = _new_task_result(suite, arm, {"id": task_id})
    result["error"] = message
    return result


# ---------------------------------------------------------------------------
# Live execution: coder-eval arm runners
# ---------------------------------------------------------------------------

def _run_coder_eval_arm(
    suite: str,
    arm: str,
    spec: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    repo_root: pathlib.Path,
    *,
    howl_cmd: str | Sequence[str],
    bare_cmd: str | Sequence[str] | None,
) -> list[dict[str, Any]]:
    """Run every coder-eval task through one arm; never raises per task."""
    results: list[dict[str, Any]] = []
    bench = None
    adapter = None
    setup_error = ""
    try:
        bench = _benchmark_module(repo_root)
        if arm == ARM_WOLFE:
            adapter = _adapter_module(repo_root)
    except Exception as exc:  # noqa: BLE001 - every task reports it below
        setup_error = f"harness module unavailable: {type(exc).__name__}: {exc}"
    run_checks = getattr(bench, "_run_checks", None) if bench is not None else None
    materialize = getattr(bench, "_materialize_files", None) if bench is not None else None
    run_setup = getattr(bench, "_run_setup_script", None) if bench is not None else None
    if bench is not None and not (
        callable(run_checks) and callable(materialize) and callable(run_setup)
    ):
        bench = None
        setup_error = "benchmark module is missing task grading helpers"
    default_timeout = DEFAULT_TIMEOUT_S
    effort = "max"
    if adapter is not None:
        default_timeout = (
            _as_int(getattr(adapter, "DEFAULT_TIMEOUT_S", None)) or DEFAULT_TIMEOUT_S
        )
        effort = str(getattr(adapter, "DEFAULT_EFFORT", "max"))
    threshold = (
        _num(getattr(bench, "DEFAULT_PASS_THRESHOLD", None), 0.8)
        if bench is not None
        else 0.8
    )

    for task in tasks:
        assert isinstance(task, Mapping)
        result = _new_task_result(suite, arm, task)
        workspace = pathlib.Path(tempfile.mkdtemp(prefix=WORKSPACE_PREFIX))
        sandbox = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        timeout_s = _as_int(task.get("timeout_s")) or default_timeout
        start = time.monotonic()
        try:
            if bench is None or setup_error:
                raise RuntimeError(setup_error or "benchmark module unavailable")
            materialize(workspace, task.get("files"))
            setup_script = task.get("setup_script")
            if setup_script:
                run_setup(workspace, str(setup_script))
            prompt = str(task.get("prompt") or "")
            if arm == ARM_WOLFE:
                if adapter is None:
                    raise RuntimeError("howl adapter unavailable")
                _execute_wolfepack_coder_task(
                    adapter, prompt, workspace, sandbox, spec, task,
                    timeout_s, effort, howl_cmd, repo_root, result,
                )
            else:
                _execute_bare_coder_task(
                    prompt, workspace, sandbox, spec, task, timeout_s,
                    bare_cmd, repo_root, result,
                )
            tokens_used = (
                _as_int(result.get("input_tokens")) + _as_int(result.get("output_tokens"))
            )
            score, passed, details = run_checks(
                workspace, task.get("checks"), tokens_used, threshold
            )
            result["score"] = score
            result["passed"] = bool(passed)
            failed = [
                str(item.get("name"))
                for item in details
                if isinstance(item, dict) and not item.get("passed")
            ]
            if failed and not result["error"]:
                result["error"] = "failed checks: " + ", ".join(failed)
        except FileNotFoundError as exc:
            result["error"] = (
                f"executable not found ({exc.filename or '?'}); "
                "install it or pass an explicit command path"
            )
        except subprocess.TimeoutExpired:
            result["error"] = f"task run timed out after {timeout_s}s"
        except Exception as exc:  # noqa: BLE001 - one task's crash must not sink the run
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            result["duration_s"] = round(time.monotonic() - start, 3)
            shutil.rmtree(str(workspace), ignore_errors=True)
            shutil.rmtree(str(sandbox), ignore_errors=True)
        results.append(result)
    return results


def _execute_wolfepack_coder_task(
    adapter: Any,
    prompt: str,
    workspace: pathlib.Path,
    sandbox: pathlib.Path,
    spec: Mapping[str, Any],
    task: Mapping[str, Any],
    timeout_s: int,
    effort: str,
    howl_cmd: str | Sequence[str],
    repo_root: pathlib.Path,
    result: dict[str, Any],
) -> None:
    """One task through ``howl run`` with rules + skills staged in the sandbox."""
    build_ab_sandbox_env(
        sandbox, arm=ARM_WOLFE, model_spec=spec, repo_root=repo_root
    )
    outcome = adapter.run_howl_task(
        prompt,
        workspace,
        model=str(spec.get("howl_model") or ""),
        effort=effort,
        permission_mode=DEFAULT_PERMISSION_MODE,
        max_turns=task.get("max_turns"),
        timeout_s=timeout_s,
        howl_cmd=howl_cmd,
        sandbox_root=sandbox,
    )
    if not isinstance(outcome, dict):
        raise RuntimeError(
            f"howl adapter returned {type(outcome).__name__}, expected a dict"
        )
    result["turns"] = _as_int(outcome.get("turns"))
    result["input_tokens"] = _as_int(outcome.get("input_tokens"))
    result["cache_read_tokens"] = _as_int(outcome.get("cache_read_tokens"))
    result["output_tokens"] = _as_int(outcome.get("output_tokens"))
    result["cost_usd"] = _num(outcome.get("cost_usd"))
    if outcome.get("error"):
        result["error"] = str(outcome["error"])
    elif outcome.get("exit_code") not in (0, None):
        result["error"] = f"howl run exited {outcome.get('exit_code')}"


def _execute_bare_coder_task(
    prompt: str,
    workspace: pathlib.Path,
    sandbox: pathlib.Path,
    spec: Mapping[str, Any],
    task: Mapping[str, Any],
    timeout_s: int,
    bare_cmd: str | Sequence[str] | None,
    repo_root: pathlib.Path,
    result: dict[str, Any],
) -> None:
    """One task through the raw bare CLI in the clean sandbox baseline."""
    env = build_ab_sandbox_env(
        sandbox, arm=ARM_BARE, model_spec=spec, repo_root=repo_root
    )
    max_turns = task.get("max_turns")
    if isinstance(max_turns, bool) or not isinstance(max_turns, int):
        max_turns = None
    cmd = build_bare_command(
        prompt,
        model_spec=spec,
        bare_cmd=bare_cmd,
        permission_mode=DEFAULT_PERMISSION_MODE,
        max_turns=max_turns,
    )
    proc = subprocess.run(
        cmd,
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        encoding="utf-8",
        errors="replace",
    )
    usage = _parse_bare_usage(proc.stdout or "")
    result["turns"] = _as_int(usage.get("turns"))
    result["input_tokens"] = _as_int(usage.get("input_tokens"))
    result["cache_read_tokens"] = _as_int(usage.get("cache_read_tokens"))
    result["output_tokens"] = _as_int(usage.get("output_tokens"))
    result["cost_usd"] = _num(usage.get("cost_usd"))
    if proc.returncode != 0:
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()
        result["error"] = f"bare run exited {proc.returncode}" + (
            f": {tail[-300:]}" if tail else ""
        )


def _parse_bare_usage(stdout: str) -> dict[str, Any]:
    """Extract usage from a bare CLI ``--output-format json`` result.

    The CLI prints one result object; usage may sit at its top level or
    nested under ``usage`` / ``usage.usage`` (the shapes the howl adapter
    also tolerates). Anything unparseable degrades to empty counters.
    """
    data: Any = None
    text = (stdout or "").strip()
    if text:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            for line in reversed(text.splitlines()):
                candidate = line.strip()
                if not candidate.startswith("{"):
                    continue
                try:
                    data = json.loads(candidate)
                    break
                except json.JSONDecodeError:
                    continue
    if not isinstance(data, dict):
        return {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    nested = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}

    def pick(*keys: str) -> Any:
        for source in (nested, usage, data):
            for key in keys:
                value = source.get(key)
                if value is not None:
                    return value
        return None

    return {
        "turns": pick("num_turns", "turns"),
        "input_tokens": pick("input_tokens"),
        "cache_read_tokens": pick("cache_read_input_tokens", "cache_read_tokens"),
        "output_tokens": pick("output_tokens"),
        "cost_usd": pick("total_cost_usd"),
        "resolved_model": pick("model"),
    }

# ---------------------------------------------------------------------------
# Live execution: Harbor suites (tb21 / frontier-harness)
# ---------------------------------------------------------------------------

def _harbor_extra_agent_env(
    arm: str, spec: Mapping[str, Any]
) -> dict[str, str] | None:
    """Extra ``--agent-env`` values Harbor needs for Dockerized bare local runs."""
    if arm == ARM_BARE and str(spec.get("provider") or "") == "basalt":
        docker_url = str(
            spec.get("docker_base_url") or "http://host.docker.internal:8085"
        )
        env = {
            "ANTHROPIC_BASE_URL": docker_url,
            "ANTHROPIC_API_KEY": "basalt-local",
        }
        bare_model = str(spec.get("bare_model") or "")
        if bare_model:
            env["ANTHROPIC_MODEL"] = bare_model
        return env
    return None


def _run_harbor_arm(
    suite: str,
    arm: str,
    spec: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    dataset: str | None,
    repo_root: pathlib.Path,
    *,
    harbor_bin: str = "harbor",
) -> list[dict[str, Any]]:
    """Run the whole sliced task list through one Harbor arm.

    One ``harbor run`` covers every task: the ``wolfepack`` arm uses the
    HowlHarborAgent import path (skills and standing rules staged by the
    agent itself), the ``bare`` arm uses Harbor's built-in ``claude-code``
    agent. Jobs land in a throwaway ``--jobs-dir`` that is harvested for
    per-task JSON and removed afterwards. A missing or failing Harbor never
    raises: every task gets a structured error result instead.
    """
    results = [
        _new_task_result(suite, arm, task)
        for task in tasks
        if isinstance(task, Mapping)
    ]
    if not results:
        return []
    task_ids = [str(result["id"]) for result in results]
    try:
        harbor = _harbor_module(repo_root)
    except Exception as exc:  # noqa: BLE001 - reported on every task below
        message = f"harbor agent module unavailable: {type(exc).__name__}: {exc}"
        for result in results:
            result["error"] = message
        return results
    if dataset is None:
        for result in results:
            result["error"] = (
                "harbor dataset could not be resolved from the pinned subset"
            )
        return results

    jobs_dir = pathlib.Path(tempfile.mkdtemp(prefix=HARBOR_PREFIX))
    start = time.monotonic()
    try:
        build = getattr(harbor, "build_harbor_command", None)
        if not callable(build):
            for result in results:
                result["error"] = "harbor agent module has no build_harbor_command"
            return results
        if arm == ARM_WOLFE:
            model = str(spec.get("howl_model") or "")
            agent_path = str(
                getattr(harbor, "AGENT_IMPORT_PATH", "") or AGENT_IMPORT_PATH_FALLBACK
            )
        else:
            model = str(spec.get("harbor_model") or "")
            agent_path = str(spec.get("harbor_bare_agent") or "claude-code")
        cmd = build(
            model=model,
            dataset=str(dataset),
            task_ids=task_ids,
            limit=None,
            output_dir=jobs_dir,
            agent_path=agent_path,
            harbor_bin=harbor_bin,
            extra_agent_env=_harbor_extra_agent_env(arm, spec),
        )
        # Standing Rule #7: no live WolfeDen session variables may leak into
        # the Harbor run (the agent stages its own sandbox inside the container).
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("WOLFEDEN_")
        }
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=HARBOR_TIMEOUT_S,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:
            message = (
                f"harbor executable not found ({exc.filename or harbor_bin}); "
                "install it with: uv tool install harbor"
            )
            for result in results:
                result["error"] = message
            return results
        except subprocess.TimeoutExpired:
            message = f"harbor run timed out after {HARBOR_TIMEOUT_S}s"
            for result in results:
                result["error"] = message
            return results
        except OSError as exc:
            message = f"harbor run failed to start: {type(exc).__name__}: {exc}"
            for result in results:
                result["error"] = message
            return results

        ok = proc.returncode == 0
        run_error = ""
        if not ok:
            tail = ((proc.stdout or "") + (proc.stderr or "")).strip()
            run_error = f"harbor exited {proc.returncode}" + (
                f": {tail[-300:]}" if tail else ""
            )
        harvested = _harbor_reports(jobs_dir)
        for result in results:
            data = harvested.get(str(result["id"])) or {}
            result["passed"] = _harbor_passed(data, ok)
            score = _pick_any(("score", "reward"), data)
            if score is not None:
                result["score"] = _num(score)
            elif result["passed"]:
                result["score"] = 1.0
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            result["turns"] = _as_int(_pick_any(("turns", "num_turns"), data, usage))
            result["input_tokens"] = _as_int(_pick_any(("input_tokens",), data, usage))
            result["cache_read_tokens"] = _as_int(
                _pick_any(
                    ("cache_read_input_tokens", "cache_read_tokens", "cache_tokens"),
                    data,
                    usage,
                )
            )
            result["output_tokens"] = _as_int(_pick_any(("output_tokens",), data, usage))
            result["cost_usd"] = _num(_pick_any(("cost_usd", "total_cost_usd"), data, usage))
            duration = _pick_any(("duration_s", "duration"), data)
            if duration is not None:
                result["duration_s"] = _num(duration)
            category = data.get("category")
            if isinstance(category, str) and category.strip():
                result["category"] = category.strip()
            error_text = str(data.get("error") or "").strip()
            result["error"] = error_text or run_error
        return results
    finally:
        elapsed = round(time.monotonic() - start, 3)
        for result in results:
            if not result["duration_s"]:
                result["duration_s"] = elapsed
        shutil.rmtree(str(jobs_dir), ignore_errors=True)


def _harbor_reports(jobs_dir: pathlib.Path) -> dict[str, dict[str, Any]]:
    """Index every Harbor result JSON under the jobs dir by task id."""
    harvested: dict[str, dict[str, Any]] = {}
    if not jobs_dir.is_dir():
        return harvested
    for path in sorted(jobs_dir.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        task_id = None
        for key in ("task_id", "id", "name", "task_name"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                task_id = value.strip()
                break
        if task_id:
            harvested[task_id] = data
    return harvested


def _harbor_passed(data: Mapping[str, Any], default_ok: bool) -> bool:
    """One task's pass verdict from its Harbor report (mirrors benchmark.py)."""
    if "passed" in data:
        return bool(data.get("passed"))
    exit_code = data.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return exit_code == 0
    for key in ("score", "reward"):
        value = data.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            return value >= HARBOR_PASS_THRESHOLD
    return default_ok


def _execute_both_arms(
    suite: str,
    spec: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    dataset: str | None,
    repo_root: pathlib.Path,
    problems: list[str],
    *,
    howl_cmd: str | Sequence[str],
    bare_cmd: str | Sequence[str] | None,
    harbor_bin: str,
) -> dict[str, list[dict[str, Any]]]:
    """Run both arms live; one arm's crash becomes error results, never a raise."""
    results: dict[str, list[dict[str, Any]]] = {ARM_WOLFE: [], ARM_BARE: []}
    for arm in ARMS:
        try:
            if suite == "coder-eval":
                results[arm] = _run_coder_eval_arm(
                    suite, arm, spec, tasks, repo_root,
                    howl_cmd=howl_cmd, bare_cmd=bare_cmd,
                )
            else:
                results[arm] = _run_harbor_arm(
                    suite, arm, spec, tasks, dataset, repo_root,
                    harbor_bin=harbor_bin,
                )
        except Exception as exc:  # noqa: BLE001
            problems.append(
                f"{arm} arm failed to run: {type(exc).__name__}: {exc}"
            )
            results[arm] = [
                _error_result(
                    suite, arm, str(task.get("id") or "unknown"),
                    f"{type(exc).__name__}: {exc}",
                )
                for task in tasks
                if isinstance(task, Mapping)
            ]
    return results


# ---------------------------------------------------------------------------
# Pair assembly (live results -> per-task entries + arm metrics + lift)
# ---------------------------------------------------------------------------

def _assemble_pair(
    pair: dict[str, Any],
    suite: str,
    tasks: Sequence[Mapping[str, Any]],
    results_by_arm: Mapping[str, Sequence[Any]],
    spec: Mapping[str, Any],
) -> None:
    """Fill one pair with per-task entries, arm aggregates and the lift."""
    is_local = bool(spec.get("is_local"))
    arm_results = {
        arm: [item for item in (results_by_arm.get(arm) or []) if isinstance(item, dict)]
        for arm in ARMS
    }
    task_dicts = [task for task in tasks if isinstance(task, Mapping)]
    count = max(
        [len(arm_results[arm]) for arm in ARMS] + [len(task_dicts)]
    )
    entries: list[dict[str, Any]] = []
    for index in range(count):
        task = task_dicts[index] if index < len(task_dicts) else {}
        task_id = str(task.get("id") or f"task-{index + 1}")
        entry: dict[str, Any] = {
            "id": task_id,
            "suite": suite,
            "category": str(task.get("category") or ""),
            "weight": _num(task.get("weight"), 1.0),
        }
        for arm in ARMS:
            arm_list = arm_results[arm]
            entry[arm] = (
                arm_list[index]
                if index < len(arm_list)
                else _error_result(
                    suite, arm, task_id, "no result returned for this arm"
                )
            )
        entries.append(entry)
    pair["tasks"] = entries
    pair["wolfepack"] = aggregate_arm_metrics(
        arm_results[ARM_WOLFE], is_local=is_local
    )
    pair["bare"] = aggregate_arm_metrics(arm_results[ARM_BARE], is_local=is_local)
    pair["lift"] = compute_lift(pair["wolfepack"], pair["bare"])


# ---------------------------------------------------------------------------
# Dry run: validate, plan, verify sandboxes - execute nothing
# ---------------------------------------------------------------------------

def _dry_run_pair(
    pair: dict[str, Any],
    suite: str,
    tasks: Sequence[Mapping[str, Any]],
    task_descriptors: Sequence[Mapping[str, Any]],
    dataset: str | None,
    spec: Mapping[str, Any],
    repo_root: pathlib.Path,
    *,
    howl_cmd: str | Sequence[str],
    bare_cmd: str | Sequence[str] | None,
    harbor_bin: str,
    problems: list[str],
) -> None:
    """Build one pair without running a single external process.

    Verifies both arms' sandbox environments in throwaway temp dirs, plans
    the argv each arm would execute, and emits zeroed metrics with the
    validation errors of every task descriptor.
    """
    label = str(pair.get("model") or "")
    task_dicts = [task for task in tasks if isinstance(task, Mapping)]
    for arm in ARMS:
        sandbox = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        try:
            env = build_ab_sandbox_env(
                sandbox, arm=arm, model_spec=spec, repo_root=repo_root
            )
            _verify_sandbox_env(env, sandbox, arm, spec, f"{label}/{arm}", problems)
        except Exception as exc:  # noqa: BLE001
            problems.append(
                f"{label}/{arm}: sandbox build failed "
                f"({type(exc).__name__}: {exc})"
            )
        finally:
            shutil.rmtree(str(sandbox), ignore_errors=True)

    plans = _planned_commands(
        suite, spec, task_dicts, dataset, repo_root,
        howl_cmd=howl_cmd, bare_cmd=bare_cmd, harbor_bin=harbor_bin,
        model=label, problems=problems,
    )
    wolfepack_plans = plans.get(ARM_WOLFE) or []
    bare_plans = plans.get(ARM_BARE) or []

    entries: list[dict[str, Any]] = []
    for index, task in enumerate(task_dicts):
        task_id = str(task.get("id") or f"task-{index + 1}")
        descriptor = (
            task_descriptors[index]
            if index < len(task_descriptors)
            and isinstance(task_descriptors[index], Mapping)
            else {}
        )
        if suite == "coder-eval" and index < len(wolfepack_plans):
            wp_plan = list(wolfepack_plans[index])
            bare_plan_for_task = (
                list(bare_plans[index]) if index < len(bare_plans) else []
            )
        else:
            # Harbor suites: one command per arm covers the whole list.
            wp_plan = list(wolfepack_plans[0]) if wolfepack_plans else []
            bare_plan_for_task = list(bare_plans[0]) if bare_plans else []
        weight = descriptor.get("weight")
        if weight is None:
            weight = task.get("weight")
        entries.append(
            {
                "id": task_id,
                "suite": suite,
                "category": str(descriptor.get("category") or task.get("category") or ""),
                "weight": _num(weight, 1.0),
                "validation_errors": [
                    str(item) for item in (descriptor.get("validation_errors") or [])
                ],
                "planned_wolfepack_command": wp_plan,
                "planned_bare_command": bare_plan_for_task,
                "wolfepack": _new_task_result(suite, ARM_WOLFE, task),
                "bare": _new_task_result(suite, ARM_BARE, task),
            }
        )
    is_local = bool(spec.get("is_local"))
    pair["tasks"] = entries
    pair["wolfepack"] = aggregate_arm_metrics(
        [entry["wolfepack"] for entry in entries], is_local=is_local
    )
    pair["bare"] = aggregate_arm_metrics(
        [entry["bare"] for entry in entries], is_local=is_local
    )
    pair["lift"] = compute_lift(pair["wolfepack"], pair["bare"])


def _verify_sandbox_env(
    env: Mapping[str, str],
    sandbox: pathlib.Path,
    arm: str,
    spec: Mapping[str, Any],
    label: str,
    problems: list[str],
) -> None:
    """Assert one dry-run sandbox env is fully redirected and arm-correct."""
    expected_dirs = {
        "CLAUDE_HOME": sandbox / ".claude",
        "WOLFE_DIR": sandbox / ".wolfepack",
        "RUNS_DIR": sandbox / "runs",
        "WOLFEPACK_RUNS_DIR": sandbox / "runs",
        "WOLFEPACK_PROJECTS_DIR": sandbox / ".wolfepack" / "projects",
        "WOLFEPACK_MEMORY_DIR": sandbox / ".wolfepack" / "memory",
    }
    for name, path in expected_dirs.items():
        if env.get(name) != str(path) or not path.is_dir():
            problems.append(
                f"{label}: {name} is not redirected to {path} "
                f"(got {env.get(name)!r}, dir exists={path.is_dir()})"
            )
    if env.get("WOLFEPACK_BENCHMARK_MODE") != "1":
        problems.append(f"{label}: WOLFEPACK_BENCHMARK_MODE is not set to 1")
    if env.get("WOLFE_PACK_REPO") != str(sandbox):
        problems.append(f"{label}: WOLFE_PACK_REPO is not pinned to the sandbox")
    leaked = sorted(key for key in env if key.startswith("WOLFEDEN_"))
    if leaked:
        problems.append(
            f"{label}: live-session variables survived: {', '.join(leaked)}"
        )
    if arm == ARM_BARE:
        if env.get("WOLFEPACK_DISABLE_SKILLS") != "1":
            problems.append(f"{label}: WOLFEPACK_DISABLE_SKILLS is not set to 1")
        skills_dir = sandbox / ".claude" / "skills"
        if skills_dir.is_dir() and any(skills_dir.iterdir()):
            problems.append(f"{label}: bare arm staged WolfePack skills")
        if str(spec.get("provider") or "") == "basalt":
            if not env.get("ANTHROPIC_BASE_URL"):
                problems.append(
                    f"{label}: ANTHROPIC_BASE_URL is not wired for the local basalt route"
                )
            if env.get("ANTHROPIC_API_KEY") != "basalt-local":
                problems.append(
                    f"{label}: ANTHROPIC_API_KEY is not wired for the local basalt route"
                )
            expected_model = str(spec.get("bare_model") or "")
            if expected_model and env.get("ANTHROPIC_MODEL") != expected_model:
                problems.append(
                    f"{label}: ANTHROPIC_MODEL is not wired to {expected_model}"
                )
    else:
        if not (sandbox / "CLAUDE.md").is_file():
            problems.append(f"{label}: repo marker CLAUDE.md was not written")
        if not (sandbox / "packages" / "wolfeden" / "server.py").is_file():
            problems.append(
                f"{label}: repo marker packages/wolfeden/server.py was not written"
            )


def _approximate_howl_argv(model: str, howl_cmd: str | Sequence[str]) -> list[str]:
    """Fallback planner argv when the howl adapter cannot be loaded."""
    prefix = _cmd_prefix(howl_cmd) or ["howl"]
    return [
        *prefix,
        "run",
        "--model",
        model,
        "--cwd",
        "<task-workspace>",
        "--effort",
        "max",
        "--permission-mode",
        DEFAULT_PERMISSION_MODE,
        "--task-file",
        "<sandbox>/prompt.md",
    ]


def _approximate_harbor_argv(
    model: str,
    dataset: str | None,
    task_ids: Sequence[str],
    harbor_bin: str,
    agent_path: str,
) -> list[str]:
    """Fallback planner argv when the harbor agent module cannot be loaded."""
    cmd = [
        harbor_bin,
        "run",
        "-d",
        str(dataset or "<dataset>"),
        "--agent",
        agent_path,
        "--model",
        model,
    ]
    for task_id in task_ids:
        cmd.extend(["--include-task-name", task_id])
    cmd.extend(["--jobs-dir", "<jobs-dir>"])
    return cmd


def _planned_commands(
    suite: str,
    spec: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    dataset: str | None,
    repo_root: pathlib.Path,
    *,
    howl_cmd: str | Sequence[str],
    bare_cmd: str | Sequence[str] | None,
    harbor_bin: str,
    model: str,
    problems: list[str],
) -> dict[str, list[list[str]]]:
    """Plan the argv each arm would execute, without executing anything.

    Mirrors the live executors exactly: the howl adapter's
    ``build_howl_command`` per task for coder-eval, the harbor agent's
    ``build_harbor_command`` (one command per arm) for the Harbor suites,
    and ``build_bare_command`` per task for the baseline. An unloadable
    module degrades to the approximate argv and records a problem.
    """
    wolfepack_plan: list[list[str]] = []
    bare_plan: list[list[str]] = []
    if suite == "coder-eval":
        model_name = str(spec.get("howl_model") or "")
        adapter = None
        try:
            adapter = _adapter_module(repo_root)
        except Exception as exc:  # noqa: BLE001
            problems.append(
                f"{model}: howl adapter unavailable for planning "
                f"({type(exc).__name__}: {exc})"
            )
        build = (
            getattr(adapter, "build_howl_command", None)
            if adapter is not None
            else None
        )
        if callable(build):
            try:
                command = build(
                    model_name,
                    "<task-workspace>",
                    "<sandbox>/prompt.md",
                    howl_cmd=howl_cmd,
                )
                wolfepack_argv = [str(part) for part in command]
            except Exception as exc:  # noqa: BLE001
                problems.append(
                    f"{model}: planned howl command failed "
                    f"({type(exc).__name__}: {exc}); using the approximate argv"
                )
                wolfepack_argv = _approximate_howl_argv(model_name, howl_cmd)
        else:
            wolfepack_argv = _approximate_howl_argv(model_name, howl_cmd)
        for task in tasks:
            wolfepack_plan.append(list(wolfepack_argv))
            bare_plan.append(
                build_bare_command(
                    str(task.get("prompt") or ""),
                    model_spec=spec,
                    bare_cmd=bare_cmd,
                )
            )
        return {"wolfepack": wolfepack_plan, "bare": bare_plan}

    # Harbor suites: one command per arm covers the whole sliced task list.
    task_ids = [str(task.get("id") or "unknown") for task in tasks]
    harbor = None
    try:
        harbor = _harbor_module(repo_root)
    except Exception as exc:  # noqa: BLE001
        problems.append(
            f"{model}: harbor agent module unavailable for planning "
            f"({type(exc).__name__}: {exc})"
        )
    build = (
        getattr(harbor, "build_harbor_command", None)
        if harbor is not None
        else None
    )

    def plan_for(arm: str) -> list[list[str]]:
        if arm == ARM_WOLFE:
            plan_model = str(spec.get("howl_model") or "")
            plan_agent = AGENT_IMPORT_PATH_FALLBACK
            if harbor is not None:
                plan_agent = str(
                    getattr(harbor, "AGENT_IMPORT_PATH", "")
                    or AGENT_IMPORT_PATH_FALLBACK
                )
        else:
            plan_model = str(spec.get("harbor_model") or "")
            plan_agent = str(spec.get("harbor_bare_agent") or "claude-code")
        if callable(build):
            try:
                command = build(
                    model=plan_model,
                    dataset=str(dataset or "<dataset>"),
                    task_ids=task_ids,
                    limit=None,
                    output_dir="<jobs-dir>",
                    agent_path=plan_agent,
                    harbor_bin=harbor_bin,
                    extra_agent_env=_harbor_extra_agent_env(arm, spec),
                )
                return [[str(part) for part in command]]
            except Exception as exc:  # noqa: BLE001
                problems.append(
                    f"{model}: planned harbor command failed "
                    f"({type(exc).__name__}: {exc}); using the approximate argv"
                )
        return [
            _approximate_harbor_argv(
                plan_model, dataset, task_ids, harbor_bin, plan_agent
            )
        ]

    return {"wolfepack": plan_for(ARM_WOLFE), "bare": plan_for(ARM_BARE)}


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def run_ab_comparison(
    suite: str,
    models: Sequence[str],
    *,
    limit: int | None = None,
    dry_run: bool = False,
    cwd: str | pathlib.Path | None = None,
    home_dir: str | pathlib.Path | None = None,
    howl_cmd: str | Sequence[str] = "howl",
    bare_cmd: str | Sequence[str] | None = None,
    harbor_bin: str = "harbor",
    arm_runner: Callable[..., Sequence[Any]] | None = None,
) -> dict[str, Any]:
    """Run the full multi-model A/B comparison and return the result dict.

    ``suite`` must be one of ``SUPPORTED_SUITES`` and ``models`` must be
    non-empty; unknown model names raise ``ValueError`` from
    ``resolve_model_spec`` (a typo must fail loudly here, not as forty
    failed benchmark tasks later). Every model runs the identical task list
    through both arms inside throwaway sandboxes, and the live state is
    fingerprinted before and after.

    ``arm_runner`` injects a custom executor (tests): it is called per arm
    with the keyword arguments ``suite``, ``arm``, ``model_spec``, ``tasks``,
    ``repo_root`` and ``dataset``, and must return one result dict per task.
    In ``dry_run`` mode no external process is started at all.
    """
    suite_name = "" if suite is None else str(suite).strip()
    if suite_name not in SUPPORTED_SUITES:
        raise ValueError(
            f"suite must be one of {', '.join(SUPPORTED_SUITES)}; got '{suite}'"
        )
    model_names = [
        str(item).strip() for item in (models or []) if str(item or "").strip()
    ]
    if not model_names:
        raise ValueError("models must be a non-empty sequence of model names")
    specs = {name: resolve_model_spec(name) for name in model_names}
    effective_limit: int | None = None
    if limit is not None:
        try:
            limit_value = max(0, int(limit))
        except (TypeError, ValueError):
            limit_value = 0
        if limit_value > 0:
            effective_limit = limit_value

    repo_root = pathlib.Path(cwd).resolve() if cwd else REPO_ROOT
    problems: list[str] = []
    tasks, task_descriptors, dataset = _load_suite_tasks(
        suite_name, repo_root, effective_limit, problems
    )
    before = snapshot_live_state(home_dir=home_dir)

    pairs: list[dict[str, Any]] = []
    for model_name in model_names:
        spec = specs[model_name]
        pair: dict[str, Any] = {
            "model": model_name,
            "model_spec": dict(spec),
            "is_local": bool(spec.get("is_local")),
        }
        pairs.append(pair)
        try:
            if dry_run:
                _dry_run_pair(
                    pair, suite_name, tasks, task_descriptors, dataset, spec,
                    repo_root, howl_cmd=howl_cmd, bare_cmd=bare_cmd,
                    harbor_bin=harbor_bin, problems=problems,
                )
            elif arm_runner is not None:
                results_by_arm: dict[str, list[dict[str, Any]]] = {}
                for arm in ARMS:
                    try:
                        raw = arm_runner(
                            suite=suite_name,
                            arm=arm,
                            model_spec=dict(spec),
                            tasks=tasks,
                            repo_root=repo_root,
                            dataset=dataset,
                        )
                    except Exception as exc:  # noqa: BLE001
                        problems.append(
                            f"{model_name}/{arm}: arm_runner raised "
                            f"{type(exc).__name__}: {exc}"
                        )
                        results_by_arm[arm] = []
                        continue
                    items = [
                        item for item in (raw or []) if isinstance(item, dict)
                    ]
                    if len(items) != len(tasks):
                        problems.append(
                            f"{model_name}/{arm}: arm_runner returned "
                            f"{len(items)} result(s) for {len(tasks)} task(s)"
                        )
                    results_by_arm[arm] = items
                _assemble_pair(pair, suite_name, tasks, results_by_arm, spec)
            else:
                results_by_arm = _execute_both_arms(
                    suite_name, spec, tasks, dataset, repo_root, problems,
                    howl_cmd=howl_cmd, bare_cmd=bare_cmd, harbor_bin=harbor_bin,
                )
                _assemble_pair(pair, suite_name, tasks, results_by_arm, spec)
        except Exception as exc:  # noqa: BLE001 - one model must not sink the run
            problems.append(
                f"{model_name}: A/B execution failed ({type(exc).__name__}: {exc})"
            )

    after = snapshot_live_state(home_dir=home_dir)
    mutations = diff_live_state(before, after)
    summary = compute_summary(
        pairs, live_mutations=mutations, dry_run=bool(dry_run)
    )
    if problems:
        summary["passed"] = False
    return {
        "suite": suite_name,
        "models": list(model_names),
        "dry_run": bool(dry_run),
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "repo_root": str(repo_root),
        "dataset": dataset,
        "task_count": sum(1 for task in tasks if isinstance(task, Mapping)),
        "tasks": [
            dict(descriptor)
            for descriptor in task_descriptors
            if isinstance(descriptor, Mapping)
        ],
        "pairs": pairs,
        "summary": summary,
        "live_mutations": mutations,
        "problems": problems,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _render_report(result: Mapping[str, Any]) -> str:
    """Human-readable summary of a run result (the CLI's default output)."""
    lines: list[str] = []
    mode = "dry run (no tasks executed)" if result.get("dry_run") else "live run"
    lines.append(f"WolfePack A/B lift - suite {result.get('suite', '')} ({mode})")
    lines.append(f"  repo root: {result.get('repo_root', '')}")
    if result.get("dataset"):
        lines.append(f"  dataset:   {result.get('dataset')}")
    lines.append(f"  tasks:     {result.get('task_count', 0)}")
    if result.get("generated_at"):
        lines.append(f"  generated: {result.get('generated_at')}")
    for pair in result.get("pairs") or []:
        if not isinstance(pair, Mapping):
            continue
        lift = pair.get("lift") if isinstance(pair.get("lift"), Mapping) else {}
        local = " (local)" if pair.get("is_local") else ""
        lines.append("")
        lines.append(f"  model {pair.get('model', '')}{local}")
        for arm in ARMS:
            metrics = pair.get(arm)
            if not isinstance(metrics, Mapping):
                continue
            lines.append(
                f"    {arm:<9} pass {_num(metrics.get('pass_rate')):.4f}  "
                f"weighted {_num(metrics.get('weighted_score')):.4f}  "
                f"tokens in/out {metrics.get('tokens_in', 0)}/{metrics.get('tokens_out', 0)}  "
                f"cache hit {_num(metrics.get('cache_hit_rate')):.4f}  "
                f"cost ${_num(metrics.get('cost_usd')):.6f}  "
                f"median {_num(metrics.get('median_duration_s')):.3f}s"
            )
        lines.append(
            f"    lift      pass-rate delta {_num(lift.get('pass_rate_delta')):+.4f}  "
            f"tokens x{_num(lift.get('token_ratio'), 1.0):.4f}  "
            f"cost x{_num(lift.get('cost_ratio'), 1.0):.4f}  "
            f"duration x{_num(lift.get('duration_ratio'), 1.0):.4f}"
        )
        for task in pair.get("tasks") or []:
            if not isinstance(task, Mapping):
                continue
            task_id = str(task.get("id") or "?")
            for arm in ARMS:
                arm_result = task.get(arm)
                if isinstance(arm_result, Mapping) and arm_result.get("error"):
                    lines.append(
                        f"    {task_id} [{arm}] error: {arm_result.get('error')}"
                    )
            validation = task.get("validation_errors") or []
            if validation:
                lines.append(
                    f"    {task_id} validation: "
                    + "; ".join(str(item) for item in validation)
                )
    summary = (
        result.get("summary") if isinstance(result.get("summary"), Mapping) else {}
    )
    lines.append("")
    lines.append(
        f"  summary: wolfepack pass rate {_num(summary.get('wolfepack_pass_rate')):.4f}  "
        f"bare pass rate {_num(summary.get('bare_pass_rate')):.4f}  "
        f"lift {_num(summary.get('pass_rate_lift')):+.4f}  "
        f"tokens x{_num(summary.get('token_ratio'), 1.0):.4f}  "
        f"cost x{_num(summary.get('cost_ratio'), 1.0):.4f}"
    )
    mutations = result.get("live_mutations") or []
    if mutations:
        lines.append(f"  LIVE MUTATIONS ({len(mutations)}):")
        for mutation in mutations:
            lines.append(f"    {mutation}")
    problems = result.get("problems") or []
    if problems:
        lines.append(f"  problems ({len(problems)}):")
        for problem in problems:
            lines.append(f"    - {problem}")
    lines.append(f"  result: {'PASS' if summary.get('passed') else 'FAIL'}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: parse args, run the comparison, print, exit code.

    Exits 0 when ``summary.passed`` is true, 1 otherwise, and 2 for a bad
    suite or model name (a caller typo, reported on stderr).
    """
    parser = argparse.ArgumentParser(
        prog="ab_runner",
        description="WolfePack multi-model A/B harness lift runner.",
    )
    parser.add_argument(
        "--suite",
        default="coder-eval",
        help=f"benchmark suite: one of {', '.join(SUPPORTED_SUITES)}",
    )
    parser.add_argument(
        "--models",
        required=True,
        help="comma-separated model names (aliases or full routes)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="cap the task list (Harbor suites default to the subset limit)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="validate and plan only; execute no external process",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="print the full result dict as JSON",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    model_names = [
        part.strip() for part in str(args.models).split(",") if part.strip()
    ]
    try:
        result = run_ab_comparison(
            args.suite,
            model_names,
            limit=args.limit,
            dry_run=bool(args.dry_run),
        )
    except ValueError as exc:
        print(f"ab_runner: {exc}", file=sys.stderr)
        return 2
    if args.json_output:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(_render_report(result))
    summary = result.get("summary") if isinstance(result.get("summary"), Mapping) else {}
    return 0 if summary.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
