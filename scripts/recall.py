#!/usr/bin/env python3
"""CLI for WolfePack cross-session transcript recall (SQLite FTS5).

Queries live WolfeDen first if reachable, and falls back directly to the local
SQLite FTS5 index (``~/.claude/wolfeden-recall.sqlite``) when offline.

Usage:
    python scripts/recall.py "vLLM timeout"
    python scripts/recall.py "Bunny CDN" --provider antigravity --limit 10
    python scripts/recall.py --reindex
    python scripts/recall.py --status --json
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import recall as _recall  # noqa: E402


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None, timeout: float = 4.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Search past WolfePack conversations across all providers")
    parser.add_argument("query", nargs="*", help="Search keywords or quoted phrase")
    parser.add_argument("--provider", default="", help="Filter by provider (claude, antigravity, codex, openrouter)")
    parser.add_argument("--project", default="", help="Filter by project name substring")
    parser.add_argument("--role", default="", help="Filter by message role (user, assistant, tool)")
    parser.add_argument("--limit", type=int, default=15, help="Max results (default: 15)")
    parser.add_argument("--reindex", action="store_true", help="Refresh the FTS5 index before searching")
    parser.add_argument("--force", action="store_true", help="Force full reindex (with --reindex)")
    parser.add_argument("--status", action="store_true", help="Show index stats")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    parser.add_argument("--url", default=os.environ.get("WOLFEDEN_URL", "http://127.0.0.1:4100"), help="WolfeDen base URL")
    args = parser.parse_args(argv)

    base_url = (args.url or "http://127.0.0.1:4100").rstrip("/")

    if args.reindex:
        try:
            res = _http_json(f"{base_url}/api/recall/reindex", method="POST", payload={"force": args.force}, timeout=60.0)
        except Exception:
            import server as _server  # noqa: E402
            res = _server._run_recall_reindex(force=args.force)
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"Reindexed {res.get('indexed', 0)} session(s), skipped {res.get('skipped', 0)} "
                f"({res.get('total_sessions', 0)} total sessions, {res.get('total_messages', 0)} messages)."
            )
        if not args.query and not args.status:
            return 0

    if args.status and not args.query:
        st = _recall.RecallIndex().status()
        if args.as_json:
            print(json.dumps(st, indent=2))
        else:
            print(f"Recall DB: {st['db_path']}")
            print(f"Sessions:  {st['total_sessions']}  |  Messages: {st['total_messages']}  |  FTS5: {st['fts']}")
            print(f"Updated:   {st.get('last_indexed_at') or 'never'}")
        return 0

    query_str = " ".join(args.query).strip()
    if not query_str:
        parser.print_help()
        return 1

    result = None
    try:
        qs = urllib.parse.urlencode(
            {
                "q": query_str,
                "provider": args.provider,
                "project": args.project,
                "role": args.role,
                "limit": str(args.limit),
            }
        )
        result = _http_json(f"{base_url}/api/recall/search?{qs}", timeout=5.0)
    except Exception:
        idx = _recall.RecallIndex()
        result = idx.search(
            query_str,
            provider=args.provider,
            project=args.project,
            role=args.role,
            limit=args.limit,
        )

    if args.as_json:
        print(json.dumps(result, indent=2))
        return 0

    hits = result.get("results") or []
    if not hits:
        print(f"No matches for {query_str!r}. Run with --reindex to refresh transcripts.")
        return 0

    print(f"Found {len(hits)} match(es) for {query_str!r} ({result.get('match_mode', 'exact')}):\n")
    for i, h in enumerate(hits, 1):
        snippet = (h.get("snippet") or "").replace("[[", "[").replace("]]", "]").replace("\n", " ")
        print(f"{i}. [{h.get('provider_id') or h.get('source')}] {h.get('title')}  ({h.get('session_id')})")
        if h.get("ts") or h.get("project"):
            print(f"   {h.get('project') or ''}  {h.get('ts') or ''}  role={h.get('role')}")
        print(f"   {snippet[:240]}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
