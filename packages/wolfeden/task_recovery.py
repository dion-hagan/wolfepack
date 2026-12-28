#!/usr/bin/env python3
"""Zero-token Task Recovery watchdog for dropped Bridge memos, cards and commitments.

``task_ledger.py`` records un-beaded commitments while a session is still alive.
This module is the watchdog layer on top of it: every scan reads the Bridge
inbox/audit log, the commitment ledger and the live thread-rotation state, then

* reconciles Bridge memos that were bead-ed after the fact,
* files work that was dropped (an un-beaded Bridge memo, an un-clicked decision
  card, an obligation left behind by a fresh-shift rotation) into a durable
  drops ledger (``~/.wolfepack/task-drops-ledger.jsonl``),
* resurfaces orphaned cards onto the live leaf thread, and
* auto-files ``[Auto-Recovered]`` Beads for anything still open, idempotently
  through a ``[recovery-key:<fingerprint>]`` marker in the Bead body.

Design rules (the same ones ``task_ledger.py`` follows):

* Stdlib only, and it never imports ``server`` (that is passed lazily as ``srv``).
* Zero LLM tokens: a scan is pure file/IPC reading plus deterministic
  reconciliation, so ``llm_tokens_used`` is always ``0``.
* LF endings, UTF-8, atomic ``.tmp`` + ``os.replace`` writes under one RLock.
* Timestamps are strictly ISO-8601 UTC ending in ``Z``.
* Every external adapter is injectable and fail-open, so the service runs both
  inside a live server and inside a hermetic test sandbox.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import importlib
import json
import os
import pathlib
import re
import threading
import uuid
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Storage & schema constants
# ---------------------------------------------------------------------------

DEFAULT_INTAKE_PATH = pathlib.Path.home() / ".wolfepack" / "task-intake.jsonl"
DEFAULT_DROPS_LEDGER_PATH = pathlib.Path.home() / ".wolfepack" / "task-drops-ledger.jsonl"
DEFAULT_DROPS_SUMMARY_PATH = pathlib.Path.home() / ".wolfepack" / "task-drops-summary.json"
DEFAULT_RECOVERY_CONFIG_PATH = pathlib.Path.home() / ".wolfepack" / "task-recovery-config.json"

INTAKE_PATH_ENV = "WOLFEPACK_TASK_INTAKE_PATH"
DROPS_LEDGER_PATH_ENV = "WOLFEPACK_TASK_DROPS_LEDGER_PATH"
DROPS_SUMMARY_PATH_ENV = "WOLFEPACK_TASK_DROPS_SUMMARY_PATH"
RECOVERY_CONFIG_PATH_ENV = "WOLFEPACK_TASK_RECOVERY_CONFIG_PATH"

TASK_RECOVERY_SCHEDULE_ID = "builtin-task-recovery"
TASK_RECOVERY_SCHEDULE_NAME = "Zero-Drop Task Recovery"
# The scheduler validates ``action_type`` against its own allow-list; a build
# that has not wired a task-recovery runner yet rejects this value and
# ``ensure_task_recovery_schedule`` then returns ``None`` instead of creating a
# schedule whose tick would misfire as some other action.
TASK_RECOVERY_ACTION_TYPE = "task_recovery"

SSE_CARD_RESURFACED_EVENT = "task_recovery_card_resurfaced"
SSE_SHIFT_ROTATED_EVENT = "task_recovery_shift_rotated"
SSE_BRIDGE_UNREAD_STALE_EVENT = "task_recovery_bridge_unread_stale"
SSE_STALLED_P0_EVENT = "task_recovery_stalled_p0"

AUTO_FILE_TITLE_PREFIX = "[Auto-Recovered]"
AUTO_FILE_LABELS = ("auto-recovered", "watchdog")
AUTO_FILE_ISSUE_TYPE = "task"
MAX_AUTO_FILE_TITLE_CHARS = 180

# Bridge message kinds that represent work a human or agent still owes.
WORK_KINDS = frozenset({"request", "bug_report", "handoff", "question"})
# Automated noise that must never become a drop (Day-0 subject filters).
IGNORE_SUBJ_PREFIXES = (
    "graceful server restart",
    "quick dedup",
    "duplicate bead",
    "reopen ",
    "read-only audit:",
)
IGNORE_SUBJ_CONTAINS = ("incident watch",)
# wp-4y0.38 (Retro #2 #5): routine operational telemetry — Pulse window notices,
# Ready Queue wakes, fleet standstill alerts and model stack proposals — must
# never become false Zero-Drop drops or noisy ``[Auto-Recovered]`` Beads. The
# unambiguous telemetry tokens apply to every Bridge kind. The ``pulse `` prefix
# only covers TRANSIENT window notices: memos a human filed as work (``bug_report``
# / ``question``) are always preserved, and a pulse-prefixed subject that describes
# a topic rather than a status ("Pulse lock_drain hygiene: stale cold sessions…")
# stays work too — the task_ledger M1 preservation invariant, pinned by
# test_pulse_stale_drain_and_recovery_fyi.
OPERATIONAL_NOISE_PREFIXES = ("pulse ",)
OPERATIONAL_NOISE_CONTAINS = (
    "ready queue auto-wake",
    "fleet standstill",
    "model stack switch proposed",
)
# Kinds whose memos task_ledger preserves even when they mention Pulse.
_PRESERVED_WORK_KINDS = frozenset({"bug_report", "question"})
# Transient Pulse status shape (task_ledger's own noun/verb vocabulary, but not
# end-anchored): "Pulse auto-resume started for 3 sessions" is telemetry, while
# "Pulse lock_drain hygiene: …" is a filed work topic.
_PULSE_TRANSIENT_SHAPE_RE = re.compile(
    r"^pulse\s+(?:lock[_ -]?drain|checkpoint|wind[_ -]?down|auto[- ]?resume)\s+"
    r"(?:active|started|starting|entered|triggered|complete|completed|finished|"
    r"skipped|window|grace|notice)\b",
    re.IGNORECASE,
)
# The Den lead project is infrastructure, not a drop target.
DEN_PROJECT_IDS = frozenset({"", "den"})

DROP_STATUS_OPEN = "open"
DROP_STATUS_RECOVERING = "recovering"
DROP_STATUS_RECOVERED = "recovered"
DROP_STATUS_DISMISSED = "dismissed"
DROP_STATUS_RESOLVED = "resolved"
ACTIVE_DROP_STATUSES = frozenset({DROP_STATUS_OPEN, DROP_STATUS_RECOVERING})
# Deliberately closed rows (wp-4y0.25): dismissed by a human/Den Lead or the TTL
# reconciliation, or resolved because the obligation left the task ledger. They are
# terminal (never resurrected) and never count as unrecovered in the Zero-Drop KPIs.
CLOSED_DROP_STATUSES = frozenset({DROP_STATUS_DISMISSED, DROP_STATUS_RESOLVED})
# #den Bridge records whose state consumed the obligation (wp-4y0.25 RC3): a den
# bridge memo drops row is reconciled once the aggregated Bridge state is one of
# these instead of staying open forever.
_DEN_RESOLVED_BRIDGE_STATUSES = frozenset({"acknowledged", "replied", "dismissed"})

INTAKE_STATUS_TRACKED = "tracked"
INTAKE_STATUS_DROPPED = "dropped"
INTAKE_STATUS_BEADED = "beaded"

CAUSE_BRIDGE_UNFILED = "bridge_unfiled"
CAUSE_BRIDGE_UNREAD_STALE = "bridge_unread_stale"
CAUSE_SHIFT_ROTATION = "shift_rotation"
CAUSE_UNCLICKED_CARD = "unclicked_decision_card"
CAUSE_UNBEADED_COMMITMENT = "unbeaded_commitment"

RECOVERY_MODE_AUTO = "auto"
RECOVERY_MODE_MANUAL = "manual"

BRIDGE_LOG_LIMIT = 250
BRIDGE_INBOX_LIMIT = 200
COMMITMENT_LIMIT = 500
DEFAULT_STATUS_LIMIT = 50
MAX_STATUS_LIMIT = 500
# wp-4y0.25: cap on one bulk dismiss/resolve request.
MAX_BULK_DROP_IDS = 500

DEFAULT_RECOVERY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "interval_minutes": 15,
    "cron": "*/15 * * * *",
    "auto_file_beads": True,
    "resurface_cards": True,
    "dry_run_default": False,
    "min_drop_age_minutes": 15.0,
    "lookback_hours": 48.0,
    # wp-4y0.25 (RC1): a pending #den card/item older than this is dismissed by the
    # scan reconciliation instead of staying open forever (den has no project cwd,
    # so stage 3 can never auto-file a Bead for it).
    "card_ttl_hours": 72.0,
    # wp-4y0.38 (Retro #2 #5): an unclicked decision/action card whose thread was
    # archived or rotated AND that is older than this is auto-cleared as stale
    # churn instead of being resurfaced or auto-filed as a dropped-work Bead.
    "stale_decision_card_hours": 24.0,
    # wp-4y0.54: SLA for high-priority / CEO / Gate0 unread Bridge inbox memos
    # sitting on a sleeping Lead Alpha, and stall threshold for non-blocked
    # in_progress P0 Beads with 0 active running sessions.
    "high_priority_bridge_sla_minutes": 30.0,
    "p0_stall_minutes": 30.0,
}

_BOOL_KEYS = ("enabled", "auto_file_beads", "resurface_cards", "dry_run_default")
_MIN_INTERVAL_MINUTES = 1
_MAX_INTERVAL_MINUTES = 1440
_MIN_DROP_AGE_MINUTES = 0.0
_MAX_DROP_AGE_MINUTES = 1440.0
_MIN_LOOKBACK_HOURS = 1.0
_MAX_LOOKBACK_HOURS = 720.0
_MIN_CARD_TTL_HOURS = 1.0
_MAX_CARD_TTL_HOURS = 720.0
_MIN_STALE_DECISION_CARD_HOURS = 1.0
_MAX_STALE_DECISION_CARD_HOURS = 720.0
_MIN_HIGH_PRIORITY_BRIDGE_SLA_MINUTES = 0.0
_MAX_HIGH_PRIORITY_BRIDGE_SLA_MINUTES = 1440.0
_MIN_P0_STALL_MINUTES = 0.0
_MAX_P0_STALL_MINUTES = 1440.0

_CRON_FIELD_RE = re.compile(r"^(\*|\d+)(-\d+)?(/\d+)?$")
_SHIFT_DIGITS_RE = re.compile(r"(\d+)")
_URGENT_PRIORITY_TOKENS = frozenset({"urgent", "high", "p0", "p1", "critical", "sev1", "sev-1"})
_URGENT_BLOB_TOKENS = ("urgent", "asap", "blocker", "critical", "sev1", "sev-1", "p0")
# wp-4y0.54: high-priority Bridge SLA tokens and CEO/Gate0 subject cues.
_HIGH_PRIORITY_BRIDGE_TOKENS = frozenset({"high", "urgent", "p0", "critical"})
_HIGH_PRIORITY_BRIDGE_CUE_RE = re.compile(
    r"(?<![a-z0-9_-])(?:ceo\s+p[01]|p0(?=\s|[:\]]|$)|gate0(?![a-z0-9]))",
    re.IGNORECASE,
)
_BRIDGE_LEAD_TURN_GRACE_MINUTES = 5.0
_BRIDGE_RESOLVED_STATUSES = frozenset({"acknowledged", "replied", "dismissed"})
# Mirror the canonical 9-status busy set from projects.py (_ACTIVE_SESSION_STATUSES)
# and pack_failover.py (_ACTIVE_THREAD_STATUSES) so Task Recovery and failover agree.
_RUNNING_SESSION_STATUSES = frozenset({
    "running", "busy", "working", "thinking", "active",
    "in_progress", "streaming", "waiting", "queued",
})
_ALPHA_ROLE_TOKENS = frozenset({"alpha", "orchestrator"})
_CLOSED_BEAD_STATUSES = frozenset({"closed", "done", "resolved", "dismissed"})
_BLOCKING_DEP_TYPES = frozenset({"", "blocks", "blocked-by", "blocked_by", "depends_on", "depends-on", "waits-for", "waits_for"})

_RECOVERY_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# Safe sibling imports
# ---------------------------------------------------------------------------


def _import_sibling(name: str) -> Any:
    """Import ``packages/wolfeden/<name>`` flat or package-relative, else ``None``."""
    try:
        return importlib.import_module(name)
    except ImportError:
        pass
    package = __package__ or ""
    if package:
        try:
            return importlib.import_module(f"{package}.{name}")
        except ImportError:
            pass
    return None


def _task_ledger_module() -> Any:
    return _import_sibling("task_ledger")


def _thread_rotation_module() -> Any:
    return _import_sibling("thread_rotation")


def _beads_store_module() -> Any:
    return _import_sibling("beads_store")


def _scheduler_module() -> Any:
    return _import_sibling("scheduler")


# ---------------------------------------------------------------------------
# Time helpers (strictly ISO-8601 UTC, always ``Z``-suffixed)
# ---------------------------------------------------------------------------


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _coerce_dt(value: Any) -> datetime.datetime | None:
    """Normalize a datetime, ISO string or epoch number to an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        parsed: datetime.datetime | None = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed = datetime.datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                return None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.datetime.fromtimestamp(float(value), datetime.timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def iso_z(value: Any = None) -> str:
    """Render ``value`` (or now) as ``YYYY-MM-DDTHH:MM:SSZ`` in UTC."""
    moment = _coerce_dt(value) or _utc_now()
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_epoch(value: Any) -> float | None:
    moment = _coerce_dt(value)
    if moment is None:
        return None
    try:
        return moment.timestamp()
    except (OSError, OverflowError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Path resolvers (explicit arg -> env var -> module default)
# ---------------------------------------------------------------------------


def _resolve_env_path(explicit: Any, env_name: str, default: pathlib.Path) -> pathlib.Path:
    if explicit is not None and str(explicit).strip():
        return pathlib.Path(str(explicit).strip())
    env_val = os.environ.get(env_name, "").strip()
    if env_val:
        return pathlib.Path(env_val)
    return default


def resolve_intake_path(path: Any = None) -> pathlib.Path:
    """Resolve the intake JSONL path: explicit arg, env var, or default."""
    return _resolve_env_path(path, INTAKE_PATH_ENV, DEFAULT_INTAKE_PATH)


def resolve_drops_ledger_path(path: Any = None) -> pathlib.Path:
    """Resolve the drops-ledger JSONL path: explicit arg, env var, or default."""
    return _resolve_env_path(path, DROPS_LEDGER_PATH_ENV, DEFAULT_DROPS_LEDGER_PATH)


def resolve_drops_summary_path(path: Any = None) -> pathlib.Path:
    """Resolve the drops-summary JSON path: explicit arg, env var, or default."""
    return _resolve_env_path(path, DROPS_SUMMARY_PATH_ENV, DEFAULT_DROPS_SUMMARY_PATH)


def resolve_recovery_config_path(path: Any = None) -> pathlib.Path:
    """Resolve the recovery-config JSON path: explicit arg, env var, or default."""
    return _resolve_env_path(path, RECOVERY_CONFIG_PATH_ENV, DEFAULT_RECOVERY_CONFIG_PATH)


# ---------------------------------------------------------------------------
# Atomic, lock-protected disk IO
# ---------------------------------------------------------------------------


def _tmp_sibling(target: pathlib.Path) -> pathlib.Path:
    return target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def _write_text_atomic(target: pathlib.Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _tmp_sibling(target)
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _write_jsonl_atomic(target: pathlib.Path, rows: list[dict[str, Any]]) -> None:
    chunks = [
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in rows
        if isinstance(row, dict)
    ]
    _write_text_atomic(target, "".join(chunks))


def _write_json_atomic(target: pathlib.Path, payload: Any) -> None:
    _write_text_atomic(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _load_jsonl_unlocked(target: pathlib.Path) -> list[dict[str, Any]]:
    """Parse every JSON object line of ``target``; blank/malformed lines are skipped."""
    rows: list[dict[str, Any]] = []
    if not target.is_file():
        return rows
    try:
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return rows
    return rows


def _load_json_unlocked(target: pathlib.Path) -> Any:
    if not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _is_finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def _fallback_parse_cron(expr: str) -> None:
    """Minimal 5-field cron shape check, used only when the scheduler is absent."""
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron must have 5 fields: {expr!r}")
    for part in parts:
        for seg in part.split(","):
            if not _CRON_FIELD_RE.match(seg):
                raise ValueError(f"invalid cron field {part!r} in {expr!r}")


def _validate_cron(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("cron must be a string")
    raw = value.strip()
    if not raw:
        raise ValueError("cron must be a non-empty string")
    scheduler_mod = _scheduler_module()
    aliases = dict(getattr(scheduler_mod, "CRON_ALIASES", {}) or {}) if scheduler_mod is not None else {}
    parse = getattr(scheduler_mod, "parse_cron", None) if scheduler_mod is not None else None
    expanded = aliases.get(raw.lower(), raw)
    if callable(parse):
        try:
            result = parse(expanded)
        except Exception as exc:
            raise ValueError(f"invalid cron expression {value!r}: {exc}") from exc
        if result is None:
            raise ValueError(f"invalid cron expression {value!r}")
    else:
        _fallback_parse_cron(expanded)
    return expanded


def _validate_bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _validate_float_range(value: Any, key: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    num = float(value)
    if not _is_finite(num):
        raise ValueError(f"{key} must be a finite number")
    if not (lo <= num <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def _validate_int_range(value: Any, key: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and value.is_integer():
        num = int(value)
    else:
        raise ValueError(f"{key} must be an integer")
    if not (lo <= num <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def derive_cron_from_interval(minutes: int) -> str:
    """Map an interval in minutes onto an equivalent 5-field cron expression."""
    value = int(minutes)
    if 1 <= value < 60:
        return f"*/{value} * * * *"
    if value == 60:
        return "0 * * * *"
    if value == 1440:
        return "0 0 * * *"
    if value % 60 == 0:
        return f"0 */{value // 60} * * *"
    return f"*/{min(value, 59)} * * * *"


def validate_config_updates(updates: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    """Strictly validate a PATCH payload; returns cleaned known keys only.

    Raises ``ValueError`` with a readable message for unknown keys, wrong types
    or out-of-range values. When ``interval_minutes`` is supplied without
    ``cron``, an equivalent ``cron`` is derived and validated too.
    """
    if not isinstance(updates, dict):
        raise ValueError("config updates must be a dict")
    _ = current  # accepted for call-site symmetry; every bound is absolute
    unknown = sorted(str(k) for k in updates if k not in DEFAULT_RECOVERY_CONFIG)
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(unknown)}")

    out: dict[str, Any] = {}
    for key in _BOOL_KEYS:
        if key in updates:
            out[key] = _validate_bool(updates[key], key)
    if "interval_minutes" in updates:
        out["interval_minutes"] = _validate_int_range(
            updates["interval_minutes"], "interval_minutes",
            _MIN_INTERVAL_MINUTES, _MAX_INTERVAL_MINUTES,
        )
    if "min_drop_age_minutes" in updates:
        out["min_drop_age_minutes"] = _validate_float_range(
            updates["min_drop_age_minutes"], "min_drop_age_minutes",
            _MIN_DROP_AGE_MINUTES, _MAX_DROP_AGE_MINUTES,
        )
    if "lookback_hours" in updates:
        out["lookback_hours"] = _validate_float_range(
            updates["lookback_hours"], "lookback_hours",
            _MIN_LOOKBACK_HOURS, _MAX_LOOKBACK_HOURS,
        )
    if "card_ttl_hours" in updates:
        out["card_ttl_hours"] = _validate_float_range(
            updates["card_ttl_hours"], "card_ttl_hours",
            _MIN_CARD_TTL_HOURS, _MAX_CARD_TTL_HOURS,
        )
    if "stale_decision_card_hours" in updates:
        out["stale_decision_card_hours"] = _validate_float_range(
            updates["stale_decision_card_hours"], "stale_decision_card_hours",
            _MIN_STALE_DECISION_CARD_HOURS, _MAX_STALE_DECISION_CARD_HOURS,
        )
    if "high_priority_bridge_sla_minutes" in updates:
        out["high_priority_bridge_sla_minutes"] = _validate_float_range(
            updates["high_priority_bridge_sla_minutes"], "high_priority_bridge_sla_minutes",
            _MIN_HIGH_PRIORITY_BRIDGE_SLA_MINUTES, _MAX_HIGH_PRIORITY_BRIDGE_SLA_MINUTES,
        )
    if "p0_stall_minutes" in updates:
        out["p0_stall_minutes"] = _validate_float_range(
            updates["p0_stall_minutes"], "p0_stall_minutes",
            _MIN_P0_STALL_MINUTES, _MAX_P0_STALL_MINUTES,
        )
    if "cron" in updates:
        out["cron"] = _validate_cron(updates["cron"])
    if "interval_minutes" in out and "cron" not in out:
        out["cron"] = _validate_cron(derive_cron_from_interval(out["interval_minutes"]))
    return out


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge ``raw`` over the defaults, falling back per key on invalid values."""
    cfg = dict(DEFAULT_RECOVERY_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    for key in _BOOL_KEYS:
        try:
            if key in raw:
                cfg[key] = _validate_bool(raw[key], key)
        except ValueError:
            pass
    try:
        if raw.get("interval_minutes") is not None:
            cfg["interval_minutes"] = _validate_int_range(
                raw["interval_minutes"], "interval_minutes",
                _MIN_INTERVAL_MINUTES, _MAX_INTERVAL_MINUTES,
            )
    except ValueError:
        pass
    try:
        if raw.get("min_drop_age_minutes") is not None:
            cfg["min_drop_age_minutes"] = _validate_float_range(
                raw["min_drop_age_minutes"], "min_drop_age_minutes",
                _MIN_DROP_AGE_MINUTES, _MAX_DROP_AGE_MINUTES,
            )
    except ValueError:
        pass
    try:
        if raw.get("lookback_hours") is not None:
            cfg["lookback_hours"] = _validate_float_range(
                raw["lookback_hours"], "lookback_hours",
                _MIN_LOOKBACK_HOURS, _MAX_LOOKBACK_HOURS,
            )
    except ValueError:
        pass
    try:
        if raw.get("card_ttl_hours") is not None:
            cfg["card_ttl_hours"] = _validate_float_range(
                raw["card_ttl_hours"], "card_ttl_hours",
                _MIN_CARD_TTL_HOURS, _MAX_CARD_TTL_HOURS,
            )
    except ValueError:
        pass
    try:
        if raw.get("stale_decision_card_hours") is not None:
            cfg["stale_decision_card_hours"] = _validate_float_range(
                raw["stale_decision_card_hours"], "stale_decision_card_hours",
                _MIN_STALE_DECISION_CARD_HOURS, _MAX_STALE_DECISION_CARD_HOURS,
            )
    except ValueError:
        pass
    try:
        if raw.get("high_priority_bridge_sla_minutes") is not None:
            cfg["high_priority_bridge_sla_minutes"] = _validate_float_range(
                raw["high_priority_bridge_sla_minutes"], "high_priority_bridge_sla_minutes",
                _MIN_HIGH_PRIORITY_BRIDGE_SLA_MINUTES, _MAX_HIGH_PRIORITY_BRIDGE_SLA_MINUTES,
            )
    except ValueError:
        pass
    try:
        if raw.get("p0_stall_minutes") is not None:
            cfg["p0_stall_minutes"] = _validate_float_range(
                raw["p0_stall_minutes"], "p0_stall_minutes",
                _MIN_P0_STALL_MINUTES, _MAX_P0_STALL_MINUTES,
            )
    except ValueError:
        pass
    try:
        if raw.get("cron") is not None:
            cfg["cron"] = _validate_cron(raw["cron"])
    except ValueError:
        pass
    return cfg


def load_config(path: Any = None) -> dict[str, Any]:
    """Read and normalize the recovery config from disk."""
    target = resolve_recovery_config_path(path)
    with _RECOVERY_LOCK:
        raw = _load_json_unlocked(target)
    return normalize_config(raw if isinstance(raw, dict) else None)


def save_config(cfg: dict[str, Any], path: Any = None) -> dict[str, Any]:
    """Normalize ``cfg`` and write it atomically; returns the stored config."""
    stored = normalize_config(cfg)
    target = resolve_recovery_config_path(path)
    with _RECOVERY_LOCK:
        _write_json_atomic(target, stored)
    return stored


# ---------------------------------------------------------------------------
# Day-0 compatible drops ledger, intake log and summary
# ---------------------------------------------------------------------------


def load_drops_ledger(path: Any = None) -> list[dict[str, Any]]:
    """Return every drops-ledger row verbatim (extra Day-0 fields included)."""
    target = resolve_drops_ledger_path(path)
    with _RECOVERY_LOCK:
        return _load_jsonl_unlocked(target)


def save_drops_ledger(rows: list[dict[str, Any]], path: Any = None) -> None:
    """Rewrite the whole drops ledger atomically (LF, one compact JSON row per line)."""
    target = resolve_drops_ledger_path(path)
    clean = [row for row in (rows or []) if isinstance(row, dict)]
    with _RECOVERY_LOCK:
        _write_jsonl_atomic(target, clean)


def load_intake(path: Any = None) -> list[dict[str, Any]]:
    """Return every task-intake row verbatim."""
    target = resolve_intake_path(path)
    with _RECOVERY_LOCK:
        return _load_jsonl_unlocked(target)


def save_intake(rows: list[dict[str, Any]], path: Any = None) -> None:
    """Rewrite the whole intake log atomically."""
    target = resolve_intake_path(path)
    clean = [row for row in (rows or []) if isinstance(row, dict)]
    with _RECOVERY_LOCK:
        _write_jsonl_atomic(target, clean)


def record_intake(
    *,
    dedup_key: str,
    summary: str = "",
    project_id: str = "",
    project_slug: str = "",
    source_thread_id: str = "",
    source_shift: Any = None,
    bridge_id: str = "",
    commitment_id: str = "",
    card_key: str = "",
    drop_cause: str = "",
    status: str = INTAKE_STATUS_TRACKED,
    rows: list[dict[str, Any]] | None = None,
    path: Any = None,
    now: Any = None,
) -> dict[str, Any]:
    """Upsert one intake row keyed by ``dedup_key`` and return it.

    Passing ``rows`` updates an in-memory list only (no disk IO), which is what
    a scan uses so ``dry_run`` never touches the filesystem; omitting it loads,
    updates and saves ``path`` in one step.
    """
    key = str(dedup_key or "").strip()
    if not key:
        raise ValueError("dedup_key is required")
    now_iso = iso_z(now)

    if isinstance(rows, list):
        target_rows: list[dict[str, Any]] = rows
        persist = False
    else:
        target_rows = load_intake(path)
        persist = True

    existing: dict[str, Any] | None = None
    for row in target_rows:
        if isinstance(row, dict) and str(row.get("dedup_key") or "").strip() == key:
            existing = row
            break
    if existing is None:
        existing = {"dedup_key": key, "first_seen_at": now_iso, "count": 0}
        target_rows.append(existing)

    try:
        seen = int(existing.get("count") or 0)
    except (TypeError, ValueError):
        seen = 0
    existing["count"] = seen + 1
    existing["last_seen_at"] = now_iso

    for field, value in (
        ("summary", summary),
        ("project_id", project_id),
        ("project_slug", project_slug),
        ("source_thread_id", source_thread_id),
        ("bridge_id", bridge_id),
        ("commitment_id", commitment_id),
        ("card_key", card_key),
        ("drop_cause", drop_cause),
    ):
        text = str(value or "").strip()
        if text:
            existing[field] = text
    if source_shift is not None:
        existing["source_shift"] = source_shift
    clean_status = str(status or "").strip().lower()
    existing["status"] = clean_status or str(existing.get("status") or INTAKE_STATUS_TRACKED)

    if persist:
        save_intake(target_rows, path)
    return existing


def load_summary(path: Any = None) -> dict[str, Any]:
    """Return the persisted drops summary, or ``{}`` when absent/unreadable."""
    target = resolve_drops_summary_path(path)
    with _RECOVERY_LOCK:
        raw = _load_json_unlocked(target)
    return raw if isinstance(raw, dict) else {}


def save_summary(summary: dict[str, Any], path: Any = None) -> None:
    """Write the drops summary atomically."""
    target = resolve_drops_summary_path(path)
    payload = summary if isinstance(summary, dict) else {}
    with _RECOVERY_LOCK:
        _write_json_atomic(target, payload)


# ---------------------------------------------------------------------------
# Row helpers & fingerprinting
# ---------------------------------------------------------------------------


def _fingerprint(dedup_key: str) -> str:
    """Stable short fingerprint of a dedup key, used for the auto-file marker."""
    return hashlib.sha256(str(dedup_key or "").encode("utf-8")).hexdigest()[:16]


def _row_status(row: dict[str, Any]) -> str:
    return str(row.get("status") or DROP_STATUS_OPEN).strip().lower()


def _row_is_den(row: dict[str, Any]) -> bool:
    """True when the row belongs to the #den infrastructure channel (wp-4y0.25).

    Den rows have no project cwd, so the watchdog can never auto-file a Bead for
    them; the KPI separation keeps them out of the real project recovery rate.
    """
    return str(row.get("project_id") or "").strip() in DEN_PROJECT_IDS


def _row_shift(row: dict[str, Any]) -> int | None:
    raw = row.get("source_shift")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            return int(text)
        match = _SHIFT_DIGITS_RE.search(text)
        return int(match.group(1)) if match else None
    return None


def _row_epoch(row: dict[str, Any]) -> float | None:
    """Latest parseable timestamp of ``detected_at`` / ``origin_at``."""
    stamps = [_parse_epoch(row.get("detected_at")), _parse_epoch(row.get("origin_at"))]
    known = [value for value in stamps if value is not None]
    return max(known) if known else None


def _row_age_min(row: dict[str, Any], now_epoch: float) -> float:
    epoch = _row_epoch(row)
    if epoch is None:
        return 0.0
    return max(0.0, (now_epoch - epoch) / 60.0)


def _row_sort_key(row: dict[str, Any]) -> tuple[float, str]:
    epoch = _row_epoch(row)
    return (epoch if epoch is not None else 0.0, str(row.get("id") or ""))


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _is_urgent_row(row: dict[str, Any]) -> bool:
    if str(row.get("drop_cause") or "").strip().lower() == CAUSE_BRIDGE_UNREAD_STALE:
        return True
    priority = str(row.get("bridge_priority") or "").strip().lower()
    if priority in _URGENT_PRIORITY_TOKENS:
        return True
    blob = f"{row.get('summary') or ''} {row.get('drop_cause') or ''}".lower()
    return any(token in blob for token in _URGENT_BLOB_TOKENS)


def compute_summary(
    rows: list[dict[str, Any]] | None,
    *,
    now: Any = None,
    active_at_risk_extra: int = 0,
    orphaned_cards: list[dict[str, Any]] | None = None,
    stalled_p0_beads: list[dict[str, Any]] | None = None,
    intake_count: int = 0,
) -> dict[str, Any]:
    """Fold drop rows into the Day-0 summary schema plus the watchdog KPIs.

    Every Day-0 key is kept (``dropped_24h``, ``recovered_auto``,
    ``unrecovered``, ...) and every ``wp-ynv.2`` key is added on top, so an
    existing summary consumer keeps working unchanged.
    """
    now_dt = _coerce_dt(now) or _utc_now()
    now_epoch = now_dt.timestamp()
    valid = [row for row in (rows or []) if isinstance(row, dict)]

    recovered_rows = [row for row in valid if _row_status(row) == DROP_STATUS_RECOVERED]
    open_rows = [row for row in valid if _row_status(row) == DROP_STATUS_OPEN]
    recovering_count = sum(1 for row in valid if _row_status(row) == DROP_STATUS_RECOVERING)
    dismissed_count = sum(1 for row in valid if _row_status(row) == DROP_STATUS_DISMISSED)
    resolved_count = sum(1 for row in valid if _row_status(row) == DROP_STATUS_RESOLVED)
    closed_count = dismissed_count + resolved_count

    dropped_total = len(valid)
    recovered_total = len(recovered_rows)
    recovered_auto = sum(
        1 for row in recovered_rows
        if str(row.get("recovery_mode") or "").strip().lower() == RECOVERY_MODE_AUTO
    )
    unrecovered = len(open_rows)

    cutoff = now_epoch - 86400.0
    dropped_24h = 0
    for row in valid:
        epoch = _row_epoch(row)
        if epoch is not None and epoch >= cutoff:
            dropped_24h += 1

    latencies: list[float] = []
    for row in recovered_rows:
        raw = row.get("latency_min")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        num = float(raw)
        if _is_finite(num) and num >= 0.0:
            latencies.append(num)
    mean_recovery_min = round(sum(latencies) / len(latencies), 1) if latencies else 0.0

    zero_drop_streak_hours = 0.0
    if valid:
        latest_epoch = max(
            (
                value
                for value in (
                    _parse_epoch(row.get("origin_at")) or _parse_epoch(row.get("detected_at"))
                    for row in valid
                )
                if value is not None
            ),
            default=None,
        )
        if latest_epoch is not None:
            zero_drop_streak_hours = round(max(0.0, (now_epoch - latest_epoch) / 3600.0), 1)

    try:
        extra_at_risk = int(active_at_risk_extra)
    except (TypeError, ValueError):
        extra_at_risk = 0
    if extra_at_risk < 0:
        extra_at_risk = 0

    cards = [card for card in (orphaned_cards or []) if isinstance(card, dict)]
    stalled_p0 = [item for item in (stalled_p0_beads or []) if isinstance(item, dict)]
    try:
        counted_intake = int(intake_count)
    except (TypeError, ValueError):
        counted_intake = 0
    if counted_intake < 0:
        counted_intake = 0

    per_shift: dict[str, dict[str, Any]] = {}
    for row in valid:
        shift = _row_shift(row)
        bucket_key = f"shift-{shift}" if shift is not None else "unassigned"
        bucket = per_shift.setdefault(bucket_key, {
            "shift": shift,
            "dropped": 0,
            "recovered": 0,
            "unrecovered": 0,
            "auto_recovered": 0,
            "thread_ids": [],
        })
        bucket["dropped"] += 1
        status = _row_status(row)
        if status == DROP_STATUS_RECOVERED:
            bucket["recovered"] += 1
            if str(row.get("recovery_mode") or "").strip().lower() == RECOVERY_MODE_AUTO:
                bucket["auto_recovered"] += 1
        elif status == DROP_STATUS_OPEN:
            bucket["unrecovered"] += 1
        thread_id = str(row.get("source_thread_id") or "").strip()
        if thread_id and thread_id not in bucket["thread_ids"]:
            bucket["thread_ids"].append(thread_id)
    for bucket in per_shift.values():
        bucket["thread_ids"].sort()

    shift_attribution = sorted(
        per_shift.values(),
        key=lambda bucket: (bucket["shift"] is None, -(bucket["shift"] or 0)),
    )

    # wp-4y0.25: dismissed/resolved rows are deliberately closed — they never drag
    # the Zero-Drop KPI down. The rate denominator counts only actionable rows.
    actionable_total = dropped_total - closed_count
    recovery_rate_pct = (
        round((recovered_total / actionable_total) * 100.0, 1) if actionable_total > 0 else 100.0
    )

    # wp-4y0.25 KPI separation: real project recovery vs the #den pending queue.
    den_open_rows = [row for row in open_rows if _row_is_den(row)]
    project_open_rows = [row for row in open_rows if not _row_is_den(row)]
    den_pending_card_rows = [
        row for row in den_open_rows
        if bool(row.get("is_card")) or str(row.get("dedup_key") or "").strip().startswith("card:")
    ]
    project_recovered_total = sum(1 for row in recovered_rows if not _row_is_den(row))
    project_dropped_total = sum(1 for row in valid if not _row_is_den(row))
    project_closed_count = sum(
        1 for row in valid
        if not _row_is_den(row) and _row_status(row) in CLOSED_DROP_STATUSES
    )
    project_actionable_total = project_dropped_total - project_closed_count
    project_recovery_rate_pct = (
        round((project_recovered_total / project_actionable_total) * 100.0, 1)
        if project_actionable_total > 0
        else 100.0
    )

    return {
        # Day-0 keys
        "last_scan_at": iso_z(now_dt),
        "dropped_24h": dropped_24h,
        "dropped_total": dropped_total,
        "recovered_total": recovered_total,
        "recovering_count": recovering_count,
        "unrecovered": unrecovered,
        "active_at_risk_count": unrecovered + recovering_count + extra_at_risk,
        "recovery_rate_pct": recovery_rate_pct,
        "mean_recovery_min": mean_recovery_min,
        "zero_drop_streak_hours": zero_drop_streak_hours,
        "per_shift": per_shift,
        "shift_attribution": shift_attribution,
        "open_drops": [copy.deepcopy(row) for row in open_rows],
        # wp-ynv.2 aliases & extras
        "dropped_tasks_total": dropped_total,
        "recovered_tasks_total": recovered_total,
        "recovered_auto": recovered_auto,
        "auto_recovered_count": recovered_auto,
        "unrecovered_count": unrecovered,
        "orphaned_cards_count": len(cards),
        "orphaned_cards": [copy.deepcopy(card) for card in cards],
        "intake_count": counted_intake,
        # wp-4y0.25 closure + KPI-separation keys
        "dismissed_count": dismissed_count,
        "resolved_count": resolved_count,
        "closed_count": closed_count,
        "den_open_drops_count": len(den_open_rows),
        "den_pending_cards_count": len(den_pending_card_rows),
        "project_open_drops": [copy.deepcopy(row) for row in project_open_rows],
        "project_open_drops_count": len(project_open_rows),
        "project_recovery_rate_pct": project_recovery_rate_pct,
        # wp-4y0.54: stalled non-blocked in_progress P0 Beads with 0 active runs.
        "stalled_p0_beads": [copy.deepcopy(item) for item in stalled_p0],
        "stalled_p0_count": len(stalled_p0),
    }


# ---------------------------------------------------------------------------
# Default adapters (all fail-open so a missing peer never breaks a scan)
# ---------------------------------------------------------------------------


def _default_projects_lister(srv: Any = None) -> list[dict[str, Any]]:
    """Live project records (id, slug, name, status, root_cwd); ``[]`` on failure."""
    module = getattr(srv, "_projects", None) if srv is not None else None
    if not callable(getattr(module, "load_projects_state", None)):
        module = module if callable(getattr(module, "list_projects_directory", None)) else _import_sibling("projects")
    if module is None:
        return []
    for attr in ("list_projects", "load_projects_state", "list_projects_directory"):
        fn = getattr(module, attr, None)
        if not callable(fn):
            continue
        try:
            out = fn()
        except Exception:
            continue
        if attr == "load_projects_state":
            items = out.get("projects") if isinstance(out, dict) else None
        else:
            items = out
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _default_bridge_log_lister(*, limit: int = BRIDGE_LOG_LIMIT, **_kwargs: Any) -> list[dict[str, Any]]:
    module = _import_sibling("bridge")
    fn = getattr(module, "list_bridge_log", None) if module is not None else None
    if not callable(fn):
        return []
    try:
        out = fn(limit=limit)
    except Exception:
        return []
    return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []


def _default_bridge_inbox_lister(project_id: str, **kwargs: Any) -> list[dict[str, Any]]:
    module = _import_sibling("bridge")
    fn = getattr(module, "list_inbox", None) if module is not None else None
    if not callable(fn) or not str(project_id or "").strip():
        return []
    params: dict[str, Any] = {"status": "all", "limit": BRIDGE_INBOX_LIMIT}
    params.update(kwargs)
    try:
        out = fn(str(project_id).strip(), **params)
    except Exception:
        return []
    return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []


def _default_sessions_lister(srv: Any = None) -> list[dict[str, Any]]:
    if srv is None:
        return []
    fn = getattr(srv, "_list_sessions", None)
    if not callable(fn):
        return []
    try:
        out = fn()
    except Exception:
        return []
    return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []


def _default_archived_ids_getter(srv: Any = None) -> set[str]:
    if srv is None:
        return set()
    reader = getattr(srv, "_read_wolfeden_config", None)
    if not callable(reader):
        return set()
    try:
        cfg = reader() or {}
    except Exception:
        return set()
    raw = cfg.get("archived_ids") if isinstance(cfg, dict) else None
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(item).strip() for item in raw if str(item or "").strip()}


def _default_beads_lister(cwd: str) -> list[dict[str, Any]]:
    """Open/all Beads for ``cwd`` via ``beads_store``; ``[]`` when unavailable."""
    target = str(cwd or "").strip()
    if not target:
        return []
    module = _beads_store_module()
    if module is None:
        return []
    try:
        if not bool(module.has_beads_dir(target)):
            return []
        out = module.list_beads(target)
    except Exception:
        return []
    if isinstance(out, dict) and out.get("ok"):
        beads = out.get("beads")
        if isinstance(beads, list):
            return [item for item in beads if isinstance(item, dict)]
    return []


def _default_bead_creator(cwd: str, title: str, **kwargs: Any) -> dict[str, Any]:
    module = _beads_store_module()
    if module is None:
        return {"ok": False, "error": "beads_store unavailable"}
    try:
        out = module.create_bead(cwd, title, **kwargs)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return out if isinstance(out, dict) else {"ok": False, "error": "unexpected beads_store result"}


def _default_scheduler(srv: Any = None) -> Any:
    if srv is None:
        return None
    fn = getattr(srv, "_get_cron_scheduler", None)
    if not callable(fn):
        return None
    try:
        return fn()
    except Exception:
        return None


def _publish_sse(srv: Any, event_name: str, payload: dict[str, Any]) -> bool:
    if srv is None:
        return False
    try:
        hub = getattr(srv, "_SIDEBAR_SSE_HUB", None)
        publish = getattr(hub, "publish", None)
        if not callable(publish):
            return False
        publish(event_name, payload)
        return True
    except Exception:
        return False


def _resolve_live_shift_leaf_id(session_id: str, sessions_by_id: dict[str, dict[str, Any]], srv: Any) -> str:
    """Live leaf thread id for ``session_id``; falls back to the id itself."""
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    module = _thread_rotation_module()
    if module is None:
        return sid
    resolver = getattr(module, "resolve_live_shift_leaf", None)
    if not callable(resolver):
        resolver = getattr(module, "resolve_live_shift_target", None)
    if not callable(resolver):
        return sid
    try:
        if sessions_by_id:
            res = resolver(sid, lookup_fn=lambda raw: sessions_by_id.get(str(raw or "").strip()))
        elif srv is not None:
            res = resolver(sid, srv=srv)
        else:
            return sid
        if isinstance(res, dict):
            target_id = str(res.get("target_id") or "").strip()
            return target_id or sid
        return sid
    except Exception:
        return sid


def _extract_created_bead_id(result: Any) -> str:
    """Pull the new Bead id out of a ``beads_store.create_bead`` result."""
    if not isinstance(result, dict) or not result.get("ok"):
        return ""
    for key in ("bead_id", "id"):
        text = str(result.get(key) or "").strip()
        if text:
            return text
    for container_key in ("bead", "data", "result"):
        inner = result.get(container_key)
        if isinstance(inner, dict):
            for key in ("id", "bead_id"):
                text = str(inner.get(key) or "").strip()
                if text:
                    return text
        if isinstance(inner, list):
            for item in inner:
                if isinstance(item, dict):
                    text = str(item.get("id") or item.get("bead_id") or "").strip()
                    if text:
                        return text
    return ""


def _is_pulse_notice_subject(subject: str, *, bridge_kind: str = "") -> bool:
    """Delegate to ``task_ledger.is_pulse_notice_subject`` (single source of truth)."""
    module = _task_ledger_module()
    fn = getattr(module, "is_pulse_notice_subject", None) if module is not None else None
    if callable(fn):
        return bool(fn(subject, bridge_kind=bridge_kind))
    text = _collapse_ws(subject).lower()
    return bool(text and "graceful server restart requested" in text)


def _is_operational_noise_subject(text: str, *, bridge_kind: str = "") -> bool:
    """True for routine operational telemetry subjects (wp-4y0.38 churn guard).

    ``OPERATIONAL_NOISE_CONTAINS`` tokens are unambiguous system telemetry and
    suppress every kind. The ``pulse `` prefix covers transient window notices
    only: a ``bug_report``/``question`` memo about Pulse is a human filing real
    work and stays preserved (the task_ledger M1 invariant), and so does any
    pulse-prefixed subject whose remainder is a work topic rather than a status
    shape ("Pulse lock_drain hygiene: …"). Canonical clock/FYI notice shapes are
    delegated to ``task_ledger.is_pulse_notice_subject`` (single source of
    truth); anything else must match ``_PULSE_TRANSIENT_SHAPE_RE``.
    """
    norm = _collapse_ws(text).lower()
    if not norm:
        return False
    if any(token in norm for token in OPERATIONAL_NOISE_CONTAINS):
        return True
    kind = str(bridge_kind or "").strip().lower()
    if kind in _PRESERVED_WORK_KINDS:
        return False
    if not any(norm.startswith(prefix) for prefix in OPERATIONAL_NOISE_PREFIXES):
        return False
    module = _task_ledger_module()
    fn = getattr(module, "is_pulse_notice_subject", None) if module is not None else None
    if callable(fn):
        try:
            if bool(fn(text, bridge_kind=kind)):
                return True
        except Exception:
            pass  # fail-open to the local shape check below
    return bool(_PULSE_TRANSIENT_SHAPE_RE.match(norm))


def _is_noise_subject(subject: str, *, bridge_kind: str = "") -> bool:
    """Noise check: the wp-4y0.38 operational layer, then ``task_ledger``.

    Delegates to ``task_ledger.is_noise_bridge_subject`` (single source of
    truth) but layers the operational-telemetry churn guard on top, so it can
    only ever add suppression for routine notices, never remove it.
    """
    text = _collapse_ws(subject).lower()
    if not text:
        return True
    if _is_operational_noise_subject(text, bridge_kind=bridge_kind):
        return True
    module = _task_ledger_module()
    fn = getattr(module, "is_noise_bridge_subject", None) if module is not None else None
    if callable(fn):
        return bool(fn(subject, bridge_kind=bridge_kind))
    if any(text.startswith(prefix) for prefix in IGNORE_SUBJ_PREFIXES):
        return True
    return any(token in text for token in IGNORE_SUBJ_CONTAINS)


def _is_excluded_bridge_message(kind: str, subject: str, body: str = "") -> bool:
    """True when a Bridge memo must never become a drop or an auto-filed Bead.

    Runs the wp-4y0.38 noise check (with the operational-telemetry churn
    guard) first, then delegates to ``task_ledger.is_excluded_bridge_message``
    (single source of truth) for everything it does not already exclude.
    """
    norm_kind = str(kind or "").strip().lower()
    if _is_noise_subject(subject, bridge_kind=norm_kind):
        return True
    module = _task_ledger_module()
    fn = getattr(module, "is_excluded_bridge_message", None) if module is not None else None
    if callable(fn):
        return bool(fn(kind, subject, body))
    return norm_kind not in WORK_KINDS


def _should_skip_commitment_for_bridge_or_pulse(
    cmt: dict[str, Any],
    *,
    cmt_kind: str,
    title: str,
    summary_text: str,
    aggregated: dict[str, dict[str, Any]],
) -> bool:
    """True when a non-card commitment represents a dismissed/excluded Bridge or Pulse notice."""
    bridge_id = str(cmt.get("bridge_id") or "").strip()
    cmt_meta = cmt.get("meta") if isinstance(cmt.get("meta"), dict) else {}
    cmt_bridge_kind = str(cmt_meta.get("bridge_kind") or "").strip().lower()

    if bridge_id:
        brg_bucket = aggregated.get(bridge_id)
        if brg_bucket is not None:
            brg_rec = brg_bucket.get("record") if isinstance(brg_bucket.get("record"), dict) else {}
            brg_statuses = brg_bucket.get("statuses") or set()
            brg_status = str(brg_rec.get("status") or "").strip().lower()
            if brg_status == "dismissed" or "dismissed" in brg_statuses:
                return True
            brg_kind = str(brg_rec.get("kind") or "").strip().lower() or cmt_bridge_kind
            brg_subj = str(brg_rec.get("subject") or title).strip()
            brg_body = str(brg_rec.get("body") or summary_text).strip()
            return _is_excluded_bridge_message(brg_kind, brg_subj, brg_body)
        if cmt_bridge_kind:
            return _is_excluded_bridge_message(cmt_bridge_kind, title, summary_text)
        return _is_noise_subject(title)

    if cmt_kind in ("bridge_memo", "bridge_dispatch"):
        if cmt_bridge_kind:
            return _is_excluded_bridge_message(cmt_bridge_kind, title, summary_text)
        return _is_noise_subject(title)

    # wp-4y0.38: a plain obligation titled with routine operational telemetry
    # (Pulse window, Ready Queue wake, standstill, stack proposal) is not work.
    if _is_operational_noise_subject(_collapse_ws(title), bridge_kind=cmt_kind):
        return True
    return _is_pulse_notice_subject(title)


def _mint_drop_id(rows: list[dict[str, Any]], now_dt: datetime.datetime) -> str:
    """Day-0 shaped ``drop-<YYYYMMDD>-<NN>`` id, continuing the day's sequence."""
    day = now_dt.strftime("%Y%m%d")
    prefix = f"drop-{day}-"
    highest = 0
    for row in rows:
        text = str(row.get("id") or "")
        if not text.startswith(prefix):
            continue
        tail = text[len(prefix):]
        if tail.isdigit():
            highest = max(highest, int(tail))
    return f"{prefix}{highest + 1:02d}"


def _new_drop_row(
    rows: list[dict[str, Any]],
    *,
    now_dt: datetime.datetime,
    dedup_key: str,
    drop_cause: str,
    summary: str = "",
    project_id: str = "",
    project_slug: str = "",
    source_thread_id: str = "",
    source_shift: Any = None,
    origin_at: Any = None,
    bridge_id: str = "",
    bridge_priority: str = "",
    commitment_id: str = "",
    is_card: bool = False,
    card_kind: str = "",
    card_key: str = "",
) -> dict[str, Any]:
    """Build a fresh drops-ledger row in the Day-0 schema."""
    now_iso = iso_z(now_dt)
    origin_iso = iso_z(origin_at) if _coerce_dt(origin_at) is not None else now_iso
    row: dict[str, Any] = {
        "id": _mint_drop_id(rows, now_dt),
        "dedup_key": dedup_key,
        "detected_at": now_iso,
        "origin_at": origin_iso,
        "recovered_at": None,
        "project_slug": project_slug,
        "project_id": project_id,
        "source_thread_id": source_thread_id,
        "source_shift": source_shift,
        "drop_cause": drop_cause,
        "summary": _collapse_ws(summary)[:400],
        "status": DROP_STATUS_OPEN,
        "recovery_mode": None,
        "recovered_bead_id": None,
        "bridge_id": bridge_id,
        "latency_min": None,
        "fingerprint": _fingerprint(dedup_key),
    }
    if bridge_priority:
        row["bridge_priority"] = bridge_priority
    if commitment_id:
        row["commitment_id"] = commitment_id
    if is_card:
        row["is_card"] = True
        row["card_kind"] = card_kind
        row["card_key"] = card_key
    return row


def _mark_recovered(
    row: dict[str, Any],
    *,
    now_dt: datetime.datetime,
    bead_id: str,
    mode: str = RECOVERY_MODE_MANUAL,
    via: str = "",
) -> dict[str, Any]:
    """Move a drop row to ``recovered`` and describe how, for the audit lists."""
    origin_epoch = _parse_epoch(row.get("origin_at"))
    now_epoch = now_dt.timestamp()
    latency = round(max(0.0, now_epoch - origin_epoch) / 60.0, 1) if origin_epoch is not None else None
    row["status"] = DROP_STATUS_RECOVERED
    row["recovered_at"] = iso_z(now_dt)
    row["recovered_bead_id"] = bead_id
    row["recovery_mode"] = mode
    if latency is not None:
        row["latency_min"] = latency
    fingerprint = str(row.get("fingerprint") or "").strip() or _fingerprint(str(row.get("dedup_key") or ""))
    row["fingerprint"] = fingerprint
    return {
        "dedup_key": str(row.get("dedup_key") or ""),
        "id": str(row.get("id") or ""),
        "bead_id": bead_id,
        "recovery_mode": mode,
        "recovered_at": row["recovered_at"],
        "latency_min": latency,
        "bridge_id": str(row.get("bridge_id") or ""),
        "commitment_id": str(row.get("commitment_id") or ""),
        "via": via,
    }


def _close_drop_row(
    row: dict[str, Any],
    *,
    now_dt: datetime.datetime,
    status: str,
    reason: str = "",
    bead_id: str = "",
    via: str = "",
) -> dict[str, Any]:
    """Move a drop row to a terminal ``dismissed``/``resolved`` state (wp-4y0.25).

    Unlike :func:`_mark_recovered` no Bead is required: the obligation was
    deliberately closed (TTL, archived thread, ledger state, or a human/Den Lead
    decision). The audit dict mirrors ``_mark_recovered``'s shape.
    """
    status_s = str(status or "").strip().lower()
    if status_s not in CLOSED_DROP_STATUSES:
        status_s = DROP_STATUS_DISMISSED
    row["status"] = status_s
    row["resolved_at"] = iso_z(now_dt)
    row["resolution_reason"] = _collapse_ws(reason)[:240]
    row["resolution_via"] = str(via or "").strip()
    bead_text = str(bead_id or "").strip()
    if bead_text:
        row["recovered_bead_id"] = bead_text
    origin_epoch = _parse_epoch(row.get("origin_at"))
    if origin_epoch is not None:
        row["latency_min"] = round(max(0.0, now_dt.timestamp() - origin_epoch) / 60.0, 1)
    return {
        "dedup_key": str(row.get("dedup_key") or ""),
        "id": str(row.get("id") or ""),
        "status": status_s,
        "resolution_reason": row["resolution_reason"],
        "resolution_via": row["resolution_via"],
        "resolved_at": row["resolved_at"],
        "bead_id": str(row.get("recovered_bead_id") or ""),
        "bridge_id": str(row.get("bridge_id") or ""),
        "commitment_id": str(row.get("commitment_id") or ""),
        "via": via,
    }


# ---------------------------------------------------------------------------
# Core service
# ---------------------------------------------------------------------------


class TaskRecoveryService:
    """Detect, resurface and auto-bead dropped work. Zero LLM tokens, always."""

    def __init__(
        self,
        *,
        srv: Any = None,
        intake_path: Any = None,
        drops_ledger_path: Any = None,
        drops_summary_path: Any = None,
        config_path: Any = None,
        task_ledger_path: Any = None,
        projects_lister: Callable[[], list[dict[str, Any]]] | None = None,
        bridge_log_lister: Callable[..., list[dict[str, Any]]] | None = None,
        bridge_inbox_lister: Callable[..., list[dict[str, Any]]] | None = None,
        sessions_lister: Callable[[], list[dict[str, Any]]] | None = None,
        archived_ids_getter: Callable[[], set[str]] | None = None,
        beads_lister: Callable[[str], list[dict[str, Any]]] | None = None,
        bead_creator: Callable[..., dict[str, Any]] | None = None,
        nudge_fn: Callable[[dict[str, Any]], Any] | None = None,
        now_fn: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._srv = srv
        self._intake_path = intake_path
        self._drops_ledger_path = drops_ledger_path
        self._drops_summary_path = drops_summary_path
        self._config_path = config_path
        self._task_ledger_path = task_ledger_path
        self._projects_lister = projects_lister
        self._bridge_log_lister = bridge_log_lister
        self._bridge_inbox_lister = bridge_inbox_lister
        self._sessions_lister = sessions_lister
        self._archived_ids_getter = archived_ids_getter
        self._beads_lister = beads_lister
        self._bead_creator = bead_creator
        self._nudge_fn = nudge_fn
        self._now_fn = now_fn if callable(now_fn) else _utc_now
        self._scan_lock = threading.RLock()
        self._last_run: dict[str, Any] | None = None
        self._last_orphaned_cards: list[dict[str, Any]] = []
        self._last_stalled_p0_beads: list[dict[str, Any]] = []
        self._last_stalled_p0_nudges: dict[str, str] = {}

    # -- paths ---------------------------------------------------------------

    @property
    def srv(self) -> Any:
        return self._srv

    @property
    def intake_path(self) -> pathlib.Path:
        return resolve_intake_path(self._intake_path)

    @property
    def drops_ledger_path(self) -> pathlib.Path:
        return resolve_drops_ledger_path(self._drops_ledger_path)

    @property
    def drops_summary_path(self) -> pathlib.Path:
        return resolve_drops_summary_path(self._drops_summary_path)

    @property
    def config_path(self) -> pathlib.Path:
        return resolve_recovery_config_path(self._config_path)

    @property
    def last_run(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._last_run) if isinstance(self._last_run, dict) else self._last_run

    def _now(self) -> datetime.datetime:
        try:
            moment = self._now_fn()
        except Exception:
            moment = None
        return _coerce_dt(moment) or _utc_now()

    # -- adapters ------------------------------------------------------------

    def _list_projects(self) -> list[dict[str, Any]]:
        if self._projects_lister is not None:
            try:
                out = self._projects_lister()
            except Exception:
                return []
            return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []
        return _default_projects_lister(self._srv)

    def _bridge_log_entries(self, *, limit: int = BRIDGE_LOG_LIMIT) -> list[dict[str, Any]]:
        fn = self._bridge_log_lister
        if fn is None:
            return _default_bridge_log_lister(limit=limit)
        try:
            out = fn(limit=limit)
        except TypeError:
            try:
                out = fn(limit)
            except Exception:
                return []
        except Exception:
            return []
        return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []

    def _bridge_inbox_entries(self, project_id: str) -> list[dict[str, Any]]:
        fn = self._bridge_inbox_lister
        pid = str(project_id or "").strip()
        if not pid:
            return []
        if fn is None:
            return _default_bridge_inbox_lister(pid)
        try:
            out = fn(pid, status="all", limit=BRIDGE_INBOX_LIMIT)
        except TypeError:
            try:
                out = fn(pid)
            except Exception:
                return []
        except Exception:
            return []
        return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []

    def _list_sessions(self) -> list[dict[str, Any]]:
        if self._sessions_lister is not None:
            try:
                out = self._sessions_lister()
            except Exception:
                return []
            return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []
        return _default_sessions_lister(self._srv)

    def _archived_ids(self) -> set[str]:
        if self._archived_ids_getter is not None:
            try:
                out = self._archived_ids_getter()
            except Exception:
                return set()
            if isinstance(out, (set, frozenset, list, tuple)):
                return {str(item).strip() for item in out if str(item or "").strip()}
            return set()
        return _default_archived_ids_getter(self._srv)

    def _list_beads(self, cwd: str) -> list[dict[str, Any]]:
        target = str(cwd or "").strip()
        if not target:
            return []
        if self._beads_lister is not None:
            try:
                out = self._beads_lister(target)
            except Exception:
                return []
            return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []
        return _default_beads_lister(target)

    def _create_bead(self, cwd: str, title: str, **kwargs: Any) -> dict[str, Any]:
        if self._bead_creator is not None:
            try:
                out = self._bead_creator(cwd, title, **kwargs)
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            return out if isinstance(out, dict) else {"ok": False, "error": "unexpected bead result"}
        return _default_bead_creator(cwd, title, **kwargs)

    def _can_create_bead(self, cwd: str) -> bool:
        if self._bead_creator is not None:
            return True
        target = str(cwd or "").strip()
        if not target:
            return False
        module = _beads_store_module()
        if module is None:
            return False
        try:
            return bool(module.has_beads_dir(target))
        except Exception:
            return False

    def _list_commitments(
        self,
        *,
        project_id: str = "",
        thread_id: str = "",
        status: str = "open",
        limit: Any = COMMITMENT_LIMIT,
    ) -> list[dict[str, Any]]:
        module = _task_ledger_module()
        fn = getattr(module, "list_commitments", None) if module is not None else None
        if not callable(fn):
            return []
        params: dict[str, Any] = {"status": str(status or "open"), "limit": limit}
        if project_id:
            params["project_id"] = project_id
        if thread_id:
            params["thread_id"] = thread_id
        if self._task_ledger_path is not None:
            params["path"] = self._task_ledger_path
        try:
            out = fn(**params)
        except Exception:
            return []
        return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []

    def _extract_bead_ids(self, *chunks: Any) -> list[str]:
        module = _task_ledger_module()
        fn = getattr(module, "extract_bead_ids", None)
        if not callable(fn):
            return []
        try:
            out = fn(list(chunks))
        except Exception:
            return []
        return [str(item).strip() for item in out if str(item or "").strip()] if isinstance(out, list) else []

    def _reconcile_bridge_reply(self, bridge_id: str, *, reply_text: str, status: str,
                                bead_ids: list[str], project_id: str) -> None:
        module = _task_ledger_module()
        fn = getattr(module, "reconcile_bridge_reply", None)
        if not callable(fn):
            return
        params: dict[str, Any] = {
            "reply_text": reply_text,
            "status": status,
            "bead_ids": bead_ids,
            "project_id": project_id,
        }
        if self._task_ledger_path is not None:
            params["path"] = self._task_ledger_path
        try:
            fn(bridge_id, **params)
        except Exception:
            pass

    def _link_commitment(self, commitment_id: str, *, bead_id: str, is_card: bool) -> bool:
        module = _task_ledger_module()
        fn = getattr(module, "update_commitment", None)
        cid = str(commitment_id or "").strip()
        if not callable(fn) or not cid:
            return False
        params: dict[str, Any] = {"bead_id": bead_id}
        if not is_card:
            # A card stays open until the human answers it; a plain obligation is
            # discharged by the Bead that now tracks it.
            params["status"] = "resolved"
            params["resolution"] = f"Auto-recovered as {bead_id}"[:240]
        if self._task_ledger_path is not None:
            params["path"] = self._task_ledger_path
        try:
            fn(cid, **params)
            return True
        except Exception:
            return False

    # -- config --------------------------------------------------------------

    def get_config(self) -> dict[str, Any]:
        return load_config(self._config_path)

    def update_config(self, updates: dict[str, Any], *, scheduler: Any = None) -> dict[str, Any]:
        """Validate, persist and schedule-sync a config patch."""
        current = self.get_config()
        validated = validate_config_updates(updates, current)
        merged = normalize_config({**current, **validated})
        save_config(merged, self._config_path)
        sync_task_recovery_schedule(
            scheduler if scheduler is not None else _default_scheduler(self._srv), merged
        )
        return merged

    # -- manual drop closure (wp-4y0.25: den Audit Drawer) --------------------

    @staticmethod
    def _find_drop_row(rows: list[dict[str, Any]], drop_id: str) -> dict[str, Any] | None:
        """Locate a drop row by its ``id`` or by ``dedup_key``."""
        target = str(drop_id or "").strip()
        if not target:
            return None
        for row in rows:
            if str(row.get("id") or "").strip() == target:
                return row
        for row in rows:
            if str(row.get("dedup_key") or "").strip() == target:
                return row
        return None

    @staticmethod
    def _row_matches_actor_project(row: dict[str, Any], actor_project_id: str) -> bool:
        """Fence check: a project agent may only close rows of its own project.

        Den rows never match a fenced actor: the #den queue belongs to Den Lead
        and Human, not to a project Alpha.
        """
        actor = str(actor_project_id or "").strip().lower()
        if not actor:
            return True
        if _row_is_den(row):
            return False
        pid = str(row.get("project_id") or "").strip().lower()
        slug = str(row.get("project_slug") or "").strip().lower()
        return pid == actor or slug == actor

    @staticmethod
    def _kpi_snapshot(summary: dict[str, Any]) -> dict[str, Any]:
        """Compact KPI block for closure responses (no row lists)."""
        snapshot: dict[str, Any] = {}
        for key in (
            "dropped_total",
            "recovered_total",
            "unrecovered",
            "dismissed_count",
            "resolved_count",
            "closed_count",
            "recovery_rate_pct",
            "project_recovery_rate_pct",
            "den_pending_cards_count",
        ):
            snapshot[key] = summary.get(key)
        snapshot["open_drops"] = len(summary.get("open_drops") or [])
        return snapshot

    def _persist_drop_closures(
        self, rows: list[dict[str, Any]], closed_keys: set[str]
    ) -> dict[str, Any]:
        """Rewrite the drops ledger + summary atomically after closure actions."""
        intake_count = 0
        try:
            intake_count = len(load_intake(self._intake_path))
        except Exception:
            intake_count = 0
        prior = list(self._last_orphaned_cards)
        if not prior:
            cached = load_summary(self._drops_summary_path)
            cards = cached.get("orphaned_cards")
            if isinstance(cards, list):
                prior = [item for item in cards if isinstance(item, dict)]
        kept_cards = [
            card for card in prior
            if str(card.get("dedup_key") or "").strip() not in closed_keys
        ]
        summary = compute_summary(
            rows,
            now=self._now(),
            orphaned_cards=kept_cards,
            intake_count=intake_count,
        )
        with _RECOVERY_LOCK:
            save_drops_ledger(rows, self._drops_ledger_path)
            save_summary(summary, self._drops_summary_path)
            self._last_orphaned_cards = [copy.deepcopy(card) for card in kept_cards]
        return summary

    def _apply_drop_action(
        self,
        drop_id: Any,
        *,
        action: str,
        reason: str = "",
        bead_id: str = "",
        actor_project_id: str | None = None,
    ) -> dict[str, Any]:
        """Close one drop row as dismissed/resolved; idempotent and atomic."""
        action_s = str(action or "").strip().lower()
        if action_s == "dismiss":
            action_s = DROP_STATUS_DISMISSED
        elif action_s == "resolve":
            action_s = DROP_STATUS_RESOLVED
        if action_s not in CLOSED_DROP_STATUSES:
            raise ValueError("action must be dismiss or resolve")
        target = str(drop_id or "").strip()
        if not target:
            raise ValueError("drop_id is required")
        actor = str(actor_project_id or "").strip()
        reason_text = _collapse_ws(reason)[:240]
        bead_text = str(bead_id or "").strip()
        rows = load_drops_ledger(self._drops_ledger_path)
        row = self._find_drop_row(rows, target)
        if row is None:
            return {
                "ok": False,
                "code": "not_found",
                "error": "unknown drop " + target,
                "drop_id": target,
            }
        row_label = str(row.get("id") or target)
        row_project = (
            str(row.get("project_id") or "").strip()
            or str(row.get("project_slug") or "").strip()
        )
        if actor and not self._row_matches_actor_project(row, actor):
            return {
                "ok": False,
                "code": "cross_project_denied",
                "error": "drop {} belongs to project {}, not {}".format(
                    row_label, row_project or "(unknown)", actor
                ),
                "drop_id": row_label,
                "project_id": row_project,
            }
        status = _row_status(row)
        if status == DROP_STATUS_RECOVERED:
            return {
                "ok": False,
                "code": "already_recovered",
                "error": "drop {} is already recovered".format(row_label),
                "drop_id": row_label,
            }
        via = "manual_" + action_s
        if status in CLOSED_DROP_STATUSES:
            # Idempotent: the row is already closed by this or an earlier action.
            return {
                "ok": True,
                "action": action_s,
                "drop": copy.deepcopy(row),
                "count": 0,
                "already_closed": True,
            }
        if not reason_text and bead_text:
            reason_text = "Resolved as {}".format(bead_text)[:240]
        now_dt = self._now()
        if action_s == DROP_STATUS_RESOLVED and bead_text:
            audit = _mark_recovered(row, now_dt=now_dt, bead_id=bead_text, via=via)
        else:
            audit = _close_drop_row(
                row, now_dt=now_dt, status=action_s, reason=reason_text, via=via
            )
        closed_keys = {str(row.get("dedup_key") or "").strip()}
        closed_keys.discard("")
        summary = self._persist_drop_closures(rows, closed_keys)
        return {
            "ok": True,
            "action": action_s,
            "drop": copy.deepcopy(row),
            "count": 1,
            "audit": audit,
            "kpi": self._kpi_snapshot(summary),
        }

    def dismiss_drop(
        self, drop_id: str, *, reason: str = "", actor_project_id: str | None = None
    ) -> dict[str, Any]:
        """Close one drop row as dismissed (den Audit Drawer). Idempotent."""
        with self._scan_lock:
            return self._apply_drop_action(
                drop_id,
                action=DROP_STATUS_DISMISSED,
                reason=reason,
                actor_project_id=actor_project_id,
            )

    def resolve_drop(
        self,
        drop_id: str,
        *,
        reason: str = "",
        bead_id: str = "",
        actor_project_id: str | None = None,
    ) -> dict[str, Any]:
        """Close one drop row as resolved, citing the Bead that owns it if given."""
        with self._scan_lock:
            return self._apply_drop_action(
                drop_id,
                action=DROP_STATUS_RESOLVED,
                reason=reason,
                bead_id=bead_id,
                actor_project_id=actor_project_id,
            )

    def dismiss_drops(
        self,
        drop_ids: Any = None,
        *,
        project_id: str | None = None,
        scope: str | None = None,
        only_open: bool = True,
        reason: str = "",
        action: str = "dismiss",
        actor_project_id: str | None = None,
    ) -> dict[str, Any]:
        """Bulk-close drops: an explicit list of ids, or every row in a scope.

        Serialized under ``self._scan_lock`` so manual closures never race with
        a concurrent ``run_scan()`` ledger rewrite (wp-4y0.25 review SF-1).
        """
        with self._scan_lock:
            return self._dismiss_drops_unlocked(
                drop_ids=drop_ids,
                project_id=project_id,
                scope=scope,
                only_open=only_open,
                reason=reason,
                action=action,
                actor_project_id=actor_project_id,
            )

    def _dismiss_drops_unlocked(
        self,
        drop_ids: Any = None,
        *,
        project_id: str | None = None,
        scope: str | None = None,
        only_open: bool = True,
        reason: str = "",
        action: str = "dismiss",
        actor_project_id: str | None = None,
    ) -> dict[str, Any]:
        """Unlocked body of :meth:`dismiss_drops` (caller holds ``self._scan_lock``)."""
        action_s = str(action or "").strip().lower()
        if action_s == "dismiss":
            action_s = DROP_STATUS_DISMISSED
        elif action_s == "resolve":
            action_s = DROP_STATUS_RESOLVED
        if action_s not in CLOSED_DROP_STATUSES:
            raise ValueError("action must be dismiss or resolve")
        ids: list[str] = []
        if drop_ids is not None:
            if not isinstance(drop_ids, (list, tuple)):
                raise ValueError("drop_ids must be a list")
            for item in drop_ids:
                text = str(item or "").strip()
                if text:
                    ids.append(text)
        if len(ids) > MAX_BULK_DROP_IDS:
            raise ValueError("drop_ids may not exceed {} entries".format(MAX_BULK_DROP_IDS))
        scope_pid = str(project_id or scope or "").strip()
        if not ids and not scope_pid:
            raise ValueError("drop_ids or project_id is required")
        actor = str(actor_project_id or "").strip()
        reason_text = _collapse_ws(reason)[:240]
        rows = load_drops_ledger(self._drops_ledger_path)
        selected: list[dict[str, Any]] = []
        selected_ids: set[int] = set()
        skipped: list[dict[str, Any]] = []

        def _selectable(row: dict[str, Any]) -> str | None:
            """None when the row is selectable; otherwise the skip reason."""
            if actor and not self._row_matches_actor_project(row, actor):
                return "cross_project_denied"
            status = _row_status(row)
            if status == DROP_STATUS_RECOVERED:
                return "already_recovered"
            if status in CLOSED_DROP_STATUSES:
                return "already_closed"
            if only_open and status != DROP_STATUS_OPEN:
                return status
            return None

        def _consider(row: dict[str, Any], target: str) -> None:
            why = _selectable(row)
            if why is not None:
                skipped.append({
                    "drop_id": str(row.get("id") or target),
                    "dedup_key": str(row.get("dedup_key") or ""),
                    "reason": why,
                })
                return
            if id(row) not in selected_ids:
                selected.append(row)
                selected_ids.add(id(row))

        if ids:
            for target in ids:
                row = self._find_drop_row(rows, target)
                if row is None:
                    skipped.append({"drop_id": target, "dedup_key": "", "reason": "not_found"})
                    continue
                _consider(row, target)
        else:
            scope_lower = scope_pid.lower()
            scope_is_den = scope_pid in DEN_PROJECT_IDS
            for row in rows:
                pid = str(row.get("project_id") or "").strip()
                slug = str(row.get("project_slug") or "").strip().lower()
                if scope_is_den:
                    in_scope = pid in DEN_PROJECT_IDS
                else:
                    in_scope = (
                        pid == scope_pid
                        or pid.lower() == scope_lower
                        or (bool(slug) and slug == scope_lower)
                    )
                if in_scope:
                    _consider(row, str(row.get("id") or ""))
        if not selected:
            return {
                "ok": True,
                "action": action_s,
                "reason": reason_text,
                "count": 0,
                "changed": [],
                "skipped": skipped,
            }
        now_dt = self._now()
        via = "bulk_" + action_s
        for row in selected:
            _close_drop_row(row, now_dt=now_dt, status=action_s, reason=reason_text, via=via)
        closed_keys = {str(row.get("dedup_key") or "").strip() for row in selected}
        closed_keys.discard("")
        summary = self._persist_drop_closures(rows, closed_keys)
        return {
            "ok": True,
            "action": action_s,
            "reason": reason_text,
            "count": len(selected),
            "changed": [copy.deepcopy(row) for row in selected],
            "skipped": skipped,
            "kpi": self._kpi_snapshot(summary),
        }

    # -- scheduler -----------------------------------------------------------

    def _schedule_info(self, sched: Any) -> dict[str, Any] | None:
        if sched is None:
            return None
        getter = getattr(sched, "get_schedule", None)
        if not callable(getter):
            return None
        try:
            rec = getter(TASK_RECOVERY_SCHEDULE_ID)
        except Exception:
            return None
        if not isinstance(rec, dict):
            return None
        return {
            "id": str(rec.get("id") or TASK_RECOVERY_SCHEDULE_ID),
            "name": str(rec.get("name") or TASK_RECOVERY_SCHEDULE_NAME),
            "cron": str(rec.get("cron") or ""),
            "enabled": bool(rec.get("enabled")),
            "next_run_at": rec.get("next_run_at"),
            "last_run_at": rec.get("last_run_at"),
            "last_status": rec.get("last_status"),
        }

    # -- status (read-only) --------------------------------------------------

    def _resolve_project_match_sets(
        self,
        project_id: str | None,
        project_slug: str | None,
    ) -> tuple[set[str], set[str]]:
        want_pid = str(project_id or "").strip()
        want_slug = str(project_slug or "").strip().lower()
        if not want_pid and not want_slug:
            return set(), set()
        match_ids: set[str] = set()
        match_slugs: set[str] = set()
        if want_pid:
            match_ids.add(want_pid)
            match_slugs.add(want_pid.lower())
        if want_slug:
            match_slugs.add(want_slug)
            match_ids.add(want_slug)
        for proj in self._list_projects():
            if not isinstance(proj, dict):
                continue
            pid = str(proj.get("id") or "").strip()
            pslug = str(proj.get("slug") or "").strip().lower()
            pname = str(proj.get("name") or "").strip().lower()
            if (pid and pid in match_ids) or (pslug and pslug in match_slugs) or (pname and pname in match_slugs):
                if pid:
                    match_ids.add(pid)
                    match_slugs.add(pid.lower())
                if pslug:
                    match_slugs.add(pslug)
                    match_ids.add(pslug)
        return match_ids, match_slugs

    @staticmethod
    def _row_in_project_scope(
        row: dict[str, Any],
        match_ids: set[str],
        match_slugs: set[str],
    ) -> bool:
        if not match_ids and not match_slugs:
            return True
        pid = str(row.get("project_id") or "").strip()
        pslug = str(row.get("project_slug") or "").strip().lower()
        return (
            (bool(pid) and (pid in match_ids or pid.lower() in match_slugs))
            or (bool(pslug) and (pslug in match_slugs or pslug in match_ids))
        )

    def get_status(
        self,
        *,
        limit: int = DEFAULT_STATUS_LIMIT,
        scheduler: Any = None,
        project_id: str | None = None,
        project_slug: str | None = None,
    ) -> dict[str, Any]:
        """Read-only dashboard snapshot. Never writes a file or mutates state."""
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = DEFAULT_STATUS_LIMIT
        cap = max(1, min(MAX_STATUS_LIMIT, cap))

        cfg = self.get_config()
        rows = load_drops_ledger(self._drops_ledger_path)
        intake_rows = load_intake(self._intake_path)
        cached = load_summary(self._drops_summary_path)

        orphaned = list(self._last_orphaned_cards)
        if not orphaned:
            cached_cards = cached.get("orphaned_cards")
            if isinstance(cached_cards, list):
                orphaned = [item for item in cached_cards if isinstance(item, dict)]

        stalled_p0 = list(self._last_stalled_p0_beads)
        if not stalled_p0:
            cached_stalled = cached.get("stalled_p0_beads")
            if isinstance(cached_stalled, list):
                stalled_p0 = [item for item in cached_stalled if isinstance(item, dict)]

        match_ids, match_slugs = self._resolve_project_match_sets(project_id, project_slug)
        scoped = bool(match_ids or match_slugs)
        if scoped:
            rows = [r for r in rows if self._row_in_project_scope(r, match_ids, match_slugs)]
            orphaned = [c for c in orphaned if self._row_in_project_scope(c, match_ids, match_slugs)]
            stalled_p0 = [b for b in stalled_p0 if self._row_in_project_scope(b, match_ids, match_slugs)]
            intake_rows = [r for r in intake_rows if self._row_in_project_scope(r, match_ids, match_slugs)]

        intake_count = len(intake_rows)
        if not intake_count and not scoped:
            try:
                intake_count = int(cached.get("intake_count") or 0)
            except (TypeError, ValueError):
                intake_count = 0

        summary = compute_summary(
            rows,
            now=self._now(),
            orphaned_cards=orphaned,
            stalled_p0_beads=stalled_p0,
            intake_count=intake_count,
        )

        ordered = sorted(rows, key=_row_sort_key, reverse=True)
        recent = [copy.deepcopy(row) for row in ordered[:cap]]

        payload: dict[str, Any] = {
            "ok": True,
            "summary": summary,
            "config": cfg,
            "schedule": self._schedule_info(
                scheduler if scheduler is not None else _default_scheduler(self._srv)
            ),
            "recent_drops": recent,
            "open_drops": summary["open_drops"],
            "project_open_drops": summary["project_open_drops"],
            "orphaned_cards": summary["orphaned_cards"],
            "stalled_p0_beads": summary["stalled_p0_beads"],
            "stalled_p0_count": summary["stalled_p0_count"],
            "intake_count": summary["intake_count"],
            "drop_count": len(rows),
            "last_run": self.last_run,
        }
        # Top-level KPI aliases so a dashboard can read them straight off the body.
        for key in (
            "dropped_24h",
            "dropped_total",
            "dropped_tasks_total",
            "recovered_auto",
            "recovered_total",
            "recovered_tasks_total",
            "active_at_risk_count",
            "unrecovered",
            "recovery_rate_pct",
            "zero_drop_streak_hours",
            "last_scan_at",
            # wp-4y0.25 closure + KPI-separation aliases
            "dismissed_count",
            "resolved_count",
            "closed_count",
            "den_open_drops_count",
            "den_pending_cards_count",
            "project_open_drops_count",
            "project_recovery_rate_pct",
        ):
            payload[key] = summary[key]
        return payload

    # -- the scan ------------------------------------------------------------

    def run_scan(
        self,
        *,
        dry_run: bool | None = None,
        trigger: str = "manual",
        project_id: str | None = None,
        thread_id: str | None = None,
        min_age_minutes: float | None = None,
        rotated_to_override: dict[str, str] | None = None,
        shift_override: dict[str, int] | None = None,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """One zero-token recovery sweep. See the module docstring for the stages."""
        with self._scan_lock:
            return self._run_scan(
                dry_run=dry_run,
                trigger=trigger,
                project_id=project_id,
                thread_id=thread_id,
                min_age_minutes=min_age_minutes,
                rotated_to_override=rotated_to_override,
                shift_override=shift_override,
                now=now,
            )

    def _run_scan(
        self,
        *,
        dry_run: bool | None,
        trigger: str,
        project_id: str | None,
        thread_id: str | None,
        min_age_minutes: float | None,
        rotated_to_override: dict[str, str] | None,
        shift_override: dict[str, int] | None,
        now: datetime.datetime | None,
    ) -> dict[str, Any]:
        cfg = self.get_config()
        is_dry = bool(cfg.get("dry_run_default")) if dry_run is None else bool(dry_run)
        now_dt = _coerce_dt(now) or self._now()
        now_iso = iso_z(now_dt)
        now_epoch = now_dt.timestamp()
        scan_id = "scan_" + uuid.uuid4().hex[:12]
        trigger_s = str(trigger or "manual").strip() or "manual"
        want_pid = str(project_id or "").strip()
        want_tid = str(thread_id or "").strip()

        rot_map = _clean_str_map(rotated_to_override)
        shift_map = _clean_int_map(shift_override)

        min_age = self._effective_min_age(cfg, min_age_minutes)
        lookback_hours = float(cfg.get("lookback_hours") or DEFAULT_RECOVERY_CONFIG["lookback_hours"])
        lookback_minutes = max(0.0, lookback_hours * 60.0)
        try:
            card_ttl_hours = float(cfg.get("card_ttl_hours"))
        except (TypeError, ValueError):
            card_ttl_hours = float(DEFAULT_RECOVERY_CONFIG["card_ttl_hours"])
        if not _is_finite(card_ttl_hours) or card_ttl_hours <= 0.0:
            card_ttl_hours = float(DEFAULT_RECOVERY_CONFIG["card_ttl_hours"])
        card_ttl_minutes = card_ttl_hours * 60.0
        # wp-4y0.38 (Retro #2 #5): stale-card churn guard threshold.
        try:
            stale_card_hours = float(cfg.get("stale_decision_card_hours"))
        except (TypeError, ValueError):
            stale_card_hours = float(DEFAULT_RECOVERY_CONFIG["stale_decision_card_hours"])
        if not _is_finite(stale_card_hours) or stale_card_hours <= 0.0:
            stale_card_hours = float(DEFAULT_RECOVERY_CONFIG["stale_decision_card_hours"])
        stale_card_minutes = stale_card_hours * 60.0
        # wp-4y0.54: high-priority Bridge unread SLA & stalled P0 Bead thresholds.
        try:
            high_pri_bridge_sla_min = float(cfg.get("high_priority_bridge_sla_minutes"))
        except (TypeError, ValueError):
            high_pri_bridge_sla_min = float(DEFAULT_RECOVERY_CONFIG["high_priority_bridge_sla_minutes"])
        if not _is_finite(high_pri_bridge_sla_min) or high_pri_bridge_sla_min < 0.0:
            high_pri_bridge_sla_min = float(DEFAULT_RECOVERY_CONFIG["high_priority_bridge_sla_minutes"])
        try:
            p0_stall_min = float(cfg.get("p0_stall_minutes"))
        except (TypeError, ValueError):
            p0_stall_min = float(DEFAULT_RECOVERY_CONFIG["p0_stall_minutes"])
        if not _is_finite(p0_stall_min) or p0_stall_min < 0.0:
            p0_stall_min = float(DEFAULT_RECOVERY_CONFIG["p0_stall_minutes"])

        rows = load_drops_ledger(self._drops_ledger_path)
        intake_rows = load_intake(self._intake_path)
        by_key: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(row.get("dedup_key") or "").strip()
            if key:
                by_key.setdefault(key, row)

        newly_detected: list[dict[str, Any]] = []
        reconciled: list[dict[str, Any]] = []
        auto_filed: list[dict[str, Any]] = []
        would_auto_file: list[dict[str, Any]] = []
        resurfaced_cards: list[dict[str, Any]] = []
        orphaned_cards: list[dict[str, Any]] = []
        stalled_p0_beads: list[dict[str, Any]] = []
        escalations: list[dict[str, Any]] = []
        auto_cleared: list[dict[str, Any]] = []
        auto_cleared_superseded = 0
        auto_cleared_stale = 0
        active_at_risk_extra = 0
        beads_by_cwd: dict[str, list[dict[str, Any]]] = {}

        projects = self._list_projects()
        proj_by_id: dict[str, dict[str, Any]] = {}
        proj_by_slug: dict[str, dict[str, Any]] = {}
        for proj in projects:
            pid = str(proj.get("id") or "").strip()
            if pid and pid not in DEN_PROJECT_IDS:
                proj_by_id.setdefault(pid, proj)
            for slug_key in (str(proj.get("slug") or "").strip(), str(proj.get("name") or "").strip()):
                if slug_key:
                    proj_by_slug.setdefault(slug_key.lower(), proj)

        sessions = self._list_sessions()
        sessions_by_id = {
            str(sess.get("id") or "").strip(): sess
            for sess in sessions
            if str(sess.get("id") or "").strip()
        }

        # -- stage 1: Bridge memos, dispatches and handoffs -------------------
        # include_den (wp-4y0.25 RC3): the aggregated den Bridge state feeds the
        # Stage-2 reconciliation below; stage 1 still skips den buckets itself.
        aggregated = self._aggregate_bridge(want_pid, include_den=True)
        for bridge_id, bucket in aggregated.items():
            rec = bucket["record"]
            pid = str(rec.get("to_project_id") or bucket["project_id"] or "").strip()
            if pid in DEN_PROJECT_IDS:
                continue
            if want_pid and pid != want_pid:
                continue
            kind = str(rec.get("kind") or "").strip().lower()
            statuses = bucket.get("statuses") or set()
            status = str(rec.get("status") or "").strip().lower()
            dedup_key = f"bridge:{bridge_id}"
            if status == "dismissed" or "dismissed" in statuses:
                existing_dismissed = by_key.get(dedup_key)
                if (
                    existing_dismissed is not None
                    and _row_status(existing_dismissed) in ACTIVE_DROP_STATUSES
                    and str(existing_dismissed.get("drop_cause") or "").strip().lower() == CAUSE_BRIDGE_UNREAD_STALE
                ):
                    reconciled.append(
                        _close_drop_row(
                            existing_dismissed,
                            now_dt=now_dt,
                            status=DROP_STATUS_DISMISSED,
                            reason="Bridge memo dismissed",
                            via="bridge_dismissed",
                        )
                    )
                continue
            subject = str(rec.get("subject") or "").strip()
            body_text = str(rec.get("body") or "").strip()
            is_unread = (status == "unread") and not (statuses & _BRIDGE_RESOLVED_STATUSES)
            is_high_pri_bridge = _is_high_priority_bridge_memo(rec)
            # wp-4y0.54: never drop an unread high-priority/CEO/Gate0 memo just
            # because kind == "fyi"; still suppress operational Pulse/restart noise.
            if _is_excluded_bridge_message(kind, subject, body_text):
                if not (is_unread and is_high_pri_bridge and not _is_noise_subject(subject, bridge_kind=kind)):
                    continue

            origin_dt = (
                _coerce_dt(bucket.get("first_ts"))
                or _coerce_dt(rec.get("created_at"))
                or _coerce_dt(rec.get("ts"))
                or now_dt
            )
            age_min = max(0.0, (now_epoch - origin_dt.timestamp()) / 60.0)
            if age_min > lookback_minutes:
                continue

            project = proj_by_id.get(pid) or {}
            project_slug = str(project.get("slug") or pid)
            to_thread = str(rec.get("to_thread_id") or "").strip()
            from_thread = str(rec.get("from_thread_id") or "").strip()
            source_thread = to_thread or from_thread
            sess_brg = sessions_by_id.get(source_thread) or {}
            sess_brg_meta = sess_brg.get("meta") if isinstance(sess_brg.get("meta"), dict) else {}
            bridge_priority = str(rec.get("priority") or "").strip().lower()

            reply_bead_ids = self._extract_bridge_reply_bead_ids(bucket["reply_texts"])
            origin_bead_ids = self._extract_bridge_origin_bead_ids(rec)
            if reply_bead_ids:
                matched = self._match_rows_by_bridge(rows, dedup_key, bridge_id)
                for row in matched:
                    reconciled.append(
                        _mark_recovered(row, now_dt=now_dt, bead_id=reply_bead_ids[0], via="bridge")
                    )
                if not is_dry:
                    self._reconcile_bridge_reply(
                        bridge_id,
                        reply_text=" ".join(bucket["reply_texts"])[:240],
                        status=status,
                        bead_ids=reply_bead_ids,
                        project_id=pid,
                    )
                record_intake(
                    rows=intake_rows,
                    dedup_key=dedup_key,
                    summary=subject,
                    project_id=pid,
                    project_slug=project_slug,
                    source_thread_id=source_thread,
                    bridge_id=bridge_id,
                    drop_cause=CAUSE_BRIDGE_UNFILED,
                    status=INTAKE_STATUS_BEADED,
                )
                continue

            # wp-4y0.54: If a previously flagged stale unread memo has now been
            # acknowledged or replied to (even without a Bead ID), clear the
            # unread SLA drop row.
            if not is_unread:
                existing_read = by_key.get(dedup_key)
                if (
                    existing_read is not None
                    and _row_status(existing_read) in ACTIVE_DROP_STATUSES
                    and str(existing_read.get("drop_cause") or "").strip().lower() == CAUSE_BRIDGE_UNREAD_STALE
                ):
                    reconciled.append(
                        _close_drop_row(
                            existing_read,
                            now_dt=now_dt,
                            status=DROP_STATUS_RESOLVED,
                            reason=f"Bridge memo {status or 'read'}",
                            via="bridge_read",
                        )
                    )

            # wp-4y0.54: High-priority / CEO / Gate0 unread Bridge memo SLA check.
            # Do NOT let cross-project origin_bead_ids from the sender suppress
            # drop detection while the memo sits unread on a sleeping Lead Alpha.
            is_stale_unread_high_pri = False
            lead_target_tid = to_thread or str(project.get("lead_thread_id") or "").strip()
            if is_unread and is_high_pri_bridge and age_min >= high_pri_bridge_sla_min:
                lead_sessions = _target_lead_alpha_sessions(
                    project, to_thread, sessions, sessions_by_id, self._srv
                )
                if lead_sessions:
                    lead_target_tid = str(lead_sessions[0].get("id") or "").strip() or lead_target_tid
                if not _lead_alpha_active_or_turned_after(
                    lead_sessions, origin_dt, grace_minutes=_BRIDGE_LEAD_TURN_GRACE_MINUTES
                ):
                    is_stale_unread_high_pri = True

            if origin_bead_ids and not is_stale_unread_high_pri:
                if is_unread and is_high_pri_bridge and age_min < high_pri_bridge_sla_min:
                    active_at_risk_extra += 1
                    record_intake(
                        rows=intake_rows,
                        dedup_key=dedup_key,
                        summary=subject,
                        project_id=pid,
                        project_slug=project_slug,
                        source_thread_id=source_thread,
                        bridge_id=bridge_id,
                        drop_cause=CAUSE_BRIDGE_UNREAD_STALE,
                        status=INTAKE_STATUS_TRACKED,
                    )
                    continue
                # Explicitly beaded at creation (bead_ids/refs/subject): track in intake
                # without falsely marking an unread memo as replied/reconciled.
                record_intake(
                    rows=intake_rows,
                    dedup_key=dedup_key,
                    summary=subject,
                    project_id=pid,
                    project_slug=project_slug,
                    source_thread_id=source_thread,
                    bridge_id=bridge_id,
                    drop_cause=CAUSE_BRIDGE_UNFILED,
                    status=INTAKE_STATUS_BEADED,
                )
                continue

            if not is_stale_unread_high_pri and age_min < min_age:
                active_at_risk_extra += 1
                record_intake(
                    rows=intake_rows,
                    dedup_key=dedup_key,
                    summary=subject,
                    project_id=pid,
                    project_slug=project_slug,
                    source_thread_id=source_thread,
                    bridge_id=bridge_id,
                    drop_cause=CAUSE_BRIDGE_UNFILED,
                    status=INTAKE_STATUS_TRACKED,
                )
                continue

            drop_cause = CAUSE_BRIDGE_UNREAD_STALE if is_stale_unread_high_pri else CAUSE_BRIDGE_UNFILED
            drop_summary = subject or str(rec.get("body") or "")[:200]
            if is_stale_unread_high_pri and not drop_summary.lower().startswith("stale unread"):
                prio_label = bridge_priority or "ceo/gate0"
                drop_summary = f"Stale unread ({prio_label}): {drop_summary}"

            existing = by_key.get(dedup_key)
            if existing is None:
                row = _new_drop_row(
                    rows,
                    now_dt=now_dt,
                    dedup_key=dedup_key,
                    drop_cause=drop_cause,
                    summary=drop_summary,
                    project_id=pid,
                    project_slug=project_slug,
                    source_thread_id=source_thread,
                    source_shift=self._infer_shift(
                        rot_map,
                        shift_map,
                        source_thread,
                        fallbacks=(sess_brg.get("shift_number"), sess_brg_meta.get("shift_number")),
                    ),
                    origin_at=origin_dt,
                    bridge_id=bridge_id,
                    bridge_priority=bridge_priority,
                )
                rows.append(row)
                by_key[dedup_key] = row
                newly_detected.append(copy.deepcopy(row))
            else:
                row = existing
                if (
                    is_stale_unread_high_pri
                    and _row_status(row) == DROP_STATUS_OPEN
                    and str(row.get("drop_cause") or "").strip().lower() != CAUSE_BRIDGE_UNREAD_STALE
                ):
                    row["drop_cause"] = CAUSE_BRIDGE_UNREAD_STALE
                    if bridge_priority and not row.get("bridge_priority"):
                        row["bridge_priority"] = bridge_priority
                    if drop_summary:
                        row["summary"] = _collapse_ws(drop_summary)[:400]

            if (
                is_stale_unread_high_pri
                and not is_dry
                and _row_status(row) == DROP_STATUS_OPEN
                and not row.get("nudge_sent_at")
            ):
                nudge_payload = {
                    "kind": CAUSE_BRIDGE_UNREAD_STALE,
                    "dedup_key": dedup_key,
                    "drop_id": str(row.get("id") or ""),
                    "bridge_id": bridge_id,
                    "project_id": pid,
                    "project_slug": project_slug,
                    "target_thread_id": lead_target_tid,
                    "priority": bridge_priority or "urgent",
                    "age_minutes": round(age_min, 1),
                    "summary": str(row.get("summary") or drop_summary),
                    "sent_at": now_iso,
                    "scan_id": scan_id,
                }
                row["nudge_sent_at"] = now_iso
                row["nudge_count"] = int(row.get("nudge_count") or 0) + 1
                if lead_target_tid:
                    row["nudge_target_thread_id"] = lead_target_tid
                self._emit_escalation(SSE_BRIDGE_UNREAD_STALE_EVENT, nudge_payload)
                escalations.append(copy.deepcopy(nudge_payload))

            record_intake(
                rows=intake_rows,
                dedup_key=dedup_key,
                summary=subject,
                project_id=pid,
                project_slug=project_slug,
                source_thread_id=source_thread,
                bridge_id=bridge_id,
                drop_cause=drop_cause,
                status=INTAKE_STATUS_DROPPED,
            )

        # -- stage 2: commitments, cards and rotation orphans -----------------
        archived_ids = self._archived_ids()
        # wp-4y0.25 (RC2): fetch every commitment state, not just ``open``. Stage 2
        # still iterates open commitments only, but the reconciliation pass after
        # the loop needs the resolved/dismissed records to close stale drop rows.
        all_commitments = self._list_commitments(
            project_id=want_pid, thread_id=want_tid, status="all", limit=None
        )
        commitments = [
            cmt for cmt in all_commitments
            if str(cmt.get("status") or DROP_STATUS_OPEN).strip().lower() == DROP_STATUS_OPEN
        ]
        cmt_by_id: dict[str, dict[str, Any]] = {}
        for cmt in all_commitments:
            cmt_id = str(cmt.get("id") or "").strip()
            if cmt_id:
                cmt_by_id.setdefault(cmt_id, cmt)
        # wp-4y0.38 (Retro #2 #5): card records grouped by thread so the churn
        # guard can tell a superseded unclicked card from genuine dropped work.
        card_kinds = _card_kinds()
        cards_by_thread: dict[str, list[dict[str, Any]]] = {}
        for cmt in all_commitments:
            if str(cmt.get("kind") or "").strip().lower() not in card_kinds:
                continue
            cmt_tid = str(cmt.get("thread_id") or "").strip()
            if cmt_tid:
                cards_by_thread.setdefault(cmt_tid, []).append(cmt)

        for cmt in commitments:
            cid = str(cmt.get("id") or "").strip()
            if not cid:
                continue
            cmt_kind = str(cmt.get("kind") or "").strip().lower()
            is_card_cmt = cmt_kind in _card_kinds()
            tid = str(cmt.get("thread_id") or "").strip()
            title = str(cmt.get("title") or "").strip()
            summary_text = str(cmt.get("summary") or "").strip()

            # Open decision/action/dispatch cards remain pending human decisions even
            # if their title or metadata references a Bead ID. For non-card obligations,
            # only explicit linked bead_ids or resolution text discharge the obligation
            # (never casual mentions in title/summary).
            if not is_card_cmt:
                cmt_bead_ids = self._normalize_bead_values(cmt.get("bead_id"), cmt.get("bead_ids"))
                res_bead_ids = self._extract_bead_ids(cmt.get("resolution"))
                linked_beads = cmt_bead_ids or res_bead_ids
                if linked_beads:
                    matched = self._match_rows_by_commitment(rows, cid)
                    for row in matched:
                        reconciled.append(
                            _mark_recovered(row, now_dt=now_dt, bead_id=linked_beads[0], via="commitment")
                        )
                    continue

            bridge_id = str(cmt.get("bridge_id") or "").strip()
            # -- RC3 (wp-4y0.25): #den bridge memos/dispatches reconcile from the
            # aggregated Bridge state. Stage 1 skips #den (infrastructure channel),
            # so these commitment drops would otherwise stay open forever; when the
            # referenced bridge record is acknowledged/replied/dismissed the
            # obligation was consumed in den: reconcile existing rows and never
            # create a new drop.
            if bridge_id and str(cmt.get("project_id") or "").strip() in DEN_PROJECT_IDS:
                brg_bucket = aggregated.get(bridge_id)
                if isinstance(brg_bucket, dict):
                    brg_statuses = {
                        str(s).strip().lower() for s in (brg_bucket.get("statuses") or ()) if str(s or "").strip()
                    }
                    brg_rec = brg_bucket.get("record") if isinstance(brg_bucket.get("record"), dict) else {}
                    brg_status = str(brg_rec.get("status") or "").strip().lower()
                    if brg_status:
                        brg_statuses.add(brg_status)
                    if brg_statuses & _DEN_RESOLVED_BRIDGE_STATUSES:
                        reply_bead_ids = self._extract_bridge_reply_bead_ids(
                            brg_bucket.get("reply_texts") or []
                        )
                        bead_id = reply_bead_ids[0] if reply_bead_ids else ""
                        matched_rows: list[dict[str, Any]] = []
                        seen_row_ids: set[int] = set()
                        for matched in self._match_rows_by_commitment(rows, cid):
                            if id(matched) not in seen_row_ids:
                                matched_rows.append(matched)
                                seen_row_ids.add(id(matched))
                        for matched in self._match_rows_by_bridge(rows, f"bridge:{bridge_id}", bridge_id):
                            if id(matched) not in seen_row_ids:
                                matched_rows.append(matched)
                                seen_row_ids.add(id(matched))
                        for row in matched_rows:
                            reconciled.append(
                                _mark_recovered(row, now_dt=now_dt, bead_id=bead_id, via="bridge_den_state")
                            )
                        continue
            cmt_meta = cmt.get("meta") if isinstance(cmt.get("meta"), dict) else {}
            if not is_card_cmt and _should_skip_commitment_for_bridge_or_pulse(
                cmt,
                cmt_kind=cmt_kind,
                title=title,
                summary_text=summary_text,
                aggregated=aggregated,
            ):
                continue
            if bridge_id:
                bridge_row = by_key.get(f"bridge:{bridge_id}")
                if bridge_row is not None:
                    bridge_row["commitment_id"] = cid
                    continue

            sess = sessions_by_id.get(tid) or {}
            sess_meta = sess.get("meta") if isinstance(sess.get("meta"), dict) else {}
            override_target = str(rot_map.get(tid) or "").strip()
            is_rotated = bool(override_target) or bool(str(sess.get("rotated_to") or "").strip())
            if override_target:
                live_tid = _resolve_live_shift_leaf_id(override_target, sessions_by_id, self._srv) or override_target
            else:
                live_tid = _resolve_live_shift_leaf_id(tid, sessions_by_id, self._srv)
            if live_tid and live_tid != tid:
                is_rotated = True
            is_archived = bool(sess.get("archived")) or (tid and tid in archived_ids)
            origin_dt = _coerce_dt(cmt.get("created_at")) or _coerce_dt(cmt.get("updated_at")) or now_dt
            age_min = max(0.0, (now_epoch - origin_dt.timestamp()) / 60.0)
            source_shift = self._infer_shift(
                rot_map,
                shift_map,
                tid,
                fallbacks=(sess.get("shift_number"), sess_meta.get("shift_number"), cmt_meta.get("shift_number")),
            )

            aging_out = bool(is_rotated or is_archived or age_min >= min_age)
            project_id_cmt = str(cmt.get("project_id") or "").strip()
            project = proj_by_id.get(project_id_cmt) or {}
            project_slug = str(project.get("slug") or project_id_cmt)

            if cmt_kind in _card_kinds():
                dedup_key = f"card:{cid}"
                # -- wp-4y0.38 (Retro #2 #5): superseded & stale card churn guard.
                # An unclicked card the thread has already moved past (a newer
                # decision card or a later answered card on the same thread) or
                # that outlived an archived/rotated thread is not dropped work:
                # clear its drop row instead of counting it and auto-filing a
                # Bead. #den rows keep their own stage-2.6 reconciliation.
                is_den_card = project_id_cmt in DEN_PROJECT_IDS
                superseded = bool(
                    tid
                    and not is_den_card
                    and _is_card_superseded(cmt, cards_by_thread.get(tid) or [])
                )
                stale = bool(
                    not superseded
                    and not is_den_card
                    and (is_rotated or is_archived)
                    and age_min > stale_card_minutes
                )
                if superseded or stale:
                    auto_clear_reason = (
                        "superseded_decision_card" if superseded else "stale_decision_card"
                    )
                    existing_row = by_key.get(dedup_key)
                    if existing_row is not None and _row_status(existing_row) in ACTIVE_DROP_STATUSES:
                        closed_audit = _close_drop_row(
                            existing_row,
                            now_dt=now_dt,
                            status=DROP_STATUS_DISMISSED,
                            reason=auto_clear_reason,
                            via="churn_guard",
                        )
                        auto_cleared.append(copy.deepcopy(closed_audit))
                        if superseded:
                            auto_cleared_superseded += 1
                        else:
                            auto_cleared_stale += 1
                    continue
                if aging_out:
                    was_new = dedup_key not in by_key
                    row = self._ensure_row(
                        rows,
                        by_key,
                        now_dt=now_dt,
                        dedup_key=dedup_key,
                        drop_cause=CAUSE_SHIFT_ROTATION if is_rotated else CAUSE_UNCLICKED_CARD,
                        summary=title or summary_text,
                        project_id=project_id_cmt,
                        project_slug=project_slug,
                        source_thread_id=tid,
                        source_shift=source_shift,
                        origin_at=origin_dt,
                        commitment_id=cid,
                        is_card=True,
                        card_kind=cmt_kind,
                        card_key=str(cmt.get("card_key") or "").strip(),
                    )
                    if _row_status(row) in CLOSED_DROP_STATUSES:
                        # wp-4y0.25: a dismissed/resolved card row is terminal —
                        # never resurrect it as orphaned and never resurface it.
                        continue
                    if was_new:
                        newly_detected.append(copy.deepcopy(row))
                    orphaned_cards.append(copy.deepcopy(row))
                    if not is_dry and bool(cfg.get("resurface_cards")):
                        previous = str(row.get("resurfaced_to_thread_id") or "").strip()
                        if live_tid and previous != live_tid:
                            row["resurfaced_at"] = now_iso
                            row["resurfaced_to_thread_id"] = live_tid
                            entry = {
                                "dedup_key": dedup_key,
                                "commitment_id": cid,
                                "card_kind": cmt_kind,
                                "card_key": str(cmt.get("card_key") or "").strip(),
                                "title": title,
                                "from_thread_id": tid,
                                "to_thread_id": live_tid,
                                "resurfaced_at": now_iso,
                            }
                            resurfaced_cards.append(copy.deepcopy(entry))
                            _publish_sse(self._srv, SSE_CARD_RESURFACED_EVENT, {**entry, "scan_id": scan_id})
                else:
                    existing_row = by_key.get(dedup_key)
                    if existing_row is not None and _row_status(existing_row) in CLOSED_DROP_STATUSES:
                        continue
                    active_at_risk_extra += 1
                continue

            dedup_key = f"commitment:{cid}"
            existing_row = by_key.get(dedup_key)
            if existing_row is not None and _row_status(existing_row) in CLOSED_DROP_STATUSES:
                # wp-4y0.25: terminal drop rows are never recreated or re-counted.
                continue
            if aging_out:
                was_new = dedup_key not in by_key
                row = self._ensure_row(
                    rows,
                    by_key,
                    now_dt=now_dt,
                    dedup_key=dedup_key,
                    drop_cause=CAUSE_SHIFT_ROTATION if is_rotated else CAUSE_UNBEADED_COMMITMENT,
                    summary=title or summary_text,
                    project_id=project_id_cmt,
                    project_slug=project_slug,
                    source_thread_id=tid,
                    source_shift=source_shift,
                    origin_at=origin_dt,
                    commitment_id=cid,
                )
                if was_new:
                    newly_detected.append(copy.deepcopy(row))
            else:
                active_at_risk_extra += 1

        # -- stage 2.5 (RC2 wp-4y0.25): commitments that left the ledger open state.
        # Stage 2 iterates open commitments only, so a drop row whose commitment was
        # resolved/dismissed elsewhere in the task ledger was never reconciled and
        # stayed open forever. Close every active row whose commitment is no longer
        # open: recovered when a Bead discharged it, resolved/dismissed otherwise.
        for row in rows:
            if _row_status(row) not in ACTIVE_DROP_STATUSES:
                continue
            row_cid = str(row.get("commitment_id") or "").strip()
            if not row_cid:
                row_dedup = str(row.get("dedup_key") or "").strip()
                for prefix in ("commitment:", "card:"):
                    if row_dedup.startswith(prefix):
                        row_cid = row_dedup[len(prefix):].strip()
                        break
            if not row_cid:
                continue
            cmt = cmt_by_id.get(row_cid)
            if not isinstance(cmt, dict):
                continue
            cmt_status = str(cmt.get("status") or DROP_STATUS_OPEN).strip().lower()
            if cmt_status == DROP_STATUS_OPEN:
                continue
            linked_beads = self._normalize_bead_values(cmt.get("bead_id"), cmt.get("bead_ids"))
            if not linked_beads:
                linked_beads = self._extract_bead_ids(cmt.get("resolution"))
            if linked_beads:
                reconciled.append(
                    _mark_recovered(row, now_dt=now_dt, bead_id=linked_beads[0], via="commitment_ledger")
                )
                continue
            close_status = DROP_STATUS_RESOLVED if cmt_status == DROP_STATUS_RESOLVED else DROP_STATUS_DISMISSED
            reason = "Commitment {} is {} in the task ledger".format(row_cid, cmt_status)
            reconciled.append(
                _close_drop_row(
                    row, now_dt=now_dt, status=close_status, reason=reason, via="commitment_ledger"
                )
            )

        # -- stage 2.6 (RC1 wp-4y0.25): den dead-end reconciliation. Den drops have
        # no project cwd, so stage 3 can never auto-file a Bead for them: a pending
        # den card/memo would stay open forever and drag the Zero-Drop KPI down.
        # Dismiss rows whose source thread was archived or that exceeded the card TTL.
        den_closed_keys: set[str] = set()
        for row in rows:
            if _row_status(row) not in ACTIVE_DROP_STATUSES:
                continue
            if not _row_is_den(row):
                continue
            origin_epoch = _row_epoch(row)
            age_min = max(0.0, (now_epoch - origin_epoch) / 60.0) if origin_epoch is not None else 0.0
            if age_min > card_ttl_minutes:
                label = "card" if bool(row.get("is_card")) else "item"
                reason = "Pending den {} exceeded the {}h card TTL".format(label, card_ttl_hours)
                via = "den_card_ttl"
            else:
                live_tid = (
                    str(row.get("resurfaced_to_thread_id") or "").strip()
                    or str(row.get("source_thread_id") or "").strip()
                )
                if not live_tid:
                    continue
                sess_row = sessions_by_id.get(live_tid) or {}
                if not (live_tid in archived_ids or bool(sess_row.get("archived"))):
                    continue
                reason = "Source thread archived before the obligation was answered"
                via = "den_thread_archived"
            reconciled.append(
                _close_drop_row(
                    row, now_dt=now_dt, status=DROP_STATUS_DISMISSED, reason=reason, via=via
                )
            )
            closed_key = str(row.get("dedup_key") or "").strip()
            if closed_key:
                den_closed_keys.add(closed_key)
        if den_closed_keys:
            # Rows dismissed in this scan are not newly detected and not orphaned cards.
            newly_detected = [
                entry for entry in newly_detected
                if str(entry.get("dedup_key") or "") not in den_closed_keys
            ]
            orphaned_cards = [
                card for card in orphaned_cards
                if str(card.get("dedup_key") or "") not in den_closed_keys
            ]

        # -- stage 2.8 (wp-4y0.54): stalled in_progress P0 Beads -------------
        # Surface non-blocked in_progress P0 Beads whose project has 0 active
        # running sessions and whose last activity/updated_at is older than
        # p0_stall_minutes. Never auto-file a duplicate [Auto-Recovered] Bead.
        prev_stalled_nudges = dict(self._last_stalled_p0_nudges)
        if not prev_stalled_nudges:
            prev_summary = load_summary(self._drops_summary_path)
            for item in (prev_summary.get("stalled_p0_beads") or []):
                if isinstance(item, dict) and item.get("escalated_at"):
                    pkey = f"{str(item.get('project_id') or '').strip()}:{str(item.get('bead_id') or '').strip()}"
                    if pkey != ":":
                        prev_stalled_nudges[pkey] = str(item.get("escalated_at"))
        current_stalled_keys: set[str] = set()
        for pid, proj in proj_by_id.items():
            if want_pid and pid != want_pid:
                continue
            proj_cwd = str(proj.get("root_cwd") or "").strip()
            if not proj_cwd:
                continue
            if _project_has_active_run(pid, proj_cwd, sessions, archived_ids):
                continue
            if proj_cwd not in beads_by_cwd:
                beads_by_cwd[proj_cwd] = self._list_beads(proj_cwd)
            proj_beads = beads_by_cwd[proj_cwd]
            if not proj_beads:
                continue
            status_by_id = {
                str(b.get("id") or "").strip(): str(b.get("status") or "").strip().lower()
                for b in proj_beads
                if str(b.get("id") or "").strip()
            }
            project_slug = str(proj.get("slug") or pid)
            for bead in proj_beads:
                bid = str(bead.get("id") or "").strip()
                if not bid:
                    continue
                b_status = str(bead.get("status") or "").strip().lower()
                if b_status != "in_progress":
                    continue
                if not _is_p0_bead(bead):
                    continue
                if _is_bead_blocked(bead, status_by_id):
                    continue
                activity_dt = _bead_last_activity_dt(bead)
                if activity_dt is None:
                    continue
                stalled_age_min = max(0.0, (now_epoch - activity_dt.timestamp()) / 60.0)
                if stalled_age_min <= p0_stall_min:
                    continue
                pkey = f"{pid}:{bid}"
                current_stalled_keys.add(pkey)
                entry: dict[str, Any] = {
                    "bead_id": bid,
                    "title": str(bead.get("title") or "").strip(),
                    "project_id": pid,
                    "project_slug": project_slug,
                    "status": b_status,
                    "priority": 0,
                    "updated_at": iso_z(activity_dt),
                    "stalled_minutes": round(stalled_age_min, 1),
                    "threshold_minutes": p0_stall_min,
                    "assignee": str(bead.get("assignee") or "").strip(),
                    "active_runs": 0,
                }
                existing_escalated_at = prev_stalled_nudges.get(pkey, "")
                if existing_escalated_at:
                    entry["escalated_at"] = existing_escalated_at
                elif not is_dry:
                    entry["escalated_at"] = now_iso
                    prev_stalled_nudges[pkey] = now_iso
                    esc_payload = {
                        "kind": "stalled_p0",
                        "bead_id": bid,
                        "title": entry["title"],
                        "project_id": pid,
                        "project_slug": project_slug,
                        "stalled_minutes": entry["stalled_minutes"],
                        "threshold_minutes": p0_stall_min,
                        "target_thread_id": str(proj.get("lead_thread_id") or "").strip(),
                        "sent_at": now_iso,
                        "scan_id": scan_id,
                    }
                    self._emit_escalation(SSE_STALLED_P0_EVENT, esc_payload)
                    escalations.append(copy.deepcopy(esc_payload))
                stalled_p0_beads.append(entry)

        # -- stage 3: idempotent [Auto-Recovered] Bead filing ------------------
        if not is_dry:
            for row in rows:
                if row.get("commitment_link_pending"):
                    pending_cid = str(row.get("commitment_id") or "").strip()
                    pending_bid = str(row.get("recovered_bead_id") or "").strip()
                    if pending_cid and pending_bid:
                        if self._link_commitment(pending_cid, bead_id=pending_bid, is_card=bool(row.get("is_card"))):
                            row.pop("commitment_link_pending", None)

        for row in rows:
            if _row_status(row) != DROP_STATUS_OPEN:
                continue
            if str(row.get("recovered_bead_id") or "").strip():
                continue
            dedup_key = str(row.get("dedup_key") or "").strip()
            if not dedup_key:
                continue
            fingerprint = str(row.get("fingerprint") or "").strip() or _fingerprint(dedup_key)
            marker = f"[recovery-key:{fingerprint}]"
            cwd = self._resolve_cwd(row, proj_by_id, proj_by_slug)
            title = self._auto_file_title(row)
            preview = {
                "dedup_key": dedup_key,
                "fingerprint": fingerprint,
                "marker": marker,
                "title": title,
                "drop_cause": str(row.get("drop_cause") or ""),
                "project_cwd": cwd,
                "commitment_id": str(row.get("commitment_id") or ""),
                "source_thread_id": str(row.get("source_thread_id") or ""),
                "source_shift": row.get("source_shift"),
                "bridge_id": str(row.get("bridge_id") or ""),
            }
            if is_dry:
                would_auto_file.append(preview)
                continue
            if not bool(cfg.get("auto_file_beads")):
                continue

            existing_id = ""
            if cwd:
                if cwd not in beads_by_cwd:
                    beads_by_cwd[cwd] = self._list_beads(cwd)
                existing_id = self._find_existing_recovery_bead(beads_by_cwd[cwd], marker, dedup_key)
            created_id = existing_id
            mode = "linked_existing" if existing_id else ""
            if not created_id and self._can_create_bead(cwd):
                result = self._create_bead(
                    cwd,
                    title,
                    description=self._auto_file_description(row, marker),
                    priority=1 if _is_urgent_row(row) else 2,
                    labels=list(AUTO_FILE_LABELS),
                    issue_type=AUTO_FILE_ISSUE_TYPE,
                )
                created_id = _extract_created_bead_id(result)
                mode = "created"
            if not created_id:
                continue

            _mark_recovered(
                row,
                now_dt=now_dt,
                bead_id=created_id,
                mode=RECOVERY_MODE_AUTO,
                via="auto_file",
            )
            row["fingerprint"] = fingerprint
            commitment_id = str(row.get("commitment_id") or "").strip()
            commitment_linked = True
            if commitment_id:
                commitment_linked = self._link_commitment(
                    commitment_id, bead_id=created_id, is_card=bool(row.get("is_card"))
                )
                if not commitment_linked:
                    row["commitment_link_pending"] = True
                else:
                    row.pop("commitment_link_pending", None)
            auto_filed.append({
                **preview,
                "bead_id": created_id,
                "mode": mode,
                "title": title,
                "commitment_linked": commitment_linked,
            })

        # -- stage 4: persist (never on a dry run) -----------------------------
        summary = compute_summary(
            rows,
            now=now_dt,
            active_at_risk_extra=active_at_risk_extra,
            orphaned_cards=orphaned_cards,
            stalled_p0_beads=stalled_p0_beads,
            intake_count=len(intake_rows),
        )
        if not is_dry:
            with _RECOVERY_LOCK:
                save_intake(intake_rows, self._intake_path)
                save_drops_ledger(rows, self._drops_ledger_path)
                save_summary(summary, self._drops_summary_path)
            with _RECOVERY_LOCK:
                self._last_orphaned_cards = [copy.deepcopy(card) for card in orphaned_cards]
                self._last_stalled_p0_beads = [copy.deepcopy(item) for item in stalled_p0_beads]
                self._last_stalled_p0_nudges = {
                    k: v
                    for k, v in prev_stalled_nudges.items()
                    if k in current_stalled_keys or (want_pid and not k.startswith(f"{want_pid}:"))
                }
                self._last_run = {
                    "ok": True,
                    "scan_id": scan_id,
                    "trigger": trigger_s,
                    "dry_run": False,
                    "scanned_at": now_iso,
                    "newly_detected": len(newly_detected),
                    "reconciled": len(reconciled),
                    "auto_filed": len(auto_filed),
                    "resurfaced_cards": len(resurfaced_cards),
                    "auto_cleared_cards": len(auto_cleared),
                    "auto_cleared_superseded": auto_cleared_superseded,
                    "auto_cleared_stale": auto_cleared_stale,
                    "open_drops": len(summary["open_drops"]),
                    "orphaned_cards": len(orphaned_cards),
                    "stalled_p0_count": len(stalled_p0_beads),
                    "escalations": len(escalations),
                    "llm_tokens_used": 0,
                }

        open_drops = [copy.deepcopy(row) for row in rows if _row_status(row) == DROP_STATUS_OPEN]
        return {
            "ok": True,
            "dry_run": is_dry,
            "scan_id": scan_id,
            "trigger": trigger_s,
            "scanned_at": now_iso,
            "llm_tokens_used": 0,
            "clean": not (
                newly_detected or reconciled or auto_filed or resurfaced_cards
                or auto_cleared or open_drops or stalled_p0_beads
            ),
            "summary": summary,
            "newly_detected": newly_detected,
            "reconciled": reconciled,
            "auto_filed": auto_filed,
            "would_auto_file": would_auto_file,
            "resurfaced_cards": resurfaced_cards,
            "open_drops": open_drops,
            "orphaned_cards": [copy.deepcopy(card) for card in orphaned_cards],
            "stalled_p0_beads": [copy.deepcopy(item) for item in stalled_p0_beads],
            "stalled_p0_count": len(stalled_p0_beads),
            "escalations": escalations,
            "active_at_risk_extra": active_at_risk_extra,
            # wp-4y0.38 (Retro #2 #5): superseded/stale card churn-guard counters.
            "auto_cleared": auto_cleared,
            "auto_cleared_cards": len(auto_cleared),
            "auto_cleared_superseded": auto_cleared_superseded,
            "auto_cleared_stale": auto_cleared_stale,
        }

    def run_scheduled_tick(self, sched: Any = None) -> dict[str, Any]:
        """Cron entry point: one scan plus a concise human-readable summary."""
        del sched  # the scheduler records the run itself; nothing to stamp here
        cfg = self.get_config()
        result = self.run_scan(dry_run=bool(cfg.get("dry_run_default")), trigger="cron")
        summary_text = _format_scan_summary(result)
        slim = {
            "ok": bool(result.get("ok")),
            "dry_run": bool(result.get("dry_run")),
            "scan_id": result.get("scan_id"),
            "trigger": result.get("trigger"),
            "scanned_at": result.get("scanned_at"),
            "llm_tokens_used": 0,
            "clean": bool(result.get("clean")),
            "counts": {
                "newly_detected": len(result.get("newly_detected") or []),
                "reconciled": len(result.get("reconciled") or []),
                "auto_filed": len(result.get("auto_filed") or []),
                "would_auto_file": len(result.get("would_auto_file") or []),
                "resurfaced_cards": len(result.get("resurfaced_cards") or []),
                "open_drops": len(result.get("open_drops") or []),
                "orphaned_cards": len(result.get("orphaned_cards") or []),
                "stalled_p0_count": len(result.get("stalled_p0_beads") or []),
            },
            "summary": {
                key: value
                for key, value in (result.get("summary") or {}).items()
                if not isinstance(value, (list, dict))
            },
        }
        return {
            "ok": True,
            "status": "skipped_zero_token" if result.get("clean") else "ok",
            "clean": bool(result.get("clean")),
            "scan_id": result.get("scan_id"),
            "summary": summary_text,
            "output": json.dumps(slim, ensure_ascii=False),
            "llm_tokens_used": 0,
            "scan": result,
        }

    # -- scan internals -------------------------------------------------------

    def _emit_escalation(self, event_name: str, payload: dict[str, Any]) -> None:
        """Fail-open bounded escalation via injectable nudge_fn or SSE."""
        if self._nudge_fn is not None:
            try:
                self._nudge_fn(copy.deepcopy(payload))
            except Exception:
                pass
        _publish_sse(self._srv, event_name, payload)

    def _effective_min_age(self, cfg: dict[str, Any], override: Any) -> float:
        try:
            value = float(override) if override is not None else float(cfg.get("min_drop_age_minutes"))
        except (TypeError, ValueError):
            value = float(DEFAULT_RECOVERY_CONFIG["min_drop_age_minutes"])
        if not _is_finite(value):
            value = float(DEFAULT_RECOVERY_CONFIG["min_drop_age_minutes"])
        return max(0.0, value)

    def _aggregate_bridge(self, want_pid: str, *, include_den: bool = False) -> dict[str, dict[str, Any]]:
        """Merge Bridge audit-log entries and per-project inbox records by id.

        ``include_den`` (wp-4y0.25 RC3) also absorbs #den-routed records so the
        Stage-2 reconciliation can read the aggregated den Bridge state. Stage 1
        still skips den buckets itself, so this never changes drop creation there.
        """
        buckets: dict[str, dict[str, Any]] = {}

        def _absorb(entry: dict[str, Any], *, rank: int) -> None:
            bridge_id = str(entry.get("id") or entry.get("bridge_id") or "").strip()
            if not bridge_id:
                return
            pid = str(entry.get("to_project_id") or "").strip()
            if pid in DEN_PROJECT_IDS and not include_den:
                return
            if want_pid and pid and pid != want_pid:
                return
            bucket = buckets.setdefault(
                bridge_id,
                {
                    "record": {},
                    "rank": -1,
                    "first_ts": "",
                    "reply_texts": [],
                    "statuses": set(),
                    "project_id": pid,
                },
            )
            if pid and not bucket["project_id"]:
                bucket["project_id"] = pid
            entry_ts = str(entry.get("created_at") or entry.get("ts") or "").strip()
            if entry_ts:
                entry_dt = _coerce_dt(entry_ts)
                cur_dt = _coerce_dt(bucket["first_ts"])
                if entry_dt is not None and (cur_dt is None or entry_dt < cur_dt):
                    bucket["first_ts"] = entry_ts
                elif not bucket["first_ts"]:
                    bucket["first_ts"] = entry_ts
            st = str(entry.get("status") or "").strip().lower()
            if st:
                bucket["statuses"].add(st)

            rec = bucket["record"]
            if rank > bucket["rank"]:
                merged = dict(rec)
                for key, val in entry.items():
                    if val is not None and val != "":
                        merged[key] = val
                bucket["record"] = merged
                bucket["rank"] = rank
            else:
                for key, val in entry.items():
                    if val is not None and val != "" and not rec.get(key):
                        rec[key] = val
            for text in _reply_texts(entry):
                if text and text not in bucket["reply_texts"]:
                    bucket["reply_texts"].append(text)

        for entry in self._bridge_log_entries(limit=BRIDGE_LOG_LIMIT):
            _absorb(entry, rank=1)
        for proj in self._list_projects():
            pid = str(proj.get("id") or "").strip()
            if not pid or pid in DEN_PROJECT_IDS:
                continue
            if want_pid and pid != want_pid:
                continue
            for entry in self._bridge_inbox_entries(pid):
                _absorb(entry, rank=2)
        if include_den and (not want_pid or want_pid in DEN_PROJECT_IDS):
            # RC3 (wp-4y0.25): the #den inbox carries the memo/dispatch records the
            # den commitments reference; without it the Stage-2 reconciliation would
            # never see their acknowledged/replied/dismissed state.
            for entry in self._bridge_inbox_entries("den"):
                _absorb(entry, rank=2)

        resolved: dict[str, dict[str, Any]] = {}
        for bridge_id, bucket in buckets.items():
            record = bucket["record"] if isinstance(bucket["record"], dict) else {}
            resolved[bridge_id] = {
                "record": record,
                "first_ts": bucket["first_ts"],
                "reply_texts": bucket["reply_texts"],
                "statuses": bucket["statuses"],
                "project_id": bucket["project_id"],
            }
        return resolved

    def _extract_bridge_reply_bead_ids(self, reply_texts: list[str]) -> list[str]:
        found: list[str] = []
        for chunk in reply_texts:
            for bead_id in self._extract_bead_ids(chunk):
                if bead_id not in found:
                    found.append(bead_id)
        return found

    def _extract_bridge_origin_bead_ids(self, rec: dict[str, Any]) -> list[str]:
        chunks: list[Any] = [
            rec.get("bead_ids"),
            rec.get("bead_id"),
            rec.get("refs"),
            rec.get("subject"),
        ]
        found: list[str] = []
        for chunk in chunks:
            for bead_id in self._extract_bead_ids(chunk):
                if bead_id not in found:
                    found.append(bead_id)
        return found

    def _extract_bridge_bead_ids(self, rec: dict[str, Any], reply_texts: list[str]) -> list[str]:
        found = self._extract_bridge_reply_bead_ids(reply_texts)
        for bead_id in self._extract_bridge_origin_bead_ids(rec):
            if bead_id not in found:
                found.append(bead_id)
        return found

    def _match_rows_by_bridge(self, rows: list[dict[str, Any]], dedup_key: str, bridge_id: str) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        for row in rows:
            if _row_status(row) not in ACTIVE_DROP_STATUSES:
                continue
            if str(row.get("dedup_key") or "").strip() != dedup_key and str(row.get("bridge_id") or "").strip() != bridge_id:
                continue
            matched.append(row)
        return matched

    def _match_rows_by_commitment(self, rows: list[dict[str, Any]], commitment_id: str) -> list[dict[str, Any]]:
        wanted = {f"commitment:{commitment_id}", f"card:{commitment_id}"}
        matched: list[dict[str, Any]] = []
        for row in rows:
            if _row_status(row) not in ACTIVE_DROP_STATUSES:
                continue
            if str(row.get("dedup_key") or "").strip() in wanted:
                matched.append(row)
            elif str(row.get("commitment_id") or "").strip() == commitment_id:
                matched.append(row)
        return matched

    def _ensure_row(
        self,
        rows: list[dict[str, Any]],
        by_key: dict[str, dict[str, Any]],
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Return the existing row for ``kwargs['dedup_key']``, creating it if absent."""
        dedup_key = str(kwargs.get("dedup_key") or "").strip()
        existing = by_key.get(dedup_key)
        if existing is not None:
            return existing
        row = _new_drop_row(rows, **kwargs)
        rows.append(row)
        by_key[dedup_key] = row
        return row

    def _infer_shift(
        self,
        rot_map: dict[str, str],
        shift_map: dict[str, int],
        thread_id: str,
        *,
        fallbacks: tuple[Any, ...] = (),
    ) -> int | None:
        tid = str(thread_id or "").strip()
        if tid and tid in shift_map:
            return shift_map[tid]
        _ = rot_map  # rotation never changes a shift number; kept for call symmetry
        for candidate in fallbacks:
            value = _coerce_int(candidate)
            if value is not None:
                return value
        return None

    def _resolve_cwd(
        self,
        row: dict[str, Any],
        proj_by_id: dict[str, dict[str, Any]],
        proj_by_slug: dict[str, dict[str, Any]],
    ) -> str:
        pid = str(row.get("project_id") or "").strip()
        slug = str(row.get("project_slug") or "").strip()
        for lookup, key in ((proj_by_id, pid), (proj_by_slug, slug.lower())):
            if not key:
                continue
            proj = lookup.get(key)
            if isinstance(proj, dict):
                cwd = str(proj.get("root_cwd") or "").strip()
                if cwd:
                    return cwd
        return ""

    def _auto_file_title(self, row: dict[str, Any]) -> str:
        summary = _collapse_ws(row.get("summary")) or str(row.get("dedup_key") or "dropped work")
        return f"{AUTO_FILE_TITLE_PREFIX} {summary[:MAX_AUTO_FILE_TITLE_CHARS]}"

    def _auto_file_description(self, row: dict[str, Any], marker: str) -> str:
        lines = [
            "Auto-filed by the Zero-Drop Task Recovery watchdog so dropped work",
            "never disappears when a thread is compacted or rotated away.",
            "",
            f"Summary: {_collapse_ws(row.get('summary')) or '(none captured)'}",
            f"Drop cause: {row.get('drop_cause') or '(unknown)'}",
            f"Dedup key: {row.get('dedup_key') or ''}",
        ]
        for label, key in (
            ("Source thread", "source_thread_id"),
            ("Source shift", "source_shift"),
            ("Bridge id", "bridge_id"),
            ("Commitment", "commitment_id"),
            ("Card kind", "card_kind"),
            ("Detected at", "detected_at"),
            ("Origin at", "origin_at"),
        ):
            value = row.get(key)
            if value not in (None, ""):
                lines.append(f"{label}: {value}")
        lines.append("")
        lines.append(marker)
        return "\n".join(lines)

    def _find_existing_recovery_bead(self, beads: list[dict[str, Any]], marker: str, dedup_key: str) -> str:
        for bead in beads:
            blob = f"{bead.get('title') or ''} {bead.get('description') or ''}"
            if marker in blob or (dedup_key and dedup_key in blob):
                bead_id = str(bead.get("id") or "").strip()
                if bead_id:
                    return bead_id
        return ""

    @staticmethod
    def _normalize_bead_values(bead_id: Any, bead_ids: Any) -> list[str]:
        found: list[str] = []
        for value in (bead_id, bead_ids):
            if isinstance(value, str):
                candidates = [value]
            elif isinstance(value, (list, tuple, set)):
                candidates = list(value)
            else:
                candidates = []
            for item in candidates:
                text = str(item or "").strip()
                if text and text not in found:
                    found.append(text)
        return found


# ---------------------------------------------------------------------------
# Scan helpers
# ---------------------------------------------------------------------------


def _clean_str_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        clean_key = str(key or "").strip()
        clean_value = str(value or "").strip()
        if clean_key and clean_value:
            out[clean_key] = clean_value
    return out


def _clean_int_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        clean_key = str(key or "").strip()
        clean_value = _coerce_int(value)
        if clean_key and clean_value is not None:
            out[clean_key] = clean_value
    return out


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


def _reply_texts(entry: dict[str, Any]) -> list[str]:
    """Every reply string carried by one Bridge audit/inbox entry."""
    texts: list[str] = []
    for key in ("reply", "reply_text"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            texts.append(value.strip())
    replies = entry.get("replies")
    if isinstance(replies, list):
        for item in replies:
            if isinstance(item, str) and item.strip():
                texts.append(item.strip())
            elif isinstance(item, dict):
                for key in ("reply", "reply_text", "text", "body"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        texts.append(value.strip())
                        break
    elif isinstance(replies, str) and replies.strip():
        texts.append(replies.strip())
    return texts


def _card_kinds() -> frozenset[str]:
    module = _task_ledger_module()
    kinds = getattr(module, "CARD_KINDS", None) if module is not None else None
    if isinstance(kinds, frozenset):
        return kinds
    return frozenset({"action_card", "decision_card", "dispatch_card"})


def _commitment_epoch(rec: dict[str, Any]) -> float | None:
    """Creation epoch of a task-ledger record (``created_at``, then ``updated_at``)."""
    return _parse_epoch(rec.get("created_at")) or _parse_epoch(rec.get("updated_at"))


def _is_card_superseded(card: dict[str, Any], siblings: list[dict[str, Any]]) -> bool:
    """True when another card on the SAME thread supersedes ``card`` (wp-4y0.38).

    A thread that carries a strictly newer card record — a re-asked decision,
    or a card a later human turn answered — has moved past the unclicked
    ``card``: the pending decision was consumed or replaced, so the stale card
    is churn, not dropped work. ``siblings`` must be the card records sharing
    the card's ``thread_id``.
    """
    card_id = str(card.get("id") or "").strip()
    card_epoch = _commitment_epoch(card)
    if card_epoch is None:
        return False
    for sib in siblings:
        sib_id = str(sib.get("id") or "").strip()
        if not sib_id or sib_id == card_id:
            continue
        sib_epoch = _commitment_epoch(sib)
        if sib_epoch is not None and sib_epoch > card_epoch:
            return True
    return False


def _is_high_priority_bridge_memo(rec: dict[str, Any]) -> bool:
    """True when a Bridge memo has high/urgent/p0/critical priority or CEO/Gate0 cue."""
    priority = str(rec.get("priority") or "").strip().lower()
    if priority in _HIGH_PRIORITY_BRIDGE_TOKENS:
        return True
    subject = _collapse_ws(rec.get("subject"))
    return bool(subject and _HIGH_PRIORITY_BRIDGE_CUE_RE.search(subject))


def _is_session_running(sess: dict[str, Any]) -> bool:
    status = str(sess.get("status") or "").strip().lower()
    return status in _RUNNING_SESSION_STATUSES


def _session_last_turn_dt(sess: dict[str, Any]) -> datetime.datetime | None:
    """Latest turn/activity timestamp for a session; prefers explicit turn fields."""
    meta = sess.get("meta") if isinstance(sess.get("meta"), dict) else {}
    for keys in (
        ("last_turn_at", "last_message_at"),
        ("last_activity_at", "last_active_at", "updated_at", "finished_at", "completed_at"),
    ):
        found: list[datetime.datetime] = []
        for key in keys:
            for src in (sess, meta):
                dt = _coerce_dt(src.get(key))
                if dt is not None:
                    found.append(dt)
        if found:
            return max(found)
    return None


def _target_lead_alpha_sessions(
    project: dict[str, Any],
    to_thread: str,
    sessions: list[dict[str, Any]],
    sessions_by_id: dict[str, dict[str, Any]],
    srv: Any,
) -> list[dict[str, Any]]:
    """Resolve the target project's Lead Alpha session(s) for Bridge SLA checks."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    pid = str(project.get("id") or "").strip()

    def _add_tid(raw_tid: str) -> None:
        tid = str(raw_tid or "").strip()
        if not tid:
            return
        candidates = [tid]
        leaf = _resolve_live_shift_leaf_id(tid, sessions_by_id, srv)
        if leaf and leaf != tid:
            candidates.insert(0, leaf)
        for cand in candidates:
            if cand in seen:
                continue
            sess = sessions_by_id.get(cand)
            if isinstance(sess, dict):
                seen.add(cand)
                found.append(sess)

    _add_tid(to_thread)
    _add_tid(str(project.get("lead_thread_id") or "").strip())
    if not found and pid:
        for sess in sessions:
            sid = str(sess.get("id") or "").strip()
            if not sid or sid in seen:
                continue
            if str(sess.get("project_id") or "").strip() != pid:
                continue
            role = str(sess.get("role") or "").strip().lower()
            if role in _ALPHA_ROLE_TOKENS:
                seen.add(sid)
                found.append(sess)
    return found


def _lead_alpha_active_or_turned_after(
    lead_sessions: list[dict[str, Any]],
    origin_dt: datetime.datetime,
    *,
    grace_minutes: float = _BRIDGE_LEAD_TURN_GRACE_MINUTES,
) -> bool:
    """True when any target Lead Alpha is running or had a turn >grace_minutes after origin_dt."""
    cutoff = origin_dt.timestamp() + (max(0.0, grace_minutes) * 60.0)
    for sess in lead_sessions:
        if _is_session_running(sess):
            return True
        turn_dt = _session_last_turn_dt(sess)
        if turn_dt is not None and turn_dt.timestamp() > cutoff:
            return True
    return False


def _cwd_contains_path(child_text: str, root_text: str) -> bool:
    if not child_text or not root_text:
        return False
    try:
        root = pathlib.Path(root_text).expanduser().resolve(strict=False)
        child = pathlib.Path(child_text).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    return child == root or root in child.parents


def _project_has_active_run(
    pid: str,
    project_cwd: str,
    sessions: list[dict[str, Any]],
    archived_ids: set[str],
) -> bool:
    """True when at least one non-archived session in the project is actively running."""
    for sess in sessions:
        sid = str(sess.get("id") or "").strip()
        if bool(sess.get("archived")) or (sid and sid in archived_ids):
            continue
        if not _is_session_running(sess):
            continue
        sess_pid = str(sess.get("project_id") or "").strip()
        if sess_pid:
            if sess_pid == pid:
                return True
            continue
        sess_cwd = str(sess.get("cwd") or "").strip()
        if sess_cwd and _cwd_contains_path(sess_cwd, project_cwd):
            return True
    return False


def _is_p0_bead(bead: dict[str, Any]) -> bool:
    raw_pri = bead.get("priority")
    if isinstance(raw_pri, bool) or raw_pri is None:
        return False
    if isinstance(raw_pri, (int, float)):
        return _is_finite(float(raw_pri)) and float(raw_pri) == 0.0
    text = str(raw_pri).strip().lower()
    return text in ("0", "p0")


def _is_bead_blocked(bead: dict[str, Any], status_by_id: dict[str, str]) -> bool:
    if str(bead.get("status") or "").strip().lower() == "blocked":
        return True
    if bool(bead.get("blocked")) or bool(bead.get("is_blocked")):
        return True
    labels = bead.get("labels")
    if isinstance(labels, (list, tuple, set)):
        if any(str(lbl or "").strip().lower() == "blocked" for lbl in labels):
            return True
    blocked_by = bead.get("blocked_by")
    if isinstance(blocked_by, (list, tuple, set)):
        for item in blocked_by:
            bid = str(item.get("id") if isinstance(item, dict) else item or "").strip()
            if not bid:
                continue
            if status_by_id.get(bid, "") not in _CLOSED_BEAD_STATUSES:
                return True
    for key in ("dependencies", "depends_on", "deps"):
        raw = bead.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str):
                dep_id = item.strip()
                if dep_id and status_by_id.get(dep_id, "") not in _CLOSED_BEAD_STATUSES:
                    return True
                continue
            if not isinstance(item, dict):
                continue
            dep_kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
            if dep_kind not in _BLOCKING_DEP_TYPES:
                continue
            dep_status = str(item.get("status") or "").strip().lower()
            if dep_status in _CLOSED_BEAD_STATUSES:
                continue
            dep_id = ""
            for dep_key in ("depends_on_id", "bead_id", "id", "target"):
                val = item.get(dep_key)
                if isinstance(val, str) and val.strip():
                    dep_id = val.strip()
                    break
            if dep_id and status_by_id.get(dep_id, "") in _CLOSED_BEAD_STATUSES:
                continue
            if dep_id or dep_kind:
                return True
    return False


def _bead_last_activity_dt(bead: dict[str, Any]) -> datetime.datetime | None:
    found_primary: list[datetime.datetime] = []
    for key in ("last_activity_at", "updated_at"):
        dt = _coerce_dt(bead.get(key))
        if dt is not None:
            found_primary.append(dt)
    if found_primary:
        return max(found_primary)
    for key in ("started_at", "created_at"):
        dt = _coerce_dt(bead.get(key))
        if dt is not None:
            return dt
    return None


def _format_scan_summary(result: dict[str, Any]) -> str:
    """One-line human-readable digest for the scheduler run log and the UI."""
    counts = result.get("summary") or {}
    tally = (
        int(len(result.get("newly_detected") or [])),
        int(len(result.get("reconciled") or [])),
        int(len(result.get("auto_filed") or [])),
        int(len(result.get("resurfaced_cards") or [])),
    )
    auto_cleared_n = int(result.get("auto_cleared_cards") or 0)
    stalled_p0_n = int(result.get("stalled_p0_count") or len(result.get("stalled_p0_beads") or []))
    prefix = "Task recovery (dry run)" if result.get("dry_run") else "Task recovery"
    if result.get("clean"):
        return (
            f"{prefix}: clean — no new drops, nothing reconciled, "
            f"{int(counts.get('unrecovered') or 0)} still open, "
            f"recovery rate {counts.get('recovery_rate_pct', 100.0)}%"
        )
    cleared_part = f", {auto_cleared_n} card(s) auto-cleared" if auto_cleared_n > 0 else ""
    stalled_part = f", {stalled_p0_n} stalled P0(s)" if stalled_p0_n > 0 else ""
    return (
        f"{prefix}: {tally[0]} new drop(s), {tally[1]} reconciled, "
        f"{tally[2]} auto-beaded, {tally[3]} card(s) resurfaced{cleared_part}{stalled_part} — "
        f"{int(counts.get('unrecovered') or 0)} open, "
        f"{int(counts.get('active_at_risk_count') or 0)} at risk, "
        f"zero-drop streak {counts.get('zero_drop_streak_hours', 0.0)}h"
    )


# ---------------------------------------------------------------------------
# Module-level integration helpers
# ---------------------------------------------------------------------------

_SERVICE: TaskRecoveryService | None = None
_SERVICE_SRV: Any = None


def get_task_recovery_service(srv: Any = None) -> TaskRecoveryService:
    """Process-wide service bound to ``srv`` (rebuilt when the server changes)."""
    global _SERVICE, _SERVICE_SRV
    with _RECOVERY_LOCK:
        if _SERVICE is None or _SERVICE_SRV is not srv:
            _SERVICE = TaskRecoveryService(srv=srv)
            _SERVICE_SRV = srv
        return _SERVICE


def _reset_task_recovery_state() -> None:
    """Drop the cached service and any cached orphaned-card snapshot.

    Registered in ``tests/_isolation.py`` so one test's sandbox never leaks into
    the next; ``server`` re-exports this so ``reset_server_caches`` finds it.
    """
    global _SERVICE, _SERVICE_SRV
    with _RECOVERY_LOCK:
        _SERVICE = None
        _SERVICE_SRV = None


def ensure_task_recovery_schedule(
    sched: Any,
    config: dict[str, Any] | None = None,
    *,
    action_type: str = TASK_RECOVERY_ACTION_TYPE,
) -> dict[str, Any] | None:
    """Ensure the built-in task-recovery schedule exists on ``sched``.

    Returns ``None`` when ``sched`` is absent, exposes no
    ``ensure_builtin_schedule``, or rejects ``action_type`` (a scheduler build
    without a task-recovery runner) — a bad config must never brick startup.
    """
    if sched is None:
        return None
    cfg = normalize_config(config) if config is not None else dict(DEFAULT_RECOVERY_CONFIG)
    ensure = getattr(sched, "ensure_builtin_schedule", None)
    if not callable(ensure):
        return None
    try:
        return ensure(
            TASK_RECOVERY_SCHEDULE_ID,
            {
                "name": TASK_RECOVERY_SCHEDULE_NAME,
                "cron": cfg["cron"],
                "enabled": bool(cfg["enabled"]),
                "action_type": action_type,
                "trigger_on": "always",
                "check_cmd": "",
                "builtin": True,
            },
        )
    except Exception:
        return None


def sync_task_recovery_schedule(
    sched: Any,
    config: dict[str, Any],
    *,
    action_type: str = TASK_RECOVERY_ACTION_TYPE,
) -> dict[str, Any] | None:
    """Create-if-needed, then align the built-in schedule with ``config``."""
    if sched is None:
        return None
    cfg = normalize_config(config)
    ensure_task_recovery_schedule(sched, cfg, action_type=action_type)
    update = getattr(sched, "update_schedule", None)
    if not callable(update):
        return None
    try:
        return update(
            TASK_RECOVERY_SCHEDULE_ID,
            {"enabled": bool(cfg["enabled"]), "cron": str(cfg["cron"])},
        )
    except Exception:
        return None


def on_thread_rotated(
    srv: Any,
    *,
    old_id: str,
    new_id: str,
    old_shift_number: int | None = None,
    new_shift_number: int | None = None,
    project_id: str = "",
    cwd: str = "",
) -> dict[str, Any]:
    """Post-rotation zero-token check for un-beaded work left on a retired shift.

    Scans open commitments and pending cards attached to ``old_id`` with zero
    grace delay, preserves ``source_shift = old_shift_number`` attribution,
    resurfaces orphaned decision cards onto ``new_id`` (the live leaf), and
    auto-files idempotent ``[Auto-Recovered]`` Beads when live & enabled.
    Fail-open: never raises.
    """
    old_tid = str(old_id or "").strip()
    new_tid = str(new_id or "").strip()
    if not old_tid or not new_tid or old_tid == new_tid:
        return {"ok": True, "count": 0, "updated": [], "skipped": True}

    old_shift_int = _coerce_int(old_shift_number)
    new_shift_int = _coerce_int(new_shift_number)
    clean_pid = str(project_id or "").strip()
    clean_cwd = str(cwd or "").strip()
    now_iso = iso_z()

    pre_sweep: dict[str, Any] | None = None
    try:
        service = get_task_recovery_service(srv)
        cfg = service.get_config()
        is_dry = bool(cfg.get("dry_run_default", False))
        if not is_dry:
            pre_sweep = pre_rotation_sweep(old_tid, clean_pid, service=service)
        scan_res = service.run_scan(
            dry_run=is_dry,
            trigger="post_rotation",
            project_id=clean_pid or None,
            thread_id=old_tid,
            min_age_minutes=0.0,
            rotated_to_override={old_tid: new_tid},
            shift_override=({old_tid: old_shift_int} if old_shift_int is not None else None),
        )
    except Exception as exc:
        return {"ok": False, "count": 0, "updated": [], "error": f"{type(exc).__name__}: {exc}"}

    resurfaced = list(scan_res.get("resurfaced_cards") or [])
    newly_detected = list(scan_res.get("newly_detected") or [])
    auto_filed = list(scan_res.get("auto_filed") or [])
    updated_count = len(resurfaced) + len(newly_detected) + len(auto_filed)

    if updated_count > 0:
        _publish_sse(srv, SSE_SHIFT_ROTATED_EVENT, {
            "old_thread_id": old_tid,
            "new_thread_id": new_tid,
            "old_shift_number": old_shift_int,
            "new_shift_number": new_shift_int,
            "project_id": clean_pid,
            "cwd": clean_cwd,
            "count": updated_count,
            "resurfaced_cards": len(resurfaced),
            "newly_detected": len(newly_detected),
            "auto_filed": len(auto_filed),
            "resurfaced_at": now_iso,
        })
    return {
        "ok": True,
        "count": updated_count,
        "old_thread_id": old_tid,
        "new_thread_id": new_tid,
        "updated": resurfaced or newly_detected,
        "pre_sweep": pre_sweep,
        "scan": scan_res,
        "skipped": False,
    }


def pre_rotation_sweep(
    thread_id: str,
    project_id: str = "",
    *,
    service: TaskRecoveryService | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Zero-token pre-rotation sweep of one thread's commitments and cards.

    Call this right before a shift rotation retires ``thread_id``: every open
    card or obligation bound to the thread that is already tracked by a Bead,
    or superseded by a newer card on the same thread, is cleared in the task
    ledger so the rotation handoff carries only genuine un-Beaded work.

    Idempotent (a second sweep finds nothing left to clear), fail-open (never
    raises; a ledger hiccup degrades to ``ok: False``) and never spends LLM
    tokens. Returns ``{"ok": True, "thread_id", "project_id", "cleared_cards",
    "cleared_commitments", "remaining_unbeaded", "scanned_at", "llm_tokens_used"}``
    where each remaining entry is ``{"id", "kind", "title", "is_card"}``.
    """
    tid = str(thread_id or "").strip()
    pid = str(project_id or "").strip()
    if not tid:
        return {"ok": False, "thread_id": tid, "error": "thread_id is required"}
    try:
        svc = service if service is not None else get_task_recovery_service()
        now_dt = _coerce_dt(now) or _utc_now()
        records = svc._list_commitments(project_id=pid, thread_id=tid, status="all", limit=None)
        card_kinds = _card_kinds()
        siblings = [
            rec for rec in records
            if str(rec.get("kind") or "").strip().lower() in card_kinds
            and str(rec.get("thread_id") or "").strip() == tid
        ]
        cleared_cards = 0
        cleared_commitments = 0
        failed_updates = 0
        remaining_unbeaded: list[dict[str, Any]] = []
        update_fn = None
        module = _task_ledger_module()
        candidate = getattr(module, "update_commitment", None) if module is not None else None
        if callable(candidate):
            update_fn = candidate
        for rec in records:
            if str(rec.get("status") or DROP_STATUS_OPEN).strip().lower() != DROP_STATUS_OPEN:
                # Already resolved/dismissed in the ledger: nothing to hand off.
                continue
            cid = str(rec.get("id") or "").strip()
            if not cid:
                continue
            kind = str(rec.get("kind") or "").strip().lower()
            is_card = kind in card_kinds
            title = str(rec.get("title") or "").strip()
            bead_ids = svc._normalize_bead_values(rec.get("bead_id"), rec.get("bead_ids"))
            if not bead_ids:
                bead_ids = svc._extract_bead_ids(rec.get("resolution"))
            superseded = bool(is_card and _is_card_superseded(rec, siblings))
            if bead_ids or superseded:
                if bead_ids:
                    reason = f"Already tracked as {bead_ids[0]}"
                else:
                    reason = "Superseded by a newer decision on the thread"
                wrote = False
                if update_fn is not None:
                    params: dict[str, Any] = {"status": "resolved", "resolution": reason[:240]}
                    if svc._task_ledger_path is not None:
                        params["path"] = svc._task_ledger_path
                    try:
                        update_fn(cid, **params)
                        wrote = True
                    except Exception:
                        # Fail-open: a ledger write hiccup must never block the
                        # rotation; the next scan re-reconciles the row anyway.
                        failed_updates += 1
                else:
                    failed_updates += 1
                if wrote:
                    if is_card:
                        cleared_cards += 1
                    else:
                        cleared_commitments += 1
                continue
            remaining_unbeaded.append({
                "id": cid,
                "kind": kind,
                "title": title,
                "is_card": is_card,
            })
        return {
            "ok": True,
            "thread_id": tid,
            "project_id": pid,
            "cleared_cards": cleared_cards,
            "cleared_commitments": cleared_commitments,
            "failed_updates": failed_updates,
            "remaining_unbeaded": remaining_unbeaded,
            "scanned_at": iso_z(now_dt),
            "llm_tokens_used": 0,
        }
    except Exception as exc:
        return {"ok": False, "thread_id": tid, "error": f"{type(exc).__name__}: {exc}"}


def get_cockpit_health_counters(
    *,
    project_slug: str | None = None,
    srv: Any = None,
    drops_ledger_path: Any = None,
    drops_summary_path: Any = None,
    config_path: Any = None,
) -> dict[str, Any]:
    """Read-only recovery counters for the Health Cockpit.

    Never scans and never writes: it folds the persisted ledger and summary
    into the KPI block the cockpit renders. ``project_slug`` narrows the rows.
    """
    slug = str(project_slug or "").strip().lower()
    rows = load_drops_ledger(drops_ledger_path)
    if slug:
        rows = [
            row for row in rows
            if str(row.get("project_slug") or "").strip().lower() == slug
            or str(row.get("project_id") or "").strip().lower() == slug
        ]
    cached = load_summary(drops_summary_path)
    intake_count = 0
    try:
        intake_rows = load_intake()
        intake_count = len(intake_rows)
    except Exception:
        intake_rows = []
    if not intake_count:
        try:
            intake_count = int(cached.get("intake_count") or 0)
        except (TypeError, ValueError):
            intake_count = 0

    stalled_p0: list[dict[str, Any]] = []
    if isinstance(cached.get("stalled_p0_beads"), list):
        stalled_p0 = [
            item for item in cached["stalled_p0_beads"]
            if isinstance(item, dict)
            and (
                not slug
                or str(item.get("project_slug") or "").strip().lower() == slug
                or str(item.get("project_id") or "").strip().lower() == slug
            )
        ]

    summary = compute_summary(rows, orphaned_cards=[], stalled_p0_beads=stalled_p0, intake_count=intake_count)
    if not rows and isinstance(cached.get("orphaned_cards"), list):
        summary["orphaned_cards_count"] = len(
            [item for item in cached["orphaned_cards"] if isinstance(item, dict)]
        )

    cfg = load_config(config_path)
    payload = {
        "ok": True,
        "project_slug": slug,
        "enabled": bool(cfg.get("enabled")),
        "cron": str(cfg.get("cron") or ""),
        "interval_minutes": cfg.get("interval_minutes"),
        "dry_run_default": bool(cfg.get("dry_run_default")),
        "auto_file_beads": bool(cfg.get("auto_file_beads")),
        "resurface_cards": bool(cfg.get("resurface_cards")),
        "last_run": get_task_recovery_service(srv).last_run,
    }
    for key in (
        "last_scan_at",
        "dropped_24h",
        "dropped_total",
        "dropped_tasks_total",
        "recovered_total",
        "recovered_tasks_total",
        "recovered_auto",
        "auto_recovered_count",
        "recovering_count",
        "unrecovered",
        "unrecovered_count",
        "active_at_risk_count",
        "orphaned_cards_count",
        "recovery_rate_pct",
        "mean_recovery_min",
        "zero_drop_streak_hours",
        # wp-4y0.25 closure + KPI-separation keys
        "dismissed_count",
        "resolved_count",
        "closed_count",
        "den_open_drops_count",
        "den_pending_cards_count",
        "project_open_drops_count",
        "project_recovery_rate_pct",
        # wp-4y0.54 stalled P0 Beads KPI
        "stalled_p0_count",
    ):
        payload[key] = summary[key]
    payload["open_drops"] = summary["open_drops"]
    payload["project_open_drops"] = summary["project_open_drops"]
    payload["stalled_p0_beads"] = summary["stalled_p0_beads"]
    return payload


# ---------------------------------------------------------------------------
# Thin HTTP handler helpers (delegated from server.py)
# ---------------------------------------------------------------------------


def _status_limit_from_query(query: dict[str, list[str]], default: int = DEFAULT_STATUS_LIMIT) -> int:
    try:
        return int((query.get("limit") or [str(default)])[0])
    except (TypeError, ValueError, IndexError):
        return default


def handle_get_task_recovery(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``GET /api/task-recovery/status`` and ``GET /api/tasks/drops``."""
    if not (path in ("/api/task-recovery/status", "/api/tasks/drops") and len(parts) == 3):
        return False

    caller = handler._require_valid_caller()
    if caller is None:
        return True

    limit = _status_limit_from_query(query)
    want_proj = str((query.get("project_id") or [""])[0] or "").strip()
    want_slug = str((query.get("project_slug") or [""])[0] or "").strip().lower()
    service = get_task_recovery_service(srv)
    is_demo = srv is not None and bool(getattr(srv, "DEMO_MODE", False))
    sched = None if is_demo else _default_scheduler(srv)
    try:
        if path == "/api/task-recovery/status":
            status = service.get_status(
                limit=limit,
                scheduler=sched,
                project_id=want_proj or None,
                project_slug=want_slug or None,
            )
        else:
            status = service.get_status(limit=limit, scheduler=sched)
    except Exception as exc:
        handler._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return True

    if path == "/api/tasks/drops":
        wanted = str((query.get("status") or ["open"])[0] or "open").strip().lower()
        drops = status["recent_drops"]
        if wanted not in ("", "all"):
            drops = [row for row in drops if _row_status(row) == wanted]
        if want_proj:
            drops = [
                row
                for row in drops
                if str(row.get("project_id") or "").strip() == want_proj
                or str(row.get("project_slug") or "").strip().lower() == want_proj.lower()
            ]
        if want_slug:
            drops = [row for row in drops if str(row.get("project_slug") or "").strip().lower() == want_slug]
        out = dict(status)
        out["drops"] = drops
        out["count"] = len(drops)
        handler._json(200, out)
        return True

    handler._json(200, status)
    return True


_ALLOWED_SCAN_PAYLOAD_KEYS = frozenset({"dry_run", "trigger", "project_id", "thread_id", "min_age_minutes"})


def handle_post_task_recovery(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``POST /api/task-recovery/scan`` and ``POST /api/tasks/drops/scan``."""
    is_primary = path == "/api/task-recovery/scan" and len(parts) == 3
    is_alias = path == "/api/tasks/drops/scan" and len(parts) == 4
    if not (is_primary or is_alias):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True

    if payload is not None and not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "scan payload must be a JSON object"})
        return True
    data = payload if isinstance(payload, dict) else {}
    unknown_keys = sorted(set(data.keys()) - _ALLOWED_SCAN_PAYLOAD_KEYS)
    if unknown_keys:
        handler._json(400, {"ok": False, "error": f"unknown scan option(s): {', '.join(unknown_keys)}"})
        return True
    raw_dry = data.get("dry_run")
    if raw_dry is not None and not isinstance(raw_dry, bool):
        handler._json(400, {"ok": False, "error": "dry_run must be a boolean"})
        return True
    dry_run: bool | None = raw_dry
    if caller.get("kind") == "agent" and str(caller.get("tier") or "").strip().lower() in (
        "pup",
        "worker",
        "reviewer",
    ) and dry_run is not True:
        handler._json(
            403,
            {
                "ok": False,
                "code": "pup_forbidden",
                "error": "Pups may only run dry_run=true Task Recovery scans",
            },
        )
        return True
    raw_min_age = data.get("min_age_minutes")
    min_age: float | None = None
    if raw_min_age is not None:
        if isinstance(raw_min_age, bool):
            handler._json(400, {"ok": False, "error": "min_age_minutes must be a number"})
            return True
        try:
            min_age = float(raw_min_age)
        except (TypeError, ValueError):
            handler._json(400, {"ok": False, "error": "min_age_minutes must be a number"})
            return True
        if not _is_finite(min_age) or min_age < 0.0 or min_age > 1440.0:
            handler._json(400, {"ok": False, "error": "min_age_minutes must be between 0 and 1440"})
            return True

    service = get_task_recovery_service(srv)
    try:
        result = service.run_scan(
            dry_run=dry_run,
            trigger=str(data.get("trigger") or "manual").strip() or "manual",
            project_id=str(data.get("project_id") or "").strip() or None,
            thread_id=str(data.get("thread_id") or "").strip() or None,
            min_age_minutes=min_age,
        )
    except Exception as exc:
        handler._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return True

    handler._json(200, result)
    return True


_ALLOWED_DROP_ACTION_PAYLOAD_KEYS = frozenset(
    {"drop_ids", "project_id", "scope", "only_open", "reason", "action"}
)


def _drop_action_access(caller: dict[str, Any]) -> tuple[str, str]:
    """Resolve (forbidden_code, actor_project_id) for drop dismiss/resolve callers.

    Mirrors the dismiss-card fence (wp-4y0.25): Pups are refused, Den Lead (and
    any den-scoped token) is unrestricted, project agents are fenced to their
    own project, humans are unrestricted.
    """
    kind = str(caller.get("kind") or "").strip()
    if kind == "human":
        return ("", "")
    if kind != "agent":
        return ("unauthenticated", "")
    tier = str(caller.get("tier") or "").strip().lower()
    if tier in ("pup", "worker", "reviewer"):
        return ("pup_forbidden", "")
    if tier == "den_lead" or str(caller.get("scope") or "").strip().lower() == "den":
        return ("", "")
    return ("", str(caller.get("project_id") or "").strip())


def handle_post_drop_actions(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle the den Audit Drawer drop endpoints (wp-4y0.25).

    POST routes (aliases under /api/tasks/drops/...):
    ``/api/task-recovery/drops/<drop_id>/dismiss``,
    ``/api/task-recovery/drops/<drop_id>/resolve`` and
    ``/api/task-recovery/drops/bulk-dismiss``.
    """
    base = parts[1] if len(parts) >= 2 else ""
    if base not in ("task-recovery", "tasks") or len(parts) < 4 or parts[2] != "drops":
        return False
    is_bulk = len(parts) == 4 and parts[3] == "bulk-dismiss"
    is_single = len(parts) == 5 and parts[4] in ("dismiss", "resolve")
    if not (is_bulk or is_single):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True

    forbidden_code, actor_project_id = _drop_action_access(caller)
    if forbidden_code:
        if forbidden_code == "unauthenticated":
            handler._json(401, {
                "ok": False,
                "code": "human_auth_required",
                "error": "Human session token or authenticated agent Bearer token required",
            })
        elif forbidden_code == "pup_forbidden":
            handler._json(403, {
                "ok": False,
                "code": "pup_forbidden",
                "error": "Pups may not dismiss or resolve Task Recovery drops",
            })
        else:
            handler._json(403, {"ok": False, "code": forbidden_code, "error": "access denied"})
        return True
    if payload is not None and not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "drop action payload must be a JSON object"})
        return True
    data = payload if isinstance(payload, dict) else {}
    unknown_keys = sorted(set(data.keys()) - _ALLOWED_DROP_ACTION_PAYLOAD_KEYS)
    if unknown_keys:
        handler._json(400, {
            "ok": False,
            "error": "unknown drop action option(s): " + ", ".join(unknown_keys),
        })
        return True

    raw_reason = data.get("reason")
    if raw_reason is not None and not isinstance(raw_reason, str):
        handler._json(400, {"ok": False, "error": "reason must be a string"})
        return True
    reason = str(raw_reason or "").strip()

    raw_action = data.get("action")
    if raw_action is not None and (
        not isinstance(raw_action, str) or raw_action.strip().lower() not in ("dismiss", "resolve")
    ):
        handler._json(400, {"ok": False, "error": "action must be dismiss or resolve"})
        return True

    raw_only_open = data.get("only_open")
    if raw_only_open is not None and not isinstance(raw_only_open, bool):
        handler._json(400, {"ok": False, "error": "only_open must be a boolean"})
        return True
    only_open = True if raw_only_open is None else raw_only_open

    raw_ids = data.get("drop_ids")
    drop_ids: list[str] = []
    if raw_ids is not None:
        if not isinstance(raw_ids, list):
            handler._json(400, {"ok": False, "error": "drop_ids must be a list"})
            return True
        for item in raw_ids:
            if not isinstance(item, str) or not item.strip():
                handler._json(400, {"ok": False, "error": "drop_ids entries must be non-empty strings"})
                return True
            drop_ids.append(item.strip())
        if len(drop_ids) > MAX_BULK_DROP_IDS:
            handler._json(400, {
                "ok": False,
                "error": "drop_ids may not exceed " + str(MAX_BULK_DROP_IDS) + " entries",
            })
            return True
    scope_pid = str(data.get("project_id") or data.get("scope") or "").strip()
    if is_bulk and not drop_ids and not scope_pid:
        # single routes take the drop id from the path; only bulk needs a target
        handler._json(400, {"ok": False, "error": "drop_ids or project_id is required"})
        return True
    service = get_task_recovery_service(srv)
    if actor_project_id and scope_pid:
        allowed_scopes = {actor_project_id.lower()}
        try:
            for proj in service._list_projects():
                if str(proj.get("id") or "").strip().lower() == actor_project_id.lower():
                    slug_v = str(proj.get("slug") or "").strip().lower()
                    if slug_v:
                        allowed_scopes.add(slug_v)
                    break
        except Exception:
            pass
        if scope_pid.lower() not in allowed_scopes:
            handler._json(403, {
                "ok": False,
                "code": "cross_project_denied",
                "error": "project agents may only act on their own project (got "
                         + scope_pid + ", expected " + actor_project_id + ")",
            })
            return True
    if is_single:
        action = "resolve" if parts[4] == "resolve" else "dismiss"
    else:
        action = str(raw_action or "dismiss").strip().lower()

    try:
        if is_single:
            target_id = parts[3]
            if action == "resolve":
                result = service.resolve_drop(
                    target_id, reason=reason, actor_project_id=actor_project_id or None
                )
            else:
                result = service.dismiss_drop(
                    target_id, reason=reason, actor_project_id=actor_project_id or None
                )
        else:
            result = service.dismiss_drops(
                drop_ids=drop_ids or None,
                project_id=scope_pid or None,
                only_open=only_open,
                reason=reason,
                action=action,
                actor_project_id=actor_project_id or None,
            )
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True
    except Exception as exc:
        handler._json(500, {"ok": False, "error": type(exc).__name__ + ": " + str(exc)})
        return True

    code = str(result.get("code") or "")
    if code == "not_found":
        handler._json(404, result)
    elif code == "cross_project_denied":
        handler._json(403, result)
    elif code == "already_recovered":
        handler._json(409, result)
    else:
        handler._json(200, result)
    return True


def handle_patch_task_recovery(
    handler: Any,
    path: str,
    parts: list[str],
    payload: dict[str, Any],
    *,
    srv: Any = None,
) -> bool:
    """Handle ``PATCH /api/task-recovery/config``."""
    if not (path == "/api/task-recovery/config" and len(parts) == 3):
        return False

    if srv is not None and bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "error": "demo_mode"})
        return True

    caller = handler._require_valid_caller()
    if caller is None:
        return True
    if caller.get("kind") == "agent" and str(caller.get("tier") or "").strip().lower() in (
        "pup",
        "worker",
        "reviewer",
    ):
        handler._json(
            403,
            {
                "ok": False,
                "code": "pup_forbidden",
                "error": "Pups may not modify Task Recovery watchdog configuration",
            },
        )
        return True

    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "config updates must be a JSON object"})
        return True

    service = get_task_recovery_service(srv)
    sched = _default_scheduler(srv)
    try:
        cfg = service.update_config(payload, scheduler=sched)
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True
    except Exception as exc:
        handler._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return True

    handler._json(200, {"ok": True, "config": cfg, "schedule": service._schedule_info(sched)})
    return True


__all__ = [
    "DEFAULT_INTAKE_PATH",
    "DEFAULT_DROPS_LEDGER_PATH",
    "DEFAULT_DROPS_SUMMARY_PATH",
    "DEFAULT_RECOVERY_CONFIG_PATH",
    "DEFAULT_RECOVERY_CONFIG",
    "INTAKE_PATH_ENV",
    "DROPS_LEDGER_PATH_ENV",
    "DROPS_SUMMARY_PATH_ENV",
    "RECOVERY_CONFIG_PATH_ENV",
    "TASK_RECOVERY_SCHEDULE_ID",
    "TASK_RECOVERY_SCHEDULE_NAME",
    "TASK_RECOVERY_ACTION_TYPE",
    "WORK_KINDS",
    "IGNORE_SUBJ_PREFIXES",
    "IGNORE_SUBJ_CONTAINS",
    "OPERATIONAL_NOISE_PREFIXES",
    "OPERATIONAL_NOISE_CONTAINS",
    "AUTO_FILE_TITLE_PREFIX",
    "AUTO_FILE_LABELS",
    "resolve_intake_path",
    "resolve_drops_ledger_path",
    "resolve_drops_summary_path",
    "resolve_recovery_config_path",
    "normalize_config",
    "validate_config_updates",
    "derive_cron_from_interval",
    "load_config",
    "save_config",
    "load_drops_ledger",
    "save_drops_ledger",
    "load_intake",
    "save_intake",
    "record_intake",
    "load_summary",
    "save_summary",
    "compute_summary",
    "TaskRecoveryService",
    "get_task_recovery_service",
    "_reset_task_recovery_state",
    "ensure_task_recovery_schedule",
    "sync_task_recovery_schedule",
    "on_thread_rotated",
    "pre_rotation_sweep",
    "get_cockpit_health_counters",
    "handle_get_task_recovery",
    "handle_post_task_recovery",
    "handle_patch_task_recovery",
    "handle_post_drop_actions",
    "DROP_STATUS_DISMISSED",
    "DROP_STATUS_RESOLVED",
    "CLOSED_DROP_STATUSES",
    "MAX_BULK_DROP_IDS",
    "CAUSE_BRIDGE_UNREAD_STALE",
    "SSE_BRIDGE_UNREAD_STALE_EVENT",
    "SSE_STALLED_P0_EVENT",
]
