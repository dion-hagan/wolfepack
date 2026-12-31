"""Unified Alert & Notification Sinks engine (``notifier.v1``) — Bead wp-3qi.12.

Stdlib only; **zero plugin code execution at discovery time** — this module
mirrors :mod:`plugin_themes`: it reads ``plugins/*/plugin.json`` manifests that
declare ``contributes.notifiers`` from two roots and serves the frozen
``wolfeden-plugin-notifiers.v1`` JSON contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or, mirroring
   :mod:`plugin_export`'s Zone B resolution, ``WOLFEPACK_HOME/plugins``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.notifiers`` are exposed. Invalid, unreadable or symlink-escaping
plugins are skipped and reported in ``errors`` without breaking discovery of
the rest. A user plugin re-declaring the same globally unique sink key
``notifier:<plugin_id>:<notifier_id>`` overrides its bundled counterpart.

The runtime half (:class:`PluginNotifierBus`) fans the four canonical WolfeDen
signals (``incident``, ``attention``, ``celebrate``, ``calm``) out to every
registered sink subscribed to the signal, with:

* per-sink cooldowns (``cooldownSec``) — one ``last_sent`` stamp per sink,
  refreshed only on a real delivery, so quiet-hour/cooldown/error outcomes
  never re-arm or burn it;
* quiet hours (``quietHours``) with both range shapes the manifest validator
  accepts — daytime (``startHour < endHour``, e.g. ``9..17``) and overnight
  wrap-around (``startHour > endHour``, e.g. the ``22..7`` window
  ``local.hue-alerts`` ships) — plus a ``bypassSignals`` escape hatch so
  ``incident`` keeps ringing at 3 a.m. while ``celebrate`` stays silent;
* ``offlinePolicy`` handling when a sink's worker reports
  ``standby_degraded``: ``standby_degraded`` (report it, never trip a circuit
  breaker), ``drop``, or ``queue`` (bounded per-sink pending queue, oldest
  dropped past 64, replayed by :meth:`PluginNotifierBus.drain_queued`);
* fan-out error isolation — one throwing sink never blocks its siblings; the
  exception type name is the only detail kept;
* a bounded audit ring of the last 100 per-sink outcomes.

The bus serialises every :meth:`~PluginNotifierBus.dispatch` /
:meth:`~PluginNotifierBus.drain_queued` call under a single ``threading.RLock``:
alert fan-out is low-rate by design, and holding the lock across the
``rpc_caller`` round-trip keeps every state transition (cooldown stamps, queue
appends, audit ring) race-free without per-sink locking. A production wiring
that expects slow worker RPCs should wrap ``rpc_caller`` in the plugin
runtime's ``timeoutMs`` budget so one hung sink cannot stall the bus.

server.py keeps only the thin delegation (Monolith Freeze, section 22):

    import plugin_notifiers as _plugin_notifiers
    if _plugin_notifiers.handle_get_plugin_notifiers(self, path):
        return
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import plugin_contracts as pc

__all__ = [
    "NOTIFIERS_SCHEMA",
    "NOTIFIERS_ROUTE_PATH",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_plugin_notifiers",
    "is_in_quiet_hours",
    "PluginNotifierBus",
]

NOTIFIERS_SCHEMA = "wolfeden-plugin-notifiers.v1"
NOTIFIERS_ROUTE_PATH = "/api/plugins/notifiers"

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Bound on the pending queue of a single ``offlinePolicy: "queue"`` sink.
_MAX_QUEUE_PER_SINK = 64

#: Bound on the bus audit ring (per-sink outcomes, oldest evicted first).
_AUDIT_LIMIT = 100

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)

#: Default offline policy for sinks that do not declare one.
_DEFAULT_OFFLINE_POLICY = "standby_degraded"

#: ``rpc:`` prefix stripped from a manifest ``action`` to get the RPC method.
_RPC_PREFIX = "rpc:"


def _repo_root() -> Path:
    """Repo root (``packages/wolfeden/../..``) for bundled-plugin discovery."""
    return Path(__file__).resolve().parents[2]


def default_bundled_plugins_dir() -> Path:
    """Bundled ``plugins/`` directory shipped with the repo."""
    return _repo_root() / "plugins"


def default_user_plugins_dir() -> Path:
    """Zone B user plugins root.

    Resolution order (mirrors :func:`plugin_export._plugins_root` plus the
    wp-3qi.8 override): explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
    ``WOLFEPACK_HOME/plugins``, then ``~/.wolfepack/plugins``.
    """
    env_override = str(os.environ.get("WOLFEPACK_USER_PLUGINS_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
    wolf_home = str(os.environ.get("WOLFEPACK_HOME") or "").strip()
    if wolf_home:
        return Path(wolf_home).expanduser() / "plugins"
    return Path.home() / ".wolfepack" / "plugins"


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _redact_paths(message: str) -> str:
    """Scrub raw host filesystem paths from error messages."""
    return _HOST_PATH_RE.sub("<path>", message)


def _error_entry(plugin_id: str, source: str, code: str, message: str) -> dict[str, str]:
    return {
        "pluginId": plugin_id,
        "source": source,
        "code": code,
        "message": _redact_paths(message),
    }


def _record_error(
    errors: list[dict[str, str]],
    plugin_id: str,
    source: str,
    code: str,
    message: str,
) -> None:
    """Append a sanitized error entry unless the response error cap is reached."""
    if len(errors) >= _MAX_ERRORS:
        return
    errors.append(_error_entry(plugin_id, source, code, message))


def _read_manifest_json(manifest_path: Path) -> Any:
    """Read plugin.json bytes; reject BOMs and non-object roots (house style)."""
    raw = manifest_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("plugin.json must be UTF-8 without BOM")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")
    return data


def _normalize_plugin_notifiers(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY notifier manifest into frozen-contract sink records.

    Only the frozen ``notifier.v1`` keys are carried across: unknown legacy
    keys inside ``quietHours`` (e.g. hue-alerts' ``incidentDeskOnly``) are
    dropped — a graduation slice maps them onto ``bypassSignals`` explicitly.
    """
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    for notif in manifest.get("contributes", {}).get("notifiers", []):
        if not isinstance(notif, dict):
            continue
        nid = notif.get("id")
        action = notif.get("action")
        if not isinstance(nid, str) or not nid:
            continue  # validate_manifest already rejected bad ids; be defensive.
        if not isinstance(action, str) or not action.startswith(_RPC_PREFIX) or len(action) <= len(_RPC_PREFIX):
            continue  # validate_manifest already rejected bad actions; be defensive.

        name = notif.get("name")
        record: dict[str, Any] = {
            "sinkKey": f"notifier:{plugin_id}:{nid}",
            "id": nid,
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "name": name if isinstance(name, str) else nid,
            "signals": [s for s in (notif.get("signals") or []) if isinstance(s, str)],
            "action": action,
        }
        cooldown = notif.get("cooldownSec")
        record["cooldownSec"] = (
            cooldown
            if isinstance(cooldown, int) and not isinstance(cooldown, bool) and cooldown >= 0
            else 0
        )
        quiet = notif.get("quietHours")
        if isinstance(quiet, dict):
            quiet_norm: dict[str, Any] = {}
            start_hour = quiet.get("startHour")
            end_hour = quiet.get("endHour")
            if isinstance(start_hour, int) and not isinstance(start_hour, bool) and 0 <= start_hour <= 23:
                quiet_norm["startHour"] = start_hour
            if isinstance(end_hour, int) and not isinstance(end_hour, bool) and 0 <= end_hour <= 23:
                quiet_norm["endHour"] = end_hour
            bypass = quiet.get("bypassSignals")
            if isinstance(bypass, list):
                quiet_norm["bypassSignals"] = [s for s in bypass if isinstance(s, str)]
            if quiet_norm:
                record["quietHours"] = quiet_norm
        policy = notif.get("offlinePolicy")
        record["offlinePolicy"] = (
            policy
            if isinstance(policy, str) and policy in pc.NOTIFIER_OFFLINE_POLICIES
            else _DEFAULT_OFFLINE_POLICY
        )
        records.append(record)
    return records


def _scan_root(root: Path, source: str, errors: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Collect normalized notifier records from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    notifiers: list[dict[str, Any]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return notifiers  # Root absent or unreadable: nothing contributed from here.

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            if not entry.is_dir():
                continue
            manifest_path = entry / "plugin.json"
            if not manifest_path.is_file():
                continue
            # Defence in depth: never load through symlinks that escape the root.
            if entry.is_symlink():
                _record_error(
                    errors, pid, source, "PLUGIN_SYMLINK_SKIPPED",
                    "plugin directories that are symlinks are not loaded",
                )
                continue
            resolved_dir = entry.resolve(strict=False)
            if not _is_under(resolved_dir, root_resolved):
                _record_error(
                    errors, pid, source, "PLUGIN_DIR_ESCAPES_ROOT",
                    "resolved plugin directory escapes the plugins root; refusing",
                )
                continue
            resolved_manifest = manifest_path.resolve(strict=False)
            if not _is_under(resolved_manifest, resolved_dir):
                _record_error(
                    errors, pid, source, "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json resolves outside its plugin directory; refusing",
                )
                continue
            if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                _record_error(
                    errors, pid, source, "MANIFEST_TOO_LARGE",
                    f"plugin.json exceeds {_MAX_MANIFEST_BYTES} bytes",
                )
                continue
            data = _read_manifest_json(manifest_path)

            stage = "validate"
            contributes = data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            if "notifiers" not in contributes:
                continue  # Not a notifier plugin: nothing to expose, and not an error.

            validation = pc.validate_manifest(data)
            if not validation["ok"]:
                first = validation["errors"][0]
                _record_error(
                    errors, pid, source, str(first["code"]),
                    f"{first['field']}: {first['message']} "
                    f"({len(validation['errors'])} error(s))",
                )
                continue
            preflight = pc.preflight_plugin(data)
            if preflight.get("verdict") != "READY":
                _record_error(
                    errors, pid, source, "PREFLIGHT_NOT_READY",
                    f"preflight verdict {preflight.get('verdict')!r}",
                )
                continue
            notifiers.extend(_normalize_plugin_notifiers(data, source))
        except OSError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})",
            )
        except RecursionError:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: manifest exceeds maximum nesting depth",
            )
        except ValueError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: invalid plugin.json ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
        except Exception as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
    return notifiers


def discover_plugin_notifiers(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-notifiers.v1`` payload.

    Bundled sinks are listed first; a user plugin re-declaring the same sink
    key ``notifier:<plugin_id>:<notifier_id>`` overrides its bundled
    counterpart (first-seen position is kept). Explicit ``bundled_dir`` /
    ``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    merged: dict[str, dict[str, Any]] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        for record in _scan_root(root, source, errors):
            merged[str(record["sinkKey"])] = record

    return {
        "ok": True,
        "schema": NOTIFIERS_SCHEMA,
        "notifiers": list(merged.values()),
        "errors": errors,
    }


def is_in_quiet_hours(quiet_hours: dict[str, Any] | None, hour: int) -> bool:
    """True when *hour* (local 0..23) falls inside the sink's quiet window.

    Handles both range shapes the manifest validator accepts:

    * daytime ranges (``startHour < endHour``, e.g. ``9..17``): quiet when
      ``startHour <= hour < endHour``;
    * overnight wrap-around ranges (``startHour > endHour``, e.g. ``22..7`` —
      the shape ``local.hue-alerts`` ships): quiet when ``hour >= startHour``
      or ``hour < endHour``;
    * ``startHour == endHour`` is a zero-length window: never quiet.

    Anything malformed (missing or invalid hours, a non-int *hour* outside
    0..23, a non-dict *quiet_hours*) counts as "not quiet": a broken config
    must never silently mute a sink.
    """
    if not isinstance(quiet_hours, dict):
        return False
    start = quiet_hours.get("startHour")
    end = quiet_hours.get("endHour")
    if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start <= 23:
        return False
    if isinstance(end, bool) or not isinstance(end, int) or not 0 <= end <= 23:
        return False
    if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
        return False
    if start == end:
        return False  # Zero-length window: quiet hours disabled.
    if start < end:
        return start <= hour < end  # Daytime range.
    return hour >= start or hour < end  # Overnight wrap-around range.


class PluginNotifierBus:
    """Thread-safe fan-out dispatcher for ``notifier.v1`` sinks.

    Sinks are registered from :func:`discover_plugin_notifiers` records (or
    hand-built dicts with the same shape) and addressed by the globally unique
    key ``notifier:<plugin_id>:<notifier_id>``. Every :meth:`dispatch` call
    evaluates each sink subscribed to the signal independently — one throwing
    sink never blocks its siblings — and returns a structured summary::

        {
            "ok": True,
            "signal": "incident",
            "matched": 2,          # sinks subscribed to the signal
            "delivered": 1,        # outcome "delivered"
            "suppressed": 1,       # "suppressed_quiet_hours" + "suppressed_cooldown"
            "standby_degraded": 0, # sink reported standby_degraded, policy says report
            "queued": 0,           # "queued_offline" (policy "queue")
            "dropped": 0,          # "dropped_offline" (policy "drop"); additive counter
            "errors": 0,           # "error" (rpc_caller raised; type name only)
            "results": [ {...}, ... ],  # one entry per matched sink, in registration order
        }

    Per-sink outcome vocabulary (``results[i]["outcome"]``): ``delivered``,
    ``suppressed_quiet_hours``, ``suppressed_cooldown``, ``standby_degraded``,
    ``dropped_offline``, ``queued_offline``, ``error``.

    Cooldown semantics: one ``last_sent`` stamp per sink (across all signals),
    refreshed only by a real delivery — suppression, standby, drop and error
    outcomes never touch it. ``bypass_cooldown=True`` skips the gate but still
    refreshes the stamp on delivery.

    Queue semantics: only ``offlinePolicy: "queue"`` sinks accumulate pending
    items (bounded at ``max_queue_per_sink``, oldest dropped past the bound);
    :meth:`drain_queued` replays them oldest-first when the worker is healthy
    again. Items that fail or are still ``standby_degraded`` stay queued.

    Audit: every per-sink outcome of :meth:`dispatch` and :meth:`drain_queued`
    lands in a bounded ring (``audit_limit``, oldest evicted first), each entry
    carrying a monotonic ``seq`` so operators can tell eviction from quiet.
    """

    def __init__(
        self,
        *,
        max_queue_per_sink: int = _MAX_QUEUE_PER_SINK,
        audit_limit: int = _AUDIT_LIMIT,
    ) -> None:
        if isinstance(max_queue_per_sink, bool) or not isinstance(max_queue_per_sink, int) or max_queue_per_sink < 1:
            raise ValueError("max_queue_per_sink must be an integer >= 1")
        if isinstance(audit_limit, bool) or not isinstance(audit_limit, int) or audit_limit < 1:
            raise ValueError("audit_limit must be an integer >= 1")
        self._max_queue_per_sink = max_queue_per_sink
        #: RLock held across whole dispatch/drain calls — see module docstring.
        self._lock = threading.RLock()
        self._sinks: dict[str, dict[str, Any]] = {}
        self._last_sent: dict[str, float] = {}
        self._queues: dict[str, deque] = {}
        self._audit: deque = deque(maxlen=audit_limit)
        self._event_seq = 0

    # -- registration ---------------------------------------------------------

    def register(self, sink: dict[str, Any]) -> str:
        """Validate one sink record and register it; return its sink key.

        Raises ``ValueError`` on a malformed record or a duplicate sink key.
        The stored record is a normalized copy; later mutation of *sink* has
        no effect on the bus.
        """
        if not isinstance(sink, dict):
            raise ValueError("sink record must be a dict")
        plugin_id = sink.get("pluginId")
        notifier_id = sink.get("id")
        if not isinstance(plugin_id, str) or not plugin_id:
            raise ValueError("sink record requires a non-empty string 'pluginId'")
        if not isinstance(notifier_id, str) or not notifier_id:
            raise ValueError("sink record requires a non-empty string 'id'")
        expected_key = f"notifier:{plugin_id}:{notifier_id}"
        sink_key = sink.get("sinkKey")
        if sink_key != expected_key:
            raise ValueError(f"sinkKey {sink_key!r} does not match the required format {expected_key!r}")

        action = sink.get("action")
        if (
            not isinstance(action, str)
            or not action.startswith(_RPC_PREFIX)
            or len(action) <= len(_RPC_PREFIX)
        ):
            raise ValueError(f"sink {expected_key!r}: action must match 'rpc:<method>'")

        signals = sink.get("signals")
        if (
            not isinstance(signals, list)
            or not signals
            or not all(isinstance(s, str) and s in pc.VALID_NOTIFIER_SIGNALS for s in signals)
        ):
            raise ValueError(
                f"sink {expected_key!r}: signals must be a non-empty list in {sorted(pc.VALID_NOTIFIER_SIGNALS)}"
            )

        cooldown = sink.get("cooldownSec", 0)
        if isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 0:
            raise ValueError(f"sink {expected_key!r}: cooldownSec must be an integer >= 0")

        quiet_hours: dict[str, Any] | None = None
        raw_quiet = sink.get("quietHours")
        if raw_quiet is not None:
            if not isinstance(raw_quiet, dict):
                raise ValueError(f"sink {expected_key!r}: quietHours must be an object")
            start = raw_quiet.get("startHour")
            end = raw_quiet.get("endHour")
            for label, hr in (("startHour", start), ("endHour", end)):
                if isinstance(hr, bool) or not isinstance(hr, int) or not 0 <= hr <= 23:
                    raise ValueError(
                        f"sink {expected_key!r}: quietHours.{label} must be an integer between 0 and 23"
                    )
            quiet_hours = {"startHour": start, "endHour": end}
            bypass = raw_quiet.get("bypassSignals")
            if bypass is not None:
                if (
                    not isinstance(bypass, list)
                    or not all(isinstance(s, str) and s in pc.VALID_NOTIFIER_SIGNALS for s in bypass)
                ):
                    raise ValueError(
                        f"sink {expected_key!r}: quietHours.bypassSignals must be a list of signals in "
                        f"{sorted(pc.VALID_NOTIFIER_SIGNALS)}"
                    )
                quiet_hours["bypassSignals"] = list(bypass)

        policy = sink.get("offlinePolicy", _DEFAULT_OFFLINE_POLICY)
        if not isinstance(policy, str) or policy not in pc.NOTIFIER_OFFLINE_POLICIES:
            raise ValueError(
                f"sink {expected_key!r}: offlinePolicy must be one of "
                f"{sorted(pc.NOTIFIER_OFFLINE_POLICIES)}"
            )

        record: dict[str, Any] = {
            "sinkKey": sink_key,
            "id": notifier_id,
            "pluginId": plugin_id,
            "pluginName": str(sink.get("pluginName", "") or ""),
            "pluginVersion": str(sink.get("pluginVersion", "") or ""),
            "source": str(sink.get("source", "") or ""),
            "name": str(sink.get("name", "") or notifier_id),
            "signals": list(signals),
            "action": action,
            "cooldownSec": cooldown,
            "offlinePolicy": policy,
        }
        if quiet_hours is not None:
            record["quietHours"] = quiet_hours

        with self._lock:
            if sink_key in self._sinks:
                raise ValueError(f"sink {sink_key!r} is already registered")
            self._sinks[sink_key] = record
        return sink_key

    def sinks(self) -> dict[str, dict[str, Any]]:
        """Deep copy of the registered sink records, keyed by sink key."""
        with self._lock:
            return copy.deepcopy(self._sinks)

    def recent_audit(self) -> list[dict[str, Any]]:
        """Copy of the audit ring, oldest first (bounded at ``audit_limit``)."""
        with self._lock:
            return list(self._audit)

    def clear(self) -> None:
        """Drop every sink, cooldown stamp, pending queue and audit entry.

        Intended for production plugin-reload paths that rebuild the bus
        registration from a fresh discovery payload.
        """
        with self._lock:
            self._sinks.clear()
            self._last_sent.clear()
            self._queues.clear()
            self._audit.clear()
            self._event_seq = 0

    # -- dispatch ---------------------------------------------------------------

    def dispatch(
        self,
        signal: str,
        payload: dict[str, Any] | None = None,
        *,
        rpc_caller: Any,
        now: float | None = None,
        local_hour: int | None = None,
        bypass_cooldown: bool = False,
    ) -> dict[str, Any]:
        """Fan *signal* out to every registered sink subscribed to it.

        ``rpc_caller(plugin_id, rpc_method, rpc_payload)`` invokes the sink's
        worker: ``rpc_method`` is the manifest ``action`` with its ``rpc:``
        prefix stripped, and ``rpc_payload`` is
        ``{"signal": ..., "notifier_id": ..., "payload": ...}``. A result whose
        ``status`` is ``"standby_degraded"`` is routed through the sink's
        ``offlinePolicy``; anything else counts as delivered. Raises
        ``ValueError`` on an unknown *signal* or a non-callable *rpc_caller*.

        ``local_hour=None`` skips the quiet-hours gate (the caller has not
        established a local hour); ``bypass_cooldown=True`` skips the cooldown
        gate (e.g. an operator-triggered test alert).
        """
        if not isinstance(signal, str) or signal not in pc.VALID_NOTIFIER_SIGNALS:
            raise ValueError(
                f"unknown notifier signal {signal!r}; expected one of {sorted(pc.VALID_NOTIFIER_SIGNALS)}"
            )
        if not callable(rpc_caller):
            raise ValueError("rpc_caller must be callable")
        if now is None:
            now = time.time()

        counters = {
            "delivered": 0,
            "suppressed": 0,
            "standby_degraded": 0,
            "queued": 0,
            "dropped": 0,
            "errors": 0,
        }
        results: list[dict[str, Any]] = []

        with self._lock:
            matched = [
                sink for sink in self._sinks.values() if signal in sink["signals"]
            ]
            self._event_seq += 1
            seq = self._event_seq
            for sink in matched:
                result, counter_key = self._deliver_to_sink(
                    sink,
                    signal,
                    payload,
                    rpc_caller,
                    now,
                    local_hour,
                    bypass_cooldown,
                )
                results.append(result)
                if counter_key is not None:
                    counters[counter_key] += 1
                self._audit.append(
                    {
                        "seq": seq,
                        "ts": now,
                        "signal": signal,
                        "sinkKey": result["sinkKey"],
                        "pluginId": result["pluginId"],
                        "notifierId": result["notifierId"],
                        "outcome": result["outcome"],
                    }
                )

        return {
            "ok": True,
            "signal": signal,
            "matched": len(matched),
            "delivered": counters["delivered"],
            "suppressed": counters["suppressed"],
            "standby_degraded": counters["standby_degraded"],
            "queued": counters["queued"],
            "dropped": counters["dropped"],
            "errors": counters["errors"],
            "results": results,
        }

    def _deliver_to_sink(
        self,
        sink: dict[str, Any],
        signal: str,
        payload: dict[str, Any] | None,
        rpc_caller: Any,
        now: float,
        local_hour: int | None,
        bypass_cooldown: bool,
    ) -> tuple[dict[str, Any], str | None]:
        """Evaluate one sink through the gate chain; caller must hold the lock.

        Returns ``(result_entry, summary_counter_key)``; ``counter_key`` is
        None for nothing (unreachable today) and one of the summary counters
        otherwise.
        """
        sink_key = sink["sinkKey"]
        base = {"sinkKey": sink_key, "pluginId": sink["pluginId"], "notifierId": sink["id"]}

        # Gate 1: quiet hours, with the bypassSignals escape hatch.
        quiet = sink.get("quietHours")
        if quiet:
            bypass = quiet.get("bypassSignals") or []
            if signal not in bypass and is_in_quiet_hours(quiet, local_hour):
                return {**base, "outcome": "suppressed_quiet_hours"}, "suppressed"

        # Gate 2: per-sink cooldown against the last real delivery.
        cooldown = sink.get("cooldownSec", 0)
        if not bypass_cooldown and cooldown > 0:
            last = self._last_sent.get(sink_key)
            if last is not None and (now - last) < cooldown:
                return {**base, "outcome": "suppressed_cooldown"}, "suppressed"

        # Gate 3: hand the signal to the sink's worker RPC.
        rpc_method = sink["action"][len(_RPC_PREFIX):]
        rpc_payload = {"signal": signal, "notifier_id": sink["id"], "payload": payload}
        try:
            rpc_result = rpc_caller(sink["pluginId"], rpc_method, rpc_payload)
        except Exception as exc:  # Fan-out isolation: never block sibling sinks.
            return {**base, "outcome": "error", "errorType": type(exc).__name__}, "errors"

        status = rpc_result.get("status") if isinstance(rpc_result, dict) else None
        if status != "standby_degraded":
            self._last_sent[sink_key] = now
            return {**base, "outcome": "delivered"}, "delivered"

        # The worker is up but degraded: route by the sink's offline policy.
        # NOTE: no circuit breaker trips here — standby_degraded is a report,
        # not a failure (the worker is alive but unreachable/limited).
        policy = sink.get("offlinePolicy", _DEFAULT_OFFLINE_POLICY)
        if policy == "drop":
            return {**base, "outcome": "dropped_offline"}, "dropped"
        if policy == "queue":
            queue = self._queues.setdefault(sink_key, deque(maxlen=self._max_queue_per_sink))
            queue.append({"signal": signal, "payload": payload, "enqueuedAt": now})
            return {**base, "outcome": "queued_offline"}, "queued"
        return {**base, "outcome": "standby_degraded"}, "standby_degraded"

    # -- offline queue ----------------------------------------------------------

    def drain_queued(self, sink_key: str, *, rpc_caller: Any, now: float | None = None) -> dict[str, Any]:
        """Replay a ``queue``-policy sink's pending items, oldest first.

        Each item is retried through ``rpc_caller``; items that raise or still
        report ``standby_degraded`` stay queued for a later drain (the bound
        keeps them from growing without limit). A successful delivery refreshes
        the sink's cooldown stamp like a normal dispatch does. Unknown sink
        keys and sinks without a pending queue yield zeroed counters.
        """
        if not isinstance(sink_key, str) or not sink_key:
            raise ValueError("sink_key must be a non-empty string")
        if not callable(rpc_caller):
            raise ValueError("rpc_caller must be callable")
        if now is None:
            now = time.time()

        with self._lock:
            sink = self._sinks.get(sink_key)
            queue = self._queues.get(sink_key)
            if sink is None or not queue:
                return {
                    "ok": True,
                    "sinkKey": sink_key,
                    "attempted": 0,
                    "delivered": 0,
                    "failed": 0,
                    "deferred": 0,
                    "pending": len(queue) if queue else 0,
                    "results": [],
                }

            items = list(queue)
            queue.clear()
            self._event_seq += 1
            seq = self._event_seq
            results: list[dict[str, Any]] = []
            delivered = failed = deferred = 0
            remaining: list[dict[str, Any]] = []

            for item in items:
                signal = item["signal"]
                rpc_method = sink["action"][len(_RPC_PREFIX):]
                rpc_payload = {
                    "signal": signal,
                    "notifier_id": sink["id"],
                    "payload": item["payload"],
                }
                entry: dict[str, Any] = {"signal": signal, "notifierId": sink["id"]}
                try:
                    rpc_result = rpc_caller(sink["pluginId"], rpc_method, rpc_payload)
                except Exception as exc:
                    failed += 1
                    remaining.append(item)
                    entry["outcome"] = "error"
                    entry["errorType"] = type(exc).__name__
                else:
                    status = rpc_result.get("status") if isinstance(rpc_result, dict) else None
                    if status == "standby_degraded":
                        deferred += 1
                        remaining.append(item)
                        entry["outcome"] = "standby_degraded"
                    else:
                        delivered += 1
                        self._last_sent[sink_key] = now
                        entry["outcome"] = "delivered"
                results.append(entry)
                self._audit.append(
                    {
                        "seq": seq,
                        "ts": now,
                        "signal": signal,
                        "sinkKey": sink_key,
                        "pluginId": sink["pluginId"],
                        "notifierId": sink["id"],
                        "outcome": entry["outcome"],
                    }
                )

            queue.extend(remaining)
            return {
                "ok": True,
                "sinkKey": sink_key,
                "attempted": len(items),
                "delivered": delivered,
                "failed": failed,
                "deferred": deferred,
                "pending": len(queue),
                "results": results,
            }


# -- HTTP endpoint ---------------------------------------------------------------


def handle_get_plugin_notifiers(handler: Any, path: str) -> bool:
    """Serve ``GET /api/plugins/notifiers``; return True when *path* was handled.

    Mirrors the ``channels_routes.handle_*`` delegation pattern so server.py
    stays a thin dispatcher (Monolith Freeze). Responds 200 with
    ``Cache-Control: no-store`` — sink availability changes as plugins are
    installed/removed, so nothing may be cached.
    """
    if path != NOTIFIERS_ROUTE_PATH:
        return False
    payload = discover_plugin_notifiers()
    handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
    return True