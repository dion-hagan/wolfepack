#!/usr/bin/env python3
"""Inspect, validate token budgets, and sync bounded USER.md + MEMORY.md across providers.

Usage:
    python scripts/sync-memory.py            # Sync USER.md + MEMORY.md to Claude, Antigravity, Codex
    python scripts/sync-memory.py --status   # Print token budgets & sync status
    python scripts/sync-memory.py --check    # Exit 1 if over budget or out of sync
    python scripts/sync-memory.py --dry-run  # Preview sync without writing files
    python scripts/sync-memory.py --json     # JSON output
    python scripts/sync-memory.py --targets claude,codex --all-targets

``--status`` / ``--check`` are pure reads (they never create the canonical
store); every path accepts an explicit override so the tool runs fully
isolated against temp directories.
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


def _opt_path(value: str) -> pathlib.Path | None:
    """Resolve a CLI path override; an empty string means "not provided"."""
    cleaned = (value or "").strip()
    return pathlib.Path(cleaned).expanduser() if cleaned else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage WolfePack bounded USER.md + MEMORY.md")
    parser.add_argument("--status", action="store_true", help="Show token budgets and sync status")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any file is over budget or drifted")
    parser.add_argument("--dry-run", action="store_true", help="Preview sync without writing files")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")
    parser.add_argument("--repo", default=str(REPO_DIR), help="Path to the wolfepack checkout (default: this repo)")
    parser.add_argument("--home", default="", help="Override the home directory used for ~/.wolfepack and provider lookup")
    parser.add_argument("--memory-dir", default="", help="Override the canonical memory directory (default: <home>/.wolfepack/memory)")
    parser.add_argument("--claude-home", default="", help="Override ~/.claude (Claude Code rules target)")
    parser.add_argument("--gemini-config", default="", help="Override ~/.gemini/config (Antigravity plugin target)")
    parser.add_argument("--codex-home", default="", help="Override ~/.codex (Codex AGENTS.md target)")
    parser.add_argument(
        "--targets",
        action="append",
        help="Comma-separated provider list (claude,antigravity,codex). Defaults to claude, antigravity, and codex when detected.",
    )
    parser.add_argument("--all-targets", action="store_true", help="Include every provider even if its directory does not exist yet")
    args = parser.parse_args(argv)

    overrides: dict = {
        "home_dir": _opt_path(args.home),
        "claude_home": _opt_path(args.claude_home),
        "gemini_config": _opt_path(args.gemini_config),
        "codex_home": _opt_path(args.codex_home),
        "targets": args.targets,
        "all_targets": args.all_targets,
        "repo_dir": pathlib.Path(args.repo).expanduser(),
    }
    mem_dir = _opt_path(args.memory_dir)

    try:
        if args.status or args.check:
            # initialize=False keeps --status/--check pure reads: nothing is
            # created on disk even when the canonical store does not exist yet.
            st = _memory.get_memory_state(mem_dir, initialize=False, **overrides)
            res = None
        else:
            st = None
            res = _memory.sync_memory_to_providers(mem_dir, dry_run=args.dry_run, **overrides)
    except (ValueError, OSError) as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[sync-memory] Error: {exc}", file=sys.stderr)
        return 1

    if args.status or args.check:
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
