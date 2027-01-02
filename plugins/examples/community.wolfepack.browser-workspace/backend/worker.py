"""Reference example worker: Browser Workspace Dock (community.wolfepack.browser-workspace).

Minimal stdlib-only WolfeDen plugin worker. The host spawns this file and
speaks newline-delimited JSON-RPC 2.0 over stdio. stdout carries protocol
frames only -- write logs to stderr.

    host -> worker:  {"jsonrpc": "2.0", "id": 1, "method": "init", "params": {}}
    worker -> host:  {"jsonrpc": "2.0", "id": 1, "result": {"ok": true}}

This stub returns canned data only: no network, no secrets, no host paths,
and no real browser launch.
"""

from __future__ import annotations

import json
import sys

PLUGIN_ID = "community.wolfepack.browser-workspace"


class _UnknownMethod(Exception):
    """Raised for methods this stub does not implement."""


def _send(frame: dict) -> None:
    sys.stdout.write(json.dumps(frame, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _handle(method: str, params: dict) -> dict:
    if method.startswith("rpc:"):
        method = method[len("rpc:"):]
    if method == "init":
        return {"ok": True, "plugin": PLUGIN_ID}
    if method == "ping":
        return {"pong": True}
    if method == "status":
        return {
            "ok": True,
            "slot": "workspace.dock",
            "contract": "browser.session",
            "state": "idle",
            "stub": True,
            "echo": params,
        }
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
