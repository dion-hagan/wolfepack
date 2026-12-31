"""Living Guide, Glossary, FAQ & Onboarding Extensions plugin discovery and HTTP handler.

Bead wp-3qi.15 (Plugin Wave 3B: ``contributes.guideSections`` +
``contributes.onboardingSteps`` / ``ui.guide_extensions``).
Stdlib only; **zero plugin code execution** in the WolfeDen Python process.
This module scans ``plugins/*/plugin.json`` manifests from two roots:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``).

Both ``declarative`` and ``subprocess_rpc`` plugins may contribute guide
sections and onboarding steps as long as their manifest passes
:func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY``.

For any ``guideSection`` that declares a relative ``.md`` ``entry`` path, the
file is verified to be a regular file inside its plugin directory (per-segment
symlink refusal, resolved containment check, ``<= 64 KiB``, valid UTF-8, no NUL
bytes) before its text is loaded into ``markdown``. Invalid, unreadable,
oversized, or symlink-escaping plugins and guide entries are isolated into
``errors`` without affecting valid plugins or sibling sections.

Discovery is deterministic: both ``guideSections`` and ``onboardingSteps``
sort by ``(order, pluginId, id)``, and a user plugin with the same
``pluginId`` cleanly replaces its bundled counterpart.

server.py keeps only the thin delegation (Monolith Freeze):

    import plugin_guide_extensions as _plugin_guide_extensions
    if _plugin_guide_extensions.handle_get_plugin_guide_extensions(self, path):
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
    "GUIDE_EXTENSIONS_SCHEMA",
    "GUIDE_EXTENSIONS_ROUTE_PATH",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_guide_extensions",
    "handle_get_plugin_guide_extensions",
]

GUIDE_EXTENSIONS_SCHEMA = "wolfeden-plugin-guide-extensions.v1"
GUIDE_EXTENSIONS_ROUTE_PATH = "/api/plugins/guide-extensions"

#: Defaults applied when a manifest omits an optional metadata field.
_DEFAULT_SECTION_KIND = "guide"
_DEFAULT_ORDER = 100

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on a single guideSection .md entry file (64 KiB).
_MAX_GUIDE_ENTRY_BYTES = 64 * 1024

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Wave 3 contribution id format (mirrors plugin_contracts._WAVE3_ID_RE).
_ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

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
    """Read plugin.json bytes; reject BOMs, oversizing, and non-object roots."""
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


def _normalize_order(raw_order: Any) -> int:
    if (
        isinstance(raw_order, bool)
        or not isinstance(raw_order, int)
        or raw_order < 0
        or raw_order > 10000
    ):
        return _DEFAULT_ORDER
    return raw_order


def _load_guide_section_markdown(
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    entry_rel: Any,
) -> tuple[str | None, str | None, str | None]:
    """Verify and read a guideSection's relative ``.md`` entry file.

    Returns ``(markdown_text, error_code, error_message)``.
    """
    if not isinstance(entry_rel, str):
        return None, "GUIDE_SECTION_ENTRY_INVALID", "guideSection entry must be a string"
    norm = pc.normalize_repo_rel_path(entry_rel.strip())
    if norm is None or not norm.lower().endswith(".md"):
        return (
            None,
            "GUIDE_SECTION_ENTRY_INVALID",
            "guideSection entry must be a safe relative .md path",
        )

    parts = norm.split("/")
    current = plugin_dir
    for part in parts:
        if not part or part in (".", ".."):
            return (
                None,
                "GUIDE_SECTION_ENTRY_ESCAPE",
                "guideSection entry escapes plugin directory",
            )
        current = current / part
        try:
            if current.is_symlink():
                return (
                    None,
                    "GUIDE_SECTION_ENTRY_SYMLINK",
                    "guideSection entry path must not traverse or target symlinks",
                )
        except OSError:
            return (
                None,
                "GUIDE_SECTION_ENTRY_MISSING",
                "guideSection entry file could not be accessed",
            )

    try:
        resolved_entry = current.resolve(strict=True)
    except OSError:
        return None, "GUIDE_SECTION_ENTRY_MISSING", "guideSection entry file is missing"

    if resolved_entry == resolved_plugin_dir or not _is_under(resolved_entry, resolved_plugin_dir):
        return (
            None,
            "GUIDE_SECTION_ENTRY_ESCAPE",
            "guideSection entry resolves outside its plugin directory",
        )

    try:
        st = os.lstat(current)
    except OSError:
        return None, "GUIDE_SECTION_ENTRY_MISSING", "guideSection entry file could not be stated"

    if stat.S_ISLNK(st.st_mode):
        return (
            None,
            "GUIDE_SECTION_ENTRY_SYMLINK",
            "guideSection entry must not be a symlink",
        )
    if not stat.S_ISREG(st.st_mode):
        return (
            None,
            "GUIDE_SECTION_ENTRY_NOT_FILE",
            "guideSection entry must be a regular file",
        )
    if st.st_size > _MAX_GUIDE_ENTRY_BYTES:
        return (
            None,
            "GUIDE_SECTION_ENTRY_TOO_LARGE",
            f"guideSection entry exceeds {_MAX_GUIDE_ENTRY_BYTES} bytes",
        )

    try:
        st_resolved = os.lstat(resolved_entry)
        if stat.S_ISLNK(st_resolved.st_mode) or not stat.S_ISREG(st_resolved.st_mode):
            return (
                None,
                "GUIDE_SECTION_ENTRY_NOT_FILE",
                "guideSection entry must be a regular file",
            )
        with resolved_entry.open("rb") as fh:
            raw = fh.read(_MAX_GUIDE_ENTRY_BYTES + 1)
    except OSError as exc:
        return (
            None,
            "GUIDE_SECTION_ENTRY_READ_ERROR",
            f"unable to read guideSection entry ({type(exc).__name__})",
        )

    if len(raw) > _MAX_GUIDE_ENTRY_BYTES:
        return (
            None,
            "GUIDE_SECTION_ENTRY_TOO_LARGE",
            f"guideSection entry exceeds {_MAX_GUIDE_ENTRY_BYTES} bytes",
        )
    if b"\x00" in raw:
        return (
            None,
            "GUIDE_SECTION_ENTRY_INVALID",
            "guideSection entry must not contain NUL bytes",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return (
            None,
            "GUIDE_SECTION_ENTRY_INVALID",
            "guideSection entry must be valid UTF-8",
        )
    if "\x00" in text:
        return (
            None,
            "GUIDE_SECTION_ENTRY_INVALID",
            "guideSection entry must not contain NUL bytes",
        )
    return text, None, None


def _normalize_guide_sections(
    manifest: dict[str, Any],
    source: str,
    plugin_dir: Path,
    resolved_plugin_dir: Path,
    errors: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Normalize a READY manifest's ``contributes.guideSections`` into records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    contributes = manifest.get("contributes")
    if not isinstance(contributes, dict):
        return []
    raw_sections = contributes.get("guideSections")
    if not isinstance(raw_sections, list):
        return []

    records: list[dict[str, Any]] = []
    for section in raw_sections:
        if not isinstance(section, dict):
            continue
        section_id = str(section.get("id", ""))
        if not _ITEM_ID_RE.fullmatch(section_id):
            continue

        if "entry" in section:
            markdown, err_code, err_msg = _load_guide_section_markdown(
                plugin_dir, resolved_plugin_dir, section.get("entry")
            )
            if markdown is None:
                _record_error(
                    errors,
                    plugin_id,
                    source,
                    err_code or "GUIDE_SECTION_ENTRY_INVALID",
                    f"{section_id}: {err_msg or 'invalid entry file'}",
                )
                continue
        else:
            raw_md = section.get("markdown")
            if not isinstance(raw_md, str) or not raw_md.strip():
                _record_error(
                    errors,
                    plugin_id,
                    source,
                    "GUIDE_SECTION_MARKDOWN_INVALID",
                    f"{section_id}: guideSection markdown must be a non-empty string",
                )
                continue
            markdown = raw_md

        raw_title = section.get("title")
        title = raw_title if isinstance(raw_title, str) and raw_title.strip() else section_id

        raw_kind = section.get("section")
        kind = (
            raw_kind
            if isinstance(raw_kind, str) and raw_kind in pc.GUIDE_SECTION_KINDS
            else _DEFAULT_SECTION_KIND
        )

        raw_summary = section.get("summary")
        summary = raw_summary if isinstance(raw_summary, str) else ""

        records.append(
            {
                "id": section_id,
                "key": f"guide:{plugin_id}:{section_id}",
                "pluginId": plugin_id,
                "pluginName": plugin_name,
                "pluginVersion": plugin_version,
                "source": source,
                "title": title,
                "section": kind,
                "order": _normalize_order(section.get("order")),
                "summary": summary,
                "markdown": markdown,
            }
        )
    return records


def _normalize_onboarding_steps(
    manifest: dict[str, Any],
    source: str,
) -> list[dict[str, Any]]:
    """Normalize a READY manifest's ``contributes.onboardingSteps`` into records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    contributes = manifest.get("contributes")
    if not isinstance(contributes, dict):
        return []
    raw_steps = contributes.get("onboardingSteps")
    if not isinstance(raw_steps, list):
        return []

    records: list[dict[str, Any]] = []
    for step in raw_steps:
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("id", ""))
        if not _ITEM_ID_RE.fullmatch(step_id):
            continue

        raw_title = step.get("title")
        title = raw_title if isinstance(raw_title, str) and raw_title.strip() else step_id

        raw_desc = step.get("description")
        description = raw_desc if isinstance(raw_desc, str) else ""

        raw_action_label = step.get("actionLabel")
        action_label = raw_action_label if isinstance(raw_action_label, str) else ""

        raw_action_href = step.get("actionHref")
        action_href = raw_action_href.strip() if isinstance(raw_action_href, str) else ""

        records.append(
            {
                "id": step_id,
                "key": f"onboarding:{plugin_id}:{step_id}",
                "pluginId": plugin_id,
                "pluginName": plugin_name,
                "pluginVersion": plugin_version,
                "source": source,
                "title": title,
                "description": description,
                "order": _normalize_order(step.get("order")),
                "actionLabel": action_label,
                "actionHref": action_href,
            }
        )
    return records


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """Collect validated guide extensions from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    by_plugin: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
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
            if "guideSections" not in contributes and "onboardingSteps" not in contributes:
                continue  # Not a guide-extensions plugin: nothing to expose.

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

            guide_records = _normalize_guide_sections(
                data, source, entry, resolved_dir, errors
            )
            step_records = _normalize_onboarding_steps(data, source)
            by_plugin[manifest_pid] = (guide_records, step_records)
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


def discover_guide_extensions(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-guide-extensions.v1`` discovery payload.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    # User plugin with the same pluginId cleanly overrides bundled plugin.
    merged_plugins: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        found = _scan_root(root, source, errors)
        for manifest_pid, plugin_bundle in found.items():
            merged_plugins[manifest_pid] = plugin_bundle

    guide_sections: list[dict[str, Any]] = []
    onboarding_steps: list[dict[str, Any]] = []
    for _manifest_pid, (sections, steps) in merged_plugins.items():
        guide_sections.extend(sections)
        onboarding_steps.extend(steps)

    # Deterministic order: (order, pluginId, id).
    guide_sections.sort(key=lambda s: (s["order"], s["pluginId"], s["id"]))
    onboarding_steps.sort(key=lambda s: (s["order"], s["pluginId"], s["id"]))

    return {
        "ok": True,
        "schema": GUIDE_EXTENSIONS_SCHEMA,
        "guideSections": guide_sections,
        "onboardingSteps": onboarding_steps,
        "errors": errors,
    }


def handle_get_plugin_guide_extensions(handler: Any, path: str) -> bool:
    """Serve ``GET /api/plugins/guide-extensions``; return True if handled."""
    if path != GUIDE_EXTENSIONS_ROUTE_PATH:
        return False
    payload = discover_guide_extensions()
    handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
    return True
