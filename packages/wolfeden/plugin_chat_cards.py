"""Declarative/sandboxed custom chat-card plugin discovery and HTTP handler.

Bead wp-3qi.10 (Plugin Wave 1A: ``contributes.chatCards`` / ``thread.card``).
Stdlib only; **zero plugin code execution** in the WolfeDen Python process.
This module scans ``plugins/*/plugin.json`` manifests from two roots:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.chatCards`` are exposed. Each card's ``entry`` ``.html`` file is
verified to exist as a regular file inside its plugin directory (no symlinks,
no traversal escapes, ``<= 256 KB``). Invalid, unreadable, or symlink-escaping
plugins and cards are skipped and reported in ``errors`` without affecting
valid plugins.

Cross-plugin fence collisions never silently overwrite:
- A user plugin with the same ``pluginId`` replaces its bundled counterpart.
- Colliding fences across different plugins record
  ``DUPLICATE_CHAT_CARD_FENCE`` in ``errors`` and keep the first winner.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_chat_cards as _plugin_chat_cards
    if _plugin_chat_cards.handle_get_plugin_chat_cards(self, path):
        return
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

import plugin_contracts as pc

__all__ = [
    "CHAT_CARDS_SCHEMA",
    "CHAT_CARDS_ROUTE_PATH",
    "CHAT_CARD_ENTRY_CSP",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_chat_cards",
    "load_chat_card_entry_html",
    "handle_get_plugin_chat_cards",
]

CHAT_CARDS_SCHEMA = "wolfeden-plugin-chat-cards.v1"
CHAT_CARDS_ROUTE_PATH = "/api/plugins/chat-cards"
CHAT_CARD_ENTRY_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "img-src data:; "
    "frame-ancestors 'self'"
)

#: Default max height when a manifest omits ``maxHeightPx``.
_DEFAULT_MAX_HEIGHT_PX = 480

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on a single chat card entry HTML file (256 KiB).
_MAX_ENTRY_BYTES = 256 * 1024

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Card id/fence format (mirrors plugin_contracts._WAVE1_ID_RE).
_CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")

#: Strict entry route matcher: /api/plugins/chat-cards/<pluginId>/<cardId>/entry
_ENTRY_ROUTE_RE = re.compile(r"^/api/plugins/chat-cards/([^/]+)/([^/]+)/entry$")

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)


def _repo_root() -> Path:
    """Repo root (``packages/wolfeden/../..``) for bundled-plugin discovery."""
    return Path(__file__).resolve().parents[2]


def default_bundled_plugins_dir() -> Path:
    """Bundled ``plugins/`` directory shipped with the repo."""
    return _repo_root() / "plugins"


def default_user_plugins_dir() -> Path:
    """Zone B user plugins root.

    Resolution order: explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
    ``WOLFEPACK_HOME/plugins``, then ``~/.wolfepack/plugins``.
    """
    env_override = str(os.environ.get("WOLFEPACK_USER_PLUGINS_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
    wolf_home = str(os.environ.get("WOLFEPACK_HOME") or "").strip()
    if wolf_home:
        return Path(wolf_home).expanduser() / "plugins"
    return Path.home() / ".wolfepack" / "plugins"


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _redact_paths(message: str) -> str:
    """Scrub raw host filesystem paths from error messages."""
    return _HOST_PATH_RE.sub("<path>", message)


def _error_entry(plugin_id: str, source: str, code: str, message: str) -> dict[str, str]:
    return {
        "pluginId": plugin_id,
        "source": source,
        "code": code,
        "message": _redact_paths(message),
    }


def _record_error(
    errors: list[dict[str, str]],
    plugin_id: str,
    source: str,
    code: str,
    message: str,
) -> None:
    """Append a sanitized error entry unless the response error cap is reached."""
    if len(errors) >= _MAX_ERRORS:
        return
    errors.append(_error_entry(plugin_id, source, code, message))


def _read_manifest_json(manifest_path: Path) -> Any:
    """Read plugin.json bytes; reject BOMs and non-object roots (house style)."""
    with manifest_path.open("rb") as fh:
        raw = fh.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise ValueError(f"plugin.json exceeds {_MAX_MANIFEST_BYTES} bytes")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("plugin.json must be UTF-8 without BOM")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")
    return data


def _resolve_card_entry(
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    entry_rel: Any,
) -> tuple[Path | None, str | None, str | None]:
    """Verify and resolve a chat card's relative ``.html`` entry file.

    Returns ``(resolved_path, error_code, error_message)``.
    """
    if not isinstance(entry_rel, str):
        return None, "INVALID_CHAT_CARD_ENTRY", "chatCard entry must be a string"
    norm = pc.normalize_repo_rel_path(entry_rel.strip())
    if norm is None or not norm.lower().endswith(".html"):
        return (
            None,
            "INVALID_CHAT_CARD_ENTRY",
            "chatCard entry must be a safe relative .html path",
        )

    parts = norm.split("/")
    current = plugin_dir
    for part in parts:
        if not part or part in (".", ".."):
            return None, "CHAT_CARD_ENTRY_ESCAPE", "chatCard entry escapes plugin directory"
        current = current / part
        try:
            if current.is_symlink():
                return (
                    None,
                    "CHAT_CARD_ENTRY_SYMLINK",
                    "chatCard entry path must not traverse or target symlinks",
                )
        except OSError:
            return None, "CHAT_CARD_ENTRY_MISSING", "chatCard entry file could not be accessed"

    try:
        resolved_entry = current.resolve(strict=True)
    except OSError:
        return None, "CHAT_CARD_ENTRY_MISSING", "chatCard entry file is missing"

    if resolved_entry == resolved_plugin_dir or not _is_under(resolved_entry, resolved_plugin_dir):
        return (
            None,
            "CHAT_CARD_ENTRY_ESCAPE",
            "chatCard entry resolves outside its plugin directory",
        )

    try:
        st = os.lstat(current)
    except OSError:
        return None, "CHAT_CARD_ENTRY_MISSING", "chatCard entry file could not be stated"

    if stat.S_ISLNK(st.st_mode):
        return (
            None,
            "CHAT_CARD_ENTRY_SYMLINK",
            "chatCard entry must not be a symlink",
        )
    if not stat.S_ISREG(st.st_mode):
        return (
            None,
            "CHAT_CARD_ENTRY_NOT_FILE",
            "chatCard entry must be a regular file",
        )
    if st.st_size > _MAX_ENTRY_BYTES:
        return (
            None,
            "CHAT_CARD_ENTRY_TOO_LARGE",
            f"chatCard entry exceeds {_MAX_ENTRY_BYTES} bytes",
        )
    return resolved_entry, None, None


def _normalize_plugin_cards(
    manifest: dict[str, Any],
    source: str,
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    errors: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path]]]:
    """Normalize a READY manifest's ``contributes.chatCards`` into card records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    entry_paths: dict[tuple[str, str], tuple[Path, Path]] = {}

    for card in manifest.get("contributes", {}).get("chatCards", []):
        if not isinstance(card, dict):
            continue
        card_id = str(card.get("id", ""))
        fence = str(card.get("fence", ""))
        if not _CARD_ID_RE.fullmatch(card_id) or not _CARD_ID_RE.fullmatch(fence):
            continue
        if fence in pc.RESERVED_CHAT_CARD_FENCES:
            continue

        resolved_entry, err_code, err_msg = _resolve_card_entry(
            plugin_dir, resolved_plugin_dir, card.get("entry")
        )
        if resolved_entry is None:
            _record_error(
                errors,
                plugin_id,
                source,
                err_code or "CHAT_CARD_ENTRY_INVALID",
                f"{card_id}: {err_msg or 'invalid entry file'}",
            )
            continue

        raw_title = card.get("title")
        title = raw_title if isinstance(raw_title, str) and raw_title.strip() else card_id
        raw_mh = card.get("maxHeightPx")
        if isinstance(raw_mh, bool) or not isinstance(raw_mh, int) or raw_mh < 60 or raw_mh > 2400:
            max_height_px = _DEFAULT_MAX_HEIGHT_PX
        else:
            max_height_px = raw_mh

        record: dict[str, Any] = {
            "id": card_id,
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "fence": fence,
            "slot": "thread.card",
            "mode": "sandboxed-iframe",
            "title": title,
            "maxHeightPx": max_height_px,
            "entryUrl": f"{CHAT_CARDS_ROUTE_PATH}/{plugin_id}/{card_id}/entry",
        }
        records.append(record)
        entry_paths[(plugin_id, card_id)] = (resolved_plugin_dir, resolved_entry)

    return records, entry_paths


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> dict[str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path]]]]:
    """Collect validated chat-card plugins from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    by_plugin: dict[str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path]]]] = {}
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return by_plugin

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            if not entry.is_dir():
                continue
            manifest_path = entry / "plugin.json"
            if not manifest_path.is_file():
                continue
            if entry.is_symlink():
                _record_error(
                    errors,
                    pid,
                    source,
                    "PLUGIN_SYMLINK_SKIPPED",
                    "plugin directories that are symlinks are not loaded",
                )
                continue
            resolved_dir = entry.resolve(strict=False)
            if not _is_under(resolved_dir, root_resolved):
                _record_error(
                    errors,
                    pid,
                    source,
                    "PLUGIN_DIR_ESCAPES_ROOT",
                    "resolved plugin directory escapes the plugins root; refusing",
                )
                continue
            if manifest_path.is_symlink():
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json must not be a symlink; refusing",
                )
                continue
            resolved_manifest = manifest_path.resolve(strict=False)
            if not _is_under(resolved_manifest, resolved_dir):
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json resolves outside its plugin directory; refusing",
                )
                continue
            if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_TOO_LARGE",
                    f"plugin.json exceeds {_MAX_MANIFEST_BYTES} bytes",
                )
                continue
            data = _read_manifest_json(manifest_path)

            stage = "validate"
            contributes = (
                data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            )
            if "chatCards" not in contributes:
                continue  # Not a chat-card plugin: nothing to expose, not an error.

            validation = pc.validate_manifest(data)
            if not validation["ok"]:
                first = validation["errors"][0]
                _record_error(
                    errors,
                    pid,
                    source,
                    str(first["code"]),
                    f"{first['field']}: {first['message']} "
                    f"({len(validation['errors'])} error(s))",
                )
                continue
            preflight = pc.preflight_plugin(data)
            if preflight.get("verdict") != "READY":
                _record_error(
                    errors,
                    pid,
                    source,
                    "PREFLIGHT_NOT_READY",
                    f"preflight verdict {preflight.get('verdict')!r}",
                )
                continue

            manifest_pid = str(data.get("id", ""))
            if not manifest_pid or not pc.is_valid_plugin_id(manifest_pid):
                _record_error(
                    errors,
                    pid,
                    source,
                    "INVALID_PLUGIN_ID",
                    "manifest id is invalid",
                )
                continue
            if manifest_pid in by_plugin:
                _record_error(
                    errors,
                    manifest_pid,
                    source,
                    "DUPLICATE_PLUGIN_ID",
                    f"duplicate plugin id {manifest_pid!r} in {source} plugins root; keeping first",
                )
                continue

            records, entry_paths = _normalize_plugin_cards(
                data, source, entry, resolved_dir, errors
            )
            by_plugin[manifest_pid] = (records, entry_paths)
        except OSError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})",
            )
        except RecursionError:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: manifest exceeds maximum nesting depth",
            )
        except ValueError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: invalid plugin.json ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
        except Exception as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
    return by_plugin


def _discover_with_paths(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> tuple[dict[str, Any], dict[tuple[str, str], tuple[Path, Path]]]:
    """Discover chat cards and return ``(public_payload, entry_paths_map)``."""
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    # User plugin with the same pluginId cleanly overrides bundled plugin.
    merged_plugins: dict[
        str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path]]]
    ] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        found = _scan_root(root, source, errors)
        for manifest_pid, plugin_bundle in found.items():
            merged_plugins[manifest_pid] = plugin_bundle

    # Enforce cross-plugin fence uniqueness deterministically (first winner kept).
    cards: list[dict[str, Any]] = []
    entry_paths: dict[tuple[str, str], tuple[Path, Path]] = {}
    fence_owners: dict[str, str] = {}

    for manifest_pid, (records, paths_map) in merged_plugins.items():
        for rec in records:
            fence = str(rec.get("fence", ""))
            owner = fence_owners.get(fence)
            if owner is not None and owner != manifest_pid:
                _record_error(
                    errors,
                    manifest_pid,
                    str(rec.get("source", "user")),
                    "DUPLICATE_CHAT_CARD_FENCE",
                    f"fence {fence!r} is already claimed by {owner!r}; keeping first winner",
                )
                continue
            fence_owners[fence] = manifest_pid
            cards.append(rec)
            key = (manifest_pid, str(rec.get("id", "")))
            if key in paths_map:
                entry_paths[key] = paths_map[key]

    payload = {
        "ok": True,
        "schema": CHAT_CARDS_SCHEMA,
        "cards": cards,
        "errors": errors,
    }
    return payload, entry_paths


def discover_chat_cards(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-chat-cards.v1`` discovery payload.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    payload, _entry_paths = _discover_with_paths(
        bundled_dir=bundled_dir, user_dir=user_dir
    )
    return payload


def load_chat_card_entry_html(
    plugin_id: str,
    card_id: str,
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> tuple[bytes | None, str | None]:
    """Load validated UTF-8 entry HTML bytes for a discovered chat card.

    Returns ``(html_bytes, None)`` on success or ``(None, sanitized_reason)``
    when the plugin/card is unknown, invalid, escaping, oversized, or unreadable.
    """
    if not isinstance(plugin_id, str) or not pc.is_valid_plugin_id(plugin_id):
        return None, "invalid plugin id"
    if not isinstance(card_id, str) or not _CARD_ID_RE.fullmatch(card_id):
        return None, "invalid card id"

    try:
        _payload, entry_paths = _discover_with_paths(
            bundled_dir=bundled_dir, user_dir=user_dir
        )
        loc = entry_paths.get((plugin_id, card_id))
        if loc is None:
            return None, "chat card not found"
        resolved_plugin_dir, entry_path = loc
        resolved_now = entry_path.resolve(strict=True)
        if resolved_now == resolved_plugin_dir or not _is_under(resolved_now, resolved_plugin_dir):
            return None, "chat card entry escapes plugin directory"
        st = os.lstat(resolved_now)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None, "chat card entry must be a regular file"
        if st.st_size > _MAX_ENTRY_BYTES:
            return None, "chat card entry exceeds size limit"
        with resolved_now.open("rb") as fh:
            raw = fh.read(_MAX_ENTRY_BYTES + 1)
        if len(raw) > _MAX_ENTRY_BYTES:
            return None, "chat card entry exceeds size limit"
        raw.decode("utf-8")
        return raw, None
    except UnicodeDecodeError:
        return None, "chat card entry must be valid UTF-8"
    except RecursionError:
        return None, "chat card entry lookup exceeded nesting depth"
    except OSError as exc:
        return None, _redact_paths(f"unable to read chat card entry ({type(exc).__name__})")
    except Exception as exc:
        return None, _redact_paths(f"unable to load chat card entry ({type(exc).__name__})")


def _send_html(handler: Any, body: bytes) -> None:
    if hasattr(handler, "_req_status"):
        handler._req_status = 200
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", CHAT_CARD_ENTRY_CSP)
    handler.end_headers()
    handler.wfile.write(body)


def handle_get_plugin_chat_cards(handler: Any, path: str, parts: list | None = None) -> bool:
    """Serve chat-card discovery and entry HTML routes; return True if handled.

    Routes:
    - ``GET /api/plugins/chat-cards`` -> JSON 200 with ``Cache-Control: no-store``
    - ``GET /api/plugins/chat-cards/<pluginId>/<cardId>/entry`` -> HTML 200 with
      strict sandbox CSP headers, or JSON 404 when unknown/invalid.
    """
    if path == CHAT_CARDS_ROUTE_PATH:
        payload = discover_chat_cards()
        handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
        return True

    match = _ENTRY_ROUTE_RE.fullmatch(path)
    if match is None:
        if path.startswith(CHAT_CARDS_ROUTE_PATH + "/") and path.endswith("/entry"):
            handler._json(
                404,
                {"ok": False, "error": "chat card not found"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return True
        return False

    plugin_id, card_id = match.group(1), match.group(2)
    html_bytes, reason = load_chat_card_entry_html(plugin_id, card_id)
    if html_bytes is None:
        handler._json(
            404,
            {"ok": False, "error": _redact_paths(reason or "chat card not found")},
            extra_headers={"Cache-Control": "no-store"},
        )
        return True

    _send_html(handler, html_bytes)
    return True
