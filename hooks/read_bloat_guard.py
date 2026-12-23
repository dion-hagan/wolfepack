#!/usr/bin/env python3
"""Runtime read-bloat guardrail for WolfePack sessions (wp-8zf.6, brg_378850add4).

Pups and Reviewers that raw-read large code files -- more than 400 lines of
``.py`` / ``.html`` / ``.js`` / ``.css`` -- burn context that
``python scripts/source-index.py <path>`` would have saved first (5-20x token
savings in the retro harness telemetry). This stdlib-only helper tracks, per
session:

* which files the session already indexed with ``source-index.py`` (parsed
  from allowed shell commands via :func:`record_source_index_call`), and
* how many raw reads of large code files it performed WITHOUT indexing that
  exact file first (:func:`evaluate_read_bloat`).

At ``NUDGE_THRESHOLD`` (3) un-indexed raw reads -- and on every 3rd one after
that (3, 6, 9, ...) -- :func:`evaluate_read_bloat` returns a compact
non-blocking nudge naming the exact ``source-index.py`` command to run, and
appends one JSONL telemetry row (the ``scripts/retro-audit.py
--read-bloat-log`` rollup consumes those rows).

Contract with the caller (``hooks/pretooluse-gate0.py``):

* Pure telemetry / UX: nothing here may raise into, block, or flip a Gate-0
  decision. Every public function swallows all errors and returns a neutral
  value (``None`` / ``[]`` / ``False``).
* The rule is unconditional: EVERY read of a large un-indexed code file
  counts -- full reads, offset reads and small ranged slices alike (see
  :func:`is_ranged_small_read`). Slicing an un-indexed file repeatedly is the
  same context-bloat pattern a full read has: every slice re-pays the file's
  tokens without the structural savings indexing provides.
* State is one tiny JSON file per session under ``WOLFEPACK_READ_BLOAT_STATE_DIR``
  (default ``<tempdir>/wolfepack-read-bloat/``); telemetry rows append to
  ``WOLFEPACK_READ_BLOAT_LOG`` (default
  ``~/.wolfepack/read-bloat-telemetry.jsonl``).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
import tempfile
from typing import Any

__all__ = [
    "READ_BLOAT_EXTENSIONS",
    "LARGE_FILE_LINE_THRESHOLD",
    "NUDGE_THRESHOLD",
    "SMALL_RANGED_READ_LINE_BUDGET",
    "record_source_index_call",
    "evaluate_read_bloat",
    "is_ranged_small_read",
]

#: Code file extensions the guardrail watches for raw-read bloat.
READ_BLOAT_EXTENSIONS = frozenset({".py", ".html", ".js", ".css"})

#: A file is "large" when it has MORE than this many lines (401+ counts).
LARGE_FILE_LINE_THRESHOLD = 400

#: Emit the non-blocking nudge at raw read #3, then on every 3rd (3, 6, 9...).
NUDGE_THRESHOLD = 3

#: A "small ranged read" is bounded by ``limit`` to at most this many lines.
SMALL_RANGED_READ_LINE_BUDGET = 200

# Read tools that target a single file (glob/grep/list_dir stay out: they do
# not pull file contents into context the way a raw read does).
_READ_TOOLS = frozenset({"read", "read_file"})

# Path keys seen across Claude Code / Antigravity / Gemini-style read tools.
_READ_PATH_KEYS = ("file_path", "path", "Path", "AbsolutePath")

_SOURCE_INDEX_BASENAME = "source-index.py"

# source-index.py flags that consume a following value token.
_SOURCE_INDEX_VALUE_FLAGS = frozenset({"--lang", "--section", "--filter", "--max-lines"})

# wp-4y0.46: the nudge names the canonical portable invocation — the installed
# repo's own indexer, rendered from this hook's checkout. Gate 0 allow-lists
# that exact resolved path for every project fence, so the nudge works from
# Halo / BeatStash worktrees too (a bare relative scripts/source-index.py does
# not exist outside the wolfepack checkout).
_SOURCE_INDEX_RUN = "python %s" % (
    (pathlib.Path(__file__).resolve().parent.parent / "scripts" / _SOURCE_INDEX_BASENAME).as_posix()
)

_DEFAULT_STATE_SUBDIR = "wolfepack-read-bloat"
_STATE_DIR_ENV = "WOLFEPACK_READ_BLOAT_STATE_DIR"
_TELEMETRY_LOG_ENV = "WOLFEPACK_READ_BLOAT_LOG"

#: Bound the per-session indexed-file list so the state JSON stays tiny.
_MAX_INDEXED_FILES = 1000


# ---------------------------------------------------------------------------
# Small shared helpers (all fail-safe: the guardrail never raises to callers)
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return int(value)
    except (OverflowError, ValueError):
        return default


def _sanitize_key(session_key: Any) -> str:
    """Normalized readable session key for state/telemetry metadata."""
    text = str(session_key or "").strip()
    if not text:
        return "default"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", text)
    return safe[:80] or "default"


def _state_filename(session_key: Any) -> str:
    """Collision-free, traversal-proof filename stem for a session's state file."""
    text = str(session_key or "").strip()
    if not text:
        return "default"
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_-")[:60] or "s"
    return f"{safe}-{digest}"


def _resolve_state_dir(state_dir: pathlib.Path | str | None) -> pathlib.Path:
    if state_dir is not None and str(state_dir).strip():
        try:
            return pathlib.Path(str(state_dir)).expanduser()
        except (OSError, ValueError):
            pass
    raw = str(os.environ.get(_STATE_DIR_ENV) or "").strip()
    if raw:
        try:
            return pathlib.Path(raw).expanduser()
        except (OSError, ValueError):
            pass
    return pathlib.Path(tempfile.gettempdir()) / _DEFAULT_STATE_SUBDIR


def _state_path(session_key: Any, state_dir: pathlib.Path | str | None) -> pathlib.Path:
    return _resolve_state_dir(state_dir) / f"{_state_filename(session_key)}.json"


def _resolve_target(raw_path: Any, cwd: str | None) -> str:
    """Canonical comparable form of a target path; ``''`` when unusable.

    Relative paths join ``cwd`` (then the process cwd), the result is fully
    resolved, and ``os.path.normcase`` makes Windows case/separator variants
    of the same file compare equal -- so an indexed ``src/big.py`` matches a
    later raw read of ``C:\\Repo\\SRC\\Big.py``.
    """
    text = str(raw_path or "").strip().strip('"').strip("'").strip()
    if not text:
        return ""
    try:
        p = pathlib.Path(text).expanduser()
        if not p.is_absolute() and cwd is not None and str(cwd).strip():
            p = pathlib.Path(str(cwd).strip()) / p
        if not p.is_absolute():
            p = pathlib.Path.cwd() / p
        p = p.resolve(strict=False)
    except (OSError, ValueError):
        return os.path.normcase(text)
    return os.path.normcase(str(p))


def _count_lines(path: pathlib.Path, stop_after: int) -> int | None:
    """Count lines, stopping once ``stop_after`` is exceeded; None if unreadable.

    Iteration stops at the first ``stop_after + 1`` lines, so even a huge file
    costs a sub-millisecond probe instead of a full parse.
    """
    try:
        count = 0
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for _ in handle:
                count += 1
                if count > stop_after:
                    return count
        return count
    except OSError:
        return None


def _load_state(path: pathlib.Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: pathlib.Path, state: dict[str, Any]) -> None:
    tmp: pathlib.Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except (OSError, ValueError):
        # Best-effort state: a failed write only loses nudge memory.
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _display_path(canon: str, raw_path: str, cwd: str | None) -> str:
    """Readable path for the nudge: relative to ``cwd`` when it is inside."""
    text = str(raw_path or "").strip().strip('"').strip("'")
    if cwd is not None and str(cwd).strip():
        try:
            base = os.path.normcase(str(pathlib.Path(str(cwd).strip()).resolve()))
            rel = os.path.relpath(canon, base)
            if not rel.startswith("..") and not os.path.isabs(rel):
                return rel.replace(os.sep, "/")
        except (OSError, ValueError):
            pass
    return text or canon


def _append_telemetry(telemetry_path: pathlib.Path | str | None, row: dict[str, Any]) -> None:
    try:
        if telemetry_path is not None and str(telemetry_path).strip():
            path = pathlib.Path(str(telemetry_path)).expanduser()
        else:
            raw = str(os.environ.get(_TELEMETRY_LOG_ENV) or "").strip()
            path = pathlib.Path(raw).expanduser() if raw else (
                pathlib.Path.home() / ".wolfepack" / "read-bloat-telemetry.jsonl"
            )
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="") as handle:
            handle.write(line)
    except Exception:
        # Telemetry is best-effort: never propagate, never block a read.
        return


# ---------------------------------------------------------------------------
# source-index.py command parsing
# ---------------------------------------------------------------------------


def _split_command(command: str) -> list[str]:
    """Whitespace-split a shell command, honouring ' and " quotes."""
    tokens: list[str] = []
    current: list[str] = []
    quote = ""
    for ch in str(command or ""):
        if quote:
            if ch == quote:
                quote = ""
            else:
                current.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
            continue
        current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _basename(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _extract_index_targets(command: str) -> list[str]:
    """File targets of every ``source-index.py`` invocation inside ``command``.

    Only the positional ``path`` argument counts: leading interpreter flags
    (``-B``), ``--flag=value`` forms and value-taking flags (``--lang``,
    ``--section``, ``--filter``, ``--max-lines``) are skipped.
    """
    tokens = _split_command(command)
    targets: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        if _basename(tokens[i]) != _SOURCE_INDEX_BASENAME:
            i += 1
            continue
        j = i + 1
        while j < n:
            nxt = tokens[j]
            if nxt.startswith("--"):
                if "=" in nxt:
                    j += 1
                elif nxt.lower() in _SOURCE_INDEX_VALUE_FLAGS:
                    j += 2
                else:
                    j += 1
                continue
            if nxt.startswith("-") and len(nxt) > 1:
                j += 1
                continue
            break
        if j < n and not tokens[j].startswith("-"):
            targets.append(tokens[j])
            i = j + 1
        else:
            i = max(j, i + 1)
    return targets


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def record_source_index_call(
    command: str,
    *,
    session_key: str,
    cwd: str | None = None,
    state_dir: pathlib.Path | str | None = None,
) -> list[str]:
    """Record that ``command`` indexed a file; return the newly indexed paths.

    Parses every ``python scripts/source-index.py <target>`` invocation in the
    shell command and adds each canonical target to the session's
    ``indexed_files`` list. Raw reads of an indexed file never count as bloat
    afterwards. Never raises: any failure returns ``[]``.
    """
    try:
        targets = _extract_index_targets(str(command or ""))
        if not targets:
            return []
        path = _state_path(session_key, state_dir)
        state = _load_state(path)
        indexed = state.get("indexed_files")
        if not isinstance(indexed, list):
            indexed = []
        indexed = [str(item) for item in indexed if isinstance(item, str)]
        added: list[str] = []
        for target in targets:
            canon = _resolve_target(target, cwd)
            if canon and canon not in indexed:
                indexed.append(canon)
                added.append(canon)
        if added:
            state["session_key"] = _sanitize_key(session_key)
            state["updated_at"] = _utc_now_iso()
            state["indexed_files"] = indexed[-_MAX_INDEXED_FILES:]
            _save_state(path, state)
        return added
    except Exception:
        return []


def evaluate_read_bloat(
    tool_name: str,
    tool_input: dict,
    *,
    session_key: str,
    cwd: str | None = None,
    state_dir: pathlib.Path | str | None = None,
    telemetry_path: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    """Track a raw read of a large un-indexed code file; nudge at the threshold.

    Only ``read`` / ``read_file`` calls targeting an existing file with MORE
    than ``LARGE_FILE_LINE_THRESHOLD`` (400) lines in ``READ_BLOAT_EXTENSIONS``
    are tracked, and only when the session has not already indexed that exact
    file with ``source-index.py``. The per-session counter (session total and
    per file) persists on every counted read; when it reaches
    ``NUDGE_THRESHOLD`` (3) -- and every 3rd read after that -- a compact
    non-blocking nudge dict is returned and one JSONL telemetry row is
    appended::

        {"nudge": ..., "raw_large_reads": int, "path": str, "line_count": int}

    ``None`` otherwise (the counter still persists). Ranged reads count too
    (see :func:`is_ranged_small_read`). Never raises: any failure returns
    ``None``.
    """
    try:
        return _evaluate_read_bloat(
            tool_name,
            tool_input,
            session_key=session_key,
            cwd=cwd,
            state_dir=state_dir,
            telemetry_path=telemetry_path,
        )
    except Exception:
        return None


def _evaluate_read_bloat(
    tool_name: str,
    tool_input: Any,
    *,
    session_key: str,
    cwd: str | None,
    state_dir: pathlib.Path | str | None,
    telemetry_path: pathlib.Path | str | None,
) -> dict[str, Any] | None:
    low_tool = str(tool_name or "").strip().lower()
    if low_tool not in _READ_TOOLS:
        return None
    if not isinstance(tool_input, dict):
        return None
    raw_path = ""
    for key in _READ_PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            raw_path = value
            break
    if not raw_path:
        return None
    suffix = os.path.splitext(raw_path.strip())[1].lower()
    if suffix not in READ_BLOAT_EXTENSIONS:
        return None
    canon = _resolve_target(raw_path, cwd)
    if not canon:
        return None
    target = pathlib.Path(canon)
    if not target.is_file():
        return None
    line_count = _count_lines(target, LARGE_FILE_LINE_THRESHOLD)
    if line_count is None or line_count <= LARGE_FILE_LINE_THRESHOLD:
        return None

    path = _state_path(session_key, state_dir)
    state = _load_state(path)
    indexed = state.get("indexed_files")
    if isinstance(indexed, list) and canon in indexed:
        # Already indexed this session: structure before slices, no bloat.
        return None

    count = _to_int(state.get("unindexed_large_reads")) + 1
    per_file = state.get("per_file")
    if not isinstance(per_file, dict):
        per_file = {}
    per_file[canon] = _to_int(per_file.get(canon)) + 1
    state["session_key"] = _sanitize_key(session_key)
    state["updated_at"] = _utc_now_iso()
    state["unindexed_large_reads"] = count
    state["per_file"] = per_file
    _save_state(path, state)

    if count < NUDGE_THRESHOLD or count % NUDGE_THRESHOLD != 0:
        return None

    display = _display_path(canon, raw_path, cwd)
    nudge = (
        "[READ-BLOAT GUARDRAIL] You have performed "
        f"{count} raw reads of >{LARGE_FILE_LINE_THRESHOLD}-line code files "
        "without indexing first. Run: "
        f"{_SOURCE_INDEX_RUN} {display} "
        "before reading further slices (5-20x token savings)."
    )
    _append_telemetry(
        telemetry_path,
        {
            "ts": _utc_now_iso(),
            "session_key": _sanitize_key(session_key),
            "path": display,
            "line_count": line_count,
            "raw_large_reads": count,
            "nudge_emitted": True,
        },
    )
    return {
        "nudge": nudge,
        "raw_large_reads": count,
        "path": display,
        "line_count": line_count,
    }


def is_ranged_small_read(tool_input: Any) -> bool:
    """True when the read request is bounded by ``limit`` to a small slice.

    The guardrail rule is deliberately simple and unconditional: EVERY read
    of a large (``> 400``-line) ``.py`` / ``.html`` / ``.js`` / ``.css`` file
    counts as a raw read until the session has indexed that exact file with
    ``source-index.py`` -- full reads, offset reads and small ranged slices
    alike. This helper exists so callers and tests can state that rule
    explicitly ("even ranged small reads count"); it never excludes a read
    from counting. Never raises: any failure returns ``False``.
    """
    try:
        if not isinstance(tool_input, dict):
            return False
        limit = tool_input.get("limit")
        if isinstance(limit, bool) or not isinstance(limit, (int, float)):
            return False
        return 0 < float(limit) <= SMALL_RANGED_READ_LINE_BUDGET
    except Exception:
        return False