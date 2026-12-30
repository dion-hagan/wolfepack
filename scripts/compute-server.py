#!/usr/bin/env python3
"""compute-server.py — Hardware-neutral local / LAN inference launcher (pure stdlib).

v1.5.0 unified compute pool launcher. Replaces the M4-specific
``scripts/m4-lan-server.py`` (kept as a thin backward-compatible wrapper).
Auto-loads saved non-secret defaults from ~/.wolfepack/lan-node.json (via
scripts/lan-node.py, respecting WOLFEPACK_HOME) so the server works with zero
flags after `lan-node.py init` / `howl node init` auto-detected the hardware.

Engines: llama-cpp (default), mlx-lm (alias: mlx), vllm, basalt, ollama.
Hardware-neutral sizing (slots/ctx/memory_gb) comes from the saved config that
`lan-node.py init` wrote from detect_local_hardware(); explicit CLI flags win.

Fail-closed security invariants (inherited from m4-lan-server.py):
  * Bind hosts are validated: loopback, RFC1918, Tailscale 100.64/10, .ts.net
    and .local only; wildcards require an explicit --allow-wildcard and warn.
  * max_slots is clamped to the hard 1..16 ceiling with an advisory warning;
    when a known memory_gb makes the estimated KV cache tight, a memory
    advisory is emitted (advisory only - never fails the launch).
  * Bearer tokens are read ONLY from the environment or the OS secret store
    (via lan-node.read_token). Raw tokens are NEVER persisted to config files
    and NEVER printed: --dry-run / --json show `--api-key [REDACTED]` plus a
    `sha256:...` fingerprint only.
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
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent


def _load_lan_node_module():
    path = SCRIPT_DIR / "lan-node.py"
    spec = importlib.util.spec_from_file_location("lan_node_shared", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_preflight_module():
    path = SCRIPT_DIR / "node_port_preflight.py"
    spec = importlib.util.spec_from_file_location("node_port_preflight_shared_cs", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_ln = _load_lan_node_module()
_preflight = _load_preflight_module()

DEFAULT_MAX_SLOTS = 2
DEFAULT_CTX = 65536
DEFAULT_PORT = 8086
DEFAULT_HOST = "127.0.0.1"
DEFAULT_ENGINE = "llama-cpp"
DEFAULT_AUTH_TOKEN_ENV = "WOLFEPACK_LAN_M4_TOKEN"
DEFAULT_PROGRAM_NAME = "compute-server"

# Engines this launcher can start directly. `mlx` is an alias for `mlx-lm`.
# (lan-node.py also accepts lmstudio / openai-compat as registered engines the
# pool can route to; those are managed outside this launcher and fail closed
# here with a clear error.)
SERVER_ENGINES = ("llama-cpp", "mlx-lm", "vllm", "basalt", "ollama")

# KV-cache advisory heuristics (advisory only, never fatal):
#   ~32 KiB KV per token per slot (fp16 GQA for 30B-class models), and warn
#   when the estimate would exceed 60% of the node's known memory.
KV_BYTES_PER_TOKEN_PER_SLOT = 32 * 1024
KV_MEMORY_FRACTION_LIMIT = 0.6

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG_ERROR = 2


def _read_server_token(auth_env: str) -> Tuple[Optional[str], Optional[str]]:
    """Read token from env or OS secret store (including macOS Keychain)."""
    return _ln.read_token(auth_env)


def _normalize_server_engine(engine: str) -> str:
    raw = (engine or "").strip().lower()
    if raw == "mlx":
        return "mlx-lm"
    if raw in SERVER_ENGINES:
        return raw
    raise _ln.LanNodeError(
        f"unsupported --engine '{engine}' "
        f"(expected {', '.join(SERVER_ENGINES)}, or alias 'mlx')"
    )


def _kv_memory_advisory(
    max_slots: int, ctx: int, memory_gb: Optional[float]
) -> Optional[str]:
    """Advisory warning when the estimated KV cache is tight on this node."""
    if memory_gb is None or memory_gb <= 0:
        return None
    kv_gib = (max_slots * ctx * KV_BYTES_PER_TOKEN_PER_SLOT) / float(2**30)
    limit_gib = float(memory_gb) * KV_MEMORY_FRACTION_LIMIT
    if kv_gib <= limit_gib:
        return None
    pct = int(round(KV_MEMORY_FRACTION_LIMIT * 100))
    return (
        f"memory advisory: estimated KV cache ~{kv_gib:.1f} GiB at {max_slots} slot(s) "
        f"x {ctx} ctx exceeds ~{limit_gib:.1f} GiB ({pct}% of {memory_gb:g} GB) on this "
        f"node - tight; consider fewer --max-slots, a smaller --ctx, or quantized KV "
        f"(swap risk)."
    )


def resolve_launch_config(
    args: argparse.Namespace,
    token_reader: Optional[Callable[[str], Tuple[Optional[str], Optional[str]]]] = None,
) -> Dict[str, Any]:
    """Resolve the full launch plan from flags + saved lan-node.json defaults.

    Fail-closed: every field is validated; unsupported engines, malformed
    hosts, and missing models raise LanNodeError. `token_reader` is an
    indirection so legacy wrapper callers can keep their own token source.
    """
    saved = _ln.load_lan_node_config() or {}
    warnings: List[str] = []
    reader = token_reader or _read_server_token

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

    memory_gb = _ln.normalize_memory_gb(saved.get("memory_gb"))
    kv_advisory = _kv_memory_advisory(max_slots, ctx, memory_gb)
    if kv_advisory:
        warnings.append(kv_advisory)

    auth_env_raw = args.auth_token_env or saved.get("auth_token_env") or DEFAULT_AUTH_TOKEN_ENV
    auth_env = _ln.validate_env_name(str(auth_env_raw))

    model = args.model if args.model is not None else str(saved.get("model_path") or "")
    model = model.strip()
    if not model and engine == "llama-cpp":
        model = str(_ln.detect_default_gguf_model() or "").strip()
    if engine != "ollama" and not model:
        raise _ln.LanNodeError(
            f"--model is required for engine '{engine}' (or save model_path via `howl node init`)"
        )

    token_value, token_source = reader(auth_env)
    token_fp = _ln.token_fingerprint(token_value)

    env_overrides: Dict[str, str] = {}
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
        bin_name = sys.executable
    elif engine == "vllm":
        display_cmd = [
            sys.executable,
            "-m",
            "vllm.entrypoints.openai.api_server",
            "--model",
            model,
            "--host",
            host,
            "--port",
            str(port),
            "--max-num-seqs",
            str(max_slots),
            "--max-model-len",
            str(ctx),
        ]
        exec_cmd = list(display_cmd)
        if token_value:
            display_cmd.extend(["--api-key", "[REDACTED]"])
            exec_cmd.extend(["--api-key", token_value])
        bin_name = sys.executable
    elif engine == "basalt":
        if token_value:
            warnings.append(
                f"basalt serve does not enforce bearer auth natively; protect port {port} with Tailscale ACLs or a local proxy."
            )
        display_cmd = [
            "basalt",
            "serve",
            model,
            "--host",
            host,
            "--port",
            str(port),
            "--max-running",
            str(max_slots),
            "--max-context",
            str(ctx),
        ]
        exec_cmd = list(display_cmd)
        bin_name = "basalt"
    else:  # ollama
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
        "memory_gb": memory_gb,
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
        description="Fail-closed hardware-neutral local / LAN inference server "
        "launcher (stdlib only)."
    )
    parser.add_argument(
        "--engine",
        default=None,
        help=(
            "Inference backend: llama-cpp (default), mlx-lm (or mlx), vllm, "
            f"basalt, or ollama (saved/auto-detected engine wins when omitted)"
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model ID or local model path (GGUF/MLX/Basalt/vLLM identifier)",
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
        help=(
            f"Concurrency cap clamped 1..{_ln.MAX_SLOTS_CEILING} "
            f"(default: {DEFAULT_MAX_SLOTS}; hardware-safe value saved by `lan-node.py init`)"
        ),
    )
    parser.add_argument(
        "--ctx",
        type=int,
        default=None,
        help=(
            f"KV-safe context ceiling (default: {DEFAULT_CTX}; "
            f"hardware-safe value saved by `lan-node.py init`)"
        ),
    )
    parser.add_argument(
        "--auth-token-env",
        "--token-env",
        dest="auth_token_env",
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
        "--replace-existing",
        action="store_true",
        help="Safely stop your own existing known inference/PackWire server(s) holding the target port",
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


def main(
    argv: Optional[List[str]] = None,
    *,
    config_resolver: Optional[Callable[[argparse.Namespace], Dict[str, Any]]] = None,
    program_name: str = DEFAULT_PROGRAM_NAME,
) -> int:
    """Launch (or --dry-run) the compute server.

    `config_resolver` / `program_name` are indirections for the legacy
    m4-lan-server.py wrapper so its module-level `_read_server_token` patch
    point and `[m4-lan-server]` log prefix keep working.
    """
    tag = f"[{program_name}]"
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = (config_resolver or resolve_launch_config)(args)
    except _ln.LanNodeError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"{tag} ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    for warn in cfg["warnings"]:
        print(f"{tag} WARNING: {warn}", file=sys.stderr)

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
            "memory_gb": cfg["memory_gb"],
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
                f"{tag} dry-run engine={cfg['engine']} host={cfg['host']} "
                f"port={cfg['port']} max_slots={cfg['max_slots']} ctx={cfg['ctx']} "
                f"auth_env={cfg['auth_token_env']} auth_set={int(cfg['auth_set'])} "
                f"auth_fingerprint={cfg['auth_fingerprint'] or '<none>'}"
            )
            print(f"{tag} command: {_format_cmd_shell(cfg['display_cmd'])}")
            if cfg["env_overrides"]:
                pairs = " ".join(f"{k}={shlex.quote(v)}" for k, v in cfg["env_overrides"].items())
                print(f"{tag} env: {pairs}")
            if cfg["engine"] == "ollama" and cfg["model"]:
                print(
                    f"{tag} note: pull/preload model with: ollama run {shlex.quote(cfg['model'])}"
                )
        return EXIT_OK

    if shutil.which(cfg["bin_name"]) is None:
        print(
            f"{tag} ERROR: required binary '{cfg['bin_name']}' not found in PATH",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    ts_ip = _ln.detect_tailscale_ipv4()
    conflicts = _preflight.check_ports_preflight(
        tcp_ports=[cfg["port"]],
        tailscale_ip=ts_ip,
    )
    if conflicts:
        if not getattr(args, "replace_existing", False):
            print(
                f"{tag} ERROR: {_preflight.format_conflict_error(conflicts, transport='http')}",
                file=sys.stderr,
            )
            return EXIT_ERROR
        try:
            stopped = _preflight.replace_existing_listeners(conflicts)
        except _preflight.PortPreflightError as exc:
            print(f"{tag} ERROR: {exc}", file=sys.stderr)
            return EXIT_ERROR
        for entry in stopped:
            ports_txt = ", ".join(entry.get("ports") or [])
            print(
                f"{tag} stopped existing {entry.get('process_name') or 'server'} "
                f"(PID {entry['pid']}) holding {ports_txt}",
                file=sys.stderr,
            )

    env = os.environ.copy()
    env.update(cfg["env_overrides"])
    print(
        f"{tag} starting engine={cfg['engine']} host={cfg['host']} "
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