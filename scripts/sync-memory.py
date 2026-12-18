#!/usr/bin/env python3
"""Inspect, validate token budgets, and sync bounded USER.md + MEMORY.md across providers.

Usage:
    python scripts/sync-memory.py            # Sync USER.md + MEMORY.md to Claude, Antigravity, Codex
    python scripts/sync-memory.py --status   # Print token budgets & sync status
    python scripts/sync-memory.py --check    # Exit 1 if over budget or out of sync
    python scripts/sync-memory.py --json     # JSON output
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import memory_store as _memory  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage WolfePack bounded USER.md + MEMORY.md")
    parser.add_argument("--status", action="store_true", help="Show token budgets and sync status")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any file is over budget or drifted")
    parser.add_argument("--dry-run", action="store_true", help="Preview sync without writing files")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")
    args = parser.parse_args(argv)

    if args.status or args.check:
        st = _memory.get_memory_state()
        over_budget = st["user"]["status"] == "over" or st["memory"]["status"] == "over"
        drifted = not st["sync"]["in_sync"]
        if args.as_json:
            print(json.dumps(st, indent=2))
        else:
            u = st["user"]
            m = st["memory"]
            print(f"Memory dir: {st['memory_dir']}")
            print(f"  USER.md:   {u['tokens']:4d} / {u['budget']} tokens ({u['pct']}%) [{u['status']}]")
            print(f"  MEMORY.md: {m['tokens']:4d} / {m['budget']} tokens ({m['pct']}%) [{m['status']}]")
            print(f"  Sync:      {'in sync' if st['sync']['in_sync'] else 'DRIFT DETECTED'}")
            for p in st["sync"]["providers"]:
                if p["active"]:
                    print(f"    - {p['provider']}: {p['status']} ({p['path']})")
        if args.check and (over_budget or drifted):
            return 1
        return 0

    res = _memory.sync_memory_to_providers(dry_run=args.dry_run)
    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        mode = "DRY RUN" if args.dry_run else "Synced"
        print(f"{mode} bounded memory to {len(res['written'])} provider(s):")
        for w in res["written"]:
            print(f"  - {w['provider']}: {w['path']} ({w['mode']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
