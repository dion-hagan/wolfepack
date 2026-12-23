"""Approved stack cutover for registered domain-Alpha seats (wp-bl9.3).

When a human approves a model stack proposal,
:func:`projects.resolve_model_stack_proposal` switches the intended Pack's
stack and every registered seat's ``model_stack_id`` atomically (inside the
existing store lock) and attaches a cutover snapshot to the resolved proposal.
This module handles the *thread* side of that approval: it discovers every
live, non-archived registered Alpha seat bound to the approved Pack and moves
each onto the new stack's Alpha model through the existing durable-handoff
mechanism — spawn a takeover thread on the target model
(``server._spawn_failover_takeover``), rebind the seat
(:func:`projects.rebind_domain_alpha_seat_thread`) and mark the old thread
``rotated_to`` — the same pattern the Den Lead failover rotation uses
(``server._rotate_den_lead_on_failover``).

Design invariants:

* **Human approval only.** The module is called by the existing Tier-3
  human-only stack-proposal resolve route, for approved proposals only. A
  dismissal (or no decision) never changes a stack and never wakes a seat.
  No new mutation route is added here.
* **The registry never grants authority.** Seat discovery acts only on threads
  POSITIVELY validated as live Alpha sessions (wp-bl9.3 M3): the live role must
  BE ``alpha`` (missing/empty/other never crosses) and the live thread's
  ``thread_projects`` / ``thread_packs`` attribution must exist and equal the
  target project / Pack — absence of a mismatch is not proof, and an
  unattributed rotation leaf never crosses. The registered seat ``role`` field
  is registration metadata.
* **Idempotent across retries and partial errors, and durable.** Every seat
  carries a durable ``cutover_state`` (``pending`` at approval, ``handed_off``
  or ``failed`` after the thread-side handoff); rotation capability is
  pre-validated BEFORE a takeover spawns and ``rotation_marked`` rides on every
  result (wp-bl9.3 M1), so an unmarkable handoff is refused, never silent; a
  seat already running on the target stack is never re-spawned (the
  ``already_on_stack`` path repairs the binding instead); and both the Pulse
  resume and the seat-launch path complete only the seats that still owe a
  handoff via :func:`retry_pending_seat_cutovers`. The per-seat results ride on
  one durable ``stack_cutover`` pack event whose write failure is reported
  (``event_logged`` / ``event_log_error``), never swallowed (wp-bl9.3 M2).
* **Legacy Packs are untouched.** A Pack without registered seats keeps the
  legacy behaviour: the stack metadata switches and the Pack's lead picks the
  new stack up at its next launch. No thread is spawned or rebound for it.
"""

from __future__ import annotations

import datetime
import pathlib
from typing import Any


def _get_projects(srv: Any):
    """The projects store module (``srv._projects`` when present, else the import)."""
    projects = getattr(srv, "_projects", None)
    if projects is not None:
        return projects
    import projects as _projects_mod

    return _projects_mod


def _get_providers(srv: Any):
    """The providers module (``srv._providers`` when present, else the import)."""
    providers = getattr(srv, "_providers", None)
    if providers is not None:
        return providers
    import providers as _providers_mod

    return _providers_mod


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _same_model(a, b) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def resolve_stack_alpha_model(srv: Any, stack_id) -> str:
    """The Alpha-slot model of a stack (provider profile) id, or ``""`` (wp-bl9.3 S2).

    Delegates the pick to the canonical seat-launch resolver
    (``server._resolve_project_alpha_model``) so the cutover never diverges
    from what a fresh seat launch would choose, then fails closed unless the
    result is POSITIVELY attributable to the requested stack: the profile for
    ``stack_id`` must exist, its ``slots.alpha`` must BE the resolved model and
    must pass ``server._is_valid_run_model``. A missing resolver, a validator
    that is absent or raises, an unknown stack and a profile without a usable
    Alpha slot all resolve to ``""`` — the cutover then refuses to spawn
    anything. A validator exception is never swallowed into a "valid" pass.
    """
    stack_id = str(stack_id or "").strip()
    if not stack_id:
        return ""
    resolve_fn = getattr(srv, "_resolve_project_alpha_model", None)
    validate = getattr(srv, "_is_valid_run_model", None)
    if not callable(resolve_fn) or not callable(validate):
        return ""  # fail closed: cannot resolve, or cannot validate, the model
    try:
        model = str(resolve_fn({}, {}, "", pack={"model_stack_id": stack_id}) or "").strip()
    except Exception:
        return ""  # fail closed: the resolver (or a validator inside it) raised
    if not model:
        return ""
    providers = _get_providers(srv)
    try:
        profiles = (providers.load_profiles_state() or {}).get("profiles") or []
    except Exception:
        return ""
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        if str(profile.get("id") or "").strip() != stack_id:
            continue
        slot = str(((profile.get("slots") or {}).get("alpha") or "")).strip()
        # Positive attribution: the resolved model must BE this stack's Alpha
        # slot (the resolver's own fallback pick is not this stack's) and the
        # validator must positively accept it.
        if not slot or not _same_model(slot, model):
            return ""
        try:
            if not bool(validate(slot)):
                return ""
        except Exception:
            return ""
        return model
    return ""  # no profile for the stack: nothing is attributable to it


def discover_live_registered_seats(srv: Any, proj: Any, pack: Any, *, sessions=None) -> list[dict[str, Any]]:
    """Every live, validated REGISTERED Alpha seat thread of one Pack (wp-bl9.3).

    Registered seats only — a legacy Pack's derived lead seat belongs to the
    legacy Pulse/lead path, not to this cutover. Each seat thread must match a
    live, replyable session (``server._match_live_seat_session``: rotation leaf,
    archived/dead/rotated exclusions, Antigravity fence, live cwd) and then
    pass three POSITIVE checks (wp-bl9.3 M3) on the live thread itself: its
    role IS ``alpha``, its ``thread_projects`` attribution exists and equals
    this project, and its ``thread_packs`` attribution exists and equals this
    Pack. Absence of a mismatch is not proof — a rotation leaf that carries no
    attribution of its own is never admitted. Runtime aliases are
    deduplicated: two seat threads resolving to the same live session yield
    one discovery entry.

    Returns ``[{seat, handle, registered_thread_id, thread_id, session,
    is_default}]`` where ``thread_id`` is the canonical live (rotation-leaf)
    session id and ``seat`` is a copy of the registration record. Never raises.
    """
    projects = _get_projects(srv)
    if not isinstance(proj, dict) or not isinstance(pack, dict):
        return []
    pid = str(proj.get("id") or "").strip()
    seats = projects._pack_seats(pack)
    if not seats:
        return []
    default_seat = projects.resolve_pack_default_domain_alpha(pack) or {}
    default_handle = str(default_seat.get("handle") or "").strip()
    match_fn = getattr(srv, "_match_live_seat_session", None)
    if not callable(match_fn):
        return []
    try:
        tp_map = (projects.load_projects_state() or {}).get("thread_projects") or {}
    except Exception:
        tp_map = {}
    thread_packs = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}
    pack_id = str(pack.get("id") or "").strip()
    seen_session_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for seat in seats:
        registered_tid = str(seat.get("thread_id") or "").strip()
        if not registered_tid:
            continue
        try:
            sess = match_fn(registered_tid, proj, sessions=sessions)
        except Exception:
            sess = None
        if not isinstance(sess, dict):
            continue
        live_tid = str(sess.get("id") or "").strip() or registered_tid
        if live_tid in seen_session_ids:
            continue  # a runtime alias of a seat already discovered
        # Validate the ACTUAL live thread — the registry never grants authority
        # (wp-bl9.3 M3: three POSITIVE checks on the live leaf; absence of a
        # mismatch is not proof, and an unattributed rotation leaf never crosses).
        live_role = str(sess.get("role") or "").strip().lower()
        if live_role != "alpha":
            continue  # a missing/empty/other role is not a domain Alpha
        if not pid or not pack_id:
            continue  # cannot positively attribute without both ids
        attributed_pid = str(tp_map.get(live_tid) or "").strip()
        if attributed_pid != pid:
            continue  # thread_projects attribution missing or belonging elsewhere
        pack_owner = str(thread_packs.get(live_tid) or "").strip()
        if pack_owner != pack_id:
            continue  # thread_packs attribution missing or belonging elsewhere
        seen_session_ids.add(live_tid)
        out.append({
            "seat": dict(seat),
            "handle": str(seat.get("handle") or "").strip(),
            "registered_thread_id": registered_tid,
            "thread_id": live_tid,
            "session": sess,
            "is_default": bool(default_handle) and str(seat.get("handle") or "").strip() == default_handle,
        })
    return out


def _draft_brief(srv: Any, thread_id) -> str:
    """Zero-token handoff brief for a superseded thread (best effort; Den-Lead pattern)."""
    decode = getattr(srv, "_decode_session_id", None)
    draft = getattr(srv, "_draft_handoff_brief", None)
    if not callable(decode) or not callable(draft):
        return ""
    try:
        src, key = decode(str(thread_id or "").strip())
        return str((draft(src, key) or {}).get("draft_text") or "").strip()
    except Exception:
        return ""


def _mark_old_thread_rotated(srv: Any, old_tid, new_tid, reason_text) -> bool:
    """Mark a superseded harness thread ``rotated_to`` (Den-Lead failover pattern).

    Best effort: the store rebind is the authoritative step; the marker only
    keeps later discovery/rotation from treating the old thread as live.
    """
    old_tid = str(old_tid or "").strip()
    if not old_tid.startswith("harness:"):
        return False
    old_run_id = old_tid.split(":", 1)[1].strip()
    if not old_run_id:
        return False
    find_files = getattr(srv, "_find_harness_files", None)
    update_meta = getattr(srv, "_update_harness_meta_atomic", None)
    if not callable(find_files) or not callable(update_meta):
        return False
    try:
        meta_path, _events = find_files(old_run_id)
        if not meta_path.is_file():
            return False
        rot_now = _now_iso()
        update_meta(meta_path, {
            "rotated_to": new_tid,
            "rotated_at": rot_now,
            "rotation_reason": "stack_cutover",
            "rotation_reason_text": reason_text,
            "updated_at": rot_now,
        }, run_id=old_run_id)
        return True
    except Exception:
        return False


def _rotation_precheck(srv: Any, old_tid) -> str:
    """Why ``old_tid`` cannot be marked rotated, or ``""`` when it can (wp-bl9.3 M1).

    Checked BEFORE a takeover spawns so an unmarkable handoff is refused up
    front instead of leaving an orphan takeover behind:
    ``rotation_unsupported`` for a thread id the harness marker cannot address
    (not ``harness:<run_id>``, or the server's meta plumbing is absent) and
    ``rotation_meta_missing`` when no harness meta file exists for the run.
    """
    old_tid = str(old_tid or "").strip()
    if not old_tid.startswith("harness:"):
        return "rotation_unsupported"
    old_run_id = old_tid.split(":", 1)[1].strip()
    if not old_run_id:
        return "rotation_unsupported"
    find_files = getattr(srv, "_find_harness_files", None)
    update_meta = getattr(srv, "_update_harness_meta_atomic", None)
    if not callable(find_files) or not callable(update_meta):
        return "rotation_unsupported"
    try:
        meta_path, _events = find_files(old_run_id)
        if not meta_path.is_file():
            return "rotation_meta_missing"
    except Exception:
        return "rotation_meta_missing"
    return ""


def _record_seat_cutover_state(projects, pid, pack, handle, state, *, stack_id, entry) -> None:
    """Persist one seat's durable cutover outcome; a write failure rides on the entry.

    wp-bl9.3 (M2): never raises — a store failure must not mask the handoff
    result. The seat's state simply was not advanced (it stays retryable) and
    the entry carries ``cutover_state_error``.
    """
    if not handle or not pid:
        return
    setter = getattr(projects, "set_seat_cutover_state", None)
    if not callable(setter):
        entry["cutover_state_error"] = "set_seat_cutover_state unavailable"
        return
    try:
        setter(pid, str((pack or {}).get("id") or ""), handle, state, stack_id=stack_id)
    except Exception as exc:
        entry["cutover_state_error"] = str(exc)[:160]


def _rebind_seat(projects, pid, pack, handle, new_thread_id) -> str:
    """Rebind a seat to its new thread through the projects store; status string."""
    if not handle:
        return "skipped_no_handle"
    try:
        projects.rebind_domain_alpha_seat_thread(
            pid, str((pack or {}).get("id") or ""), handle, new_thread_id
        )
    except Exception as exc:
        return "failed: %s" % str(exc)[:160]
    return "ok"


def _load_project_record(projects, pid, *, fallback=None):
    """The live store record for a project id (the caller's copy as fallback)."""
    try:
        st = projects.load_projects_state() or {}
        rec = next(
            (p for p in st.get("projects") or []
             if isinstance(p, dict) and str(p.get("id") or "") == pid),
            None,
        )
        if isinstance(rec, dict):
            return rec
    except Exception:
        pass
    return fallback if isinstance(fallback, dict) else {}


def _cut_over_seat(srv, projects, proj_rec, pack, disc, approved_stack, target_model) -> dict[str, Any]:
    """Hand one live registered seat onto the approved stack. Never raises.

    Every result entry carries ``rotation_marked`` (wp-bl9.3 M1) and the seat's
    durable cutover state is persisted (wp-bl9.3 M2): ``handed_off`` once the
    seat is on (or already running on) the approved stack, ``failed`` — keeping
    the target stack for retry — on any spawn or marking failure.
    """
    pid = str(proj_rec.get("id") or "").strip()
    handle = str(disc.get("handle") or "").strip()
    old_tid = str(disc.get("thread_id") or "").strip()
    registered_tid = str(disc.get("registered_thread_id") or "").strip()
    sess = disc.get("session") if isinstance(disc.get("session"), dict) else {}
    entry: dict[str, Any] = {
        "handle": handle or None,
        "old_thread_id": old_tid or None,
        "is_default": bool(disc.get("is_default")),
        "seat_role": str((disc.get("seat") or {}).get("role") or ""),
    }
    cur_model = ""
    for key in ("model", "resolved_model", "actual_model"):
        cur_model = str(sess.get(key) or "").strip()
        if cur_model:
            break
    if cur_model and _same_model(cur_model, target_model):
        # Idempotency: this seat's thread already runs on the approved stack
        # (a retry after a partial run). Repair the binding; never re-spawn.
        if registered_tid and registered_tid != old_tid:
            entry["rebind"] = _rebind_seat(projects, pid, pack, handle, old_tid)
        entry["action"] = "already_on_stack"
        entry["rotation_marked"] = True  # nothing pending: no rotation is owed
        _record_seat_cutover_state(projects, pid, pack, handle, "handed_off",
                                   stack_id=approved_stack, entry=entry)
        return entry
    # wp-bl9.3 (M1): pre-validate the rotation capability BEFORE spawning — an
    # unmarkable handoff is refused up front (no orphan takeover, no silent
    # handoff) and the seat stays durably retryable.
    rotation_issue = _rotation_precheck(srv, old_tid)
    if rotation_issue:
        entry.update({"action": "spawn_failed", "error": rotation_issue, "rotation_marked": False})
        _record_seat_cutover_state(projects, pid, pack, handle, "failed",
                                   stack_id=approved_stack, entry=entry)
        return entry
    cwd = str(sess.get("cwd") or "").strip()
    if not (cwd and pathlib.Path(cwd).is_dir()):
        cwd = str(proj_rec.get("root_cwd") or proj_rec.get("cwd") or "").strip()
    if not (cwd and pathlib.Path(cwd).is_dir()):
        default_cwd_fn = getattr(srv, "_get_default_cwd", None)
        try:
            cwd = str(default_cwd_fn() or "").strip() if callable(default_cwd_fn) else ""
        except Exception:
            cwd = ""
    spawn_fn = getattr(srv, "_spawn_failover_takeover", None)
    if not callable(spawn_fn):
        entry.update({"action": "spawn_failed", "error": "spawn_unavailable", "rotation_marked": False})
        _record_seat_cutover_state(projects, pid, pack, handle, "failed",
                                   stack_id=approved_stack, entry=entry)
        return entry
    label = "%s · Stack Cutover" % (handle or "Alpha Seat")
    prompt = (
        "[WolfeDen Stack Cutover]\n"
        "A human approved a model stack change for project '%s' (Pack '%s').\n"
        "This seat ran on model stack '%s'; it continues as Alpha seat '%s' on stack '%s' (model %s).\n"
        "Review the zero-token handoff context below and share your immediate continuation plan.\n\n%s"
    ) % (
        pid,
        str((pack or {}).get("id") or ""),
        approved_stack,
        handle or "Alpha",
        approved_stack,
        target_model,
        _draft_brief(srv, old_tid),
    )
    try:
        run_id = spawn_fn(
            target_model, cwd, label, prompt,
            project_id=pid or None, role="alpha", alpha_handle=handle or None,
        )
    except Exception as exc:
        entry.update({"action": "spawn_failed", "error": str(exc)[:200], "rotation_marked": False})
        _record_seat_cutover_state(projects, pid, pack, handle, "failed",
                                   stack_id=approved_stack, entry=entry)
        return entry
    new_tid = "harness:%s" % str(run_id or "").strip()
    # Mark the old thread rotated BEFORE rebinding, so a retry landing between
    # the two steps resolves to this leaf instead of spawning a second takeover.
    marked = _mark_old_thread_rotated(
        srv, old_tid, new_tid,
        "Stack cutover to approved stack '%s' (model %s)" % (approved_stack, target_model),
    )
    entry["rotation_marked"] = bool(marked)
    entry["new_thread_id"] = new_tid
    entry["model"] = target_model
    # The rebind stands even when the mark failed (wp-bl9.3 M1): the seat keeps
    # its live binding on the new leaf, so a retry lands on already_on_stack and
    # never spawns a second takeover. The result is still never a silent
    # handed_off — it reports spawn_failed and the seat stays durably retryable.
    entry["rebind"] = _rebind_seat(projects, pid, pack, handle, new_tid)
    if marked:
        entry["action"] = "handed_off"
    else:
        entry["action"] = "spawn_failed"
        entry["error"] = "rotation_mark_failed"
    _record_seat_cutover_state(projects, pid, pack, handle,
                               "handed_off" if marked else "failed",
                               stack_id=approved_stack, entry=entry)
    return entry


def execute_approved_cutover(srv: Any, proj: Any, resolved_prop: Any, *, sessions=None) -> dict[str, Any]:
    """Move the approved Pack's live registered seats onto the approved stack.

    ``resolved_prop`` is the proposal record returned by
    :func:`projects.resolve_model_stack_proposal`; only an ``"approved"`` record
    carrying a ``cutover`` snapshot (primary Pack with registered seats) does
    anything. ``proj`` may be the project record the resolve call returned — the
    live store record is re-read so seats rebound meanwhile are respected.
    Returns a summary dict: ``ok``, ``proposal_id``, per-seat ``seats`` results
    (each with ``rotation_marked``), ``offline_seats`` (registered seats with no
    live thread — their durable state stays ``pending``), ``event_logged`` /
    ``event_log_error`` (the audit write is never swallowed) and ``reason``/
    ``skipped`` when nothing ran. Never raises for handled failures; a raise
    from the caller's own plumbing is the route's concern.
    """
    projects = _get_projects(srv)
    resolved = resolved_prop if isinstance(resolved_prop, dict) else {}
    summary: dict[str, Any] = {"ok": True, "proposal_id": str(resolved.get("id") or ""), "seats": []}
    if bool(getattr(srv, "DEMO_MODE", False)):
        summary["skipped"] = "demo_mode"
        return summary
    if str(resolved.get("status") or "").strip().lower() != "approved":
        summary["skipped"] = "not_approved"
        return summary
    snapshot = resolved.get("cutover") if isinstance(resolved.get("cutover"), dict) else {}
    pid = str((proj or {}).get("id") or "").strip()
    if not snapshot:
        # Legacy Pack (no registered seats): the store-side stack switch already
        # happened; the Pack's lead picks the new stack up at its next launch.
        summary["skipped"] = "no_registered_seats"
        return summary
    pack_id = str(snapshot.get("pack_id") or "").strip()
    approved_stack = str(snapshot.get("approved_stack_id") or "").strip()
    if not pid or not pack_id or not approved_stack:
        summary.update({"ok": False, "reason": "cutover_snapshot_missing"})
        return summary
    proj_rec = _load_project_record(projects, pid, fallback=proj)
    pack = None
    for p in proj_rec.get("packs") or []:
        if isinstance(p, dict) and str(p.get("id") or "").strip() == pack_id:
            pack = p
            break
    if pack is None:
        summary.update({"ok": False, "reason": "pack_not_found", "pack_id": pack_id})
        return summary
    target_model = resolve_stack_alpha_model(srv, approved_stack)
    if not target_model:
        summary.update({
            "ok": False,
            "reason": "stack_model_unresolved",
            "approved_stack_id": approved_stack,
        })
        return summary
    summary.update({
        "project_id": pid,
        "pack_id": pack_id,
        "approved_stack_id": approved_stack,
        "target_model": target_model,
    })
    discoveries = discover_live_registered_seats(srv, proj_rec, pack, sessions=sessions)
    results = [
        _cut_over_seat(srv, projects, proj_rec, pack, disc, approved_stack, target_model)
        for disc in discoveries
    ]
    summary["seats"] = results
    summary["ok"] = all(str(r.get("action") or "") != "spawn_failed" for r in results)
    # wp-bl9.3 (M2): registered seats discovery never saw (no live thread) keep
    # their durable "pending" state and are reported so the caller knows the
    # handoff is owed, not done — the seat-launch / Pulse-retry path completes
    # them (:func:`retry_pending_seat_cutovers`).
    result_handles = {str(r.get("handle") or "").strip() for r in results}
    offline_handles = [
        str(seat.get("handle") or "").strip()
        for seat in projects._pack_seats(pack)
        if str(seat.get("handle") or "").strip() not in result_handles
    ]
    if offline_handles:
        summary["offline_seats"] = sorted(offline_handles)
    # wp-bl9.3 (M2): the audit-event write is never swallowed — its failure is
    # part of the summary (the response already carries the per-seat results).
    summary["event_logged"] = True
    if results:
        # One durable audit line per cutover attempt.
        try:
            projects.append_pack_event(pid, {
                "event": "stack_cutover",
                "pack_id": pack_id,
                "approved_stack_id": approved_stack,
                "target_model": target_model,
                "proposal_id": summary["proposal_id"],
                "seats": results,
            })
        except Exception as exc:
            summary["event_logged"] = False
            summary["event_log_error"] = str(exc)[:200]
    return summary


def retry_pending_seat_cutovers(srv: Any, proj: Any, *, sessions=None) -> dict[str, Any]:
    """Complete the seats of one project that still owe an approved cutover.

    wp-bl9.3 (M2): the durable retry path shared by the Pulse boot resume and
    the seat launch. ONLY seats whose durable state is ``pending`` or ``failed``
    are touched — a ``handed_off`` seat is never re-spawned, and calling the
    cutover again re-attempts exactly the seats that did not complete. Per
    seat:

    * discovered live on the target stack → ``already_on_stack`` (the binding
      is repaired, the state moves to ``handed_off``, no spawn);
    * discovered live elsewhere → a fresh handoff attempt (same pre-validated
      rotation and durable outcome recording as the approval pass);
    * not live → ``offline_pending``; its state stays as it is (retryable);
    * the seat's target stack model unresolved → ``spawn_failed`` with
      ``stack_model_unresolved``; the state stays retryable.

    The seat's target stack is its ``cutover_stack_id`` (falling back to its
    registered ``model_stack_id``). ``proj`` may be stale — the live store
    record is re-read. ``DEMO_MODE`` skips everything. Never raises; returns
    ``{ok, project_id, seats, attempted}`` plus ``skipped`` when nothing was
    owed.
    """
    projects = _get_projects(srv)
    summary: dict[str, Any] = {"ok": True, "project_id": "", "seats": [], "attempted": 0}
    if bool(getattr(srv, "DEMO_MODE", False)):
        summary["skipped"] = "demo_mode"
        return summary
    pid = str((proj or {}).get("id") or "").strip()
    if not pid:
        return summary
    summary["project_id"] = pid
    proj_rec = _load_project_record(projects, pid, fallback=proj)
    model_cache: dict[str, str] = {}
    results: list[dict[str, Any]] = []
    for pack in proj_rec.get("packs") or []:
        if not isinstance(pack, dict):
            continue
        owed_seats = [
            seat for seat in projects._pack_seats(pack)
            if str(seat.get("cutover_state") or "").strip().lower() in ("pending", "failed")
        ]
        if not owed_seats:
            continue
        try:
            discs = discover_live_registered_seats(srv, proj_rec, pack, sessions=sessions)
        except Exception:
            discs = []
        disc_by_handle: dict[str, dict[str, Any]] = {}
        for disc in discs:
            disc_handle = str(disc.get("handle") or "").strip()
            if disc_handle and disc_handle not in disc_by_handle:
                disc_by_handle[disc_handle] = disc
        for seat in owed_seats:
            handle = str(seat.get("handle") or "").strip()
            if not handle:
                continue
            stack_id = str(seat.get("cutover_stack_id") or "").strip() or str(
                seat.get("model_stack_id") or ""
            ).strip()
            if stack_id not in model_cache:
                model_cache[stack_id] = resolve_stack_alpha_model(srv, stack_id)
            target_model = model_cache[stack_id]
            disc = disc_by_handle.get(handle)
            registered_tid = str(seat.get("thread_id") or "").strip() or None
            if disc is not None and target_model:
                entry = _cut_over_seat(srv, projects, proj_rec, pack, disc, stack_id, target_model)
            elif target_model:
                # Not live: the seat stays in its retryable state until the next
                # attempt finds it live (or the seat-launch path completes it).
                entry = {
                    "handle": handle,
                    "old_thread_id": registered_tid,
                    "action": "offline_pending",
                    "rotation_marked": False,
                }
            else:
                entry = {
                    "handle": handle,
                    "old_thread_id": registered_tid,
                    "action": "spawn_failed",
                    "error": "stack_model_unresolved",
                    "rotation_marked": False,
                }
            entry["cutover_stack_id"] = stack_id or None
            results.append(entry)
    summary["seats"] = results
    summary["attempted"] = len(results)
    summary["ok"] = all(str(r.get("action") or "") != "spawn_failed" for r in results)
    if not results:
        summary["skipped"] = "no_pending_cutovers"
    return summary


__all__ = [
    "discover_live_registered_seats",
    "execute_approved_cutover",
    "resolve_stack_alpha_model",
    "retry_pending_seat_cutovers",
]