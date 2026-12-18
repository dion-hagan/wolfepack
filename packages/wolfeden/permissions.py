"""WolfeDen permissions store, validation, merged worker settings, and refusal suggestions.

Stdlib-only module managing sanitized read/write access to:
  - Claude user settings: ~/.claude/settings.json
  - Claude project local settings: <cwd>/.claude/settings.local.json
  - Antigravity CLI user settings: ~/.gemini/antigravity-cli/settings.json

Never exposes `env`, `apiKeyHelper`, `hooks`, or secret fields in snapshots, never clobbers
unrelated or corrupted settings JSON files, and enforces protected `.env` / `staging.env`
deny guardrails.
"""

import hashlib
import json
import os
import pathlib
import re
import shlex
import tempfile
import threading
import unicodedata
import urllib.parse

CLAUDE_USER_SETTINGS_PATH = pathlib.Path.home() / ".claude" / "settings.json"
AGY_USER_SETTINGS_PATH = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "settings.json"

PROTECTED_DENY_PATTERNS = ("Read(//**/.env)", "Read(//**/staging.env)")
VALID_SCOPES = ("user", "project")
VALID_TARGETS = ("claude", "agy")

ALLOWED_PERMISSION_MODES = ("acceptEdits", "auto", "plan", "manual", "dontAsk", "default")
CLAUDE_CLI_PERMISSION_MODES = ("acceptEdits", "auto", "plan", "manual", "dontAsk")

MAX_RULE_LEN = 500
MAX_DIR_LEN = 400

_PERMISSIONS_LOCK = threading.RLock()

# Matches .env, staging.env, *.env, .env.local, etc. inside paths, rules, or commands,
# without false-positiving on normal files like environment.py or test_env_vars.py.
_ENV_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>])(?:[^\s/\\*(\"',=:;|&<>()]*\.env(?:\.[A-Za-z0-9_.-]+)?|\*\.env)(?:$|[/\\*)\"'\s,;:|&<>=])",
    re.IGNORECASE,
)

# Matches wildcard/glob obfuscations targeting .env files (e.g. *env*, .en?, .e*v, *.env*).
_ENV_GLOB_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>])(?:\*+\.?env\*?|\.?env\*+|\.(?:e\*+v|e\?v|en[?*]|e[?*]+|\*+v|\?nv|\?n\?))(?:$|[/\\*)\"'\s,;:|&<>=\.])",
    re.IGNORECASE,
)

# Matches well-known credential / private-key filenames as whole path segments.
_CREDENTIAL_SECRET_RE = re.compile(
    r"(?:^|[/\\*(\"'\s,=:;|&<>])(?:\.?credentials(?:\.json)?|secrets\.json|\.netrc|\.npmrc|id_rsa|id_ed25519|[^\s/\\*(\"',=:;|&<>()]+\.(?:pem|p12|pfx))(?:$|[/\\*)\"'\s,;:|&<>=])",
    re.IGNORECASE,
)

# Shell metacharacters that must never appear in --add-dir paths (cmd.exe / PowerShell / POSIX).
_UNSAFE_DIR_CHARS = frozenset('&|<>^%!"\'\u2018\u2019\u201a\u201b`;$()')

# Sensitive credential / config directories blocked from additionalDirectories and scope=project cwd.
_SENSITIVE_DIR_NAMES = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".claude", ".gemini"})

# Blanket wildcards and bare tool names that should never be added as allow rules.
_BLANKET_WILDCARD_RE = re.compile(
    r"^(?:\*+|(?:Bash|PowerShell|Read|Edit|Write|Glob|Grep|MultiEdit|NotebookEdit|Skill|"
    r"command|run_command|read_file|write_file|edit_file|list_dir|find_by_name|grep_search)"
    r"(?:\s*\(\s*[/*?:\\\s]*\))?)$",
    re.IGNORECASE,
)

# Matches file-tool rules wrapping a root or global wildcard path (e.g. Read(**), Read(//**), Read(C:/**)).
_FILE_TOOL_CALL_RE = re.compile(
    r"^(?:Read|Edit|Write|Glob|Grep|MultiEdit|NotebookEdit|read_file|write_file|edit_file|list_dir|find_by_name|grep_search)\s*\((.*)\)$",
    re.IGNORECASE,
)
_SKILL_TOOL_CALL_RE = re.compile(r"^Skill\s*\((.*)\)$", re.IGNORECASE)
_ROOT_FILE_GLOB_RE = re.compile(
    r"^(?:~|/+|(?://)?[A-Za-z]:[/\\]*|//[A-Za-z]/+)?(?:\*+|[/\\]\*+)?[/\\]*$"
)

# Claude / harness tool-permission refusal phrasing (deliberately excludes generic OS/SSH/Python errors).
_DENIAL_PHRASES = (
    "requested permissions",
    "haven't granted",
    "hasn't granted",
    "outside of the allowed",
    "not in the allowed directories",
    "blocked by permission",
    "denied by permission",
    "permission to use",
    "tool permission",
    "user rejected",
    "user doesn't want to proceed",
    "waiting for permission",
    "auto-denied",
    "permission rule",
)

_OS_ERROR_INDICATORS = (
    "traceback (most recent call last)",
    "permissionerror",
    "[errno 13]",
    "(publickey)",
    "eacces",
    "cannot remove",
    "access is denied",
)

_FILE_TOOL_CANONICAL = {
    "read": "Read",
    "read_file": "Read",
    "edit": "Edit",
    "edit_file": "Edit",
    "multiedit": "Edit",
    "notebookedit": "Edit",
    "write": "Write",
    "write_file": "Write",
    "glob": "Glob",
    "find_by_name": "Glob",
    "grep": "Grep",
    "grep_search": "Grep",
    "list_dir": "Read",
}

_SHELL_TOOLS = {"bash", "powershell", "run_command"}

_UNSAFE_SHELL_META_RE = re.compile(r"[`<>]|\$\(|<\(|>\(|\r|\n")
_BENIGN_REDIRECT_RE = re.compile(r"(?:^|\s)(?:2?>\s*(?:/dev/null|nul)|2>&1)(?=\s|$)", re.IGNORECASE)
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:@/+\\-]+$")
_WIN_EXPLICIT_PATH_RE = re.compile(r"^(?:[A-Za-z]:\\|\.\.?\\)")
_EXE_SUFFIX_RE = re.compile(r"\.(?:exe|cmd|bat|com|ps1)$", re.IGNORECASE)
_SAFE_SUBCMD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
_SAFE_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]{0,79}[A-Za-z0-9])?$")
_SKILL_MSG_RE = re.compile(
    r"(?:execute|run|use|invoke)\s+skill\s*:\s*(\S+)",
    re.IGNORECASE,
)
_RAW_SHELL_EXES = {
    "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh",
    "cmd", "powershell", "pwsh", "wsl",
    "source", ".", "eval", "exec", "iex", "invoke-expression",
}
_DESTRUCTIVE_CHAIN_EXES = {
    "rm", "rmdir", "rd", "ri", "del", "erase", "format", "mkfs", "dd",
    "sudo", "su", "doas", "pkexec", "runas", "chmod", "chown", "icacls", "takeown",
    "shutdown", "reboot", "diskpart", "reg", "taskkill", "stop-process",
    "remove-item", "clear-disk",
}
_CHAIN_WRAPPER_EXES = {
    "env", "command", "builtin", "nohup", "nice", "timeout", "xargs", "stdbuf", "time",
}
_CHAIN_PRELUDE_EXES = {"cd", "pushd"}
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:[/\\][^\s\"'`<>|*?,\)]+)")
_POSIX_PATH_RE = re.compile(r"(?:(?<=[\s\"'`(])|^)(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+)")
_BACKTICK_CMD_RE = re.compile(r"`([^`\r\n]{2,200})`")

# ANSI escape sequences (7-bit/8-bit OSC & CSI, 3-byte intermediate ESC, and residual ESC/C1).
_ANSI_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)", re.DOTALL)
_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b(?:[ -/]+[0-~]|[@-Z\\-_]|[0-?])?|\x9b|\x9d|\x9c")


def strip_ansi(text) -> str:
    """Remove 7-bit/8-bit ANSI CSI, OSC, intermediate ESC, and residual control sequences from text."""
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if "\x1b" not in s and "\x9b" not in s and "\x9d" not in s:
        return s
    s = _ANSI_OSC_RE.sub("", s)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_ESC_RE.sub("", s)
    return s


def normalize_claude_cli_permission_mode(mode) -> str:
    """Map API permission modes onto valid Claude CLI 2.1.x --permission-mode values."""
    cleaned = str(mode or "acceptEdits").strip()
    if not cleaned or cleaned == "default":
        return "acceptEdits"
    if cleaned in CLAUDE_CLI_PERMISSION_MODES:
        return cleaned
    return "acceptEdits"


def _has_control_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (
            code < 32
            or code == 127
            or (0x80 <= code <= 0x9F)
            or code in (0x2028, 0x2029)
            or unicodedata.category(ch) == "Cf"
        ):
            return True
    return False


def _strip_format_chars(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _dir_dedupe_key(path_str: str) -> str:
    norm = str(path_str or "").replace("\\", "/").rstrip("/")
    return norm.lower() if os.name == "nt" else norm


def _is_filesystem_root(path_obj: pathlib.Path) -> bool:
    try:
        return path_obj == path_obj.parent
    except OSError:
        return True


def _is_sensitive_directory(path_obj: pathlib.Path) -> bool:
    """Return True if path_obj is a filesystem root, Path.home(), or sensitive credential dir/descendant.

    Legitimate repo worktrees under `<repo>/.claude/worktrees/<name>` (and their descendants)
    are allowed, while `~/.claude` (and all its descendants) and `<repo>/.claude` itself remain blocked.
    """
    try:
        resolved = path_obj.resolve()
    except OSError:
        return True
    if _is_filesystem_root(resolved):
        return True
    try:
        home_resolved = pathlib.Path.home().resolve()
        if resolved == home_resolved:
            return True
        home_claude = home_resolved / ".claude"
        if resolved == home_claude or home_claude in resolved.parents:
            return True
    except (OSError, RuntimeError):
        return True
    parts = [p.lower() for p in resolved.parts]
    for i, part in enumerate(parts):
        if part not in _SENSITIVE_DIR_NAMES:
            continue
        if (
            part == ".claude"
            and i >= 2
            and i + 2 < len(parts)
            and parts[i + 1] == "worktrees"
            and parts[i + 2]
            and parts[i + 2] not in _SENSITIVE_DIR_NAMES
        ):
            continue
        return True
    return False


def _is_blanket_or_root_rule(cleaned: str) -> bool:
    if _BLANKET_WILDCARD_RE.match(cleaned):
        return True
    m_file = _FILE_TOOL_CALL_RE.match(cleaned)
    if m_file:
        inner = m_file.group(1).strip()
        if not inner:
            return True
        norm_inner = inner.replace("\\", "/")
        if _ROOT_FILE_GLOB_RE.match(norm_inner):
            return True
    m_skill = _SKILL_TOOL_CALL_RE.match(cleaned)
    if m_skill:
        inner = m_skill.group(1).strip()
        if (
            not inner
            or ".." in inner
            or "*" in inner
            or "?" in inner
            or not _SAFE_SKILL_NAME_RE.match(inner)
        ):
            return True
    return False


def is_protected_secret_target(text) -> bool:
    """Return True if text references .env, staging.env, *.env, env globs, or known credential files."""
    if not isinstance(text, str) or not text.strip():
        return False
    cleaned = _strip_format_chars(text)
    return bool(
        _ENV_SECRET_RE.search(cleaned)
        or _ENV_GLOB_SECRET_RE.search(cleaned)
        or _CREDENTIAL_SECRET_RE.search(cleaned)
    )


def validate_rule(rule, *, allow_protected: bool = False) -> str:
    """Validate and normalize a single allow-rule string."""
    if not isinstance(rule, str):
        raise ValueError("rule must be a string")
    if _has_control_chars(rule):
        raise ValueError("rule must not contain control characters or newlines")
    cleaned = rule.strip()
    if not cleaned:
        raise ValueError("rule must not be empty")
    if len(cleaned) > MAX_RULE_LEN:
        raise ValueError(f"rule exceeds maximum length of {MAX_RULE_LEN} characters")
    if cleaned.startswith("-"):
        raise ValueError("rule must not start with '-'")
    if not allow_protected:
        if _is_blanket_or_root_rule(cleaned):
            raise ValueError("blanket wildcard rules are not allowed")
        if is_protected_secret_target(cleaned):
            raise ValueError("rules targeting .env or protected secret files are not allowed")
    return cleaned


def validate_directory(directory, *, must_exist: bool = True) -> str:
    """Validate and normalize an additional directory path to forward slashes."""
    if not isinstance(directory, str):
        raise ValueError("directory must be a string")
    if _has_control_chars(directory):
        raise ValueError("directory must not contain control characters or newlines")
    cleaned = directory.strip()
    if not cleaned:
        raise ValueError("directory must not be empty")
    if len(cleaned) > MAX_DIR_LEN:
        raise ValueError(f"directory exceeds maximum length of {MAX_DIR_LEN} characters")
    if cleaned.startswith("-"):
        raise ValueError("directory must not start with '-'")
    if must_exist and any(ch in _UNSAFE_DIR_CHARS for ch in cleaned):
        raise ValueError("directory path contains unsafe shell characters")
    try:
        p = pathlib.Path(cleaned).expanduser()
        resolved = p.resolve() if must_exist else pathlib.Path(os.path.normpath(str(p)))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid directory path: {exc}") from exc
    if must_exist:
        if not resolved.exists() or not resolved.is_dir():
            raise ValueError("directory does not exist")
        if _is_filesystem_root(resolved):
            raise ValueError("filesystem root directory cannot be added")
        if _is_sensitive_directory(resolved):
            raise ValueError("home or sensitive credential directories cannot be added")
    norm = str(resolved).replace("\\", "/").rstrip("/")
    if not norm:
        raise ValueError("invalid directory path")
    if must_exist:
        if any(ch in _UNSAFE_DIR_CHARS for ch in norm):
            raise ValueError("directory path contains unsafe shell characters")
        if is_protected_secret_target(norm):
            raise ValueError("protected secret paths are not allowed")
    return norm


def _resolve_scope_and_paths(scope="user", cwd=None, user_path=None, agy_path=None):
    scope_clean = str(scope if scope is not None else "user").strip().lower() or "user"
    if scope_clean not in VALID_SCOPES:
        raise ValueError("invalid scope; expected 'user' or 'project'")

    resolved_cwd = ""
    if cwd is not None and str(cwd).strip() != "":
        if not isinstance(cwd, str) or _has_control_chars(cwd):
            raise ValueError("invalid cwd")
        cwd_clean = cwd.strip()
        if cwd_clean.startswith("-") or len(cwd_clean) > MAX_DIR_LEN:
            raise ValueError("invalid cwd")
        try:
            cwd_path = pathlib.Path(cwd_clean).expanduser().resolve()
        except (OSError, ValueError) as exc:
            if scope_clean == "project":
                raise ValueError(f"invalid cwd: {exc}") from exc
            cwd_path = None
        if cwd_path is not None and cwd_path.exists() and cwd_path.is_dir():
            if scope_clean == "project" and _is_sensitive_directory(cwd_path):
                raise ValueError("cwd cannot be a filesystem root, home directory, or sensitive credential directory")
            resolved_cwd = str(cwd_path)
        elif scope_clean == "project":
            raise ValueError("cwd must be an existing directory")

    if scope_clean == "project":
        if not resolved_cwd:
            raise ValueError("cwd is required when scope is 'project'")
        claude_path = pathlib.Path(resolved_cwd) / ".claude" / "settings.local.json"
    else:
        claude_path = pathlib.Path(user_path) if user_path is not None else CLAUDE_USER_SETTINGS_PATH

    agy_settings_path = pathlib.Path(agy_path) if agy_path is not None else AGY_USER_SETTINGS_PATH
    return scope_clean, resolved_cwd, claude_path, agy_settings_path


def _read_json_dict(path: pathlib.Path) -> tuple[dict, bool]:
    """Read a JSON object from disk strictly; raise ValueError on corrupted JSON."""
    if not path.exists():
        return {}, False
    if path.is_dir():
        raise ValueError(f"settings path is a directory: {path}")
    raw = path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"corrupted settings JSON at {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"corrupted settings JSON at {path}: top-level value must be an object")
    return parsed, True


def _read_json_dict_safe(path: pathlib.Path) -> tuple[dict, bool]:
    """Read a JSON object tolerantly for non-mutating worker startup paths."""
    try:
        return _read_json_dict(path)
    except (OSError, ValueError):
        return {}, False


def _atomic_write_json(target: pathlib.Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_string_list(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


def _extract_permissions_lists(data: dict) -> tuple[list[str], list[str], list[str]]:
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        return [], [], []
    return (
        _extract_string_list(perms.get("allow")),
        _extract_string_list(perms.get("deny")),
        _extract_string_list(perms.get("additionalDirectories")),
    )


def _ensure_permissions_dict(data: dict, path: pathlib.Path) -> dict:
    if "permissions" not in data:
        data["permissions"] = {}
    perms = data["permissions"]
    if not isinstance(perms, dict):
        raise ValueError(f"corrupted settings JSON at {path}: 'permissions' must be an object")
    return perms


def get_permissions_snapshot(scope="user", cwd=None, user_path=None, agy_path=None) -> dict:
    """Return a sanitized permissions snapshot (never includes env/hooks/secrets)."""
    scope_clean, resolved_cwd, claude_path, agy_settings_path = _resolve_scope_and_paths(
        scope=scope, cwd=cwd, user_path=user_path, agy_path=agy_path
    )
    with _PERMISSIONS_LOCK:
        claude_data, claude_exists = _read_json_dict(claude_path)
        allow, deny, add_dirs = _extract_permissions_lists(claude_data)
        agy_data, agy_exists = _read_json_dict_safe(agy_settings_path)
        agy_allow, agy_deny, _ = _extract_permissions_lists(agy_data)

    return {
        "ok": True,
        "scope": scope_clean,
        "cwd": resolved_cwd,
        "settings_path": str(claude_path),
        "exists": claude_exists,
        "allow": allow,
        "deny": deny,
        "additional_directories": add_dirs,
        "protected_deny": list(PROTECTED_DENY_PATTERNS),
        "agy": {
            "settings_path": str(agy_settings_path),
            "exists": agy_exists,
            "allow": agy_allow,
            "deny": agy_deny,
        },
    }


def _parse_optional_field(val, field_name: str):
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string")
    if _has_control_chars(val):
        raise ValueError(f"{field_name} must not contain control characters or newlines")
    cleaned = val.strip()
    return cleaned if cleaned else None


def add_permission(
    scope="user",
    cwd=None,
    target="claude",
    rule=None,
    directory=None,
    user_path=None,
    agy_path=None,
) -> dict:
    """Atomically add a rule and/or additional directory while preserving all unrelated keys."""
    target_clean = str(target if target is not None else "claude").strip().lower() or "claude"
    if target_clean not in VALID_TARGETS:
        raise ValueError("invalid target; expected 'claude' or 'agy'")

    scope_clean, resolved_cwd, claude_path, agy_settings_path = _resolve_scope_and_paths(
        scope=scope, cwd=cwd, user_path=user_path, agy_path=agy_path
    )

    raw_rule = _parse_optional_field(rule, "rule")
    raw_dir = _parse_optional_field(directory, "directory")
    if raw_rule is None and raw_dir is None:
        raise ValueError("at least one of 'rule' or 'directory' is required")
    if target_clean == "agy" and raw_dir is not None:
        raise ValueError("directory is only valid for target 'claude'")

    clean_rule = validate_rule(raw_rule) if raw_rule is not None else None
    clean_dir = validate_directory(raw_dir, must_exist=True) if raw_dir is not None else None

    target_path = agy_settings_path if target_clean == "agy" else claude_path

    with _PERMISSIONS_LOCK:
        data, _exists = _read_json_dict(target_path)
        perms = _ensure_permissions_dict(data, target_path)

        added_rule = None
        added_directory = None
        changed = False

        if clean_rule is not None:
            if "allow" in perms and not isinstance(perms["allow"], list):
                raise ValueError(f"corrupted settings JSON at {target_path}: 'permissions.allow' must be a list")
            allow_list = list(perms.get("allow") or [])
            if clean_rule not in allow_list:
                allow_list.append(clean_rule)
                perms["allow"] = allow_list
                added_rule = clean_rule
                changed = True

        if clean_dir is not None:
            if "additionalDirectories" in perms and not isinstance(perms["additionalDirectories"], list):
                raise ValueError(
                    f"corrupted settings JSON at {target_path}: 'permissions.additionalDirectories' must be a list"
                )
            dir_list = list(perms.get("additionalDirectories") or [])
            existing_keys = {_dir_dedupe_key(d) for d in dir_list if isinstance(d, str)}
            if _dir_dedupe_key(clean_dir) not in existing_keys:
                dir_list.append(clean_dir)
                perms["additionalDirectories"] = dir_list
                added_directory = clean_dir
                changed = True

        if changed:
            _atomic_write_json(target_path, data)

        snapshot = get_permissions_snapshot(
            scope=scope_clean, cwd=resolved_cwd or None, user_path=user_path, agy_path=agy_path
        )

    return {
        "ok": True,
        "added_rule": added_rule,
        "added_directory": added_directory,
        "duplicate": not changed,
        "snapshot": snapshot,
    }


def remove_permission(
    scope="user",
    cwd=None,
    target="claude",
    rule=None,
    directory=None,
    user_path=None,
    agy_path=None,
) -> dict:
    """Remove a rule from permissions.allow and/or a directory from additionalDirectories.

    NEVER modifies permissions.deny.
    """
    target_clean = str(target if target is not None else "claude").strip().lower() or "claude"
    if target_clean not in VALID_TARGETS:
        raise ValueError("invalid target; expected 'claude' or 'agy'")

    scope_clean, resolved_cwd, claude_path, agy_settings_path = _resolve_scope_and_paths(
        scope=scope, cwd=cwd, user_path=user_path, agy_path=agy_path
    )

    raw_rule = _parse_optional_field(rule, "rule")
    raw_dir = _parse_optional_field(directory, "directory")
    if raw_rule is None and raw_dir is None:
        raise ValueError("at least one of 'rule' or 'directory' is required")
    if target_clean == "agy" and raw_dir is not None:
        raise ValueError("directory is only valid for target 'claude'")

    clean_rule = validate_rule(raw_rule, allow_protected=True) if raw_rule is not None else None
    clean_dir = validate_directory(raw_dir, must_exist=False) if raw_dir is not None else None

    target_path = agy_settings_path if target_clean == "agy" else claude_path

    with _PERMISSIONS_LOCK:
        data, exists = _read_json_dict(target_path)
        removed = False
        if exists and isinstance(data.get("permissions"), dict):
            perms = data["permissions"]
            if clean_rule is not None and isinstance(perms.get("allow"), list):
                orig = perms["allow"]
                filtered = [item for item in orig if item != clean_rule]
                if len(filtered) != len(orig):
                    perms["allow"] = filtered
                    removed = True
            if clean_dir is not None and isinstance(perms.get("additionalDirectories"), list):
                orig_dirs = perms["additionalDirectories"]
                want_key = _dir_dedupe_key(clean_dir)
                raw_key = _dir_dedupe_key(raw_dir)
                filtered_dirs = [
                    item
                    for item in orig_dirs
                    if not (isinstance(item, str) and _dir_dedupe_key(item) in (want_key, raw_key))
                ]
                if len(filtered_dirs) != len(orig_dirs):
                    perms["additionalDirectories"] = filtered_dirs
                    removed = True
            if removed:
                _atomic_write_json(target_path, data)
        elif exists and "permissions" in data and not isinstance(data.get("permissions"), dict):
            raise ValueError(f"corrupted settings JSON at {target_path}: 'permissions' must be an object")

        snapshot = get_permissions_snapshot(
            scope=scope_clean, cwd=resolved_cwd or None, user_path=user_path, agy_path=agy_path
        )

    return {
        "ok": True,
        "removed": removed,
        "snapshot": snapshot,
    }


def get_effective_additional_dirs(cwd=None, extra_dirs=None, user_path=None, max_dirs=20) -> list[str]:
    """Union valid existing additionalDirectories from user settings, project local settings, and extra_dirs."""
    candidates = []
    u_path = pathlib.Path(user_path) if user_path is not None else CLAUDE_USER_SETTINGS_PATH
    u_data, _ = _read_json_dict_safe(u_path)
    _, _, u_dirs = _extract_permissions_lists(u_data)
    candidates.extend(u_dirs)

    cwd_key = None
    if cwd:
        try:
            cwd_resolved = pathlib.Path(str(cwd)).expanduser().resolve()
            if cwd_resolved.is_dir():
                cwd_key = _dir_dedupe_key(str(cwd_resolved))
                p_data, _ = _read_json_dict_safe(cwd_resolved / ".claude" / "settings.local.json")
                _, _, p_dirs = _extract_permissions_lists(p_data)
                candidates.extend(p_dirs)
        except OSError:
            pass

    if extra_dirs:
        candidates.extend(extra_dirs)

    out = []
    seen = set()
    limit = max(0, int(max_dirs))
    for raw in candidates:
        if len(out) >= limit:
            break
        if not isinstance(raw, str):
            continue
        try:
            norm = validate_directory(raw, must_exist=True)
        except ValueError:
            continue
        key = _dir_dedupe_key(norm)
        if cwd_key and key == cwd_key:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return out


def build_merged_permissions_settings(base_env=None, cwd=None, user_path=None) -> dict:
    """Build merged permissions settings payload for CCR/Ollama without leaking user env secrets."""
    u_path = pathlib.Path(user_path) if user_path is not None else CLAUDE_USER_SETTINGS_PATH
    u_data, _ = _read_json_dict_safe(u_path)
    u_allow, u_deny, _ = _extract_permissions_lists(u_data)

    p_allow, p_deny = [], []
    if cwd:
        try:
            cwd_resolved = pathlib.Path(str(cwd)).expanduser().resolve()
            if cwd_resolved.is_dir():
                p_data, _ = _read_json_dict_safe(cwd_resolved / ".claude" / "settings.local.json")
                p_allow, p_deny, _ = _extract_permissions_lists(p_data)
        except OSError:
            pass

    allow_merged = []
    seen_allow = set()
    for raw_rule in list(u_allow) + list(p_allow):
        try:
            clean = validate_rule(raw_rule)
        except ValueError:
            continue
        if clean not in seen_allow:
            seen_allow.add(clean)
            allow_merged.append(clean)

    deny_merged = []
    seen_deny = set()
    for raw_rule in list(PROTECTED_DENY_PATTERNS) + list(u_deny) + list(p_deny):
        if not isinstance(raw_rule, str) or _has_control_chars(raw_rule):
            continue
        cleaned = raw_rule.strip()
        if cleaned and cleaned not in seen_deny:
            seen_deny.add(cleaned)
            deny_merged.append(cleaned)

    add_dirs = get_effective_additional_dirs(cwd=cwd, user_path=user_path)

    payload = {
        "permissions": {
            "allow": allow_merged,
            "deny": deny_merged,
            "additionalDirectories": add_dirs,
        }
    }
    if base_env is not None:
        payload["env"] = dict(base_env)
    return payload


def get_permissions_fingerprint(cwd=None, user_path=None) -> str:
    """Return a deterministic digest of merged (allow, deny, additionalDirectories) for (user_path, cwd)."""
    merged = build_merged_permissions_settings(base_env=None, cwd=cwd, user_path=user_path)
    perms = merged.get("permissions") or {}
    canonical = json.dumps(
        {
            "allow": perms.get("allow") or [],
            "deny": perms.get("deny") or [],
            "additionalDirectories": perms.get("additionalDirectories") or [],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def write_temp_permissions_settings(base_env=None, cwd=None, user_path=None) -> str:
    """Write merged permissions settings to a temp UTF-8 LF JSON file and return its path."""
    payload = build_merged_permissions_settings(base_env=base_env, cwd=cwd, user_path=user_path)
    fd, tmp_name = tempfile.mkstemp(prefix="wolfeden-settings-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return tmp_name
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def is_permission_denial_text(text) -> bool:
    """Return True only when tool_result error text indicates a Claude/harness tool-permission refusal."""
    if not isinstance(text, str) or not text.strip():
        return False
    low = text.lower()
    if any(ind in low for ind in _OS_ERROR_INDICATORS):
        return False
    if any(phrase in low for phrase in _DENIAL_PHRASES):
        return True
    return False


def _is_within_dir(child: pathlib.Path, parent_str) -> bool:
    if not parent_str:
        return False
    try:
        p = pathlib.Path(str(parent_str)).expanduser().resolve()
        c = child.resolve()
    except OSError:
        return False
    if os.name == "nt":
        c_str = str(c).replace("\\", "/").rstrip("/").lower()
        p_str = str(p).replace("\\", "/").rstrip("/").lower()
        return c_str == p_str or c_str.startswith(p_str + "/")
    return c == p or p in c.parents


def _infer_tool_from_message(message: str) -> str:
    low = (message or "").lower()
    if "powershell" in low:
        return "PowerShell"
    if "bash" in low or "run command" in low or "shell command" in low:
        return "Bash"
    if "permissions to edit" in low or "permission to edit" in low:
        return "Edit"
    if "permissions to write" in low or "permission to write" in low:
        return "Write"
    if "permissions to read" in low or "permission to read" in low:
        return "Read"
    if "permissions to search" in low or "grep" in low:
        return "Grep"
    if "glob" in low:
        return "Glob"
    if _SKILL_MSG_RE.search(message or ""):
        return "Skill"
    return ""


def _extract_path_from_message(message: str) -> str:
    if not message:
        return ""
    m_win = _WIN_PATH_RE.search(message)
    if m_win:
        return m_win.group(0).rstrip(".,;:!?)'\"")
    m_pos = _POSIX_PATH_RE.search(message)
    if m_pos:
        return m_pos.group(1).rstrip(".,;:!?)'\"")
    return ""


def _extract_command_from_message(message: str) -> str:
    if not message:
        return ""
    m_bt = _BACKTICK_CMD_RE.search(message)
    if m_bt:
        return m_bt.group(1).strip()
    return ""


def _split_shell_chain(command: str) -> list[str]:
    """Split a shell command on unquoted &&, ||, ;, or | into non-empty segments, failing closed on malformed chains or unquoted escapes."""
    segments = []
    buf = []
    quote = None
    i = 0
    n = len(command)
    saw_trailing_sep = False
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(command[i])
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n or command[i + 1] in ("'", '"', ";", "|", "&", "\\"):
                return []
            buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or ch == "|":
            seg = "".join(buf).strip()
            if not seg:
                return []
            segments.append(seg)
            buf = []
            if ch == "|" and i + 1 < n and command[i + 1] == "|":
                i += 2
                saw_trailing_sep = True
            else:
                i += 1
                saw_trailing_sep = (ch == "|")
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            seg = "".join(buf).strip()
            if not seg:
                return []
            segments.append(seg)
            buf = []
            i += 2
            saw_trailing_sep = True
            continue
        buf.append(ch)
        i += 1
    if quote is not None:
        return []
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    elif saw_trailing_sep:
        return []
    return segments


def _parse_shell_segment(segment: str, *, posix_mode: bool = True):
    """Parse one shell segment into (exe_base, exe_stem, tokens) or None if unsafe/invalid."""
    cleaned = _BENIGN_REDIRECT_RE.sub(" ", segment).strip()
    if not cleaned:
        return None
    # Reject command substitution, remaining redirections, lone background '&', or newlines.
    if _UNSAFE_SHELL_META_RE.search(cleaned) or "&" in cleaned:
        return None
    raw_first = cleaned.split(None, 1)[0].strip("\"'")
    if "\\" in raw_first and not _WIN_EXPLICIT_PATH_RE.match(raw_first):
        return None
    effective_posix = False if "\\" in raw_first else posix_mode
    try:
        tokens = shlex.split(cleaned, posix=effective_posix)
    except ValueError:
        return None
    tokens = [t.strip("\"'") for t in tokens if t and t.strip("\"'")]
    if not tokens:
        return None
    exe = tokens[0]
    if not exe or exe.startswith("-") or "=" in exe or not _SAFE_TOKEN_RE.match(exe):
        return None
    if "\\" in exe and not _WIN_EXPLICIT_PATH_RE.match(exe):
        return None
    exe_base = pathlib.PurePath(exe.replace("\\", "/")).name
    if not exe_base:
        return None
    exe_stem = _EXE_SUFFIX_RE.sub("", exe_base.lower())
    if not exe_stem:
        return None
    return exe_base, exe_stem, tokens


def _suggest_shell_rule(tool_name: str, command: str):
    if not command or _has_control_chars(command):
        return None
    if is_protected_secret_target(command):
        return None
    if re.search(r"[`]|(?:\$\()|(?:<\()|(?:>\()|[\r\n]", command):
        return None

    segments = _split_shell_chain(command)
    if not segments:
        return None

    low_tool = (tool_name or "").strip().lower()
    posix_mode = low_tool != "powershell"
    is_chained = len(segments) > 1
    parsed_segments = []
    for seg in segments:
        parsed = _parse_shell_segment(seg, posix_mode=posix_mode)
        if parsed is None:
            return None
        exe_base, exe_stem, tokens = parsed
        if exe_stem in _RAW_SHELL_EXES:
            return None
        if is_chained and (exe_stem in _DESTRUCTIVE_CHAIN_EXES or exe_stem in _CHAIN_WRAPPER_EXES):
            return None
        parsed_segments.append((exe_base, exe_stem, tokens))

    chosen = None
    for idx, (exe_base, exe_stem, tokens) in enumerate(parsed_segments):
        if is_chained and exe_stem in _CHAIN_PRELUDE_EXES and idx + 1 < len(parsed_segments):
            continue
        chosen = (exe_base, exe_stem, tokens)
        break
    if chosen is None:
        return None

    exe_base, exe_stem, tokens = chosen
    # Build a tight prefix: e.g. "git status", "python -m unittest", "deno task", or "<exe>".
    prefix_parts = [exe_base]
    if len(tokens) >= 3 and exe_stem in ("python", "python3", "py") and tokens[1] == "-m" and _SAFE_SUBCMD_RE.match(tokens[2]):
        prefix_parts = [exe_base, "-m", tokens[2]]
    elif len(tokens) >= 3 and exe_stem == "deno" and tokens[1] == "task" and _SAFE_SUBCMD_RE.match(tokens[2]):
        prefix_parts = [exe_base, "task", tokens[2]]
    elif len(tokens) >= 2 and _SAFE_SUBCMD_RE.match(tokens[1]) and "/" not in tokens[1] and "\\" not in tokens[1]:
        prefix_parts = [exe_base, tokens[1]]

    if low_tool == "powershell":
        rule_tool = "PowerShell"
    elif low_tool == "run_command" and "-" in exe_base and exe_base[0].isupper():
        rule_tool = "PowerShell"
    else:
        rule_tool = "Bash"

    candidate = f"{rule_tool}({' '.join(prefix_parts)}:*)"
    try:
        return validate_rule(candidate)
    except ValueError:
        return None


def _suggest_skill_rule(tool_input, message: str):
    raw_name = ""
    from_message = False
    if isinstance(tool_input, dict):
        for k in ("skill", "skill_name", "name"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                raw_name = v.strip()
                break
    if not raw_name and message:
        m = _SKILL_MSG_RE.search(message)
        if m:
            raw_name = m.group(1).strip()
            from_message = True
    if not raw_name:
        return None
    if from_message and len(raw_name) > 1 and raw_name[-1] in ".,;)" and not raw_name.endswith(".."):
        raw_name = raw_name[:-1]
    skill_name = raw_name.lstrip("/").strip()
    if (
        not skill_name
        or ".." in skill_name
        or "*" in skill_name
        or "?" in skill_name
        or _has_control_chars(skill_name)
        or not _SAFE_SKILL_NAME_RE.match(skill_name)
        or is_protected_secret_target(skill_name)
    ):
        return None
    try:
        return validate_rule(f"Skill({skill_name})")
    except ValueError:
        return None


def _collect_nested_strings(
    obj,
    out: list[str],
    *,
    _depth: int = 0,
    _max_depth: int = 8,
    _max_items: int = 200,
) -> None:
    if _depth > _max_depth or len(out) >= _max_items:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s:
            out.append(s)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if len(out) >= _max_items:
                break
            if isinstance(k, str) and k.strip():
                out.append(k.strip())
            _collect_nested_strings(v, out, _depth=_depth + 1, _max_depth=_max_depth, _max_items=_max_items)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            if len(out) >= _max_items:
                break
            _collect_nested_strings(item, out, _depth=_depth + 1, _max_depth=_max_depth, _max_items=_max_items)


def suggest_denial_fix(tool_name, tool_input, message="", cwd=None) -> dict:
    """Suggest a safe allow rule and/or additional directory for a refused tool call."""
    raw_tool = str(tool_name or "").strip()
    msg = str(message or "").strip()
    inferred_tool = raw_tool or _infer_tool_from_message(msg)
    low_tool = inferred_tool.lower()

    path_val = ""
    cmd_val = ""
    url_val = ""
    skill_val = ""
    input_strings = []
    if isinstance(tool_input, dict):
        for k in ("file_path", "path", "Path", "TargetFile", "AbsolutePath", "SearchPath", "directory", "cwd"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                path_val = v.strip()
                break
        for k in ("command", "CommandLine", "cmd"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                cmd_val = v.strip()
                break
        for k in ("url", "Url"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                url_val = v.strip()
                break
        for k in ("skill", "skill_name", "name"):
            v = tool_input.get(k)
            if isinstance(v, str) and v.strip():
                skill_val = v.strip()
                break
        _collect_nested_strings(tool_input, input_strings)
    elif isinstance(tool_input, (list, tuple, set, str)):
        _collect_nested_strings(tool_input, input_strings)

    if low_tool != "skill":
        if not path_val and low_tool not in _SHELL_TOOLS:
            path_val = _extract_path_from_message(msg)
        if not cmd_val and (low_tool in _SHELL_TOOLS or not path_val):
            cmd_val = _extract_command_from_message(msg)

    target_summary = (skill_val if low_tool == "skill" else "") or path_val or cmd_val or url_val
    if not target_summary and msg:
        first_line = next((ln.strip() for ln in msg.splitlines() if ln.strip()), "")
        target_summary = first_line[:160]
    elif target_summary:
        target_summary = target_summary[:160]
    else:
        target_summary = inferred_tool

    # Check protected secret targets across every extracted field and message.
    check_texts = [path_val, cmd_val, msg] + input_strings
    if any(is_protected_secret_target(t) for t in check_texts if t):
        return {
            "tool_name": inferred_tool or "Read",
            "suggested_rule": None,
            "suggested_directory": None,
            "protected_blocked": True,
            "target_summary": target_summary,
        }

    # File tools -> suggest parent directory and scoped directory glob rule.
    if low_tool in _FILE_TOOL_CANONICAL or (not inferred_tool and path_val):
        rule_tool = _FILE_TOOL_CANONICAL.get(low_tool, "Read")
        suggested_dir = None
        suggested_rule = None
        if path_val and not _has_control_chars(path_val) and not path_val.startswith("-"):
            try:
                p = pathlib.Path(path_val).expanduser()
                cand_dir = None
                if p.exists() and p.is_dir():
                    cand_dir = p.resolve()
                elif p.parent.exists() and p.parent.is_dir():
                    cand_dir = p.parent.resolve()
                elif p.parent.parent.exists() and p.parent.parent.is_dir():
                    cand_dir = p.parent.parent.resolve()
                if cand_dir is not None:
                    try:
                        norm_dir = validate_directory(str(cand_dir), must_exist=True)
                    except ValueError:
                        norm_dir = None
                    if norm_dir:
                        if not _is_within_dir(cand_dir, cwd):
                            suggested_dir = norm_dir
                        cand_rule = f"{rule_tool}({norm_dir}/**)"
                        try:
                            suggested_rule = validate_rule(cand_rule)
                        except ValueError:
                            suggested_rule = None
            except OSError:
                pass
        return {
            "tool_name": inferred_tool or rule_tool,
            "suggested_rule": suggested_rule,
            "suggested_directory": suggested_dir,
            "protected_blocked": False,
            "target_summary": target_summary,
        }

    # Skill tool -> Skill(<name>) when skill name is safe.
    if low_tool == "skill":
        suggested_rule = _suggest_skill_rule(tool_input, msg)
        return {
            "tool_name": inferred_tool or "Skill",
            "suggested_rule": suggested_rule,
            "suggested_directory": None,
            "protected_blocked": False,
            "target_summary": target_summary,
        }

    # Shell tools -> tight prefix rule, never blanket wildcard, raw shells, or destructive chains.
    if low_tool in _SHELL_TOOLS:
        suggested_rule = _suggest_shell_rule(inferred_tool, cmd_val)
        return {
            "tool_name": inferred_tool,
            "suggested_rule": suggested_rule,
            "suggested_directory": None,
            "protected_blocked": False,
            "target_summary": target_summary,
        }

    # MCP or WebFetch tools.
    suggested_rule = None
    if inferred_tool.startswith("mcp__"):
        try:
            suggested_rule = validate_rule(inferred_tool)
        except ValueError:
            suggested_rule = None
    elif low_tool == "webfetch" and url_val:
        try:
            host = urllib.parse.urlsplit(url_val).hostname or ""
            if host:
                suggested_rule = validate_rule(f"WebFetch(domain:{host})")
        except ValueError:
            suggested_rule = None

    return {
        "tool_name": inferred_tool or "Tool",
        "suggested_rule": suggested_rule,
        "suggested_directory": None,
        "protected_blocked": False,
        "target_summary": target_summary,
    }


__all__ = [
    "AGY_USER_SETTINGS_PATH",
    "ALLOWED_PERMISSION_MODES",
    "CLAUDE_CLI_PERMISSION_MODES",
    "CLAUDE_USER_SETTINGS_PATH",
    "MAX_DIR_LEN",
    "MAX_RULE_LEN",
    "PROTECTED_DENY_PATTERNS",
    "VALID_SCOPES",
    "VALID_TARGETS",
    "add_permission",
    "build_merged_permissions_settings",
    "get_effective_additional_dirs",
    "get_permissions_fingerprint",
    "get_permissions_snapshot",
    "is_permission_denial_text",
    "is_protected_secret_target",
    "normalize_claude_cli_permission_mode",
    "remove_permission",
    "strip_ansi",
    "suggest_denial_fix",
    "validate_directory",
    "validate_rule",
    "write_temp_permissions_settings",
]
