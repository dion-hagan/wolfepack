"""Declarative persona & raster avatar plugin discovery and HTTP handler.

Bead wp-3qi.14 (Plugin Wave 2C: ``contributes.personas``).
Stdlib only; **zero plugin code execution** in the WolfeDen Python process.
This module scans ``plugins/*/plugin.json`` manifests from two roots:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.personas`` are exposed. For any persona declaring ``avatarAsset``,
the image file is verified to exist as a regular file inside its plugin
directory (no symlinks on any path segment, no traversal escapes, ``<= 2 MiB``),
use an allowed raster extension (``.png``, ``.webp``, ``.jpg``, ``.jpeg`` —
strictly **no** ``.svg``), and match the corresponding binary magic bytes.

Cross-plugin persona ID collisions never silently overwrite:
- A user plugin with the same ``pluginId`` replaces its bundled counterpart.
- Colliding ``persona.id`` values across different plugins record
  ``DUPLICATE_PERSONA_ID`` in ``errors`` and keep the first winner.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_personas as _plugin_personas
    if _plugin_personas.handle_get_plugin_personas(self, path):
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
    "PERSONAS_SCHEMA",
    "PERSONAS_ROUTE_PATH",
    "PERSONA_AVATAR_CSP",
    "MAX_AVATAR_BYTES",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_plugin_personas",
    "load_persona_avatar_bytes",
    "handle_get_plugin_personas",
]

PERSONAS_SCHEMA = "wolfeden-plugin-personas.v1"
PERSONAS_ROUTE_PATH = "/api/plugins/personas"
PERSONA_AVATAR_CSP = "default-src 'none'"

#: Hard cap on a single persona avatar image file (2 MiB).
MAX_AVATAR_BYTES = 2 * 1024 * 1024

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Persona id format (mirrors plugin_contracts._WAVE2_ID_RE).
_PERSONA_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")

#: Strict avatar route matcher: /api/plugins/personas/<pluginId>/<personaId>/avatar
_AVATAR_ROUTE_RE = re.compile(r"^/api/plugins/personas/([^/]+)/([^/]+)/avatar$")

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)

#: Allowed raster avatar extensions mapped to strict Content-Type values.
_AVATAR_EXT_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_MAGIC_READ_BYTES = 16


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


def _matches_magic(header: bytes, content_type: str) -> bool:
    """Return True only when leading bytes match the declared raster format."""
    if content_type == "image/png":
        return header.startswith(_PNG_MAGIC)
    if content_type == "image/webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    if content_type == "image/jpeg":
        return header.startswith(_JPEG_MAGIC)
    return False


def _resolve_persona_avatar(
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    asset_rel: Any,
) -> tuple[Path | None, str | None, str | None, str | None]:
    """Verify and resolve a persona's relative raster avatar image file.

    Returns ``(resolved_path, content_type, error_code, error_message)``.
    """
    if not isinstance(asset_rel, str):
        return None, None, "INVALID_PERSONA_AVATAR_ASSET", "avatarAsset must be a string"

    norm = pc.normalize_repo_rel_path(asset_rel.strip())
    if norm is None:
        return (
            None,
            None,
            "INVALID_PERSONA_AVATAR_ASSET",
            "avatarAsset must be a safe relative raster image path",
        )

    ext = Path(norm).suffix.lower()
    content_type = _AVATAR_EXT_CONTENT_TYPES.get(ext)
    if content_type is None:
        return (
            None,
            None,
            "INVALID_PERSONA_AVATAR_EXT",
            "avatarAsset extension must be one of .png, .webp, .jpg, .jpeg",
        )

    parts = norm.split("/")
    current = plugin_dir
    for part in parts:
        if not part or part in (".", ".."):
            return None, None, "PERSONA_AVATAR_ESCAPE", "avatarAsset escapes plugin directory"
        current = current / part
        try:
            if current.is_symlink():
                return (
                    None,
                    None,
                    "PERSONA_AVATAR_SYMLINK",
                    "avatarAsset path must not traverse or target symlinks",
                )
        except OSError:
            return None, None, "PERSONA_AVATAR_MISSING", "avatarAsset file could not be accessed"

    try:
        resolved_asset = current.resolve(strict=True)
    except OSError:
        return None, None, "PERSONA_AVATAR_MISSING", "avatarAsset file is missing"

    if resolved_asset == resolved_plugin_dir or not _is_under(resolved_asset, resolved_plugin_dir):
        return (
            None,
            None,
            "PERSONA_AVATAR_ESCAPE",
            "avatarAsset resolves outside its plugin directory",
        )

    try:
        st = os.lstat(current)
    except OSError:
        return None, None, "PERSONA_AVATAR_MISSING", "avatarAsset file could not be stated"

    if stat.S_ISLNK(st.st_mode):
        return None, None, "PERSONA_AVATAR_SYMLINK", "avatarAsset must not be a symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, None, "PERSONA_AVATAR_NOT_FILE", "avatarAsset must be a regular file"
    if st.st_size > MAX_AVATAR_BYTES:
        return (
            None,
            None,
            "PERSONA_AVATAR_TOO_LARGE",
            f"avatarAsset exceeds {MAX_AVATAR_BYTES} bytes",
        )

    try:
        with resolved_asset.open("rb") as fh:
            header = fh.read(_MAGIC_READ_BYTES)
    except OSError:
        return None, None, "PERSONA_AVATAR_MISSING", "avatarAsset file could not be read"

    if not _matches_magic(header, content_type):
        return (
            None,
            None,
            "PERSONA_AVATAR_MAGIC_MISMATCH",
            f"avatarAsset bytes do not match declared {content_type} format",
        )

    return resolved_asset, content_type, None, None


def _normalize_plugin_personas(
    manifest: dict[str, Any],
    source: str,
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    errors: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path, str]]]:
    """Normalize a READY manifest's ``contributes.personas`` into persona records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    avatar_paths: dict[tuple[str, str], tuple[Path, Path, str]] = {}

    for persona in manifest.get("contributes", {}).get("personas", []):
        if not isinstance(persona, dict):
            continue
        persona_id = str(persona.get("id", ""))
        if not _PERSONA_ID_RE.fullmatch(persona_id):
            continue
        if persona_id in pc.RESERVED_PERSONA_IDS:
            continue

        avatar_url: str | None = None
        raw_asset = persona.get("avatarAsset")
        if raw_asset is not None:
            resolved_asset, content_type, err_code, err_msg = _resolve_persona_avatar(
                plugin_dir, resolved_plugin_dir, raw_asset
            )
            if resolved_asset is None or content_type is None:
                _record_error(
                    errors,
                    plugin_id,
                    source,
                    err_code or "PERSONA_AVATAR_INVALID",
                    f"{persona_id}: {err_msg or 'invalid avatarAsset'}",
                )
                continue
            avatar_url = f"{PERSONAS_ROUTE_PATH}/{plugin_id}/{persona_id}/avatar"
            avatar_paths[(plugin_id, persona_id)] = (
                resolved_plugin_dir,
                resolved_asset,
                content_type,
            )

        raw_name = persona.get("name")
        name = raw_name if isinstance(raw_name, str) and raw_name.strip() else persona_id
        raw_tagline = persona.get("tagline")
        tagline = raw_tagline if isinstance(raw_tagline, str) else ""
        raw_traits = persona.get("traits")
        traits = (
            [t for t in raw_traits if isinstance(t, str)]
            if isinstance(raw_traits, list)
            else []
        )
        raw_accent = persona.get("accentColor")
        accent_color = raw_accent if isinstance(raw_accent, str) else None
        raw_emoji = persona.get("avatarEmoji")
        avatar_emoji = raw_emoji if isinstance(raw_emoji, str) else None
        raw_prompt_style = persona.get("promptStyle")
        prompt_style = raw_prompt_style if isinstance(raw_prompt_style, str) else ""

        record: dict[str, Any] = {
            "id": persona_id,
            "key": f"persona:{plugin_id}:{persona_id}",
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "name": name,
            "tagline": tagline,
            "traits": traits,
            "accentColor": accent_color,
            "avatarEmoji": avatar_emoji,
            "avatarUrl": avatar_url,
            "promptStyle": prompt_style,
        }
        records.append(record)

    return records, avatar_paths


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> dict[str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path, str]]]]:
    """Collect validated persona plugins from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    by_plugin: dict[
        str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path, str]]]
    ] = {}
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return by_plugin

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            # Strict symlink check BEFORE is_dir().
            if entry.is_symlink():
                _record_error(
                    errors,
                    pid,
                    source,
                    "PLUGIN_SYMLINK_SKIPPED",
                    "plugin directories that are symlinks are not loaded",
                )
                continue
            if not entry.is_dir():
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
            manifest_path = entry / "plugin.json"
            if manifest_path.is_symlink():
                _record_error(
                    errors,
                    pid,
                    source,
                    "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json must not be a symlink; refusing",
                )
                continue
            if not manifest_path.is_file():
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
            if "personas" not in contributes:
                continue  # Not a persona plugin: nothing to expose, not an error.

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

            records, avatar_paths = _normalize_plugin_personas(
                data, source, entry, resolved_dir, errors
            )
            by_plugin[manifest_pid] = (records, avatar_paths)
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
) -> tuple[dict[str, Any], dict[tuple[str, str], tuple[Path, Path, str]]]:
    """Discover personas and return ``(public_payload, avatar_paths_map)``."""
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    # User plugin with the same pluginId cleanly overrides bundled plugin.
    merged_plugins: dict[
        str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path, str]]]
    ] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        found = _scan_root(root, source, errors)
        for manifest_pid, plugin_bundle in found.items():
            merged_plugins[manifest_pid] = plugin_bundle

    # Enforce cross-plugin persona.id uniqueness deterministically (first winner kept).
    personas: list[dict[str, Any]] = []
    avatar_paths: dict[tuple[str, str], tuple[Path, Path, str]] = {}
    persona_owners: dict[str, str] = {}

    for manifest_pid, (records, paths_map) in merged_plugins.items():
        for rec in records:
            persona_id = str(rec.get("id", ""))
            owner = persona_owners.get(persona_id)
            if owner is not None and owner != manifest_pid:
                _record_error(
                    errors,
                    manifest_pid,
                    str(rec.get("source", "user")),
                    "DUPLICATE_PERSONA_ID",
                    f"persona id {persona_id!r} is already claimed by {owner!r}; keeping first winner",
                )
                continue
            persona_owners[persona_id] = manifest_pid
            personas.append(rec)
            key = (manifest_pid, persona_id)
            if key in paths_map:
                avatar_paths[key] = paths_map[key]

    payload = {
        "ok": True,
        "schema": PERSONAS_SCHEMA,
        "personas": personas,
        "errors": errors,
    }
    return payload, avatar_paths


def discover_plugin_personas(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-personas.v1`` discovery payload.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    payload, _avatar_paths = _discover_with_paths(
        bundled_dir=bundled_dir, user_dir=user_dir
    )
    return payload


def load_persona_avatar_bytes(
    plugin_id: str,
    persona_id: str,
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> tuple[bytes | None, str | None, str | None]:
    """Load validated raster avatar bytes for a discovered plugin persona.

    Returns ``(image_bytes, content_type, None)`` on success or
    ``(None, None, sanitized_reason)`` when unknown, invalid, escaping,
    oversized, corrupt/magic-mismatched, or unreadable.
    """
    if not isinstance(plugin_id, str) or not pc.is_valid_plugin_id(plugin_id):
        return None, None, "invalid plugin id"
    if not isinstance(persona_id, str) or not _PERSONA_ID_RE.fullmatch(persona_id):
        return None, None, "invalid persona id"

    try:
        _payload, avatar_paths = _discover_with_paths(
            bundled_dir=bundled_dir, user_dir=user_dir
        )
        loc = avatar_paths.get((plugin_id, persona_id))
        if loc is None:
            return None, None, "persona avatar not found"
        resolved_plugin_dir, avatar_path, content_type = loc
        resolved_now = avatar_path.resolve(strict=True)
        if resolved_now == resolved_plugin_dir or not _is_under(resolved_now, resolved_plugin_dir):
            return None, None, "persona avatar escapes plugin directory"
        st = os.lstat(resolved_now)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None, None, "persona avatar must be a regular file"
        if st.st_size > MAX_AVATAR_BYTES:
            return None, None, "persona avatar exceeds size limit"
        with resolved_now.open("rb") as fh:
            raw = fh.read(MAX_AVATAR_BYTES + 1)
        if len(raw) > MAX_AVATAR_BYTES:
            return None, None, "persona avatar exceeds size limit"
        if not _matches_magic(raw[:_MAGIC_READ_BYTES], content_type):
            return None, None, "persona avatar bytes do not match declared format"
        return raw, content_type, None
    except RecursionError:
        return None, None, "persona avatar lookup exceeded nesting depth"
    except OSError as exc:
        return None, None, _redact_paths(f"unable to read persona avatar ({type(exc).__name__})")
    except Exception as exc:
        return None, None, _redact_paths(f"unable to load persona avatar ({type(exc).__name__})")


def _send_image(handler: Any, body: bytes, content_type: str) -> None:
    if hasattr(handler, "_req_status"):
        handler._req_status = 200
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", PERSONA_AVATAR_CSP)
    handler.end_headers()
    handler.wfile.write(body)


def handle_get_plugin_personas(handler: Any, path: str, parts: list | None = None) -> bool:
    """Serve persona discovery and raster avatar routes; return True if handled.

    Routes:
    - ``GET /api/plugins/personas`` -> JSON 200 with ``Cache-Control: no-store``
    - ``GET /api/plugins/personas/<pluginId>/<personaId>/avatar`` -> binary image
      200 with ``Content-Type: image/png|image/webp|image/jpeg``,
      ``X-Content-Type-Options: nosniff``, ``Content-Security-Policy: default-src 'none'``,
      and ``Cache-Control: no-store``, or JSON 404 when unknown/invalid.
    """
    if path == PERSONAS_ROUTE_PATH:
        payload = discover_plugin_personas()
        handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
        return True

    match = _AVATAR_ROUTE_RE.fullmatch(path)
    if match is None:
        if path.startswith(PERSONAS_ROUTE_PATH + "/") and path.endswith("/avatar"):
            handler._json(
                404,
                {"ok": False, "error": "persona avatar not found"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return True
        return False

    plugin_id, persona_id = match.group(1), match.group(2)
    img_bytes, content_type, reason = load_persona_avatar_bytes(plugin_id, persona_id)
    if img_bytes is None or content_type is None:
        handler._json(
            404,
            {"ok": False, "error": _redact_paths(reason or "persona avatar not found")},
            extra_headers={"Cache-Control": "no-store"},
        )
        return True

    _send_image(handler, img_bytes, content_type)
    return True
