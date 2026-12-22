"""Zero-token per-project Ready-Queue Auto-Wake watcher for idle Lead Alphas.

Closes the gap where callback-only draining stalls once 0 Betas are running:
watches projects that opt in (``auto_drain_ready=True``) on both Bead
create/update/close events and a lightweight periodic daemon sweep, enforces
strict zero-cost guardrails before querying ``bd ready --json``, deduplicates
unchanged ready-queue signatures to prevent wake loops, and sends a compact
``[Ready Queue Auto-Wake]`` turn to the project's live Lead Alpha seat only
(Lead Alpha Sovereignty — never spawns Betas or Pups directly).

All timestamps are strictly ISO-8601 UTC (``Z``). Zero direct ``subprocess``
calls live here: ready Beads are read via :mod:`beads_store.BeadsClient`.
"""

from __future__ import annotations

import copy
import datetime
import os
import pathlib
import re
import threading
import time
from typing import Any, Callable

DEFAULT_SWEEP_INTERVAL_SEC = 30.0
DEFAULT_COOLDOWN_SEC = 120
MIN_COOLDOWN_SEC = 30
MAX_COOLDOWN_SEC = 3600
DEFAULT_MAX_TOTAL_ACTIVE_AGENTS = 10
DEFAULT_BETA_CAP = 3
TOP_READY_BEADS_LIMIT = 10

ALLOWED_MIN_PRIORITIES = ("all", "p0_p1")
PULSE_PAUSE_PHASES = frozenset({"wind_down", "lock_drain", "restarting"})
DEAD_SEAT_STATUSES = frozenset({"stopped", "failed", "error", "killed", "cancelled", "canceled"})
BETA_ROLES = frozenset({"beta", "manager"})
# Alpha/lead seats are coordination, not execution: they are tracked inside
# max_total_seats but never count toward the max_total_active_agents worker ceiling.
ALPHA_LEAD_ROLES = frozenset({"alpha", "den_lead", "orchestrator", "wolfe"})
DISABLE_ENV_VAR = "WOLFEDEN_DISABLE_READY_QUEUE_WATCHER"

_PRIO_RE = re.compile(r"^\s*p?(\d+)\s*$", re.IGNORECASE)


def is_watcher_disabled_by_env() -> bool:
    """Return True when the ready-queue watcher daemon is disabled via env var."""
    val = str(os.environ.get(DISABLE_ENV_VAR) or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _utc_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    dt = datetime.datetime.fromtimestamp(float(epoch), tz=datetime.timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp_cooldown(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return DEFAULT_COOLDOWN_SEC
    try:
        n = int(val)
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_SEC
    if n < MIN_COOLDOWN_SEC:
        return MIN_COOLDOWN_SEC
    if n > MAX_COOLDOWN_SEC:
        return MAX_COOLDOWN_SEC
    return n


def _normalize_min_priority(val: Any) -> str:
    token = str(val or "all").strip().lower()
    return token if token in ALLOWED_MIN_PRIORITIES else "all"


def parse_bead_priority(val: Any) -> int:
    """Parse a Bead priority (``0``, ``1``, ``"P0"``, ``"p1"``, etc.) to an int."""
    if isinstance(val, bool) or val is None:
        return 2
    if isinstance(val, int):
        return max(0, min(9, val))
    m = _PRIO_RE.match(str(val))
    if not m:
        return 2
    return max(0, min(9, int(m.group(1))))


def filter_ready_beads(beads: Any, *, min_priority: str = "all") -> list[dict[str, Any]]:
    """Filter non-epic ready Beads by priority floor and sort deterministically."""
    if not isinstance(beads, (list, tuple)):
        return []
    floor = _normalize_min_priority(min_priority)
    out: list[dict[str, Any]] = []
    for raw in beads:
        if not isinstance(raw, dict):
            continue
        bid = str(raw.get("id") or "").strip()
        if not bid:
            continue
        itype = str(raw.get("issue_type") or raw.get("type") or "").strip().lower()
        if itype == "epic":
            continue
        prio = parse_bead_priority(raw.get("priority"))
        if floor == "p0_p1" and prio not in (0, 1):
            continue
        item = dict(raw)
        item["id"] = bid
        item["_parsed_priority"] = prio
        out.append(item)
    out.sort(key=lambda b: (b["_parsed_priority"], b["id"]))
    return out


def compute_queue_signature(
    filtered_beads: list[dict[str, Any]], *, limit: int = TOP_READY_BEADS_LIMIT
) -> tuple[str, ...]:
    """Return the sorted tuple of the top-N ready Bead IDs for anti-loop dedupe."""
    if not filtered_beads:
        return ()
    top = filtered_beads[: max(1, int(limit))]
    return tuple(sorted(str(b.get("id") or "").strip() for b in top if b.get("id")))


def format_autowake_message(
    project: dict[str, Any],
    top_beads: list[dict[str, Any]],
    *,
    total_ready: int,
    free_beta_slots: int,
    beta_cap: int,
    min_priority: str = "all",
    trigger: str = "periodic",
) -> str:
    """Format a compact structured ``[Ready Queue Auto-Wake]`` wake prompt."""
    slug = str(project.get("slug") or project.get("id") or "project").strip()
    name = str(project.get("name") or slug).strip()
    prio_label = "P0-P1 only" if _normalize_min_priority(min_priority) == "p0_p1" else "all priorities"
    lines = [
        (
            "[Ready Queue Auto-Wake | project: #%s | ready: %d | free Beta slots: %d/%d | filter: %s | trigger: %s]"
            % (slug, int(total_ready), max(0, int(free_beta_slots)), max(1, int(beta_cap)), prio_label, trigger)
        ),
        "Project %s (#%s) has %d ready unblocked Bead(s) waiting while your Lead Alpha seat is idle:"
        % (name, slug, int(total_ready)),
    ]
    for b in top_beads[:TOP_READY_BEADS_LIMIT]:
        bid = str(b.get("id") or "").strip()
        prio = parse_bead_priority(b.get("priority"))
        title = str(b.get("title") or "").strip().replace("\r", " ").replace("\n", " ")
        if len(title) > 120:
            title = title[:117] + "..."
        lines.append("- %s [P%d] %s" % (bid, prio, title or "(untitled)"))
    if total_ready > len(top_beads[:TOP_READY_BEADS_LIMIT]):
        lines.append("... and %d more ready Bead(s)." % (total_ready - len(top_beads[:TOP_READY_BEADS_LIMIT])))
    lines.append(
        "Lead Alpha Sovereignty: inspect `bd ready --json` and delegate within pack concurrency limits "
        "(reusing idle named Betas via /clear with cwd), or leave items intentionally held "
        "(the watcher will not re-wake until the ready queue changes)."
    )
    return "\n".join(lines)


def _select_primary_pack(project: dict[str, Any]) -> dict[str, Any] | None:
    packs = project.get("packs") if isinstance(project.get("packs"), list) else []
    if not packs:
        return None
    primary_id = str(project.get("primary_pack_id") or "").strip()
    if primary_id:
        for pk in packs:
            if isinstance(pk, dict) and str(pk.get("id") or "").strip() == primary_id:
                return pk
    for pk in packs:
        if isinstance(pk, dict) and str(pk.get("state") or "active").strip().lower() == "active":
            return pk
    return packs[0] if isinstance(packs[0], dict) else None


def _project_beta_cap(project: dict[str, Any]) -> int:
    packs = [p for p in (project.get("packs") or []) if isinstance(p, dict)]
    pol = project.get("pack_policy") if isinstance(project.get("pack_policy"), dict) else {}
    mode = str(pol.get("mode") or "single").strip().lower()
    if mode == "simultaneous" and len(packs) >= 2:
        active_caps = [
            max(1, int(pk.get("concurrency_cap") or DEFAULT_BETA_CAP))
            for pk in packs
            if str(pk.get("state") or "active").strip().lower() == "active"
        ]
        if active_caps:
            return sum(active_caps)
    primary = _select_primary_pack(project)
    if primary is not None:
        try:
            cap = int(primary.get("concurrency_cap") or DEFAULT_BETA_CAP)
            return max(1, cap)
        except (TypeError, ValueError):
            return DEFAULT_BETA_CAP
    return DEFAULT_BETA_CAP


def _session_role(sess: dict[str, Any]) -> str:
    return str(sess.get("role") or sess.get("tier") or "").strip().lower()


def _session_belongs_to_project(
    sess: dict[str, Any], project_id: str, thread_projects: dict[str, str]
) -> bool:
    sid = str(sess.get("id") or "").strip()
    if sid and thread_projects.get(sid) == project_id:
        return True
    for aid in sess.get("alias_ids") or ():
        if thread_projects.get(str(aid).strip()) == project_id:
            return True
    if str(sess.get("project_id") or "").strip() == project_id:
        return True
    return False


def _is_delivery_ok(result: Any) -> bool:
    if isinstance(result, bool):
        return result
    if isinstance(result, dict):
        if result.get("ok") is True:
            return True
        # Require an actual immediate delivery (drained >= 1); a queued-only
        # parent_busy response must NOT be recorded as a wake or arm cooldown.
        if int(result.get("drained") or 0) >= 1:
            return True
        return False
    if isinstance(result, tuple) and result:
        return bool(result[0])
    return bool(result)


class ReadyQueueWatcher:
    """Zero-token server-side Ready-Queue Auto-Wake watcher for idle Lead Alphas."""

    def __init__(
        self,
        srv: Any = None,
        *,
        sweep_interval_sec: float = DEFAULT_SWEEP_INTERVAL_SEC,
        clock: Callable[[], float] | None = None,
        wake_fn: Callable[[str, str, dict[str, Any]], Any] | None = None,
        ready_beads_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        sessions_fn: Callable[[], list[dict[str, Any]]] | None = None,
        projects_state_fn: Callable[[], dict[str, Any]] | None = None,
        spend_guard_fn: Callable[[], dict[str, Any]] | None = None,
        fleet_policy_fn: Callable[[], dict[str, Any]] | None = None,
        pulse_status_fn: Callable[[], dict[str, Any] | None] | None = None,
        is_draining_fn: Callable[[], bool] | None = None,
        is_busy_fn: Callable[[str], bool] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._srv = srv
        self.sweep_interval_sec = max(1.0, float(sweep_interval_sec))
        self._clock = clock or time.time
        self._wake_fn = wake_fn
        self._ready_beads_fn = ready_beads_fn
        self._sessions_fn = sessions_fn
        self._projects_state_fn = projects_state_fn
        self._spend_guard_fn = spend_guard_fn
        self._fleet_policy_fn = fleet_policy_fn
        self._pulse_status_fn = pulse_status_fn
        self._is_draining_fn = is_draining_fn
        self._is_busy_fn = is_busy_fn
        self._on_event = on_event

        self._lock = threading.RLock()
        self._project_locks: dict[str, threading.RLock] = {}
        self._stop_event = threading.Event()
        self._trigger_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_triggers: dict[str, str] = {}
        self._last_sweep_epoch: float | None = None
        self._project_state: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._trigger_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="wolfeden-ready-queue-watcher",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            thread = self._thread
            self._stop_event.set()
            self._trigger_event.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def reset(self) -> None:
        """Clear runtime watcher state (used by hermetic test resets)."""
        with self._lock:
            self._project_state.clear()
            self._pending_triggers.clear()
            self._last_sweep_epoch = None

    def _run_loop(self) -> None:
        next_sweep = time.monotonic() + self.sweep_interval_sec
        while not self._stop_event.is_set():
            wait_sec = max(0.05, min(self.sweep_interval_sec, next_sweep - time.monotonic()))
            self._trigger_event.wait(timeout=wait_sec)
            if self._stop_event.is_set():
                break
            self._trigger_event.clear()
            with self._lock:
                pending = list(self._pending_triggers.items())
                self._pending_triggers.clear()
            for pid, reason in pending:
                if self._stop_event.is_set():
                    break
                try:
                    self.check_project(pid, trigger=reason)
                except Exception:
                    pass
            now_mono = time.monotonic()
            if now_mono >= next_sweep and not self._stop_event.is_set():
                try:
                    self.sweep_once(trigger="periodic")
                except Exception:
                    pass
                next_sweep = time.monotonic() + self.sweep_interval_sec

    def trigger_project_check(
        self,
        project_id: str,
        *,
        reason: str = "bead_event",
        async_run: bool = True,
    ) -> dict[str, Any] | None:
        """Schedule (or synchronously run) a ready-queue check for ``project_id``."""
        pid = str(project_id or "").strip()
        if not pid:
            return None
        if not async_run:
            return self.check_project(pid, trigger=reason)
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            if running:
                self._pending_triggers[pid] = str(reason or "bead_event")
                self._trigger_event.set()
                return None

        def _one_shot() -> None:
            try:
                self.check_project(pid, trigger=reason)
            except Exception:
                pass

        threading.Thread(
            target=_one_shot,
            name="wolfeden-rqw-trigger",
            daemon=True,
        ).start()
        return None

    # ------------------------------------------------------------------
    # Default adapters backed by ``self._srv``
    # ------------------------------------------------------------------

    def _load_projects_state(self) -> dict[str, Any]:
        if self._projects_state_fn is not None:
            st = self._projects_state_fn()
            return st if isinstance(st, dict) else {"projects": [], "thread_projects": {}}
        if self._srv is not None and hasattr(self._srv, "_projects"):
            try:
                st = self._srv._projects.load_projects_state()
                return st if isinstance(st, dict) else {"projects": [], "thread_projects": {}}
            except Exception:
                return {"projects": [], "thread_projects": {}}
        return {"projects": [], "thread_projects": {}}

    def _load_sessions(self) -> list[dict[str, Any]]:
        if self._sessions_fn is not None:
            data = self._sessions_fn()
            return list(data) if isinstance(data, (list, tuple)) else []
        if self._srv is not None and hasattr(self._srv, "_list_sessions"):
            try:
                data = self._srv._list_sessions()
                return list(data) if isinstance(data, (list, tuple)) else []
            except Exception:
                return []
        return []

    def _load_spend_guard(self) -> dict[str, Any]:
        if self._spend_guard_fn is not None:
            sg = self._spend_guard_fn()
            return sg if isinstance(sg, dict) else {}
        if self._srv is not None:
            fn = getattr(self._srv, "_get_spend_guard_for_fleet", None) or getattr(
                self._srv, "_compute_spend_guard", None
            )
            if callable(fn):
                try:
                    sg = fn()
                    return sg if isinstance(sg, dict) else {}
                except Exception:
                    return {}
        return {}

    def _load_fleet_policy(self) -> dict[str, Any]:
        if self._fleet_policy_fn is not None:
            pol = self._fleet_policy_fn()
            return pol if isinstance(pol, dict) else {}
        if self._srv is not None and hasattr(self._srv, "_get_fleet_planner"):
            try:
                res = self._srv._get_fleet_planner().get_policy()
                if isinstance(res, dict):
                    inner = res.get("policy")
                    return inner if isinstance(inner, dict) else res
            except Exception:
                return {}
        return {}

    def _load_pulse_status(self) -> dict[str, Any] | None:
        if self._pulse_status_fn is not None:
            return self._pulse_status_fn()
        if self._srv is not None and hasattr(self._srv, "_get_pulse_service"):
            try:
                return self._srv._get_pulse_service().get_status(include_active_count=False)
            except Exception:
                return None
        return None

    def _check_is_draining(self) -> bool:
        if self._is_draining_fn is not None:
            return bool(self._is_draining_fn())
        if self._srv is not None:
            if bool(getattr(self._srv, "_RESTART_IN_PROGRESS", False)):
                return True
            rd = getattr(self._srv, "_restart_drain", None)
            if rd is not None and hasattr(rd, "is_draining"):
                try:
                    return bool(rd.is_draining())
                except Exception:
                    return False
        return False

    def _check_is_busy(self, session_id: str) -> bool:
        if self._is_busy_fn is not None:
            return bool(self._is_busy_fn(session_id))
        if self._srv is not None and hasattr(self._srv, "_is_session_busy"):
            try:
                return bool(self._srv._is_session_busy(session_id))
            except Exception:
                return False
        return False

    def _query_ready_beads(self, project: dict[str, Any]) -> dict[str, Any]:
        if self._ready_beads_fn is not None:
            res = self._ready_beads_fn(project)
            return res if isinstance(res, dict) else {"ok": False, "error": "invalid ready beads result"}
        cwd = str(project.get("root_cwd") or project.get("cwd") or "").strip()
        if not cwd or not pathlib.Path(cwd).is_dir():
            return {"ok": False, "code": "missing_workspace", "error": "workspace directory does not exist"}
        if self._srv is not None and hasattr(self._srv, "_beads_store"):
            beads_mod = self._srv._beads_store
        else:
            import beads_store as beads_mod  # type: ignore
        allowed = [cwd]
        for ed in project.get("extra_dirs") or []:
            ep = ed.get("path") if isinstance(ed, dict) else ed
            if ep and str(ep).strip():
                allowed.append(str(ep).strip())
        client = beads_mod.BeadsClient(allowed_roots=allowed)
        return client.list_beads(cwd, ready_only=True)

    def _deliver_wake(self, lead_thread_id: str, message: str, meta: dict[str, Any]) -> Any:
        if self._wake_fn is not None:
            return self._wake_fn(lead_thread_id, message, meta)
        if self._srv is not None and hasattr(self._srv, "_wake_thread_for_ready_queue"):
            return self._srv._wake_thread_for_ready_queue(lead_thread_id, message, meta=meta)
        return False

    def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event_type, payload)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Guardrail evaluators
    # ------------------------------------------------------------------

    def _resolve_live_lead_alpha(
        self,
        project: dict[str, Any],
        sessions: list[dict[str, Any]],
        thread_projects: dict[str, str],
    ) -> tuple[dict[str, Any] | None, str | None]:
        primary = _select_primary_pack(project)
        raw_tid = str(
            (primary or {}).get("lead_thread_id") or project.get("lead_thread_id") or ""
        ).strip()
        if not raw_tid:
            return None, None

        by_id: dict[str, dict[str, Any]] = {}
        for s in sessions:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or "").strip()
            if sid:
                by_id[sid] = s
                for aid in s.get("alias_ids") or ():
                    aid_s = str(aid).strip()
                    if aid_s and aid_s not in by_id:
                        by_id[aid_s] = s

        # Follow shift rotations to the live leaf (bounded to prevent cycles).
        target_tid = raw_tid
        seen: set[str] = set()
        for _ in range(16):
            if target_tid in seen:
                return None, None
            seen.add(target_tid)
            cand = by_id.get(target_tid)
            if cand is None:
                return None, None
            rot = str(cand.get("rotated_to") or "").strip()
            if not rot:
                break
            target_tid = rot

        sess = by_id.get(target_tid)
        if sess is None or str(sess.get("rotated_to") or "").strip():
            return None, None
        sid = str(sess.get("id") or target_tid).strip()
        if sess.get("archived"):
            return None, None
        if str(sess.get("source") or "").strip().lower() == "antigravity" or sid.startswith("antigravity:"):
            return None, None
        if str(sess.get("status") or "").strip().lower() in DEAD_SEAT_STATUSES:
            return None, None
        mapped_pid = thread_projects.get(sid)
        if mapped_pid and mapped_pid != str(project.get("id") or ""):
            return None, None
        return sess, sid

    def _is_quota_unhealthy(
        self, project: dict[str, Any], spend_guard: dict[str, Any]
    ) -> tuple[bool, str | None, str | None]:
        sg = spend_guard if isinstance(spend_guard, dict) else {}
        if sg.get("maintenance_mode"):
            return True, "maintenance_mode", "Maintenance mode is active"
        if (
            sg.get("effective_low_spend")
            or sg.get("limit_reached")
            or sg.get("chain_exhausted")
            or sg.get("primary_exhausted")
        ):
            return True, "quota_pressure", "Spend guard / low-spend quota limit active"

        pol = project.get("pack_policy") if isinstance(project.get("pack_policy"), dict) else {}
        try:
            proj_thresh = float(pol.get("failover_quota_pct") or 90.0)
        except (TypeError, ValueError):
            proj_thresh = 90.0
        try:
            sg_thresh = float(sg.get("failover_threshold_pct") or 95.0)
        except (TypeError, ValueError):
            sg_thresh = 95.0

        primary = _select_primary_pack(project)
        if primary is not None:
            if str(primary.get("state") or "").strip().lower() == "quota_exhausted":
                return True, "quota_pressure", "Primary Pack is marked quota_exhausted"
            p_quota = primary.get("quota") if isinstance(primary.get("quota"), dict) else {}
            if p_quota.get("exhausted"):
                return True, "quota_pressure", "Primary Pack quota exhausted"
            p_peak = p_quota.get("peak_pct")
            if p_peak is not None:
                try:
                    if float(p_peak) >= proj_thresh:
                        return (
                            True,
                            "quota_pressure",
                            "Primary Pack quota %.0f%% >= threshold %.0f%%" % (float(p_peak), proj_thresh),
                        )
                except (TypeError, ValueError):
                    pass
            # Also check matching pack entry in spend_guard priority_chain.
            p_stack = str(primary.get("model_stack_id") or project.get("model_stack_id") or "").strip()
            for entry in sg.get("priority_chain") or []:
                if not isinstance(entry, dict):
                    continue
                if p_stack and str(entry.get("pack_id") or "").strip() == p_stack:
                    if entry.get("exhausted"):
                        return True, "quota_pressure", "Model stack '%s' quota exhausted" % p_stack
                    e_peak = entry.get("peak_pct")
                    if e_peak is not None:
                        try:
                            if float(e_peak) >= min(proj_thresh, sg_thresh):
                                return (
                                    True,
                                    "quota_pressure",
                                    "Model stack '%s' peak %.0f%% >= threshold" % (p_stack, float(e_peak)),
                                )
                        except (TypeError, ValueError):
                            pass

        sg_peak = sg.get("peak_pct")
        if sg_peak is not None:
            try:
                if float(sg_peak) >= sg_thresh:
                    return (
                        True,
                        "quota_pressure",
                        "Active pack peak %.0f%% >= failover threshold %.0f%%" % (float(sg_peak), sg_thresh),
                    )
            except (TypeError, ValueError):
                pass

        return False, None, None

    # ------------------------------------------------------------------
    # Core evaluation
    # ------------------------------------------------------------------

    def _record_state(
        self,
        project_id: str,
        project: dict[str, Any] | None,
        *,
        now_epoch: float,
        outcome: str,
        skip_reason: str | None = None,
        skip_detail: str | None = None,
        ready_count: int | None = None,
        woke: bool = False,
        signature: list[str] | None = None,
        clear_signature: bool = False,
        cooldown_sec: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            entry = dict(self._project_state.get(project_id) or {})
            entry["project_id"] = project_id
            if project is not None:
                entry["project_slug"] = str(project.get("slug") or project_id)
                entry["auto_drain_ready"] = bool(project.get("auto_drain_ready", False))
                entry["auto_drain_min_priority"] = _normalize_min_priority(
                    project.get("auto_drain_min_priority")
                )
                entry["auto_drain_cooldown_sec"] = _clamp_cooldown(
                    cooldown_sec if cooldown_sec is not None else project.get("auto_drain_cooldown_sec")
                )
            else:
                entry.setdefault("project_slug", project_id)
                entry.setdefault("auto_drain_ready", False)
                entry.setdefault("auto_drain_min_priority", "all")
                entry.setdefault("auto_drain_cooldown_sec", DEFAULT_COOLDOWN_SEC)

            entry["last_checked_at"] = _utc_iso(now_epoch)
            entry["last_outcome"] = outcome
            entry["skip_reason"] = skip_reason
            entry["skip_detail"] = skip_detail
            if ready_count is not None:
                entry["last_ready_count"] = int(ready_count)
            else:
                entry.setdefault("last_ready_count", 0)
            entry.setdefault("wake_count", 0)
            entry.setdefault("last_nudged_signature", [])
            if clear_signature:
                entry["last_nudged_signature"] = []
            elif signature is not None:
                entry["last_nudged_signature"] = list(signature)
            if woke:
                entry["last_wake_epoch"] = float(now_epoch)
                entry["last_wake_at"] = _utc_iso(now_epoch)
                entry["wake_count"] = int(entry.get("wake_count") or 0) + 1
            else:
                entry.setdefault("last_wake_epoch", None)
                entry.setdefault("last_wake_at", None)

            cd = int(entry.get("auto_drain_cooldown_sec") or DEFAULT_COOLDOWN_SEC)
            lw = entry.get("last_wake_epoch")
            if lw is not None and (now_epoch - float(lw)) < cd:
                entry["next_eligible_at"] = _utc_iso(float(lw) + cd)
            else:
                entry["next_eligible_at"] = None

            self._project_state[project_id] = entry
            return self._public_entry(entry)

    @staticmethod
    def _public_entry(entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "project_id": entry.get("project_id"),
            "project_slug": entry.get("project_slug"),
            "auto_drain_ready": bool(entry.get("auto_drain_ready", False)),
            "auto_drain_min_priority": entry.get("auto_drain_min_priority", "all"),
            "auto_drain_cooldown_sec": int(entry.get("auto_drain_cooldown_sec") or DEFAULT_COOLDOWN_SEC),
            "last_checked_at": entry.get("last_checked_at"),
            "last_wake_at": entry.get("last_wake_at"),
            "next_eligible_at": entry.get("next_eligible_at"),
            "last_nudged_signature": list(entry.get("last_nudged_signature") or []),
            "last_ready_count": int(entry.get("last_ready_count") or 0),
            "last_outcome": entry.get("last_outcome") or "idle",
            "skip_reason": entry.get("skip_reason"),
            "skip_detail": entry.get("skip_detail"),
            "wake_count": int(entry.get("wake_count") or 0),
        }

    def _get_project_lock(self, project_id: str) -> threading.RLock:
        with self._lock:
            lock = self._project_locks.get(project_id)
            if lock is None:
                lock = threading.RLock()
                self._project_locks[project_id] = lock
            return lock

    def check_project(
        self,
        project_id: str,
        *,
        trigger: str = "event",
        project: dict[str, Any] | None = None,
        projects_state: dict[str, Any] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        spend_guard: dict[str, Any] | None = None,
        fleet_policy: dict[str, Any] | None = None,
        pulse_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate all 8 guardrails for one project and wake its idle Lead Alpha if clear."""
        pid = str(project_id or "").strip()
        if not pid:
            return {
                "project_id": "",
                "woke": False,
                "outcome": "skipped",
                "skip_reason": "project_not_found",
            }
        with self._get_project_lock(pid):
            return self._check_project_locked(
                pid,
                trigger=trigger,
                project=project,
                projects_state=projects_state,
                sessions=sessions,
                spend_guard=spend_guard,
                fleet_policy=fleet_policy,
                pulse_status=pulse_status,
            )

    def _check_project_locked(
        self,
        pid: str,
        *,
        trigger: str = "event",
        project: dict[str, Any] | None = None,
        projects_state: dict[str, Any] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        spend_guard: dict[str, Any] | None = None,
        fleet_policy: dict[str, Any] | None = None,
        pulse_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = float(self._clock())
        st = projects_state if isinstance(projects_state, dict) else self._load_projects_state()
        thread_projects = st.get("thread_projects") if isinstance(st.get("thread_projects"), dict) else {}

        proj = project
        if proj is None:
            for item in st.get("projects") or []:
                if isinstance(item, dict) and str(item.get("id") or "").strip() == pid:
                    proj = item
                    break
        if proj is None:
            return {
                "project_id": pid,
                "woke": False,
                "outcome": "skipped",
                "skip_reason": "project_not_found",
            }

        pid = str(proj.get("id") or pid).strip()
        cooldown = _clamp_cooldown(proj.get("auto_drain_cooldown_sec"))
        min_prio = _normalize_min_priority(proj.get("auto_drain_min_priority"))

        def _skip(reason: str, detail: str | None = None, *, ready_count: int | None = None, clear_sig: bool = False) -> dict[str, Any]:
            rec = self._record_state(
                pid,
                proj,
                now_epoch=now,
                outcome="skipped",
                skip_reason=reason,
                skip_detail=detail,
                ready_count=ready_count,
                clear_signature=clear_sig,
                cooldown_sec=cooldown,
            )
            return {"woke": False, "outcome": "skipped", "skip_reason": reason, "status": rec}

        # Guardrail 1: opt-in enabled
        if not bool(proj.get("auto_drain_ready", False)):
            return _skip("disabled", "auto_drain_ready is disabled")

        # Guardrail 2: project must be active (never wake paused/completed/archived)
        proj_status = str(proj.get("status") or "active").strip().lower()
        if proj_status != "active":
            return _skip("project_not_active", f"Project status is '{proj_status}'")

        # Guardrail 6 (checked early at zero cost): server draining / Pulse wind_down or lock_drain
        if self._check_is_draining():
            return _skip("server_draining", "Server is draining or restarting")
        ps = pulse_status if pulse_status is not None else self._load_pulse_status()
        if isinstance(ps, dict):
            phase = str(ps.get("phase") or "").strip().lower()
            if phase in PULSE_PAUSE_PHASES:
                return _skip(f"pulse_{phase}", f"Pulse phase is '{phase}'")

        # Guardrail 7: cooldown elapsed since last wake
        with self._lock:
            prev_entry = dict(self._project_state.get(pid) or {})
        last_wake_epoch = prev_entry.get("last_wake_epoch")
        if last_wake_epoch is not None and (now - float(last_wake_epoch)) < cooldown:
            rem = max(1, int(round(cooldown - (now - float(last_wake_epoch)))))
            return _skip("cooldown_active", f"Cooldown active ({rem}s remaining)")

        # Guardrail 3: live Lead Alpha seat exists and is idle
        sess_list = sessions if sessions is not None else self._load_sessions()
        lead_sess, lead_tid = self._resolve_live_lead_alpha(proj, sess_list, thread_projects)
        if lead_sess is None or not lead_tid:
            return _skip("no_live_lead_alpha", "No live, replyable Lead Alpha seat found")
        if str(lead_sess.get("status") or "").strip().lower() == "running" or self._check_is_busy(lead_tid):
            return _skip("lead_alpha_busy", "Lead Alpha seat is currently running")

        # Guardrail 4: project/pack active Betas < concurrency cap
        beta_cap = _project_beta_cap(proj)
        active_betas = 0
        # Guardrail 5 counts execution workers only: Alpha/lead seats are
        # coordination, tracked inside max_total_seats, never in the worker ceiling.
        total_active_workers = 0
        for s in sess_list:
            if not isinstance(s, dict) or s.get("archived"):
                continue
            if str(s.get("rotated_to") or "").strip():
                continue
            if str(s.get("status") or "").strip().lower() != "running":
                continue
            if _session_role(s) not in ALPHA_LEAD_ROLES:
                total_active_workers += 1
            if _session_role(s) in BETA_ROLES and _session_belongs_to_project(s, pid, thread_projects):
                active_betas += 1
        if active_betas >= beta_cap:
            return _skip("beta_cap_reached", f"Active Betas {active_betas}/{beta_cap} at cap")

        # Guardrail 5 (fleet): active workers < max_total_active_agents
        fp = fleet_policy if isinstance(fleet_policy, dict) else self._load_fleet_policy()
        try:
            max_agents = max(1, int(fp.get("max_total_active_agents") or DEFAULT_MAX_TOTAL_ACTIVE_AGENTS))
        except (TypeError, ValueError):
            max_agents = DEFAULT_MAX_TOTAL_ACTIVE_AGENTS
        if total_active_workers >= max_agents:
            return _skip(
                "fleet_ceiling_reached",
                f"Fleet active workers {total_active_workers}/{max_agents} at ceiling",
            )

        # Guardrail 5 (quota): pack quota healthy
        sg = spend_guard if isinstance(spend_guard, dict) else self._load_spend_guard()
        unhealthy, q_reason, q_detail = self._is_quota_unhealthy(proj, sg)
        if unhealthy:
            return _skip(q_reason or "quota_pressure", q_detail)

        # Zero-token Ready Beads check + priority filter + anti-loop signature dedupe
        beads_res = self._query_ready_beads(proj)
        if not isinstance(beads_res, dict) or not beads_res.get("ok"):
            err_msg = str((beads_res or {}).get("error") or "bd ready query failed")
            rec = self._record_state(
                pid,
                proj,
                now_epoch=now,
                outcome="error",
                skip_reason="beads_query_error",
                skip_detail=err_msg[:200],
                cooldown_sec=cooldown,
            )
            return {"woke": False, "outcome": "error", "skip_reason": "beads_query_error", "status": rec}

        filtered = filter_ready_beads(beads_res.get("beads") or [], min_priority=min_prio)
        if not filtered:
            return _skip("queue_empty", "No matching ready Beads", ready_count=0, clear_sig=True)

        sig = compute_queue_signature(filtered, limit=TOP_READY_BEADS_LIMIT)
        prev_sig = tuple(prev_entry.get("last_nudged_signature") or ())
        if prev_sig and sig == prev_sig:
            return _skip(
                "queue_unchanged",
                "Ready Bead queue unchanged since last wake",
                ready_count=len(filtered),
            )

        # All guardrails green: wake Lead Alpha seat ONLY (never spawn Betas/Pups)
        top_beads = filtered[:TOP_READY_BEADS_LIMIT]
        free_slots = max(0, beta_cap - active_betas)
        message = format_autowake_message(
            proj,
            top_beads,
            total_ready=len(filtered),
            free_beta_slots=free_slots,
            beta_cap=beta_cap,
            min_priority=min_prio,
            trigger=trigger,
        )
        wake_meta = {
            "project_id": pid,
            "project_slug": str(proj.get("slug") or pid),
            "trigger": trigger,
            "signature": list(sig),
            "ready_count": len(filtered),
            "free_beta_slots": free_slots,
            "beta_cap": beta_cap,
            "lead_thread_id": lead_tid,
        }
        try:
            delivery = self._deliver_wake(lead_tid, message, wake_meta)
        except Exception as exc:
            rec = self._record_state(
                pid,
                proj,
                now_epoch=now,
                outcome="error",
                skip_reason="wake_delivery_failed",
                skip_detail=str(exc)[:200],
                ready_count=len(filtered),
                cooldown_sec=cooldown,
            )
            return {"woke": False, "outcome": "error", "skip_reason": "wake_delivery_failed", "status": rec}

        if not _is_delivery_ok(delivery):
            delivery_reason = (
                str(delivery.get("reason") or "").strip().lower()
                if isinstance(delivery, dict)
                else ""
            )
            if delivery_reason == "parent_busy":
                return _skip(
                    "lead_alpha_busy",
                    "Lead Alpha became busy before wake delivery",
                    ready_count=len(filtered),
                )
            if delivery_reason == "duplicate":
                return _skip(
                    "wake_already_queued",
                    "Wake for this ready queue is already queued for Lead Alpha",
                    ready_count=len(filtered),
                )
            rec = self._record_state(
                pid,
                proj,
                now_epoch=now,
                outcome="error",
                skip_reason="wake_delivery_failed",
                skip_detail="Lead Alpha delivery returned false/unacknowledged",
                ready_count=len(filtered),
                cooldown_sec=cooldown,
            )
            return {"woke": False, "outcome": "error", "skip_reason": "wake_delivery_failed", "status": rec}

        rec = self._record_state(
            pid,
            proj,
            now_epoch=now,
            outcome="woke",
            skip_reason=None,
            skip_detail=None,
            ready_count=len(filtered),
            woke=True,
            signature=list(sig),
            cooldown_sec=cooldown,
        )
        self._emit_event(
            "ready_queue_wake",
            {
                "project_id": pid,
                "project_slug": str(proj.get("slug") or pid),
                "lead_thread_id": lead_tid,
                "ready_count": len(filtered),
                "signature": list(sig),
                "trigger": trigger,
                "woke_at": rec["last_wake_at"],
            },
        )
        return {
            "woke": True,
            "outcome": "woke",
            "skip_reason": None,
            "lead_thread_id": lead_tid,
            "signature": list(sig),
            "ready_count": len(filtered),
            "free_beta_slots": free_slots,
            "status": rec,
        }

    def sweep_once(self, *, trigger: str = "periodic") -> dict[str, dict[str, Any]]:
        """Run one zero-token sweep across all projects."""
        now = float(self._clock())
        st = self._load_projects_state()
        projects = [p for p in (st.get("projects") or []) if isinstance(p, dict) and p.get("id")]
        # Only fetch shared snapshots if at least one active project opted in.
        has_enabled = any(
            bool(p.get("auto_drain_ready", False))
            and str(p.get("status") or "active").strip().lower() == "active"
            for p in projects
        )
        sessions = self._load_sessions() if has_enabled else []
        spend_guard = self._load_spend_guard() if has_enabled else {}
        fleet_policy = self._load_fleet_policy() if has_enabled else {}
        pulse_status = self._load_pulse_status() if has_enabled else None

        results: dict[str, dict[str, Any]] = {}
        for proj in projects:
            pid = str(proj["id"])
            results[pid] = self.check_project(
                pid,
                trigger=trigger,
                project=proj,
                projects_state=st,
                sessions=sessions,
                spend_guard=spend_guard,
                fleet_policy=fleet_policy,
                pulse_status=pulse_status,
            )
        with self._lock:
            self._last_sweep_epoch = now
        return results

    # ------------------------------------------------------------------
    # Status inspection
    # ------------------------------------------------------------------

    def get_project_status(
        self, project_id: str, *, project: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Return a thread-safe status snapshot for a single project."""
        pid = str(project_id or "").strip()
        now = float(self._clock())
        with self._lock:
            raw = dict(self._project_state.get(pid) or {})
        proj = project
        if proj is None and not raw:
            st = self._load_projects_state()
            for item in st.get("projects") or []:
                if isinstance(item, dict) and str(item.get("id") or "").strip() == pid:
                    proj = item
                    break
        if proj is not None:
            raw["project_id"] = pid
            raw["project_slug"] = str(proj.get("slug") or pid)
            raw["auto_drain_ready"] = bool(proj.get("auto_drain_ready", False))
            raw["auto_drain_min_priority"] = _normalize_min_priority(
                proj.get("auto_drain_min_priority")
            )
            raw["auto_drain_cooldown_sec"] = _clamp_cooldown(proj.get("auto_drain_cooldown_sec"))
        else:
            raw.setdefault("project_id", pid)
            raw.setdefault("project_slug", pid)
            raw.setdefault("auto_drain_ready", False)
            raw.setdefault("auto_drain_min_priority", "all")
            raw.setdefault("auto_drain_cooldown_sec", DEFAULT_COOLDOWN_SEC)

        cd = int(raw.get("auto_drain_cooldown_sec") or DEFAULT_COOLDOWN_SEC)
        lw = raw.get("last_wake_epoch")
        if lw is not None and (now - float(lw)) < cd:
            raw["next_eligible_at"] = _utc_iso(float(lw) + cd)
        else:
            raw["next_eligible_at"] = None
        return self._public_entry(raw)

    def get_status(self, *, project_id: str | None = None) -> dict[str, Any]:
        """Return the read-only payload for ``GET /api/ready-queue-watcher/status``."""
        st = self._load_projects_state()
        projects_by_id: dict[str, dict[str, Any]] = {}
        for item in st.get("projects") or []:
            if isinstance(item, dict) and item.get("id"):
                projects_by_id[str(item["id"])] = item

        with self._lock:
            tracked_ids = set(self._project_state.keys())
            last_sweep = _utc_iso(self._last_sweep_epoch)
        all_ids = sorted(set(projects_by_id.keys()) | tracked_ids)
        if project_id:
            target = str(project_id).strip()
            all_ids = [pid for pid in all_ids if pid == target or (projects_by_id.get(pid) or {}).get("slug") == target]

        per_project: dict[str, dict[str, Any]] = {}
        for pid in all_ids:
            per_project[pid] = self.get_project_status(pid, project=projects_by_id.get(pid))

        return {
            "ok": True,
            "running": self.is_running(),
            "sweep_interval_sec": self.sweep_interval_sec,
            "last_sweep_at": last_sweep,
            "projects": copy.deepcopy(per_project),
        }
