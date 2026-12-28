"""Disabling a global Model Stack must never leave anything pinned to it (wp-4y0.62).

A global Model Stack profile (``~/.claude/wolfeden-profiles.json``) can be
switched off with ``"enabled": false``. Before this module existed the toggle
was inert for everything that had already been *pinned* to the stack:

* ``enabled_providers.<provider>`` stayed ``true``, so the provider still
  advertised itself as live;
* projects and Packs whose ``model_stack_id`` named the disabled stack kept
  launching and rotating their Alpha seat onto that stack's Alpha model, because
  ``server._resolve_project_alpha_model`` resolved the slot without ever asking
  whether the profile was enabled;
* the Den Lead seat was in the same position;
* and the toggle itself answered with no warning naming what it had just
  orphaned, and offered no one-click way to move those pins somewhere enabled.

This module is the single place that answers those questions, so every surface
(``GET``/``POST /api/profiles``, the seat-launch resolver, the Den Lead toggle)
agrees on one answer. It is deliberately stdlib-only and imports nothing from
``providers``/``projects``/``server``: the caller passes the store module and an
optional ``provider_for_model`` resolver in, which keeps the helpers pure and
free of an import cycle (``providers`` imports *this* module).

Design invariants:

* **Fail closed on a disabled stack.** :func:`is_stack_disabled` is true only
  when a profile for that stack id exists and its ``enabled`` is explicitly
  ``False`` — a missing profile is *not* "disabled", it is unknown, and unknown
  stacks keep the pre-existing behaviour (the caller's own fallback decides).
* **Deterministic recommendation.** The suggested replacement is always the
  active profile when it is enabled, else the first enabled profile in priority
  order, else nothing. Sorting never depends on dict iteration order of a caller
  payload.
* **Read-only.** :func:`find_projects_pinned_to_disabled_stacks` and
  :func:`resolve_enabled_fallback_stack` never write. Only
  :func:`cutover_disabled_stack_targets` mutates, only through the audited
  ``projects`` store functions (lock + atomic manifest/index write), and only
  onto a target stack that is positively enabled.
* **Best effort, always reported.** A cutover moves each pinned unit through the
  store's own update path and reports every failure in ``errors`` with ``ok``
  false — a partial cutover is visible, never silent.
"""

from __future__ import annotations

import copy

__all__ = [
    "MIGRATE_DISABLED_PATH",
    "append_disabled_stack_warnings",
    "cutover_disabled_stack_targets",
    "cutover_for_profile_save",
    "find_profile",
    "find_projects_pinned_to_disabled_stacks",
    "handle_post_migrate_disabled_stack",
    "is_stack_disabled",
    "recommended_stack_id",
    "resolve_alpha_slot_model",
    "resolve_enabled_fallback_stack",
    "sync_enabled_providers_for_profiles",
]

#: The one-click cutover route (Human/CEO only).
MIGRATE_DISABLED_PATH = "/api/profiles/migrate-disabled"

#: Project statuses whose pins are reported by
#: :func:`find_projects_pinned_to_disabled_stacks`. Only ``archived`` is
#: skipped: a paused or completed project still holds its stack pin.
_ARCHIVED_PROJECT_STATUS = "archived"


# --------------------------------------------------------------------------
# Small pure readers
# --------------------------------------------------------------------------


def _state_profiles(profiles_state) -> list:
    """The ``profiles`` list of a profiles state, or ``[]`` for junk input."""
    if not isinstance(profiles_state, dict):
        return []
    profiles = profiles_state.get("profiles")
    return profiles if isinstance(profiles, list) else []


def _profile_id(profile) -> str:
    if not isinstance(profile, dict):
        return ""
    return str(profile.get("id") or "").strip()


def _profile_enabled(profile) -> bool:
    """True unless a profile is *explicitly* disabled (``enabled is False``)."""
    if not isinstance(profile, dict):
        return False
    return profile.get("enabled", True) is not False


def _stack_of(record) -> str:
    """The ``model_stack_id`` of a project / pack / Den Lead record."""
    if not isinstance(record, dict):
        return ""
    return str(record.get("model_stack_id") or "").strip()


def _alpha_model_of(profile) -> str:
    if not isinstance(profile, dict):
        return ""
    slots = profile.get("slots")
    if not isinstance(slots, dict):
        return ""
    return str(slots.get("alpha") or "").strip()


def _is_archived_project(proj) -> bool:
    if not isinstance(proj, dict):
        return True
    return str(proj.get("status") or "active").strip().lower() == _ARCHIVED_PROJECT_STATUS


def find_profile(profiles_state, stack_id):
    """The profile record for ``stack_id``, or ``None``. Read-only."""
    want = str(stack_id or "").strip()
    if not want:
        return None
    for profile in _state_profiles(profiles_state):
        if _profile_id(profile) == want:
            return profile
    return None


def is_stack_disabled(stack_id, profiles_state) -> tuple:
    """``(True, profile)`` when ``stack_id`` is an explicitly disabled stack.

    ``(False, profile)`` when the stack exists and is enabled; ``(False, None)``
    when no profile carries that id (unknown stacks are not "disabled" — the
    caller keeps its own fallback). Read-only.
    """
    profile = find_profile(profiles_state, stack_id)
    if profile is None:
        return (False, None)
    if _profile_enabled(profile):
        return (False, profile)
    return (True, profile)


def resolve_enabled_fallback_stack(profiles_state, *, exclude_ids=()):
    """The stack to move onto: the enabled active profile, else the first enabled.

    ``exclude_ids`` skips stack ids the caller has already ruled out. Returns a
    deep copy of the profile record, or ``None`` when every candidate is
    disabled (the caller must then fail closed on its own terms). Read-only.
    """
    blocked = {str(x or "").strip() for x in (exclude_ids or ())}
    profiles = _state_profiles(profiles_state)
    active_id = ""
    if isinstance(profiles_state, dict):
        active_id = str(profiles_state.get("active_profile_id") or "").strip()
    if active_id and active_id not in blocked:
        active = find_profile(profiles_state, active_id)
        if active is not None and _profile_enabled(active):
            return copy.deepcopy(active)
    for profile in profiles:
        pid = _profile_id(profile)
        if not pid or pid in blocked:
            continue
        if _profile_enabled(profile):
            return copy.deepcopy(profile)
    return None


def recommended_stack_id(profiles_state, disabled_stack_id) -> str:
    """The deterministic replacement stack id for a disabled stack (or ``""``)."""
    fallback = resolve_enabled_fallback_stack(
        profiles_state, exclude_ids=(str(disabled_stack_id or "").strip(),)
    )
    return _profile_id(fallback)


# --------------------------------------------------------------------------
# Pinned-pin discovery (read-only)
# --------------------------------------------------------------------------


def _warning(kind, *, disabled_profile, recommended, project=None, pack=None) -> dict:
    return {
        "kind": kind,
        "project_id": (project or {}).get("id"),
        "project_name": (project or {}).get("name"),
        "pack_id": (pack or {}).get("id"),
        "pack_slug": (pack or {}).get("slug"),
        "disabled_stack_id": _profile_id(disabled_profile),
        "disabled_stack_name": str(
            (disabled_profile or {}).get("name") or (disabled_profile or {}).get("label") or ""
        ).strip(),
        "recommended_stack_id": recommended,
    }


def find_projects_pinned_to_disabled_stacks(profiles_state, projects_state, den_lead=None) -> list:
    """Every project / Pack / Den Lead pin that names a disabled Model Stack.

    One record per pinned unit — the project's own top-level pin, every Pack of
    it whose ``model_stack_id`` is disabled, and the Den Lead seat — each in the
    shape ``{kind, project_id, project_name, pack_id, pack_slug,
    disabled_stack_id, disabled_stack_name, recommended_stack_id}`` with
    ``kind`` one of ``"project"``, ``"pack"`` or ``"den_lead"``.

    Archived projects are skipped and a unit pinned to an *unknown* (never
    configured) stack id is not reported: only an explicitly disabled stack is a
    warning. The return value is JSON-ready, read-only and never raises on junk
    input — a caller may render it straight into an API response.
    """
    warnings: list = []
    if not isinstance(projects_state, dict):
        projects_state = {}
    projects = projects_state.get("projects")
    if not isinstance(projects, list):
        projects = []

    for proj in projects:
        if _is_archived_project(proj):
            continue
        project_disabled, project_profile = is_stack_disabled(_stack_of(proj), profiles_state)
        if project_disabled:
            warnings.append(
                _warning(
                    "project",
                    disabled_profile=project_profile,
                    recommended=recommended_stack_id(profiles_state, _stack_of(proj)),
                    project=proj,
                )
            )
        packs = proj.get("packs")
        if not isinstance(packs, list):
            continue
        for pack in packs:
            if not isinstance(pack, dict):
                continue
            pack_disabled, pack_profile = is_stack_disabled(_stack_of(pack), profiles_state)
            if not pack_disabled:
                continue
            warnings.append(
                _warning(
                    "pack",
                    disabled_profile=pack_profile,
                    recommended=recommended_stack_id(profiles_state, _stack_of(pack)),
                    project=proj,
                    pack=pack,
                )
            )

    dl_disabled, dl_profile = is_stack_disabled(_stack_of(den_lead), profiles_state)
    if dl_disabled:
        warnings.append(
            _warning(
                "den_lead",
                disabled_profile=dl_profile,
                recommended=recommended_stack_id(profiles_state, _stack_of(den_lead)),
                project={"id": None, "name": "Den Lead"},
            )
        )
    return warnings


# --------------------------------------------------------------------------
# Provider sync (pure)
# --------------------------------------------------------------------------


def _default_provider_for_model(model) -> str:
    """Best-effort model -> provider id, used only when no resolver is injected.

    Production callers pass ``providers.provider_for_model``; this local copy
    exists so the helper stays pure and importable on its own. It mirrors only
    the unambiguous prefixes of the real resolver.
    """
    token = str(model or "").strip().lower()
    if not token:
        return ""
    if token.startswith("openrouter/"):
        if token.startswith("openrouter/google/"):
            return "antigravity"
        if token.startswith("openrouter/openai/"):
            return "codex"
        return "openrouter"
    if token.startswith(("basalt/", "vllm/")) or token in ("local-basalt", "local-vllm"):
        return "local-basalt" if token != "local-vllm" else "local-vllm"
    if token.startswith(("claude", "anthropic/")) or token in ("opus", "sonnet", "haiku", "fable"):
        return "claude"
    if token.startswith(("codex", "gpt-", "openai/")):
        return "codex"
    if token.startswith("antigravity") or "gemini" in token or "neon" in token:
        return "antigravity"
    return ""


def sync_enabled_providers_for_profiles(state, *, provider_for_model=None) -> dict:
    """Re-derive ``enabled_providers`` from which profiles are still enabled.

    Pure: takes a *normalized* profiles state, returns a copy with
    ``enabled_providers`` synced, and writes nothing.

    An ``enabled_providers`` key is only touched when at least one profile in
    the state has a slot that resolves to that provider — a provider nobody
    builds a stack out of is left exactly as the user set it (so a hand-enabled
    provider is never cleared). For a provider that *is* in play:

    * **some profile using it is enabled** -> the provider is enabled, so
      re-enabling a profile re-enables its provider;
    * **every profile using it is disabled** -> the provider is disabled, which
      is the missing half of switching a stack off (``enabled_providers.claude``
      used to stay ``true``).

    Providers that appear in play but have no key in ``enabled_providers`` are
    ignored: the caller's own normalizer owns that key set.
    """
    if not isinstance(state, dict):
        return {}
    resolved = copy.deepcopy(state)
    raw_enabled = resolved.get("enabled_providers")
    if not isinstance(raw_enabled, dict):
        return resolved
    resolve_provider = provider_for_model if callable(provider_for_model) else _default_provider_for_model

    in_play: dict = {}
    for profile in _state_profiles(resolved):
        enabled = _profile_enabled(profile)
        slots = profile.get("slots") if isinstance(profile, dict) else None
        if not isinstance(slots, dict):
            continue
        for model in slots.values():
            provider = str(resolve_provider(model) or "").strip()
            if not provider or provider not in raw_enabled:
                continue
            in_play[provider] = in_play.get(provider, False) or enabled

    synced = {}
    for key, value in raw_enabled.items():
        if key in in_play:
            synced[key] = bool(in_play[key])
        else:
            synced[key] = bool(value)
    resolved["enabled_providers"] = synced
    return resolved


def resolve_alpha_slot_model(profiles_state, stack_id, *, is_valid_model=None) -> tuple:
    """``(model, fell_back)`` for the Alpha slot a seat launch should use.

    The single-read helper every seat-launch path calls: it asks once whether the
    pinned stack is switched off, then answers with either that stack's own Alpha
    slot (``fell_back`` false) or the first enabled stack's Alpha slot
    (``fell_back`` true). ``("", False)`` means "nothing enabled has an Alpha
    slot" and the caller must fall back on its own terms — this helper never
    invents a model. ``is_valid_model`` lets the caller inject the server's own
    model allow-list; when omitted every non-empty slot is accepted.
    """
    validate = is_valid_model if callable(is_valid_model) else (lambda m: bool(str(m or "").strip()))
    stack_id = str(stack_id or "").strip()
    disabled, _profile = is_stack_disabled(stack_id, profiles_state)
    profile = (
        resolve_enabled_fallback_stack(profiles_state, exclude_ids=(stack_id,))
        if disabled
        else find_profile(profiles_state, stack_id)
    )
    model = _alpha_model_of(profile)
    if not validate(model):
        return ("", disabled)
    return (model, disabled)


def append_disabled_stack_warnings(payload, profiles_state, projects_state, den_lead=None) -> dict:
    """Attach ``disabled_stack_warnings`` to a profiles response payload.

    Mutates and returns ``payload`` (the caller's own response dict, never a
    store record), so a route can add the field in one call without growing a
    local variable or a second store read.
    """
    if isinstance(payload, dict):
        payload["disabled_stack_warnings"] = find_projects_pinned_to_disabled_stacks(
            profiles_state, projects_state, den_lead
        )
    return payload


def cutover_for_profile_save(payload, profiles_state, *, projects_mod) -> dict:
    """Run the one-click cutover a profile save asked for, or answer ``{}``.

    ``POST /api/profiles`` may carry an explicit ``migrate_projects_to`` target
    so disabling a stack and moving its pins is one request. The source defaults
    to the profile the save just wrote.

    Returns ``{}`` when the payload asked for no migration, the cutover result
    on success, and an ``{"ok": False, "error": ...}`` record when the target is
    unknown, disabled or equal to the source. It never raises: the save has
    already been persisted by the time this runs, so the route must still be able
    to answer 200 and report the migration problem in its body rather than
    turning it into an opaque 500.
    """
    if not isinstance(payload, dict):
        return {}
    target = str(
        payload.get("migrate_projects_to") or payload.get("migrate_to_stack_id") or ""
    ).strip()
    if not target:
        return {}
    source = str(payload.get("from_stack_id") or payload.get("disabled_stack_id") or "").strip()
    if not source:
        source = str(payload.get("id") or "").strip()
    if not source:
        return {}
    try:
        return cutover_disabled_stack_targets(
            source,
            target,
            projects_mod=projects_mod,
            profiles_state=profiles_state,
            include_den_lead=bool(payload.get("include_den_lead", True)),
        )
    except ValueError as exc:
        return {"ok": False, "from_stack_id": source, "to_stack_id": target, "error": str(exc)}


# --------------------------------------------------------------------------
# One-click cutover
# --------------------------------------------------------------------------


def _primary_pack(proj, projects_mod):
    get_primary = getattr(projects_mod, "get_primary_pack", None)
    if callable(get_primary):
        try:
            return get_primary(proj)
        except Exception:
            return None
    return None


def cutover_disabled_stack_targets(
    disabled_stack_id, target_stack_id, *, projects_mod, profiles_state, include_den_lead=False
) -> dict:
    """Move every pin on a disabled stack onto an enabled one. Mutates the store.

    ``target_stack_id`` must name a profile that exists and is **enabled** —
    anything else raises ``ValueError`` before a single write, so a cutover can
    never land pins on another dead stack (or on the same one). ``disabled`` and
    ``target`` must differ.

    Each affected project's top-level pin moves through
    ``projects.update_project``, each remaining Pack through
    ``projects.update_project_pack``, and — when ``include_den_lead`` — the Den
    Lead seat through ``projects.update_den_lead``: the store's own audited
    paths, so the lock, the manifest and the index stay consistent. A unit that
    fails is collected in ``errors`` and the whole call reports ``ok: False``,
    so a partial cutover is always visible.

    Returns ``{ok, from_stack_id, to_stack_id, migrated_projects,
    migrated_packs, migrated_den_lead, errors}``.
    """
    from_stack = str(disabled_stack_id or "").strip()
    to_stack = str(target_stack_id or "").strip()
    if not from_stack:
        raise ValueError("disabled stack id is required")
    if not to_stack:
        raise ValueError("target stack id is required")
    if to_stack == from_stack:
        raise ValueError("target stack must differ from the disabled stack")
    target_disabled, target_profile = is_stack_disabled(to_stack, profiles_state)
    if target_profile is None:
        raise ValueError(f"Unknown target stack: {to_stack}")
    if target_disabled:
        raise ValueError(f"Target stack is disabled: {to_stack}")

    result = {
        "ok": True,
        "from_stack_id": from_stack,
        "to_stack_id": to_stack,
        "migrated_projects": [],
        "migrated_packs": [],
        "migrated_den_lead": False,
        "errors": [],
    }
    try:
        projects_state = projects_mod.load_projects_state() or {}
    except Exception as exc:  # pragma: no cover - store read failure
        result["ok"] = False
        result["errors"].append({"scope": "projects", "error": str(exc)})
        return result

    for proj in projects_state.get("projects") or []:
        if _is_archived_project(proj):
            continue
        pid = str(proj.get("id") or "").strip()
        if not pid:
            continue
        primary_id = str((_primary_pack(proj, projects_mod) or {}).get("id") or "")
        project_migrated = False
        if _stack_of(proj) == from_stack:
            try:
                projects_mod.update_project(pid, {"model_stack_id": to_stack})
                result["migrated_projects"].append(pid)
                project_migrated = True
            except Exception as exc:
                result["errors"].append({"scope": "project", "project_id": pid, "error": str(exc)})

        for pack in proj.get("packs") or []:
            if not isinstance(pack, dict) or _stack_of(pack) != from_stack:
                continue
            pack_id = str(pack.get("id") or "").strip()
            if not pack_id:
                continue
            entry = {"project_id": pid, "pack_id": pack_id, "pack_slug": pack.get("slug")}
            if project_migrated and pack_id == primary_id:
                # The project-level mirror already carried its primary Pack over.
                result["migrated_packs"].append(entry)
                continue
            try:
                projects_mod.update_project_pack(pid, pack_id, {"model_stack_id": to_stack})
                result["migrated_packs"].append(entry)
            except Exception as exc:
                result["errors"].append(
                    {"scope": "pack", "project_id": pid, "pack_id": pack_id, "error": str(exc)}
                )

    if include_den_lead:
        try:
            den_lead = projects_mod.load_den_lead() or {}
        except Exception as exc:
            den_lead = {}
            result["errors"].append({"scope": "den_lead", "error": str(exc)})
        if _stack_of(den_lead) == from_stack:
            try:
                projects_mod.update_den_lead({"model_stack_id": to_stack})
                result["migrated_den_lead"] = True
            except Exception as exc:
                result["errors"].append({"scope": "den_lead", "error": str(exc)})

    result["ok"] = not result["errors"]
    return result


# --------------------------------------------------------------------------
# HTTP: POST /api/profiles/migrate-disabled
# --------------------------------------------------------------------------


def _get_providers(srv):
    providers = getattr(srv, "_providers", None) if srv is not None else None
    if providers is not None:
        return providers
    import providers as _providers_mod

    return _providers_mod


def _get_projects(srv):
    projects = getattr(srv, "_projects", None) if srv is not None else None
    if projects is not None:
        return projects
    import projects as _projects_mod

    return _projects_mod


def _body_str(payload, *keys) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in keys:
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def handle_post_migrate_disabled_stack(handler, path, parts, payload, *, srv=None) -> bool:
    """``POST /api/profiles/migrate-disabled`` — one-click cutover (Human/CEO only).

    Returns ``True`` when it produced a response, ``False`` when the path is not
    this route (so ``server._handle_post`` falls through). Mirrors the fencing of
    the other profile mutations: a mutation is refused in demo mode first (403
    ``demo_mode``), then ``handler._require_human_caller`` handles the rest (401
    ``human_auth_required`` for an unauthenticated caller, 403
    ``human_approval_required`` for an authenticated agent).

    Body: ``{"from_stack_id": "<disabled>", "to_stack_id": "<enabled>",
    "include_den_lead": true}``. ``disabled_stack_id``/``target_stack_id`` are
    accepted as aliases. An unknown or disabled target, a target equal to the
    source, and a missing id all answer 400 with the ``ValueError`` text.
    """
    if not (len(parts) == 3 and parts[0] == "api" and parts[1] == "profiles"):
        return False
    if not isinstance(path, str) or path.rstrip("/") != MIGRATE_DISABLED_PATH:
        return False

    if bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {
            "ok": False,
            "error": "Model Stack cutover is disabled in demo mode",
            "code": "demo_mode",
        })
        return True

    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Migrating disabled Model Stack pins is restricted to Human/CEO",
    )
    if caller is None:
        return True

    from_stack = _body_str(payload, "from_stack_id", "disabled_stack_id")
    to_stack = _body_str(payload, "to_stack_id", "target_stack_id")
    include_den_lead = True
    if isinstance(payload, dict) and "include_den_lead" in payload:
        include_den_lead = bool(payload.get("include_den_lead"))
    if not from_stack or not to_stack:
        handler._json(400, {
            "ok": False,
            "error": "from_stack_id and to_stack_id are required",
            "code": "invalid_request",
        })
        return True

    providers = _get_providers(srv)
    projects_mod = _get_projects(srv)
    try:
        profiles_state = providers.load_profiles_state() or {}
    except Exception as exc:
        handler._json(500, {"ok": False, "error": "profiles unreadable: %s" % exc})
        return True

    try:
        result = cutover_disabled_stack_targets(
            from_stack,
            to_stack,
            projects_mod=projects_mod,
            profiles_state=profiles_state,
            include_den_lead=include_den_lead,
        )
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_request"})
        return True

    # The migrated pins feed the spend-guard chain evaluation, exactly like the
    # other profile mutations do.
    clear_cache = getattr(srv, "_clear_spend_guard_cache", None)
    if callable(clear_cache):
        clear_cache()
    handler._json(200, result)
    return True
