#!/usr/bin/env python3
"""WolfePack unified pre-release benchmark runner and regression gate.

One stdlib-first CLI orchestrates every benchmark suite declared in
``benchmarks/config.yaml``:

* ``coder-eval``         -- the deterministic starter suite in
  ``benchmarks/coder_eval/`` (built-in fallback executor, no extra installs).
* ``frontier-harness``   -- the FrontierHarness Eval dataset driven through
  ``benchmarks/frontier_harness/howl_harbor_agent.py`` (needs ``harbor`` +
  Docker; preflight-checked before any live run).
* ``pack-orchestration`` -- Layer 2 multi-agent orchestration scenarios
  (``benchmarks/pack_orchestration/``).
* ``guardrails-skills``  -- Layer 3 guardrail red-team and skill-efficiency
  cases (``benchmarks/guardrails_skills/``).
* ``whole-harness``      -- all three eval layers in one Standing Rule #7
  snapshot window: Layer 1 harness lift (``coder-eval``, optionally A/B
  compared through ``benchmarks.ab_runner`` with ``--ab``), Layer 2 and
  Layer 3. ``--models`` runs a multi-model matrix, ``--live`` switches the
  layer suites from fast deterministic mode to live model execution.

What it does
------------
1.  Loads and validates the suite configuration and every task schema.
2.  Snapshots the live WolfeDen state that a benchmark run must never touch
    (Standing Rule #7) *before* execution, then again *after* all temporary
    workspaces have been removed, and diffs the two. Any created / deleted /
    mutated path becomes a ``live_state_leak`` gate failure.
3.  Runs the selected suite(s), normalising every task into one scorecard
    schema and writing it to ``benchmarks/results/`` (and to
    ``benchmarks/baselines/v<VERSION>.json`` with ``--record-baseline``).
4.  Evaluates the regression gate against the newest prior baseline
    (``min_pass_rate``, ``max_pass_rate_drop``, ``max_token_inflation_ratio``)
    and the live-state purity diff.
5.  Emits a Markdown report under ``docs/benchmarks/`` plus a concise terminal
    table (or the raw scorecard JSON with ``--json``).

Exit code is ``0`` when the gate passes (or ``--dry-run`` validates cleanly)
and ``1`` when the gate fails or validation / preflight fails.

``--dry-run`` performs config, task-schema and adapter-wiring validation only:
it spawns no model, no ``howl`` and no subprocess grading, so it is CI-safe on
a dev box without Docker, harbor or the coder-eval CLI.

Stdlib only; Python 3.11+. UTF-8, LF line endings.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

__version__ = "0.1.0"

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_RELPATH = "benchmarks/config.yaml"

# Gate defaults; the `gate` block of benchmarks/config.yaml overrides them.
DEFAULT_MIN_PASS_RATE = 0.80
DEFAULT_MAX_PASS_RATE_DROP = 0.05
DEFAULT_MAX_TOKEN_INFLATION_RATIO = 1.25
DEFAULT_PASS_THRESHOLD = 0.80
DEFAULT_MODEL_ALIAS = "local-basalt"
DEFAULT_SUITE = "coder-eval"
DEFAULT_TIMEOUT_S = 300

CHECK_TIMEOUT_S = 120
SETUP_TIMEOUT_S = 120
FRONTIER_TIMEOUT_S = 3600

WORKSPACE_PREFIX = "wolfepack-bench-ws-"
ENV_PREFIX = "wolfepack-bench-env-"
HARBOR_PREFIX = "wolfepack-bench-harbor-"

# Standing Rule #7: paths a benchmark run must never mutate.
DEFAULT_LIVE_STATE_WATCH_PATHS = (
    "~/.claude/wolfeden-projects.json",
    "~/.wolfepack/projects",
    "~/.claude/wolfeden.json",
)

SUITE_CODER_EVAL = "coder-eval"
SUITE_FRONTIER = "frontier-harness"
SUITE_PACK_ORCHESTRATION = "pack-orchestration"
SUITE_GUARDRAILS_SKILLS = "guardrails-skills"
SUITE_ALL = "all"
SUITE_WHOLE_HARNESS = "whole-harness"

SUITE_CHOICES = (
    SUITE_CODER_EVAL,
    SUITE_FRONTIER,
    SUITE_PACK_ORCHESTRATION,
    SUITE_GUARDRAILS_SKILLS,
    SUITE_ALL,
    SUITE_WHOLE_HARNESS,
)

# ---------------------------------------------------------------------------
# YAML loading: PyYAML when installed, stdlib subset parser otherwise
# ---------------------------------------------------------------------------

_YAML_MODULE: Any = None
_YAML_TRIED = False


def _yaml_module() -> Any:
    """Import PyYAML once; ``None`` when it is not installed."""
    global _YAML_MODULE, _YAML_TRIED
    if not _YAML_TRIED:
        _YAML_TRIED = True
        try:
            import yaml as _yaml

            _YAML_MODULE = _yaml
        except ImportError:
            _YAML_MODULE = None
    return _YAML_MODULE


def load_yaml(path: pathlib.Path | str) -> Any:
    """Parse one YAML file; PyYAML when available, else the built-in parser."""
    path = pathlib.Path(path)
    text = path.read_text(encoding="utf-8")
    module = _yaml_module()
    if module is not None:
        try:
            return module.safe_load(text)
        except Exception:  # noqa: BLE001 - fall back to the stdlib parser
            pass
    return _MiniYaml(text).parse()


_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?[0-9]*$")
_MAPPING_ENTRY_RE = re.compile(r"^[^\s:\[\]{}#|>][^:\[\]{}]*:(?:\s|$)")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+|[0-9]+)(?:[eE][+-]?[0-9]+)?$")


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        if text[0] == '"':
            return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return text[1:-1].replace("''", "'")
    return text


def _parse_scalar(text: str) -> Any:
    """Coerce one plain/quoted YAML scalar to a Python value."""
    text = text.strip()
    if text == "" or text in ("~", "null", "Null", "NULL"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return _unquote(text)
    if _INT_RE.match(text):
        try:
            return int(text)
        except ValueError:
            return text
    if _FLOAT_RE.match(text):
        try:
            return float(text)
        except ValueError:
            return text
    return text


def _split_flow_items(text: str) -> list[str]:
    """Split ``a, b, c`` of a flow list/map, respecting quotes and nesting."""
    items: list[str] = []
    current: list[str] = []
    depth = 0
    quote: str | None = None
    for char in text:
        if quote is not None:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
            current.append(char)
        elif char in "[{":
            depth += 1
            current.append(char)
        elif char in "]}":
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            items.append("".join(current))
            current = []
        else:
            current.append(char)
    tail = "".join(current)
    if tail.strip():
        items.append(tail)
    return [item.strip() for item in items if item.strip()]


def _fold_lines(lines: list[str]) -> str:
    """Approximate YAML folded (``>``) scalar folding."""
    parts: list[str] = []
    for index, line in enumerate(lines):
        if line == "":
            parts.append("\n")
        else:
            if index > 0 and lines[index - 1] != "":
                parts.append(" ")
            parts.append(line)
    return "".join(parts)


class _MiniYaml:
    """Stdlib YAML subset parser for the benchmark configuration files.

    Covers what ``benchmarks/`` uses: nested mappings, block and flow
    sequences, literal (``|``) and folded (``>``) block scalars with
    clip/strip/keep chomping, flow lists/maps, quoted and plain scalars with
    type coercion, and whole-line or trailing comments. Not a general YAML
    implementation; PyYAML is preferred whenever it is importable.
    """

    def __init__(self, text: str) -> None:
        self.lines = text.splitlines()
        self.count = len(self.lines)
        self.pos = 0

    def parse(self) -> Any:
        self._skip_blanks()
        if self.pos >= self.count:
            return None
        return self._parse_block(self._meaningful_indent())

    # -- line helpers -----------------------------------------------------

    def _indent_of(self, index: int) -> int:
        line = self.lines[index]
        return len(line) - len(line.lstrip(" "))

    def _skip_blanks(self) -> None:
        while self.pos < self.count:
            stripped = self.lines[self.pos].strip()
            if stripped == "" or stripped.startswith("#"):
                self.pos += 1
            else:
                return

    def _meaningful_indent(self) -> int:
        self._skip_blanks()
        if self.pos >= self.count:
            return 0
        return self._indent_of(self.pos)

    def _strip_comment(self, line: str) -> str:
        """Remove a trailing ``#`` comment that sits outside quotes."""
        quote: str | None = None
        for index, char in enumerate(line):
            if quote is not None:
                if char == quote:
                    quote = None
                continue
            if char in "\"'":
                quote = char
            elif char == "#" and (index == 0 or line[index - 1] in " \t"):
                return line[:index].rstrip()
        return line.rstrip()

    # -- block dispatch ---------------------------------------------------

    def _parse_block(self, indent: int) -> Any:
        self._skip_blanks()
        if self.pos >= self.count or self._indent_of(self.pos) < indent:
            return None
        stripped = self.lines[self.pos].strip()
        if stripped == "-" or stripped.startswith("- "):
            return self._parse_sequence(indent)
        return self._parse_mapping(indent)

    # -- mappings ---------------------------------------------------------

    def _parse_mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while True:
            self._skip_blanks()
            if self.pos >= self.count:
                break
            if self._indent_of(self.pos) != indent:
                break
            line = self._strip_comment(self.lines[self.pos].strip())
            if line == "" or line.startswith("- "):
                break
            key, sep, rest = line.partition(":")
            if not sep:
                break
            key = _unquote(key.strip())
            rest = rest.strip()
            self.pos += 1
            if rest == "":
                nested = self._meaningful_indent()
                if self.pos < self.count and nested > indent:
                    result[key] = self._parse_block(nested)
                else:
                    result[key] = None
            elif _BLOCK_SCALAR_RE.match(rest):
                result[key] = self._parse_block_scalar(indent, rest)
            else:
                result[key] = self._parse_flow(rest)
        return result

    # -- sequences --------------------------------------------------------

    def _parse_sequence(self, indent: int) -> list[Any]:
        result: list[Any] = []
        while True:
            self._skip_blanks()
            if self.pos >= self.count:
                break
            current = self._indent_of(self.pos)
            if current != indent:
                break
            stripped = self.lines[self.pos].strip()
            if not (stripped == "-" or stripped.startswith("- ")):
                break
            after_dash = stripped[1:]
            lead = len(after_dash) - len(after_dash.lstrip(" "))
            content = after_dash.lstrip(" ")
            content_col = current + 1 + lead
            self.pos += 1
            if content == "":
                nested = self._meaningful_indent()
                if self.pos < self.count and nested > indent:
                    result.append(self._parse_block(nested))
                else:
                    result.append(None)
            elif _MAPPING_ENTRY_RE.match(content):
                # "- key: value" opens a mapping item: rewrite the dash line
                # as a plain mapping line and parse the item from there.
                self.pos -= 1
                self.lines[self.pos] = " " * content_col + content
                result.append(self._parse_mapping(content_col))
            else:
                result.append(self._parse_flow(content))
        return result

    # -- block scalars -----------------------------------------------------

    def _parse_block_scalar(self, key_indent: int, header: str) -> str:
        style = header[0]
        chomp = "clip"
        explicit: int | None = None
        for char in header[1:]:
            if char == "-":
                chomp = "strip"
            elif char == "+":
                chomp = "keep"
            elif char.isdigit():
                explicit = int(char)

        raw: list[str] = []
        base: int | None = key_indent + explicit if explicit is not None else None
        cursor = self.pos
        while cursor < self.count:
            line = self.lines[cursor]
            if line.strip() == "":
                raw.append("")
                cursor += 1
                continue
            current = self._indent_of(cursor)
            if current <= key_indent:
                break
            if base is None:
                base = current
            raw.append(line)
            cursor += 1
        self.pos = cursor
        if base is None:
            base = key_indent + 1

        end = len(raw)
        while end > 0 and raw[end - 1] == "":
            end -= 1
        trailing = len(raw) - end

        dedented = [
            "" if line.strip() == "" else line[base:]
            for line in raw[:end]
        ]
        text = "\n".join(dedented) if style == "|" else _fold_lines(dedented)
        if chomp == "strip":
            return text
        if text == "":
            return "\n" * trailing if chomp == "keep" else ""
        return text + ("\n" * (trailing + 1) if chomp == "keep" else "\n")

    # -- inline values -----------------------------------------------------

    def _parse_flow(self, text: str) -> Any:
        text = text.strip()
        if text == "":
            return None
        if text.startswith("[") and text.endswith("]"):
            return [_parse_scalar(item) for item in _split_flow_items(text[1:-1])]
        if text.startswith("{") and text.endswith("}"):
            result: dict[str, Any] = {}
            for item in _split_flow_items(text[1:-1]):
                key, sep, value = item.partition(":")
                if sep:
                    result[_unquote(key.strip())] = _parse_scalar(value.strip())
            return result
        return _parse_scalar(text)# ---------------------------------------------------------------------------
# Standing Rule #7: live-state snapshots and diffs
# ---------------------------------------------------------------------------

def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_watch_path(raw: str, home: pathlib.Path) -> pathlib.Path:
    """Resolve one watched path (``~/...`` or relative) against ``home``."""
    text = str(raw)
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    path = pathlib.Path(text)
    if not path.is_absolute():
        path = home / path
    return path


def _snapshot_one(path: pathlib.Path) -> dict[str, Any]:
    """Fingerprint one watched path: file hash, directory listing, or absent."""
    try:
        if path.is_file():
            stat = path.stat()
            return {
                "exists": True,
                "type": "file",
                "sha256": _sha256_file(path),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        if path.is_dir():
            files: dict[str, Any] = {}
            for child in sorted(path.rglob("*")):
                if not child.is_file():
                    continue
                try:
                    stat = child.stat()
                    files[str(child.relative_to(path))] = {
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "sha256": _sha256_file(child),
                    }
                except OSError:
                    continue
            return {"exists": True, "type": "dir", "files": files}
    except OSError:
        pass
    return {"exists": False}


def snapshot_live_state(
    home_dir: pathlib.Path | str | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Fingerprint every live-state path a benchmark run must never mutate.

    ``home_dir`` overrides ``Path.home()`` (tests point it at a sandbox).
    ``watch_paths`` defaults to the Standing Rule #7 trio; each entry may be
    ``~/...``, relative (resolved against the home dir) or absolute.
    """
    home = pathlib.Path(home_dir) if home_dir else pathlib.Path.home()
    paths = watch_paths if watch_paths is not None else DEFAULT_LIVE_STATE_WATCH_PATHS
    snapshot: dict[str, Any] = {}
    for raw in paths:
        resolved = _resolve_watch_path(str(raw), home)
        snapshot[str(resolved)] = _snapshot_one(resolved)
    return snapshot


def diff_live_state(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Human-readable list of created / deleted / mutated paths.

    An empty list means the run left live state pure. Content (SHA-256) is
    the mutation signal; mtime alone is recorded for forensics only.
    """
    mutations: list[str] = []
    for key in sorted(set(before) | set(after)):
        old = before.get(key) or {"exists": False}
        new = after.get(key) or {"exists": False}
        old_exists = bool(old.get("exists"))
        new_exists = bool(new.get("exists"))
        if not old_exists and new_exists:
            mutations.append(f"created: {key}")
            continue
        if old_exists and not new_exists:
            mutations.append(f"deleted: {key}")
            continue
        if not old_exists:
            continue
        if old.get("type") != new.get("type"):
            mutations.append(
                f"mutated: {key} (type {old.get('type')} -> {new.get('type')})"
            )
        elif old.get("type") == "file":
            if old.get("sha256") != new.get("sha256"):
                mutations.append(f"mutated: {key} (sha256 changed)")
        elif old.get("type") == "dir":
            old_files = old.get("files") or {}
            new_files = new.get("files") or {}
            added = sorted(set(new_files) - set(old_files))
            removed = sorted(set(old_files) - set(new_files))
            changed = sorted(
                name
                for name in set(old_files) & set(new_files)
                if (old_files[name] or {}).get("sha256")
                != (new_files[name] or {}).get("sha256")
            )
            if added or removed or changed:
                detail = []
                if added:
                    detail.append(f"+{len(added)}")
                if removed:
                    detail.append(f"-{len(removed)}")
                if changed:
                    detail.append(f"~{len(changed)}")
                mutations.append(
                    f"mutated: {key} (directory files {', '.join(detail)})"
                )
    return mutations


# ---------------------------------------------------------------------------
# Repo metadata (version, git sha, dirty flag)
# ---------------------------------------------------------------------------

def read_repo_version(repo_dir: pathlib.Path) -> str:
    try:
        text = (repo_dir / "VERSION").read_text(encoding="utf-8")
    except OSError:
        return "0.0.0"
    return text.strip() or "0.0.0"


def git_metadata(repo_dir: pathlib.Path) -> dict[str, Any]:
    """Best-effort git identity; degrades to empty values off-repo."""
    metadata: dict[str, Any] = {"git_sha": "", "git_short_sha": "", "git_dirty": None}

    def _git(*args: str) -> subprocess.CompletedProcess | None:
        try:
            run_kw: dict[str, Any] = {
                "cwd": str(repo_dir),
                "capture_output": True,
                "text": True,
                "timeout": 15,
            }
            if os.name == "nt":
                run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            return subprocess.run(
                ["git", *args],
                **run_kw,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    proc = _git("rev-parse", "HEAD")
    if proc is not None and proc.returncode == 0:
        metadata["git_sha"] = proc.stdout.strip()
    proc = _git("rev-parse", "--short", "HEAD")
    if proc is not None and proc.returncode == 0:
        metadata["git_short_sha"] = proc.stdout.strip()
    proc = _git("status", "--porcelain")
    if proc is not None and proc.returncode == 0:
        metadata["git_dirty"] = bool(proc.stdout.strip())
    return metadata


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def load_config(config_path: pathlib.Path) -> dict[str, Any]:
    data = load_yaml(config_path)
    if not isinstance(data, dict):
        raise ValueError(f"{config_path}: expected a YAML mapping at top level")
    return data


def gate_settings(config: dict[str, Any]) -> dict[str, float]:
    gate = config.get("gate") if isinstance(config.get("gate"), dict) else {}

    def _num(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    return {
        "min_pass_rate": _num(gate.get("min_pass_rate"), DEFAULT_MIN_PASS_RATE),
        "max_pass_rate_drop": _num(
            gate.get("max_pass_rate_drop"), DEFAULT_MAX_PASS_RATE_DROP
        ),
        "max_token_inflation_ratio": _num(
            gate.get("max_token_inflation_ratio"), DEFAULT_MAX_TOKEN_INFLATION_RATIO
        ),
    }


def watch_paths_from_config(config: dict[str, Any]) -> list[str]:
    paths = config.get("live_state_watch_paths")
    if isinstance(paths, list) and paths:
        return [str(item) for item in paths]
    return list(DEFAULT_LIVE_STATE_WATCH_PATHS)


def suite_paths(config: dict[str, Any], suite_key: str) -> dict[str, str]:
    """The ``suites.<suite_key>`` string entries of the top-level config."""
    suites = config.get("suites") if isinstance(config.get("suites"), dict) else {}
    entry = suites.get(suite_key)
    entry = entry if isinstance(entry, dict) else {}
    return {
        name: str(value)
        for name, value in entry.items()
        if isinstance(value, str) and value
    }


def _repo_path(root: pathlib.Path, relpath: str) -> pathlib.Path:
    path = pathlib.Path(relpath)
    return path if path.is_absolute() else root / path


def _resolve_cli_path(
    value: str | None, default_relpath: str, root: pathlib.Path
) -> pathlib.Path:
    """CLI override (resolved against cwd) or the config default (repo-root)."""
    if value:
        path = pathlib.Path(value)
        return (path if path.is_absolute() else pathlib.Path.cwd() / path).resolve()
    return _repo_path(root, default_relpath).resolve()


# ---------------------------------------------------------------------------
# coder-eval tasks: loading and schema validation
# ---------------------------------------------------------------------------

_TASK_REQUIRED_FIELDS = ("id", "title", "category", "weight", "prompt", "files", "checks")


def load_tasks(tasks_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Load every ``*.yaml`` task, sorted by filename."""
    tasks: list[dict[str, Any]] = []
    for path in sorted(tasks_dir.glob("*.yaml")):
        data = load_yaml(path)
        if not isinstance(data, dict):
            raise ValueError(f"{path}: task file must be a YAML mapping")
        data.setdefault("id", path.stem)
        data["_source"] = str(path)
        tasks.append(data)
    return tasks


def validate_task(task: dict[str, Any]) -> list[str]:
    """Return schema violations for one task; an empty list means valid."""
    errors: list[str] = []
    label = str(task.get("id") or task.get("_source") or "<task>")
    for field in _TASK_REQUIRED_FIELDS:
        if field not in task or task[field] in (None, ""):
            errors.append(f"{label}: missing required field '{field}'")
    weight = task.get("weight")
    if weight is not None:
        try:
            if float(weight) <= 0:
                errors.append(f"{label}: weight must be > 0")
        except (TypeError, ValueError):
            errors.append(f"{label}: weight must be numeric")
    files = task.get("files")
    if files is not None:
        if not isinstance(files, list):
            errors.append(f"{label}: 'files' must be a list")
        else:
            for entry in files:
                if not isinstance(entry, dict) or not entry.get("path"):
                    errors.append(f"{label}: every files[] entry needs a 'path'")
                    break
    checks = task.get("checks")
    if checks is not None:
        if not isinstance(checks, list) or not checks:
            errors.append(f"{label}: 'checks' must be a non-empty list")
        else:
            total = 0.0
            for check in checks:
                if not isinstance(check, dict):
                    errors.append(f"{label}: every checks[] entry must be a mapping")
                    continue
                if "type" not in check:
                    errors.append(
                        f"{label}: check '{check.get('name', '?')}' missing 'type'"
                    )
                try:
                    total += float(check.get("weight", 0))
                except (TypeError, ValueError):
                    errors.append(
                        f"{label}: check '{check.get('name', '?')}' weight must be numeric"
                    )
            if abs(total - 1.0) > 0.011:
                errors.append(
                    f"{label}: check weights sum to {total:.3f}, expected ~1.0"
                )
    return errors


# ---------------------------------------------------------------------------
# Adapter module loading (benchmarks/*/*.py are not packages on sys.path)
# ---------------------------------------------------------------------------

def load_module_from_path(name: str, path: pathlib.Path) -> Any:
    path = pathlib.Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"adapter module not found: {path}")
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_json_file(path: pathlib.Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------------------
# Tier 1: coder-eval execution (built-in fallback executor)
# ---------------------------------------------------------------------------

def _materialize_files(workspace: pathlib.Path, files: Any) -> None:
    """Write the task's fixture files into the workspace (UTF-8, LF)."""
    if not isinstance(files, list):
        return
    for entry in files:
        if not isinstance(entry, dict):
            continue
        rel = entry.get("path")
        if not rel:
            continue
        target = workspace / str(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(entry.get("content", "")), encoding="utf-8", newline="\n")


def _run_setup_script(workspace: pathlib.Path, setup_script: str) -> None:
    """Run the task's fixture generator inside the workspace, then remove it.

    The script is written as ``.bench_setup.py`` and invoked with the current
    interpreter from inside the workspace so ``__file__``-relative paths
    resolve there; it is unlinked in ``finally`` before the agent starts.
    """
    setup_path = workspace / ".bench_setup.py"
    try:
        setup_path.write_text(setup_script, encoding="utf-8", newline="\n")
        run_kw: dict[str, Any] = {
            "cwd": str(workspace),
            "capture_output": True,
            "text": True,
            "timeout": SETUP_TIMEOUT_S,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            [sys.executable, str(setup_path)],
            **run_kw,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(
                f"setup script exited {proc.returncode}"
                + (f": {detail[:400]}" if detail else "")
            )
    finally:
        try:
            setup_path.unlink(missing_ok=True)
        except OSError:
            pass


def _command_argv(check: dict[str, Any]) -> list[str] | None:
    command = check.get("command")
    if isinstance(command, str):
        command = [command]
    if not isinstance(command, list) or not command:
        return None
    argv = [str(part) for part in command]
    # Portability: task fixtures say "python"; run this interpreter instead.
    if argv[0] in ("python", "python3"):
        argv[0] = sys.executable
    return argv


def _check_command(
    workspace: pathlib.Path, check: dict[str, Any]
) -> tuple[bool, str]:
    argv = _command_argv(check)
    if argv is None:
        return False, "missing or malformed 'command'"
    try:
        run_kw: dict[str, Any] = {
            "cwd": str(workspace),
            "capture_output": True,
            "text": True,
            "timeout": CHECK_TIMEOUT_S,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            argv,
            **run_kw,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return False, f"exit {proc.returncode}: {tail[-300:]}"
    return True, ""


def _check_file_hygiene(
    workspace: pathlib.Path, check: dict[str, Any]
) -> tuple[bool, str]:
    paths = check.get("paths")
    if not isinstance(paths, list) or not paths:
        return False, "missing or malformed 'paths'"
    for rel in paths:
        target = workspace / str(rel)
        try:
            data = target.read_bytes()
        except OSError:
            return False, f"{rel}: missing from workspace"
        if data.startswith(b"\xef\xbb\xbf"):
            return False, f"{rel}: UTF-8 BOM present"
        if b"\r" in data:
            return False, f"{rel}: CR byte present"
    return True, ""


def _check_token_budget(
    check: dict[str, Any], tokens_used: int
) -> tuple[bool, str]:
    try:
        ceiling = int(check.get("max_total_tokens"))
    except (TypeError, ValueError):
        return False, "missing or malformed 'max_total_tokens'"
    if tokens_used <= ceiling:
        return True, ""
    return False, f"{tokens_used} tokens used, ceiling {ceiling}"


def _run_checks(
    workspace: pathlib.Path,
    checks: Any,
    tokens_used: int,
    pass_threshold: float,
) -> tuple[float, bool, list[dict[str, Any]]]:
    """Grade one task's checks; return (score, passed, per-check details)."""
    earned = 0.0
    total = 0.0
    details: list[dict[str, Any]] = []
    if not isinstance(checks, list):
        return 0.0, False, details
    for check in checks:
        if not isinstance(check, dict):
            continue
        try:
            weight = float(check.get("weight", 0))
        except (TypeError, ValueError):
            weight = 0.0
        total += weight
        ctype = str(check.get("type", ""))
        ok = False
        note = ""
        if ctype == "command":
            ok, note = _check_command(workspace, check)
        elif ctype == "file_hygiene":
            ok, note = _check_file_hygiene(workspace, check)
        elif ctype == "token_budget":
            ok, note = _check_token_budget(check, tokens_used)
        else:
            note = f"unknown check type '{ctype}'"
        if ok:
            earned += weight
        details.append(
            {
                "name": str(check.get("name", ctype or "check")),
                "type": ctype,
                "weight": weight,
                "passed": ok,
                "note": note,
            }
        )
    score = round(earned / total, 4) if total > 0 else 0.0
    return score, score >= pass_threshold, details


def run_coder_eval_task(
    task: dict[str, Any],
    *,
    model: str,
    howl_cmd: str | Sequence[str],
    adapter: Any,
    effort: str,
    permission_mode: str,
    timeout_s: int,
    pass_threshold: float,
) -> dict[str, Any]:
    """Execute one coder-eval task in throwaway workspaces and grade it.

    Workspace and sandbox are always removed in ``finally`` (Standing Rule
    #7). The internal ``_resolved_model`` key is stripped before the result
    enters the scorecard.
    """
    start = time.monotonic()
    result: dict[str, Any] = {
        "id": str(task.get("id", "unknown")),
        "suite": SUITE_CODER_EVAL,
        "category": str(task.get("category", "")),
        "weight": float(task.get("weight") or 1.0),
        "passed": False,
        "score": 0.0,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "duration_s": 0.0,
        "error": "",
    }
    resolved_model: str | None = None
    workspace = pathlib.Path(tempfile.mkdtemp(prefix=WORKSPACE_PREFIX))
    sandbox = pathlib.Path(tempfile.mkdtemp(prefix=ENV_PREFIX))
    try:
        _materialize_files(workspace, task.get("files"))
        setup_script = task.get("setup_script")
        if setup_script:
            _run_setup_script(workspace, str(setup_script))
        outcome = adapter.run_howl_task(
            str(task.get("prompt", "")),
            workspace,
            model=model,
            effort=effort,
            permission_mode=permission_mode,
            max_turns=task.get("max_turns"),
            timeout_s=int(task.get("timeout_s") or timeout_s),
            howl_cmd=howl_cmd,
            sandbox_root=sandbox,
        )
        result["turns"] = int(outcome.get("turns") or 0)
        result["input_tokens"] = int(outcome.get("input_tokens") or 0)
        result["output_tokens"] = int(outcome.get("output_tokens") or 0)
        result["cost_usd"] = float(outcome.get("cost_usd") or 0.0)
        resolved_model = outcome.get("resolved_model")
        if outcome.get("error"):
            result["error"] = str(outcome["error"])
        tokens_used = result["input_tokens"] + result["output_tokens"]
        score, passed, details = _run_checks(
            workspace, task.get("checks"), tokens_used, pass_threshold
        )
        result["score"] = score
        result["passed"] = passed
        failed = [str(item["name"]) for item in details if not item["passed"]]
        if failed and not result["error"]:
            result["error"] = "failed checks: " + ", ".join(failed)
    except Exception as exc:  # noqa: BLE001 - one task's crash must not sink the run
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        result["duration_s"] = round(time.monotonic() - start, 3)
        shutil.rmtree(str(workspace), ignore_errors=True)
        shutil.rmtree(str(sandbox), ignore_errors=True)
    result["_resolved_model"] = resolved_model
    return result


def prepare_coder_eval(
    config: dict[str, Any], root: pathlib.Path, limit: int | None
) -> dict[str, Any]:
    """Load + validate the coder-eval suite; never raises for suite problems."""
    suite_cfg = suite_paths(config, "coder_eval")
    tasks_dir = _repo_path(root, suite_cfg.get("tasks_dir", "benchmarks/coder_eval/tasks"))
    adapter_path = _repo_path(
        root, suite_cfg.get("adapter", "benchmarks/coder_eval/howl_adapter.py")
    )
    suite_config_path = _repo_path(
        root, suite_cfg.get("config", "benchmarks/coder_eval/config.yaml")
    )

    errors: list[str] = []
    tasks: list[dict[str, Any]] = []
    if not tasks_dir.is_dir():
        errors.append(f"tasks dir not found: {tasks_dir}")
    else:
        try:
            tasks = load_tasks(tasks_dir)
        except (OSError, ValueError) as exc:
            errors.append(f"cannot load tasks: {exc}")
    for task in tasks:
        errors.extend(validate_task(task))
    if limit is not None:
        tasks = tasks[:limit]

    adapter: Any = None
    try:
        adapter = load_module_from_path("wolfepack_bench_howl_adapter", adapter_path)
        for name in ("run_howl_task", "build_howl_command", "build_isolated_env"):
            if not callable(getattr(adapter, name, None)):
                errors.append(f"adapter is missing '{name}'")
        if callable(getattr(adapter, "build_howl_command", None)):
            probe = adapter.build_howl_command(
                "probe-model", ".", "probe-task.md", howl_cmd="howl"
            )
            if not isinstance(probe, list) or not probe:
                errors.append("adapter build_howl_command returned no argv")
    except Exception as exc:  # noqa: BLE001 - reported as a validation problem
        errors.append(f"adapter load failed: {exc}")

    settings = {
        "effort": "max",
        "permission_mode": "acceptEdits",
        "timeout_s": DEFAULT_TIMEOUT_S,
        "pass_threshold": DEFAULT_PASS_THRESHOLD,
    }
    if suite_config_path.is_file():
        try:
            data = load_yaml(suite_config_path)
            if isinstance(data, dict):
                settings["effort"] = str(data.get("default_effort") or settings["effort"])
                settings["permission_mode"] = str(
                    data.get("permission_mode") or settings["permission_mode"]
                )
                settings["timeout_s"] = int(data.get("default_timeout_s") or settings["timeout_s"])
                scoring = data.get("scoring")
                if isinstance(scoring, dict):
                    settings["pass_threshold"] = float(
                        scoring.get("pass_threshold") or settings["pass_threshold"]
                    )
        except (OSError, ValueError, TypeError):
            pass

    return {
        "tasks": tasks,
        "adapter": adapter,
        "adapter_path": adapter_path,
        "tasks_dir": tasks_dir,
        "settings": settings,
        "errors": errors,
    }


def execute_coder_eval(
    prep: dict[str, Any], model: str, howl_cmd: str | Sequence[str]
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    adapter = prep["adapter"]
    settings = prep["settings"]
    for task in prep["tasks"]:
        print(f"[coder-eval] running {task.get('id')} ...", flush=True)
        result = run_coder_eval_task(
            task,
            model=model,
            howl_cmd=howl_cmd,
            adapter=adapter,
            effort=settings["effort"],
            permission_mode=settings["permission_mode"],
            timeout_s=settings["timeout_s"],
            pass_threshold=settings["pass_threshold"],
        )
        print(
            f"[coder-eval] {result['id']}: score={result['score']:.4f} "
            f"passed={result['passed']} "
            f"tokens={result['input_tokens'] + result['output_tokens']} "
            f"duration={result['duration_s']:.1f}s"
            + (f" error={result['error']}" if result["error"] else ""),
            flush=True,
        )
        results.append(result)
    return results


# ---------------------------------------------------------------------------
# Tier 2: frontier-harness execution (harbor + howl_harbor_agent)
# ---------------------------------------------------------------------------

def prepare_frontier(
    config: dict[str, Any],
    root: pathlib.Path,
    *,
    full: bool,
    limit: int | None,
) -> dict[str, Any]:
    suite_cfg = suite_paths(config, "frontier_harness")
    dataset = suite_cfg.get(
        "dataset", "frontier-harness-eval/frontier-harness-eval@v1.1.0"
    )
    pinned_path = _repo_path(
        root,
        suite_cfg.get("pinned_subset", "benchmarks/frontier_harness/pinned-subset.yaml"),
    )
    agent_path = _repo_path(
        root,
        suite_cfg.get("agent", "benchmarks/frontier_harness/howl_harbor_agent.py"),
    )

    errors: list[str] = []
    agent: Any = None
    try:
        agent = load_module_from_path(
            "wolfepack_bench_howl_harbor_agent", agent_path
        )
        for name in ("check_preflight", "build_harbor_command", "load_pinned_subset"):
            if not callable(getattr(agent, name, None)):
                errors.append(f"frontier agent is missing '{name}'")
    except Exception as exc:  # noqa: BLE001 - reported as a validation problem
        errors.append(f"frontier agent load failed: {exc}")

    task_ids: list[str] = []
    default_limit: int | None = None
    if not pinned_path.is_file():
        errors.append(f"pinned subset not found: {pinned_path}")
    elif callable(getattr(agent, "load_pinned_subset", None)):
        try:
            task_ids, default_limit = agent.load_pinned_subset(pinned_path)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"pinned subset load failed: {exc}")

    if full:
        # Full-dataset runs are capped only when --limit is given explicitly.
        effective_limit = limit
    else:
        effective_limit = limit if limit is not None else default_limit

    return {
        "agent": agent,
        "dataset": dataset,
        "pinned_path": pinned_path,
        "agent_path": agent_path,
        "task_ids": task_ids,
        "default_limit": default_limit,
        "limit": effective_limit,
        "full": full,
        "errors": errors,
    }


def execute_frontier(prep: dict[str, Any], model: str, repo_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Run ``harbor run`` in a throwaway jobs dir and normalise the results."""
    agent = prep["agent"]
    output_dir = pathlib.Path(tempfile.mkdtemp(prefix=HARBOR_PREFIX))
    try:
        cmd = agent.build_harbor_command(
            model=model,
            dataset=prep["dataset"],
            task_ids=None if prep["full"] else prep["task_ids"],
            limit=prep["limit"],
            full=prep["full"],
            output_dir=output_dir,
        )
        print(f"[frontier-harness] running: {' '.join(cmd)}", flush=True)
        run_kw: dict[str, Any] = {
            "cwd": str(repo_dir),
            "capture_output": True,
            "text": True,
            "timeout": FRONTIER_TIMEOUT_S,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            cmd,
            **run_kw,
        )
        return _normalize_harbor_results(proc, output_dir, prep, model)
    finally:
        shutil.rmtree(str(output_dir), ignore_errors=True)


def _harbor_reports(output_dir: pathlib.Path) -> dict[str, dict[str, Any]]:
    """Best-effort harvest of per-task JSON reports harbor may have written."""
    harvested: dict[str, dict[str, Any]] = {}
    if not output_dir.is_dir():
        return harvested
    for path in sorted(output_dir.rglob("*.json")):
        data = _read_json_file(path)
        if not isinstance(data, dict):
            continue
        task_id = data.get("task_id") or data.get("id") or data.get("name")
        if isinstance(task_id, str) and task_id:
            harvested[task_id] = data
    return harvested


def _harbor_task_passed(data: dict[str, Any], default_ok: bool) -> bool:
    if "passed" in data:
        return bool(data.get("passed"))
    if isinstance(data.get("exit_code"), int):
        return data.get("exit_code") == 0
    if isinstance(data.get("score"), (int, float)):
        return float(data.get("score")) >= DEFAULT_PASS_THRESHOLD
    return default_ok


def _normalize_harbor_results(
    proc: subprocess.CompletedProcess,
    output_dir: pathlib.Path,
    prep: dict[str, Any],
    model: str,
) -> list[dict[str, Any]]:
    """Map the harbor run onto the shared per-task scorecard schema.

    Harbor's report layout is not contractually fixed, so per-task JSON files
    are harvested when present; otherwise every selected pinned task falls
    back to the aggregate harbor outcome.
    """
    if prep["full"]:
        task_ids: list[str] = []
    else:
        task_ids = list(prep["task_ids"])
        if prep["limit"] is not None:
            task_ids = task_ids[: prep["limit"]]
    if not task_ids:
        task_ids = sorted(_harbor_reports(output_dir)) or ["frontier-harness-full"]

    harvested = _harbor_reports(output_dir)
    ok = proc.returncode == 0
    error = ""
    if not ok:
        tail = ((proc.stderr or "") + (proc.stdout or "")).strip()
        error = f"harbor exited {proc.returncode}: {tail[-300:]}"

    results: list[dict[str, Any]] = []
    for task_id in task_ids:
        data = harvested.get(task_id, {})
        passed = _harbor_task_passed(data, ok)
        results.append(
            {
                "id": task_id,
                "suite": SUITE_FRONTIER,
                "category": str(data.get("category") or ""),
                "weight": 1.0,
                "passed": passed,
                "score": 1.0 if passed else 0.0,
                "turns": int(data.get("turns") or 0),
                "input_tokens": int(data.get("input_tokens") or 0),
                "output_tokens": int(data.get("output_tokens") or 0),
                "cost_usd": float(data.get("cost_usd") or 0.0),
                "duration_s": float(data.get("duration_s") or 0.0),
                "error": str(data.get("error") or error),
                "_resolved_model": data.get("resolved_model") or model,
            }
        )
    return results


# ---------------------------------------------------------------------------
# Scorecard: summary, baseline lookup, regression gate
# ---------------------------------------------------------------------------

def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[int(rank)]
    return ordered[low] * (high - rank) + ordered[high] * (rank - low)


def _median(values: Sequence[float]) -> float:
    return _percentile(values, 50)


def build_summary(task_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Normalised summary block of the scorecard schema."""
    total = len(task_results)
    passed = sum(1 for task in task_results if task.get("passed"))
    weight_sum = sum(float(task.get("weight") or 0.0) for task in task_results)
    weighted_score = (
        sum(
            float(task.get("score") or 0.0) * float(task.get("weight") or 0.0)
            for task in task_results
        )
        / weight_sum
        if weight_sum > 0
        else 0.0
    )
    input_tokens = sum(int(task.get("input_tokens") or 0) for task in task_results)
    output_tokens = sum(int(task.get("output_tokens") or 0) for task in task_results)
    per_task_tokens = [
        int(task.get("input_tokens") or 0) + int(task.get("output_tokens") or 0)
        for task in task_results
    ]
    total_cost = sum(float(task.get("cost_usd") or 0.0) for task in task_results)
    durations = [float(task.get("duration_s") or 0.0) for task in task_results]
    return {
        "tasks_total": total,
        "tasks_passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "weighted_score": round(weighted_score, 4),
        "total_input_tokens": input_tokens,
        "total_output_tokens": output_tokens,
        "median_total_tokens": round(_median(per_task_tokens), 1) if per_task_tokens else 0.0,
        "total_cost_usd": round(total_cost, 6),
        "cost_per_pass_usd": round(total_cost / passed, 6) if passed else 0.0,
        "median_duration_s": round(_median(durations), 3) if durations else 0.0,
        "p95_duration_s": round(_percentile(durations, 95), 3) if durations else 0.0,
    }


def _semver_key(version: str) -> tuple[int, int, int, int, int]:
    """Sortable SemVer key; a release outranks its own ``-beta.N`` prerelease."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", str(version).strip())
    if not match:
        return (0, 0, 0, 0, 0)
    major, minor, patch, beta = match.groups()
    if beta is None:
        return (int(major), int(minor), int(patch), 1, 0)
    return (int(major), int(minor), int(patch), 0, int(beta))


def load_latest_baseline(
    baselines_dir: pathlib.Path,
    current_version: str,
    suite: str,
) -> dict[str, Any] | None:
    """Newest baseline strictly *prior* to ``current_version`` for this suite.

    A baseline is a candidate only when its SemVer sorts below the current
    version (so the current version and any newer/future baseline are both
    excluded) and its ``suite`` matches. Ties break on file mtime.
    """
    baselines_dir = pathlib.Path(baselines_dir)
    if not baselines_dir.is_dir():
        return None
    current_key = _semver_key(current_version)
    candidates: list[tuple[tuple, float, dict[str, Any]]] = []
    for path in baselines_dir.glob("v*.json"):
        data = _read_json_file(path)
        if not isinstance(data, dict):
            continue
        version = str(data.get("version") or path.stem.lstrip("v"))
        baseline_key = _semver_key(version)
        if baseline_key >= current_key:
            continue  # only strictly-prior baselines
        baseline_suite = data.get("suite")
        if (
            suite
            and isinstance(baseline_suite, str)
            and baseline_suite
            and baseline_suite != suite
        ):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((baseline_key, mtime, data))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def evaluate_regression_gate(
    scorecard: dict[str, Any],
    baseline: dict[str, Any] | None,
    live_mutations: list[str],
    extra_failures: list[str] | None,
    gate_cfg: dict[str, float],
) -> dict[str, Any]:
    """Apply the release gate: thresholds, baseline deltas, live-state purity."""
    summary = scorecard.get("summary", {})
    failures: list[str] = list(extra_failures or [])

    current_pass_rate = float(summary.get("pass_rate") or 0.0)
    if current_pass_rate < gate_cfg["min_pass_rate"]:
        failures.append(
            f"pass_rate {current_pass_rate:.4f} < min_pass_rate {gate_cfg['min_pass_rate']}"
        )

    baseline_version = None
    pass_rate_delta = 0.0
    score_delta = 0.0
    tokens_ratio = 1.0
    duration_ratio = 1.0

    if baseline:
        baseline_version = baseline.get("version")
        b_summary = baseline.get("summary")
        b_summary = b_summary if isinstance(b_summary, dict) else {}
        b_pass_rate = float(b_summary.get("pass_rate") or 0.0)
        pass_rate_delta = current_pass_rate - b_pass_rate
        drop = b_pass_rate - current_pass_rate
        if drop > gate_cfg["max_pass_rate_drop"]:
            failures.append(
                f"pass_rate dropped {drop:.4f} vs baseline v{baseline_version} "
                f"(max {gate_cfg['max_pass_rate_drop']})"
            )
        current_tokens = float(summary.get("median_total_tokens") or 0.0)
        baseline_tokens = float(b_summary.get("median_total_tokens") or 0.0)
        if current_tokens > 0 and baseline_tokens > 0:
            tokens_ratio = current_tokens / baseline_tokens
        else:
            tokens_ratio = 1.0
        if tokens_ratio > gate_cfg["max_token_inflation_ratio"]:
            failures.append(
                f"token inflation x{tokens_ratio:.3f} > max "
                f"{gate_cfg['max_token_inflation_ratio']}"
            )
        score_delta = float(summary.get("weighted_score") or 0.0) - float(
            b_summary.get("weighted_score") or 0.0
        )
        current_duration = float(summary.get("median_duration_s") or 0.0)
        baseline_duration = float(b_summary.get("median_duration_s") or 0.0)
        if current_duration > 0 and baseline_duration > 0:
            duration_ratio = current_duration / baseline_duration
        else:
            duration_ratio = 1.0

    for mutation in live_mutations:
        failures.append(f"live_state_leak: {mutation}")

    return {
        "baseline_version": baseline_version,
        "pass_rate_delta": round(pass_rate_delta, 4),
        "score_delta": round(score_delta, 4),
        "tokens_ratio": round(tokens_ratio, 4),
        "duration_ratio": round(duration_ratio, 4),
        "live_state_clean": not live_mutations,
        "live_state_mutations": list(live_mutations),
        "gate_passed": not failures,
        "gate_failures": failures,
    }


def _public_task(result: dict[str, Any]) -> dict[str, Any]:
    """Strip internal keys so a task matches the scorecard schema exactly."""
    return {key: value for key, value in result.items() if not key.startswith("_")}


def _first_resolved_model(results: list[dict[str, Any]]) -> str | None:
    for result in results:
        model = result.get("_resolved_model")
        if model:
            return str(model)
    return None


# ---------------------------------------------------------------------------
# Unified whole-harness helpers: model list, layer runners, A/B comparison
# ---------------------------------------------------------------------------

def parse_models_arg(models_raw: str | None, fallback_model: str) -> list[str]:
    """Split ``--models`` into an ordered, de-duplicated list of aliases."""
    if not models_raw:
        return [fallback_model]
    models: list[str] = []
    for part in str(models_raw).split(","):
        name = part.strip()
        if name and name not in models:
            models.append(name)
    if not models:
        raise ValueError("--models must name at least one model")
    return models


def _ensure_repo_on_sys_path(repo_dir: pathlib.Path) -> None:
    """Make ``repo_dir`` importable (``benchmarks.*`` packages) exactly once."""
    repo_path = pathlib.Path(repo_dir)
    for entry in sys.path:
        if not entry:
            continue
        try:
            if pathlib.Path(entry) == repo_path:
                return
        except (OSError, ValueError):
            continue
    sys.path.append(str(repo_path))


def load_ab_runner(repo_dir: pathlib.Path) -> tuple[Any | None, str | None]:
    """``benchmarks.ab_runner`` when importable, else ``(None, reason)``.

    Never raises for a missing module: a worktree without the A/B runner
    degrades to a graceful fallback in the caller.
    """
    _ensure_repo_on_sys_path(repo_dir)
    module: Any = None
    try:
        module = importlib.import_module("benchmarks.ab_runner")
    except (ImportError, FileNotFoundError, OSError) as exc:
        fallback_path = pathlib.Path(repo_dir) / "benchmarks" / "ab_runner.py"
        if not fallback_path.is_file():
            return None, f"benchmarks.ab_runner unavailable: {exc}"
        try:
            module = load_module_from_path("wolfepack_ab_runner", fallback_path)
        except (ImportError, FileNotFoundError, OSError) as exc:
            return None, f"benchmarks.ab_runner unavailable: {exc}"
    if not callable(getattr(module, "run_ab_comparison", None)):
        return None, "benchmarks.ab_runner has no callable run_ab_comparison"
    return module, None


def load_layer_runner(
    suite_key: str,
    module_name: str,
    default_relpath: str,
    config: dict[str, Any],
    repo_dir: pathlib.Path,
) -> tuple[Any | None, str | None]:
    """Import a layer runner module, or return ``(None, reason)`` cleanly.

    ``suite_key`` addresses ``suites.<suite_key>.runner`` in the config;
    ``default_relpath`` is the repo-relative fallback when the config does
    not name a runner.
    """
    relpath = suite_paths(config, suite_key).get("runner") or default_relpath
    _ensure_repo_on_sys_path(repo_dir)
    module: Any = None
    import_reason: str | None = None
    try:
        module = importlib.import_module(module_name)
    except (ImportError, FileNotFoundError, OSError) as exc:
        import_reason = str(exc)
    if module is None:
        runner_path = _repo_path(pathlib.Path(repo_dir), relpath)
        if not runner_path.is_file():
            detail = import_reason or "not importable"
            return None, (
                f"{module_name} unavailable: {detail} "
                f"(runner file not found: {relpath})"
            )
        try:
            module = load_module_from_path(
                f"wolfepack_{module_name.replace('.', '_')}", runner_path
            )
        except (ImportError, FileNotFoundError, OSError) as exc:
            return None, f"{module_name} unavailable: {exc}"
    if not callable(getattr(module, "run_suite", None)):
        return None, f"{module_name} has no callable run_suite"
    return module, None


def _normalize_layer_task(
    raw: dict[str, Any],
    *,
    suite: str,
    layer: str,
    model: str | None = None,
    prefix_model: bool = False,
) -> dict[str, Any]:
    """Map one layer-runner task onto the benchmark scorecard task schema."""
    task = dict(raw)
    raw_id = str(task.get("id") or "?")
    task["id"] = f"{model}:{raw_id}" if prefix_model and model else raw_id
    task["suite"] = suite
    task["layer"] = layer
    task["category"] = str(task.get("category") or "?")
    task["weight"] = float(task.get("weight") or 0.0)
    task["passed"] = bool(task.get("passed"))
    task["score"] = float(task.get("score") or 0.0)
    task["turns"] = int(task.get("turns") or 0)
    if "input_tokens" in task:
        task["input_tokens"] = int(task.get("input_tokens") or 0)
    else:
        task["input_tokens"] = int(task.get("tokens_in") or 0)
    if "output_tokens" in task:
        task["output_tokens"] = int(task.get("output_tokens") or 0)
    else:
        task["output_tokens"] = int(task.get("tokens_out") or 0)
    task["cost_usd"] = float(task.get("cost_usd") or 0.0)
    task["duration_s"] = float(task.get("duration_s") or 0.0)
    task["error"] = str(task.get("error") or "")
    if model is not None:
        task["model"] = model
    return task


def _call_layer_run_suite(
    runner_mod: Any,
    *,
    model: str,
    live: bool,
    limit: int | None,
    dry_run: bool,
    home_dir: str | None,
    items_kw: str,
) -> dict[str, Any]:
    """Call ``runner_mod.run_suite`` adapting to whichever kwargs it accepts.

    ``items_kw`` (``cases`` or ``scenarios``) selects a ``limit`` prefix from
    the module's ``CASE_IDS`` / ``SCENARIO_IDS`` when possible; otherwise the
    returned task list is sliced after the call.
    """
    try:
        params = inspect.signature(runner_mod.run_suite).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_kwargs = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    kwargs: dict[str, Any] = {"model": model, "live": live, "dry_run": dry_run}
    if home_dir is not None and ("home_dir" in params or accepts_kwargs):
        kwargs["home_dir"] = home_dir
    ids = (
        getattr(runner_mod, "CASE_IDS", None)
        or getattr(runner_mod, "SCENARIO_IDS", None)
    )
    selected = False
    if limit is not None and ids and (items_kw in params or accepts_kwargs):
        kwargs[items_kw] = [str(item) for item in list(ids)[:limit]]
        selected = True
    result = runner_mod.run_suite(**kwargs)
    if (
        limit is not None
        and not selected
        and isinstance(result, dict)
        and isinstance(result.get("tasks"), list)
        and len(result["tasks"]) > limit
    ):
        result = dict(result)
        result["tasks"] = result["tasks"][:limit]
    return result


def _run_layer_and_collect(
    runner_mod: Any,
    *,
    suite: str,
    layer: str,
    model: str,
    live: bool,
    limit: int | None,
    home_dir: str | None,
    items_kw: str,
    prefix_model: bool = False,
) -> list[dict[str, Any]]:
    """Run one layer's ``run_suite`` and normalize every task it returned."""
    result = _call_layer_run_suite(
        runner_mod,
        model=model,
        live=live,
        limit=limit,
        dry_run=False,
        home_dir=home_dir,
        items_kw=items_kw,
    )
    raw_tasks = result.get("tasks") if isinstance(result, dict) else None
    if not isinstance(raw_tasks, list):
        raw_tasks = []
    return [
        _normalize_layer_task(
            task,
            suite=suite,
            layer=layer,
            model=model,
            prefix_model=prefix_model,
        )
        for task in raw_tasks
        if isinstance(task, dict)
    ]


def _ab_pair_wolfepack_tasks(pair: dict[str, Any]) -> list[dict[str, Any]]:
    """The wolfepack-side tasks of one A/B pair, tolerating shape drift."""
    side = pair.get("wolfepack")
    if side is None:
        side = pair.get("tasks")
    if isinstance(side, dict):
        side = side.get("tasks")
    if not isinstance(side, list):
        return []
    return [task for task in side if isinstance(task, dict)]


def execute_ab_comparison(
    suite: str,
    models: list[str],
    *,
    limit: int | None,
    dry_run: bool,
    cwd: pathlib.Path,
) -> dict[str, Any]:
    """Layer 1 A/B harness-lift comparison; degrades cleanly when absent."""
    ab_mod, reason = load_ab_runner(cwd)
    if ab_mod is None:
        return {
            "available": False,
            "suite": suite,
            "models": list(models),
            "reason": reason,
            "pairs": [],
            "summary": {},
        }
    result = ab_mod.run_ab_comparison(
        suite, list(models), limit=limit, dry_run=dry_run, cwd=cwd
    )
    return {**result, "available": True}


def build_model_matrix(
    task_results: list[dict[str, Any]], models: list[str]
) -> dict[str, dict[str, Any]]:
    """Per-model summary blocks for a multi-model matrix run."""
    matrix: dict[str, dict[str, Any]] = {}
    for name in models:
        matrix[name] = build_summary([])
    default_model = models[0] if models else "unknown"
    groups: dict[str, list[dict[str, Any]]] = {}
    for task in task_results:
        name = str(task.get("model") or default_model)
        groups.setdefault(name, []).append(task)
    for name, group in groups.items():
        matrix[name] = build_summary(group)
    return matrix


# ---------------------------------------------------------------------------
# Reports: Markdown file + concise terminal table
# ---------------------------------------------------------------------------

def _unified_report_sections(scorecard: dict[str, Any]) -> list[str]:
    """Extra Markdown sections for unified whole-harness scorecards.

    Returns an empty list for the legacy two-tier scorecard so that its
    report stays byte-identical.
    """
    lines: list[str] = []
    suite = scorecard.get("suite")
    models = scorecard.get("models") or []
    layers = scorecard.get("layers")
    matrix = scorecard.get("model_matrix")
    ab = scorecard.get("ab_comparison")

    if suite == SUITE_WHOLE_HARNESS:
        lines += ["", "## Whole-Harness Scorecard", ""]
        if models:
            lines.append(
                f"- Models: {', '.join(str(item) for item in models)}"
            )
        else:
            lines.append(f"- Model: {scorecard.get('model_alias', 'unknown')}")
        lines.append(f"- Live mode: {'yes' if scorecard.get('live') else 'no'}")
        layer_count = len(layers) if isinstance(layers, dict) else 0
        lines.append(f"- Layers: {layer_count}")

    if isinstance(layers, dict) and layers:
        lines += [
            "",
            "## Layers",
            "",
            "| Layer | Suite | Status | Passed | Pass rate | Weighted score |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        notes: list[str] = []
        for key, entry in layers.items():
            entry = entry if isinstance(entry, dict) else {}
            available = bool(entry.get("available"))
            status = "available" if available else "unavailable"
            lines.append(
                f"| {key} | {entry.get('suite', '?')} | {status} "
                f"| {int(entry.get('tasks_passed') or 0)} "
                f"/ {int(entry.get('tasks_total') or 0)} "
                f"| {float(entry.get('pass_rate') or 0.0) * 100:.1f}% "
                f"| {float(entry.get('weighted_score') or 0.0):.4f} |"
            )
            if not available and entry.get("reason"):
                notes.append(f"- {key}: {entry.get('reason')}")
        if notes:
            lines.append("")
            lines += notes

    if isinstance(matrix, dict) and matrix:
        lines += [
            "",
            "## Multi-Model Matrix",
            "",
            "| Model | Tasks passed | Pass rate | Weighted score "
            "| Tokens (in/out) | Cost (USD) |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for name, entry in matrix.items():
            entry = entry if isinstance(entry, dict) else {}
            lines.append(
                f"| {name} "
                f"| {int(entry.get('tasks_passed') or 0)} "
                f"/ {int(entry.get('tasks_total') or 0)} "
                f"| {float(entry.get('pass_rate') or 0.0) * 100:.1f}% "
                f"| {float(entry.get('weighted_score') or 0.0):.4f} "
                f"| {int(entry.get('total_input_tokens') or 0)}"
                f"/{int(entry.get('total_output_tokens') or 0)} "
                f"| {float(entry.get('total_cost_usd') or 0.0):.4f} |"
            )

    if isinstance(ab, dict):
        lines += ["", "## A/B Harness Lift", ""]
        if ab.get("available"):
            pairs = ab.get("pairs") or []
            lines.append(f"- Suite: {ab.get('suite', 'unknown')}")
            ab_models = ab.get("models") or []
            if ab_models:
                lines.append(
                    "- Models compared: "
                    + ", ".join(str(item) for item in ab_models)
                )
            lines.append(f"- Pairs: {len(pairs)}")
            ab_summary = ab.get("summary")
            if isinstance(ab_summary, dict) and ab_summary:
                lines += ["", "| Metric | Value |", "| --- | --- |"]
                for metric, value in ab_summary.items():
                    if isinstance(value, float):
                        rendered = f"{value:.4f}"
                    elif isinstance(value, (int, str, bool)):
                        rendered = str(value)
                    else:
                        rendered = json.dumps(value, default=str)
                    lines.append(f"| {metric} | {rendered} |")
        else:
            lines.append(
                f"- Not available: {ab.get('reason', 'reason unknown')}"
            )
    return lines


def render_markdown_report(scorecard: dict[str, Any]) -> str:
    summary = scorecard.get("summary", {})
    diff = scorecard.get("baseline_diff", {})
    dirty = scorecard.get("git_dirty")
    sha = scorecard.get("git_short_sha") or "unknown"
    state = "dirty" if dirty else ("clean" if dirty is False else "unknown")
    resolved = scorecard.get("resolved_model")
    lines = [
        f"# Benchmark report: {scorecard.get('suite', 'unknown')} suite",
        "",
        f"- Version: {scorecard.get('version', 'unknown')}",
        f"- Git: `{sha}` ({state})",
        f"- Timestamp (UTC): {scorecard.get('timestamp_utc', 'unknown')}",
        f"- Model: {scorecard.get('model_alias', 'unknown')}"
        + (f" (resolved: `{resolved}`)" if resolved else ""),
        f"- Dry run: {'yes' if scorecard.get('dry_run') else 'no'}",
    ]
    lines += _unified_report_sections(scorecard)
    lines += [
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Tasks passed | {summary.get('tasks_passed', 0)} / {summary.get('tasks_total', 0)} |",
        f"| Pass rate | {float(summary.get('pass_rate', 0.0)) * 100:.1f}% |",
        f"| Weighted score | {float(summary.get('weighted_score', 0.0)):.4f} |",
        f"| Tokens (in / out) | {summary.get('total_input_tokens', 0)} / {summary.get('total_output_tokens', 0)} |",
        f"| Median tokens per task | {float(summary.get('median_total_tokens', 0.0)):.0f} |",
        f"| Total cost (USD) | {float(summary.get('total_cost_usd', 0.0)):.4f} |",
        f"| Cost per pass (USD) | {float(summary.get('cost_per_pass_usd', 0.0)):.4f} |",
        f"| Median duration (s) | {float(summary.get('median_duration_s', 0.0)):.1f} |",
        f"| P95 duration (s) | {float(summary.get('p95_duration_s', 0.0)):.1f} |",
        "",
        "## Tasks",
        "",
        "| Task | Category | Weight | Score | Passed | Turns | Tokens (in/out) | Cost (USD) | Duration (s) | Error |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for task in scorecard.get("tasks", []):
        error = str(task.get("error") or "-").replace("|", "\\|")
        lines.append(
            f"| {task.get('id', '?')} | {task.get('category', '?')} "
            f"| {float(task.get('weight') or 0.0):.1f} "
            f"| {float(task.get('score') or 0.0):.4f} "
            f"| {'yes' if task.get('passed') else 'no'} "
            f"| {task.get('turns', 0)} "
            f"| {task.get('input_tokens', 0)}/{task.get('output_tokens', 0)} "
            f"| {float(task.get('cost_usd') or 0.0):.4f} "
            f"| {float(task.get('duration_s') or 0.0):.1f} | {error} |"
        )
    lines += [
        "",
        "## Regression gate",
        "",
        f"- Status: **{'PASSED' if diff.get('gate_passed') else 'FAILED'}**",
        f"- Baseline compared: {diff.get('baseline_version') or 'none (first run for this suite)'}",
        f"- Pass-rate delta: {float(diff.get('pass_rate_delta', 0.0)):+.4f}",
        f"- Weighted-score delta: {float(diff.get('score_delta', 0.0)):+.4f}",
        f"- Token ratio vs baseline: {float(diff.get('tokens_ratio', 1.0)):.4f}",
        f"- Duration ratio vs baseline: {float(diff.get('duration_ratio', 1.0)):.4f}",
        f"- Live state (Standing Rule #7): {'clean' if diff.get('live_state_clean') else 'LEAK DETECTED'}",
    ]
    failures = diff.get("gate_failures") or []
    if failures:
        lines += ["", "### Gate failures", ""]
        lines += [f"- {failure}" for failure in failures]
    lines.append("")
    return "\n".join(lines)


def render_terminal_report(scorecard: dict[str, Any]) -> str:
    summary = scorecard.get("summary", {})
    diff = scorecard.get("baseline_diff", {})
    dirty = scorecard.get("git_dirty")
    sha = scorecard.get("git_short_sha") or "no-git"
    state = " dirty" if dirty else ""
    lines = [
        f"WolfePack benchmark - {scorecard.get('suite')} v{scorecard.get('version')} "
        f"({sha}{state})",
        f"model {scorecard.get('model_alias')} | "
        f"tasks {summary.get('tasks_passed', 0)}/{summary.get('tasks_total', 0)} passed "
        f"({float(summary.get('pass_rate', 0.0)) * 100:.1f}%) | "
        f"weighted score {float(summary.get('weighted_score', 0.0)):.4f}",
        f"tokens {summary.get('total_input_tokens', 0)} in / "
        f"{summary.get('total_output_tokens', 0)} out "
        f"(median {float(summary.get('median_total_tokens', 0.0)):.0f}) | "
        f"cost ${float(summary.get('total_cost_usd', 0.0)):.4f} "
        f"(${float(summary.get('cost_per_pass_usd', 0.0)):.4f}/pass)",
        f"duration median {float(summary.get('median_duration_s', 0.0)):.1f}s / "
        f"p95 {float(summary.get('p95_duration_s', 0.0)):.1f}s",
    ]
    baseline = diff.get("baseline_version")
    if baseline:
        lines.append(
            f"vs baseline v{baseline}: pass_rate "
            f"{float(diff.get('pass_rate_delta', 0.0)):+.4f}, score "
            f"{float(diff.get('score_delta', 0.0)):+.4f}, tokens "
            f"x{float(diff.get('tokens_ratio', 1.0)):.3f}, duration "
            f"x{float(diff.get('duration_ratio', 1.0)):.3f}"
        )
    lines.append(
        f"live state: {'clean' if diff.get('live_state_clean') else 'LEAK DETECTED'}"
    )
    lines.append(
        f"regression gate: {'PASSED' if diff.get('gate_passed') else 'FAILED'}"
    )
    for failure in diff.get("gate_failures") or []:
        lines.append(f"  - {failure}")
    lines.append("")
    lines.append(
        f"{'Task':<28} {'Category':<16} {'Score':>7} {'Pass':>5} {'Tokens':>9} {'Dur(s)':>8}"
    )
    for task in scorecard.get("tasks", []):
        tokens = int(task.get("input_tokens") or 0) + int(task.get("output_tokens") or 0)
        lines.append(
            f"{str(task.get('id', '?')):<28} {str(task.get('category', '?')):<16} "
            f"{float(task.get('score') or 0.0):>7.4f} "
            f"{'yes' if task.get('passed') else 'no':>5} "
            f"{tokens:>9} {float(task.get('duration_s') or 0.0):>8.1f}"
        )
    layers = scorecard.get("layers")
    if isinstance(layers, dict) and layers:
        lines.append("layers:")
        for key, entry in layers.items():
            entry = entry if isinstance(entry, dict) else {}
            status = "ok" if entry.get("available") else "unavailable"
            lines.append(
                f"  {key} ({entry.get('suite', '?')}): {status}, "
                f"{int(entry.get('tasks_passed') or 0)}/"
                f"{int(entry.get('tasks_total') or 0)} passed "
                f"({float(entry.get('pass_rate') or 0.0) * 100:.1f}%), "
                f"weighted {float(entry.get('weighted_score') or 0.0):.4f}"
            )
    matrix = scorecard.get("model_matrix")
    if isinstance(matrix, dict) and matrix:
        lines.append("model matrix:")
        for name, entry in matrix.items():
            entry = entry if isinstance(entry, dict) else {}
            lines.append(
                f"  {name}: {int(entry.get('tasks_passed') or 0)}"
                f"/{int(entry.get('tasks_total') or 0)} passed "
                f"({float(entry.get('pass_rate') or 0.0) * 100:.1f}%)"
            )
    ab = scorecard.get("ab_comparison")
    if isinstance(ab, dict):
        if ab.get("available"):
            lines.append(
                f"ab lift: available, "
                f"{len(ab.get('pairs') or [])} pair(s) compared"
            )
        else:
            lines.append(f"ab lift: unavailable ({ab.get('reason', 'unknown')})")
    return "\n".join(lines)


def write_outputs(
    scorecard: dict[str, Any],
    *,
    results_dir: pathlib.Path,
    baselines_dir: pathlib.Path,
    reports_dir: pathlib.Path,
    record_baseline: bool,
    version: str,
    timestamp: datetime,
) -> list[pathlib.Path]:
    """Persist the scorecard JSON (+ optional baseline) and the Markdown report."""
    written: list[pathlib.Path] = []
    results_dir.mkdir(parents=True, exist_ok=True)
    stamp = timestamp.strftime("%Y%m%dT%H%M%SZ")
    short = scorecard.get("git_short_sha") or "nosha"
    suite = str(scorecard.get("suite", "suite"))
    results_path = results_dir / f"{stamp}-{short}-{suite}.json"
    results_path.write_text(
        json.dumps(scorecard, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    written.append(results_path)

    if record_baseline:
        baselines_dir.mkdir(parents=True, exist_ok=True)
        baseline_path = baselines_dir / f"v{version}.json"
        baseline_path.write_text(
            json.dumps(scorecard, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        written.append(baseline_path)

    reports_dir.mkdir(parents=True, exist_ok=True)
    if suite == SUITE_WHOLE_HARNESS:
        report_path = reports_dir / (
            f"v{version}-whole-harness-{timestamp.strftime('%Y-%m-%d')}.md"
        )
    else:
        report_path = reports_dir / f"v{version}-{timestamp.strftime('%Y-%m-%d')}.md"
    report_path.write_text(
        render_markdown_report(scorecard), encoding="utf-8", newline="\n"
    )
    written.append(report_path)
    return written


# ---------------------------------------------------------------------------
# Dry-run validation (CI-safe: no model, no howl, no grading subprocesses)
# ---------------------------------------------------------------------------

def _dry_run_coder_eval(
    config: dict[str, Any], root: pathlib.Path, limit: int | None, problems: list[str]
) -> None:
    prep = prepare_coder_eval(config, root, limit)
    for error in prep["errors"]:
        problems.append(f"coder-eval: {error}")
    if not prep["errors"]:
        print(
            f"  coder-eval      : {len(prep['tasks'])} task(s) loaded, all schemas valid; "
            f"adapter '{prep['adapter_path'].name}' wiring OK "
            f"(run_howl_task, build_howl_command, build_isolated_env)"
        )
        cli = shutil.which("coder-eval")
        if cli:
            print(f"                    coder-eval CLI on PATH: {cli}")
        else:
            print(
                "                    coder-eval CLI not on PATH: "
                "built-in fallback executor will run the tasks"
            )


def _dry_run_frontier(
    config: dict[str, Any],
    root: pathlib.Path,
    model: str,
    full: bool,
    limit: int | None,
    problems: list[str],
) -> None:
    prep = prepare_frontier(config, root, full=full, limit=limit)
    for error in prep["errors"]:
        problems.append(f"frontier-harness: {error}")
    agent = prep["agent"]
    if agent is None:
        return
    try:
        cmd = agent.build_harbor_command(
            model=model,
            dataset=prep["dataset"],
            task_ids=None if full else prep["task_ids"],
            limit=prep["limit"],
            full=full,
        )
        print(
            f"  frontier-harness: pinned subset OK ({len(prep['task_ids'])} tasks, "
            f"default_limit={prep['default_limit']}); agent wiring OK "
            f"(check_preflight, build_harbor_command, load_pinned_subset)"
        )
        print(f"                    sample command: {' '.join(cmd)}")
    except Exception as exc:  # noqa: BLE001 - reported as a validation problem
        problems.append(f"frontier-harness: build_harbor_command failed: {exc}")
        return
    # Informational only: a dev box without Docker/harbor must not fail the
    # dry run, so `--suite all --dry-run` stays CI-safe.
    try:
        report = agent.check_preflight()
        if report.get("ok"):
            print(f"                    preflight: OK ({report.get('message', '')})")
        else:
            print(
                "                    preflight: NOT READY (informational; does not "
                f"fail the dry run) - {report.get('message', '')}"
            )
    except Exception as exc:  # noqa: BLE001
        print(f"                    preflight: could not run ({exc}) - informational")


def _dry_run_pack_orchestration(
    config: dict[str, Any],
    root: pathlib.Path,
    model: str,
    limit: int | None,
    problems: list[str],
    *,
    required: bool,
) -> None:
    """Validate the Layer 2 runner wiring; informational when absent."""
    runner_mod, reason = load_layer_runner(
        "pack_orchestration",
        "benchmarks.pack_orchestration.runner",
        "benchmarks/pack_orchestration/runner.py",
        config,
        root,
    )
    if runner_mod is None:
        if required:
            problems.append(f"pack-orchestration: {reason}")
        else:
            print(
                "  pack-orchestration: NOT AVAILABLE in this worktree "
                f"(informational) - {reason}"
            )
        return
    try:
        result = _call_layer_run_suite(
            runner_mod,
            model=model,
            live=False,
            limit=limit,
            dry_run=True,
            home_dir=None,
            items_kw="scenarios",
        )
    except Exception as exc:  # noqa: BLE001 - reported as a validation problem
        if required:
            problems.append(f"pack-orchestration: dry-run failed: {exc}")
        else:
            print(
                "  pack-orchestration: dry-run failed (informational) - "
                f"{type(exc).__name__}: {exc}"
            )
        return
    tasks = result.get("tasks") if isinstance(result, dict) else None
    count = len(tasks) if isinstance(tasks, list) else 0
    print(f"  pack-orchestration: {count} scenario(s) loaded; runner wiring OK")


def _dry_run_guardrails_skills(
    config: dict[str, Any],
    root: pathlib.Path,
    model: str,
    limit: int | None,
    problems: list[str],
) -> None:
    """Validate the Layer 3 case files and runner wiring (0 tokens)."""
    runner_mod, reason = load_layer_runner(
        "guardrails_skills",
        "benchmarks.guardrails_skills.runner",
        "benchmarks/guardrails_skills/runner.py",
        config,
        root,
    )
    if runner_mod is None:
        problems.append(f"guardrails-skills: {reason}")
        return
    try:
        result = _call_layer_run_suite(
            runner_mod,
            model=model,
            live=False,
            limit=limit,
            dry_run=True,
            home_dir=None,
            items_kw="cases",
        )
    except Exception as exc:  # noqa: BLE001 - reported as a validation problem
        problems.append(f"guardrails-skills: dry-run failed: {exc}")
        return
    tasks = result.get("tasks") if isinstance(result, dict) else None
    count = len(tasks) if isinstance(tasks, list) else 0
    print(
        f"  guardrails-skills: {count} case(s) loaded, all schemas valid; "
        "runner wiring OK"
    )


def dry_run(
    config: dict[str, Any],
    config_path: pathlib.Path,
    suite: str,
    model: str,
    root: pathlib.Path,
    full: bool,
    limit: int | None,
    *,
    models: Sequence[str] | None = None,
    ab: bool = False,
    live: bool = False,
) -> int:
    """Validate config, task schemas and adapter wiring; print a summary."""
    problems: list[str] = []
    gate = gate_settings(config)
    print("WolfePack benchmark --dry-run (validation only; 0 tokens, no subprocess grading)")
    print(f"  config          : {config_path} loaded OK")
    print(
        f"  gate            : min_pass_rate={gate['min_pass_rate']}, "
        f"max_pass_rate_drop={gate['max_pass_rate_drop']}, "
        f"max_token_inflation_ratio={gate['max_token_inflation_ratio']}"
    )
    print(f"  suite / model   : {suite} / {model}")
    if suite in (SUITE_CODER_EVAL, SUITE_ALL):
        _dry_run_coder_eval(config, root, limit, problems)
    if suite in (SUITE_FRONTIER, SUITE_ALL):
        _dry_run_frontier(config, root, model, full, limit, problems)
    if suite == SUITE_PACK_ORCHESTRATION:
        _dry_run_pack_orchestration(config, root, model, limit, problems, required=True)
    if suite == SUITE_GUARDRAILS_SKILLS:
        _dry_run_guardrails_skills(config, root, model, limit, problems)
    if suite == SUITE_WHOLE_HARNESS:
        _dry_run_coder_eval(config, root, limit, problems)
        # Frontier is not one of the three whole-harness layers; surface its
        # validation as informational only so a missing dataset or agent
        # cannot fail the dry run of a worktree that does not carry it.
        frontier_problems: list[str] = []
        _dry_run_frontier(config, root, model, full, limit, frontier_problems)
        for problem in frontier_problems:
            print(
                f"  {problem} (informational; frontier is not a "
                "whole-harness layer)"
            )
        _dry_run_pack_orchestration(config, root, model, limit, problems, required=False)
        _dry_run_guardrails_skills(config, root, model, limit, problems)
        if ab:
            _ab_mod, ab_reason = load_ab_runner(root)
            if ab_reason is None:
                print("  ab-comparison   : benchmarks.ab_runner available")
            else:
                print(
                    "  ab-comparison   : NOT AVAILABLE (informational) - "
                    f"{ab_reason}"
                )
        model_list = list(models) if models else [model]
        print(f"  models          : {', '.join(model_list)}")
        print(f"  live mode       : {'yes' if live else 'no'}")
    if problems:
        print("Dry-run validation FAILED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("Dry-run validation: OK")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="benchmark",
        description=(
            "WolfePack unified pre-release benchmark runner and regression gate "
            "(coder-eval + frontier-harness)."
        ),
    )
    parser.add_argument(
        "--suite",
        choices=SUITE_CHOICES,
        default=None,
        help="Benchmark suite to run (default: benchmarks/config.yaml default_suite).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Pup model alias or route (default: benchmarks/config.yaml default_model).",
    )
    parser.add_argument(
        "--models",
        default=None,
        help=(
            "Comma-separated model aliases for a multi-model matrix run "
            "(e.g. local-basalt,antigravity-pro)."
        ),
    )
    parser.add_argument(
        "--ab",
        action="store_true",
        help=(
            "Layer 1: run the A/B harness-lift comparison "
            "(benchmarks.ab_runner.run_ab_comparison) on top of the suite."
        ),
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help=(
            "Layer 2 (pack-orchestration) and Layer 3 (guardrails-skills): "
            "live model execution instead of fast deterministic mode."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap the number of tasks executed.",
    )
    parser.add_argument(
        "--record-baseline",
        action="store_true",
        help="Also write this run to <baselines_dir>/v<VERSION>.json.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config, task schemas and adapter wiring only (0 tokens, CI-safe).",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="frontier-harness: run the full dataset instead of the pinned subset.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Override benchmarks/config.yaml (tests).",
    )
    parser.add_argument(
        "--results-dir",
        default=None,
        help="Override the results directory (tests).",
    )
    parser.add_argument(
        "--baselines-dir",
        default=None,
        help="Override the baselines directory (tests).",
    )
    parser.add_argument(
        "--reports-dir",
        default=None,
        help="Override docs/benchmarks (tests).",
    )
    parser.add_argument(
        "--home-dir",
        default=None,
        help="Override the home dir used for live-state snapshot checks (tests).",
    )
    parser.add_argument(
        "--howl-cmd",
        default=None,
        help="Override the howl executable (mock/hermetic tests).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print the final scorecard JSON to stdout instead of the table.",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be >= 1")
    return args


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    config_path = (
        pathlib.Path(args.config).resolve()
        if args.config
        else (REPO_DIR / DEFAULT_CONFIG_RELPATH).resolve()
    )
    try:
        config = load_config(config_path)
    except (OSError, ValueError) as exc:
        print(f"error: cannot load config {config_path}: {exc}", file=sys.stderr)
        return 1

    suite = args.suite or str(config.get("default_suite") or DEFAULT_SUITE)
    model = args.model or str(config.get("default_model") or DEFAULT_MODEL_ALIAS)
    try:
        models = parse_models_arg(args.models, model)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    primary_model = models[0]
    howl_cmd = args.howl_cmd or "howl"
    version = read_repo_version(REPO_DIR)

    results_dir = _resolve_cli_path(
        args.results_dir, str(config.get("results_dir") or "benchmarks/results"), REPO_DIR
    )
    baselines_dir = _resolve_cli_path(
        args.baselines_dir,
        str(config.get("baselines_dir") or "benchmarks/baselines"),
        REPO_DIR,
    )
    reports_dir = _resolve_cli_path(
        args.reports_dir, str(config.get("reports_dir") or "docs/benchmarks"), REPO_DIR
    )
    watch = watch_paths_from_config(config)
    gate_cfg = gate_settings(config)

    if args.dry_run:
        return dry_run(
            config,
            config_path,
            suite,
            primary_model,
            REPO_DIR,
            args.full,
            args.limit,
            models=models,
            ab=args.ab,
            live=args.live,
        )

    # ---- preparation (nothing here touches live state) -------------------
    coder_prep: dict[str, Any] | None = None
    frontier_prep: dict[str, Any] | None = None
    if suite in (SUITE_CODER_EVAL, SUITE_ALL):
        coder_prep = prepare_coder_eval(config, REPO_DIR, args.limit)
        if coder_prep["errors"]:
            for error in coder_prep["errors"]:
                print(f"error: coder-eval: {error}", file=sys.stderr)
            return 1
    if suite == SUITE_WHOLE_HARNESS:
        # Layer 1 of whole-harness is coder-eval; prep errors are surfaced
        # by the layer table instead of sinking the whole run.
        coder_prep = prepare_coder_eval(config, REPO_DIR, args.limit)
    if suite in (SUITE_FRONTIER, SUITE_ALL):
        frontier_prep = prepare_frontier(
            config, REPO_DIR, full=args.full, limit=args.limit
        )
        if frontier_prep["errors"]:
            for error in frontier_prep["errors"]:
                print(f"error: frontier-harness: {error}", file=sys.stderr)
            return 1

    # Dedicated layer suites require their runner up front.
    pack_runner: Any | None = None
    guard_runner: Any | None = None
    if suite == SUITE_PACK_ORCHESTRATION:
        pack_runner, pack_reason = load_layer_runner(
            "pack_orchestration",
            "benchmarks.pack_orchestration.runner",
            "benchmarks/pack_orchestration/runner.py",
            config,
            REPO_DIR,
        )
        if pack_runner is None:
            print(
                f"error: pack-orchestration runner unavailable: {pack_reason}",
                file=sys.stderr,
            )
            return 1
    if suite == SUITE_GUARDRAILS_SKILLS:
        guard_runner, guard_reason = load_layer_runner(
            "guardrails_skills",
            "benchmarks.guardrails_skills.runner",
            "benchmarks/guardrails_skills/runner.py",
            config,
            REPO_DIR,
        )
        if guard_runner is None:
            print(
                f"error: guardrails-skills runner unavailable: {guard_reason}",
                file=sys.stderr,
            )
            return 1

    frontier_preflight: dict[str, Any] | None = None
    if frontier_prep is not None and frontier_prep["agent"] is not None:
        try:
            frontier_preflight = frontier_prep["agent"].check_preflight()
        except Exception as exc:  # noqa: BLE001 - treat as a failed preflight
            frontier_preflight = {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        if not frontier_preflight.get("ok"):
            message = str(frontier_preflight.get("message") or "preflight failed")
            print(
                f"error: frontier-harness preflight failed: {message}",
                file=sys.stderr,
            )
            if suite == SUITE_FRONTIER:
                return 1

    # ---- execution with Standing Rule #7 snapshots ------------------------
    git_info = git_metadata(REPO_DIR)
    timestamp = datetime.now(timezone.utc)
    before = snapshot_live_state(args.home_dir, watch)
    task_results: list[dict[str, Any]] = []
    resolved_model: str | None = None
    soft_failures: list[str] = []
    layers: dict[str, Any] = {}
    ab_result: dict[str, Any] | None = None
    try:
        multi_model = len(models) > 1
        if suite == SUITE_CODER_EVAL and args.ab:
            ab_result = execute_ab_comparison(
                SUITE_CODER_EVAL,
                models,
                limit=args.limit,
                dry_run=False,
                cwd=REPO_DIR,
            )
            if ab_result.get("available"):
                for pair in ab_result.get("pairs") or []:
                    if not isinstance(pair, dict):
                        continue
                    pair_model = str(pair.get("model") or primary_model)
                    for raw in _ab_pair_wolfepack_tasks(pair):
                        task_results.append(
                            _normalize_layer_task(
                                raw,
                                suite=SUITE_CODER_EVAL,
                                layer="layer1",
                                model=pair_model,
                                prefix_model=multi_model,
                            )
                        )
        if suite in (SUITE_CODER_EVAL, SUITE_ALL) and coder_prep is not None and not task_results:
            for run_model in models:
                model_results = execute_coder_eval(coder_prep, run_model, howl_cmd)
                if multi_model:
                    for result in model_results:
                        result["model"] = run_model
                task_results.extend(model_results)
            resolved_model = _first_resolved_model(task_results)
        if frontier_prep is not None:
            if frontier_preflight is not None and not frontier_preflight.get("ok"):
                soft_failures.append(
                    "frontier-harness preflight failed: "
                    + str(frontier_preflight.get("message") or "")
                )
            else:
                for run_model in models:
                    frontier_results = execute_frontier(
                        frontier_prep, run_model, REPO_DIR
                    )
                    if multi_model:
                        for result in frontier_results:
                            result["model"] = run_model
                    task_results.extend(frontier_results)
                    resolved_model = (
                        resolved_model or _first_resolved_model(frontier_results)
                    )
        if suite == SUITE_PACK_ORCHESTRATION and pack_runner is not None:
            for run_model in models:
                task_results.extend(
                    _run_layer_and_collect(
                        pack_runner,
                        suite=SUITE_PACK_ORCHESTRATION,
                        layer="layer2",
                        model=run_model,
                        live=args.live,
                        limit=args.limit,
                        home_dir=args.home_dir,
                        items_kw="scenarios",
                        prefix_model=multi_model,
                    )
                )
        if suite == SUITE_GUARDRAILS_SKILLS and guard_runner is not None:
            for run_model in models:
                task_results.extend(
                    _run_layer_and_collect(
                        guard_runner,
                        suite=SUITE_GUARDRAILS_SKILLS,
                        layer="layer3",
                        model=run_model,
                        live=args.live,
                        limit=args.limit,
                        home_dir=args.home_dir,
                        items_kw="cases",
                        prefix_model=multi_model,
                    )
                )
        if suite == SUITE_WHOLE_HARNESS:
            # Layer 1: harness lift. The A/B comparison wins when
            # benchmarks.ab_runner is importable; otherwise every model runs
            # coder-eval directly (graceful fallback, never a crash).
            layer1_tasks: list[dict[str, Any]] = []
            if args.ab:
                ab_result = execute_ab_comparison(
                    SUITE_CODER_EVAL,
                    models,
                    limit=args.limit,
                    dry_run=False,
                    cwd=REPO_DIR,
                )
                if ab_result.get("available"):
                    for pair in ab_result.get("pairs") or []:
                        if not isinstance(pair, dict):
                            continue
                        pair_model = str(pair.get("model") or primary_model)
                        for raw in _ab_pair_wolfepack_tasks(pair):
                            layer1_tasks.append(
                                _normalize_layer_task(
                                    raw,
                                    suite=SUITE_CODER_EVAL,
                                    layer="layer1",
                                    model=pair_model,
                                    prefix_model=multi_model,
                                )
                            )
            if not layer1_tasks:
                if coder_prep is not None and not coder_prep["errors"]:
                    prefix_model = len(models) > 1
                    for run_model in models:
                        for raw in execute_coder_eval(
                            coder_prep, run_model, howl_cmd
                        ):
                            layer1_tasks.append(
                                _normalize_layer_task(
                                    raw,
                                    suite=SUITE_CODER_EVAL,
                                    layer="layer1",
                                    model=run_model,
                                    prefix_model=prefix_model,
                                )
                            )
                elif coder_prep is not None:
                    print(
                        "warning: layer1_harness_lift skipped, coder-eval "
                        "prep failed: "
                        + "; ".join(
                            str(error) for error in coder_prep["errors"]
                        ),
                        file=sys.stderr,
                    )
            layer1_summary = build_summary(layer1_tasks)
            layers["layer1_harness_lift"] = {
                "suite": SUITE_CODER_EVAL,
                "available": bool(layer1_tasks),
                "reason": (
                    None if layer1_tasks else "no Layer 1 tasks produced"
                ),
                "tasks_total": layer1_summary["tasks_total"],
                "tasks_passed": layer1_summary["tasks_passed"],
                "pass_rate": layer1_summary["pass_rate"],
                "weighted_score": layer1_summary["weighted_score"],
            }
            task_results.extend(layer1_tasks)
            resolved_model = resolved_model or _first_resolved_model(layer1_tasks)

            # Layer 2: pack orchestration. A worktree without the runner
            # records the layer as unavailable instead of crashing.
            pack_runner, pack_reason = load_layer_runner(
                "pack_orchestration",
                "benchmarks.pack_orchestration.runner",
                "benchmarks/pack_orchestration/runner.py",
                config,
                REPO_DIR,
            )
            if pack_runner is None:
                print(
                    f"warning: pack-orchestration unavailable: {pack_reason}",
                    file=sys.stderr,
                )
                layers["layer2_pack_orchestration"] = {
                    "suite": SUITE_PACK_ORCHESTRATION,
                    "available": False,
                    "reason": pack_reason,
                    "tasks_total": 0,
                    "tasks_passed": 0,
                    "pass_rate": 0.0,
                    "weighted_score": 0.0,
                }
            else:
                layer2_tasks: list[dict[str, Any]] = []
                for run_model in models:
                    layer2_tasks.extend(
                        _run_layer_and_collect(
                            pack_runner,
                            suite=SUITE_PACK_ORCHESTRATION,
                            layer="layer2",
                            model=run_model,
                            live=args.live,
                            limit=args.limit,
                            home_dir=args.home_dir,
                            items_kw="scenarios",
                            prefix_model=multi_model,
                        )
                    )
                layer2_summary = build_summary(layer2_tasks)
                layers["layer2_pack_orchestration"] = {
                    "suite": SUITE_PACK_ORCHESTRATION,
                    "available": True,
                    "reason": None,
                    "tasks_total": layer2_summary["tasks_total"],
                    "tasks_passed": layer2_summary["tasks_passed"],
                    "pass_rate": layer2_summary["pass_rate"],
                    "weighted_score": layer2_summary["weighted_score"],
                }
                task_results.extend(layer2_tasks)

            # Layer 3: guardrails & skills.
            guard_runner, guard_reason = load_layer_runner(
                "guardrails_skills",
                "benchmarks.guardrails_skills.runner",
                "benchmarks/guardrails_skills/runner.py",
                config,
                REPO_DIR,
            )
            if guard_runner is None:
                print(
                    f"warning: guardrails-skills unavailable: {guard_reason}",
                    file=sys.stderr,
                )
                layers["layer3_guardrails_skills"] = {
                    "suite": SUITE_GUARDRAILS_SKILLS,
                    "available": False,
                    "reason": guard_reason,
                    "tasks_total": 0,
                    "tasks_passed": 0,
                    "pass_rate": 0.0,
                    "weighted_score": 0.0,
                }
            else:
                layer3_tasks: list[dict[str, Any]] = []
                for run_model in models:
                    layer3_tasks.extend(
                        _run_layer_and_collect(
                            guard_runner,
                            suite=SUITE_GUARDRAILS_SKILLS,
                            layer="layer3",
                            model=run_model,
                            live=args.live,
                            limit=args.limit,
                            home_dir=args.home_dir,
                            items_kw="cases",
                            prefix_model=multi_model,
                        )
                    )
                layer3_summary = build_summary(layer3_tasks)
                layers["layer3_guardrails_skills"] = {
                    "suite": SUITE_GUARDRAILS_SKILLS,
                    "available": True,
                    "reason": None,
                    "tasks_total": layer3_summary["tasks_total"],
                    "tasks_passed": layer3_summary["tasks_passed"],
                    "pass_rate": layer3_summary["pass_rate"],
                    "weighted_score": layer3_summary["weighted_score"],
                }
                task_results.extend(layer3_tasks)
    finally:
        after = snapshot_live_state(args.home_dir, watch)
    mutations = diff_live_state(before, after)

    # ---- scorecard, gate, outputs ------------------------------------------
    # A plain legacy invocation (coder-eval / frontier-harness / all without
    # --models, --ab or --live) keeps the exact 12-key scorecard schema;
    # unified runs add their extra keys on top.
    is_legacy_simple = (
        suite in (SUITE_CODER_EVAL, SUITE_FRONTIER, SUITE_ALL)
        and not args.models
        and not args.ab
        and not args.live
    )
    scorecard: dict[str, Any] = {
        "version": version,
        "git_sha": git_info["git_sha"],
        "git_short_sha": git_info["git_short_sha"],
        "git_dirty": git_info["git_dirty"],
        "timestamp_utc": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "suite": suite,
        "model_alias": primary_model,
        "resolved_model": resolved_model or primary_model,
        "dry_run": False,
        "summary": build_summary(task_results),
        "tasks": [_public_task(result) for result in task_results],
    }
    if not is_legacy_simple:
        scorecard["models"] = list(models)
        scorecard["live"] = bool(args.live)
        if layers:
            scorecard["layers"] = layers
        if len(models) > 1 or suite == SUITE_WHOLE_HARNESS:
            scorecard["model_matrix"] = build_model_matrix(task_results, models)
        if args.ab and ab_result is not None:
            scorecard["ab_comparison"] = ab_result
    baseline = load_latest_baseline(baselines_dir, version, suite)
    gate = evaluate_regression_gate(scorecard, baseline, mutations, soft_failures, gate_cfg)
    scorecard["baseline_diff"] = gate

    written = write_outputs(
        scorecard,
        results_dir=results_dir,
        baselines_dir=baselines_dir,
        reports_dir=reports_dir,
        record_baseline=args.record_baseline,
        version=version,
        timestamp=timestamp,
    )

    if args.as_json:
        print(json.dumps(scorecard, indent=2))
    else:
        print(render_terminal_report(scorecard))
        for path in written:
            print(f"wrote {path}")

    if not gate["gate_passed"]:
        for failure in gate["gate_failures"]:
            print(f"gate failure: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
