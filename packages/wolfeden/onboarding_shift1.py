"""Den Lead Shift 1 guided onboarding, skip controls & Shift 2 rotation (wp-gwn.2).

Stdlib-only helper module kept cleanly outside the frozen ``server.py`` and
``index.html`` monoliths. Mirrors ``onboarding_deps.py`` (no ``server`` import;
``srv`` passed lazily).

Endpoints (wired into ``server.py`` on merge — zero route literals here):
    GET  /api/onboarding/shift1          -> state, stage catalog & prompt preview (no-store)
    POST /api/onboarding/shift1/command  -> /skip-one, /skip, complete_stage, rotate_to_shift2
"""

from __future__ import annotations

import copy
import json
import re

import onboarding as _onboarding
import onboarding_deps as _onboarding_deps
import onboarding_forge as _onboarding_forge
import projects as _projects

__all__ = [
    "SHIFT1_SCHEMA",
    "SHIFT2_SCHEMA",
    "SHIFT1_STAGES",
    "SHIFT1_STAGE_IDS",
    "SHIFT1_PROMPT_MARKER",
    "parse_shift1_command",
    "get_shift1_state",
    "apply_shift1_command",
    "complete_shift1_stage",
    "build_shift1_system_prompt",
    "build_shift2_rotation_handoff",
    "handle_get_shift1_state",
    "handle_post_shift1_action",
]

SHIFT1_SCHEMA = "wolfeden-onboarding-shift1.v1"
SHIFT2_SCHEMA = "wolfeden-shift2-handoff.v1"
SHIFT1_PROMPT_MARKER = "[Den Lead Shift 1 Guided Onboarding]"
_BODY_MAX_BYTES = 32_768
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
_VALID_STAGE_STATUSES = ("pending", "done", "skipped")
_FINISHED_STATUSES = ("done", "skipped")

_COMMAND_RE = re.compile(r"^(/skip-one|/skip)(?:\s+(.*))?$", re.IGNORECASE)
_ALL_FLAG_RE = re.compile(r"^--all(?:\s+|$)", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

SHIFT1_STAGES: tuple[dict[str, object], ...] = (
    {
        "id": "dependencies",
        "title": "Live Dependency Readiness",
        "summary": (
            "Review the live dependency readiness table with install guidance "
            "and explicit skip-consequence warnings."
        ),
        "optional_dives": (),
    },
    {
        "id": "hardware_budget",
        "title": "Hardware & API Budget Discovery",
        "summary": (
            "Capture your compute mix (local GPU, unified-memory Mac, or cloud APIs) "
            "plus weekly and monthly spend caps."
        ),
        "optional_dives": (),
    },
    {
        "id": "first_project_pack",
        "title": "First Project, Lead Alpha & Project Pack",
        "summary": (
            "Create your first project, assign its Project Lead Alpha, and configure "
            "its Project Pack — clarifying Global defaults vs Project Pack overrides."
        ),
        "optional_dives": (),
    },
    {
        "id": "settings_tour",
        "title": "Remaining Settings Tour",
        "summary": (
            "Walk through remaining WolfeDen settings with optional power-user dives "
            "before retiring Shift 1."
        ),
        "optional_dives": (
            "Pulse checkpoints",
            "Skills & Standing Rules",
            "Plugins",
            "Fleet guardrails",
        ),
    },
)

SHIFT1_STAGE_IDS: tuple[str, ...] = tuple(str(stage["id"]) for stage in SHIFT1_STAGES)
_STAGE_BY_ID: dict[str, dict[str, object]] = {str(stage["id"]): stage for stage in SHIFT1_STAGES}


def _is_shift1_get_path(parts: list) -> bool:
    return list(parts) == ["api", "onboarding", "shift1"]


def _is_shift1_command_path(parts: list) -> bool:
    return list(parts) == ["api", "onboarding", "shift1", "command"]


def _clone_stages_catalog() -> list[dict[str, object]]:
    return [
        {
            "id": str(stage["id"]),
            "title": str(stage["title"]),
            "summary": str(stage["summary"]),
            "optional_dives": list(stage.get("optional_dives") or ()),
        }
        for stage in SHIFT1_STAGES
    ]


def _default_shift1_state() -> dict[str, object]:
    return {
        "shift_number": 1,
        "current_stage": SHIFT1_STAGE_IDS[0],
        "stages": {
            stage_id: {"status": "pending", "updated_at": "", "reason": ""}
            for stage_id in SHIFT1_STAGE_IDS
        },
        "user_preferences": {},
        "shift1_complete": False,
        "ready_for_shift2": False,
        "retired": False,
        "retired_at": "",
        "skipped_stages": [],
        "history": [],
    }


def _normalize_profile(profile: dict | None) -> dict[str, object]:
    raw = profile if isinstance(profile, dict) else {}
    name = str(raw.get("name") or _onboarding_forge.DEFAULT_DEN_LEAD_NAME).strip()
    if not name:
        name = _onboarding_forge.DEFAULT_DEN_LEAD_NAME
    pronouns = str(raw.get("pronouns") or "he/him").strip().lower()
    if pronouns not in _onboarding_forge.PRONOUN_EMOJI_MAP:
        pronouns = "he/him"
    emoji = str(raw.get("emoji") or _onboarding_forge.pronoun_to_emoji(pronouns)).strip()
    if not emoji:
        emoji = _onboarding_forge.pronoun_to_emoji(pronouns)
    raw_traits = raw.get("traits")
    traits: list[str] = []
    if isinstance(raw_traits, (list, tuple)):
        traits = [str(item).strip() for item in raw_traits if str(item).strip()]
    elif isinstance(raw_traits, str):
        traits = [item.strip() for item in raw_traits.split(",") if item.strip()]
    return {
        "name": name,
        "pronouns": pronouns,
        "emoji": emoji,
        "traits": traits,
    }


def _load_record(state_path=None) -> tuple[dict, bool]:
    target = _onboarding._resolve_onboarding_path(state_path=state_path)
    existing = _onboarding._read_json_file(target)
    if existing is None:
        return {}, False
    return copy.deepcopy(existing), True


def _recompute_derived(shift1: dict[str, object]) -> None:
    stages = shift1["stages"]
    assert isinstance(stages, dict)
    skipped = [
        stage_id
        for stage_id in SHIFT1_STAGE_IDS
        if str(stages[stage_id].get("status")) == "skipped"
    ]
    shift1["skipped_stages"] = skipped

    next_stage = None
    for stage_id in SHIFT1_STAGE_IDS:
        if str(stages[stage_id].get("status")) not in _FINISHED_STATUSES:
            next_stage = stage_id
            break

    if shift1.get("retired") is True:
        shift1["current_stage"] = None
        shift1["shift1_complete"] = True
        shift1["ready_for_shift2"] = True
        shift1["shift_number"] = 2
        return

    shift1["current_stage"] = next_stage
    if next_stage is None:
        shift1["shift1_complete"] = True
        shift1["ready_for_shift2"] = True
    else:
        shift1["shift1_complete"] = False
        shift1["ready_for_shift2"] = False


def _normalize_shift1_state(raw: object) -> dict[str, object]:
    base = _default_shift1_state()
    if not isinstance(raw, dict):
        return base

    raw_stages = raw.get("stages")
    if isinstance(raw_stages, dict):
        for stage_id in SHIFT1_STAGE_IDS:
            entry = raw_stages.get(stage_id)
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status") or "pending").strip().lower()
            if status not in _VALID_STAGE_STATUSES:
                status = "pending"
            base["stages"][stage_id] = {
                "status": status,
                "updated_at": str(entry.get("updated_at") or "").strip(),
                "reason": str(entry.get("reason") or "").strip(),
            }

    prefs = raw.get("user_preferences")
    if isinstance(prefs, dict):
        base["user_preferences"] = copy.deepcopy(prefs)

    history = raw.get("history")
    if isinstance(history, list):
        base["history"] = [copy.deepcopy(item) for item in history if isinstance(item, dict)]

    base["retired"] = raw.get("retired") is True
    base["retired_at"] = str(raw.get("retired_at") or "").strip()
    try:
        shift_num = int(raw.get("shift_number") or 1)
    except (TypeError, ValueError):
        shift_num = 1
    base["shift_number"] = 2 if (base["retired"] or shift_num >= 2) else 1

    _recompute_derived(base)
    return base


def _deep_merge_dicts(base: dict, updates: dict) -> dict:
    merged = copy.deepcopy(base)
    for key, val in updates.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("preference keys must be non-empty strings")
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _validate_preferences(preferences: object) -> dict:
    if preferences is None:
        return {}
    if not isinstance(preferences, dict):
        raise ValueError("preferences must be a JSON object")
    try:
        roundtrip = json.loads(json.dumps(preferences))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"preferences must be JSON-serializable: {exc}") from exc
    if not isinstance(roundtrip, dict):
        raise ValueError("preferences must be a JSON object")
    return roundtrip


def _sanitize_reason(reason: object) -> str:
    if reason is None:
        return ""
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    cleaned = _CONTROL_CHAR_RE.sub(" ", reason).strip()
    return cleaned[:240]


def _extract_skipped_dependencies(record: dict) -> dict[str, dict[str, str]]:
    raw = record.get("skipped_dependencies")
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for dep_id, meta in raw.items():
        if not isinstance(dep_id, str) or not isinstance(meta, dict):
            continue
        cleaned[dep_id] = {
            "skipped_at": str(meta.get("skipped_at") or "").strip(),
            "consequence": str(meta.get("consequence") or "").strip(),
        }
    return cleaned


def _format_deps_table_lines(deps_snapshot: dict | None) -> list[str]:
    if not isinstance(deps_snapshot, dict):
        return ["- Dependency status unavailable; run the live probe before continuing."]
    rows = deps_snapshot.get("dependencies")
    if not isinstance(rows, list) or not rows:
        return ["- No dependency rows returned."]

    lines: list[str] = [
        "| Dependency | Requirement | Status | Detected | Install Guidance / Skip Consequence |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("id") or "unknown").replace("|", "/")
        req = "required" if row.get("required") else "optional"
        status = str(row.get("status") or "missing").replace("|", "/")
        detected = str(row.get("detected_path") or "-").replace("|", "/")
        guidance = str(row.get("install_guidance") or "").replace("|", "/").strip()
        consequence = str(row.get("skip_consequence") or "").replace("|", "/").strip()
        if status == "installed":
            notes = "Ready."
        elif status == "skipped":
            notes = f"Skipped — warning: {consequence}" if consequence else "Skipped."
        else:
            parts = []
            if guidance:
                parts.append(f"Install: {guidance}")
            if consequence:
                parts.append(f"Skip warning: {consequence}")
            notes = " ".join(parts) or "Missing."
        lines.append(f"| {name} | {req} | {status} | {detected} | {notes} |")
    return lines


def parse_shift1_command(message: str) -> dict[str, object] | None:
    """Parse ``/skip-one`` or ``/skip`` control commands; ignore normal chat."""
    if not isinstance(message, str):
        return None
    stripped = message.strip()
    if not stripped:
        return None
    match = _COMMAND_RE.match(stripped)
    if not match:
        return None
    token = match.group(1).lower()
    rest = (match.group(2) or "").strip()
    if token == "/skip-one":
        return {
            "command": "skip_one",
            "raw": "/skip-one",
            "reason": _sanitize_reason(rest),
        }
    has_all_flag = bool(_ALL_FLAG_RE.match(rest))
    reason = _ALL_FLAG_RE.sub("", rest, count=1).strip() if has_all_flag else rest
    return {
        "command": "skip_all",
        "raw": "/skip",
        "all": True,
        "reason": _sanitize_reason(reason),
    }


def get_shift1_state(*, state_path=None) -> dict[str, object]:
    """Read and normalize the persisted ``shift1`` state without mutating disk."""
    with _onboarding._ONBOARDING_LOCK:
        record, _ = _load_record(state_path=state_path)
    return _normalize_shift1_state(record.get("shift1"))


def _resolve_command_dict(command: object) -> dict[str, object]:
    if isinstance(command, str):
        parsed = parse_shift1_command(command)
        if parsed is None:
            raise ValueError(f"unrecognized Shift 1 command: {command!r}")
        return parsed
    if isinstance(command, dict):
        cmd_name = str(command.get("command") or command.get("action") or "").strip().lower()
        if cmd_name.startswith("/"):
            parsed = parse_shift1_command(cmd_name + (" " + str(command.get("reason") or "") if command.get("reason") else ""))
            if parsed is None:
                raise ValueError(f"unrecognized Shift 1 command: {cmd_name!r}")
            return parsed
        if cmd_name in ("skip_one", "skip-one"):
            return {
                "command": "skip_one",
                "raw": "/skip-one",
                "reason": _sanitize_reason(command.get("reason")),
            }
        if cmd_name in ("skip_all", "skip-all", "skip"):
            return {
                "command": "skip_all",
                "raw": "/skip",
                "all": True,
                "reason": _sanitize_reason(command.get("reason")),
            }
    raise ValueError("command must be '/skip-one', '/skip', or a parsed command dict")


def apply_shift1_command(command, *, state_path=None) -> dict[str, object]:
    """Apply ``/skip-one`` or ``/skip`` deterministically and persist atomically."""
    resolved = _resolve_command_dict(command)
    cmd_name = str(resolved["command"])
    reason = str(resolved.get("reason") or "")
    now = _onboarding._now_iso()
    target = _onboarding._resolve_onboarding_path(state_path=state_path)

    skipped_now: list[str] = []
    with _onboarding._ONBOARDING_LOCK:
        record, _ = _load_record(state_path=target)
        shift1 = _normalize_shift1_state(record.get("shift1"))
        stages = shift1["stages"]
        assert isinstance(stages, dict)

        if not shift1["retired"]:
            if cmd_name == "skip_one":
                current = shift1["current_stage"]
                if isinstance(current, str) and current in _STAGE_BY_ID:
                    stages[current] = {"status": "skipped", "updated_at": now, "reason": reason}
                    skipped_now.append(current)
                    history = shift1["history"]
                    assert isinstance(history, list)
                    history.append({
                        "event": "skip_one",
                        "stage_id": current,
                        "reason": reason,
                        "at": now,
                    })
            elif cmd_name == "skip_all":
                for stage_id in SHIFT1_STAGE_IDS:
                    if str(stages[stage_id].get("status")) not in _FINISHED_STATUSES:
                        stages[stage_id] = {"status": "skipped", "updated_at": now, "reason": reason}
                        skipped_now.append(stage_id)
                if not shift1["retired_at"]:
                    shift1["retired_at"] = now
                history = shift1["history"]
                assert isinstance(history, list)
                history.append({
                    "event": "skip_all",
                    "skipped_stages": list(skipped_now),
                    "reason": reason,
                    "at": now,
                })

            _recompute_derived(shift1)
            record["shift1"] = shift1
            record["updated_at"] = now
            _projects._atomic_write_json(target, record)

    return {
        "ok": True,
        "command": cmd_name,
        "skipped_stage_ids": skipped_now,
        "shift1": copy.deepcopy(shift1),
        "ready_for_shift2": bool(shift1["ready_for_shift2"]),
    }


def complete_shift1_stage(
    stage_id: str,
    *,
    preferences: dict | None = None,
    state_path=None,
) -> dict[str, object]:
    """Mark a Shift 1 stage ``done``, merge user preferences, and advance."""
    norm_stage = str(stage_id or "").strip()
    if norm_stage not in _STAGE_BY_ID:
        raise ValueError(f"unknown Shift 1 stage: {norm_stage!r}")
    clean_prefs = _validate_preferences(preferences)
    now = _onboarding._now_iso()
    target = _onboarding._resolve_onboarding_path(state_path=state_path)

    with _onboarding._ONBOARDING_LOCK:
        record, _ = _load_record(state_path=target)
        shift1 = _normalize_shift1_state(record.get("shift1"))
        stages = shift1["stages"]
        assert isinstance(stages, dict)

        if not shift1["retired"]:
            stages[norm_stage] = {"status": "done", "updated_at": now, "reason": ""}
            if clean_prefs:
                existing_prefs = shift1["user_preferences"]
                assert isinstance(existing_prefs, dict)
                shift1["user_preferences"] = _deep_merge_dicts(existing_prefs, clean_prefs)
            history = shift1["history"]
            assert isinstance(history, list)
            history.append({
                "event": "complete_stage",
                "stage_id": norm_stage,
                "at": now,
            })
            _recompute_derived(shift1)
            record["shift1"] = shift1
            record["updated_at"] = now
            _projects._atomic_write_json(target, record)

    return {
        "ok": True,
        "stage_id": norm_stage,
        "shift1": copy.deepcopy(shift1),
        "ready_for_shift2": bool(shift1["ready_for_shift2"]),
    }


def build_shift1_system_prompt(
    profile: dict | None,
    deps_snapshot: dict | None = None,
    state: dict | None = None,
) -> str:
    """Render the one-time personalized Den Lead Shift 1 guided onboarding prompt."""
    lead = _normalize_profile(profile)
    shift1 = _normalize_shift1_state(state)
    deps = deps_snapshot if isinstance(deps_snapshot, dict) else _onboarding_deps.probe_dependencies()

    traits_str = ", ".join(lead["traits"]) if lead["traits"] else "calm, high-agency, clear"
    stage_status_map = shift1["stages"] if isinstance(shift1.get("stages"), dict) else {}
    current_stage = shift1.get("current_stage") or "complete"

    lines: list[str] = [
        SHIFT1_PROMPT_MARKER,
        f"You are {lead['emoji']} {lead['name']} ({lead['pronouns']}), the user's new Den Lead in WolfeDen.",
        f"Personality traits: {traits_str}.",
        "",
        "This is your one-time Shift 1 guided onboarding session. Walk the user warmly and crisply "
        "through each stage in order, retiring this onboarding prompt permanently when Shift 1 rotates to Shift 2.",
        f"Current stage: {current_stage}.",
        "",
        "## Live Dependency Readiness Table",
    ]
    lines.extend(_format_deps_table_lines(deps))
    lines.extend([
        "",
        "Dependency rule: NEVER skip a missing or optional dependency silently. "
        "Before recording any dependency skip, present its exact skip consequence warning "
        "and obtain the user's explicit consequence acknowledgment.",
        "",
        "## Guided Shift 1 Stages",
    ])

    for idx, stage in enumerate(SHIFT1_STAGES, start=1):
        stage_id = str(stage["id"])
        status = str((stage_status_map.get(stage_id) or {}).get("status") or "pending")
        marker = " (current)" if stage_id == current_stage else ""
        lines.append(f"{idx}. **{stage['title']}** (`{stage_id}`) — [{status}]{marker}: {stage['summary']}")
        if stage_id == "first_project_pack":
            lines.append(
                "   - Explain **Global vs Project Pack settings** explicitly: Global settings apply "
                "Den-wide defaults, while each Project Pack inherits Global defaults and can override "
                "per-project settings (model stack, concurrency, skills, and workflow rules) without "
                "affecting other projects."
            )
        dives = stage.get("optional_dives") or ()
        if dives:
            lines.append("   - Optional power-user dives: " + ", ".join(str(d) for d in dives) + ".")

    lines.extend([
        "",
        "## User Skip Controls",
        "- `/skip-one`: Skip the current stage only and advance cleanly to the next stage.",
        "- `/skip`: Skip all remaining Shift 1 stages immediately and trigger rotation to Shift 2.",
        "",
        "When all 4 stages are done or skipped, summarize the captured preferences and rotate cleanly "
        "to Shift 2 with a fresh, normal Den Lead prompt.",
    ])
    return "\n".join(lines)


def _format_preference_value(val: object) -> str:
    if isinstance(val, dict):
        return json.dumps(val, sort_keys=True)
    if isinstance(val, (list, tuple)):
        return ", ".join(str(item) for item in val)
    return str(val)


def build_shift2_rotation_handoff(profile: dict | None, *, state_path=None) -> dict[str, object]:
    """Retire Shift 1 idempotently and return a clean Shift 2 Den Lead prompt & manifest."""
    lead = _normalize_profile(profile)
    now = _onboarding._now_iso()
    target = _onboarding._resolve_onboarding_path(state_path=state_path)

    with _onboarding._ONBOARDING_LOCK:
        record, _ = _load_record(state_path=target)
        shift1 = _normalize_shift1_state(record.get("shift1"))
        already_retired = shift1["retired"] is True
        shift1["retired"] = True
        if not shift1["retired_at"]:
            shift1["retired_at"] = now
        shift1["shift_number"] = 2
        _recompute_derived(shift1)
        if not already_retired or record.get("shift1") != shift1:
            record["shift1"] = shift1
            record["updated_at"] = now
            _projects._atomic_write_json(target, record)
        skipped_deps = _extract_skipped_dependencies(record)

    raw_prefs = shift1["user_preferences"] if isinstance(shift1["user_preferences"], dict) else {}
    hydrated_prefs: dict[str, object] = copy.deepcopy(raw_prefs)
    hydrated_prefs.setdefault("budget", {})
    hydrated_prefs.setdefault("hardware", {})
    hydrated_prefs.setdefault("first_project", {})
    hydrated_prefs["skipped_dependencies"] = sorted(skipped_deps.keys())
    hydrated_prefs["traits"] = list(lead["traits"])

    stages = shift1["stages"] if isinstance(shift1["stages"], dict) else {}
    completed_stages = [
        stage_id for stage_id in SHIFT1_STAGE_IDS if str(stages[stage_id].get("status")) == "done"
    ]
    skipped_stages = list(shift1["skipped_stages"]) if isinstance(shift1["skipped_stages"], list) else []

    traits_str = ", ".join(lead["traits"]) if lead["traits"] else "calm, high-agency, clear"
    prompt_lines: list[str] = [
        f"You are {lead['emoji']} {lead['name']} ({lead['pronouns']}), the Den Lead in WolfeDen (Shift {shift1['shift_number']}).",
        f"Personality traits: {traits_str}.",
        "",
        "Coordinate projects, protect pack capacity, keep durable tasks current, and give concise, "
        "candid status updates.",
        "",
        "## Hydrated Operator Context",
    ]
    if hydrated_prefs.get("hardware"):
        prompt_lines.append(f"- Hardware posture: {_format_preference_value(hydrated_prefs['hardware'])}")
    if hydrated_prefs.get("budget"):
        prompt_lines.append(f"- Budget caps: {_format_preference_value(hydrated_prefs['budget'])}")
    if hydrated_prefs.get("first_project"):
        prompt_lines.append(f"- First project context: {_format_preference_value(hydrated_prefs['first_project'])}")
    if hydrated_prefs["skipped_dependencies"]:
        prompt_lines.append(
            "- Intentionally skipped dependencies (do not nag): "
            + ", ".join(hydrated_prefs["skipped_dependencies"])
        )
    extra_keys = sorted(
        k for k in raw_prefs.keys() if k not in ("budget", "hardware", "first_project")
    )
    for key in extra_keys:
        prompt_lines.append(f"- {key}: {_format_preference_value(raw_prefs[key])}")

    manifest: dict[str, object] = {
        "schema": SHIFT2_SCHEMA,
        "shift_number": 2,
        "retired_shift1": True,
        "retired_at": str(shift1["retired_at"]),
        "den_lead": lead,
        "preferences": hydrated_prefs,
        "completed_stages": completed_stages,
        "skipped_stages": skipped_stages,
    }

    return {
        "ok": True,
        "schema": SHIFT2_SCHEMA,
        "shift_number": 2,
        "shift1_retired": True,
        "retired_at": str(shift1["retired_at"]),
        "shift2_system_prompt": "\n".join(prompt_lines),
        "handoff_manifest": manifest,
        "shift1": copy.deepcopy(shift1),
    }


def handle_get_shift1_state(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Handle ``GET /api/onboarding/shift1`` with ``Cache-Control: no-store``."""
    if not _is_shift1_get_path(parts):
        return False
    try:
        shift1 = get_shift1_state()
        profile = None
        if srv is not None:
            raw_dl = getattr(srv, "DEN_LEAD", None)
            if isinstance(raw_dl, dict):
                profile = raw_dl
        if shift1.get("retired") is True:
            prompt_preview = ""
        else:
            deps = _onboarding_deps.probe_dependencies()
            prompt_preview = build_shift1_system_prompt(profile, deps_snapshot=deps, state=shift1)
    except (OSError, ValueError) as exc:
        handler._json(
            500,
            {"ok": False, "error": str(exc), "code": "onboarding_shift1_load_failed"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    handler._json(
        200,
        {
            "ok": True,
            "schema": SHIFT1_SCHEMA,
            "shift1": shift1,
            "stages": _clone_stages_catalog(),
            "prompt_preview": prompt_preview,
        },
        extra_headers=_NO_STORE_HEADERS,
    )
    return True


def handle_post_shift1_action(handler, path: str, parts: list, *, srv=None) -> bool:
    """Handle ``POST /api/onboarding/shift1/command`` (authenticated callers only)."""
    if not _is_shift1_command_path(parts):
        return False
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(
            403,
            {
                "ok": False,
                "error": "Shift 1 onboarding state is read-only in demo mode",
                "code": "demo_mode",
            },
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True

    try:
        body = handler._read_json_body(max_bytes=_BODY_MAX_BYTES)
    except (ValueError, UnicodeDecodeError):
        handler._json(
            400,
            {"ok": False, "error": "invalid JSON body", "code": "invalid_body"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True
    if not isinstance(body, dict):
        handler._json(
            400,
            {"ok": False, "error": "JSON body must be an object", "code": "invalid_body"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    action = str(body.get("action") or body.get("command") or "").strip().lower()
    raw_message = body.get("message")

    try:
        if action == "complete_stage":
            result = complete_shift1_stage(
                str(body.get("stage_id") or ""),
                preferences=body.get("preferences"),
            )
        elif action == "rotate_to_shift2":
            profile = body.get("profile")
            if profile is None and srv is not None:
                raw_dl = getattr(srv, "DEN_LEAD", None)
                if isinstance(raw_dl, dict):
                    profile = raw_dl
            result = build_shift2_rotation_handoff(profile)
        elif isinstance(raw_message, str) and raw_message.strip():
            parsed = parse_shift1_command(raw_message)
            if parsed is None:
                raise ValueError(f"unrecognized Shift 1 command: {raw_message!r}")
            result = apply_shift1_command(parsed)
        elif action:
            result = apply_shift1_command(
                {"command": action, "reason": body.get("reason")}
            )
        else:
            raise ValueError("action, command, or message is required")
    except ValueError as exc:
        handler._json(
            400,
            {"ok": False, "error": str(exc), "code": "invalid_shift1_command"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True
    except (OSError, RuntimeError) as exc:
        handler._json(
            500,
            {"ok": False, "error": str(exc), "code": "onboarding_shift1_save_failed"},
            extra_headers=_NO_STORE_HEADERS,
        )
        return True

    handler._json(200, result, extra_headers=_NO_STORE_HEADERS)
    return True
