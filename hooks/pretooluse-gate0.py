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

H8 telemetry: every evaluated tool call appends exactly one JSONL row
(timestamp, session_id, role, tool, redacted input, decision, tier, rule_id,
latency_ms) to ~/.wolfepack/gate0-tool-audit.jsonl (override with
WOLFEDEN_GATE0_AUDIT_LOG or WOLFEPACK_GATE0_AUDIT_LOG). Writes are
best-effort and secret-redacted; they never change a decision or exit code.

wp-8zf.6 read-bloat guardrail: on ALLOW verdicts only, shell commands are
scanned for ``source-index.py`` invocations and raw reads of large (>400-line)
un-indexed code files are counted per session; past the threshold a
non-blocking ``additionalContext`` nudge is attached (helper module
``hooks/read_bloat_guard.py``). It never changes any decision and every
failure is swallowed.

wp-36c.4 deterministic skill triggering (Layer 1): on ALLOW verdicts only,
shell commands that run ``git commit`` / ``gh pr create`` without a Bead ID or
``Bead:`` marker in their message get a once-per-session non-blocking
``additionalContext`` nudge pointing at the ``beads-tasks`` skill (helper
module ``hooks/skill_nudge.py``). Like the read-bloat guardrail it never
changes any decision -- a deny is returned untouched -- and every failure is
swallowed.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import sys
import threading
import time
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


def _load_read_bloat_guard():
    """wp-8zf.6: load the sibling read-bloat guardrail helper (best effort).

    Loaded by file path so this hook always uses THIS checkout's helper, and
    any failure only disables the non-blocking nudge -- never a decision.
    """
    try:
        import importlib.util

        helper_path = pathlib.Path(__file__).resolve().parent / "read_bloat_guard.py"
        spec = importlib.util.spec_from_file_location("read_bloat_guard", helper_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


_read_bloat_guard = _load_read_bloat_guard()


def _load_skill_nudge():
    """wp-36c.4: load the sibling beads-tasks skill-nudge helper (best effort).

    Loaded by file path so this hook always uses THIS checkout's helper, and
    any failure only disables the non-blocking nudge -- never a decision.
    """
    try:
        import importlib.util

        helper_path = pathlib.Path(__file__).resolve().parent / "skill_nudge.py"
        spec = importlib.util.spec_from_file_location("skill_nudge", helper_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


_skill_nudge = _load_skill_nudge()


def _load_zone_fence():
    """wp-3qi.5: load the sibling zone_fence helper (Zone C/D + RPC pipe fence).

    Loaded by file path from THIS checkout's packages/wolfeden so the hook always
    uses the bundled helper. The helper is stdlib-only; a failed load makes the
    Pup zone check fail closed (Tier 3 deny) rather than open.
    """
    try:
        import importlib.util

        helper_path = WOLFEDEN_DIR / "zone_fence.py"
        spec = importlib.util.spec_from_file_location("wolfeden_zone_fence_gate0", helper_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


_zone_fence = _load_zone_fence()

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

#: wp-h9q.7: tool names that spawn untracked headless subagents — always Tier 3
#: (Standing Rule #8). Intercepted before the unknown-tool deny so the audit slug
#: is specific. ``howl`` is a tracked launcher and is intentionally not listed.
_UNTRACKED_SUBAGENT_TOOLS = frozenset(
    {"agent", "task", "subagent", "invoke_subagent", "dispatch_agent", "run_subagent"}
)

#: wp-4y0.24 (Sirius /init): safe built-in orchestration tools. Recognized so a
#: brand-new unbound Alpha is no longer denied as an "unrecognized tool"; the
#: role gating (AskUserQuestion for any caller, ListAgents / SendMessage for
#: alpha and den_lead only) and the Tier-3 scan happen in
#: evaluate_project_permission, so recognition alone never approves anything.
_SAFE_BUILTIN_ORCH_TOOLS = frozenset({"askuserquestion", "listagents", "sendmessage"})

#: wp-4y0.57: built-in worktree lifecycle tools. Recognized (instead of failing
#: closed as unknown tools); the strict input validation, the Pup role gate and
#: the Tier-3 scan happen in evaluate_project_permission, so recognition alone
#: never approves anything. An unbound session still fails closed
#: (fail_closed:missing_policy) — worktree tools are never in the unbound
#: fallback allow-list.
_WORKTREE_TOOLS = frozenset({"enterworktree", "exitworktree"})

DEFAULT_TIMEOUT_S = 5.0

# H8 tool-call telemetry: every evaluated call appends one JSONL audit row.
DEFAULT_AUDIT_LOG_PATH = pathlib.Path.home() / ".wolfepack" / "gate0-tool-audit.jsonl"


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
    # wp-4y0.24 (Sirius /init): built-in orchestration tools are recognized;
    # role gating and the Tier-3 scan happen in evaluate_project_permission.
    if low in _SAFE_BUILTIN_ORCH_TOOLS:
        return True
    # wp-4y0.57: EnterWorktree / ExitWorktree are recognized built-ins; the
    # evaluator validates their inputs strictly and gates Pup roles.
    if low in _WORKTREE_TOOLS:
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


def _resolve_caller_role(env: dict[str, str]) -> str | None:
    """Normalized caller role, resolved from the environment ONLY.

    Tool-payload fields are untrusted (an untrusted command could shape them), so
    the role comes only from launcher-set env vars: WOLFEDEN_ROLE, WOLFEDEN_TIER,
    WOLFEDEN_SCOPE, WOLFEPACK_AGENT_ROLE (first non-empty wins, lowercased).
    None when unset -- full Gate 0 policy applies. The permissions layer then
    strict-matches against the eligible control-plane roles ("alpha", "den_lead").
    """
    for key in ("WOLFEDEN_ROLE", "WOLFEDEN_TIER", "WOLFEDEN_SCOPE", "WOLFEPACK_AGENT_ROLE"):
        raw = str(env.get(key) or "").strip().lower()
        if raw:
            return raw
    return None


# --------------------------------------------------------------------------
# H8 tool-call telemetry: secret redaction, rule ids, JSONL audit rows
# --------------------------------------------------------------------------

_REDACT_MAX_DEPTH = 8
_REDACT_MAX_ITEMS = 64
_REDACT_MAX_STRING_LEN = 2000
_REDACTED = "[REDACTED]"
_REDACTED_DEPTH = "[REDACTED_DEPTH]"

_SECRET_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "human_token",
)

_RE_BEARER_TOKEN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_RE_HUMAN_TOKEN_HEADER = re.compile(r"""(?i)X-WolfeDen-Human-Token[:=]\s*['"]?[^\s'",;&|]+""")
_RE_SENSITIVE_HEADER = re.compile(r"""(?i)\b(Authorization|X-API-Key|Cookie)\s*:\s*[^\r\n'",;&|]+""")
_RE_KNOWN_SECRET_PREFIX = re.compile(
    r"sk-ant-[A-Za-z0-9_-]+"
    r"|sk-or-[A-Za-z0-9_-]+"
    r"|sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]+"
    r"|github_pat_[A-Za-z0-9_]+"
    r"|dop_v1_[A-Za-z0-9_]+"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[bpas]-[A-Za-z0-9-]+"
)
_RE_SECRET_KV = re.compile(
    r"""(?i)\b([A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|AUTH_KEY|PRIVATE_KEY))\s*=\s*['"]?([^\s'",;&|]+)['"]?"""
)
_RE_CLI_PASSWORD_FLAG = re.compile(
    r"""(?i)(--(?:password|passwd|token|api-key|secret))(\s+|=\s*)(['"]?)([^\s'",;&|]+)\3"""
)
_RE_URL_CREDENTIALS = re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")


def _redact_secret_string(text: str) -> str:
    """Apply every secret-redaction substitution to one string."""
    s = _RE_BEARER_TOKEN.sub("Bearer " + _REDACTED, text)
    s = _RE_HUMAN_TOKEN_HEADER.sub("X-WolfeDen-Human-Token: " + _REDACTED, s)
    s = _RE_SENSITIVE_HEADER.sub(r"\1: " + _REDACTED, s)
    s = _RE_KNOWN_SECRET_PREFIX.sub(_REDACTED, s)
    s = _RE_SECRET_KV.sub(r"\1=" + _REDACTED, s)
    s = _RE_CLI_PASSWORD_FLAG.sub(r"\1\2" + _REDACTED, s)
    s = _RE_URL_CREDENTIALS.sub("https://" + _REDACTED + "@", s)
    if len(s) > _REDACT_MAX_STRING_LEN:
        s = s[:_REDACT_MAX_STRING_LEN] + "...[truncated]"
    return s


def _redact_secrets(value: Any, *, _depth: int = 0) -> Any:
    """Deep-copy ``value`` with secret-bearing keys, strings and depth bounded."""
    if _depth >= _REDACT_MAX_DEPTH:
        return _REDACTED_DEPTH
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= _REDACT_MAX_ITEMS:
                break
            if isinstance(key, str) and any(marker in key.lower() for marker in _SECRET_KEY_MARKERS):
                redacted[key] = _REDACTED
            else:
                redacted[key] = _redact_secrets(item, _depth=_depth + 1)
        return redacted
    if isinstance(value, (list, tuple)):
        return [
            _redact_secrets(item, _depth=_depth + 1)
            for item in list(value)[:_REDACT_MAX_ITEMS]
        ]
    if isinstance(value, str):
        return _redact_secret_string(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return f"<{type(value).__name__}>"


def _resolve_audit_log_path(env: dict[str, str]) -> pathlib.Path:
    """Where JSONL audit rows are appended: env overrides, then the default."""
    raw = str(env.get("WOLFEDEN_GATE0_AUDIT_LOG") or "").strip()
    if not raw:
        raw = str(env.get("WOLFEPACK_GATE0_AUDIT_LOG") or "").strip()
    if not raw:
        return DEFAULT_AUDIT_LOG_PATH
    return pathlib.Path(raw).expanduser()


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _elapsed_ms(t0: float) -> float:
    return round(max(0.0, (time.perf_counter() - t0) * 1000.0), 3)


def _audit_session_id(payload: Any, env: dict[str, str]) -> str:
    if isinstance(payload, dict):
        found = payload.get("session_id") or payload.get("sessionId")
        if found:
            return str(found)
    return str(env.get("WOLFEDEN_THREAD_ID") or env.get("CLAUDE_SESSION_ID") or "")


def _audit_role(env: dict[str, str], payload: Any) -> str:
    raw = (
        env.get("WOLFEDEN_ROLE")
        or env.get("WOLFEDEN_TIER")
        # P2-5 (wp-4y0.23 review): the scope env var carries the seat role
        # (e.g. den_lead), so audit lines log the real role.
        or env.get("WOLFEDEN_SCOPE")
        or env.get("WOLFEPACK_AGENT_ROLE")
        or (payload.get("role") if isinstance(payload, dict) else "")
        or "unknown"
    )
    return str(raw).strip().lower() or "unknown"


def _audit_tool(payload: Any) -> str:
    if isinstance(payload, dict):
        return str(payload.get("tool_name") or payload.get("toolName") or "")
    return ""


def _audit_redacted_input(payload: Any) -> Any:
    if isinstance(payload, dict):
        if "tool_input" in payload:
            return _redact_secrets(payload.get("tool_input"))
        if "toolInput" in payload:
            return _redact_secrets(payload.get("toolInput"))
        return {}
    # Malformed payload: redact a raw preview of what arrived.
    return _redact_secrets(payload)


def _decision_of(result: Any) -> str:
    """The permissionDecision of a hook result; anything else reads as deny."""
    if isinstance(result, dict):
        out = result.get("hookSpecificOutput")
        if isinstance(out, dict):
            if str(out.get("permissionDecision") or "").strip().lower() == "allow":
                return "allow"
    return "deny"


def _audit_meta(tier: Any, rule_id: Any) -> dict[str, Any]:
    """Normalize a (tier, rule_id) pair for the audit row."""
    try:
        tier_int = int(tier)
    except (TypeError, ValueError):
        tier_int = 3
    if tier_int not in (1, 2, 3):
        tier_int = 3
    rid = str(rule_id or "").strip() or "fail_closed:internal_error"
    return {"tier": tier_int, "rule_id": rid}


_TIER3_RULE_SLUGS: tuple[tuple[str, str], ...] = (
    # wp-3qi.5: Gate 0 Zone C/D + plugin RPC pipe HARD DENY for Pup roles (spec §6).
    ("zone fence", "tier3:zone_fence_violation"),
    ("untracked headless", "tier3:untracked_subagent"),
    ("standing rule #8", "tier3:untracked_subagent"),
    ("protected secret", "tier3:protected_secret"),
    ("rg/grep", "tier3:rg_ignore_bypass"),
    ("unparseable or obfuscated", "tier3:unparseable_shell"),
    ("unterminated quotes", "tier3:unparseable_shell"),
    ("malformed command substitution", "tier3:unparseable_shell"),
    ("chain operator", "tier3:unparseable_shell"),
    ("empty chain segment", "tier3:unparseable_shell"),
    ("cannot be parsed", "tier3:unparseable_shell"),
    ("backslash obfuscation", "tier3:unparseable_shell"),
    ("ops/admin", "tier3:ops_cli"),
    ("ops/cloud", "tier3:ops_cli"),
    ("gh pr merge", "tier3:gh_mutation"),
    ("gh ", "tier3:gh_mutation"),
    ("git stash", "tier3:git_stash"),
    (":4100", "tier3:wolfeden_non_get"),
    ("active worktree", "tier3:outside_worktree"),
    ("outside the project", "tier3:outside_worktree"),
    # wp-4y0.57: invalid / escape-attempting EnterWorktree & ExitWorktree input.
    ("worktree tool", "tier3:worktree_tool"),
    ("destructive", "tier3:destructive_cmd"),
    ("raw shell", "tier3:destructive_cmd"),
    ("eval/iex", "tier3:destructive_cmd"),
)


def _tier3_rule_id(reason: Any, tier3_reasons: Any = None) -> str:
    parts = [str(reason or "")]
    if isinstance(tier3_reasons, (list, tuple)):
        parts.extend(str(item or "") for item in tier3_reasons)
    haystack = " ".join(parts).lower()
    for needle, slug in _TIER3_RULE_SLUGS:
        if needle in haystack:
            return slug
    return "tier3:human_only"


def _tier1_rule_id(eval_res: dict[str, Any]) -> str:
    # wp-h9q.7: an explicit evaluator rule_id wins (e.g. tier1:autonomous_in_fence).
    explicit_rule_id = str(eval_res.get("rule_id") or "").strip()
    if explicit_rule_id:
        return explicit_rule_id
    rule_id = str(eval_res.get("matched_rule_id") or "").strip()
    if rule_id:
        return f"rule:{rule_id}"
    preset = str(eval_res.get("matched_preset") or "").strip()
    if preset:
        return f"preset:{preset}"
    return "tier1:auto_approve"


def _tier2_rule_id(reason: Any) -> str:
    if "chaining" in str(reason or "").lower():
        return "tier2:shell_chain"
    return "tier2:unapproved"


def _write_audit_entry(
    *,
    payload: Any,
    env: dict[str, str],
    decision: str,
    tier: Any,
    rule_id: Any,
    latency_ms: Any,
) -> None:
    """Append one JSONL telemetry row to the audit log.

    Fail-closed audit guarantee: every failure (directory path, permission
    error, invalid path, serialization error) is swallowed silently, so the
    audit log can never raise, flip a decision, or change the exit code.
    """
    try:
        meta = _audit_meta(tier, rule_id)
        try:
            latency = round(max(0.0, float(latency_ms)), 3)
        except (TypeError, ValueError):
            latency = 0.0
        row = {
            "ts": _utc_now_iso(),
            "session_id": _audit_session_id(payload, env),
            "role": _audit_role(env, payload),
            "tool": _audit_tool(payload),
            "redacted_input": _audit_redacted_input(payload),
            "decision": "allow" if str(decision or "").strip().lower() == "allow" else "deny",
            "tier": meta["tier"],
            "rule_id": meta["rule_id"],
            "latency_ms": latency,
        }
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        path = _resolve_audit_log_path(env)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="") as handle:
            handle.write(line)
    except BaseException:
        # Best-effort telemetry: never propagate, never flip deny -> allow.
        return


# --------------------------------------------------------------------------
# wp-8zf.6: read-bloat guardrail nudge (ALLOW verdicts only, never a deny)
# --------------------------------------------------------------------------

#: Single-file read tools the guardrail counts (glob/grep/list_dir excluded:
#: they do not pull file contents into context the way a raw read does).
_READ_BLOAT_TOOLS = frozenset({"read", "read_file"})


def _read_bloat_env_path(env: dict[str, str], key: str) -> pathlib.Path | None:
    """Resolve an optional read-bloat path override from the effective env."""
    raw = str(env.get(key) or "").strip()
    if not raw:
        return None
    try:
        return pathlib.Path(raw).expanduser()
    except (OSError, ValueError):
        return None


def _attach_read_bloat_nudge(
    payload: Any,
    result: dict[str, Any],
    *,
    env: dict[str, str],
    cwd: str | None,
) -> None:
    """Attach the non-blocking read-bloat nudge to an ALLOW verdict (wp-8zf.6).

    Shell tools record ``source-index.py`` invocations per session; read tools
    count raw reads of large (>400-line) un-indexed code files and, past the
    threshold, add ``hookSpecificOutput.additionalContext`` naming the exact
    ``python scripts/source-index.py <path>`` command to run. Pure
    telemetry/UX: ``permissionDecision`` is never touched, and every failure
    is swallowed so the guardrail can neither crash Gate 0 nor flip a deny.
    """
    if _read_bloat_guard is None:
        return
    try:
        if not isinstance(payload, dict):
            return
        raw_tool = payload.get("tool_name")
        if raw_tool is None:
            raw_tool = payload.get("toolName")
        low_tool = str(raw_tool or "").strip().lower()
        if not low_tool:
            return
        raw_input = payload.get("tool_input")
        if raw_input is None:
            raw_input = payload.get("toolInput")
        tool_input = raw_input if isinstance(raw_input, dict) else {}

        session_key = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
        if not session_key:
            session_key = str(
                env.get("WOLFEDEN_THREAD_ID") or env.get("WOLFEPACK_RUN_ID") or ""
            ).strip()
        if not session_key:
            return  # nothing to key the per-session state on: skip silently

        call_cwd = str(cwd).strip() if cwd is not None and str(cwd).strip() else None
        if call_cwd is None:
            payload_cwd = payload.get("cwd")
            if isinstance(payload_cwd, str) and payload_cwd.strip():
                call_cwd = payload_cwd.strip()

        state_dir = _read_bloat_env_path(env, "WOLFEPACK_READ_BLOAT_STATE_DIR")
        if low_tool in _SHELL_TOOLS:
            command = str(tool_input.get("command") or "")
            if command.strip():
                _read_bloat_guard.record_source_index_call(
                    command,
                    session_key=session_key,
                    cwd=call_cwd,
                    state_dir=state_dir,
                )
        elif low_tool in _READ_BLOAT_TOOLS:
            nudge = _read_bloat_guard.evaluate_read_bloat(
                low_tool,
                tool_input,
                session_key=session_key,
                cwd=call_cwd,
                state_dir=state_dir,
                telemetry_path=_read_bloat_env_path(env, "WOLFEPACK_READ_BLOAT_LOG"),
            )
            if isinstance(nudge, dict):
                text = str(nudge.get("nudge") or "").strip()
                out = result.get("hookSpecificOutput")
                if text and isinstance(out, dict):
                    out["additionalContext"] = text
    except Exception:
        # Telemetry/UX only: never propagate into the Gate-0 verdict path.
        return


def _attach_skill_nudge(
    payload: Any,
    result: dict[str, Any],
    *,
    env: dict[str, str],
) -> None:
    """Attach the non-blocking beads-tasks Bead-ref nudge to an ALLOW verdict (wp-36c.4).

    Shell commands that run ``git commit`` / ``gh pr create`` without a Bead ID
    (``wp-36c.4``-style) or a ``Bead:`` marker in their message get a
    once-per-``(session, kind)`` ``hookSpecificOutput.additionalContext`` hint
    pointing at ``skills/beads-tasks/SKILL.md`` (helper module
    ``hooks/skill_nudge.py``; state under ``WOLFEPACK_SKILL_NUDGE_STATE_DIR``).
    When ``additionalContext`` already carries a nudge, this appends with a
    newline instead of replacing it. Pure telemetry/UX: ``permissionDecision``
    is never touched, and every failure is swallowed so the nudge can neither
    crash Gate 0 nor flip a deny.
    """
    if _skill_nudge is None:
        return
    try:
        if not isinstance(payload, dict):
            return
        raw_tool = payload.get("tool_name")
        if raw_tool is None:
            raw_tool = payload.get("toolName")
        tool_name = str(raw_tool or "").strip()
        if not tool_name:
            return
        raw_input = payload.get("tool_input")
        if raw_input is None:
            raw_input = payload.get("toolInput")
        tool_input = raw_input if isinstance(raw_input, dict) else {}

        session_key = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
        if not session_key:
            session_key = str(
                env.get("WOLFEDEN_THREAD_ID") or env.get("WOLFEPACK_RUN_ID") or ""
            ).strip()
        if not session_key:
            return  # nothing to key the per-session state on: skip silently

        nudge = _skill_nudge.evaluate_bead_ref_nudge(
            tool_name,
            tool_input,
            session_key=session_key,
            env=env,
        )
        if not isinstance(nudge, dict):
            return
        text = str(nudge.get("nudge") or "").strip()
        if not text:
            return
        out = result.get("hookSpecificOutput")
        if not isinstance(out, dict):
            return
        existing = out.get("additionalContext")
        if isinstance(existing, str) and existing.strip():
            out["additionalContext"] = f"{existing.rstrip()}\n{text}"
        else:
            out["additionalContext"] = text
    except Exception:
        # Telemetry/UX only: never propagate into the Gate-0 verdict path.
        return


def _evaluate_core(
    payload: Any,
    *,
    env: dict[str, str],
    cwd: str | None = None,
    project_id: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    projects_dir: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate the payload; return (hook result, audit meta {"tier", "rule_id"}).

    The audit meta feeds the single H8 JSONL telemetry row written by
    ``evaluate_hook_payload`` — nothing here writes the log itself.
    """
    if _permissions is None:
        return (
            _deny(f"permissions module unavailable: {_IMPORT_ERROR or 'import failed'}"),
            _audit_meta(3, "fail_closed:permissions_unavailable"),
        )

    if not isinstance(payload, dict):
        return (
            _deny("malformed or empty hook stdin JSON"),
            _audit_meta(3, "fail_closed:malformed_stdin"),
        )

    raw_tool_val = payload.get("tool_name")
    if raw_tool_val is None:
        raw_tool_val = payload.get("toolName")
    if not isinstance(raw_tool_val, str) or not raw_tool_val.strip():
        return _deny("missing or empty tool_name"), _audit_meta(3, "fail_closed:missing_tool")
    raw_tool = raw_tool_val.strip()
    low_tool = raw_tool.lower()

    # wp-h9q.7: untracked headless subagent tools are Tier 3 (Standing Rule #8) in
    # both Gate 0 modes — intercepted before the unknown-tool deny.
    if low_tool in _UNTRACKED_SUBAGENT_TOOLS:
        return (
            _deny(f"untracked headless subagent tool '{raw_tool}' requires human approval (Standing Rule #8)"),
            _audit_meta(3, "tier3:untracked_subagent"),
        )

    if not _is_recognized_tool(raw_tool):
        return _deny(f"unrecognized tool '{raw_tool}'"), _audit_meta(3, "fail_closed:unknown_tool")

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
        return _deny("tool_input must be a JSON object"), _audit_meta(3, "fail_closed:invalid_tool_input")

    caller_role = _resolve_caller_role(env)
    # wp-4y0.24: only an Alpha session carries WOLFEDEN_SELF_INIT, and only an
    # exact "1" counts. The flag loosens exactly one Gate-0 verdict (POST
    # /api/alphas, exact path, strict per-CLI flag allow-lists) and is
    # re-checked role-side in permissions; every other :4100 route keeps its
    # wp-4y0.23 verdict.
    self_init_flag = (
        caller_role == "alpha"
        and str(env.get("WOLFEDEN_SELF_INIT") or "").strip() == "1"
    )

    # wp-3qi.5: Zone C/D + plugin RPC pipe HARD DENY for Pup roles (spec §6).
    # Evaluated BEFORE the project policy loads so even an unbound Pup session
    # fails closed; the permissions layer re-checks for direct callers.
    if caller_role in _PUP_ROLES:
        if _zone_fence is None:
            _zf_reason = "Zone fence helper unavailable; Pup Zone C/D access fails closed"
            return _deny(_zf_reason), _audit_meta(3, "tier3:zone_fence_violation")
        _zf_cwd = None
        if cwd is not None and str(cwd).strip():
            _zf_cwd = str(cwd).strip()
        elif isinstance(payload.get("cwd"), str) and payload.get("cwd").strip():
            _zf_cwd = payload["cwd"].strip()
        _zf_denial = _zone_fence.pup_zone_denial(
            raw_tool, tool_input, caller_role=caller_role, cwd=_zf_cwd, env=env
        )
        if _zf_denial:
            return _deny(_zf_denial), _audit_meta(3, "tier3:zone_fence_violation")

    project, resolved_pdir, policy_err = _load_policy(
        env=env,
        project_id=project_id,
        policy_path=policy_path,
        projects_dir=projects_dir,
    )
    if project is None:
        policy_reason = str(policy_err or "missing or unreadable project policy")
        is_invalid_pid = "invalid" in policy_reason.lower()
        if not is_invalid_pid:
            payload_cwd_fb = payload.get("cwd")
            fb_cwd = (
                str(cwd).strip()
                if cwd is not None and str(cwd).strip()
                else (str(payload_cwd_fb).strip() if isinstance(payload_cwd_fb, str) and payload_cwd_fb.strip() else None)
            )
            # Unbound-session fallbacks (wp-4y0.23 / wp-4y0.24): shell commands
            # from an Alpha / Den Lead (P2-4: "cmd" is not a recognized tool
            # here) and the safe built-in orchestration tools (Sirius /init:
            # AskUserQuestion for any caller, ListAgents / SendMessage for
            # alpha and den_lead only) go through the same evaluator. Role
            # gating and the Tier-3 scan happen inside it, so anything that is
            # not Tier 1 falls through to the fail-closed deny below.
            if low_tool in _SAFE_BUILTIN_ORCH_TOOLS or (
                caller_role in ("alpha", "den_lead") and low_tool in ("bash", "powershell")
            ):
                eval_fb = _permissions.evaluate_project_permission(
                    None,
                    raw_tool,
                    tool_input,
                    cwd=fb_cwd,
                    projects_dir=resolved_pdir,
                    caller_role=caller_role,
                    self_init=self_init_flag,
                )
                if isinstance(eval_fb, dict) and (eval_fb.get("tier") == 1 or eval_fb.get("decision") == "auto_approve"):
                    return _allow(str(eval_fb.get("reason") or "Tier 1 auto-approved")), _audit_meta(1, _tier1_rule_id(eval_fb))
                if isinstance(eval_fb, dict) and (eval_fb.get("tier") == 3 or eval_fb.get("decision") == "human_only"):
                    r3 = str(eval_fb.get("reason") or "Tier 3 human-only action denied")
                    return _deny(r3), _audit_meta(3, _tier3_rule_id(r3, eval_fb.get("tier3_reasons")))
            # wp-4y0.24: an unbound Alpha / Den Lead may READ (never write)
            # strictly inside the shared skills / memory locations; every
            # extracted target must sit inside one of them, and protected
            # secret targets stay excluded inside the helper.
            if caller_role in ("alpha", "den_lead") and low_tool in _READ_FILE_TOOLS:
                shared_targets = _extract_target_paths(tool_input)
                if shared_targets and all(
                    _permissions.is_read_only_shared_skills_or_memory_target(t, cwd=fb_cwd)
                    for t in shared_targets
                ):
                    return (
                        _allow("read-only shared skills/memory path"),
                        _audit_meta(1, "tier1:read_only_shared_skills_memory"),
                    )
        policy_rule = "fail_closed:invalid_project_id" if is_invalid_pid else "fail_closed:missing_policy"
        return _deny(policy_reason), _audit_meta(3, policy_rule)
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
                return (
                    _deny(f"missing target path for tool '{raw_tool}'"),
                    _audit_meta(3, "fail_closed:missing_path"),
                )
            if call_cwd:
                target_paths = [call_cwd]
            else:
                return (
                    _deny(f"missing target path and cwd for tool '{raw_tool}'"),
                    _audit_meta(3, "fail_closed:missing_path"),
                )

    eval_res = _permissions.evaluate_project_permission(
        project,
        raw_tool,
        tool_input,
        cwd=call_cwd,
        projects_dir=resolved_pdir,
        caller_role=caller_role,
        self_init=self_init_flag,
    )
    if not isinstance(eval_res, dict):
        return (
            _deny("unexpected non-dict evaluator result"),
            _audit_meta(3, "fail_closed:internal_error"),
        )

    tier = eval_res.get("tier")
    decision = str(eval_res.get("decision") or "").strip()
    reason = str(eval_res.get("reason") or "").strip()

    if tier == 3 or decision == "human_only":
        # wp-h9q.7: autonomous in-fence violations fail closed with their own slug.
        if eval_res.get("fence_violation") is True or str(eval_res.get("rule_id") or "").strip() == "fail_closed:fence_violation":
            return (
                _deny(reason or "Tier 3 human-only action denied"),
                _audit_meta(3, "fail_closed:fence_violation"),
            )
        return (
            _deny(reason or "Tier 3 human-only action denied"),
            _audit_meta(3, _tier3_rule_id(reason, eval_res.get("tier3_reasons"))),
        )

    if tier == 1 or decision == "auto_approve":
        if is_file_tool:
            ok, fence_reason = _check_all_paths_in_fence(
                project, target_paths, is_write=is_write_tool, cwd=call_cwd
            )
            if not ok:
                return _deny(fence_reason), _audit_meta(3, "fail_closed:fence_violation")
        return _allow(reason or "Tier 1 auto-approved"), _audit_meta(1, _tier1_rule_id(eval_res))

    if tier == 2 or decision == "delegate":
        if is_file_tool:
            ok, fence_reason = _check_all_paths_in_fence(
                project, target_paths, is_write=is_write_tool, cwd=call_cwd
            )
            if not ok:
                return _deny(fence_reason), _audit_meta(3, "fail_closed:fence_violation")
            return _allow("safe in-fence file access"), _audit_meta(2, "in_fence_file")
        return (
            _deny(reason or f"Tier 2 action denied for tool '{raw_tool}'"),
            _audit_meta(2, _tier2_rule_id(reason)),
        )

    return (
        _deny(f"unexpected evaluator decision '{decision or tier}'"),
        _audit_meta(3, "fail_closed:internal_error"),
    )


def evaluate_hook_payload(
    payload: Any,
    *,
    cwd: str | None = None,
    project_id: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    projects_dir: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    emit_audit: bool = True,
) -> dict[str, Any]:
    """Evaluate a PreToolUse hook payload with strict fail-closed timeout and error guards.

    Appends exactly one H8 JSONL telemetry row per call (unless
    ``emit_audit`` is False); the row write is best-effort and never changes
    the returned decision.
    """
    t0 = time.perf_counter()
    eff_env = dict(os.environ) if env is None else dict(env)
    timeout_s = _parse_timeout_s(timeout, eff_env)

    outcome: list[tuple[dict[str, Any], dict[str, Any]]] = []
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

    result: dict[str, Any]
    meta: dict[str, Any]
    try:
        worker = threading.Thread(target=_runner, daemon=True)
        worker.start()
        worker.join(timeout_s)
        if worker.is_alive():
            result = _deny("hook evaluation timed out")
            meta = _audit_meta(3, "fail_closed:timeout")
        elif error_box:
            result = _deny(f"internal evaluation error: {error_box[0]}")
            meta = _audit_meta(3, "fail_closed:internal_error")
        elif (
            not outcome
            or not isinstance(outcome[0], tuple)
            or len(outcome[0]) != 2
            or not isinstance(outcome[0][0], dict)
        ):
            result = _deny("hook evaluation produced no decision")
            meta = _audit_meta(3, "fail_closed:internal_error")
        else:
            result = outcome[0][0]
            meta = (
                outcome[0][1]
                if isinstance(outcome[0][1], dict)
                else _audit_meta(3, "fail_closed:internal_error")
            )
    except Exception as exc:
        result = _deny(f"internal evaluation error: {exc}")
        meta = _audit_meta(3, "fail_closed:internal_error")

    if emit_audit:
        _write_audit_entry(
            payload=payload,
            env=eff_env,
            decision=_decision_of(result),
            tier=meta.get("tier", 3),
            rule_id=meta.get("rule_id", ""),
            latency_ms=_elapsed_ms(t0),
        )

    # wp-8zf.6: read-bloat guardrail nudge on ALLOW verdicts only; a deny is
    # returned untouched and the nudge can never change any decision.
    if _decision_of(result) == "allow":
        _attach_read_bloat_nudge(payload, result, env=eff_env, cwd=cwd)
        # wp-36c.4: Layer-1 beads-tasks Bead-ref nudge on ALLOW verdicts only
        # (git commit / gh pr create without a Bead ID); a deny is returned
        # untouched and the nudge can never change any decision.
        _attach_skill_nudge(payload, result, env=eff_env)

    return result


def _read_stdin_text() -> str:
    stdin = sys.stdin
    buf = getattr(stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return stdin.read()


def _emit(result: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def _malformed_stdin_result(payload: Any, env: dict[str, str], t0: float) -> int:
    """Emit the deny for stdin that never parsed as a dict, plus its one audit row."""
    _write_audit_entry(
        payload=payload,
        env=env,
        decision="deny",
        tier=3,
        rule_id="fail_closed:malformed_stdin",
        latency_ms=_elapsed_ms(t0),
    )
    _emit(_deny("malformed or empty hook stdin JSON"))
    return 0


def main() -> int:
    t0 = time.perf_counter()
    env = dict(os.environ)
    payload: Any = None
    audited = False
    try:
        raw = _read_stdin_text()
        if not raw or not raw.strip():
            # Set before the helper so a later _emit failure cannot log twice.
            audited = True
            return _malformed_stdin_result(None, env, t0)
        try:
            payload = json.loads(raw)
        except ValueError:
            audited = True
            return _malformed_stdin_result(None, env, t0)
        if not isinstance(payload, dict):
            audited = True
            return _malformed_stdin_result(payload, env, t0)
        result = evaluate_hook_payload(payload)
        # evaluate_hook_payload already wrote the single JSONL row.
        audited = True
        _emit(result)
        return 0
    except SystemExit:
        raise
    except BaseException as exc:
        if not audited:
            _write_audit_entry(
                payload=payload,
                env=env,
                decision="deny",
                tier=3,
                rule_id="fail_closed:internal_error",
                latency_ms=_elapsed_ms(t0),
            )
        try:
            _emit(_deny(f"unexpected hook error: {exc}"))
        except BaseException:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
