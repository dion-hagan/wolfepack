---
name: recall
description: Search past WolfePack conversations across Claude Code, Antigravity (Neon), Codex, and packrun Pups using the local SQLite FTS5 index before asking the user to repeat prior decisions, fixes, or context.
---

# Cross-Session Transcript Recall (`recall`)

Use this skill whenever a task references a past conversation, an earlier bug fix, a previous architectural decision, or context from another provider (Claude, Antigravity/Gemini, Codex, or a `packrun` Pup).

## Quick Usage

Run the local FTS5 recall CLI (works online via WolfeDen or offline against `~/.claude/wolfeden-recall.sqlite`):

```bash
python C:/code/wolfepack/scripts/recall.py "<keywords or quoted phrase>"
```

Useful flags:

```bash
# Filter by provider (claude, antigravity, codex, openrouter)
python C:/code/wolfepack/scripts/recall.py "vLLM timeout" --provider claude

# Filter by project or role (user, assistant, tool)
python C:/code/wolfepack/scripts/recall.py "Bunny CDN" --project dual-video-wall --limit 10

# Refresh the incremental FTS5 index first if searching very recent threads
python C:/code/wolfepack/scripts/recall.py --reindex "recent fix"

# JSON output for programmatic use
python C:/code/wolfepack/scripts/recall.py "auto-compact" --json
```

If `howl` is on PATH, you can also run `howl recall "<query>"`.

## Rules

1. **Search before asking the owner to repeat history.** One fast FTS5 lookup takes milliseconds and saves tokens compared to scanning raw transcript files.
2. **Keep results concise.** Summarize only the relevant decision, file path, or fix you found and cite the session title/ID.
3. **Never paste secrets.** Recall only indexes conversation text, never `.env` files, and you should never echo credentials if any appeared in an old log.
