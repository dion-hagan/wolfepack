"""Reference example hook stub (hooks.runtime surface).

The host invokes plugin hook scripts with a JSON payload on stdin and reads
the exit code: 0 means allow, non-zero means block (details vary by hook
point). This stub logs the event it saw to stderr and allows everything.

Priority 10 keeps it behind the immutable Gate 0 hooks, which always run at
priority 0 and cannot be replaced by a plugin.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event = str(payload.get("event") or payload.get("hook_event_name") or "unknown")
    sys.stderr.write(f"demo-hook: saw event {event}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())