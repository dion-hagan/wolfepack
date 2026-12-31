#!/usr/bin/env python3
"""Per-project Bead attachments sidecar store and progression story builder (wp-ew5.1).

Phase 1 of Initiative ``wp-ew5`` (*Bead Attachments & Progression Story*). The module is
pure stdlib and knows nothing about HTTP: Phase 2 (``wp-ew5.2``) wires it into
``server.py`` routes and the ``wolfeden.attachments[]`` / ``wolfeden.story[]`` payloads
in ``beads_store.py``.

Storage layout (per project, mirroring ``beads-links.json``)::

    <projects_dir>/<project_id>/beads-attachments.json                     # manifest index
    <projects_dir>/<project_id>/beads-attachments/<bead_id>/<att_id>.<ext> # snapshot blobs

Two storage modes:

``snapshot``
    The payload was copied into the durable sidecar directory, so it survives thread
    rotation and worktree removal. Inline ``content``/``content_bytes`` always land
    here, and so does ``file_path`` when ``snapshot_from_file=True``.

``pointer``
    The payload stays in the user's workspace and the record only remembers where.
    ``delete_attachment`` never unlinks a pointer target.

Safety model
------------
- ``project_id``, ``bead_id`` and ``att_id`` are validated as single safe path
  components before any path is built: ``..``, path separators and NUL bytes are
  rejected by the id validators.
- A pointer target must resolve inside ``allowed_roots`` and must not be a protected
  secret name (``.env``, ``*.pem``, ``*.key``, ``id_rsa``, ``.credentials.json``).
  Every read re-validates the fence, so a symlink that later points outside fails
  closed with ``PermissionError`` rather than leaking the target.
- Manifest and blob writes are atomic: sibling temp file + ``fsync`` + ``os.replace``
  under a per-store ``threading.RLock``. Symlinks are refused on both the write target
  and its parent directory, matching ``plugin_contracts._atomic_write_json``.

Stdlib only. Never reads ``.env`` or credential files.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import html as _html
import json
import os
import pathlib
import re
import tempfile
import threading
import uuid
from typing import Any, Iterable, Sequence

# --- schema & vocabulary ---------------------------------------------------------

ATTACHMENTS_SCHEMA = "beads-attachments.v1"
STORY_ITEM_SCHEMA = "story_item.v1"

MANIFEST_FILENAME = "beads-attachments.json"
ATTACHMENTS_DIR_NAME = "beads-attachments"

#: Fallback sidecar root. Callers should pass ``projects_dir`` explicitly (tests always
#: do); :func:`default_projects_dir` resolves the real precedence at call time.
DEFAULT_PROJECTS_DIR = pathlib.Path.home() / ".wolfepack" / "projects"

VALID_KINDS: frozenset[str] = frozenset({
    "mockup", "design", "report", "screenshot", "diff", "diagram", "doc", "other",
})
VALID_STAGES: frozenset[str] = frozenset({
    "scoping", "design", "build", "review", "verification", "closed",
})
#: Chronological order of the stages; used for tie-breaks and UI ordering.
STAGE_ORDER: tuple[str, ...] = ("scoping", "design", "build", "review", "verification", "closed")
VALID_AUTHOR_KINDS: frozenset[str] = frozenset({"human", "agent", "system"})
VALID_SOURCE_ORIGINS: frozenset[str] = frozenset({
    "upload", "chat_card", "visual_inbox", "artifact", "cli", "auto_capture",
})
VALID_STORAGE_MODES: frozenset[str] = frozenset({"snapshot", "pointer"})

DEFAULT_STAGE = "build"
DEFAULT_KIND = "doc"

MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024  # 10 MB inline / copied payload cap
MAX_TITLE_LEN = 200
MAX_SUMMARY_LEN = 1000
MAX_ID_LEN = 240
MAX_SNAPSHOT_RELDEPTH = 4

# --- id & token shapes -------------------------------------------------------------

VALID_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VALID_BEAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ATT_ID_RE = re.compile(r"^att_[0-9a-f]{10}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")

# --- mime / extension tables ---------------------------------------------------------

#: The only extensions a snapshot blob may ever be named with. Anything outside this
#: table becomes ``.bin``, so a caller-supplied mime or filename can never steer the
#: on-disk name towards a protected or executable suffix.
MIME_EXTENSIONS: dict[str, str] = {
    "text/html": ".html",
    "image/svg+xml": ".svg",
    "text/markdown": ".md",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
    "text/x-diff": ".diff",
    "text/plain": ".txt",
    "application/octet-stream": ".bin",
}

#: File suffixes that may be carried over from a pointer target's own name.
SAFE_PATH_SUFFIXES: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".pdf", ".txt", ".md", ".markdown",
    ".html", ".htm", ".diff", ".patch", ".json", ".yaml", ".yml", ".csv", ".log",
    ".py", ".js", ".ts", ".go", ".rs", ".sh", ".ps1", ".css", ".xml",
})

FALLBACK_EXTENSION = ".bin"

# --- protected secret names (pointer fence) -------------------------------------------

PROTECTED_SECRET_BASENAMES: frozenset[str] = frozenset({
    ".env",
    ".credentials.json",
    "credentials.json",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "auth.json",
    "runtime-tokens.json",
    ".netrc",
    "_netrc",
    ".npmrc",
    ".pypirc",
    ".htpasswd",
    "wolfeden-projects.json",
})
PROTECTED_SECRET_SUFFIXES: frozenset[str] = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".gpg", ".asc",
})
PROTECTED_SECRET_PREFIXES: tuple[str, ...] = (".env.",)

# --- magic bytes for mime sniffing ------------------------------------------------------

_MAGIC_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF", "application/pdf"),
    (b"RIFF", "image/webp"),
)


# --- low-level helpers --------------------------------------------------------------------


def _utc_now_iso(ts: float | None = None) -> str:
    """Strict ``YYYY-MM-DDTHH:MM:SSZ`` UTC timestamp."""
    if ts is None:
        ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return (
        datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_iso_utc(val: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 string (``Z`` or an offset), a numeric epoch, or a datetime.

    Returns a tz-aware UTC datetime, or ``None`` when the value is missing or unusable.
    Tolerant on input; :func:`to_iso_utc` produces the strict output form.
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, datetime.datetime):
        dt = val
    elif isinstance(val, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(float(val), datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(val).strip()
        if not text:
            return None
        try:
            return datetime.datetime.fromtimestamp(float(text), datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
        iso = text[:-1] + "+00:00" if text[-1:] in ("Z", "z") else text
        try:
            dt = datetime.datetime.fromisoformat(iso)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def to_iso_utc(val: Any) -> str | None:
    """Lenient timestamp in, strict ``...Z`` UTC string out; ``None`` when unparseable."""
    dt = parse_iso_utc(val)
    if dt is None:
        return None
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def require_iso_utc(val: Any, field_name: str) -> str:
    """Like :func:`to_iso_utc` but raises ``ValueError`` on a missing/unparseable value."""
    out = to_iso_utc(val)
    if out is None:
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp, got {val!r}")
    return out


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: pathlib.Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _file_size(path: pathlib.Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _is_symlink(path: pathlib.Path) -> bool:
    """``path.is_symlink()`` that degrades to ``False`` on an unreadable path.

    Never wrap the ``raise`` in the same ``try`` as this probe: ``PermissionError`` is
    an ``OSError`` subclass, so a combined ``except OSError`` would swallow the very
    refusal it is meant to raise.
    """
    try:
        return bool(path.is_symlink())
    except OSError:
        return False


def _reject_symlink(path: pathlib.Path, label: str) -> None:
    """Fail closed when ``path`` or any of its parent directories is a symlink."""
    if _is_symlink(path):
        raise PermissionError(f"refusing to write through symlink: {label}: {path}")
    for parent in path.parents:
        if _is_symlink(parent):
            raise PermissionError(f"refusing to write into symlink directory: {label}: {parent}")


def _atomic_write_json(path: pathlib.Path, payload: Any, *, label: str) -> None:
    """Atomically write UTF-8 LF JSON (no BOM) via sibling temp + fsync + os.replace."""
    _reject_symlink(path, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: pathlib.Path, data: bytes, *, label: str) -> None:
    """Atomically write a binary payload (same temp + fsync + replace discipline)."""
    _reject_symlink(path, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# --- id validators -------------------------------------------------------------------------


def validate_project_id(project_id: Any) -> str:
    """Validate a project id as a single safe path component. Raises ``ValueError``."""
    if not isinstance(project_id, str):
        raise ValueError("project_id must be a string")
    if "\x00" in project_id:
        raise ValueError("project_id must not contain NUL bytes")
    text = project_id.strip()
    if not text or not VALID_PROJECT_ID_RE.fullmatch(text):
        raise ValueError("invalid project_id; expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if ".." in text:
        raise ValueError(f"project_id must not contain '..': {project_id!r}")
    return text


def validate_bead_id(bead_id: Any) -> str:
    """Validate a bead id as a single safe path component. Raises ``ValueError``."""
    if not isinstance(bead_id, str):
        raise ValueError("bead_id must be a string")
    if "\x00" in bead_id:
        raise ValueError("bead_id must not contain NUL bytes")
    text = bead_id.strip()
    if not text or not VALID_BEAD_ID_RE.fullmatch(text):
        raise ValueError("invalid bead_id; expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    if ".." in text:
        raise ValueError(f"bead_id must not contain '..': {bead_id!r}")
    if text.startswith("-"):
        raise ValueError(f"bead_id must not start with '-': {bead_id!r}")
    return text


def validate_att_id(att_id: Any) -> str:
    """Validate an attachment id (``att_<10 hex>``). Raises ``ValueError``."""
    if not isinstance(att_id, str):
        raise ValueError("attachment id must be a string")
    if "\x00" in att_id:
        raise ValueError("attachment id must not contain NUL bytes")
    text = att_id.strip()
    if not ATT_ID_RE.fullmatch(text):
        raise ValueError(f"invalid attachment id: {att_id!r}; expected att_<10 lowercase hex>")
    return text


def new_att_id() -> str:
    """Generate a fresh ``att_<10 hex>`` attachment id."""
    return f"att_{uuid.uuid4().hex[:10]}"


def _clean_optional_token(val: Any, field_name: str, *, max_len: int = MAX_ID_LEN) -> str | None:
    """Normalize an optional id-ish token; ``None`` when absent, ``ValueError`` when bad."""
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string or null")
    text = val.strip()
    if not text:
        return None
    if len(text) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    if "\x00" in text or re.search(r"[\x00-\x1f\x7f]", text):
        raise ValueError(f"{field_name} must not contain control characters")
    return text


# --- pointer fence -------------------------------------------------------------------------


def is_protected_secret_name(path: pathlib.Path | str) -> bool:
    """True when ``path`` names a secret-ish file the fence must refuse to pointer at."""
    try:
        p = path if isinstance(path, pathlib.Path) else pathlib.Path(str(path))
    except (TypeError, ValueError):
        return True
    name = p.name.lower()
    if name in PROTECTED_SECRET_BASENAMES:
        return True
    if p.suffix.lower() in PROTECTED_SECRET_SUFFIXES:
        return True
    for prefix in PROTECTED_SECRET_PREFIXES:
        if name.startswith(prefix):
            return True
    return False


def _within_roots(resolved: pathlib.Path, allowed_roots: Any) -> bool:
    """True when ``resolved`` equals or sits inside one of ``allowed_roots``."""
    if isinstance(allowed_roots, (str, bytes, os.PathLike)):
        allowed_roots = [allowed_roots]
    if not isinstance(allowed_roots, (list, tuple, set, frozenset)):
        try:
            allowed_roots = list(allowed_roots)
        except TypeError:
            raise ValueError("allowed_roots must be an iterable of paths") from None
    for raw_root in allowed_roots:
        if raw_root is None or isinstance(raw_root, bool):
            continue
        if isinstance(raw_root, bytes):
            try:
                raw_root = raw_root.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if not isinstance(raw_root, (str, os.PathLike)):
            continue
        try:
            root = pathlib.Path(str(raw_root).strip()).expanduser().resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved == root or root in resolved.parents:
            return True
    return False


def validate_fenced_path(
    file_path: Any,
    allowed_roots: Any,
    *,
    base_dir: Any = None,
    label: str = "file_path",
    missing_ok: bool = False,
) -> pathlib.Path:
    """Resolve ``file_path`` and prove it is a regular file inside ``allowed_roots``.

    Rules, all failing closed with ``ValueError`` / ``PermissionError``:

    - ``allowed_roots`` is required: no fence means no pointer.
    - ``..`` segments and NUL bytes are rejected in the raw input.
    - a relative path resolves against ``base_dir``, else the first allowed root,
      else the current working directory.
    - the resolved path must not be a protected secret name.
    - the resolved path must be an existing regular file (no symlink escape: a symlink
      pointing outside the fence resolves outside it and is therefore rejected), unless
      ``missing_ok=True`` — the read path uses that to raise ``FileNotFoundError`` of
      its own rather than a generic ``ValueError`` for a target that has since gone.
    """
    if allowed_roots is None:
        raise ValueError("allowed_roots is required to attach or read a workspace file path")
    if not isinstance(file_path, (str, bytes, os.PathLike)) or isinstance(file_path, bool):
        raise ValueError(f"{label} must be a path string")
    if isinstance(file_path, bytes):
        try:
            file_path = file_path.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"{label} must be valid UTF-8") from None
    text = str(file_path).strip()
    if not text:
        raise ValueError(f"{label} must not be empty")
    if "\x00" in text:
        raise ValueError(f"{label} must not contain NUL bytes")
    parts = re.split(r"[/\\]", text)
    if any(part == ".." for part in parts):
        raise ValueError(f"{label} must not contain '..' traversal: {file_path!r}")

    if base_dir is not None:
        base = pathlib.Path(str(base_dir)).expanduser()
    else:
        roots = allowed_roots if isinstance(allowed_roots, (list, tuple)) else [allowed_roots]
        first = next((r for r in roots if r and not isinstance(r, bool)), None)
        base = pathlib.Path(str(first)).expanduser() if first else pathlib.Path.cwd()
    if not base.is_absolute():
        base = pathlib.Path.cwd() / base

    candidate = pathlib.Path(text)
    resolved = (candidate if candidate.is_absolute() else base / candidate).expanduser().resolve(strict=False)

    if is_protected_secret_name(resolved):
        raise PermissionError(f"{label} points at a protected secret file: {resolved.name}")
    if not _within_roots(resolved, allowed_roots):
        raise PermissionError(f"{label} is outside the allowed project roots: {resolved}")
    if _is_symlink(resolved):
        raise PermissionError(f"{label} is a symlink and cannot be attached: {resolved}")
    if not missing_ok and not resolved.is_file():
        raise ValueError(f"{label} is not an existing file: {resolved}")
    return resolved


# --- field validators -----------------------------------------------------------------------


def validate_kind(kind: Any) -> str:
    """Validate an attachment kind (lowercased). Raises ``ValueError``."""
    if not isinstance(kind, str):
        raise ValueError("kind must be a string")
    text = kind.strip().lower()
    if text not in VALID_KINDS:
        raise ValueError(f"kind must be one of {sorted(VALID_KINDS)}, got {kind!r}")
    return text


def validate_stage(stage: Any, *, default: str = DEFAULT_STAGE) -> str:
    """Validate a progression stage (lowercased); ``default`` when omitted/empty."""
    if stage is None:
        return default
    if not isinstance(stage, str):
        raise ValueError("stage must be a string")
    text = stage.strip().lower()
    if not text:
        return default
    if text not in VALID_STAGES:
        raise ValueError(f"stage must be one of {sorted(VALID_STAGES)}, got {stage!r}")
    return text


def validate_title(title: Any) -> str:
    """Validate a required attachment title (1..``MAX_TITLE_LEN`` chars)."""
    if not isinstance(title, str):
        raise ValueError("title must be a string")
    text = title.strip()
    if not text:
        raise ValueError("title must not be empty")
    if len(text) > MAX_TITLE_LEN:
        raise ValueError(f"title must be at most {MAX_TITLE_LEN} characters")
    if "\x00" in text:
        raise ValueError("title must not contain NUL bytes")
    return text


def validate_summary(summary: Any) -> str:
    """Validate an optional attachment summary (0..``MAX_SUMMARY_LEN`` chars)."""
    if summary is None:
        return ""
    if not isinstance(summary, str):
        raise ValueError("summary must be a string")
    text = summary.strip()
    if len(text) > MAX_SUMMARY_LEN:
        raise ValueError(f"summary must be at most {MAX_SUMMARY_LEN} characters")
    if "\x00" in text:
        raise ValueError("summary must not contain NUL bytes")
    return text


def validate_mime_type(mime_type: Any) -> str | None:
    """Validate an RFC-5646-shaped media type (lowercased); ``None`` when omitted."""
    if mime_type is None:
        return None
    if not isinstance(mime_type, str):
        raise ValueError("mime_type must be a string")
    text = mime_type.strip().lower()
    if not text:
        return None
    if "\x00" in text or not MEDIA_TYPE_RE.fullmatch(text):
        raise ValueError(f"invalid mime_type: {mime_type!r}")
    return text


def validate_author(author: Any) -> dict[str, Any]:
    """Normalize an attachment author into ``{kind, handle, display_name, thread_id}``."""
    raw = author if isinstance(author, dict) else {}
    kind = raw.get("kind")
    if kind is None:
        kind = "agent"
    if not isinstance(kind, str) or kind.strip().lower() not in VALID_AUTHOR_KINDS:
        raise ValueError(f"author.kind must be one of {sorted(VALID_AUTHOR_KINDS)}, got {kind!r}")
    handle = _clean_optional_token(raw.get("handle"), "author.handle", max_len=MAX_ID_LEN) or ""
    display = _clean_optional_token(raw.get("display_name"), "author.display_name", max_len=MAX_TITLE_LEN)
    if display is None:
        display = handle or kind.title()
    thread_id = _clean_optional_token(raw.get("thread_id"), "author.thread_id")
    return {"kind": kind.strip().lower(), "handle": handle, "display_name": display, "thread_id": thread_id}


def validate_source(source: Any) -> dict[str, Any]:
    """Normalize an attachment source into ``{origin, thread_id, card_id}``."""
    raw = source if isinstance(source, dict) else {}
    origin = raw.get("origin")
    if origin is None:
        origin = "upload"
    if not isinstance(origin, str) or origin.strip().lower() not in VALID_SOURCE_ORIGINS:
        raise ValueError(f"source.origin must be one of {sorted(VALID_SOURCE_ORIGINS)}, got {origin!r}")
    thread_id = _clean_optional_token(raw.get("thread_id"), "source.thread_id")
    card_id = _clean_optional_token(raw.get("card_id"), "source.card_id")
    return {"origin": origin.strip().lower(), "thread_id": thread_id, "card_id": card_id}


# --- mime / extension inference -------------------------------------------------------------


def extension_for_mime(mime_type: Any) -> str:
    """The fixed safe extension for a media type; ``.bin`` when it is not in the table."""
    if not isinstance(mime_type, str):
        return FALLBACK_EXTENSION
    return MIME_EXTENSIONS.get(mime_type.strip().lower(), FALLBACK_EXTENSION)


def sniff_mime_type(data: bytes) -> str:
    """Best-effort media type from magic bytes, then text heuristics. Never raises."""
    if not data:
        return "text/plain"
    for signature, mime in _MAGIC_SIGNATURES:
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "application/octet-stream"
    head = text.lstrip()[:400].lower()
    if head.startswith("<!doctype html") or head.startswith("<html"):
        return "text/html"
    if "<svg" in head:
        return "image/svg+xml"
    stripped = text.lstrip()
    if stripped.startswith("diff --git ") or (
        stripped.startswith("--- ") and "\n+++ " in text[:400]
    ):
        return "text/x-diff"
    first_line = stripped.split("\n", 1)[0] if stripped else ""
    if first_line.startswith("#") or "```" in text or re.search(r"(?m)^\s*[-*]\s+\[[ xX]\]", text):
        return "text/markdown"
    return "text/plain"


def _safe_extension(*, mime_type: Any = None, file_path: Any = None) -> str:
    """Resolve the on-disk extension for a new blob: mime table, then a safe suffix."""
    if mime_type:
        ext = MIME_EXTENSIONS.get(str(mime_type).strip().lower())
        if ext:
            return ext
    if file_path:
        try:
            suffix = pathlib.Path(str(file_path)).suffix.lower()
        except (TypeError, ValueError):
            suffix = ""
        if suffix in SAFE_PATH_SUFFIXES and suffix not in PROTECTED_SECRET_SUFFIXES:
            return suffix
    return FALLBACK_EXTENSION


def _coerce_payload(content: Any, content_bytes: Any) -> bytes:
    """Normalize the inline ``content`` / ``content_bytes`` pair into one bytes payload."""
    if content is not None and content_bytes is not None:
        raise ValueError("provide either content or content_bytes, not both")
    if content is not None:
        if isinstance(content, bytes):
            raise ValueError("content must be a string; use content_bytes for binary data")
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        try:
            return content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("content is not valid UTF-8 text") from exc
    if content_bytes is not None:
        if isinstance(content_bytes, (bytes, bytearray)):
            return bytes(content_bytes)
        if isinstance(content_bytes, memoryview):
            return content_bytes.tobytes()
        raise ValueError("content_bytes must be bytes-like")
    raise ValueError("one of content, content_bytes or file_path is required")


def _enforce_snapshot_size(data: bytes) -> int:
    size = len(data)
    if size > MAX_SNAPSHOT_BYTES:
        raise ValueError(
            f"snapshot payload is {size} bytes; the cap is {MAX_SNAPSHOT_BYTES} bytes"
        )
    return size


# --- the store ------------------------------------------------------------------------------


class BeadAttachmentsError(ValueError):
    """Base error for the attachments store (always a ``ValueError``)."""


class BeadAttachmentsStore:
    """Per-project Bead attachments sidecar store.

    Every public method takes ``project_id`` (and usually ``bead_id``) and is safe to
    call concurrently: all reads and writes happen under one ``threading.RLock`` and
    every mutation lands through an atomic temp-file + ``fsync`` + ``os.replace``.

    ``projects_dir`` defaults to :func:`default_projects_dir` and is injectable so tests
    (and Phase 2's per-project routing) never touch live ``~/.wolfepack`` state.
    """

    def __init__(self, *, projects_dir: Any = None) -> None:
        self._projects_dir_override = (
            pathlib.Path(str(projects_dir)).expanduser() if projects_dir is not None else None
        )
        self._lock = threading.RLock()

    # -- paths ----------------------------------------------------------------------------

    @property
    def projects_dir(self) -> pathlib.Path:
        return self._projects_dir_override if self._projects_dir_override is not None else default_projects_dir()

    def manifest_path(self, project_id: Any) -> pathlib.Path:
        """``<projects_dir>/<project_id>/beads-attachments.json``."""
        pid = validate_project_id(project_id)
        return self.projects_dir / pid / MANIFEST_FILENAME

    def blob_root(self, project_id: Any) -> pathlib.Path:
        """``<projects_dir>/<project_id>/beads-attachments``."""
        pid = validate_project_id(project_id)
        return self.projects_dir / pid / ATTACHMENTS_DIR_NAME

    def blob_dir(self, project_id: Any, bead_id: Any) -> pathlib.Path:
        """``<projects_dir>/<project_id>/beads-attachments/<bead_id>``."""
        pid = validate_project_id(project_id)
        bid = validate_bead_id(bead_id)
        return self.blob_root(pid) / bid

    def _blob_path(self, project_id: Any, bead_id: Any, att_id: Any, relpath: Any) -> pathlib.Path:
        """Resolve a recorded ``snapshot_relpath`` and prove it stays inside the bead dir."""
        bdir = self.blob_dir(project_id, bead_id)
        if not isinstance(relpath, str) or not relpath.strip():
            raise BeadAttachmentsError(f"attachment record is missing snapshot_relpath: {att_id!r}")
        rel = relpath.strip().replace("\\", "/")
        if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
            raise PermissionError(f"snapshot_relpath must be relative: {relpath!r}")
        parts = rel.split("/")
        if len(parts) > MAX_SNAPSHOT_RELDEPTH or any(p in ("", ".", "..") for p in parts):
            raise PermissionError(f"snapshot_relpath escapes the bead directory: {relpath!r}")
        resolved = (bdir / rel).resolve(strict=False)
        bdir_resolved = bdir.resolve(strict=False)
        if resolved != bdir_resolved and bdir_resolved not in resolved.parents:
            raise PermissionError(f"snapshot_relpath escapes the bead directory: {relpath!r}")
        return resolved

    # -- manifest -------------------------------------------------------------------------

    def _empty_manifest(self, project_id: str) -> dict[str, Any]:
        return {
            "schema": ATTACHMENTS_SCHEMA,
            "project_id": project_id,
            "updated_at": _utc_now_iso(),
            "by_bead": {},
        }

    def _read_manifest_locked(self, project_id: str) -> dict[str, Any]:
        """Load and normalize the manifest. The caller must hold ``self._lock``."""
        path = self.manifest_path(project_id)
        if _is_symlink(path):
            raise PermissionError(f"refusing to read attachments manifest through symlink: {path}")
        if not path.exists():
            return self._empty_manifest(project_id)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise BeadAttachmentsError(f"could not read attachments manifest {path}: {exc}") from exc
        if raw.startswith(b"\xef\xbb\xbf"):
            raise BeadAttachmentsError(f"attachments manifest must be UTF-8 without BOM: {path}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BeadAttachmentsError(f"attachments manifest is not valid JSON: {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise BeadAttachmentsError(f"attachments manifest root must be an object: {path}")
        out = self._empty_manifest(project_id)
        by_bead = data.get("by_bead")
        if isinstance(by_bead, dict):
            clean: dict[str, list[dict[str, Any]]] = {}
            for raw_bid, records in by_bead.items():
                bid = str(raw_bid or "").strip()
                if not bid or not isinstance(records, list):
                    continue
                kept = [rec for rec in records if isinstance(rec, dict) and str(rec.get("id") or "").strip()]
                if kept:
                    clean[bid] = kept
            out["by_bead"] = clean
        if isinstance(data.get("updated_at"), str):
            out["updated_at"] = data["updated_at"]
        return out

    def _write_manifest_locked(self, project_id: str, manifest: dict[str, Any]) -> None:
        """Persist the manifest atomically. The caller must hold ``self._lock``."""
        manifest["schema"] = ATTACHMENTS_SCHEMA
        manifest["project_id"] = project_id
        manifest["updated_at"] = _utc_now_iso()
        _atomic_write_json(self.manifest_path(project_id), manifest, label="attachments manifest")

    # -- reads ------------------------------------------------------------------------------

    def list_attachments(
        self,
        project_id: Any,
        bead_id: Any,
        *,
        kind: Any = None,
        stage: Any = None,
    ) -> list[dict[str, Any]]:
        """Attachments on one bead, oldest first, optionally filtered by kind/stage.

        Ties on ``created_at`` keep manifest (insertion) order: the sort is stable, so
        two attachments filed in the same second come back the way they were added.
        Returns deep copies so a caller can never mutate stored state.
        """
        pid = validate_project_id(project_id)
        bid = validate_bead_id(bead_id)
        kind_filter = validate_kind(kind) if kind else None
        stage_filter = validate_stage(stage, default="") if stage else None
        with self._lock:
            records = list(self._read_manifest_locked(pid).get("by_bead", {}).get(bid, []))
        out = [copy.deepcopy(rec) for rec in records]
        if kind_filter:
            out = [rec for rec in out if str(rec.get("kind") or "") == kind_filter]
        if stage_filter:
            out = [rec for rec in out if str(rec.get("stage") or "") == stage_filter]
        out.sort(key=lambda rec: str(rec.get("created_at") or ""))
        return out

    def get_attachment(self, project_id: Any, bead_id: Any, att_id: Any) -> dict[str, Any] | None:
        """One attachment record (deep copy), or ``None`` when it does not exist."""
        pid = validate_project_id(project_id)
        bid = validate_bead_id(bead_id)
        aid = validate_att_id(att_id)
        with self._lock:
            records = self._read_manifest_locked(pid).get("by_bead", {}).get(bid, [])
        for rec in records:
            if str(rec.get("id") or "") == aid:
                return copy.deepcopy(rec)
        return None

    def attachment_counts(self, project_id: Any, bead_ids: Any = None) -> dict[str, int]:
        """Attachment counts per bead.

        With ``bead_ids`` the map covers exactly those beads (zeros included, so a card
        grid can render every row). Without it, only beads that have at least one
        attachment appear — the bead universe is not known here.
        """
        pid = validate_project_id(project_id)
        with self._lock:
            by_bead = self._read_manifest_locked(pid).get("by_bead", {})
        if bead_ids is None:
            return {
                str(bid): len(recs)
                for bid, recs in sorted(by_bead.items())
                if recs
            }
        if isinstance(bead_ids, (str, bytes)):
            bead_ids = [bead_ids]
        if not isinstance(bead_ids, Iterable):
            raise ValueError("bead_ids must be an iterable of bead ids")
        out: dict[str, int] = {}
        for raw_bid in bead_ids:
            bid = validate_bead_id(raw_bid)
            if bid in out:
                continue
            out[bid] = len(by_bead.get(bid, []))
        return out

    # -- writes -------------------------------------------------------------------------------

    def add_attachment(
        self,
        project_id: Any,
        bead_id: Any,
        *,
        title: Any,
        kind: Any = DEFAULT_KIND,
        stage: Any = DEFAULT_STAGE,
        summary: Any = "",
        mime_type: Any = None,
        content: Any = None,
        content_bytes: Any = None,
        file_path: Any = None,
        allowed_roots: Any = None,
        author: Any = None,
        source: Any = None,
        dedupe: bool = False,
        snapshot_from_file: bool = False,
        created_at: Any = None,
        base_dir: Any = None,
    ) -> tuple[dict[str, Any], bool]:
        """Attach a payload to a bead; returns ``(record, created)``.

        Inline ``content`` (str) / ``content_bytes`` (bytes) always produce a durable
        ``snapshot``. A ``file_path`` alone produces a ``pointer`` that re-validates its
        fence on every read; with ``snapshot_from_file=True`` the validated file is
        copied into the sidecar directory instead, so it survives worktree removal.

        ``created`` is ``False`` (and the existing record is returned) only when
        ``dedupe=True`` and this bead already holds a payload with the same sha256.
        """
        pid = validate_project_id(project_id)
        bid = validate_bead_id(bead_id)
        clean_title = validate_title(title)
        clean_kind = validate_kind(kind)
        clean_stage = validate_stage(stage)
        clean_summary = validate_summary(summary)
        clean_mime = validate_mime_type(mime_type)
        clean_author = validate_author(author)
        clean_source = validate_source(source)
        if not isinstance(dedupe, bool):
            raise ValueError("dedupe must be a boolean")
        if not isinstance(snapshot_from_file, bool):
            raise ValueError("snapshot_from_file must be a boolean")
        stamp = require_iso_utc(created_at, "created_at") if created_at is not None else _utc_now_iso()

        inline = content is not None or content_bytes is not None
        use_file = file_path is not None and not isinstance(file_path, bool) and str(file_path).strip() != ""
        if inline and use_file:
            raise ValueError("provide inline content or a file_path, not both")
        if not inline and not use_file:
            raise ValueError("one of content, content_bytes or file_path is required")

        with self._lock:
            manifest = self._read_manifest_locked(pid)
            bucket = manifest.setdefault("by_bead", {}).setdefault(bid, [])

            if inline:
                data = _coerce_payload(content, content_bytes)
                _enforce_snapshot_size(data)
                mime = clean_mime or sniff_mime_type(data)
                mime = validate_mime_type(mime) or "application/octet-stream"
                if mime == "text/html" and _is_generic_html_title(clean_title):
                    extracted = extract_html_title(data[:65536].decode("utf-8", errors="ignore"))
                    if extracted:
                        clean_title = validate_title(extracted)
                sha = _sha256_hex(data)
                if dedupe:
                    existing = self._find_dedupe_locked(bucket, sha)
                    if existing is not None:
                        return copy.deepcopy(existing), False
                att_id = self._unique_att_id_locked(bucket)
                ext = _safe_extension(mime_type=mime)
                relpath = f"{att_id}{ext}"
                target = self._blob_path(pid, bid, att_id, relpath)
                _atomic_write_bytes(target, data, label="attachment snapshot")
                record = {
                    "id": att_id,
                    "bead_id": bid,
                    "project_id": pid,
                    "kind": clean_kind,
                    "stage": clean_stage,
                    "title": clean_title,
                    "summary": clean_summary,
                    "mime_type": mime,
                    "storage_mode": "snapshot",
                    "file_path": None,
                    "snapshot_relpath": relpath,
                    "sha256": sha,
                    "size_bytes": len(data),
                    "author": clean_author,
                    "source": clean_source,
                    "created_at": stamp,
                }
                try:
                    bucket.append(record)
                    self._write_manifest_locked(pid, manifest)
                except BaseException:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                return copy.deepcopy(record), True

            # pointer (or snapshot_from_file) branch
            resolved = validate_fenced_path(file_path, allowed_roots, base_dir=base_dir)
            sha = _sha256_file(resolved)
            size = _file_size(resolved)
            if dedupe:
                existing = self._find_dedupe_locked(bucket, sha)
                if existing is not None:
                    return copy.deepcopy(existing), False
            if not snapshot_from_file:
                eff_mime = clean_mime or _mime_for_path(resolved)
                eff_title = clean_title
                if eff_mime == "text/html" and _is_generic_html_title(eff_title):
                    try:
                        with resolved.open("rb") as fh:
                            head_text = fh.read(65536).decode("utf-8", errors="ignore")
                    except OSError:
                        head_text = ""
                    extracted = extract_html_title(head_text)
                    if extracted:
                        eff_title = validate_title(extracted)
                att_id = self._unique_att_id_locked(bucket)
                record = {
                    "id": att_id,
                    "bead_id": bid,
                    "project_id": pid,
                    "kind": clean_kind,
                    "stage": clean_stage,
                    "title": eff_title,
                    "summary": clean_summary,
                    "mime_type": eff_mime,
                    "storage_mode": "pointer",
                    "file_path": str(file_path).strip(),
                    "snapshot_relpath": None,
                    "sha256": sha,
                    "size_bytes": size,
                    "author": clean_author,
                    "source": clean_source,
                    "created_at": stamp,
                }
                bucket.append(record)
                self._write_manifest_locked(pid, manifest)
                return copy.deepcopy(record), True

            if size > MAX_SNAPSHOT_BYTES:
                raise ValueError(
                    f"snapshot payload is {size} bytes; the cap is {MAX_SNAPSHOT_BYTES} bytes"
                )
            data = resolved.read_bytes()
            mime = clean_mime or _mime_for_path(resolved) or sniff_mime_type(data)
            mime = validate_mime_type(mime) or "application/octet-stream"
            att_id = self._unique_att_id_locked(bucket)
            ext = _safe_extension(mime_type=mime, file_path=str(resolved))
            relpath = f"{att_id}{ext}"
            target = self._blob_path(pid, bid, att_id, relpath)
            _atomic_write_bytes(target, data, label="attachment snapshot")
            record = {
                "id": att_id,
                "bead_id": bid,
                "project_id": pid,
                "kind": clean_kind,
                "stage": clean_stage,
                "title": clean_title,
                "summary": clean_summary,
                "mime_type": mime,
                "storage_mode": "snapshot",
                "file_path": None,
                "snapshot_relpath": relpath,
                "sha256": sha,
                "size_bytes": len(data),
                "author": clean_author,
                "source": clean_source,
                "created_at": stamp,
            }
            try:
                bucket.append(record)
                self._write_manifest_locked(pid, manifest)
            except BaseException:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return copy.deepcopy(record), True

    def delete_attachment(self, project_id: Any, bead_id: Any, att_id: Any) -> bool:
        """Drop a manifest entry and unlink its snapshot blob. Returns ``True`` when removed.

        A ``pointer`` attachment only loses its manifest entry: the workspace file is
        never touched.
        """
        pid = validate_project_id(project_id)
        bid = validate_bead_id(bead_id)
        aid = validate_att_id(att_id)
        with self._lock:
            manifest = self._read_manifest_locked(pid)
            bucket = manifest.get("by_bead", {}).get(bid, [])
            target: dict[str, Any] | None = None
            for rec in bucket:
                if str(rec.get("id") or "") == aid:
                    target = rec
                    break
            if target is None:
                return False
            if str(target.get("storage_mode") or "") == "snapshot":
                blob = self._blob_path(pid, bid, aid, target.get("snapshot_relpath"))
                try:
                    if blob.is_file() and not blob.is_symlink():
                        blob.unlink()
                except OSError:
                    pass
            remaining = [rec for rec in bucket if str(rec.get("id") or "") != aid]
            if remaining:
                manifest["by_bead"][bid] = remaining
            else:
                manifest.get("by_bead", {}).pop(bid, None)
            self._write_manifest_locked(pid, manifest)
            return True

    # -- reads of payload --------------------------------------------------------------------

    def read_attachment_content(
        self,
        project_id: Any,
        bead_id: Any,
        att_id: Any,
        *,
        allowed_roots: Any = None,
    ) -> tuple[bytes, str, dict[str, Any]]:
        """Read an attachment payload; returns ``(data, mime_type, record)``.

        Both modes re-validate on every read. ``PermissionError`` on a fence or symlink
        violation, ``FileNotFoundError`` when the manifest entry or the payload is gone.
        """
        pid = validate_project_id(project_id)
        bid = validate_bead_id(bead_id)
        aid = validate_att_id(att_id)
        record = self.get_attachment(pid, bid, aid)
        if record is None:
            raise FileNotFoundError(f"no attachment {aid} on bead {bid}")
        mode = str(record.get("storage_mode") or "")
        if mode == "snapshot":
            blob = self._blob_path(pid, bid, aid, record.get("snapshot_relpath"))
            if _is_symlink(blob):
                raise PermissionError(f"refusing to read snapshot through symlink: {blob}")
            if not blob.is_file():
                raise FileNotFoundError(f"snapshot blob is missing: {blob}")
            data = blob.read_bytes()
            expected = str(record.get("sha256") or "")
            if SHA256_RE.fullmatch(expected) and _sha256_hex(data) != expected:
                raise BeadAttachmentsError(
                    f"snapshot {aid} does not match its recorded sha256 (corrupt or tampered blob)"
                )
            mime = str(record.get("mime_type") or "") or sniff_mime_type(data)
            return data, mime, record
        if mode == "pointer":
            resolved = validate_fenced_path(
                record.get("file_path"),
                allowed_roots,
                label="attachment file_path",
                missing_ok=True,
            )
            if _is_symlink(resolved):
                raise PermissionError(f"refusing to read pointer target through symlink: {resolved}")
            if not resolved.is_file():
                raise FileNotFoundError(f"pointer target is missing: {resolved}")
            data = resolved.read_bytes()
            mime = str(record.get("mime_type") or "") or _mime_for_path(resolved) or sniff_mime_type(data)
            return data, mime, record
        raise BeadAttachmentsError(f"attachment {aid} has an unknown storage_mode: {mode!r}")

    # -- internals ----------------------------------------------------------------------------

    @staticmethod
    def _find_dedupe_locked(bucket: list[dict[str, Any]], sha: str) -> dict[str, Any] | None:
        for rec in bucket:
            if str(rec.get("sha256") or "") == sha:
                return rec
        return None

    @staticmethod
    def _unique_att_id_locked(bucket: list[dict[str, Any]]) -> str:
        """A fresh id that does not collide with one already on this bead."""
        taken = {str(rec.get("id") or "") for rec in bucket}
        for _ in range(32):
            candidate = new_att_id()
            if candidate not in taken:
                return candidate
        raise BeadAttachmentsError("could not allocate a unique attachment id")


def _mime_for_path(path: pathlib.Path) -> str | None:
    """Media type implied by a file suffix, when it is in the fixed table."""
    try:
        suffix = path.suffix.lower()
    except (AttributeError, ValueError):
        return None
    for mime, ext in MIME_EXTENSIONS.items():
        if ext == suffix:
            return mime
    return None


def default_projects_dir() -> pathlib.Path:
    """Resolve the per-project sidecar root.

    Precedence mirrors :func:`beads_store.project_links_path`: ``WOLFEPACK_PROJECTS_DIR``
    env override > ``projects._resolve_projects_dir()`` (which honours the test sandbox)
    > ``~/.wolfepack/projects``.
    """
    env_dir = os.environ.get("WOLFEPACK_PROJECTS_DIR", "").strip()
    if env_dir:
        return pathlib.Path(env_dir).expanduser()
    try:
        import projects as _projects  # lazy: sibling module, optional at import time

        return pathlib.Path(_projects._resolve_projects_dir()).expanduser()
    except Exception:
        return pathlib.Path(DEFAULT_PROJECTS_DIR)


def get_store(projects_dir: Any = None) -> BeadAttachmentsStore:
    """Build a store bound to ``projects_dir`` (or the resolved default)."""
    return BeadAttachmentsStore(projects_dir=projects_dir)


# --- module convenience helpers ---------------------------------------------------------------


def list_attachments(
    project_id: Any,
    bead_id: Any,
    *,
    projects_dir: Any = None,
    kind: Any = None,
    stage: Any = None,
) -> list[dict[str, Any]]:
    """See :meth:`BeadAttachmentsStore.list_attachments`."""
    return BeadAttachmentsStore(projects_dir=projects_dir).list_attachments(
        project_id, bead_id, kind=kind, stage=stage
    )


def attachment_counts(project_id: Any, bead_ids: Any = None, *, projects_dir: Any = None) -> dict[str, int]:
    """See :meth:`BeadAttachmentsStore.attachment_counts`."""
    return BeadAttachmentsStore(projects_dir=projects_dir).attachment_counts(project_id, bead_ids)


def get_attachment(
    project_id: Any, bead_id: Any, att_id: Any, *, projects_dir: Any = None
) -> dict[str, Any] | None:
    """See :meth:`BeadAttachmentsStore.get_attachment`."""
    return BeadAttachmentsStore(projects_dir=projects_dir).get_attachment(project_id, bead_id, att_id)


def add_attachment(
    project_id: Any,
    bead_id: Any,
    *,
    projects_dir: Any = None,
    title: Any,
    kind: Any = DEFAULT_KIND,
    stage: Any = DEFAULT_STAGE,
    summary: Any = "",
    mime_type: Any = None,
    content: Any = None,
    content_bytes: Any = None,
    file_path: Any = None,
    allowed_roots: Any = None,
    author: Any = None,
    source: Any = None,
    dedupe: bool = False,
    snapshot_from_file: bool = False,
    created_at: Any = None,
    base_dir: Any = None,
) -> tuple[dict[str, Any], bool]:
    """See :meth:`BeadAttachmentsStore.add_attachment`."""
    return BeadAttachmentsStore(projects_dir=projects_dir).add_attachment(
        project_id,
        bead_id,
        title=title,
        kind=kind,
        stage=stage,
        summary=summary,
        mime_type=mime_type,
        content=content,
        content_bytes=content_bytes,
        file_path=file_path,
        allowed_roots=allowed_roots,
        author=author,
        source=source,
        dedupe=dedupe,
        snapshot_from_file=snapshot_from_file,
        created_at=created_at,
        base_dir=base_dir,
    )


def read_attachment_content(
    project_id: Any,
    bead_id: Any,
    att_id: Any,
    *,
    projects_dir: Any = None,
    allowed_roots: Any = None,
) -> tuple[bytes, str, dict[str, Any]]:
    """See :meth:`BeadAttachmentsStore.read_attachment_content`."""
    return BeadAttachmentsStore(projects_dir=projects_dir).read_attachment_content(
        project_id, bead_id, att_id, allowed_roots=allowed_roots
    )


def delete_attachment(project_id: Any, bead_id: Any, att_id: Any, *, projects_dir: Any = None) -> bool:
    """See :meth:`BeadAttachmentsStore.delete_attachment`."""
    return BeadAttachmentsStore(projects_dir=projects_dir).delete_attachment(project_id, bead_id, att_id)


# --- curated deliverable auto-capture (wp-ew5.3, broadened wp-ew5.5) -------------------------------

#: The fence info tags that mark an explicitly curated HTML deliverable. A block is
#: captured when its opening fence reads ```` ```html ```` plus one of these tags
#: (case-insensitive), or when a plain ```` ```html ```` block carries an explicit
#: ``<!-- bead-attach: <tag> -->`` directive. Plain unlabeled ```` ```html ```` blocks,
#: ``html status`` cards, Pulse/checkpoint/wind-down/heartbeat status cards, and blocks
#: carrying ``<!-- inbox:exclude -->`` / ``<!-- bead-attach:exclude -->`` are never
#: captured. Tag -> attachment kind.
CURATED_DELIVERABLE_TAGS: dict[str, str] = {
    "mockup": "mockup",
    "design": "design",
    "spec": "design",
    "audit": "report",
    "report": "report",
    "update": "report",
    "summary": "report",
}

_CURATED_OPEN_RE = re.compile(
    r"^[ \t]*```[ \t]*html(?:[ \t]+([A-Za-z][A-Za-z0-9_-]*))?[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
_CURATED_CLOSE_RE = re.compile(r"^[ \t]*```[ \t]*\r?$", re.MULTILINE)
_BEAD_ATTACH_EXCLUDE_RE = re.compile(
    r"<!--\s*(?:inbox|bead-attach)\s*:\s*exclude\s*-->",
    re.IGNORECASE,
)
_BEAD_ATTACH_TAG_RE = re.compile(
    r"<!--\s*bead-attach\s*:\s*([A-Za-z][A-Za-z0-9_-]*)\s*-->",
    re.IGNORECASE,
)
_EXCLUDED_STATUS_RE = re.compile(
    r"(?:\bpulse\s+sprint\s+checkpoint\b|\bpulse\s+checkpoint\b|\bpulse\s+status\b"
    r"|\bwind[- ]?down\b|\bheartbeat\b|\broutine\s+status\b)",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
_HTML_NOISE_RE = re.compile(
    r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<!--.*?-->",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_HEADING_TAG_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<h3\b[^>]*>(.*?)</h3>", re.IGNORECASE | re.DOTALL),
)
_GENERIC_HTML_TITLE_RE = re.compile(
    r"^(?:html|attached)\s+(?:mockup|design|report|spec|audit|update|summary|deliverable|card|doc|document)"
    r"(?:\s+deliverable)?(?:\s+#\d+)?$",
    re.IGNORECASE,
)


def _clean_html_text_fragment(fragment: str) -> str | None:
    """Strip tags, unescape entities, collapse whitespace and cap at ``MAX_TITLE_LEN``."""
    text = _HTML_TAG_RE.sub(" ", fragment)
    text = _html.unescape(text)
    text = text.replace("\x00", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if len(text) > MAX_TITLE_LEN:
        text = text[:MAX_TITLE_LEN].rstrip()
    return text or None


def extract_html_title(html_text: Any) -> str | None:
    """Extract the real human-facing title from an HTML document or snippet.

    Order: ``<title>``, then first non-empty ``<h1>``, ``<h2>``, ``<h3>``.
    Inner tags are stripped, HTML entities are unescaped, whitespace is collapsed,
    and the result is truncated to ``MAX_TITLE_LEN``. Returns ``None`` when no
    non-empty title or heading is present.
    """
    if not isinstance(html_text, str) or not html_text.strip():
        return None
    cleaned = _HTML_NOISE_RE.sub(" ", html_text)
    for match in _HTML_TITLE_TAG_RE.finditer(cleaned):
        cand = _clean_html_text_fragment(match.group(1))
        if cand:
            return cand
    for heading_re in _HTML_HEADING_TAG_RES:
        for match in heading_re.finditer(cleaned):
            cand = _clean_html_text_fragment(match.group(1))
            if cand:
                return cand
    return None


def _is_generic_html_title(title: str) -> bool:
    return bool(title and _GENERIC_HTML_TITLE_RE.fullmatch(title.strip()))


def _is_excluded_status_block(block: str, extracted_title: str | None) -> bool:
    """True when an HTML block is explicitly excluded or looks like a routine status card."""
    if _BEAD_ATTACH_EXCLUDE_RE.search(block):
        return True
    if extracted_title and _EXCLUDED_STATUS_RE.search(extracted_title):
        return True
    for cm in _HTML_COMMENT_RE.finditer(block):
        if _EXCLUDED_STATUS_RE.search(cm.group(1)):
            return True
    return False


def _normalize_deliverable_block(block: str) -> str:
    """CRLF/CR -> LF and strip surrounding whitespace so sha256 dedupe is platform-stable."""
    return block.replace("\r\n", "\n").replace("\r", "\n").strip()


def capture_curated_deliverables_from_text(
    project_id: Any,
    bead_id: Any,
    text: Any,
    *,
    author: Any = "",
    thread_id: Any = "",
    stage: Any = "design",
    store_dir: Any = None,
) -> list[dict[str, Any]]:
    """Capture explicitly tagged HTML deliverables from ``text`` onto one bead.

    Captures fenced blocks whose opening fence is ```` ```html ```` plus a curated tag
    (case-insensitive): ``mockup`` -> ``mockup``, ``design``/``spec`` -> ``design``,
    ``audit``/``report``/``update``/``summary`` -> ``report``. A plain ```` ```html ````
    block is captured only if it contains ``<!-- bead-attach: <tag> -->``.

    Strict exclusions: plain unlabeled ```` ```html ```` blocks, ``html status`` cards,
    Pulse/checkpoint/wind-down/heartbeat status cards, and blocks carrying
    ``<!-- inbox:exclude -->`` or ``<!-- bead-attach:exclude -->`` are never captured.

    Each captured block is stored as an inline ``text/html`` snapshot with
    ``source.origin="auto_capture"`` and the real title extracted via
    :func:`extract_html_title` (falling back to ``HTML <tag> deliverable`` when no
    title or heading is present). Blocks are normalized (CRLF -> LF, stripped) and
    deduplicated by sha256 against the bead's existing attachments.
    """
    pid = validate_project_id(project_id)
    bid = validate_bead_id(bead_id)
    raw = text if isinstance(text, str) else ""
    if not raw.strip():
        return []
    clean_stage = validate_stage(stage, default="design")
    handle = _clean_optional_token(author, "author", max_len=MAX_ID_LEN) or ""
    tid = _clean_optional_token(thread_id, "thread_id")
    author_rec = {"kind": "agent", "handle": handle, "thread_id": tid}
    source_rec = {"origin": "auto_capture", "thread_id": tid}
    store = BeadAttachmentsStore(projects_dir=store_dir)
    created: list[dict[str, Any]] = []
    per_tag: dict[str, int] = {}
    used_titles: dict[str, int] = {}
    scan_pos = 0
    while True:
        open_match = _CURATED_OPEN_RE.search(raw, scan_pos)
        if open_match is None:
            break
        close = _CURATED_CLOSE_RE.search(raw, open_match.end())
        if close is None:
            break  # unterminated fence: never capture a runaway block
        scan_pos = close.end()
        raw_tag = (open_match.group(1) or "").strip().lower()
        normalized = _normalize_deliverable_block(raw[open_match.end():close.start()])
        if not normalized:
            continue
        if raw_tag:
            if raw_tag not in CURATED_DELIVERABLE_TAGS:
                continue
            tag = raw_tag
        else:
            marker = _BEAD_ATTACH_TAG_RE.search(normalized)
            if not marker:
                continue
            marker_tag = marker.group(1).strip().lower()
            if marker_tag not in CURATED_DELIVERABLE_TAGS:
                continue
            tag = marker_tag
        extracted_title = extract_html_title(normalized)
        if _is_excluded_status_block(normalized, extracted_title):
            continue
        if extracted_title:
            base_title = extracted_title
            count = used_titles.get(base_title, 0) + 1
            used_titles[base_title] = count
            title = base_title if count == 1 else f"{base_title[: MAX_TITLE_LEN - len(f' #{count}')].rstrip()} #{count}"
        else:
            per_tag[tag] = per_tag.get(tag, 0) + 1
            base_title = f"HTML {tag} deliverable"
            title = base_title if per_tag[tag] == 1 else f"{base_title} #{per_tag[tag]}"
        record, was_created = store.add_attachment(
            pid,
            bid,
            title=title[:MAX_TITLE_LEN],
            kind=CURATED_DELIVERABLE_TAGS[tag],
            stage=clean_stage,
            summary=f"Curated deliverable auto-captured from a tagged ```html {tag}``` block.",
            mime_type="text/html",
            content=normalized,
            author=author_rec,
            source=source_rec,
            dedupe=True,
        )
        if was_created:
            created.append(record)
    return created


# --- progression story ---------------------------------------------------------------------------

STAGE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("closed", ("merge", "merged", "merges", "shipped", "released", "closed", "landed")),
    ("review", ("review", "reviewed", "must-fix", "mustfix", "feedback", "critique", "nit", "approve", "approved")),
    ("verification", ("verify", "verified", "verification", "ci", "checks", "test", "tested", "qa", "smoke", "deploy", "deployed", "green")),
    ("design", ("design", "mockup", "wireframe", "ux", "layout", "schema", "prototype", "typography")),
    ("scoping", ("scope", "scoping", "triage", "filed", "question", "estimate", "plan", "planned", "spec")),
    ("build", ("build", "built", "implement", "implemented", "commit", "code", "refactor", "fix", "fixed", "patch", "write", "wrote")),
)
_STAGE_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = tuple(
    (stage, tuple(re.compile(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])") for kw in keywords))
    for stage, keywords in STAGE_KEYWORDS
)
DEFAULT_NOTE_STAGE = "build"

_EVENT_ORDER: dict[str, int] = {
    "created": 0,
    "status": 1,
    "note": 2,
    "pr": 3,
    "ci": 4,
    "attachment": 5,
    "closed": 6,
}
_EVENT_TYPES: frozenset[str] = frozenset(_EVENT_ORDER)

_NOTE_TEXT_KEYS: tuple[str, ...] = ("text", "body", "content", "note", "message", "summary")
_NOTE_TS_KEYS: tuple[str, ...] = ("created_at", "ts", "timestamp", "time", "at", "date", "updated_at")
_AUTHOR_KEYS: tuple[str, ...] = ("author", "author_obj", "by", "user", "actor")
_TITLE_MAX = 100
_SUMMARY_MAX = 600


def _first_key(raw: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def infer_note_stage(text: Any) -> str:
    """Guess a progression stage from note keywords; ``build`` when nothing matches.

    First matching stage in :data:`STAGE_KEYWORDS` order wins, so a closing note beats a
    build note that mentions the same words. This is a heuristic for untagged notes only:
    an explicit ``stage`` on the note always wins.
    """
    if not isinstance(text, str) or not text.strip():
        return DEFAULT_NOTE_STAGE
    lowered = text.lower()
    for stage, patterns in _STAGE_PATTERNS:
        for pattern in patterns:
            if pattern.search(lowered):
                return stage
    return DEFAULT_NOTE_STAGE


def _normalize_story_author(raw: Any, *, fallback_kind: str = "agent") -> dict[str, str]:
    """Story-item author: exactly ``{display_name, handle, kind}``."""
    if isinstance(raw, str):
        handle = _truncate(raw.strip(), MAX_ID_LEN)
        return {"display_name": handle or fallback_kind.title(), "handle": handle, "kind": fallback_kind}
    src = raw if isinstance(raw, dict) else {}
    kind = src.get("kind") or src.get("tier") or src.get("role")
    kind = str(kind).strip().lower() if isinstance(kind, str) and kind.strip() else fallback_kind
    if kind not in VALID_AUTHOR_KINDS:
        kind = fallback_kind
    handle = src.get("handle") or src.get("id") or src.get("name") or src.get("title")
    handle = str(handle).strip() if handle is not None else ""
    display = src.get("display_name") or src.get("label") or handle
    display = str(display).strip() if display is not None else ""
    if not display:
        display = handle or kind.title()
    return {"display_name": _truncate(display, MAX_TITLE_LEN), "handle": _truncate(handle, MAX_ID_LEN), "kind": kind}


def _iter_note_entries(bead: dict[str, Any], comments: Any) -> list[Any]:
    """Collect raw note entries from the ``comments`` argument and the bead itself."""
    entries: list[Any] = []
    for candidate in (comments, bead.get("comments")):
        if candidate is None:
            continue
        if isinstance(candidate, (list, tuple)):
            entries.extend(candidate)
        elif isinstance(candidate, str) and candidate.strip():
            entries.append(candidate)
    notes = bead.get("notes")
    if isinstance(notes, (list, tuple)):
        entries.extend(notes)
    elif isinstance(notes, str) and notes.strip():
        entries.append(notes)
    return entries


def _note_text(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if not isinstance(entry, dict):
        return ""
    raw = _first_key(entry, _NOTE_TEXT_KEYS)
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (list, tuple)):
        return "\n".join(str(part).strip() for part in raw if str(part).strip())
    return str(raw).strip()


def _make_item(
    *,
    event_type: str,
    ts: str,
    stage: str,
    title: str,
    summary: str,
    author: dict[str, str],
    seq: int,
    ref: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": f"{event_type}-{seq:03d}",
        "ts": ts,
        "stage": stage,
        "event_type": event_type,
        "title": _truncate(str(title or ""), MAX_TITLE_LEN),
        "summary": _truncate(str(summary or ""), MAX_SUMMARY_LEN),
        "author": dict(author),
        "ref": ref,
    }
    if extra:
        item.update(extra)
    return item


def _pr_fields(pr_pill: Any, link_record: Any) -> dict[str, Any]:
    """Pull ``{number, url, state, ci_status, merged_at, opened_at}`` from a pill or link."""
    pill = pr_pill if isinstance(pr_pill, dict) else {}
    if not pill and isinstance(link_record, dict):
        url = str(link_record.get("pr_url") or "").strip()
        number = link_record.get("pr_number")
        if url or number:
            pill = {
                "url": url,
                "pr_number": number,
                "pr_state": str(link_record.get("pr_state") or "").strip(),
                "ci_status": str(link_record.get("ci_status") or "").strip(),
            }
    number = pill.get("pr_number") or pill.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        number = None
    url = str(pill.get("url") or pill.get("pr_url") or "").strip() or None
    state = str(pill.get("pr_state") or pill.get("state") or "").strip().lower()
    ci = str(pill.get("ci_status") or pill.get("ci") or "").strip().lower()
    if ci not in ("pass", "fail", "pending", "unknown"):
        ci = ""
    merged_at = _first_key(pill, ("merged_at", "mergedAt"))
    opened_at = _first_key(pill, ("opened_at", "created_at", "openedAt"))
    return {
        "number": number,
        "url": url,
        "state": state,
        "ci_status": ci,
        "merged_at": merged_at,
        "opened_at": opened_at,
    }


def build_progression_story(
    bead: dict[str, Any],
    *,
    attachments: list[dict[str, Any]] | None = None,
    link_record: dict[str, Any] | None = None,
    pr_pill: dict[str, Any] | None = None,
    comments: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge a bead's history into one chronological ``story_item.v1`` list.

    Pure: every input is read, never mutated, and the result holds only freshly built
    dicts and immutable scalars. Events are synthesized from, in source order:

    1. ``bead["created_at"]`` -> ``created`` / ``scoping``.
    2. ``bead["started_at"]`` -> ``status`` / ``build``; a bead still ``in_progress`` or
       ``blocked`` with no ``started_at`` is placed by its ``updated_at`` instead.
    3. notes from the ``comments`` argument, ``bead["comments"]`` and ``bead["notes"]``
       -> ``note``; the stage comes from an explicit ``stage`` field, else
       :func:`infer_note_stage`.
    4. ``pr_pill`` (or a PR recorded on ``link_record``) -> ``pr`` / ``review`` for the
       open, ``pr`` / ``verification`` for the merge, and ``ci`` / ``verification`` for
       the check state.
    5. every entry in ``attachments`` -> ``attachment``, preserving its stage, author,
       title, summary and ``created_at``.
    6. ``bead["closed_at"]`` -> ``closed`` / ``closed``, carrying ``close_reason``.

    An event whose timestamp cannot be parsed is dropped rather than placed by guess:
    the list must stay strictly chronological. Ties break on
    ``(ts, event_type precedence, source order)``, so the result is deterministic for
    identical inputs. ``link_record`` also supplies the ``ref`` thread id for the
    bead-level events.
    """
    if not isinstance(bead, dict):
        raise ValueError("bead must be a dict")
    bead = bead if isinstance(bead, dict) else {}

    items: list[dict[str, Any]] = []
    seq_by_event: dict[str, int] = {name: 0 for name in _EVENT_TYPES}
    fallback_thread = _first_thread_id(link_record)
    fallback_author = _normalize_story_author(_first_key(bead, _AUTHOR_KEYS))

    def add(**kwargs: Any) -> None:
        event_type = str(kwargs.pop("event_type"))
        seq = seq_by_event.get(event_type, 0)
        seq_by_event[event_type] = seq + 1
        kwargs.setdefault("author", fallback_author)
        kwargs.setdefault("ref", fallback_thread)
        if "stage" not in kwargs or not kwargs["stage"]:
            kwargs["stage"] = DEFAULT_NOTE_STAGE
        items.append(_make_item(event_type=event_type, seq=seq, **kwargs))

    # 1. created -----------------------------------------------------------------------
    created_ts = to_iso_utc(bead.get("created_at"))
    if created_ts:
        add(
            event_type="created",
            ts=created_ts,
            stage="scoping",
            title="Bead filed",
            summary=bead.get("title") or bead.get("id") or "",
        )

    # 2. started / status ----------------------------------------------------------------
    # A bead that was started keeps its "Work started" event even after it moves on to
    # closed; the current status only picks the wording. With no started_at, an
    # in_progress / blocked bead is placed by its last update instead.
    status = str(bead.get("status") or "").strip().lower()
    started_ts = to_iso_utc(_first_key(bead, ("started_at", "startedAt")))
    if started_ts:
        add(
            event_type="status",
            ts=started_ts,
            stage="build",
            title="Work started",
            summary=f"Status moved to {status}." if status else "Work started.",
        )
    elif status in ("in_progress", "blocked"):
        updated_ts = to_iso_utc(bead.get("updated_at"))
        if updated_ts:
            add(
                event_type="status",
                ts=updated_ts,
                stage="build",
                title="Work started" if status == "in_progress" else "Blocked",
                summary=f"Status moved to {status}.",
            )

    # 3. notes --------------------------------------------------------------------------
    for entry in _iter_note_entries(bead, comments):
        text = _note_text(entry)
        if not text:
            continue
        raw = entry if isinstance(entry, dict) else {}
        ts = to_iso_utc(_first_key(raw, _NOTE_TS_KEYS)) or created_ts
        if not ts:
            continue
        explicit = raw.get("stage") if isinstance(raw.get("stage"), str) else None
        try:
            stage = validate_stage(explicit, default="") if explicit else ""
        except ValueError:
            stage = ""
        if not stage:
            stage = infer_note_stage(text)
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        add(
            event_type="note",
            ts=ts,
            stage=stage,
            title=first_line or "Note",
            summary=text,
            author=_normalize_story_author(_first_key(raw, _AUTHOR_KEYS)),
        )

    # 4. PR & CI ---------------------------------------------------------------------------
    pr = _pr_fields(pr_pill, link_record)
    if pr["number"] or pr["url"]:
        label = f"Pull request #{pr['number']}" if pr["number"] else "Pull request"
        opened_ts = to_iso_utc(pr["opened_at"]) or to_iso_utc(_first_key(bead, ("updated_at", "created_at")))
        if opened_ts:
            add(
                event_type="pr",
                ts=opened_ts,
                stage="review",
                title=f"{label} opened",
                summary=f"{pr['url']}" if pr["url"] else label,
                ref=pr["url"] or fallback_thread,
            )
        merged = pr["state"] in ("merged", "closed") and bool(to_iso_utc(pr["merged_at"]))
        if merged:
            merged_ts = to_iso_utc(pr["merged_at"]) or opened_ts
            if merged_ts:
                add(
                    event_type="pr",
                    ts=merged_ts,
                    stage="verification",
                    title=f"{label} merged",
                    summary="The change landed on the main branch.",
                    ref=pr["url"] or fallback_thread,
                )
        if pr["ci_status"]:
            ci_ts = to_iso_utc(_first_key(pr_pill if isinstance(pr_pill, dict) else {}, ("updated_at", "checked_at", "ts")))
            ci_ts = ci_ts or opened_ts
            if ci_ts:
                add(
                    event_type="ci",
                    ts=ci_ts,
                    stage="verification",
                    title=f"CI checks: {pr['ci_status']}",
                    summary=f"{label} CI reported {pr['ci_status']}.",
                    ref=pr["url"] or fallback_thread,
                )

    # 5. attachments ------------------------------------------------------------------------
    for entry in attachments or ():
        if not isinstance(entry, dict):
            continue
        ts = to_iso_utc(_first_key(entry, ("created_at", "ts", "timestamp")))
        if not ts:
            continue
        author_raw = entry.get("author")
        try:
            stage = validate_stage(entry.get("stage"), default=DEFAULT_NOTE_STAGE)
        except ValueError:
            stage = DEFAULT_NOTE_STAGE
        att_id = str(entry.get("id") or entry.get("attachment_id") or "").strip() or None
        add(
            event_type="attachment",
            ts=ts,
            stage=stage,
            title=entry.get("title") or "Attachment",
            summary=entry.get("summary") or "",
            author=_normalize_story_author(author_raw),
            ref=att_id,
            extra={
                "attachment_id": att_id,
                "kind": str(entry.get("kind") or "").strip() or None,
                "mime_type": str(entry.get("mime_type") or "").strip() or None,
            },
        )

    # 6. closed ------------------------------------------------------------------------------
    closed_ts = to_iso_utc(bead.get("closed_at"))
    if closed_ts:
        reason = str(bead.get("close_reason") or bead.get("closed_reason") or "").strip()
        add(
            event_type="closed",
            ts=closed_ts,
            stage="closed",
            title="Bead closed",
            summary=f"Closed: {reason}" if reason else "The bead is closed.",
        )

    items.sort(key=lambda item: (item["ts"], _EVENT_ORDER.get(str(item["event_type"]), 9), str(item["id"])))
    return items


def _first_thread_id(link_record: Any) -> str | None:
    """First thread id recorded on a bead link, used as the bead-event ``ref``."""
    if not isinstance(link_record, dict):
        return None
    for key in ("thread_ids", "threads", "linked_thread_ids"):
        raw = link_record.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                text = str(item or "").strip()
                if text:
                    return _truncate(text, MAX_ID_LEN)
    for key in ("active_beta_id", "thread_id", "lead_thread_id"):
        text = str(link_record.get(key) or "").strip()
        if text:
            return _truncate(text, MAX_ID_LEN)
    return None


__all__ = [
    "ATTACHMENTS_SCHEMA",
    "STORY_ITEM_SCHEMA",
    "MANIFEST_FILENAME",
    "ATTACHMENTS_DIR_NAME",
    "DEFAULT_PROJECTS_DIR",
    "VALID_KINDS",
    "VALID_STAGES",
    "STAGE_ORDER",
    "VALID_AUTHOR_KINDS",
    "VALID_SOURCE_ORIGINS",
    "VALID_STORAGE_MODES",
    "MAX_SNAPSHOT_BYTES",
    "MAX_TITLE_LEN",
    "MAX_SUMMARY_LEN",
    "MIME_EXTENSIONS",
    "SAFE_PATH_SUFFIXES",
    "PROTECTED_SECRET_BASENAMES",
    "PROTECTED_SECRET_SUFFIXES",
    "STAGE_KEYWORDS",
    "BeadAttachmentsError",
    "BeadAttachmentsStore",
    "default_projects_dir",
    "get_store",
    "new_att_id",
    "validate_project_id",
    "validate_bead_id",
    "validate_att_id",
    "validate_kind",
    "validate_stage",
    "validate_title",
    "validate_summary",
    "validate_mime_type",
    "validate_author",
    "validate_source",
    "validate_fenced_path",
    "is_protected_secret_name",
    "extension_for_mime",
    "sniff_mime_type",
    "parse_iso_utc",
    "to_iso_utc",
    "require_iso_utc",
    "infer_note_stage",
    "build_progression_story",
    "list_attachments",
    "attachment_counts",
    "get_attachment",
    "add_attachment",
    "read_attachment_content",
    "delete_attachment",
    "CURATED_DELIVERABLE_TAGS",
    "extract_html_title",
    "capture_curated_deliverables_from_text",
]