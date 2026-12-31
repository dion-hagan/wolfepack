"""Saved Task Views & Board Presets plugin discovery and endpoint (wp-3qi.13).

Wave 1D (``contributes.savedViews``). Stdlib only; **zero plugin code
execution** — this module reads ``plugins/*/plugin.json`` manifests from two
roots and serves the frozen ``wolfeden-plugin-saved-views.v1`` JSON contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``).

Both ``declarative`` and ``subprocess_rpc`` plugins may contribute saved views
as long as their manifest passes :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY``. Invalid,
unreadable, oversized, or symlink-escaping plugins are isolated into ``errors``
without breaking discovery of the rest.

Each view receives a globally namespaced id ``plugin:<plugin_id>:<view_id>``
(preserving ``shortId``) so plugin presets can never collide with built-in or
user-saved views. All returned views are flagged ``readOnly: True`` and
``isPlugin: True``.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_saved_views as _plugin_saved_views
    if _plugin_saved_views.handle_get_plugin_saved_views(self, path):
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
    "SAVED_VIEWS_SCHEMA",
    "SAVED_VIEWS_ROUTE_PATH",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_plugin_saved_views",
    "handle_get_plugin_saved_views",
]

SAVED_VIEWS_SCHEMA = "wolfeden-plugin-saved-views.v1"
SAVED_VIEWS_ROUTE_PATH = "/api/plugins/saved-views"

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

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

    Resolution order (mirrors :func:`plugin_themes.default_user_plugins_dir`):
    explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then ``WOLFEPACK_HOME/plugins``,
    then ``~/.wolfepack/plugins``.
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
    raw = manifest_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("plugin.json must be UTF-8 without BOM")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")
    return data


def _copy_safe_filters(raw_filters: Any) -> dict[str, Any]:
    """Defensively copy only allowlisted filter keys and container values."""
    if not isinstance(raw_filters, dict):
        return {}
    filters: dict[str, Any] = {}
    for key, value in raw_filters.items():
        if key not in pc.SAVED_VIEW_FILTER_KEYS:
            continue
        if isinstance(value, list):
            filters[key] = list(value)
        elif isinstance(value, (str, bool)):
            filters[key] = value
    return filters


def _normalize_plugin_saved_views(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY manifest's ``contributes.savedViews`` into frozen records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    contributes = manifest.get("contributes")
    if not isinstance(contributes, dict):
        return []
    raw_views = contributes.get("savedViews")
    if not isinstance(raw_views, list):
        return []

    records: list[dict[str, Any]] = []
    for view in raw_views:
        if not isinstance(view, dict):
            continue
        short_id = view.get("id")
        if not isinstance(short_id, str) or not short_id or short_id in pc.RESERVED_SAVED_VIEW_IDS:
            continue
        label = view.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        record: dict[str, Any] = {
            "id": f"plugin:{plugin_id}:{short_id}",
            "shortId": short_id,
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "label": label,
        }
        description = view.get("description")
        if isinstance(description, str):
            record["description"] = description
        layout = view.get("layout")
        if isinstance(layout, str) and layout in pc.SAVED_VIEW_LAYOUTS:
            record["layout"] = layout
        group_by = view.get("groupBy")
        if isinstance(group_by, str) and group_by in pc.SAVED_VIEW_GROUP_BY:
            record["groupBy"] = group_by
        sort_by = view.get("sortBy")
        if isinstance(sort_by, str) and sort_by in pc.SAVED_VIEW_SORT_BY:
            record["sortBy"] = sort_by
        record["filters"] = _copy_safe_filters(view.get("filters"))
        record["readOnly"] = True
        record["isPlugin"] = True
        records.append(record)
    return records


def _scan_root(root: Path, source: str, errors: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Collect normalized saved-view records from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    views: list[dict[str, Any]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return views  # Root absent or unreadable: nothing contributed from here.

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
            contributes = data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            if "savedViews" not in contributes:
                continue  # Not a saved-views plugin: nothing to expose, and not an error.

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
            views.extend(_normalize_plugin_saved_views(data, source))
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
    return views


def discover_plugin_saved_views(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-saved-views.v1`` payload.

    Bundled plugin views are listed first; a user plugin view with the same
    namespaced id ``plugin:<plugin_id>:<view_id>`` overrides its bundled
    counterpart (preserving first-seen order). Explicit ``bundled_dir`` and
    ``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    merged: dict[str, dict[str, Any]] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        for record in _scan_root(root, source, errors):
            merged[str(record.get("id"))] = record

    return {
        "ok": True,
        "schema": SAVED_VIEWS_SCHEMA,
        "views": list(merged.values()),
        "errors": errors,
    }


def handle_get_plugin_saved_views(handler: Any, path: str, parts: list | None = None) -> bool:
    """Serve ``GET /api/plugins/saved-views``; return True when *path* was handled.

    Exact-match bool delegation matching :func:`plugin_themes.handle_get_plugin_themes`
    so ``server.py`` stays a thin dispatcher (Monolith Freeze). Responds 200 with
    ``Cache-Control: no-store``.
    """
    if path != SAVED_VIEWS_ROUTE_PATH:
        return False
    payload = discover_plugin_saved_views()
    handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
    return True
