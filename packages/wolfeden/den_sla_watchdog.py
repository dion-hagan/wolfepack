"""Zero-token Den Lead SLA watchdog probe for WolfeDen (wp-4y0.55).

Pre-flight check for the ``builtin-den-sla`` schedule (see
``builtin_schedules.DEN_SLA_SCHEDULE_ID``). Runs locally every 30 minutes and
spends **zero LLM tokens** while the fleet is healthy: exit ``0`` means "no
SLA breach" and the scheduler skips the cron action; exit ``1`` prints a
compact diagnostic summary on stdout which the scheduler renders into the
``#den`` reply prompt (``{check_output}``).

Three breach classes are monitored (addendum ``brg_ee390d5bbf`` to
``brg_7439fc43db``):

1. **Stalled P0 beads** — any non-blocked ``in_progress`` P0 bead whose
   project has zero running sessions and whose latest project activity is
   older than ``DEN_SLA_P0_IDLE_MIN`` (default 30) minutes. Fully delegated
   to ``anti_standstill_probe.check_stalled_p0_beads`` so the portability,
   per-project enumeration fallback and fail-open rules stay in one place.
2. **Stranded Lead Alphas** — any live (non-archived, non-rotated) Lead
   Alpha session (``role`` in ``alpha`` / ``wolfe`` / ``orchestrator`` /
   ``den_lead``) with ``status == "done"``, zero running child sessions and
   an age between 15 minutes and 48 hours, whose last assistant text in
   ``<run_id>.events.jsonl`` is waiting on a background task — or which has
   a ``task_started`` event with ``is_backgrounded: true`` that never saw a
   completion marker.
3. **Stale Bridge memos** — unread memos in the per-project Bridge inboxes
   (``<projects root>/*/inbox.json``): ``#den`` memos unread for at least
   ``DEN_SLA_DEN_UNREAD_MIN`` (default 10) minutes, or high / urgent /
   CEO / Gate0 memos unread for at least ``DEN_SLA_HIGH_UNREAD_MIN``
   (default 30) minutes. Memos older than 24h are ignored, and non-``#den``
   memos are ignored when the project's Lead Alpha has already moved on
   (newer activity more than 5 minutes after memo creation).

Everything fails open: an unreachable / unauthorized / disabled API, a
missing directory or a malformed JSON file all resolve to "no findings"
rather than a false alarm. Stdlib-only.

Runnable as:
    python -m den_sla_watchdog [--p0-idle-min 30] [--den-unread-min 10]
                               [--high-unread-min 30]
    python packages/wolfeden/den_sla_watchdog.py
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import time
from typing import Any, Callable

import anti_standstill_probe as _asp

DEFAULT_P0_IDLE_MIN = 30
DEFAULT_DEN_UNREAD_MIN = 10
DEFAULT_HIGH_UNREAD_MIN = 30

#: Memos older than 24h are history, not an SLA breach.
MEMO_MAX_AGE_SECONDS = 86_400.0
#: A non-#den memo is exempt once the project's Lead Alpha shows activity
#: more than this many seconds after the memo was created (already moved on).
MEMO_EXEMPT_GRACE_SECONDS = 300.0
#: Age window for stranded-Lead-Alpha detection: 15 minutes to 48 hours.
STRANDED_MIN_AGE_SECONDS = 900.0
STRANDED_MAX_AGE_SECONDS = 172_800.0

#: Tail cap when scanning a ``<run_id>.events.jsonl`` for the wait signal.
EVENTS_SCAN_MAX_BYTES = 4_194_304

#: Project ids/slugs that denote the Den (bridge inbox directory or memo
#: recipient), matched case-insensitively.
DEN_PROJECT_IDS = frozenset({"den", "#den"})
#: Raw session roles that denote a Lead Alpha seat (mirrors the server's
#: ``_ROLE_ALIASES`` alpha family).
LEAD_ALPHA_ROLES = frozenset({"alpha", "wolfe", "orchestrator", "den_lead"})
#: Bridge memo priorities that breach at the high/urgent threshold.
HIGH_MEMO_PRIORITIES = frozenset({"high", "urgent"})

#: wp-4y0.69: a stranded-wait signal needs BOTH a waiting verb AND a reference
#: to agent/background work in the SAME clause. The old single regex matched a
#: generic preposition (``on|for|until|when``) and false-flagged active alphas
#: that were simply waiting on a human ("waiting on Dion", "awaiting CEO",
#: "standing by for your call"). Human/CEO phrasing is never a stranded signal.
_WAIT_VERB_RE = re.compile(
    r"\b(?:wait\w*|await\w*|pending|on[- ]hold|holding|stand\w*\s+by)\b",
    re.IGNORECASE,
)
_AGENT_WORK_RE = re.compile(
    r"\b(?:background|task|agent|pup|beta|reviewer|subagent|worker|run|"
    r"build|test|benchmark|callback|completion)\b",
    re.IGNORECASE,
)
#: Human targets: when one appears BEFORE the first agent-work keyword in a
#: clause, the clause is about waiting on a human, not on background work.
_HUMAN_TARGET_RE = re.compile(
    r"\b(?:ceo|dion|user|human|manager|owner|operator|directive|your|you|"
    r"approval|approve|sign\w*[- ]?off|gate[\s-]?0)\b",
    re.IGNORECASE,
)
#: Only the CLOSING text counts as a wait signal (the last ~400 chars).
_WAITING_TAIL_CHARS = 400
#: Negations that are NOT a wait signal ("won't wait", "not pending");
#: stripped from the text before the wait-clause scan runs.
_NOT_WAITING_RE = re.compile(
    r"\b(won't|will not|wouldn't|shouldn't|didn't|doesn't|don't|not|never|"
    r"no longer)\s+(wait\w*|pending|hold\w*|block\w*|stall\w*)",
    re.IGNORECASE,
)
#: CEO / Gate0 memos breach like high/urgent memos regardless of priority.
_CEO_GATE_RE = re.compile(r"\bceo\b|\bgate[\s-]?0\b", re.IGNORECASE)
_DEN_LEAD_LABEL_RE = re.compile(r"\bden[\s_-]*lead\b", re.IGNORECASE)

#: Event types (lowercased) that open a background-task wait.
_TASK_START_TYPES = frozenset(
    {"task_started", "task_start", "background_task_started", "agent_task_started"}
)
#: Event types (lowercased) that close a background-task wait; a user event
#: whose text contains ``<task-notification`` also closes one.
_TASK_END_TYPES = frozenset(
    {
        "task_completed",
        "task_complete",
        "task_finished",
        "task_done",
        "task_result",
        "agent_task_completed",
        "background_task_completed",
    }
)
_TASK_NOTIFICATION_MARK = "<task-notification"


def _env_float(env: dict[str, str], key: str, default: float) -> float:
    raw = str(env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _resolve_api_base(env: dict[str, str]) -> str:
    """Resolve the WolfeDen API base, honouring disabled sentinel values."""
    raw = env.get("DEN_SLA_API_BASE")
    if raw is None:
        raw = env.get("WOLFEDEN_API_BASE", _asp.DEFAULT_API_BASE)
    base = str(raw or "").strip().rstrip("/")
    if base.lower() in _asp._DISABLED_API_VALUES:
        return ""
    return base


def _http_settings(env: dict[str, str]) -> tuple[float, str]:
    timeout_s = _env_float(
        env, "DEN_SLA_HTTP_TIMEOUT", _asp.DEFAULT_HTTP_TIMEOUT_SECONDS
    )
    token = (
        str(env.get("DEN_SLA_API_TOKEN") or "").strip()
        or str(env.get("WOLFEDEN_API_TOKEN") or "").strip()
    )
    return timeout_s, token


def _derived_env(env: dict[str, str], api_base: str) -> dict[str, str]:
    """Map the DEN_SLA API knobs onto the anti-standstill P0 delegate's.

    ``ANTI_STANDSTILL_API_BASE`` is dropped so a stale anti-standstill
    override cannot redirect the P0 fetch, and the resolved base is written
    as ``WOLFEDEN_API_BASE`` (an empty base keeps the delegate disabled too).
    """
    derived = dict(env)
    derived.pop("ANTI_STANDSTILL_API_BASE", None)
    derived["WOLFEDEN_API_BASE"] = api_base
    return derived


def _safe_cwd() -> pathlib.Path | None:
    try:
        return pathlib.Path.cwd()
    except OSError:
        return None


def _clip_one_line(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _read_text_safe(path: pathlib.Path) -> str | None:
    """Read a small JSON file, returning ``None`` on any read/decode error."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _fetch_fleet_state(
    api_base: str,
    *,
    env: dict[str, str],
    http_get: Callable[..., tuple[int | None, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return ``(sessions, thread_projects)`` from the local API; fail open."""
    if not api_base:
        return [], {}
    timeout_s, token = _http_settings(env)
    status, payload = http_get(
        f"{api_base}/api/sessions?include_archived=0", timeout=timeout_s, token=token
    )
    if status != 200:
        return [], {}
    raw_sessions = payload.get("sessions") if isinstance(payload, dict) else payload
    sessions = (
        [s for s in raw_sessions if isinstance(s, dict)]
        if isinstance(raw_sessions, list)
        else []
    )
    thread_projects: dict[str, str] = {}
    if isinstance(payload, dict) and isinstance(payload.get("thread_projects"), dict):
        thread_projects = {
            str(k): str(v) for k, v in payload["thread_projects"].items()
        }
    return sessions, thread_projects


def _is_lead_alpha(session: dict[str, Any]) -> bool:
    return str(session.get("role") or "").strip().lower() in LEAD_ALPHA_ROLES


def _norm_id_forms(raw: Any) -> set[str]:
    """Return normalized match forms for a session/run id.

    Harness ids may appear as either ``harness:<rid>`` or bare ``<rid>``;
    non-harness ids (e.g. ``claude:<uuid>``) match verbatim only.
    """
    val = str(raw or "").strip()
    if not val:
        return set()
    if val.startswith("harness:"):
        bare = val[len("harness:") :].strip()
        return {val, bare} if bare else {val}
    if ":" in val:
        return {val}
    return {val, f"harness:{val}"}


def _record_id_forms(session: dict[str, Any]) -> set[str]:
    forms: set[str] = set()
    for key in ("id", "run_id", "_run_id"):
        forms.update(_norm_id_forms(session.get(key)))
    for alias in session.get("alias_ids") or ():
        if isinstance(alias, str):
            forms.update(_norm_id_forms(alias))
    return forms


def _is_archived(
    session: dict[str, Any],
    archived_ids: set[str] | frozenset[str] | None = None,
) -> bool:
    if session.get("archived") is True or session.get("is_archived") is True:
        return True
    if archived_ids and (_record_id_forms(session) & archived_ids):
        return True
    return False


def _load_archived_ids(home: pathlib.Path, env: dict[str, str]) -> set[str]:
    """Load archived session ids from ``wolfeden.json`` (normalized forms)."""
    candidates: list[pathlib.Path] = []
    cfg_override = str(env.get("WOLFEDEN_CONFIG_PATH") or "").strip()
    if cfg_override:
        candidates.append(pathlib.Path(cfg_override).expanduser())
    claude_home = str(env.get("CLAUDE_HOME") or "").strip()
    if claude_home:
        candidates.append(pathlib.Path(claude_home).expanduser() / "wolfeden.json")
    candidates.append(home / ".claude" / "wolfeden.json")
    for path in candidates:
        if not _asp._is_file_safe(path):
            continue
        raw = _read_text_safe(path)
        if raw is None:
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        out: set[str] = set()
        for item in payload.get("archived_ids") or ():
            if isinstance(item, str) and item.strip():
                out.update(_norm_id_forms(item))
        return out
    return set()


def _den_lead_config_path(home: pathlib.Path, env: dict[str, str]) -> pathlib.Path:
    override = str(env.get("WOLFEPACK_DEN_LEAD_PATH") or "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    proj_override = str(
        env.get("DEN_SLA_PROJECTS_DIR") or env.get("WOLFEPACK_PROJECTS_DIR") or ""
    ).strip()
    if proj_override:
        return pathlib.Path(proj_override).expanduser().parent / "den-lead.json"
    return home / ".wolfepack" / "den-lead.json"


def _fetch_den_lead_thread_id(
    api_base: str,
    *,
    env: dict[str, str],
    http_get: Callable[..., tuple[int | None, Any]],
) -> str:
    """Return configured Den Lead ``thread_id`` from ``/api/den-lead``; fail open."""
    if not api_base:
        return ""
    timeout_s, token = _http_settings(env)
    status, payload = http_get(
        f"{api_base}/api/den-lead", timeout=timeout_s, token=token
    )
    if status != 200 or not isinstance(payload, dict):
        return ""
    dl = payload.get("den_lead") if isinstance(payload.get("den_lead"), dict) else payload
    return str(dl.get("thread_id") or "").strip()


def _load_den_lead_thread_id(home: pathlib.Path, env: dict[str, str]) -> str:
    """Load configured Den Lead ``thread_id`` from ``den-lead.json``; fail open."""
    path = _den_lead_config_path(home, env)
    if not _asp._is_file_safe(path):
        return ""
    raw = _read_text_safe(path)
    if raw is None:
        return ""
    try:
        payload = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("thread_id") or "").strip()


def _is_den_lead_record(session: dict[str, Any]) -> bool:
    """True when ``session`` represents a Den Lead seat (current or historical)."""
    if str(session.get("role") or "").strip().lower() == "den_lead":
        return True
    if str(session.get("tier") or "").strip().lower() == "den_lead":
        return True
    if session.get("is_den_lead") is True:
        return True
    if str(session.get("scope") or "").strip().lower() == "den":
        return True
    for key in ("display_title", "label", "title"):
        val = str(session.get(key) or "").strip()
        if val and _DEN_LEAD_LABEL_RE.search(val):
            return True
    return False


def _build_rotation_index(records: list[dict[str, Any]]) -> tuple[dict[str, str], set[str]]:
    """Build ``(rotated_to_by_form, superseded_forms)`` across API + disk records.

    Handles both forward (``rotated_to``) and reverse (``rotated_from``) links so
    a rotated/superseded shift is excluded even if one side of the link is stale.
    """
    rotated_to_by_form: dict[str, str] = {}
    superseded_forms: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec_forms = _record_id_forms(rec)
        rot_to = str(rec.get("rotated_to") or "").strip()
        if rot_to:
            superseded_forms.update(rec_forms)
            for form in rec_forms:
                rotated_to_by_form.setdefault(form, rot_to)
        rot_from = str(rec.get("rotated_from") or "").strip()
        if rot_from:
            from_forms = _norm_id_forms(rot_from)
            superseded_forms.update(from_forms)
            target = str(rec.get("id") or "").strip() or str(rec.get("_run_id") or "").strip()
            if target:
                for form in from_forms:
                    rotated_to_by_form.setdefault(form, target)
    return rotated_to_by_form, superseded_forms


def _resolve_active_den_lead_leaf_tid(
    root_tid: str,
    rotated_to_by_form: dict[str, str],
    *,
    max_hops: int = 16,
) -> tuple[str, set[str]]:
    """Walk ``rotated_to`` hops from ``root_tid`` to the canonical leaf id.

    Returns ``(leaf_tid, ancestor_forms)`` where ``ancestor_forms`` holds every
    normalized id form visited strictly before the terminal leaf.
    """
    cur = str(root_tid or "").strip()
    if not cur:
        return "", set()
    visited: set[str] = set()
    ancestors: set[str] = set()
    for _ in range(max_hops):
        forms = _norm_id_forms(cur)
        if forms & visited:
            break
        nxt = ""
        for form in sorted(forms):
            cand = rotated_to_by_form.get(form, "")
            if cand:
                nxt = cand
                break
        if not nxt:
            break
        visited.update(forms)
        if _norm_id_forms(nxt) & visited:
            break
        ancestors.update(forms)
        cur = nxt
    return cur, ancestors


def _identity_keys(session: dict[str, Any]) -> set[str]:
    """Every id form a session (or one of its children) can be referenced by."""
    keys: set[str] = set()
    for key in ("id", "run_id", "session_id", "agy_conversation_id"):
        v = str(session.get(key) or "").strip()
        if v:
            keys.add(v)
    for prior in session.get("prior_session_ids") or ():
        if isinstance(prior, str) and prior.strip():
            keys.add(prior.strip())
    return keys


def _candidate_run_ids(session: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    sid = str(session.get("id") or "").strip()
    if sid.startswith("harness:"):
        rid = sid[len("harness:") :].strip()
        if rid:
            ids.add(rid)
    rid = str(session.get("run_id") or "").strip()
    if rid:
        ids.add(rid)
    return ids


def _candidate_age_seconds(rec: dict[str, Any], now_ts: float) -> float | None:
    """Idle age = seconds since the MOST RECENT activity timestamp.

    wp-4y0.69: the old ordered scan let ``started_at`` always win, so a thread
    that started 45m ago but posted 2m ago looked stranded. Idle age now comes
    from the newest of ``updated_at`` / ``last_activity_at`` / ``finished_at`` /
    ``completed_at``; ``started_at`` / ``created_at`` are only a fallback when
    no activity timestamp exists at all.
    """
    latest: float | None = None
    for key in ("updated_at", "last_activity_at", "finished_at", "completed_at"):
        ts = _asp.parse_timestamp(rec.get(key))
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    if latest is None:
        for key in ("started_at", "created_at"):
            ts = _asp.parse_timestamp(rec.get(key))
            if ts is not None and (latest is None or ts > latest):
                latest = ts
    if latest is None:
        return None
    return max(0.0, now_ts - latest)


def _latest_events_age(
    runs_dirs: list[pathlib.Path], run_ids: set[str], now_ts: float
) -> float | None:
    """Age (seconds) of the freshest ``<rid>.events.jsonl`` mtime, if any.

    wp-4y0.69: the events file is written on every event, so its mtime is the
    freshest activity signal — newer than a lagging metadata ``updated_at``.
    """
    latest: float | None = None
    for d in runs_dirs:
        for rid in run_ids:
            mt = _asp._stat_mtime(d / f"{rid}.events.jsonl")
            if mt is not None and (latest is None or mt > latest):
                latest = mt
    if latest is None:
        return None
    return max(0.0, now_ts - latest)


def _runs_meta_records(
    home: pathlib.Path,
    env: dict[str, str],
    cwd: pathlib.Path | None,
) -> list[dict[str, Any]]:
    """Fallback candidate pool: scan ``*.meta.json`` in the harness runs dirs."""
    out: list[dict[str, Any]] = []
    for d in _asp._harness_runs_dirs(home, env, cwd):
        if not _asp._is_dir_safe(d):
            continue
        try:
            entries = sorted(d.glob("*.meta.json"))
        except OSError:
            continue
        for mp in entries:
            raw = _read_text_safe(mp)
            if raw is None:
                continue
            try:
                meta = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(meta, dict):
                continue
            rec = dict(meta)
            rid = str(meta.get("run_id") or "").strip() or mp.name[: -len(".meta.json")]
            rec["_run_id"] = rid
            rec.setdefault("id", f"harness:{rid}" if rid else "")
            out.append(rec)
    return out


def _extract_assistant_text(ev: dict[str, Any]) -> str:
    msg = ev.get("message")
    msg = msg if isinstance(msg, dict) else {}
    content = msg.get("content")
    if content is None:
        content = ev.get("content")
    chunks: list[str] = []
    if isinstance(content, str):
        chunks.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if str(block.get("type") or "").strip().lower() != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
    if not chunks:
        v = ev.get("text")
        if isinstance(v, str) and v.strip():
            chunks.append(v.strip())
    return "\n".join(chunks).strip()


def _is_backgrounded(ev: dict[str, Any]) -> bool:
    if ev.get("is_backgrounded") is True:
        return True
    for key in ("task", "data", "payload", "details"):
        nested = ev.get(key)
        if isinstance(nested, dict) and nested.get("is_backgrounded") is True:
            return True
    return False


def _task_id_of(ev: dict[str, Any]) -> str | None:
    direct = str(ev.get("task_id") or "").strip()
    if direct:
        return direct
    for key in ("task", "data", "payload", "details"):
        nested = ev.get(key)
        if isinstance(nested, dict):
            v = str(nested.get("task_id") or nested.get("id") or "").strip()
            if v:
                return v
    return None


def _read_tail_text(path: pathlib.Path, max_bytes: int) -> str | None:
    st = _asp._safe(path.stat)
    if st is None:
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            if st.st_size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
                chunk = fh.read()
                # Drop the potentially partial leading line.
                nl = chunk.find("\n")
                return chunk[nl + 1 :] if nl >= 0 else chunk
            return fh.read()
    except OSError:
        return None


def _scan_events_file(path: pathlib.Path) -> tuple[str, int]:
    """Return ``(last_assistant_text, unmatched_backgrounded_task_count)``."""
    raw = _read_tail_text(path, EVENTS_SCAN_MAX_BYTES)
    if raw is None:
        return "", 0
    last_text = ""
    pending: list[str | None] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = (
            str(ev.get("type") or ev.get("event") or ev.get("name") or "")
            .strip()
            .lower()
        )
        if ev_type == "harness_rotation":
            if str(ev.get("direction") or "").strip().lower() == "retired":
                return "", 0
            continue
        if ev_type == "assistant":
            text = _extract_assistant_text(ev)
            if text:
                last_text = text
            continue
        if ev_type in _TASK_START_TYPES:
            if _is_backgrounded(ev):
                pending.append(_task_id_of(ev))
            continue
        if ev_type in _TASK_END_TYPES:
            _close_pending(pending, _task_id_of(ev))
            continue
        if ev_type == "user":
            text = _extract_assistant_text(ev)
            if _TASK_NOTIFICATION_MARK in text:
                _close_pending(pending, None)
    return last_text, len(pending)


def _close_pending(pending: list[str | None], task_id: str | None) -> None:
    if not pending:
        return
    if task_id and task_id in pending:
        pending.remove(task_id)
    else:
        pending.pop(0)


def _text_indicates_waiting(text: str) -> bool:
    """wp-4y0.69: only the CLOSING text counts, and only a clause naming BOTH a
    waiting verb and agent/background work. Human phrasing ("waiting on Dion",
    "awaiting CEO", "standing by for your call") never counts as a stranded
    signal, so an active alpha is not false-flagged right after a turn."""
    cleaned = _NOT_WAITING_RE.sub(" ", text or "")
    tail = cleaned[-_WAITING_TAIL_CHARS:]
    for clause in re.split(r"[.!?\n]+", tail):
        clause = clause.strip()
        if not clause or not _WAIT_VERB_RE.search(clause):
            continue
        work = _AGENT_WORK_RE.search(clause)
        if work is None:
            continue
        human = _HUMAN_TARGET_RE.search(clause)
        if human is not None and human.start() < work.start():
            continue
        return True
    return False


def _probe_events_for_wait(
    runs_dirs: list[pathlib.Path],
    run_ids: set[str],
    *,
    allow_text: bool = True,
) -> tuple[bool, str]:
    """Look for the wait signal in a run's events file(s); fail open.

    wp-4y0.69: an unmatched ``is_backgrounded`` task event always signals, but
    the text-based wait scan is gated by ``allow_text`` — a thread whose
    ``status_preview_kind`` is ``"action"`` (explicitly waiting on a human) is
    not text-scanned, so "waiting on Dion" style closings never false-fire.
    """
    if not run_ids:
        return False, ""
    for d in runs_dirs:
        for rid in sorted(run_ids):
            path = d / f"{rid}.events.jsonl"
            if not _asp._is_file_safe(path):
                continue
            last_text, unmatched = _scan_events_file(path)
            if unmatched:
                return (
                    True,
                    f"{unmatched} backgrounded task(s) never reported completion",
                )
            if allow_text and _text_indicates_waiting(last_text):
                snippet = _clip_one_line(last_text, 140)
                return True, f'last assistant text waits on background work: "{snippet}"'
    return False, ""


def check_stranded_lead_alphas(
    *,
    env: dict[str, str] | None = None,
    now: float | None = None,
    home: pathlib.Path | None = None,
    cwd: pathlib.Path | None = None,
    sessions: list[dict[str, Any]] | None = None,
    thread_projects: dict[str, str] | None = None,
    active_den_lead_leaf_tid: str | None = None,
    archived_ids: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Return done-but-stranded Lead Alpha sessions waiting on background work.

    ``sessions`` is the caller's already-fetched API session pool; when it is
    empty the candidate pool falls back to ``*.meta.json`` scans of the
    harness runs dirs. Rotated, archived, superseded, and non-canonical Den
    Lead threads (``tid != active_den_lead_leaf_tid``) are always excluded.
    Each finding: ``{session_id, role, age_s, detail}``.
    """
    resolved_env = dict(os.environ) if env is None else env
    now_ts = time.time() if now is None else float(now)
    resolved_home = home if home is not None else pathlib.Path.home()
    resolved_cwd = cwd if cwd is not None else _safe_cwd()

    disk_records = _runs_meta_records(resolved_home, resolved_env, resolved_cwd)
    pool = [s for s in (sessions or []) if isinstance(s, dict)]
    if not pool:
        pool = disk_records
        all_records = disk_records
    else:
        all_records = pool + disk_records

    effective_archived: set[str] = set()
    if archived_ids is not None:
        for item in archived_ids:
            effective_archived.update(_norm_id_forms(item))
    else:
        effective_archived = _load_archived_ids(resolved_home, resolved_env)

    rotated_to_by_form, superseded_forms = _build_rotation_index(all_records)
    raw_dl_tid = (
        str(active_den_lead_leaf_tid or "").strip()
        if active_den_lead_leaf_tid is not None
        else _load_den_lead_thread_id(resolved_home, resolved_env)
    )
    leaf_tid, ancestor_forms = _resolve_active_den_lead_leaf_tid(
        raw_dl_tid, rotated_to_by_form
    )
    leaf_forms = _norm_id_forms(leaf_tid) if leaf_tid else set()

    candidates: list[tuple[dict[str, Any], float, set[str]]] = []
    for rec in pool:
        if _is_archived(rec, effective_archived) or not _is_lead_alpha(rec):
            continue
        if str(rec.get("status") or "").strip().lower() != "done":
            continue
        # A rotated or superseded session is not the live leaf; its successor is.
        if str(rec.get("rotated_to") or "").strip():
            continue
        rec_forms = _record_id_forms(rec)
        if rec_forms & superseded_forms:
            continue
        if leaf_forms:
            if rec_forms & ancestor_forms:
                continue
            if _is_den_lead_record(rec) and not (rec_forms & leaf_forms):
                continue
        age_s = _candidate_age_seconds(rec, now_ts)
        if age_s is None:
            continue
        if age_s < STRANDED_MIN_AGE_SECONDS or age_s > STRANDED_MAX_AGE_SECONDS:
            continue
        keys = _identity_keys(rec)
        if not keys:
            continue
        candidates.append((rec, age_s, keys))
    if not candidates:
        return []

    findings: list[dict[str, Any]] = []
    runs_dirs = _asp._harness_runs_dirs(resolved_home, resolved_env, resolved_cwd)
    for rec, age_s, keys in candidates:
        run_ids = _candidate_run_ids(rec)
        # wp-4y0.69: the events-file mtime is the freshest activity signal — a
        # thread that wrote an event seconds ago is not idle-stranded even when
        # its metadata ``updated_at`` lags. Refine the idle age and re-gate.
        ev_age = _latest_events_age(runs_dirs, run_ids, now_ts)
        if ev_age is not None:
            age_s = min(age_s, ev_age)
            if age_s < STRANDED_MIN_AGE_SECONDS or age_s > STRANDED_MAX_AGE_SECONDS:
                continue
        child_running = 0
        for other in pool:
            if not isinstance(other, dict):
                continue
            parent = str(other.get("parent_id") or other.get("parent_session_id") or "").strip()
            if parent and parent in keys and _asp._is_session_running(other):
                child_running += 1
        if child_running > 0:
            continue
        # wp-4y0.69: skip the text-based wait scan when the session preview says
        # it is explicitly waiting on a human (``status_preview_kind == "action"``);
        # an unmatched backgrounded task event still signals.
        allow_text = str(rec.get("status_preview_kind") or "").strip().lower() != "action"
        signal, detail = _probe_events_for_wait(runs_dirs, run_ids, allow_text=allow_text)
        if not signal:
            continue
        findings.append(
            {
                "session_id": str(rec.get("id") or "").strip() or rec.get("_run_id") or "?",
                "role": str(rec.get("role") or "").strip().lower() or "alpha",
                "age_s": age_s,
                "detail": detail,
            }
        )

    findings.sort(key=lambda f: f["age_s"], reverse=True)
    return findings


def _projects_root(home: pathlib.Path, env: dict[str, str]) -> pathlib.Path:
    override = str(
        env.get("DEN_SLA_PROJECTS_DIR") or env.get("WOLFEPACK_PROJECTS_DIR") or ""
    ).strip()
    if override:
        return pathlib.Path(override).expanduser()
    return home / ".wolfepack" / "projects"


def _read_inbox_messages(path: pathlib.Path) -> list[dict[str, Any]]:
    raw = _read_text_safe(path)
    if raw is None:
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        return []
    if isinstance(payload, dict):
        items = payload.get("messages")
    elif isinstance(payload, list):
        items = payload
    else:
        items = []
    return [m for m in items if isinstance(m, dict)] if isinstance(items, list) else []


def _is_den_memo(project_dir_name: str, memo: dict[str, Any]) -> bool:
    if project_dir_name.strip().lower() in DEN_PROJECT_IDS:
        return True
    return str(memo.get("to_project_id") or "").strip().lower() in DEN_PROJECT_IDS


def _alpha_activity_by_project(
    sessions: list[dict[str, Any]],
    thread_projects: dict[str, str],
) -> dict[str, float]:
    """Newest Lead Alpha activity epoch per project (for the moved-on exemption)."""
    out: dict[str, float] = {}
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        if _is_archived(sess) or not _is_lead_alpha(sess):
            continue
        pid = _asp._extract_session_project_id(sess, thread_projects)
        if not pid:
            continue
        ts = _asp._extract_session_timestamp(sess)
        if ts is None:
            continue
        if pid not in out or ts > out[pid]:
            out[pid] = ts
    return out


def check_stale_bridge_memos(
    *,
    env: dict[str, str] | None = None,
    now: float | None = None,
    home: pathlib.Path | None = None,
    alpha_activity: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Return unread Bridge memos that breached their SLA window.

    Each finding: ``{project_id, memo_id, memo_class, age_s, priority,
    subject}``. Fails open on a missing or malformed projects root.
    """
    resolved_env = dict(os.environ) if env is None else env
    now_ts = time.time() if now is None else float(now)
    resolved_home = home if home is not None else pathlib.Path.home()
    alpha_activity = alpha_activity or {}

    root = _projects_root(resolved_home, resolved_env)
    if not _asp._is_dir_safe(root):
        return []
    den_threshold = (
        _env_float(resolved_env, "DEN_SLA_DEN_UNREAD_MIN", DEFAULT_DEN_UNREAD_MIN)
        * 60.0
    )
    high_threshold = (
        _env_float(resolved_env, "DEN_SLA_HIGH_UNREAD_MIN", DEFAULT_HIGH_UNREAD_MIN)
        * 60.0
    )

    try:
        project_dirs = sorted(p for p in root.iterdir() if _asp._is_dir_safe(p))
    except OSError:
        return []

    findings: list[dict[str, Any]] = []
    for pdir in project_dirs:
        inbox = pdir / "inbox.json"
        if not _asp._is_file_safe(inbox):
            continue
        for memo in _read_inbox_messages(inbox):
            if str(memo.get("status") or "unread").strip().lower() != "unread":
                continue
            created = _asp.parse_timestamp(memo.get("created_at"))
            if created is None:
                continue
            age_s = max(0.0, now_ts - created)
            if age_s > MEMO_MAX_AGE_SECONDS:
                continue
            priority = str(memo.get("priority") or "").strip().lower()
            subject = str(memo.get("subject") or "").strip()
            memo_id = str(memo.get("id") or "?").strip()

            if _is_den_memo(pdir.name, memo):
                if age_s >= den_threshold:
                    findings.append(
                        {
                            "project_id": pdir.name,
                            "memo_id": memo_id,
                            "memo_class": "#den",
                            "age_s": age_s,
                            "priority": priority or "normal",
                            "subject": _clip_one_line(subject, 100),
                        }
                    )
                continue

            # Non-#den: exempt when the project's Lead Alpha already moved on.
            alpha_ts = alpha_activity.get(pdir.name)
            if alpha_ts is not None and created + MEMO_EXEMPT_GRACE_SECONDS < alpha_ts:
                continue

            body_blob = f"{subject} {memo.get('body') or ''}"
            is_high = priority in HIGH_MEMO_PRIORITIES or bool(
                _CEO_GATE_RE.search(body_blob)
            )
            if is_high and age_s >= high_threshold:
                findings.append(
                    {
                        "project_id": pdir.name,
                        "memo_id": memo_id,
                        "memo_class": priority or "ceo/gate0",
                        "age_s": age_s,
                        "priority": priority or "normal",
                        "subject": _clip_one_line(subject, 100),
                    }
                )

    findings.sort(key=lambda f: f["age_s"], reverse=True)
    return findings


def _format_section(header: str, items: list[str], limit: int = 3) -> str:
    top = items[:limit]
    suffix = f" (+{len(items) - len(top)} more)" if len(items) > len(top) else ""
    return f"{header}: " + ", ".join(top) + suffix


def run_probe(
    *,
    home: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    cwd: pathlib.Path | None = None,
    now: float | None = None,
    http_get: Callable[..., tuple[int | None, Any]] = _asp._http_get_json,
) -> tuple[int, str]:
    """Run all three SLA checks; return ``(exit_code, message)``.

    ``0`` = healthy (the scheduler skips the zero-token cron action).
    ``1`` = at least one breach; ``message`` is the compact diagnostic
    summary rendered into the ``#den`` reply prompt as ``{check_output}``.
    """
    resolved_env = dict(os.environ) if env is None else env
    now_ts = time.time() if now is None else float(now)
    resolved_home = home if home is not None else pathlib.Path.home()
    resolved_cwd = cwd if cwd is not None else _safe_cwd()

    api_base = _resolve_api_base(resolved_env)
    try:
        sessions, thread_projects = _fetch_fleet_state(
            api_base, env=resolved_env, http_get=http_get
        )
    except Exception:
        sessions, thread_projects = [], {}
    try:
        api_dl_tid = _fetch_den_lead_thread_id(
            api_base, env=resolved_env, http_get=http_get
        )
    except Exception:
        api_dl_tid = ""
    dl_tid = api_dl_tid or None

    sections: list[str] = []

    # (a) Stalled P0 beads — delegated to the anti-standstill probe with the
    # Den SLA idle window in place of its own P0 stall window.
    try:
        p0_idle_s = (
            _env_float(resolved_env, "DEN_SLA_P0_IDLE_MIN", DEFAULT_P0_IDLE_MIN)
            * 60.0
        )
        activity = _asp.scan_activity(
            home=resolved_home,
            env=resolved_env,
            cwd=resolved_cwd,
            now=now_ts,
        )
        p0_findings = _asp.check_stalled_p0_beads(
            env=_derived_env(resolved_env, api_base),
            now=now_ts,
            p0_stall_seconds=p0_idle_s,
            claude_dir_activity=activity.get("claude_dir_activity"),
            http_get=http_get,
        )
    except Exception:
        p0_findings = []
    if p0_findings:
        sections.append(
            _format_section(
                f"stalled P0 beads ({len(p0_findings)})",
                [
                    f"{f['bead_id']} on {f['project_id']} idle "
                    f"{f['age_s'] / 60.0:.0f}m"
                    for f in p0_findings
                ],
            )
        )

    # (b) Stranded Lead Alphas.
    try:
        stranded = check_stranded_lead_alphas(
            env=resolved_env,
            now=now_ts,
            home=resolved_home,
            cwd=resolved_cwd,
            sessions=sessions,
            thread_projects=thread_projects,
            active_den_lead_leaf_tid=dl_tid,
        )
    except Exception:
        stranded = []
    if stranded:
        sections.append(
            _format_section(
                f"stranded Lead Alphas ({len(stranded)})",
                [
                    f"{f['session_id']} idle {f['age_s'] / 60.0:.0f}m "
                    f"({f['detail']})"
                    for f in stranded
                ],
            )
        )

    # (c) Stale Bridge memos.
    try:
        memos = check_stale_bridge_memos(
            env=resolved_env,
            now=now_ts,
            home=resolved_home,
            alpha_activity=_alpha_activity_by_project(sessions, thread_projects),
        )
    except Exception:
        memos = []
    if memos:
        sections.append(
            _format_section(
                f"stale Bridge memos ({len(memos)})",
                [
                    f"{f['memo_id']} -> {f['project_id']} ({f['memo_class']}) "
                    f"unread {f['age_s'] / 60.0:.0f}m"
                    for f in memos
                ],
            )
        )

    if not sections:
        return (0, "")
    return (1, "den-sla: " + "; ".join(sections))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="WolfeDen zero-token Den Lead SLA watchdog probe"
    )
    parser.add_argument(
        "--p0-idle-min",
        type=float,
        default=None,
        help="Stalled-P0 idle window in minutes (default: env DEN_SLA_P0_IDLE_MIN or 30)",
    )
    parser.add_argument(
        "--den-unread-min",
        type=float,
        default=None,
        help="#den unread alert window in minutes (default: env DEN_SLA_DEN_UNREAD_MIN or 10)",
    )
    parser.add_argument(
        "--high-unread-min",
        type=float,
        default=None,
        help="High/urgent unread alert window in minutes (default: env DEN_SLA_HIGH_UNREAD_MIN or 30)",
    )
    args = parser.parse_args(argv)
    env = dict(os.environ)
    if args.p0_idle_min is not None:
        env["DEN_SLA_P0_IDLE_MIN"] = str(args.p0_idle_min)
    if args.den_unread_min is not None:
        env["DEN_SLA_DEN_UNREAD_MIN"] = str(args.den_unread_min)
    if args.high_unread_min is not None:
        env["DEN_SLA_HIGH_UNREAD_MIN"] = str(args.high_unread_min)
    rc, msg = run_probe(env=env)
    if msg:
        print(msg)
    return rc


if __name__ == "__main__":
    sys.exit(main())