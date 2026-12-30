"""Alpha-to-Alpha Bridge: cross-project inbox memos, dispatches, replies and audit log.

Only Project Alphas may bridge projects. Two modes exist:

* ``inbox``    — an async memo dropped into the target project's ``inbox.json`` (no wake).
* ``dispatch`` — the same record plus a live wake of the target Lead Alpha Seat.

Targets address a project (``#<project>``), one of its Packs (``#<project>/<pack>``,
payload ``target_pack_id``) or, since wp-bl9.3, one of its registered domain-Alpha
seats directly (``#<project>/@<handle>``, payload ``target_alpha_handle``); an
untargeted message lands on the default mailbox — the resolved Pack's default seat.

Loop safety is enforced in three layers: per-project ``bridge_policy`` toggles, a
``max_dispatch_hops`` ceiling, and a persisted per-``(from, to)`` dispatch cooldown.
Every write is audited to ``~/.wolfepack/bridge-log.jsonl``.

Stdlib only. Storage layout:

* ``<projects_dir>/<project_id>/inbox.json`` — ``{"version": 1, "messages": [...]}``
* ``~/.wolfepack/bridge-log.jsonl``          — one audit event per line
"""

import copy
import datetime
import json
import math
import os
import pathlib
import tempfile
import threading
import time
import uuid

import council as _council
import projects as _projects
import provider_defaults as _provider_defaults

BRIDGE_LOG_PATH = pathlib.Path.home() / ".wolfepack" / "bridge-log.jsonl"
_DEFAULT_BRIDGE_LOG_PATH = BRIDGE_LOG_PATH

DEN_PROJECT_ID = "den"
DEN_PROJECT_SLUG = "den"
DEN_PROJECT_NAME = "WolfeDen (Den Lead)"

VALID_MODES = ("inbox", "dispatch")
VALID_KINDS = ("question", "bug_report", "request", "handoff", "fyi")
VALID_PRIORITIES = ("low", "normal", "high", "urgent")
VALID_STATUSES = ("unread", "acknowledged", "replied", "dismissed")
VALID_REPLY_STATUSES = ("replied", "acknowledged", "dismissed")

MAX_SUBJECT_LEN = 120
MAX_BODY_LEN = 4000
MAX_REPLY_LEN = 1200
MAX_REFS = 20
MAX_INBOX_MESSAGES = 500

INBOX_SCHEMA_VERSION = 1

#: Guards every inbox read/write, the cooldown map and every JSONL append.
_BRIDGE_LOCK = threading.RLock()

#: ``(str(pdir.resolve()), from_key, to_project_id) -> epoch seconds`` of the last dispatch.
_LAST_DISPATCH_TS = {}


class BridgeError(Exception):
    """Base bridge failure carrying an HTTP status, a machine code and extra detail."""

    status_code = 400

    def __init__(self, status_code=None, code="bridge_error", message="", extra=None):
        super().__init__(message or code)
        if status_code is not None:
            self.status_code = int(status_code)
        self.code = code
        self.extra = dict(extra or {})


class BridgePolicyError(BridgeError):
    """The target project's ``bridge_policy`` refuses this mode."""

    status_code = 403

    def __init__(self, status_code=403, code="bridge_policy_denied", message="", extra=None):
        super().__init__(status_code, code, message, extra)


class BridgeLimitError(BridgeError):
    """A hop ceiling or a cooldown window stopped the dispatch."""

    status_code = 429

    def __init__(self, status_code=429, code="bridge_limit_exceeded", message="", extra=None):
        super().__init__(status_code, code, message, extra)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_epoch(value):
    """Parse an ISO-8601 timestamp into epoch seconds, or ``None`` when unusable."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    try:
        return parsed.timestamp()
    except (OSError, OverflowError, ValueError):
        return None


def _pdir(projects_dir=None) -> pathlib.Path:
    return pathlib.Path(_projects._resolve_projects_dir(projects_dir))


def _pdir_key(pdir: pathlib.Path) -> str:
    try:
        return str(pathlib.Path(pdir).resolve())
    except (OSError, RuntimeError, ValueError):
        return str(pdir)


def _resolve_bridge_log_path(log_path=None, projects_dir=None) -> pathlib.Path:
    """Resolve the audit-log path: explicit arg > env > module global > hermetic-test guard."""
    if log_path is not None:
        return pathlib.Path(log_path).expanduser()
    override = os.environ.get("WOLFEPACK_BRIDGE_LOG_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if pathlib.Path(BRIDGE_LOG_PATH) != pathlib.Path(_DEFAULT_BRIDGE_LOG_PATH):
        return pathlib.Path(BRIDGE_LOG_PATH)
    # Hermetic-test guard: a caller that only patched ``projects.PROJECTS_DIR`` must not
    # write into the real home log.
    try:
        resolved_pdir = pathlib.Path(_projects._resolve_projects_dir(projects_dir))
        if resolved_pdir.resolve() != pathlib.Path(_projects._DEFAULT_PROJECTS_DIR).resolve():
            return resolved_pdir.parent / "bridge-log.jsonl"
    except (OSError, RuntimeError, ValueError):
        pass
    return pathlib.Path(BRIDGE_LOG_PATH)


def _inbox_path(project_id, projects_dir=None) -> pathlib.Path:
    return _pdir(projects_dir) / str(project_id) / "inbox.json"


def _read_inbox_unlocked(project_id, projects_dir=None) -> dict:
    """Read one project's inbox; tolerate a legacy bare-list file and missing/corrupt ones."""
    target = _inbox_path(project_id, projects_dir)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"version": INBOX_SCHEMA_VERSION, "messages": []}
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("messages"), list):
        items = raw["messages"]
    else:
        items = []
    messages = [m for m in items if isinstance(m, dict)]
    return {"version": INBOX_SCHEMA_VERSION, "messages": messages}


def _atomic_write_inbox_unlocked(project_id, messages, projects_dir=None) -> None:
    target = _inbox_path(project_id, projects_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": INBOX_SCHEMA_VERSION, "messages": list(messages)}
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _append_log_unlocked(entry: dict, *, log_path=None, projects_dir=None) -> None:
    target = _resolve_bridge_log_path(log_path, projects_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _evict_to_cap_unlocked(messages: list) -> list:
    """Trim to ``MAX_INBOX_MESSAGES``: oldest resolved first, then oldest overall."""
    if len(messages) <= MAX_INBOX_MESSAGES:
        return messages
    kept = list(messages)
    while len(kept) > MAX_INBOX_MESSAGES:
        idx = next(
            (i for i, m in enumerate(kept) if str(m.get("status") or "").strip().lower() != "unread"),
            None,
        )
        if idx is None:
            idx = 0
        kept.pop(idx)
    return kept


def reset_cooldown_cache() -> None:
    """Drop the in-memory dispatch cooldown map (tests and restart simulation)."""
    with _BRIDGE_LOCK:
        _LAST_DISPATCH_TS.clear()


# ---------------------------------------------------------------------------
# Display-name enrichment (wp-4y0.36)
# ---------------------------------------------------------------------------


def enrich_bridge_record_display(rec, alphas=None, *, path=None) -> dict:
    """Stamp live display names onto one bridge record (deep copy; input untouched).

    Resolves ``from_alpha_handle`` / ``to_alpha_handle`` through the Alpha roster —
    canonical handle OR a preserved rename alias — and adds ``from_alpha_name`` /
    ``to_alpha_name`` so historical memos render the Alpha's current name (e.g.
    ``Rook``) instead of a retired handle (``torin``). Falls back cleanly: an
    unresolvable handle falls back to the raw handle string, and an absent handle
    yields an empty name. ``alphas`` lets a caller pass a roster snapshot it
    already loaded; ``None`` lazy-loads it via :mod:`council`.
    """
    if not isinstance(rec, dict):
        return {}
    out = copy.deepcopy(rec)
    roster = alphas if alphas is not None else _council.list_alphas(path=path)
    for side in ("from", "to"):
        handle = str(out.get("%s_alpha_handle" % side) or "").strip()
        if not handle:
            out["%s_alpha_name" % side] = ""
            continue
        resolved = _council.resolve_alpha_display(handle, alphas=roster)
        display = str(resolved.get("display_name") or "").strip()
        name = str(resolved.get("name") or "").strip()
        out["%s_alpha_name" % side] = display or name or handle
    return out


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def build_den_virtual_project(*, path=None, projects_dir=None, den_lead_path=None) -> dict:
    """Return the synthetic project record backing the reserved ``#den`` bridge target."""
    dl = _projects.load_den_lead(path=path, projects_dir=projects_dir, den_lead_path=den_lead_path)
    return {
        "id": DEN_PROJECT_ID,
        "slug": DEN_PROJECT_SLUG,
        "name": DEN_PROJECT_NAME,
        "is_den_virtual": True,
        "status": "active",
        "lead_alpha_handle": dl.get("alpha_handle"),
        "lead_thread_id": dl.get("thread_id"),
        # wp-4y0.70 Must-Fix #1: a neutral/absent stack must resolve through the
        # provider-agnostic chain (den lead -> cfg -> env -> detection) so a
        # configured Neon/Codex machine hydrates with its real stack instead of
        # being stuck on the literal "auto" placeholder.
        "model_stack_id": _provider_defaults.resolve_effective_model_stack_id(
            dl.get("model_stack_id"), den_lead=dl
        ),
        "bridge_policy": dict(_projects.DEFAULT_BRIDGE_POLICY),
    }


def _parse_handle_suffix(suffix, *, raw=""):
    """Split a ``pack/@handle`` or bare ``@handle`` target suffix into ``(pack, handle)``.

    wp-bl9.3 direct domain-Alpha addressing: ``"@handle"``, or ``"<pack>/@handle"``.
    Raises ``ValueError`` on malformed shapes — empty segments, ``@`` inside a
    segment other than at its start, more than one handle segment, a handle that
    is not the last segment, or an empty handle — so callers fail safely instead
    of silently re-interpreting the target.
    """
    segs = [s.strip() for s in str(suffix or "").split("/")]
    if not segs or any(not s for s in segs):
        raise ValueError(f"Invalid bridge target '{raw}': empty segment")
    if any("@" in s and not s.startswith("@") for s in segs):
        raise ValueError(f"Invalid bridge target '{raw}': '@handle' must start a segment")
    handle_idxs = [i for i, s in enumerate(segs) if s.startswith("@")]
    hi = handle_idxs[0]
    if len(handle_idxs) != 1 or hi != len(segs) - 1:
        raise ValueError(
            f"Invalid bridge target '{raw}': the alpha handle must be the single last segment"
        )
    handle_body = segs[hi][1:]
    if "@" in handle_body:
        raise ValueError(f"Invalid bridge target '{raw}': '@' inside the alpha handle")
    handle = handle_body.strip()
    if not handle:
        raise ValueError(f"Invalid bridge target '{raw}': empty alpha handle")
    return (segs[0] if hi == 1 else None), handle


def _normalize_target_handle(value):
    """Strictly normalize one explicitly typed Alpha handle (wp-bl9.3).

    Unlike seat registration (which coerces), an explicitly addressed handle is
    rejected when it does not look like a handle (400 ``alpha_target_invalid``):
    coercing ``"@sara!"`` to ``"@sara"`` could silently address a different seat,
    and an unexpected fallback is never safe. Returns "" for empty input.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        norm = _projects._normalize_handle(text, strict=True)
    except ValueError:
        norm = None
    if not norm:
        raise BridgeError(
            400,
            "alpha_target_invalid",
            f"Invalid alpha handle '{text}'; expected lowercase letters, digits, '-' or '_' (max 24 chars)",
        )
    return norm


def _merge_alpha_handle(inline_handle, payload_handle):
    """Merge the inline ``@handle`` with the payload ``target_alpha_handle``.

    Mirrors the payload-Pack-wins rule for Packs, but two *different* explicit
    handles are ambiguous and fail safely (409 ``alpha_target_conflict``)
    instead of silently picking one. Returns the normalized handle, or "" when
    untargeted.
    """
    inline = _normalize_target_handle(inline_handle)
    payload = _normalize_target_handle(payload_handle)
    if inline and payload and inline != payload:
        raise BridgeError(
            409,
            "alpha_target_conflict",
            f"Bridge target names two different Alpha handles ('@{inline}' inline vs '@{payload}' payload)",
            extra={"inline_handle": inline, "payload_handle": payload},
        )
    return payload or inline


def resolve_bridge_target(
    target,
    *,
    pack_ref=None,
    alpha_handle=None,
    path=None,
    projects_dir=None,
    den_lead_path=None,
):
    """Resolve a bridge target to ``(project, pack, seat)`` (wp-bl9.3).

    Superset of :func:`resolve_project_pack_target`: the same ``"#den"``,
    ``"#<project>"`` and ``"#<project>/<pack>"`` addressing, plus direct
    domain-Alpha addressing ``"#<project>/@<handle>"`` / ``"#<project>/<pack>/@<handle>"``
    and a payload ``alpha_handle`` (``target_alpha_handle``).

    * Untargeted keeps the default mailbox: the resolved Pack's default
      domain-Alpha seat (:func:`projects.resolve_pack_default_domain_alpha`),
      which on a legacy Pack is the seat derived from its lead fields — the
      stamped record is identical to the pre-wp-bl9.3 behavior.
    * An explicit handle must name exactly one effective seat in scope: zero
      matches is 404 ``alpha_target_not_found``; matches spread over several
      Packs without a Pack scope is 409 ``ambiguous_alpha_target``. There is
      never a silent fallback to another seat.
    * ``#den`` keeps resolving to the virtual Den Lead project; an explicit
      handle must name that Den Lead, else 404 ``alpha_target_not_found``.

    The returned project is a deep copy annotated like
    :func:`resolve_project_pack_target``, plus ``resolved_alpha_seat`` /
    ``resolved_alpha_handle`` when a seat resolved; when a handle picks a seat
    in a non-primary Pack, the Pack annotations follow that seat's Pack.
    ``(None, None, None)`` means the project did not match; a Pack the matched
    project does not have raises 404 ``pack_not_found`` as before.
    """
    raw = str(target or "").strip()
    while raw.startswith("#"):
        raw = raw[1:].strip()
    if not raw:
        return None, None, None

    proj_ref = raw
    inline_pack = None
    inline_handle = None
    handle_syntax = False
    if "/" in raw:
        proj_ref, rest = raw.split("/", 1)
        proj_ref = proj_ref.strip()
        if "@" in rest:
            handle_syntax = True
            try:
                inline_pack, inline_handle = _parse_handle_suffix(rest, raw=raw)
            except ValueError as exc:
                raise BridgeError(400, "bridge_target_invalid", str(exc))
        else:
            inline_pack = rest.strip() or None
    handle = _merge_alpha_handle(inline_handle, alpha_handle)

    # Reserved '#den' target: the singleton Den Lead seat — no Packs, no
    # registered domain seats. An explicit handle must name the Den Lead.
    if proj_ref.lower() == DEN_PROJECT_SLUG and inline_pack is None:
        den_proj = build_den_virtual_project(
            path=path, projects_dir=projects_dir, den_lead_path=den_lead_path
        )
        if handle:
            dl_handle = _projects._normalize_handle(den_proj.get("lead_alpha_handle")) or ""
            if handle != dl_handle:
                raise BridgeError(
                    404,
                    "alpha_target_not_found",
                    f"Alpha '@{handle}' is not the Den Lead seat (@{dl_handle or 'unconfigured'})",
                    extra={"handle": handle, "project_id": DEN_PROJECT_ID},
                )
        return den_proj, None, None

    explicit_pack = str(pack_ref or "").strip() or inline_pack or None
    if handle_syntax:
        # '@' is never legal inside a Pack id/slug: look up the clean project
        # part with the merged Pack scope instead of the raw string.
        lookup_target, lookup_pack_ref = proj_ref, explicit_pack
    else:
        lookup_target, lookup_pack_ref = raw, pack_ref
    proj, pack = _projects.resolve_project_and_pack(
        lookup_target, pack_ref=lookup_pack_ref, path=path, projects_dir=projects_dir
    )
    if proj is None:
        return None, None, None
    if explicit_pack and pack is None:
        raise BridgeError(
            404,
            "pack_not_found",
            f"Pack '{explicit_pack}' not found in project '{proj.get('slug') or proj.get('id')}'",
            extra={"project_id": proj.get("id"), "pack_ref": explicit_pack},
        )
    proj_copy = copy.deepcopy(proj)
    if pack is not None:
        proj_copy["resolved_pack"] = copy.deepcopy(pack)
        proj_copy["resolved_pack_id"] = pack["id"]
        proj_copy["resolved_pack_slug"] = pack["slug"]
        # Mirror the resolved Pack's seat so callers land on that Pack's Lead Alpha.
        proj_copy["lead_alpha_handle"] = pack.get("lead_alpha_handle")
        proj_copy["lead_thread_id"] = pack.get("lead_thread_id")
        proj_copy["model_stack_id"] = pack.get("model_stack_id") or proj_copy.get("model_stack_id")

    seat = None
    if handle:
        seats = _projects.list_project_domain_alphas(proj)
        if explicit_pack and pack is not None:
            seats = [s for s in seats if s.get("pack_id") == pack.get("id")]
        matches = [s for s in seats if str(s.get("handle") or "") == handle]
        if not matches:
            scope = f" in Pack '{explicit_pack}'" if (explicit_pack and pack is not None) else ""
            raise BridgeError(
                404,
                "alpha_target_not_found",
                f"Alpha '@{handle}' is not a registered seat of project "
                f"'{proj.get('slug') or proj.get('id')}'{scope}",
                extra={"handle": handle, "project_id": proj.get("id")},
            )
        if len(matches) > 1:
            raise BridgeError(
                409,
                "ambiguous_alpha_target",
                f"Alpha '@{handle}' seats multiple Packs of project "
                f"'{proj.get('slug') or proj.get('id')}'; scope the target with a Pack",
                extra={
                    "handle": handle,
                    "project_id": proj.get("id"),
                    "pack_ids": [str(s.get("pack_id") or "") for s in matches],
                },
            )
        seat = matches[0]
        seat_pack_id = str(seat.get("pack_id") or "")
        if seat_pack_id and seat_pack_id != str(proj_copy.get("resolved_pack_id") or ""):
            seat_pack = _projects.get_project_pack(proj, seat_pack_id)
            if seat_pack is not None:
                proj_copy["resolved_pack"] = copy.deepcopy(seat_pack)
                proj_copy["resolved_pack_id"] = seat_pack["id"]
                proj_copy["resolved_pack_slug"] = seat_pack.get("slug") or ""
    elif pack is not None:
        seat = _projects.resolve_pack_default_domain_alpha(pack)
    if seat is not None:
        seat = copy.deepcopy(seat)
        proj_copy["resolved_alpha_seat"] = copy.deepcopy(seat)
        proj_copy["resolved_alpha_handle"] = str(seat.get("handle") or "")
    return proj_copy, copy.deepcopy(pack), seat


def seat_thread_identities(project, *, pack_id=None):
    """Ordered ``(thread_id, handle)`` pairs for a Pack's registered seats (wp-bl9.3).

    The lead-mirror thread comes first (legacy continuity), then every
    registered domain-Alpha seat thread, deduplicated; empty threads are
    skipped. ``pack_id`` scopes to one Pack; without it the project's
    resolved/primary Pack decides — the same rule :func:`resolve_bridge_target`
    uses. Den Lead sovereignty asks "is ANY registered seat of this Pack
    live?" through this enumeration, so seat ``role`` never filters the answer.
    """
    proj = project if isinstance(project, dict) else {}
    if pack_id:
        pack = _projects.get_project_pack(proj, pack_id)
    elif isinstance(proj.get("resolved_pack"), dict):
        pack = proj.get("resolved_pack")
    else:
        pack = _projects.get_primary_pack(proj)
    out = []
    seen = set()

    def _norm_handle(value):
        return str(value or "").strip().lstrip("@").strip().lower()

    lead_tid = str(
        (pack or {}).get("lead_thread_id") or ("" if pack_id else proj.get("lead_thread_id")) or ""
    ).strip()
    if lead_tid and lead_tid not in seen:
        seen.add(lead_tid)
        out.append((lead_tid, _norm_handle((pack or {}).get("lead_alpha_handle"))))
    for seat in _projects.list_pack_domain_alphas(pack):
        tid = str(seat.get("thread_id") or "").strip()
        if tid and tid not in seen:
            seen.add(tid)
            out.append((tid, _norm_handle(seat.get("handle"))))
    return out


def resolve_seat_thread(target_proj, seat=None):
    """The thread id a bridge record should stamp for the resolved target seat.

    The seat's registered thread when it carries one; the Pack's lead mirror
    only for the *default* seat (where both describe the same seat); empty for
    an unbound non-default seat — never another seat's thread. With no seat at
    all, the project's lead mirror (legacy behavior).
    """
    proj = target_proj if isinstance(target_proj, dict) else {}
    if seat is None:
        seat = proj.get("resolved_alpha_seat")
    if not isinstance(seat, dict) or not seat:
        return str(proj.get("lead_thread_id") or "").strip()
    tid = str(seat.get("thread_id") or "").strip()
    if tid:
        return tid
    if seat.get("is_default"):
        pack = proj.get("resolved_pack") if isinstance(proj.get("resolved_pack"), dict) else None
        return str((pack or {}).get("lead_thread_id") or proj.get("lead_thread_id") or "").strip()
    return ""


def resolve_project_pack_target(target, *, pack_ref=None, path=None, projects_dir=None, den_lead_path=None):
    """Resolve a bridge target to ``(project, pack)`` with Multi-Pack addressing.

    ``target`` may be ``"#den"``, ``"#<project>"``, ``"proj_<id>"`` or an inline
    ``"#<project>/<pack>"`` reference; ``pack_ref`` (e.g. a payload ``target_pack_id``)
    wins over the inline suffix. Matching covers exact id, case-insensitive slug and
    legacy slug alias (spec §4.2). The returned project is a deep copy annotated with
    ``resolved_pack`` / ``resolved_pack_id`` / ``resolved_pack_slug`` and the resolved
    Pack's Lead Alpha seat mirrored onto the top-level fields, so downstream callers
    automatically target that Pack's seat. ``#den`` resolves to the virtual Den
    project with ``pack=None``.

    Returns ``(None, None)`` when the project does not match; raises
    :class:`BridgeError` (404 ``pack_not_found``) when an explicit Pack reference
    names a Pack the matched project does not have.

    wp-bl9.3: a thin wrapper over :func:`resolve_bridge_target` (no handle given,
    so the seat dimension is unused); behavior is unchanged.
    """
    proj, pack, _seat = resolve_bridge_target(
        target,
        pack_ref=pack_ref,
        path=path,
        projects_dir=projects_dir,
        den_lead_path=den_lead_path,
    )
    return proj, pack


def resolve_project_target(target, *, pack_ref=None, path=None, projects_dir=None, den_lead_path=None):
    """Resolve ``"#den"`` / ``"#wolfepack"`` / ``"wolfepack"`` / ``"proj_a1b2c3d4"`` to a project dict.

    Backwards-compatible wrapper around :func:`resolve_project_pack_target`: returns the
    annotated project (primary Pack resolved; ``#den`` virtual project) or ``None``. An
    explicit ``/<pack>`` suffix or ``pack_ref`` that does not exist on a matched project
    raises :class:`BridgeError` (404 ``pack_not_found``), so callers can distinguish
    "project not found" (``None``) from "pack not found" (error).
    """
    proj, _pack = resolve_project_pack_target(
        target,
        pack_ref=pack_ref,
        path=path,
        projects_dir=projects_dir,
        den_lead_path=den_lead_path,
    )
    return proj


# ---------------------------------------------------------------------------
# Payload validation
# ---------------------------------------------------------------------------


def _clean_refs(value) -> list:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("refs must be a list of strings")
    refs = []
    for entry in value:
        if len(refs) >= MAX_REFS:
            break
        text = str(entry or "").strip()
        if not text:
            continue
        refs.append(text[:240])
    return refs


def normalize_bridge_payload(payload, *, mode) -> dict:
    """Validate and normalize a bridge request body into clean record fields."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid bridge mode '{mode}'; expected one of {VALID_MODES}")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    subject = str(payload.get("subject") or "").strip()
    if not subject:
        raise ValueError("subject is required")
    if len(subject) > MAX_SUBJECT_LEN:
        raise ValueError(f"subject must be {MAX_SUBJECT_LEN} characters or fewer")

    body = str(payload.get("body") or "").strip()
    if not body:
        raise ValueError("body is required")
    if len(body) > MAX_BODY_LEN:
        raise ValueError(f"body must be {MAX_BODY_LEN} characters or fewer")

    kind = str(payload.get("kind") or "").strip() or "fyi"
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid kind '{kind}'; expected one of {VALID_KINDS}")

    priority = str(payload.get("priority") or "").strip() or "normal"
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"Invalid priority '{priority}'; expected one of {VALID_PRIORITIES}")

    refs = _clean_refs(payload.get("refs"))

    raw_hop = payload.get("hop_count", 1)
    if isinstance(raw_hop, bool) or not isinstance(raw_hop, int):
        raise ValueError("hop_count must be an integer")
    if raw_hop < 1:
        raise ValueError("hop_count must be 1 or greater")

    return {
        "kind": kind,
        "priority": priority,
        "subject": subject,
        "body": body,
        "refs": refs,
        "hop_count": raw_hop,
    }


# ---------------------------------------------------------------------------
# Policy, hop limit and cooldown
# ---------------------------------------------------------------------------


def _policy(target_project) -> dict:
    policy = target_project.get("bridge_policy") if isinstance(target_project, dict) else None
    if not isinstance(policy, dict):
        return dict(_projects.DEFAULT_BRIDGE_POLICY)
    merged = dict(_projects.DEFAULT_BRIDGE_POLICY)
    merged.update(policy)
    return merged


def _last_dispatch_ts_unlocked(pid, from_key, projects_dir) -> float:
    """Latest recorded dispatch epoch for this (from, to) pair, read back from disk."""
    latest = None
    for message in _read_inbox_unlocked(pid, projects_dir)["messages"]:
        if str(message.get("mode") or "") != "dispatch":
            continue
        if str(message.get("from_project_id") or "_human_") != from_key:
            continue
        ts = _parse_iso_epoch(message.get("created_at"))
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    return latest


def check_bridge_policy(to_project, mode, *, from_project_id="", hop_count=1, projects_dir=None, now=None) -> None:
    """Raise :class:`BridgePolicyError` / :class:`BridgeLimitError` when a bridge is refused."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid bridge mode '{mode}'; expected one of {VALID_MODES}")
    target_label = str(to_project.get("name") or to_project.get("id") or "").strip()
    policy = _policy(to_project)

    if mode == "inbox":
        if not policy.get("allow_incoming_inbox", True):
            raise BridgePolicyError(
                403,
                "bridge_inbox_disabled",
                f"Project '{target_label}' does not allow incoming bridge inbox memos",
            )
        return

    if not policy.get("allow_incoming_dispatch", True):
        raise BridgePolicyError(
            403,
            "bridge_dispatch_disabled",
            f"Project '{target_label}' does not allow incoming bridge dispatches",
        )

    max_hops = int(policy.get("max_dispatch_hops", 2))
    if hop_count > max_hops:
        raise BridgeLimitError(
            429,
            "bridge_hop_limit_exceeded",
            f"Dispatch hop_count {hop_count} exceeds max_dispatch_hops ({max_hops})",
            extra={"hop_count": hop_count, "max_dispatch_hops": max_hops},
        )

    cooldown_sec = int(policy.get("dispatch_cooldown_sec", 30))
    if cooldown_sec <= 0:
        return

    now_ts = float(time.time() if now is None else now)
    from_key = str(from_project_id or "").strip() or "_human_"
    pdir = _pdir(projects_dir)
    to_pid = to_project["id"]

    with _BRIDGE_LOCK:
        mem_ts = _LAST_DISPATCH_TS.get((_pdir_key(pdir), from_key, to_pid))
        disk_ts = _last_dispatch_ts_unlocked(to_pid, from_key, projects_dir)

    candidates = [ts for ts in (mem_ts, disk_ts) if ts is not None]
    if not candidates:
        return
    last_ts = max(candidates)
    elapsed = now_ts - last_ts
    if 0 <= elapsed < cooldown_sec:
        retry_after = max(1, int(math.ceil(cooldown_sec - elapsed)))
        raise BridgeLimitError(
            429,
            "bridge_cooldown_active",
            f"Dispatch cooldown active ({cooldown_sec}s between dispatches from {from_key} to {to_pid})",
            extra={"retry_after_sec": retry_after, "dispatch_cooldown_sec": cooldown_sec},
        )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def create_bridge_message(
    to_project,
    payload,
    *,
    mode,
    from_project_id="",
    from_project_name="",
    from_alpha_handle="",
    from_thread_id="",
    to_alpha_handle=None,
    to_thread_id="",
    to_pack_id=None,
    to_pack_slug=None,
    bridge_id=None,
    policy_checked=False,
    projects_dir=None,
    log_path=None,
    now=None,
    alphas=None,
) -> dict:
    """Record one inbox memo or dispatch, append the audit line, and return the record.

    ``bridge_id`` lets a caller pin the record id (dispatch pre-generates one so the
    live-wake envelope and the persisted record share an id); otherwise one is minted.
    ``policy_checked=True`` skips the inner policy check when the caller already
    validated policy and completed an irreversible seat boot carrying the envelope.
    ``to_pack_id`` / ``to_pack_slug`` stamp the addressed Pack (spec §4.2); when omitted
    they fall back to the target project's resolved/primary Pack. ``alphas`` is an
    optional roster snapshot used to stamp ``from_alpha_name`` / ``to_alpha_name``
    (wp-4y0.36) onto the persisted record.

    wp-bl9.3: when the target project carries a ``resolved_alpha_seat`` annotation
    (from :func:`resolve_bridge_target`), the record stamps that seat's handle and
    domain as ``to_alpha_handle`` / ``to_alpha_domain``; an explicit ``to_alpha_handle``
    still wins. Untargeted records keep stamping the default seat, which on a legacy
    Pack is the lead mirror — identical to the pre-wp-bl9.3 behavior.
    """
    pinned_id = str(bridge_id or "").strip()
    if pinned_id and not pinned_id.startswith("brg_"):
        pinned_id = ""
    clean = normalize_bridge_payload(payload, mode=mode)
    resolved_pack = to_project.get("resolved_pack")
    if not isinstance(resolved_pack, dict):
        resolved_pack = {}
    seat = to_project.get("resolved_alpha_seat")
    if not isinstance(seat, dict):
        seat = None
    resolved_pack_id = str(
        to_pack_id or to_project.get("resolved_pack_id") or to_project.get("primary_pack_id") or ""
    ).strip()
    resolved_pack_slug = str(
        to_pack_slug or to_project.get("resolved_pack_slug") or resolved_pack.get("slug") or ""
    ).strip()
    if to_alpha_handle is not None:
        clean_to_handle = to_alpha_handle
    elif seat is not None and str(seat.get("handle") or "").strip():
        clean_to_handle = str(seat.get("handle") or "").strip()
    else:
        clean_to_handle = resolved_pack.get("lead_alpha_handle") or to_project.get("lead_alpha_handle") or ""
    with _BRIDGE_LOCK:
        if not policy_checked:
            check_bridge_policy(
                to_project,
                mode,
                from_project_id=from_project_id,
                hop_count=clean["hop_count"],
                projects_dir=projects_dir,
                now=now,
            )
        to_pid = to_project["id"]
        record = {
            "id": pinned_id or ("brg_" + uuid.uuid4().hex[:10]),
            "mode": mode,
            "from_project_id": from_project_id,
            "from_project_name": from_project_name,
            "from_alpha_handle": from_alpha_handle,
            "from_thread_id": from_thread_id,
            "to_project_id": to_pid,
            "to_project_name": to_project.get("name") or to_pid,
            "to_pack_id": resolved_pack_id,
            "to_pack_slug": resolved_pack_slug,
            "to_alpha_handle": clean_to_handle,
            "to_alpha_domain": str((seat or {}).get("domain") or "").strip(),
            "to_thread_id": to_thread_id,
            "kind": clean["kind"],
            "priority": clean["priority"],
            "subject": clean["subject"],
            "body": clean["body"],
            "refs": list(clean["refs"]),
            "hop_count": clean["hop_count"],
            "status": "unread",
            "reply": None,
            "created_at": _now_iso(),
            "resolved_at": None,
        }
        # wp-4y0.36: stamp the sender/receiver display names at write time so the
        # inbox record, the audit line and the returned record all carry them.
        record = enrich_bridge_record_display(record, alphas=alphas)

        inbox = _read_inbox_unlocked(to_pid, projects_dir)
        messages = list(inbox["messages"])
        messages.append(record)
        messages = _evict_to_cap_unlocked(messages)
        _atomic_write_inbox_unlocked(to_pid, messages, projects_dir)

        if mode == "dispatch":
            now_ts = float(time.time() if now is None else now)
            from_key = str(from_project_id or "").strip() or "_human_"
            _LAST_DISPATCH_TS[(_pdir_key(_pdir(projects_dir)), from_key, to_pid)] = now_ts

        _append_log_unlocked({"event": mode, **record}, log_path=log_path, projects_dir=projects_dir)
    return copy.deepcopy(record)


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def unread_inbox_count(project_id, *, projects_dir=None) -> int:
    """Count ``status == "unread"`` messages in one project's inbox (0 when absent)."""
    pid = str(project_id or "").strip()
    if not pid:
        return 0
    with _BRIDGE_LOCK:
        inbox = _read_inbox_unlocked(pid, projects_dir)
    return sum(1 for m in inbox["messages"] if str(m.get("status") or "").strip().lower() == "unread")


def _normalize_status_filter(status) -> str:
    text = str(status or "").strip().lower() or "all"
    if text == "all":
        return "all"
    if text in VALID_STATUSES:
        return text
    raise ValueError(f"Invalid status '{status}'; expected one of {VALID_STATUSES} or 'all'")


def _limit_of(limit, default=100) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(500, value))


def list_inbox(project_id, *, status="unread", limit=100, pack_id=None, projects_dir=None, alphas=None) -> list:
    """Return one project's inbox newest-first, optionally filtered by status or Pack.

    wp-4y0.36: every returned record carries live ``from_alpha_name`` /
    ``to_alpha_name`` display names (resolved through the roster incl. rename
    aliases), so historical memos never drift back to a retired handle.
    """
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("Invalid project id")
    wanted = _normalize_status_filter(status)
    cap = _limit_of(limit)
    pack_filter = str(pack_id or "").strip()
    with _BRIDGE_LOCK:
        messages = list(_read_inbox_unlocked(pid, projects_dir)["messages"])
    if wanted != "all":
        messages = [m for m in messages if str(m.get("status") or "").strip().lower() == wanted]
    if pack_filter:
        messages = [m for m in messages if str(m.get("to_pack_id") or "").strip() == pack_filter]
    messages.reverse()
    roster = alphas if alphas is not None else _council.list_alphas()
    return [enrich_bridge_record_display(m, roster) for m in messages[:cap]]


def get_bridge_message(project_id, bridge_id, *, projects_dir=None, alphas=None):
    """Return one message by id (display-name enriched), or ``None``."""
    pid = str(project_id or "").strip()
    bid = str(bridge_id or "").strip()
    if not pid or not bid:
        return None
    with _BRIDGE_LOCK:
        for message in _read_inbox_unlocked(pid, projects_dir)["messages"]:
            if str(message.get("id") or "") == bid:
                return enrich_bridge_record_display(message, alphas)
    return None


# ---------------------------------------------------------------------------
# Reply
# ---------------------------------------------------------------------------


def reply_bridge_message(
    project_id,
    bridge_id,
    *,
    status=None,
    reply=None,
    replied_by_handle="",
    replied_by_thread_id="",
    projects_dir=None,
    log_path=None,
    alphas=None,
) -> dict:
    """Mark one inbox message replied/acknowledged/dismissed and route the answer back."""
    pid = str(project_id or "").strip()
    bid = str(bridge_id or "").strip()
    if not pid or not bid:
        raise ValueError("Invalid project id or bridge id")

    reply_text = None
    if reply is not None:
        if not isinstance(reply, str):
            raise ValueError("reply must be a string")
        reply_text = reply.strip()
        if len(reply_text) > MAX_REPLY_LEN:
            raise ValueError(f"reply must be {MAX_REPLY_LEN} characters or fewer")

    requested = str(status or "").strip().lower()
    if requested:
        if requested not in VALID_REPLY_STATUSES:
            raise ValueError(f"Invalid status '{status}'; expected one of {VALID_REPLY_STATUSES}")
        next_status = requested
    else:
        next_status = "replied" if reply_text else "acknowledged"

    with _BRIDGE_LOCK:
        inbox = _read_inbox_unlocked(pid, projects_dir)
        messages = list(inbox["messages"])
        rec = next((m for m in messages if str(m.get("id") or "") == bid), None)
        if rec is None:
            raise LookupError(f"Bridge message not found: {bid}")
        rec["status"] = next_status
        rec["resolved_at"] = _now_iso()
        if reply_text:
            rec["reply"] = reply_text
        _atomic_write_inbox_unlocked(pid, messages, projects_dir)
        _append_log_unlocked(
            enrich_bridge_record_display(
                {
                    "event": "reply",
                    "bridge_id": rec["id"],
                    "id": rec["id"],
                    "from_project_id": rec["from_project_id"],
                    "to_project_id": rec["to_project_id"],
                    "from_alpha_handle": rec["from_alpha_handle"],
                    "to_alpha_handle": rec["to_alpha_handle"],
                    "to_alpha_domain": rec.get("to_alpha_domain") or "",
                    "replied_by_handle": replied_by_handle,
                    "replied_by_thread_id": replied_by_thread_id,
                    "status": next_status,
                    "subject": rec["subject"],
                    "reply": rec["reply"],
                    "created_at": rec["resolved_at"],
                },
                alphas,
            ),
            log_path=log_path,
            projects_dir=projects_dir,
        )
        return enrich_bridge_record_display(rec, alphas)


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


def record_den_direct_wake(
    *,
    to_project_id,
    to_project_name="",
    to_thread_id="",
    from_alpha_handle="",
    from_thread_id="",
    detail="",
    to_pack_id="",
    projects_dir=None,
    log_path=None,
) -> dict:
    """Append a ``mode: "den_direct_wake"`` audit entry to ``bridge-log.jsonl``."""
    entry = {
        "event": "den_direct_wake",
        "mode": "den_direct_wake",
        "id": "brg_" + uuid.uuid4().hex[:10],
        "from_project_id": DEN_PROJECT_ID,
        "from_project_name": DEN_PROJECT_NAME,
        "from_alpha_handle": str(from_alpha_handle or "").strip(),
        "from_thread_id": str(from_thread_id or "").strip(),
        "to_project_id": str(to_project_id or "").strip(),
        "to_pack_id": str(to_pack_id or "").strip(),
        "to_project_name": str(to_project_name or to_project_id or "").strip(),
        "to_thread_id": str(to_thread_id or "").strip(),
        "detail": str(detail or "").strip()[:400],
        "created_at": _now_iso(),
    }
    with _BRIDGE_LOCK:
        _append_log_unlocked(entry, log_path=log_path, projects_dir=projects_dir)
    return copy.deepcopy(entry)


def list_bridge_log(*, limit=100, project_id=None, log_path=None, projects_dir=None, alphas=None) -> list:
    """Return the global bridge audit feed newest-first, optionally scoped to one project.

    wp-4y0.36: entries are display-name enriched on read, so audit lines written
    before an Alpha rename still show the Alpha's current name.
    """
    cap = _limit_of(limit)
    target = _resolve_bridge_log_path(log_path, projects_dir)
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    pid = str(project_id or "").strip()
    events = []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            entry = json.loads(text)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if pid and str(entry.get("from_project_id") or "") != pid and str(entry.get("to_project_id") or "") != pid:
            continue
        events.append(entry)
    events.reverse()
    roster = alphas if alphas is not None else _council.list_alphas()
    return [enrich_bridge_record_display(e, roster) for e in events[:cap]]


# ---------------------------------------------------------------------------
# Envelope formatting
# ---------------------------------------------------------------------------


def format_dispatch_envelope(record, *, max_dispatch_hops=2) -> str:
    """Compact live-wake envelope for a dispatched bridge message."""
    refs = ", ".join(str(r) for r in (record.get("refs") or [])) or "-"
    handle = str(record.get("from_alpha_handle") or "").strip()
    name = str(record.get("from_alpha_name") or "").strip()
    sender = str(record.get("from_project_name") or record.get("from_project_id") or "")
    if handle and name and name.lower() != handle.lower():
        # wp-4y0.36: show the Alpha's live display name next to the historical handle.
        sender = f"{sender} ({name} @{handle})"
    elif handle:
        sender = f"{sender} (@{handle})"
    reply_endpoint = f"POST /api/projects/{record.get('to_project_id')}/bridge/{record.get('id')}/reply"
    pack_label = str(record.get("to_pack_slug") or record.get("to_pack_id") or "").strip()
    # wp-bl9.3: name the addressed seat (handle, display name, domain) so a woken
    # Alpha knows exactly which domain seat the dispatch belongs to.
    to_handle = str(record.get("to_alpha_handle") or "").strip()
    to_label = ""
    if to_handle:
        to_label = f"@{to_handle}"
        to_name = str(record.get("to_alpha_name") or "").strip()
        if to_name and to_name.lower() != to_handle.lower():
            to_label += f" ({to_name})"
        to_domain = str(record.get("to_alpha_domain") or "").strip()
        if to_domain:
            to_label += f" domain:{to_domain}"
    lines = [
        "[Cross-Project Bridge Dispatch | Alpha-to-Alpha]",
        f"id: {record.get('id')}",
        f"from: {sender}",
    ]
    if to_label:
        lines.append(f"to: {to_label}")
    if pack_label:
        lines.append(f"pack: {pack_label}")
    lines += [
        f"kind: {record.get('kind')} | priority: {record.get('priority')}",
        f"hops: {record.get('hop_count')}/{max_dispatch_hops}",
        f"subject: {record.get('subject')}",
        f"body: {record.get('body')}",
        f"refs: {refs}",
        f"reply: {reply_endpoint}",
        "Note: reply asynchronously via the endpoint above; do not loop-dispatch back to the sender.",
    ]
    return "\n".join(lines)


def format_reply_note(record) -> str:
    """Compact note posted back into the sending Alpha's thread."""
    handle = str(record.get("to_alpha_handle") or "").strip()
    name = str(record.get("to_alpha_name") or "").strip()
    receiver = str(record.get("to_project_name") or record.get("to_project_id") or "")
    if handle and name and name.lower() != handle.lower():
        # wp-4y0.36: show the Alpha's live display name next to the historical handle.
        receiver = f"{receiver} ({name} @{handle})"
    elif handle:
        receiver = f"{receiver} (@{handle})"
    lines = [
        "[Cross-Project Bridge Reply | do not loop-dispatch]",
        f"id: {record.get('id')}",
        f"to: {receiver}",
        f"subject: {record.get('subject')}",
        f"status: {record.get('status')}",
        f"reply: {record.get('reply') or '-'}",
    ]
    return "\n".join(lines)


def format_unread_inbox_hint(project_id, count) -> str:
    """One-line header hint injected when a project Alpha has unread memos."""
    return (
        f"[Project Inbox: {count} unread cross-project memo(s) — "
        f"check GET /api/projects/{project_id}/bridge/inbox]"
    )


__all__ = [
    "BRIDGE_LOG_PATH",
    "BridgeError",
    "BridgeLimitError",
    "BridgePolicyError",
    "DEN_PROJECT_ID",
    "DEN_PROJECT_NAME",
    "DEN_PROJECT_SLUG",
    "INBOX_SCHEMA_VERSION",
    "MAX_BODY_LEN",
    "MAX_INBOX_MESSAGES",
    "MAX_REFS",
    "MAX_REPLY_LEN",
    "MAX_SUBJECT_LEN",
    "VALID_KINDS",
    "VALID_MODES",
    "VALID_PRIORITIES",
    "VALID_REPLY_STATUSES",
    "VALID_STATUSES",
    "build_den_virtual_project",
    "check_bridge_policy",
    "create_bridge_message",
    "enrich_bridge_record_display",
    "format_dispatch_envelope",
    "format_reply_note",
    "format_unread_inbox_hint",
    "get_bridge_message",
    "list_bridge_log",
    "list_inbox",
    "normalize_bridge_payload",
    "record_den_direct_wake",
    "reply_bridge_message",
    "reset_cooldown_cache",
    "resolve_bridge_target",
    "resolve_project_pack_target",
    "resolve_project_target",
    "resolve_seat_thread",
    "seat_thread_identities",
    "unread_inbox_count",
]
