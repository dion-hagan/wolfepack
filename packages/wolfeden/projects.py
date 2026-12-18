"""WolfeDen Projects store: group threads into projects and compute live spend & status."""

import copy
import datetime
import json
import os
import pathlib
import tempfile
import threading
import uuid

PROJECTS_PATH = pathlib.Path.home() / ".claude" / "wolfeden-projects.json"
VALID_PROJECT_STATUSES = ("active", "paused", "completed", "archived")
DEFAULT_PROJECT_COLORS = (
    "#e89c52",
    "#5bc0eb",
    "#6bc48c",
    "#b494ef",
    "#e87a90",
    "#64bdd6",
)

_PROJECTS_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_path(path) -> pathlib.Path:
    if path is None:
        return PROJECTS_PATH
    return pathlib.Path(path)


def _atomic_write_json(target: pathlib.Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _clean_str(val, limit=120) -> str:
    text = str(val or "").strip()
    return text[:limit]


def _normalize_status(val, default="active") -> str:
    st = str(val or default).strip().lower()
    if st in VALID_PROJECT_STATUSES:
        return st
    raise ValueError(f"Invalid project status '{val}'; expected one of {VALID_PROJECT_STATUSES}")


def _normalize_color(val, fallback="#e89c52") -> str:
    raw = str(val or fallback).strip()
    if raw.startswith("#") and len(raw) in (4, 7):
        return raw
    return fallback


def _normalize_state(raw) -> dict:
    data = raw if isinstance(raw, dict) else {}
    raw_projects = data.get("projects") if isinstance(data.get("projects"), list) else []
    raw_map = data.get("thread_projects") if isinstance(data.get("thread_projects"), dict) else {}
    projects = []
    seen_ids = set()
    for idx, item in enumerate(raw_projects):
        if not isinstance(item, dict):
            continue
        pid = _clean_str(item.get("id") or "", 64)
        name = _clean_str(item.get("name") or "", 80)
        if not pid or not name or pid in seen_ids:
            continue
        seen_ids.add(pid)
        st = str(item.get("status") or "active").strip().lower()
        if st not in VALID_PROJECT_STATUSES:
            st = "active"
        created = _clean_str(item.get("created_at") or _now_iso(), 48)
        updated = _clean_str(item.get("updated_at") or created, 48)
        projects.append(
            {
                "id": pid,
                "name": name,
                "description": _clean_str(item.get("description") or "", 500),
                "cwd": _clean_str(item.get("cwd") or "", 300),
                "status": st,
                "color": _normalize_color(
                    item.get("color"),
                    DEFAULT_PROJECT_COLORS[idx % len(DEFAULT_PROJECT_COLORS)],
                ),
                "created_at": created,
                "updated_at": updated,
            }
        )
    thread_projects = {}
    for tid, pid in raw_map.items():
        clean_tid = _clean_str(tid, 240)
        clean_pid = _clean_str(pid, 64)
        if clean_tid and clean_pid in seen_ids:
            thread_projects[clean_tid] = clean_pid
    return {"projects": projects, "thread_projects": thread_projects}


def _load_unlocked(target: pathlib.Path) -> dict:
    if not target.is_file():
        return {"projects": [], "thread_projects": {}}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"projects": [], "thread_projects": {}}
    return _normalize_state(raw)


def load_projects_state(path=None) -> dict:
    """Return normalized {'projects': [...], 'thread_projects': {...}}."""
    target = _resolve_path(path)
    with _PROJECTS_LOCK:
        return copy.deepcopy(_load_unlocked(target))


def create_project(payload, path=None) -> tuple[dict, dict]:
    """Create a new project and return (project, full_state)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    name = _clean_str(payload.get("name"), 80)
    if not name:
        raise ValueError("Project name is required")
    status = _normalize_status(payload.get("status"), default="active")
    description = _clean_str(payload.get("description") or "", 500)
    cwd = _clean_str(payload.get("cwd") or "", 300)

    target = _resolve_path(path)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target)
        palette_default = DEFAULT_PROJECT_COLORS[len(state["projects"]) % len(DEFAULT_PROJECT_COLORS)]
        project = {
            "id": "proj_" + uuid.uuid4().hex[:8],
            "name": name,
            "description": description,
            "cwd": cwd,
            "status": status,
            "color": _normalize_color(payload.get("color"), palette_default),
            "created_at": now,
            "updated_at": now,
        }
        state["projects"].insert(0, project)
        _atomic_write_json(target, state)
        return copy.deepcopy(project), copy.deepcopy(state)


def update_project(project_id, payload, path=None) -> tuple[dict, dict]:
    """Update fields on an existing project and return (project, full_state)."""
    pid = _clean_str(project_id, 64)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    target = _resolve_path(path)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        if "name" in payload:
            name = _clean_str(payload.get("name"), 80)
            if not name:
                raise ValueError("Project name cannot be empty")
            proj["name"] = name
        if "description" in payload:
            proj["description"] = _clean_str(payload.get("description") or "", 500)
        if "cwd" in payload:
            proj["cwd"] = _clean_str(payload.get("cwd") or "", 300)
        if "status" in payload:
            proj["status"] = _normalize_status(payload.get("status"))
        if "color" in payload:
            proj["color"] = _normalize_color(payload.get("color"), proj.get("color") or "#e89c52")
        proj["updated_at"] = now
        _atomic_write_json(target, state)
        return copy.deepcopy(proj), copy.deepcopy(state)


def delete_project(project_id, path=None) -> tuple[dict, dict]:
    """Delete a project and unassign any threads linked to it."""
    pid = _clean_str(project_id, 64)
    if not pid:
        raise LookupError("Project not found")

    target = _resolve_path(path)
    with _PROJECTS_LOCK:
        state = _load_unlocked(target)
        idx = next((i for i, p in enumerate(state["projects"]) if p["id"] == pid), None)
        if idx is None:
            raise LookupError(f"Project not found: {pid}")
        removed = state["projects"].pop(idx)
        state["thread_projects"] = {
            tid: mapped for tid, mapped in state["thread_projects"].items() if mapped != pid
        }
        _atomic_write_json(target, state)
        return copy.deepcopy(removed), copy.deepcopy(state)


def assign_thread_project(thread_id, project_id, path=None) -> dict:
    """Assign (or clear when project_id is empty/None) a thread's project."""
    tid = _clean_str(thread_id, 240)
    if not tid:
        raise ValueError("thread_id is required")
    pid = _clean_str(project_id or "", 64)

    target = _resolve_path(path)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target)
        if not pid:
            state["thread_projects"].pop(tid, None)
        else:
            proj = next((p for p in state["projects"] if p["id"] == pid), None)
            if proj is None:
                raise LookupError(f"Project not found: {pid}")
            state["thread_projects"][tid] = pid
            proj["updated_at"] = now
        _atomic_write_json(target, state)
        return copy.deepcopy(state)


def enrich_projects(state, sessions=None) -> list[dict]:
    """Return projects enriched with live spend, thread counts, and sorted by recent activity."""
    st = _normalize_state(state)
    tp = st["thread_projects"]
    sess_list = list(sessions or [])
    by_proj = {p["id"]: [] for p in st["projects"]}
    for sess in sess_list:
        if not isinstance(sess, dict):
            continue
        sid = str(sess.get("id") or "")
        pid = tp.get(sid)
        if not pid:
            for aid in (sess.get("alias_ids") or ()):
                cand = tp.get(str(aid))
                if cand:
                    pid = cand
                    break
        if pid in by_proj:
            by_proj[pid].append(sess)

    enriched = []
    for proj in st["projects"]:
        pid = proj["id"]
        assigned = by_proj.get(pid, [])
        assigned.sort(
            key=lambda s: str(s.get("updated_at") or s.get("started_at") or ""),
            reverse=True,
        )
        total_spend = 0.0
        api_spend = 0.0
        running_count = 0
        latest_ts = str(proj.get("updated_at") or proj.get("created_at") or "")
        for s in assigned:
            stats = s.get("stats") or {}
            cost = float(stats.get("est_cost_usd") or 0.0)
            total_spend += cost
            if not stats.get("is_subscription") and not stats.get("is_local"):
                api_spend += cost
            if s.get("status") == "running":
                running_count += 1
            s_ts = str(s.get("updated_at") or s.get("started_at") or "")
            if s_ts > latest_ts:
                latest_ts = s_ts

        item = copy.deepcopy(proj)
        item["thread_count"] = len(assigned)
        item["running_count"] = running_count
        item["spend_usd"] = round(total_spend, 2)
        item["api_spend_usd"] = round(api_spend, 2)
        item["last_activity_at"] = latest_ts
        item["thread_ids"] = [str(s.get("id") or "") for s in assigned if s.get("id")]
        enriched.append(item)

    enriched.sort(key=lambda p: (str(p.get("last_activity_at") or ""), str(p.get("created_at") or "")), reverse=True)
    return enriched


__all__ = [
    "DEFAULT_PROJECT_COLORS",
    "PROJECTS_PATH",
    "VALID_PROJECT_STATUSES",
    "assign_thread_project",
    "create_project",
    "delete_project",
    "enrich_projects",
    "load_projects_state",
    "update_project",
]
