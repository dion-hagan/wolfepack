"""Mobile Companion M3-C backend primitives (wp-kzl.8).

Pure-stdlib module providing:
- Contract version pinning constants (``COMPANION_CONTRACT_VERSION``,
  ``MIN_CLIENT_CONTRACT_VERSION``).
- ``MobileEventRing`` — thread-safe bounded monotonic event ring supporting
  SSE ``Last-Event-ID`` replay and ``resync_required`` gap detection.
- ``IdempotentOutboxGuard`` — bounded 24h-TTL deduplication guard keyed by
  ``(device_id, idempotency_key)`` that structurally refuses Tier-3 actions
  (``403 mobile_tier3_forbidden``) so they are never queued or replayed.
- ``NotificationPrefsStore`` — per-device opt-in default-off notification
  preferences with strict ``bool`` validation and atomic ``0o600`` persistence.
"""

from __future__ import annotations

import collections
import json
import os
import pathlib
import secrets
import threading
import time
from typing import Any

import lan_devices as _lan_devices
import lan_hub as _lan_hub

# ---------------------------------------------------------------------------
# Contract version pinning
# ---------------------------------------------------------------------------

COMPANION_CONTRACT_VERSION = "1.0.0"
MIN_CLIENT_CONTRACT_VERSION = "1.0.0"

CONTRACT_FEATURES: dict[str, bool] = {
    "sse_last_event_id": True,
    "offline_cache": True,
    "tier2_outbox": True,
    "tier3_grantable": False,
}

# ---------------------------------------------------------------------------
# Defaults & sandboxable paths
# ---------------------------------------------------------------------------

DEFAULT_EVENT_RING_SIZE = 256
DEFAULT_OUTBOX_TTL_SEC = 24 * 3600
DEFAULT_OUTBOX_MAX_ENTRIES = 4096

DEFAULT_NOTIFICATION_PREFS_PATH = (
    pathlib.Path.home() / ".wolfepack" / "mobile-notification-prefs.json"
)

DEFAULT_NOTIFICATION_PREFS: dict[str, bool] = {
    "enabled": False,
    "incidents_p0": False,
    "approvals_tier2": False,
    "milestone_ships": False,
    "quiet_hours_respect": True,
}

_ALLOWED_PREF_KEYS = frozenset(DEFAULT_NOTIFICATION_PREFS.keys())


def _iso_utc(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(val))


def _resolve_prefs_path(path: pathlib.Path | str | None = None) -> pathlib.Path:
    if path is not None:
        return pathlib.Path(path)
    env_override = os.environ.get("WOLFEPACK_MOBILE_NOTIFICATION_PREFS_PATH", "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    return DEFAULT_NOTIFICATION_PREFS_PATH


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


def contract_payload() -> dict[str, Any]:
    """Return the versioned Mobile Companion capability contract."""
    return {
        "ok": True,
        "contract_version": COMPANION_CONTRACT_VERSION,
        "min_client_version": MIN_CLIENT_CONTRACT_VERSION,
        "features": dict(CONTRACT_FEATURES),
    }


# ---------------------------------------------------------------------------
# SSE Last-Event-ID bounded ring buffer
# ---------------------------------------------------------------------------


class MobileEventRing:
    """Thread-safe bounded monotonic ring buffer for mobile SSE replay."""

    def __init__(self, max_events: int = DEFAULT_EVENT_RING_SIZE) -> None:
        if int(max_events) < 1:
            raise ValueError("max_events must be >= 1")
        self.max_events = int(max_events)
        self._lock = threading.Lock()
        self._seq = 0
        self._events: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=self.max_events
        )

    @property
    def latest_event_id(self) -> int:
        with self._lock:
            return self._seq

    def append(self, event_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Append an event with the next monotonic ``event_id`` and return it."""
        etype = str(event_type or "message").strip() or "message"
        data = dict(payload) if isinstance(payload, dict) else {}
        with self._lock:
            self._seq += 1
            entry = {
                "event_id": self._seq,
                "event_type": etype,
                "payload": data,
                "ts": _iso_utc(),
            }
            self._events.append(entry)
            return dict(entry)

    def since(self, last_event_id: int | str | None) -> tuple[list[dict[str, Any]], bool]:
        """Return ``(events, resync_required)`` strictly after *last_event_id*.

        Signals ``resync_required=True`` when:
        - *last_event_id* is older than the oldest retained event (gap exceeds ring), or
        - *last_event_id* is ahead of the current monotonic head (e.g. server restart).
        """
        if last_event_id is None or str(last_event_id).strip() == "":
            return [], False
        try:
            cursor = int(str(last_event_id).strip())
        except (TypeError, ValueError):
            return [], True
        if cursor < 0:
            return [], True

        with self._lock:
            if not self._events:
                return ([], True) if cursor > 0 else ([], False)
            head_id = self._events[-1]["event_id"]
            oldest_id = self._events[0]["event_id"]
            if cursor > head_id:
                return [], True
            if cursor == head_id:
                return [], False
            if cursor < oldest_id - 1:
                return [], True
            replayed = [dict(ev) for ev in self._events if ev["event_id"] > cursor]
            return replayed, False

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._seq = 0


# ---------------------------------------------------------------------------
# Tier-2 Idempotent Outbox Guard (Tier-3 structurally refused)
# ---------------------------------------------------------------------------


class IdempotentOutboxGuard:
    """Bounded 24h-TTL deduplication guard for replayed Tier-2 mobile actions."""

    def __init__(
        self,
        *,
        ttl_sec: float = DEFAULT_OUTBOX_TTL_SEC,
        max_entries: int = DEFAULT_OUTBOX_MAX_ENTRIES,
    ) -> None:
        self.ttl_sec = float(ttl_sec)
        self.max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._seen: collections.OrderedDict[tuple[str, str], dict[str, Any]] = (
            collections.OrderedDict()
        )

    def _prune_unlocked(self, now: float) -> None:
        cutoff = now - self.ttl_sec
        expired = [k for k, v in self._seen.items() if float(v.get("ts") or 0.0) <= cutoff]
        for key in expired:
            self._seen.pop(key, None)
        while len(self._seen) > self.max_entries:
            self._seen.popitem(last=False)

    def check_or_record(
        self,
        device_id: str,
        idempotency_key: str,
        method: str,
        path: str,
        *,
        response: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> tuple[bool, dict[str, Any], int]:
        """Validate Tier-2 eligibility and atomically deduplicate ``(device_id, key)``.

        Returns ``(accepted, body, http_status)``.
        - Tier-3 actions are **always** refused with ``403 mobile_tier3_forbidden``
          and are never recorded or replayed.
        - Duplicate keys inside the 24h TTL return ``(False, {..., duplicate: True}, 200)``.
        """
        if _lan_devices.is_mobile_tier3_route(method, path):
            return (
                False,
                {
                    "ok": False,
                    "code": "mobile_tier3_forbidden",
                    "error": "Tier-3 actions are structurally forbidden and cannot be queued or replayed.",
                },
                403,
            )

        dev = str(device_id or "").strip()
        key = str(idempotency_key or "").strip()
        if not dev or not key or len(key) > 128:
            return (
                False,
                {
                    "ok": False,
                    "code": "invalid_idempotency_key",
                    "error": "A non-empty device_id and idempotency_key (<=128 chars) are required.",
                },
                400,
            )

        ts = time.time() if now is None else float(now)
        cache_key = (dev, key)
        with self._lock:
            self._prune_unlocked(ts)
            existing = self._seen.get(cache_key)
            if existing is not None:
                return (
                    False,
                    {
                        "ok": True,
                        "duplicate": True,
                        "code": "idempotent_replay",
                        "idempotency_key": key,
                        "cached_response": existing.get("response"),
                    },
                    200,
                )
            self._seen[cache_key] = {
                "ts": ts,
                "method": str(method or "").upper(),
                "path": str(path or ""),
                "response": dict(response) if isinstance(response, dict) else None,
            }
            self._prune_unlocked(ts)
            return (
                True,
                {
                    "ok": True,
                    "duplicate": False,
                    "idempotency_key": key,
                },
                200,
            )

    def record_response(
        self,
        device_id: str,
        idempotency_key: str,
        response: dict[str, Any],
    ) -> None:
        cache_key = (str(device_id or "").strip(), str(idempotency_key or "").strip())
        with self._lock:
            entry = self._seen.get(cache_key)
            if entry is not None:
                entry["response"] = dict(response) if isinstance(response, dict) else None


# ---------------------------------------------------------------------------
# Per-device opt-in default-off Notification Preferences Store
# ---------------------------------------------------------------------------


class NotificationPrefsStore:
    """Persistent per-device notification preferences (opt-in, default-off)."""

    def __init__(self, prefs_path: pathlib.Path | str | None = None) -> None:
        self.prefs_path = _resolve_prefs_path(prefs_path)
        self._lock = threading.RLock()

    def _load_unlocked(self) -> dict[str, Any]:
        if self.prefs_path.is_file():
            try:
                raw = json.loads(self.prefs_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("devices"), dict):
                    return raw
            except (OSError, ValueError):
                pass
        return {"version": 1, "devices": {}}

    def get(self, device_id: str) -> dict[str, bool]:
        dev = str(device_id or "").strip() or "default"
        with self._lock:
            state = self._load_unlocked()
            stored = state.get("devices", {}).get(dev)
            merged = dict(DEFAULT_NOTIFICATION_PREFS)
            if isinstance(stored, dict):
                for key in _ALLOWED_PREF_KEYS:
                    if isinstance(stored.get(key), bool):
                        merged[key] = stored[key]
            return merged

    def update(self, device_id: str, updates: Any) -> tuple[bool, dict[str, Any], int]:
        dev = str(device_id or "").strip()
        if not dev:
            return False, {"ok": False, "code": "invalid_device_id", "error": "device_id is required"}, 400
        if not isinstance(updates, dict) or not updates:
            return False, {"ok": False, "code": "invalid_payload", "error": "JSON object of boolean preferences required"}, 400

        validated: dict[str, bool] = {}
        for key, value in updates.items():
            if key not in _ALLOWED_PREF_KEYS:
                return (
                    False,
                    {
                        "ok": False,
                        "code": "unknown_preference_key",
                        "key": str(key),
                        "error": f"Unknown notification preference key: {key}",
                    },
                    400,
                )
            if not isinstance(value, bool):
                return (
                    False,
                    {
                        "ok": False,
                        "code": "invalid_preference_value",
                        "key": str(key),
                        "error": f"Preference '{key}' must be a boolean",
                    },
                    400,
                )
            validated[key] = value

        with self._lock:
            state = self._load_unlocked()
            devices = state.setdefault("devices", {})
            current = dict(DEFAULT_NOTIFICATION_PREFS)
            prev = devices.get(dev)
            if isinstance(prev, dict):
                for k in _ALLOWED_PREF_KEYS:
                    if isinstance(prev.get(k), bool):
                        current[k] = prev[k]
            current.update(validated)
            devices[dev] = current
            _atomic_write_json(self.prefs_path, state)
            return True, {"ok": True, "device_id": dev, "prefs": dict(current)}, 200

    def clear(self, device_id: str) -> bool:
        """Delete stored notification preferences for a single revoked device."""
        dev = str(device_id or "").strip()
        if not dev:
            return False
        with self._lock:
            state = self._load_unlocked()
            devices = state.get("devices")
            if not isinstance(devices, dict) or dev not in devices:
                return False
            del devices[dev]
            _atomic_write_json(self.prefs_path, state)
            return True

    def clear_devices(self, device_ids: list[str] | tuple[str, ...]) -> int:
        """Delete stored notification preferences for the given device IDs."""
        targets = {str(did or "").strip() for did in (device_ids or ()) if str(did or "").strip()}
        if not targets:
            return 0
        with self._lock:
            state = self._load_unlocked()
            devices = state.get("devices")
            if not isinstance(devices, dict):
                return 0
            removed = 0
            for dev in targets:
                if dev in devices:
                    del devices[dev]
                    removed += 1
            if removed:
                _atomic_write_json(self.prefs_path, state)
            return removed


# ---------------------------------------------------------------------------
# Module singletons
# ---------------------------------------------------------------------------

_SINGLETON_LOCK = threading.RLock()
_EVENT_RING = MobileEventRing()
_OUTBOX_GUARD = IdempotentOutboxGuard()
_PREFS_STORE: NotificationPrefsStore | None = None
_PREFS_STORE_PATH: pathlib.Path | None = None


def get_event_ring() -> MobileEventRing:
    return _EVENT_RING


def get_outbox_guard() -> IdempotentOutboxGuard:
    return _OUTBOX_GUARD


def get_notification_prefs_store() -> NotificationPrefsStore:
    global _PREFS_STORE, _PREFS_STORE_PATH
    resolved = _resolve_prefs_path()
    with _SINGLETON_LOCK:
        if _PREFS_STORE is None or _PREFS_STORE_PATH != resolved:
            _PREFS_STORE = NotificationPrefsStore(prefs_path=resolved)
            _PREFS_STORE_PATH = resolved
        return _PREFS_STORE
