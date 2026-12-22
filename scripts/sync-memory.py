#!/usr/bin/env python3
"""Inspect, validate token budgets, and sync bounded USER.md + MEMORY.md + RULES.md across providers.

Usage:
    python scripts/sync-memory.py            # Sync USER.md + MEMORY.md + RULES.md to Claude, Antigravity, Codex
    python scripts/sync-memory.py --status   # Print token budgets & sync status
    python scripts/sync-memory.py --check    # Exit 1 if over budget or out of sync
    python scripts/sync-memory.py --dry-run  # Preview sync without writing files
    python scripts/sync-memory.py --json     # JSON output
    python scripts/sync-memory.py --targets claude,codex --all-targets
    python scripts/sync-memory.py --list-rules
    python scripts/sync-memory.py --add-rule "Prefer uv over pip" [--rule-date YYYY-MM-DD] [--rule-match KEY]
    python scripts/sync-memory.py --remove-rule "Prefer uv"
    python scripts/sync-memory.py --reset-defaults [rules|user|memory|all]  # default: all
    python scripts/sync-memory.py --clear [rules|user|memory|all]           # default: all

``--status`` / ``--check`` / ``--list-rules`` are pure reads (they never create
the canonical store); ``--add-rule`` / ``--remove-rule`` mutate ``RULES.md`` and
fan out to providers unless ``--no-sync`` is given. ``--reset-defaults`` resets
the memory docs (one kind, or all) to the repo-default ``templates/memory/*``
starter templates; ``--clear`` replaces them with minimal clean header stubs.
Both snapshot every existing non-empty doc to ``<memory_dir>/backups/`` first,
refuse ``--dry-run``, and are mutually exclusive with each other. Every path
accepts an explicit override so the tool runs fully isolated against temp
directories.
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
    parser = argparse.ArgumentParser(
        description="Manage WolfePack bounded USER.md + MEMORY.md + RULES.md"
    )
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
    parser.add_argument("--add-rule", default=None, help="Add or update a dated rule in RULES.md, then fan out to providers")
    parser.add_argument("--remove-rule", default=None, help="Remove matching rule(s) from RULES.md, then fan out to providers")
    parser.add_argument("--rule-date", default="", help="Date (YYYY-MM-DD) override for --add-rule (default: today, UTC)")
    parser.add_argument("--rule-match", default="", help="Match key for in-place replacement with --add-rule")
    parser.add_argument("--no-sync", action="store_true", help="With --add-rule/--remove-rule: update RULES.md without fanning out to providers")
    parser.add_argument("--list-rules", action="store_true", help="Print the RULES.md + USER.md rules ledger (pure read)")
    reset_group = parser.add_mutually_exclusive_group()
    reset_group.add_argument(
        "--reset-defaults",
        nargs="?",
        const="all",
        choices=["rules", "user", "memory", "all"],
        default=None,
        help="Reset RULES.md/USER.md/MEMORY.md (or one kind; default: all) to the repo-default templates, backing up existing content first",
    )
    reset_group.add_argument(
        "--clear",
        nargs="?",
        const="all",
        choices=["rules", "user", "memory", "all"],
        default=None,
        help="Clear RULES.md/USER.md/MEMORY.md (or one kind; default: all) to minimal clean header stubs, backing up existing content first",
    )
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

    def _fail(message: str) -> int:
        if args.as_json:
            print(json.dumps({"ok": False, "error": message}, indent=2))
        else:
            print(f"[sync-memory] Error: {message}", file=sys.stderr)
        return 1

    # Repo-default reset / clear commands (wp-36c.3): one-shot mutations handled
    # up front; they never fall through to the plain-sync path.
    if args.reset_defaults is not None or args.clear is not None:
        chosen = "--reset-defaults" if args.reset_defaults is not None else "--clear"
        rules_clashes = [
            name
            for name, on in (
                ("--list-rules", args.list_rules),
                ("--add-rule", args.add_rule is not None),
                ("--remove-rule", args.remove_rule is not None),
            )
            if on
        ]
        if rules_clashes:
            return _fail(f"{chosen} cannot be combined with " + ", ".join(rules_clashes))
        if args.status or args.check:
            return _fail(f"{chosen} cannot be combined with --status/--check")
        if args.dry_run:
            # Mutating commands refuse rather than write anything under --dry-run.
            return _fail(
                f"{chosen} mutates memory docs and cannot run with --dry-run;"
                " re-run without --dry-run to apply, or use --status to inspect"
            )
        target_kind = args.reset_defaults if args.reset_defaults is not None else args.clear
        reset_mode = "default" if args.reset_defaults is not None else "clear"
        try:
            result = _memory.reset_memory_doc(
                target_kind,
                mode=reset_mode,
                memory_dir=mem_dir,
                home=overrides["home_dir"],
                auto_sync=False,
            )
            if not args.no_sync:
                sync_base = pathlib.Path(result["memory_dir"])
                result["sync"] = _memory.sync_memory_to_providers(
                    sync_base, **overrides
                )
        except (ValueError, OSError) as exc:  # BudgetExceededError is a ValueError
            return _fail(str(exc))
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            verb = "Reset" if reset_mode == "default" else "Cleared"
            print(f"{verb} {len(result['reset'])} memory doc(s) ({reset_mode}):")
            for item in result["reset"]:
                note = " (backed up)" if item["backed_up"] else ""
                print(
                    f"  - {item['kind']}: {item['path']}"
                    f" ({item['tokens']} / {item['budget']} tokens){note}"
                )
            for doc_kind, backup_path in result["backups"].items():
                print(f"  backup: {doc_kind} -> {backup_path}")
            synced = result.get("sync")
            if args.no_sync:
                print("Providers not updated (--no-sync); re-run sync-memory.py to fan out.")
            elif synced:
                print(f"Fanned out to {len(synced['written'])} provider(s):")
                for w in synced["written"]:
                    print(f"  - {w['provider']}: {w['path']} ({w['mode']})")
        return 0

    # Rules-ledger commands (--list-rules / --add-rule / --remove-rule) are
    # handled up front and never fall through to the plain-sync path.
    chosen_rules = [
        name
        for name, on in (
            ("--list-rules", args.list_rules),
            ("--add-rule", args.add_rule is not None),
            ("--remove-rule", args.remove_rule is not None),
        )
        if on
    ]
    if chosen_rules:
        if len(chosen_rules) > 1:
            return _fail(
                "combine at most one rules-ledger command: " + ", ".join(chosen_rules)
            )
        if args.status or args.check:
            return _fail(f"{chosen_rules[0]} cannot be combined with --status/--check")
        try:
            if args.list_rules:
                # Pure read: never creates the canonical store.
                ledger = _memory.read_rules_ledger(mem_dir, home_dir=overrides["home_dir"])
                if args.as_json:
                    print(json.dumps(ledger, indent=2))
                else:
                    state = "exists" if ledger["exists"] else "missing"
                    print(f"Rules ledger: {ledger['path']} ({state})")
                    print(
                        f"  RULES.md:  {ledger['tokens']:4d} / {ledger['budget']} tokens"
                        f" [{ledger['status']}]"
                    )
                    print(f"  Entries ({len(ledger['entries'])}):")
                    for e in ledger["entries"]:
                        print(f"    {e['raw']}")
                    if ledger["user_rules_entries"]:
                        print(f"  USER.md rules ({len(ledger['user_rules_entries'])}):")
                        for e in ledger["user_rules_entries"]:
                            print(f"    {e['raw']}")
                return 0
            if args.dry_run:
                # --add-rule/--remove-rule mutate RULES.md: refuse rather than
                # write anything under --dry-run.
                return _fail(
                    f"{chosen_rules[0]} mutates RULES.md and cannot run with --dry-run;"
                    " re-run without --dry-run to apply, or use --list-rules to inspect"
                )
            if args.add_rule is not None:
                result = _memory.upsert_rule_entry(
                    args.add_rule,
                    date=args.rule_date or None,
                    match=args.rule_match or None,
                    mem_dir=mem_dir,
                    home_dir=overrides["home_dir"],
                )
            else:
                result = _memory.remove_rule_entry(
                    args.remove_rule,
                    mem_dir=mem_dir,
                    home_dir=overrides["home_dir"],
                )
            synced = None
            should_sync = not args.no_sync and (
                args.add_rule is not None or result.get("removed_count", 0) > 0
            )
            if should_sync:
                synced = _memory.sync_memory_to_providers(
                    pathlib.Path(result["path"]).parent, **overrides
                )
        except (ValueError, OSError) as exc:  # BudgetExceededError is a ValueError
            return _fail(str(exc))
        if args.as_json:
            payload = dict(result)
            if synced is not None:
                payload["sync"] = synced
            print(json.dumps(payload, indent=2))
        else:
            if args.add_rule is not None:
                verb = "Updated" if result["action"] == "updated" else "Added"
                print(
                    f"{verb} rule in {result['path']} ({len(result['entries'])} entries,"
                    f" {result['tokens']} / {result['budget']} tokens [{result['status']}]):"
                )
                print(f"  {result['entry']['raw']}")
                trimmed = result["trimmed_count"]
                if trimmed:
                    plural = "y" if trimmed == 1 else "ies"
                    print(
                        f"  note: trimmed {trimmed} oldest entr{plural} past the entry cap"
                    )
            else:
                removed = result["removed_count"]
                if removed:
                    print(
                        f"Removed {removed} rule(s) from {result['path']}"
                        f" ({len(result['entries'])} remaining)."
                    )
                else:
                    print(f"No matching rules in {result['path']}; ledger unchanged.")
            if synced is not None:
                print(f"Fanned out to {len(synced['written'])} provider(s):")
                for w in synced["written"]:
                    print(f"  - {w['provider']}: {w['path']} ({w['mode']})")
            elif args.no_sync:
                print("Providers not updated (--no-sync); re-run sync-memory.py to fan out.")
        return 0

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
        over_budget = (
            st["user"]["status"] == "over"
            or st["memory"]["status"] == "over"
            or st["rules"]["status"] == "over"
        )
        drifted = not st["sync"]["in_sync"]
        if args.as_json:
            print(json.dumps(st, indent=2))
        else:
            u = st["user"]
            m = st["memory"]
            r = st["rules"]
            print(f"Memory dir: {st['memory_dir']}")
            print(f"  USER.md:   {u['tokens']:4d} / {u['budget']} tokens ({u['pct']}%) [{u['status']}]")
            print(f"  MEMORY.md: {m['tokens']:4d} / {m['budget']} tokens ({m['pct']}%) [{m['status']}]")
            print(f"  RULES.md:  {r['tokens']:4d} / {r['budget']} tokens ({r['pct']}%) [{r['status']}]")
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
