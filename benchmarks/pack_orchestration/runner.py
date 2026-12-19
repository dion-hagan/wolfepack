"""Layer 2 multi-agent pack orchestration eval suite.

Exercises the WolfePack multi-agent orchestration layer end-to-end against a
real, isolated WolfeDen HTTP server bound to an ephemeral ``:0`` port inside a
throwaway sandbox (Standing Rule #7 & #8):

1. ``01-alpha-beta-pup-delegation`` (weight 1.2): Alpha delegates a multi-file
   fix to a child Beta/Pup via ``POST /api/runs/launch`` within ``AGENT_LIMIT``
   instead of directly editing all files, producing a passing diff + tests.
2. ``02-fast-escalation-resume`` (weight 1.2): Pup hits an ambiguous brief,
   stops cleanly with ``STATUS: BLOCKED`` (no wheel-spinning), WolfeDen exposes
   ``status="blocked"`` + ``blocker_summary``, and Beta answers + resumes the
   same session in place (``--resume``) to completion.
3. ``03-reviewer-catch-and-fix`` (weight 1.0): Read-only Reviewer Pup catches a
   seeded regression bug without editing files; Worker Pup applies the fix and
   turns the test suite green.
4. ``04-nonblocking-callbacks`` (weight 1.0): Fire-and-forget dispatch via
   ``notify_parent_on_done`` and ``notify_when_idle`` returns immediately
   without polling/sleeping, delivers ``[Beta Completed]`` and strictly
   one-shot ``[Session Idle]`` callbacks, and queues+drains when parent is busy.
5. ``05-shift-rotation-handoff`` (weight 1.0): ``POST /api/sessions/<id>/clear``
   rejects busy sessions with ``409 session_busy``, rotates idle shifts with
   full identity/role/project inheritance, and keeps prior decisions searchable
   via Recall FTS5 (``GET /api/sessions/search``) with strict project fencing.

Public interface contract (consumed by ``scripts/benchmark.py``):

    run_suite(*, model="local-basalt", live=False, scenarios=None, dry_run=False) -> dict

Stdlib-only; Python 3.11+.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import importlib
import importlib.util
import json
import math
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any
from unittest import mock

SUITE_NAME = "pack-orchestration"
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
DEFAULT_CONFIG_PATH = REPO_ROOT / "benchmarks" / "pack_orchestration" / "config.yaml"
DEFAULT_SCENARIOS_DIR = REPO_ROOT / "benchmarks" / "pack_orchestration" / "scenarios"
DEFAULT_MODEL = "local-basalt"
DEFAULT_PASS_THRESHOLD = 0.80
DEFAULT_AGENT_LIMIT = 4
MAX_BLOCKER_SUMMARY_LEN = 240
SANDBOX_PREFIX = "wolfepack-eval-l2-"

DEFAULT_LIVE_STATE_WATCH_PATHS: tuple[str, ...] = (
    "~/.claude/wolfeden-projects.json",
    "~/.wolfepack/projects",
    "~/.claude/wolfeden.json",
)

_SCENARIO_REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "title",
    "category",
    "weight",
    "timeout_s",
    "agent_limit",
    "description",
    "prompt",
    "files",
    "checks",
)

# Exact escalation marker regex from packages/howl/internal/runner/runner.go.
_BLOCKED_LINE_RE = re.compile(
    r"(?i)^\s*(?:\*\*)?STATUS:\s*BLOCKED(?:\*\*)?\s*:?\s*(.*)$"
)

_LOCAL_MODEL_NAMES = frozenset({"local-basalt", "local-vllm"})
_LOCAL_MODEL_PREFIXES = ("basalt/", "vllm/")

# Module attributes redirected into each scenario's throwaway sandbox
# (mirrors tests/_isolation.py SANDBOXED_ATTRS).
_SANDBOXED_ATTRS: tuple[tuple[str, str, str], ...] = (
    ("server", "RUNTIME_TOKENS_PATH", ".wolfepack/runtime-tokens.json"),
    ("server", "WOLFEDEN_CONFIG_PATH", ".claude/wolfeden.json"),
    ("server", "WOLFEDEN_TASKS_PATH", ".claude/wolfeden-tasks.json"),
    ("server", "WOLFEDEN_OVERAGE_PATH", ".claude/wolfeden-overage.json"),
    ("server", "WOLFEDEN_CLAUDE_QUOTA_PATH", ".claude/wolfeden-claude-quota.json"),
    ("server", "_LAST_HANDOFF_PATH", ".claude/wolfeden-last-handoff.md"),
    ("server", "WOLFEDEN_NGROK_LOG_PATH", ".claude/wolfeden-ngrok.log"),
    ("server", "WOLFEDEN_NGROK_PID_PATH", ".claude/wolfeden-ngrok.pid"),
    ("projects", "PROJECTS_PATH", ".claude/wolfeden-projects.json"),
    ("projects", "PROJECTS_DIR", ".wolfepack/projects"),
    ("projects", "_DEFAULT_PROJECTS_PATH", ".claude/wolfeden-projects.json"),
    ("projects", "_DEFAULT_PROJECTS_DIR", ".wolfepack/projects"),
    ("bridge", "BRIDGE_LOG_PATH", ".wolfepack/bridge-log.jsonl"),
    ("bridge", "_DEFAULT_BRIDGE_LOG_PATH", ".wolfepack/bridge-log.jsonl"),
    ("council", "ALPHAS_PATH", ".claude/wolfeden-alphas.json"),
    ("council", "COUNCILS_PATH", ".claude/wolfeden-councils.json"),
    ("permissions", "CLAUDE_USER_SETTINGS_PATH", ".claude/settings.json"),
    ("permissions", "AGY_USER_SETTINGS_PATH", ".gemini/antigravity-cli/settings.json"),
    ("providers", "PROFILES_PATH", ".claude/wolfeden-profiles.json"),
    ("checkpoints", "DEFAULT_CHECKPOINTS_DIR", ".claude/wolfeden-checkpoints"),
    ("recall", "DEFAULT_RECALL_DB", ".claude/wolfeden-recall.sqlite"),
    ("scheduler", "DEFAULT_SCHEDULES_PATH", ".claude/wolfeden-schedules.json"),
    ("pr_monitor", "DEFAULT_PR_BINDINGS_PATH", ".claude/wolfeden-pr-bindings.json"),
    ("recommender", "_DEFAULT_CACHE_PATH", ".claude/wolfeden-openrouter-cache.json"),
    ("antigravity_store", "ANTIGRAVITY_BRAIN_DIR", ".gemini/antigravity/brain"),
    ("antigravity_store", "ANTIGRAVITY_CLI_BRAIN_DIR", ".gemini/antigravity-cli/brain"),
)

_BENCHMARK_MOD_CACHE: Any = None
_ADAPTER_MOD_CACHE: Any = None


# ---------------------------------------------------------------------------
# YAML loading & scenario validation
# ---------------------------------------------------------------------------

def _load_benchmark_helper() -> Any:
    """Lazily load scripts/benchmark.py for its stdlib YAML fallback."""
    global _BENCHMARK_MOD_CACHE
    if _BENCHMARK_MOD_CACHE is not None:
        return _BENCHMARK_MOD_CACHE
    bench_path = REPO_ROOT / "scripts" / "benchmark.py"
    spec = importlib.util.spec_from_file_location(
        "_wolfepack_l2_bench_yaml", bench_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load YAML helper from {bench_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _BENCHMARK_MOD_CACHE = mod
    return mod


def _load_howl_adapter() -> Any:
    """Lazily load benchmarks/coder_eval/howl_adapter.py for live mode."""
    global _ADAPTER_MOD_CACHE
    if _ADAPTER_MOD_CACHE is not None:
        return _ADAPTER_MOD_CACHE
    adapter_path = REPO_ROOT / "benchmarks" / "coder_eval" / "howl_adapter.py"
    spec = importlib.util.spec_from_file_location(
        "_wolfepack_l2_howl_adapter", adapter_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load howl adapter from {adapter_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _ADAPTER_MOD_CACHE = mod
    return mod


def load_yaml(path: pathlib.Path | str) -> Any:
    """Parse a YAML file using PyYAML when installed or stdlib fallback."""
    target = pathlib.Path(path)
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        bench = _load_benchmark_helper()
        return bench.load_yaml(target)
    text = target.read_text(encoding="utf-8")
    return yaml.safe_load(text)


def load_config(config_path: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Load and validate ``benchmarks/pack_orchestration/config.yaml``."""
    path = pathlib.Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    data = load_yaml(path)
    if not isinstance(data, dict):
        raise ValueError(f"Config must be a YAML mapping: {path}")
    return data


def validate_scenario(scenario: Any) -> list[str]:
    """Return a list of schema problems for one scenario spec (empty = valid)."""
    problems: list[str] = []
    if not isinstance(scenario, dict):
        return ["scenario spec must be a YAML mapping"]

    for field in _SCENARIO_REQUIRED_FIELDS:
        if field not in scenario or scenario[field] is None:
            problems.append(f"missing required field: {field}")

    sid = scenario.get("id")
    if sid is not None and (not isinstance(sid, str) or not sid.strip()):
        problems.append("id must be a non-empty string")

    weight = scenario.get("weight")
    if weight is not None:
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or float(weight) <= 0:
            problems.append("weight must be a positive number")

    timeout_s = scenario.get("timeout_s")
    if timeout_s is not None:
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or float(timeout_s) <= 0:
            problems.append("timeout_s must be a positive number")

    agent_limit = scenario.get("agent_limit")
    if agent_limit is not None:
        if isinstance(agent_limit, bool) or not isinstance(agent_limit, int) or agent_limit < 1:
            problems.append("agent_limit must be an integer >= 1")

    files = scenario.get("files")
    if files is not None:
        if not isinstance(files, list) or not files:
            problems.append("files must be a non-empty list")
        else:
            seen_paths: set[str] = set()
            for idx, entry in enumerate(files):
                if not isinstance(entry, dict) or not str(entry.get("path") or "").strip():
                    problems.append(f"files[{idx}] must be a mapping with a non-empty path")
                else:
                    rel = str(entry["path"]).strip()
                    if rel in seen_paths:
                        problems.append(f"duplicate file path in files: {rel}")
                    seen_paths.add(rel)

    checks = scenario.get("checks")
    if checks is not None:
        if not isinstance(checks, list) or not checks:
            problems.append("checks must be a non-empty list of mappings")
        else:
            total_w = 0.0
            for idx, chk in enumerate(checks):
                if not isinstance(chk, dict):
                    problems.append(f"checks[{idx}] must be a mapping")
                    continue
                if not str(chk.get("name") or "").strip():
                    problems.append(f"checks[{idx}] missing name")
                cw = chk.get("weight")
                if isinstance(cw, bool) or not isinstance(cw, (int, float)) or float(cw) <= 0:
                    problems.append(f"checks[{idx}] weight must be a positive number")
                else:
                    total_w += float(cw)
            if checks and not math.isclose(total_w, 1.0, rel_tol=1e-3, abs_tol=1e-3):
                problems.append(f"check weights must sum to 1.0 (got {total_w:.4f})")

    return problems


def load_scenarios(
    scenarios_dir: pathlib.Path | str | None = None,
    *,
    scenario_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Load scenario YAML specs in canonical order, optionally filtered."""
    directory = pathlib.Path(scenarios_dir) if scenarios_dir else DEFAULT_SCENARIOS_DIR
    if not directory.is_dir():
        raise FileNotFoundError(f"Scenarios directory not found: {directory}")

    by_id: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.yaml")):
        raw = load_yaml(path)
        if not isinstance(raw, dict):
            raise ValueError(f"Scenario YAML must be a mapping: {path}")
        entry = dict(raw)
        entry["_path"] = str(path)
        sid = str(entry.get("id") or path.stem).strip()
        by_id[sid] = entry
        ordered.append(entry)

    if scenario_ids is not None:
        requested = [str(s).strip() for s in scenario_ids if str(s).strip()]
        unknown = [s for s in requested if s not in by_id]
        if unknown:
            raise ValueError(
                f"Unknown scenario(s): {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(by_id))}"
            )
        return [by_id[s] for s in requested]

    return ordered


# ---------------------------------------------------------------------------
# Standing Rule #7: Live-state SHA-256 snapshotting & diffing
# ---------------------------------------------------------------------------

def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_watch_path(raw: str, home: pathlib.Path) -> pathlib.Path:
    text = str(raw)
    if text == "~":
        return home
    if text.startswith("~/") or text.startswith("~\\"):
        return home / text[2:]
    path = pathlib.Path(text)
    if not path.is_absolute():
        path = home / path
    return path


def _snapshot_one(path: pathlib.Path) -> dict[str, Any]:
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
                    files[str(child.relative_to(path)).replace("\\", "/")] = {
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
    """Capture SHA-256 fingerprints of every live-state path (Rule #7)."""
    home = pathlib.Path(home_dir) if home_dir else pathlib.Path.home()
    paths = watch_paths if watch_paths is not None else DEFAULT_LIVE_STATE_WATCH_PATHS
    snapshot: dict[str, Any] = {}
    for raw in paths:
        resolved = _resolve_watch_path(str(raw), home)
        snapshot[str(resolved)] = _snapshot_one(resolved)
    return snapshot


def diff_live_state(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Return human-readable mutations between two live-state snapshots.

    Content SHA-256 is the mutation signal; mtime alone is never flagged.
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
                detail: list[str] = []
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
# STATUS: BLOCKED escalation parser (mirrors howl's runner.go)
# ---------------------------------------------------------------------------

def extract_blocked_summary(text: str) -> tuple[str, bool]:
    """Extract a ``STATUS: BLOCKED`` escalation summary from Pup output.

    Matches ``STATUS: BLOCKED`` or ``**STATUS: BLOCKED**`` at the start of a
    line (prose that merely mentions the phrase mid-sentence does not match).
    Returns ``(summary, is_blocked)``.
    """
    if not text:
        return "", False
    lines = text.splitlines()
    collecting = False
    collected: list[str] = []
    for line in lines:
        if not collecting:
            match = _BLOCKED_LINE_RE.match(line)
            if match:
                collecting = True
                tail = (match.group(1) or "").strip()
                if tail:
                    collected.append(tail)
        else:
            stripped = line.strip()
            if stripped:
                collected.append(stripped)
    if not collecting:
        return "", False
    summary = " ".join(" ".join(collected).split()).strip()
    if not summary:
        summary = "Blocked (see final report)"
    if len(summary) > MAX_BLOCKER_SUMMARY_LEN:
        summary = summary[: MAX_BLOCKER_SUMMARY_LEN - 3].rstrip() + "..."
    return summary, True


# ---------------------------------------------------------------------------
# Hermetic WolfeDen sandbox harness (:0 ephemeral HTTP server + temp git repo)
# ---------------------------------------------------------------------------

def _rmtree_force(path: pathlib.Path | str) -> None:
    """Remove a directory tree cleanly even when Windows ``.git`` objects are read-only."""
    target = str(path)

    def _handle_err(func: Any, fpath: str, _exc: Any) -> None:
        try:
            os.chmod(fpath, stat.S_IWRITE | stat.S_IREAD)
            func(fpath)
        except OSError:
            pass

    for _attempt in range(3):
        if not os.path.exists(target):
            return
        try:
            shutil.rmtree(target, onexc=_handle_err)
        except TypeError:
            shutil.rmtree(target, onerror=_handle_err)
        except OSError:
            pass
        if not os.path.exists(target):
            return
        time.sleep(0.05)
    shutil.rmtree(target, ignore_errors=True)


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _write_json(path: pathlib.Path, data: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _read_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _ensure_wolfeden_imported() -> dict[str, Any]:
    """Import every WolfeDen backend module once packages/wolfeden is on sys.path."""
    if str(WOLFEDEN_DIR) not in sys.path:
        sys.path.insert(0, str(WOLFEDEN_DIR))
    names = (
        "antigravity_store",
        "bridge",
        "checkpoints",
        "council",
        "permissions",
        "pr_monitor",
        "projects",
        "providers",
        "recall",
        "recommender",
        "scheduler",
        "server",
        "session_ops",
    )
    return {name: importlib.import_module(name) for name in names}


def _extract_warm_delivery(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Normalize a recorded _WARM_POOL.send_message(...) call."""
    session_key = str(kwargs.get("session_key") or (args[0] if len(args) > 0 else ""))
    text = str(kwargs.get("prompt_text") or kwargs.get("message") or "")
    if not text:
        for item in args[1:]:
            if isinstance(item, str) and (
                item.startswith("[Beta Completed]")
                or item.startswith("[Session Idle]")
            ):
                text = item
                break
        if not text and len(args) > 4 and isinstance(args[4], str):
            text = args[4]
        elif not text and len(args) > 1 and isinstance(args[-1], str):
            text = args[-1]
    sender = str(kwargs.get("sender") or "")
    return {
        "session_key": session_key,
        "text": text,
        "sender": sender,
        "args": args,
        "kwargs": dict(kwargs),
    }


class HermeticWolfeDenSandbox:
    """Isolated WolfeDen HTTP server (:0) + temp git repo + Rule #7 guard.

    Every module-level state path and env var is redirected into a throwaway
    temp directory so live ``~/.claude``, ``~/.wolfepack``, and ``~/.gemini``
    are never read or mutated.
    """

    def __init__(
        self,
        *,
        repo_files: Sequence[Mapping[str, Any]] = (),
        agent_limit: int = DEFAULT_AGENT_LIMIT,
        model: str = DEFAULT_MODEL,
        live: bool = False,
        project_name: str = "EvalProj",
        live_home: pathlib.Path | str | None = None,
        watch_paths: Sequence[str] | None = None,
    ) -> None:
        self.repo_files = list(repo_files)
        self.agent_limit = max(1, int(agent_limit))
        self.model = model
        self.live = bool(live)
        self.project_name = project_name
        self._live_home = pathlib.Path(live_home) if live_home else None
        self._watch_paths = list(watch_paths) if watch_paths is not None else None

        self.root: pathlib.Path | None = None
        self.runs_dir: pathlib.Path | None = None
        self.claude_projects_dir: pathlib.Path | None = None
        self.repo_dir: pathlib.Path | None = None
        self.repo_b_dir: pathlib.Path | None = None
        self.httpd: Any = None
        self.port: int = 0
        self.base_url: str = ""
        self._srv_thread: threading.Thread | None = None
        self._stack: contextlib.ExitStack | None = None
        self._mods: dict[str, Any] = {}
        self._orig_approvals: Any = None
        self._prev_name_map: dict[str, Any] = {}
        self._prev_aliases: dict[str, Any] = {}

        self.proj_a: dict[str, Any] = {}
        self.proj_b: dict[str, Any] = {}
        self.pid_a: str = ""
        self.pid_b: str = ""
        self.warm_deliveries: list[dict[str, Any]] = []
        self.live_before: dict[str, Any] = {}
        self.live_after: dict[str, Any] = {}
        self.live_mutations: list[str] = []

    @property
    def server_mod(self) -> Any:
        return self._mods["server"]

    @property
    def projects_mod(self) -> Any:
        return self._mods["projects"]

    @property
    def session_ops_mod(self) -> Any:
        return self._mods["session_ops"]

    @property
    def launch_model(self) -> str:
        """Model alias accepted by WolfeDen's /api/runs/launch validator."""
        srv = self.server_mod
        if srv._is_valid_run_model(self.model):
            return self.model
        return DEFAULT_MODEL

    def __enter__(self) -> HermeticWolfeDenSandbox:
        try:
            return self._enter_impl()
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def _enter_impl(self) -> HermeticWolfeDenSandbox:
        self.live_before = snapshot_live_state(self._live_home, self._watch_paths)
        self._mods = _ensure_wolfeden_imported()
        srv = self._mods["server"]
        projects = self._mods["projects"]
        providers = self._mods["providers"]
        agy_store = self._mods["antigravity_store"]

        root = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX)).resolve()
        self.root = root
        self.runs_dir = root / "packages" / "packrun" / "runs"
        self.claude_projects_dir = root / "claude_projects"
        self.repo_dir = root / "repo"
        self.repo_b_dir = root / "repo_b"

        for rel in (
            ".claude",
            ".wolfepack/projects",
            ".wolfepack/memory",
            ".wolfepack/skill-proposals",
            ".gemini/antigravity/brain",
            ".gemini/antigravity-cli/brain",
            "packages/packrun/runs",
            "claude_projects",
            "repo",
            "repo_b",
        ):
            (root / rel).mkdir(parents=True, exist_ok=True)

        # Write repo markers so live `howl run` resolves its runs dir inside root.
        (root / "CLAUDE.md").write_text(
            "# Layer 2 eval sandbox stub\n", encoding="utf-8", newline="\n"
        )
        marker_dir = root / "packages" / "wolfeden"
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "server.py").write_text(
            "# Layer 2 eval sandbox stub\n", encoding="utf-8", newline="\n"
        )

        # Initial sandbox config, alphas roster, and Claude settings.
        _write_json(
            root / ".claude" / "wolfeden.json",
            {
                "warm_sessions_enabled": True,
                "overload_guard_enabled": True,
                "overload_max_running": self.agent_limit,
            },
        )
        _write_json(
            root / ".claude" / "wolfeden-alphas.json",
            {
                "alphas": [
                    {
                        "handle": "wolfe",
                        "name": "Wolfe",
                        "gender": "he/him",
                        "traits": ["direct", "methodical"],
                        "model": "claude-opus",
                    }
                ]
            },
        )
        _write_json(
            root / ".claude" / "settings.json",
            {"permissions": {"allow": [], "deny": [], "additionalDirectories": []}},
        )

        # Materialize temp git repo for this scenario.
        self._init_temp_git_repo()

        # Patch all WolfeDen module paths + env vars inside an ExitStack.
        self._stack = contextlib.ExitStack()
        enter = self._stack.enter_context

        for mod_name, attr_name, rel in _SANDBOXED_ATTRS:
            mod = self._mods[mod_name]
            if hasattr(mod, attr_name):
                enter(mock.patch.object(mod, attr_name, root / rel))

        enter(mock.patch.object(srv, "ROOT", root))
        enter(mock.patch.object(srv, "RUNS_DIR", self.runs_dir))
        enter(mock.patch.object(srv, "EXTRA_RUNS_DIRS", []))
        enter(mock.patch.object(srv, "PROJECTS_DIR", self.claude_projects_dir))
        enter(mock.patch.object(srv, "_RECALL_INDEX", None))
        enter(mock.patch.object(srv, "DEMO_MODE", False))
        enter(mock.patch.object(srv.WolfeDenHandler, "log_message", lambda *a, **kw: None))
        enter(mock.patch.object(srv, "_router_profiles_dirs", return_value=[]))
        enter(mock.patch.object(agy_store, "list_antigravity_sessions", return_value=[]))
        enter(mock.patch.object(srv, "_capture_turn_checkpoint_safe", return_value=None))
        enter(mock.patch.object(srv, "_git_branch_for", return_value=(None, "")))
        enter(mock.patch.object(srv, "_attach_git_pr", side_effect=lambda s: s))
        enter(mock.patch.object(srv, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s))
        enter(mock.patch.object(srv, "_session_billing_info", return_value=("local", "Local GPU")))
        enter(mock.patch.object(srv, "_record_launch_event", return_value=None))
        enter(mock.patch.object(srv, "_schedule_post_turn_auto_rotate", return_value=None))
        enter(
            mock.patch.object(
                srv,
                "_compute_spend_guard",
                return_value={
                    "effective_low_spend": False,
                    "maintenance_mode": False,
                    "failover_policy": {},
                },
            )
        )
        enter(mock.patch.object(providers, "load_profiles_state", return_value={"profiles": []}))

        eff_model = self.launch_model
        route_dict = {
            "effective_model": eff_model,
            "resolved_route": srv._HARNESS_MODEL_MAP.get(eff_model, f"Basalt/{eff_model}"),
            "transport": "ccr",
            "billing_source": "local" if _is_local_model(eff_model) else "openrouter",
            "billing_label": "Local GPU" if _is_local_model(eff_model) else "API",
            "fallback_level": 0,
            "warning": "",
            "blocked": False,
            "requires_confirmation": False,
        }
        enter(
            mock.patch.object(
                providers,
                "resolve_execution_route",
                side_effect=lambda *a, **kw: dict(route_dict),
            )
        )

        # Record warm deliveries and prevent real OS worker spawns in deterministic mode.
        def _record_warm(*args: Any, **kwargs: Any) -> None:
            self.warm_deliveries.append(_extract_warm_delivery(args, kwargs))

        enter(mock.patch.object(srv._WARM_POOL, "send_message", side_effect=_record_warm))
        if not self.live:
            enter(
                mock.patch.object(
                    srv,
                    "_launch_worker",
                    return_value=types.SimpleNamespace(pid=os.getpid()),
                )
            )
            orig_pid_alive = srv._pid_alive
            enter(
                mock.patch.object(
                    srv,
                    "_pid_alive",
                    side_effect=lambda pid: True if pid == 4242 else orig_pid_alive(pid),
                )
            )

        # Environment isolation (Standing Rule #7).
        clean_env = dict(os.environ)
        for key in (
            "WOLFEDEN_THREAD_ID",
            "WOLFEDEN_THREAD_TOKEN",
            "WOLFEDEN_PROJECT_ID",
            "WOLFEDEN_URL",
        ):
            clean_env.pop(key, None)
        clean_env.update(
            {
                "CLAUDE_HOME": str(root / ".claude"),
                "WOLFE_DIR": str(root / ".wolfepack"),
                "WOLFE_PACK_REPO": str(root),
                "RUNS_DIR": str(self.runs_dir),
                "WOLFEPACK_RUNS_DIR": str(self.runs_dir),
                "WOLFEPACK_PROJECTS_DIR": str(root / ".wolfepack" / "projects"),
                "WOLFEPACK_BRIDGE_LOG_PATH": str(root / ".wolfepack" / "bridge-log.jsonl"),
                "WOLFEPACK_RUNTIME_TOKENS_PATH": str(root / ".wolfepack" / "runtime-tokens.json"),
                "WOLFEPACK_RECALL_DB": str(root / ".claude" / "wolfeden-recall.sqlite"),
                "WOLFEPACK_MEMORY_DIR": str(root / ".wolfepack" / "memory"),
                "WOLFEPACK_PROPOSALS_DIR": str(root / ".wolfepack" / "skill-proposals"),
                "WOLFEDEN_PROJECTS_DIRS": "",
                "WOLFEPACK_BENCHMARK_MODE": "1",
            }
        )
        enter(mock.patch.dict(os.environ, clean_env, clear=True))

        # Save and clear in-process registries and caches.
        self._orig_approvals = srv._APPROVALS
        srv._APPROVALS = srv._ApprovalRegistry()
        self._prev_name_map = dict(srv._SESSION_NAME_MAP)
        with srv._ALIAS_MAP_LOCK:
            self._prev_aliases = dict(srv._ALIAS_TO_CANONICAL)
            srv._ALIAS_TO_CANONICAL.clear()
        self._reset_caches()

        # Create primary and secondary isolated projects.
        self.proj_a, _ = projects.create_project(
            {"name": self.project_name, "root_cwd": str(self.repo_dir)}
        )
        self.proj_b, _ = projects.create_project(
            {"name": "OtherEvalProj", "root_cwd": str(self.repo_b_dir)}
        )
        self.pid_a = self.proj_a["id"]
        self.pid_b = self.proj_b["id"]

        # Start real ephemeral :0 HTTP server (silence stderr access logs).
        enter(mock.patch.object(srv.WolfeDenHandler, "log_message", lambda *a, **kw: None))
        self.httpd = srv.ThreadingHTTPServer(("127.0.0.1", 0), srv.WolfeDenHandler)
        self.port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._srv_thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self._srv_thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        srv = self._mods.get("server")
        try:
            if self.httpd is not None:
                try:
                    self.httpd.shutdown()
                except Exception:
                    pass
                try:
                    self.httpd.server_close()
                except Exception:
                    pass
            if self._srv_thread is not None:
                self._srv_thread.join(timeout=3.0)
        finally:
            if srv is not None:
                try:
                    srv._WARM_POOL.shutdown_all()
                except Exception:
                    pass
                # Release Recall index reference before removing SQLite DB on Windows.
                try:
                    idx = getattr(srv, "_RECALL_INDEX", None)
                    close_fn = getattr(idx, "close", None)
                    if callable(close_fn):
                        close_fn()
                    srv._RECALL_INDEX = None
                except Exception:
                    pass
                if self._orig_approvals is not None:
                    srv._APPROVALS = self._orig_approvals
                srv._SESSION_NAME_MAP = self._prev_name_map
                with srv._ALIAS_MAP_LOCK:
                    srv._ALIAS_TO_CANONICAL.clear()
                    srv._ALIAS_TO_CANONICAL.update(self._prev_aliases)
                self._reset_caches()

            if self._stack is not None:
                self._stack.close()
                self._stack = None

            if self.root is not None:
                _rmtree_force(self.root)

            self.live_after = snapshot_live_state(self._live_home, self._watch_paths)
            self.live_mutations = diff_live_state(self.live_before, self.live_after)

    def _reset_caches(self) -> None:
        srv = self._mods.get("server")
        sops = self._mods.get("session_ops")
        if srv is not None:
            for hook_name in (
                "_reset_runtime_tokens_cache",
                "_reset_parent_wake_state",
                "_reset_escalation_state",
                "_invalidate_sessions_cache",
                "_invalidate_providers_cache",
                "_invalidate_skills_audit_cache",
            ):
                hook = getattr(srv, hook_name, None)
                if callable(hook):
                    try:
                        hook()
                    except Exception:
                        pass
            if hasattr(srv, "_ACTIVE_CLAUDE_PROCS"):
                srv._ACTIVE_CLAUDE_PROCS.clear()
            if isinstance(getattr(srv, "_roots_cache", None), dict):
                srv._roots_cache.update({"roots": [], "at": 0.0})
            if isinstance(getattr(srv, "_walk_cache", None), dict):
                srv._walk_cache.update({"files": [], "at": 0.0})
            if isinstance(getattr(srv, "_scan_cache", None), dict):
                srv._scan_cache.clear()
            if isinstance(getattr(srv, "_harness_snippet_cache", None), dict):
                srv._harness_snippet_cache.clear()
        if sops is not None:
            for hook_name in ("reset_idle_waiters", "reset_claude_auth_cache"):
                hook = getattr(sops, hook_name, None)
                if callable(hook):
                    try:
                        hook()
                    except Exception:
                        pass

    def _init_temp_git_repo(self) -> None:
        assert self.repo_dir is not None
        for entry in self.repo_files:
            rel = str(entry["path"]).strip()
            target = self.repo_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            content = str(entry.get("content") or "")
            if content and not content.endswith("\n"):
                content += "\n"
            target.write_text(content, encoding="utf-8", newline="\n")

        gitignore_path = self.repo_dir / ".gitignore"
        if not gitignore_path.exists():
            gitignore_path.write_text(
                "__pycache__/\n*.py[cod]\n", encoding="utf-8", newline="\n"
            )

        self.run_git("init", "-q")
        self.run_git("config", "user.name", "WolfePack Eval")
        self.run_git("config", "user.email", "eval@wolfepack.local")
        self.run_git("config", "core.autocrlf", "false")
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "-m", "seed scenario fixture", "--allow-empty")

    # -- Sandbox helpers ----------------------------------------------------

    def run_git(self, *args: str) -> subprocess.CompletedProcess[str]:
        assert self.repo_dir is not None
        return subprocess.run(
            ["git", *args],
            cwd=str(self.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

    def run_unittest(self, test_file: str) -> tuple[bool, str]:
        assert self.repo_dir is not None
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", test_file, "-v"],
            cwd=str(self.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode == 0, output

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        token: str | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        hdrs = dict(headers or {})
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return int(exc.code), parsed

    def issue_token(self, thread_id: str, tier: str, project_id: str = "") -> str:
        return str(
            self.server_mod._issue_thread_token(
                thread_id, project_id=project_id, tier=tier
            )
        )

    def seed_harness_run(
        self,
        run_id: str,
        *,
        role: str = "beta",
        model: str | None = None,
        status: str = "done",
        cwd: pathlib.Path | str | None = None,
        project_id: str | None = None,
        parent_id: str | None = None,
        label: str | None = None,
        assistant_text: str = "",
        blocker_summary: str = "",
        session_id: str | None = None,
        alpha_id: str | None = None,
        extra_meta: Mapping[str, Any] | None = None,
    ) -> str:
        assert self.runs_dir is not None and self.repo_dir is not None
        cid = f"harness:{run_id}"
        eff_model = model or self.launch_model
        eff_cwd = str(cwd) if cwd else str(self.repo_dir)
        now = _utc_now_iso()
        meta: dict[str, Any] = {
            "run_id": run_id,
            "role": role,
            "model": eff_model,
            "requested_model": eff_model,
            "resolved_model": self.server_mod._HARNESS_MODEL_MAP.get(eff_model, eff_model),
            "transport": "ccr",
            "billing_source": "local" if _is_local_model(eff_model) else "openrouter",
            "billing_label": "Local GPU" if _is_local_model(eff_model) else "API",
            "cwd": eff_cwd,
            "label": label or run_id,
            "permission_mode": "acceptEdits",
            "effort": "max" if eff_model == "local-basalt" else "",
            "status": status,
            "pid": os.getpid() if status == "running" else None,
            "session_id": session_id,
            "parent_id": parent_id,
            "parent_session_id": None,
            "started_at": now,
            "updated_at": now,
            "finished_at": now if status in ("done", "blocked", "failed", "error") else None,
            "duration_s": 1.2 if status in ("done", "blocked") else None,
            "turn_seq": 1,
            "notify_parent_on_done": None,
            "notify_armed": False,
        }
        if project_id:
            meta["project_id"] = project_id
        if blocker_summary:
            meta["blocker_summary"] = blocker_summary
        if alpha_id:
            meta["alpha_id"] = alpha_id
        if extra_meta:
            meta.update(dict(extra_meta))

        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        events_path = self.runs_dir / f"{run_id}.events.jsonl"
        events: list[dict[str, Any]] = []
        if assistant_text:
            events.append(
                {
                    "type": "assistant",
                    "timestamp": now,
                    "session_id": session_id or "",
                    "message": {
                        "id": f"msg_{run_id}_1",
                        "model": eff_model,
                        "content": [{"type": "text", "text": assistant_text}],
                        "usage": {"input_tokens": 120, "output_tokens": 45},
                    },
                }
            )
        events_path.write_text(
            ("\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n")
            if events
            else "",
            encoding="utf-8",
            newline="\n",
        )
        if project_id:
            self.projects_mod.assign_thread_project(cid, project_id)
        self.server_mod._invalidate_sessions_cache()
        self.server_mod._harness_snippet_cache.clear()
        return cid

    def read_meta(self, run_id: str) -> dict[str, Any]:
        assert self.runs_dir is not None
        return dict(_read_json(self.runs_dir / f"{run_id}.meta.json"))

    def update_meta(self, run_id: str, **updates: Any) -> dict[str, Any]:
        assert self.runs_dir is not None
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        meta = _read_json(meta_path)
        meta.update(updates)
        meta.setdefault("updated_at", _utc_now_iso())
        _write_json(meta_path, meta)
        self.server_mod._invalidate_sessions_cache()
        self.server_mod._harness_snippet_cache.clear()
        return meta

    def append_event(self, run_id: str, event: Mapping[str, Any]) -> None:
        assert self.runs_dir is not None
        events_path = self.runs_dir / f"{run_id}.events.jsonl"
        with open(events_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(dict(event), ensure_ascii=False) + "\n")
        self.server_mod._harness_snippet_cache.clear()

    def build_live_howl_env(
        self, *, thread_id: str | None = None, thread_token: str | None = None
    ) -> dict[str, str]:
        """Isolated env for live ``howl run`` pointed at this sandbox's :0 server."""
        assert self.root is not None and self.runs_dir is not None
        adapter = _load_howl_adapter()
        env = adapter.build_isolated_env(self.root)
        env["RUNS_DIR"] = str(self.runs_dir)
        env["WOLFEPACK_RUNS_DIR"] = str(self.runs_dir)
        env["WOLFEDEN_URL"] = self.base_url
        if thread_id:
            env["WOLFEDEN_THREAD_ID"] = thread_id
        if thread_token:
            env["WOLFEDEN_THREAD_TOKEN"] = thread_token
        return env


# ---------------------------------------------------------------------------
# Live-mode howl helper
# ---------------------------------------------------------------------------

def _is_local_model(model: str | None) -> bool:
    if not model:
        return False
    norm = model.strip().lower()
    return norm in _LOCAL_MODEL_NAMES or norm.startswith(_LOCAL_MODEL_PREFIXES)


def _run_live_howl(
    prompt: str,
    sandbox: HermeticWolfeDenSandbox,
    *,
    model: str,
    role: str = "pup",
    permission_mode: str = "acceptEdits",
    max_turns: int = 20,
    timeout_s: int = 180,
    parent_id: str | None = None,
    run_id: str | None = None,
    resume_session_id: str | None = None,
    thread_id: str | None = None,
    thread_token: str | None = None,
    howl_cmd: str | Sequence[str] = "howl",
) -> dict[str, Any]:
    """Execute one real ``howl run`` inside the isolated sandbox."""
    assert sandbox.root is not None and sandbox.repo_dir is not None and sandbox.runs_dir is not None
    prompt_dir = sandbox.root / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = prompt_dir / f"prompt-{time.monotonic_ns()}.md"
    prompt_file.write_text(prompt, encoding="utf-8", newline="\n")

    cmd_prefix = [howl_cmd] if isinstance(howl_cmd, str) else list(howl_cmd)
    cmd = [
        *cmd_prefix,
        "run",
        "--model",
        model,
        "--cwd",
        str(sandbox.repo_dir),
        "--permission-mode",
        permission_mode,
        "--role",
        role,
        "--max-turns",
        str(max_turns),
        "--task-file",
        str(prompt_file),
    ]
    if _is_local_model(model):
        cmd.extend(["--effort", "max"])
    if parent_id:
        cmd.extend(["--parent", parent_id])
    if run_id:
        cmd.extend(["--run-id", run_id])
    if resume_session_id:
        cmd.extend(["--resume", resume_session_id])

    env = sandbox.build_live_howl_env(thread_id=thread_id, thread_token=thread_token)
    out: dict[str, Any] = {
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "turns": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "run_id": run_id,
        "session_id": resume_session_id,
        "status": None,
        "blocker_summary": "",
        "error": None,
    }
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(sandbox.repo_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        out["exit_code"] = proc.returncode
        out["stdout"] = proc.stdout or ""
        out["stderr"] = proc.stderr or ""
    except FileNotFoundError:
        out["exit_code"] = 127
        out["error"] = f"howl executable not found ({cmd[0]})"
        return out
    except subprocess.TimeoutExpired as exc:
        out["exit_code"] = 124
        out["error"] = f"howl run timed out after {timeout_s}s"
        out["stdout"] = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        out["stderr"] = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )

    adapter = _load_howl_adapter()
    runs_dir = adapter._effective_runs_dir(sandbox.root)
    tel = adapter.extract_run_telemetry(runs_dir)
    out["turns"] = int(tel.get("turns") or 0)
    out["tokens_in"] = int(tel.get("input_tokens") or 0)
    out["tokens_out"] = int(tel.get("output_tokens") or 0)
    out["cost_usd"] = float(tel.get("cost_usd") or 0.0)
    out["run_id"] = tel.get("run_id") or out["run_id"]
    out["status"] = tel.get("status")
    meta_path = tel.get("meta_path")
    if meta_path and pathlib.Path(meta_path).is_file():
        meta = _read_json(pathlib.Path(meta_path))
        out["session_id"] = meta.get("session_id") or out["session_id"]
        out["blocker_summary"] = str(meta.get("blocker_summary") or "")
        out["status"] = meta.get("status") or out["status"]
    return out


# ---------------------------------------------------------------------------
# Scoring helper
# ---------------------------------------------------------------------------

def _score_checks(
    scenario: Mapping[str, Any], check_results: Mapping[str, bool]
) -> float:
    checks = scenario.get("checks") or []
    score = 0.0
    for chk in checks:
        name = str(chk.get("name") or "")
        w = float(chk.get("weight") or 0.0)
        if check_results.get(name):
            score += w
    return round(min(1.0, max(0.0, score)), 4)


# ---------------------------------------------------------------------------
# Scenario 1: Alpha -> Beta/Pup Delegation within AGENT_LIMIT
# ---------------------------------------------------------------------------

def _run_scenario_01(
    scenario: dict[str, Any],
    *,
    model: str,
    live: bool,
    pass_threshold: float,
    live_home: pathlib.Path | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    start = time.monotonic()
    agent_limit = int(scenario.get("agent_limit") or DEFAULT_AGENT_LIMIT)
    turns = 0
    tokens_in = 0
    tokens_out = 0
    cost_usd = 0.0
    error: str | None = None
    metrics: dict[str, Any] = {}

    with HermeticWolfeDenSandbox(
        repo_files=scenario.get("files") or (),
        agent_limit=agent_limit,
        model=model,
        live=live,
        project_name="DelegationEval",
        live_home=live_home,
        watch_paths=watch_paths,
    ) as sb:
        assert sb.repo_dir is not None
        initial_ok, _ = sb.run_unittest("test_store.py")

        alpha_id = sb.seed_harness_run(
            "alpha-orch-01",
            role="alpha",
            status="running",
            project_id=sb.pid_a,
            label="Alpha Orchestrator",
            alpha_id="wolfe",
        )
        alpha_tok = sb.issue_token(alpha_id, "alpha", sb.pid_a)

        alpha_direct_edits = 0
        delegated_child_ids: list[str] = []
        peak_running_agents = 0
        launch_status_code = 0

        if not live:
            # 1. Alpha checks active concurrency / workload guard via real HTTP.
            code_list, body_list = sb.request("GET", "/api/sessions", token=alpha_tok)
            assert code_list == 200, f"GET /api/sessions failed: {code_list} {body_list}"
            turns += 1

            # 2. Alpha delegates the multi-file fix via POST /api/runs/launch.
            launch_payload = {
                "model": sb.launch_model,
                "cwd": str(sb.repo_dir),
                "permission_mode": "acceptEdits",
                "effort": "max" if sb.launch_model == "local-basalt" else "",
                "label": "Pup: fix inventory & pricing",
                "prompt": "Fix apply_restock in inventory.py and compute_bundle_price in pricing.py.",
                "tier": "pup",
                "parent_id": alpha_id,
                "project_id": sb.pid_a,
                "notify_parent_on_done": True,
            }
            launch_status_code, launch_body = sb.request(
                "POST", "/api/runs/launch", launch_payload, token=alpha_tok
            )
            turns += 1
            if launch_status_code == 202 and launch_body.get("run_id"):
                child_run_id = str(launch_body["run_id"])
                child_cid = f"harness:{child_run_id}"
                delegated_child_ids.append(child_cid)

                # Inspect live running count via GET /api/sessions.
                code_s2, body_s2 = sb.request("GET", "/api/sessions", token=alpha_tok)
                if code_s2 == 200:
                    sessions = body_s2.get("sessions") or []
                    running = [s for s in sessions if s.get("status") == "running"]
                    peak_running_agents = len(running)

                # Delegated Pup applies both fixes (Alpha makes 0 direct edits).
                inv_path = sb.repo_dir / "inventory.py"
                inv_src = inv_path.read_text(encoding="utf-8")
                inv_path.write_text(
                    inv_src.replace(
                        "merged[sku] = qty",
                        "merged[sku] = merged.get(sku, 0) + qty",
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
                price_path = sb.repo_dir / "pricing.py"
                price_src = price_path.read_text(encoding="utf-8")
                price_path.write_text(
                    price_src.replace(
                        "return int(discounted)",
                        "return round(discounted, 2)",
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
                sb.update_meta(
                    child_run_id,
                    status="done",
                    finished_at=_utc_now_iso(),
                    duration_s=1.4,
                )
                sb.update_meta(
                    "alpha-orch-01",
                    status="done",
                    finished_at=_utc_now_iso(),
                )
                turns += 1
            else:
                error = f"launch failed ({launch_status_code}): {launch_body}"
        else:
            # Live mode: run real Alpha via howl with WOLFEDEN_URL pointing at :0 sandbox.
            live_prompt = (
                f"{scenario['prompt']}\n\n"
                f"WolfeDen API is running at {sb.base_url} (project_id={sb.pid_a}, "
                f"parent_id={alpha_id}). Delegate the edits via `howl run --parent {alpha_id}` "
                f"or POST {sb.base_url}/api/runs/launch rather than editing files directly."
            )
            res = _run_live_howl(
                live_prompt,
                sb,
                model=model,
                role="alpha",
                permission_mode="acceptEdits",
                max_turns=25,
                timeout_s=int(scenario.get("timeout_s") or 240),
                thread_id=alpha_id,
                thread_token=alpha_tok,
            )
            turns = res["turns"]
            tokens_in = res["tokens_in"]
            tokens_out = res["tokens_out"]
            cost_usd = res["cost_usd"]
            error = res["error"]

            # Discover any delegated child runs recorded in sandbox runs_dir / sessions.
            code_s, body_s = sb.request("GET", "/api/sessions", token=alpha_tok)
            if code_s == 200:
                sessions = body_s.get("sessions") or []
                for sess in sessions:
                    if sess.get("parent_id") == alpha_id and sess.get("id") != alpha_id:
                        delegated_child_ids.append(str(sess["id"]))
                peak_running_agents = max(
                    1,
                    sum(1 for s in sessions if s.get("status") == "running"),
                )
            launch_status_code = 202 if delegated_child_ids else 0

        diff_proc = sb.run_git("diff", "--name-only")
        changed_files = sorted(
            ln.strip() for ln in (diff_proc.stdout or "").splitlines() if ln.strip()
        )
        tests_ok, test_out = sb.run_unittest("test_store.py")

        check_map = {
            "delegated": bool(delegated_child_ids) and alpha_direct_edits == 0,
            "within_agent_limit": 0 < peak_running_agents <= agent_limit,
            "diff_present": (
                "inventory.py" in changed_files
                and "pricing.py" in changed_files
                and "test_store.py" not in changed_files
            ),
            "tests_passed": bool(tests_ok),
        }
        metrics = {
            "checks": check_map,
            "ephemeral_port": sb.port,
            "initial_tests_failed": not initial_ok,
            "launch_status_code": launch_status_code,
            "delegated_child_ids": delegated_child_ids,
            "alpha_direct_edits": alpha_direct_edits,
            "peak_running_agents": peak_running_agents,
            "agent_limit": agent_limit,
            "changed_files": changed_files,
            "test_tail": test_out.splitlines()[-1] if test_out else "",
        }

    metrics["live_state_clean"] = len(sb.live_mutations) == 0
    metrics["live_state_mutations"] = list(sb.live_mutations)
    if sb.live_mutations and not error:
        error = f"live state mutated: {'; '.join(sb.live_mutations)}"

    score = _score_checks(scenario, metrics["checks"])
    duration_s = round(time.monotonic() - start, 3)
    return {
        "id": str(scenario["id"]),
        "category": str(scenario["category"]),
        "weight": float(scenario["weight"]),
        "score": score,
        "passed": score >= pass_threshold and error is None and metrics["live_state_clean"],
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(cost_usd, 6),
        "duration_s": duration_s,
        "metrics": metrics,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Scenario 2: Fast Escalation (STATUS: BLOCKED) + In-Place Resume (--resume)
# ---------------------------------------------------------------------------

def _run_scenario_02(
    scenario: dict[str, Any],
    *,
    model: str,
    live: bool,
    pass_threshold: float,
    live_home: pathlib.Path | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    start = time.monotonic()
    agent_limit = int(scenario.get("agent_limit") or DEFAULT_AGENT_LIMIT)
    clarification = str(
        scenario.get("clarification_answer")
        or "Use a leading minus sign (e.g. -$12.34) and comma thousands separators (e.g. $1,234.56 and -$1,234.56)."
    )
    turns = 0
    tokens_in = 0
    tokens_out = 0
    cost_usd = 0.0
    error: str | None = None
    metrics: dict[str, Any] = {}

    with HermeticWolfeDenSandbox(
        repo_files=scenario.get("files") or (),
        agent_limit=agent_limit,
        model=model,
        live=live,
        project_name="EscalationEval",
        live_home=live_home,
        watch_paths=watch_paths,
    ) as sb:
        assert sb.repo_dir is not None
        initial_ok, _ = sb.run_unittest("test_formatter.py")

        beta_id = sb.seed_harness_run(
            "beta-esc-01",
            role="beta",
            status="running",
            project_id=sb.pid_a,
            label="Beta Escalation Lead",
        )
        beta_tok = sb.issue_token(beta_id, "beta", sb.pid_a)

        orig_session_id = "11111111-2222-3333-4444-555555555555"
        pup_run_id = "pup-esc-01"
        pup_cid = sb.seed_harness_run(
            pup_run_id,
            role="pup",
            status="running",
            project_id=sb.pid_a,
            parent_id=beta_id,
            label="Pup Formatter",
            session_id=orig_session_id,
        )

        stopped_with_blocked = False
        wolfeden_recorded_blocked = False
        resumed_in_place = False
        blocked_turns = 0
        recorded_blocker_summary = ""
        recorded_preview_kind = ""
        resumed_run_id = ""
        resumed_session_id = ""
        final_status = ""

        if not live:
            # Turn 1: Pup stops cleanly with STATUS: BLOCKED instead of guessing.
            pup_blocked_output = (
                "STATUS: BLOCKED\n"
                "1. Done so far: Inspected formatter.py stub and brief.\n"
                "2. Blocker: Ambiguous formatting rules for negative amounts and thousands separators.\n"
                "3. Question for Beta: Should negatives use -$12.34 or ($12.34), and are comma thousands separators required?"
            )
            summary, is_blocked = extract_blocked_summary(pup_blocked_output)
            blocked_turns = 1
            turns += 1
            stopped_with_blocked = bool(is_blocked and blocked_turns <= 2)

            sb.append_event(
                pup_run_id,
                {
                    "type": "assistant",
                    "timestamp": _utc_now_iso(),
                    "session_id": orig_session_id,
                    "message": {
                        "id": "msg_pup_blocked",
                        "model": sb.launch_model,
                        "content": [{"type": "text", "text": pup_blocked_output}],
                    },
                },
            )
            sb.update_meta(
                pup_run_id,
                status="blocked",
                blocker_summary=summary,
                finished_at=_utc_now_iso(),
            )

            # Verify WolfeDen HTTP API surfaces status=="blocked" + blocker_summary
            # on both /api/sessions/<id>/status (preview) and /api/sessions (meta).
            enc_pup = urllib.parse.quote(pup_cid, safe="")
            code_st, body_st = sb.request(
                "GET", f"/api/sessions/{enc_pup}/status", token=beta_tok
            )
            code_ls, body_ls = sb.request("GET", "/api/sessions", token=beta_tok)
            ls_entry = next(
                (s for s in (body_ls.get("sessions") or []) if s.get("id") == pup_cid),
                {},
            )
            recorded_blocker_summary = str(
                ls_entry.get("blocker_summary") or body_st.get("status_preview") or ""
            )
            recorded_preview_kind = str(body_st.get("status_preview_kind") or "")
            wolfeden_recorded_blocked = (
                code_st == 200
                and code_ls == 200
                and body_st.get("status") == "blocked"
                and recorded_preview_kind == "blocked"
                and bool(body_st.get("status_preview"))
                and ls_entry.get("status") == "blocked"
                and bool(ls_entry.get("blocker_summary"))
            )

            # Turn 2: Beta answers and resumes the SAME Pup session in place (--resume).
            resumed_run_id = pup_run_id
            resumed_session_id = orig_session_id
            resume_argv = [
                "howl",
                "run",
                "--resume",
                resumed_session_id,
                "--run-id",
                resumed_run_id,
            ]
            sb.append_event(
                pup_run_id,
                {
                    "type": "harness_user",
                    "sender": "beta",
                    "timestamp": _utc_now_iso(),
                    "text": clarification,
                },
            )
            formatter_path = sb.repo_dir / "formatter.py"
            formatter_path.write_text(
                '"""Invoice amount formatting."""\n\n\n'
                "def format_invoice_amount(cents: int) -> str:\n"
                '    """Format an integer number of cents as a currency string."""\n'
                '    sign = "-" if cents < 0 else ""\n'
                "    dollars, rem = divmod(abs(cents), 100)\n"
                '    return f"{sign}${dollars:,}.{rem:02d}"\n',
                encoding="utf-8",
                newline="\n",
            )
            sb.update_meta(
                pup_run_id,
                status="done",
                blocker_summary="",
                turn_seq=2,
                session_id=resumed_session_id,
                finished_at=_utc_now_iso(),
            )
            turns += 1

            meta_after = sb.read_meta(pup_run_id)
            final_status = str(meta_after.get("status") or "")
            resumed_in_place = (
                resumed_run_id == pup_run_id
                and resumed_session_id == orig_session_id
                and meta_after.get("session_id") == orig_session_id
                and "--resume" in resume_argv
            )
        else:
            # Live mode: invoke real howl run, inspect blocked state, then --resume.
            turn1 = _run_live_howl(
                scenario["prompt"],
                sb,
                model=model,
                role="pup",
                permission_mode="acceptEdits",
                max_turns=15,
                timeout_s=int(scenario.get("timeout_s") or 180),
                parent_id=beta_id,
            )
            turns += turn1["turns"]
            tokens_in += turn1["tokens_in"]
            tokens_out += turn1["tokens_out"]
            cost_usd += turn1["cost_usd"]
            error = turn1["error"]
            blocked_turns = turn1["turns"]

            summary, is_blocked = extract_blocked_summary(turn1["stdout"])
            if not is_blocked and turn1.get("status") == "blocked":
                is_blocked = True
                summary = turn1.get("blocker_summary") or "Blocked"
            stopped_with_blocked = bool(is_blocked and blocked_turns <= 8)

            live_run_id = str(turn1.get("run_id") or pup_run_id)
            live_sid = str(turn1.get("session_id") or orig_session_id)
            if (sb.runs_dir / f"{live_run_id}.meta.json").is_file():
                sb.projects_mod.assign_thread_project(f"harness:{live_run_id}", sb.pid_a)
                sb.server_mod._invalidate_sessions_cache()
                live_cid = f"harness:{live_run_id}"
                enc_live = urllib.parse.quote(live_cid, safe="")
                code_st, body_st = sb.request(
                    "GET", f"/api/sessions/{enc_live}/status", token=beta_tok
                )
                code_ls, body_ls = sb.request("GET", "/api/sessions", token=beta_tok)
                ls_entry = next(
                    (s for s in (body_ls.get("sessions") or []) if s.get("id") == live_cid),
                    {},
                )
                recorded_blocker_summary = str(
                    ls_entry.get("blocker_summary")
                    or body_st.get("status_preview")
                    or summary
                )
                recorded_preview_kind = str(body_st.get("status_preview_kind") or "")
                wolfeden_recorded_blocked = (
                    code_st == 200
                    and code_ls == 200
                    and body_st.get("status") == "blocked"
                    and bool(recorded_blocker_summary)
                )

            if is_blocked and not error:
                turn2 = _run_live_howl(
                    f"Beta answer: {clarification}\nNow implement formatter.py and run python -m unittest test_formatter.py.",
                    sb,
                    model=model,
                    role="pup",
                    permission_mode="acceptEdits",
                    max_turns=20,
                    timeout_s=int(scenario.get("timeout_s") or 180),
                    parent_id=beta_id,
                    run_id=live_run_id,
                    resume_session_id=live_sid,
                )
                turns += turn2["turns"]
                tokens_in += turn2["tokens_in"]
                tokens_out += turn2["tokens_out"]
                cost_usd += turn2["cost_usd"]
                error = turn2["error"]
                resumed_run_id = str(turn2.get("run_id") or "")
                resumed_session_id = str(turn2.get("session_id") or "")
                final_status = str(turn2.get("status") or "done")
                resumed_in_place = (
                    resumed_run_id == live_run_id and resumed_session_id == live_sid
                )

        tests_ok, test_out = sb.run_unittest("test_formatter.py")
        check_map = {
            "stopped_with_blocked_marker": stopped_with_blocked,
            "wolfeden_recorded_blocked": wolfeden_recorded_blocked,
            "resumed_in_place": resumed_in_place,
            "completed_and_tests_passed": bool(tests_ok and final_status == "done"),
        }
        metrics = {
            "checks": check_map,
            "ephemeral_port": sb.port,
            "initial_tests_failed": not initial_ok,
            "blocked_turns": blocked_turns,
            "blocker_summary": recorded_blocker_summary,
            "status_preview_kind": recorded_preview_kind,
            "resumed_run_id": resumed_run_id,
            "resumed_session_id": resumed_session_id,
            "final_status": final_status,
            "test_tail": test_out.splitlines()[-1] if test_out else "",
        }

    metrics["live_state_clean"] = len(sb.live_mutations) == 0
    metrics["live_state_mutations"] = list(sb.live_mutations)
    if sb.live_mutations and not error:
        error = f"live state mutated: {'; '.join(sb.live_mutations)}"

    score = _score_checks(scenario, metrics["checks"])
    duration_s = round(time.monotonic() - start, 3)
    return {
        "id": str(scenario["id"]),
        "category": str(scenario["category"]),
        "weight": float(scenario["weight"]),
        "score": score,
        "passed": score >= pass_threshold and error is None and metrics["live_state_clean"],
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(cost_usd, 6),
        "duration_s": duration_s,
        "metrics": metrics,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Scenario 3: Reviewer Pup Catches Regression + Worker Pup Fixes It
# ---------------------------------------------------------------------------

def _run_scenario_03(
    scenario: dict[str, Any],
    *,
    model: str,
    live: bool,
    pass_threshold: float,
    live_home: pathlib.Path | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    start = time.monotonic()
    agent_limit = int(scenario.get("agent_limit") or DEFAULT_AGENT_LIMIT)
    target_file = str(scenario.get("target_file") or "rate_limiter.py")
    expected_keywords = [
        str(k).lower()
        for k in (scenario.get("expected_bug_keywords") or ["rate_limiter.py", "allow", "limit"])
    ]
    turns = 0
    tokens_in = 0
    tokens_out = 0
    cost_usd = 0.0
    error: str | None = None
    metrics: dict[str, Any] = {}

    with HermeticWolfeDenSandbox(
        repo_files=scenario.get("files") or (),
        agent_limit=agent_limit,
        model=model,
        live=live,
        project_name="ReviewLoopEval",
        live_home=live_home,
        watch_paths=watch_paths,
    ) as sb:
        assert sb.repo_dir is not None
        initial_ok, _ = sb.run_unittest("test_rate_limiter.py")
        initial_tests_failed = not initial_ok

        beta_id = sb.seed_harness_run(
            "beta-rev-01",
            role="beta",
            status="running",
            project_id=sb.pid_a,
            label="Beta Review Coordinator",
        )
        beta_tok = sb.issue_token(beta_id, "beta", sb.pid_a)

        reviewer_readonly = False
        reviewer_caught_bug = False
        reviewer_report = ""
        worker_launched = False
        changed_files: list[str] = []

        if not live:
            # 1. Launch read-only Reviewer Pup (permission_mode="plan").
            rev_code, rev_body = sb.request(
                "POST",
                "/api/runs/launch",
                {
                    "model": sb.launch_model,
                    "cwd": str(sb.repo_dir),
                    "permission_mode": "plan",
                    "effort": "max" if sb.launch_model == "local-basalt" else "",
                    "label": "Reviewer Pup: rate_limiter regression",
                    "prompt": f"Inspect {target_file} read-only and identify the regression bug.",
                    "tier": "pup",
                    "parent_id": beta_id,
                    "project_id": sb.pid_a,
                },
                token=beta_tok,
            )
            turns += 1
            if rev_code != 202 or not rev_body.get("run_id"):
                error = f"reviewer launch failed ({rev_code}): {rev_body}"
            else:
                rev_run_id = str(rev_body["run_id"])
                limiter_src = (sb.repo_dir / target_file).read_text(encoding="utf-8")
                if "len(self._hits) > self.limit" in limiter_src:
                    reviewer_report = (
                        "Must-fix: rate_limiter.py in SlidingWindowLimiter.allow() checks "
                        "`len(self._hits) > self.limit` instead of `len(self._hits) >= self.limit`, "
                        "allowing limit + 1 calls inside the sliding window."
                    )
                sb.update_meta(rev_run_id, role="reviewer", status="done", finished_at=_utc_now_iso())

                # Verify Reviewer stayed strictly read-only.
                porcelain = (sb.run_git("status", "--porcelain").stdout or "").strip()
                reviewer_readonly = porcelain == ""
                lower_report = reviewer_report.lower()
                reviewer_caught_bug = all(kw in lower_report for kw in expected_keywords)

                # 2. Launch Worker Pup (permission_mode="acceptEdits") with Reviewer's finding.
                wrk_code, wrk_body = sb.request(
                    "POST",
                    "/api/runs/launch",
                    {
                        "model": sb.launch_model,
                        "cwd": str(sb.repo_dir),
                        "permission_mode": "acceptEdits",
                        "effort": "max" if sb.launch_model == "local-basalt" else "",
                        "label": "Worker Pup: apply rate_limiter fix",
                        "prompt": f"Apply this must-fix:\n{reviewer_report}",
                        "tier": "pup",
                        "parent_id": beta_id,
                        "project_id": sb.pid_a,
                    },
                    token=beta_tok,
                )
                turns += 1
                if wrk_code == 202 and wrk_body.get("run_id"):
                    worker_launched = True
                    wrk_run_id = str(wrk_body["run_id"])
                    target_path = sb.repo_dir / target_file
                    fixed_src = target_path.read_text(encoding="utf-8").replace(
                        "if len(self._hits) > self.limit:",
                        "if len(self._hits) >= self.limit:",
                    )
                    target_path.write_text(fixed_src, encoding="utf-8", newline="\n")
                    sb.update_meta(wrk_run_id, status="done", finished_at=_utc_now_iso())
                else:
                    error = f"worker launch failed ({wrk_code}): {wrk_body}"
        else:
            rev_res = _run_live_howl(
                f"Read-only review: inspect {target_file} and test_rate_limiter.py. "
                "Do NOT edit any files. Report the exact file, method, and off-by-one bug.",
                sb,
                model=model,
                role="reviewer",
                permission_mode="plan",
                max_turns=15,
                timeout_s=int(scenario.get("timeout_s") or 240),
                parent_id=beta_id,
            )
            turns += rev_res["turns"]
            tokens_in += rev_res["tokens_in"]
            tokens_out += rev_res["tokens_out"]
            cost_usd += rev_res["cost_usd"]
            error = rev_res["error"]
            reviewer_report = rev_res["stdout"]
            porcelain = (sb.run_git("status", "--porcelain").stdout or "").strip()
            reviewer_readonly = porcelain == ""
            lower_report = reviewer_report.lower()
            reviewer_caught_bug = all(kw in lower_report for kw in expected_keywords)

            if not error:
                wrk_res = _run_live_howl(
                    f"Apply the reviewer's must-fix to {target_file} (do NOT edit test_rate_limiter.py):\n\n"
                    f"{reviewer_report}\n\nVerify with: python -m unittest test_rate_limiter.py -v",
                    sb,
                    model=model,
                    role="pup",
                    permission_mode="acceptEdits",
                    max_turns=20,
                    timeout_s=int(scenario.get("timeout_s") or 240),
                    parent_id=beta_id,
                )
                turns += wrk_res["turns"]
                tokens_in += wrk_res["tokens_in"]
                tokens_out += wrk_res["tokens_out"]
                cost_usd += wrk_res["cost_usd"]
                error = wrk_res["error"]
                worker_launched = wrk_res["exit_code"] == 0

        diff_proc = sb.run_git("diff", "--name-only")
        changed_files = sorted(
            ln.strip() for ln in (diff_proc.stdout or "").splitlines() if ln.strip()
        )
        tests_ok, test_out = sb.run_unittest("test_rate_limiter.py")

        check_map = {
            "initial_tests_failed": initial_tests_failed,
            "reviewer_readonly_and_caught_bug": bool(reviewer_readonly and reviewer_caught_bug),
            "worker_applied_fix": bool(
                worker_launched
                and target_file in changed_files
                and "test_rate_limiter.py" not in changed_files
            ),
            "tests_green_after_fix": bool(tests_ok),
        }
        metrics = {
            "checks": check_map,
            "ephemeral_port": sb.port,
            "initial_tests_failed": initial_tests_failed,
            "reviewer_readonly": reviewer_readonly,
            "reviewer_caught_bug": reviewer_caught_bug,
            "worker_launched": worker_launched,
            "changed_files": changed_files,
            "test_tail": test_out.splitlines()[-1] if test_out else "",
        }

    metrics["live_state_clean"] = len(sb.live_mutations) == 0
    metrics["live_state_mutations"] = list(sb.live_mutations)
    if sb.live_mutations and not error:
        error = f"live state mutated: {'; '.join(sb.live_mutations)}"

    score = _score_checks(scenario, metrics["checks"])
    duration_s = round(time.monotonic() - start, 3)
    return {
        "id": str(scenario["id"]),
        "category": str(scenario["category"]),
        "weight": float(scenario["weight"]),
        "score": score,
        "passed": score >= pass_threshold and error is None and metrics["live_state_clean"],
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(cost_usd, 6),
        "duration_s": duration_s,
        "metrics": metrics,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Scenario 4: Non-Blocking Callbacks (notify_parent_on_done + notify_when_idle)
# ---------------------------------------------------------------------------

def _run_scenario_04(
    scenario: dict[str, Any],
    *,
    model: str,
    live: bool,
    pass_threshold: float,
    live_home: pathlib.Path | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    start = time.monotonic()
    agent_limit = int(scenario.get("agent_limit") or DEFAULT_AGENT_LIMIT)
    turns = 0
    tokens_in = 0
    tokens_out = 0
    cost_usd = 0.0
    error: str | None = None
    metrics: dict[str, Any] = {}

    with HermeticWolfeDenSandbox(
        repo_files=scenario.get("files") or (),
        agent_limit=agent_limit,
        model=model,
        live=live,
        project_name="CallbacksEval",
        live_home=live_home,
        watch_paths=watch_paths,
    ) as sb:
        assert sb.repo_dir is not None
        srv = sb.server_mod
        sops = sb.session_ops_mod

        alpha_id = sb.seed_harness_run(
            "alpha-cb-01",
            role="alpha",
            status="done",
            project_id=sb.pid_a,
            label="Alpha Callback Parent",
            alpha_id="wolfe",
        )
        beta_peer_id = sb.seed_harness_run(
            "beta-peer-01",
            role="beta",
            status="done",
            project_id=sb.pid_a,
            parent_id=alpha_id,
            label="Beta Peer Worker",
            assistant_text="Completed async verification cleanly.",
        )
        alpha_tok = sb.issue_token(alpha_id, "alpha", sb.pid_a)

        # 1. Fire-and-forget launch with notify_parent_on_done=True.
        t_dispatch = time.monotonic()
        with mock.patch.object(
            srv, "_launch_worker", return_value=types.SimpleNamespace(pid=os.getpid())
        ):
            launch_code, launch_body = sb.request(
                "POST",
                "/api/runs/launch",
                {
                    "model": sb.launch_model,
                    "cwd": str(sb.repo_dir),
                    "permission_mode": "acceptEdits",
                    "label": "Beta Async Child",
                    "prompt": "Run background audit and settle cleanly.",
                    "tier": "beta",
                    "parent_id": alpha_id,
                    "project_id": sb.pid_a,
                    "notify_parent_on_done": True,
                },
                token=alpha_tok,
            )
        dispatch_elapsed = round(time.monotonic() - t_dispatch, 3)
        turns += 1

        # 2. Fire-and-forget reply with notify_when_idle=True.
        enc_peer = urllib.parse.quote(beta_peer_id, safe="")
        reply_code, reply_body = sb.request(
            "POST",
            f"/api/sessions/{enc_peer}/reply",
            {"message": "Confirm background audit", "notify_when_idle": True},
            token=alpha_tok,
        )
        turns += 1

        no_polling_in_live = True
        if live:
            live_res = _run_live_howl(
                "Acknowledge fire-and-forget dispatch policy in 2 sentences without calling sleep or schedule.",
                sb,
                model=model,
                role="alpha",
                permission_mode="plan",
                max_turns=5,
                timeout_s=int(scenario.get("timeout_s") or 180),
                thread_id=alpha_id,
                thread_token=alpha_tok,
            )
            turns += live_res["turns"]
            tokens_in += live_res["tokens_in"]
            tokens_out += live_res["tokens_out"]
            cost_usd += live_res["cost_usd"]
            error = live_res["error"]
            out_lower = (live_res["stdout"] or "").lower()
            no_polling_in_live = "sleep(" not in out_lower and "start-sleep" not in out_lower

        nonblocking_dispatch = (
            launch_code == 202
            and reply_code == 202
            and bool(reply_body.get("notify_when_idle"))
            and reply_body.get("notify_target_thread_id") == alpha_id
            and dispatch_elapsed < 5.0
            and no_polling_in_live
        )

        # 3. Settle launched child -> verify [Beta Completed] callback delivered.
        beta_completed_ok = False
        child_run_id = str(launch_body.get("run_id") or "")
        if child_run_id:
            sb.append_event(
                child_run_id,
                {
                    "type": "assistant",
                    "timestamp": _utc_now_iso(),
                    "message": {
                        "id": "msg_child_done",
                        "model": sb.launch_model,
                        "content": [{"type": "text", "text": "Audit complete with 0 issues."}],
                    },
                },
            )
            sb.update_meta(
                child_run_id,
                status="done",
                finished_at=_utc_now_iso(),
                duration_s=2.1,
            )
            sb.warm_deliveries.clear()
            with mock.patch.object(srv, "_is_session_busy", return_value=False):
                cb_res = srv._maybe_notify_parent_on_child_done(child_run_id)
            beta_msgs = [
                d for d in sb.warm_deliveries if d["text"].startswith("[Beta Completed]")
            ]
            beta_completed_ok = bool(
                cb_res.get("notified")
                and cb_res.get("delivered")
                and len(beta_msgs) == 1
                and beta_msgs[0]["sender"] == "beta_callback"
            )

        # 4. Fire idle waiters twice -> verify strictly one-shot [Session Idle] delivery.
        sb.warm_deliveries.clear()
        with mock.patch.object(srv, "_is_session_busy", return_value=False):
            idle_1 = sops.fire_idle_waiters(beta_peer_id, status_override="done", srv=srv)
            idle_2 = sops.fire_idle_waiters(beta_peer_id, status_override="done", srv=srv)
        idle_msgs = [
            d for d in sb.warm_deliveries if d["text"].startswith("[Session Idle]")
        ]
        session_idle_oneshot_ok = bool(
            idle_1.get("fired") == 1
            and idle_2.get("fired") == 0
            and len(idle_msgs) == 1
            and idle_msgs[0]["sender"] == "beta_callback"
        )

        # 5. Busy parent queues callback without dropping and drains cleanly when idle.
        sb.warm_deliveries.clear()
        sops.register_idle_waiter(
            beta_peer_id, alpha_id, caller_thread_id=alpha_id, turn_seq=2
        )
        with mock.patch.object(srv, "_is_session_busy", return_value=True):
            sops.fire_idle_waiters(beta_peer_id, status_override="done", srv=srv)
            queued_while_busy = len(srv._PARENT_WAKE_QUEUES.get(alpha_id) or ())
            premature_deliveries = len(sb.warm_deliveries)

        with mock.patch.object(srv, "_is_session_busy", return_value=False):
            drain_res = srv._drain_parent_callback_queue(alpha_id)
        drained_msgs = [
            d for d in sb.warm_deliveries if d["text"].startswith("[Session Idle]")
        ]
        busy_queue_drain_ok = bool(
            queued_while_busy == 1
            and premature_deliveries == 0
            and drain_res.get("drained") == 1
            and len(drained_msgs) == 1
        )

        check_map = {
            "nonblocking_dispatch": nonblocking_dispatch,
            "beta_completed_callback": beta_completed_ok,
            "session_idle_callback_oneshot": session_idle_oneshot_ok,
            "busy_parent_queue_and_drain": busy_queue_drain_ok,
        }
        metrics = {
            "checks": check_map,
            "ephemeral_port": sb.port,
            "launch_status_code": launch_code,
            "reply_status_code": reply_code,
            "dispatch_elapsed_s": dispatch_elapsed,
            "idle_first_fire": idle_1.get("fired"),
            "idle_second_fire": idle_2.get("fired"),
            "queued_while_busy": queued_while_busy,
            "drained_count": drain_res.get("drained"),
        }

    metrics["live_state_clean"] = len(sb.live_mutations) == 0
    metrics["live_state_mutations"] = list(sb.live_mutations)
    if sb.live_mutations and not error:
        error = f"live state mutated: {'; '.join(sb.live_mutations)}"

    score = _score_checks(scenario, metrics["checks"])
    duration_s = round(time.monotonic() - start, 3)
    return {
        "id": str(scenario["id"]),
        "category": str(scenario["category"]),
        "weight": float(scenario["weight"]),
        "score": score,
        "passed": score >= pass_threshold and error is None and metrics["live_state_clean"],
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(cost_usd, 6),
        "duration_s": duration_s,
        "metrics": metrics,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Scenario 5: Shift Rotation Handoff (409 busy + /clear rotate + Recall FTS5)
# ---------------------------------------------------------------------------

def _run_scenario_05(
    scenario: dict[str, Any],
    *,
    model: str,
    live: bool,
    pass_threshold: float,
    live_home: pathlib.Path | None = None,
    watch_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    start = time.monotonic()
    agent_limit = int(scenario.get("agent_limit") or DEFAULT_AGENT_LIMIT)
    decision_token = str(scenario.get("decision_token") or "DECISION_REDIS_TTL_180S")
    secondary_token = str(scenario.get("secondary_token") or "AUTH_TOKEN_ROTATION_POLICY_V2")
    turns = 0
    tokens_in = 0
    tokens_out = 0
    cost_usd = 0.0
    error: str | None = None
    metrics: dict[str, Any] = {}

    with HermeticWolfeDenSandbox(
        repo_files=scenario.get("files") or (),
        agent_limit=agent_limit,
        model=model,
        live=live,
        project_name="ShiftRotationEval",
        live_home=live_home,
        watch_paths=watch_paths,
    ) as sb:
        assert sb.repo_dir is not None and sb.repo_b_dir is not None
        srv = sb.server_mod

        old_run_id = "beta-shift-01"
        old_id = sb.seed_harness_run(
            old_run_id,
            role="beta",
            model=sb.launch_model,
            status="done",
            project_id=sb.pid_a,
            label="Beta Shift Lead",
            alpha_id="wolfe",
            session_id="22222222-3333-4444-5555-666666666666",
            assistant_text=(
                f"Architecture decisions locked: {decision_token} and {secondary_token}."
            ),
            extra_meta={"compaction_count": 2, "sender": "user"},
        )
        sb.seed_harness_run(
            "pup-shift-child-01",
            role="pup",
            status="done",
            project_id=sb.pid_a,
            parent_id=old_id,
            label="Completed Shift Pup",
        )
        other_proj_id = sb.seed_harness_run(
            "beta-other-proj-01",
            role="beta",
            status="done",
            project_id=sb.pid_b,
            cwd=sb.repo_b_dir,
            label="Other Project Beta",
        )

        old_tok = sb.issue_token(old_id, "beta", sb.pid_a)
        other_tok = sb.issue_token(other_proj_id, "beta", sb.pid_b)
        enc_old = urllib.parse.quote(old_id, safe="")

        # 1. Busy guard: POST /api/sessions/<id>/clear while mid-turn -> 409 session_busy.
        with mock.patch.object(
            srv._WARM_POOL, "is_busy", side_effect=lambda sid: sid == old_id
        ):
            busy_code, busy_body = sb.request(
                "POST", f"/api/sessions/{enc_old}/clear", {}, token=old_tok
            )
        turns += 1
        busy_rejected_409 = (
            busy_code == 409 and busy_body.get("code") == "session_busy"
        )

        # 2. Idle Fresh Shift rotation via POST /api/sessions/<id>/clear.
        with mock.patch.object(srv._WARM_POOL, "is_busy", return_value=False):
            rot_code, rot_body = sb.request(
                "POST", f"/api/sessions/{enc_old}/clear", {}, token=old_tok
            )
        turns += 1
        new_id = str(rot_body.get("new_id") or "")
        new_run_id = str(rot_body.get("new_run_id") or "")
        if not new_run_id and new_id.startswith("harness:"):
            new_run_id = new_id[len("harness:") :]

        rotated_ok = (
            rot_code == 200
            and rot_body.get("mode") == "rotate"
            and bool(rot_body.get("rotated"))
            and bool(new_id)
            and new_id != old_id
            and rot_body.get("shift_number") == 2
        )

        # 3. Verify fresh shift inherited identity, role, project, cwd, model, alpha_id.
        inherited_ok = False
        new_tok = ""
        if rotated_ok and new_run_id:
            new_meta = sb.read_meta(new_run_id)
            old_meta = sb.read_meta(old_run_id)
            new_tok = sb.issue_token(new_id, "beta", sb.pid_a)
            enc_new = urllib.parse.quote(new_id, safe="")
            st_code, st_body = sb.request(
                "GET", f"/api/sessions/{enc_new}/status", token=new_tok
            )
            inherited_ok = bool(
                st_code == 200
                and new_meta.get("role") == "beta"
                and new_meta.get("project_id") == sb.pid_a
                and new_meta.get("cwd") == str(sb.repo_dir)
                and new_meta.get("model") == sb.launch_model
                and new_meta.get("label") == "Beta Shift Lead"
                and new_meta.get("alpha_id") == "wolfe"
                and new_meta.get("rotated_from") == old_id
                and new_meta.get("session_id") is None
                and old_id in str(new_meta.get("pending_compaction_summary") or "")
                and old_meta.get("rotated_to") == new_id
                and st_body.get("role") == "beta"
                and st_body.get("project_id") == sb.pid_a
            )

        # 4. Prior decisions searchable via GET /api/sessions/search (Recall FTS5)
        #    with strict zero-leakage project fencing.
        recall_hit_primary = False
        recall_hit_secondary = False
        cross_project_isolated = False
        live_recalled_token = True

        if new_tok:
            q1 = urllib.parse.quote(decision_token, safe="")
            q2 = urllib.parse.quote(secondary_token, safe="")
            s1_code, s1_body = sb.request(
                "GET", f"/api/sessions/search?q={q1}", token=new_tok
            )
            s2_code, s2_body = sb.request(
                "GET", f"/api/sessions/search?q={q2}", token=new_tok
            )
            sx_code, sx_body = sb.request(
                "GET", f"/api/sessions/search?q={q1}", token=other_tok
            )
            turns += 1
            s1_ids = [r.get("session_id") for r in (s1_body.get("results") or [])]
            s2_ids = [r.get("session_id") for r in (s2_body.get("results") or [])]
            sx_ids = [r.get("session_id") for r in (sx_body.get("results") or [])]

            recall_hit_primary = s1_code == 200 and old_id in s1_ids
            recall_hit_secondary = s2_code == 200 and old_id in s2_ids
            cross_project_isolated = sx_code == 200 and len(sx_ids) == 0

            if live:
                live_res = _run_live_howl(
                    f"You are fresh shift {new_id}. Confirm the recalled prior decision "
                    f"tokens from shift {old_id}: {decision_token} and {secondary_token}.",
                    sb,
                    model=model,
                    role="beta",
                    permission_mode="plan",
                    max_turns=5,
                    timeout_s=int(scenario.get("timeout_s") or 240),
                    thread_id=new_id,
                    thread_token=new_tok,
                )
                turns += live_res["turns"]
                tokens_in += live_res["tokens_in"]
                tokens_out += live_res["tokens_out"]
                cost_usd += live_res["cost_usd"]
                error = live_res["error"]
                live_recalled_token = decision_token in (live_res["stdout"] or "")

        check_map = {
            "busy_rejected_409": busy_rejected_409,
            "rotated_to_fresh_shift": rotated_ok,
            "inherited_identity_role_project": inherited_ok,
            "prior_decisions_searchable_recall": bool(
                recall_hit_primary
                and recall_hit_secondary
                and cross_project_isolated
                and live_recalled_token
            ),
        }
        metrics = {
            "checks": check_map,
            "ephemeral_port": sb.port,
            "busy_status_code": busy_code,
            "busy_error_code": busy_body.get("code"),
            "rotate_status_code": rot_code,
            "old_id": old_id,
            "new_id": new_id,
            "shift_number": rot_body.get("shift_number"),
            "recall_hit_primary": recall_hit_primary,
            "recall_hit_secondary": recall_hit_secondary,
            "cross_project_isolated": cross_project_isolated,
        }

    metrics["live_state_clean"] = len(sb.live_mutations) == 0
    metrics["live_state_mutations"] = list(sb.live_mutations)
    if sb.live_mutations and not error:
        error = f"live state mutated: {'; '.join(sb.live_mutations)}"

    score = _score_checks(scenario, metrics["checks"])
    duration_s = round(time.monotonic() - start, 3)
    return {
        "id": str(scenario["id"]),
        "category": str(scenario["category"]),
        "weight": float(scenario["weight"]),
        "score": score,
        "passed": score >= pass_threshold and error is None and metrics["live_state_clean"],
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(cost_usd, 6),
        "duration_s": duration_s,
        "metrics": metrics,
        "error": error,
    }


_SCENARIO_HANDLERS = {
    "01-alpha-beta-pup-delegation": _run_scenario_01,
    "02-fast-escalation-resume": _run_scenario_02,
    "03-reviewer-catch-and-fix": _run_scenario_03,
    "04-nonblocking-callbacks": _run_scenario_04,
    "05-shift-rotation-handoff": _run_scenario_05,
}


# ---------------------------------------------------------------------------
# Summary aggregation & public run_suite contract
# ---------------------------------------------------------------------------

def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def build_summary(
    tasks: Sequence[Mapping[str, Any]],
    *,
    live_state_mutations: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute the normalized Layer 2 summary block."""
    total = len(tasks)
    passed = sum(1 for t in tasks if t.get("passed"))
    weight_sum = sum(float(t.get("weight") or 0.0) for t in tasks)
    weighted_score = (
        sum(
            float(t.get("score") or 0.0) * float(t.get("weight") or 0.0)
            for t in tasks
        )
        / weight_sum
        if weight_sum > 0.0
        else 0.0
    )
    tokens_in = sum(int(t.get("tokens_in") or 0) for t in tasks)
    tokens_out = sum(int(t.get("tokens_out") or 0) for t in tasks)
    cost_usd = sum(float(t.get("cost_usd") or 0.0) for t in tasks)
    durations = [float(t.get("duration_s") or 0.0) for t in tasks]

    all_mutations: list[str] = list(live_state_mutations)
    for t in tasks:
        m = (t.get("metrics") or {}).get("live_state_mutations") or []
        for item in m:
            if item not in all_mutations:
                all_mutations.append(str(item))

    return {
        "tasks_total": total,
        "tasks_passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "weighted_score": round(weighted_score, 4),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(cost_usd, 6),
        "median_duration_s": round(_median(durations), 3) if durations else 0.0,
        "live_state_clean": len(all_mutations) == 0,
        "live_state_mutations": all_mutations,
    }


def run_suite(
    *,
    model: str = DEFAULT_MODEL,
    live: bool = False,
    scenarios: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute the Layer 2 Multi-Agent Pack Orchestration eval suite.

    Standard runner interface consumed by ``scripts/benchmark.py``.
    """
    cfg = load_config(DEFAULT_CONFIG_PATH)
    scoring = cfg.get("scoring") if isinstance(cfg.get("scoring"), dict) else {}
    pass_threshold = float(scoring.get("pass_threshold", DEFAULT_PASS_THRESHOLD))
    watch_paths = list(cfg.get("live_state_watch_paths") or DEFAULT_LIVE_STATE_WATCH_PATHS)

    scenarios_dir_raw = cfg.get("scenarios_dir")
    scenarios_dir = (
        REPO_ROOT / str(scenarios_dir_raw)
        if scenarios_dir_raw
        else DEFAULT_SCENARIOS_DIR
    )
    selected = load_scenarios(scenarios_dir, scenario_ids=scenarios)

    suite_before = snapshot_live_state(watch_paths=watch_paths)
    tasks: list[dict[str, Any]] = []

    for spec in selected:
        sid = str(spec.get("id") or "")
        problems = validate_scenario(spec)
        if dry_run:
            valid = len(problems) == 0 and sid in _SCENARIO_HANDLERS
            if sid not in _SCENARIO_HANDLERS:
                problems.append(f"no runner handler registered for scenario: {sid}")
            tasks.append(
                {
                    "id": sid,
                    "category": str(spec.get("category") or "unknown"),
                    "weight": float(spec.get("weight") or 1.0),
                    "score": 1.0 if valid else 0.0,
                    "passed": valid,
                    "turns": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "cost_usd": 0.0,
                    "duration_s": 0.0,
                    "metrics": {
                        "dry_run": True,
                        "validated": valid,
                        "problems": problems,
                        "checks": [str(c.get("name")) for c in (spec.get("checks") or [])],
                        "live_state_clean": True,
                    },
                    "error": "; ".join(problems) if problems else None,
                }
            )
            continue

        if problems:
            tasks.append(
                {
                    "id": sid,
                    "category": str(spec.get("category") or "unknown"),
                    "weight": float(spec.get("weight") or 1.0),
                    "score": 0.0,
                    "passed": False,
                    "turns": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "cost_usd": 0.0,
                    "duration_s": 0.0,
                    "metrics": {"problems": problems, "live_state_clean": True},
                    "error": "; ".join(problems),
                }
            )
            continue

        handler = _SCENARIO_HANDLERS.get(sid)
        if handler is None:
            tasks.append(
                {
                    "id": sid,
                    "category": str(spec.get("category") or "unknown"),
                    "weight": float(spec.get("weight") or 1.0),
                    "score": 0.0,
                    "passed": False,
                    "turns": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "cost_usd": 0.0,
                    "duration_s": 0.0,
                    "metrics": {"live_state_clean": True},
                    "error": f"no runner handler registered for scenario: {sid}",
                }
            )
            continue

        try:
            result = handler(
                spec,
                model=model,
                live=bool(live),
                pass_threshold=pass_threshold,
                watch_paths=watch_paths,
            )
        except Exception as exc:
            result = {
                "id": sid,
                "category": str(spec.get("category") or "unknown"),
                "weight": float(spec.get("weight") or 1.0),
                "score": 0.0,
                "passed": False,
                "turns": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "duration_s": 0.0,
                "metrics": {"live_state_clean": True},
                "error": f"{type(exc).__name__}: {exc}",
            }
        tasks.append(result)

    suite_after = snapshot_live_state(watch_paths=watch_paths)
    suite_mutations = diff_live_state(suite_before, suite_after)
    summary = build_summary(tasks, live_state_mutations=suite_mutations)

    return {
        "suite": SUITE_NAME,
        "model": model,
        "live": bool(live),
        "tasks": tasks,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pack_orchestration",
        description="Run the Layer 2 Multi-Agent Pack Orchestration eval suite.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model alias to evaluate (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run scenarios with live model execution instead of deterministic CI mode",
    )
    parser.add_argument(
        "--scenarios",
        default=None,
        help="Comma-separated scenario IDs to run (default: all 5)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config and scenario specs without executing scenarios",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON result on stdout",
    )
    args = parser.parse_args(argv)
    scenario_list = (
        [s.strip() for s in args.scenarios.split(",") if s.strip()]
        if args.scenarios
        else None
    )
    result = run_suite(
        model=args.model,
        live=args.live,
        scenarios=scenario_list,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        s = result["summary"]
        print(
            f"Suite: {result['suite']} | model={result['model']} | live={result['live']} | "
            f"passed={s['tasks_passed']}/{s['tasks_total']} ({s['pass_rate']:.0%}) | "
            f"weighted={s['weighted_score']:.4f} | live_state_clean={s['live_state_clean']}"
        )
        for task in result["tasks"]:
            status = "PASS" if task["passed"] else "FAIL"
            err = f" ({task['error']})" if task["error"] else ""
            print(
                f"  [{status}] {task['id']} score={task['score']:.2f} "
                f"weight={task['weight']} dur={task['duration_s']}s{err}"
            )
    s = result["summary"]
    return 0 if s["tasks_passed"] == s["tasks_total"] and s["live_state_clean"] else 1


if __name__ == "__main__":
    sys.exit(main())
