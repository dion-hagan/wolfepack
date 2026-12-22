#!/usr/bin/env python3
"""Pup spawn storm guard for WolfeDen (wp-dcu.8).

Enforces three server-side safety limits before spawning a Pup from
``POST /api/runs/launch``, mirroring the local-process guard in ``howl run``:

1. **Duplicate-Pup storm dedupe** (HTTP ``409``, ``duplicate_pup_spawn_blocked``):
   Computes a normalized signature of ``(parent_id, normalized_label, task_hash)``
   and rejects a duplicate launch if an identical active (``running``) sibling
   Pup under the same parent already exists or was launched within the dedupe
   window (default ``60s``) without reaching a terminal status. Once the prior
   Pup finishes (``done`` / ``stopped`` / ``failed`` / ``partial`` / ``blocked``),
   re-launch is allowed immediately.
2. **Per-Beta concurrent Builder Pup cap** (HTTP ``429``,
   ``max_pups_per_beta_exceeded``):
   Sources ``max_pups_per_beta`` from live Fleet Policy (default ``2``,
   overridable via ``WOLFE_MAX_PUPS_PER_BETA``) and caps concurrent active
   Builder Pups (``role`` in ``("", "pup", "worker", "builder")``) per parent.
   Distinct ``role == "reviewer"`` Pups are excluded from the Builder cap so a
   Beta at its Builder cap can still run a read-only Reviewer, while still
   being subject to duplicate dedupe and the fleet ceiling.
3. **Fleet-wide active agent ceiling** (HTTP ``429``,
   ``max_total_active_agents_exceeded``):
   Sources ``max_total_active_agents`` from live Fleet Policy (default ``10``,
   overridable via ``WOLFE_MAX_TOTAL_ACTIVE_AGENTS``) and blocks Pup launches
   whenever total active agents across the fleet have reached the ceiling.

Explicit ``force`` / ``bypass_pup_cap`` / ``allow_duplicate`` flags are
honored ONLY for Human/CEO callers (``is_human=True``); agent callers cannot
bypass the guard.

Cross-process coordination with ``howl`` uses lightweight JSON markers under
``<runs_dir>/.pup-guard/`` plus live ``<runs_dir>/*.meta.json`` scans.

Stdlib-only; never reads ``.env`` or credential files and never spawns
subprocesses (PID liveness uses :func:`basalt_slots.is_pid_alive`).
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Sequence

import basalt_slots as _basalt_slots
import fleet_planner as _fleet_planner

__all__ = [
    "DEFAULT_MAX_PUPS_PER_BETA",
    "DEFAULT_MAX_TOTAL_ACTIVE_AGENTS",
    "DEFAULT_DEDUPE_WINDOW_S",
    "DEFAULT_PIDLESS_STALE_S",
    "GUARD_DIRNAME",
    "CODE_MAX_PUPS_PER_BETA",
    "CODE_DUPLICATE_PUP_SPAWN",
    "CODE_MAX_TOTAL_ACTIVE_AGENTS",
    "normalize_parent_id",
    "normalize_label",
    "derive_effective_label",
    "compute_task_hash",
    "is_pup_launch",
    "resolve_pup_role",
    "is_builder_pup_role",
    "read_pup_guard_policy",
    "check_and_reserve_pup_launch",
    "confirm_pup_launch",
    "release_pup_launch",
    "reset_guard_state",
]

# --- constants -----------------------------------------------------------------

DEFAULT_MAX_PUPS_PER_BETA = int(
    _fleet_planner.DEFAULT_FLEET_POLICY.get("max_pups_per_beta", 2)
)
DEFAULT_MAX_TOTAL_ACTIVE_AGENTS = int(
    _fleet_planner.DEFAULT_FLEET_POLICY.get(
        "max_total_active_agents", _fleet_planner.DEFAULT_MAX_TOTAL_ACTIVE_AGENTS
    )
)
DEFAULT_DEDUPE_WINDOW_S = 60.0
#: Staleness horizon for ``pid: null`` metas (warm-pool / agy_cli) without heartbeat updates.
DEFAULT_PIDLESS_STALE_S = 1800.0

GUARD_DIRNAME = ".pup-guard"
_INFLIGHT_EXPIRY_S = 30.0

CODE_MAX_PUPS_PER_BETA = "max_pups_per_beta_exceeded"
CODE_DUPLICATE_PUP_SPAWN = "duplicate_pup_spawn_blocked"
CODE_MAX_TOTAL_ACTIVE_AGENTS = "max_total_active_agents_exceeded"

_NON_PUP_TIERS = frozenset({"alpha", "beta", "den_lead"})
# Alpha/lead seats are coordination, not execution: they are tracked inside
# max_total_seats but never count toward the max_total_active_agents worker ceiling.
ALPHA_ROLES = frozenset({"alpha", "den_lead", "orchestrator", "wolfe"})
_BUILDER_ROLES = frozenset({"", "pup", "worker", "builder"})
_TERMINAL_USAGE_SUBTYPES = frozenset(
    {
        "success",
        "error_max_turns",
        "error_during_execution",
        "error_max_budget_usd",
    }
)

_GUARD_LOCK = threading.RLock()
# In-memory reservations & confirmed recent launches keyed by reservation_id.
_RESERVATIONS: dict[str, dict[str, Any]] = {}


# --- normalization helpers -----------------------------------------------------


def normalize_parent_id(parent_id: Any) -> str:
    """Canonical comparison key for a parent session/thread ID.

    Strips whitespace and an optional ``harness:`` prefix so ``harness:<run_id>``
    and bare ``<run_id>`` compare equal across ``server.py`` and ``howl``.
    """
    if not isinstance(parent_id, str):
        return ""
    s = parent_id.strip()
    if not s:
        return ""
    if s.lower().startswith("harness:"):
        s = s[8:].strip()
    return s.lower()


def normalize_label(label: Any) -> str:
    """Collapse whitespace and lowercase a Pup label for dedupe comparison."""
    if not isinstance(label, str):
        return ""
    return " ".join(label.split()).strip().lower()


def derive_effective_label(label: Any, prompt: Any) -> tuple[str, bool]:
    """Return ``(normalized_label, label_explicit)``.

    When the caller supplied a non-empty label, ``label_explicit`` is True.
    Otherwise falls back to the normalized first 60 chars of the prompt
    (matching ``server.py`` and ``howl``'s auto-label derivation).
    """
    raw_label = str(label or "").strip() if isinstance(label, str) else ""
    if raw_label:
        return normalize_label(raw_label), True
    raw_prompt = str(prompt or "") if isinstance(prompt, str) else ""
    one_line = " ".join(raw_prompt.split())
    if len(one_line) > 60:
        one_line = one_line[:60]
    return normalize_label(one_line), False


def compute_task_hash(prompt: Any) -> str:
    """Stable 16-hex-char SHA-256 digest of a whitespace-normalized prompt."""
    if not isinstance(prompt, str):
        return ""
    norm = " ".join(prompt.split()).strip().lower()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def is_pup_launch(payload: Mapping[str, Any] | None) -> bool:
    """True when a ``/api/runs/launch`` payload targets a Pup (builder or reviewer)."""
    if not isinstance(payload, Mapping):
        return False
    tier = str(payload.get("tier") or "pup").strip().lower()
    if tier in _NON_PUP_TIERS:
        return False
    return tier in ("", "pup", "worker", "builder", "reviewer")


def resolve_pup_role(payload: Mapping[str, Any] | None) -> str:
    """Resolve the effective Pup role (``pup``, ``worker``, ``builder``, or ``reviewer``)."""
    if not isinstance(payload, Mapping):
        return "pup"
    raw_role = str(payload.get("role") or "").strip().lower()
    if raw_role in ("reviewer", "pup", "worker", "builder"):
        return raw_role
    tier = str(payload.get("tier") or "pup").strip().lower()
    if tier in ("reviewer", "worker", "builder"):
        return tier
    return "pup"


def is_builder_pup_role(role: Any) -> bool:
    """True for Builder Pup roles (excludes distinct ``reviewer`` and non-Pup tiers)."""
    if role is None:
        return True
    if not isinstance(role, str):
        return False
    return role.strip().lower() in _BUILDER_ROLES


# --- policy & env resolution ---------------------------------------------------


def _parse_positive_int(raw: Any, lo: int = 1, hi: int = 200) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        return None
    if val < lo:
        return None
    return min(val, hi)


def _parse_non_negative_float(raw: Any, hi: float = 3600.0) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip()) if isinstance(raw, str) else float(raw)
    except (TypeError, ValueError):
        return None
    if val != val or val < 0.0 or val == float("inf"):
        return None
    return min(val, hi)


def read_pup_guard_policy(
    *,
    policy_path: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve ``max_pups_per_beta``, ``max_total_active_agents``, and ``dedupe_window_s``.

    Precedence (lowest to highest):
    1. Built-in defaults (``max_pups_per_beta=2``, ``max_total_active_agents=10``,
       ``dedupe_window_s=60.0``).
    2. Live Fleet Policy JSON (``fleet_planner.get_fleet_policy``).
    3. Environment variables (``WOLFE_MAX_PUPS_PER_BETA``,
       ``WOLFE_MAX_TOTAL_ACTIVE_AGENTS``, ``WOLFE_PUP_DEDUPE_WINDOW_S``).
    """
    environ = os.environ if env is None else env
    effective_policy_path = policy_path
    if effective_policy_path is None:
        env_pf = str(environ.get("WOLFEPACK_FLEET_POLICY_FILE", "") or "").strip()
        if env_pf:
            effective_policy_path = pathlib.Path(env_pf)

    try:
        pol = _fleet_planner.get_fleet_policy(effective_policy_path)
    except Exception:
        pol = dict(_fleet_planner.DEFAULT_FLEET_POLICY)

    max_pups = _parse_positive_int(pol.get("max_pups_per_beta"), lo=1, hi=50)
    if max_pups is None:
        max_pups = DEFAULT_MAX_PUPS_PER_BETA

    max_total = _parse_positive_int(pol.get("max_total_active_agents"), lo=1, hi=200)
    if max_total is None:
        max_total = DEFAULT_MAX_TOTAL_ACTIVE_AGENTS

    dedupe_s = _parse_non_negative_float(pol.get("pup_dedupe_window_s"), hi=3600.0)
    if dedupe_s is None:
        dedupe_s = DEFAULT_DEDUPE_WINDOW_S

    env_pups = _parse_positive_int(environ.get("WOLFE_MAX_PUPS_PER_BETA"), lo=1, hi=50)
    if env_pups is not None:
        max_pups = env_pups

    env_total = _parse_positive_int(
        environ.get("WOLFE_MAX_TOTAL_ACTIVE_AGENTS"), lo=1, hi=200
    )
    if env_total is not None:
        max_total = env_total

    env_dedupe = _parse_non_negative_float(
        environ.get("WOLFE_PUP_DEDUPE_WINDOW_S"), hi=3600.0
    )
    if env_dedupe is not None:
        dedupe_s = env_dedupe

    pidless_stale_s = _parse_non_negative_float(
        environ.get("WOLFE_PUP_PIDLESS_STALE_S"), hi=86400.0
    )
    if pidless_stale_s is None or pidless_stale_s < 60.0:
        pidless_stale_s = DEFAULT_PIDLESS_STALE_S

    return {
        "max_pups_per_beta": max_pups,
        "max_total_active_agents": max_total,
        "dedupe_window_s": dedupe_s,
        "pidless_stale_s": pidless_stale_s,
    }


# --- meta & session inspection -------------------------------------------------


def _utc_now_iso(now_epoch: float | None = None) -> str:
    ts = time.time() if now_epoch is None else float(now_epoch)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso_epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if (f == f and f not in (float("inf"), float("-inf"))) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _has_terminal_usage(meta: Mapping[str, Any]) -> bool:
    usage = meta.get("usage")
    if not isinstance(usage, Mapping):
        return False
    subtype = str(usage.get("subtype") or "").strip().lower()
    if subtype in _TERMINAL_USAGE_SUBTYPES:
        return True
    if "is_error" in usage:
        return True
    return False


def _is_entry_actively_running(
    entry: Mapping[str, Any],
    *,
    pid_alive_fn: Callable[[Any], bool],
    now_epoch: float | None = None,
    pidless_stale_s: float = DEFAULT_PIDLESS_STALE_S,
) -> bool:
    """True when a meta or session record represents a currently running agent.

    For ``pid: null`` / pidless entries (warm-pool or ``agy_cli`` runs that do not
    record an OS PID), applies a staleness horizon against ``updated_at`` /
    ``started_at`` so an orphaned run cannot wedge fleet or Beta slots forever.
    """
    if not isinstance(entry, Mapping):
        return False
    status = str(entry.get("status") or "").strip().lower()
    if status != "running":
        return False
    if str(entry.get("finished_at") or "").strip():
        return False
    if bool(entry.get("archived")) or str(entry.get("archived_at") or "").strip():
        return False
    ec = entry.get("exit_code")
    if isinstance(ec, int) and not isinstance(ec, bool) and _has_terminal_usage(entry):
        return False
    pid = entry.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        if not pid_alive_fn(pid):
            return False
        return True
    # No live OS PID to probe: treat stale pidless metas as orphaned.
    if pidless_stale_s > 0:
        last_ts = _parse_iso_epoch(entry.get("updated_at"))
        if last_ts is None:
            last_ts = _parse_iso_epoch(entry.get("started_at"))
        if last_ts is not None:
            ref_now = time.time() if now_epoch is None else float(now_epoch)
            if (ref_now - last_ts) > float(pidless_stale_s):
                return False
    return True


def _canonical_agent_key(entry: Mapping[str, Any]) -> str:
    """Deduplication key shared across ``runs/*.meta.json`` and session rows."""
    run_id = str(entry.get("run_id") or "").strip()
    if run_id:
        return "harness:" + run_id.lower()
    raw_id = str(entry.get("id") or "").strip()
    if raw_id:
        return raw_id.lower()
    sid = str(entry.get("session_id") or "").strip()
    if sid:
        return sid.lower()
    return ""


def _entry_run_id(entry: Mapping[str, Any]) -> str:
    run_id = str(entry.get("run_id") or "").strip()
    if run_id:
        return run_id
    raw_id = str(entry.get("id") or "").strip()
    if raw_id.lower().startswith("harness:"):
        return raw_id[8:].strip()
    return raw_id


def _entry_parent_raw(entry: Mapping[str, Any]) -> str:
    for key in ("parent_id", "parent_session_id"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _entry_role(entry: Mapping[str, Any]) -> str:
    role = str(entry.get("role") or "").strip().lower()
    if role:
        return role
    tier = str(entry.get("tier") or "").strip().lower()
    if tier:
        return tier
    return "pup"


def _is_pup_entry(entry: Mapping[str, Any]) -> bool:
    role = _entry_role(entry)
    return role not in _NON_PUP_TIERS


def _marker_dir(runs_dir: pathlib.Path) -> pathlib.Path:
    return runs_dir / GUARD_DIRNAME


def _write_marker_best_effort(runs_dir: pathlib.Path | None, record: Mapping[str, Any]) -> None:
    if runs_dir is None:
        return
    run_id = str(record.get("run_id") or "").strip()
    if not run_id:
        return
    try:
        mdir = _marker_dir(pathlib.Path(runs_dir))
        mdir.mkdir(parents=True, exist_ok=True)
        target = mdir / f"{run_id}.json"
        tmp = mdir / f".{run_id}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(dict(record), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def _remove_marker_best_effort(runs_dir: pathlib.Path | None, run_id: str) -> None:
    if runs_dir is None or not run_id:
        return
    try:
        (_marker_dir(pathlib.Path(runs_dir)) / f"{run_id}.json").unlink()
    except OSError:
        pass


def _scan_runs_dir(
    runs_dir: pathlib.Path | None,
    *,
    now_epoch: float,
    dedupe_window_s: float,
    pid_alive_fn: Callable[[Any], bool],
    pidless_stale_s: float = DEFAULT_PIDLESS_STALE_S,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Scan ``runs_dir/*.meta.json`` and ``runs_dir/.pup-guard/*.json``.

    Returns ``(all_meta_by_key, active_by_key)`` keyed by canonical agent key
    (``harness:<run_id>``).
    """
    all_meta_by_key: dict[str, dict[str, Any]] = {}
    active_by_key: dict[str, dict[str, Any]] = {}
    if runs_dir is None:
        return all_meta_by_key, active_by_key
    rdir = pathlib.Path(runs_dir)
    if not rdir.is_dir():
        return all_meta_by_key, active_by_key

    try:
        meta_paths = list(rdir.glob("*.meta.json"))
    except OSError:
        meta_paths = []

    for mp in meta_paths:
        try:
            raw = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        run_id = str(raw.get("run_id") or "").strip()
        if not run_id:
            stem = mp.name[:-len(".meta.json")] if mp.name.endswith(".meta.json") else mp.stem
            run_id = stem.strip()
        if not run_id:
            continue
        key = "harness:" + run_id.lower()
        all_meta_by_key[key] = raw
        if not _is_entry_actively_running(
            raw,
            pid_alive_fn=pid_alive_fn,
            now_epoch=now_epoch,
            pidless_stale_s=pidless_stale_s,
        ):
            continue
        parent_raw = _entry_parent_raw(raw)
        active_by_key[key] = {
            "key": key,
            "run_id": run_id,
            "parent_id": parent_raw,
            "parent_key": normalize_parent_id(parent_raw),
            "role": _entry_role(raw),
            "normalized_label": normalize_label(raw.get("label") or ""),
            "label_explicit": bool(raw.get("label_explicit", True)),
            "task_hash": str(raw.get("task_hash") or "").strip().lower(),
            "is_pup": _is_pup_entry(raw),
            "created_at": _parse_iso_epoch(raw.get("started_at")) or now_epoch,
        }

    mdir = _marker_dir(rdir)
    if mdir.is_dir():
        try:
            marker_paths = list(mdir.glob("*.json"))
        except OSError:
            marker_paths = []
        grace_s = max(float(dedupe_window_s), 10.0)
        for jp in marker_paths:
            if jp.name.startswith("."):
                continue
            try:
                m = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict):
                continue
            run_id = str(m.get("run_id") or "").strip()
            if not run_id:
                continue
            key = "harness:" + run_id.lower()
            if key in all_meta_by_key:
                if key in active_by_key:
                    # Enrich the active meta record with exact task_hash/label_explicit.
                    if m.get("task_hash") and not active_by_key[key]["task_hash"]:
                        active_by_key[key]["task_hash"] = str(m["task_hash"]).strip().lower()
                    if "label_explicit" in m:
                        active_by_key[key]["label_explicit"] = bool(m["label_explicit"])
                    if m.get("normalized_label") and not active_by_key[key]["normalized_label"]:
                        active_by_key[key]["normalized_label"] = normalize_label(m["normalized_label"])
                else:
                    # The run's meta file is already terminal: reap stale marker.
                    try:
                        jp.unlink()
                    except OSError:
                        pass
                continue
            # No meta file yet: check PID liveness and age.
            pid = m.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                if not pid_alive_fn(pid):
                    try:
                        jp.unlink()
                    except OSError:
                        pass
                    continue
            created_ts = _parse_iso_epoch(m.get("created_at"))
            if created_ts is not None and (now_epoch - created_ts) > grace_s:
                try:
                    jp.unlink()
                except OSError:
                    pass
                continue
            parent_raw = _entry_parent_raw(m)
            active_by_key[key] = {
                "key": key,
                "run_id": run_id,
                "parent_id": parent_raw,
                "parent_key": normalize_parent_id(parent_raw) or str(m.get("parent_key") or "").strip().lower(),
                "role": _entry_role(m),
                "normalized_label": normalize_label(m.get("normalized_label") or m.get("label") or ""),
                "label_explicit": bool(m.get("label_explicit", True)),
                "task_hash": str(m.get("task_hash") or "").strip().lower(),
                "is_pup": _is_pup_entry(m),
                "created_at": created_ts if created_ts is not None else now_epoch,
            }

    return all_meta_by_key, active_by_key


def _prune_and_merge_reservations_locked(
    *,
    runs_dir_key: str,
    all_meta_by_key: Mapping[str, Mapping[str, Any]],
    active_by_key: dict[str, dict[str, Any]],
    now_epoch: float,
    dedupe_window_s: float,
) -> None:
    """Prune expired/terminal in-memory reservations and merge live ones."""
    to_delete: list[str] = []
    for res_id, rec in _RESERVATIONS.items():
        if rec.get("runs_dir_key") != runs_dir_key:
            # Drop stale reservations from other sandboxes/temp dirs after expiry.
            age = now_epoch - float(rec.get("created_at") or 0.0)
            if age > max(dedupe_window_s, _INFLIGHT_EXPIRY_S):
                to_delete.append(res_id)
            continue
        run_id = str(rec.get("run_id") or "").strip()
        age = now_epoch - float(rec.get("created_at") or 0.0)
        if not run_id:
            # Still in-flight before _execute_launch returned.
            if age > _INFLIGHT_EXPIRY_S:
                to_delete.append(res_id)
                continue
            res_key = f"reservation:{res_id}"
            active_by_key[res_key] = {
                "key": res_key,
                "run_id": res_id,
                "parent_id": rec["parent_id"],
                "parent_key": rec["parent_key"],
                "role": rec["role"],
                "normalized_label": rec["normalized_label"],
                "label_explicit": rec["label_explicit"],
                "task_hash": rec["task_hash"],
                "is_pup": True,
                "created_at": rec["created_at"],
            }
            continue

        key = "harness:" + run_id.lower()
        if key in all_meta_by_key:
            if key not in active_by_key:
                # On-disk meta transitioned to terminal (done/stopped/failed):
                # drop immediately so re-launch is allowed!
                to_delete.append(res_id)
                continue
            # Enrich active meta with exact task_hash / label_explicit.
            if rec.get("task_hash") and not active_by_key[key]["task_hash"]:
                active_by_key[key]["task_hash"] = rec["task_hash"]
            active_by_key[key]["label_explicit"] = bool(rec.get("label_explicit", True))
            if rec.get("normalized_label") and not active_by_key[key]["normalized_label"]:
                active_by_key[key]["normalized_label"] = rec["normalized_label"]
            continue

        # Confirmed run_id whose meta file has not appeared on disk yet (or mock launch):
        # keep active during dedupe_window_s, then expire.
        if age > dedupe_window_s:
            to_delete.append(res_id)
            continue
        active_by_key[key] = {
            "key": key,
            "run_id": run_id,
            "parent_id": rec["parent_id"],
            "parent_key": rec["parent_key"],
            "role": rec["role"],
            "normalized_label": rec["normalized_label"],
            "label_explicit": rec["label_explicit"],
            "task_hash": rec["task_hash"],
            "is_pup": True,
            "created_at": rec["created_at"],
        }

    for res_id in to_delete:
        _RESERVATIONS.pop(res_id, None)


def _merge_active_sessions(
    active_sessions: Sequence[Mapping[str, Any]] | None,
    *,
    all_meta_by_key: Mapping[str, Mapping[str, Any]],
    active_by_key: dict[str, dict[str, Any]],
    pid_alive_fn: Callable[[Any], bool],
    now_epoch: float,
    pidless_stale_s: float = DEFAULT_PIDLESS_STALE_S,
) -> None:
    """Merge live session rows (from ``_list_sessions``) without double-counting."""
    if not active_sessions:
        return
    for sess in active_sessions:
        if not isinstance(sess, Mapping):
            continue
        key = _canonical_agent_key(sess)
        if not key:
            continue
        # Fresh on-disk meta is authoritative for harness runs (prevents stale cache
        # entries from blocking re-launches after a Pup finishes).
        if key in all_meta_by_key:
            continue
        if key in active_by_key:
            continue
        if not _is_entry_actively_running(
            sess,
            pid_alive_fn=pid_alive_fn,
            now_epoch=now_epoch,
            pidless_stale_s=pidless_stale_s,
        ):
            continue
        parent_raw = _entry_parent_raw(sess)
        active_by_key[key] = {
            "key": key,
            "run_id": _entry_run_id(sess) or key,
            "parent_id": parent_raw,
            "parent_key": normalize_parent_id(parent_raw),
            "role": _entry_role(sess),
            "normalized_label": normalize_label(sess.get("label") or sess.get("title") or ""),
            "label_explicit": True,
            "task_hash": str(sess.get("task_hash") or "").strip().lower(),
            "is_pup": _is_pup_entry(sess),
            "created_at": _parse_iso_epoch(sess.get("started_at")) or now_epoch,
        }


def _is_duplicate_match(
    *,
    incoming_norm_label: str,
    incoming_label_explicit: bool,
    incoming_task_hash: str,
    existing: Mapping[str, Any],
) -> bool:
    """Return True if an active sibling Pup matches the incoming launch signature."""
    ex_hash = str(existing.get("task_hash") or "").strip().lower()
    ex_label = str(existing.get("normalized_label") or "").strip().lower()
    if incoming_task_hash and ex_hash:
        if incoming_task_hash == ex_hash:
            return True
        if incoming_label_explicit and incoming_norm_label and ex_label and incoming_norm_label == ex_label:
            return True
        return False
    if incoming_norm_label and ex_label and incoming_norm_label == ex_label:
        return True
    return False


# --- public guard API ----------------------------------------------------------


def check_and_reserve_pup_launch(
    payload: Mapping[str, Any] | None,
    *,
    runs_dir: pathlib.Path | str | None = None,
    active_sessions: Sequence[Mapping[str, Any]] | None = None,
    sessions_loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
    is_human: bool = False,
    caller_thread_id: str = "",
    policy_path: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
    max_pups_per_beta: int | None = None,
    max_total_active_agents: int | None = None,
    dedupe_window_s: float | None = None,
    pidless_stale_s: float | None = None,
    pid_alive_fn: Callable[[Any], bool] | None = None,
    now_epoch: float | None = None,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """Evaluate all Pup storm guards and reserve an in-flight slot if allowed.

    Returns ``(err_status, err_body, reservation_id)``:
    - If blocked: ``(409 | 429, structured_error_dict, None)``.
    - If allowed (or non-Pup): ``(None, None, reservation_id_or_None)``.
    """
    if not is_pup_launch(payload):
        return None, None, None

    p = payload if isinstance(payload, Mapping) else {}
    role = resolve_pup_role(p)
    prompt_raw = p.get("prompt") if isinstance(p.get("prompt"), str) else ""
    label_raw = p.get("label") if isinstance(p.get("label"), str) else ""
    norm_label, label_explicit = derive_effective_label(label_raw, prompt_raw)
    task_hash = compute_task_hash(prompt_raw)

    parent_raw = _entry_parent_raw(p)
    parent_key = normalize_parent_id(parent_raw)

    # Human/CEO-only escape hatches; strictly ignored for agent callers.
    force_bypass = bool(is_human and (p.get("force") or p.get("bypass_pup_cap")))
    allow_dup_bypass = bool(is_human and (p.get("allow_duplicate") or force_bypass))

    now = time.time() if now_epoch is None else float(now_epoch)
    alive_fn = pid_alive_fn or _basalt_slots.is_pid_alive
    rdir = pathlib.Path(runs_dir) if runs_dir is not None else None
    runs_dir_key = str(rdir.resolve()) if rdir is not None else ""

    pol = read_pup_guard_policy(policy_path=policy_path, env=env)
    eff_max_pups = (
        int(max_pups_per_beta)
        if max_pups_per_beta is not None
        else int(pol["max_pups_per_beta"])
    )
    eff_max_total = (
        int(max_total_active_agents)
        if max_total_active_agents is not None
        else int(pol["max_total_active_agents"])
    )
    eff_dedupe_s = (
        float(dedupe_window_s)
        if dedupe_window_s is not None
        else float(pol["dedupe_window_s"])
    )
    eff_pidless_stale_s = (
        float(pidless_stale_s)
        if pidless_stale_s is not None
        else float(pol["pidless_stale_s"])
    )

    sessions_list = active_sessions
    if sessions_list is None and sessions_loader is not None and not force_bypass:
        try:
            sessions_list = sessions_loader()
        except Exception:
            sessions_list = []

    with _GUARD_LOCK:
        all_meta_by_key, active_by_key = _scan_runs_dir(
            rdir,
            now_epoch=now,
            dedupe_window_s=eff_dedupe_s,
            pid_alive_fn=alive_fn,
            pidless_stale_s=eff_pidless_stale_s,
        )
        _prune_and_merge_reservations_locked(
            runs_dir_key=runs_dir_key,
            all_meta_by_key=all_meta_by_key,
            active_by_key=active_by_key,
            now_epoch=now,
            dedupe_window_s=eff_dedupe_s,
        )
        _merge_active_sessions(
            sessions_list,
            all_meta_by_key=all_meta_by_key,
            active_by_key=active_by_key,
            pid_alive_fn=alive_fn,
            now_epoch=now,
            pidless_stale_s=eff_pidless_stale_s,
        )

        # 1. Duplicate-Pup storm dedupe guard (same parent + same task_hash / label).
        if parent_key and not allow_dup_bypass:
            for item in active_by_key.values():
                if not item.get("is_pup"):
                    continue
                if item.get("parent_key") != parent_key:
                    continue
                if _is_duplicate_match(
                    incoming_norm_label=norm_label,
                    incoming_label_explicit=label_explicit,
                    incoming_task_hash=task_hash,
                    existing=item,
                ):
                    existing_run_id = str(item.get("run_id") or "")
                    return (
                        409,
                        {
                            "ok": False,
                            "error": (
                                "Duplicate Pup spawn blocked: sibling Pup '%s' under parent '%s' "
                                "with the same label/task is already active."
                            )
                            % (existing_run_id, parent_raw),
                            "code": CODE_DUPLICATE_PUP_SPAWN,
                            "parent_id": parent_raw,
                            "existing_run_id": existing_run_id,
                            "dedupe_window_s": eff_dedupe_s,
                        },
                        None,
                    )

        # 2. Per-Beta concurrent Builder Pup cap (excludes distinct role == "reviewer").
        if parent_key and is_builder_pup_role(role) and not force_bypass:
            sibling_builders = [
                item
                for item in active_by_key.values()
                if item.get("is_pup")
                and item.get("parent_key") == parent_key
                and is_builder_pup_role(item.get("role"))
            ]
            if len(sibling_builders) >= eff_max_pups:
                active_ids = sorted(
                    str(item.get("run_id") or "") for item in sibling_builders if item.get("run_id")
                )
                return (
                    429,
                    {
                        "ok": False,
                        "error": (
                            "Parent '%s' already has %d/%d active sibling Builder Pups running "
                            "(max_pups_per_beta=%d). Wait for a running Pup to finish before spawning another."
                        )
                        % (parent_raw, len(sibling_builders), eff_max_pups, eff_max_pups),
                        "code": CODE_MAX_PUPS_PER_BETA,
                        "parent_id": parent_raw,
                        "active_pups": len(sibling_builders),
                        "active_run_ids": active_ids,
                        "limit": eff_max_pups,
                    },
                    None,
                )

        # 3. Fleet-wide max_total_active_agents ceiling (execution workers only:
        #    Alpha/lead seats live inside max_total_seats, not the worker ceiling).
        if not force_bypass:
            active_workers = [
                rec for rec in active_by_key.values() if rec.get("role") not in ALPHA_ROLES
            ]
            total_active = len(active_workers)
            if total_active >= eff_max_total:
                return (
                    429,
                    {
                        "ok": False,
                        "error": (
                            "Fleet max_total_active_agents ceiling reached (%d/%d active workers). "
                            "Wait for running agents to finish before spawning another Pup."
                        )
                        % (total_active, eff_max_total),
                        "code": CODE_MAX_TOTAL_ACTIVE_AGENTS,
                        "active_agents": total_active,
                        "active_workers": total_active,
                        "limit": eff_max_total,
                    },
                    None,
                )

        reservation_id = "res_" + uuid.uuid4().hex[:12]
        _RESERVATIONS[reservation_id] = {
            "reservation_id": reservation_id,
            "runs_dir_key": runs_dir_key,
            "run_id": "",
            "parent_id": parent_raw,
            "parent_key": parent_key,
            "role": role,
            "label": label_raw,
            "normalized_label": norm_label,
            "label_explicit": label_explicit,
            "task_hash": task_hash,
            "created_at": now,
        }
        return None, None, reservation_id


def confirm_pup_launch(
    reservation_id: str | None,
    *,
    run_id: str,
    runs_dir: pathlib.Path | str | None = None,
    now_epoch: float | None = None,
) -> None:
    """Attach the minted ``run_id`` to a reservation and persist a cross-process marker."""
    if not reservation_id:
        return
    clean_run_id = str(run_id or "").strip()
    if not clean_run_id:
        release_pup_launch(reservation_id, runs_dir=runs_dir)
        return
    with _GUARD_LOCK:
        rec = _RESERVATIONS.get(reservation_id)
        if rec is None:
            return
        rec["run_id"] = clean_run_id
        marker_payload = {
            "run_id": clean_run_id,
            "parent_id": rec["parent_id"],
            "parent_key": rec["parent_key"],
            "role": rec["role"],
            "label": rec["label"],
            "normalized_label": rec["normalized_label"],
            "label_explicit": rec["label_explicit"],
            "task_hash": rec["task_hash"],
            "pid": 0,
            "source": "wolfeden",
            "created_at": _utc_now_iso(now_epoch if now_epoch is not None else rec["created_at"]),
        }
    if runs_dir is not None:
        _write_marker_best_effort(pathlib.Path(runs_dir), marker_payload)


def release_pup_launch(
    reservation_id: str | None,
    *,
    runs_dir: pathlib.Path | str | None = None,
) -> None:
    """Release an in-flight reservation when launch fails or is aborted."""
    if not reservation_id:
        return
    run_id = ""
    with _GUARD_LOCK:
        rec = _RESERVATIONS.pop(reservation_id, None)
        if rec:
            run_id = str(rec.get("run_id") or "").strip()
    if run_id and runs_dir is not None:
        _remove_marker_best_effort(pathlib.Path(runs_dir), run_id)


def reset_guard_state() -> None:
    """Clear all in-memory Pup guard reservations (for hermetic tests)."""
    with _GUARD_LOCK:
        _RESERVATIONS.clear()
