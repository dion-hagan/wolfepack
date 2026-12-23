"""Lanes taxonomy (wp-06a.17 Phase 2): Alpha domain Lanes over the Beads backlog.

A **Lane** is the top-level view grouping on the Tasks page: one Lane per
registered Domain Alpha seat (its owned domain), plus the project Lead Alpha
mirror when no seat covers it, plus a mandatory ``Unassigned / Cross-Lane``
fallback bucket. The fallback is what makes the taxonomy zero-drop: every Bead
id and every Initiative reference is mapped to *some* Lane, so filtering the
cockpit by a Lane can never hide work.

Lane assignment precedence for a Bead (first match wins, seats in registration
order — primary Pack first):

1. an explicit ``lane:<handle|domain>`` label,
2. label-affinity overlap (the seat's ``label_affinity`` / ``labels`` / domain /
   handle vs. the Bead's labels),
3. assignee match (the Bead's ``assignee`` handle or Alpha display name),
4. inheritance from an assigned ancestor (``parent`` / ``parent-child`` dep,
   walked up to 8 hops — an Initiative epic's Lane covers its child tasks),
5. otherwise ``unassigned``.

Rollups count **non-epic** Beads only (epics are Initiatives, represented via
``initiative_ids``); ``pct_complete`` is the closed share of that total.

Pure derivation lives in :func:`derive_lanes` / :func:`build_lanes_payload`;
:func:`handle_get_lanes` is the thin read-only HTTP layer that ``server.py``
delegates to (the same pattern as ``saved_views.handle_get_views``), so no route
logic or business rules live in the frozen monolith.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable

import beads_store as _beads_store
import projects as _projects

__all__ = [
    "UNASSIGNED_LANE_ID",
    "UNASSIGNED_LANE_NAME",
    "derive_lanes",
    "build_lanes_payload",
    "handle_get_lanes",
    "lane_id_for_handle",
    "safe_lane_suffix",
]

UNASSIGNED_LANE_ID = "unassigned"
UNASSIGNED_LANE_NAME = "Unassigned / Cross-Lane"

_LANE_LABEL_PREFIX = "lane:"
_LANE_ID_BAD_RE = re.compile(r"[^a-z0-9_-]+")
_MAX_PARENT_DEPTH = 8
_HANDLE_MAX_LEN = 24

_CLOSED_STATUSES = frozenset({"closed", "done"})
_IN_PROGRESS_STATUSES = frozenset({"in_progress", "in-progress", "started"})
_BLOCKED_STATUSES = frozenset({"blocked"})

_BUCKET_KEYS = ("open", "in_progress", "blocked", "closed")


# ---------------------------------------------------------------------------
# Lenient row readers (raw ``bd list --json`` rows; never raises)
# ---------------------------------------------------------------------------


def _clean_token(value: Any) -> str:
    """Whitespace-stripped, ``@``-unprefixed string form of *value* ('' when none)."""
    return str(value or "").strip().lstrip("@").strip()


def _norm_key(value: Any) -> str:
    return _clean_token(value).lower()


def safe_lane_suffix(handle: Any) -> str:
    """A Lane-id-safe form of an Alpha *handle*: lowercase ``[a-z0-9_-]``, <=24 chars.

    ``'@Nova' -> 'nova'``; anything that sanitizes to empty yields ``''`` so the
    caller can skip the seat instead of emitting a colliding id.
    """
    suffix = _LANE_ID_BAD_RE.sub("-", _norm_key(handle)).strip("-")
    return suffix[:_HANDLE_MAX_LEN]


def lane_id_for_handle(handle: Any) -> str:
    """Canonical Lane id for an Alpha seat handle: ``alpha:<safe-suffix>`` ('' when unusable)."""
    suffix = safe_lane_suffix(handle)
    return f"alpha:{suffix}" if suffix else ""


def bead_id(bead: dict) -> str:
    """Best-effort bead id from a raw bd row ('' when absent or unusable)."""
    for key in ("id", "bead_id", "issue_id"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def bead_labels(bead: dict) -> list[str]:
    """The row's labels as clean strings (list/tuple, or a comma-separated string)."""
    raw = bead.get("labels")
    if isinstance(raw, (list, tuple)):
        items: Iterable[Any] = raw
    elif isinstance(raw, str):
        items = raw.split(",")
    else:
        items = []
    out: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def is_epic(bead: dict) -> bool:
    return _beads_store.extract_issue_type(bead) == "epic"


def status_bucket(status: Any) -> str:
    """Normalize a raw status into one of open / in_progress / blocked / closed."""
    text = str(status or "").strip().lower()
    if text in _CLOSED_STATUSES:
        return "closed"
    if text in _IN_PROGRESS_STATUSES:
        return "in_progress"
    if text in _BLOCKED_STATUSES:
        return "blocked"
    return "open"


def _seat_match_keys(seat: dict) -> set[str]:
    """Lowercased tokens a Bead label may match to claim this seat as its Lane."""
    keys: set[str] = set()
    handle = _norm_key(seat.get("handle"))
    domain = _norm_key(seat.get("domain"))
    if handle:
        keys.add(handle)
    if domain:
        keys.add(domain)
    for field in ("label_affinity", "labels"):
        raw = seat.get(field)
        if isinstance(raw, (list, tuple)):
            items: Iterable[Any] = raw
        elif isinstance(raw, str):
            items = [raw]
        else:
            items = []
        for item in items:
            key = _norm_key(item)
            if key:
                keys.add(key)
    return keys


# ---------------------------------------------------------------------------
# Seat lanes
# ---------------------------------------------------------------------------


def _build_seat_lanes(project: dict) -> list[dict]:
    """Ordered seat lanes: registered Domain Alpha seats (primary Pack first,
    deduped by handle), then the project-level Lead Alpha mirror when no seat
    covers it. Internal rows carry a private ``_keys`` match set."""
    try:
        seats = _projects.list_project_domain_alphas(project) or []
    except Exception:
        seats = []
    lanes: list[dict] = []
    seen: set[str] = set()
    for seat in seats:
        if not isinstance(seat, dict):
            continue
        handle = _clean_token(seat.get("handle"))
        suffix = safe_lane_suffix(handle)
        if not suffix or suffix in seen:
            continue
        seen.add(suffix)
        domain = str(seat.get("domain") or "").strip()
        lanes.append({
            "id": lane_id_for_handle(handle),
            "name": domain or handle,
            "domain": domain,
            "alpha_handle": handle,
            "_keys": _seat_match_keys(seat),
        })
    lead = _clean_token(project.get("lead_alpha_handle"))
    lead_suffix = safe_lane_suffix(lead)
    if lead and lead_suffix and lead_suffix not in seen:
        lanes.append({
            "id": lane_id_for_handle(lead),
            "name": lead,
            "domain": "",
            "alpha_handle": lead,
            "_keys": _seat_match_keys({"handle": lead}),
        })
    return lanes


def _alpha_name_maps(alphas: list | None) -> dict[str, str]:
    """Lowercased Alpha display name -> handle map (for assignee matches)."""
    name_to_handle: dict[str, str] = {}
    for alpha in alphas or []:
        if not isinstance(alpha, dict):
            continue
        handle = _norm_key(alpha.get("handle"))
        name = str(alpha.get("name") or "").strip().lower()
        if handle and name:
            name_to_handle[name] = handle
    return name_to_handle


def _assign_lanes(
    seat_lanes: list[dict],
    beads: list[dict],
    by_id: dict[str, dict],
    alphas: list | None,
) -> dict[str, str]:
    """Map every bead id to its Lane id. Zero-drop: pass 5 fills the fallback."""
    name_to_handle = _alpha_name_maps(alphas)
    assignment: dict[str, str] = {}

    # Pass 1: explicit ``lane:<handle|domain>`` label (highest precedence).
    for bead in beads:
        bid = bead_id(bead)
        if not bid or bid in assignment:
            continue
        for label in bead_labels(bead):
            low = label.strip().lower()
            if not low.startswith(_LANE_LABEL_PREFIX):
                continue
            token = low[len(_LANE_LABEL_PREFIX):].strip()
            if not token:
                continue
            for lane in seat_lanes:
                if token == _norm_key(lane.get("alpha_handle")) or (
                    lane.get("domain") and token == _norm_key(lane.get("domain"))
                ):
                    assignment[bid] = lane["id"]
                    break
            if bid in assignment:
                break

    # Pass 2: label-affinity overlap (seat labels / affinity / domain / handle).
    for bead in beads:
        bid = bead_id(bead)
        if not bid or bid in assignment:
            continue
        labels = {label.strip().lower() for label in bead_labels(bead) if label.strip()}
        if not labels:
            continue
        for lane in seat_lanes:
            if labels & lane["_keys"]:
                assignment[bid] = lane["id"]
                break

    # Pass 3: assignee match (handle, or the Alpha's display name).
    for bead in beads:
        bid = bead_id(bead)
        if not bid or bid in assignment:
            continue
        who = _norm_key(bead.get("assignee") or bead.get("assigned_to"))
        if not who:
            continue
        for lane in seat_lanes:
            handle = _norm_key(lane.get("alpha_handle"))
            if who == handle or name_to_handle.get(who) == handle:
                assignment[bid] = lane["id"]
                break

    # Pass 4: inherit from an assigned ancestor (epic or parent task), bounded.
    for bead in beads:
        bid = bead_id(bead)
        if not bid or bid in assignment:
            continue
        cursor: Any = bead
        for _ in range(_MAX_PARENT_DEPTH):
            if not isinstance(cursor, dict):
                break
            parent_id = _beads_store.extract_parent_id(cursor)
            if not parent_id or parent_id == bid or parent_id not in by_id:
                break
            parent = by_id[parent_id]
            pid = bead_id(parent)
            if pid and pid in assignment:
                assignment[bid] = assignment[pid]
                break
            if not pid or pid == bid:
                break
            cursor = parent

    # Pass 5: zero-drop fallback — everything else is Unassigned / Cross-Lane.
    for bead in beads:
        bid = bead_id(bead)
        if bid and bid not in assignment:
            assignment[bid] = UNASSIGNED_LANE_ID
    return assignment


# ---------------------------------------------------------------------------
# Public derivation
# ---------------------------------------------------------------------------


def derive_lanes(
    project: dict | None,
    beads: list | None,
    *,
    alphas: list | None = None,
    avatar_exists: Callable[[str], bool] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """Derive the Lane list + bead->lane map for one project.

    Returns ``(lanes, bead_lane_map)`` where *lanes* is the ordered seat lanes
    followed by the mandatory ``unassigned`` lane (always present, even when
    empty), each with its rollup fields, and *bead_lane_map* covers **every**
    bead id (zero-drop). Pure: no I/O beyond the read-only seat enumeration.
    """
    project = project if isinstance(project, dict) else {}
    bead_rows = [b for b in (beads or []) if isinstance(b, dict)]
    seat_lanes = _build_seat_lanes(project)

    by_id: dict[str, dict] = {}
    for bead in bead_rows:
        bid = bead_id(bead)
        if bid and bid not in by_id:
            by_id[bid] = bead

    assignment = _assign_lanes(seat_lanes, bead_rows, by_id, alphas)

    alpha_by_handle: dict[str, dict] = {}
    for alpha in alphas or []:
        if isinstance(alpha, dict):
            handle = _clean_token(alpha.get("handle"))
            if handle:
                alpha_by_handle[handle.lower()] = alpha

    stats: dict[str, dict[str, int]] = {}
    initiatives: dict[str, list[str]] = {}
    init_seen: dict[str, set[str]] = {}

    def _lane_slot(lane_id: str) -> None:
        if lane_id not in stats:
            stats[lane_id] = {"total": 0, **{key: 0 for key in _BUCKET_KEYS}}
            initiatives[lane_id] = []
            init_seen[lane_id] = set()

    def _add_initiative(lane_id: str, ref: str) -> None:
        _lane_slot(lane_id)
        if ref and ref not in init_seen[lane_id]:
            init_seen[lane_id].add(ref)
            initiatives[lane_id].append(ref)

    for bead in bead_rows:
        bid = bead_id(bead)
        lane_id = assignment.get(bid) or UNASSIGNED_LANE_ID
        _lane_slot(lane_id)
        if is_epic(bead):
            # Epics are Initiatives, not tasks: they contribute their id, not a rollup.
            if bid:
                _add_initiative(lane_id, bid)
            continue
        slug = _beads_store.extract_initiative_label(bead)
        if slug:
            _add_initiative(lane_id, f"initiative:{slug}")
        parent_id = _beads_store.extract_parent_id(bead)
        if parent_id and parent_id in by_id and is_epic(by_id[parent_id]):
            # The child's Lane keeps its Initiative pillar visible in the strip.
            _add_initiative(lane_id, parent_id)
        slot = stats[lane_id]
        slot["total"] += 1
        slot[status_bucket(bead.get("status"))] += 1

    def _build_lane(lane_id: str, name: str, domain: str, handle: str) -> dict:
        _lane_slot(lane_id)
        slot = stats[lane_id]
        total = slot["total"]
        alpha = alpha_by_handle.get(_norm_key(handle), {})
        avatar = ""
        if handle and callable(avatar_exists):
            try:
                if avatar_exists(handle):
                    avatar = f"/api/alphas/{handle}/avatar"
            except Exception:
                avatar = ""
        closed = slot["closed"]
        return {
            "id": lane_id,
            "name": name,
            "domain": domain,
            "alpha_handle": handle,
            "alpha_name": str(alpha.get("name") or ""),
            "alpha_avatar": avatar,
            "initiative_ids": initiatives[lane_id],
            "total_beads": total,
            "open_beads": slot["open"],
            "in_progress_beads": slot["in_progress"],
            "blocked_beads": slot["blocked"],
            "closed_beads": closed,
            "pct_complete": round(closed * 100 / total) if total else 0,
        }

    lanes = [_build_lane(ln["id"], ln["name"], ln["domain"], ln["alpha_handle"]) for ln in seat_lanes]
    lanes.append(_build_lane(UNASSIGNED_LANE_ID, UNASSIGNED_LANE_NAME, "", ""))
    return lanes, assignment


def build_lanes_payload(
    project: dict | None,
    beads: list | None,
    *,
    project_id: str = "",
    alphas: list | None = None,
    avatar_exists: Callable[[str], bool] | None = None,
) -> dict:
    """JSON-ready ``GET /api/beads/lanes`` payload (pure; no I/O)."""
    lanes, bead_lane_map = derive_lanes(
        project, beads, alphas=alphas, avatar_exists=avatar_exists
    )
    return {
        "ok": True,
        "project_id": str(project_id or ""),
        "lanes": lanes,
        "bead_lanes": bead_lane_map,
        "counts": {"lanes": len(lanes), "mapped_beads": len(bead_lane_map)},
        "unassigned_lane_id": UNASSIGNED_LANE_ID,
    }


# ---------------------------------------------------------------------------
# Thin HTTP layer (delegated from server.py's _handle_get)
# ---------------------------------------------------------------------------


def _resolve_alphas(srv: Any) -> list:
    """Council Alpha personas for display-name resolution; [] on any failure."""
    council_mod = getattr(srv, "_council", None)
    if council_mod is None:
        try:
            import council as council_mod  # type: ignore[no-redef]
        except Exception:
            return []
    try:
        alphas = council_mod.list_alphas()
    except Exception:
        return []
    if not isinstance(alphas, list):
        return []
    return [a for a in alphas if isinstance(a, dict)]


def _resolve_avatar_exists(srv: Any) -> Callable[[str], bool] | None:
    """``avatar_pipeline.avatar_exists`` when importable; None degrades to no avatars."""
    try:
        import avatar_pipeline

        fn = getattr(avatar_pipeline, "avatar_exists", None)
        if callable(fn):
            return fn
    except Exception:
        pass
    return None


def handle_get_lanes(
    handler: Any,
    path: str,
    parts: list,
    query: dict,
    srv: Any,
) -> bool:
    """Handle ``GET /api/beads/lanes?project_id=<id>`` (read-only Lane rollups).

    Mirrors the ``saved_views.handle_get_views`` delegation contract: returns
    ``False`` for any path this module does not own; otherwise the refusal or
    the JSON payload has already been sent and ``True`` is returned. The caller
    fence and project validation come from ``handler._resolve_beads_context``
    (401 unauthenticated / 403 cross-project / 400 missing project / 404 unknown).
    """
    if path != "/api/beads/lanes" or len(parts) != 3:
        return False
    ctx = handler._resolve_beads_context(
        (query.get("project_id") or [""])[0],
        untrusted_cwd=(query.get("project_cwd") or [""])[0] or (query.get("cwd") or [""])[0],
    )
    if ctx is None:
        return True
    store = getattr(srv, "_beads_store", None)
    if store is None:
        try:
            import beads_store as store  # type: ignore[no-redef]
        except Exception:
            store = None
    if store is None:
        handler._json(503, {"ok": False, "code": "beads_unavailable", "error": "beads store unavailable"})
        return True
    try:
        client = store.BeadsClient(allowed_roots=ctx["allowed_roots"])
        res = client.list_beads(ctx["project_cwd"])
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
        return True
    except Exception:
        handler._json(503, {"ok": False, "code": "bd_error", "error": "beads list failed"})
        return True
    if not (isinstance(res, dict) and res.get("ok")):
        code = str(res.get("code") or "bd_error") if isinstance(res, dict) else "bd_error"
        error = str(res.get("error") or "beads list failed") if isinstance(res, dict) else "beads list failed"
        handler._json(503, {"ok": False, "code": code, "error": error})
        return True
    payload = build_lanes_payload(
        ctx["project"],
        res.get("beads") or [],
        project_id=ctx["project_id"],
        alphas=_resolve_alphas(srv),
        avatar_exists=_resolve_avatar_exists(srv),
    )
    handler._json(200, payload)
    return True