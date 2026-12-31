"""Desktop Tray & Mobile Companion Card plugin discovery and HTTP handler.

Bead wp-3qi.15 (Plugin Wave 3C: ``contributes.trayItems`` +
``contributes.mobileCards`` / ``ui.companion_cards``).
Stdlib only; **zero plugin code execution** in the WolfeDen Python process.
This module scans ``plugins/*/plugin.json`` manifests from two roots:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.trayItems`` and/or ``contributes.mobileCards`` are exposed.
Each mobile card's ``entry`` ``.html`` file is verified to exist as a regular
file inside its plugin directory (no symlinks, no traversal escapes,
``<= 256 KiB``). Invalid, unreadable, or symlink-escaping plugins and cards are
skipped and reported in ``errors`` without affecting valid plugins.

Discovery is deterministic: ``trayItems`` sort by ``(order, pluginId, id)``,
``mobileCards`` sort by ``(priority, pluginId, id)``, and a user plugin with the
same ``pluginId`` cleanly replaces its bundled counterpart.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_companion_cards as _plugin_companion_cards
    if _plugin_companion_cards.handle_get_plugin_companion_cards(self, path):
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
    "COMPANION_CARDS_SCHEMA",
    "COMPANION_CARDS_ROUTE_PATH",
    "MOBILE_CARD_ENTRY_CSP",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_companion_cards",
    "load_mobile_card_entry_html",
    "handle_get_plugin_companion_cards",
]

COMPANION_CARDS_SCHEMA = "wolfeden-plugin-companion-cards.v1"
COMPANION_CARDS_ROUTE_PATH = "/api/plugins/companion-cards"
#: Strict sandbox CSP3 for mobile card entry HTML: no external loads, no
#: base/form hijacking, inline style+script only (self-contained bundle),
#: data: images, and embedding only from the WolfeDen origin itself.
MOBILE_CARD_ENTRY_CSP = (
    "default-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "img-src data:; "
    "frame-ancestors 'self'"
)

#: Defaults applied when a manifest omits an optional ordering/refresh field.
_DEFAULT_TRAY_ORDER = 100
_DEFAULT_CARD_PRIORITY = 100
_DEFAULT_REFRESH_SEC = 60

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on a single mobile card entry HTML file (256 KiB).
_MAX_ENTRY_BYTES = 256 * 1024

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Companion id format (mirrors plugin_contracts._WAVE3_ID_RE).
_COMPANION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

#: Strict entry route matcher: /api/plugins/companion-cards/<pluginId>/<cardId>/entry
_ENTRY_ROUTE_RE = re.compile(r"^/api/plugins/companion-cards/([^/]+)/([^/]+)/entry$")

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


def _resolve_mobile_card_entry(
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    entry_rel: Any,
) -> tuple[Path | None, str | None, str | None]:
    """Verify and resolve a mobile card's relative ``.html`` entry file.

    Returns ``(resolved_path, error_code, error_message)``.
    """
    if not isinstance(entry_rel, str):
        return None, "MOBILE_CARD_ENTRY_INVALID", "mobileCard entry must be a string"
    norm = pc.normalize_repo_rel_path(entry_rel.strip())
    if norm is None or not norm.lower().endswith(".html"):
        return (
            None,
            "MOBILE_CARD_ENTRY_INVALID",
            "mobileCard entry must be a safe relative .html path",
        )

    parts = norm.split("/")
    current = plugin_dir
    for part in parts:
        if not part or part in (".", ".."):
            return None, "MOBILE_CARD_ENTRY_ESCAPE", "mobileCard entry escapes plugin directory"
        current = current / part
        try:
            if current.is_symlink():
                return (
                    None,
                    "MOBILE_CARD_ENTRY_SYMLINK",
                    "mobileCard entry path must not traverse or target symlinks",
                )
        except OSError:
            return None, "MOBILE_CARD_ENTRY_MISSING", "mobileCard entry file could not be accessed"

    try:
        resolved_entry = current.resolve(strict=True)
    except OSError:
        return None, "MOBILE_CARD_ENTRY_MISSING", "mobileCard entry file is missing"

    if resolved_entry == resolved_plugin_dir or not _is_under(resolved_entry, resolved_plugin_dir):
        return (
            None,
            "MOBILE_CARD_ENTRY_ESCAPE",
            "mobileCard entry resolves outside its plugin directory",
        )

    try:
        st = os.lstat(current)
    except OSError:
        return None, "MOBILE_CARD_ENTRY_MISSING", "mobileCard entry file could not be stated"

    if stat.S_ISLNK(st.st_mode):
        return (
            None,
            "MOBILE_CARD_ENTRY_SYMLINK",
            "mobileCard entry must not be a symlink",
        )
    if not stat.S_ISREG(st.st_mode):
        return (
            None,
            "MOBILE_CARD_ENTRY_NOT_FILE",
            "mobileCard entry must be a regular file",
        )
    if st.st_size > _MAX_ENTRY_BYTES:
        return (
            None,
            "MOBILE_CARD_ENTRY_TOO_LARGE",
            f"mobileCard entry exceeds {_MAX_ENTRY_BYTES} bytes",
        )
    return resolved_entry, None, None


def _normalize_plugin_companion_cards(
    manifest: dict[str, Any],
    source: str,
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    errors: list[dict[str, str]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[tuple[str, str], tuple[Path, Path]],
]:
    """Normalize a READY manifest's ``trayItems`` and ``mobileCards``."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    contributes = manifest.get("contributes", {})

    tray_records: list[dict[str, Any]] = []
    raw_tray_items = contributes.get("trayItems")
    if isinstance(raw_tray_items, list):
        for item in raw_tray_items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id", ""))
            if not _COMPANION_ID_RE.fullmatch(item_id):
                continue
            raw_label = item.get("label")
            label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else item_id
            action_kind = item.get("actionKind")
            if action_kind not in pc.TRAY_ITEM_ACTION_KINDS:
                continue
            raw_order = item.get("order")
            if (
                isinstance(raw_order, bool)
                or not isinstance(raw_order, int)
                or raw_order < 0
                or raw_order > 10000
            ):
                order = _DEFAULT_TRAY_ORDER
            else:
                order = raw_order

            open_path: str | None = None
            rpc_method: str | None = None
            if action_kind == "open_path":
                raw_open_path = item.get("openPath")
                if not isinstance(raw_open_path, str):
                    continue
                open_path = raw_open_path.strip()
            else:
                raw_rpc_method = item.get("rpcMethod")
                if not isinstance(raw_rpc_method, str):
                    continue
                rpc_method = raw_rpc_method.strip()

            tray_records.append(
                {
                    "id": item_id,
                    "key": f"tray:{plugin_id}:{item_id}",
                    "pluginId": plugin_id,
                    "pluginName": plugin_name,
                    "pluginVersion": plugin_version,
                    "source": source,
                    "label": label,
                    "actionKind": action_kind,
                    "order": order,
                    "openPath": open_path,
                    "rpcMethod": rpc_method,
                }
            )

    card_records: list[dict[str, Any]] = []
    entry_paths: dict[tuple[str, str], tuple[Path, Path]] = {}
    raw_mobile_cards = contributes.get("mobileCards")
    if isinstance(raw_mobile_cards, list):
        for card in raw_mobile_cards:
            if not isinstance(card, dict):
                continue
            card_id = str(card.get("id", ""))
            if not _COMPANION_ID_RE.fullmatch(card_id):
                continue

            resolved_entry, err_code, err_msg = _resolve_mobile_card_entry(
                plugin_dir, resolved_plugin_dir, card.get("entry")
            )
            if resolved_entry is None:
                _record_error(
                    errors,
                    plugin_id,
                    source,
                    err_code or "MOBILE_CARD_ENTRY_INVALID",
                    f"{card_id}: {err_msg or 'invalid entry file'}",
                )
                continue

            raw_title = card.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else card_id

            raw_priority = card.get("priority")
            if (
                isinstance(raw_priority, bool)
                or not isinstance(raw_priority, int)
                or raw_priority < 0
                or raw_priority > 1000
            ):
                priority = _DEFAULT_CARD_PRIORITY
            else:
                priority = raw_priority

            raw_refresh_sec = card.get("refreshSec")
            if (
                isinstance(raw_refresh_sec, bool)
                or not isinstance(raw_refresh_sec, int)
                or raw_refresh_sec < 0
                or raw_refresh_sec > 3600
            ):
                refresh_sec = _DEFAULT_REFRESH_SEC
            else:
                refresh_sec = raw_refresh_sec

            card_records.append(
                {
                    "id": card_id,
                    "key": f"mobile-card:{plugin_id}:{card_id}",
                    "pluginId": plugin_id,
                    "pluginName": plugin_name,
                    "pluginVersion": plugin_version,
                    "source": source,
                    "title": title,
                    "slot": pc.MOBILE_CARD_SLOT_ID,
                    "mode": "sandboxed-iframe",
                    "priority": priority,
                    "refreshSec": refresh_sec,
                    "entryUrl": f"{COMPANION_CARDS_ROUTE_PATH}/{plugin_id}/{card_id}/entry",
                }
            )
            entry_paths[(plugin_id, card_id)] = (resolved_plugin_dir, resolved_entry)

    return tray_records, card_records, entry_paths


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> dict[
    str,
    tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        dict[tuple[str, str], tuple[Path, Path]],
    ],
]:
    """Collect validated companion-card plugins from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    by_plugin: dict[
        str,
        tuple[
            list[dict[str, Any]],
            list[dict[str, Any]],
            dict[tuple[str, str], tuple[Path, Path]],
        ],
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
            contributes = (
                data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            )
            if "trayItems" not in contributes and "mobileCards" not in contributes:
                continue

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

            tray_records, card_records, entry_paths = _normalize_plugin_companion_cards(
                data, source, entry, resolved_dir, errors
            )
            by_plugin[manifest_pid] = (tray_records, card_records, entry_paths)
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
    """Discover companion cards and return ``(public_payload, entry_paths_map)``."""
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    # User plugin with the same pluginId cleanly overrides bundled plugin.
    merged_plugins: dict[
        str,
        tuple[
            list[dict[str, Any]],
            list[dict[str, Any]],
            dict[tuple[str, str], tuple[Path, Path]],
        ],
    ] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        found = _scan_root(root, source, errors)
        for manifest_pid, plugin_bundle in found.items():
            merged_plugins[manifest_pid] = plugin_bundle

    tray_items: list[dict[str, Any]] = []
    mobile_cards: list[dict[str, Any]] = []
    entry_paths: dict[tuple[str, str], tuple[Path, Path]] = {}
    for manifest_pid, (tray_records, card_records, paths_map) in merged_plugins.items():
        tray_items.extend(tray_records)
        for rec in card_records:
            mobile_cards.append(rec)
            key = (manifest_pid, str(rec.get("id", "")))
            if key in paths_map:
                entry_paths[key] = paths_map[key]

    tray_items.sort(key=lambda t: (t["order"], t["pluginId"], t["id"]))
    mobile_cards.sort(key=lambda c: (c["priority"], c["pluginId"], c["id"]))

    payload = {
        "ok": True,
        "schema": COMPANION_CARDS_SCHEMA,
        "trayItems": tray_items,
        "mobileCards": mobile_cards,
        "errors": errors,
    }
    return payload, entry_paths


def discover_companion_cards(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-companion-cards.v1`` discovery payload.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    payload, _entry_paths = _discover_with_paths(
        bundled_dir=bundled_dir, user_dir=user_dir
    )
    return payload


def load_mobile_card_entry_html(
    plugin_id: str,
    card_id: str,
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> tuple[bytes | None, str | None]:
    """Load validated UTF-8 entry HTML bytes for a discovered mobile card.

    Returns ``(html_bytes, None)`` on success or ``(None, sanitized_reason)``
    when the plugin/card is unknown, invalid, escaping, oversized, or
    unreadable. Path containment, regular-file and size checks are re-verified
    on every read (defence in depth against post-discovery swaps).
    """
    if not isinstance(plugin_id, str) or not pc.is_valid_plugin_id(plugin_id):
        return None, "invalid plugin id"
    if not isinstance(card_id, str) or not _COMPANION_ID_RE.fullmatch(card_id):
        return None, "invalid card id"

    try:
        _payload, entry_paths = _discover_with_paths(
            bundled_dir=bundled_dir, user_dir=user_dir
        )
        loc = entry_paths.get((plugin_id, card_id))
        if loc is None:
            return None, "mobile card not found"
        resolved_plugin_dir, entry_path = loc
        resolved_now = entry_path.resolve(strict=True)
        if resolved_now == resolved_plugin_dir or not _is_under(resolved_now, resolved_plugin_dir):
            return None, "mobile card entry escapes plugin directory"
        st = os.lstat(resolved_now)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None, "mobile card entry must be a regular file"
        if st.st_size > _MAX_ENTRY_BYTES:
            return None, "mobile card entry exceeds size limit"
        with resolved_now.open("rb") as fh:
            raw = fh.read(_MAX_ENTRY_BYTES + 1)
        if len(raw) > _MAX_ENTRY_BYTES:
            return None, "mobile card entry exceeds size limit"
        raw.decode("utf-8")
        return raw, None
    except UnicodeDecodeError:
        return None, "mobile card entry must be valid UTF-8"
    except RecursionError:
        return None, "mobile card entry lookup exceeded nesting depth"
    except OSError as exc:
        return None, _redact_paths(f"unable to read mobile card entry ({type(exc).__name__})")
    except Exception as exc:
        return None, _redact_paths(f"unable to load mobile card entry ({type(exc).__name__})")


def _send_html(handler: Any, body: bytes) -> None:
    if hasattr(handler, "_req_status"):
        handler._req_status = 200
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", MOBILE_CARD_ENTRY_CSP)
    handler.end_headers()
    handler.wfile.write(body)


def handle_get_plugin_companion_cards(handler: Any, path: str) -> bool:
    """Serve companion-card discovery and entry HTML routes; return True if handled.

    Routes:
    - ``GET /api/plugins/companion-cards`` -> JSON 200 with ``Cache-Control: no-store``
    - ``GET /api/plugins/companion-cards/<pluginId>/<cardId>/entry`` -> HTML 200 with
      strict sandbox CSP3 headers, or JSON 404 when unknown/invalid.
    """
    if path == COMPANION_CARDS_ROUTE_PATH:
        payload = discover_companion_cards()
        handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
        return True

    match = _ENTRY_ROUTE_RE.fullmatch(path)
    if match is None:
        if path.startswith(COMPANION_CARDS_ROUTE_PATH + "/") and path.endswith("/entry"):
            handler._json(
                404,
                {"ok": False, "error": "mobile card not found"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return True
        return False

    plugin_id, card_id = match.group(1), match.group(2)
    html_bytes, reason = load_mobile_card_entry_html(plugin_id, card_id)
    if html_bytes is None:
        handler._json(
            404,
            {"ok": False, "error": _redact_paths(reason or "mobile card not found")},
            extra_headers={"Cache-Control": "no-store"},
        )
        return True

    _send_html(handler, html_bytes)
    return True
