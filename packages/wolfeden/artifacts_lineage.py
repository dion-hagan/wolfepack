"""Durable shift-lineage artifacts & unified saved/favorites API (wp-06a.33 Slice B).

Stdlib-only extracted module providing:
1. Full ``rotated_from`` / ``prior_session_ids`` shift-lineage artifact hydration
   (no artificial 5-shift cap; cycle-guarded with a high safety cap of 100 shifts).
2. Strict caller project fencing verified across *every* shift in the lineage
   (``403 cross_project_denied`` on unauthorized access).
3. Workspace/project-fenced artifact extraction reusing ``visual_inbox`` for
   HTML/SVG cards, images, PDFs, and Markdown previews, plus fenced card/code
   blocks and strict per-session fence enforcement for local/``file:///`` links.
4. Thin HTTP route handlers for:
   - ``GET /api/sessions/<id>/artifacts?include_prior=1``
   - ``GET /api/artifacts/saved``
   - ``POST /api/artifacts/saved``
   - ``DELETE /api/artifacts/saved/<artifact_key>``

Shares ``visual_inbox.py``'s lock, atomic writer, and ``visual-inbox-state.json``
store (so Right-Sidebar Artifacts and Inbox share one durable ``saved_artifacts``
ledger under ``tests._isolation`` sandboxes).
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import urllib.parse
from typing import Any

import visual_inbox as _visual_inbox

MAX_LINEAGE_SHIFTS = 100
MAX_CODE_CONTENT_BYTES = 64 * 1024
MIN_CODE_SNIPPET_CHARS = 16
MAX_SAVED_BODY_BYTES = 512 * 1024

extract_repo_rel_path = _visual_inbox.extract_repo_rel_path
resolve_saved_artifact_path = _visual_inbox.resolve_saved_artifact_path

_CARD_FENCE_LANGS: frozenset[str] = frozenset({
    "action-card",
    "decision-card",
    "dispatch-card",
    "bead-card",
})
_NON_CODE_FENCE_LANGS: frozenset[str] = frozenset({
    "",
    "html",
    "htm",
    "svg",
    "text",
    "txt",
    "plain",
    "plaintext",
})
_CANONICAL_PREFIXES = ("harness:", "claude:", "antigravity:")
_CODE_TITLE_RE = re.compile(r"^[ \t]*(?:#|//|/\*|--|<!--)[ \t]*(.{3,100})", re.MULTILINE)
_FILE_ARTIFACT_KINDS: frozenset[str] = frozenset({"image", "pdf", "markdown"})


def _parse_bool_flag(raw: Any, *, default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _normalize_session_ref(raw_ref: Any) -> str:
    """Normalize a ``rotated_from`` / ``prior_session_ids`` ref into a canonical ID candidate."""
    if not isinstance(raw_ref, str):
        return ""
    ref = raw_ref.strip()
    if not ref or "\x00" in ref or ".." in ref or "/" in ref or "\\" in ref:
        return ""
    if ref.startswith(_CANONICAL_PREFIXES):
        return ref
    if ref.startswith("local_"):
        run_id = ref[len("local_"):].strip()
        return f"harness:{run_id}" if run_id else ""
    return f"harness:{ref}"


def _read_harness_meta_raw(run_id: str, srv: Any) -> dict[str, Any] | None:
    if not run_id or ".." in run_id or "/" in run_id or "\\" in run_id:
        return None
    try:
        meta_path, _events_path = srv._find_harness_files(run_id)
        if not meta_path or not meta_path.is_file():
            return None
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


def _load_session_meta_only(canonical_id: str, srv: Any) -> dict[str, Any] | None:
    """Load session metadata without reading full transcripts, supporting archived shifts."""
    try:
        source, key = srv._decode_session_id(canonical_id)
    except (ValueError, TypeError):
        return None

    if source == "harness":
        raw = _read_harness_meta_raw(key, srv)
        if raw is not None:
            meta = dict(raw)
            meta["id"] = canonical_id
            meta.setdefault("source", "harness")
            meta.setdefault("run_id", str(raw.get("run_id") or key))
            return meta
        # Fall back to _session_items if mocked in tests without files on disk.
        try:
            meta, _items, _total = srv._session_items(source, key, 0)
            if isinstance(meta, dict):
                out = dict(meta)
                out.setdefault("id", canonical_id)
                return out
        except Exception:
            return None
        return None

    try:
        meta_light = srv._load_session_meta_light(source, key)
        if isinstance(meta_light, dict):
            out = dict(meta_light)
            out.setdefault("id", canonical_id)
            return out
    except LookupError:
        return None
    except Exception:
        pass

    try:
        meta, _items, _total = srv._session_items(source, key, 0)
        if isinstance(meta, dict):
            out = dict(meta)
            out.setdefault("id", canonical_id)
            return out
    except Exception:
        return None
    return None


def _load_session_items_safe(canonical_id: str, srv: Any) -> list[dict[str, Any]]:
    """Load normalized transcript items for a session (including archived harness shifts)."""
    try:
        source, key = srv._decode_session_id(canonical_id)
    except (ValueError, TypeError):
        return []

    try:
        _meta, items, _total = srv._session_items(source, key, 0)
        return list(items or []) if isinstance(items, (list, tuple)) else []
    except Exception:
        pass

    if source == "harness":
        try:
            _meta_path, events_path = srv._find_harness_files(key)
            if events_path and events_path.is_file():
                st = events_path.stat()
                return _visual_inbox._load_harness_items_bounded(events_path, st.st_size, srv)
        except Exception:
            return []
    return []


def _load_thread_projects(srv: Any) -> dict[str, str]:
    try:
        state = srv._projects.load_projects_state() or {}
        tp = state.get("thread_projects")
        if isinstance(tp, dict):
            return {str(k): str(v).strip() for k, v in tp.items() if k and v}
    except Exception:
        pass
    return {}


def _resolve_session_project_id_strict(
    canonical_id: str,
    meta: dict[str, Any] | None,
    thread_projects: dict[str, str],
    srv: Any,
) -> str:
    """Resolve the authoritative project_id for a single shift (without guessing)."""
    mapped = str(thread_projects.get(canonical_id) or "").strip()
    if mapped:
        return mapped
    if isinstance(meta, dict):
        for alias in (meta.get("alias_ids") or ()):
            if isinstance(alias, str):
                alias_pid = str(thread_projects.get(alias.strip()) or "").strip()
                if alias_pid:
                    return alias_pid
        meta_pid = str(meta.get("project_id") or "").strip()
        if meta_pid:
            return meta_pid
    # Fall back to server resolver (handles disk meta / parent inheritance).
    try:
        probe = dict(meta) if isinstance(meta, dict) else {"id": canonical_id}
        probe.setdefault("id", canonical_id)
        resolved = str(srv._resolve_session_project_id(probe, thread_projects=thread_projects) or "").strip()
        if resolved:
            return resolved
    except Exception:
        pass
    return ""


def _build_session_allowed_roots(session_cwd: str, project_id: str, srv: Any) -> list[str]:
    """Build the workspace/project fence roots for a single session."""
    roots: list[str] = []

    def _add(raw_dir: Any) -> None:
        text = str(raw_dir or "").strip()
        if not text:
            return
        try:
            real = os.path.realpath(os.path.expanduser(text))
        except OSError:
            return
        if real and real not in roots:
            roots.append(real)

    pid = str(project_id or "").strip()
    if pid:
        try:
            proj = srv._projects.get_project(pid)
        except Exception:
            proj = None
        if isinstance(proj, dict):
            _add(proj.get("root_cwd"))
            _add(proj.get("cwd"))
            for extra in (proj.get("extra_dirs") or ()):
                if isinstance(extra, str):
                    _add(extra)
                elif isinstance(extra, dict):
                    _add(extra.get("path") or extra.get("cwd"))

    _add(session_cwd)
    return roots


def _is_within_roots(real_target: str, roots: list[str], srv: Any) -> bool:
    if not roots:
        return False
    try:
        return bool(srv._is_path_within_roots(real_target, roots))
    except Exception:
        norm_target = os.path.normcase(os.path.normpath(real_target))
        for root in roots:
            norm_root = os.path.normcase(os.path.normpath(root))
            try:
                if os.path.commonpath([norm_target, norm_root]) == norm_root:
                    return True
            except ValueError:
                continue
        return False


def _validate_saved_path(raw_path: str, project_id: str, session_cwd: str, srv: Any) -> tuple[bool, str]:
    """Validate optional ``path`` on ``POST /api/artifacts/saved``.

    Returns ``(ok, error_message)``. Rejects NUL bytes, traversal, sensitive
    files, and out-of-fence absolute or ``file:///`` paths.
    """
    text = str(raw_path or "").strip()
    if not text:
        return True, ""
    if "\x00" in text or "%00" in text.lower():
        return False, "invalid path"
    if len(text) > _visual_inbox.MAX_SAVED_PATH_LEN:
        return False, "path too long"
    if _visual_inbox._has_dotdot_segment(text):
        return False, "path traversal is not allowed"
    if "%" in text and _visual_inbox._has_dotdot_segment(urllib.parse.unquote(text)):
        return False, "path traversal is not allowed"
    if srv._is_sensitive_local_file(text):
        return False, "access to sensitive or secret files is forbidden"

    low = text.lower()
    is_abs_or_uri = (
        low.startswith("file://")
        or text.startswith(("/", "\\"))
        or bool(_visual_inbox._WIN_DRIVE_RE.match(text))
    )
    if is_abs_or_uri:
        try:
            parsed = srv._parse_local_file_path(text)
        except (ValueError, PermissionError, OSError):
            return False, "invalid path"
        if srv._is_sensitive_local_file(parsed):
            return False, "access to sensitive or secret files is forbidden"
        try:
            real_target = os.path.realpath(parsed)
        except OSError:
            return False, "invalid path"
        if srv._is_sensitive_local_file(real_target):
            return False, "access to sensitive or secret files is forbidden"
        fence_roots = _build_session_allowed_roots(session_cwd, project_id, srv)
        if not fence_roots:
            fence_roots = list(srv._local_file_allowed_roots() or [])
        if not _is_within_roots(real_target, fence_roots, srv):
            return False, "path is outside project fence"
    return True, ""


def _walk_shift_lineage(
    root_canonical_id: str,
    root_meta: dict[str, Any],
    srv: Any,
    *,
    include_prior: bool = True,
    max_shifts: int = MAX_LINEAGE_SHIFTS,
) -> tuple[list[dict[str, Any]], bool]:
    """Walk the full ``rotated_from`` / ``prior_session_ids`` chain with cycle detection.

    Returns ``(shifts_oldest_first, truncated)``.
    """
    if not include_prior:
        entry = dict(root_meta)
        entry["id"] = root_canonical_id
        raw_num = entry.get("shift_number")
        if isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num >= 1:
            entry["_resolved_shift_number"] = raw_num
        else:
            entry["_resolved_shift_number"] = 1
        return [entry], False

    visited: set[str] = set()
    queue: list[tuple[str, dict[str, Any] | None]] = [(root_canonical_id, root_meta)]
    collected: list[dict[str, Any]] = []
    truncated = False

    while queue:
        cid, preloaded_meta = queue.pop(0)
        if not cid or cid in visited:
            continue
        if len(collected) >= max_shifts:
            truncated = True
            break
        visited.add(cid)

        meta = preloaded_meta if isinstance(preloaded_meta, dict) else _load_session_meta_only(cid, srv)
        if meta is None:
            continue
        meta_copy = dict(meta)
        meta_copy["id"] = cid
        collected.append(meta_copy)

        refs: list[str] = []
        raw_rot = meta_copy.get("rotated_from")
        rot_ref = _normalize_session_ref(raw_rot)
        if rot_ref and rot_ref not in visited:
            refs.append(rot_ref)

        for raw_prior in (meta_copy.get("prior_session_ids") or ()):
            prior_ref = _normalize_session_ref(raw_prior)
            if prior_ref and prior_ref not in visited and prior_ref not in refs:
                refs.append(prior_ref)

        for ref in refs:
            if ref not in visited:
                queue.append((ref, None))

    # Order oldest-first (BFS visits newest/root first, so reversing puts shift 1 first
    # when linear; then sort stably by explicit shift_number if all shifts supply one).
    ordered = list(reversed(collected))
    all_have_shift_num = all(
        isinstance(m.get("shift_number"), int) and not isinstance(m.get("shift_number"), bool) and int(m["shift_number"]) >= 1
        for m in ordered
    )
    if all_have_shift_num and len(ordered) > 1:
        # Preserve tie-break order while honoring explicit shift numbers.
        ordered.sort(key=lambda m: int(m["shift_number"]))
    for idx, meta_entry in enumerate(ordered, start=1):
        raw_num = meta_entry.get("shift_number")
        if isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num >= 1:
            meta_entry["_resolved_shift_number"] = raw_num
        else:
            meta_entry["_resolved_shift_number"] = idx
    return ordered, truncated


def _extract_cards_and_code_from_items(
    items: list[dict[str, Any]],
    session_id: str,
    fallback_ts: str,
) -> list[dict[str, Any]]:
    """Extract fenced WolfeDen cards and meaningful code blocks from normalized items."""
    by_id: dict[str, dict[str, Any]] = {}

    for item in items:
        if not isinstance(item, dict) or item.get("kind") != "assistant":
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text:
            continue
        ts = _visual_inbox._iso_utc(item.get("timestamp") or fallback_ts)
        for match in _visual_inbox._FENCE_BLOCK_RE.finditer(text):
            fence_lang = (match.group("lang") or "").strip().lower()
            body = (match.group("body") or "").strip()
            if not body:
                continue

            if fence_lang in _CARD_FENCE_LANGS:
                kind = "card"
                content = _visual_inbox._truncate_utf8_bytes(body, MAX_CODE_CONTENT_BYTES)
                title = _extract_card_title(body, fence_lang)
                summary = _visual_inbox._truncate_text(
                    " ".join(body.split()), _visual_inbox.MAX_SUMMARY_LEN
                )
            elif fence_lang not in _NON_CODE_FENCE_LANGS:
                if len(body) < MIN_CODE_SNIPPET_CHARS:
                    continue
                kind = "code"
                content = _visual_inbox._truncate_utf8_bytes(body, MAX_CODE_CONTENT_BYTES)
                title = _extract_code_title(body, fence_lang)
                first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
                summary = _visual_inbox._truncate_text(first_line, _visual_inbox.MAX_SUMMARY_LEN)
            else:
                continue

            dedup_key = hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]
            oid = _visual_inbox._make_output_id(session_id, kind, dedup_key)
            prev = by_id.get(oid)
            if prev is None or ts > prev["created_at"]:
                by_id[oid] = {
                    "id": oid,
                    "artifact_key": oid,
                    "kind": kind,
                    "type": kind,
                    "lang": fence_lang,
                    "title": title,
                    "summary": summary,
                    "created_at": ts,
                    "preview_url": "",
                    "html_content": "",
                    "markdown_content": "",
                    "content": content,
                    "file_path": "",
                    "file_name": "",
                }

    return list(by_id.values())


def _extract_card_title(body: str, fence_lang: str) -> str:
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            for key in ("title", "question", "headline", "label", "bead_id"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    return _visual_inbox._truncate_text(val.strip(), _visual_inbox.MAX_TITLE_LEN)
    except (ValueError, TypeError):
        pass
    first = next((ln.strip() for ln in body.splitlines() if ln.strip()), fence_lang)
    return _visual_inbox._truncate_text(first or fence_lang, _visual_inbox.MAX_TITLE_LEN)


def _extract_code_title(body: str, fence_lang: str) -> str:
    m = _CODE_TITLE_RE.search(body[:300])
    if m:
        label = m.group(1).strip().rstrip("*/").strip()
        if label:
            return _visual_inbox._truncate_text(label, _visual_inbox.MAX_TITLE_LEN)
    return _visual_inbox._truncate_text(f"{fence_lang} snippet", _visual_inbox.MAX_TITLE_LEN)


def _extract_shift_artifacts(
    meta: dict[str, Any],
    project_id: str,
    shift_number: int,
    saved_map: dict[str, dict[str, Any]],
    srv: Any,
) -> list[dict[str, Any]]:
    """Extract all workspace-fenced artifacts for a single shift."""
    sid = str(meta.get("id") or "").strip()
    session_cwd = str(meta.get("cwd") or "").strip()
    fallback_ts = _visual_inbox._iso_utc(meta.get("updated_at") or meta.get("started_at"))
    items = _load_session_items_safe(sid, srv)
    if not items:
        return []

    fence_roots = _build_session_allowed_roots(session_cwd, project_id, srv)
    vi_items = _visual_inbox._extract_deliverables_from_items(items, sid, session_cwd, fallback_ts, srv)
    extra_items = _extract_cards_and_code_from_items(items, sid, fallback_ts)

    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for raw in vi_items:
        kind = str(raw.get("kind") or "")
        fp = str(raw.get("file_path") or "").strip()
        # Defense-in-depth: re-check every file artifact against THIS session's
        # workspace/project fence (not just global allowed roots).
        if kind in _FILE_ARTIFACT_KINDS:
            if not fp or not fence_roots:
                continue
            if srv._is_sensitive_local_file(fp):
                continue
            if _visual_inbox._has_dotdot_segment(fp):
                continue
            try:
                real_fp = os.path.realpath(fp)
            except OSError:
                continue
            if srv._is_sensitive_local_file(real_fp):
                continue
            if not _is_within_roots(real_fp, fence_roots, srv):
                continue

        art_key = str(raw.get("id") or "").strip()
        if not art_key or art_key in seen_keys:
            continue
        seen_keys.add(art_key)
        lang = str(raw.get("lang") or kind).strip().lower()
        art_type = "svg" if (kind == "html" and lang == "svg") else kind
        entry = dict(raw)
        entry.update({
            "artifact_key": art_key,
            "type": art_type,
            "session_id": sid,
            "project_id": project_id,
            "shift_number": shift_number,
            "saved": art_key in saved_map,
        })
        out.append(entry)

    for raw in extra_items:
        art_key = str(raw.get("artifact_key") or raw.get("id") or "").strip()
        if not art_key or art_key in seen_keys:
            continue
        seen_keys.add(art_key)
        entry = dict(raw)
        entry.update({
            "session_id": sid,
            "project_id": project_id,
            "shift_number": shift_number,
            "saved": art_key in saved_map,
        })
        out.append(entry)

    return out


def _require_authenticated_caller(handler: Any) -> dict[str, Any] | None:
    caller = handler._require_valid_caller()
    if caller is None:
        return None
    if caller.get("kind") == "unauthenticated":
        handler._json(401, {
            "ok": False,
            "code": "human_auth_required",
            "error": "Human session token or authenticated agent Bearer token required",
        })
        return None
    return caller


def _is_project_scoped_agent(caller: dict[str, Any]) -> bool:
    if caller.get("kind") == "human":
        return False
    return str(caller.get("tier") or "").strip().lower() != "den_lead"


def _handle_get_session_artifacts(
    handler: Any,
    encoded_id: str,
    query: dict[str, list[str]],
    srv: Any,
) -> None:
    caller = _require_authenticated_caller(handler)
    if caller is None:
        return

    try:
        source, key = srv._decode_session_id(encoded_id)
    except ValueError:
        handler._json(400, {"ok": False, "error": "invalid session id", "code": "invalid_session_id"})
        return
    if source == "claude":
        canonical_id = urllib.parse.unquote(encoded_id)
    else:
        canonical_id = f"{source}:{key}"

    include_prior = _parse_bool_flag((query.get("include_prior") or [None])[0], default=True)
    is_demo = bool(getattr(srv, "DEMO_MODE", False))

    if is_demo:
        saved_map = _visual_inbox.load_saved_artifacts_map(demo_mode=True)
        handler._json(200, {
            "ok": True,
            "session_id": canonical_id,
            "include_prior": include_prior,
            "lineage_count": 1,
            "lineage": [{"session_id": canonical_id, "shift_number": 1, "title": "Demo Session", "project_id": ""}],
            "artifacts": [],
            "saved_keys": sorted(saved_map.keys()),
            "truncated": False,
        })
        return

    root_meta = _load_session_meta_only(canonical_id, srv)
    if root_meta is None:
        handler._json(404, {"ok": False, "error": "session not found", "code": "session_not_found"})
        return

    thread_projects = _load_thread_projects(srv)
    shifts, truncated = _walk_shift_lineage(canonical_id, root_meta, srv, include_prior=include_prior)

    # Strict project fencing on EVERY shift in the lineage before extracting any artifact.
    scoped = _is_project_scoped_agent(caller)
    caller_pid = str(caller.get("project_id") or "").strip()
    if scoped and not caller_pid:
        handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
        return

    shift_pids: dict[str, str] = {}
    for s_meta in shifts:
        sid = str(s_meta.get("id") or "")
        pid = _resolve_session_project_id_strict(sid, s_meta, thread_projects, srv)
        shift_pids[sid] = pid
        if scoped and pid != caller_pid:
            handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
            return

    saved_map = _visual_inbox.load_saved_artifacts_map(demo_mode=False)
    artifacts: list[dict[str, Any]] = []
    lineage_summary: list[dict[str, Any]] = []

    for s_meta in shifts:
        sid = str(s_meta.get("id") or "")
        shift_num = int(s_meta.get("_resolved_shift_number") or 1)
        pid = shift_pids.get(sid, "")
        lineage_summary.append({
            "session_id": sid,
            "shift_number": shift_num,
            "title": str(s_meta.get("display_title") or s_meta.get("label") or s_meta.get("title") or sid),
            "project_id": pid,
            "rotated_from": s_meta.get("rotated_from") or None,
            "started_at": s_meta.get("started_at") or None,
            "updated_at": s_meta.get("updated_at") or None,
        })
        artifacts.extend(_extract_shift_artifacts(s_meta, pid, shift_num, saved_map, srv))

    artifacts.sort(key=lambda a: a.get("artifact_key", ""))
    artifacts.sort(key=lambda a: (int(a.get("shift_number") or 1), str(a.get("created_at") or "")), reverse=True)

    # saved_keys scoped to caller project when project-scoped agent
    if scoped:
        saved_keys = sorted(
            k for k, v in saved_map.items()
            if str(v.get("project_id") or "").strip() == caller_pid
        )
    else:
        saved_keys = sorted(saved_map.keys())

    handler._json(200, {
        "ok": True,
        "session_id": canonical_id,
        "include_prior": include_prior,
        "lineage_count": len(shifts),
        "lineage": lineage_summary,
        "artifacts": artifacts,
        "saved_keys": saved_keys,
        "truncated": truncated,
    })


_MIME_BY_KIND: dict[str, str] = {
    "html": "text/html",
    "svg": "image/svg+xml",
    "markdown": "text/markdown",
    "doc": "text/markdown",
    "pdf": "application/pdf",
    "code": "text/plain",
    "card": "application/json",
}
_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".mdx": "text/markdown",
    ".html": "text/html",
    ".htm": "text/html",
}


def _infer_mime_type(kind: str, file_path: str = "", existing: str = "") -> str:
    if existing:
        return existing
    if file_path:
        ext = pathlib.Path(file_path).suffix.lower()
        if ext in _MIME_BY_EXT:
            return _MIME_BY_EXT[ext]
    return _MIME_BY_KIND.get(str(kind or "").strip().lower(), "")


def _rewrite_local_api_url(raw_url: str, resolved_path: str, kind: str) -> str:
    url = str(raw_url or "").strip()
    if not resolved_path:
        return url
    encoded = urllib.parse.quote(resolved_path, safe="")
    if url.lower().startswith("/api/local-image?"):
        return f"/api/local-image?path={encoded}"
    if url.lower().startswith("/api/local-pdf?"):
        return f"/api/local-pdf?path={encoded}"
    if url.lower().startswith("/api/local-file?"):
        return f"/api/local-file?path={encoded}"
    if not url:
        k = str(kind or "").strip().lower()
        if k == "image":
            return f"/api/local-image?path={encoded}"
        if k == "pdf":
            return f"/api/local-pdf?path={encoded}"
        if k in ("markdown", "doc"):
            return f"/api/local-file?path={encoded}"
    return url


def _saved_has_preview_snapshot(rec: dict[str, Any]) -> bool:
    for key in ("preview_html", "html_content", "markdown", "markdown_content", "content", "body", "image_url", "src"):
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _load_lineage_artifacts_for_rehydrate(
    session_id: str,
    project_id: str,
    srv: Any,
    shift_cache: dict[str, list[dict[str, Any]]],
    *,
    strict_project_fence: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    root_meta = _load_session_meta_only(session_id, srv)
    if root_meta is None:
        return [], None
    tp = _load_thread_projects(srv)
    if project_id:
        root_pid = _resolve_session_project_id_strict(session_id, root_meta, tp, srv)
        if (strict_project_fence and not root_pid) or (root_pid and root_pid != project_id):
            return [], None

    cache_key = f"{session_id}::strict:{project_id}" if strict_project_fence else session_id
    if cache_key in shift_cache:
        return shift_cache[cache_key], root_meta

    shifts, _truncated = _walk_shift_lineage(session_id, root_meta, srv, include_prior=True)
    extracted: list[dict[str, Any]] = []
    for s_meta in shifts:
        sid = str(s_meta.get("id") or "")
        if not sid:
            continue
        s_pid = _resolve_session_project_id_strict(sid, s_meta, tp, srv)
        if project_id and ((strict_project_fence and not s_pid) or (s_pid and s_pid != project_id)):
            continue
        s_cache_key = f"{sid}::strict:{project_id}" if strict_project_fence else sid
        if s_cache_key in shift_cache:
            extracted.extend(shift_cache[s_cache_key])
            continue
        shift_arts = _extract_shift_artifacts(
            s_meta,
            s_pid or project_id,
            int(s_meta.get("_resolved_shift_number") or 1),
            {},
            srv,
        )
        shift_cache[s_cache_key] = shift_arts
        extracted.extend(shift_arts)
    shift_cache[cache_key] = extracted
    return extracted, root_meta


def rehydrate_saved_artifact(
    rec: dict[str, Any],
    srv: Any,
    *,
    shift_cache: dict[str, list[dict[str, Any]]] | None = None,
    project_id_override: str = "",
    strict_project_fence: bool = False,
) -> dict[str, Any]:
    """Ensure a saved favorite has a durable preview snapshot and resolved path.

    - Serves persisted snapshot fields directly when already stored.
    - Re-hydrates legacy snapshot-less records directly from ``session_id`` and
      its shift lineage (even when older than the 40-session inbox window).
    - Resolves stale deleted worktree paths back to the project's main root
      using strict realpath + sensitive-file + single-project fencing.
    """
    out = dict(rec)
    art_key = str(out.get("artifact_key") or "").strip()
    session_id = str(out.get("session_id") or out.get("thread_id") or "").strip()
    project_id = str(project_id_override or out.get("project_id") or "").strip()
    cache = shift_cache if shift_cache is not None else {}

    session_meta: dict[str, Any] | None = None
    session_cwd = ""
    if not _saved_has_preview_snapshot(out) and session_id:
        candidates, session_meta = _load_lineage_artifacts_for_rehydrate(
            session_id,
            project_id,
            srv,
            cache,
            strict_project_fence=strict_project_fence,
        )
        if session_meta is not None:
            session_cwd = str(session_meta.get("cwd") or "").strip()
        raw_fp_hint = str(out.get("file_path") or out.get("path") or "").strip()
        matched: dict[str, Any] | None = None
        for cand in candidates:
            if art_key and str(cand.get("artifact_key") or cand.get("id") or "") == art_key:
                matched = cand
                break
        if matched is None and raw_fp_hint:
            hint_norm = os.path.normcase(raw_fp_hint.replace("\\", "/"))
            for cand in candidates:
                cfp = str(cand.get("file_path") or "").strip()
                if cfp and os.path.normcase(cfp.replace("\\", "/")) == hint_norm:
                    matched = cand
                    break
        if matched is not None:
            m_kind = str(matched.get("type") or matched.get("kind") or out.get("type") or "other").strip().lower()
            out["kind"] = m_kind
            if not out.get("title") or out.get("title") == art_key:
                out["title"] = str(matched.get("title") or out.get("title") or art_key)
            if not out.get("summary") and matched.get("summary"):
                out["summary"] = str(matched.get("summary"))
            if not out.get("source_ts") and matched.get("created_at"):
                out["source_ts"] = _visual_inbox._iso_utc(matched.get("created_at"))
            if not out.get("thread_id") and matched.get("session_id"):
                out["thread_id"] = str(matched.get("session_id"))
            if not out.get("file_path") and matched.get("file_path"):
                out["file_path"] = str(matched.get("file_path"))
            if not out.get("path") and matched.get("file_path"):
                out["path"] = str(matched.get("file_path"))
            html_c = str(matched.get("html_content") or "")
            md_c = str(matched.get("markdown_content") or "")
            raw_c = str(matched.get("content") or "")
            if html_c and not out.get("preview_html"):
                out["preview_html"] = _visual_inbox._truncate_utf8_bytes(html_c, _visual_inbox.MAX_SAVED_SNAPSHOT_BYTES)
            if md_c and not out.get("markdown"):
                out["markdown"] = _visual_inbox._truncate_utf8_bytes(md_c, _visual_inbox.MAX_SAVED_SNAPSHOT_BYTES)
            if raw_c and not out.get("content"):
                out["content"] = _visual_inbox._truncate_utf8_bytes(raw_c, _visual_inbox.MAX_SAVED_SNAPSHOT_BYTES)
            pu = _visual_inbox._sanitize_saved_url(matched.get("preview_url"))
            if pu:
                out["preview_url"] = pu
                if m_kind == "image" and not out.get("image_url"):
                    out["image_url"] = pu
                if m_kind == "image" and not out.get("src"):
                    out["src"] = pu
                if not out.get("url"):
                    out["url"] = pu
            out["rehydrated_from_session"] = True
    elif session_id:
        meta_cand = _load_session_meta_only(session_id, srv)
        if meta_cand is not None and strict_project_fence and project_id:
            tp = _load_thread_projects(srv)
            meta_pid = _resolve_session_project_id_strict(session_id, meta_cand, tp, srv)
            if not meta_pid or meta_pid != project_id:
                meta_cand = None
        if meta_cand is not None:
            session_meta = meta_cand
            session_cwd = str(session_meta.get("cwd") or "").strip()

    # Main-repo path fallback for cleaned-up worktree paths.
    raw_fp = str(out.get("file_path") or out.get("path") or "").strip()
    raw_rel = str(out.get("repo_rel_path") or "").strip()
    if raw_fp or raw_rel:
        resolved = resolve_saved_artifact_path(
            raw_fp,
            repo_rel_path=raw_rel,
            project_id=project_id,
            session_cwd=session_cwd,
            srv=srv,
        )
        out["resolved_file_path"] = resolved["resolved_file_path"]
        out["path_fallback_used"] = bool(resolved["path_fallback_used"])
        if resolved["repo_rel_path"]:
            out["repo_rel_path"] = resolved["repo_rel_path"]

        if resolved["resolved_file_path"] and resolved["path_fallback_used"]:
            eff_kind = str(out.get("kind") or out.get("type") or "").strip().lower()
            new_pu = _rewrite_local_api_url(out.get("preview_url") or "", resolved["resolved_file_path"], eff_kind)
            if new_pu:
                out["preview_url"] = new_pu
            for ufield in ("url", "image_url", "src"):
                cur_u = str(out.get(ufield) or "")
                if cur_u.lower().startswith(("/api/local-image?", "/api/local-pdf?", "/api/local-file?")):
                    out[ufield] = _rewrite_local_api_url(cur_u, resolved["resolved_file_path"], eff_kind)
            if eff_kind in ("markdown", "doc") and not out.get("markdown") and not out.get("content"):
                md_info = _visual_inbox._read_bounded_markdown(resolved["resolved_file_path"])
                if md_info is not None:
                    md_content, md_title, md_summary = md_info
                    out["markdown"] = _visual_inbox._truncate_utf8_bytes(md_content, _visual_inbox.MAX_SAVED_SNAPSHOT_BYTES)
                    if not out.get("summary") and md_summary:
                        out["summary"] = md_summary
                    if (not out.get("title") or out.get("title") == art_key) and md_title:
                        out["title"] = md_title
        elif resolved["resolved_file_path"] and not out.get("preview_url"):
            eff_kind = str(out.get("kind") or out.get("type") or "").strip().lower()
            if eff_kind in ("image", "pdf", "markdown", "doc"):
                out["preview_url"] = _rewrite_local_api_url("", resolved["resolved_file_path"], eff_kind)
        elif resolved["resolved_file_path"] and not out.get("markdown") and not out.get("content"):
            eff_kind = str(out.get("kind") or out.get("type") or "").strip().lower()
            if eff_kind in ("markdown", "doc"):
                md_info = _visual_inbox._read_bounded_markdown(resolved["resolved_file_path"])
                if md_info is not None:
                    out["markdown"] = _visual_inbox._truncate_utf8_bytes(md_info[0], _visual_inbox.MAX_SAVED_SNAPSHOT_BYTES)
    else:
        out["resolved_file_path"] = ""
        out["path_fallback_used"] = False

    eff_kind = str(out.get("kind") or out.get("type") or "other").strip().lower()
    if eff_kind in ("html", "svg") and out.get("preview_html") and not out.get("html_content"):
        out["html_content"] = out["preview_html"]
    if eff_kind in ("markdown", "doc") and out.get("markdown") and not out.get("markdown_content"):
        out["markdown_content"] = out["markdown"]
    if not out.get("mime_type"):
        inferred = _infer_mime_type(eff_kind, out.get("resolved_file_path") or raw_fp)
        if inferred:
            out["mime_type"] = inferred
    if session_meta is not None:
        meta_obj = out.get("meta") if isinstance(out.get("meta"), dict) else {}
        if not out.get("thread_title"):
            tt = str(session_meta.get("display_title") or session_meta.get("title") or session_meta.get("label") or meta_obj.get("thread_title") or "").strip()
            if tt:
                out["thread_title"] = tt
        if not out.get("agent_name"):
            an = str(session_meta.get("agent_name") or session_meta.get("display_name") or session_meta.get("alpha_name") or "").strip()
            if an:
                out["agent_name"] = an
    if project_id and not out.get("project_name"):
        try:
            proj = srv._projects.get_project(project_id)
            if isinstance(proj, dict):
                pname = str(proj.get("name") or proj.get("slug") or "").strip()
                if pname:
                    out["project_name"] = pname
        except Exception:
            pass
    return out


def _handle_get_saved_artifacts(handler: Any, query: dict[str, list[str]], srv: Any) -> None:
    caller = _require_authenticated_caller(handler)
    if caller is None:
        return
    req_pid = str((query.get("project_id") or [""])[0] or "").strip()
    scoped = _is_project_scoped_agent(caller)
    if scoped:
        caller_pid = str(caller.get("project_id") or "").strip()
        if not caller_pid or (req_pid and req_pid != caller_pid):
            handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
            return
        effective_pid = caller_pid
    else:
        effective_pid = req_pid

    is_demo = bool(getattr(srv, "DEMO_MODE", False))
    items = _visual_inbox.list_saved_artifacts(
        project_id=effective_pid,
        demo_mode=is_demo,
        srv=srv,
        rehydrate=not is_demo,
        strict_project_fence=scoped,
    )
    keys = [str(it.get("artifact_key") or "") for it in items if it.get("artifact_key")]
    handler._json(200, {
        "ok": True,
        "project_id": effective_pid,
        "saved": items,
        "artifacts": items,
        "saved_keys": keys,
        "count": len(items),
    })


def _handle_post_saved_artifact(handler: Any, srv: Any) -> None:
    if getattr(srv, "DEMO_MODE", False):
        handler._drain_unread_body()
        handler._json(403, {
            "ok": False,
            "code": "demo_mode",
            "error": "Saved artifacts cannot be modified in demo mode",
        })
        return
    caller = _require_authenticated_caller(handler)
    if caller is None:
        return
    try:
        body = handler._read_json_body(max_bytes=MAX_SAVED_BODY_BYTES)
    except (ValueError, UnicodeDecodeError):
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_json"})
        return
    if not isinstance(body, dict):
        handler._json(400, {"ok": False, "error": "JSON object body required", "code": "invalid_json"})
        return

    art_key = body.get("artifact_key")
    if not _visual_inbox.is_valid_artifact_key(art_key):
        handler._json(400, {"ok": False, "error": "invalid or missing artifact_key", "code": "invalid_artifact_key"})
        return

    req_pid = str(body.get("project_id") or "").strip()
    session_id = str(body.get("session_id") or "").strip()
    thread_id = str(body.get("thread_id") or "").strip()
    if session_id and thread_id and session_id != thread_id:
        handler._json(400, {
            "ok": False,
            "error": "session_id and thread_id mismatch",
            "code": "session_thread_mismatch",
        })
        return
    effective_session_id = session_id or thread_id
    session_cwd = ""
    session_pid = ""
    if effective_session_id:
        s_meta = _load_session_meta_only(effective_session_id, srv)
        if s_meta is not None:
            session_cwd = str(s_meta.get("cwd") or "").strip()
            tp = _load_thread_projects(srv)
            session_pid = _resolve_session_project_id_strict(effective_session_id, s_meta, tp, srv)

    scoped = _is_project_scoped_agent(caller)
    if scoped:
        caller_pid = str(caller.get("project_id") or "").strip()
        if not caller_pid:
            handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
            return
        if req_pid and req_pid != caller_pid:
            handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
            return
        if effective_session_id and (not session_pid or session_pid != caller_pid):
            handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
            return
        existing = _visual_inbox.get_saved_artifact(art_key, demo_mode=False)
        if existing is not None:
            ex_pid = str(existing.get("project_id") or "").strip()
            if ex_pid != caller_pid:
                handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
                return
        effective_pid = caller_pid
    else:
        effective_pid = req_pid or session_pid

    raw_path = str(body.get("path") or body.get("file_path") or "").strip()
    if raw_path:
        ok_path, path_err = _validate_saved_path(raw_path, effective_pid, session_cwd, srv)
        if not ok_path:
            status = 403 if ("forbidden" in path_err or "traversal" in path_err or "fence" in path_err) else 400
            handler._json(status, {"ok": False, "error": path_err, "code": "invalid_path"})
            return

    raw_rel_path = str(body.get("repo_rel_path") or "").strip()
    if raw_rel_path:
        if "\x00" in raw_rel_path or "%00" in raw_rel_path.lower() or _visual_inbox._has_dotdot_segment(raw_rel_path) or ("%" in raw_rel_path and _visual_inbox._has_dotdot_segment(urllib.parse.unquote(raw_rel_path))):
            handler._json(403, {"ok": False, "error": "path traversal is not allowed", "code": "invalid_path"})
            return
        if srv._is_sensitive_local_file(raw_rel_path):
            handler._json(403, {"ok": False, "error": "access to sensitive or secret files is forbidden", "code": "invalid_path"})
            return

    main_roots, _fence_roots = _visual_inbox._collect_project_roots(effective_pid, session_cwd, srv=srv)
    primary_root = str((main_roots[0] if main_roots else "") or "").strip()
    computed_rel = _visual_inbox._normalize_repo_rel_path(raw_rel_path) if raw_rel_path else ""
    if not computed_rel and raw_path:
        computed_rel = extract_repo_rel_path(
            raw_path,
            project_root=primary_root,
            session_cwd=session_cwd,
            strict_root=bool(primary_root),
        )

    record: dict[str, Any] = {
        "artifact_key": art_key,
        "title": str(body.get("title") or art_key),
        "type": str(body.get("type") or body.get("kind") or "other"),
        "kind": str(body.get("kind") or body.get("type") or "other"),
        "session_id": effective_session_id,
        "thread_id": effective_session_id,
        "project_id": effective_pid,
        "path": raw_path,
        "file_path": str(body.get("file_path") or raw_path or ""),
        "repo_rel_path": computed_rel,
        "project_root": primary_root,
        "meta": body.get("meta") if isinstance(body.get("meta"), dict) else {},
    }
    for snap_key in (
        "preview_html",
        "html_content",
        "markdown",
        "markdown_content",
        "content",
        "body",
        "mime_type",
        "image_url",
        "src",
        "url",
        "preview_url",
        "summary",
        "source_ts",
        "created_at",
        "snapshot_truncated",
    ):
        if snap_key in body and body[snap_key] is not None:
            record[snap_key] = body[snap_key]

    # When the save payload lacks preview content, attempt server-side re-hydration
    # from the source session/lineage right at save time so the snapshot persists durably.
    if not _saved_has_preview_snapshot(record) and (effective_session_id or raw_path):
        rehydrated = rehydrate_saved_artifact(
            record,
            srv,
            project_id_override=effective_pid,
            strict_project_fence=scoped,
        )
        for copy_key in (
            "title", "kind", "summary", "mime_type", "preview_html", "markdown",
            "content", "preview_url", "image_url", "src", "url", "file_path",
            "path", "repo_rel_path", "thread_id", "source_ts",
        ):
            if rehydrated.get(copy_key) and (not record.get(copy_key) or (copy_key == "title" and record.get("title") == art_key)):
                record[copy_key] = rehydrated[copy_key]

    try:
        saved_entry, created = _visual_inbox.save_artifact(record, demo_mode=False)
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "save_failed"})
        return

    resolved_entry = rehydrate_saved_artifact(
        saved_entry,
        srv,
        project_id_override=effective_pid,
        strict_project_fence=scoped,
    )
    all_saved = _visual_inbox.list_saved_artifacts(
        project_id=(caller.get("project_id") or "") if scoped else "",
        demo_mode=False,
    )
    handler._json(200, {
        "ok": True,
        "saved": True,
        "created": created,
        "artifact": resolved_entry,
        "saved_keys": [str(it.get("artifact_key") or "") for it in all_saved if it.get("artifact_key")],
    })


def _handle_delete_saved_artifact(handler: Any, raw_key: str, srv: Any) -> None:
    if getattr(srv, "DEMO_MODE", False):
        handler._json(403, {
            "ok": False,
            "code": "demo_mode",
            "error": "Saved artifacts cannot be modified in demo mode",
        })
        return
    caller = _require_authenticated_caller(handler)
    if caller is None:
        return
    art_key = urllib.parse.unquote(raw_key)
    if not _visual_inbox.is_valid_artifact_key(art_key):
        handler._json(400, {"ok": False, "error": "invalid artifact_key", "code": "invalid_artifact_key"})
        return

    existing = _visual_inbox.get_saved_artifact(art_key, demo_mode=False)
    if existing is None:
        handler._json(404, {"ok": False, "error": "saved artifact not found", "code": "not_found"})
        return

    scoped = _is_project_scoped_agent(caller)
    if scoped:
        caller_pid = str(caller.get("project_id") or "").strip()
        ex_pid = str(existing.get("project_id") or "").strip()
        if not caller_pid or ex_pid != caller_pid:
            handler._json(403, {"ok": False, "error": "cross_project_denied", "code": "cross_project_denied"})
            return

    removed = _visual_inbox.delete_saved_artifact(art_key, demo_mode=False)
    if removed is None:
        handler._json(404, {"ok": False, "error": "saved artifact not found", "code": "not_found"})
        return

    all_saved = _visual_inbox.list_saved_artifacts(
        project_id=(caller.get("project_id") or "") if scoped else "",
        demo_mode=False,
    )
    handler._json(200, {
        "ok": True,
        "deleted": True,
        "saved": False,
        "artifact_key": art_key,
        "saved_keys": [str(it.get("artifact_key") or "") for it in all_saved if it.get("artifact_key")],
    })


def handle_get_artifacts_lineage(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    srv: Any,
) -> bool:
    """Handle GET ``/api/artifacts/saved`` and ``/api/sessions/<id>/artifacts``."""
    if path == "/api/artifacts/saved" and len(parts) == 3:
        _handle_get_saved_artifacts(handler, query, srv)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "artifacts":
        _handle_get_session_artifacts(handler, parts[2], query, srv)
        return True
    return False


def handle_post_artifacts_lineage(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    srv: Any,
) -> bool:
    """Handle POST ``/api/artifacts/saved``."""
    _ = query
    if path == "/api/artifacts/saved" and len(parts) == 3:
        _handle_post_saved_artifact(handler, srv)
        return True
    return False


def handle_delete_artifacts_lineage(
    handler: Any,
    path: str,
    parts: list[str],
    query: dict[str, list[str]],
    srv: Any,
) -> bool:
    """Handle DELETE ``/api/artifacts/saved/<artifact_key>``."""
    _ = (path, query)
    if len(parts) == 4 and parts[:3] == ["api", "artifacts", "saved"]:
        _handle_delete_saved_artifact(handler, parts[3], srv)
        return True
    return False
