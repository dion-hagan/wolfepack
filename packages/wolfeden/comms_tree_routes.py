"""Read-only HTTP route layer for the Live Agent Hierarchy Comms Tree (wp-06a.36).

Serves ``GET /api/comms-tree`` (``schema_version: comms_tree.v1``) for the
WolfeDen UI and the Halo Fire TV Cube HUD (hl-aqh.1 / hl-aqh.2, ref
brg_f0e00df0a2). Stdlib only, and it never imports ``server`` (that is passed
lazily as ``srv``), mirroring ``channels_routes.py`` / ``task_recovery.py``.
Every handler follows the module convention::

    handle_*(handler, path, parts, query, *, srv=None) -> bool

returning ``True`` when the path shape matched and a response was sent.

Payload shape (all three lists are always present; arrays may be empty)::

    {
      "schema_version": "comms_tree.v1",
      "generated_at": "<ISO-8601 UTC Z>",
      "project_id": ..., "project_name": ..., "project_slug": ...,
      "nodes":  [{id, parent_id, tier, label, handle, project_slug,
                  status, model, preview}, ...],
      "edges":  [{id, from, to, kind, label, timestamp, active}, ...],
      "closing_soon": [{feature_name, bead_id, project_name, project_slug,
                        status, progress_pct, eta_iso, owner,
                        recently_closed}, ...]
    }

Source data (all read-only, no writes, no LLM calls, no credentials):

* **nodes** — ``srv._list_sessions_readonly()`` scoped to the caller's project
  with ``srv._resolve_session_project_id`` (same fence as ``GET /api/sessions``),
  minus subagent rows and (by default) archived threads. ``tier`` maps the
  session ``role`` vocabulary (``den_lead``/``alpha``/``orchestrator``/``beta``/
  ``manager``/``pup``/``worker``/``reviewer``/``scout``); an unknown role falls
  back to ``pup``. The Den Lead binding from ``projects.load_den_lead()``
  overrides the tier of its bound thread. ``handle`` is the session's
  ``alpha_handle`` when set, else a roster (``council.list_alphas``) name/alias
  match on ``display_title``/``label``, else ``null``. ``model`` prefers the
  requested model, then ``resolved_model``, then ``actual_model``. ``preview``
  is the server-sanitized ``status_preview``, else ``last_assistant_snippet``,
  else ``blocker_summary``, truncated.
* **edges** — four kinds, each derived from persisted/live state only:
  - ``delegation``: a session's resolved ``parent_id`` link (parent -> child);
    ``active`` while the child thread is not archived and not terminal.
  - ``callback``: the report-back a terminal child owes its parent
    (child -> parent, timestamped ``finished_at``/``updated_at``); ``active``
    while the parent is still live. The parent-callback queue itself is
    in-memory and transient, so terminal status is the persisted evidence.
  - ``bridge``: Alpha-to-Alpha memos/dispatches from ``bridge.list_bridge_log``
    scoped to this project; endpoints must both be nodes in this tree;
    ``active`` while the memo ``status`` is ``unread``.
  - ``channel``: an ``@handle`` mention in a channel message where both the
    author thread and the mentioned handle map to nodes; ``active`` while both
    endpoints are live. Channel records and JSONL logs are read through the
    ``channels`` private pure readers (``_load_index_unlocked`` /
    ``_read_jsonl_unlocked``) because the public ``list_channels`` seeds
    system channels (a write) and a GET must never mutate state.
  "Terminal" means the run finished (done/completed/finished/stopped/partial/
  error/failed/timed_out/cancelled); any other status (running, idle, blocked,
  unknown) counts as live.
* **closing_soon** — top 4 Beads from ``beads_store.list_beads`` (the same
  ``bd list --json --all`` source the Health Cockpit uses) ranked:
  in_progress by nearest ETA, then just-closed (``closed_at`` within
  ``CLOSED_WINDOW_HOURS``), then open, then blocked. ETAs come from
  ``beads_store.compute_beads_eta`` (``estimated_landing_at``); ``null`` for
  just-closed Beads and when the engine is unavailable. ``progress_pct`` is
  only computed for epics with children (closed/total); it stays ``null`` for
  leaf Beads rather than inventing a number. ``feature_name`` is the human
  title with any raw Bead id stripped out (the machine-readable ``bead_id``
  rides along as a separate field, never in the headline). ``owner`` is the
  Bead ``assignee`` verbatim.

Every collector degrades to empty on error (a stalled ``bd`` CLI or corrupt
channel log never 500s the route); the payload simply reports less.
"""

from __future__ import annotations

import datetime
import re
from typing import Any

import beads_store as _beads_store
import bridge as _bridge
import channels as _channels
import channels_routes as _channels_routes
import council as _council
import projects as _projects

__all__ = [
    "SCHEMA_VERSION",
    "handle_get_comms_tree",
    "build_comms_tree",
]

SCHEMA_VERSION = "comms_tree.v1"

# --- tunables ---------------------------------------------------------------
CLOSED_WINDOW_HOURS = 48          # "just closed" window for closing_soon
CLOSING_SOON_MAX = 4              # top-N in the widget
BRIDGE_LOG_SCAN_LIMIT = 100       # newest bridge audit lines considered
CHANNEL_SCAN_LIMIT = 20           # most recently active channels scanned
CHANNEL_MSG_SCAN_LIMIT = 50       # newest messages read per channel
PREVIEW_MAX_CHARS = 280
LABEL_MAX_CHARS = 120
SUBJECT_MAX_CHARS = 120

# --- status / role vocabularies ----------------------------------------------
_TERMINAL_STATUSES = frozenset({
    "done", "completed", "finished", "stopped", "partial",
    "error", "failed", "timed_out", "cancelled", "canceled", "archived",
})
_ACTIVE_BEAD_STATUSES = frozenset(("open", "in_progress", "blocked"))

_TIER_BY_ROLE = {
    "den_lead": "den_lead",
    "alpha": "alpha",
    "orchestrator": "alpha",
    "beta": "beta",
    "manager": "beta",
    "reviewer": "reviewer",
    "pup": "pup",
    "worker": "pup",
    "scout": "pup",
}
_TIER_RANK = {"den_lead": 0, "alpha": 1, "beta": 2, "reviewer": 3, "pup": 4}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _q1(query, key: str, default: str = "") -> str:
    values = (query or {}).get(key) or []
    return str(values[0]) if values else default


def _now_iso_z(now: datetime.datetime | None = None) -> str:
    dt = now if isinstance(now, datetime.datetime) else datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _text(val: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip()[:limit]


def _status_of(row: Any) -> str:
    return str((row or {}).get("status") or "").strip().lower() if isinstance(row, dict) else ""


def _is_live_status(status: str) -> bool:
    return str(status or "").strip().lower() not in _TERMINAL_STATUSES


def _tier_for(session: dict, den_lead_thread_ids: set) -> str:
    sid = str(session.get("id") or "")
    if sid and sid in den_lead_thread_ids:
        return "den_lead"
    role = str(session.get("role") or "").strip().lower()
    return _TIER_BY_ROLE.get(role, "pup")


def _model_for(session: dict) -> str | None:
    for key in ("model", "resolved_model", "actual_model"):
        val = str(session.get(key) or "").strip()
        if val:
            return val
    return None


def _preview_for(session: dict) -> str | None:
    for key in ("status_preview", "last_assistant_snippet", "blocker_summary"):
        val = str(session.get(key) or "").strip()
        if val:
            return _text(val, PREVIEW_MAX_CHARS)
    return None


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------


def _roster_token_maps(roster: list) -> dict:
    """Lowercased handle/name/alias -> roster record maps for handle resolution."""
    by_handle: dict[str, dict] = {}
    by_token: dict[str, dict] = {}
    for alpha in roster:
        if not isinstance(alpha, dict):
            continue
        handle = str(alpha.get("handle") or "").strip().lstrip("@").lower()
        if handle:
            by_handle[handle] = alpha
            by_token.setdefault(handle, alpha)
        name = str(alpha.get("name") or "").strip().lower()
        if name:
            by_token.setdefault(name, alpha)
        for alias in (alpha.get("aliases") or ()):
            token = str(alias or "").strip().lstrip("@").lower()
            if token:
                by_token.setdefault(token, alpha)
    return {"by_handle": by_handle, "by_token": by_token}


def _handle_for(session: dict, roster_maps: dict, den_lead_handle: str, tier: str) -> str | None:
    handle = str(session.get("alpha_handle") or "").strip().lstrip("@").lower()
    if handle:
        return handle
    if tier == "den_lead" and den_lead_handle:
        return den_lead_handle
    for key in ("display_title", "label"):
        token = str(session.get(key) or "").strip().lower()
        if token:
            match = roster_maps["by_token"].get(token)
            if match:
                return str(match.get("handle") or "").strip().lstrip("@").lower() or None
    return None


def _build_nodes(
    sessions: list,
    *,
    project: dict | None,
    den_lead: dict | None,
    roster: list,
) -> tuple[list[dict], dict, dict]:
    """Node dicts + ``{id: node}`` + a mention-token -> node id index."""
    dl = den_lead if isinstance(den_lead, dict) else {}
    den_lead_thread_ids = {str(dl.get("thread_id") or "").strip()} - {""}
    den_lead_handle = str(dl.get("alpha_handle") or "").strip().lstrip("@").lower()
    roster_maps = _roster_token_maps(roster)
    project_slug = _text((project or {}).get("slug"), 64) or None

    nodes: list[dict] = []
    seen: set[str] = set()
    for session in sessions:
        if not isinstance(session, dict):
            continue
        sid = str(session.get("id") or "").strip()
        if not sid or sid in seen or session.get("is_subagent"):
            continue
        seen.add(sid)
        tier = _tier_for(session, den_lead_thread_ids)
        nodes.append({
            "id": sid,
            "parent_id": str(session.get("parent_id") or "").strip() or None,
            "tier": tier,
            "label": _text(session.get("display_title") or session.get("label") or sid, LABEL_MAX_CHARS),
            "handle": _handle_for(session, roster_maps, den_lead_handle, tier),
            "project_slug": project_slug,
            "status": str(session.get("status") or "").strip() or None,
            "model": _model_for(session),
            "preview": _preview_for(session),
        })

    nodes.sort(key=lambda n: (_TIER_RANK.get(n["tier"], 9), n["label"].lower(), n["id"]))
    nodes_by_id = {n["id"]: n for n in nodes}

    # Mention tokens -> node ids: every node handle, plus roster name/alias
    # tokens that resolve to a node handle present in this tree.
    token_index: dict[str, str] = {}
    for node in nodes:
        if node.get("handle"):
            token_index.setdefault(node["handle"], node["id"])
    for token, alpha in roster_maps["by_token"].items():
        handle = str(alpha.get("handle") or "").strip().lstrip("@").lower()
        node_id = token_index.get(handle) if handle else None
        if node_id:
            token_index.setdefault(token, node_id)
    return nodes, nodes_by_id, token_index


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------


def _edge(id_: str, from_id: str, to_id: str, kind: str, label: str, timestamp: Any, active: bool) -> dict:
    return {
        "id": id_,
        "from": from_id,
        "to": to_id,
        "kind": kind,
        "label": label,
        "timestamp": str(timestamp).strip() if timestamp else None,
        "active": bool(active),
    }


def _child_timestamp(session: dict) -> Any:
    for key in ("started_at", "created_at", "updated_at"):
        val = session.get(key)
        if val:
            return val
    return None


def _build_edges(
    sessions: list,
    nodes_by_id: dict,
    token_index: dict,
    bridge_entries: list,
    channel_rows: list,
) -> list[dict]:
    """Derive delegation/callback/bridge/channel edges between tree nodes."""
    session_by_id = {
        str(s.get("id")): s for s in sessions if isinstance(s, dict) and s.get("id")
    }
    edges: list[dict] = []

    # -- delegation (parent -> child) and callback (child -> parent) ----------
    for session in sessions:
        if not isinstance(session, dict):
            continue
        cid = str(session.get("id") or "").strip()
        pid = str(session.get("parent_id") or "").strip()
        if not cid or cid not in nodes_by_id:
            continue
        child_live = _is_live_status(_status_of(session))
        if pid and pid in nodes_by_id and pid != cid:
            edges.append(_edge(
                "delegation:%s:%s" % (pid, cid), pid, cid, "delegation",
                "delegated", _child_timestamp(session), child_live,
            ))
        if pid and pid in nodes_by_id and pid != cid and not child_live:
            parent = nodes_by_id.get(pid) or {}
            parent_live = _is_live_status(str(parent.get("status") or ""))
            stamp = session.get("finished_at") or session.get("updated_at")
            edges.append(_edge(
                "callback:%s" % cid, cid, pid, "callback",
                "reported back", stamp, parent_live,
            ))

    # -- bridge (Alpha-to-Alpha memos/dispatches, both endpoints in tree) -----
    for entry in bridge_entries:
        if not isinstance(entry, dict):
            continue
        from_tid = str(entry.get("from_thread_id") or "").strip()
        to_tid = str(entry.get("to_thread_id") or "").strip()
        if not from_tid or not to_tid or from_tid not in nodes_by_id or to_tid not in nodes_by_id:
            continue
        entry_id = str(entry.get("id") or "").strip() or "brg_unknown"
        edges.append(_edge(
            "bridge:%s" % entry_id, from_tid, to_tid, "bridge",
            _text(entry.get("subject"), SUBJECT_MAX_CHARS) or "bridge memo",
            entry.get("created_at"),
            _status_of(entry) == "unread",
        ))

    # -- channel (@handle mentions between node threads, newest per pair) -----
    channel_best: dict[tuple, dict] = {}
    for row in channel_rows:
        if not isinstance(row, dict):
            continue
        rec = row.get("channel") if isinstance(row.get("channel"), dict) else {}
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
        author_tid = str(author.get("thread_id") or "").strip()
        if not author_tid or author_tid not in nodes_by_id:
            continue
        mentions = msg.get("mentions")
        if not isinstance(mentions, (list, tuple)):
            continue
        slug = _text(rec.get("slug") or rec.get("title") or rec.get("display_name"), 64)
        for mention in mentions:
            target_tid = token_index.get(str(mention or "").strip().lower())
            if not target_tid or target_tid == author_tid or target_tid not in nodes_by_id:
                continue
            pair_key = (author_tid, target_tid)
            existing = channel_best.get(pair_key)
            if existing is not None and str(existing.get("timestamp") or "") >= str(msg.get("ts") or ""):
                continue
            channel_best[pair_key] = {
                "id": "channel:%s:%s" % (author_tid, target_tid),
                "from": author_tid,
                "to": target_tid,
                "kind": "channel",
                "label": ("mentioned in #%s" % slug) if slug else "mentioned",
                "timestamp": msg.get("ts"),
                "active": (
                    _is_live_status(str(nodes_by_id[author_tid].get("status") or ""))
                    and _is_live_status(str(nodes_by_id[target_tid].get("status") or ""))
                ),
            }
    edges.extend(channel_best.values())
    edges.sort(key=lambda e: (e["kind"], e["id"]))
    return edges


# ---------------------------------------------------------------------------
# closing_soon
# ---------------------------------------------------------------------------


def _feature_name(bead: dict, bead_id: str) -> str | None:
    """Human headline: epic-cleaned title with any raw Bead id stripped out."""
    title = _beads_store.clean_epic_title(bead.get("title"))
    if bead_id:
        # Optional bracket/colon wrapper + the raw id, never a longer id that
        # merely starts with it (``wp-ct.1`` must not eat ``wp-ct.10``).
        pattern = (
            r"[\(\[\{<:：]?\s*" + re.escape(str(bead_id)) + r"\s*[\)\}\]>]?(?![\w.])"
        )
        title = re.sub(pattern, " ", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+", " ", title).strip(" -–—:·,")
    return title or None


def _progress_pct(bead: dict, bead_id: str, all_beads: list) -> int | None:
    """Real child-completion percentage for epics; ``None`` for leaf Beads."""
    if not bead_id:
        return None
    children = [
        row for row in all_beads
        if isinstance(row, dict) and _beads_store.extract_parent_id(row) == bead_id
    ]
    if not children:
        return None
    closed = sum(1 for row in children if _status_of(row) == "closed")
    return int(round(100.0 * closed / len(children)))


def _closing_soon(beads: list, eta_map: dict, project: dict | None, *, now: datetime.datetime) -> list[dict]:
    now_utc = now if now.tzinfo else now.replace(tzinfo=datetime.timezone.utc)
    window_start = now_utc - datetime.timedelta(hours=CLOSED_WINDOW_HOURS)
    project_name = _text((project or {}).get("name"), 120) or None
    project_slug = _text((project or {}).get("slug"), 64) or None

    ranked: list[tuple] = []
    for bead in beads:
        if not isinstance(bead, dict):
            continue
        bead_id = str(bead.get("id") or "").strip()
        if not bead_id:
            continue
        status = _status_of(bead)
        eta = eta_map.get(bead_id) if isinstance(eta_map, dict) else None
        eta = eta if isinstance(eta, dict) else {}
        if status in _ACTIVE_BEAD_STATUSES:
            minutes = eta.get("total_eta_minutes")
            try:
                eta_key = float(minutes) if minutes is not None else 1e9
            except (TypeError, ValueError):
                eta_key = 1e9
            phase_rank = {"in_progress": 0, "open": 1, "blocked": 2}.get(status, 3)
            ranked.append((phase_rank, eta_key, bead_id, bead, status, eta, False))
        elif status == "closed":
            closed_dt = _parse_iso(bead.get("closed_at"))
            if closed_dt is None or closed_dt < window_start:
                continue
            ranked.append((1, -closed_dt.timestamp(), bead_id, bead, status, {}, True))

    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    out: list[dict] = []
    for _phase_rank, _key, bead_id, bead, status, eta, recently_closed in ranked[:CLOSING_SOON_MAX]:
        out.append({
            "feature_name": _feature_name(bead, bead_id),
            "bead_id": bead_id,
            "project_name": project_name,
            "project_slug": project_slug,
            "status": status or None,
            "progress_pct": _progress_pct(bead, bead_id, beads),
            "eta_iso": (str(eta.get("estimated_landing_at") or "").strip() or None) if not recently_closed else None,
            "owner": str(bead.get("assignee") or "").strip() or None,
            "recently_closed": recently_closed,
        })
    return out


# ---------------------------------------------------------------------------
# Pure assembly (unit-testable without HTTP or srv)
# ---------------------------------------------------------------------------


def build_comms_tree(
    *,
    sessions: list,
    project_id: str,
    project: dict | None = None,
    den_lead: dict | None = None,
    roster: list | None = None,
    beads: list | None = None,
    eta_map: dict | None = None,
    bridge_entries: list | None = None,
    channel_rows: list | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Assemble the ``comms_tree.v1`` payload from already-collected inputs."""
    now_dt = now if isinstance(now, datetime.datetime) else datetime.datetime.now(datetime.timezone.utc)
    nodes, nodes_by_id, token_index = _build_nodes(
        sessions or [],
        project=project if isinstance(project, dict) else None,
        den_lead=den_lead if isinstance(den_lead, dict) else None,
        roster=roster or [],
    )
    edges = _build_edges(
        sessions or [], nodes_by_id, token_index,
        bridge_entries or [], channel_rows or [],
    )
    closing = _closing_soon(
        beads or [], eta_map or {},
        project if isinstance(project, dict) else None,
        now=now_dt,
    )
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now_iso_z(now_dt),
        "project_id": str(project_id or ""),
        "project_name": _text((project or {}).get("name"), 120) or None,
        "project_slug": _text((project or {}).get("slug"), 64) or None,
        "nodes": nodes,
        "edges": edges,
        "closing_soon": closing,
    }


# ---------------------------------------------------------------------------
# Data collectors (each degrades to empty on error; none ever writes)
# ---------------------------------------------------------------------------


def _collect_sessions(srv, project_id: str, *, include_archived: bool) -> list:
    """Scoped, unarchived, non-subagent sessions for ``project_id``."""
    if srv is None:
        return []
    try:
        listing = srv._list_sessions_readonly()
    except TypeError:
        listing = srv._list_sessions()
    except Exception:
        return []
    if not isinstance(listing, (list, tuple)):
        return []
    try:
        thread_projects = (_projects.load_projects_state() or {}).get("thread_projects") or {}
    except Exception:
        thread_projects = {}
    resolve_pid = getattr(srv, "_resolve_session_project_id", None)
    archived_ids: set = set()
    is_archived_fn = getattr(srv, "_is_session_archived", None)
    if not include_archived and is_archived_fn is not None:
        try:
            clean_fn = getattr(srv, "_clean_archived_ids", None)
            archived_ids = set(clean_fn((_read_config(srv) or {}).get("archived_ids")))
        except Exception:
            archived_ids = set()
    out: list = []
    for session in listing:
        if not isinstance(session, dict) or session.get("is_subagent"):
            continue
        if resolve_pid is not None:
            try:
                sid = resolve_pid(session, thread_projects)
            except Exception:
                sid = str(session.get("project_id") or "")
        else:
            sid = str(session.get("project_id") or "")
        if str(sid or "") != str(project_id or ""):
            continue
        # No ``archived_ids`` truthiness gate here: ``_is_session_archived`` also
        # honors a session's own ``archived`` flag (and aliases), and the GC'd
        # config list can legitimately be empty — GET /api/sessions filters the
        # same way unconditionally.
        if not include_archived and is_archived_fn is not None:
            try:
                if is_archived_fn(session, archived_ids):
                    continue
            except Exception:
                pass
        out.append(session)
    return out


def _read_config(srv) -> dict:
    read_fn = getattr(srv, "_read_wolfeden_config", None)
    if read_fn is None:
        return {}
    try:
        cfg = read_fn()
    except Exception:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _collect_bridge_entries(project_id: str, roster: list) -> list:
    try:
        entries = _bridge.list_bridge_log(
            limit=BRIDGE_LOG_SCAN_LIMIT, project_id=project_id, alphas=roster,
        )
    except Exception:
        return []
    return entries if isinstance(entries, list) else []


def _collect_channel_rows(project_id: str) -> list:
    """Pure-read ``[{channel, message}]`` rows: active channels' recent messages.

    Uses the ``channels`` private readers on purpose: the public
    ``list_channels`` seeds system channels (a write) and a GET must stay
    side-effect free.
    """
    pdir = None
    ch_dir = None
    try:
        pdir = _channels._pdir()
        ch_dir = _channels._channels_dir(pdir, project_id)
        with _channels._project_lock(pdir, project_id):
            index = _channels._load_index_unlocked(pdir, project_id)
        records = [
            rec for rec in (index or {}).get("channels", {}).values()
            if isinstance(rec, dict) and str(rec.get("status") or "active") == "active"
        ]
        records.sort(
            key=lambda r: str(r.get("last_message_at") or r.get("created_at") or ""),
            reverse=True,
        )
    except Exception:
        return []
    rows: list[dict] = []
    for rec in records[:CHANNEL_SCAN_LIMIT]:
        cid = str(rec.get("id") or "").strip()
        if not cid:
            continue
        try:
            with _channels._project_lock(pdir, project_id):
                messages = _channels._read_jsonl_unlocked(
                    _channels._jsonl_path(ch_dir, cid)
                )
        except Exception:
            continue
        for msg in (messages or [])[-CHANNEL_MSG_SCAN_LIMIT:]:
            if isinstance(msg, dict):
                rows.append({"channel": rec, "message": msg})
    return rows


def _collect_beads(project: dict | None, *, allowed_roots: list):
    """``(all_beads, active_beads)`` from the beads store; empty on error.

    Uses the same ``bd list --json --all`` source (and SWR cache) as the Health
    Cockpit, fenced to the project's own roots via ``allowed_roots``.
    """
    cwd = str((project or {}).get("root_cwd") or (project or {}).get("cwd") or "").strip()
    if not cwd:
        return [], []
    try:
        client = _beads_store.BeadsClient(
            timeout=_beads_store.COCKPIT_BD_TIMEOUT_SEC, allowed_roots=allowed_roots or None,
        )
        result = client.list_beads(cwd)
    except Exception:
        return [], []
    if not isinstance(result, dict) or not result.get("ok"):
        return [], []
    all_beads = [row for row in (result.get("beads") or []) if isinstance(row, dict)]
    active = [row for row in all_beads if _status_of(row) in _ACTIVE_BEAD_STATUSES]
    return all_beads, active


def _allowed_roots(project: dict | None) -> list:
    roots: list = []
    if not isinstance(project, dict):
        return roots
    for key in ("root_cwd", "cwd"):
        val = str(project.get(key) or "").strip()
        if val:
            roots.append(val)
            break
    for entry in (project.get("extra_dirs") or []):
        if isinstance(entry, dict):
            text = str(entry.get("path") or entry.get("dir") or "").strip()
        else:
            text = str(entry or "").strip()
        if text:
            roots.append(text)
    return roots


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


def handle_get_comms_tree(handler, path: str, parts: list, query: dict, *, srv=None) -> bool:
    """Handle ``GET /api/comms-tree``. ``False`` when the path shape does not match."""
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "comms-tree":
        return False
    if len(parts) > 2:
        handler._json(404, {"ok": False, "error": f"unknown route: {path}", "code": "not_found"})
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True
    pid, refusal = _channels_routes._resolve_project_for_caller(
        caller, _q1(query, "project_id") or _q1(query, "pid")
    )
    if refusal:
        handler._json(refusal[0], refusal[1])
        return True
    try:
        project = _projects.get_project(pid)
    except Exception:
        project = None
    if project is None:
        handler._json(404, {"ok": False, "error": "project not found", "code": "project_not_found"})
        return True

    include_archived = _q1(query, "include_archived").strip().lower() in ("1", "true", "yes", "on")
    try:
        den_lead = _projects.load_den_lead()
    except Exception:
        den_lead = {}
    try:
        roster = _council.list_alphas()
    except Exception:
        roster = []
    if not isinstance(roster, list):
        roster = []

    sessions = _collect_sessions(srv, pid, include_archived=include_archived)
    bridge_entries = _collect_bridge_entries(pid, roster)
    channel_rows = _collect_channel_rows(pid)
    all_beads, active_beads = _collect_beads(project, allowed_roots=_allowed_roots(project))
    # The ETA engine attributes in-flight work through session logstat; pass the
    # scoped sessions so elapsed-minute estimates use real thread starts.
    try:
        eta_map = _beads_store.compute_beads_eta(
            active_beads,
            all_beads=all_beads,
            sessions=sessions,
            project_id=str(pid or ""),
        )
    except Exception:
        eta_map = {}
    if not isinstance(eta_map, dict):
        eta_map = {}

    payload = build_comms_tree(
        sessions=sessions,
        project_id=str(pid or ""),
        project=project,
        den_lead=den_lead if isinstance(den_lead, dict) else {},
        roster=roster,
        beads=all_beads,
        eta_map=eta_map,
        bridge_entries=bridge_entries,
        channel_rows=channel_rows,
    )
    handler._json(200, payload)
    return True