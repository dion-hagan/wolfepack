#!/usr/bin/env python3
"""Pulse Release-Window Checkpoints — clock-aligned drain locks & auto-restart.

Extracted stdlib-only core module for WolfeDen (wp-4y0.7) providing:
- Validated Pulse configuration keys persisted via ``/api/config``:
  ``pulse_enabled``, ``pulse_interval_min``, ``pulse_wind_down_min``,
  ``pulse_grace_sec``, ``pulse_skip_if_clean``
- Clock-aligned release window math (hourly ``:00`` at the 60-minute default;
  e.g. ``:00`` / ``:30`` when ``interval_min`` is 30 and ``60 % interval_min == 0``)
  with strictly UTC ISO-8601 (``Z``) timestamps
- Cached Git drift detection (``git rev-list --count <boot_sha>..HEAD``)
- Pulse phase state machine:
  ``sprint`` -> ``wind_down`` -> ``lock_drain`` -> ``restarting`` (and ``skipped``)
- Integration with ``restart_drain`` (wp-17n): enters graceful drain at the lock
  boundary, waits for active runs to reach 0 or soft grace (``pulse_grace_sec``)
  to elapse, writes active Lead Alpha auto-resume manifest into
  ``pending-restart-resume.json``, and triggers the server restart hook
- Idempotent single-fire boot auto-resume hook (wp-4y0.40: no post-Pulse work
  drops — Ready-Queue opt-in / unread-memo projects and interrupted
  non-Lead Alpha/Beta seats resume even when ``active_runs`` hit 0)
- Concise 1-line ``format_pulse_banner(status)`` context banner for agents

Safety rails:
- Background auto-tick / auto-restart is disabled when ``WOLFEDEN_DISABLE_PULSE``
  is truthy (set automatically in ``tests/_isolation.py``).
- All timestamps are strictly ISO-8601 UTC (``Z``); UI formats in browser local TZ.
"""
from __future__ import annotations

import copy
import datetime
import os
import pathlib
import subprocess
import threading
import time
from typing import Any, Callable

import restart_drain as _restart_drain
import update_tx as _update_tx  # wp-3qi.6: A/B update-transaction interlock

DEFAULT_BOOT_WATCHDOG_S = 30.0

DEFAULT_PULSE_ENABLED = True
DEFAULT_PULSE_INTERVAL_MIN = 60
MIN_PULSE_INTERVAL_MIN = 10
MAX_PULSE_INTERVAL_MIN = 60

DEFAULT_PULSE_WIND_DOWN_MIN = 5
MIN_PULSE_WIND_DOWN_MIN = 1
MAX_PULSE_WIND_DOWN_MIN = 15

DEFAULT_PULSE_GRACE_SEC = 180
MIN_PULSE_GRACE_SEC = 30
MAX_PULSE_GRACE_SEC = 600

DEFAULT_PULSE_SKIP_IF_CLEAN = True

ALLOWED_PULSE_PHASES = ("sprint", "wind_down", "lock_drain", "restarting", "skipped")
PULSE_CONFIG_KEYS = (
    "pulse_enabled",
    "pulse_interval_min",
    "pulse_wind_down_min",
    "pulse_grace_sec",
    "pulse_skip_if_clean",
)

DEFAULT_DRIFT_CACHE_TTL_S = 15.0
DEFAULT_PULSE_TICK_INTERVAL_S = 5.0
DEFAULT_SSE_TICK_INTERVAL_S = 30.0


def utc_now() -> datetime.datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.datetime.now(datetime.timezone.utc)


def to_utc_iso(dt: datetime.datetime | None) -> str | None:
    """Format a datetime strictly as ISO-8601 UTC with trailing ``Z``."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc_iso(raw: str | None) -> datetime.datetime | None:
    """Parse an ISO-8601 UTC string into a timezone-aware UTC datetime."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def is_pulse_disabled_by_env() -> bool:
    """True when ``WOLFEDEN_DISABLE_PULSE`` disables background auto-restart ticks."""
    raw = str(os.environ.get("WOLFEDEN_DISABLE_PULSE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def normalize_pulse_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return normalized, bounded Pulse configuration values from raw config dict."""
    raw = cfg if isinstance(cfg, dict) else {}
    enabled_raw = raw.get("pulse_enabled", DEFAULT_PULSE_ENABLED)
    enabled = bool(enabled_raw) if isinstance(enabled_raw, bool) else DEFAULT_PULSE_ENABLED

    interval = _clamp_int(
        raw.get("pulse_interval_min", DEFAULT_PULSE_INTERVAL_MIN),
        DEFAULT_PULSE_INTERVAL_MIN,
        MIN_PULSE_INTERVAL_MIN,
        MAX_PULSE_INTERVAL_MIN,
    )
    wind_down = _clamp_int(
        raw.get("pulse_wind_down_min", DEFAULT_PULSE_WIND_DOWN_MIN),
        DEFAULT_PULSE_WIND_DOWN_MIN,
        MIN_PULSE_WIND_DOWN_MIN,
        MAX_PULSE_WIND_DOWN_MIN,
    )
    if wind_down >= interval:
        wind_down = max(MIN_PULSE_WIND_DOWN_MIN, interval - 1)

    grace = _clamp_int(
        raw.get("pulse_grace_sec", DEFAULT_PULSE_GRACE_SEC),
        DEFAULT_PULSE_GRACE_SEC,
        MIN_PULSE_GRACE_SEC,
        MAX_PULSE_GRACE_SEC,
    )
    skip_raw = raw.get("pulse_skip_if_clean", DEFAULT_PULSE_SKIP_IF_CLEAN)
    skip_clean = bool(skip_raw) if isinstance(skip_raw, bool) else DEFAULT_PULSE_SKIP_IF_CLEAN

    return {
        "pulse_enabled": enabled,
        "pulse_interval_min": interval,
        "pulse_wind_down_min": wind_down,
        "pulse_grace_sec": grace,
        "pulse_skip_if_clean": skip_clean,
    }


def validate_pulse_config_updates(
    payload: dict[str, Any],
    *,
    current_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly validate any ``pulse_*`` keys in a ``/api/config`` write payload.

    Raises ``ValueError`` if any value has an invalid type, falls outside its
    allowed bounds, or violates ``pulse_wind_down_min < pulse_interval_min``.
    """
    updates: dict[str, Any] = {}
    cur = normalize_pulse_config(current_cfg)

    if "pulse_enabled" in payload:
        val = payload["pulse_enabled"]
        if not isinstance(val, bool):
            raise ValueError("pulse_enabled must be a boolean")
        updates["pulse_enabled"] = val

    if "pulse_interval_min" in payload:
        val = payload["pulse_interval_min"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError("pulse_interval_min must be an integer between 10 and 60")
        if not (MIN_PULSE_INTERVAL_MIN <= val <= MAX_PULSE_INTERVAL_MIN):
            raise ValueError("pulse_interval_min must be between 10 and 60")
        updates["pulse_interval_min"] = val

    if "pulse_wind_down_min" in payload:
        val = payload["pulse_wind_down_min"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError("pulse_wind_down_min must be an integer between 1 and 15")
        if not (MIN_PULSE_WIND_DOWN_MIN <= val <= MAX_PULSE_WIND_DOWN_MIN):
            raise ValueError("pulse_wind_down_min must be between 1 and 15")
        updates["pulse_wind_down_min"] = val

    if "pulse_grace_sec" in payload:
        val = payload["pulse_grace_sec"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError("pulse_grace_sec must be an integer between 30 and 600")
        if not (MIN_PULSE_GRACE_SEC <= val <= MAX_PULSE_GRACE_SEC):
            raise ValueError("pulse_grace_sec must be between 30 and 600")
        updates["pulse_grace_sec"] = val

    if "pulse_skip_if_clean" in payload:
        val = payload["pulse_skip_if_clean"]
        if not isinstance(val, bool):
            raise ValueError("pulse_skip_if_clean must be a boolean")
        updates["pulse_skip_if_clean"] = val

    eff_interval = updates.get("pulse_interval_min", cur["pulse_interval_min"])
    eff_wind_down = updates.get("pulse_wind_down_min", cur["pulse_wind_down_min"])
    if eff_wind_down >= eff_interval:
        raise ValueError(
            "pulse_wind_down_min (%d) must be less than pulse_interval_min (%d)"
            % (eff_wind_down, eff_interval)
        )
    return updates


def compute_window_bounds(
    now: datetime.datetime,
    interval_min: int,
) -> tuple[datetime.datetime, datetime.datetime, int]:
    """Compute ``(prev_lock_dt, next_lock_dt, seconds_to_lock)`` in UTC.

    When ``60 % interval_min == 0`` (e.g. 30 -> ``:00``/``:30``, 15 -> ``:00/:15/:30/:45``,
    10/12/20/60), boundaries align cleanly to UTC hour subdivisions. For other
    intervals (e.g. 25, 45), epoch-aligned boundaries remain strictly periodic
    and monotonic across midnight without drift or discontinuity.
    """
    if now.tzinfo is None:
        dt = now.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = now.astimezone(datetime.timezone.utc)

    interval = max(MIN_PULSE_INTERVAL_MIN, min(MAX_PULSE_INTERVAL_MIN, int(interval_min)))
    period_sec = interval * 60
    ts = int(dt.timestamp())
    prev_ts = (ts // period_sec) * period_sec
    next_ts = prev_ts + period_sec
    prev_dt = datetime.datetime.fromtimestamp(prev_ts, tz=datetime.timezone.utc)
    next_dt = datetime.datetime.fromtimestamp(next_ts, tz=datetime.timezone.utc)
    seconds_to_lock = max(0, int(round((next_dt - dt).total_seconds())))
    return prev_dt, next_dt, seconds_to_lock


def detect_git_head(repo_dir: pathlib.Path | str) -> str | None:
    """Return current ``HEAD`` commit SHA for ``repo_dir``, or ``None`` if unavailable."""
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "timeout": 3.0,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            **run_kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip()
    return sha or None


def count_git_drift(repo_dir: pathlib.Path | str, boot_sha: str | None) -> int:
    """Return number of commits in ``<boot_sha>..HEAD`` (0 if clean or unavailable)."""
    sha = str(boot_sha or "").strip()
    if not sha:
        return 0
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "timeout": 3.0,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-list", "--count", f"{sha}..HEAD"],
            **run_kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if proc.returncode != 0:
        return 0
    try:
        return max(0, int((proc.stdout or "").strip()))
    except ValueError:
        return 0


def format_pulse_banner(status: dict[str, Any] | None) -> str:
    """Format a concise 1-line Pulse context banner for agent prompts.

    Returns ``""`` when Pulse is disabled or when clean in ``sprint`` phase
    (zero extra tokens when nothing has drifted).
    """
    if not isinstance(status, dict):
        return ""
    if not status.get("enabled", True):
        return ""
    phase = str(status.get("phase") or "sprint").strip().lower()
    drift = max(0, int(status.get("drift_commits") or 0))
    sec = max(0, int(status.get("seconds_to_lock") or 0))
    grace = max(0, int(status.get("grace_sec") or DEFAULT_PULSE_GRACE_SEC))

    if phase in ("sprint", "skipped") and drift == 0:
        return ""

    mins = max(1, (sec + 59) // 60) if sec > 0 else 0
    drift_str = "1 commit" if drift == 1 else ("%d commits" % drift)

    if phase == "lock_drain":
        return (
            "[Pulse: LOCK DRAIN | drift: %s | phase: lock_drain — "
            "finish current turn cleanly; soft grace %ds]"
        ) % (drift_str, grace)
    if phase == "restarting":
        return (
            "[Pulse: RESTARTING | drift: %s | phase: restarting — "
            "server checkpoint restart in progress]"
        ) % drift_str
    if phase == "wind_down":
        return (
            "[Pulse: %dm to lock | drift: %s | phase: wind_down — "
            "wrap/commit WIP and hold new Pup spawns]"
        ) % (mins, drift_str)
    if phase == "skipped":
        return (
            "[Pulse: %dm to lock | drift: %s | phase: skipped — "
            "upcoming release window skipped]"
        ) % (mins, drift_str)
    return "[Pulse: %dm to lock | drift: %s | phase: sprint]" % (mins, drift_str)


def inject_pulse_banner(prompt_text: str, status: dict[str, Any] | None) -> str:
    """Prepend the Pulse context banner to ``prompt_text`` when warranted (idempotent)."""
    if not isinstance(prompt_text, str):
        return prompt_text
    if "[Pulse:" in prompt_text:
        return prompt_text
    banner = format_pulse_banner(status)
    if not banner:
        return prompt_text
    return banner + "\n\n" + prompt_text


INTERRUPTED_LEAD_ROLES = ("alpha", "beta", "manager")


def _project_status_is_active(proj: dict[str, Any]) -> bool:
    """Ready-Queue parity: never resume paused/completed/archived projects."""
    return str(proj.get("status") or "active").strip().lower() == "active"


def _project_has_unread_memos(pid: str) -> bool:
    """True when the project's Bridge inbox holds unread memos (never raises)."""
    try:
        import bridge as _bridge_mod

        return int(_bridge_mod.unread_inbox_count(pid)) > 0
    except Exception:
        return False


def _scan_zero_run_resume_projects(st: dict[str, Any]) -> list[dict[str, Any]]:
    """Projects that must resume even with zero active runs (wp-4y0.40).

    Closes the wind_down Auto-Resume Paradox (retro brg_1363139f78 #1): an Alpha
    that obeys ``wind_down`` stops spawning, ``active_runs`` drops to 0 by
    ``lock_drain`` and the drain snapshot lists no affected projects. Every
    active (non-archived) project that opted into Ready-Queue Auto-Wake
    (``auto_drain_ready``, default off — matching ``ready_queue_watcher``) or
    that holds unread Bridge inbox memos still owes its Lead a resume turn.
    """
    out: list[dict[str, Any]] = []
    for p in st.get("projects") or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        pid = str(p["id"])
        if not _project_status_is_active(p):
            continue
        if bool(p.get("auto_drain_ready", False)) or _project_has_unread_memos(pid):
            out.append({
                "id": pid,
                "slug": str(p.get("slug") or ""),
                "name": str(p.get("name") or pid),
                "active_run_ids": [],
            })
    return out


def _resolve_lead_candidates(
    proj: dict[str, Any],
    active_rids: list[str],
) -> list[tuple[str, str]]:
    """Resolve ``(lead_thread_id, lead_alpha_handle)`` resume targets for one project.

    For v3 multi-pack projects, prefer the Pack(s) whose threads were active;
    unmapped active runs belong to the primary Pack (matching projects.py), so
    also include the primary Lead whenever any active run is unmapped. Packs
    without a ``lead_thread_id`` are skipped (wp-4y0.40): when the active runs
    cannot be served by a Pack lead, fall back to the project Lead, else to any
    Pack with a live ``lead_thread_id`` so a leadless primary never drops it.
    """
    primary_tid = str(proj.get("lead_thread_id") or "").strip()
    primary_handle = str(proj.get("lead_alpha_handle") or "")

    candidates: list[tuple[str, str]] = []
    packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
    thread_packs = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}
    has_unmapped_run = False
    if packs and active_rids and thread_packs:
        packs_by_id = {
            str(pk.get("id") or "").strip(): pk
            for pk in packs
            if isinstance(pk, dict) and str(pk.get("id") or "").strip()
        }
        for rid in active_rids:
            pk_id = str(thread_packs.get(rid) or "").strip()
            pk = packs_by_id.get(pk_id) if pk_id else None
            pk_tid = str(pk.get("lead_thread_id") or "").strip() if isinstance(pk, dict) else ""
            if pk_tid:
                candidates.append((pk_tid, str(pk.get("lead_alpha_handle") or primary_handle)))
            else:
                has_unmapped_run = True
    if not candidates or has_unmapped_run:
        if primary_tid:
            candidates.append((primary_tid, primary_handle))
        elif packs:
            for pk in packs:
                if isinstance(pk, dict):
                    pk_tid = str(pk.get("lead_thread_id") or "").strip()
                    if pk_tid:
                        candidates.append((pk_tid, str(pk.get("lead_alpha_handle") or primary_handle)))
                        break
    return candidates


def collect_auto_resume_threads(
    srv: Any,
    affected_projects: list[dict[str, Any]] | None = None,
    *,
    active_runs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect active Project Lead Alpha (and Den Lead) targets for post-restart auto-resume.

    wp-4y0.40 (retro brg_1363139f78): when ``active_runs`` is given and empty at
    ``lock_drain`` — the wind_down Auto-Resume Paradox, where Alphas obeyed
    wind-down and every run finished before the checkpoint — the zero-run scan
    below still resumes Ready-Queue opt-in and unread-memo projects. Running
    non-Lead Alpha/Beta/manager seats are appended as ``interrupted_self``
    entries so specialist Alphas are never silently killed without resume, and
    per-project ``interrupted_runs`` context rides on each project entry.
    """
    out: list[dict[str, Any]] = []
    seen_tids: set[str] = set()

    try:
        st = srv._projects.load_projects_state() or {}
    except Exception:
        st = {}
    projects_by_id: dict[str, dict[str, Any]] = {}
    for p in st.get("projects") or []:
        if isinstance(p, dict) and p.get("id"):
            projects_by_id[str(p["id"])] = p

    work_items = [item for item in (affected_projects or []) if isinstance(item, dict)]
    if active_runs is not None and not active_runs:
        known_pids = {str(item.get("id") or "").strip() for item in work_items}
        for extra in _scan_zero_run_resume_projects(st):
            if str(extra.get("id") or "").strip() not in known_pids:
                work_items.append(extra)

    # Interrupted-run context per project: compact child/worker summaries (wp-4y0.40).
    runs_by_pid: dict[str, list[dict[str, Any]]] = {}
    for r in active_runs or []:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "").strip()
        run_pid = str(r.get("project_id") or "").strip()
        if not rid or not run_pid:
            continue
        runs_by_pid.setdefault(run_pid, []).append({
            "id": rid,
            "role": str(r.get("role") or ""),
            "label": str(r.get("label") or r.get("title") or ""),
        })

    for item in work_items:
        pid = str(item.get("id") or "").strip()
        if not pid:
            continue
        proj = projects_by_id.get(pid) or {}
        active_rids = [str(r or "").strip() for r in (item.get("active_run_ids") or []) if str(r or "").strip()]

        for lead_tid, lead_handle in _resolve_lead_candidates(proj, active_rids):
            if not lead_tid or lead_tid in seen_tids:
                continue
            seen_tids.add(lead_tid)
            entry: dict[str, Any] = {
                "project_id": pid,
                "project_slug": str(proj.get("slug") or item.get("slug") or ""),
                "project_name": str(proj.get("name") or item.get("name") or pid),
                "lead_thread_id": lead_tid,
                "lead_alpha_handle": lead_handle,
                "active_run_ids": list(active_rids),
                "role": "alpha",
            }
            interrupted = [r for r in runs_by_pid.get(pid, []) if r["id"] != lead_tid]
            if interrupted:
                entry["interrupted_runs"] = interrupted
            out.append(entry)

    # wp-4y0.40: interrupted running non-Lead Alpha/Beta/manager seats resume on
    # their own so specialist Alphas are never silently killed without resume.
    for r in active_runs or []:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "").strip()
        r_role = str(r.get("role") or "").strip().lower()
        if not rid or rid in seen_tids or r_role not in INTERRUPTED_LEAD_ROLES:
            continue
        seen_tids.add(rid)
        pid = str(r.get("project_id") or "").strip()
        out.append({
            "project_id": pid,
            "project_slug": str(r.get("project_slug") or ""),
            "project_name": str(r.get("project_name") or pid),
            "lead_thread_id": rid,
            "lead_alpha_handle": str(r.get("label") or r.get("title") or ""),
            "active_run_ids": [rid],
            "role": r_role,
            "interrupted_self": True,
        })

    # wp-bl9.3 (M4): a REGISTERED domain-Alpha seat (including non-default seats
    # across all Packs) owes its restart a resume turn ONLY when it was
    # INTERRUPTED — its thread ran at the checkpoint — or it still owes a
    # durable pending/failed stack cutover; an idle live seat is not woken by
    # every checkpoint restart. Legacy single-Alpha leads, interrupted runs and
    # the Den Lead keep their existing shapes/semantics; ``seen_tids``
    # guarantees no thread is ever collected twice (no double resume), and seat
    # discovery positively validates each thread (live Alpha role + thread_
    # projects / thread_packs attribution) via stack_cutover — the registry
    # alone never admits a seat here. The session snapshot is refreshed PER
    # PROJECT (M4.2) so one stale list never mis-validates the next project's
    # seats.
    try:
        import stack_cutover as _stack_cutover
    except Exception:
        _stack_cutover = None
    if _stack_cutover is not None:
        for item in work_items:
            pid = str(item.get("id") or "").strip()
            proj = projects_by_id.get(pid) or {}
            packs = [p for p in (proj.get("packs") or []) if isinstance(p, dict)]
            if not pid or not proj or not packs:
                continue
            # wp-bl9.3 (M4.2): a fresh session snapshot for THIS project — the
            # list cached across projects goes stale between Packs.
            try:
                seat_sessions = srv._list_sessions() or []
            except Exception:
                seat_sessions = []
            active_rids = {str(r or "").strip() for r in (item.get("active_run_ids") or [])}
            for pack in packs:
                try:
                    discs = _stack_cutover.discover_live_registered_seats(
                        srv, proj, pack, sessions=seat_sessions
                    )
                except Exception:
                    discs = []
                discovered_handles: set[str] = set()
                for disc in discs:
                    handle = str(disc.get("handle") or "").strip()
                    if handle:
                        discovered_handles.add(handle)
                    registered_tid = str(disc.get("registered_thread_id") or "").strip()
                    tid = str(disc.get("thread_id") or "").strip()
                    if not tid:
                        continue
                    owed_state = str(
                        (disc.get("seat") or {}).get("cutover_state") or ""
                    ).strip().lower()
                    owed = owed_state in ("pending", "failed")
                    interrupted = tid in active_rids or registered_tid in active_rids
                    # wp-bl9.3 (M4.1): idle seats without a cutover debt are
                    # left alone — a checkpoint restart wakes nobody who was not
                    # interrupted and owes no handoff.
                    if not (interrupted or owed):
                        continue
                    if tid in seen_tids:
                        continue  # already collected (legacy lead / interrupted run)
                    seen_tids.add(tid)
                    seat_entry: dict[str, Any] = {
                        "project_id": pid,
                        "project_slug": str(proj.get("slug") or item.get("slug") or ""),
                        "project_name": str(proj.get("name") or item.get("name") or pid),
                        "lead_thread_id": tid,
                        "lead_alpha_handle": handle,
                        "active_run_ids": [tid] if interrupted else [],
                        "role": "alpha",
                    }
                    if interrupted:
                        seat_entry["interrupted_self"] = True
                    if owed:
                        seat_entry["stack_cutover_state"] = owed_state
                    out.append(seat_entry)
                # wp-bl9.3 (M4.1): a registered seat whose thread is NOT live
                # (offline) still owes a resume turn when it was interrupted at
                # the checkpoint or still owes a durable pending/failed cutover;
                # its handoff completes on the seat-launch / boot-retry path.
                for seat in srv._projects._pack_seats(pack):
                    handle = str(seat.get("handle") or "").strip()
                    if not handle or handle in discovered_handles:
                        continue
                    tid = str(seat.get("thread_id") or "").strip()
                    if not tid or tid in seen_tids:
                        continue
                    owed_state = str(seat.get("cutover_state") or "").strip().lower()
                    owed = owed_state in ("pending", "failed")
                    interrupted = tid in active_rids
                    if not (interrupted or owed):
                        continue
                    seen_tids.add(tid)
                    seat_entry = {
                        "project_id": pid,
                        "project_slug": str(proj.get("slug") or item.get("slug") or ""),
                        "project_name": str(proj.get("name") or item.get("name") or pid),
                        "lead_thread_id": tid,
                        "lead_alpha_handle": handle,
                        "active_run_ids": [tid] if interrupted else [],
                        "role": "alpha",
                    }
                    if interrupted:
                        seat_entry["interrupted_self"] = True
                    if owed:
                        seat_entry["stack_cutover_state"] = owed_state
                    out.append(seat_entry)

    # Also include live Den Lead seat when configured so portfolio coordination resumes.
    try:
        dl = srv._projects.load_den_lead() or {}
    except Exception:
        dl = {}
    dl_tid = str(dl.get("thread_id") or "").strip()
    if dl_tid and dl_tid not in seen_tids:
        seen_tids.add(dl_tid)
        out.append({
            "project_id": "den",
            "project_slug": "den",
            "project_name": "Den Lead",
            "lead_thread_id": dl_tid,
            "lead_alpha_handle": str(dl.get("alpha_handle") or ""),
            "active_run_ids": [],
            "role": "den_lead",
        })
    return out


def run_boot_auto_resume(
    srv: Any,
    *,
    wake_lead_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    max_retries: int = 3,
) -> dict[str, Any]:
    """Consume a pending auto-resume manifest on boot and wake listed Leads safely.

    Marks ``auto_resume_consumed = True`` atomically BEFORE dispatching wakes so a
    concurrent call or crash during boot cannot double-wake Lead Alphas, while
    keeping ``pending-restart-resume.json`` intact for the UI post-restart banner
    until dismissed. If any wake fails or raises, persists already-woken Lead IDs
    and rolls back ``auto_resume_consumed = False`` (up to ``max_retries``) so
    only the failed Leads retry without double-waking already-woken or active ones.
    """
    rec = _restart_drain.load_pending_restart_resume(srv)
    if not isinstance(rec, dict):
        return {"ran": False, "already_consumed": False, "woken": [], "skipped": [], "errors": [], "rolled_back": False}
    if rec.get("auto_resume_consumed"):
        return {"ran": False, "already_consumed": True, "woken": [], "skipped": [], "errors": [], "rolled_back": False}
    threads = rec.get("auto_resume_threads")
    if not isinstance(threads, list) or not threads:
        return {"ran": False, "already_consumed": False, "woken": [], "skipped": [], "errors": [], "rolled_back": False}

    updated = _restart_drain.mark_pending_restart_resume_consumed(srv)
    if updated is None:
        return {"ran": False, "already_consumed": True, "woken": [], "skipped": [], "errors": [], "rolled_back": False}

    wake_fn = wake_lead_fn or getattr(srv, "_wake_pulse_auto_resume_thread", None)
    if not callable(wake_fn):
        errors = [{"thread_id": "", "error": "wake_lead_fn unavailable"}]
        rb = _restart_drain.rollback_pending_restart_resume_consumed(
            srv, woken_ids=[], errors=errors, max_retries=max_retries
        )
        return {
            "ran": False,
            "already_consumed": False,
            "woken": [],
            "skipped": [],
            "errors": errors,
            "rolled_back": bool(isinstance(rb, dict) and not rb.get("auto_resume_consumed")),
            "retry_count": int((rb or {}).get("auto_resume_retry_count") or 0),
            "pulse_window": updated.get("pulse_window"),
        }

    # wp-bl9.3 (M2.3): Pulse boot resume is one of the two durable retry paths
    # for a partially completed stack cutover (the seat launch path is the
    # other). Best effort, and BEFORE the wakes dispatch: every project named by
    # the manifest gets its pending/failed seats retried, so a handoff the
    # checkpoint restart interrupted completes here. A retry failure never
    # breaks the resume.
    try:
        import stack_cutover as _stack_cutover
    except Exception:
        _stack_cutover = None
    if _stack_cutover is not None:
        retry_pids: list[str] = []
        for entry in threads:
            if not isinstance(entry, dict):
                continue
            e_pid = str(entry.get("project_id") or "").strip()
            if e_pid and e_pid != "den" and e_pid not in retry_pids:
                retry_pids.append(e_pid)
        for e_pid in retry_pids:
            try:
                proj_rec = next(
                    (p for p in (srv._projects.load_projects_state() or {}).get("projects") or []
                     if isinstance(p, dict) and str(p.get("id") or "") == e_pid),
                    None,
                )
                if proj_rec is not None:
                    _stack_cutover.retry_pending_seat_cutovers(srv, proj_rec)
            except Exception:
                continue

    is_busy_fn = getattr(srv, "_is_session_busy", None)
    already_woken: set[str] = {
        str(x).strip() for x in (updated.get("auto_resume_woken_ids") or []) if str(x or "").strip()
    }
    seen_tids: set[str] = set()
    woken: list[str] = []
    skipped: list[str] = []
    errors: list[dict[str, str]] = []

    for entry in threads:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("lead_thread_id") or "").strip()
        if not tid:
            continue
        if tid in seen_tids or tid in already_woken:
            skipped.append(tid)
            continue
        seen_tids.add(tid)
        if callable(is_busy_fn):
            try:
                if bool(is_busy_fn(tid)):
                    skipped.append(tid)
                    continue
            except Exception:
                pass
        # wp-bl9.13: an offline Den Lead seat cannot be woken through the
        # parent-callback queue (delivery returns parent_missing and the
        # manifest would exhaust its retries). Boot a fresh seat carrying the
        # resume message instead; the launch path supplies the canonical
        # bootstrap context and unread #den memos ride as a boot digest.
        if str(entry.get("role") or "").strip() == "den_lead":
            try:
                import den_inbox_wake as _den_inbox_wake
                if _den_inbox_wake.resume_den_lead_seat_if_offline(srv, entry, updated):
                    woken.append(tid)
                    already_woken.add(tid)
                    continue
            except Exception:
                pass
        try:
            ok = bool(wake_fn(entry, updated))
            if ok:
                woken.append(tid)
                already_woken.add(tid)
            else:
                errors.append({"thread_id": tid, "error": "wake returned False"})
        except Exception as exc:
            errors.append({"thread_id": tid, "error": str(exc)})

    rolled_back = False
    retry_count = int(updated.get("auto_resume_retry_count") or 0)
    if errors:
        rb = _restart_drain.rollback_pending_restart_resume_consumed(
            srv,
            woken_ids=woken,
            errors=errors,
            max_retries=max_retries,
        )
        rolled_back = bool(isinstance(rb, dict) and not rb.get("auto_resume_consumed"))
        if isinstance(rb, dict):
            retry_count = int(rb.get("auto_resume_retry_count") or retry_count)
    elif woken or updated.get("auto_resume_errors"):
        _restart_drain.record_pending_restart_resume_woken(srv, woken_ids=woken)

    return {
        "ran": True,
        "already_consumed": False,
        "woken": woken,
        "skipped": skipped,
        "errors": errors,
        "rolled_back": rolled_back,
        "retry_count": retry_count,
        "pulse_window": updated.get("pulse_window"),
    }


def demo_pulse_status(now: datetime.datetime | None = None) -> dict[str, Any]:
    """Synthetic public-safe Pulse status payload for ``DEMO_MODE``."""
    dt = now or utc_now()
    _prev_dt, next_dt, sec = compute_window_bounds(dt, DEFAULT_PULSE_INTERVAL_MIN)
    return {
        "ok": True,
        "enabled": True,
        "phase": "sprint",
        "boot_sha": "demo000",
        "head_sha": "demo000",
        "drift_commits": 0,
        "next_lock_at": to_utc_iso(next_dt),
        "seconds_to_lock": sec,
        "interval_min": DEFAULT_PULSE_INTERVAL_MIN,
        "wind_down_min": DEFAULT_PULSE_WIND_DOWN_MIN,
        "grace_sec": DEFAULT_PULSE_GRACE_SEC,
        "skip_if_clean": True,
        "clock_aligned": True,
        "skipped_window_at": None,
        "drain_started_at": None,
        "grace_deadline_at": None,
        "grace_remaining_sec": None,
        "active_count": 0,
        "draining": False,
        "restarting": False,
        "server_time_utc": to_utc_iso(dt),
    }


class PulseController:
    """Clock-aligned Pulse checkpoint state machine & background ticker."""

    def __init__(
        self,
        srv: Any,
        *,
        repo_dir: pathlib.Path | str | None = None,
        boot_sha: str | None = None,
        now_fn: Callable[[], datetime.datetime] | None = None,
        drift_provider: Callable[[str | None], int] | None = None,
        restart_executor: Callable[..., dict[str, Any]] | None = None,
        drift_cache_ttl_s: float = DEFAULT_DRIFT_CACHE_TTL_S,
        tick_interval_s: float = DEFAULT_PULSE_TICK_INTERVAL_S,
        sse_tick_interval_s: float = DEFAULT_SSE_TICK_INTERVAL_S,
        # wp-3qi.6: A/B update-transaction interlock seams. Every hook is
        # optional; tests inject them to stay hermetic (no live ~/.wolfepack).
        update_tx_reader: Callable[[], dict[str, Any] | None] | None = None,
        update_tx_local_dir: pathlib.Path | str | None = None,
        worker_teardown_fn: Callable[..., dict[str, Any]] | None = None,
        gate_card_sink: Callable[[dict[str, Any]], None] | None = None,
        boot_uptime_provider: Callable[[], float] | None = None,
        boot_watchdog_s: float = DEFAULT_BOOT_WATCHDOG_S,
    ) -> None:
        self._srv = srv
        self._repo_dir = pathlib.Path(repo_dir) if repo_dir is not None else pathlib.Path(
            getattr(srv, "ROOT", pathlib.Path(__file__).resolve().parent.parent.parent)
        )
        self._now_fn = now_fn or utc_now
        self._drift_provider = drift_provider
        self._restart_executor = restart_executor
        self._drift_cache_ttl_s = max(0.0, float(drift_cache_ttl_s))
        self._tick_interval_s = max(0.5, float(tick_interval_s))
        self._sse_tick_interval_s = max(1.0, float(sse_tick_interval_s))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._boot_sha: str | None = (
            str(boot_sha).strip() if boot_sha is not None else detect_git_head(self._repo_dir)
        ) or None
        self._cached_drift: int = 0
        self._cached_head_sha: str | None = self._boot_sha
        # Seed the drift clock when the real git environment is in play so HTTP
        # threads never block on a synchronous git call: get_drift_commits
        # serves the boot-sha cache and refreshes in the background. With an
        # injected drift_provider (tests) stay at 0.0 so the cheap provider
        # path runs synchronously as before.
        self._drift_checked_mono: float = (
            time.monotonic() if (self._drift_provider is None and self._boot_sha is not None) else 0.0
        )
        self._drift_refresh_inflight: bool = False

        cfg = self._read_pulse_config()
        boot_now = self._now_fn()
        prev_dt, _next_dt, _sec = compute_window_bounds(boot_now, cfg["pulse_interval_min"])
        self._last_interval_min: int = cfg["pulse_interval_min"]
        self._last_handled_window_ts: int = int(prev_dt.timestamp())

        self._skipped_window_at: str | None = None
        self._last_clean_skip_at: str | None = None
        self._in_lock_drain: bool = False
        self._restarting: bool = False
        self._drain_started_at: datetime.datetime | None = None
        self._drain_window_at: str | None = None
        self._drain_reason: str = ""
        self._drain_force: bool = False
        # wp-4y0.40: projects seen active during this cycle's wind_down /
        # lock_drain ticks. Merged into the restart manifest so an Alpha that
        # obeys wind_down (active runs drain to 0 before the checkpoint) never
        # loses its auto-resume. Cleared once the checkpoint restart executes.
        self._cycle_affected_projects: list[dict[str, Any]] = []
        self._last_phase: str | None = None
        self._last_sse_tick_mono: float = 0.0
        # wp-3qi.6 update-transaction interlock state.
        self._update_tx_reader = update_tx_reader
        self._update_tx_local_dir = (
            pathlib.Path(update_tx_local_dir) if update_tx_local_dir is not None else None
        )
        self._worker_teardown_fn = worker_teardown_fn
        self._gate_card_sink = gate_card_sink
        self._boot_mono = time.monotonic()
        self._boot_uptime_provider = boot_uptime_provider or (
            lambda: time.monotonic() - self._boot_mono
        )
        self._boot_watchdog_s = max(0.0, float(boot_watchdog_s))
        self._update_tx_swap_pending = False
        self._update_tx_id: str | None = None

    @property
    def boot_sha(self) -> str | None:
        return self._boot_sha

    def _read_pulse_config(self) -> dict[str, Any]:
        try:
            raw = self._srv._read_wolfeden_config()
        except Exception:
            raw = {}
        return normalize_pulse_config(raw)

    def _spawn_drift_refresh(self) -> None:
        def _runner() -> None:
            try:
                head_sha = detect_git_head(self._repo_dir)
                if self._boot_sha and head_sha and head_sha == self._boot_sha:
                    drift = 0
                else:
                    drift = count_git_drift(self._repo_dir, self._boot_sha)
                with self._lock:
                    self._cached_drift = drift
                    self._cached_head_sha = head_sha
                    self._drift_checked_mono = time.monotonic()
            finally:
                with self._lock:
                    self._drift_refresh_inflight = False

        threading.Thread(
            target=_runner,
            name="wolfeden-pulse-drift",
            daemon=True,
        ).start()

    def get_drift_commits(self, *, force_refresh: bool = False, allow_sync: bool = True) -> tuple[int, str | None]:
        """Return ``(drift_commits, head_sha)`` using a short TTL cache.

        HTTP threads pass ``allow_sync=False``: they never block on a
        synchronous git drift computation — the cached value is served and a
        background refresh is spawned instead.
        """
        now_mono = time.monotonic()
        cached: tuple[int, str | None] | None = None
        start_async = False
        with self._lock:
            if (
                not force_refresh
                and self._drift_checked_mono > 0.0
                and (now_mono - self._drift_checked_mono) < self._drift_cache_ttl_s
            ):
                return self._cached_drift, self._cached_head_sha
            if (
                not force_refresh
                and self._drift_provider is None
                and (self._drift_checked_mono > 0.0 or not allow_sync)
            ):
                cached = (self._cached_drift, self._cached_head_sha)
                if not self._drift_refresh_inflight:
                    self._drift_refresh_inflight = True
                    start_async = True

        if cached is not None:
            if start_async:
                try:
                    self._spawn_drift_refresh()
                except Exception:
                    with self._lock:
                        self._drift_refresh_inflight = False
            return cached

        if self._drift_provider is not None:
            try:
                drift = max(0, int(self._drift_provider(self._boot_sha)))
            except Exception:
                drift = 0
            head_sha = self._boot_sha if drift == 0 else None
        else:
            head_sha = detect_git_head(self._repo_dir)
            if self._boot_sha and head_sha and head_sha == self._boot_sha:
                drift = 0
            else:
                drift = count_git_drift(self._repo_dir, self._boot_sha)

        with self._lock:
            self._cached_drift = drift
            self._cached_head_sha = head_sha
            self._drift_checked_mono = time.monotonic()
        return drift, head_sha

    def invalidate_drift_cache(self) -> None:
        with self._lock:
            self._drift_checked_mono = 0.0

    def _publish_sse(self, event_name: str, payload: dict[str, Any]) -> None:
        try:
            self._srv._SIDEBAR_SSE_HUB.publish(event_name, payload)
        except Exception:
            pass

    def _active_runs_snapshot(self, *, use_cache: bool = True) -> dict[str, Any]:
        try:
            if use_cache:
                try:
                    sessions = self._srv._list_sessions(copy=False)
                except TypeError:
                    sessions = self._srv._list_sessions()
            else:
                try:
                    sessions = self._srv._list_sessions(use_cache=False)
                except TypeError:
                    sessions = self._srv._list_sessions()
        except Exception:
            sessions = []
        sessions = sessions if isinstance(sessions, list) else []
        try:
            den_ids = _restart_drain.get_den_lead_thread_ids(self._srv, sessions=sessions)
            return _restart_drain.collect_active_runs_snapshot(
                self._srv,
                exclude_thread_ids=den_ids,
                use_cache=use_cache,
                sessions=sessions,
            )
        except Exception:
            return {"active_count": 0, "active_runs": [], "affected_project_ids": [], "affected_projects": []}

    def _record_cycle_affected_projects(self, snap: dict[str, Any]) -> None:
        """Remember projects that still had active runs during this cycle (wp-4y0.40).

        Called on the ``wind_down`` / ``lock_drain`` ticks so a project whose
        Alpha obeyed wind-down (runs drained to 0 before the checkpoint) is not
        dropped from the restart manifest's auto-resume list. Cleared once the
        checkpoint restart executes.
        """
        try:
            projs = [
                p
                for p in (snap.get("affected_projects") or [])
                if isinstance(p, dict) and str(p.get("id") or "").strip()
            ]
        except Exception:
            return
        if not projs:
            return
        with self._lock:
            known = {str(p.get("id") or "") for p in self._cycle_affected_projects}
            for p in projs:
                pid = str(p.get("id") or "")
                if pid not in known:
                    self._cycle_affected_projects.append(copy.deepcopy(p))

    def _compute_status_locked(
        self,
        now: datetime.datetime,
        cfg: dict[str, Any],
        drift: int,
        head_sha: str | None,
        active_count: int | None = None,
    ) -> dict[str, Any]:
        interval_min = cfg["pulse_interval_min"]
        wind_down_min = cfg["pulse_wind_down_min"]
        grace_sec = cfg["pulse_grace_sec"]
        skip_if_clean = cfg["pulse_skip_if_clean"]
        enabled = cfg["pulse_enabled"]

        prev_dt, next_dt, seconds_to_lock = compute_window_bounds(now, interval_min)
        next_iso = to_utc_iso(next_dt)
        prev_iso = to_utc_iso(prev_dt)

        # Auto-clear expired manual skip once its target window has passed.
        if self._skipped_window_at:
            skip_dt = parse_utc_iso(self._skipped_window_at)
            if skip_dt is not None and now >= skip_dt:
                self._last_handled_window_ts = max(self._last_handled_window_ts, int(skip_dt.timestamp()))
                self._skipped_window_at = None

        srv_restarting = bool(getattr(self._srv, "_RESTART_IN_PROGRESS", False))
        draining_now = _restart_drain.is_draining()

        # If manual Cancel Drain exited drain mode, mirror that in Pulse state.
        if self._in_lock_drain and not draining_now and not (self._restarting or srv_restarting):
            self._in_lock_drain = False
            self._drain_started_at = None
            self._drain_window_at = None
            self._drain_reason = ""
            self._drain_force = False
            self._cycle_affected_projects = []

        grace_deadline_iso = None
        grace_remaining_sec = None
        if self._in_lock_drain and self._drain_started_at is not None:
            deadline = self._drain_started_at + datetime.timedelta(seconds=grace_sec)
            grace_deadline_iso = to_utc_iso(deadline)
            grace_remaining_sec = max(0, int(round((deadline - now).total_seconds())))

        # Determine phase.
        if self._restarting or srv_restarting:
            phase = "restarting"
        elif self._in_lock_drain:
            phase = "lock_drain"
        elif not enabled:
            phase = "sprint"
        elif self._skipped_window_at and self._skipped_window_at == next_iso:
            phase = "skipped"
        elif self._last_clean_skip_at and self._last_clean_skip_at == prev_iso and (now - prev_dt).total_seconds() < 5.0 and drift == 0 and skip_if_clean:
            phase = "skipped"
        elif seconds_to_lock <= wind_down_min * 60:
            if skip_if_clean and drift == 0:
                phase = "skipped"
            else:
                phase = "wind_down"
        else:
            phase = "sprint"

        return {
            "ok": True,
            "enabled": enabled,
            "phase": phase,
            "boot_sha": self._boot_sha,
            "head_sha": head_sha,
            "drift_commits": drift,
            "next_lock_at": next_iso,
            "seconds_to_lock": seconds_to_lock,
            "interval_min": interval_min,
            "wind_down_min": wind_down_min,
            "grace_sec": grace_sec,
            "skip_if_clean": skip_if_clean,
            "clock_aligned": (60 % interval_min == 0),
            "skipped_window_at": self._skipped_window_at,
            "last_clean_skip_at": self._last_clean_skip_at,
            "drain_started_at": to_utc_iso(self._drain_started_at),
            "drain_window_at": self._drain_window_at,
            "grace_deadline_at": grace_deadline_iso,
            "grace_remaining_sec": grace_remaining_sec,
            "active_count": active_count if active_count is not None else 0,
            "draining": bool(draining_now or self._in_lock_drain),
            "restarting": bool(self._restarting or srv_restarting),
            "proxy_managed": bool(getattr(self._srv, "_PROXY_MANAGED", False)),
            "server_time_utc": to_utc_iso(now),
        }

    def get_status(
        self,
        *,
        now: datetime.datetime | None = None,
        force_refresh_drift: bool = False,
        include_active_count: bool = True,
    ) -> dict[str, Any]:
        """Return full JSON-serializable Pulse status snapshot."""
        dt = now or self._now_fn()
        cfg = self._read_pulse_config()
        drift, head_sha = self.get_drift_commits(force_refresh=force_refresh_drift, allow_sync=force_refresh_drift)
        active_count = self._active_runs_snapshot(use_cache=True)["active_count"] if include_active_count else 0
        with self._lock:
            return self._compute_status_locked(dt, cfg, drift, head_sha, active_count=active_count)

    def skip_next_window(self, *, now: datetime.datetime | None = None) -> dict[str, Any]:
        """Skip the upcoming Pulse release window (auto-resets once it passes)."""
        dt = now or self._now_fn()
        cfg = self._read_pulse_config()
        drift, head_sha = self.get_drift_commits(force_refresh=False)
        with self._lock:
            _prev_dt, next_dt, _sec = compute_window_bounds(dt, cfg["pulse_interval_min"])
            target_iso = to_utc_iso(next_dt)
            self._skipped_window_at = target_iso
            status = self._compute_status_locked(dt, cfg, drift, head_sha)
            prev_phase = self._last_phase
            self._last_phase = status["phase"]

        if prev_phase != status["phase"]:
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": status["phase"],
                "reason": "manual_skip",
                **status,
            })
        self._publish_sse("pulse_tick", status)
        return {
            **status,
            "skipped": True,
            "skipped_window_at": target_iso,
        }

    def trigger_now(
        self,
        *,
        force: bool = False,
        reason: str = "",
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Manually enter Pulse ``lock_drain`` immediately (delegating to wp-17n)."""
        dt = now or self._now_fn()
        cfg = self._read_pulse_config()
        drift, head_sha = self.get_drift_commits(force_refresh=True)

        if self._restarting or bool(getattr(self._srv, "_RESTART_IN_PROGRESS", False)):
            return {
                "ok": False,
                "error": "server restart already in progress",
                "code": "restart_in_progress",
                "status_code": 409,
            }

        if not force and cfg["pulse_skip_if_clean"] and drift == 0:
            with self._lock:
                st = self._compute_status_locked(dt, cfg, drift, head_sha)
            return {
                **st,
                "triggered": False,
                "skipped": True,
                "reason": "clean",
                "message": "Server matches HEAD (0 drift commits) and pulse_skip_if_clean is enabled; pass force=true to override.",
            }

        clean_reason = str(reason or "").strip()[:300] or (
            "Pulse manual checkpoint trigger (%d drift commit%s)" % (drift, "" if drift == 1 else "s")
        )
        return self._enter_lock_drain(
            dt=dt,
            cfg=cfg,
            drift=drift,
            head_sha=head_sha,
            window_iso=to_utc_iso(dt),
            reason=clean_reason,
            force=bool(force),
            requested_by="pulse_manual",
        )

    def _enter_lock_drain(
        self,
        *,
        dt: datetime.datetime,
        cfg: dict[str, Any],
        drift: int,
        head_sha: str | None,
        window_iso: str | None,
        reason: str,
        force: bool,
        requested_by: str,
    ) -> dict[str, Any]:
        with self._lock:
            already = self._in_lock_drain
            if not already:
                self._in_lock_drain = True
                self._drain_started_at = dt
                self._drain_window_at = window_iso
                self._drain_reason = reason
                self._drain_force = bool(force)
                self._skipped_window_at = None

        drain_res = _restart_drain.enter_graceful_drain(
            self._srv,
            reason=reason,
            requested_by=requested_by,
        )
        active_count = int(drain_res.get("active_count") or 0)

        with self._lock:
            prev_phase = self._last_phase
            status = self._compute_status_locked(dt, cfg, drift, head_sha, active_count=active_count)
            self._last_phase = status["phase"]

        if prev_phase != status["phase"]:
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": status["phase"],
                "reason": reason,
                **status,
            })
        self._publish_sse("pulse_tick", status)
        return {
            **status,
            "triggered": True,
            "already_draining": already,
            "drain": drain_res,
        }

    def _execute_checkpoint_restart(
        self,
        *,
        dt: datetime.datetime,
        cfg: dict[str, Any],
        drift: int,
        head_sha: str | None,
        snap: dict[str, Any],
        grace_elapsed: bool,
    ) -> dict[str, Any]:
        active_run_ids = [str(r.get("id") or "") for r in (snap.get("active_runs") or []) if r.get("id")]
        active_runs = [r for r in (snap.get("active_runs") or []) if isinstance(r, dict)]
        drain_st = _restart_drain.get_drain_state_copy()
        merged_ids, merged_projs = _restart_drain._merge_affected_projects(
            drain_st.get("affected_projects") or [],
            snap.get("affected_projects") or [],
        )
        # wp-4y0.40: projects active earlier in this cycle (wind_down / drain
        # ticks) resume even when everything drained before the checkpoint.
        with self._lock:
            cycle_projs = list(self._cycle_affected_projects)
        merged_ids, merged_projs = _restart_drain._merge_affected_projects(
            merged_projs,
            cycle_projs,
        )
        auto_resume_threads = collect_auto_resume_threads(
            self._srv, merged_projs, active_runs=active_runs
        )
        with self._lock:
            window_at = self._drain_window_at or to_utc_iso(dt)
            reason = self._drain_reason or (
                "Pulse checkpoint restart (%d drift commit%s)" % (drift, "" if drift == 1 else "s")
            )
            prev_phase = self._last_phase
            self._restarting = True
            self._in_lock_drain = False
            status = self._compute_status_locked(dt, cfg, drift, head_sha, active_count=len(active_run_ids))
            self._last_phase = "restarting"

        # wp-3qi.6: when an update tx owns this window, the drained checkpoint
        # becomes the swap: worker teardown + G_n confirmation + DRAINING->SWAPPING.
        swap_record = self._prepare_update_swap(dt=dt)

        extra_fields = {
            "source": "pulse",
            "pulse_window": window_at,
            "drift_commits": drift,
            "boot_sha": self._boot_sha,
            "head_sha": head_sha,
            "grace_elapsed": bool(grace_elapsed),
            "grace_sec": cfg["pulse_grace_sec"],
            "auto_resume_threads": auto_resume_threads,
            "auto_resume_consumed": False,
            # wp-4y0.40: compact interrupted-run summaries for post-restart
            # inspection (replaces the bare ID list in the manifest record).
            "active_runs_at_restart": [
                {
                    "id": str(r.get("id") or ""),
                    "role": str(r.get("role") or ""),
                    "label": str(r.get("label") or r.get("title") or ""),
                    "parent_id": str(r.get("parent_id") or ""),
                    "project_id": str(r.get("project_id") or ""),
                }
                for r in active_runs
                if str(r.get("id") or "").strip()
            ],
        }
        if swap_record is not None:
            extra_fields["update_tx"] = swap_record

        self._publish_sse("pulse_phase", {
            "previous_phase": prev_phase,
            "phase": "restarting",
            "reason": reason,
            "grace_elapsed": bool(grace_elapsed),
            **status,
        })
        self._publish_sse("pulse_tick", status)

        executor = self._restart_executor or getattr(self._srv, "_trigger_pulse_server_restart", None)
        if not callable(executor):
            recovered = self._recover_failed_restart(dt=dt, cfg=cfg, reason="executor_unavailable")
            return {
                "ok": False,
                "action": "restart_failed",
                "error": "restart executor unavailable",
                "phase": recovered["phase"],
                "status": recovered,
            }

        res = executor(
            active_run_ids=active_run_ids,
            affected_project_ids=merged_ids,
            reason=reason,
            force=bool(grace_elapsed or self._drain_force or not active_run_ids),
            extra_resume_fields=extra_fields,
        )
        with self._lock:
            # The cycle's resume plan is consumed (manifest written or restart
            # failed into recovery); the next cycle re-records from scratch.
            self._cycle_affected_projects = []
        if not isinstance(res, dict) or not res.get("ok", True):
            recovered = self._recover_failed_restart(dt=dt, cfg=cfg, reason="restart_failed_sync")
            return {
                "ok": False,
                "action": "restart_failed",
                "result": res,
                "phase": recovered["phase"],
                "status": recovered,
            }
        # wp-3qi.6: the executor accepted the restart — record VERIFYING so
        # the new process's boot watchdog (or reconciler) owns the outcome.
        verify_record = self._advance_update_tx_to_verify(dt=dt)
        result = {
            "ok": True,
            "action": "restarting",
            "grace_elapsed": bool(grace_elapsed),
            "active_run_ids": active_run_ids,
            "auto_resume_threads": auto_resume_threads,
            "result": res,
            "status": status,
        }
        if verify_record is not None:
            result["update_tx"] = verify_record
        return result

    def _recover_failed_restart(
        self,
        *,
        dt: datetime.datetime,
        cfg: dict[str, Any],
        reason: str = "restart_failed",
    ) -> dict[str, Any]:
        """Clear stuck restarting/lock_drain flags and exit drain after a failed restart."""
        with self._lock:
            prev_phase = self._last_phase
            self._restarting = False
            self._in_lock_drain = False
            self._drain_started_at = None
            self._drain_window_at = None
            self._drain_reason = ""
            self._drain_force = False
            self._cycle_affected_projects = []

        if _restart_drain.is_draining():
            try:
                _restart_drain.cancel_graceful_drain(self._srv)
            except Exception:
                _restart_drain.reset_drain_state()

        drift, head_sha = self.get_drift_commits(force_refresh=False)
        with self._lock:
            status = self._compute_status_locked(dt, cfg, drift, head_sha)
            self._last_phase = status["phase"]

        if prev_phase != status["phase"]:
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": status["phase"],
                "reason": reason,
                **status,
            })
        self._publish_sse("pulse_tick", status)
        # wp-3qi.6: a failed restart must not strand an interrupted update tx —
        # restore G_n, mark ROLLED_BACK, surface the rollback Action Card.
        rollback = self._rollback_update_tx_after_failed_restart(dt=dt, reason=reason)
        if rollback is not None:
            status["update_tx_rollback"] = rollback
        return status

    def notify_restart_failed(self, *, now: datetime.datetime | None = None) -> dict[str, Any] | None:
        """Called by server restart rollback when replacement spawn fails asynchronously."""
        with self._lock:
            was_pulse_restarting = bool(self._restarting or self._in_lock_drain)
        if not was_pulse_restarting:
            return None
        dt = now or self._now_fn()
        cfg = self._read_pulse_config()
        return self._recover_failed_restart(dt=dt, cfg=cfg, reason="restart_failed_async")

    # -- wp-3qi.6: A/B update-transaction interlock -------------------------

    def _read_update_tx(self) -> tuple[dict[str, Any] | None, str | None]:
        """Current update-tx record via the injected reader or the module store.

        Returns ``(tx_or_None, error)``. An unreadable transaction state is
        an error, not a "no tx": the interlock fails closed (never swaps over
        unknown state) instead of silently treating corruption as idle.
        """
        reader = self._update_tx_reader
        if reader is None:
            try:
                return _update_tx.read_tx(local_dir=self._update_tx_local_dir), None
            except Exception as exc:  # noqa: BLE001 — fail-closed on unreadable tx state
                return None, f"update-tx read failed: {exc}"
        try:
            tx = reader()
        except Exception as exc:  # noqa: BLE001
            return None, f"update-tx reader failed: {exc}"
        if tx is not None and not isinstance(tx, dict):
            return None, "update-tx reader returned a non-dict record"
        return tx, None

    def _surface_gate_card(self, card: dict[str, Any] | None, *, tx_id: str, stage: str) -> None:
        """Hand an update Action Card to the injected sink and the SSE hub."""
        if card is None:
            return
        sink = self._gate_card_sink
        if callable(sink):
            try:
                sink(card)
            except Exception:  # noqa: BLE001 — a dead sink must not wedge Pulse
                pass
        self._publish_sse("update_gate_card", {"txId": tx_id, "stage": stage, "card": card})

    def _update_tx_window_interlock(
        self,
        *,
        dt: datetime.datetime,
        cfg: dict[str, Any],
        drift: int,
        head_sha: str | None,
        window_iso: str | None,
    ) -> dict[str, Any] | None:
        """Enforce the update-tx gate at a release-window boundary.

        ``None`` means "proceed with the normal window decision". Otherwise
        returns the tick result: ``GATE_BLOCKED``/``PREFLIGHT`` skip the swap
        and surface the update-gate.v1 Action Card; ``SWAPPING``/``VERIFYING``
        skip (a swap is already in flight); ``STAGED``/``DRAINING`` take over
        the window (drain + worker teardown + swap) even when git is clean;
        an unreadable tx state fails closed.
        """
        tx, err = self._read_update_tx()
        if err is not None:
            with self._lock:
                prev_phase = self._last_phase
                st = self._compute_status_locked(dt, cfg, drift, head_sha)
                self._last_phase = "skipped"
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": "skipped",
                "reason": "update_tx_error",
                "window_at": window_iso,
                **st,
            })
            self._publish_sse("pulse_tick", st)
            return {"ok": False, "action": "update_tx_error", "window_at": window_iso,
                    "error": err, "status": st}
        if tx is None:
            return None
        stage = str(tx.get("stage") or "")
        tx_id = str(tx.get("txId") or "")

        if stage in (_update_tx.STAGE_GATE_BLOCKED, _update_tx.STAGE_PREFLIGHT):
            try:
                card = _update_tx.build_gate_action_card(tx)
            except Exception:  # noqa: BLE001 — never wedge the window on a card bug
                card = None
            self._surface_gate_card(card, tx_id=tx_id, stage=stage)
            with self._lock:
                prev_phase = self._last_phase
                st = self._compute_status_locked(dt, cfg, drift, head_sha)
                self._last_phase = "skipped"
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": "skipped",
                "reason": "update_gate_blocked" if stage == _update_tx.STAGE_GATE_BLOCKED else "update_preflight",
                "window_at": window_iso,
                **st,
            })
            self._publish_sse("pulse_tick", st)
            return {"ok": True, "action": "skipped_update_gate", "window_at": window_iso,
                    "update_tx": {"txId": tx_id, "stage": stage, "gateCard": card}, "status": st}

        if stage in (_update_tx.STAGE_SWAPPING, _update_tx.STAGE_VERIFYING):
            # A swap is already in flight (or awaiting the boot watchdog):
            # never start a second drain for this window.
            with self._lock:
                prev_phase = self._last_phase
                st = self._compute_status_locked(dt, cfg, drift, head_sha)
                self._last_phase = "skipped"
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": "skipped",
                "reason": "update_swap_in_progress",
                "window_at": window_iso,
                **st,
            })
            self._publish_sse("pulse_tick", st)
            return {"ok": True, "action": "skipped_update_in_progress", "window_at": window_iso,
                    "update_tx": {"txId": tx_id, "stage": stage}, "status": st}

        if stage in (_update_tx.STAGE_STAGED, _update_tx.STAGE_DRAINING):
            if stage == _update_tx.STAGE_STAGED:
                try:
                    tx = _update_tx.transition_tx(
                        tx,
                        _update_tx.STAGE_DRAINING,
                        local_dir=self._update_tx_local_dir,
                        now=dt,
                        fields={"drainWindowAt": window_iso},
                    )
                except _update_tx.UpdateTxError as exc:
                    # Fail-closed: DRAINING cannot be recorded, so the swap
                    # must not run. The next window retries.
                    return {"ok": False, "action": "update_tx_error", "window_at": window_iso,
                            "error": str(exc)}
            self._update_tx_swap_pending = True
            self._update_tx_id = tx_id
            reason = "Pulse %s update-transaction drain (tx %s -> %s)" % (
                window_iso or "scheduled",
                tx_id,
                str(tx.get("targetRef") or "?"),
            )
            drain_out = self._enter_lock_drain(
                dt=dt,
                cfg=cfg,
                drift=drift,
                head_sha=head_sha,
                window_iso=window_iso,
                reason=reason,
                force=False,
                requested_by="pulse_update_tx",
            )
            return {"ok": True, "action": "entered_lock_drain", "window_at": window_iso,
                    "update_tx": {"txId": tx_id, "stage": _update_tx.STAGE_DRAINING,
                                  "targetRef": tx.get("targetRef")},
                    "status": drain_out}

        # IDLE / COMMITTED / ROLLED_BACK: normal Pulse behaviour.
        return None

    def _prepare_update_swap(self, *, dt: datetime.datetime) -> dict[str, Any] | None:
        """Worker teardown + G_n confirmation + DRAINING->SWAPPING (spec §7.2).

        Runs inside the checkpoint restart when an update tx owns the window.
        Returns the swap record for the restart manifest, or ``None`` when no
        update tx is pending. Teardown failures are recorded, never raised: a
        teardown hiccup must not strand the drain.
        """
        if not self._update_tx_swap_pending:
            return None
        self._update_tx_swap_pending = False
        tx_id = self._update_tx_id
        self._update_tx_id = None
        safe_mode = bool(getattr(self._srv, "SAFE_MODE", False))
        teardown_fn = self._worker_teardown_fn or _update_tx.default_worker_teardown
        try:
            teardown_result = teardown_fn(safe_mode=safe_mode)
        except Exception as exc:  # noqa: BLE001
            teardown_result = {"ok": False, "error": str(exc)}

        tx, err = self._read_update_tx()
        if err is not None or tx is None:
            return {"txId": tx_id, "aborted": True,
                    "reason": err or "tx_vanished", "teardown": teardown_result}
        if str(tx.get("txId") or "") != str(tx_id or ""):
            return {"txId": tx_id, "aborted": True, "reason": "tx_changed",
                    "teardown": teardown_result}
        stage = str(tx.get("stage") or "")
        if stage == _update_tx.STAGE_DRAINING:
            try:
                tx = _update_tx.transition_tx(
                    tx,
                    _update_tx.STAGE_SWAPPING,
                    local_dir=self._update_tx_local_dir,
                    now=dt,
                    fields={"swapStartedAt": to_utc_iso(dt)},
                )
            except _update_tx.UpdateTxError as exc:
                return {"txId": tx_id, "aborted": True, "reason": str(exc),
                        "teardown": teardown_result}
        elif stage != _update_tx.STAGE_SWAPPING:
            return {"txId": tx_id, "aborted": True, "reason": f"stage_{stage}",
                    "teardown": teardown_result}

        generation = str(tx.get("snapshotGen") or "")
        if not generation:
            # Preflight normally froze G_n; capture it now so the reconciler
            # always has a restore point (fail-closed: better late than none).
            try:
                snap = _update_tx.snapshot_generation(
                    local_dir=self._update_tx_local_dir,
                    core_sha=tx.get("prevCoreSha"),
                    now=dt,
                )
                generation = snap["generation"]
                tx = _update_tx.write_tx(
                    {**tx, "snapshotGen": generation}, local_dir=self._update_tx_local_dir
                )
            except _update_tx.UpdateTxError as exc:
                return {"txId": tx_id, "aborted": True, "generation": None,
                        "reason": f"snapshot_failed: {exc}", "teardown": teardown_result}
        return {"txId": tx_id, "generation": generation, "stage": tx.get("stage"),
                "aborted": False, "safeMode": safe_mode, "teardown": teardown_result}

    def _advance_update_tx_to_verify(self, *, dt: datetime.datetime) -> dict[str, Any] | None:
        """Record VERIFYING once the restart executor has accepted the swap.

        The new process's Boot Watchdog commits it (or the startup
        reconciler / failed-restart recovery rolls it back).
        """
        tx, err = self._read_update_tx()
        if err is not None or tx is None:
            return None
        if str(tx.get("stage") or "") != _update_tx.STAGE_SWAPPING:
            return None
        try:
            tx = _update_tx.transition_tx(
                tx,
                _update_tx.STAGE_VERIFYING,
                local_dir=self._update_tx_local_dir,
                now=dt,
                fields={"verifyingAt": to_utc_iso(dt)},
            )
        except _update_tx.UpdateTxError as exc:
            self._publish_sse("update_tx_error", {"txId": tx.get("txId"), "error": str(exc)})
            return None
        result = {"txId": tx.get("txId"), "stage": _update_tx.STAGE_VERIFYING}
        self._publish_sse("update_tx_stage", result)
        return result

    def _maybe_commit_verifying_tx(self, *, dt: datetime.datetime) -> dict[str, Any] | None:
        """Boot watchdog: a VERIFYING tx whose process has stayed up past the
        watchdog window commits (COMMITTED -> IDLE). A crash before the window
        leaves the record for the startup reconciler to roll back."""
        tx, err = self._read_update_tx()
        if err is not None or tx is None:
            return None
        if str(tx.get("stage") or "") != _update_tx.STAGE_VERIFYING:
            return None
        try:
            uptime = float(self._boot_uptime_provider())
        except Exception:  # noqa: BLE001
            uptime = 0.0
        if uptime < self._boot_watchdog_s:
            return None
        try:
            tx = _update_tx.transition_tx(
                tx,
                _update_tx.STAGE_COMMITTED,
                local_dir=self._update_tx_local_dir,
                now=dt,
                fields={"committedAt": to_utc_iso(dt), "bootUptimeS": round(uptime, 1)},
            )
            tx = _update_tx.transition_tx(
                tx, _update_tx.STAGE_IDLE, local_dir=self._update_tx_local_dir, now=dt
            )
        except _update_tx.UpdateTxError as exc:
            self._publish_sse("update_tx_error", {"txId": tx.get("txId"), "error": str(exc)})
            return None
        result = {"txId": tx.get("txId"), "committedAt": to_utc_iso(dt),
                  "bootUptimeS": round(uptime, 1)}
        self._publish_sse("update_tx_committed", result)
        return result

    def _rollback_update_tx_after_failed_restart(
        self, *, dt: datetime.datetime, reason: str
    ) -> dict[str, Any] | None:
        """A pulse-initiated restart that failed never commits an update: roll
        the tx back (restore G_n, mark ROLLED_BACK, surface the card)."""
        tx, err = self._read_update_tx()
        if err is not None or tx is None:
            return None
        stage = str(tx.get("stage") or "")
        if stage not in _update_tx.INTERRUPTED_STAGES:
            return None
        restore = _update_tx.restore_generation_snapshot(
            tx, local_dir=self._update_tx_local_dir, now=dt
        )
        try:
            rolled = _update_tx.mark_rolled_back(
                tx,
                reason=f"failed_restart:{reason}",
                restore=restore,
                local_dir=self._update_tx_local_dir,
                now=dt,
            )
        except _update_tx.UpdateTxError as exc:
            return {"txId": tx.get("txId"), "fromStage": stage, "error": str(exc)}
        card = _update_tx.build_rollback_action_card(rolled, restore)
        self._surface_gate_card(card, tx_id=str(rolled.get("txId")), stage=stage)
        self._publish_sse("update_tx_rolled_back", {
            "txId": rolled.get("txId"), "fromStage": stage, "card": card,
        })
        return {"txId": rolled.get("txId"), "fromStage": stage, "restore": restore, "card": card}

    def tick(
        self,
        *,
        now: datetime.datetime | None = None,
        allow_when_env_disabled: bool = False,
    ) -> dict[str, Any]:
        """Advance the Pulse state machine one step for ``now``.

        Safe to call synchronously in unit tests with a synthetic clock ``now``.
        """
        dt = now or self._now_fn()
        cfg = self._read_pulse_config()

        # wp-3qi.6: boot watchdog — a VERIFYING update tx whose process stayed
        # up past the watchdog window commits (side effect; never alters the
        # tick result below).
        self._maybe_commit_verifying_tx(dt=dt)

        if not allow_when_env_disabled and is_pulse_disabled_by_env():
            drift, head_sha = self.get_drift_commits(force_refresh=False)
            with self._lock:
                st = self._compute_status_locked(dt, cfg, drift, head_sha)
            return {"ok": True, "action": "disabled_by_env", "status": st}

        if not cfg["pulse_enabled"] and not self._in_lock_drain and not self._restarting:
            drift, head_sha = self.get_drift_commits(force_refresh=False)
            with self._lock:
                st = self._compute_status_locked(dt, cfg, drift, head_sha)
            return {"ok": True, "action": "disabled", "status": st}

        # 0. Reconcile stuck restarting state if server restart rolled back asynchronously.
        if self._restarting and self._restart_executor is None:
            srv_restarting = bool(getattr(self._srv, "_RESTART_IN_PROGRESS", False))
            srv_lock = getattr(self._srv, "_RESTART_LOCK", None)
            lock_held = bool(srv_lock is not None and srv_lock.locked())
            if not srv_restarting and not lock_held:
                recovered = self._recover_failed_restart(
                    dt=dt,
                    cfg=cfg,
                    reason="restart_failed_async",
                )
                return {"ok": True, "action": "restart_recovered", "status": recovered}

        # 1. Active lock_drain: wait for active_count == 0 or soft grace elapsed.
        if self._in_lock_drain:
            if not _restart_drain.is_draining() and not self._restarting:
                # Drain was manually cancelled via /api/server/restart/cancel-drain.
                drift, head_sha = self.get_drift_commits(force_refresh=False)
                with self._lock:
                    self._in_lock_drain = False
                    self._drain_started_at = None
                    self._drain_window_at = None
                    self._drain_reason = ""
                    self._drain_force = False
                    self._cycle_affected_projects = []
                    prev_phase = self._last_phase
                    st = self._compute_status_locked(dt, cfg, drift, head_sha)
                    self._last_phase = st["phase"]
                if prev_phase != st["phase"]:
                    self._publish_sse("pulse_phase", {"previous_phase": prev_phase, **st})
                self._publish_sse("pulse_tick", st)
                return {"ok": True, "action": "drain_cancelled", "status": st}

            snap = self._active_runs_snapshot()
            self._record_cycle_affected_projects(snap)
            active_count = int(snap.get("active_count") or 0)
            elapsed_s = (
                (dt - self._drain_started_at).total_seconds()
                if self._drain_started_at is not None
                else 0.0
            )
            grace_sec = cfg["pulse_grace_sec"]
            drift, head_sha = self.get_drift_commits(force_refresh=False)

            if active_count == 0 or elapsed_s >= grace_sec:
                return self._execute_checkpoint_restart(
                    dt=dt,
                    cfg=cfg,
                    drift=drift,
                    head_sha=head_sha,
                    snap=snap,
                    grace_elapsed=(active_count > 0 and elapsed_s >= grace_sec),
                )

            with self._lock:
                st = self._compute_status_locked(dt, cfg, drift, head_sha, active_count=active_count)
            self._maybe_publish_periodic_tick(st)
            return {"ok": True, "action": "draining", "status": st}

        # 2. Check whether a clock-aligned lock boundary was crossed.
        prev_dt, _next_dt, _sec = compute_window_bounds(dt, cfg["pulse_interval_min"])
        prev_ts = int(prev_dt.timestamp())
        prev_iso = to_utc_iso(prev_dt)

        with self._lock:
            if cfg["pulse_interval_min"] != self._last_interval_min:
                self._last_interval_min = cfg["pulse_interval_min"]
                self._last_handled_window_ts = max(self._last_handled_window_ts, prev_ts)
            boundary_due = prev_ts > self._last_handled_window_ts

        if boundary_due:
            # Refresh drift synchronously at the release boundary so decisions are exact.
            drift, head_sha = self.get_drift_commits(force_refresh=True)
            with self._lock:
                self._last_handled_window_ts = prev_ts
                manual_skipped = bool(self._skipped_window_at and self._skipped_window_at == prev_iso)
                if manual_skipped:
                    self._skipped_window_at = None

            if manual_skipped:
                with self._lock:
                    prev_phase = self._last_phase
                    st = self._compute_status_locked(dt, cfg, drift, head_sha)
                    self._last_phase = st["phase"]
                self._publish_sse("pulse_phase", {
                    "previous_phase": prev_phase,
                    "phase": "skipped",
                    "reason": "manual_skip_passed",
                    "window_at": prev_iso,
                    **st,
                })
                self._publish_sse("pulse_tick", st)
                return {"ok": True, "action": "skipped_manual", "window_at": prev_iso, "status": st}

            # wp-3qi.6: update-tx gate. A STAGED tx owns this window even when
            # git is clean; GATE_BLOCKED/PREFLIGHT skip the swap and surface
            # the update-gate.v1 Action Card; None means "normal decision".
            interlock = self._update_tx_window_interlock(
                dt=dt,
                cfg=cfg,
                drift=drift,
                head_sha=head_sha,
                window_iso=prev_iso,
            )
            if interlock is not None:
                return interlock

            if cfg["pulse_skip_if_clean"] and drift == 0:
                with self._lock:
                    prev_phase = self._last_phase
                    self._last_clean_skip_at = prev_iso
                    st = self._compute_status_locked(dt, cfg, drift, head_sha)
                    self._last_phase = "skipped"
                self._publish_sse("pulse_phase", {
                    "previous_phase": prev_phase,
                    "phase": "skipped",
                    "reason": "clean",
                    "window_at": prev_iso,
                    **st,
                })
                self._publish_sse("pulse_tick", st)
                return {"ok": True, "action": "skipped_clean", "window_at": prev_iso, "status": st}

            # Drift > 0 (or skip_if_clean == False): enter lock_drain!
            reason = "Pulse %s release-window checkpoint (%d drift commit%s)" % (
                prev_iso or "scheduled",
                drift,
                "" if drift == 1 else "s",
            )
            drain_out = self._enter_lock_drain(
                dt=dt,
                cfg=cfg,
                drift=drift,
                head_sha=head_sha,
                window_iso=prev_iso,
                reason=reason,
                force=False,
                requested_by="pulse",
            )
            return {"ok": True, "action": "entered_lock_drain", "window_at": prev_iso, "status": drain_out}

        # 3. Regular non-boundary tick: evaluate phase transitions (sprint <-> wind_down / skipped).
        drift, head_sha = self.get_drift_commits(force_refresh=False)
        with self._lock:
            prev_phase = self._last_phase
            st = self._compute_status_locked(dt, cfg, drift, head_sha)
            new_phase = st["phase"]
            self._last_phase = new_phase

        if st["phase"] == "wind_down":
            # wp-4y0.40: Alphas obey wind_down and stop spawning; remember the
            # projects that still had runs so a lock_drain that finds
            # active_count == 0 never drops their auto-resume.
            self._record_cycle_affected_projects(self._active_runs_snapshot())

        if prev_phase is not None and prev_phase != new_phase:
            self._publish_sse("pulse_phase", {
                "previous_phase": prev_phase,
                "phase": new_phase,
                **st,
            })
            self._publish_sse("pulse_tick", st)
            with self._lock:
                self._last_sse_tick_mono = time.monotonic()
            return {"ok": True, "action": "phase_changed", "previous_phase": prev_phase, "status": st}

        self._maybe_publish_periodic_tick(st)
        return {"ok": True, "action": "noop", "status": st}

    def _maybe_publish_periodic_tick(self, status: dict[str, Any]) -> None:
        now_mono = time.monotonic()
        with self._lock:
            if (now_mono - self._last_sse_tick_mono) < self._sse_tick_interval_s:
                return
            self._last_sse_tick_mono = now_mono
        self._publish_sse("pulse_tick", status)

    def start(self) -> None:
        """Start the background Pulse ticker daemon thread (no-op if disabled by env)."""
        if is_pulse_disabled_by_env():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="wolfeden-pulse",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background Pulse ticker thread cleanly."""
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=max(0.0, float(timeout)))

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:
                pass
            self._stop_event.wait(self._tick_interval_s)
