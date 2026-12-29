"""HTTP routes for Halo Hue Schedule Phase 1 (wp-06a.48).

Thin delegation targets for ``server.py`` (Monolith Freeze §22): every handler
returns ``True`` when it produced a response and ``False`` otherwise. Stdlib
only; never imports ``server``.

Routes
------
``GET  /api/hue/status``                         read-only health probe, policy, presets & cooldown summary (Tier-1)
``GET  /api/hue/presets``                        list built-in opt-in alert presets (Tier-1, DEMO_MODE-safe)
``POST /api/hue/presets/<preset_id>/toggle``     enable/disable an opt-in alert preset (Human/Alpha Tier-2)
``POST /api/hue/trigger``                        dry-run (Tier-1) or bounded alert trigger (Human/Alpha Tier-2)
"""

from __future__ import annotations

import hue_alerts as _hue_alerts

__all__ = [
    "handle_get_hue_alerts",
    "handle_post_hue_alerts",
]

_BODY_MAX_BYTES = 16_384
_TIER2_ALLOWED_AGENT_TIERS = frozenset({"alpha", "den_lead"})


def _get_adapter(srv) -> _hue_alerts.HueAlertsAdapter:
    injected = getattr(srv, "_hue_alerts_adapter", None)
    if isinstance(injected, _hue_alerts.HueAlertsAdapter):
        return injected
    return _hue_alerts.get_default_adapter()


def _read_body(handler) -> dict:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        return {}
    if length > _BODY_MAX_BYTES:
        handler._drain_unread_body()
        raise ValueError("missing or oversized body")
    body = handler._read_json_body(max_bytes=_BODY_MAX_BYTES)
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")
    return body


def _require_bool(body: dict, key: str, default: bool) -> bool:
    if key not in body:
        return default
    val = body[key]
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be a boolean")
    return val


def _is_tier2_authorized(caller: dict) -> bool:
    if not isinstance(caller, dict):
        return False
    kind = str(caller.get("kind") or "").lower()
    if kind == "human":
        return True
    if kind == "agent":
        tier = str(caller.get("tier") or "").strip().lower()
        scope = str(caller.get("scope") or "").strip().lower()
        return tier in _TIER2_ALLOWED_AGENT_TIERS or scope in _TIER2_ALLOWED_AGENT_TIERS
    return False


def _query_flag_true(query: dict, key: str) -> bool:
    if not isinstance(query, dict):
        return False
    raw = query.get(key)
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    return str(raw or "").strip().lower() in {"1", "true", "yes"}


def handle_get_hue_alerts(handler, path: str, parts: list[str], query: dict, *, srv) -> bool:
    """Handle ``GET /api/hue/status`` and ``GET /api/hue/presets`` (read-only Tier-1)."""
    if path == "/api/hue/presets" and len(parts) == 3:
        caller = handler._require_authenticated_caller()
        if caller is None:
            return True
        adapter = _get_adapter(srv)
        handler._json(200, {
            "ok": True,
            "plugin_id": _hue_alerts.PLUGIN_ID,
            "demo_mode": bool(getattr(srv, "DEMO_MODE", False)),
            "presets": adapter.preset_store.list_presets(),
        })
        return True
    if path != "/api/hue/status" or len(parts) != 3:
        return False
    caller = handler._require_authenticated_caller()
    if caller is None:
        return True
    adapter = _get_adapter(srv)
    policy = adapter.policy_summary()
    quiet_hours = dict(policy["quiet_hours"])
    rooms = adapter.rooms_metadata()
    bindings = adapter.bindings_metadata()
    presets = adapter.preset_store.summary()
    if getattr(srv, "DEMO_MODE", False):
        handler._json(200, {
            "ok": True,
            "plugin_id": _hue_alerts.PLUGIN_ID,
            "available": False,
            "status": "disabled_demo_mode",
            "health": {
                "status": "disabled_demo_mode",
                "available": False,
                "breaker_tripped": False,
                "remediation": "Disabled in demo mode",
            },
            "quiet_hours": quiet_hours,
            "rooms": rooms,
            "bindings": bindings,
            "presets": presets,
            "policy": policy,
            "cooldowns": adapter.cooldown_ledger.summary(),
        })
        return True
    fresh = _query_flag_true(query, "fresh")
    health = adapter.probe_health(fresh=fresh)
    handler._json(200, {
        "ok": True,
        "plugin_id": _hue_alerts.PLUGIN_ID,
        "health": health,
        "quiet_hours": quiet_hours,
        "rooms": rooms,
        "bindings": bindings,
        "presets": presets,
        "policy": policy,
        "cooldowns": adapter.cooldown_ledger.summary(),
    })
    return True


def _handle_post_preset_toggle(handler, preset_id: str, *, srv) -> bool:
    """Handle ``POST /api/hue/presets/<preset_id>/toggle`` (Human/Alpha Tier-2)."""
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "error": "Hue preset toggles are disabled in demo mode",
            "code": "demo_mode",
        })
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True
    if not _is_tier2_authorized(caller):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "error": "Toggling Hue alert presets requires Human or Alpha Tier-2 authorization",
            "code": "tier2_required",
        })
        return True
    try:
        body = _read_body(handler)
    except (ValueError, UnicodeDecodeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_json"})
        return True
    if "enabled" not in body or not isinstance(body["enabled"], bool):
        handler._json(400, {
            "ok": False,
            "error": "enabled must be a boolean",
            "code": "invalid_request",
        })
        return True
    adapter = _get_adapter(srv)
    try:
        preset = adapter.preset_store.set_enabled(preset_id, body["enabled"])
    except KeyError:
        handler._json(404, {
            "ok": False,
            "error": f"Unknown preset_id: {preset_id}",
            "code": "preset_not_found",
        })
        return True
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_request"})
        return True
    handler._json(200, {
        "ok": True,
        "preset": preset,
        "presets": adapter.preset_store.list_presets(),
    })
    return True


def handle_post_hue_alerts(handler, path: str, parts: list[str], query: dict, *, srv) -> bool:
    """Handle ``POST /api/hue/trigger`` and ``POST /api/hue/presets/<id>/toggle``."""
    if len(parts) == 5 and parts[0] == "api" and parts[1] == "hue" and parts[2] == "presets" and parts[4] == "toggle":
        return _handle_post_preset_toggle(handler, parts[3], srv=srv)
    if path != "/api/hue/trigger" or len(parts) != 3:
        return False
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "error": "Hue alert triggers are disabled in demo mode",
            "code": "demo_mode",
        })
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True
    try:
        body = _read_body(handler)
    except (ValueError, UnicodeDecodeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_json"})
        return True

    allowed_keys = {
        "signal",
        "targets",
        "cycles",
        "duration_sec",
        "if_on",
        "dry_run",
        "dedupe_key",
        "quiet_hours_enabled",
    }
    unknown = sorted(set(body.keys()) - allowed_keys)
    if unknown:
        handler._json(400, {
            "ok": False,
            "error": f"Unknown parameter(s): {', '.join(unknown)}",
            "code": "invalid_request",
        })
        return True

    try:
        dry_run = _require_bool(body, "dry_run", False)
        if_on = _require_bool(body, "if_on", True)
        quiet_hours_enabled = _require_bool(body, "quiet_hours_enabled", True)
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_request"})
        return True

    if quiet_hours_enabled is False and str(caller.get("kind") or "").lower() != "human":
        handler._json(403, {
            "ok": False,
            "code": "human_approval_required",
            "error": "Only the human owner may disable Quiet Hours",
        })
        return True

    if not dry_run and not _is_tier2_authorized(caller):
        handler._json(403, {
            "ok": False,
            "error": "Live bounded Hue alerts require Human or Alpha Tier-2 authorization",
            "code": "tier2_required",
        })
        return True

    adapter = _get_adapter(srv)
    try:
        result = adapter.trigger_alert(
            signal=body.get("signal"),
            targets=body.get("targets"),
            cycles=body.get("cycles"),
            duration_sec=body.get("duration_sec"),
            if_on=if_on,
            dry_run=dry_run,
            dedupe_key=str(body.get("dedupe_key") or ""),
            quiet_hours_enabled=quiet_hours_enabled,
        )
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_request"})
        return True

    handler._json(200, result)
    return True
