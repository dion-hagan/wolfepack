"""HTTP route layer for Bead Attachments & Progression Story (wp-ew5.1 Phase 2).

Stdlib only, and it never imports ``server`` (that is passed lazily as ``srv``),
mirroring ``channels_routes.py`` / ``task_recovery.py`` / ``visual_inbox.py``.
Every handler follows the module convention::

    handle_*(handler, path, parts, query|payload, *, srv=None) -> bool

returning ``True`` when the path shape matched and a response was sent, and
``False`` so ``server.py`` can fall through to its own routing.

All storage, fence and story logic lives in ``beads_attachments.py`` (Phase 1);
this module only does auth -> shape parse -> store call -> HTTP mapping:

* ``GET /api/beads/<id>/attachments`` (``?project_id=&kind=&stage=``) lists the
  sidecar manifest entries for one bead.
* ``GET /api/beads/<id>/attachments/<att_id>/content`` streams the raw payload
  with ``Content-Type: <mime_type>``, ``nosniff`` and ``no-store``; HTML and SVG
  additionally carry ``Content-Security-Policy: sandbox`` so direct browsing can
  never execute scripts in the WolfeDen origin. Both reads re-validate the
  project fence on every request.
* ``POST /api/beads/<id>/attachments`` accepts inline ``content`` (text),
  ``content_base64`` (binary) or a workspace ``file_path`` pointer (optionally
  ``snapshot_from_file``). The author is always resolved from the authenticated
  caller, never from the body. ``dedupe=true`` returns the existing record with
  ``200 {"deduped": true}`` on a sha256 hit; a fresh attachment is ``201``.
* ``DELETE /api/beads/<id>/attachments/<att_id>`` drops the manifest entry and
  the snapshot blob; a ``pointer`` attachment never touches its workspace file.
  Mutations use the standard beads fence (``mutate=True``): Pup -> 403
  ``pup_forbidden``, cross-project agent -> 403, demo mode -> 403.

Enrichment helpers are called from ``server.py`` inside non-fatal try/except
blocks and degrade to empty on any store failure:

* :func:`enrich_bead_attachments_and_story` — one ``GET /api/beads/<id>`` gains
  ``wolfeden.attachments``, ``wolfeden.attachment_count`` and the chronological
  ``wolfeden.story``.
* :func:`attach_counts_to_beads` — bead lists and preview batches gain
  ``wolfeden.attachment_count`` from a single O(1) manifest read.

Auth: every route runs through ``handler._resolve_beads_context(...)``, which
sends 401 (unauthenticated / invalid token), 403 (cross-project, Pup mutation,
demo mode) or 400 (missing/invalid project_id) itself; store-level failures map
through :func:`_send_store_error`.
"""

from __future__ import annotations

import base64
import binascii
import urllib.parse
from typing import Any

import beads_attachments as _ba

__all__ = [
    "handle_get_beads_attachments",
    "handle_post_beads_attachments",
    "handle_delete_beads_attachments",
    "enrich_bead_attachments_and_story",
    "attach_counts_to_beads",
]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

# Media types whose raw bytes can execute scripts when browsed directly; their
# content responses additionally carry ``Content-Security-Policy: sandbox``.
_SANDBOX_MIMES = frozenset({
    "text/html",
    "image/svg+xml",
    "application/xhtml+xml",
    "text/xml",
    "application/xml",
})


def _needs_sandbox_csp(mime_type: str) -> bool:
    """True for HTML, SVG, XHTML, and any XML media type that may run scripts (SF-2)."""
    base = str(mime_type or "").split(";", 1)[0].strip().lower()
    return base in _SANDBOX_MIMES or base.endswith("+xml")


def _q1(query, key: str, default: str = "") -> str:
    values = (query or {}).get(key) or []
    return str(values[0]) if values else default


def _is_attachments_shape(parts) -> bool:
    """True for the shared ``api/beads/<id>/attachments...`` prefix."""
    return (
        len(parts) >= 4
        and str(parts[0]) == "api"
        and str(parts[1]) == "beads"
        and str(parts[3]) == "attachments"
    )


def _send_store_error(handler, exc: BaseException) -> None:
    """Map Phase-1 store exceptions onto HTTP status codes.

    ``FileNotFoundError`` (missing entry / blob / pointer target) -> 404,
    ``PermissionError`` (outside the fence, protected secret, symlink) -> 403,
    ``BeadAttachmentsError`` and any other ``ValueError`` (field validation,
    snapshot size, sha256 mismatch) -> 400. Anything unexpected -> 500.
    """
    if isinstance(exc, FileNotFoundError):
        handler._json(404, {"ok": False, "error": str(exc), "code": "attachment_not_found"})
    elif isinstance(exc, PermissionError):
        handler._json(403, {"ok": False, "error": str(exc), "code": "fence_denied"})
    elif isinstance(exc, _ba.BeadAttachmentsError):
        handler._json(400, {"ok": False, "error": str(exc), "code": "attachment_error"})
    elif isinstance(exc, ValueError):
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_attachment"})
    else:
        handler._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}", "code": "attachment_error"})


def _author_from_caller(caller, *, srv=None) -> dict:
    """Build the attachment author record for the calling session.

    Mirrors ``channels_routes._author_from_caller`` minus the channels-only
    fields: a human caller is always ``human``; an agent keeps its thread token's
    alpha handle / thread id, upgraded with the live session's display title when
    the session table is reachable (never fatal). The payload can never override
    this, so a thread cannot spoof another author.
    """
    caller = caller if isinstance(caller, dict) else {}
    if caller.get("kind") == "human":
        return {"kind": "human", "handle": "human", "display_name": "Human", "thread_id": ""}
    tid = str(caller.get("thread_id") or "").strip()
    handle = str(caller.get("alpha_handle") or "").strip().lstrip("@").lower()
    display = ""
    if srv is not None and tid:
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
    if not display:
        display = handle.capitalize() if handle else tid
    if not handle:
        handle = tid
    return {"kind": "agent", "handle": handle, "display_name": display or handle, "thread_id": tid}


# ---------------------------------------------------------------------------
# GET /api/beads/<id>/attachments[/<att_id>/content]
# ---------------------------------------------------------------------------


def handle_get_beads_attachments(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Serve the attachment list (len 4) or one raw payload (len 6, ``content``).

    Both shapes re-validate the caller and the project fence through
    ``handler._resolve_beads_context``; content reads also pass ``allowed_roots``
    so a pointer attachment re-proves its workspace fence on every request.
    """
    if not _is_attachments_shape(parts):
        return False
    is_content = len(parts) == 6 and str(parts[5]) == "content"
    if len(parts) != 4 and not is_content:
        return False
    bead_id = urllib.parse.unquote(str(parts[2]))
    att_id = urllib.parse.unquote(str(parts[4])) if is_content else ""
    ctx = handler._resolve_beads_context(
        _q1(query, "project_id"),
        untrusted_cwd=_q1(query, "project_cwd") or _q1(query, "cwd"),
    )
    if ctx is None:
        return True
    store = _ba.get_store()
    try:
        if is_content:
            data, mime, _record = store.read_attachment_content(
                ctx["project_id"], bead_id, att_id, allowed_roots=ctx["allowed_roots"]
            )
        else:
            attachments = store.list_attachments(
                ctx["project_id"],
                bead_id,
                kind=_q1(query, "kind") or None,
                stage=_q1(query, "stage") or None,
            )
    except Exception as exc:
        _send_store_error(handler, exc)
        return True
    if is_content:
        extra_headers = {"Content-Security-Policy": "sandbox"} if _needs_sandbox_csp(mime) else None
        handler._send(200, data, content_type=mime, cache_control="no-store", extra_headers=extra_headers)
    else:
        handler._json(200, {
            "ok": True,
            "bead_id": bead_id,
            "project_id": ctx["project_id"],
            "attachments": attachments,
        })
    return True


# ---------------------------------------------------------------------------
# POST /api/beads/<id>/attachments
# ---------------------------------------------------------------------------


def handle_post_beads_attachments(handler, path: str, parts: list, payload, *, srv=None) -> bool:
    """Attach an inline, base64 or workspace-pointer payload to one bead.

    ``payload`` is the already-parsed JSON body (``server.py`` reads it with the
    raised attachment limit). Auth: the standard beads fence *without* ``mutate``
    — Pups may attach (their mockups, reports and screenshots are the point of
    the story) while demo mode is refused like every other project write.
    """
    if not _is_attachments_shape(parts) or len(parts) != 4:
        return False
    bead_id = urllib.parse.unquote(str(parts[2]))
    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object", "code": "invalid_body"})
        return True
    ctx = handler._resolve_beads_context(
        payload.get("project_id"),
        untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
    )
    if ctx is None:
        return True
    caller = ctx.get("caller") or {}
    if caller.get("kind") == "agent" and str(caller.get("tier") or "").strip().lower() == "den_lead":
        handler._json(403, {
            "ok": False,
            "error": "Den Lead is read-only for project Bead mutations; route through the Project Lead Alpha",
            "code": "den_lead_read_only",
        })
        return True
    if getattr(srv, "DEMO_MODE", False):
        handler._json(403, {
            "ok": False,
            "error": "Bead attachments cannot be written in demo mode",
            "code": "demo_mode",
        })
        return True
    content_bytes = None
    raw_b64 = payload.get("content_base64")
    if raw_b64 is not None:
        try:
            content_bytes = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError, TypeError):
            handler._json(400, {
                "ok": False,
                "error": "content_base64 is not valid base64",
                "code": "invalid_attachment",
            })
            return True
    try:
        record, created = _ba.add_attachment(
            ctx["project_id"],
            bead_id,
            title=payload.get("title"),
            kind=payload.get("kind") or _ba.DEFAULT_KIND,
            stage=payload.get("stage") or _ba.DEFAULT_STAGE,
            summary=payload.get("summary") or "",
            mime_type=payload.get("mime_type"),
            content=payload.get("content"),
            content_bytes=content_bytes,
            file_path=payload.get("file_path"),
            allowed_roots=ctx["allowed_roots"],
            author=_author_from_caller(ctx.get("caller"), srv=srv),
            source=payload.get("source"),
            dedupe=payload.get("dedupe", False),
            snapshot_from_file=payload.get("snapshot_from_file", False),
            base_dir=ctx.get("project_cwd"),
        )
    except Exception as exc:
        _send_store_error(handler, exc)
        return True
    if created:
        handler._json(201, {"ok": True, "attachment": record, "created": True})
    else:
        handler._json(200, {"ok": True, "attachment": record, "created": False, "deduped": True})
    return True


# ---------------------------------------------------------------------------
# DELETE /api/beads/<id>/attachments/<att_id>
# ---------------------------------------------------------------------------


def handle_delete_beads_attachments(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Remove one attachment entry and its snapshot blob (Human / Alpha fence).

    Runs the standard beads mutation fence (``mutate=True``): Pup -> 403
    ``pup_forbidden``, Den Lead -> 403 ``den_lead_read_only`` (the project
    convention: Den Lead is read-only for every beads mutation), cross-project
    agent -> 403, demo mode -> 403. A ``pointer`` attachment only loses its
    manifest entry — ``delete_attachment`` never touches the workspace file.
    """
    if not _is_attachments_shape(parts) or len(parts) != 5:
        return False
    bead_id = urllib.parse.unquote(str(parts[2]))
    att_id = urllib.parse.unquote(str(parts[4]))
    ctx = handler._resolve_beads_context(
        _q1(query, "project_id"),
        mutate=True,
        untrusted_cwd=_q1(query, "project_cwd") or _q1(query, "cwd"),
    )
    if ctx is None:
        return True
    try:
        removed = _ba.delete_attachment(ctx["project_id"], bead_id, att_id)
    except Exception as exc:
        _send_store_error(handler, exc)
        return True
    if not removed:
        handler._json(404, {
            "ok": False,
            "error": f"no attachment {att_id} on bead {bead_id}",
            "code": "attachment_not_found",
        })
        return True
    handler._json(200, {"ok": True, "deleted": True})
    return True


# ---------------------------------------------------------------------------
# Enrichment helpers (called from server.py inside non-fatal try/except)
# ---------------------------------------------------------------------------


def enrich_bead_attachments_and_story(bead_dict, project_id, *, allowed_roots=None, projects_dir=None):
    """Populate one bead's ``wolfeden`` block with attachments and the story.

    Sets ``bead_dict["wolfeden"]["attachments"]``, ``["attachment_count"]`` and
    ``["story"]`` in place (creating the ``wolfeden`` block when the bead came
    through a path that did not enrich it), with the story built by
    :func:`beads_attachments.build_progression_story` from the bead itself, the
    sidecar attachments, the wolfeden link/PR pills and the bead's comments.
    ``bead["comments"]`` is merged by the story builder itself, so the comments
    argument is intentionally not re-passed (that would duplicate every note).
    ``allowed_roots`` is reserved for future content-URL embedding: listing is
    fence-checked at the route layer, and content reads re-validate the fence.
    Any store failure degrades to an empty list; this never raises.
    """
    if not isinstance(bead_dict, dict):
        return bead_dict
    pid = str(project_id or "").strip()
    if not pid:
        return bead_dict
    bead_id = str(bead_dict.get("id") or "").strip()
    if not bead_id:
        return bead_dict
    wolfeden = bead_dict.get("wolfeden")
    if not isinstance(wolfeden, dict):
        wolfeden = {}
        bead_dict["wolfeden"] = wolfeden
    try:
        attachments = _ba.list_attachments(pid, bead_id, projects_dir=projects_dir)
    except Exception:
        attachments = []
    try:
        link = wolfeden.get("link")
        pr = wolfeden.get("pr")
        story = _ba.build_progression_story(
            bead_dict,
            attachments=attachments,
            link_record=link if isinstance(link, dict) else None,
            pr_pill=pr if isinstance(pr, dict) else None,
            comments=None,
        )
    except Exception:
        story = []
    wolfeden["attachments"] = attachments
    wolfeden["attachment_count"] = len(attachments)
    wolfeden["story"] = story
    return bead_dict


def attach_counts_to_beads(beads_list, project_id, *, projects_dir=None):
    """Stamp ``wolfeden.attachment_count`` on every bead dict, O(1) per bead.

    One manifest read covers the whole list (Bead cards and the Preview Deck
    render the count even when it is zero). Creates the ``wolfeden`` block when
    a preview bead does not have one. Any store failure leaves the list
    untouched; this never raises.
    """
    if not isinstance(beads_list, list) or not beads_list:
        return beads_list
    pid = str(project_id or "").strip()
    if not pid:
        return beads_list
    bead_ids = []
    for bead in beads_list:
        if not isinstance(bead, dict):
            continue
        bid = str(bead.get("id") or "").strip()
        if bid and bid not in bead_ids:
            bead_ids.append(bid)
    if not bead_ids:
        return beads_list
    try:
        counts = _ba.attachment_counts(pid, bead_ids, projects_dir=projects_dir)
    except Exception:
        return beads_list
    for bead in beads_list:
        if not isinstance(bead, dict):
            continue
        bid = str(bead.get("id") or "").strip()
        if not bid:
            continue
        wolfeden = bead.get("wolfeden")
        if not isinstance(wolfeden, dict):
            wolfeden = {}
            bead["wolfeden"] = wolfeden
        try:
            wolfeden["attachment_count"] = int(counts.get(bid, 0))
        except (TypeError, ValueError):
            wolfeden["attachment_count"] = 0
    return beads_list