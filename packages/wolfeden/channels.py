"""Token-Safe Initiative & System Channels v1 core store (wp-m2a.2).

Persistent, log-first, token-safe rooms scoped per project. Stdlib only; the
storage layout, atomic I/O and lock discipline mirror ``bridge.py``,
``projects.py`` and ``task_ledger.py``:

* ``<projects_dir>/<project_id>/channels/index.json``   — atomic channel manifest
* ``<projects_dir>/<project_id>/channels/cursors.json`` — per-thread read/wake watermarks
* ``<projects_dir>/<project_id>/channels/<channel_id>.jsonl`` — append-only UTF-8 LF messages

Five non-negotiable token & safety invariants (spec §0):

1. **Zero-Wake-by-Default** — posting appends to JSONL at 0 LLM tokens; nobody
   wakes unless explicitly ``@handle``-mentioned.
2. **No Broadcast Wakes** — ``@all``/``@everyone``/``@here``/``@channel``/``@pack``/
   ``@team`` never wake; they are plain text reported as ``ignored_broadcast``.
3. **Bounded Unread Delta Only** — a wake injects only unread messages since the
   target's cursor, capped at 10 messages / 2,048 UTF-8 bytes (+ pinned summary).
4. **Loop & Budget Guards** — hop limit (2), per-target 30s cooldown, self-mention
   suppression, fan-out cap (2 agent / 3 human), paid-route and Pulse lock gates.
5. **Same-Project Fence** — handles resolve only inside the channel's project.

Den-level system channels live under the reserved ``project_id = "den"`` (same
convention as ``bridge.DEN_PROJECT_ID``).
"""

import copy
import datetime
import json
import math
import os
import pathlib
import re
import tempfile
import threading
import time

import projects as _projects

# ---------------------------------------------------------------------------
# Constants & defaults (spec §0, §1.2, §4)
# ---------------------------------------------------------------------------

DEN_PROJECT_ID = "den"

#: ``(channel_id, slug, title, topic)`` of the auto-seeded 0-token system channels.
SYSTEM_CHANNELS = (
    ("ch_sys_ops_pulse", "ops-pulse", "Ops & Pulse",
     "Pulse checkpoints, Janitor sweeps & fleet failover events"),
    ("ch_sys_deploys", "deploys", "Deploys & Reviews",
     "Merged PRs, review verdicts & release checkpoints"),
)

#: Handles that are accepted as plain text and NEVER wake anyone (spec §4.1.3).
BROADCAST_HANDLES = frozenset({"all", "everyone", "here", "channel", "pack", "team"})

VALID_CHANNEL_KINDS = frozenset({"initiative", "system", "custom"})
VALID_MESSAGE_KINDS = frozenset({
    "note", "system", "bead_event", "pr_event", "pulse_event",
    "deploy_event", "review_verdict", "ack", "handoff", "summary",
})

#: Kinds allowed to carry an explicit ``@mention`` wake (spec §1.4 / §4).
WAKEABLE_MESSAGE_KINDS = frozenset({"note", "handoff"})

#: Message bodies are hard-capped at 4,000 UTF-8 bytes (spec §1.3, bridge discipline).
MAX_BODY_BYTES = 4000

#: ``pinned_summary`` is capped at 280 chars (spec §0.3 / §5.2).
MAX_PINNED_SUMMARY_CHARS = 280

#: ``refs[]`` per message, matching ``bridge.MAX_REFS``.
MAX_REFS = 20

#: Wake fan-out caps: 2 targets for agent-authored messages, 3 for human (spec §4.2.1).
FANOUT_CAP_AGENT = 2
FANOUT_CAP_HUMAN = 3

#: Bounded unread delta defaults (spec §0.3 / §4.3).
DELTA_MAX_MESSAGES = 10
DELTA_MAX_BYTES = 2048
#: The triggering message alone is guaranteed, its body truncated to <= 1,600 bytes.
TRIGGER_BODY_MAX_BYTES = 1600

#: Duplicate system events are dropped when the key appears in the tail window.
DEDUP_WINDOW = 20

#: Passive 1-line unread digest caps (spec §4.4).
DIGEST_MAX_CHANNELS = 3
DIGEST_MAX_CHARS = 180

DEFAULT_WAKE_POLICY = {
    "allow_agent_mentions": True,
    "allow_pup_mentions": False,
    "max_delta_messages": DELTA_MAX_MESSAGES,
    "max_delta_bytes": DELTA_MAX_BYTES,
    "max_hops": 2,
    "cooldown_sec": 30,
}

#: System channels never wake agents by default (spec §1.2).
SYSTEM_WAKE_POLICY = {**DEFAULT_WAKE_POLICY, "allow_agent_mentions": False}

INDEX_SCHEMA = "channels-index.v1"
CURSORS_SCHEMA = "channels-cursors.v1"
REACTIONS_SCHEMA = "channels-reactions.v1"

#: Slugs a custom channel may never claim (system + initiative namespaces).
RESERVED_SLUGS = frozenset({"ops-pulse", "deploys"})
RESERVED_SLUG_PREFIXES = ("init-",)

#: Author record used by every server-emitted 0-token event (spec §3).
SYSTEM_AUTHOR = {
    "kind": "system",
    "handle": "system",
    "display_name": "System",
    "emoji": "⚙️",
    "thread_id": "",
    "role": "system",
}

_PLUGIN_EVENT_TYPES = frozenset({
    "channels.created",
    "channels.message_posted",
    "channels.archived",
    "channels.wake_triggered",
})

# ---------------------------------------------------------------------------
# Validation patterns (spec §1.1)
# ---------------------------------------------------------------------------

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CHANNEL_ID_RE = re.compile(r"^ch_[a-z0-9][a-z0-9._-]{1,64}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
#: ``@handle`` preceded by start-of-string or whitespace/punctuation (spec §4.1.2).
_MENTION_RE = re.compile(r"(?:^|[\s(\[,])@([a-zA-Z0-9_-]{2,32})")
_FENCED_CODE_RE = re.compile(r"```.*?(?:```|$)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")

_WAKE_POLICY_INT_BOUNDS = {
    "max_delta_messages": (1, 100),
    "max_delta_bytes": (64, 65536),
    "max_hops": (0, 10),
    "cooldown_sec": (0, 3600),
}
_WAKE_POLICY_BOOL_KEYS = ("allow_agent_mentions", "allow_pup_mentions")
_WAKE_POLICY_KEYS = frozenset(_WAKE_POLICY_INT_BOUNDS) | frozenset(_WAKE_POLICY_BOOL_KEYS)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ChannelError(ValueError):
    """Base failure for the channels store (always a ``ValueError``)."""


class ChannelNotFoundError(ChannelError):
    """The referenced channel does not exist in this project."""


class ChannelConflictError(ChannelError):
    """Duplicate slug, reserved slug collision, or id/slug mismatch."""


class ChannelArchivedError(ChannelError):
    """The channel is archived and refuses new posts until reopened."""


# ---------------------------------------------------------------------------
# Time helpers (same UTC second-precision ISO-8601 "Z" format as bridge.py)
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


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


def _msg_id(ts_iso: str, seq: int) -> str:
    """``cmsg_<YYYYmmddHHMMSS>_<seq:05d>`` (spec §1.3)."""
    compact = re.sub(r"[^0-9]", "", str(ts_iso)[:19])
    return f"cmsg_{compact}_{int(seq):05d}"


def _truncate_to_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """UTF-8-safe truncation on a character boundary; returns ``(text, truncated)``."""
    raw = str(text)
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw, False
    budget = max(0, max_bytes - 3)  # leave room for the ellipsis
    cut = encoded[:budget].decode("utf-8", errors="ignore")
    return cut + "…", True


# ---------------------------------------------------------------------------
# Identifiers & paths
# ---------------------------------------------------------------------------


def _validate_project_id(project_id) -> str:
    pid = str(project_id or "").strip()
    if not pid or ".." in pid or "/" in pid or "\\" in pid:
        raise ChannelError(f"invalid project_id: {project_id!r}")
    if not _PROJECT_ID_RE.match(pid):
        raise ChannelError(f"invalid project_id: {project_id!r}")
    return pid


def _validate_channel_id(channel_id) -> str:
    cid = str(channel_id or "").strip()
    if not cid or ".." in cid or "/" in cid or "\\" in cid:
        raise ChannelError(f"invalid channel_id: {channel_id!r}")
    if not _CHANNEL_ID_RE.match(cid):
        raise ChannelError(f"invalid channel_id: {channel_id!r}")
    return cid


def _validate_slug(slug) -> str:
    value = str(slug or "").strip().lower()
    if not _SLUG_RE.match(value):
        raise ChannelError(f"invalid slug: {slug!r}")
    return value


def _normalize_initiative_token(epic_id: str) -> str:
    """Deterministic ``<epic_id>`` -> token usable inside ``ch_init_`` / ``init-`` ids.

    Bead epic ids are already lowercase slugs (``wp-m2a``); anything else is folded
    so the derived channel id and slug always pass validation.
    """
    base = str(epic_id or "").strip().lower()
    token = re.sub(r"[^a-z0-9._-]+", "_", base)
    token = re.sub(r"^[^a-z0-9]+", "", token)
    return token[:60]


def _pdir(projects_dir=None) -> pathlib.Path:
    return pathlib.Path(_projects._resolve_projects_dir(projects_dir))


def _channels_dir(pdir: pathlib.Path, project_id: str) -> pathlib.Path:
    """``<pdir>/<project_id>/channels`` with symlink + escape checks (spec §1.1)."""
    pid = _validate_project_id(project_id)
    root = pathlib.Path(pdir)
    target = root / pid
    if target.is_symlink():
        raise ChannelError(f"refusing symlinked project directory: {target}")
    try:
        resolved_root = root.resolve()
        resolved = target.resolve()
        if resolved != resolved_root and resolved_root not in resolved.parents:
            raise ChannelError(f"project directory escapes the projects dir: {target}")
    except (OSError, RuntimeError, ValueError):
        pass
    return target / "channels"


def _index_path(ch_dir: pathlib.Path) -> pathlib.Path:
    return ch_dir / "index.json"


def _cursors_path(ch_dir: pathlib.Path) -> pathlib.Path:
    return ch_dir / "cursors.json"


def _reactions_path(ch_dir: pathlib.Path) -> pathlib.Path:
    return ch_dir / "reactions.json"


def _jsonl_path(ch_dir: pathlib.Path, channel_id: str) -> pathlib.Path:
    return ch_dir / f"{_validate_channel_id(channel_id)}.jsonl"


# ---------------------------------------------------------------------------
# Per-project locking (spec §1.1: per-project ``threading.RLock``)
# ---------------------------------------------------------------------------

_LOCK_REGISTRY_GUARD = threading.Lock()
_PROJECT_LOCKS: dict[str, threading.RLock] = {}


def _lock_key(pdir: pathlib.Path, project_id: str) -> str:
    try:
        path_str = str(pathlib.Path(pdir).resolve())
    except (OSError, RuntimeError, ValueError):
        path_str = str(pdir)
    if os.name == "nt":
        path_str = path_str.lower()  # Windows paths are case-insensitive
    return f"{path_str}::{project_id}"


def _project_lock(pdir: pathlib.Path, project_id: str) -> threading.RLock:
    key = _lock_key(pdir, project_id)
    with _LOCK_REGISTRY_GUARD:
        lock = _PROJECT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROJECT_LOCKS[key] = lock
        return lock


# ---------------------------------------------------------------------------
# Atomic I/O (sibling temp file + fsync + os.replace, Windows backoff retries)
# ---------------------------------------------------------------------------

_REPLACE_RETRY_ATTEMPTS = 8
_REPLACE_RETRY_SLEEP_SEC = 0.05


def _os_replace_with_retry(tmp_path: pathlib.Path, target: pathlib.Path) -> None:
    """``os.replace`` with a short backoff for Windows ``PermissionError`` (AV/indexer locks)."""
    for attempt in range(_REPLACE_RETRY_ATTEMPTS):
        try:
            os.replace(tmp_path, target)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_RETRY_SLEEP_SEC * (attempt + 1))


def _atomic_write_json_unlocked(path: pathlib.Path, payload: dict) -> None:
    """Atomically write UTF-8 LF JSON via sibling temp file + fsync + os.replace."""
    if path.exists() and path.is_symlink():
        raise ChannelError(f"refusing to write through symlink: {path}")
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ChannelError(f"refusing to write into symlink directory: {parent}")
    content = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _os_replace_with_retry(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_strict_unlocked(path: pathlib.Path, *, label: str) -> dict:
    """Read a JSON object; missing -> ``{}``, corrupt/BOM/symlink -> :class:`ChannelError`."""
    if path.is_symlink():
        raise ChannelError(f"{label} must not be a symlink: {path}")
    if not path.is_file():
        return {}
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ChannelError(f"{label} must be UTF-8 without BOM: {path}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ChannelError(f"{label} is not valid UTF-8 JSON ({exc}): {path}") from exc
    if not isinstance(data, dict):
        raise ChannelError(f"{label} root must be a JSON object: {path}")
    return data


def _append_jsonl_unlocked(path: pathlib.Path, record: dict) -> None:
    """Append one compact JSON line (UTF-8, LF) and fsync for crash safety."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _read_jsonl_unlocked(path: pathlib.Path) -> list[dict]:
    """Parse every valid JSON-object line; blank and corrupt lines are skipped."""
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    records: list[dict] = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records


def _tail_seq_unlocked(path: pathlib.Path) -> int:
    """Highest ``seq`` on the last parseable JSONL line, scanning backwards past damage."""
    if not path.is_file():
        return 0
    try:
        raw = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return 0
    for line in reversed(raw.split("\n")):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        seq = rec.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0:
            return seq
    return 0


# ---------------------------------------------------------------------------
# Index & cursors load / reconcile / persist (caller holds the project lock)
# ---------------------------------------------------------------------------


def _load_index_unlocked(pdir: pathlib.Path, project_id: str) -> dict:
    """Load ``index.json``; drop entries with invalid ids; default when missing."""
    data = _read_json_strict_unlocked(_index_path(_channels_dir(pdir, project_id)), label="channels index")
    channels_raw = data.get("channels")
    if channels_raw is None:
        channels_raw = {}
    if not isinstance(channels_raw, dict):
        raise ChannelError(f"channels index 'channels' must be a JSON object: {_index_path(_channels_dir(pdir, project_id))}")
    channels: dict[str, dict] = {}
    for cid, rec in channels_raw.items():
        try:
            valid_cid = _validate_channel_id(cid)
        except ChannelError:
            continue  # tampered/corrupt id: never let it shape a path
        if isinstance(rec, dict):
            rec["id"] = valid_cid
            channels[valid_cid] = rec
    return {"schema": INDEX_SCHEMA, "channels": channels}


def _reconcile_index_unlocked(pdir: pathlib.Path, project_id: str, index: dict) -> bool:
    """Bump each channel's ``last_seq`` to its JSONL tail seq (crash recovery, spec §1.1).

    A crash between the JSONL append and the ``index.json`` write leaves the tail
    ahead of the manifest; reconciling forward guarantees a reused seq is impossible.
    Returns ``True`` when the in-memory index changed.
    """
    ch_dir = _channels_dir(pdir, project_id)
    dirty = False
    for cid, rec in index["channels"].items():
        recorded = rec.get("last_seq")
        if not (isinstance(recorded, int) and not isinstance(recorded, bool) and recorded >= 0):
            recorded = 0
        tail = _tail_seq_unlocked(_jsonl_path(ch_dir, cid))
        if tail > recorded:
            rec["last_seq"] = tail
            dirty = True
    return dirty


def _load_channels_unlocked(pdir: pathlib.Path, project_id: str) -> dict:
    """Load + reconcile the channel index, persisting when a seq was bumped."""
    index = _load_index_unlocked(pdir, project_id)
    if _reconcile_index_unlocked(pdir, project_id, index):
        _atomic_write_json_unlocked(_index_path(_channels_dir(pdir, project_id)), index)
    return index


def _save_index_unlocked(pdir: pathlib.Path, project_id: str, index: dict) -> None:
    _atomic_write_json_unlocked(_index_path(_channels_dir(pdir, project_id)), index)


def _load_cursors_unlocked(pdir: pathlib.Path, project_id: str) -> dict:
    data = _read_json_strict_unlocked(_cursors_path(_channels_dir(pdir, project_id)), label="channels cursors")
    threads_raw = data.get("threads")
    if threads_raw is None:
        threads_raw = {}
    if not isinstance(threads_raw, dict):
        raise ChannelError("channels cursors 'threads' must be a JSON object")
    threads: dict[str, dict] = {}
    for thread_id, per_channel in threads_raw.items():
        if not isinstance(per_channel, dict):
            continue
        clean: dict[str, dict] = {}
        for cid, cursor in per_channel.items():
            try:
                valid_cid = _validate_channel_id(cid)
            except ChannelError:
                continue
            if not isinstance(cursor, dict):
                continue
            last_read = cursor.get("last_read_seq")
            if not (isinstance(last_read, int) and not isinstance(last_read, bool) and last_read >= 0):
                last_read = 0
            last_wake = cursor.get("last_wake_ts")
            clean[valid_cid] = {
                "last_read_seq": last_read,
                "last_wake_ts": str(last_wake) if last_wake else None,
            }
        if clean:
            threads[str(thread_id)] = clean
    return {"schema": CURSORS_SCHEMA, "threads": threads}


def _save_cursors_unlocked(pdir: pathlib.Path, project_id: str, cursors: dict) -> None:
    _atomic_write_json_unlocked(_cursors_path(_channels_dir(pdir, project_id)), cursors)


def _get_cursor(cursors: dict, thread_id: str, channel_id: str) -> dict:
    return cursors.get("threads", {}).get(thread_id, {}).get(channel_id, {})


def _load_reactions_unlocked(pdir: pathlib.Path, project_id: str) -> dict:
    """``{channel_id: {msg_id: {emoji: [actor_key,...]}}}`` from the sidecar.

    A read-time overlay (spec §1.2): missing or corrupt sidecars degrade to empty
    so message reads never break on reaction I/O.
    """
    try:
        data = _read_json_strict_unlocked(
            _reactions_path(_channels_dir(pdir, project_id)), label="channels reactions"
        )
    except (OSError, ChannelError):
        return {}
    raw = data.get("reactions")
    return raw if isinstance(raw, dict) else {}


def _save_reactions_unlocked(pdir: pathlib.Path, project_id: str, reactions: dict) -> None:
    _atomic_write_json_unlocked(
        _reactions_path(_channels_dir(pdir, project_id)),
        {"schema": REACTIONS_SCHEMA, "reactions": reactions},
    )


# ---------------------------------------------------------------------------
# Record builders & field normalization
# ---------------------------------------------------------------------------


def _normalize_wake_policy(stored) -> dict:
    """Merge a stored (possibly partial/tampered) policy onto the defaults."""
    policy = dict(DEFAULT_WAKE_POLICY)
    if isinstance(stored, dict):
        for key, (lo, hi) in _WAKE_POLICY_INT_BOUNDS.items():
            value = stored.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            policy[key] = min(hi, max(lo, int(value)))
        for key in _WAKE_POLICY_BOOL_KEYS:
            if isinstance(stored.get(key), bool):
                policy[key] = stored[key]
    return policy


def _sanitize_wake_policy_patch(patch, current: dict) -> dict:
    """Validate an update patch against the known keys; partial updates allowed."""
    if not isinstance(patch, dict):
        raise ChannelError("wake_policy update must be a JSON object")
    unknown = set(patch) - _WAKE_POLICY_KEYS
    if unknown:
        raise ChannelError(f"unknown wake_policy keys: {sorted(unknown)}")
    policy = dict(current)
    for key in _WAKE_POLICY_BOOL_KEYS:
        if key in patch:
            policy[key] = bool(patch[key])
    for key, (lo, hi) in _WAKE_POLICY_INT_BOUNDS.items():
        if key in patch:
            value = patch[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ChannelError(f"wake_policy.{key} must be a number")
            policy[key] = min(hi, max(lo, int(value)))
    return policy


def _normalize_author(author) -> dict:
    """Coerce an author dict; ``display_name`` always carries the true sender name.

    ``alias_handles`` (legacy handles that resolve to this sender, spec §4.2) and
    ``avatar_emoji`` (spec §1.2) are preserved only when the caller supplies them,
    so the base six-key shape stays stable for system authors and existing readers.
    """
    if not isinstance(author, dict):
        raise ChannelError("author must be a dict with kind/handle/display_name/thread_id/role")
    kind = str(author.get("kind") or "").strip().lower()
    role = str(author.get("role") or "").strip().lower()
    if not kind:
        kind = "human" if role == "human" else "agent"
    handle = str(author.get("handle") or "").strip()
    display_name = str(author.get("display_name") or "").strip() or handle or kind.capitalize()
    rec = {
        "kind": kind,
        "handle": handle,
        "display_name": display_name,
        "emoji": str(author.get("emoji") or ""),
        "thread_id": str(author.get("thread_id") or "").strip(),
        "role": role,
    }
    raw_aliases = author.get("alias_handles")
    if isinstance(raw_aliases, (list, tuple, set)):
        aliases: list[str] = []
        seen_aliases: set[str] = set()
        for item in raw_aliases:
            token = str(item or "").strip().lstrip("@").lower()
            if token and token not in seen_aliases:
                seen_aliases.add(token)
                aliases.append(token)
        if aliases:
            rec["alias_handles"] = aliases[:16]
    avatar = str(author.get("avatar_emoji") or "").strip()
    if avatar:
        rec["avatar_emoji"] = avatar[:16]
    return rec


def _is_human_author(author_rec: dict) -> bool:
    return author_rec["kind"] == "human" or (author_rec["kind"] != "agent" and author_rec["role"] == "human")


def _normalize_refs(refs) -> list[str]:
    if refs is None:
        return []
    if isinstance(refs, (str, bytes)):
        refs = [refs]
    if not isinstance(refs, (list, tuple, set)):
        raise ChannelError("refs must be a list of strings")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in refs:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned[:MAX_REFS]


def _normalize_meta(meta, dedup_key=None) -> dict:
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise ChannelError("meta must be a JSON object")
    clean = copy.deepcopy(meta)
    key = dedup_key if dedup_key is not None else clean.get("dedup_key")
    if key is not None:
        key_text = str(key).strip()
        if key_text:
            clean["dedup_key"] = key_text
        else:
            clean.pop("dedup_key", None)
    return clean


def _preview_text(author_rec: dict, body: str, max_chars: int = 160) -> str:
    """``Rook: Spec draft ready …`` — display name plus a truncated body (spec §1.2)."""
    text = " ".join(str(body).split())
    preview = f"{author_rec['display_name']}: {text}" if author_rec["display_name"] else text
    if len(preview) > max_chars:
        preview = preview[: max_chars - 1].rstrip() + "…"
    return preview


def _new_channel_record(
    project_id: str,
    channel_id: str,
    slug: str,
    *,
    display_name: str,
    title: str,
    kind: str,
    created_by: str,
    wake_policy: dict,
    now: str,
    initiative_id: str | None = None,
    topic: str = "",
    pinned_summary: str = "",
    read_only_for_pups: bool = False,
) -> dict:
    return {
        "id": channel_id,
        "project_id": project_id,
        "slug": slug,
        "display_name": display_name,
        "title": title,
        "kind": kind,
        "initiative_id": initiative_id,
        "read_only_for_pups": bool(read_only_for_pups),
        "status": "active",
        "pinned_summary": str(pinned_summary or "")[:MAX_PINNED_SUMMARY_CHARS],
        "topic": str(topic or ""),
        "created_by": str(created_by or "system"),
        "created_at": now,
        "updated_at": now,
        "archived_at": None,
        "last_seq": 0,
        "last_message_at": None,
        "last_message_preview": None,
        "wake_policy": dict(wake_policy),
    }


def _build_message_record(
    project_id: str,
    channel_id: str,
    seq: int,
    ts: str,
    *,
    kind: str,
    author_rec: dict,
    body: str,
    refs: list[str],
    mentions: list[str],
    hop_count: int,
    meta: dict,
    wake_results: list | None = None,
    thread_root_id: str | None = None,
    reply_to_msg_id: str | None = None,
) -> dict:
    return {
        "id": _msg_id(ts, seq),
        "channel_id": channel_id,
        "project_id": project_id,
        "seq": int(seq),
        "ts": ts,
        "kind": kind,
        "author": dict(author_rec),
        "body": body,
        "thread_root_id": str(thread_root_id).strip() if thread_root_id else None,
        "reply_to_msg_id": str(reply_to_msg_id).strip() if reply_to_msg_id else None,
        "refs": list(refs),
        "mentions": list(mentions),
        "hop_count": int(hop_count),
        "wake_results": list(wake_results or []),
        "meta": dict(meta),
    }


def _validate_body(body) -> str:
    text = str(body or "")
    if not text.strip():
        raise ChannelError("message body must not be empty")
    if len(text.encode("utf-8")) > MAX_BODY_BYTES:
        raise ChannelError(f"message body exceeds {MAX_BODY_BYTES} UTF-8 bytes")
    return text.strip()


def _validate_message_kind(kind) -> str:
    value = str(kind or "note").strip().lower()
    if value not in VALID_MESSAGE_KINDS:
        raise ChannelError(f"invalid message kind: {kind!r}")
    return value


def _append_channel_line_unlocked(
    ch_dir: pathlib.Path,
    rec: dict,
    *,
    kind: str,
    body: str,
    author: dict | None = None,
    refs=None,
    meta=None,
) -> dict:
    """Append a 0-token lifecycle line and update the in-memory record's seq fields.

    Used by the ensure/archive helpers, which already hold the project lock and a
    freshly loaded index; the caller persists the index afterwards.
    """
    author_rec = _normalize_author(author if author is not None else dict(SYSTEM_AUTHOR))
    clean_body = _validate_body(body)
    jsonl_path = _jsonl_path(ch_dir, rec["id"])
    # Crash safety: never reuse a seq that already exists on the file tail, even
    # if the index was saved before the JSONL append (spec §2, atomic-write rule).
    seq = max(int(rec.get("last_seq") or 0), _tail_seq_unlocked(jsonl_path)) + 1
    ts = _now_iso()
    msg = _build_message_record(
        rec["project_id"],
        rec["id"],
        seq,
        ts,
        kind=_validate_message_kind(kind),
        author_rec=author_rec,
        body=clean_body,
        refs=_normalize_refs(refs),
        mentions=parse_mentions(clean_body),
        hop_count=0,
        meta=_normalize_meta(meta),
    )
    _append_jsonl_unlocked(jsonl_path, msg)
    rec["last_seq"] = seq
    rec["last_message_at"] = ts
    rec["last_message_preview"] = _preview_text(author_rec, clean_body)
    rec["updated_at"] = ts
    return msg


# ---------------------------------------------------------------------------
# Mention parsing & bounded delta envelope (spec §4.1, §4.3)
# ---------------------------------------------------------------------------


def parse_mentions(body: str) -> list[str]:
    """Unique lowercase ``@handle`` matches, order preserved, code spans excluded.

    Fenced ``` blocks and inline `code` spans are stripped first so code snippets
    never accidentally wake agents (spec §4.1.1). Broadcast handles are returned
    here too; :func:`post_message` is what refuses to wake them.
    """
    text = str(body or "")
    if not text:
        return []
    text = _FENCED_CODE_RE.sub("\n", text)
    text = _INLINE_CODE_RE.sub(" ", text)
    seen: set[str] = set()
    handles: list[str] = []
    for match in _MENTION_RE.finditer(text):
        handle = match.group(1).lower()
        if handle not in seen:
            seen.add(handle)
            handles.append(handle)
    return handles


def _fmt_hhmm(ts: str) -> str:
    """``2026-12-22T11:12:30Z`` -> ``11:12Z`` for the compact delta lines."""
    epoch = _parse_iso_epoch(ts)
    if epoch is None:
        return "--:--Z"
    try:
        local = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    except (OSError, OverflowError, ValueError):
        return "--:--Z"
    return local.strftime("%H:%MZ")


def build_bounded_delta_envelope(
    channel: dict,
    unread_messages: list[dict],
    *,
    hop_count: int,
    max_messages: int = DELTA_MAX_MESSAGES,
    max_bytes: int = DELTA_MAX_BYTES,
) -> dict:
    """Assemble the wake prompt from unread messages only (spec §4.3).

    Newest ``max_messages`` (10) lines, trimmed oldest-first until the delta block
    fits ``max_bytes`` (2,048 UTF-8 bytes). The triggering message is always
    included; its body is truncated to <= 1,600 bytes if needed. Returns
    ``{"prompt", "delta_count", "delta_bytes", "total_unread", "truncated_count"}``.
    """
    channel = channel if isinstance(channel, dict) else {}
    messages = [m for m in (unread_messages or []) if isinstance(m, dict)]
    messages.sort(key=lambda m: m.get("seq", 0) if isinstance(m.get("seq"), int) else 0)
    total_unread = len(messages)

    max_messages = max(1, int(max_messages))
    max_bytes = max(1, int(max_bytes))
    recent = messages[-max_messages:] if total_unread > max_messages else list(messages)

    policy = _normalize_wake_policy(channel.get("wake_policy"))
    max_hops = int(policy["max_hops"])
    display = str(channel.get("display_name") or f"#{channel.get('slug', 'channel')}")
    channel_id = str(channel.get("id") or "")

    lines: list[str] = []
    for msg in recent:
        seq = msg.get("seq", 0)
        seq_text = seq if isinstance(seq, int) else 0
        author_rec = msg.get("author") if isinstance(msg.get("author"), dict) else {}
        author_name = str(author_rec.get("display_name") or author_rec.get("handle") or "unknown")
        hhmm = _fmt_hhmm(str(msg.get("ts") or ""))
        body_text = str(msg.get("body") or "")
        lines.append(f"[#{seq_text} {hhmm} {author_name}]: {body_text}")

    # Trim oldest lines first until the block fits; never drop the trigger line.
    while len(lines) > 1:
        block = "\n".join(lines)
        if len(block.encode("utf-8")) <= max_bytes:
            break
        lines.pop(0)
    if len(lines) == 1:
        # Single surviving line: guarantee it, truncating the body to <= 1,600 bytes.
        line = lines[0]
        if len(line.encode("utf-8")) > max_bytes:
            prefix, sep, body_part = line.partition("]: ")
            if sep:
                prefix_bytes = len((prefix + sep).encode("utf-8"))
                body_budget = min(TRIGGER_BODY_MAX_BYTES, max_bytes - prefix_bytes - 3)
            else:
                body_budget = 0
            if body_budget <= 0:
                lines = [_truncate_to_bytes(line, max_bytes)[0]]
            else:
                body_text, _ = _truncate_to_bytes(body_part, body_budget)
                lines = [f"{prefix}{sep}{body_text}"]
    delta_count = len(lines)
    block = "\n".join(lines)
    delta_bytes = len(block.encode("utf-8"))

    header = (
        f"[Channel Mention | {display} | hop: {int(hop_count)}/{max_hops} | "
        f"delta: {delta_count}/{total_unread} msgs ({delta_bytes}B)]"
    )
    parts = [header]
    pinned = str(channel.get("pinned_summary") or "").strip()
    if pinned:
        parts.append(f"Pinned: {pinned[:MAX_PINNED_SUMMARY_CHARS]}")
    parts.append("---")
    if block:
        parts.append(block)
    parts.append("---")
    parts.append(f"Reply to channel (0 tokens unless you @mention): POST /api/channels/{channel_id}/messages")
    prompt = "\n".join(parts)

    return {
        "prompt": prompt,
        "delta_count": delta_count,
        "delta_bytes": delta_bytes,
        "total_unread": total_unread,
        "truncated_count": max(0, total_unread - delta_count),
    }


# ---------------------------------------------------------------------------
# Wake fan-out guardrail chain (spec §4.1–§4.3; caller holds the project lock)
# ---------------------------------------------------------------------------


def _suppressed_mentions(mentions: list[str], status: str) -> list[dict]:
    """Message-level suppression: broadcasts stay ``ignored_broadcast`` always."""
    return [
        {"handle": handle, "status": "ignored_broadcast"}
        if handle in BROADCAST_HANDLES
        else {"handle": handle, "status": status}
        for handle in mentions
    ]


def _fan_out_wakes_unlocked(
    *,
    project_id: str,
    channel_rec: dict,
    wake_policy: dict,
    cursors: dict,
    prior_messages: list[dict],
    trigger_msg: dict,
    author_rec: dict,
    next_hop: int,
    is_human: bool,
    resolve_mention_fn,
    wake_fn,
) -> tuple[list[dict], bool]:
    """Resolve every mention, run the guardrails, deliver the allowed wakes.

    Returns ``(wake_results, cursors_advanced)``. Mutates ``cursors`` in place when
    a wake succeeds; the caller persists. ``wake_fn`` is only ever called for
    mentions that passed every gate (broadcast, resolution, self, policy, pup
    fence, fan-out cap, cooldown).
    """
    results: list[dict] = []
    advanced = False
    attempts = 0
    cap = FANOUT_CAP_HUMAN if is_human else FANOUT_CAP_AGENT
    channel_id = str(channel_rec.get("id") or "")
    trigger_seq = int(trigger_msg.get("seq") or 0)
    now_epoch = time.time()

    for handle in trigger_msg.get("mentions") or []:
        # 1. Broadcast handles are plain text, never wakes (spec §0.2 / §4.1.3).
        if handle in BROADCAST_HANDLES:
            results.append({"handle": handle, "status": "ignored_broadcast"})
            continue

        # 2. Same-project resolution via the caller-provided resolver.
        resolution = resolve_mention_fn(handle, project_id)
        if not isinstance(resolution, dict):
            resolution = {}
        status = str(resolution.get("status") or "unknown_handle").strip().lower()
        target_thread_id = str(resolution.get("target_thread_id") or "").strip()
        if status == "ok" and not target_thread_id:
            status = "unknown_handle"  # "ok" with no deliverable target is unresolvable
        if status != "ok" or not target_thread_id:
            entry = {"handle": handle, "status": status}
            for extra in ("reason", "hint", "retry_after_sec"):
                if resolution.get(extra) is not None:
                    entry[extra] = resolution[extra]
            results.append(entry)
            continue

        # 3. Self-mention suppression (spec §4.1.5).
        author_thread = str(author_rec.get("thread_id") or "")
        if author_thread and target_thread_id == author_thread:
            results.append({"handle": handle, "status": "suppressed_self", "target_thread_id": target_thread_id})
            continue

        # 4. Channel mention policy (system feeds default to allow_agent_mentions=False).
        if not wake_policy["allow_agent_mentions"] and not is_human:
            results.append({"handle": handle, "status": "suppressed_policy", "target_thread_id": target_thread_id})
            continue

        # 5. Pup fence: Pups escalate blockers to their parent Beta, not channel wakes.
        if author_rec["role"] == "pup" and not wake_policy["allow_pup_mentions"]:
            results.append({"handle": handle, "status": "suppressed_pup_fence", "target_thread_id": target_thread_id})
            continue

        # 6. Fan-out cap (spec §4.2.1): counts wake_fn attempts, bounding worst-case cost.
        if attempts >= cap:
            results.append({"handle": handle, "status": "suppressed_mention_cap", "target_thread_id": target_thread_id})
            continue

        # 7. Per-target cooldown; human-authored messages bypass it (spec §4.2.3).
        cursor = _get_cursor(cursors, target_thread_id, channel_id)
        cooldown_sec = int(wake_policy["cooldown_sec"])
        if not is_human and cooldown_sec > 0:
            last_wake_epoch = _parse_iso_epoch(cursor.get("last_wake_ts"))
            if last_wake_epoch is not None:
                elapsed = now_epoch - last_wake_epoch
                if elapsed < cooldown_sec:
                    results.append({
                        "handle": handle,
                        "status": "suppressed_cooldown",
                        "target_thread_id": target_thread_id,
                        "retry_after_sec": max(1, int(math.ceil(cooldown_sec - elapsed))),
                    })
                    continue

        # 8. Bounded unread delta (spec §4.3): this thread's unread window only.
        last_read_seq = int(cursor.get("last_read_seq") or 0)
        unread = [
            m for m in prior_messages
            if isinstance(m.get("seq"), int) and not isinstance(m.get("seq"), bool) and m["seq"] > last_read_seq
        ]
        unread.append(trigger_msg)
        envelope = build_bounded_delta_envelope(
            channel_rec,
            unread,
            hop_count=next_hop,
            max_messages=int(wake_policy["max_delta_messages"]),
            max_bytes=int(wake_policy["max_delta_bytes"]),
        )

        # 9. Deliver. Paid-route / pulse gates are the caller's resolver + wake_fn.
        attempts += 1
        delivery = wake_fn(
            target_thread_id=target_thread_id,
            prompt=envelope["prompt"],
            channel=copy.deepcopy(channel_rec),
            message=copy.deepcopy(trigger_msg),
            hop_count=next_hop,
        )
        delivery = delivery if isinstance(delivery, dict) else {}
        if delivery.get("ok") is True:
            thread_entry = cursors.setdefault("threads", {}).setdefault(target_thread_id, {})
            existing = thread_entry.get(channel_id)
            if not isinstance(existing, dict):
                existing = {}
            thread_entry[channel_id] = {
                "last_read_seq": max(int(existing.get("last_read_seq") or 0), trigger_seq),
                "last_wake_ts": _now_iso(),
            }
            advanced = True
            results.append({
                "handle": handle,
                "target_thread_id": target_thread_id,
                "status": "woken",
                "delta_count": envelope["delta_count"],
                "delta_bytes": envelope["delta_bytes"],
                "hop_count": next_hop,
            })
        else:
            entry = {
                "handle": handle,
                "target_thread_id": target_thread_id,
                "status": str(delivery.get("status") or "wake_failed"),
                "hop_count": next_hop,
            }
            for extra in ("reason", "error", "retry_after_sec"):
                if delivery.get(extra) is not None:
                    entry[extra] = delivery[extra]
            results.append(entry)
    return results, advanced


# ---------------------------------------------------------------------------
# Channel lifecycle (spec §2)
# ---------------------------------------------------------------------------


def ensure_system_channels(project_id, *, projects_dir=None) -> list[dict]:
    """Idempotently seed ``#ops-pulse`` and ``#deploys`` (0-token, non-archivable)."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        now = _now_iso()
        dirty = False
        for cid, slug, title, topic in SYSTEM_CHANNELS:
            if cid not in index["channels"]:
                index["channels"][cid] = _new_channel_record(
                    pid, cid, slug,
                    display_name=f"#{slug}",
                    title=title,
                    kind="system",
                    created_by="system",
                    wake_policy=dict(SYSTEM_WAKE_POLICY),
                    now=now,
                    topic=topic,
                    read_only_for_pups=True,  # spec §3: system channels are pup-locked
                )
                dirty = True
        if dirty:
            _save_index_unlocked(pdir, pid, index)
        return [copy.deepcopy(index["channels"][cid]) for cid, _slug, _title, _topic in SYSTEM_CHANNELS]


def ensure_initiative_channel(project_id, epic: dict, *, projects_dir=None) -> dict:
    """Create/update ``ch_init_<epic_id>`` from a Bead epic dict (idempotent, 0 tokens).

    Handles the full lifecycle (spec §2): kickoff line on creation, title sync on
    edit, auto-archive + summary line when the epic closes, auto-reopen + restore
    line when it transitions back to ``open``/``in_progress``.
    """
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    if not isinstance(epic, dict):
        raise ChannelError("epic must be a Bead dict with id/title/status/labels/issue_type")
    epic_id = str(epic.get("id") or "").strip()
    if not epic_id:
        raise ChannelError("epic must carry an id")
    base = epic_id.lower()
    chan_token = re.sub(r"[^a-z0-9._-]+", "_", base)
    chan_token = re.sub(r"^[^a-z0-9]+", "", chan_token)[:60]
    slug_token = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:58]
    if not slug_token:
        slug_token = chan_token.replace(".", "-").replace("_", "-").strip("-")[:58]
    if not chan_token or not slug_token:
        raise ChannelError(f"epic id has no usable characters: {epic_id!r}")
    channel_id = _validate_channel_id(f"ch_init_{chan_token}")
    slug = _validate_slug(f"init-{slug_token}")

    epic_status = str(epic.get("status") or "open").strip().lower()
    title = str(epic.get("title") or "").strip() or f"Initiative: {epic_id}"

    with _project_lock(pdir, pid):
        ch_dir = _channels_dir(pdir, pid)
        index = _load_channels_unlocked(pdir, pid)
        rec = index["channels"].get(channel_id)
        now = _now_iso()
        if rec is None:
            rec = _new_channel_record(
                pid, channel_id, slug,
                display_name=f"#{slug}",
                title=title,
                kind="initiative",
                created_by="system",
                wake_policy=dict(DEFAULT_WAKE_POLICY),
                now=now,
                initiative_id=epic_id,
            )
            index["channels"][channel_id] = rec
            _append_channel_line_unlocked(
                ch_dir, rec, kind="system",
                body=f"Channel provisioned for Initiative {epic_id}: {title}",
            )
            _save_index_unlocked(pdir, pid, index)
        else:
            changed = False
            if rec.get("title") != title:
                rec["title"] = title
                changed = True
            if epic_status == "closed":
                if rec.get("status") != "archived":
                    _append_channel_line_unlocked(
                        ch_dir, rec, kind="summary",
                        body=f"Initiative {epic_id} closed — archiving channel.",
                    )
                    rec["status"] = "archived"
                    rec["archived_at"] = now
                    changed = True
            elif rec.get("status") == "archived":
                rec["status"] = "active"
                rec["archived_at"] = None
                _append_channel_line_unlocked(
                    ch_dir, rec, kind="system",
                    body="Initiative reopened — channel restored",
                )
                changed = True
            if changed:
                rec["updated_at"] = now
                _save_index_unlocked(pdir, pid, index)
        return copy.deepcopy(rec)


def sync_initiative_channels(project_id, epics: list[dict], *, projects_dir=None) -> list[dict]:
    """Ensure system channels, then reconcile every Initiative epic (spec §2.2).

    An epic qualifies when ``issue_type == "epic"`` and ``"initiative"`` is among
    its labels. Returns the reconciled initiative channel records in epic order.
    """
    if not isinstance(epics, (list, tuple)):
        raise ChannelError("epics must be a list of Bead dicts")
    ensure_system_channels(project_id, projects_dir=projects_dir)
    reconciled: list[dict] = []
    for epic in epics:
        if not isinstance(epic, dict):
            continue
        issue_type = str(epic.get("issue_type") or "").strip().lower()
        labels = epic.get("labels") or []
        if isinstance(labels, str):
            labels = [labels]
        if not isinstance(labels, (list, tuple, set)):
            continue
        label_set = {str(item).strip().lower() for item in labels}
        if issue_type != "epic" or "initiative" not in label_set:
            continue
        reconciled.append(ensure_initiative_channel(project_id, epic, projects_dir=projects_dir))
    return reconciled


def create_custom_channel(
    project_id,
    *,
    slug,
    title,
    topic: str = "",
    pinned_summary: str = "",
    created_by: str = "human",
    display_name: str = "",
    projects_dir=None,
) -> dict:
    """Create a human/Alpha custom channel; 409-style conflict on duplicate/reserved slug.

    ``display_name`` defaults to ``#<slug>`` when omitted.
    """
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    slug_norm = _validate_slug(slug)
    if slug_norm in RESERVED_SLUGS or slug_norm.startswith(RESERVED_SLUG_PREFIXES):
        raise ChannelConflictError(f"slug '{slug_norm}' is reserved for system/initiative channels")
    channel_id = _validate_channel_id("ch_" + slug_norm.replace("-", "_"))
    title_text = str(title or "").strip()
    if not title_text:
        raise ChannelError("custom channel title must not be empty")
    display_name_norm = str(display_name or "").strip()[:120] or f"#{slug_norm}"
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        for existing in index["channels"].values():
            if existing.get("slug") == slug_norm or existing.get("id") == channel_id:
                raise ChannelConflictError(f"channel slug '{slug_norm}' already exists")
        rec = _new_channel_record(
            pid, channel_id, slug_norm,
            display_name=display_name_norm,
            title=title_text,
            kind="custom",
            created_by=str(created_by or "human").strip() or "human",
            wake_policy=dict(DEFAULT_WAKE_POLICY),
            now=_now_iso(),
            topic=str(topic or ""),
            pinned_summary=str(pinned_summary or "").strip(),
        )
        index["channels"][channel_id] = rec
        _save_index_unlocked(pdir, pid, index)
        return copy.deepcopy(rec)


def list_channels(
    project_id,
    *,
    include_archived: bool = False,
    kind=None,
    thread_id=None,
    projects_dir=None,
) -> dict:
    """List channels (ensuring system channels exist) with per-thread unread counts."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    kind_filter = str(kind).strip().lower() if kind else None
    if kind_filter is not None and kind_filter not in VALID_CHANNEL_KINDS:
        raise ChannelError(f"invalid kind filter: {kind!r}")
    ensure_system_channels(project_id, projects_dir=projects_dir)
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        cursors = _load_cursors_unlocked(pdir, pid) if thread_id else None
        records = []
        for rec in index["channels"].values():
            if not include_archived and rec.get("status") != "active":
                continue
            if kind_filter is not None and rec.get("kind") != kind_filter:
                continue
            records.append(rec)
        kind_rank = {"system": 0, "initiative": 1, "custom": 2}
        records.sort(key=lambda r: str(r.get("last_message_at") or r.get("created_at") or ""), reverse=True)
        records.sort(key=lambda r: kind_rank.get(str(r.get("kind")), 9))
        unread_by_channel: dict[str, int] = {}
        if cursors is not None:
            for rec in records:
                cursor = _get_cursor(cursors, str(thread_id), str(rec.get("id")))
                last_read = int(cursor.get("last_read_seq") or 0)
                unread_by_channel[str(rec.get("id"))] = max(0, int(rec.get("last_seq") or 0) - last_read)
        return {
            "channels": [copy.deepcopy(r) for r in records],
            "unread_by_channel": unread_by_channel,
        }


def get_channel(project_id, channel_id, *, projects_dir=None) -> dict | None:
    """One channel record, or ``None`` when it does not exist. Pure read (no seeding)."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        rec = index["channels"].get(cid)
        return copy.deepcopy(rec) if rec is not None else None


def update_channel(project_id, channel_id, updates: dict, *, projects_dir=None) -> dict:
    """Update ``title``/``topic``/``pinned_summary`` (<= 280 chars)/sanitized ``wake_policy``."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    if not isinstance(updates, dict):
        raise ChannelError("updates must be a JSON object")
    allowed = {"title", "topic", "pinned_summary", "wake_policy", "display_name", "read_only_for_pups"}
    unknown = set(updates) - allowed
    if unknown:
        raise ChannelError(f"update_channel only supports {sorted(allowed)}; unknown keys: {sorted(unknown)}")
    if not updates:
        raise ChannelError("update_channel requires at least one of: title, topic, pinned_summary, wake_policy, display_name, read_only_for_pups")
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        rec = index["channels"].get(cid)
        if rec is None:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        if "title" in updates:
            title = str(updates["title"] or "").strip()
            if not title:
                raise ChannelError("title must not be empty")
            rec["title"] = title
        if "display_name" in updates:
            display = str(updates["display_name"] or "").strip()
            if not display:
                raise ChannelError("display_name must not be empty")
            rec["display_name"] = display[:120]
        if "read_only_for_pups" in updates:
            raw_ro = updates["read_only_for_pups"]
            if not isinstance(raw_ro, bool):
                raise ChannelError("read_only_for_pups must be a boolean")
            rec["read_only_for_pups"] = raw_ro
        if "topic" in updates:
            rec["topic"] = str(updates["topic"] or "")
        if "pinned_summary" in updates:
            rec["pinned_summary"] = str(updates["pinned_summary"] or "").strip()[:MAX_PINNED_SUMMARY_CHARS]
        if "wake_policy" in updates:
            current = _normalize_wake_policy(rec.get("wake_policy"))
            rec["wake_policy"] = _sanitize_wake_policy_patch(updates["wake_policy"], current)
        rec["updated_at"] = _now_iso()
        _save_index_unlocked(pdir, pid, index)
        return copy.deepcopy(rec)


def archive_channel(
    project_id,
    channel_id,
    *,
    archived: bool = True,
    reason: str = "",
    actor: str = "human",
    projects_dir=None,
) -> dict:
    """Archive/unarchive a channel with a 0-token log line; system channels are refused."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    want_archived = bool(archived)
    actor_text = str(actor or "").strip() or "human"
    reason_text = str(reason or "").strip()[:MAX_PINNED_SUMMARY_CHARS]
    with _project_lock(pdir, pid):
        ch_dir = _channels_dir(pdir, pid)
        index = _load_channels_unlocked(pdir, pid)
        rec = index["channels"].get(cid)
        if rec is None:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        if rec.get("kind") == "system":
            raise ChannelError("system channels cannot be archived")
        target = "archived" if want_archived else "active"
        if rec.get("status") == target:
            return copy.deepcopy(rec)  # idempotent no-op
        now = _now_iso()
        slug = str(rec.get("slug") or cid)
        if want_archived:
            body = f"Channel #{slug} archived by {actor_text}"
            if reason_text:
                body += f": {reason_text}"
            _append_channel_line_unlocked(ch_dir, rec, kind="summary", body=body)
            rec["status"] = "archived"
            rec["archived_at"] = now
        else:
            rec["status"] = "active"
            rec["archived_at"] = None
            _append_channel_line_unlocked(ch_dir, rec, kind="system", body=f"Channel #{slug} restored by {actor_text}")
        rec["updated_at"] = now
        _save_index_unlocked(pdir, pid, index)
        return copy.deepcopy(rec)


# ---------------------------------------------------------------------------
# Messages (spec §1.3, §3, §4)
# ---------------------------------------------------------------------------


def _coerce_seq_int(value, *, name: str) -> int:
    if isinstance(value, bool):
        raise ChannelError(f"{name} must be an integer, got bool")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            raise ChannelError(f"{name} must be an integer: {value!r}") from None
    raise ChannelError(f"{name} must be an integer: {value!r}")


def _apply_enrich(enrich_author_fn, author_rec):
    """Overlay a read-time enrichment onto an author dict; never fatal (spec §5.2).

    The enricher receives a shallow copy and returns a dict (or anything falsy /
    non-dict to keep the original). Exceptions fall back to the stored author so
    a broken roster can never break a read.
    """
    if not callable(enrich_author_fn) or not isinstance(author_rec, dict):
        return author_rec
    try:
        enriched = enrich_author_fn(dict(author_rec))
    except Exception:
        return author_rec
    return enriched if isinstance(enriched, dict) else author_rec


def list_messages(
    project_id,
    channel_id,
    *,
    since_seq=None,
    before_seq=None,
    limit=50,
    kind=None,
    thread_root_id=None,
    include_replies=False,
    enrich_author_fn=None,
    projects_dir=None,
) -> dict:
    """Paginated messages with Slack-thread filtering, reply enrichment & reactions.

    ``since_seq``/``before_seq`` filters, ``kind`` filter, limit clamped [1, 200].

    Threading (spec §1.2/§1.3): ``thread_root_id=<msg id>`` returns that root plus
    every reply sharing it; otherwise the default view returns top-level messages
    only, each enriched with ``reply_count``/``last_reply_at``/``reply_authors`` so
    the UI renders thread pills without N+1 fetches, and ``include_replies=True``
    returns every message. Every returned message carries a ``reactions`` map
    merged from the sidecar (the JSONL log itself stays append-only).

    ``enrich_author_fn(author_dict) -> dict | None`` is applied at read time to
    every returned author (and to reply authors feeding ``reply_authors``) so the
    HTTP layer can overlay live roster names/avatars without rewriting history
    (spec §5.2); the JSONL log itself stays append-only.

    Returns the newest ``limit`` matches in ascending seq order with ``has_more``
    when older matches were trimmed.
    """
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    kind_filter = str(kind).strip().lower() if kind else None
    if kind_filter is not None and kind_filter not in VALID_MESSAGE_KINDS:
        raise ChannelError(f"invalid message kind filter: {kind!r}")
    since = None if since_seq is None else _coerce_seq_int(since_seq, name="since_seq")
    before = None if before_seq is None else _coerce_seq_int(before_seq, name="before_seq")
    if isinstance(limit, bool):
        raise ChannelError(f"limit must be an integer: {limit!r}")
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        raise ChannelError(f"limit must be an integer: {limit!r}") from None
    limit_value = min(200, max(1, limit_value))
    thread_filter = str(thread_root_id or "").strip() or None
    if isinstance(include_replies, str):
        include_replies = include_replies.strip().lower() in ("1", "true", "yes", "on")
    with _project_lock(pdir, pid):
        ch_dir = _channels_dir(pdir, pid)
        index = _load_channels_unlocked(pdir, pid)
        rec = index["channels"].get(cid)
        if rec is None:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        messages = _read_jsonl_unlocked(_jsonl_path(ch_dir, cid))
        reactions_root = _load_reactions_unlocked(pdir, pid)

    def _seq_of(m: dict):
        seq = m.get("seq")
        return seq if isinstance(seq, int) and not isinstance(seq, bool) else None

    messages.sort(key=lambda m: _seq_of(m) or 0)
    if thread_filter and not any(str(m.get("id") or "") == thread_filter for m in messages):
        raise ChannelError(f"thread_root_id does not exist in channel: {thread_filter!r}")
    replies_by_root: dict[str, list[dict]] = {}
    for m in messages:
        root = str(m.get("thread_root_id") or "").strip()
        if root:
            replies_by_root.setdefault(root, []).append(m)
    filtered = []
    for m in messages:
        seq = _seq_of(m)
        if seq is None:
            continue
        if thread_filter:
            if str(m.get("id") or "") != thread_filter and str(m.get("thread_root_id") or "").strip() != thread_filter:
                continue
        elif not include_replies and str(m.get("thread_root_id") or "").strip():
            continue
        if since is not None and seq <= since:
            continue
        if before is not None and seq >= before:
            continue
        if kind_filter is not None and str(m.get("kind") or "") != kind_filter:
            continue
        filtered.append(m)
    has_more = len(filtered) > limit_value
    page = filtered[-limit_value:] if has_more else filtered
    per_channel_reactions = reactions_root.get(cid)
    per_channel_reactions = per_channel_reactions if isinstance(per_channel_reactions, dict) else {}
    out_messages = []
    for m in page:
        rec_m = copy.deepcopy(m)
        mid = str(rec_m.get("id") or "")
        per_msg = per_channel_reactions.get(mid)
        clean_reactions: dict[str, list[str]] = {}
        if isinstance(per_msg, dict):
            for emoji, actors in per_msg.items():
                if isinstance(actors, list):
                    clean_reactions[str(emoji)] = [str(a) for a in actors if isinstance(a, str)]
        rec_m["reactions"] = clean_reactions
        rec_m["author"] = _apply_enrich(enrich_author_fn, rec_m.get("author"))
        if not str(rec_m.get("thread_root_id") or "").strip():
            replies = replies_by_root.get(mid, [])
            rec_m["reply_count"] = len(replies)
            last_reply_ts = ""
            reply_authors: list[str] = []
            for reply in replies:
                ts_text = str(reply.get("ts") or "")
                if ts_text > last_reply_ts:
                    last_reply_ts = ts_text
                author_rec = _apply_enrich(
                    enrich_author_fn,
                    reply.get("author") if isinstance(reply.get("author"), dict) else {},
                )
                author_name = str(author_rec.get("display_name") or author_rec.get("handle") or "").strip()
                if author_name and author_name not in reply_authors:
                    reply_authors.append(author_name)
            rec_m["last_reply_at"] = last_reply_ts or None
            rec_m["reply_authors"] = reply_authors[:5]
        out_messages.append(rec_m)
    return {
        "channel_id": cid,
        "messages": out_messages,
        "last_seq": int(rec.get("last_seq") or 0),
        "has_more": has_more,
    }


def _resolve_thread_fields(prior_messages: list, *, thread_root_id=None, reply_to_msg_id=None) -> tuple:
    """Validate ``thread_root_id``/``reply_to_msg_id`` and apply the 1-level flatten (spec §1.2).

    A reply to a message that is itself already a reply inherits that reply's
    ``thread_root_id`` (never nested trees); a reply to a top-level message roots
    the thread at that message's id. Returns ``(thread_root_id, reply_to_msg_id)``
    with ``None`` for top-level posts. Unknown ids raise :class:`ChannelError`.
    """
    root_in = str(thread_root_id or "").strip() or None
    reply_in = str(reply_to_msg_id or "").strip() or None
    if not root_in and not reply_in:
        return None, None
    by_id: dict[str, dict] = {}
    for msg in prior_messages or []:
        if not isinstance(msg, dict):
            continue
        mid = str(msg.get("id") or "").strip()
        if mid:
            by_id[mid] = msg
    reply_to = None
    thread_root = None
    if reply_in:
        target = by_id.get(reply_in)
        if target is None:
            raise ChannelError(f"reply_to_msg_id does not exist in channel: {reply_in!r}")
        reply_to = reply_in
        prior_root = str(target.get("thread_root_id") or "").strip()
        thread_root = prior_root or reply_in  # flatten: reply-to-a-reply keeps the root
    if root_in:
        if root_in not in by_id:
            raise ChannelError(f"thread_root_id does not exist in channel: {root_in!r}")
        if reply_to is not None and thread_root != root_in:
            raise ChannelError(
                f"thread_root_id {root_in!r} conflicts with the flattened root {thread_root!r} "
                f"of reply target {reply_to!r}"
            )
        thread_root = root_in
    return thread_root, reply_to


def post_message(
    project_id,
    channel_id,
    *,
    body,
    author: dict,
    kind: str = "note",
    refs=None,
    no_wake: bool = False,
    hop_count: int = 0,
    meta=None,
    dedup_key=None,
    thread_root_id=None,
    reply_to_msg_id=None,
    resolve_mention_fn=None,
    wake_fn=None,
    is_pulse_lock_drain: bool = False,
    projects_dir=None,
) -> dict:
    """Append a message to the channel log, then run the zero-wake guardrail chain.

    Zero-wake by default: the post is pure JSONL append + SSE-ready record at 0
    LLM tokens. Wakes happen only for explicit ``@handle`` mentions on
    ``note``/``handoff`` messages when both ``resolve_mention_fn`` and ``wake_fn``
    are supplied; every guardrail in spec §4.1–§4.3 is then enforced per target
    (broadcast refusal, policy, pup fence, self, fan-out cap, hop limit,
    cooldown, pulse drain) and the delivered prompt carries only the bounded
    unread delta.

    Returns ``{"ok": True, "deduped": False, "message", "wake_results", "channel"}``,
    or on a ``dedup_key`` hit inside the tail window
    ``{"ok": True, "deduped": True, "message": <existing>, "wake_results": []}``.
    """
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    clean_body = _validate_body(body)
    clean_kind = _validate_message_kind(kind)
    clean_refs = _normalize_refs(refs)
    clean_meta = _normalize_meta(meta, dedup_key)
    author_rec = _normalize_author(author)
    is_human = _is_human_author(author_rec)
    hop = max(0, _coerce_seq_int(hop_count, name="hop_count"))

    with _project_lock(pdir, pid):
        ch_dir = _channels_dir(pdir, pid)
        ch_dir.mkdir(parents=True, exist_ok=True)
        index = _load_channels_unlocked(pdir, pid)
        rec = index["channels"].get(cid)
        if rec is None:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        if rec.get("status") == "archived":
            raise ChannelArchivedError(f"channel {cid} is archived; reopen it before posting")
        wake_policy = _normalize_wake_policy(rec.get("wake_policy"))

        jsonl_path = _jsonl_path(ch_dir, cid)
        prior_messages = _read_jsonl_unlocked(jsonl_path)

        # Dedup: a key inside the tail window suppresses the duplicate (spec §3).
        dedup = clean_meta.get("dedup_key")
        if dedup:
            for prior in reversed(prior_messages[-DEDUP_WINDOW:]):
                prior_meta = prior.get("meta")
                if isinstance(prior_meta, dict) and prior_meta.get("dedup_key") == dedup:
                    return {
                        "ok": True,
                        "deduped": True,
                        "message": copy.deepcopy(prior),
                        "wake_results": [],
                    }

        file_tail_seq = 0
        for prior in prior_messages:
            pseq = prior.get("seq")
            if isinstance(pseq, int) and not isinstance(pseq, bool) and pseq > file_tail_seq:
                file_tail_seq = pseq
        seq = max(int(rec.get("last_seq") or 0), file_tail_seq) + 1
        ts = _now_iso()
        mentions = parse_mentions(clean_body)
        clean_thread_root, clean_reply_to = _resolve_thread_fields(
            prior_messages, thread_root_id=thread_root_id, reply_to_msg_id=reply_to_msg_id
        )
        trigger_msg = _build_message_record(
            pid, cid, seq, ts,
            kind=clean_kind,
            author_rec=author_rec,
            body=clean_body,
            refs=clean_refs,
            mentions=mentions,
            hop_count=hop,
            meta=clean_meta,
            thread_root_id=clean_thread_root,
            reply_to_msg_id=clean_reply_to,
        )

        wake_results: list[dict] = []
        cursors: dict | None = None
        cursors_dirty = False
        wake_allowed = (
            bool(mentions)
            and not no_wake
            and clean_kind in WAKEABLE_MESSAGE_KINDS
            and wake_fn is not None
            and resolve_mention_fn is not None
        )
        if wake_allowed:
            next_hop = 1 if is_human else hop + 1
            if next_hop > int(wake_policy["max_hops"]):
                wake_results = _suppressed_mentions(mentions, "suppressed_hop_limit")
            elif is_pulse_lock_drain:
                wake_results = _suppressed_mentions(mentions, "deferred_pulse_drain")
            else:
                cursors = _load_cursors_unlocked(pdir, pid)
                wake_results, cursors_dirty = _fan_out_wakes_unlocked(
                    project_id=pid,
                    channel_rec=rec,
                    wake_policy=wake_policy,
                    cursors=cursors,
                    prior_messages=prior_messages,
                    trigger_msg=trigger_msg,
                    author_rec=author_rec,
                    next_hop=next_hop,
                    is_human=is_human,
                    resolve_mention_fn=resolve_mention_fn,
                    wake_fn=wake_fn,
                )
        else:
            wake_results = _suppressed_mentions(mentions, "suppressed_no_wake")

        trigger_msg["wake_results"] = wake_results
        _append_jsonl_unlocked(jsonl_path, trigger_msg)

        rec["last_seq"] = seq
        rec["last_message_at"] = ts
        rec["last_message_preview"] = _preview_text(author_rec, clean_body)
        rec["updated_at"] = ts
        _save_index_unlocked(pdir, pid, index)
        if cursors_dirty and cursors is not None:
            _save_cursors_unlocked(pdir, pid, cursors)

        return {
            "ok": True,
            "deduped": False,
            "message": copy.deepcopy(trigger_msg),
            "wake_results": copy.deepcopy(wake_results),
            "channel": copy.deepcopy(rec),
        }


def append_system_event(
    project_id,
    channel_id,
    *,
    kind,
    body,
    refs=None,
    meta=None,
    dedup_key=None,
    thread_root_id=None,
    reply_to_msg_id=None,
    projects_dir=None,
) -> dict:
    """0-token server-hook emitter (spec §3): system author, never wakes, dedup-ready.

    System channels (``#ops-pulse``/``#deploys``) are auto-seeded when missing;
    any other channel must already exist. Returns the :func:`post_message` result.
    ``thread_root_id``/``reply_to_msg_id`` group consecutive events into one
    Slack-style thread (spec §3.1.1).
    """
    _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    if cid in {entry[0] for entry in SYSTEM_CHANNELS}:
        ensure_system_channels(project_id, projects_dir=projects_dir)
    return post_message(
        project_id, cid,
        body=body,
        author=dict(SYSTEM_AUTHOR),
        kind=kind,
        refs=refs,
        no_wake=True,
        meta=meta,
        dedup_key=dedup_key,
        thread_root_id=thread_root_id,
        reply_to_msg_id=reply_to_msg_id,
        projects_dir=projects_dir,
    )


def mark_read(project_id, channel_id, *, thread_id, seq, projects_dir=None) -> dict:
    """Monotonically advance a thread's read cursor (never moves backward)."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    thread = str(thread_id or "").strip()
    if not thread:
        raise ChannelError("thread_id is required")
    seq_value = _coerce_seq_int(seq, name="seq")
    if seq_value < 0:
        raise ChannelError("seq must be >= 0")
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        if cid not in index["channels"]:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        cursors = _load_cursors_unlocked(pdir, pid)
        thread_entry = cursors.setdefault("threads", {}).setdefault(thread, {})
        existing = thread_entry.get(cid)
        if not isinstance(existing, dict):
            existing = {}
        last_wake = existing.get("last_wake_ts")
        thread_entry[cid] = {
            "last_read_seq": max(int(existing.get("last_read_seq") or 0), seq_value),
            "last_wake_ts": last_wake if isinstance(last_wake, str) and last_wake else None,
        }
        _save_cursors_unlocked(pdir, pid, cursors)
        return {"ok": True, "last_read_seq": thread_entry[cid]["last_read_seq"]}


def read_cursor(project_id, channel_id, *, thread_id, projects_dir=None) -> dict:
    """A thread's read cursor for one channel: ``last_read_seq`` + ``last_wake_ts``."""
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    thread = str(thread_id or "").strip()
    if not thread:
        raise ChannelError("thread_id is required")
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        if cid not in index["channels"]:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        cursors = _load_cursors_unlocked(pdir, pid)
    cursor = _get_cursor(cursors, thread, cid)
    last_wake = cursor.get("last_wake_ts")
    return {
        "last_read_seq": int(cursor.get("last_read_seq") or 0),
        "last_wake_ts": last_wake if isinstance(last_wake, str) and last_wake else None,
    }


def toggle_reaction(
    project_id,
    channel_id,
    msg_id,
    emoji,
    actor_key,
    *,
    projects_dir=None,
) -> dict:
    """0-token reaction toggle persisted in the sidecar ``reactions.json`` (spec §1.2).

    ``actor_key`` identifies the reactor (thread id, or a stable per-human key);
    toggling with the same key removes the emoji, a new key adds it. The JSONL log
    itself is never rewritten: reactions merge into messages on read only.
    Returns ``{ok, channel_id, msg_id, emoji, added, actors, reactions}`` where
    ``actors`` is the final actor list for the emoji and ``reactions`` the message's
    full map after the toggle.
    """
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    cid = _validate_channel_id(channel_id)
    mid = str(msg_id or "").strip()
    if not mid:
        raise ChannelError("msg_id is required")
    emoji_text = str(emoji or "").strip()
    if not emoji_text:
        raise ChannelError("emoji is required")
    if len(emoji_text) > 32:
        raise ChannelError("emoji must be at most 32 characters")
    actor = str(actor_key or "").strip()
    if not actor:
        raise ChannelError("actor_key is required")
    if len(actor) > 128:
        raise ChannelError("actor_key must be at most 128 characters")
    with _project_lock(pdir, pid):
        ch_dir = _channels_dir(pdir, pid)
        index = _load_channels_unlocked(pdir, pid)
        if cid not in index["channels"]:
            raise ChannelNotFoundError(f"unknown channel: {cid}")
        messages = _read_jsonl_unlocked(_jsonl_path(ch_dir, cid))
        if not any(str(m.get("id") or "") == mid for m in messages):
            raise ChannelNotFoundError(f"message {mid!r} does not exist in channel {cid}")
        reactions_root = _load_reactions_unlocked(pdir, pid)
        per_channel = reactions_root.setdefault(cid, {})
        if not isinstance(per_channel, dict):
            per_channel = {}
            reactions_root[cid] = per_channel
        per_msg = per_channel.get(mid)
        if not isinstance(per_msg, dict):
            per_msg = {}
        actors = per_msg.get(emoji_text)
        if not isinstance(actors, list):
            actors = [str(a) for a in (actors or []) if isinstance(a, str)]
        added = actor not in actors
        if added:
            actors = (actors + [actor])[:64]
            per_msg[emoji_text] = actors
        else:
            remaining = [a for a in actors if a != actor]
            if remaining:
                per_msg[emoji_text] = remaining
            else:
                per_msg.pop(emoji_text, None)
        if per_msg:
            per_channel[mid] = per_msg
        else:
            per_channel.pop(mid, None)
        if per_channel:
            reactions_root[cid] = per_channel
        else:
            reactions_root.pop(cid, None)
        _save_reactions_unlocked(pdir, pid, reactions_root)
        final_actors = [str(a) for a in per_msg.get(emoji_text, [])]
        clean_reactions: dict[str, list[str]] = {}
        for em, acts in per_msg.items():
            if isinstance(acts, list):
                clean_reactions[em] = [str(a) for a in acts]
        return {
            "ok": True,
            "channel_id": cid,
            "msg_id": mid,
            "emoji": emoji_text,
            "added": added,
            "actors": final_actors,
            "reactions": clean_reactions,
        }


# ---------------------------------------------------------------------------
# Passive digest & plugin events (spec §4.4, §6.2)
# ---------------------------------------------------------------------------


def format_unread_channels_digest(
    project_id,
    thread_id,
    *,
    exclude_channel_ids=None,
    max_channels: int = DIGEST_MAX_CHANNELS,
    max_chars: int = DIGEST_MAX_CHARS,
    projects_dir=None,
) -> str:
    """One passive line (<= 180 chars) of unread channels, or ``""`` when none.

    Pure read: never seeds channels and never wakes anyone. Top ``max_channels``
    active channels by newest activity; ``exclude_channel_ids`` skips the channel
    whose mention triggered the turn.
    """
    pdir = _pdir(projects_dir)
    pid = _validate_project_id(project_id)
    thread = str(thread_id or "").strip()
    if not thread:
        return ""
    excluded = {str(c) for c in (exclude_channel_ids or [])}
    try:
        top_n = max(1, int(max_channels))
    except (TypeError, ValueError):
        top_n = DIGEST_MAX_CHANNELS
    try:
        char_cap = max(40, int(max_chars))
    except (TypeError, ValueError):
        char_cap = DIGEST_MAX_CHARS
    with _project_lock(pdir, pid):
        index = _load_channels_unlocked(pdir, pid)
        cursors = _load_cursors_unlocked(pdir, pid)
    candidates = []
    for rec in index["channels"].values():
        cid = str(rec.get("id") or "")
        if not cid or cid in excluded or rec.get("status") != "active":
            continue
        cursor = _get_cursor(cursors, thread, cid)
        last_read = int(cursor.get("last_read_seq") or 0)
        unread = max(0, int(rec.get("last_seq") or 0) - last_read)
        if unread <= 0:
            continue
        candidates.append({
            "id": cid,
            "display": str(rec.get("display_name") or f"#{rec.get('slug') or cid}"),
            "unread": unread,
            "activity": str(rec.get("last_message_at") or rec.get("created_at") or ""),
            "since": last_read,
        })
    if not candidates:
        return ""
    candidates.sort(key=lambda c: c["activity"], reverse=True)
    top = candidates[:top_n]
    line = ""
    while True:
        first = top[0]
        suffix = f" — GET /api/channels/{first['id']}/messages?since={first['since']}"
        items = ", ".join(f"{c['display']} ({c['unread']} new)" for c in top)
        line = f"[Channels: {items}{suffix}]"
        if len(line) <= char_cap or len(top) <= 1:
            break
        top.pop()
    if len(line) > char_cap:
        line = line[: char_cap - 1].rstrip() + "…"
    return line


def build_plugin_channel_event(
    event_type: str,
    *,
    channel: dict,
    message: dict | None = None,
    wake_result: dict | None = None,
) -> dict:
    """Redacted read-only ``events.schema`` 1.1.0 payload (spec §6.2).

    Zero-leak guarantee: never includes thread tokens, raw filesystem paths or
    full unbounded bodies; ``body_excerpt`` is whitespace-collapsed and truncated
    to <= 200 chars. Zero-wake guarantee: plugins consuming these events are
    strictly read-only in v1.
    """
    etype = str(event_type or "").strip()
    if etype not in _PLUGIN_EVENT_TYPES:
        raise ChannelError(f"unknown plugin channel event type: {event_type!r}")
    if not isinstance(channel, dict):
        raise ChannelError("channel must be a dict")
    project_id = str(channel.get("project_id") or "")
    channel_id = str(channel.get("id") or "")
    slug = str(channel.get("slug") or "")
    now = _now_iso()

    if etype == "channels.created":
        payload = {
            "project_id": project_id,
            "channel_id": channel_id,
            "slug": slug,
            "kind": str(channel.get("kind") or ""),
            "initiative_id": channel.get("initiative_id"),
            "ts": now,
        }
    elif etype == "channels.archived":
        payload = {
            "project_id": project_id,
            "channel_id": channel_id,
            "slug": slug,
            "archived": channel.get("status") == "archived",
            "ts": now,
        }
    elif etype == "channels.message_posted":
        if not isinstance(message, dict):
            raise ChannelError("channels.message_posted requires a message dict")
        author_rec = message.get("author") if isinstance(message.get("author"), dict) else {}
        body_excerpt = " ".join(str(message.get("body") or "").split())[:200]
        wake_results = message.get("wake_results") if isinstance(message.get("wake_results"), list) else []
        wake_count = sum(
            1 for w in wake_results
            if isinstance(w, dict) and str(w.get("status") or "") == "woken"
        )
        mentions = [str(m) for m in (message.get("mentions") or []) if isinstance(m, str)]
        ts = str(message.get("ts") or now)
        seq = message.get("seq")
        payload = {
            "project_id": project_id,
            "channel_id": channel_id,
            "slug": slug,
            "seq": seq if isinstance(seq, int) and not isinstance(seq, bool) else 0,
            "kind": str(message.get("kind") or ""),
            "author_handle": str(author_rec.get("handle") or ""),
            "author_kind": str(author_rec.get("kind") or ""),
            "body_excerpt": body_excerpt,
            "mentions": mentions,
            "wake_count": wake_count,
            "ts": ts,
        }
    else:  # channels.wake_triggered
        if not isinstance(wake_result, dict):
            raise ChannelError("channels.wake_triggered requires a wake_result dict")

        def _int_field(key: str) -> int:
            value = wake_result.get(key)
            if isinstance(value, bool):
                return 0
            return value if isinstance(value, int) else 0

        payload = {
            "project_id": project_id,
            "channel_id": channel_id,
            "target_handle": str(wake_result.get("handle") or ""),
            "status": str(wake_result.get("status") or ""),
            "delta_count": _int_field("delta_count"),
            "delta_bytes": _int_field("delta_bytes"),
            "hop_count": _int_field("hop_count"),
            "ts": now,
        }
    return {"event": etype, "domain": "channels", "ts": str(payload.get("ts") or now), "payload": payload}


__all__ = [
    "DEN_PROJECT_ID",
    "SYSTEM_CHANNELS",
    "SYSTEM_AUTHOR",
    "BROADCAST_HANDLES",
    "VALID_CHANNEL_KINDS",
    "VALID_MESSAGE_KINDS",
    "WAKEABLE_MESSAGE_KINDS",
    "MAX_BODY_BYTES",
    "MAX_PINNED_SUMMARY_CHARS",
    "MAX_REFS",
    "FANOUT_CAP_AGENT",
    "FANOUT_CAP_HUMAN",
    "DELTA_MAX_MESSAGES",
    "DELTA_MAX_BYTES",
    "TRIGGER_BODY_MAX_BYTES",
    "DEDUP_WINDOW",
    "DIGEST_MAX_CHANNELS",
    "DIGEST_MAX_CHARS",
    "DEFAULT_WAKE_POLICY",
    "SYSTEM_WAKE_POLICY",
    "INDEX_SCHEMA",
    "CURSORS_SCHEMA",
    "REACTIONS_SCHEMA",
    "RESERVED_SLUGS",
    "RESERVED_SLUG_PREFIXES",
    "ChannelError",
    "ChannelNotFoundError",
    "ChannelConflictError",
    "ChannelArchivedError",
    "ensure_system_channels",
    "ensure_initiative_channel",
    "sync_initiative_channels",
    "create_custom_channel",
    "list_channels",
    "get_channel",
    "update_channel",
    "archive_channel",
    "list_messages",
    "post_message",
    "append_system_event",
    "mark_read",
    "read_cursor",
    "toggle_reaction",
    "parse_mentions",
    "build_bounded_delta_envelope",
    "format_unread_channels_digest",
    "build_plugin_channel_event",
]