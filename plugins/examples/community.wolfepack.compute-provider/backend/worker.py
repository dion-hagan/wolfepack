"""Reference example worker: Compute Provider (community.wolfepack.compute-provider).

Minimal stdlib-only WolfeDen plugin worker. The host spawns this file and
speaks newline-delimited JSON-RPC 2.0 over stdio. stdout carries protocol
frames only -- write logs to stderr.

    host -> worker:  {"jsonrpc": "2.0", "id": 1, "method": "init", "params": {}}
    worker -> host:  {"jsonrpc": "2.0", "id": 1, "result": {"ok": true}}

Surface RPC methods are declared as ``rpc:<name>`` in the manifest and may
arrive here with or without the ``rpc:`` prefix; both spellings are accepted.
This stub returns canned data: no network, no secrets, no host paths.
"""

from __future__ import annotations

import json
import sys

PLUGIN_ID = "community.wolfepack.compute-provider"
DEMO_METHOD = "engine.health"


class _UnknownMethod(Exception):
    """Raised for methods this stub does not implement."""


def _send(frame: dict) -> None:
    sys.stdout.write(json.dumps(frame, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _run_demo(method: str, params: dict) -> dict:
    """Canned health-check response for the compute provider."""
    return {
        "ok": True,
        "method": method,
        "healthy": True,
        "provider": "local-build-engine",
        "params": params,
        "stub": True,
    }


def _handle(method: str, params: dict) -> dict:
    if method.startswith("rpc:"):
        method = method[len("rpc:"):]
    if method == "init":
        return {"ok": True, "plugin": PLUGIN_ID}
    if method == "ping":
        return {"pong": True}
    if method == DEMO_METHOD:
        return _run_demo(method, params)
    raise _UnknownMethod(method)


def main() -> None:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        mid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}
        try:
            result = _handle(method, params)
        except _UnknownMethod:
            if mid is not None:
                _send({"jsonrpc": "2.0", "id": mid,
                       "error": {"code": -32601, "message": "unknown method"}})
        except Exception:
            sys.stderr.write("worker: unexpected error\n")
            if mid is not None:
                _send({"jsonrpc": "2.0", "id": mid,
                       "error": {"code": -32603, "message": "internal error"}})
        else:
            if mid is not None:
                _send({"jsonrpc": "2.0", "id": mid, "result": result})


if __name__ == "__main__":
    main()