"""WolfePack benchmark adapter: run a coder-eval task through ``howl run``.

This is the ``coder_eval`` suite adapter declared in ``benchmarks/config.yaml``
and ``benchmarks/coder_eval/config.yaml``. It is consumable two ways:

* Python import -- ``scripts/benchmark.py`` (or any harness) calls
  :func:`run_howl_task` or :class:`CoderEvalHowlAdapter`.
* CLI subprocess -- UiPath ``coder-eval`` shells out to
  ``python benchmarks/coder_eval/howl_adapter.py --task-file <brief.md> --json``.

Isolation (Standing Rule #7)
----------------------------
Every ``howl run`` executes inside a throwaway sandbox so benchmark traffic can
never mutate live WolfeDen state (``~/.claude/wolfeden-projects.json``,
``~/.wolfepack/projects/``, ``~/.claude/wolfeden.json``):

* ``CLAUDE_HOME``, ``WOLFE_DIR``, ``RUNS_DIR`` and the ``WOLFEPACK_*`` state
  directories are redirected into the sandbox (:func:`build_isolated_env`).
* ``WOLFEDEN_THREAD_ID`` is cleared so benchmark runs never post sidebar
  previews or wake parent sessions.
* ``WOLFE_PACK_REPO`` is pinned at the sandbox and the sandbox carries the two
  marker files howl's repo-root discovery looks for (``CLAUDE.md`` plus
  ``packages/wolfeden/server.py``). Without that, howl falls through to its
  home-directory candidates (including ``~/code/wolfepack``) and would write
  run logs into the live checkout's ``packages/packrun/runs``.

Stdlib only; Python 3.11+.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from typing import Any

__version__ = "0.1.0"

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
DEFAULT_MODEL = "local-basalt"
DEFAULT_EFFORT = "max"
DEFAULT_PERMISSION_MODE = "acceptEdits"
DEFAULT_TIMEOUT_S = 300
SANDBOX_PREFIX = "wolfepack-bench-howl-"

_META_SUFFIX = ".meta.json"
_EVENTS_SUFFIX = ".events.jsonl"

# howl run ids sort chronologically (YYYYMMDD-HHMMSS-<hex>).
# Models served locally cost nothing per token, so the benchmark gate compares
# tokens rather than dollars for them.
_LOCAL_MODEL_NAMES = frozenset({"local-basalt", "local-vllm"})
_LOCAL_MODEL_PREFIXES = ("basalt/", "vllm/")


# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------

def build_isolated_env(
    sandbox_root: pathlib.Path | str,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return an environment for ``howl run`` with all state inside ``sandbox_root``.

    Creates ``.claude``, ``.wolfepack/projects`` and ``runs`` under the sandbox,
    and gives it the marker stubs howl uses to recognise a WolfePack checkout
    so run logs always land inside the sandbox (see the module docstring).
    ``WOLFEDEN_THREAD_ID`` is removed so nothing reaches the live UI.
    """
    root = pathlib.Path(sandbox_root)
    claude_home = root / ".claude"
    wolfepack_dir = root / ".wolfepack"
    runs_dir = root / "runs"

    env: dict[str, str] = dict(base_env) if base_env is not None else dict(os.environ)

    env["CLAUDE_HOME"] = str(claude_home)
    env["WOLFE_DIR"] = str(wolfepack_dir)
    env["RUNS_DIR"] = str(runs_dir)
    env["WOLFEPACK_RUNS_DIR"] = str(runs_dir)
    env["WOLFEPACK_PROJECTS_DIR"] = str(wolfepack_dir / "projects")
    env["WOLFEPACK_MEMORY_DIR"] = str(wolfepack_dir / "memory")
    env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(wolfepack_dir / "gate0-tool-audit.jsonl")
    env["WOLFEPACK_READ_BLOAT_LOG"] = str(wolfepack_dir / "read-bloat-telemetry.jsonl")
    env["WOLFEPACK_REMOTE_NODES_PATH"] = str(wolfepack_dir / "remote-nodes.json")
    env["WOLFEPACK_BENCHMARK_MODE"] = "1"
    # Never update live WolfeDen sidebar previews, wake parents, or hit live APIs.
    for _key in ("WOLFEDEN_THREAD_ID", "WOLFEDEN_THREAD_TOKEN", "WOLFEDEN_PROJECT_ID", "WOLFEDEN_URL"):
        env.pop(_key, None)
    # Pin howl's repo-root discovery at the sandbox (see module docstring).
    env["WOLFE_PACK_REPO"] = str(root)

    for directory in (claude_home, wolfepack_dir / "projects", runs_dir):
        directory.mkdir(parents=True, exist_ok=True)

    _write_repo_markers(root)
    return env


def _write_repo_markers(root: pathlib.Path) -> None:
    """Create the stub files howl's ``isWolfePackRoot`` check looks for.

    Also mirrors the Gate 0 PreToolUse hook and its stdlib policy helpers into
    the throwaway sandbox so ``howl run`` (which resolves
    ``<WOLFE_PACK_REPO>/hooks/pretooluse-gate0.py``) evaluates real Gate 0
    rules without reading or writing live host state.
    """
    claude_md = root / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text(
            "# Benchmark sandbox stub\n\n"
            "Created by benchmarks/coder_eval/howl_adapter.py so `howl run`\n"
            "resolves its run-log directory inside the throwaway sandbox.\n",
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
    hooks_dir = root / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for rel in (
        pathlib.Path("hooks") / "pretooluse-gate0.py",
        pathlib.Path("hooks") / "read_bloat_guard.py",
        pathlib.Path("hooks") / "skill_nudge.py",
        pathlib.Path("packages") / "wolfeden" / "permissions.py",
        pathlib.Path("packages") / "wolfeden" / "zone_fence.py",
    ):
        src = REPO_ROOT / rel
        dst = root / rel
        if src.is_file() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------

def build_howl_command(
    model: str,
    cwd: pathlib.Path | str,
    task_file: pathlib.Path | str,
    *,
    runs_dir: pathlib.Path | str | None = None,
    effort: str = DEFAULT_EFFORT,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    max_turns: int | None = None,
    howl_cmd: str | Sequence[str] = "howl",
) -> list[str]:
    """Build the ``howl run`` argv for one task.

    ``runs_dir`` is accepted for call-site symmetry only: howl has no CLI flag
    for the run-log directory (isolation happens through the environment built
    by :func:`build_isolated_env`), so it does not change the argv.
    """
    cmd_prefix = [howl_cmd] if isinstance(howl_cmd, str) else list(howl_cmd)
    cmd = [
        *cmd_prefix,
        "run",
        "--model",
        model,
        "--cwd",
        str(cwd),
        "--effort",
        effort,
        "--permission-mode",
        permission_mode,
        "--task-file",
        str(task_file),
    ]
    if max_turns is not None:
        cmd.extend(["--max-turns", str(max_turns)])
    return cmd


# ---------------------------------------------------------------------------
# Telemetry extraction
# ---------------------------------------------------------------------------

def extract_run_telemetry(runs_dir: pathlib.Path | str) -> dict[str, Any]:
    """Summarise the newest run log under ``runs_dir``.

    Prefers the ``result`` events in ``<run>.events.jsonl`` (summed across
    invocations, e.g. ``--resume`` chains) and falls back to ``<run>.meta.json``.
    Local models (``local-basalt``, ``local-vllm``, ``basalt/...``, ``vllm/...``)
    always report ``cost_usd`` of 0.0. Missing or malformed logs yield zeroed
    counters rather than exceptions.
    """
    runs_dir = pathlib.Path(runs_dir)
    telemetry: dict[str, Any] = {
        "run_id": None,
        "turns": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "resolved_model": None,
        "status": None,
        "meta_path": None,
        "events_path": None,
    }
    if not runs_dir.is_dir():
        return telemetry

    meta_candidates = list(runs_dir.glob(f"*{_META_SUFFIX}"))
    if not meta_candidates:
        return telemetry
    meta_path = max(meta_candidates, key=lambda p: (p.stat().st_mtime, p.name))
    events_path = meta_path.with_name(
        meta_path.name[: -len(_META_SUFFIX)] + _EVENTS_SUFFIX
    )
    telemetry["meta_path"] = str(meta_path)
    telemetry["events_path"] = str(events_path) if events_path.is_file() else None

    meta = _read_json_object(meta_path)
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    nested_usage = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}

    telemetry["run_id"] = meta.get("run_id") or meta_path.name[: -len(_META_SUFFIX)]
    telemetry["resolved_model"] = meta.get("resolved_model") or meta.get("model")
    telemetry["status"] = meta.get("status")
    telemetry["turns"] = _as_int(usage.get("num_turns"))
    telemetry["input_tokens"] = _as_int(nested_usage.get("input_tokens"))
    telemetry["cache_read_tokens"] = _as_int(nested_usage.get("cache_read_input_tokens"))
    telemetry["output_tokens"] = _as_int(nested_usage.get("output_tokens"))
    meta_cost = _as_float(usage.get("total_cost_usd"))
    if meta_cost is not None:
        telemetry["cost_usd"] = meta_cost

    # Result events are authoritative: they carry the final usage per
    # invocation, so sum them instead of trusting the live meta counters.
    event_totals = _sum_result_events(events_path)
    if event_totals:
        telemetry.update(event_totals)

    if _is_local_model(telemetry["resolved_model"]):
        telemetry["cost_usd"] = 0.0
    return telemetry


def _sum_result_events(events_path: pathlib.Path | None) -> dict[str, Any] | None:
    """Sum token/cost/turn totals over the ``result`` events of one run log.

    Returns ``None`` when the file is missing, unreadable or holds no result
    events, so the caller falls back to meta.json. Keys absent from every
    result event are left out so meta.json values survive.
    """
    if events_path is None or not events_path.is_file():
        return None
    totals: dict[str, Any] = {}
    saw_result = False
    saw_turns = False
    saw_usage = False
    saw_cost = False
    saw_error = False
    saw_max_turns = False
    try:
        with open(events_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "result":
                    continue
                saw_result = True
                usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
                if usage:
                    saw_usage = True
                    totals["input_tokens"] = totals.get("input_tokens", 0) + _as_int(
                        usage.get("input_tokens")
                    )
                    totals["cache_read_tokens"] = totals.get("cache_read_tokens", 0) + _as_int(
                        usage.get("cache_read_input_tokens")
                    )
                    totals["output_tokens"] = totals.get("output_tokens", 0) + _as_int(
                        usage.get("output_tokens")
                    )
                if event.get("num_turns") is not None:
                    saw_turns = True
                    totals["turns"] = totals.get("turns", 0) + _as_int(event.get("num_turns"))
                cost = _as_float(event.get("total_cost_usd"))
                if cost is not None:
                    saw_cost = True
                    totals["cost_usd"] = totals.get("cost_usd", 0.0) + cost
                # howl flags a max-turns run with both the subtype and
                # is_error; report the specific cause when present.
                if event.get("subtype") == "error_max_turns":
                    saw_max_turns = True
                elif event.get("is_error"):
                    saw_error = True
    except OSError:
        return None
    if not saw_result:
        return None
    if not saw_turns:
        totals.pop("turns", None)
    if not saw_usage:
        for key in ("input_tokens", "cache_read_tokens", "output_tokens"):
            totals.pop(key, None)
    if not saw_cost:
        totals.pop("cost_usd", None)
    if saw_max_turns:
        totals["status"] = "error_max_turns"
    elif saw_error:
        totals["status"] = "error"
    return totals


def _effective_runs_dir(sandbox_root: pathlib.Path) -> pathlib.Path:
    """The runs directory howl actually wrote to, given the sandbox layout.

    ``build_isolated_env`` pins ``WOLFE_PACK_REPO`` at the sandbox, so howl
    normally logs to ``<sandbox>/packages/packrun/runs``; the other candidates
    cover howl builds that only honour ``CLAUDE_HOME`` (``packrun-runs``) or a
    future ``RUNS_DIR`` env var.
    """
    candidates = (
        sandbox_root / "runs",
        sandbox_root / ".claude" / "packrun-runs",
        sandbox_root / "packages" / "packrun" / "runs",
    )
    for candidate in candidates:
        if candidate.is_dir() and next(candidate.glob(f"*{_META_SUFFIX}"), None):
            return candidate
    return candidates[0]


# ---------------------------------------------------------------------------
# Task execution
# ---------------------------------------------------------------------------

def run_howl_task(
    prompt: str,
    workspace: pathlib.Path | str,
    *,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    max_turns: int | None = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    howl_cmd: str | Sequence[str] = "howl",
    sandbox_root: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Run one benchmark task through ``howl run`` inside a throwaway sandbox.

    The prompt is written to ``<sandbox>/prompt.md`` and handed to howl via
    ``--task-file``. Telemetry is extracted from the sandbox *before* it is
    removed. Returns ``{exit_code, stdout, stderr, duration_s, turns,
    input_tokens, output_tokens, cost_usd, resolved_model, error}``; ``error``
    is ``None`` on a clean run or a short reason when howl is missing, times
    out, or the run log reports an error status.
    """
    workspace = pathlib.Path(workspace)
    owns_sandbox = sandbox_root is None
    root = (
        pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        if owns_sandbox
        else pathlib.Path(sandbox_root)
    )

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
        env = build_isolated_env(root)
        prompt_file = root / "prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8", newline="\n")
        cmd = build_howl_command(
            model,
            workspace,
            prompt_file,
            runs_dir=root / "runs",
            effort=effort,
            permission_mode=permission_mode,
            max_turns=max_turns,
            howl_cmd=howl_cmd,
        )

        start = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError:
            outcome["exit_code"] = 127
            outcome["error"] = (
                f"howl executable not found ({cmd[0]}); "
                "install WolfePack or pass howl_cmd=<path>."
            )
        except subprocess.TimeoutExpired as exc:
            outcome["exit_code"] = 124
            outcome["error"] = f"howl run timed out after {timeout_s}s."
            outcome["stdout"] = _as_text(exc.stdout)
            outcome["stderr"] = _as_text(exc.stderr)
        else:
            outcome["exit_code"] = proc.returncode
            outcome["stdout"] = proc.stdout or ""
            outcome["stderr"] = proc.stderr or ""
        finally:
            outcome["duration_s"] = round(time.monotonic() - start, 3)

        # Telemetry must be read before the sandbox is removed.
        telemetry = extract_run_telemetry(_effective_runs_dir(root))
        for key in ("turns", "input_tokens", "output_tokens", "cost_usd"):
            outcome[key] = telemetry[key]
        if telemetry["resolved_model"]:
            outcome["resolved_model"] = telemetry["resolved_model"]
        if telemetry["status"] in ("error", "error_max_turns") and not outcome["error"]:
            outcome["error"] = f"howl run status: {telemetry['status']}"
    finally:
        if owns_sandbox:
            shutil.rmtree(str(root), ignore_errors=True)

    return outcome


# ---------------------------------------------------------------------------
# Suite-facing wrapper
# ---------------------------------------------------------------------------

class CoderEvalHowlAdapter:
    """Suite-configured wrapper around :func:`run_howl_task`.

    Holds the defaults from ``benchmarks/coder_eval/config.yaml`` so a harness
    can instantiate one adapter and call ``run(prompt, cwd)`` per task; any
    keyword of :func:`run_howl_task` overrides them per call.
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        max_turns: int | None = None,
        howl_cmd: str | Sequence[str] = "howl",
    ) -> None:
        self.model = model
        self.effort = effort
        self.permission_mode = permission_mode
        self.timeout_s = timeout_s
        self.max_turns = max_turns
        self.howl_cmd = howl_cmd

    def run(self, prompt: str, cwd: str | pathlib.Path, **kwargs: Any) -> dict[str, Any]:
        options: dict[str, Any] = {
            "model": self.model,
            "effort": self.effort,
            "permission_mode": self.permission_mode,
            "timeout_s": self.timeout_s,
            "max_turns": self.max_turns,
            "howl_cmd": self.howl_cmd,
        }
        options.update(kwargs)
        return run_howl_task(prompt, pathlib.Path(cwd), **options)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _read_json_object(path: pathlib.Path) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return 0
    return 0


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _is_local_model(model: str | None) -> bool:
    if not model:
        return False
    normalized = model.strip().lower()
    return normalized in _LOCAL_MODEL_NAMES or normalized.startswith(_LOCAL_MODEL_PREFIXES)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for UiPath ``coder-eval`` and manual runs.

    ``--task-file`` supplies the prompt (otherwise the prompt is read from
    stdin). ``--json`` prints the machine-readable result dict; the exit code
    mirrors the run's exit code (127 howl missing, 124 timeout).
    """
    parser = argparse.ArgumentParser(
        prog="howl_adapter",
        description="Run a coder-eval task through howl in an isolated sandbox.",
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL,
        help=f"Pup model alias or route (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--cwd", default=None,
        help="Workspace directory for the task (default: the current directory)",
    )
    parser.add_argument(
        "--task-file", default=None,
        help="Markdown/text brief for the task; read from stdin when omitted",
    )
    parser.add_argument(
        "--effort", default=DEFAULT_EFFORT,
        help=f"Reasoning effort: low/medium/high/xhigh/max (default: {DEFAULT_EFFORT})",
    )
    parser.add_argument(
        "--max-turns", type=int, default=None,
        help="Maximum tool-use turns (howl's own default when omitted)",
    )
    parser.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT_S,
        help=f"Wall-clock timeout in seconds (default: {DEFAULT_TIMEOUT_S})",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Print the result as JSON on stdout",
    )
    args = parser.parse_args(argv)

    if args.task_file:
        try:
            prompt = pathlib.Path(args.task_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot read task file {args.task_file}: {exc}", file=sys.stderr)
            return 2
    elif not sys.stdin.isatty():
        prompt = sys.stdin.read()
    else:
        parser.error("provide --task-file <path> or pipe the prompt on stdin")
        prompt = ""  # unreachable: parser.error raises SystemExit

    cwd = pathlib.Path(args.cwd) if args.cwd else pathlib.Path.cwd()
    outcome = run_howl_task(
        prompt,
        cwd,
        model=args.model,
        effort=args.effort,
        max_turns=args.max_turns,
        timeout_s=args.timeout,
    )

    if args.json:
        print(json.dumps(outcome, indent=2))
    else:
        print(f"exit_code: {outcome['exit_code']}")
        print(f"duration_s: {outcome['duration_s']}")
        print(
            f"turns: {outcome['turns']}  "
            f"input_tokens: {outcome['input_tokens']}  "
            f"output_tokens: {outcome['output_tokens']}"
        )
        print(f"cost_usd: {outcome['cost_usd']}  resolved_model: {outcome['resolved_model']}")
        if outcome["error"]:
            print(f"error: {outcome['error']}")
        if outcome["stdout"]:
            print("--- stdout ---")
            sys.stdout.write(outcome["stdout"])
            if not outcome["stdout"].endswith("\n"):
                sys.stdout.write("\n")
        if outcome["stderr"]:
            sys.stderr.write("--- stderr ---\n")
            sys.stderr.write(outcome["stderr"])
            if not outcome["stderr"].endswith("\n"):
                sys.stderr.write("\n")

    exit_code = outcome["exit_code"]
    if not isinstance(exit_code, int) or exit_code < 0:
        return 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())