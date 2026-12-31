"""HTTP route handlers for Mobile Companion M3-A / M3-B (wp-kzl.6, wp-kzl.7).

Delegated from ``server.py`` (Monolith Freeze safe):

- ``POST /api/mobile/pair/challenge`` — Human/CEO only; mints a 60s single-use
  QR + 8-char SAS challenge.
- ``POST /api/mobile/pair/accept`` — Pairing phone endpoint; requires valid
  challenge_id, secret, 32-byte Ed25519 pubkey, 64-byte proof signature, and
  ``sas_confirmed: true``. Exempt from the LAN Hub gate because the phone
  presents the 256-bit single-use pairing secret + Ed25519 proof-of-possession.
- ``POST /api/mobile/session/refresh`` — Device endpoint; rotates single-use
  30d sliding / 90d-cap refresh tokens with replay detection. Exempt from H9 /
  LAN Hub gate (4 KB body cap, DEMO_MODE 403).
- ``GET  /api/mobile/me`` — Authenticated mobile device self-check.
- ``POST /api/mobile/me/revoke`` — Self-service device unlink (Read-only OR
  Operator); requires ``{"confirm": true}``, clears notification prefs, and
  immediately invalidates session + refresh tokens.
- ``GET  /api/mobile/devices`` — Human/CEO only; inventory + last 20 audit events.
- ``GET  /api/mobile/devices/audit`` — Human/CEO only; filtered audit log tail.
- ``POST /api/mobile/devices/<device_id>/scope`` — Human/CEO only; 24h Operator
  opt-in or immediate downgrade back to Read-only.
- ``POST /api/mobile/devices/<device_id>/revoke`` — Human/CEO only; requires
  exact case-sensitive ``confirm_label``.
- ``POST /api/mobile/devices/revoke-all`` — Human/CEO only emergency kill
  switch; requires exact case-sensitive ``confirm_text == "REVOKE ALL DEVICES"``.
"""

from __future__ import annotations

import hmac
import json
import sys
from typing import Any

import lan_devices as _lan_devices
import lan_hub as _lan_hub
import mobile_companion as _mobile_companion

MAX_PAIR_ACCEPT_BODY_BYTES = 4096
MAX_REFRESH_BODY_BYTES = 4096
MOBILE_DEVICE_TOKEN_HEADER = "X-WolfeDen-Device-Token"
REVOKE_ALL_CONFIRM_TEXT = "REVOKE ALL DEVICES"

__all__ = [
    "authenticate_and_authorize_mobile_request",
    "extract_mobile_device_token",
    "handle_get_mobile_devices",
    "handle_post_mobile_devices",
]


def _header_get_ci(headers: Any, name: str) -> str:
    want = str(name or "").strip().lower()
    if headers is None or not want:
        return ""
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            if str(hk or "").strip().lower() == want:
                return str(hv or "")
        return ""
    try:
        return str(headers.get(name) or "")
    except (AttributeError, TypeError):
        return ""


def extract_mobile_device_token(headers: Any) -> tuple[bool, str | None]:
    """Return ``(is_mobile_request, token)`` from HTTP request headers.

    If ``X-WolfeDen-Device-Token`` is present (even if empty/malformed), treat
    the request as a mobile device request so authentication fails closed.
    Otherwise inspect ``Authorization: Bearer <tok>`` structurally.
    """
    dev_hdr_present = False
    dev_hdr_val = ""
    if headers is not None:
        if isinstance(headers, dict):
            for hk, hv in headers.items():
                if str(hk or "").strip().lower() == MOBILE_DEVICE_TOKEN_HEADER.lower():
                    dev_hdr_present = True
                    dev_hdr_val = str(hv or "").strip()
                    break
        else:
            try:
                raw_dev = headers.get(MOBILE_DEVICE_TOKEN_HEADER)
                if raw_dev is not None:
                    dev_hdr_present = True
                    dev_hdr_val = str(raw_dev).strip()
            except (AttributeError, TypeError):
                pass
    if dev_hdr_present:
        return True, (dev_hdr_val or None)

    auth_raw = _header_get_ci(headers, "Authorization").strip()
    if len(auth_raw) > 7 and auth_raw[:7].lower() == "bearer ":
        tok = auth_raw[7:].strip()
        if tok and _lan_devices.is_mobile_device_token(tok):
            return True, tok
    return False, None


def _drain_if_mutating(handler: Any, method: str) -> None:
    if str(method or "").upper() in ("POST", "PATCH", "PUT", "DELETE"):
        try:
            handler._drain_unread_body()
        except Exception:
            pass


def authenticate_and_authorize_mobile_request(
    handler: Any,
    method: str,
    path: str,
    parts: list[str],
    *,
    srv: Any = None,
) -> bool | None:
    """Authenticate and authorize incoming mobile device bearer requests.

    Returns:
        ``None`` — not a mobile device request; continue normal auth pipeline.
        ``True`` — valid, authorized mobile request (sets ``handler._mobile_device_claims``).
        ``False`` — response already sent (401/403 denial, or 200 for ``GET /api/mobile/me``).
    """
    headers = getattr(handler, "headers", None)
    is_mobile, token = extract_mobile_device_token(headers)
    if not is_mobile:
        return None

    m = str(method or "").strip().upper()
    reg = _lan_devices.get_registry()
    ok, claims, reason = reg.verify_session_token(token)
    if not ok or claims is None:
        _drain_if_mutating(handler, m)
        reg._audit(
            "mobile_auth_failed",
            method=m,
            path=str(path or "")[:160],
            reason=str(reason or "mobile_token_invalid"),
        )
        handler._json(
            401,
            {
                "ok": False,
                "code": "mobile_token_invalid",
                "error": "mobile_token_invalid",
                "reason": str(reason or "mobile_token_invalid"),
                "message": "Mobile device session token is invalid, expired, or revoked.",
            },
            extra_headers={"WWW-Authenticate": 'Bearer realm="WolfeDen Mobile Companion"'},
        )
        return False

    dev_id = str(claims.get("device_id") or "")
    eff_scopes = list(claims.get("effective_scopes") or claims.get("scopes") or ["read"])

    # Self-check endpoint: allowed for any valid mobile device token (read or operate).
    if m == "GET" and path == "/api/mobile/me" and len(parts) == 3:
        handler._json(
            200,
            {
                "ok": True,
                "device_id": dev_id,
                "name": str(claims.get("label") or ""),
                "label": str(claims.get("label") or ""),
                "scopes": eff_scopes,
                "effective_scopes": eff_scopes,
                "operator_expires_at": claims.get("operator_expires_at"),
                "tier3_grantable": False,
            },
        )
        return False

    # Self-service device unlink (App Store Guideline 5.1.1(v)):
    # allowed for ANY authenticated mobile device (Read-only OR Operator).
    if m == "POST" and path == "/api/mobile/me/revoke" and len(parts) == 4:
        srv_mod = srv
        if srv_mod is None:
            srv_mod = sys.modules.get(type(handler).__module__) or sys.modules.get("server")
        if _demo_refusal(handler, srv_mod, drain_body=True):
            return False
        payload, err = _read_bounded_json(handler, MAX_REFRESH_BODY_BYTES)
        if err or payload is None:
            return False
        if payload.get("confirm") is not True:
            handler._json(
                400,
                {
                    "ok": False,
                    "error": "confirm_required",
                    "code": "confirm_required",
                    "message": 'Request body must include {"confirm": true} to unlink this device.',
                },
            )
            return False
        res = reg.self_revoke_device(dev_id)
        if not res.get("ok"):
            status_code = 404 if res.get("code") == "device_not_found" else 400
            handler._json(
                status_code,
                {
                    "ok": False,
                    "error": res.get("error") or "revoke_failed",
                    "code": res.get("code") or "revoke_failed",
                },
            )
            return False
        try:
            _mobile_companion.get_notification_prefs_store().clear(dev_id)
        except Exception:
            pass
        handler._json(
            200,
            {
                "ok": True,
                "revoked": True,
                "device_id": dev_id,
                "revoked_by": "self",
            },
        )
        return False

    # Structurally ungrantable Tier-3 / admin / secret / destructive routes.
    if _lan_devices.is_mobile_tier3_route(m, path):
        _drain_if_mutating(handler, m)
        reg._audit(
            "mobile_tier3_blocked",
            device_id=dev_id,
            method=m,
            path=str(path or "")[:160],
        )
        handler._json(
            403,
            {
                "ok": False,
                "code": "mobile_tier3_forbidden",
                "error": "Tier-3 and destructive/admin routes are structurally ungrantable to mobile companion devices",
            },
        )
        return False

    # Safe read-only verbs allowed on non-Tier-3 routes.
    if m in ("GET", "HEAD"):
        handler._mobile_device_claims = claims
        return True

    # Tier-1 read-only devices cannot invoke any mutating verb.
    if "operate" not in eff_scopes:
        _drain_if_mutating(handler, m)
        reg._audit(
            "mobile_scope_blocked",
            device_id=dev_id,
            method=m,
            path=str(path or "")[:160],
            required_scope="operate",
        )
        handler._json(
            403,
            {
                "ok": False,
                "code": "mobile_scope_required",
                "required_scope": "operate",
                "current_scopes": eff_scopes,
                "error": "Device is in read-only mode; enable 24h Operator opt-in from desktop Settings to perform this action",
            },
        )
        return False

    # Tier-2 Operator allowlist (fail-closed default deny for unlisted mutating routes).
    if not _lan_devices.is_mobile_tier2_allowed(m, path):
        _drain_if_mutating(handler, m)
        reg._audit(
            "mobile_route_blocked",
            device_id=dev_id,
            method=m,
            path=str(path or "")[:160],
        )
        handler._json(
            403,
            {
                "ok": False,
                "code": "mobile_route_forbidden",
                "error": "This mutating route is not allowlisted for mobile companion devices",
            },
        )
        return False

    handler._mobile_device_claims = claims
    return True


def _read_bounded_json(handler: Any, max_bytes: int) -> tuple[dict[str, Any] | None, bool]:
    """Read and parse a JSON object body capped at *max_bytes*.

    Returns ``(payload, handled_error)``. When ``handled_error`` is True, an
    HTTP 400/413 JSON response has already been sent.
    """
    raw_cl = None
    hdrs = getattr(handler, "headers", None)
    if hdrs is not None:
        try:
            raw_cl = hdrs.get("Content-Length")
        except Exception:
            raw_cl = None
    cl_val: int | None = None
    if raw_cl is not None and str(raw_cl).strip() != "":
        try:
            cl_val = int(str(raw_cl).strip())
        except ValueError:
            handler._json(400, {"ok": False, "error": "invalid_content_length", "code": "invalid_content_length"})
            return None, True
        if cl_val < 0:
            handler._json(400, {"ok": False, "error": "invalid_content_length", "code": "invalid_content_length"})
            return None, True
        if cl_val > max_bytes:
            try:
                handler._drain_unread_body(max_bytes=65536)
            except Exception:
                pass
            handler._json(
                413,
                {
                    "ok": False,
                    "error": "payload_too_large",
                    "code": "payload_too_large",
                    "message": f"Request body exceeds {max_bytes} bytes.",
                },
            )
            return None, True
    try:
        rfile = getattr(handler, "rfile", None)
        if rfile is not None and cl_val is not None:
            if cl_val <= 0:
                raise ValueError("empty body")
            raw = rfile.read(min(cl_val, max_bytes + 1))
            if len(raw) > max_bytes:
                handler._json(
                    413,
                    {
                        "ok": False,
                        "error": "payload_too_large",
                        "code": "payload_too_large",
                        "message": f"Request body exceeds {max_bytes} bytes.",
                    },
                )
                return None, True
            payload = json.loads(raw.decode("utf-8"))
        else:
            payload = handler._read_json_body()
    except (ValueError, UnicodeDecodeError):
        handler._json(400, {"ok": False, "error": "invalid_json", "code": "invalid_json"})
        return None, True
    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "invalid_payload", "code": "invalid_payload"})
        return None, True
    return payload, False


def _demo_refusal(handler: Any, srv: Any, *, drain_body: bool = False) -> bool:
    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        if drain_body:
            try:
                handler._drain_unread_body()
            except Exception:
                pass
        handler._json(403, {"ok": False, "error": "read-only in demo mode", "code": "demo_mode"})
        return True
    return False


def _query_first(query: dict, key: str, default: str = "") -> str:
    try:
        raw = query.get(key) or [default]
        return str(raw[0] if raw else default).strip()
    except (AttributeError, IndexError, TypeError):
        return default


def _bind_mode_summary(handler: Any, srv: Any) -> dict[str, Any]:
    try:
        cfg = srv._read_wolfeden_config() if srv is not None else {}
    except Exception:
        cfg = {}
    bound_host = ""
    bound_port = 0
    try:
        bound_host = str(handler._lan_hub_bound_host() or "")
    except Exception:
        bound_host = "127.0.0.1"
    try:
        bound_port = int(handler._lan_hub_bound_port() or 0)
    except Exception:
        bound_port = 0
    non_loopback = _lan_hub.is_non_loopback_bind_host(bound_host)
    gate_active = _lan_hub.is_gate_active(cfg, bound_host)
    ips = _lan_hub.discover_lan_ips()
    mode = "lan" if non_loopback else "loopback"
    if any(str(ip).startswith("100.") for ip in ips):
        mode = "tailscale" if not non_loopback else "lan_and_tailscale"
    host_hint = f"http://{bound_host}:{bound_port}" if bound_port else bound_host
    if ips and bound_port:
        host_hint = f"http://{ips[0]}:{bound_port}"
    return {
        "mode": mode,
        "bound_host": bound_host or "127.0.0.1",
        "bound_port": bound_port,
        "gate_active": gate_active,
        "host_hint": host_hint,
        "lan_ips": ips[:6],
    }


def _require_human(handler: Any, msg: str, *, drain_body: bool = False) -> dict | None:
    return handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg=msg,
        drain_body=drain_body,
    )


def handle_get_mobile_devices(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict,
    *,
    srv: Any = None,
) -> bool:
    if path == "/api/mobile/contract" and len(parts) == 3:
        handler._json(200, _mobile_companion.contract_payload())
        return True

    if path == "/api/mobile/events/replay" and len(parts) == 4:
        raw_last = _query_first(query, "last_event_id")
        if not raw_last:
            raw_last = _header_get_ci(getattr(handler, "headers", None), "Last-Event-ID").strip()
        ring = _mobile_companion.get_event_ring()
        events, resync_required = ring.since(raw_last if raw_last else None)
        handler._json(
            200,
            {
                "ok": True,
                "latest_event_id": ring.latest_event_id,
                "resync_required": resync_required,
                "events": events,
            },
        )
        return True

    if path == "/api/mobile/notifications/prefs" and len(parts) == 4:
        claims = getattr(handler, "_mobile_device_claims", None)
        if isinstance(claims, dict) and claims.get("device_id"):
            device_id = str(claims["device_id"])
            req_device_id = _query_first(query, "device_id").strip()
            if req_device_id and req_device_id != device_id:
                handler._json(
                    403,
                    {
                        "ok": False,
                        "code": "mobile_device_mismatch",
                        "error": "Mobile devices may only view their own notification preferences.",
                    },
                )
                return True
        else:
            device_id = _query_first(query, "device_id") or "human_desktop"
        prefs = _mobile_companion.get_notification_prefs_store().get(device_id)
        handler._json(200, {"ok": True, "device_id": device_id, "prefs": prefs})
        return True

    if path == "/api/mobile/devices" and len(parts) == 3:
        caller = _require_human(
            handler,
            "Viewing paired mobile devices is restricted to Human/CEO",
        )
        if caller is None:
            return True
        reg = _lan_devices.get_registry()
        devices = reg.list_devices()
        audit = reg.list_audit_events(limit=20)
        handler._json(
            200,
            {
                "ok": True,
                "devices": devices,
                "audit": audit,
                "bind_mode": _bind_mode_summary(handler, srv),
            },
        )
        return True

    if path == "/api/mobile/devices/audit" and len(parts) == 4:
        caller = _require_human(
            handler,
            "Viewing mobile device audit logs is restricted to Human/CEO",
        )
        if caller is None:
            return True
        device_id = _query_first(query, "device_id") or None
        limit_raw = _query_first(query, "limit", "20")
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = 20
        reg = _lan_devices.get_registry()
        events = reg.list_audit_events(device_id=device_id, limit=limit)
        handler._json(200, {"ok": True, "audit": events, "device_id": device_id})
        return True

    return False


def handle_post_mobile_devices(
    handler: Any,
    path: str,
    parts: list[str],
    *,
    srv: Any = None,
) -> bool:
    if path == "/api/mobile/notifications/prefs" and len(parts) == 4:
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        claims = getattr(handler, "_mobile_device_claims", None)
        if isinstance(claims, dict) and claims.get("device_id"):
            eff_scopes = list(claims.get("effective_scopes") or claims.get("scopes") or ["read"])
            if "operate" not in eff_scopes:
                _drain_if_mutating(handler, "POST")
                handler._json(
                    403,
                    {
                        "ok": False,
                        "code": "mobile_scope_required",
                        "required_scope": "operate",
                        "error": "Device is in read-only mode; Operator scope required to change notification preferences.",
                    },
                )
                return True
            device_id = str(claims["device_id"])
        else:
            caller = _require_human(
                handler,
                "Updating mobile notification preferences is restricted to Operator devices or Human/CEO",
                drain_body=True,
            )
            if caller is None:
                return True
            device_id = "human_desktop"
        payload, err = _read_bounded_json(handler, MAX_REFRESH_BODY_BYTES)
        if err or payload is None:
            return True
        if isinstance(claims, dict) and claims.get("device_id"):
            if "device_id" in payload:
                raw_dev = payload.get("device_id")
                if not isinstance(raw_dev, str) or raw_dev.strip() != device_id:
                    handler._json(
                        403,
                        {
                            "ok": False,
                            "code": "mobile_device_mismatch",
                            "error": "Mobile devices may only modify their own notification preferences.",
                        },
                    )
                    return True
                payload.pop("device_id", None)
        elif isinstance(payload.get("device_id"), str) and payload["device_id"].strip():
            device_id = payload.pop("device_id").strip()
        updates = payload.get("prefs") if isinstance(payload.get("prefs"), dict) else payload
        _ok, body, status = _mobile_companion.get_notification_prefs_store().update(device_id, updates)
        handler._json(status, body)
        return True

    if path == "/api/mobile/pair/challenge" and len(parts) == 4:
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        caller = _require_human(
            handler,
            "Creating a mobile pairing challenge is restricted to Human/CEO",
            drain_body=True,
        )
        if caller is None:
            return True
        try:
            handler._drain_unread_body()
        except Exception:
            pass
        bind_info = _bind_mode_summary(handler, srv)
        reg = _lan_devices.get_registry()
        res = reg.create_challenge(bind_info["host_hint"])
        # Omit raw secret from desktop response; it is embedded inside qr_svg for camera scan.
        handler._json(
            201,
            {
                "ok": True,
                "challenge_id": res["challenge_id"],
                "sas": res["sas"],
                "expires_at": res["expires_at"],
                "ttl_sec": res["ttl_sec"],
                "qr_svg": res["qr_svg"],
                "bind_mode": bind_info,
            },
        )
        return True

    if path == "/api/mobile/pair/accept" and len(parts) == 4:
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        payload, err = _read_bounded_json(handler, MAX_PAIR_ACCEPT_BODY_BYTES)
        if err or payload is None:
            return True
        reg = _lan_devices.get_registry()
        _ok, body, status = reg.accept_pairing(
            challenge_id=payload.get("challenge_id"),
            secret=payload.get("secret"),
            pubkey_b64=payload.get("pubkey"),
            proof_sig_b64=payload.get("proof_signature"),
            label=payload.get("label"),
            sas_confirmed=payload.get("sas_confirmed"),
        )
        handler._json(status, body)
        return True

    if path == "/api/mobile/session/refresh" and len(parts) == 4:
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        payload, err = _read_bounded_json(handler, MAX_REFRESH_BODY_BYTES)
        if err or payload is None:
            return True
        reg = _lan_devices.get_registry()
        _ok, body, status = reg.refresh_session(payload.get("refresh_token"))
        handler._json(status, body)
        return True

    if (
        len(parts) == 5
        and parts[0] == "api"
        and parts[1] == "mobile"
        and parts[2] == "devices"
        and parts[4] == "scope"
    ):
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        caller = _require_human(
            handler,
            "Changing mobile device permissions is restricted to Human/CEO",
            drain_body=True,
        )
        if caller is None:
            return True
        try:
            payload = handler._read_json_body()
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid_json", "code": "invalid_json"})
            return True
        if not isinstance(payload, dict):
            handler._json(400, {"ok": False, "error": "invalid_payload", "code": "invalid_payload"})
            return True
        reg = _lan_devices.get_registry()
        _ok, body, status = reg.update_device_scope(
            parts[3],
            mode=payload.get("mode"),
            ttl_hours=payload.get("ttl_hours", _lan_devices.OPERATOR_DEFAULT_TTL_HOURS),
            confirm=payload.get("confirm", False),
        )
        handler._json(status, body)
        return True

    if path == "/api/mobile/me/revoke" and len(parts) == 4:
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        _drain_if_mutating(handler, "POST")
        handler._json(
            401,
            {
                "ok": False,
                "error": "mobile_device_required",
                "code": "mobile_device_required",
                "message": "Self-service device unlink requires an authenticated mobile device token.",
            },
        )
        return True

    if path == "/api/mobile/devices/revoke-all" and len(parts) == 4:
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        caller = _require_human(
            handler,
            "Emergency revocation of all mobile devices is restricted to Human/CEO",
            drain_body=True,
        )
        if caller is None:
            return True
        payload, err = _read_bounded_json(handler, MAX_REFRESH_BODY_BYTES)
        if err or payload is None:
            return True
        confirm_text = payload.get("confirm_text")
        if not isinstance(confirm_text, str) or not hmac.compare_digest(
            confirm_text.encode("utf-8"), REVOKE_ALL_CONFIRM_TEXT.encode("utf-8")
        ):
            handler._json(
                400,
                {
                    "ok": False,
                    "error": "confirm_required",
                    "code": "confirm_required",
                    "message": f'Type "{REVOKE_ALL_CONFIRM_TEXT}" exactly (case-sensitive) to revoke all devices.',
                },
            )
            return True
        reg = _lan_devices.get_registry()
        reason = str(payload.get("reason") or "emergency_revoke_all").strip() or "emergency_revoke_all"
        res = reg.revoke_all_devices(actor="human", reason=reason)
        try:
            _mobile_companion.get_notification_prefs_store().clear_devices(
                res.get("revoked_device_ids") or []
            )
        except Exception:
            pass
        handler._json(
            200,
            {
                "ok": True,
                "revoked_count": res["revoked_count"],
                "revoked_device_ids": res["revoked_device_ids"],
            },
        )
        return True

    if (
        len(parts) == 5
        and parts[0] == "api"
        and parts[1] == "mobile"
        and parts[2] == "devices"
        and parts[4] == "revoke"
    ):
        if _demo_refusal(handler, srv, drain_body=True):
            return True
        caller = _require_human(
            handler,
            "Revoking a paired mobile device is restricted to Human/CEO",
            drain_body=True,
        )
        if caller is None:
            return True
        try:
            payload = handler._read_json_body()
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid_json", "code": "invalid_json"})
            return True
        if not isinstance(payload, dict):
            handler._json(400, {"ok": False, "error": "invalid_payload", "code": "invalid_payload"})
            return True
        confirm_label = payload.get("confirm_label")
        if not isinstance(confirm_label, str) or not confirm_label:
            handler._json(
                400,
                {
                    "ok": False,
                    "error": "confirm_label_required",
                    "code": "confirm_label_required",
                    "message": "Type the exact device label to confirm revocation.",
                },
            )
            return True
        reg = _lan_devices.get_registry()
        _ok, body, status = reg.revoke_device(parts[3], confirm_label=confirm_label)
        handler._json(status, body)
        return True

    return False
