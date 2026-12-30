"""Automated "Fresh Shift" thread rotation for WolfeDen harness threads.

A long-running Alpha/Beta harness thread accumulates two kinds of baggage:

* in-place compactions (``compaction_count``) that keep re-summarizing an ever
  larger transcript, and
* finished child threads (Pups, reviewers, delegated builds) that stay nested
  under the parent.

When either limit is reached and the thread is safely idle, WolfeDen retires the
thread and spins up a *fresh shift*: a brand-new harness run that inherits the
thread's identity (title, role, project, pins) and starts its model context from
a zero-token handoff brief. The old shift and its finished children are archived
but stay fully searchable through Recall (`/recall`).

This module owns every policy, guard and mutation for that flow so
``server.py`` only needs thin hooks. It talks to the server module through the
``srv`` argument (``sys.modules[__name__]``) and never imports it back.

Stdlib only. Never reads ``.env`` or credential files.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import tempfile
import threading

try:
    # wp-4y0.46: the shared concise session-init reminder. Stdlib-only sibling
    # in this package (no cycles); tolerated-missing like this module's other
    # optional sibling imports so the context block stays fail-open.
    import prompt_reminders as _prompt_reminders
except ImportError:  # pragma: no cover - always ships with this package
    _prompt_reminders = None

try:
    # wp-4y0.48 PR2a: the canonical provider-neutral bootstrap contract (PR1).
    # Stdlib-only sibling in this package (no cycles); tolerated-missing so
    # rotation falls back to the legacy [Session Context] frame delivery.
    import bootstrap_contract as _bootstrap_contract
except ImportError:  # pragma: no cover - always ships with this package
    _bootstrap_contract = None

# --- configuration ------------------------------------------------------------

DEFAULT_AUTO_ROTATE_ENABLED = True
DEFAULT_AUTO_ROTATE_MAX_COMPACTIONS = 2
DEFAULT_AUTO_ROTATE_MAX_CHILDREN = 12
MIN_AUTO_ROTATE_MAX_COMPACTIONS = 1
MAX_AUTO_ROTATE_MAX_COMPACTIONS = 10
MIN_AUTO_ROTATE_MAX_CHILDREN = 4
MAX_AUTO_ROTATE_MAX_CHILDREN = 50

# Roles that may be rotated. Pups, reviewers and workers are deliberately excluded:
# they are short-lived by design and their parent owns the nesting relationship.
ROTATABLE_ROLES = ("alpha", "den_lead", "beta", "wolfe", "manager", "")
NEVER_ROTATABLE_ROLES = ("pup", "reviewer", "worker")

RECALL_CHILD_INDEX_LIMIT = 20

# Hard character budget for the session-start context block injected into a fresh
# shift's first prompt. Small on purpose: it rides on every rotation.
SESSION_CONTEXT_MAX_CHARS = 1500
# Expanded context budget used specifically on fresh-shift rotation so the
# larger standing-rules excerpt survives intact alongside role/PR facts.
ROTATION_SESSION_CONTEXT_MAX_CHARS = 2800
# wp-4y0.48 PR2a follow-up: the rotation bootstrap manifest carries EVERY
# scoped id -- no arbitrary rendering cap. The gathering is scoped to the
# seat's trusted identity and passes ``limit=None``; the legacy anchor
# rendering keeps its own small bounds.


def get_auto_rotate_config(cfg=None):
    """Return ``(enabled, max_compactions, max_children)`` for fresh-shift rotation.

    Values are clamped to the supported ranges; ``bool`` is rejected for the
    numeric limits because ``True``/``False`` are ``int`` subclasses in Python.
    """
    if not isinstance(cfg, dict):
        cfg = {}
    enabled = bool(cfg.get("auto_rotate_enabled", DEFAULT_AUTO_ROTATE_ENABLED))
    return enabled, _clamp_int(
        cfg.get("auto_rotate_max_compactions"),
        DEFAULT_AUTO_ROTATE_MAX_COMPACTIONS,
        MIN_AUTO_ROTATE_MAX_COMPACTIONS,
        MAX_AUTO_ROTATE_MAX_COMPACTIONS,
    ), _clamp_int(
        cfg.get("auto_rotate_max_children"),
        DEFAULT_AUTO_ROTATE_MAX_CHILDREN,
        MIN_AUTO_ROTATE_MAX_CHILDREN,
        MAX_AUTO_ROTATE_MAX_CHILDREN,
    )


def _clamp_int(raw, default, low, high):
    if isinstance(raw, bool):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def validate_auto_rotate_config_updates(payload):
    """Validate rotation keys from a ``POST /api/config`` payload.

    Returns ``(updates, None)`` when every supplied key is valid, otherwise
    ``({}, error_message)`` so the caller can answer with HTTP 400.
    """
    updates = {}
    if not isinstance(payload, dict):
        return {}, "payload must be an object"
    if "auto_rotate_enabled" in payload:
        if not isinstance(payload["auto_rotate_enabled"], bool):
            return {}, "auto_rotate_enabled must be a boolean"
        updates["auto_rotate_enabled"] = payload["auto_rotate_enabled"]
    if "auto_rotate_max_compactions" in payload:
        raw = payload["auto_rotate_max_compactions"]
        if isinstance(raw, bool) or not isinstance(raw, int):
            return {}, "auto_rotate_max_compactions must be an integer"
        if raw < MIN_AUTO_ROTATE_MAX_COMPACTIONS or raw > MAX_AUTO_ROTATE_MAX_COMPACTIONS:
            return {}, "auto_rotate_max_compactions must be between %d and %d" % (
                MIN_AUTO_ROTATE_MAX_COMPACTIONS,
                MAX_AUTO_ROTATE_MAX_COMPACTIONS,
            )
        updates["auto_rotate_max_compactions"] = raw
    if "auto_rotate_max_children" in payload:
        raw = payload["auto_rotate_max_children"]
        if isinstance(raw, bool) or not isinstance(raw, int):
            return {}, "auto_rotate_max_children must be an integer"
        if raw < MIN_AUTO_ROTATE_MAX_CHILDREN or raw > MAX_AUTO_ROTATE_MAX_CHILDREN:
            return {}, "auto_rotate_max_children must be between %d and %d" % (
                MIN_AUTO_ROTATE_MAX_CHILDREN,
                MAX_AUTO_ROTATE_MAX_CHILDREN,
            )
        updates["auto_rotate_max_children"] = raw
    return updates, None


# --- eligibility and safety guards --------------------------------------------


def is_rotatable_role(meta):
    """True when this session may be replaced by a fresh shift.

    Subagents and the short-lived worker tiers (Pup, Reviewer, Worker) are never
    rotated: their lifetime is bounded by the card they were spawned for.
    """
    if not isinstance(meta, dict):
        return False
    if bool(meta.get("is_subagent")):
        return False
    role = str(meta.get("role") or "").strip().lower()
    if role in NEVER_ROTATABLE_ROLES:
        return False
    return role in ROTATABLE_ROLES


def _split_canonical_id(canonical_id):
    """Return ``(source, key)`` for a canonical thread id, e.g. ('harness', 'run-1')."""
    raw = str(canonical_id or "").strip()
    if ":" in raw:
        source, key = raw.split(":", 1)
        return source.strip().lower(), key.strip()
    return "harness", raw


def _valid_ids(raw_ids):
    out = set()
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    for item in raw_ids or ():
        if isinstance(item, str) and item.strip():
            out.add(item.strip())
    return out


def _has_stored_parent_link(session, srv):
    """Return False when a harness session's on-disk meta has no stored parent link.

    ``_list_sessions()`` populates ``parent_id`` via fallback Alpha guessing for
    display nesting. Checking both ``parent_is_fallback`` and the on-disk meta
    guarantees unparented siblings are never counted as children or archived.
    """
    if bool(session.get("parent_is_fallback")):
        return False
    if "_stored_parent_verified" in session:
        return bool(session["_stored_parent_verified"])
    if srv is None or str(session.get("source") or "").strip().lower() != "harness":
        return True
    run_id = str(session.get("run_id") or "").strip()
    if not run_id:
        cid = str(session.get("id") or "").strip()
        if cid.startswith("harness:"):
            run_id = cid.split(":", 1)[1]
    if not run_id:
        return True
    try:
        meta_path, _ = srv._find_harness_files(run_id)
        if not pathlib.Path(meta_path).is_file():
            return True
        disk = _read_meta_json(meta_path)
    except Exception:
        return True
    stored_pid = str(disk.get("parent_id") or "").strip()
    stored_psid = str(disk.get("parent_session_id") or "").strip()
    return bool(stored_pid or stored_psid)


def inspect_direct_children(canonical_id, sessions, *, alias_ids=None, is_busy_fn=None, srv=None):
    """Split the direct children of ``canonical_id`` into ``(running, non_running)``.

    A child is matched only on an explicit stored ``parent_id`` or
    ``parent_session_id`` link (ignoring fallback-guessed display nesting from
    ``_list_sessions()``). A child counts as running when its status says so, or
    when the optional ``is_busy_fn`` (the warm pool) reports an in-flight turn.
    """
    canonical = str(canonical_id or "").strip()
    if not canonical:
        return [], []
    _, run_id = _split_canonical_id(canonical)
    alias_set = _valid_ids(alias_ids)
    parent_keys = {canonical} | alias_set
    parent_session_keys = {canonical, run_id} | alias_set
    running = []
    non_running = []
    for session in sessions or ():
        if not isinstance(session, dict):
            continue
        child_id = str(session.get("id") or "").strip()
        if not child_id or child_id == canonical:
            continue
        if not _has_stored_parent_link(session, srv):
            continue
        parent_id = session.get("parent_id")
        parent_raw = parent_id.strip() if isinstance(parent_id, str) else ""
        matched = bool(parent_raw) and parent_raw in parent_keys
        if not matched and not parent_raw:
            psid = session.get("parent_session_id")
            psid_raw = psid.strip() if isinstance(psid, str) else ""
            matched = bool(psid_raw) and psid_raw in parent_session_keys
        if not matched:
            continue
        status = str(session.get("status") or "").strip().lower()
        busy = False
        if is_busy_fn is not None:
            try:
                busy = bool(is_busy_fn(child_id))
            except Exception:
                busy = False
        if status == "running" or busy:
            running.append(session)
        else:
            non_running.append(session)
    return running, non_running


def format_reason_text(reason_code, *, compaction_count=0, children_count=0):
    """Human-readable one-liner explaining why a thread was rotated."""
    code = str(reason_code or "").strip().lower()
    if code == "compaction_limit":
        if compaction_count:
            return "%d compactions reached" % int(compaction_count)
        return "compaction limit reached"
    if code == "child_limit":
        if children_count:
            return "%d child threads accumulated" % int(children_count)
        return "child thread limit reached"
    if not code:
        return "rotation requested"
    return code.replace("_", " ").strip().capitalize()


def should_auto_rotate(
    meta,
    *,
    raw_meta_disk=None,
    sessions=None,
    cfg=None,
    demo_mode=False,
    is_busy=False,
    pid_alive=False,
    is_child_busy_fn=None,
    context_pct=None,
    auto_compact_threshold_pct=65,
    trigger="post_turn",
    srv=None,
):
    """Return ``(eligible, reason_code, reason_text)`` for a rotation right now.

    Every safety guard must pass; any of them failing returns
    ``(False, "", "")`` so callers can treat a falsy reason code as "do nothing".
    """
    if demo_mode:
        return False, "", ""

    enabled, max_compactions, max_children = get_auto_rotate_config(cfg)
    if not enabled:
        return False, "", ""

    if not isinstance(meta, dict):
        return False, "", ""

    source = str(meta.get("source") or "").strip()
    if source and source != "harness":
        return False, "", ""

    if not is_rotatable_role(meta):
        return False, "", ""

    disk = raw_meta_disk if isinstance(raw_meta_disk, dict) else {}

    # Idempotency: a thread that already points at a successor must never rotate
    # again, otherwise a rotation loop could spawn threads without bound.
    if str(meta.get("rotated_to") or "").strip() or str(disk.get("rotated_to") or "").strip():
        return False, "", ""

    # Never retire a thread that still owns an in-flight turn.
    if is_busy:
        return False, "", ""
    if str(meta.get("status") or "").strip().lower() == "running":
        return False, "", ""
    if pid_alive and str(disk.get("status") or "").strip().lower() == "running":
        return False, "", ""

    canonical_id = str(meta.get("id") or "").strip()
    if not canonical_id:
        run_id = str(meta.get("run_id") or disk.get("run_id") or "").strip()
        canonical_id = "harness:%s" % run_id if run_id else ""
    running_children, non_running_children = inspect_direct_children(
        canonical_id,
        sessions or [],
        alias_ids=meta.get("alias_ids") or disk.get("alias_ids"),
        is_busy_fn=is_child_busy_fn,
        srv=srv,
    )
    if running_children:
        return False, "", ""

    raw_count = disk.get("compaction_count")
    if raw_count is None:
        raw_count = meta.get("compaction_count")
    try:
        compaction_count = int(raw_count or 0)
    except (TypeError, ValueError):
        compaction_count = 0
    finished_children_count = len(non_running_children)

    trigger_code = str(trigger or "post_turn").strip().lower()

    if trigger_code == "auto_compact":
        if compaction_count >= max_compactions:
            return True, "compaction_limit", format_reason_text("compaction_limit", compaction_count=compaction_count)
        return False, "", ""

    if trigger_code == "post_turn":
        threshold = _safe_float(auto_compact_threshold_pct, 65.0)
        pct = None if context_pct is None else _safe_float(context_pct, None)
        if pct is not None and pct >= threshold and compaction_count >= max_compactions:
            return True, "compaction_limit", format_reason_text("compaction_limit", compaction_count=compaction_count)
        if finished_children_count >= max_children:
            return True, "child_limit", format_reason_text("child_limit", children_count=finished_children_count)
        return False, "", ""

    if trigger_code == "pre_reply":
        if compaction_count >= max_compactions:
            return True, "compaction_limit", format_reason_text("compaction_limit", compaction_count=compaction_count)
        if finished_children_count >= max_children:
            return True, "child_limit", format_reason_text("child_limit", children_count=finished_children_count)
        return False, "", ""

    return False, "", ""


def _safe_float(raw, default):
    if isinstance(raw, bool):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


# --- handoff formatting -------------------------------------------------------


def build_rotation_handoff_brief(
    base_brief,
    old_id,
    old_shift_number=1,
    *,
    anchor_block="",
    max_chars=None,
):
    """Append an archived-shift Recall pointer and preserve any Zero-Drop Anchor."""
    text = "" if base_brief is None else str(base_brief)
    try:
        shift = int(old_shift_number)
    except (TypeError, ValueError):
        shift = 1
    if shift < 1:
        shift = 1
    footer = (
        "\n\n---\nArchived shift #%d: `%s` — search full prior history anytime via WolfeDen Recall (`/recall`)."
        % (shift, str(old_id or ""))
    )
    anchor_heading = "## Live Task & Queue State (Zero-Drop Anchor)"
    clean_anchor = str(anchor_block or "").strip()

    if anchor_heading in text:
        idx = text.index(anchor_heading)
        body_part = text[:idx].rstrip() + footer
        anchor_part = text[idx:].strip()
    else:
        body_part = text.rstrip() + footer
        anchor_part = clean_anchor

    if not anchor_part:
        if max_chars is None:
            return body_part
        try:
            limit = int(max_chars)
        except (TypeError, ValueError):
            return body_part
        return _clip(body_part, limit)

    try:
        import task_ledger
        return task_ledger.apply_budget_preserving_anchor(
            body_part, anchor_part, max_chars=max_chars
        )
    except Exception:
        if max_chars is None:
            return (body_part.rstrip() + "\n\n" + anchor_part) if body_part.strip() else anchor_part
        try:
            limit = int(max_chars)
        except (TypeError, ValueError):
            return (body_part.rstrip() + "\n\n" + anchor_part) if body_part.strip() else anchor_part
        combined = (body_part.rstrip() + "\n\n" + anchor_part) if body_part.strip() else anchor_part
        if len(combined) <= limit:
            return combined
        room = limit - len(anchor_part) - 2
        if room < 20:
            return anchor_part
        return body_part[: room - 3].rstrip() + "...\n\n" + anchor_part


# Fail-closed fallback anchor for the rotation handoff (wp-4y0.48 PR2a
# follow-up): the exact Zero-Drop heading plus one honest line. When the fresh
# scoped anchor cannot render -- or the compaction brief's preexisting
# role-blind tail had to be stripped -- this stands in: it never reuses ids or
# text from the unverified tail. When even this cannot be rendered the anchor
# is omitted and the handoff diagnostic says so.
_SAFE_MINIMAL_ANCHOR_NOTE = (
    "- Durable state could not be verified for this rotation; the retired "
    "shift's beads, inbox and commitments remain in WolfeDen history (Recall)."
)


def _safe_minimal_rotation_anchor(anchor_heading: str) -> str:
    """Heading-only anchor with no ids and no unverified text -- or ``""``."""
    heading = str(anchor_heading or "").strip()
    if not heading:
        return ""
    return heading + "\n" + _SAFE_MINIMAL_ANCHOR_NOTE


# --- session-start context injection ------------------------------------------

# Well-known relative locations of the per-repo context files, tried only when the
# project config does not name one. All probes end in ``_is_safe_context_file``.
BROADCAST_LOG_CANDIDATES = (
    "broadcast.log",
    "docs/broadcast.log",
    ".wolfepack/broadcast.log",
    ".claude/broadcast.log",
)
MERGE_QUEUE_CANDIDATES = (
    "merge-queue.md",
    "merge_queue.md",
    "merge-queue.txt",
    "docs/merge-queue.md",
    ".wolfepack/merge-queue.md",
)

_CONTEXT_TAIL_LINES = 5
_CONTEXT_TAIL_MAX_CHARS = 350
_CONTEXT_ROLE_MAX_CHARS = 450
_CONTEXT_RULES_MAX_CHARS = 1600
_CONTEXT_READ_MAX_BYTES = 16384

# Fallback secret-file guard, used when ``permissions`` cannot be imported. Matches
# ``.env``, ``staging.env``, ``*.env``, ``.env.local``, ``credentials``,
# ``secrets.json``, ``.netrc``, ``.npmrc``, ``id_rsa``, ``id_ed25519`` and
# ``*.pem`` / ``*.p12`` / ``*.pfx`` when they appear as a whole path segment.
_FALLBACK_SECRET_FILE_RE = re.compile(
    r"(?:^|[/\\])"
    r"(?:[^/\\]*\.env(?:\.[A-Za-z0-9_.-]+)?|\.?credentials(?:\.json)?|secrets\.json|"
    r"\.netrc|\.npmrc|id_rsa|id_ed25519|[^/\\]+\.(?:pem|p12|pfx))"
    r"(?:$|[/\\])",
    re.IGNORECASE,
)


def _clip(text, limit):
    """Trim ``text`` to at most ``limit`` characters, marking the cut with ``...``."""
    raw = "" if text is None else str(text)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return raw
    if limit <= 0:
        return ""
    if len(raw) <= limit:
        return raw
    if limit <= 3:
        return raw[:limit]
    return raw[: limit - 3].rstrip() + "..."


def _is_secret_target(text) -> bool:
    """True when a path (or any part of it) names a protected secret file."""
    if not isinstance(text, str) or not text.strip():
        return False
    if _FALLBACK_SECRET_FILE_RE.search(text):
        return True
    try:
        # Lazy: server.py imports this module, so we must not import it back at load.
        import permissions
    except Exception:
        return False
    try:
        return bool(permissions.is_protected_secret_target(text))
    except Exception:
        return False


def _is_safe_context_file(path) -> bool:
    """True when ``path`` is a regular file that may be read into a prompt.

    Both the raw string and its resolved target are checked, so a symlink that
    points at ``.env`` (or any other protected secret) is refused rather than
    followed. Callers pass this guard's result straight to :func:`_read_text_bounded`.
    """
    try:
        raw = str(path)
        resolved = pathlib.Path(path).resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return False
    if not raw.strip():
        return False
    if _is_secret_target(raw) or _is_secret_target(str(resolved)):
        return False
    try:
        return resolved.is_file()
    except OSError:
        return False


def _read_text_bounded(path, max_bytes=_CONTEXT_READ_MAX_BYTES) -> str:
    """Read at most ``max_bytes`` of UTF-8 text from a guarded, non-secret file.

    Returns ``""`` for anything the secret guard rejects, for an unreadable file,
    and for a decode that fails outright. NUL bytes are stripped: they are legal in
    files but rejected by the subprocess layer when the text reaches a prompt.
    """
    if not _is_safe_context_file(path):
        return ""
    try:
        target = pathlib.Path(path).resolve()
        with open(target, "rb") as handle:
            raw = handle.read(max(0, int(max_bytes)))
    except (OSError, RuntimeError, ValueError, TypeError):
        return ""
    try:
        return raw.decode("utf-8", errors="replace").replace("\x00", "")
    except Exception:
        return ""


def _read_role_summary(cwd_path):
    """One compact line from ``role.local.md`` at the repo root or under ``.claude``."""
    if cwd_path is None:
        return ""
    for relative in ("role.local.md", os.path.join(".claude", "role.local.md")):
        try:
            text = _read_text_bounded(cwd_path / relative)
        except (OSError, ValueError, TypeError):
            continue
        if not text.strip():
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            return _clip(" ".join(lines), _CONTEXT_ROLE_MAX_CHARS)
    return ""


def _read_standing_rules_summary(memory_dir=None, *, max_chars=_CONTEXT_RULES_MAX_CHARS) -> str:
    """Compact excerpt of the user-local standing rules ledger, or ``""``.

    Blends ``RULES.md`` with the standing preferences in ``USER.md`` via
    :func:`memory_store.extract_rules_excerpt_from_texts`. Both reads go through
    :func:`_read_text_bounded`, which already refuses secret files (``.env``,
    credentials, and symlinks to them) and caps the read size. Fail-open: a
    missing directory, unreadable files or an unavailable module simply drop
    the section.
    """
    try:
        # Lazy: server.py imports this module, so we must not import it back at load.
        import memory_store
        if memory_dir is not None and str(memory_dir).strip():
            mem_dir = pathlib.Path(str(memory_dir))
        else:
            mem_dir = memory_store.default_memory_dir()
        if not mem_dir.is_dir():
            return ""
        rules_text = _read_text_bounded(mem_dir / "RULES.md")
        user_text = _read_text_bounded(mem_dir / "USER.md")
        if not rules_text.strip() and not user_text.strip():
            return ""
        excerpt = memory_store.extract_rules_excerpt_from_texts(
            rules_text, user_text, max_chars=max_chars
        )
        return str(excerpt or "").strip()
    except Exception:
        return ""


def _probe_unread_inbox_count(srv, project_id):
    """Best-effort unread Project Inbox count, or ``None`` when it cannot be read."""
    bridge_module = getattr(srv, "_bridge", None) if srv is not None else None
    if bridge_module is None:
        try:
            import bridge as bridge_module  # lazy, same reason as _is_secret_target
        except Exception:
            return None
    try:
        return int(bridge_module.unread_inbox_count(project_id))
    except Exception:
        return None


def _format_pr_summary_safe(binding):
    """``pr_monitor.format_pr_summary`` when importable, else a minimal inline form."""
    try:
        import pr_monitor  # lazy: pr_monitor is an optional sibling module

        summary = pr_monitor.format_pr_summary(binding)
        if summary:
            return str(summary)
    except Exception:
        pass
    repo = str(binding.get("repo") or "").strip()
    if not repo:
        return ""
    return "%s#%s [CI: %s]" % (repo, binding.get("pr_number"), str(binding.get("ci_state") or "unknown"))


def _probe_pr_binding(srv, thread_id):
    """Ask the server's PR monitor for this thread's binding; never raises."""
    if srv is None or not thread_id:
        return None
    try:
        get_pr_monitor = getattr(srv, "_get_pr_monitor", None)
        if not callable(get_pr_monitor):
            return None
        return get_pr_monitor().get_binding(thread_id)
    except Exception:
        return None


def _probe_project_dict(srv, project_id):
    """The project record for ``project_id``, or ``{}`` when unavailable."""
    if srv is None or not project_id:
        return {}
    try:
        projects_module = getattr(srv, "_projects", None)
        if projects_module is None:
            return {}
        project = projects_module.get_project(project_id)
        return project if isinstance(project, dict) else {}
    except Exception:
        return {}


def _is_within_context_fence(path, roots, project=None, cwd_path=None) -> bool:
    """True when ``path`` resolves inside ``roots`` or the project's read fence."""
    try:
        resolved = pathlib.Path(path).resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return False
    for root in roots or ():
        try:
            resolved.relative_to(pathlib.Path(root).resolve())
            return True
        except (OSError, RuntimeError, ValueError, TypeError):
            continue
    if isinstance(project, dict) and (project.get("root_cwd") or project.get("cwd")):
        try:
            import permissions
            fence = permissions.evaluate_project_path_fence(
                project,
                str(resolved),
                is_write=False,
                cwd=str(cwd_path) if cwd_path is not None else None,
            )
            return bool(fence.get("allowed"))
        except Exception:
            return False
    return False


def _pick_context_file(cwd_path, project, cfg_key, candidates):
    """First safe file: configured path first, then the well-known candidates.

    A configured relative path is resolved against the thread's cwd and the
    project root; both configured and candidate paths must resolve inside the
    cwd / project read fence and pass the secret-file guard.
    """
    roots = []
    if cwd_path is not None:
        roots.append(cwd_path)
    root_cwd = str((project or {}).get("root_cwd") or "").strip()
    if root_cwd:
        try:
            roots.append(pathlib.Path(root_cwd))
        except (OSError, ValueError, TypeError):
            pass

    configured = str((project or {}).get(cfg_key) or "").strip()
    if configured:
        try:
            configured_path = pathlib.Path(configured)
            if configured_path.is_absolute():
                if _is_safe_context_file(configured_path) and _is_within_context_fence(
                    configured_path, roots, project=project, cwd_path=cwd_path
                ):
                    return configured_path
            else:
                for root in roots:
                    cand = root / configured_path
                    if _is_safe_context_file(cand) and _is_within_context_fence(
                        cand, roots, project=project, cwd_path=cwd_path
                    ):
                        return cand
        except (OSError, ValueError, TypeError):
            pass

    for root in roots:
        for relative in candidates or ():
            try:
                candidate = root / relative
            except (OSError, ValueError, TypeError):
                continue
            if _is_safe_context_file(candidate) and _is_within_context_fence(
                candidate, roots, project=project, cwd_path=cwd_path
            ):
                return candidate
    return None


def _tail_lines(path, *, max_chars=_CONTEXT_TAIL_MAX_CHARS, lines=_CONTEXT_TAIL_LINES):
    """Last few non-empty lines of a guarded file, clipped to ``max_chars``."""
    if path is None:
        return ""
    text = _read_text_bounded(path)
    if not text.strip():
        return ""
    tail = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not tail:
        return ""
    try:
        count = max(1, int(lines))
    except (TypeError, ValueError):
        count = _CONTEXT_TAIL_LINES
    return _clip("\n".join(tail[-count:]), max_chars)


def _resolve_cwd_path(cwd):
    """The ``cwd`` as a ``pathlib.Path`` when it is an existing directory.

    Returns ``None`` for an empty/blank cwd, a non-existent path, or anything
    the filesystem refuses (``OSError``/``ValueError``/``TypeError``). Pure
    fail-open: callers treat ``None`` as "no cwd-scoped probes available".
    """
    try:
        if cwd and str(cwd).strip():
            candidate = pathlib.Path(str(cwd))
            if candidate.is_dir():
                return candidate
    except (OSError, ValueError, TypeError):
        pass
    return None


def _session_context_injection_disabled(srv) -> bool:
    """True only when the server config explicitly disables context injection.

    ``session_context_injection_enabled`` defaults to ``True``; anything other
    than a literal ``False`` (a missing config, a raising probe, a non-dict)
    leaves injection enabled.
    """
    if srv is None:
        return False
    try:
        cfg = srv._read_wolfeden_config()
        if isinstance(cfg, dict) and cfg.get("session_context_injection_enabled", True) is False:
            return True
    except Exception:
        pass
    return False


def build_session_start_context(
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    srv=None,
    pr_binding=None,
    unread_inbox_count=None,
    max_chars=SESSION_CONTEXT_MAX_CHARS,
    enabled=True,
    memory_dir=None,
    include_init_reminder=True,
) -> str:
    """Small read-only snapshot of a shift's situation, for its first prompt.

    A fresh shift starts from a zero-token handoff brief, so a few facts are
    re-injected: the shared session-init reminder (wp-4y0.46: source-index
    first + init rules, as the FIRST section so it survives the over-budget
    trim), the repo's role summary, a compact excerpt of the user-local
    standing rules ledger (``RULES.md`` plus standing preferences from
    ``USER.md``, overridable via ``memory_dir``), how much Project Inbox mail is
    waiting, the PR bound to the retired shift, and the tail of the broadcast log
    and merge queue. Every probe is wrapped, so this is fail-open: a missing
    file, an unreadable config or a broken optional module simply drops that
    section. ``include_init_reminder=False`` omits the reminder (used when the
    prompt already carries one — see :func:`inject_session_start_context`).

    Returns ``""`` when injection is disabled or nothing could be gathered
    (with the reminder omitted, the only case left is a fully empty snapshot),
    and the body never exceeds ``max_chars`` (clamped to at least 120).
    """
    if not enabled:
        return ""
    try:
        limit = max(120, int(max_chars))
    except (TypeError, ValueError):
        limit = SESSION_CONTEXT_MAX_CHARS

    if _session_context_injection_disabled(srv):
        return ""

    cwd_path = _resolve_cwd_path(cwd)

    sections = []

    # wp-4y0.46: the shared concise session-init reminder (source-index first +
    # init rules) rides as the FIRST section so it survives the over-budget
    # body trim below. One bounded wording, never a full rule dump.
    if include_init_reminder and _prompt_reminders is not None:
        try:
            sections.append(_prompt_reminders.session_init_reminder())
        except Exception:
            pass

    try:
        role_summary = _read_role_summary(cwd_path)
    except Exception:
        role_summary = ""
    if role_summary:
        sections.append("Role (role.local.md): %s" % role_summary)

    try:
        rules_summary = _read_standing_rules_summary(memory_dir=memory_dir)
    except Exception:
        rules_summary = ""
    if rules_summary:
        sections.append("Standing Rules (User-Local):\n%s" % rules_summary)

    count = None
    if unread_inbox_count is not None:
        try:
            count = int(unread_inbox_count)
        except (TypeError, ValueError):
            count = None
    elif project_id:
        count = _probe_unread_inbox_count(srv, project_id)
    if count is not None and count > 0:
        sections.append("Project Inbox (%s): %d unread memo(s)" % (project_id, count))

    binding = pr_binding
    if binding is None:
        binding = _probe_pr_binding(srv, thread_id)
    if (
        isinstance(binding, dict)
        and binding.get("repo")
        and binding.get("pr_number")
        and binding.get("active", True)
    ):
        summary = _format_pr_summary_safe(binding)
        if summary:
            sections.append("Bound PR: %s" % summary)

    project = {}
    if project_id:
        project = _probe_project_dict(srv, project_id)
    try:
        broadcast_tail = _tail_lines(
            _pick_context_file(cwd_path, project, "broadcast_log_path", BROADCAST_LOG_CANDIDATES)
        )
    except Exception:
        broadcast_tail = ""
    if broadcast_tail:
        sections.append("Broadcast log (tail):\n%s" % broadcast_tail)
    try:
        merge_queue_tail = _tail_lines(
            _pick_context_file(cwd_path, project, "merge_queue_path", MERGE_QUEUE_CANDIDATES)
        )
    except Exception:
        merge_queue_tail = ""
    if merge_queue_tail:
        sections.append("Merge queue (tail):\n%s" % merge_queue_tail)

    if not sections:
        return ""

    prefix = "[Session Context]\n"
    suffix = "\n[/Session Context]"
    body = "\n".join(sections)
    out = prefix + body + suffix
    if len(out) <= limit:
        return out

    # Over budget: clip the inner body only, keeping the frame intact so a caller
    # (and ``inject_session_start_context``) can always recognise the block.
    room = limit - len(prefix) - len(suffix)
    if room < 3:
        out = prefix + suffix
        return out[:limit]
    trimmed = body[: room - 3].rstrip() + "..."
    if len(trimmed) > room:
        trimmed = trimmed[:room]
    return prefix + trimmed + suffix


def inject_session_start_context(prompt_text, **kwargs) -> str:
    """Prefix a prompt with the session-start context block, at most once."""
    base = "" if prompt_text is None else str(prompt_text)
    if "[Session Context]" in base:
        return base
    # wp-4y0.46: a prompt that already carries the shared init reminder (the
    # Pack failover wake note does) must not receive a second copy inside the
    # context block.
    if _prompt_reminders is not None and _prompt_reminders.REMINDER_MARKER in base:
        kwargs = dict(kwargs)
        kwargs.setdefault("include_init_reminder", False)
    try:
        header = build_session_start_context(**kwargs)
    except Exception:
        header = ""
    if not header:
        return base
    if not base:
        return header
    return "%s\n\n%s" % (header, base)


# --- rotation bootstrap contract integration (wp-4y0.48 PR2a) -------------------


def _collect_rotation_live_snapshot(srv, project_id, cwd, thread_id, ledger_path=None):
    """Fail-open read-only SCOPED durable snapshot for one rotation.

    Delegates to ``task_ledger.collect_scoped_durable_snapshot`` -- the
    trusted-identity gathering the rotation anchor and manifest share, so the
    rotation never parses rendered anchor text and never duplicates the ledger
    probes. Unlike the legacy gathering it fails closed on missing trusted
    identity (no project AND no thread), never carries projectless
    cwd-derived bead/inbox ids, and lifts the arbitrary record cap. Returns
    ``{}`` when the ledger module is unavailable or gathering raises; callers
    then simply render no ids (the contract stays fail-closed on empty
    collections).
    """
    try:
        import task_ledger
        return task_ledger.collect_scoped_durable_snapshot(
            srv=srv,
            project_id=str(project_id or "").strip(),
            cwd=str(cwd or "").strip(),
            thread_id=str(thread_id or "").strip(),
            ledger_path=ledger_path,
        )
    except Exception:
        return {}


def _rotation_decision_records(*, project_id, thread_id, role, ledger_path=None):
    """Read-only wp-36c.8 producer call with the rotation's trusted identity.

    The session dict states exactly what the rotation already knows from
    trusted meta: the resolved project, the old canonical thread id (so the
    fresh shift inherits this seat's pending decisions) and the seat role.
    Nothing is ever guessed from prompt or task text. The producer itself is
    fail-closed on incomplete identity -- a projectless Den Lead seat simply
    yields no records -- so a malformed state here returns ``[]``.
    """
    try:
        import task_ledger
        session = {
            "project_id": str(project_id or "").strip(),
            "thread_id": str(thread_id or "").strip(),
            "role": str(role or "").strip(),
        }
        return task_ledger.collect_pending_decisions(session, path=ledger_path)
    except Exception:
        return []


def _durable_ids_from_snapshot(open_beads, open_commitments):
    """Pure: snapshot record lists -> ``(bead_ids, commitment_ids)``, no cap.

    Reads each record's ``id`` field only; non-dict entries and records
    without an id are skipped. The gathering is already scoped to the seat's
    trusted identity and the contract manifest validates, dedupes and sorts
    the ids downstream, so no arbitrary cap applies here: the approved
    manifest carries every scoped id (wp-4y0.48 PR2a follow-up -- the legacy
    50-id rendering cap silently dropped seeded ids).
    """

    def _ids(records):
        out = []
        if not isinstance(records, (list, tuple)):
            return out
        for rec in records:
            if not isinstance(rec, dict):
                continue
            rid = str(rec.get("id") or "").strip()
            if rid:
                out.append(rid)
        return out

    return _ids(open_beads), _ids(open_commitments)


def _scope_snapshot_commitments(records, *, project_id, thread_id):
    """Trusted-identity fence for one snapshot commitment list.

    Delegates to ``task_ledger.scope_durable_snapshot_commitments``: the
    manifest-generic list (no interactive decision records -- eligible scoped
    decisions ride only the producer) and the anchor-render list (plus legacy
    unscoped decisions from the trusted thread). Conflicting supplied records
    are dropped. Fail closed: when the ledger module is unavailable or the
    fence raises, no commitment id rides the manifest.
    """
    try:
        import task_ledger
        return task_ledger.scope_durable_snapshot_commitments(
            records,
            project_id=str(project_id or "").strip(),
            thread_id=str(thread_id or "").strip(),
        )
    except Exception:
        return [], []


def _scope_snapshot_beads(records, *, project_id):
    """Trusted-provenance fence for one snapshot bead list.

    Delegates to ``task_ledger.scope_durable_snapshot_beads``: a bead row
    rides the manifest or the anchor only when it states exactly the seat's
    trusted project id. The scoped gather stamps provenance at probe time;
    externally supplied rows that conflict with -- or state no -- trusted
    project are rejected. Fail closed: when the ledger module is unavailable
    or the fence raises, no bead id rides.
    """
    try:
        import task_ledger
        return task_ledger.scope_durable_snapshot_beads(
            records,
            project_id=str(project_id or "").strip(),
        )
    except Exception:
        return []


def _gather_rotation_context_facts(
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    srv=None,
    memory_dir=None,
    pr_binding=None,
    unread_inbox_count=None,
):
    """Fail-open gather of the rotation's optional-context facts.

    The same probes the legacy ``[Session Context]`` frame uses (role summary,
    standing rules, inbox count, bound PR, broadcast/merge-queue tails); each
    probe is individually wrapped, so a broken backend simply drops that fact.
    """
    cwd_path = _resolve_cwd_path(cwd)
    facts = {
        "role_summary": "",
        "rules_summary": "",
        "inbox_count": None,
        "pr_summary": "",
        "broadcast_tail": "",
        "merge_queue_tail": "",
    }
    try:
        facts["role_summary"] = _read_role_summary(cwd_path)
    except Exception:
        pass
    try:
        facts["rules_summary"] = _read_standing_rules_summary(memory_dir=memory_dir)
    except Exception:
        pass
    count = None
    if unread_inbox_count is not None:
        try:
            count = int(unread_inbox_count)
        except (TypeError, ValueError):
            count = None
    elif project_id:
        count = _probe_unread_inbox_count(srv, project_id)
    facts["inbox_count"] = count
    binding = pr_binding
    if binding is None:
        binding = _probe_pr_binding(srv, thread_id)
    if (
        isinstance(binding, dict)
        and binding.get("repo")
        and binding.get("pr_number")
        and binding.get("active", True)
    ):
        try:
            facts["pr_summary"] = _format_pr_summary_safe(binding)
        except Exception:
            facts["pr_summary"] = ""
    project = {}
    if project_id:
        project = _probe_project_dict(srv, project_id)
    try:
        facts["broadcast_tail"] = _tail_lines(
            _pick_context_file(cwd_path, project, "broadcast_log_path", BROADCAST_LOG_CANDIDATES)
        )
    except Exception:
        pass
    try:
        facts["merge_queue_tail"] = _tail_lines(
            _pick_context_file(cwd_path, project, "merge_queue_path", MERGE_QUEUE_CANDIDATES)
        )
    except Exception:
        pass
    return facts


def _rotation_optional_sections(facts):
    """Pure: gathered facts -> ordered named ``(name, text)`` sections.

    Priority order (first = highest): role summary, standing rules, bound PR,
    broadcast log tail, merge-queue tail -- the same sections and wording the
    legacy frame renders, so the 2800-char rotation budget trims the same
    facts the same way. A blank fact produces no section; the inbox count is
    not a section here -- it rides on the durable manifest instead.
    """
    sections = []
    role_summary = facts.get("role_summary") or ""
    if role_summary:
        sections.append(("role_summary", "Role (role.local.md): %s" % role_summary))
    rules_summary = facts.get("rules_summary") or ""
    if rules_summary:
        sections.append(("standing_rules", "Standing Rules (User-Local):\n%s" % rules_summary))
    pr_summary = facts.get("pr_summary") or ""
    if pr_summary:
        sections.append(("bound_pr", "Bound PR: %s" % pr_summary))
    broadcast_tail = facts.get("broadcast_tail") or ""
    if broadcast_tail:
        sections.append(("broadcast_log", "Broadcast log (tail):\n%s" % broadcast_tail))
    merge_queue_tail = facts.get("merge_queue_tail") or ""
    if merge_queue_tail:
        sections.append(("merge_queue", "Merge queue (tail):\n%s" % merge_queue_tail))
    return sections


def build_rotation_bootstrap_payload(
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    role=None,
    srv=None,
    pr_binding=None,
    unread_inbox_count=None,
    memory_dir=None,
    ledger_path=None,
    snapshot=None,
    max_chars=ROTATION_SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
    enabled=True,
):
    """Assemble the rotation's canonical bootstrap payload (wp-4y0.48 PR2a).

    The caller states the seat's trusted identity: the role from session
    meta, the resolved project id and the old canonical thread id. The
    durable manifest rides on the read-only scoped gathering --
    ``task_ledger.collect_scoped_durable_snapshot`` (beads/inbox/commitments)
    and the wp-36c.8 ``collect_pending_decisions`` producer (decision
    records, fenced by project + thread + role) -- and the optional named
    sections share the rotation's 2800-char budget. The critical sections
    (header, reminder, manifest, role checklist) always render in full.

    The manifest's generic commitment id list is fenced against the seat's
    trusted identity (:func:`_scope_snapshot_commitments`): interactive
    decision records never ride it -- an eligible scoped decision reaches the
    seat only through the producer -- and snapshot records whose stated
    identity conflicts with the trusted seat are dropped. Bead rows are held
    to the trusted internal snapshot contract
    (:func:`_scope_snapshot_beads`): the scoped gather stamps every row it
    returns with the project binding it probed under, and a supplied row
    that conflicts with -- or states no -- trusted project id is rejected.
    With neither a trusted project nor a trusted thread the consumer fails
    closed: no snapshot id rides the manifest at all. The ids themselves are
    uncapped.

    A pre-gathered ``snapshot`` (the dict from
    :func:`_collect_rotation_live_snapshot`) skips the snapshot gather so
    the rotation caller and the manifest share one set of ledger probes; a
    supplied snapshot is fenced the same way a gathered one is.

    Returns ``None`` when injection is disabled (``enabled=False`` or
    server config ``session_context_injection_enabled: false``) or the
    contract module is unavailable -- the caller then keeps the legacy
    ``[Session Context]`` frame.
    """
    if not enabled or _bootstrap_contract is None:
        return None
    if _session_context_injection_disabled(srv):
        return None
    if not isinstance(snapshot, dict):
        snapshot = _collect_rotation_live_snapshot(srv, project_id, cwd, thread_id, ledger_path=ledger_path)
    pid_s = str(project_id or "").strip()
    tid_s = str(thread_id or "").strip()
    if not pid_s and not tid_s:
        # Fail closed on missing trusted identity: no snapshot id rides the
        # manifest (the producer below fails closed the same way).
        bead_ids, commitment_ids = [], []
    else:
        generic_commitments, _anchor_commitments = _scope_snapshot_commitments(
            snapshot.get("open_commitments"), project_id=pid_s, thread_id=tid_s
        )
        # Beads ride only with trusted provenance: the scoped gather stamps
        # every row with the project binding it probed under, and a supplied
        # row that conflicts with -- or states no -- trusted project id is
        # rejected. The fence also fails closed without a trusted project id,
        # so a projectless seat never carries bead ids.
        raw_beads = _scope_snapshot_beads(snapshot.get("open_beads"), project_id=pid_s)
        bead_ids, commitment_ids = _durable_ids_from_snapshot(raw_beads, generic_commitments)
    decision_records = _rotation_decision_records(
        project_id=project_id, thread_id=thread_id, role=role, ledger_path=ledger_path
    )
    facts = _gather_rotation_context_facts(
        cwd=cwd,
        project_id=project_id,
        thread_id=thread_id,
        srv=srv,
        memory_dir=memory_dir,
        pr_binding=pr_binding,
        unread_inbox_count=unread_inbox_count,
    )
    try:
        return _bootstrap_contract.build_bootstrap_payload(
            role=role,
            project_id=project_id,
            bead_ids=bead_ids,
            commitment_ids=commitment_ids,
            decision_records=decision_records,
            inbox_count=facts.get("inbox_count"),
            optional_sections=_rotation_optional_sections(facts),
            max_chars=max_chars,
            include_reminder=include_reminder,
        )
    except Exception:
        return None


def inject_rotation_bootstrap_context(
    prompt_text,
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    role=None,
    srv=None,
    pr_binding=None,
    unread_inbox_count=None,
    memory_dir=None,
    ledger_path=None,
    snapshot=None,
    max_chars=ROTATION_SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
    enabled=True,
):
    """Prefix a rotation handoff brief with the canonical bootstrap block, at most once.

    wp-4y0.48 PR2a: the rotation counterpart of :func:`inject_session_start_context`.
    Idempotence mirrors the legacy frame: a prompt that already carries the
    contract block marker or the legacy ``[Session Context]`` frame is
    returned unchanged; a prompt that already carries the session-init
    reminder is built without a second copy. Disabled config, a missing
    contract module or an unexpected failure on the contract path all fall
    back to the legacy ``inject_session_start_context`` delivery, so the
    fresh shift's first prompt never regresses.
    """
    base = "" if prompt_text is None else str(prompt_text)
    if _bootstrap_contract is not None:
        if _bootstrap_contract.BLOCK_MARKER in base or "[Session Context]" in base:
            return base
        effective_reminder = include_reminder
        if effective_reminder and _bootstrap_contract.reminder_marker() in base:
            effective_reminder = False
        payload = build_rotation_bootstrap_payload(
            cwd=cwd,
            project_id=project_id,
            thread_id=thread_id,
            role=role,
            srv=srv,
            pr_binding=pr_binding,
            unread_inbox_count=unread_inbox_count,
            memory_dir=memory_dir,
            ledger_path=ledger_path,
            snapshot=snapshot,
            max_chars=max_chars,
            include_reminder=effective_reminder,
            enabled=enabled,
        )
        if payload is not None:
            try:
                return _bootstrap_contract.embed_bootstrap(base, payload=payload)
            except Exception:
                pass
    return inject_session_start_context(
        base,
        cwd=cwd,
        project_id=project_id,
        thread_id=thread_id,
        srv=srv,
        pr_binding=pr_binding,
        unread_inbox_count=unread_inbox_count,
        max_chars=max_chars,
        enabled=enabled,
        memory_dir=memory_dir,
        include_init_reminder=include_reminder,
    )


# --- fresh launch bootstrap contract integration (wp-4y0.48 PR2b B1) -----------


def build_launch_bootstrap_payload(
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    role=None,
    srv=None,
    pr_binding=None,
    unread_inbox_count=None,
    memory_dir=None,
    ledger_path=None,
    snapshot=None,
    max_chars=SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
    enabled=True,
):
    """Assemble a fresh launch seat's canonical bootstrap payload (wp-4y0.48 PR2b B1).

    A thin adapter over the identity-generic PR2a machinery
    (:func:`build_rotation_bootstrap_payload`): the caller states the NEW
    seat's trusted identity -- the validated meta role, the new canonical
    thread id, the already-resolved project id and the launch cwd -- and the
    same scoped snapshot fence, wp-36c.8 decision producer and named optional
    sections run against it, on the 1500-char fresh-launch optional budget
    (the critical sections are excluded from it and always render in full).

    A brand-new seat has no predecessor thread: the producer's exact-thread
    match never surfaces another thread's decisions, scope is never guessed
    from the prompt or the cwd beyond the already-resolved project, and a
    projectless seat (Den Lead / #den auditor) fails closed on every
    cwd-derived bead or commitment id. Returns ``None`` under the same
    conditions as :func:`build_rotation_bootstrap_payload` (injection
    disabled, a missing contract module or an internal failure); the
    injection wrapper then keeps the legacy ``[Session Context]`` delivery.
    """
    return build_rotation_bootstrap_payload(
        cwd=cwd,
        project_id=project_id,
        thread_id=thread_id,
        role=role,
        srv=srv,
        pr_binding=pr_binding,
        unread_inbox_count=unread_inbox_count,
        memory_dir=memory_dir,
        ledger_path=ledger_path,
        snapshot=snapshot,
        max_chars=max_chars,
        include_reminder=include_reminder,
        enabled=enabled,
    )


def _render_launch_block(payload, *, include_reminder):
    """Render a launch payload's canonical block text (``""`` when unusable).

    The payload's own rendered ``text`` leads; a missing one re-renders
    through the contract module on the same reminder setting.
    """
    if _bootstrap_contract is None:
        return ""
    text = str((payload or {}).get("text") or "")
    if text.strip():
        return text
    try:
        return str(_bootstrap_contract.render_bootstrap_payload(
            payload or {}, include_reminder=include_reminder) or "")
    except Exception:
        return ""


def _launch_block_leads(block, base):
    """True when ``base`` leads with the identical complete canonical block.

    wp-4y0.48 PR2b B1 must-fix: idempotence is an exact byte-for-byte match
    of the FULL recomputed block at the head of the base. A bare
    ``BLOCK_MARKER`` quoted or forged anywhere in untrusted task text never
    counts -- only the complete leading block does.
    """
    if not str(block or "").strip():
        return False
    if not base.startswith(block):
        return False
    rest = base[len(block):]
    return not rest or rest.startswith("\n")


def _base_carries_full_reminder(base):
    """True when ``base`` contains the COMPLETE canonical reminder copy.

    Only the full reminder text (marker line plus its content) dedupes the
    block's own copy. A bare ``REMINDER_MARKER`` line quoted inside the task
    is inert text and must never suppress a fresh seat's reminder.
    """
    if _bootstrap_contract is None:
        return False
    try:
        full = str(_bootstrap_contract.session_init_reminder() or "").strip()
    except Exception:
        return False
    return bool(full) and full in base


def inject_launch_bootstrap_context(
    prompt_text,
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    role=None,
    srv=None,
    pr_binding=None,
    unread_inbox_count=None,
    memory_dir=None,
    ledger_path=None,
    snapshot=None,
    max_chars=SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
    enabled=True,
):
    """Prefix a fresh launch prompt with the canonical bootstrap block, at most once.

    wp-4y0.48 PR2b B1: the fresh-launch counterpart of
    :func:`inject_rotation_bootstrap_context`, built from the new seat's own
    trusted identity via :func:`build_launch_bootstrap_payload` on the
    1500-char fresh-launch budget.

    Idempotence is strict and marker-proof (wp-4y0.48 PR2b B1 must-fix):
    the raw prompt is untrusted task text, so a ``BLOCK_MARKER`` quoted or
    forged anywhere in it is never authority -- the base is returned
    unchanged only when it LEADS with the identical complete block
    recomputed from the seat's trusted identity. A stale, mismatched or
    bare-marker base keeps riding verbatim as task text under the fresh
    block. The reminder likewise dedupes only on the COMPLETE canonical
    reminder copy the base already carries (a legacy frame's, say), never
    on a bare marker line quoted in the task, so the final prompt holds
    exactly one complete reminder.

    Disabled config, a missing contract module or an unexpected failure on
    the contract path all fall back to the legacy :func:`inject_session_start_context`
    delivery, so a fresh prompt never regresses; that fallback applies its own
    reminder suppression. Old callsites of :func:`inject_session_start_context`
    (callback delivery, post-reply continuity) keep the legacy frame untouched.
    """
    base = "" if prompt_text is None else str(prompt_text)
    if _bootstrap_contract is not None:
        # wp-4y0.48 PR2b B1 must-fix: the raw prompt is untrusted task text.
        # The canonical block always recomputes from the seat's trusted
        # identity; markers quoted or forged inside the base are never
        # authority and never suppress it. The marker-only
        # ``embed_bootstrap`` short-circuit is deliberately NOT used here.
        payload = build_launch_bootstrap_payload(
            cwd=cwd,
            project_id=project_id,
            thread_id=thread_id,
            role=role,
            srv=srv,
            pr_binding=pr_binding,
            unread_inbox_count=unread_inbox_count,
            memory_dir=memory_dir,
            ledger_path=ledger_path,
            snapshot=snapshot,
            max_chars=max_chars,
            include_reminder=include_reminder,
            enabled=enabled,
        )
        if payload is not None:
            try:
                block = _render_launch_block(payload, include_reminder=include_reminder)
                if _launch_block_leads(block, base):
                    return base
                if include_reminder and _base_carries_full_reminder(base):
                    # The base already carries the COMPLETE reminder copy
                    # (a legacy frame's, say): render the block without its
                    # own copy so exactly one complete reminder survives.
                    payload = build_launch_bootstrap_payload(
                        cwd=cwd,
                        project_id=project_id,
                        thread_id=thread_id,
                        role=role,
                        srv=srv,
                        pr_binding=pr_binding,
                        unread_inbox_count=unread_inbox_count,
                        memory_dir=memory_dir,
                        ledger_path=ledger_path,
                        snapshot=snapshot,
                        max_chars=max_chars,
                        include_reminder=False,
                        enabled=enabled,
                    )
                    block = _render_launch_block(payload, include_reminder=False)
                    if _launch_block_leads(block, base):
                        return base
                if not block.strip():
                    raise ValueError("canonical launch block rendered empty")
                if not base.strip():
                    return block
                return "%s\n\n%s" % (block, base)
            except Exception:
                pass
    return inject_session_start_context(
        base,
        cwd=cwd,
        project_id=project_id,
        thread_id=thread_id,
        srv=srv,
        pr_binding=pr_binding,
        unread_inbox_count=unread_inbox_count,
        max_chars=max_chars,
        enabled=enabled,
        memory_dir=memory_dir,
    )


# --- takeover/failover/failback bootstrap integration (wp-4y0.48 PR2b B3) -------


def _note_failover_diagnostic(diagnostics, reason, **extra):
    """Append one B3 takeover-bootstrap diagnostic to a caller-supplied list.

    The list is an optional out-parameter; entries carry the PR2a
    handoff-diagnostics shape (``{"stage": "failover_bootstrap", "reason": ...}``).
    The production hook omits it inside the strict server line budget, so an
    ACTUAL build/render failure there also emits a bounded, content-free
    diagnostic event via :func:`_report_failover_bootstrap_failure` and is
    never silent, while ordinary opt-outs stay quiet. Never raises.
    """
    if not isinstance(diagnostics, list):
        return
    entry = {"stage": "failover_bootstrap", "reason": str(reason)}
    entry.update(extra)
    try:
        diagnostics.append(entry)
    except Exception:
        pass


# B3 production failure reporting: the production hook (_spawn_failover_takeover)
# cannot pass a diagnostics list inside the strict server line budget, so an
# ACTUAL build/render failure must still leave a bounded, observable trace. The
# trace reuses the existing runs-directory event style -- one JSON line in the
# successor's own ``<run_id>.events.jsonl`` via :func:`_append_event`, the same
# sink the rotation events ride -- under a per-process cap.
_FAILOVER_BOOTSTRAP_EVENT_CAP = 10
_failover_bootstrap_events_emitted = 0
_failover_bootstrap_events_lock = threading.Lock()


def _report_failover_bootstrap_failure(reason, *, srv=None, thread_id=None, error_type=""):
    """Emit at most one bounded, content-free diagnostic event for an actual B3 failure.

    Deliberate constraints (wp-4y0.48 PR2b B3 owner review):

    - Only ACTUAL build/render failures report. The ordinary config opt-out
      (``injection_disabled``) and the ``contract_module_unavailable``
      environment state stay silent -- no noise on healthy paths.
    - The event payload carries no prompt, thread, project, cwd or role
      content: only fixed reason codes, a truncated exception class name, a
      timestamp and the delivery guarantee flag.
    - Bounded per process (``_FAILOVER_BOOTSTRAP_EVENT_CAP``) so a failover
      storm cannot flood the runs directory.
    - Never raises and never blocks delivery: a missing, malformed or
      unwritable run log still leaves the caller's base prompt untouched.
    """
    global _failover_bootstrap_events_emitted
    try:
        run_id = str(thread_id or "")
        if not run_id.startswith("harness:"):
            return
        run_id = run_id[len("harness:"):]
        if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
            return
        runs_dir = getattr(srv, "RUNS_DIR", None) if srv is not None else None
        if not runs_dir:
            return
        with _failover_bootstrap_events_lock:
            if _failover_bootstrap_events_emitted >= _FAILOVER_BOOTSTRAP_EVENT_CAP:
                return
            _failover_bootstrap_events_emitted += 1
        event = {
            "type": "harness_failover_bootstrap",
            "direction": "diagnostic",
            "timestamp": _iso_now(),
            "reason": str(reason or "block_render_failed")[:64],
            "prompt_delivered_unchanged": True,
        }
        if error_type:
            event["error_type"] = str(error_type)[:64]
        _append_event(pathlib.Path(str(runs_dir)) / ("%s.events.jsonl" % run_id), event)
    except Exception:
        pass


def inject_failover_takeover_context(
    prompt_text,
    *,
    cwd=None,
    project_id=None,
    thread_id=None,
    role=None,
    srv=None,
    diagnostics=None,
    memory_dir=None,
    ledger_path=None,
    snapshot=None,
    max_chars=SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
    enabled=True,
):
    """Prefix a failover takeover prompt with the canonical bootstrap block, at most once.

    wp-4y0.48 PR2b B3: the takeover/failover/failback counterpart of
    :func:`inject_launch_bootstrap_context`. A takeover seat is a FRESH seat on
    a brand-new thread, so the payload reuses the B1 fresh-launch adapter
    (:func:`build_launch_bootstrap_payload`, 1500-char fresh-launch budget) and
    the B1 marker-proof idempotence helpers verbatim. The caller binds the
    successor's OWN trusted identity -- the new ``harness:<run_id>`` thread id
    and the already-resolved ``project_id`` (``None`` for a projectless Den
    Lead / global pack-failover seat); nothing is inferred from the prompt, the
    cwd or any global project state, and the producer's exact-thread fence can
    never surface another thread's or project's decisions.

    Failure semantics differ from B1 on purpose: the failover prompts never
    carried the legacy ``[Session Context]`` frame, so there is nothing to fall
    back to. A disabled config, a missing contract module or an internal
    failure returns the base BYTE-FOR-BYTE -- the safe ordinary handoff -- and
    records a ``failover_bootstrap`` diagnostic on the optional ``diagnostics``
    out-param list. On the internal-failure path only, a bounded,
    content-free diagnostic event also rides the successor's own run log via
    :func:`_report_failover_bootstrap_failure`, so the production hook -- which
    passes no list inside the server line budget -- is never silent; ordinary
    opt-outs emit nothing. The reminder dedupes exactly as in B1: only the
    COMPLETE canonical reminder copy already present in the base suppresses the
    block's own copy, so a takeover handoff that appends the shared reminder
    (wp-4y0.46) ends with exactly one complete reminder.
    """
    base = "" if prompt_text is None else str(prompt_text)
    if _bootstrap_contract is None:
        _note_failover_diagnostic(diagnostics, "contract_module_unavailable")
        return base
    try:
        payload = build_launch_bootstrap_payload(
            cwd=cwd,
            project_id=project_id,
            thread_id=thread_id,
            role=role,
            srv=srv,
            memory_dir=memory_dir,
            ledger_path=ledger_path,
            snapshot=snapshot,
            max_chars=max_chars,
            include_reminder=include_reminder,
            enabled=enabled,
        )
        if payload is None:
            _note_failover_diagnostic(diagnostics, "injection_disabled")
            return base
        block = _render_launch_block(payload, include_reminder=include_reminder)
        if _launch_block_leads(block, base):
            return base
        if include_reminder and _base_carries_full_reminder(base):
            # The base already carries the COMPLETE reminder copy (the
            # wp-4y0.46 project-failover handoff appends it): render the block
            # without its own copy so exactly one complete reminder survives.
            payload = build_launch_bootstrap_payload(
                cwd=cwd,
                project_id=project_id,
                thread_id=thread_id,
                role=role,
                srv=srv,
                memory_dir=memory_dir,
                ledger_path=ledger_path,
                snapshot=snapshot,
                max_chars=max_chars,
                include_reminder=False,
                enabled=enabled,
            )
            block = _render_launch_block(payload, include_reminder=False)
            if _launch_block_leads(block, base):
                return base
        for omission in (payload or {}).get("omissions") or []:
            _note_failover_diagnostic(diagnostics, "payload_omission", omission=omission)
        if not block.strip():
            raise ValueError("canonical takeover block rendered empty")
        if not base.strip():
            return block
        return "%s\n\n%s" % (block, base)
    except Exception as exc:
        _note_failover_diagnostic(diagnostics, "block_render_failed")
        # The production hook passes no diagnostics list inside the line
        # budget: leave a bounded, content-free production trace so an actual
        # failure is never silent. Reporting can never block delivery.
        _report_failover_bootstrap_failure(
            "block_render_failed", srv=srv, thread_id=thread_id,
            error_type=type(exc).__name__,
        )
        return base


# --- in-place clear continuity (wp-4y0.48 PR2b B2) ------------------------------

# A cleared seat keeps its thread identity, so the next real user turn must not
# rediscover the seat as a cold stranger -- nor resurrect what /clear destroyed.
# The in-place clear persists a marker-led operational handoff (never conversation
# text, never ids) into the existing ``pending_compaction_summary`` slot, so the
# delivery machinery that already consumes that slot (fresh session id, no
# provider resume, clear-on-accepted-dispatch, brief preserved on failure) applies
# unchanged. The durable continuity -- scoped manifest, critical checklist, rules
# and bounded context -- is REBUILT at consumption from the seat's trusted meta
# identity (same canonical thread, project and role), through the strict B1
# launcher semantics: a marker quoted or forged in caller text is inert task text
# and never suppresses or duplicates the canonical block.

CLEAR_HANDOFF_MARKER = "[Clear Handoff]"

_CLEAR_HANDOFF_NOTE = (
    "Operational handoff only: the prior conversation, provider IDs and any "
    "earlier summary are not restored; durable state is rebuilt from this "
    "session's trusted identity."
)

# Framing templates for the pending-brief user-turn prompt. The rotated and
# compacted copies are the exact wording the post-reply hook has always sent;
# only the clear case is new.
_ROTATED_FRAME = (
    "This is a fresh shift automatically rotated from your previous session to stay within context limits. "
    "Continue seamlessly using the handoff summary below.\n\n%s\n\nUser message:\n%s"
)

_COMPACTED_FRAME = (
    "This conversation was compacted in place to stay within context limits. "
    "Continue seamlessly using the summary below.\n\n%s\n\nUser message:\n%s"
)

_CLEAR_FRAME = (
    "This session was cleared in place. Continue with the operational handoff "
    "below and the user's new message.\n\n%s\n\nUser message:\n%s"
)

_CLEAR_FRAME_NO_HANDOFF = (
    "This session was cleared in place. Continue with the user's new message.\n\nUser message:\n%s"
)


def build_clear_handoff_brief():
    """Build the trusted, conversation-free handoff an in-place clear persists.

    Pure and probe-free -- safe under the session meta lock. The brief leads
    with :data:`CLEAR_HANDOFF_MARKER` so the consuming hook recognises it as
    the trusted clear handoff rather than a compaction summary (which always
    leads with its fixed ``# Compacted Context`` heading) or a rotation brief
    (which leads with the canonical block or the legacy frame). It carries one
    honest operational line and nothing else: no conversation text, no caller
    note, no provider ids. The durable manifest, checklist and bounded context
    are rebuilt from trusted identity at consumption, never persisted here.
    """
    return "%s\n%s" % (CLEAR_HANDOFF_MARKER, _CLEAR_HANDOFF_NOTE)


def is_clear_handoff_brief(pending_brief):
    """True when the persisted (server-written) brief leads with the clear marker.

    Detection reads the trusted meta slot only -- the leading line. Caller text
    (the user message) never reaches this check, and a forged marker mid-text
    is inert.
    """
    return str(pending_brief or "").startswith(CLEAR_HANDOFF_MARKER)


def clear_handoff_body(pending_brief):
    """The persisted brief minus its trusted marker line (``""`` when marker-only)."""
    text = str(pending_brief or "")
    if not text.startswith(CLEAR_HANDOFF_MARKER):
        return ""
    return text[len(CLEAR_HANDOFF_MARKER):].strip()


def compose_pending_turn_prompt(
    pending_brief,
    msg_body,
    *,
    rotated=False,
    role=None,
    cwd=None,
    project_id=None,
    thread_id=None,
    srv=None,
):
    """Compose the user-turn prompt for a persisted pending handoff (B2 hook).

    Three trusted persisted-brief kinds share one hook, each with its own
    framing and injector:

    * **rotated** (``rotated=True``): the existing fresh-shift framing plus the
      legacy :func:`inject_session_start_context` delivery -- the persisted
      rotation brief already leads with the canonical block, which is never
      duplicated;
    * **clear handoff** (brief leads with :data:`CLEAR_HANDOFF_MARKER`): the
      new cleared-seat framing plus :func:`inject_launch_bootstrap_context` --
      the canonical block is recomputed from the seat's trusted role/project/
      thread identity on the strict B1 semantics, so a forged block or
      reminder marker in the user message rides on as task text and never
      suppresses the contract;
    * **compaction summary** (anything else): the existing compacted-in-place
      framing plus the legacy delivery, unchanged.

    ``role`` is the seat's trusted meta role (for the clear case's critical
    checklist); ``pending_brief`` and ``msg_body`` stay exactly as persisted /
    as sent -- this function never edits either.
    """
    base = "" if msg_body is None else str(msg_body)
    brief = str(pending_brief or "")
    if rotated:
        return inject_session_start_context(
            _ROTATED_FRAME % (brief, base),
            cwd=cwd,
            project_id=project_id,
            thread_id=thread_id,
            srv=srv,
        )
    if is_clear_handoff_brief(brief):
        body = clear_handoff_body(brief)
        framed = (_CLEAR_FRAME % (body, base)) if body else (_CLEAR_FRAME_NO_HANDOFF % base)
        return inject_launch_bootstrap_context(
            framed,
            cwd=cwd,
            project_id=project_id,
            thread_id=thread_id,
            role=role,
            srv=srv,
        )
    return inject_session_start_context(
        _COMPACTED_FRAME % (brief, base),
        cwd=cwd,
        project_id=project_id,
        thread_id=thread_id,
        srv=srv,
    )


# --- Pulse auto-resume wake bootstrap integration (wp-4y0.48 PR2b B4) ----------


def _note_pulse_resume_diagnostic(diagnostics, reason, **extra):
    """Append one B4 pulse-resume bootstrap diagnostic to a caller-supplied list.

    The list is an optional out-parameter; entries carry the PR2a
    handoff-diagnostics shape (``{"stage": "pulse_resume_bootstrap", "reason": ...}``).
    The production hook omits it inside the strict server line budget, so an
    ACTUAL omission or failure there also emits a bounded, content-free
    diagnostic event via :func:`_report_pulse_resume_bootstrap_diagnostic` and
    is never silent, while ordinary opt-outs stay quiet. Never raises.
    """
    if not isinstance(diagnostics, list):
        return
    entry = {"stage": "pulse_resume_bootstrap", "reason": str(reason)}
    entry.update(extra)
    try:
        diagnostics.append(entry)
    except Exception:
        pass


# B4 production diagnostics: the production hook (_wake_pulse_auto_resume_thread)
# cannot pass a diagnostics list inside the strict server line budget, so a stale,
# ambiguous or mismatched binding must still leave a bounded, observable trace.
# The trace reuses the existing runs-directory event style -- one JSON line in the
# woken thread's own ``<run_id>.events.jsonl`` via :func:`_append_event`, the same
# sink the rotation and B3 failover events ride -- under a per-process cap
# independent of B3's, so a boot storm of stale resume entries cannot flood it.
_PULSE_RESUME_BOOTSTRAP_EVENT_CAP = 10
_pulse_resume_bootstrap_events_emitted = 0
_pulse_resume_bootstrap_events_lock = threading.Lock()


def _report_pulse_resume_bootstrap_diagnostic(reason, *, srv=None, thread_id=None, error_type=""):
    """Emit at most one bounded, content-free diagnostic event for an actual B4 omission/failure.

    Deliberate constraints (mirroring the wp-4y0.48 PR2b B3 owner review):

    - Only ACTUAL omissions/failures report: stale, ambiguous or mismatched
      session bindings, a failed session probe and build/render errors. The
      ordinary config opt-out (``injection_disabled``), the
      ``contract_module_unavailable`` environment state and a degenerate
      legacy entry that states no identity at all (``session_binding_unbound``
      -- the pre-B4 manifest shape, still an ordinary wake) stay silent: no
      noise on healthy paths.
    - The event payload carries no prompt, thread, project, cwd or role
      content: only fixed reason codes, a truncated exception class name, a
      timestamp and the delivery guarantee flag.
    - Bounded per process (``_PULSE_RESUME_BOOTSTRAP_EVENT_CAP``).
    - Never raises and never blocks delivery: the woken thread receives the
      ordinary reminder-carrying wake message whether or not the run log is
      writable.
    """
    global _pulse_resume_bootstrap_events_emitted
    try:
        run_id = str(thread_id or "")
        if not run_id.startswith("harness:"):
            return
        run_id = run_id[len("harness:"):]
        if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
            return
        runs_dir = getattr(srv, "RUNS_DIR", None) if srv is not None else None
        if not runs_dir:
            return
        with _pulse_resume_bootstrap_events_lock:
            if _pulse_resume_bootstrap_events_emitted >= _PULSE_RESUME_BOOTSTRAP_EVENT_CAP:
                return
            _pulse_resume_bootstrap_events_emitted += 1
        event = {
            "type": "harness_pulse_resume_bootstrap",
            "direction": "diagnostic",
            "timestamp": _iso_now(),
            "reason": str(reason or "block_render_failed")[:64],
            "prompt_delivered_unchanged": True,
        }
        if error_type:
            event["error_type"] = str(error_type)[:64]
        _append_event(pathlib.Path(str(runs_dir)) / ("%s.events.jsonl" % run_id), event)
    except Exception:
        pass


def _normalize_binding_role(raw):
    """Stable lowercase spelling of a role for binding comparison (never raises)."""
    if _bootstrap_contract is not None:
        try:
            return str(_bootstrap_contract.normalize_role(raw) or "").strip()
        except Exception:
            pass
    return str(raw or "").strip().lower()


def _pulse_resume_reminder(base):
    """Append the shared wp-4y0.46 reminder with COMPLETE-COPY semantics.

    Every omission/failure path of the B4 injector returns through here, so the
    wake message always delivers exactly one complete reminder (B4 owner
    correction, reviewer F2). The pre-B4 inline delivery used
    ``prompt_reminders.with_session_init_reminder``, whose MARKER semantics
    treat ANY ``REMINDER_MARKER`` in the body as the reminder already present:
    a bare marker quoted in untrusted text -- an interrupted-run label, say --
    would suppress it entirely. The fallback now mirrors the bind path's rule
    (the B1 hardening principle): only the COMPLETE canonical reminder copy
    dedupes, and a bare marker is inert text -- the raw base rides verbatim
    with the full reminder appended after it.

    An ordinary base carrying no marker is byte-for-byte what the old delivery
    produced (the base rstripped, one blank line, the reminder); a base already
    holding the complete copy is returned unchanged. The contract module's own
    reminder copy stays the last resort, and a missing reminder leaves the base
    untouched. Never raises.
    """
    base = "" if base is None else str(base)
    full = ""
    try:
        if _prompt_reminders is not None:
            full = str(getattr(_prompt_reminders, "SESSION_INIT_REMINDER", "") or "")
    except Exception:
        full = ""
    if not full.strip():
        try:
            if _bootstrap_contract is not None:
                full = str(_bootstrap_contract.session_init_reminder() or "")
        except Exception:
            full = ""
    if not full.strip():
        return base
    if full.strip() in base:
        return base
    if not base.strip():
        return full
    return "%s\n\n%s" % (base.rstrip(), full)


def _resolve_pulse_resume_binding(entry, thread_id, srv, sessions=None):
    """Bind the wake's trusted manifest entry to the actual resolved session identity.

    Returns ``(binding, None)`` on a clean bind, else ``(None, reason_code)`` --
    the caller then safely omits the structured context and keeps the ordinary
    message. Binding rules (wp-4y0.48 PR2b B4):

    - ``thread_id`` must be the entry's own ``lead_thread_id`` (exact string;
      no alias guessing), and the resolved session rows must hold exactly one
      row for that canonical id. No row is a stale binding; duplicated rows are
      ambiguous.
    - ``role`` comes from the trusted manifest entry; when the row states one
      too, the two must agree after normalization -- a mismatch omits rather
      than picks a side. An entry stating no role and no project at all is a
      degenerate pre-B4 shape: nothing to bind, omit without probing.
    - ``project_id`` likewise: the entry's persisted project (``"den"`` being
      the Den Lead sentinel for a projectless seat) must agree with the row's
      / thread_projects resolution whenever either side states a real project.
      A conflict omits; one-sided statements bind on the stated side.
    - ``cwd`` comes strictly from the resolved row -- never guessed from the
      message body, the entry's project name or the server's own cwd.

    Never raises: a failed session probe surfaces as a ``sessions_probe_failed``
    omission, and a project-resolution failure degrades to the one-sided binding
    of what the manifest entry already states.
    """
    tid = str(thread_id or "").strip()
    if not tid or not isinstance(entry, dict):
        return None, "thread_binding_missing"
    if str(entry.get("lead_thread_id") or "").strip() != tid:
        return None, "thread_binding_mismatch"
    entry_role = _normalize_binding_role(entry.get("role"))
    entry_pid = str(entry.get("project_id") or "").strip()
    if not entry_role and not entry_pid:
        # Degenerate legacy entry: it states nothing beyond the thread id, so
        # there is no identity to bind against. Omit without probing sessions.
        return None, "session_binding_unbound"
    if sessions is None:
        try:
            sessions = srv._list_sessions()
        except Exception:
            return None, "sessions_probe_failed"
        if not isinstance(sessions, (list, tuple)):
            return None, "sessions_probe_failed"
    matches = [
        row for row in (sessions or ())
        if isinstance(row, dict) and str(row.get("id") or "").strip() == tid
    ]
    if not matches:
        return None, "session_not_found"
    if len(matches) > 1:
        return None, "ambiguous_session_binding"
    row = matches[0]
    row_role = _normalize_binding_role(row.get("role"))
    if entry_role and row_role and entry_role != row_role:
        return None, "role_binding_mismatch"
    role = entry_role or row_role
    if not role:
        # The entry states a project but no role, and the row states no role
        # either: ambiguous seat identity -- omit rather than guess.
        return None, "ambiguous_session_binding"
    try:
        resolved_pid = str(_resolve_project_id(srv, tid, [], row) or "").strip()
    except Exception:
        resolved_pid = ""
    if entry_pid == "den":
        # Den Lead sentinel: a projectless seat. A real resolved project would
        # contradict the sentinel's own binding, so that omits.
        if resolved_pid and resolved_pid != "den":
            return None, "project_binding_mismatch"
        project_id = None
    elif entry_pid:
        if resolved_pid and resolved_pid != entry_pid:
            return None, "project_binding_mismatch"
        project_id = entry_pid
    else:
        project_id = resolved_pid or None
    cwd = str(row.get("cwd") or "").strip() or None
    return {
        "thread_id": tid,
        "role": role,
        "project_id": project_id,
        "cwd": cwd,
    }, None


def inject_pulse_resume_bootstrap_context(
    prompt_text,
    *,
    entry=None,
    thread_id=None,
    srv=None,
    diagnostics=None,
    sessions=None,
    memory_dir=None,
    ledger_path=None,
    unread_inbox_count=None,
    snapshot=None,
    max_chars=SESSION_CONTEXT_MAX_CHARS,
    include_reminder=True,
    enabled=True,
):
    """Prefix a Pulse auto-resume wake message with the canonical bootstrap block, at most once.

    wp-4y0.48 PR2b B4: the Pulse-resume counterpart of
    :func:`inject_launch_bootstrap_context`. The woken thread is an EXISTING
    (interrupted) seat rather than a fresh launch, so the payload is bound from
    the trusted persisted auto-resume manifest ``entry`` cross-checked against
    the actual resolved session identity (:func:`_resolve_pulse_resume_binding`):
    the entry's ``lead_thread_id`` must be the wake target, its role and project
    must agree with the resolved row, and ``cwd`` comes strictly from the row.
    Nothing is inferred from the message body, the entry's project name or the
    server's own cwd, and the producer's exact-thread/exact-project fences can
    never surface another thread's or project's decisions. A stale, ambiguous or
    mismatched binding omits the structured context entirely -- with bounded
    diagnostics -- and keeps the ordinary wake message.

    Reminder ownership (wp-4y0.46 parity): EXACTLY ONE complete shared
    session-init reminder rides the returned message on every path. On the
    bind path the canonical block carries it, with the B1 dedupe applying when
    the base already carries the complete copy; on every omission/failure path
    :func:`_pulse_resume_reminder` appends the full reminder with COMPLETE-COPY
    semantics (B4 owner correction, reviewer F2): an ordinary base carrying no
    marker keeps the pre-B4 bytes exactly, and a bare ``REMINDER_MARKER``
    quoted in the task text (an interrupted-run label) is inert text that never
    suppresses the reminder. The header, reason and interrupted-run text of
    the wake message stay untouched -- this only ever PREPENDS the block.

    Ordinary opt-outs (disabled config, missing contract module, a degenerate
    legacy entry) stay silent, as in B3; actual omissions/failures record a
    ``pulse_resume_bootstrap`` diagnostic on the optional ``diagnostics``
    out-param list and -- because the production hook passes no list inside the
    server line budget -- also emit a bounded, content-free diagnostic event via
    :func:`_report_pulse_resume_bootstrap_diagnostic`. Never raises.
    """
    base = "" if prompt_text is None else str(prompt_text)
    if _bootstrap_contract is None:
        _note_pulse_resume_diagnostic(diagnostics, "contract_module_unavailable")
        return _pulse_resume_reminder(base)
    if not enabled or _session_context_injection_disabled(srv):
        _note_pulse_resume_diagnostic(diagnostics, "injection_disabled")
        return _pulse_resume_reminder(base)
    binding, reason = _resolve_pulse_resume_binding(entry, thread_id, srv, sessions=sessions)
    if binding is None:
        _note_pulse_resume_diagnostic(diagnostics, reason)
        if reason != "session_binding_unbound":
            # A degenerate legacy entry is an ordinary wake, not an anomaly;
            # everything else a binding omission deserves the bounded trace.
            _report_pulse_resume_bootstrap_diagnostic(reason, srv=srv, thread_id=thread_id)
        return _pulse_resume_reminder(base)
    try:
        payload = build_launch_bootstrap_payload(
            cwd=binding["cwd"],
            project_id=binding["project_id"],
            thread_id=binding["thread_id"],
            role=binding["role"],
            srv=srv,
            memory_dir=memory_dir,
            ledger_path=ledger_path,
            unread_inbox_count=unread_inbox_count,
            snapshot=snapshot,
            max_chars=max_chars,
            include_reminder=include_reminder,
            enabled=enabled,
        )
        if payload is None:
            _note_pulse_resume_diagnostic(diagnostics, "injection_disabled")
            return _pulse_resume_reminder(base)
        block = _render_launch_block(payload, include_reminder=include_reminder)
        if _launch_block_leads(block, base):
            return base
        if include_reminder and _base_carries_full_reminder(base):
            # The base already carries the COMPLETE reminder copy: render the
            # block without its own copy so exactly one complete reminder
            # survives (B1 dedupe, verbatim).
            payload = build_launch_bootstrap_payload(
                cwd=binding["cwd"],
                project_id=binding["project_id"],
                thread_id=binding["thread_id"],
                role=binding["role"],
                srv=srv,
                memory_dir=memory_dir,
                ledger_path=ledger_path,
                unread_inbox_count=unread_inbox_count,
                snapshot=snapshot,
                max_chars=max_chars,
                include_reminder=False,
                enabled=enabled,
            )
            block = _render_launch_block(payload, include_reminder=False)
            if _launch_block_leads(block, base):
                return base
        for omission in (payload or {}).get("omissions") or []:
            _note_pulse_resume_diagnostic(diagnostics, "payload_omission", omission=omission)
        if not block.strip():
            raise ValueError("canonical pulse-resume block rendered empty")
        if not base.strip():
            return block
        return "%s\n\n%s" % (block, base)
    except Exception as exc:
        _note_pulse_resume_diagnostic(diagnostics, "block_render_failed")
        # The production hook passes no diagnostics list inside the line
        # budget: an ACTUAL build/render failure also rides the woken thread's
        # own run log as a bounded, content-free event, never silent.
        _report_pulse_resume_bootstrap_diagnostic(
            "block_render_failed",
            srv=srv,
            thread_id=binding["thread_id"],
            error_type=type(exc).__name__,
        )
        return _pulse_resume_reminder(base)


# --- alpha roster & lead-link maintenance -------------------------------------

_ALPHA_NON_INHERIT_ROLES = ("pup", "beta", "reviewer", "worker")
_ALPHA_NAME_FALLBACK_ROLES = ("alpha", "den_lead", "meta_alpha", "wolfe", "manager")
_ALPHA_HANDLE_SAFE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ALPHA_PREFIX_SPLIT_RE = re.compile(r"\s*(?:·|—|–|\||:|\s-\s)\s*")
_ALPHA_PREFIX_VALID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9'\u2019-]{1,22}(?:\s+[A-Za-z][A-Za-z0-9'\u2019-]{1,20})?$")
_ALPHA_TICKET_PREFIX_RE = re.compile(r"^(?:wp|pr|brg|cmt|run|msg|feat|fix|bug)[-_]", re.I)
_ALPHA_GENERIC_TITLE_WORDS = frozenset({
    "agent", "alpha", "beta", "pup", "reviewer", "worker", "den", "lead", "meta",
    "new", "session", "chat", "thread", "task", "untitled", "draft", "run",
    "claude", "gemini", "codex", "neon", "opus", "sonnet", "haiku", "fable",
    "basalt", "local", "gpt", "qwen", "deepseek", "glm", "antigravity",
    "fix", "feat", "bug", "test", "tests", "build", "check", "update", "add",
    "remove", "refactor", "audit", "review", "debug", "ship", "merge", "clean",
    "investigate", "explore", "implement", "wire", "sync", "plan", "verify",
})


def _normalize_alpha_handle(raw):
    text = str(raw or "").strip().lstrip("@").lower()
    return text if text and _ALPHA_HANDLE_SAFE_RE.match(text) else ""


def _extract_alpha_prefix_name(raw_title):
    text = str(raw_title or "").strip()
    if not text:
        return ""
    # Strip leading emoji / symbol characters and whitespace.
    text = re.sub(r"^[^A-Za-z0-9\[(@]+", "", text).strip()
    # Strip a leading bracketed/parenthesized tag like "[Alpha] Torin · ...".
    text = re.sub(r"^[\[\(]\s*[^\]\)]{1,20}\s*[\]\)]\s*", "", text).strip()
    if not text:
        return ""
    parts = _ALPHA_PREFIX_SPLIT_RE.split(text)
    head = str(parts[0] or "").strip().lstrip("@")
    head = re.split(r"\s+\(", head, maxsplit=1)[0].strip()
    if not head:
        return ""
    words = head.split()
    if len(words) > 2 or (len(words) == 2 and len(parts) < 2):
        return ""
    if not _ALPHA_PREFIX_VALID_RE.match(head):
        return ""
    if words[0].lower() in _ALPHA_GENERIC_TITLE_WORDS:
        return ""
    if _ALPHA_TICKET_PREFIX_RE.match(head):
        return ""
    return head


def _read_prior_shift_meta(prior_id, *, srv=None, runs_dir=None, sessions_by_id=None):
    raw_id = str(prior_id or "").strip()
    if not raw_id:
        return None
    if isinstance(sessions_by_id, dict):
        hit = sessions_by_id.get(raw_id)
        if isinstance(hit, dict):
            return hit
    source, key = _split_canonical_id(raw_id)
    if source and source != "harness":
        return None
    prior_run_id = key if source == "harness" else raw_id
    if isinstance(sessions_by_id, dict):
        for cand in (prior_run_id, "harness:%s" % prior_run_id):
            hit = sessions_by_id.get(cand)
            if isinstance(hit, dict):
                return hit
    meta_path = None
    if srv is not None:
        finder = getattr(srv, "_find_harness_files", None)
        if callable(finder):
            try:
                found = finder(prior_run_id)
                if isinstance(found, (tuple, list)) and found:
                    meta_path = pathlib.Path(found[0])
            except Exception:
                meta_path = None
    if meta_path is None:
        base_dir = runs_dir if runs_dir is not None else (getattr(srv, "RUNS_DIR", None) if srv is not None else None)
        if base_dir:
            meta_path = pathlib.Path(base_dir) / ("%s.meta.json" % prior_run_id)
    if meta_path is None:
        return None
    try:
        if not meta_path.is_file():
            return None
    except OSError:
        return None
    data = _read_meta_json(meta_path)
    return data if data else None


def _collect_rotated_from_chain_ids(
    meta,
    *,
    run_id="",
    alias_ids=None,
    srv=None,
    runs_dir=None,
    sessions_by_id=None,
    max_hops=32,
):
    """Return ``(chain_ids, ancestor_handle)`` following ``rotated_from`` links with cycle guard."""
    m = meta if isinstance(meta, dict) else {}
    chain_ids = set()
    visited_hops = set()
    ancestor_handle = ""

    def _add_id(val):
        s = str(val or "").strip()
        if not s:
            return
        chain_ids.add(s)
        src, key = _split_canonical_id(s)
        if src == "harness" and key:
            chain_ids.add(key)
        elif not src:
            chain_ids.add("harness:%s" % s)

    _add_id(m.get("id"))
    _add_id(run_id or m.get("run_id"))
    for aid in _valid_ids(alias_ids):
        _add_id(aid)
    for aid in _valid_ids(m.get("alias_ids")):
        _add_id(aid)

    queue = []
    first_prior = str(m.get("rotated_from") or "").strip()
    if first_prior:
        queue.append(first_prior)

    hops = 0
    while queue and hops < max_hops:
        prior = queue.pop(0)
        if not prior or prior in visited_hops:
            continue
        visited_hops.add(prior)
        _add_id(prior)
        hops += 1
        prior_meta = _read_prior_shift_meta(
            prior, srv=srv, runs_dir=runs_dir, sessions_by_id=sessions_by_id
        )
        if not isinstance(prior_meta, dict):
            continue
        _add_id(prior_meta.get("id"))
        _add_id(prior_meta.get("run_id"))
        for aid in _valid_ids(prior_meta.get("alias_ids")):
            _add_id(aid)
        if not ancestor_handle:
            ancestor_handle = _normalize_alpha_handle(
                prior_meta.get("alpha_handle") or prior_meta.get("lead_alpha_handle") or ""
            )
        next_prior = str(prior_meta.get("rotated_from") or "").strip()
        if next_prior and next_prior not in visited_hops:
            queue.append(next_prior)

    return chain_ids, ancestor_handle


def _match_alpha_handle_in_projects(chain_ids, *, projects_state=None, den_lead=None):
    if not chain_ids:
        return ""
    if isinstance(den_lead, dict):
        dl_tid = str(den_lead.get("thread_id") or "").strip()
        if dl_tid and dl_tid in chain_ids:
            dl_handle = _normalize_alpha_handle(
                den_lead.get("alpha_handle")
                or ((den_lead.get("alpha") or {}).get("handle") if isinstance(den_lead.get("alpha"), dict) else "")
            )
            if dl_handle:
                return dl_handle
    projects = (projects_state or {}).get("projects") if isinstance(projects_state, dict) else None
    if not isinstance(projects, list):
        return ""
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        p_tid = str(proj.get("lead_thread_id") or "").strip()
        if p_tid and p_tid in chain_ids:
            p_handle = _normalize_alpha_handle(proj.get("lead_alpha_handle") or "")
            if p_handle:
                return p_handle
        for seat_list_key in ("alpha_seats", "domain_alphas"):
            seats = proj.get(seat_list_key)
            if isinstance(seats, list):
                for seat in seats:
                    if not isinstance(seat, dict):
                        continue
                    s_tid = str(seat.get("thread_id") or "").strip()
                    if s_tid and s_tid in chain_ids:
                        sh = _normalize_alpha_handle(seat.get("handle") or seat.get("alpha_handle") or "")
                        if sh:
                            return sh
        packs = proj.get("packs")
        if isinstance(packs, list):
            for pack in packs:
                if not isinstance(pack, dict):
                    continue
                pk_tid = str(pack.get("lead_thread_id") or "").strip()
                if pk_tid and pk_tid in chain_ids:
                    pk_handle = _normalize_alpha_handle(pack.get("lead_alpha_handle") or "")
                    if pk_handle:
                        return pk_handle
                for seat_list_key in ("domain_alphas", "alpha_seats"):
                    seats = pack.get(seat_list_key)
                    if isinstance(seats, list):
                        for seat in seats:
                            if not isinstance(seat, dict):
                                continue
                            s_tid = str(seat.get("thread_id") or "").strip()
                            if s_tid and s_tid in chain_ids:
                                sh = _normalize_alpha_handle(seat.get("handle") or seat.get("alpha_handle") or "")
                                if sh:
                                    return sh
    return ""


def _match_alpha_handle_in_roster(chain_ids, alphas, *, title_candidates=(), allow_name_fallback=False):
    if not isinstance(alphas, (list, tuple)) or not alphas:
        return ""
    if chain_ids:
        for alpha in alphas:
            if not isinstance(alpha, dict):
                continue
            ah = _normalize_alpha_handle(alpha.get("handle") or "")
            if not ah:
                continue
            for key in ("thread_id", "active_thread_id", "session_id"):
                val = str(alpha.get(key) or "").strip()
                if val and val in chain_ids:
                    return ah
    if allow_name_fallback and title_candidates:
        for raw_title in title_candidates:
            prefix = _extract_alpha_prefix_name(raw_title)
            if not prefix:
                continue
            prefix_low = prefix.lower()
            for alpha in alphas:
                if not isinstance(alpha, dict):
                    continue
                ah = _normalize_alpha_handle(alpha.get("handle") or "")
                if not ah:
                    continue
                name_low = str(alpha.get("name") or "").strip().lower()
                alias_lows = [
                    _normalize_alpha_handle(al)
                    for al in (alpha.get("aliases") or ())
                    if al
                ]
                if prefix_low == name_low or prefix_low == ah or prefix_low in alias_lows:
                    return ah
    return ""


def resolve_session_alpha_handle(
    meta,
    *,
    srv=None,
    run_id="",
    den_lead=None,
    projects_state=None,
    alphas=None,
    sessions_by_id=None,
    runs_dir=None,
):
    """Resolve an Alpha handle for a serialized session entry (fail-open, read-only).

    Resolution order:
    1. Explicit ``meta.alpha_handle`` or ``meta.lead_alpha_handle``.
    2. Direct or ``rotated_from``-chain match against Den Lead ``thread_id``,
       Project ``lead_thread_id``, Pack ``lead_thread_id``, registered
       ``domain_alphas[]`` / ``alpha_seats[]`` ``thread_id``, Alpha roster
       thread links, or an ancestor shift's explicit handle (never for
       Pup/Beta/Reviewer/Worker roles).
    3. Exact Alpha roster prefix match from ``display_title`` / ``label`` ONLY
       for Alpha / Den Lead roles (never Pups, Betas, Reviewers, or Workers).
    """
    m = meta if isinstance(meta, dict) else {}
    direct = _normalize_alpha_handle(m.get("alpha_handle") or m.get("lead_alpha_handle") or "")
    if direct:
        return direct
    role = str(m.get("role") or m.get("tier") or "").strip().lower()
    if role in _ALPHA_NON_INHERIT_ROLES:
        return ""

    chain_ids, ancestor_handle = _collect_rotated_from_chain_ids(
        m,
        run_id=run_id,
        srv=srv,
        runs_dir=runs_dir,
        sessions_by_id=sessions_by_id,
    )

    projects_mod = getattr(srv, "_projects", None) if srv is not None else None
    if den_lead is None and projects_mod is not None and callable(getattr(projects_mod, "load_den_lead", None)):
        try:
            den_lead = projects_mod.load_den_lead() or {}
        except Exception:
            den_lead = {}
    if projects_state is None and projects_mod is not None and callable(getattr(projects_mod, "load_projects_state", None)):
        try:
            projects_state = projects_mod.load_projects_state() or {}
        except Exception:
            projects_state = {}

    proj_handle = _match_alpha_handle_in_projects(
        chain_ids, projects_state=projects_state, den_lead=den_lead
    )
    if proj_handle:
        return proj_handle

    council_mod = getattr(srv, "_council", None) if srv is not None else None
    if alphas is None and council_mod is not None and callable(getattr(council_mod, "list_alphas", None)):
        try:
            alphas = council_mod.list_alphas() or []
        except Exception:
            alphas = []

    roster_tid_handle = _match_alpha_handle_in_roster(
        chain_ids, alphas, allow_name_fallback=False
    )
    if roster_tid_handle:
        return roster_tid_handle

    if ancestor_handle:
        return ancestor_handle

    if role in _ALPHA_NAME_FALLBACK_ROLES:
        return _match_alpha_handle_in_roster(
            set(),
            alphas,
            title_candidates=(m.get("display_title"), m.get("title"), m.get("label")),
            allow_name_fallback=True,
        )
    return ""


def carry_over_project_lead_links(srv, old_ids, new_id, *, project_id=""):
    """Repoint matching Project/Pack/domain_alphas/alpha_seats thread links to ``new_id``.

    Returns a summary dict ``{"projects_updated": [...], "packs_updated": [...],
    "lead_alpha_handle": "..."}``. Safe no-op when ``srv._projects`` lacks
    mutators or no links match.
    """
    summary = {"projects_updated": [], "packs_updated": [], "lead_alpha_handle": ""}
    projects_mod = getattr(srv, "_projects", None) if srv is not None else None
    new_canonical = str(new_id or "").strip()
    old_set = _valid_ids(old_ids)
    if projects_mod is None or not new_canonical or not old_set:
        return summary
    loader = getattr(projects_mod, "load_projects_state", None)
    if not callable(loader):
        return summary
    try:
        state = loader() or {}
    except Exception:
        return summary
    projects = state.get("projects") or []
    if not isinstance(projects, list) or not projects:
        return summary

    # Check target project first if known, then any remaining project holding a stale link.
    ordered = []
    if project_id:
        for p in projects:
            if isinstance(p, dict) and str(p.get("id") or "") == str(project_id):
                ordered.append(p)
    for p in projects:
        if isinstance(p, dict) and p not in ordered:
            ordered.append(p)

    upd_pack_fn = getattr(projects_mod, "update_project_pack", None)
    upd_proj_fn = getattr(projects_mod, "update_project", None)

    for proj in ordered:
        pid = str(proj.get("id") or "").strip()
        if not pid:
            continue
        proj_lead_hit = str(proj.get("lead_thread_id") or "").strip() in old_set
        if proj_lead_hit and not summary["lead_alpha_handle"]:
            summary["lead_alpha_handle"] = _normalize_alpha_handle(proj.get("lead_alpha_handle") or "")

        packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
        primary_pack_id = str(proj.get("primary_pack_id") or "").strip()
        primary_pack_lead_updated = False

        for pack in packs:
            if not isinstance(pack, dict):
                continue
            pack_id = str(pack.get("id") or "").strip()
            if not pack_id:
                continue
            pack_lead_hit = str(pack.get("lead_thread_id") or "").strip() in old_set
            pack_patch = {}
            if pack_lead_hit:
                pack_patch["lead_thread_id"] = new_canonical
                if not summary["lead_alpha_handle"]:
                    summary["lead_alpha_handle"] = _normalize_alpha_handle(pack.get("lead_alpha_handle") or "")
            for seat_key in ("domain_alphas", "alpha_seats"):
                raw_seats = pack.get(seat_key)
                if not isinstance(raw_seats, list):
                    continue
                updated_seats = []
                seat_hit = False
                for seat in raw_seats:
                    if not isinstance(seat, dict):
                        updated_seats.append(seat)
                        continue
                    s_copy = dict(seat)
                    if str(s_copy.get("thread_id") or "").strip() in old_set:
                        s_copy["thread_id"] = new_canonical
                        seat_hit = True
                        if not summary["lead_alpha_handle"]:
                            summary["lead_alpha_handle"] = _normalize_alpha_handle(
                                s_copy.get("handle") or s_copy.get("alpha_handle") or ""
                            )
                    updated_seats.append(s_copy)
                if seat_hit:
                    pack_patch[seat_key] = updated_seats
            if pack_patch and callable(upd_pack_fn):
                try:
                    upd_pack_fn(pid, pack_id, pack_patch)
                    summary["packs_updated"].append((pid, pack_id))
                    if pack_id == primary_pack_id and pack_lead_hit:
                        primary_pack_lead_updated = True
                except (ValueError, LookupError, OSError):
                    pass

        proj_patch = {}
        if proj_lead_hit and not primary_pack_lead_updated:
            proj_patch["lead_thread_id"] = new_canonical
        if isinstance(proj.get("alpha_seats"), list):
            updated_proj_seats = []
            proj_seat_hit = False
            for seat in proj["alpha_seats"]:
                if not isinstance(seat, dict):
                    updated_proj_seats.append(seat)
                    continue
                s_copy = dict(seat)
                if str(s_copy.get("thread_id") or "").strip() in old_set:
                    s_copy["thread_id"] = new_canonical
                    proj_seat_hit = True
                    if not summary["lead_alpha_handle"]:
                        summary["lead_alpha_handle"] = _normalize_alpha_handle(
                            s_copy.get("handle") or s_copy.get("alpha_handle") or ""
                        )
                updated_proj_seats.append(s_copy)
            if proj_seat_hit:
                proj_patch["alpha_seats"] = updated_proj_seats
        if proj_patch and callable(upd_proj_fn):
            try:
                upd_proj_fn(pid, proj_patch)
                summary["projects_updated"].append(pid)
            except (ValueError, LookupError, OSError):
                pass
    return summary


def update_alpha_roster_thread_link(old_ids, new_id, *, council_module=None, alphas_path=None):
    """Point every Alpha record that referenced a retired shift at its successor.

    Returns the number of Alpha records updated. A missing roster file is left
    alone - this never creates or seeds one.
    """
    if council_module is None:
        return 0
    new_canonical = str(new_id or "").strip()
    old_set = _valid_ids(old_ids)
    if not old_set or not new_canonical:
        return 0
    raw_target = alphas_path if alphas_path is not None else getattr(council_module, "ALPHAS_PATH", None)
    if raw_target is None:
        return 0
    target = pathlib.Path(raw_target)
    try:
        if not target.is_file():
            return 0
    except OSError:
        return 0
    lock = getattr(council_module, "_ALPHAS_LOCK", None)
    writer = getattr(council_module, "_atomic_write_json", None)
    if lock is None or writer is None:
        return 0
    now = _iso_now(council_module)
    with lock:
        try:
            parsed = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if isinstance(parsed, dict) and isinstance(parsed.get("alphas"), list):
            records = parsed["alphas"]
            write_payload = parsed
        elif isinstance(parsed, list):
            records = parsed
            write_payload = records
        else:
            return 0
        changed = 0
        for record in records:
            if not isinstance(record, dict):
                continue
            hit = False
            for key in ("thread_id", "active_thread_id", "session_id"):
                value = record.get(key)
                if isinstance(value, str) and value.strip() in old_set:
                    record[key] = new_canonical
                    hit = True
            if hit:
                record["updated_at"] = now
                changed += 1
        if changed:
            writer(target, write_payload)
    return changed


def _iso_now(council_module=None):
    helper = getattr(council_module, "_now_iso", None) if council_module is not None else None
    if callable(helper):
        try:
            return str(helper())
        except Exception:
            pass
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --- atomic rotation ----------------------------------------------------------


def _write_json_atomic(path, payload):
    """Write JSON as UTF-8 (no BOM), LF endings, via a temp file + os.replace."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        os.replace(str(tmp_path), str(target))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _append_event(events_path, event):
    path = pathlib.Path(events_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def _read_meta_json(meta_path):
    try:
        loaded = json.loads(pathlib.Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _find_session_entry(sessions, canonical_id, alias_ids):
    keys = {canonical_id} | _valid_ids(alias_ids)
    for session in sessions or ():
        if not isinstance(session, dict):
            continue
        if str(session.get("id") or "").strip() in keys:
            return session
    return None


def _resolve_project_id(srv, old_canonical_id, alias_ids, meta_dict):
    explicit = str(meta_dict.get("project_id") or "").strip()
    if explicit:
        return explicit
    try:
        state = srv._projects.load_projects_state()
    except Exception:
        return ""
    thread_projects = (state or {}).get("thread_projects") or {}
    for key in [old_canonical_id] + sorted(_valid_ids(alias_ids)):
        value = thread_projects.get(key)
        if value:
            return str(value).strip()
    return ""


def _rotate_recall_children(srv, non_running_kids):
    """Best-effort: index the archived children too, so their history stays searchable."""
    try:
        index = srv._get_recall_index()
    except Exception:
        return
    for child in list(non_running_kids)[:RECALL_CHILD_INDEX_LIMIT]:
        child_id = str((child or {}).get("id") or "").strip()
        if not child_id:
            continue
        try:
            source, key = srv._decode_session_id(child_id)
            child_meta, child_items, _ = srv._session_items(source, key, 0)
            index.index_session(child_meta, child_items, force=True)
        except Exception:
            continue


def _trigger_recall_index(srv, run_id, non_running_kids):
    """Spawn a daemon thread that re-indexes the retired shift (never blocks rotation)."""

    def _worker():
        try:
            index = srv._get_recall_index()
            old_meta, old_items, _ = srv._session_items("harness", run_id, 0)
            index.index_session(old_meta, old_items, force=True)
        except Exception:
            pass
        try:
            _rotate_recall_children(srv, non_running_kids)
        except Exception:
            pass

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except Exception:
        pass


def rotate_harness_thread(
    run_id,
    *,
    srv,
    reason="compaction_limit",
    reason_text="",
    note="",
    sessions=None,
    trigger_recall=True,
    new_cwd=None,
    display_title=None,
    label=None,
    enriched_meta=None,
    skip_result_enrich=False,
):
    """Retire ``harness:<run_id>`` and start a fresh shift that inherits its identity.

    Returns a result dict. ``{"ok": False, "rotated": False, "skipped": <why>}``
    means nothing changed and the caller should keep using the old thread; an
    ``already_rotated`` result is a safe no-op for a retry.
    """
    if srv is None:
        raise ValueError("srv module is required")
    if bool(getattr(srv, "DEMO_MODE", False)):
        return {"ok": False, "rotated": False, "skipped": "demo_mode"}

    reason_code = str(reason or "compaction_limit").strip() or "compaction_limit"
    requested_reason_text = str(reason_text or "").strip()

    with srv._meta_lock_for(run_id):
        meta_path, events_path = srv._find_harness_files(run_id)
        if not pathlib.Path(meta_path).is_file():
            raise LookupError("session not found")
        meta_dict = _read_meta_json(meta_path)
        if not meta_dict:
            raise OSError("invalid session metadata")

        old_canonical_id = "harness:%s" % run_id

        existing_rotated_to = str(meta_dict.get("rotated_to") or "").strip()
        if existing_rotated_to:
            try:
                _ensure_ids_archived(
                    srv,
                    _collect_archive_ids(srv, old_canonical_id, meta_dict.get("alias_ids"), ()),
                    publish_sse=True,
                )
            except Exception:
                pass
            existing_new_run = (
                existing_rotated_to.split(":", 1)[1]
                if existing_rotated_to.startswith("harness:")
                else existing_rotated_to
            )
            try:
                existing_shift = int(meta_dict.get("shift_number") or 1) + 1
            except (TypeError, ValueError):
                existing_shift = 2
            return {
                "ok": True,
                "rotated": False,
                "already_rotated": True,
                "old_id": old_canonical_id,
                "new_id": existing_rotated_to,
                "old_run_id": run_id,
                "new_run_id": existing_new_run,
                "shift_number": existing_shift,
                "reason": str(meta_dict.get("rotation_reason") or reason_code or ""),
                "reason_text": str(meta_dict.get("rotation_reason_text") or requested_reason_text or ""),
                "archived_children_count": int(meta_dict.get("rotation_archived_children_count") or 0),
            }

        # --- in-lock safety guards -------------------------------------------
        try:
            warm_busy = bool(srv._WARM_POOL.is_busy(old_canonical_id))
        except Exception:
            warm_busy = False
        running_alive = False
        if str(meta_dict.get("status") or "").lower() == "running":
            try:
                running_alive = bool(srv._pid_alive(meta_dict.get("pid")))
            except Exception:
                running_alive = False
        if warm_busy or running_alive:
            return {"ok": False, "rotated": False, "skipped": "running"}

        if enriched_meta is not None:
            enriched = enriched_meta
        else:
            try:
                enriched = srv._enrich_harness_entry(meta_dict, run_id)
            except Exception:
                enriched = dict(meta_dict)
        if not is_rotatable_role(enriched) or not is_rotatable_role(meta_dict):
            return {"ok": False, "rotated": False, "skipped": "ineligible_role"}

        all_sessions = sessions if sessions is not None else srv._list_sessions()
        old_entry = None
        try:
            old_entry = _find_session_entry(all_sessions, old_canonical_id, meta_dict.get("alias_ids"))
        except Exception:
            old_entry = None
        old_aliases = (old_entry or {}).get("alias_ids") or meta_dict.get("alias_ids") or []

        # A manual clear may rebind the fresh shift to a different worktree.
        override_cwd = str(new_cwd).strip() if isinstance(new_cwd, str) and new_cwd.strip() else None
        override_display_title = (
            str(display_title).strip() if isinstance(display_title, str) and display_title.strip() else None
        )
        override_label = str(label).strip() if isinstance(label, str) and label.strip() else None
        target_cwd = override_cwd or meta_dict.get("cwd")

        running_kids, non_running_kids = inspect_direct_children(
            old_canonical_id,
            all_sessions,
            alias_ids=old_aliases,
            is_busy_fn=srv._WARM_POOL.is_busy,
            srv=srv,
        )
        if running_kids:
            return {"ok": False, "rotated": False, "skipped": "running_children"}

        # --- handoff brief and human reason ----------------------------------
        try:
            old_shift_num = int(meta_dict.get("shift_number") or 1)
        except (TypeError, ValueError):
            old_shift_num = 1
        if old_shift_num < 1:
            old_shift_num = 1
        new_shift_num = old_shift_num + 1
        try:
            comp_count = int(meta_dict.get("compaction_count") or 0)
        except (TypeError, ValueError):
            comp_count = 0
        archived_children_count = len(non_running_kids)
        final_reason_text = requested_reason_text or format_reason_text(
            reason_code, compaction_count=comp_count, children_count=archived_children_count
        )
        # Resolved before the brief so the injected context can name the project.
        den_lead_cfg = {}
        is_den_lead_thread = False
        try:
            den_lead_cfg = srv._projects.load_den_lead() or {}
            dl_tid = str(den_lead_cfg.get("thread_id") or "").strip()
            if dl_tid and dl_tid in ({old_canonical_id} | _valid_ids(old_aliases)):
                is_den_lead_thread = True
        except Exception:
            den_lead_cfg = {}
            is_den_lead_thread = False
        project_id = "" if is_den_lead_thread else _resolve_project_id(srv, old_canonical_id, old_aliases, meta_dict)
        base_brief = srv._build_compaction_brief("harness", run_id, note=note)
        # wp-4y0.48 PR2a: one fail-open read-only scoped durable snapshot feeds
        # both the Zero-Drop Anchor and the rotation bootstrap manifest's id
        # lists -- ids come from the gathering, never parsed out of rendered
        # anchor text, and never gathered twice.
        live_snapshot = _collect_rotation_live_snapshot(
            srv, project_id, target_cwd, old_canonical_id
        )
        # wp-4y0.48 PR2a follow-up: the anchor is scoped to this seat's trusted
        # identity -- role-gated or foreign-origin decision cards never ride it,
        # legacy unscoped decisions ride only for their originating thread, and
        # bead rows must state the trusted project (the scoped gather stamps
        # them under the binding it probed). The compaction brief's own anchor
        # tail is built role-blind and is UNVERIFIED: when one is present it is
        # stripped at the exact heading boundary whether or not the fresh
        # scoped anchor renders -- a renderer or gather failure never keeps
        # excluded decision ids or titles alive. The non-anchor handoff text
        # (everything before the heading) and the archived-shift Recall footer
        # are always preserved; historical conversation lives in the events
        # file and is never touched. On failure a safe minimal anchor (the
        # heading plus one honest line, no ids, no unverified text) replaces
        # the tail, and every failure or omission is diagnosed.
        base_brief_text = str(base_brief or "")
        anchor_heading = "## Live Task & Queue State (Zero-Drop Anchor)"
        has_existing_anchor = anchor_heading in base_brief_text
        handoff_diagnostics: list = []
        if not isinstance(live_snapshot, dict) or not all(
            isinstance(live_snapshot.get(_key), list)
            for _key in ("open_beads", "unread_inbox", "open_commitments")
        ):
            # The gather itself failed (individual probe failures inside it fail
            # open by design): the durable ids below may be incomplete -- say
            # so instead of rendering a silently thin manifest.
            handoff_diagnostics.append({
                "stage": "snapshot",
                "reason": "gather_failed_ids_may_be_incomplete",
            })
        fresh_anchor = ""
        try:
            import task_ledger
            _generic_commitments, anchor_commitments = task_ledger.scope_durable_snapshot_commitments(
                live_snapshot.get("open_commitments") or [],
                project_id=project_id,
                thread_id=old_canonical_id,
            )
            anchor_beads = task_ledger.scope_durable_snapshot_beads(
                live_snapshot.get("open_beads") or [],
                project_id=project_id,
            )
            fresh_anchor = task_ledger.build_zero_drop_anchor(
                open_beads=anchor_beads,
                unread_inbox=live_snapshot.get("unread_inbox") or [],
                open_commitments=anchor_commitments,
            )
        except Exception:
            fresh_anchor = ""
        if has_existing_anchor:
            # Fail closed: the unverified role-blind tail is stripped at the
            # exact heading boundary on success AND on failure alike -- only
            # the structured tail goes, never the handoff text before it.
            base_brief = base_brief_text[: base_brief_text.index(anchor_heading)].rstrip()
        else:
            base_brief = base_brief_text
        if not fresh_anchor:
            # Never reuse unverified ids or text: a safe minimal anchor stands
            # in when possible; when even that cannot render, the anchor is
            # omitted -- and the diagnostic says so either way.
            fresh_anchor = _safe_minimal_rotation_anchor(anchor_heading)
            stage = "anchor_refresh" if has_existing_anchor else "anchor"
            if fresh_anchor:
                handoff_diagnostics.append({
                    "stage": stage,
                    "reason": (
                        "refresh_failed_safe_minimal_anchor" if has_existing_anchor
                        else "build_failed_safe_minimal_anchor"
                    ),
                })
            else:
                handoff_diagnostics.append({
                    "stage": stage,
                    "reason": (
                        "refresh_failed_anchor_omitted" if has_existing_anchor
                        else "build_failed_anchor_omitted"
                    ),
                })
        handoff_brief = build_rotation_handoff_brief(
            base_brief,
            old_canonical_id,
            old_shift_num,
            anchor_block=fresh_anchor,
        )
        # wp-4y0.48 PR2a: the fresh shift's first prompt carries the canonical
        # bootstrap contract block (critical checklist + durable manifest + the
        # legacy optional facts under the 2800-char rotation budget), built from
        # this seat's trusted meta identity only -- never guessed from prompt or
        # task text. Disabled config, a missing contract module or an unexpected
        # failure fall back to the legacy [Session Context] frame inside the
        # wrapper, so the handoff delivery never regresses.
        trusted_role = str(meta_dict.get("role") or enriched.get("role") or "")
        handoff_brief = inject_rotation_bootstrap_context(
            handoff_brief,
            cwd=target_cwd,
            project_id=project_id,
            thread_id=old_canonical_id,
            role=trusted_role,
            srv=srv,
            snapshot=live_snapshot,
            max_chars=ROTATION_SESSION_CONTEXT_MAX_CHARS,
        )
        handoff_brief = srv._strip_nul_bytes(handoff_brief)

        # --- retire old worker, create the fresh shift ------------------------
        try:
            srv._WARM_POOL.stop(old_canonical_id)
        except Exception:
            pass
        # wp-4y0.42 phase 2: retire the old worker's lingering process tree
        # before the fresh shift is created (ownership + identity proof).
        try:
            import agy_lifecycle as _agy_lifecycle
            _agy_lifecycle.retire_prior_run_tree(old_canonical_id, context="rotation", srv=srv)
        except Exception:
            pass

        runs_dir = pathlib.Path(srv.RUNS_DIR)
        new_run_id = srv._new_run_id()
        for _ in range(20):
            if not (runs_dir / ("%s.meta.json" % new_run_id)).exists():
                break
            new_run_id = srv._new_run_id()
        new_canonical_id = "harness:%s" % new_run_id

        now = srv._iso(srv._utcnow())

        entry_source = old_entry if isinstance(old_entry, dict) else {}
        new_meta = {}
        for key in (
            "label",
            "model",
            "requested_model",
            "resolved_model",
            "transport",
            "billing_source",
            "billing_label",
            "effort",
            "cwd",
            "permission_mode",
            "parent_id",
            "parent_session_id",
            "pack_id",
            "alpha_id",
        ):
            if key == "pack_id":
                value = meta_dict.get("pack_id") or enriched.get("pack_id")
            elif key == "parent_id":
                value = meta_dict.get("parent_id")
            elif key == "alpha_id":
                value = meta_dict.get("alpha_id")
            else:
                value = meta_dict.get(key)
            if value is not None:
                new_meta[key] = value
        new_meta["role"] = meta_dict.get("role") or enriched.get("role")
        new_meta["sender"] = meta_dict.get("sender") or "orchestrator"
        rotation_chain_ids, _ancestor_handle = _collect_rotated_from_chain_ids(
            meta_dict, run_id=run_id, alias_ids=old_aliases, srv=srv
        )
        rotation_chain_ids |= {old_canonical_id, run_id} | _valid_ids(old_aliases)
        inherited_role = str(new_meta.get("role") or "").strip().lower()
        if inherited_role not in _ALPHA_NON_INHERIT_ROLES:
            inherited_alpha_handle = ""
            if is_den_lead_thread:
                inherited_alpha_handle = _normalize_alpha_handle(
                    den_lead_cfg.get("alpha_handle")
                    or meta_dict.get("alpha_handle")
                    or meta_dict.get("lead_alpha_handle")
                    or ""
                )
            else:
                inherited_alpha_handle = resolve_session_alpha_handle(
                    {
                        **meta_dict,
                        "id": old_canonical_id,
                        "run_id": run_id,
                        "alias_ids": list(old_aliases),
                        "role": new_meta.get("role") or "",
                        "display_title": (
                            entry_source.get("display_title")
                            or enriched.get("display_title")
                            or meta_dict.get("display_title")
                            or ""
                        ),
                        "label": override_label or meta_dict.get("label") or "",
                    },
                    srv=srv,
                    run_id=run_id,
                    den_lead=den_lead_cfg,
                )
            if inherited_alpha_handle:
                new_meta["alpha_handle"] = inherited_alpha_handle
            explicit_lead_handle = _normalize_alpha_handle(meta_dict.get("lead_alpha_handle") or "")
            if explicit_lead_handle:
                new_meta["lead_alpha_handle"] = explicit_lead_handle
            elif inherited_alpha_handle and inherited_role in ("alpha", "den_lead", "meta_alpha"):
                new_meta["lead_alpha_handle"] = inherited_alpha_handle
        for key in ("display_title", "auto_title", "is_renamed"):
            if meta_dict.get(key) is not None:
                new_meta[key] = meta_dict.get(key)
            elif entry_source.get(key) is not None:
                new_meta[key] = entry_source.get(key)
        if override_cwd is not None:
            new_meta["cwd"] = override_cwd
        if override_label is not None:
            new_meta["label"] = override_label
        if override_display_title is not None:
            new_meta["display_title"] = override_display_title
            new_meta["is_renamed"] = True
        if project_id:
            new_meta["project_id"] = project_id

        new_meta.update(
            {
                "run_id": new_run_id,
                "status": "done",
                "pid": None,
                "started_at": now,
                "updated_at": now,
                "finished_at": now,
                "exit_code": 0,
                "duration_s": None,
                "usage": None,
                "rotated_from": old_canonical_id,
                "shift_number": new_shift_num,
                "compaction_count": 0,
                "session_id": None,
                "agy_conversation_id": None,
                "codex_thread_id": None,
                "prior_session_ids": [],
                "pending_compaction_summary": handoff_brief,
            }
        )

        new_meta_path = runs_dir / ("%s.meta.json" % new_run_id)
        new_events_path = runs_dir / ("%s.events.jsonl" % new_run_id)
        _write_json_atomic(new_meta_path, new_meta)
        started_event = {
            "type": "harness_rotation",
            "direction": "started",
            "timestamp": now,
            "from_id": old_canonical_id,
            "to_id": new_canonical_id,
            "shift_number": new_shift_num,
            "reason": reason_code,
            "reason_text": final_reason_text,
            "archived_children_count": archived_children_count,
            "cwd": new_meta.get("cwd") or "",
            "summary": handoff_brief,
        }
        if override_cwd and override_cwd != str(meta_dict.get("cwd") or ""):
            started_event["previous_cwd"] = meta_dict.get("cwd") or ""
        _append_event(new_events_path, started_event)

        retired_event = {
            "type": "harness_rotation",
            "direction": "retired",
            "timestamp": now,
            "from_id": old_canonical_id,
            "to_id": new_canonical_id,
            "shift_number": new_shift_num,
            "reason": reason_code,
            "reason_text": final_reason_text,
            "archived_children_count": archived_children_count,
        }
        if handoff_diagnostics:
            retired_event["handoff_diagnostics"] = handoff_diagnostics
        _append_event(events_path, retired_event)
        try:
            srv._update_harness_meta_atomic(
                meta_path,
                {
                    "rotated_to": new_canonical_id,
                    "rotated_at": now,
                    "rotation_reason": reason_code,
                    "rotation_reason_text": final_reason_text,
                    "rotation_archived_children_count": archived_children_count,
                    "updated_at": now,
                },
                run_id=run_id,
            )
        except OSError:
            pass

        # --- project / Den Lead carry-over -----------------------------------
        if is_den_lead_thread:
            try:
                updated_dl = srv._projects.update_den_lead({"thread_id": new_canonical_id})
                sync_fn = getattr(srv, "_sync_den_lead_tokens", None)
                if callable(sync_fn):
                    sync_fn(
                        old_canonical_id,
                        new_canonical_id,
                        alpha_handle=str((updated_dl or {}).get("alpha_handle") or den_lead_cfg.get("alpha_handle") or ""),
                    )
            except (ValueError, LookupError, OSError):
                pass
        else:
            if inherited_role not in _ALPHA_NON_INHERIT_ROLES:
                try:
                    carry_over_project_lead_links(
                        srv,
                        rotation_chain_ids,
                        new_canonical_id,
                        project_id=project_id,
                    )
                except (ValueError, LookupError, OSError):
                    pass
            if project_id:
                try:
                    srv._projects.assign_thread_project(new_canonical_id, project_id)
                except (ValueError, LookupError, OSError):
                    pass

        # --- bound-PR carry-over ---------------------------------------------
        # Without this the monitor would keep polling for a retired thread and the
        # fresh shift would start with no PR bound.
        try:
            get_pr_monitor = getattr(srv, "_get_pr_monitor", None)
            if callable(get_pr_monitor):
                get_pr_monitor().transfer_binding(old_canonical_id, new_canonical_id)
        except Exception:
            pass

        # --- cascade-archive, title and pin transfer --------------------------
        archive_ids = _collect_archive_ids(srv, old_canonical_id, old_aliases, non_running_kids)
        fallback_title = str(
            entry_source.get("display_title")
            or enriched.get("display_title")
            or override_label
            or meta_dict.get("label")
            or old_canonical_id
        )
        den_lead_seed_title = ""
        if is_den_lead_thread and override_display_title is None:
            # wp-89m: a Den Lead successor must never be titled with the derived
            # Alpha fallback (the hardcoded "Wolfe" in server._alpha_identity).
            # With no custom title to move, seed the seat's persona instead.
            try:
                import den_lead_identity as _den_lead_identity

                fallback_title = _den_lead_identity.den_lead_fallback_title(
                    srv,
                    old_canonical_id,
                    meta=meta_dict,
                    entry=entry_source,
                    aliases=old_aliases,
                    den_lead=den_lead_cfg,
                    derived=fallback_title,
                )
                den_lead_seed_title = fallback_title
            except Exception:
                den_lead_seed_title = ""
        final_display_title = _transfer_thread_prefs(
            srv,
            old_canonical_id,
            old_aliases,
            new_canonical_id,
            archive_ids,
            fallback_title=fallback_title,
            override_display_title=override_display_title,
            seed_title=den_lead_seed_title,
        )

        # --- alpha roster link ------------------------------------------------
        try:
            update_alpha_roster_thread_link(
                {old_canonical_id, run_id} | _valid_ids(old_aliases),
                new_canonical_id,
                council_module=getattr(srv, "_council", None),
            )
        except (OSError, ValueError):
            pass

        if trigger_recall:
            _trigger_recall_index(srv, run_id, non_running_kids)

        try:
            srv._SIDEBAR_SSE_HUB.publish(
                "thread_rotated",
                {
                    "old_id": old_canonical_id,
                    "new_id": new_canonical_id,
                    "display_title": final_display_title,
                    "shift_number": new_shift_num,
                    "reason": reason_code,
                    "reason_text": final_reason_text,
                    "archived_children_count": archived_children_count,
                    "cwd": new_meta.get("cwd") or "",
                    "timestamp": now,
                },
            )
        except Exception:
            pass

        try:
            import task_recovery as _task_recovery
            _task_recovery.on_thread_rotated(
                srv,
                old_id=old_canonical_id,
                new_id=new_canonical_id,
                old_shift_number=old_shift_num,
                new_shift_number=new_shift_num,
                project_id=str(new_meta.get("project_id") or project_id or ""),
                cwd=str(new_meta.get("cwd") or ""),
            )
        except Exception:
            pass

        if skip_result_enrich:
            new_meta_enriched = dict(new_meta)
        else:
            try:
                new_meta_enriched = srv._enrich_harness_entry(new_meta, new_run_id)
            except Exception:
                new_meta_enriched = dict(new_meta)

        return {
            "ok": True,
            "rotated": True,
            "already_rotated": False,
            "old_id": old_canonical_id,
            "new_id": new_canonical_id,
            "old_run_id": run_id,
            "new_run_id": new_run_id,
            "display_title": final_display_title,
            "shift_number": new_shift_num,
            "reason": reason_code,
            "reason_text": final_reason_text,
            "archived_children_count": archived_children_count,
            "archived_ids": archive_ids,
            "cwd": new_meta.get("cwd") or "",
            "summary": handoff_brief,
            "timestamp": now,
            "meta": new_meta_enriched,
            "handoff_diagnostics": handoff_diagnostics,
        }


def _collect_archive_ids(srv, old_canonical_id, old_aliases, non_running_kids):
    """Ordered, de-duplicated and validated list of thread ids to archive."""
    candidates = [old_canonical_id]
    candidates.extend(sorted(_valid_ids(old_aliases)))
    for child in non_running_kids or ():
        if not isinstance(child, dict):
            continue
        child_id = child.get("id")
        if isinstance(child_id, str) and child_id.strip():
            candidates.append(child_id.strip())
        for alias in child.get("alias_ids") or ():
            if isinstance(alias, str) and alias.strip():
                candidates.append(alias.strip())
    out = []
    seen = set()
    for raw in candidates:
        tid = srv._validate_thread_id(raw)
        if not tid or tid in seen:
            continue
        seen.add(tid)
        out.append(tid)
    return out


def _transfer_thread_prefs(
    srv,
    old_canonical_id,
    old_aliases,
    new_canonical_id,
    archive_ids,
    fallback_title="",
    override_display_title=None,
    seed_title="",
):
    """Archive the retired ids, move pin and custom title onto the fresh shift."""
    old_keys = {old_canonical_id} | _valid_ids(old_aliases)
    with srv._WOLFEDEN_CONFIG_LOCK:
        cfg = srv._read_wolfeden_config()
        clean_arch = getattr(srv, "_clean_archived_ids", None)
        archived_ids = (
            clean_arch(cfg.get("archived_ids"))
            if callable(clean_arch)
            else srv._clean_id_list(cfg.get("archived_ids"), limit=None)
        )
        pinned_ids = srv._clean_id_list(cfg.get("pinned_ids"))
        arch_limit = getattr(srv, "ARCHIVED_IDS_LIMIT", None)
        for tid in archive_ids:
            srv._append_id_capped(archived_ids, tid, limit=arch_limit)
        was_pinned = any(tid in pinned_ids for tid in old_keys)
        pinned_ids = [x for x in pinned_ids if x not in set(archive_ids)]
        if was_pinned:
            srv._append_id_capped(pinned_ids, new_canonical_id)
        custom_titles = srv._clean_custom_titles(cfg.get("custom_titles"))
        moved_title = ""
        override_title = override_display_title.strip() if isinstance(override_display_title, str) else ""
        if override_title:
            moved_title = override_title
            custom_titles[new_canonical_id] = moved_title
        else:
            for key in [old_canonical_id] + sorted(_valid_ids(old_aliases)):
                if key in custom_titles:
                    moved_title = custom_titles[key]
                    break
            if moved_title:
                custom_titles[new_canonical_id] = moved_title
        # wp-89m: a Den Lead successor has no custom title of its own to move
        # when the seat was never renamed. Seed the resolved persona title so
        # the fresh shift keeps a Den Lead identity instead of the derived
        # Alpha fallback ("Wolfe").
        seed = override_title or (str(seed_title).strip() if isinstance(seed_title, str) else "")
        if seed and not moved_title:
            moved_title = seed
            custom_titles[new_canonical_id] = moved_title
        prefs_ver = srv._next_prefs_version(cfg)
        updates = {
            "archived_ids": archived_ids,
            "pinned_ids": pinned_ids,
            "prefs_version": prefs_ver,
        }
        if moved_title:
            updates["custom_titles"] = custom_titles
        srv._write_wolfeden_config(updates)
    try:
        srv._SIDEBAR_SSE_HUB.publish(
            "prefs",
            {"archived_ids": archived_ids, "pinned_ids": pinned_ids, "prefs_version": prefs_ver},
        )
    except Exception:
        pass
    if moved_title:
        return moved_title
    return str(fallback_title or old_canonical_id)


# --- hooks used by server.py --------------------------------------------------


def _ensure_ids_archived(srv, raw_ids, *, publish_sse=True):
    """Persist ``raw_ids`` into ``archived_ids`` (uncapped) and unpin them if needed.

    Returns the list of newly archived thread IDs (empty when already archived).
    """
    if srv is None or bool(getattr(srv, "DEMO_MODE", False)):
        return []
    candidates = []
    seen = set()
    for raw in raw_ids or ():
        tid = srv._validate_thread_id(raw) if hasattr(srv, "_validate_thread_id") else str(raw or "").strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        candidates.append(tid)
    if not candidates:
        return []
    newly_archived = []
    published_payload = None
    with srv._WOLFEDEN_CONFIG_LOCK:
        cfg = srv._read_wolfeden_config()
        clean_arch = getattr(srv, "_clean_archived_ids", None)
        archived_ids = (
            clean_arch(cfg.get("archived_ids"))
            if callable(clean_arch)
            else srv._clean_id_list(cfg.get("archived_ids"), limit=None)
        )
        pinned_ids = srv._clean_id_list(cfg.get("pinned_ids"))
        arch_set = set(archived_ids)
        arch_limit = getattr(srv, "ARCHIVED_IDS_LIMIT", None)
        for tid in candidates:
            if tid not in arch_set:
                srv._append_id_capped(archived_ids, tid, limit=arch_limit)
                arch_set.add(tid)
                newly_archived.append(tid)
        cand_set = set(candidates)
        new_pinned = [x for x in pinned_ids if x not in cand_set]
        pinned_changed = len(new_pinned) != len(pinned_ids)
        if not newly_archived and not pinned_changed:
            return []
        prefs_ver = srv._next_prefs_version(cfg)
        srv._write_wolfeden_config(
            {
                "archived_ids": archived_ids,
                "pinned_ids": new_pinned,
                "prefs_version": prefs_ver,
            }
        )
        published_payload = {
            "archived_ids": archived_ids,
            "pinned_ids": new_pinned,
            "prefs_version": prefs_ver,
        }
    if publish_sse and published_payload is not None:
        try:
            srv._SIDEBAR_SSE_HUB.publish("prefs", published_payload)
        except Exception:
            pass
    return newly_archived


def sweep_archive_rotated_shifts(*, srv, sessions=None, publish_sse=True):
    """Auto-archive every non-running session whose ``rotated_to`` is non-empty.

    Spares currently running sessions and all live leaves (``rotated_to`` empty/null).
    Safe to run at server boot and during session list normalization.
    """
    if srv is None or bool(getattr(srv, "DEMO_MODE", False)):
        return {"ok": True, "archived_count": 0, "archived_ids": [], "skipped_running": []}
    if sessions is not None:
        session_list = list(sessions)
    else:
        try:
            session_list = list(srv._list_sessions(use_cache=False))
        except TypeError:
            session_list = list(srv._list_sessions())
        except Exception:
            return {"ok": False, "archived_count": 0, "archived_ids": [], "skipped_running": []}

    to_archive = []
    skipped_running = []
    for session in session_list:
        if not isinstance(session, dict):
            continue
        rotated_to = str(session.get("rotated_to") or "").strip()
        if not rotated_to:
            continue
        sid = str(session.get("id") or "").strip()
        if not sid:
            continue
        status = str(session.get("status") or "").strip().lower()
        busy = False
        try:
            warm_pool = getattr(srv, "_WARM_POOL", None)
            if warm_pool is not None and warm_pool.is_busy(sid):
                busy = True
        except Exception:
            busy = False
        if status == "running" or busy:
            skipped_running.append(sid)
            continue
        to_archive.append(sid)
        for alias in (session.get("alias_ids") or ()):
            if isinstance(alias, str) and alias.strip():
                to_archive.append(alias.strip())

    newly_archived = _ensure_ids_archived(srv, to_archive, publish_sse=publish_sse)
    return {
        "ok": True,
        "archived_count": len(newly_archived),
        "archived_ids": newly_archived,
        "skipped_running": skipped_running,
    }


def _leaf_id_keys(sid):
    raw = str(sid or "").strip()
    if not raw:
        return set()
    keys = {raw}
    if raw.startswith("harness:"):
        bare = raw.split(":", 1)[1].strip()
        if bare:
            keys.add(bare)
    elif ":" not in raw:
        keys.add("harness:%s" % raw)
    return keys


def _extract_rotation_record(record):
    """Return ``(exists, rotated_to, reason_code, reason_text)`` from a lookup result."""
    if record is None:
        return False, None, None, None
    if isinstance(record, str):
        nxt = record.strip() or None
        return True, nxt, None, None
    if isinstance(record, dict):
        nxt = str(record.get("rotated_to") or "").strip() or None
        r_code = str(record.get("rotation_reason") or "").strip() or None
        r_text = str(record.get("rotation_reason_text") or "").strip() or None
        return True, nxt, r_code, r_text
    return False, None, None, None


def resolve_live_shift_leaf(session_id, lookup_fn=None, *, max_hops=16, srv=None):
    """Walk ``rotated_to`` pointers safely from ``session_id`` to the live terminal leaf.

    Guards against self-loops, multi-node cycles, missing targets, and chains deeper
    than ``max_hops``. When ``lookup_fn`` is omitted and ``srv`` is provided, reads
    harness ``.meta.json`` files on disk via ``srv._find_harness_files``.

    Returns a dict with:
    ``start_id``, ``target_id``, ``immediate_rotated_to``, ``hops``, ``rotated``,
    ``is_live``, ``cycle_detected``, ``missing_target``, ``missing_target_id``,
    ``truncated``, ``chain``, ``reason_code``, ``reason_text``.
    """
    start_id = str(session_id or "").strip()
    empty = {
        "start_id": start_id,
        "target_id": start_id,
        "immediate_rotated_to": None,
        "hops": 0,
        "rotated": False,
        "is_live": False,
        "cycle_detected": False,
        "missing_target": False,
        "missing_target_id": None,
        "truncated": False,
        "chain": [start_id] if start_id else [],
        "reason_code": None,
        "reason_text": None,
    }
    if not start_id:
        return empty

    prefer_harness_prefix = start_id.startswith("harness:")
    using_srv_lookup = lookup_fn is None

    if lookup_fn is None:
        if srv is None:
            return empty

        def _srv_lookup(sid):
            raw = str(sid or "").strip()
            if not raw:
                return None
            if ":" in raw:
                src, key = raw.split(":", 1)
                if src.strip().lower() != "harness":
                    return None
                run_key = key.strip()
            else:
                run_key = raw
            if not run_key:
                return None
            try:
                meta_path, _events = srv._find_harness_files(run_key)
                if not pathlib.Path(meta_path).is_file():
                    return None
                loaded = _read_meta_json(meta_path)
                return loaded if loaded else None
            except Exception:
                return None

        resolver = _srv_lookup
    else:
        resolver = lookup_fn

    def _call_lookup(sid):
        res = resolver(sid)
        if res is not None:
            return res
        if sid.startswith("harness:"):
            bare = sid.split(":", 1)[1].strip()
            if bare:
                return resolver(bare)
        elif ":" not in sid:
            return resolver("harness:%s" % sid)
        return None

    def _normalize_step_id(nxt_raw):
        nxt = str(nxt_raw or "").strip()
        if not nxt:
            return ""
        if using_srv_lookup:
            if prefer_harness_prefix and ":" not in nxt:
                return "harness:%s" % nxt
            if not prefer_harness_prefix and nxt.startswith("harness:"):
                return nxt.split(":", 1)[1].strip()
        return nxt

    try:
        hop_limit = max(0, int(max_hops))
    except (TypeError, ValueError):
        hop_limit = 16

    start_exists, immediate_raw, r_code, r_text = _extract_rotation_record(_call_lookup(start_id))
    if not start_exists:
        empty["missing_target"] = True
        empty["missing_target_id"] = start_id
        return empty

    immediate_rotated_to = str(immediate_raw or "").strip() or None
    if not immediate_rotated_to:
        return {
            "start_id": start_id,
            "target_id": start_id,
            "immediate_rotated_to": None,
            "hops": 0,
            "rotated": False,
            "is_live": True,
            "cycle_detected": False,
            "missing_target": False,
            "missing_target_id": None,
            "truncated": False,
            "chain": [start_id],
            "reason_code": r_code,
            "reason_text": r_text,
        }

    current = start_id
    current_nxt = _normalize_step_id(immediate_rotated_to)
    chain = [start_id]
    visited = _leaf_id_keys(start_id)
    hops = 0
    cycle_detected = False
    missing_target = False
    missing_target_id = None
    truncated = False
    reason_code = r_code
    reason_text = r_text

    while current_nxt:
        if hops >= hop_limit:
            truncated = True
            break
        nxt_keys = _leaf_id_keys(current_nxt)
        if nxt_keys & visited:
            cycle_detected = True
            break
        nxt_exists, nxt_of_nxt, nxt_rc, nxt_rt = _extract_rotation_record(_call_lookup(current_nxt))
        if not nxt_exists:
            missing_target = True
            missing_target_id = current_nxt
            break
        current = current_nxt
        hops += 1
        chain.append(current)
        visited.update(nxt_keys)
        if nxt_rc:
            reason_code = nxt_rc
        if nxt_rt:
            reason_text = nxt_rt
        current_nxt = _normalize_step_id(nxt_of_nxt) if nxt_of_nxt else ""

    is_live = not (cycle_detected or missing_target or truncated) and not current_nxt
    return {
        "start_id": start_id,
        "target_id": current,
        "immediate_rotated_to": immediate_rotated_to,
        "hops": hops,
        "rotated": True,
        "is_live": is_live,
        "cycle_detected": cycle_detected,
        "missing_target": missing_target,
        "missing_target_id": missing_target_id,
        "truncated": truncated,
        "chain": chain,
        "reason_code": reason_code,
        "reason_text": reason_text,
    }


def resolve_active_shift_target(run_id, *, srv, max_hops=16):
    """Follow a ``rotated_to`` chain from ``run_id``.

    Returns ``(target_run_id, reason_code, reason_text)``; for a thread that was
    never rotated it returns ``(run_id, None, None)``.
    """
    if srv is None:
        return run_id, None, None
    current = str(run_id or "").strip()
    if not current:
        return current, None, None
    leaf = resolve_live_shift_leaf(current, srv=srv, max_hops=max_hops)
    target = str(leaf.get("target_id") or current).strip()
    if target.startswith("harness:"):
        target = target.split(":", 1)[1]
    if target == current:
        return current, None, None
    return target, leaf.get("reason_code"), leaf.get("reason_text")


def _list_harness_sessions_light(srv, canonical_id_pre=""):
    """Fast cached-or-meta-only harness session listing for rotation checks (wp-fat.3)."""
    peek_fn = getattr(srv, "_peek_cached_sessions_readonly", None)
    if callable(peek_fn):
        try:
            peeked = peek_fn()
            if peeked and (
                not canonical_id_pre
                or any(isinstance(s, dict) and s.get("id") == canonical_id_pre for s in peeked)
            ):
                return peeked
        except Exception:
            pass
    light_list = []
    try:
        runs_dirs = [getattr(srv, "RUNS_DIR", None)] + list(getattr(srv, "EXTRA_RUNS_DIRS", ()) or ())
        seen_rids = set()
        for rdir in runs_dirs:
            if not rdir:
                continue
            rpath = pathlib.Path(rdir)
            if not rpath.is_dir():
                continue
            for mp in rpath.glob("*.meta.json"):
                rid = mp.name[:-len(".meta.json")]
                if not rid or rid in seen_rids:
                    continue
                seen_rids.add(rid)
                d = _read_meta_json(mp)
                if not d:
                    continue
                r_id = str(d.get("run_id") or rid)
                entry = dict(d)
                entry["id"] = "harness:%s" % r_id
                entry["run_id"] = r_id
                entry["source"] = "harness"
                entry["parent_is_fallback"] = False
                entry["_stored_parent_verified"] = bool(
                    str(d.get("parent_id") or "").strip() or str(d.get("parent_session_id") or "").strip()
                )
                light_list.append(entry)
        return light_list
    except Exception:
        try:
            return srv._list_sessions_readonly()
        except Exception:
            try:
                return srv._list_sessions()
            except Exception:
                return []


def prepare_reply_rotation(run_id, *, srv, cfg=None, allow_already_rotated=False, enriched_meta=None, on_rotation_start=None):
    """Decide, before dispatch, whether a reply should land on a newer shift.

    Returns ``(target_run_id, rotation_info_or_None)``. When ``run_id`` already
    has ``rotated_to`` set and ``allow_already_rotated`` is False (default),
    returns ``(run_id, {"already_rotated": True, ...})`` so callers reject with
    HTTP 409 instead of waking a superseded shift. When ``allow_already_rotated``
    is True and the chain resolves to a live leaf, redirects to that live leaf.
    """
    if srv is None:
        return run_id, None
    if bool(getattr(srv, "DEMO_MODE", False)):
        return run_id, None
    key = str(run_id or "").strip()
    if not key:
        return run_id, None

    with srv._meta_lock_for(key):
        meta_path, _events = srv._find_harness_files(key)
        if not pathlib.Path(meta_path).is_file():
            return run_id, None
        raw_meta = _read_meta_json(meta_path)
        if not raw_meta:
            return run_id, None

        immediate = str(raw_meta.get("rotated_to") or "").strip()
        if immediate:
            leaf = resolve_live_shift_leaf("harness:%s" % key, srv=srv)
            live_target_id = leaf["target_id"] if leaf.get("is_live") else None
            if allow_already_rotated and live_target_id and live_target_id != ("harness:%s" % key):
                target_run_id = (
                    live_target_id.split(":", 1)[1]
                    if live_target_id.startswith("harness:")
                    else live_target_id
                )
                return target_run_id, {
                    "rotated_from": "harness:%s" % key,
                    "rotated_to": live_target_id,
                    "rotation_reason": leaf.get("reason_text") or leaf.get("reason_code") or "Rotated to fresh shift",
                }
            return run_id, {
                "already_rotated": True,
                "rotated_to": immediate,
                "live_target_id": live_target_id,
                "hops": int(leaf.get("hops") or 0),
                "reason_code": leaf.get("reason_code"),
                "reason_text": leaf.get("reason_text"),
            }

        if enriched_meta is not None:
            # wp-fat.3: the reply path hands over its cheap meta read; skip the
            # full enrichment (disk index + live usage + git branch probe).
            enriched = enriched_meta
        else:
            try:
                enriched = srv._enrich_harness_entry(raw_meta, key)
            except Exception:
                enriched = dict(raw_meta)
        canonical_id_pre = "harness:%s" % key
        sessions = _list_harness_sessions_light(srv, canonical_id_pre=canonical_id_pre)
        try:
            is_busy = bool(srv._WARM_POOL.is_busy("harness:%s" % key))
        except Exception:
            is_busy = False
        try:
            pid_alive = bool(srv._pid_alive(raw_meta.get("pid")))
        except Exception:
            pid_alive = False

        eligible, reason_code, reason_text = should_auto_rotate(
            enriched,
            raw_meta_disk=raw_meta,
            sessions=sessions,
            cfg=cfg,
            demo_mode=bool(getattr(srv, "DEMO_MODE", False)),
            is_busy=is_busy,
            pid_alive=pid_alive,
            is_child_busy_fn=srv._WARM_POOL.is_busy,
            trigger="pre_reply",
            srv=srv,
        )
        if not eligible:
            return run_id, None

        if callable(on_rotation_start):
            try:
                on_rotation_start()
            except Exception:
                pass
        try:
            res = rotate_harness_thread(
                key,
                srv=srv,
                reason=reason_code,
                reason_text=reason_text,
                sessions=sessions,
                enriched_meta=enriched,
                skip_result_enrich=True,
            )
        except (OSError, LookupError, RuntimeError):
            return run_id, None
        if res.get("ok") and res.get("new_run_id"):
            return res["new_run_id"], {
                "rotated_from": res.get("old_id") or ("harness:%s" % key),
                "rotated_to": res.get("new_id"),
                "rotation_reason": res.get("reason_text") or reason_text,
            }
    return run_id, None


def maybe_post_turn_auto_rotate(run_id, *, srv):
    """Rotate after a harness turn finished cleanly, if policy says so.

    Safe to call more than once for the same turn: the idempotency guard inside
    :func:`should_auto_rotate` stops a second rotation. Returns the rotation
    result dict, or ``None`` when nothing happened.
    """
    if srv is None:
        return None
    if bool(getattr(srv, "DEMO_MODE", False)):
        return None
    key = str(run_id or "").strip()
    if not key:
        return None
    try:
        cfg = srv._read_wolfeden_config()
    except Exception:
        cfg = {}
    try:
        _ac_enabled, ac_threshold = srv._auto_compact_config(cfg)
    except Exception:
        ac_threshold = 75

    with srv._meta_lock_for(key):
        meta_path, _events = srv._find_harness_files(key)
        if not pathlib.Path(meta_path).is_file():
            return None
        raw_meta = _read_meta_json(meta_path)
        if not raw_meta:
            return None
        if str(raw_meta.get("status") or "").strip().lower() != "done":
            return None
        if str(raw_meta.get("rotated_to") or "").strip():
            return None

        try:
            enriched = srv._enrich_harness_entry(raw_meta, key)
        except Exception:
            enriched = dict(raw_meta)
        stats = enriched.get("stats") if isinstance(enriched.get("stats"), dict) else {}
        try:
            ctx_pct = float((stats or {}).get("context_pct") or 0.0)
        except (TypeError, ValueError):
            ctx_pct = 0.0
        try:
            sessions = srv._list_sessions()
        except Exception:
            sessions = []
        try:
            is_busy = bool(srv._WARM_POOL.is_busy("harness:%s" % key))
        except Exception:
            is_busy = False
        try:
            pid_alive = bool(srv._pid_alive(raw_meta.get("pid")))
        except Exception:
            pid_alive = False

        eligible, reason_code, reason_text = should_auto_rotate(
            enriched,
            raw_meta_disk=raw_meta,
            sessions=sessions,
            cfg=cfg,
            is_busy=is_busy,
            pid_alive=pid_alive,
            is_child_busy_fn=srv._WARM_POOL.is_busy,
            context_pct=ctx_pct,
            auto_compact_threshold_pct=ac_threshold,
            trigger="post_turn",
            srv=srv,
        )
        if not eligible:
            return None
        try:
            res = rotate_harness_thread(
                key,
                srv=srv,
                reason=reason_code,
                reason_text=reason_text,
                sessions=sessions,
                enriched_meta=enriched,
                skip_result_enrich=True,
            )
        except (OSError, LookupError, RuntimeError):
            return None

    if res.get("ok") and res.get("rotated"):
        return res
    return None


__all__ = [
    "DEFAULT_AUTO_ROTATE_ENABLED",
    "DEFAULT_AUTO_ROTATE_MAX_COMPACTIONS",
    "DEFAULT_AUTO_ROTATE_MAX_CHILDREN",
    "MIN_AUTO_ROTATE_MAX_COMPACTIONS",
    "MAX_AUTO_ROTATE_MAX_COMPACTIONS",
    "MIN_AUTO_ROTATE_MAX_CHILDREN",
    "MAX_AUTO_ROTATE_MAX_CHILDREN",
    "ROTATABLE_ROLES",
    "NEVER_ROTATABLE_ROLES",
    "RECALL_CHILD_INDEX_LIMIT",
    "SESSION_CONTEXT_MAX_CHARS",
    "ROTATION_SESSION_CONTEXT_MAX_CHARS",
    "get_auto_rotate_config",
    "validate_auto_rotate_config_updates",
    "is_rotatable_role",
    "inspect_direct_children",
    "format_reason_text",
    "should_auto_rotate",
    "build_rotation_handoff_brief",
    "build_session_start_context",
    "inject_session_start_context",
    "build_rotation_bootstrap_payload",
    "inject_rotation_bootstrap_context",
    "build_launch_bootstrap_payload",
    "inject_launch_bootstrap_context",
    "CLEAR_HANDOFF_MARKER",
    "build_clear_handoff_brief",
    "is_clear_handoff_brief",
    "clear_handoff_body",
    "compose_pending_turn_prompt",
    "update_alpha_roster_thread_link",
    "resolve_session_alpha_handle",
    "carry_over_project_lead_links",
    "rotate_harness_thread",
    "resolve_live_shift_leaf",
    "resolve_active_shift_target",
    "sweep_archive_rotated_shifts",
    "prepare_reply_rotation",
    "maybe_post_turn_auto_rotate",
]
