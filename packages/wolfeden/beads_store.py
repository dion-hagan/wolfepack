#!/usr/bin/env python3
"""Beads (`bd`) backend adapter, thread/PR linkage store and Health Cockpit aggregator.

Track 2 of the WolfeDen cockpit: every ``bd`` CLI call is typed, validated and
bounded (argv list, ``shell=False``, explicit cwd, capped timeout); per-project
WolfeDen linkage metadata (thread ids, active Beta, PR/CI binding) lives in an
atomic JSON sidecar store outside the git-committed beads; and
``build_cockpit_snapshot`` folds the DAG, pack, PR/CI, approvals and workload
guard into one normalized payload for ``GET /api/cockpit/health``.

Stdlib only. Never imports ``server`` (the server module is injected as the
optional ``srv`` parameter, matching ``session_ops.py``). Never reads ``.env``
or credential files.
"""
from __future__ import annotations

import copy
import datetime
import heapq
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

DEFAULT_BD_TIMEOUT_SEC = 15.0
MAX_BD_TIMEOUT_SEC = 120.0
# Cold /api/cockpit/health budget: detect (<= min(DETECT_BD_TIMEOUT_SEC, 3.0)) +
# list (<= COCKPIT_BD_TIMEOUT_SEC) must stay under the 12s route bound.
COCKPIT_BD_TIMEOUT_SEC = 8.0
DETECT_BD_TIMEOUT_SEC = 5.0
# 30 min: a `bd` on PATH does not vanish every 5 minutes. A probe that times out
# degrades to the last-known-good result for DETECT_BD_TIMEOUT_BACKOFF_SEC
# instead of flapping the cockpit banner (wp-4y0.65).
DETECT_BD_CACHE_TTL_SEC = 1800.0
DETECT_BD_TIMEOUT_BACKOFF_SEC = 60.0
BEAD_READ_CACHE_TTL_SEC = 15.0
BEAD_READ_CACHE_STALE_SEC = 120.0
BEAD_READ_CACHE_MAX_ENTRIES = 512
_PREFIX_CACHE_TTL_SEC = 30.0

BEADS_INSTALL_HINT = (
    "Install Beads (`bd`) from https://github.com/gastownhall/beads "
    "(e.g. `go install github.com/gastownhall/beads/cmd/bd@latest` or `brew install beads`)."
)

LINKS_SCHEMA_VERSION = 1
LINKS_FILENAME = "beads-links.json"

VALID_BEAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
VALID_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VALID_STATUSES = frozenset(("open", "in_progress", "blocked", "closed", "deferred", "pinned", "hooked"))
VALID_DEP_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
VALID_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
VALID_CI_STATUSES = frozenset(("pass", "fail", "pending", "unknown", ""))
VALID_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

MAX_THREAD_ID_LEN = 240

# Session-status buckets used to normalize thread pills (WolfeDen server vocabulary).
_RUNNING_STATUSES = frozenset(("running", "in_progress", "active"))
_ERROR_STATUSES = frozenset(("error", "failed", "timed_out"))
_DONE_STATUSES = frozenset(("done", "completed", "finished", "stopped", "partial"))
_ROLE_ALPHAS = frozenset(("alpha", "orchestrator"))
_ROLE_BETAS = frozenset(("beta", "manager"))
_ROLE_PUPS = frozenset(("pup", "worker", "reviewer", "scout"))

BdRunner = Callable[[list[str], Any, float], tuple[int, str, str]]


# --- validation helpers ---------------------------------------------------------


def _validate_text(val: Any, field_name: str, *, max_len: int = 4000, allow_empty: bool = False) -> str:
    """Ensure ``val`` is a NUL-free string within ``max_len``; strip and return it."""
    if val is None:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} is required")
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string")
    if "\x00" in val:
        raise ValueError(f"{field_name} must not contain NUL bytes")
    text = val.strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} must not be empty")
    if len(text) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    return text


def _clean_token(val: Any, field_name: str, *, max_len: int = 240) -> str:
    """A single CLI token: no leading '-', no newlines/control chars (flag-injection guard)."""
    text = _validate_text(val, field_name, max_len=max_len)
    if text.startswith("-"):
        raise ValueError(f"{field_name} must not start with '-'")
    if re.search(r"[\r\n\x00-\x1f\x7f]", text):
        raise ValueError(f"{field_name} must not contain newlines or control characters")
    return text


def _validate_type_token(val: Any, field_name: str) -> str:
    """Alphanumeric/hyphen/underscore token that cannot start with '-' (dep/issue types)."""
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string")
    text = val.strip()
    if not VALID_DEP_TYPE_RE.fullmatch(text):
        raise ValueError(f"invalid {field_name}: {val!r}")
    return text


def validate_bead_id(bead_id: Any) -> str:
    """Validate a bead id token; blocks flag injection ('--evil'), '..', paths, control chars."""
    if not isinstance(bead_id, str):
        raise ValueError("bead_id must be a string")
    if "\x00" in bead_id:
        raise ValueError("bead_id must not contain NUL bytes")
    text = bead_id.strip()
    if not text:
        raise ValueError("bead_id must not be empty")
    if not VALID_BEAD_ID_RE.fullmatch(text):
        raise ValueError(f"invalid bead_id: {bead_id!r}")
    if ".." in text:
        raise ValueError(f"bead_id must not contain '..': {bead_id!r}")
    if text.startswith("-"):
        raise ValueError(f"bead_id must not start with '-': {bead_id!r}")
    return text


def validate_project_id(project_id: Any) -> str:
    """Validate a project id (same shape as projects.py / permissions.py). Raises ValueError."""
    if not isinstance(project_id, str):
        raise ValueError("project_id must be a string")
    text = project_id.strip()
    if not text or not VALID_PROJECT_ID_RE.fullmatch(text):
        raise ValueError("invalid project_id; expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if ".." in text:
        raise ValueError(f"project_id must not contain '..': {project_id!r}")
    return text


def validate_pack_id(pack_id: Any) -> str:
    """Validate a pack id (same 1..64 safe-char shape as project ids). Raises ValueError."""
    if not isinstance(pack_id, str):
        raise ValueError("pack_id must be a string")
    text = pack_id.strip()
    if not text or not VALID_PROJECT_ID_RE.fullmatch(text):
        raise ValueError("invalid pack_id; expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if ".." in text:
        raise ValueError(f"pack_id must not contain '..': {pack_id!r}")
    return text


def _cwd_within_roots(resolved: pathlib.Path, allowed_roots: Any) -> bool:
    if isinstance(allowed_roots, (str, bytes, os.PathLike)):
        allowed_roots = [allowed_roots]
    if not isinstance(allowed_roots, (list, tuple, set, frozenset)):
        try:
            allowed_roots = list(allowed_roots)
        except TypeError:
            raise ValueError("allowed_roots must be an iterable of paths") from None
    for raw_root in allowed_roots:
        if raw_root is None or isinstance(raw_root, bool):
            continue
        if isinstance(raw_root, bytes):
            try:
                raw_root = raw_root.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if not isinstance(raw_root, (str, os.PathLike)):
            continue
        try:
            root = pathlib.Path(str(raw_root).strip()).expanduser().resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved == root or root in resolved.parents:
            return True
    return False


def validate_project_cwd(project_cwd: Any, *, allowed_roots: Any = None) -> pathlib.Path:
    """Resolve ``project_cwd`` to an existing directory; fence it under ``allowed_roots`` when given."""
    if project_cwd is None or isinstance(project_cwd, bool):
        raise ValueError("project_cwd is required")
    if not isinstance(project_cwd, (str, bytes, os.PathLike)):
        raise ValueError("project_cwd must be a string or path")
    if isinstance(project_cwd, bytes):
        try:
            project_cwd = project_cwd.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("project_cwd must be valid UTF-8") from None
    text = str(project_cwd).strip()
    if not text:
        raise ValueError("project_cwd must not be empty")
    if "\x00" in text:
        raise ValueError("project_cwd must not contain NUL bytes")
    try:
        resolved = pathlib.Path(text).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"project_cwd is not a usable path: {exc}") from exc
    if not resolved.is_dir():
        raise ValueError(f"project_cwd is not an existing directory: {resolved}")
    if allowed_roots is not None and not _cwd_within_roots(resolved, allowed_roots):
        raise ValueError("project_cwd is outside allowed project roots")
    return resolved


def validate_thread_id(thread_id: Any) -> str:
    """Validate a session/thread id (same rules as pr_monitor.validate_thread_id)."""
    if not isinstance(thread_id, str):
        raise ValueError("thread_id must be a string")
    thread_id = thread_id.strip()
    if not thread_id:
        raise ValueError("thread_id must not be empty")
    if len(thread_id) > MAX_THREAD_ID_LEN:
        raise ValueError(f"thread_id must be at most {MAX_THREAD_ID_LEN} characters")
    if re.search(r"[\s\x00-\x1f\x7f]", thread_id):
        raise ValueError("thread_id must not contain whitespace or control characters")
    return thread_id


def validate_status(status: Any) -> str:
    if not isinstance(status, str):
        raise ValueError("status must be a string")
    text = status.strip().lower()
    if text not in VALID_STATUSES:
        raise ValueError(f"status must be one of {sorted(VALID_STATUSES)}, got {status!r}")
    return text


def validate_priority(priority: Any) -> str:
    """Normalize an int 0-4 or 'P0'..'P4' string (case-insensitive) to '0'..'4'."""
    if isinstance(priority, bool):
        raise ValueError("priority must be an integer 0-4 or a string like 'P2'")
    if isinstance(priority, int):
        if 0 <= priority <= 4:
            return str(priority)
        raise ValueError("priority must be between 0 and 4")
    if isinstance(priority, str):
        text = priority.strip().upper()
        if text.startswith("P"):
            text = text[1:]
        if text in ("0", "1", "2", "3", "4"):
            return text
    raise ValueError("priority must be an integer 0-4 or a string like 'P2'/'P4'")


def validate_labels(labels: Any) -> list[str]:
    """Normalize labels (list/tuple or comma-separated string) to an ordered deduped list."""
    if labels is None:
        return []
    if isinstance(labels, str):
        raw_items: list[Any] = labels.split(",")
    elif isinstance(labels, (list, tuple, set, frozenset)):
        raw_items = list(labels)
    else:
        try:
            raw_items = list(labels)
        except TypeError:
            raise ValueError("labels must be a list of strings or a comma-separated string") from None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError("each label must be a string")
        token = item.strip()
        if not token:
            continue
        if not VALID_LABEL_RE.fullmatch(token):
            raise ValueError(f"invalid label: {item!r}")
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def validate_dep_type(dep_type: Any) -> str:
    return _validate_type_token(dep_type, "dep_type")


def validate_dep_spec(dep: Any) -> str:
    """Normalize '<bead_id>' or '<dep_type>:<bead_id>' to a validated spec string."""
    if not isinstance(dep, str):
        raise ValueError("dep must be a bead id or '<dep_type>:<bead_id>' spec")
    text = dep.strip()
    if not text:
        raise ValueError("dep must not be empty")
    if text.count(":") > 1:
        raise ValueError(f"invalid dep spec: {dep!r}")
    if ":" in text:
        dep_type, bead_id = text.split(":", 1)
        return f"{validate_dep_type(dep_type)}:{validate_bead_id(bead_id)}"
    return validate_bead_id(text)


def validate_timeout(timeout: Any, *, default: float = DEFAULT_BD_TIMEOUT_SEC) -> float:
    """Coerce/validate a subprocess timeout: finite and > 0, clamped to MAX_BD_TIMEOUT_SEC."""
    if timeout is None:
        return float(default)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a finite positive number of seconds")
    try:
        value = float(timeout)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("timeout must be a finite positive number of seconds") from None
    if value != value or value in (float("inf"), float("-inf")) or value <= 0:
        raise ValueError("timeout must be a finite positive number of seconds")
    return min(value, MAX_BD_TIMEOUT_SEC)


# --- bd binary resolution and subprocess execution ------------------------------


def resolve_bd_command(bd_bin: Any = None) -> tuple[list[str] | None, str | None]:
    """Resolve ``bd_bin`` to ``(argv_prefix, display_path)``, or ``(None, None)`` when absent.

    Priority: explicit ``bd_bin`` (str | Path | sequence of str) -> ``WOLFEPACK_BD_BIN``
    env -> ``shutil.which("bd")``. A ``.py`` target runs under ``sys.executable``.
    Raises ValueError only for a malformed explicit spec (never for a missing binary).
    """
    if isinstance(bd_bin, (list, tuple)):
        if not bd_bin:
            bd_bin = None  # empty spec: fall through to env/PATH
        else:
            argv: list[str] = []
            for part in bd_bin:
                if not isinstance(part, str) or not part.strip() or "\x00" in part:
                    raise ValueError("bd_bin sequence entries must be non-empty strings without NUL bytes")
                argv.append(part)
            return (argv, argv[0])
    if bd_bin is None:
        env_val = os.environ.get("WOLFEPACK_BD_BIN", "").strip()
        if env_val:
            return resolve_bd_command(env_val)
        found = shutil.which("bd")
        return ([found], found) if found else (None, None)
    if isinstance(bd_bin, pathlib.PurePath):
        bd_bin = str(bd_bin)
    if not isinstance(bd_bin, str):
        raise ValueError("bd_bin must be a string, Path, or sequence of strings")
    text = bd_bin.strip()
    if not text:
        return (None, None)
    if "\x00" in text:
        raise ValueError("bd_bin must not contain NUL bytes")
    candidate = pathlib.Path(text)
    if "/" in text or "\\" in text or candidate.exists():
        if not candidate.is_file():
            return (None, None)
        if text.lower().endswith(".py"):
            return ([sys.executable, str(candidate)], str(candidate))
        return ([str(candidate)], str(candidate))
    found = shutil.which(text)
    return ([found], found) if found else (None, None)


def _default_runner(argv: list[str], cwd: Any, timeout: float) -> tuple[int, str, str]:
    """Run one ``bd`` argv with bounded timeout; never uses shell=True."""
    run_kw: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "shell": False,
    }
    if os.name == "nt":
        # bd is a console program: never let it flash a window on Windows.
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(list(argv), **run_kw)
    return (int(proc.returncode), proc.stdout or "", proc.stderr or "")


def _detect_unavailable(path: str | None, error: str) -> dict[str, Any]:
    return {"available": False, "path": path, "version": None, "error": error, "install_hint": BEADS_INSTALL_HINT}


def detect_beads_cli(bd_bin: Any = None, *, timeout: float = DETECT_BD_TIMEOUT_SEC, runner: Any = None) -> dict[str, Any]:
    """Probe ``bd --version`` (fallback ``bd version``) with 30-minute caching. Never raises.

    A probe that times out degrades to the last-known-good result (flagged
    ``stale: True``) and re-stamps the cache with a bounded
    ``DETECT_BD_TIMEOUT_BACKOFF_SEC`` retry window, so a momentarily stalled
    ``bd`` does not flap the cockpit banner. Hard errors (binary missing on
    PATH, OS errors, non-zero exits, empty output) still invalidate the cache
    entry and report unavailable honestly.
    """
    runner = runner or _default_runner
    try:
        timeout = validate_timeout(timeout, default=DETECT_BD_TIMEOUT_SEC)
    except ValueError:
        timeout = DETECT_BD_TIMEOUT_SEC
    # Resolve BEFORE any cache hit: a binary deleted/uninstalled since the last
    # probe must report unavailable immediately, never from a stale cache entry.
    try:
        argv, display = resolve_bd_command(bd_bin)
    except ValueError as exc:
        return _detect_unavailable(None, str(exc))
    if not argv:
        return _detect_unavailable(None, "bd executable not found on PATH")
    runner_key: Any = "default" if runner is _default_runner else ("runner", id(runner))
    cli_key = (tuple(argv), runner_key)
    cache_ttl = float(DETECT_BD_CACHE_TTL_SEC)
    stale_good: dict[str, Any] | None = None
    if cache_ttl > 0:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _CLI_DETECT_CACHE.get(cli_key)
            if cached is not None:
                stored_at, payload = cached
                if (now - stored_at) < cache_ttl:
                    hit = copy.deepcopy(payload)
                    hit["path"] = display
                    return hit
                # Expired: keep a last-known-good copy for timeout degradation
                # but leave the entry in place; a successful probe overwrites
                # it and hard errors pop it explicitly below.
                if payload.get("available") is True:
                    stale_good = copy.deepcopy(payload)
    last_error = "bd executable did not report a version"
    for probe in (["--version"], ["version"]):
        try:
            rc, out, err = runner([*argv, *probe], None, timeout)
        except FileNotFoundError:
            if cache_ttl > 0:
                with _CACHE_LOCK:
                    _CLI_DETECT_CACHE.pop(cli_key, None)
            return _detect_unavailable(display, "bd executable not found on PATH")
        except subprocess.TimeoutExpired:
            if stale_good is not None:
                # Keep the last-known-good detection; re-stamp with the bounded
                # retry backoff so the next probe happens only after it elapses.
                backoff = min(float(DETECT_BD_TIMEOUT_BACKOFF_SEC), cache_ttl)
                hit = copy.deepcopy(stale_good)
                hit["path"] = display
                hit["available"] = True
                hit["stale"] = True
                hit["error"] = None
                stored_at = time.monotonic() - cache_ttl + backoff
                with _CACHE_LOCK:
                    _CLI_DETECT_CACHE[cli_key] = (stored_at, copy.deepcopy(hit))
                return hit
            return _detect_unavailable(display, f"bd {' '.join(probe)} timed out after {timeout:g}s")
        except OSError as exc:
            if cache_ttl > 0:
                with _CACHE_LOCK:
                    _CLI_DETECT_CACHE.pop(cli_key, None)
            return _detect_unavailable(display, f"bd executable could not be run: {exc}")
        rc = int(rc)
        if rc == 0:
            text = str(out or "").strip() or str(err or "").strip()
            if text:
                result = {
                    "available": True,
                    "path": display,
                    "version": text.splitlines()[0].strip(),
                    "error": None,
                    "install_hint": BEADS_INSTALL_HINT,
                }
                if cache_ttl > 0:
                    with _CACHE_LOCK:
                        _CLI_DETECT_CACHE[cli_key] = (time.monotonic(), copy.deepcopy(result))
                return result
            last_error = f"bd {' '.join(probe)} exited 0 with empty output"
        else:
            snippet = (str(err or "").strip() or str(out or "").strip())[:200]
            last_error = f"bd {' '.join(probe)} exited {rc}" + (f": {snippet}" if snippet else "")
    # Every probe failed (non-zero exit or empty output): the cached entry is
    # no longer trustworthy, so drop it and report the honest error.
    if cache_ttl > 0:
        with _CACHE_LOCK:
            _CLI_DETECT_CACHE.pop(cli_key, None)
    return _detect_unavailable(display, last_error)


def _normalize_deps(deps: Any) -> list[str]:
    if deps is None:
        return []
    if isinstance(deps, str):
        deps = [deps]
    elif not isinstance(deps, (list, tuple, set, frozenset)):
        try:
            deps = list(deps)
        except TypeError:
            raise ValueError("deps must be a list of bead ids or '<dep_type>:<bead_id>' specs") from None
    out: list[str] = []
    seen: set[str] = set()
    for dep in deps:
        spec = validate_dep_spec(dep)
        if spec not in seen:
            seen.add(spec)
            out.append(spec)
    return out


def _bead_result(data: Any) -> dict[str, Any]:
    """Shape a bd create/update/close payload into ``{"ok": True, "bead": {...}}``."""
    if isinstance(data, dict) and data:
        return {"ok": True, "bead": data}
    if isinstance(data, list):
        dicts = [item for item in data if isinstance(item, dict) and item]
        if dicts:
            return {"ok": True, "bead": dicts[0]}
    return {"ok": False, "code": "invalid_json", "error": "bd returned an unexpected JSON shape", "returncode": 0}


# --- not-found classification, prefix detection & read TTL/single-flight cache --

_NOT_FOUND_EXCLUDE_RE = re.compile(
    r"(?:executable|command|binary|program|module|file)\s+not\s+found",
    re.IGNORECASE,
)
_NOT_FOUND_MATCH_RE = re.compile(
    r"(?:"
    r"no\s+issues?\s+found"
    r"|(?:issue|bead|item|record)\s+\S+\s+not\s+found"
    r"|\b(?:issue|bead|item|record)\s+not\s+found\b"
    r"|no\s+beads\s+database\s+found"
    r"|beads\s+database\s+not\s+found"
    r"|not\s+initialized"
    r"|prefix\s+mismatch"
    r"|(?:wrong|unknown|invalid|mismatched)\s+prefix"
    r"|does\s+not\s+match(?:\s+\w+){0,3}\s+prefix"
    r"|unknown\s+(?:issue|bead)"
    r"|(?:issue|bead)\s+\S+\s+does\s+not\s+exist"
    r")",
    re.IGNORECASE,
)
_CONFIG_PREFIX_RE = re.compile(
    r"^\s*issue[-_]prefix\s*:\s*['\"]?([A-Za-z0-9][A-Za-z0-9._-]{0,31})['\"]?\s*(?:#.*)?$",
    re.IGNORECASE,
)
_GENERIC_DB_NAMES = frozenset(("dolt", "sqlite", "jsonl", "memory", "default"))


_NO_BEADS_DB_RE = re.compile(
    r"(?:"
    r"no\s+beads\s+database\s+found"
    r"|beads\s+database\s+not\s+found"
    r"|no\s+\.beads\s+directory"
    r"|(?:beads|workspace|database|repo(?:sitory)?)\s+(?:is\s+)?not\s+initialized"
    r"|not\s+initialized\s+(?:for|with)\s+beads"
    r")",
    re.IGNORECASE,
)


def is_no_beads_db_error(*texts: Any) -> bool:
    """Return True when ``bd`` output signals a workspace has no initialized Beads DB."""
    combined = "\n".join(str(t) for t in texts if isinstance(t, str) and t.strip())
    if not combined:
        return False
    if _NOT_FOUND_EXCLUDE_RE.search(combined):
        return False
    return bool(_NO_BEADS_DB_RE.search(combined))


def is_bead_not_found_error(*texts: Any) -> bool:
    """Return True when ``bd`` output signals a missing bead, prefix mismatch, or absent DB.

    Excludes CLI-missing messages (``executable/command not found``) and real
    infrastructure failures (lock timeouts, crashes, simulated failures).
    """
    combined = "\n".join(str(t) for t in texts if isinstance(t, str) and t.strip())
    if not combined:
        return False
    if _NOT_FOUND_EXCLUDE_RE.search(combined):
        return False
    return bool(_NOT_FOUND_MATCH_RE.search(combined))


def _bead_not_found_result(bead_id: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": "not_found",
        "error": "bead_not_found",
        "message": f"bead not found: {bead_id}",
        "bead_id": bead_id,
    }


def extract_bead_prefix(bead_id: Any) -> str:
    """Return the lowercase prefix before the first hyphen in ``bead_id`` (or ``""``)."""
    if not isinstance(bead_id, str):
        return ""
    text = bead_id.strip()
    if "-" not in text:
        return ""
    return text.split("-", 1)[0].strip().lower()


def bead_matches_prefix(bead_id: Any, prefix: Any) -> bool:
    """True when ``bead_id`` starts with ``<prefix>-`` (case-insensitive)."""
    if not isinstance(bead_id, str) or not isinstance(prefix, str):
        return False
    bid = bead_id.strip().lower()
    pfx = prefix.strip().lower().rstrip("-")
    if not bid or not pfx:
        return False
    return bid.startswith(pfx + "-")


def has_beads_dir(project_cwd: Any) -> bool:
    """True when ``project_cwd`` contains a ``.beads`` directory or marker."""
    if not project_cwd:
        return False
    try:
        return (pathlib.Path(str(project_cwd).strip()).expanduser() / ".beads").exists()
    except (OSError, ValueError):
        return False


def _norm_cwd_key(project_cwd: Any) -> str:
    try:
        resolved = pathlib.Path(str(project_cwd).strip()).expanduser().resolve(strict=False)
        return os.path.normcase(str(resolved))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(str(project_cwd or "").strip())


class _InFlightCall:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict[str, Any] | None = None
        self.error: BaseException | None = None


_CACHE_LOCK = threading.Lock()
_READ_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_LIST_ID_INDEX: dict[tuple[Any, ...], dict[str, dict[str, Any]]] = {}
_INFLIGHT: dict[tuple[Any, ...], _InFlightCall] = {}
_BG_REFRESH_INFLIGHT: set[tuple[Any, ...]] = set()
_CLI_DETECT_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_CWD_EXEC_LOCKS: dict[str, threading.RLock] = {}
_CWD_GENERATIONS: dict[str, int] = {}
_GLOBAL_CACHE_GEN: int = 0
_PREFIX_CACHE: dict[str, tuple[float, str | None]] = {}


def _cwd_exec_lock(cwd_norm: str) -> threading.RLock:
    with _CACHE_LOCK:
        lock = _CWD_EXEC_LOCKS.get(cwd_norm)
        if lock is None:
            lock = threading.RLock()
            _CWD_EXEC_LOCKS[cwd_norm] = lock
        return lock


def _is_unified_full_list_key(cache_key: tuple[Any, ...]) -> bool:
    return (
        len(cache_key) >= 8
        and cache_key[0] == "list"
        and cache_key[3] is None
        and cache_key[4] is False
        and cache_key[5] is None
        and cache_key[6] is None
        and cache_key[7] is None
    )


def _effective_stale_ttl() -> float:
    return max(float(BEAD_READ_CACHE_TTL_SEC), float(BEAD_READ_CACHE_STALE_SEC))


def _evict_expired_or_oldest_locked(now: float) -> None:
    max_age = _effective_stale_ttl()
    expired = [k for k, (stored_at, _val) in _READ_CACHE.items() if (now - stored_at) >= max_age]
    for k in expired:
        _READ_CACHE.pop(k, None)
        _LIST_ID_INDEX.pop(k, None)
    if len(_READ_CACHE) >= BEAD_READ_CACHE_MAX_ENTRIES:
        oldest_key = min(_READ_CACHE.items(), key=lambda kv: kv[1][0])[0]
        _READ_CACHE.pop(oldest_key, None)
        _LIST_ID_INDEX.pop(oldest_key, None)


def _store_cache_entry_locked(cache_key: tuple[Any, ...], result: dict[str, Any], now_done: float) -> None:
    if len(_READ_CACHE) >= BEAD_READ_CACHE_MAX_ENTRIES:
        _evict_expired_or_oldest_locked(now_done)
    stored = copy.deepcopy(result)
    _READ_CACHE[cache_key] = (now_done, stored)
    if _is_unified_full_list_key(cache_key):
        beads = stored.get("beads") if isinstance(stored, dict) else None
        if isinstance(beads, list):
            _LIST_ID_INDEX[cache_key] = {
                str(b["id"]): b for b in beads if isinstance(b, dict) and b.get("id")
            }
        else:
            _LIST_ID_INDEX.pop(cache_key, None)


def _lookup_cache_swr_locked(
    cache_key: tuple[Any, ...],
    cwd_norm: str,
    now: float,
    fresh_ttl: float,
    stale_ttl: float,
    *,
    require_index: bool = False,
) -> tuple[str, Any, tuple[int, int] | None]:
    """One SWR cache lookup; the caller must hold ``_CACHE_LOCK``.

    Returns ``(state, value, bg_gen)`` where ``state`` is ``"fresh"``, ``"stale"``
    or ``"miss"``. With ``require_index=True`` the value comes from
    ``_LIST_ID_INDEX`` (a missing index is a plain miss, never a background
    refresh). In the stale window a single-flight refresh generation is handed
    back for the caller to spawn; entries past ``stale_ttl`` are evicted from
    both caches and reported as a miss.
    """
    cached = _READ_CACHE.get(cache_key)
    if cached is None:
        return ("miss", None, None)
    stored_at, payload = cached
    age = now - stored_at
    if age >= stale_ttl:
        _READ_CACHE.pop(cache_key, None)
        _LIST_ID_INDEX.pop(cache_key, None)
        return ("miss", None, None)
    value = _LIST_ID_INDEX.get(cache_key) if require_index else payload
    if value is None:
        return ("miss", None, None)
    if age < fresh_ttl:
        return ("fresh", value, None)
    bg_gen: tuple[int, int] | None = None
    if cache_key not in _BG_REFRESH_INFLIGHT and cache_key not in _INFLIGHT:
        _BG_REFRESH_INFLIGHT.add(cache_key)
        bg_gen = (_GLOBAL_CACHE_GEN, _CWD_GENERATIONS.get(cwd_norm, 0))
    return ("stale", value, bg_gen)


def invalidate_beads_cache(project_cwd: Any = None) -> int:
    """Invalidate cached ``list_beads`` / ``get_bead`` entries and bump generations.

    When ``project_cwd`` is provided, only entries for that directory are evicted;
    when ``None``, the entire read cache, prefix cache, and CLI detect cache are cleared.
    Returns the number of read-cache entries evicted.
    """
    global _GLOBAL_CACHE_GEN
    with _CACHE_LOCK:
        if project_cwd is None:
            count = len(_READ_CACHE)
            _READ_CACHE.clear()
            _LIST_ID_INDEX.clear()
            _PREFIX_CACHE.clear()
            _CLI_DETECT_CACHE.clear()
            _GLOBAL_CACHE_GEN += 1
            return count
        cwd_norm = _norm_cwd_key(project_cwd)
        drop_keys = [k for k in _READ_CACHE if len(k) > 1 and k[1] == cwd_norm]
        for k in drop_keys:
            _READ_CACHE.pop(k, None)
            _LIST_ID_INDEX.pop(k, None)
        _PREFIX_CACHE.pop(cwd_norm, None)
        _CWD_GENERATIONS[cwd_norm] = _CWD_GENERATIONS.get(cwd_norm, 0) + 1
        return len(drop_keys)


def clear_beads_read_cache() -> int:
    """Clear all in-process Beads read/prefix/CLI cache entries (for test isolation)."""
    return invalidate_beads_cache(None)


def _prefix_from_cached_lists_locked(cwd_norm: str, now: float) -> str | None:
    max_age = _effective_stale_ttl()
    for key, (stored_at, payload) in _READ_CACHE.items():
        if (now - stored_at) >= max_age or len(key) < 2 or key[0] != "list" or key[1] != cwd_norm:
            continue
        beads = payload.get("beads") if isinstance(payload, dict) else None
        if not isinstance(beads, list):
            continue
        for item in beads:
            if isinstance(item, dict):
                pfx = extract_bead_prefix(item.get("id"))
                if pfx:
                    return pfx
    return None


def detect_project_bead_prefix(project_cwd: Any) -> str | None:
    """Detect a project's Beads ID prefix from ``.beads/`` metadata or cached lists.

    Never spawns ``bd``. Reads ``.beads/config.yaml`` (``issue-prefix``),
    ``.beads/metadata.json`` (``issue_prefix``/``prefix``/``dolt_database``),
    and ``.beads/issues.jsonl`` (first bead's prefix), cached briefly per cwd.
    """
    if not project_cwd:
        return None
    try:
        cwd_path = pathlib.Path(str(project_cwd).strip()).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    cwd_norm = os.path.normcase(str(cwd_path))
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _PREFIX_CACHE.get(cwd_norm)
        if cached is not None:
            exp, pfx = cached
            if exp > now:
                if pfx:
                    return pfx
                inferred = _prefix_from_cached_lists_locked(cwd_norm, now)
                if inferred:
                    _PREFIX_CACHE[cwd_norm] = (now + _PREFIX_CACHE_TTL_SEC, inferred)
                    return inferred
                return None
            _PREFIX_CACHE.pop(cwd_norm, None)

    detected: str | None = None
    beads_dir = cwd_path / ".beads"
    if beads_dir.is_dir():
        cfg_path = beads_dir / "config.yaml"
        if cfg_path.is_file():
            try:
                for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.lstrip()
                    if stripped.startswith("#"):
                        continue
                    m = _CONFIG_PREFIX_RE.match(line)
                    if m:
                        cand = m.group(1).strip().lower()
                        if cand:
                            detected = cand
                            break
            except OSError:
                pass
        if not detected:
            meta_path = beads_dir / "metadata.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(meta, dict):
                        for key in ("issue_prefix", "issue-prefix", "prefix", "dolt_database"):
                            val = meta.get(key)
                            if isinstance(val, str):
                                cand = val.strip().lower().rstrip("-")
                                if cand and (key != "dolt_database" or cand not in _GENERIC_DB_NAMES):
                                    detected = cand
                                    break
                except (OSError, ValueError):
                    pass
        if not detected:
            jsonl_path = beads_dir / "issues.jsonl"
            if jsonl_path.is_file():
                try:
                    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
                        for _ in range(25):
                            line = fh.readline()
                            if not line:
                                break
                            line = line.strip()
                            if not line:
                                continue
                            row = json.loads(line)
                            if isinstance(row, dict):
                                pfx = extract_bead_prefix(row.get("id"))
                                if pfx:
                                    detected = pfx
                                    break
                except (OSError, ValueError):
                    pass

    with _CACHE_LOCK:
        if not detected:
            detected = _prefix_from_cached_lists_locked(cwd_norm, time.monotonic())
        _PREFIX_CACHE[cwd_norm] = (time.monotonic() + _PREFIX_CACHE_TTL_SEC, detected)
    return detected


class BeadsClient:
    """Typed wrapper over the ``bd`` CLI. Every method returns a structured dict."""

    def __init__(
        self,
        *,
        bd_bin: Any = None,
        timeout: float = DEFAULT_BD_TIMEOUT_SEC,
        runner: Any = None,
        allowed_roots: Any = None,
    ) -> None:
        if isinstance(bd_bin, (list, tuple)):
            for part in bd_bin:
                if not isinstance(part, str) or not part.strip() or "\x00" in part:
                    raise ValueError("bd_bin sequence entries must be non-empty strings without NUL bytes")
        self.bd_bin = bd_bin
        self.timeout = validate_timeout(timeout, default=DEFAULT_BD_TIMEOUT_SEC)
        self._runner = runner or _default_runner
        self.allowed_roots = allowed_roots

    def detect(self) -> dict[str, Any]:
        return detect_beads_cli(self.bd_bin, timeout=DETECT_BD_TIMEOUT_SEC, runner=self._runner)

    def _bin_cache_key(self, argv: list[str]) -> tuple[Any, ...]:
        runner_key: Any = "default" if self._runner is _default_runner else ("runner", id(self._runner))
        return (tuple(argv), runner_key)

    def _spawn_bg_refresh(
        self,
        cache_key: tuple[Any, ...],
        cwd_norm: str,
        fetch_fn: Callable[[], dict[str, Any]],
        start_gen: tuple[int, int],
    ) -> None:
        """Run one single-flight background SWR refresh without blocking the caller."""
        def _worker() -> None:
            try:
                with _cwd_exec_lock(cwd_norm):
                    result = fetch_fn()
                if isinstance(result, dict) and result.get("ok"):
                    now_done = time.monotonic()
                    with _CACHE_LOCK:
                        cur_gen = (_GLOBAL_CACHE_GEN, _CWD_GENERATIONS.get(cwd_norm, 0))
                        if cur_gen == start_gen:
                            _store_cache_entry_locked(cache_key, result, now_done)
            except BaseException:
                pass
            finally:
                with _CACHE_LOCK:
                    _BG_REFRESH_INFLIGHT.discard(cache_key)

        t = threading.Thread(target=_worker, name="beads-swr-refresh", daemon=True)
        t.start()

    def _cached_read(
        self,
        cache_key: tuple[Any, ...],
        cwd_norm: str,
        fetch_fn: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Thread-safe SWR cache (fresh=15s, stale=120s) + single-flight coalescing."""
        fresh_ttl = float(BEAD_READ_CACHE_TTL_SEC)
        stale_ttl = max(fresh_ttl, float(BEAD_READ_CACHE_STALE_SEC))
        if fresh_ttl <= 0:
            with _cwd_exec_lock(cwd_norm):
                return fetch_fn()

        while True:
            now = time.monotonic()
            bg_refresh_gen: tuple[int, int] | None = None
            stale_payload: dict[str, Any] | None = None
            with _CACHE_LOCK:
                state, value, bg_refresh_gen = _lookup_cache_swr_locked(
                    cache_key, cwd_norm, now, fresh_ttl, stale_ttl
                )
                if state == "fresh":
                    return copy.deepcopy(value)
                if state == "stale":
                    stale_payload = copy.deepcopy(value)

                if stale_payload is None:
                    inflight = _INFLIGHT.get(cache_key)
                    if inflight is None:
                        inflight = _InFlightCall()
                        _INFLIGHT[cache_key] = inflight
                        start_gen = (_GLOBAL_CACHE_GEN, _CWD_GENERATIONS.get(cwd_norm, 0))
                        is_leader = True
                    else:
                        is_leader = False

            if stale_payload is not None:
                if bg_refresh_gen is not None:
                    self._spawn_bg_refresh(cache_key, cwd_norm, fetch_fn, bg_refresh_gen)
                return stale_payload

            if not is_leader:
                inflight.event.wait()
                if inflight.error is not None:
                    raise inflight.error
                if inflight.result is not None:
                    return copy.deepcopy(inflight.result)
                continue

            try:
                with _cwd_exec_lock(cwd_norm):
                    result = fetch_fn()
                inflight.result = result
                if isinstance(result, dict) and result.get("ok"):
                    now_done = time.monotonic()
                    with _CACHE_LOCK:
                        cur_gen = (_GLOBAL_CACHE_GEN, _CWD_GENERATIONS.get(cwd_norm, 0))
                        if cur_gen == start_gen:
                            _store_cache_entry_locked(cache_key, result, now_done)
                return copy.deepcopy(result)
            except BaseException as exc:
                inflight.error = exc
                raise
            finally:
                with _CACHE_LOCK:
                    if _INFLIGHT.get(cache_key) is inflight:
                        _INFLIGHT.pop(cache_key, None)
                inflight.event.set()

    def _run_json(self, project_cwd: Any, args: list[str], *, timeout: float | None = None) -> dict[str, Any]:
        cwd_path = validate_project_cwd(project_cwd, allowed_roots=self.allowed_roots)
        eff_timeout = validate_timeout(
            timeout if timeout is not None else self.timeout, default=DEFAULT_BD_TIMEOUT_SEC
        )
        argv, _display = resolve_bd_command(self.bd_bin)
        if not argv:
            return {
                "ok": False,
                "code": "bd_not_found",
                "error": "bd executable not found on PATH",
                "install_hint": BEADS_INSTALL_HINT,
            }
        cwd_norm = os.path.normcase(str(cwd_path))
        try:
            with _cwd_exec_lock(cwd_norm):
                rc, out, err = self._runner([*argv, *args], cwd_path, eff_timeout)
        except FileNotFoundError:
            return {
                "ok": False,
                "code": "bd_not_found",
                "error": "bd executable not found on PATH",
                "install_hint": BEADS_INSTALL_HINT,
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "code": "bd_timeout",
                "error": f"bd {' '.join(args[:2])} timed out after {eff_timeout:g}s",
            }
        except OSError as exc:
            return {"ok": False, "code": "bd_error", "error": f"bd executable could not be run: {exc}"}
        rc = int(rc)
        out = str(out or "")
        err = str(err or "")
        if rc != 0:
            message = err.strip() or out.strip() or f"bd exited with code {rc}"
            return {
                "ok": False,
                "code": "bd_error",
                "error": message[:500],
                "returncode": rc,
                "stderr": err[:1000],
                "stdout": out[:500],
            }
        stdout = out.strip()
        if not stdout:
            return {"ok": False, "code": "invalid_json", "error": "bd returned empty output", "returncode": 0, "stdout": ""}
        try:
            parsed = json.loads(stdout)
        except ValueError as exc:
            return {
                "ok": False,
                "code": "invalid_json",
                "error": f"bd output is not valid JSON: {exc}",
                "returncode": 0,
                "stdout": stdout[:500],
            }
        return {"ok": True, "data": parsed}

    def list_beads(
        self,
        project_cwd: Any,
        *,
        status: Any = None,
        ready_only: bool = False,
        assignee: Any = None,
        label: Any = None,
        limit: Any = None,
    ) -> dict[str, Any]:
        if status is not None:
            status = validate_status(status)
        if assignee is not None:
            assignee = _clean_token(assignee, "assignee")
        if label is not None:
            label = _clean_token(label, "label")
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise ValueError("limit must be a positive integer")
            if limit <= 0:
                raise ValueError("limit must be a positive integer")
        ready_only = bool(ready_only)
        cwd_path = validate_project_cwd(project_cwd, allowed_roots=self.allowed_roots)
        argv, _display = resolve_bd_command(self.bd_bin)
        if not argv:
            return {
                "ok": False,
                "code": "bd_not_found",
                "error": "bd executable not found on PATH",
                "install_hint": BEADS_INSTALL_HINT,
            }
        is_unfiltered_full = status is None and not ready_only and assignee is None and label is None
        if ready_only:
            args = ["ready", "--json"]
        elif status is not None:
            args = ["list", "--json", "--status", status]
        else:
            # ``bd list`` hides closed beads from its default output (bd 1.4.0).
            args = ["list", "--json", "--all"]
        if assignee is not None:
            args += ["--assignee", assignee]
        if label is not None:
            args += ["--label", label]
        if limit is not None and not is_unfiltered_full:
            args += ["--limit", str(limit)]

        cwd_norm = os.path.normcase(str(cwd_path))
        # Unify unfiltered list cache keys (limit=None, limit=500, etc.) onto ONE
        # full-list snapshot and apply ``limit`` in memory so callers never double-fetch.
        cache_limit = None if is_unfiltered_full else limit
        cache_key = ("list", cwd_norm, self._bin_cache_key(argv), status, ready_only, assignee, label, cache_limit)

        def _fetch() -> dict[str, Any]:
            result = self._run_json(cwd_path, args)
            if not result.get("ok"):
                if result.get("code") == "bd_error" and is_no_beads_db_error(
                    result.get("error"), result.get("stderr"), result.get("stdout")
                ):
                    return {
                        "ok": True,
                        "beads": [],
                        "count": 0,
                        "ready_only": ready_only,
                        "beads_initialized": False,
                    }
                return result
            data = result.get("data")
            beads: Any = None
            if data is None:
                beads = []
            elif isinstance(data, list):
                beads = data
            elif isinstance(data, dict):
                for key in ("issues", "beads"):
                    if isinstance(data.get(key), list):
                        beads = data[key]
                        break
            if beads is None:
                return {
                    "ok": False,
                    "code": "invalid_json",
                    "error": "bd list returned an unexpected JSON shape",
                    "returncode": 0,
                }
            clean = [dict(item) for item in beads if isinstance(item, dict)]
            return {"ok": True, "beads": clean, "count": len(clean), "ready_only": ready_only}

        out = self._cached_read(cache_key, cwd_norm, _fetch)
        if is_unfiltered_full and limit is not None and out.get("ok"):
            sliced = list(out.get("beads") or [])[:limit]
            out = dict(out, beads=sliced, count=len(sliced))
        return out

    def _make_unified_list_fetcher(self, cwd_path: pathlib.Path) -> Callable[[], dict[str, Any]]:
        def _fetch() -> dict[str, Any]:
            result = self._run_json(cwd_path, ["list", "--json", "--all"])
            if not result.get("ok"):
                if result.get("code") == "bd_error" and is_no_beads_db_error(
                    result.get("error"), result.get("stderr"), result.get("stdout")
                ):
                    return {
                        "ok": True,
                        "beads": [],
                        "count": 0,
                        "ready_only": False,
                        "beads_initialized": False,
                    }
                return result
            data = result.get("data")
            beads: Any = None
            if data is None:
                beads = []
            elif isinstance(data, list):
                beads = data
            elif isinstance(data, dict):
                for key in ("issues", "beads"):
                    if isinstance(data.get(key), list):
                        beads = data[key]
                        break
            if beads is None:
                return {
                    "ok": False,
                    "code": "invalid_json",
                    "error": "bd list returned an unexpected JSON shape",
                    "returncode": 0,
                }
            clean = [dict(item) for item in beads if isinstance(item, dict)]
            return {"ok": True, "beads": clean, "count": len(clean), "ready_only": False}

        return _fetch

    def _build_preview_bead(self, row: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Build a lightweight O(1) preview bead dict from the warm list snapshot."""
        bead = copy.deepcopy(row)
        bid = str(bead.get("id") or "").strip()
        title = str(bead.get("title") or "")
        if "short_uuid" not in bead:
            bead["short_uuid"] = extract_short_uuid(bid)
        if "display_name" not in bead:
            bead["display_name"] = format_bead_display_name(title, bid)
        parent_id = extract_parent_id(bead)
        if parent_id and not bead.get("parent_id"):
            bead["parent_id"] = parent_id
        # Walk at most 8 ancestors in O(1) per hop to resolve epic_id / epic_name.
        if not bead.get("epic_id"):
            if extract_issue_type(bead) == "epic":
                bead["epic_id"] = bid
                bead["epic_name"] = clean_epic_title(title) or title
            elif parent_id:
                cur_id = parent_id
                seen: set[str] = {bid}
                for _ in range(8):
                    if not cur_id or cur_id in seen:
                        break
                    seen.add(cur_id)
                    anc = by_id.get(cur_id)
                    if not isinstance(anc, dict):
                        break
                    if extract_issue_type(anc) == "epic":
                        anc_title = str(anc.get("title") or "")
                        bead["epic_id"] = cur_id
                        bead["epic_name"] = clean_epic_title(anc_title) or anc_title
                        break
                    cur_id = extract_parent_id(anc)
        return bead

    def _get_unified_list_index(
        self, project_cwd: Any
    ) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]] | None]:
        """Return ``(error_or_None, by_id_index_or_None)`` using O(1) SWR warm cache."""
        cwd_path = validate_project_cwd(project_cwd, allowed_roots=self.allowed_roots)
        argv, _display = resolve_bd_command(self.bd_bin)
        if not argv:
            return (
                {
                    "ok": False,
                    "code": "bd_not_found",
                    "error": "bd executable not found on PATH",
                    "install_hint": BEADS_INSTALL_HINT,
                },
                None,
            )
        cwd_norm = os.path.normcase(str(cwd_path))
        cache_key = ("list", cwd_norm, self._bin_cache_key(argv), None, False, None, None, None)
        fresh_ttl = float(BEAD_READ_CACHE_TTL_SEC)
        stale_ttl = max(fresh_ttl, float(BEAD_READ_CACHE_STALE_SEC))
        if fresh_ttl > 0:
            now = time.monotonic()
            bg_gen: tuple[int, int] | None = None
            hit_index: dict[str, dict[str, Any]] | None = None
            with _CACHE_LOCK:
                state, value, bg_gen = _lookup_cache_swr_locked(
                    cache_key, cwd_norm, now, fresh_ttl, stale_ttl, require_index=True
                )
                if state in ("fresh", "stale"):
                    hit_index = value
            if hit_index is not None:
                if bg_gen is not None:
                    self._spawn_bg_refresh(cache_key, cwd_norm, self._make_unified_list_fetcher(cwd_path), bg_gen)
                return (None, hit_index)

        list_res = self.list_beads(cwd_path)
        if not list_res.get("ok"):
            return (list_res, None)
        with _CACHE_LOCK:
            indexed = _LIST_ID_INDEX.get(cache_key)
        if indexed is None:
            indexed = {
                str(b["id"]): b
                for b in (list_res.get("beads") or [])
                if isinstance(b, dict) and b.get("id")
            }
        return (None, indexed)

    def get_beads_preview_batch(self, project_cwd: Any, bead_ids: Any) -> dict[str, Any]:
        """Fetch lightweight preview dicts for multiple bead IDs in O(1) from warm list cache."""
        if not isinstance(bead_ids, (list, tuple, set)):
            raise ValueError("bead_ids must be a list of bead IDs")
        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in bead_ids:
            bid = validate_bead_id(raw_id)
            if bid not in seen:
                seen.add(bid)
                clean_ids.append(bid)
        err, by_id = self._get_unified_list_index(project_cwd)
        if err is not None:
            return err
        by_id = by_id or {}
        found: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for bid in clean_ids:
            row = by_id.get(bid)
            if isinstance(row, dict):
                found[bid] = self._build_preview_bead(row, by_id)
            else:
                missing.append(bid)
        return {"ok": True, "beads": found, "missing": missing, "count": len(found)}

    def get_bead_preview(self, project_cwd: Any, bead_id: Any) -> dict[str, Any]:
        """Fetch one lightweight preview bead dict in O(1) from warm list cache (zero bd show)."""
        bid = validate_bead_id(bead_id)
        batch = self.get_beads_preview_batch(project_cwd, [bid])
        if not batch.get("ok"):
            return batch
        bead = (batch.get("beads") or {}).get(bid)
        if isinstance(bead, dict):
            return {"ok": True, "bead": bead}
        return _bead_not_found_result(bid)

    def get_bead(self, project_cwd: Any, bead_id: Any) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        cwd_path = validate_project_cwd(project_cwd, allowed_roots=self.allowed_roots)
        argv, _display = resolve_bd_command(self.bd_bin)
        if not argv:
            return {
                "ok": False,
                "code": "bd_not_found",
                "error": "bd executable not found on PATH",
                "install_hint": BEADS_INSTALL_HINT,
            }
        cwd_norm = os.path.normcase(str(cwd_path))
        cache_key = ("get", cwd_norm, self._bin_cache_key(argv), bead_id)

        def _fetch() -> dict[str, Any]:
            result = self._run_json(cwd_path, ["show", bead_id, "--json"])
            if not result.get("ok"):
                if result.get("code") == "bd_error" and is_bead_not_found_error(
                    result.get("error"), result.get("stderr"), result.get("stdout")
                ):
                    return _bead_not_found_result(bead_id)
                return result
            data = result.get("data")
            if isinstance(data, dict) and data:
                return {"ok": True, "bead": data}
            if isinstance(data, list):
                dicts = [item for item in data if isinstance(item, dict) and item]
                if dicts:
                    return {"ok": True, "bead": dicts[0]}
            return _bead_not_found_result(bead_id)

        return self._cached_read(cache_key, cwd_norm, _fetch)

    def create_bead(
        self,
        project_cwd: Any,
        title: Any,
        *,
        description: Any = None,
        priority: Any = None,
        labels: Any = None,
        deps: Any = None,
        issue_type: Any = None,
        assignee: Any = None,
        parent: Any = None,
    ) -> dict[str, Any]:
        title = _validate_text(title, "title", max_len=500)
        args = ["create", "--title", title]
        if description is not None:
            args += ["--description", _validate_text(description, "description", max_len=8000)]
        if priority is not None:
            args += ["--priority", validate_priority(priority)]
        label_list = validate_labels(labels)
        if label_list:
            args += ["--labels", ",".join(label_list)]
        dep_list = _normalize_deps(deps)
        if dep_list:
            args += ["--deps", ",".join(dep_list)]
        if issue_type is not None:
            args += ["--type", _validate_type_token(issue_type, "issue_type")]
        if assignee is not None:
            args += ["--assignee", _clean_token(assignee, "assignee")]
        if parent is not None and str(parent).strip() != "":
            parent_id = validate_bead_id(parent)
            args += ["--parent", parent_id]
        args.append("--json")
        result = self._run_json(project_cwd, args)
        if not result.get("ok"):
            return result
        invalidate_beads_cache(project_cwd)
        return _bead_result(result.get("data"))

    def update_bead(
        self,
        project_cwd: Any,
        bead_id: Any,
        *,
        status: Any = None,
        assignee: Any = None,
        notes: Any = None,
        priority: Any = None,
        title: Any = None,
        description: Any = None,
        add_labels: Any = None,
        remove_labels: Any = None,
        issue_type: Any = None,
        parent: Any = None,
    ) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        args = ["update", bead_id]
        updates = 0
        if status is not None:
            args += ["--status", validate_status(status)]
            updates += 1
        if assignee is not None:
            args += ["--assignee", _clean_token(assignee, "assignee")]
            updates += 1
        if notes is not None:
            args += ["--notes", _validate_text(notes, "notes", max_len=4000)]
            updates += 1
        if priority is not None:
            args += ["--priority", validate_priority(priority)]
            updates += 1
        if title is not None:
            args += ["--title", _validate_text(title, "title", max_len=500)]
            updates += 1
        if description is not None:
            args += ["--description", _validate_text(description, "description", max_len=8000)]
            updates += 1
        if issue_type is not None:
            args += ["--type", _validate_type_token(issue_type, "issue_type")]
            updates += 1
        if add_labels is not None:
            for label in validate_labels(add_labels):
                args += ["--add-label", label]
                updates += 1
        if remove_labels is not None:
            for label in validate_labels(remove_labels):
                args += ["--remove-label", label]
                updates += 1
        # ``bd update`` has no ``--parent`` flag: parent linkage on an existing bead
        # goes through ``bd dep add <bead_id> <parent_id> --type parent-child``.
        parent_id = None
        if parent is not None and str(parent).strip() != "":
            parent_id = validate_bead_id(parent)
            if parent_id == bead_id:
                raise ValueError("a bead cannot be its own parent")
        if updates == 0 and parent_id is None:
            raise ValueError("at least one update field is required")
        result = None
        if updates > 0:
            args.append("--json")
            result = self._run_json(project_cwd, args)
            if not result.get("ok"):
                return result
            invalidate_beads_cache(project_cwd)
        if parent_id is not None:
            dep_res = self.add_dep(project_cwd, bead_id, parent_id, dep_type="parent-child")
            if not dep_res.get("ok"):
                return dep_res
        if updates > 0:
            out = _bead_result(result.get("data"))
            bead = out.get("bead")
            if parent_id is not None and isinstance(bead, dict) and not bead.get("parent"):
                bead["parent"] = parent_id
            return out
        fetched = self.get_bead(project_cwd, bead_id)
        if fetched.get("ok"):
            return fetched
        return {"ok": True, "bead": {"id": bead_id, "parent": parent_id}, "parent_linked": True}

    def close_bead(self, project_cwd: Any, bead_id: Any, *, reason: Any = None, force: bool = True) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        args = ["close", bead_id]
        if reason is not None:
            args += ["--reason", _validate_text(reason, "reason", max_len=1000)]
        # ``bd close`` refuses assigned beads without ``--force`` (bd 1.4.0).
        if bool(force):
            args.append("--force")
        args.append("--json")
        result = self._run_json(project_cwd, args)
        if not result.get("ok"):
            return result
        invalidate_beads_cache(project_cwd)
        return _bead_result(result.get("data"))

    def add_dep(self, project_cwd: Any, bead_id: Any, depends_on_id: Any, *, dep_type: Any = None) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        depends_on_id = validate_bead_id(depends_on_id)
        if bead_id == depends_on_id:
            raise ValueError("a bead cannot depend on itself")
        args = ["dep", "add", bead_id, depends_on_id]
        resolved_type = None
        if dep_type is not None:
            resolved_type = _validate_type_token(dep_type, "dep_type")
            args += ["--type", resolved_type]
        args.append("--json")
        result = self._run_json(project_cwd, args)
        if not result.get("ok"):
            return result
        invalidate_beads_cache(project_cwd)
        return {
            "ok": True,
            "bead_id": bead_id,
            "depends_on_id": depends_on_id,
            "dep_type": resolved_type or "blocks",
            "result": result.get("data"),
        }

    def remove_dep(self, project_cwd: Any, bead_id: Any, depends_on_id: Any) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        depends_on_id = validate_bead_id(depends_on_id)
        result = self._run_json(project_cwd, ["dep", "remove", bead_id, depends_on_id, "--json"])
        if not result.get("ok"):
            return result
        invalidate_beads_cache(project_cwd)
        return {"ok": True, "bead_id": bead_id, "depends_on_id": depends_on_id, "result": result.get("data")}


# --- module-level convenience wrappers ------------------------------------------


def list_beads(
    project_cwd: Any,
    *,
    status: Any = None,
    ready_only: bool = False,
    assignee: Any = None,
    label: Any = None,
    limit: Any = None,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.list_beads(project_cwd, status=status, ready_only=ready_only, assignee=assignee, label=label, limit=limit)


def get_bead(
    project_cwd: Any,
    bead_id: Any,
    *,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.get_bead(project_cwd, bead_id)


def create_bead(
    project_cwd: Any,
    title: Any,
    *,
    description: Any = None,
    priority: Any = None,
    labels: Any = None,
    deps: Any = None,
    issue_type: Any = None,
    assignee: Any = None,
    parent: Any = None,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.create_bead(
        project_cwd,
        title,
        description=description,
        priority=priority,
        labels=labels,
        deps=deps,
        issue_type=issue_type,
        assignee=assignee,
        parent=parent,
    )


def update_bead(
    project_cwd: Any,
    bead_id: Any,
    *,
    status: Any = None,
    assignee: Any = None,
    notes: Any = None,
    priority: Any = None,
    title: Any = None,
    description: Any = None,
    add_labels: Any = None,
    remove_labels: Any = None,
    issue_type: Any = None,
    parent: Any = None,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.update_bead(
        project_cwd,
        bead_id,
        status=status,
        assignee=assignee,
        notes=notes,
        priority=priority,
        title=title,
        description=description,
        add_labels=add_labels,
        remove_labels=remove_labels,
        issue_type=issue_type,
        parent=parent,
    )


def close_bead(
    project_cwd: Any,
    bead_id: Any,
    *,
    reason: Any = None,
    force: bool = True,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.close_bead(project_cwd, bead_id, reason=reason, force=force)


def add_dep(
    project_cwd: Any,
    bead_id: Any,
    depends_on_id: Any,
    *,
    dep_type: Any = None,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.add_dep(project_cwd, bead_id, depends_on_id, dep_type=dep_type)


def remove_dep(
    project_cwd: Any,
    bead_id: Any,
    depends_on_id: Any,
    *,
    bd_bin: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
    runner: Any = None,
    allowed_roots: Any = None,
) -> dict[str, Any]:
    client = BeadsClient(bd_bin=bd_bin, timeout=timeout, runner=runner, allowed_roots=allowed_roots)
    return client.remove_dep(project_cwd, bead_id, depends_on_id)


# --- per-project thread/PR linkage store ----------------------------------------


def project_links_path(project_id: Any, *, state_dir: Any = None) -> pathlib.Path:
    """Resolve ``<state_dir>/<project_id>/beads-links.json``; raise ValueError on a bad id.

    ``state_dir`` defaults to the explicit arg -> ``WOLFEPACK_PROJECTS_DIR`` env ->
    ``projects._resolve_projects_dir()`` -> ``~/.wolfepack/projects`` (so the storage
    automatically lands inside the throwaway sandbox under ``tests._isolation``).
    """
    pid = validate_project_id(project_id)
    if state_dir is not None:
        base = pathlib.Path(state_dir)
    else:
        env_dir = os.environ.get("WOLFEPACK_PROJECTS_DIR", "").strip()
        if env_dir:
            base = pathlib.Path(env_dir).expanduser()
        else:
            base = None
            try:
                import projects as _projects  # lazy: avoids a circular import at module load

                base = pathlib.Path(_projects._resolve_projects_dir())
            except Exception:
                base = pathlib.Path.home() / ".wolfepack" / "projects"
    return pathlib.Path(base) / pid / LINKS_FILENAME


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _atomic_write_json(path: pathlib.Path, data: Any) -> None:
    """Write JSON via temp file in the target dir + os.replace (UTF-8, LF, no BOM)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _empty_link_record(bead_id: str) -> dict[str, Any]:
    return {
        "bead_id": bead_id,
        "thread_ids": [],
        "active_beta_id": None,
        "pack_id": None,
        "claimed_by_assignee": None,
        "claimed_by_thread_id": None,
        "claimed_at": None,
        "branch": None,
        "pr_repo": None,
        "pr_number": None,
        "pr_url": None,
        "ci_status": "",
        "estimated_minutes": None,
        "updated_at": _utc_now_iso(),
    }


def _clean_branch(val: Any) -> str:
    if not isinstance(val, str):
        raise ValueError("branch must be a string")
    text = val.strip()
    if not text:
        raise ValueError("branch must not be empty")
    if "\x00" in text or re.search(r"[\s\x00-\x1f\x7f]", text):
        raise ValueError("branch must not contain whitespace or control characters")
    return text


def _validate_repo_slug(val: Any) -> str:
    if not isinstance(val, str):
        raise ValueError("pr_repo must be a string")
    text = val.strip()
    if not text:
        raise ValueError("pr_repo must not be empty")
    if not VALID_REPO_RE.fullmatch(text):
        raise ValueError(f"pr_repo must look like owner/repo, got {val!r}")
    owner, name = text.split("/", 1)
    if ".." in owner or ".." in name:
        raise ValueError(f"pr_repo segments must not contain '..': {val!r}")
    return text


def _validate_pr_url(val: Any) -> str:
    if not isinstance(val, str):
        raise ValueError("pr_url must be a string")
    text = val.strip()
    if not text:
        raise ValueError("pr_url must not be empty")
    if "\x00" in text or re.search(r"[\s\x00-\x1f\x7f]", text):
        raise ValueError("pr_url must not contain whitespace or control characters")
    if not re.match(r"^https?://", text, re.IGNORECASE):
        raise ValueError("pr_url must be an http(s) URL")
    if len(text) > 2000:
        raise ValueError("pr_url must be at most 2000 characters")
    return text


def _validate_pr_number(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError("pr_number must be a positive integer")
    if val <= 0:
        raise ValueError("pr_number must be a positive integer")
    return val


def validate_estimated_minutes(val: Any) -> float | None:
    """Coerce a manual ETA override to minutes in ``[1, 10080]`` (one week).

    ``None`` and blank strings clear the override (``None``). Rejects bools,
    non-numeric values, NaN/Inf and out-of-range numbers with ``ValueError``.
    """
    if val is None:
        return None
    if isinstance(val, str) and not val.strip():
        return None
    if isinstance(val, bool):
        raise ValueError("estimated_minutes must be a number")
    try:
        num = float(val)
    except (TypeError, ValueError):
        raise ValueError("estimated_minutes must be a number") from None
    if not math.isfinite(num):
        raise ValueError("estimated_minutes must be finite")
    if num < 1.0 or num > 10080.0:
        raise ValueError("estimated_minutes must be between 1 and 10080")
    return round(num, 1)


def _normalize_link_record(bead_id: str, raw: Any) -> dict[str, Any] | None:
    """Coerce a stored record onto the full schema; None when the record is unusable."""
    if not isinstance(raw, dict):
        return None
    rec = _empty_link_record(bead_id)
    thread_ids: list[str] = []
    seen: set[str] = set()
    raw_threads = raw.get("thread_ids")
    if isinstance(raw_threads, (list, tuple)):
        for item in raw_threads:
            if not isinstance(item, str):
                continue
            try:
                tid = validate_thread_id(item)
            except ValueError:
                continue
            if tid not in seen:
                seen.add(tid)
                thread_ids.append(tid)
    rec["thread_ids"] = thread_ids
    active_beta = raw.get("active_beta_id")
    if isinstance(active_beta, str) and active_beta.strip():
        try:
            rec["active_beta_id"] = validate_thread_id(active_beta)
        except ValueError:
            rec["active_beta_id"] = None
    pack_id = raw.get("pack_id")
    if isinstance(pack_id, str) and pack_id.strip():
        try:
            rec["pack_id"] = validate_pack_id(pack_id)
        except ValueError:
            rec["pack_id"] = None
    claimed_assignee = raw.get("claimed_by_assignee")
    if isinstance(claimed_assignee, str) and claimed_assignee.strip():
        try:
            rec["claimed_by_assignee"] = _clean_token(claimed_assignee, "claimed_by_assignee", max_len=120)
        except ValueError:
            rec["claimed_by_assignee"] = None
    claimed_thread = raw.get("claimed_by_thread_id")
    if isinstance(claimed_thread, str) and claimed_thread.strip():
        try:
            rec["claimed_by_thread_id"] = validate_thread_id(claimed_thread)
        except ValueError:
            rec["claimed_by_thread_id"] = None
    claimed_at = raw.get("claimed_at")
    if isinstance(claimed_at, str) and claimed_at.strip():
        rec["claimed_at"] = claimed_at.strip()[:48]
    branch = raw.get("branch")
    if isinstance(branch, str) and branch.strip():
        try:
            rec["branch"] = _clean_branch(branch)
        except ValueError:
            rec["branch"] = None
    pr_repo = raw.get("pr_repo")
    if isinstance(pr_repo, str) and pr_repo.strip():
        try:
            rec["pr_repo"] = _validate_repo_slug(pr_repo)
        except ValueError:
            rec["pr_repo"] = None
    pr_number = raw.get("pr_number")
    if pr_number is not None:
        try:
            rec["pr_number"] = _validate_pr_number(pr_number)
        except ValueError:
            rec["pr_number"] = None
    pr_url = raw.get("pr_url")
    if isinstance(pr_url, str) and pr_url.strip():
        try:
            rec["pr_url"] = _validate_pr_url(pr_url)
        except ValueError:
            rec["pr_url"] = None
    ci_status = raw.get("ci_status")
    if isinstance(ci_status, str):
        text = ci_status.strip().lower()
        rec["ci_status"] = text if text in VALID_CI_STATUSES else ""
    try:
        rec["estimated_minutes"] = validate_estimated_minutes(raw.get("estimated_minutes"))
    except ValueError:
        rec["estimated_minutes"] = None
    updated_at = raw.get("updated_at")
    if isinstance(updated_at, str) and updated_at.strip():
        rec["updated_at"] = updated_at.strip()[:48]
    return rec


_LINK_LOCKS_GUARD = threading.Lock()
_LINK_LOCKS: dict[str, threading.RLock] = {}


def _link_lock_for(path: pathlib.Path) -> threading.RLock:
    """Return a shared RLock keyed by resolved store path so per-request stores serialize."""
    try:
        key = str(path.resolve())
    except (OSError, RuntimeError, ValueError):
        key = str(path)
    with _LINK_LOCKS_GUARD:
        lock = _LINK_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LINK_LOCKS[key] = lock
        return lock


class BeadClaimConflictError(Exception):
    """A bead is already claimed by another pack/assignee/thread (HTTP 409 semantics)."""

    def __init__(self, bead_id: str, message: str, *, claimed_by: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.bead_id = bead_id
        self.code = "already_claimed"
        self.status_code = 409
        self.claimed_by = dict(claimed_by or {})


class TaskLinkStore:
    """Atomic per-project bead -> WolfeDen thread/PR/CI linkage store.

    Persisted outside the ``bd`` database so thread ids and PR bindings stay
    cleanly separated from the git-committed beads while surviving restarts.
    """

    def __init__(self, project_id: Any, *, state_dir: Any = None, store_path: Any = None) -> None:
        self.project_id = validate_project_id(project_id)
        if store_path is not None:
            self.store_path = pathlib.Path(store_path)
        else:
            self.store_path = project_links_path(project_id, state_dir=state_dir)
        self._lock = _link_lock_for(self.store_path)

    # -- persistence -------------------------------------------------------------

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw_text = self.store_path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return {}
        try:
            data = json.loads(raw_text)
        except ValueError:
            return {}
        if isinstance(data, dict) and isinstance(data.get("links"), dict):
            data = data["links"]
        if not isinstance(data, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for raw_key, raw_rec in data.items():
            if not isinstance(raw_key, str):
                continue
            try:
                bead_id = validate_bead_id(raw_key)
            except ValueError:
                continue
            rec = _normalize_link_record(bead_id, raw_rec)
            if rec is not None:
                out[bead_id] = rec
        return out

    def _save(self, links: dict[str, dict[str, Any]]) -> None:
        payload = {"version": LINKS_SCHEMA_VERSION, "project_id": self.project_id, "links": links}
        _atomic_write_json(self.store_path, payload)

    # -- operations ---------------------------------------------------------------

    def link_thread(
        self,
        bead_id: Any,
        thread_id: Any,
        *,
        role: Any = None,
        set_active_beta: Any = None,
        pack_id: Any = None,
    ) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        thread_id = validate_thread_id(thread_id)
        with self._lock:
            links = self._load()
            rec = links.get(bead_id) or _empty_link_record(bead_id)
            if thread_id not in rec["thread_ids"]:
                rec["thread_ids"].append(thread_id)
            if set_active_beta is not None:
                want_beta = bool(set_active_beta)
            else:
                want_beta = str(role or "").strip().lower() == "beta"
            if want_beta:
                rec["active_beta_id"] = thread_id
            if pack_id is not None:
                rec["pack_id"] = validate_pack_id(pack_id) if str(pack_id).strip() else None
            rec["updated_at"] = _utc_now_iso()
            links[bead_id] = rec
            self._save(links)
            return copy.deepcopy(rec)

    def set_pack(self, bead_id: Any, pack_id: Any) -> dict[str, Any]:
        """Atomically set (or clear, when empty/None) the pack id on a bead's link record."""
        bead_id = validate_bead_id(bead_id)
        with self._lock:
            links = self._load()
            rec = links.get(bead_id) or _empty_link_record(bead_id)
            if pack_id is None or not str(pack_id).strip():
                rec["pack_id"] = None
            else:
                rec["pack_id"] = validate_pack_id(pack_id)
            rec["updated_at"] = _utc_now_iso()
            links[bead_id] = rec
            self._save(links)
            return copy.deepcopy(rec)

    def set_estimated_minutes(self, bead_id: Any, estimated_minutes: Any) -> dict[str, Any]:
        """Atomically set (or clear, when None/blank) the manual ETA override on a bead."""
        bead_id = validate_bead_id(bead_id)
        parsed = validate_estimated_minutes(estimated_minutes)
        with self._lock:
            links = self._load()
            rec = links.get(bead_id) or _empty_link_record(bead_id)
            rec["estimated_minutes"] = parsed
            rec["updated_at"] = _utc_now_iso()
            links[bead_id] = rec
            self._save(links)
            return copy.deepcopy(rec)

    def claim_bead(
        self,
        bead_id: Any,
        *,
        pack_id: Any = None,
        assignee: Any = None,
        thread_id: Any = None,
        role: Any = None,
        set_active_beta: Any = None,
        force: bool = False,
        current_bead_status: Any = None,
        current_bead_assignee: Any = None,
    ) -> dict[str, Any]:
        """Atomically claim a bead for a pack/assignee/thread.

        Read-check-write under the store lock: raises ``BeadClaimConflictError``
        (code ``already_claimed``, HTTP 409 semantics) when another owner already
        holds an active claim, unless ``force`` is set or the bead is closed. A
        claim by the same owner is an idempotent refresh.
        """
        bead_id = validate_bead_id(bead_id)
        if pack_id is not None:
            pack_id = validate_pack_id(pack_id) if str(pack_id).strip() else None
        if assignee is not None:
            assignee = _clean_token(assignee, "assignee", max_len=120)
        if thread_id is not None:
            thread_id = validate_thread_id(thread_id)
        if pack_id is None and assignee is None and thread_id is None:
            raise ValueError("at least one of pack_id, assignee, thread_id is required")
        with self._lock:
            links = self._load()
            rec = links.get(bead_id)
            if not force:
                status_norm = str(current_bead_status or "").strip().lower()
                if status_norm != "closed":
                    ex_pack = rec.get("pack_id") if rec else None
                    ex_assignee = (
                        (rec.get("claimed_by_assignee") if rec else None)
                        or (str(current_bead_assignee or "").strip() or None)
                    )
                    ex_thread = (rec.get("claimed_by_thread_id") or rec.get("active_beta_id")) if rec else None
                    ex_claimed_at = rec.get("claimed_at") if rec else None
                    has_active = bool(
                        (
                            rec is not None
                            and (
                                ex_claimed_at
                                or ex_pack
                                or rec.get("claimed_by_assignee")
                                or rec.get("claimed_by_thread_id")
                                or rec.get("active_beta_id")
                            )
                        )
                        or (status_norm == "in_progress" and ex_assignee)
                    )
                    if has_active:
                        conflict = False
                        if ex_pack and pack_id and ex_pack != pack_id:
                            conflict = True
                        if ex_pack and not pack_id:
                            conflict = True
                        if ex_assignee and assignee and ex_assignee.lower() != assignee.lower():
                            conflict = True
                        if ex_assignee and not assignee and (not ex_thread or ex_thread != thread_id):
                            conflict = True
                        if (
                            ex_thread
                            and thread_id
                            and ex_thread != thread_id
                            and (not ex_assignee or not assignee or ex_assignee.lower() != assignee.lower())
                        ):
                            conflict = True
                        if ex_pack and (ex_assignee or ex_thread):
                            if assignee and (not ex_assignee or ex_assignee.lower() != assignee.lower()):
                                conflict = True
                            if thread_id and (not ex_thread or ex_thread != thread_id):
                                conflict = True
                        if conflict:
                            raise BeadClaimConflictError(
                                bead_id,
                                f"Bead {bead_id} is already claimed",
                                claimed_by={
                                    "pack_id": ex_pack,
                                    "assignee": ex_assignee,
                                    "thread_id": ex_thread,
                                    "claimed_at": ex_claimed_at,
                                },
                            )
            rec = rec or _empty_link_record(bead_id)
            if pack_id is not None:
                rec["pack_id"] = pack_id
            if assignee is not None:
                rec["claimed_by_assignee"] = assignee
            if thread_id is not None:
                rec["claimed_by_thread_id"] = thread_id
                if thread_id not in rec["thread_ids"]:
                    rec["thread_ids"].append(thread_id)
                if set_active_beta is not None:
                    want_beta = bool(set_active_beta)
                else:
                    want_beta = str(role or "").strip().lower() == "beta"
                if want_beta:
                    rec["active_beta_id"] = thread_id
            rec["claimed_at"] = _utc_now_iso()
            rec["updated_at"] = _utc_now_iso()
            links[bead_id] = rec
            self._save(links)
            return copy.deepcopy(rec)

    def restore_link(self, bead_id: Any, previous_record: dict[str, Any] | None) -> None:
        """Roll a link record back for transactional recovery after a failed ``bd update``.

        ``previous_record`` is a snapshot taken before ``claim_bead``; passing
        ``None`` deletes the record entirely.
        """
        bead_id = validate_bead_id(bead_id)
        with self._lock:
            links = self._load()
            if previous_record is None:
                links.pop(bead_id, None)
            else:
                rec = _normalize_link_record(bead_id, previous_record)
                if rec is None:
                    rec = _empty_link_record(bead_id)
                links[bead_id] = rec
            self._save(links)

    def unlink_thread(self, bead_id: Any, thread_id: Any) -> dict[str, Any] | None:
        bead_id = validate_bead_id(bead_id)
        thread_id = validate_thread_id(thread_id)
        with self._lock:
            links = self._load()
            rec = links.get(bead_id)
            if rec is None:
                return None
            rec["thread_ids"] = [tid for tid in rec["thread_ids"] if tid != thread_id]
            if rec.get("active_beta_id") == thread_id:
                rec["active_beta_id"] = None
            rec["updated_at"] = _utc_now_iso()
            links[bead_id] = rec
            self._save(links)
            return copy.deepcopy(rec)

    def clear_active_beta(self, bead_id: Any) -> dict[str, Any] | None:
        """Clear ``active_beta_id`` on close, keeping thread ids and PR linkage."""
        bead_id = validate_bead_id(bead_id)
        with self._lock:
            links = self._load()
            rec = links.get(bead_id)
            if rec is None:
                return None
            if rec.get("active_beta_id") is not None:
                rec["active_beta_id"] = None
                rec["updated_at"] = _utc_now_iso()
                links[bead_id] = rec
                self._save(links)
            return copy.deepcopy(rec)

    def link_pr(
        self,
        bead_id: Any,
        *,
        pr_number: Any = None,
        pr_url: Any = None,
        branch: Any = None,
        pr_repo: Any = None,
        ci_status: Any = None,
    ) -> dict[str, Any]:
        bead_id = validate_bead_id(bead_id)
        with self._lock:
            links = self._load()
            rec = links.get(bead_id) or _empty_link_record(bead_id)
            if pr_number is not None:
                rec["pr_number"] = _validate_pr_number(pr_number)
            if pr_url is not None:
                if not isinstance(pr_url, str):
                    raise ValueError("pr_url must be a string")
                rec["pr_url"] = _validate_pr_url(pr_url) if pr_url.strip() else None
            if branch is not None:
                if not isinstance(branch, str):
                    raise ValueError("branch must be a string")
                rec["branch"] = _clean_branch(branch) if branch.strip() else None
            if pr_repo is not None:
                if not isinstance(pr_repo, str):
                    raise ValueError("pr_repo must be a string")
                rec["pr_repo"] = _validate_repo_slug(pr_repo) if pr_repo.strip() else None
            if ci_status is not None:
                if not isinstance(ci_status, str):
                    raise ValueError("ci_status must be a string")
                text = ci_status.strip().lower()
                if text not in VALID_CI_STATUSES:
                    raise ValueError(f"ci_status must be one of 'pass'/'fail'/'pending'/'unknown'/'', got {ci_status!r}")
                rec["ci_status"] = text
            rec["updated_at"] = _utc_now_iso()
            links[bead_id] = rec
            self._save(links)
            return copy.deepcopy(rec)

    def get_link(self, bead_id: Any) -> dict[str, Any] | None:
        bead_id = validate_bead_id(bead_id)
        with self._lock:
            rec = self._load().get(bead_id)
            return copy.deepcopy(rec) if rec else None

    def get_links(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._load())

    def delete_link(self, bead_id: Any) -> bool:
        bead_id = validate_bead_id(bead_id)
        with self._lock:
            links = self._load()
            if bead_id not in links:
                return False
            del links[bead_id]
            self._save(links)
            return True

    def enrich_beads(
        self,
        beads: Any,
        sessions: Any = None,
        pr_states: Any = None,
        *,
        epic_titles: dict[str, str] | None = None,
        include_logstat: bool = False,
        all_beads: Any = None,
        now: datetime.datetime | None = None,
        include_eta: bool = True,
        fleet_ctx: dict[str, Any] | None = None,
        history_beads: Any = None,
        what_if_betas: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return copies of ``beads`` enriched with a ``wolfeden`` linkage block.

        Never mutates the input list or its bead dicts. ``sessions`` is the
        WolfeDen session list and ``pr_states`` the PRMonitor bindings (list or
        thread_id-keyed dict); both are optional. Each copy also carries the
        Section 5.4 hierarchy fields (``issue_type``, ``parent_id``, ``epic_id``,
        ``initiative``), the canonical display fields (``short_uuid``,
        ``epic_name``, ``display_name``) and uniform child rollups.
        ``epic_titles`` optionally maps bead id -> title for parent epics
        missing from ``beads`` (filtered views).

        ``include_logstat`` additionally attaches ``wolfeden.logstat``: the
        zero-LLM telemetry rollup over the bead's linked threads and their
        descendant sessions (``now`` pins the rollup clock). ``all_beads`` --
        the full sibling bead list -- enables the ``dependents`` rollup: every
        bead blocked by this one, parent-child epic links excluded.

        ``include_eta`` (on by default) attaches ``wolfeden.eta``: the
        self-calibrating ETA from ``compute_beads_eta`` -- history from
        ``history_beads`` (else ``all_beads``), the fleet context from
        ``fleet_ctx`` -- and, with ``include_logstat``, folds the closed-bead
        ``est_vs_actual`` comparison into ``wolfeden.logstat``.
        """
        if not isinstance(beads, (list, tuple)):
            return []
        with self._lock:
            link_map = self._load()
        session_index = _index_sessions(sessions)
        bindings = _normalize_bindings(pr_states)
        out: list[dict[str, Any]] = []
        for bead in beads:
            if not isinstance(bead, dict):
                continue
            bead_copy = copy.deepcopy(bead)
            bead_id = _bead_id_of(bead)
            link = link_map.get(bead_id) if bead_id else None
            link_out = copy.deepcopy(link) if link else _empty_link_record(bead_id or "")
            threads = _resolve_linked_threads(link_out, session_index)
            active_beta = _resolve_active_beta(link_out, threads, session_index)
            pr_pill = _merge_pr_pill(link_out, bindings)
            bead_copy["wolfeden"] = {
                "link": link_out,
                "threads": threads,
                "active_beta": active_beta,
                "pr": pr_pill,
                "pack_id": link_out.get("pack_id"),
            }
            if include_logstat:
                bead_copy["wolfeden"]["logstat"] = compute_bead_logstat(
                    bead_copy, link_out, sessions, now=now
                )
            if all_beads is not None:
                bead_copy["dependents"] = compute_bead_dependents(
                    bead_id,
                    all_beads,
                    existing=bead_copy.get("dependents"),
                    epic_titles=epic_titles,
                )
            out.append(bead_copy)
        _apply_epic_hierarchy(out, epic_titles=epic_titles)
        if include_eta:
            eta_pool = history_beads if history_beads is not None else all_beads
            eta_map = compute_beads_eta(
                out,
                all_beads=eta_pool,
                link_map=link_map,
                sessions=sessions,
                pr_states=bindings,
                fleet_ctx=fleet_ctx,
                project_id=self.project_id,
                now=now,
                what_if_betas=what_if_betas,
            )
            for bead_copy in out:
                bid = _bead_id_of(bead_copy)
                eta = eta_map.get(bid) if bid else None
                if eta is None:
                    continue
                wolfeden = bead_copy.get("wolfeden")
                if not isinstance(wolfeden, dict):
                    continue
                wolfeden["eta"] = eta
                if include_logstat and isinstance(wolfeden.get("logstat"), dict):
                    wolfeden["logstat"]["est_vs_actual"] = compute_est_vs_actual(
                        eta, wolfeden["logstat"].get("cycle_time_sec")
                    )
        return out


# --- PR auto-linking ----------------------------------------------------------------


_PR_BEAD_CITE_RE = re.compile(r"(?i)\bBead\s*:\s*([A-Za-z0-9][A-Za-z0-9._-]{0,127})")
_GITHUB_PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/\d+")


def extract_bead_ids_from_pr(pr: dict[str, Any], known_ids: Any = None) -> list[str]:
    """Bead ids a PR cites, deduped in first-seen order.

    Two sources: explicit ``Bead: <id>`` citations in the body or title, and
    any id from ``known_ids`` appearing in the head ref, branch, title or body
    with non-alphanumeric boundaries (matched case-insensitively, reported in
    ``known_ids``' own casing). Invalid tokens are ignored.
    """
    if not isinstance(pr, dict):
        return []
    title = str(pr.get("title") or "")
    body = str(pr.get("body") or "")
    head_refs = (str(pr.get("head_ref") or ""), str(pr.get("branch") or ""))
    out: list[str] = []
    seen: set[str] = set()

    def _add(candidate: Any) -> None:
        text = str(candidate or "").strip().rstrip(".,)")
        if not text or text in seen:
            return
        try:
            canonical = validate_bead_id(text)
        except ValueError:
            return
        seen.add(canonical)
        out.append(canonical)

    for text in (body, title):
        for match in _PR_BEAD_CITE_RE.finditer(text):
            _add(match.group(1))
    if known_ids is not None and not isinstance(known_ids, (str, bytes)):
        try:
            candidates = list(known_ids)
        except TypeError:
            candidates = []
        for kid in candidates:
            if not isinstance(kid, str):
                continue
            kid_text = kid.strip()
            if not kid_text:
                continue
            pattern = re.compile(
                r"(?<![A-Za-z0-9.])" + re.escape(kid_text) + r"(?![A-Za-z0-9.])",
                re.IGNORECASE,
            )
            if any(pattern.search(text) for text in (*head_refs, title, body)):
                _add(kid_text)
    return out


def _extract_repo_from_pr_url(url: str) -> str | None:
    """``owner/repo`` slug from a github.com PR url, else None."""
    if not isinstance(url, str):
        return None
    match = _GITHUB_PR_URL_RE.search(url)
    if not match:
        return None
    slug = f"{match.group(1)}/{match.group(2)}"
    if not VALID_REPO_RE.fullmatch(slug):
        return None
    return slug


def sync_prs_to_beads(link_store: TaskLinkStore, prs: Any, *, known_ids: Any = None) -> dict[str, Any]:
    """Link PRs to the beads they cite and return a scan summary.

    Closed PRs are skipped. For every other PR, ``extract_bead_ids_from_pr``
    finds the cited beads (``Bead: <id>`` lines plus known-id mentions in the
    branch/title/body) and each hit is written through ``link_store.link_pr``.
    A field that fails validation is dropped rather than aborting the sweep;
    a bead whose link write fails is skipped without stopping the rest.
    """
    rows = list(prs) if isinstance(prs, (list, tuple)) else []
    scanned = 0
    linked: list[dict[str, Any]] = []
    for pr in rows:
        if not isinstance(pr, dict):
            continue
        state = str(pr.get("state") or "").strip().upper()
        if state == "CLOSED":
            continue
        scanned += 1
        bead_ids = extract_bead_ids_from_pr(pr, known_ids=known_ids)
        if not bead_ids:
            continue
        ci_raw = str(pr.get("ci") or pr.get("ci_status") or "").strip().lower()
        if ci_raw not in VALID_CI_STATUSES:
            ci_raw = ""
        pr_number = pr.get("number")
        if pr_number is None:
            pr_number = pr.get("pr_number")
        pr_number_val = pr_number if isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0 else None
        pr_url = str(pr.get("url") or pr.get("pr_url") or "").strip()
        branch = str(pr.get("head_ref") or pr.get("branch") or "").strip()
        pr_repo = str(pr.get("repo") or pr.get("pr_repo") or "").strip() or _extract_repo_from_pr_url(pr_url) or ""
        pr_url_val = None
        if pr_url:
            try:
                pr_url_val = _validate_pr_url(pr_url)
            except ValueError:
                pr_url_val = None
        branch_val = None
        if branch:
            try:
                branch_val = _clean_branch(branch)
            except ValueError:
                branch_val = None
        pr_repo_val = None
        if pr_repo:
            try:
                pr_repo_val = _validate_repo_slug(pr_repo)
            except ValueError:
                pr_repo_val = None
        for bid in bead_ids:
            try:
                link_store.link_pr(
                    bid,
                    pr_number=pr_number_val,
                    pr_url=pr_url_val,
                    branch=branch_val,
                    pr_repo=pr_repo_val,
                    ci_status=ci_raw or None,
                )
            except (ValueError, OSError):
                continue
            linked.append({
                "bead_id": bid,
                "pr_number": pr_number,
                "pr_url": pr_url,
                "branch": branch,
                "ci_status": ci_raw,
            })
    return {"prs_scanned": scanned, "linked_count": len(linked), "links": linked}


# --- enrichment helpers ----------------------------------------------------------


def _bead_id_of(bead: dict[str, Any]) -> str:
    """Best-effort bead id from a bd payload row ('' when absent or unusable)."""
    for key in ("id", "bead_id", "issue_id"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            try:
                return validate_bead_id(val)
            except ValueError:
                return ""
    return ""


# --- Section 5.4: initiatives/epics hierarchy ------------------------------------


def extract_parent_id(bead: dict[str, Any]) -> str | None:
    """Best-effort parent id: a ``parent``/``parent_id`` field, else a parent-child dep."""
    for key in ("parent", "parent_id"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            text = val.strip()
            try:
                return validate_bead_id(text)
            except ValueError:
                return text
    deps = bead.get("dependencies")
    if isinstance(deps, list):
        for item in deps:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
            if kind != "parent-child":
                continue
            for dep_key in ("depends_on_id", "id", "target"):
                val = item.get(dep_key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def extract_initiative_label(bead: dict[str, Any]) -> str | None:
    """Lowercased slug of the first ``initiative:<slug>`` label, else None."""
    labels = bead.get("labels")
    if not isinstance(labels, (list, tuple)):
        return None
    for item in labels:
        if not isinstance(item, str):
            continue
        token = item.strip()
        if token[:11].lower() != "initiative:":
            continue
        slug = token[11:].strip().lower()
        if slug:
            return slug
    return None


def extract_issue_type(bead: dict[str, Any]) -> str:
    """Issue type from a bd row ('task' when absent), lowercased."""
    return str(bead.get("issue_type") or bead.get("type") or "task").strip().lower() or "task"


# --- canonical display naming -------------------------------------------------------

# Separator between a bead's name and its short uuid. ``chr(0x00B7)`` keeps the
# source ASCII-safe (a raw middle dot would depend on the file encoding).
MIDDLE_DOT = chr(0x00B7)


def extract_short_uuid(bead_id: Any) -> str:
    """Canonical short display suffix: the part after the first hyphen ('' when none).

    ``wp-3mv -> '3mv'``, ``wp-7q0.1 -> '7q0.1'``, ``bd-0001 -> '0001'``; an id
    without a hyphen keeps its stripped text.
    """
    text = str(bead_id or "").strip()
    if not text:
        return ""
    _head, sep, rest = text.partition("-")
    return rest if sep else text


def clean_epic_title(title: Any) -> str:
    """Epic title with any leading ``Initiative:`` prefix stripped."""
    text = str(title or "").strip()
    if not text:
        return ""
    return re.sub(r"^\s*initiative\s*:\s*", "", text, flags=re.IGNORECASE).strip()


def format_bead_display_name(title: Any, bead_id: Any, epic_name: Any = "") -> str:
    """Canonical display name: ``'<Epic> / <Task> · <short_uuid>'``.

    Empty parts drop out: a standalone bead renders ``'<Task> · <short_uuid>'``.
    """
    task_name = str(title or "").strip()
    ep = clean_epic_title(epic_name)
    su = extract_short_uuid(bead_id)
    base = f"{ep} / {task_name}" if ep and task_name else (task_name or ep)
    return f"{base} {MIDDLE_DOT} {su}" if base and su else (base or su)


def _child_active_agents(child: dict[str, Any], st: str) -> list[str]:
    """Ordered deduped active-agent names for a non-closed child bead."""
    agents: list[str] = []
    wolf = child.get("wolfeden")
    if not isinstance(wolf, dict):
        wolf = {}
    threads = wolf.get("threads")
    if not isinstance(threads, list):
        threads = []
    active_beta = wolf.get("active_beta")
    beta_id = active_beta.get("id") if isinstance(active_beta, dict) else None
    has_running = any(
        isinstance(t, dict) and str(t.get("status") or "") in ("running", "blocked") for t in threads
    )
    assignee = str(child.get("assignee") or "").strip()
    if assignee and (st in ("in_progress", "blocked") or has_running or beta_id):
        agents.append(assignee)
    link = wolf.get("link")
    claimed_by = str((link.get("claimed_by_assignee") if isinstance(link, dict) else None) or "").strip()
    if claimed_by and claimed_by not in agents:
        agents.append(claimed_by)
    for t in threads:
        if not isinstance(t, dict):
            continue
        t_status = str(t.get("status") or "")
        is_beta = beta_id is not None and t.get("id") == beta_id
        if t_status not in ("running", "blocked") and not is_beta:
            continue
        name = str(t.get("display_title") or t.get("id") or "").strip()
        if not name:
            continue
        if any(name.lower() == a.lower() for a in agents):
            continue
        agents.append(name)
    return agents


def _apply_epic_hierarchy(out: list[dict[str, Any]], *, epic_titles: dict[str, str] | None = None) -> None:
    """Section 5.4 second pass over enriched beads, in place.

    Adds ``issue_type``/``parent_id``/``epic_id``/``initiative``, the canonical
    display fields (``short_uuid``/``epic_name``/``display_name``) and uniform
    child rollups (``children_*`` counts + ``active_agents``). Supports native
    ``bd`` 1.4.0 epics (``issue_type == "epic"`` + parent-child links) and the
    ``initiative:<slug>`` label fallback.

    ``epic_titles`` optionally maps bead id -> title for parent epics that are
    not in ``out`` (filtered or single-bead views), so ``epic_name`` still
    resolves; embedded dependency titles are the last fallback.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for b in out:
        bid = _bead_id_of(b)
        if bid:
            by_id[bid] = b
    epic_by_initiative_label: dict[str, str] = {}
    for b in out:
        if extract_issue_type(b) == "epic":
            slug = extract_initiative_label(b)
            bid = _bead_id_of(b)
            if slug and bid:
                epic_by_initiative_label.setdefault(slug, bid)
    for b in out:
        itype = extract_issue_type(b)
        b["issue_type"] = itype
        pid = extract_parent_id(b)
        b["parent_id"] = pid
        init_slug = extract_initiative_label(b)
        epic_id: str | None = None
        if pid:
            # Walk the ancestor chain for an epic ancestor; default to the direct
            # parent when none is found (e.g. the parent is not in this list).
            cur = pid
            visited: set[str] = set()
            depth = 0
            while cur and cur not in visited and depth < 8:
                visited.add(cur)
                anc = by_id.get(cur)
                if anc is None:
                    break
                if extract_issue_type(anc) == "epic":
                    epic_id = cur
                    break
                nxt = extract_parent_id(anc)
                if not nxt:
                    break
                cur = nxt
                depth += 1
            if epic_id is None:
                epic_id = pid
        elif itype == "epic":
            epic_id = None  # an epic is its own root, not a child of itself
        elif init_slug:
            epic_id = epic_by_initiative_label.get(init_slug) or f"initiative:{init_slug}"
        b["epic_id"] = epic_id
        if init_slug:
            b["initiative"] = init_slug
        # Canonical display naming: resolve the parent epic's title (from the
        # rows in this list, the supplied epic_titles map, or a titled
        # parent-child dependency embedded in bd), then stamp the display fields.
        epic_name = ""
        if epic_id:
            parent_row = by_id.get(epic_id)
            if parent_row is not None:
                epic_name = clean_epic_title(parent_row.get("title"))
            if not epic_name and epic_titles:
                epic_name = clean_epic_title(epic_titles.get(epic_id))
            if not epic_name:
                deps = b.get("dependencies")
                if isinstance(deps, list):
                    for item in deps:
                        if not isinstance(item, dict):
                            continue
                        dep_title = str(item.get("title") or "").strip()
                        if not dep_title:
                            continue
                        dep_id = str(item.get("id") or item.get("depends_on_id") or "").strip()
                        dep_kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
                        if dep_id == epic_id or dep_kind == "parent-child":
                            epic_name = clean_epic_title(dep_title)
                            break
        bid = _bead_id_of(b)
        b["short_uuid"] = extract_short_uuid(bid)
        b["epic_name"] = epic_name
        b["display_name"] = format_bead_display_name(b.get("title") or "", bid, epic_name)
    # Child rollups: group children by epic_id (and by direct parent_id when it
    # differs); the key set dedupes a bead rolled up under the same parent twice.
    rollups: dict[str, dict[str, Any]] = {}
    for child in out:
        child_id = _bead_id_of(child)
        keys = {k for k in (child.get("epic_id"), child.get("parent_id")) if k and k != child_id and k in by_id}
        if not keys:
            continue
        st = str(child.get("status") or "").strip().lower()
        child_agents = _child_active_agents(child, st) if st != "closed" else []
        for parent_key in keys:
            agg = rollups.get(parent_key)
            if agg is None:
                agg = rollups[parent_key] = {
                    "children_total": 0,
                    "children_closed": 0,
                    "children_in_progress": 0,
                    "children_blocked": 0,
                    "active_agents": [],
                }
            agg["children_total"] += 1
            if st == "closed":
                agg["children_closed"] += 1
            elif st == "in_progress":
                agg["children_in_progress"] += 1
            elif st == "blocked":
                agg["children_blocked"] += 1
            for name in child_agents:
                if name not in agg["active_agents"]:
                    agg["active_agents"].append(name)
    for b in out:
        bid = _bead_id_of(b)
        agg = rollups.get(bid) if bid else None
        b["children_total"] = agg["children_total"] if agg else 0
        b["children_closed"] = agg["children_closed"] if agg else 0
        b["children_in_progress"] = agg["children_in_progress"] if agg else 0
        b["children_blocked"] = agg["children_blocked"] if agg else 0
        b["active_agents"] = list(agg["active_agents"]) if agg else []
        wolf = b.get("wolfeden")
        if isinstance(wolf, dict):
            wolf["epic_rollup"] = {
                "children_total": b["children_total"],
                "children_closed": b["children_closed"],
                "children_in_progress": b["children_in_progress"],
                "children_blocked": b["children_blocked"],
                "active_agents": list(b["active_agents"]),
            }


def enrich_epic_hierarchy(beads: Any, *, epic_titles: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Standalone Section 5.4 hierarchy pass over raw (or enriched) bead rows.

    Copies each bead, then adds ``issue_type``/``parent_id``/``epic_id``/
    ``initiative``, the canonical display fields (``short_uuid``/``epic_name``/
    ``display_name``) and uniform child rollups. Never mutates the input.
    ``epic_titles`` optionally maps bead id -> title for parent epics missing
    from ``beads``.
    """
    if not isinstance(beads, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for bead in beads:
        if not isinstance(bead, dict):
            continue
        out.append(copy.deepcopy(bead))
    _apply_epic_hierarchy(out, epic_titles=epic_titles)
    return out


def filter_beads(
    beads: list[dict[str, Any]],
    *,
    epic_id: Any = None,
    initiative: Any = None,
    pack_id: Any = None,
) -> list[dict[str, Any]]:
    """Filter beads by epic/initiative/pack (enriched or raw rows).

    ``epic_id`` accepts a bead id or an ``initiative:<slug>`` token; ``initiative``
    accepts the bare slug or the ``initiative:<slug>`` form. Returns the original
    bead dicts (no copies) in input order.
    """
    if not isinstance(beads, (list, tuple)):
        return []
    want_lower: str | None = None
    want_init_slug: str | None = None
    if epic_id is not None or initiative is not None:
        want = str(epic_id or initiative or "").strip()
        if want:
            want_lower = want.lower()
            want_init_slug = want_lower[len("initiative:"):] if want_lower.startswith("initiative:") else want_lower
    want_pack: str | None = None
    if pack_id is not None:
        text = str(pack_id).strip()
        if text:
            want_pack = text
    out: list[dict[str, Any]] = []
    for b in beads:
        if not isinstance(b, dict):
            continue
        if want_lower is not None:
            bead_epic = str(b.get("epic_id") or "").strip().lower()
            if bead_epic not in (want_lower, f"initiative:{want_init_slug}"):
                bead_parent = str(b.get("parent_id") or extract_parent_id(b) or "").strip().lower()
                bead_initiative = (extract_initiative_label(b) or "").lower()
                if bead_parent != want_lower and bead_initiative != want_init_slug:
                    continue
        if want_pack is not None:
            wolf = b.get("wolfeden")
            pack_val = None
            if isinstance(wolf, dict):
                pack_val = wolf.get("pack_id")
                if not pack_val:
                    link = wolf.get("link")
                    if isinstance(link, dict):
                        pack_val = link.get("pack_id")
            if pack_val != want_pack:
                continue
        out.append(b)
    return out


def _index_sessions(sessions: Any) -> dict[str, dict[str, Any]]:
    """Index sessions by primary id and alias ids (first registration wins)."""
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(sessions, (list, tuple)):
        return index
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        keys: list[str] = []
        sid = sess.get("id")
        if isinstance(sid, str) and sid.strip():
            keys.append(sid.strip())
        aliases = sess.get("alias_ids")
        if isinstance(aliases, (list, tuple)):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip():
                    keys.append(alias.strip())
        for key in keys:
            index.setdefault(key, sess)
    return index


def _normalize_thread_status(raw_status: Any, preview_kind: Any, blocker_summary: Any) -> str:
    """Map a session row onto the cockpit pill vocabulary: running/blocked/done/error/idle."""
    raw = str(raw_status or "").strip().lower()
    if raw == "blocked" or str(preview_kind or "").strip().lower() == "blocked" or str(blocker_summary or "").strip():
        return "blocked"
    if raw in _RUNNING_STATUSES:
        return "running"
    if raw in _ERROR_STATUSES:
        return "error"
    if raw in _DONE_STATUSES:
        return "done"
    return "idle"


def _thread_summary(thread_id: str, sess: Any) -> dict[str, Any]:
    """One normalized thread pill; degrades to an 'idle' stub when the session is gone."""
    if isinstance(sess, dict):
        raw_status = str(sess.get("status") or "")
        preview_kind = str(sess.get("status_preview_kind") or "")
        blocker = str(sess.get("blocker_summary") or "")
        status = _normalize_thread_status(raw_status, preview_kind, blocker)
        return {
            "id": str(sess.get("id") or "").strip() or thread_id,
            "role": str(sess.get("role") or "").strip(),
            "status": status,
            "raw_status": raw_status,
            "display_title": str(sess.get("display_title") or sess.get("label") or "").strip() or thread_id,
            "status_preview": str(sess.get("status_preview") or blocker or ""),
            "status_preview_kind": preview_kind,
            "model": str(sess.get("resolved_model") or sess.get("model") or ""),
            "is_blocked": status == "blocked",
            "updated_at": str(sess.get("updated_at") or ""),
        }
    return {
        "id": thread_id,
        "role": "",
        "status": "idle",
        "raw_status": "",
        "display_title": thread_id,
        "status_preview": "",
        "status_preview_kind": "",
        "model": "",
        "is_blocked": False,
        "updated_at": "",
    }


def _resolve_linked_threads(link: dict[str, Any], session_index: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [_thread_summary(tid, session_index.get(tid)) for tid in link.get("thread_ids") or []]


def _resolve_active_beta(
    link: dict[str, Any], threads: list[dict[str, Any]], session_index: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Prefer the stored active_beta_id, else the first linked thread whose role is 'beta'."""
    beta_id = link.get("active_beta_id")
    if isinstance(beta_id, str) and beta_id.strip():
        beta_id = beta_id.strip()
        for thread in threads:
            if thread["id"] == beta_id:
                return copy.deepcopy(thread)
        return _thread_summary(beta_id, session_index.get(beta_id))
    for thread in threads:
        if thread["role"].strip().lower() == "beta":
            return copy.deepcopy(thread)
    return None


# --- wp-p47: downstream dependents rollup & live telemetry rollup ------------------


def _safe_float(raw: Any, default: float = 0.0) -> float:
    """``float(raw)``; bool/None/NaN/Inf/garbage degrades to ``default``."""
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if (val == val and val != float("inf") and val != float("-inf")) else default


def _nonneg_int(val: Any) -> int:
    """``int(val)`` clamped at zero; bool/None/garbage degrades to 0."""
    if isinstance(val, bool):
        return 0
    try:
        num = int(val)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _parse_iso_utc(val: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime; None when unusable.

    Accepts a trailing ``Z``/``z``, explicit offsets (``+00:00``, ``+05:30``)
    and fractional seconds; a naive timestamp is read as UTC.
    """
    text = str(val or "").strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text[-1] in "Zz" else text
    try:
        dt = datetime.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _iso_utc(dt: datetime.datetime | None) -> str | None:
    """Format a datetime strictly as ISO-8601 UTC ending in ``Z`` (None stays None).

    Naive datetimes are read as UTC. Sub-second precision is dropped so every
    emitted timestamp keeps the one ``YYYY-MM-DDTHH:MM:SSZ`` shape.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _session_stats(sess: dict[str, Any]) -> dict[str, Any]:
    """The session's ``stats`` sub-dict (``{}`` when absent or malformed)."""
    stats = sess.get("stats")
    return stats if isinstance(stats, dict) else {}


def _is_local_session(sess: dict[str, Any]) -> bool:
    """True when a session spends local hardware: Basalt/vLLM models or local cost mode."""
    stats = _session_stats(sess)
    if bool(stats.get("is_local")):
        return True
    if str(stats.get("cost_mode") or "").lower() == "local":
        return True
    if str(sess.get("provider_id") or "").lower() in ("local-basalt", "local-vllm"):
        return True
    blob = " ".join(
        (str(sess.get("model") or ""), str(sess.get("resolved_model") or ""), str(stats.get("provider") or ""))
    ).lower()
    return any(needle in blob for needle in ("basalt", "vllm", "nvfp4"))


def _is_basalt_session(sess: dict[str, Any]) -> bool:
    """True when a session runs the local Basalt model itself (slot accounting)."""
    stats = _session_stats(sess)
    if str(sess.get("provider_id") or "").lower() == "local-basalt":
        return True
    blob = " ".join(
        (str(sess.get("model") or ""), str(sess.get("resolved_model") or ""), str(stats.get("provider") or ""))
    ).lower()
    return "basalt" in blob or "nvfp4" in blob


def _dep_blocking_refs(bead: dict[str, Any]) -> list[tuple[str, str]]:
    """``(dep_id, dep_type)`` for every blocking dependency a bead row lists.

    Like ``_bead_dep_ids`` but keeps closed dep entries (a closed blocker still
    records who it blocked) and skips ``parent-child`` epic links, which are
    hierarchy, not blocking.
    """
    refs: list[tuple[str, str]] = []
    for key in ("dependencies", "depends_on", "deps"):
        raw = bead.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str):
                if item.strip():
                    refs.append((item.strip(), ""))
                continue
            if not isinstance(item, dict):
                continue
            dep_kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
            if dep_kind == "parent-child":
                continue
            for dep_key in ("depends_on_id", "bead_id", "id", "target"):
                val = item.get(dep_key)
                if isinstance(val, str) and val.strip():
                    refs.append((val.strip(), dep_kind))
                    break
    return refs


def compute_bead_dependents(
    bead_id: Any,
    all_beads: Any,
    *,
    existing: Any = None,
    epic_titles: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Every bead downstream of ``bead_id`` (blocked by it), display-normalized.

    Scans ``all_beads`` -- open and closed rows alike -- for beads whose
    blocking dependency list references ``bead_id``; ``parent-child`` epic links
    never count. Entries already on the bead (bd's own ``bd show`` payload in
    ``existing``) are merged in without duplicates, keyed by downstream bead id,
    with bd's own display fields winning over the row-derived defaults.
    ``epic_titles`` (bead id -> title) fills in epic names for parents missing
    from ``all_beads``. Sorted closed-last, then priority, then id. Pure: never
    mutates ``all_beads`` or ``existing``.
    """
    target = str(bead_id or "").strip()
    if not target:
        return []
    rows = list(all_beads) if isinstance(all_beads, (list, tuple)) else []
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict):
            rid = _bead_id_of(row)
            if rid:
                by_id.setdefault(rid, row)

    def _entry(src: dict[str, Any], dep_type: str) -> dict[str, Any]:
        did = _bead_id_of(src)
        title = str(src.get("title") or "")
        epic_id = src.get("epic_id") or extract_parent_id(src)
        epic_name = str(src.get("epic_name") or "")
        if not epic_name and epic_id and isinstance(epic_titles, dict):
            epic_name = clean_epic_title(epic_titles.get(epic_id))
        return {
            "id": did,
            "title": title,
            "status": str(src.get("status") or "open"),
            "priority": src.get("priority"),
            "short_uuid": extract_short_uuid(did),
            "epic_id": epic_id,
            "epic_name": epic_name,
            "display_name": str(src.get("display_name") or format_bead_display_name(title, did, epic_name)),
            "dependency_type": dep_type or "blocks",
        }

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 1. The scan: every row whose blocking deps reference the target bead.
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = _bead_id_of(row)
        if not rid or rid == target or rid in seen:
            continue
        dep_type: str | None = None
        for ref_id, ref_type in _dep_blocking_refs(row):
            if ref_id == target:
                dep_type = ref_type
                break
        if dep_type is None:
            continue
        seen.add(rid)
        entries.append(_entry(row, dep_type))
    # 2. Merge bd's own dependents payload (strings or dicts) by id.
    if isinstance(existing, (list, tuple)):
        for item in existing:
            if isinstance(item, str):
                iid = item.strip()
                if not iid or iid == target or iid in seen:
                    continue
                seen.add(iid)
                row = by_id.get(iid)
                entries.append(_entry(row if isinstance(row, dict) else {"id": iid}, ""))
                continue
            if not isinstance(item, dict):
                continue
            iid = _bead_id_of(item)
            if not iid or iid == target or iid in seen:
                continue
            seen.add(iid)
            row = by_id.get(iid)
            entry = _entry(row if isinstance(row, dict) else item, "")
            for key in ("title", "status", "priority", "epic_id", "epic_name", "display_name"):
                val = item.get(key)
                if val not in (None, ""):
                    entry[key] = val
            entries.append(entry)
    entries.sort(
        key=lambda e: (
            str(e.get("status") or "").strip().lower() == "closed",
            str(e.get("priority") if e.get("priority") is not None else 9),
            str(e.get("id") or ""),
        )
    )
    return entries


def compute_bead_logstat(
    bead: dict[str, Any],
    link: dict[str, Any] | None,
    sessions: Any,
    *,
    now: datetime.datetime | None = None,
    basalt_slot_cap: int = 4,
) -> dict[str, Any]:
    """Zero-LLM telemetry rollup across a bead's linked thread family.

    Seeds from the bead's linked thread ids plus the stored active Beta, then
    expands transitively to every descendant session whose ``parent_id`` or
    ``parent_session_id`` matches a matched thread's id or alias ids (a visited
    set makes cycles impossible). Aggregates cost, tokens, cache hit rate, the
    local-vs-cloud split, Pup/Reviewer status counters, Basalt slot use and the
    bead's cycle time. ``now`` pins the rollup clock (tests); every emitted
    timestamp is ISO-8601 UTC ending in ``Z``. Pure: never mutates its inputs.
    """
    bead = bead if isinstance(bead, dict) else {}
    link = link if isinstance(link, dict) else {}
    session_list = (
        [s for s in sessions if isinstance(s, dict)] if isinstance(sessions, (list, tuple)) else []
    )
    session_index = _index_sessions(session_list)

    def _canonical_id(sess: dict[str, Any]) -> str:
        sid = sess.get("id")
        return sid.strip() if isinstance(sid, str) and sid.strip() else ""

    matched: list[dict[str, Any]] = []
    matched_canonical: set[str] = set()
    matched_keys: set[str] = set()
    seed_canonical: set[str] = set()

    def _add(sess: dict[str, Any]) -> bool:
        cid = _canonical_id(sess)
        if not cid or cid in matched_canonical:
            return False
        matched_canonical.add(cid)
        matched_keys.add(cid)
        aliases = sess.get("alias_ids")
        if isinstance(aliases, (list, tuple)):
            matched_keys.update(
                alias.strip() for alias in aliases if isinstance(alias, str) and alias.strip()
            )
        matched.append(sess)
        return True

    # Seeds: the linked thread ids plus the stored active Beta.
    seed_ids: list[str] = []
    raw_threads = link.get("thread_ids")
    if isinstance(raw_threads, (list, tuple)):
        seed_ids.extend(
            item.strip() for item in raw_threads if isinstance(item, str) and item.strip()
        )
    beta_id = link.get("active_beta_id")
    if isinstance(beta_id, str) and beta_id.strip():
        seed_ids.append(beta_id.strip())
    for seed_id in seed_ids:
        sess = session_index.get(seed_id)
        if isinstance(sess, dict) and _add(sess):
            seed_canonical.add(_canonical_id(sess))

    # Transitive expansion: children whose parent ref matches a matched thread
    # (by id or alias); the visited set makes parent cycles impossible.
    changed = True
    while changed:
        changed = False
        for sess in session_list:
            cid = _canonical_id(sess)
            if not cid or cid in matched_canonical:
                continue
            refs: set[str] = set()
            for field in ("parent_id", "parent_session_id"):
                val = sess.get(field)
                if isinstance(val, str) and val.strip():
                    refs.add(val.strip())
            if refs & matched_keys:
                _add(sess)
                changed = True

    # Aggregate over the matched family.
    records: list[dict[str, Any]] = []
    total_cost = 0.0
    tokens_in = tokens_out = tokens_cached = tokens_cwrite = 0
    tokens_total = 0
    local_tokens = cloud_tokens = 0
    local_threads = cloud_threads = 0
    pups_running = pups_completed = pups_blocked = pups_error = pups_total = 0
    basalt_slots_used = 0
    for sess in matched:
        stats = _session_stats(sess)
        inp = _nonneg_int(stats.get("input_tokens"))
        out = _nonneg_int(stats.get("output_tokens"))
        cached = _nonneg_int(stats.get("cache_read_tokens"))
        cwrite = _nonneg_int(stats.get("cache_write_tokens"))
        sess_total = _nonneg_int(stats.get("total_tokens"))
        if sess_total <= 0:
            sess_total = inp + out + cached + cwrite
        status = _normalize_thread_status(
            sess.get("status"), sess.get("status_preview_kind"), sess.get("blocker_summary")
        )
        is_local = _is_local_session(sess)
        total_cost += max(0.0, _safe_float(stats.get("est_cost_usd")))
        tokens_in += inp
        tokens_out += out
        tokens_cached += cached
        tokens_cwrite += cwrite
        tokens_total += sess_total
        if is_local:
            local_tokens += sess_total
            local_threads += 1
        else:
            cloud_tokens += sess_total
            cloud_threads += 1
        role = str(sess.get("role") or "").strip().lower()
        if role in _ROLE_PUPS:
            pups_total += 1
            if status == "running":
                pups_running += 1
            elif status == "done":
                pups_completed += 1
            elif status == "blocked":
                pups_blocked += 1
            elif status == "error":
                pups_error += 1
        if status == "running" and _is_basalt_session(sess):
            basalt_slots_used += 1
        records.append(
            {"sess": sess, "stats": stats, "total": sess_total, "status": status, "is_local": is_local}
        )

    if (tokens_in + tokens_cached) > 0:
        cache_hit_pct = round(100.0 * tokens_cached / (tokens_in + tokens_cached), 1)
    else:
        cache_hit_pct = 0.0
    if (local_tokens + cloud_tokens) > 0:
        local_pct = round(100.0 * local_tokens / (local_tokens + cloud_tokens), 1)
        cloud_pct = round(100.0 - local_pct, 1)
    elif (local_threads + cloud_threads) > 0:
        local_pct = round(100.0 * local_threads / (local_threads + cloud_threads), 1)
        cloud_pct = round(100.0 - local_pct, 1)
    else:
        local_pct = 0.0
        cloud_pct = 0.0

    # Cycle time: bead timestamps first, session activity as the fallback.
    if now is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=datetime.timezone.utc)
    else:
        now_utc = now
    now_utc = now_utc.astimezone(datetime.timezone.utc)

    bead_status = str(bead.get("status") or "").strip().lower()
    start_dt = _parse_iso_utc(bead.get("started_at"))
    if start_dt is None:
        starts = [
            dt
            for dt in (_parse_iso_utc(rec["sess"].get("started_at")) for rec in records)
            if dt is not None
        ]
        if starts:
            start_dt = min(starts)
    if start_dt is None and bead_status != "open":
        start_dt = _parse_iso_utc(bead.get("created_at"))

    def _latest_activity() -> datetime.datetime | None:
        latest: datetime.datetime | None = None
        for rec in records:
            for field in ("finished_at", "updated_at"):
                dt = _parse_iso_utc(rec["sess"].get(field))
                if dt is not None and (latest is None or dt > latest):
                    latest = dt
        return latest

    end_dt: datetime.datetime | None = None
    if bead_status == "closed":
        end_dt = _parse_iso_utc(bead.get("closed_at"))
        if end_dt is None:
            end_dt = _latest_activity()
        if end_dt is None:
            end_dt = _parse_iso_utc(bead.get("updated_at"))
    elif start_dt is not None:
        any_running = bead_status in ("in_progress", "blocked") or any(
            rec["status"] == "running" for rec in records
        )
        end_dt = now_utc if any_running else (_latest_activity() or now_utc)

    cycle_time_sec: int | None = None
    if start_dt is not None and end_dt is not None:
        cycle_time_sec = max(0, int(round((end_dt - start_dt).total_seconds())))

    # Child threads: the descendants (not the seeds), oldest start first.
    dt_max = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
    child_records = sorted(
        (rec for rec in records if _canonical_id(rec["sess"]) not in seed_canonical),
        key=lambda rec: (_parse_iso_utc(rec["sess"].get("started_at")) or dt_max, _canonical_id(rec["sess"])),
    )
    child_threads: list[dict[str, Any]] = []
    for rec in child_records:
        sess = rec["sess"]
        cid = _canonical_id(sess)
        item = _thread_summary(cid, sess)
        item["parent_id"] = str(sess.get("parent_id") or sess.get("parent_session_id") or "")
        item["is_local"] = rec["is_local"]
        item["is_basalt"] = _is_basalt_session(sess)
        item["est_cost_usd"] = round(max(0.0, _safe_float(rec["stats"].get("est_cost_usd"))), 4)
        item["total_tokens"] = rec["total"]
        item["started_at"] = _iso_utc(_parse_iso_utc(sess.get("started_at"))) or ""
        item["finished_at"] = _iso_utc(_parse_iso_utc(sess.get("finished_at"))) or ""
        child_threads.append(item)

    try:
        cap = int(basalt_slot_cap)
    except (TypeError, ValueError):
        cap = 4
    cap = max(0, cap)

    return {
        "total_cost_usd": round(total_cost, 4),
        "tokens": {
            "input": tokens_in,
            "output": tokens_out,
            "cached": tokens_cached,
            "cache_write": tokens_cwrite,
            "total": tokens_total,
        },
        "cache_hit_pct": cache_hit_pct,
        "local_vs_cloud_pct": {
            "local_pct": local_pct,
            "cloud_pct": cloud_pct,
            "local_tokens": local_tokens,
            "cloud_tokens": cloud_tokens,
            "local_threads": local_threads,
            "cloud_threads": cloud_threads,
        },
        "pups_running": pups_running,
        "pups_completed": pups_completed,
        "pups_blocked": pups_blocked,
        "pups_error": pups_error,
        "pups_total": pups_total,
        "basalt_slots_used": basalt_slots_used,
        "basalt_slot_cap": cap,
        "cycle_time_sec": cycle_time_sec,
        "child_threads": child_threads,
        "threads_count": len(matched),
        "started_at": _iso_utc(start_dt),
        "ended_at": _iso_utc(end_dt) if cycle_time_sec is not None else None,
        "computed_at": _iso_utc(now_utc),
        # Filled in by ``enrich_beads`` (ETA engine) when ``include_eta`` is on.
        "est_vs_actual": None,
    }


# --- Self-calibrating bead ETA engine ---------------------------------------------

# Per-issue-type fallback baselines (active minutes) used before history exists.
ETA_PRIORS_MINUTES: dict[str, float] = {
    "bug": 6.0,
    "task": 18.0,
    "feature": 26.0,
    "chore": 14.0,
    "docs": 12.0,
    "refactor": 20.0,
    "epic": 26.0,
}
ETA_DEFAULT_PRIOR_MINUTES = 18.0
ETA_WINDOW_DAYS = 60
ETA_PERCENTILE = 0.35
ETA_PRIOR_WEIGHT = 5.0
ETA_COMPLEXITY_MIN = 0.6
ETA_COMPLEXITY_MAX = 1.8
ETA_REVIEW_TAIL_MINUTES = 4.0
ETA_RUNNING_FLOOR_MINUTES = 2.0
ETA_SAMPLE_MIN_MINUTES = 1.0
ETA_SAMPLE_MAX_MINUTES = 240.0
ETA_MAX_WHAT_IF_BETAS = 12

_ETA_QUICK_LABELS = frozenset(
    ("trivial", "quick", "typo", "tiny", "xs", "small", "one-liner", "config", "docs")
)
_ETA_HEAVY_LABELS = frozenset(
    ("complex", "large", "xl", "architecture", "migration", "security", "refactor", "multi-file", "fullstack", "e2e")
)
_ETA_CROSS_CUTTING_LABELS = frozenset(("backend", "api", "fleet", "telemetry", "store", "db", "server"))
_ETA_CHECKLIST_RE = re.compile(r"(?m)^\s*[-*]\s*\[[ xX]\]")


def _eta_now(now: datetime.datetime | None) -> datetime.datetime:
    """Coerce ``now`` to an aware UTC datetime (the wall clock when None)."""
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def validate_what_if_betas(val: Any) -> int | None:
    """Validate optional ``what_if_betas`` query/argument value.

    Returns ``None`` when omitted or blank. Positive integers are clamped to
    ``ETA_MAX_WHAT_IF_BETAS``. Rejects booleans, fractional floats, non-integer
    strings, and values ``< 1`` with ``ValueError``.
    """
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    if isinstance(val, bool):
        raise ValueError("what_if_betas must be a positive integer")
    if isinstance(val, int):
        num = val
    elif isinstance(val, float):
        if not math.isfinite(val) or val != int(val):
            raise ValueError("what_if_betas must be a positive integer")
        num = int(val)
    elif isinstance(val, str):
        text = val.strip()
        try:
            num = int(text)
        except ValueError:
            raise ValueError("what_if_betas must be a positive integer") from None
    else:
        raise ValueError("what_if_betas must be a positive integer")
    if num < 1:
        raise ValueError("what_if_betas must be a positive integer")
    return min(ETA_MAX_WHAT_IF_BETAS, num)


def compute_calibration_stats(
    all_beads: Any,
    *,
    project_key: str = "",
    baselines: dict[tuple[str, str], dict[str, Any]] | None = None,
    link_map: dict[str, dict[str, Any]] | None = None,
    fleet_ctx: dict[str, Any] | None = None,
    now: datetime.datetime | None = None,
    window_days: int = ETA_WINDOW_DAYS,
) -> dict[str, Any]:
    """Rolling calibration ratio (median ``actual / est``) over closed non-epic beads.

    Pure: never mutates its inputs. Uses manual ``estimated_minutes`` overrides
    when present; otherwise multiplies the per-type baseline (from ``baselines``
    or built from ``all_beads``) by ``compute_bead_complexity_multiplier`` with
    a 2.0m floor.
    """
    _ = fleet_ctx
    now_utc = _eta_now(now)
    cutoff = now_utc - datetime.timedelta(days=max(1, int(window_days)))
    future_cap = now_utc + datetime.timedelta(minutes=5)
    rows = [b for b in (all_beads if isinstance(all_beads, (list, tuple)) else []) if isinstance(b, dict)]
    if baselines is None:
        baselines = build_eta_baselines(
            rows, project_key=project_key, now=now_utc, window_days=window_days
        )
    links = link_map if isinstance(link_map, dict) else {}

    blocking_deps: dict[str, list[str]] = {}
    dependents_count: dict[str, int] = {}
    for row in rows:
        rid = _bead_id_of(row)
        if not rid:
            continue
        deps = [dep for dep in _bead_dep_ids(row) if dep and dep != rid]
        blocking_deps[rid] = deps
        for dep in deps:
            dependents_count[dep] = dependents_count.get(dep, 0) + 1

    ratios: list[float] = []
    for bead in rows:
        if str(bead.get("status") or "").strip().lower() not in ("closed", "done"):
            continue
        issue_type = extract_issue_type(bead)
        if issue_type == "epic":
            continue
        started_dt = _parse_iso_utc(bead.get("started_at"))
        closed_dt = _parse_iso_utc(bead.get("closed_at"))
        if started_dt is None or closed_dt is None or closed_dt <= started_dt:
            continue
        if not (cutoff <= closed_dt <= future_cap):
            continue
        actual_minutes = (closed_dt - started_dt).total_seconds() / 60.0
        if not math.isfinite(actual_minutes) or actual_minutes <= 0.0:
            continue

        bid = _bead_id_of(bead)
        link = links.get(bid) if bid else None
        if not isinstance(link, dict):
            wolfeden = bead.get("wolfeden")
            link = wolfeden.get("link") if isinstance(wolfeden, dict) else None
        manual_est: float | None = None
        candidates: list[Any] = []
        if isinstance(link, dict):
            candidates.append(link.get("estimated_minutes"))
        candidates.append(bead.get("estimated_minutes"))
        for raw in candidates:
            try:
                manual_est = validate_estimated_minutes(raw)
            except ValueError:
                manual_est = None
            if manual_est is not None:
                break

        if manual_est is not None:
            est_minutes = manual_est
        else:
            proj_k = str(
                bead.get("_project_id") or bead.get("project_id") or project_key or ""
            ).strip().lower()
            found = baselines.get((proj_k, issue_type)) or baselines.get(("", issue_type))
            base_min = (
                float(found["baseline_minutes"])
                if isinstance(found, dict) and found.get("baseline_minutes") is not None
                else ETA_PRIORS_MINUTES.get(issue_type, ETA_DEFAULT_PRIOR_MINUTES)
            )
            mult, _factors = compute_bead_complexity_multiplier(
                bead,
                blockers_count=len(blocking_deps.get(bid, [])) if bid else 0,
                dependents_count=dependents_count.get(bid, 0) if bid else 0,
            )
            est_minutes = max(2.0, base_min * mult)
        ratios.append(actual_minutes / max(0.1, est_minutes))

    if not ratios:
        return {
            "calibration_ratio": None,
            "calibration_samples": 0,
            "sample_count": 0,
        }
    ratios.sort()
    mid = len(ratios) // 2
    if len(ratios) % 2:
        median_ratio = ratios[mid]
    else:
        median_ratio = (ratios[mid - 1] + ratios[mid]) / 2.0
    return {
        "calibration_ratio": round(median_ratio, 2),
        "calibration_samples": len(ratios),
        "sample_count": len(ratios),
    }


def _compute_dag_critical_path(
    active_ids: list[str],
    durations: dict[str, float],
    active_blockers: dict[str, list[str]],
    sort_keys: dict[str, tuple[int, str, str]],
) -> tuple[set[str], list[str], dict[str, float]]:
    """Cycle-safe forward/backward DAG critical-path analysis.

    Returns ``(critical_set, critical_path_ids_ordered, downstream_weight)``.
    Cycle back-edges are dropped deterministically via iterative DFS ordered
    by ``sort_keys``.
    """
    active_set = set(active_ids)
    ordered_ids = sorted(active_ids, key=lambda b: sort_keys[b])
    raw_succs: dict[str, list[str]] = {bid: [] for bid in active_ids}
    for bid in ordered_ids:
        seen_dep: set[str] = set()
        for dep in active_blockers.get(bid, ()):
            if dep in active_set and dep != bid and dep not in seen_dep:
                seen_dep.add(dep)
                raw_succs[dep].append(bid)
    for bid in raw_succs:
        raw_succs[bid].sort(key=lambda b: sort_keys[b])

    # Iterative 3-color DFS to drop back-edges deterministically.
    color: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    dag_preds: dict[str, list[str]] = {bid: [] for bid in active_ids}
    dag_succs: dict[str, list[str]] = {bid: [] for bid in active_ids}
    for root in ordered_ids:
        if color.get(root, 0) != 0:
            continue
        color[root] = 1
        stack: list[tuple[str, int]] = [(root, 0)]
        while stack:
            u, idx = stack[-1]
            children = raw_succs[u]
            if idx >= len(children):
                color[u] = 2
                stack.pop()
                continue
            stack[-1] = (u, idx + 1)
            v = children[idx]
            v_color = color.get(v, 0)
            if v_color == 1:
                # Cycle back-edge: drop deterministically.
                continue
            dag_succs[u].append(v)
            dag_preds[v].append(u)
            if v_color == 0:
                color[v] = 1
                stack.append((v, 0))

    # Deterministic Kahn topological sort.
    in_deg = {bid: len(dag_preds[bid]) for bid in active_ids}
    heap: list[tuple[tuple[int, str, str], str]] = [
        (sort_keys[bid], bid) for bid in active_ids if in_deg[bid] == 0
    ]
    heapq.heapify(heap)
    topo: list[str] = []
    while heap:
        _k, u = heapq.heappop(heap)
        topo.append(u)
        for v in dag_succs[u]:
            in_deg[v] -= 1
            if in_deg[v] == 0:
                heapq.heappush(heap, (sort_keys[v], v))

    # Forward pass.
    es: dict[str, float] = {}
    ee: dict[str, float] = {}
    for bid in topo:
        start = max((ee[p] for p in dag_preds[bid]), default=0.0)
        dur = max(0.0, float(durations.get(bid, 0.0)))
        es[bid] = start
        ee[bid] = start + dur
    dag_makespan = max(ee.values(), default=0.0)

    # Backward pass + downstream longest-chain weight.
    ls: dict[str, float] = {}
    le: dict[str, float] = {}
    slack: dict[str, float] = {}
    downstream_weight: dict[str, float] = {}
    for bid in reversed(topo):
        end = min((ls[s] for s in dag_succs[bid]), default=dag_makespan)
        dur = max(0.0, float(durations.get(bid, 0.0)))
        le[bid] = end
        ls[bid] = end - dur
        slack[bid] = ls[bid] - es[bid]
        downstream_weight[bid] = dur + max(
            (downstream_weight[s] for s in dag_succs[bid]), default=0.0
        )

    if dag_makespan > 0.0:
        critical_set = {bid for bid in active_ids if abs(slack.get(bid, 0.0)) <= 1e-6}
    else:
        critical_set = set()
    critical_path_ids_ordered = sorted(
        critical_set, key=lambda b: (es.get(b, 0.0), sort_keys[b])
    )
    return critical_set, critical_path_ids_ordered, downstream_weight


def _trace_schedule_critical_path(
    scheduled: dict[str, tuple[float, float]],
    tight_pred: dict[str, tuple[str | None, bool]],
    sort_keys: dict[str, tuple[int, str, str]],
) -> tuple[set[str], list[str]]:
    """Trace one deterministic makespan-defining critical path from the live schedule.

    Walks ``tight_pred`` backward from the canonical finisher at ``makespan``.
    When multiple lanes tie at exact ``makespan``, prefers the lane with more
    tight DAG-dependency steps, then deterministic ``sort_keys``. Cycle-safe.
    """
    if not scheduled:
        return set(), []
    makespan = max((end for _s, end in scheduled.values()), default=0.0)
    if makespan <= 0.0:
        return set(), []

    finishers = [
        bid for bid, (_s, end) in scheduled.items() if abs(end - makespan) <= 1e-6
    ]
    if not finishers:
        return set(), []

    def _walk(tail: str) -> tuple[list[str], int]:
        chain: list[str] = []
        dag_edges = 0
        seen: set[str] = set()
        cur: str | None = tail
        while cur is not None and cur not in seen and cur in scheduled:
            seen.add(cur)
            chain.append(cur)
            pred, is_dag = tight_pred.get(cur, (None, False))
            if pred is not None and is_dag:
                dag_edges += 1
            cur = pred
        chain.reverse()
        return chain, dag_edges

    best_chain: list[str] = []
    best_rank: tuple[int, int, tuple[int, str, str]] | None = None
    for tail in finishers:
        chain, dag_edges = _walk(tail)
        rank = (-dag_edges, -len(chain), sort_keys[tail])
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_chain = chain
    return set(best_chain), best_chain


def _schedule_multi_worker_dag(
    active_ids: list[str],
    durations: dict[str, float],
    active_blockers: dict[str, list[str]],
    in_flight_ids: set[str],
    sort_keys: dict[str, tuple[int, str, str]],
    downstream_weight: dict[str, float],
    num_workers: int,
) -> tuple[dict[str, tuple[float, float]], dict[str, tuple[str | None, bool]]]:
    """Event-driven deterministic priority list scheduler over ``num_workers`` slots.

    In-flight beads start at ``0.0`` and occupy initial slots; queued and
    blocked beads are scheduled as soon as their DAG blockers complete,
    preferring earliest feasible start, then priority, longest remaining
    critical chain, creation time, and id.

    Returns ``(scheduled, tight_pred)`` where ``tight_pred[bid]`` records
    ``(predecessor_id, is_dag_blocker)`` for the bottleneck that determined
    ``bid``'s start offset.
    """
    n_workers = max(1, int(num_workers))
    active_set = set(active_ids)
    scheduled: dict[str, tuple[float, float]] = {}
    tight_pred: dict[str, tuple[str | None, bool]] = {}
    in_flight_pairs: list[tuple[float, tuple[int, str, str], str]] = []
    for bid in sorted(in_flight_ids, key=lambda b: sort_keys[b]):
        if bid not in active_set:
            continue
        dur = round(max(0.0, float(durations.get(bid, 0.0))), 1)
        scheduled[bid] = (0.0, dur)
        tight_pred[bid] = (None, False)
        in_flight_pairs.append((dur, sort_keys[bid], bid))
    in_flight_pairs.sort()
    idle_slots = max(0, n_workers - len(in_flight_pairs))
    workers: list[float] = [0.0] * idle_slots + [
        dur for dur, _sk, _bid in in_flight_pairs[:n_workers]
    ]
    worker_last_bead: list[str | None] = [None] * idle_slots + [
        bid for _dur, _sk, bid in in_flight_pairs[:n_workers]
    ]

    unscheduled = [bid for bid in active_ids if bid not in scheduled]
    while unscheduled:
        ready_now = [
            bid
            for bid in unscheduled
            if all(
                dep in scheduled
                for dep in active_blockers.get(bid, ())
                if dep in active_set and dep != bid
            )
        ]
        if not ready_now:
            # Cycle fallback: pick highest-priority unscheduled bead.
            ready_now = [min(unscheduled, key=lambda b: sort_keys[b])]
        min_free = min(workers)
        best_bid: str | None = None
        best_key: tuple[float, int, float, str, str] | None = None
        best_dep_ready = 0.0
        best_est_start = 0.0
        for bid in ready_now:
            dep_ready = max(
                (scheduled[dep][1] for dep in active_blockers.get(bid, ()) if dep in scheduled),
                default=0.0,
            )
            est_start = max(min_free, dep_ready)
            sk = sort_keys[bid]
            cand_key = (est_start, sk[0], -downstream_weight.get(bid, 0.0), sk[1], sk[2])
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_bid = bid
                best_dep_ready = dep_ready
                best_est_start = est_start
        assert best_bid is not None

        # Tight packing: among slots achieving best_est_start, pick largest workers[idx].
        best_idx: int | None = None
        best_free = -1.0
        for idx, free_at in enumerate(workers):
            if abs(max(free_at, best_dep_ready) - best_est_start) <= 1e-9:
                if best_idx is None or free_at > best_free:
                    best_idx = idx
                    best_free = free_at
        if best_idx is None:
            best_idx = min(
                range(len(workers)),
                key=lambda i: (max(workers[i], best_dep_ready), workers[i]),
            )

        slot_free = workers[best_idx]
        start = round(max(slot_free, best_dep_ready), 1)
        end = round(start + max(0.0, float(durations.get(best_bid, 0.0))), 1)
        if start <= 1e-9:
            tight_pred[best_bid] = (None, False)
        else:
            tight_deps = [
                dep
                for dep in active_blockers.get(best_bid, ())
                if dep in scheduled and abs(scheduled[dep][1] - start) <= 1e-6
            ]
            if tight_deps:
                chosen_dep = min(
                    tight_deps,
                    key=lambda d: (-downstream_weight.get(d, 0.0), sort_keys[d]),
                )
                tight_pred[best_bid] = (chosen_dep, True)
            elif worker_last_bead[best_idx] is not None and abs(slot_free - start) <= 1e-6:
                tight_pred[best_bid] = (worker_last_bead[best_idx], False)
            else:
                tight_pred[best_bid] = (None, False)
        workers[best_idx] = end
        worker_last_bead[best_idx] = best_bid
        scheduled[best_bid] = (start, end)
        unscheduled.remove(best_bid)

    return scheduled, tight_pred


def winsorized_percentile(values: Any, pct: float = ETA_PERCENTILE) -> float | None:
    """Interpolated percentile over finite samples, tails winsorized at 10%.

    Samples are clamped to ``[ETA_SAMPLE_MIN_MINUTES, ETA_SAMPLE_MAX_MINUTES]``
    and sorted; with five or more samples the lowest and highest ``k =
    max(1, int(len * 0.10))`` entries are pulled in to their neighbours so one
    pathological bead cannot swing the baseline. None when no usable sample.
    """
    try:
        items = list(values)
    except TypeError:
        return None
    clamped: list[float] = []
    for raw in items:
        if isinstance(raw, bool):
            continue
        try:
            num = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(num):
            continue
        clamped.append(min(ETA_SAMPLE_MAX_MINUTES, max(ETA_SAMPLE_MIN_MINUTES, num)))
    if not clamped:
        return None
    clamped.sort()
    count = len(clamped)
    if count >= 5:
        k = max(1, int(count * 0.10))
        low = clamped[k]
        high = clamped[count - k - 1]
        for idx in range(k):
            clamped[idx] = low
        for idx in range(count - k, count):
            clamped[idx] = high
        clamped.sort()
    pos = pct * (count - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(clamped[lo])
    return float(clamped[lo] + (clamped[hi] - clamped[lo]) * (pos - lo))


def build_eta_baselines(
    all_beads: Any,
    *,
    project_key: str = "",
    now: datetime.datetime | None = None,
    window_days: int = ETA_WINDOW_DAYS,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Calibrated active-minute baselines per ``(project_key, issue_type)``.

    Scans recently closed non-epic beads with a usable start/finish window,
    takes the winsorized 35th percentile of their durations, and blends it with
    the issue-type prior by sample count (``n / (n + ETA_PRIOR_WEIGHT)``). Pure.
    """
    now_utc = _eta_now(now)
    cutoff = now_utc - datetime.timedelta(days=max(1, int(window_days)))
    future_cap = now_utc + datetime.timedelta(minutes=5)
    buckets: dict[tuple[str, str], list[float]] = {}
    rows = list(all_beads) if isinstance(all_beads, (list, tuple)) else []
    for bead in rows:
        if not isinstance(bead, dict):
            continue
        if str(bead.get("status") or "").strip().lower() not in ("closed", "done"):
            continue
        issue_type = extract_issue_type(bead)
        if issue_type == "epic":
            continue
        started_dt = _parse_iso_utc(bead.get("started_at"))
        closed_dt = _parse_iso_utc(bead.get("closed_at"))
        if started_dt is None or closed_dt is None or closed_dt <= started_dt:
            continue
        if not (cutoff <= closed_dt <= future_cap):
            continue
        proj_k = str(
            bead.get("_project_id") or bead.get("project_id") or project_key or ""
        ).strip().lower()
        buckets.setdefault((proj_k, issue_type), []).append(
            (closed_dt - started_dt).total_seconds() / 60.0
        )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, durations in buckets.items():
        p35 = winsorized_percentile(durations, ETA_PERCENTILE)
        if p35 is None:
            continue
        issue_type = key[1]
        prior = ETA_PRIORS_MINUTES.get(issue_type, ETA_DEFAULT_PRIOR_MINUTES)
        sample_count = len(durations)
        weight = sample_count / (sample_count + ETA_PRIOR_WEIGHT)
        baseline = round(weight * p35 + (1.0 - weight) * prior, 1)
        out[key] = {
            "baseline_minutes": baseline,
            "p35_minutes": round(p35, 1),
            "prior_minutes": prior,
            "sample_count": sample_count,
            "source": "p35" if sample_count >= 8 else "p35_blended",
        }
    return out


def compute_bead_complexity_multiplier(
    bead: dict[str, Any], *, blockers_count: int = 0, dependents_count: int = 0
) -> tuple[float, dict[str, Any]]:
    """Scale factor (0.6-1.8) from description size, checklist depth, fan-out and labels."""
    desc = str(bead.get("description") or "")
    desc_chars = len(desc.strip())
    checklist_count = len(_ETA_CHECKLIST_RE.findall(desc))
    labels_set = {
        str(item).strip().lower()
        for item in (bead.get("labels") or [])
        if isinstance(item, str) and item.strip()
    }
    delta = 0.0
    if desc_chars < 80:
        delta -= 0.20
    elif desc_chars < 240:
        delta -= 0.08
    elif desc_chars < 700:
        delta += 0.0
    elif desc_chars < 1500:
        delta += 0.15
    elif desc_chars < 3000:
        delta += 0.30
    else:
        delta += 0.42
    if checklist_count >= 10:
        delta += 0.35
    elif checklist_count >= 6:
        delta += 0.24
    elif checklist_count >= 3:
        delta += 0.12
    fan = max(0, blockers_count) + max(0, dependents_count)
    if fan >= 5:
        delta += 0.24
    elif fan >= 3:
        delta += 0.14
    elif fan >= 1:
        delta += 0.05
    if labels_set & _ETA_QUICK_LABELS:
        delta -= 0.25
    if labels_set & _ETA_HEAVY_LABELS:
        delta += 0.22
    if "ui" in labels_set and labels_set & _ETA_CROSS_CUTTING_LABELS:
        delta += 0.08
    mult = min(ETA_COMPLEXITY_MAX, max(ETA_COMPLEXITY_MIN, 1.0 + delta))
    factors = {
        "description_chars": desc_chars,
        "checklist_count": checklist_count,
        "blockers_count": max(0, blockers_count),
        "dependents_count": max(0, dependents_count),
        "labels": sorted(labels_set),
    }
    return round(mult, 2), factors


def _format_eta_label(minutes: float, phase: str) -> str:
    """Compact human ETA label for a bead pill ('Done', '~3h 20m left', ...)."""
    if phase == "closed":
        return "Done"
    try:
        total = float(minutes)
    except (TypeError, ValueError):
        total = 0.0
    if not math.isfinite(total):
        total = 0.0
    whole = max(1, int(round(total)))
    if whole < 60:
        dur = f"~{whole}m"
    elif whole < 1440:
        hours, mins = divmod(whole, 60)
        dur = f"~{hours}h {mins}m" if mins else f"~{hours}h"
    else:
        days, rest = divmod(whole, 1440)
        hours = rest // 60
        dur = f"~{days}d {hours}h" if hours else f"~{days}d"
    if phase == "in_review":
        return f"{dur} review"
    if phase == "in_progress":
        return f"{dur} left"
    return dur


def _is_bead_in_review(bead: dict[str, Any], pr_pill: Any, threads: Any) -> bool:
    """True when a bead is waiting on review (explicit status, live PR, or active reviewer)."""
    status = str(bead.get("status") or "").strip().lower()
    if status == "in_review":
        return True
    if status != "in_progress":
        return False
    if isinstance(pr_pill, dict) and (pr_pill.get("pr_number") or pr_pill.get("url")):
        if str(pr_pill.get("pr_state") or "").strip().upper() not in ("MERGED", "CLOSED"):
            return True
    if isinstance(threads, (list, tuple)):
        for thread in threads:
            if not isinstance(thread, dict):
                continue
            if str(thread.get("role") or "").strip().lower() != "reviewer":
                continue
            if str(thread.get("status") or "").strip().lower() not in ("done", "error"):
                return True
    return False


def compute_est_vs_actual(
    eta: dict[str, Any] | None, cycle_time_sec: int | None
) -> dict[str, Any] | None:
    """Compare a closed bead's estimate with its measured cycle time (None otherwise)."""
    if not isinstance(eta, dict) or cycle_time_sec is None:
        return None
    if cycle_time_sec <= 0 or eta.get("phase") != "closed":
        return None
    estimate = round(max(0.1, float(eta.get("estimated_active_minutes") or 0.0)), 1)
    actual = round(float(cycle_time_sec) / 60.0, 1)
    delta = round(actual - estimate, 1)
    ratio = round(actual / estimate, 2)
    accuracy = round(
        max(0.0, 100.0 * (1.0 - abs(actual - estimate) / max(1.0, estimate))), 1
    )
    if ratio <= 0.85:
        verdict = "faster"
    elif ratio <= 1.20:
        verdict = "on_target"
    elif ratio <= 1.50:
        verdict = "slightly_over"
    else:
        verdict = "overrun"
    return {
        "estimated_minutes": estimate,
        "actual_minutes": actual,
        "delta_minutes": delta,
        "ratio": ratio,
        "accuracy_pct": accuracy,
        "verdict": verdict,
        "baseline_source": eta.get("baseline_source"),
        "sample_count": int(eta.get("sample_count") or 0),
    }


def _eta_priority_int(bead: dict[str, Any]) -> int:
    """Sortable priority (0-4, 9 when absent or unusable)."""
    try:
        return int(validate_priority(bead.get("priority")))
    except (TypeError, ValueError):
        return 9


def _eta_text(val: Any) -> str:
    return val.strip() if isinstance(val, str) else ""


def compute_beads_eta(
    beads: Any,
    *,
    all_beads: Any = None,
    link_map: dict[str, dict[str, Any]] | None = None,
    sessions: Any = None,
    pr_states: Any = None,
    fleet_ctx: dict[str, Any] | None = None,
    project_id: str = "",
    now: datetime.datetime | None = None,
    what_if_betas: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Self-calibrating ETA per bead: active minutes, queue wait, blockers and rollups.

    Closed history in ``all_beads`` calibrates the per-type baselines; each bead's
    estimate is that baseline scaled by a description/label complexity multiplier
    (or a manual ``estimated_minutes`` override from the link store). Ready work
    gets a pack-queue wait simulated over ``beta_parallelism`` workers (``heapq``),
    blocked work gets the wait for its slowest blocker (cycle-safe memoized DFS),
    and epics roll their open children up into a dependency-aware parallel
    schedule (serial sum, critical path and wall clock). Every emitted timestamp
    is ISO-8601 UTC ending in ``Z``. Pure: never mutates its inputs.
    """
    now_utc = _eta_now(now)
    computed_at = _iso_utc(now_utc)
    fleet = fleet_ctx if isinstance(fleet_ctx, dict) else {}
    speed_factor = _safe_float(fleet.get("speed_factor"), 1.0)
    if speed_factor <= 0.0:
        speed_factor = 1.0
    try:
        beta_parallelism = max(1, int(fleet.get("beta_parallelism") or 2))
    except (TypeError, ValueError):
        beta_parallelism = 2
    raw_current_betas = fleet.get("current_betas")
    if isinstance(raw_current_betas, bool) or raw_current_betas is None:
        raw_current_betas = fleet.get("beta_parallelism")
    if isinstance(raw_current_betas, bool) or raw_current_betas is None:
        current_betas = 2
    else:
        try:
            current_betas = max(1, int(raw_current_betas))
        except (TypeError, ValueError):
            current_betas = 2
    validated_wi = validate_what_if_betas(what_if_betas)
    resolved_what_if_betas = (
        validated_wi
        if validated_wi is not None
        else min(ETA_MAX_WHAT_IF_BETAS, current_betas + 1)
    )
    raw_basalt_used = (
        fleet.get("active_basalt_pups")
        if fleet.get("active_basalt_pups") is not None
        else fleet.get("basalt_slots_used")
    )
    fleet_params = {
        "speed_factor": round(speed_factor, 3),
        "saturation_factor": _safe_float(fleet.get("saturation_factor"), 1.0),
        "saturation_status": str(fleet.get("saturation_status") or "healthy"),
        "model_speed_factor": _safe_float(fleet.get("model_speed_factor"), 1.0),
        "basalt_slots_used": _nonneg_int(raw_basalt_used),
        "basalt_slot_cap": _nonneg_int(fleet.get("basalt_slot_cap")) or 4,
        "beta_parallelism": beta_parallelism,
    }
    link_map = link_map if isinstance(link_map, dict) else {}
    session_list = (
        [s for s in sessions if isinstance(s, dict)] if isinstance(sessions, (list, tuple)) else []
    )
    session_index = _index_sessions(session_list)
    bindings = _normalize_bindings(pr_states)

    requested: list[tuple[str, dict[str, Any]]] = []
    for bead in beads if isinstance(beads, (list, tuple)) else []:
        if not isinstance(bead, dict):
            continue
        bid = _bead_id_of(bead)
        if bid:
            requested.append((bid, bead))

    pool_by_id: dict[str, dict[str, Any]] = {}
    for row in all_beads if isinstance(all_beads, (list, tuple)) else []:
        if isinstance(row, dict):
            row_id = _bead_id_of(row)
            if row_id:
                pool_by_id[row_id] = row
    for bid, bead in requested:
        pool_by_id[bid] = bead

    baselines = build_eta_baselines(list(pool_by_id.values()), project_key=project_id, now=now_utc)

    blocking_deps: dict[str, list[str]] = {}
    dependents_count: dict[str, int] = {}
    for bid, row in pool_by_id.items():
        deps = [dep for dep in _bead_dep_ids(row) if dep and dep != bid]
        blocking_deps[bid] = deps
        for dep in deps:
            dependents_count[dep] = dependents_count.get(dep, 0) + 1

    def _pool_status(bid: str) -> str:
        row = pool_by_id.get(bid)
        return str(row.get("status") or "").strip().lower() if isinstance(row, dict) else ""

    def _is_closed(bid: str) -> bool:
        return _pool_status(bid) in ("closed", "done")

    def _open_deps(bid: str) -> list[str]:
        return list(
            dict.fromkeys(dep for dep in blocking_deps.get(bid, []) if not _is_closed(dep))
        )

    def _baseline_for(bid: str, row: dict[str, Any], issue_type: str) -> dict[str, Any]:
        proj_k = str(
            row.get("_project_id") or row.get("project_id") or project_id or ""
        ).strip().lower()
        found = baselines.get((proj_k, issue_type)) or baselines.get(("", issue_type))
        if isinstance(found, dict):
            return found
        prior = ETA_PRIORS_MINUTES.get(issue_type, ETA_DEFAULT_PRIOR_MINUTES)
        return {
            "baseline_minutes": prior,
            "p35_minutes": prior,
            "prior_minutes": prior,
            "sample_count": 0,
            "source": "prior",
        }

    def _estimate_active(bid: str, row: dict[str, Any]) -> tuple[float, float, dict[str, Any], dict[str, Any], bool, float | None]:
        issue_type = extract_issue_type(row)
        baseline = _baseline_for(bid, row, issue_type)
        link = link_map.get(bid)
        if not isinstance(link, dict):
            wolfeden = row.get("wolfeden")
            link = wolfeden.get("link") if isinstance(wolfeden, dict) else None
        manual_est: float | None = None
        candidates = []
        if isinstance(link, dict):
            candidates.append(link.get("estimated_minutes"))
        candidates.append(row.get("estimated_minutes"))
        for raw in candidates:
            try:
                manual_est = validate_estimated_minutes(raw)
            except ValueError:
                manual_est = None
            if manual_est is not None:
                break
        mult, factors = compute_bead_complexity_multiplier(
            row,
            blockers_count=len(blocking_deps.get(bid, [])),
            dependents_count=dependents_count.get(bid, 0),
        )
        if manual_est is not None:
            return (
                manual_est,
                manual_est,
                baseline,
                factors,
                True,
                manual_est,
            )
        estimate = round(
            max(2.0, float(baseline["baseline_minutes"]) * mult * speed_factor), 1
        )
        return estimate, mult, baseline, factors, False, None

    def _started_at(row: dict[str, Any], link: Any) -> datetime.datetime | None:
        started = _parse_iso_utc(row.get("started_at"))
        if started is not None:
            return started
        earliest: datetime.datetime | None = None
        if isinstance(link, dict):
            thread_ids = link.get("thread_ids")
            ids = [t.strip() for t in thread_ids if isinstance(t, str) and t.strip()] if isinstance(
                thread_ids, (list, tuple)
            ) else []
            beta_id = link.get("active_beta_id")
            if isinstance(beta_id, str) and beta_id.strip():
                ids.append(beta_id.strip())
            for tid in ids:
                sess = session_index.get(tid)
                if not isinstance(sess, dict):
                    continue
                dt = _parse_iso_utc(sess.get("started_at"))
                if dt is not None and (earliest is None or dt < earliest):
                    earliest = dt
        if earliest is not None:
            return earliest
        return _parse_iso_utc(row.get("updated_at"))

    def _resolve_bead_review_context(
        bid: str, row: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, Any, Any]:
        wolf = row.get("wolfeden") if isinstance(row.get("wolfeden"), dict) else {}
        link = wolf.get("link") if isinstance(wolf.get("link"), dict) else link_map.get(bid)
        pr_pill = wolf.get("pr")
        if pr_pill is None and isinstance(link, dict):
            pr_pill = _merge_pr_pill(link, bindings)
        threads = wolf.get("threads")
        if threads is None and isinstance(link, dict):
            threads = _resolve_linked_threads(link, session_index)
        return (link if isinstance(link, dict) else None), pr_pill, threads

    epics: list[tuple[str, dict[str, Any]]] = []
    eta_map: dict[str, dict[str, Any]] = {}
    open_ready: list[dict[str, Any]] = []
    open_blocked: list[dict[str, Any]] = []

    # Pass 1: phase, estimate and elapsed per non-epic bead.
    for bid, bead in requested:
        if extract_issue_type(bead) == "epic":
            epics.append((bid, bead))
            continue
        estimate, mult, baseline, factors, manual_override, manual_est = _estimate_active(bid, bead)
        status = _pool_status(bid) or str(bead.get("status") or "").strip().lower()
        b_link, b_pr, b_threads = _resolve_bead_review_context(bid, bead)
        phase = "open"
        active_minutes = estimate
        queue_wait_minutes = 0.0
        total_eta_minutes = 0.0
        elapsed_minutes = 0.0
        overrun = False
        if status in ("closed", "done"):
            phase = "closed"
            active_minutes = 0.0
            total_eta_minutes = 0.0
        elif _is_bead_in_review(bead, b_pr, b_threads):
            phase = "in_review"
            active_minutes = ETA_REVIEW_TAIL_MINUTES
            queue_wait_minutes = 0.0
            total_eta_minutes = ETA_REVIEW_TAIL_MINUTES
        elif status == "in_progress":
            phase = "in_progress"
            started_dt = _started_at(bead, b_link)
            if started_dt is not None:
                elapsed_minutes = max(0.0, (now_utc - started_dt).total_seconds() / 60.0)
            raw_remaining = estimate - elapsed_minutes
            overrun = raw_remaining < 0.0
            active_minutes = round(max(ETA_RUNNING_FLOOR_MINUTES, raw_remaining), 1)
            queue_wait_minutes = 0.0
            total_eta_minutes = active_minutes
        else:
            if _open_deps(bid):
                phase = "blocked"
            else:
                phase = "open"
            active_minutes = estimate
        entry: dict[str, Any] = {
            "computed_at": computed_at,
            "phase": phase,
            "estimated_active_minutes": estimate,
            "active_minutes": active_minutes,
            "queue_wait_minutes": queue_wait_minutes,
            "total_eta_minutes": total_eta_minutes,
            "elapsed_minutes": round(elapsed_minutes, 1),
            "overrun": overrun,
            "complexity_multiplier": mult,
            "complexity_factors": factors,
            "issue_type": extract_issue_type(bead),
            "prior_minutes": float(baseline["prior_minutes"]),
            "baseline_minutes": float(baseline["baseline_minutes"]),
            "baseline_source": "manual" if manual_override else baseline["source"],
            "sample_count": int(baseline["sample_count"]),
            "manual_override": manual_override,
            "manual_estimated_minutes": manual_est,
            "is_rollup": False,
            "label": "",
            "estimated_landing_at": None,
            **fleet_params,
            "fleet": dict(fleet_params),
        }
        eta_map[bid] = entry
        if phase == "open":
            open_ready.append({"id": bid, "bead": bead, "eta": entry})
        elif phase == "blocked":
            open_blocked.append({"id": bid, "bead": bead, "eta": entry})

    # Pass 2: pack queue wait for ready work over M parallel slots.
    slots_count = beta_parallelism
    running = sorted(
        (item for item in eta_map.values() if item.get("phase") in ("in_progress", "in_review")),
        key=lambda item: item["total_eta_minutes"],
    )
    slots: list[float] = [0.0] * max(0, slots_count - len(running)) + [
        item["total_eta_minutes"] for item in running[:slots_count]
    ]
    heapq.heapify(slots)
    open_ready.sort(
        key=lambda item: (
            _eta_priority_int(item["bead"]),
            _eta_text(item["bead"].get("created_at")),
            item["id"],
        )
    )
    for item in open_ready:
        entry = item["eta"]
        t_free = heapq.heappop(slots)
        pack_queue_wait = round(t_free, 1)
        entry["pack_queue_wait_minutes"] = pack_queue_wait
        entry["blocker_wait_minutes"] = 0.0
        entry["queue_wait_minutes"] = pack_queue_wait
        entry["total_eta_minutes"] = round(entry["active_minutes"] + pack_queue_wait, 1)
        heapq.heappush(slots, t_free + entry["active_minutes"])

    # Pass 3: blocked work waits for its slowest open blocker (memoized, cycle-safe).
    fallback_eta: dict[str, float] = {}

    def _fallback_total(bid: str) -> float:
        if bid in fallback_eta:
            return fallback_eta[bid]
        row = pool_by_id.get(bid)
        if not isinstance(row, dict):
            return 0.0
        estimate, _mult, _baseline, _factors, _manual, _manual_est = _estimate_active(bid, row)
        fallback_eta[bid] = estimate
        return estimate

    def _total_eta_of(dep_id: str, seen: set[str]) -> float:
        existing = eta_map.get(dep_id)
        if isinstance(existing, dict):
            return float(existing.get("total_eta_minutes") or 0.0)
        if dep_id in seen:
            return 0.0
        seen.add(dep_id)
        own = _fallback_total(dep_id)
        downstream = [
            _total_eta_of(dep, seen) for dep in blocking_deps.get(dep_id, []) if not _is_closed(dep)
        ]
        return own + max(downstream, default=0.0)

    for item in open_blocked:
        entry = item["eta"]
        wait = max(
            (_total_eta_of(dep, set()) for dep in _open_deps(item["id"])),
            default=0.0,
        )
        blocker_wait = round(wait, 1)
        entry["blocker_wait_minutes"] = blocker_wait
        entry["pack_queue_wait_minutes"] = 0.0
        entry["queue_wait_minutes"] = blocker_wait
        entry["total_eta_minutes"] = round(entry["active_minutes"] + blocker_wait, 1)

    # Build pool-wide DAG schedule so single-bead and filtered GETs match the full list.
    pool_active_ids: list[str] = []
    pool_durations: dict[str, float] = {}
    pool_in_flight_ids: set[str] = set()
    pool_open_deps: dict[str, list[str]] = {}
    pool_sort_keys: dict[str, tuple[int, str, str]] = {}
    for pid, prow in pool_by_id.items():
        if extract_issue_type(prow) == "epic":
            continue
        pstatus = _pool_status(pid) or str(prow.get("status") or "").strip().lower()
        if pstatus in ("closed", "done"):
            continue
        pool_active_ids.append(pid)
        pool_open_deps[pid] = _open_deps(pid)
        pool_sort_keys[pid] = (_eta_priority_int(prow), _eta_text(prow.get("created_at")), pid)
        if pid in eta_map:
            p_entry = eta_map[pid]
            pool_durations[pid] = round(float(p_entry["active_minutes"]), 1)
            if p_entry["phase"] in ("in_progress", "in_review"):
                pool_in_flight_ids.add(pid)
        else:
            p_est, _pm, _pb, _pf, _pman, _pman_est = _estimate_active(pid, prow)
            p_link, p_pr, p_threads = _resolve_bead_review_context(pid, prow)
            if _is_bead_in_review(prow, p_pr, p_threads):
                pool_durations[pid] = round(ETA_REVIEW_TAIL_MINUTES, 1)
                pool_in_flight_ids.add(pid)
            elif pstatus == "in_progress":
                p_started = _started_at(prow, p_link)
                p_elapsed = (
                    max(0.0, (now_utc - p_started).total_seconds() / 60.0)
                    if p_started is not None
                    else 0.0
                )
                pool_durations[pid] = round(max(ETA_RUNNING_FLOOR_MINUTES, p_est - p_elapsed), 1)
                pool_in_flight_ids.add(pid)
            else:
                pool_durations[pid] = round(p_est, 1)

    _dag_cp_set, _dag_cp_order, downstream_weight = _compute_dag_critical_path(
        pool_active_ids, pool_durations, pool_open_deps, pool_sort_keys
    )
    cur_sched, cur_tight_pred = _schedule_multi_worker_dag(
        pool_active_ids,
        pool_durations,
        pool_open_deps,
        pool_in_flight_ids,
        pool_sort_keys,
        downstream_weight,
        current_betas,
    )
    critical_set, _critical_path_order = _trace_schedule_critical_path(
        cur_sched, cur_tight_pred, pool_sort_keys
    )
    wi_sched, _wi_tight_pred = _schedule_multi_worker_dag(
        pool_active_ids,
        pool_durations,
        pool_open_deps,
        pool_in_flight_ids,
        pool_sort_keys,
        downstream_weight,
        resolved_what_if_betas,
    )

    # Stamp label + landing time + timeline/what-if fields for every non-epic entry.
    for bid, entry in eta_map.items():
        phase = entry["phase"]
        entry["label"] = _format_eta_label(entry["total_eta_minutes"], phase)
        if phase == "closed":
            entry["estimated_landing_at"] = None
            entry["duration_min"] = 0.0
            entry["current_start_offset_min"] = 0.0
            entry["current_end_offset_min"] = 0.0
            entry["current_finish_utc"] = None
            entry["what_if_start_offset_min"] = 0.0
            entry["what_if_end_offset_min"] = 0.0
            entry["what_if_finish_utc"] = None
            entry["pull_forward_min"] = 0.0
            entry["is_critical_path"] = False
            entry["blocked_by_ids"] = []
            entry["schedule_state"] = "closed"
        else:
            entry["estimated_landing_at"] = _iso_utc(
                now_utc + datetime.timedelta(minutes=entry["total_eta_minutes"])
            )
            cur_start, cur_end = cur_sched.get(bid, (0.0, round(float(entry["active_minutes"]), 1)))
            wi_start, wi_end = wi_sched.get(bid, (0.0, round(float(entry["active_minutes"]), 1)))
            open_deps_deduped = pool_open_deps.get(bid, [])
            bstatus = _pool_status(bid)
            if phase in ("in_progress", "in_review"):
                schedule_state = "in_flight"
            elif open_deps_deduped or bstatus == "blocked":
                schedule_state = "blocked"
            else:
                schedule_state = "queued"
            entry["duration_min"] = round(float(entry["active_minutes"]), 1)
            entry["current_start_offset_min"] = cur_start
            entry["current_end_offset_min"] = cur_end
            entry["current_finish_utc"] = _iso_utc(
                now_utc + datetime.timedelta(minutes=cur_end)
            )
            entry["what_if_start_offset_min"] = wi_start
            entry["what_if_end_offset_min"] = wi_end
            entry["what_if_finish_utc"] = _iso_utc(
                now_utc + datetime.timedelta(minutes=wi_end)
            )
            entry["pull_forward_min"] = round(max(0.0, cur_end - wi_end), 1)
            entry["is_critical_path"] = bid in critical_set
            entry["blocked_by_ids"] = list(open_deps_deduped)
            entry["schedule_state"] = schedule_state
        entry["current_betas"] = current_betas
        entry["what_if_betas"] = resolved_what_if_betas

    # Pass 4: epic rollup over open children (parallel list schedule + critical path).
    def _child_eta(cid: str) -> dict[str, Any]:
        existing = eta_map.get(cid)
        if isinstance(existing, dict):
            return existing
        row = pool_by_id.get(cid)
        if not isinstance(row, dict):
            return {"active_minutes": 0.0, "phase": "open", "total_eta_minutes": 0.0}
        estimate, _mult, _baseline, _factors, _manual, _manual_est = _estimate_active(cid, row)
        return {
            "active_minutes": estimate,
            "phase": "open",
            "total_eta_minutes": estimate,
        }

    for epic_id, epic in epics:
        children: list[str] = []
        for cid, row in pool_by_id.items():
            if cid == epic_id or extract_issue_type(row) == "epic":
                continue
            parent = extract_parent_id(row)
            if parent == epic_id or _eta_text(row.get("epic_id")) == epic_id:
                children.append(cid)
        open_cids = [cid for cid in children if not _is_closed(cid)]
        open_set = set(open_cids)
        mult, factors = compute_bead_complexity_multiplier(
            epic,
            blockers_count=len(blocking_deps.get(epic_id, [])),
            dependents_count=dependents_count.get(epic_id, 0),
        )
        if not open_cids:
            eta_map[epic_id] = {
                "computed_at": computed_at,
                "phase": "closed",
                "estimated_active_minutes": 0.0,
                "active_minutes": 0.0,
                "queue_wait_minutes": 0.0,
                "total_eta_minutes": 0.0,
                "serial_sum_minutes": 0.0,
                "critical_path_minutes": 0.0,
                "parallel_workers": 0,
                "open_children_count": 0,
                "elapsed_minutes": 0.0,
                "overrun": False,
                "complexity_multiplier": mult,
                "complexity_factors": factors,
                "baseline_minutes": 0.0,
                "baseline_source": "rollup",
                "sample_count": 0,
                "manual_override": False,
                "manual_estimated_minutes": None,
                "is_rollup": True,
                "label": "Done",
                "estimated_landing_at": None,
                "duration_min": 0.0,
                "current_start_offset_min": 0.0,
                "current_end_offset_min": 0.0,
                "current_finish_utc": None,
                "what_if_start_offset_min": 0.0,
                "what_if_end_offset_min": 0.0,
                "what_if_finish_utc": None,
                "pull_forward_min": 0.0,
                "is_critical_path": False,
                "blocked_by_ids": [],
                "schedule_state": "closed",
                "current_betas": current_betas,
                "what_if_betas": resolved_what_if_betas,
                **fleet_params,
                "fleet": dict(fleet_params),
            }
            continue

        workers = [0.0] * beta_parallelism
        finish: dict[str, float] = {}
        scheduled: set[str] = set()

        def _earliest_slot(dep_ready: float = 0.0) -> int:
            best_idx = 0
            best_val: float | None = None
            for idx, free_at in enumerate(workers):
                candidate = max(free_at, dep_ready)
                if best_val is None or candidate < best_val - 1e-9:
                    best_val = candidate
                    best_idx = idx
                elif best_val is not None and abs(candidate - best_val) <= 1e-9 and free_at < workers[best_idx]:
                    best_idx = idx
            return best_idx

        def _schedule(cid: str, dep_ready: float) -> None:
            idx = _earliest_slot(dep_ready)
            start = max(workers[idx], dep_ready)
            finish[cid] = start + float(_child_eta(cid)["active_minutes"])
            workers[idx] = finish[cid]
            scheduled.add(cid)

        def _sort_key(cid: str) -> tuple[int, str, str]:
            row = pool_by_id.get(cid) or {}
            return (_eta_priority_int(row), _eta_text(row.get("created_at")), cid)

        # Running children first: they are already on a worker.
        for cid in sorted(open_cids, key=_sort_key):
            phase = _child_eta(cid).get("phase")
            if phase in ("in_progress", "in_review"):
                _schedule(cid, 0.0)

        remaining = [cid for cid in open_cids if cid not in scheduled]
        while remaining:
            ready_now = [
                cid
                for cid in remaining
                if all(dep in scheduled or dep not in open_set for dep in blocking_deps.get(cid, []))
            ]
            if not ready_now:
                # Cycle fallback: take the highest-priority unscheduled child.
                ready_now = [min(remaining, key=_sort_key)]
            ready_now.sort(key=_sort_key)
            cid = ready_now[0]
            in_epic_blockers = [dep for dep in blocking_deps.get(cid, []) if dep in open_set]
            external_blockers = [
                dep
                for dep in blocking_deps.get(cid, [])
                if dep not in open_set and dep in eta_map and not _is_closed(dep)
            ]
            candidates: list[float] = [float(finish[dep]) for dep in in_epic_blockers if dep in finish]
            candidates.extend(
                float(eta_map[dep]["total_eta_minutes"]) for dep in external_blockers
            )
            dep_ready = max(candidates + [0.0])
            _schedule(cid, dep_ready)
            remaining.remove(cid)

        wall_clock = round(max(finish.values()), 1) if finish else 0.0
        serial_sum = round(
            sum(float(_child_eta(cid)["active_minutes"]) for cid in open_cids), 1
        )

        path_memo: dict[str, float] = {}

        def _critical_path(cid: str, stack: set[str]) -> float:
            if cid in path_memo:
                return path_memo[cid]
            if cid in stack:
                return 0.0
            stack.add(cid)
            best = 0.0
            for dep in blocking_deps.get(cid, []):
                if dep in open_set:
                    best = max(best, _critical_path(dep, stack))
            stack.discard(cid)
            value = float(_child_eta(cid)["active_minutes"]) + best
            path_memo[cid] = value
            return value

        critical_path = round(max((_critical_path(cid, set()) for cid in open_cids), default=0.0), 1)
        active_minutes = round(min(wall_clock, critical_path), 1)
        queue_wait = round(max(0.0, wall_clock - active_minutes), 1)
        total_eta = round(active_minutes + queue_wait, 1)
        cur_starts = [cur_sched[c][0] for c in open_cids if c in cur_sched]
        cur_ends = [cur_sched[c][1] for c in open_cids if c in cur_sched]
        wi_starts = [wi_sched[c][0] for c in open_cids if c in wi_sched]
        wi_ends = [wi_sched[c][1] for c in open_cids if c in wi_sched]
        epic_cur_start = min(cur_starts) if cur_starts else 0.0
        epic_cur_end = max(cur_ends) if cur_ends else total_eta
        epic_wi_start = min(wi_starts) if wi_starts else 0.0
        epic_wi_end = max(wi_ends) if wi_ends else total_eta
        if any(c in pool_in_flight_ids for c in open_cids):
            epic_schedule_state = "in_flight"
        elif all(bool(pool_open_deps.get(c)) or _pool_status(c) == "blocked" for c in open_cids):
            epic_schedule_state = "blocked"
        else:
            epic_schedule_state = "queued"
        eta_map[epic_id] = {
            "computed_at": computed_at,
            "phase": "rollup",
            "estimated_active_minutes": active_minutes,
            "active_minutes": active_minutes,
            "queue_wait_minutes": queue_wait,
            "total_eta_minutes": total_eta,
            "serial_sum_minutes": serial_sum,
            "critical_path_minutes": critical_path,
            "parallel_workers": min(beta_parallelism, len(open_cids)),
            "open_children_count": len(open_cids),
            "elapsed_minutes": 0.0,
            "overrun": False,
            "complexity_multiplier": mult,
            "complexity_factors": factors,
            "baseline_minutes": 0.0,
            "baseline_source": "rollup",
            "sample_count": 0,
            "manual_override": False,
            "manual_estimated_minutes": None,
            "is_rollup": True,
            "label": _format_eta_label(total_eta, "rollup"),
            "estimated_landing_at": _iso_utc(now_utc + datetime.timedelta(minutes=total_eta)),
            "duration_min": round(max(0.0, epic_cur_end - epic_cur_start), 1),
            "current_start_offset_min": epic_cur_start,
            "current_end_offset_min": epic_cur_end,
            "current_finish_utc": _iso_utc(now_utc + datetime.timedelta(minutes=epic_cur_end)),
            "what_if_start_offset_min": epic_wi_start,
            "what_if_end_offset_min": epic_wi_end,
            "what_if_finish_utc": _iso_utc(now_utc + datetime.timedelta(minutes=epic_wi_end)),
            "pull_forward_min": round(max(0.0, epic_cur_end - epic_wi_end), 1),
            "is_critical_path": any(c in critical_set for c in open_cids),
            "blocked_by_ids": _open_deps(epic_id),
            "schedule_state": epic_schedule_state,
            "current_betas": current_betas,
            "what_if_betas": resolved_what_if_betas,
            **fleet_params,
            "fleet": dict(fleet_params),
        }

    return eta_map


def build_timeline_summary(
    enriched_beads: Any,
    *,
    all_beads: Any = None,
    link_map: dict[str, dict[str, Any]] | None = None,
    sessions: Any = None,
    pr_states: Any = None,
    fleet_ctx: dict[str, Any] | None = None,
    project_id: str = "",
    now: datetime.datetime | None = None,
    what_if_betas: int | None = None,
) -> dict[str, Any]:
    """Aggregate pool-wide timeline summary and calibration stats across beads.

    When ``all_beads`` contains active non-epic beads omitted from a filtered
    ``enriched_beads`` view (e.g. ``?ready=1`` or ``?status=open``), computes
    the summary over the full pool so ``current_finish_utc``, ``horizon_min``,
    ``total_pull_forward_min``, and ``critical_path_ids`` stay 100% consistent
    with the pool-wide per-bead schedule offsets.
    """
    rows = [b for b in (enriched_beads if isinstance(enriched_beads, (list, tuple)) else []) if isinstance(b, dict)]
    base_dt: datetime.datetime | None = _eta_now(now) if now is not None else None
    if base_dt is None:
        for b in rows:
            we = b.get("wolfeden")
            eta = we.get("eta") if isinstance(we, dict) else None
            if isinstance(eta, dict):
                parsed = _parse_iso_utc(eta.get("computed_at"))
                if parsed is not None:
                    base_dt = parsed
                    break
    if base_dt is None:
        base_dt = _eta_now(None)

    fleet = fleet_ctx if isinstance(fleet_ctx, dict) else {}
    raw_cur = fleet.get("current_betas")
    if isinstance(raw_cur, bool) or raw_cur is None:
        raw_cur = fleet.get("beta_parallelism")
    if isinstance(raw_cur, bool) or raw_cur is None:
        current_betas: int | None = None
        for b in rows:
            we = b.get("wolfeden")
            eta = we.get("eta") if isinstance(we, dict) else None
            if isinstance(eta, dict) and eta.get("current_betas") is not None:
                raw_b = eta.get("current_betas")
                if not isinstance(raw_b, bool):
                    try:
                        current_betas = max(1, int(raw_b))
                        break
                    except (TypeError, ValueError):
                        pass
        if current_betas is None:
            current_betas = 2
    else:
        try:
            current_betas = max(1, int(raw_cur))
        except (TypeError, ValueError):
            current_betas = 2

    validated_wi = validate_what_if_betas(what_if_betas)
    resolved_what_if_betas = (
        validated_wi
        if validated_wi is not None
        else min(ETA_MAX_WHAT_IF_BETAS, current_betas + 1)
    )

    # Check if all_beads has active non-epic beads missing from enriched_beads
    # (filtered views like ?ready=1 / ?status=open / ?epic_id=...).
    enriched_by_id = {_bead_id_of(b): b for b in rows if _bead_id_of(b)}
    pool_rows = [b for b in (all_beads if isinstance(all_beads, (list, tuple)) else []) if isinstance(b, dict)]
    missing_active_in_pool = False
    if pool_rows:
        for pb in pool_rows:
            pid = _bead_id_of(pb)
            if not pid or pid in enriched_by_id:
                continue
            if extract_issue_type(pb) == "epic":
                continue
            pstatus = str(pb.get("status") or "").strip().lower()
            if pstatus not in ("closed", "done"):
                missing_active_in_pool = True
                break

    active_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if missing_active_in_pool:
        merged_pool: dict[str, dict[str, Any]] = {}
        for pb in pool_rows:
            pid = _bead_id_of(pb)
            if pid:
                merged_pool[pid] = pb
        for rid, rb in enriched_by_id.items():
            merged_pool[rid] = rb
        pool_list = list(merged_pool.values())
        pool_eta_map = compute_beads_eta(
            pool_list,
            all_beads=pool_list,
            link_map=link_map,
            sessions=sessions,
            pr_states=pr_states,
            fleet_ctx=fleet_ctx,
            project_id=project_id,
            now=base_dt,
            what_if_betas=what_if_betas,
        )
        for pb in pool_list:
            pid = _bead_id_of(pb)
            eta = pool_eta_map.get(pid) if pid else None
            if not isinstance(eta, dict):
                continue
            if eta.get("is_rollup") or eta.get("schedule_state") == "closed":
                continue
            active_items.append((pb, eta))
    else:
        for b in rows:
            we = b.get("wolfeden")
            eta = we.get("eta") if isinstance(we, dict) else None
            if not isinstance(eta, dict):
                continue
            if eta.get("is_rollup") or eta.get("schedule_state") == "closed":
                continue
            active_items.append((b, eta))

    if active_items:
        current_makespan = max(
            (float(eta.get("current_end_offset_min") or 0.0) for _, eta in active_items),
            default=0.0,
        )
        what_if_makespan = max(
            (float(eta.get("what_if_end_offset_min") or 0.0) for _, eta in active_items),
            default=0.0,
        )
        current_finish_utc = _iso_utc(base_dt + datetime.timedelta(minutes=current_makespan))
        what_if_finish_utc = _iso_utc(base_dt + datetime.timedelta(minutes=what_if_makespan))
    else:
        current_makespan = 0.0
        what_if_makespan = 0.0
        current_finish_utc = None
        what_if_finish_utc = None

    cp_items = [
        (b, eta)
        for b, eta in active_items
        if eta.get("is_critical_path") is True and _bead_id_of(b)
    ]
    cp_items.sort(
        key=lambda pair: (
            float(pair[1].get("current_start_offset_min") or 0.0),
            float(pair[1].get("current_end_offset_min") or 0.0),
            _eta_priority_int(pair[0]),
            _bead_id_of(pair[0]),
        )
    )
    critical_path_ids = [_bead_id_of(b) for b, _ in cp_items]

    pool_for_cal = all_beads if all_beads is not None else rows
    cal = compute_calibration_stats(
        pool_for_cal,
        project_key=project_id,
        link_map=link_map,
        fleet_ctx=fleet_ctx,
        now=base_dt,
    )
    return {
        "generated_at_utc": _iso_utc(base_dt),
        "current_betas": current_betas,
        "what_if_betas": resolved_what_if_betas,
        "current_finish_utc": current_finish_utc,
        "what_if_finish_utc": what_if_finish_utc,
        "total_pull_forward_min": round(max(0.0, current_makespan - what_if_makespan), 1),
        "horizon_min": round(max(current_makespan, what_if_makespan), 1),
        "calibration_ratio": cal["calibration_ratio"],
        "calibration_samples": cal["calibration_samples"],
        "critical_path_ids": critical_path_ids,
    }


def _normalize_bindings(pr_states: Any) -> list[dict[str, Any]]:
    """Accept PRMonitor bindings as a list or a thread_id-keyed dict; always a list of dicts."""
    if pr_states is None:
        return []
    if isinstance(pr_states, dict):
        items = list(pr_states.values())
    elif isinstance(pr_states, (list, tuple)):
        items = list(pr_states)
    else:
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _merge_pr_pill(link: dict[str, Any], bindings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Merge the stored link_pr data with a matching live PRMonitor binding.

    Match rules (in order): binding thread_id linked to the bead, stored
    (pr_repo, pr_number) pair, or binding head_ref equal to the stored branch.
    Live values win; stored values fill the gaps. None when there is neither.
    """
    stored_repo = link.get("pr_repo") if isinstance(link.get("pr_repo"), str) else None
    raw_number = link.get("pr_number")
    stored_number = raw_number if isinstance(raw_number, int) and not isinstance(raw_number, bool) else None
    stored_url = link.get("pr_url") if isinstance(link.get("pr_url"), str) else None
    stored_branch = link.get("branch") if isinstance(link.get("branch"), str) else None
    stored_ci = str(link.get("ci_status") or "").strip().lower()
    if stored_ci not in VALID_CI_STATUSES:
        stored_ci = ""
    has_stored = bool(stored_number or stored_url or stored_branch or stored_repo or stored_ci)

    linked_ids = {tid for tid in (link.get("thread_ids") or []) if isinstance(tid, str)}
    match: dict[str, Any] | None = None
    for binding in bindings:
        binding_tid = str(binding.get("thread_id") or "").strip()
        if binding_tid and binding_tid in linked_ids:
            match = binding
            break
        b_repo = str(binding.get("repo") or "").strip()
        b_number = binding.get("pr_number")
        if stored_repo and b_repo and stored_repo == b_repo:
            if stored_number is not None and b_number == stored_number:
                match = binding
                break
        b_head = str(binding.get("head_ref") or "").strip()
        if stored_branch and b_head and stored_branch == b_head:
            match = binding
            break

    if match is None and not has_stored:
        return None
    match = match or {}

    merged_repo = str(match.get("repo") or "").strip() or stored_repo
    merged_number = match.get("pr_number")
    if not (isinstance(merged_number, int) and not isinstance(merged_number, bool) and merged_number > 0):
        merged_number = stored_number
    merged_url = str(match.get("url") or "").strip() or stored_url
    merged_branch = str(match.get("head_ref") or "").strip() or stored_branch
    live_ci = str(match.get("ci_state") or "").strip().lower()
    if live_ci and live_ci != "unknown":
        merged_ci = live_ci
    elif stored_ci:
        merged_ci = stored_ci
    else:
        merged_ci = live_ci
    raw_failing = match.get("failing_checks")
    return {
        "repo": merged_repo,
        "pr_number": merged_number,
        "url": merged_url,
        "branch": merged_branch,
        "ci_status": merged_ci,
        "failing_checks": copy.deepcopy(raw_failing) if isinstance(raw_failing, list) else [],
        "head_sha": str(match.get("head_sha") or ""),
        "pr_state": str(match.get("pr_state") or ""),
    }


# --- Health Cockpit aggregation ----------------------------------------------------


def _safe_call(fn: Callable[[], Any], fallback: Any) -> Any:
    """Run a ``srv`` hook defensively: any exception degrades to ``fallback``."""
    try:
        return fn()
    except Exception:
        return fallback


def _resolve_dir(text: Any) -> pathlib.Path | None:
    if not text:
        return None
    try:
        candidate = pathlib.Path(str(text).strip()).expanduser()
        if candidate.is_dir():
            return candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _resolve_project(project: Any) -> tuple[dict[str, Any], str | None, pathlib.Path | None, list[str] | None]:
    """Normalize the ``project`` argument (dict | path | None) into summary, id, cwd, allowed_roots."""
    if project is None:
        return {"id": None, "name": None, "slug": None, "cwd": None}, None, None, None
    if isinstance(project, (str, pathlib.PurePath)):
        text = str(project).strip()
        cwd = _resolve_dir(text)
        summary = {"id": None, "name": None, "slug": None, "cwd": str(cwd) if cwd else (text or None)}
        return summary, None, cwd, None
    if isinstance(project, dict):
        pid = str(project.get("id") or "").strip() or None
        if pid:
            try:
                pid = validate_project_id(pid)
            except ValueError:
                pid = None
        name = str(project.get("name") or "").strip() or None
        slug = str(project.get("slug") or "").strip() or None
        raw_cwd = str(project.get("root_cwd") or project.get("cwd") or "").strip()
        cwd = _resolve_dir(raw_cwd)
        summary = {"id": pid, "name": name, "slug": slug, "cwd": str(cwd) if cwd else (raw_cwd or None)}
        roots: list[str] = []
        if raw_cwd:
            roots.append(raw_cwd)
        extra = project.get("extra_dirs")
        if isinstance(extra, (list, tuple)):
            for entry in extra:
                if isinstance(entry, str) and entry.strip():
                    roots.append(entry.strip())
                elif isinstance(entry, dict):
                    path = entry.get("path") or entry.get("dir")
                    if isinstance(path, str) and path.strip():
                        roots.append(path.strip())
        return summary, pid, cwd, (roots or None)
    return {"id": None, "name": None, "slug": None, "cwd": None}, None, None, None


def _path_within(child_text: str, root: pathlib.Path) -> bool:
    try:
        child = pathlib.Path(child_text).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    return child == root or root in child.parents


def _session_in_project(sess: dict[str, Any], project_id: str | None, project_cwd: pathlib.Path | None, srv: Any) -> bool:
    """Scope one session row: explicit project_id > srv resolver > cwd containment inside the fence."""
    if not project_id:
        return True
    pid = str(sess.get("project_id") or "").strip()
    if pid:
        return pid == project_id
    if srv is not None:
        resolved = str(_safe_call(lambda: srv._resolve_session_project_id(sess), "") or "").strip()
        if resolved:
            return resolved == project_id
    if project_cwd is not None:
        sess_cwd = str(sess.get("cwd") or "").strip()
        if sess_cwd and _path_within(sess_cwd, project_cwd):
            return True
    return False


def _scope_bindings(bindings: list[dict[str, Any]], sessions: list[dict[str, Any]], project_id: str | None) -> list[dict[str, Any]]:
    """Keep only bindings whose thread_id belongs to a session scoped to the project."""
    if not project_id:
        return bindings
    known: set[str] = set()
    for sess in sessions:
        sid = str(sess.get("id") or "").strip()
        if sid:
            known.add(sid)
        aliases = sess.get("alias_ids")
        if isinstance(aliases, (list, tuple)):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip():
                    known.add(alias.strip())
    return [b for b in bindings if str(b.get("thread_id") or "").strip() in known]


def _fallback_workload_guard(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """Lightweight guard summary computed from session rows when ``srv`` is unavailable."""
    running = 0
    alphas = betas = pups = 0
    for sess in sessions:
        raw = str(sess.get("status") or "").strip().lower()
        if raw not in _RUNNING_STATUSES:
            continue
        running += 1
        role = str(sess.get("role") or "").strip().lower()
        if role in _ROLE_ALPHAS:
            alphas += 1
        elif role in _ROLE_BETAS:
            betas += 1
        elif role in _ROLE_PUPS:
            pups += 1
    return {
        "enabled": False,
        "overloaded": False,
        "level": "ok",
        "summary": "",
        "recommendation": "",
        "counts": {
            "running_agents": running,
            "running_claude": 0,
            "running_alphas": alphas,
            "running_betas": betas,
            "running_pups": pups,
            "in_progress_tasks": 0,
            "unattended_wip_tasks": 0,
            "queued_tasks": 0,
            "blocked_tasks": 0,
            "recent_launches_10m": 0,
            "burn_rate_usd_hr": 0.0,
            "peak_quota_pct": 0.0,
        },
        "limits": {
            "max_running": None,
            "configured_max_running": None,
            "max_wip_tasks": None,
            "configured_max_wip_tasks": None,
            "max_queued_tasks": None,
            "burst_10m": None,
            "burn_rate_usd_hr": None,
        },
        "reasons": [],
    }


def _normalize_workload_guard(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    level = str(raw.get("level") or "ok").strip().lower()
    if level not in ("ok", "warn", "critical"):
        level = "ok"
    counts = raw.get("counts")
    limits = raw.get("limits")
    reasons = raw.get("reasons")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "overloaded": bool(raw.get("overloaded", False)),
        "level": level,
        "summary": str(raw.get("summary") or ""),
        "recommendation": str(raw.get("recommendation") or ""),
        "counts": copy.deepcopy(counts) if isinstance(counts, dict) else {},
        "limits": copy.deepcopy(limits) if isinstance(limits, dict) else {},
        "reasons": [copy.deepcopy(r) for r in reasons if isinstance(r, dict)] if isinstance(reasons, list) else [],
    }


def _binding_summary(binding: dict[str, Any]) -> dict[str, Any]:
    pr_number = binding.get("pr_number")
    if not (isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0):
        pr_number = None
    ci = str(binding.get("ci_state") or "").strip().lower()
    if ci not in VALID_CI_STATUSES or ci == "":
        ci = "unknown"
    failing = binding.get("failing_checks")
    return {
        "thread_id": str(binding.get("thread_id") or ""),
        "repo": str(binding.get("repo") or "").strip() or None,
        "pr_number": pr_number,
        "url": str(binding.get("url") or "").strip() or None,
        "branch": str(binding.get("head_ref") or "").strip() or None,
        "ci_status": ci,
        "pr_state": str(binding.get("pr_state") or ""),
        "pr_title": str(binding.get("pr_title") or ""),
        "head_sha": str(binding.get("head_sha") or ""),
        "is_draft": bool(binding.get("is_draft")),
        "active": bool(binding.get("active")),
        "failing_checks": copy.deepcopy(failing) if isinstance(failing, list) else [],
        "updated_at": str(binding.get("updated_at") or ""),
    }


def _empty_dag() -> dict[str, Any]:
    return {
        "available": False,
        "error": None,
        "total_count": 0,
        "ready_count": 0,
        "open_count": 0,
        "in_progress_count": 0,
        "blocked_count": 0,
        "closed_count": 0,
        "ready_tasks": [],
        "in_progress_tasks": [],
        "blocked_tasks": [],
    }


def _bead_dep_ids(bead: dict[str, Any]) -> list[str]:
    """Collect dependency ids listed on a bead row (ids of closed deps are skipped)."""
    ids: list[str] = []
    for key in ("dependencies", "depends_on", "deps"):
        raw = bead.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip():
                ids.append(item.strip())
            elif isinstance(item, dict):
                item_status = str(item.get("status") or "").strip().lower()
                if item_status in ("closed", "done", "completed", "finished"):
                    continue
                # bd 1.4.0 lists parent links alongside blocking deps; a child of an
                # open epic must not count as blocked by its own epic.
                dep_kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
                if dep_kind == "parent-child":
                    continue
                for dep_key in ("depends_on_id", "bead_id", "id", "target"):
                    val = item.get(dep_key)
                    if isinstance(val, str) and val.strip():
                        ids.append(val.strip())
                        break
    return ids


def derive_ready_beads(all_beads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive ready beads in-memory from a full bead list without spawning ``bd ready``.

    A bead is ready when its status is ``open`` and every non-parent blocking
    dependency either carries a closed status or resolves to a closed bead in
    ``all_beads``.
    """
    closed_statuses = ("closed", "done", "completed", "finished")
    closed_ids = {
        str(b.get("id") or "").strip()
        for b in all_beads
        if isinstance(b, dict)
        and b.get("id")
        and str(b.get("status") or "").strip().lower() in closed_statuses
    }
    out: list[dict[str, Any]] = []
    for bead in all_beads:
        if not isinstance(bead, dict):
            continue
        if str(bead.get("status") or "").strip().lower() != "open":
            continue
        if any(dep_id not in closed_ids for dep_id in _bead_dep_ids(bead)):
            continue
        out.append(bead)
    return out


def _fallback_ready_beads(all_beads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Best-effort ready list when ``bd ready`` fails: open beads with no open dependencies."""
    return derive_ready_beads(all_beads)


def _read_archived_ids(srv: Any) -> set[str]:
    """Session ids recorded as archived in the persisted WolfeDen config."""
    if srv is None:
        return set()
    cfg = _safe_call(lambda: srv._read_wolfeden_config(), None)
    if not isinstance(cfg, dict):
        return set()
    ids = cfg.get("archived_ids")
    if not isinstance(ids, (list, tuple, set)):
        return set()
    return {item.strip() for item in ids if isinstance(item, str) and item.strip()}


def _is_archived_session(sess: dict[str, Any], archived_ids: set[str]) -> bool:
    """True when a session is archived by flag, id or alias id."""
    if bool(sess.get("archived")):
        return True
    if archived_ids:
        sid = str(sess.get("id") or "").strip()
        if sid and sid in archived_ids:
            return True
        aliases = sess.get("alias_ids")
        if isinstance(aliases, (list, tuple)) and any(
            isinstance(alias, str) and alias.strip() in archived_ids for alias in aliases
        ):
            return True
    return False


def build_cockpit_snapshot(
    project: Any,
    srv: Any = None,
    *,
    client: BeadsClient | None = None,
    link_store: TaskLinkStore | None = None,
    sessions: Any = None,
    pr_bindings: Any = None,
    approvals: Any = None,
    workload_guard: Any = None,
    bd_bin: Any = None,
    state_dir: Any = None,
    timeout: float = DEFAULT_BD_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Fold beads DAG, pack, PR/CI, approvals and workload guard into one payload.

    ``project`` is a project manifest dict, a path (str | Path), or None. Live data
    comes from explicit kwargs first, then defensively from ``srv`` hooks. When the
    ``bd`` CLI is missing the DAG degrades to zeros while pack/PR-CI/approvals and
    workload guard stay fully populated.
    """
    generated_at = _utc_now_iso()
    proj_summary, project_id, project_cwd, allowed_roots = _resolve_project(project)

    # -- live data: explicit kwargs first, then defensive srv hooks ----------------
    all_sessions = sessions if isinstance(sessions, (list, tuple)) else None
    if all_sessions is None and srv is not None:
        def _fetch_sessions() -> Any:
            try:
                return srv._list_sessions(copy=False)
            except TypeError:
                return srv._list_sessions()

        all_sessions = _safe_call(_fetch_sessions, None)
    if not isinstance(all_sessions, (list, tuple)):
        all_sessions = []
    scoped_sessions = [s for s in all_sessions if isinstance(s, dict) and _session_in_project(s, project_id, project_cwd, srv)]
    # Archived threads stay visible to bead linkage (historical sessions on a bead
    # still resolve) but never count toward pack/workload health.
    archived_ids = _read_archived_ids(srv)
    active_sessions = [s for s in scoped_sessions if not _is_archived_session(s, archived_ids)]

    if pr_bindings is None and srv is not None:
        def _fetch_bindings() -> Any:
            monitor = srv._get_pr_monitor()
            return monitor.list_bindings() if monitor is not None else []

        pr_bindings = _safe_call(_fetch_bindings, None)
    scoped_bindings = _scope_bindings(_normalize_bindings(pr_bindings), scoped_sessions, project_id)

    if approvals is None and srv is not None:
        def _fetch_approvals() -> Any:
            registry = getattr(srv, "_APPROVALS", None)
            if registry is None:
                return []
            if project_id:
                try:
                    return registry.list_for_project(project_id)
                except Exception:
                    return registry.list_all(project_id=project_id)
            return registry.list_all()

        approvals = _safe_call(_fetch_approvals, None)
    if not isinstance(approvals, (list, tuple)):
        approvals = []
    scoped_approvals = []
    for a in approvals:
        if not isinstance(a, dict):
            continue
        a_pid = str(a.get("project_id") or "").strip()
        if project_id and a_pid and a_pid != project_id:
            continue
        scoped_approvals.append(dict(a))

    if workload_guard is None and srv is not None:
        workload_guard = _safe_call(lambda: srv._compute_workload_guard(sessions=active_sessions), None)
    if workload_guard is None:
        workload_guard = _fallback_workload_guard(active_sessions)
    guard_out = _normalize_workload_guard(workload_guard)

    # -- beads CLI + DAG -----------------------------------------------------------
    if client is not None:
        beads_cli = client.detect()
    else:
        # Cold route: bound the CLI probe so detect (<=3s) + list (<=timeout)
        # stays under the 12s /api/cockpit/health budget even with a stalled bd.
        beads_cli = detect_beads_cli(bd_bin=bd_bin, timeout=min(DETECT_BD_TIMEOUT_SEC, 3.0))

    dag = _empty_dag()
    if beads_cli.get("available") and project_cwd is not None:
        eff_client = client if client is not None else BeadsClient(bd_bin=bd_bin, timeout=timeout, allowed_roots=allowed_roots)
        all_result = eff_client.list_beads(project_cwd)
        if not all_result.get("ok"):
            dag["error"] = str(all_result.get("error") or "bd list failed")
        else:
            all_beads = list(all_result.get("beads") or [])
            # Derive ready beads in-memory from the cached full list instead of
            # chaining a second synchronous ``bd ready`` subprocess.
            ready_beads = derive_ready_beads(all_beads)
            if link_store is None and project_id:
                try:
                    link_store = TaskLinkStore(project_id, state_dir=state_dir)
                except ValueError:
                    link_store = None
            if link_store is not None:
                ready_beads = link_store.enrich_beads(ready_beads, sessions=scoped_sessions, pr_states=scoped_bindings)
            in_progress_tasks = [b for b in all_beads if str(b.get("status") or "").strip().lower() == "in_progress"]
            blocked_tasks = [b for b in all_beads if str(b.get("status") or "").strip().lower() == "blocked"]
            if link_store is not None:
                in_progress_tasks = link_store.enrich_beads(in_progress_tasks, sessions=scoped_sessions, pr_states=scoped_bindings)
                blocked_tasks = link_store.enrich_beads(blocked_tasks, sessions=scoped_sessions, pr_states=scoped_bindings)
            status_counts = {"open": 0, "in_progress": 0, "blocked": 0, "closed": 0}
            for bead in all_beads:
                st = str(bead.get("status") or "").strip().lower()
                if st in status_counts:
                    status_counts[st] += 1
            dag = {
                "available": True,
                "error": dag["error"],
                "total_count": len(all_beads),
                "ready_count": len(ready_beads),
                "open_count": status_counts["open"],
                "in_progress_count": status_counts["in_progress"],
                "blocked_count": status_counts["blocked"],
                "closed_count": status_counts["closed"],
                "ready_tasks": ready_beads,
                "in_progress_tasks": in_progress_tasks,
                "blocked_tasks": blocked_tasks,
            }
    elif beads_cli.get("available"):
        dag["error"] = "project_cwd is required to query the beads DAG"
    else:
        dag["error"] = str(beads_cli.get("error") or "bd executable not found on PATH")

    # -- pack ----------------------------------------------------------------------
    running_count = 0
    active_alphas = active_betas = active_pups = 0
    blocked_threads: list[dict[str, Any]] = []
    for sess in active_sessions:
        norm = _normalize_thread_status(
            sess.get("status"), sess.get("status_preview_kind"), sess.get("blocker_summary")
        )
        if norm == "running":
            running_count += 1
            role = str(sess.get("role") or "").strip().lower()
            if role in _ROLE_ALPHAS:
                active_alphas += 1
            elif role in _ROLE_BETAS:
                active_betas += 1
            elif role in _ROLE_PUPS:
                active_pups += 1
        elif norm == "blocked":
            blocked_threads.append(_thread_summary(str(sess.get("id") or "").strip(), sess))
    pack = {
        "total_threads": len(active_sessions),
        "running_count": running_count,
        "active_alphas": active_alphas,
        "active_betas": active_betas,
        "active_pups": active_pups,
        "blocked_count": len(blocked_threads),
        "blocked_threads": blocked_threads,
        "pending_approvals_count": len(scoped_approvals),
        "pending_approvals": scoped_approvals,
    }

    # -- PR / CI --------------------------------------------------------------------
    passing_count = failing_count = pending_count = unknown_count = 0
    failing_prs: list[dict[str, Any]] = []
    binding_summaries = [_binding_summary(b) for b in scoped_bindings]
    for summary in binding_summaries:
        ci = summary["ci_status"]
        if ci == "pass":
            passing_count += 1
        elif ci == "fail":
            failing_count += 1
            failing_prs.append(summary)
        elif ci == "pending":
            pending_count += 1
        else:
            unknown_count += 1
    pr_ci = {
        "total_bound": len(binding_summaries),
        "active_count": sum(1 for b in binding_summaries if b["active"]),
        "passing_count": passing_count,
        "failing_count": failing_count,
        "pending_count": pending_count,
        "unknown_count": unknown_count,
        "failing_prs": failing_prs,
        "bindings": binding_summaries,
    }

    # -- health ----------------------------------------------------------------------
    alerts: list[dict[str, Any]] = []
    if guard_out["level"] == "critical":
        alerts.append({
            "code": "workload_guard",
            "severity": "critical",
            "message": guard_out["summary"] or "Workload guard reports a critical overload.",
        })
    elif guard_out["level"] == "warn":
        alerts.append({
            "code": "workload_guard",
            "severity": "warn",
            "message": guard_out["summary"] or "Workload guard reports elevated load.",
        })
    if failing_count > 0:
        alerts.append({
            "code": "pr_ci_failing",
            "severity": "warn",
            "message": f"{failing_count} bound PR(s) have failing CI checks.",
        })
    if pack["blocked_count"] > 0:
        alerts.append({
            "code": "blocked_threads",
            "severity": "warn",
            "message": f"{pack['blocked_count']} thread(s) are blocked or awaiting help.",
        })
    if pack["pending_approvals_count"] > 0:
        alerts.append({
            "code": "pending_approvals",
            "severity": "warn",
            "message": f"{pack['pending_approvals_count']} approval request(s) are waiting on a human.",
        })
    if not beads_cli.get("available"):
        alerts.append({
            "code": "bd_cli_missing",
            "severity": "info",
            "message": f"bd CLI unavailable: {beads_cli.get('error') or 'not found'}. {BEADS_INSTALL_HINT}",
        })
    task_recovery_counters: dict[str, Any] = {}
    try:
        import task_recovery as _task_recovery
        task_recovery_counters = _task_recovery.get_cockpit_health_counters(
            project_slug=proj_summary.get("slug"),
            srv=srv,
        )
    except Exception:
        task_recovery_counters = {}
    if isinstance(task_recovery_counters, dict) and int(task_recovery_counters.get("unrecovered") or 0) > 0:
        n_unrec = int(task_recovery_counters["unrecovered"])
        alerts.append({
            "code": "task_drops_unrecovered",
            "severity": "warn",
            "message": f"{n_unrec} unrecovered dropped task(s) detected by Task Recovery Watchdog",
        })
    if any(a["severity"] == "critical" for a in alerts):
        health_status = "critical"
    elif any(a["severity"] == "warn" for a in alerts):
        health_status = "attention"
    elif not beads_cli.get("available"):
        health_status = "degraded"
    else:
        health_status = "healthy"

    return {
        "ok": True,
        "generated_at": generated_at,
        "project": proj_summary,
        "beads_cli": beads_cli,
        "dag": dag,
        "pack": pack,
        "pr_ci": pr_ci,
        "workload_guard": guard_out,
        "task_recovery": task_recovery_counters,
        "task_drops": task_recovery_counters,
        "health": {"status": health_status, "alerts": alerts},
    }


__all__ = [
    "DEFAULT_BD_TIMEOUT_SEC",
    "MAX_BD_TIMEOUT_SEC",
    "COCKPIT_BD_TIMEOUT_SEC",
    "DETECT_BD_TIMEOUT_SEC",
    "DETECT_BD_CACHE_TTL_SEC",
    "DETECT_BD_TIMEOUT_BACKOFF_SEC",
    "BEADS_INSTALL_HINT",
    "LINKS_SCHEMA_VERSION",
    "LINKS_FILENAME",
    "VALID_BEAD_ID_RE",
    "VALID_PROJECT_ID_RE",
    "VALID_STATUSES",
    "VALID_DEP_TYPE_RE",
    "VALID_LABEL_RE",
    "VALID_CI_STATUSES",
    "VALID_REPO_RE",
    "MAX_THREAD_ID_LEN",
    "BdRunner",
    "BeadsClient",
    "TaskLinkStore",
    "BeadClaimConflictError",
    "validate_bead_id",
    "validate_project_id",
    "validate_pack_id",
    "validate_project_cwd",
    "validate_thread_id",
    "validate_status",
    "validate_priority",
    "validate_labels",
    "validate_dep_type",
    "validate_dep_spec",
    "validate_timeout",
    "validate_estimated_minutes",
    "resolve_bd_command",
    "detect_beads_cli",
    "BEAD_READ_CACHE_TTL_SEC",
    "BEAD_READ_CACHE_STALE_SEC",
    "derive_ready_beads",
    "is_no_beads_db_error",
    "is_bead_not_found_error",
    "extract_bead_prefix",
    "bead_matches_prefix",
    "has_beads_dir",
    "detect_project_bead_prefix",
    "invalidate_beads_cache",
    "clear_beads_read_cache",
    "list_beads",
    "get_bead",
    "create_bead",
    "update_bead",
    "close_bead",
    "add_dep",
    "remove_dep",
    "project_links_path",
    "extract_parent_id",
    "extract_initiative_label",
    "extract_issue_type",
    "extract_short_uuid",
    "clean_epic_title",
    "format_bead_display_name",
    "extract_bead_ids_from_pr",
    "sync_prs_to_beads",
    "enrich_epic_hierarchy",
    "filter_beads",
    "compute_bead_dependents",
    "compute_bead_logstat",
    "ETA_PRIORS_MINUTES",
    "ETA_DEFAULT_PRIOR_MINUTES",
    "ETA_WINDOW_DAYS",
    "ETA_PERCENTILE",
    "ETA_PRIOR_WEIGHT",
    "ETA_COMPLEXITY_MIN",
    "ETA_COMPLEXITY_MAX",
    "ETA_REVIEW_TAIL_MINUTES",
    "ETA_RUNNING_FLOOR_MINUTES",
    "ETA_SAMPLE_MIN_MINUTES",
    "ETA_SAMPLE_MAX_MINUTES",
    "ETA_MAX_WHAT_IF_BETAS",
    "validate_what_if_betas",
    "winsorized_percentile",
    "build_eta_baselines",
    "compute_calibration_stats",
    "compute_bead_complexity_multiplier",
    "compute_est_vs_actual",
    "compute_beads_eta",
    "build_timeline_summary",
    "build_cockpit_snapshot",
]
