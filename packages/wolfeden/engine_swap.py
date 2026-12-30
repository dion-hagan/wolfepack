#!/usr/bin/env python3
"""Graceful Basalt <-> vLLM GPU engine swap orchestrator (wp-vvg.1).

Coordinates single-GPU transitions between:
  - ``quality``     (Local Basalt on 127.0.0.1:8085 — 256k context, 2B+1R/4 cap)
  - ``performance`` (Local vLLM ``packrun-vllm`` on 127.0.0.1:8100 — 64k context,
                     5-6 concurrent Pups)

State machine:
  - ``quality`` -> ``draining_to_performance`` -> ``swapping_to_performance`` -> ``performance``
  - ``performance`` -> ``draining_to_quality`` -> ``swapping_to_quality`` -> ``quality``

Safety invariants:
  1. Preflight Docker Desktop + ``packrun-vllm`` BEFORE holding slots or stopping
     Basalt; fail fast cleanly when Docker is offline.
  2. Hold/queue new local Pup leases via ``basalt_slots.set_swap_hold`` and wait
     for in-flight local Pups to finish before stopping the active engine.
  3. Verify free VRAM >= ``min_free_vram_gib`` (default 26.0 GiB, recommended
     28.0 GiB) before starting the target engine.
  4. Poll target ``/v1/models`` until HTTP 200 OK; auto-rollback to the previous
     engine if VRAM verification, startup, or readiness fails.
  5. Always clear the ``basalt_slots`` swap hold in a ``finally`` block and record
     every swap/failure/rollback in the immutable Fleet audit log
     (``/api/fleet/audit``).

Stdlib-only; all subprocess/HTTP/VRAM/slot probes are injectable via ``adapters``
so hermetic tests never touch live Basalt or Docker/vLLM instances.
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Mapping

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import basalt_slots as _basalt_slots  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import providers as _providers  # noqa: E402

__all__ = [
    "MODE_QUALITY",
    "MODE_PERFORMANCE",
    "VALID_ENGINE_MODES",
    "STATE_QUALITY",
    "STATE_DRAINING_TO_PERFORMANCE",
    "STATE_SWAPPING_TO_PERFORMANCE",
    "STATE_PERFORMANCE",
    "STATE_DRAINING_TO_QUALITY",
    "STATE_SWAPPING_TO_QUALITY",
    "TRANSITION_STATES",
    "DEFAULT_MIN_FREE_VRAM_GIB",
    "RECOMMENDED_FREE_VRAM_GIB",
    "DEFAULT_DRAIN_TIMEOUT_S",
    "DEFAULT_VRAM_TIMEOUT_S",
    "DEFAULT_READY_TIMEOUT_S",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_VLLM_CONTAINER_NAME",
    "DEFAULT_VLLM_MODELS_URL",
    "DEFAULT_ENGINE_MODE_STATE_PATH",
    "ENGINE_PRESETS",
    "EngineSwapError",
    "EngineSwapOrchestrator",
    "default_engine_mode_state_path",
    "is_auto_start_local_engine_enabled",
    "normalize_engine_mode",
]

MODE_QUALITY = "quality"
MODE_PERFORMANCE = "performance"
VALID_ENGINE_MODES = (MODE_QUALITY, MODE_PERFORMANCE)

_MODE_ALIASES: dict[str, str] = {
    "quality": MODE_QUALITY,
    "basalt": MODE_QUALITY,
    "local-basalt": MODE_QUALITY,
    "performance": MODE_PERFORMANCE,
    "vllm": MODE_PERFORMANCE,
    "local-vllm": MODE_PERFORMANCE,
}

STATE_QUALITY = "quality"
STATE_DRAINING_TO_PERFORMANCE = "draining_to_performance"
STATE_SWAPPING_TO_PERFORMANCE = "swapping_to_performance"
STATE_PERFORMANCE = "performance"
STATE_DRAINING_TO_QUALITY = "draining_to_quality"
STATE_SWAPPING_TO_QUALITY = "swapping_to_quality"

TRANSITION_STATES = (
    STATE_DRAINING_TO_PERFORMANCE,
    STATE_SWAPPING_TO_PERFORMANCE,
    STATE_DRAINING_TO_QUALITY,
    STATE_SWAPPING_TO_QUALITY,
)

DEFAULT_MIN_FREE_VRAM_GIB = 26.0
RECOMMENDED_FREE_VRAM_GIB = 28.0
DEFAULT_DRAIN_TIMEOUT_S = 120.0
DEFAULT_VRAM_TIMEOUT_S = 30.0
DEFAULT_READY_TIMEOUT_S = 180.0
DEFAULT_POLL_INTERVAL_S = 0.5
DEFAULT_PROBE_TIMEOUT_S = 2.0

DEFAULT_VLLM_CONTAINER_NAME = "packrun-vllm"
DEFAULT_VLLM_MODELS_URL = "http://127.0.0.1:8100/v1/models"

DEFAULT_ENGINE_MODE_STATE_PATH = (
    pathlib.Path.home() / ".wolfepack" / "engine-mode-state.json"
)

ENGINE_PRESETS: dict[str, dict[str, Any]] = {
    MODE_QUALITY: {
        "mode": MODE_QUALITY,
        "engine": "local-basalt",
        "label": "Quality (Basalt)",
        "port": 8085,
        "context_window": 262144,
        "context_guardrail_tokens": None,
        "recommended_max_pups": 4,
        "preset_slots": "2B+1R",
        "max_builders": _basalt_slots.QUALITY_RECOMMENDED_BUILDERS,
        "max_reviewers": _basalt_slots.QUALITY_RECOMMENDED_REVIEWERS,
        "max_num_seqs": None,
        "spillover_strategy": "active_plan",
        "start_script": "scripts/start-basalt.ps1",
        "description": "Basalt NVFP4 on :8085 (256k context, 2B+1R / 4-slot safe cap, active plan spillover).",
    },
    MODE_PERFORMANCE: {
        "mode": MODE_PERFORMANCE,
        "engine": "local-vllm",
        "label": "Performance (vLLM)",
        "port": 8100,
        "context_window": 65536,
        "context_guardrail_tokens": _basalt_slots.DEFAULT_VLLM_CONTEXT_GUARDRAIL_TOKENS,
        "recommended_max_pups": _basalt_slots.DEFAULT_LOCAL_VLLM_MAX_CONCURRENT,
        "preset_slots": "5-6 Pups (max-num-seqs 8)",
        "max_builders": _basalt_slots.DEFAULT_LOCAL_VLLM_MAX_BUILDERS,
        "max_reviewers": _basalt_slots.DEFAULT_LOCAL_VLLM_MAX_REVIEWERS,
        "max_num_seqs": _basalt_slots.VLLM_MAX_NUM_SEQS,
        "spillover_strategy": "optional_burst",
        "start_script": "packages/packrun/start-vllm.ps1",
        "compose_file": "packages/packrun/docker-compose.vllm.yml",
        "container_name": DEFAULT_VLLM_CONTAINER_NAME,
        "description": "vLLM continuous batching on :8100 (64k context, 5-6 concurrent Pups within --max-num-seqs 8, 48k ctx safety net).",
    },
}


def default_engine_mode_state_path() -> pathlib.Path:
    """Engine mode state file path, overridable via ``WOLFEPACK_ENGINE_MODE_STATE_FILE``."""
    raw = os.environ.get("WOLFEPACK_ENGINE_MODE_STATE_FILE", "").strip()
    if raw:
        return pathlib.Path(raw)
    return DEFAULT_ENGINE_MODE_STATE_PATH


def _parse_bool_flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
    return None


def is_auto_start_local_engine_enabled(cfg: Mapping[str, Any] | None = None) -> bool:
    """Return whether WolfeDen should auto-start configured local Basalt on boot."""
    env_raw = str(os.environ.get("WOLFEPACK_AUTO_START_LOCAL_ENGINE", "") or "").strip()
    if env_raw:
        parsed_env = _parse_bool_flag(env_raw)
        if parsed_env is not None:
            return parsed_env
    if isinstance(cfg, Mapping) and cfg.get("auto_start_local_engine") is not None:
        parsed_cfg = _parse_bool_flag(cfg.get("auto_start_local_engine"))
        if parsed_cfg is not None:
            return parsed_cfg
    return True


def normalize_engine_mode(value: Any) -> str:
    """Normalize a preset/engine string to ``'quality'`` or ``'performance'``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("mode must be 'quality' or 'performance'")
    key = value.strip().lower()
    resolved = _MODE_ALIASES.get(key)
    if not resolved:
        raise ValueError(
            f"invalid engine mode {value!r}; expected 'quality' (basalt) or 'performance' (vllm)"
        )
    return resolved


def _utc_now_iso(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else float(epoch)
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: pathlib.Path, data: Mapping[str, Any]) -> bool:
    tmp: pathlib.Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, default=str)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except (OSError, ValueError):
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def _read_json_dict(path: pathlib.Path) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _validate_positive_float(
    value: Any, name: str, *, lo: float, hi: float
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number between {lo} and {hi}")
    num = float(value)
    if num != num or num in (float("inf"), float("-inf")):
        raise ValueError(f"{name} must be a finite number")
    if num < lo or num > hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return num


class EngineSwapError(Exception):
    """Structured engine-swap error with HTTP status, code, and payload details."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details) if isinstance(details, dict) else {}


# --- default OS / subprocess / HTTP adapters (mocked in hermetic tests) --------


def _live_engine_subprocess_disabled() -> bool:
    return str(os.environ.get("WOLFEPACK_TEST_NO_LIVE_ENGINE_SWAP", "") or "").strip().lower() in (
        "1", "true", "yes",
    )


def _default_check_docker_online() -> tuple[bool, str]:
    if _live_engine_subprocess_disabled():
        return False, "Docker Desktop probe disabled in hermetic test sandbox"
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except FileNotFoundError:
        return False, "docker CLI not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "docker info timed out (Docker Desktop may be offline or starting)"
    except OSError as exc:
        return False, f"docker info failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[0] if detail else f"docker info exited with code {proc.returncode}"
        return False, f"Docker Desktop is offline: {msg}"
    ver = (proc.stdout or "").strip()
    return True, f"Docker engine online (v{ver})" if ver else "Docker engine online"


def _default_check_vllm_preflight(
    compose_path: pathlib.Path, script_path: pathlib.Path
) -> tuple[bool, str, dict[str, Any]]:
    details: dict[str, Any] = {
        "compose_path": str(compose_path),
        "script_path": str(script_path),
        "container_name": DEFAULT_VLLM_CONTAINER_NAME,
    }
    if not script_path.is_file():
        return False, f"vLLM start script not found: {script_path}", details
    if not compose_path.is_file():
        return False, f"vLLM compose file not found: {compose_path}", details
    try:
        proc = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"name=^{DEFAULT_VLLM_CONTAINER_NAME}$",
                "--format",
                "{{.Names}}|{{.Status}}",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"packrun-vllm container preflight failed: {exc}", details
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return False, f"packrun-vllm preflight failed: {err or proc.returncode}", details
    line = (proc.stdout or "").strip().splitlines()
    details["container_status"] = line[0] if line else "not_created_yet"
    return True, "packrun-vllm compose and Docker preflight OK", details


def _default_check_basalt_preflight(
    script_path: pathlib.Path,
) -> tuple[bool, str, dict[str, Any]]:
    details = {"script_path": str(script_path)}
    if not script_path.is_file():
        return False, f"Basalt start script not found: {script_path}", details
    return True, "Basalt start script preflight OK", details


def _default_check_basalt_autostart_preflight(
    script_path: pathlib.Path,
    *,
    query_vram: Callable[[], tuple[float | None, float | None, str]] | None = None,
    min_free_vram_gib: float = DEFAULT_MIN_FREE_VRAM_GIB,
) -> tuple[bool, str, str, dict[str, Any]]:
    """Verify start script, binary, config/model file, and free VRAM before auto-start."""
    details: dict[str, Any] = {
        "script_path": str(script_path),
        "min_free_vram_gib": float(min_free_vram_gib),
    }
    if not script_path.is_file():
        return False, "start_script_missing", f"Basalt start script not found: {script_path}", details

    bin_name = "basalt.exe" if os.name == "nt" else "basalt"
    bin_env = str(os.environ.get("WOLFEPACK_BASALT_BIN", "") or "").strip()
    if bin_env:
        bin_path = pathlib.Path(bin_env).expanduser()
    else:
        which_bin = shutil.which(bin_name)
        bin_path = pathlib.Path(which_bin) if which_bin else (pathlib.Path.home() / ".wolfepack" / "bin" / bin_name)
    details["binary_path"] = str(bin_path)
    if not bin_path.is_file():
        return False, "binary_missing", f"Basalt binary not found: {bin_path}", details

    cfg_env = str(os.environ.get("WOLFEPACK_BASALT_CONFIG", "") or "").strip()
    if cfg_env:
        cfg_path = pathlib.Path(cfg_env).expanduser()
        details["config_path"] = str(cfg_path)
        if not cfg_path.is_file():
            return False, "config_missing", f"Basalt router config not found: {cfg_path}", details
    else:
        models_env = str(os.environ.get("WOLFEPACK_MODELS_DIR", "") or "").strip()
        models_dir = (
            pathlib.Path(models_env).expanduser()
            if models_env
            else (pathlib.Path.home() / ".wolfepack" / "models")
        )
        model_path = models_dir / "Qwen4-35B-A3B-NVFP4.basalt"
        details["model_path"] = str(model_path)
        if not model_path.is_file():
            return False, "model_missing", f"Basalt model not found: {model_path}", details

    vram_fn = query_vram if callable(query_vram) else _default_query_free_vram_gib
    vram_free, vram_total, vram_detail = vram_fn()
    details["vram_free_gib"] = vram_free
    details["vram_total_gib"] = vram_total
    details["vram_detail"] = str(vram_detail or "")
    if vram_free is None:
        return (
            False,
            "vram_unavailable",
            f"Unable to verify GPU VRAM for Basalt auto-start ({vram_detail})",
            details,
        )
    if float(vram_free) < float(min_free_vram_gib):
        return (
            False,
            "insufficient_vram",
            f"Insufficient free VRAM for Basalt ({float(vram_free):.1f} GiB free, {float(min_free_vram_gib):.1f} GiB required)",
            details,
        )
    return True, "ok", "Basalt auto-start preflight OK", details


def _default_probe_models_url(
    url: str, timeout_s: float = DEFAULT_PROBE_TIMEOUT_S
) -> tuple[bool, int, str]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            if status == 200:
                return True, 200, "200 OK"
            return False, status, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, int(exc.code or 0), f"HTTP {exc.code}"
    except Exception as exc:
        return False, 0, str(exc)


def _default_query_free_vram_gib() -> tuple[float | None, float | None, str]:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.free,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except FileNotFoundError:
        return None, None, "nvidia-smi not found on PATH"
    except subprocess.TimeoutExpired:
        return None, None, "nvidia-smi timed out"
    except OSError as exc:
        return None, None, f"nvidia-smi error: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return None, None, f"nvidia-smi failed: {err or proc.returncode}"
    first_line = ""
    for line in (proc.stdout or "").splitlines():
        if line.strip():
            first_line = line.strip()
            break
    parts = [p.strip() for p in first_line.split(",")]
    if len(parts) < 2:
        return None, None, f"unexpected nvidia-smi output: {first_line!r}"
    try:
        free_mib = float(parts[0])
        total_mib = float(parts[1])
    except ValueError:
        return None, None, f"could not parse nvidia-smi MiB values: {first_line!r}"
    return round(free_mib / 1024.0, 2), round(total_mib / 1024.0, 2), "ok"


def _default_stop_basalt() -> tuple[bool, str]:
    if _live_engine_subprocess_disabled():
        return False, "live Basalt stop disabled in hermetic test sandbox"
    if os.name == "nt":
        cmd = ["taskkill", "/IM", "basalt.exe", "/T", "/F"]
    else:
        cmd = ["pkill", "-f", "basalt"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15.0, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"failed to stop Basalt: {exc}"
    # On Windows, taskkill returns 128 when the process is already absent.
    if proc.returncode in (0, 128) or (os.name != "nt" and proc.returncode == 1):
        return True, "Basalt stopped"
    detail = (proc.stderr or proc.stdout or "").strip()
    return False, f"stop Basalt exited {proc.returncode}: {detail}"


def _default_stop_vllm(compose_path: pathlib.Path) -> tuple[bool, str]:
    if _live_engine_subprocess_disabled():
        return False, "live vLLM stop disabled in hermetic test sandbox"
    try:
        proc = subprocess.run(
            ["docker", "stop", DEFAULT_VLLM_CONTAINER_NAME],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"failed to stop packrun-vllm: {exc}"
    if proc.returncode == 0:
        return True, "packrun-vllm stopped"
    stderr = (proc.stderr or "").strip()
    if "no such container" in stderr.lower():
        return True, "packrun-vllm already absent"
    return False, f"docker stop {DEFAULT_VLLM_CONTAINER_NAME} failed: {stderr or proc.returncode}"


def _default_start_basalt(script_path: pathlib.Path) -> tuple[bool, str]:
    if _live_engine_subprocess_disabled():
        return False, "live Basalt start disabled in hermetic test sandbox"
    if not script_path.is_file():
        return False, f"Basalt start script not found: {script_path}"
    ps_bin = "powershell.exe" if os.name == "nt" else "pwsh"
    cmd = [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)]
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **popen_kwargs)
    except (FileNotFoundError, OSError) as exc:
        return False, f"failed to launch {script_path}: {exc}"
    return True, f"launched {script_path.name}"


def _default_start_vllm(
    script_path: pathlib.Path, compose_path: pathlib.Path
) -> tuple[bool, str]:
    if _live_engine_subprocess_disabled():
        return False, "live vLLM start disabled in hermetic test sandbox"
    if not script_path.is_file():
        return False, f"vLLM start script not found: {script_path}"
    ps_bin = "powershell.exe" if os.name == "nt" else "pwsh"
    cmd = [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60.0, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"failed to run {script_path}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, f"start-vllm.ps1 failed ({proc.returncode}): {detail}"
    return True, f"started {DEFAULT_VLLM_CONTAINER_NAME}"


# --- orchestrator --------------------------------------------------------------


class EngineSwapOrchestrator:
    """Thread-safe Basalt <-> vLLM swap state machine with drain, VRAM check & rollback."""

    def __init__(
        self,
        *,
        repo_root: Any = None,
        runs_dir: Any = None,
        state_path: Any = None,
        audit_path: Any = None,
        adapters: dict[str, Any] | None = None,
        min_free_vram_gib: float = DEFAULT_MIN_FREE_VRAM_GIB,
        drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
        vram_timeout_s: float = DEFAULT_VRAM_TIMEOUT_S,
        ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    ) -> None:
        self._repo_root = (
            pathlib.Path(repo_root)
            if repo_root is not None
            else _basalt_slots.default_repo_root()
        )
        self._runs_dir = (
            pathlib.Path(runs_dir)
            if runs_dir is not None
            else (self._repo_root / "runs")
        )
        self._state_path_override = pathlib.Path(state_path) if state_path else None
        self._audit_path_override = pathlib.Path(audit_path) if audit_path else None
        self._adapters: dict[str, Any] = dict(adapters) if isinstance(adapters, dict) else {}
        self._min_free_vram_gib = float(min_free_vram_gib)
        self._drain_timeout_s = float(drain_timeout_s)
        self._vram_timeout_s = float(vram_timeout_s)
        self._ready_timeout_s = float(ready_timeout_s)
        self._poll_interval_s = float(poll_interval_s)
        self._lock = threading.RLock()
        self._worker_thread: threading.Thread | None = None
        self._autostart_lock = threading.Lock()
        self._autostart_thread: threading.Thread | None = None
        self._autostart_status: str = "idle"
        self._autostart_error: str | None = None
        self._autostart_error_code: str | None = None
        self._autostart_checked_at: str | None = None
        self._autostart_details: dict[str, Any] = {}
        self._state: dict[str, Any] = self._load_initial_state()

    # --- path / adapter helpers -----------------------------------------------

    def _state_path(self) -> pathlib.Path:
        return self._state_path_override or default_engine_mode_state_path()

    def _audit_path(self) -> pathlib.Path:
        return self._audit_path_override or _fleet_planner.default_fleet_audit_path()

    def _basalt_script_path(self) -> pathlib.Path:
        override = self._adapters.get("basalt_script_path")
        if override:
            return pathlib.Path(override)
        return self._repo_root / "scripts" / "start-basalt.ps1"

    def _vllm_script_path(self) -> pathlib.Path:
        override = self._adapters.get("vllm_script_path")
        if override:
            return pathlib.Path(override)
        return self._repo_root / "packages" / "packrun" / "start-vllm.ps1"

    def _vllm_compose_path(self) -> pathlib.Path:
        override = self._adapters.get("vllm_compose_path")
        if override:
            return pathlib.Path(override)
        return self._repo_root / "packages" / "packrun" / "docker-compose.vllm.yml"

    def _models_url_for(self, mode: str) -> str:
        if mode == MODE_PERFORMANCE:
            fn = self._adapters.get("vllm_models_url")
            if callable(fn):
                return str(fn())
            if isinstance(fn, str) and fn.strip():
                return fn.strip()
            return DEFAULT_VLLM_MODELS_URL
        fn = self._adapters.get("basalt_models_url")
        if callable(fn):
            return str(fn())
        if isinstance(fn, str) and fn.strip():
            return fn.strip()
        return _providers.get_basalt_models_url()

    def _now(self) -> float:
        fn = self._adapters.get("now_fn")
        if callable(fn):
            return float(fn())
        return time.time()

    def _sleep(self, seconds: float) -> None:
        fn = self._adapters.get("sleep_fn")
        if callable(fn):
            fn(seconds)
            return
        if seconds > 0:
            time.sleep(seconds)

    def _pid_checker(self) -> Callable[[int], bool] | None:
        fn = self._adapters.get("pid_checker")
        return fn if callable(fn) else None

    def _check_docker_online(self) -> tuple[bool, str]:
        fn = self._adapters.get("check_docker_online")
        if callable(fn):
            ok, msg = fn()
            return bool(ok), str(msg or "")
        return _default_check_docker_online()

    def _check_vllm_preflight(self) -> tuple[bool, str, dict[str, Any]]:
        fn = self._adapters.get("check_vllm_preflight")
        if callable(fn):
            res = fn(self._vllm_compose_path(), self._vllm_script_path())
            if len(res) == 2:
                return bool(res[0]), str(res[1] or ""), {}
            return bool(res[0]), str(res[1] or ""), dict(res[2] or {})
        return _default_check_vllm_preflight(
            self._vllm_compose_path(), self._vllm_script_path()
        )

    def _check_basalt_preflight(self) -> tuple[bool, str, dict[str, Any]]:
        fn = self._adapters.get("check_basalt_preflight")
        if callable(fn):
            res = fn(self._basalt_script_path())
            if len(res) == 2:
                return bool(res[0]), str(res[1] or ""), {}
            return bool(res[0]), str(res[1] or ""), dict(res[2] or {})
        return _default_check_basalt_preflight(self._basalt_script_path())

    def _check_basalt_autostart_preflight(self) -> tuple[bool, str, str, dict[str, Any]]:
        fn = self._adapters.get("check_basalt_autostart_preflight")
        if callable(fn):
            ok, code, msg, details = fn(self._basalt_script_path())
            return bool(ok), str(code or ""), str(msg or ""), dict(details or {})
        return _default_check_basalt_autostart_preflight(
            self._basalt_script_path(),
            query_vram=self._query_free_vram_gib,
            min_free_vram_gib=self._min_free_vram_gib,
        )

    def _record_autostart_locked(
        self,
        status: str,
        *,
        error: str | None = None,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._autostart_status = str(status)
        self._autostart_error = str(error) if error else None
        self._autostart_error_code = str(error_code) if error_code else None
        self._autostart_checked_at = _utc_now_iso(self._now())
        self._autostart_details = dict(details) if isinstance(details, dict) else {}
        return {
            "autostart_status": self._autostart_status,
            "autostart_error": self._autostart_error,
            "autostart_error_code": self._autostart_error_code,
            "autostart_checked_at": self._autostart_checked_at,
            "autostart_details": dict(self._autostart_details),
        }

    def ensure_local_basalt_started_on_boot(
        self,
        *,
        auto_start_enabled: bool = True,
        demo_mode: bool = False,
        respect_sandbox_gate: bool = True,
    ) -> dict[str, Any]:
        """Verify and detached-launch local Basalt once on WolfeDen boot."""
        if demo_mode:
            with self._lock:
                return self._record_autostart_locked("disabled")
        if respect_sandbox_gate and _live_engine_subprocess_disabled():
            with self._lock:
                return self._record_autostart_locked("skipped_sandbox")
        if not auto_start_enabled:
            with self._lock:
                return self._record_autostart_locked("disabled")
        with self._lock:
            mode = self._state.get("mode") or MODE_QUALITY
        try:
            norm_mode = normalize_engine_mode(mode)
        except ValueError:
            norm_mode = MODE_QUALITY
        if norm_mode != MODE_QUALITY:
            with self._lock:
                return self._record_autostart_locked("skipped_mode", details={"mode": norm_mode})

        with self._lock:
            self._record_autostart_locked("checking")
        b_ok, b_status, b_detail = self._probe_models_url(MODE_QUALITY)
        if b_ok:
            with self._lock:
                snap = self._record_autostart_locked(
                    "already_online",
                    details={"http_status": b_status, "detail": b_detail},
                )
            sys.stderr.write("WolfeDen Basalt auto-start: already online\n")
            sys.stderr.flush()
            return snap

        pf_ok, pf_code, pf_msg, pf_details = self._check_basalt_autostart_preflight()
        if not pf_ok:
            with self._lock:
                snap = self._record_autostart_locked(
                    "preflight_failed",
                    error=pf_msg,
                    error_code=pf_code,
                    details=pf_details,
                )
            self._notify_mode_changed(MODE_QUALITY)
            sys.stderr.write(f"WolfeDen Basalt auto-start skipped ({pf_code}): {pf_msg}\n")
            sys.stderr.flush()
            return snap

        with self._lock:
            self._record_autostart_locked("starting", details=pf_details)
        start_ok, start_detail = self._start_engine(MODE_QUALITY)
        if not start_ok:
            with self._lock:
                snap = self._record_autostart_locked(
                    "start_failed",
                    error=start_detail,
                    error_code="launch_failed",
                    details=pf_details,
                )
            self._notify_mode_changed(MODE_QUALITY)
            sys.stderr.write(f"WolfeDen Basalt auto-start launch failed: {start_detail}\n")
            sys.stderr.flush()
            return snap

        with self._lock:
            snap = self._record_autostart_locked(
                "started",
                details={**pf_details, "launch_detail": start_detail},
            )
        self._notify_mode_changed(MODE_QUALITY)
        sys.stderr.write(f"WolfeDen Basalt auto-start: {start_detail}\n")
        sys.stderr.flush()
        return snap

    def start_boot_autostart_async(
        self,
        *,
        auto_start_enabled: bool = True,
        demo_mode: bool = False,
        respect_sandbox_gate: bool = True,
    ) -> threading.Thread | None:
        """Spawn a single daemon thread to auto-verify/auto-start local Basalt on boot."""
        if demo_mode or (respect_sandbox_gate and _live_engine_subprocess_disabled()):
            self.ensure_local_basalt_started_on_boot(
                auto_start_enabled=auto_start_enabled,
                demo_mode=demo_mode,
                respect_sandbox_gate=respect_sandbox_gate,
            )
            return None
        with self._autostart_lock:
            if self._autostart_thread is not None and self._autostart_thread.is_alive():
                return self._autostart_thread
            t = threading.Thread(
                target=self.ensure_local_basalt_started_on_boot,
                kwargs={
                    "auto_start_enabled": auto_start_enabled,
                    "demo_mode": demo_mode,
                    "respect_sandbox_gate": respect_sandbox_gate,
                },
                name="wolfeden-local-engine-autostart",
                daemon=True,
            )
            self._autostart_thread = t
            t.start()
            return t

    def _probe_models_url(self, mode: str) -> tuple[bool, int, str]:
        url = self._models_url_for(mode)
        fn = self._adapters.get("probe_models_url")
        if callable(fn):
            ok, status, detail = fn(url, mode)
            return bool(ok), int(status or 0), str(detail or "")
        return _default_probe_models_url(url)

    def _query_free_vram_gib(self) -> tuple[float | None, float | None, str]:
        fn = self._adapters.get("query_free_vram_gib")
        if callable(fn):
            free_gib, total_gib, detail = fn()
            return (
                None if free_gib is None else float(free_gib),
                None if total_gib is None else float(total_gib),
                str(detail or ""),
            )
        return _default_query_free_vram_gib()

    def _stop_engine(self, mode: str) -> tuple[bool, str]:
        if mode == MODE_QUALITY:
            fn = self._adapters.get("stop_basalt")
            if callable(fn):
                ok, msg = fn()
                return bool(ok), str(msg or "")
            return _default_stop_basalt()
        fn = self._adapters.get("stop_vllm")
        if callable(fn):
            ok, msg = fn(self._vllm_compose_path())
            return bool(ok), str(msg or "")
        return _default_stop_vllm(self._vllm_compose_path())

    def _start_engine(self, mode: str) -> tuple[bool, str]:
        if mode == MODE_QUALITY:
            fn = self._adapters.get("start_basalt")
            if callable(fn):
                ok, msg = fn(self._basalt_script_path())
                return bool(ok), str(msg or "")
            return _default_start_basalt(self._basalt_script_path())
        fn = self._adapters.get("start_vllm")
        if callable(fn):
            ok, msg = fn(self._vllm_script_path(), self._vllm_compose_path())
            return bool(ok), str(msg or "")
        return _default_start_vllm(self._vllm_script_path(), self._vllm_compose_path())

    def _inspect_active_local_pups(self) -> dict[str, Any]:
        fn = self._adapters.get("inspect_active_local_pups")
        if callable(fn):
            res = fn(self._runs_dir)
            if isinstance(res, dict):
                return res
            return {"total_active": int(res or 0), "active_slots": []}
        return _basalt_slots.inspect_active_slots(
            self._runs_dir, pid_checker=self._pid_checker(), reap_stale=True
        )

    def _emit_state_change(self, new_state: str, snapshot: dict[str, Any]) -> None:
        cb = self._adapters.get("on_state_change")
        if callable(cb):
            try:
                cb(new_state, snapshot)
            except Exception:
                pass

    def _notify_mode_changed(self, active_mode: str) -> None:
        cb = self._adapters.get("on_mode_changed")
        if callable(cb):
            try:
                cb(active_mode)
            except Exception:
                pass

    # --- state persistence ----------------------------------------------------

    def _default_state(self) -> dict[str, Any]:
        return {
            "state": STATE_QUALITY,
            "mode": MODE_QUALITY,
            "previous_mode": MODE_QUALITY,
            "target_mode": None,
            "transition_id": None,
            "started_at": None,
            "updated_at": _utc_now_iso(self._now()),
            "in_flight_local_pups": 0,
            "vram_free_gib": None,
            "vram_total_gib": None,
            "last_error": None,
            "last_error_code": None,
            "rolled_back": False,
            "rollback_succeeded": None,
            "last_actor": None,
            "last_actor_scope": None,
            "last_reason": None,
            "low_spend_prior_mode": None,
            "low_spend_auto_swapped": False,
            "low_spend_docker_offline_fallback": False,
            "low_spend_notice": None,
            "phase_log": [],
            "pid": os.getpid(),
        }

    def _load_initial_state(self) -> dict[str, Any]:
        base = self._default_state()
        raw = _read_json_dict(self._state_path())
        if not raw:
            return base
        mode = str(raw.get("mode") or MODE_QUALITY).strip().lower()
        if mode not in VALID_ENGINE_MODES:
            mode = MODE_QUALITY
        prev = str(raw.get("previous_mode") or mode).strip().lower()
        if prev not in VALID_ENGINE_MODES:
            prev = mode
        state = str(raw.get("state") or mode).strip().lower()
        # Never boot wedged in a transient state left behind by an earlier process.
        if state in TRANSITION_STATES:
            owner_pid = raw.get("pid")
            checker = self._pid_checker() or _basalt_slots.is_pid_alive
            if not owner_pid or int(owner_pid) != os.getpid() or not checker(int(owner_pid)):
                state = prev
                raw["target_mode"] = None
                raw["transition_id"] = None
                raw["last_error_code"] = raw.get("last_error_code") or "interrupted_transition_recovered"
                raw["last_error"] = raw.get("last_error") or "Recovered interrupted engine swap on startup"
        elif state not in VALID_ENGINE_MODES:
            state = mode
        base.update({
            "state": state,
            "mode": mode if state not in VALID_ENGINE_MODES else state,
            "previous_mode": prev,
            "target_mode": raw.get("target_mode") if state in TRANSITION_STATES else None,
            "transition_id": raw.get("transition_id") if state in TRANSITION_STATES else None,
            "started_at": raw.get("started_at"),
            "updated_at": raw.get("updated_at") or base["updated_at"],
            "in_flight_local_pups": int(raw.get("in_flight_local_pups") or 0),
            "vram_free_gib": raw.get("vram_free_gib"),
            "vram_total_gib": raw.get("vram_total_gib"),
            "last_error": raw.get("last_error"),
            "last_error_code": raw.get("last_error_code"),
            "rolled_back": bool(raw.get("rolled_back", False)),
            "rollback_succeeded": raw.get("rollback_succeeded"),
            "last_actor": raw.get("last_actor"),
            "last_actor_scope": raw.get("last_actor_scope"),
            "last_reason": raw.get("last_reason"),
            "low_spend_prior_mode": (
                str(raw.get("low_spend_prior_mode")).strip().lower()
                if str(raw.get("low_spend_prior_mode") or "").strip().lower() in VALID_ENGINE_MODES
                else None
            ),
            "low_spend_auto_swapped": bool(raw.get("low_spend_auto_swapped", False)),
            "low_spend_docker_offline_fallback": bool(
                raw.get("low_spend_docker_offline_fallback", False)
            ),
            "low_spend_notice": (
                str(raw.get("low_spend_notice"))
                if isinstance(raw.get("low_spend_notice"), str) and raw.get("low_spend_notice").strip()
                else None
            ),
            "phase_log": list(raw.get("phase_log") or [])[-20:],
            "pid": os.getpid(),
        })
        return base

    def _snapshot_state_locked(self) -> dict[str, Any]:
        return copy.deepcopy(self._state)

    def _persist_state_locked(self) -> None:
        self._state["updated_at"] = _utc_now_iso(self._now())
        self._state["pid"] = os.getpid()
        _atomic_write_json(self._state_path(), self._state)

    def _append_phase_locked(self, phase: str, detail: str = "") -> None:
        log = self._state.setdefault("phase_log", [])
        log.append({
            "timestamp": _utc_now_iso(self._now()),
            "phase": str(phase),
            "detail": str(detail or ""),
        })
        if len(log) > 25:
            del log[:-25]

    def _append_audit(
        self,
        *,
        transition_id: str,
        from_mode: str,
        to_mode: str,
        final_state: str,
        outcome: str,
        actor: str,
        actor_scope: str,
        governance_tier: int,
        reason: str,
        rolled_back: bool = False,
        rollback_succeeded: bool | None = None,
        vram_free_gib: float | None = None,
        in_flight_drained: int = 0,
        error_code: str | None = None,
        error: str | None = None,
        forced: bool = False,
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "audit_id": f"fa_{uuid.uuid4().hex[:12]}",
            "kind": "engine_mode_swap",
            "timestamp": _utc_now_iso(self._now()),
            "actor": str(actor or "human"),
            "actor_scope": str(actor_scope or "human"),
            "governance_tier": int(governance_tier),
            "transition_id": str(transition_id or ""),
            "from_mode": str(from_mode),
            "to_mode": str(to_mode),
            "final_state": str(final_state),
            "outcome": str(outcome),
            "forced": bool(forced),
            "rolled_back": bool(rolled_back),
            "rollback_succeeded": rollback_succeeded,
            "vram_free_gib": vram_free_gib,
            "in_flight_drained": int(in_flight_drained),
            "error_code": error_code,
            "error": error,
            "reason": str(reason or ""),
            "demo_mode": bool(demo_mode),
        }
        if not demo_mode:
            _fleet_planner.append_fleet_audit_entry(entry, path=self._audit_path())
        return entry

    # --- public read & preflight API ------------------------------------------

    def get_status(
        self,
        *,
        probe_live: bool = True,
        allow_den_lead_engine_switch: bool | None = None,
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        """Pure read-only status snapshot (zero disk writes; safe in DEMO_MODE)."""
        with self._lock:
            snap = dict(self._state)
            snap["phase_log"] = list(self._state.get("phase_log") or [])
            autostart_snap = {
                "autostart_status": self._autostart_status,
                "autostart_error": self._autostart_error,
                "autostart_error_code": self._autostart_error_code,
                "autostart_checked_at": self._autostart_checked_at,
                "autostart_details": dict(self._autostart_details),
            }
        slot_view = self._inspect_active_local_pups()
        swap_hold = _basalt_slots.read_swap_hold(
            self._runs_dir, pid_checker=self._pid_checker(), reap_stale=False
        )
        in_transition = snap["state"] in TRANSITION_STATES
        live_health: dict[str, Any] = {}
        if probe_live and not demo_mode:
            b_ok, b_status, b_detail = self._probe_models_url(MODE_QUALITY)
            v_ok, v_status, v_detail = self._probe_models_url(MODE_PERFORMANCE)
            d_ok, d_detail = self._check_docker_online()
            vram_free, vram_total, vram_detail = self._query_free_vram_gib()
            live_health = {
                "basalt_online": b_ok,
                "basalt_http_status": b_status,
                "basalt_detail": b_detail,
                "vllm_online": v_ok,
                "vllm_http_status": v_status,
                "vllm_detail": v_detail,
                "docker_online": d_ok,
                "docker_detail": d_detail,
                "vram_free_gib": vram_free,
                "vram_total_gib": vram_total,
                "vram_detail": vram_detail,
            }
            if vram_free is not None:
                snap["vram_free_gib"] = vram_free
            if vram_total is not None:
                snap["vram_total_gib"] = vram_total
        elif demo_mode:
            live_health = {
                "basalt_online": snap["mode"] == MODE_QUALITY,
                "vllm_online": snap["mode"] == MODE_PERFORMANCE,
                "docker_online": True,
                "vram_free_gib": 30.2,
                "vram_total_gib": 32.0,
                "demo_mode": True,
            }

        return {
            "ok": True,
            "state": snap["state"],
            "mode": snap["mode"],
            "previous_mode": snap["previous_mode"],
            "target_mode": snap["target_mode"],
            "in_transition": in_transition,
            "transition_id": snap["transition_id"],
            "started_at": snap["started_at"],
            "updated_at": snap["updated_at"],
            "in_flight_local_pups": int(slot_view.get("total_active", 0)),
            "swap_hold_active": swap_hold is not None,
            "swap_hold": swap_hold,
            "vram_free_gib": snap["vram_free_gib"],
            "vram_total_gib": snap["vram_total_gib"],
            "min_free_vram_gib": self._min_free_vram_gib,
            "recommended_free_vram_gib": RECOMMENDED_FREE_VRAM_GIB,
            "last_error": snap["last_error"],
            "last_error_code": snap["last_error_code"],
            "rolled_back": bool(snap["rolled_back"]),
            "rollback_succeeded": snap["rollback_succeeded"],
            "last_actor": snap["last_actor"],
            "last_actor_scope": snap["last_actor_scope"],
            "last_reason": snap["last_reason"],
            "low_spend_prior_mode": snap.get("low_spend_prior_mode"),
            "low_spend_auto_swapped": bool(snap.get("low_spend_auto_swapped", False)),
            "low_spend_docker_offline_fallback": bool(
                snap.get("low_spend_docker_offline_fallback", False)
            ),
            "low_spend_notice": snap.get("low_spend_notice"),
            "autostart_status": "disabled" if demo_mode else autostart_snap["autostart_status"],
            "autostart_error": None if demo_mode else autostart_snap["autostart_error"],
            "autostart_error_code": None if demo_mode else autostart_snap["autostart_error_code"],
            "autostart_checked_at": None if demo_mode else autostart_snap["autostart_checked_at"],
            "autostart_details": {} if demo_mode else autostart_snap["autostart_details"],
            "active_preset": ENGINE_PRESETS.get(snap["mode"], ENGINE_PRESETS[MODE_QUALITY]),
            "phase_log": snap["phase_log"],
            "allow_den_lead_engine_switch": (
                bool(allow_den_lead_engine_switch)
                if allow_den_lead_engine_switch is not None
                else False
            ),
            "presets": ENGINE_PRESETS,
            "live_health": live_health,
            "recommended_async": True,
            "demo_mode": bool(demo_mode),
        }

    def release_stuck_hold(
        self,
        *,
        actor: str = "human",
        actor_scope: str = "human",
        reason: str = "",
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        """Human-only recovery: clear any live swap hold and recover wedged transition state."""
        if demo_mode:
            raise EngineSwapError(
                403, "demo_mode_readonly", "Engine swap hold cannot be modified in demo mode"
            )
        had_hold = _basalt_slots.is_swap_hold_active(
            self._runs_dir, pid_checker=self._pid_checker()
        )
        _basalt_slots.clear_swap_hold(self._runs_dir)
        with self._lock:
            prev_state = str(self._state["state"])
            recovered_mode = str(self._state.get("previous_mode") or self._state.get("mode") or MODE_QUALITY)
            if recovered_mode not in VALID_ENGINE_MODES:
                recovered_mode = MODE_QUALITY
            was_wedged = prev_state in TRANSITION_STATES
            tid = str(self._state.get("transition_id") or f"release_{uuid.uuid4().hex[:8]}")
            if was_wedged:
                self._state["state"] = recovered_mode
                self._state["mode"] = recovered_mode
                self._state["target_mode"] = None
                self._state["transition_id"] = None
                self._state["last_error_code"] = "hold_released_by_human"
                self._state["last_error"] = reason or "Engine swap hold manually released by Human/CEO"
                self._append_phase_locked("hold_released", self._state["last_error"])
                self._persist_state_locked()
            snap = self._snapshot_state_locked()
        audit_entry = self._append_audit(
            transition_id=tid,
            from_mode=prev_state,
            to_mode=recovered_mode,
            final_state=snap["state"],
            outcome="hold_released",
            actor=actor,
            actor_scope=actor_scope,
            governance_tier=3,
            reason=reason or "Manual human release of swap hold",
            error_code="hold_released_by_human" if was_wedged else None,
        )
        if was_wedged:
            self._emit_state_change(snap["state"], snap)
            self._notify_mode_changed(snap["mode"])
        return {
            "ok": True,
            "action": "release_hold",
            "had_hold": had_hold,
            "recovered_transition": was_wedged,
            "state": snap["state"],
            "mode": snap["mode"],
            "swap_hold_active": False,
            "audit_entry": audit_entry,
        }

    def preflight(self, target_mode: str) -> dict[str, Any]:
        """Run read-only preflight checks for ``target_mode`` without stopping anything."""
        norm_target = normalize_engine_mode(target_mode)
        checks: dict[str, Any] = {}
        slot_view = self._inspect_active_local_pups()
        vram_free, vram_total, vram_detail = self._query_free_vram_gib()
        checks["in_flight_local_pups"] = int(slot_view.get("total_active", 0))
        checks["vram"] = {
            "free_gib": vram_free,
            "total_gib": vram_total,
            "min_required_after_stop_gib": self._min_free_vram_gib,
            "detail": vram_detail,
        }

        if norm_target == MODE_PERFORMANCE:
            docker_ok, docker_msg = self._check_docker_online()
            checks["docker"] = {"ok": docker_ok, "detail": docker_msg}
            if not docker_ok:
                return {
                    "ok": False,
                    "target_mode": norm_target,
                    "code": "docker_offline",
                    "error": (
                        f"Preflight failed before stopping Basalt: {docker_msg}. "
                        "Start Docker Desktop and retry."
                    ),
                    "checks": checks,
                }
            vllm_ok, vllm_msg, vllm_meta = self._check_vllm_preflight()
            checks["packrun_vllm"] = {"ok": vllm_ok, "detail": vllm_msg, **vllm_meta}
            if not vllm_ok:
                return {
                    "ok": False,
                    "target_mode": norm_target,
                    "code": "vllm_preflight_failed",
                    "error": f"Preflight failed before stopping Basalt: {vllm_msg}",
                    "checks": checks,
                }
            return {
                "ok": True,
                "target_mode": norm_target,
                "code": "ok",
                "error": None,
                "checks": checks,
            }

        # Target == quality (Basalt)
        basalt_ok, basalt_msg, basalt_meta = self._check_basalt_preflight()
        checks["basalt"] = {"ok": basalt_ok, "detail": basalt_msg, **basalt_meta}
        if not basalt_ok:
            return {
                "ok": False,
                "target_mode": norm_target,
                "code": "basalt_preflight_failed",
                "error": f"Preflight failed before stopping vLLM: {basalt_msg}",
                "checks": checks,
            }
        return {
            "ok": True,
            "target_mode": norm_target,
            "code": "ok",
            "error": None,
            "checks": checks,
        }

    # --- swap execution -------------------------------------------------------

    def request_swap(
        self,
        target_mode: Any,
        *,
        dry_run: bool = False,
        wait: bool = True,
        actor: str = "human",
        actor_scope: str = "human",
        governance_tier: int = 3,
        reason: str = "",
        force: bool = False,
        drain_timeout_s: float | None = None,
        vram_timeout_s: float | None = None,
        ready_timeout_s: float | None = None,
        min_free_vram_gib: float | None = None,
        poll_interval_s: float | None = None,
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        """Validate, preflight, and execute (or dry-run) a Basalt <-> vLLM swap."""
        norm_target = normalize_engine_mode(target_mode)
        eff_drain = (
            _validate_positive_float(drain_timeout_s, "drain_timeout_s", lo=0.0, hi=3600.0)
            if drain_timeout_s is not None
            else self._drain_timeout_s
        )
        eff_vram_timeout = (
            _validate_positive_float(vram_timeout_s, "vram_timeout_s", lo=0.0, hi=600.0)
            if vram_timeout_s is not None
            else self._vram_timeout_s
        )
        eff_ready = (
            _validate_positive_float(ready_timeout_s, "ready_timeout_s", lo=0.0, hi=1800.0)
            if ready_timeout_s is not None
            else self._ready_timeout_s
        )
        eff_min_vram = (
            _validate_positive_float(
                min_free_vram_gib,
                "min_free_vram_gib",
                lo=DEFAULT_MIN_FREE_VRAM_GIB,
                hi=128.0,
            )
            if min_free_vram_gib is not None
            else self._min_free_vram_gib
        )
        eff_poll = (
            _validate_positive_float(poll_interval_s, "poll_interval_s", lo=0.0, hi=60.0)
            if poll_interval_s is not None
            else self._poll_interval_s
        )

        with self._lock:
            current_state = str(self._state["state"])
            from_mode = str(self._state["mode"])

        if dry_run:
            pf = self.preflight(norm_target)
            would_noop = (current_state == norm_target) and not force
            planned_steps = (
                []
                if would_noop
                else (
                    (["restart_active_engine"] if (current_state == norm_target and force) else [])
                    + [
                        f"preflight_{norm_target}",
                        "hold_basalt_slots",
                        "drain_in_flight_local_pups",
                        f"stop_{ENGINE_PRESETS[from_mode]['engine']}",
                        f"verify_free_vram_gte_{eff_min_vram:g}gib",
                        f"start_{ENGINE_PRESETS[norm_target]['engine']}",
                        f"poll_{ENGINE_PRESETS[norm_target]['engine']}_v1_models_200",
                        "release_basalt_slots_hold",
                    ]
                )
            )
            return {
                "ok": bool(pf["ok"]),
                "dry_run": True,
                "applied": False,
                "changed": False,
                "noop": would_noop,
                "forced": bool(force and current_state == norm_target),
                "current_state": current_state,
                "from_mode": from_mode,
                "target_mode": norm_target,
                "preflight": pf,
                "planned_steps": planned_steps,
                "in_flight_local_pups": pf["checks"]["in_flight_local_pups"],
                "min_free_vram_gib": eff_min_vram,
                "actor": actor,
                "actor_scope": actor_scope,
                "governance_tier": int(governance_tier),
                "demo_mode": bool(demo_mode),
            }

        if demo_mode:
            raise EngineSwapError(
                403,
                "demo_mode_readonly",
                "Engine mode cannot be changed in demo mode",
            )

        with self._lock:
            if self._state["state"] in TRANSITION_STATES:
                raise EngineSwapError(
                    409,
                    "swap_in_progress",
                    f"An engine swap is already in progress ({self._state['state']})",
                    details={
                        "state": self._state["state"],
                        "transition_id": self._state["transition_id"],
                        "target_mode": self._state["target_mode"],
                    },
                )
            from_mode = str(self._state["mode"])
            if from_mode == norm_target and not force:
                return {
                    "ok": True,
                    "dry_run": False,
                    "applied": False,
                    "changed": False,
                    "noop": True,
                    "state": from_mode,
                    "mode": from_mode,
                    "target_mode": norm_target,
                    "message": f"Already in {norm_target} mode",
                }

        # Step 1: Preflight BEFORE holding slots or stopping the active engine!
        tid = f"swap_{uuid.uuid4().hex[:12]}"
        pf = self.preflight(norm_target)
        if not pf["ok"]:
            audit_entry = self._append_audit(
                transition_id=tid,
                from_mode=from_mode,
                to_mode=norm_target,
                final_state=from_mode,
                outcome="preflight_failed",
                actor=actor,
                actor_scope=actor_scope,
                governance_tier=governance_tier,
                reason=reason,
                error_code=pf["code"],
                error=pf["error"],
                demo_mode=demo_mode,
            )
            with self._lock:
                self._state["last_error"] = pf["error"]
                self._state["last_error_code"] = pf["code"]
                self._state["rolled_back"] = False
                self._state["rollback_succeeded"] = None
                self._append_phase_locked("preflight_failed", pf["error"] or pf["code"])
                self._persist_state_locked()
            raise EngineSwapError(
                409,
                str(pf["code"]),
                str(pf["error"]),
                details={
                    "state": from_mode,
                    "mode": from_mode,
                    "target_mode": norm_target,
                    "transition_id": tid,
                    "preflight": pf,
                    "audit_entry": audit_entry,
                },
            )

        # Step 2: Claim transition state and activate basalt_slots hold atomically.
        draining_state = (
            STATE_DRAINING_TO_PERFORMANCE
            if norm_target == MODE_PERFORMANCE
            else STATE_DRAINING_TO_QUALITY
        )
        with self._lock:
            if self._state["state"] in TRANSITION_STATES:
                raise EngineSwapError(
                    409,
                    "swap_in_progress",
                    f"An engine swap is already in progress ({self._state['state']})",
                    details={
                        "state": self._state["state"],
                        "transition_id": self._state["transition_id"],
                    },
                )
            from_mode = str(self._state["mode"])
            self._state["previous_mode"] = from_mode
            self._state["state"] = draining_state
            self._state["target_mode"] = norm_target
            self._state["transition_id"] = tid
            self._state["started_at"] = _utc_now_iso(self._now())
            self._state["last_error"] = None
            self._state["last_error_code"] = None
            self._state["rolled_back"] = False
            self._state["rollback_succeeded"] = None
            self._state["last_actor"] = actor
            self._state["last_actor_scope"] = actor_scope
            self._state["last_reason"] = reason
            if actor_scope != "system_low_spend":
                # A manual swap overrides any prior Low-Spend auto-restore plan.
                self._state["low_spend_auto_swapped"] = False
                self._state["low_spend_prior_mode"] = None
                self._state["low_spend_docker_offline_fallback"] = False
                self._state["low_spend_notice"] = None
            self._state["phase_log"] = []
            self._append_phase_locked(draining_state, f"Preflight OK; holding local Pup leases before stopping {from_mode}")
            self._persist_state_locked()
            snap_draining = self._snapshot_state_locked()

        try:
            _basalt_slots.set_swap_hold(
                self._runs_dir,
                target_mode=norm_target,
                transition_id=tid,
                state=draining_state,
                reason=reason or f"Swapping {from_mode} -> {norm_target}",
            )
        except Exception as exc:
            with self._lock:
                self._state["state"] = from_mode
                self._state["mode"] = from_mode
                self._state["target_mode"] = None
                self._state["transition_id"] = None
                self._state["last_error"] = f"Could not write swap hold: {exc}"
                self._state["last_error_code"] = "swap_hold_write_failed"
                self._persist_state_locked()
            raise EngineSwapError(
                500,
                "swap_hold_write_failed",
                f"Could not write basalt_slots swap hold: {exc}",
                details={"state": from_mode, "transition_id": tid},
            ) from exc
        self._emit_state_change(draining_state, snap_draining)

        params = {
            "transition_id": tid,
            "from_mode": from_mode,
            "target_mode": norm_target,
            "actor": actor,
            "actor_scope": actor_scope,
            "governance_tier": governance_tier,
            "reason": reason,
            "drain_timeout_s": eff_drain,
            "vram_timeout_s": eff_vram_timeout,
            "ready_timeout_s": eff_ready,
            "min_free_vram_gib": eff_min_vram,
            "poll_interval_s": eff_poll,
            "preflight": pf,
            "forced": bool(force and from_mode == norm_target),
        }

        if wait:
            return self._execute_transition(**params)

        def _bg_runner() -> None:
            try:
                self._execute_transition(**params)
            except EngineSwapError:
                # State, rollback, SSE notification, and audit are already persisted inside _execute_transition.
                pass
            except Exception as exc:
                with self._lock:
                    self._state["state"] = from_mode
                    self._state["mode"] = from_mode
                    self._state["target_mode"] = None
                    self._state["last_error"] = str(exc)
                    self._state["last_error_code"] = "unexpected_swap_error"
                    self._persist_state_locked()
                    err_snap = self._snapshot_state_locked()
                _basalt_slots.clear_swap_hold(self._runs_dir, transition_id=tid)
                self._emit_state_change(from_mode, err_snap)

        thread = threading.Thread(
            target=_bg_runner,
            name=f"wolfeden-engine-swap-{tid}",
            daemon=True,
        )
        with self._lock:
            self._worker_thread = thread
        thread.start()
        return {
            "ok": True,
            "accepted": True,
            "dry_run": False,
            "applied": False,
            "in_transition": True,
            "state": draining_state,
            "mode": from_mode,
            "previous_mode": from_mode,
            "target_mode": norm_target,
            "transition_id": tid,
            "preflight": pf,
        }

    def wait_for_background_swap(self, timeout_s: float = 10.0) -> None:
        """Join the active background swap worker thread (helper for tests/shutdown)."""
        with self._lock:
            t = self._worker_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout_s)

    def handle_low_spend_transition(
        self,
        entering: bool,
        *,
        actor: str = "spend_guard",
        reason: str = "",
        wait: bool = False,
        demo_mode: bool = False,
    ) -> dict[str, Any]:
        """Couple Low-Spend Mode entry/exit to Performance (vLLM) auto-swap (wp-vvg.2).

        - Entering Low-Spend:
          * If already on Performance (vLLM), records prior mode as performance (no swap).
          * If on Quality (Basalt) and Docker/vLLM preflight succeeds, records
            ``low_spend_prior_mode = "quality"`` and swaps gracefully to ``performance``.
          * If Docker Desktop is offline (or vLLM preflight fails), gracefully stays
            on Quality (Basalt) with a clear notice and audit entry — never errors.
        - Exiting Low-Spend:
          * If Low-Spend previously auto-swapped to vLLM (and the human did not
            manually swap away), restores ``low_spend_prior_mode`` cleanly.
          * Otherwise clears the Low-Spend notice/bookkeeping with zero swap.
        """
        if demo_mode:
            with self._lock:
                cur_mode = str(self._state["mode"])
            return {
                "ok": True,
                "action": "demo_mode_noop",
                "entering": bool(entering),
                "swapped": False,
                "restored": False,
                "mode": cur_mode,
                "notice": None,
                "demo_mode": True,
            }

        if entering:
            with self._lock:
                cur_mode = str(self._state["mode"])
                cur_state = str(self._state["state"])
                already_perf = (
                    cur_mode == MODE_PERFORMANCE
                    or cur_state in (STATE_DRAINING_TO_PERFORMANCE, STATE_SWAPPING_TO_PERFORMANCE)
                )
                if already_perf:
                    if not self._state.get("low_spend_prior_mode"):
                        self._state["low_spend_prior_mode"] = cur_mode
                    self._state["low_spend_docker_offline_fallback"] = False
                    self._persist_state_locked()
                    return {
                        "ok": True,
                        "action": "noop_already_performance",
                        "entering": True,
                        "swapped": False,
                        "mode": cur_mode,
                        "prior_mode": self._state.get("low_spend_prior_mode"),
                        "notice": None,
                    }

            # Run preflight BEFORE touching Basalt or holding slots.
            pf = self.preflight(MODE_PERFORMANCE)
            if not pf["ok"]:
                notice = (
                    f"Low-Spend auto-vLLM skipped ({pf.get('code') or 'preflight_failed'}): "
                    f"{pf.get('error') or 'Docker Desktop is offline'}. "
                    "Staying on Quality (Basalt)."
                )
                tid = f"ls_fb_{uuid.uuid4().hex[:10]}"
                # Skip audit/state disk writes when preflight failed solely because
                # the hermetic test sandbox disabled live subprocesses without a mock adapter.
                sandbox_stubbed = (
                    _live_engine_subprocess_disabled()
                    and self._adapters.get("check_docker_online") is None
                )
                with self._lock:
                    self._state["low_spend_prior_mode"] = MODE_QUALITY
                    self._state["low_spend_auto_swapped"] = False
                    self._state["low_spend_docker_offline_fallback"] = True
                    self._state["low_spend_notice"] = notice
                    self._append_phase_locked("low_spend_docker_offline_fallback", notice)
                    if not sandbox_stubbed:
                        self._persist_state_locked()
                    snap_fb = self._snapshot_state_locked()
                audit_entry = self._append_audit(
                    transition_id=tid,
                    from_mode=MODE_QUALITY,
                    to_mode=MODE_PERFORMANCE,
                    final_state=MODE_QUALITY,
                    outcome="low_spend_docker_offline_fallback",
                    actor=actor,
                    actor_scope="system_low_spend",
                    governance_tier=2,
                    reason=reason or "Low-Spend Mode entered while Docker/vLLM offline; stayed on Basalt",
                    error_code=str(pf.get("code") or "docker_offline"),
                    error=str(pf.get("error") or ""),
                    demo_mode=sandbox_stubbed,
                )
                self._emit_state_change(MODE_QUALITY, snap_fb)
                return {
                    "ok": True,
                    "action": "stayed_on_basalt_docker_offline",
                    "entering": True,
                    "swapped": False,
                    "docker_offline_fallback": True,
                    "mode": MODE_QUALITY,
                    "prior_mode": MODE_QUALITY,
                    "notice": notice,
                    "preflight": pf,
                    "audit_entry": audit_entry,
                }

            notice = (
                "Low-Spend Mode auto-swapping local GPU engine to Performance (vLLM); "
                "prior Quality (Basalt) preset will be restored on exit."
            )
            with self._lock:
                self._state["low_spend_prior_mode"] = MODE_QUALITY
                self._state["low_spend_auto_swapped"] = True
                self._state["low_spend_docker_offline_fallback"] = False
                self._state["low_spend_notice"] = notice
                self._persist_state_locked()
            try:
                swap_res = self.request_swap(
                    MODE_PERFORMANCE,
                    wait=wait,
                    actor=actor,
                    actor_scope="system_low_spend",
                    governance_tier=2,
                    reason=reason or "Low-Spend Mode auto-vLLM swap",
                    demo_mode=False,
                )
            except EngineSwapError as exc:
                with self._lock:
                    self._state["low_spend_auto_swapped"] = False
                    self._state["low_spend_notice"] = (
                        f"Low-Spend auto-vLLM swap could not complete ({exc.code}): "
                        f"{exc.message}. Staying on {self._state['mode']}."
                    )
                    self._persist_state_locked()
                    cur_after = str(self._state["mode"])
                    err_notice = self._state["low_spend_notice"]
                return {
                    "ok": False,
                    "action": "auto_swap_failed_stayed_on_prior",
                    "entering": True,
                    "swapped": False,
                    "mode": cur_after,
                    "prior_mode": MODE_QUALITY,
                    "error_code": exc.code,
                    "error": exc.message,
                    "notice": err_notice,
                }
            return {
                "ok": True,
                "action": "auto_swapped_to_performance",
                "entering": True,
                "swapped": True,
                "docker_offline_fallback": False,
                "mode": swap_res.get("mode", MODE_PERFORMANCE),
                "target_mode": MODE_PERFORMANCE,
                "prior_mode": MODE_QUALITY,
                "notice": notice,
                "swap_result": swap_res,
            }

        # Exiting Low-Spend Mode
        with self._lock:
            prior_mode = self._state.get("low_spend_prior_mode")
            auto_swapped = bool(self._state.get("low_spend_auto_swapped", False))
            cur_mode = str(self._state["mode"])
            had_notice = bool(self._state.get("low_spend_notice")) or bool(
                self._state.get("low_spend_docker_offline_fallback")
            )
            self._state["low_spend_prior_mode"] = None
            self._state["low_spend_auto_swapped"] = False
            self._state["low_spend_docker_offline_fallback"] = False
            self._state["low_spend_notice"] = None
            should_restore = bool(
                auto_swapped
                and prior_mode in VALID_ENGINE_MODES
                and prior_mode != cur_mode
            )
            if should_restore:
                self._state["low_spend_notice"] = (
                    f"Low-Spend Mode exited; restoring prior {prior_mode} preset."
                )
            self._persist_state_locked()
            snap_exit = self._snapshot_state_locked()

        if not should_restore:
            if had_notice:
                self._emit_state_change(cur_mode, snap_exit)
            return {
                "ok": True,
                "action": "noop_no_restore_needed",
                "entering": False,
                "restored": False,
                "mode": cur_mode,
                "prior_mode": prior_mode,
                "notice": None,
            }

        try:
            swap_res = self.request_swap(
                prior_mode,
                wait=wait,
                actor=actor,
                actor_scope="system_low_spend",
                governance_tier=2,
                reason=reason or f"Low-Spend Mode exited; restoring prior {prior_mode} preset",
                demo_mode=False,
            )
        except EngineSwapError as exc:
            with self._lock:
                self._state["low_spend_notice"] = (
                    f"Low-Spend exit restore to {prior_mode} failed ({exc.code}): {exc.message}."
                )
                self._persist_state_locked()
                err_notice = self._state["low_spend_notice"]
            return {
                "ok": False,
                "action": "restore_failed",
                "entering": False,
                "restored": False,
                "mode": cur_mode,
                "target_mode": prior_mode,
                "error_code": exc.code,
                "error": exc.message,
                "notice": err_notice,
            }
        return {
            "ok": True,
            "action": "restored_prior_mode",
            "entering": False,
            "restored": True,
            "mode": swap_res.get("mode", prior_mode),
            "target_mode": prior_mode,
            "prior_mode": prior_mode,
            "notice": f"Low-Spend Mode exited; restoring prior {prior_mode} preset.",
            "swap_result": swap_res,
        }

    def _poll_until_ready(
        self, mode: str, *, timeout_s: float, poll_interval_s: float
    ) -> tuple[bool, int, str]:
        deadline = self._now() + max(0.0, timeout_s)
        last_status = 0
        last_detail = "not polled"
        while True:
            ok, status, detail = self._probe_models_url(mode)
            last_status = status
            last_detail = detail
            if ok and status == 200:
                return True, 200, detail
            if self._now() >= deadline:
                return False, last_status, last_detail
            self._sleep(poll_interval_s)

    def _rollback_to_previous(
        self,
        *,
        transition_id: str,
        from_mode: str,
        target_mode: str,
        stop_failed_target: bool,
        actor: str,
        actor_scope: str,
        governance_tier: int,
        reason: str,
        in_flight_drained: int,
        vram_free_gib: float | None,
        error_code: str,
        error_message: str,
        ready_timeout_s: float,
        poll_interval_s: float,
        forced: bool = False,
    ) -> EngineSwapError:
        with self._lock:
            self._append_phase_locked("rollback_started", f"{error_code}: {error_message}")
            self._persist_state_locked()

        if stop_failed_target:
            try:
                self._stop_engine(target_mode)
            except Exception:
                pass

        rb_start_ok, rb_start_msg = self._start_engine(from_mode)
        rb_ready_ok = False
        rb_detail = rb_start_msg
        if rb_start_ok:
            rb_ready_ok, _status, rb_detail = self._poll_until_ready(
                from_mode, timeout_s=ready_timeout_s, poll_interval_s=poll_interval_s
            )
        rollback_ok = bool(rb_start_ok and rb_ready_ok)
        outcome = "rolled_back" if rollback_ok else "rollback_failed"

        with self._lock:
            self._state["state"] = from_mode
            self._state["mode"] = from_mode
            self._state["target_mode"] = None
            self._state["in_flight_local_pups"] = 0
            self._state["vram_free_gib"] = vram_free_gib
            self._state["last_error"] = error_message
            self._state["last_error_code"] = error_code
            self._state["rolled_back"] = True
            self._state["rollback_succeeded"] = rollback_ok
            if actor_scope == "system_low_spend":
                self._state["low_spend_auto_swapped"] = False
                self._state["low_spend_notice"] = (
                    f"Low-Spend auto-vLLM swap rolled back to {from_mode}: {error_message}"
                )
            self._append_phase_locked(
                outcome,
                f"Restored {from_mode} ({rb_detail})"
                if rollback_ok
                else f"Rollback to {from_mode} failed ({rb_detail})",
            )
            self._persist_state_locked()
            snap = self._snapshot_state_locked()

        audit_entry = self._append_audit(
            transition_id=transition_id,
            from_mode=from_mode,
            to_mode=target_mode,
            final_state=from_mode,
            outcome=outcome,
            actor=actor,
            actor_scope=actor_scope,
            governance_tier=governance_tier,
            reason=reason,
            rolled_back=True,
            rollback_succeeded=rollback_ok,
            vram_free_gib=vram_free_gib,
            in_flight_drained=in_flight_drained,
            error_code=error_code,
            error=error_message,
            forced=forced,
        )
        _basalt_slots.clear_swap_hold(self._runs_dir, transition_id=transition_id)
        self._emit_state_change(from_mode, snap)
        self._notify_mode_changed(from_mode)
        return EngineSwapError(
            500,
            error_code,
            error_message,
            details={
                "state": from_mode,
                "mode": from_mode,
                "target_mode": target_mode,
                "transition_id": transition_id,
                "rolled_back": True,
                "rollback_succeeded": rollback_ok,
                "rollback_detail": rb_detail,
                "vram_free_gib": vram_free_gib,
                "audit_entry": audit_entry,
            },
        )

    def _execute_transition(
        self,
        *,
        transition_id: str,
        from_mode: str,
        target_mode: str,
        actor: str,
        actor_scope: str,
        governance_tier: int,
        reason: str,
        drain_timeout_s: float,
        vram_timeout_s: float,
        ready_timeout_s: float,
        min_free_vram_gib: float,
        poll_interval_s: float,
        preflight: dict[str, Any],
        forced: bool = False,
    ) -> dict[str, Any]:
        initial_in_flight = 0
        vram_free_gib: float | None = None
        vram_total_gib: float | None = None
        try:
            # Phase A: Drain in-flight local Pups while swap hold blocks new leases.
            drain_deadline = self._now() + max(0.0, drain_timeout_s)
            first_poll = True
            while True:
                slot_view = self._inspect_active_local_pups()
                active_count = int(slot_view.get("total_active", 0))
                if first_poll:
                    initial_in_flight = active_count
                    first_poll = False
                with self._lock:
                    self._state["in_flight_local_pups"] = active_count
                if active_count <= 0:
                    break
                if self._now() >= drain_deadline:
                    err_msg = (
                        f"Timed out waiting for {active_count} in-flight local Pup(s) to finish "
                        f"after {drain_timeout_s:g}s; active {from_mode} engine was NOT stopped."
                    )
                    with self._lock:
                        self._state["state"] = from_mode
                        self._state["mode"] = from_mode
                        self._state["target_mode"] = None
                        self._state["last_error"] = err_msg
                        self._state["last_error_code"] = "drain_timeout"
                        self._state["rolled_back"] = False
                        self._state["rollback_succeeded"] = None
                        self._append_phase_locked("drain_timeout", err_msg)
                        self._persist_state_locked()
                        snap_timeout = self._snapshot_state_locked()
                    audit_entry = self._append_audit(
                        transition_id=transition_id,
                        from_mode=from_mode,
                        to_mode=target_mode,
                        final_state=from_mode,
                        outcome="drain_timeout",
                        actor=actor,
                        actor_scope=actor_scope,
                        governance_tier=governance_tier,
                        reason=reason,
                        in_flight_drained=0,
                        error_code="drain_timeout",
                        error=err_msg,
                        forced=forced,
                    )
                    _basalt_slots.clear_swap_hold(self._runs_dir, transition_id=transition_id)
                    self._emit_state_change(from_mode, snap_timeout)
                    raise EngineSwapError(
                        409,
                        "drain_timeout",
                        err_msg,
                        details={
                            "state": from_mode,
                            "mode": from_mode,
                            "target_mode": target_mode,
                            "transition_id": transition_id,
                            "in_flight_local_pups": active_count,
                            "audit_entry": audit_entry,
                        },
                    )
                self._sleep(poll_interval_s)

            # Phase B: Transition to swapping_to_<target>.
            swapping_state = (
                STATE_SWAPPING_TO_PERFORMANCE
                if target_mode == MODE_PERFORMANCE
                else STATE_SWAPPING_TO_QUALITY
            )
            with self._lock:
                self._state["state"] = swapping_state
                self._state["in_flight_local_pups"] = 0
                self._append_phase_locked(
                    swapping_state,
                    f"Drained {initial_in_flight} in-flight local Pup(s); stopping {from_mode}",
                )
                self._persist_state_locked()
                snap_swapping = self._snapshot_state_locked()

            _basalt_slots.set_swap_hold(
                self._runs_dir,
                target_mode=target_mode,
                transition_id=transition_id,
                state=swapping_state,
                reason=reason or f"Swapping {from_mode} -> {target_mode}",
            )
            self._emit_state_change(swapping_state, snap_swapping)

            # Step B1: Stop active engine.
            stop_ok, stop_msg = self._stop_engine(from_mode)
            if not stop_ok:
                raise self._rollback_to_previous(
                    transition_id=transition_id,
                    from_mode=from_mode,
                    target_mode=target_mode,
                    stop_failed_target=False,
                    actor=actor,
                    actor_scope=actor_scope,
                    governance_tier=governance_tier,
                    reason=reason,
                    in_flight_drained=initial_in_flight,
                    vram_free_gib=vram_free_gib,
                    error_code="active_engine_stop_failed",
                    error_message=f"Failed to stop active {from_mode} engine: {stop_msg}",
                    ready_timeout_s=ready_timeout_s,
                    poll_interval_s=poll_interval_s,
                    forced=forced,
                )

            # Step B2: Verify free VRAM >= min_free_vram_gib (26-28 GiB).
            vram_deadline = self._now() + max(0.0, vram_timeout_s)
            vram_verified = False
            last_vram_detail = ""
            while True:
                free_gib, total_gib, vram_detail = self._query_free_vram_gib()
                vram_free_gib = free_gib
                vram_total_gib = total_gib
                last_vram_detail = vram_detail
                with self._lock:
                    self._state["vram_free_gib"] = free_gib
                    if total_gib is not None:
                        self._state["vram_total_gib"] = total_gib
                if free_gib is not None and free_gib >= min_free_vram_gib:
                    vram_verified = True
                    break
                if self._now() >= vram_deadline:
                    break
                self._sleep(poll_interval_s)

            if not vram_verified:
                err_msg = (
                    f"Free VRAM did not reach >= {min_free_vram_gib:g} GiB "
                    f"(observed: {vram_free_gib!r} GiB; {last_vram_detail}); rolling back to {from_mode}."
                )
                raise self._rollback_to_previous(
                    transition_id=transition_id,
                    from_mode=from_mode,
                    target_mode=target_mode,
                    stop_failed_target=False,
                    actor=actor,
                    actor_scope=actor_scope,
                    governance_tier=governance_tier,
                    reason=reason,
                    in_flight_drained=initial_in_flight,
                    vram_free_gib=vram_free_gib,
                    error_code="vram_insufficient",
                    error_message=err_msg,
                    ready_timeout_s=ready_timeout_s,
                    poll_interval_s=poll_interval_s,
                    forced=forced,
                )

            with self._lock:
                self._append_phase_locked(
                    "vram_verified",
                    f"Free VRAM {vram_free_gib:.1f} GiB >= {min_free_vram_gib:g} GiB; starting {target_mode}",
                )
                self._persist_state_locked()

            # Step B3: Start target engine.
            start_ok, start_msg = self._start_engine(target_mode)
            if not start_ok:
                raise self._rollback_to_previous(
                    transition_id=transition_id,
                    from_mode=from_mode,
                    target_mode=target_mode,
                    stop_failed_target=True,
                    actor=actor,
                    actor_scope=actor_scope,
                    governance_tier=governance_tier,
                    reason=reason,
                    in_flight_drained=initial_in_flight,
                    vram_free_gib=vram_free_gib,
                    error_code="target_start_failed",
                    error_message=f"Failed to start {target_mode} engine: {start_msg}",
                    ready_timeout_s=ready_timeout_s,
                    poll_interval_s=poll_interval_s,
                    forced=forced,
                )

            # Step B4: Poll target /v1/models until HTTP 200 OK.
            ready_ok, ready_status, ready_detail = self._poll_until_ready(
                target_mode, timeout_s=ready_timeout_s, poll_interval_s=poll_interval_s
            )
            if not ready_ok:
                raise self._rollback_to_previous(
                    transition_id=transition_id,
                    from_mode=from_mode,
                    target_mode=target_mode,
                    stop_failed_target=True,
                    actor=actor,
                    actor_scope=actor_scope,
                    governance_tier=governance_tier,
                    reason=reason,
                    in_flight_drained=initial_in_flight,
                    vram_free_gib=vram_free_gib,
                    error_code="target_ready_timeout",
                    error_message=(
                        f"{target_mode} /v1/models did not return 200 OK within "
                        f"{ready_timeout_s:g}s (last: status={ready_status}, {ready_detail}); "
                        f"rolling back to {from_mode}."
                    ),
                    ready_timeout_s=ready_timeout_s,
                    poll_interval_s=poll_interval_s,
                    forced=forced,
                )

            # Phase C: Swap complete!
            with self._lock:
                self._state["state"] = target_mode
                self._state["mode"] = target_mode
                self._state["previous_mode"] = from_mode
                self._state["target_mode"] = None
                self._state["in_flight_local_pups"] = 0
                self._state["vram_free_gib"] = vram_free_gib
                if vram_total_gib is not None:
                    self._state["vram_total_gib"] = vram_total_gib
                self._state["last_error"] = None
                self._state["last_error_code"] = None
                self._state["rolled_back"] = False
                self._state["rollback_succeeded"] = None
                self._append_phase_locked(
                    target_mode,
                    f"{target_mode} ready (/v1/models 200 OK); swap complete",
                )
                self._persist_state_locked()
                snap_done = self._snapshot_state_locked()

            audit_entry = self._append_audit(
                transition_id=transition_id,
                from_mode=from_mode,
                to_mode=target_mode,
                final_state=target_mode,
                outcome="succeeded",
                actor=actor,
                actor_scope=actor_scope,
                governance_tier=governance_tier,
                reason=reason,
                rolled_back=False,
                rollback_succeeded=None,
                vram_free_gib=vram_free_gib,
                in_flight_drained=initial_in_flight,
                forced=forced,
            )
            _basalt_slots.clear_swap_hold(self._runs_dir, transition_id=transition_id)
            self._emit_state_change(target_mode, snap_done)
            self._notify_mode_changed(target_mode)
            return {
                "ok": True,
                "dry_run": False,
                "applied": True,
                "changed": True,
                "noop": False,
                "forced": bool(forced),
                "state": target_mode,
                "mode": target_mode,
                "previous_mode": from_mode,
                "target_mode": target_mode,
                "transition_id": transition_id,
                "in_flight_drained": initial_in_flight,
                "vram_free_gib": vram_free_gib,
                "rolled_back": False,
                "preflight": preflight,
                "audit_entry": audit_entry,
            }
        finally:
            _basalt_slots.clear_swap_hold(self._runs_dir, transition_id=transition_id)
