#!/usr/bin/env python3
"""Zero-token session operations for WolfeDen.

Split out of server.py so session status, PATCH/clear/search, project fencing,
Claude CLI auth preflight and the notify-when-idle waiter registry live in one
stdlib-only module. Every helper from the server is reached via the ``srv``
parameter (the server module object); this module never imports server.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import threading
import time
import urllib.parse

SESSION_OVERRIDES_MAX = 500
CLAUDE_AUTH_CACHE_TTL_S = 30.0
# How long a poll-registered waiter may fire without its target ever being seen busy:
# a cold/warm worker starting up must not be reported idle before its first turn.
IDLE_POLL_GRACE_SECONDS = 3.0

_CUSTOM_TITLE_MAX = 200


def _utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --- 1. session_overrides (per-session model/effort stored in wolfeden.json) -----------------

_ALLOWED_OVERRIDE_KEYS = ("model", "effort")


def clean_session_overrides(raw):
    """Sanitize ``wolfeden.json["session_overrides"]``: {session_id: {model?, effort?}}."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str) or not isinstance(raw_val, dict):
            continue
        sid = raw_key.strip()
        if not sid or len(sid) > 4096:
            continue
        entry = {}
        model = raw_val.get("model")
        if isinstance(model, str) and model.strip():
            entry["model"] = model.strip()
        effort = raw_val.get("effort")
        if isinstance(effort, str):
            entry["effort"] = effort.strip()
        if entry:
            out[sid] = entry
    if len(out) > SESSION_OVERRIDES_MAX:
        # Insertion order is oldest-first: keep only the newest entries.
        out = dict(list(out.items())[-SESSION_OVERRIDES_MAX:])
    return out


def get_session_override(canonical_id, *, cfg=None, srv=None):
    """Return the sanitized override dict ({model?, effort?}) for one session id."""
    cid = str(canonical_id or "").strip()
    if not cid:
        return {}
    if cfg is None:
        cfg = srv._read_wolfeden_config() if srv is not None else {}
    overrides = clean_session_overrides((cfg or {}).get("session_overrides"))
    entry = overrides.get(cid)
    if not isinstance(entry, dict):
        return {}
    return dict(entry)


def set_session_override(canonical_id, updates, *, srv):
    """Merge ``updates`` into session_overrides[canonical_id], pruning the oldest beyond 500.

    Acquires ``srv._WOLFEDEN_CONFIG_LOCK``, reads the config, merges the supplied
    ``model``/``effort`` keys and writes the map back via ``srv._write_wolfeden_config``.
    """
    cid = str(canonical_id or "").strip()
    if not cid:
        raise ValueError("canonical_id is required")
    if not isinstance(updates, dict):
        raise ValueError("updates must be a dict")
    with srv._WOLFEDEN_CONFIG_LOCK:
        cfg = srv._read_wolfeden_config()
        overrides = clean_session_overrides(cfg.get("session_overrides"))
        patch = clean_session_overrides({cid: updates}).get(cid) or {}
        entry = dict(overrides.get(cid) or {})
        if patch:
            entry.update(patch)
            overrides.pop(cid, None)  # re-insert so the touched entry counts as newest
            overrides[cid] = entry
        else:
            overrides.pop(cid, None)
        return srv._write_wolfeden_config({"session_overrides": overrides}) or {}


# --- 2. project fencing ---------------------------------------------------------------------


def check_session_access(caller, target_meta, *, action="read", srv):
    """Return (allowed, http_status, error_body) for ``caller`` acting on ``target_meta``."""
    caller = caller if isinstance(caller, dict) else {}
    if caller.get("kind") == "human":
        return True, 200, None
    if caller.get("kind") != "agent":
        return (
            False,
            403,
            {"error": "unauthorized caller", "code": "unauthorized"},
        )
    if action == "mutate" and not caller.get("authenticated"):
        return (
            False,
            401,
            {
                "error": "Mutating session operations require an authenticated Bearer token (Authorization: Bearer $WOLFEDEN_THREAD_TOKEN)",
                "code": "auth_token_required",
            },
        )
    tier = str(caller.get("tier") or "pup").strip().lower()
    caller_pid = str(caller.get("project_id") or "").strip()
    caller_tid = str(caller.get("thread_id") or "").strip()
    target_meta = target_meta if isinstance(target_meta, dict) else {}
    target_id = str(target_meta.get("id") or "").strip()
    target_pid = str(srv._resolve_session_project_id(target_meta) or "").strip()
    is_self = bool(caller_tid and target_id and caller_tid == target_id)
    if tier in ("beta", "pup"):
        if not (is_self and not caller_pid and not target_pid):
            if not caller_pid or target_pid != caller_pid:
                return (
                    False,
                    403,
                    {
                        "error": "cross_project_denied: cannot access a session in another project",
                        "code": "cross_project_denied",
                    },
                )
    elif tier == "alpha":
        # A project-scoped alpha may only touch its own project; an unassigned
        # alpha (project_id="") may only touch unassigned project-less sessions.
        if (caller_pid and target_pid != caller_pid) or (not caller_pid and target_pid):
            return (
                False,
                403,
                {
                    "error": "cross_project_denied: cannot access a session in another project",
                    "code": "cross_project_denied",
                },
            )
    if action == "mutate" and tier == "pup" and not is_self:
        return (
            False,
            403,
            {"error": "Pups cannot mutate sibling sessions", "code": "pup_mutation_denied"},
        )
    return True, 200, None


# --- 3. zero-token meta load ----------------------------------------------------------------


def load_session_meta_light(source, key, *, srv):
    """Bounded, zero-token load of one session's meta with UI overrides applied.

    Raises ``LookupError`` when the session does not exist.
    """
    source = str(source or "").strip()
    key = str(key or "").strip()
    canonical_id = "%s:%s" % (source, key)
    if source == "harness":
        meta_path, _events_path = srv._find_harness_files(key)
        if not meta_path.is_file():
            raise LookupError("run not found")
        try:
            raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise LookupError("run not found")
        if not isinstance(raw_meta, dict):
            raise LookupError("run not found")
        meta = srv._enrich_harness_entry(raw_meta, key)
        if not isinstance(meta, dict):
            raise LookupError("run not found")
    elif source == "claude":
        try:
            path = srv._resolve_claude_path(key)
        except ValueError as exc:
            raise LookupError("bad session id") from exc
        meta = srv._scan_claude_file(path)
        if meta is None:
            raise LookupError("session not found")
    elif source == "antigravity":
        canonical_match = "antigravity:%s" % key
        meta = None
        try:
            mirror_desktop = bool(
                getattr(srv, "_mirror_antigravity_desktop_enabled", lambda: False)()
            )
            entries = srv._agy_store.list_antigravity_sessions(include_desktop=mirror_desktop)
        except Exception:
            entries = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("id") == canonical_match or str(entry.get("session_id") or "").strip() == key:
                meta = dict(entry)
                break
        if meta is None:
            raise LookupError("session not found")
    else:
        raise LookupError("unknown session source")

    canonical_id = str(meta.get("id") or canonical_id).strip() or canonical_id
    meta["id"] = canonical_id
    cfg = srv._read_wolfeden_config() or {}
    override = get_session_override(canonical_id, cfg=cfg)
    if override.get("model"):
        meta["model"] = override["model"]
    if "effort" in override:
        meta["effort"] = override["effort"]

    existing_pr = meta.get("pr")
    if not (isinstance(existing_pr, dict) and existing_pr is not None):
        try:
            srv._attach_git_pr(meta)
        except Exception:
            meta.setdefault("pr", None)
            meta.setdefault("git_branch", None)

    titles = cfg.get("custom_titles")
    if isinstance(titles, dict) and canonical_id in titles:
        custom = titles.get(canonical_id)
        if isinstance(custom, str) and custom.strip():
            meta["display_title"] = custom

    _apply_status_preview(meta, canonical_id, cfg, srv=srv)

    # wp-4y0.47: read the FULL persisted archived_ids list. ``_clean_id_list``'s
    # default cap truncates long lists (BeatStash archived threads sat past
    # index 500 of 1415), so those sessions reported ``archived: false`` here.
    archived_ids = set(srv._clean_id_list(cfg.get("archived_ids"), limit=None))
    aliases = [str(a).strip() for a in (meta.get("alias_ids") or ()) if str(a).strip()]
    meta["archived"] = bool(
        meta.get("archived")
        or canonical_id in archived_ids
        or any(a in archived_ids for a in aliases)
    )
    try:
        meta["project_id"] = srv._resolve_session_project_id(meta) or None
    except Exception:
        meta["project_id"] = str(meta.get("project_id") or "").strip() or None
    try:
        meta["is_warm"] = bool(srv._WARM_POOL.is_warm(canonical_id))
    except Exception:
        meta["is_warm"] = False
    try:
        meta["pending_approval_count"] = len(srv._APPROVALS.list_for_session(canonical_id))
    except Exception:
        meta["pending_approval_count"] = 0
    return meta


def _apply_status_preview(meta, canonical_id, cfg, srv=None):
    """Resolve status preview precedence: explicit -> blocker -> snippet -> ''."""
    if srv is not None and hasattr(srv, "_clean_status_previews"):
        previews = srv._clean_status_previews(cfg.get("status_previews"))
    else:
        previews = srv_clean_previews(cfg.get("status_previews"))
    if srv is not None and hasattr(srv, "_resolve_preview_for_session"):
        explicit = srv._resolve_preview_for_session(meta, previews)
    else:
        explicit = srv_resolve_preview(meta, previews)
    blocker_summary = ""
    snippet = ""
    if isinstance(meta, dict):
        blocker_summary = str(meta.get("blocker_summary") or "").strip()
        snippet = str(meta.get("last_assistant_snippet") or "").strip()
    if explicit and isinstance(explicit, dict) and str(explicit.get("text") or "").strip():
        text = str(explicit.get("text") or "").strip()
        kind = str(explicit.get("kind") or "working").strip().lower() or "working"
        updated_at = explicit.get("updated_at")
    elif blocker_summary:
        text = blocker_summary
        kind = "blocked"
        updated_at = None
    elif snippet:
        text = snippet
        kind = "snippet"
        updated_at = None
    else:
        text = ""
        kind = ""
        updated_at = None
    meta["status_preview"] = text
    meta["status_preview_kind"] = kind
    meta["status_preview_updated_at"] = updated_at
    meta["last_assistant_snippet"] = snippet
    return meta


def srv_clean_previews(raw):
    """Clean status_previews through srv when available, else minimally ourselves."""
    return raw if isinstance(raw, dict) else {}


def srv_resolve_preview(meta, previews):
    """Resolve the best explicit preview entry for ``meta`` from ``previews``."""
    if not isinstance(meta, dict) or not isinstance(previews, dict) or not previews:
        return None
    candidates = []
    sid = str(meta.get("id") or "").strip()
    if sid:
        candidates.append(sid)
    for aid in (meta.get("alias_ids") or ()):
        aid = str(aid).strip()
        if aid and aid not in candidates:
            candidates.append(aid)
    sess_sid = str(meta.get("session_id") or "").strip()
    if sess_sid:
        c_key = "claude:%s" % sess_sid
        if c_key not in candidates:
            candidates.append(c_key)
    agy_cid = str(meta.get("agy_conversation_id") or "").strip()
    if agy_cid:
        agy_key = "antigravity:%s" % agy_cid
        if agy_key not in candidates:
            candidates.append(agy_key)
    for prior in (meta.get("prior_session_ids") or ()):
        prior = str(prior).strip()
        if not prior:
            continue
        for p_key in ("antigravity:%s" % prior, "claude:%s" % prior):
            if p_key not in candidates:
                candidates.append(p_key)
    best = None
    best_ts = ""
    for key in candidates:
        entry = previews.get(key)
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        ts = str(entry.get("updated_at") or "")
        if best is None or ts > best_ts:
            best = entry
            best_ts = ts
    return best


# --- 4. status snapshot ---------------------------------------------------------------------


def build_status_snapshot(meta):
    """Build the canonical zero-token status snapshot dict from a light meta."""
    meta = meta if isinstance(meta, dict) else {}
    snippet = str(meta.get("last_assistant_snippet") or "").strip()
    return {
        "ok": True,
        "id": str(meta.get("id") or ""),
        "display_title": str(meta.get("display_title") or ""),
        "role": str(meta.get("role") or ""),
        "status": str(meta.get("status") or ""),
        "model": str(meta.get("model") or ""),
        "effort": str(meta.get("effort") or ""),
        "project_id": meta.get("project_id") or None,
        "cwd": str(meta.get("cwd") or ""),
        "is_warm": bool(meta.get("is_warm")),
        "archived": bool(meta.get("archived")),
        "last_assistant_snippet": snippet,
        "status_preview": str(meta.get("status_preview") or ""),
        "status_preview_kind": str(meta.get("status_preview_kind") or ""),
        "pending_approval_count": int(meta.get("pending_approval_count") or 0),
        "pr": meta.get("pr"),
        "updated_at": meta.get("updated_at") or None,
    }


def get_session_status(encoded_id, *, caller, srv):
    """GET /api/sessions/<id>/status -> (status_code, snapshot_body)."""
    if srv.DEMO_MODE:
        match = _demo_session_match(srv, encoded_id)
        if match is None:
            return 404, {"error": "session not found"}
        allowed, status, body = check_session_access(caller, match, action="read", srv=srv)
        if not allowed:
            return status, body
        return 200, build_status_snapshot(match)
    try:
        source, key = srv._decode_session_id(encoded_id)
    except ValueError:
        return 400, {"error": "bad session id"}
    try:
        meta = load_session_meta_light(source, key, srv=srv)
    except LookupError:
        return 404, {"error": "session not found"}
    allowed, status, body = check_session_access(caller, meta, action="read", srv=srv)
    if not allowed:
        return status, body
    return 200, build_status_snapshot(meta)


def _demo_session_match(srv, encoded_id):
    """Return a snapshot-shaped meta for a DEMO_MODE session id, else None."""
    decoded = urllib.parse.unquote(str(encoded_id or ""))
    for entry in srv._demo_data.DEMO_SESSIONS:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("id") or "") == decoded:
            return dict(entry)
    return None


# --- 5. PATCH session -----------------------------------------------------------------------

_PATCH_ALLOWED_KEYS = ("title", "display_title", "custom_title", "model", "effort", "archived", "cwd")
_TITLE_KEYS = ("display_title", "custom_title", "title")


def _clean_patch_title(val):
    """Return (clean_title, is_delete, error_msg)."""
    if val is None:
        return "", True, None
    if not isinstance(val, str):
        return None, None, "title must be a string (or null to clear)"
    stripped = val.strip()
    if len(stripped) > _CUSTOM_TITLE_MAX:
        return None, None, "title must be at most %d characters" % _CUSTOM_TITLE_MAX
    if not stripped:
        return "", True, None
    return stripped, False, None


def _validate_rebind_cwd(raw_cwd, meta, *, caller, srv):
    """Validate one cwd rebind target against the project write fence.

    Returns ``(cwd, 200, None)`` on success, else ``(None, status, body)``.
    The fence check runs before the existence check so an out-of-fence path
    never leaks whether a directory exists.
    """
    if not isinstance(raw_cwd, str) or not raw_cwd.strip() or "\x00" in raw_cwd:
        return None, 400, {"error": "cwd must be a non-empty string", "code": "invalid_cwd"}
    cleaned = raw_cwd.strip()
    p = pathlib.Path(cleaned)
    if not p.is_absolute():
        return None, 400, {"error": "cwd must be an absolute directory path", "code": "invalid_cwd"}
    try:
        resolved = p.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None, 400, {"error": "cwd path could not be resolved", "code": "invalid_cwd"}
    target_pid = str(srv._resolve_session_project_id(meta) or "").strip()
    caller_pid = (
        str((caller or {}).get("project_id") or "").strip()
        if (caller or {}).get("kind") == "agent"
        else ""
    )
    proj_id = target_pid or caller_pid
    if proj_id:
        proj = srv._projects.get_project(proj_id)
        if proj is None:
            caller_tier = str((caller or {}).get("tier") or "").strip().lower()
            if (caller or {}).get("kind") == "agent" and caller_tier in ("beta", "pup", "alpha"):
                return None, 403, {"error": "cwd is outside project write fence", "code": "outside_project_fence"}
        else:
            fence = srv._permissions.evaluate_project_path_fence(proj, str(resolved), is_write=True)
            if not fence.get("allowed") or fence.get("exempt"):
                return None, 403, {"error": "cwd is outside project write fence", "code": "outside_project_fence"}
    try:
        is_dir = resolved.is_dir()
    except OSError:
        is_dir = False
    if not is_dir:
        return None, 400, {"error": "cwd directory does not exist", "code": "invalid_cwd"}
    return str(resolved), 200, None


def patch_session(encoded_id, payload, *, caller, srv):
    """PATCH /api/sessions/<id> -> (status_code, body)."""
    if srv.DEMO_MODE:
        return 403, {"error": "Sessions cannot be modified in demo mode"}
    if not isinstance(payload, dict) or not payload:
        return 400, {"error": "body must be a non-empty JSON object"}
    unknown = [k for k in payload.keys() if k not in _PATCH_ALLOWED_KEYS]
    if unknown:
        return 400, {"error": "unknown fields: %s" % ", ".join(sorted(unknown))}
    try:
        source, key = srv._decode_session_id(encoded_id)
    except ValueError:
        return 400, {"error": "bad session id"}
    try:
        meta = load_session_meta_light(source, key, srv=srv)
    except LookupError:
        return 404, {"error": "session not found"}
    canonical_id = str(meta.get("id") or ("%s:%s" % (source, key))) or "%s:%s" % (source, key)
    allowed, status, body = check_session_access(caller, meta, action="mutate", srv=srv)
    if not allowed:
        return status, body

    # --- validate everything before any write ---------------------------------
    title_val = None
    title_key_present = any(k in payload for k in _TITLE_KEYS)
    if title_key_present:
        for tk in _TITLE_KEYS:
            if tk in payload:
                title_val = payload.get(tk)
                break
        clean_title, is_delete, title_err = _clean_patch_title(title_val)
        if title_err:
            return 400, {"error": title_err}

    model = payload.get("model")
    effort = payload.get("effort")
    archived = payload.get("archived")

    if model is not None:
        if source == "antigravity":
            return 409, {"error": "model cannot be changed on an antigravity session", "code": "immutable_field"}
        if not isinstance(model, str) or not model.strip():
            return 400, {"error": "model must be a non-empty string"}
        model = model.strip()
        if source == "claude":
            if not srv._valid_claude_model(model):
                return 400, {"error": "unsupported claude model: %s" % model}
        else:
            if not srv._is_valid_run_model(model):
                return 400, {"error": "unsupported model: %s" % model}

    if effort is not None:
        if source == "antigravity":
            return 409, {"error": "effort cannot be changed on an antigravity session", "code": "immutable_field"}
        if not isinstance(effort, str) or effort not in srv.ALLOWED_EFFORTS:
            return 400, {"error": "effort must be one of: %s" % ", ".join(srv.ALLOWED_EFFORTS)}

    if archived is not None and not isinstance(archived, bool):
        return 400, {"error": "archived must be a boolean"}

    validated_cwd = None
    if "cwd" in payload:
        if source != "harness":
            return 409, {"error": "cwd cannot be changed on a %s session" % source, "code": "immutable_field"}
        is_warm = bool(meta.get("is_warm"))
        if not is_warm:
            try:
                is_warm = bool(srv._WARM_POOL.is_warm(canonical_id))
            except Exception:
                is_warm = False
        if (
            str(meta.get("status") or "").strip().lower() == "running"
            or is_warm
            or srv._is_session_busy(canonical_id, meta)
        ):
            return (
                409,
                {
                    "error": "Cannot update cwd while session is running or warm; wait until idle or use /clear",
                    "code": "session_busy",
                },
            )
        validated_cwd, cwd_status, cwd_err = _validate_rebind_cwd(
            payload.get("cwd"), meta, caller=caller, srv=srv
        )
        if cwd_err is not None:
            return cwd_status, cwd_err

    # --- apply mutations ------------------------------------------------------
    updated_fields = []
    if title_key_present:
        if is_delete:
            with srv._WOLFEDEN_CONFIG_LOCK:
                cfg = srv._read_wolfeden_config()
                titles = srv._clean_custom_titles(cfg.get("custom_titles"))
                titles.pop(canonical_id, None)
                srv._write_wolfeden_config({"custom_titles": titles})
        else:
            saved = srv._set_thread_title(canonical_id, clean_title)
            if saved is None:
                return 500, {"error": "could not save custom title"}
        updated_fields.append("title")

    override_updates = {}
    if model is not None:
        updated_fields.append("model")
    if effort is not None:
        updated_fields.append("effort")
    if validated_cwd is not None:
        updated_fields.append("cwd")

    if source == "harness" and (model is not None or effort is not None or validated_cwd is not None):
        meta_path, _events_path = srv._find_harness_files(key)
        updates = {}
        if model is not None:
            updates["model"] = model
        if effort is not None:
            updates["effort"] = effort
        if validated_cwd is not None:
            updates["cwd"] = validated_cwd
        updates["updated_at"] = _utc_now_iso()
        try:
            srv._update_harness_meta_atomic(meta_path, updates, run_id=key)
        except (OSError, ValueError):
            return 500, {"error": "could not update harness meta"}
    elif source == "claude" and (model is not None or effort is not None):
        if model is not None:
            override_updates["model"] = model
        if effort is not None:
            override_updates["effort"] = effort
        try:
            set_session_override(canonical_id, override_updates, srv=srv)
        except (OSError, ValueError):
            return 500, {"error": "could not save session override"}

    if archived is not None:
        try:
            srv._set_thread_archived(canonical_id, archived, alias_ids=meta.get("alias_ids"))
        except (ValueError, OSError):
            return 500, {"error": "could not update archived state"}
        updated_fields.append("archived")

    if (model is not None or effort is not None) and not srv._WARM_POOL.is_busy(canonical_id):
        try:
            srv._WARM_POOL.stop(canonical_id)
        except Exception:
            pass

    try:
        fresh = load_session_meta_light(source, key, srv=srv)
        snap = build_status_snapshot(fresh)
    except LookupError:
        snap = build_status_snapshot(meta)
    return (
        200,
        {
            "ok": True,
            "id": canonical_id,
            "updated": updated_fields,
            "display_title": snap.get("display_title") or "",
            "model": snap.get("model") or "",
            "effort": snap.get("effort") or "",
            "cwd": snap.get("cwd") or "",
            "archived": bool(snap.get("archived")),
            "status": snap,
        },
    )


# --- 6. clear session -----------------------------------------------------------------------

_CLEAR_MODES = ("", "auto", "rotate", "in_place")
_MAX_CLEAR_NOTE_CHARS = 2000


def _read_harness_meta_json(meta_path):
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def clear_session(encoded_id, payload, *, caller, srv):
    """POST /api/sessions/<id>/clear -> (status_code, body)."""
    if srv.DEMO_MODE:
        return 403, {"error": "Sessions cannot be modified in demo mode"}
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return 400, {"error": "body must be a JSON object"}
    note = payload.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > _MAX_CLEAR_NOTE_CHARS):
        return 400, {"error": "note must be a string of at most 2000 characters"}
    mode = payload.get("mode", "")
    if mode is None:
        mode = ""
    if not isinstance(mode, str) or mode not in _CLEAR_MODES:
        return 400, {"error": "mode must be one of: '', 'auto', 'rotate', 'in_place'"}
    clean_display_title = None
    if "display_title" in payload and payload.get("display_title") is not None:
        val = payload.get("display_title")
        if not isinstance(val, str) or not val.strip() or len(val.strip()) > _CUSTOM_TITLE_MAX:
            return 400, {"error": "display_title must be a non-empty string of at most %d characters" % _CUSTOM_TITLE_MAX}
        clean_display_title = val.strip()
    clean_label = None
    if "label" in payload and payload.get("label") is not None:
        val = payload.get("label")
        if not isinstance(val, str) or not val.strip() or len(val.strip()) > _CUSTOM_TITLE_MAX:
            return 400, {"error": "label must be a non-empty string of at most %d characters" % _CUSTOM_TITLE_MAX}
        clean_label = val.strip()
    try:
        source, key = srv._decode_session_id(encoded_id)
    except ValueError:
        return 400, {"error": "bad session id"}
    try:
        meta = load_session_meta_light(source, key, srv=srv)
    except LookupError:
        return 404, {"error": "session not found"}
    canonical_id = str(meta.get("id") or ("%s:%s" % (source, key)))
    allowed, status, body = check_session_access(caller, meta, action="mutate", srv=srv)
    if not allowed:
        return status, body
    if source == "antigravity":
        return 409, {"error": "antigravity sessions cannot be cleared", "code": "unsupported_source"}
    if srv._is_session_busy(canonical_id, meta):
        return (
            409,
            {
                "error": "Session is currently running; wait for the turn to finish before clearing",
                "code": "session_busy",
            },
        )

    validated_cwd = None
    if "cwd" in payload and payload.get("cwd") is not None:
        if source == "claude":
            return 409, {"error": "cwd cannot be changed on a native claude session", "code": "immutable_field"}
        validated_cwd, cwd_status, cwd_err = _validate_rebind_cwd(
            payload.get("cwd"), meta, caller=caller, srv=srv
        )
        if cwd_err is not None:
            return cwd_status, cwd_err

    if source == "harness":
        return _clear_harness_session(
            source,
            key,
            meta,
            canonical_id,
            note,
            mode,
            srv,
            validated_cwd=validated_cwd,
            clean_display_title=clean_display_title,
            clean_label=clean_label,
        )
    return _clear_claude_session(source, key, meta, canonical_id, note, mode, srv)


def _clear_harness_session(
    source,
    key,
    meta,
    canonical_id,
    note,
    mode,
    srv,
    validated_cwd=None,
    clean_display_title=None,
    clean_label=None,
):
    """Clear a harness session: Fresh Shift rotation when eligible, else in-place reset."""
    meta_path, events_path = srv._find_harness_files(key)
    rotatable = False
    try:
        rotatable = bool(srv._thread_rotation.is_rotatable_role(meta))
    except Exception:
        rotatable = False
    if mode != "in_place" and rotatable:
        rot_kwargs = {"reason": "manual_clear", "reason_text": "Cleared via session clear", "note": note or ""}
        if validated_cwd is not None:
            rot_kwargs["new_cwd"] = validated_cwd
        if clean_display_title is not None:
            rot_kwargs["display_title"] = clean_display_title
        if clean_label is not None:
            rot_kwargs["label"] = clean_label
        try:
            res = srv._rotate_harness_thread(key, **rot_kwargs)
        except Exception as exc:
            return 409, {"error": "Cannot rotate session: %s" % exc, "skipped": None}
        if isinstance(res, dict) and res.get("ok"):
            return 200, {"ok": True, "mode": "rotate", **res}
        if isinstance(res, dict) and res.get("skipped") == "running":
            return 409, {"error": "Session is currently running", "code": "session_busy"}
        skipped = res.get("skipped") if isinstance(res, dict) else None
        if mode == "rotate":
            return (
                409,
                {"error": "Cannot rotate session: %s" % (skipped or "not eligible"), "skipped": skipped},
            )
        # mode == "auto": fall through to in-place reset.

    # In-place reset.
    with srv._meta_lock_for(key):
        cur = _read_harness_meta_json(meta_path)
        if not cur:
            return 404, {"error": "session not found"}
        prev_sid = str(cur.get("session_id") or "").strip()
        prev_agy = str(cur.get("agy_conversation_id") or "").strip()
        prev_codex = str(cur.get("codex_thread_id") or "").strip()
        prior = [str(x).strip() for x in (cur.get("prior_session_ids") or []) if str(x).strip()]
        for old in (prev_sid, prev_agy, prev_codex):
            if old and old not in prior:
                prior.append(old)
        now = _utc_now_iso()
        # wp-4y0.48 PR2b B2: keep a trusted, conversation-free operational
        # handoff in the existing pending-summary slot so the next real user
        # turn rebuilds durable continuity from this seat's trusted identity
        # instead of rediscovering the cleared seat as a cold stranger. The
        # builder is pure (no probes) -- safe under the meta lock -- and any
        # failure falls back to the legacy None (plain reset).
        try:
            clear_brief = srv._thread_rotation.build_clear_handoff_brief()
        except Exception:
            clear_brief = None
        updates = {
            "prior_session_ids": prior,
            "session_id": None,
            "agy_conversation_id": None,
            "codex_thread_id": None,
            "pending_compaction_summary": clear_brief,
            "updated_at": now,
        }
        if validated_cwd is not None:
            updates["cwd"] = validated_cwd
        if clean_label is not None:
            updates["label"] = clean_label
        if clean_display_title is not None:
            updates["display_title"] = clean_display_title
            updates["is_renamed"] = True
        try:
            srv._update_harness_meta_atomic(meta_path, updates, run_id=key)
        except (OSError, ValueError):
            return 500, {"error": "could not reset harness meta"}
        if clean_display_title is not None:
            srv._set_thread_title(canonical_id, clean_display_title)
        # wp-89m: an in-place Den Lead /clear must not fall back to the derived
        # Alpha name ("Wolfe") either. The server-side identity wins.
        try:
            seat_ids = {canonical_id, "harness:%s" % key, str(meta.get("id") or "").strip()}
            seat_ids.discard("")
            if srv._den_lead_identity.is_den_lead_seat(srv, seat_ids):
                carried = srv._den_lead_identity.resolve_den_lead_successor_title(
                    srv, canonical_id, meta=cur, override=clean_display_title
                )
                seat_title = str(carried.get("title") or "").strip()
                if seat_title:
                    seat_updates = {"display_title": seat_title, "auto_title": seat_title}
                    if bool(carried.get("renamed")):
                        seat_updates["is_renamed"] = True
                    srv._update_harness_meta_atomic(meta_path, seat_updates, run_id=key)
                    srv._set_thread_title(canonical_id, seat_title)
        except (OSError, ValueError, LookupError):
            pass
        event = {
            "type": "harness_clear",
            "timestamp": now,
            "note": note,
            "prev_session_id": prev_sid or None,
        }
        try:
            with events_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass
    try:
        if not srv._WARM_POOL.is_busy(canonical_id):
            srv._WARM_POOL.stop(canonical_id)
    except Exception:
        pass
    # wp-4y0.42 phase 2: a clear resets the session — retire this run's
    # lingering tree (even mid-turn) and clear its stale flags/approvals.
    try:
        import agy_lifecycle as _agy_lifecycle
        _agy_lifecycle.retire_prior_run_tree(
            key, context="clear", srv=srv, meta_path=meta_path, events_path=events_path
        )
    except Exception:
        pass
    return (
        200,
        {
            "ok": True,
            "mode": "in_place_reset",
            "id": canonical_id,
            "run_id": key,
            "cleared": True,
            "cwd": validated_cwd or str(cur.get("cwd") or ""),
        },
    )


def _clear_claude_session(source, key, meta, canonical_id, note, mode, srv):
    """Clear a native Claude session by sending /clear to its warm worker or a fresh CLI proc."""
    cwd = str(meta.get("cwd") or "").strip()
    session_id = str(meta.get("session_id") or key).strip()
    if not cwd or not pathlib.Path(cwd).is_dir() or not srv._ID_RE.match(session_id):
        return (
            409,
            {"error": "claude session cannot be cleared: missing cwd or invalid session_id", "code": "clear_unavailable"},
        )
    canonical_id = str(meta.get("id") or canonical_id).strip() or canonical_id
    meta["id"] = canonical_id
    try:
        cfg = srv._read_wolfeden_config() or {}
    except OSError:
        cfg = {}
    warm_on = bool(cfg.get("warm_sessions_enabled", srv.DEFAULT_WARM_SESSIONS_ENABLED))
    already_warm = False
    try:
        already_warm = bool(srv._WARM_POOL.is_warm(canonical_id))
    except Exception:
        already_warm = False
    if not already_warm:
        auth_res = check_claude_cli_auth(srv=srv)
        if not auth_res.get("ok"):
            return (
                401,
                {
                    "error": auth_res.get("error") or "Claude CLI is not authenticated",
                    "code": auth_res.get("code") or "auth_required",
                    "action": auth_res.get("action") or "Run `claude auth login`",
                },
            )
    used_warm = False
    if warm_on:
        try:
            srv._WARM_POOL.send_message(
                canonical_id,
                "claude",
                session_id,
                cwd,
                "/clear",
                model=str(meta.get("model") or ""),
                effort=str(meta.get("effort") or ""),
                sender="user",
            )
            used_warm = True
        except RuntimeError:
            return 409, {"error": "Session is currently running", "code": "session_busy"}
        except OSError:
            used_warm = False
    if not used_warm:
        task_file = srv._write_temp_text("/clear")
        try:
            proc = srv._spawn_claude_reply(
                session_id,
                cwd,
                task_file,
                model=str(meta.get("model") or ""),
                effort=str(meta.get("effort") or ""),
                thread_id=canonical_id,
            )
            if proc is not None and getattr(proc, "pid", None):
                srv._ACTIVE_CLAUDE_PROCS[canonical_id] = proc.pid
        except (OSError, ValueError):
            try:
                os.unlink(task_file)
            except OSError:
                pass
            return 500, {"error": "could not launch claude for /clear"}
    return 202, {"ok": True, "id": canonical_id, "mode": "native_slash_clear", "warm": used_warm}


# --- 7. session search ----------------------------------------------------------------------

_SEARCH_RESULT_MAX = 100


def _search_parse_params(query_params):
    """Parse ?q&provider&role&project_id&limit from a dict-like or parse_qs query object."""
    def _get(name, alt=None):
        val = None
        if isinstance(query_params, dict):
            val = query_params.get(name)
            if val is None and alt:
                val = query_params.get(alt)
        else:
            try:
                val = query_params.get(name)
            except AttributeError:
                val = None
            if val is None and alt:
                try:
                    val = query_params.get(alt)
                except AttributeError:
                    val = None
        if isinstance(val, (list, tuple)):
            return val[0] if val else ""
        return val

    q = str(_get("q") or "").strip()
    provider = str(_get("provider") or "").strip().lower()
    role = str(_get("role") or "").strip().lower()
    req_pid = str(_get("project_id", "pid") or "").strip()
    try:
        limit = int(_get("limit") or 25)
    except (TypeError, ValueError):
        limit = 25
    limit = max(1, min(_SEARCH_RESULT_MAX, limit))
    return q, provider, role, req_pid, limit


def _scope_project(caller, req_pid):
    """Return (scoped_pid, error_tuple)."""
    caller = caller if isinstance(caller, dict) else {}
    tier = str(caller.get("tier") or "").strip().lower()
    caller_pid = str(caller.get("project_id") or "").strip()
    kind = str(caller.get("kind") or "").strip().lower()
    if kind == "human":
        return req_pid or "", None
    if kind != "agent":
        return "", (403, {"error": "unauthorized caller", "code": "unauthorized"})
    if tier in ("beta", "pup"):
        if req_pid and req_pid != caller_pid:
            return "", (
                403,
                {
                    "error": "cross_project_denied: cannot search another project's sessions",
                    "code": "cross_project_denied",
                },
            )
        return caller_pid, None
    if tier == "alpha":
        # A project-scoped alpha searches only its own project; an unassigned
        # alpha (project_id="") may not search any project's sessions.
        if caller_pid:
            if req_pid and req_pid != caller_pid:
                return "", (
                    403,
                    {
                        "error": "cross_project_denied: cannot search another project's sessions",
                        "code": "cross_project_denied",
                    },
                )
            return caller_pid, None
        if req_pid:
            return "", (
                403,
                {
                    "error": "cross_project_denied: cannot search another project's sessions",
                    "code": "cross_project_denied",
                },
            )
        return "", None
    return req_pid or "", None


def _load_items_for_recall(srv, sess):
    """Load (meta, items) for one session for the recall index; returns (None, None) on failure."""
    sid = str(sess.get("id") or "")
    try:
        source, key = srv._decode_session_id(sid)
    except ValueError:
        return None, None
    try:
        meta, items, _total = srv._session_items(source, key, 0)
        return meta, items
    except (LookupError, OSError, ValueError):
        return None, None


def search_sessions(query_params, *, caller, srv):
    """GET /api/sessions/search -> (status_code, body). Full-text plus metadata fallback."""
    q, provider, role, req_pid, limit = _search_parse_params(query_params)
    scoped_pid, err = _scope_project(caller, req_pid)
    if err is not None:
        return err

    if not q:
        return (
            200,
            {
                "ok": True,
                "query": "",
                "project_id": scoped_pid or None,
                "results": [],
                "total": 0,
                "fts": True,
            },
        )

    if srv.DEMO_MODE:
        visible = [dict(s) for s in srv._demo_data.DEMO_SESSIONS if isinstance(s, dict)]
    else:
        try:
            visible = list(srv._list_sessions())
        except Exception:
            visible = []

    allowed_by_id = {}
    for sess in visible:
        if not isinstance(sess, dict):
            continue
        sess = dict(sess)
        sid = str(sess.get("id") or "").strip()
        if not sid:
            continue
        allowed, _status, _body = check_session_access(caller, sess, action="read", srv=srv)
        if not allowed:
            continue
        if scoped_pid:
            try:
                sess_pid = str(srv._resolve_session_project_id(sess) or "").strip()
            except Exception:
                sess_pid = ""
            if sess_pid != scoped_pid:
                continue
        allowed_by_id[sid] = sess

    fts_flag = False
    hits = []
    if not srv.DEMO_MODE and allowed_by_id:
        try:
            idx = srv._get_recall_index()
            try:
                idx.reindex_all(
                    lambda: list(allowed_by_id.values())[:200],
                    lambda sess: _load_items_for_recall(srv, sess),
                    force=False,
                    max_sessions=200,
                )
            except Exception:
                pass
            res = idx.search(q, provider=provider, role=role, limit=min(100, limit * 4))
            if isinstance(res, dict):
                raw_hits = res.get("results") or res.get("hits") or []
            elif isinstance(res, (list, tuple)):
                raw_hits = res
            else:
                raw_hits = []
            fts_flag = True
            for hit in raw_hits:
                if not isinstance(hit, dict):
                    continue
                hit_sid = str(hit.get("session_id") or "").strip()
                if hit_sid not in allowed_by_id:
                    continue
                sess = allowed_by_id[hit_sid]
                enriched = dict(hit)
                try:
                    enriched["project_id"] = srv._resolve_session_project_id(sess) or None
                except Exception:
                    enriched["project_id"] = str(sess.get("project_id") or "") or None
                enriched["display_title"] = str(sess.get("display_title") or "")
                enriched.setdefault("match_source", "fts")
                hits.append(enriched)
        except Exception:
            hits = []
            fts_flag = False

    # Metadata fallback for anything FTS missed.
    seen = {str(h.get("session_id") or "") for h in hits}
    ql = q.lower()
    for sid, sess in allowed_by_id.items():
        if sid in seen or len(hits) >= _SEARCH_RESULT_MAX:
            continue
        if provider and provider not in (
            str(sess.get("provider_id") or "").strip().lower(),
            str(sess.get("source") or "").strip().lower(),
        ):
            continue
        if role and str(sess.get("role") or "").strip().lower() != role:
            continue
        haystacks = (
            str(sess.get("display_title") or ""),
            str(sess.get("status_preview") or ""),
            str(sess.get("last_assistant_snippet") or ""),
        )
        if not any(ql in h.lower() for h in haystacks):
            continue
        try:
            proj = srv._resolve_session_project_id(sess) or None
        except Exception:
            proj = str(sess.get("project_id") or "") or None
        snippet = str(sess.get("last_assistant_snippet") or "").strip()
        hits.append(
            {
                "session_id": sid,
                "score": 0.0,
                "title": str(sess.get("display_title") or ""),
                "display_title": str(sess.get("display_title") or ""),
                "snippet": _clip(snippet, 240),
                "project_id": proj,
                "updated_at": sess.get("updated_at"),
                "source": str(sess.get("source") or ""),
                "model": str(sess.get("model") or ""),
                "match_source": "metadata",
            }
        )
        seen.add(sid)

    return (
        200,
        {
            "ok": True,
            "query": q,
            "project_id": scoped_pid or None,
            "results": hits[:limit],
            "total": len(hits),
            "fts": bool(fts_flag),
        },
    )


# --- 8. Claude CLI auth preflight -----------------------------------------------------------

_CLAUDE_AUTH_CACHE_LOCK = threading.Lock()
_CLAUDE_AUTH_CACHE = {"ts": 0.0, "res": None}
_CLAUDE_AUTH_REFRESHING = False

_AUTH_FALLBACK_OK_KEYWORDS = ("logged in", "authenticated")
_AUTH_FALLBACK_FAIL_KEYWORDS = (
    "not logged in",
    "logged out",
    "unauthorized",
    "invalid api key",
    "authentication required",
    "authentication_error",
    "oauth token has expired",
    "login required",
    "please log in",
    "no credentials",
    "re-authenticate",
)


def reset_claude_auth_cache():
    """Clear the cached `claude auth status` result."""
    with _CLAUDE_AUTH_CACHE_LOCK:
        _CLAUDE_AUTH_CACHE["ts"] = 0.0
        _CLAUDE_AUTH_CACHE["res"] = None


def is_auth_error_text(text):
    """True when ``text`` looks like a Claude CLI auth/credit failure."""
    if not text:
        return False
    low = str(text).lower()
    for kw in _AUTH_FALLBACK_FAIL_KEYWORDS:
        if kw in low:
            return True
    if "credit balance" in low or ("insufficient" in low and "credit" in low):
        return True
    return False


def _kick_claude_auth_refresh(srv):
    """Start at most one background `claude auth status` probe (coalesced)."""
    global _CLAUDE_AUTH_REFRESHING
    with _CLAUDE_AUTH_CACHE_LOCK:
        if _CLAUDE_AUTH_REFRESHING:
            return
        _CLAUDE_AUTH_REFRESHING = True

    def _refresh():
        global _CLAUDE_AUTH_REFRESHING
        try:
            try:
                check_claude_cli_auth(force=True, srv=srv)
            except Exception:
                pass
        finally:
            with _CLAUDE_AUTH_CACHE_LOCK:
                _CLAUDE_AUTH_REFRESHING = False

    threading.Thread(target=_refresh, name="claude-auth-refresh", daemon=True).start()


def check_claude_cli_auth(*, force=False, allow_stale=False, srv=None):
    """Preflight the Claude CLI's auth state via `claude auth status` (cached 30s).

    ``allow_stale=True`` (reply preflight) never blocks on the subprocess: an
    expired cache entry is served immediately while one coalesced background
    refresh runs, and a cold cache returns an optimistic deferred verdict.
    """
    if allow_stale and not force:
        with _CLAUDE_AUTH_CACHE_LOCK:
            cached = _CLAUDE_AUTH_CACHE["res"]
            fresh = cached is not None and (time.time() - _CLAUDE_AUTH_CACHE["ts"]) < CLAUDE_AUTH_CACHE_TTL_S
        if cached is not None:
            if not fresh:
                _kick_claude_auth_refresh(srv)
            return dict(cached)
        _kick_claude_auth_refresh(srv)
        return {"ok": True, "authenticated": None, "detail": "auth_check_deferred"}
    if not force:
        with _CLAUDE_AUTH_CACHE_LOCK:
            cached = _CLAUDE_AUTH_CACHE["res"]
            if cached is not None and (time.time() - _CLAUDE_AUTH_CACHE["ts"]) < CLAUDE_AUTH_CACHE_TTL_S:
                return dict(cached)
    exe = None
    if srv is not None and hasattr(srv, "_find_claude_exe"):
        try:
            exe = srv._find_claude_exe()
        except Exception:
            exe = None
    if not exe:
        exe = _fallback_find_claude()
    result = {"ok": False, "authenticated": False, "code": "auth_required"}
    if not exe:
        result["error"] = "claude CLI not found"
        result["action"] = "Install Claude Code (`npm install -g @anthropic-ai/claude-code`) then run `claude auth login`"
        return dict(result)
    cmd = [exe, "auth", "status"]
    creationflags = 0x08000000 if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=5.0,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        return {"ok": True, "authenticated": None, "detail": "auth_check_timeout"}
    except FileNotFoundError:
        result["error"] = "Claude CLI ('claude') not found on PATH. Install Claude Code and run `claude auth login`."
        result["action"] = "Run `claude auth login`"
        return dict(result)
    except (OSError, ValueError) as exc:
        result["error"] = "could not run claude auth status: %s" % exc
        result["action"] = "Run `claude auth login`"
        return dict(result)

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = stdout + "\n" + stderr
    parsed = None
    if stdout:
        try:
            candidate = json.loads(stdout)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None
    if parsed is None:
        start = stdout.find("{")
        end = stdout.rfind("}")
        if start != -1 and end > start:
            try:
                candidate = json.loads(stdout[start : end + 1])
                if isinstance(candidate, dict):
                    parsed = candidate
            except ValueError:
                parsed = None

    if isinstance(parsed, dict) and "loggedIn" in parsed:
        if bool(parsed.get("loggedIn")):
            result = {
                "ok": True,
                "authenticated": True,
                "email": str(parsed.get("email") or "") or None,
                "method": str(parsed.get("authMethod") or parsed.get("method") or "") or None,
            }
            _store_auth_cache(result)
            return result
        result["error"] = "Claude CLI is logged out. Run `claude auth login` in a terminal before resuming Claude sessions."
        result["action"] = "Run `claude auth login`"
        # Do NOT cache a logged-out result: the human may run `claude auth login`
        # at any moment and the very next preflight must re-probe immediately.
        return result

    # Fallback: keyword matching when JSON parsing failed (older CLI versions).
    low = combined.lower()
    if is_auth_error_text(combined):
        result["error"] = "Claude CLI is logged out or credentials expired. Run `claude auth login` in a terminal before resuming Claude sessions."
        result["action"] = "Run `claude auth login`"
        return dict(result)
    if "unknown command" in low or "unrecognized" in low or "invalid option" in low:
        # The CLI lacks `auth status`; unverified, not unauthenticated: let the turn proceed.
        return {"ok": True, "authenticated": None, "detail": "auth_status_unverified"}
    if proc.returncode == 0:
        # Exit 0 without auth-error keywords is not proof of login (some CLIs exit 0 on anything).
        return {"ok": True, "authenticated": None, "detail": "auth_status_unverified"}
    detail_snippet = _clip(stderr or stdout or ("exit code %s" % proc.returncode), 160)
    result["error"] = "Claude CLI auth check failed (%s). Run `claude auth login`." % detail_snippet
    result["action"] = "Run `claude auth login`"
    return dict(result)


def _fallback_find_claude():
    found = shutil.which("claude")
    if found:
        return found
    candidate = pathlib.Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(candidate) if candidate.is_file() else "claude"


def _store_auth_cache(result):
    with _CLAUDE_AUTH_CACHE_LOCK:
        _CLAUDE_AUTH_CACHE["ts"] = time.time()
        _CLAUDE_AUTH_CACHE["res"] = dict(result)


# --- 9. notify_when_idle waiter registry & [Session Idle] callbacks --------------------------

_IDLE_WAITERS_LOCK = threading.RLock()
_IDLE_WAITERS = {}  # target_id -> list of {notify_target_id, caller_thread_id, turn_seq, registered_at}


def reset_idle_waiters():
    """Clear every idle waiter (used by tests)."""
    with _IDLE_WAITERS_LOCK:
        _IDLE_WAITERS.clear()


def register_idle_waiter(target_id, notify_target_id, *, caller_thread_id="", turn_seq=0):
    """Register a one-shot waiter: when ``target_id`` goes idle, wake ``notify_target_id``."""
    tid = str(target_id or "").strip()
    nid = str(notify_target_id or "").strip()
    if not tid or not nid:
        raise ValueError("target_id and notify_target_id are required")
    with _IDLE_WAITERS_LOCK:
        lst = _IDLE_WAITERS.setdefault(tid, [])
        for existing in lst:
            if (
                existing.get("notify_target_id") == nid
                and int(existing.get("turn_seq") or 0) == int(turn_seq or 0)
            ):
                existing["caller_thread_id"] = str(caller_thread_id or "").strip()
                existing["turn_seq"] = int(turn_seq or 0)
                existing["registered_at"] = _utc_now_iso()
                # Re-registration restarts the grace window; the target must be seen
                # busy again (or wait out a fresh grace period) before a poll fires it.
                existing["observed_busy"] = False
                existing["registered_mono"] = time.monotonic()
                return dict(existing, duplicate=True)
        entry = {
            "target_id": tid,
            "notify_target_id": nid,
            "caller_thread_id": str(caller_thread_id or "").strip(),
            "turn_seq": int(turn_seq or 0),
            "registered_at": _utc_now_iso(),
            "observed_busy": False,
            "registered_mono": time.monotonic(),
        }
        lst.append(entry)
        return dict(entry)


def cancel_idle_waiter(target_id, notify_target_id):
    """Remove one waiter; returns True when one was removed."""
    tid = str(target_id or "").strip()
    nid = str(notify_target_id or "").strip()
    with _IDLE_WAITERS_LOCK:
        lst = _IDLE_WAITERS.get(tid)
        if not lst:
            return False
        for i, existing in enumerate(lst):
            if existing.get("notify_target_id") == nid:
                del lst[i]
                if not lst:
                    _IDLE_WAITERS.pop(tid, None)
                return True
    return False


def has_idle_waiters(target_id=None):
    """True when any waiter exists (for ``target_id`` or overall)."""
    with _IDLE_WAITERS_LOCK:
        if target_id is not None:
            return bool(_IDLE_WAITERS.get(str(target_id or "").strip()))
        return bool(_IDLE_WAITERS)


def list_idle_waiters(target_id=None):
    """Return waiter entries, optionally filtered to one target."""
    with _IDLE_WAITERS_LOCK:
        if target_id is None:
            return [dict(w) for lst in _IDLE_WAITERS.values() for w in lst]
        lst = _IDLE_WAITERS.get(str(target_id or "").strip())
        return [dict(w) for w in (lst or ())]


def _pop_idle_waiters(target_id):
    """Atomically pop all waiters for one target id."""
    tid = str(target_id or "").strip()
    with _IDLE_WAITERS_LOCK:
        return _IDLE_WAITERS.pop(tid, []) or []


def format_session_idle_callback(target_meta, *, status_override=None):
    """Format the one-shot [Session Idle] message sent to a waiting caller."""
    meta = target_meta if isinstance(target_meta, dict) else {}
    status = str(status_override if status_override is not None else meta.get("status") or "").strip() or "idle"
    stopped = status.lower() == "stopped"
    tag = "Session Stopped" if stopped else "Session Idle"
    action = "was stopped" if stopped else "is now idle"
    title = str(meta.get("display_title") or meta.get("label") or meta.get("id") or "session").strip()
    tid = str(meta.get("id") or "").strip()
    role = str(meta.get("role") or "").strip()
    model = str(meta.get("model") or "").strip()
    preview = str(meta.get("status_preview") or "").strip()
    snippet = str(meta.get("last_assistant_snippet") or "").strip()
    if tid:
        header = "[%s] %s (%s) %s (%s)." % (tag, title, tid, action, status)
    else:
        header = "[%s] %s %s (%s)." % (tag, title, action, status)
    lines = [header]
    if role or model:
        lines.append("- Role: %s | Model: %s" % (role or "unknown", model or "unknown"))
    if preview and preview != snippet:
        lines.append("- Preview: %s" % _clip(preview, 240))
    lines.append("- Summary: %s" % (_clip(snippet, 300) if snippet else "(no output captured)"))
    return "\n".join(lines)


def fire_idle_waiters(
    target_id, *, status_override=None, srv, waiters_override=None, turn_seq=None
):
    """Atomically pop waiters for ``target_id`` and enqueue one [Session Idle] callback each.

    When ``turn_seq`` is given, only waiters registered for that turn are fired
    (and popped); waiters for other turns of the same target stay armed.
    """
    popped = list(waiters_override) if waiters_override is not None else _pop_idle_waiters(target_id)
    if turn_seq is not None:
        wanted = int(turn_seq or 0)
        fired_now = [w for w in popped if int(w.get("turn_seq") or 0) == wanted]
        held_back = [w for w in popped if int(w.get("turn_seq") or 0) != wanted]
        if held_back and waiters_override is None:
            with _IDLE_WAITERS_LOCK:
                lst = _IDLE_WAITERS.get(str(target_id or "").strip(), [])
                lst.extend(held_back)
        waiters = fired_now
    else:
        waiters = popped
    if not waiters:
        return {"fired": 0, "queued": 0}
    meta = None
    try:
        encoded = str(target_id or "").strip()
        source, key = srv._decode_session_id(encoded)
        meta = load_session_meta_light(source, key, srv=srv)
    except Exception:
        meta = None
    message = format_session_idle_callback(meta or {"id": target_id}, status_override=status_override)
    now = _utc_now_iso()
    fired = 0
    for waiter in waiters:
        nid = str(waiter.get("notify_target_id") or "").strip()
        if not nid:
            continue
        item = {
            "child_id": str(target_id or "").strip(),
            "parent_id": nid,
            "turn_seq": int(waiter.get("turn_seq") or 0),
            "finished_at": now,
            "message": message,
            "sender": "beta_callback",
            "callback_kind": "session_idle",
            "status": str(status_override or (meta or {}).get("status") or "idle"),
        }
        try:
            srv._enqueue_parent_callback(nid, item, attempt_drain=True)
            fired += 1
        except Exception:
            continue
    return {"fired": fired, "queued": fired, "message": message}


def schedule_idle_notifications(target_id, *, status_override=None, srv):
    """Fire idle notifications for ``target_id`` without blocking the caller's turn."""
    if srv.DEMO_MODE:
        return {"scheduled": False, "reason": "demo_mode"}
    if not has_idle_waiters(target_id):
        return {"scheduled": False, "reason": "no_waiters"}

    def _run():
        try:
            fire_idle_waiters(target_id, status_override=status_override, srv=srv)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, name="wolfeden-idle-notify", daemon=True).start()
        return {"scheduled": True}
    except Exception as exc:
        return {"scheduled": False, "reason": str(exc)}


def poll_idle_waiters(*, srv):
    """Fire any waiter whose target is no longer busy (called from a poll loop).

    A waiter becomes eligible only after its target was observed busy at least once
    (``observed_busy``), or once it has waited out ``IDLE_POLL_GRACE_SECONDS`` — so a
    cold/warm worker that is merely starting up is never falsely reported idle.
    """
    with _IDLE_WAITERS_LOCK:
        keys = [k for k in _IDLE_WAITERS.keys()]
    fired = 0
    now_mono = time.monotonic()
    for tid in keys:
        try:
            target_busy = bool(srv._is_session_busy(tid))
        except Exception:
            continue
        if target_busy:
            with _IDLE_WAITERS_LOCK:
                for w in _IDLE_WAITERS.get(tid, ()):
                    w["observed_busy"] = True
            continue
        with _IDLE_WAITERS_LOCK:
            cur = _IDLE_WAITERS.get(tid) or []
            eligible = []
            remaining = []
            for w in cur:
                if w.get("observed_busy") or (
                    now_mono - float(w.get("registered_mono") or 0.0)
                ) >= IDLE_POLL_GRACE_SECONDS:
                    eligible.append(w)
                else:
                    remaining.append(w)
            if not eligible:
                continue
            if remaining:
                _IDLE_WAITERS[tid] = remaining
            else:
                _IDLE_WAITERS.pop(tid, None)
        try:
            res = fire_idle_waiters(tid, srv=srv, waiters_override=eligible)
            fired += int(res.get("fired") or 0)
        except Exception:
            continue
    return {"fired": fired}
