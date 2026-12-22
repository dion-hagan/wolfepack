#!/usr/bin/env python3
"""Bounded, split USER.md + MEMORY.md + RULES.md store with strict token budgets
and cross-provider fan-out sync for WolfePack.

Canonical files live in ``~/.wolfepack/memory/``:
  - ``USER.md``   (default cap: 500 tokens) — owner preferences, timezone, style
  - ``MEMORY.md`` (default cap: 800 tokens) — durable workspace/workflow facts
  - ``RULES.md``  (default cap: 400 tokens) — bounded standing-rules ledger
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
import subprocess
import threading
from typing import Any

DEFAULT_USER_BUDGET = 500
DEFAULT_MEMORY_BUDGET = 800
DEFAULT_RULES_BUDGET = 400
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

# Standing-rules ledger (``RULES.md``): a bounded, dated list of the user's
# standing preferences that survives compaction and shift rotation. Entries are
# capped in count and characters so the file can never grow into a transcript.
DEFAULT_RULES_MAX_ENTRIES = 25
DEFAULT_RULE_MAX_CHARS = 220

DEFAULT_RULES_TEMPLATE = (
    "# Standing Rules Ledger (User-Local, Bounded)\n\n"
    "<!-- Managed by WolfePack rules ledger. Edit via standing-rules skill or memory_store helpers. -->\n"
    "<!-- Format: - [YYYY-MM-DD] <concise standing rule or preference> -->\n"
)

# Kind -> shipped template filename + built-in fallback constant used by
# ``get_repo_default`` when ``templates/memory/<KIND>.md`` is missing.
_TEMPLATE_FILENAMES = {"user": "USER.md", "memory": "MEMORY.md", "rules": "RULES.md"}

_FALLBACK_TEMPLATES = {
    "user": DEFAULT_USER_TEMPLATE,
    "memory": DEFAULT_MEMORY_TEMPLATE,
    "rules": DEFAULT_RULES_TEMPLATE,
}

# Minimal clean header stubs left behind by ``reset_memory_doc(mode="clear")``:
# a valid bounded Markdown header, never a 0-byte file. Comment-only bodies so
# the rules-ledger parser reads a cleared document as zero entries.
CLEAR_TEMPLATES = {
    "user": "# User Profile (Cleared)\n\n<!-- No user preferences recorded yet. -->\n",
    "memory": "# Pack Memory (Cleared)\n\n<!-- No durable memory recorded yet. -->\n",
    "rules": "# Standing Rules Ledger (Cleared)\n\n<!-- No standing rules recorded yet. -->\n",
}

# Providers bounded memory can fan out to (explicit ``targets`` validation).
VALID_PROVIDERS = ("claude", "antigravity", "codex")

# First line of the rendered combined block. A provider file that starts with
# it and carries no managed markers is pure WolfePack auto-sync output and may
# be rewritten wholesale; anything else is user-owned and is preserved through
# the managed marker block instead (see ``sync_memory_to_providers``).
_AUTO_HEADER = "# WolfePack Bounded Memory (Auto-Synced)"

# Canonical checkout root for ``<wolfepack-path>`` rendering: this module lives
# at ``<repo>/packages/wolfeden/memory_store.py``.
DEFAULT_REPO_DIR = pathlib.Path(__file__).resolve().parent.parent.parent

# Repo-default memory templates shipped with the checkout (``templates/memory/``).
# ``get_repo_default`` seeds new installs from these files and falls back to the
# built-in ``DEFAULT_*_TEMPLATE`` constants when a file is missing.
DEFAULT_TEMPLATES_DIR = DEFAULT_REPO_DIR / "templates" / "memory"

# Generic ``<wolfepack-path>`` rendering patterns (mirror ``scripts/sync-skills.py``).
# Substitution order matters: Windows-backslash subpaths first, then the bare
# placeholder, then legacy hardcoded-checkout fallbacks for older or external
# templates. The negative lookahead on the legacy-root patterns keeps sibling
# checkouts such as ``C:/code/wolfepack-wt/<branch>`` untouched.
_WOLFEPACK_BACKSLASH_RE = re.compile(r"<wolfepack-path>\\([^\s\"'`<>|]+)")
_LEGACY_BACKSLASH_SUBPATH_RE = re.compile(r"(?i)C:\\code\\wolfepack\\([^\s\"'`<>|]+)")
_LEGACY_BACKSLASH_ROOT_RE = re.compile(r"(?i)C:\\code\\wolfepack(?![A-Za-z0-9_.-])")
_LEGACY_POSIX_ROOT_RE = re.compile(r"(?i)C:/code/wolfepack(?![A-Za-z0-9_.-])")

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
        "rules_budget": DEFAULT_RULES_BUDGET,
        "last_synced_at": None,
    }
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg["user_budget"] = _clamp_budget(raw.get("user_budget"), DEFAULT_USER_BUDGET)
                cfg["memory_budget"] = _clamp_budget(raw.get("memory_budget"), DEFAULT_MEMORY_BUDGET)
                cfg["rules_budget"] = _clamp_budget(raw.get("rules_budget"), DEFAULT_RULES_BUDGET)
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
    if k == "rules":
        return mem_dir / "RULES.md"
    raise ValueError(f"Unknown memory document kind: {kind!r} (expected 'user', 'memory' or 'rules')")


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


def get_repo_default(kind: str, *, templates_dir: pathlib.Path | None = None) -> str:
    """Normalized repo-default starter text for one memory document kind.

    Reads ``<templates_dir>/<KIND>.md`` (default: the checkout's
    ``templates/memory/`` directory) and falls back to the built-in
    :data:`DEFAULT_*_TEMPLATE` constant when the file is missing or unreadable.
    Raises ``ValueError`` for an unknown ``kind``.
    """
    k = (kind or "").strip().lower()
    if k not in _TEMPLATE_FILENAMES:
        raise ValueError(
            f"Unknown memory document kind: {kind!r} (expected 'user', 'memory' or 'rules')"
        )
    tdir = pathlib.Path(templates_dir) if templates_dir is not None else DEFAULT_TEMPLATES_DIR
    path = tdir / _TEMPLATE_FILENAMES[k]
    try:
        if path.is_file():
            return _normalize_text(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    return _normalize_text(_FALLBACK_TEMPLATES[k])


def get_clear_template(kind: str) -> str:
    """Minimal clean header stub for ``kind``, left behind by a Clear reset.

    Guarantees a cleared document is still a valid bounded Markdown header
    rather than a 0-byte file. Raises ``ValueError`` for an unknown ``kind``.
    """
    k = (kind or "").strip().lower()
    if k not in CLEAR_TEMPLATES:
        raise ValueError(
            f"Unknown memory document kind: {kind!r} (expected 'user', 'memory' or 'rules')"
        )
    return CLEAR_TEMPLATES[k]


def ensure_initialized(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
    templates_dir: pathlib.Path | None = None,
) -> pathlib.Path:
    """Create the canonical store (and any missing docs) without clobbering.

    Missing ``USER.md`` / ``MEMORY.md`` / ``RULES.md`` are seeded from the
    repo-default templates (:func:`get_repo_default`); existing files — including
    user-local overrides — are never touched.
    """
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    with _LOCK:
        base.mkdir(parents=True, exist_ok=True)
        for filename, kind in (
            ("USER.md", "user"),
            ("MEMORY.md", "memory"),
            ("RULES.md", "rules"),
        ):
            doc_p = base / filename
            if not doc_p.is_file():
                _atomic_write_text(doc_p, get_repo_default(kind, templates_dir=templates_dir))
        cfg_p = base / "config.json"
        if not cfg_p.is_file():
            _save_config(base, _load_config(base))
    return base


def get_memory_state(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
    initialize: bool = True,
    claude_home: pathlib.Path | None = None,
    gemini_config: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    targets: list[str] | tuple[str, ...] | None = None,
    all_targets: bool = False,
    repo_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Return USER.md, MEMORY.md and RULES.md contents, token budgets, and sync drift.

    ``initialize=False`` makes this a pure read: when the canonical directory
    or its files are missing, metrics are evaluated against the built-in default
    templates and nothing is created on disk (used by ``sync-memory.py
    --status`` / ``--check``).
    """
    if initialize:
        base = ensure_initialized(mem_dir, home_dir=home_dir)
    else:
        base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    with _LOCK:
        cfg = _load_config(base)
        user_path = base / "USER.md"
        mem_path = base / "MEMORY.md"
        rules_path = base / "RULES.md"
        user_fallback = "" if initialize else _normalize_text(DEFAULT_USER_TEMPLATE)
        mem_fallback = "" if initialize else _normalize_text(DEFAULT_MEMORY_TEMPLATE)
        rules_fallback = "" if initialize else _normalize_text(DEFAULT_RULES_TEMPLATE)
        user_text = (
            _normalize_text(user_path.read_text(encoding="utf-8"))
            if user_path.is_file()
            else user_fallback
        )
        mem_text = (
            _normalize_text(mem_path.read_text(encoding="utf-8"))
            if mem_path.is_file()
            else mem_fallback
        )
        rules_text = (
            _normalize_text(rules_path.read_text(encoding="utf-8"))
            if rules_path.is_file()
            else rules_fallback
        )

        user_m = _budget_metrics(user_text, cfg["user_budget"])
        mem_m = _budget_metrics(mem_text, cfg["memory_budget"])
        rules_m = _budget_metrics(rules_text, cfg["rules_budget"])
        sync_status = check_sync_status(
            base,
            home_dir=home_dir,
            claude_home=claude_home,
            gemini_config=gemini_config,
            codex_home=codex_home,
            targets=targets,
            all_targets=all_targets,
            repo_dir=repo_dir,
        )
        total_tokens = user_m["tokens"] + mem_m["tokens"] + rules_m["tokens"]
        total_budget = cfg["user_budget"] + cfg["memory_budget"] + cfg["rules_budget"]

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
            "rules": {
                "kind": "rules",
                "filename": "RULES.md",
                "path": str(rules_path),
                "exists": rules_path.is_file(),
                "content": rules_text,
                "entries": parse_rules_entries(rules_text),
                **rules_m,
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
    """Save USER.md, MEMORY.md or RULES.md enforcing its token budget unless force=True."""
    base = ensure_initialized(mem_dir, home_dir=home_dir)
    k = (kind or "").strip().lower()
    target = _doc_path(base, k)
    norm = _normalize_text(content)

    with _LOCK:
        cfg = _load_config(base)
        budget_key = {"user": "user_budget", "memory": "memory_budget", "rules": "rules_budget"}[k]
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
    rules_budget: int | None = None,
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
        if rules_budget is not None:
            cfg["rules_budget"] = _clamp_budget(rules_budget, cfg["rules_budget"])
        _save_config(base, cfg)
    return get_memory_state(base, home_dir=home_dir)


# ---------------------------------------------------------------------------
# Repo-default reset / defaults bundle
# ---------------------------------------------------------------------------

_RESET_KINDS = ("user", "memory", "rules")
_RESET_BUDGET_KEYS = {"user": "user_budget", "memory": "memory_budget", "rules": "rules_budget"}


def reset_memory_doc(
    kind: str,
    *,
    mode: str = "default",
    memory_dir: pathlib.Path | None = None,
    templates_dir: pathlib.Path | None = None,
    auto_sync: bool = False,
    home: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Reset ``RULES.md`` / ``USER.md`` / ``MEMORY.md`` to repo defaults or clean stubs.

    ``kind`` is ``"rules"``, ``"user"``, ``"memory"`` or ``"all"``; ``mode`` is
    ``"default"`` (repo-default starter template via :func:`get_repo_default`) or
    ``"clear"`` (minimal clean header stub via :func:`get_clear_template`).

    Every existing non-empty target document is snapshotted to
    ``<memory_dir>/backups/<KIND>-YYYYMMDDTHHMMSSZ.md`` before it is replaced.
    Configured token budgets are validated up front: when a target template
    would overflow its ``config.json`` cap, :class:`BudgetExceededError` is
    raised and nothing is written. ``home`` is the isolated home directory used
    for provider fan-out when ``auto_sync=True``. This function does not
    initialize missing sibling documents; it only touches the requested kinds.
    """
    k = (kind or "").strip().lower()
    if k not in ("rules", "user", "memory", "all"):
        raise ValueError(
            f"Unknown reset kind: {kind!r} (expected 'rules', 'user', 'memory' or 'all')"
        )
    m = (mode or "").strip().lower()
    if m not in ("default", "clear"):
        raise ValueError(f"Unknown reset mode: {mode!r} (expected 'default' or 'clear')")
    kinds = _RESET_KINDS if k == "all" else (k,)

    base = pathlib.Path(memory_dir) if memory_dir is not None else default_memory_dir(home)
    with _LOCK:
        cfg = _load_config(base)
        # Validate every target's budget before writing or backing anything up.
        planned: list[dict[str, Any]] = []
        for doc_kind in kinds:
            content = (
                get_repo_default(doc_kind, templates_dir=templates_dir)
                if m == "default"
                else get_clear_template(doc_kind)
            )
            tokens = estimate_tokens(content)
            cap = cfg[_RESET_BUDGET_KEYS[doc_kind]]
            if tokens > cap:
                raise BudgetExceededError(doc_kind, tokens, cap)
            planned.append({"kind": doc_kind, "content": content, "tokens": tokens, "cap": cap})

        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        reset_list: list[dict[str, Any]] = []
        backups: dict[str, str] = {}
        for item in planned:
            doc_kind = item["kind"]
            target = _doc_path(base, doc_kind)
            existing = _read_optional_text(target)
            if existing.strip():
                backup_dir = base / "backups"
                backup_path = backup_dir / f"{doc_kind.upper()}-{stamp}.md"
                suffix = 1
                while backup_path.exists():
                    backup_path = backup_dir / f"{doc_kind.upper()}-{stamp}-{suffix}.md"
                    suffix += 1
                _atomic_write_text(backup_path, existing)
                backups[doc_kind] = str(backup_path)
            _atomic_write_text(target, item["content"])
            reset_list.append(
                {
                    "kind": doc_kind,
                    "path": str(target),
                    "tokens": item["tokens"],
                    "budget": item["cap"],
                    "backed_up": doc_kind in backups,
                }
            )

    sync_result: dict[str, Any] | None = None
    if auto_sync:
        sync_result = sync_memory_to_providers(base, home_dir=home)
    return {
        "ok": True,
        "mode": m,
        "reset": reset_list,
        "backups": backups,
        "sync": sync_result,
        "memory_dir": str(base),
    }


def get_defaults_bundle(
    *,
    memory_dir: pathlib.Path | None = None,
    templates_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Per-kind repo-default vs current comparison for the memory UI.

    Returns ``{kind: {"default_content", "default_tokens", "current_content",
    "current_tokens", "matches_default"}}`` for ``user`` / ``memory`` / ``rules``.
    Pure read: never creates the canonical directory or any file.
    """
    base = pathlib.Path(memory_dir) if memory_dir is not None else default_memory_dir()
    bundle: dict[str, Any] = {}
    with _LOCK:
        for doc_kind in _RESET_KINDS:
            default_content = get_repo_default(doc_kind, templates_dir=templates_dir)
            current_content = _read_optional_text(_doc_path(base, doc_kind))
            bundle[doc_kind] = {
                "default_content": default_content,
                "default_tokens": estimate_tokens(default_content),
                "current_content": current_content,
                "current_tokens": estimate_tokens(current_content),
                "matches_default": current_content.strip() == default_content.strip(),
            }
    return bundle


# ---------------------------------------------------------------------------
# Standing rules ledger (RULES.md)
#
# A bounded, dated list of the user's standing preferences. Parsing and
# rendering are deterministic and stdlib-only so the ledger can be excerpted
# for prompt injection, fanned out to providers, and re-rendered on every
# upsert without ever growing into a transcript.
# ---------------------------------------------------------------------------

_RULES_BULLET_RE = re.compile(r"^[-*]\s+(.*)$")
_RULES_DATE_PREFIX_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2})\]\s*")
_RULES_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_RULES_DATE_STRICT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BOLD_TAG_RE = re.compile(r"^\*\*([^*]+)\*\*\s*:")
_USER_RULES_HEADING_RE = re.compile(
    r"(?im)^##\s+(?:rules\s+ledger|standing\s+rules|standing\s+preferences|preferences)\b.*$"
)


def _normalize_rule_key(text: str) -> str:
    """Comparison key: lowercase, single-spaced, trailing punctuation stripped."""
    key = re.sub(r"\s+", " ", str(text or "").strip().lower())
    return key.rstrip(".!?;:")


def _extract_bold_tag(text: str) -> str:
    """Lowercased leading ``**Tag**`` of a rule line, or ``""`` when absent."""
    m = _BOLD_TAG_RE.match(str(text or "").strip())
    return m.group(1).strip().lower() if m else ""


def parse_rules_entries(text: str) -> list[dict[str, str]]:
    """Parse RULES.md-style bullet lines into ``{"date", "rule", "raw"}`` dicts.

    Headings, blank lines and HTML comments are ignored, as are empty or
    punctuation-only bullets. ``date`` is ``YYYY-MM-DD`` when the bullet
    carries a ``[YYYY-MM-DD]`` prefix, else ``""``; ``raw`` is the normalized
    ``- [date] rule`` / ``- rule`` rendering.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    cleaned = _RULES_COMMENT_RE.sub(" ", text)
    entries: list[dict[str, str]] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        m = _RULES_BULLET_RE.match(line)
        if not m:
            continue
        body = m.group(1).strip()
        date = ""
        dm = _RULES_DATE_PREFIX_RE.match(body)
        if dm:
            date = dm.group(1)
            body = body[dm.end():].strip()
        if not body or not re.search(r"[A-Za-z0-9]", body):
            continue
        raw = f"- [{date}] {body}" if date else f"- {body}"
        entries.append({"date": date, "rule": body, "raw": raw})
    return entries


_USER_TEMPLATE_PLACEHOLDER_KEYS = frozenset(
    _normalize_rule_key(e["rule"]) for e in parse_rules_entries(DEFAULT_USER_TEMPLATE)
)


def _user_rules_section(user_text: str) -> str | None:
    """Text of USER.md's dedicated rules section, or ``None`` when absent.

    The section starts at a ``## Rules Ledger`` / ``## Standing Rules`` /
    ``## Standing Preferences`` / ``## Preferences`` heading and runs to the
    next ``##`` heading (or EOF).
    """
    m = _USER_RULES_HEADING_RE.search(user_text)
    if not m:
        return None
    rest = user_text[m.end():]
    stop = re.search(r"(?im)^##\s", rest)
    if stop:
        rest = rest[: stop.start()]
    return rest


def extract_user_rules_entries(user_text: str) -> list[dict[str, str]]:
    """Standing-rule entries already recorded in ``USER.md``, or ``[]``.

    The untouched :data:`DEFAULT_USER_TEMPLATE` yields nothing. A dedicated
    rules heading is parsed first (bullet lines and non-empty plain lines);
    with no such heading every non-template bullet in the file is parsed.
    """
    if not isinstance(user_text, str):
        return []
    norm = _normalize_text(user_text)
    if not norm.strip() or norm.strip() == _normalize_text(DEFAULT_USER_TEMPLATE).strip():
        return []
    section = _user_rules_section(norm)
    text = section if section is not None else norm
    cleaned = _RULES_COMMENT_RE.sub(" ", text)
    entries: list[dict[str, str]] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if _RULES_BULLET_RE.match(line):
            entries.extend(parse_rules_entries(line))
        elif section is not None and re.search(r"[A-Za-z0-9]", line):
            # A plain prose line inside the dedicated section still reads as
            # one rule; elsewhere only bullet lines qualify.
            entries.append({"date": "", "rule": line, "raw": f"- {line}"})
    return [
        e for e in entries
        if _normalize_rule_key(e["rule"]) not in _USER_TEMPLATE_PLACEHOLDER_KEYS
    ]


def _read_optional_text(path: pathlib.Path) -> str:
    """Normalized text of an existing file, or ``""`` (pure read, never writes)."""
    try:
        if path.is_file():
            return _normalize_text(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    return ""


def read_rules_ledger(
    mem_dir: pathlib.Path | None = None, *, home_dir: pathlib.Path | None = None
) -> dict[str, Any]:
    """Pure read of the ``RULES.md`` + ``USER.md`` standing-rules ledger.

    Never creates the canonical directory or any file. ``entries`` are the
    ``RULES.md`` bullets, ``user_rules_entries`` the standing rules/preferences
    already recorded in ``USER.md``; ``tokens`` / ``budget`` / ``status``
    measure ``RULES.md`` against ``rules_budget``.
    """
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    rules_p = base / "RULES.md"
    rules_text = _read_optional_text(rules_p)
    user_text = _read_optional_text(base / "USER.md")
    cfg = _load_config(base)
    m = _budget_metrics(rules_text, cfg["rules_budget"])
    return {
        "memory_dir": str(base),
        "path": str(rules_p),
        "exists": rules_p.is_file(),
        "content": rules_text,
        "entries": parse_rules_entries(rules_text),
        "user_rules_entries": extract_user_rules_entries(user_text),
        "tokens": m["tokens"],
        "budget": m["budget"],
        "status": m["status"],
    }


def _rules_header(text: str) -> str:
    """Leading heading/comment lines of a rules document (before first bullet).

    Falls back to the :data:`DEFAULT_RULES_TEMPLATE` header when the file
    carries no header lines of its own, so a rendered ledger always keeps its
    identifying title.
    """
    header: list[str] = []
    for line in _normalize_text(text).splitlines():
        if _RULES_BULLET_RE.match(line.strip()):
            break
        header.append(line)
    return "\n".join(header)


def _render_rules_doc(header: str, entries: list[dict[str, str]]) -> str:
    """Header lines followed by one ``- [date] rule`` bullet per entry."""
    bullets = "\n".join(
        f"- [{e['date']}] {e['rule']}" if e["date"] else f"- {e['rule']}"
        for e in entries
    )
    header = (header or "").rstrip("\n")
    if not header:
        return (bullets + "\n") if bullets else ""
    return header + "\n" + ((bullets + "\n") if bullets else "")


def upsert_rule_entry(
    rule: str,
    *,
    date: str | None = None,
    match: str | None = None,
    max_entries: int = DEFAULT_RULES_MAX_ENTRIES,
    max_rule_chars: int = DEFAULT_RULE_MAX_CHARS,
    force: bool = False,
    auto_sync: bool = False,
    mem_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Add or update one dated rule in ``RULES.md``, then enforce the budget.

    ``rule`` is normalized to a single line; an accidental leading bullet or
    ``[YYYY-MM-DD]`` prefix is stripped before it is clipped to
    ``max_rule_chars``. An existing entry is replaced in place (extras dropped)
    when ``match`` hits it, when both sides carry the same ``**Tag**:`` prefix,
    or when the normalized rule text is equal; otherwise the rule is appended.
    The ledger is capped at ``max_entries`` (oldest dropped from the front).
    Raises ``ValueError`` on an empty rule or bad date and
    ``BudgetExceededError`` when the render passes ``rules_budget`` unless
    ``force=True``.
    """
    cleaned = " ".join(str(rule or "").split())
    bullet = _RULES_BULLET_RE.match(cleaned)
    if bullet:
        cleaned = bullet.group(1).strip()
    date_m = _RULES_DATE_PREFIX_RE.match(cleaned)
    if date_m:
        cleaned = cleaned[date_m.end():].strip()
    if not cleaned:
        raise ValueError("Rule text is empty after normalization; nothing to record.")

    try:
        limit = max(20, int(max_rule_chars))
    except (TypeError, ValueError):
        limit = DEFAULT_RULE_MAX_CHARS
    if len(cleaned) > limit:
        cut = cleaned[: limit - 3]
        space = cut.rfind(" ")
        if space > 0:
            cut = cut[:space]
        cleaned = cut.rstrip() + "..."

    if date is None:
        date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    else:
        date = str(date).strip()
        if not _RULES_DATE_STRICT_RE.match(date):
            raise ValueError(f"Invalid rule date: {date!r} (expected YYYY-MM-DD)")
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            raise ValueError(f"Invalid rule date: {date!r} (not a real calendar date)")

    try:
        cap = max(1, int(max_entries))
    except (TypeError, ValueError):
        cap = DEFAULT_RULES_MAX_ENTRIES

    base = ensure_initialized(mem_dir, home_dir=home_dir)
    rules_p = base / "RULES.md"
    new_entry = {"date": date, "rule": cleaned, "raw": f"- [{date}] {cleaned}"}
    match_key = str(match or "").strip().lower()
    new_tag = _extract_bold_tag(cleaned)

    with _LOCK:
        cfg = _load_config(base)
        existing_text = _read_optional_text(rules_p)
        entries = parse_rules_entries(existing_text)

        def _matches(entry: dict[str, str]) -> bool:
            entry_tag = _extract_bold_tag(entry["rule"])
            if match_key and (match_key in entry["rule"].lower() or match_key == entry_tag):
                return True
            if new_tag and new_tag == entry_tag:
                return True
            return _normalize_rule_key(entry["rule"]) == _normalize_rule_key(cleaned)

        hit = [i for i, e in enumerate(entries) if _matches(e)]
        if hit:
            action = "updated"
            drop = set(hit)
            entries = [e for i, e in enumerate(entries) if i not in drop]
            entries.insert(hit[0], new_entry)
        else:
            action = "added"
            entries.append(new_entry)

        trimmed_count = 0
        if len(entries) > cap:
            trimmed_count = len(entries) - cap
            entries = entries[trimmed_count:]

        header = _rules_header(existing_text)
        if not header.strip():
            header = _rules_header(DEFAULT_RULES_TEMPLATE)
        rendered = _render_rules_doc(header, entries)
        budget = cfg["rules_budget"]
        metrics = _budget_metrics(rendered, budget)
        if metrics["tokens"] > budget and not force:
            raise BudgetExceededError("rules", metrics["tokens"], budget)
        _atomic_write_text(rules_p, rendered)

    if auto_sync:
        sync_memory_to_providers(base, home_dir=home_dir)

    return {
        "ok": True,
        "action": action,
        "entry": new_entry,
        "entries": entries,
        "trimmed_count": trimmed_count,
        "path": str(rules_p),
        **metrics,
    }


def remove_rule_entry(
    match: str,
    *,
    auto_sync: bool = False,
    mem_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Drop every ``RULES.md`` entry whose tag, key or text hits ``match``.

    Matching: the match equals an entry's bold tag, equals its normalized rule
    key, or appears (case-insensitively) inside its rule text. A missing
    ``RULES.md`` is a no-op (``removed_count: 0``); the file is rewritten only
    when something was removed.
    """
    key = str(match or "").strip()
    if not key:
        raise ValueError("remove_rule_entry requires a non-empty match string.")
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    rules_p = base / "RULES.md"
    match_lower = key.lower()
    match_norm = _normalize_rule_key(key)
    with _LOCK:
        if not rules_p.is_file():
            return {"ok": True, "removed_count": 0, "entries": [], "path": str(rules_p)}
        existing_text = _read_optional_text(rules_p)
        kept: list[dict[str, str]] = []
        removed_count = 0
        for entry in parse_rules_entries(existing_text):
            tag = _extract_bold_tag(entry["rule"])
            if (
                match_lower == tag
                or _normalize_rule_key(entry["rule"]) == match_norm
                or match_lower in entry["rule"].lower()
            ):
                removed_count += 1
                continue
            kept.append(entry)
        if removed_count > 0:
            header = _rules_header(existing_text)
            if not header.strip():
                header = _rules_header(DEFAULT_RULES_TEMPLATE)
            _atomic_write_text(rules_p, _render_rules_doc(header, kept))
    if auto_sync:
        sync_memory_to_providers(base, home_dir=home_dir)
    return {
        "ok": True,
        "removed_count": removed_count,
        "entries": kept,
        "path": str(rules_p),
    }


def _pack_rule_lines(lines: list[str], limit: int) -> list[str]:
    """Greedily add whole lines while the joined text fits ``limit``."""
    out: list[str] = []
    total = 0
    for line in lines:
        need = len(line) + (1 if out else 0)
        if total + need <= limit:
            out.append(line)
            total += need
        else:
            break
    return out


def extract_rules_excerpt_from_texts(
    rules_text: str, user_text: str = "", *, max_chars: int = 550
) -> str:
    """Compact, deterministic standing-rules excerpt for prompt injection.

    ``RULES.md`` entries come first, then ``USER.md`` entries not already
    covered (deduplicated by normalized rule key). Whole bullet lines are
    packed while they fit ``max_chars`` (clamped to at least 40); when
    anything is dropped the excerpt ends with ``...`` and never exceeds the
    cap. ``""`` when the ledger and USER.md carry no rules.
    """
    try:
        limit = max(40, int(max_chars))
    except (TypeError, ValueError):
        limit = 550
    entries = parse_rules_entries(rules_text if isinstance(rules_text, str) else "")
    seen = {_normalize_rule_key(e["rule"]) for e in entries}
    for entry in extract_user_rules_entries(user_text if isinstance(user_text, str) else ""):
        key = _normalize_rule_key(entry["rule"])
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    if not entries:
        return ""
    lines = [
        f"- [{e['date']}] {e['rule']}" if e["date"] else f"- {e['rule']}"
        for e in entries
    ]
    picked = _pack_rule_lines(lines, limit)
    if len(picked) == len(lines):
        return "\n".join(picked)
    if not picked:
        # Even the first rule outruns the whole excerpt budget: hard-clip it.
        head = lines[0][: limit - 3]
        space = head.rfind(" ")
        if space > 0:
            head = head[:space]
        return head.rstrip() + "..."
    # Something was dropped: re-pack with room for the trailing marker.
    room = limit - 3
    packed = _pack_rule_lines(lines, room)
    if not packed:
        head = lines[0][:room]
        space = head.rfind(" ")
        if space > 0:
            head = head[:space]
        return head.rstrip() + "..."
    text = "\n".join(packed)
    if len(text) > room:
        cut = text[:room]
        newline = cut.rfind("\n")
        if newline > 0:
            cut = cut[:newline]
        text = cut.rstrip()
    return text + "..."


def render_rules_ledger_excerpt(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
    max_chars: int = 550,
) -> str:
    """Excerpt of the on-disk ``RULES.md`` + ``USER.md`` ledger, or ``""``.

    Pure read: never creates the canonical directory or any file, so it is
    safe for prompt-injection paths and status-style inspection.
    """
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    rules_text = _read_optional_text(base / "RULES.md")
    user_text = _read_optional_text(base / "USER.md")
    return extract_rules_excerpt_from_texts(rules_text, user_text, max_chars=max_chars)


def resolve_canonical_repo_root(repo_dir: pathlib.Path) -> pathlib.Path:
    """Return the canonical main checkout root for ``repo_dir``.

    Rendered memory paths must point at one stable checkout. When ``repo_dir``
    is a linked git worktree, ``git rev-parse --git-common-dir`` resolves to
    the main checkout's ``.git`` directory and its parent is the canonical
    root. Outside git (plain temp dirs, non-checkout directories) ``repo_dir``
    itself is returned unchanged. Mirrors ``scripts/sync-skills.py``.
    """
    resolved = pathlib.Path(repo_dir).resolve()
    # In a main checkout ``.git`` is a directory; in a linked worktree it is a
    # file containing ``gitdir: ...``. ``.exists()`` is True for both, while a
    # non-git directory has no ``.git`` entry at all and is returned as-is.
    if not (resolved / ".git").exists():
        return resolved
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": 5,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--git-common-dir"],
            **run_kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return resolved
    if proc.returncode == 0:
        raw = proc.stdout.strip()
        if raw:
            common = pathlib.Path(raw)
            if not common.is_absolute():
                common = (resolved / common).resolve()
            else:
                common = common.resolve()
            if common.name == ".git" and common.parent.is_dir():
                return common.parent
    return resolved


def render_memory_paths(text: str, repo_dir: pathlib.Path | None = None) -> str:
    """Substitute ``<wolfepack-path>`` placeholders and legacy checkout literals.

    Mirrors ``scripts/sync-skills.py::_render_text``: any ``<wolfepack-path>``
    occurrence (bare, forward-slash, or Windows-backslash form) resolves
    against the canonical main checkout root of ``repo_dir`` (falling back to
    :data:`DEFAULT_REPO_DIR` when no ``repo_dir`` is given), so memory content
    never scatters paths across every checkout on the machine. Legacy hardcoded
    ``C:\\code\\wolfepack`` literals fall back to the same checkout; sibling
    checkouts such as ``C:/code/wolfepack-wt/<branch>`` are never rewritten.

    When ``repo_dir`` is ``None`` and the text holds no ``<wolfepack-path>``
    token, the text is returned untouched so plain memory content never
    depends on a checkout location.
    """
    if repo_dir is None and "<wolfepack-path>" not in text:
        return text
    target = resolve_canonical_repo_root(
        pathlib.Path(repo_dir) if repo_dir is not None else DEFAULT_REPO_DIR
    )
    posix_repo = target.as_posix()
    native_repo = str(target)

    def _join_native(match: re.Match) -> str:
        # Function replacements keep backslashes in the rendered path literal:
        # a plain string replacement would treat ``\1`` / ``\g<...>`` inside
        # the replacement as regex escapes.
        parts = [part for part in match.group(1).split("\\") if part]
        return str(target.joinpath(*parts))

    out = _WOLFEPACK_BACKSLASH_RE.sub(_join_native, text)
    out = out.replace("<wolfepack-path>", posix_repo)
    out = _LEGACY_BACKSLASH_SUBPATH_RE.sub(_join_native, out)
    out = _LEGACY_BACKSLASH_ROOT_RE.sub(lambda _m: native_repo, out)
    out = _LEGACY_POSIX_ROOT_RE.sub(lambda _m: posix_repo, out)
    return out


def render_combined_memory(
    mem_dir: pathlib.Path, *, repo_dir: pathlib.Path | None = None
) -> str:
    """Render a deterministic, cache-friendly combined USER + MEMORY + RULES block.

    ``USER.md`` / ``MEMORY.md`` / ``RULES.md`` that do not exist on disk yet fall
    back to the built-in default templates, so ``--dry-run`` and ``--check``
    render cleanly on a fresh home without creating any files. When ``repo_dir``
    is given (or the rendered text contains a ``<wolfepack-path>`` token),
    placeholders and legacy checkout literals are substituted via
    :func:`render_memory_paths`.
    """
    user_p = pathlib.Path(mem_dir) / "USER.md"
    mem_p = pathlib.Path(mem_dir) / "MEMORY.md"
    rules_p = pathlib.Path(mem_dir) / "RULES.md"
    user_text = (
        _normalize_text(user_p.read_text(encoding="utf-8")).strip()
        if user_p.is_file()
        else DEFAULT_USER_TEMPLATE.strip()
    )
    mem_text = (
        _normalize_text(mem_p.read_text(encoding="utf-8")).strip()
        if mem_p.is_file()
        else DEFAULT_MEMORY_TEMPLATE.strip()
    )
    rules_text = (
        _normalize_text(rules_p.read_text(encoding="utf-8")).strip()
        if rules_p.is_file()
        else DEFAULT_RULES_TEMPLATE.strip()
    )
    sections = [
        _AUTO_HEADER,
        "",
        "<!-- Managed by WolfePack memory_store. Edit ~/.wolfepack/memory/USER.md, MEMORY.md, and RULES.md -->",
        "",
        "## User Profile (`USER.md`)",
        "",
        user_text or "_(empty)_",
        "",
        "## Durable Memory (`MEMORY.md`)",
        "",
        mem_text or "_(empty)_",
        "",
        "## Standing Rules Ledger (`RULES.md`)",
        "",
        rules_text or "_(empty)_",
        "",
    ]
    text = "\n".join(sections)
    return render_memory_paths(text, repo_dir)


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
        # A replacement *function* keeps backslashes in Windows paths literal:
        # a plain string replacement would treat ``\1`` / ``\g<...>`` as escapes.
        return pattern.sub(lambda _m: wrapped, norm_existing, count=1)
    if MARKER_START in norm_existing:
        # Orphaned start marker with no matching end marker: replace up to the
        # next WolfePack managed marker (if any) or EOF, so sibling blocks such
        # as WOLFE_STANDING_RULES inside ~/.codex/AGENTS.md are never consumed.
        orphan_pat = re.compile(
            re.escape(MARKER_START) + r".*?(?=(?:\n<!-- WOLFE_)|\Z)",
            re.DOTALL,
        )
        return orphan_pat.sub(lambda _m: wrapped.rstrip("\n"), norm_existing, count=1)
    if not norm_existing.strip():
        return wrapped
    return norm_existing.rstrip() + "\n\n" + wrapped


def _resolve_provider_dir(
    explicit: pathlib.Path | None,
    env_name: str,
    home_dir: pathlib.Path | None,
    fallback: pathlib.Path,
) -> pathlib.Path:
    """Explicit override > env var (only when no ``home_dir`` override) > home default."""
    if explicit is not None:
        return pathlib.Path(explicit).expanduser()
    if home_dir is None:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return pathlib.Path(env_val).expanduser()
    return fallback


def _provider_targets(
    home_dir: pathlib.Path | None = None,
    *,
    claude_home: pathlib.Path | None = None,
    gemini_config: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    targets: list[str] | tuple[str, ...] | None = None,
    all_targets: bool = False,
) -> list[dict[str, Any]]:
    """Resolve the fan-out targets (path + active flag) for bounded memory.

    Explicit keyword overrides (``claude_home`` / ``gemini_config`` /
    ``codex_home``) win over the ``CLAUDE_HOME`` / ``GEMINI_CONFIG_DIR`` /
    ``CODEX_HOME`` environment variables, which are only consulted when no
    ``home_dir`` override is given. ``targets`` (comma-separated items
    accepted) selects providers explicitly and raises ``ValueError`` on an
    unknown name; otherwise claude is always active, antigravity and codex
    activate when their directories (or an explicit override) exist, and
    ``all_targets`` forces every provider on.
    """
    home = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()
    resolved_claude = _resolve_provider_dir(claude_home, "CLAUDE_HOME", home_dir, home / ".claude")
    resolved_gemini = _resolve_provider_dir(
        gemini_config, "GEMINI_CONFIG_DIR", home_dir, home / ".gemini" / "config"
    )
    resolved_codex = _resolve_provider_dir(codex_home, "CODEX_HOME", home_dir, home / ".codex")

    selected: list[str] | None = None
    if targets:
        selected = []
        for raw in targets:
            for part in str(raw).split(","):
                tname = part.strip().lower()
                if not tname:
                    continue
                if tname not in VALID_PROVIDERS:
                    raise ValueError(
                        f"Unknown target '{tname}'. Expected one of: {', '.join(VALID_PROVIDERS)}"
                    )
                if tname not in selected:
                    selected.append(tname)

    if selected is not None:
        claude_active = "claude" in selected
        agy_active = "antigravity" in selected
        codex_active = "codex" in selected
    else:
        claude_active = True
        agy_active = bool(
            all_targets
            or gemini_config is not None
            or resolved_gemini.is_dir()
            or resolved_gemini.parent.is_dir()
        )
        codex_active = bool(all_targets or codex_home is not None or resolved_codex.is_dir())

    provider_targets: list[dict[str, Any]] = [
        {
            "provider": "claude",
            "mode": "file",
            "path": resolved_claude / "rules" / "wolfepack-memory.md",
            "active": claude_active,
        },
        {
            "provider": "antigravity",
            "mode": "file",
            "path": resolved_gemini / "plugins" / "wolfepack" / "rules" / "MEMORY.md",
            "active": agy_active,
        },
        {
            "provider": "codex",
            "mode": "block",
            "path": resolved_codex / "AGENTS.md",
            "active": codex_active,
        },
    ]
    return provider_targets


def check_sync_status(
    mem_dir: pathlib.Path | None = None,
    *,
    home_dir: pathlib.Path | None = None,
    claude_home: pathlib.Path | None = None,
    gemini_config: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    targets: list[str] | tuple[str, ...] | None = None,
    all_targets: bool = False,
    repo_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Check whether Claude, Antigravity, and Codex are in sync with canonical memory.

    Pure read: never creates or writes anything on disk.
    """
    base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    rendered = render_combined_memory(base, repo_dir=repo_dir)
    expected_hash = _sha256_text(rendered.strip())
    providers: list[dict[str, Any]] = []
    any_drift = False

    for t in _provider_targets(
        home_dir,
        claude_home=claude_home,
        gemini_config=gemini_config,
        codex_home=codex_home,
        targets=targets,
        all_targets=all_targets,
    ):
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
        if t["mode"] == "block" or MARKER_START in existing:
            # Codex files and user-annotated file targets are compared on the
            # managed block alone, so surrounding user content never reads as drift.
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
    claude_home: pathlib.Path | None = None,
    gemini_config: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    targets: list[str] | tuple[str, ...] | None = None,
    all_targets: bool = False,
    repo_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Fan out canonical USER.md + MEMORY.md to Claude, Antigravity, and Codex.

    Non-destructive on every provider: block-mode targets (Codex) always merge
    through the managed marker block, and file-mode targets (Claude,
    Antigravity) keep all user-owned content by upserting the same managed
    block whenever the file exists with annotations or foreign content. Only a
    missing file or a pure auto-synced WolfePack file is rewritten wholesale.

    ``dry_run=True`` is fully non-mutating: the canonical directory is resolved
    but never created, the render falls back to the built-in templates when the
    files are missing, and nothing is written anywhere.
    """
    if dry_run:
        base = pathlib.Path(mem_dir) if mem_dir is not None else default_memory_dir(home_dir)
    else:
        base = ensure_initialized(mem_dir, home_dir=home_dir)
    with _LOCK:
        rendered = render_combined_memory(base, repo_dir=repo_dir)
        written: list[dict[str, Any]] = []
        for t in _provider_targets(
            home_dir,
            claude_home=claude_home,
            gemini_config=gemini_config,
            codex_home=codex_home,
            targets=targets,
            all_targets=all_targets,
        ):
            if not t["active"]:
                continue
            path: pathlib.Path = t["path"]
            write_mode = t["mode"]
            if t["mode"] == "block":
                existing = path.read_text(encoding="utf-8") if path.is_file() else ""
                new_content = _upsert_managed_block(existing, rendered)
            elif path.is_file():
                existing = _normalize_text(path.read_text(encoding="utf-8"))
                if MARKER_START in existing or (
                    existing.strip() and not existing.lstrip().startswith(_AUTO_HEADER)
                ):
                    # User-owned or already-annotated file: preserve everything
                    # outside the managed block instead of replacing it.
                    new_content = _upsert_managed_block(existing, rendered)
                    write_mode = "block"
                else:
                    # Missing-or-pure-auto-synced WolfePack file: rewrite wholesale.
                    new_content = rendered
            else:
                new_content = rendered
            if not dry_run:
                _atomic_write_text(path, new_content)
            written.append(
                {
                    "provider": t["provider"],
                    "path": str(path),
                    "mode": write_mode,
                    "written": not dry_run,
                }
            )
        if not dry_run:
            cfg = _load_config(base)
            cfg["last_synced_at"] = _utc_now_iso()
            _save_config(base, cfg)

        status = check_sync_status(
            base,
            home_dir=home_dir,
            claude_home=claude_home,
            gemini_config=gemini_config,
            codex_home=codex_home,
            targets=targets,
            all_targets=all_targets,
            repo_dir=repo_dir,
        )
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
