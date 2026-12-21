#!/usr/bin/env python3
"""Canonical fail-closed PreToolUse hook for WolfePack P0 Security Gate 0 (H1).

Reads a Claude Code PreToolUse JSON event from stdin, evaluates it against the
active project policy via ``packages/wolfeden/permissions.py``, and prints a
``hookSpecificOutput`` JSON decision to stdout (exit 0 so Claude Code
deterministically applies ``permissionDecision`` and overrides ``--allowedTools``
on ``deny``).

Fail-closed guarantees:
- Malformed, empty, or non-dict JSON stdin -> deny
- Missing, empty, or unrecognized tool name -> deny
- Non-dict ``tool_input`` (when present and not None) -> deny
- Missing, invalid, or unreadable project policy -> deny
- Unhandled exception or evaluation timeout -> deny
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

try:
    import permissions as _permissions
except Exception as _import_exc:  # pragma: no cover - defensive fail-closed guard
    _permissions = None
    _IMPORT_ERROR: str = str(_import_exc)
else:
    _IMPORT_ERROR = ""

_READ_FILE_TOOLS = frozenset(
    {"read", "glob", "grep", "read_file", "list_dir", "find_by_name", "grep_search"}
)
_WRITE_FILE_TOOLS = frozenset(
    {"edit", "write", "multiedit", "notebookedit", "write_file", "edit_file"}
)
_SHELL_TOOLS = frozenset({"bash", "powershell", "run_command"})
_DIR_FALLBACK_READ_TOOLS = frozenset(
    {"glob", "grep", "list_dir", "find_by_name", "grep_search"}
)
_REQUIRE_PATH_TOOLS = (_READ_FILE_TOOLS | _WRITE_FILE_TOOLS) - _DIR_FALLBACK_READ_TOOLS

_PATH_KEYS = (
    "file_path",
    "path",
    "notebook_path",
    "directory",
    "TargetFile",
    "Path",
    "SearchPath",
    "AbsolutePath",
)
_NESTED_PATH_LIST_KEYS = ("edits", "paths", "files", "targets")
_PUP_ROLES = frozenset({"pup", "reviewer", "worker"})

DEFAULT_TIMEOUT_S = 5.0


def make_decision(decision: str, reason: str) -> dict[str, Any]:
    """Build a standard Claude Code PreToolUse hookSpecificOutput decision."""
    norm = "allow" if decision == "allow" else "deny"
    prefix = "Gate0 allow" if norm == "allow" else "Gate0 deny"
    clean_reason = str(reason or "no reason provided").strip() or "no reason provided"
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": norm,
            "permissionDecisionReason": f"{prefix}: {clean_reason}",
        }
    }


def _deny(reason: str) -> dict[str, Any]:
    return make_decision("deny", reason)


def _allow(reason: str) -> dict[str, Any]:
    return make_decision("allow", reason)


def _is_recognized_tool(tool_name: str) -> bool:
    low = str(tool_name or "").strip().lower()
    if not low:
        return False
    if low in _READ_FILE_TOOLS or low in _WRITE_FILE_TOOLS or low in _SHELL_TOOLS:
        return True
    if low == "skill":
        return True
    if low.startswith("mcp__") and len(low) > len("mcp__"):
        return True
    return False


def _extract_target_paths(tool_input: dict[str, Any]) -> list[str]:
    """Collect all unique non-empty path strings from a file tool input dict."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            _add(obj)
            return
        if isinstance(obj, list):
            for item in obj:
                _walk(item)
            return
        if isinstance(obj, dict):
            for key in _PATH_KEYS:
                if key in obj:
                    _add(obj.get(key))
            for key in _NESTED_PATH_LIST_KEYS:
                if key in obj:
                    nested = obj.get(key)
                    if isinstance(nested, (list, dict, str)):
                        _walk(nested)

    if isinstance(tool_input, dict):
        _walk(tool_input)
    return found


def _resolve_projects_dir(projects_dir: str | os.PathLike[str] | None, env: dict[str, str]) -> pathlib.Path:
    if projects_dir is not None and str(projects_dir).strip():
        return pathlib.Path(projects_dir).expanduser()
    env_dir = str(env.get("WOLFEPACK_PROJECTS_DIR") or "").strip()
    if env_dir:
        return pathlib.Path(env_dir).expanduser()
    return pathlib.Path.home() / ".wolfepack" / "projects"


def _validate_policy_dict(data: Any) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(data, dict):
        return None, "missing or unreadable project policy"
    root = data.get("root_cwd")
    if not isinstance(root, str) or not root.strip():
        root = data.get("cwd")
    if not isinstance(root, str) or not root.strip():
        return None, "missing or unreadable project policy"
    return data, ""


def _read_json_policy(path: pathlib.Path) -> tuple[dict[str, Any] | None, str]:
    try:
        if not path.is_file():
            return None, "missing or unreadable project policy"
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None, "missing or unreadable project policy"
    return _validate_policy_dict(data)


def _load_policy(
    *,
    env: dict[str, str],
    project_id: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    projects_dir: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any] | None, pathlib.Path | None, str]:
    """Load the project policy following strict fail-closed priority rules."""
    eff_project_id = str(
        project_id if project_id is not None else (env.get("WOLFEDEN_PROJECT_ID") or "")
    ).strip()
    if eff_project_id:
        if (
            ".." in eff_project_id
            or "/" in eff_project_id
            or "\\" in eff_project_id
            or "\x00" in eff_project_id
            or not _permissions._SAFE_PROJECT_ID_RE.match(eff_project_id)
        ):
            return None, None, "invalid WOLFEDEN_PROJECT_ID"
        pdir = _resolve_projects_dir(projects_dir, env)
        try:
            pdir_resolved = pdir.resolve(strict=False)
            proj_file = (pdir_resolved / eff_project_id / "project.json").resolve(strict=False)
            proj_file.relative_to(pdir_resolved)
        except (OSError, RuntimeError, ValueError):
            return None, None, "invalid WOLFEDEN_PROJECT_ID"
        proj, err = _read_json_policy(proj_file)
        if proj is None:
            return None, None, err
        return proj, pdir_resolved, ""

    eff_policy_path = str(
        policy_path if policy_path is not None else (env.get("WOLFEPACK_GATE0_POLICY_PATH") or "")
    ).strip()
    if not eff_policy_path:
        return None, None, "missing or unreadable project policy"
    if "\x00" in eff_policy_path:
        return None, None, "missing or unreadable project policy"
    proj, err = _read_json_policy(pathlib.Path(eff_policy_path).expanduser())
    if proj is None:
        return None, None, err
    return proj, None, ""


def _parse_timeout_s(timeout: float | None, env: dict[str, str]) -> float:
    raw: Any = timeout if timeout is not None else env.get("WOLFEPACK_GATE0_TIMEOUT_S")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TIMEOUT_S
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if not (val > 0.0) or val == float("inf"):
        return DEFAULT_TIMEOUT_S
    return val


def _check_all_paths_in_fence(
    project: dict[str, Any],
    paths: list[str],
    *,
    is_write: bool,
    cwd: str | None,
) -> tuple[bool, str]:
    for target in paths:
        if _permissions.is_protected_secret_target(target):
            return False, f"protected secret target '{target}' requires human approval"
        fence = _permissions.evaluate_project_path_fence(
            project, target, is_write=is_write, cwd=cwd
        )
        if not fence.get("allowed"):
            reason = str(fence.get("reason") or "path outside the project fence").strip()
            return False, f"{reason} ('{target}')"
    return True, ""


def _apply_role_preset_restrictions(
    project: dict[str, Any], env: dict[str, str]
) -> dict[str, Any]:
    """Downgrade mutating presets (git-local, app-ops) for headless Pup/Reviewer roles."""
    role = str(
        env.get("WOLFEDEN_ROLE")
        or env.get("WOLFEDEN_TIER")
        or env.get("WOLFEPACK_AGENT_ROLE")
        or ""
    ).strip().lower()
    if role not in _PUP_ROLES:
        return project
    delegation = project.get("permission_delegation")
    if not isinstance(delegation, dict):
        return project
    raw_presets = delegation.get("presets")
    if not isinstance(raw_presets, (list, tuple)):
        return project
    restricted: list[str] = []
    changed = False
    for raw in raw_presets:
        name = str(raw or "").strip()
        if name == "git-local":
            changed = True
            if "git-readonly" not in restricted:
                restricted.append("git-readonly")
            continue
        if name == "app-ops":
            changed = True
            continue
        if name and name not in restricted:
            restricted.append(name)
    if not changed:
        return project
    proj_copy = dict(project)
    del_copy = dict(delegation)
    del_copy["presets"] = restricted
    proj_copy["permission_delegation"] = del_copy
    return proj_copy


def _evaluate_core(
    payload: Any,
    *,
    env: dict[str, str],
    cwd: str | None = None,
    project_id: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    projects_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    if _permissions is None:
        return _deny(f"permissions module unavailable: {_IMPORT_ERROR or 'import failed'}")

    if not isinstance(payload, dict):
        return _deny("malformed or empty hook stdin JSON")

    raw_tool_val = payload.get("tool_name")
    if raw_tool_val is None:
        raw_tool_val = payload.get("toolName")
    if not isinstance(raw_tool_val, str) or not raw_tool_val.strip():
        return _deny("missing or empty tool_name")
    raw_tool = raw_tool_val.strip()
    low_tool = raw_tool.lower()

    if not _is_recognized_tool(raw_tool):
        return _deny(f"unrecognized tool '{raw_tool}'")

    if "tool_input" in payload:
        raw_input = payload.get("tool_input")
    elif "toolInput" in payload:
        raw_input = payload.get("toolInput")
    else:
        raw_input = {}
    if raw_input is None:
        tool_input: dict[str, Any] = {}
    elif isinstance(raw_input, dict):
        tool_input = raw_input
    else:
        return _deny("tool_input must be a JSON object")

    project, resolved_pdir, policy_err = _load_policy(
        env=env,
        project_id=project_id,
        policy_path=policy_path,
        projects_dir=projects_dir,
    )
    if project is None:
        return _deny(policy_err or "missing or unreadable project policy")
    project = _apply_role_preset_restrictions(project, env)

    payload_cwd = payload.get("cwd")
    if cwd is not None and str(cwd).strip():
        call_cwd: str | None = str(cwd).strip()
    elif isinstance(payload_cwd, str) and payload_cwd.strip():
        call_cwd = payload_cwd.strip()
    else:
        proj_root = project.get("root_cwd") or project.get("cwd")
        call_cwd = str(proj_root).strip() if isinstance(proj_root, str) and proj_root.strip() else None

    is_read_tool = low_tool in _READ_FILE_TOOLS
    is_write_tool = low_tool in _WRITE_FILE_TOOLS
    is_file_tool = is_read_tool or is_write_tool

    target_paths: list[str] = []
    if is_file_tool:
        target_paths = _extract_target_paths(tool_input)
        if not target_paths:
            if low_tool in _REQUIRE_PATH_TOOLS:
                return _deny(f"missing target path for tool '{raw_tool}'")
            if call_cwd:
                target_paths = [call_cwd]
            else:
                return _deny(f"missing target path and cwd for tool '{raw_tool}'")

    eval_res = _permissions.evaluate_project_permission(
        project,
        raw_tool,
        tool_input,
        cwd=call_cwd,
        projects_dir=resolved_pdir,
    )
    if not isinstance(eval_res, dict):
        return _deny("unexpected non-dict evaluator result")

    tier = eval_res.get("tier")
    decision = str(eval_res.get("decision") or "").strip()
    reason = str(eval_res.get("reason") or "").strip()

    if tier == 3 or decision == "human_only":
        return _deny(reason or "Tier 3 human-only action denied")

    if tier == 1 or decision == "auto_approve":
        if is_file_tool:
            ok, fence_reason = _check_all_paths_in_fence(
                project, target_paths, is_write=is_write_tool, cwd=call_cwd
            )
            if not ok:
                return _deny(fence_reason)
        return _allow(reason or "Tier 1 auto-approved")

    if tier == 2 or decision == "delegate":
        if is_file_tool:
            ok, fence_reason = _check_all_paths_in_fence(
                project, target_paths, is_write=is_write_tool, cwd=call_cwd
            )
            if not ok:
                return _deny(fence_reason)
            return _allow("safe in-fence file access")
        return _deny(reason or f"Tier 2 action denied for tool '{raw_tool}'")

    return _deny(f"unexpected evaluator decision '{decision or tier}'")


def evaluate_hook_payload(
    payload: Any,
    *,
    cwd: str | None = None,
    project_id: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    projects_dir: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse hook payload with strict fail-closed timeout and error guards."""
    eff_env = dict(os.environ) if env is None else dict(env)
    timeout_s = _parse_timeout_s(timeout, eff_env)

    outcome: list[dict[str, Any]] = []
    error_box: list[BaseException] = []

    def _runner() -> None:
        try:
            outcome.append(
                _evaluate_core(
                    payload,
                    env=eff_env,
                    cwd=cwd,
                    project_id=project_id,
                    policy_path=policy_path,
                    projects_dir=projects_dir,
                )
            )
        except BaseException as exc:  # pragma: no cover - defensive fail-closed guard
            error_box.append(exc)

    try:
        worker = threading.Thread(target=_runner, daemon=True)
        worker.start()
        worker.join(timeout_s)
        if worker.is_alive():
            return _deny("hook evaluation timed out")
        if error_box:
            return _deny(f"internal evaluation error: {error_box[0]}")
        if not outcome or not isinstance(outcome[0], dict):
            return _deny("hook evaluation produced no decision")
        return outcome[0]
    except Exception as exc:
        return _deny(f"internal evaluation error: {exc}")


def _read_stdin_text() -> str:
    stdin = sys.stdin
    buf = getattr(stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return stdin.read()


def _emit(result: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        raw = _read_stdin_text()
        if not raw or not raw.strip():
            _emit(_deny("malformed or empty hook stdin JSON"))
            return 0
        try:
            payload = json.loads(raw)
        except ValueError:
            _emit(_deny("malformed or empty hook stdin JSON"))
            return 0
        if not isinstance(payload, dict):
            _emit(_deny("malformed or empty hook stdin JSON"))
            return 0
        result = evaluate_hook_payload(payload)
        _emit(result)
        return 0
    except SystemExit:
        raise
    except BaseException as exc:
        try:
            _emit(_deny(f"unexpected hook error: {exc}"))
        except BaseException:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
