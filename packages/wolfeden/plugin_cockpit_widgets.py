"""Declarative/sandboxed Health Cockpit widget plugin discovery and HTTP handler.

Bead wp-3qi.14 (Plugin Wave 2A: ``contributes.cockpitWidgets`` / ``cockpit.widget``).
Stdlib only; **zero plugin code execution** in the WolfeDen Python process.
This module scans ``plugins/*/plugin.json`` manifests from two roots:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.cockpitWidgets`` are exposed. Each widget's ``entry`` ``.html``
file is verified to exist as a regular file inside its plugin directory (no
symlinks, no traversal escapes, ``<= 256 KB``). Invalid, unreadable, or
symlink-escaping plugins and widgets are skipped and reported in ``errors``
without affecting valid plugins.

Discovery is deterministic: widgets sort by ``(priority, pluginId, id)``, and a
user plugin with the same ``pluginId`` cleanly replaces its bundled counterpart.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_cockpit_widgets as _plugin_cockpit_widgets
    if _plugin_cockpit_widgets.handle_get_plugin_cockpit_widgets(self, path):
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
    "COCKPIT_WIDGETS_SCHEMA",
    "COCKPIT_WIDGETS_ROUTE_PATH",
    "COCKPIT_WIDGET_ENTRY_CSP",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_cockpit_widgets",
    "load_cockpit_widget_entry_html",
    "handle_get_plugin_cockpit_widgets",
]

COCKPIT_WIDGETS_SCHEMA = "wolfeden-plugin-cockpit-widgets.v1"
COCKPIT_WIDGETS_ROUTE_PATH = "/api/plugins/cockpit-widgets"
#: Strict sandbox CSP for widget entry HTML: no external loads, no base/form
#: hijacking, inline style+script only (the widget bundle is self-contained),
#: data: images, and embedding only from the WolfeDen origin itself.
COCKPIT_WIDGET_ENTRY_CSP = (
    "default-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "img-src data:; "
    "frame-ancestors 'self'"
)

#: Defaults applied when a manifest omits (or invalidates) a layout field.
_DEFAULT_SIZE = "md"
_DEFAULT_PRIORITY = 100
_DEFAULT_REFRESH_SEC = 60

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on a single cockpit widget entry HTML file (256 KiB).
_MAX_ENTRY_BYTES = 256 * 1024

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Widget id format (mirrors plugin_contracts._WAVE2_ID_RE).
_WIDGET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")

#: Strict entry route matcher: /api/plugins/cockpit-widgets/<pluginId>/<widgetId>/entry
_ENTRY_ROUTE_RE = re.compile(r"^/api/plugins/cockpit-widgets/([^/]+)/([^/]+)/entry$")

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


def _resolve_widget_entry(
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    entry_rel: Any,
) -> tuple[Path | None, str | None, str | None]:
    """Verify and resolve a cockpit widget's relative ``.html`` entry file.

    Returns ``(resolved_path, error_code, error_message)``.
    """
    if not isinstance(entry_rel, str):
        return None, "COCKPIT_WIDGET_ENTRY_INVALID", "cockpitWidget entry must be a string"
    norm = pc.normalize_repo_rel_path(entry_rel.strip())
    if norm is None or not norm.lower().endswith(".html"):
        return (
            None,
            "COCKPIT_WIDGET_ENTRY_INVALID",
            "cockpitWidget entry must be a safe relative .html path",
        )

    parts = norm.split("/")
    current = plugin_dir
    for part in parts:
        if not part or part in (".", ".."):
            return None, "COCKPIT_WIDGET_ENTRY_ESCAPE", "cockpitWidget entry escapes plugin directory"
        current = current / part
        try:
            if current.is_symlink():
                return (
                    None,
                    "COCKPIT_WIDGET_ENTRY_SYMLINK",
                    "cockpitWidget entry path must not traverse or target symlinks",
                )
        except OSError:
            return None, "COCKPIT_WIDGET_ENTRY_MISSING", "cockpitWidget entry file could not be accessed"

    try:
        resolved_entry = current.resolve(strict=True)
    except OSError:
        return None, "COCKPIT_WIDGET_ENTRY_MISSING", "cockpitWidget entry file is missing"

    if resolved_entry == resolved_plugin_dir or not _is_under(resolved_entry, resolved_plugin_dir):
        return (
            None,
            "COCKPIT_WIDGET_ENTRY_ESCAPE",
            "cockpitWidget entry resolves outside its plugin directory",
        )

    try:
        st = os.lstat(current)
    except OSError:
        return None, "COCKPIT_WIDGET_ENTRY_MISSING", "cockpitWidget entry file could not be stated"

    if stat.S_ISLNK(st.st_mode):
        return (
            None,
            "COCKPIT_WIDGET_ENTRY_SYMLINK",
            "cockpitWidget entry must not be a symlink",
        )
    if not stat.S_ISREG(st.st_mode):
        return (
            None,
            "COCKPIT_WIDGET_ENTRY_NOT_FILE",
            "cockpitWidget entry must be a regular file",
        )
    if st.st_size > _MAX_ENTRY_BYTES:
        return (
            None,
            "COCKPIT_WIDGET_ENTRY_TOO_LARGE",
            f"cockpitWidget entry exceeds {_MAX_ENTRY_BYTES} bytes",
        )
    return resolved_entry, None, None


def _normalize_plugin_widgets(
    manifest: dict[str, Any],
    source: str,
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    errors: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path]]]:
    """Normalize a READY manifest's ``contributes.cockpitWidgets`` into widget records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    entry_paths: dict[tuple[str, str], tuple[Path, Path]] = {}

    for widget in manifest.get("contributes", {}).get("cockpitWidgets", []):
        if not isinstance(widget, dict):
            continue
        widget_id = str(widget.get("id", ""))
        if not _WIDGET_ID_RE.fullmatch(widget_id):
            continue

        resolved_entry, err_code, err_msg = _resolve_widget_entry(
            plugin_dir, resolved_plugin_dir, widget.get("entry")
        )
        if resolved_entry is None:
            _record_error(
                errors,
                plugin_id,
                source,
                err_code or "COCKPIT_WIDGET_ENTRY_INVALID",
                f"{widget_id}: {err_msg or 'invalid entry file'}",
            )
            continue

        raw_title = widget.get("title")
        title = raw_title if isinstance(raw_title, str) and raw_title.strip() else widget_id

        raw_size = widget.get("size")
        size = (
            raw_size
            if isinstance(raw_size, str) and raw_size in pc.COCKPIT_WIDGET_SIZES
            else _DEFAULT_SIZE
        )

        raw_priority = widget.get("priority")
        if (
            isinstance(raw_priority, bool)
            or not isinstance(raw_priority, int)
            or raw_priority < 0
            or raw_priority > 1000
        ):
            priority = _DEFAULT_PRIORITY
        else:
            priority = raw_priority

        raw_refresh_sec = widget.get("refreshSec")
        if (
            isinstance(raw_refresh_sec, bool)
            or not isinstance(raw_refresh_sec, int)
            or raw_refresh_sec < 5
            or raw_refresh_sec > 3600
        ):
            refresh_sec = _DEFAULT_REFRESH_SEC
        else:
            refresh_sec = raw_refresh_sec

        record: dict[str, Any] = {
            "id": widget_id,
            "key": f"widget:{plugin_id}:{widget_id}",
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "title": title,
            "slot": "cockpit.widget",
            "mode": "sandboxed-iframe",
            "size": size,
            "priority": priority,
            "refreshSec": refresh_sec,
            "entryUrl": f"{COCKPIT_WIDGETS_ROUTE_PATH}/{plugin_id}/{widget_id}/entry",
        }
        records.append(record)
        entry_paths[(plugin_id, widget_id)] = (resolved_plugin_dir, resolved_entry)

    return records, entry_paths


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> dict[str, tuple[list[dict[str, Any]], dict[tuple[str, str], tuple[Path, Path]]]]:
    """Collect validated cockpit-widget plugins from ``<root>/*/plugin.json``.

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
            # Strict symlink refusal BEFORE is_dir(): is_dir() follows links, so
            # a symlinked plugin directory must never pass as a real one.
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
            manifest_path = entry / "plugin.json"
            if not manifest_path.is_file():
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
            if "cockpitWidgets" not in contributes:
                continue  # Not a cockpit-widget plugin: nothing to expose, not an error.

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

            records, entry_paths = _normalize_plugin_widgets(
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
    """Discover cockpit widgets and return ``(public_payload, entry_paths_map)``."""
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

    widgets: list[dict[str, Any]] = []
    entry_paths: dict[tuple[str, str], tuple[Path, Path]] = {}
    for manifest_pid, (records, paths_map) in merged_plugins.items():
        for rec in records:
            widgets.append(rec)
            key = (manifest_pid, str(rec.get("id", "")))
            if key in paths_map:
                entry_paths[key] = paths_map[key]

    # Deterministic cockpit layout order: priority first, then plugin, then widget id.
    widgets.sort(key=lambda w: (w["priority"], w["pluginId"], w["id"]))

    payload = {
        "ok": True,
        "schema": COCKPIT_WIDGETS_SCHEMA,
        "widgets": widgets,
        "errors": errors,
    }
    return payload, entry_paths


def discover_cockpit_widgets(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-cockpit-widgets.v1`` discovery payload.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    payload, _entry_paths = _discover_with_paths(
        bundled_dir=bundled_dir, user_dir=user_dir
    )
    return payload


def load_cockpit_widget_entry_html(
    plugin_id: str,
    widget_id: str,
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> tuple[bytes | None, str | None]:
    """Load validated UTF-8 entry HTML bytes for a discovered cockpit widget.

    Returns ``(html_bytes, None)`` on success or ``(None, sanitized_reason)``
    when the plugin/widget is unknown, invalid, escaping, oversized, or
    unreadable. Path containment, regular-file and size checks are re-verified
    on every read (defence in depth against post-discovery swaps).
    """
    if not isinstance(plugin_id, str) or not pc.is_valid_plugin_id(plugin_id):
        return None, "invalid plugin id"
    if not isinstance(widget_id, str) or not _WIDGET_ID_RE.fullmatch(widget_id):
        return None, "invalid widget id"

    try:
        _payload, entry_paths = _discover_with_paths(
            bundled_dir=bundled_dir, user_dir=user_dir
        )
        loc = entry_paths.get((plugin_id, widget_id))
        if loc is None:
            return None, "cockpit widget not found"
        resolved_plugin_dir, entry_path = loc
        resolved_now = entry_path.resolve(strict=True)
        if resolved_now == resolved_plugin_dir or not _is_under(resolved_now, resolved_plugin_dir):
            return None, "cockpit widget entry escapes plugin directory"
        st = os.lstat(resolved_now)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None, "cockpit widget entry must be a regular file"
        if st.st_size > _MAX_ENTRY_BYTES:
            return None, "cockpit widget entry exceeds size limit"
        with resolved_now.open("rb") as fh:
            raw = fh.read(_MAX_ENTRY_BYTES + 1)
        if len(raw) > _MAX_ENTRY_BYTES:
            return None, "cockpit widget entry exceeds size limit"
        raw.decode("utf-8")
        return raw, None
    except UnicodeDecodeError:
        return None, "cockpit widget entry must be valid UTF-8"
    except RecursionError:
        return None, "cockpit widget entry lookup exceeded nesting depth"
    except OSError as exc:
        return None, _redact_paths(f"unable to read cockpit widget entry ({type(exc).__name__})")
    except Exception as exc:
        return None, _redact_paths(f"unable to load cockpit widget entry ({type(exc).__name__})")


def _send_html(handler: Any, body: bytes) -> None:
    if hasattr(handler, "_req_status"):
        handler._req_status = 200
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", COCKPIT_WIDGET_ENTRY_CSP)
    handler.end_headers()
    handler.wfile.write(body)


def handle_get_plugin_cockpit_widgets(handler: Any, path: str) -> bool:
    """Serve cockpit-widget discovery and entry HTML routes; return True if handled.

    Routes:
    - ``GET /api/plugins/cockpit-widgets`` -> JSON 200 with ``Cache-Control: no-store``
    - ``GET /api/plugins/cockpit-widgets/<pluginId>/<widgetId>/entry`` -> HTML 200 with
      strict sandbox CSP headers, or JSON 404 when unknown/invalid.
    """
    if path == COCKPIT_WIDGETS_ROUTE_PATH:
        payload = discover_cockpit_widgets()
        handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
        return True

    match = _ENTRY_ROUTE_RE.fullmatch(path)
    if match is None:
        if path.startswith(COCKPIT_WIDGETS_ROUTE_PATH + "/") and path.endswith("/entry"):
            handler._json(
                404,
                {"ok": False, "error": "cockpit widget not found"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return True
        return False

    plugin_id, widget_id = match.group(1), match.group(2)
    html_bytes, reason = load_cockpit_widget_entry_html(plugin_id, widget_id)
    if html_bytes is None:
        handler._json(
            404,
            {"ok": False, "error": _redact_paths(reason or "cockpit widget not found")},
            extra_headers={"Cache-Control": "no-store"},
        )
        return True

    _send_html(handler, html_bytes)
    return True