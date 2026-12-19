"""Harbor agent adapter: expose WolfePack's ``howl`` harness to the
FrontierHarness Eval and Terminal-Bench 2.1 datasets.

Registered with Harbor 0.30.0 as::

    harbor run -d frontier-harness-eval/frontier-harness-eval \
        --agent benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent \
        --include-task-name terminal-bench/distributed-dedup

The module is stdlib-only and imports without the ``harbor`` package installed
(it subclasses ``harbor.agents.base.BaseAgent`` only when Harbor is present,
falling back to ``object`` otherwise): :class:`HowlHarborAgent` follows
Harbor's duck-typed agent protocol (``name()``, ``version()``,
``setup(environment)``, ``run(instruction, environment, context)``). Each task
delegates to ``howl run --model <model> --effort max --permission-mode
acceptEdits``.

Linux containers (Harbor 0.30.0 Docker environments) get a real ``howl``
bootstrap: :func:`build_linux_howl_binary` cross-compiles ``packages/howl``
(``GOOS=linux GOARCH=amd64 CGO_ENABLED=0``, cached by a source fingerprint)
and :func:`stage_howl_in_environment` uploads it plus the WolfePack skills and
standing rules into ``/opt/wolfepack``. When the Go toolchain is missing,
staging falls back to a ``howl`` already installed inside the container and
reports cleanly when neither is available - it never raises.

Isolation (Standing Rule #7) mirrors ``benchmarks/coder_eval/howl_adapter.py``:
every task runs with ``CLAUDE_HOME`` / ``WOLFE_DIR`` / ``RUNS_DIR`` and the
``WOLFEPACK_*`` state directories inside a throwaway ``wolfepack-harbor-*``
temp dir (``/tmp/wolfepack-harbor-<uuid>`` in containers), every ``WOLFEDEN_*``
variable is stripped, ``WOLFEPACK_BENCHMARK_MODE=1`` is set, and the sandbox
is removed in a ``finally`` block so live WolfeDen state is never mutated.

Named subsets: ``pinned-subset.yaml`` carries the default FrontierHarness
section plus curated ``subsets:`` (e.g. ``tb21``). Pass ``--subset tb21`` on
the CLI or ``subset="tb21"`` to :func:`load_pinned_subset` /
:func:`load_subset_metadata` to run that dataset instead.

Operator helpers::

    python benchmarks/frontier_harness/howl_harbor_agent.py --preflight
    python benchmarks/frontier_harness/howl_harbor_agent.py --print-cmd --limit 5
    python benchmarks/frontier_harness/howl_harbor_agent.py --print-cmd --subset tb21
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

try:  # Optional: subclass Harbor's BaseAgent when the package is installed.
    from harbor.agents.base import BaseAgent as _HarborBaseAgent
except ImportError:  # stdlib-only fallback; duck typing still satisfies Harbor.
    _HarborBaseAgent = object

__version__ = "0.2.0"

DEFAULT_DATASET = "frontier-harness-eval/frontier-harness-eval"
# Curated Terminal-Bench 2.1 subset (``subsets.tb21`` in pinned-subset.yaml).
TB21_DATASET = "NovitaAI/tb21-code-debug"
AGENT_IMPORT_PATH = "benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent"

DEFAULT_MODEL = "local-basalt"
DEFAULT_EFFORT = "max"
DEFAULT_PERMISSION_MODE = "acceptEdits"
# Frontier tasks are larger than coder-eval snippets; the default is generous
# and overridable per agent instance.
DEFAULT_TIMEOUT_S = 600
SANDBOX_PREFIX = "wolfepack-harbor-"

# Container bootstrap targets (Linux Harbor hosts running Docker environments).
REMOTE_HOWL_PATH = "/usr/local/bin/howl"
REMOTE_WOLFE_DIR = "/opt/wolfepack"
# Basalt URL Dockerized containers use to reach the host GPU server; the
# start-basalt.ps1 script launches Basalt with --allowed-host for this name.
DEFAULT_DOCKER_BASALT_URL = "http://host.docker.internal:8085"

PINNED_SUBSET_PATH = pathlib.Path(__file__).resolve().parent / "pinned-subset.yaml"

# Canonical name for the top-level ``tasks:`` section of the pinned subset.
DEFAULT_SUBSET_NAME = "frontier-harness"

_STANDING_RULES_REMOTE_NAME = "wolfepack-standing-rules.md"
_CONTAINER_CLAUDE_MD_STUB = (
    "# Benchmark container stub: WolfePack repo-root discovery marker."
)
_CONTAINER_SERVER_PY_STUB = (
    "# Benchmark container stub: see CLAUDE.md in the same root."
)

_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def check_preflight(
    *,
    harbor_bin: str = "harbor",
    docker_bin: str = "docker",
    timeout_s: int = 10,
) -> dict[str, Any]:
    """Verify the ``harbor`` CLI and a running Docker daemon are reachable.

    Never raises: every failure becomes ``{"ok": False, "missing": ...,
    "message": ...}`` with an actionable fix instead of a stack trace.
    """
    harbor_path = shutil.which(harbor_bin)
    if harbor_path is None:
        return {
            "ok": False,
            "missing": "harbor",
            "message": (
                f"'{harbor_bin}' was not found on PATH. "
                "Install it with: uv tool install harbor"
            ),
        }

    docker_path = shutil.which(docker_bin)
    if docker_path is None:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin}' was not found on PATH. "
                "Install Docker Desktop and make sure the docker command is available."
            ),
        }

    try:
        proc = subprocess.run([docker_bin, "info"], capture_output=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin} info' timed out after {timeout_s}s. "
                "Start Docker Desktop and retry."
            ),
        }
    except OSError as exc:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin} info' could not run "
                f"({exc.strerror or exc}). Install or start Docker Desktop."
            ),
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin} info' exited with code {proc.returncode}. "
                "Docker is installed but the daemon is not running - "
                "start Docker Desktop and retry."
            ),
        }

    return {
        "ok": True,
        "harbor_path": harbor_path,
        "docker_path": docker_path,
        "message": "Preflight passed",
    }


# ---------------------------------------------------------------------------
# Command construction (Harbor 0.30.0)
# ---------------------------------------------------------------------------

def build_harbor_command(
    *,
    model: str = DEFAULT_MODEL,
    dataset: str = DEFAULT_DATASET,
    task_ids: Sequence[str] | None = None,
    limit: int | None = None,
    full: bool = False,
    output_dir: pathlib.Path | str | None = None,
    agent_path: str = AGENT_IMPORT_PATH,
    harbor_bin: str = "harbor",
    extra_agent_env: Mapping[str, str] | None = None,
    extra_args: Sequence[str] | None = None,
) -> list[str]:
    """Build the ``harbor run`` argv for one benchmark invocation.

    Harbor 0.30.0 renamed two flags: ``--agent`` replaces
    ``--agent-import-path`` (it accepts built-in agent names such as
    ``claude-code`` or a ``module:Class`` import path) and
    ``--include-task-name`` replaces ``--task-id``. Pinned-subset mode (the
    default) passes each task explicitly; ``full=True`` runs the whole
    dataset, optionally capped with ``--n-tasks``.

    ``extra_agent_env`` adds ``--agent-env KEY=VALUE`` pairs (sorted by key)
    and ``extra_args`` is appended after the standard flags; both default to
    ``None`` so existing callers see the exact Harbor 0.30.0 argv.
    """
    cmd = [
        harbor_bin,
        "run",
        "-d",
        dataset,
        "--agent",
        agent_path,
        "--model",
        model,
    ]
    if not full and task_ids:
        selected = list(task_ids[:limit]) if limit is not None else list(task_ids)
        for task_id in selected:
            cmd.extend(["--include-task-name", task_id])
    elif full and limit is not None:
        cmd.extend(["--n-tasks", str(limit)])
    if output_dir is not None:
        cmd.extend(["--jobs-dir", str(output_dir)])
    if extra_agent_env:
        for key in sorted(extra_agent_env):
            cmd.extend(["--agent-env", f"{key}={extra_agent_env[key]}"])
    if extra_args:
        cmd.extend(str(arg) for arg in extra_args)
    return cmd


# ---------------------------------------------------------------------------
# Pinned-subset YAML (stdlib-only, indent-aware)
# ---------------------------------------------------------------------------

def _strip_inline_comment(text: str) -> str:
    """Cut a trailing ``# comment`` that follows whitespace, outside quotes."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or text[idx - 1] in " \t":
                return text[:idx]
    return text


def _parse_scalar(text: str) -> Any:
    """Parse one YAML scalar (int/float/bool/null/quoted/plain string)."""
    value = _strip_inline_comment(text).strip()
    if not value:
        return None
    if value in ("~", "null", "Null", "NULL"):
        return None
    if value in ("true", "True", "TRUE"):
        return True
    if value in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(value):
        return int(value)
    if _FLOAT_RE.match(value):
        return float(value)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _yaml_scan_lines(text: str) -> list[tuple[int, str]]:
    """Flatten YAML text into ``(indent, body)`` lines for the mini-parser.

    Comment and blank lines are dropped; ``- item`` list lines are split into
    a ``-`` marker at the item's indent plus the body at its own column, so
    ``_parse_mapping``/``_parse_list`` can treat both uniformly.
    """
    result: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if stripped.startswith("-"):
            rest = stripped[1:]
            spaces = len(rest) - len(rest.lstrip(" "))
            body = rest.strip()
            if body:
                result.append((indent, "-"))
                result.append((indent + 1 + spaces, body))
                continue
            stripped = "-"
        result.append((indent, stripped))
    return result


def _parse_node(
    lines: list[tuple[int, str]], i: int, indent: int
) -> tuple[Any, int]:
    """Parse the node starting at ``lines[i]``; returns ``(value, next_i)``."""
    body = lines[i][1]
    if body == "-":
        return _parse_list(lines, i, indent)
    if ":" not in body:
        return _parse_scalar(body), i + 1
    return _parse_mapping(lines, i, indent)


def _parse_mapping(
    lines: list[tuple[int, str]], i: int, indent: int
) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while i < len(lines):
        line_indent, body = lines[i]
        if line_indent < indent:
            break
        if line_indent > indent:
            i += 1  # Unexpected deeper line inside a mapping: skip defensively.
            continue
        if body == "-" or body.startswith("- "):
            break  # A list item at this indent ends the mapping.
        key, sep, rest = body.partition(":")
        if not sep:
            i += 1  # Not a "key: value" line: skip defensively.
            continue
        key = key.strip()
        rest = rest.strip()
        i += 1
        if rest:
            result[key] = _parse_scalar(rest)
        elif i < len(lines) and lines[i][0] > indent:
            value, i = _parse_node(lines, i, lines[i][0])
            result[key] = value
        else:
            result[key] = None
    return result, i


def _parse_list(
    lines: list[tuple[int, str]], i: int, indent: int
) -> tuple[list[Any], int]:
    items: list[Any] = []
    while i < len(lines) and lines[i][0] == indent and lines[i][1] == "-":
        i += 1
        if i < len(lines) and lines[i][0] > indent:
            value, i = _parse_node(lines, i, lines[i][0])
            items.append(value)
        else:
            items.append(None)
    return items, i


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Minimal indent-aware YAML parser for the pinned-subset dialect.

    Supports what ``pinned-subset.yaml`` uses - top-level scalar keys, a
    ``tasks:`` list of flat mappings, and a ``subsets:`` mapping of named
    subsets with the same shape - and deliberately nothing else. The module
    must stay stdlib-only, so PyYAML is never required; malformed input
    degrades to partial results instead of raising.
    """
    lines = _yaml_scan_lines(text)
    if not lines:
        return {}
    value, _ = _parse_node(lines, 0, lines[0][0])
    return value if isinstance(value, dict) else {}


def _resolve_subset_name(subset: str | None) -> str:
    """Normalize a ``subset`` argument to its canonical section name."""
    if subset is None:
        return DEFAULT_SUBSET_NAME
    name = str(subset).strip()
    if not name or name == "default":
        return DEFAULT_SUBSET_NAME
    return name


def load_subset_metadata(
    subset_path: pathlib.Path | str | None = None,
    *,
    subset: str | None = None,
) -> dict[str, Any]:
    """Resolve one named subset (or the default section) of the pinned YAML.

    Returns ``{"subset", "dataset", "default_limit", "task_ids", "tasks"}``
    where ``tasks`` keeps every parsed field (``id``, ``category``,
    ``description``, ``difficulty``, ...). ``subset=None`` (or
    ``"frontier-harness"`` / ``"default"``) selects the top-level ``tasks:``
    section; any other name selects ``subsets.<name>``. An unknown name
    degrades to the default section, and a missing or unreadable file yields
    the empty shape - this never raises.
    """
    path = pathlib.Path(subset_path) if subset_path else PINNED_SUBSET_PATH
    name = _resolve_subset_name(subset)
    metadata: dict[str, Any] = {
        "subset": name,
        "dataset": None,
        "default_limit": None,
        "task_ids": [],
        "tasks": [],
    }
    if not path.is_file():
        return metadata
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return metadata
    try:
        data = _parse_simple_yaml(text)
    except Exception:  # noqa: BLE001 - a malformed file degrades, never raises
        return metadata
    if not isinstance(data, dict):
        return metadata

    section: Any = data
    if name != DEFAULT_SUBSET_NAME:
        subsets = data.get("subsets")
        named = subsets.get(name) if isinstance(subsets, dict) else None
        if isinstance(named, dict):
            section = named
        # Unknown subset names degrade to the default top-level section.

    dataset = section.get("dataset")
    if isinstance(dataset, str) and dataset.strip():
        metadata["dataset"] = dataset.strip()
    limit = section.get("default_limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0:
        metadata["default_limit"] = limit
    tasks = section.get("tasks")
    if isinstance(tasks, list):
        entries = [task for task in tasks if isinstance(task, dict)]
        metadata["tasks"] = entries
        metadata["task_ids"] = [
            task_id
            for task_id in (
                entry.get("id").strip() if isinstance(entry.get("id"), str) else ""
                for entry in entries
            )
            if task_id
        ]
    return metadata


def load_pinned_subset(
    subset_path: pathlib.Path | str | None = None,
    *,
    subset: str | None = None,
) -> tuple[list[str], int | None]:
    """Read the pinned-subset YAML without requiring PyYAML.

    Section-aware: ``subset=None`` (or ``"frontier-harness"`` / ``"default"``)
    returns the top-level ``tasks:`` ids and ``default_limit`` only - named
    ``subsets:`` (e.g. ``tb21``) never leak into the default list. Returns
    ``([], None)`` when the file is missing or unreadable so callers degrade
    to a dataset-level run.
    """
    metadata = load_subset_metadata(subset_path, subset=subset)
    return metadata["task_ids"], metadata["default_limit"]


# ---------------------------------------------------------------------------
# Linux howl binary (container bootstrap)
# ---------------------------------------------------------------------------

def _howl_source_fingerprint(howl_dir: pathlib.Path) -> str:
    """SHA-256 over go.mod, go.sum and every ``*.go`` file under ``howl_dir``.

    Each entry contributes ``<relative POSIX path>:<size>:<mtime_ns>``; the
    digest is stable for an unchanged source tree, so the cache key changes
    exactly when the binary must be rebuilt.
    """
    candidates = {howl_dir / "go.mod", howl_dir / "go.sum"}
    candidates.update(path for path in howl_dir.rglob("*.go") if path.is_file())
    parts: list[str] = []
    for path in sorted(candidates, key=lambda item: item.as_posix()):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        relative = path.relative_to(howl_dir).as_posix()
        parts.append(f"{relative}:{stat.st_size}:{stat.st_mtime_ns}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _remove_quietly(path: pathlib.Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def build_linux_howl_binary(
    *,
    repo_root: pathlib.Path | str | None = None,
    cache_dir: pathlib.Path | str | None = None,
    go_bin: str = "go",
    force_rebuild: bool = False,
    timeout_s: int = 180,
) -> dict[str, Any]:
    """Cross-compile the Linux ``howl`` binary Harbor containers execute.

    Builds ``./cmd/howl`` from ``packages/howl`` with ``GOOS=linux``,
    ``GOARCH=amd64`` and ``CGO_ENABLED=0``, caching the result at
    ``<cache_dir>/howl-linux-amd64-<fingerprint[:12]>`` so repeated benchmark
    runs skip the build. Never raises: every failure becomes
    ``{"ok": False, "missing": ..., "error": ...}`` with an actionable fix.
    """
    root = (
        pathlib.Path(repo_root)
        if repo_root
        else pathlib.Path(__file__).resolve().parents[2]
    )
    howl_dir = root / "packages" / "howl"
    if not (howl_dir / "go.mod").is_file() or not (howl_dir / "cmd" / "howl").is_dir():
        return {
            "ok": False,
            "missing": "source",
            "binary_path": None,
            "cached": False,
            "error": (
                f"WolfePack howl source not found under {howl_dir} "
                "(expected packages/howl/go.mod and packages/howl/cmd/howl)."
            ),
        }

    fingerprint = _howl_source_fingerprint(howl_dir)
    cache_root = (
        pathlib.Path(cache_dir)
        if cache_dir
        else pathlib.Path(tempfile.gettempdir()) / "wolfepack-harbor-howl-cache"
    )
    cached_path = cache_root / f"howl-linux-amd64-{fingerprint[:12]}"
    if (
        not force_rebuild
        and cached_path.is_file()
        and cached_path.stat().st_size > 0
    ):
        return {
            "ok": True,
            "binary_path": str(cached_path),
            "cached": True,
            "fingerprint": fingerprint,
            "error": None,
        }

    go_path = shutil.which(go_bin)
    if go_path is None:
        return {
            "ok": False,
            "missing": "go",
            "binary_path": None,
            "cached": False,
            "error": (
                f"Go toolchain ('{go_bin}') not found on PATH; install Go "
                "(https://go.dev/dl/) or pre-build the Linux howl binary and "
                "pass linux_howl_binary=<path> to HowlHarborAgent."
            ),
        }

    try:
        cache_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": f"cannot create the howl cache dir {cache_root} ({exc}).",
        }

    tmp_out = cache_root / f"{cached_path.name}.tmp{os.getpid()}"
    build_env = dict(os.environ)
    build_env["GOOS"] = "linux"
    build_env["GOARCH"] = "amd64"
    build_env["CGO_ENABLED"] = "0"
    cmd = [
        go_path,
        "build",
        "-trimpath",
        "-ldflags=-s -w",
        "-o",
        str(tmp_out),
        "./cmd/howl",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(howl_dir),
            env=build_env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        _remove_quietly(tmp_out)
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": (
                f"go build of packages/howl/cmd/howl timed out after {timeout_s}s."
            ),
        }
    except OSError as exc:
        _remove_quietly(tmp_out)
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": (
                f"go build of packages/howl/cmd/howl could not run ({exc})."
            ),
        }

    if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if len(detail) > 400:
            detail = detail[-400:]
        _remove_quietly(tmp_out)
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": (
                f"go build of packages/howl/cmd/howl exited with code "
                f"{proc.returncode}." + (f" {detail}" if detail else "")
            ),
        }

    os.replace(tmp_out, cached_path)
    return {
        "ok": True,
        "binary_path": str(cached_path),
        "cached": False,
        "fingerprint": fingerprint,
        "error": None,
    }


def collect_wolfepack_bundle(
    *,
    repo_root: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Locate the WolfePack assets a Linux container needs: skills + rules.

    Skills are the sorted ``skills/*/SKILL.md`` subdirectories; the standing
    rules are ``templates/antigravity-plugin-AGENTS.md`` (falling back to the
    repo ``CLAUDE.md``). Missing pieces are reported as ``None`` - this never
    raises.
    """
    root = (
        pathlib.Path(repo_root)
        if repo_root
        else pathlib.Path(__file__).resolve().parents[2]
    )
    skills_dir = root / "skills"
    skill_names: list[str] = []
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir(), key=lambda item: item.name):
            if child.is_dir() and (child / "SKILL.md").is_file():
                skill_names.append(child.name)
    rules_path = root / "templates" / "antigravity-plugin-AGENTS.md"
    if not rules_path.is_file():
        fallback = root / "CLAUDE.md"
        rules_path = fallback if fallback.is_file() else rules_path
    return {
        "repo_root": str(root),
        "skills_dir": str(skills_dir) if skills_dir.is_dir() else None,
        "skill_names": skill_names,
        "standing_rules_path": str(rules_path) if rules_path.is_file() else None,
    }


def _stage_operations(
    *,
    binary_src: str | None,
    bundle: Mapping[str, Any],
    remote_bin_path: str,
    remote_wolfepack_dir: str,
    upload_dir_available: bool,
) -> list[tuple[str, ...]]:
    """Ordered staging plan shared by the sync and async runners.

    Each operation is ``("exec", command)``, ``("upload_file", src, dst)`` or
    ``("upload_dir", src, dst)``, so both environments stage exactly the same
    content: the howl binary, the WolfePack skills, the standing rules and
    the repo-root marker stubs howl's discovery expects.
    """
    q = shlex.quote
    wolfepack = remote_wolfepack_dir.rstrip("/") or "/"
    remote_skills = f"{wolfepack}/skills"
    remote_rules = f"{wolfepack}/rules"
    remote_wolfeden = f"{wolfepack}/packages/wolfeden"

    dirs = [remote_skills, remote_rules, remote_wolfeden]
    if "/" in remote_bin_path:
        dirs.append(remote_bin_path.rsplit("/", 1)[0])
    ops: list[tuple[str, ...]] = [
        ("exec", "mkdir -p " + " ".join(q(directory) for directory in dirs))
    ]

    if binary_src is not None:
        ops.append(("upload_file", str(binary_src), remote_bin_path))
        ops.append(("exec", f"chmod +x {q(remote_bin_path)}"))

    skills_dir = bundle.get("skills_dir")
    if skills_dir:
        if upload_dir_available:
            ops.append(("upload_dir", str(skills_dir), remote_skills))
        else:
            for skill_name in bundle.get("skill_names", []):
                local_skill = pathlib.Path(str(skills_dir)) / skill_name / "SKILL.md"
                remote_skill = f"{remote_skills}/{skill_name}/SKILL.md"
                ops.append(("upload_file", str(local_skill), remote_skill))

    rules_path = bundle.get("standing_rules_path")
    if rules_path:
        remote_rules_file = f"{remote_rules}/{_STANDING_RULES_REMOTE_NAME}"
        ops.append(("upload_file", str(rules_path), remote_rules_file))

    claude_md_remote = f"{wolfepack}/CLAUDE.md"
    server_py_remote = f"{remote_wolfeden}/server.py"
    ops.append((
        "exec",
        f"printf '%s\\n' {q(_CONTAINER_CLAUDE_MD_STUB)} > {q(claude_md_remote)}",
    ))
    ops.append((
        "exec",
        f"printf '%s\\n' {q(_CONTAINER_SERVER_PY_STUB)} > {q(server_py_remote)}",
    ))
    return ops


def _run_stage_operations(environment: Any, ops: Sequence[tuple[str, ...]]) -> None:
    for op in ops:
        kind = op[0]
        if kind == "exec":
            environment.exec(op[1])
        elif kind == "upload_file":
            environment.upload_file(op[1], op[2])
        elif kind == "upload_dir":
            environment.upload_dir(op[1], op[2])


async def _run_stage_operations_async(
    environment: Any, ops: Sequence[tuple[str, ...]]
) -> None:
    for op in ops:
        kind = op[0]
        if kind == "exec":
            await environment.exec(op[1])
        elif kind == "upload_file":
            await environment.upload_file(op[1], op[2])
        elif kind == "upload_dir":
            await environment.upload_dir(op[1], op[2])


def _exec_result_parts(result: Any) -> tuple[int | None, str, str]:
    """Best-effort ``(exit_code, stdout, stderr)`` from a Harbor exec result.

    Harbor's result shapes vary across versions; anything unrecognised
    degrades to ``(None, text, "")`` instead of raising.
    """
    if result is None:
        return None, "", ""
    if isinstance(result, (str, bytes)):
        return None, _as_text(result), ""
    if isinstance(result, int) and not isinstance(result, bool):
        return result, "", ""
    exit_code = getattr(result, "exit_code", None)
    if exit_code is None:
        exit_code = getattr(result, "returncode", None)
    stdout = _as_text(getattr(result, "stdout", ""))
    stderr = _as_text(getattr(result, "stderr", ""))
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return exit_code, stdout, stderr
    return None, stdout or _as_text(result), stderr


def _exec_result_has_output(result: Any) -> bool:
    exit_code, stdout, _ = _exec_result_parts(result)
    if exit_code not in (None, 0):
        return False
    return bool((stdout or "").strip())


def _container_has_howl(environment: Any) -> bool:
    """Best effort: is ``howl`` already on the container's PATH?"""
    try:
        result = environment.exec("command -v howl")
    except Exception:  # noqa: BLE001 - a failed probe just means "not found"
        return False
    return _exec_result_has_output(result)


async def _container_has_howl_async(environment: Any) -> bool:
    try:
        result = await environment.exec("command -v howl")
    except Exception:  # noqa: BLE001
        return False
    return _exec_result_has_output(result)


def _stage_result_staged(
    remote_bin_path: str,
    remote_wolfepack_dir: str,
    bundle: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "staged",
        "staged": True,
        "fallback": None,
        "warning": None,
        "error": None,
        "binary_path": remote_bin_path,
        "remote_howl_path": remote_bin_path,
        "remote_wolfepack_dir": remote_wolfepack_dir,
        "skills_dir": bundle.get("skills_dir"),
        "skill_names": list(bundle.get("skill_names", [])),
        "standing_rules_path": bundle.get("standing_rules_path"),
    }


def _stage_result_preinstalled(build_error: str | None) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "container-preinstalled",
        "staged": False,
        "fallback": "existing_container_howl",
        "warning": build_error,
        "error": None,
        "binary_path": None,
        "remote_howl_path": "howl",
    }


def _stage_result_failed(error: str | None, mode: str = "bootstrap-failed") -> dict[str, Any]:
    return {
        "ok": False,
        "mode": mode,
        "staged": False,
        "fallback": None,
        "error": error,
        "binary_path": None,
        "remote_howl_path": None,
    }


def stage_howl_in_environment(
    environment: Any,
    *,
    repo_root: pathlib.Path | str | None = None,
    cache_dir: pathlib.Path | str | None = None,
    go_bin: str = "go",
    binary_path: pathlib.Path | str | None = None,
    remote_bin_path: str = REMOTE_HOWL_PATH,
    remote_wolfepack_dir: str = REMOTE_WOLFE_DIR,
) -> dict[str, Any]:
    """Stage the Linux howl binary + WolfePack bundle into a container (sync).

    Uploads the cross-compiled binary to ``remote_bin_path`` (or uses
    ``binary_path`` when given), creates the ``/opt/wolfepack`` tree, stages
    the skills and standing rules, and writes the repo marker stubs howl's
    root discovery expects. When the cross-compile fails (e.g. no Go
    toolchain) it falls back to a ``howl`` already installed in the container;
    when neither exists it reports ``bootstrap-failed``. Never raises.
    """
    bundle = collect_wolfepack_bundle(repo_root=repo_root)

    if binary_path is not None:
        local_binary = pathlib.Path(binary_path)
        if not local_binary.is_file():
            return _stage_result_failed(f"linux_howl_binary not found: {local_binary}")
        build_result: dict[str, Any] = {"ok": True, "error": None}
        binary_src = str(local_binary)
    else:
        build_result = build_linux_howl_binary(
            repo_root=repo_root, cache_dir=cache_dir, go_bin=go_bin
        )
        binary_src = build_result.get("binary_path") if build_result.get("ok") else None

    if not build_result.get("ok"):
        if _container_has_howl(environment):
            return _stage_result_preinstalled(build_result.get("error"))
        return _stage_result_failed(build_result.get("error"))

    ops = _stage_operations(
        binary_src=binary_src,
        bundle=bundle,
        remote_bin_path=remote_bin_path,
        remote_wolfepack_dir=remote_wolfepack_dir,
        upload_dir_available=hasattr(environment, "upload_dir"),
    )
    try:
        _run_stage_operations(environment, ops)
    except Exception as exc:  # noqa: BLE001 - reported as a stage failure, never raised
        return _stage_result_failed(
            f"staging howl into the container failed: {exc}", mode="stage-failed"
        )
    return _stage_result_staged(remote_bin_path, remote_wolfepack_dir, bundle)


async def stage_howl_in_environment_async(
    environment: Any,
    *,
    repo_root: pathlib.Path | str | None = None,
    cache_dir: pathlib.Path | str | None = None,
    go_bin: str = "go",
    binary_path: pathlib.Path | str | None = None,
    remote_bin_path: str = REMOTE_HOWL_PATH,
    remote_wolfepack_dir: str = REMOTE_WOLFE_DIR,
) -> dict[str, Any]:
    """Async counterpart of :func:`stage_howl_in_environment` for Harbor
    0.30.0's async ``BaseEnvironment``. Same semantics, ``await``ed."""
    bundle = collect_wolfepack_bundle(repo_root=repo_root)

    if binary_path is not None:
        local_binary = pathlib.Path(binary_path)
        if not local_binary.is_file():
            return _stage_result_failed(f"linux_howl_binary not found: {local_binary}")
        build_result = {"ok": True, "error": None}
        binary_src = str(local_binary)
    else:
        build_result = build_linux_howl_binary(
            repo_root=repo_root, cache_dir=cache_dir, go_bin=go_bin
        )
        binary_src = build_result.get("binary_path") if build_result.get("ok") else None

    if not build_result.get("ok"):
        if await _container_has_howl_async(environment):
            return _stage_result_preinstalled(build_result.get("error"))
        return _stage_result_failed(build_result.get("error"))

    ops = _stage_operations(
        binary_src=binary_src,
        bundle=bundle,
        remote_bin_path=remote_bin_path,
        remote_wolfepack_dir=remote_wolfepack_dir,
        upload_dir_available=hasattr(environment, "upload_dir"),
    )
    try:
        await _run_stage_operations_async(environment, ops)
    except Exception as exc:  # noqa: BLE001 - reported as a stage failure, never raised
        return _stage_result_failed(
            f"staging howl into the container failed: {exc}", mode="stage-failed"
        )
    return _stage_result_staged(remote_bin_path, remote_wolfepack_dir, bundle)


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------

def _environment_is_async(environment: Any) -> bool:
    """True when Harbor's environment methods are coroutine functions."""
    for attr in ("exec", "upload_file"):
        func = getattr(environment, attr, None)
        if func is not None and inspect.iscoroutinefunction(func):
            return True
    return False


class HowlHarborAgent(_HarborBaseAgent):
    """Harbor-compatible agent that delegates each task to ``howl run``.

    Accepts both Harbor 0.30.0's constructor kwargs (``logs_dir``,
    ``model_name``, ``extra_env``) and this module's own (``model``,
    ``effort``, ``permission_mode``, ...), so it instantiates under either
    protocol. Duck-typed against Harbor's agent protocol when the ``harbor``
    package is absent; subclasses ``harbor.agents.base.BaseAgent`` when it is
    installed. ``run`` returns a plain dict with the process outcome and
    extracted run telemetry.
    """

    def __init__(
        self,
        *,
        logs_dir: pathlib.Path | str | None = None,
        model_name: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        model: str | None = None,
        effort: str = DEFAULT_EFFORT,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        howl_cmd: str | Sequence[str] = "howl",
        repo_root: pathlib.Path | str | None = None,
        cache_dir: pathlib.Path | str | None = None,
        go_bin: str = "go",
        linux_howl_binary: pathlib.Path | str | None = None,
        **kwargs: Any,
    ) -> None:
        normalized_extra_env: dict[str, str] = (
            {str(key): str(value) for key, value in dict(extra_env).items()}
            if extra_env
            else {}
        )
        resolved_model = model or model_name or DEFAULT_MODEL
        if _HarborBaseAgent is not object:
            resolved_logs = (
                pathlib.Path(logs_dir)
                if logs_dir is not None
                else pathlib.Path(tempfile.gettempdir()) / "wolfepack-harbor-logs"
            )
            try:
                super().__init__(
                    logs_dir=resolved_logs,
                    model_name=resolved_model,
                    extra_env=normalized_extra_env or None,
                    **kwargs,
                )
            except TypeError:
                super().__init__(
                    logs_dir=resolved_logs,
                    model_name=resolved_model,
                )
            self._extra_env = normalized_extra_env
        else:
            self.logs_dir = pathlib.Path(logs_dir) if logs_dir is not None else None
            self.model_name = resolved_model
            self._extra_env = normalized_extra_env
        self.model = resolved_model
        self.effort = effort
        self.permission_mode = permission_mode
        self.timeout_s = timeout_s
        self.howl_cmd = howl_cmd
        self.repo_root = repo_root
        self.cache_dir = cache_dir
        self.go_bin = go_bin
        self.linux_howl_binary = linux_howl_binary
        # Harbor may pass constructor extras this adapter does not use.
        self.extra_kwargs: dict[str, Any] = dict(kwargs)
        self._environment: Any = None
        self._bootstrap: dict[str, Any] | None = None

    if _HarborBaseAgent is object:
        @property
        def extra_env(self) -> dict[str, str]:
            return dict(self._extra_env)

    @staticmethod
    def name() -> str:
        return "howl"

    def version(self) -> str:
        return __version__

    def setup(self, environment: Any = None) -> Any:
        """Prepare the run environment; returns the bootstrap report.

        ``None`` (host-side execution) needs no staging. A container
        environment is staged inline (sync) or via the coroutine returned
        here (async Harbor 0.30.0 environment, which Harbor awaits).
        """
        self._environment = environment
        if environment is None or not hasattr(environment, "exec"):
            # Host-side, or a path-only object Harbor handed us: nothing to
            # stage inside a container.
            self._bootstrap = {
                "ok": True,
                "mode": "host",
                "staged": False,
                "error": None,
            }
            return self._bootstrap
        if _environment_is_async(environment):
            return self._setup_async(environment)
        self._bootstrap = stage_howl_in_environment(
            environment,
            repo_root=self.repo_root,
            cache_dir=self.cache_dir,
            go_bin=self.go_bin,
            binary_path=self.linux_howl_binary,
        )
        return self._bootstrap

    async def _setup_async(self, environment: Any) -> dict[str, Any]:
        self._bootstrap = await stage_howl_in_environment_async(
            environment,
            repo_root=self.repo_root,
            cache_dir=self.cache_dir,
            go_bin=self.go_bin,
            binary_path=self.linux_howl_binary,
        )
        return self._bootstrap

    def run(
        self,
        instruction: str,
        environment: Any = None,
        context: Any = None,
    ) -> dict[str, Any]:
        """Run one FrontierHarness task through ``howl run``.

        Container environments (anything with ``exec``) run inside the
        container against a throwaway ``/tmp/wolfepack-harbor-<uuid>``
        sandbox; async environments return the coroutine Harbor awaits.
        Everything else (host-side, ``environment=None`` or a path-only
        object) keeps the sandboxed local ``howl run`` execution.
        """
        env_source = environment if environment is not None else self._environment
        if env_source is not None and hasattr(env_source, "exec"):
            if _environment_is_async(env_source):
                return self._run_in_container_async(instruction, env_source, context)
            return self._run_in_container_sync(instruction, env_source, context)
        return self._run_on_host(instruction, env_source, context)

    # -- container execution ------------------------------------------------

    def _remote_howl_command(self) -> str:
        """The howl executable to invoke inside the container."""
        bootstrap = self._bootstrap if isinstance(self._bootstrap, dict) else {}
        remote = bootstrap.get("remote_howl_path")
        if isinstance(remote, str) and remote:
            return remote
        return REMOTE_HOWL_PATH

    def _docker_basalt_url(self) -> str | None:
        """Basalt endpoint for Dockerized containers, when the model is local."""
        model = (self.model or "").strip().lower()
        if model == "local-basalt" or model.startswith("basalt/"):
            return DEFAULT_DOCKER_BASALT_URL
        return None

    def _run_in_container_sync(
        self, instruction: str, environment: Any, context: Any
    ) -> dict[str, Any]:
        outcome = _new_outcome()
        bootstrap = self._bootstrap if isinstance(self._bootstrap, dict) else {}
        if bootstrap.get("ok") is False:
            outcome["exit_code"] = 127
            outcome["error"] = (
                bootstrap.get("error")
                or "howl could not be staged in the container (bootstrap failed)."
            )
            return outcome

        sandbox = f"/tmp/{SANDBOX_PREFIX}{uuid.uuid4().hex}"
        local_dir = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        task_file = f"{sandbox}/task.md"
        script = _container_run_script(
            sandbox=sandbox,
            remote_wolfepack_dir=REMOTE_WOLFE_DIR,
            remote_howl=self._remote_howl_command(),
            model=self.model,
            effort=self.effort,
            permission_mode=self.permission_mode,
            task_file=task_file,
            basalt_url=self._docker_basalt_url(),
            extra_env=self.extra_env,
        )
        try:
            instruction_file = local_dir / "task.md"
            instruction_file.write_text(
                instruction or "", encoding="utf-8", newline="\n"
            )
            environment.exec(f"mkdir -p {shlex.quote(sandbox)}")
            environment.upload_file(str(instruction_file), task_file)
            start = time.monotonic()
            try:
                result = environment.exec(script)
            finally:
                outcome["duration_s"] = round(time.monotonic() - start, 3)
            outcome["exit_code"], outcome["stdout"], outcome["stderr"] = (
                _exec_result_parts(result)
            )
            telemetry, cache_tokens = self._container_telemetry(
                environment, sandbox
            )
            outcome.update(telemetry)
            _populate_context(context, outcome, cache_tokens)
        except Exception as exc:  # noqa: BLE001 - reported in the outcome, never raised
            outcome["error"] = f"container execution failed: {exc}"
            if outcome["exit_code"] is None:
                outcome["exit_code"] = 1
        finally:
            # Standing Rule #7: remove the throwaway sandbox, both sides.
            try:
                environment.exec(f"rm -rf {shlex.quote(sandbox)}")
            except Exception:  # noqa: BLE001 - cleanup must never mask the outcome
                pass
            shutil.rmtree(str(local_dir), ignore_errors=True)
        return outcome

    async def _run_in_container_async(
        self, instruction: str, environment: Any, context: Any
    ) -> dict[str, Any]:
        outcome = _new_outcome()
        bootstrap = self._bootstrap if isinstance(self._bootstrap, dict) else {}
        if bootstrap.get("ok") is False:
            outcome["exit_code"] = 127
            outcome["error"] = (
                bootstrap.get("error")
                or "howl could not be staged in the container (bootstrap failed)."
            )
            return outcome

        sandbox = f"/tmp/{SANDBOX_PREFIX}{uuid.uuid4().hex}"
        local_dir = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        task_file = f"{sandbox}/task.md"
        script = _container_run_script(
            sandbox=sandbox,
            remote_wolfepack_dir=REMOTE_WOLFE_DIR,
            remote_howl=self._remote_howl_command(),
            model=self.model,
            effort=self.effort,
            permission_mode=self.permission_mode,
            task_file=task_file,
            basalt_url=self._docker_basalt_url(),
            extra_env=self.extra_env,
        )
        try:
            instruction_file = local_dir / "task.md"
            instruction_file.write_text(
                instruction or "", encoding="utf-8", newline="\n"
            )
            await environment.exec(f"mkdir -p {shlex.quote(sandbox)}")
            await environment.upload_file(str(instruction_file), task_file)
            start = time.monotonic()
            try:
                result = await environment.exec(script)
            finally:
                outcome["duration_s"] = round(time.monotonic() - start, 3)
            outcome["exit_code"], outcome["stdout"], outcome["stderr"] = (
                _exec_result_parts(result)
            )
            telemetry, cache_tokens = await self._container_telemetry_async(
                environment, sandbox
            )
            outcome.update(telemetry)
            _populate_context(context, outcome, cache_tokens)
        except Exception as exc:  # noqa: BLE001 - reported in the outcome, never raised
            outcome["error"] = f"container execution failed: {exc}"
            if outcome["exit_code"] is None:
                outcome["exit_code"] = 1
        finally:
            # Standing Rule #7: remove the throwaway sandbox, both sides.
            try:
                await environment.exec(f"rm -rf {shlex.quote(sandbox)}")
            except Exception:  # noqa: BLE001 - cleanup must never mask the outcome
                pass
            shutil.rmtree(str(local_dir), ignore_errors=True)
        return outcome

    def _container_telemetry(
        self, environment: Any, sandbox: str
    ) -> tuple[dict[str, Any], int]:
        """Read the newest run meta howl left in the container sandbox."""
        try:
            result = environment.exec(_container_telemetry_script(sandbox))
        except Exception:  # noqa: BLE001 - telemetry is best effort
            return _empty_telemetry(), 0
        _, stdout, _ = _exec_result_parts(result)
        text = (stdout or "").strip()
        if not text:
            return _empty_telemetry(), 0
        try:
            meta = json.loads(text)
        except json.JSONDecodeError:
            return _empty_telemetry(), 0
        return _meta_telemetry(meta), _cache_token_count(meta)

    async def _container_telemetry_async(
        self, environment: Any, sandbox: str
    ) -> tuple[dict[str, Any], int]:
        try:
            result = await environment.exec(_container_telemetry_script(sandbox))
        except Exception:  # noqa: BLE001 - telemetry is best effort
            return _empty_telemetry(), 0
        _, stdout, _ = _exec_result_parts(result)
        text = (stdout or "").strip()
        if not text:
            return _empty_telemetry(), 0
        try:
            meta = json.loads(text)
        except json.JSONDecodeError:
            return _empty_telemetry(), 0
        return _meta_telemetry(meta), _cache_token_count(meta)

    # -- host execution -----------------------------------------------------

    def _run_on_host(
        self, instruction: str, environment: Any, context: Any
    ) -> dict[str, Any]:
        """Host-side execution: sandboxed ``howl run`` via subprocess.

        ``environment``/``context`` are Harbor's objects; their working
        directory is probed best-effort (see :func:`_resolve_workspace`) and
        the current directory is the fallback.
        """
        workspace = _resolve_workspace(environment, context)
        sandbox = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))

        outcome = _new_outcome()
        try:
            env = _isolated_env(sandbox, extra_env=self.extra_env)
            prompt_file = sandbox / "instruction.md"
            prompt_file.write_text(instruction or "", encoding="utf-8", newline="\n")
            cmd_prefix = (
                [self.howl_cmd]
                if isinstance(self.howl_cmd, str)
                else list(self.howl_cmd)
            )
            cmd = [
                *cmd_prefix,
                "run",
                "--model",
                self.model,
                "--cwd",
                str(workspace),
                "--effort",
                self.effort,
                "--permission-mode",
                self.permission_mode,
                "--task-file",
                str(prompt_file),
            ]

            start = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(workspace),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    encoding="utf-8",
                    errors="replace",
                )
            except FileNotFoundError:
                outcome["exit_code"] = 127
                outcome["error"] = (
                    f"howl executable not found ({cmd[0]}); "
                    "install WolfePack in the Harbor environment."
                )
            except subprocess.TimeoutExpired as exc:
                outcome["exit_code"] = 124
                outcome["error"] = f"howl run timed out after {self.timeout_s}s."
                outcome["stdout"] = _as_text(exc.stdout)
                outcome["stderr"] = _as_text(exc.stderr)
            else:
                outcome["exit_code"] = proc.returncode
                outcome["stdout"] = proc.stdout or ""
                outcome["stderr"] = proc.stderr or ""
            finally:
                outcome["duration_s"] = round(time.monotonic() - start, 3)

            # Telemetry must be read before the sandbox is removed.
            outcome.update(_extract_meta_telemetry(sandbox))
        finally:
            shutil.rmtree(str(sandbox), ignore_errors=True)

        return outcome


def _new_outcome() -> dict[str, Any]:
    """The outcome dict shape every execution path returns."""
    return {
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "duration_s": 0.0,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "resolved_model": None,
        "error": None,
    }


def _container_run_script(
    *,
    sandbox: str,
    remote_wolfepack_dir: str,
    remote_howl: str,
    model: str,
    effort: str,
    permission_mode: str,
    task_file: str,
    basalt_url: str | None,
    extra_env: Mapping[str, str] | None,
) -> str:
    """POSIX-sh script that runs one howl task inside the container sandbox.

    Standing Rule #7: every state dir lives under the throwaway sandbox,
    every ``WOLFEDEN_*`` variable is unset, and ``WOLFEPACK_BENCHMARK_MODE=1``
    marks the run. The staged bundle is copied into ``$CLAUDE_HOME`` when it
    exists. The script's exit status is howl's (it is the last command).
    """
    q = shlex.quote
    wolfepack = remote_wolfepack_dir.rstrip("/") or "/"
    lines: list[str] = []
    # Harbor's extra_env first, so the isolation settings below always win.
    if extra_env:
        for key in sorted(extra_env):
            lines.append(f"export {key}={q(str(extra_env[key]))}")
    lines.extend([
        f"SANDBOX={q(sandbox)}",
        'export CLAUDE_HOME="$SANDBOX/.claude"',
        'export WOLFE_DIR="$SANDBOX/.wolfepack"',
        'export RUNS_DIR="$SANDBOX/runs"',
        'export WOLFEPACK_RUNS_DIR="$SANDBOX/runs"',
        'export WOLFEPACK_PROJECTS_DIR="$SANDBOX/.wolfepack/projects"',
        'export WOLFEPACK_MEMORY_DIR="$SANDBOX/.wolfepack/memory"',
        'export WOLFE_PACK_REPO="$SANDBOX"',
        "export WOLFEPACK_BENCHMARK_MODE=1",
    ])
    if basalt_url:
        lines.append(f"export WOLFEPACK_BASALT_URL={q(basalt_url)}")
        lines.append(f"export BASALT_URL={q(basalt_url)}")
    lines.append(
        "for v in $(env | grep '^WOLFEDEN_' | cut -d= -f1); do unset \"$v\"; done"
    )
    lines.append(
        'mkdir -p "$CLAUDE_HOME/rules" "$CLAUDE_HOME/skills" "$RUNS_DIR" '
        '"$SANDBOX/packages/wolfeden"'
    )
    lines.append('touch "$SANDBOX/CLAUDE.md" "$SANDBOX/packages/wolfeden/server.py"')
    rules_dir = f"{wolfepack}/rules"
    skills_dir = f"{wolfepack}/skills"
    lines.append(
        f'if [ -d {q(rules_dir)} ]; then cp -r {q(rules_dir)}/. "$CLAUDE_HOME/rules/"; fi'
    )
    lines.append(
        f'if [ -d {q(skills_dir)} ]; then cp -r {q(skills_dir)}/. "$CLAUDE_HOME/skills/"; fi'
    )
    lines.append(
        f"{q(remote_howl)} run --model {q(model)} --effort {q(effort)} "
        f"--permission-mode {q(permission_mode)} --task-file {q(task_file)}"
    )
    return "\n".join(lines) + "\n"


def _container_telemetry_script(sandbox: str) -> str:
    """Print the newest ``*.meta.json`` howl left in the sandbox runs dirs."""
    root = sandbox.rstrip("/")
    runs = shlex.quote(f"{root}/runs")
    pkg_runs = shlex.quote(f"{root}/packages/packrun/runs")
    return (
        f"f=$(ls -t {runs}/*.meta.json {pkg_runs}/*.meta.json 2>/dev/null | head -n 1); "
        'if [ -n "$f" ]; then cat "$f"; fi'
    )


def _populate_context(
    context: Any, outcome: Mapping[str, Any], cache_tokens: int
) -> None:
    """Fill Harbor's context object with the run telemetry (best effort)."""
    if context is None:
        return
    metadata = {
        "resolved_model": outcome.get("resolved_model"),
        "turns": outcome.get("turns"),
        "duration_s": outcome.get("duration_s"),
        "exit_code": outcome.get("exit_code"),
    }
    values = {
        "n_input_tokens": outcome.get("input_tokens", 0),
        "n_output_tokens": outcome.get("output_tokens", 0),
        "n_cache_tokens": cache_tokens,
        "cost_usd": outcome.get("cost_usd", 0.0),
        "metadata": metadata,
    }
    for key, value in values.items():
        try:
            setattr(context, key, value)
        except (AttributeError, TypeError):
            try:
                context[key] = value
            except Exception:  # noqa: BLE001 - context shape is Harbor's; never fail the run
                pass


def _resolve_workspace(environment: Any, context: Any) -> pathlib.Path:
    """Best-effort working directory for the task, from Harbor's objects."""
    for obj in (environment, context):
        if obj is None:
            continue
        for attr in ("cwd", "workdir", "working_dir", "task_dir"):
            value = getattr(obj, attr, None)
            if not value:
                continue
            path = pathlib.Path(str(value))
            if path.is_dir():
                return path
    return pathlib.Path.cwd()


def _isolated_env(
    sandbox_root: pathlib.Path | str,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Sandboxed environment for one Harbor task.

    Mirrors ``benchmarks/coder_eval/howl_adapter.build_isolated_env`` (kept
    self-contained so this module loads however Harbor resolves the import
    path): all state dirs inside the sandbox, ``WOLFEPACK_BENCHMARK_MODE=1``,
    every ``WOLFEDEN_*`` variable removed (Standing Rule #7 - benchmark runs
    must never post sidebar previews, wake parents or hit live APIs), and
    ``WOLFE_PACK_REPO`` pinned with the marker stubs howl's repo-root
    discovery expects so run logs never land in a live checkout.
    """
    root = pathlib.Path(sandbox_root)
    env: dict[str, str] = dict(base_env) if base_env is not None else dict(os.environ)

    # Harbor's extra_env first; the isolation settings below always win.
    if extra_env:
        for key, value in extra_env.items():
            env[str(key)] = str(value)

    env["CLAUDE_HOME"] = str(root / ".claude")
    env["WOLFE_DIR"] = str(root / ".wolfepack")
    env["RUNS_DIR"] = str(root / "runs")
    env["WOLFEPACK_RUNS_DIR"] = str(root / "runs")
    env["WOLFEPACK_PROJECTS_DIR"] = str(root / ".wolfepack" / "projects")
    env["WOLFEPACK_MEMORY_DIR"] = str(root / ".wolfepack" / "memory")
    env["WOLFEPACK_BENCHMARK_MODE"] = "1"
    # Standing Rule #7: strip every WOLFEDEN_* variable, whatever its name.
    for key in [name for name in env if name.startswith("WOLFEDEN_")]:
        env.pop(key, None)
    env["WOLFE_PACK_REPO"] = str(root)

    for directory in (root / ".claude", root / ".wolfepack" / "projects", root / "runs"):
        directory.mkdir(parents=True, exist_ok=True)

    claude_md = root / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text(
            "# Benchmark sandbox stub\n\n"
            "Created by benchmarks/frontier_harness/howl_harbor_agent.py so\n"
            "`howl run` resolves its run-log directory inside the sandbox.\n",
            encoding="utf-8",
            newline="\n",
        )
    marker_dir = root / "packages" / "wolfeden"
    marker_dir.mkdir(parents=True, exist_ok=True)
    server_stub = marker_dir / "server.py"
    if not server_stub.exists():
        server_stub.write_text(
            "# Benchmark sandbox stub: see CLAUDE.md in the sandbox root.\n",
            encoding="utf-8",
            newline="\n",
        )
    return env


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _empty_telemetry() -> dict[str, Any]:
    return {
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "resolved_model": None,
    }


def _meta_telemetry(meta: Any) -> dict[str, Any]:
    """Project one parsed meta.json dict onto the telemetry outcome fields."""
    telemetry = _empty_telemetry()
    if not isinstance(meta, dict):
        return telemetry
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    nested = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    telemetry["turns"] = _as_int(usage.get("num_turns"))
    telemetry["input_tokens"] = _as_int(nested.get("input_tokens"))
    telemetry["output_tokens"] = _as_int(nested.get("output_tokens"))
    cost = usage.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        telemetry["cost_usd"] = float(cost)
    telemetry["resolved_model"] = meta.get("resolved_model") or meta.get("model")
    model = (telemetry["resolved_model"] or "").strip().lower()
    if model in ("local-basalt", "local-vllm") or model.startswith(("basalt/", "vllm/")):
        telemetry["cost_usd"] = 0.0
    return telemetry


def _cache_token_count(meta: Any) -> int:
    """Prompt-cache tokens (read + creation) from one parsed meta.json dict."""
    if not isinstance(meta, dict):
        return 0
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    total = 0
    for source in (usage, usage.get("usage")):
        if isinstance(source, dict):
            for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
                total += _as_int(source.get(key))
    return total


def _extract_meta_telemetry(sandbox: pathlib.Path) -> dict[str, Any]:
    """Read the newest run log howl left in the sandbox (meta.json only).

    Harbor tasks run as a single howl invocation, so ``meta.json`` already
    carries the final accumulated usage; the result-event summation across
    resume invocations lives in the coder_eval adapter, which this module
    deliberately does not import (it must load however Harbor resolves the
    import path). Local models always report ``cost_usd`` of 0.0.
    """
    candidates = (
        sandbox / "runs",
        sandbox / ".claude" / "packrun-runs",
        sandbox / "packages" / "packrun" / "runs",
    )
    runs_dir = next(
        (c for c in candidates if c.is_dir() and next(c.glob("*.meta.json"), None)),
        candidates[0],
    )
    if not runs_dir.is_dir():
        return _empty_telemetry()
    meta_paths = sorted(
        runs_dir.glob("*.meta.json"), key=lambda p: (p.stat().st_mtime, p.name)
    )
    if not meta_paths:
        return _empty_telemetry()
    try:
        meta = json.loads(meta_paths[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_telemetry()
    return _meta_telemetry(meta)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    """Operator CLI: ``--preflight`` checks the toolchain, ``--print-cmd``
    shows the harbor invocation (pinned subset by default, capped at the
    subset's ``default_limit``). ``--subset`` selects a named section under
    ``subsets:`` in the pinned-subset YAML (e.g. ``tb21``), resolving its
    dataset, task ids and limit unless ``--dataset``/``--limit`` override.
    With no flags it runs the preflight and then prints the command.
    """
    parser = argparse.ArgumentParser(
        prog="howl_harbor_agent",
        description="Harbor agent adapter for WolfePack's howl harness.",
    )
    parser.add_argument(
        "--preflight", action="store_true",
        help="Check harbor + docker availability and exit",
    )
    parser.add_argument(
        "--print-cmd", action="store_true",
        help="Print the harbor run command and exit",
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL,
        help=f"Pup model alias or route (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--dataset", default=None,
        help=(
            "Harbor dataset override (default: the selected subset's dataset, "
            f"{DEFAULT_DATASET})"
        ),
    )
    parser.add_argument(
        "--subset", default=None,
        help=(
            "Named subset under 'subsets:' in pinned-subset.yaml "
            "(e.g. tb21); default: the top-level frontier-harness section"
        ),
    )
    parser.add_argument(
        "--harbor-bin", default="harbor",
        help="harbor executable name or path (default: harbor)",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Task cap (default: the pinned subset's default_limit)",
    )
    parser.add_argument(
        "--full", action="store_true",
        help="Run the whole dataset instead of the pinned subset",
    )
    parser.add_argument(
        "--output-dir", default=None,
        help="Pass --jobs-dir <dir> to harbor",
    )
    args = parser.parse_args(argv)

    metadata = load_subset_metadata(subset=args.subset)
    task_ids = metadata["task_ids"]
    default_limit = metadata["default_limit"]
    dataset = (
        args.dataset
        if args.dataset is not None
        else (metadata["dataset"] or DEFAULT_DATASET)
    )
    limit = args.limit if args.limit is not None else default_limit

    if args.preflight:
        report = check_preflight(harbor_bin=args.harbor_bin)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    cmd = build_harbor_command(
        model=args.model,
        dataset=dataset,
        task_ids=None if args.full else task_ids,
        limit=limit,
        full=args.full,
        output_dir=args.output_dir,
        harbor_bin=args.harbor_bin,
    )

    if args.print_cmd:
        print(" ".join(cmd))
        return 0

    report = check_preflight(harbor_bin=args.harbor_bin)
    print(json.dumps(report, indent=2))
    print(" ".join(cmd))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())