#!/usr/bin/env python3
"""Bounded, split USER.md + MEMORY.md store with strict token budgets and
cross-provider fan-out sync for WolfePack.

Canonical files live in ``~/.wolfepack/memory/``:
  - ``USER.md``   (default cap: 500 tokens) — owner preferences, timezone, style
  - ``MEMORY.md`` (default cap: 800 tokens) — durable workspace/workflow facts
  - ``config.json``                         — token caps & sync metadata

Per-project bounded memory lives in ``~/.wolfepack/projects/<project-id>/``
(``MEMORY.md`` + ``memory-config.json``, default cap 1200 tokens). It is strictly
project-local and is never fanned out to the global provider rules below; an
optional read-only ``<root_cwd>/.wolfepack/MEMORY.md`` is merged beneath it.

Sync fans out to every active agent runtime without overwriting user files:
  - Claude Code:  ``~/.claude/rules/wolfepack-memory.md``
  - Antigravity:  ``~/.gemini/config/plugins/wolfepack/rules/MEMORY.md``
  - Codex CLI:    managed marker block inside ``~/.codex/AGENTS.md`` (if ``~/.codex`` exists)

Stdlib-only. Never reads .env or credential files.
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
from typing import Any

DEFAULT_USER_BUDGET = 500
DEFAULT_MEMORY_BUDGET = 800
MIN_BUDGET = 100
MAX_BUDGET = 4000

# Project-scoped bounded memory (``~/.wolfepack/projects/<project-id>/MEMORY.md``).
# Scoped strictly to one project and never fanned out to global provider rules.
DEFAULT_PROJECT_MEMORY_BUDGET = 1200
MIN_PROJECT_MEMORY_BUDGET = 200
MAX_PROJECT_MEMORY_BUDGET = 4000

DEFAULT_PROJECT_MEMORY_TEMPLATE = (
    "# Project Memory (Bounded)\n\n"
    "- Project-specific architecture, conventions, and decisions live here.\n"
    "- Scoped strictly to this project and never synced to global provider rules.\n"
)

MARKER_START = "<!-- WOLFE_MEMORY_START -->"
MARKER_END = "<!-- WOLFE_MEMORY_END -->"

DEFAULT_USER_TEMPLATE = (
    "# User Profile (Bounded)\n\n"
    "- Owner preferences, communication style, timezone, and standing habits go here.\n"
    "- Keep concise so this file stays within its token budget and prompt-cache friendly.\n"
)

DEFAULT_MEMORY_TEMPLATE = (
    "# Pack Memory (Bounded)\n\n"
    "- Durable cross-project conventions, infrastructure facts, and hard-won lessons go here.\n"
    "- Put verbose logs and history in session transcripts (searchable via `howl recall`).\n"
)

_WORD_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOCK = threading.RLock()


class BudgetExceededError(ValueError):
    """Raised when saving a bounded memory file would exceed its token budget."""

    def __init__(self, kind: str, tokens: int, budget: int):
        self.kind = kind
        self.tokens = tokens
        self.budget = budget
        self.overflow = max(0, tokens - budget)
        super().__init__(
            f"{kind.upper()}.md is {tokens} tokens (budget: {budget}, over by {self.overflow}). "
            "Trim content or pass force=true."
        )


def default_memory_dir(home_dir: pathlib.Path | None = None) -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_MEMORY_DIR", "").strip()
    if override and home_dir is None:
        return pathlib.Path(override).expanduser()
    base = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()
    return base / ".wolfepack" / "memory"


def _validate_project_id(project_id: str) -> str:
    """Validate and canonicalize a project id, or raise ``ValueError``."""
    clean_pid = str(project_id or "").strip()
    if not clean_pid:
        raise ValueError("project_id must be a non-empty string")
    if "/" in clean_pid or "\\" in clean_pid or ".." in clean_pid:
        raise ValueError(f"Invalid project_id (path separators are not allowed): {project_id!r}")
    if not _PROJECT_ID_RE.match(clean_pid):
        raise ValueError(
            f"Invalid project_id: {project_id!r} (expected 1-64 chars of [A-Za-z0-9._-], "
            "starting with a letter or digit)"
        )
    return clean_pid


def default_projects_dir(home_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Canonical root for per-project stores: ``~/.wolfepack/projects``."""
    if home_dir is None:
        override = os.environ.get("WOLFEPACK_PROJECTS_DIR", "").strip()
        if override:
            return pathlib.Path(override).expanduser()
    base = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()
    return base / ".wolfepack" / "projects"


def _clamp_project_budget(val: Any, default: int = DEFAULT_PROJECT_MEMORY_BUDGET) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(MIN_PROJECT_MEMORY_BUDGET, min(MAX_PROJECT_MEMORY_BUDGET, n))


def _resolve_project_mem_dir(
    project_id: str,
    *,
    projects_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> pathlib.Path:
    clean_pid = _validate_project_id(project_id)
    base = pathlib.Path(projects_dir) if projects_dir is not None else default_projects_dir(home_dir)
    return base / clean_pid


def _project_config_path(proj_dir: pathlib.Path) -> pathlib.Path:
    return proj_dir / "memory-config.json"


def _load_project_config(proj_dir: pathlib.Path) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "budget": DEFAULT_PROJECT_MEMORY_BUDGET,
        "updated_at": None,
    }
    cfg_path = _project_config_path(proj_dir)
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg["budget"] = _clamp_project_budget(
                    raw.get("budget"), DEFAULT_PROJECT_MEMORY_BUDGET
                )
                if raw.get("updated_at"):
                    cfg["updated_at"] = str(raw["updated_at"])
        except (OSError, ValueError):
            pass
    return cfg


def _save_project_config(proj_dir: pathlib.Path, cfg: dict[str, Any]) -> None:
    _atomic_write_text(_project_config_path(proj_dir), json.dumps(cfg, indent=2) + "\n")


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def estimate_tokens(text: str) -> int:
    """Deterministic, zero-dependency token estimator tuned for Markdown/English/code."""
    if not isinstance(text, str):
        return 0
    cleaned = text.strip()
    if not cleaned:
        return 0
    char_est = len(cleaned) / 4.0
    tok_est = len(_WORD_RE.findall(cleaned)) * 1.15
    return max(1, int(math.ceil((char_est + tok_est) / 2.0)))


def _normalize_text(text: str) -> str:
    if not isinstance(text, str):
        return ""
    norm = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if norm and not norm.endswith("\n"):
        norm += "\n"
    return norm


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(content.encode("utf-8"))
    os.replace(tmp, path)


def _clamp_budget(val: Any, default: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(MIN_BUDGET, min(MAX_BUDGET, n))


def _load_config(mem_dir: pathlib.Path) -> dict[str, Any]:
    cfg_path = mem_dir / "config.json"
    cfg: dict[str, Any] = {
        "user_budget": DEFAULT_USER_BUDGET,
        "memory_budget": DEFAULT_MEMORY_BUDGET,
        "last_synced_at": None,
    }
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg["user_budget"] = _clamp_budget(raw.get("user_budget"), DEFAULT_USER_BUDGET)
                cfg["memory_budget"] = _clamp_budget(raw.get("memory_budget"), DEFAULT_MEMORY_BUDGET)
                if raw.get("last_synced_at"):
                    cfg["last_synced_at"] = str(raw["last_synced_at"])
        except (OSError, ValueError):
            pass
    return cfg


def _save_config(mem_dir: pathlib.Path, cfg: dict[str, Any]) -> None:
    cfg_path = mem_dir / "config.json"
    _atomic_write_text(cfg_path, json.dumps(cfg, indent=2) + "\n")


def _doc_path(mem_dir: pathlib.Path, kind: str) -> pathlib.Path:
    k = (kind or "").strip().lower()
    if k == "user":
        return mem_dir / "USER.md"
    if k == "memory":
        return mem_dir / "MEMORY.md"
    raise ValueError(f"Unknown memory document kind: {kind!r} (expected 'user' or 'memory')")


def _budget_metrics(text: str, budget: int) -> dict[str, Any]:
    tokens = estimate_tokens(text)
    pct = round((tokens / float(budget)) * 100.0, 1) if budget > 0 else 0.0
    if tokens > budget:
        status = "over"
    elif pct >= 85.0:
        status = "warn"
    else:
        status = "ok"
    return {
        "tokens": tokens,
        "budget": budget,
        "remaining": max(0, budget - tokens),
        "overflow": max(0, tokens - budget),
        "pct": pct,
        "status": status,
        "chars": len(text),
        "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
    }


def ensure_initialized(mem_dir: pathlib.Path | None = None, *, home_dir: pathlib.Path | None = None) -> pathlib.Path:
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    with _LOCK:
        base.mkdir(parents=True, exist_ok=True)
        user_p = base / "USER.md"
        mem_p = base / "MEMORY.md"
        if not user_p.is_file():
            _atomic_write_text(user_p, DEFAULT_USER_TEMPLATE)
        if not mem_p.is_file():
            _atomic_write_text(mem_p, DEFAULT_MEMORY_TEMPLATE)
        cfg_p = base / "config.json"
        if not cfg_p.is_file():
            _save_config(base, _load_config(base))
    return base


def get_memory_state(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Return both USER.md and MEMORY.md contents, token budgets, and sync drift."""
    base = ensure_initialized(mem_dir, home_dir=home_dir)
    with _LOCK:
        cfg = _load_config(base)
        user_path = base / "USER.md"
        mem_path = base / "MEMORY.md"
        user_text = _normalize_text(user_path.read_text(encoding="utf-8")) if user_path.is_file() else ""
        mem_text = _normalize_text(mem_path.read_text(encoding="utf-8")) if mem_path.is_file() else ""

        user_m = _budget_metrics(user_text, cfg["user_budget"])
        mem_m = _budget_metrics(mem_text, cfg["memory_budget"])
        sync_status = check_sync_status(base, home_dir=home_dir)
        total_tokens = user_m["tokens"] + mem_m["tokens"]
        total_budget = cfg["user_budget"] + cfg["memory_budget"]

        return {
            "memory_dir": str(base),
            "last_synced_at": cfg.get("last_synced_at"),
            "user": {
                "kind": "user",
                "filename": "USER.md",
                "path": str(user_path),
                "content": user_text,
                **user_m,
            },
            "memory": {
                "kind": "memory",
                "filename": "MEMORY.md",
                "path": str(mem_path),
                "content": mem_text,
                **mem_m,
            },
            "total_tokens": total_tokens,
            "total_budget": total_budget,
            "sync": sync_status,
        }


def save_memory_doc(
    kind: str,
    content: str,
    *,
    budget: int | None = None,
    force: bool = False,
    auto_sync: bool = False,
    mem_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Save USER.md or MEMORY.md enforcing its token budget unless force=True."""
    base = ensure_initialized(mem_dir, home_dir=home_dir)
    k = (kind or "").strip().lower()
    target = _doc_path(base, k)
    norm = _normalize_text(content)

    with _LOCK:
        cfg = _load_config(base)
        budget_key = "user_budget" if k == "user" else "memory_budget"
        if budget is not None:
            cfg[budget_key] = _clamp_budget(budget, cfg[budget_key])
            _save_config(base, cfg)
        cap = cfg[budget_key]
        tokens = estimate_tokens(norm)
        if tokens > cap and not force:
            raise BudgetExceededError(k, tokens, cap)
        _atomic_write_text(target, norm)

    if auto_sync:
        sync_memory_to_providers(base, home_dir=home_dir)

    return get_memory_state(base, home_dir=home_dir)


def update_budgets(
    *,
    user_budget: int | None = None,
    memory_budget: int | None = None,
    mem_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    base = ensure_initialized(mem_dir, home_dir=home_dir)
    with _LOCK:
        cfg = _load_config(base)
        if user_budget is not None:
            cfg["user_budget"] = _clamp_budget(user_budget, cfg["user_budget"])
        if memory_budget is not None:
            cfg["memory_budget"] = _clamp_budget(memory_budget, cfg["memory_budget"])
        _save_config(base, cfg)
    return get_memory_state(base, home_dir=home_dir)


def render_combined_memory(mem_dir: pathlib.Path) -> str:
    """Render a deterministic, cache-friendly combined USER + MEMORY markdown block."""
    user_p = mem_dir / "USER.md"
    mem_p = mem_dir / "MEMORY.md"
    user_text = _normalize_text(user_p.read_text(encoding="utf-8")).strip() if user_p.is_file() else ""
    mem_text = _normalize_text(mem_p.read_text(encoding="utf-8")).strip() if mem_p.is_file() else ""
    sections = [
        "# WolfePack Bounded Memory (Auto-Synced)",
        "",
        "<!-- Managed by WolfePack memory_store. Edit ~/.wolfepack/memory/USER.md and MEMORY.md -->",
        "",
        "## User Profile (`USER.md`)",
        "",
        user_text or "_(empty)_",
        "",
        "## Durable Memory (`MEMORY.md`)",
        "",
        mem_text or "_(empty)_",
        "",
    ]
    return "\n".join(sections)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _extract_managed_block(existing: str) -> str | None:
    pattern = re.compile(
        re.escape(MARKER_START) + r"\n(.*?)\n" + re.escape(MARKER_END),
        re.DOTALL,
    )
    m = pattern.search(existing)
    return m.group(1) if m else None


def _upsert_managed_block(existing: str, block_body: str) -> str:
    wrapped = f"{MARKER_START}\n{block_body.rstrip()}\n{MARKER_END}\n"
    pattern = re.compile(
        re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END) + r"\n?",
        re.DOTALL,
    )
    norm_existing = _normalize_text(existing)
    if pattern.search(norm_existing):
        return pattern.sub(lambda _m: wrapped, norm_existing, count=1)
    if not norm_existing.strip():
        return wrapped
    return norm_existing.rstrip() + "\n\n" + wrapped


def _provider_targets(home_dir: pathlib.Path | None = None) -> list[dict[str, Any]]:
    home = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()
    targets: list[dict[str, Any]] = [
        {
            "provider": "claude",
            "mode": "file",
            "path": home / ".claude" / "rules" / "wolfepack-memory.md",
            "active": True,
        },
        {
            "provider": "antigravity",
            "mode": "file",
            "path": home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules" / "MEMORY.md",
            "active": (home / ".gemini").is_dir() or (home / ".gemini" / "config" / "plugins" / "wolfepack").is_dir(),
        },
        {
            "provider": "codex",
            "mode": "block",
            "path": home / ".codex" / "AGENTS.md",
            "active": (home / ".codex").is_dir(),
        },
    ]
    return targets


def check_sync_status(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Check whether Claude, Antigravity, and Codex are in sync with canonical memory."""
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    rendered = render_combined_memory(base)
    expected_hash = _sha256_text(rendered.strip())
    providers: list[dict[str, Any]] = []
    any_drift = False

    for t in _provider_targets(home_dir):
        path: pathlib.Path = t["path"]
        active = bool(t["active"])
        if not active:
            providers.append(
                {
                    "provider": t["provider"],
                    "path": str(path),
                    "active": False,
                    "in_sync": True,
                    "status": "inactive",
                }
            )
            continue
        if not path.is_file():
            any_drift = True
            providers.append(
                {
                    "provider": t["provider"],
                    "path": str(path),
                    "active": True,
                    "in_sync": False,
                    "status": "missing",
                }
            )
            continue
        try:
            existing = _normalize_text(path.read_text(encoding="utf-8"))
        except OSError:
            existing = ""
        if t["mode"] == "block":
            extracted = _extract_managed_block(existing)
            in_sync = extracted is not None and _sha256_text(extracted.strip()) == expected_hash
        else:
            in_sync = _sha256_text(existing.strip()) == expected_hash
        if not in_sync:
            any_drift = True
        providers.append(
            {
                "provider": t["provider"],
                "path": str(path),
                "active": True,
                "in_sync": in_sync,
                "status": "synced" if in_sync else "drifted",
            }
        )

    return {
        "in_sync": not any_drift,
        "hash": expected_hash,
        "providers": providers,
    }


def sync_memory_to_providers(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fan out canonical USER.md + MEMORY.md to Claude, Antigravity, and Codex."""
    base = ensure_initialized(mem_dir, home_dir=home_dir)
    with _LOCK:
        rendered = render_combined_memory(base)
        written: list[dict[str, Any]] = []
        for t in _provider_targets(home_dir):
            if not t["active"]:
                continue
            path: pathlib.Path = t["path"]
            if t["mode"] == "block":
                existing = path.read_text(encoding="utf-8") if path.is_file() else ""
                new_content = _upsert_managed_block(existing, rendered)
            else:
                new_content = rendered
            if not dry_run:
                _atomic_write_text(path, new_content)
            written.append(
                {
                    "provider": t["provider"],
                    "path": str(path),
                    "mode": t["mode"],
                    "written": not dry_run,
                }
            )
        if not dry_run:
            cfg = _load_config(base)
            cfg["last_synced_at"] = _utc_now_iso()
            _save_config(base, cfg)

        status = check_sync_status(base, home_dir=home_dir)
        return {
            "ok": True,
            "dry_run": dry_run,
            "written": written,
            "sync": status,
        }


# ---------------------------------------------------------------------------
# Project-scoped bounded memory
#
# Canonical file: ``~/.wolfepack/projects/<project-id>/MEMORY.md`` (default cap
# 1200 tokens, clamped to 200..4000 and stored next to it in
# ``memory-config.json``). An optional read-only ``<root_cwd>/.wolfepack/MEMORY.md``
# is merged *beneath* the user-home project memory when rendering a preamble.
#
# This layer is strictly project-local: it is NEVER fanned out to global
# provider rules (``~/.claude/rules/``, ``~/.gemini/.../rules/``,
# ``~/.codex/AGENTS.md``) and never touches the global USER.md/MEMORY.md store.
# ---------------------------------------------------------------------------

_REPO_MEMORY_HEADER = "## In-Repo Project Memory (Read-Only)"

_REPO_TRUNCATION_NOTE = "\n... (truncated to project memory budget)"


def _truncate_to_token_budget(text: str, max_tokens: int) -> tuple[str, bool]:
    """Trim ``text`` to fit within ``max_tokens``, returning ``(trimmed, was_truncated)``."""
    stripped = text.strip()
    if not stripped:
        return "", False
    if max_tokens <= 0:
        return "", True
    if estimate_tokens(stripped) <= max_tokens:
        return stripped, False

    note_tokens = estimate_tokens(_REPO_TRUNCATION_NOTE)
    target_tokens = max_tokens - note_tokens
    if target_tokens <= 0:
        # Very tight budget: trim raw text directly without adding a longer suffix.
        lo, hi = 0, len(stripped)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if estimate_tokens(stripped[:mid]) <= max_tokens:
                lo = mid
            else:
                hi = mid - 1
        return stripped[:lo].rstrip(), True

    lo, hi = 0, len(stripped)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = stripped[:mid].rstrip() + _REPO_TRUNCATION_NOTE
        if estimate_tokens(cand) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    prefix = stripped[:lo].rstrip()
    # Prefer breaking cleanly on whitespace/newline when close to the cut point.
    if lo < len(stripped) and stripped[lo : lo + 1] and not stripped[lo].isspace():
        ws = max(prefix.rfind("\n"), prefix.rfind(" "))
        if ws > int(len(prefix) * 0.7):
            prefix = prefix[:ws].rstrip()
    if not prefix:
        return "", True
    return prefix + _REPO_TRUNCATION_NOTE, True


def load_project_memory(
    project_id: str,
    root_cwd: str | pathlib.Path | None = None,
    *,
    projects_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Read one project's bounded ``MEMORY.md`` plus any read-only in-repo memory.

    Pure read: never creates the project directory when nothing is stored yet.
    When an optional ``<root_cwd>/.wolfepack/MEMORY.md`` exists, it is merged
    beneath user-home project memory and capped to the project token budget.
    """
    clean_pid = _validate_project_id(project_id)
    proj_dir = _resolve_project_mem_dir(
        clean_pid, projects_dir=projects_dir, home_dir=home_dir
    )
    mem_path = proj_dir / "MEMORY.md"

    with _LOCK:
        cfg = _load_project_config(proj_dir)
        budget = cfg["budget"]
        content = (
            _normalize_text(mem_path.read_text(encoding="utf-8")) if mem_path.is_file() else ""
        )

        repo_content = ""
        has_repo_memory = False
        repo_mem_path: pathlib.Path | None = None
        if root_cwd and str(root_cwd).strip():
            root = pathlib.Path(root_cwd)
            if root.is_dir():
                candidate = root / ".wolfepack" / "MEMORY.md"
                repo_mem_path = candidate
                if candidate.is_file():
                    repo_content = _normalize_text(candidate.read_text(encoding="utf-8"))
                    has_repo_memory = True

        repo_body = repo_content.strip()
        repo_truncated = False
        if repo_body:
            if content.strip():
                base_prefix = content.rstrip("\n") + "\n\n" + _REPO_MEMORY_HEADER + "\n\n"
            else:
                base_prefix = _REPO_MEMORY_HEADER + "\n\n"
            remaining_budget = budget - estimate_tokens(base_prefix)
            if remaining_budget > 0:
                clipped_repo, repo_truncated = _truncate_to_token_budget(repo_body, remaining_budget)
                if clipped_repo:
                    combined_content = base_prefix + clipped_repo + "\n"
                else:
                    combined_content = content
                    repo_truncated = True
            else:
                combined_content = content
                repo_truncated = True
        else:
            combined_content = content

        metrics = _budget_metrics(content, budget)
        repo_tokens = estimate_tokens(repo_content)
        combined_tokens = estimate_tokens(combined_content)

        return {
            "project_id": clean_pid,
            "filename": "MEMORY.md",
            "path": str(mem_path),
            "exists": mem_path.is_file(),
            "content": content,
            **metrics,
            "repo_path": str(repo_mem_path) if repo_mem_path else None,
            "has_repo_memory": has_repo_memory,
            "repo_readonly": True,
            "repo_truncated": repo_truncated,
            "repo_content": repo_content,
            "repo_tokens": repo_tokens,
            "combined_content": combined_content,
            "combined_tokens": combined_tokens,
            "global_sync": False,
        }


def save_project_memory(
    project_id: str,
    content: str,
    *,
    budget: int | None = None,
    force: bool = False,
    root_cwd: str | pathlib.Path | None = None,
    projects_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Write one project's bounded ``MEMORY.md``, enforcing its token budget.

    Project memory never fans out to global provider rules: this function does
    not call :func:`sync_memory_to_providers` and writes nothing under
    ``~/.claude``, ``~/.gemini`` or ``~/.codex``.
    """
    clean_pid = _validate_project_id(project_id)
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    proj_dir = _resolve_project_mem_dir(
        clean_pid, projects_dir=projects_dir, home_dir=home_dir
    )
    mem_path = proj_dir / "MEMORY.md"
    norm = _normalize_text(content)

    with _LOCK:
        cfg = _load_project_config(proj_dir)
        if budget is not None:
            cfg["budget"] = _clamp_project_budget(budget)
        cap = cfg["budget"]
        tokens = estimate_tokens(norm)
        if tokens > cap and not force:
            raise BudgetExceededError("project_memory", tokens, cap)
        cfg["updated_at"] = _utc_now_iso()
        proj_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(mem_path, norm)
        _save_project_config(proj_dir, cfg)

    return load_project_memory(
        clean_pid, root_cwd=root_cwd, projects_dir=projects_dir, home_dir=home_dir
    )


def render_project_memory_preamble(
    project_id: str,
    *,
    project_name: str = "",
    root_cwd: str | pathlib.Path | None = None,
    projects_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> str:
    """Render the injectable project-memory preamble, or ``""`` when empty."""
    state = load_project_memory(
        project_id, root_cwd=root_cwd, projects_dir=projects_dir, home_dir=home_dir
    )
    body = state["combined_content"].strip()
    if not body:
        return ""
    if project_name:
        header = f"[Project Memory — {project_name} ({state['project_id']})]"
    else:
        header = f"[Project Memory — {state['project_id']}]"
    return f"{header}\n{body}"
