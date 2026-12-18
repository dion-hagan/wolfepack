#!/usr/bin/env python3
"""Propose a new or refined WolfePack skill into the WolfeDen review queue.

Agents call this after solving a recurring multi-step workflow or setup snag so
the human owner can review, edit, and 1-click Approve & Sync across Claude Code,
Antigravity, and Codex in WolfeDen's Memory & Skill Curator tab.

Usage:
    python scripts/propose-skill.py --name fix-vllm-port \
        --description "Recover cleanly when local vLLM port 8100 is bound" \
        --reason "Hit twice on Windows dev box" \
        --file draft-skill.md
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import skill_curator as _curator  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Queue a draft skill proposal for WolfeDen review")
    parser.add_argument("--name", required=True, help="Skill name in kebab-case")
    parser.add_argument("--description", default="", help="Short description of when to use the skill")
    parser.add_argument("--reason", default="", help="Why this skill is worth keeping")
    parser.add_argument("--by", default="agent", help="Proposer name or role (e.g. wolfe, sara, pup)")
    parser.add_argument("--session", default=os.environ.get("WOLFEDEN_THREAD_ID", ""), help="Source thread ID")
    parser.add_argument("--file", default="", help="Path to draft SKILL.md body file")
    parser.add_argument("--body", default="", help="Inline SKILL.md markdown body")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")
    args = parser.parse_args(argv)

    content = args.body
    if args.file:
        p = pathlib.Path(args.file)
        if not p.is_file():
            print(f"Error: file not found: {p}", file=sys.stderr)
            return 1
        content = p.read_text(encoding="utf-8")
    if not content.strip():
        print("Error: provide --file <path> or --body <markdown>", file=sys.stderr)
        return 1

    try:
        prop = _curator.create_proposal(
            name=args.name,
            description=args.description,
            content=content,
            reason=args.reason,
            source_session_id=args.session,
            proposed_by=args.by,
            repo_dir=REPO_DIR,
        )
    except ValueError as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(prop, indent=2))
    else:
        kind = "update" if prop["is_update"] else "new skill"
        print(f"Queued {kind} proposal '{prop['name']}' ({prop['id']}).")
        print("Review & approve in WolfeDen -> Memory tab -> Skill Proposal Queue.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
