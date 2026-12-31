"""HTTP route layer for the Alpha self-PFP avatars (wp-l4a.3 Phase 2).

Stdlib only, and it never imports ``server`` (that is passed lazily as ``srv``),
mirroring ``memory_routes.py`` / ``beads_attachments_routes.py`` /
``task_recovery.py``. Every handler follows the module convention::

    handle_*(handler, path, parts, query|payload, *, srv=None) -> bool

returning ``True`` when the path shape matched and a response was sent, and
``False`` so ``server.py`` can fall through to its own routing.

All prompt derivation, provider guarding, caching and rate limiting live in
``avatar_pipeline.py`` (Phase 1); this module only does demo/auth -> shape parse
-> pipeline call -> HTTP mapping:

* ``GET /api/alphas/avatar-config`` returns the opt-in toggle, style words and
  pacing plus the resolved cache directory. A pure read, served in demo mode
  too, exactly like the other ``/api/alphas`` reads.
* ``PATCH /api/alphas/avatar-config`` is Human-only (demo mode -> 403): it flips
  ``alpha_auto_pfp_enabled`` and/or replaces ``style_words`` (at most three).
* ``GET /api/alphas/<handle>/avatar`` streams the cached ``.webp`` with
  ``Content-Type: image/webp``, ``Cache-Control: public, max-age=3600`` and
  ``X-Content-Type-Options: nosniff``. ``?meta=1`` answers the JSON sidecar
  instead — including the exact ``prompt`` the portrait was generated from, so
  the UI hover tooltip can explain a surprising avatar. ``404`` when the Alpha
  has no avatar yet.
* ``POST /api/alphas/<handle>/avatar/regenerate`` renders one Alpha's portrait
  with ``force=True``. Any authenticated caller may use it (the Human owner, or
  an Alpha regenerating *its own* self-portrait — an agent bearer token that
  carries a different ``alpha_handle`` is refused). Demo mode -> 403.
* ``POST /api/alphas/avatars/regenerate-all`` is Human-only (demo mode -> 403)
  and triggers one gentle rate-limited backfill sweep (``max_batch=2``).
* Every regenerate endpoint also answers an **async** request (wp-4y0.76):
  ``POST .../regenerate-async``, ``POST .../regenerate-all-async``, or the
  original path with ``?async=1`` / a ``{"async": true}`` body. The work is
  enqueued on the Core job runner (``avatar_jobs.py``, wp-4y0.75) on the serial
  ``media`` lane and the call answers ``202`` immediately with
  ``{ok, accepted, job_id, job, stream_url}``; progress lands on
  ``GET /api/jobs/<job_id>/stream``. The default (no flag) stays the
  synchronous render, byte-for-byte as before.

The forbidden-provider guard surfaces as ``400 openrouter_image_gen_forbidden``:
``avatar_pipeline`` raises it whenever a generator reached for anything other
than Antigravity Nano Banana, and the message is passed through verbatim.
"""

from __future__ import annotations

import base64
import json
import math
import re
import urllib.parse

import avatar_jobs as _aj
import avatar_pipeline as _ap
import job_runner as _job_runner

__all__ = [
    "handle_delete_avatar",
    "handle_get_avatar",
    "handle_patch_avatar",
    "handle_post_avatar",
]

#: Cache lifetime for a served avatar. The file is content-addressed by the
#: Alpha's handle and only changes on an explicit regenerate, so an hour of
#: browser caching is safe and keeps the roster view cheap.
_AVATAR_CACHE_CONTROL = "public, max-age=3600"

_CONFIG_SEGMENT = "avatar-config"
_REGENERATE_ALL_SEGMENT = "regenerate-all"
_REGENERATE_ASYNC_SEGMENT = "regenerate-async"
_REGENERATE_ALL_ASYNC_SEGMENT = "regenerate-all-async"
_DATA_URL_RE = re.compile(r"^data:([^;,]+);base64,(.*)$", re.IGNORECASE | re.DOTALL)
_MAX_UPLOAD_JSON_BYTES = 8_000_000
_MAX_CONFIG_PATCH_BYTES = 700_000
#: Roster records are embedded in a backfill job payload only while the
#: serialized JSON stays comfortably under the runner's 256 KiB cap; a bigger
#: roster is passed as bare handles and the handler resolves records itself.
_JOB_ALPHAS_BUDGET_BYTES = 150_000


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _q1(query, key: str, default: str = "") -> str:
    """First value of *key* in a ``parse_qs`` dict, else *default*."""
    values = (query or {}).get(key) or []
    return str(values[0]) if values else default


def _flag(query, key: str) -> bool:
    """True when query *key* is one of the usual truthy spellings."""
    return _q1(query, key).strip().lower() in ("1", "true", "yes", "on")


def _body_async(payload) -> bool:
    """True when a JSON body opted into async execution (``"async": true``).

    Mirrors :func:`_flag`'s truthy spellings, so ``?async=1`` and
    ``{"async": "1"}`` behave the same. Non-finite floats (``NaN`` / ``inf``,
    which Python's JSON decoder accepts) never count as an opt-in: they are
    truthy in Python but carry no meaning as a flag (wp-4y0.76 review).
    """
    if not isinstance(payload, dict):
        return False
    raw = payload.get("async")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return bool(raw)
    if isinstance(raw, float):
        return math.isfinite(raw) and bool(raw)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return False


def _seg(parts, index: int) -> str:
    """Percent-decoded segment *index* of the raw path parts (never raises)."""
    try:
        return urllib.parse.unquote(str(parts[index]))
    except IndexError:
        return ""


def _is_config_shape(parts) -> bool:
    """True for exactly ``api/alphas/avatar-config``."""
    return len(parts) == 3 and [str(p) for p in parts[:2]] == ["api", "alphas"] \
        and str(parts[2]) == _CONFIG_SEGMENT


def _is_avatar_shape(parts) -> bool:
    """True for exactly ``api/alphas/<handle>/avatar`` (len 4)."""
    return (
        len(parts) == 4
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and str(parts[3]) == "avatar"
    )


def _is_regenerate_shape(parts) -> bool:
    """True for exactly ``api/alphas/<handle>/avatar/regenerate`` (len 5)."""
    return (
        len(parts) == 5
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and str(parts[3]) == "avatar"
        and str(parts[4]) == "regenerate"
    )


def _is_regenerate_all_shape(parts) -> bool:
    """True for exactly ``api/alphas/avatars/regenerate-all`` (len 4).

    Note the deliberate ordering against :func:`_is_regenerate_shape`: this shape
    is ``len 4`` and the per-handle regenerate is ``len 5``, so an Alpha whose
    handle happens to be ``avatars`` still routes unambiguously.
    """
    return (
        len(parts) == 4
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and str(parts[2]) == "avatars"
        and str(parts[3]) == _REGENERATE_ALL_SEGMENT
    )


def _is_regenerate_async_shape(parts) -> bool:
    """True for exactly ``api/alphas/<handle>/avatar/regenerate-async`` (len 5)."""
    return (
        len(parts) == 5
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and str(parts[3]) == "avatar"
        and str(parts[4]) == _REGENERATE_ASYNC_SEGMENT
    )


def _is_regenerate_all_async_shape(parts) -> bool:
    """True for exactly ``api/alphas/avatars/regenerate-all-async`` (len 4)."""
    return (
        len(parts) == 4
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and str(parts[2]) == "avatars"
        and str(parts[3]) == _REGENERATE_ALL_ASYNC_SEGMENT
    )


def _is_human_action_shape(parts, action: str) -> bool:
    """True for ``api/alphas/human/avatar/<action>`` (len 5)."""
    return (
        len(parts) == 5
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and _seg(parts, 2).strip().lower() == _ap.HUMAN_AVATAR_HANDLE
        and str(parts[3]) == "avatar"
        and str(parts[4]) == action
    )


def _is_human_avatar_shape(parts) -> bool:
    """True for ``api/alphas/human/avatar`` (len 4)."""
    return (
        len(parts) == 4
        and [str(p) for p in parts[:2]] == ["api", "alphas"]
        and _seg(parts, 2).strip().lower() == _ap.HUMAN_AVATAR_HANDLE
        and str(parts[3]) == "avatar"
    )


def _demo_mode(srv) -> bool:
    """The server's demo-mode flag (``srv`` is the lazily-passed ``server`` module)."""
    return bool(getattr(srv, "DEMO_MODE", False))


def _resolve_alphas(srv) -> list[dict]:
    """The live Alpha roster, or ``[]`` when the roster cannot be read.

    Prefers the ``srv._council`` module the server already imported so a test
    that monkeypatches ``server._council`` is honoured, and falls back to a
    direct import when this module is driven standalone.
    """
    council = getattr(srv, "_council", None)
    if council is None:
        try:
            import council as council  # noqa: PLC0415 - standalone fallback
        except ImportError:
            return []
    try:
        return [rec for rec in council.list_alphas() if isinstance(rec, dict)]
    except Exception:
        return []


def _find_alpha(srv, handle: str) -> dict:
    """The roster record for *handle*, or a minimal stand-in when unrostered."""
    council = getattr(srv, "_council", None)
    if council is not None:
        try:
            found = council.find_alpha(handle)
        except Exception:
            found = None
        if isinstance(found, dict) and found:
            return found
    return {"handle": handle, "name": handle.capitalize()}


def _send_pipeline_error(handler, outcome: dict) -> None:
    """Map a failed pipeline outcome onto a status code.

    ``openrouter_image_gen_forbidden`` and every other caller error -> ``400``;
    a missing Nano Banana / WebP encoder or a generation timeout -> ``503``
    (the request was fine, the machine cannot render right now); anything else
    -> ``500``.

    ``nano_banana_unsupported`` is an accepted alias of
    ``nano_banana_unavailable`` (wp-l4a.5): an installed ``agy`` build that
    rejects the ``image generate`` vector is a 503 like any other missing
    backend, never a raw 500.
    """
    code = str(outcome.get("code") or "generation_failed")
    error = str(outcome.get("error") or "avatar generation failed")
    if code == "auto_pfp_disabled":
        handler._json(403, {"ok": False, "error": error, "code": code})
        return
    if code == "comfyui_basalt_busy":
        handler._json(409, {"ok": False, "error": error, "code": code})
        return
    if code in ("nano_banana_unavailable", "nano_banana_unsupported",
                "comfyui_unavailable", "comfyui_error",
                "webp_encoder_unavailable", "generation_timeout"):
        handler._json(503, {"ok": False, "error": error, "code": code})
        return
    if code in ("image_too_large",):
        handler._json(413, {"ok": False, "error": error, "code": code})
        return
    if code in ("openrouter_image_gen_forbidden", "invalid_handle", "too_many_style_words",
                "invalid_comfyui_url", "comfyui_workflow_missing", "comfyui_workflow_invalid",
                "comfyui_prompt_node_invalid",
                "invalid_body", "unsupported_image_type", "invalid_image_data", "invalid_path"):
        handler._json(400, {"ok": False, "error": error, "code": code})
        return
    handler._json(500, {"ok": False, "error": error, "code": code})


def _read_optional_body(handler, max_bytes: int = 100_000) -> dict:
    """Read an optional JSON body, returning ``{}`` for an absent or bad one.

    The two POST routes are meaningful with no body at all, so a missing or
    malformed payload must not be a ``400``.

    Note the drain condition: ``handler._read_json_body`` reads the declared
    ``Content-Length`` *before* it validates the bytes, so a malformed payload
    has already drained the socket. Only an *oversized* body is still sitting in
    the buffer, and draining that is what keeps the connection reusable —
    draining unconditionally would block on an empty socket until the client
    timed out.
    """
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        length = 0
    try:
        return handler._read_json_body(max_bytes=max_bytes)
    except (ValueError, UnicodeDecodeError):
        if length > max_bytes:
            try:
                handler._drain_unread_body(max_bytes=max_bytes)
            except Exception:
                pass
        return {}


def _validate_style_override(payload: dict) -> tuple[list[str] | None, dict | None]:
    """Validate an optional ``style_words`` override.

    Returns ``(words, None)`` on success (``None`` words when the key was absent)
    or ``(None, error_body)`` when the caller supplied more than
    ``MAX_STYLE_WORDS`` non-empty words. The route rejects the overage instead of
    silently truncating: the pipeline truncates a *stored* config for
    robustness, but a live request deserves a straight answer.
    """
    if "style_words" not in payload:
        return None, None
    raw = payload.get("style_words")
    if raw is None:
        return [], None
    if isinstance(raw, str):
        supplied = [part for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        supplied = [part for part in raw if str(part or "").strip()]
    else:
        return None, {
            "ok": False,
            "code": "invalid_body",
            "error": "style_words must be a list of strings or a comma-separated string",
        }
    if len(supplied) > _ap.MAX_STYLE_WORDS:
        return None, {
            "ok": False,
            "code": "too_many_style_words",
            "error": f"style_words accepts at most {_ap.MAX_STYLE_WORDS} words",
        }
    return _ap.sanitize_style_words(raw), None


# ---------------------------------------------------------------------------
# GET /api/alphas/avatar-config and GET /api/alphas/<handle>/avatar
# ---------------------------------------------------------------------------


def handle_get_avatar(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Serve the avatar config, one cached avatar, or one avatar's metadata.

    Both shapes are reads: like the sibling ``GET /api/alphas`` roster read they
    need no credentials and are served in demo mode too (demo mode simply has no
    avatars on disk, so the image route answers ``404``).
    """
    if _is_config_shape(parts):
        cfg = _ap.get_avatar_config()
        stale_handles = _ap.get_stale_style_handles(_resolve_alphas(srv), cfg.get("style_words"))
        try:
            avatars_dir = _ap.get_avatars_dir()
            available_handles = sorted(
                p.stem.lower()
                for p in avatars_dir.glob("*.webp")
                if p.is_file()
            ) if avatars_dir.is_dir() else []
        except Exception:
            available_handles = []
        handler._json(200, {
            "ok": True,
            "config": {
                **cfg,
                "stale_style_handles": stale_handles,
                "stale_style_count": len(stale_handles),
                "available_handles": available_handles,
            },
        })
        return True

    if not _is_avatar_shape(parts):
        return False

    raw_handle = _seg(parts, 2)
    try:
        handle = _ap.normalize_handle(raw_handle)
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_handle"})
        return True

    if _flag(query, "meta"):
        meta = _ap.get_avatar_meta(handle)
        if meta is None:
            handler._json(404, {
                "ok": False,
                "error": f"no avatar metadata for @{handle}",
                "code": "avatar_not_generated",
                "handle": handle,
            })
            return True
        handler._json(200, {"ok": True, "handle": handle, "meta": meta})
        return True

    avatar_path = _ap.get_avatar_path(handle)
    if not _ap.avatar_exists(handle):
        handler._json(404, {
            "ok": False,
            "error": f"@{handle} has no generated avatar yet",
            "code": "avatar_not_generated",
            "handle": handle,
        })
        return True
    try:
        data = avatar_path.read_bytes()
    except OSError as exc:
        handler._json(500, {
            "ok": False,
            "error": f"could not read avatar: {exc}",
            "code": "avatar_read_failed",
        })
        return True
    # ``_send`` already stamps ``X-Content-Type-Options: nosniff``; the explicit
    # cache lifetime is what lets the roster view skip a re-fetch per render.
    handler._send(
        200,
        data,
        content_type="image/webp",
        cache_control=_AVATAR_CACHE_CONTROL,
    )
    return True


# ---------------------------------------------------------------------------
# PATCH /api/alphas/avatar-config
# ---------------------------------------------------------------------------


def handle_patch_avatar(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Update the opt-in toggle and/or the style words (Human-only).

    Ordering mirrors the other Tier-3 mutations in ``server.py``: demo mode is
    refused first (draining the unread body), then the human-only gate, then the
    JSON body is read and validated. ``server.py``'s ``do_PATCH`` does not
    pre-read the body, so this handler owns the read and passes
    ``drain_body=True`` on the refusal paths.
    """
    if not _is_config_shape(parts):
        return False
    if _demo_mode(srv):
        handler._drain_unread_body()
        handler._json(403, {"ok": False, "error": "Avatar config is read-only in demo mode"})
        return True
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Changing the Alpha avatar settings is restricted to Human/CEO",
        drain_body=True,
    )
    if caller is None:
        return True
    try:
        content_length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        content_length = 0
    try:
        payload = handler._read_json_body(max_bytes=_MAX_CONFIG_PATCH_BYTES)
    except (ValueError, UnicodeDecodeError):
        if content_length > _MAX_CONFIG_PATCH_BYTES:
            try:
                handler._drain_unread_body(max_bytes=_MAX_CONFIG_PATCH_BYTES)
            except Exception:
                pass
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
        return True
    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object",
                            "code": "invalid_body"})
        return True

    patch: dict = {}
    if "alpha_auto_pfp_enabled" in payload:
        raw_enabled = payload.get("alpha_auto_pfp_enabled")
        if isinstance(raw_enabled, str):
            patch["alpha_auto_pfp_enabled"] = raw_enabled.strip().lower() in ("1", "true", "yes", "on")
        else:
            patch["alpha_auto_pfp_enabled"] = bool(raw_enabled)
    style_words, style_err = _validate_style_override(payload)
    if style_err is not None:
        handler._json(400, style_err)
        return True
    if style_words is not None:
        patch["style_words"] = style_words

    if "image_provider" in payload:
        try:
            patch["image_provider"] = _ap.assert_provider_allowed(payload.get("image_provider"))
        except _ap.AvatarProviderForbiddenError as exc:
            handler._json(400, {
                "ok": False,
                "error": str(exc),
                "code": "openrouter_image_gen_forbidden",
            })
            return True

    if "comfyui_url" in payload:
        try:
            patch["comfyui_url"] = _ap.validate_comfyui_url(payload.get("comfyui_url"))
        except _ap.AvatarPipelineError as exc:
            handler._json(400, {
                "ok": False,
                "error": str(exc),
                "code": "invalid_comfyui_url",
            })
            return True

    if "comfyui_workflow_json" in payload:
        try:
            _, wf_str = _ap.validate_comfyui_workflow_json(payload.get("comfyui_workflow_json"))
            patch["comfyui_workflow_json"] = wf_str
        except _ap.AvatarPipelineError as exc:
            handler._json(400, {
                "ok": False,
                "error": str(exc),
                "code": "comfyui_workflow_invalid",
            })
            return True

    if "comfyui_workflow_path" in payload:
        try:
            patch["comfyui_workflow_path"] = _ap.validate_comfyui_workflow_path(
                payload.get("comfyui_workflow_path")
            )
        except _ap.AvatarPipelineError as exc:
            handler._json(400, {
                "ok": False,
                "error": str(exc),
                "code": "comfyui_workflow_invalid",
            })
            return True

    if "comfyui_prompt_node" in payload:
        try:
            patch["comfyui_prompt_node"] = _ap.sanitize_comfyui_prompt_node(
                payload.get("comfyui_prompt_node")
            )
        except _ap.AvatarPipelineError as exc:
            handler._json(400, {
                "ok": False,
                "error": str(exc),
                "code": "comfyui_prompt_node_invalid",
            })
            return True

    if "comfyui_fallback_to_nano_banana" in payload:
        raw_fb = payload.get("comfyui_fallback_to_nano_banana")
        if isinstance(raw_fb, str):
            patch["comfyui_fallback_to_nano_banana"] = raw_fb.strip().lower() in ("1", "true", "yes", "on")
        else:
            patch["comfyui_fallback_to_nano_banana"] = bool(raw_fb)

    if "alpha_custom_prompts" in payload:
        raw_prompts = payload.get("alpha_custom_prompts")
        if raw_prompts is None:
            patch["alpha_custom_prompts"] = {}
        elif not isinstance(raw_prompts, dict):
            handler._json(400, {
                "ok": False,
                "error": "alpha_custom_prompts must be an object mapping handle -> prompt",
                "code": "invalid_body",
            })
            return True
        else:
            patch["alpha_custom_prompts"] = _ap.sanitize_alpha_custom_prompts(raw_prompts)

    if not patch:
        handler._json(400, {
            "ok": False,
            "error": "provide at least one valid avatar config field",
            "code": "invalid_body",
        })
        return True

    try:
        config = _ap.save_config(patch)
    except (OSError, ValueError) as exc:
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_config"})
        return True
    stale_handles = _ap.get_stale_style_handles(_resolve_alphas(srv), config.get("style_words"))
    handler._json(200, {
        "ok": True,
        "config": {
            **config,
            "avatars_dir": str(_ap.get_avatars_dir()),
            "size": _ap.AVATAR_SIZE,
            "max_user_prompt_chars": _ap.MAX_USER_PROMPT_CHARS,
            "allowed_image_providers": sorted(_ap.ALLOWED_IMAGE_PROVIDERS),
            "stale_style_handles": stale_handles,
            "stale_style_count": len(stale_handles),
        },
    })
    return True


# ---------------------------------------------------------------------------
# POST /api/alphas/<handle>/avatar/regenerate and /api/alphas/avatars/regenerate-all
# ---------------------------------------------------------------------------


def _decode_upload_payload(payload: dict) -> tuple[bytes | None, str | None, int, dict | None]:
    """Decode base64 image payload from ``data_url`` or ``data`` + ``mime``."""
    data_url = payload.get("data_url")
    raw_b64 = ""
    mime = None
    if isinstance(data_url, str) and data_url.strip():
        match = _DATA_URL_RE.match(data_url.strip())
        if not match:
            return None, None, 400, {
                "ok": False,
                "code": "unsupported_image_type",
                "error": "data_url must be a valid base64 data URL for PNG, JPEG, or WebP.",
            }
        mime = match.group(1).strip().lower()
        raw_b64 = match.group(2)
    elif isinstance(payload.get("data"), str) and payload.get("data").strip():
        raw_b64 = payload.get("data").strip()
        raw_mime = payload.get("mime") or payload.get("content_type")
        mime = str(raw_mime).strip().lower() if isinstance(raw_mime, str) and raw_mime.strip() else None
    else:
        return None, None, 400, {
            "ok": False,
            "code": "invalid_image_data",
            "error": "provide data_url or base64 data for the uploaded image",
        }

    compact = "".join(raw_b64.split())
    # Fast reject before base64 decoding if obviously over 5 MiB decoded.
    if (len(compact) * 3) // 4 > _ap.MAX_UPLOAD_IMAGE_BYTES + 4:
        return None, None, 413, {
            "ok": False,
            "code": "image_too_large",
            "error": f"Uploaded image exceeds the {_ap.MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB limit.",
        }
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (ValueError, base64.binascii.Error):
        return None, None, 400, {
            "ok": False,
            "code": "invalid_image_data",
            "error": "Malformed base64 image payload.",
        }
    if len(decoded) > _ap.MAX_UPLOAD_IMAGE_BYTES:
        return None, None, 413, {
            "ok": False,
            "code": "image_too_large",
            "error": f"Uploaded image exceeds the {_ap.MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB limit.",
        }
    return decoded, mime, 200, None


def _handle_human_upload(handler, srv) -> None:
    if _demo_mode(srv):
        handler._drain_unread_body(max_bytes=_MAX_UPLOAD_JSON_BYTES)
        handler._json(403, {"ok": False, "error": "Avatar upload is disabled in demo mode"})
        return
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Uploading the human profile picture is restricted to Human/CEO",
        drain_body=True,
    )
    if caller is None:
        return
    try:
        content_length = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        content_length = 0
    if content_length > _MAX_UPLOAD_JSON_BYTES:
        try:
            handler._drain_unread_body(max_bytes=_MAX_UPLOAD_JSON_BYTES)
        except Exception:
            pass
        handler._json(413, {
            "ok": False,
            "code": "image_too_large",
            "error": f"Uploaded image exceeds the {_ap.MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MB limit.",
        })
        return
    try:
        payload = handler._read_json_body(max_bytes=_MAX_UPLOAD_JSON_BYTES)
    except (ValueError, UnicodeDecodeError):
        handler._json(400, {"ok": False, "error": "invalid JSON body", "code": "invalid_body"})
        return
    if not isinstance(payload, dict):
        handler._json(400, {"ok": False, "error": "body must be a JSON object", "code": "invalid_body"})
        return
    raw_bytes, mime, status, err_body = _decode_upload_payload(payload)
    if err_body is not None or raw_bytes is None:
        handler._json(status, err_body or {"ok": False, "code": "invalid_image_data", "error": "invalid image"})
        return
    outcome = _ap.save_uploaded_avatar(_ap.HUMAN_AVATAR_HANDLE, raw_bytes, source_mime=mime)
    if not outcome.get("ok"):
        _send_pipeline_error(handler, outcome)
        return
    handler._json(200, {"ok": True, **outcome})


def _handle_human_regenerate(handler, srv, *, force_async: bool = False) -> None:
    if _demo_mode(srv):
        handler._drain_unread_body()
        handler._json(403, {"ok": False, "error": "Avatar generation is disabled in demo mode"})
        return
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Generating the human profile picture is restricted to Human/CEO",
        drain_body=True,
    )
    if caller is None:
        return
    payload = _read_optional_body(handler)
    if not isinstance(payload, dict):
        payload = {}
    style_words, style_err = _validate_style_override(payload)
    if style_err is not None:
        handler._json(400, style_err)
        return
    prompt = str(payload.get("prompt") or "")
    if force_async or _body_async(payload):
        _enqueue_human_avatar_job(handler, payload, style_words)
        return
    try:
        outcome = _ap.generate_human_avatar(prompt, style_words=style_words)
    except _ap.AvatarProviderForbiddenError as exc:
        handler._json(400, {"ok": False, "error": str(exc),
                            "code": "openrouter_image_gen_forbidden"})
        return
    if not outcome.get("ok"):
        _send_pipeline_error(handler, outcome)
        return
    handler._json(200, {"ok": True, **outcome})


def _handle_human_reset(handler, srv) -> None:
    if _demo_mode(srv):
        handler._drain_unread_body()
        handler._json(403, {"ok": False, "error": "Resetting the human profile picture is disabled in demo mode"})
        return
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Resetting the human profile picture is restricted to Human/CEO",
        drain_body=True,
    )
    if caller is None:
        return
    outcome = _ap.delete_avatar(_ap.HUMAN_AVATAR_HANDLE)
    if not outcome.get("ok"):
        _send_pipeline_error(handler, outcome)
        return
    handler._json(200, {"ok": True, **outcome})


# ---------------------------------------------------------------------------
# Async job enqueue helpers (wp-4y0.76)
# ---------------------------------------------------------------------------


def _send_job_accepted(handler, job) -> None:
    """``202`` for an enqueued portrait job, with the SSE stream URL."""
    job_id = str((job or {}).get("id") or "")
    handler._json(202, {
        "ok": True,
        "accepted": True,
        "job_id": job_id,
        "job": job,
        "stream_url": "/api/jobs/%s/stream" % job_id,
    })


def _send_job_enqueue_error(handler, exc: BaseException) -> None:
    """Map a job-enqueue failure onto HTTP: runner errors carry their own
    status and stable code; anything unexpected is a 500."""
    if isinstance(exc, _job_runner.JobError):
        handler._json(exc.status, {"ok": False, **exc.to_body()})
        return
    handler._json(500, {
        "ok": False,
        "error": str(exc) or "job enqueue failed",
        "code": "job_enqueue_failed",
    })


def _job_payload_alphas(alphas_recs: list) -> list | None:
    """Roster records to embed in a backfill job payload, or ``None`` when the
    roster is too big for the runner's payload cap (the handler then resolves
    records itself via ``council.find_alpha``)."""
    if not alphas_recs:
        return None
    try:
        blob = json.dumps(alphas_recs, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    return alphas_recs if len(blob.encode("utf-8")) <= _JOB_ALPHAS_BUDGET_BYTES else None


def _enqueue_human_avatar_job(handler, payload, style_words) -> None:
    """Enqueue the Human-owner portrait render (async human regenerate)."""
    job_payload: dict = {"human": True, "prompt": str(payload.get("prompt") or "")}
    if style_words is not None:
        job_payload["style_words"] = style_words
    try:
        job = _aj.enqueue_pfp_generate(_ap.HUMAN_AVATAR_HANDLE, payload=job_payload)
    except Exception as exc:
        _send_job_enqueue_error(handler, exc)
        return
    _send_job_accepted(handler, job)


def _enqueue_generate_job(handler, srv, handle: str, style_words, custom_prompt) -> None:
    """Enqueue one Alpha's portrait render (async per-handle regenerate)."""
    job_payload: dict = {"alpha_rec": _find_alpha(srv, handle)}
    if style_words is not None:
        job_payload["style_words"] = style_words
    if custom_prompt is not None:
        job_payload["custom_prompt"] = custom_prompt
    try:
        job = _aj.enqueue_pfp_generate(handle, payload=job_payload)
    except Exception as exc:
        _send_job_enqueue_error(handler, exc)
        return
    _send_job_accepted(handler, job)


def _enqueue_backfill_job(
    handler,
    srv,
    *,
    force: bool,
    handles_filter,
    skip_handles,
    style_words,
    only_stale_style: bool,
) -> None:
    """Enqueue a roster-wide portrait sweep (async regenerate-all)."""
    alphas_recs = _resolve_alphas(srv)
    if handles_filter is None:
        handles = [
            str(rec.get("handle") or "").strip().lstrip("@").lower()
            for rec in alphas_recs
            if isinstance(rec, dict) and str(rec.get("handle") or "").strip()
        ]
    else:
        handles = [str(h).strip() for h in handles_filter if str(h or "").strip()]
    try:
        job = _aj.enqueue_pfp_backfill(
            handles,
            force=force,
            alphas=_job_payload_alphas(alphas_recs),
            style_words=style_words,
            only_stale_style=only_stale_style,
            skip_handles=skip_handles,
        )
    except Exception as exc:
        _send_job_enqueue_error(handler, exc)
        return
    _send_job_accepted(handler, job)


def handle_delete_avatar(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Handle ``DELETE /api/alphas/human/avatar`` (Human-only)."""
    if not _is_human_avatar_shape(parts):
        return False
    _handle_human_reset(handler, srv)
    return True


def handle_post_avatar(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Regenerate one Alpha's avatar, sweep a batch, or manage the human avatar.

    ``server.py`` calls this *before* its generic body read (most routes are
    meaningful with an empty body), so this handler reads the JSON itself.
    ``do_POST`` has already run ``_enforce_mutation_auth``, which requires an
    authenticated Human or agent caller before any branch runs.

    Async variants (wp-4y0.76): the ``regenerate-async`` / ``regenerate-all-async``
    paths, ``?async=1``, or ``{"async": true}`` in the body enqueue the render on
    the Core job runner (``avatar_jobs.py``) and answer ``202``; every other
    request keeps the synchronous path byte-for-byte.
    """
    if _is_human_action_shape(parts, "upload"):
        _handle_human_upload(handler, srv)
        return True
    if _is_human_action_shape(parts, "regenerate") or _is_human_action_shape(parts, "regenerate-async"):
        # ``?async=1`` opts the Human regenerate into the job runner too, as
        # documented for every other regenerate endpoint (wp-4y0.76 review).
        _handle_human_regenerate(
            handler,
            srv,
            force_async=(
                _is_human_action_shape(parts, "regenerate-async") or _flag(query, "async")
            ),
        )
        return True
    if _is_human_action_shape(parts, "reset"):
        _handle_human_reset(handler, srv)
        return True

    is_one = _is_regenerate_shape(parts)
    is_one_async = _is_regenerate_async_shape(parts)
    is_all = _is_regenerate_all_shape(parts)
    is_all_async = _is_regenerate_all_async_shape(parts)
    if not (is_one or is_one_async or is_all or is_all_async):
        return False
    # Async is strictly opt-in: a dedicated ``-async`` path, ``?async=1``, or
    # ``{"async": true}`` in the body. The default stays the synchronous render.
    wants_async = is_one_async or is_all_async or _flag(query, "async")

    if _demo_mode(srv):
        handler._drain_unread_body()
        handler._json(403, {"ok": False, "error": "Avatar generation is disabled in demo mode"})
        return True

    if is_all or is_all_async:
        caller = handler._require_human_caller(
            agent_code="human_approval_required",
            agent_msg="Regenerating every Alpha avatar is restricted to Human/CEO",
            drain_body=True,
        )
        if caller is None:
            return True
        payload = _read_optional_body(handler)
        try:
            max_batch = int(payload.get("max_batch", 2))
        except (TypeError, ValueError):
            max_batch = 2
        style_words, style_err = _validate_style_override(payload)
        if style_err is not None:
            handler._json(400, style_err)
            return True
        raw_handles = payload.get("handles")
        handles_filter = raw_handles if isinstance(raw_handles, list) else None
        raw_skip = payload.get("skip_handles")
        skip_handles = raw_skip if isinstance(raw_skip, list) else None
        force = bool(payload.get("force", False))
        only_stale = bool(payload.get("only_stale_style", False))
        if wants_async or _body_async(payload):
            _enqueue_backfill_job(
                handler,
                srv,
                force=force,
                handles_filter=handles_filter,
                skip_handles=skip_handles,
                style_words=style_words,
                only_stale_style=only_stale,
            )
            return True
        outcome = _ap.run_rate_limited_backfill(
            _resolve_alphas(srv),
            max_batch=max_batch,
            force=force,
            only_stale_style=only_stale,
            handles=handles_filter,
            skip_handles=skip_handles,
            style_words=style_words,
        )
        if not outcome.get("ok"):
            _send_pipeline_error(handler, outcome)
            return True
        handler._json(200, {"ok": True, **outcome})
        return True

    # Per-Alpha regenerate: the Human owner may refresh anyone; an agent bearer
    # token may ONLY refresh its own matching Alpha self-portrait (fail-closed
    # when an agent token carries no alpha_handle, e.g. Pup/Beta/Den-Lead).
    caller = handler._require_authenticated_caller()
    if caller is None:
        handler._drain_unread_body()
        return True
    try:
        handle = _ap.normalize_handle(_seg(parts, 2))
    except ValueError as exc:
        handler._drain_unread_body()
        handler._json(400, {"ok": False, "error": str(exc), "code": "invalid_handle"})
        return True
    if caller.get("kind") == "agent":
        caller_handle = str(caller.get("alpha_handle") or "").strip().lstrip("@").lower()
        if not caller_handle or caller_handle != handle:
            handler._drain_unread_body()
            handler._json(403, {
                "ok": False,
                "error": "An Alpha may only regenerate its own self-portrait",
                "code": "self_pfp_only",
            })
            return True

    payload = _read_optional_body(handler)
    style_words, style_err = _validate_style_override(payload)
    if style_err is not None:
        handler._json(400, style_err)
        return True
    custom_prompt = None
    if isinstance(payload, dict) and "prompt" in payload:
        custom_prompt = str(payload.get("prompt") or "")
    if wants_async or _body_async(payload):
        _enqueue_generate_job(handler, srv, handle, style_words, custom_prompt)
        return True
    try:
        outcome = _ap.generate_alpha_avatar(
            _find_alpha(srv, handle),
            force=True,
            style_words=style_words,
            custom_prompt=custom_prompt,
        )
    except _ap.AvatarProviderForbiddenError as exc:
        handler._json(400, {"ok": False, "error": str(exc),
                            "code": "openrouter_image_gen_forbidden"})
        return True
    if not outcome.get("ok"):
        _send_pipeline_error(handler, outcome)
        return True
    handler._json(200, {"ok": True, **outcome})
    return True
