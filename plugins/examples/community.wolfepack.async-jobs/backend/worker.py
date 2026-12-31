"""Reference example worker: Async Jobs (community.wolfepack.async-jobs).

Minimal stdlib-only WolfeDen plugin worker. The host spawns this file and
speaks newline-delimited JSON-RPC 2.0 over stdio. stdout carries protocol
frames only -- write logs to stderr.

    host -> worker:  {"jsonrpc": "2.0", "id": 1, "method": "init", "params": {}}
    worker -> host:  {"jsonrpc": "2.0", "id": 1, "result": {"ok": true}}

Job RPC methods are declared as ``rpc:<name>`` in ``contributes.jobs`` and may
arrive here with or without the ``rpc:`` prefix; both spellings are accepted.
The Core job runner (not this worker) owns the queue, lane scheduling,
retries, cancellation and SSE progress -- the worker only executes one
scoped call per job. This stub returns canned data: no network, no secrets,
no host paths.
"""

from __future__ import annotations

import json
import sys

PLUGIN_ID = "community.wolfepack.async-jobs"
DEMO_METHODS = ("build_export_digest", "prune_cache")


class _UnknownMethod(Exception):
    """Raised for methods this stub does not implement."""


def _send(frame: dict) -> None:
    sys.stdout.write(json.dumps(frame, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _run_demo(method: str, params: dict) -> dict:
    """Canned response for a declared async job RPC call."""
    return {
        "ok": True,
        "method": method,
        "plugin": PLUGIN_ID,
        "params": params,
        "entries": 0,
        "stub": True,
    }


def _handle(method: str, params: dict) -> dict:
    if method.startswith("rpc:"):
        method = method[len("rpc:"):]
    if method == "init":
        return {"ok": True, "plugin": PLUGIN_ID}
    if method == "ping":
        return {"pong": True}
    if method in DEMO_METHODS:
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