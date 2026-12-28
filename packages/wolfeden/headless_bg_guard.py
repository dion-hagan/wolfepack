#!/usr/bin/env python3
"""Headless background-task stranding guard (wp-4y0.53).

A headless Alpha/Beta/Den-Lead run that starts a Claude
``Bash(..., run_in_background=True)`` task and then ends its turn strands
the work silently: ``end_turn`` exits the process immediately, so the
task's completion callback can never arrive. This module is the detection
half of the fix (the prevention half is the ``headless_no_bg`` critical
checklist line in :mod:`bootstrap_contract`):

* :func:`detect_unmatched_background_tasks` scans the latest turn of a
  harness ``<run_id>.events.jsonl`` for background work that ended the
  turn still open, and
* :func:`maybe_flag_and_nudge_stranded_bg_run` records the detection on
  the run meta and, at most ``max_nudges`` times per ``turn_seq`` (never
  a loop), delivers one ``[Headless Background Task Guard]`` nudge to the
  session through the caller-supplied ``deliver_fn``.

Stdlib only; every path arrives from the caller (no home-state reads) and
every failure mode degrades to a structured ``{"nudged": False, ...}``
result -- the guard never raises into its caller and never blocks the
settling thread (the server wiring runs it on a daemon thread).

Detection shapes (either one alone strands the run):

(a) a ``task_started`` event (``type`` or ``subtype``) carrying
    ``is_backgrounded: true`` whose ``task_id`` has no later
    ``task_notification`` event in the same turn window;
(b) an ``assistant`` ``Bash`` ``tool_use`` block with
    ``input.run_in_background`` true whose tool-use id has no later
    ``task_notification`` (matched by ``tool_use_id`` or ``task_id``).

The scan window is everything after the last ``harness_user`` event (the
newest turn), or the whole file when no turn opener exists. A
``task_notification`` (``type`` or ``subtype``, carrying ``task_id``
and/or ``tool_use_id``) closes the matching open item; anything still
open when the file ends (the turn's ``result`` or EOF) is stranded.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import tempfile
from contextlib import nullcontext

#: Marker every guard nudge carries, so sessions and operators can tell
#: the nudge apart from ordinary callbacks.
GUARD_MARKER = "[Headless Background Task Guard]"

#: Seats whose settled turn may receive the nudge. Pups and reviewers
#: never qualify: their work ends at the parent boundary and they never
#: own a headless turn, so the guard can never loop on them.
NUDGE_ELIGIBLE_ROLES = frozenset({"alpha", "beta", "den_lead", "manager", "wolfe"})

#: Role spellings folded before the eligibility check (mirrors the
#: bootstrap contract's alias table for the heads-of-state seats).
_ROLE_ALIASES = {
    "wolfe": "alpha",
    "lead_alpha": "alpha",
    "lead": "alpha",
    "denlead": "den_lead",
}

#: The default per-turn nudge cap. One nudge per ``turn_seq`` is the
#: anti-loop invariant: a nudge turn that strands again finds the cap
#: already spent and is left alone.
DEFAULT_MAX_NUDGES = 1

#: Run-meta fields the guard owns (telemetry only; no session-list
#: rendering reads them). ``bg_stranded_task_ids`` carries the open task
#: ids and the unmatched background Bash tool-use ids together.
META_DETECTED_AT = "bg_stranded_detected_at"
META_TASK_IDS = "bg_stranded_task_ids"
META_NUDGE_COUNT = "bg_stranded_nudge_count"
META_NUDGED_TURN_SEQ = "bg_stranded_nudged_turn_seq"

#: How many open ids the nudge text lists before collapsing the rest.
_NUDGE_LISTING_CAP = 6


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _normalize_role(role) -> str:
    norm = str(role or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _ROLE_ALIASES.get(norm, norm)


def _clean_id(value) -> str:
    text = str(value or "").strip()
    return text if text else ""


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_trueish(value) -> bool:
    """Strict-ish truthiness for harness booleans.

    A real ``True`` counts; so does the string ``"true"``/``"1"``. A
    string ``"false"`` must NOT count (plain truthiness would).
    """
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return False


def _read_meta_dict(meta_path):
    """Return the meta JSON as a dict, or ``None`` when missing/unreadable."""
    try:
        loaded = json.loads(pathlib.Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _write_meta_file(meta_path, payload):
    """Atomically replace the meta JSON (unique temp file + ``os.replace``)."""
    mp = pathlib.Path(meta_path)
    mp.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=mp.name + ".", suffix=".tmp", dir=str(mp.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        os.replace(str(tmp_path), str(mp))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _close_notification(open_tasks, open_cmds, obj):
    """Apply one ``task_notification`` event to the open-item maps."""
    task_id = _clean_id(obj.get("task_id"))
    tool_use_id = _clean_id(obj.get("tool_use_id"))
    if task_id:
        open_tasks.pop(task_id, None)
    if tool_use_id:
        open_cmds.pop(tool_use_id, None)


def detect_unmatched_background_tasks(events_path):
    """Scan the latest turn of a harness ``.events.jsonl`` for stranded work.

    Returns ``{"stranded": bool, "open_task_ids": [...], "open_commands":
    [...], "reason": str}`` with the open ids in first-seen order. A
    missing/unreadable/empty file is never stranded (fail open): the
    reason says which. See the module docstring for the two detection
    shapes and the turn-window rule.
    """
    result = {"stranded": False, "open_task_ids": [], "open_commands": [], "reason": ""}
    try:
        fh = open(pathlib.Path(events_path), "r", encoding="utf-8", errors="replace")
    except OSError:
        result["reason"] = "events_file_unreadable"
        return result
    open_tasks = {}  # task_id -> None (dicts keep first-seen insertion order)
    open_cmds = {}   # tool_use_id -> None
    saw_event = False
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            saw_event = True
            etype = str(obj.get("type") or "")
            subtype = str(obj.get("subtype") or "")
            if etype == "harness_user":
                # A new turn opened: the previous turn left the window.
                open_tasks.clear()
                open_cmds.clear()
            elif etype == "task_started" or subtype == "task_started":
                if _is_trueish(obj.get("is_backgrounded")):
                    task_id = _clean_id(obj.get("task_id"))
                    if task_id:
                        open_tasks[task_id] = None
            elif etype == "task_notification" or subtype == "task_notification":
                _close_notification(open_tasks, open_cmds, obj)
            elif etype == "assistant":
                msg = obj.get("message")
                blocks = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(blocks, list):
                    continue
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    if str(block.get("name") or "") != "Bash":
                        continue
                    inp = block.get("input")
                    if not isinstance(inp, dict) or not _is_trueish(inp.get("run_in_background")):
                        continue
                    tool_use_id = _clean_id(block.get("id") or block.get("tool_use_id"))
                    if tool_use_id:
                        open_cmds[tool_use_id] = None
    result["open_task_ids"] = list(open_tasks.keys())
    result["open_commands"] = list(open_cmds.keys())
    stranded = bool(result["open_task_ids"] or result["open_commands"])
    result["stranded"] = stranded
    if not saw_event:
        result["reason"] = "no_events"
    elif stranded:
        if result["open_task_ids"] and result["open_commands"]:
            result["reason"] = "unmatched_task_started_and_bash_tool_use"
        elif result["open_task_ids"]:
            result["reason"] = "unmatched_task_started"
        else:
            result["reason"] = "unmatched_bash_tool_use"
    else:
        result["reason"] = "no_background_activity"
    return result


def _build_nudge_text(detection, max_nudges):
    ids = list(detection.get("open_task_ids") or [])
    cmds = list(detection.get("open_commands") or [])
    total = len(ids) + len(cmds)
    shown = (ids + cmds)[:_NUDGE_LISTING_CAP]
    listing = ", ".join(shown)
    hidden = total - len(shown)
    if hidden > 0:
        listing += ", +%d more" % hidden
    return "\n".join((
        "%s Your turn ended (status: done) with %d background task(s) still open: %s."
        % (GUARD_MARKER, total, listing),
        "In a headless run, ending the turn exits the process immediately -- no "
        "task callback can arrive afterwards, so this work would strand silently.",
        "Never end a turn with run_in_background=True. Follow up in the "
        "foreground: poll the task with a foreground command, or use "
        "/api/tasks/start (or a tracked Pup) for long-running work.",
        "This guard records the detection on the run meta and nudges at most %d "
        "time(s) per turn." % max_nudges,
    ))


def maybe_flag_and_nudge_stranded_bg_run(
    run_id,
    *,
    meta_path,
    events_path,
    deliver_fn,
    max_nudges=DEFAULT_MAX_NUDGES,
    meta_lock=None,
):
    """Flag -- and at most once per turn nudge -- a settled stranded run.

    Fires only when the run meta says ``status == "done"`` and the seat
    role is in :data:`NUDGE_ELIGIBLE_ROLES` (never ``pup``/``reviewer``,
    so it can never loop on worker seats). On a stranding detection it
    records :data:`META_DETECTED_AT` / :data:`META_TASK_IDS` /
    :data:`META_NUDGE_COUNT` (plus the turn stamp the per-``turn_seq`` cap
    compares against) on the meta and calls ``deliver_fn(text)`` with the
    guard nudge. ``deliver_fn`` must be non-blocking and may return a
    ``(ok, error)`` tuple (the server's delivery helper's shape) or raise;
    a failed delivery rolls the nudge count back so a later settle in the
    same turn can retry, while keeping the detection evidence.

    ``meta_lock`` (optional) serialises the meta read-modify-write against
    the server's per-run meta writer; pass ``None`` for standalone use.
    Always returns a structured result dict; never raises.
    """
    run_label = str(run_id or "").strip()

    def _result(**fields):
        out = {
            "run_id": run_label,
            "nudged": False,
            "delivered": False,
            "recorded": False,
            "reason": "",
            "task_ids": [],
            "commands": [],
            "nudge_count": 0,
            "turn_seq": 0,
            "delivery_error": "",
        }
        out.update(fields)
        return out

    if not meta_path:
        return _result(reason="missing_meta")
    mp = pathlib.Path(meta_path)
    if not mp.is_file():
        return _result(reason="missing_meta")
    meta = _read_meta_dict(mp)
    if meta is None:
        return _result(reason="meta_unreadable")
    status = str(meta.get("status") or "").strip().lower()
    if status != "done":
        return _result(reason="not_done", status=status)
    role = _normalize_role(meta.get("role"))
    if role not in NUDGE_ELIGIBLE_ROLES:
        return _result(reason="role_not_eligible", role=role)

    turn_seq = _as_int(meta.get("turn_seq"), 0)
    cap = max(0, _as_int(max_nudges, DEFAULT_MAX_NUDGES))
    stored_turn = _as_int(meta.get(META_NUDGED_TURN_SEQ), None)
    prev_count = _as_int(meta.get(META_NUDGE_COUNT), 0) if stored_turn == turn_seq else 0
    if prev_count >= cap:
        return _result(reason="nudge_cap_reached", turn_seq=turn_seq, nudge_count=prev_count)

    detection = detect_unmatched_background_tasks(events_path)
    if not detection.get("stranded"):
        return _result(
            reason=str(detection.get("reason") or "no_background_activity"),
            turn_seq=turn_seq,
        )

    now_iso = _utc_now_iso()
    open_ids = list(detection.get("open_task_ids") or [])
    open_cmds = list(detection.get("open_commands") or [])
    recorded_ids = sorted(set(open_ids) | set(open_cmds))
    lock_ctx = meta_lock if meta_lock is not None else nullcontext()
    with lock_ctx:
        fresh = _read_meta_dict(mp)
        if not isinstance(fresh, dict):
            fresh = dict(meta)
        fresh[META_DETECTED_AT] = now_iso
        fresh[META_TASK_IDS] = recorded_ids
        fresh[META_NUDGE_COUNT] = prev_count + 1
        fresh[META_NUDGED_TURN_SEQ] = turn_seq
        _write_meta_file(mp, fresh)

    text = _build_nudge_text(detection, cap)
    delivered = False
    delivery_error = ""
    try:
        res = deliver_fn(text) if callable(deliver_fn) else None
        if isinstance(res, tuple):
            delivered = bool(res[0])
            if len(res) > 1 and res[1]:
                delivery_error = str(res[1])
        else:
            delivered = res is not False
    except Exception as exc:  # noqa: BLE001 - the guard never raises into its caller
        delivery_error = str(exc) or exc.__class__.__name__

    if not delivered:
        # Roll the count back so a later settle in the same turn can retry;
        # the detection evidence (detected_at / task_ids) stays.
        with lock_ctx:
            fresh = _read_meta_dict(mp)
            if isinstance(fresh, dict):
                fresh[META_NUDGE_COUNT] = prev_count
                _write_meta_file(mp, fresh)

    return _result(
        nudged=delivered,
        delivered=delivered,
        recorded=True,
        reason="nudged" if delivered else ("delivery_failed" if delivery_error else "delivery_noop"),
        task_ids=recorded_ids,
        commands=open_cmds,
        nudge_count=prev_count + 1 if delivered else prev_count,
        turn_seq=turn_seq,
        delivery_error=delivery_error,
    )


__all__ = [
    "GUARD_MARKER",
    "NUDGE_ELIGIBLE_ROLES",
    "DEFAULT_MAX_NUDGES",
    "META_DETECTED_AT",
    "META_TASK_IDS",
    "META_NUDGE_COUNT",
    "META_NUDGED_TURN_SEQ",
    "detect_unmatched_background_tasks",
    "maybe_flag_and_nudge_stranded_bg_run",
]