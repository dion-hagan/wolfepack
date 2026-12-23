"""wp-bl9.4: server-side Pack failover sweep, reactive usage-limit hook & #ops-pulse.

wp-bl9.5 adds the bidirectional half: every sweep tick and every enrich auto-eval
also runs :func:`projects.maybe_auto_failback_project` for opted-in projects, so a
recovered higher-priority Pack fails *back* to primary even when no exhaustion
marker exists anywhere and no browser is polling.

Extracted from ``server.py`` so the Monolith Freeze budget stays intact; the
server keeps only thin delegations (an import plus one-line hooks).

Three responsibilities:

1. **Non-primary platform exhaustion sweep** (:func:`schedule_non_primary_platform_sweep`
   / :func:`sweep_non_primary_exhausted_projects`). When a platform in
   ``spend_guard.exhausted_platforms`` matches the active primary Pack's platform
   of a project, that project fails over to its standby Pack — *independent* of
   the global ``active_profile_id`` and the proactive-failover threshold (a
   codex-exhausted project must fail over while the global profile is neon at
   93.5% < 95%). Every ``mode == "failover"`` + ``auto_failover`` project gets
   the full engine tick (recovery → failover → wp-bl9.5 priority failback) on
   every sweep — the primary's own live quota decides whether a failover
   triggers, and a quiet project whose higher-priority Pack recovered still
   fails back. Projects whose policy forbids automatic failover still get the
   quota-recovery sweep (:func:`projects.recover_exhausted_packs`) so drained
   non-primary Packs return to standby once their quota heals. The sweep is
   debounced so spend-guard polls never storm.

2. **Reactive usage-limit failover hook** (:func:`schedule_reactive_usage_limit_failover`
   / :func:`handle_harness_usage_limit_failure`). Harness turns that die on a
   provider usage-limit / 5h-cap error trigger a debounced per-project
   evaluation: invalidate quota caches, refresh quotas, run
   :func:`projects.maybe_auto_failover_project`, discover the interrupted child
   threads on the drained Pack, notify the promoted Pack's Lead Alpha, and log a
   0-token ``#ops-pulse`` event. ``human_only`` and ``require_pack_lead`` are
   preserved by the engine; single-pack projects are never mutated.

3. **Shared notification & #ops-pulse emitters** (:func:`notify_project_failover`,
   :func:`find_interrupted_pack_threads`, :func:`format_failover_handoff_note`,
   :func:`post_failover_ops_pulse_event`) so the reactive hook, the non-primary
   sweep and the ``_enrich_projects_with_quotas_uncached`` auto-eval path all
   emit a consistent Lead Alpha notification plus a 0-token ops-pulse event.

Design invariants:

- Every server interaction goes through the injected ``srv`` module parameter;
  this module imports only stdlib + ``projects`` + ``channels`` +
  ``prompt_reminders`` (no cycle).
- Every public entry point fails safe: a broken hook must never take the
  spend-guard poll or a harness turn down with it.
- ``#ops-pulse`` messages use ``kind="pulse_event"`` (the established ops-pulse
  convention); the semantic event type rides in ``meta["event"]`` because
  ``channels.VALID_MESSAGE_KINDS`` rejects unknown kinds.
"""

from __future__ import annotations

import re
import threading
import time

import channels as _channels
import projects as _projects
import prompt_reminders as _prompt_reminders  # wp-4y0.46: shared init reminder

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: ``channels.SYSTEM_CHANNELS[0]`` — the 0-token ops pulse channel.
OPS_PULSE_CHANNEL = "ch_sys_ops_pulse"

#: Per-project debounce for reactive usage-limit failover.
_REACTIVE_DEBOUNCE_SECONDS = 30.0

#: Minimum gap between non-primary platform sweeps (poll-storm guard).
_SWEEP_MIN_INTERVAL_S = 20.0

#: How many interrupted threads to name in a handoff note / pulse event.
_MAX_INTERRUPTED_LISTED = 8

_WINDOW_LABELS = {
    "five_hour": "5h cap",
    "seven_day": "7d cap",
    "spend_guard": "spend guard",
    "manual": "manual",
}

_ACTIVE_THREAD_STATUSES = frozenset(
    {"running", "busy", "working", "thinking", "active", "in_progress", "streaming", "waiting", "queued"}
)
_ERROR_THREAD_STATUSES = frozenset({"error", "failed"})

_EXHAUSTED_PACK_STATES = ("quota_exhausted", "draining")

# Provider usage-limit / rate-cap error signatures (case-insensitive). Kept
# narrow on purpose: a generic transport failure ("timeout", "500") must NOT
# trigger a failover, or a flaky link would drain healthy Packs.
_USAGE_LIMIT_PATTERNS = (
    r"usage limit",
    r"5[\s-]?hour limit",
    r"5h limit",
    r"weekly limit",
    r"rate limit reached",
    r"hit your (?:daily|weekly|5-hour|5h|usage)?\s*limit",
    r"you(?:'|’|’)ve reached your usage limit",
    r"quota exceeded",
    r"quota exhausted",
    r"resource_exhausted",
    r"429.{0,120}quota",
    r"limit reached.{0,120}try again",
)
_USAGE_LIMIT_RE = re.compile("|".join("(?:%s)" % p for p in _USAGE_LIMIT_PATTERNS), re.IGNORECASE)

_REACTIVE_LOCK = threading.Lock()
_reactive_state: dict = {"last_by_project": {}}
_SWEEP_LOCK = threading.Lock()
_sweep_state: dict = {"last_run": 0.0, "in_flight": False}


def reset_debounce_state() -> None:
    """Clear per-project debounce and sweep timing (test helper)."""
    with _REACTIVE_LOCK:
        _reactive_state["last_by_project"].clear()
    with _SWEEP_LOCK:
        _sweep_state["last_run"] = 0.0
        _sweep_state["in_flight"] = False


def _spawn_daemon(target, args=(), kwargs=None):
    """Start ``target`` on a daemon thread. Patchable in tests for determinism."""
    thread = threading.Thread(target=target, args=args, kwargs=kwargs or {}, daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# 3. Shared detection, formatting & #ops-pulse emitters
# ---------------------------------------------------------------------------


def is_usage_limit_error_text(text) -> bool:
    """True when ``text`` looks like a provider usage-limit / rate-cap error."""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_USAGE_LIMIT_RE.search(text))


def _sessions_snapshot(srv):
    """Best-effort readonly session list from the injected server module."""
    if srv is None:
        return []
    fn = getattr(srv, "_list_sessions_readonly", None) or getattr(srv, "_list_sessions", None)
    if not callable(fn):
        return []
    try:
        snap = fn()
        return snap if isinstance(snap, list) else []
    except Exception:
        return []


def find_interrupted_pack_threads(
    project_id,
    from_pack_id,
    *,
    sessions=None,
    proj=None,
    srv=None,
    max_listed=_MAX_INTERRUPTED_LISTED,
) -> list:
    """Running/erroring child threads of ``project_id`` that sit on Pack ``from_pack_id``.

    Attribution mirrors ``js/pack-alpha-roster.js``: the project's
    ``thread_packs`` map, else the session's ``pack_id``, else the from-Pack's
    recorded ``thread_ids``; an unattributed session that declares the project
    itself still counts (roster semantics). Archived and rotated-away sessions
    are excluded. Never raises.
    """
    pid = str(project_id or "").strip()
    fpid = str(from_pack_id or "").strip()
    if not pid or not fpid:
        return []
    if sessions is None:
        sessions = _sessions_snapshot(srv)
    proj = proj if isinstance(proj, dict) else {}
    tp_map = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}
    from_pack = None
    for p in proj.get("packs") or []:
        if isinstance(p, dict) and str(p.get("id") or "") == fpid:
            from_pack = p
            break
    pack_thread_ids = {str(t) for t in (from_pack.get("thread_ids") or []) if t} if from_pack else set()
    out: list = []
    seen = set()
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        tid = str(s.get("id") or "").strip()
        if not tid or tid in seen:
            continue
        if s.get("archived") or str(s.get("rotated_to") or "").strip():
            continue
        status = str(s.get("status") or "").strip().lower()
        if status not in _ACTIVE_THREAD_STATUSES and status not in _ERROR_THREAD_STATUSES:
            continue
        attributed = str(tp_map.get(tid) or s.get("pack_id") or "").strip()
        if attributed:
            if attributed != fpid:
                continue
        elif tid not in pack_thread_ids and str(s.get("project_id") or "").strip() != pid:
            continue
        seen.add(tid)
        out.append(
            {
                "id": tid,
                "title": str(s.get("title") or s.get("name") or "").strip(),
                "status": status or "unknown",
                "tier": str(s.get("tier") or s.get("role") or "").strip(),
            }
        )
        if len(out) >= max_listed:
            break
    return out


def format_failover_handoff_note(proj, evt, interrupted_threads=None) -> str:
    """Lead Alpha wake-up message for a Pack failover.

    First line stays byte-compatible with the historical
    ``"[Pack Failover] Project <name> failed over to pack <slug>. Reason: <reason>"``
    so existing wake-up consumers keep parsing it; when child threads were
    interrupted on the drained Pack, they are appended for the Lead to resume
    on the new stack. The shared wp-4y0.46 session-init reminder (source-index
    first + init rules) is appended last, marker-idempotently.
    """
    proj = proj if isinstance(proj, dict) else {}
    evt = evt if isinstance(evt, dict) else {}
    to_label = evt.get("to_pack_slug") or evt.get("to_pack_id") or ""
    msg = "[Pack Failover] Project %s failed over to pack %s. Reason: %s" % (
        proj.get("name") or proj.get("id") or "",
        to_label,
        evt.get("reason") or "failover",
    )
    threads = [
        t for t in (interrupted_threads or []) if isinstance(t, dict) and str(t.get("id") or "").strip()
    ]
    if not threads:
        return _prompt_reminders.with_session_init_reminder(msg)
    from_id = str(evt.get("from_pack_id") or "").strip()
    from_label = from_id or "the drained pack"
    for p in proj.get("packs") or []:
        if isinstance(p, dict) and str(p.get("id") or "") == from_id:
            from_label = p.get("slug") or p.get("name") or from_label
            break
    msg += "\nInterrupted child threads on drained pack '%s' (resume them on the new stack):" % from_label
    for t in threads[:_MAX_INTERRUPTED_LISTED]:
        meta = " / ".join(x for x in (t.get("status"), str(t.get("title") or "").strip()) if x)
        msg += "\n- %s%s" % (str(t.get("id")).strip(), " (%s)" % meta if meta else "")
    extra = len(threads) - _MAX_INTERRUPTED_LISTED
    if extra > 0:
        msg += "\n- +%d more" % extra
    return _prompt_reminders.with_session_init_reminder(msg)


def _window_label(evt) -> str:
    return _WINDOW_LABELS.get(str((evt or {}).get("exhausted_window") or ""), "")


def post_failover_ops_pulse_event(
    proj,
    evt,
    *,
    interrupted_threads=None,
    source="",
    trigger_thread_id="",
    projects_dir=None,
) -> dict | None:
    """Log a 0-token ``#ops-pulse`` event for a completed Pack failover. Never raises."""
    try:
        proj = proj if isinstance(proj, dict) else {}
        evt = evt if isinstance(evt, dict) else {}
        pid = str(proj.get("id") or evt.get("project_id") or "").strip()
        if not pid:
            return None
        from_id = str(evt.get("from_pack_id") or "").strip() or "?"
        to_label = str(evt.get("to_pack_slug") or evt.get("to_pack_id") or "?").strip()
        parts = ["Pack failover: %s -> %s" % (from_id, to_label)]
        window = _window_label(evt)
        if window:
            parts.append("exhausted window: %s" % window)
        resets = str(evt.get("exhausted_resets_at") or "").strip()
        if resets:
            parts.append("resets at %s" % resets)
        if evt.get("emergency_standby"):
            parts.append("emergency standby promotion (no Pack below threshold)")
        reason = str(evt.get("reason") or "").strip()
        if reason:
            parts.append("reason: %s" % reason)
        threads = [
            t for t in (interrupted_threads or []) if isinstance(t, dict) and str(t.get("id") or "").strip()
        ]
        if threads:
            ids = ", ".join(str(t.get("id")) for t in threads[:_MAX_INTERRUPTED_LISTED])
            parts.append("interrupted child threads to resume (%d): %s" % (len(threads), ids))
        dedup = "pack_failover:%s:%s:%s" % (pid, evt.get("id") or "na", from_id)
        return _channels.append_system_event(
            pid,
            OPS_PULSE_CHANNEL,
            kind="pulse_event",
            body=" | ".join(parts),
            refs=["pack:%s" % to_label],
            meta={
                "event": "pack_failover",
                "source": source or "server",
                "trigger_thread_id": trigger_thread_id or "",
                "from_pack_id": from_id,
                "to_pack_id": str(evt.get("to_pack_id") or ""),
            },
            dedup_key=dedup,
            projects_dir=projects_dir,
        )
    except Exception:
        return None


def post_failover_blocked_pulse_event(
    proj,
    eval_res,
    *,
    source="",
    trigger_thread_id="",
    reason_text="",
    projects_dir=None,
) -> dict | None:
    """Log a 0-token ``#ops-pulse`` event when a usage-limit hit could NOT fail over.

    The operator still sees the live hit (with the engine's skip reason) even
    when the policy refuses automatic failover. ``dedup_key`` collapses repeats
    of the same skip reason for one project. Never raises.
    """
    try:
        proj = proj if isinstance(proj, dict) else {}
        eval_res = eval_res if isinstance(eval_res, dict) else {}
        pid = str(proj.get("id") or eval_res.get("project_id") or "").strip()
        if not pid:
            return None
        skip = str(eval_res.get("auto_failover_skip_reason") or "").strip() or "no_failover"
        body = "Pack failover blocked: %s" % (reason_text or skip)
        window = _window_label(eval_res)
        if window:
            body += " (%s)" % window
        dedup = "pack_failover_blocked:%s:%s" % (pid, skip)
        return _channels.append_system_event(
            pid,
            OPS_PULSE_CHANNEL,
            kind="pulse_event",
            body=body,
            meta={
                "event": "pack_failover_blocked",
                "source": source or "server",
                "trigger_thread_id": trigger_thread_id or "",
                "skip_reason": skip,
            },
            dedup_key=dedup,
            projects_dir=projects_dir,
        )
    except Exception:
        return None


def notify_project_failover(
    proj,
    evt,
    *,
    srv,
    sessions=None,
    source="",
    trigger_thread_id="",
    interrupted_threads=None,
    projects_dir=None,
) -> dict:
    """Wake the promoted Pack's Lead Alpha and log the 0-token ops-pulse event.

    Shared by the reactive hook, the non-primary sweep and the enrich auto-eval
    path. ``interrupted_threads`` is discovered here when not supplied.
    """
    proj = proj if isinstance(proj, dict) else {}
    evt = evt if isinstance(evt, dict) else {}
    pid = str(proj.get("id") or evt.get("project_id") or "")
    if interrupted_threads is None:
        interrupted_threads = find_interrupted_pack_threads(
            pid,
            evt.get("from_pack_id"),
            sessions=sessions,
            proj=proj,
            srv=srv,
        )
    # wp-4y0.42 phase 2: failover orphans the interrupted harness threads —
    # retire their lingering trees (conservative proof; in-flight runs stay).
    try:
        import agy_lifecycle as _agy_lifecycle
        for _ith in interrupted_threads or ():
            # Real hook shape: dicts from find_interrupted_pack_threads
            # ({"id": "harness:<run_id>", ...}); bare string ids also accepted.
            if isinstance(_ith, dict):
                _sid = str(_ith.get("id") or "").strip()
            else:
                _sid = str(_ith or "").strip()
            if _sid.startswith("harness:"):
                _agy_lifecycle.retire_prior_run_tree(_sid, context="failover", srv=srv)
    except Exception:
        pass
    wake_status = ""
    try:
        _notified, wake_status = srv._wake_failover_lead_alpha(
            proj, evt, wake_if_offline=True, interrupted_threads=interrupted_threads
        )
    except TypeError:
        # Defensive: an older signature without the interrupted_threads kwarg.
        try:
            _notified, wake_status = srv._wake_failover_lead_alpha(proj, evt, wake_if_offline=True)
        except Exception:
            wake_status = "wake_failed"
    except Exception:
        wake_status = "wake_failed"
    post_failover_ops_pulse_event(
        proj,
        evt,
        interrupted_threads=interrupted_threads,
        source=source,
        trigger_thread_id=trigger_thread_id,
        projects_dir=projects_dir,
    )
    return {"interrupted": interrupted_threads, "wake_status": wake_status}


def apply_project_auto_eval(
    cur_state,
    *,
    srv,
    pack_quotas,
    spend_guard,
    profiles_by_id,
    sessions=None,
    source="projects_auto_eval",
    projects_dir=None,
) -> dict:
    """Engine step for ``_enrich_projects_with_quotas_uncached`` (wp-bl9.4).

    Runs the quota-recovery sweep for every multi-Pack project whose non-primary
    Packs are drained (even without ``auto_failover``), and the full auto-eval
    for opted-in projects. Opted-in projects with no failover trigger also run
    the wp-bl9.5 priority failback: a recovered higher-priority standby Pack
    fails back to primary even when nothing is exhausted. Returns the
    (possibly updated) state; never raises.
    """
    state = cur_state if isinstance(cur_state, dict) else {}
    projects = [p for p in (state.get("projects") or []) if isinstance(p, dict) and p.get("id")]
    if not projects:
        return cur_state
    sess_list = sessions if isinstance(sessions, list) else _sessions_snapshot(srv)
    for proj in projects:
        pid = str(proj.get("id"))
        policy = proj.get("pack_policy") if isinstance(proj.get("pack_policy"), dict) else {}
        state_updated = False
        evt = None
        notify_source = source
        try:
            if policy.get("auto_failover"):
                evt, _eval, updated_proj, next_state = _projects.maybe_auto_failover_project(
                    pid,
                    pack_quotas=pack_quotas,
                    spend_guard=spend_guard,
                    profiles_by_id=profiles_by_id,
                    projects_dir=projects_dir,
                )
                if next_state is not None:
                    state = next_state
                    state_updated = True
                if evt is None:
                    # wp-bl9.5: no trigger this tick — check whether a recovered
                    # higher-priority standby Pack should fail *back* to primary.
                    fb_evt, _fb_eval, fb_proj, fb_next = _projects.maybe_auto_failback_project(
                        pid,
                        pack_quotas=pack_quotas,
                        spend_guard=spend_guard,
                        profiles_by_id=profiles_by_id,
                        projects_dir=projects_dir,
                        sessions=sess_list,
                    )
                    if fb_next is not None:
                        state = fb_next
                        state_updated = True
                    if fb_evt is not None:
                        evt = fb_evt
                        updated_proj = fb_proj
                        notify_source = "priority_failback"
            elif project_has_exhausted_non_primary(proj):
                evs, updated_proj, next_state = _projects.recover_exhausted_packs(
                    pid,
                    pack_quotas=pack_quotas,
                    spend_guard=spend_guard,
                    profiles_by_id=profiles_by_id,
                    projects_dir=projects_dir,
                )
                if evs and next_state is not None:
                    state = next_state
                    state_updated = True
            if evt is not None:
                notify_project_failover(
                    updated_proj,
                    evt,
                    srv=srv,
                    sessions=sess_list,
                    source=notify_source,
                    projects_dir=projects_dir,
                )
            elif state_updated:
                # Recovery alone does not wake anyone; the pack-events log and
                # the banner surface it.
                pass
        except Exception:
            continue
    return state


def project_has_exhausted_non_primary(proj) -> bool:
    """True when a multi-Pack project has a non-primary Pack drained/exhausted."""
    proj = proj if isinstance(proj, dict) else {}
    packs = [p for p in (proj.get("packs") or []) if isinstance(p, dict) and p.get("id")]
    if len(packs) < 2:
        return False
    primary = _projects.get_primary_pack(proj) or {}
    primary_id = str(primary.get("id") or "")
    return any(
        str(p.get("id")) != primary_id
        and str(p.get("state") or "").strip().lower() in _EXHAUSTED_PACK_STATES
        for p in packs
    )


# ---------------------------------------------------------------------------
# 1. Non-primary platform exhaustion sweep
# ---------------------------------------------------------------------------


def sweep_non_primary_exhausted_projects(
    srv,
    *,
    spend_guard=None,
    now=None,
    force=False,
    sessions=None,
    projects_dir=None,
) -> dict:
    """One pass of the per-project sweep. Never raises; returns a small report.

    wp-bl9.5: every opted-in project (``mode == "failover"`` + ``auto_failover``)
    now gets the full engine tick on every sweep — recovery, failover when the
    primary trips, and priority failback when a higher-priority standby has
    recovered. The primary's own live quota decides; no platform-exhaustion
    gate. The sweep fires from spend-guard polls, so quiet projects are checked
    even when nothing is exhausted anywhere.
    """
    result = {"ok": True, "projects": 0, "failovers": [], "recovered": [], "failbacks": []}
    try:
        st = _projects.load_projects_state(projects_dir=projects_dir) or {}
    except Exception:
        st = {}
    projects = [p for p in (st.get("projects") or []) if isinstance(p, dict) and p.get("id")]
    result["projects"] = len(projects)
    if not projects:
        return result
    try:
        pack_quotas, sg, profiles_by_id = srv._build_pack_quota_context(spend_guard=spend_guard)
    except Exception:
        pack_quotas, sg, profiles_by_id = {}, {}, {}
    if not isinstance(sg, dict) or not sg:
        sg = spend_guard if isinstance(spend_guard, dict) else {}
    sess_list = sessions if isinstance(sessions, list) else _sessions_snapshot(srv)
    for proj in projects:
        pid = str(proj.get("id"))
        policy = proj.get("pack_policy") if isinstance(proj.get("pack_policy"), dict) else {}
        mode = str(policy.get("mode") or "").strip().lower()
        try:
            if mode == "failover" and policy.get("auto_failover"):
                evt, eval_res, updated_proj, _next = _projects.maybe_auto_failover_project(
                    pid,
                    pack_quotas=pack_quotas,
                    spend_guard=sg,
                    profiles_by_id=profiles_by_id,
                    now=now,
                    projects_dir=projects_dir,
                )
                result["recovered"].extend(eval_res.get("recovered_packs") or [])
                if evt is not None:
                    result["failovers"].append({"project_id": pid, "event_id": evt.get("id")})
                    notify_project_failover(
                        updated_proj,
                        evt,
                        srv=srv,
                        sessions=sess_list,
                        source="non_primary_platform_sweep",
                        projects_dir=projects_dir,
                    )
                else:
                    # wp-bl9.5: no trigger — a recovered higher-priority standby
                    # Pack still fails back to primary.
                    fb_evt, _fb_eval, fb_proj, _fb_next = _projects.maybe_auto_failback_project(
                        pid,
                        pack_quotas=pack_quotas,
                        spend_guard=sg,
                        profiles_by_id=profiles_by_id,
                        now=now,
                        projects_dir=projects_dir,
                        sessions=sess_list,
                    )
                    if fb_evt is not None:
                        result["failbacks"].append({"project_id": pid, "event_id": fb_evt.get("id")})
                        notify_project_failover(
                            fb_proj,
                            fb_evt,
                            srv=srv,
                            sessions=sess_list,
                            source="priority_failback_sweep",
                            projects_dir=projects_dir,
                        )
            elif project_has_exhausted_non_primary(proj):
                evs, _updated, _next2 = _projects.recover_exhausted_packs(
                    pid,
                    pack_quotas=pack_quotas,
                    spend_guard=sg,
                    profiles_by_id=profiles_by_id,
                    now=now,
                    projects_dir=projects_dir,
                )
                result["recovered"].extend([str(e.get("pack_id") or "") for e in evs if isinstance(e, dict)])
        except Exception:
            continue
    return result


def _sweep_runner(*, srv, spend_guard, force, projects_dir):
    try:
        sweep_non_primary_exhausted_projects(
            srv, spend_guard=spend_guard, force=force, projects_dir=projects_dir
        )
    except Exception:
        pass
    finally:
        with _SWEEP_LOCK:
            _sweep_state["in_flight"] = False


def schedule_non_primary_platform_sweep(*, srv, spend_guard_partial=None, force=False, projects_dir=None) -> bool:
    """Debounced scheduler invoked from the live-mode spend-guard poll.

    Fires when any platform is exhausted OR any platform reports live quota
    (a live reading can newly cross the exhaustion line). Returns True when a
    sweep was scheduled. Never raises.
    """
    try:
        sg = spend_guard_partial if isinstance(spend_guard_partial, dict) else {}
        exhausted = [x for x in (sg.get("exhausted_platforms") or []) if str(x or "").strip()]
        any_live = any(
            bool(e.get("quota_live"))
            for e in (sg.get("priority_chain") or [])
            if isinstance(e, dict)
        )
        if not force and not exhausted and not any_live:
            return False
        with _SWEEP_LOCK:
            now_ts = time.time()
            if not force and (now_ts - _sweep_state["last_run"]) < _SWEEP_MIN_INTERVAL_S:
                return False
            if _sweep_state["in_flight"]:
                return False
            _sweep_state["in_flight"] = True
            _sweep_state["last_run"] = now_ts
        _spawn_daemon(
            _sweep_runner,
            kwargs={"srv": srv, "spend_guard": sg, "force": force, "projects_dir": projects_dir},
        )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 2. Reactive usage-limit failover hook
# ---------------------------------------------------------------------------


def _resolve_thread_project(srv, tid, run_id="", projects_dir=None, sessions=None) -> str:
    """Map a harness thread id to its project: thread_projects map > session > srv resolver."""
    tid = str(tid or "").strip()
    if not tid:
        return ""
    state = {}
    try:
        state = _projects.load_projects_state(projects_dir=projects_dir) or {}
    except Exception:
        state = {}
    tp_map = state.get("thread_projects") if isinstance(state.get("thread_projects"), dict) else {}
    pid = str(tp_map.get(tid) or "").strip()
    if pid:
        return pid
    if isinstance(sessions, list):
        for s in sessions:
            if not isinstance(s, dict):
                continue
            sids = {str(s.get("id") or "").strip()}
            sids.update(str(a).strip() for a in (s.get("alias_ids") or []) if a)
            if tid in sids:
                pid = str(s.get("project_id") or "").strip()
                if pid:
                    return pid
                break
    resolver = getattr(srv, "_resolve_session_project_id", None)
    if callable(resolver):
        try:
            pid = str(resolver(tid, tp_map) or "").strip()
            if pid:
                return pid
        except Exception:
            pass
    return ""


def handle_harness_usage_limit_failure(
    *,
    srv,
    run_id="",
    session_key="",
    error_text="",
    spend_guard_fn=None,
    projects_dir=None,
    sessions=None,
    force=False,
) -> dict:
    """Full reactive path for one usage-limit harness failure. Never raises.

    Steps: detect -> resolve project -> debounce (30s per project) -> invalidate
    quota caches -> refresh quotas -> evaluate auto-failover -> notify promoted
    Lead Alpha with the interrupted thread list -> #ops-pulse event. When the
    engine refuses (``human_only``, cooldown, single pack, ...) a
    ``pack_failover_blocked`` pulse event still surfaces the live hit.
    """
    result = {"ok": True, "skipped": "", "project_id": "", "failover": False}
    if not is_usage_limit_error_text(error_text):
        result["skipped"] = "not_usage_limit"
        return result
    tid = str(session_key or "").strip()
    if not tid and str(run_id or "").strip():
        tid = "harness:%s" % str(run_id).strip()
    result["thread_id"] = tid
    pid = _resolve_thread_project(srv, tid, run_id=run_id, projects_dir=projects_dir, sessions=sessions)
    result["project_id"] = pid
    if not pid:
        result["skipped"] = "unresolved_project"
        return result
    with _REACTIVE_LOCK:
        now_ts = time.time()
        last = float(_reactive_state["last_by_project"].get(pid) or 0.0)
        if not force and (now_ts - last) < _REACTIVE_DEBOUNCE_SECONDS:
            result["skipped"] = "debounced"
            return result
        _reactive_state["last_by_project"][pid] = now_ts
    inv = getattr(srv, "_invalidate_spend_guard_cache", None)
    if callable(inv):
        try:
            inv()
        except Exception:
            pass
    sg = None
    try:
        sg = spend_guard_fn() if callable(spend_guard_fn) else srv._compute_spend_guard(force=True)
    except Exception:
        sg = None
    if not isinstance(sg, dict):
        sg = {}
    try:
        pack_quotas, sg2, profiles_by_id = srv._build_pack_quota_context(spend_guard=sg)
    except Exception:
        pack_quotas, sg2, profiles_by_id = {}, sg, {}
    if not isinstance(sg2, dict):
        sg2 = sg
    try:
        evt, eval_res, updated_proj, _next = _projects.maybe_auto_failover_project(
            pid,
            pack_quotas=pack_quotas,
            spend_guard=sg2,
            profiles_by_id=profiles_by_id,
            projects_dir=projects_dir,
        )
    except Exception:
        result["skipped"] = "evaluation_failed"
        return result
    if not isinstance(eval_res, dict):
        eval_res = {}
    sess_list = sessions if isinstance(sessions, list) else _sessions_snapshot(srv)
    if evt is not None:
        interrupted = find_interrupted_pack_threads(
            pid, evt.get("from_pack_id"), sessions=sess_list, proj=updated_proj, srv=srv
        )
        if tid and all(str(t.get("id") or "") != tid for t in interrupted):
            interrupted.append({"id": tid, "title": "", "status": "error", "tier": "", "trigger": True})
        notify_project_failover(
            updated_proj,
            evt,
            srv=srv,
            sessions=sess_list,
            source="reactive_usage_limit",
            trigger_thread_id=tid,
            interrupted_threads=interrupted,
            projects_dir=projects_dir,
        )
        result["failover"] = True
        result["event"] = evt
        return result
    skip_reason = str(eval_res.get("auto_failover_skip_reason") or "").strip()
    post_failover_blocked_pulse_event(
        updated_proj if isinstance(updated_proj, dict) else {"id": pid},
        eval_res,
        source="reactive_usage_limit",
        trigger_thread_id=tid,
        reason_text="harness usage-limit error on thread %s" % (tid or run_id or "?"),
        projects_dir=projects_dir,
    )
    result["skip_reason"] = skip_reason
    return result


def schedule_reactive_usage_limit_failover(*, srv, run_id="", session_key="", error_text="") -> bool:
    """Fire-and-forget scheduler for harness error exits. Returns True when spawned."""
    try:
        if not is_usage_limit_error_text(error_text):
            return False
        _spawn_daemon(
            handle_harness_usage_limit_failure,
            kwargs={
                "srv": srv,
                "run_id": run_id,
                "session_key": session_key,
                "error_text": error_text,
            },
        )
        return True
    except Exception:
        return False


__all__ = [
    "OPS_PULSE_CHANNEL",
    "_REACTIVE_DEBOUNCE_SECONDS",
    "_SWEEP_MIN_INTERVAL_S",
    "apply_project_auto_eval",
    "find_interrupted_pack_threads",
    "format_failover_handoff_note",
    "handle_harness_usage_limit_failure",
    "is_usage_limit_error_text",
    "notify_project_failover",
    "post_failover_blocked_pulse_event",
    "post_failover_ops_pulse_event",
    "project_has_exhausted_non_primary",
    "reset_debounce_state",
    "schedule_non_primary_platform_sweep",
    "schedule_reactive_usage_limit_failover",
    "sweep_non_primary_exhausted_projects",
]