"""Allowlisted Halo ``hue-cli`` alert adapter and safety guardrails (wp-06a.48).

Phase 1 backend adapter for CEO-approved Decisions D-1A, D-2A, and D-3A
(``docs/specs/halo-hue-schedule-integration-strategy.md``):

- Pure Python standard library only; zero shell interpolation (``shell=False``).
- Strict 4-signal allowlist (``incident``, ``attention``, ``celebrate``, ``calm``).
- Bounded ``--cycles`` (1..6) or ``--duration`` (1..60s), mutually exclusive.
- Never emits ``--cycles 0`` or ``--no-restore`` under any input.
- D-2A Quiet Hours (22:00-07:00 local): mutes non-incident signals; downshifts
  P0 ``incident`` alerts to desk targets (``Desk 1,Desk 2``) when no explicit
  targets were supplied.
- Enforces ``--if-on`` for all non-incident signals; omits ``--if-on`` for P0
  ``incident`` emergency override.
- Atomic Zone C ``CooldownLedger`` (``os.replace`` + ``threading.RLock``):
  max 1 alert per incident ID (``dedupe_key``) and 30s global ``min_gap_sec``.
  ``dry_run=True`` never consumes cooldowns.
- Graceful ``standby_degraded`` fallback when ``hue`` is absent, times out, or
  the Bridge is unreachable (``breaker_tripped=False``).
- Never reads, opens, logs, or references Hue Bridge credential files.
"""

from __future__ import annotations

from datetime import datetime, time as dt_time
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

__all__ = [
    "PLUGIN_ID",
    "ALLOWED_SIGNALS",
    "MIN_CYCLES",
    "MAX_CYCLES",
    "DEFAULT_CYCLES",
    "MIN_DURATION_SEC",
    "MAX_DURATION_SEC",
    "DEFAULT_MIN_GAP_SEC",
    "DEFAULT_QUIET_START_HOUR",
    "DEFAULT_QUIET_END_HOUR",
    "DEFAULT_DESK_TARGETS",
    "DEFAULT_PROBE_TTL_SEC",
    "DEFAULT_ROOMS",
    "DEFAULT_BINDINGS",
    "DEFAULT_ALERT_PRESETS",
    "TARGET_NAME_RE",
    "REMEDIATION_HINT",
    "DEFAULT_COOLDOWNS_PATH",
    "DEFAULT_PRESETS_PATH",
    "resolve_cooldowns_path",
    "resolve_presets_path",
    "build_hue_alert_argv",
    "is_quiet_hours",
    "evaluate_alert_policy",
    "CooldownLedger",
    "PresetStore",
    "HueAlertsAdapter",
    "get_default_adapter",
]

PLUGIN_ID = "local.hue-alerts"

ALLOWED_SIGNALS: frozenset[str] = frozenset({
    "incident",
    "attention",
    "celebrate",
    "calm",
})

MIN_CYCLES = 1
MAX_CYCLES = 6
DEFAULT_CYCLES = 3
MIN_DURATION_SEC = 1
MAX_DURATION_SEC = 60
DEFAULT_MIN_GAP_SEC = 30.0
DEFAULT_QUIET_START_HOUR = 22
DEFAULT_QUIET_END_HOUR = 7
DEFAULT_DESK_TARGETS: tuple[str, ...] = ("Desk 1", "Desk 2")
DEFAULT_PROBE_TTL_SEC = 15.0

DEFAULT_ROOMS: tuple[dict[str, Any], ...] = (
    {
        "id": "office-desk",
        "name": "Office / Desk",
        "targets": ("Desk 1", "Desk 2"),
        "default_scene": "Focus",
        "scenes": ("Focus", "Warm", "Calm", "Off"),
    },
    {
        "id": "living-room",
        "name": "Living Room",
        "targets": ("Floor Lamp", "Shelf"),
        "default_scene": "Evening",
        "scenes": ("Evening", "Bright", "Calm", "Off"),
    },
    {
        "id": "studio",
        "name": "Studio",
        "targets": ("Key Bar", "Bias LED"),
        "default_scene": "Off",
        "scenes": ("Focus", "Studio", "Calm", "Off"),
    },
)

DEFAULT_BINDINGS: tuple[dict[str, Any], ...] = (
    {
        "id": "incident-watch",
        "event": "Incident Watch (P0)",
        "signal": "incident",
        "cap": "--cycles 4 (max 6)",
        "cycles": 4,
        "duration_sec": None,
        "if_on": False,
        "if_on_label": "Override (desk in quiet hrs)",
        "target": "Desk 1,Desk 2",
        "target_label": "All / Desk",
        "cooldown": "1 / incident ID",
    },
    {
        "id": "pulse-warning",
        "event": "Pulse Restart Warning (2m)",
        "signal": "attention",
        "cap": "--duration 10 (max 60s)",
        "cycles": None,
        "duration_sec": 10,
        "if_on": True,
        "if_on_label": "--if-on enforced",
        "target": "Desk 1,Desk 2",
        "target_label": "Desk 1, Desk 2",
        "cooldown": "1 / lock window",
    },
    {
        "id": "big-ship",
        "event": "Big Ship / Release",
        "signal": "celebrate",
        "cap": "--cycles 2 (max 4)",
        "cycles": 2,
        "duration_sec": None,
        "if_on": True,
        "if_on_label": "--if-on enforced",
        "target": "",
        "target_label": "House",
        "cooldown": "Muted in quiet hrs",
    },
    {
        "id": "tier3-approval",
        "event": "Tier-3 Approval Needed",
        "signal": "attention",
        "cap": "--cycles 3 (max 6)",
        "cycles": 3,
        "duration_sec": None,
        "if_on": True,
        "if_on_label": "--if-on enforced",
        "target": "Desk 1,Desk 2",
        "target_label": "Desk 1, Desk 2",
        "cooldown": "30s min gap",
    },
)

DEFAULT_ALERT_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "incident_watch",
        "name": "Incident Watch",
        "description": "P0 incident alert with Quiet Hours desk-only downshift.",
        "signal": "incident",
        "cycles": 4,
        "duration_sec": None,
        "if_on": False,
        "targets": ("Desk 1", "Desk 2"),
        "quiet_hours_policy": "desk_only_downshift",
        "quiet_hours_label": "Quiet Hours: Desk-only downshift (Desk 1, Desk 2)",
        "dedupe_scope": "incident_id",
        "enabled": False,
    },
    {
        "id": "pulse_warning_2m",
        "name": "Pulse Warning (2m)",
        "description": "Two-minute heads-up before Pulse lock window.",
        "signal": "attention",
        "cycles": 2,
        "duration_sec": None,
        "if_on": True,
        "targets": ("Desk 1", "Desk 2"),
        "quiet_hours_policy": "muted",
        "quiet_hours_label": "Muted during Quiet Hours 22:00–07:00",
        "dedupe_scope": "lock_window",
        "enabled": False,
    },
    {
        "id": "big_ship",
        "name": "Big Ship / Release",
        "description": "Brief celebration pulse when a release ships.",
        "signal": "celebrate",
        "cycles": 3,
        "duration_sec": None,
        "if_on": True,
        "targets": (),
        "quiet_hours_policy": "muted",
        "quiet_hours_label": "Muted during Quiet Hours 22:00–07:00",
        "dedupe_scope": "release_tag",
        "enabled": False,
    },
    {
        "id": "tier3_approval",
        "name": "Tier-3 Approval Needed",
        "description": "Gentle cue when a Tier-3 approval is waiting for you.",
        "signal": "attention",
        "cycles": 2,
        "duration_sec": None,
        "if_on": True,
        "targets": ("Desk 1", "Desk 2"),
        "quiet_hours_policy": "muted",
        "quiet_hours_label": "Muted during Quiet Hours 22:00–07:00",
        "dedupe_scope": "approval_id",
        "enabled": False,
    },
)

TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{1,48}$")
_SAFE_FLAG_RE = re.compile(r"^-")

REMEDIATION_HINT = "Run `hue pair` or install `hue-cli`"

DEFAULT_COOLDOWNS_PATH = (
    Path.home()
    / ".wolfepack"
    / "local"
    / "plugins"
    / PLUGIN_ID
    / "state"
    / "cooldowns.json"
)

DEFAULT_PRESETS_PATH = (
    Path.home()
    / ".wolfepack"
    / "local"
    / "plugins"
    / PLUGIN_ID
    / "state"
    / "presets.json"
)

_MAX_DEDUPE_KEYS = 2000
_RUNNER_TIMEOUT_DEFAULT = 65.0
_PROBE_TIMEOUT_DEFAULT = 5.0

RunnerResult = Any
RunnerFn = Callable[[list[str], float], RunnerResult]


def resolve_cooldowns_path(path: Path | str | None = None) -> Path:
    """Resolve the Zone C cooldown ledger path (respecting ``WOLFEPACK_LOCAL_DIR``)."""
    if path is not None:
        return Path(path)
    env_override = os.environ.get("WOLFEPACK_HUE_COOLDOWNS_PATH", "").strip()
    if env_override:
        return Path(env_override)
    local_dir = os.environ.get("WOLFEPACK_LOCAL_DIR", "").strip()
    if local_dir:
        return Path(local_dir) / "plugins" / PLUGIN_ID / "state" / "cooldowns.json"
    return Path(DEFAULT_COOLDOWNS_PATH)


def resolve_presets_path(path: Path | str | None = None) -> Path:
    """Resolve the Zone C opt-in presets path (respecting ``WOLFEPACK_LOCAL_DIR``)."""
    if path is not None:
        return Path(path)
    env_override = os.environ.get("WOLFEPACK_HUE_PRESETS_PATH", "").strip()
    if env_override:
        return Path(env_override)
    local_dir = os.environ.get("WOLFEPACK_LOCAL_DIR", "").strip()
    if local_dir:
        return Path(local_dir) / "plugins" / PLUGIN_ID / "state" / "presets.json"
    return Path(DEFAULT_PRESETS_PATH)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_targets(targets: Any) -> list[str] | None:
    """Validate and normalize target light/room names (fail-closed)."""
    if targets is None:
        return None
    if isinstance(targets, str):
        raw_items = [part.strip() for part in targets.split(",")]
        if not targets.strip():
            raise ValueError("targets must not be empty")
    elif isinstance(targets, (list, tuple)):
        raw_items = []
        for item in targets:
            if not isinstance(item, str):
                raise ValueError(f"target entry must be a string, got {type(item).__name__}")
            raw_items.append(item.strip())
    else:
        raise ValueError(f"targets must be a string or list of strings, got {type(targets).__name__}")

    if not raw_items:
        raise ValueError("targets must not be empty")

    normalized: list[str] = []
    for entry in raw_items:
        if not entry:
            raise ValueError("target entry must not be blank")
        if entry.startswith("-"):
            raise ValueError(f"target entry {entry!r} must not start with '-'")
        if not TARGET_NAME_RE.match(entry):
            raise ValueError(
                f"target entry {entry!r} contains disallowed characters "
                f"(allowed: {TARGET_NAME_RE.pattern})"
            )
        normalized.append(entry)
    return normalized


def _validate_signal(signal: Any) -> str:
    if not isinstance(signal, str):
        raise ValueError(f"signal must be a string, got {type(signal).__name__}")
    clean = signal.strip().lower()
    if not clean or clean.startswith("-"):
        raise ValueError(f"invalid signal {signal!r}")
    if clean not in ALLOWED_SIGNALS:
        raise ValueError(
            f"signal {signal!r} is not allowed; must be one of {sorted(ALLOWED_SIGNALS)}"
        )
    return clean


def _validate_bounds(cycles: Any, duration_sec: Any) -> tuple[int | None, int | None]:
    if cycles is not None and duration_sec is not None:
        raise ValueError("cycles and duration_sec are mutually exclusive")
    if cycles is None and duration_sec is None:
        return DEFAULT_CYCLES, None
    if cycles is not None:
        if not _is_strict_int(cycles):
            raise ValueError(f"cycles must be an integer between {MIN_CYCLES} and {MAX_CYCLES}")
        if cycles < MIN_CYCLES or cycles > MAX_CYCLES:
            raise ValueError(f"cycles must be between {MIN_CYCLES} and {MAX_CYCLES}, got {cycles}")
        return cycles, None
    if not _is_strict_int(duration_sec):
        raise ValueError(
            f"duration_sec must be an integer between {MIN_DURATION_SEC} and {MAX_DURATION_SEC}"
        )
    if duration_sec < MIN_DURATION_SEC or duration_sec > MAX_DURATION_SEC:
        raise ValueError(
            f"duration_sec must be between {MIN_DURATION_SEC} and {MAX_DURATION_SEC}, got {duration_sec}"
        )
    return None, duration_sec


def is_quiet_hours(
    now_local: datetime | dt_time | None = None,
    *,
    start_hour: int = DEFAULT_QUIET_START_HOUR,
    end_hour: int = DEFAULT_QUIET_END_HOUR,
) -> bool:
    """Return True if ``now_local`` falls inside ``[start_hour, end_hour)`` (midnight-wrap safe)."""
    if not _is_strict_int(start_hour) or not (0 <= start_hour <= 23):
        raise ValueError(f"start_hour must be an integer in 0..23, got {start_hour!r}")
    if not _is_strict_int(end_hour) or not (0 <= end_hour <= 23):
        raise ValueError(f"end_hour must be an integer in 0..23, got {end_hour!r}")
    if start_hour == end_hour:
        return False
    if now_local is None:
        hour = datetime.now().astimezone().hour
    elif isinstance(now_local, (datetime, dt_time)):
        hour = now_local.hour
    else:
        raise ValueError(f"now_local must be a datetime, time, or None, got {type(now_local).__name__}")
    if start_hour > end_hour:
        return hour >= start_hour or hour < end_hour
    return start_hour <= hour < end_hour


def build_hue_alert_argv(
    *,
    signal: str,
    targets: list[str] | tuple[str, ...] | str | None = None,
    cycles: int | None = None,
    duration_sec: int | None = None,
    if_on: bool = True,
    dry_run: bool = False,
    quiet_hours_active: bool = False,
    desk_targets: tuple[str, ...] | list[str] = DEFAULT_DESK_TARGETS,
) -> list[str]:
    """Build a strictly allowlisted ``hue alert`` argv list for ``shell=False``.

    Invariants:
    - ``signal`` must be in ``ALLOWED_SIGNALS``.
    - ``cycles`` (1..6) and ``duration_sec`` (1..60) are mutually exclusive;
      defaults to ``cycles=3`` when both are omitted.
    - Non-incident signals ALWAYS emit ``--if-on`` regardless of ``if_on``.
    - P0 ``incident`` omits ``--if-on`` (emergency override) and downshifts to
      ``desk_targets`` when ``quiet_hours_active=True`` and no explicit target
      was provided.
    - Never emits ``--cycles 0`` or ``--no-restore``.
    """
    clean_signal = _validate_signal(signal)
    valid_cycles, valid_duration = _validate_bounds(cycles, duration_sec)
    norm_targets = _normalize_targets(targets)
    norm_desk = _normalize_targets(list(desk_targets)) if desk_targets is not None else list(DEFAULT_DESK_TARGETS)

    # D-2A: During quiet hours, P0 incident downshifts to desk targets when caller
    # did not specify explicit narrower targets.
    if clean_signal == "incident" and quiet_hours_active and norm_targets is None:
        effective_targets = norm_desk
    else:
        effective_targets = norm_targets

    argv: list[str] = ["hue", "alert", clean_signal]

    if effective_targets:
        argv.extend(["--target", ",".join(effective_targets)])

    if valid_cycles is not None:
        argv.extend(["--cycles", str(valid_cycles)])
    elif valid_duration is not None:
        argv.extend(["--duration", str(valid_duration)])

    # D-2A dark-room etiquette: non-incident signals always force --if-on;
    # P0 incident omits --if-on for emergency override.
    if clean_signal != "incident":
        argv.append("--if-on")

    if bool(dry_run):
        argv.append("--dry-run")

    return argv


def evaluate_alert_policy(
    *,
    signal: str,
    targets: list[str] | tuple[str, ...] | str | None = None,
    cycles: int | None = None,
    duration_sec: int | None = None,
    if_on: bool = True,
    dry_run: bool = False,
    quiet_hours_enabled: bool = True,
    quiet_hours_active: bool | None = None,
    now_local: datetime | dt_time | None = None,
    start_hour: int = DEFAULT_QUIET_START_HOUR,
    end_hour: int = DEFAULT_QUIET_END_HOUR,
    desk_targets: tuple[str, ...] | list[str] = DEFAULT_DESK_TARGETS,
) -> dict[str, Any]:
    """Evaluate D-2A/D-3A policy before running ``hue alert``."""
    clean_signal = _validate_signal(signal)
    if quiet_hours_active is None:
        qh_active = (
            is_quiet_hours(now_local, start_hour=start_hour, end_hour=end_hour)
            if quiet_hours_enabled
            else False
        )
    else:
        qh_active = bool(quiet_hours_active)

    # Non-incident signals are muted during quiet hours (unless caller explicitly
    # previews via dry_run? Keep consistent: still report quiet_hours_muted when
    # active so scheduler & tests observe D-2A deterministically).
    if qh_active and clean_signal != "incident":
        # Still validate bounds & targets so invalid inputs always fail closed with ValueError.
        _validate_bounds(cycles, duration_sec)
        _normalize_targets(targets)
        return {
            "allowed": False,
            "reason": "quiet_hours_muted",
            "signal": clean_signal,
            "quiet_hours_active": True,
            "downshifted": False,
            "if_on": True,
            "dry_run": bool(dry_run),
            "argv": None,
        }

    argv = build_hue_alert_argv(
        signal=clean_signal,
        targets=targets,
        cycles=cycles,
        duration_sec=duration_sec,
        if_on=if_on,
        dry_run=dry_run,
        quiet_hours_active=qh_active,
        desk_targets=desk_targets,
    )
    downshifted = clean_signal == "incident" and qh_active and targets is None
    return {
        "allowed": True,
        "reason": "ok",
        "signal": clean_signal,
        "quiet_hours_active": qh_active,
        "downshifted": downshifted,
        "if_on": clean_signal != "incident",
        "dry_run": bool(dry_run),
        "argv": argv,
    }


def _default_subprocess_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Execute ``argv`` strictly with ``shell=False``."""
    return subprocess.run(
        list(argv),
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _unpack_runner_result(result: RunnerResult) -> tuple[int, str, str]:
    """Normalize a mock/real runner result into ``(returncode, stdout, stderr)``."""
    if isinstance(result, subprocess.CompletedProcess):
        return int(result.returncode), str(result.stdout or ""), str(result.stderr or "")
    if hasattr(result, "returncode"):
        return (
            int(getattr(result, "returncode", 1)),
            str(getattr(result, "stdout", "") or ""),
            str(getattr(result, "stderr", "") or ""),
        )
    if isinstance(result, dict):
        return (
            int(result.get("returncode", 1)),
            str(result.get("stdout", "") or ""),
            str(result.get("stderr", "") or ""),
        )
    raise ValueError(f"Unsupported runner result type: {type(result).__name__}")


_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(
    r"(?<![A-Fa-f0-9:])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
    r"|[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}"
    r"|:(?::[0-9A-Fa-f]{1,4}){1,7}"
    r")(?:%[A-Za-z0-9_.-]+)?(?![A-Fa-f0-9:])"
)


def _sanitize_cli_detail(text: Any, max_len: int = 200) -> str:
    """Redact IPv4/IPv6-like tokens and truncate CLI error text to ``<= max_len``."""
    cleaned = str(text or "").strip()
    cleaned = _IPV4_RE.sub("[REDACTED_IP]", cleaned)
    cleaned = _IPV6_RE.sub("[REDACTED_IP]", cleaned)
    if max_len >= 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _standby_degraded_response(detail: str, *, argv: list[str] | None = None, returncode: int | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "status": "standby_degraded",
        "available": False,
        "breaker_tripped": False,
        "remediation": REMEDIATION_HINT,
        "detail": _sanitize_cli_detail(detail),
        "executed": False,
    }
    if argv is not None:
        payload["argv"] = argv
    if returncode is not None:
        payload["returncode"] = returncode
    return payload


class CooldownLedger:
    """Thread-safe, atomically persisted Zone C cooldown ledger.

    Enforces:
    - At most one alert per non-empty ``dedupe_key`` (e.g. ``incident:<id>``).
    - Global anti-strobe minimum gap ``min_gap_sec`` (default 30s).
    - ``dry_run=True`` never mutates in-memory state or disk.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return resolve_cooldowns_path(self._explicit_path)

    def _load_locked(self) -> dict[str, Any]:
        target = self.path
        if not target.exists():
            return {"schema": "hue-cooldowns.v1", "last_alert_ts": None, "dedupe_keys": {}}
        try:
            raw = target.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError):
            return {"schema": "hue-cooldowns.v1", "last_alert_ts": None, "dedupe_keys": {}}
        if not isinstance(data, dict):
            return {"schema": "hue-cooldowns.v1", "last_alert_ts": None, "dedupe_keys": {}}
        dedupe_keys = data.get("dedupe_keys")
        if not isinstance(dedupe_keys, dict):
            dedupe_keys = {}
        last_ts = data.get("last_alert_ts")
        if not isinstance(last_ts, (int, float)) or isinstance(last_ts, bool):
            last_ts = None
        return {
            "schema": "hue-cooldowns.v1",
            "last_alert_ts": float(last_ts) if last_ts is not None else None,
            "dedupe_keys": {
                str(k): float(v)
                for k, v in dedupe_keys.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
            },
        }

    def _save_atomic_locked(self, data: dict[str, Any]) -> None:
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        dedupe_keys = data.get("dedupe_keys", {})
        if len(dedupe_keys) > _MAX_DEDUPE_KEYS:
            ordered = sorted(dedupe_keys.items(), key=lambda kv: kv[1])
            data["dedupe_keys"] = dict(ordered[-_MAX_DEDUPE_KEYS:])
        fd, tmp_name = tempfile.mkstemp(
            prefix=".cooldowns-",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def check(
        self,
        dedupe_key: str = "",
        *,
        now: float | None = None,
        min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
    ) -> tuple[bool, str]:
        """Check whether an alert is permitted without recording it."""
        ts = time.time() if now is None else float(now)
        key = str(dedupe_key or "").strip()
        gap = max(0.0, float(min_gap_sec))
        with self._lock:
            state = self._load_locked()
            if key and key in state["dedupe_keys"]:
                return False, "skipped_cooldown"
            last_ts = state["last_alert_ts"]
            if last_ts is not None and (ts - last_ts) < gap:
                return False, "skipped_min_gap"
            return True, "allowed"

    def check_and_record(
        self,
        dedupe_key: str = "",
        *,
        now: float | None = None,
        min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
        dry_run: bool = False,
    ) -> tuple[bool, str]:
        """Check cooldown & anti-strobe gap; atomically record if allowed and not ``dry_run``."""
        ts = time.time() if now is None else float(now)
        key = str(dedupe_key or "").strip()
        gap = max(0.0, float(min_gap_sec))
        with self._lock:
            state = self._load_locked()
            if key and key in state["dedupe_keys"]:
                return False, "skipped_cooldown"
            last_ts = state["last_alert_ts"]
            if last_ts is not None and (ts - last_ts) < gap:
                return False, "skipped_min_gap"
            if not dry_run:
                if key:
                    state["dedupe_keys"][key] = ts
                state["last_alert_ts"] = ts
                self._save_atomic_locked(state)
            return True, "allowed"

    def record(self, dedupe_key: str = "", *, now: float | None = None) -> None:
        """Atomically record a completed alert invocation."""
        ts = time.time() if now is None else float(now)
        key = str(dedupe_key or "").strip()
        with self._lock:
            state = self._load_locked()
            if key:
                state["dedupe_keys"][key] = ts
            state["last_alert_ts"] = ts
            self._save_atomic_locked(state)

    def summary(self) -> dict[str, Any]:
        """Return a safe, secret-free summary of cooldown state."""
        with self._lock:
            state = self._load_locked()
            return {
                "dedupe_count": len(state["dedupe_keys"]),
                "last_alert_ts": state["last_alert_ts"],
                "min_gap_sec": DEFAULT_MIN_GAP_SEC,
            }


class PresetStore:
    """Thread-safe, atomically persisted Zone C store for opt-in alert presets.

    All 4 canonical presets in ``DEFAULT_ALERT_PRESETS`` default strictly to
    ``enabled: False``. Corrupt or unreadable files fail safe back to
    all-disabled defaults.
    """

    _PRESET_BY_ID: dict[str, dict[str, Any]] = {
        preset["id"]: preset for preset in DEFAULT_ALERT_PRESETS
    }

    def __init__(self, path: Path | str | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return resolve_presets_path(self._explicit_path)

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "schema": "hue-presets.v1",
            "presets": {
                preset["id"]: {"enabled": False, "updated_at": None}
                for preset in DEFAULT_ALERT_PRESETS
            },
        }

    def _load_locked(self) -> dict[str, Any]:
        target = self.path
        state = self._default_state()
        if not target.exists():
            return state
        try:
            raw = target.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError):
            return state
        if not isinstance(data, dict):
            return state
        stored = data.get("presets")
        if not isinstance(stored, dict):
            return state
        for preset_id in self._PRESET_BY_ID:
            entry = stored.get(preset_id)
            if not isinstance(entry, dict):
                continue
            enabled = entry.get("enabled")
            updated_at = entry.get("updated_at")
            if isinstance(enabled, bool):
                state["presets"][preset_id]["enabled"] = enabled
            if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
                state["presets"][preset_id]["updated_at"] = float(updated_at)
        return state

    def _save_atomic_locked(self, data: dict[str, Any]) -> None:
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".presets-",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @classmethod
    def _materialize_preset(cls, preset_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        base = cls._PRESET_BY_ID[preset_id]
        return {
            "id": base["id"],
            "name": base["name"],
            "description": base["description"],
            "signal": base["signal"],
            "cycles": base["cycles"],
            "duration_sec": base["duration_sec"],
            "if_on": bool(base["if_on"]),
            "targets": list(base["targets"]),
            "quiet_hours_policy": base["quiet_hours_policy"],
            "quiet_hours_label": base["quiet_hours_label"],
            "dedupe_scope": base["dedupe_scope"],
            "enabled": bool(entry.get("enabled", False)),
            "updated_at": entry.get("updated_at"),
        }

    def list_presets(self) -> list[dict[str, Any]]:
        """Return all 4 canonical opt-in presets merged with persisted state."""
        with self._lock:
            state = self._load_locked()
            return [
                self._materialize_preset(preset["id"], state["presets"][preset["id"]])
                for preset in DEFAULT_ALERT_PRESETS
            ]

    def get_preset(self, preset_id: str) -> dict[str, Any] | None:
        """Return one preset descriptor by ID, or ``None`` if unknown."""
        clean_id = str(preset_id or "").strip()
        if clean_id not in self._PRESET_BY_ID:
            return None
        with self._lock:
            state = self._load_locked()
            return self._materialize_preset(clean_id, state["presets"][clean_id])

    def set_enabled(
        self,
        preset_id: str,
        enabled: bool,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Atomically enable or disable a canonical opt-in alert preset."""
        clean_id = str(preset_id or "").strip()
        if clean_id not in self._PRESET_BY_ID:
            raise KeyError(f"Unknown preset_id: {clean_id!r}")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        ts = time.time() if now is None else float(now)
        with self._lock:
            state = self._load_locked()
            state["presets"][clean_id] = {"enabled": enabled, "updated_at": ts}
            self._save_atomic_locked(state)
            return self._materialize_preset(clean_id, state["presets"][clean_id])

    def summary(self) -> dict[str, Any]:
        """Return a safe, secret-free summary of opt-in alert presets."""
        items = self.list_presets()
        enabled_ids = [item["id"] for item in items if item["enabled"]]
        return {
            "total": len(items),
            "enabled_count": len(enabled_ids),
            "enabled_ids": enabled_ids,
            "items": items,
        }


class HueAlertsAdapter:
    """High-level adapter enforcing policy, cooldowns, and ``standby_degraded``."""

    def __init__(
        self,
        *,
        cooldown_ledger: CooldownLedger | None = None,
        preset_store: PresetStore | None = None,
        runner: RunnerFn | None = None,
        quiet_start_hour: int = DEFAULT_QUIET_START_HOUR,
        quiet_end_hour: int = DEFAULT_QUIET_END_HOUR,
        desk_targets: tuple[str, ...] = DEFAULT_DESK_TARGETS,
        min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
    ) -> None:
        self.cooldown_ledger = cooldown_ledger if cooldown_ledger is not None else CooldownLedger()
        self.preset_store = preset_store if preset_store is not None else PresetStore()
        self._runner = runner
        self.quiet_start_hour = quiet_start_hour
        self.quiet_end_hour = quiet_end_hour
        self.desk_targets = tuple(desk_targets)
        self.min_gap_sec = float(min_gap_sec)
        self._trigger_lock = threading.RLock()
        self._in_flight_keys: set[str] = set()
        self._in_flight_live: bool = False
        self._probe_lock = threading.RLock()
        self._probe_cache: dict[str, Any] | None = None
        self._probe_cache_ts: float = 0.0
        self._consecutive_failures: int = 0
        self._was_degraded: bool = False
        self._last_recovered_at: float | None = None

    def _active_runner(self, runner: RunnerFn | None) -> RunnerFn:
        if runner is not None:
            return runner
        if self._runner is not None:
            return self._runner
        return _default_subprocess_runner

    def probe_health(
        self,
        *,
        runner: RunnerFn | None = None,
        timeout: float = _PROBE_TIMEOUT_DEFAULT,
        max_age_sec: float | None = DEFAULT_PROBE_TTL_SEC,
        fresh: bool = False,
        now_monotonic: float | None = None,
    ) -> dict[str, Any]:
        """Run read-only ``["hue", "list"]`` probe with optional TTL caching.

        When ``runner`` is not overridden per call, successful and degraded
        probe results are cached for ``max_age_sec`` seconds (default 15.0s)
        unless ``fresh=True`` is passed. Repeated offline failures always stay
        in ``standby_degraded`` with ``breaker_tripped=False`` and immediately
        transition back to ``ok`` (``recovered_from_degraded=True``) once the
        bridge comes online.
        """
        use_cache = (
            runner is None
            and max_age_sec is not None
            and float(max_age_sec) > 0.0
        )
        now_ts = time.monotonic() if now_monotonic is None else float(now_monotonic)
        if use_cache and not fresh:
            with self._probe_lock:
                if (
                    self._probe_cache is not None
                    and (now_ts - self._probe_cache_ts) < float(max_age_sec)
                ):
                    cached = dict(self._probe_cache)
                    cached["breaker_tripped"] = False
                    cached["cached"] = True
                    cached["cache_age_sec"] = round(max(0.0, now_ts - self._probe_cache_ts), 3)
                    return cached

        argv = ["hue", "list"]
        fn = self._active_runner(runner)
        result: dict[str, Any]
        try:
            res = fn(argv, float(timeout))
            rc, _stdout, stderr = _unpack_runner_result(res)
        except FileNotFoundError as exc:
            result = _standby_degraded_response(f"hue binary not found: {exc}")
        except subprocess.TimeoutExpired:
            result = _standby_degraded_response(f"hue probe timed out after {timeout}s")
        except OSError as exc:
            result = _standby_degraded_response(f"hue probe OS error: {exc}")
        else:
            if rc != 0:
                detail = stderr.strip() or f"hue list exited with code {rc}"
                result = _standby_degraded_response(detail, returncode=rc)
            else:
                result = {
                    "ok": True,
                    "status": "ok",
                    "available": True,
                    "breaker_tripped": False,
                    "remediation": "",
                    "returncode": 0,
                }

        with self._probe_lock:
            if result["status"] == "ok":
                recovered = self._was_degraded or self._consecutive_failures > 0
                if recovered:
                    self._last_recovered_at = time.time()
                self._consecutive_failures = 0
                self._was_degraded = False
                result["consecutive_failures"] = 0
                result["recovered_from_degraded"] = recovered
                result["last_recovered_at"] = self._last_recovered_at
            else:
                self._consecutive_failures += 1
                self._was_degraded = True
                result["status"] = "standby_degraded"
                result["available"] = False
                result["breaker_tripped"] = False
                result["consecutive_failures"] = self._consecutive_failures
                result["recovered_from_degraded"] = False
                result["last_recovered_at"] = self._last_recovered_at
            if use_cache:
                self._probe_cache = dict(result)
                self._probe_cache_ts = now_ts
        result["cached"] = False
        result["cache_age_sec"] = 0.0
        return result

    def trigger_alert(
        self,
        *,
        signal: str,
        targets: list[str] | tuple[str, ...] | str | None = None,
        cycles: int | None = None,
        duration_sec: int | None = None,
        if_on: bool = True,
        dry_run: bool = False,
        dedupe_key: str = "",
        quiet_hours_enabled: bool = True,
        now_local: datetime | dt_time | None = None,
        now_ts: float | None = None,
        min_gap_sec: float | None = None,
        runner: RunnerFn | None = None,
        timeout: float = _RUNNER_TIMEOUT_DEFAULT,
    ) -> dict[str, Any]:
        """Validate policy & cooldowns, then invoke allowlisted ``hue alert``."""
        policy = evaluate_alert_policy(
            signal=signal,
            targets=targets,
            cycles=cycles,
            duration_sec=duration_sec,
            if_on=if_on,
            dry_run=dry_run,
            quiet_hours_enabled=quiet_hours_enabled,
            now_local=now_local,
            start_hour=self.quiet_start_hour,
            end_hour=self.quiet_end_hour,
            desk_targets=self.desk_targets,
        )
        if not policy["allowed"]:
            return {
                "ok": True,
                "status": "skipped_quiet_hours",
                "reason": policy["reason"],
                "signal": policy["signal"],
                "quiet_hours_active": True,
                "executed": False,
                "dry_run": bool(dry_run),
                "breaker_tripped": False,
                "argv": None,
            }

        argv: list[str] = policy["argv"]
        gap = self.min_gap_sec if min_gap_sec is None else float(min_gap_sec)
        key = str(dedupe_key or "").strip()

        if dry_run:
            allowed, cooldown_reason = self.cooldown_ledger.check(
                dedupe_key,
                now=now_ts,
                min_gap_sec=gap,
            )
            if not allowed:
                return {
                    "ok": True,
                    "status": cooldown_reason,
                    "reason": cooldown_reason,
                    "signal": policy["signal"],
                    "quiet_hours_active": policy["quiet_hours_active"],
                    "downshifted": policy["downshifted"],
                    "executed": False,
                    "dry_run": True,
                    "breaker_tripped": False,
                    "argv": None,
                }
        else:
            with self._trigger_lock:
                if self._in_flight_live or (key and key in self._in_flight_keys):
                    return {
                        "ok": True,
                        "status": "skipped_cooldown",
                        "reason": "in_flight",
                        "signal": policy["signal"],
                        "quiet_hours_active": policy["quiet_hours_active"],
                        "downshifted": policy["downshifted"],
                        "executed": False,
                        "dry_run": False,
                        "breaker_tripped": False,
                        "argv": None,
                    }
                allowed, cooldown_reason = self.cooldown_ledger.check(
                    dedupe_key,
                    now=now_ts,
                    min_gap_sec=gap,
                )
                if not allowed:
                    return {
                        "ok": True,
                        "status": cooldown_reason,
                        "reason": cooldown_reason,
                        "signal": policy["signal"],
                        "quiet_hours_active": policy["quiet_hours_active"],
                        "downshifted": policy["downshifted"],
                        "executed": False,
                        "dry_run": False,
                        "breaker_tripped": False,
                        "argv": None,
                    }
                self._in_flight_live = True
                if key:
                    self._in_flight_keys.add(key)

        fn = self._active_runner(runner)
        cooldown_record_degraded = False
        try:
            try:
                res = fn(argv, float(timeout))
                rc, _stdout, stderr = _unpack_runner_result(res)
            except FileNotFoundError as exc:
                return _standby_degraded_response(f"hue binary not found: {exc}", argv=argv)
            except subprocess.TimeoutExpired:
                return _standby_degraded_response(f"hue alert timed out after {timeout}s", argv=argv)
            except OSError as exc:
                return _standby_degraded_response(f"hue alert OS error: {exc}", argv=argv)

            if rc != 0:
                detail = stderr.strip() or f"hue alert exited with code {rc}"
                return _standby_degraded_response(detail, argv=argv, returncode=rc)

            if not dry_run:
                try:
                    self.cooldown_ledger.record(dedupe_key, now=now_ts)
                except OSError:
                    cooldown_record_degraded = True
        finally:
            if not dry_run:
                with self._trigger_lock:
                    self._in_flight_live = False
                    if key:
                        self._in_flight_keys.discard(key)

        result: dict[str, Any] = {
            "ok": True,
            "status": "dry_run" if dry_run else "ok",
            "available": True,
            "breaker_tripped": False,
            "signal": policy["signal"],
            "quiet_hours_active": policy["quiet_hours_active"],
            "downshifted": policy["downshifted"],
            "if_on": policy["if_on"],
            "dry_run": bool(dry_run),
            "executed": True,
            "argv": argv,
            "returncode": 0,
        }
        if cooldown_record_degraded:
            result["cooldown_record_degraded"] = True
        return result

    def rooms_metadata(self) -> list[dict[str, Any]]:
        """Return safe read-only room & scene descriptors for UI rendering."""
        return [
            {
                "id": room["id"],
                "name": room["name"],
                "targets": list(room["targets"]),
                "default_scene": room["default_scene"],
                "scenes": list(room["scenes"]),
            }
            for room in DEFAULT_ROOMS
        ]

    def bindings_metadata(self) -> list[dict[str, Any]]:
        """Return default bounded event-to-signal binding descriptors."""
        return [dict(binding) for binding in DEFAULT_BINDINGS]

    def policy_summary(self, *, now_local: datetime | dt_time | None = None) -> dict[str, Any]:
        """Return safe read-only policy metadata for ``GET /api/hue/status``."""
        return {
            "quiet_hours": {
                "start_hour": self.quiet_start_hour,
                "end_hour": self.quiet_end_hour,
                "active": is_quiet_hours(
                    now_local,
                    start_hour=self.quiet_start_hour,
                    end_hour=self.quiet_end_hour,
                ),
            },
            "desk_targets": list(self.desk_targets),
            "allowed_signals": sorted(ALLOWED_SIGNALS),
            "min_cycles": MIN_CYCLES,
            "max_cycles": MAX_CYCLES,
            "min_duration_sec": MIN_DURATION_SEC,
            "max_duration_sec": MAX_DURATION_SEC,
            "min_gap_sec": self.min_gap_sec,
        }


_DEFAULT_ADAPTER = HueAlertsAdapter()


def get_default_adapter() -> HueAlertsAdapter:
    """Return the process-wide default ``HueAlertsAdapter``."""
    return _DEFAULT_ADAPTER
