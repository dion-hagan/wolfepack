#!/usr/bin/env python3
"""Bounded, split USER.md + MEMORY.md store with strict token budgets and
cross-provider fan-out sync for WolfePack.

Canonical files live in ``~/.wolfepack/memory/``:
  - ``USER.md``   (default cap: 500 tokens) — owner preferences, timezone, style
  - ``MEMORY.md`` (default cap: 800 tokens) — durable workspace/workflow facts
  - ``config.json``                         — token caps & sync metadata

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
