"""Declarative theme-plugin discovery and the ``GET /api/plugins/themes`` endpoint.

Bead wp-3qi.8 (Slice 1). Stdlib only; **zero plugin code execution** — this
module reads ``plugins/*/plugin.json`` manifests from two roots and serves the
frozen ``wolfeden-plugin-themes.v1`` JSON contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or, mirroring
   :mod:`plugin_export`'s Zone B resolution, ``WOLFEPACK_HOME/plugins``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.themes`` are exposed. Invalid, unreadable or symlink-escaping
plugins are skipped and reported in ``errors`` without breaking discovery of
the rest. User themes override bundled themes with the same id.

The endpoint is reachable on browser page boot without an auth wall (same
loopback/LAN-safe posture as ``/api/config``) because the payload is pure,
already-validated JSON: theme tokens passed the strict allowlist and
CSS-injection rejection in :mod:`plugin_contracts`.

server.py keeps only the thin delegation (Monolith Freeze, section 22):

    import plugin_themes as _plugin_themes
    if _plugin_themes.handle_get_plugin_themes(self, path):
        return
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import plugin_contracts as pc

__all__ = [
    "THEMES_SCHEMA",
    "THEMES_ROUTE_PATH",
    "GRADUATED_THEME_PLUGIN_IDS",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_themes",
    "handle_get_plugin_themes",
]

THEMES_SCHEMA = "wolfeden-plugin-themes.v1"
THEMES_ROUTE_PATH = "/api/plugins/themes"

#: Theme plugins whose palettes graduated into Core default (Gate 3, wp-06a.101).
#: Omitted from live discovery so the picker never shows a duplicate entry
#: alongside Core "default"; manifests remain on disk as ui.themes references.
GRADUATED_THEME_PLUGIN_IDS: frozenset[str] = frozenset({
    "local.wolfepack-dev-theme",
})

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on JSON container nesting depth in plugin.json (defence in depth;
#: C-stack limits vary across OSes, so never rely on RecursionError alone).
_MAX_MANIFEST_JSON_DEPTH = 64

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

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

    Resolution order (mirrors :func:`plugin_export._plugins_root` plus the
    wp-3qi.8 override): explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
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


def _check_json_depth(text: str, max_depth: int = _MAX_MANIFEST_JSON_DEPTH) -> None:
    """Raise RecursionError if JSON container nesting exceeds *max_depth*."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise RecursionError(f"JSON nesting depth exceeds {max_depth}")
        elif ch in "}]":
            if depth > 0:
                depth -= 1


def _read_manifest_json(manifest_path: Path) -> Any:
    """Read plugin.json bytes; reject BOMs, excessive nesting, and non-object roots."""
    raw = manifest_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("plugin.json must be UTF-8 without BOM")
    text = raw.decode("utf-8")
    _check_json_depth(text)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")
    return data


def _normalize_plugin_themes(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY theme manifest into frozen-contract theme records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    for theme in manifest.get("contributes", {}).get("themes", []):
        if not isinstance(theme, dict):
            continue
        tokens: dict[str, str] = {}
        css_vars: dict[str, str] = {}
        for key, value in (theme.get("tokens") or {}).items():
            canon = pc.normalize_theme_token_key(key)
            if canon is None or canon not in pc.ALLOWED_THEME_TOKENS:
                continue  # validate_manifest already rejected bad names; be defensive.
            if not isinstance(value, str):
                continue
            tokens[canon] = value
            css_vars[pc.ALLOWED_THEME_TOKENS[canon]["var"]] = value
        record: dict[str, Any] = {
            "id": theme.get("id"),
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "label": theme.get("label"),
        }
        if isinstance(theme.get("blurb"), str):
            record["blurb"] = theme["blurb"]
        record["scheme"] = theme.get("scheme")
        if isinstance(theme.get("pairId"), str):
            record["pairId"] = theme["pairId"]
        if isinstance(theme.get("metaColor"), str):
            record["metaColor"] = theme["metaColor"]
        if isinstance(theme.get("swatch"), str):
            record["swatch"] = theme["swatch"]
        record["tokens"] = tokens
        record["cssVars"] = css_vars
        records.append(record)
    return records


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
    *,
    include_graduated: bool = False,
) -> list[dict[str, Any]]:
    """Collect normalized theme records from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    themes: list[dict[str, Any]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return themes  # Root absent or unreadable: nothing contributed from here.

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            if not entry.is_dir():
                continue
            manifest_path = entry / "plugin.json"
            if not manifest_path.is_file():
                continue
            # Defence in depth: never load through symlinks that escape the root.
            if entry.is_symlink():
                _record_error(
                    errors, pid, source, "PLUGIN_SYMLINK_SKIPPED",
                    "plugin directories that are symlinks are not loaded",
                )
                continue
            resolved_dir = entry.resolve(strict=False)
            if not _is_under(resolved_dir, root_resolved):
                _record_error(
                    errors, pid, source, "PLUGIN_DIR_ESCAPES_ROOT",
                    "resolved plugin directory escapes the plugins root; refusing",
                )
                continue
            resolved_manifest = manifest_path.resolve(strict=False)
            if not _is_under(resolved_manifest, resolved_dir):
                _record_error(
                    errors, pid, source, "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json resolves outside its plugin directory; refusing",
                )
                continue
            if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                _record_error(
                    errors, pid, source, "MANIFEST_TOO_LARGE",
                    f"plugin.json exceeds {_MAX_MANIFEST_BYTES} bytes",
                )
                continue
            data = _read_manifest_json(manifest_path)

            stage = "validate"
            contributes = data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            if "themes" not in contributes:
                continue  # Not a theme plugin: nothing to expose, and not an error.

            validation = pc.validate_manifest(data)
            if not validation["ok"]:
                first = validation["errors"][0]
                _record_error(
                    errors, pid, source, str(first["code"]),
                    f"{first['field']}: {first['message']} "
                    f"({len(validation['errors'])} error(s))",
                )
                continue
            preflight = pc.preflight_plugin(data)
            if preflight.get("verdict") != "READY":
                _record_error(
                    errors, pid, source, "PREFLIGHT_NOT_READY",
                    f"preflight verdict {preflight.get('verdict')!r}",
                )
                continue
            if not include_graduated and str(data.get("id") or "") in GRADUATED_THEME_PLUGIN_IDS:
                continue  # Graduated into Core default; avoid duplicate picker entry.
            themes.extend(_normalize_plugin_themes(data, source))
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
    return themes


def discover_themes(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
    include_graduated: bool = False,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-themes.v1`` payload.

    Bundled themes are listed first; a user theme with the same id overrides
    its bundled counterpart (first-seen position is kept). Graduated theme
    plugins (see :data:`GRADUATED_THEME_PLUGIN_IDS`) are omitted unless
    ``include_graduated=True`` so the live picker never duplicates Core
    ``default``. Explicit ``bundled_dir``/``user_dir`` arguments exist for
    hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    merged: dict[str, dict[str, Any]] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        for record in _scan_root(root, source, errors, include_graduated=include_graduated):
            merged[str(record.get("id"))] = record

    return {
        "ok": True,
        "schema": THEMES_SCHEMA,
        "themes": list(merged.values()),
        "errors": errors,
    }


def handle_get_plugin_themes(handler: Any, path: str, parts: list | None = None) -> bool:
    """Serve ``GET /api/plugins/themes``; return True when *path* was handled.

    Mirrors the ``channels_routes.handle_*`` delegation pattern so server.py
    stays a thin dispatcher (Monolith Freeze). Responds 200 with
    ``Cache-Control: no-store`` — theme availability changes as plugins are
    installed/removed, so nothing may be cached.
    """
    if path != THEMES_ROUTE_PATH:
        return False
    payload = discover_themes()
    handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
    return True