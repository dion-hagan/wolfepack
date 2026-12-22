"""HTTP route layer for Repo-Default Memory Templates & Reset (wp-36c.3 Phase 2).

Stdlib only, and it never imports ``server`` (that is passed lazily as ``srv``),
mirroring ``channels_routes.py`` / ``beads_attachments_routes.py`` / ``task_recovery.py``.
Every handler follows the module convention::

    handle_*(handler, path, parts, query|payload, *, srv=None) -> bool

returning ``True`` when the path shape matched and a response was sent, and
``False`` so ``server.py`` can fall through to its own routing.

All storage, backup and budget logic lives in ``memory_store.py`` (wp-36c.3
Phase 1); this module only does demo/auth -> shape parse -> store call -> HTTP
mapping:

* ``GET /api/memory/defaults`` returns the per-kind repo-default vs current
  comparison (``memory_store.get_defaults_bundle``): ``default_content`` /
  ``default_tokens`` / ``current_content`` / ``current_tokens`` /
  ``matches_default`` for ``user`` / ``memory`` / ``rules``. Pure read — never
  creates the canonical directory or any file — and, like the existing
  ``GET /api/memory`` read, needs no credentials and is served in demo mode too.
* ``POST /api/memory/reset`` resets or clears one or all memory documents via
  ``memory_store.reset_memory_doc``, snapshotting every non-empty target to
  ``<memory_dir>/backups/<KIND>-YYYYMMDDTHHMMSSZ.md`` first. It is a Tier-3
  human-only mutation: demo mode -> 403, unauthenticated -> 401, agent/Alpha/Pup
  bearer token -> 403 ``human_approval_required``, missing ``confirm=true`` ->
  400 ``confirm_required``, unknown ``kind``/``mode`` or a budget overrun ->
  400. A successful reset answers ``200 {**result, "state": <memory state>}``.

The store module is resolved per request as ``getattr(srv, "_memory", None) or
_memory`` so a test (or a future injected store) that monkeypatches
``server._memory`` is honoured without this module holding a stale reference.
"""

from __future__ import annotations

import memory_store as _memory

__all__ = [
    "handle_memory_get",
    "handle_memory_post",
]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _resolve_memory_module(srv):
    """The memory store to use: a ``srv._memory`` override, else this import.

    Lets a test (or a future injected store) redirect every read/write without
    this module caching a stale module reference.
    """
    return getattr(srv, "_memory", None) or _memory


def _is_defaults_shape(parts) -> bool:
    """True for exactly ``api/memory/defaults``."""
    return len(parts) == 3 and [str(p) for p in parts] == ["api", "memory", "defaults"]


def _is_reset_shape(parts) -> bool:
    """True for exactly ``api/memory/reset``."""
    return len(parts) == 3 and [str(p) for p in parts] == ["api", "memory", "reset"]


def _send_reset_error(handler, exc: BaseException) -> None:
    """Map a ``reset_memory_doc`` failure onto a 400 with a discriminating code.

    ``BudgetExceededError`` (a ``ValueError`` subclass) and unknown ``kind`` /
    ``mode`` are both caller errors and answered ``400``; the code tells the UI
    which one so it can point at the offending document. Anything unexpected is
    a ``500``.
    """
    if isinstance(exc, _memory.BudgetExceededError):
        handler._json(400, {
            "ok": False,
            "error": str(exc),
            "code": "budget_exceeded",
            "kind": exc.kind,
            "tokens": exc.tokens,
            "budget": exc.budget,
            "overflow": exc.overflow,
        })
    elif isinstance(exc, (ValueError, OSError)):
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_reset"})
    else:
        handler._json(500, {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "code": "memory_reset_failed",
        })


# ---------------------------------------------------------------------------
# GET /api/memory/defaults
# ---------------------------------------------------------------------------


def handle_memory_get(handler, path: str, parts: list, query: dict, *, srv=None) -> bool:
    """Handle ``GET /api/memory/defaults`` (repo-default vs current per kind).

    Read-only and safe in demo mode: the bundle is the same comparison the
    memory editor renders, and the twin ``GET /api/memory`` read is likewise
    unauthenticated.
    """
    if not _is_defaults_shape(parts):
        return False
    mem_mod = _resolve_memory_module(srv)
    handler._json(200, {"ok": True, "defaults": mem_mod.get_defaults_bundle()})
    return True


# ---------------------------------------------------------------------------
# POST /api/memory/reset
# ---------------------------------------------------------------------------


def handle_memory_post(handler, path: str, parts: list, *, srv=None) -> bool:
    """Handle ``POST /api/memory/reset`` (reset/clear one or all memory docs).

    Ordering mirrors the other Tier-3 mutations in ``server.py``: demo mode is
    refused first (draining the unread body), then the human-only gate, then the
    JSON body is read and validated. The reset itself is delegated to
    ``memory_store.reset_memory_doc`` which validates budgets before writing and
    snapshots each replaced document into ``backups/``.

    ``sync`` defaults to ``True`` so the provider mirrors (Claude Code,
    Antigravity, Codex) stay aligned with the canonical ``~/.wolfepack/memory/``
    ledger immediately after a Human-confirmed reset (matching
    ``scripts/sync-memory.py``; pass ``"sync": false`` to skip fan-out). The
    ``state`` field in the ``200`` response calls ``get_memory_state()``, which
    initializes any missing sibling documents if absent.
    """
    if not _is_reset_shape(parts):
        return False
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {"ok": False, "error": "Memory reset is disabled in demo mode"})
        return True
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Resetting or clearing user memory documents requires Human/CEO approval",
        drain_body=True,
    )
    if caller is None:
        return True
    try:
        body = handler._read_json_body(max_bytes=100_000)
    except (ValueError, UnicodeDecodeError):
        handler._json(400, {"ok": False, "error": "invalid JSON body"})
        return True
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "JSON body must be an object"})
        return True
    if body.get("confirm") is not True:
        handler._json(400, {
            "ok": False,
            "error": "confirm=true is required to reset or clear memory documents",
            "code": "confirm_required",
        })
        return True
    kind = str(body.get("kind") or "").strip().lower()
    mode = str(body.get("mode") or "default").strip().lower()
    auto_sync = bool(body.get("sync", True))
    mem_mod = _resolve_memory_module(srv)
    try:
        result = mem_mod.reset_memory_doc(kind, mode=mode, auto_sync=auto_sync)
    except Exception as exc:
        _send_reset_error(handler, exc)
        return True
    handler._json(200, {"ok": True, **result, "state": mem_mod.get_memory_state()})
    return True
