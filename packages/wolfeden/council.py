"""WolfeDen Alpha roster and multi-Alpha council engine.

Stdlib-only module managing persistent Alpha personas and multi-round
collaborative councils backed by atomic JSON file storage.
"""

import copy
import datetime
import inspect
import json
import os
import pathlib
import re
import tempfile
import threading
import uuid

ALPHAS_PATH = pathlib.Path.home() / ".claude" / "wolfeden-alphas.json"
COUNCILS_PATH = pathlib.Path.home() / ".claude" / "wolfeden-councils.json"

DEFAULT_ALPHAS = [
    {
        "handle": "wolfe",
        "name": "Wolfe",
        "gender": "male",
        "traits": ["decisive", "careful", "security-first"],
        "model": "claude-opus",
        "pack_id": "claude",
        "color": "#e89c52",
        "builtin": True,
    },
    {
        "handle": "neon",
        "name": "Neon",
        "gender": "neutral",
        "traits": ["strategic", "fast", "cross-system"],
        "model": "antigravity-pro",
        "pack_id": "neon",
        "color": "#5bc0eb",
        "builtin": True,
    },
    {
        "handle": "codex",
        "name": "Codex",
        "gender": "neutral",
        "traits": ["pragmatic", "test-driven", "concise"],
        "model": "codex-gpt",
        "pack_id": "codex",
        "color": "#6bc48c",
        "builtin": True,
    },
]

_BUILTIN_HANDLES = frozenset(item["handle"] for item in DEFAULT_ALPHAS)
_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
#: wp-4y0.36: rename targets must start with a letter and stay 2-32 chars so a
#: handle can never collide with a name-derived slug or a mention token boundary.
_RENAME_HANDLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_MENTION_RE = re.compile(r"(?:^|(?<=\s))@([A-Za-z0-9_-]+)")

_ALPHAS_LOCK = threading.RLock()
_COUNCILS_LOCK = threading.RLock()
_STOP_LOCK = threading.Lock()
_STOP_FLAGS: dict[str, threading.Event] = {}
_LIVE_LOCK = threading.Lock()
_ACTIVE_COUNCIL_IDS: set[str] = set()
_LIVE_STATES: dict[str, dict] = {}


def _overlay_live_state(council: dict) -> dict:
    """Return a copy of council with any active streaming turn overlaid (no disk write)."""
    out = copy.deepcopy(council)
    cid = out.get("id")
    if not cid:
        return out
    with _LIVE_LOCK:
        live = _LIVE_STATES.get(cid)
        if not live:
            return out
        live_turn = copy.deepcopy(live.get("turn") or {})
        active_speaker = copy.deepcopy(live.get("active_speaker") or {})
    if live_turn:
        out.setdefault("turns", []).append(live_turn)
    if active_speaker:
        out["active_speaker"] = active_speaker
    return out


def reconcile_orphaned_councils(path=None) -> int:
    """Mark leftover 'running' councils from prior server runs as stopped + interrupted."""
    target = _resolve_path(path, COUNCILS_PATH)
    now = _now_iso()
    changed = 0
    with _LIVE_LOCK:
        active_ids = set(_ACTIVE_COUNCIL_IDS)
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        for council in councils:
            cid = council.get("id")
            if council.get("status") == "running" and cid not in active_ids:
                council["status"] = "stopped"
                council["interrupted"] = True
                council["updated_at"] = now
                council["finished_at"] = council.get("finished_at") or now
                changed += 1
        if changed:
            _atomic_write_json(target, councils)
    return changed


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_path(path, default: pathlib.Path) -> pathlib.Path:
    if path is None:
        return default
    return pathlib.Path(path)


def _atomic_write_json(path: pathlib.Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_records(path: pathlib.Path, wrapper_key: str) -> list[dict] | None:
    if not path.exists():
        return None
    raw_text = path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return None
    parsed = json.loads(raw_text)
    if isinstance(parsed, dict) and isinstance(parsed.get(wrapper_key), list):
        parsed = parsed[wrapper_key]
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON list in {path}")
    return [dict(item) for item in parsed if isinstance(item, dict)]


def normalize_handle(raw) -> str:
    """Normalize and validate an Alpha handle slug (`[a-z0-9][a-z0-9_-]*`, max 24 chars)."""
    if not isinstance(raw, str):
        raise ValueError("Alpha handle must be a string")
    slug = raw.strip().lower()
    if not slug or len(slug) > 24 or not _HANDLE_RE.match(slug):
        raise ValueError(
            "Alpha handle must start with a-z0-9, use only [a-z0-9_-], and be at most 24 characters"
        )
    return slug


def resolve_requested_handle(payload) -> str:
    """wp-4y0.24: return the handle ``upsert_alpha`` would use for ``payload`` (no write).

    Mirrors upsert_alpha's derivation exactly: an explicit handle wins; otherwise a
    slug of the display name. Raises ValueError when neither yields a valid handle.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    if "handle" in payload and payload["handle"] is not None:
        return normalize_handle(payload["handle"])
    if isinstance(payload.get("name"), str) and payload["name"].strip():
        derived = re.sub(r"[^a-z0-9_-]+", "-", payload["name"].strip().lower()).strip("-_")[:24]
        return normalize_handle(derived)
    raise ValueError("Alpha handle is required")


def _parse_traits(raw, default=None) -> list[str]:
    if raw is None:
        return list(default) if default is not None else []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(part).strip() for part in raw if str(part).strip()]
    raise ValueError("traits must be a list of strings or comma-separated string")


def _load_or_seed_alphas(target: pathlib.Path) -> list[dict]:
    records = _read_json_records(target, "alphas")
    changed = False
    if records is None:
        records = copy.deepcopy(DEFAULT_ALPHAS)
        changed = True
    else:
        by_handle: dict[str, dict] = {}
        deduped: list[dict] = []
        for item in records:
            raw_h = item.get("handle")
            if not isinstance(raw_h, str) or not raw_h.strip():
                continue
            key = raw_h.strip().lower()
            if key in by_handle:
                continue
            item["handle"] = key
            if key in _BUILTIN_HANDLES and not item.get("builtin"):
                item["builtin"] = True
                changed = True
            by_handle[key] = item
            deduped.append(item)
        records = deduped
        for default in DEFAULT_ALPHAS:
            if default["handle"] not in by_handle:
                records.append(copy.deepcopy(default))
                changed = True
    if changed:
        _atomic_write_json(target, records)
    return records


def list_alphas(path=None) -> list[dict]:
    """Return all Alpha personas, seeding and merging built-in defaults if missing."""
    target = _resolve_path(path, ALPHAS_PATH)
    with _ALPHAS_LOCK:
        alphas = _load_or_seed_alphas(target)
        return copy.deepcopy(alphas)


def find_alpha(handle_or_name, path=None) -> dict | None:
    """Case-insensitive lookup of an Alpha by handle or display name."""
    if not isinstance(handle_or_name, str):
        return None
    needle = handle_or_name.strip().lower()
    if not needle:
        return None
    stripped_at = needle[1:] if needle.startswith("@") else needle
    alphas = list_alphas(path=path)
    for alpha in alphas:
        handle = str(alpha.get("handle") or "").strip().lower()
        if handle == needle or handle == stripped_at:
            return alpha
    for alpha in alphas:
        name = str(alpha.get("name") or "").strip().lower()
        if name == needle or name == stripped_at:
            return alpha
    return None


class AlphaHandleExistsError(ValueError):
    """Raised by upsert_alpha(..., reject_existing=True) when a handle already exists."""


def upsert_alpha(payload, path=None, *, reject_existing=False) -> dict:
    """Create or update an Alpha persona in the roster file."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    # wp-4y0.24: derivation lives in resolve_requested_handle so the self_init
    # takeover check in the server uses the exact same normalizer.
    handle = resolve_requested_handle(payload)

    target = _resolve_path(path, ALPHAS_PATH)
    now = _now_iso()
    with _ALPHAS_LOCK:
        alphas = _load_or_seed_alphas(target)
        existing_idx = next(
            (idx for idx, item in enumerate(alphas) if str(item.get("handle") or "").lower() == handle),
            None,
        )
        if reject_existing and existing_idx is not None:
            raise AlphaHandleExistsError("Alpha handle already exists")
        existing = alphas[existing_idx] if existing_idx is not None else {}

        if "name" in payload:
            name = str(payload["name"] or "").strip()
            if not name:
                raise ValueError("Alpha name cannot be empty")
        elif existing.get("name"):
            name = str(existing["name"]).strip()
        else:
            raise ValueError("Alpha name is required")

        gender = (
            str(payload["gender"]).strip()
            if "gender" in payload and payload["gender"] is not None
            else str(existing.get("gender") or "neutral")
        )
        traits = (
            _parse_traits(payload["traits"])
            if "traits" in payload
            else list(existing.get("traits") or [])
        )
        model = (
            str(payload["model"]).strip()
            if "model" in payload and payload["model"] is not None
            else str(existing.get("model") or "")
        )
        pack_id = (
            str(payload["pack_id"]).strip()
            if "pack_id" in payload and payload["pack_id"] is not None
            else str(existing.get("pack_id") or "")
        )
        color = (
            str(payload["color"]).strip()
            if "color" in payload and payload["color"] is not None
            else str(existing.get("color") or "#8b949e")
        )
        persona_prompt = (
            str(payload["persona_prompt"]).strip()
            if "persona_prompt" in payload and payload["persona_prompt"] is not None
            else str(existing.get("persona_prompt") or "")
        )
        self_init = (
            bool(payload["self_init"])
            if "self_init" in payload
            else bool(existing.get("self_init", False))
        )
        raw_emoji = (
            str(payload["emoji"]).strip()
            if "emoji" in payload and payload["emoji"] is not None
            else ""
        )
        if raw_emoji.lower() == "auto":
            raw_emoji = ""
        if raw_emoji and (len(raw_emoji) > 16 or any(ch in raw_emoji for ch in "<>\"'&")):
            raise ValueError("Alpha emoji must be <= 16 safe characters")
        emoji = raw_emoji or str(existing.get("emoji") or "").strip()

        raw_pronouns = (
            " ".join(str(payload["pronouns"]).split()).lower()
            if "pronouns" in payload and payload["pronouns"] is not None
            else ""
        )
        if raw_pronouns and (
            len(raw_pronouns) > 32
            or any(ch in raw_pronouns for ch in "<>\"'&")
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_pronouns)
        ):
            raise ValueError("Alpha pronouns must be <= 32 safe characters")
        pronouns = raw_pronouns or str(existing.get("pronouns") or "").strip()

        record = copy.deepcopy(existing) if existing else {}
        record.update(
            {
                "handle": handle,
                "name": name,
                "gender": gender or "neutral",
                "traits": traits,
                "model": model,
                "pack_id": pack_id,
                "color": color or "#8b949e",
                "persona_prompt": persona_prompt,
                "self_init": self_init,
                "builtin": handle in _BUILTIN_HANDLES or bool(existing.get("builtin", False)),
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
            }
        )
        if emoji:
            record["emoji"] = emoji
        if pronouns:
            record["pronouns"] = pronouns

        if existing_idx is not None:
            alphas[existing_idx] = record
        else:
            alphas.append(record)
        _atomic_write_json(target, alphas)
        return copy.deepcopy(record)


def delete_alpha(handle, path=None) -> dict:
    """Delete a custom Alpha by handle; refuses built-in Alphas with ValueError."""
    slug = normalize_handle(handle)
    if slug in _BUILTIN_HANDLES:
        raise ValueError(f"Cannot delete built-in alpha: {slug}")

    target = _resolve_path(path, ALPHAS_PATH)
    with _ALPHAS_LOCK:
        alphas = _load_or_seed_alphas(target)
        idx = next(
            (i for i, item in enumerate(alphas) if str(item.get("handle") or "").lower() == slug),
            None,
        )
        if idx is None:
            raise LookupError(f"Alpha not found: {slug}")
        if alphas[idx].get("builtin"):
            raise ValueError(f"Cannot delete built-in alpha: {slug}")
        removed = alphas.pop(idx)
        _atomic_write_json(target, alphas)
        return copy.deepcopy(removed)


def _clean_alias_list(raw, *, exclude=()) -> list[str]:
    """Sanitize an aliases list: lowercase strings, deduped, minus the excluded handles."""
    skip = {str(item).strip().lower().lstrip("@") for item in exclude}
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raw = []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        slug = item.strip().lower().lstrip("@")
        if not slug or slug in skip or slug in seen:
            continue
        seen.add(slug)
        out.append(slug)
    return out


def resolve_alpha_display(handle, *, alphas=None, path=None) -> dict:
    """wp-4y0.36: resolve a handle or preserved alias to the Alpha's current display identity.

    Matches by canonical ``handle`` OR any entry in ``aliases[]``, so a retired
    handle (e.g. ``torin``) cleanly resolves to the Alpha's new name (``Rook``).
    Unknown handles return an empty record instead of raising.
    """
    needle = handle.strip().lower().lstrip("@") if isinstance(handle, str) else ""
    roster = alphas if alphas is not None else list_alphas(path=path)
    for alpha in roster:
        if not isinstance(alpha, dict):
            continue
        canonical = str(alpha.get("handle") or "").strip().lower()
        aliases = _clean_alias_list(alpha.get("aliases"))
        if needle and (canonical == needle or needle in aliases):
            name = str(alpha.get("name") or "").strip()
            emoji = str(alpha.get("emoji") or "").strip()
            display_name = " ".join(part for part in (emoji, name) if part) or canonical
            return {
                "handle": canonical,
                "name": name,
                "display_name": display_name,
                "emoji": emoji,
                "aliases": aliases,
            }
    return {"handle": needle, "name": "", "display_name": "", "emoji": "", "aliases": []}


def _normalize_rename_target(raw, field: str) -> str:
    """Normalize a rename target handle: strip, drop a leading @, lowercase, validate."""
    if not isinstance(raw, str):
        raise ValueError("%s must be a string" % field)
    slug = raw.strip().lower()
    if slug.startswith("@"):
        slug = slug[1:]
    if not _RENAME_HANDLE_RE.match(slug):
        raise ValueError(
            "%s must start with a lowercase letter, use only [a-z0-9_-], and be 2-32 characters" % field
        )
    return slug


def rename_alpha(old_handle, *, new_handle=None, new_name=None, new_emoji=None, path=None) -> dict:
    """wp-4y0.36: Human-only roster rename with alias preservation and peer-mention fixes.

    Changes the Alpha's ``handle`` (validated against :data:`_RENAME_HANDLE_RE`,
    refusing collisions with another Alpha's handle OR aliases), preserves the old
    handle in ``aliases[]`` so historical references still resolve, optionally
    updates ``name``/``emoji``, and rewrites whole-word ``@old_handle`` mentions in
    every OTHER Alpha's ``persona_prompt`` to ``@new_handle``. Refuses built-in
    Alphas (the roster seeder would resurrect the old built-in). Raises
    :class:`AlphaHandleExistsError` on collision and ``LookupError`` when the
    source handle does not exist.
    """
    slug = normalize_handle(old_handle)
    if slug in _BUILTIN_HANDLES:
        raise ValueError("Cannot rename built-in alpha: %s" % slug)

    target_new = (
        _normalize_rename_target(new_handle, "New Alpha handle")
        if new_handle is not None and str(new_handle).strip()
        else ""
    )
    name = str(new_name or "").strip()
    emoji = str(new_emoji or "").strip()
    if not target_new and not name and not emoji:
        raise ValueError("Provide new_handle, new_name, or emoji to rename")
    if emoji and len(emoji) > 16:
        raise ValueError("Alpha emoji cannot exceed 16 characters")

    target = _resolve_path(path, ALPHAS_PATH)
    now = _now_iso()
    with _ALPHAS_LOCK:
        alphas = _load_or_seed_alphas(target)
        idx = next(
            (i for i, item in enumerate(alphas) if str(item.get("handle") or "").lower() == slug),
            None,
        )
        if idx is None:
            raise LookupError("Alpha not found: %s" % slug)
        if alphas[idx].get("builtin"):
            raise ValueError("Cannot rename built-in alpha: %s" % slug)

        record = alphas[idx]
        aliases = _clean_alias_list(record.get("aliases"), exclude={slug, target_new})
        handle_changed = bool(target_new and target_new != slug)

        if handle_changed:
            for other in alphas:
                if other is record:
                    continue
                other_handle = str(other.get("handle") or "").strip().lower()
                other_aliases = {
                    str(a).strip().lower() for a in (other.get("aliases") or []) if isinstance(a, str)
                }
                if other_handle == target_new or target_new in other_aliases:
                    raise AlphaHandleExistsError("Alpha handle already exists: %s" % target_new)
            aliases.append(slug)

        if name:
            record["name"] = name
        if emoji:
            record["emoji"] = emoji
        record["aliases"] = aliases
        record["updated_at"] = now

        updated_peer_prompts: list[str] = []
        if handle_changed:
            mention_pat = re.compile(
                r"(?<![A-Za-z0-9_-])@" + re.escape(slug) + r"(?![A-Za-z0-9_-])",
                re.IGNORECASE,
            )
            for other in alphas:
                if other is record:
                    continue
                prompt = other.get("persona_prompt")
                if not isinstance(prompt, str) or not prompt:
                    continue
                replaced = mention_pat.sub("@" + target_new, prompt)
                if replaced != prompt:
                    other["persona_prompt"] = replaced
                    other["updated_at"] = now
                    other_handle = str(other.get("handle") or "").strip().lower()
                    if other_handle and other_handle not in updated_peer_prompts:
                        updated_peer_prompts.append(other_handle)
            record["handle"] = target_new

        _atomic_write_json(target, alphas)
        return {
            "alpha": copy.deepcopy(record),
            "old_handle": slug,
            "new_handle": target_new or slug,
            "updated_peer_prompts": updated_peer_prompts,
        }


def extract_alpha_mentions(text, alphas=None, path=None) -> list[str]:
    """Extract unique known `@handle` mentions in first-seen order (case-insensitive)."""
    if not isinstance(text, str) or not text:
        return []
    roster = alphas if alphas is not None else list_alphas(path=path)
    known: set[str] = set()
    for item in roster:
        if isinstance(item, dict):
            h = item.get("handle")
            if isinstance(h, str) and h.strip():
                known.add(h.strip().lower())
        elif isinstance(item, str) and item.strip():
            known.add(item.strip().lower().lstrip("@"))

    seen: set[str] = set()
    found: list[str] = []
    for match in _MENTION_RE.finditer(text):
        cand = match.group(1).lower()
        if cand in known and cand not in seen:
            seen.add(cand)
            found.append(cand)
    return found


def _load_councils(target: pathlib.Path) -> list[dict]:
    records = _read_json_records(target, "councils")
    return records if records is not None else []


def _save_council(target: pathlib.Path, council: dict) -> dict:
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        cid = council["id"]
        idx = next((i for i, item in enumerate(councils) if item.get("id") == cid), None)
        stored = copy.deepcopy(council)
        if idx is not None:
            councils[idx] = stored
        else:
            councils.insert(0, stored)
        _atomic_write_json(target, councils)
        return copy.deepcopy(stored)


def list_councils(path=None) -> list[dict]:
    """Return all council records ordered newest first."""
    target = _resolve_path(path, COUNCILS_PATH)
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        indexed = list(enumerate(councils))
        indexed.sort(key=lambda pair: (str(pair[1].get("created_at") or ""), -pair[0]), reverse=True)
        copies = [copy.deepcopy(pair[1]) for pair in indexed]
    return [_overlay_live_state(c) for c in copies]


def get_council(cid, path=None) -> dict:
    """Return a single council record by ID or raise LookupError."""
    target = _resolve_path(path, COUNCILS_PATH)
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        for council in councils:
            if council.get("id") == cid:
                found = copy.deepcopy(council)
                break
        else:
            raise LookupError(f"Council not found: {cid}")
    return _overlay_live_state(found)


def _get_or_create_stop_flag(cid: str, reset: bool = False) -> threading.Event:
    with _STOP_LOCK:
        ev = _STOP_FLAGS.get(cid)
        if ev is None or reset:
            ev = threading.Event()
            _STOP_FLAGS[cid] = ev
        return ev


def _is_stopped(cid: str, target: pathlib.Path) -> bool:
    with _STOP_LOCK:
        ev = _STOP_FLAGS.get(cid)
        if ev is not None and ev.is_set():
            return True
    with _COUNCILS_LOCK:
        for council in _load_councils(target):
            if council.get("id") == cid:
                return council.get("status") == "stopped"
    return False


def stop_council(cid, path=None) -> dict:
    """Signal an active council to stop and mark it stopped if currently running."""
    with _STOP_LOCK:
        ev = _STOP_FLAGS.get(cid)
        if ev is None:
            ev = threading.Event()
            _STOP_FLAGS[cid] = ev
        ev.set()

    target = _resolve_path(path, COUNCILS_PATH)
    now = _now_iso()
    with _LIVE_LOCK:
        _LIVE_STATES.pop(cid, None)
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        for idx, council in enumerate(councils):
            if council.get("id") == cid:
                if council.get("status") == "running":
                    council["status"] = "stopped"
                    council["updated_at"] = now
                    council["finished_at"] = council.get("finished_at") or now
                    councils[idx] = council
                    _atomic_write_json(target, councils)
                return copy.deepcopy(council)
    raise LookupError(f"Council not found: {cid}")


def _build_alpha_prompt(alpha: dict, council: dict, round_idx: int) -> str:
    traits = ", ".join(alpha.get("traits") or []) or "none"
    roster_lines = []
    for p in council.get("participants") or []:
        p_traits = ", ".join(p.get("traits") or [])
        roster_lines.append(f"- {p.get('name')} (@{p.get('handle')}) [{p_traits}]")
    transcript_lines = []
    for turn in council.get("turns") or []:
        speaker = turn.get("speaker") or turn.get("handle") or "Unknown"
        handle = turn.get("handle")
        label = f"{speaker} (@{handle})" if handle else str(speaker)
        if turn.get("error"):
            transcript_lines.append(f"[Round {turn.get('round', 0)}] {label} ERROR: {turn['error']}")
        else:
            transcript_lines.append(f"[Round {turn.get('round', 0)}] {label}: {turn.get('text', '')}")

    parts = [
        f"You are {alpha.get('name')} (@{alpha.get('handle')}).",
        f"Traits: {traits}.",
    ]
    if alpha.get("persona_prompt"):
        parts.append(f"Persona instructions: {alpha['persona_prompt']}")
    parts.extend(
        [
            "",
            f"Council Topic: {council.get('topic', '')}",
            f"Round: {round_idx} of {council.get('max_rounds', 1)}",
            "Participants:",
            *roster_lines,
        ]
    )
    context_text = str(council.get("context") or "").strip()
    if context_text:
        parts.extend(
            [
                "",
                "Starting Context (current state when this council was convened):",
                context_text,
            ]
        )
    parts.extend(
        [
            "",
            "Conversation so far:",
            *(transcript_lines or ["(No prior turns)"]),
            "",
            "This council turn is read-only (advisory deliberation only — inspect files or discuss strategy, do not edit files or run destructive commands).",
        ]
    )
    return "\n".join(parts)


def _normalize_invoke_result(raw, alpha: dict) -> tuple[bool, str, str, str | None]:
    default_model = str(alpha.get("model") or "")
    if isinstance(raw, dict):
        ok = bool(raw.get("ok", True))
        text = str(raw.get("text") or "").strip()
        model = str(raw.get("model") or default_model)
        err_raw = raw.get("error")
        error = str(err_raw).strip() if err_raw else None
        if not ok and not error:
            error = "Alpha invocation failed"
        if error:
            ok = False
        return ok, text, model, error
    if isinstance(raw, str):
        return True, raw.strip(), default_model, None
    return False, "", default_model, "Invalid response from alpha invoker"


def _supports_stream_kwargs(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "on_event":
            return True
    return False


def _run_rounds(
    cid: str,
    target: pathlib.Path,
    invoke_alpha_fn,
    round_schedule: list[tuple[int, list[dict]]],
    stop_ev: threading.Event,
    on_complete=None,
) -> dict:
    any_errored = False
    last_valid_text = ""
    accepts_stream = _supports_stream_kwargs(invoke_alpha_fn)
    with _LIVE_LOCK:
        _ACTIVE_COUNCIL_IDS.add(cid)

    try:
        for round_idx, participants in round_schedule:
            for alpha in participants:
                if stop_ev.is_set() or _is_stopped(cid, target):
                    break
                snapshot = get_council(cid, path=target)
                prompt = _build_alpha_prompt(alpha, snapshot, round_idx)
                cwd = snapshot.get("cwd") or ""
                total_rounds = snapshot.get("max_rounds", 1)
                live_turn = {
                    "id": "tr_live_" + uuid.uuid4().hex[:8],
                    "round": round_idx,
                    "speaker_type": "alpha",
                    "speaker": alpha["name"],
                    "handle": alpha["handle"],
                    "model": str(alpha.get("model") or ""),
                    "status": "streaming",
                    "activity": f"Deliberating (Round {round_idx} of {total_rounds})...",
                    "text": "",
                    "steps": [],
                    "timestamp": _now_iso(),
                    "error": None,
                }
                with _LIVE_LOCK:
                    _LIVE_STATES[cid] = {
                        "turn": live_turn,
                        "active_speaker": {
                            "name": alpha["name"],
                            "handle": alpha["handle"],
                            "model": str(alpha.get("model") or ""),
                            "round": round_idx,
                        },
                    }

                text_mode = [None]

                def _on_event(ev):
                    if not isinstance(ev, dict):
                        return
                    kind = ev.get("kind")
                    with _LIVE_LOCK:
                        entry = _LIVE_STATES.get(cid)
                        if not entry:
                            return
                        lt = entry["turn"]
                        steps = lt["steps"]
                        if kind == "thinking":
                            snip = str(ev.get("text") or "").strip()
                            if snip:
                                steps.append({"kind": "thought", "summary": snip})
                                if len(steps) > 60:
                                    del steps[:-60]
                                lt["activity"] = "Thinking: " + snip[:68]
                        elif kind == "tool":
                            nm = str(ev.get("name") or "Tool")
                            sm = str(ev.get("summary") or nm)
                            steps.append({"kind": "tool", "name": nm, "summary": sm})
                            if len(steps) > 60:
                                del steps[:-60]
                            lt["activity"] = f"{nm}: {sm[:64]}"
                        elif kind == "text":
                            chunk = str(ev.get("text") or "")
                            if chunk:
                                if lt["text"] and text_mode[0] == "text":
                                    lt["text"] += "\n\n" + chunk
                                else:
                                    lt["text"] += chunk
                                text_mode[0] = "text"
                                lt["activity"] = "Writing response..."
                        elif kind == "text_delta":
                            delta = str(ev.get("text") or "")
                            if delta:
                                lt["text"] += delta
                                text_mode[0] = "text_delta"
                                lt["activity"] = "Writing response..."

                try:
                    if accepts_stream:
                        raw_res = invoke_alpha_fn(
                            copy.deepcopy(alpha),
                            prompt,
                            cwd,
                            copy.deepcopy(snapshot),
                            on_event=_on_event,
                            stop_event=stop_ev,
                        )
                    else:
                        raw_res = invoke_alpha_fn(copy.deepcopy(alpha), prompt, cwd, copy.deepcopy(snapshot))
                    ok, text, model, error = _normalize_invoke_result(raw_res, alpha)
                except Exception as exc:
                    ok = False
                    text = ""
                    model = str(alpha.get("model") or "")
                    error = str(exc) or exc.__class__.__name__

                with _LIVE_LOCK:
                    entry = _LIVE_STATES.pop(cid, None)
                    steps_snap = list((entry or {}).get("turn", {}).get("steps") or [])

                if not ok or error:
                    any_errored = True
                elif text:
                    last_valid_text = text

                now = _now_iso()
                turn = {
                    "id": "tr_" + uuid.uuid4().hex[:10],
                    "round": round_idx,
                    "speaker_type": "alpha",
                    "speaker": alpha["name"],
                    "handle": alpha["handle"],
                    "model": model,
                    "status": "error" if (error or not ok) else "done",
                    "text": text,
                    "steps": steps_snap,
                    "timestamp": now,
                    "error": error,
                }
                with _COUNCILS_LOCK:
                    councils = _load_councils(target)
                    for idx, council in enumerate(councils):
                        if council.get("id") == cid:
                            council.setdefault("turns", []).append(turn)
                            council["interrupted"] = False
                            if text and not error:
                                council["summary"] = text
                            council["updated_at"] = now
                            councils[idx] = council
                            _atomic_write_json(target, councils)
                            break

            if stop_ev.is_set() or _is_stopped(cid, target):
                break

        now = _now_iso()
        final_council = None
        with _COUNCILS_LOCK:
            councils = _load_councils(target)
            for idx, council in enumerate(councils):
                if council.get("id") == cid:
                    stopped = stop_ev.is_set() or council.get("status") == "stopped"
                    if stopped:
                        council["status"] = "stopped"
                    elif any_errored and not last_valid_text:
                        council["status"] = "error"
                    else:
                        council["status"] = "done"
                    council["interrupted"] = False
                    if last_valid_text:
                        council["summary"] = last_valid_text
                    council["updated_at"] = now
                    council["finished_at"] = now
                    councils[idx] = council
                    _atomic_write_json(target, councils)
                    final_council = copy.deepcopy(council)
                    break
        if final_council is None:
            raise LookupError(f"Council not found: {cid}")
        if callable(on_complete):
            try:
                on_complete(copy.deepcopy(final_council))
            except Exception:
                pass
        return final_council
    finally:
        with _LIVE_LOCK:
            _LIVE_STATES.pop(cid, None)
            _ACTIVE_COUNCIL_IDS.discard(cid)


def set_council_archived(cid, archived, path=None) -> dict:
    """Mark a council archived or unarchived on disk."""
    target = _resolve_path(path, COUNCILS_PATH)
    now = _now_iso()
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        for idx, council in enumerate(councils):
            if council.get("id") == cid:
                council["archived"] = bool(archived)
                council["archived_at"] = now if council["archived"] else None
                council["updated_at"] = now
                councils[idx] = council
                _atomic_write_json(target, councils)
                found = copy.deepcopy(council)
                return _overlay_live_state(found)
    raise LookupError(f"Council not found: {cid}")


def set_council_project(cid, project_id, path=None) -> dict:
    """Assign (or clear) a council's project_id on disk."""
    target = _resolve_path(path, COUNCILS_PATH)
    now = _now_iso()
    clean_pid = str(project_id or "").strip()[:64]
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        for idx, council in enumerate(councils):
            if council.get("id") == cid:
                council["project_id"] = clean_pid
                council["updated_at"] = now
                councils[idx] = council
                _atomic_write_json(target, councils)
                found = copy.deepcopy(council)
                return _overlay_live_state(found)
    raise LookupError(f"Council not found: {cid}")


def _resolve_participants(raw_participants, alphas_path, min_participants: int = 2) -> list[dict]:
    if raw_participants is None:
        raw_participants = ["wolfe", "neon"]
    elif isinstance(raw_participants, str):
        raw_participants = [part.strip() for part in raw_participants.split(",") if part.strip()]
    elif not isinstance(raw_participants, (list, tuple)):
        raise ValueError("participants must be a list of alpha handles")

    resolved: list[dict] = []
    seen_handles: set[str] = set()
    for item in raw_participants:
        alpha = find_alpha(str(item), path=alphas_path) if item is not None else None
        if alpha is None:
            raise ValueError(f"Unknown alpha participant: {item}")
        if alpha["handle"] not in seen_handles:
            seen_handles.add(alpha["handle"])
            resolved.append(alpha)

    if len(resolved) < min_participants:
        raise ValueError(f"Council requires at least {min_participants} distinct participants")
    return resolved


def _validate_max_rounds(raw_rounds, default: int = 2) -> int:
    value = default if raw_rounds is None else raw_rounds
    if isinstance(value, bool):
        raise ValueError("max_rounds must be an integer between 1 and 6")
    try:
        rounds = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_rounds must be an integer between 1 and 6") from exc
    if rounds < 1 or rounds > 6:
        raise ValueError("max_rounds must be between 1 and 6")
    return rounds


def _start_council_internal(
    payload: dict,
    invoke_alpha_fn,
    path=None,
    alphas_path=None,
    background: bool = True,
    min_participants: int = 2,
    default_rounds: int = 2,
    on_complete=None,
) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    if not callable(invoke_alpha_fn):
        raise ValueError("invoke_alpha_fn must be callable")

    topic = str(payload.get("topic") or "").strip()
    if not topic:
        raise ValueError("topic is required")

    participants = _resolve_participants(
        payload.get("participants"),
        alphas_path=alphas_path,
        min_participants=min_participants,
    )
    max_rounds = _validate_max_rounds(payload.get("max_rounds"), default=default_rounds)
    cwd = str(payload.get("cwd") or "").strip()
    context_text = str(payload.get("context") or "").strip()[:24000]
    raw_sources = payload.get("context_sources")
    context_sources = (
        [str(s).strip()[:120] for s in raw_sources if str(s or "").strip()][:12]
        if isinstance(raw_sources, (list, tuple))
        else []
    )

    target = _resolve_path(path, COUNCILS_PATH)
    now = _now_iso()
    cid = "cn_" + uuid.uuid4().hex[:10]
    initial_turn = {
        "id": "tr_" + uuid.uuid4().hex[:10],
        "round": 0,
        "speaker_type": "user",
        "speaker": "You",
        "text": topic,
        "timestamp": now,
    }
    council = {
        "id": cid,
        "topic": topic,
        "context": context_text,
        "context_sources": context_sources,
        "cwd": cwd,
        "project_id": str(payload.get("project_id") or "").strip()[:64],
        "origin_thread_id": str(payload.get("origin_thread_id") or "").strip()[:240],
        "archived": False,
        "archived_at": None,
        "participants": participants,
        "max_rounds": max_rounds,
        "status": "running",
        "turns": [initial_turn],
        "summary": "",
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
    }
    saved = _save_council(target, council)
    stop_ev = _get_or_create_stop_flag(cid, reset=True)
    schedule = [(round_idx, participants) for round_idx in range(1, max_rounds + 1)]

    if background:
        worker = threading.Thread(
            target=_run_rounds,
            args=(cid, target, invoke_alpha_fn, schedule, stop_ev, on_complete),
            name=f"council-{cid}",
            daemon=True,
        )
        worker.start()
        return saved
    return _run_rounds(cid, target, invoke_alpha_fn, schedule, stop_ev, on_complete=on_complete)


def start_council(payload, invoke_alpha_fn, path=None, alphas_path=None, background=True, on_complete=None) -> dict:
    """Create and run a multi-Alpha council session."""
    return _start_council_internal(
        payload=payload,
        invoke_alpha_fn=invoke_alpha_fn,
        path=path,
        alphas_path=alphas_path,
        background=background,
        min_participants=2,
        default_rounds=2,
        on_complete=on_complete,
    )


def inject_human_turn(cid, message, invoke_alpha_fn, path=None, background=True, on_complete=None) -> dict:
    """Append a user message to a council and run one follow-up round."""
    if not callable(invoke_alpha_fn):
        raise ValueError("invoke_alpha_fn must be callable")
    text = str(message or "").strip()
    if not text:
        raise ValueError("message is required")

    target = _resolve_path(path, COUNCILS_PATH)
    now = _now_iso()
    with _LIVE_LOCK:
        _LIVE_STATES.pop(cid, None)
    with _COUNCILS_LOCK:
        councils = _load_councils(target)
        council_idx = next((i for i, item in enumerate(councils) if item.get("id") == cid), None)
        if council_idx is None:
            raise LookupError(f"Council not found: {cid}")
        council = councils[council_idx]
        participants = list(council.get("participants") or [])
        if not participants:
            raise ValueError("Council has no participants")

        mentions = extract_alpha_mentions(text, alphas=participants)
        if mentions:
            by_handle = {str(p.get("handle") or "").lower(): p for p in participants}
            round_participants = [by_handle[h] for h in mentions if h in by_handle]
        else:
            round_participants = participants

        next_round = (
            max((int(t.get("round", 0)) for t in council.get("turns") or [] if isinstance(t, dict)), default=0)
            + 1
        )
        human_turn = {
            "id": "tr_" + uuid.uuid4().hex[:10],
            "round": next_round,
            "speaker_type": "user",
            "speaker": "You",
            "text": text,
            "timestamp": now,
        }
        council.setdefault("turns", []).append(human_turn)
        council["status"] = "running"
        council["interrupted"] = False
        council["updated_at"] = now
        council["finished_at"] = None
        councils[council_idx] = council
        _atomic_write_json(target, councils)
        saved = copy.deepcopy(council)

    stop_ev = _get_or_create_stop_flag(cid, reset=True)
    schedule = [(next_round, round_participants)]
    if background:
        worker = threading.Thread(
            target=_run_rounds,
            args=(cid, target, invoke_alpha_fn, schedule, stop_ev, on_complete),
            name=f"council-inject-{cid}",
            daemon=True,
        )
        worker.start()
        return saved
    return _run_rounds(cid, target, invoke_alpha_fn, schedule, stop_ev, on_complete=on_complete)


def consult_alpha(
    from_handle,
    to_handle,
    question,
    cwd,
    invoke_alpha_fn,
    path=None,
    alphas_path=None,
    background=True,
    max_rounds=1,
    context="",
    context_sources=None,
    project_id="",
    origin_thread_id="",
    on_complete=None,
) -> dict:
    """Start a direct Alpha-to-Alpha (or targeted single-Alpha) consult council."""
    text = str(question or "").strip()
    if not text:
        raise ValueError("question is required")

    from_alpha = find_alpha(from_handle, path=alphas_path)
    if from_alpha is None:
        raise ValueError(f"Unknown alpha handle: {from_handle}")
    to_alpha = find_alpha(to_handle, path=alphas_path)
    if to_alpha is None:
        raise ValueError(f"Unknown alpha handle: {to_handle}")

    if from_alpha["handle"] == to_alpha["handle"]:
        participants = [to_alpha["handle"]]
        topic = f"Consult @{to_alpha['handle']}: {text}"
        min_participants = 1
    else:
        participants = [from_alpha["handle"], to_alpha["handle"]]
        topic = f"Consult @{to_alpha['handle']} (from @{from_alpha['handle']}): {text}"
        min_participants = 2

    council = _start_council_internal(
        payload={
            "topic": topic,
            "participants": participants,
            "max_rounds": max_rounds,
            "cwd": cwd or "",
            "project_id": project_id or "",
            "origin_thread_id": origin_thread_id or "",
            "context": context or "",
            "context_sources": list(context_sources) if isinstance(context_sources, (list, tuple)) else [],
        },
        invoke_alpha_fn=invoke_alpha_fn,
        path=path,
        alphas_path=alphas_path,
        background=background,
        min_participants=min_participants,
        default_rounds=1,
        on_complete=on_complete,
    )
    return {"council": council, "id": council["id"]}
