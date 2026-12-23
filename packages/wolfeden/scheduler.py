#!/usr/bin/env python3
"""Built-in cron scheduler with zero-token pre-flight watchers for WolfeDen.

Runs recurring tasks decoupled from live chat sessions. Supports standard
5-field cron expressions in pure Python stdlib (no external deps) and optional
zero-token ``check_cmd`` shell scripts that only wake an agent/Pup when a
condition triggers (non-zero exit or non-empty output).

Stdlib-only. Never reads .env or credential files.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

DEFAULT_SCHEDULES_PATH = pathlib.Path.home() / ".claude" / "wolfeden-schedules.json"
DEFAULT_SCHEDULE_LOGS_DIR = pathlib.Path.home() / ".claude" / "wolfeden-schedule-logs"
MAX_RUN_HISTORY = 25
ALLOWED_TRIGGER_ON = ("nonzero", "output", "always")
ALLOWED_ACTION_TYPES = ("run_pup", "command", "reply_thread", "janitor", "task_recovery")

CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 9 * * *",
    "@weekly": "0 9 * * 1",
    "@every_10m": "*/10 * * * *",
    "@every_15m": "*/15 * * * *",
    "@every_30m": "*/30 * * * *",
}

SCHEDULE_PRESETS = [
    {
        "key": "incident-watch",
        "name": "Incident Watch (Zero-Token)",
        "description": "Runs a local health/alert check script every 10 minutes; wakes a Pup only on non-zero exit.",
        "cron": "*/10 * * * *",
        "check_cmd": "python -c \"import sys; sys.exit(0)\"",
        "trigger_on": "nonzero",
        "action_type": "run_pup",
        "model": "deepseek",
        "prompt": "Alert watcher triggered. Investigate this output and summarize root cause + next steps:\n\n{check_output}",
    },
    {
        "key": "morning-briefing",
        "name": "Morning Repo Briefing",
        "description": "Daily 8:30 AM summary of recent commits, open PRs, and failing checks.",
        "cron": "30 8 * * 1-5",
        "check_cmd": "",
        "trigger_on": "always",
        "action_type": "run_pup",
        "model": "deepseek",
        "prompt": "Prepare a crisp morning engineering briefing: git log since yesterday, open PRs, and any test or lint issues.",
    },
    {
        "key": "nightly-audit",
        "name": "Nightly Test & Lint Watch",
        "description": "Runs your test suite nightly at 2:00 AM; wakes a builder only if tests fail.",
        "cron": "0 2 * * *",
        "check_cmd": "python -m unittest discover -s tests",
        "trigger_on": "nonzero",
        "action_type": "run_pup",
        "model": "glm",
        "prompt": "Nightly tests failed. Diagnose the failure output below and propose a minimal fix:\n\n{check_output}",
    },
]


def default_schedules_path() -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_SCHEDULES_FILE", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_SCHEDULES_PATH


def default_schedule_logs_dir(store_path: pathlib.Path | None = None) -> pathlib.Path:
    """Resolve the sidecar run-log directory, isolated next to a custom store."""
    override = os.environ.get("WOLFEPACK_SCHEDULE_LOGS_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if store_path is not None:
        store = pathlib.Path(store_path)
        if store != DEFAULT_SCHEDULES_PATH:
            return store.parent / f"{store.stem}-logs"
    return DEFAULT_SCHEDULE_LOGS_DIR


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _atomic_write_json(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
    os.replace(tmp, path)


def _is_ascii_digits(val: str) -> bool:
    return bool(val) and val.isascii() and val.isdigit()


def _format_step_span_error(step: int, min_val: int, max_val: int, field_name: str) -> str:
    label = field_name or f"field ({min_val}-{max_val})"
    if field_name == "minute" or (min_val == 0 and max_val == 59):
        if step == 60:
            suggestion = "use '0 * * * *' for every hour"
        elif step > 60 and step % 60 == 0 and (step // 60) <= 23:
            hrs = step // 60
            suggestion = f"use the hour field instead (e.g. '0 */{hrs} * * *' for every {hrs} hours)"
        else:
            suggestion = "use the hour field instead (e.g. '0 */3 * * *' for every 3 hours)"
        return f"Invalid cron step '/{step}' in minute field (0-59): step exceeds field span; {suggestion}."
    if field_name == "hour" or (min_val == 0 and max_val == 23):
        return (
            f"Invalid cron step '/{step}' in hour field (0-23): step exceeds field span; "
            "use the day-of-month or day-of-week field instead (e.g. '0 9 */2 * *')."
        )
    return (
        f"Invalid cron step '/{step}' in {label} field ({min_val}-{max_val}): "
        f"step must be <= {max_val - min_val}."
    )


def _parse_cron_field(
    field: str,
    min_val: int,
    max_val: int,
    *,
    allow_seven_as_zero: bool = False,
    field_name: str = "",
) -> set[int]:
    field = (field or "").strip()
    if not field:
        raise ValueError("Empty cron field")
    field_span = max_val - min_val
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Empty list item in cron field {field!r}")
        has_step = "/" in part
        step = 1
        if has_step:
            base, step_s = part.split("/", 1)
            if not _is_ascii_digits(step_s) or int(step_s) <= 0:
                raise ValueError(f"Invalid step {step_s!r} in cron field {field!r}")
            step = int(step_s)
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_a, s_b = base.split("-", 1)
            if not (_is_ascii_digits(s_a) and _is_ascii_digits(s_b)):
                raise ValueError(f"Invalid range {base!r} in cron field {field!r}")
            start, end = int(s_a), int(s_b)
        else:
            if not _is_ascii_digits(base):
                raise ValueError(f"Invalid token {base!r} in cron field {field!r}")
            start = end = int(base)

        if allow_seven_as_zero and start == 7 and end == 7:
            start = end = 0
        upper_bound = 7 if allow_seven_as_zero else max_val
        if start < min_val or end > upper_bound or start > end:
            raise ValueError(f"Out-of-range value {base!r} for bounds {min_val}-{max_val}")

        if has_step:
            if step > field_span:
                raise ValueError(_format_step_span_error(step, min_val, max_val, field_name))
            if "-" in base and end > start and step > (end - start):
                label = field_name or f"field ({min_val}-{max_val})"
                raise ValueError(
                    f"Invalid cron step '/{step}' for range {base!r} in {label} field: "
                    f"step exceeds range span ({end - start})."
                )
            if base != "*" and "-" not in base and step > 1:
                label = field_name or f"field ({min_val}-{max_val})"
                raise ValueError(
                    f"Invalid cron step '/{step}' on single value {base!r} in {label} field: "
                    f"use a range (e.g. '{base}-{max_val}/{step}') or '*/{step}'."
                )

        for v in range(start, end + 1, step):
            if allow_seven_as_zero and v == 7:
                values.add(0)
            else:
                values.add(v)

    if not values:
        raise ValueError(f"Cron field {field!r} matched no values")
    return values


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Parse a 5-field cron expression (min hour dom month dow) or @alias."""
    raw = (expr or "").strip()
    raw = CRON_ALIASES.get(raw.lower(), raw)
    parts = raw.split()
    if len(parts) != 5:
        raise ValueError(
            f"Cron expression must have 5 fields (min hour dom month dow), got {len(parts)}: {expr!r}"
        )
    minutes = _parse_cron_field(parts[0], 0, 59, field_name="minute")
    hours = _parse_cron_field(parts[1], 0, 23, field_name="hour")
    doms = _parse_cron_field(parts[2], 1, 31, field_name="day-of-month")
    months = _parse_cron_field(parts[3], 1, 12, field_name="month")
    dows = _parse_cron_field(parts[4], 0, 6, allow_seven_as_zero=True, field_name="day-of-week")
    return minutes, hours, doms, months, dows


def _validate_cwd(cwd: Any) -> str:
    raw = str(cwd or "").strip()
    if not raw:
        return ""
    try:
        target = pathlib.Path(raw).expanduser()
        exists = target.is_dir()
    except OSError:
        exists = False
    if not exists:
        raise ValueError(
            f"Working directory (cwd) does not exist or is not a directory: {raw!r}"
        )
    return str(target)


def cron_matches(expr: str, dt: datetime.datetime) -> bool:
    """Return True if local datetime ``dt`` matches the 5-field cron expression."""
    minutes, hours, doms, months, dows = parse_cron(expr)
    # Standard POSIX cron: 0=Sunday .. 6=Saturday. Python weekday(): 0=Monday .. 6=Sunday.
    cron_dow = (dt.weekday() + 1) % 7
    return (
        dt.minute in minutes
        and dt.hour in hours
        and dt.day in doms
        and dt.month in months
        and cron_dow in dows
    )


def next_run_iso(expr: str, after: datetime.datetime | None = None, *, max_lookahead_days: int = 32) -> str | None:
    """Compute the next local run timestamp (ISO-8601) for a valid cron expression."""
    try:
        minutes, hours, doms, months, dows = parse_cron(expr)
    except ValueError:
        return None
    cur = (after or datetime.datetime.now()).replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    end = cur + datetime.timedelta(days=max_lookahead_days)
    while cur <= end:
        if cur.month not in months:
            # Jump to first day of next month
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        cron_dow = (cur.weekday() + 1) % 7
        if cur.day not in doms or cron_dow not in dows:
            cur = (cur + datetime.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + datetime.timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute in minutes:
            return cur.isoformat(timespec="minutes")
        cur += datetime.timedelta(minutes=1)
    return None


def _safe_id(val: str) -> str:
    raw = str(val or "").strip()
    if not raw or len(raw) > 80 or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        raise ValueError("Invalid schedule id")
    return raw


def _safe_run_id(val: str) -> str:
    raw = str(val or "").strip()
    if not raw or len(raw) > 80 or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        raise ValueError("Invalid run id")
    return raw


def _clip_text(val: Any, max_chars: int, *, keep_tail: bool = False) -> str:
    """Bound a captured stdout/stderr blob, optionally keeping the trailing tail."""
    s = "" if val is None else str(val)
    if len(s) <= max_chars:
        return s
    marker_chars = 15
    if max_chars <= 20:
        return s[-max_chars:]
    if keep_tail:
        return "...(truncated)\n" + s[-(max_chars - marker_chars):]
    return s[: max_chars - marker_chars] + "\n...(truncated)"


def _build_run_reason(
    status: str,
    *,
    trigger_on: str = "",
    check_cmd: str = "",
    check_returncode: Any = None,
    error: str = "",
    summary: str = "",
    action_type: str = "",
) -> str:
    """One plain-English sentence explaining why a run ended the way it did."""
    if status == "skipped_zero_token":
        if action_type == "task_recovery":
            return "Zero-token task recovery scan clean (0 unrecovered drops); 0 LLM tokens spent."
        if trigger_on == "output":
            return "Pre-flight check produced no output; skipped LLM run so 0 tokens were spent."
        return "Pre-flight check exited 0 (clean); skipped LLM run so 0 tokens were spent."
    if status == "paused_draining":
        return "Paused because WolfeDen is draining for a Pulse restart."
    if status == "ok":
        if action_type == "task_recovery":
            return "Zero-token task recovery scan completed (0 LLM tokens spent)."
        if check_cmd:
            if trigger_on == "nonzero":
                return f"Pre-flight check exited {check_returncode}; triggered action completed successfully."
            if trigger_on == "output":
                return "Pre-flight check produced output; triggered action completed successfully."
            return "Pre-flight check ran (always trigger); action completed successfully."
        return "Schedule ran as configured; action completed successfully."
    return f"Schedule run failed: {(error or summary or 'unknown error')[:240]}"


def _run_shell_cmd(cmd: str, cwd: str, timeout_sec: int = 30) -> dict[str, Any]:
    started = time.monotonic()
    work_dir: str | None = None
    if cwd:
        try:
            expanded = pathlib.Path(cwd).expanduser()
            if expanded.is_dir():
                work_dir = str(expanded)
        except OSError:
            work_dir = None
    try:
        run_kw: dict[str, Any] = {
            "cwd": work_dir,
            "capture_output": True,
            "text": True,
            "timeout": max(1, min(int(timeout_sec or 30), 600)),
        }
        if os.name == "nt":
            # shell=True spawns cmd.exe: never let it flash a window.
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(cmd, shell=True, **run_kw)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        combined = "\n".join(p for p in (out, err) if p).strip()
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": _clip_text(out, 16_000, keep_tail=True),
            "stderr": _clip_text(err, 8_000, keep_tail=True),
            # Keep the tail so a trailing traceback survives the clip.
            "output": _clip_text(combined, 20_000, keep_tail=True),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": f"Command timed out after {timeout_sec}s",
            "output": f"Command timed out after {timeout_sec}s",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "timed_out": True,
        }
    except Exception as exc:
        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": str(exc),
            "output": str(exc),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "timed_out": False,
        }


class CronScheduler:
    """Thread-safe persistent cron scheduler with zero-token pre-flight checks."""

    def __init__(
        self,
        store_path: pathlib.Path | str | None = None,
        *,
        action_runner: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        janitor_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        task_recovery_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        session_resolver: Callable[[str], str] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        is_draining: Callable[[], bool] | None = None,
        tick_seconds: float = 15.0,
        logs_dir: pathlib.Path | str | None = None,
    ):
        self.store_path = pathlib.Path(store_path) if store_path else default_schedules_path()
        self.logs_dir = pathlib.Path(logs_dir) if logs_dir else default_schedule_logs_dir(self.store_path)
        self.action_runner = action_runner
        self.janitor_runner = janitor_runner
        self.task_recovery_runner = task_recovery_runner
        self.session_resolver = session_resolver
        self.on_event = on_event
        self.is_draining = is_draining
        self.tick_seconds = max(1.0, float(tick_seconds))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._in_flight: set[str] = set()

    def _load_all(self) -> list[dict[str, Any]]:
        if not self.store_path.is_file():
            return []
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("schedules"), list):
                return [x for x in raw["schedules"] if isinstance(x, dict)]
            if isinstance(raw, list):
                return [x for x in raw if isinstance(x, dict)]
        except (OSError, ValueError):
            pass
        return []

    def _save_all(self, schedules: list[dict[str, Any]]) -> None:
        _atomic_write_json(self.store_path, {"version": 1, "schedules": schedules})

    def _enrich(self, item: dict[str, Any]) -> dict[str, Any]:
        out = dict(item)
        out["next_run_at"] = next_run_iso(out.get("cron", "")) if out.get("enabled", True) else None
        out["running"] = out.get("id") in self._in_flight
        out["has_zero_token_check"] = (
            bool((out.get("check_cmd") or "").strip())
            or out.get("action_type") == "task_recovery"
        )
        return out

    # -- sidecar run logs -----------------------------------------------------

    def _run_log_path(self, schedule_id: str, run_id: str) -> pathlib.Path:
        """Resolve ``<logs_dir>/<sid>/<rid>.json``, refusing anything outside it."""
        sid = _safe_id(schedule_id)
        rid = _safe_run_id(run_id)
        path = self.logs_dir / sid / f"{rid}.json"
        base = self.logs_dir.resolve()
        try:
            resolved = path.resolve()
        except OSError as exc:  # pragma: no cover - OS-level path failure
            raise ValueError("Invalid run log path") from exc
        if resolved != base and base not in resolved.parents:
            raise ValueError("Invalid run log path")
        return path

    def _write_run_log(self, schedule_id: str, run_id: str, run_log: dict[str, Any]) -> None:
        _atomic_write_json(self._run_log_path(schedule_id, run_id), run_log)

    def _prune_run_logs(self, schedule_id: str, kept_ids: set[str]) -> None:
        """Drop sidecar files whose run fell off the slim history list."""
        try:
            sid = _safe_id(schedule_id)
            run_dir = self.logs_dir / sid
            base = self.logs_dir.resolve()
            if base not in run_dir.resolve().parents:
                return
            if not run_dir.is_dir():
                return
            for p in run_dir.glob("*.json"):
                if p.stem not in kept_ids:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        except (ValueError, OSError):
            pass

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._load_all()
            return [self._enrich(it) for it in items]

    def get_schedule(self, schedule_id: str) -> dict[str, Any]:
        sid = _safe_id(schedule_id)
        with self._lock:
            for it in self._load_all():
                if it.get("id") == sid:
                    return self._enrich(it)
        raise LookupError(f"Schedule {sid} not found")

    def _resolve_target_session_id(self, raw_target: Any) -> str:
        target_sid = str(raw_target or "").strip()
        if not target_sid:
            raise ValueError("target_session_id is required for reply_thread schedules.")
        if self.session_resolver is not None:
            resolved = str(self.session_resolver(target_sid) or "").strip()
            if not resolved:
                raise ValueError(
                    f"Target session {target_sid!r} could not be resolved to a valid WolfeDen thread."
                )
            return resolved
        return target_sid

    def create_schedule(self, payload: dict[str, Any], *, validate_cwd: bool = True) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Schedule name is required.")
        cron_expr = str(payload.get("cron") or "").strip()
        parse_cron(cron_expr)  # validates syntax

        trigger_on = str(payload.get("trigger_on") or "nonzero").strip().lower()
        if trigger_on not in ALLOWED_TRIGGER_ON:
            raise ValueError(f"trigger_on must be one of {ALLOWED_TRIGGER_ON}")

        action_type = str(payload.get("action_type") or "run_pup").strip().lower()
        if action_type not in ALLOWED_ACTION_TYPES:
            raise ValueError(f"action_type must be one of {ALLOWED_ACTION_TYPES}")

        prompt = str(payload.get("prompt") or "").strip()
        action_cmd = str(payload.get("action_cmd") or "").strip()
        if action_type in ("run_pup", "reply_thread") and not prompt:
            raise ValueError("prompt is required for run_pup and reply_thread schedules.")
        if action_type == "command" and not action_cmd:
            raise ValueError("action_cmd is required for command schedules.")

        cwd_val = str(payload.get("cwd") or "").strip()
        if validate_cwd:
            cwd_val = _validate_cwd(cwd_val)

        target_sid = str(payload.get("target_session_id") or "").strip()
        if action_type == "reply_thread":
            target_sid = self._resolve_target_session_id(target_sid)

        now = _utc_now_iso()
        rec: dict[str, Any] = {
            "id": f"sched-{uuid.uuid4().hex[:10]}",
            "name": name[:120],
            "cron": CRON_ALIASES.get(cron_expr.lower(), cron_expr),
            "enabled": bool(payload.get("enabled", True)),
            "builtin": bool(payload.get("builtin", False)),
            "cwd": cwd_val,
            "check_cmd": str(payload.get("check_cmd") or "").strip(),
            "trigger_on": trigger_on,
            "action_type": action_type,
            "model": str(payload.get("model") or "deepseek").strip(),
            "prompt": prompt,
            "action_cmd": action_cmd,
            "target_session_id": target_sid,
            "timeout_sec": max(5, min(int(payload.get("timeout_sec") or 60), 600)),
            "created_at": now,
            "updated_at": now,
            "last_run_at": None,
            "last_status": None,
            "last_summary": "",
            "last_minute_key": "",
            "zero_token_skips": 0,
            "triggered_runs": 0,
            "runs": [],
        }

        with self._lock:
            items = self._load_all()
            items.insert(0, rec)
            self._save_all(items)
            return self._enrich(rec)

    def ensure_builtin_schedule(self, schedule_id: str, defaults: dict[str, Any]) -> dict[str, Any]:
        sid = _safe_id(schedule_id)
        with self._lock:
            items = self._load_all()
            for it in items:
                if it.get("id") == sid:
                    if not it.get("builtin"):
                        it["builtin"] = True
                        self._save_all(items)
                    return self._enrich(it)
            cron_expr = str(defaults.get("cron") or "15 */6 * * *").strip()
            parse_cron(cron_expr)
            action_type = str(defaults.get("action_type") or "janitor").strip().lower()
            if action_type not in ALLOWED_ACTION_TYPES:
                raise ValueError(f"action_type must be one of {ALLOWED_ACTION_TYPES}")
            trigger_on = str(defaults.get("trigger_on") or "always").strip().lower()
            if trigger_on not in ALLOWED_TRIGGER_ON:
                raise ValueError(f"trigger_on must be one of {ALLOWED_TRIGGER_ON}")
            now = _utc_now_iso()
            rec: dict[str, Any] = {
                "id": sid,
                "name": str(defaults.get("name") or "Built-in Schedule").strip()[:120],
                "cron": CRON_ALIASES.get(cron_expr.lower(), cron_expr),
                "enabled": bool(defaults.get("enabled", False)),
                "builtin": True,
                "cwd": str(defaults.get("cwd") or "").strip(),
                "check_cmd": str(defaults.get("check_cmd") or "").strip(),
                "trigger_on": trigger_on,
                "action_type": action_type,
                "model": str(defaults.get("model") or "").strip(),
                "prompt": str(defaults.get("prompt") or "").strip(),
                "action_cmd": str(defaults.get("action_cmd") or "").strip(),
                "target_session_id": str(defaults.get("target_session_id") or "").strip(),
                "timeout_sec": max(5, min(int(defaults.get("timeout_sec") or 60), 600)),
                "created_at": now,
                "updated_at": now,
                "last_run_at": None,
                "last_status": None,
                "last_summary": "",
                "last_minute_key": "",
                "zero_token_skips": 0,
                "triggered_runs": 0,
                "runs": [],
            }
            items.append(rec)
            self._save_all(items)
            return self._enrich(rec)

    def update_schedule(
        self,
        schedule_id: str,
        payload: dict[str, Any],
        *,
        validate_cwd: bool = True,
    ) -> dict[str, Any]:
        sid = _safe_id(schedule_id)
        # Validate payload fields and resolve target_session_id OUTSIDE self._lock
        # so slow session/filesystem lookups never block the scheduler tick loop.
        pre_name: str | None = None
        if "name" in payload:
            n = str(payload["name"] or "").strip()
            if not n:
                raise ValueError("Schedule name cannot be empty.")
            pre_name = n[:120]
        pre_cron: str | None = None
        if "cron" in payload:
            c = str(payload["cron"] or "").strip()
            parse_cron(c)
            pre_cron = CRON_ALIASES.get(c.lower(), c)
        pre_cwd: str | None = None
        if "cwd" in payload:
            cwd_val = str(payload["cwd"] or "").strip()
            if validate_cwd:
                cwd_val = _validate_cwd(cwd_val)
            pre_cwd = cwd_val
        pre_trigger_on: str | None = None
        if "trigger_on" in payload:
            t = str(payload["trigger_on"] or "").strip().lower()
            if t not in ALLOWED_TRIGGER_ON:
                raise ValueError(f"trigger_on must be one of {ALLOWED_TRIGGER_ON}")
            pre_trigger_on = t
        pre_action_type: str | None = None
        if "action_type" in payload:
            a = str(payload["action_type"] or "").strip().lower()
            if a not in ALLOWED_ACTION_TYPES:
                raise ValueError(f"action_type must be one of {ALLOWED_ACTION_TYPES}")
            pre_action_type = a

        # Snapshot current action_type/target_session_id under lock, then resolve outside lock.
        with self._lock:
            snap = None
            for it in self._load_all():
                if it.get("id") == sid:
                    snap = dict(it)
                    break
            if snap is None:
                raise LookupError(f"Schedule {sid} not found")

        eff_action_type = (
            pre_action_type
            if pre_action_type is not None
            else str(snap.get("action_type") or "run_pup").strip().lower()
        )
        resolved_target_sid: str | None = None
        if eff_action_type == "reply_thread" and (
            "target_session_id" in payload or "action_type" in payload
        ):
            raw_target = (
                payload["target_session_id"]
                if "target_session_id" in payload
                else snap.get("target_session_id")
            )
            resolved_target_sid = self._resolve_target_session_id(raw_target)

        with self._lock:
            items = self._load_all()
            target = None
            for it in items:
                if it.get("id") == sid:
                    target = it
                    break
            if target is None:
                raise LookupError(f"Schedule {sid} not found")

            updated = dict(target)
            if pre_name is not None:
                updated["name"] = pre_name
            if pre_cron is not None:
                updated["cron"] = pre_cron
            if "enabled" in payload:
                updated["enabled"] = bool(payload["enabled"])
            if pre_cwd is not None:
                updated["cwd"] = pre_cwd
            if "check_cmd" in payload:
                updated["check_cmd"] = str(payload["check_cmd"] or "").strip()
            if pre_trigger_on is not None:
                updated["trigger_on"] = pre_trigger_on
            if pre_action_type is not None:
                updated["action_type"] = pre_action_type
            if "model" in payload:
                updated["model"] = str(payload["model"] or "deepseek").strip()
            if "prompt" in payload:
                updated["prompt"] = str(payload["prompt"] or "").strip()
            if "action_cmd" in payload:
                updated["action_cmd"] = str(payload["action_cmd"] or "").strip()
            if resolved_target_sid is not None:
                updated["target_session_id"] = resolved_target_sid
            elif "target_session_id" in payload:
                updated["target_session_id"] = str(payload["target_session_id"] or "").strip()
            if "timeout_sec" in payload:
                updated["timeout_sec"] = max(5, min(int(payload["timeout_sec"] or 60), 600))

            updated["updated_at"] = _utc_now_iso()
            target.clear()
            target.update(updated)
            self._save_all(items)
            return self._enrich(target)

    def delete_schedule(self, schedule_id: str) -> bool:
        sid = _safe_id(schedule_id)
        with self._lock:
            items = self._load_all()
            target = None
            for it in items:
                if it.get("id") == sid:
                    target = it
                    break
            if target is None:
                raise LookupError(f"Schedule {sid} not found")
            if target.get("builtin"):
                raise ValueError("Built-in schedule cannot be deleted; disable it instead.")
            kept = [it for it in items if it.get("id") != sid]
            self._save_all(kept)
        # Sidecar logs outlive the schedule unless removed here.
        try:
            run_dir = self.logs_dir / sid
            base = self.logs_dir.resolve()
            if base in run_dir.resolve().parents:
                shutil.rmtree(run_dir, ignore_errors=True)
        except OSError:
            pass
        return True

    def absorb_legacy_schedule(
        self,
        builtin_id: str,
        legacy_id: str,
        *,
        carry_enabled: bool = False,
    ) -> dict[str, Any]:
        """Reconcile a legacy custom duplicate into built-in ``builtin_id``.

        One-shot migration helper (wp-4y0.43), idempotent by design: the
        legacy run history is merged into the built-in (deduplicated by
        ``run_id``, newest first, capped at ``MAX_RUN_HISTORY``), run counters
        are summed, the sidecar run logs move under the built-in's directory,
        and the legacy record is removed so the cadence can never fire twice.

        ``carry_enabled=True`` lets a *fresh* built-in (never run, empty
        history) inherit the legacy record's ``enabled`` state — the operative
        choice a user made when the custom copy was the live schedule. A
        built-in that already ran keeps its own ``enabled`` state.

        A second call for the same pair is a no-op report (``removed: False``).
        """
        sid = _safe_id(builtin_id)
        lid = _safe_id(legacy_id)
        with self._lock:
            items = self._load_all()
            builtin = next((it for it in items if it.get("id") == sid), None)
            legacy = next((it for it in items if it.get("id") == lid), None)
            if builtin is None or not builtin.get("builtin"):
                raise LookupError(f"Built-in schedule {sid} not found")
            if legacy is None:
                return {
                    "builtin_id": sid,
                    "legacy_id": lid,
                    "legacy_found": False,
                    "removed": False,
                    "merged_runs": 0,
                    "moved_run_logs": 0,
                    "enabled_carried": None,
                }
            if legacy.get("builtin") or lid == sid:
                raise ValueError("Only a custom legacy duplicate can be absorbed")

            b_runs = [r for r in (builtin.get("runs") or []) if isinstance(r, dict)]
            l_runs = [r for r in (legacy.get("runs") or []) if isinstance(r, dict)]
            fresh = not b_runs and builtin.get("last_run_at") is None
            seen = {str(r.get("run_id")) for r in b_runs if r.get("run_id")}
            merged = 0
            for r in l_runs:
                rid = str(r.get("run_id") or "")
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                b_runs.append(r)
                merged += 1
            b_runs.sort(
                key=lambda r: str(r.get("finished_at") or r.get("started_at") or ""),
                reverse=True,
            )
            builtin["runs"] = b_runs[:MAX_RUN_HISTORY]
            builtin["zero_token_skips"] = int(builtin.get("zero_token_skips") or 0) + int(
                legacy.get("zero_token_skips") or 0
            )
            builtin["triggered_runs"] = int(builtin.get("triggered_runs") or 0) + int(
                legacy.get("triggered_runs") or 0
            )
            enabled_carried: bool | None = None
            if fresh and l_runs:
                newest = max(
                    l_runs,
                    key=lambda r: str(r.get("finished_at") or r.get("started_at") or ""),
                )
                builtin["last_run_at"] = newest.get("finished_at") or builtin.get("last_run_at")
                builtin["last_status"] = newest.get("status")
                builtin["last_summary"] = str(newest.get("summary") or "")
            if carry_enabled and fresh:
                builtin["enabled"] = bool(legacy.get("enabled", True))
                enabled_carried = builtin["enabled"]
            builtin["updated_at"] = _utc_now_iso()
            kept = [it for it in items if it.get("id") != lid]
            self._save_all(kept)
        moved = self._transfer_run_logs(lid, sid)
        return {
            "builtin_id": sid,
            "legacy_id": lid,
            "legacy_found": True,
            "removed": True,
            "merged_runs": merged,
            "moved_run_logs": moved,
            "enabled_carried": enabled_carried,
        }

    def _transfer_run_logs(self, from_id: str, to_id: str) -> int:
        """Move ``<logs_dir>/<from_id>/*.json`` under ``<logs_dir>/<to_id>/``.

        Best effort (same posture as ``delete_schedule``'s sidecar cleanup):
        a log the built-in already has for the same ``run_id`` loses, and
        leftover files never fail the migration.
        """
        moved = 0
        try:
            src = self.logs_dir / _safe_id(from_id)
            dst = self.logs_dir / _safe_id(to_id)
            if not src.is_dir():
                return 0
            dst.mkdir(parents=True, exist_ok=True)
            for p in sorted(src.glob("*.json")):
                target = dst / p.name
                try:
                    if target.exists():
                        p.unlink()  # The built-in's copy of the same run wins.
                        continue
                    shutil.move(str(p), str(target))
                    moved += 1
                except (OSError, shutil.Error):
                    pass
            try:
                src.rmdir()
            except OSError:
                pass
        except (ValueError, OSError):
            pass
        return moved

    def _record_paused_run(self, sid: str, sched: dict[str, Any]) -> dict[str, Any]:
        """Record a ``paused_draining`` run (slim summary + full sidecar log)."""
        run_id = f"run-{uuid.uuid4().hex[:8]}"
        now_iso = _utc_now_iso()
        check_cmd = (sched.get("check_cmd") or "").strip()
        trigger_on = (sched.get("trigger_on") or "nonzero").strip().lower()
        action_type = (sched.get("action_type") or "run_pup").strip().lower()
        action_cmd = (sched.get("action_cmd") or "").strip()
        reason = _build_run_reason("paused_draining")
        summary = "Paused while WolfeDen drains for a restart."
        run_rec: dict[str, Any] = {
            "run_id": run_id,
            "started_at": now_iso,
            "finished_at": now_iso,
            "manual": False,
            "status": "paused_draining",
            "summary": summary,
            "reason": reason,
            "elapsed_ms": 0,
            "has_log": True,
        }
        run_log = {
            "run_id": run_id,
            "schedule_id": sid,
            "schedule_name": str(sched.get("name") or sid),
            "started_at": now_iso,
            "finished_at": now_iso,
            "manual": False,
            "status": "paused_draining",
            "summary": summary,
            "reason": reason,
            "check_cmd": check_cmd,
            "trigger_on": trigger_on,
            "check_returncode": None,
            "check_stdout": "",
            "check_stderr": "",
            "check_output": "",
            "check_timed_out": False,
            "action_type": action_type,
            "action_cmd": action_cmd,
            "action_returncode": None,
            "output": "",
            "action_stdout": "",
            "action_stderr": "",
            "error": "",
            "rendered_prompt": "",
            "session_id": None,
            "child_run_id": None,
            "elapsed_ms": 0,
            "has_log": True,
        }
        self._record_run(sid, run_rec, run_log=run_log, count_run=False)
        return run_rec

    def execute_schedule(
        self,
        schedule_id: str,
        *,
        manual: bool = False,
        minute_key: str = "",
    ) -> dict[str, Any]:
        """Run a schedule synchronously (zero-token check first, then action if triggered)."""
        if not manual and self.is_draining is not None:
            try:
                if self.is_draining():
                    sid = _safe_id(schedule_id)
                    for it in self._load_all():
                        if it.get("id") == sid:
                            run_rec = self._record_paused_run(sid, dict(it))
                            return {
                                "ok": False,
                                "status": "paused_draining",
                                "schedule_id": sid,
                                "run": run_rec,
                            }
                    return {"ok": False, "status": "paused_draining", "schedule_id": sid}
            except ValueError:
                raise
            except Exception:
                pass
        sid = _safe_id(schedule_id)
        with self._lock:
            if sid in self._in_flight:
                return {"ok": False, "status": "already_running", "error": "already_running", "schedule_id": sid}
            sched = None
            for it in self._load_all():
                if it.get("id") == sid:
                    sched = dict(it)
                    break
            if sched is None:
                raise LookupError(f"Schedule {sid} not found")
            self._in_flight.add(sid)

        run_id = f"run-{uuid.uuid4().hex[:8]}"
        started_iso = _utc_now_iso()
        if self.on_event:
            try:
                self.on_event(
                    "schedule_started",
                    {
                        "schedule_id": sid,
                        "name": sched.get("name"),
                        "run_id": run_id,
                        "status": "running",
                        "manual": manual,
                        "ts": started_iso,
                    },
                )
            except Exception:
                pass
        return self._run_schedule_body(sid, sched, run_id, started_iso, manual=manual, minute_key=minute_key)

    def trigger_schedule_async(
        self,
        schedule_id: str,
        *,
        manual: bool = True,
        minute_key: str = "",
    ) -> dict[str, Any]:
        """Reserve and spawn a schedule run on a daemon thread; returns immediately.

        Emits ``schedule_started`` before returning; the worker thread emits
        ``schedule_run`` when the run finishes, so SSE clients see both ends of the
        lifecycle. ``LookupError`` (unknown schedule) and ``ValueError`` (bad id)
        raise synchronously. A second call while the schedule runs gets
        ``{"ok": False, "status": "already_running"}``.
        """
        if not manual and self.is_draining is not None:
            try:
                if self.is_draining():
                    sid = _safe_id(schedule_id)
                    for it in self._load_all():
                        if it.get("id") == sid:
                            run_rec = self._record_paused_run(sid, dict(it))
                            return {
                                "ok": False,
                                "status": "paused_draining",
                                "schedule_id": sid,
                                "run": run_rec,
                            }
                    return {"ok": False, "status": "paused_draining", "schedule_id": sid}
            except ValueError:
                raise
            except Exception:
                pass
        sid = _safe_id(schedule_id)
        with self._lock:
            if sid in self._in_flight:
                return {"ok": False, "status": "already_running", "error": "already_running", "schedule_id": sid}
            sched = None
            for it in self._load_all():
                if it.get("id") == sid:
                    sched = dict(it)
                    break
            if sched is None:
                raise LookupError(f"Schedule {sid} not found")
            self._in_flight.add(sid)

        run_id = f"run-{uuid.uuid4().hex[:8]}"
        started_iso = _utc_now_iso()
        if self.on_event:
            try:
                self.on_event(
                    "schedule_started",
                    {
                        "schedule_id": sid,
                        "name": sched.get("name"),
                        "run_id": run_id,
                        "status": "running",
                        "manual": manual,
                        "ts": started_iso,
                    },
                )
            except Exception:
                pass
        t = threading.Thread(
            target=self._run_schedule_body,
            args=(sid, sched, run_id, started_iso),
            kwargs={"manual": manual, "minute_key": minute_key},
            name=f"wolfeden-cron-{sid}",
            daemon=True,
        )
        try:
            t.start()
        except Exception as exc:
            with self._lock:
                self._in_flight.discard(sid)
            if self.on_event:
                try:
                    self.on_event(
                        "schedule_run",
                        {
                            "schedule_id": sid,
                            "name": sched.get("name"),
                            "run_id": run_id,
                            "status": "error",
                            "run": {
                                "run_id": run_id,
                                "started_at": started_iso,
                                "finished_at": _utc_now_iso(),
                                "manual": manual,
                                "status": "error",
                                "summary": str(exc)[:300],
                                "error": str(exc),
                                "elapsed_ms": 0,
                            },
                        },
                    )
                except Exception:
                    pass
            raise
        return {
            "ok": True,
            "schedule_id": sid,
            "run_id": run_id,
            "status": "running",
            "started_at": started_iso,
            "manual": manual,
        }

    def _run_schedule_body(
        self,
        sid: str,
        sched: dict[str, Any],
        run_id: str,
        started_iso: str,
        *,
        manual: bool = False,
        minute_key: str = "",
    ) -> dict[str, Any]:
        """Execute one reserved schedule run end-to-end.

        Assumes ``sid`` is already in ``self._in_flight`` and always discards it in
        ``finally`` under the lock. Every completion path records a run and emits
        ``schedule_run`` — including ``skipped_zero_token`` — so SSE clients never
        hang on a run that finished (or died) out of band.
        Each run also writes a full diagnostic log to its sidecar file under
        ``self.logs_dir``; the schedule store keeps only a slim summary so
        ``GET /api/schedules`` stays small.
        """
        started = time.monotonic()
        final_run_rec: dict[str, Any] | None = None
        result: dict[str, Any] | None = None
        schedule_name = str(sched.get("name") or sid)
        check_cmd = (sched.get("check_cmd") or "").strip()
        trigger_on = (sched.get("trigger_on") or "nonzero").strip().lower()
        action_type = (sched.get("action_type") or "run_pup").strip().lower()
        action_cmd = (sched.get("action_cmd") or "").strip()

        try:
            check_output = ""
            triggered = True
            check_result = None

            if check_cmd:
                check_result = _run_shell_cmd(check_cmd, sched.get("cwd") or "", sched.get("timeout_sec") or 30)
                check_output = check_result.get("output") or ""
                if trigger_on == "nonzero":
                    triggered = check_result["returncode"] != 0
                elif trigger_on == "output":
                    triggered = bool(check_output.strip())
                else:
                    triggered = True

            # Everything captured for this run; the sidecar log is this dict
            # plus the finish fields. The slim record never carries the blobs.
            run_log: dict[str, Any] = {
                "run_id": run_id,
                "schedule_id": sid,
                "schedule_name": schedule_name,
                "started_at": started_iso,
                "manual": bool(manual),
                "check_cmd": check_cmd,
                "trigger_on": trigger_on,
                "check_returncode": check_result["returncode"] if check_result is not None else None,
                "check_stdout": _clip_text(
                    check_result.get("stdout", "") if check_result else "", 16_000, keep_tail=True
                ),
                "check_stderr": _clip_text(
                    check_result.get("stderr", "") if check_result else "", 8_000, keep_tail=True
                ),
                "check_output": _clip_text(check_output, 20_000, keep_tail=True),
                "check_timed_out": bool(check_result.get("timed_out", False)) if check_result else False,
                "action_type": action_type,
                "action_cmd": action_cmd,
                "action_returncode": None,
                "output": "",
                "action_stdout": "",
                "action_stderr": "",
                "error": "",
                "rendered_prompt": "",
                "session_id": None,
                "child_run_id": None,
            }

            if not triggered:
                summary = "Pre-flight check passed (0 LLM tokens used)."
                reason = _build_run_reason(
                    "skipped_zero_token",
                    trigger_on=trigger_on,
                    check_cmd=check_cmd,
                    check_returncode=run_log["check_returncode"],
                )
                finished_iso = _utc_now_iso()
                elapsed_ms = int((time.monotonic() - started) * 1000)
                run_rec = {
                    "run_id": run_id,
                    "started_at": started_iso,
                    "finished_at": finished_iso,
                    "manual": manual,
                    "status": "skipped_zero_token",
                    "summary": summary,
                    "reason": reason,
                    "check_returncode": check_result["returncode"] if check_result else 0,
                    "elapsed_ms": elapsed_ms,
                    "has_log": True,
                }
                run_log.update(
                    {
                        "finished_at": finished_iso,
                        "status": "skipped_zero_token",
                        "summary": summary,
                        "reason": reason,
                        "elapsed_ms": elapsed_ms,
                        "has_log": True,
                    }
                )
                self._record_run(
                    sid, run_rec, minute_key=minute_key, skipped_zero_token=True, run_log=run_log
                )
                final_run_rec = run_rec
                result = {"ok": True, "schedule_id": sid, "run": run_rec}
            else:
                # Triggered — dispatch action!
                rendered_prompt = (sched.get("prompt") or "").replace(
                    "{check_output}", check_output or "(no output)"
                )
                sched_for_run = dict(sched)
                sched_for_run["rendered_prompt"] = rendered_prompt

                slim_extra: dict[str, Any] = {}
                res: dict[str, Any] = {}
                action_zero_token_skip = False
                if action_type == "command":
                    res = _run_shell_cmd(
                        sched.get("action_cmd") or "",
                        sched.get("cwd") or "",
                        sched.get("timeout_sec") or 60,
                    )
                    status = "ok" if res["ok"] else "error"
                    summary = (res["output"] or f"Exit code {res['returncode']}")[:300]
                    run_log["action_returncode"] = res["returncode"]
                    run_log["output"] = _clip_text(res.get("output", ""), 20_000, keep_tail=True)
                    run_log["action_stdout"] = _clip_text(res.get("stdout", ""), 16_000, keep_tail=True)
                    run_log["action_stderr"] = _clip_text(res.get("stderr", ""), 8_000, keep_tail=True)
                    slim_extra["returncode"] = res["returncode"]
                elif action_type == "janitor" and self.janitor_runner is not None:
                    res = self.janitor_runner(sched_for_run) or {}
                    status = "ok" if res.get("ok", True) else "error"
                    summary = str(res.get("summary") or res.get("error") or "Janitor tick completed")[:300]
                    # res["run_id"] is the janitor's own tick id: never the schedule run id.
                    run_log["child_run_id"] = res.get("run_id") or None
                    if "dry_run" in res:
                        slim_extra["dry_run"] = bool(res.get("dry_run"))
                    if res.get("error"):
                        run_log["error"] = _clip_text(res.get("error"), 4_000)
                elif action_type == "task_recovery" and self.task_recovery_runner is not None:
                    res = self.task_recovery_runner(sched_for_run) or {}
                    if res.get("ok", True) and (
                        res.get("status") == "skipped_zero_token" or bool(res.get("clean"))
                    ):
                        status = "skipped_zero_token"
                        action_zero_token_skip = True
                        summary = str(
                            res.get("summary") or "Clean (0 tokens): 0 unrecovered task drops."
                        )[:300]
                    else:
                        status = "ok" if res.get("ok", True) else "error"
                        summary = str(
                            res.get("summary")
                            or res.get("error")
                            or "Task recovery scan completed (0 tokens)"
                        )[:300]
                    run_log["child_run_id"] = res.get("scan_id") or res.get("run_id") or None
                    if res.get("output"):
                        run_log["output"] = _clip_text(res.get("output"), 20_000, keep_tail=True)
                    if res.get("error"):
                        run_log["error"] = _clip_text(res.get("error"), 4_000)
                elif self.action_runner is not None:
                    res = self.action_runner(sched_for_run, check_output) or {}
                    status = "ok" if res.get("ok", True) else "error"
                    summary = str(res.get("summary") or res.get("error") or "Dispatched")[:300]
                    run_log["session_id"] = res.get("session_id") or None
                    # The spawned Pup's run id belongs in child_run_id, never run_id.
                    run_log["child_run_id"] = res.get("run_id") or None
                    if res.get("error"):
                        run_log["error"] = _clip_text(res.get("error"), 4_000)
                else:
                    status = "ok"
                    summary = "Triggered (no action_runner attached)"

                if res.get("code") == "server_draining" or res.get("status") == "paused_draining":
                    status = "paused_draining"
                run_log["rendered_prompt"] = _clip_text(rendered_prompt, 16_000)

                error_text = run_log.get("error") or ""
                reason = _build_run_reason(
                    status,
                    trigger_on=trigger_on,
                    check_cmd=check_cmd,
                    check_returncode=run_log["check_returncode"],
                    error=error_text,
                    summary=summary,
                    action_type=action_type,
                )
                finished_iso = _utc_now_iso()
                elapsed_ms = int((time.monotonic() - started) * 1000)
                run_rec = {
                    "run_id": run_id,
                    "started_at": started_iso,
                    "finished_at": finished_iso,
                    "manual": manual,
                    "status": status,
                    "summary": summary,
                    "reason": reason,
                    "elapsed_ms": elapsed_ms,
                    "has_log": True,
                }
                if run_log["check_returncode"] is not None:
                    run_rec["check_returncode"] = run_log["check_returncode"]
                if run_log["session_id"]:
                    run_rec["session_id"] = run_log["session_id"]
                if run_log["child_run_id"]:
                    run_rec["child_run_id"] = run_log["child_run_id"]
                run_rec.update(slim_extra)
                if error_text:
                    run_rec["error"] = _clip_text(error_text, 300)
                run_log.update(
                    {
                        "finished_at": finished_iso,
                        "status": status,
                        "summary": summary,
                        "reason": reason,
                        "elapsed_ms": elapsed_ms,
                        "has_log": True,
                    }
                )
                self._record_run(
                    sid,
                    run_rec,
                    minute_key=minute_key,
                    skipped_zero_token=action_zero_token_skip,
                    run_log=run_log,
                    count_run=status != "paused_draining",
                )
                final_run_rec = run_rec
                result = {
                    "ok": status in ("ok", "skipped_zero_token"),
                    "schedule_id": sid,
                    "run": run_rec,
                }
        except Exception as exc:
            # Unexpected failure in the check or the action: still record + emit so
            # SSE clients never spin forever on a run that died silently.
            error_text = str(exc)
            summary = error_text[:300]
            reason = _build_run_reason("error", error=error_text, summary=summary)
            finished_iso = _utc_now_iso()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            err_rec = {
                "run_id": run_id,
                "started_at": started_iso,
                "finished_at": finished_iso,
                "manual": manual,
                "status": "error",
                "summary": summary,
                "reason": reason,
                "error": _clip_text(error_text, 300),
                "elapsed_ms": elapsed_ms,
                "has_log": True,
            }
            err_log = {
                "run_id": run_id,
                "schedule_id": sid,
                "schedule_name": schedule_name,
                "started_at": started_iso,
                "finished_at": finished_iso,
                "manual": bool(manual),
                "status": "error",
                "summary": summary,
                "reason": reason,
                "check_cmd": check_cmd,
                "trigger_on": trigger_on,
                "check_returncode": None,
                "check_stdout": "",
                "check_stderr": "",
                "check_output": "",
                "check_timed_out": False,
                "action_type": action_type,
                "action_cmd": action_cmd,
                "action_returncode": None,
                "output": "",
                "action_stdout": "",
                "action_stderr": "",
                "error": _clip_text(error_text, 4_000),
                "rendered_prompt": "",
                "session_id": None,
                "child_run_id": None,
                "elapsed_ms": elapsed_ms,
                "has_log": True,
            }
            try:
                self._record_run(
                    sid, err_rec, minute_key=minute_key, skipped_zero_token=False, run_log=err_log
                )
            except Exception:
                pass
            final_run_rec = err_rec
            result = {"ok": False, "schedule_id": sid, "run": err_rec}
        finally:
            with self._lock:
                self._in_flight.discard(sid)

        if final_run_rec is not None and self.on_event:
            try:
                self.on_event(
                    "schedule_run",
                    {
                        "schedule_id": sid,
                        "name": sched.get("name"),
                        "run_id": run_id,
                        "status": final_run_rec["status"],
                        "run": final_run_rec,
                    },
                )
            except Exception:
                pass
        return result or {"ok": False, "schedule_id": sid, "run": final_run_rec}

    def _record_run(
        self,
        schedule_id: str,
        run_rec: dict[str, Any],
        *,
        minute_key: str = "",
        skipped_zero_token: bool = False,
        run_log: dict[str, Any] | None = None,
        count_run: bool = True,
    ) -> None:
        """Persist a run's slim summary and, when given, its full sidecar log.

        ``count_run=False`` records the run without bumping either counter (a
        ``paused_draining`` run never spent a token nor triggered an action).
        """
        if run_log is not None:
            try:
                self._write_run_log(schedule_id, str(run_rec.get("run_id") or ""), run_log)
            except (ValueError, OSError):
                pass  # A bad sidecar path must never lose the run record itself.
        with self._lock:
            items = self._load_all()
            for it in items:
                if it.get("id") == schedule_id:
                    it["last_run_at"] = run_rec["finished_at"]
                    it["last_status"] = run_rec["status"]
                    it["last_summary"] = run_rec["summary"]
                    if minute_key:
                        it["last_minute_key"] = minute_key
                    if count_run:
                        if skipped_zero_token:
                            it["zero_token_skips"] = int(it.get("zero_token_skips") or 0) + 1
                        else:
                            it["triggered_runs"] = int(it.get("triggered_runs") or 0) + 1
                    runs = it.get("runs") if isinstance(it.get("runs"), list) else []
                    runs.insert(0, run_rec)
                    kept = runs[:MAX_RUN_HISTORY]
                    it["runs"] = kept
                    self._prune_run_logs(
                        schedule_id,
                        {str(r.get("run_id")) for r in kept if isinstance(r, dict) and r.get("run_id")},
                    )
                    break
            self._save_all(items)

    def list_schedule_runs(self, schedule_id: str) -> dict[str, Any]:
        """Slim run history for one schedule (full detail lives in the sidecar logs)."""
        sid = _safe_id(schedule_id)
        with self._lock:
            for it in self._load_all():
                if it.get("id") == sid:
                    runs = it.get("runs") if isinstance(it.get("runs"), list) else []
                    runs = [r for r in runs if isinstance(r, dict)]
                    return {
                        "schedule_id": sid,
                        "schedule_name": it.get("name") or sid,
                        "max_history": MAX_RUN_HISTORY,
                        "total": len(runs),
                        "runs": list(runs[:MAX_RUN_HISTORY]),
                    }
        raise LookupError(f"Schedule {sid} not found")

    def get_run_detail(self, schedule_id: str, run_id: str) -> dict[str, Any]:
        """Full diagnostic record for one run, from its sidecar log when present."""
        sid = _safe_id(schedule_id)
        rid = _safe_run_id(run_id)
        with self._lock:
            sched = None
            for it in self._load_all():
                if it.get("id") == sid:
                    sched = dict(it)
                    break
            if sched is None:
                raise LookupError(f"Schedule {sid} not found")

            try:
                log_path = self._run_log_path(sid, rid)
            except ValueError:
                log_path = None
            if log_path is not None and log_path.is_file():
                try:
                    raw = json.loads(log_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = None
                if isinstance(raw, dict):
                    raw["schedule_id"] = raw.get("schedule_id") or sid
                    raw["schedule_name"] = raw.get("schedule_name") or sched.get("name") or sid
                    raw["run_id"] = raw.get("run_id") or rid
                    raw["has_log"] = True
                    return raw

            runs = sched.get("runs") if isinstance(sched.get("runs"), list) else []
            for r in runs:
                if isinstance(r, dict) and r.get("run_id") == rid:
                    status = str(r.get("status") or "")
                    return {
                        "run_id": rid,
                        "schedule_id": sid,
                        "schedule_name": sched.get("name") or sid,
                        "started_at": r.get("started_at"),
                        "finished_at": r.get("finished_at"),
                        "manual": bool(r.get("manual")),
                        "status": status,
                        "summary": str(r.get("summary") or ""),
                        "reason": _build_run_reason(
                            status,
                            trigger_on=str(sched.get("trigger_on") or ""),
                            check_cmd=str(sched.get("check_cmd") or ""),
                            check_returncode=r.get("check_returncode"),
                            error=str(r.get("error") or ""),
                            summary=str(r.get("summary") or ""),
                        ),
                        "check_cmd": str(sched.get("check_cmd") or ""),
                        "trigger_on": str(sched.get("trigger_on") or ""),
                        "check_returncode": r.get("check_returncode"),
                        "check_stdout": "",
                        "check_stderr": "",
                        "check_output": "",
                        "check_timed_out": False,
                        "action_type": str(sched.get("action_type") or ""),
                        "action_cmd": str(sched.get("action_cmd") or ""),
                        "action_returncode": r.get("returncode"),
                        "output": "",
                        "action_stdout": "",
                        "action_stderr": "",
                        "error": str(r.get("error") or ""),
                        "rendered_prompt": "",
                        "session_id": r.get("session_id"),
                        "child_run_id": r.get("child_run_id"),
                        "elapsed_ms": r.get("elapsed_ms"),
                        "has_log": False,
                        "legacy_summary_only": True,
                    }
        raise LookupError(f"Run {rid} not found for schedule {sid}")

    def tick(self, now: datetime.datetime | None = None, *, async_dispatch: bool = True) -> list[str]:
        """Evaluate all enabled schedules for ``now`` and dispatch due ones. Returns fired IDs."""
        if self.is_draining is not None:
            try:
                if self.is_draining():
                    return []
            except Exception:
                pass
        dt = (now or datetime.datetime.now()).replace(second=0, microsecond=0)
        minute_key = dt.strftime("%Y-%m-%d %H:%M")
        due_ids: list[str] = []

        with self._lock:
            items = self._load_all()
            changed = False
            for it in items:
                if not it.get("enabled", True):
                    continue
                sid = it.get("id")
                if not sid or sid in self._in_flight:
                    continue
                if it.get("last_minute_key") == minute_key:
                    continue
                try:
                    if cron_matches(it.get("cron", ""), dt):
                        it["last_minute_key"] = minute_key
                        changed = True
                        due_ids.append(sid)
                except ValueError:
                    continue
            if changed:
                self._save_all(items)

        for sid in due_ids:
            if async_dispatch:
                try:
                    # Reserves _in_flight + emits schedule_started -> schedule_run,
                    # exactly like a manual run, but returns immediately.
                    self.trigger_schedule_async(sid, manual=False, minute_key=minute_key)
                except LookupError:
                    continue  # Schedule deleted between the due-scan and dispatch.
            else:
                self.execute_schedule(sid, manual=False, minute_key=minute_key)
        return due_ids

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="wolfeden-cron", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=max(0.0, float(timeout)))

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick(async_dispatch=True)
            except Exception:
                pass
            self._stop_event.wait(self.tick_seconds)
