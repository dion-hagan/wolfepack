"""Harbor agent adapter: expose WolfePack's ``howl`` harness to the
FrontierHarness Eval dataset.

Registered with Harbor as::

    harbor run -d frontier-harness-eval/frontier-harness-eval@v1.1.0 \
        --agent-import-path benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent

The module is stdlib-only and imports without the ``harbor`` package installed:
:class:`HowlHarborAgent` follows Harbor's duck-typed agent protocol (``name()``,
``version()``, ``setup(environment)``, ``run(instruction, environment,
context)``). Each task delegates to ``howl run --model <model> --effort max
--permission-mode acceptEdits``; the execution environment must provide the
``howl`` executable (host install or a container image that includes it).

Isolation (Standing Rule #7) mirrors ``benchmarks/coder_eval/howl_adapter.py``:
every task runs with ``CLAUDE_HOME`` / ``WOLFE_DIR`` / ``RUNS_DIR`` and the
``WOLFEPACK_*`` state directories inside a throwaway ``wolfepack-harbor-*``
temp dir (``/tmp/wolfepack-harbor-<id>`` on the Linux Harbor hosts),
``WOLFEDEN_THREAD_ID`` cleared, and the sandbox removed in a ``finally`` block
so live WolfeDen state is never mutated.

Operator helpers::

    python benchmarks/frontier_harness/howl_harbor_agent.py --preflight
    python benchmarks/frontier_harness/howl_harbor_agent.py --print-cmd --limit 5
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from typing import Any

__version__ = "0.1.0"

DEFAULT_DATASET = "frontier-harness-eval/frontier-harness-eval@v1.1.0"
AGENT_IMPORT_PATH = "benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent"

DEFAULT_MODEL = "local-basalt"
DEFAULT_EFFORT = "max"
DEFAULT_PERMISSION_MODE = "acceptEdits"
# Frontier tasks are larger than coder-eval snippets; the default is generous
# and overridable per agent instance.
DEFAULT_TIMEOUT_S = 600
SANDBOX_PREFIX = "wolfepack-harbor-"

PINNED_SUBSET_PATH = pathlib.Path(__file__).resolve().parent / "pinned-subset.yaml"

_ID_LINE_RE = re.compile(r"^\s*-\s*id:\s*([^#\s]+)\s*$")
_DEFAULT_LIMIT_RE = re.compile(r"^\s*default_limit:\s*(\d+)\s*$")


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
# Command construction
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
) -> list[str]:
    """Build the ``harbor run`` argv for one benchmark invocation.

    Pinned-subset mode (the default) passes each task explicitly via
    ``--task-id``; ``full=True`` runs the whole dataset, optionally capped with
    ``--n-tasks``.
    """
    cmd = [
        harbor_bin,
        "run",
        "-d",
        dataset,
        "--agent-import-path",
        agent_path,
        "--model",
        model,
    ]
    if not full and task_ids:
        selected = list(task_ids[:limit]) if limit is not None else list(task_ids)
        for task_id in selected:
            cmd.extend(["--task-id", task_id])
    elif full and limit is not None:
        cmd.extend(["--n-tasks", str(limit)])
    if output_dir is not None:
        cmd.extend(["--jobs-dir", str(output_dir)])
    return cmd


def load_pinned_subset(
    subset_path: pathlib.Path | str | None = None,
) -> tuple[list[str], int | None]:
    """Read the pinned-subset YAML without requiring PyYAML.

    Line-scans the ``tasks:`` block for ``id:`` scalars and the top-level
    ``default_limit``; returns ``([], None)`` when the file is missing or
    unreadable so callers degrade to a dataset-level run.
    """
    path = pathlib.Path(subset_path) if subset_path else PINNED_SUBSET_PATH
    if not path.is_file():
        return [], None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return [], None
    task_ids: list[str] = []
    default_limit: int | None = None
    for line in text.splitlines():
        id_match = _ID_LINE_RE.match(line)
        if id_match:
            task_ids.append(id_match.group(1))
            continue
        limit_match = _DEFAULT_LIMIT_RE.match(line)
        if limit_match and default_limit is None:
            default_limit = int(limit_match.group(1))
    return task_ids, default_limit


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------

class HowlHarborAgent:
    """Harbor-compatible agent that delegates each task to ``howl run``.

    Duck-typed against Harbor's agent protocol, so this module imports (and the
    class instantiates) without the ``harbor`` package installed. ``run``
    returns a plain dict with the process outcome and extracted run telemetry.
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        howl_cmd: str | Sequence[str] = "howl",
    ) -> None:
        self.model = model
        self.effort = effort
        self.permission_mode = permission_mode
        self.timeout_s = timeout_s
        self.howl_cmd = howl_cmd
        self._environment: Any = None

    def name(self) -> str:
        return "howl"

    def version(self) -> str:
        return __version__

    def setup(self, environment: Any = None) -> None:
        """Record the Harbor environment; nothing else needs preparing."""
        self._environment = environment

    def run(
        self,
        instruction: str,
        environment: Any = None,
        context: Any = None,
    ) -> dict[str, Any]:
        """Run one FrontierHarness task through ``howl run`` in a sandbox.

        ``environment``/``context`` are Harbor's objects; their working
        directory is probed best-effort (see :func:`_resolve_workspace`) and
        the current directory is the fallback.
        """
        env_source = environment if environment is not None else self._environment
        workspace = _resolve_workspace(env_source, context)
        sandbox = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))

        outcome: dict[str, Any] = {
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
        try:
            env = _isolated_env(sandbox)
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
) -> dict[str, str]:
    """Sandboxed environment for one Harbor task.

    Mirrors ``benchmarks/coder_eval/howl_adapter.build_isolated_env`` (kept
    self-contained so this module loads however Harbor resolves the import
    path): all state dirs inside the sandbox, ``WOLFEDEN_THREAD_ID`` cleared,
    and ``WOLFE_PACK_REPO`` pinned with the marker stubs howl's repo-root
    discovery expects so run logs never land in a live checkout.
    """
    root = pathlib.Path(sandbox_root)
    env: dict[str, str] = dict(base_env) if base_env is not None else dict(os.environ)

    env["CLAUDE_HOME"] = str(root / ".claude")
    env["WOLFE_DIR"] = str(root / ".wolfepack")
    env["RUNS_DIR"] = str(root / "runs")
    env["WOLFEPACK_RUNS_DIR"] = str(root / "runs")
    env["WOLFEPACK_PROJECTS_DIR"] = str(root / ".wolfepack" / "projects")
    env["WOLFEPACK_MEMORY_DIR"] = str(root / ".wolfepack" / "memory")
    env["WOLFEPACK_BENCHMARK_MODE"] = "1"
    env.pop("WOLFEDEN_THREAD_ID", None)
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


def _extract_meta_telemetry(sandbox: pathlib.Path) -> dict[str, Any]:
    """Read the newest run log howl left in the sandbox (meta.json only).

    Harbor tasks run as a single howl invocation, so ``meta.json`` already
    carries the final accumulated usage; the result-event summation across
    resume invocations lives in the coder_eval adapter, which this module
    deliberately does not import (it must load however Harbor resolves the
    import path). Local models always report ``cost_usd`` of 0.0.
    """
    telemetry: dict[str, Any] = {
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "resolved_model": None,
    }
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
        return telemetry
    meta_paths = sorted(
        runs_dir.glob("*.meta.json"), key=lambda p: (p.stat().st_mtime, p.name)
    )
    if not meta_paths:
        return telemetry
    try:
        meta = json.loads(meta_paths[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return telemetry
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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    """Operator CLI: ``--preflight`` checks the toolchain, ``--print-cmd``
    shows the harbor invocation (pinned subset by default, capped at the
    subset's ``default_limit``). With no flags it runs the preflight and then
    prints the command.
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
        "--dataset", default=DEFAULT_DATASET,
        help=f"Harbor dataset (default: {DEFAULT_DATASET})",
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

    task_ids, default_limit = load_pinned_subset()
    limit = args.limit if args.limit is not None else default_limit

    if args.preflight:
        report = check_preflight(harbor_bin=args.harbor_bin)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    cmd = build_harbor_command(
        model=args.model,
        dataset=args.dataset,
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