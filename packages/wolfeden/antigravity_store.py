#!/usr/bin/env python3
"""Native Antigravity (Neon) IDE transcript discovery and parsing for WolfeDen.

Stdlib-only reader for `<brain_dir>/<conv_id>/.system_generated/logs/transcript.jsonl`
plus optional ConversationService client when environment variables are configured.
"""
from collections import deque
import datetime
import json
import math
import os
import pathlib
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request

ANTIGRAVITY_BRAIN_DIR = pathlib.Path.home() / ".gemini" / "antigravity" / "brain"
ANTIGRAVITY_CLI_BRAIN_DIR = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "brain"
_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{4,120}$")
RUNNING_RECENT_SECONDS = 15.0
RUNNING_STALE_SECONDS = 300.0
DEFAULT_CONTEXT_WINDOW = 1_000_000

_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE = {}  # path_str -> (mtime_ns, size, cached_data)
_ITEMS_CACHE = {}    # path_str -> (mtime_ns, size, cached_data)

_DONE_STATUSES = ("DONE", "COMPLETED", "ERROR", "CANCELLED", "")
_ERROR_STATUSES = ("ERROR", "FAILED", "CANCELLED")
_BOILERPLATE_PREFIXES = ("<CONTEXT_SUMMARY>", "<SYSTEM_MESSAGE>", "<CRITICAL_")

_ADDITIONAL_META_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)
_SETTINGS_CHANGE_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL)
_USER_REQ_TAG_RE = re.compile(r"</?USER_REQUEST>")
_COUNCIL_PROMPT_START_RE = re.compile(
    r"^You are [^\n]{1,120}\(@[A-Za-z0-9_-]{1,32}\)\.\s*Traits:",
    re.IGNORECASE,
)


def is_council_internal_prompt(text):
    """Return True if ``text`` looks like an ephemeral Council/Consult prompt."""
    txt = str(text or "").strip()
    if not txt:
        return False
    if "[WolfeDen Council" in txt:
        return True
    if _COUNCIL_PROMPT_START_RE.match(txt):
        return True
    if txt.startswith("You are ") and "Traits:" in txt:
        return ("Council Topic:" in txt) or ("Persona instructions:" in txt)
    return False
_CONV_ID_EXTRACT_RE = re.compile(r'"conversationId"\s*:\s*"([A-Za-z0-9][A-Za-z0-9._-]{4,120})"')
_SYS_MSG_SENDER_RE = re.compile(r"\[Message\][^\n]*\bsender=([A-Za-z0-9][A-Za-z0-9._-]{4,120})\b")
_SYS_MSG_CONTENT_RE = re.compile(r"\[Message\][^\n]*\bcontent=([^\n]+)")
_FILE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")

_DIR_ARG_KEYS = (
    "Cwd", "cwd", "WorkingDirectory", "working_directory",
    "Directory", "directory", "SearchDirectory", "SearchPath",
)
_FILE_ARG_KEYS = (
    "Path", "path", "file_path", "TargetFile", "AbsolutePath",
    "NotebookPath", "notebook_path", "FilePath",
)
_CMD_ARG_KEYS = ("CommandLine", "command", "cmd")


def _iso(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _normalize_ts(value):
    """Parse an ISO-8601 string and return normalized UTC ISO-8601 'Z' string, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return _iso(parsed.astimezone(datetime.timezone.utc))


def _epoch_iso(epoch_sec):
    return _iso(datetime.datetime.fromtimestamp(epoch_sec, datetime.timezone.utc))


def _ts_epoch(iso_str):
    """Parse a normalized UTC ISO-8601 string to epoch seconds (float), or None."""
    norm = _normalize_ts(iso_str)
    if norm is None:
        return None
    try:
        return datetime.datetime.fromisoformat(norm[:-1] + "+00:00").timestamp()
    except ValueError:
        return None


def _clean_user_text(content):
    """Strip wrapper tags from USER_INPUT content; return '' if boilerplate/empty."""
    if not isinstance(content, str):
        return ""
    text = _ADDITIONAL_META_RE.sub("", content)
    text = _SETTINGS_CHANGE_RE.sub("", text)
    text = _USER_REQ_TAG_RE.sub("", text).strip()
    if not text or text.startswith(_BOILERPLATE_PREFIXES):
        return ""
    return text


def _unwrap_arg_value(val):
    """Unwrap double-JSON-encoded string values frequently emitted in Antigravity logs."""
    if isinstance(val, str) and len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            parsed = json.loads(val)
        except ValueError:
            return val
        if isinstance(parsed, str):
            return parsed
    return val


def _normalize_tool_args(raw_args):
    """Normalize tool_calls args/input into a flat dict with unwrapped string values."""
    if raw_args is None:
        return {}
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except ValueError:
            return {"raw": raw_args}
        if isinstance(parsed, dict):
            raw_args = parsed
        else:
            return {"value": parsed}
    if not isinstance(raw_args, dict):
        return {"value": raw_args}
    return {str(k): _unwrap_arg_value(v) for k, v in raw_args.items()}


def _clip(text, limit):
    if not isinstance(text, str):
        return ""
    return text if len(text) <= limit else text[:limit]


_SKILL_TOOL_NAMES = {"skill", "use_skill", "load_skill", "invoke_skill"}
_SKILL_READ_TOOLS = {"read", "read_file", "view_file", "view_file_outline", "read_text_file"}
_SKILL_FOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_SKILL_PATH_KEYS = ("file_path", "path", "Path", "TargetFile", "AbsolutePath", "FilePath", "filePath")


def detect_skill_invocation(name, tool_input):
    """Return the skill name a tool call loads or invokes, or None.

    Recognises the Claude Code / `howl` Skill tool and the file-read loaders used by
    Antigravity and Codex. Anything else (Edit, Write, Bash, a root SKILL.md) is not
    a skill invocation.
    """
    lname = str(name or "").strip().lower()

    if lname in _SKILL_TOOL_NAMES and isinstance(tool_input, dict):
        for key in ("skill", "name", "skill_name"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                skill = val.strip().lstrip("/").strip()
                if skill:
                    return skill
        return None

    if lname in _SKILL_READ_TOOLS and isinstance(tool_input, dict):
        raw_path = None
        for key in _SKILL_PATH_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                raw_path = val.strip()
                break
        if raw_path is None:
            return None
        parts = [p for p in raw_path.replace("\\", "/").split("/") if p]
        if len(parts) < 3:
            return None
        if parts[-1].lower() != "skill.md":
            return None
        if parts[-3].lower() not in ("skills", ".skills"):
            return None
        folder = parts[-2]
        if folder.lower() in (".", "..", "skills"):
            return None
        if not _SKILL_FOLDER_RE.match(folder):
            return None
        return folder

    return None


_SHELL_TOOLS = frozenset({
    "run_command", "bash", "powershell", "shell", "cmd", "command_execution",
    "execute_command", "run_shell_command", "terminal",
})
_READ_TOOLS = frozenset({
    "read", "read_file", "view_file", "view_file_outline", "view_code_item",
    "read_resource", "read_notebook", "notebookread",
})
_EDIT_TOOLS = frozenset({
    "edit", "edit_file", "multiedit", "multi_edit",
    "replace_file_content", "multi_replace_file_content",
    "notebookedit", "notebook_edit", "apply_patch", "str_replace_editor",
})
_WRITE_TOOLS = frozenset({
    "write", "write_file", "write_to_file", "create_file", "file_change",
})
_SEARCH_TOOLS = frozenset({
    "grep", "grep_search", "ripgrep", "search", "search_files", "codebase_search",
    "find_in_files", "glob", "find_by_name", "find_files", "search_web",
    "websearch", "web_search",
})
_FETCH_TOOLS = frozenset({
    "webfetch", "web_fetch", "read_url_content", "fetch_url",
})
_LIST_TOOLS = frozenset({
    "list_dir", "list_directory", "ls",
})
_AGENT_TOOLS = frozenset({
    "agent", "task", "invoke_subagent",
})

_PATH_ARG_KEYS = ("file_path", "path", "Path", "TargetFile", "AbsolutePath", "notebook_path")


def _clip_one_line(text, limit):
    one = " ".join(str(text or "").split())
    if len(one) <= limit:
        return one
    return one[: max(1, limit - 3)].rstrip() + "..."


def _basename(path_val):
    norm = path_val.replace("\\", "/").rstrip("/")
    return norm.rsplit("/", 1)[-1] or path_val


_BEAD_ID_TOKEN_RE = re.compile(r"\b([a-z][a-z0-9]{1,8}-[a-z0-9]+(?:\.[a-z0-9]+)*)\b", re.IGNORECASE)
_PS_UTF8_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"try\s*\{[^}]*(?:OutputEncoding|PYTHONUTF8|PYTHONIOENCODING|chcp)[^}]*\}\s*catch\s*\{[^}]*\}\s*;?\s*"
    r"|\[Console\]::OutputEncoding\s*=\s*[^;\r\n]+;?\s*"
    r"|\$OutputEncoding\s*=\s*[^;\r\n]+;?\s*"
    r"|\$env:(?:PYTHONUTF8|PYTHONIOENCODING)\s*=\s*[^;\r\n]+;?\s*"
    r"|chcp\s+\d+(?:\s*(?:>|\|)\s*(?:\$null|Out-Null|nul|/dev/null))?\s*;?\s*"
    r")",
    re.IGNORECASE,
)
_SHELL_WRAPPER_RE = re.compile(
    r"^\s*(?:pwsh|powershell|bash|sh|cmd)(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*(?:-(?:Command|c|lc)|/c)\s+([\"'])(.+)\1\s*$",
    re.IGNORECASE | re.DOTALL,
)
_CD_PREFIX_RE = re.compile(
    r"^\s*(?:Set-Location|cd|pushd)\s+(?:-LiteralPath\s+|-Path\s+)?(?:\"[^\"]+\"|'[^']+'|[^;&\r\n]+?)\s*(?:&&|;)\s*",
    re.IGNORECASE,
)
_BD_CMD_RE = re.compile(
    r"^\s*(?:&\s+)?[\"']?(?:.*[/\\])?bd(?:\.exe)?[\"']?\s+(show|update|create|close|ready|list|dep|stats|sync)\b(.*)$",
    re.IGNORECASE,
)
_GIT_CMD_RE = re.compile(
    r"^\s*(?:&\s+)?[\"']?(?:.*[/\\])?git(?:\.exe)?[\"']?(?:\s+-C\s+(?:\"[^\"]+\"|'[^']+'|\S+))?\s+"
    r"(status|diff|log|fetch|worktree|checkout|switch|branch|commit|push|pull|merge|rebase|stash|add|show|rev-parse)\b(.*)$",
    re.IGNORECASE,
)
_PY_SCRIPT_RE = re.compile(
    r"^\s*(?:&\s+)?[\"']?(?:.*[/\\])?(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?[\"']?"
    r"(?:\s+(?:-[A-Za-z0-9]+))*?\s+([\"']?[^\s\"']+\.py[\"']?)(.*)$",
    re.IGNORECASE,
)
_PY_MODULE_TEST_RE = re.compile(
    r"^\s*(?:&\s+)?(?:[\"']?(?:.*[/\\])?(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?[\"']?\s+(?:-\d\s+)?-m\s+)?(pytest|unittest)\b(.*)$",
    re.IGNORECASE,
)
_PS_PIPE_NOISE_RE = re.compile(
    r"\s*(?:\|\s*(?:Select-Object|Format-Table|Format-List|Out-String|Out-Null|Measure-Object|head|tail)\b.*|2>&1)\s*$",
    re.IGNORECASE,
)
_KNOWN_PY_SCRIPTS = {
    "set-preview.py": "Updating thread status",
    "sync-memory.py": "Syncing standing rules",
    "sync-skills.py": "Syncing WolfePack skills",
    "check-monolith-freeze.py": "Checking monolith freeze",
    "bead-attach.py": "Attaching file to Bead",
    "retro-audit.py": "Running retro audit",
    "triage-audit.py": "Running triage audit",
    "velocity-watchdog.py": "Checking velocity watchdog",
}
_PROGRESS_TOOL_LABELS = {
    "update_steps": "Updating checklist",
    "update_plan": "Updating checklist",
    "todowrite": "Updating checklist",
    "taskcreate": "Creating task",
    "taskupdate": "Updating task",
}


def _strip_shell_boilerplate(cmd):
    """Strip Windows PowerShell UTF-8 setup wrappers and outer shell flags."""
    text = str(cmd or "").strip()
    m_wrap = _SHELL_WRAPPER_RE.match(text)
    if m_wrap:
        text = m_wrap.group(2).strip()
    for _ in range(8):
        next_text = _PS_UTF8_PREFIX_RE.sub("", text, count=1)
        if next_text == text:
            next_text = _CD_PREFIX_RE.sub("", text, count=1)
        if next_text == text:
            break
        text = next_text.lstrip(" ;\t\r\n")
    return " ".join(text.split())


def _first_positional_arg(rest):
    tokens = str(rest or "").split()
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        clean = tok.strip("\"'")
        if clean in ("--section", "--filter", "--max-lines", "-k", "-m", "-s", "-p", "--base", "--diff-file"):
            skip_next = True
            continue
        if clean.startswith("-"):
            continue
        return clean
    return ""


def _humanize_shell_command(cmd, max_len=90):
    """Convert raw PowerShell/bash commands into concise plain-English labels."""
    clean = _strip_shell_boilerplate(cmd)
    if not clean:
        return "Running command"
    low = clean.lower()

    # Bridge & WolfeDen API calls.
    if "/bridge/dispatch" in low:
        return "Sending Bridge update"
    if "/bridge/" in low and "/reply" in low:
        return "Replying on Bridge"
    if "/bridge/inbox" in low:
        return "Checking Bridge inbox"
    if "/api/runs/launch" in low:
        return "Launching child agent"
    if "/api/sessions" in low:
        return "Checking WolfeDen sessions"
    if "/api/beads" in low:
        return "Updating Beads" if re.search(r"\b(post|patch|put|delete)\b", low) else "Checking Beads"
    if "/api/preview" in low:
        return "Updating thread status"
    if "/api/fleet" in low:
        return "Checking fleet capacity"
    if "/api/cockpit/health" in low:
        return "Checking pack health"

    # Beads CLI (`bd`).
    m_bd = _BD_CMD_RE.match(clean)
    if m_bd:
        sub = m_bd.group(1).lower()
        rest = m_bd.group(2)
        m_id = _BEAD_ID_TOKEN_RE.search(rest)
        bid = m_id.group(1) if m_id else ""
        bd_map = {
            "show": f"Inspecting Bead {bid}" if bid else "Inspecting Bead",
            "update": f"Updating Bead {bid}" if bid else "Updating Bead",
            "create": "Creating Bead",
            "close": f"Closing Bead {bid}" if bid else "Closing Bead",
            "ready": "Checking Beads queue",
            "list": "Listing Beads",
            "dep": "Updating Bead dependencies",
            "stats": "Checking Beads stats",
            "sync": "Syncing Beads",
        }
        return _clip_one_line(bd_map[sub], max_len)

    # Git CLI.
    m_git = _GIT_CMD_RE.match(clean)
    if m_git:
        sub = m_git.group(1).lower()
        git_map = {
            "status": "Checking git status",
            "diff": "Inspecting git diff",
            "log": "Checking git history",
            "fetch": "Fetching git origin",
            "worktree": "Managing git worktrees",
            "checkout": "Switching git branch",
            "switch": "Switching git branch",
            "branch": "Checking git branches",
            "commit": "Committing git changes",
            "push": "Pushing git branch",
            "pull": "Pulling git changes",
            "merge": "Merging git branch",
            "rebase": "Rebasing git branch",
            "stash": "Stashing git changes",
            "add": "Staging git changes",
            "show": "Inspecting git commit",
            "rev-parse": "Checking git state",
        }
        return git_map[sub]

    # Test runners & quality checks.
    m_test = _PY_MODULE_TEST_RE.match(clean)
    if m_test:
        target = _first_positional_arg(m_test.group(2))
        if target and target.lower() not in ("discover", "tests"):
            return _clip_one_line(f"Running tests ({_basename(target)})", max_len)
        return "Running tests"
    if re.search(r"\bdeno\s+task\s+check\b", low):
        return "Running Deno checks"
    if re.search(r"\bdeno\s+test\b", low):
        return "Running Deno tests"
    if re.search(r"\bgo\s+test\b", low):
        return "Running Go tests"
    if re.search(r"\bgo\s+build\b", low):
        return "Building Go binary"
    if re.search(r"^(?:&\s+)?(?:python(?:\d+)?\s+-m\s+)?ruff\b", low):
        return "Running linter"
    if re.search(r"^(?:&\s+)?(?:python(?:\d+)?\s+-m\s+)?mypy\b", low):
        return "Running type checks"
    if re.search(r"\b(?:npm|pnpm|yarn)\s+test\b", low):
        return "Running tests"
    m_nchk = re.match(r"^\s*node\s+--check\s+([\"']?[^\s\"']+[\"']?)", clean, re.IGNORECASE)
    if m_nchk:
        return _clip_one_line(f"Checking JS syntax ({_basename(m_nchk.group(1).strip(chr(34) + chr(39)))})", max_len)

    # Python scripts.
    m_py = _PY_SCRIPT_RE.match(clean)
    if m_py:
        script_name = _basename(m_py.group(1).strip("\"'"))
        script_low = script_name.lower()
        if script_low == "source-index.py":
            target = _first_positional_arg(m_py.group(2))
            return _clip_one_line(f"Indexing {_basename(target)}" if target else "Indexing source file", max_len)
        if script_low in _KNOWN_PY_SCRIPTS:
            return _KNOWN_PY_SCRIPTS[script_low]
        return _clip_one_line(f"Running {script_name}", max_len)

    # Fallback: strip trailing PowerShell pipe formatting noise and keep concise.
    compact = _PS_PIPE_NOISE_RE.sub("", clean).strip()
    if compact.startswith("& "):
        compact = compact[2:].strip()
    return "Running %s" % _clip_one_line(compact or clean, max(20, max_len - 8))


def format_tool_summary(name, tool_input, max_len=90):
    """Concise human-readable one-line description of a tool call.

    Shared by ``antigravity_store._tool_summary``, ``server._tool_summary``, and
    ``providers._summarize_tool_use`` so live focus bars and work-step rows show
    consistent Desktop-parity phrasing across ``agy`` CLI, Claude Code, and Codex.
    """
    skill_name = detect_skill_invocation(name, tool_input)
    if skill_name:
        return "Skill %s" % skill_name

    raw_name = str(name or "Tool").strip() or "Tool"
    if not isinstance(tool_input, dict):
        return _clip_one_line(raw_name, max_len)

    tool_norm = re.sub(r"^default_api:", "", raw_name, flags=re.IGNORECASE).strip().lower()

    if tool_norm in _PROGRESS_TOOL_LABELS:
        return _PROGRESS_TOOL_LABELS[tool_norm]

    def pick(*keys):
        for key in keys:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    # Shell / command tools: prefer human-readable toolSummary / description over raw CommandLine.
    if tool_norm in _SHELL_TOOLS:
        desc = pick("toolSummary", "tool_summary", "description", "Description")
        if desc is not None:
            return _clip_one_line(desc, max_len)
        cmd = pick("command", "cmd", "CommandLine")
        if cmd is not None:
            return _humanize_shell_command(cmd, max_len=max_len)
        return "Running command"

    # Explicit toolSummary on any other tool takes priority.
    ts = pick("toolSummary", "tool_summary")
    if ts is not None:
        return _clip_one_line(ts, max_len)

    if tool_norm in _READ_TOOLS:
        path = pick(*_PATH_ARG_KEYS)
        if path is not None:
            return "Reading %s" % _clip_one_line(_basename(path), max(20, max_len - 8))
        uri = pick("Uri", "uri")
        if uri is not None:
            return "Reading %s" % _clip_one_line(uri, max(20, max_len - 8))
        return "Reading file"

    if tool_norm in _EDIT_TOOLS:
        path = pick(*_PATH_ARG_KEYS)
        if path is not None:
            return "Editing %s" % _clip_one_line(_basename(path), max(20, max_len - 8))
        return "Editing file"

    if tool_norm in _WRITE_TOOLS:
        path = pick(*_PATH_ARG_KEYS)
        if path is not None:
            return "Writing %s" % _clip_one_line(_basename(path), max(20, max_len - 8))
        return "Writing file"

    if tool_norm in _SEARCH_TOOLS:
        pat = pick("pattern", "Pattern", "query", "Query")
        if pat is not None:
            return "Searching %s" % _clip_one_line(pat, max(20, max_len - 10))
        sp = pick("SearchPath", "DirectoryPath", "path", "Path")
        if sp is not None:
            return "Searching %s" % _clip_one_line(_basename(sp), max(20, max_len - 10))
        return "Searching"

    if tool_norm in _FETCH_TOOLS:
        url = pick("url", "Url")
        if url is not None:
            return "Fetching %s" % _clip_one_line(url, max(20, max_len - 9))
        return "Fetching URL"

    if tool_norm in _LIST_TOOLS:
        dp = pick("DirectoryPath", "path", "Path", "SearchPath")
        if dp is not None:
            return "Listing %s" % _clip_one_line(_basename(dp), max(20, max_len - 8))
        return "Listing files"

    if tool_norm in _AGENT_TOOLS:
        desc = pick("description", "Description")
        if desc is not None:
            return _clip_one_line(desc, max_len)
        role = pick("Role", "role")
        if role is not None:
            return _clip_one_line("Delegating to %s" % role, max_len)
        return _clip_one_line(raw_name, max_len)

    # Generic fallback for other / MCP tools.
    path = pick(*_PATH_ARG_KEYS)
    if path is not None:
        return "%s %s" % (raw_name, _basename(path))
    cmd = pick("command", "cmd", "CommandLine")
    if cmd is not None:
        return "%s %s" % (raw_name, _clip_one_line(cmd, max(20, max_len - len(raw_name) - 1)))
    pat = pick("pattern", "Pattern", "query", "Query")
    if pat is not None:
        return "%s %s" % (raw_name, _clip_one_line(pat, max(20, max_len - len(raw_name) - 1)))
    detail = pick("description", "Description", "Role", "role", "url", "Url",
                  "prompt", "Prompt", "focus", "skill", "SearchPath", "DirectoryPath")
    if detail is not None:
        return "%s %s" % (raw_name, _clip_one_line(detail, max(20, max_len - len(raw_name) - 1)))
    return _clip_one_line(raw_name, max_len)


def _tool_summary(name, tool_input):
    """Concise one-line description of a tool call, e.g. `Reading server.py`."""
    return format_tool_summary(name, tool_input, max_len=90)


def _is_antigravity_internal_path(path_str):
    norm = path_str.replace("\\", "/").lower()
    return "/.gemini/antigravity/" in norm or "/.gemini/antigravity-cli/" in norm


def _candidate_to_dir(raw_path, allow_internal=False):
    """Return `(dir_str, is_existing)` for a raw path string, or `(None, False)`."""
    if not isinstance(raw_path, str):
        return None, False
    s = raw_path.strip().strip('"').strip("'")
    if not s or "://" in s:
        return None, False
    if not (re.match(r"^[A-Za-z]:[/\\]", s) or s.startswith("/")):
        return None, False
    if s.startswith("//"):
        return None, False
    if not allow_internal and _is_antigravity_internal_path(s):
        return None, False
    try:
        p = pathlib.Path(s)
        if p.is_dir():
            return str(p), True
        if p.is_file():
            return str(p.parent), True
    except OSError:
        pass
    norm = s.replace("\\", "/").rstrip("/")
    if not norm:
        return None, False
    last = norm.rsplit("/", 1)[-1]
    if _FILE_EXT_RE.search(last):
        parent = str(pathlib.Path(s).parent)
        return (parent, False) if parent and parent != s else (None, False)
    return s, False


def _extract_paths_from_command(cmd):
    """Extract plausible directory paths from a shell CommandLine string."""
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    candidates = []
    for match in re.finditer(r'([A-Za-z]:[/\\][^"\'\s;|><]+|/(?:Users|home|workspace|workspaces|repo|repos|code|src|tmp|var|opt|mnt)/[^"\'\s;|><]+)', cmd):
        candidates.append(match.group(1))
    return candidates


def _infer_cwd_from_args(args):
    """Return `(existing_dir, plausible_dir)` found in normalized tool args."""
    if not isinstance(args, dict):
        return None, None
    plausible = None
    for key in _DIR_ARG_KEYS:
        d, exists = _candidate_to_dir(args.get(key))
        if exists:
            return d, d
        if d and plausible is None:
            plausible = d
    for key in _FILE_ARG_KEYS:
        d, exists = _candidate_to_dir(args.get(key))
        if exists:
            return d, d
        if d and plausible is None:
            plausible = d
    for key in _CMD_ARG_KEYS:
        cmd = args.get(key)
        if isinstance(cmd, str):
            for cand in _extract_paths_from_command(cmd):
                d, exists = _candidate_to_dir(cand)
                if exists:
                    return d, d
                if d and plausible is None:
                    plausible = d
    return None, plausible


def _extract_subagent_child_id(content, self_conv_id):
    """Extract child conversationId from invoke_subagent GENERIC output, or None."""
    if not isinstance(content, str):
        return None
    if "conversationId" not in content or "logAbsoluteUri" not in content:
        return None
    m = _CONV_ID_EXTRACT_RE.search(content)
    if not m:
        return None
    child_id = m.group(1).strip()
    if child_id == self_conv_id or not _CONV_ID_RE.match(child_id):
        return None
    return child_id


def _shorten_words(text, max_len):
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    cut = cleaned[: max_len - 3].rstrip()
    if " " in cut and len(cut.rsplit(" ", 1)[0]) >= 6:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "..."


def _format_display_title(label, conv_id, is_subagent, role_hint=""):
    """Build display_title for top-level ('Neon · ...' <= 38 chars) or child subagent."""
    if is_subagent:
        if isinstance(role_hint, str) and role_hint.strip():
            return _shorten_words(role_hint.strip(), 38)
        short = _shorten_words(label or conv_id[:12], 27)
        if not short:
            short = conv_id[:12]
        title = "Subagent · %s" % short
        return _shorten_words(title, 38)
    prefix = "Neon · "
    budget = 38 - len(prefix)
    short = _shorten_words(label or conv_id[:12], budget)
    if not short:
        short = conv_id[:12]
    return prefix + short


def _brain_roots(brain_dir=None, include_desktop=False):
    """Return ordered list of brain directories to scan.

    CLI / harness-managed Antigravity runs (``ANTIGRAVITY_CLI_BRAIN_DIR``) are
    always scanned by default. Desktop IDE conversations
    (``ANTIGRAVITY_BRAIN_DIR``) are opt-in via ``include_desktop=True`` so
    standalone IDE chats do not mirror into WolfeDen unless explicitly enabled.
    When an explicit ``brain_dir`` is supplied, it is scanned directly.
    """
    if brain_dir is not None:
        if isinstance(brain_dir, (list, tuple, set)):
            raw_roots = [pathlib.Path(d) for d in brain_dir if d is not None]
        else:
            raw_roots = [pathlib.Path(brain_dir)]
    else:
        raw_roots = [ANTIGRAVITY_BRAIN_DIR, ANTIGRAVITY_CLI_BRAIN_DIR] if include_desktop else [ANTIGRAVITY_CLI_BRAIN_DIR]
    out = []
    seen = set()
    for root in raw_roots:
        key = os.path.normcase(os.path.abspath(str(root)))
        if key not in seen:
            seen.add(key)
            out.append(root)
    return out


def _brain_root(brain_dir):
    return pathlib.Path(brain_dir) if brain_dir is not None else ANTIGRAVITY_BRAIN_DIR


def _resolve_transcript_path(conv_id, brain_dir=None, include_desktop=False):
    """Validate conv_id and resolve transcript.jsonl inside brain_dir(s), raising LookupError otherwise."""
    if not isinstance(conv_id, str) or not _CONV_ID_RE.match(conv_id) or ".." in conv_id:
        raise LookupError("invalid conversation id")
    best_target = None
    best_mtime_ns = -1
    for root in _brain_roots(brain_dir, include_desktop=include_desktop):
        try:
            base = root.resolve()
            target = (base / conv_id / ".system_generated" / "logs" / "transcript.jsonl").resolve()
        except OSError:
            continue
        if target == base or base not in target.parents:
            continue
        try:
            if not target.is_file():
                continue
            mtime_ns = target.stat().st_mtime_ns
        except OSError:
            continue
        if best_target is None or mtime_ns > best_mtime_ns:
            best_target = target
            best_mtime_ns = mtime_ns
    if best_target is None:
        raise LookupError("conversation transcript not found")
    return best_target


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_MD_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_ANSI_ESC_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def _extract_assistant_snippet(text, max_len=180):
    """Turn a raw assistant reply into a crisp 1-line plain-text iMessage-style preview."""
    if not isinstance(text, str) or not text.strip():
        return ""
    cleaned = _ANSI_ESC_RE.sub("", text)
    lines = []
    in_fence = False
    for raw_line in cleaned.splitlines():
        s = raw_line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence or not s:
            continue
        if _MD_TABLE_SEP_RE.match(s):
            continue
        if s.startswith("<") and s.endswith(">") and len(s) < 60:
            continue
        s = _MD_HEADING_RE.sub("", s)
        s = _MD_LIST_RE.sub("", s)
        s = _MD_LINK_RE.sub(r"\1", s)
        s = s.replace("**", "").replace("__", "").replace("`", "")
        s = s.lstrip("> ").strip()
        if not s:
            continue
        lines.append(s)
        if sum(len(x) for x in lines) >= max_len:
            break
    joined = " ".join(" ".join(lines).split()).strip()
    joined = "".join(
        ch for ch in joined
        if ord(ch) >= 32 and not (127 <= ord(ch) <= 159) and unicodedata.category(ch) != "Cf"
    )
    joined = " ".join(joined.split()).strip()
    if len(joined) > max_len:
        joined = joined[:max_len].rstrip()
    return joined


def _parse_transcript_full(path, conv_id):
    """Parse transcript JSONL once into raw summary metadata + normalized display items."""
    raw_bytes = path.read_bytes()
    items = []
    pending_calls = deque()  # (tool_use_id, tool_name, normalized_args)
    children = {}             # child_conv_id -> role_hint

    first_label = None
    is_council_internal = False
    system_label = None
    inferred_parent_id = None
    latest_model = None
    existing_cwd = None
    plausible_cwd = None
    started_at = None
    updated_at = None
    last_status = ""
    last_assistant_text = ""

    # Per-turn active timing: completed_turn_s sums closed turns (user input -> last
    # event) so idle gaps between turns never count; the open turn is tracked by
    # turn_start_epoch / turn_last_epoch for live duration.
    completed_turn_s = 0.0
    turn_start_epoch = None
    turn_start_iso = None
    turn_last_epoch = None

    total_inp = 0
    total_cr = 0
    total_out = 0
    last_turn_ctx = 0

    for line_idx, raw_line in enumerate(raw_bytes.splitlines()):
        text_line = raw_line.decode("utf-8", errors="replace").strip()
        if not text_line:
            continue
        try:
            obj = json.loads(text_line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue

        ev_type = obj.get("type")
        ev_status = obj.get("status")
        if isinstance(ev_status, str):
            last_status = ev_status.strip().upper()
        ts = _normalize_ts(obj.get("created_at"))
        if ts:
            if started_at is None:
                started_at = ts
            updated_at = ts

        if ev_type != "USER_INPUT" and ts:
            # Non-user events extend the active turn window (or seed it when a
            # transcript opens without an explicit user message).
            _ts_e = _ts_epoch(ts)
            if _ts_e is not None:
                if turn_start_epoch is None:
                    turn_start_epoch = _ts_e
                    turn_start_iso = ts
                turn_last_epoch = _ts_e if turn_last_epoch is None else max(turn_last_epoch, _ts_e)

        if ev_type == "USER_INPUT":
            source = obj.get("source")
            if source not in (None, "", "USER_EXPLICIT"):
                continue
            cleaned = _clean_user_text(obj.get("content"))
            if not cleaned:
                continue
            if ts:
                _ts_e = _ts_epoch(ts)
                if _ts_e is not None:
                    if (
                        turn_start_epoch is not None
                        and turn_last_epoch is not None
                        and turn_last_epoch > turn_start_epoch
                    ):
                        completed_turn_s += (turn_last_epoch - turn_start_epoch)
                    turn_start_epoch = _ts_e
                    turn_start_iso = ts
                    turn_last_epoch = _ts_e
            if first_label is None:
                first_label = _clip(" ".join(cleaned.split()), 100)
                is_council_internal = is_council_internal_prompt(cleaned)
            items.append({
                "kind": "user",
                "sender": "You",
                "text": cleaned,
                "timestamp": ts or obj.get("created_at"),
            })

        elif ev_type == "PLANNER_RESPONSE":
            model = obj.get("model")
            if isinstance(model, str) and model.strip():
                latest_model = model.strip()

            inp = int(obj.get("input_tokens") or 0)
            cr = int(obj.get("cache_read_tokens") or 0)
            out = int(obj.get("output_tokens") or 0)
            total_inp += inp
            total_cr += cr
            total_out += out
            if inp or cr:
                last_turn_ctx = inp + cr

            thinking = obj.get("thinking")
            if isinstance(thinking, str) and thinking.strip():
                items.append({
                    "kind": "thinking",
                    "text": thinking.strip(),
                    "timestamp": ts or obj.get("created_at"),
                })

            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                last_assistant_text = content
                items.append({
                    "kind": "assistant",
                    "text": content,
                    "model": latest_model or "antigravity-pro",
                    "timestamp": ts or obj.get("created_at"),
                })

            tool_calls = obj.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc_idx, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    tc_name = str(tc.get("name") or "Tool")
                    raw_args = tc.get("args") if "args" in tc else tc.get("input")
                    args = _normalize_tool_args(raw_args)
                    if existing_cwd is None:
                        ex_d, pl_d = _infer_cwd_from_args(args)
                        if ex_d:
                            existing_cwd = ex_d
                        if pl_d and plausible_cwd is None:
                            plausible_cwd = pl_d
                    tool_use_id = "ag-%d-%d" % (line_idx, tc_idx)
                    pending_calls.append((tool_use_id, tc_name, args))
                    skill_name = detect_skill_invocation(tc_name, args)
                    item = {
                        "kind": "tool_use",
                        "tool_use_id": tool_use_id,
                        "name": tc_name,
                        "input": args,
                        "summary": ("Skill %s" % skill_name) if skill_name else _tool_summary(tc_name, args),
                        "timestamp": ts or obj.get("created_at"),
                    }
                    if skill_name:
                        item["skill_name"] = skill_name
                    items.append(item)

        elif ev_type == "GENERIC":
            raw_content = obj.get("content")
            result_text = raw_content if isinstance(raw_content, str) else (
                "" if raw_content is None else json.dumps(raw_content, ensure_ascii=False)
            )
            paired_id = None
            paired_name = None
            paired_args = None
            if pending_calls:
                paired_id, paired_name, paired_args = pending_calls.popleft()

            child_id = _extract_subagent_child_id(result_text, conv_id)
            if child_id:
                role_hint = ""
                if paired_name == "invoke_subagent" and isinstance(paired_args, dict):
                    raw_role = paired_args.get("Role") or paired_args.get("role")
                    if isinstance(raw_role, str):
                        role_hint = raw_role.strip()
                if child_id not in children or role_hint:
                    children[child_id] = role_hint

            is_error = str(ev_status or "").strip().upper() in _ERROR_STATUSES
            items.append({
                "kind": "tool_result",
                "tool_use_id": paired_id,
                "content": result_text,
                "is_error": is_error,
                "timestamp": ts or obj.get("created_at"),
            })

        elif ev_type == "SYSTEM_MESSAGE":
            raw_sys = obj.get("content")
            if isinstance(raw_sys, str) and raw_sys:
                if inferred_parent_id is None and first_label is None:
                    m_sender = _SYS_MSG_SENDER_RE.search(raw_sys)
                    if m_sender:
                        cand_parent = m_sender.group(1).strip()
                        if cand_parent != conv_id and ".." not in cand_parent and _CONV_ID_RE.match(cand_parent):
                            inferred_parent_id = cand_parent
                if system_label is None and first_label is None:
                    m_content = _SYS_MSG_CONTENT_RE.search(raw_sys)
                    if m_content:
                        cleaned_sys = " ".join(m_content.group(1).split()).strip()
                        if cleaned_sys:
                            system_label = _clip(cleaned_sys, 100)
            continue

        elif ev_type == "CHECKPOINT":
            continue

    total_in = total_inp + total_cr
    total_tokens = total_in + total_out
    cache_hit_pct = round((total_cr / total_in) * 100.0, 1) if total_in > 0 else 0.0
    context_pct = round((last_turn_ctx / DEFAULT_CONTEXT_WINDOW) * 100.0, 1) if last_turn_ctx > 0 else 0.0

    stats = {
        "input_tokens": total_inp,
        "cache_read_tokens": total_cr,
        "cache_write_tokens": 0,
        "output_tokens": total_out,
        "total_tokens": total_tokens,
        "cache_hit_pct": cache_hit_pct,
        "est_cost_usd": 0.0,
        "provider": "Antigravity (IDE)",
        "is_local": False,
        "is_subscription": True,
        "cost_is_sampled": False,
        "context_used_tokens": last_turn_ctx,
        "context_window_tokens": DEFAULT_CONTEXT_WINDOW,
        "context_pct": context_pct,
    }

    summary = {
        "conv_id": conv_id,
        "model": latest_model or "antigravity-pro",
        "label": first_label or system_label or conv_id[:12],
        "is_council_internal": bool(is_council_internal),
        "cwd": existing_cwd or plausible_cwd,
        "started_at": started_at,
        "updated_at": updated_at,
        "last_status": last_status,
        "stats": stats,
        "children": children,
        "inferred_parent_id": inferred_parent_id,
        "last_assistant_snippet": _extract_assistant_snippet(last_assistant_text),
        "completed_turn_s": completed_turn_s,
        "active_turn_started_at": turn_start_iso,
        "active_turn_start_epoch": turn_start_epoch,
        "active_turn_last_epoch": turn_last_epoch,
    }
    return summary, items


def _load_cached_summary(path, conv_id):
    """Return (summary_dict, stat) using mtime_ns+size cache."""
    stat = path.stat()
    path_str = str(path)
    sig = (stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(path_str)
        if cached and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2], stat

    summary, items = _parse_transcript_full(path, conv_id)
    with _CACHE_LOCK:
        _SUMMARY_CACHE[path_str] = (sig[0], sig[1], summary)
        _ITEMS_CACHE[path_str] = (sig[0], sig[1], items)
    return summary, stat


def _load_cached_items(path, conv_id):
    """Return (items_list, summary_dict, stat) using mtime_ns+size cache."""
    stat = path.stat()
    path_str = str(path)
    sig = (stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        cached_items = _ITEMS_CACHE.get(path_str)
        cached_summary = _SUMMARY_CACHE.get(path_str)
        if (
            cached_items and cached_items[0] == sig[0] and cached_items[1] == sig[1]
            and cached_summary and cached_summary[0] == sig[0] and cached_summary[1] == sig[1]
        ):
            return cached_items[2], cached_summary[2], stat

    summary, items = _parse_transcript_full(path, conv_id)
    with _CACHE_LOCK:
        _SUMMARY_CACHE[path_str] = (sig[0], sig[1], summary)
        _ITEMS_CACHE[path_str] = (sig[0], sig[1], items)
    return items, summary, stat


def _build_session_dict(summary, stat, parent_conv_id=None, role_hint="", now_ts=None):
    """Construct a WolfeDen session dict from a cached transcript summary + parent link."""
    conv_id = summary["conv_id"]
    is_subagent = bool(parent_conv_id)
    role = "pup" if is_subagent else "alpha"
    model = summary["model"] or "antigravity-pro"
    label = summary["label"] or conv_id[:12]
    now = time.time() if now_ts is None else now_ts
    last_status = str(summary["last_status"] or "").strip().upper()
    mtime_age = max(0.0, now - stat.st_mtime)
    is_running = (
        (mtime_age <= RUNNING_RECENT_SECONDS)
        or (last_status not in _DONE_STATUSES and mtime_age <= RUNNING_STALE_SECONDS)
    )

    started_at = summary["started_at"] or _epoch_iso(stat.st_ctime)
    updated_at = summary["updated_at"] or _epoch_iso(stat.st_mtime)

    # Active duration = completed turns + the open turn, excluding idle gaps between
    # turns; a running session adds elapsed time of the in-flight turn so far.
    completed_s = float(summary.get("completed_turn_s") or 0.0)
    t_start = summary.get("active_turn_start_epoch")
    t_last = summary.get("active_turn_last_epoch")
    t_start = float(t_start) if isinstance(t_start, (int, float)) and not isinstance(t_start, bool) else None
    t_last = float(t_last) if isinstance(t_last, (int, float)) and not isinstance(t_last, bool) else None
    cur_turn_s = max(0.0, t_last - t_start) if (t_start is not None and t_last is not None) else 0.0
    if is_running and t_start is not None:
        active_dur_s = completed_s + max(cur_turn_s, max(0.0, now - t_start))
    else:
        active_dur_s = completed_s + cur_turn_s

    stats = dict(summary["stats"])
    out_tokens = int(stats.get("output_tokens") or 0)
    if active_dur_s >= 0.2 and out_tokens > 0:
        rate = out_tokens / active_dur_s
        if math.isfinite(rate) and round(rate, 2) >= 0.05:
            stats["effective_duration_s"] = round(active_dur_s, 3)
            stats["tok_per_sec"] = round(rate, 2)
            stats["tok_per_sec_source"] = "effective"

    return {
        "id": "antigravity:" + conv_id,
        "source": "antigravity",
        "run_id": None,
        "session_id": conv_id,
        "parent_session_id": parent_conv_id,
        "parent_id": ("antigravity:" + parent_conv_id) if parent_conv_id else None,
        "is_subagent": is_subagent,
        "role": role,
        "provider_id": "antigravity",
        "pack_id": "neon",
        "model": model,
        "resolved_model": model,
        "label": label,
        "display_title": _format_display_title(label, conv_id, is_subagent, role_hint=role_hint),
        "cwd": summary["cwd"],
        "status": "running" if is_running else "idle",
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": None,
        "duration_s": round(active_dur_s, 1) if active_dur_s >= 0.1 else None,
        "turn_started_at": summary.get("active_turn_started_at") if is_running else None,
        "completed_duration_s": round(completed_s, 3) if completed_s > 0 else None,
        "exit_code": None,
        "permission_mode": None,
        "effort": None,
        "sender": None,
        "is_warm": False,
        "warm_turns": 0,
        "uses_claude_model": False,
        "has_fallback_credit": False,
        "rate_limit_hit": False,
        "rate_limit_mtime": None,
        "stats": stats,
        "compaction_count": 0,
        "last_compacted_at": None,
        "has_pending_compaction": False,
        "last_assistant_snippet": summary.get("last_assistant_snippet") or "",
        "is_council_internal": bool(summary.get("is_council_internal")),
        "can_reply": False,
        "can_stop": False,
    }


def _scan_brain_summaries(roots, limit=None):
    """Scan `<root>/*/.system_generated/logs/transcript.jsonl` across root(s) into (parsed_list, parent_map)."""
    if isinstance(roots, (list, tuple, set)):
        root_list = [pathlib.Path(r) for r in roots if r is not None]
    else:
        root_list = [pathlib.Path(roots)]

    candidates_by_id = {}  # conv_id -> (st_mtime_ns, conv_id, transcript_path)

    for root in root_list:
        if not root.is_dir():
            continue
        try:
            base = root.resolve()
            entries = list(base.iterdir())
        except OSError:
            continue

        for conv_dir in entries:
            conv_id = conv_dir.name
            if not _CONV_ID_RE.match(conv_id) or ".." in conv_id:
                continue
            try:
                transcript = (conv_dir / ".system_generated" / "logs" / "transcript.jsonl").resolve()
                if transcript == base or base not in transcript.parents:
                    continue
                if not transcript.is_file():
                    continue
                stat = transcript.stat()
            except OSError:
                continue
            existing = candidates_by_id.get(conv_id)
            if existing is None or stat.st_mtime_ns > existing[0]:
                candidates_by_id[conv_id] = (stat.st_mtime_ns, conv_id, transcript)

    candidates = list(candidates_by_id.values())
    if limit is not None:
        try:
            cap = max(0, int(limit))
        except (TypeError, ValueError):
            cap = 80
        if cap == 0:
            return [], {}
        candidates.sort(key=lambda item: item[0], reverse=True)
        candidates = candidates[:max(cap * 2, cap + 40)]

    parsed_by_id = {}  # conv_id -> (summary, stat)
    parent_map = {}    # child_conv_id -> (parent_conv_id, child_role_hint)

    for _mtime_ns, conv_id, transcript in candidates:
        try:
            summary, stat = _load_cached_summary(transcript, conv_id)
        except OSError:
            continue
        existing = parsed_by_id.get(conv_id)
        if existing is None or stat.st_mtime_ns > existing[1].st_mtime_ns:
            parsed_by_id[conv_id] = (summary, stat)

    parsed = list(parsed_by_id.values())

    def _creates_cycle(child_id, cand_parent_id):
        if cand_parent_id == child_id:
            return True
        cur = cand_parent_id
        seen = {child_id}
        while cur:
            if cur in seen:
                return True
            seen.add(cur)
            p_info = parent_map.get(cur)
            cur = p_info[0] if p_info else None
        return False

    for summary, _stat in parsed:
        conv_id = summary["conv_id"]
        for child_id, role_hint in summary["children"].items():
            if not _CONV_ID_RE.match(child_id) or ".." in child_id:
                continue
            if _creates_cycle(child_id, conv_id):
                continue
            if child_id not in parent_map or role_hint:
                parent_map[child_id] = (conv_id, role_hint)

    for summary, _stat in parsed:
        conv_id = summary["conv_id"]
        inferred = summary.get("inferred_parent_id")
        if (
            inferred
            and ".." not in inferred
            and conv_id not in parent_map
            and not _creates_cycle(conv_id, inferred)
        ):
            parent_map[conv_id] = (inferred, "")

    return parsed, parent_map


def list_antigravity_sessions(brain_dir=None, limit=80, include_council_internal=False, include_desktop=False):
    """Discover Antigravity transcripts (CLI always; Desktop IDE opt-in via include_desktop=True)."""
    roots = [r for r in _brain_roots(brain_dir, include_desktop=include_desktop) if r.is_dir()]
    if not roots:
        return []

    parsed, parent_map = _scan_brain_summaries(roots, limit=limit)
    council_conv_ids = set()
    if not include_council_internal:
        for summary, _stat in parsed:
            if summary.get("is_council_internal") or is_council_internal_prompt(summary.get("label")):
                council_conv_ids.add(summary["conv_id"])

    def _has_council_ancestor(cid):
        if cid in council_conv_ids:
            return True
        seen = {cid}
        cur = parent_map.get(cid)
        while cur:
            pid = cur[0]
            if pid in council_conv_ids:
                return True
            if not pid or pid in seen:
                break
            seen.add(pid)
            cur = parent_map.get(pid)
        return False

    now_ts = time.time()
    sessions = []
    for summary, stat in parsed:
        conv_id = summary["conv_id"]
        if not include_council_internal and _has_council_ancestor(conv_id):
            continue
        parent_info = parent_map.get(conv_id)
        parent_conv_id = parent_info[0] if parent_info else None
        role_hint = parent_info[1] if parent_info else ""
        sessions.append(_build_session_dict(
            summary,
            stat,
            parent_conv_id=parent_conv_id,
            role_hint=role_hint,
            now_ts=now_ts,
        ))

    sessions.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
    if limit is not None:
        try:
            cap = max(0, int(limit))
        except (TypeError, ValueError):
            cap = 80
        sessions = sessions[:cap]
    return sessions


def read_antigravity_items(conv_id, after=0, brain_dir=None, include_desktop=False):
    """Return `(meta, items[after:], total)` for a single Antigravity conversation."""
    path = _resolve_transcript_path(conv_id, brain_dir=brain_dir, include_desktop=include_desktop)
    try:
        items, summary, stat = _load_cached_items(path, conv_id)
    except OSError as exc:
        raise LookupError("conversation transcript not found") from exc

    roots = _brain_roots(brain_dir, include_desktop=include_desktop)
    _parsed, parent_map = _scan_brain_summaries(roots)
    parent_info = parent_map.get(conv_id)
    parent_conv_id = parent_info[0] if parent_info else None
    role_hint = parent_info[1] if parent_info else ""
    meta = _build_session_dict(summary, stat, parent_conv_id=parent_conv_id, role_hint=role_hint)

    try:
        offset = max(0, int(after))
    except (TypeError, ValueError):
        offset = 0

    sliced = [dict(item) for item in items[offset:]]
    return meta, sliced, len(items)


def conversation_service_available():
    """Return True iff ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are both set."""
    addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    token = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    return bool(addr and token)


def create_antigravity_conversation(prompt, title="", model="flash"):
    """Create an Antigravity conversation via Connect RPC when env vars are configured."""
    addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    token = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not addr or not token:
        raise RuntimeError("Antigravity ConversationService env vars not set")

    base = addr.rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    url = base + "/product.v1.ConversationService/CreateConversation"

    payload = {"prompt": str(prompt or "")}
    if title:
        payload["title"] = str(title)
    if model:
        payload["model"] = str(model)

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise RuntimeError("Antigravity ConversationService request failed: %s" % exc) from exc

    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("Invalid JSON from Antigravity ConversationService") from exc
    return data if isinstance(data, dict) else {"result": data}
