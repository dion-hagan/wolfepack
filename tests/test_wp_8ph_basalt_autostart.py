"""Hermetic unit tests for local Basalt boot auto-verify & auto-start (wp-8ph).

Covers:
1. ``scripts/start-basalt.ps1 -DryRun -SkipPreflight`` resolution of
   ``WOLFEPACK_BASALT_CONFIG``, explicit ``-ConfigPath`` override, and
   single-model fallback (skipped cleanly when PowerShell is unavailable).
2. ``engine_swap.is_auto_start_local_engine_enabled`` env/config/default matrix.
3. ``engine_swap._default_check_basalt_autostart_preflight`` for every failure
   code and both passing modes (router config + single-model file).
4. ``EngineSwapOrchestrator.ensure_local_basalt_started_on_boot`` and
   ``start_boot_autostart_async`` state transitions, sandbox gate, demo mode,
   configured mode guard, notifications, and ``get_status`` reporting.
5. ``fleet_planner.build_fleet_snapshot`` surfacing autostart diagnostics on
   ``local_engine`` and cache-signature invalidation when status changes.

ZERO live Basalt, Docker, vLLM, or GPU processes are ever spawned.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import engine_swap  # noqa: E402
import fleet_planner  # noqa: E402


def _find_powershell() -> str | None:
    return shutil.which("powershell.exe") or shutil.which("pwsh")


class TestStartBasaltPs1ConfigEnv(unittest.TestCase):
    def setUp(self) -> None:
        self._ps = _find_powershell()
        if not self._ps:
            self.skipTest("PowerShell not available on PATH")
        self._script = ROOT / "scripts" / "start-basalt.ps1"

    def _run_dry(
        self, extra_args: list[str] | None = None, env_overrides: dict[str, str | None] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.pop("WOLFEPACK_BASALT_CONFIG", None)
        if env_overrides:
            for k, v in env_overrides.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        cmd = [
            self._ps,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self._script),
            "-DryRun",
            "-SkipPreflight",
            *(extra_args or []),
        ]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=15.0, env=env, check=False)

    def test_single_model_fallback_when_config_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_dry(env_overrides={"WOLFEPACK_MODELS_DIR": tmp})
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            expected_model = os.path.join(tmp, "Qwen4-35B-A3B-NVFP4.basalt")
            self.assertIn(expected_model, proc.stdout)
            self.assertNotIn("--config", proc.stdout)

    def test_env_var_config_used_when_flag_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "router.json")
            proc = self._run_dry(env_overrides={"WOLFEPACK_BASALT_CONFIG": cfg})
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            self.assertIn(f"--config {cfg}", proc.stdout)
            self.assertNotIn("--alias", proc.stdout)

    def test_explicit_config_flag_overrides_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_cfg = os.path.join(tmp, "env-router.json")
            explicit_cfg = os.path.join(tmp, "explicit-router.json")
            proc = self._run_dry(
                extra_args=["-ConfigPath", explicit_cfg],
                env_overrides={"WOLFEPACK_BASALT_CONFIG": env_cfg},
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            self.assertIn(f"--config {explicit_cfg}", proc.stdout)
            self.assertNotIn(env_cfg, proc.stdout)


class TestAutoStartEnabledFlag(unittest.TestCase):
    def test_defaults_true(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(engine_swap.is_auto_start_local_engine_enabled(None))
            self.assertTrue(engine_swap.is_auto_start_local_engine_enabled({}))
            self.assertTrue(
                engine_swap.is_auto_start_local_engine_enabled({"auto_start_local_engine": None})
            )

    def test_config_values(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            for val in (False, "0", "false", "no", "off", " FALSE "):
                self.assertFalse(
                    engine_swap.is_auto_start_local_engine_enabled({"auto_start_local_engine": val}),
                    msg=f"expected False for {val!r}",
                )
            for val in (True, "1", "true", "yes", "on", " ON "):
                self.assertTrue(
                    engine_swap.is_auto_start_local_engine_enabled({"auto_start_local_engine": val}),
                    msg=f"expected True for {val!r}",
                )

    def test_env_overrides_config(self) -> None:
        with mock.patch.dict(os.environ, {"WOLFEPACK_AUTO_START_LOCAL_ENGINE": "0"}, clear=True):
            self.assertFalse(
                engine_swap.is_auto_start_local_engine_enabled({"auto_start_local_engine": True})
            )
        with mock.patch.dict(os.environ, {"WOLFEPACK_AUTO_START_LOCAL_ENGINE": "yes"}, clear=True):
            self.assertTrue(
                engine_swap.is_auto_start_local_engine_enabled({"auto_start_local_engine": False})
            )


class TestBasaltAutostartPreflight(unittest.TestCase):
    def _make_fixtures(self, root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]:
        script = root / "start-basalt.ps1"
        script.write_text("# stub\n", encoding="utf-8")
        bin_name = "basalt.exe" if os.name == "nt" else "basalt"
        binary = root / bin_name
        binary.write_bytes(b"stub")
        cfg = root / "router.json"
        cfg.write_text("{}\n", encoding="utf-8")
        models_dir = root / "models"
        models_dir.mkdir()
        model = models_dir / "Qwen4-35B-A3B-NVFP4.basalt"
        model.write_bytes(b"stub")
        return script, binary, cfg, model

    def test_script_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / "missing.ps1"
            ok, code, msg, _ = engine_swap._default_check_basalt_autostart_preflight(missing)
            self.assertFalse(ok)
            self.assertEqual(code, "start_script_missing")
            self.assertIn("missing.ps1", msg)

    def test_binary_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, _, cfg, _ = self._make_fixtures(root)
            missing_bin = root / "no-such-basalt"
            env = {
                "WOLFEPACK_BASALT_BIN": str(missing_bin),
                "WOLFEPACK_BASALT_CONFIG": str(cfg),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, details = engine_swap._default_check_basalt_autostart_preflight(
                    script, query_vram=lambda: (30.0, 32.0, "ok")
                )
            self.assertFalse(ok)
            self.assertEqual(code, "binary_missing")
            self.assertIn(str(missing_bin), msg)
            self.assertEqual(details["binary_path"], str(missing_bin))

    def test_config_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, binary, _, _ = self._make_fixtures(root)
            missing_cfg = root / "missing-router.json"
            env = {
                "WOLFEPACK_BASALT_BIN": str(binary),
                "WOLFEPACK_BASALT_CONFIG": str(missing_cfg),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, details = engine_swap._default_check_basalt_autostart_preflight(
                    script, query_vram=lambda: (30.0, 32.0, "ok")
                )
            self.assertFalse(ok)
            self.assertEqual(code, "config_missing")
            self.assertIn("missing-router.json", msg)
            self.assertEqual(details["config_path"], str(missing_cfg))

    def test_model_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, binary, _, _ = self._make_fixtures(root)
            empty_models = root / "empty-models"
            empty_models.mkdir()
            env = {
                "WOLFEPACK_BASALT_BIN": str(binary),
                "WOLFEPACK_MODELS_DIR": str(empty_models),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, details = engine_swap._default_check_basalt_autostart_preflight(
                    script, query_vram=lambda: (30.0, 32.0, "ok")
                )
            self.assertFalse(ok)
            self.assertEqual(code, "model_missing")
            self.assertIn("Qwen4-35B-A3B-NVFP4.basalt", msg)
            self.assertTrue(details["model_path"].endswith("Qwen4-35B-A3B-NVFP4.basalt"))

    def test_vram_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, binary, cfg, _ = self._make_fixtures(root)
            env = {
                "WOLFEPACK_BASALT_BIN": str(binary),
                "WOLFEPACK_BASALT_CONFIG": str(cfg),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, _ = engine_swap._default_check_basalt_autostart_preflight(
                    script, query_vram=lambda: (None, None, "nvidia-smi not found")
                )
            self.assertFalse(ok)
            self.assertEqual(code, "vram_unavailable")
            self.assertIn("nvidia-smi not found", msg)

    def test_insufficient_vram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, binary, cfg, _ = self._make_fixtures(root)
            env = {
                "WOLFEPACK_BASALT_BIN": str(binary),
                "WOLFEPACK_BASALT_CONFIG": str(cfg),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, _ = engine_swap._default_check_basalt_autostart_preflight(
                    script,
                    query_vram=lambda: (12.5, 32.0, "ok"),
                    min_free_vram_gib=26.0,
                )
            self.assertFalse(ok)
            self.assertEqual(code, "insufficient_vram")
            self.assertIn("12.5 GiB", msg)
            self.assertIn("26.0 GiB", msg)

    def test_pass_router_config_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, binary, cfg, _ = self._make_fixtures(root)
            env = {
                "WOLFEPACK_BASALT_BIN": str(binary),
                "WOLFEPACK_BASALT_CONFIG": str(cfg),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, details = engine_swap._default_check_basalt_autostart_preflight(
                    script, query_vram=lambda: (30.0, 32.0, "ok")
                )
            self.assertTrue(ok, msg=msg)
            self.assertEqual(code, "ok")
            self.assertEqual(details["config_path"], str(cfg))
            self.assertEqual(details["binary_path"], str(binary))

    def test_pass_single_model_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script, binary, _, model = self._make_fixtures(root)
            env = {
                "WOLFEPACK_BASALT_BIN": str(binary),
                "WOLFEPACK_MODELS_DIR": str(model.parent),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                ok, code, msg, details = engine_swap._default_check_basalt_autostart_preflight(
                    script, query_vram=lambda: (29.5, 32.0, "ok")
                )
            self.assertTrue(ok, msg=msg)
            self.assertEqual(code, "ok")
            self.assertEqual(details["model_path"], str(model))


class TestEngineSwapBootAutostart(unittest.TestCase):
    def _build_orch(
        self,
        tmp: str,
        *,
        initial_mode: str = engine_swap.MODE_QUALITY,
        adapters: dict[str, object] | None = None,
    ) -> engine_swap.EngineSwapOrchestrator:
        root = pathlib.Path(tmp)
        runs_dir = root / "runs"
        runs_dir.mkdir(exist_ok=True)
        state_path = root / "engine-mode-state.json"
        audit_path = root / "fleet-audit.jsonl"
        state_path.write_text(
            json.dumps({"state": initial_mode, "mode": initial_mode, "previous_mode": initial_mode}),
            encoding="utf-8",
        )
        base_adapters: dict[str, object] = {
            "now_fn": lambda: 1700000000.0,
            "inspect_active_local_pups": lambda _r: {"total_active": 0, "active_slots": []},
            "probe_models_url": lambda _url, _m: (False, 0, "connection refused"),
            "check_basalt_autostart_preflight": lambda _p: (True, "ok", "preflight ok", {"check": "pass"}),
            "start_basalt": lambda _p: (True, "launched start-basalt.ps1"),
            "query_free_vram_gib": lambda: (30.0, 32.0, "ok"),
            "check_docker_online": lambda: (True, "ok"),
        }
        if adapters:
            base_adapters.update(adapters)
        return engine_swap.EngineSwapOrchestrator(
            repo_root=root,
            runs_dir=runs_dir,
            state_path=state_path,
            audit_path=audit_path,
            adapters=base_adapters,
        )

    def test_already_online_skips_spawn(self) -> None:
        starts: list[pathlib.Path] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "probe_models_url": lambda _u, _m: (True, 200, "200 OK"),
                    "start_basalt": lambda p: (starts.append(p) or (True, "launched")),
                },
            )
            res = orch.ensure_local_basalt_started_on_boot(respect_sandbox_gate=False)
            self.assertEqual(res["autostart_status"], "already_online")
            self.assertIsNone(res["autostart_error"])
            self.assertEqual(starts, [])

    def test_offline_preflight_pass_starts_once_and_notifies(self) -> None:
        starts: list[pathlib.Path] = []
        notified: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "start_basalt": lambda p: (starts.append(p) or (True, "launched start-basalt.ps1")),
                    "on_mode_changed": lambda m: notified.append(m),
                },
            )
            res = orch.ensure_local_basalt_started_on_boot(respect_sandbox_gate=False)
            self.assertEqual(res["autostart_status"], "started")
            self.assertIsNone(res["autostart_error"])
            self.assertIsNone(res["autostart_error_code"])
            self.assertEqual(len(starts), 1)
            self.assertEqual(notified, [engine_swap.MODE_QUALITY])

            status = orch.get_status(probe_live=False)
            self.assertEqual(status["autostart_status"], "started")
            self.assertIsNone(status["autostart_error"])
            self.assertIsNotNone(status["autostart_checked_at"])

    def test_offline_preflight_fail_records_diagnostic_without_spawn(self) -> None:
        starts: list[pathlib.Path] = []
        notified: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "check_basalt_autostart_preflight": lambda _p: (
                        False,
                        "binary_missing",
                        "Basalt binary not found",
                        {"binary_path": "/missing/basalt"},
                    ),
                    "start_basalt": lambda p: (starts.append(p) or (True, "launched")),
                    "on_mode_changed": lambda m: notified.append(m),
                },
            )
            res = orch.ensure_local_basalt_started_on_boot(respect_sandbox_gate=False)
            self.assertEqual(res["autostart_status"], "preflight_failed")
            self.assertEqual(res["autostart_error_code"], "binary_missing")
            self.assertEqual(res["autostart_error"], "Basalt binary not found")
            self.assertEqual(starts, [])
            self.assertEqual(notified, [engine_swap.MODE_QUALITY])

            status = orch.get_status(probe_live=False)
            self.assertEqual(status["autostart_status"], "preflight_failed")
            self.assertEqual(status["autostart_error_code"], "binary_missing")
            self.assertEqual(status["autostart_error"], "Basalt binary not found")

    def test_offline_launch_failure_records_start_failed(self) -> None:
        notified: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "start_basalt": lambda _p: (False, "spawn denied"),
                    "on_mode_changed": lambda m: notified.append(m),
                },
            )
            res = orch.ensure_local_basalt_started_on_boot(respect_sandbox_gate=False)
            self.assertEqual(res["autostart_status"], "start_failed")
            self.assertEqual(res["autostart_error_code"], "launch_failed")
            self.assertEqual(res["autostart_error"], "spawn denied")
            self.assertEqual(notified, [engine_swap.MODE_QUALITY])

    def test_disabled_skips_probes_and_spawn(self) -> None:
        probes: list[str] = []
        starts: list[pathlib.Path] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "probe_models_url": lambda u, _m: (probes.append(u) or (False, 0, "offline")),
                    "start_basalt": lambda p: (starts.append(p) or (True, "launched")),
                },
            )
            res = orch.ensure_local_basalt_started_on_boot(
                auto_start_enabled=False, respect_sandbox_gate=False
            )
            self.assertEqual(res["autostart_status"], "disabled")
            self.assertIsNone(res["autostart_error"])
            self.assertEqual(probes, [])
            self.assertEqual(starts, [])

    def test_skipped_when_mode_is_performance(self) -> None:
        probes: list[str] = []
        starts: list[pathlib.Path] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                initial_mode=engine_swap.MODE_PERFORMANCE,
                adapters={
                    "probe_models_url": lambda u, _m: (probes.append(u) or (False, 0, "offline")),
                    "start_basalt": lambda p: (starts.append(p) or (True, "launched")),
                },
            )
            res = orch.ensure_local_basalt_started_on_boot(respect_sandbox_gate=False)
            self.assertEqual(res["autostart_status"], "skipped_mode")
            self.assertIsNone(res["autostart_error"])
            self.assertEqual(probes, [])
            self.assertEqual(starts, [])

    def test_skipped_in_sandbox_gate_no_thread(self) -> None:
        probes: list[str] = []
        starts: list[pathlib.Path] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "probe_models_url": lambda u, _m: (probes.append(u) or (False, 0, "offline")),
                    "start_basalt": lambda p: (starts.append(p) or (True, "launched")),
                },
            )
            with mock.patch.dict(os.environ, {"WOLFEPACK_TEST_NO_LIVE_ENGINE_SWAP": "1"}):
                thread = orch.start_boot_autostart_async(respect_sandbox_gate=True)
            self.assertIsNone(thread)
            self.assertEqual(orch.get_status(probe_live=False)["autostart_status"], "skipped_sandbox")
            self.assertEqual(probes, [])
            self.assertEqual(starts, [])

    def test_demo_mode_disabled_no_thread(self) -> None:
        probes: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(
                tmp,
                adapters={
                    "probe_models_url": lambda u, _m: (probes.append(u) or (False, 0, "offline")),
                },
            )
            thread = orch.start_boot_autostart_async(demo_mode=True, respect_sandbox_gate=False)
            self.assertIsNone(thread)
            st = orch.get_status(probe_live=False, demo_mode=True)
            self.assertEqual(st["autostart_status"], "disabled")
            self.assertIsNone(st["autostart_error"])
            self.assertEqual(probes, [])

    def test_async_thread_deduplicated_while_running(self) -> None:
        gate = threading.Event()
        entered = threading.Event()
        starts: list[pathlib.Path] = []

        def _slow_start(path: pathlib.Path) -> tuple[bool, str]:
            starts.append(path)
            entered.set()
            gate.wait(timeout=5.0)
            return True, "launched"

        with tempfile.TemporaryDirectory() as tmp:
            orch = self._build_orch(tmp, adapters={"start_basalt": _slow_start})
            t1 = orch.start_boot_autostart_async(respect_sandbox_gate=False)
            self.assertIsNotNone(t1)
            self.assertTrue(entered.wait(timeout=5.0))
            t2 = orch.start_boot_autostart_async(respect_sandbox_gate=False)
            self.assertIs(t1, t2)
            gate.set()
            assert t1 is not None
            t1.join(timeout=5.0)
            self.assertEqual(len(starts), 1)
            self.assertEqual(orch.get_status(probe_live=False)["autostart_status"], "started")


class TestFleetSnapshotAutostartSurface(unittest.TestCase):
    def test_build_fleet_snapshot_surfaces_autostart_fields(self) -> None:
        eng_status = {
            "mode": "quality",
            "autostart_status": "preflight_failed",
            "autostart_error": "Basalt binary not found",
            "autostart_error_code": "binary_missing",
            "autostart_checked_at": "2026-12-30T04:00:00Z",
        }
        snap = fleet_planner.build_fleet_snapshot(
            sessions=[],
            spend_guard={},
            projects={"projects": []},
            basalt_online=False,
            engine_mode="quality",
            engine_status=eng_status,
            now_epoch=1700000000.0,
        )
        local = snap["local_engine"]
        self.assertEqual(local["autostart_status"], "preflight_failed")
        self.assertEqual(local["autostart_error"], "Basalt binary not found")
        self.assertEqual(local["autostart_error_code"], "binary_missing")
        self.assertEqual(local["autostart_checked_at"], "2026-12-30T04:00:00Z")

    def test_fleet_planner_cache_key_tracks_autostart_status(self) -> None:
        cur_status = {
            "mode": "quality",
            "autostart_status": "idle",
            "autostart_error": None,
            "autostart_error_code": None,
            "autostart_checked_at": None,
        }
        svc = fleet_planner.FleetPlannerService(
            adapters={
                "list_sessions": lambda: [],
                "compute_spend_guard": lambda: {},
                "load_projects_state": lambda: {"projects": []},
                "is_basalt_online": lambda: False,
                "get_engine_mode": lambda: dict(cur_status),
            }
        )
        snap1 = svc.get_snapshot(demo_mode=False)
        self.assertEqual(snap1["local_engine"]["autostart_status"], "idle")

        cur_status.update(
            {
                "autostart_status": "preflight_failed",
                "autostart_error": "Insufficient free VRAM",
                "autostart_error_code": "insufficient_vram",
                "autostart_checked_at": "2026-12-30T04:01:00Z",
            }
        )
        snap2 = svc.get_snapshot(demo_mode=False)
        self.assertEqual(snap2["local_engine"]["autostart_status"], "preflight_failed")
        self.assertEqual(snap2["local_engine"]["autostart_error_code"], "insufficient_vram")
        self.assertEqual(snap2["local_engine"]["autostart_error"], "Insufficient free VRAM")


if __name__ == "__main__":
    unittest.main()
