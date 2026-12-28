"""Zero-token anti-standstill probe for WolfeDen (wp-4y0.52).

Replaces the raw ``max(st_mtime)`` one-liner in ``builtin_schedules.py`` with
content-aware turn detection and per-project P0 stall awareness:

1. **Claude transcripts** (``~/.claude/projects/*/*.jsonl``, CCR profile trees,
   and ``WOLFEDEN_PROJECTS_DIRS``): inspect the tail of candidate files and only
   count genuine conversational turn events (``"type"`` in ``("user",
   "assistant")``). Background sync/metadata lines such as ``"bridge-session"``,
   ``"summary"``, ``"file-history-snapshot"``, and ``"system"`` never reset the
   quiet clock. Uses the timestamp of the latest genuine turn event, falling
   back to ``st_mtime`` only when that matching turn line lacks a parseable
   timestamp.
2. **Other providers preserved**:
   - **Howl/harness run events** (``*.events.jsonl`` in ``WOLFE_PACK_RUNS_DIR``,
     ``${CLAUDE_HOME:-~/.claude}/packrun-runs``, and cwd-relative
     ``packages/packrun/runs`` / ``../packrun/runs``): require genuine turn
     events (``"type"`` in ``("assistant", "harness_user", "result",
     "agent_response")``), using the event timestamp (falling back to
     ``st_mtime`` only if that line lacks one).
   - **Codex rollouts** (``${CODEX_HOME:-~/.codex}/sessions/**/*.jsonl``):
     uses ``st_mtime`` (race-guarded).
   - **Antigravity brain transcripts** (``~/.gemini/antigravity/brain`` and
     ``~/.gemini/antigravity-cli/brain`` ``transcript.jsonl``): prefers the
     latest ``USER_INPUT``/``PLANNER_RESPONSE``/``user``/``assistant`` event
     timestamp, falling back to ``st_mtime`` when no typed timestamp is found.
3. **Per-project P0 stall awareness**: queries local WolfeDen
   ``http://127.0.0.1:4100/api/beads?status=in_progress`` (configurable via
   ``ANTI_STANDSTILL_API_BASE`` / ``ANTI_STANDSTILL_BEADS_URL``) with a short
   timeout. Fails open silently if unreachable, unauthorized, or malformed.
   When a non-blocked ``in_progress`` P0 bead belongs to a project with zero
   running sessions and latest project activity older than
   ``ANTI_STANDSTILL_P0_STALL_SECONDS`` (default 1800s / 30m), exits ``1`` with
   a diagnostic naming the stalled P0 bead and project — even if another
   project is actively writing transcripts.

Every filesystem and HTTP operation is guarded against ``OSError`` and transient
janitor unlinks so a vanished file never crashes the probe.

Runnable as:
    python -m anti_standstill_probe [--quiet-seconds 14400] [--p0-stall-seconds 1800]
    python packages/wolfeden/anti_standstill_probe.py
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

DEFAULT_QUIET_SECONDS = 14_400
DEFAULT_P0_STALL_SECONDS = 1_800
DEFAULT_API_BASE = "http://127.0.0.1:4100"
DEFAULT_HTTP_TIMEOUT_SECONDS = 2.0

TAIL_CHUNK_BYTES = 65_536
MAX_TAIL_SCAN_BYTES = 1_048_576
MAX_CONTENT_INSPECT_FILES = 200

CLAUDE_TURN_TYPES = frozenset({"user", "assistant"})
HARNESS_EVENT_TURN_TYPES = frozenset({"assistant", "harness_user", "result", "agent_response"})
ANTIGRAVITY_TURN_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE", "user", "assistant"})

_TIMESTAMP_KEYS = ("timestamp", "ts", "created_at", "createdAt", "time", "at")
_RUNNING_SESSION_STATUSES = frozenset(
    {"running", "busy", "in_progress", "active", "working", "streaming", "starting"}
)
_DISABLED_API_VALUES = frozenset({"", "0", "false", "no", "off", "none", "disabled"})
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _safe(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``fn`` returning ``None`` on ``OSError`` (race-safe stat/open/glob)."""
    try:
        return fn(*args, **kwargs)
    except OSError:
        return None


def _is_file_safe(path: pathlib.Path) -> bool:
    return bool(_safe(path.is_file))


def _is_dir_safe(path: pathlib.Path) -> bool:
    return bool(_safe(path.is_dir))


def _stat_mtime(path: pathlib.Path) -> float | None:
    st = _safe(path.stat)
    return float(st.st_mtime) if st is not None else None


def parse_timestamp(value: Any) -> float | None:
    """Parse an ISO-8601 string or epoch seconds/ms number into epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        return num / 1000.0 if num > 1e12 else num
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # Numeric string timestamp
    try:
        num = float(text)
    except ValueError:
        num = None
    if num is not None and num > 0:
        return num / 1000.0 if num > 1e12 else num
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _extract_event_timestamp(obj: dict[str, Any]) -> float | None:
    for key in _TIMESTAMP_KEYS:
        if key in obj:
            ts = parse_timestamp(obj.get(key))
            if ts is not None:
                return ts
    return None


def _latest_turn_timestamp_in_file(
    path: pathlib.Path,
    turn_types: frozenset[str],
    *,
    fallback_mtime: float | None = None,
    chunk_bytes: int = TAIL_CHUNK_BYTES,
    max_scan_bytes: int = MAX_TAIL_SCAN_BYTES,
) -> tuple[bool, float | None]:
    """Scan backward from EOF looking for the latest genuine turn event.

    Returns ``(found_turn, timestamp_or_none)``.
    - If a matching turn event is found with a parseable timestamp, returns
      ``(True, latest_ts)``.
    - If a matching turn event is found without a timestamp, returns
      ``(True, fallback_mtime)``.
    - If no matching turn event is found within ``max_scan_bytes``, returns
      ``(False, None)``.
    - If reading fails with ``OSError``, returns ``(False, None)``.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            if file_size <= 0:
                return (False, None)
            pos = file_size
            scanned = 0
            remainder = b""
            found_without_ts = False
            while pos > 0 and scanned < max_scan_bytes:
                read_size = min(chunk_bytes, pos, max_scan_bytes - scanned)
                pos -= read_size
                scanned += read_size
                fh.seek(pos)
                data = fh.read(read_size) + remainder
                if pos > 0:
                    nl = data.find(b"\n")
                    if nl == -1:
                        remainder = data
                        continue
                    remainder = data[:nl]
                    chunk = data[nl + 1 :]
                else:
                    remainder = b""
                    chunk = data
                lines = chunk.splitlines()
                best_in_chunk: float | None = None
                for raw_line in reversed(lines):
                    line = raw_line.strip()
                    if not line or line[0:1] != b"{" or b'"type"' not in line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8", errors="replace"))
                    except (ValueError, UnicodeDecodeError, RecursionError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ev_type = obj.get("type")
                    if not isinstance(ev_type, str) or ev_type not in turn_types:
                        continue
                    ts = _extract_event_timestamp(obj)
                    if ts is not None:
                        if best_in_chunk is None or ts > best_in_chunk:
                            best_in_chunk = ts
                    else:
                        found_without_ts = True
                if best_in_chunk is not None:
                    return (True, best_in_chunk)
                if found_without_ts:
                    return (True, fallback_mtime)
    except OSError:
        return (False, None)
    return (False, None)


def _claude_projects_roots(home: pathlib.Path, env: dict[str, str]) -> list[pathlib.Path]:
    """Mirror ``server._claude_projects_roots`` plus CCR profile trees."""
    roots: list[pathlib.Path] = [home / ".claude" / "projects"]
    extra = env.get("WOLFEDEN_PROJECTS_DIRS", "")
    for entry in extra.split(os.pathsep):
        cleaned = entry.strip()
        if cleaned:
            roots.append(pathlib.Path(cleaned).expanduser())
    appdata = env.get("APPDATA", "").strip()
    ccr_bases: list[pathlib.Path] = []
    if appdata:
        ccr_bases.append(pathlib.Path(appdata) / "claude-code-router" / "profiles")
    ccr_bases.extend(
        [
            home / "AppData" / "Roaming" / "claude-code-router" / "profiles",
            home / "Library" / "Application Support" / "claude-code-router" / "profiles",
            home / ".config" / "claude-code-router" / "profiles",
            home / ".claude-code-router" / "profiles",
        ]
    )
    for base in ccr_bases:
        if not _is_dir_safe(base):
            continue
        for pat in ("*/projects", "*/*/projects"):
            found = _safe(lambda b=base, p=pat: list(b.glob(p)))
            if found:
                roots.extend(found)
    return roots


def _harness_runs_dirs(
    home: pathlib.Path,
    env: dict[str, str],
    cwd: pathlib.Path | None,
) -> list[pathlib.Path]:
    """Mirror howl's runs-dir resolution channels."""
    dirs: list[pathlib.Path] = []
    wr = env.get("WOLFE_PACK_RUNS_DIR", "").strip()
    if wr:
        dirs.append(pathlib.Path(wr).expanduser())
    cc = env.get("CLAUDE_HOME", "").strip()
    claude_home = pathlib.Path(cc).expanduser() if cc else home / ".claude"
    dirs.append(claude_home / "packrun-runs")
    if cwd is not None:
        dirs.append(cwd / "packages" / "packrun" / "runs")
        dirs.append(cwd.parent / "packrun" / "runs")
    return dirs


def _collect_files_with_mtime(
    paths: list[pathlib.Path],
) -> list[tuple[float, pathlib.Path]]:
    out: list[tuple[float, pathlib.Path]] = []
    seen: set[str] = set()
    for p in paths:
        if not _is_file_safe(p):
            continue
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        mtime = _stat_mtime(p)
        if mtime is not None:
            out.append((mtime, p))
    out.sort(key=lambda item: item[0], reverse=True)
    return out


def _collect_provider_files(
    home: pathlib.Path,
    env: dict[str, str],
    cwd: pathlib.Path | None,
) -> dict[str, list[pathlib.Path]]:
    claude_files: list[pathlib.Path] = []
    for root in _claude_projects_roots(home, env):
        if not _is_dir_safe(root):
            continue
        matched = _safe(lambda r=root: list(r.glob("*/*.jsonl")))
        if matched:
            claude_files.extend(matched)

    codex_files: list[pathlib.Path] = []
    codex_home_raw = env.get("CODEX_HOME", "").strip()
    codex_sessions = (
        (pathlib.Path(codex_home_raw).expanduser() if codex_home_raw else home / ".codex")
        / "sessions"
    )
    if _is_dir_safe(codex_sessions):
        matched = _safe(lambda r=codex_sessions: list(r.rglob("*.jsonl")))
        if matched:
            codex_files.extend(matched)

    agy_files: list[pathlib.Path] = []
    for brain_root in (
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
    ):
        if not _is_dir_safe(brain_root):
            continue
        matched = _safe(
            lambda r=brain_root: list(r.glob("*/.system_generated/logs/transcript.jsonl"))
        )
        if matched:
            agy_files.extend(matched)

    harness_files: list[pathlib.Path] = []
    for runs_dir in _harness_runs_dirs(home, env, cwd):
        if not _is_dir_safe(runs_dir):
            continue
        matched = _safe(lambda r=runs_dir: list(r.glob("*.events.jsonl")))
        if matched:
            harness_files.extend(matched)

    return {
        "claude": claude_files,
        "codex": codex_files,
        "antigravity": agy_files,
        "harness": harness_files,
    }


def scan_activity(
    *,
    home: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    cwd: pathlib.Path | None = None,
    now: float | None = None,
    quiet_seconds: float = DEFAULT_QUIET_SECONDS,
) -> dict[str, Any]:
    """Measure genuine agent activity timestamps across all providers.

    Returns a dict with:
    - ``has_any_file``: True if at least one stat-able provider artifact exists
    - ``latest_ts``: newest genuine turn/activity epoch timestamp, or ``None``
    - ``source``: provider name that supplied ``latest_ts`` (or ``""``)
    - ``claude_dir_activity``: mapping of lowercased Claude project dir name
      -> newest genuine turn epoch timestamp (used for per-project P0 checks)
    """
    resolved_home = home if home is not None else pathlib.Path.home()
    resolved_env = dict(os.environ) if env is None else env
    resolved_cwd = cwd if cwd is not None else _safe(pathlib.Path.cwd)
    now_ts = time.time() if now is None else float(now)

    buckets = _collect_provider_files(resolved_home, resolved_env, resolved_cwd)
    claude_ranked = _collect_files_with_mtime(buckets["claude"])
    harness_ranked = _collect_files_with_mtime(buckets["harness"])
    codex_ranked = _collect_files_with_mtime(buckets["codex"])
    agy_ranked = _collect_files_with_mtime(buckets["antigravity"])

    has_any_file = bool(claude_ranked or harness_ranked or codex_ranked or agy_ranked)
    best_ts: float | None = None
    best_source = ""
    claude_dir_activity: dict[str, float] = {}

    def _consider(ts: float | None, source: str) -> None:
        nonlocal best_ts, best_source
        if ts is None:
            return
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_source = source

    # Codex rollouts: mtime-based (no known sync-spoofing writer).
    if codex_ranked:
        _consider(codex_ranked[0][0], "codex")

    # Antigravity brain transcripts: prefer turn timestamp, fall back to mtime.
    for mtime, path in agy_ranked[:MAX_CONTENT_INSPECT_FILES]:
        if best_ts is not None and mtime <= best_ts and best_ts >= now_ts - quiet_seconds:
            break
        found, turn_ts = _latest_turn_timestamp_in_file(
            path, ANTIGRAVITY_TURN_TYPES, fallback_mtime=mtime
        )
        _consider(turn_ts if found else mtime, "antigravity")
        if best_ts is not None and best_ts >= now_ts - quiet_seconds:
            break

    # Claude transcripts: strictly require genuine user/assistant turn events.
    for mtime, path in claude_ranked[:MAX_CONTENT_INSPECT_FILES]:
        found, turn_ts = _latest_turn_timestamp_in_file(
            path, CLAUDE_TURN_TYPES, fallback_mtime=mtime
        )
        if not found or turn_ts is None:
            continue
        _consider(turn_ts, "claude")
        dir_key = path.parent.name.lower()
        prev_dir_ts = claude_dir_activity.get(dir_key)
        if prev_dir_ts is None or turn_ts > prev_dir_ts:
            claude_dir_activity[dir_key] = turn_ts

    # Harness *.events.jsonl: strictly require genuine turn events.
    for mtime, path in harness_ranked[:MAX_CONTENT_INSPECT_FILES]:
        if best_ts is not None and mtime <= best_ts and best_ts >= now_ts - quiet_seconds:
            break
        found, turn_ts = _latest_turn_timestamp_in_file(
            path, HARNESS_EVENT_TURN_TYPES, fallback_mtime=mtime
        )
        if found and turn_ts is not None:
            _consider(turn_ts, "harness")

    return {
        "has_any_file": has_any_file,
        "latest_ts": best_ts,
        "source": best_source,
        "claude_dir_activity": claude_dir_activity,
    }


def _http_get_json(
    url: str,
    *,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    token: str = "",
) -> tuple[int | None, Any]:
    """Perform a short-timeout GET returning ``(status_code, parsed_json)``."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read()
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return (int(status), data)
    except urllib.error.HTTPError as exc:
        return (int(exc.code), None)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return (None, None)


def _is_p0_bead(bead: dict[str, Any]) -> bool:
    raw = bead.get("priority")
    if isinstance(raw, bool) or raw is None:
        return False
    return str(raw).strip().upper() in ("0", "P0")


def _is_in_progress_bead(bead: dict[str, Any]) -> bool:
    return str(bead.get("status") or "").strip().lower() == "in_progress"


def _is_blocked_bead(bead: dict[str, Any]) -> bool:
    status = str(bead.get("status") or "").strip().lower()
    if status == "blocked":
        return True
    if bead.get("blocked") is True or bead.get("is_blocked") is True:
        return True
    for key in ("blocked_by", "open_blockers"):
        val = bead.get(key)
        if isinstance(val, (list, tuple, set)) and len(val) > 0:
            return True
        if isinstance(val, str) and val.strip():
            return True
    labels = bead.get("labels")
    if isinstance(labels, (list, tuple, set)):
        for lbl in labels:
            if str(lbl or "").strip().lower() == "blocked":
                return True
    return False


def _is_session_running(session: dict[str, Any]) -> bool:
    if session.get("running") is True:
        return True
    st = str(session.get("status") or session.get("state") or "").strip().lower()
    if st in _RUNNING_SESSION_STATUSES:
        return True
    return False


def _extract_session_project_id(
    session: dict[str, Any],
    thread_projects: dict[str, str],
) -> str:
    pid = str(session.get("project_id") or "").strip()
    if pid:
        return pid
    sid = str(session.get("id") or session.get("session_id") or "").strip()
    if sid and sid in thread_projects:
        return str(thread_projects[sid] or "").strip()
    return ""


def _slugify_path(path_text: str) -> str:
    """Normalize a project path or name for fuzzy Claude dir matching."""
    return _NON_ALNUM_RE.sub("-", path_text.strip().lower()).strip("-")


def _latest_project_transcript_ts(
    project_id: str,
    project_meta: dict[str, Any],
    claude_dir_activity: dict[str, float],
) -> float | None:
    if not claude_dir_activity:
        return None
    slugs: set[str] = set()
    for key in ("root_cwd", "cwd", "path"):
        raw = str(project_meta.get(key) or "").strip()
        if raw:
            slug = _slugify_path(raw)
            if slug:
                slugs.add(slug)
    best: float | None = None
    for dir_name, ts in claude_dir_activity.items():
        norm_dir = _slugify_path(dir_name)
        matched = False
        for slug in slugs:
            if norm_dir == slug or norm_dir.startswith(slug + "-"):
                matched = True
                break
        if matched and (best is None or ts > best):
            best = ts
    return best


def _extract_bead_timestamp(bead: dict[str, Any]) -> float | None:
    for key in ("last_activity_at", "updated_at", "updatedAt", "created_at", "createdAt"):
        ts = parse_timestamp(bead.get(key))
        if ts is not None:
            return ts
    return None


def _extract_session_timestamp(session: dict[str, Any]) -> float | None:
    for key in ("last_activity_at", "updated_at", "last_message_at", "finished_at", "created_at"):
        ts = parse_timestamp(session.get(key))
        if ts is not None:
            return ts
    return None


def check_stalled_p0_beads(
    *,
    env: dict[str, str] | None = None,
    now: float | None = None,
    p0_stall_seconds: float | None = None,
    claude_dir_activity: dict[str, float] | None = None,
    http_get: Callable[..., tuple[int | None, Any]] = _http_get_json,
) -> list[dict[str, Any]]:
    """Return stalled non-blocked ``in_progress`` P0 beads across projects.

    Fails open (returns ``[]``) whenever the WolfeDen API is disabled,
    unreachable, unauthorized, or returns unexpected JSON.
    """
    resolved_env = dict(os.environ) if env is None else env
    now_ts = time.time() if now is None else float(now)

    raw_base = resolved_env.get("ANTI_STANDSTILL_API_BASE")
    if raw_base is None:
        raw_base = resolved_env.get("WOLFEDEN_API_BASE", DEFAULT_API_BASE)
    api_base = str(raw_base or "").strip().rstrip("/")
    beads_url_override = str(resolved_env.get("ANTI_STANDSTILL_BEADS_URL") or "").strip()
    if not beads_url_override and api_base.lower() in _DISABLED_API_VALUES:
        return []

    if p0_stall_seconds is None:
        raw_thresh = str(resolved_env.get("ANTI_STANDSTILL_P0_STALL_SECONDS") or "").strip()
        try:
            threshold_s = float(raw_thresh) if raw_thresh else float(DEFAULT_P0_STALL_SECONDS)
        except ValueError:
            threshold_s = float(DEFAULT_P0_STALL_SECONDS)
    else:
        threshold_s = float(p0_stall_seconds)

    raw_timeout = str(resolved_env.get("ANTI_STANDSTILL_HTTP_TIMEOUT") or "").strip()
    try:
        timeout_s = float(raw_timeout) if raw_timeout else DEFAULT_HTTP_TIMEOUT_SECONDS
    except ValueError:
        timeout_s = DEFAULT_HTTP_TIMEOUT_SECONDS

    token = (
        str(resolved_env.get("ANTI_STANDSTILL_API_TOKEN") or "").strip()
        or str(resolved_env.get("WOLFEDEN_API_TOKEN") or "").strip()
    )

    beads_url = beads_url_override or f"{api_base}/api/beads?status=in_progress"
    sessions_url = str(resolved_env.get("ANTI_STANDSTILL_SESSIONS_URL") or "").strip() or (
        f"{api_base}/api/sessions" if api_base else ""
    )
    projects_url = str(resolved_env.get("ANTI_STANDSTILL_PROJECTS_URL") or "").strip() or (
        f"{api_base}/api/projects" if api_base else ""
    )

    status, payload = http_get(beads_url, timeout=timeout_s, token=token)
    projects_by_id: dict[str, dict[str, Any]] = {}
    thread_projects: dict[str, str] = {}
    inline_sessions: list[dict[str, Any]] | None = None
    beads: list[dict[str, Any]] = []

    if status == 400 and not beads_url_override and projects_url:
        # Live WolfeDen requires project_id on /api/beads; enumerate projects.
        p_status, p_payload = http_get(projects_url, timeout=timeout_s, token=token)
        if p_status != 200 or not isinstance(p_payload, dict):
            return []
        raw_projects = p_payload.get("projects")
        if isinstance(p_payload.get("thread_projects"), dict):
            thread_projects = {
                str(k): str(v) for k, v in p_payload["thread_projects"].items()
            }
        if not isinstance(raw_projects, list):
            return []
        for proj in raw_projects:
            if not isinstance(proj, dict):
                continue
            pid = str(proj.get("id") or "").strip()
            if not pid:
                continue
            projects_by_id[pid] = proj
            q_url = (
                f"{api_base}/api/beads?status=in_progress&project_id="
                f"{urllib.parse.quote(pid, safe='')}"
            )
            b_status, b_payload = http_get(q_url, timeout=timeout_s, token=token)
            if b_status != 200:
                continue
            b_items = (
                b_payload.get("beads")
                if isinstance(b_payload, dict)
                else b_payload
            )
            if isinstance(b_items, list):
                for item in b_items:
                    if isinstance(item, dict):
                        item_copy = dict(item)
                        item_copy.setdefault("project_id", pid)
                        beads.append(item_copy)
    elif status == 200:
        if isinstance(payload, dict):
            raw_beads = payload.get("beads")
            if isinstance(raw_beads, list):
                beads = [b for b in raw_beads if isinstance(b, dict)]
            if isinstance(payload.get("sessions"), list):
                inline_sessions = [s for s in payload["sessions"] if isinstance(s, dict)]
            if isinstance(payload.get("projects"), list):
                for proj in payload["projects"]:
                    if isinstance(proj, dict) and proj.get("id"):
                        projects_by_id[str(proj["id"]).strip()] = proj
            if isinstance(payload.get("thread_projects"), dict):
                thread_projects = {
                    str(k): str(v) for k, v in payload["thread_projects"].items()
                }
        elif isinstance(payload, list):
            beads = [b for b in payload if isinstance(b, dict)]
        else:
            return []
    else:
        return []

    p0_candidates = [
        b
        for b in beads
        if _is_in_progress_bead(b) and _is_p0_bead(b) and not _is_blocked_bead(b)
    ]
    if not p0_candidates:
        return []

    # Fetch projects metadata if we still need names/cwds or thread_projects.
    need_projects = (
        not projects_by_id
        and projects_url
        and any(str(b.get("project_id") or "").strip() for b in p0_candidates)
    )
    if need_projects:
        p_status, p_payload = http_get(projects_url, timeout=timeout_s, token=token)
        if p_status == 200 and isinstance(p_payload, dict):
            if isinstance(p_payload.get("projects"), list):
                for proj in p_payload["projects"]:
                    if isinstance(proj, dict) and proj.get("id"):
                        projects_by_id[str(proj["id"]).strip()] = proj
            if isinstance(p_payload.get("thread_projects"), dict) and not thread_projects:
                thread_projects = {
                    str(k): str(v) for k, v in p_payload["thread_projects"].items()
                }

    sessions: list[dict[str, Any]]
    if inline_sessions is not None:
        sessions = inline_sessions
    elif sessions_url:
        s_status, s_payload = http_get(sessions_url, timeout=timeout_s, token=token)
        if s_status == 200:
            raw_sessions = (
                s_payload.get("sessions") if isinstance(s_payload, dict) else s_payload
            )
            sessions = (
                [s for s in raw_sessions if isinstance(s, dict)]
                if isinstance(raw_sessions, list)
                else []
            )
        else:
            sessions = []
    else:
        sessions = []

    running_by_project: dict[str, int] = {}
    last_session_ts_by_project: dict[str, float] = {}
    for sess in sessions:
        spid = _extract_session_project_id(sess, thread_projects)
        if not spid:
            continue
        if _is_session_running(sess):
            running_by_project[spid] = running_by_project.get(spid, 0) + 1
        sts = _extract_session_timestamp(sess)
        if sts is not None:
            prev = last_session_ts_by_project.get(spid)
            if prev is None or sts > prev:
                last_session_ts_by_project[spid] = sts

    stalled: list[dict[str, Any]] = []
    for bead in p0_candidates:
        bead_id = str(bead.get("id") or "unknown").strip()
        pid = str(bead.get("project_id") or "").strip()
        proj_meta = projects_by_id.get(pid, {})
        proj_name = str(
            bead.get("project_name")
            or proj_meta.get("name")
            or proj_meta.get("slug")
            or pid
            or "unknown"
        ).strip()

        inline_running = bead.get("running_sessions")
        if inline_running is None:
            inline_running = bead.get("active_sessions")
        if isinstance(inline_running, int) and not isinstance(inline_running, bool):
            running_count = inline_running
        else:
            running_count = running_by_project.get(pid, 0) if pid else 0

        if running_count > 0:
            continue

        activity_candidates: list[float] = []
        bead_ts = _extract_bead_timestamp(bead)
        if bead_ts is not None:
            activity_candidates.append(bead_ts)
        proj_activity_ts = parse_timestamp(
            bead.get("project_last_activity_at") or bead.get("last_session_activity_at")
        )
        if proj_activity_ts is not None:
            activity_candidates.append(proj_activity_ts)
        if pid and pid in last_session_ts_by_project:
            activity_candidates.append(last_session_ts_by_project[pid])
        if claude_dir_activity and (pid or proj_meta):
            tr_ts = _latest_project_transcript_ts(pid, proj_meta, claude_dir_activity)
            if tr_ts is not None:
                activity_candidates.append(tr_ts)

        if not activity_candidates:
            continue
        latest_proj_ts = max(activity_candidates)
        age_s = max(0.0, now_ts - latest_proj_ts)
        if age_s > threshold_s:
            stalled.append(
                {
                    "bead_id": bead_id,
                    "project_id": pid or "unknown",
                    "project_name": proj_name,
                    "age_s": age_s,
                    "threshold_s": threshold_s,
                }
            )

    stalled.sort(key=lambda item: item["age_s"], reverse=True)
    return stalled


def run_probe(
    *,
    quiet_seconds: float = DEFAULT_QUIET_SECONDS,
    p0_stall_seconds: float | None = None,
    home: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    cwd: pathlib.Path | None = None,
    now: float | None = None,
    http_get: Callable[..., tuple[int | None, Any]] = _http_get_json,
) -> tuple[int, str]:
    """Run the full anti-standstill probe; return ``(exit_code, message)``."""
    resolved_env = dict(os.environ) if env is None else env
    now_ts = time.time() if now is None else float(now)

    activity = scan_activity(
        home=home,
        env=resolved_env,
        cwd=cwd,
        now=now_ts,
        quiet_seconds=quiet_seconds,
    )

    # 1. Per-project P0 stall check runs even when global activity looks fresh,
    #    so activity on another project cannot mask a dead P0.
    stalled_p0s = check_stalled_p0_beads(
        env=resolved_env,
        now=now_ts,
        p0_stall_seconds=p0_stall_seconds,
        claude_dir_activity=activity["claude_dir_activity"],
        http_get=http_get,
    )
    if stalled_p0s:
        top = stalled_p0s[0]
        age_h = top["age_s"] / 3600.0
        win_h = top["threshold_s"] / 3600.0
        proj_label = (
            f"{top['project_name']} ({top['project_id']})"
            if top["project_name"] != top["project_id"]
            else top["project_id"]
        )
        msg = (
            f"standstill probe: stalled P0 bead {top['bead_id']} on project "
            f"{proj_label} — 0 running sessions, last activity {age_h:.1f}h ago "
            f"(P0 stall window {win_h:.1f}h)."
        )
        if len(stalled_p0s) > 1:
            others = ", ".join(s["bead_id"] for s in stalled_p0s[1:4])
            msg += f" Also stalled: {others}."
        return (1, msg)

    # 2. Global provider-neutral genuine-turn quiet window check.
    if not activity["has_any_file"]:
        return (0, "")

    latest_ts = activity["latest_ts"]
    if latest_ts is None:
        return (
            1,
            "standstill probe: no genuine agent turn events found in transcript "
            f"files (quiet window {quiet_seconds / 3600.0:.1f}h).",
        )

    age_s = max(0.0, now_ts - latest_ts)
    if age_s > quiet_seconds:
        return (
            1,
            f"standstill probe: newest agent activity write {age_s / 3600.0:.1f}h "
            f"ago (quiet window {quiet_seconds / 3600.0:.1f}h).",
        )
    return (0, "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="WolfeDen zero-token anti-standstill watchdog probe"
    )
    parser.add_argument(
        "--quiet-seconds",
        type=float,
        default=DEFAULT_QUIET_SECONDS,
        help="Global quiet window in seconds before alerting (default: 14400)",
    )
    parser.add_argument(
        "--p0-stall-seconds",
        type=float,
        default=None,
        help="Per-project P0 stall window in seconds (default: env or 1800)",
    )
    args = parser.parse_args(argv)
    rc, msg = run_probe(
        quiet_seconds=args.quiet_seconds,
        p0_stall_seconds=args.p0_stall_seconds,
    )
    if msg:
        print(msg)
    return rc


if __name__ == "__main__":
    sys.exit(main())
