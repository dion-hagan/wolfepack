"""Declarative plugin schedule discovery + runtime engine (Bead wp-3qi.11, Wave 1B).

Stdlib only; **zero plugin code execution** — discovery reads
``plugins/*/plugin.json`` manifests that declare ``contributes.schedules``
from two roots and serves the frozen ``wolfeden-plugin-schedules.v1`` JSON
contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``,
   mirroring :mod:`plugin_themes`).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.schedules`` are exposed. Every schedule gets a globally unique,
deterministic key ``plugin:<plugin_id>:<schedule_id>`` so a plugin can never
collide with ``builtin-*`` built-ins or ``sched-*`` user schedules.

:class:`PluginScheduleManager` owns the runtime side: per-schedule state
(``active`` / ``paused_standby_degraded`` / ``paused_manual`` / ``disabled``),
``minGapSec`` cooldowns, ``rpc:<method>`` execution through an **injected**
RPC caller (this module never imports or spawns a plugin host), and the
``standby_degraded`` auto-pause / auto-resume policy:

* an RPC result of ``{"status": "standby_degraded", ...}`` — or a raised
  :class:`StandbyDegradedError` — on a schedule whose ``offlinePolicy`` is
  ``"standby_degraded"`` transitions it to ``paused_standby_degraded`` with
  **zero circuit-breaker trips and zero consecutive errors** (a degraded
  plugin is an expected offline condition, never a fault);
* :meth:`PluginScheduleManager.probe_and_resume_standby` flips it back to
  ``active`` automatically once a health probe reports healthy;
* only *unexpected exceptions* count toward ``max_consecutive_errors``
  (default 5), which trips the per-schedule circuit breaker in isolation —
  sibling plugin schedules are never affected and no error ever escapes
  :meth:`PluginScheduleManager.execute_schedule`.

:meth:`PluginScheduleManager.sync_with_scheduler` bridges the definitions
into any scheduler-like object (``upsert``/``register``+``remove``/
``list_schedules``) as an idempotent declarative diff
``{added, updated, removed}`` that only ever touches ``plugin:``-prefixed ids.

The endpoint is reachable on browser page boot without an auth wall (same
loopback/LAN-safe posture as ``/api/plugins/themes``) because the payload is
pure, already-validated JSON. ``builtin_schedules.py`` is **not** touched:
plugin schedules live entirely in this module.

server.py keeps only the thin delegation (Monolith Freeze, section 22)::

    import plugin_schedules as _plugin_schedules
    if _plugin_schedules.handle_get_plugin_schedules(self, path):
        return
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import plugin_contracts as pc

__all__ = [
    "SCHEDULES_SCHEMA",
    "SCHEDULES_ROUTE_PATH",
    "SCHEDULE_KEY_PREFIX",
    "STATE_ACTIVE",
    "STATE_PAUSED_STANDBY",
    "STATE_PAUSED_MANUAL",
    "STATE_DISABLED",
    "DEFAULT_MAX_CONSECUTIVE_ERRORS",
    "DEFAULT_OFFLINE_POLICY",
    "StandbyDegradedError",
    "PluginScheduleManager",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "default_manager",
    "make_schedule_key",
    "discover_plugin_schedules",
    "handle_get_plugin_schedules",
]

SCHEDULES_SCHEMA = "wolfeden-plugin-schedules.v1"
SCHEDULES_ROUTE_PATH = "/api/plugins/schedules"

#: Every plugin-contributed schedule key starts with this prefix, so the
#: ``builtin-*`` / ``sched-*`` id spaces can never collide with plugin work.
SCHEDULE_KEY_PREFIX = "plugin:"

# Per-schedule runtime states (the manager's ``state`` field).
STATE_ACTIVE = "active"
STATE_PAUSED_STANDBY = "paused_standby_degraded"
STATE_PAUSED_MANUAL = "paused_manual"
STATE_DISABLED = "disabled"

#: Consecutive *unexpected* RPC exceptions before the per-schedule circuit
#: breaker trips (degraded reports never count — see module docstring).
DEFAULT_MAX_CONSECUTIVE_ERRORS = 5

#: ``offlinePolicy`` used when a manifest does not declare one: the run is
#: simply skipped while the plugin is degraded, nothing is paused.
DEFAULT_OFFLINE_POLICY = "skip"

#: Remediation hint recorded whenever a schedule auto-pauses.
REMEDIATION_STANDBY = (
    "Plugin reported standby_degraded; the schedule auto-paused with no "
    "circuit-breaker trip. Call probe_and_resume_standby() once the plugin "
    "recovers, or resume it manually."
)

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Cap on stored/served free-text reasons coming from plugin RPC results.
_MAX_REASON_LEN = 300

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

RpcCaller = Callable[[str, str, dict[str, Any]], Any]
ProbeFn = Callable[[str], Any]


# ---------------------------------------------------------------------------
# Errors & small helpers
# ---------------------------------------------------------------------------


class StandbyDegradedError(Exception):
    """Raised by an injected RPC caller to signal ``standby_degraded``.

    Carries an optional human-readable ``reason`` and ``remediation`` hint;
    :meth:`PluginScheduleManager.execute_schedule` turns either this error or
    a ``{"status": "standby_degraded"}`` result into the auto-pause policy
    path (zero circuit-breaker trips, zero consecutive errors).
    """

    def __init__(self, reason: str = "", *, remediation: str = "") -> None:
        super().__init__(reason or "plugin reported standby_degraded")
        self.reason = str(reason or "")
        self.remediation = str(remediation or "")


def _repo_root() -> Path:
    """Repo root (``packages/wolfeden/../..``) for bundled-plugin discovery."""
    return Path(__file__).resolve().parents[2]


def default_bundled_plugins_dir() -> Path:
    """Bundled ``plugins/`` directory shipped with the repo."""
    return _repo_root() / "plugins"


def default_user_plugins_dir() -> Path:
    """Zone B user plugins root (mirrors :mod:`plugin_themes`).

    Resolution order: explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
    ``WOLFEPACK_HOME/plugins``, then ``~/.wolfepack/plugins``.
    """
    env_override = str(os.environ.get("WOLFEPACK_USER_PLUGINS_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
    wolf_home = str(os.environ.get("WOLFEPACK_HOME") or "").strip()
    if wolf_home:
        return Path(wolf_home).expanduser() / "plugins"
    return Path.home() / ".wolfepack" / "plugins"


def make_schedule_key(plugin_id: str, schedule_id: str) -> str:
    """Build the deterministic, collision-proof ``plugin:<pid>:<sid>`` key.

    Both components are already regex-validated by the manifest contract
    (plugin ids and wave-1 schedule ids cannot contain ``:``), so the key is
    unambiguous and reversible.
    """
    pid = str(plugin_id)
    sid = str(schedule_id)
    if ":" in pid or ":" in sid or not pid or not sid:
        raise ValueError("plugin id and schedule id must be non-empty and colon-free")
    return f"{SCHEDULE_KEY_PREFIX}{pid}:{sid}"


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _redact_paths(message: str) -> str:
    """Scrub raw host filesystem paths from error messages."""
    return _HOST_PATH_RE.sub("<path>", message)


def _sanitize_text(value: Any, max_len: int = _MAX_REASON_LEN) -> str:
    """Normalize plugin-supplied free text: strip control chars, redact paths, clip."""
    text = value if isinstance(value, str) else str(value)
    text = _CONTROL_RE.sub(" ", text)
    text = _redact_paths(text)
    if len(text) > max_len:
        text = text[:max_len]
    return text.strip()


def _iso_from_epoch(epoch: float) -> str:
    return (
        datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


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


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _normalize_plugin_schedules(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY schedule manifest into frozen-contract records.

    Runs *after* :func:`plugin_contracts.validate_manifest`, so ids, cron and
    ``rpc:`` actions are already contract-validated; the type checks below are
    defence in depth only.
    """
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    for sched in manifest.get("contributes", {}).get("schedules", []):
        if not isinstance(sched, dict):
            continue
        sid = sched.get("id")
        cron = sched.get("cron")
        action = sched.get("action")
        if not isinstance(sid, str) or not isinstance(cron, str) or not isinstance(action, str):
            continue
        if not action.startswith("rpc:"):
            continue  # validate_manifest already rejected non-rpc actions.
        method = action[len("rpc:"):]
        offline_policy = sched.get("offlinePolicy")
        record: dict[str, Any] = {
            "key": make_schedule_key(plugin_id, sid),
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "scheduleId": sid,
            "name": f"{plugin_name or plugin_id} {sid}"[:120],
            "cron": cron,
            "action": action,
            "rpcMethod": method,
            "enabledByDefault": bool(sched.get("enabledByDefault", True)),
            "offlinePolicy": (
                str(offline_policy)
                if isinstance(offline_policy, str) and offline_policy in pc.SCHEDULE_OFFLINE_POLICIES
                else DEFAULT_OFFLINE_POLICY
            ),
            "minGapSec": int(sched.get("minGapSec") or 0),
        }
        if isinstance(sched.get("description"), str):
            record["description"] = sched["description"]
        records.append(record)
    return records


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Collect ``(plugin_id, records)`` batches from ``<root>/*/plugin.json``.

    One batch per contributing plugin directory, so the caller can merge by
    manifest id and detect two directories claiming one id. Never raises: a
    missing/unreadable root yields nothing, and each bad plugin is isolated
    into *errors* so good plugins still load.
    """
    batches: list[tuple[str, list[dict[str, Any]]]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return batches  # Root absent or unreadable: nothing contributed from here.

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
            if "schedules" not in contributes:
                continue  # Not a schedule plugin: nothing to expose, not an error.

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
            normalized = _normalize_plugin_schedules(data, source)
            if normalized:
                batches.append((str(data.get("id", "")), normalized))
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
    return batches


def discover_plugin_schedules(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-schedules.v1`` payload.

    Bundled schedules are listed first; a user plugin with the same manifest
    id overrides its bundled counterpart (first-seen position is kept). Two
    directories in the *same* root declaring one manifest id report a
    ``PLUGIN_ID_DUPLICATE`` error and the first is kept. Explicit
    ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    merged: dict[str, dict[str, Any]] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        for plugin_id, records in _scan_root(root, source, errors):
            slot = merged.get(plugin_id)
            if slot is None:
                merged[plugin_id] = {"source": source, "records": records}
            elif slot["source"] == source:
                _record_error(
                    errors, plugin_id, source, "PLUGIN_ID_DUPLICATE",
                    "two plugin directories declare the same manifest id; keeping the first",
                )
            else:
                # User root overrides the bundled plugin with the same id.
                slot["source"] = source
                slot["records"] = records

    schedules = [rec for slot in merged.values() for rec in slot["records"]]
    return {
        "ok": True,
        "schema": SCHEDULES_SCHEMA,
        "schedules": schedules,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Runtime engine
# ---------------------------------------------------------------------------


def _initial_runtime(record: dict[str, Any]) -> dict[str, Any]:
    """Fresh runtime state for one schedule key."""
    return {
        "state": STATE_ACTIVE if record.get("enabledByDefault", True) else STATE_DISABLED,
        "last_run_at": None,
        "last_run_epoch": None,
        "last_status": None,
        "last_reason": "",
        "consecutive_errors": 0,
        "circuit_breaker_trips": 0,
        "breaker_open": False,
        "runs_total": 0,
        "skips_total": 0,
        "remediation": "",
    }


def _runtime_public(rt: dict[str, Any]) -> dict[str, Any]:
    """Public (camelCase) view of the internal runtime state."""
    return {
        "state": rt["state"],
        "lastRunAt": rt["last_run_at"],
        "lastStatus": rt["last_status"],
        "lastReason": rt["last_reason"],
        "consecutiveErrors": rt["consecutive_errors"],
        "circuitBreakerTrips": rt["circuit_breaker_trips"],
        "breakerOpen": rt["breaker_open"],
        "runsTotal": rt["runs_total"],
        "skipsTotal": rt["skips_total"],
        "remediation": rt["remediation"],
    }


def _records_from_discovery(discovery: Any) -> list[dict[str, Any]]:
    """Accept a full discovery payload, a bare record list, or None."""
    if discovery is None:
        return []
    if isinstance(discovery, dict):
        records = discovery.get("schedules")
    elif isinstance(discovery, list):
        records = discovery
    else:
        raise ValueError("discovery must be a payload dict, a record list, or None")
    if not isinstance(records, list):
        raise ValueError("discovery payload 'schedules' must be a list")
    return [r for r in records if isinstance(r, dict) and isinstance(r.get("key"), str) and r.get("key")]


def _definition_fingerprint(record: dict[str, Any]) -> dict[str, Any]:
    """The scheduler-visible definition subset used for sync diffing."""
    return {
        "pluginId": record.get("pluginId"),
        "scheduleId": record.get("scheduleId"),
        "name": record.get("name"),
        "cron": record.get("cron"),
        "action": record.get("action"),
        "enabled": bool(record.get("enabledByDefault", True)),
        "description": record.get("description", ""),
        "offlinePolicy": record.get("offlinePolicy", DEFAULT_OFFLINE_POLICY),
        "minGapSec": int(record.get("minGapSec") or 0),
    }


def _probe_result_healthy(result: Any) -> bool:
    """Classify a probe_fn return value: degraded/failed dicts are unhealthy."""
    if isinstance(result, dict):
        if str(result.get("status") or "") == "standby_degraded":
            return False
        if result.get("ok") is False:
            return False
        return True
    return bool(result)


class PluginScheduleManager:
    """Owns discovered plugin schedules and their per-key runtime state.

    Thread-safe (``RLock``): gating/reservation happens under the lock, the
    injected RPC call runs *outside* it, and the outcome is committed under a
    second acquisition — a slow plugin RPC never blocks ``snapshot()`` or a
    sibling schedule. The RPC caller is always injected; this module never
    imports or spawns plugin code.
    """

    def __init__(
        self,
        *,
        discovery: Any = None,
        max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
    ) -> None:
        self._lock = threading.RLock()
        self._max_consecutive_errors = max(1, int(max_consecutive_errors))
        self._schedules: dict[str, dict[str, Any]] = {}
        self._runtime: dict[str, dict[str, Any]] = {}
        self._synced_defs: dict[str, dict[str, Any]] = {}
        if discovery is not None:
            self.load(discovery)

    # -- definition loading -------------------------------------------------

    def load(self, discovery: Any) -> int:
        """(Re)load schedule definitions, preserving runtime state by key.

        Accepts a :func:`discover_plugin_schedules` payload or a bare record
        list. Keys that survive keep their runtime state (manual pause /
        breaker history wins over definition churn); keys that disappear drop
        their runtime state. Returns the number of loaded schedules.
        """
        records = _records_from_discovery(discovery)
        with self._lock:
            new_schedules: dict[str, dict[str, Any]] = {}
            new_runtime: dict[str, dict[str, Any]] = {}
            for record in records:
                key = str(record["key"])
                new_schedules[key] = record
                previous = self._runtime.get(key)
                new_runtime[key] = previous if previous is not None else _initial_runtime(record)
            self._schedules = new_schedules
            self._runtime = new_runtime
            self._synced_defs = {
                k: v for k, v in self._synced_defs.items() if k in new_schedules
            }
            return len(new_schedules)

    def refresh(
        self,
        *,
        bundled_dir: Path | str | None = None,
        user_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Re-run discovery from disk and reload; runtime state is preserved."""
        payload = discover_plugin_schedules(bundled_dir=bundled_dir, user_dir=user_dir)
        count = self.load(payload)
        return {"ok": True, "count": count, "errors": payload.get("errors", [])}

    # -- read accessors -----------------------------------------------------

    def keys(self) -> list[str]:
        with self._lock:
            return sorted(self._schedules)

    def get_record(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._schedules.get(key)
            return dict(record) if record is not None else None

    def get_state(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            rt = self._runtime.get(key)
            return _runtime_public(rt) if rt is not None else None

    def snapshot(self) -> dict[str, Any]:
        """Full ``wolfeden-plugin-schedules.v1``-shaped state view (definitions + runtime)."""
        with self._lock:
            schedules: list[dict[str, Any]] = []
            summary: dict[str, Any] = {
                "total": 0,
                STATE_ACTIVE: 0,
                STATE_PAUSED_STANDBY: 0,
                STATE_PAUSED_MANUAL: 0,
                STATE_DISABLED: 0,
                "runsTotal": 0,
                "skipsTotal": 0,
                "circuitBreakerTrips": 0,
            }
            for key in sorted(self._schedules):
                record = self._schedules[key]
                rt = self._runtime[key]
                entry = dict(record)
                entry.update(_runtime_public(rt))
                schedules.append(entry)
                summary["total"] += 1
                summary[rt["state"]] = summary.get(rt["state"], 0) + 1
                summary["runsTotal"] += rt["runs_total"]
                summary["skipsTotal"] += rt["skips_total"]
                summary["circuitBreakerTrips"] += rt["circuit_breaker_trips"]
            return {
                "ok": True,
                "schema": SCHEDULES_SCHEMA,
                "count": len(schedules),
                "schedules": schedules,
                "summary": summary,
            }

    # -- operator controls --------------------------------------------------

    def set_enabled(self, key: str, enabled: bool) -> dict[str, Any]:
        """Enable (``active``, re-arms a tripped breaker) or disable a schedule."""
        with self._lock:
            record = self._schedules.get(key)
            if record is None:
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            rt = self._runtime[key]
            if enabled:
                rt["breaker_open"] = False
                rt["consecutive_errors"] = 0
                rt["state"] = STATE_ACTIVE
                rt["last_reason"] = "re-enabled by operator"
                outcome = "enabled"
            else:
                rt["state"] = STATE_DISABLED
                rt["last_reason"] = "disabled by operator"
                outcome = "disabled"
            return {
                "ok": True,
                "outcome": outcome,
                "key": key,
                "pluginId": str(record.get("pluginId", "")),
                "scheduleId": str(record.get("scheduleId", "")),
                "state": rt["state"],
            }

    def pause(self, key: str, *, reason: str = "") -> dict[str, Any]:
        """Manually pause an active or standby-paused schedule."""
        with self._lock:
            record = self._schedules.get(key)
            if record is None:
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            rt = self._runtime[key]
            if rt["state"] not in (STATE_ACTIVE, STATE_PAUSED_STANDBY):
                return {"ok": True, "outcome": "not_paused", "key": key, "state": rt["state"]}
            rt["state"] = STATE_PAUSED_MANUAL
            rt["last_reason"] = _sanitize_text(reason or "paused by operator")
            return {
                "ok": True,
                "outcome": "paused",
                "key": key,
                "pluginId": str(record.get("pluginId", "")),
                "scheduleId": str(record.get("scheduleId", "")),
                "state": rt["state"],
            }

    def resume(self, key: str) -> dict[str, Any]:
        """Resume a manually or standby paused schedule (operator override)."""
        with self._lock:
            record = self._schedules.get(key)
            if record is None:
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            rt = self._runtime[key]
            if rt["state"] not in (STATE_PAUSED_MANUAL, STATE_PAUSED_STANDBY):
                return {"ok": True, "outcome": "not_paused", "key": key, "state": rt["state"]}
            rt["state"] = STATE_ACTIVE
            rt["breaker_open"] = False
            rt["consecutive_errors"] = 0
            rt["remediation"] = ""
            rt["last_reason"] = "resumed by operator"
            return {
                "ok": True,
                "outcome": "resumed",
                "key": key,
                "pluginId": str(record.get("pluginId", "")),
                "scheduleId": str(record.get("scheduleId", "")),
                "state": rt["state"],
            }

    # -- execution ----------------------------------------------------------

    def execute_schedule(
        self,
        key: str,
        *,
        rpc_caller: RpcCaller,
        now: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run one plugin schedule through the injected RPC caller.

        ``rpc_caller(plugin_id, rpc_method, {"schedule_id", "schedule_key"})``
        — the ``rpc:`` prefix is stripped from the manifest action. Gates run
        in order: unknown key -> circuit breaker open -> disabled ->
        standby-paused -> manually paused -> ``minGapSec`` cooldown (skipped
        when ``force=True``). ``now`` is an epoch-seconds float (default
        ``time.time()``) so cooldowns are deterministic in tests.

        Outcome contract (``ok`` is False only for host-side problems):

        * ``ok`` / ``skipped_*`` / ``standby_degraded`` / ``degraded`` -> True
        * ``unknown_schedule`` / ``invalid_caller`` / ``circuit_breaker_open``
          / ``error`` / ``error_circuit_breaker_tripped`` -> False

        A ``standby_degraded`` result (or raised :class:`StandbyDegradedError`)
        on a ``standby_degraded``-policy schedule auto-pauses it with **0
        circuit-breaker trips and 0 consecutive errors**; every other raised
        exception counts toward the breaker and is fully isolated — this
        method never raises.
        """
        if not callable(rpc_caller):
            return {"ok": False, "outcome": "invalid_caller", "key": str(key)}
        now_epoch = time.time() if now is None else float(now)

        with self._lock:
            record = self._schedules.get(key)
            if record is None:
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            rt = self._runtime[key]
            base = {
                "key": key,
                "pluginId": str(record.get("pluginId", "")),
                "scheduleId": str(record.get("scheduleId", "")),
            }
            if rt["breaker_open"]:
                rt["skips_total"] += 1
                return {
                    "ok": False,
                    "outcome": "circuit_breaker_open",
                    **base,
                    "state": rt["state"],
                    "consecutiveErrors": rt["consecutive_errors"],
                    "circuitBreakerTrips": rt["circuit_breaker_trips"],
                    "remediation": "Fix the plugin error, then set_enabled(key, True) to re-arm.",
                }
            if rt["state"] == STATE_DISABLED:
                rt["skips_total"] += 1
                return {"ok": True, "outcome": "skipped_disabled", **base, "state": rt["state"]}
            if rt["state"] == STATE_PAUSED_STANDBY:
                rt["skips_total"] += 1
                return {
                    "ok": True,
                    "outcome": "skipped_paused_standby",
                    **base,
                    "state": rt["state"],
                    "remediation": rt["remediation"] or REMEDIATION_STANDBY,
                }
            if rt["state"] == STATE_PAUSED_MANUAL:
                rt["skips_total"] += 1
                return {"ok": True, "outcome": "skipped_paused_manual", **base, "state": rt["state"]}

            min_gap = int(record.get("minGapSec") or 0)
            if not force and min_gap > 0 and rt["last_run_epoch"] is not None:
                elapsed = now_epoch - rt["last_run_epoch"]
                if elapsed < min_gap:
                    rt["skips_total"] += 1
                    return {
                        "ok": True,
                        "outcome": "skipped_cooldown",
                        **base,
                        "state": rt["state"],
                        "minGapSec": min_gap,
                        "retryAfterSec": round(min_gap - elapsed, 3),
                    }

            # Reserve the run slot under the lock so concurrent ticks of the
            # same key can never double-fire or race the cooldown.
            rt["runs_total"] += 1
            rt["last_run_at"] = _iso_from_epoch(now_epoch)
            rt["last_run_epoch"] = now_epoch
            plugin_id = str(record.get("pluginId", ""))
            method = str(record.get("rpcMethod") or "")
            rpc_payload = {
                "schedule_id": str(record.get("scheduleId", "")),
                "schedule_key": key,
            }

        # RPC outside the lock (a slow plugin must not block the engine).
        degraded: tuple[str, str] | None = None
        hard_error: str | None = None
        result: Any = None
        try:
            result = rpc_caller(plugin_id, method, rpc_payload)
        except StandbyDegradedError as exc:
            degraded = (str(exc.reason or ""), str(exc.remediation or ""))
        except Exception as exc:  # noqa: BLE001 - per-schedule isolation is the point
            hard_error = _sanitize_text(f"{type(exc).__name__}: {exc}")
        else:
            if isinstance(result, dict) and str(result.get("status") or "") == "standby_degraded":
                reason = str(
                    result.get("reason")
                    or result.get("detail")
                    or result.get("message")
                    or "plugin reported standby_degraded"
                )
                degraded = (reason, str(result.get("remediation") or ""))

        with self._lock:
            rt = self._runtime.get(key)
            if rt is None:  # schedule removed mid-flight; the reserved run still counts.
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            if degraded is not None:
                return self._apply_degraded(key, record, rt, degraded)
            if hard_error is not None:
                return self._apply_hard_error(key, record, rt, hard_error)
            return self._apply_success(key, record, rt, result)

    def _apply_degraded(
        self,
        key: str,
        record: dict[str, Any],
        rt: dict[str, Any],
        degraded: tuple[str, str],
    ) -> dict[str, Any]:
        """Commit a standby_degraded report: auto-pause per policy, never a fault."""
        reason, hint = degraded
        policy = str(record.get("offlinePolicy") or DEFAULT_OFFLINE_POLICY)
        # A degraded plugin is an expected offline condition: zero trips, zero errors.
        rt["consecutive_errors"] = 0
        rt["last_status"] = "standby_degraded"
        rt["last_reason"] = _sanitize_text(reason or "plugin reported standby_degraded")
        if policy == "standby_degraded":
            rt["state"] = STATE_PAUSED_STANDBY
            rt["remediation"] = _sanitize_text(hint or REMEDIATION_STANDBY)
            outcome = "standby_degraded"
        else:
            # "skip" / "pause" policies report the degraded run without pausing.
            rt["remediation"] = ""
            outcome = "degraded"
        return {
            "ok": True,
            "outcome": outcome,
            "key": key,
            "pluginId": str(record.get("pluginId", "")),
            "scheduleId": str(record.get("scheduleId", "")),
            "state": rt["state"],
            "degraded": True,
            "status": "standby_degraded",
            "reason": rt["last_reason"],
            "remediation": rt["remediation"],
            "consecutiveErrors": rt["consecutive_errors"],
            "circuitBreakerTrips": rt["circuit_breaker_trips"],
        }

    def _apply_hard_error(
        self,
        key: str,
        record: dict[str, Any],
        rt: dict[str, Any],
        hard_error: str,
    ) -> dict[str, Any]:
        """Commit an unexpected exception: count it, trip the breaker in isolation."""
        rt["consecutive_errors"] += 1
        rt["last_status"] = "error"
        reason = hard_error
        tripped = False
        if rt["consecutive_errors"] >= self._max_consecutive_errors:
            rt["circuit_breaker_trips"] += 1
            rt["breaker_open"] = True
            rt["state"] = STATE_DISABLED
            reason = (
                f"{hard_error} (circuit breaker tripped after "
                f"{rt['consecutive_errors']} consecutive errors)"
            )
            tripped = True
        rt["last_reason"] = _sanitize_text(reason)
        return {
            "ok": False,
            "outcome": "error_circuit_breaker_tripped" if tripped else "error",
            "key": key,
            "pluginId": str(record.get("pluginId", "")),
            "scheduleId": str(record.get("scheduleId", "")),
            "state": rt["state"],
            "consecutiveErrors": rt["consecutive_errors"],
            "circuitBreakerTrips": rt["circuit_breaker_trips"],
            "error": _sanitize_text(reason),
            "remediation": (
                "Fix the plugin error, then set_enabled(key, True) to re-arm."
                if tripped
                else ""
            ),
        }

    def _apply_success(
        self,
        key: str,
        record: dict[str, Any],
        rt: dict[str, Any],
        result: Any,
    ) -> dict[str, Any]:
        """Commit a successful run: reset the error counter, record status."""
        rt["consecutive_errors"] = 0
        if isinstance(result, dict):
            last_status = str(
                result.get("status") or ("ok" if result.get("ok", True) else "error")
            )
        else:
            last_status = "ok"
        rt["last_status"] = _sanitize_text(last_status, max_len=60)
        rt["last_reason"] = ""
        rt["remediation"] = ""
        payload: dict[str, Any] = {
            "ok": True,
            "outcome": "ok",
            "key": key,
            "pluginId": str(record.get("pluginId", "")),
            "scheduleId": str(record.get("scheduleId", "")),
            "state": rt["state"],
            "status": rt["last_status"],
            "consecutiveErrors": rt["consecutive_errors"],
            "circuitBreakerTrips": rt["circuit_breaker_trips"],
        }
        try:
            preview_src = json.dumps(result, default=str) if isinstance(result, (dict, list)) else str(result)
        except (TypeError, ValueError):
            preview_src = str(result)
        payload["resultPreview"] = _sanitize_text(preview_src, max_len=500)
        return payload

    # -- standby resume -----------------------------------------------------

    def probe_and_resume_standby(self, key: str, *, probe_fn: ProbeFn) -> dict[str, Any]:
        """Auto-resume a ``paused_standby_degraded`` schedule when the probe is healthy.

        ``probe_fn(key)`` returns anything healthy/truthy, or an unhealthy
        signal (``{"status": "standby_degraded"}`` / ``{"ok": False}`` /
        falsy). A raising probe reports ``probe_error`` and leaves the state
        untouched — probe failures never count toward the circuit breaker.
        Idempotent: non-standby keys report ``not_paused_standby``.
        """
        if not callable(probe_fn):
            return {"ok": False, "outcome": "invalid_probe", "key": str(key)}
        with self._lock:
            record = self._schedules.get(key)
            if record is None:
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            rt = self._runtime[key]
            if rt["state"] != STATE_PAUSED_STANDBY:
                return {
                    "ok": True,
                    "outcome": "not_paused_standby",
                    "key": key,
                    "state": rt["state"],
                }

        # Probe outside the lock (read-only health check, may be slow).
        try:
            probe_result = probe_fn(key)
        except Exception as exc:  # noqa: BLE001 - probe errors must not escape
            with self._lock:
                rt = self._runtime.get(key)
                state = rt["state"] if rt is not None else STATE_PAUSED_STANDBY
                return {
                    "ok": False,
                    "outcome": "probe_error",
                    "key": key,
                    "state": state,
                    "error": _sanitize_text(f"{type(exc).__name__}: {exc}"),
                }

        healthy = _probe_result_healthy(probe_result)
        with self._lock:
            rt = self._runtime.get(key)
            if rt is None:
                return {"ok": False, "outcome": "unknown_schedule", "key": key}
            if rt["state"] != STATE_PAUSED_STANDBY:
                return {"ok": True, "outcome": "not_paused_standby", "key": key, "state": rt["state"]}
            if not healthy:
                return {
                    "ok": True,
                    "outcome": "probe_unhealthy",
                    "key": key,
                    "state": rt["state"],
                }
            rt["state"] = STATE_ACTIVE
            rt["consecutive_errors"] = 0
            rt["breaker_open"] = False
            rt["remediation"] = ""
            rt["last_status"] = "active"
            rt["last_reason"] = "auto-resumed: health probe healthy"
            return {
                "ok": True,
                "outcome": "resumed",
                "key": key,
                "pluginId": str(record.get("pluginId", "")),
                "scheduleId": str(record.get("scheduleId", "")),
                "state": rt["state"],
                "recoveredFromDegraded": True,
            }

    # -- scheduler bridge ---------------------------------------------------

    @staticmethod
    def _scheduler_payload(record: dict[str, Any]) -> dict[str, Any]:
        """Definition payload handed to a scheduler mutator (``id`` aliases ``key``)."""
        payload = dict(record)
        payload.setdefault("id", payload.get("key"))
        return payload

    def sync_with_scheduler(self, scheduler_like: Any) -> dict[str, Any]:
        """Reconcile plugin schedules into a scheduler-like object.

        Protocol (all optional, duck-typed — ``builtin_schedules.py`` and
        :mod:`scheduler` are never imported or edited here):

        * ``list_schedules() -> list[dict]`` with ``"id"`` fields, used to
          diff; when absent every managed key counts as *added*.
        * ``upsert(payload: dict)`` — preferred mutator; *or*
          ``register(key: str, payload: dict)`` + ``remove(key: str)``.
          Payloads carry the full schedule record with ``"id"`` aliased to
          the ``plugin:`` key, so scheduler-side listings diff correctly.
        * Without mutators the call is advisory: the declarative diff is
          returned with ``applied: False`` and nothing changes.

        Only ``plugin:``-prefixed ids are ever added/updated/removed —
        ``builtin-*`` and ``sched-*`` records are untouchable. Idempotent:
        re-syncing unchanged definitions yields empty diff lists.
        """
        with self._lock:
            desired = {key: dict(record) for key, record in self._schedules.items()}

        current_ids: set[str] | None = None
        list_fn = getattr(scheduler_like, "list_schedules", None)
        if callable(list_fn):
            try:
                items = list_fn()
            except Exception:  # noqa: BLE001 - a broken listing degrades to add-all
                items = None
            if isinstance(items, list):
                current_ids = {
                    str(item.get("id")) for item in items if isinstance(item, dict)
                }

        added = sorted(k for k in desired if current_ids is None or k not in current_ids)
        updated: list[str] = []
        if current_ids is not None:
            for key in sorted(set(desired) & set(current_ids)):
                fingerprint = _definition_fingerprint(desired[key])
                if self._synced_defs.get(key) != fingerprint:
                    updated.append(key)
        removed = (
            sorted(
                k
                for k in current_ids
                if k.startswith(SCHEDULE_KEY_PREFIX) and k not in desired
            )
            if current_ids is not None
            else []
        )

        upsert_fn = getattr(scheduler_like, "upsert", None)
        register_fn = getattr(scheduler_like, "register", None)
        remove_fn = getattr(scheduler_like, "remove", None)
        applied = False
        if callable(upsert_fn):
            for key in added + updated:
                upsert_fn(self._scheduler_payload(desired[key]))
            if callable(remove_fn):
                for key in removed:
                    remove_fn(key)
            applied = True
        elif callable(register_fn) and callable(remove_fn):
            for key in added + updated:
                register_fn(key, self._scheduler_payload(desired[key]))
            for key in removed:
                remove_fn(key)
            applied = True

        if applied:
            with self._lock:
                for key in added + updated:
                    self._synced_defs[key] = _definition_fingerprint(desired[key])
                for key in removed:
                    self._synced_defs.pop(key, None)

        return {
            "ok": True,
            "applied": applied,
            "added": added,
            "updated": updated,
            "removed": removed,
        }


# ---------------------------------------------------------------------------
# Module-level default manager + HTTP endpoint
# ---------------------------------------------------------------------------

_default_manager: PluginScheduleManager | None = None
_default_manager_lock = threading.Lock()


def default_manager() -> PluginScheduleManager:
    """Lazily built process-wide manager used by the HTTP endpoint."""
    global _default_manager
    if _default_manager is None:
        with _default_manager_lock:
            if _default_manager is None:
                _default_manager = PluginScheduleManager(
                    discovery=discover_plugin_schedules()
                )
    return _default_manager


def handle_get_plugin_schedules(
    handler: Any,
    path: str,
    *,
    manager: PluginScheduleManager | None = None,
) -> bool:
    """Serve ``GET /api/plugins/schedules``; return True when *path* was handled.

    Mirrors :func:`plugin_themes.handle_get_plugin_themes`: exact-match path,
    200 with ``Cache-Control: no-store`` (schedule availability changes as
    plugins are installed/removed), thin ``handler._json`` delegation so
    server.py stays a thin dispatcher (Monolith Freeze). The default manager
    re-scans disk per request (preserving runtime state); an injected
    *manager* is served as-is for hermetic tests.
    """
    if path != SCHEDULES_ROUTE_PATH:
        return False
    if manager is None:
        manager = default_manager()
        manager.refresh()
    handler._json(200, manager.snapshot(), extra_headers={"Cache-Control": "no-store"})
    return True