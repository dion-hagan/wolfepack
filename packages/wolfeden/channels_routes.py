"""HTTP/SSE route layer for Initiative & System Channels v1 (wp-m2a.2 Phase 2).

Stdlib only, and it never imports ``server`` (that is passed lazily as ``srv``),
mirroring ``task_recovery.py`` / ``visual_inbox.py`` / ``task_ledger.py``. Every
handler follows the module convention::

    handle_*(handler, path, parts, query|payload, *, srv=None) -> bool

returning ``True`` when the path shape matched and a response was sent, and
``False`` so ``server.py`` can fall through to its own routing.

Token safety is inherited from ``channels.py`` (spec §0): route handlers never
call an LLM themselves. Wakes happen only through the injected ``wake_fn``,
which delegates to ``srv._deliver_parent_callback_to_thread`` — the same 0-token
delivery path the Beta callback flow uses, with its paid-route gate (wp-4y0.30)
and busy-session ``RuntimeError`` intact.

0-token server hooks (spec §3):

* :func:`emit_bead_channel_event` — Bead create/update/close mirrors into the
  parent Initiative channel (or reconciles the epic's own channel).
* :func:`emit_pulse_channel_event` — Pulse phase transitions and boot auto-resume
  post one line to ``#ops-pulse``.

Both hooks are internally non-fatal: they swallow every exception, return a
bool, and never wake anyone (``append_system_event`` posts with ``no_wake``).

All timestamps are ISO-8601 UTC (produced by ``channels.py``); this module adds
no storage of its own beyond small in-process caches, all droppable via
:func:`_reset_state` so tests never leak state between cases.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

import beads_store as _beads_store
import channels as _channels
import council as _council
import projects as _projects

__all__ = [
    "handle_get_channels",
    "handle_patch_channels",
    "handle_post_channels",
    "emit_bead_channel_event",
    "emit_pulse_channel_event",
    "resolve_channel_mention",
    "wake_channel_target",
    "passive_digest_header",
    "reset_state",
]


# ---------------------------------------------------------------------------
# In-process caches (never persisted; reset in tests via _reset_state)
# ---------------------------------------------------------------------------

_RECON_TTL_SEC = 60.0
_RECON_CACHE: dict[str, tuple[float, list[dict]]] = {}
_RECON_LOCK = threading.RLock()

_BEAD_EVENT_BURST_SEC = 600.0  # spec §3.1.1: consecutive transitions share a thread
_BEAD_EVENT_STATE: dict[tuple[str, str], dict] = {}
_BEAD_EVENT_LOCK = threading.RLock()

# Server-side hop inheritance (M1): tracks the hop_count of the most recent
# channel_mention wake delivered to a thread so agent-to-agent ping-pong hits
# the G4 hop breaker even if the replying agent omits hop_count in its POST body.
_RECENT_WAKE_HOP_TTL_SEC = 900.0
_RECENT_WAKE_HOPS: dict[tuple[str, str, str], tuple[int, float]] = {}
_RECENT_WAKE_LOCK = threading.RLock()

_PULSE_PHASE_STATE: dict[str, str] = {"last_phase": ""}
_PULSE_LOCK = threading.RLock()

_THREAD_COUNT_CACHE: dict[tuple[str, int], int] = {}
_THREAD_COUNT_LOCK = threading.RLock()


def _reset_state() -> None:
    """Drop every in-process cache. Called by tests between cases."""
    with _RECON_LOCK:
        _RECON_CACHE.clear()
    with _BEAD_EVENT_LOCK:
        _BEAD_EVENT_STATE.clear()
    with _RECENT_WAKE_LOCK:
        _RECENT_WAKE_HOPS.clear()
    with _PULSE_LOCK:
        _PULSE_PHASE_STATE["last_phase"] = ""
    with _THREAD_COUNT_LOCK:
        _THREAD_COUNT_CACHE.clear()


def _record_wake_hops(pid: str, cid: str, wake_results: list) -> None:
    """Remember delivered hop_count per woken target thread for server-side loop breaking."""
    now = time.time()
    with _RECENT_WAKE_LOCK:
        stale = [k for k, (_h, ts) in _RECENT_WAKE_HOPS.items() if (now - ts) > _RECENT_WAKE_HOP_TTL_SEC]
        for k in stale:
            _RECENT_WAKE_HOPS.pop(k, None)
        for wr in (wake_results or []):
            if not isinstance(wr, dict) or str(wr.get("status") or "") != "woken":
                continue
            target_tid = str(wr.get("target_thread_id") or "").strip()
            if not target_tid:
                continue
            try:
                hop = max(0, int(wr.get("hop_count") or 0))
            except (TypeError, ValueError):
                hop = 0
            if hop > 0:
                _RECENT_WAKE_HOPS[(str(pid), str(cid), target_tid)] = (hop, now)


def _resolve_post_hop_count(pid: str, cid: str, caller: dict, body: dict) -> int:
    """Resolve effective hop_count for a POST /messages call (M1 / spec G4).

    Human posts always reset hop_count to 0. Agent posts take the max of any
    explicit payload ``hop_count`` and any unexpired server-tracked wake hop
    for ``(pid, cid, sender_thread_id)`` so ping-pong always trips max_hops.
    """
    if not isinstance(caller, dict) or caller.get("kind") == "human":
        return 0
    explicit_hop = 0
    raw_hop = body.get("hop_count")
    if raw_hop is not None and not isinstance(raw_hop, bool):
        try:
            explicit_hop = max(0, int(raw_hop))
        except (TypeError, ValueError):
            explicit_hop = 0
    tid = str(caller.get("thread_id") or "").strip()
    inherited_hop = 0
    if tid:
        now = time.time()
        with _RECENT_WAKE_LOCK:
            rec = _RECENT_WAKE_HOPS.get((str(pid), str(cid), tid))
            if rec is not None:
                if (now - rec[1]) <= _RECENT_WAKE_HOP_TTL_SEC:
                    inherited_hop = rec[0]
                else:
                    _RECENT_WAKE_HOPS.pop((str(pid), str(cid), tid), None)
    return max(explicit_hop, inherited_hop)


# Alias kept for the sibling-module naming convention.
reset_state = _reset_state


# ---------------------------------------------------------------------------
# Caller, project fence & error helpers
# ---------------------------------------------------------------------------

_PUP_TIERS = frozenset({"pup", "worker", "reviewer"})
_MUTATION_TIERS = frozenset({"alpha", "den_lead"})


def _caller_key(caller) -> str:
    """Stable per-caller thread key for cursors/reactions (``human`` when blank)."""
    caller = caller if isinstance(caller, dict) else {}
    return str(caller.get("thread_id") or "").strip() or "human"


def _caller_label(caller) -> str:
    """Short human-readable actor name for ``created_by`` / archive log lines."""
    caller = caller if isinstance(caller, dict) else {}
    if caller.get("kind") == "human" or not str(caller.get("thread_id") or "").strip():
        return "human"
    handle = str(caller.get("alpha_handle") or "").strip().lstrip("@").lower()
    if handle:
        return handle
    return str(caller.get("thread_id")).strip()


def _resolve_project_for_caller(caller, requested_pid: str = ""):
    """Fence a caller to one project (spec §1.3 preamble).

    Returns ``(project_id, None)`` on success or ``(None, (status, body))`` when
    the call must be refused. Humans (Den Lead reads across projects) and
    unscoped agents must name ``project_id``; project-scoped agents may only
    reach their own project.
    """
    caller = caller if isinstance(caller, dict) else {}
    if not caller.get("authenticated"):
        return None, (401, {"ok": False, "error": "authentication required", "code": "unauthenticated"})
    kind = str(caller.get("kind") or "")
    tier = str(caller.get("tier") or "").strip().lower()
    caller_pid = str(caller.get("project_id") or "").strip()
    requested = str(requested_pid or "").strip()
    if kind == "human":
        if not requested:
            return None, (400, {"ok": False, "error": "project_id is required", "code": "project_id_required"})
        return requested, None
    if tier == "den_lead" or not caller_pid:
        if not requested:
            return None, (400, {"ok": False, "error": "project_id is required", "code": "project_id_required"})
        return requested, None
    # Project-scoped agent: same-project fence, explicit mismatch is a 403.
    if requested and requested != caller_pid:
        return None, (403, {"ok": False, "error": "cross-project access denied", "code": "cross_project_denied"})
    return caller_pid, None


def _ensure_mutation_allowed(caller):
    """Create/sync/PATCH/archive is Human, Alpha or Den Lead only (spec §1.3)."""
    caller = caller if isinstance(caller, dict) else {}
    if not caller.get("authenticated"):
        return (401, {"ok": False, "error": "authentication required", "code": "unauthenticated"})
    if caller.get("kind") == "human":
        return None
    tier = str(caller.get("tier") or "").strip().lower()
    if tier in _MUTATION_TIERS:
        return None
    return (403, {
        "ok": False,
        "error": "channel management is restricted to Human/Alpha/Den Lead",
        "code": "alpha_only",
    })


def _ensure_not_pup_on_locked_channel(caller, rec) -> bool:
    """True when a pup-tier caller is refused on a system/read-only channel."""
    if not isinstance(caller, dict):
        return False
    tier = str(caller.get("tier") or "").strip().lower()
    if tier not in _PUP_TIERS:
        return False
    if not isinstance(rec, dict):
        return False
    return str(rec.get("kind") or "") == "system" or bool(rec.get("read_only_for_pups"))


def _q1(query, key: str, default: str = "") -> str:
    values = (query or {}).get(key) or []
    return str(values[0]) if values else default


def _send_channel_error(handler, exc: BaseException) -> None:
    """Map channels exceptions onto HTTP status codes (spec §1.3)."""
    if isinstance(exc, _channels.ChannelNotFoundError):
        handler._json(404, {"ok": False, "error": str(exc), "code": "channel_not_found"})
    elif isinstance(exc, _channels.ChannelConflictError):
        handler._json(409, {"ok": False, "error": str(exc), "code": "channel_conflict"})
    elif isinstance(exc, _channels.ChannelArchivedError):
        handler._json(409, {"ok": False, "error": str(exc), "code": "channel_archived"})
    elif isinstance(exc, _channels.ChannelError):
        handler._json(400, {"ok": False, "error": str(exc), "code": "channel_error"})
    else:
        handler._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}", "code": "channel_error"})


def _publish(srv, event_name: str, payload: dict) -> None:
    """Fan an SSE event onto the sidebar hub; never fatal."""
    hub = getattr(srv, "_SIDEBAR_SSE_HUB", None) if srv is not None else None
    if hub is None:
        return
    try:
        hub.publish(event_name, payload)
    except Exception:
        pass


def _archived_payload(pid: str, rec: dict) -> dict:
    return {
        "project_id": pid,
        "channel_id": rec.get("id"),
        "slug": rec.get("slug"),
        "status": rec.get("status"),
        "archived_at": rec.get("archived_at"),
    }


def _reply_summary_for(pid: str, cid: str, message, *, projects_dir=None):
    """spec §1.4 ``reply_summary`` object for a threaded message, else ``None``.

    ``reply_count`` counts every message sharing the thread root (the same number
    ``list_messages`` reports on the root's thread pill); ``last_reply_at`` is the
    newest ``ts`` inside that thread. Pure read of the JSONL tail — never fatal.
    """
    root = str((message or {}).get("thread_root_id") or "").strip()
    if not root:
        return None
    count = 0
    last_ts = ""
    try:
        pdir = _channels._pdir(projects_dir)
        path = _channels._jsonl_path(_channels._channels_dir(pdir, pid), cid)
        msgs = _channels._read_jsonl_unlocked(path)
    except Exception:
        msgs = []
    for msg in msgs:
        if isinstance(msg, dict) and str(msg.get("thread_root_id") or "").strip() == root:
            count += 1
            ts_text = str(msg.get("ts") or "")
            if ts_text > last_ts:
                last_ts = ts_text
    return {"thread_root_id": root, "reply_count": count, "last_reply_at": last_ts or None}


def _publish_channel_message(srv, pid: str, cid: str, slug, message, *, projects_dir=None) -> None:
    """Fan one ``channel_message`` SSE event; ``reply_summary`` only when threaded."""
    payload = {
        "project_id": pid,
        "channel_id": cid,
        "slug": slug,
        "message": message if isinstance(message, dict) else {},
    }
    summary = _reply_summary_for(pid, cid, message, projects_dir=projects_dir)
    if summary is not None:
        payload["reply_summary"] = summary
    _publish(srv, "channel_message", payload)


# ---------------------------------------------------------------------------
# Initiative reconciliation (system + epic channels, lazily on read)
# ---------------------------------------------------------------------------


_CLOSED_EPIC_STATUSES = ("closed", "done", "cancelled")


def _epic_rows_from_beads(cwd: str, pid: str = "") -> list[dict]:
    """All ``epic`` + ``initiative``-labelled Beads for a project cwd (spec §2).

    A closed epic with no channel yet is skipped: never provision a channel just
    to archive it (spec §2.2, same guard as the bead-event hook). Closed epics
    that already have an initiative channel still pass through so reconciliation
    can archive or restore them.
    """
    if not cwd:
        return []
    try:
        res = _beads_store.list_beads(cwd)
    except Exception:
        return []
    if not isinstance(res, dict) or not res.get("ok"):
        return []
    known_initiative_ids: set[str] | None = None
    if pid:
        try:
            known_initiative_ids = {
                str(rec.get("initiative_id") or "").strip().lower()
                for rec in (_channels.list_channels(pid, include_archived=True).get("channels") or [])
                if isinstance(rec, dict) and str(rec.get("initiative_id") or "").strip()
            }
        except Exception:
            known_initiative_ids = None  # channel index unreadable: keep every row
    out: list[dict] = []
    for bead in res.get("beads") or []:
        if not isinstance(bead, dict):
            continue
        issue_type = str(bead.get("issue_type") or "").strip().lower()
        labels = {str(item).strip().lower() for item in (bead.get("labels") or []) if isinstance(item, str)}
        if issue_type != "epic" or "initiative" not in labels:
            continue
        status = str(bead.get("status") or "").strip().lower()
        if (
            known_initiative_ids is not None
            and status in _CLOSED_EPIC_STATUSES
            and str(bead.get("id") or "").strip().lower() not in known_initiative_ids
        ):
            continue
        out.append(bead)
    return out


def _reconcile_unlocked(pid: str) -> list[dict]:
    cwd = ""
    try:
        proj = _projects.get_project(pid)
        if isinstance(proj, dict):
            cwd = str(proj.get("root_cwd") or "")
    except Exception:
        cwd = ""
    epics = _epic_rows_from_beads(cwd, pid)
    try:
        return _channels.sync_initiative_channels(pid, epics)
    except Exception:
        return []


def _reconcile_project_channels(pid: str, *, force: bool = False) -> list[dict]:
    """Ensure system + active Initiative channels; short-TTL cached (spec §2)."""
    now = time.time()
    with _RECON_LOCK:
        cached = _RECON_CACHE.get(pid)
        if not force and cached is not None and cached[0] > now:
            return cached[1]
    recs = _reconcile_unlocked(pid)
    with _RECON_LOCK:
        _RECON_CACHE[pid] = (time.time() + _RECON_TTL_SEC, recs)
    return recs


def _invalidate_recon(pid: str | None = None) -> None:
    with _RECON_LOCK:
        if pid is None:
            _RECON_CACHE.clear()
        else:
            _RECON_CACHE.pop(str(pid), None)


def _find_channel_by_initiative(pid: str, epic_id: str, *, projects_dir=None) -> dict | None:
    """The initiative channel record whose ``initiative_id`` matches an epic."""
    target = str(epic_id or "").strip().lower()
    if not target:
        return None
    try:
        listing = _channels.list_channels(pid, include_archived=True, projects_dir=projects_dir)
    except Exception:
        return None
    for rec in listing.get("channels") or []:
        if isinstance(rec, dict) and str(rec.get("initiative_id") or "").strip().lower() == target:
            return rec
    return None


def _tail_message(pid: str, cid: str, *, projects_dir=None):
    """The newest JSONL line of a channel (for SSE echoes of hook-written lines)."""
    try:
        pdir = _channels._pdir(projects_dir)
        path = _channels._jsonl_path(_channels._channels_dir(pdir, pid), cid)
        msgs = _channels._read_jsonl_unlocked(path)
        for msg in reversed(msgs):
            if isinstance(msg, dict):
                return msg
    except Exception:
        pass
    return None


def _thread_count_for(pid: str, cid: str, *, projects_dir=None) -> int:
    """Distinct Slack thread roots in a channel's JSONL (mtime-cached)."""
    try:
        pdir = _channels._pdir(projects_dir)
        path = _channels._jsonl_path(_channels._channels_dir(pdir, pid), cid)
        mtime_ns = os.stat(path).st_mtime_ns
    except OSError:
        return 0
    key = (str(path), int(mtime_ns))
    with _THREAD_COUNT_LOCK:
        cached = _THREAD_COUNT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        msgs = _channels._read_jsonl_unlocked(path)
    except Exception:
        return 0
    roots = set()
    for msg in msgs:
        if isinstance(msg, dict):
            root = str(msg.get("thread_root_id") or "").strip()
            if root:
                roots.add(root)
    count = len(roots)
    with _THREAD_COUNT_LOCK:
        for stale in [k for k in _THREAD_COUNT_CACHE if k[0] == key[0]]:
            _THREAD_COUNT_CACHE.pop(stale, None)
        _THREAD_COUNT_CACHE[key] = count
    return count


# ---------------------------------------------------------------------------
# Mention resolution & wake delivery (spec §4.2 / §4.4)
# ---------------------------------------------------------------------------


def resolve_channel_mention(handle, project_id, *, srv=None, projects_dir=None) -> dict:
    """Map a channel ``@handle`` to a live Alpha seat inside one project.

    Resolution order (spec §4.2): canonical handle -> ``aliases[]`` -> unique
    display-name first token. Broadcast handles never reach here (``channels.py``
    reports them as ``ignored_broadcast``).
    """
    token = str(handle or "").strip().lstrip("@").lower()
    if not token:
        return {"status": "unknown_handle", "reason": "empty_mention"}
    try:
        roster = [entry for entry in _council.list_alphas() if isinstance(entry, dict)]
    except Exception:
        roster = []
    canonical = ""
    for entry in roster:
        if token == str(entry.get("handle") or "").strip().lower():
            canonical = str(entry.get("handle") or "").strip()
            break
    if not canonical:
        for entry in roster:
            aliases = entry.get("aliases") or []
            if any(
                isinstance(alias, str) and token == alias.strip().lstrip("@").lower()
                for alias in aliases
            ):
                canonical = str(entry.get("handle") or "").strip()
                break
    if not canonical:
        matches = set()
        for entry in roster:
            name = str(entry.get("name") or "").strip()
            first = name.split()[0].lower() if name else ""
            if first and first == token:
                handle_text = str(entry.get("handle") or "").strip()
                if handle_text:
                    matches.add(handle_text)
        if len(matches) == 1:
            canonical = next(iter(matches))
    if not canonical:
        return {"status": "unknown_handle", "reason": f"no alpha seat for @{token}"}
    seat = None
    if srv is not None:
        try:
            finder = getattr(srv, "_find_live_alpha_thread", None)
            if callable(finder):
                seat = finder(canonical, project_id=project_id, same_project_only=True)
        except Exception:
            seat = None
    if not isinstance(seat, dict):
        return {"status": "unknown_handle", "reason": f"alpha '{canonical}' has no live thread in this project"}
    tid = str(seat.get("id") or "").strip()
    if not tid:
        return {"status": "unknown_handle", "reason": "alpha seat has no thread id"}
    return {"status": "ok", "target_thread_id": tid}


def _roster_entry_for_token(token: str, by_token: dict, name_first: dict):
    """Roster entry for a handle/alias/unique-first-name token (spec §4.2 order)."""
    entry = by_token.get(token)
    if isinstance(entry, dict):
        return entry
    matches = {by_token[handle] for handle in name_first.get(token, ()) if handle in by_token}
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _roster_enricher():
    """Build a read-time author enricher from the live Alpha roster (spec §5.2).

    Applied by ``GET /api/channels/<id>/messages`` via ``list_messages``'
    ``enrich_author_fn``: an agent author's stored ``display_name``/``avatar_emoji``
    are overlaid with the roster's true name and emoji so legacy handles (e.g.
    ``@torin``) always render under the current true name (``Rook``). Human and
    system authors pass through untouched; the JSONL history is never rewritten.
    """
    try:
        roster = [entry for entry in _council.list_alphas() if isinstance(entry, dict)]
    except Exception:
        roster = []
    by_token: dict[str, dict] = {}
    name_first: dict[str, set] = {}
    for entry in roster:
        handle_text = str(entry.get("handle") or "").strip().lower()
        if handle_text and handle_text not in by_token:
            by_token[handle_text] = entry
        for alias in entry.get("aliases") or []:
            alias_text = str(alias or "").strip().lstrip("@").lower()
            if alias_text and alias_text not in by_token:
                by_token[alias_text] = entry
        name = str(entry.get("name") or "").strip()
        first = name.split()[0].lower() if name else ""
        if first and handle_text:
            name_first.setdefault(first, set()).add(handle_text)

    def enrich(author_rec):
        if not isinstance(author_rec, dict):
            return author_rec
        if str(author_rec.get("kind") or "").strip().lower() != "agent":
            return author_rec
        token = str(author_rec.get("handle") or "").strip().lstrip("@").lower()
        entry = _roster_entry_for_token(token, by_token, name_first)
        if not isinstance(entry, dict):
            return author_rec
        out = dict(author_rec)
        name = str(entry.get("name") or "").strip()
        if name:
            out["display_name"] = name
        avatar = ""
        for key in ("avatar_emoji", "emoji", "avatar"):
            avatar = str(entry.get(key) or "").strip()
            if avatar:
                break
        if avatar:
            out["avatar_emoji"] = avatar[:16]
        return out

    return enrich


def wake_channel_target(*, target_thread_id, prompt, channel, message, hop_count, srv=None) -> dict:
    """Deliver one bounded wake prompt through the Beta-callback path (spec §4.4).

    ``srv._deliver_parent_callback_to_thread`` owns the paid-route gate
    (wp-4y0.30: ``blocked`` routes and ``requires_confirmation`` refusals) and
    raises ``RuntimeError`` for busy sessions; both map onto non-fatal statuses
    here so a refused wake never breaks the post that requested it.
    """
    deliver = getattr(srv, "_deliver_parent_callback_to_thread", None) if srv is not None else None
    if not callable(deliver):
        return {"ok": False, "status": "wake_failed", "reason": "delivery unavailable"}
    try:
        outcome = deliver(str(target_thread_id), str(prompt))
    except RuntimeError as exc:
        return {"ok": False, "status": "callback_blocked", "reason": str(exc)}
    except Exception as exc:
        return {"ok": False, "status": "wake_failed", "reason": f"{type(exc).__name__}: {exc}"}
    if isinstance(outcome, tuple) and len(outcome) >= 2:
        ok, reason = outcome[0], outcome[1]
    elif isinstance(outcome, tuple) and len(outcome) == 1:
        ok, reason = outcome[0], ""
    else:
        ok, reason = bool(outcome), ""
    if ok is True:
        return {"ok": True}
    reason_text = str(reason or "")
    lowered = reason_text.lower()
    if any(marker in lowered for marker in ("blocked", "confirm", "paid", "fallback", "routing")):
        return {"ok": False, "status": "skipped_paid_route_blocked", "reason": reason_text or "routing blocked"}
    return {"ok": False, "status": "callback_blocked", "reason": reason_text or "delivery refused"}


def _make_wake_fn(srv):
    def wake(**kwargs):
        return wake_channel_target(**kwargs, srv=srv)

    return wake


def _make_resolver_fn(srv):
    def resolve(handle, project_id):
        return resolve_channel_mention(handle, project_id, srv=srv)

    return resolve


def _author_from_caller(caller, *, srv=None) -> dict:
    """Build the channels author record for the calling session (spec §4.2).

    True names come from the live session table when available, then the Alpha
    roster; ``alias_handles`` rides along so legacy handles keep resolving to
    the same author.
    """
    caller = caller if isinstance(caller, dict) else {}
    tid = str(caller.get("thread_id") or "").strip()
    if caller.get("kind") == "human" or not tid:
        return {
            "kind": "human",
            "handle": "human",
            "display_name": "Human",
            "role": "human",
            "thread_id": "",
        }
    tier = str(caller.get("tier") or "").strip().lower()
    if tier in ("pup", "worker", "reviewer"):
        role = "pup"
    elif tier:
        role = tier
    else:
        role = "pup"
    handle = str(caller.get("alpha_handle") or "").strip().lstrip("@").lower()
    display = ""
    if srv is not None:
        try:
            lister = getattr(srv, "_list_sessions", None)
            sessions = lister() if callable(lister) else []
        except Exception:
            sessions = []
        for session in sessions or []:
            if isinstance(session, dict) and str(session.get("id") or "").strip() == tid:
                display = str(session.get("display_title") or session.get("label") or "").strip()
                if not handle:
                    handle = str(session.get("alpha_handle") or "").strip().lstrip("@").lower()
                break
    alias_handles: list[str] = []
    avatar_emoji = ""
    if handle:
        try:
            roster_entry = _council.find_alpha(handle)
        except Exception:
            roster_entry = None
        if isinstance(roster_entry, dict):
            if not display:
                display = str(roster_entry.get("name") or "").strip()
            alias_handles = [
                str(item) for item in (roster_entry.get("aliases") or []) if isinstance(item, str)
            ]
            for key in ("avatar_emoji", "emoji", "avatar"):
                avatar_emoji = str(roster_entry.get(key) or "").strip()
                if avatar_emoji:
                    break
    if not display:
        display = handle.capitalize() if handle else tid
    if not handle:
        handle = tid
    author = {
        "kind": "agent",
        "handle": handle,
        "display_name": display or handle,
        "role": role,
        "thread_id": tid,
    }
    if alias_handles:
        author["alias_handles"] = alias_handles[:16]
    if avatar_emoji:
        author["avatar_emoji"] = avatar_emoji[:16]
    return author


def _pulse_is_lock_drain(srv) -> bool:
    """True when the Pulse service reports a ``lock_drain`` phase (cached only)."""
    if srv is None:
        return False
    try:
        status_fn = getattr(srv, "_get_pulse_status_for_banner", None)
        if not callable(status_fn):
            return False
        try:
            status = status_fn(cached_only=True)
        except TypeError:
            status = status_fn()
        return isinstance(status, dict) and str(status.get("phase") or "") == "lock_drain"
    except Exception:
        return False


def passive_digest_header(project_id, thread_id, role, msg_body: str) -> str:
    """Passive 1-line ``[Channels: ...]`` digest for a natural turn (spec §4.5 / G5).

    Returns ``msg_body`` unchanged when there is no project, the turn already
    carries a digest, or the caller is not a project Alpha/Beta. Pure read: it
    never seeds cursors, never wakes anyone, and swallows store errors.
    """
    body = str(msg_body or "")
    pid = str(project_id or "").strip()
    if not pid or "[Channels:" in body:
        return body
    if str(role or "").strip().lower() not in ("alpha", "beta"):
        return body
    try:
        digest = _channels.format_unread_channels_digest(pid, str(thread_id or "").strip())
    except Exception:
        return body
    if not digest:
        return body
    return digest + "\n\n" + body


# ---------------------------------------------------------------------------
# GET /api/channels*
# ---------------------------------------------------------------------------


def handle_get_channels(handler, path: str, parts: list, query: dict, *, srv=None) -> bool:
    """Handle ``GET /api/channels``, ``/unread``, ``/<id>`` and ``/<id>/messages``."""
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "channels":
        return False
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True
    try:
        if len(parts) == 2:
            _get_list_channels(handler, caller, query, srv=srv)
            return True
        if len(parts) == 3:
            if parts[2] == "unread":
                _get_unread_channels(handler, caller, query, srv=srv)
            else:
                _get_one_channel(handler, caller, query, parts[2])
            return True
        if len(parts) == 4 and parts[3] == "messages":
            _get_channel_messages(handler, caller, query, parts[2])
            return True
    except Exception as exc:  # pragma: no cover - defensive
        _send_channel_error(handler, exc)
        return True
    handler._json(404, {"ok": False, "error": f"unknown route: {path}", "code": "not_found"})
    return True


def _get_list_channels(handler, caller, query, *, srv=None) -> None:
    pid, refusal = _resolve_project_for_caller(caller, _q1(query, "project_id") or _q1(query, "pid"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    status_f = (_q1(query, "status", "active") or "active").strip().lower()
    if status_f not in ("active", "archived", "all"):
        handler._json(400, {"ok": False, "error": "status must be active|archived|all", "code": "invalid_status"})
        return
    kind_f = _q1(query, "kind").strip().lower() or None
    include_archived = status_f in ("archived", "all")
    _reconcile_project_channels(pid)
    listing = _channels.list_channels(
        pid, include_archived=include_archived, kind=kind_f, thread_id=_caller_key(caller)
    )
    channels_out = listing.get("channels") or []
    if status_f == "archived":
        channels_out = [rec for rec in channels_out if str(rec.get("status")) == "archived"]
    unread = listing.get("unread_by_channel") or {}
    for rec in channels_out:
        cid = str(rec.get("id") or "")
        try:
            rec["unread_count"] = int(unread.get(cid) or 0)
        except (TypeError, ValueError):
            rec["unread_count"] = 0
        rec["thread_count"] = _thread_count_for(pid, cid)
    handler._json(200, {
        "ok": True,
        "project_id": pid,
        "channels": channels_out,
        "unread_by_channel": unread,
    })


def _get_unread_channels(handler, caller, query, *, srv=None) -> None:
    pid, refusal = _resolve_project_for_caller(caller, _q1(query, "project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    thread_key = _caller_key(caller)
    listing = _channels.list_channels(pid, include_archived=False, thread_id=thread_key)
    unread = listing.get("unread_by_channel") or {}
    rows = []
    total = 0
    for rec in listing.get("channels") or []:
        cid = str(rec.get("id") or "")
        unread_count = int(unread.get(cid) or 0)
        try:
            cursor = _channels.read_cursor(pid, cid, thread_id=thread_key)
            cursor_seq = int(cursor.get("last_read_seq") or 0)
        except Exception:
            cursor_seq = 0
        total += unread_count
        rows.append({
            "id": cid,
            "slug": rec.get("slug"),
            "kind": rec.get("kind"),
            "unread_count": unread_count,
            "last_seq": int(rec.get("last_seq") or 0),
            "cursor_seq": cursor_seq,
        })
    handler._json(200, {"ok": True, "project_id": pid, "total_unread": total, "channels": rows})


def _get_one_channel(handler, caller, query, cid: str) -> None:
    pid, refusal = _resolve_project_for_caller(caller, _q1(query, "project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    rec = _channels.get_channel(pid, cid)
    if rec is None:
        handler._json(404, {"ok": False, "error": f"unknown channel: {cid}", "code": "channel_not_found"})
        return
    cursor = _channels.read_cursor(pid, cid, thread_id=_caller_key(caller))
    handler._json(200, {
        "ok": True,
        "channel": rec,
        "cursor": {"last_read_seq": int(cursor.get("last_read_seq") or 0)},
    })


def _get_channel_messages(handler, caller, query, cid: str) -> None:
    pid, refusal = _resolve_project_for_caller(caller, _q1(query, "project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    try:
        since_raw = _q1(query, "since_seq").strip()
        before_raw = _q1(query, "before_seq").strip()
        limit_raw = _q1(query, "limit").strip()
        res = _channels.list_messages(
            pid,
            cid,
            since_seq=int(since_raw) if since_raw else None,
            before_seq=int(before_raw) if before_raw else None,
            limit=int(limit_raw) if limit_raw else 50,
            kind=_q1(query, "kind").strip() or None,
            thread_root_id=_q1(query, "thread_root_id").strip() or None,
            include_replies=_q1(query, "include_replies").strip().lower() in ("1", "true", "yes", "on"),
            enrich_author_fn=_roster_enricher(),
        )
    except _channels.ChannelError as exc:
        # Store-level validation (unknown channel/kind/thread root) keeps its own
        # 404/400 mapping instead of collapsing into the invalid_query catch-all.
        _send_channel_error(handler, exc)
        return
    except (TypeError, ValueError):
        handler._json(400, {
            "ok": False,
            "error": "since_seq/before_seq/limit must be integers",
            "code": "invalid_query",
        })
        return
    except Exception as exc:
        _send_channel_error(handler, exc)
        return
    handler._json(200, {"ok": True, **res})


# ---------------------------------------------------------------------------
# POST /api/channels*
# ---------------------------------------------------------------------------


def handle_post_channels(handler, path: str, parts: list, payload, *, srv=None) -> bool:
    """Handle every ``POST /api/channels*`` mutation."""
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "channels":
        return False
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True
    body = payload if isinstance(payload, dict) else {}
    try:
        if len(parts) == 2:
            _post_create_channel(handler, caller, body, srv=srv)
            return True
        if len(parts) == 3 and parts[2] == "sync":
            _post_sync_channels(handler, caller, body, srv=srv)
            return True
        if len(parts) == 4:
            cid = parts[2]
            action = parts[3]
            if action == "messages":
                _post_message(handler, caller, body, cid, srv=srv)
                return True
            if action == "read":
                _post_read(handler, caller, body, cid)
                return True
            if action == "archive":
                _post_archive(handler, caller, body, cid, srv=srv)
                return True
            if action == "react":
                _post_react(handler, caller, body, cid, srv=srv)
                return True
    except Exception as exc:  # pragma: no cover - defensive
        _send_channel_error(handler, exc)
        return True
    handler._json(404, {"ok": False, "error": f"unknown route: {path}", "code": "not_found"})
    return True


def _post_create_channel(handler, caller, body: dict, *, srv=None) -> None:
    refusal = _ensure_mutation_allowed(caller)
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    kind = str(body.get("kind") or "custom").strip().lower()
    if kind != "custom":
        handler._json(400, {"ok": False, "error": "only custom channels can be created", "code": "invalid_kind"})
        return
    slug = str(body.get("slug") or "").strip()
    if not slug:
        handler._json(400, {"ok": False, "error": "slug is required", "code": "slug_required"})
        return
    try:
        rec = _channels.create_custom_channel(
            pid,
            slug=slug,
            title=str(body.get("title") or "").strip() or f"#{slug}",
            topic=str(body.get("topic") or ""),
            pinned_summary=str(body.get("pinned_summary") or ""),
            created_by=_caller_label(caller),
            display_name=str(body.get("display_name") or ""),
        )
    except Exception as exc:
        _send_channel_error(handler, exc)
        return
    _invalidate_recon(pid)
    _publish(srv, "channel_created", {"project_id": pid, "channel": rec})
    handler._json(201, {"ok": True, "channel": rec})


def _post_sync_channels(handler, caller, body: dict, *, srv=None) -> None:
    refusal = _ensure_mutation_allowed(caller)
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    try:
        before = {
            str(rec.get("id")): rec
            for rec in _channels.list_channels(pid, include_archived=True).get("channels") or []
        }
        _reconcile_project_channels(pid, force=True)
        after = {
            str(rec.get("id")): rec
            for rec in _channels.list_channels(pid, include_archived=True).get("channels") or []
        }
    except Exception as exc:
        _send_channel_error(handler, exc)
        return
    created, archived, reopened = [], [], []
    for cid, rec in after.items():
        old = before.get(cid)
        if old is None:
            created.append(rec)
            continue
        old_status = str(old.get("status") or "")
        new_status = str(rec.get("status") or "")
        if old_status != "archived" and new_status == "archived":
            archived.append(rec)
        elif old_status == "archived" and new_status != "archived":
            reopened.append(rec)
    for rec in created:
        _publish(srv, "channel_created", {"project_id": pid, "channel": rec})
    for rec in archived:
        _publish(srv, "channel_archived", _archived_payload(pid, rec))
    for rec in reopened:  # spec §1.4: the archived event also fires on reopen
        _publish(srv, "channel_archived", _archived_payload(pid, rec))
    handler._json(200, {
        "ok": True,
        "project_id": pid,
        "created": created,
        "archived": archived,
        "reopened": reopened,
    })


def _post_message(handler, caller, body: dict, cid: str, *, srv=None) -> None:
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    rec = None
    try:
        rec = _channels.get_channel(pid, cid)
    except Exception:
        rec = None
    if _ensure_not_pup_on_locked_channel(caller, rec):
        handler._json(403, {"ok": False, "error": "pups cannot post to this channel", "code": "pup_forbidden"})
        return
    body_text = body.get("body")
    if not isinstance(body_text, str) or not body_text.strip():
        handler._json(400, {"ok": False, "error": "body is required", "code": "body_required"})
        return
    thread_key = _caller_key(caller)
    lock_drain = _pulse_is_lock_drain(srv)
    effective_hop = _resolve_post_hop_count(pid, cid, caller, body)
    try:
        res = _channels.post_message(
            pid,
            cid,
            body=body_text,
            author=_author_from_caller(caller, srv=srv),
            kind=str(body.get("kind") or "note").strip() or "note",
            refs=body.get("refs") if isinstance(body.get("refs"), list) else None,
            # spec §1.3 names ``suppress_wake``; agents also send ``no_wake`` — both work.
            no_wake=bool(body.get("suppress_wake") or body.get("no_wake") or False),
            hop_count=effective_hop,
            meta=body.get("meta") if isinstance(body.get("meta"), dict) else None,
            dedup_key=str(body.get("dedup_key") or "").strip() or None,
            thread_root_id=str(body.get("thread_root_id") or "").strip() or None,
            reply_to_msg_id=str(body.get("reply_to_msg_id") or "").strip() or None,
            resolve_mention_fn=_make_resolver_fn(srv),
            wake_fn=_make_wake_fn(srv),
            is_pulse_lock_drain=lock_drain,
        )
    except Exception as exc:
        _send_channel_error(handler, exc)
        return
    message = res.get("message") if isinstance(res, dict) else {}
    message = message if isinstance(message, dict) else {}
    deduped = bool(res.get("deduped")) if isinstance(res, dict) else False
    wake_results = (res.get("wake_results") or []) if isinstance(res, dict) else []
    if wake_results:
        _record_wake_hops(pid, cid, wake_results)
    # spec §4.1: the sender's own cursor advances past the message they posted.
    try:
        _channels.mark_read(pid, cid, thread_id=thread_key, seq=int(message.get("seq") or 0))
    except Exception:
        pass
    if not deduped:
        channel_rec = res.get("channel") if isinstance(res, dict) else None
        _publish_channel_message(
            srv, pid, cid,
            (channel_rec or {}).get("slug") if isinstance(channel_rec, dict) else None,
            message,
        )
    handler._json(200 if deduped else 201, {
        "ok": True,
        "message": message,
        "wakes": (res.get("wake_results") or []) if isinstance(res, dict) else [],
        "channel": res.get("channel") if isinstance(res, dict) else None,
        "deduped": deduped,
    })


def _post_read(handler, caller, body: dict, cid: str) -> None:
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    rec = _channels.get_channel(pid, cid)
    if rec is None:
        handler._json(404, {"ok": False, "error": f"unknown channel: {cid}", "code": "channel_not_found"})
        return
    raw_seq = body.get("seq")
    if raw_seq is None:
        seq = int(rec.get("last_seq") or 0)  # spec §1.3: defaults to the channel head
    else:
        try:
            seq = int(raw_seq)
        except (TypeError, ValueError):
            handler._json(400, {"ok": False, "error": "seq must be an integer", "code": "invalid_seq"})
            return
    res = _channels.mark_read(pid, cid, thread_id=_caller_key(caller), seq=seq)
    handler._json(200, {"ok": True, "last_read_seq": int(res.get("last_read_seq") or seq)})


def _post_archive(handler, caller, body: dict, cid: str, *, srv=None) -> None:
    refusal = _ensure_mutation_allowed(caller)
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    try:
        rec = _channels.archive_channel(
            pid,
            cid,
            archived=bool(body.get("archived", True)),
            reason=str(body.get("reason") or ""),
            actor=_caller_label(caller),
        )
    except Exception as exc:
        _send_channel_error(handler, exc)
        return
    _invalidate_recon(pid)
    _publish(srv, "channel_archived", _archived_payload(pid, rec))
    handler._json(200, {"ok": True, "channel": rec})


def _post_react(handler, caller, body: dict, cid: str, *, srv=None) -> None:
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return
    msg_id = str(body.get("msg_id") or "").strip()
    emoji = str(body.get("emoji") or "").strip()
    if not msg_id or not emoji:
        handler._json(400, {"ok": False, "error": "msg_id and emoji are required", "code": "reaction_required"})
        return
    try:
        res = _channels.toggle_reaction(pid, cid, msg_id, emoji, _caller_key(caller))
    except Exception as exc:
        _send_channel_error(handler, exc)
        return
    _publish(srv, "channel_reaction", {
        "project_id": pid,
        "channel_id": cid,
        "msg_id": res.get("msg_id"),
        "reactions": res.get("reactions"),
    })
    handler._json(200, {
        "ok": True,
        "msg_id": res.get("msg_id"),
        "emoji": res.get("emoji"),
        "added": res.get("added"),
        "actors": res.get("actors"),
        "reactions": res.get("reactions"),
    })


# ---------------------------------------------------------------------------
# PATCH /api/channels/<id>
# ---------------------------------------------------------------------------


def handle_patch_channels(handler, path: str, parts: list, payload, *, srv=None) -> bool:
    """Handle ``PATCH /api/channels/<id>`` (title/display_name/topic/pinned/wake/read-only)."""
    if len(parts) != 3 or parts[0] != "api" or parts[1] != "channels":
        return False
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True
    refusal = _ensure_mutation_allowed(caller)
    if refusal:
        handler._json(refusal[0], refusal[1])
        return True
    cid = parts[2]
    body = payload if isinstance(payload, dict) else {}
    pid, refusal = _resolve_project_for_caller(caller, body.get("project_id"))
    if refusal:
        handler._json(refusal[0], refusal[1])
        return True
    updates = {
        key: body[key]
        for key in ("title", "display_name", "topic", "pinned_summary", "wake_policy", "read_only_for_pups")
        if key in body
    }
    if not updates:
        handler._json(400, {
            "ok": False,
            "error": "no updatable fields (title, display_name, topic, pinned_summary, wake_policy, read_only_for_pups)",
            "code": "no_updates",
        })
        return True
    try:
        rec = _channels.update_channel(pid, cid, updates)
    except Exception as exc:
        _send_channel_error(handler, exc)
        return True
    _publish(srv, "channel_updated", {"project_id": pid, "channel": rec})
    handler._json(200, {"ok": True, "channel": rec})
    return True


# ---------------------------------------------------------------------------
# 0-token Bead mirror hook (spec §3.1.1)
# ---------------------------------------------------------------------------


def _priority_text(bead: dict) -> str:
    raw = str(bead.get("priority") if bead.get("priority") is not None else "").strip()
    if not raw or raw.lower() in ("?", "none", "null"):
        return "P?"
    digits = "".join(ch for ch in raw if ch.isdigit())
    if digits:
        return "P" + (digits.lstrip("0") or "0")
    return "P?"


def _is_initiative_epic(bead) -> bool:
    if not isinstance(bead, dict):
        return False
    issue_type = str(bead.get("issue_type") or "").strip().lower()
    labels = {str(item).strip().lower() for item in (bead.get("labels") or []) if isinstance(item, str)}
    return issue_type == "epic" and "initiative" in labels


def _child_parent_id(bead) -> str:
    """Parent epic id for a child Bead, tolerating both bd JSON shapes.

    ``beads_store.extract_parent_id`` reads ``parent``/``parent_id``/``dependencies``;
    the CLI's raw ``list --json`` rows use ``depends_on`` + ``dep_types`` instead.
    """
    if not isinstance(bead, dict):
        return ""
    try:
        parent = _beads_store.extract_parent_id(bead)
    except Exception:
        parent = None
    if parent:
        return str(parent).strip()
    dep_types = bead.get("dep_types")
    if not isinstance(dep_types, dict):
        dep_types = {}
    deps = bead.get("depends_on")
    if isinstance(deps, list):
        for dep in deps:
            dep_id = str(dep or "").strip()
            if not dep_id:
                continue
            dep_type = str(dep_types.get(dep_id) or dep_types.get(str(dep)) or "").strip().lower()
            if dep_type in ("parent-child", "parent"):
                return dep_id
            if not dep_type and not dep_types:
                # No typing information at all: treat bare deps as parent candidates.
                return dep_id
    dependencies = bead.get("dependencies")
    if isinstance(dependencies, list):
        for dep in dependencies:
            if not isinstance(dep, dict):
                continue
            if str(dep.get("type") or "").strip().lower() in ("parent-child", "parent"):
                target = str(dep.get("depends_on_id") or dep.get("id") or dep.get("target") or "").strip()
                if target:
                    return target
    return ""


def _enrich_bead(bead, bead_id: str, project_cwd: str) -> dict:
    """Fill labels/issue_type/title from the store when the caller passed a thin row."""
    if not isinstance(bead, dict):
        return {}
    if ("labels" in bead and "issue_type" in bead) or not project_cwd or not bead_id:
        return bead
    try:
        res = _beads_store.get_bead(project_cwd, bead_id)
    except Exception:
        return bead
    if isinstance(res, dict) and res.get("ok") and isinstance(res.get("bead"), dict):
        merged = dict(bead)
        for key in ("labels", "issue_type", "title", "status", "priority"):
            if key in res["bead"] and key not in merged:
                merged[key] = res["bead"][key]
        return merged
    return bead


def _bead_event_line(event: str, bead: dict, *, old_status: str = "", reason: str = "", assignee: str = "") -> str:
    """One ``●``/``✓`` transition line (spec §3.1.1)."""
    bead_id = str(bead.get("id") or "").strip()
    if not bead_id:
        return ""
    ev = str(event or "").strip().lower()
    if ev == "closed":
        reason_text = str(reason or "").strip()
        if reason_text:
            return f"✓ {bead_id} closed — {reason_text}"
        return f"✓ {bead_id} closed"
    prio = _priority_text(bead)
    new_status = str(bead.get("status") or "").strip().lower() or "open"
    if ev == "created":
        return f"● {bead_id} [{prio}] {new_status} (created)"
    old = str(old_status or "").strip().lower() or new_status
    line = f"● {bead_id} [{prio}] {old} -> {new_status}"
    claimed = str(assignee or "").strip()
    if claimed:
        line += f" (claimed by {claimed})"
    return line


def _burst_thread(pid: str, bead_id: str):
    """``(thread_root_id, reply_to_msg_id)`` for a bead's consecutive lines.

    Transitions within the 10-minute burst window share one Slack-style thread
    (spec §3.1.1); a stale window starts a fresh root.
    """
    key = (str(pid), str(bead_id))
    now = time.time()
    with _BEAD_EVENT_LOCK:
        state = _BEAD_EVENT_STATE.get(key)
        if state is None or (now - float(state.get("last_ts") or 0.0)) > _BEAD_EVENT_BURST_SEC:
            state = {"root_id": None, "last_id": None, "last_ts": now}
            _BEAD_EVENT_STATE[key] = state
        else:
            state["last_ts"] = now
        return state.get("root_id"), state.get("last_id")


def _remember_burst(pid: str, bead_id: str, message) -> None:
    if not isinstance(message, dict):
        return
    msg_id = str(message.get("id") or "").strip()
    if not msg_id:
        return
    root = str(message.get("thread_root_id") or "").strip() or msg_id
    key = (str(pid), str(bead_id))
    now = time.time()
    with _BEAD_EVENT_LOCK:
        stale = [k for k, v in _BEAD_EVENT_STATE.items() if (now - float(v.get("last_ts") or 0.0)) > _BEAD_EVENT_BURST_SEC]
        for k in stale:
            _BEAD_EVENT_STATE.pop(k, None)
        _BEAD_EVENT_STATE[key] = {"root_id": root, "last_id": msg_id, "last_ts": now}


def _append_bead_line(pid: str, cid: str, line: str, bead_id: str, *, projects_dir=None, srv=None):
    """Post one bead_event line, threading bursts; returns the message dict."""
    root_id, reply_to = _burst_thread(pid, bead_id)
    try:
        res = _channels.append_system_event(
            pid, cid, body=line, kind="bead_event",
            thread_root_id=root_id, reply_to_msg_id=reply_to,
            projects_dir=projects_dir,
        )
    except _channels.ChannelError:
        # A stale thread root must never break the log line: post it flat.
        res = _channels.append_system_event(pid, cid, body=line, kind="bead_event", projects_dir=projects_dir)
        with _BEAD_EVENT_LOCK:
            _BEAD_EVENT_STATE.pop((str(pid), str(bead_id)), None)
    message = res.get("message") if isinstance(res, dict) else None
    _remember_burst(pid, bead_id, message)
    return message if isinstance(message, dict) else {}


def _emit_bead_channel_event(event, *, project_id, bead, project_cwd="", old_status="",
                             reason="", assignee="", srv=None, projects_dir=None) -> bool:
    pid = str(project_id or "").strip()
    bead = _enrich_bead(bead if isinstance(bead, dict) else {}, str((bead or {}).get("id") or "").strip(), project_cwd)
    if not pid or not isinstance(bead, dict):
        return False
    bead_id = str(bead.get("id") or "").strip()
    if not bead_id:
        return False
    _invalidate_recon(pid)

    if _is_initiative_epic(bead):
        epic = dict(bead)
        if str(event or "").strip().lower() == "closed":
            epic["status"] = "closed"
        before = _find_channel_by_initiative(pid, bead_id, projects_dir=projects_dir)
        if before is None and str(epic.get("status") or "").strip().lower() in ("closed", "done", "cancelled"):
            # Never create a channel just to archive it again (spec §2.2).
            return False
        try:
            after = _channels.ensure_initiative_channel(pid, epic, projects_dir=projects_dir)
        except Exception:
            return False
        if not isinstance(after, dict):
            return False
        before_status = str((before or {}).get("status") or "")
        after_status = str(after.get("status") or "")
        if before is None:
            _publish(srv, "channel_created", {"project_id": pid, "channel": after})
        elif before_status != "archived" and after_status == "archived":
            _publish(srv, "channel_archived", _archived_payload(pid, after))
            tail = _tail_message(pid, str(after.get("id") or ""), projects_dir=projects_dir)
            if tail is not None:
                _publish_channel_message(
                    srv, pid, str(after.get("id") or ""), after.get("slug"), tail,
                    projects_dir=projects_dir,
                )
        elif before_status == "archived" and after_status != "archived":
            _publish(srv, "channel_archived", _archived_payload(pid, after))  # reopen trigger
        else:
            _publish(srv, "channel_updated", {"project_id": pid, "channel": after})
        return True

    # Child bead -> one line in the parent Initiative channel (spec §3.1.1).
    parent_id = _child_parent_id(bead)
    if not parent_id:
        return False
    if not project_cwd:
        return False
    try:
        pres = _beads_store.get_bead(project_cwd, parent_id)
    except Exception:
        return False
    parent = pres.get("bead") if isinstance(pres, dict) and pres.get("ok") else None
    if not isinstance(parent, dict) or not _is_initiative_epic(parent):
        return False
    if str(parent.get("status") or "").strip().lower() in ("closed", "done", "cancelled"):
        return False  # archived history stays untouched
    rec = _find_channel_by_initiative(pid, parent_id, projects_dir=projects_dir)
    if rec is None:
        try:
            rec = _channels.ensure_initiative_channel(pid, parent, projects_dir=projects_dir)
        except Exception:
            return False
    if not isinstance(rec, dict) or str(rec.get("status") or "") == "archived":
        return False
    cid = str(rec.get("id") or "").strip()
    line = _bead_event_line(event, bead, old_status=old_status, reason=reason, assignee=assignee)
    if not line or not cid:
        return False
    message = _append_bead_line(pid, cid, line, bead_id, projects_dir=projects_dir)
    _publish_channel_message(srv, pid, cid, rec.get("slug"), message, projects_dir=projects_dir)
    return True


def emit_bead_channel_event(event, *, project_id, bead, project_cwd="", old_status="",
                            reason="", assignee="", srv=None, projects_dir=None) -> bool:
    """Non-fatal 0-token Bead -> channel mirror. Never raises; returns True on a write."""
    try:
        return _emit_bead_channel_event(
            event, project_id=project_id, bead=bead, project_cwd=project_cwd,
            old_status=old_status, reason=reason, assignee=assignee, srv=srv,
            projects_dir=projects_dir,
        )
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 0-token Pulse mirror hook (spec §3.1.3)
# ---------------------------------------------------------------------------


def _emit_pulse_channel_event_inner(*, status, result, srv, projects_dir) -> bool:
    line = ""
    phase = ""
    drift = 0
    if isinstance(result, dict):
        if result.get("ran") and not result.get("already_consumed"):
            woken = result.get("woken")
            n_woken = len(woken) if isinstance(woken, list) else 0
            errors = result.get("errors")
            n_errors = len(errors) if isinstance(errors, list) else 0
            line = f"▶ Pulse online after restart — resumed {n_woken} thread(s)"
            if n_errors:
                line += f" ({n_errors} error(s))"
            if result.get("rolled_back"):
                line += " — rolled back"
        if result.get("triggered") is True:
            phase = str(result.get("phase") or "").strip().lower() or "lock_drain"
    if isinstance(status, dict):
        phase_now = str(status.get("phase") or "").strip().lower()
        if phase_now:
            phase = phase_now
        try:
            drift = int(status.get("drift_commits") or 0)
        except (TypeError, ValueError):
            drift = 0
    with _PULSE_LOCK:
        last_phase = str(_PULSE_PHASE_STATE.get("last_phase") or "")
        if phase:
            _PULSE_PHASE_STATE["last_phase"] = phase
    if not line:
        if phase == "lock_drain" and last_phase != "lock_drain":
            line = "🔒 Pulse entering lock_drain — restart cycle armed"
            if isinstance(result, dict):
                reason_text = str(result.get("reason") or "").strip()
                if reason_text:
                    line += f" ({reason_text})"
        elif phase == "wind_down" and last_phase != "wind_down" and drift > 0:
            line = f"🌙 Pulse wind_down — {drift} drift commit(s) pending restart"
    if not line:
        return False
    cid = _channels.SYSTEM_CHANNELS[0][0]
    slug = _channels.SYSTEM_CHANNELS[0][1]
    try:
        res = _channels.append_system_event(
            _channels.DEN_PROJECT_ID, cid, kind="pulse_event", body=line,
            projects_dir=projects_dir,
        )
    except Exception:
        return False
    message = res.get("message") if isinstance(res, dict) else None
    _publish_channel_message(
        srv, _channels.DEN_PROJECT_ID, cid, slug,
        message if isinstance(message, dict) else {}, projects_dir=projects_dir,
    )
    return True


def emit_pulse_channel_event(*, status=None, result=None, srv=None, projects_dir=None) -> bool:
    """Non-fatal 0-token Pulse -> ``#ops-pulse`` mirror. Never raises.

    Emits only on real transitions: boot auto-resume (``result.ran``), entry
    into ``lock_drain``, and ``wind_down`` while drift commits remain. A clean
    ``trigger_now`` skip never posts (spec §3.1.3).
    """
    try:
        return _emit_pulse_channel_event_inner(
            status=status, result=result, srv=srv, projects_dir=projects_dir
        )
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 0-token PR/Deploy feed hook (wp-m2a.5, spec §3.1.2)
# ---------------------------------------------------------------------------

#: Slug of the reserved system channel that receives deploy feed events.
DEPLOY_CHANNEL_SLUG = "deploys"


def _deploy_channel_entry():
    """The ``(channel_id, slug, title, topic)`` entry for ``#deploys``, or None."""
    for entry in _channels.SYSTEM_CHANNELS:
        if entry[1] == DEPLOY_CHANNEL_SLUG:
            return entry
    return None


def emit_deploy_channel_event(event, *, projects_dir=None, srv=None) -> bool:
    """Non-fatal 0-token PR/deploy event -> ``#deploys`` mirror. Never raises.

    ``event`` is one PRMonitor deploy payload (pr_monitor.py, wp-m2a.5): keys
    ``event_kind``, ``repo``, ``pr_number``, ``url``, ``head_sha``, ``body``
    and ``dedup_key``. The message uses ``SYSTEM_AUTHOR`` with ``no_wake=True``
    (never wakes any agent, ``mentions=[]``) and dedups through the channels
    tail window, so a repeated key is dropped. When ``srv`` is None the running
    server module is resolved from ``sys.modules`` for SSE fan-out (a no-op
    when WolfeDen is not in this process).
    """
    try:
        if not isinstance(event, dict):
            return False
        body = str(event.get("body") or "").strip()
        if not body:
            return False
        entry = _deploy_channel_entry()
        if not entry:
            return False
        cid, slug = entry[0], entry[1]
        url = str(event.get("url") or "").strip()
        res = _channels.append_system_event(
            _channels.DEN_PROJECT_ID, cid, kind="deploy_event", body=body,
            refs=[url] if url else None,
            meta={
                "event_kind": str(event.get("event_kind") or ""),
                "repo": str(event.get("repo") or ""),
                "pr_number": event.get("pr_number"),
                "head_sha": str(event.get("head_sha") or ""),
            },
            dedup_key=event.get("dedup_key"),
            projects_dir=projects_dir,
        )
        if srv is None:
            srv = sys.modules.get("server")
        message = res.get("message") if isinstance(res, dict) else None
        _publish_channel_message(
            srv, _channels.DEN_PROJECT_ID, cid, slug,
            message if isinstance(message, dict) else {}, projects_dir=projects_dir,
        )
        return True
    except Exception:
        return False