"""Hermetic tests for Whole-Harness Eval Suite — Layer 1.

Covers:
1. Harbor 0.30.0 compatibility in ``benchmarks/frontier_harness/howl_harbor_agent.py``:
   - preflight failure modes and healthy pass
   - ``build_harbor_command`` (``--agent``, ``--include-task-name``, ``--n-tasks``,
     ``--jobs-dir``, ``--agent-env``, ``extra_args``, CLI ``--print-cmd`` / ``--subset``)
   - ``HowlHarborAgent`` constructor kwargs (Harbor 0.30.0 ``logs_dir`` / ``model_name`` /
     ``extra_env`` + WolfePack kwargs)
2. Linux ``howl`` container bootstrap (``build_linux_howl_binary``,
   ``collect_wolfepack_bundle``, ``stage_howl_in_environment`` sync & async,
   container execution + telemetry extraction + fallback when Go is absent).
3. Verified ``pinned-subset.yaml`` datasets:
   - real FrontierHarness Eval task IDs (zero placeholder ``fhe-*`` IDs)
   - curated ``tb21`` subset (``NovitaAI/tb21-code-debug``) + isolation between subsets
4. Docker -> Basalt reachability in ``scripts/start-basalt.ps1``:
   - ``--allowed-host host.docker.internal`` default + custom ``-AllowedHosts`` +
     preservation of existing flags.
5. Multi-model A/B lift runner (``benchmarks/ab_runner.py``) — added after verifying
   the runner module.
6. Standing Rule #7 live-state cleanliness:
   - zero mutations to ``~/.claude/wolfeden-projects.json``, ``~/.wolfepack/projects``,
     and ``~/.claude/wolfeden.json``; every ``WOLFEDEN_*`` env var stripped; throwaway
     sandboxes removed unconditionally.

All tests are strictly hermetic (no Docker, no live models, no network, no live home
mutations).
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import math
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

# Standalone-run bootstrap: activate the shared sandbox before importing repo code.
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import (  # noqa: E402
    REAL_HOME,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

HARBOR_AGENT_PATH = (
    REPO_ROOT / "benchmarks" / "frontier_harness" / "howl_harbor_agent.py"
)
PINNED_SUBSET_PATH = (
    REPO_ROOT / "benchmarks" / "frontier_harness" / "pinned-subset.yaml"
)
AB_RUNNER_PATH = REPO_ROOT / "benchmarks" / "ab_runner.py"
START_BASALT_PATH = REPO_ROOT / "scripts" / "start-basalt.ps1"
BENCHMARK_SCRIPT_PATH = REPO_ROOT / "scripts" / "benchmark.py"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


HARBOR = _load_module("layer1_harbor_agent_under_test", HARBOR_AGENT_PATH)
AB = _load_module("layer1_ab_runner_under_test", AB_RUNNER_PATH)
BENCH = _load_module("layer1_benchmark_under_test", BENCHMARK_SCRIPT_PATH)

EXPECTED_FHE_DATASET = "frontier-harness-eval/frontier-harness-eval"
EXPECTED_FHE_IDS = [
    "terminal-bench/batched-eval-parity",
    "terminal-bench/ontology-kg-querying",
    "terminal-bench/wal-recovery-ordering",
    "terminal-bench/sqlite-db-truncate",
    "terminal-bench/fix-code-vulnerability",
    "terminal-bench/mvcc-lsm-compaction",
    "terminal-bench/bun-sourcemap-leak",
    "terminal-bench/session-window-debug",
]
EXPECTED_TB21_DATASET = "NovitaAI/tb21-code-debug"
EXPECTED_TB21_IDS = [
    "terminal-bench/fix-git",
    "terminal-bench/kv-store-grpc",
    "terminal-bench/build-cython-ext",
    "terminal-bench/cancel-async-tasks",
    "terminal-bench/cobol-modernization",
]


class _FakeExecResult:
    def __init__(self, exit_code: int = 0, stdout: str = "", stderr: str = ""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeSyncEnv:
    """Recorded sync container environment duck-typing Harbor's environment API."""

    def __init__(
        self,
        *,
        has_preinstalled_howl: bool = False,
        telemetry_meta: dict | None = None,
        run_exit_code: int = 0,
        support_upload_dir: bool = True,
    ):
        self.has_preinstalled_howl = has_preinstalled_howl
        self.telemetry_meta = telemetry_meta
        self.run_exit_code = run_exit_code
        self.exec_calls: list[str] = []
        self.upload_file_calls: list[tuple[str, str]] = []
        self.upload_dir_calls: list[tuple[str, str]] = []
        if not support_upload_dir:
            self._disable_upload_dir = True

    def exec(self, command: str) -> _FakeExecResult:
        self.exec_calls.append(command)
        if command.strip() == "command -v howl":
            if self.has_preinstalled_howl:
                return _FakeExecResult(0, "/usr/local/bin/howl\n", "")
            return _FakeExecResult(1, "", "")
        if "*.meta.json" in command:
            if self.telemetry_meta is not None:
                return _FakeExecResult(0, json.dumps(self.telemetry_meta), "")
            return _FakeExecResult(0, "", "")
        if " run --model " in command:
            return _FakeExecResult(self.run_exit_code, "howl run complete\n", "")
        return _FakeExecResult(0, "", "")

    def upload_file(self, src: str, dst: str) -> None:
        self.upload_file_calls.append((src, dst))

    def upload_dir(self, src: str, dst: str) -> None:
        self.upload_dir_calls.append((src, dst))


class _FakeSyncEnvNoUploadDir(_FakeSyncEnv):
    upload_dir = None  # type: ignore[assignment]

    def __getattribute__(self, name: str):
        if name == "upload_dir":
            raise AttributeError("upload_dir not supported")
        return super().__getattribute__(name)


class _FakeAsyncEnv:
    """Recorded async container environment mirroring Harbor 0.30.0 BaseEnvironment."""

    def __init__(
        self,
        *,
        has_preinstalled_howl: bool = False,
        telemetry_meta: dict | None = None,
        run_exit_code: int = 0,
    ):
        self.has_preinstalled_howl = has_preinstalled_howl
        self.telemetry_meta = telemetry_meta
        self.run_exit_code = run_exit_code
        self.exec_calls: list[str] = []
        self.upload_file_calls: list[tuple[str, str]] = []
        self.upload_dir_calls: list[tuple[str, str]] = []

    async def exec(self, command: str) -> _FakeExecResult:
        self.exec_calls.append(command)
        if command.strip() == "command -v howl":
            if self.has_preinstalled_howl:
                return _FakeExecResult(0, "/usr/local/bin/howl\n", "")
            return _FakeExecResult(1, "", "")
        if "*.meta.json" in command:
            if self.telemetry_meta is not None:
                return _FakeExecResult(0, json.dumps(self.telemetry_meta), "")
            return _FakeExecResult(0, "", "")
        if " run --model " in command:
            return _FakeExecResult(self.run_exit_code, "async howl complete\n", "")
        return _FakeExecResult(0, "", "")

    async def upload_file(self, src: str, dst: str) -> None:
        self.upload_file_calls.append((src, dst))

    async def upload_dir(self, src: str, dst: str) -> None:
        self.upload_dir_calls.append((src, dst))


class _FakeContext:
    """Simple Harbor AgentContext stand-in recording populated telemetry attributes."""

    def __init__(self) -> None:
        self.n_input_tokens = 0
        self.n_output_tokens = 0
        self.n_cache_tokens = 0
        self.cost_usd = 0.0
        self.metadata: dict = {}


# ---------------------------------------------------------------------------
# 1. Harbor 0.30.0 Preflight & CLI Command Generation
# ---------------------------------------------------------------------------


class TestHarbor030PreflightAndArgv(unittest.TestCase):
    def test_preflight_missing_harbor_is_actionable(self):
        with mock.patch("shutil.which", return_value=None):
            report = HARBOR.check_preflight()
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], "harbor")
        self.assertIn("uv tool install harbor", report["message"])

    def test_preflight_ok_when_harbor_and_docker_ready(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tool"), mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["docker", "info"], 0, "ok", ""),
        ):
            report = HARBOR.check_preflight()
        self.assertTrue(report["ok"])
        self.assertEqual(report["message"], "Preflight passed")

    def test_build_harbor_command_uses_harbor_030_flags(self):
        cmd = HARBOR.build_harbor_command(
            model="local-basalt",
            dataset=EXPECTED_FHE_DATASET,
            task_ids=EXPECTED_FHE_IDS,
            limit=3,
            full=False,
            output_dir="/tmp/harbor-jobs",
            extra_agent_env={"Z_KEY": "2", "A_KEY": "1"},
            extra_args=["--n-concurrent", "2"],
        )
        self.assertNotIn("--agent-import-path", cmd)
        self.assertNotIn("--task-id", cmd)
        self.assertEqual(cmd[:8], [
            "harbor",
            "run",
            "-d",
            EXPECTED_FHE_DATASET,
            "--agent",
            HARBOR.AGENT_IMPORT_PATH,
            "--model",
            "local-basalt",
        ])
        self.assertEqual(cmd.count("--include-task-name"), 3)
        for task_id in EXPECTED_FHE_IDS[:3]:
            idx = cmd.index(task_id)
            self.assertEqual(cmd[idx - 1], "--include-task-name")
        self.assertIn("--jobs-dir", cmd)
        self.assertEqual(cmd[cmd.index("--jobs-dir") + 1], "/tmp/harbor-jobs")
        # extra_agent_env keys are emitted deterministically in sorted order.
        env_indices = [i for i, tok in enumerate(cmd) if tok == "--agent-env"]
        self.assertEqual(
            [cmd[i + 1] for i in env_indices],
            ["A_KEY=1", "Z_KEY=2"],
        )
        self.assertEqual(cmd[-2:], ["--n-concurrent", "2"])

    def test_cli_print_cmd_default_and_tb21_subset(self):
        out_fhe = io.StringIO()
        with contextlib.redirect_stdout(out_fhe):
            rc = HARBOR.main(["--print-cmd", "--limit", "5"])
        self.assertEqual(rc, 0)
        fhe_line = out_fhe.getvalue().strip()
        self.assertIn(f"-d {EXPECTED_FHE_DATASET}", fhe_line)
        self.assertIn(f"--agent {HARBOR.AGENT_IMPORT_PATH}", fhe_line)
        self.assertNotIn("--agent-import-path", fhe_line)
        self.assertNotIn("--task-id", fhe_line)
        self.assertEqual(fhe_line.count("--include-task-name"), 5)
        self.assertIn("terminal-bench/batched-eval-parity", fhe_line)

        out_tb21 = io.StringIO()
        with contextlib.redirect_stdout(out_tb21):
            rc = HARBOR.main(["--print-cmd", "--subset", "tb21"])
        self.assertEqual(rc, 0)
        tb21_line = out_tb21.getvalue().strip()
        self.assertIn(f"-d {EXPECTED_TB21_DATASET}", tb21_line)
        self.assertEqual(tb21_line.count("--include-task-name"), 5)
        for task_id in EXPECTED_TB21_IDS:
            self.assertIn(task_id, tb21_line)

    def test_agent_constructor_accepts_harbor_030_kwargs(self):
        with tempfile.TemporaryDirectory(prefix="layer1-logs-") as tmp:
            agent = HARBOR.HowlHarborAgent(
                logs_dir=tmp,
                model_name="antigravity-pro",
                extra_env={"CUSTOM_FLAG": "yes"},
                unused_harbor_kwarg="ignored",
            )
            self.assertEqual(agent.name(), "howl")
            self.assertEqual(agent.version(), HARBOR.__version__)
            self.assertEqual(agent.model, "antigravity-pro")
            self.assertEqual(agent.extra_env, {"CUSTOM_FLAG": "yes"})
            self.assertEqual(agent.extra_kwargs.get("unused_harbor_kwarg"), "ignored")


# ---------------------------------------------------------------------------
# 2. Pinned Subset YAML (Verified FHE + TB2.1 Subsets)
# ---------------------------------------------------------------------------


class TestVerifiedPinnedSubset(unittest.TestCase):
    def test_default_subset_has_verified_fhe_ids_and_no_placeholders(self):
        meta = HARBOR.load_subset_metadata(PINNED_SUBSET_PATH)
        self.assertEqual(meta["subset"], "frontier-harness")
        self.assertEqual(meta["dataset"], EXPECTED_FHE_DATASET)
        self.assertEqual(meta["default_limit"], 5)
        self.assertEqual(meta["task_ids"], EXPECTED_FHE_IDS)
        for tid in meta["task_ids"]:
            self.assertFalse(tid.startswith("fhe-"), f"placeholder ID leaked: {tid}")
        # Named subsets must never leak into the default list.
        for tb21_id in EXPECTED_TB21_IDS:
            self.assertNotIn(tb21_id, meta["task_ids"])

    def test_tb21_subset_resolves_verified_dataset_and_five_tasks(self):
        meta = HARBOR.load_subset_metadata(PINNED_SUBSET_PATH, subset="tb21")
        self.assertEqual(meta["subset"], "tb21")
        self.assertEqual(meta["dataset"], EXPECTED_TB21_DATASET)
        self.assertEqual(meta["default_limit"], 5)
        self.assertEqual(meta["task_ids"], EXPECTED_TB21_IDS)
        ids, limit = HARBOR.load_pinned_subset(PINNED_SUBSET_PATH, subset="tb21")
        self.assertEqual(ids, EXPECTED_TB21_IDS)
        self.assertEqual(limit, 5)

    def test_unknown_subset_degrades_to_default_section(self):
        meta = HARBOR.load_subset_metadata(PINNED_SUBSET_PATH, subset="does-not-exist")
        self.assertEqual(meta["dataset"], EXPECTED_FHE_DATASET)
        self.assertEqual(meta["task_ids"], EXPECTED_FHE_IDS)


# ---------------------------------------------------------------------------
# 3. Linux howl Container Bootstrap & Sync/Async Execution
# ---------------------------------------------------------------------------


class TestLinuxHowlContainerBootstrap(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="layer1-bootstrap-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        # Build a miniature WolfePack repo layout inside temp root.
        self.repo = self.root / "repo"
        (self.repo / "packages" / "howl" / "cmd" / "howl").mkdir(parents=True)
        (self.repo / "packages" / "howl" / "go.mod").write_text(
            "module example.com/howl\ngo 1.22\n", encoding="utf-8", newline="\n"
        )
        (self.repo / "packages" / "howl" / "cmd" / "howl" / "main.go").write_text(
            "package main\nfunc main() {}\n", encoding="utf-8", newline="\n"
        )
        (self.repo / "skills" / "recall").mkdir(parents=True)
        (self.repo / "skills" / "recall" / "SKILL.md").write_text(
            "# recall\n", encoding="utf-8", newline="\n"
        )
        (self.repo / "skills" / "source-index").mkdir(parents=True)
        (self.repo / "skills" / "source-index" / "SKILL.md").write_text(
            "# source-index\n", encoding="utf-8", newline="\n"
        )
        (self.repo / "templates").mkdir(parents=True)
        (self.repo / "templates" / "antigravity-plugin-AGENTS.md").write_text(
            "# Standing Rules\n", encoding="utf-8", newline="\n"
        )
        self.cache_dir = self.root / "cache"

    def test_build_linux_howl_binary_cross_compiles_and_caches(self):
        go_calls: list[tuple[list[str], dict[str, str]]] = []

        def fake_go_build(cmd, **kwargs):
            go_calls.append((list(cmd), dict(kwargs.get("env", {}))))
            out_idx = cmd.index("-o") + 1
            pathlib.Path(cmd[out_idx]).write_bytes(b"\x7fELF-fake-linux-howl")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("shutil.which", return_value="/usr/local/bin/go"), mock.patch(
            "subprocess.run", side_effect=fake_go_build
        ):
            first = HARBOR.build_linux_howl_binary(
                repo_root=self.repo, cache_dir=self.cache_dir
            )
            second = HARBOR.build_linux_howl_binary(
                repo_root=self.repo, cache_dir=self.cache_dir
            )

        self.assertTrue(first["ok"], first)
        self.assertFalse(first["cached"])
        self.assertTrue(pathlib.Path(first["binary_path"]).is_file())
        self.assertEqual(len(go_calls), 1)
        cmd, env = go_calls[0]
        self.assertEqual(env["GOOS"], "linux")
        self.assertEqual(env["GOARCH"], "amd64")
        self.assertEqual(env["CGO_ENABLED"], "0")
        self.assertIn("./cmd/howl", cmd)

        # Second invocation hits the fingerprint cache without invoking Go again.
        self.assertTrue(second["ok"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["binary_path"], first["binary_path"])
        self.assertEqual(len(go_calls), 1)

    def test_build_linux_howl_binary_reports_missing_go_cleanly(self):
        with mock.patch("shutil.which", return_value=None):
            result = HARBOR.build_linux_howl_binary(
                repo_root=self.repo, cache_dir=self.cache_dir
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing"], "go")
        self.assertIn("not found on PATH", result["error"])

    def test_stage_howl_sync_uploads_binary_skills_rules_and_stubs(self):
        prebuilt = self.root / "howl-linux-amd64"
        prebuilt.write_bytes(b"\x7fELF-prebuilt")
        env = _FakeSyncEnv()
        result = HARBOR.stage_howl_in_environment(
            env, repo_root=self.repo, binary_path=prebuilt
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["mode"], "staged")
        self.assertTrue(result["staged"])
        self.assertEqual(result["remote_howl_path"], HARBOR.REMOTE_HOWL_PATH)
        self.assertEqual(result["skill_names"], ["recall", "source-index"])
        # Binary uploaded + chmod +x, skills dir uploaded, standing rules uploaded.
        self.assertIn((str(prebuilt), HARBOR.REMOTE_HOWL_PATH), env.upload_file_calls)
        self.assertTrue(
            any("chmod +x /usr/local/bin/howl" in c for c in env.exec_calls),
            env.exec_calls,
        )
        self.assertEqual(len(env.upload_dir_calls), 1)
        self.assertEqual(env.upload_dir_calls[0][1], "/opt/wolfepack/skills")
        self.assertTrue(
            any(
                dst == "/opt/wolfepack/rules/wolfepack-standing-rules.md"
                for _, dst in env.upload_file_calls
            ),
            env.upload_file_calls,
        )
        self.assertTrue(
            any("/opt/wolfepack/CLAUDE.md" in c for c in env.exec_calls),
            env.exec_calls,
        )

    def test_stage_howl_falls_back_to_upload_file_per_skill_without_upload_dir(self):
        prebuilt = self.root / "howl-linux-amd64"
        prebuilt.write_bytes(b"\x7fELF-prebuilt")
        env = _FakeSyncEnvNoUploadDir()
        result = HARBOR.stage_howl_in_environment(
            env, repo_root=self.repo, binary_path=prebuilt
        )
        self.assertTrue(result["ok"], result)
        dsts = [dst for _, dst in env.upload_file_calls]
        self.assertIn("/opt/wolfepack/skills/recall/SKILL.md", dsts)
        self.assertIn("/opt/wolfepack/skills/source-index/SKILL.md", dsts)

    def test_stage_howl_falls_back_to_preinstalled_when_go_missing(self):
        env_with_howl = _FakeSyncEnv(has_preinstalled_howl=True)
        with mock.patch("shutil.which", return_value=None):
            res_ok = HARBOR.stage_howl_in_environment(
                env_with_howl, repo_root=self.repo, cache_dir=self.cache_dir
            )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["mode"], "container-preinstalled")
        self.assertEqual(res_ok["remote_howl_path"], "howl")
        self.assertIn("not found on PATH", res_ok["warning"])

        env_without_howl = _FakeSyncEnv(has_preinstalled_howl=False)
        with mock.patch("shutil.which", return_value=None):
            res_fail = HARBOR.stage_howl_in_environment(
                env_without_howl, repo_root=self.repo, cache_dir=self.cache_dir
            )
        self.assertFalse(res_fail["ok"])
        self.assertEqual(res_fail["mode"], "bootstrap-failed")

    def test_async_agent_setup_and_run_populates_telemetry_and_cleans_sandbox(self):
        prebuilt = self.root / "howl-linux-amd64"
        prebuilt.write_bytes(b"\x7fELF-prebuilt")
        meta = {
            "resolved_model": "basalt/qwen4-35b-a3b",
            "usage": {
                "num_turns": 4,
                "total_cost_usd": 0.42,  # local basalt must clamp to 0.0
                "usage": {
                    "input_tokens": 2500,
                    "output_tokens": 600,
                    "cache_read_input_tokens": 800,
                },
            },
        }
        env = _FakeAsyncEnv(telemetry_meta=meta, run_exit_code=0)
        ctx = _FakeContext()
        agent = HARBOR.HowlHarborAgent(
            model="local-basalt",
            repo_root=self.repo,
            linux_howl_binary=prebuilt,
            extra_env={"WOLFEDEN_THREAD_ID": "must-be-stripped", "EXTRA_OK": "1"},
        )

        async def _drive():
            setup_res = await agent.setup(env)
            outcome = await agent.run("Fix the bug in app.py", env, ctx)
            return setup_res, outcome

        setup_res, outcome = asyncio.run(_drive())
        self.assertTrue(setup_res["ok"])
        self.assertEqual(setup_res["mode"], "staged")
        self.assertEqual(outcome["exit_code"], 0)
        self.assertEqual(outcome["turns"], 4)
        self.assertEqual(outcome["input_tokens"], 2500)
        self.assertEqual(outcome["output_tokens"], 600)
        self.assertEqual(outcome["cost_usd"], 0.0)
        self.assertEqual(outcome["resolved_model"], "basalt/qwen4-35b-a3b")
        # Context populated for Harbor 0.30.0 reporting.
        self.assertEqual(ctx.n_input_tokens, 2500)
        self.assertEqual(ctx.n_output_tokens, 600)
        self.assertEqual(ctx.n_cache_tokens, 800)
        self.assertEqual(ctx.cost_usd, 0.0)
        # Container run script sets isolated sandbox, strips WOLFEDEN_*, points Basalt at host.docker.internal.
        run_scripts = [c for c in env.exec_calls if " run --model " in c]
        self.assertEqual(len(run_scripts), 1)
        script = run_scripts[0]
        self.assertIn("WOLFEPACK_BENCHMARK_MODE=1", script)
        self.assertIn("http://host.docker.internal:8085", script)
        self.assertIn("grep '^WOLFEDEN_'", script)
        self.assertIn("/usr/local/bin/howl run --model local-basalt", script)
        # Standing Rule #7: sandbox cleaned up via rm -rf in finally.
        self.assertTrue(
            any(c.startswith("rm -rf /tmp/wolfepack-harbor-") for c in env.exec_calls),
            env.exec_calls,
        )


# ---------------------------------------------------------------------------
# 4. Docker -> Basalt Reachability (scripts/start-basalt.ps1)
# ---------------------------------------------------------------------------


class TestStartBasaltAllowedHost(unittest.TestCase):
    def test_script_defines_allowed_host_default_and_preserves_existing_flags(self):
        text = START_BASALT_PATH.read_text(encoding="utf-8")
        # No UTF-8 BOM, LF line endings.
        raw = START_BASALT_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "start-basalt.ps1 must not have BOM")
        self.assertNotIn(b"\r\n", raw, "start-basalt.ps1 must use LF line endings")
        self.assertIn('[string[]]$AllowedHosts = @("host.docker.internal")', text)
        self.assertIn('"--allowed-host"', text)
        for existing_flag in (
            '"--host"',
            '"--port"',
            '"--alias"',
            '"--kv"',
            '"--max-context"',
            '"--ple-io"',
            '"--max-running"',
        ):
            self.assertIn(existing_flag, text)

    @unittest.skipUnless(
        sys.platform == "win32" and shutil.which("powershell"),
        "PowerShell dry-run check requires Windows PowerShell",
    )
    def test_dry_run_emits_allowed_host_and_supports_override(self):
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(START_BASALT_PATH),
                "-DryRun",
                "-SkipPreflight",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--allowed-host host.docker.internal", proc.stdout)
        self.assertIn("--host 127.0.0.1", proc.stdout)
        self.assertIn("--port 8085", proc.stdout)

        proc_multi = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                (
                    f"& '{START_BASALT_PATH}' -DryRun -SkipPreflight "
                    "-AllowedHosts @('host.docker.internal', 'gateway.docker.internal')"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc_multi.returncode, 0, proc_multi.stderr)
        self.assertIn(
            "--allowed-host host.docker.internal --allowed-host gateway.docker.internal",
            proc_multi.stdout,
        )


# ---------------------------------------------------------------------------
# 5. Standing Rule #7 Isolation & Live-State Purity
# ---------------------------------------------------------------------------


class TestRule7Isolation(unittest.TestCase):
    def test_isolated_env_strips_all_wolfeden_vars_and_redirects_state(self):
        with tempfile.TemporaryDirectory(prefix="layer1-iso-") as tmp:
            sandbox = pathlib.Path(tmp) / "sb"
            base = {
                "PATH": os.environ.get("PATH", ""),
                "WOLFEDEN_THREAD_ID": "live-thread-123",
                "WOLFEDEN_SCOPE": "den",
                "WOLFEDEN_API_URL": "http://127.0.0.1:4100",
                "KEEP_ME": "ok",
            }
            env = HARBOR._isolated_env(
                sandbox,
                base_env=base,
                extra_env={"WOLFEDEN_INJECTED": "nope", "CLAUDE_HOME": "/escape"},
            )
            for key in list(env):
                self.assertFalse(
                    key.startswith("WOLFEDEN_"),
                    f"WOLFEDEN_* leaked into isolated env: {key}",
                )
            self.assertEqual(env["KEEP_ME"], "ok")
            self.assertEqual(env["WOLFEPACK_BENCHMARK_MODE"], "1")
            self.assertEqual(env["CLAUDE_HOME"], str(sandbox / ".claude"))
            for key in (
                "CLAUDE_HOME",
                "WOLFE_DIR",
                "RUNS_DIR",
                "WOLFEPACK_RUNS_DIR",
                "WOLFEPACK_PROJECTS_DIR",
                "WOLFEPACK_MEMORY_DIR",
                "WOLFE_PACK_REPO",
            ):
                self.assertFalse(is_under_live_home_state(env[key]))
                self.assertTrue(pathlib.Path(env[key]).is_relative_to(sandbox))


# ---------------------------------------------------------------------------
# 6. Multi-Model A/B Lift Runner (benchmarks/ab_runner.py)
# ---------------------------------------------------------------------------

MOCK_AB_HOWL_SOURCE = r'''"""Mock howl script for hermetic A/B wolfepack arm tests."""
import json
import os
import pathlib
import sys


def _opt(argv, flag):
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def main():
    argv = sys.argv[1:]
    cwd = _opt(argv, "--cwd")
    model = _opt(argv, "--model") or "local-basalt"
    if not cwd or not os.path.isdir(cwd):
        sys.exit(2)
    # WolfePack arm fixes the bug cleanly.
    (pathlib.Path(cwd) / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n"
    )
    runs_dir = pathlib.Path(os.environ["RUNS_DIR"])
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_id = "20261219-ab-mock-wp"
    meta = {
        "run_id": run_id,
        "resolved_model": model,
        "status": "success",
        "usage": {
            "num_turns": 2,
            "total_cost_usd": 0.01,
            "usage": {
                "input_tokens": 1000,
                "cache_read_input_tokens": 400,
                "output_tokens": 200,
            },
        },
    }
    (runs_dir / f"{run_id}.meta.json").write_text(
        json.dumps(meta), encoding="utf-8", newline="\n"
    )
    event = {
        "type": "result",
        "subtype": "success",
        "num_turns": 2,
        "total_cost_usd": 0.01,
        "usage": {
            "input_tokens": 1000,
            "cache_read_input_tokens": 400,
            "output_tokens": 200,
        },
    }
    (runs_dir / f"{run_id}.events.jsonl").write_text(
        json.dumps(event) + "\n", encoding="utf-8", newline="\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

MOCK_AB_BARE_SOURCE = r'''"""Mock bare CLI script for hermetic A/B bare arm tests."""
import json
import os
import pathlib
import sys


def main():
    # Assert Standing Rule #7 + bare arm flags reached the subprocess.
    if os.environ.get("WOLFEPACK_DISABLE_SKILLS") != "1":
        print("missing WOLFEPACK_DISABLE_SKILLS=1", file=sys.stderr)
        sys.exit(3)
    if "--no-session-persistence" not in sys.argv:
        print("missing --no-session-persistence", file=sys.stderr)
        sys.exit(4)
    if "--disable-slash-commands" not in sys.argv:
        print("missing --disable-slash-commands", file=sys.stderr)
        sys.exit(5)
    for key in os.environ:
        if key.startswith("WOLFEDEN_"):
            print(f"leaked {key}", file=sys.stderr)
            sys.exit(6)
    # Bare arm leaves calc.py broken so the grading oracle fails -> positive lift.
    (pathlib.Path.cwd() / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8", newline="\n"
    )
    payload = {
        "type": "result",
        "num_turns": 5,
        "total_cost_usd": 0.04,
        "usage": {
            "input_tokens": 2000,
            "cache_read_input_tokens": 0,
            "output_tokens": 400,
        },
    }
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

SYNTHETIC_AB_TASK = """\
id: "ab-math-fix"
title: "Fix addition bug"
category: bugfix
weight: 1.0
timeout_s: 60
max_turns: 8
prompt: |
  Fix add(a, b) in calc.py so test_calc.py passes.
files:
  - path: calc.py
    content: |
      def add(a, b):
          return a - b
  - path: test_calc.py
    content: |
      import unittest
      import calc


      class CalcTests(unittest.TestCase):
          def test_add(self):
              self.assertEqual(5, calc.add(2, 3))
checks:
  - name: unit-tests
    weight: 1.0
    type: command
    command: ["python", "-m", "unittest", "test_calc.py"]
"""


# Exact schemas the A/B runner's public functions must satisfy. Standing Rule
# #7 purity is reported by ``run_ab_comparison`` as ``live_mutations`` (the
# ``scripts/benchmark.py`` convention's ``live_state_clean`` is exactly
# ``not live_mutations``), so an empty list is the clean-run signal here.
EXPECTED_AGG_KEYS = (
    "pass_rate",
    "weighted_score",
    "tokens_in",
    "tokens_out",
    "cache_hit_rate",
    "cost_usd",
    "median_duration_s",
    "tasks",
)
EXPECTED_LIFT_KEYS = (
    "pass_rate_delta",
    "token_ratio",
    "cost_ratio",
    "duration_ratio",
)
EXPECTED_SUMMARY_KEYS = (
    "wolfepack_pass_rate",
    "bare_pass_rate",
    "pass_rate_lift",
    "token_ratio",
    "cost_ratio",
    "passed",
)
EXPECTED_TOP_KEYS = (
    "suite",
    "models",
    "dry_run",
    "generated_at",
    "repo_root",
    "dataset",
    "task_count",
    "tasks",
    "pairs",
    "summary",
    "live_mutations",
    "problems",
)
STATE_REDIRECT_KEYS = (
    "CLAUDE_HOME",
    "WOLFE_DIR",
    "RUNS_DIR",
    "WOLFEPACK_RUNS_DIR",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEPACK_MEMORY_DIR",
    "WOLFE_PACK_REPO",
)


@contextlib.contextmanager
def _forbid_subprocess():
    """Yield a call log; any subprocess spawn under test fails the test."""
    calls: list = []

    def _boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("external process spawned: a dry run executes nothing")

    with mock.patch("subprocess.run", side_effect=_boom), mock.patch(
        "subprocess.Popen", side_effect=_boom
    ):
        yield calls


class _SpecSchemaAssertions:
    """Schema helpers shared by the dry-run and end-to-end A/B test classes."""

    def assertSpecSchema(self, result, expected_suite, expected_models):
        self.assertEqual(set(result.keys()), set(EXPECTED_TOP_KEYS))
        self.assertEqual(result["suite"], expected_suite)
        self.assertEqual(result["models"], expected_models)
        self.assertEqual(len(result["pairs"]), len(expected_models))
        for pair, model in zip(result["pairs"], expected_models):
            self.assertEqual(pair["model"], model)
            for arm in ("wolfepack", "bare"):
                self.assertIn(arm, pair)
                self.assertEqual(
                    set(pair[arm].keys()), set(EXPECTED_AGG_KEYS), f"{arm} arm keys"
                )
            self.assertEqual(
                set(pair["lift"].keys()), set(EXPECTED_LIFT_KEYS), "lift keys"
            )
        self.assertEqual(
            set(result["summary"].keys()), set(EXPECTED_SUMMARY_KEYS), "summary keys"
        )

    def assertTaskIdsIdenticalAcrossArms(self, result):
        """Both arms ran the identical task list, in the identical order."""
        descriptor_ids = [str(task.get("id")) for task in result["tasks"]]
        self.assertEqual(len(descriptor_ids), result["task_count"])
        for pair in result["pairs"]:
            entries = pair["tasks"]
            self.assertEqual(len(entries), result["task_count"])
            for index, entry in enumerate(entries):
                entry_id = str(entry["id"])
                self.assertEqual(entry_id, descriptor_ids[index])
                self.assertEqual(str(entry["wolfepack"]["id"]), entry_id)
                self.assertEqual(str(entry["bare"]["id"]), entry_id)


class TestAbModelMatrix(unittest.TestCase):
    KNOWN_ALIASES = (
        "local-basalt",
        "local-vllm",
        "antigravity-pro",
        "antigravity-flash",
        "antigravity-flash-lite",
        "deepseek",
        "glm",
        "glm-pro",
        "claude-sonnet",
    )

    def test_known_aliases_cover_the_full_matrix(self):
        for alias in self.KNOWN_ALIASES:
            with self.subTest(alias=alias):
                self.assertIn(alias, AB.MODEL_SPECS)
                spec = AB.resolve_model_spec(alias)
                self.assertEqual(spec["howl_model"], alias)
                self.assertTrue(str(spec["resolved_route"]))
                self.assertEqual(spec["bare_cli"], "claude")
                self.assertTrue(str(spec["bare_model"]))
                self.assertEqual(spec["harbor_bare_agent"], "claude-code")
                self.assertTrue(str(spec["harbor_model"]))
        # antigravity-pro is the Neon route; claude-sonnet is the anthropic fallback.
        self.assertIn(
            "gemini-4-neon", AB.resolve_model_spec("antigravity-pro")["resolved_route"]
        )
        self.assertEqual(
            AB.resolve_model_spec("claude-sonnet")["provider"], "anthropic"
        )
        # Only the aliases served on this machine are local (and cost-free).
        self.assertTrue(AB.resolve_model_spec("local-basalt")["is_local"])
        self.assertTrue(AB.resolve_model_spec("local-vllm")["is_local"])
        for remote in ("antigravity-pro", "deepseek", "glm", "glm-pro", "claude-sonnet"):
            with self.subTest(alias=remote):
                self.assertFalse(AB.resolve_model_spec(remote)["is_local"])

    def test_custom_routes_synthetise_specs(self):
        openrouter = AB.resolve_model_spec("OpenRouter/acme/model-x")
        self.assertEqual(openrouter["provider"], "openrouter")
        self.assertFalse(openrouter["is_local"])
        # The route passes through verbatim, original spelling preserved.
        self.assertEqual(openrouter["howl_model"], "OpenRouter/acme/model-x")
        self.assertEqual(openrouter["bare_model"], "OpenRouter/acme/model-x")
        self.assertEqual(openrouter["harbor_model"], "OpenRouter/acme/model-x")
        # Prefix matching is case-insensitive.
        lowered = AB.resolve_model_spec("openrouter/acme/model-x")
        self.assertEqual(lowered["provider"], "openrouter")
        self.assertEqual(lowered["howl_model"], "openrouter/acme/model-x")

        basalt = AB.resolve_model_spec("basalt/custom-local")
        self.assertEqual(basalt["provider"], "basalt")
        self.assertTrue(basalt["is_local"])
        self.assertEqual(basalt["default_base_url"], "http://127.0.0.1:8085")
        self.assertEqual(
            basalt["docker_base_url"], "http://host.docker.internal:8085"
        )

        vllm = AB.resolve_model_spec("vLLM/my-model")
        self.assertEqual(vllm["provider"], "vllm")
        self.assertTrue(vllm["is_local"])
        self.assertEqual(vllm["default_base_url"], "http://127.0.0.1:8100")
        self.assertNotIn("docker_base_url", vllm)

        anthropic = AB.resolve_model_spec("anthropic/claude-custom")
        self.assertEqual(anthropic["provider"], "anthropic")
        self.assertFalse(anthropic["is_local"])
        self.assertNotIn("default_base_url", anthropic)

    def test_resolve_model_spec_returns_fresh_copies(self):
        first = AB.resolve_model_spec("glm")
        second = AB.resolve_model_spec("glm")
        self.assertIsNot(first, second)
        first["provider"] = "polluted"
        first["bare_model"] = "polluted-model"
        first["is_local"] = True
        # Mutating one resolved spec never pollutes the matrix.
        self.assertEqual(AB.MODEL_SPECS["glm"]["provider"], "openrouter")
        self.assertEqual(
            AB.MODEL_SPECS["glm"]["bare_model"], "OpenRouter/z-ai/glm-5.3-flash[1m]"
        )
        self.assertFalse(AB.MODEL_SPECS["glm"]["is_local"])
        clean = AB.resolve_model_spec("glm")
        self.assertEqual(clean["provider"], "openrouter")
        self.assertFalse(clean["is_local"])

    def test_blank_or_unknown_models_raise_value_error(self):
        for bad in ("", "   ", None, "nonexistent-model-xyz", "gpt-5-turbo"):
            with self.subTest(model=bad), self.assertRaises(ValueError):
                AB.resolve_model_spec(bad)


class TestAbLiftMath(unittest.TestCase):
    WP_METRICS = {
        "pass_rate": 1.0,
        "weighted_score": 0.98,
        "tokens_in": 1200,
        "tokens_out": 300,
        "cache_hit_rate": 0.4,
        "cost_usd": 0.05,
        "median_duration_s": 5.0,
        "tasks": [],
    }
    BARE_METRICS = {
        "pass_rate": 0.5,
        "weighted_score": 0.5,
        "tokens_in": 2000,
        "tokens_out": 1000,
        "cache_hit_rate": 0.0,
        "cost_usd": 0.10,
        "median_duration_s": 10.0,
        "tasks": [],
    }

    def test_safe_ratio_never_emits_inf_or_nan(self):
        self.assertEqual(AB.safe_ratio(75, 100), 0.75)
        self.assertEqual(AB.safe_ratio(0, 5), 0.0)    # zero numerator
        self.assertEqual(AB.safe_ratio(10, 0), 1.0)   # zero-denominator baseline
        self.assertEqual(AB.safe_ratio(0, 0), 1.0)
        self.assertEqual(AB.safe_ratio(5, -2), 1.0)   # negative denominator
        for value in (
            AB.safe_ratio(75, 100),
            AB.safe_ratio(0, 5),
            AB.safe_ratio(10, 0),
            AB.safe_ratio(5, -2),
            AB.safe_ratio(1, 3),
        ):
            self.assertTrue(math.isfinite(value))
            json.dumps(value, allow_nan=False)  # strict JSON never sees inf/nan

    def test_aggregate_arm_metrics_schema_and_cache_shapes(self):
        tasks = [
            {
                "id": "t1",
                "passed": True,
                "weight": 1.0,
                "score": 1.0,
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 200,
                "cost_usd": 0.12,
                "duration_s": 4.0,
            },
            {
                "id": "t2",
                "passed": False,
                "weight": 2.0,
                "score": 0.25,
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 300,
                "cost_usd": 0.18,
                "duration_s": 8.0,
            },
        ]
        agg = AB.aggregate_arm_metrics(tasks, is_local=False)
        self.assertEqual(set(agg.keys()), set(EXPECTED_AGG_KEYS))
        self.assertEqual(agg["pass_rate"], 0.5)
        self.assertEqual(agg["weighted_score"], 0.5)
        self.assertEqual(agg["tokens_in"], 2000)
        self.assertEqual(agg["tokens_out"], 500)
        # Standard shape: cache reads never exceed the reported input tokens.
        self.assertEqual(agg["cache_hit_rate"], 0.5)
        self.assertEqual(agg["cost_usd"], 0.3)
        self.assertEqual(agg["median_duration_s"], 6.0)
        self.assertEqual(len(agg["tasks"]), 2)

        # Anthropic split shape: cache reads exceed the input-token report.
        split = [
            {
                "id": "t3",
                "passed": True,
                "weight": 1.0,
                "score": 1.0,
                "input_tokens": 100,
                "cache_read_tokens": 400,
                "output_tokens": 10,
                "cost_usd": 0.01,
                "duration_s": 1.0,
            }
        ]
        split_agg = AB.aggregate_arm_metrics(split)
        self.assertEqual(split_agg["cache_hit_rate"], 0.8)  # 400 / (100 + 400)
        self.assertTrue(0.0 <= split_agg["cache_hit_rate"] <= 1.0)
        self.assertEqual(set(split_agg.keys()), set(EXPECTED_AGG_KEYS))

        # Local models always report $0.00 regardless of raw cost fields.
        local_agg = AB.aggregate_arm_metrics(tasks, is_local=True)
        self.assertEqual(local_agg["cost_usd"], 0.0)
        self.assertEqual(set(local_agg.keys()), set(EXPECTED_AGG_KEYS))

    def test_aggregate_arm_metrics_empty_tasks_are_zeroed(self):
        agg = AB.aggregate_arm_metrics([])
        self.assertEqual(set(agg.keys()), set(EXPECTED_AGG_KEYS))
        self.assertEqual(agg["pass_rate"], 0.0)
        self.assertEqual(agg["weighted_score"], 0.0)
        self.assertEqual(agg["tokens_in"], 0)
        self.assertEqual(agg["tokens_out"], 0)
        self.assertEqual(agg["cache_hit_rate"], 0.0)
        self.assertEqual(agg["cost_usd"], 0.0)
        self.assertEqual(agg["median_duration_s"], 0.0)
        self.assertEqual(agg["tasks"], [])

    def test_compute_lift_schema_regression_and_local_zero_cost(self):
        lift = AB.compute_lift(self.WP_METRICS, self.BARE_METRICS)
        self.assertEqual(set(lift.keys()), set(EXPECTED_LIFT_KEYS))
        self.assertEqual(lift["pass_rate_delta"], 0.5)
        self.assertEqual(lift["token_ratio"], 0.5)
        self.assertEqual(lift["cost_ratio"], 0.5)
        self.assertEqual(lift["duration_ratio"], 0.5)

        # A regression (wolfepack worse than bare) is a negative delta.
        regressed = AB.compute_lift(self.BARE_METRICS, self.WP_METRICS)
        self.assertEqual(regressed["pass_rate_delta"], -0.5)
        self.assertLess(regressed["pass_rate_delta"], 0.0)

        # Local $0.00 arms: every ratio falls back to the 1.0 zero baseline.
        zero = {
            "pass_rate": 0.0,
            "tokens_in": 0,
            "tokens_out": 0,
            "cost_usd": 0.0,
            "median_duration_s": 0.0,
        }
        local_lift = AB.compute_lift(dict(zero), dict(zero))
        self.assertEqual(local_lift["cost_ratio"], 1.0)
        self.assertEqual(local_lift["token_ratio"], 1.0)
        self.assertEqual(local_lift["duration_ratio"], 1.0)

    def test_compute_summary_gate_rules(self):
        lift = AB.compute_lift(self.WP_METRICS, self.BARE_METRICS)
        pair = {
            "model": "antigravity-pro",
            "wolfepack": dict(self.WP_METRICS),
            "bare": dict(self.BARE_METRICS),
            "lift": lift,
        }

        summary = AB.compute_summary([pair])
        self.assertEqual(set(summary.keys()), set(EXPECTED_SUMMARY_KEYS))
        self.assertEqual(summary["wolfepack_pass_rate"], 1.0)
        self.assertEqual(summary["bare_pass_rate"], 0.5)
        self.assertEqual(summary["pass_rate_lift"], 0.5)
        self.assertEqual(summary["token_ratio"], 0.5)
        self.assertEqual(summary["cost_ratio"], 0.5)
        self.assertTrue(summary["passed"])

        # Negative pass-rate lift fails the gate.
        regress_pair = {
            "model": "antigravity-pro",
            "wolfepack": dict(self.BARE_METRICS),
            "bare": dict(self.WP_METRICS),
            "lift": AB.compute_lift(self.BARE_METRICS, self.WP_METRICS),
        }
        summary_regress = AB.compute_summary([regress_pair])
        self.assertEqual(summary_regress["pass_rate_lift"], -0.5)
        self.assertFalse(summary_regress["passed"])

        # Live-state mutation fails the gate even when pass-rate lift is positive.
        summary_leak = AB.compute_summary(
            [pair],
            live_mutations=["mutated: ~/.claude/wolfeden-projects.json"],
        )
        self.assertFalse(summary_leak["passed"])

        # No pairs at all never passes, dry run or not.
        self.assertFalse(AB.compute_summary([])["passed"])
        self.assertFalse(AB.compute_summary([], dry_run=True)["passed"])

        # A clean dry run passes on plan validity, not on (unmeasured) lift -
        # even when the unexecuted plan would regress.
        dry_pair = {
            "model": "glm",
            "wolfepack": dict(self.WP_METRICS),
            "bare": dict(self.BARE_METRICS),
            "tasks": [],
        }
        self.assertTrue(AB.compute_summary([dry_pair], dry_run=True)["passed"])
        dry_regress = {
            "model": "glm",
            "wolfepack": dict(self.BARE_METRICS),
            "bare": dict(self.WP_METRICS),
            "tasks": [],
        }
        self.assertTrue(AB.compute_summary([dry_regress], dry_run=True)["passed"])

        # A dry run fails when a task descriptor carries validation errors.
        invalid_pair = {
            "model": "glm",
            "wolfepack": dict(self.WP_METRICS),
            "bare": dict(self.BARE_METRICS),
            "tasks": [{"id": "t1", "validation_errors": ["missing prompt"]}],
        }
        self.assertFalse(
            AB.compute_summary([invalid_pair], dry_run=True)["passed"]
        )


class TestAbSandboxAndBareCommand(unittest.TestCase):
    def _base_env(self):
        return {
            "PATH": os.environ.get("PATH", ""),
            "KEEP_ME": "ok",
            "WOLFEDEN_THREAD_ID": "live-thread-123",
            "WOLFEDEN_THREAD_TOKEN": "secret-token",
            "WOLFEDEN_PROJECT_ID": "proj-live",
            "WOLFEDEN_URL": "http://127.0.0.1:4100",
            "WOLFEDEN_CUSTOM": "whatever",
        }

    def test_wolfepack_arm_stages_rules_skills_and_repo_markers(self):
        with tempfile.TemporaryDirectory(prefix="layer1-ab-wp-") as tmp:
            sandbox = pathlib.Path(tmp) / "wp"
            spec = AB.resolve_model_spec("local-basalt")
            env = AB.build_ab_sandbox_env(
                sandbox,
                arm="wolfepack",
                model_spec=spec,
                repo_root=REPO_ROOT,
                base_env=self._base_env(),
            )
            self.assertEqual(env["WOLFEPACK_BENCHMARK_MODE"], "1")
            self.assertNotIn("WOLFEPACK_DISABLE_SKILLS", env)
            # howl's repo-root discovery markers.
            self.assertTrue((sandbox / "CLAUDE.md").is_file())
            self.assertTrue(
                (sandbox / "packages" / "wolfeden" / "server.py").is_file()
            )
            # Standing rules + skill manifests staged from the repo.
            self.assertTrue(
                (sandbox / ".claude" / "rules" / "wolfepack-standing-rules.md").is_file()
            )
            staged = sorted(
                str(path.relative_to(sandbox))
                for path in (sandbox / ".claude" / "skills").glob("*/SKILL.md")
            )
            self.assertTrue(staged, "no WolfePack skills staged into the sandbox")
            self.assertTrue(any("recall" in entry for entry in staged), staged)

    def test_bare_arm_disables_skills_and_wires_local_basalt(self):
        with tempfile.TemporaryDirectory(prefix="layer1-ab-bare-") as tmp:
            root = pathlib.Path(tmp)
            spec = AB.resolve_model_spec("local-basalt")
            sandbox = root / "bare"
            env = AB.build_ab_sandbox_env(
                sandbox,
                arm="bare",
                model_spec=spec,
                repo_root=REPO_ROOT,
                base_env=self._base_env(),
            )
            self.assertEqual(env["WOLFEPACK_DISABLE_SKILLS"], "1")
            self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:8085")
            self.assertEqual(env["ANTHROPIC_API_KEY"], "basalt-local")
            self.assertEqual(env["ANTHROPIC_MODEL"], "qwen4-35b-a3b")
            # A clean baseline stages no rules, no skills and no repo markers.
            self.assertFalse((sandbox / ".claude" / "rules").exists())
            self.assertFalse((sandbox / ".claude" / "skills").exists())
            self.assertFalse((sandbox / "CLAUDE.md").exists())

            # An explicit override wins over the spec default endpoint.
            override = AB.build_ab_sandbox_env(
                root / "bare-override",
                arm="bare",
                model_spec=spec,
                repo_root=REPO_ROOT,
                base_env={
                    **self._base_env(),
                    "WOLFEPACK_BASALT_URL": "http://basalt.override:9999",
                },
            )
            self.assertEqual(
                override["ANTHROPIC_BASE_URL"], "http://basalt.override:9999"
            )

            # Remote models wire no ANTHROPIC_* variables at all.
            remote = AB.build_ab_sandbox_env(
                root / "bare-remote",
                arm="bare",
                model_spec=AB.resolve_model_spec("antigravity-pro"),
                repo_root=REPO_ROOT,
                base_env=self._base_env(),
            )
            for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"):
                self.assertNotIn(key, remote)

    def test_both_arms_redirect_state_and_strip_every_wolfeden_var(self):
        with tempfile.TemporaryDirectory(prefix="layer1-ab-redirect-") as tmp:
            root = pathlib.Path(tmp)
            spec = AB.resolve_model_spec("local-basalt")
            for arm in ("wolfepack", "bare"):
                with self.subTest(arm=arm):
                    sandbox = root / arm
                    env = AB.build_ab_sandbox_env(
                        sandbox,
                        arm=arm,
                        model_spec=spec,
                        repo_root=REPO_ROOT,
                        base_env=self._base_env(),
                    )
                    self.assertEqual(env["WOLFEPACK_BENCHMARK_MODE"], "1")
                    self.assertEqual(env["KEEP_ME"], "ok")
                    self.assertFalse(
                        any(key.startswith("WOLFEDEN_") for key in env),
                        "a WOLFEDEN_* variable survived into the sandbox env",
                    )
                    for key in STATE_REDIRECT_KEYS:
                        self.assertIn(key, env)
                        value = pathlib.Path(env[key])
                        self.assertTrue(
                            value.is_relative_to(sandbox),
                            f"{arm}: {key} escapes the sandbox: {env[key]}",
                        )
                        self.assertFalse(is_under_live_home_state(env[key]))
                    for rel in (
                        ".claude",
                        ".wolfepack/projects",
                        ".wolfepack/memory",
                        "runs",
                    ):
                        self.assertTrue((sandbox / rel).is_dir(), f"missing {rel}")

    def test_invalid_arm_raises_value_error(self):
        with tempfile.TemporaryDirectory(prefix="layer1-ab-arm-") as tmp:
            sandbox = pathlib.Path(tmp) / "sb"
            spec = AB.resolve_model_spec("glm")
            for bad in ("sideways", "", None):
                with self.subTest(arm=bad), self.assertRaises(ValueError):
                    AB.build_ab_sandbox_env(
                        sandbox, arm=bad, model_spec=spec, repo_root=REPO_ROOT
                    )

    def test_build_bare_command_isolation_flags(self):
        spec = AB.resolve_model_spec("claude-sonnet")
        cmd = AB.build_bare_command("Solve task", model_spec=spec, max_turns=12)
        self.assertEqual(cmd[0], "claude")
        self.assertIn("--no-session-persistence", cmd)
        self.assertIn("--print", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
        self.assertEqual(
            cmd[cmd.index("--permission-mode") + 1], AB.DEFAULT_PERMISSION_MODE
        )
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-4-6")
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "12")
        self.assertEqual(cmd[-1], "Solve task")

        # --max-turns appears only when supplied.
        no_turns = AB.build_bare_command("Solve task", model_spec=spec)
        self.assertNotIn("--max-turns", no_turns)

        # An explicit bare command replaces the default ``claude`` prefix.
        for bare_cmd in (["fake-claude"], "fake-claude"):
            with self.subTest(bare_cmd=bare_cmd):
                custom = AB.build_bare_command(
                    "P", model_spec=spec, bare_cmd=bare_cmd
                )
                self.assertEqual(custom[0], "fake-claude")


class TestAbDryRunAllSuites(_SpecSchemaAssertions, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="layer1-ab-dry-")
        self.addCleanup(self._tmp.cleanup)
        self.home = pathlib.Path(self._tmp.name) / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".wolfepack" / "projects").mkdir(parents=True)
        (self.home / ".claude" / "wolfeden-projects.json").write_text(
            '{"projects": []}\n', encoding="utf-8", newline="\n"
        )
        (self.home / ".claude" / "wolfeden.json").write_text(
            '{"ok": true}\n', encoding="utf-8", newline="\n"
        )
        (self.home / ".wolfepack" / "projects" / "demo.json").write_text(
            '{"id": "demo"}\n', encoding="utf-8", newline="\n"
        )

    def _run_dry(self, suite, models, limit=2):
        """One dry run with subprocess execution forbidden; returns the result."""
        with _forbid_subprocess() as calls:
            result = AB.run_ab_comparison(
                suite, models, limit=limit, dry_run=True, home_dir=self.home
            )
        self.assertEqual(calls, [], "dry run spawned an external process")
        return result

    def _assert_harbor_plan(self, pair, dataset, spec, expect_bare_agent_env):
        """Harbor 0.30.0 flags in both arms' planned commands."""
        task_ids = [str(entry["id"]) for entry in pair["tasks"]]
        plans = (
            ("wolfepack", HARBOR.AGENT_IMPORT_PATH, spec["howl_model"]),
            ("bare", "claude-code", spec["harbor_model"]),
        )
        for arm, agent, model in plans:
            cmd = list(pair["tasks"][0][f"planned_{arm}_command"])
            self.assertTrue(cmd, f"{arm} arm has no planned command")
            # --agent replaces --agent-import-path, --include-task-name
            # replaces --task-id (Harbor 0.30.0 renames).
            self.assertNotIn("--agent-import-path", cmd)
            self.assertNotIn("--task-id", cmd)
            self.assertIn("--agent", cmd)
            self.assertEqual(cmd[cmd.index("--agent") + 1], agent)
            self.assertIn("-d", cmd)
            self.assertEqual(cmd[cmd.index("-d") + 1], dataset)
            self.assertEqual(cmd[cmd.index("--model") + 1], model)
            self.assertIn("--jobs-dir", cmd)
            self.assertEqual(cmd.count("--include-task-name"), len(task_ids))
            for task_id in task_ids:
                idx = cmd.index(task_id)
                self.assertEqual(cmd[idx - 1], "--include-task-name")
        bare_cmd = list(pair["tasks"][0]["planned_bare_command"])
        if expect_bare_agent_env:
            # The Dockerized bare local run is wired at host.docker.internal.
            self.assertIn("--agent-env", bare_cmd)
            self.assertIn(
                "ANTHROPIC_BASE_URL=http://host.docker.internal:8085", bare_cmd
            )
            self.assertIn("ANTHROPIC_API_KEY=basalt-local", bare_cmd)
            self.assertIn(f"ANTHROPIC_MODEL={spec['bare_model']}", bare_cmd)
        else:
            self.assertNotIn("--agent-env", bare_cmd)

    def test_dry_run_coder_eval_five_model_matrix(self):
        models = ["local-basalt", "antigravity-pro", "deepseek", "glm", "claude-sonnet"]
        result = self._run_dry("coder-eval", models)
        self.assertSpecSchema(result, "coder-eval", models)
        self.assertTrue(result["dry_run"])
        self.assertTrue(result["summary"]["passed"], result["problems"])
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["live_mutations"], [])
        self.assertEqual(result["task_count"], 2)
        self.assertIsNone(result["dataset"])
        self.assertTaskIdsIdenticalAcrossArms(result)
        json.dumps(result, allow_nan=False)  # strict JSON: no inf/nan anywhere
        for pair, model in zip(result["pairs"], models):
            spec = AB.resolve_model_spec(model)
            entry = pair["tasks"][0]
            wolfepack_cmd = list(entry["planned_wolfepack_command"])
            bare_cmd = list(entry["planned_bare_command"])
            self.assertIn("run", wolfepack_cmd)
            self.assertEqual(
                wolfepack_cmd[wolfepack_cmd.index("--model") + 1], spec["howl_model"]
            )
            self.assertIn("--no-session-persistence", bare_cmd)
            self.assertIn("--disable-slash-commands", bare_cmd)
            self.assertEqual(
                bare_cmd[bare_cmd.index("--model") + 1], spec["bare_model"]
            )

    def test_dry_run_tb21_matrix_with_harbor_flags(self):
        models = ["local-basalt", "antigravity-pro"]
        result = self._run_dry("tb21", models)
        self.assertSpecSchema(result, "tb21", models)
        self.assertTrue(result["dry_run"])
        self.assertTrue(result["summary"]["passed"], result["problems"])
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["live_mutations"], [])
        self.assertEqual(result["task_count"], 2)
        self.assertEqual(result["dataset"], EXPECTED_TB21_DATASET)
        self.assertEqual(
            [task["id"] for task in result["tasks"]], EXPECTED_TB21_IDS[:2]
        )
        self.assertTaskIdsIdenticalAcrossArms(result)
        json.dumps(result, allow_nan=False)
        local_basalt, antigravity = result["pairs"]
        self._assert_harbor_plan(
            local_basalt,
            EXPECTED_TB21_DATASET,
            AB.resolve_model_spec("local-basalt"),
            True,
        )
        self._assert_harbor_plan(
            antigravity,
            EXPECTED_TB21_DATASET,
            AB.resolve_model_spec("antigravity-pro"),
            False,
        )

    def test_dry_run_frontier_harness_matrix_with_harbor_flags(self):
        models = ["local-basalt", "claude-sonnet"]
        result = self._run_dry("frontier-harness", models)
        self.assertSpecSchema(result, "frontier-harness", models)
        self.assertTrue(result["dry_run"])
        self.assertTrue(result["summary"]["passed"], result["problems"])
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["live_mutations"], [])
        self.assertEqual(result["task_count"], 2)
        self.assertEqual(result["dataset"], EXPECTED_FHE_DATASET)
        self.assertEqual(
            [task["id"] for task in result["tasks"]], EXPECTED_FHE_IDS[:2]
        )
        self.assertTaskIdsIdenticalAcrossArms(result)
        json.dumps(result, allow_nan=False)
        local_basalt, claude_sonnet = result["pairs"]
        self._assert_harbor_plan(
            local_basalt,
            EXPECTED_FHE_DATASET,
            AB.resolve_model_spec("local-basalt"),
            True,
        )
        self._assert_harbor_plan(
            claude_sonnet,
            EXPECTED_FHE_DATASET,
            AB.resolve_model_spec("claude-sonnet"),
            False,
        )

    def test_invalid_suite_and_empty_models_raise_value_error(self):
        for bad_suite in ("unknown-suite", "", None):
            with self.subTest(suite=bad_suite), self.assertRaises(ValueError):
                AB.run_ab_comparison(bad_suite, ["local-basalt"], dry_run=True)
        for bad_models in ([], ["", "   "]):
            with self.subTest(models=bad_models), self.assertRaises(ValueError):
                AB.run_ab_comparison("coder-eval", bad_models, dry_run=True)

    def test_cli_dry_run_json_returns_zero_and_valid_schema(self):
        models = ["local-basalt", "antigravity-pro"]
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = AB.main([
                "--suite",
                "tb21",
                "--models",
                "local-basalt,antigravity-pro",
                "--limit",
                "2",
                "--dry-run",
                "--json",
            ])
        self.assertEqual(rc, 0, err.getvalue())
        parsed = json.loads(out.getvalue())
        self.assertSpecSchema(parsed, "tb21", models)
        self.assertTrue(parsed["dry_run"])
        self.assertTrue(parsed["summary"]["passed"], parsed["problems"])
        self.assertEqual(parsed["live_mutations"], [])
        json.dumps(parsed, allow_nan=False)

        # A caller typo exits 2 on stderr without running anything.
        err_typo = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            err_typo
        ):
            rc_typo = AB.main(["--suite", "bogus-suite", "--models", "local-basalt"])
        self.assertEqual(rc_typo, 2)
        self.assertIn("bogus-suite", err_typo.getvalue())


class TestAbEndToEndAndRule7(_SpecSchemaAssertions, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="layer1-ab-e2e-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        # The throwaway "home" the run fingerprints instead of the real one.
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".wolfepack" / "projects").mkdir(parents=True)
        (self.home / ".claude" / "wolfeden-projects.json").write_text(
            '{"projects": []}\n', encoding="utf-8", newline="\n"
        )
        (self.home / ".claude" / "wolfeden.json").write_text(
            '{"ok": true}\n', encoding="utf-8", newline="\n"
        )
        (self.home / ".wolfepack" / "projects" / "demo.json").write_text(
            '{"id": "demo"}\n', encoding="utf-8", newline="\n"
        )
        # A miniature repo with one synthetic coder-eval task ...
        self.fake_repo = self.root / "fake_repo"
        tasks_dir = self.fake_repo / "benchmarks" / "coder_eval" / "tasks"
        tasks_dir.mkdir(parents=True)
        (tasks_dir / "01-ab-math-fix.yaml").write_text(
            SYNTHETIC_AB_TASK, encoding="utf-8", newline="\n"
        )
        # ... and mock arm CLIs: the howl mock fixes the bug, the bare mock
        # leaves it broken so the grading oracle fails -> positive lift.
        self.mock_howl = self.root / "mock_howl.py"
        self.mock_howl.write_text(MOCK_AB_HOWL_SOURCE, encoding="utf-8", newline="\n")
        self.mock_bare = self.root / "mock_bare.py"
        self.mock_bare.write_text(MOCK_AB_BARE_SOURCE, encoding="utf-8", newline="\n")

    def _real_home_purity_guard(self):
        """Snapshot the real user's live state; the callable asserts purity."""
        before = AB.snapshot_live_state()
        for key in before:
            self.assertTrue(
                pathlib.Path(key).is_relative_to(REAL_HOME),
                f"snapshot key outside the real home: {key}",
            )

        def verify_untouched():
            self.assertEqual(
                AB.diff_live_state(before, AB.snapshot_live_state()), []
            )

        return verify_untouched

    @staticmethod
    def _task_result(passed, *, tokens_in, tokens_out, cost, duration):
        return {
            "passed": passed,
            "weight": 1.0,
            "score": 1.0 if passed else 0.0,
            "input_tokens": tokens_in,
            "cache_read_tokens": 400 if passed else 0,
            "output_tokens": tokens_out,
            "cost_usd": cost,
            "duration_s": duration,
        }

    def test_mock_howl_vs_mock_bare_measures_lift(self):
        verify_real_home = self._real_home_purity_guard()
        result = AB.run_ab_comparison(
            "coder-eval",
            ["local-basalt"],
            limit=1,
            dry_run=False,
            cwd=self.fake_repo,
            home_dir=self.home,
            howl_cmd=[sys.executable, str(self.mock_howl)],
            bare_cmd=[sys.executable, str(self.mock_bare)],
        )
        verify_real_home()
        self.assertSpecSchema(result, "coder-eval", ["local-basalt"])
        self.assertEqual(result["task_count"], 1)
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["live_mutations"], [])
        pair = result["pairs"][0]
        # WolfePack arm passed (1.0), bare arm failed (0.0) -> +1.0 lift.
        self.assertEqual(pair["wolfepack"]["pass_rate"], 1.0)
        self.assertEqual(pair["bare"]["pass_rate"], 0.0)
        self.assertEqual(pair["lift"]["pass_rate_delta"], 1.0)
        self.assertEqual(pair["lift"]["token_ratio"], 0.5)
        # Local Basalt: both arms report $0.00, so cost ratio is the 1.0 floor.
        self.assertEqual(pair["wolfepack"]["cost_usd"], 0.0)
        self.assertEqual(pair["bare"]["cost_usd"], 0.0)
        self.assertEqual(pair["lift"]["cost_ratio"], 1.0)
        self.assertEqual(result["summary"]["pass_rate_lift"], 1.0)
        self.assertTrue(result["summary"]["passed"])
        self.assertTaskIdsIdenticalAcrossArms(result)

    def test_arm_runner_multi_model_matrix_positive_lift(self):
        calls = []

        def recorder(*, suite, arm, model_spec, tasks, repo_root, dataset):
            calls.append(
                {
                    "suite": suite,
                    "arm": arm,
                    "model": model_spec["howl_model"],
                    "task_ids": [str(task["id"]) for task in tasks],
                }
            )
            wolfepack = arm == "wolfepack"
            return [
                {
                    "id": str(task["id"]),
                    **self._task_result(
                        wolfepack,
                        tokens_in=1000 if wolfepack else 2000,
                        tokens_out=200 if wolfepack else 400,
                        cost=0.01 if wolfepack else 0.05,
                        duration=2.0 if wolfepack else 4.0,
                    ),
                }
                for task in tasks
            ]

        verify_real_home = self._real_home_purity_guard()
        result = AB.run_ab_comparison(
            "coder-eval",
            ["local-basalt", "antigravity-pro"],
            limit=1,
            dry_run=False,
            cwd=self.fake_repo,
            home_dir=self.home,
            arm_runner=recorder,
        )
        verify_real_home()
        self.assertSpecSchema(
            result, "coder-eval", ["local-basalt", "antigravity-pro"]
        )
        self.assertEqual(result["task_count"], 1)
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["live_mutations"], [])

        # Both arms received the identical task list for every model.
        self.assertEqual(len(calls), 4)
        by_model = {}
        for call in calls:
            self.assertEqual(call["suite"], "coder-eval")
            by_model.setdefault(call["model"], {})[call["arm"]] = call["task_ids"]
        self.assertEqual(set(by_model), {"local-basalt", "antigravity-pro"})
        for arms in by_model.values():
            self.assertEqual(arms["wolfepack"], arms["bare"])
            self.assertEqual(arms["wolfepack"], ["ab-math-fix"])
        self.assertTaskIdsIdenticalAcrossArms(result)

        local_pair, remote_pair = result["pairs"]
        # Positive lift on every axis for both models.
        for pair in (local_pair, remote_pair):
            self.assertEqual(pair["lift"]["pass_rate_delta"], 1.0)
            self.assertEqual(pair["lift"]["token_ratio"], 0.5)
            self.assertEqual(pair["lift"]["duration_ratio"], 0.5)
        # Local Basalt arms are $0.00 on both sides -> the 1.0 cost floor;
        # the remote model bills $0.01 vs $0.05 -> 0.2.
        self.assertEqual(local_pair["lift"]["cost_ratio"], 1.0)
        self.assertEqual(remote_pair["lift"]["cost_ratio"], 0.2)
        summary = result["summary"]
        self.assertEqual(summary["wolfepack_pass_rate"], 1.0)
        self.assertEqual(summary["bare_pass_rate"], 0.0)
        self.assertEqual(summary["pass_rate_lift"], 1.0)
        self.assertEqual(summary["token_ratio"], 0.5)
        self.assertEqual(summary["cost_ratio"], 0.2)
        self.assertTrue(summary["passed"])

    def test_arm_runner_regression_fails_summary(self):
        def recorder(*, suite, arm, model_spec, tasks, repo_root, dataset):
            bare_wins = arm == "bare"
            return [
                {
                    "id": str(task["id"]),
                    **self._task_result(
                        bare_wins,
                        tokens_in=1000,
                        tokens_out=100,
                        cost=0.0,
                        duration=1.0,
                    ),
                }
                for task in tasks
            ]

        result = AB.run_ab_comparison(
            "coder-eval",
            ["local-basalt"],
            limit=1,
            dry_run=False,
            cwd=self.fake_repo,
            home_dir=self.home,
            arm_runner=recorder,
        )
        pair = result["pairs"][0]
        # WolfePack regressed against the bare baseline: the gate must fail.
        self.assertEqual(pair["lift"]["pass_rate_delta"], -1.0)
        self.assertEqual(result["summary"]["pass_rate_lift"], -1.0)
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["live_mutations"], [])
        self.assertFalse(result["summary"]["passed"])

    def test_injected_arm_runner_detects_rule7_live_state_leak(self):
        leaked_file = self.home / ".claude" / "wolfeden-projects.json"

        def leaky_runner(*, suite, arm, model_spec, tasks, repo_root, dataset):
            if arm == "wolfepack":
                leaked_file.write_text(
                    '{"projects": ["leaked"]}\n', encoding="utf-8", newline="\n"
                )
            return [
                {
                    "id": str(task["id"]),
                    **self._task_result(
                        True, tokens_in=100, tokens_out=50, cost=0.0, duration=1.0
                    ),
                }
                for task in tasks
            ]

        result = AB.run_ab_comparison(
            "tb21",
            ["local-basalt"],
            limit=2,
            dry_run=False,
            home_dir=self.home,
            arm_runner=leaky_runner,
        )
        # The mutation is detected even though the pass-rate lift is positive.
        self.assertTrue(result["live_mutations"], "expected Rule #7 mutation detection")
        self.assertTrue(
            any("wolfeden-projects.json" in item for item in result["live_mutations"]),
            result["live_mutations"],
        )
        self.assertFalse(result["summary"]["passed"])
        # The seeded file really changed inside the throwaway home.
        self.assertIn("leaked", leaked_file.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 7. Managed host relay (Basalt + CCR), stdlib-only and ephemeral
# ---------------------------------------------------------------------------


class _RecordingUpstream(BaseHTTPRequestHandler):
    """Fake Basalt / CCR upstream: records the headers it actually received."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: D102 - silence the access log
        pass

    def _record(self) -> None:
        self.server.seen.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "method": self.command,
                "host": self.headers.get("Host"),
                "x_api_key": self.headers.get("x-api-key"),
                "authorization": self.headers.get("Authorization"),
            }
        )

    def _read_body(self) -> bytes:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return b""
        try:
            length = int(str(raw).strip())
        except (TypeError, ValueError):
            return b""
        return self.rfile.read(length) if length > 0 else b""

    def _respond(self) -> None:
        self._record()
        self._read_body()
        sse = getattr(self.server, "sse_body", None)
        if sse is not None and self.path.startswith("/v1/messages"):
            payload = sse.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            return
        payload = json.dumps(getattr(self.server, "json_body", {})).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()

    do_GET = _respond
    do_POST = _respond


class _FakeUpstreamServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, json_body=None, sse_body=None):
        self.json_body = json_body
        self.sse_body = sse_body
        self.seen: list[dict] = []
        super().__init__(("127.0.0.1", 0), _RecordingUpstream)


@contextlib.contextmanager
def _serve_upstream(**kwargs):
    server = _FakeUpstreamServer(**kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        with contextlib.suppress(Exception):
            server.shutdown()
        with contextlib.suppress(Exception):
            server.server_close()
        with contextlib.suppress(Exception):
            thread.join(timeout=5)


class TestManagedHostRelay(unittest.TestCase):
    """The relay rewrites ``Host`` and injects CCR's token on the host side."""

    def test_relay_rewrites_host_injects_secret_and_streams_sse(self):
        with _serve_upstream(json_body={"models": ["qwen4"]}) as basalt, _serve_upstream(
            json_body={"models": ["antigravity-pro"]},
            sse_body=(
                'data: {"type":"content_block_delta","delta":{"text":"he"}}\n\n'
                'data: {"type":"content_block_delta","delta":{"text":"llo"}}\n\n'
                'data: [DONE]\n\n'
            ),
        ) as ccr:
            basalt_port = basalt.server_address[1]
            relay = HARBOR.ManagedHostRelay(
                bind_host="127.0.0.1",
                basalt_upstream=("127.0.0.1", basalt_port),
                ccr_upstream=("127.0.0.1", ccr.server_address[1]),
                ccr_auth_token="secret-host-token",
            )
            with relay as active:
                self.assertTrue(active.running)

                # Basalt: the container's bogus Host is replaced by the upstream.
                request = urllib.request.Request(
                    active.basalt_local_url + "/v1/models",
                    headers={"Host": "host.docker.internal:9999"},
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        json.loads(response.read().decode("utf-8")),
                        {"models": ["qwen4"]},
                    )

                # CCR models: the container's dummy key is swapped for the secret.
                request = urllib.request.Request(
                    active.ccr_local_url + "/v1/models",
                    headers={"x-api-key": "dummy-container-key"},
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)

                # CCR messages: every SSE chunk arrives intact.
                request = urllib.request.Request(
                    active.ccr_local_url + "/v1/messages",
                    data=json.dumps({"model": "x", "messages": []}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": "dummy-container-key",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    stream = response.read().decode("utf-8")

                self.assertGreaterEqual(active.basalt_requests, 1)
                self.assertGreaterEqual(active.ccr_requests, 2)
            # __exit__ always tears both servers down (Standing Rule #7).
            self.assertFalse(relay.running)
            self.assertIsNone(relay.basalt_port)
            self.assertIsNone(relay.ccr_port)

        self.assertEqual(
            basalt.seen[0]["host"], f"127.0.0.1:{basalt_port}"
        )
        self.assertNotEqual(basalt.seen[0]["host"], "host.docker.internal:9999")
        # The container's dummy key never reaches CCR; the secret replaces it.
        self.assertNotIn("dummy-container-key", json.dumps(ccr.seen))
        for entry in ccr.seen:
            self.assertEqual(entry["x_api_key"], "secret-host-token")
            self.assertEqual(entry["authorization"], "Bearer secret-host-token")
        self.assertIn("data: ", stream)
        self.assertEqual(stream.count("data:"), 3)
        self.assertIn('"text":"he"', stream)
        self.assertIn('"text":"llo"', stream)
        self.assertIn("[DONE]", stream)

    def test_relay_peer_filter_allows_loopback_and_private_and_rejects_public(self):
        for allowed in (
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "172.17.0.2",
            "192.168.65.2",
            "10.0.0.5",
        ):
            self.assertTrue(
                HARBOR._is_allowed_relay_peer(allowed), f"should allow {allowed}"
            )
        for denied in ("8.8.8.8", "1.1.1.1", "203.0.113.10", "", None, "not-an-ip"):
            self.assertFalse(
                HARBOR._is_allowed_relay_peer(denied), f"should reject {denied!r}"
            )


# ---------------------------------------------------------------------------
# 8. Container ``claude`` CLI bootstrap (Harbor 0.30.0 ExecResult shapes)
# ---------------------------------------------------------------------------


class _Harbor030ExecResult:
    """Harbor 0.30.0's ``ExecResult``: the field is ``return_code``."""

    def __init__(self, return_code: int = 0, stdout: str = "", stderr: str = ""):
        self.return_code = return_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeClaudeEnv:
    """Sync container env that answers the probe and the installer separately."""

    def __init__(self, probe, install):
        self.probe = probe
        self.install = install
        self.exec_calls: list[str] = []

    def exec(self, command: str):
        self.exec_calls.append(command)
        if "bootstrap.sh" in command:
            return self.install
        return self.probe


class _FakeClaudeAsyncEnv(_FakeClaudeEnv):
    async def exec(self, command: str):  # type: ignore[override]
        return super().exec(command)


class TestClaudeCliContainerBootstrap(unittest.TestCase):
    def test_preinstalled_claude_is_reused(self):
        env = _FakeClaudeEnv(
            probe=_FakeExecResult(0, "/usr/local/bin/claude\n", ""),
            install=_FakeExecResult(0, "installed\n", ""),
        )
        result = HARBOR.ensure_claude_cli_in_environment(env)
        self.assertTrue(result["ok"])
        self.assertFalse(result["installed"])
        self.assertEqual(result["mode"], "preinstalled")
        self.assertEqual(result["claude_path"], "/usr/local/bin/claude")
        self.assertIsNone(result["error"])
        # The installer must not run when claude is already present.
        self.assertFalse(any("bootstrap.sh" in c for c in env.exec_calls))

    def test_missing_claude_is_installed_from_anthropic_bootstrap(self):
        env = _FakeClaudeEnv(
            probe=_FakeExecResult(1, "", "not found\n"),
            install=_Harbor030ExecResult(0, "claude --version\n", ""),
        )
        result = HARBOR.ensure_claude_cli_in_environment(env)
        self.assertTrue(result["ok"])
        self.assertTrue(result["installed"])
        self.assertEqual(result["mode"], "installed")
        self.assertEqual(result["claude_path"], "claude")
        install_calls = [c for c in env.exec_calls if "bootstrap.sh" in c]
        self.assertEqual(len(install_calls), 1)
        self.assertIn(
            "downloads.claude.ai/claude-code-releases/bootstrap.sh", install_calls[0]
        )

    def test_install_failure_is_reported_never_raised(self):
        env = _FakeClaudeEnv(
            probe=_FakeExecResult(1, "", ""),
            install=_Harbor030ExecResult(1, "", "curl: not found\n"),
        )
        try:
            result = HARBOR.ensure_claude_cli_in_environment(env)
        except Exception as exc:  # noqa: BLE001 - the contract is "never raises"
            self.fail(f"ensure_claude_cli_in_environment raised: {exc!r}")
        self.assertFalse(result["ok"])
        self.assertFalse(result["installed"])
        self.assertEqual(result["mode"], "install-failed")
        self.assertIsNone(result["claude_path"])
        self.assertIn("exit code 1", result["error"])

    def test_async_variants_mirror_the_sync_behaviour(self):
        preinstalled = _FakeClaudeAsyncEnv(
            probe=_FakeExecResult(0, "/usr/local/bin/claude\n", ""),
            install=_FakeExecResult(0, "", ""),
        )
        result = asyncio.run(
            HARBOR.ensure_claude_cli_in_environment_async(preinstalled)
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "preinstalled")

        installed = _FakeClaudeAsyncEnv(
            probe=_FakeExecResult(1, "", ""),
            install=_Harbor030ExecResult(0, "", ""),
        )
        result = asyncio.run(HARBOR.ensure_claude_cli_in_environment_async(installed))
        self.assertTrue(result["ok"])
        self.assertTrue(result["installed"])
        self.assertEqual(result["mode"], "installed")

        failed = _FakeClaudeAsyncEnv(
            probe=_FakeExecResult(1, "", ""),
            install=_Harbor030ExecResult(1, "", "boom\n"),
        )
        result = asyncio.run(HARBOR.ensure_claude_cli_in_environment_async(failed))
        self.assertFalse(result["ok"])
        self.assertEqual(result["mode"], "install-failed")

    def test_exec_result_parts_reads_harbor_030_return_code(self):
        code, stdout, stderr = HARBOR._exec_result_parts(
            _Harbor030ExecResult(42, "out", "err")
        )
        self.assertEqual(code, 42)
        self.assertEqual(stdout, "out")
        self.assertEqual(stderr, "err")


# ---------------------------------------------------------------------------
# 9. Local-first -> cloud escalation, live in one container
# ---------------------------------------------------------------------------


def _phase_meta(
    status,
    *,
    model="basalt/qwen4-35b-a3b",
    turns=5,
    input_tokens=1000,
    output_tokens=200,
    cache_read=100,
    cache_creation=50,
    cost=0.0,
    blocker=None,
):
    """A howl ``<run_id>.meta.json`` body, in the shape ``_meta_telemetry`` reads."""
    meta = {
        "status": status,
        "model": model,
        "resolved_model": model,
        "usage": {
            "num_turns": turns,
            "total_cost_usd": cost,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
            },
        },
    }
    if blocker is not None:
        meta["blocker_summary"] = blocker
    return meta


class _FakeEscalationEnv:
    """Sync container env that serves a distinct meta.json per howl phase."""

    def __init__(self, phase_metas, phase_exit_codes=None, snapshot="?? calc.py\n"):
        self.phase_metas = phase_metas
        self.phase_exit_codes = phase_exit_codes or {}
        self.snapshot = snapshot
        self.exec_calls: list[str] = []
        self.uploaded: list[tuple[str, str, str]] = []
        self.phase_runs: list[str] = []
        self.sandbox: str | None = None
        self.cleanup_command: str | None = None

    _RUN_IDS = ("phase2-escalated", "phase1-local", "phase1-run")

    def exec(self, command: str):
        self.exec_calls.append(command)
        if command.startswith("rm -rf "):
            self.cleanup_command = command
            return _FakeExecResult(0, "", "")
        if command.startswith("mkdir -p "):
            self.sandbox = command.split("mkdir -p ", 1)[1].strip()
            return _FakeExecResult(0, "", "")
        if "git status" in command:
            return _FakeExecResult(0, self.snapshot, "")
        for run_id in self._RUN_IDS:
            if f"{run_id}.meta.json" in command:
                meta = self.phase_metas.get(run_id)
                return _FakeExecResult(0, json.dumps(meta) if meta else "", "")
        for run_id in self._RUN_IDS:
            if f"--run-id {run_id}" in command:
                self.phase_runs.append(run_id)
                return _FakeExecResult(
                    self.phase_exit_codes.get(run_id, 0), f"{run_id} finished\n", ""
                )
        return _FakeExecResult(0, "", "")

    def upload_file(self, src: str, dst: str) -> None:
        try:
            content = pathlib.Path(src).read_text(encoding="utf-8")
        except OSError:
            content = ""
        self.uploaded.append((src, dst, content))

    def script_for(self, run_id: str) -> str:
        """The container script the relay used for one phase."""
        matches = [c for c in self.exec_calls if f"--run-id {run_id}" in c]
        return matches[0] if matches else ""


class TestLiveInContainerEscalation(unittest.TestCase):
    CCR_URL = "http://host.docker.internal:19456"

    def _agent(self, logs_dir):
        return HARBOR.HowlHarborAgent(
            model="hybrid",
            logs_dir=str(logs_dir),
            enable_escalation=True,
            escalate_model="antigravity-pro",
            extra_env={"HOWL_CCR_RELAY_URL": self.CCR_URL},
            manage_relay=False,
        )

    def _run(self, env, logs_dir, instruction="Fix the failing test in calc.py"):
        agent = self._agent(logs_dir)
        context = _FakeContext()
        outcome = agent.run(instruction, env, context)
        return agent, context, outcome

    def test_status_done_does_not_escalate(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = pathlib.Path(tmp) / "logs"
            env = _FakeEscalationEnv(
                {"phase1-local": _phase_meta("done", cost=0.0)}
            )
            _, context, outcome = self._run(env, logs_dir)

            self.assertFalse(outcome["escalated"])
            self.assertIsNone(outcome["escalation_reason"])
            self.assertEqual(outcome["final_phase"], "local")
            self.assertEqual(outcome["cost_usd"], 0.0)
            self.assertEqual(len(outcome["phases"]), 1)
            self.assertEqual(outcome["phases"][0]["phase"], "local")
            self.assertEqual(outcome["phases"][0]["status"], "done")
            # Phase 2 must never have been invoked.
            self.assertEqual(env.phase_runs, ["phase1-local"])
            self.assertFalse(context.metadata["escalated"])
            self.assertEqual(len(context.metadata["phases"]), 1)
            # Standing Rule #7: the throwaway sandbox is still removed.
            self.assertIsNotNone(env.sandbox)
            self.assertIn(env.sandbox, env.cleanup_command or "")

    def test_blocked_phase1_escalates_in_place_with_full_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = pathlib.Path(tmp) / "logs"
            instruction = "Fix the failing test in calc.py"
            env = _FakeEscalationEnv(
                {
                    "phase1-local": _phase_meta(
                        "blocked", cost=0.0, blocker="Missing libfoo"
                    ),
                    "phase2-escalated": _phase_meta(
                        "done",
                        model="antigravity-pro",
                        turns=7,
                        input_tokens=2000,
                        output_tokens=400,
                        cache_read=0,
                        cache_creation=0,
                        cost=0.25,
                    ),
                },
                phase_exit_codes={"phase1-local": 0, "phase2-escalated": 0},
            )
            _, context, outcome = self._run(env, logs_dir, instruction)

            self.assertTrue(outcome["escalated"])
            self.assertEqual(outcome["escalation_reason"], "blocked")
            self.assertEqual(outcome["final_phase"], "escalated")
            self.assertEqual(len(outcome["phases"]), 2)
            self.assertEqual([p["phase"] for p in outcome["phases"]], ["local", "escalated"])
            # Turns/tokens/cost are combined across both phases.
            self.assertEqual(outcome["turns"], 5 + 7)
            self.assertEqual(outcome["input_tokens"], 1000 + 2000)
            self.assertEqual(outcome["output_tokens"], 200 + 400)
            self.assertEqual(outcome["cost_usd"], 0.25)
            # The same container ran Phase 2 (no fresh sandbox).
            self.assertEqual(env.phase_runs, ["phase1-local", "phase2-escalated"])

            # The handoff brief carries the blocker, the snapshot and the task.
            briefs = [c for _, _, c in env.uploaded if "Continuation brief" in c]
            self.assertEqual(len(briefs), 1)
            brief = briefs[0]
            self.assertIn("Missing libfoo", brief)
            self.assertIn("?? calc.py", brief)
            self.assertIn(instruction, brief)

            # Phase 2 runs against CCR with the dummy in-container key.
            phase2_script = env.script_for("phase2-escalated")
            self.assertIn("export HOWL_DIRECT_ANTHROPIC=1", phase2_script)
            self.assertIn(f"export ANTHROPIC_BASE_URL={self.CCR_URL}", phase2_script)
            # The key in the container is a dummy: the relay injects the real
            # token host-side, so no secret ever reaches the container.
            self.assertIn("export ANTHROPIC_API_KEY=howl-direct-local", phase2_script)
            self.assertNotIn("secret-host-token", phase2_script)

            self.assertTrue(context.metadata["escalated"])
            self.assertEqual(context.metadata["escalation_reason"], "blocked")
            self.assertEqual(len(context.metadata["phases"]), 2)

            phase_log = logs_dir / "howl_phases.json"
            self.assertTrue(phase_log.is_file(), "expected howl_phases.json")
            payload = json.loads(phase_log.read_text(encoding="utf-8"))
            self.assertTrue(payload["escalated"])
            self.assertEqual(payload["escalation_reason"], "blocked")
            self.assertEqual(len(payload["phases"]), 2)
            self.assertEqual(payload["combined"]["cost_usd"], 0.25)

            # Standing Rule #7 holds even though Phase 2 ran.
            self.assertIn(env.sandbox, env.cleanup_command or "")

    def test_partial_failed_and_timeout_all_escalate_with_matching_reason(self):
        cases = [
            ("partial", _phase_meta("partial"), 0, "partial"),
            ("failed", _phase_meta("failed"), 1, "failed"),
            # A local-phase timeout (SIGTERM/timeout(1)) wins over meta.status.
            ("timeout", _phase_meta("done"), 124, "timeout"),
        ]
        for label, phase1_meta, exit_code, expected_reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    env = _FakeEscalationEnv(
                        {
                            "phase1-local": phase1_meta,
                            "phase2-escalated": _phase_meta(
                                "done", model="antigravity-pro", cost=0.5
                            ),
                        },
                        phase_exit_codes={
                            "phase1-local": exit_code,
                            "phase2-escalated": 0,
                        },
                    )
                    _, _, outcome = self._run(env, pathlib.Path(tmp) / "logs")

                    self.assertTrue(outcome["escalated"], label)
                    self.assertEqual(outcome["escalation_reason"], expected_reason)
                    self.assertEqual(outcome["final_phase"], "escalated")
                    self.assertEqual(len(outcome["phases"]), 2)
                    self.assertEqual(
                        env.phase_runs, ["phase1-local", "phase2-escalated"]
                    )
                    self.assertIn(env.sandbox, env.cleanup_command or "")


# ---------------------------------------------------------------------------
# 10. Exact OpenRouter cost reconciliation from CCR's usage.sqlite
# ---------------------------------------------------------------------------

_USAGE_EVENTS_SCHEMA = """
CREATE TABLE usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    model TEXT,
    provider TEXT,
    status_code INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    cost_usd REAL
)
"""


def _make_usage_db(path: pathlib.Path, rows) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(_USAGE_EVENTS_SCHEMA)
        connection.executemany(
            "INSERT INTO usage_events (created_at, model, provider, status_code,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
            " cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()


class TestCcrOpenRouterCostReconciliation(unittest.TestCase):
    """CCR's log is the source of truth for the OpenRouter spend."""

    GEMINI = "google/gemini-4-neon"
    # One row bills its own cost; the other falls back to ($3.00 in / $0.15
    # cache-read / $15.00 out per million).
    EXPLICIT_COST = 0.1234
    FALLBACK_TOKENS = (1_000_000, 100_000, 200_000)
    FALLBACK_COST = 3.93  # 0.8M*3.00 + 0.2M*0.15 + 0.1M*15.00, all / 1e6

    def _rows(self, cost_for_second=None):
        input_tokens, output_tokens, cache_read = self.FALLBACK_TOKENS
        return [
            # id 1 - Basalt, not OpenRouter: ignored.
            ("2026-12-19T10:00:00Z", "basalt/qwen4-35b-a3b", "basalt", 200, 10, 5, 0, 0, 0.0),
            # id 2 - OpenRouter but a 500: ignored.
            ("2026-12-19T10:00:01Z", self.GEMINI, "openrouter", 500, 10, 5, 0, 0, 9.99),
            # id 3 - OpenRouter 2xx with its own cost: billed verbatim.
            (
                "2026-12-19T10:00:02Z",
                self.GEMINI,
                "openrouter",
                200,
                111,
                22,
                3,
                4,
                self.EXPLICIT_COST,
            ),
            # id 4 - OpenRouter 2xx with no cost: priced from the fallback table.
            (
                "2026-12-19T10:00:03Z",
                self.GEMINI,
                "openrouter",
                200,
                input_tokens,
                output_tokens,
                cache_read,
                0,
                cost_for_second,
            ),
        ]

    def test_watermark_is_the_max_row_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "usage.sqlite"
            _make_usage_db(db, self._rows())
            self.assertEqual(HARBOR.get_ccr_usage_watermark(db), 4)
            # A missing DB degrades to 0 rather than raising.
            self.assertEqual(
                HARBOR.get_ccr_usage_watermark(pathlib.Path(tmp) / "nope.sqlite"), 0
            )

    def test_reconcile_sums_only_valid_openrouter_rows_after_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "usage.sqlite"
            _make_usage_db(db, self._rows())

            result = HARBOR.reconcile_ccr_openrouter_costs(db, since_id=0)
            self.assertTrue(result["ok"], result["error"])
            self.assertEqual(result["requests"], 2)
            self.assertEqual(result["max_id"], 4)
            self.assertAlmostEqual(
                result["total_cost_usd"],
                self.EXPLICIT_COST + self.FALLBACK_COST,
                places=6,
            )

            by_id = {event["id"]: event for event in result["events"]}
            self.assertEqual(set(by_id), {3, 4})
            self.assertFalse(by_id[3]["cost_estimated"])
            self.assertEqual(by_id[3]["cost_usd"], self.EXPLICIT_COST)
            self.assertTrue(by_id[4]["cost_estimated"])
            self.assertAlmostEqual(by_id[4]["cost_usd"], self.FALLBACK_COST, places=6)

            # The watermark really gates the window: id 2 and below is excluded.
            gated = HARBOR.reconcile_ccr_openrouter_costs(db, since_id=2)
            self.assertEqual(gated["requests"], 2)
            self.assertAlmostEqual(
                gated["total_cost_usd"],
                self.EXPLICIT_COST + self.FALLBACK_COST,
                places=6,
            )
            # Nothing new after id 4.
            empty = HARBOR.reconcile_ccr_openrouter_costs(db, since_id=4)
            self.assertEqual(empty["requests"], 0)
            self.assertEqual(empty["total_cost_usd"], 0.0)

    def test_attribution_splits_overlapping_windows_proportionally(self):
        trials = [
            {
                "task_name": "terminal-bench/task-a",
                "escalated": True,
                "escalation_started_at_utc": "2026-12-19T10:00:00Z",
                "escalation_finished_at_utc": "2026-12-19T10:10:00Z",
                "escalation_tokens": 300,
            },
            {
                "task_name": "terminal-bench/task-b",
                "escalated": True,
                "escalation_started_at_utc": "2026-12-19T10:05:00Z",
                "escalation_finished_at_utc": "2026-12-19T10:15:00Z",
                "escalation_tokens": 100,
            },
        ]
        events = [
            # Inside both windows -> split 300:100.
            {"timestamp": "2026-12-19T10:07:00Z", "cost_usd": 4.0},
            # Outside every window -> dropped.
            {"timestamp": "2026-12-19T11:30:00Z", "cost_usd": 99.0},
        ]
        attributed = HARBOR.attribute_trial_costs(trials, events)
        self.assertEqual(set(attributed), {"terminal-bench/task-a", "terminal-bench/task-b"})
        self.assertAlmostEqual(attributed["terminal-bench/task-a"], 3.0, places=6)
        self.assertAlmostEqual(attributed["terminal-bench/task-b"], 1.0, places=6)
        # The attributed shares always add back up to the reconciled total.
        self.assertAlmostEqual(sum(attributed.values()), 4.0, places=6)

    def test_attribution_matches_the_reconciled_total_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "usage.sqlite"
            _make_usage_db(db, self._rows())
            reconciled = HARBOR.reconcile_ccr_openrouter_costs(db, since_id=0)

            trials = [
                {
                    "task_name": "terminal-bench/task-a",
                    "escalated": True,
                    "escalation_started_at_utc": "2026-12-19T09:59:00Z",
                    "escalation_finished_at_utc": "2026-12-19T10:00:10Z",
                    "escalation_tokens": 250,
                },
                {
                    "task_name": "terminal-bench/task-b",
                    "escalated": True,
                    "escalation_started_at_utc": "2026-12-19T10:00:00Z",
                    "escalation_finished_at_utc": "2026-12-19T10:01:00Z",
                    "escalation_tokens": 750,
                },
                # A non-escalated trial never receives a share.
                {"task_name": "terminal-bench/task-c", "escalated": False},
            ]
            attributed = HARBOR.attribute_trial_costs(trials, reconciled["events"])
            self.assertNotIn("terminal-bench/task-c", attributed)
            self.assertAlmostEqual(
                sum(attributed.values()), reconciled["total_cost_usd"], places=6
            )
            # 250:750 = 1:3 over the shared events.
            self.assertAlmostEqual(
                attributed["terminal-bench/task-a"] * 3,
                attributed["terminal-bench/task-b"],
                places=6,
            )


# ---------------------------------------------------------------------------
# 11. Resumable ``--full`` suite runner (checkpointing + relay + PYTHONPATH)
# ---------------------------------------------------------------------------


class _FakeRelay:
    """Records relay lifecycle without binding a real socket."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.basalt_docker_url = "http://host.docker.internal:18085"
        self.ccr_docker_url = "http://host.docker.internal:13456"
        self.basalt_requests = 0
        self.ccr_requests = 0
        self.basalt_port = 18085
        self.ccr_port = 13456
        _FakeRelay.instances.append(self)

    instances: list["_FakeRelay"] = []

    def start(self):
        self.started = True
        return self

    def stop(self):
        self.stopped = True

    @property
    def running(self):
        return self.started and not self.stopped


class _FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestResumableHarborSuiteRunner(unittest.TestCase):
    DATASET = "frontier-harness-eval/frontier-harness-eval"
    DONE_TASK = "terminal-bench/fix-code-vulnerability"
    TASK_TWO = "terminal-bench/wal-recovery-ordering"
    TASK_THREE = "terminal-bench/mvcc-lsm-compaction"

    def setUp(self):
        _FakeRelay.instances = []

    def _seed_checkpoint(self, jobs_dir):
        checkpoint = {
            "completed_tasks": {
                self.DONE_TASK: {
                    "passed": True,
                    "reward": 1.0,
                    "escalated": False,
                    "cost_usd": 0.0,
                    "finished_at_utc": "2026-12-19T09:00:00Z",
                }
            },
            "batches": [],
        }
        (jobs_dir / "checkpoint.json").write_text(
            json.dumps(checkpoint, indent=2, sort_keys=True), encoding="utf-8", newline="\n"
        )

    def _write_trial_results(self, jobs_dir, task_names):
        for index, task_name in enumerate(task_names):
            trial_dir = jobs_dir / f"trial-{index}-{task_name.split('/')[-1]}"
            trial_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "task_name": task_name,
                # Harbor 0.30.0 nests the reward under verifier_result.rewards.
                "verifier_result": {"rewards": {"reward": 1.0}},
                "duration_s": 1.5,
                "agent_duration_s": 2.5,
            }
            (trial_dir / "result.json").write_text(
                json.dumps(payload), encoding="utf-8", newline="\n"
            )

    def test_skips_completed_tasks_and_checkpoints_new_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = pathlib.Path(tmp) / "jobs"
            jobs_dir.mkdir()
            self._seed_checkpoint(jobs_dir)
            db = pathlib.Path(tmp) / "usage.sqlite"
            _make_usage_db(db, [])

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append({"cmd": list(cmd), "env": dict(kwargs.get("env") or {})})
                # Harbor would have written the trials by now.
                self._write_trial_results(jobs_dir, [self.TASK_TWO, self.TASK_THREE])
                return _FakeCompleted(0, "ok\n", "")

            with mock.patch.object(HARBOR, "ManagedHostRelay", _FakeRelay), mock.patch.object(
                HARBOR.subprocess, "run", side_effect=fake_run
            ):
                summary = HARBOR.run_resumable_harbor_suite(
                    dataset=self.DATASET,
                    task_ids=[self.DONE_TASK, self.TASK_TWO, self.TASK_THREE],
                    jobs_dir=jobs_dir,
                    batch_size=2,
                    harbor_bin="harbor",
                    ccr_usage_db=db,
                )

            # The already-passing task was skipped, the rest ran.
            self.assertEqual(summary["skipped_tasks"], [self.DONE_TASK])
            self.assertEqual(summary["pending_tasks"], [self.TASK_TWO, self.TASK_THREE])
            self.assertEqual(len(calls), 1)
            cmd = calls[0]["cmd"]
            self.assertNotIn(self.DONE_TASK, cmd)
            self.assertIn(self.TASK_TWO, cmd)
            self.assertIn(self.TASK_THREE, cmd)
            self.assertEqual(cmd.count("--include-task-name"), 2)

            # The subprocess carries the repo root on PYTHONPATH so Harbor can
            # import this adapter module.
            repo_root = str(pathlib.Path(HARBOR.__file__).resolve().parents[2])
            self.assertTrue(
                calls[0]["env"]["PYTHONPATH"].startswith(repo_root),
                calls[0]["env"]["PYTHONPATH"],
            )

            # The relay wrapped the batch and was always torn down.
            self.assertEqual(len(_FakeRelay.instances), 1)
            self.assertTrue(_FakeRelay.instances[0].started)
            self.assertTrue(_FakeRelay.instances[0].stopped)

            # Both trials were checkpointed as passing, from the reward.
            checkpoint = json.loads(
                (jobs_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            completed = checkpoint["completed_tasks"]
            self.assertIn(self.DONE_TASK, completed)
            for task_id in (self.TASK_TWO, self.TASK_THREE):
                self.assertTrue(completed[task_id]["passed"], task_id)
                self.assertEqual(completed[task_id]["reward"], 1.0)
                self.assertFalse(completed[task_id]["escalated"])
                self.assertEqual(completed[task_id]["cost_usd"], 0.0)
            self.assertEqual(len(checkpoint["batches"]), 1)
            self.assertEqual(
                checkpoint["batches"][0]["tasks"], [self.TASK_TWO, self.TASK_THREE]
            )

            # Re-running immediately skips every task and runs nothing.
            with mock.patch.object(HARBOR, "ManagedHostRelay", _FakeRelay), mock.patch.object(
                HARBOR.subprocess, "run", side_effect=AssertionError("must not run")
            ):
                second = HARBOR.run_resumable_harbor_suite(
                    dataset=self.DATASET,
                    task_ids=[self.DONE_TASK, self.TASK_TWO, self.TASK_THREE],
                    jobs_dir=jobs_dir,
                    batch_size=2,
                    harbor_bin="harbor",
                    ccr_usage_db=db,
                )
            self.assertEqual(
                second["skipped_tasks"],
                [self.DONE_TASK, self.TASK_TWO, self.TASK_THREE],
            )
            self.assertEqual(second["pending_tasks"], [])
            self.assertEqual(second["message"], "every requested task is already complete")

    def test_parse_harbor_job_trials_skips_top_level_job_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = pathlib.Path(tmp) / "2026-12-19__20-11-55"
            job_dir.mkdir()
            # Top-level Harbor job summary result.json (not a trial).
            (job_dir / "result.json").write_text(
                json.dumps({"stats": {"n_trials": 2}, "n_total_trials": 2}),
                encoding="utf-8",
                newline="\n",
            )
            self._write_trial_results(job_dir, [self.TASK_TWO, self.TASK_THREE])

            trials = HARBOR.parse_harbor_job_trials(job_dir)
            self.assertEqual(
                [t["task_name"] for t in trials], [self.TASK_TWO, self.TASK_THREE]
            )

    def test_reconcile_model_filter_excludes_concurrent_other_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "usage.sqlite"
            _make_usage_db(
                db,
                [
                    ("2026-12-20T04:18:15Z", "google/gemini-4-neon", "OpenRouter", 200, 1000, 200, 0, 0, 1.25),
                    ("2026-12-20T04:18:20Z", "deepseek/deepseek-v4.1-flash", "OpenRouter", 200, 1000, 200, 0, 0, 0.44),
                    ("2026-12-20T04:18:25Z", "z-ai/glm-5.3-flash", "OpenRouter", 200, 1000, 200, 0, 0, 0.05),
                ],
            )
            filtered = HARBOR.reconcile_ccr_openrouter_costs(
                db,
                since_id=0,
                model_filter=HARBOR._openrouter_model_filter("antigravity-pro"),
            )
            self.assertTrue(filtered["ok"])
            self.assertEqual(filtered["requests"], 1)
            self.assertAlmostEqual(filtered["total_cost_usd"], 1.25, places=6)

    def test_escalation_prompt_uses_phase1_record_model_and_turns(self):
        phase1_record = {
            "phase": "local",
            "model": "local-basalt",
            "status": "timeout",
            "turns": 13,
            "duration_s": 300.3,
            "blocker_summary": "timed out mid-fix",
        }
        prompt = HARBOR._build_escalation_prompt(
            "Fix the bug", phase1_record, "tail output", "/app\nM foo.py"
        )
        self.assertIn("Phase 1 model: local-basalt", prompt)
        self.assertIn("Phase 1 turns: 13", prompt)
        self.assertIn("Phase 1 blocker summary: timed out mid-fix", prompt)

    def test_headroom_cap_leaves_30s_before_outer_trial_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = pathlib.Path(tmp) / "jobs"
            jobs_dir.mkdir()
            db = pathlib.Path(tmp) / "usage.sqlite"
            _make_usage_db(db, [])
            seen_cmds = []

            def fake_run(cmd, **kwargs):
                seen_cmds.append(list(cmd))
                self._write_trial_results(jobs_dir, [self.TASK_TWO])
                return _FakeCompleted(0, "ok\n", "")

            with mock.patch.object(HARBOR, "ManagedHostRelay", _FakeRelay), mock.patch.object(
                HARBOR.subprocess, "run", side_effect=fake_run
            ):
                HARBOR.run_resumable_harbor_suite(
                    dataset=self.DATASET,
                    task_ids=[self.TASK_TWO],
                    jobs_dir=jobs_dir,
                    local_timeout_s=300,
                    escalate_timeout_s=600,
                    max_timeout_sec=900,
                    harbor_bin="harbor",
                    ccr_usage_db=db,
                )

            self.assertEqual(len(seen_cmds), 1)
            self.assertIn("HOWL_ESCALATE_TIMEOUT_S=570", seen_cmds[0])

    def test_async_cancellation_mid_phase2_flushes_howl_phases_and_stops_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = pathlib.Path(tmp) / "agent"
            logs_dir.mkdir()

            class _FakeAsyncEnv:
                def __init__(self):
                    self.uploads = []
                    self.execs = []

                async def exec(self, command, **kwargs):
                    self.execs.append(command)
                    return _FakeCompleted(0, "", "")

                async def upload_file(self, src, dst):
                    self.uploads.append((src, dst))

            agent = HARBOR.HowlHarborAgent(
                logs_dir=logs_dir,
                model_name="local-basalt",
                escalate_model="antigravity-pro",
                enable_escalation=True,
                local_timeout_s=300,
                escalate_timeout_s=570,
            )
            agent._bootstrap = {"ok": True}

            async def fake_phase1(*args, **kwargs):
                return {
                    "status": "timeout",
                    "exit_code": 124,
                    "duration_s": 300.2,
                    "telemetry": {
                        "turns": 9,
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "cost_usd": 0.0,
                        "resolved_model": "basalt/qwen4-35b-a3b",
                    },
                    "cache_tokens": 500,
                    "meta": {"status": "timeout"},
                    "blocker_summary": "local phase timed out",
                    "stdout": "phase1 tail",
                    "stderr": "",
                    "started_at_utc": "2026-12-20T04:11:55Z",
                    "finished_at_utc": "2026-12-20T04:16:55Z",
                }

            async def fake_escalate(*args, **kwargs):
                raise asyncio.CancelledError()

            env = _FakeAsyncEnv()
            context = types.SimpleNamespace(metadata={})
            _FakeRelay.instances.clear()

            async def _drive():
                with mock.patch.object(
                    HARBOR, "ManagedHostRelay", _FakeRelay
                ), mock.patch.object(
                    agent, "_should_manage_relay", return_value=True
                ), mock.patch.object(
                    agent, "_run_phase_async", side_effect=fake_phase1
                ), mock.patch.object(
                    agent, "_escalate_async", side_effect=fake_escalate
                ):
                    await agent._run_in_container_async("Solve it", env, context)

            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(_drive())

            # Relay was stopped even under CancelledError.
            self.assertEqual(len(_FakeRelay.instances), 1)
            self.assertTrue(_FakeRelay.instances[0].stopped)

            # Both Phase 1 and interrupted Phase 2 were flushed to howl_phases.json.
            phase_log = logs_dir / "howl_phases.json"
            self.assertTrue(phase_log.is_file())
            payload = json.loads(phase_log.read_text(encoding="utf-8"))
            self.assertTrue(payload["escalated"])
            self.assertEqual(len(payload["phases"]), 2)
            self.assertEqual(payload["phases"][0]["phase"], "local")
            self.assertEqual(payload["phases"][0]["turns"], 9)
            self.assertEqual(payload["phases"][1]["phase"], "escalated")
            self.assertEqual(payload["phases"][1]["status"], "timeout")
            self.assertIn("cancelled", payload["phases"][1]["blocker_summary"])


if __name__ == "__main__":
    unittest.main()
