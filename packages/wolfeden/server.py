#!/usr/bin/env python3
"""WolfeDen server: a warm, stdlib-only local UI for packrun workers and
native Claude Code sessions.

Endpoints:
    GET  /                                   -> packages/wolfeden/index.html
    GET  /api/sessions                       -> {"sessions": [...]} newest first
    GET  /api/usage?window=24h|7d|all        -> usage & cost breakdown by model
    GET  /api/sessions/<encoded_id>?after=n  -> {"meta": {...}, "items": [...], "total": n}
    POST /api/sessions/<encoded_id>/reply    -> {"message": "...", "model"?, "effort"?} -> 202
    POST /api/sessions/<encoded_id>/stop     -> stop running process tree -> 200 / 409
    POST /api/runs/launch                    -> {model, cwd, permission_mode, effort?, label, prompt} -> 202

Binds to 127.0.0.1 by default. Never reads .env or credential files.
"""
import argparse
import base64
import ctypes
import datetime
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PACKRUN_DIR = ROOT / "packages" / "packrun"
RUNS_DIR = PACKRUN_DIR / "runs"
RUN_WORKER = PACKRUN_DIR / "packrun.ps1"
INDEX_HTML = HERE / "index.html"
ASSETS_DIR = HERE / "assets"
PROJECTS_DIR = pathlib.Path.home() / ".claude" / "projects"

ASSET_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

# Optional extra run directories passed via --extra-runs-dir (read-only fallback for legacy runs).
EXTRA_RUNS_DIRS = []

ALLOWED_MODELS = ("deepseek", "glm", "glm-pro", "local-qwen", "local-vllm")
ALLOWED_PERMISSION_MODES = ("acceptEdits", "plan", "default")
ALLOWED_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")
ALLOWED_CLAUDE_MODELS = ("", "opus", "sonnet", "fable", "haiku")

# Maps canonical "claude:..." session id -> PID spawned by WolfeDen.
_ACTIVE_CLAUDE_PROCS = {}

MAX_CLAUDE_SESSIONS = 60
CLAUDE_WINDOW_HOURS = 72
RUNNING_RECENT_SECONDS = 15

# Strict id pattern for run ids and Claude session ids (no separators, no traversal).
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Windows process flags / constants
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_ts(value):
    """Parse an ISO-8601 string into an aware UTC datetime (or None)."""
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
    return parsed.astimezone(datetime.timezone.utc)


def _pid_alive(pid):
    """True if the process for this PID is still running (Windows-aware)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _valid_claude_model(value):
    if value in ALLOWED_CLAUDE_MODELS:
        return True
    return isinstance(value, str) and value.startswith("claude-") and bool(_ID_RE.match(value))


def _kill_pid_tree(pid):
    """Terminate a process and all its children (Windows-aware)."""
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _claude_active_pid(session_key):
    pid = _ACTIVE_CLAUDE_PROCS.get(session_key)
    if pid and _pid_alive(pid):
        return pid
    _ACTIVE_CLAUDE_PROCS.pop(session_key, None)
    return None


def _write_temp_text(text, suffix=".md"):
    """Write UTF-8 (no BOM) text to a temp file and return its path."""
    fd, name = tempfile.mkstemp(prefix="wolfeden-", suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return name


def _all_runs_dirs():
    dirs = [RUNS_DIR]
    for extra in EXTRA_RUNS_DIRS:
        if extra not in dirs:
            dirs.append(extra)
    return dirs


def _find_harness_files(run_id):
    for rdir in _all_runs_dirs():
        meta_path = rdir / ("%s.meta.json" % run_id)
        if meta_path.is_file():
            return meta_path, rdir / ("%s.events.jsonl" % run_id)
    return RUNS_DIR / ("%s.meta.json" % run_id), RUNS_DIR / ("%s.events.jsonl" % run_id)


# --- pricing, roles, smart titles & usage stats ----------------------------------------

# (input_per_1m, cache_read_per_1m, cache_write_per_1m, output_per_1m)
_MODEL_RATES = [
    ("deepseek", (0.15, 0.03, 0.15, 0.50), "OpenRouter", False, False),
    ("glm-5.3", (0.15, 0.03, 0.15, 0.50), "OpenRouter", False, False),
    ("glm-flash", (0.15, 0.03, 0.15, 0.50), "OpenRouter", False, False),
    ("glm-5.4", (1.40, 0.26, 1.40, 4.40), "OpenRouter", False, False),
    ("glm-pro", (1.40, 0.26, 1.40, 4.40), "OpenRouter", False, False),
    ("glm", (1.40, 0.26, 1.40, 4.40), "OpenRouter", False, False),
    ("qwen", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("vllm", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("ollama", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("local-", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("opus", (15.0, 1.50, 18.75, 75.0), "Claude Sub", False, True),
    ("fable", (10.0, 1.00, 12.50, 50.0), "Claude Sub", False, True),
    ("sonnet", (3.0, 0.30, 3.75, 15.0), "Claude Sub", False, True),
    ("haiku", (0.80, 0.08, 1.00, 4.00), "Claude Sub", False, True),
]


def _rate_for_model(model, resolved_model=None):
    text = ("%s %s" % (resolved_model or "", model or "")).lower()
    for needle, rates, provider, is_local, is_sub in _MODEL_RATES:
        if needle in text:
            return rates, provider, is_local, is_sub
    return (1.0, 0.10, 1.0, 3.0), "Other", False, False


def _short_model_label(model, resolved_model=None):
    raw = resolved_model or model or "unknown"
    text = str(raw)
    if text.startswith("OpenRouter/"):
        text = text[len("OpenRouter/"):]
    if text.endswith("[1m]"):
        text = text[:-4]
    return text


def _compute_usage_stats(model, resolved_model, raw_usage, total_cost_override=None, sampled=False):
    u = raw_usage if isinstance(raw_usage, dict) else {}
    inp = int(u.get("input_tokens") or 0)
    cw = int(u.get("cache_creation_input_tokens") or 0)
    cr = int(u.get("cache_read_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    total_in = inp + cw + cr
    total_tokens = total_in + out
    cache_hit_pct = round((cr / total_in) * 100.0, 1) if total_in > 0 else 0.0

    (r_in, r_cr, r_cw, r_out), provider, is_local, is_sub = _rate_for_model(model, resolved_model)
    if is_local:
        est_cost = 0.0
    elif total_cost_override is not None and float(total_cost_override) > 0:
        est_cost = float(total_cost_override)
    else:
        est_cost = (inp * r_in + cr * r_cr + cw * r_cw + out * r_out) / 1_000_000.0

    return {
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "output_tokens": out,
        "total_tokens": total_tokens,
        "cache_hit_pct": cache_hit_pct,
        "est_cost_usd": round(est_cost, 4),
        "cost_is_sampled": bool(sampled),
        "provider": provider,
        "is_local": is_local,
        "is_subscription": is_sub,
    }


def _accumulate_message_usage(target, seen_ids, obj):
    if obj.get("type") != "assistant":
        return
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return
    u = msg.get("usage")
    if not isinstance(u, dict):
        return
    mid = msg.get("id") or obj.get("uuid")
    if mid:
        if mid in seen_ids:
            return
        seen_ids.add(mid)
    target["input_tokens"] += int(u.get("input_tokens") or 0)
    target["cache_creation_input_tokens"] += int(u.get("cache_creation_input_tokens") or 0)
    target["cache_read_input_tokens"] += int(u.get("cache_read_input_tokens") or 0)
    target["output_tokens"] += int(u.get("output_tokens") or 0)


_harness_usage_cache = {}


def _harness_live_usage(events_path):
    """Aggregate assistant message usage from a harness .events.jsonl (cached by mtime/size)."""
    try:
        stat = events_path.stat()
    except OSError:
        return {}
    key = (stat.st_mtime, stat.st_size)
    cached = _harness_usage_cache.get(str(events_path))
    if cached and cached[0] == key:
        return cached[1]
    acc = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    seen_ids = set()
    try:
        raw = events_path.read_bytes()
    except OSError:
        return acc
    for obj in _iter_json_lines(raw):
        _accumulate_message_usage(acc, seen_ids, obj)
    _harness_usage_cache[str(events_path)] = (key, acc)
    return acc


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_BOILERPLATE_PREFIX_RE = re.compile(
    r"^(?:"
    r"you(?:'re|\s+are)\s+(?:the\s+|a\s+)?(?:team\s+lead|orchestrator|manager|reviewer|read-only\s+(?:code\s+)?reviewer|builder|agent|worker)[^.\n:]*[.\n:]*\s*|"
    r"read-only\s+code\s+review\s+of\s+|"
    r"below\s+is\s+a\s+|"
    r"take\s+a\s+look\s+at\s+(?:our\s+|the\s+)?|"
    r"please\s+|can\s+you\s+"
    r")+",
    re.I,
)
_STOPWORDS = {
    "the", "a", "an", "of", "on", "in", "for", "to", "and", "or", "is", "are", "was", "were",
    "be", "been", "with", "from", "by", "at", "as", "that", "this", "these", "those", "it",
    "its", "our", "your", "my", "we", "you", "they", "them", "their", "one", "two", "three",
    "small", "team", "repo", "repository", "project", "code", "coding", "agents", "agent",
    "tell", "me", "why", "might", "have", "either", "about", "into", "first", "read", "claude",
    "claudemd", "docs", "changes", "change", "file", "files", "commit", "branch", "pull",
    "request", "working", "work", "wolfepack", "wolfe", "when", "seems", "like", "feel",
    "free", "below", "also", "just", "here", "what", "how", "there", "some", "any",
}


def _clean_custom_title(title):
    text = " ".join(str(title or "").split()).strip()
    if not text or _UUID_RE.match(text):
        return ""
    # Strip trailing parenthetical if title is long, e.g. "Start Theo · Cutting Room (Trio-F3 Design)".
    if text.lower().startswith("start ") and len(text) > 12:
        rest = text[6:].strip()
        if rest.lower().startswith("the "):
            rest = rest[4:].strip()
        text = rest
    if ":" in text and len(text) > 32:
        head, tail = text.split(":", 1)
        if len(head.strip()) >= 8 and len(head.strip()) <= 30:
            text = head.strip()
        elif len(tail.strip()) >= 6:
            text = tail.strip()
    if "(" in text and len(text) > 28:
        before = text.split("(", 1)[0].strip()
        if len(before) >= 8:
            text = before
    return text if len(text) <= 36 else text[:33].rstrip() + "..."


def _detect_role(source, label, custom_title="", explicit_role=None, is_subagent=False):
    if explicit_role in ("wolfe", "manager", "worker", "reviewer"):
        return explicit_role
    combined = ("%s %s" % (custom_title or "", label or "")).lower()
    if not is_subagent and source == "claude":
        if "wolfe" in combined or "you're the orchestrator" in combined or "team lead" in combined:
            return "wolfe"
    if "reviewer" in combined or "code review" in combined or "read-only code review" in combined:
        return "reviewer"
    if "manager" in combined or "design team" in combined or "architect" in combined or "planner" in combined:
        return "manager"
    return "worker"


def _smart_title(custom_title, raw_label, role, fallback_id=""):
    ct = _clean_custom_title(custom_title)
    if ct:
        return ct[0].upper() + ct[1:] if len(ct) > 1 else ct.upper()

    raw = " ".join(str(raw_label or "").split()).strip()
    if raw and not _UUID_RE.match(raw):
        low = raw.lower()
        is_brief = (
            low.startswith("you are ")
            or low.startswith("you're ")
            or low.startswith("read-only ")
            or low.startswith("we're running ")
            or len(raw) > 42
        )
        if not is_brief:
            return raw

        pr_match = re.search(r"\bPR\s*#?(\d+)\b", raw, re.I)
        if pr_match:
            suffix = "Review" if role == "reviewer" else "Task"
            return "PR %s %s" % (pr_match.group(1), suffix)

        # Look for an explicit named agent at the start ("Callie is the tagger...").
        name_match = re.match(r"^([A-Z][a-z]{2,14})\s+(?:is|runs|leads|handles)\b", raw)
        if name_match and name_match.group(1).lower() not in ("this", "that", "here", "there"):
            agent_name = name_match.group(1)
            rest_words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*", raw[name_match.end():])
            picked = [w for w in rest_words if w.lower() not in _STOPWORDS][:2]
            if picked:
                return "%s · %s" % (agent_name, " ".join(w.capitalize() for w in picked))
            return agent_name

        stripped = _BOILERPLATE_PREFIX_RE.sub("", raw)
        stripped = re.sub(r"\([^)]{0,120}\)", " ", stripped)
        tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]*", stripped or raw)
        picked = []
        for tok in tokens:
            low_t = tok.lower()
            if low_t in _STOPWORDS or len(low_t) <= 1 or _UUID_RE.match(tok):
                continue
            if low_t not in [p.lower() for p in picked]:
                picked.append(tok)
            if len(picked) == 3:
                break
        if picked:
            phrase = " ".join(w if w.isupper() else w.capitalize() for w in picked)
            return phrase
        if role == "wolfe":
            return "Wolfe Orchestrator"
        if role == "manager":
            return "Agent Team Manager"
        if role == "reviewer":
            return "PR Code Reviewer"

    return str(fallback_id or "Agent Session")[:24]


def _repo_root(cwd):
    if not cwd:
        return ""
    norm = str(cwd).replace("\\", "/").rstrip("/")
    idx = norm.lower().find("/.claude/worktrees/")
    if idx != -1:
        norm = norm[:idx]
    return norm.lower()


# --- session listing -----------------------------------------------------------------


def _enrich_harness_entry(meta, key):
    meta_dict = dict(meta)
    run_id = meta_dict.get("run_id") or key
    status = meta_dict.get("status")
    if status == "running" and not _pid_alive(meta_dict.get("pid")):
        status = "stopped"
    session_id = meta_dict.get("session_id") or None
    cwd = meta_dict.get("cwd") or None
    model = meta_dict.get("model")
    resolved_model = meta_dict.get("resolved_model")
    label = _coerce_text(meta_dict.get("label")) or run_id
    usage_wrap = meta_dict.get("usage") if isinstance(meta_dict.get("usage"), dict) else {}
    raw_u = usage_wrap.get("usage") if isinstance(usage_wrap.get("usage"), dict) else None
    cost_override = usage_wrap.get("total_cost_usd")
    if raw_u is None:
        _, events_path = _find_harness_files(run_id)
        raw_u = _harness_live_usage(events_path)
    stats = _compute_usage_stats(model, resolved_model, raw_u, total_cost_override=cost_override, sampled=False)
    role = _detect_role("harness", label, explicit_role=meta_dict.get("role"))
    display_title = _smart_title("", label, role, fallback_id=run_id)
    return {
        "id": "harness:%s" % run_id,
        "source": "harness",
        "run_id": run_id,
        "session_id": session_id,
        "parent_session_id": meta_dict.get("parent_session_id"),
        "parent_id": None,
        "sender": meta_dict.get("sender") or "orchestrator",
        "role": role,
        "label": label,
        "display_title": display_title,
        "model": model,
        "resolved_model": resolved_model,
        "cwd": cwd,
        "permission_mode": meta_dict.get("permission_mode"),
        "effort": meta_dict.get("effort") or None,
        "status": status,
        "started_at": meta_dict.get("started_at"),
        "updated_at": meta_dict.get("updated_at") or meta_dict.get("started_at"),
        "finished_at": meta_dict.get("finished_at"),
        "duration_s": meta_dict.get("duration_s"),
        "exit_code": meta_dict.get("exit_code"),
        "usage": meta_dict.get("usage"),
        "stats": stats,
        "is_subagent": False,
        "can_reply": bool(session_id and cwd),
        "can_stop": bool(status == "running"),
    }


def _list_harness_sessions():
    sessions = []
    seen = set()
    for rdir in _all_runs_dirs():
        if not rdir.is_dir():
            continue
        for path in rdir.glob("*.meta.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            run_id = meta.get("run_id") or path.name[: -len(".meta.json")]
            if run_id in seen:
                continue
            seen.add(run_id)
            sessions.append(_enrich_harness_entry(meta, run_id))
    return sessions


# Transcripts can be gigabytes, so listings only read bounded head/tail windows.
HEAD_BYTES = 262144
TAIL_BYTES = 262144
LABEL_SEARCH_BYTES = 4194304
LIST_CACHE_SECONDS = 10.0

_scan_cache = {}
_walk_cache = {"at": 0.0, "files": []}


def _tail_bytes(path, limit):
    """Return up to `limit` bytes from the end of the file."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > limit:
            handle.seek(size - limit)
            return handle.read(limit)
        return handle.read()


def _iter_json_lines(raw):
    """Yield parsed JSON objects from raw bytes; skip partial/broken lines."""
    for line in raw.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def _claude_line_ts(obj):
    ts = _parse_ts(obj.get("timestamp"))
    if ts is not None:
        return _iso(ts)
    return None


def _user_text_of(message):
    """Extract human-typed text from a user message's content (string or blocks)."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                value = block.get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)
    return ""


def _first_user_prompt(obj):
    """Return the label text for a user line, or None if it is not a real prompt."""
    if obj.get("type") != "user" or obj.get("isMeta") or obj.get("isCompactSummary"):
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    text = _user_text_of(message).strip()
    if not text or text.startswith("<"):
        return None
    one_line = " ".join(text.split())
    if len(one_line) > 100:
        one_line = one_line[:100]
    return one_line


def _walk_transcripts():
    """List (mtime, path) for every transcript under PROJECTS_DIR, cached briefly."""
    now = time.monotonic()
    if _walk_cache["files"] and now - _walk_cache["at"] < LIST_CACHE_SECONDS:
        return _walk_cache["files"]
    found = []
    stack = [str(PROJECTS_DIR)]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.name.endswith(".jsonl"):
                            info = entry.stat(follow_symlinks=False)
                            found.append((info.st_mtime, entry.path, info.st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    _walk_cache["files"] = found
    _walk_cache["at"] = now
    return found


def _scan_claude_file(path):
    """Read head/tail of a native transcript to build its listing entry."""
    if not isinstance(path, pathlib.Path):
        path = pathlib.Path(path)
    try:
        stat = path.stat()
    except OSError:
        return None
    cache_key = (stat.st_mtime, stat.st_size)
    cached = _scan_cache.get(str(path))
    if cached and cached[0] == cache_key:
        return cached[1]
    with path.open("rb") as handle:
        head = handle.read(HEAD_BYTES)
    tail = _tail_bytes(path, TAIL_BYTES)
    session_id = None
    cwd = None
    model = None
    label = None
    custom_title = None
    started_at = None
    last_ts = None
    acc_usage = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    seen_msg_ids = set()

    for obj in _iter_json_lines(head):
        if session_id is None and isinstance(obj.get("sessionId"), str):
            session_id = obj["sessionId"]
        if cwd is None and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"]
        elif custom_title is None and obj.get("type") == "agent-name" and isinstance(obj.get("agentName"), str):
            custom_title = obj["agentName"]
        if label is None:
            candidate = _first_user_prompt(obj)
            if candidate:
                label = candidate
        if started_at is None:
            started_at = _claude_line_ts(obj)
        _accumulate_message_usage(acc_usage, seen_msg_ids, obj)

    for obj in _iter_json_lines(tail):
        ts = _claude_line_ts(obj)
        if ts:
            last_ts = ts
        if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"]
        elif obj.get("type") == "agent-name" and isinstance(obj.get("agentName"), str) and not custom_title:
            custom_title = obj["agentName"]
        if model is None and obj.get("type") == "assistant":
            message = obj.get("message")
            if isinstance(message, dict) and isinstance(message.get("model"), str):
                model = message["model"]
        if session_id is None and isinstance(obj.get("sessionId"), str):
            session_id = obj["sessionId"]
        if cwd is None and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        _accumulate_message_usage(acc_usage, seen_msg_ids, obj)

    if label is None and stat.st_size > HEAD_BYTES:
        with path.open("rb") as handle:
            handle.seek(HEAD_BYTES)
            window = handle.read(LABEL_SEARCH_BYTES - HEAD_BYTES)
        window = window.split(b"\n", 1)[1] if b"\n" in window else b""
        for obj in _iter_json_lines(window):
            if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
                custom_title = obj["customTitle"]
            if label is None:
                candidate = _first_user_prompt(obj)
                if candidate:
                    label = candidate
                    break

    rel = path.relative_to(PROJECTS_DIR).as_posix()
    encoded = base64.urlsafe_b64encode(rel.encode("utf-8")).decode("ascii").rstrip("=")
    age = max(0.0, _utcnow().timestamp() - stat.st_mtime)
    is_subagent = "subagents" in path.parts
    parent_session_id = path.parent.parent.name if is_subagent and len(path.parts) >= 3 else None
    raw_label = custom_title or label or path.stem
    role = _detect_role("claude", label or "", custom_title=custom_title or "", is_subagent=is_subagent)
    display_title = _smart_title(custom_title or "", label or "", role, fallback_id=path.stem)
    sampled = stat.st_size > (HEAD_BYTES + TAIL_BYTES)
    stats = _compute_usage_stats(model, model, acc_usage, sampled=sampled)

    entry = {
        "id": "claude:" + encoded,
        "source": "claude",
        "run_id": None,
        "session_id": session_id,
        "parent_session_id": parent_session_id,
        "parent_id": None,
        "sender": None,
        "role": role,
        "label": raw_label,
        "display_title": display_title,
        "model": model,
        "resolved_model": model,
        "cwd": cwd,
        "permission_mode": None,
        "effort": None,
        "status": "running" if age < RUNNING_RECENT_SECONDS else "idle",
        "started_at": started_at or _iso(datetime.datetime.fromtimestamp(stat.st_ctime, datetime.timezone.utc)),
        "updated_at": last_ts or _iso(datetime.datetime.fromtimestamp(stat.st_mtime, datetime.timezone.utc)),
        "finished_at": None,
        "duration_s": None,
        "exit_code": None,
        "usage": None,
        "stats": stats,
        "is_subagent": is_subagent,
        "can_reply": bool(session_id and cwd),
        "can_stop": False,
    }
    _scan_cache[str(path)] = (cache_key, entry)
    return entry


def _list_claude_sessions():
    sessions = []
    if not PROJECTS_DIR.is_dir():
        return sessions
    cutoff = _utcnow().timestamp() - CLAUDE_WINDOW_HOURS * 3600
    candidates = [(mtime, pathlib.Path(path)) for mtime, path, _size in _walk_transcripts() if mtime >= cutoff]
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path in candidates[:MAX_CLAUDE_SESSIONS]:
        entry = _scan_claude_file(path)
        if entry:
            cloned = dict(entry)
            if _claude_active_pid(cloned["id"]):
                cloned["status"] = "running"
                cloned["can_stop"] = True
            else:
                cloned["can_stop"] = False
            sessions.append(cloned)
    return sessions


def _list_sessions():
    sessions = _list_harness_sessions() + _list_claude_sessions()
    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    sessions.sort(key=lambda s: _parse_ts(s.get("updated_at")) or epoch, reverse=True)

    # Index primary (non-subagent) sessions by Claude session_id for parent nesting.
    by_sid = {}
    by_id = {}
    for s in sessions:
        by_id[s["id"]] = s
        sid = s.get("session_id")
        if sid and not s.get("is_subagent") and sid not in by_sid:
            by_sid[sid] = s

    # Identify Wolfe / orchestrator anchors by repo root.
    wolfe_sessions = [s for s in sessions if s.get("role") == "wolfe"]
    wolfe_by_repo = {}
    for w in wolfe_sessions:
        root = _repo_root(w.get("cwd"))
        if root and root not in wolfe_by_repo:
            wolfe_by_repo[root] = w
    latest_wolfe = wolfe_sessions[0] if wolfe_sessions else None

    for s in sessions:
        parent_id = None
        psid = s.get("parent_session_id")
        if psid and psid in by_sid and by_sid[psid]["id"] != s["id"]:
            parent_id = by_sid[psid]["id"]
        elif s.get("source") == "harness":
            root = _repo_root(s.get("cwd"))
            if root and root in wolfe_by_repo:
                parent_id = wolfe_by_repo[root]["id"]
            elif s.get("sender") != "user" and latest_wolfe is not None:
                parent_id = latest_wolfe["id"]
        s["parent_id"] = parent_id

    # Promote any parent that has child sessions to manager (unless already wolfe),
    # and ensure no cycle exists in parent_id links.
    parent_ids_with_kids = {s["parent_id"] for s in sessions if s.get("parent_id")}
    for pid in parent_ids_with_kids:
        p = by_id.get(pid)
        if p and p.get("role") == "worker":
            p["role"] = "manager"

    for s in sessions:
        seen = {s["id"]}
        cur = s.get("parent_id")
        while cur:
            if cur in seen or cur not in by_id:
                s["parent_id"] = None
                break
            seen.add(cur)
            cur = by_id[cur].get("parent_id")

    return sessions


def _compute_usage_report(window="7d"):
    """Aggregate cost, tokens, cache hits, and active threads split by model."""
    now = _utcnow()
    hours_map = {"24h": 24.0, "7d": 168.0, "all": None}
    if window not in hours_map:
        window = "7d"
    win_hours = hours_map[window]
    cutoff = now - datetime.timedelta(hours=win_hours) if win_hours is not None else None

    sessions = _list_sessions()
    filtered = []
    min_ts = None
    for s in sessions:
        ts = _parse_ts(s.get("updated_at")) or _parse_ts(s.get("started_at"))
        if cutoff is not None and (ts is None or ts < cutoff):
            continue
        filtered.append(s)
        if ts is not None and (min_ts is None or ts < min_ts):
            min_ts = ts

    if win_hours is not None:
        observed_hours = win_hours
    elif min_ts is not None:
        observed_hours = max(1.0, (now - min_ts).total_seconds() / 3600.0)
    else:
        observed_hours = 168.0
    weekly_scale = 168.0 / max(1.0, observed_hours)

    by_model_map = {}
    tot_cost = 0.0
    packrun_cost = 0.0
    claude_equiv_cost = 0.0
    tot_inp = 0
    tot_cr = 0
    tot_cw = 0
    tot_out = 0
    packrun_tokens = 0
    active_threads = 0

    for s in filtered:
        st = s.get("stats") or {}
        model_label = _short_model_label(s.get("model"), s.get("resolved_model"))
        fam = "unknown"
        ml = model_label.lower()
        if "deepseek" in ml:
            fam = "deepseek"
        elif "glm" in ml:
            fam = "glm"
        elif "qwen" in ml or "vllm" in ml or "ollama" in ml:
            fam = "qwen"
        elif "claude" in ml or "opus" in ml or "sonnet" in ml or "haiku" in ml or "fable" in ml:
            fam = "claude"

        is_running = s.get("status") == "running"
        if is_running:
            active_threads += 1

        inp = int(st.get("input_tokens") or 0)
        cr = int(st.get("cache_read_tokens") or 0)
        cw = int(st.get("cache_write_tokens") or 0)
        out = int(st.get("output_tokens") or 0)
        ttok = int(st.get("total_tokens") or 0)
        cost = float(st.get("est_cost_usd") or 0.0)
        is_local = bool(st.get("is_local"))
        is_sub = bool(st.get("is_subscription"))

        tot_cost += cost
        if s.get("source") == "harness":
            packrun_cost += cost
            packrun_tokens += ttok
        if is_sub or fam == "claude":
            claude_equiv_cost += cost
        tot_inp += inp
        tot_cr += cr
        tot_cw += cw
        tot_out += out

        bucket = by_model_map.get(model_label)
        if bucket is None:
            bucket = {
                "model": model_label,
                "family": fam,
                "provider": st.get("provider") or "Other",
                "is_local": is_local,
                "is_subscription": is_sub,
                "active_threads": 0,
                "total_threads": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "est_cost_usd": 0.0,
                "any_sampled": False,
            }
            by_model_map[model_label] = bucket

        bucket["total_threads"] += 1
        if is_running:
            bucket["active_threads"] += 1
        bucket["input_tokens"] += inp
        bucket["cache_read_tokens"] += cr
        bucket["cache_write_tokens"] += cw
        bucket["output_tokens"] += out
        bucket["total_tokens"] += ttok
        bucket["est_cost_usd"] += cost
        if st.get("cost_is_sampled"):
            bucket["any_sampled"] = True

    by_model = []
    for b in by_model_map.values():
        b_in = b["input_tokens"] + b["cache_read_tokens"] + b["cache_write_tokens"]
        b["cache_hit_pct"] = round((b["cache_read_tokens"] / b_in) * 100.0, 1) if b_in > 0 else 0.0
        b["est_cost_usd"] = round(b["est_cost_usd"], 4)
        b["projected_weekly_usd"] = round(b["est_cost_usd"] * weekly_scale, 2)
        by_model.append(b)
    by_model.sort(key=lambda r: (r["active_threads"], r["total_tokens"]), reverse=True)

    all_in = tot_inp + tot_cr + tot_cw
    all_tokens = all_in + tot_out
    return {
        "window": window,
        "summary": {
            "total_cost_usd": round(tot_cost, 4),
            "packrun_cost_usd": round(packrun_cost, 4),
            "claude_api_equiv_usd": round(claude_equiv_cost, 4),
            "projected_weekly_usd": round(tot_cost * weekly_scale, 2),
            "projected_weekly_packrun_usd": round(packrun_cost * weekly_scale, 2),
            "total_tokens": all_tokens,
            "cache_read_tokens": tot_cr,
            "cache_hit_pct": round((tot_cr / all_in) * 100.0, 1) if all_in > 0 else 0.0,
            "active_threads": active_threads,
            "total_threads": len(filtered),
            "offload_pct": round((packrun_tokens / all_tokens) * 100.0, 1) if all_tokens > 0 else 0.0,
        },
        "by_model": by_model,
    }


# --- transcript normalization ---------------------------------------------------------


def _clip(text, limit):
    if not isinstance(text, str):
        return ""
    return text if len(text) <= limit else text[:limit]


def _result_text(content):
    """Flatten a tool_result content (string or list of blocks) into text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("type"), str):
                    parts.append("[%s]" % block["type"])
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _tool_summary(name, tool_input):
    """Concise one-line description of a tool call, e.g. `Read server.py`."""
    name = name or "Tool"
    if not isinstance(tool_input, dict):
        return name

    def pick(*keys):
        for key in keys:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    path = pick("file_path", "path", "notebook_path")
    if path is not None:
        return "%s %s" % (name, path.replace("\\", "/").rsplit("/", 1)[-1])
    command = pick("command", "cmd")
    if command is not None:
        one_line = " ".join(command.split())
        return "%s %s" % (name, one_line if len(one_line) <= 60 else one_line[:57] + "...")
    pattern = pick("pattern")
    if pattern is not None:
        return "%s %r" % (name, _clip(pattern, 60))
    query = pick("query", "url", "description", "prompt", "skill")
    if query is not None:
        return "%s %s" % (name, _clip(" ".join(query.split()), 60))
    return name


def _decode_session_id(raw_segment):
    """Decode raw URL-encoded session id into (source, key), refusing traversal."""
    token = urllib.parse.unquote(raw_segment)
    if token.startswith("claude:"):
        payload = token[len("claude:"):]
        if not payload or len(payload) > 4096 or not re.match(r"^[A-Za-z0-9_-]+$", payload):
            raise ValueError("bad session id")
        padding = "=" * (-len(payload) % 4)
        try:
            rel = base64.urlsafe_b64decode(payload + padding).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("bad session id") from exc
        return "claude", rel
    if token.startswith("harness:"):
        run_id = token[len("harness:"):]
        if not _ID_RE.match(run_id) or ".." in run_id:
            raise ValueError("bad run id")
        return "harness", run_id
    raise ValueError("bad session id")


def _resolve_claude_path(rel):
    """Resolve a decoded relative transcript path, refusing anything outside PROJECTS_DIR."""
    if not isinstance(rel, str) or not rel or ".." in rel.split("/") or "\\" in rel or rel.startswith("/"):
        raise LookupError("bad session path")
    if not rel.endswith(".jsonl") or not all(part.strip() == part and part not in ("", ".", "..") for part in rel.split("/")):
        raise LookupError("bad session path")
    base = PROJECTS_DIR.resolve()
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        raise LookupError("bad session path")
    if not target.is_file():
        raise LookupError("session not found")
    return target


def _coerce_text(value):
    """Unwrap PowerShell ETS NoteProperty dicts ({"value": "..."}) or values to str."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("value"), str):
        return value["value"]
    return json.dumps(value, ensure_ascii=False)


def _normalize_harness_event(obj):
    """Convert one stream-json event (or harness_* line) into uniform items."""
    items = []
    kind = obj.get("type")
    ts = obj.get("timestamp")
    if kind == "harness_user":
        sender = _coerce_text(obj.get("sender"))
        items.append({"kind": "user", "sender": "You" if sender == "user" else "Wolfe / Orchestrator",
                      "text": _coerce_text(obj.get("text")), "timestamp": ts})
    elif kind == "harness_stderr":
        items.append({"kind": "stderr", "text": _coerce_text(obj.get("text")), "timestamp": ts})
    elif kind == "assistant" and isinstance(obj.get("message"), dict):
        for block in obj["message"].get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                items.append({"kind": "assistant", "text": _coerce_text(block["text"]),
                              "model": obj["message"].get("model"), "timestamp": ts})
            elif btype == "thinking" and block.get("thinking"):
                items.append({"kind": "thinking", "text": _coerce_text(block["thinking"]), "timestamp": ts})
            elif btype == "tool_use":
                tool_input = block.get("input")
                items.append({"kind": "tool_use", "tool_use_id": block.get("id"),
                              "name": block.get("name"), "input": tool_input,
                              "summary": _tool_summary(block.get("name"), tool_input),
                              "timestamp": ts})
    elif kind == "user" and isinstance(obj.get("message"), dict):
        for block in obj["message"].get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                items.append({"kind": "tool_result", "tool_use_id": block.get("tool_use_id"),
                              "content": _result_text(block.get("content")),
                              "is_error": bool(block.get("is_error")), "timestamp": ts})
    elif kind == "result":
        items.append({"kind": "system_result", "duration_ms": obj.get("duration_ms"),
                      "num_turns": obj.get("num_turns"), "cost_usd": obj.get("total_cost_usd"),
                      "usage": obj.get("usage"), "is_error": bool(obj.get("is_error")),
                      "text": _coerce_text(obj.get("result")) if obj.get("is_error") else None,
                      "timestamp": ts})
    return items


def _normalize_claude_line(obj):
    """Convert one native transcript line into uniform items."""
    items = []
    kind = obj.get("type")
    ts = obj.get("timestamp")
    message = obj.get("message")
    if not isinstance(message, dict):
        return items
    content = message.get("content")
    if kind == "user":
        text = _user_text_of(message).strip()
        has_tool_results = isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        is_noise = obj.get("isMeta") or obj.get("isCompactSummary") or (text.startswith("<") and not has_tool_results)
        if text and not is_noise and not has_tool_results:
            items.append({"kind": "user", "sender": "You", "text": text, "timestamp": ts})
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    items.append({"kind": "tool_result", "tool_use_id": block.get("tool_use_id"),
                                  "content": _result_text(block.get("content")),
                                  "is_error": bool(block.get("is_error")), "timestamp": ts})
    elif kind == "assistant":
        for block in content or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                items.append({"kind": "assistant", "text": block["text"],
                              "model": message.get("model"), "timestamp": ts})
            elif btype == "thinking" and block.get("thinking"):
                items.append({"kind": "thinking", "text": block["thinking"], "timestamp": ts})
            elif btype == "tool_use":
                tool_input = block.get("input")
                items.append({"kind": "tool_use", "tool_use_id": block.get("id"),
                              "name": block.get("name"), "input": tool_input,
                              "summary": _tool_summary(block.get("name"), tool_input),
                              "timestamp": ts})
    return items


def _session_items(source, key, after):
    """Return (meta, items[after:], total) for a session."""
    if source == "harness":
        meta_path, events_path = _find_harness_files(key)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise LookupError("run not found")
        if not isinstance(meta, dict):
            raise LookupError("run not found")
        meta = _enrich_harness_entry(meta, key)
        items = []
        try:
            raw = events_path.read_bytes()
        except OSError:
            raw = b""
        for obj in _iter_json_lines(raw):
            items.extend(_normalize_harness_event(obj))
    else:
        path = _resolve_claude_path(key)
        meta = _scan_claude_file(path)
        if meta is None:
            raise LookupError("session not found")
        meta = dict(meta)
        if _claude_active_pid(meta["id"]):
            meta["status"] = "running"
            meta["can_stop"] = True
        else:
            meta["can_stop"] = False
        items, skipped = _load_claude_items(path)
        if skipped:
            meta["skipped_items"] = skipped
    total = len(items)
    try:
        after = int(after)
    except (TypeError, ValueError):
        after = 0
    if after < 0:
        after = 0
    return meta, items[after:], total


MAX_PARSE_BYTES = 6291456
_items_cache = {}


def _load_claude_items(path):
    """Return (items, skipped) for a native transcript."""
    try:
        stat = path.stat()
    except OSError:
        raise LookupError("session not found")
    cache_key = (stat.st_mtime, stat.st_size)
    cached = _items_cache.get(str(path))
    if cached and cached[0] == cache_key:
        return cached[1], cached[2]
    size = stat.st_size
    skipped = 0
    if size <= MAX_PARSE_BYTES:
        head = path.read_bytes()
        tail = b""
    else:
        head_bytes = MAX_PARSE_BYTES // 2
        tail_bytes = MAX_PARSE_BYTES - head_bytes
        with path.open("rb") as handle:
            head = handle.read(head_bytes)
            head_end = handle.tell()
            handle.seek(size - tail_bytes)
            tail = handle.read(tail_bytes)
        if b"\n" in tail:
            tail = tail.split(b"\n", 1)[1]
        skipped = _count_lines_between(path, head_end, size - tail_bytes)
    items = []
    for obj in _iter_json_lines(head):
        items.extend(_normalize_claude_line(obj))
    for obj in _iter_json_lines(tail):
        items.extend(_normalize_claude_line(obj))
    _items_cache[str(path)] = (cache_key, items, skipped)
    return items, skipped


def _count_lines_between(path, start, end):
    span = end - start
    if span <= 0:
        return 0
    count = 0
    remaining = span
    with path.open("rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(1048576, remaining))
            if not chunk:
                break
            count += chunk.count(b"\n")
            remaining -= len(chunk)
    return count


# --- process spawning -----------------------------------------------------------------


def _detached_flags():
    if os.name != "nt":
        return 0
    # Never combine DETACHED_PROCESS and CREATE_NO_WINDOW on Windows: doing so
    # breaks consoleless PowerShell subprocesses so they exit 0 immediately.
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        return CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    return CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS


def _spawn_detached(args, cwd=None):
    kwargs = {
        "cwd": str(cwd) if cwd else None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = _detached_flags()
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([str(a) for a in args], **kwargs)


def _new_run_id():
    stamp = _utcnow().strftime("%Y%m%d-%H%M%S")
    return "%s-%s" % (stamp, uuid.uuid4().hex[:6])


def _launch_worker(model, cwd, permission_mode, run_id, label, task_file, resume_session_id="", effort=""):
    args = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", RUN_WORKER,
        "-Model", model,
        "-Cwd", cwd,
        "-PermissionMode", permission_mode,
        "-RunId", run_id,
        "-Sender", "user",
        "-TaskFile", task_file,
    ]
    if label:
        args += ["-Label", label]
    if resume_session_id:
        args += ["-ResumeSessionId", resume_session_id]
    if effort:
        args += ["-Effort", effort]
    return _spawn_detached(args, cwd=cwd)


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _spawn_claude_reply(session_id, cwd, task_file, model="", effort=""):
    extra_flags = ""
    if model:
        extra_flags += " --model " + _ps_quote(model)
    if effort:
        extra_flags += " --effort " + _ps_quote(effort)
    script = (
        "$ErrorActionPreference = 'Continue'; "
        "try { [System.IO.File]::ReadAllText(%s, [System.Text.Encoding]::UTF8) | claude --resume %s%s -p "
        "--permission-mode acceptEdits --output-format stream-json --verbose | Out-Null } "
        "catch { } finally { Remove-Item -LiteralPath %s -Force -ErrorAction SilentlyContinue }"
    ) % (_ps_quote(task_file), _ps_quote(session_id), extra_flags, _ps_quote(task_file))
    return _spawn_detached(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        cwd=cwd,
    )


# --- HTTP handler ---------------------------------------------------------------------


def _json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class WolfeDenHandler(BaseHTTPRequestHandler):
    server_version = "WolfeDen/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, body, content_type="application/json; charset=utf-8", cache_control="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, status, payload):
        self._send(status, _json_bytes(payload))

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1_000_000:
            raise ValueError("missing or oversized body")
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        return payload

    def _route(self):
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        raw_parts = [p for p in parsed.path.split("/") if p]
        path = urllib.parse.unquote(parsed.path)
        return path, raw_parts, query

    def do_GET(self):
        try:
            self._handle_get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("GET %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _handle_get(self):
        path, parts, query = self._route()
        if path in ("/", "/index.html"):
            try:
                body = INDEX_HTML.read_bytes()
            except OSError:
                self._json(500, {"error": "WolfeDen UI not found"})
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if len(parts) == 2 and parts[0] == "assets":
            self._serve_asset(parts[1])
            return
        if path == "/api/sessions" and len(parts) == 2:
            self._json(200, {"sessions": _list_sessions()})
            return
        if path == "/api/usage" and len(parts) == 2:
            window = query.get("window", ["7d"])[0]
            self._json(200, _compute_usage_report(window))
            return
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
            self._get_session(parts[2], query.get("after", ["0"])[0])
            return
        if path == "/favicon.ico":
            self._send(204, b"")
            return
        self._json(404, {"error": "not found"})

    def _serve_asset(self, raw_name):
        name = urllib.parse.unquote(raw_name)
        if not name or ".." in name or not re.match(r"^[A-Za-z0-9._-]+$", name):
            self._json(404, {"error": "not found"})
            return
        ext = pathlib.Path(name).suffix.lower()
        ctype = ASSET_CONTENT_TYPES.get(ext)
        if not ctype:
            self._json(404, {"error": "not found"})
            return
        try:
            base = ASSETS_DIR.resolve()
            target = (base / name).resolve()
        except OSError:
            self._json(404, {"error": "not found"})
            return
        if base not in target.parents or not target.is_file():
            self._json(404, {"error": "not found"})
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._json(404, {"error": "not found"})
            return
        self._send(200, body, ctype, cache_control="public, max-age=3600")

    def _get_session(self, encoded, after):
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        try:
            meta, items, total = _session_items(source, key, after)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return
        self._json(200, {"meta": meta, "items": items, "total": total})

    def do_POST(self):
        try:
            self._handle_post()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("POST %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _handle_post(self):
        path, parts, _query = self._route()
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "stop":
            self._post_stop(parts[2])
            return
        try:
            payload = self._read_json_body()
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "invalid JSON body"})
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "reply":
            self._post_reply(parts[2], payload)
            return
        if path == "/api/runs/launch":
            self._post_launch(payload)
            return
        self._json(404, {"error": "not found"})

    def _post_stop(self, encoded):
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        if source == "harness":
            meta_path, events_path = _find_harness_files(key)
            if not meta_path.is_file():
                self._json(404, {"error": "session not found"})
                return
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._json(500, {"error": "could not read session metadata"})
                return
            if not isinstance(meta, dict):
                self._json(500, {"error": "invalid session metadata"})
                return
            pid = meta.get("pid")
            was_alive = _pid_alive(pid)
            if was_alive:
                _kill_pid_tree(pid)
            now = _iso(_utcnow())
            meta["status"] = "stopped"
            meta["finished_at"] = now
            meta["updated_at"] = now
            try:
                meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            except OSError as exc:
                self._json(500, {"error": "could not update session metadata: %s" % exc})
                return
            if was_alive:
                evt = json.dumps({
                    "type": "harness_stderr",
                    "timestamp": now,
                    "text": "Stopped by user from WolfeDen.",
                }, ensure_ascii=False)
                try:
                    with events_path.open("a", encoding="utf-8", newline="\n") as handle:
                        handle.write(evt + "\n")
                except OSError:
                    pass
            self._json(200, {"ok": True, "stopped": bool(was_alive), "status": "stopped"})
            return

        sid_key = urllib.parse.unquote(encoded)
        pid = _claude_active_pid(sid_key)
        if pid:
            _kill_pid_tree(pid)
            _ACTIVE_CLAUDE_PROCS.pop(sid_key, None)
            self._json(200, {"ok": True, "stopped": True, "status": "idle"})
            return
        self._json(409, {
            "error": "External Claude Desktop/CLI sessions cannot be stopped from WolfeDen — stop it in its own window."
        })

    def _post_reply(self, encoded, payload):
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            self._json(400, {"error": "message is required"})
            return
        req_model = str(payload.get("model") or "").strip()
        effort = str(payload.get("effort") or "").strip()
        if effort not in ALLOWED_EFFORTS:
            self._json(400, {"error": "invalid effort"})
            return
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        try:
            meta, _items, _total = _session_items(source, key, 0)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return
        session_id = meta.get("session_id")
        cwd = meta.get("cwd")
        if not session_id or not cwd or not _ID_RE.match(str(session_id)):
            self._json(409, {"error": "this session cannot be replied to (no session id)"})
            return
        if not pathlib.Path(cwd).is_dir():
            self._json(409, {"error": "working directory no longer exists"})
            return
        if source == "harness":
            if req_model and req_model not in ALLOWED_MODELS:
                self._json(400, {"error": "invalid model"})
                return
            model = req_model or meta.get("model")
            if model not in ALLOWED_MODELS:
                model = "deepseek"
        elif req_model and not _valid_claude_model(req_model):
            self._json(400, {"error": "invalid model"})
            return
        task_file = _write_temp_text(message)
        try:
            if source == "harness":
                mode = meta.get("permission_mode")
                if mode not in ALLOWED_PERMISSION_MODES:
                    mode = "acceptEdits"
                run_id = key
                existing_label = meta.get("label") or ""
                _launch_worker(model, cwd, mode, run_id, existing_label, task_file,
                               resume_session_id=session_id, effort=effort)
                self._json(202, {"ok": True, "run_id": run_id, "id": "harness:%s" % run_id})
            else:
                proc = _spawn_claude_reply(session_id, cwd, task_file, model=req_model, effort=effort)
                _ACTIVE_CLAUDE_PROCS[meta["id"]] = proc.pid
                self._json(202, {"ok": True})
        except OSError as exc:
            try:
                os.unlink(task_file)
            except OSError:
                pass
            self._json(500, {"error": "could not start worker: %s" % exc})

    def _post_launch(self, payload):
        model = payload.get("model")
        cwd = payload.get("cwd")
        mode = payload.get("permission_mode")
        effort = str(payload.get("effort") or "").strip()
        label = payload.get("label")
        prompt = payload.get("prompt")
        if model not in ALLOWED_MODELS:
            self._json(400, {"error": "invalid model"})
            return
        if mode not in ALLOWED_PERMISSION_MODES:
            self._json(400, {"error": "invalid permission_mode"})
            return
        if effort not in ALLOWED_EFFORTS:
            self._json(400, {"error": "invalid effort"})
            return
        if not isinstance(prompt, str) or not prompt.strip():
            self._json(400, {"error": "prompt is required"})
            return
        if not isinstance(cwd, str) or not pathlib.Path(cwd).is_dir():
            self._json(400, {"error": "cwd does not exist"})
            return
        if not isinstance(label, str):
            label = ""
        run_id = _new_run_id()
        task_file = _write_temp_text(prompt)
        try:
            proc = _launch_worker(model, cwd, mode, run_id, label, task_file, effort=effort)
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            now = _iso(_utcnow())
            one_line = " ".join(prompt.split())
            if len(one_line) > 60:
                one_line = one_line[:60]
            seed_meta = {
                "run_id": run_id,
                "label": label or one_line,
                "model": model,
                "resolved_model": model,
                "cwd": cwd,
                "permission_mode": mode,
                "effort": effort or None,
                "status": "running",
                "pid": proc.pid,
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
                "exit_code": None,
                "duration_s": None,
                "session_id": None,
                "usage": None,
            }
            meta_path = RUNS_DIR / ("%s.meta.json" % run_id)
            if not meta_path.exists():
                meta_path.write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            try:
                os.unlink(task_file)
            except OSError:
                pass
            self._json(500, {"error": "could not start worker: %s" % exc})
            return
        self._json(202, {"ok": True, "run_id": run_id, "id": "harness:%s" % run_id})


class WolfeDenServer(ThreadingHTTPServer):
    allow_reuse_address = False


def main(argv=None):
    parser = argparse.ArgumentParser(description="WolfeDen local UI server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4100)
    parser.add_argument("--extra-runs-dir", action="append", default=[],
                        help="Optional additional packrun runs/ folder to include")
    args = parser.parse_args(argv)
    for d in args.extra_runs_dir:
        p = pathlib.Path(d).expanduser().resolve()
        if p.is_dir():
            EXTRA_RUNS_DIRS.append(p)
    server = WolfeDenServer((args.host, args.port), WolfeDenHandler)
    print("WolfeDen listening on http://%s:%d" % (args.host, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
