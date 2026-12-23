#!/usr/bin/env python3
"""Retro-audit harness telemetry for WolfePack Pup / Reviewer runs.

Reads ``<run_id>.meta.json`` / ``<run_id>.events.jsonl`` pairs from the packrun
runs directory and recovers true turns, tokens, cost and friction signals for
every run inside a time window. Token, turn and cost numbers are parsed
straight from the ``result`` events in ``.events.jsonl`` (summed across every
invocation, with runner.go's cumulative-resume cost rule), so historical runs
whose ``.meta.json`` was written by an older, buggy harness are still audited
accurately.

Usage:
    python scripts/retro-audit.py                        # last 24h, Markdown
    python scripts/retro-audit.py --since 7d --json
    python scripts/retro-audit.py --model local-basalt --role pup,reviewer
    python scripts/retro-audit.py --since 2026-12-01T00:00:00Z --until 2026-12-15T00:00:00Z
    python scripts/retro-audit.py --read-bloat-log ~/.wolfepack/read-bloat-telemetry.jsonl

Time specs accept relative values (``30m``, ``6h``, ``24h``, ``7d``, ``2w``)
or ISO-8601 timestamps (``Z`` or explicit offset). ``--since`` and ``--until``
are both inclusive.

Cohorts: a run is ``post-source-index`` when it invoked ``source-index`` or
``codeexec``; otherwise ``pre-source-index``. Candidate failure buckets
(``context_bloat``, ``edit_friction``, ``test_loop_friction``,
``turn_budget_exhaustion``, ``brief_or_capability``) are hints for triage, not
verdicts: every non-``done`` run and every high-friction run is examined.

Read-bloat guardrail (wp-8zf.6): each run's ``read_bloat_guard_hits`` counts
raw Reads of large code files (``.py``/``.html``/``.js``/``.css`` over 400
lines) plus observed ``[READ-BLOAT GUARDRAIL]`` nudges; ``--read-bloat-log``
rolls up the runtime guard's JSONL nudge log (``hooks/read_bloat_guard.py``)
into ``read_bloat_telemetry``.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import pathlib
import re
import statistics
import subprocess
import sys
from collections import Counter

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent


def _resolve_default_runs_dir(repo_dir: pathlib.Path = REPO_DIR) -> pathlib.Path:
    """Return ``packages/packrun/runs``, falling back to the main git checkout from a worktree."""
    local = repo_dir / "packages" / "packrun" / "runs"
    if local.is_dir():
        return local
    try:
        run_kw: dict = {
            "capture_output": True,
            "text": True,
            "timeout": 5,
            "check": False,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--git-common-dir"],
            **run_kw,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = pathlib.Path(proc.stdout.strip())
            if not common.is_absolute():
                common = (repo_dir / common).resolve()
            canonical = common.parent / "packages" / "packrun" / "runs"
            if canonical.is_dir():
                return canonical
    except (OSError, subprocess.SubprocessError):
        pass
    return local


DEFAULT_RUNS_DIR = _resolve_default_runs_dir()

META_SUFFIX = ".meta.json"
EVENTS_SUFFIX = ".events.jsonl"

# wp-8zf.4 mtime pre-filter slack (seconds): the --since lower bound is shifted
# this far into the past before run-file mtimes are compared against it, so a
# run whose timestamps drift slightly (filesystem granularity, clock skew, a
# post-run touch just before the boundary) is never falsely skipped.
MTIME_PREFILTER_SLACK_SEC = 3600

_UTC = datetime.timezone.utc

# Substrings that mark a locally served model (no API spend).
LOCAL_MODEL_MARKERS = (
    "local-basalt",
    "local-vllm",
    "basalt/",
    "vllm/",
    "qwen4-35b-a3b-nvfp4",
)
_BASALT_MARKERS = ("local-basalt", "basalt/", "qwen4-35b-a3b-nvfp4")
_VLLM_MARKERS = ("local-vllm", "vllm/")

# Explicit OpenRouter per-1M token pricing table in USD:
# (substring, (input_per_1m, cache_read_per_1m, cache_write_per_1m, output_per_1m), pricing_key)
# Ordered most-specific first so Pro tiers match before Flash aliases.
# Local models are checked before this table so local-basalt / local-vllm
# always book $0.00 actual cash spend.
OPENROUTER_MODEL_RATES = (
    ("openrouter/qwen/qwen4", (0.02, 0.002, 0.02, 0.15), "qwen4"),
    ("openrouter/qwen", (0.02, 0.002, 0.02, 0.15), "qwen4"),
    ("qwen/qwen4", (0.02, 0.002, 0.02, 0.15), "qwen4"),
    ("qwen4", (0.02, 0.002, 0.02, 0.15), "qwen4"),
    ("deepseek/deepseek-v4-pro", (0.28, 0.07, 0.28, 1.10), "deepseek-v4-pro"),
    ("deepseek-v4-pro", (0.28, 0.07, 0.28, 1.10), "deepseek-v4-pro"),
    ("deepseek-v4.1-flash", (0.05, 0.018, 0.05, 0.48), "deepseek"),
    ("deepseek", (0.05, 0.018, 0.05, 0.48), "deepseek"),
    ("glm-5.4", (1.40, 0.26, 1.40, 4.40), "glm-pro"),
    ("glm-pro", (1.40, 0.26, 1.40, 4.40), "glm-pro"),
    ("glm-5.3", (0.074, 0.02, 0.074, 0.24), "glm"),
    ("glm-flash", (0.074, 0.02, 0.074, 0.24), "glm"),
    ("glm", (0.074, 0.02, 0.074, 0.24), "glm"),
)

# Frontier routes billed via OpenRouter (matched only when routed through OpenRouter/).
OPENROUTER_FRONTIER_RATES = (
    ("gemini-4-neon", (3.0, 0.15, 3.0, 15.0), "antigravity-pro"),
    ("antigravity-pro", (3.0, 0.15, 3.0, 15.0), "antigravity-pro"),
    ("gemini-4-carbon", (2.0, 0.10, 2.0, 10.0), "antigravity-carbon"),
    ("antigravity-carbon", (2.0, 0.10, 2.0, 10.0), "antigravity-carbon"),
    ("gemini-4-argon", (2.0, 0.10, 2.0, 10.0), "antigravity-flash"),
    ("antigravity-flash-lite", (1.5, 0.075, 1.5, 7.5), "antigravity-flash-lite"),
    ("gemini-4-hydrogen", (1.5, 0.075, 1.5, 7.5), "antigravity-flash-lite"),
    ("antigravity-flash", (2.0, 0.10, 2.0, 10.0), "antigravity-flash"),
    ("gpt-6.2-sol", (2.0, 0.10, 2.0, 10.0), "codex-gpt"),
    ("codex-gpt", (2.0, 0.10, 2.0, 10.0), "codex-gpt"),
    ("gpt-6-luna", (0.10, 0.01, 0.10, 0.50), "codex-mini"),
    ("codex-mini", (0.10, 0.01, 0.10, 0.50), "codex-mini"),
)

_CMD_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_CD_COMPOUND_RE = re.compile(r'^cd\s+(?:"[^"]*"|\'[^\']*\'|\S+)\s*(&&|;)\s*(.+)$', re.IGNORECASE)
_TEMP_PATH_RE = re.compile(r'(?:appdata[/\\]local[/\\]temp|^/tmp/|%temp%|\$env:temp)', re.IGNORECASE)
_OS_PERMISSION_ERROR_RE = re.compile(
    r"errno\s*13|permissionerror\s*:|winerror\s*5|\beacces\b",
    re.IGNORECASE,
)

_REL_TIME_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.IGNORECASE)
_REL_TIME_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# Blocker keywords that point at a test/permission loop.
_BLOCKED_KEYWORDS = ("test", "verify", "permission", "denied", "pytest", "unittest", "go test")

# Statuses that suggest a brief or capability problem when nothing else fired.
_BAD_STATUSES = ("partial", "blocked", "failed", "error")

# Full-file Read thresholds for the read-bloat signal.
_READ_BLOAT_LINE_LIMIT = 300
_READ_BLOAT_BYTE_LIMIT = 15360

# wp-8zf.6 read-bloat guardrail rollup: successful raw Reads of large code
# files (>400 lines in .py/.html/.js/.css, the runtime guard's rule) plus
# observed guardrail nudge markers ("[READ-BLOAT GUARDRAIL]") in tool results
# or the run meta. The runtime guard itself lives in hooks/read_bloat_guard.py
# and appends JSONL rows that --read-bloat-log rolls up separately.
_READ_BLOAT_GUARD_EXTENSIONS = frozenset({".py", ".html", ".js", ".css"})
_READ_BLOAT_GUARD_LINE_LIMIT = 400
_READ_BLOAT_NUDGE_MARKER = "read-bloat guardrail"


def _utcnow():
    return datetime.datetime.now(_UTC)


def parse_iso(value):
    """Parse an ISO-8601 timestamp (``Z`` or explicit offset) into aware UTC."""
    text = str(value).strip()
    if not text:
        raise ValueError("empty timestamp")
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"unparseable timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_UTC)
    return parsed.astimezone(_UTC)


def parse_time_spec(spec, now=None):
    """Parse ``6h`` / ``30m`` / ``7d``-style relative specs or ISO timestamps.

    Returns an aware UTC datetime, or ``None`` for ``None`` / empty specs.
    Raises ``ValueError`` for anything else unparseable.
    """
    if spec is None:
        return None
    text = str(spec).strip()
    if not text:
        return None
    match = _REL_TIME_RE.match(text)
    if match:
        amount = float(match.group(1)) * _REL_TIME_UNITS[match.group(2).lower()]
        base = now if now is not None else _utcnow()
        return base - datetime.timedelta(seconds=amount)
    return parse_iso(text)


def _parse_ts_safe(value):
    """Parse a timestamp, returning ``None`` instead of raising."""
    if isinstance(value, str) and value.strip():
        try:
            return parse_iso(value)
        except ValueError:
            return None
    return None


def _num(value, default=0.0):
    """Coerce a JSON value to float, rejecting bools and non-numbers."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    return default


def _int(value, default=0):
    """Coerce a JSON value to int, rejecting bools and non-numbers."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    return default

def _opt_int(value):
    """Coerce a JSON value to int or None; rejects bools and non-numbers."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None

def _result_text(content):
    """Extract plain text from a tool_result content (string or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts)
    return ""


def _input_text(value):
    """Flatten every string inside a tool input into one searchable string."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_input_text(v) for v in value.values())
    if isinstance(value, list):
        return " ".join(_input_text(v) for v in value)
    return ""


def _load_meta(meta_path):
    """Load a ``.meta.json``; malformed or missing files yield ``{}``."""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _run_timestamp(meta, meta_path):
    """The run's filter timestamp: started_at, else updated_at, else mtime."""
    for key in ("started_at", "updated_at"):
        parsed = _parse_ts_safe(meta.get(key))
        if parsed is not None:
            return parsed
    try:
        return datetime.datetime.fromtimestamp(meta_path.stat().st_mtime, tz=_UTC)
    except OSError:
        return None


def _newest_mtime(*paths):
    """Newest st_mtime among the paths that exist; None when none can be stat'ed.

    Used by the wp-8zf.4 mtime pre-filter in ``audit_runs``: stat'ing is cheap,
    opening and JSON-parsing the files is not.
    """
    newest = None
    for path in paths:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if newest is None or mtime > newest:
            newest = mtime
    return newest


def parse_events(events_path):
    """Stream a ``.events.jsonl`` file into the pieces the audit needs.

    Malformed, truncated or non-dict lines are skipped; a missing or unreadable
    file yields empty state. The tool log keeps calls and results in file order
    so retry patterns can be reconstructed.
    """
    state = {
        "results": [],
        "assistant_msg_ids": set(),
        "assistant_unidentified": 0,
        "assistant_usages": [],
        "thinking_texts": [],
        "system_thinking_delta": 0,
        "tool_uses": {},
        "tool_log": [],
        "result_texts": {},
    }
    try:
        raw = events_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return state
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        message = event.get("message")
        if not isinstance(message, dict):
            message = {}
        if etype == "assistant":
            msg_id = message.get("id")
            if isinstance(msg_id, str) and msg_id:
                state["assistant_msg_ids"].add(msg_id)
            else:
                state["assistant_unidentified"] += 1
            usage = message.get("usage")
            if isinstance(usage, dict):
                state["assistant_usages"].append(usage)
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking":
                        text = block.get("thinking") or block.get("text") or ""
                        if text:
                            state["thinking_texts"].append(str(text))
                    elif btype == "tool_use":
                        tid = block.get("id")
                        name = str(block.get("name") or "")
                        tool_input = block.get("input")
                        if not isinstance(tool_input, dict):
                            tool_input = {}
                        if tid is not None:
                            state["tool_uses"][tid] = (name, tool_input)
                        state["tool_log"].append(("use", tid, name, tool_input))
        elif etype == "user":
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = block.get("tool_use_id")
                    is_error = bool(block.get("is_error"))
                    text = _result_text(block.get("content"))
                    if tid is not None:
                        state["result_texts"][tid] = text
                    state["tool_log"].append(("result", tid, is_error, text))
        elif etype == "system":
            if event.get("subtype") == "thinking_tokens":
                state["system_thinking_delta"] += _int(event.get("estimated_tokens_delta"))
        elif etype == "result":
            state["results"].append(event)
    return state


def _usage_int(usage, key):
    if not isinstance(usage, dict):
        return 0
    return _int(usage.get(key))


def _cumulative_cost(results):
    """Apply runner.go's resume rule across ``result`` events.

    A ``--resume`` invocation reports the session's cumulative cost, so take
    the event cost when it grew on its own, otherwise sum, and never
    double-count. The first event seeds the accumulator.
    """
    acc = None
    for event in results:
        cost = event.get("total_cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            continue
        cost = float(cost)
        if acc is None:
            acc = cost
        elif cost >= acc:
            acc = cost
        else:
            acc += cost
    return acc if acc is not None else 0.0


def _context_window(model_text):
    """Context-window denominator for a model string (lowercase text)."""
    text = model_text.lower()
    if any(marker in text for marker in _BASALT_MARKERS):
        return 262144
    if any(marker in text for marker in _VLLM_MARKERS):
        return 65536
    if "[1m]" in text:
        return 1000000
    return 200000


def _is_local_model(model_text):
    text = model_text.lower()
    return any(marker in text for marker in LOCAL_MODEL_MARKERS)


def _openrouter_rate_for_model(model, resolved_model=""):
    """Return ``((in, cache_read, cache_write, out), pricing_key)`` for OpenRouter models.

    Returns ``(None, None)`` for local models and native non-OpenRouter models
    so local models always book $0 and native Claude models keep CLI cost.
    """
    text = f"{resolved_model or ''} {model or ''}".lower()
    if _is_local_model(text):
        return None, None
    for needle, rates, key in OPENROUTER_MODEL_RATES:
        if needle in text:
            return rates, key
    if "openrouter/" in text:
        for needle, rates, key in OPENROUTER_FRONTIER_RATES:
            if needle in text:
                return rates, key
    return None, None


def compute_openrouter_cost_usd(
    input_tokens, cache_read_tokens, cache_creation_tokens, output_tokens, rates
):
    """Compute actual OpenRouter USD spend from token counts and per-1M rates."""
    r_in, r_cr, r_cw, r_out = rates
    return (
        max(0, int(input_tokens)) * r_in
        + max(0, int(cache_read_tokens)) * r_cr
        + max(0, int(cache_creation_tokens)) * r_cw
        + max(0, int(output_tokens)) * r_out
    ) / 1_000_000.0


def _is_approval_denial(text):
    """Return True when a tool_result error indicates a harness command approval denial.

    Deliberately excludes OS/Python filesystem permission errors (e.g.
    ``PermissionError: [Errno 13] Permission denied``) so test output never
    inflates approval-denial counts.
    """
    low = (text or "").lower()
    if not low:
        return False
    if "requires approval" in low:
        return True
    if _OS_PERMISSION_ERROR_RE.search(low):
        return False
    if "permissions to use" in low and "haven't granted" in low:
        return True
    if "permission for this" in low and "denied" in low:
        return True
    if "command was denied" in low or "tool use was rejected" in low:
        return True
    return False


def _strip_quotes(token):
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _normalize_exe_name(token):
    clean = _strip_quotes(token).replace("\\", "/")
    base = clean.rsplit("/", 1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if base in ("python3", "py") or re.fullmatch(r"python3(?:\.\d+)?", base):
        return "python"
    return base


def _has_unquoted_shell_chain(cmd):
    """Return True if cmd contains an unquoted shell chaining, pipe, or newline separator."""
    in_quote = ""
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch in (";", "|", "\n"):
            return True
        if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
            return True
        i += 1
    return False


def _denied_command_prefix(tool_name, tool_input):
    """Extract a canonical, rankable command prefix for an approval-denied tool call."""
    cmd = ""
    if isinstance(tool_input, dict):
        cmd = str(tool_input.get("command") or "").strip()
    if not cmd:
        return f"[{tool_name or 'unknown'}]"

    one_line = " ".join(cmd.split())
    cd_match = _CD_COMPOUND_RE.match(one_line)
    if cd_match:
        op = cd_match.group(1)
        rest_tokens = _CMD_TOKEN_RE.findall(cd_match.group(2))
        next_head = _normalize_exe_name(rest_tokens[0]) if rest_tokens else "..."
        return f"cd <dir> {op} {next_head}"

    is_compound = _has_unquoted_shell_chain(cmd)
    compound_suffix = " (compound)" if is_compound else ""

    tokens = _CMD_TOKEN_RE.findall(one_line)
    if not tokens:
        return f"[{tool_name or 'unknown'}]"

    exe = _normalize_exe_name(tokens[0])
    rest = tokens[1:]

    if exe == "python":
        has_b = False
        idx = 0
        while idx < len(rest):
            raw = _strip_quotes(rest[idx])
            if raw == "-" and idx + 1 < len(rest) and _strip_quotes(rest[idx + 1]).startswith("<<"):
                return "python - <<"
            if raw.startswith("<<"):
                return "python - <<"
            if raw == "-c" or raw.startswith("-c:") or (
                raw.startswith("-") and not raw.startswith("--") and "c" in raw[1:] and raw != "-m"
            ):
                return "python -c"
            if raw == "-B":
                has_b = True
                idx += 1
                continue
            if raw == "-m":
                mod = _strip_quotes(rest[idx + 1]) if idx + 1 < len(rest) else "*"
                prefix = "python -B -m" if has_b else "python -m"
                return f"{prefix} {mod}{compound_suffix}"
            if raw.startswith("-"):
                idx += 1
                continue
            arg = raw.replace("\\", "/")
            prefix = "python -B" if has_b else "python"
            if ".wolfepack-tmp/" in arg:
                return f"{prefix} .wolfepack-tmp/*{compound_suffix}"
            if ".scratch/" in arg:
                return f"{prefix} .scratch/*{compound_suffix}"
            if _TEMP_PATH_RE.search(arg):
                return f"{prefix} <temp-script>{compound_suffix}"
            m_script = re.search(r"(?:^|/)(scripts/[^/\s]+)", arg)
            if m_script:
                return f"{prefix} {m_script.group(1)}{compound_suffix}"
            if "/" in arg:
                return f"{prefix} {arg.rsplit('/', 1)[-1]}{compound_suffix}"
            return f"{prefix} {arg}{compound_suffix}"
        return ("python -B" if has_b else "python") + compound_suffix

    if exe == "git":
        parts = ["git"]
        idx = 0
        while idx < len(rest):
            raw = _strip_quotes(rest[idx])
            if raw == "-C" and idx + 1 < len(rest):
                parts.extend(["-C", "<dir>"])
                idx += 2
                continue
            if raw == "--no-pager":
                parts.append("--no-pager")
                idx += 1
                continue
            if raw.startswith("-"):
                idx += 1
                continue
            parts.append(raw)
            if raw == "branch" and idx + 1 < len(rest):
                nxt = _strip_quotes(rest[idx + 1])
                if nxt.startswith("-"):
                    parts.append(nxt)
            break
        return " ".join(parts) + compound_suffix

    if exe == "go":
        parts = ["go"]
        idx = 0
        while idx < len(rest):
            raw = _strip_quotes(rest[idx])
            if raw == "-C" and idx + 1 < len(rest):
                parts.extend(["-C", "<dir>"])
                idx += 2
                continue
            parts.append(raw)
            break
        return " ".join(parts) + compound_suffix

    parts = [exe]
    for tok in rest[:2]:
        raw = _strip_quotes(tok)
        if not raw:
            continue
        if any(ch in raw for ch in ("=", ">", "<", "{", "}", "|", "&", ";")):
            break
        if len(raw) > 24 or tok[0] in ("'", '"'):
            break
        if len(parts) >= 2 and ("/" in raw or "\\" in raw):
            break
        parts.append(raw)
    joined = " ".join(parts) + compound_suffix
    if len(joined) > 60:
        return joined[:57] + "..."
    return joined


def _error_signature(text):
    """Normalized first line of an error message, truncated to ~120 chars."""
    if not text:
        return ""
    lines = text.splitlines()
    if not lines:
        return ""
    normalized = " ".join(lines[0].split())
    if len(normalized) > 120:
        normalized = normalized[:117] + "..."
    return normalized


def analyze_run(run_id, meta, meta_path, events_path):
    """Build the full metric dict for one run from its meta and events files.

    Never raises on malformed input: a corrupt meta yields identity defaults
    and a missing or corrupt events file falls back to the meta's own usage.
    """
    state = parse_events(events_path)
    results = state["results"]
    result_count = len(results)

    model = str(meta.get("model") or "")
    resolved_model = str(meta.get("resolved_model") or "")
    model_text = f"{model} {resolved_model}"
    status = str(meta.get("status") or "")
    parent = meta.get("parent_session_id")
    parent_id = parent if isinstance(parent, str) else None
    role = meta.get("role")
    role = role if isinstance(role, str) else None
    effort = meta.get("effort")
    effort = effort if isinstance(effort, str) else None
    title = str(meta.get("auto_title") or meta.get("label") or run_id)
    blocker_summary = str(meta.get("blocker_summary") or "")

    # --- local-Basalt cap spillover telemetry (wp-4yc.1) ------------------------
    spillover_from = str(meta.get("spillover_from") or "")
    spillover_to = str(meta.get("spillover_to") or "")
    spillover_reason = str(meta.get("spillover_reason") or "")
    local_basalt_active_at_launch = _opt_int(meta.get("local_basalt_active_at_launch"))
    local_basalt_cap = _opt_int(meta.get("local_basalt_cap"))
    spilled_over = bool(spillover_from or spillover_reason)

    meta_usage = meta.get("usage")
    if not isinstance(meta_usage, dict):
        meta_usage = {}
    nested_usage = meta_usage.get("usage")
    if not isinstance(nested_usage, dict):
        nested_usage = {}

    # --- turns ---------------------------------------------------------------
    unique_msg_ids = len(state["assistant_msg_ids"]) + state["assistant_unidentified"]
    sum_turns = sum(_int(event.get("num_turns")) for event in results)
    if result_count > 0:
        if sum_turns > 0:
            true_turns = max(sum_turns, unique_msg_ids)
        else:
            true_turns = unique_msg_ids
    else:
        true_turns = unique_msg_ids or _int(meta_usage.get("num_turns"))

    # --- tokens ----------------------------------------------------------------
    if result_count > 0:
        # Sum every invocation's counters; never inflate with live assistant sums.
        input_tokens = sum(_usage_int(event.get("usage"), "input_tokens") for event in results)
        cache_read_tokens = sum(
            _usage_int(event.get("usage"), "cache_read_input_tokens") for event in results
        )
        cache_creation_tokens = sum(
            _usage_int(event.get("usage"), "cache_creation_input_tokens") for event in results
        )
        output_tokens = sum(_usage_int(event.get("usage"), "output_tokens") for event in results)
    else:
        source = nested_usage or meta_usage
        input_tokens = _int(source.get("input_tokens"))
        cache_read_tokens = _int(source.get("cache_read_input_tokens"))
        cache_creation_tokens = _int(source.get("cache_creation_input_tokens"))
        output_tokens = _int(source.get("output_tokens"))
        if not any((input_tokens, cache_read_tokens, cache_creation_tokens, output_tokens)):
            for usage in state["assistant_usages"]:
                input_tokens = max(input_tokens, _int(usage.get("input_tokens")))
                cache_read_tokens = max(cache_read_tokens, _int(usage.get("cache_read_input_tokens")))
                cache_creation_tokens = max(
                    cache_creation_tokens, _int(usage.get("cache_creation_input_tokens"))
                )
                output_tokens = max(output_tokens, _int(usage.get("output_tokens")))

    # --- thinking tokens -------------------------------------------------------
    thinking_tokens = 0
    for event in results:
        details = event.get("usage")
        if isinstance(details, dict):
            details = details.get("output_tokens_details")
            if isinstance(details, dict):
                thinking_tokens += _int(details.get("thinking_tokens"))
    if thinking_tokens <= 0:
        thinking_tokens = state["system_thinking_delta"]
    if thinking_tokens <= 0:
        thinking_tokens = _int(meta_usage.get("estimated_thinking_tokens"))
    if thinking_tokens <= 0 and state["thinking_texts"]:
        thinking_tokens = sum(len(text) for text in state["thinking_texts"]) // 4

    # --- peak context ----------------------------------------------------------
    # Only per-turn assistant usage carries single-turn context size. A result
    # event's usage sums cache_read_input_tokens across every turn of the
    # invocation, so dividing it by the context window produces impossible
    # >1000% figures on providers (like OpenRouter/glm/deepseek) whose streaming
    # assistant frames omit per-turn usage. Leave peak context unmeasured (None)
    # whenever no assistant frame reported non-zero context tokens.
    peak_context_tokens = 0
    for usage in state["assistant_usages"]:
        turn_ctx = (
            _int(usage.get("input_tokens"))
            + _int(usage.get("cache_read_input_tokens"))
            + _int(usage.get("cache_creation_input_tokens"))
        )
        if turn_ctx > peak_context_tokens:
            peak_context_tokens = turn_ctx
    context_window = _context_window(model_text)
    if peak_context_tokens > 0 and context_window:
        max_context_tokens: int | None = peak_context_tokens
        max_context_pct: float | None = round(100.0 * peak_context_tokens / context_window, 1)
    else:
        max_context_tokens = None
        max_context_pct = None

    output_tokens_estimated = bool(result_count == 0 and meta_usage.get("output_tokens_estimated"))

    # --- duration ----------------------------------------------------------------
    meta_duration = meta.get("duration_s")
    if isinstance(meta_duration, bool) or not isinstance(meta_duration, (int, float)):
        meta_duration = None
    else:
        meta_duration = float(meta_duration)
    result_duration = sum(_num(event.get("duration_ms")) for event in results) / 1000.0
    if result_count > 1 and result_duration > (meta_duration or 0.0):
        duration_s = result_duration
    elif meta_duration is not None and meta_duration > 0:
        duration_s = meta_duration
    elif result_duration > 0:
        duration_s = result_duration
    else:
        started = _parse_ts_safe(meta.get("started_at"))
        finished = _parse_ts_safe(meta.get("finished_at"))
        if started is not None and finished is not None and finished > started:
            duration_s = (finished - started).total_seconds()
        else:
            duration_s = 0.0
    duration_s = round(duration_s, 2)

    # --- cost: local ($0), OpenRouter (token table), or CLI-reported ------------
    raw_cost = _cumulative_cost(results)
    if result_count == 0:
        meta_cost = meta_usage.get("total_cost_usd")
        if meta_cost is None:
            meta_cost = nested_usage.get("total_cost_usd")
        raw_cost = _num(meta_cost)
    is_local = _is_local_model(model_text)
    or_rates, or_pricing_key = _openrouter_rate_for_model(model, resolved_model)
    is_openrouter = or_rates is not None
    if is_local:
        pricing_source = "local"
        actual_openrouter_usd = 0.0
        actual_cost_usd = 0.0
        avoided_claude_equiv_usd = round(raw_cost, 4)
        avoided_api_usd = avoided_claude_equiv_usd
    elif is_openrouter:
        pricing_source = "openrouter_table"
        or_cost = compute_openrouter_cost_usd(
            input_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            output_tokens,
            or_rates,
        )
        actual_openrouter_usd = round(or_cost, 4)
        actual_cost_usd = actual_openrouter_usd
        avoided_claude_equiv_usd = round(max(0.0, raw_cost - or_cost), 4)
        avoided_api_usd = avoided_claude_equiv_usd
    else:
        pricing_source = "cli_reported"
        actual_openrouter_usd = 0.0
        actual_cost_usd = round(raw_cost, 4)
        avoided_claude_equiv_usd = 0.0
        avoided_api_usd = 0.0

    effective_tok_s = round(output_tokens / duration_s, 1) if duration_s > 0 else 0.0

    hit_max_turns = bool(meta.get("hit_max_turns")) or any(
        event.get("subtype") == "error_max_turns" for event in results
    )

    # --- tool friction ------------------------------------------------------------
    tool_calls_total = 0
    tool_calls_by_name = Counter()
    tool_errors_total = 0
    tool_errors_by_name = Counter()
    error_signatures = Counter()
    approval_denials_total = 0
    denied_prefixes = Counter()
    last_edit_failed = {}
    edit_retries = 0
    read_bloat_count = 0
    read_bloat_large_code_reads = 0
    read_bloat_nudges = 0
    source_index_calls = 0
    codeexec_calls = 0

    for entry in state["tool_log"]:
        if entry[0] == "use":
            _, tid, name, tool_input = entry
            tool_calls_total += 1
            tool_calls_by_name[name or "(unknown)"] += 1
            if name in ("Bash", "PowerShell"):
                text = _input_text(tool_input).lower()
                if "source-index" in text:
                    source_index_calls += 1
                if "codeexec" in text or "code_execution" in text:
                    codeexec_calls += 1
            elif name == "Skill":
                text = _input_text(tool_input).lower()
                if "source-index" in text:
                    source_index_calls += 1
                if "code-execution" in text or "codeexec" in text:
                    codeexec_calls += 1
            if name == "Edit":
                file_path = str(tool_input.get("file_path") or "")
                if last_edit_failed.get(file_path):
                    edit_retries += 1
        else:
            _, tid, is_error, text = entry
            info = state["tool_uses"].get(tid)
            name = info[0] if info else ""
            tool_input = info[1] if info else {}
            if is_error:
                tool_errors_total += 1
                if name:
                    tool_errors_by_name[name] += 1
                signature = _error_signature(text)
                if signature:
                    error_signatures[signature] += 1
                if _is_approval_denial(text):
                    approval_denials_total += 1
                    denied_prefixes[_denied_command_prefix(name, tool_input)] += 1
            if name == "Edit":
                file_path = str(tool_input.get("file_path") or "")
                # Failed edit arms the retry flag; a success clears it.
                last_edit_failed[file_path] = bool(is_error)
            if _READ_BLOAT_NUDGE_MARKER in (text or "").lower():
                # A guardrail nudge observed in this tool result (wp-8zf.6).
                read_bloat_nudges += 1
            if name == "Read" and not is_error:
                offset_val = tool_input.get("offset")
                limit_val = tool_input.get("limit")
                has_offset = isinstance(offset_val, (int, float)) and not isinstance(offset_val, bool)
                has_limit = isinstance(limit_val, (int, float)) and not isinstance(limit_val, bool)
                full_file = (not has_offset or _int(offset_val) <= 1) and (
                    not has_limit or _int(limit_val) > _READ_BLOAT_LINE_LIMIT
                )
                if full_file:
                    line_count = len(text.splitlines())
                    byte_count = len(text.encode("utf-8"))
                    if line_count > _READ_BLOAT_LINE_LIMIT or byte_count > _READ_BLOAT_BYTE_LIMIT:
                        read_bloat_count += 1
                # wp-8zf.6 guardrail rule: every successful Read of a large
                # (>400-line) code file counts, ranged slices included -- the
                # result text is the best events-only proxy for the file size.
                read_path = str(tool_input.get("file_path") or "")
                if os.path.splitext(read_path)[1].lower() in _READ_BLOAT_GUARD_EXTENSIONS:
                    if len(text.splitlines()) > _READ_BLOAT_GUARD_LINE_LIMIT:
                        read_bloat_large_code_reads += 1

    # --- wp-8zf.6 read-bloat guardrail rollup --------------------------------
    # Nudge markers can also surface in the run meta (e.g. pasted into a
    # blocker note), and the harness may record its own per-run counter.
    if _READ_BLOAT_NUDGE_MARKER in str(meta.get("blocker_summary") or "").lower():
        read_bloat_nudges += 1
    read_bloat_guard_hits = read_bloat_large_code_reads + read_bloat_nudges
    unindexed_large_reads = _int(meta.get("unindexed_large_reads"))

    used_source_index = source_index_calls > 0
    used_codeexec = codeexec_calls > 0
    cohort = "post-source-index" if (used_source_index or used_codeexec) else "pre-source-index"
    tool_error_rate = round(tool_errors_total / max(1, tool_calls_total), 3)

    top_error_signatures = [
        {"signature": signature, "count": count}
        for signature, count in sorted(error_signatures.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    ]
    denied_command_prefixes = [
        {"prefix": prefix, "count": count}
        for prefix, count in sorted(denied_prefixes.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    # --- candidate failure buckets --------------------------------------------------
    # Every non-done run is examined, plus any run showing high friction (the
    # brief's examples, extended with heavy read bloat).
    high_ctx = max_context_pct is not None and max_context_pct > 50.0
    high_friction = (
        tool_errors_total >= 3
        or edit_retries >= 2
        or high_ctx
        or hit_max_turns
        or read_bloat_count > 5
    )
    candidate_buckets = []
    if status != "done" or high_friction:
        if high_ctx or (read_bloat_count > 5 and not used_source_index):
            candidate_buckets.append("context_bloat")
        if edit_retries >= 2 or tool_errors_by_name.get("Edit", 0) >= 3:
            candidate_buckets.append("edit_friction")
        shell_errors = tool_errors_by_name.get("Bash", 0) + tool_errors_by_name.get("PowerShell", 0)
        blocker_lower = blocker_summary.lower()
        if shell_errors >= 4 or (
            status == "blocked" and any(kw in blocker_lower for kw in _BLOCKED_KEYWORDS)
        ):
            candidate_buckets.append("test_loop_friction")
        if hit_max_turns and tool_errors_total < 4:
            candidate_buckets.append("turn_budget_exhaustion")
        if status in _BAD_STATUSES and not candidate_buckets:
            candidate_buckets.append("brief_or_capability")

    return {
        "run_id": run_id,
        "parent_id": parent_id,
        "title": title,
        "label": str(meta.get("label") or ""),
        "model": model,
        "resolved_model": resolved_model,
        "role": role,
        "effort": effort,
        "status": status,
        "started_at": str(meta.get("started_at") or ""),
        "hit_max_turns": hit_max_turns,
        "blocker_summary": blocker_summary,
        "duration_s": duration_s,
        "result_count": result_count,
        "true_turns": true_turns,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "output_tokens": output_tokens,
        "output_tokens_estimated": output_tokens_estimated,
        "thinking_tokens": thinking_tokens,
        "max_context_tokens": max_context_tokens,
        "context_window": context_window,
        "max_context_pct": max_context_pct,
        "effective_tok_s": effective_tok_s,
        "is_local": is_local,
        "is_openrouter": is_openrouter,
        "pricing_source": pricing_source,
        "openrouter_pricing_key": or_pricing_key,
        "raw_cost_usd": round(raw_cost, 4),
        "actual_cost_usd": actual_cost_usd,
        "actual_openrouter_usd": actual_openrouter_usd,
        "avoided_claude_equiv_usd": avoided_claude_equiv_usd,
        "avoided_api_usd": avoided_api_usd,
        "tool_calls_total": tool_calls_total,
        "tool_calls_by_name": dict(tool_calls_by_name),
        "tool_errors_total": tool_errors_total,
        "tool_errors_by_name": dict(tool_errors_by_name),
        "tool_error_rate": tool_error_rate,
        "top_error_signatures": top_error_signatures,
        "approval_denials_total": approval_denials_total,
        "denied_command_prefixes": denied_command_prefixes,
        "edit_retries": edit_retries,
        "read_bloat_count": read_bloat_count,
        "read_bloat_guard_hits": read_bloat_guard_hits,
        "read_bloat_nudges": read_bloat_nudges,
        "unindexed_large_reads": unindexed_large_reads,
        "used_source_index": used_source_index,
        "source_index_calls": source_index_calls,
        "used_codeexec": used_codeexec,
        "codeexec_calls": codeexec_calls,
        "cohort": cohort,
        "candidate_buckets": candidate_buckets,
        "spillover_from": spillover_from,
        "spillover_to": spillover_to,
        "spillover_reason": spillover_reason,
        "local_basalt_active_at_launch": local_basalt_active_at_launch,
        "local_basalt_cap": local_basalt_cap,
        "spilled_over": spilled_over,
    }


def _match_model(meta, filt):
    if not filt:
        return True
    text = f"{meta.get('model') or ''} {meta.get('resolved_model') or ''}".lower()
    return str(filt).lower() in text


def _match_parent(meta, filt):
    if not filt:
        return True

    def norm(value):
        text = str(value or "").strip().lower()
        if text.startswith("harness:"):
            text = text[len("harness:"):]
        return text

    run_parent = norm(meta.get("parent_session_id"))
    wanted = norm(filt)
    if not wanted or not run_parent:
        return False
    return wanted in run_parent or run_parent in wanted


def _match_role(meta, role_spec):
    spec = str(role_spec or "").strip().lower()
    if not spec:
        spec = "pup,reviewer"
    if spec == "all":
        return True
    roles = {item.strip() for item in spec.split(",") if item.strip()}
    run_role = str(meta.get("role") or "").strip().lower()
    return run_role in roles


def _median(values):
    return statistics.median(values) if values else 0.0


def _percentile(values, pct):
    """Linear-interpolation percentile over a list of numbers."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct / 100.0
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[int(rank)]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


def summarize_runs(runs):
    """Aggregate scorecard for a list of run dicts (overall, by model, by cohort)."""
    total = len(runs)

    def count_by(predicate):
        return sum(1 for run in runs if predicate(run))

    counts = {
        "total": total,
        "done": count_by(lambda run: run["status"] == "done"),
        "partial": count_by(lambda run: run["status"] == "partial"),
        "blocked": count_by(lambda run: run["status"] == "blocked"),
        "stopped": count_by(lambda run: run["status"] == "stopped"),
        "error": count_by(lambda run: run["status"] in ("error", "failed")),
        "running": count_by(lambda run: run["status"] == "running"),
        "spillover": count_by(lambda run: bool(run.get("spilled_over"))),
    }

    def rate(n):
        return round(n / total, 3) if total else 0.0

    ctx_measured = [run["max_context_pct"] for run in runs if run["max_context_pct"] is not None]
    metric_values = {
        "true_turns": [run["true_turns"] for run in runs],
        "duration_s": [run["duration_s"] for run in runs],
        "output_tokens": [run["output_tokens"] for run in runs],
        "effective_tok_s": [run["effective_tok_s"] for run in runs],
        "tool_error_rate": [run["tool_error_rate"] for run in runs],
        "edit_retries": [run["edit_retries"] for run in runs],
    }
    stats = {}
    for name, values in metric_values.items():
        stats[f"median_{name}"] = round(_median(values), 1)
        stats[f"p90_{name}"] = round(_percentile(values, 90), 1)
    stats["max_context_measured_count"] = len(ctx_measured)
    stats["median_max_context_pct"] = round(_median(ctx_measured), 1) if ctx_measured else None
    stats["p90_max_context_pct"] = round(_percentile(ctx_measured, 90), 1) if ctx_measured else None

    approval_denials_total = sum(run.get("approval_denials_total", 0) for run in runs)
    prefix_counts = Counter()
    prefix_runs = Counter()
    for run in runs:
        for item in run.get("denied_command_prefixes") or []:
            pref = item.get("prefix")
            cnt = _int(item.get("count"))
            if pref and cnt > 0:
                prefix_counts[pref] += cnt
                prefix_runs[pref] += 1
    top_denied_prefixes = [
        {"prefix": pref, "count": cnt, "runs": prefix_runs[pref]}
        for pref, cnt in sorted(prefix_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
    ]

    # wp-8zf.6: guardrail hits (large un-indexed code Reads + observed nudges).
    read_bloat_hits = sum(_int(run.get("read_bloat_guard_hits")) for run in runs)
    read_bloat_runs = sum(1 for run in runs if _int(run.get("read_bloat_guard_hits")) > 0)

    return {
        "counts": counts,
        "completion_rate": rate(counts["done"]),
        "partial_rate": rate(counts["partial"]),
        "blocked_rate": rate(counts["blocked"]),
        "error_rate": rate(counts["error"]),
        "spillover_rate": rate(counts["spillover"]),
        "actual_cost_usd_total": round(sum(run["actual_cost_usd"] for run in runs), 4),
        "actual_openrouter_usd_total": round(sum(run.get("actual_openrouter_usd", 0.0) for run in runs), 4),
        "avoided_claude_equiv_usd_total": round(sum(run.get("avoided_claude_equiv_usd", run["avoided_api_usd"]) for run in runs), 4),
        "avoided_api_usd_total": round(sum(run["avoided_api_usd"] for run in runs), 4),
        "raw_claude_equiv_usd_total": round(sum(run["raw_cost_usd"] for run in runs), 4),
        "approval_denials_total": approval_denials_total,
        "approval_denials_per_run": round(approval_denials_total / total, 2) if total else 0.0,
        "top_denied_prefixes": top_denied_prefixes,
        "read_bloat_hits": read_bloat_hits,
        "read_bloat_runs": read_bloat_runs,
        **stats,
    }


def _group_by(runs, key_fn):
    groups = {}
    for run in runs:
        groups.setdefault(key_fn(run), []).append(run)
    return {key: groups[key] for key in sorted(groups)}


def aggregate_read_bloat_log(log_path):
    """Roll up read-bloat guardrail JSONL telemetry rows (wp-8zf.6).

    Reads the ``hooks/read_bloat_guard.py`` nudge log (one JSON row per
    emitted nudge: ``ts``, ``session_key``, ``path``, ``line_count``,
    ``raw_large_reads``, ``nudge_emitted``). Malformed lines are skipped and a
    missing or unreadable file yields an all-zero summary; never raises.
    """
    summary = {
        "path": str(log_path),
        "rows": 0,
        "sessions": 0,
        "total_line_count": 0,
        "top_paths": [],
    }
    try:
        raw = pathlib.Path(log_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return summary
    sessions = set()
    paths = Counter()
    rows = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        rows += 1
        session = str(entry.get("session_key") or "").strip()
        if session:
            sessions.add(session)
        target = str(entry.get("path") or "").strip()
        if target:
            paths[target] += 1
        summary["total_line_count"] += _int(entry.get("line_count"))
    summary["rows"] = rows
    summary["sessions"] = len(sessions)
    summary["top_paths"] = [{"path": p, "count": c} for p, c in paths.most_common(5)]
    return summary


# --- wp-1j5.8: rented-node (rented-basalt) coop-telemetry cohort -------------
# ``coop-telemetry.jsonl`` is written metadata-only by
# ``packages/wolfeden/rented_node_lifecycle.py`` (spec §5.2; seam S4/D7):
# strictly no prompts, responses, repo paths or secrets. This script is
# standalone (stdlib only, no wolfeden imports), so the read allowlist is
# duplicated here on purpose: the aggregator reads ONLY these fields and
# ignores anything else a hand-edited file might carry.

COOP_TELEMETRY_FILENAME = "coop-telemetry.jsonl"
COOP_TELEMETRY_STATE_DIR_ENV = "WOLFEPACK_PILOT_STATE_DIR"
COOP_TELEMETRY_FIELDS = (
    "timestamp", "node_id", "task_id",
    "tokens_in", "tokens_out", "prefix_hit_rate", "ttft_ms", "tok_per_s",
    "cancel_release_ms", "estimated_cost_usd", "status",
)
COOP_TELEMETRY_NUMERIC_FIELDS = (
    "tokens_in", "tokens_out", "prefix_hit_rate", "ttft_ms", "tok_per_s",
    "cancel_release_ms", "estimated_cost_usd",
)
COOP_TELEMETRY_SUMMARY_FIELDS = (
    "tokens_in", "tokens_out", "prefix_hit_rate", "ttft_ms", "tok_per_s",
    "cancel_release_ms",
)


def _default_coop_telemetry_path():
    """``$WOLFEPACK_PILOT_STATE_DIR/coop-telemetry.jsonl`` or the pilot default."""
    raw = os.environ.get(COOP_TELEMETRY_STATE_DIR_ENV, "").strip()
    base = pathlib.Path(raw) if raw else pathlib.Path.home() / ".wolfepack" / "pilot"
    return base / COOP_TELEMETRY_FILENAME


def _coop_avg(values):
    vals = [_num(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _new_coop_group():
    group = {"records": 0, "statuses": {}}
    for field in COOP_TELEMETRY_SUMMARY_FIELDS:
        group[f"{field}_sum"] = 0.0
        group[f"{field}_values"] = []
    group["estimated_cost_usd_total"] = 0.0
    return group


def _finalize_coop_group(group):
    out = {"records": group["records"], "statuses": dict(group["statuses"])}
    for field in ("tokens_in", "tokens_out"):
        out[field] = _int(group[f"{field}_sum"])
    out["estimated_cost_usd_total"] = round(group["estimated_cost_usd_total"], 6)
    for field in ("prefix_hit_rate", "ttft_ms", "tok_per_s", "cancel_release_ms"):
        out[f"{field}_avg"] = _coop_avg(group[f"{field}_values"])
    return out


def aggregate_coop_telemetry(log_path=None):
    """Roll up metadata-only ``coop-telemetry.jsonl`` rows (wp-1j5.8, B7).

    Returns a summary dict grouped by ``node_id`` (the rented-node cohort),
    or ``None`` when the file is absent or carries no records — the
    backward-compatible no-op for cohorts that never ran on the rented node.
    Malformed lines are skipped (``skipped_lines``); only the allowlisted
    fields are read, so prompts/secrets can never surface in the report.
    """
    target = pathlib.Path(log_path) if log_path else _default_coop_telemetry_path()
    if not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    skipped = 0
    groups = {}
    records = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(entry, dict):
            skipped += 1
            continue
        node_id = str(entry.get("node_id") or "unknown").strip() or "unknown"
        group = groups.setdefault(node_id, _new_coop_group())
        group["records"] += 1
        records += 1
        status = str(entry.get("status") or "unknown").strip() or "unknown"
        group["statuses"][status] = group["statuses"].get(status, 0) + 1
        for field in ("tokens_in", "tokens_out"):
            group[f"{field}_sum"] += _num(entry.get(field))
        group["estimated_cost_usd_total"] += _num(entry.get("estimated_cost_usd"))
        for field in ("prefix_hit_rate", "ttft_ms", "tok_per_s", "cancel_release_ms"):
            value = entry.get(field)
            if value is not None and not isinstance(value, bool):
                try:
                    group[f"{field}_values"].append(float(value))
                except (TypeError, ValueError):
                    pass
    if not records:
        return None
    return {
        "schema_version": "coop_telemetry_summary.v1",
        "path": str(target),
        "records": records,
        "skipped_lines": skipped,
        "nodes": {name: _finalize_coop_group(group) for name, group in groups.items()},
        "totals": _finalize_coop_group(
            _merge_coop_groups(groups.values())
        ) if groups else None,
    }


def _merge_coop_groups(groups):
    merged = _new_coop_group()
    for group in groups:
        merged["records"] += group["records"]
        merged["estimated_cost_usd_total"] += group["estimated_cost_usd_total"]
        for field in ("tokens_in", "tokens_out"):
            merged[f"{field}_sum"] += group[f"{field}_sum"]
        for status, count in group["statuses"].items():
            merged["statuses"][status] = merged["statuses"].get(status, 0) + count
        for field in ("prefix_hit_rate", "ttft_ms", "tok_per_s", "cancel_release_ms"):
            merged[f"{field}_values"].extend(group[f"{field}_values"])
    return merged


def audit_runs(runs_dir=None, since="24h", until=None, model=None, parent=None,
               role="pup,reviewer", now=None, read_bloat_log=None,
               mtime_slack_sec=None, coop_telemetry=None):
    """Audit every run in ``runs_dir`` inside the time window; return the report dict.

    Raises ``ValueError`` for unparseable ``since`` / ``until`` specs. A missing
    runs directory is not an error: the report comes back empty with a warning.
    ``read_bloat_log`` optionally names a read-bloat guardrail JSONL telemetry
    log to roll up into ``report["read_bloat_telemetry"]`` (wp-8zf.6).
    ``coop_telemetry`` (wp-1j5.8) rolls up the metadata-only
    ``coop-telemetry.jsonl`` rented-node cohort into
    ``report["coop_telemetry"]``: ``None`` auto-detects
    ``$WOLFEPACK_PILOT_STATE_DIR/coop-telemetry.jsonl`` (or
    ``~/.wolfepack/pilot/coop-telemetry.jsonl``), ``False`` disables, and a
    string names the file. Absent/empty records are a no-op (``None``).

    wp-8zf.4 mtime pre-filter: with a ``--since`` lower bound in effect, each
    run's ``.meta.json`` / ``.events.jsonl`` mtimes are compared BEFORE either
    file is opened; a run whose newest mtime is older than ``since - slack``
    cannot fall inside the window and is skipped without a read or a parse.
    ``mtime_slack_sec`` overrides ``MTIME_PREFILTER_SLACK_SEC``. The report
    carries two additive counters: ``files_scanned`` (every ``.meta.json``
    candidate discovered) and ``files_mtime_skipped`` (candidates the pre-filter
    skipped outright, neither file opened).
    """
    now = now if now is not None else _utcnow()
    runs_dir = pathlib.Path(runs_dir) if runs_dir else DEFAULT_RUNS_DIR

    since_dt = parse_time_spec(since, now)
    until_dt = parse_time_spec(until, now)

    warnings = []
    run_dicts = []
    files_scanned = 0
    files_mtime_skipped = 0
    if runs_dir.is_dir():
        # wp-8zf.4 mtime pre-filter invariant: every write to a run's
        # .meta.json / .events.jsonl happens at or after started_at, so the
        # file mtimes are >= started_at. When the newest mtime of the pair is
        # older than since - slack, started_at is older than since too and the
        # run cannot fall inside [since, until]: skip it without opening or
        # parsing either file. The slack absorbs filesystem timestamp
        # granularity, clock skew and small post-run touches.
        # ONLY the --since lower bound is mtime-skippable. The --until upper
        # bound is NOT: a run that started before `until` can have its files
        # touched afterwards (blocker notes, post-run annotation, copies), so
        # mtime > until proves nothing about started_at.
        slack_sec = (
            MTIME_PREFILTER_SLACK_SEC if mtime_slack_sec is None
            else float(mtime_slack_sec)
        )
        mtime_cutoff = since_dt.timestamp() - slack_sec if since_dt is not None else None
        for meta_path in sorted(runs_dir.glob(f"*{META_SUFFIX}")):
            run_id = meta_path.name[: -len(META_SUFFIX)]
            events_path = runs_dir / f"{run_id}{EVENTS_SUFFIX}"
            files_scanned += 1
            if mtime_cutoff is not None:
                newest_mtime = _newest_mtime(meta_path, events_path)
                if newest_mtime is not None and newest_mtime < mtime_cutoff:
                    files_mtime_skipped += 1
                    continue
            meta = _load_meta(meta_path)
            if not _match_model(meta, model):
                continue
            if not _match_parent(meta, parent):
                continue
            if not _match_role(meta, role):
                continue
            # The window filter runs before analyze_run(), so a run outside
            # [since, until] never has its .events.jsonl opened or parsed.
            run_ts = _run_timestamp(meta, meta_path)
            if run_ts is not None:
                if since_dt is not None and run_ts < since_dt:
                    continue
                if until_dt is not None and run_ts > until_dt:
                    continue
            run_dicts.append(analyze_run(run_id, meta, meta_path, events_path))
    else:
        warnings.append(f"runs directory not found: {runs_dir}")

    run_dicts.sort(key=lambda run: (run.get("started_at") or "", run.get("run_id") or ""))

    overall_summary = summarize_runs(run_dicts)
    return {
        "generated_at": now.isoformat(),
        "filters": {
            "runs_dir": str(runs_dir),
            "since": since,
            "until": until,
            "model": model,
            "parent": parent,
            "role": role,
            "since_resolved": since_dt.isoformat() if since_dt else None,
            "until_resolved": until_dt.isoformat() if until_dt else None,
        },
        "warnings": warnings,
        # wp-8zf.4 scan telemetry: every .meta.json candidate discovered, and
        # how many the mtime pre-filter skipped without opening either file.
        "files_scanned": files_scanned,
        "files_mtime_skipped": files_mtime_skipped,
        "overall": overall_summary,
        "top_denied_prefixes": overall_summary["top_denied_prefixes"],
        "read_bloat_telemetry": (
            aggregate_read_bloat_log(read_bloat_log) if read_bloat_log else None
        ),
        # wp-1j5.8: rented-node (rented-basalt) cohort from coop-telemetry.jsonl;
        # None (absent records) keeps every existing report byte-identical.
        "coop_telemetry": (
            None if coop_telemetry is False
            else aggregate_coop_telemetry(coop_telemetry)
        ),
        "by_model": {
            name: summarize_runs(group)
            for name, group in _group_by(run_dicts, lambda run: run["model"] or "unknown").items()
        },
        "by_cohort": {
            name: summarize_runs(group)
            for name, group in _group_by(run_dicts, lambda run: run["cohort"]).items()
        },
        "runs": run_dicts,
        "flagged_runs": [
            run for run in run_dicts
            if run["candidate_buckets"] or run["status"] not in ("done",)
        ],
    }


def _md_cell(value):
    text = str(value if value is not None else "")
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _fmt1(value):
    if value is None:
        return "-"
    return f"{float(value):.1f}"


def _fmt_tok(value):
    return f"{int(round(float(value))):,}"


def _fmt_pct(value):
    return f"{float(value) * 100:.1f}%"


def _fmt_usd(value):
    amt = float(value)
    if 0 < abs(amt) < 0.01:
        return f"${amt:.4f}"
    return f"${amt:.2f}"


def _render_overall_table(overall):
    counts = overall["counts"]
    rows = [
        ("Runs", f"{counts['total']} (done {counts['done']}, partial {counts['partial']}, "
                 f"blocked {counts['blocked']}, stopped {counts['stopped']}, "
                 f"error/failed {counts['error']}, running {counts['running']})"),
        ("Completion rate", _fmt_pct(overall["completion_rate"])),
        ("Partial rate", _fmt_pct(overall["partial_rate"])),
        ("Blocked rate", _fmt_pct(overall["blocked_rate"])),
        ("Error rate", _fmt_pct(overall["error_rate"])),
        ("Actual cash spend ($)", _fmt_usd(overall["actual_cost_usd_total"])),
        ("Actual OpenRouter spend ($)", _fmt_usd(overall["actual_openrouter_usd_total"])),
        ("Avoided Claude-equiv spend ($)", _fmt_usd(overall["avoided_claude_equiv_usd_total"])),
        ("Approval denials", f"{overall['approval_denials_total']} ({overall['approval_denials_per_run']:.2f}/run)"),
        ("Read bloat guard hits", f"{overall.get('read_bloat_hits', 0)} across "
         f"{overall.get('read_bloat_runs', 0)} of {counts['total']} runs"),
        ("Median turns", _fmt1(overall["median_true_turns"])),
        ("p90 turns", _fmt1(overall["p90_true_turns"])),
        ("Median duration (s)", _fmt1(overall["median_duration_s"])),
        ("p90 duration (s)", _fmt1(overall["p90_duration_s"])),
        ("Median output tokens", _fmt_tok(overall["median_output_tokens"])),
        ("p90 output tokens", _fmt_tok(overall["p90_output_tokens"])),
        ("Median peak ctx %", _fmt1(overall["median_max_context_pct"])),
        ("p90 peak ctx %", _fmt1(overall["p90_max_context_pct"])),
        ("Peak ctx % coverage", f"{overall['max_context_measured_count']} of {counts['total']} runs"),
        ("Median tok/s", _fmt1(overall["median_effective_tok_s"])),
        ("p90 tok/s", _fmt1(overall["p90_effective_tok_s"])),
        ("Median tool error rate", _fmt1(overall["median_tool_error_rate"])),
        ("p90 tool error rate", _fmt1(overall["p90_tool_error_rate"])),
        ("Median edit retries", _fmt1(overall["median_edit_retries"])),
        ("p90 edit retries", _fmt1(overall["p90_edit_retries"])),
    ]
    lines = ["| Metric | Value |", "| --- | --- |"]
    lines.extend(f"| {_md_cell(name)} | {_md_cell(value)} |" for name, value in rows)
    return lines


def _render_model_table(by_model):
    lines = [
        "| Model | Runs | Done | Partial | Blocked | Error | Median turns | "
        "Median dur (s) | Median out tok | Median tok/s | Actual cash $ | Actual OR $ | Avoided Claude-equiv $ |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, stats in by_model.items():
        counts = stats["counts"]
        lines.append(
            f"| {_md_cell(name)} | {counts['total']} | {counts['done']} | {counts['partial']} | "
            f"{counts['blocked']} | {counts['error']} | {_fmt1(stats['median_true_turns'])} | "
            f"{_fmt1(stats['median_duration_s'])} | {_fmt_tok(stats['median_output_tokens'])} | "
            f"{_fmt1(stats['median_effective_tok_s'])} | {_fmt_usd(stats['actual_cost_usd_total'])} | "
            f"{_fmt_usd(stats['actual_openrouter_usd_total'])} | "
            f"{_fmt_usd(stats['avoided_claude_equiv_usd_total'])} |"
        )
    if not by_model:
        lines.append("| (none) | 0 | 0 | 0 | 0 | 0 | 0.0 | 0.0 | 0 | 0.0 | $0.00 | $0.00 | $0.00 |")
    return lines


def _render_denied_prefixes_section(top_denied_prefixes):
    lines = ["## Top denied command prefixes", ""]
    if not top_denied_prefixes:
        lines.append("_None - zero command approval denials in this window._")
        return lines
    lines.append("| Denied command prefix | Denials | Runs |")
    lines.append("| --- | ---: | ---: |")
    for item in top_denied_prefixes:
        lines.append(
            f"| `{_md_cell(item['prefix'])}` | {item['count']} | {item['runs']} |"
        )
    return lines


def _render_read_bloat_telemetry_section(telemetry):
    """wp-8zf.6: rollup of the runtime guardrail's JSONL nudge log."""
    lines = ["## Read-bloat guardrail telemetry", ""]
    if not isinstance(telemetry, dict) or not telemetry.get("rows"):
        lines.append("_No read-bloat guardrail telemetry rows in this window._")
        return lines
    lines.append(f"- Log: `{_md_cell(telemetry.get('path') or '')}`")
    lines.append(
        f"- Nudges emitted: {telemetry.get('rows', 0)} across "
        f"{telemetry.get('sessions', 0)} session(s)"
    )
    lines.append(f"- Lines of large code files raw-read: {telemetry.get('total_line_count', 0)}")
    top_paths = telemetry.get("top_paths") or []
    if top_paths:
        lines.append("- Top raw-read targets:")
        for item in top_paths:
            lines.append(f"  - `{_md_cell(item['path'])}` (x{_int(item['count'])})")
    return lines


def _render_coop_telemetry_section(summary):
    """wp-1j5.8: rented-node (rented-basalt) cohort summary from coop telemetry.

    One line per ``node_id`` so the pilot produces the same receipt shape as
    the $0 local cohorts (spec §3.8). Only allowlisted metadata appears here.
    """
    lines = ["## Rented-node (rented-basalt) cohort", ""]
    if not isinstance(summary, dict) or not summary.get("records"):
        lines.append("_No coop-telemetry records in this window._")
        return lines
    nodes = summary.get("nodes") or {}
    lines.append(f"- Log: `{_md_cell(summary.get('path') or '')}`")
    lines.append(
        f"- Records: {summary['records']} across {len(nodes)} node(s)"
        + (f" (skipped {summary.get('skipped_lines', 0)} malformed line(s))"
           if summary.get("skipped_lines") else "")
    )
    for node_id in sorted(nodes):
        node = nodes[node_id]
        prefix = node.get("prefix_hit_rate_avg")
        # ``prefix_hit_rate`` is a 0..1 rate per the RFC telemetry subset; a
        # value > 1 is already a percentage (defensive: never multiply twice).
        prefix_pct = None
        if prefix is not None:
            prefix_pct = prefix * 100.0 if prefix <= 1.0 else prefix
        ttft = node.get("ttft_ms_avg")
        toks = node.get("tok_per_s_avg")
        cancel = node.get("cancel_release_ms_avg")
        statuses = ", ".join(f"{k} {v}" for k, v in sorted(node["statuses"].items()))
        lines.append(
            f"- `{_md_cell(node_id)}`: {node['records']} run(s) | "
            f"tokens in {_fmt_tok(node['tokens_in'])} / out {_fmt_tok(node['tokens_out'])} | "
            f"prefix hit {'-' if prefix_pct is None else _fmt1(prefix_pct) + '%'} | "
            f"TTFT {'-' if ttft is None else _fmt1(ttft) + 'ms'} | "
            f"{'-' if toks is None else _fmt1(toks) + ' tok/s'} | "
            f"cancel release {'-' if cancel is None else _fmt1(cancel) + 'ms'} | "
            f"est. cost {_fmt_usd(node['estimated_cost_usd_total'])} | statuses: {statuses or '-'}"
        )
    return lines


def _render_cohort_section(by_cohort):
    lines = ["## Cohort comparison", ""]
    pre = by_cohort.get("pre-source-index")
    post = by_cohort.get("post-source-index")
    if pre and post:
        lines.append("Both cohorts are present; compare the medians below.")
    elif pre:
        lines.append("Only `pre-source-index` runs are in this window - no comparison possible yet.")
    elif post:
        lines.append("Only `post-source-index` runs are in this window - no comparison possible yet.")
    else:
        lines.append("No runs in the window.")
    lines.append("")
    if not (pre or post):
        return lines
    metric_rows = [
        ("Runs", lambda s: str(s["counts"]["total"])),
        ("Median turns", lambda s: _fmt1(s["median_true_turns"])),
        ("Median duration (s)", lambda s: _fmt1(s["median_duration_s"])),
        ("Median output tokens", lambda s: _fmt_tok(s["median_output_tokens"])),
        ("Median tok/s", lambda s: _fmt1(s["median_effective_tok_s"])),
        ("Median peak ctx %", lambda s: _fmt1(s["median_max_context_pct"])),
        ("Median tool error rate", lambda s: _fmt1(s["median_tool_error_rate"])),
        ("Median edit retries", lambda s: _fmt1(s["median_edit_retries"])),
        ("Actual cash spend ($)", lambda s: _fmt_usd(s["actual_cost_usd_total"])),
        ("Actual OpenRouter spend ($)", lambda s: _fmt_usd(s["actual_openrouter_usd_total"])),
        ("Avoided Claude-equiv spend ($)", lambda s: _fmt_usd(s["avoided_claude_equiv_usd_total"])),
        ("Approval denials / run", lambda s: f"{s['approval_denials_per_run']:.2f}"),
    ]
    lines.append("| Metric | pre-source-index | post-source-index |")
    lines.append("| --- | --- | --- |")
    for name, getter in metric_rows:
        pre_val = getter(pre) if pre else "-"
        post_val = getter(post) if post else "-"
        lines.append(f"| {name} | {pre_val} | {post_val} |")
    return lines


def _render_runs_table(runs):
    lines = [
        "| Run | Status | Model | Turns | Dur (s) | Out tok | Tok/s | Peak ctx % | "
        "Tool errs | Edit retries | Read bloat | SI/CE | Buckets |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for run in runs:
        si_ce = []
        if run["used_source_index"]:
            si_ce.append("SI")
        if run["used_codeexec"]:
            si_ce.append("CE")
        lines.append(
            f"| {_md_cell(run['run_id'])} | {_md_cell(run['status'] or '?')} | "
            f"{_md_cell(run['model'] or '?')} | {run['true_turns']} | "
            f"{_fmt1(run['duration_s'])} | {_fmt_tok(run['output_tokens'])} | "
            f"{_fmt1(run['effective_tok_s'])} | {_fmt1(run['max_context_pct'])} | "
            f"{run['tool_errors_total']} | {run['edit_retries']} | {run['read_bloat_count']} | "
            f"{'+'.join(si_ce) or '-'} | "
            f"{_md_cell(', '.join(run['candidate_buckets']) or '-')} |"
        )
    if not runs:
        lines.append("| (no runs matched) | - | - | 0 | 0.0 | 0 | 0.0 | 0.0 | 0 | 0 | 0 | - | - |")
    return lines


def _render_flagged_section(flagged):
    lines = ["## Flagged / high-friction runs", ""]
    if not flagged:
        lines.append("_None - every run in the window finished clean._")
        return lines
    for run in flagged:
        lines.append(f"### {_md_cell(run['run_id'])} - {_md_cell(run['title'])} ({_md_cell(run['status'] or '?')})")
        lines.append("")
        lines.append(f"- Model: `{_md_cell(run['model'] or '?')}` | Cohort: {_md_cell(run['cohort'])} | "
                     f"Turns: {run['true_turns']} | Duration: {_fmt1(run['duration_s'])}s")
        if run["candidate_buckets"]:
            lines.append(f"- Candidate buckets: {', '.join(run['candidate_buckets'])}")
        if run["hit_max_turns"]:
            lines.append("- Hit the max-turns budget.")
        if run["blocker_summary"]:
            lines.append(f"- Blocker: {_md_cell(run['blocker_summary'])}")
        if run.get("denied_command_prefixes"):
            lines.append("- Denied command prefixes:")
            for item in run["denied_command_prefixes"][:5]:
                lines.append(f"  - `{_md_cell(item['prefix'])}` (x{item['count']})")
        if run["top_error_signatures"]:
            lines.append("- Top error signatures:")
            for item in run["top_error_signatures"]:
                lines.append(f"  - `{_md_cell(item['signature'])}` (x{item['count']})")
        lines.append("")
    return lines


def render_markdown(report):
    """Render the audit report dict as a Markdown document."""
    filters = report["filters"]
    overall = report["overall"]
    counts = overall["counts"]
    lines = [
        "# Pup / Reviewer Retro Audit",
        "",
        f"- Generated: {_md_cell(report['generated_at'])}",
        f"- Runs dir: `{_md_cell(filters['runs_dir'])}`",
    ]
    window = f"since {_md_cell(filters['since'] or 'beginning')}"
    if filters.get("until"):
        window += f", until {_md_cell(filters['until'])}"
    lines.append(f"- Window: {window} ({counts['total']} runs matched)")
    active = []
    if filters.get("model"):
        active.append(f"model ~ {_md_cell(filters['model'])}")
    if filters.get("parent"):
        active.append(f"parent ~ {_md_cell(filters['parent'])}")
    if filters.get("role"):
        active.append(f"role in {_md_cell(filters['role'])}")
    lines.append(f"- Filters: {', '.join(active) if active else 'none'}")
    for warning in report.get("warnings", []):
        lines.append(f"- WARNING: {_md_cell(warning)}")
    lines.append("")
    lines.append("## Overall scorecard")
    lines.append("")
    lines.extend(_render_overall_table(overall))
    lines.append("")
    lines.append("## Breakdown by model")
    lines.append("")
    lines.extend(_render_model_table(report["by_model"]))
    lines.append("")
    lines.extend(_render_denied_prefixes_section(report.get("top_denied_prefixes") or []))
    lines.append("")
    telemetry = report.get("read_bloat_telemetry")
    if telemetry:
        lines.extend(_render_read_bloat_telemetry_section(telemetry))
        lines.append("")
    coop = report.get("coop_telemetry")
    if coop:
        lines.extend(_render_coop_telemetry_section(coop))
        lines.append("")
    lines.extend(_render_cohort_section(report["by_cohort"]))
    lines.append("")
    lines.append("## Per-run details")
    lines.append("")
    lines.extend(_render_runs_table(report["runs"]))
    lines.append("")
    lines.extend(_render_flagged_section(report["flagged_runs"]))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="retro-audit.py",
        description="Audit WolfePack Pup / Reviewer runs from .meta.json / .events.jsonl files.",
    )
    parser.add_argument("--runs-dir", default=None,
                        help=f"runs directory (default: {DEFAULT_RUNS_DIR})")
    parser.add_argument("--since", default="24h",
                        help="window start: relative (6h, 7d) or ISO timestamp (default: 24h)")
    parser.add_argument("--until", default=None,
                        help="optional window end: relative or ISO timestamp (inclusive)")
    parser.add_argument("--model", default=None,
                        help="case-insensitive substring filter on model / resolved_model")
    parser.add_argument("--parent", default=None,
                        help="substring filter on parent_session_id (with or without harness: prefix)")
    parser.add_argument("--role", default="pup,reviewer",
                        help="comma-separated roles, or 'all' (default: pup,reviewer)")
    parser.add_argument("--read-bloat-log", default=None,
                        help="optional read-bloat guardrail JSONL telemetry log to roll up "
                             "(wp-8zf.6; default: none)")
    parser.add_argument("--coop-telemetry", default=None,
                        help="metadata-only coop-telemetry.jsonl to roll up into the "
                             "rented-node (rented-basalt) cohort summary (wp-1j5.8). "
                             "Default: auto-detect $WOLFEPACK_PILOT_STATE_DIR/"
                             "coop-telemetry.jsonl or ~/.wolfepack/pilot/coop-telemetry.jsonl; "
                             "a no-op when no records are present")
    parser.add_argument("--no-coop-telemetry", action="store_true",
                        help="disable the rented-node cohort rollup entirely (wp-1j5.8)")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="emit the machine-readable JSON report")
    parser.add_argument("--markdown", action="store_true",
                        help="emit the Markdown report (default)")
    args = parser.parse_args(argv)

    try:
        report = audit_runs(
            runs_dir=args.runs_dir,
            since=args.since,
            until=args.until,
            model=args.model,
            parent=args.parent,
            role=args.role,
            read_bloat_log=args.read_bloat_log,
            coop_telemetry=(False if args.no_coop_telemetry else args.coop_telemetry),
        )
    except ValueError as exc:
        print(f"retro-audit: {exc}", file=sys.stderr)
        return 2

    for warning in report.get("warnings", []):
        print(f"retro-audit: {warning}", file=sys.stderr)

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())