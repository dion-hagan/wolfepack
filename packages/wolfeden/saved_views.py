"""Tasks Page Saved Views persistence and thin HTTP routes for WolfeDen (wp-e3l.30).

Stdlib-only, thread-safe JSON persistence layer storing named Tasks page filter,
sort, layout, and group-by combinations scoped either per-project
(``scope == "project"``) or globally (``scope == "global"``).

All writes are atomic (sibling temp file + ``os.fsync`` + ``os.replace``) and
all timestamps are strictly ISO-8601 UTC with a trailing ``Z``.
"""

from __future__ import annotations

import copy
import datetime as _datetime
import json
import os
import pathlib
import re
import secrets
import tempfile
import threading
import urllib.parse
from typing import Any

DEFAULT_SAVED_VIEWS_PATH = pathlib.Path.home() / ".wolfepack" / "beads-saved-views.json"
ENV_SAVED_VIEWS_FILE = "WOLFEPACK_BEADS_SAVED_VIEWS_FILE"
ALL_PROJECTS_SENTINEL = "__all__"

SCHEMA_VERSION = 1
MAX_SAVED_VIEWS = 200
MAX_NAME_LEN = 80
MAX_FIELD_LEN = 128
MAX_SEARCH_LEN = 200
MAX_LABEL_LEN = 80
MAX_INITIATIVE_LEN = 80

VALID_SCOPES: frozenset[str] = frozenset({"project", "global"})
VALID_VIEW_MODES: frozenset[str] = frozenset({"timeline", "board", "agents", "dag"})
VIEW_MODE_ALIASES: dict[str, str] = {
    "kanban": "board",
    "table": "dag",
    "list": "dag",
    "by_agent": "agents",
    "by-agent": "agents",
}
VALID_SORT_BY: frozenset[str] = frozenset({"priority", "updated", "newest", "blocked", "initiative"})
VALID_SORT_DIR: frozenset[str] = frozenset({"asc", "desc"})
DESC_DEFAULT_SORT_KEYS: frozenset[str] = frozenset({"updated", "newest", "blocked"})
VALID_GROUP_BY: frozenset[str] = frozenset({"none", "initiative"})
VALID_PRIORITIES: frozenset[str] = frozenset({"", "0", "1", "2", "3", "4"})
VALID_STATUSES: frozenset[str] = frozenset({
    "",
    "open",
    "ready",
    "in_progress",
    "in_review",
    "blocked",
    "closed",
    "done",
})
VALID_TYPES: frozenset[str] = frozenset({"", "task", "bug", "feature", "epic", "chore"})

_VIEW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_UNSET = object()

_STORE_LOCK = threading.Lock()
_READ_CACHE: dict[str, tuple[tuple[bool, int, int], list[dict[str, Any]]]] = {}

_DEMO_LOCK = threading.Lock()
_DEMO_VIEWS: list[dict[str, Any]] | None = None


class SavedViewError(ValueError):
    """Validation error for saved view inputs."""


class DuplicateSavedViewError(SavedViewError):
    """Raised when a saved view with the same name already exists in the same scope."""


class SavedViewNotFoundError(LookupError):
    """Raised when a saved view ID does not exist."""


def _utc_now_iso() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _resolve_store_path(path: pathlib.Path | str | None = None) -> pathlib.Path:
    if path is not None:
        return pathlib.Path(path)
    env_override = os.environ.get(ENV_SAVED_VIEWS_FILE, "").strip()
    if env_override:
        return pathlib.Path(env_override)
    return pathlib.Path(DEFAULT_SAVED_VIEWS_PATH)


def clear_saved_views_cache() -> None:
    """Drop the in-process mtime read cache and reset demo views (used in tests)."""
    with _STORE_LOCK:
        _READ_CACHE.clear()
    reset_demo_views()


def reset_demo_views() -> None:
    """Reset the in-memory demo-mode saved views list."""
    global _DEMO_VIEWS
    with _DEMO_LOCK:
        _DEMO_VIEWS = None


def _default_demo_views() -> list[dict[str, Any]]:
    now = _utc_now_iso()
    return [
        {
            "id": "bv_demo_p0_init",
            "name": "P0 - Initiative",
            "scope": "global",
            "project_id": "",
            "state": normalize_state({
                "view_mode": "timeline",
                "priority": "0",
                "group_by": "initiative",
                "sort_by": "priority",
                "sort_dir": "asc",
            }),
            "created_at": now,
            "updated_at": now,
        },
    ]


def _get_demo_views_locked() -> list[dict[str, Any]]:
    global _DEMO_VIEWS
    if _DEMO_VIEWS is None:
        _DEMO_VIEWS = _default_demo_views()
    return _DEMO_VIEWS


def validate_view_id(view_id: Any) -> str:
    if not isinstance(view_id, str):
        raise SavedViewError("invalid view id")
    cleaned = view_id.strip()
    if not cleaned or not _VIEW_ID_RE.fullmatch(cleaned):
        raise SavedViewError("invalid view id")
    return cleaned


def normalize_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        raise SavedViewError("name must be a non-empty string")
    cleaned = raw_name.strip()
    if not cleaned:
        raise SavedViewError("name must not be empty")
    if len(cleaned) > MAX_NAME_LEN:
        raise SavedViewError(f"name must be at most {MAX_NAME_LEN} characters")
    if _has_control_chars(cleaned):
        raise SavedViewError("name must not contain control characters")
    return cleaned


def normalize_scope_and_project(raw_scope: Any, raw_project_id: Any = None) -> tuple[str, str]:
    pid_str = ""
    if raw_project_id is not None:
        if not isinstance(raw_project_id, str):
            raise SavedViewError("project_id must be a string")
        pid_str = raw_project_id.strip()

    if raw_scope is None or (isinstance(raw_scope, str) and not raw_scope.strip()):
        scope = "project" if (pid_str and pid_str != ALL_PROJECTS_SENTINEL) else "global"
    elif isinstance(raw_scope, str):
        scope = raw_scope.strip().lower()
    else:
        raise SavedViewError("scope must be 'project' or 'global'")

    if scope not in VALID_SCOPES:
        raise SavedViewError("scope must be 'project' or 'global'")

    if scope == "global":
        return ("global", "")

    if not pid_str or pid_str == ALL_PROJECTS_SENTINEL:
        raise SavedViewError("project_id is required when scope is 'project'")
    if len(pid_str) > MAX_FIELD_LEN or not _PROJECT_ID_RE.fullmatch(pid_str):
        raise SavedViewError("invalid project_id")
    return ("project", pid_str)


def _normalize_clean_str(
    raw: Any,
    *,
    field: str,
    max_len: int,
    default: str = "",
    strip: bool = True,
) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise SavedViewError(f"{field} must be a string")
    val = raw.strip() if strip else raw
    if _has_control_chars(val):
        raise SavedViewError(f"{field} must not contain control characters")
    if len(val) > max_len:
        raise SavedViewError(f"{field} must be at most {max_len} characters")
    return val if val else default


def _normalize_priority(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, bool):
        raise SavedViewError("priority must be '', '0', '1', '2', '3', or '4'")
    if isinstance(raw, int):
        s = str(raw)
    elif isinstance(raw, str):
        s = raw.strip().lower()
        if s.startswith("p") and len(s) == 2 and s[1].isdigit():
            s = s[1]
    else:
        raise SavedViewError("priority must be '', '0', '1', '2', '3', or '4'")
    if s not in VALID_PRIORITIES:
        raise SavedViewError("priority must be '', '0', '1', '2', '3', or '4'")
    return s


def normalize_state(raw_state: Any) -> dict[str, Any]:
    """Validate and canonicalize a saved view's filter/sort/group/layout state."""
    if raw_state is None:
        data: dict[str, Any] = {}
    elif isinstance(raw_state, dict):
        data = raw_state
    else:
        raise SavedViewError("state must be a JSON object")

    raw_mode = data.get("view_mode")
    if raw_mode is None:
        raw_mode = data.get("layout")
    if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
        view_mode = "timeline"
    elif isinstance(raw_mode, str):
        vm = raw_mode.strip().lower()
        view_mode = VIEW_MODE_ALIASES.get(vm, vm)
    else:
        raise SavedViewError("view_mode must be a string")
    if view_mode not in VALID_VIEW_MODES:
        raise SavedViewError("view_mode must be one of: timeline, board, agents, dag")

    raw_status = data.get("status", "")
    status = _normalize_clean_str(raw_status, field="status", max_len=32, default="").lower()
    if status not in VALID_STATUSES:
        raise SavedViewError("invalid status filter")

    priority = _normalize_priority(data.get("priority", ""))

    raw_type = data.get("type")
    if raw_type is None:
        raw_type = data.get("issue_type", "")
    issue_type = _normalize_clean_str(raw_type, field="type", max_len=32, default="").lower()
    if issue_type not in VALID_TYPES:
        raise SavedViewError("invalid type filter")

    label = _normalize_clean_str(data.get("label", ""), field="label", max_len=MAX_LABEL_LEN, default="")

    raw_init = data.get("initiative")
    if raw_init is None:
        raw_init = data.get("epic_filter")
    if raw_init is None:
        raw_init = data.get("epicFilter")
    initiative = _normalize_clean_str(
        raw_init, field="initiative", max_len=MAX_INITIATIVE_LEN, default="all"
    )

    raw_pack = data.get("pack")
    if raw_pack is None:
        raw_pack = data.get("pack_filter")
    if raw_pack is None:
        raw_pack = data.get("packFilter")
    pack = _normalize_clean_str(raw_pack, field="pack", max_len=MAX_FIELD_LEN, default="")

    raw_agent = data.get("agent")
    if raw_agent is None:
        raw_agent = data.get("agent_filter")
    if raw_agent is None:
        raw_agent = data.get("agentFilter")
    agent = _normalize_clean_str(raw_agent, field="agent", max_len=MAX_FIELD_LEN, default="")

    raw_search = data.get("search", "")
    search = _normalize_clean_str(raw_search, field="search", max_len=MAX_SEARCH_LEN, default="")

    raw_sort_by = data.get("sort_by")
    if raw_sort_by is None:
        raw_sort_by = data.get("sort_key")
    if raw_sort_by is None or (isinstance(raw_sort_by, str) and not raw_sort_by.strip()):
        sort_by = "priority"
    elif isinstance(raw_sort_by, str):
        sort_by = raw_sort_by.strip().lower()
    else:
        raise SavedViewError("sort_by must be a string")
    if sort_by not in VALID_SORT_BY:
        raise SavedViewError("sort_by must be one of: priority, updated, newest, blocked, initiative")

    raw_sort_dir = data.get("sort_dir")
    if raw_sort_dir is None or (isinstance(raw_sort_dir, str) and not raw_sort_dir.strip()):
        sort_dir = "desc" if sort_by in DESC_DEFAULT_SORT_KEYS else "asc"
    elif isinstance(raw_sort_dir, str):
        sort_dir = raw_sort_dir.strip().lower()
    else:
        raise SavedViewError("sort_dir must be 'asc' or 'desc'")
    if sort_dir not in VALID_SORT_DIR:
        raise SavedViewError("sort_dir must be 'asc' or 'desc'")

    if "group_by" in data and data["group_by"] is not None:
        raw_gb = data["group_by"]
        if isinstance(raw_gb, bool):
            group_by = "initiative" if raw_gb else "none"
        elif isinstance(raw_gb, str):
            gb = raw_gb.strip().lower()
            group_by = "none" if gb == "" else gb
        else:
            raise SavedViewError("group_by must be 'none' or 'initiative'")
    elif "group_by_initiative" in data:
        group_by = "initiative" if bool(data["group_by_initiative"]) else "none"
    elif "groupByInitiative" in data:
        group_by = "initiative" if bool(data["groupByInitiative"]) else "none"
    else:
        group_by = "none"
    if group_by not in VALID_GROUP_BY:
        raise SavedViewError("group_by must be 'none' or 'initiative'")

    return {
        "view_mode": view_mode,
        "status": status,
        "priority": priority,
        "type": issue_type,
        "label": label,
        "initiative": initiative,
        "pack": pack,
        "agent": agent,
        "search": search,
        "sort_by": sort_by,
        "sort_dir": sort_dir,
        "group_by": group_by,
    }


def _file_sig(path: pathlib.Path) -> tuple[bool, int, int]:
    try:
        st = path.stat()
        return (True, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (False, 0, 0)


def _sanitize_loaded_record(rec: Any) -> dict[str, Any] | None:
    if not isinstance(rec, dict):
        return None
    try:
        vid = validate_view_id(rec.get("id"))
        name = normalize_name(rec.get("name"))
        scope, pid = normalize_scope_and_project(rec.get("scope"), rec.get("project_id"))
        state = normalize_state(rec.get("state"))
    except SavedViewError:
        return None
    created_at = str(rec.get("created_at") or "").strip() or _utc_now_iso()
    updated_at = str(rec.get("updated_at") or "").strip() or created_at
    return {
        "id": vid,
        "name": name,
        "scope": scope,
        "project_id": pid,
        "state": state,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _load_views_locked(path: pathlib.Path) -> list[dict[str, Any]]:
    key = str(path)
    sig = _file_sig(path)
    cached = _READ_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return copy.deepcopy(cached[1])
    if not sig[0]:
        _READ_CACHE[key] = (sig, [])
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    raw_list = raw.get("views") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(raw_list, list):
        raw_list = []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_list:
        clean = _sanitize_loaded_record(item)
        if clean is None or clean["id"] in seen_ids:
            continue
        seen_ids.add(clean["id"])
        out.append(clean)
    _READ_CACHE[key] = (sig, copy.deepcopy(out))
    return out


def _save_views_atomic_locked(path: pathlib.Path, views: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": SCHEMA_VERSION,
        "views": views,
    }
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=".beads-saved-views-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    _READ_CACHE[str(path)] = (_file_sig(path), copy.deepcopy(views))


def _check_duplicate_name(
    views: list[dict[str, Any]],
    *,
    name: str,
    scope: str,
    project_id: str,
    exclude_id: str = "",
) -> None:
    target_key = name.casefold()
    for existing in views:
        if exclude_id and existing.get("id") == exclude_id:
            continue
        if existing.get("scope") != scope:
            continue
        if scope == "project" and existing.get("project_id") != project_id:
            continue
        if str(existing.get("name") or "").casefold() == target_key:
            raise DuplicateSavedViewError(
                f"A saved view named '{name}' already exists in this scope."
            )


def _sort_views(views: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        views,
        key=lambda v: (
            0 if v.get("scope") == "project" else 1,
            str(v.get("created_at") or ""),
            str(v.get("name") or "").casefold(),
            str(v.get("id") or ""),
        ),
    )


def _filter_views_for_project(
    views: list[dict[str, Any]],
    project_id: str | None = None,
    *,
    include_all: bool = False,
) -> list[dict[str, Any]]:
    if include_all:
        return _sort_views(copy.deepcopy(views))
    pid = str(project_id or "").strip()
    matched: list[dict[str, Any]] = []
    for v in views:
        if v.get("scope") == "global":
            matched.append(copy.deepcopy(v))
        elif pid and pid != ALL_PROJECTS_SENTINEL and v.get("project_id") == pid:
            matched.append(copy.deepcopy(v))
    return _sort_views(matched)


def list_views(
    project_id: str | None = None,
    *,
    include_all: bool = False,
    path: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return project-scoped + global saved views for ``project_id``."""
    target = _resolve_store_path(path)
    with _STORE_LOCK:
        views = _load_views_locked(target)
    return _filter_views_for_project(views, project_id=project_id, include_all=include_all)


def get_view(
    view_id: Any,
    *,
    path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Return a single saved view by ID, or raise ``SavedViewNotFoundError``."""
    vid = validate_view_id(view_id)
    target = _resolve_store_path(path)
    with _STORE_LOCK:
        views = _load_views_locked(target)
        for v in views:
            if v["id"] == vid:
                return copy.deepcopy(v)
    raise SavedViewNotFoundError(f"saved view not found: {vid}")


def create_view(
    name: Any,
    *,
    scope: Any = None,
    project_id: Any = None,
    state: Any = None,
    path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Create and atomically persist a new saved view."""
    clean_name = normalize_name(name)
    clean_scope, clean_pid = normalize_scope_and_project(scope, project_id)
    clean_state = normalize_state(state)
    target = _resolve_store_path(path)
    now = _utc_now_iso()

    with _STORE_LOCK:
        views = _load_views_locked(target)
        if len(views) >= MAX_SAVED_VIEWS:
            raise SavedViewError(f"maximum of {MAX_SAVED_VIEWS} saved views reached")
        _check_duplicate_name(views, name=clean_name, scope=clean_scope, project_id=clean_pid)
        existing_ids = {v["id"] for v in views}
        vid = "bv_" + secrets.token_hex(6)
        while vid in existing_ids:
            vid = "bv_" + secrets.token_hex(6)
        record = {
            "id": vid,
            "name": clean_name,
            "scope": clean_scope,
            "project_id": clean_pid,
            "state": clean_state,
            "created_at": now,
            "updated_at": now,
        }
        views.append(record)
        _save_views_atomic_locked(target, views)
        return copy.deepcopy(record)


def update_view(
    view_id: Any,
    *,
    name: Any = _UNSET,
    state: Any = _UNSET,
    scope: Any = _UNSET,
    project_id: Any = _UNSET,
    path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Rename and/or update the saved filter/sort/group state of a saved view."""
    vid = validate_view_id(view_id)
    if name is _UNSET and state is _UNSET and scope is _UNSET and project_id is _UNSET:
        raise SavedViewError("at least one of name, state, scope, or project_id is required")

    target = _resolve_store_path(path)
    with _STORE_LOCK:
        views = _load_views_locked(target)
        idx = next((i for i, v in enumerate(views) if v["id"] == vid), -1)
        if idx < 0:
            raise SavedViewNotFoundError(f"saved view not found: {vid}")
        cur = copy.deepcopy(views[idx])

        next_name = cur["name"] if name is _UNSET else normalize_name(name)
        if scope is _UNSET and project_id is _UNSET:
            next_scope, next_pid = cur["scope"], cur["project_id"]
        else:
            raw_sc = cur["scope"] if scope is _UNSET else scope
            raw_pid = cur["project_id"] if project_id is _UNSET else project_id
            next_scope, next_pid = normalize_scope_and_project(raw_sc, raw_pid)

        next_state = cur["state"] if state is _UNSET else normalize_state(state)

        _check_duplicate_name(
            views,
            name=next_name,
            scope=next_scope,
            project_id=next_pid,
            exclude_id=vid,
        )

        cur["name"] = next_name
        cur["scope"] = next_scope
        cur["project_id"] = next_pid
        cur["state"] = next_state
        cur["updated_at"] = _utc_now_iso()
        views[idx] = cur
        _save_views_atomic_locked(target, views)
        return copy.deepcopy(cur)


def delete_view(
    view_id: Any,
    *,
    path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Delete a saved view atomically by ID."""
    vid = validate_view_id(view_id)
    target = _resolve_store_path(path)
    with _STORE_LOCK:
        views = _load_views_locked(target)
        idx = next((i for i, v in enumerate(views) if v["id"] == vid), -1)
        if idx < 0:
            raise SavedViewNotFoundError(f"saved view not found: {vid}")
        removed = views.pop(idx)
        _save_views_atomic_locked(target, views)
        return copy.deepcopy(removed)


# ---------------------------------------------------------------------------
# Thin HTTP route handlers (invoked from packages/wolfeden/server.py)
# ---------------------------------------------------------------------------


def _emit_views_event(srv: Any, action: str, view: dict[str, Any] | None = None) -> None:
    hub = getattr(srv, "_SIDEBAR_SSE_HUB", None)
    if hub is None or not hasattr(hub, "publish"):
        return
    try:
        hub.publish(
            "beads_views_updated",
            {
                "action": action,
                "view_id": (view or {}).get("id", ""),
                "scope": (view or {}).get("scope", ""),
                "project_id": (view or {}).get("project_id", ""),
                "ts": _utc_now_iso(),
            },
        )
    except Exception:
        pass


def _require_authenticated_views_caller(handler: Any) -> dict[str, Any] | None:
    """Return an authenticated caller (human or Bearer agent), or send 401 and return None."""
    caller = handler._require_valid_caller()
    if caller is None:
        return None
    if caller.get("kind") == "unauthenticated":
        handler._json(
            401,
            {
                "ok": False,
                "code": "human_auth_required",
                "error": "Human session token or authenticated agent Bearer token required",
            },
        )
        return None
    return caller


def _require_mutation_tier(handler: Any, caller: dict[str, Any]) -> bool:
    """Reject read-only agent tiers (Pup, Den Lead) before mutating saved views."""
    if caller["kind"] == "human":
        return True
    tier = str(caller.get("tier") or "").strip().lower()
    if tier in ("pup", "worker", "reviewer"):
        handler._json(403, {"ok": False, "code": "pup_forbidden", "error": "Pups have read-only access to saved views"})
        return False
    if tier == "den_lead":
        handler._json(403, {"ok": False, "code": "den_lead_read_only", "error": "Den Lead has read-only access to saved views"})
        return False
    return True


def _require_mutation_allowed(
    handler: Any,
    caller: dict[str, Any],
    *,
    scope: str,
    project_id: str,
    srv: Any = None,
) -> bool:
    """Enforce caller tier and project fencing for saved view mutations."""
    if not _require_mutation_tier(handler, caller):
        return False
    if caller["kind"] == "human":
        return True
    caller_pid = str(caller.get("project_id") or "").strip()
    if not caller_pid or scope != "project" or project_id != caller_pid:
        handler._json(403, {"ok": False, "code": "cross_project_denied", "error": "cross_project_denied"})
        return False
    return True


def handle_get_views(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    srv: Any,
) -> bool:
    """Handle ``GET /api/beads/views?project_id=<id>``."""
    if path != "/api/beads/views" or len(parts) != 3:
        return False
    caller = _require_authenticated_views_caller(handler)
    if caller is None:
        return True
    project_id = str((query.get("project_id") or [""])[0] or "").strip()
    include_all = str((query.get("include_all") or [""])[0] or "").strip().lower() in ("1", "true", "yes")
    if caller["kind"] != "human":
        tier = str(caller.get("tier") or "").strip().lower()
        if tier != "den_lead":
            caller_pid = str(caller.get("project_id") or "").strip()
            if not caller_pid or include_all or (project_id and project_id != caller_pid):
                handler._json(403, {"ok": False, "code": "cross_project_denied", "error": "cross_project_denied"})
                return True
            project_id = caller_pid
    if getattr(srv, "DEMO_MODE", False):
        with _DEMO_LOCK:
            views = _filter_views_for_project(
                _get_demo_views_locked(), project_id=project_id, include_all=include_all
            )
    else:
        views = list_views(project_id=project_id, include_all=include_all)
    handler._json(200, {"ok": True, "project_id": project_id, "views": views})
    return True


def handle_post_views(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    payload: dict[str, Any],
    srv: Any,
) -> bool:
    """Handle ``POST /api/beads/views``."""
    if path != "/api/beads/views" or len(parts) != 3:
        return False
    caller = _require_authenticated_views_caller(handler)
    if caller is None:
        return True
    if not _require_mutation_tier(handler, caller):
        return True
    if caller["kind"] != "human" and not str(caller.get("project_id") or "").strip():
        handler._json(403, {"ok": False, "code": "cross_project_denied", "error": "cross_project_denied"})
        return True
    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "JSON object body required"})
        return True
    name = payload.get("name")
    scope = payload.get("scope")
    project_id = payload.get("project_id")
    if project_id is None and (scope is None or str(scope).strip().lower() == "project"):
        q_pid = str((query.get("project_id") or [""])[0] or "").strip()
        if q_pid:
            project_id = q_pid
    if caller["kind"] != "human":
        if scope is None:
            scope = "project"
        if project_id is None and str(scope).strip().lower() == "project":
            project_id = str(caller.get("project_id") or "").strip()
    state = payload.get("state")

    try:
        clean_scope, clean_pid = normalize_scope_and_project(scope, project_id)
    except SavedViewError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    if not _require_mutation_allowed(handler, caller, scope=clean_scope, project_id=clean_pid, srv=srv):
        return True

    try:
        if getattr(srv, "DEMO_MODE", False):
            clean_name = normalize_name(name)
            clean_state = normalize_state(state)
            now = _utc_now_iso()
            with _DEMO_LOCK:
                demo_list = _get_demo_views_locked()
                if len(demo_list) >= MAX_SAVED_VIEWS:
                    raise SavedViewError(f"maximum of {MAX_SAVED_VIEWS} saved views reached")
                _check_duplicate_name(demo_list, name=clean_name, scope=clean_scope, project_id=clean_pid)
                vid = "bv_demo_" + secrets.token_hex(4)
                created = {
                    "id": vid,
                    "name": clean_name,
                    "scope": clean_scope,
                    "project_id": clean_pid,
                    "state": clean_state,
                    "created_at": now,
                    "updated_at": now,
                }
                demo_list.append(created)
                created = copy.deepcopy(created)
        else:
            created = create_view(name, scope=clean_scope, project_id=clean_pid, state=state)
    except DuplicateSavedViewError as exc:
        handler._json(409, {"ok": False, "code": "duplicate_view_name", "error": str(exc)})
        return True
    except SavedViewError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    _emit_views_event(srv, "created", created)
    handler._json(201, {"ok": True, "view": created})
    return True


def handle_patch_views(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    srv: Any,
) -> bool:
    """Handle ``PATCH /api/beads/views/<id>``."""
    if len(parts) != 4 or parts[:3] != ["api", "beads", "views"]:
        return False
    caller = _require_authenticated_views_caller(handler)
    if caller is None:
        return True
    if not _require_mutation_tier(handler, caller):
        return True
    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "JSON object body required"})
        return True
    view_id = urllib.parse.unquote(parts[3])
    name_arg = payload["name"] if "name" in payload else _UNSET
    state_arg = payload["state"] if "state" in payload else _UNSET
    scope_arg = payload["scope"] if "scope" in payload else _UNSET
    pid_arg = payload["project_id"] if "project_id" in payload else _UNSET
    is_demo = bool(getattr(srv, "DEMO_MODE", False))

    try:
        if is_demo:
            vid = validate_view_id(view_id)
            with _DEMO_LOCK:
                demo_list = _get_demo_views_locked()
                found = next((v for v in demo_list if v["id"] == vid), None)
                if found is None:
                    raise SavedViewNotFoundError(f"saved view not found: {vid}")
                existing = copy.deepcopy(found)
        else:
            existing = get_view(view_id)
    except SavedViewNotFoundError as exc:
        handler._json(404, {"ok": False, "error": str(exc)})
        return True
    except SavedViewError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    if not _require_mutation_allowed(
        handler, caller, scope=existing["scope"], project_id=existing["project_id"], srv=srv
    ):
        return True

    if scope_arg is not _UNSET or pid_arg is not _UNSET:
        try:
            target_scope, target_pid = normalize_scope_and_project(
                existing["scope"] if scope_arg is _UNSET else scope_arg,
                existing["project_id"] if pid_arg is _UNSET else pid_arg,
            )
        except SavedViewError as exc:
            handler._json(400, {"ok": False, "error": str(exc)})
            return True
        if not _require_mutation_allowed(
            handler, caller, scope=target_scope, project_id=target_pid, srv=srv
        ):
            return True

    try:
        if is_demo:
            vid = existing["id"]
            if name_arg is _UNSET and state_arg is _UNSET and scope_arg is _UNSET and pid_arg is _UNSET:
                raise SavedViewError("at least one of name, state, scope, or project_id is required")
            with _DEMO_LOCK:
                demo_list = _get_demo_views_locked()
                idx = next((i for i, v in enumerate(demo_list) if v["id"] == vid), -1)
                if idx < 0:
                    raise SavedViewNotFoundError(f"saved view not found: {vid}")
                cur = copy.deepcopy(demo_list[idx])
                next_name = cur["name"] if name_arg is _UNSET else normalize_name(name_arg)
                if scope_arg is _UNSET and pid_arg is _UNSET:
                    next_scope, next_pid = cur["scope"], cur["project_id"]
                else:
                    next_scope, next_pid = normalize_scope_and_project(
                        cur["scope"] if scope_arg is _UNSET else scope_arg,
                        cur["project_id"] if pid_arg is _UNSET else pid_arg,
                    )
                next_state = cur["state"] if state_arg is _UNSET else normalize_state(state_arg)
                _check_duplicate_name(
                    demo_list, name=next_name, scope=next_scope, project_id=next_pid, exclude_id=vid
                )
                cur.update({
                    "name": next_name,
                    "scope": next_scope,
                    "project_id": next_pid,
                    "state": next_state,
                    "updated_at": _utc_now_iso(),
                })
                demo_list[idx] = cur
                updated = copy.deepcopy(cur)
        else:
            updated = update_view(
                view_id,
                name=name_arg,
                state=state_arg,
                scope=scope_arg,
                project_id=pid_arg,
            )
    except SavedViewNotFoundError as exc:
        handler._json(404, {"ok": False, "error": str(exc)})
        return True
    except DuplicateSavedViewError as exc:
        handler._json(409, {"ok": False, "code": "duplicate_view_name", "error": str(exc)})
        return True
    except SavedViewError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    _emit_views_event(srv, "updated", updated)
    handler._json(200, {"ok": True, "view": updated})
    return True


def handle_delete_views(
    handler: Any,
    path: str,
    parts: list[str],
    srv: Any,
) -> bool:
    """Handle ``DELETE /api/beads/views/<id>``."""
    if len(parts) != 4 or parts[:3] != ["api", "beads", "views"]:
        return False
    caller = _require_authenticated_views_caller(handler)
    if caller is None:
        return True
    if not _require_mutation_tier(handler, caller):
        return True
    view_id = urllib.parse.unquote(parts[3])
    is_demo = bool(getattr(srv, "DEMO_MODE", False))
    try:
        if is_demo:
            vid = validate_view_id(view_id)
            with _DEMO_LOCK:
                demo_list = _get_demo_views_locked()
                found = next((v for v in demo_list if v["id"] == vid), None)
                if found is None:
                    raise SavedViewNotFoundError(f"saved view not found: {vid}")
                existing = copy.deepcopy(found)
        else:
            existing = get_view(view_id)
    except SavedViewNotFoundError as exc:
        handler._json(404, {"ok": False, "error": str(exc)})
        return True
    except SavedViewError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    if not _require_mutation_allowed(
        handler, caller, scope=existing["scope"], project_id=existing["project_id"], srv=srv
    ):
        return True

    try:
        if is_demo:
            vid = existing["id"]
            with _DEMO_LOCK:
                demo_list = _get_demo_views_locked()
                idx = next((i for i, v in enumerate(demo_list) if v["id"] == vid), -1)
                if idx < 0:
                    raise SavedViewNotFoundError(f"saved view not found: {vid}")
                removed = copy.deepcopy(demo_list.pop(idx))
        else:
            removed = delete_view(view_id)
    except SavedViewNotFoundError as exc:
        handler._json(404, {"ok": False, "error": str(exc)})
        return True
    except SavedViewError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True

    _emit_views_event(srv, "deleted", removed)
    handler._json(200, {"ok": True, "deleted": True, "id": removed["id"], "view": removed})
    return True
