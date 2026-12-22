#!/usr/bin/env python3
"""Initiative (epic) rollup math for the WolfeDen Completed Initiatives views.

wp-06a.29: extracted from ``server.py`` so the monolith stays frozen -- the HTTP
layer only calls the public entry points below:

* :func:`compute_initiative_rollup` -- pure fold of one epic bead plus its
  sibling bead list into the ``GET /api/beads/<id>?view=initiative`` payload
  (identity, completion, progress, telemetry metrics, child summaries).
* :func:`attach_initiative_sort_keys` -- O(N) in-place pass stamping
  ``wolfeden.last_updated_at`` / ``wolfeden.is_completed`` onto every epic in a
  ``GET /api/beads`` list so the UI's Active/Completed initiative pills sort
  and count without extra requests.
* :func:`with_link_records` -- pure helper stamping ``TaskLinkStore`` records
  onto row copies so the rollup can read linkage off raw ``bd`` rows.

Stdlib only. Never imports ``server``. Reads only the public ``beads_store``
helpers; the small private-convention mirrors below (ISO parsing/formatting,
session indexing, numeric coercion) deliberately stay local so this module has
zero coupling beyond ``beads_store``'s public surface.
"""
from __future__ import annotations

import datetime
from typing import Any

import beads_store as _bs

__all__ = [
    "compute_initiative_rollup",
    "attach_initiative_sort_keys",
    "with_link_records",
]

# Mirrors beads_store._ROLE_PUPS (private there): session roles that count as a
# Pup "run" for the telemetry rollup.
_PUP_ROLES = frozenset(("pup", "worker", "reviewer", "scout"))

# Mirrors beads_store._is_local_session's needle list (private there).
_LOCAL_NEEDLES = ("basalt", "vllm", "nvfp4")


# --- small private-convention mirrors (see module docstring) ----------------------


def _bead_id(row: Any) -> str:
    """Stripped ``id`` of a bead row ('' when absent)."""
    if not isinstance(row, dict):
        return ""
    return str(row.get("id") or "").strip()


def _status_of(row: Any) -> str:
    """Lowercased status of a bead row."""
    if not isinstance(row, dict):
        return ""
    return str(row.get("status") or "").strip().lower()


def _nonneg_int(val: Any) -> int:
    """``int(val)`` clamped at zero; bool/None/garbage degrades to 0."""
    if isinstance(val, bool):
        return 0
    try:
        num = int(val)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _safe_float(val: Any) -> float:
    """``float(val)``; bool/None/NaN/Inf/garbage degrades to 0.0."""
    if isinstance(val, bool):
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    if num != num or num in (float("inf"), float("-inf")):
        return 0.0
    return num


def _parse_iso_utc(val: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime; None when unusable.

    Accepts a trailing ``Z``/``z``, explicit offsets (``+00:00``, ``+05:30``)
    and fractional seconds; a naive timestamp is read as UTC.
    """
    text = str(val or "").strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text[-1] in "Zz" else text
    try:
        dt = datetime.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _iso_utc(dt: datetime.datetime | None) -> str | None:
    """Format a datetime strictly as ISO-8601 UTC ending in ``Z`` (None stays None)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _session_stats(sess: dict[str, Any]) -> dict[str, Any]:
    """The session's ``stats`` sub-dict (``{}`` when absent or malformed)."""
    stats = sess.get("stats")
    return stats if isinstance(stats, dict) else {}


def _is_local_session(sess: dict[str, Any]) -> bool:
    """True when a session spends local hardware: Basalt/vLLM models or local cost mode."""
    stats = _session_stats(sess)
    if bool(stats.get("is_local")):
        return True
    if str(stats.get("cost_mode") or "").lower() == "local":
        return True
    if str(sess.get("provider_id") or "").lower() in ("local-basalt", "local-vllm"):
        return True
    blob = " ".join(
        (
            str(sess.get("model") or ""),
            str(sess.get("resolved_model") or ""),
            str(stats.get("provider") or ""),
        )
    ).lower()
    return any(needle in blob for needle in _LOCAL_NEEDLES)


def _session_index(sessions: Any) -> dict[str, dict[str, Any]]:
    """Index sessions by primary id and alias ids (first registration wins)."""
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(sessions, (list, tuple)):
        return index
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        keys: list[str] = []
        sid = sess.get("id")
        if isinstance(sid, str) and sid.strip():
            keys.append(sid.strip())
        aliases = sess.get("alias_ids")
        if isinstance(aliases, (list, tuple)):
            keys.extend(alias.strip() for alias in aliases if isinstance(alias, str) and alias.strip())
        for key in keys:
            index.setdefault(key, sess)
    return index


def _link_of(row: Any) -> dict[str, Any]:
    """A row's linkage record: ``wolfeden.link`` when enriched, else top-level ``link``."""
    if not isinstance(row, dict):
        return {}
    wolf = row.get("wolfeden")
    if isinstance(wolf, dict):
        link = wolf.get("link")
        if isinstance(link, dict):
            return link
    link = row.get("link")
    return link if isinstance(link, dict) else {}


def _normalize_bindings(pr_states: Any) -> list[dict[str, Any]]:
    """Accept PRMonitor bindings as a list or a thread_id-keyed dict; always a list."""
    if pr_states is None:
        return []
    if isinstance(pr_states, dict):
        items = list(pr_states.values())
    elif isinstance(pr_states, (list, tuple)):
        items = list(pr_states)
    else:
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _children_of(epic_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Direct child rows of an epic (``parent``/``parent_id`` field or parent-child dep)."""
    if not epic_id:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        rid = _bead_id(row)
        if not rid or rid == epic_id:
            continue
        parent_id = _bs.extract_parent_id(row)
        if parent_id and parent_id == epic_id:
            out.append(row)
    return out


def _completion(is_completed_closed: bool, child_total: int, child_closed: int) -> bool:
    """An initiative is completed when its epic is closed or every child is."""
    return is_completed_closed or (child_total > 0 and child_closed == child_total)


def _matched_sessions(seeds: list[str], session_index: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Seed sessions plus every descendant, deduped by canonical id (order: seeds first).

    Mirrors ``compute_bead_logstat``'s expansion: a descendant is any session
    whose ``parent_id``/``parent_session_id`` matches a matched thread's id or
    alias ids; the visited set makes parent cycles impossible.
    """
    matched: dict[str, dict[str, Any]] = {}
    matched_keys: set[str] = set()

    def _add(sess: dict[str, Any]) -> None:
        cid = str(sess.get("id") or "").strip()
        if not cid or cid in matched:
            return
        matched[cid] = sess
        matched_keys.add(cid)
        aliases = sess.get("alias_ids")
        if isinstance(aliases, (list, tuple)):
            matched_keys.update(
                alias.strip() for alias in aliases if isinstance(alias, str) and alias.strip()
            )

    for seed_id in seeds:
        sess = session_index.get(seed_id)
        if isinstance(sess, dict):
            _add(sess)
    changed = True
    while changed:
        changed = False
        for sess in session_index.values():
            cid = str(sess.get("id") or "").strip()
            if not cid or cid in matched:
                continue
            refs: set[str] = set()
            for field in ("parent_id", "parent_session_id"):
                val = sess.get(field)
                if isinstance(val, str) and val.strip():
                    refs.add(val.strip())
            if refs & matched_keys:
                _add(sess)
                changed = True
    return list(matched.values())


def _pr_pill(
    row: dict[str, Any], link: dict[str, Any], bindings: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """One bead's PR pill: its enriched ``wolfeden.pr``, else the stored link's PR,
    else the first binding on one of the bead's linked threads. None when no PR."""
    wolf = row.get("wolfeden")
    if isinstance(wolf, dict) and isinstance(wolf.get("pr"), dict):
        pr = wolf["pr"]
        number = pr.get("pr_number")
        return {
            "repo": str(pr.get("repo") or "") or None,
            "pr_number": number if isinstance(number, int) and not isinstance(number, bool) else None,
            "url": str(pr.get("url") or "") or None,
            "branch": str(pr.get("branch") or "") or None,
            "ci_status": str(pr.get("ci_status") or "") or None,
        }
    number = link.get("pr_number")
    pill = {
        "repo": str(link.get("pr_repo") or "").strip() or None,
        "pr_number": number if isinstance(number, int) and not isinstance(number, bool) else None,
        "url": str(link.get("pr_url") or "").strip() or None,
        "branch": str(link.get("branch") or "").strip() or None,
        "ci_status": str(link.get("ci_status") or "").strip() or None,
    }
    if pill["repo"] or pill["pr_number"] or pill["url"] or pill["branch"]:
        return pill
    linked_ids = {tid for tid in (link.get("thread_ids") or []) if isinstance(tid, str)}
    for binding in bindings:
        binding_tid = str(binding.get("thread_id") or "").strip()
        if not binding_tid or binding_tid not in linked_ids:
            continue
        b_number = binding.get("pr_number")
        return {
            "repo": str(binding.get("repo") or "").strip() or None,
            "pr_number": b_number if isinstance(b_number, int) and not isinstance(b_number, bool) else None,
            "url": str(binding.get("url") or "").strip() or None,
            "branch": str(binding.get("head_ref") or "").strip() or None,
            "ci_status": str(binding.get("ci_state") or "").strip() or None,
        }
    return None


def _pr_dedupe_key(pill: dict[str, Any]) -> tuple:
    """Stable dedupe key for a PR pill: url, else (repo, number), else branch."""
    url = str(pill.get("url") or "").strip().lower()
    if url:
        return ("url", url)
    repo = str(pill.get("repo") or "").strip().lower()
    number = pill.get("pr_number")
    if repo or number is not None:
        return ("repo", repo, number)
    return ("branch", str(pill.get("branch") or "").strip().lower())


def _priority_sort_key(row: dict[str, Any]) -> int:
    """bd priority ('0' highest) as an int for child ordering; 9 when unusable."""
    raw = row.get("priority")
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 9


# --- public API ---------------------------------------------------------------------


def compute_initiative_rollup(
    epic: Any,
    all_beads: Any,
    *,
    sessions: Any = None,
    pr_states: Any = None,
    attachments_counts: Any = None,
) -> dict[str, Any]:
    """Fold one epic bead plus its sibling list into the initiative detail payload.

    Pure: never mutates ``epic``, ``all_beads``, ``sessions``, ``pr_states`` or
    ``attachments_counts``. Children are the rows whose parent is this epic
    (``parent``/``parent_id`` field or a ``parent-child`` dependency). Telemetry
    metrics aggregate the union of every linked thread family (epic + children,
    expanded to descendants) off ``sessions``, deduped by canonical session id;
    missing inputs degrade to zeros/empties rather than raising.
    """
    epic = epic if isinstance(epic, dict) else {}
    epic_id = _bead_id(epic)
    epic_status = _status_of(epic)
    rows: list[dict[str, Any]] = (
        [row for row in all_beads if isinstance(row, dict)]
        if isinstance(all_beads, (list, tuple))
        else []
    )
    children = _children_of(epic_id, rows)
    family = [epic] + children

    # -- progress --------------------------------------------------------------------
    child_total = len(children)
    child_closed = sum(1 for child in children if _status_of(child) == "closed")
    child_in_progress = sum(1 for child in children if _status_of(child) == "in_progress")
    child_blocked = sum(1 for child in children if _status_of(child) == "blocked")
    child_open = child_total - child_closed - child_in_progress - child_blocked
    pct = int(round(100.0 * child_closed / child_total)) if child_total else 0

    # -- last_updated_at: newest timestamp across epic + children --------------------
    stamps: list[datetime.datetime] = []
    for field in ("updated_at", "closed_at"):
        dt = _parse_iso_utc(epic.get(field))
        if dt is not None:
            stamps.append(dt)
    for child in children:
        for field in ("updated_at", "closed_at", "created_at"):
            dt = _parse_iso_utc(child.get(field))
            if dt is not None:
                stamps.append(dt)
    last_dt = max(stamps) if stamps else None

    # -- telemetry metrics over the union of linked thread families -------------------
    bindings = _normalize_bindings(pr_states)
    session_index = _session_index(sessions)
    seeds: list[str] = []
    links: list[dict[str, Any]] = []
    for row in family:
        link = _link_of(row)
        links.append(link)
        raw_threads = link.get("thread_ids")
        if isinstance(raw_threads, (list, tuple)):
            seeds.extend(
                tid.strip() for tid in raw_threads if isinstance(tid, str) and tid.strip()
            )
        beta_id = link.get("active_beta_id")
        if isinstance(beta_id, str) and beta_id.strip():
            seeds.append(beta_id.strip())
    matched = _matched_sessions(seeds, session_index) if session_index else []

    pup_runs = 0
    total_tokens = 0
    total_cost = 0.0
    local_zero_cost_runs = 0
    agent_names: list[str] = []
    agent_seen: set[str] = set()
    for sess in matched:
        role = str(sess.get("role") or "").strip().lower()
        if role in _PUP_ROLES:
            pup_runs += 1
        stats = _session_stats(sess)
        inp = _nonneg_int(stats.get("input_tokens"))
        out = _nonneg_int(stats.get("output_tokens"))
        cached = _nonneg_int(stats.get("cache_read_tokens"))
        cwrite = _nonneg_int(stats.get("cache_write_tokens"))
        sess_total = _nonneg_int(stats.get("total_tokens"))
        if sess_total <= 0:
            sess_total = inp + out + cached + cwrite
        total_tokens += sess_total
        cost = max(0.0, _safe_float(stats.get("est_cost_usd")))
        total_cost += cost
        if _is_local_session(sess) and cost <= 0.0:
            local_zero_cost_runs += 1
        # Canonical agent identity: display title, else label, else the thread id.
        # Never a raw model string (the metrics name people, not engines).
        name = (
            str(sess.get("display_title") or "").strip()
            or str(sess.get("label") or "").strip()
            or str(sess.get("id") or "").strip()
        )
        if name and name.lower() not in agent_seen:
            agent_seen.add(name.lower())
            agent_names.append(name)
    for row in family:
        assignee = str(row.get("assignee") or "").strip()
        if assignee and assignee.lower() not in agent_seen:
            agent_seen.add(assignee.lower())
            agent_names.append(assignee)
    agent_names.sort(key=lambda name: name.lower())

    packs: list[str] = []
    for link in links:
        pack_id = link.get("pack_id")
        if isinstance(pack_id, str) and pack_id.strip() and pack_id.strip() not in packs:
            packs.append(pack_id.strip())
    packs.sort()

    linked_prs: list[dict[str, Any]] = []
    pr_seen: set[tuple] = set()
    for row, link in zip(family, links):
        pill = _pr_pill(row, link, bindings)
        if not pill:
            continue
        key = _pr_dedupe_key(pill)
        if key in pr_seen:
            continue
        pr_seen.add(key)
        linked_prs.append(pill)

    # -- attachments ------------------------------------------------------------------
    has_attachments = isinstance(attachments_counts, dict)
    attachment_total: int | None = 0 if has_attachments else None
    child_attachments: dict[str, int | None] = {}
    if has_attachments:
        for row in family:
            rid = _bead_id(row)
            count = attachments_counts.get(rid) if rid else None
            count = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0
            if rid:
                child_attachments[rid] = count
                attachment_total += count

    # -- cycle time: epic created_at -> closed_at, else the rollup's last activity ----
    start_dt = _parse_iso_utc(epic.get("created_at"))
    end_dt = _parse_iso_utc(epic.get("closed_at"))
    if end_dt is None:
        end_dt = last_dt
    cycle_time_s: int | None = None
    if start_dt is not None and end_dt is not None:
        cycle_time_s = max(0, int(round((end_dt - start_dt).total_seconds())))

    # -- child summaries (active first, then priority, then id) ------------------------
    child_links = links[1:]
    child_rows = sorted(
        zip(children, child_links),
        key=lambda pair: (
            1 if _status_of(pair[0]) == "closed" else 0,
            _priority_sort_key(pair[0]),
            _bead_id(pair[0]),
        ),
    )
    child_out: list[dict[str, Any]] = []
    for child, link in child_rows:
        rid = _bead_id(child)
        child_out.append(
            {
                "id": rid,
                "title": str(child.get("title") or ""),
                "status": _status_of(child),
                "priority": child.get("priority"),
                "issue_type": _bs.extract_issue_type(child),
                "updated_at": str(child.get("updated_at") or "") or None,
                "closed_at": str(child.get("closed_at") or "") or None,
                "close_reason": (
                    str(child.get("close_reason") or child.get("closed_reason") or "").strip() or None
                ),
                "assignee": str(child.get("assignee") or "").strip() or None,
                "pr": _pr_pill(child, link, bindings),
                "attachment_count": child_attachments.get(rid) if has_attachments else None,
            }
        )

    return {
        "epic_id": epic_id,
        "title": str(epic.get("title") or ""),
        "display_title": _bs.clean_epic_title(epic.get("title")),
        "description": str(epic.get("description") or ""),
        "status": epic_status,
        "priority": epic.get("priority"),
        "labels": (
            [str(item) for item in epic.get("labels") if isinstance(item, str)]
            if isinstance(epic.get("labels"), (list, tuple))
            else []
        ),
        "created_at": str(epic.get("created_at") or "") or None,
        "closed_at": str(epic.get("closed_at") or "") or None,
        "close_reason": (
            str(epic.get("close_reason") or epic.get("closed_reason") or "").strip() or None
        ),
        "is_completed": _completion(epic_status == "closed", child_total, child_closed),
        "last_updated_at": _iso_utc(last_dt),
        "progress": {
            "total": child_total,
            "closed": child_closed,
            "in_progress": child_in_progress,
            "blocked": child_blocked,
            "open": child_open,
            "pct": pct,
        },
        "metrics": {
            "pup_runs": pup_runs,
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost, 4),
            "local_zero_cost_runs": local_zero_cost_runs,
            "cycle_time_s": cycle_time_s,
            "participating_agents": agent_names,
            "packs": packs,
            "linked_prs": linked_prs,
            "attachment_count": attachment_total,
        },
        "children": child_out,
    }


def attach_initiative_sort_keys(beads: Any) -> Any:
    """Stamp ``wolfeden.last_updated_at`` / ``wolfeden.is_completed`` onto every epic, in place.

    O(N) pass over a ``GET /api/beads`` list response: one children-by-parent map,
    then each epic's completion + newest-timestamp sort key, so the UI's
    ``#beadsInitPills`` / ``Active (N) | Completed (M)`` views sort in O(1) with
    no extra requests. The list handler owns its rows (per-request copies), so
    the in-place mutation is safe; the same list is returned.
    """
    if not isinstance(beads, (list, tuple)):
        return beads
    rows = [row for row in beads if isinstance(row, dict)]
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        rid = _bead_id(row)
        parent_id = _bs.extract_parent_id(row)
        if rid and parent_id:
            children_by_parent.setdefault(parent_id, []).append(row)
    for row in rows:
        if _bs.extract_issue_type(row) != "epic":
            continue
        rid = _bead_id(row)
        kids = children_by_parent.get(rid, []) if rid else []
        child_total = len(kids)
        child_closed = sum(1 for kid in kids if _status_of(kid) == "closed")
        stamps: list[datetime.datetime] = []
        for field in ("updated_at", "closed_at"):
            dt = _parse_iso_utc(row.get(field))
            if dt is not None:
                stamps.append(dt)
        for kid in kids:
            for field in ("updated_at", "closed_at", "created_at"):
                dt = _parse_iso_utc(kid.get(field))
                if dt is not None:
                    stamps.append(dt)
        wolf = row.get("wolfeden")
        if not isinstance(wolf, dict):
            wolf = {}
            row["wolfeden"] = wolf
        wolf["last_updated_at"] = _iso_utc(max(stamps)) if stamps else None
        wolf["is_completed"] = _completion(_status_of(row) == "closed", child_total, child_closed)
    return beads


def with_link_records(
    epic: Any, all_beads: Any, link_map: Any
) -> tuple[Any, list[dict[str, Any]]]:
    """Stamp ``TaskLinkStore`` records onto copies of the epic and sibling rows.

    Raw ``bd`` rows carry no linkage and :func:`compute_initiative_rollup` reads
    ``row['wolfeden']['link']``; the HTTP layer maps bead id -> link record and
    passes it here. Rows without a record pass through untouched (the rollup
    never writes rows). Pure: never mutates its inputs.
    """
    def _stamp(row: Any) -> Any:
        if not isinstance(row, dict):
            return row
        rid = _bead_id(row)
        link = link_map.get(rid) if rid and isinstance(link_map, dict) else None
        if not isinstance(link, dict):
            return row
        out = dict(row)
        wolf = out.get("wolfeden")
        wolf = dict(wolf) if isinstance(wolf, dict) else {}
        wolf["link"] = link
        out["wolfeden"] = wolf
        return out

    rows = (
        [_stamp(row) for row in all_beads if isinstance(row, dict)]
        if isinstance(all_beads, (list, tuple))
        else []
    )
    return _stamp(epic), rows