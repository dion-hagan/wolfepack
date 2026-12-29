#!/usr/bin/env python3
"""m4-lan-server.py — Fail-closed Apple Silicon LAN inference launcher (pure stdlib).

Replaces scripts/m4-lan-server.sh. Auto-loads saved non-secret defaults from
~/.wolfepack/lan-node.json (respecting WOLFEPACK_HOME) so `m4-lan-server.py`
works with zero flags after `lan-node.py init`.

Default / Primary Target Profile: Apple M4 Pro (48 GB unified memory)
  - Recommended model: Qwen4-35B-A3B (4-bit MLX or Q4_K_M GGUF)
  - Defaults: DEFAULT_MAX_SLOTS=2, DEFAULT_CTX=65536 (65536-98304 safe on 48 GB)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent


def _load_lan_node_module():
    path = SCRIPT_DIR / "lan-node.py"
    spec = importlib.util.spec_from_file_location("lan_node_shared", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_ln = _load_lan_node_module()

DEFAULT_MAX_SLOTS = 2
DEFAULT_CTX = 65536
DEFAULT_PORT = 8086
DEFAULT_HOST = "127.0.0.1"
DEFAULT_ENGINE = "llama-cpp"
DEFAULT_AUTH_TOKEN_ENV = "WOLFEPACK_LAN_M4_TOKEN"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG_ERROR = 2


def _normalize_server_engine(engine: str) -> str:
    raw = (engine or "").strip().lower()
    if raw == "mlx":
        return "mlx-lm"
    if raw in ("llama-cpp", "mlx-lm", "ollama"):
        return raw
    raise _ln.LanNodeError(
        f"unsupported --engine '{engine}' (expected llama-cpp, mlx-lm, mlx, or ollama)"
    )


def _read_server_token(auth_env: str) -> Tuple[Optional[str], Optional[str]]:
    """Read token from env or OS secret store (including macOS Keychain)."""
    return _ln.read_token(auth_env)


def resolve_launch_config(args: argparse.Namespace) -> Dict[str, Any]:
    saved = _ln.load_lan_node_config() or {}
    warnings: List[str] = []

    engine_raw = args.engine or saved.get("engine") or DEFAULT_ENGINE
    engine = _normalize_server_engine(str(engine_raw))

    host_raw = args.host if args.host is not None else (saved.get("host") or DEFAULT_HOST)
    host = _ln.validate_host(str(host_raw), allow_wildcard=bool(args.allow_wildcard))
    if host in ("0.0.0.0", "::"):
        warnings.append(
            f"binding to wildcard address '{host}' (--allow-wildcard). Never use on public Wi-Fi!"
        )

    port_raw = args.port if args.port is not None else saved.get("port", DEFAULT_PORT)
    port = _ln.validate_port(int(port_raw))

    slots_raw = args.max_slots if args.max_slots is not None else saved.get("max_slots", DEFAULT_MAX_SLOTS)
    max_slots, clamp_warn = _ln.clamp_max_slots(int(slots_raw))
    if clamp_warn:
        warnings.append(clamp_warn)

    ctx_raw = args.ctx if args.ctx is not None else saved.get("ctx", DEFAULT_CTX)
    ctx = _ln.validate_ctx(int(ctx_raw))

    auth_env_raw = args.auth_token_env or saved.get("auth_token_env") or DEFAULT_AUTH_TOKEN_ENV
    auth_env = _ln.validate_env_name(str(auth_env_raw))

    model = args.model if args.model is not None else str(saved.get("model_path") or "")
    model = model.strip()
    if engine != "ollama" and not model:
        raise _ln.LanNodeError(
            f"--model is required for engine '{engine}' (or save model_path via `lan-node.py init`)"
        )

    token_value, token_source = _read_server_token(auth_env)
    token_fp = _ln.token_fingerprint(token_value)

    if engine == "llama-cpp":
        display_cmd = [
            "llama-server",
            "-m",
            model,
            "--host",
            host,
            "--port",
            str(port),
            "-np",
            str(max_slots),
            "-c",
            str(ctx),
            "-fa",
            "on",
        ]
        exec_cmd = list(display_cmd)
        if token_value:
            display_cmd.extend(["--api-key", "[REDACTED]"])
            exec_cmd.extend(["--api-key", token_value])
        env_overrides: Dict[str, str] = {}
        bin_name = "llama-server"
    elif engine == "mlx-lm":
        if max_slots > 1:
            warnings.append(
                f"mlx_lm.server does not enforce -np slot caps; keep concurrency <= {max_slots} in caller."
            )
        if token_value:
            warnings.append(
                f"mlx_lm.server does not enforce bearer auth natively; protect port {port} with Tailscale ACLs or a local proxy."
            )
        display_cmd = [
            sys.executable,
            "-m",
            "mlx_lm.server",
            "--model",
            model,
            "--host",
            host,
            "--port",
            str(port),
        ]
        exec_cmd = list(display_cmd)
        env_overrides = {}
        bin_name = sys.executable
    else:
        if token_value:
            warnings.append(
                f"ollama serve does not enforce bearer auth natively; protect port {port} with Tailscale ACLs or a local proxy."
            )
        display_cmd = ["ollama", "serve"]
        exec_cmd = ["ollama", "serve"]
        env_overrides = {
            "OLLAMA_HOST": f"{host}:{port}",
            "OLLAMA_NUM_PARALLEL": str(max_slots),
            "OLLAMA_KEEP_ALIVE": "30m",
        }
        bin_name = "ollama"

    use_caffeinate = bool(args.caffeinate)
    if use_caffeinate:
        if sys.platform == "darwin":
            display_cmd = ["caffeinate", "-i", "-s"] + display_cmd
            exec_cmd = ["caffeinate", "-i", "-s"] + exec_cmd
            bin_name = "caffeinate"
        else:
            warnings.append("--caffeinate is only supported on macOS; ignoring flag")
            use_caffeinate = False

    return {
        "engine": engine,
        "model": model,
        "host": host,
        "port": port,
        "max_slots": max_slots,
        "ctx": ctx,
        "auth_token_env": auth_env,
        "auth_set": bool(token_value),
        "auth_source": token_source,
        "auth_fingerprint": token_fp,
        "caffeinate": use_caffeinate,
        "env_overrides": env_overrides,
        "display_cmd": display_cmd,
        "exec_cmd": exec_cmd,
        "bin_name": bin_name,
        "warnings": warnings,
        "loaded_from_config": bool(saved),
    }


def _format_cmd_shell(argv: List[str]) -> str:
    return " ".join(shlex.quote(arg) for arg in argv)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fail-closed Apple Silicon LAN inference server launcher (stdlib only)."
    )
    parser.add_argument(
        "--engine",
        default=None,
        help="Inference backend: llama-cpp (default), mlx-lm (or mlx), or ollama",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model ID or local GGUF/MLX path (recommended: Qwen4-35B-A3B 4-bit)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address: loopback, RFC1918, Tailscale 100.64/10, .ts.net, or .local (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Listen port 1..65535 (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--max-slots",
        type=int,
        default=None,
        help=f"Concurrency cap clamped 1..2 (default: {DEFAULT_MAX_SLOTS}; M4 Pro 48 GB)",
    )
    parser.add_argument(
        "--ctx",
        type=int,
        default=None,
        help=f"KV-safe context ceiling (default: {DEFAULT_CTX}; 65536-98304 on 48 GB)",
    )
    parser.add_argument(
        "--auth-token-env",
        default=None,
        help=f"Env var holding bearer token (default: {DEFAULT_AUTH_TOKEN_ENV})",
    )
    parser.add_argument(
        "--allow-wildcard",
        action="store_true",
        help="Permit 0.0.0.0 or :: (emits warning; unsafe on public Wi-Fi)",
    )
    parser.add_argument(
        "--caffeinate",
        action="store_true",
        help="Wrap launch with `caffeinate -i -s` on macOS to prevent sleep",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print redacted launch command without starting a server",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output (for --dry-run)",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = resolve_launch_config(args)
    except _ln.LanNodeError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[m4-lan-server] ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    for warn in cfg["warnings"]:
        print(f"[m4-lan-server] WARNING: {warn}", file=sys.stderr)

    if args.dry_run:
        public_payload = {
            "ok": True,
            "mode": "dry-run",
            "engine": cfg["engine"],
            "model": cfg["model"],
            "host": cfg["host"],
            "port": cfg["port"],
            "max_slots": cfg["max_slots"],
            "ctx": cfg["ctx"],
            "auth_token_env": cfg["auth_token_env"],
            "auth_set": cfg["auth_set"],
            "auth_source": cfg["auth_source"],
            "auth_fingerprint": cfg["auth_fingerprint"],
            "caffeinate": cfg["caffeinate"],
            "env_overrides": cfg["env_overrides"],
            "command": cfg["display_cmd"],
            "loaded_from_config": cfg["loaded_from_config"],
            "warnings": cfg["warnings"],
        }
        if args.json:
            print(json.dumps(public_payload, indent=2))
        else:
            print(
                f"[m4-lan-server] dry-run engine={cfg['engine']} host={cfg['host']} "
                f"port={cfg['port']} max_slots={cfg['max_slots']} ctx={cfg['ctx']} "
                f"auth_env={cfg['auth_token_env']} auth_set={int(cfg['auth_set'])} "
                f"auth_fingerprint={cfg['auth_fingerprint'] or '<none>'}"
            )
            print(f"[m4-lan-server] command: {_format_cmd_shell(cfg['display_cmd'])}")
            if cfg["env_overrides"]:
                pairs = " ".join(f"{k}={shlex.quote(v)}" for k, v in cfg["env_overrides"].items())
                print(f"[m4-lan-server] env: {pairs}")
            if cfg["engine"] == "ollama" and cfg["model"]:
                print(
                    f"[m4-lan-server] note: pull/preload model with: ollama run {shlex.quote(cfg['model'])}"
                )
        return EXIT_OK

    if shutil.which(cfg["bin_name"]) is None:
        print(
            f"[m4-lan-server] ERROR: required binary '{cfg['bin_name']}' not found in PATH",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    env = os.environ.copy()
    env.update(cfg["env_overrides"])
    print(
        f"[m4-lan-server] starting engine={cfg['engine']} host={cfg['host']} "
        f"port={cfg['port']} max_slots={cfg['max_slots']} ctx={cfg['ctx']} "
        f"auth_env={cfg['auth_token_env']} auth_set={int(cfg['auth_set'])} "
        f"auth_fingerprint={cfg['auth_fingerprint'] or '<none>'}",
        file=sys.stderr,
    )
    try:
        proc = subprocess.run(cfg["exec_cmd"], env=env, shell=False, check=False)
        return int(proc.returncode)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
