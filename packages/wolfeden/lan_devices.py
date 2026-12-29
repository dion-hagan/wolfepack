"""Authenticated Mobile Companion Device Pairing Registry (wp-kzl.6, M3-A).

Implements the fail-closed pairing protocol from
``docs/specs/mobile-companion-m3-ux-and-relay.md`` §2:

- 60-second single-use pairing challenges with 256-bit secrets and
  deterministic Crockford-alphabet 8-char SAS (``XXXX-XXXX``).
- Ed25519 proof-of-possession signature verification using ``cryptography``
  (private key never leaves the pairing device).
- Per-device registry persisted with owner-only permissions (``0o600``) and
  atomic ``os.replace`` writes beside the LAN hub token.
- Read-only default scope on pair (D-2A). ``ALLOWED_SCOPES`` structurally
  excludes ``tier3`` / ``admin`` — Tier 3 is never device-delegable.
- Short-lived HMAC-SHA256 session tokens (15m) and rotating refresh tokens
  (30d sliding / 90d absolute) checked against the device's current epoch so
  revocation fails closed immediately with ``human_auth_required``.
- Append-only redacted JSONL audit trail that never persists secrets, tokens,
  signatures, or signing keys.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import os
import pathlib
import secrets
import threading
import time
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import lan_hub as _lan_hub

# ---------------------------------------------------------------------------
# Constants & Sandboxable Paths
# ---------------------------------------------------------------------------

DEFAULT_DEVICES_PATH = pathlib.Path.home() / ".wolfepack" / "lan-devices.json"
DEFAULT_DEVICES_AUDIT_PATH = pathlib.Path.home() / ".wolfepack" / "lan-devices-audit.jsonl"

CHALLENGE_TTL_SEC = 60.0
SESSION_TOKEN_TTL_SEC = 15 * 60
REFRESH_TOKEN_SLIDING_TTL_SEC = 30 * 86400
REFRESH_TOKEN_ABSOLUTE_TTL_SEC = 90 * 86400
LAST_SEEN_WRITE_INTERVAL_SEC = 60.0

MAX_PENDING_CHALLENGES = 8
MAX_CONSUMED_CHALLENGES = 512
MAX_FAILED_ATTEMPTS_PER_CHALLENGE = 3
MAX_AUDIT_CHALLENGE_ID_LEN = 80

CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # 32 chars, no I/L/O/U
ALLOWED_SCOPES = frozenset({"read", "operate"})  # Never includes tier3/admin

_SAS_DOMAIN = b"wolfeden-m3-sas-v1:"
_PAIR_PROOF_DOMAIN = b"wolfeden-m3-pair-v1:"

_REDACTED_AUDIT_FIELDS = frozenset({
    "secret",
    "session_token",
    "refresh_token",
    "signing_key_b64",
    "refresh_jti",
    "proof_signature",
    "proof_sig_b64",
    "token",
    "lan_hub_token",
})

_REGISTRY_LOCK = threading.RLock()
_SINGLETON_REGISTRY: DevicePairingRegistry | None = None
_SINGLETON_PATHS: tuple[pathlib.Path, pathlib.Path] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_devices_path(devices_path: pathlib.Path | str | None = None) -> pathlib.Path:
    if devices_path is not None:
        return pathlib.Path(devices_path)
    env_override = os.environ.get("WOLFEPACK_LAN_DEVICES_PATH", "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    return DEFAULT_DEVICES_PATH


def _resolve_audit_path(audit_path: pathlib.Path | str | None = None) -> pathlib.Path:
    if audit_path is not None:
        return pathlib.Path(audit_path)
    env_override = os.environ.get("WOLFEPACK_LAN_DEVICES_AUDIT_PATH", "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    return DEFAULT_DEVICES_AUDIT_PATH


def _iso_utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty base64url value")
    s = raw.strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def _validate_label(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("label must be a string")
    label = raw.strip()
    if not (1 <= len(label) <= 64):
        raise ValueError("label must be 1 to 64 characters")
    for ch in label:
        code = ord(ch)
        if code < 32 or code == 127 or not ch.isprintable():
            raise ValueError("label contains invalid control characters")
    return label


def _filter_scopes(scopes: Any) -> list[str]:
    if not isinstance(scopes, (list, tuple, set, frozenset)):
        return []
    out: list[str] = []
    for item in scopes:
        s = str(item or "").strip().lower()
        if s in ALLOWED_SCOPES and s not in out:
            out.append(s)
    return out


def derive_sas(challenge_id: str, secret_b64: str) -> str:
    """Derive deterministic 8-char Crockford SAS (``XXXX-XXXX``)."""
    msg = (
        _SAS_DOMAIN
        + str(challenge_id).encode("utf-8")
        + b":"
        + str(secret_b64).encode("utf-8")
    )
    digest = hashlib.sha256(msg).digest()
    chars = "".join(CROCKFORD_ALPHABET[digest[i] & 0x1F] for i in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def build_pair_proof_message(challenge_id: str, secret_b64: str, pubkey_bytes: bytes) -> bytes:
    """Canonical bytes signed by the device's Ed25519 private key."""
    return (
        _PAIR_PROOF_DOMAIN
        + str(challenge_id).encode("utf-8")
        + b":"
        + str(secret_b64).encode("utf-8")
        + b":"
        + pubkey_bytes
    )


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        tmp.write_text(raw, encoding="utf-8", newline="\n")
    _lan_hub._set_owner_only_permissions(tmp)
    os.replace(str(tmp), str(path))
    _lan_hub._set_owner_only_permissions(path)


def _append_audit_event(path: pathlib.Path, event: dict[str, Any]) -> None:
    safe_event: dict[str, Any] = {}
    for k, v in event.items():
        if k in _REDACTED_AUDIT_FIELDS:
            continue
        safe_event[k] = v
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(safe_event, separators=(",", ":"), sort_keys=True) + "\n"
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    _lan_hub._set_owner_only_permissions(path)


def _public_device_view(device_id: str, record: dict[str, Any]) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "label": str(record.get("label") or ""),
        "pubkey": str(record.get("pubkey") or ""),
        "created_at": str(record.get("created_at") or ""),
        "last_seen": str(record.get("last_seen") or ""),
        "scopes": _filter_scopes(record.get("scopes") or ["read"]),
        "epoch": int(record.get("epoch") or 1),
    }


def _sign_token(signing_key: bytes, payload: dict[str, Any]) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body_b64 = _b64url_encode(body)
    sig = hmac.new(signing_key, body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64url_encode(sig)}"


def _verify_signed_token(signing_key: bytes, token: str) -> dict[str, Any] | None:
    if not isinstance(token, str) or "." not in token:
        return None
    parts = token.strip().split(".")
    if len(parts) != 2:
        return None
    body_b64, sig_b64 = parts
    if not body_b64 or not sig_b64:
        return None
    try:
        body_ascii = body_b64.encode("ascii")
        actual_sig_bytes = _b64url_decode(sig_b64)
    except (ValueError, UnicodeEncodeError):
        return None
    if len(actual_sig_bytes) != 32 or _b64url_encode(actual_sig_bytes) != sig_b64:
        return None
    expected_sig_bytes = hmac.new(signing_key, body_ascii, hashlib.sha256).digest()
    if not hmac.compare_digest(actual_sig_bytes, expected_sig_bytes):
        return None
    try:
        payload = json.loads(_b64url_decode(body_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Device Pairing Registry
# ---------------------------------------------------------------------------


class DevicePairingRegistry:
    """Thread-safe pairing challenge store and persistent Ed25519 device registry."""

    def __init__(
        self,
        *,
        devices_path: pathlib.Path | str | None = None,
        audit_path: pathlib.Path | str | None = None,
    ) -> None:
        self.devices_path = _resolve_devices_path(devices_path)
        self.audit_path = _resolve_audit_path(audit_path)
        self._lock = threading.RLock()
        self._pending: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
        self._consumed: collections.OrderedDict[str, float] = collections.OrderedDict()

    # -- persistence ---------------------------------------------------------

    def _load_state_unlocked(self) -> dict[str, Any]:
        if self.devices_path.is_file():
            try:
                raw = json.loads(self.devices_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                key_b64 = str(raw.get("signing_key_b64") or "").strip()
                devices = raw.get("devices") if isinstance(raw.get("devices"), dict) else {}
                revoked = (
                    raw.get("revoked_epochs")
                    if isinstance(raw.get("revoked_epochs"), dict)
                    else {}
                )
                if key_b64:
                    return {
                        "version": 1,
                        "signing_key_b64": key_b64,
                        "devices": devices,
                        "revoked_epochs": revoked,
                    }
        state = {
            "version": 1,
            "signing_key_b64": _b64url_encode(secrets.token_bytes(32)),
            "devices": {},
            "revoked_epochs": {},
        }
        return state

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        _atomic_write_json(self.devices_path, state)

    def _signing_key_bytes(self, state: dict[str, Any]) -> bytes:
        return _b64url_decode(state["signing_key_b64"])

    def _audit(self, event_type: str, *, now: float | None = None, **fields: Any) -> None:
        ts = time.time() if now is None else float(now)
        rec: dict[str, Any] = {
            "ts": _iso_utc(ts),
            "event": str(event_type),
        }
        rec.update(fields)
        if "challenge_id" in rec and rec["challenge_id"] is not None:
            rec["challenge_id"] = str(rec["challenge_id"])[:MAX_AUDIT_CHALLENGE_ID_LEN]
        _append_audit_event(self.audit_path, rec)

    def _record_failed_attempt_unlocked(
        self,
        cid: str,
        entry: dict[str, Any],
        ts: float,
        reason: str,
    ) -> None:
        attempts = int(entry.get("failed_attempts") or 0) + 1
        entry["failed_attempts"] = attempts
        locked_out = attempts >= MAX_FAILED_ATTEMPTS_PER_CHALLENGE
        if locked_out:
            self._pending.pop(cid, None)
            self._mark_consumed_unlocked(cid, ts)
        self._audit(
            "pairing_failed",
            now=ts,
            challenge_id=cid,
            reason=reason,
            failed_attempts=attempts,
            locked_out=locked_out,
        )
        if locked_out:
            self._audit(
                "challenge_locked_out",
                now=ts,
                challenge_id=cid,
                reason=reason,
                failed_attempts=attempts,
            )

    # -- challenge lifecycle -------------------------------------------------

    def _prune_pending_unlocked(self, now: float) -> None:
        expired = [cid for cid, entry in self._pending.items() if now > entry["expires_at"]]
        for cid in expired:
            self._pending.pop(cid, None)

    def _mark_consumed_unlocked(self, challenge_id: str, now: float) -> None:
        self._consumed[challenge_id] = now
        self._consumed.move_to_end(challenge_id)
        while len(self._consumed) > MAX_CONSUMED_CHALLENGES:
            self._consumed.popitem(last=False)

    def create_challenge(
        self,
        host_hint: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        host = str(host_hint or "").strip()[:200]
        with self._lock:
            self._prune_pending_unlocked(ts)
            while len(self._pending) >= MAX_PENDING_CHALLENGES:
                self._pending.popitem(last=False)
            challenge_id = "ch_" + secrets.token_hex(8)
            secret = secrets.token_urlsafe(32)
            expires_at = ts + CHALLENGE_TTL_SEC
            sas = derive_sas(challenge_id, secret)
            self._pending[challenge_id] = {
                "challenge_id": challenge_id,
                "secret": secret,
                "sas": sas,
                "host": host,
                "created_at": ts,
                "expires_at": expires_at,
                "failed_attempts": 0,
            }
            qr_payload = json.dumps(
                {
                    "v": 1,
                    "host": host,
                    "challenge_id": challenge_id,
                    "secret": secret,
                    "exp": int(expires_at),
                },
                separators=(",", ":"),
            )
            qr_svg = _lan_hub.generate_qr_svg(qr_payload)
            self._audit(
                "challenge_created",
                now=ts,
                challenge_id=challenge_id,
                sas=sas,
                expires_at=_iso_utc(expires_at),
            )
            return {
                "ok": True,
                "challenge_id": challenge_id,
                "secret": secret,
                "sas": sas,
                "expires_at": int(expires_at),
                "ttl_sec": int(CHALLENGE_TTL_SEC),
                "qr_svg": qr_svg,
            }

    # -- pairing acceptance --------------------------------------------------

    def accept_pairing(
        self,
        *,
        challenge_id: Any,
        secret: Any,
        pubkey_b64: Any,
        proof_sig_b64: Any,
        label: Any,
        sas_confirmed: Any = False,
        now: float | None = None,
    ) -> tuple[bool, dict[str, Any], int]:
        ts = time.time() if now is None else float(now)

        if sas_confirmed is not True:
            return (
                False,
                {
                    "ok": False,
                    "error": "sas_confirmation_required",
                    "code": "sas_confirmation_required",
                    "message": "Confirm that the 8-character code matches on both screens before pairing.",
                },
                400,
            )

        if not isinstance(challenge_id, str) or not challenge_id.strip():
            return (
                False,
                {
                    "ok": False,
                    "error": "invalid_challenge_id",
                    "code": "invalid_challenge_id",
                },
                400,
            )
        cid = challenge_id.strip()

        if not isinstance(secret, str) or not secret.strip():
            return (
                False,
                {
                    "ok": False,
                    "error": "invalid_challenge_secret",
                    "code": "invalid_challenge_secret",
                },
                400,
            )
        cand_secret = secret.strip()

        try:
            clean_label = _validate_label(label)
        except ValueError as exc:
            return (
                False,
                {
                    "ok": False,
                    "error": "invalid_label",
                    "code": "invalid_label",
                    "message": str(exc),
                },
                400,
            )

        with self._lock:
            if cid in self._consumed:
                self._audit(
                    "pairing_failed",
                    now=ts,
                    challenge_id=cid,
                    reason="challenge_already_used",
                )
                return (
                    False,
                    {
                        "ok": False,
                        "error": "challenge_already_used",
                        "code": "challenge_already_used",
                        "message": "this code was already used — ask your desktop for a new one",
                    },
                    409,
                )

            entry = self._pending.get(cid)
            if entry is None:
                self._audit(
                    "pairing_failed",
                    now=ts,
                    challenge_id=cid,
                    reason="challenge_not_found",
                )
                return (
                    False,
                    {
                        "ok": False,
                        "error": "challenge_not_found",
                        "code": "challenge_not_found",
                    },
                    401,
                )

            if ts > float(entry["expires_at"]):
                self._pending.pop(cid, None)
                self._audit(
                    "pairing_failed",
                    now=ts,
                    challenge_id=cid,
                    reason="challenge_expired",
                )
                return (
                    False,
                    {
                        "ok": False,
                        "error": "challenge_expired",
                        "code": "challenge_expired",
                        "message": "This pairing code has expired — generate a new one on your desktop.",
                    },
                    401,
                )

            cand_secret_bytes = cand_secret.encode("utf-8") if isinstance(cand_secret, str) else b""
            expected_secret_bytes = str(entry["secret"]).encode("utf-8")
            if not hmac.compare_digest(cand_secret_bytes, expected_secret_bytes):
                self._record_failed_attempt_unlocked(cid, entry, ts, "invalid_challenge_secret")
                return (
                    False,
                    {
                        "ok": False,
                        "error": "invalid_challenge_secret",
                        "code": "invalid_challenge_secret",
                    },
                    401,
                )

            try:
                pubkey_bytes = _b64url_decode(pubkey_b64)
                if len(pubkey_bytes) != 32:
                    raise ValueError("Ed25519 public key must be 32 bytes")
                pubkey_obj = Ed25519PublicKey.from_public_bytes(pubkey_bytes)
            except (ValueError, TypeError):
                self._record_failed_attempt_unlocked(cid, entry, ts, "invalid_pubkey")
                return (
                    False,
                    {
                        "ok": False,
                        "error": "invalid_pubkey",
                        "code": "invalid_pubkey",
                        "message": "Invalid base64url-encoded 32-byte Ed25519 public key.",
                    },
                    400,
                )

            try:
                sig_bytes = _b64url_decode(proof_sig_b64)
                if len(sig_bytes) != 64:
                    raise ValueError("Ed25519 signature must be 64 bytes")
            except (ValueError, TypeError):
                self._record_failed_attempt_unlocked(cid, entry, ts, "invalid_proof_signature")
                return (
                    False,
                    {
                        "ok": False,
                        "error": "invalid_proof_signature",
                        "code": "invalid_proof_signature",
                        "message": "Invalid base64url-encoded 64-byte Ed25519 signature.",
                    },
                    401,
                )

            proof_msg = build_pair_proof_message(cid, entry["secret"], pubkey_bytes)
            try:
                pubkey_obj.verify(sig_bytes, proof_msg)
            except InvalidSignature:
                self._record_failed_attempt_unlocked(cid, entry, ts, "invalid_proof_signature")
                return (
                    False,
                    {
                        "ok": False,
                        "error": "invalid_proof_signature",
                        "code": "invalid_proof_signature",
                    },
                    401,
                )

            # Single-use consumption before issuing credentials.
            self._pending.pop(cid, None)
            self._mark_consumed_unlocked(cid, ts)

            state = self._load_state_unlocked()
            device_id = "dev_" + secrets.token_hex(6)
            created_iso = _iso_utc(ts)
            refresh_jti = secrets.token_hex(16)
            record = {
                "label": clean_label,
                "pubkey": _b64url_encode(pubkey_bytes),
                "created_at": created_iso,
                "last_seen": created_iso,
                "last_seen_ts": ts,
                "scopes": ["read"],  # Always read-only on pair (D-2A)
                "epoch": 1,
                "refresh_jti": refresh_jti,
            }
            state["devices"][device_id] = record
            self._save_state_unlocked(state)

            signing_key = self._signing_key_bytes(state)
            session_token = _sign_token(
                signing_key,
                {
                    "kind": "session",
                    "device_id": device_id,
                    "epoch": 1,
                    "scopes": ["read"],
                    "iat": int(ts),
                    "exp": int(ts + SESSION_TOKEN_TTL_SEC),
                },
            )
            refresh_token = _sign_token(
                signing_key,
                {
                    "kind": "refresh",
                    "device_id": device_id,
                    "epoch": 1,
                    "jti": refresh_jti,
                    "iat": int(ts),
                    "exp": int(ts + REFRESH_TOKEN_SLIDING_TTL_SEC),
                    "abs_exp": int(ts + REFRESH_TOKEN_ABSOLUTE_TTL_SEC),
                },
            )
            self._audit(
                "pairing_accepted",
                now=ts,
                device_id=device_id,
                label=clean_label,
                scopes=["read"],
            )
            return (
                True,
                {
                    "ok": True,
                    "device": _public_device_view(device_id, record),
                    "session_token": session_token,
                    "refresh_token": refresh_token,
                    "expires_in": SESSION_TOKEN_TTL_SEC,
                    "scopes": ["read"],
                },
                201,
            )

    # -- token verification --------------------------------------------------

    def verify_session_token(
        self,
        token: str | None,
        *,
        now: float | None = None,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        if not token or not isinstance(token, str):
            return False, None, "human_auth_required"
        ts = time.time() if now is None else float(now)
        with self._lock:
            state = self._load_state_unlocked()
            try:
                signing_key = self._signing_key_bytes(state)
            except (ValueError, KeyError):
                return False, None, "human_auth_required"

            payload = _verify_signed_token(signing_key, token)
            if payload is None or payload.get("kind") != "session":
                return False, None, "human_auth_required"

            exp = payload.get("exp")
            if not isinstance(exp, (int, float)) or ts > float(exp):
                return False, None, "session_expired"

            tok_scopes_raw = payload.get("scopes")
            if not isinstance(tok_scopes_raw, list):
                return False, None, "human_auth_required"
            for item in tok_scopes_raw:
                if str(item or "").strip().lower() not in ALLOWED_SCOPES:
                    return False, None, "forbidden_scope"

            device_id = str(payload.get("device_id") or "")
            record = state["devices"].get(device_id)
            if not isinstance(record, dict):
                return False, None, "human_auth_required"

            if int(record.get("epoch") or 1) != int(payload.get("epoch") or 0):
                return False, None, "human_auth_required"

            dev_scopes = _filter_scopes(record.get("scopes") or ["read"])
            effective_scopes = [s for s in _filter_scopes(tok_scopes_raw) if s in dev_scopes]
            if not effective_scopes:
                return False, None, "human_auth_required"

            last_seen_ts = float(record.get("last_seen_ts") or 0.0)
            if ts - last_seen_ts >= LAST_SEEN_WRITE_INTERVAL_SEC:
                record["last_seen"] = _iso_utc(ts)
                record["last_seen_ts"] = ts
                self._save_state_unlocked(state)

            return (
                True,
                {
                    "device_id": device_id,
                    "label": str(record.get("label") or ""),
                    "scopes": effective_scopes,
                    "epoch": int(record.get("epoch") or 1),
                },
                "ok",
            )

    # -- inventory & revocation ----------------------------------------------

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            state = self._load_state_unlocked()
            items = [
                _public_device_view(did, rec)
                for did, rec in state["devices"].items()
                if isinstance(rec, dict)
            ]
            items.sort(key=lambda d: d.get("created_at") or "", reverse=True)
            return items

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._load_state_unlocked()
            rec = state["devices"].get(str(device_id or ""))
            if not isinstance(rec, dict):
                return None
            return _public_device_view(str(device_id), rec)

    def revoke_device(
        self,
        device_id: str,
        *,
        confirm_label: str | None = None,
        now: float | None = None,
    ) -> tuple[bool, dict[str, Any], int]:
        ts = time.time() if now is None else float(now)
        did = str(device_id or "").strip()
        with self._lock:
            state = self._load_state_unlocked()
            rec = state["devices"].get(did)
            if not isinstance(rec, dict):
                return (
                    False,
                    {
                        "ok": False,
                        "error": "device_not_found",
                        "code": "device_not_found",
                    },
                    404,
                )
            label = str(rec.get("label") or "")
            if confirm_label is not None:
                if not isinstance(confirm_label, str) or not hmac.compare_digest(
                    confirm_label, label
                ):
                    return (
                        False,
                        {
                            "ok": False,
                            "error": "confirm_label_mismatch",
                            "code": "confirm_label_mismatch",
                            "message": "Confirmation label must match the device label exactly (case-sensitive).",
                        },
                        400,
                    )
            old_epoch = int(rec.get("epoch") or 1)
            del state["devices"][did]
            state["revoked_epochs"][did] = old_epoch + 1
            self._save_state_unlocked(state)
            self._audit("device_revoked", now=ts, device_id=did, label=label)
            return (
                True,
                {
                    "ok": True,
                    "revoked": True,
                    "device_id": did,
                    "label": label,
                },
                200,
            )

    def revoke_all_devices(
        self,
        *,
        reason: str = "hub_token_rotated",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            state = self._load_state_unlocked()
            count = len(state["devices"])
            for did, rec in state["devices"].items():
                old_epoch = int(rec.get("epoch") or 1) if isinstance(rec, dict) else 1
                state["revoked_epochs"][did] = max(
                    int(state["revoked_epochs"].get(did) or 0),
                    old_epoch + 1,
                )
            state["devices"] = {}
            state["signing_key_b64"] = _b64url_encode(secrets.token_bytes(32))
            self._pending.clear()
            self._save_state_unlocked(state)
            self._audit(
                "all_devices_revoked",
                now=ts,
                reason=str(reason or "hub_token_rotated")[:64],
                count=count,
            )
            return {
                "ok": True,
                "revoked_count": count,
                "reason": str(reason or "hub_token_rotated")[:64],
            }

    def list_audit_events(
        self,
        *,
        device_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        try:
            lim = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            lim = 20
        did_filter = str(device_id or "").strip() or None
        if not self.audit_path.is_file():
            return []
        try:
            lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        events: list[dict[str, Any]] = []
        for raw_line in reversed(lines):
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if did_filter and ev.get("device_id") != did_filter:
                continue
            # Defensive redaction on read as well.
            clean = {k: v for k, v in ev.items() if k not in _REDACTED_AUDIT_FIELDS}
            events.append(clean)
            if len(events) >= lim:
                break
        return events


def get_registry() -> DevicePairingRegistry:
    """Return the process-wide registry bound to the currently resolved paths."""
    global _SINGLETON_REGISTRY, _SINGLETON_PATHS
    cur_paths = (_resolve_devices_path(), _resolve_audit_path())
    with _REGISTRY_LOCK:
        if _SINGLETON_REGISTRY is None or _SINGLETON_PATHS != cur_paths:
            _SINGLETON_REGISTRY = DevicePairingRegistry(
                devices_path=cur_paths[0],
                audit_path=cur_paths[1],
            )
            _SINGLETON_PATHS = cur_paths
        return _SINGLETON_REGISTRY
