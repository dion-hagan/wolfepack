"""Den Lead seat identity preservation across failover, /clear and shift rotation (wp-89m).

The Den Lead (Meta-Alpha) seat is a *persona* seat: a human renames its thread
(``"Sara · Den Lead"``) and that custom title is part of the seat's identity.
Every path that mints a successor Den Lead thread must carry that identity over:

* model-stack failover (``server._rotate_den_lead_on_failover``),
* a manual ``/clear`` and the automatic compaction-limit Fresh Shift
  (``thread_rotation.rotate_harness_thread``),
* shift rotation in general.

Historically the failover path spawned its successor with the fixed label
``"Den Lead · Failover Rotation"`` and never moved ``display_title``,
``is_renamed`` or the ``custom_titles`` override. The successor therefore fell
through to ``server._smart_title`` -> ``_alpha_identity``, which has no Den Lead
concept and answers with its hardcoded default Alpha name ``"Wolfe"`` — the
custom ``"Sara · Den Lead"`` title was silently replaced (incident
``brg_106935b6d1``, the first Neon -> Codex Den Lead rotation).

This module owns title resolution and identity carry-over so the monolith stays
thin (repo ``CLAUDE.md`` section 22). It talks to the server module through
``srv`` and never imports it back. Stdlib only.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re

#: Suffix every auto-derived Den Lead title carries, mirroring
#: ``server._boot_den_lead_seat`` ("%s · Den Lead" % alpha name).
DEN_LEAD_TITLE_SUFFIX = "Den Lead"

#: Last-resort title for a Den Lead seat whose persona cannot be resolved. It is
#: deliberately role-shaped, never an Alpha name: defaulting to a hardcoded
#: "Wolfe" is exactly the bug this module exists to prevent.
DEFAULT_DEN_LEAD_TITLE = "Den Lead"

#: Auto-generated labels that carry no identity and must never win over the
#: persona. Every "Den Lead"/"den-lead"/"Den Lead · <anything>" shape is caught
#: by :data:`_GENERIC_DEN_LEAD_RE`; only the role aliases need listing.
_GENERIC_DEN_LEAD_TITLES = frozenset({"meta-alpha", "meta alpha"})

#: Any label that merely *starts* with the role name ("Den Lead", "den-lead",
#: "Den Lead · Failover Rotation") is auto-generated scaffolding, not a rename.
_GENERIC_DEN_LEAD_RE = re.compile(r"^den[\s_-]*lead\b", re.I)

#: Leading emoji / punctuation before a persona name ("🦊 Sara", "🐺 Kestrel").
_TITLE_PREFIX_RE = re.compile(r"^[^A-Za-z0-9]+")


def is_generic_den_lead_title(text) -> bool:
    """True when ``text`` is auto-generated Den Lead scaffolding, not an identity.

    ``"Den Lead · Failover Rotation"`` and ``"Den Lead"`` are scaffolding;
    ``"Sara · Den Lead"`` and ``"🦊 Sara"`` are identities.
    """
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if low in _GENERIC_DEN_LEAD_TITLES:
        return True
    # "Den Lead · <anything>" is the failover/takeover scaffolding shape.
    return bool(_GENERIC_DEN_LEAD_RE.match(low))


def _persona_name(alpha_handle, *, srv=None) -> str:
    """Display name of the configured Den Lead persona, or ``""`` when unknown."""
    handle = str(alpha_handle or "").strip().lstrip("@").lower()
    if not handle:
        return ""
    council = getattr(srv, "_council", None)
    find_alpha = getattr(council, "find_alpha", None)
    if callable(find_alpha):
        try:
            alpha = find_alpha(handle)
        except Exception:
            alpha = None
        if isinstance(alpha, dict):
            name = " ".join(str(alpha.get("name") or "").split()).strip()
            if name:
                return name
    # No roster entry: a capitalized handle is still a better identity than a
    # role-shaped placeholder.
    return handle[:1].upper() + handle[1:]


def persona_den_lead_title(alpha_handle, *, srv=None) -> str:
    """``"<Persona> · Den Lead"`` for the configured seat, else ``""``."""
    name = _persona_name(alpha_handle, srv=srv)
    if not name:
        return ""
    return "%s · %s" % (name, DEN_LEAD_TITLE_SUFFIX)


def _carries_persona(text, name) -> bool:
    """True when ``text`` already names the persona (``"🦊 Sara"``, ``"Sara · Den Lead"``)."""
    needle = " ".join(str(name or "").split()).strip()
    if not needle:
        return False
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return False
    bare = _TITLE_PREFIX_RE.sub("", cleaned).strip()
    pattern = r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(needle)
    return bool(re.search(pattern, bare, re.I))


def _outgoing_aliases(srv, old_thread, aliases):
    """Extra ids the retired seat was known by (runtime aliases from its meta)."""
    keys = [str(old_thread or "").strip()]
    keys.extend(str(a).strip() for a in (aliases or ()) if str(a or "").strip())
    keys = [k for k in keys if k]
    if len(keys) > 1:
        return keys
    tid = keys[0] if keys else ""
    if not tid.startswith("harness:"):
        return keys
    finder = getattr(srv, "_find_harness_files", None)
    if not callable(finder):
        return keys
    run_id = tid.split(":", 1)[1].strip()
    if not run_id:
        return keys
    try:
        meta_path, _events = finder(run_id)
        raw = _meta_field(meta_path, "alias_ids")
    except Exception:
        raw = None
    for alias in raw or ():
        text = str(alias or "").strip()
        if text and text not in keys:
            keys.append(text)
    return keys


def resolve_den_lead_successor_title(
    srv,
    old_thread,
    *,
    meta=None,
    entry=None,
    aliases=(),
    den_lead=None,
    override=None,
    custom_titles=None,
):
    """Best title for the Den Lead thread that succeeds ``old_thread``.

    Precedence, most authoritative first:

    1. ``override`` — an explicit title handed in by the caller (``/clear``).
    2. ``custom_titles[old_thread]`` (or an alias) — the human's rename.
    3. ``meta["display_title"]`` when the outgoing shift is marked renamed.
    4. ``meta["display_title"]`` / ``entry["display_title"]`` / ``meta["label"]``
       when it already names the persona.
    5. ``"<Persona> · Den Lead"`` from the configured ``alpha_handle``.
    6. ``meta["label"]`` / ``entry["label"]`` when it is not generic scaffolding.
    7. ``"Den Lead"``.

    Returns ``{"title": str, "renamed": bool, "source": str, "aliases": [str]}``;
    ``title`` is always non-empty, and never the hardcoded ``"Wolfe"``.
    """
    meta_dict = meta if isinstance(meta, dict) else {}
    entry_dict = entry if isinstance(entry, dict) else {}
    dl = _load_den_lead(srv, den_lead)

    keys = _outgoing_aliases(srv, old_thread, aliases)

    def _out(title, renamed, source):
        return {"title": title, "renamed": renamed, "source": source, "aliases": keys[1:]}

    titles = custom_titles
    if titles is None:
        reader = getattr(srv, "_read_wolfeden_config", None)
        if callable(reader):
            try:
                cfg = reader() or {}
            except Exception:
                cfg = {}
            cleaner = getattr(srv, "_clean_custom_titles", None)
            raw = cfg.get("custom_titles") if isinstance(cfg, dict) else None
            titles = cleaner(raw) if callable(cleaner) else raw
    titles = titles if isinstance(titles, dict) else {}

    override_title = " ".join(str(override or "").split()).strip()
    if override_title:
        return _out(override_title, True, "override")

    for key in keys:
        custom = titles.get(key)
        if isinstance(custom, str) and custom.strip():
            return _out(" ".join(custom.split()).strip(), True, "custom_title")

    meta_display = " ".join(str(meta_dict.get("display_title") or "").split()).strip()
    if meta_display and not is_generic_den_lead_title(meta_display):
        if bool(meta_dict.get("is_renamed")):
            return _out(meta_display, True, "display_title")
        if _carries_persona(meta_display, _persona_name(dl.get("alpha_handle"), srv=srv)):
            return _out(meta_display, False, "display_title")

    entry_display = " ".join(str(entry_dict.get("display_title") or "").split()).strip()
    if entry_display and not is_generic_den_lead_title(entry_display):
        if bool(entry_dict.get("is_renamed")):
            return _out(entry_display, True, "display_title")
        if _carries_persona(entry_display, _persona_name(dl.get("alpha_handle"), srv=srv)):
            return _out(entry_display, False, "display_title")

    persona = persona_den_lead_title(dl.get("alpha_handle"), srv=srv)
    if persona:
        return _out(persona, False, "persona")

    for candidate in (meta_dict.get("label"), entry_dict.get("label")):
        text = " ".join(str(candidate or "").split()).strip()
        if text and not is_generic_den_lead_title(text):
            return _out(text, bool(meta_dict.get("is_renamed")), "label")

    return _out(DEFAULT_DEN_LEAD_TITLE, False, "default")


def den_lead_fallback_title(
    srv,
    old_thread,
    *,
    meta=None,
    entry=None,
    aliases=(),
    den_lead=None,
    derived="",
):
    """Identity title for a Den Lead successor when no custom title was moved.

    ``derived`` is the generic title chain the caller already computed (harness
    ``display_title`` -> ``label``). It is honoured only when it actually names
    the persona; the auto-derived Alpha fallback (``_alpha_identity``'s
    hardcoded ``"Wolfe"``) and role scaffolding (``"Den Lead · ..."``) never win
    over the seat's identity.
    """
    dl = _load_den_lead(srv, den_lead)
    text = " ".join(str(derived or "").split()).strip()
    if text and not is_generic_den_lead_title(text):
        if _carries_persona(text, _persona_name(dl.get("alpha_handle"), srv=srv)):
            return text
    resolved = resolve_den_lead_successor_title(
        srv, old_thread, meta=meta, entry=entry, aliases=aliases, den_lead=dl
    )
    return str(resolved.get("title") or "").strip() or DEFAULT_DEN_LEAD_TITLE


def _id_list(srv, raw, *, limit=None):
    """Normalize an id list through the server's cleaner when available."""
    cleaner = getattr(srv, "_clean_id_list", None)
    if callable(cleaner):
        try:
            return cleaner(raw, limit=limit)
        except TypeError:
            try:
                return cleaner(raw)
            except Exception:
                pass
        except Exception:
            pass
    out = []
    seen = set()
    for item in raw or ():
        tid = str(item or "").strip()
        if tid and tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out


def _append_id(srv, ids, tid, *, limit=None):
    appender = getattr(srv, "_append_id_capped", None)
    if callable(appender):
        try:
            appender(ids, tid, limit=limit)
            return ids
        except Exception:
            pass
    if tid and tid not in ids:
        ids.append(tid)
    return ids


def _custom_titles(srv, raw):
    cleaner = getattr(srv, "_clean_custom_titles", None)
    if callable(cleaner):
        try:
            return cleaner(raw)
        except Exception:
            pass
    return dict(raw) if isinstance(raw, dict) else {}


def carry_den_lead_identity(
    srv,
    old_thread,
    new_thread,
    *,
    title="",
    renamed=None,
    aliases=(),
    pin=True,
):
    """Move a Den Lead seat's identity from a retired shift onto its successor.

    Writes the resolved ``display_title`` / ``auto_title`` / ``is_renamed`` /
    ``label`` onto the successor's run meta (only for values the successor does
    not already carry), moves the ``custom_titles`` override and — when the
    retired shift was pinned — the pin. Never raises: a best-effort identity
    carry-over must not break the failover or the rotation it rides on.

    Returns ``{"title", "renamed", "custom_title_moved", "pinned", "meta_updated"}``.
    """
    result = {
        "title": "",
        "renamed": False,
        "custom_title_moved": False,
        "pinned": False,
        "meta_updated": False,
    }
    if srv is None:
        return result
    old_tid = str(old_thread or "").strip()
    new_tid = str(new_thread or "").strip()
    if not new_tid or new_tid == old_tid:
        return result

    keys = _outgoing_aliases(srv, old_thread, aliases)

    resolved = " ".join(str(title or "").split()).strip()
    is_renamed = bool(renamed)

    # --- 1. custom_titles + pin (wolfeden.json) ---------------------------
    try:
        lock = getattr(srv, "_WOLFEDEN_CONFIG_LOCK", None)
        reader = getattr(srv, "_read_wolfeden_config", None)
        writer = getattr(srv, "_write_wolfeden_config", None)
        if callable(reader) and callable(writer):
            with lock if lock is not None else _NullLock():
                cfg = reader() or {}
                titles = _custom_titles(srv, cfg.get("custom_titles"))
                if not resolved:
                    for key in keys:
                        custom = titles.get(key)
                        if isinstance(custom, str) and custom.strip():
                            resolved = " ".join(custom.split()).strip()
                            is_renamed = True
                            break
                if resolved:
                    titles[new_tid] = resolved
                    result["custom_title_moved"] = True
                pinned_ids = _id_list(srv, cfg.get("pinned_ids"))
                was_pinned = any(k in pinned_ids for k in keys)
                if pin and was_pinned:
                    pinned_ids = [x for x in pinned_ids if x != new_tid]
                    # Same default cap the server's own pinned_ids cleaner uses.
                    _append_id(srv, pinned_ids, new_tid)
                    result["pinned"] = True
                updates = {}
                if resolved:
                    updates["custom_titles"] = titles
                if result["pinned"]:
                    updates["pinned_ids"] = pinned_ids
                if updates:
                    nxt = getattr(srv, "_next_prefs_version", None)
                    if callable(nxt):
                        updates["prefs_version"] = nxt(cfg)
                    writer(updates)
    except Exception:
        pass

    result["title"] = resolved
    result["renamed"] = bool(is_renamed)

    # --- 2. the successor's run meta --------------------------------------
    if not resolved:
        return result
    try:
        finder = getattr(srv, "_find_harness_files", None)
        updater = getattr(srv, "_update_harness_meta_atomic", None)
        if not (callable(finder) and callable(updater)):
            return result
        run_id = new_tid.split(":", 1)[1].strip() if new_tid.startswith("harness:") else new_tid
        if not run_id:
            return result
        meta_path, _events = finder(run_id)
        meta_path = pathlib.Path(meta_path)
        if not meta_path.is_file():
            return result
        updates = {}
        if not str(_meta_field(meta_path, "display_title") or "").strip():
            updates["display_title"] = resolved
        if is_renamed:
            updates["is_renamed"] = True
        if not str(_meta_field(meta_path, "auto_title") or "").strip():
            updates["auto_title"] = resolved
        current_label = str(_meta_field(meta_path, "label") or "").strip()
        if is_generic_den_lead_title(current_label):
            # The failover spawn seeds the scaffolding label; replace it so the
            # derived title is right even before custom_titles is applied.
            updates["label"] = resolved
        if updates:
            updater(meta_path, updates, run_id=run_id)
            result["meta_updated"] = True
    except Exception:
        pass

    try:
        invalidate = getattr(srv, "_invalidate_sessions_cache", None)
        if callable(invalidate):
            invalidate(keep_stale=True)
    except Exception:
        pass
    return result


def _rotation_iso(srv) -> str:
    """UTC stamp in the server's ``_iso(_utcnow())`` shape (stdlib fallback)."""
    iso = getattr(srv, "_iso", None)
    utcnow = getattr(srv, "_utcnow", None)
    if callable(iso) and callable(utcnow):
        try:
            return str(iso(utcnow()))
        except Exception:
            pass
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _harness_meta_path(srv, tid):
    """Run-meta path for a ``harness:`` thread id, or ``None`` when not one."""
    text = str(tid or "").strip()
    if not text.startswith("harness:"):
        return None
    run_id = text.split(":", 1)[1].strip()
    if not run_id:
        return None
    finder = getattr(srv, "_find_harness_files", None)
    if not callable(finder):
        return None
    try:
        found = finder(run_id)
    except Exception:
        return None
    if not isinstance(found, tuple) or not found or found[0] is None:
        return None
    meta_path = pathlib.Path(found[0])
    return meta_path if meta_path.is_file() else None


def retire_superseded_den_lead_thread(srv, old_thread, new_thread, *, reason="superseded_den_lead", detail=""):
    """Retire the outgoing Den Lead seat thread when leadership rotates (wp-4y0.61).

    Rotation used to leave the superseded thread behind: still listed as a live
    seat, still protected forever by the janitor's ``lead_alpha`` guard, and
    carrying no lineage. This helper closes that gap, best-effort:

    * the outgoing harness meta is stamped with ``rotated_to`` / ``rotated_at`` /
      ``retired_reason`` / ``rotation_reason`` (plus ``rotation_reason_text``
      when ``detail`` is given) and ``archived: true``;
    * the successor harness meta gets ``rotated_from`` when it does not carry one;
    * the superseded thread is archived in the session config
      (``_set_thread_archived``, no cascade) so the UI and the janitor treat it
      as history instead of a live alpha.

    Never raises: retirement rides on a rotation that must not fail because of
    it. Returns ``{"retired", "stamped_old", "stamped_new", "archived"}``.
    """
    result = {"retired": False, "stamped_old": False, "stamped_new": False, "archived": False}
    try:
        if srv is None:
            return result
        old_tid = str(old_thread or "").strip()
        new_tid = str(new_thread or "").strip()
        if not old_tid or not new_tid or old_tid == new_tid:
            return result

        updater = getattr(srv, "_update_harness_meta_atomic", None)
        stamp = _rotation_iso(srv)

        # --- 1. rotation lineage on the outgoing seat -----------------------
        old_meta_path = _harness_meta_path(srv, old_tid)
        if old_meta_path is not None and callable(updater):
            updates = {
                "rotated_to": new_tid,
                "rotated_at": stamp,
                "retired_reason": reason,
                "rotation_reason": reason,
                "archived": True,
                "updated_at": stamp,
            }
            if detail:
                updates["rotation_reason_text"] = str(detail)
            try:
                updater(old_meta_path, updates, run_id=old_tid.split(":", 1)[1].strip())
                result["stamped_old"] = True
            except Exception:
                pass

        # --- 2. lineage on the successor ------------------------------------
        new_meta_path = _harness_meta_path(srv, new_tid)
        if new_meta_path is not None and callable(updater):
            if not str(_meta_field(new_meta_path, "rotated_from") or "").strip():
                try:
                    updater(
                        new_meta_path,
                        {"rotated_from": old_tid, "updated_at": stamp},
                        run_id=new_tid.split(":", 1)[1].strip(),
                    )
                    result["stamped_new"] = True
                except Exception:
                    pass

        # --- 3. archive the superseded thread (config/session state) --------
        archiver = getattr(srv, "_set_thread_archived", None)
        if callable(archiver):
            try:
                archiver(old_tid, True, cascade=False)
                result["archived"] = True
            except Exception:
                pass

        try:
            invalidate = getattr(srv, "_invalidate_sessions_cache", None)
            if callable(invalidate):
                invalidate(keep_stale=True)
        except Exception:
            pass

        result["retired"] = bool(result["stamped_old"] or result["archived"])
        return result
    except Exception:
        return result


def _meta_field(meta_path, field):
    """Read one field from a run meta JSON file; ``None`` when unreadable."""
    try:
        loaded = json.loads(pathlib.Path(meta_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    return loaded.get(field) if isinstance(loaded, dict) else None


def _load_den_lead(srv, den_lead=None) -> dict:
    """The Den Lead config record, from the caller or the server's project store."""
    if isinstance(den_lead, dict):
        return den_lead
    projects = getattr(srv, "_projects", None)
    loader = getattr(projects, "load_den_lead", None)
    try:
        loaded = loader() if callable(loader) else {}
    except Exception:
        loaded = {}
    return loaded if isinstance(loaded, dict) else {}


def is_den_lead_seat(srv, thread_ids, *, den_lead=None) -> bool:
    """True when any id in ``thread_ids`` is the configured Den Lead seat thread."""
    dl = _load_den_lead(srv, den_lead)
    seat = str(dl.get("thread_id") or "").strip()
    if not seat:
        return False
    for tid in thread_ids or ():
        if str(tid or "").strip() == seat:
            return True
    return False


class _NullLock:
    """Context manager used when the server exposes no config lock (tests)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


__all__ = [
    "DEN_LEAD_TITLE_SUFFIX",
    "DEFAULT_DEN_LEAD_TITLE",
    "is_generic_den_lead_title",
    "is_den_lead_seat",
    "persona_den_lead_title",
    "den_lead_fallback_title",
    "resolve_den_lead_successor_title",
    "carry_den_lead_identity",
    "retire_superseded_den_lead_thread",
]
