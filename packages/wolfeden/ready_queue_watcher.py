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

wp-bl9.3 (watcher phase): the wake target is no longer hard-wired to the
single lead mirror. The ready queue is routed across the project's registered
domain-Alpha seats (``projects.list_pack_domain_alphas`` /
``projects.resolve_pack_default_domain_alpha``) by label/domain affinity, with
deterministic tie-breaks, a default-seat fallback and full legacy
single-Alpha continuity. Seat threads are resolved against the live runtime
session registry (Claude, Codex/harness and alias ids included) so a seat is
only woken when it is live and replyable. The ``no_live_lead_alpha`` #den
alert now fires only when there is actually work to route: a project without
a ``.beads`` store, or with zero matching ready Beads, stays silent
(CEO brg_00663fd37f).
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

import projects as _projects

DEFAULT_SWEEP_INTERVAL_SEC = 30.0
DEFAULT_COOLDOWN_SEC = 120
MIN_COOLDOWN_SEC = 30
MAX_COOLDOWN_SEC = 3600
DEFAULT_MAX_TOTAL_ACTIVE_AGENTS = 10
DEFAULT_BETA_CAP = 3
TOP_READY_BEADS_LIMIT = 10
# wp-4y0.41: a peak at/above this pct is a hard quota block even when $0
# local-basalt slots are free; below it (and above the project failover
# threshold) the wake is soft-bypassed onto free Basalt slots.
HARD_QUOTA_BLOCK_PCT = 98.0
# wp-4y0.41: #den seatless-project alerts fire at most once per cooldown per
# project (tracked in memory on the watcher) so Den Lead is never spammed.
NO_LEAD_ALERT_COOLDOWN_SEC = 1800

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


def _coerce_peak_pct(val: Any) -> float | None:
    """Coerce a quota peak reading to float; ``None`` when absent or invalid."""
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _coerce_slot_count(val: Any) -> int | None:
    """Coerce a seat/slot count to a non-negative int; ``None`` when absent/invalid."""
    if val is None or isinstance(val, bool):
        return None
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return None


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
    quota_advisory: str | None = None,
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
    advisory = str(quota_advisory or "").strip()
    if advisory:
        lines.append(advisory)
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


def _build_session_id_index(sessions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map every runtime session identifier variant to its session record.

    wp-bl9.3: a registered Alpha seat thread names the seat the way the
    runtime knows it — a Claude Code session id, a Codex/harness
    ``session_id``, a prior-session id, an ``agy_conversation_id`` or an
    alias — not necessarily the record's own ``id``. Indexing every variant
    (plus the ``local_``-stripped form the runtime registers) is what makes
    seat lookup authenticated against the live session registry instead of
    trusting a stale thread id. The record's own ``id`` wins key collisions.
    """
    index: dict[str, dict[str, Any]] = {}

    def _register(key: Any, sess: dict[str, Any]) -> None:
        val = str(key or "").strip()
        if not val:
            return
        index.setdefault(val, sess)
        if val.startswith("local_") and len(val) > 6:
            index.setdefault(val[6:], sess)

    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        _register(sess.get("id"), sess)
        for field in ("session_id", "agy_conversation_id"):
            _register(sess.get(field), sess)
        for prior in sess.get("prior_session_ids") or ():
            _register(prior, sess)
        for alias in sess.get("alias_ids") or ():
            _register(alias, sess)
    return index


def _coerce_label_tokens(raw: Any) -> list[str]:
    """Coerce a label list/comma-string value to unique lowercase tokens."""
    if isinstance(raw, str):
        items: Any = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = raw
    else:
        items = []
    out: list[str] = []
    for item in items:
        token = str(item or "").strip().lower()
        if token and token not in out:
            out.append(token)
    return out


def _bead_label_tokens(bead: dict[str, Any]) -> set[str]:
    """The lowercase label tokens of one ready Bead (``labels`` list/string)."""
    return set(_coerce_label_tokens(bead.get("labels")))


def _seat_affinity_tokens(seat: dict[str, Any]) -> set[str]:
    """The label/domain tokens a seat claims affinity for (wp-bl9.3).

    ``label_affinity`` is the canonical seat label list (``labels`` the
    compatible alias); the seat's ``domain`` token joins them, so a Bead
    labelled with the domain itself routes to that domain's seat.
    """
    raw = seat.get("label_affinity")
    if raw is None:
        raw = seat.get("labels")
    out = set(_coerce_label_tokens(raw))
    domain = str(seat.get("domain") or "").strip().lower()
    if domain:
        out.add(domain)
    return out


def _enumerate_project_alpha_seats(project: dict[str, Any]) -> list[dict[str, Any]]:
    """Candidate Alpha seats of ``project`` in deterministic registration order.

    wp-bl9.3 watcher phase: the primary Pack's effective seats via
    :func:`projects.list_pack_domain_alphas` — a legacy Pack derives its
    single default seat from its lead fields, so single-Alpha Packs behave
    exactly as before — with the default seat resolved through
    :func:`projects.resolve_pack_default_domain_alpha`. The default seat
    without its own thread rides the Pack's lead mirror (the same rule the
    Bridge stamps with). A project with no usable Pack seat falls back to the
    project-level lead mirror (the pre-Packs legacy shape) as one default
    seat. Seat copies only: registration records are never mutated.
    """
    primary = _select_primary_pack(project)
    mirror_tid = str((primary or {}).get("lead_thread_id") or "").strip()
    if not mirror_tid:
        mirror_tid = str(project.get("lead_thread_id") or "").strip()
    if primary is not None:
        seats = _projects.list_pack_domain_alphas(primary)
        if seats:
            default_seat = _projects.resolve_pack_default_domain_alpha(primary)
            default_handle = str((default_seat or {}).get("handle") or "")
            for seat in seats:
                seat.setdefault("is_default", False)
                seat.setdefault("pack_id", primary.get("id"))
                if (
                    not str(seat.get("thread_id") or "").strip()
                    and default_handle
                    and str(seat.get("handle") or "") == default_handle
                ):
                    seat["thread_id"] = mirror_tid or None
            return seats
    handle = str(project.get("lead_alpha_handle") or "").strip()
    if not mirror_tid and not handle:
        return []
    return [
        {
            "handle": handle,
            "domain": "",
            "label_affinity": [],
            "labels": [],
            "thread_id": mirror_tid or None,
            "model_stack_id": str(project.get("model_stack_id") or "").strip(),
            "role": "alpha",
            "is_default": True,
        }
    ]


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
        fleet_snapshot_fn: Callable[[], dict[str, Any] | None] | None = None,
        pulse_status_fn: Callable[[], dict[str, Any] | None] | None = None,
        is_draining_fn: Callable[[], bool] | None = None,
        is_busy_fn: Callable[[str], bool] | None = None,
        den_alert_fn: Callable[[dict[str, Any]], Any] | None = None,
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
        self._fleet_snapshot_fn = fleet_snapshot_fn
        self._pulse_status_fn = pulse_status_fn
        self._is_draining_fn = is_draining_fn
        self._is_busy_fn = is_busy_fn
        self._den_alert_fn = den_alert_fn
        self._on_event = on_event

        self._lock = threading.RLock()
        self._project_locks: dict[str, threading.RLock] = {}
        self._stop_event = threading.Event()
        self._trigger_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_triggers: dict[str, str] = {}
        self._last_sweep_epoch: float | None = None
        self._project_state: dict[str, dict[str, Any]] = {}
        # wp-4y0.41: per-project epoch of the last #den no_live_lead_alpha alert.
        self._no_lead_alert_epoch: dict[str, float] = {}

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
            self._no_lead_alert_epoch.clear()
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

    def _load_fleet_snapshot(self) -> dict[str, Any]:
        """Best-effort fleet snapshot for the wp-4y0.41 Basalt soft-bypass.

        Only consulted when a soft quota breach is detected, so a healthy
        watcher never pays for it. ``{}`` (-> 0 free slots) when unavailable.
        """
        if self._fleet_snapshot_fn is not None:
            snap = self._fleet_snapshot_fn()
            return snap if isinstance(snap, dict) else {}
        if self._srv is not None and hasattr(self._srv, "_get_fleet_planner"):
            try:
                snap = self._srv._get_fleet_planner().get_snapshot()
                return snap if isinstance(snap, dict) else {}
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

    def _resolve_seat_thread_session(
        self,
        raw_tid: str,
        index: dict[str, dict[str, Any]],
        thread_projects: dict[str, str],
        project_id: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve one registered seat thread to its live runtime session.

        Follows shift rotations to the live leaf (bounded to prevent cycles)
        and applies the replyability gates: not archived, not an Antigravity
        read-only mirror, not in a dead seat status, and mapped to this
        project when mapped at all. ``id`` variants cover Codex/harness
        session ids via :func:`_build_session_id_index`. ``(None, None)``
        when the thread does not resolve to a live, replyable session.
        """
        target_tid = str(raw_tid or "").strip()
        if not target_tid:
            return None, None
        seen: set[str] = set()
        for _ in range(16):
            if target_tid in seen:
                return None, None
            seen.add(target_tid)
            cand = index.get(target_tid)
            if cand is None:
                return None, None
            rot = str(cand.get("rotated_to") or "").strip()
            if not rot:
                break
            target_tid = rot

        sess = index.get(target_tid)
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
        if mapped_pid and mapped_pid != str(project_id):
            return None, None
        return sess, sid

    def _resolve_live_lead_alpha(
        self,
        project: dict[str, Any],
        sessions: list[dict[str, Any]],
        thread_projects: dict[str, str],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """The project's default (lead-mirror) seat, resolved against the runtime.

        wp-bl9.3: kept for continuity — callers that only care about the
        project's lead mirror get the same answer as before, now authenticated
        against the extended session id index (Codex/harness ids included).
        """
        index = _build_session_id_index(sessions)
        seats = _enumerate_project_alpha_seats(project)
        default_seat = next((s for s in seats if s.get("is_default")), None)
        if default_seat is None:
            return None, None
        return self._resolve_seat_thread_session(
            str(default_seat.get("thread_id") or ""),
            index,
            thread_projects,
            str(project.get("id") or ""),
        )

    def _route_ready_beads_to_seat(
        self,
        idle_seats: list[tuple[dict[str, Any], dict[str, Any], str]],
        filtered_beads: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]]:
        """Choose which live idle Alpha seat the ready queue routes to.

        wp-bl9.3: deterministic affinity routing — every candidate seat is
        scored by its label/domain affinity hits across the whole ready
        queue; the highest score wins. Ties prefer the default seat, then
        registration order, so the pick never depends on iteration or
        scheduling order. With no affinity match anywhere the default seat
        takes the queue, and a legacy single-Alpha Pack registers exactly one
        default seat — its routing is the same seat the pre-wp-bl9.3 watcher
        woke. Returns ``(seat, session, thread_id, routing_meta)``.
        """
        best: tuple[tuple[int, bool, int], dict, dict, str, int, list[str]] | None = None
        for idx, (seat, sess, tid) in enumerate(idle_seats):
            tokens = _seat_affinity_tokens(seat)
            hits = 0
            matched: set[str] = set()
            if tokens:
                for bead in filtered_beads:
                    hit = tokens & _bead_label_tokens(bead)
                    if hit:
                        hits += len(hit)
                        matched |= hit
            key = (hits, bool(seat.get("is_default")), -idx)
            if best is None or key > best[0]:
                best = (key, seat, sess, tid, hits, sorted(matched))
        _key, seat, sess, tid, hits, matched = best
        if hits > 0:
            reason = "label_affinity"
        elif len(idle_seats) == 1:
            reason = "single_seat"
        else:
            reason = "default_fallback"
        routing = {
            "match_reason": reason,
            "alpha_handle": str(seat.get("handle") or ""),
            "domain": str(seat.get("domain") or ""),
            "pack_id": seat.get("pack_id"),
            "is_default": bool(seat.get("is_default")),
            "matched_labels": matched,
            "affinity_hits": hits,
            "candidate_count": len(idle_seats),
        }
        return seat, sess, tid, routing

    def _is_quota_unhealthy(
        self,
        project: dict[str, Any],
        spend_guard: dict[str, Any],
        fleet_snapshot: dict[str, Any] | None = None,
    ) -> tuple[bool, str | None, str | None, str | None]:
        """Evaluate the quota guardrail for ``project``.

        Returns ``(unhealthy, skip_reason, skip_detail, quota_advisory)``.

        Hard blocks (always ``unhealthy=True``): maintenance mode, the
        spend-guard exhaustion flags, a primary Pack marked ``quota_exhausted``
        or exhausted, and any peak at/above :data:`HARD_QUOTA_BLOCK_PCT`.

        Soft bypass (wp-4y0.41): when the *only* breach is a peak in
        ``[project failover threshold, HARD_QUOTA_BLOCK_PCT)`` — the primary
        stack is not exhausted — and ``$0 local-basalt`` has free slots, the
        wake is allowed and ``quota_advisory`` carries a delegate-to-Basalt note
        for the Auto-Wake prompt. With no free Basalt slots (including a
        watcher with no fleet snapshot wired) the classic ``quota_pressure``
        skip stands, so nothing is ever bypassed on a guess.
        """
        sg = spend_guard if isinstance(spend_guard, dict) else {}
        if sg.get("maintenance_mode"):
            return True, "maintenance_mode", "Maintenance mode is active", None
        if (
            sg.get("effective_low_spend")
            or sg.get("limit_reached")
            or sg.get("chain_exhausted")
            or sg.get("primary_exhausted")
        ):
            return True, "quota_pressure", "Spend guard / low-spend quota limit active", None

        pol = project.get("pack_policy") if isinstance(project.get("pack_policy"), dict) else {}
        try:
            proj_thresh = float(pol.get("failover_quota_pct") or 90.0)
        except (TypeError, ValueError):
            proj_thresh = 90.0
        try:
            sg_thresh = float(sg.get("failover_threshold_pct") or 95.0)
        except (TypeError, ValueError):
            sg_thresh = 95.0

        # Peaks that only breach the soft threshold are collected here; a hard
        # breach (>= HARD_QUOTA_BLOCK_PCT) or any exhaustion still blocks now.
        soft_peak: float | None = None
        soft_detail = ""

        primary = _select_primary_pack(project)
        if primary is not None:
            if str(primary.get("state") or "").strip().lower() == "quota_exhausted":
                return True, "quota_pressure", "Primary Pack is marked quota_exhausted", None
            p_quota = primary.get("quota") if isinstance(primary.get("quota"), dict) else {}
            if p_quota.get("exhausted"):
                return True, "quota_pressure", "Primary Pack quota exhausted", None
            p_peak = _coerce_peak_pct(p_quota.get("peak_pct"))
            if p_peak is not None:
                if p_peak >= HARD_QUOTA_BLOCK_PCT:
                    return (
                        True,
                        "quota_pressure",
                        "Primary Pack quota %.0f%% >= hard block %.0f%%" % (p_peak, HARD_QUOTA_BLOCK_PCT),
                        None,
                    )
                if p_peak >= proj_thresh:
                    soft_peak = p_peak
                    soft_detail = "Primary Pack quota %.0f%% >= threshold %.0f%%" % (p_peak, proj_thresh)
            # Also check matching pack entry in spend_guard priority_chain.
            p_stack = str(primary.get("model_stack_id") or project.get("model_stack_id") or "").strip()
            for entry in sg.get("priority_chain") or []:
                if not isinstance(entry, dict):
                    continue
                if p_stack and str(entry.get("pack_id") or "").strip() == p_stack:
                    if entry.get("exhausted"):
                        return True, "quota_pressure", "Model stack '%s' quota exhausted" % p_stack, None
                    e_peak = _coerce_peak_pct(entry.get("peak_pct"))
                    if e_peak is not None and e_peak >= min(proj_thresh, sg_thresh):
                        if e_peak >= HARD_QUOTA_BLOCK_PCT:
                            return (
                                True,
                                "quota_pressure",
                                "Model stack '%s' peak %.0f%% >= hard block %.0f%%"
                                % (p_stack, e_peak, HARD_QUOTA_BLOCK_PCT),
                                None,
                            )
                        if soft_peak is None:
                            soft_peak = e_peak
                            soft_detail = "Model stack '%s' peak %.0f%% >= threshold" % (p_stack, e_peak)

        sg_peak = _coerce_peak_pct(sg.get("peak_pct"))
        if sg_peak is not None:
            if sg_peak >= HARD_QUOTA_BLOCK_PCT:
                return (
                    True,
                    "quota_pressure",
                    "Active pack peak %.0f%% >= hard block %.0f%%" % (sg_peak, HARD_QUOTA_BLOCK_PCT),
                    None,
                )
            if sg_peak >= sg_thresh and soft_peak is None:
                soft_peak = sg_peak
                soft_detail = "Active pack peak %.0f%% >= failover threshold %.0f%%" % (sg_peak, sg_thresh)

        if soft_peak is not None:
            snap = fleet_snapshot if isinstance(fleet_snapshot, dict) else self._load_fleet_snapshot()
            free_slots = self._basalt_free_slots(snap)
            if free_slots > 0:
                advisory = self._format_quota_advisory(soft_peak, free_slots, snap)
                return False, None, None, advisory
            return True, "quota_pressure", "%s (no $0 local-basalt slots free)" % soft_detail, None

        return False, None, None, None

    def _basalt_free_slots(self, fleet_snapshot: dict[str, Any] | None) -> int:
        """Count free ``$0 local-basalt`` slots in a fleet snapshot.

        Reads the canonical ``basalt_slots_available`` key (top level or the
        ``workers`` section), then ``basalt_builders_available`` +
        ``basalt_reviewers_available``, then ``local_engine.local_slots_available``.
        Anything missing or invalid counts as ``0`` free slots so a watcher
        without a fleet snapshot never bypasses quota pressure on a guess.
        """
        snap = fleet_snapshot if isinstance(fleet_snapshot, dict) else {}
        workers = snap.get("workers") if isinstance(snap.get("workers"), dict) else {}
        local_engine = snap.get("local_engine") if isinstance(snap.get("local_engine"), dict) else {}

        # Never claim free Basalt slots when Basalt is explicitly offline (wp-4y0.41 SF-1).
        if workers.get("basalt_online") is False or snap.get("basalt_online") is False:
            return 0

        for container in (snap, workers):
            val = _coerce_slot_count(container.get("basalt_slots_available"))
            if val is not None:
                return val
        builders = _coerce_slot_count(workers.get("basalt_builders_available"))
        reviewers = _coerce_slot_count(workers.get("basalt_reviewers_available"))
        if builders is not None and reviewers is not None:
            return builders + reviewers
        val = _coerce_slot_count(local_engine.get("local_slots_available"))
        if val is not None:
            return val
        return 0

    def _format_quota_advisory(
        self, peak_pct: float, free_slots: int, fleet_snapshot: dict[str, Any] | None
    ) -> str:
        """Human note appended to the Auto-Wake prompt when Basalt absorbs the wake."""
        snap = fleet_snapshot if isinstance(fleet_snapshot, dict) else {}
        workers = snap.get("workers") if isinstance(snap.get("workers"), dict) else {}
        cap = _coerce_slot_count(workers.get("basalt_slot_cap"))
        if cap:
            slot_label = "%d/%d slots free" % (free_slots, cap)
        else:
            slot_label = "%d slot%s free" % (free_slots, "" if free_slots == 1 else "s")
        return (
            "Primary stack at %.0f%% — delegate all builds/reviews to $0 local-basalt Pups (%s) "
            "to protect cloud quota." % (peak_pct, slot_label)
        )

    def _maybe_emit_no_lead_alert(self, pid: str, proj: dict[str, Any]) -> None:
        """Rate-limited best-effort ``#den`` inbox alert for a seatless project.

        Fires at most once per :data:`NO_LEAD_ALERT_COOLDOWN_SEC` per project
        (tracked in memory on the watcher). Never raises and never blocks the
        wake path: delivery failures are swallowed so a broken bridge can
        never stall the Ready-Queue watcher.

        CEO brg_00663fd37f: the caller only reaches this when the project
        actually has matching ready Beads — a project without a ``.beads``
        store, or with an empty ready queue, never alerts Den Lead.
        """
        now = float(self._clock())
        with self._lock:
            last = self._no_lead_alert_epoch.get(pid)
            if last is not None and (now - float(last)) < NO_LEAD_ALERT_COOLDOWN_SEC:
                return
            self._no_lead_alert_epoch[pid] = now
        slug = str(proj.get("slug") or pid)
        name = str(proj.get("name") or slug)
        payload = {
            "project_id": pid,
            "slug": slug,
            "reason": "no_live_lead_alpha",
            "subject": "Ready Queue: #%s has no live Lead Alpha seat" % slug,
            "body": (
                "Project '%s' (#%s) opted into auto_drain_ready but no live, replyable "
                "Lead Alpha seat was found, so ready Beads are not being drained. Den "
                "Lead: boot or re-point the project's Lead Alpha seat." % (name, slug)
            ),
            "alerted_at_epoch": now,
            "cooldown_sec": NO_LEAD_ALERT_COOLDOWN_SEC,
        }
        try:
            if self._den_alert_fn is not None:
                self._den_alert_fn(payload)
            else:
                self._default_den_alert(payload)
        except Exception:
            pass

    def _default_den_alert(self, payload: dict[str, Any]) -> None:
        """Best-effort ``#den`` inbox alert via ``bridge.create_bridge_message``; never raises.

        Requires a live ``srv`` handle so unwired unit tests never touch live Den state.
        """
        if self._srv is None:
            return
        bridge_mod = getattr(self._srv, "_bridge", None)
        if bridge_mod is None:
            try:
                import bridge as bridge_mod  # type: ignore
            except Exception:
                return
        build_den = getattr(bridge_mod, "build_den_virtual_project", None)
        create_msg = getattr(bridge_mod, "create_bridge_message", None)
        if not (callable(build_den) and callable(create_msg)):
            return
        try:
            den_target = build_den()
            msg_payload = {
                "kind": "fyi",
                "priority": "high",
                "subject": str(payload.get("subject") or "Project stuck without live Lead Alpha")[:120],
                "body": str(payload.get("body") or payload.get("reason") or "no_live_lead_alpha")[:4000],
                "refs": [
                    r
                    for r in (
                        str(payload.get("project_id") or "").strip(),
                        str(payload.get("reason") or "").strip(),
                    )
                    if r
                ],
            }
            create_msg(
                den_target,
                msg_payload,
                mode="inbox",
                from_project_id=str(payload.get("project_id") or ""),
                from_project_name=str(payload.get("project_name") or payload.get("slug") or ""),
                from_alpha_handle="ready_queue_watcher",
            )
        except Exception:
            pass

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
        fleet_snapshot: dict[str, Any] | None = None,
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
                fleet_snapshot=fleet_snapshot,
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
        fleet_snapshot: dict[str, Any] | None = None,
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

        # Guardrail 3: live, replyable Alpha seat(s) exist. wp-bl9.3 routes
        # the ready queue across the project's registered domain seats
        # instead of hard-wiring the single lead mirror.
        sess_list = sessions if sessions is not None else self._load_sessions()
        seat_index = _build_session_id_index(sess_list)
        live_seats: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        for seat in _enumerate_project_alpha_seats(proj):
            seat_sess, seat_tid = self._resolve_seat_thread_session(
                str(seat.get("thread_id") or ""), seat_index, thread_projects, pid
            )
            if seat_sess is not None and seat_tid:
                live_seats.append((seat, seat_sess, seat_tid))
        if not live_seats:
            # CEO brg_00663fd37f: a seatless project only pings Den Lead when
            # there is actually work to route. No .beads store, or zero
            # matching ready Beads, means nothing is stalled — stay silent.
            cwd = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
            if cwd and not (pathlib.Path(cwd).expanduser() / ".beads").exists():
                return _skip("no_beads_store", "Project workspace has no .beads store", clear_sig=True)
            seatless_beads = self._query_ready_beads(proj)
            if not isinstance(seatless_beads, dict) or not seatless_beads.get("ok"):
                err_msg = str((seatless_beads or {}).get("error") or "bd ready query failed")
                rec = self._record_state(
                    pid,
                    proj,
                    now_epoch=now,
                    outcome="error",
                    skip_reason="beads_query_error",
                    skip_detail=err_msg[:200],
                    cooldown_sec=cooldown,
                )
                return {
                    "woke": False,
                    "outcome": "error",
                    "skip_reason": "beads_query_error",
                    "status": rec,
                }
            if seatless_beads.get("beads_initialized") is False:
                return _skip("no_beads_store", "Beads store is not initialized", clear_sig=True)
            seatless_filtered = filter_ready_beads(
                seatless_beads.get("beads") or [], min_priority=min_prio
            )
            if not seatless_filtered:
                return _skip("queue_empty", "No matching ready Beads", ready_count=0, clear_sig=True)
            # wp-4y0.41: ready work exists but no seat can take it — alert
            # Den Lead (rate-limited, best-effort).
            self._maybe_emit_no_lead_alert(pid, proj)
            return _skip(
                "no_live_lead_alpha",
                "No live, replyable Lead Alpha seat found",
                ready_count=len(seatless_filtered),
            )
        idle_seats = [
            (seat, seat_sess, seat_tid)
            for (seat, seat_sess, seat_tid) in live_seats
            if str(seat_sess.get("status") or "").strip().lower() != "running"
            and not self._check_is_busy(seat_tid)
        ]
        if not idle_seats:
            return _skip("lead_alpha_busy", "Every live Alpha seat is currently running")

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
        unhealthy, q_reason, q_detail, quota_advisory = self._is_quota_unhealthy(
            proj, sg, fleet_snapshot
        )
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

        # All guardrails green: route the ready queue across the live idle
        # seats and wake the chosen Alpha seat ONLY (never spawn Betas/Pups).
        _routed_seat, _routed_sess, lead_tid, routing = self._route_ready_beads_to_seat(
            idle_seats, filtered
        )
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
            quota_advisory=quota_advisory,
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
            "alpha_routing": routing,
            "quota_advisory": quota_advisory,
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
                "alpha_routing": routing,
                "ready_count": len(filtered),
                "signature": list(sig),
                "trigger": trigger,
                "woke_at": rec["last_wake_at"],
                "quota_advisory": quota_advisory,
            },
        )
        return {
            "woke": True,
            "outcome": "woke",
            "skip_reason": None,
            "lead_thread_id": lead_tid,
            "alpha_routing": routing,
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
