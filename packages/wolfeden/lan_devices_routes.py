"""HTTP route handlers for Mobile Companion M3-A device pairing (wp-kzl.6).

Delegated from ``server.py`` (Monolith Freeze safe):

- ``POST /api/mobile/pair/challenge`` — Human/CEO only; mints a 60s single-use
  QR + 8-char SAS challenge.
- ``POST /api/mobile/pair/accept`` — Pairing phone endpoint; requires valid
  challenge_id, secret, 32-byte Ed25519 pubkey, 64-byte proof signature, and
  ``sas_confirmed: true``. Exempt from the LAN Hub gate because the phone
  presents the 256-bit single-use pairing secret + Ed25519 proof-of-possession.
- ``GET  /api/mobile/devices`` — Human/CEO only; inventory + last 20 audit events.
- ``GET  /api/mobile/devices/audit`` — Human/CEO only; filtered audit log tail.
- ``POST /api/mobile/devices/<device_id>/revoke`` — Human/CEO only; requires
  exact case-sensitive ``confirm_label``.
"""

from __future__ import annotations

import json
from typing import Any

import lan_devices as _lan_devices
import lan_hub as _lan_hub

MAX_PAIR_ACCEPT_BODY_BYTES = 4096

__all__ = ["handle_get_mobile_devices", "handle_post_mobile_devices"]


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
                return True
            if cl_val < 0:
                handler._json(400, {"ok": False, "error": "invalid_content_length", "code": "invalid_content_length"})
                return True
            if cl_val > MAX_PAIR_ACCEPT_BODY_BYTES:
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
                        "message": f"Pairing request body exceeds {MAX_PAIR_ACCEPT_BODY_BYTES} bytes.",
                    },
                )
                return True
        try:
            rfile = getattr(handler, "rfile", None)
            if rfile is not None and cl_val is not None:
                if cl_val <= 0:
                    raise ValueError("empty body")
                raw = rfile.read(min(cl_val, MAX_PAIR_ACCEPT_BODY_BYTES + 1))
                if len(raw) > MAX_PAIR_ACCEPT_BODY_BYTES:
                    handler._json(
                        413,
                        {
                            "ok": False,
                            "error": "payload_too_large",
                            "code": "payload_too_large",
                            "message": f"Pairing request body exceeds {MAX_PAIR_ACCEPT_BODY_BYTES} bytes.",
                        },
                    )
                    return True
                payload = json.loads(raw.decode("utf-8"))
            else:
                payload = handler._read_json_body()
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid_json", "code": "invalid_json"})
            return True
        if not isinstance(payload, dict):
            handler._json(400, {"ok": False, "error": "invalid_payload", "code": "invalid_payload"})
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
