#!/usr/bin/env python3
"""Den-Lead-orchestrated graceful server restart, drain gate & post-restart resume.

Extracted helper module for ``packages/wolfeden/server.py`` (wp-17n) keeping:
- ``server_restart_mode`` config validation (``'ask' | 'graceful' | 'immediate'``)
- Thread-safe drain state + ``503 server_draining`` payload helper
- Active-run & affected-project snapshot collection (with Den Lead self-exclusion)
- ``#den`` bridge handoff orchestration (with automatic passive-drain fallback)
- Atomic ``pending-restart-resume.json`` persistence, boot read, and dismissal

Stdlib-only. All timestamps are strictly UTC ISO-8601 (``Z``).
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import pathlib
import threading
import uuid
from typing import Any

ALLOWED_SERVER_RESTART_MODES = ("ask", "graceful", "immediate")
DEFAULT_SERVER_RESTART_MODE = "ask"

_DEFAULT_PENDING_RESUME_PATH = pathlib.Path.home() / ".claude" / "pending-restart-resume.json"
PENDING_RESTART_RESUME_PATH = _DEFAULT_PENDING_RESUME_PATH

_DRAIN_LOCK = threading.RLock()
_DRAIN_STATE: dict[str, Any] = {
    "draining": False,
    "started_at": None,
    "mode": None,
    "reason": "",
    "requested_by": "",
    "bridge_id": None,
    "den_lead_thread_id": None,
    "affected_project_ids": [],
    "affected_projects": [],
}
_PENDING_ROLLBACK: dict[str, Any] | None = None


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 with trailing Z."""
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def normalize_restart_mode(raw: Any) -> str:
    """Coerce a stored ``server_restart_mode`` config value to a valid default."""
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ALLOWED_SERVER_RESTART_MODES:
            return val
    return DEFAULT_SERVER_RESTART_MODE


def validate_restart_mode(raw: Any) -> str:
    """Strictly validate ``server_restart_mode`` for /api/config writes."""
    if not isinstance(raw, str):
        raise ValueError("server_restart_mode must be 'ask', 'graceful', or 'immediate'")
    val = raw.strip().lower()
    if val not in ALLOWED_SERVER_RESTART_MODES:
        raise ValueError("server_restart_mode must be 'ask', 'graceful', or 'immediate'")
    return val


def resolve_pending_resume_path(srv: Any = None) -> pathlib.Path:
    """Resolve ``pending-restart-resume.json`` honoring test patches & env overrides."""
    override = os.environ.get("WOLFEPACK_PENDING_RESTART_RESUME_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if srv is not None:
        srv_path = getattr(srv, "PENDING_RESTART_RESUME_PATH", None)
        if srv_path is not None:
            p_srv = pathlib.Path(srv_path)
            if p_srv != _DEFAULT_PENDING_RESUME_PATH:
                return p_srv
        # Hermetic-test guard: if server.WOLFEDEN_CONFIG_PATH was patched into a
        # temp dir without explicitly patching PENDING_RESTART_RESUME_PATH, keep
        # the resume file beside the patched config instead of real ~/.claude.
        cfg_path = getattr(srv, "WOLFEDEN_CONFIG_PATH", None)
        if cfg_path is not None:
            try:
                p_cfg = pathlib.Path(cfg_path).resolve()
                default_cfg = (pathlib.Path.home() / ".claude" / "wolfeden.json").resolve()
                if p_cfg != default_cfg and pathlib.Path(PENDING_RESTART_RESUME_PATH) == _DEFAULT_PENDING_RESUME_PATH:
                    return p_cfg.parent / "pending-restart-resume.json"
            except (OSError, RuntimeError, ValueError):
                pass
    return pathlib.Path(PENDING_RESTART_RESUME_PATH)


def reset_drain_state() -> None:
    """Reset in-memory drain state cleanly (used by tests and restart finalization)."""
    global _PENDING_ROLLBACK
    with _DRAIN_LOCK:
        _DRAIN_STATE.update({
            "draining": False,
            "started_at": None,
            "mode": None,
            "reason": "",
            "requested_by": "",
            "bridge_id": None,
            "den_lead_thread_id": None,
            "affected_project_ids": [],
            "affected_projects": [],
        })
        _PENDING_ROLLBACK = None


def prepare_restart_rollback(
    *,
    prior_drain_state: dict[str, Any] | None,
    wrote_resume: bool,
    previous_pid: int | None = None,
) -> None:
    """Remember pre-restart drain state & resume file ownership in case spawn fails."""
    global _PENDING_ROLLBACK
    with _DRAIN_LOCK:
        _PENDING_ROLLBACK = {
            "prior_drain_state": copy.deepcopy(prior_drain_state) if isinstance(prior_drain_state, dict) else None,
            "wrote_resume": bool(wrote_resume),
            "previous_pid": int(previous_pid if previous_pid is not None else os.getpid()),
        }


def rollback_failed_restart(srv: Any = None) -> bool:
    """Undo pre-restart side effects when spawning the replacement server fails.

    Removes ``pending-restart-resume.json`` only when written by this process
    (``previous_pid == os.getpid()``) and restores the prior drain state if drain
    mode was active before the failed restart attempt.
    """
    global _PENDING_ROLLBACK
    with _DRAIN_LOCK:
        rb = _PENDING_ROLLBACK
        _PENDING_ROLLBACK = None
    if not rb:
        return False
    expected_pid = int(rb.get("previous_pid") or os.getpid())
    if rb.get("wrote_resume"):
        target = resolve_pending_resume_path(srv)
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict) and raw.get("previous_pid") == expected_pid:
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
    prior = rb.get("prior_drain_state")
    if isinstance(prior, dict) and prior.get("draining"):
        with _DRAIN_LOCK:
            _DRAIN_STATE.update(copy.deepcopy(prior))
    return True


def is_draining() -> bool:
    """Return True while WolfeDen is draining for a graceful restart."""
    with _DRAIN_LOCK:
        return bool(_DRAIN_STATE.get("draining", False))


def get_drain_state_copy() -> dict[str, Any]:
    """Return a shallow/deep copy of the current in-memory drain state."""
    with _DRAIN_LOCK:
        return copy.deepcopy(_DRAIN_STATE)


def draining_error_payload(*, action: str = "launch") -> dict[str, Any]:
    """Canonical ``503 server_draining`` response body for blocked spawns/cron."""
    with _DRAIN_LOCK:
        started_at = _DRAIN_STATE.get("started_at")
        mode = _DRAIN_STATE.get("mode")
        reason = _DRAIN_STATE.get("reason") or ""
    return {
        "ok": False,
        "error": "server_draining",
        "code": "server_draining",
        "message": (
            "WolfeDen is draining for a graceful restart; new %s requests are paused "
            "until the restart completes or drain is cancelled."
        ) % (action or "launch"),
        "draining": True,
        "started_at": started_at,
        "mode": mode,
        "reason": reason,
    }


def _load_den_lead_safe(srv: Any) -> dict[str, Any]:
    try:
        dl = srv._projects.load_den_lead()
        return dl if isinstance(dl, dict) else {}
    except Exception:
        return {}


def is_den_lead_configured(srv: Any, den_lead: dict[str, Any] | None = None) -> bool:
    """True when a Den Lead persona or live thread is configured."""
    dl = den_lead if isinstance(den_lead, dict) else _load_den_lead_safe(srv)
    handle = str(dl.get("alpha_handle") or "").strip()
    tid = str(dl.get("thread_id") or "").strip()
    return bool(handle or tid)


def get_den_lead_thread_ids(
    srv: Any,
    *,
    caller: dict[str, Any] | None = None,
    sessions: list[dict[str, Any]] | None = None,
) -> set[str]:
    """Return all session IDs/aliases belonging to the Den Lead thread."""
    ids: set[str] = set()

    def _add(val: Any) -> None:
        s = str(val or "").strip()
        if s:
            ids.add(s)

    if isinstance(caller, dict) and str(caller.get("tier") or "").strip().lower() == "den_lead":
        _add(caller.get("thread_id"))

    dl = _load_den_lead_safe(srv)
    _add(dl.get("thread_id"))

    try:
        live_sess, _seat_st = srv._find_live_den_lead_seat(dl, sessions=sessions)
    except Exception:
        live_sess = None
    if isinstance(live_sess, dict):
        _add(live_sess.get("id"))
        for a in live_sess.get("alias_ids") or ():
            _add(a)

    # Expand aliases across sessions when any known Den Lead ID matches a session's id or alias.
    if ids and sessions:
        for s in sessions:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or "").strip()
            aliases = [str(a).strip() for a in (s.get("alias_ids") or ()) if a]
            if sid in ids or any(a in ids for a in aliases):
                _add(sid)
                for a in aliases:
                    _add(a)
    return ids


def _projects_index_by_id(srv: Any) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Return ``(projects_by_id, thread_projects)`` safely."""
    try:
        st = srv._projects.load_projects_state() or {}
    except Exception:
        st = {}
    by_id: dict[str, dict[str, Any]] = {}
    for p in st.get("projects") or []:
        if isinstance(p, dict) and p.get("id"):
            by_id[str(p["id"])] = p
    tp = st.get("thread_projects")
    return by_id, (tp if isinstance(tp, dict) else {})


def _merge_affected_projects(
    base_projects: list[dict[str, Any]],
    extra_projects: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Merge two affected-project lists preserving order and deduplicating run IDs."""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for lst in (base_projects, extra_projects):
        for item in lst or []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            if not pid:
                continue
            if pid not in by_id:
                order.append(pid)
                by_id[pid] = {
                    "id": pid,
                    "slug": str(item.get("slug") or ""),
                    "name": str(item.get("name") or pid),
                    "active_run_ids": [],
                }
            else:
                if not by_id[pid]["slug"] and item.get("slug"):
                    by_id[pid]["slug"] = str(item["slug"])
                if by_id[pid]["name"] == pid and item.get("name"):
                    by_id[pid]["name"] = str(item["name"])
            existing_runs = set(by_id[pid]["active_run_ids"])
            for rid in item.get("active_run_ids") or []:
                r_str = str(rid or "").strip()
                if r_str and r_str not in existing_runs:
                    existing_runs.add(r_str)
                    by_id[pid]["active_run_ids"].append(r_str)
    merged = [by_id[pid] for pid in order]
    return order, merged


def _read_sessions_cached(srv: Any) -> list[dict[str, Any]]:
    """Cached session snapshot (zero deepcopy) for drain/restart read paths."""
    try:
        try:
            sessions = srv._list_sessions(copy=False)
        except TypeError:
            sessions = srv._list_sessions()
    except Exception:
        return []
    return sessions if isinstance(sessions, list) else []


def collect_active_runs_snapshot(
    srv: Any,
    *,
    exclude_thread_ids: set[str] | None = None,
    use_cache: bool = True,
    sessions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect active sessions + oneshot bg tasks with project metadata."""
    excluded = {str(x).strip() for x in (exclude_thread_ids or ()) if str(x or "").strip()}
    if sessions is None:
        sessions = _read_sessions_cached(srv)
    sessions = sessions if isinstance(sessions, list) else []

    projects_by_id, thread_projects = _projects_index_by_id(srv)
    active_runs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    proj_runs: dict[str, list[str]] = {}

    for s in sessions:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        if not sid or sid in seen_ids:
            continue
        aliases = [str(a).strip() for a in (s.get("alias_ids") or ()) if a]
        if sid in excluded or any(a in excluded for a in aliases):
            continue
        active_check = getattr(srv, "_is_session_active_for_restart", None)
        if callable(active_check):
            try:
                try:
                    is_active = bool(active_check(s, fast_only=use_cache))
                except TypeError:
                    is_active = bool(active_check(s))
            except Exception:
                is_active = False
            if not is_active:
                continue
        elif str(s.get("status") or "").strip().lower() != "running":
            try:
                try:
                    busy = srv._is_session_busy(sid, s, fast_only=use_cache)
                except TypeError:
                    busy = srv._is_session_busy(sid, s)
            except Exception:
                busy = False
            if not busy:
                continue
        seen_ids.add(sid)
        try:
            pid = str(srv._resolve_session_project_id(s, thread_projects=thread_projects) or "").strip()
        except Exception:
            pid = str(s.get("project_id") or thread_projects.get(sid) or "").strip()
        p_obj = projects_by_id.get(pid) if pid else None
        p_name = str((p_obj or {}).get("name") or pid or "")
        p_slug = str((p_obj or {}).get("slug") or "")
        title = str(s.get("display_title") or s.get("label") or sid)
        role = str(s.get("role") or s.get("tier") or "session").strip()
        active_runs.append({
            "id": sid,
            "kind": "session",
            "title": title,
            "role": role,
            "status": str(s.get("status") or "running"),
            "project_id": pid,
            "project_name": p_name,
            "project_slug": p_slug,
            "cwd": str(s.get("cwd") or ""),
            # wp-4y0.40: compact interrupted-run context for the restart manifest.
            "label": str(s.get("label") or s.get("display_title") or ""),
            "parent_id": str(s.get("parent_id") or ""),
        })
        if pid:
            proj_runs.setdefault(pid, []).append(sid)

    try:
        bg_mgr = srv._get_bg_tasks()
        bg_ids = list(bg_mgr.active_oneshot_ids())
    except Exception:
        bg_mgr = None
        bg_ids = []

    human_caller = {
        "kind": "human",
        "authenticated": True,
        "thread_id": "",
        "tier": "human",
        "project_id": "",
    }
    for tid in bg_ids:
        tid_s = str(tid or "").strip()
        if not tid_s or tid_s in seen_ids or tid_s in excluded:
            continue
        seen_ids.add(tid_s)
        task_dict: dict[str, Any] = {}
        if bg_mgr is not None:
            try:
                res_task = bg_mgr.get_task(tid_s, caller=human_caller, srv=srv, tail=0)
                if isinstance(res_task, dict):
                    inner = res_task.get("task")
                    task_dict = inner if isinstance(inner, dict) else res_task
            except Exception:
                task_dict = {}
        pid = str(task_dict.get("project_id") or "").strip()
        p_obj = projects_by_id.get(pid) if pid else None
        active_runs.append({
            "id": tid_s,
            "kind": "bg_task",
            "title": str(task_dict.get("label") or task_dict.get("command") or tid_s),
            "role": "bg_task",
            "status": str(task_dict.get("status") or "running"),
            "project_id": pid,
            "project_name": str((p_obj or {}).get("name") or pid or ""),
            "project_slug": str((p_obj or {}).get("slug") or ""),
            "cwd": str(task_dict.get("cwd") or ""),
            # wp-4y0.40: compact interrupted-run context for the restart manifest.
            "label": str(task_dict.get("label") or task_dict.get("command") or ""),
            "parent_id": str(task_dict.get("parent_id") or ""),
        })
        if pid:
            proj_runs.setdefault(pid, []).append(tid_s)

    affected_projects: list[dict[str, Any]] = []
    for pid, rids in proj_runs.items():
        p_obj = projects_by_id.get(pid) or {}
        affected_projects.append({
            "id": pid,
            "slug": str(p_obj.get("slug") or ""),
            "name": str(p_obj.get("name") or pid),
            "active_run_ids": list(rids),
        })

    return {
        "active_runs": active_runs,
        "active_run_ids": [r["id"] for r in active_runs],
        "active_count": len(active_runs),
        "affected_project_ids": [p["id"] for p in affected_projects],
        "affected_projects": affected_projects,
    }


def _format_den_lead_drain_message(
    *,
    started_at: str,
    reason: str,
    active_runs: list[dict[str, Any]],
    affected_projects: list[dict[str, Any]],
) -> tuple[str, str]:
    """Build ``(subject, body)`` for the ``#den`` graceful-restart handoff message."""
    count = len(active_runs)
    subject = "Graceful Server Restart Requested (%d active run%s)" % (
        count,
        "" if count == 1 else "s",
    )
    lines = [
        "WolfeDen has entered **graceful restart drain mode** (`started_at`: %s)." % started_at,
        "New cron ticks and Pup/run launches are paused (`503 server_draining`), while bridge messaging, replies, and `/api/server/restart*` remain open.",
    ]
    if reason:
        lines.append("Reason: %s" % reason)
    lines.append("")
    if affected_projects:
        lines.append("Affected projects:")
        for p in affected_projects:
            slug_part = (" (`#%s`)" % p["slug"]) if p.get("slug") else ""
            lines.append(
                "- **%s**%s (`%s`): %d active run(s)"
                % (p.get("name") or p["id"], slug_part, p["id"], len(p.get("active_run_ids") or []))
            )
    else:
        lines.append("Affected projects: none explicitly bound to active runs.")
    lines.append("")
    if active_runs:
        lines.append("Active runs in flight:")
        for r in active_runs[:25]:
            proj_tag = (" [%s]" % (r.get("project_name") or r.get("project_id"))) if (r.get("project_name") or r.get("project_id")) else ""
            lines.append("- `%s` (%s)%s — %s" % (r["id"], r.get("role") or r["kind"], proj_tag, r.get("title") or r["id"]))
        if len(active_runs) > 25:
            lines.append("- ...and %d more active run(s)." % (len(active_runs) - 25))
    else:
        lines.append("Active runs in flight: 0 (clear to restart immediately).")
    lines.extend([
        "",
        "Next steps for Den Lead:",
        "1. Notify affected Project Alphas via `#<slug>` Bridge to wrap up / commit WIP safely.",
        "2. Monitor `GET /api/server/restart/status` until `active_count == 0`.",
        "3. Call `POST /api/server/restart` (your own Den Lead thread is excluded from the `409` active-run check).",
        "4. If the restart should be aborted, call `POST /api/server/restart/cancel-drain`.",
    ])
    return subject, "\n".join(lines)


def _dispatch_den_lead_handoff(
    srv: Any,
    *,
    started_at: str,
    reason: str,
    active_runs: list[dict[str, Any]],
    affected_projects: list[dict[str, Any]],
) -> dict[str, Any]:
    """Send a ``#den`` bridge dispatch to Den Lead. Returns dispatch status dict."""
    dl = _load_den_lead_safe(srv)
    if not is_den_lead_configured(srv, dl):
        return {"dispatched": False, "mode": "passive", "bridge_id": None, "thread_id": None, "error": ""}

    subject, body_text = _format_den_lead_drain_message(
        started_at=started_at,
        reason=reason,
        active_runs=active_runs,
        affected_projects=affected_projects,
    )
    bridge_payload = {
        "subject": subject,
        "body": body_text,
        "priority": "urgent",
        "kind": "handoff",
        "hop_count": 1,
    }
    try:
        target_proj = srv._bridge.resolve_project_target("den")
    except Exception as exc:
        return {
            "dispatched": False,
            "mode": "passive",
            "bridge_id": None,
            "thread_id": None,
            "error": str(exc),
        }
    if target_proj is None:
        return {
            "dispatched": False,
            "mode": "passive",
            "bridge_id": None,
            "thread_id": None,
            "error": "den target unavailable",
        }

    policy = target_proj.get("bridge_policy") or srv._projects.DEFAULT_BRIDGE_POLICY
    max_hops = int(policy.get("max_dispatch_hops", 2))
    live_seat, _seat_st = srv._find_live_den_lead_seat(dl)
    bridge_id = None
    seat_booted = False
    target_tid = ""

    if live_seat is not None:
        target_tid = str(live_seat.get("id") or "")
    else:
        bridge_id = "brg_" + uuid.uuid4().hex[:10]
        seat_booted = True
        preview_rec = {
            "id": bridge_id,
            "from_project_name": "WolfeDen Server",
            "from_project_id": "",
            "from_alpha_handle": "wolfeden",
            "to_project_id": target_proj["id"],
            "subject": subject,
            "body": body_text,
            "priority": "urgent",
            "kind": "handoff",
            "hop_count": 1,
        }
        envelope = srv._bridge.format_dispatch_envelope(preview_rec, max_dispatch_hops=max_hops)
        try:
            boot_status, boot_resp = srv._boot_den_lead_seat(dl, prompt_text=envelope, payload={})
        except Exception as exc:
            return {
                "dispatched": False,
                "mode": "passive",
                "bridge_id": None,
                "thread_id": None,
                "error": "could not boot Den Lead seat: %s" % exc,
            }
        if boot_status != 202:
            err_msg = str((boot_resp or {}).get("error") or ("boot returned HTTP %s" % boot_status))
            return {
                "dispatched": False,
                "mode": "passive",
                "bridge_id": None,
                "thread_id": None,
                "error": err_msg,
            }
        target_tid = str((boot_resp or {}).get("id") or "")

    try:
        rec = srv._bridge.create_bridge_message(
            target_proj,
            bridge_payload,
            mode="dispatch",
            from_project_id="",
            from_project_name="WolfeDen Server",
            from_alpha_handle="wolfeden",
            from_thread_id="",
            to_thread_id=target_tid,
            bridge_id=bridge_id,
            policy_checked=True,
        )
    except Exception as exc:
        return {
            "dispatched": False,
            "mode": "passive",
            "bridge_id": None,
            "thread_id": target_tid or None,
            "error": str(exc),
        }

    delivered = True
    delivery_err = ""
    if not seat_booted:
        envelope = srv._bridge.format_dispatch_envelope(rec, max_dispatch_hops=max_hops)
        try:
            delivered, delivery_err = srv._deliver_bridge_message_to_thread(
                target_tid, envelope, is_bridge_reply=False
            )
        except Exception as exc:
            delivered = False
            delivery_err = str(exc)

    return {
        "dispatched": bool(delivered or seat_booted),
        "mode": "den_lead",
        "bridge_id": rec.get("id"),
        "thread_id": target_tid or None,
        "seat_booted": seat_booted,
        "error": delivery_err or "",
    }


def _publish_draining_sse(srv: Any, payload: dict[str, Any]) -> None:
    try:
        srv._SIDEBAR_SSE_HUB.publish("server_draining", payload)
    except Exception:
        pass


def build_drain_status(srv: Any, *, include_config: bool = True) -> dict[str, Any]:
    """Build the live payload for ``GET /api/server/restart/status`` and SSE events."""
    with _DRAIN_LOCK:
        st = copy.deepcopy(_DRAIN_STATE)
    sessions = _read_sessions_cached(srv)
    den_ids = get_den_lead_thread_ids(srv, sessions=sessions)
    snap = collect_active_runs_snapshot(
        srv,
        exclude_thread_ids=den_ids if st["draining"] else None,
        use_cache=True,
        sessions=sessions,
    )
    merged_ids, merged_projs = _merge_affected_projects(
        st.get("affected_projects") or [],
        snap["affected_projects"],
    )
    if st["draining"]:
        with _DRAIN_LOCK:
            if _DRAIN_STATE.get("draining"):
                merged_ids, merged_projs = _merge_affected_projects(
                    _DRAIN_STATE.get("affected_projects") or [],
                    snap["affected_projects"],
                )
                _DRAIN_STATE["affected_project_ids"] = list(merged_ids)
                _DRAIN_STATE["affected_projects"] = copy.deepcopy(merged_projs)
            else:
                merged_ids = snap["affected_project_ids"]
                merged_projs = snap["affected_projects"]
                st.update({
                    "draining": False,
                    "started_at": None,
                    "mode": None,
                    "reason": "",
                    "bridge_id": None,
                    "den_lead_thread_id": None,
                })
    else:
        merged_ids = snap["affected_project_ids"]
        merged_projs = snap["affected_projects"]

    out: dict[str, Any] = {
        "ok": True,
        "draining": bool(st["draining"]),
        "restarting": bool(getattr(srv, "_RESTART_IN_PROGRESS", False)),
        "started_at": st["started_at"],
        "mode": st["mode"],
        "reason": st["reason"],
        "active_count": snap["active_count"],
        "active_runs": snap["active_runs"],
        "affected_project_ids": merged_ids,
        "affected_projects": merged_projs,
        "bridge_id": st["bridge_id"],
        "den_lead_thread_id": st["den_lead_thread_id"],
        "den_lead_configured": is_den_lead_configured(srv),
    }
    if include_config:
        try:
            cfg = srv._read_wolfeden_config()
            out["server_restart_mode"] = normalize_restart_mode(cfg.get("server_restart_mode"))
        except Exception:
            out["server_restart_mode"] = DEFAULT_SERVER_RESTART_MODE
    return out


def enter_graceful_drain(
    srv: Any,
    *,
    reason: str = "",
    requested_by: str = "human",
) -> dict[str, Any]:
    """Enter drain mode, dispatch Den Lead handoff if configured, and broadcast SSE."""
    clean_reason = str(reason or "").strip()[:300]
    started_at = utc_now_iso()
    sessions = _read_sessions_cached(srv)
    den_ids = get_den_lead_thread_ids(srv, sessions=sessions)
    snap = collect_active_runs_snapshot(srv, exclude_thread_ids=den_ids, use_cache=True, sessions=sessions)

    with _DRAIN_LOCK:
        already = bool(_DRAIN_STATE.get("draining"))
        if already:
            started_at = _DRAIN_STATE.get("started_at") or started_at
            merged_ids, merged_projs = _merge_affected_projects(
                _DRAIN_STATE.get("affected_projects") or [],
                snap["affected_projects"],
            )
            _DRAIN_STATE["affected_project_ids"] = merged_ids
            _DRAIN_STATE["affected_projects"] = merged_projs
            if clean_reason and not _DRAIN_STATE.get("reason"):
                _DRAIN_STATE["reason"] = clean_reason
            existing_bridge = _DRAIN_STATE.get("bridge_id")
            existing_mode = _DRAIN_STATE.get("mode") or "passive"
        else:
            _DRAIN_STATE.update({
                "draining": True,
                "started_at": started_at,
                "mode": "passive",
                "reason": clean_reason,
                "requested_by": str(requested_by or "human"),
                "bridge_id": None,
                "den_lead_thread_id": None,
                "affected_project_ids": list(snap["affected_project_ids"]),
                "affected_projects": copy.deepcopy(snap["affected_projects"]),
            })
            existing_bridge = None
            existing_mode = "passive"

    handoff = {
        "dispatched": bool(existing_bridge),
        "mode": existing_mode,
        "bridge_id": existing_bridge,
        "thread_id": None,
        "error": "",
    }
    if not already:
        handoff = _dispatch_den_lead_handoff(
            srv,
            started_at=started_at,
            reason=clean_reason,
            active_runs=snap["active_runs"],
            affected_projects=snap["affected_projects"],
        )
        with _DRAIN_LOCK:
            if _DRAIN_STATE.get("draining"):
                _DRAIN_STATE["mode"] = handoff["mode"]
                _DRAIN_STATE["bridge_id"] = handoff.get("bridge_id")
                _DRAIN_STATE["den_lead_thread_id"] = handoff.get("thread_id")

    status_payload = build_drain_status(srv)
    sse_payload = {
        "draining": True,
        "started_at": status_payload["started_at"],
        "active_count": status_payload["active_count"],
        "active_runs": status_payload["active_runs"],
        "mode": status_payload["mode"],
        "affected_project_ids": status_payload["affected_project_ids"],
        "affected_projects": status_payload["affected_projects"],
        "bridge_id": status_payload["bridge_id"],
        "reason": status_payload["reason"],
    }
    _publish_draining_sse(srv, sse_payload)

    return {
        **status_payload,
        "already_draining": already,
        "handoff_dispatched": bool(handoff.get("dispatched")),
        "handoff_error": str(handoff.get("error") or ""),
    }


def cancel_graceful_drain(srv: Any) -> dict[str, Any]:
    """Exit drain mode cleanly and broadcast ``server_draining`` (draining=False)."""
    with _DRAIN_LOCK:
        was_draining = bool(_DRAIN_STATE.get("draining"))
        _DRAIN_STATE.update({
            "draining": False,
            "started_at": None,
            "mode": None,
            "reason": "",
            "requested_by": "",
            "bridge_id": None,
            "den_lead_thread_id": None,
            "affected_project_ids": [],
            "affected_projects": [],
        })

    sessions = _read_sessions_cached(srv)
    snap = collect_active_runs_snapshot(srv, use_cache=True, sessions=sessions)
    cancelled_at = utc_now_iso()
    sse_payload = {
        "draining": False,
        "started_at": None,
        "cancelled_at": cancelled_at,
        "active_count": snap["active_count"],
        "active_runs": snap["active_runs"],
        "mode": None,
        "affected_project_ids": [],
        "affected_projects": [],
    }
    _publish_draining_sse(srv, sse_payload)
    return {
        "ok": True,
        "draining": False,
        "was_draining": was_draining,
        "cancelled_at": cancelled_at,
        "active_count": snap["active_count"],
    }


def _atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    tmp.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
    os.replace(str(tmp), str(path))


def save_pending_restart_resume(
    srv: Any,
    *,
    active_run_ids: list[str] | None = None,
    extra_project_ids: list[str] | None = None,
    reason: str = "",
    force: bool = False,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persist ``pending-restart-resume.json`` before executing a server restart.

    Captures projects affected during graceful drain and/or still active at the
    moment of restart. Populates ``auto_resume_threads`` (via
    ``pulse.collect_auto_resume_threads``) and ``auto_resume_consumed = False``
    whenever restarting from an active graceful drain or with affected projects
    and ``extra_fields`` did not already provide ``auto_resume_threads``.
    ``extra_fields`` may override ``active_runs_at_restart`` with compact
    ``{id, role, label, parent_id, project_id}`` summaries (Pulse, wp-4y0.40).
    Returns the persisted payload (or ``None`` when neither graceful drain nor
    affected projects/active runs/reason were present).
    """
    with _DRAIN_LOCK:
        was_draining = bool(_DRAIN_STATE.get("draining"))
        drain_mode = _DRAIN_STATE.get("mode")
        drain_reason = str(_DRAIN_STATE.get("reason") or "")
        drain_projects = copy.deepcopy(_DRAIN_STATE.get("affected_projects") or [])

    sessions = _read_sessions_cached(srv)
    den_ids = get_den_lead_thread_ids(srv, sessions=sessions)
    snap = collect_active_runs_snapshot(
        srv,
        exclude_thread_ids=den_ids or None,
        use_cache=True,
        sessions=sessions,
    )
    projects_by_id, thread_projects = _projects_index_by_id(srv)

    active_ids_clean = [str(x).strip() for x in (active_run_ids or []) if str(x or "").strip()]
    sessions_by_id: dict[str, dict[str, Any]] = {}
    for s in sessions:
        if isinstance(s, dict):
            sid = str(s.get("id") or "").strip()
            if sid:
                sessions_by_id[sid] = s

    active_run_projs: list[dict[str, Any]] = []
    for rid in active_ids_clean:
        if rid in den_ids:
            continue
        pid = ""
        sess = sessions_by_id.get(rid)
        if sess is not None:
            try:
                pid = str(srv._resolve_session_project_id(sess, thread_projects=thread_projects) or "").strip()
            except Exception:
                pid = str(sess.get("project_id") or thread_projects.get(rid) or "").strip()
        else:
            pid = str(thread_projects.get(rid) or "").strip()
        if not pid:
            continue
        p_obj = projects_by_id.get(pid) or {}
        active_run_projs.append({
            "id": pid,
            "slug": str(p_obj.get("slug") or ""),
            "name": str(p_obj.get("name") or pid),
            "active_run_ids": [rid],
        })

    extra_projs: list[dict[str, Any]] = []
    for raw_pid in extra_project_ids or []:
        pid = str(raw_pid or "").strip()
        if not pid:
            continue
        p_obj = projects_by_id.get(pid) or {}
        extra_projs.append({
            "id": pid,
            "slug": str(p_obj.get("slug") or ""),
            "name": str(p_obj.get("name") or pid),
            "active_run_ids": [],
        })

    merged_ids, merged_projs = _merge_affected_projects(drain_projects, snap["affected_projects"])
    merged_ids, merged_projs = _merge_affected_projects(merged_projs, active_run_projs)
    merged_ids, merged_projs = _merge_affected_projects(merged_projs, extra_projs)
    final_reason = str(reason or "").strip()[:300] or drain_reason

    if not (was_draining or merged_ids or active_ids_clean or final_reason):
        return None

    record: dict[str, Any] = {
        "saved_at": utc_now_iso(),
        "previous_pid": os.getpid(),
        "mode": "graceful" if was_draining else "immediate",
        "drain_mode": drain_mode if was_draining else None,
        "force": bool(force),
        "reason": final_reason or ("Graceful server restart" if was_draining else "Server restart"),
        "affected_project_ids": merged_ids,
        "affected_projects": merged_projs,
        "active_runs_at_restart": active_ids_clean,
    }
    has_explicit_auto_resume = (
        isinstance(extra_fields, dict) and "auto_resume_threads" in extra_fields
    )
    if not has_explicit_auto_resume and (was_draining or merged_projs):
        pulse_mod = getattr(srv, "_pulse", None)
        if pulse_mod is None:
            try:
                import pulse as pulse_mod
            except Exception:
                pulse_mod = None
        collect_fn = getattr(pulse_mod, "collect_auto_resume_threads", None)
        if callable(collect_fn):
            try:
                record["auto_resume_threads"] = collect_fn(srv, merged_projs)
                record["auto_resume_consumed"] = False
            except Exception:
                pass
    if isinstance(extra_fields, dict):
        # wp-4y0.40: Pulse upgrades ``active_runs_at_restart`` from a bare ID
        # list to compact run summaries; both forms are valid for consumers.
        overridable = (
            "mode", "reason", "auto_resume_threads", "auto_resume_consumed",
            "active_runs_at_restart",
        )
        for k, v in extra_fields.items():
            if k not in record or k in overridable:
                record[k] = copy.deepcopy(v)
    if "auto_resume_threads" in record and "auto_resume_consumed" not in record:
        record["auto_resume_consumed"] = False
    target = resolve_pending_resume_path(srv)
    _atomic_write_json(target, record)
    return record


def mark_pending_restart_resume_consumed(srv: Any = None) -> dict[str, Any] | None:
    """Atomically mark ``auto_resume_consumed = True`` in ``pending-restart-resume.json``.

    Returns the updated record when the transition ``False -> True`` succeeded,
    or ``None`` if the file is missing, invalid, or already consumed.
    """
    with _DRAIN_LOCK:
        rec = load_pending_restart_resume(srv)
        if not isinstance(rec, dict) or rec.get("auto_resume_consumed"):
            return None
        updated = copy.deepcopy(rec)
        updated["auto_resume_consumed"] = True
        updated["auto_resume_consumed_at"] = utc_now_iso()
        target = resolve_pending_resume_path(srv)
        _atomic_write_json(target, updated)
        return updated


def _dedupe_str_ids(existing: Any, added: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for src in (existing if isinstance(existing, list) else [], added or []):
        for raw in src:
            s = str(raw or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def record_pending_restart_resume_woken(
    srv: Any = None,
    *,
    woken_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    """Persist successfully woken Lead IDs and clear transient retry errors."""
    with _DRAIN_LOCK:
        target = resolve_pending_resume_path(srv)
        if not target.is_file():
            return None
        rec = load_pending_restart_resume(srv)
        if not isinstance(rec, dict):
            return None
        updated = copy.deepcopy(rec)
        merged_woken = _dedupe_str_ids(updated.get("auto_resume_woken_ids"), woken_ids)
        if merged_woken:
            updated["auto_resume_woken_ids"] = merged_woken
        updated.pop("auto_resume_errors", None)
        updated.pop("auto_resume_exhausted", None)
        _atomic_write_json(target, updated)
        return updated


def rollback_pending_restart_resume_consumed(
    srv: Any = None,
    *,
    woken_ids: list[str] | None = None,
    errors: list[dict[str, str]] | None = None,
    max_retries: int = 3,
) -> dict[str, Any] | None:
    """Roll back ``auto_resume_consumed`` after wake failures so remaining Leads can retry.

    Preserves ``auto_resume_woken_ids`` so Leads already woken before a partial
    failure are never double-woken on retry, increments ``auto_resume_retry_count``,
    and stops rolling back once ``retry_count >= max_retries``. Never resurrects a
    dismissed ``pending-restart-resume.json``.
    """
    cap = max(1, int(max_retries))
    with _DRAIN_LOCK:
        target = resolve_pending_resume_path(srv)
        if not target.is_file():
            return None
        rec = load_pending_restart_resume(srv)
        if not isinstance(rec, dict):
            return None
        updated = copy.deepcopy(rec)
        merged_woken = _dedupe_str_ids(updated.get("auto_resume_woken_ids"), woken_ids)
        if merged_woken:
            updated["auto_resume_woken_ids"] = merged_woken
        retry_count = int(updated.get("auto_resume_retry_count") or 0) + 1
        updated["auto_resume_retry_count"] = retry_count
        updated["auto_resume_last_error_at"] = utc_now_iso()
        updated["auto_resume_errors"] = copy.deepcopy(list(errors or []))
        if retry_count < cap:
            updated["auto_resume_consumed"] = False
            updated.pop("auto_resume_consumed_at", None)
            updated["auto_resume_exhausted"] = False
        else:
            updated["auto_resume_consumed"] = True
            updated["auto_resume_exhausted"] = True
        _atomic_write_json(target, updated)
        return updated


def load_pending_restart_resume(srv: Any = None) -> dict[str, Any] | None:
    """Read ``pending-restart-resume.json`` if present and valid; else None."""
    target = resolve_pending_resume_path(srv)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def dismiss_pending_restart_resume(srv: Any = None) -> bool:
    """Remove ``pending-restart-resume.json``. Returns True if a file existed."""
    target = resolve_pending_resume_path(srv)
    existed = target.is_file()
    if existed:
        try:
            target.unlink()
        except FileNotFoundError:
            existed = False
    return existed
