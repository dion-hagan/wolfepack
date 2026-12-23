#!/usr/bin/env python3
"""Portfolio triage audit for a WolfePack / WolfeDen Beads backlog.

Collects the git-native Beads backlog (``bd list --all --json`` in the current
repo, or a saved snapshot via ``--beads-file``) plus the live session roster
(``GET http://127.0.0.1:4100/api/sessions``, or ``--sessions-file``), runs six
read-only detectors, and emits either a compact human-readable report or a
machine-readable ``--json`` document. The ``/triage`` skill
(``skills/triage/SKILL.md``) renders the result as a themed HTML report card.

Detectors
=========

(a) ``priority_inflation``   P0/P1 non-epic beads occupy more than one third
    of the active (``open`` + ``in_progress``) backlog: when everything is
    urgent, nothing is. Epics are excluded so Initiative shells never skew
    task inflation or leak into the promote/demote move buckets.
(b) ``zombie_in_progress``   ``in_progress`` beads with no living worker: no
    assignee, or an assignee with no live session and no live linked thread.
(c) ``broken_dag_order``     an ``in_progress`` bead whose blocking dependency
    is still ``open`` or ``in_progress``. ``parent-child`` grouping edges are
    excluded: an epic grouping a bead does not block it.
(d) ``assignee_typos``       assignees starting with ``-``: a CLI flag such as
    ``--notes`` or ``--json`` leaked into ``bd update --assignee``. Scanned on
    every bead regardless of status (a data-quality signal).
(e) ``duplicate_titles``     active beads whose normalized titles match
    exactly, or overlap heavily (token Jaccard >= 0.8).
(f) ``initiative_orphans``   non-epic active beads with no parent epic.

The report also groups suggested moves into the three buckets the ``/triage``
skill renders: ``promote``, ``demote_defer`` and ``consolidate_hygiene``.

Usage
=====

    python scripts/triage-audit.py                       # bd backlog + live sessions
    python scripts/triage-audit.py --json
    python scripts/triage-audit.py --beads-file beads.json --sessions-file sessions.json
    python scripts/triage-audit.py --sessions-url http://127.0.0.1:4100/api/sessions

Both inputs degrade gracefully: a missing ``bd`` or an offline WolfeDen yields
a warning plus an empty side instead of a crash (zombie detection then falls
back to the unassigned-claim rule only). ``--sessions-file`` wins over
``--sessions-url``. An explicitly passed ``--beads-file`` / ``--sessions-file``
that cannot be read or parsed is a usage error (exit code 2).

``bd`` resolution honours ``WOLFEPACK_BD_BIN`` (``shlex``-split; a ``.py``
target runs under the current interpreter) before falling back to PATH ``bd``.

Input contract
==============

Beads (``--beads-file``, ``bd list --json`` or ``GET /api/beads``): a JSON list
of bead rows, or an object carrying the list under ``beads`` / ``data`` /
``issues`` / ``rows``. Rows are read best-effort:

- ``id`` / ``bead_id`` / ``issue_id`` - the bead id.
- ``title``, ``status`` (``open`` / ``in_progress`` / ``blocked`` / ``closed``),
  ``priority`` (``0``-``4`` or ``P0``-``P4``, case-insensitive), ``labels``,
  ``assignee``.
- ``issue_type`` (``epic`` marks an Initiative); ``parent`` / ``parent_id``
  plus ``parent-child`` dependency entries mark the parent epic.
- ``dependencies`` entries (``depends_on_id`` / ``id`` / ``target``; type from
  ``type`` / ``dependency_type``, default ``blocks``) are blocking edges: the
  bead waits on the listed target. A bare ``depends_on`` list of ids is
  accepted too.
- ``wolfeden.threads`` (enriched HTTP rows): a thread with status ``running``
  or ``blocked`` counts as a live worker on the bead.

Sessions (``--sessions-file``, ``--sessions-url``): a JSON list, or an object
carrying the list under ``sessions``. A session counts as *live* when its
``status`` is ``running`` / ``idle`` / ``blocked``; it matches a bead when the
bead id or assignee appears (case-insensitively, on alphanumeric boundaries so
``wp-1`` never matches ``wp-12``) in its ``id`` / ``title`` / ``display_title``
/ ``label`` / ``name`` text. ``WOLFEDEN_THREAD_TOKEN``, when set, is sent as a
Bearer header only when the URL host is loopback (``127.0.0.1`` / ``localhost``
/ ``::1``); the token is never printed.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import urllib.parse
import urllib.request

DEFAULT_SESSIONS_URL = "http://127.0.0.1:4100/api/sessions"
SESSION_TIMEOUT_SEC = 3.0
BD_TIMEOUT_SEC = 10.0

OPEN = "open"
IN_PROGRESS = "in_progress"
BLOCKED = "blocked"
CLOSED = "closed"
ACTIVE_STATUSES = (OPEN, IN_PROGRESS)

# Session / bead-thread statuses that count as a living worker. An idle or
# blocked seat is still alive (it can be woken); stopped/error/archived is not.
LIVE_SESSION_STATUSES = frozenset({"running", "idle", "blocked"})
LIVE_THREAD_STATUSES = frozenset({"running", "blocked"})

# P0/P1 occupying more than this fraction of active beads is inflation.
PRIORITY_INFLATION_RATIO = 1.0 / 3.0

# The WolfeDen session token is only sent to these hosts (never off-box).
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Token Jaccard similarity at or above this is a near-duplicate title hint.
NEAR_DUPLICATE_JACCARD = 0.8

_TITLE_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_PRIORITY_RE = re.compile(r"^[Pp]?([0-4])$")

# Suggested-move buckets (the /triage report-card groups).
BUCKET_PROMOTE = "promote"
BUCKET_DEMOTE = "demote_defer"
BUCKET_HYGIENE = "consolidate_hygiene"

_BEAD_LIST_KEYS = ("beads", "data", "issues", "rows")
_SESSION_TEXT_KEYS = ("id", "title", "display_title", "label", "name")

# Compact text report: max detail lines per section before "+N more".
MAX_DETAIL_LINES = 8


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _clean_str(value):
    """Stripped string, or '' for anything that is not a string."""
    return value.strip() if isinstance(value, str) else ""


# --- bead field readers ----------------------------------------------------------


def bead_id(bead):
    for key in ("id", "bead_id", "issue_id"):
        text = _clean_str(bead.get(key))
        if text:
            return text
    return ""


def bead_title(bead):
    return _clean_str(bead.get("title")) or _clean_str(bead.get("name"))


def bead_status(bead):
    return _clean_str(bead.get("status")).lower()


def _session_status(session):
    return _clean_str(session.get("status")).lower()


def bead_priority(bead):
    """Priority as int 0-4, or None when absent, unparseable, or out of range.

    Accepts the ``bd`` CLI's 0-4 ints and WolfeDen HTTP API's ``P0``-``P4``
    strings (case-insensitive).
    """
    raw = bead.get("priority")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 4 else None
    if isinstance(raw, float) and raw.is_integer():
        value = int(raw)
        return value if 0 <= value <= 4 else None
    match = _PRIORITY_RE.match(_clean_str(raw))
    if match:
        return int(match.group(1))
    return None


def issue_type(bead):
    text = _clean_str(bead.get("issue_type")) or _clean_str(bead.get("type"))
    return text.lower() or "task"


def parent_id(bead):
    """Best-effort parent epic id: a ``parent``/``parent_id`` field, else a
    ``parent-child`` dependency entry (mirrors ``beads_store.extract_parent_id``)."""
    for key in ("parent", "parent_id"):
        text = _clean_str(bead.get(key))
        if text:
            return text
    deps = bead.get("dependencies")
    if isinstance(deps, list):
        for item in deps:
            if not isinstance(item, dict):
                continue
            kind = _clean_str(item.get("type")) or _clean_str(item.get("dependency_type"))
            if kind.lower() != "parent-child":
                continue
            for dep_key in ("depends_on_id", "id", "target"):
                text = _clean_str(item.get(dep_key))
                if text:
                    return text
    return None


def dependency_blockers(bead):
    """Blocking dependency edges as ``(target_id, dep_type)`` pairs.

    ``dependencies`` entries name what the bead waits on (the ``bd dep add
    <bead> <depends-on>`` direction). ``parent-child`` grouping edges are
    excluded: an epic grouping a bead does not block it.
    """
    out = []
    deps = bead.get("dependencies")
    if isinstance(deps, list):
        for item in deps:
            if not isinstance(item, dict):
                continue
            kind = (_clean_str(item.get("type")) or _clean_str(item.get("dependency_type"))
                    or "blocks").lower()
            if kind == "parent-child":
                continue
            target = ""
            for dep_key in ("depends_on_id", "id", "target"):
                target = _clean_str(item.get(dep_key))
                if target:
                    break
            if target:
                out.append((target, kind))
    bare = bead.get("depends_on")
    if isinstance(bare, list):
        for item in bare:
            text = _clean_str(item)
            if text:
                out.append((text, "blocks"))
    return out


# --- input loaders ----------------------------------------------------------------


def _extract_rows(payload):
    """Accept a bare bead list or an object carrying it under a known key."""
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in _BEAD_LIST_KEYS:
            rows = payload.get(key)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
    return []


def _extract_session_rows(payload):
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        rows = payload.get("sessions")
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


def _bd_command():
    """The ``bd`` argv prefix: ``$WOLFEPACK_BD_BIN`` when set, else PATH ``bd``.

    Mirrors the wolfeden convention (``beads_store.resolve_bd_command``): the
    value is split with ``shlex`` (so quoted paths work) and a ``.py`` target
    runs under the current interpreter (``sys.executable`` prepended).
    """
    configured = os.environ.get("WOLFEPACK_BD_BIN", "").strip()
    if configured:
        cmd = shlex.split(configured)
        if cmd and cmd[0].lower().endswith(".py"):
            cmd = [sys.executable] + cmd
        if cmd:
            return cmd
    return ["bd"]


def load_beads(beads_file=None, cwd=None, runner=None):
    """Return ``(rows, source, warnings)`` for the bead backlog.

    ``--beads-file`` (an explicit snapshot) wins; an unreadable or malformed
    file raises ``ValueError`` (a usage error). Without it, ``bd list --all
    --json`` runs in ``cwd`` (default: the process cwd) - ``--all`` includes
    closed beads so ``counts.closed`` and duplicate exclusion work on live
    runs (``bd list`` hides them by default since bd 1.4.0). A missing ``bd``,
    a non-zero exit, or unparseable output degrades gracefully to an empty
    backlog plus a warning. ``runner`` overrides ``subprocess.run`` for tests.
    """
    if beads_file:
        path = pathlib.Path(beads_file)
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(f"beads file not readable: {exc}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"beads file is not valid JSON: {exc}") from exc
        return _extract_rows(payload), f"file:{path}", []

    run = runner if runner is not None else subprocess.run
    run_kw = {"capture_output": True, "text": True, "timeout": BD_TIMEOUT_SEC, "check": False}
    if os.name == "nt":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if cwd:
        run_kw["cwd"] = str(cwd)
    try:
        proc = run(_bd_command() + ["list", "--all", "--json"], **run_kw)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], "bd:list", [f"bd unavailable ({exc}); auditing an empty backlog"]
    if getattr(proc, "returncode", 1) != 0:
        return [], "bd:list", [f"bd list exited {getattr(proc, 'returncode', '?')}; auditing an empty backlog"]
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError:
        return [], "bd:list", ["bd list returned unparseable JSON; auditing an empty backlog"]
    return _extract_rows(payload), "bd:list", []


def load_sessions(sessions_file=None, sessions_url=None, timeout=SESSION_TIMEOUT_SEC):
    """Return ``(rows, ok, source, warnings)`` for the live session roster.

    ``--sessions-file`` (an explicit snapshot) wins over ``--sessions-url``; an
    unreadable or malformed file raises ``ValueError``. The URL fetch degrades
    gracefully: any network/HTTP/JSON failure yields an empty roster with
    ``ok=False`` plus a warning, so an offline WolfeDen never crashes the
    audit. ``WOLFEDEN_THREAD_TOKEN``, when set, is sent as a Bearer header
    **only** when the URL host is loopback (``127.0.0.1`` / ``localhost`` /
    ``::1``) - the token never leaves the box, and is never printed.
    """
    if sessions_file:
        path = pathlib.Path(sessions_file)
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(f"sessions file not readable: {exc}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"sessions file is not valid JSON: {exc}") from exc
        return _extract_session_rows(payload), True, f"file:{path}", []

    url = sessions_url or DEFAULT_SESSIONS_URL
    headers = {"Accept": "application/json"}
    token = os.environ.get("WOLFEDEN_THREAD_TOKEN")
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    if token and host in LOOPBACK_HOSTS:
        headers["Authorization"] = f"Bearer {token}"
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        # URLError / HTTPError / socket timeouts are all OSError subclasses;
        # a bad JSON body is ValueError. Both mean "sessions unavailable".
        return [], False, f"url:{url}", [
            f"sessions unavailable at {url} ({exc}); continuing without live sessions"
        ]
    return _extract_session_rows(payload), True, f"url:{url}", []


# --- session matching ---------------------------------------------------------------


def _session_haystack(session):
    parts = []
    for key in _SESSION_TEXT_KEYS:
        text = _clean_str(session.get(key))
        if text:
            parts.append(text.casefold())
    return "\n".join(parts)


def _session_is_live(session):
    return _session_status(session) in LIVE_SESSION_STATUSES


def _needle_in(needle, haystack):
    """Boundary-aware membership: ``wp-1`` never matches ``wp-12``.

    The match must sit on alphanumeric boundaries (string start/end or a
    non-alphanumeric neighbour), so bead ids and assignee names of different
    lengths cannot cross-match. Empty needles never match.
    """
    if not needle:
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])",
                     haystack) is not None


def bead_has_live_thread(bead):
    """True when the bead's enriched WolfeDen links show a running/blocked thread."""
    wolf = bead.get("wolfeden")
    if not isinstance(wolf, dict):
        return False
    threads = wolf.get("threads")
    if not isinstance(threads, list):
        return False
    return any(
        isinstance(item, dict) and _clean_str(item.get("status")).lower() in LIVE_THREAD_STATUSES
        for item in threads
    )


# --- detectors ----------------------------------------------------------------------


def detect_priority_inflation(beads):
    """(a) P0/P1 share of the active backlog against ``PRIORITY_INFLATION_RATIO``.

    Epics are excluded: an Initiative shell carrying a headline priority is
    not task inflation (matching detector (f)'s epic handling).
    """
    active = [b for b in beads
              if bead_status(b) in ACTIVE_STATUSES and issue_type(b) != "epic"]
    p0 = [b for b in active if bead_priority(b) == 0]
    p1 = [b for b in active if bead_priority(b) == 1]
    high = sorted(p0 + p1, key=lambda b: (bead_priority(b) or 0, bead_id(b)))
    active_count = len(active)
    ratio = (len(high) / active_count) if active_count else 0.0
    return {
        "flagged": bool(active_count) and ratio > PRIORITY_INFLATION_RATIO,
        "active_count": active_count,
        "p0_count": len(p0),
        "p1_count": len(p1),
        "p0_p1_count": len(high),
        "ratio": round(ratio, 3),
        "threshold": round(PRIORITY_INFLATION_RATIO, 3),
        "beads": [
            {"id": bead_id(b), "title": bead_title(b), "priority": bead_priority(b)}
            for b in high
        ],
    }


def detect_zombie_in_progress(beads, sessions, sessions_ok):
    """(b) ``in_progress`` beads with no living worker.

    A bead is exempt when its enriched ``wolfeden.threads`` show a
    running/blocked thread, or (only when session data is available) a live
    session's identity text contains the bead id or the assignee. Without
    session data the assignee-liveness rule is skipped - an unassigned
    ``in_progress`` claim is still a zombie.
    """
    findings = []
    live_hay = [(_session_haystack(s), _session_is_live(s)) for s in sessions] if sessions_ok else []
    for bead in beads:
        if bead_status(bead) != IN_PROGRESS:
            continue
        if bead_has_live_thread(bead):
            continue
        bid = bead_id(bead)
        assignee = _clean_str(bead.get("assignee"))
        bid_cf = bid.casefold()
        assignee_cf = assignee.casefold()
        if sessions_ok:
            matched = any(
                live and (_needle_in(bid_cf, hay) or _needle_in(assignee_cf, hay))
                for hay, live in live_hay
            )
            if matched:
                continue
        if not assignee:
            findings.append({
                "id": bid,
                "title": bead_title(bead),
                "assignee": "",
                "reason": "in_progress with no assignee",
            })
        elif sessions_ok:
            findings.append({
                "id": bid,
                "title": bead_title(bead),
                "assignee": assignee,
                "reason": f"assignee '{assignee}' has no live session",
            })
    return findings


def detect_broken_dag_order(beads):
    """(c) ``in_progress`` beads ahead of an ``open``/``in_progress`` blocker."""
    by_id = {}
    for bead in beads:
        bid = bead_id(bead)
        if bid:
            by_id.setdefault(bid, bead)
    findings = []
    for bead in beads:
        if bead_status(bead) != IN_PROGRESS:
            continue
        bid = bead_id(bead)
        for blocker_id, dep_type in dependency_blockers(bead):
            if not blocker_id or blocker_id == bid:
                continue
            blocker = by_id.get(blocker_id)
            if blocker is None:
                continue
            blocker_status = bead_status(blocker)
            if blocker_status in (OPEN, IN_PROGRESS):
                findings.append({
                    "bead": bid,
                    "bead_title": bead_title(bead),
                    "blocker": blocker_id,
                    "blocker_title": bead_title(blocker),
                    "bead_status": IN_PROGRESS,
                    "blocker_status": blocker_status,
                    "dep_type": dep_type,
                })
    return findings


def detect_assignee_typos(beads):
    """(d) assignees starting with ``-``: a CLI flag leaked into ``--assignee``.

    Scanned on every bead regardless of status: the typo is a data-quality
    signal even on a closed bead.
    """
    findings = []
    for bead in beads:
        assignee = _clean_str(bead.get("assignee"))
        if assignee.startswith("-"):
            findings.append({
                "id": bead_id(bead),
                "title": bead_title(bead),
                "assignee": assignee,
            })
    return findings


def normalize_title(title):
    """Casefolded, punctuation-stripped, whitespace-collapsed title key."""
    return " ".join(_TITLE_NON_ALNUM_RE.sub(" ", _clean_str(title).casefold()).split())


def _title_tokens(title):
    return set(_TOKEN_RE.findall(_clean_str(title).casefold()))


def detect_duplicate_titles(beads):
    """(e) exact normalized-title groups plus heavy-overlap near pairs.

    Only active (``open`` / ``in_progress``) beads are compared: duplicates
    among closed beads are history, not triage material. Beads already inside
    an exact group are never repeated as a near pair.
    """
    active = [b for b in beads if bead_status(b) in ACTIVE_STATUSES]
    by_key = {}
    for bead in active:
        key = normalize_title(bead_title(bead))
        if not key:
            continue
        by_key.setdefault(key, []).append(bead)

    groups = []
    grouped_ids = set()
    for key in sorted(by_key):
        rows = sorted(by_key[key], key=bead_id)
        if len(rows) < 2:
            continue
        groups.append({
            "normalized": key,
            "beads": [
                {"id": bead_id(b), "title": bead_title(b), "status": bead_status(b)}
                for b in rows
            ],
        })
        grouped_ids.update(bead_id(b) for b in rows)

    rows = [(bead_id(b), bead_title(b), _title_tokens(bead_title(b))) for b in active]
    near_pairs = []
    for i in range(len(rows)):
        id_a, title_a, tokens_a = rows[i]
        if not tokens_a:
            continue
        for j in range(i + 1, len(rows)):
            id_b, title_b, tokens_b = rows[j]
            if not tokens_b:
                continue
            if id_a in grouped_ids or id_b in grouped_ids:
                continue
            union = tokens_a | tokens_b
            if not union:
                continue
            jaccard = len(tokens_a & tokens_b) / len(union)
            if jaccard >= NEAR_DUPLICATE_JACCARD:
                near_pairs.append({
                    "a": id_a,
                    "a_title": title_a,
                    "b": id_b,
                    "b_title": title_b,
                    "jaccard": round(jaccard, 2),
                })
    near_pairs.sort(key=lambda p: (-p["jaccard"], p["a"], p["b"]))
    return {"groups": groups, "near_pairs": near_pairs}


def detect_initiative_orphans(beads):
    """(f) non-epic active beads with no parent epic (field or parent-child dep)."""
    findings = []
    for bead in beads:
        if issue_type(bead) == "epic":
            continue
        if bead_status(bead) not in ACTIVE_STATUSES:
            continue
        if parent_id(bead):
            continue
        findings.append({
            "id": bead_id(bead),
            "title": bead_title(bead),
            "status": bead_status(bead),
        })
    return findings


# --- suggested moves -----------------------------------------------------------------


def _unresolved_blockers(bead, by_id):
    """Ids of this bead's blocking dependencies that are not closed.

    A dependency target missing from the snapshot cannot be acted on and is
    treated as resolved, so a stale edge never hides a promote candidate.
    """
    unresolved = []
    bid = bead_id(bead)
    for blocker_id, _dep_type in dependency_blockers(bead):
        if not blocker_id or blocker_id == bid:
            continue
        blocker = by_id.get(blocker_id)
        if blocker is None:
            continue
        if bead_status(blocker) != CLOSED:
            unresolved.append(blocker_id)
    return unresolved


def suggest_moves(beads, findings):
    """Group the findings into the /triage report-card buckets.

    - ``promote``: open non-epic beads with no unresolved dependency blockers,
      highest priority first - ready to claim or schedule. Epics never enter
      the promote/demote buckets: they are containers, not work to claim.
    - ``demote_defer``: release zombie claims; when priority inflation is
      flagged, review P1 beads for demotion to P2 (P0 demotions stay a CEO
      call and are never a sweep default).
    - ``consolidate_hygiene``: merge duplicate titles, fix assignee typos,
      re-parent initiative orphans, re-sequence broken DAG edges.
    """
    by_id = {}
    for bead in beads:
        bid = bead_id(bead)
        if bid:
            by_id.setdefault(bid, bead)
    moves = []

    ready = []
    for bead in beads:
        if bead_status(bead) != OPEN:
            continue
        if issue_type(bead) == "epic":
            continue
        if _unresolved_blockers(bead, by_id):
            continue
        priority = bead_priority(bead)
        ready.append(((priority if priority is not None else 9, bead_id(bead)), bead, priority))
    ready.sort(key=lambda item: item[0])
    for _sort_key, bead, priority in ready:
        moves.append({
            "bucket": BUCKET_PROMOTE,
            "bead_id": bead_id(bead),
            "title": bead_title(bead),
            "action": "claim or schedule - ready and unblocked",
            "reason": f"P{priority} of the active backlog" if priority is not None
            else "open and unblocked",
        })

    for zombie in findings.get("zombie_in_progress") or []:
        moves.append({
            "bucket": BUCKET_DEMOTE,
            "bead_id": zombie.get("id", ""),
            "title": zombie.get("title", ""),
            "action": "release the stale claim - return to open or blocked",
            "reason": zombie.get("reason", ""),
        })

    inflation = findings.get("priority_inflation") or {}
    if inflation.get("flagged"):
        ratio_pct = inflation.get("ratio", 0.0) * 100
        threshold_pct = inflation.get("threshold", 0.0) * 100
        for item in inflation.get("beads") or []:
            if item.get("priority") != 1:
                continue
            # Defensive: epics never enter the demote bucket (the inflation
            # detector already excludes them; this keeps the bucket honest if
            # a hand-built findings dict ever carries an epic).
            epic = by_id.get(item.get("id", ""))
            if epic is not None and issue_type(epic) == "epic":
                continue
            moves.append({
                "bucket": BUCKET_DEMOTE,
                "bead_id": item.get("id", ""),
                "title": item.get("title", ""),
                "action": "review for demotion to P2 - not gating a milestone this cycle",
                "reason": f"P0/P1 share {ratio_pct:.0f}% exceeds the {threshold_pct:.0f}% threshold",
            })

    duplicates = findings.get("duplicate_titles") or {}
    for group in duplicates.get("groups") or []:
        entries = group.get("beads") or []
        if len(entries) < 2:
            continue
        keeper = entries[0].get("id", "")
        for entry in entries[1:]:
            moves.append({
                "bucket": BUCKET_HYGIENE,
                "bead_id": entry.get("id", ""),
                "title": entry.get("title", ""),
                "action": f"merge into {keeper} and close as duplicate",
                "reason": f"duplicate title \"{group.get('normalized', '')}\"",
            })
    for pair in duplicates.get("near_pairs") or []:
        moves.append({
            "bucket": BUCKET_HYGIENE,
            "bead_id": pair.get("a", ""),
            "title": pair.get("a_title", ""),
            "action": f"review overlap with {pair.get('b', '')} - merge or differentiate titles",
            "reason": f"titles share {pair.get('jaccard', 0.0) * 100:.0f}% token overlap",
        })
    for typo in findings.get("assignee_typos") or []:
        moves.append({
            "bucket": BUCKET_HYGIENE,
            "bead_id": typo.get("id", ""),
            "title": typo.get("title", ""),
            "action": "fix the assignee - a CLI flag leaked into it",
            "reason": f"assignee '{typo.get('assignee', '')}' starts with '-'",
        })
    for orphan in findings.get("initiative_orphans") or []:
        moves.append({
            "bucket": BUCKET_HYGIENE,
            "bead_id": orphan.get("id", ""),
            "title": orphan.get("title", ""),
            "action": "attach to a parent epic (or file an Initiative)",
            "reason": "non-epic active bead with no parent",
        })
    for edge in findings.get("broken_dag_order") or []:
        moves.append({
            "bucket": BUCKET_HYGIENE,
            "bead_id": edge.get("bead", ""),
            "title": edge.get("bead_title", ""),
            "action": "re-sequence - in_progress ahead of an unfinished blocker",
            "reason": f"depends on {edge.get('blocker', '')} ({edge.get('blocker_status', '?')})",
        })
    return moves


# --- report assembly ------------------------------------------------------------------


def audit_triage(beads, sessions, sessions_ok, sources=None, warnings=None):
    """Run all six detectors over the snapshots and assemble the report dict."""
    beads = [b for b in beads if isinstance(b, dict)]
    sessions = [s for s in sessions if isinstance(s, dict)]
    findings = {
        "priority_inflation": detect_priority_inflation(beads),
        "zombie_in_progress": detect_zombie_in_progress(beads, sessions, sessions_ok),
        "broken_dag_order": detect_broken_dag_order(beads),
        "assignee_typos": detect_assignee_typos(beads),
        "duplicate_titles": detect_duplicate_titles(beads),
        "initiative_orphans": detect_initiative_orphans(beads),
    }
    counts = {
        "beads_total": len(beads),
        "open": sum(1 for b in beads if bead_status(b) == OPEN),
        "in_progress": sum(1 for b in beads if bead_status(b) == IN_PROGRESS),
        "blocked": sum(1 for b in beads if bead_status(b) == BLOCKED),
        "closed": sum(1 for b in beads if bead_status(b) == CLOSED),
        "other_status": sum(
            1 for b in beads if bead_status(b) not in (OPEN, IN_PROGRESS, BLOCKED, CLOSED)
        ),
        "epics": sum(1 for b in beads if issue_type(b) == "epic"),
        "sessions_total": len(sessions),
        "sessions_live": sum(1 for s in sessions if _session_is_live(s)),
    }
    return {
        "generated_at": _utcnow().isoformat(),
        "inputs": dict(sources or {}),
        "warnings": list(warnings or []),
        "counts": counts,
        "findings": findings,
        "moves": suggest_moves(beads, findings),
    }


# --- compact text rendering -------------------------------------------------------------


def _detail_lines(items, fmt, indent="    "):
    shown = items[:MAX_DETAIL_LINES]
    lines = [indent + fmt(item) for item in shown]
    if len(items) > len(shown):
        lines.append(f"{indent}... +{len(items) - len(shown)} more")
    return lines


def render_text(report):
    """Render the report dict as a compact, pipe-safe (ASCII punctuation) text report."""
    inputs = report.get("inputs") or {}
    counts = report.get("counts") or {}
    findings = report.get("findings") or {}

    lines = [f"Triage Audit - {report.get('generated_at', '')}"]
    lines.append(
        f"Backlog: {counts.get('beads_total', 0)} beads "
        f"(open {counts.get('open', 0)}, in_progress {counts.get('in_progress', 0)}, "
        f"blocked {counts.get('blocked', 0)}, closed {counts.get('closed', 0)}, "
        f"other {counts.get('other_status', 0)}, epics {counts.get('epics', 0)})"
    )
    availability = "live" if inputs.get("sessions_ok") else "UNAVAILABLE (offline fallback)"
    lines.append(
        f"Sessions: {inputs.get('sessions_source', '?')} - {counts.get('sessions_total', 0)} rows, "
        f"{counts.get('sessions_live', 0)} live [{availability}]"
    )
    for warning in report.get("warnings") or []:
        lines.append(f"WARNING: {warning}")

    inflation = findings.get("priority_inflation") or {}
    state = "FLAGGED" if inflation.get("flagged") else "ok"
    lines.append("")
    lines.append(f"(a) Priority inflation - {state}")
    lines.append(
        f"    P0/P1 share of active beads: {inflation.get('ratio', 0.0) * 100:.1f}% "
        f"({inflation.get('p0_p1_count', 0)}/{inflation.get('active_count', 0)}; "
        f"threshold {inflation.get('threshold', 0.0) * 100:.1f}%)"
    )
    lines.extend(_detail_lines(
        inflation.get("beads") or [],
        lambda b: f"{b.get('id', '?')} [P{b.get('priority')}] {b.get('title', '')}",
    ))

    zombies = findings.get("zombie_in_progress") or []
    lines.append("")
    lines.append(f"(b) Zombie in_progress - {len(zombies)}")
    if zombies:
        lines.extend(_detail_lines(
            zombies,
            lambda z: f"{z.get('id', '?')} \"{z.get('title', '')}\" - {z.get('reason', '')}",
        ))

    dag = findings.get("broken_dag_order") or []
    lines.append("")
    lines.append(f"(c) Broken DAG order - {len(dag)}")
    if dag:
        lines.extend(_detail_lines(
            dag,
            lambda e: (f"{e.get('bead', '?')} in_progress ahead of {e.get('blocker_status')} "
                       f"blocker {e.get('blocker', '?')} (\"{e.get('blocker_title', '')}\")"),
        ))

    typos = findings.get("assignee_typos") or []
    lines.append("")
    lines.append(f"(d) Assignee typos - {len(typos)}")
    if typos:
        lines.extend(_detail_lines(
            typos,
            lambda t: f"{t.get('id', '?')} assignee '{t.get('assignee', '')}'",
        ))

    duplicates = findings.get("duplicate_titles") or {}
    groups = duplicates.get("groups") or []
    pairs = duplicates.get("near_pairs") or []
    lines.append("")
    lines.append(f"(e) Duplicate titles - {len(groups)} group(s), {len(pairs)} near pair(s)")
    if groups:
        lines.extend(_detail_lines(
            groups,
            lambda g: "\"{}\": {}".format(
                g.get("normalized", ""),
                ", ".join(b.get("id", "?") for b in g.get("beads") or []),
            ),
        ))
    if pairs:
        lines.extend(_detail_lines(
            pairs,
            lambda p: f"~ {p.get('a', '?')} ~= {p.get('b', '?')} (jaccard {p.get('jaccard', 0.0):.2f})",
        ))

    orphans = findings.get("initiative_orphans") or []
    lines.append("")
    lines.append(f"(f) Initiative orphans - {len(orphans)}")
    if orphans:
        lines.extend(_detail_lines(
            orphans,
            lambda o: f"{o.get('id', '?')} \"{o.get('title', '')}\" ({o.get('status', '?')})",
        ))

    moves = report.get("moves") or []
    lines.append("")
    lines.append(f"Suggested moves - {len(moves)}")
    if not moves:
        lines.append("    (none - the backlog looks healthy)")
    else:
        lines.extend(_detail_lines(
            moves,
            lambda m: (f"[{m.get('bucket', '?')}] {m.get('bead_id', '?')} "
                       f"\"{m.get('title', '')}\" - {m.get('action', '')} "
                       f"({m.get('reason', '')})"),
        ))
    return "\n".join(lines) + "\n"


# --- CLI ----------------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="triage-audit.py",
        description="Read-only portfolio triage audit for a Beads backlog + live sessions.",
    )
    parser.add_argument("--beads-file", default=None,
                        help="JSON snapshot of beads (a list, or an object carrying beads/data/"
                             "issues/rows); default: run `bd list --json` in the current directory")
    parser.add_argument("--sessions-url", default=DEFAULT_SESSIONS_URL,
                        help=f"WolfeDen sessions endpoint (default: {DEFAULT_SESSIONS_URL})")
    parser.add_argument("--sessions-file", default=None,
                        help="JSON snapshot of sessions (a list, or an object with 'sessions'); "
                             "wins over --sessions-url")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="emit the machine-readable JSON report")
    args = parser.parse_args(argv)

    warnings = []
    try:
        beads, bead_source, bead_warnings = load_beads(beads_file=args.beads_file)
        warnings.extend(bead_warnings)
        sessions, sessions_ok, session_source, session_warnings = load_sessions(
            sessions_file=args.sessions_file,
            sessions_url=args.sessions_url,
        )
        warnings.extend(session_warnings)
    except ValueError as exc:
        print(f"triage-audit: {exc}", file=sys.stderr)
        return 2

    report = audit_triage(
        beads,
        sessions,
        sessions_ok,
        sources={
            "beads_source": bead_source,
            "sessions_source": session_source,
            "sessions_ok": sessions_ok,
        },
        warnings=warnings,
    )

    for warning in warnings:
        print(f"triage-audit: {warning}", file=sys.stderr)

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())