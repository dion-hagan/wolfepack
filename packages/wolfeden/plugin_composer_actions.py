"""Declarative Composer Actions & Slash Commands discovery and the ``GET /api/plugins/composer-actions`` endpoint.

Bead wp-3qi.14 (Wave 2B). Stdlib only; **zero plugin code execution** — this
module reads ``plugins/*/plugin.json`` manifests from two roots and serves the
frozen ``wolfeden-plugin-composer-actions.v1`` JSON contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR``).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.composerActions`` are exposed. Invalid, unreadable or
symlink-escaping plugins are skipped and reported in ``errors`` without
breaking discovery of the rest. User actions override bundled actions by pluginId.

The endpoint is reachable on browser page boot without an auth wall because the
payload is pure, already-validated JSON.

server.py keeps only the thin delegation (Monolith Freeze, section 22):

    import plugin_composer_actions as _plugin_composer_actions
    if _plugin_composer_actions.handle_get_plugin_composer_actions(self, path):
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
    "COMPOSER_ACTIONS_SCHEMA",
    "COMPOSER_ACTIONS_ROUTE_PATH",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "discover_composer_actions",
    "render_prompt_template",
    "match_slash_command",
    "handle_get_plugin_composer_actions",
]

COMPOSER_ACTIONS_SCHEMA = "wolfeden-plugin-composer-actions.v1"
COMPOSER_ACTIONS_ROUTE_PATH = "/api/plugins/composer-actions"

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)

#: Strict single-pass substitution pattern for {{key}} placeholders.
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]{1,48})\s*\}\}")

#: Control characters (including NUL, CR) stripped from rendered templates, keeping \n and \t.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _repo_root() -> Path:
    """Repo root (``packages/wolfeden/../..``) for bundled-plugin discovery."""
    return Path(__file__).resolve().parents[2]


def default_bundled_plugins_dir() -> Path:
    """Bundled ``plugins/`` directory shipped with the repo."""
    return _repo_root() / "plugins"


def default_user_plugins_dir() -> Path:
    """Zone B user plugins root.

    Resolution order: explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
    ``~/.wolfepack/plugins``.
    """
    env_override = str(os.environ.get("WOLFEPACK_USER_PLUGINS_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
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


def _normalize_composer_actions(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY composer-action manifest into frozen-contract action records."""
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []

    for action in manifest.get("contributes", {}).get("composerActions", []):
        if not isinstance(action, dict):
            continue

        action_id = action.get("id")
        if not isinstance(action_id, str):
            continue

        # Build globally unique key: action:<plugin_id>:<action_id>
        key = f"action:{plugin_id}:{action_id}"

        # Placement defaults to "both" if not specified
        placement = action.get("placement", "both")
        if not isinstance(placement, str):
            placement = "both"

        record: dict[str, Any] = {
            "id": action_id,
            "key": key,
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "label": action.get("label"),
            "description": action.get("description", ""),
            "slashCommand": action.get("slashCommand"),
            "placement": placement,
            "kind": action.get("kind"),
            "promptTemplate": action.get("promptTemplate") if action.get("kind") == "prompt_template" else None,
            "rpcMethod": action.get("action") if action.get("kind") == "rpc" else None,
        }
        records.append(record)

    return records


def _scan_root(root: Path, source: str, errors: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Collect normalized composer-action records from ``<root>/*/plugin.json``.

    Never raises: a missing/unreadable root yields nothing, and each bad
    plugin is isolated into *errors* so good plugins still load.
    """
    actions: list[dict[str, Any]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return actions  # Root absent or unreadable: nothing contributed from here.

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            # Defence in depth: never load through symlinks that escape the root.
            if entry.is_symlink():
                _record_error(
                    errors, pid, source, "PLUGIN_SYMLINK_SKIPPED",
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
            if "composerActions" not in contributes:
                continue  # Not a composer-actions plugin: nothing to expose, and not an error.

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
            actions.extend(_normalize_composer_actions(data, source))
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
    return actions


def discover_composer_actions(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-composer-actions.v1`` payload.

    Bundled actions are listed first; a user plugin with the same pluginId
    overrides all its bundled actions. Cross-plugin slash-command collisions are
    refused: if two different plugins claim the same slash command, the first
    winner is kept and the collision recorded in ``errors``.

    Explicit ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    # Phase 1: collect all actions from bundled root, grouped by pluginId.
    bundled_actions: dict[str, list[dict[str, Any]]] = {}
    for record in _scan_root(bundled_root, "bundled", errors):
        pid = record["pluginId"]
        if pid not in bundled_actions:
            bundled_actions[pid] = []
        bundled_actions[pid].append(record)

    # Phase 2: collect all actions from user root.
    user_actions: dict[str, list[dict[str, Any]]] = {}
    for record in _scan_root(user_root, "user", errors):
        pid = record["pluginId"]
        if pid not in user_actions:
            user_actions[pid] = []
        user_actions[pid].append(record)

    # Phase 3: merge, with user plugins overriding bundled plugins of the same id.
    all_actions: list[dict[str, Any]] = []

    # Start with bundled actions, but skip plugins that are overridden by user.
    for pid, actions in bundled_actions.items():
        if pid not in user_actions:
            # No user override: keep all bundled actions from this plugin.
            all_actions.extend(actions)
        # If user has this plugin, skip all bundled actions (user will override).

    # Add user actions.
    for pid, actions in user_actions.items():
        all_actions.extend(actions)

    # Phase 4: check for cross-plugin slash-command collisions.
    slash_command_owner: dict[str, tuple[str, str, str]] = {}  # slash_cmd -> (plugin_id, source, action_id)
    final_actions: list[dict[str, Any]] = []

    for record in all_actions:
        slash_cmd = record.get("slashCommand")
        if isinstance(slash_cmd, str):
            if slash_cmd in slash_command_owner:
                prev_pid, prev_source, prev_action_id = slash_command_owner[slash_cmd]
                # Cross-plugin collision: different plugins claiming the same slash command.
                if prev_pid != record["pluginId"]:
                    _record_error(
                        errors,
                        record["pluginId"],
                        record["source"],
                        "DUPLICATE_SLASH_COMMAND",
                        f"slash command '{slash_cmd}' already claimed by plugin '{prev_pid}' ({prev_source})",
                    )
                    continue  # Skip this action; keep the first winner.
            else:
                slash_command_owner[slash_cmd] = (
                    record["pluginId"],
                    record["source"],
                    record["id"],
                )

        final_actions.append(record)

    return {
        "ok": True,
        "schema": COMPOSER_ACTIONS_SCHEMA,
        "actions": final_actions,
        "errors": errors,
    }


def render_prompt_template(
    template: str,
    variables: dict[str, Any] | None = None,
    *,
    max_len: int = 8000,
) -> str:
    """Safe single-pass ``{{key}}`` substitution for prompt templates.

    Pure function: never evaluates Python expressions, never traverses attributes
    (no ``{obj.__class__}``), never uses ``str.format``. Unknown placeholders stay
    untouched or empty safely. Strips NUL/control chars (keeping ``\\n``/``\\t``),
    and clamps length to *max_len*.

    Args:
        template: The template string containing ``{{key}}`` placeholders.
        variables: Dictionary of variable values. Non-string values are converted to strings.
        max_len: Maximum output length (default 8000).

    Returns:
        The rendered template string, truncated to max_len.
    """
    if not isinstance(template, str):
        return ""

    # Single-pass substitution: never re-scan for nested placeholders.
    def _substitute(match: re.Match) -> str:
        key = match.group(1)
        if variables and key in variables:
            val = variables[key]
            if isinstance(val, str):
                return val
            elif val is None:
                return ""
            else:
                return str(val)
        # Unknown placeholder: leave untouched (or empty if preferred).
        return match.group(0)

    result = _PLACEHOLDER_RE.sub(_substitute, template)

    # Strip control characters except \n and \t.
    result = _CONTROL_CHARS_RE.sub("", result)

    # Clamp length.
    if len(result) > max_len:
        result = result[:max_len]

    return result


def match_slash_command(
    actions: list[dict[str, Any]],
    raw_input: str,
) -> tuple[dict | None, str]:
    """Match a user composer text like ``"/ship-check --fast"`` to a slash command.

    Matches exact leading slash command token (case-sensitive lowercase) and returns
    ``(matched_action, remainder_args)``.

    Args:
        actions: List of action records from discovery.
        raw_input: User input string starting with ``/``.

    Returns:
        Tuple of (matched action dict or None, remainder arguments string).
        If no match, returns (None, raw_input).
    """
    if not isinstance(raw_input, str) or not raw_input.startswith("/"):
        return None, raw_input

    # Extract the command token (everything after the leading slash until first space).
    parts = raw_input.split(maxsplit=1)
    if not parts:
        return None, raw_input

    cmd_token = parts[0]
    remainder = parts[1] if len(parts) > 1 else ""

    # Find matching action by slashCommand (case-sensitive).
    for action in actions:
        if action.get("slashCommand") == cmd_token:
            return action, remainder

    return None, raw_input


def handle_get_plugin_composer_actions(handler: Any, path: str) -> bool:
    """Serve ``GET /api/plugins/composer-actions``; return True when *path* was handled.

    Mirrors the ``channels_routes.handle_*`` delegation pattern so server.py
    stays a thin dispatcher (Monolith Freeze). Responds 200 with
    ``Cache-Control: no-store`` — action availability changes as plugins are
    installed/removed, so nothing may be cached.
    """
    if path != COMPOSER_ACTIONS_ROUTE_PATH:
        return False
    payload = discover_composer_actions()
    handler._json(200, payload, extra_headers={"Cache-Control": "no-store"})
    return True