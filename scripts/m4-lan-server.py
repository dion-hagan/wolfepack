#!/usr/bin/env python3
"""m4-lan-server.py — DEPRECATED thin wrapper around scripts/compute-server.py.

v1.5.0 moved the launcher logic into the hardware-neutral
``scripts/compute-server.py`` (engines: llama-cpp, mlx-lm, vllm, basalt,
ollama; 1..16 slot ceiling; KV-cache memory advisories; the same fail-closed
host/token invariants). This wrapper is kept only for backward compatibility:
existing callers that invoke ``scripts/m4-lan-server.py`` keep working and
delegate every flag to compute-server.py.

Historical note: this script originally targeted the Apple M4 Pro (48 GB
unified memory) running Qwen4-35B-A3B (4-bit MLX or Q4_K_M GGUF), with
DEFAULT_MAX_SLOTS=2 and DEFAULT_CTX=65536. Those sizing values remain the
auto-detected defaults for a 48 GB unified-memory node; every engine and the
1..16 slot ceiling now apply hardware-neutrally.

Deprecation: a one-line note is printed to stderr on non-JSON invocations
(JSON stdout stays 100% clean for automation). New code should call
``scripts/compute-server.py`` directly (or ``howl node serve``).
"""

from __future__ import annotations

import argparse
import importlib.util
import pathlib
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent


def _load_compute_server_module():
    path = SCRIPT_DIR / "compute-server.py"
    spec = importlib.util.spec_from_file_location("compute_server_shared", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_cs = _load_compute_server_module()
# lan-node shared module (host validation, token store, clamping helpers).
_ln = _cs._ln

PROGRAM_NAME = "m4-lan-server"

# Legacy public surface (values live in compute-server.py; re-exported here so
# existing callers and tests keep importing them from this module).
DEFAULT_MAX_SLOTS = _cs.DEFAULT_MAX_SLOTS
DEFAULT_CTX = _cs.DEFAULT_CTX
DEFAULT_PORT = _cs.DEFAULT_PORT
DEFAULT_HOST = _cs.DEFAULT_HOST
DEFAULT_ENGINE = _cs.DEFAULT_ENGINE
DEFAULT_AUTH_TOKEN_ENV = _cs.DEFAULT_AUTH_TOKEN_ENV

EXIT_OK = _cs.EXIT_OK
EXIT_ERROR = _cs.EXIT_ERROR
EXIT_CONFIG_ERROR = _cs.EXIT_CONFIG_ERROR


def _read_server_token(auth_env: str) -> Tuple[Optional[str], Optional[str]]:
    """Read token from env or OS secret store (including macOS Keychain).

    Kept at module level so legacy callers/tests can patch this module's
    token source; resolve_launch_config() wires it into compute-server.
    """
    return _ln.read_token(auth_env)


def resolve_launch_config(args: argparse.Namespace) -> Dict[str, Any]:
    """Legacy entry point: delegate to compute-server with this module's token reader."""
    return _cs.resolve_launch_config(args, token_reader=_read_server_token)


def build_parser() -> argparse.ArgumentParser:
    return _cs.build_parser()


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "json", False):
        print(
            f"[{PROGRAM_NAME}] NOTE: deprecated - this script now delegates to "
            f"scripts/compute-server.py (hardware-neutral launcher); prefer "
            f"`python scripts/compute-server.py` or `howl node serve`.",
            file=sys.stderr,
        )
    return _cs.main(argv, config_resolver=resolve_launch_config, program_name=PROGRAM_NAME)


if __name__ == "__main__":
    raise SystemExit(main())