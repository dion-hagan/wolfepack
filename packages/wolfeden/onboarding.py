"""Backend state machine, migration detection, and HTTP routes for Guided First-Run Onboarding (wp-06a.35 Phase 2A).

Stdlib only; never imports ``server`` (passed lazily as ``srv``), matching
``memory_routes.py`` and ``queue_triage_routes.py``.

Endpoints (matched here so ``server.py`` carries zero new route literals):
    GET   /api/onboarding  -> lazy write-once detection + state + nudge
    PATCH /api/onboarding  -> Human/CEO-only merge-PATCH (demo mode: 403)

CEO decisions enforced:
    D-1: ``first_task_launch`` may be ``skipped`` (T5s), which parks onboarding
         with a nudge; reaching ``celebration_complete`` requires
         ``first_task_launch.status == "done"`` (T5).
    D-2: Review remains an explicit UI CTA (Phase 2B); no auto-reviewer logic
         runs on the backend.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import pathlib
import threading

import onboarding_forge as _forge
import projects as _projects

__all__ = [
    "ONBOARDING_SCHEMA_VERSION",
    "ONBOARDING_STATE_PATH",
    "VALID_STATES",
    "TERMINAL_STATES",
    "VALID_MODES",
    "VALID_INSTALL_PROFILES",
    "VALID_STEP_STATUSES",
    "SKIPPABLE_STEPS",
    "MAX_STEP_ATTEMPTS",
    "MAX_TOUR_RUNS",
    "ALLOWED_TRANSITIONS",
    "STEP_ALLOWED_KEYS",
    "default_onboarding_state",
    "make_project_slug",
    "compute_nudge",
    "demo_onboarding_state",
    "detect_and_load_onboarding",
    "patch_onboarding_state",
    "reconcile_den_lead_step",
    "reconcile_project_step",
    "reconcile_task_step",
    "handle_get_onboarding",
    "handle_patch_onboarding",
]

ONBOARDING_SCHEMA_VERSION = 1
ONBOARDING_STATE_PATH = pathlib.Path.home() / ".wolfepack" / "onboarding-state.json"
_DEFAULT_ONBOARDING_STATE_PATH = ONBOARDING_STATE_PATH

_ONBOARDING_LOCK = threading.RLock()
_PATCH_MAX_BYTES = 50_000
MAX_STEP_ATTEMPTS = 5
MAX_TOUR_RUNS = 5

VALID_STATES = (
    "not_started",
    "welcome",
    "den_lead_setup",
    "first_project_pack",
    "first_task_launch",
    "celebration_complete",
    "migrated_complete",
    "recovery_missing_den_lead",
)
TERMINAL_STATES = ("celebration_complete", "migrated_complete")
VALID_MODES = ("wizard", "tour")
VALID_INSTALL_PROFILES = ("fresh", "existing_complete", "existing_missing_den_lead")
VALID_STEP_STATUSES = ("pending", "in_progress", "done", "skipped")
SKIPPABLE_STEPS = ("welcome", "first_task_launch")

STEP_ORDER = (
    "welcome",
    "den_lead_setup",
    "first_project_pack",
    "first_task_launch",
    "celebration_complete",
)

ALLOWED_TRANSITIONS = {
    "not_started": {"not_started", "welcome"},
    "welcome": {"welcome", "den_lead_setup"},
    "den_lead_setup": {"den_lead_setup", "first_project_pack"},
    "first_project_pack": {"first_project_pack", "first_task_launch"},
    "first_task_launch": {"first_task_launch", "celebration_complete"},
    "celebration_complete": {"celebration_complete"},
    "migrated_complete": {"migrated_complete"},
    "recovery_missing_den_lead": {
        "recovery_missing_den_lead",
        "first_project_pack",
        "migrated_complete",
    },
}

STEP_ALLOWED_KEYS = {
    "welcome": {"status", "entered_at", "completed_at"},
    "den_lead_setup": {
        "status",
        "entered_at",
        "completed_at",
        "client_key",
        "alpha_handle",
        "model_stack_id",
        "launched_thread_id",
        "attempts",
        "last_error",
    },
    "first_project_pack": {
        "status",
        "entered_at",
        "completed_at",
        "client_key",
        "goal",
        "project_name",
        "project_slug",
        "created_project_slug",
        "workspace_folder",
        "model_stack_id",
        "created_project_id",
        "created_pack_id",
        "attempts",
        "last_error",
    },
    "first_task_launch": {
        "status",
        "entered_at",
        "completed_at",
        "client_key",
        "intent",
        "bead_title",
        "bead_id",
        "run_id",
        "launched_thread_id",
        "review_thread_id",
        "attempts",
        "last_error",
    },
    "celebration_complete": {"status", "entered_at", "completed_at"},
}

TOP_LEVEL_CONTROL_KEYS = {"state", "mode", "dismissed", "step", "tour_runs"}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_app_version_from_srv(srv) -> str:
    if srv is None:
        return ""
    reader = getattr(srv, "_read_app_version", None)
    if callable(reader):
        try:
            return str(reader() or "").strip()
        except Exception:
            return ""
    return ""


def _resolve_onboarding_path(
    state_path=None,
    *,
    projects_dir=None,
    den_lead_path=None,
) -> pathlib.Path:
    """Resolve ``onboarding-state.json`` with the same hermetic guards as ``den-lead.json``."""
    if state_path is not None:
        return pathlib.Path(state_path)
    if pathlib.Path(ONBOARDING_STATE_PATH) != pathlib.Path(_DEFAULT_ONBOARDING_STATE_PATH):
        return pathlib.Path(ONBOARDING_STATE_PATH)
    override = os.environ.get("WOLFEPACK_ONBOARDING_STATE_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    try:
        resolved_dl = _projects._resolve_den_lead_path(
            den_lead_path=den_lead_path,
            projects_dir=projects_dir,
        )
        default_dl = pathlib.Path(_projects._DEFAULT_DEN_LEAD_PATH)
        if resolved_dl.resolve() != default_dl.resolve():
            return resolved_dl.parent / "onboarding-state.json"
    except (OSError, RuntimeError, ValueError):
        pass
    return pathlib.Path(ONBOARDING_STATE_PATH)


def default_onboarding_state() -> dict:
    """Return a fresh v1 onboarding state record (spec §4.1)."""
    return {
        "version": ONBOARDING_SCHEMA_VERSION,
        "state": "not_started",
        "mode": "wizard",
        "install_profile": None,
        "detected_app_version": "",
        "detected_at": "",
        "updated_at": "",
        "dismissed": False,
        "steps": {
            "welcome": {"status": "pending", "entered_at": "", "completed_at": ""},
            "den_lead_setup": {
                "status": "pending",
                "entered_at": "",
                "completed_at": "",
                "client_key": "",
                "alpha_handle": "",
                "model_stack_id": "",
                "launched_thread_id": "",
                "attempts": 0,
                "last_error": "",
            },
            "first_project_pack": {
                "status": "pending",
                "entered_at": "",
                "completed_at": "",
                "client_key": "",
                "goal": "",
                "project_name": "",
                "project_slug": "",
                "created_project_slug": "",
                "workspace_folder": "",
                "model_stack_id": "",
                "created_project_id": "",
                "created_pack_id": "",
                "attempts": 0,
                "last_error": "",
            },
            "first_task_launch": {
                "status": "pending",
                "entered_at": "",
                "completed_at": "",
                "client_key": "",
                "intent": "",
                "bead_title": "",
                "bead_id": "",
                "run_id": "",
                "launched_thread_id": "",
                "review_thread_id": "",
                "attempts": 0,
                "last_error": "",
            },
            "celebration_complete": {"status": "pending", "entered_at": "", "completed_at": ""},
        },
        "tour_runs": [],
    }


def make_project_slug(client_key: str) -> str:
    """Compute the deterministic requested project slug from ``client_key`` alone (G6)."""
    cleaned = str(client_key or "").strip().lower()
    if not cleaned:
        raise ValueError("client_key is required to derive deterministic project_slug")
    return f"first-project-{cleaned[:8]}"


def _is_onboarding_path(parts) -> bool:
    return len(parts) == 2 and str(parts[0]) == "api" and str(parts[1]) == "onboarding"


def _read_json_file(target: pathlib.Path) -> dict | None:
    if not target.exists():
        return None
    raw = target.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("onboarding state file must contain a JSON object")
    return data


def _forward_migrate(raw: dict, app_version: str = "") -> dict:
    """Forward-migrate an older schema (< v1) while preserving unknown fields verbatim."""
    migrated = copy.deepcopy(raw)
    base = default_onboarding_state()
    for key, val in base.items():
        if key == "steps":
            continue
        if key not in migrated:
            migrated[key] = copy.deepcopy(val)
    raw_steps = migrated.get("steps")
    if not isinstance(raw_steps, dict):
        raw_steps = {}
    merged_steps = copy.deepcopy(raw_steps)
    for step_id, step_defaults in base["steps"].items():
        existing_step = merged_steps.get(step_id)
        if not isinstance(existing_step, dict):
            merged_steps[step_id] = copy.deepcopy(step_defaults)
        else:
            for s_key, s_val in step_defaults.items():
                if s_key not in existing_step:
                    existing_step[s_key] = copy.deepcopy(s_val)
    migrated["steps"] = merged_steps
    migrated["version"] = ONBOARDING_SCHEMA_VERSION
    if app_version and not str(migrated.get("detected_app_version") or "").strip():
        migrated["detected_app_version"] = app_version
    migrated["updated_at"] = _now_iso()
    return migrated


def _normalize_loaded_v1(raw: dict, app_version: str = "") -> dict:
    """Honor an existing v1 record without mutating its lifecycle or rewriting disk."""
    record = copy.deepcopy(raw)
    if app_version and not str(record.get("detected_app_version") or "").strip():
        record["detected_app_version"] = app_version
    return record


def _count_existing_artifacts(*, srv=None) -> tuple[int, int, str]:
    """Read existing project, session (unfiltered), and Den Lead handle counts (spec §5.1 / G5)."""
    projects_state = _projects.load_projects_state() or {}
    projects_n = len(projects_state.get("projects") or [])
    sessions_n = 0
    if srv is not None:
        reader = getattr(srv, "_list_sessions_readonly", None)
        if callable(reader):
            try:
                sessions_n = len(reader() or [])
            except Exception:
                sessions_n = 0
    den_lead = _projects.load_den_lead() or {}
    handle = str(den_lead.get("alpha_handle") or "").strip()
    return projects_n, sessions_n, handle


def compute_nudge(record: dict) -> dict | None:
    """Derive the non-blocking nudge descriptor from onboarding state (D-1 enforced)."""
    if not isinstance(record, dict):
        return None
    profile = record.get("install_profile")
    state = record.get("state")
    if profile == "existing_complete" or state in TERMINAL_STATES:
        return None
    dismissed = bool(record.get("dismissed"))
    if state == "recovery_missing_den_lead":
        return {
            "kind": "recovery_missing_den_lead",
            "dismissed": dismissed,
            "reason": "missing_den_lead",
        }
    steps = record.get("steps") if isinstance(record.get("steps"), dict) else {}
    task_step = steps.get("first_task_launch") if isinstance(steps.get("first_task_launch"), dict) else {}
    if state == "first_task_launch" and task_step.get("status") == "skipped":
        return {
            "kind": "first_task_nudge",
            "dismissed": dismissed,
            "reason": "skipped_first_task",
        }
    if dismissed:
        return {
            "kind": "resume_onboarding",
            "dismissed": True,
            "reason": "paused",
        }
    return None


def demo_onboarding_state(app_version: str = "") -> dict:
    """Return a canned read-only demo state without touching disk."""
    state = default_onboarding_state()
    state["state"] = "welcome"
    state["install_profile"] = "fresh"
    state["detected_app_version"] = app_version or "demo"
    state["detected_at"] = _now_iso()
    state["updated_at"] = state["detected_at"]
    return state


def detect_and_load_onboarding(
    *,
    srv=None,
    state_path=None,
    persist: bool = True,
) -> dict:
    """Load existing onboarding state or perform conservative write-once detection (spec §5.1)."""
    target = _resolve_onboarding_path(state_path)
    app_version = _read_app_version_from_srv(srv)
    with _ONBOARDING_LOCK:
        existing = _read_json_file(target)
        if existing is not None:
            raw_ver = existing.get("version")
            try:
                ver = int(raw_ver) if raw_ver is not None else 0
            except (TypeError, ValueError):
                ver = 0
            if ver == ONBOARDING_SCHEMA_VERSION:
                return _normalize_loaded_v1(existing, app_version=app_version)
            if ver > ONBOARDING_SCHEMA_VERSION:
                # Newer schema: read-only degrade, never overwrite.
                return copy.deepcopy(existing)
            migrated = _forward_migrate(existing, app_version=app_version)
            if persist:
                _projects._atomic_write_json(target, migrated)
            return copy.deepcopy(migrated)

        projects_n, sessions_n, handle = _count_existing_artifacts(srv=srv)
        record = default_onboarding_state()
        now = _now_iso()
        if projects_n == 0 and sessions_n == 0 and not handle:
            record["install_profile"] = "fresh"
            record["state"] = "not_started"
        elif handle:
            record["install_profile"] = "existing_complete"
            record["state"] = "migrated_complete"
        else:
            record["install_profile"] = "existing_missing_den_lead"
            record["state"] = "recovery_missing_den_lead"
        record["detected_app_version"] = app_version
        record["detected_at"] = now
        record["updated_at"] = now
        if persist:
            _projects._atomic_write_json(target, record)
        return copy.deepcopy(record)


def _validate_tour_runs(tour_runs) -> list[dict]:
    if not isinstance(tour_runs, list):
        raise ValueError("tour_runs must be a list")
    cleaned: list[dict] = []
    for item in tour_runs:
        if not isinstance(item, dict):
            raise ValueError("each entry in tour_runs must be an object")
        cleaned.append(copy.deepcopy(item))
    return cleaned[-MAX_TOUR_RUNS:]


def patch_onboarding_state(
    payload: dict,
    *,
    srv=None,
    state_path=None,
) -> dict:
    """Validate and merge-persist onboarding fields atomically (spec §4.2, §4.4, §4.5, D-1)."""
    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")

    target = _resolve_onboarding_path(state_path)
    with _ONBOARDING_LOCK:
        record = detect_and_load_onboarding(srv=srv, state_path=target, persist=True)
        try:
            current_ver = int(record.get("version") or 0)
        except (TypeError, ValueError):
            current_ver = 0
        if current_ver > ONBOARDING_SCHEMA_VERSION:
            raise ValueError(
                f"onboarding state version {current_ver} is newer than supported "
                f"version {ONBOARDING_SCHEMA_VERSION}; refusing write"
            )

        step_id = payload.get("step")
        if step_id is not None:
            step_id = str(step_id).strip()
            if step_id not in STEP_ALLOWED_KEYS:
                raise ValueError(f"unknown onboarding step: {step_id!r}")
            allowed_for_payload = TOP_LEVEL_CONTROL_KEYS | STEP_ALLOWED_KEYS[step_id]
        else:
            allowed_for_payload = TOP_LEVEL_CONTROL_KEYS

        unknown_keys = sorted(set(payload.keys()) - allowed_for_payload)
        if unknown_keys:
            raise ValueError(f"unknown key(s) in onboarding patch: {', '.join(unknown_keys)}")

        now = _now_iso()

        if "mode" in payload:
            mode = str(payload.get("mode") or "").strip()
            if mode not in VALID_MODES:
                raise ValueError(f"invalid mode: {mode!r}")
            record["mode"] = mode

        if "dismissed" in payload:
            if not isinstance(payload["dismissed"], bool):
                raise ValueError("dismissed must be a boolean")
            record["dismissed"] = payload["dismissed"]

        if "tour_runs" in payload:
            record["tour_runs"] = _validate_tour_runs(payload["tour_runs"])

        if step_id is not None:
            steps = record.setdefault("steps", copy.deepcopy(default_onboarding_state()["steps"]))
            step_rec = steps.setdefault(step_id, copy.deepcopy(default_onboarding_state()["steps"][step_id]))
            for key in STEP_ALLOWED_KEYS[step_id]:
                if key not in payload:
                    continue
                val = payload[key]
                if key == "status":
                    status_str = str(val or "").strip()
                    if status_str not in VALID_STEP_STATUSES:
                        raise ValueError(f"invalid step status: {status_str!r}")
                    if status_str == "skipped" and step_id not in SKIPPABLE_STEPS:
                        raise ValueError(f"step {step_id!r} cannot be skipped")
                    step_rec["status"] = status_str
                    if status_str == "in_progress" and not step_rec.get("entered_at"):
                        step_rec["entered_at"] = now
                    elif status_str == "done" and not step_rec.get("completed_at"):
                        step_rec["completed_at"] = now
                elif key == "attempts":
                    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                        raise ValueError("attempts must be a non-negative integer")
                    step_rec["attempts"] = min(val, MAX_STEP_ATTEMPTS)
                else:
                    step_rec[key] = "" if val is None else str(val)
            if step_id == "first_project_pack":
                ck = str(step_rec.get("client_key") or "").strip()
                if ck and not str(step_rec.get("project_slug") or "").strip() and "project_slug" not in payload:
                    step_rec["project_slug"] = make_project_slug(ck)

        if "state" in payload:
            current_state = str(record.get("state") or "not_started")
            new_state = str(payload.get("state") or "").strip()
            if new_state not in VALID_STATES:
                raise ValueError(f"invalid onboarding state: {new_state!r}")
            allowed_next = ALLOWED_TRANSITIONS.get(current_state, set())
            if new_state not in allowed_next:
                raise ValueError(f"invalid state transition: {current_state} -> {new_state}")
            if new_state == "celebration_complete":
                steps = record.get("steps") or {}
                task_status = str((steps.get("first_task_launch") or {}).get("status") or "")
                if task_status != "done":
                    raise ValueError(
                        "celebration_complete requires first_task_launch status 'done' (D-1)"
                    )
                for req_step in ("den_lead_setup", "first_project_pack"):
                    if str((steps.get(req_step) or {}).get("status") or "") == "skipped":
                        raise ValueError(f"{req_step} cannot be skipped before celebration_complete")
            record["state"] = new_state

        record["updated_at"] = now
        _projects._atomic_write_json(target, record)
        return copy.deepcopy(record)


# ---------------------------------------------------------------------------
# Reconciliation helpers (spec §4.4.2, BE-10)
# ---------------------------------------------------------------------------


def reconcile_den_lead_step(step_state: dict, den_lead: dict | None) -> dict:
    """Plan adoption vs reuse-safe launch for ``den_lead_setup``."""
    step = step_state if isinstance(step_state, dict) else {}
    dl = den_lead if isinstance(den_lead, dict) else {}
    recorded_handle = str(step.get("alpha_handle") or "").strip()
    live_handle = str(dl.get("alpha_handle") or "").strip()
    seat_status = str(dl.get("seat_status") or "offline").strip().lower()
    live_thread = str(dl.get("thread_id") or "").strip()

    if recorded_handle and live_handle and recorded_handle != live_handle:
        return {
            "action": "confirm_persona_change",
            "alpha_handle": recorded_handle,
            "live_alpha_handle": live_handle,
            "thread_id": live_thread,
            "force_new": False,
        }
    if live_handle and (not recorded_handle or recorded_handle == live_handle):
        if seat_status != "offline":
            return {
                "action": "adopt",
                "alpha_handle": live_handle,
                "thread_id": live_thread,
                "force_new": False,
            }
        return {
            "action": "launch",
            "alpha_handle": live_handle,
            "thread_id": live_thread,
            "force_new": False,
        }
    return {
        "action": "launch",
        "alpha_handle": recorded_handle,
        "thread_id": "",
        "force_new": False,
    }


def reconcile_project_step(step_state: dict, projects: list | None) -> dict:
    """Match an existing project by deterministic requested slug or actual created slug (G6)."""
    step = step_state if isinstance(step_state, dict) else {}
    candidates: set[str] = set()
    for key in ("project_slug", "created_project_slug"):
        val = str(step.get(key) or "").strip().lower()
        if val:
            candidates.add(val)
    ck = str(step.get("client_key") or "").strip()
    if ck:
        candidates.add(make_project_slug(ck))

    for proj in (projects or []):
        if not isinstance(proj, dict):
            continue
        slug = str(proj.get("slug") or "").strip().lower()
        if slug and slug in candidates:
            packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
            pack_id = ""
            if packs and isinstance(packs[0], dict):
                pack_id = str(packs[0].get("id") or packs[0].get("pack_id") or "").strip()
            return {
                "action": "adopt",
                "project_id": str(proj.get("id") or "").strip(),
                "pack_id": pack_id,
                "project_slug": slug,
            }
    return {
        "action": "create",
        "project_id": "",
        "pack_id": "",
        "project_slug": make_project_slug(ck) if ck else str(step.get("project_slug") or "").strip(),
    }


def reconcile_task_step(
    step_state: dict,
    beads: list | None,
    sessions: list | None,
) -> dict:
    """Match bead by title + ``[first-run:<client_key>]`` fingerprint and session by bead id."""
    step = step_state if isinstance(step_state, dict) else {}
    ck = str(step.get("client_key") or "").strip()
    title = str(step.get("bead_title") or "").strip()
    fingerprint = f"[first-run:{ck}]" if ck else ""

    matched_bead_id = str(step.get("bead_id") or "").strip()
    if not matched_bead_id and title and fingerprint:
        for bead in (beads or []):
            if not isinstance(bead, dict):
                continue
            b_title = str(bead.get("title") or "").strip()
            b_desc = str(bead.get("description") or "")
            if b_title == title and fingerprint in b_desc:
                matched_bead_id = str(bead.get("id") or "").strip()
                break

    if not matched_bead_id:
        return {"action": "create_bead", "bead_id": "", "launched_thread_id": ""}

    matched_thread = str(step.get("launched_thread_id") or "").strip()
    if not matched_thread:
        for sess in (sessions or []):
            if not isinstance(sess, dict):
                continue
            label = str(sess.get("label") or "")
            if matched_bead_id in label:
                matched_thread = str(sess.get("id") or sess.get("thread_id") or "").strip()
                break

    if matched_thread:
        return {
            "action": "adopt_all",
            "bead_id": matched_bead_id,
            "launched_thread_id": matched_thread,
        }
    return {"action": "launch_run", "bead_id": matched_bead_id, "launched_thread_id": ""}


# ---------------------------------------------------------------------------
# HTTP route handlers (thin server.py delegation)
# ---------------------------------------------------------------------------


def handle_get_onboarding(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Handle ``GET /api/onboarding`` (read-only, open to valid callers, demo-safe)."""
    if not _is_onboarding_path(parts):
        return False
    if getattr(srv, "DEMO_MODE", False):
        state = demo_onboarding_state(_read_app_version_from_srv(srv))
        handler._json(200, {"ok": True, "demo": True, **state, "nudge": compute_nudge(state)})
        return True
    try:
        state = detect_and_load_onboarding(srv=srv)
    except (ValueError, OSError) as exc:
        handler._json(500, {"ok": False, "error": str(exc), "code": "onboarding_load_failed"})
        return True
    handler._json(200, {"ok": True, **state, "nudge": compute_nudge(state)})
    return True


_GENDER_TO_PRONOUNS_MAP = {
    "male": "he/him",
    "female": "she/her",
    "neutral": "they/them",
}


def _resolve_den_lead_pfp_profile(handle: str, *, srv=None) -> dict:
    """Best-effort forged-profile lookup for the Den Lead portrait cues (wp-gwn.1).

    Reads the roster record the Welcome Forge registered through
    ``POST /api/alphas`` when a council is reachable; falls back to a minimal
    name-derived stand-in so the portrait job still queues with cues (the
    avatar pipeline fills the rest). Pre-existing roster records that only
    persist ``gender`` have ``pronouns`` inferred cleanly. Never raises.
    """
    rec: dict = {}
    council = getattr(srv, "_council", None)
    if council is not None:
        try:
            found = council.find_alpha(handle)
            if isinstance(found, dict):
                rec = found
        except Exception:
            rec = {}
    raw_traits = rec.get("traits")
    if not isinstance(raw_traits, list):
        raw_traits = []
    gender = str(rec.get("gender") or "").strip().lower()
    pronouns = str(rec.get("pronouns") or "").strip()
    if not pronouns and gender in _GENDER_TO_PRONOUNS_MAP:
        pronouns = _GENDER_TO_PRONOUNS_MAP[gender]
    return {
        "name": str(rec.get("name") or "").strip() or handle.capitalize(),
        "pronouns": pronouns,
        "gender": gender,
        "traits": [str(t).strip() for t in raw_traits if str(t).strip()],
        "emoji": str(rec.get("emoji") or "").strip(),
    }


def _maybe_enqueue_den_lead_pfp(body: dict, updated: dict, *, srv=None) -> dict | None:
    """Queue the async Den Lead portrait when a PATCH completes ``den_lead_setup``.

    wp-gwn.1: the Welcome Forge submits the Den Lead's name/pronouns/traits
    through ``POST /api/alphas`` plus this PATCH; the ``pfp.generate`` render
    is enqueued here, non-blocking on the Core SQLite WAL runner, and reported
    as ``pfp_job`` on the response so the frontend can watch it live. Any
    failure degrades to a ``skipped`` ``pfp_job`` (pronoun-emoji fallback) —
    Den Lead creation and the Shift 1 redirect are never blocked.
    """
    if not isinstance(body, dict) or str(body.get("step") or "").strip() != "den_lead_setup":
        return None
    steps = (updated or {}).get("steps") if isinstance(updated, dict) else None
    step_rec = steps.get("den_lead_setup") if isinstance(steps, dict) else None
    if not isinstance(step_rec, dict) or str(step_rec.get("status") or "") != "done":
        return None
    handle = str(body.get("alpha_handle") or step_rec.get("alpha_handle") or "").strip()
    if not handle:
        return None
    try:
        profile = _resolve_den_lead_pfp_profile(handle, srv=srv)
        return _forge.enqueue_den_lead_pfp_job(profile, handle=handle, srv=srv)
    except Exception:
        return None


def handle_patch_onboarding(handler, path: str, parts: list, *, srv=None) -> bool:
    """Handle ``PATCH /api/onboarding`` (Human/CEO only, demo mode 403)."""
    if not _is_onboarding_path(parts):
        return False
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "error": "Onboarding state is read-only in demo mode",
            "code": "demo_mode",
        })
        return True
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Updating onboarding state is restricted to Human/CEO",
        drain_body=True,
    )
    if caller is None:
        return True
    try:
        body = handler._read_json_body(max_bytes=_PATCH_MAX_BYTES)
    except (ValueError, UnicodeDecodeError):
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
        return True
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "JSON body must be an object", "code": "invalid_body"})
        return True
    try:
        updated = patch_onboarding_state(body, srv=srv)
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_onboarding_patch"})
        return True
    # wp-gwn.1: completing den_lead_setup queues the Den Lead's async portrait
    # render; the descriptor rides along as ``pfp_job`` (never a failure path).
    pfp_job = _maybe_enqueue_den_lead_pfp(body, updated, srv=srv)
    response: dict = {"ok": True, **updated, "nudge": compute_nudge(updated)}
    if pfp_job:
        response["pfp_job"] = pfp_job
    handler._json(200, response)
    return True
