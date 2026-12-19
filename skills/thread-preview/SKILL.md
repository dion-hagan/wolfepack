---
name: thread-preview
description: Keep your WolfeDen sidebar status preview crisp and live (iMessage-style). Use on every milestone, status update, completion, blocker, or question for the human owner so they can scan all active threads at a glance.
---

# WolfeDen Thread Status Preview (`thread-preview`)

WolfeDen renders a single-line, iMessage-style status preview directly below each thread title in the sidebar, with a smooth right-edge fade. Updating your preview lets the human owner see what every Alpha, Beta, and Pup is doing — and spot asks or blockers immediately — without clicking into each thread.

## When to update your preview

Update your preview whenever your state meaningfully changes:

1. **Starting a bounded task or milestone** (`--kind working`)
2. **Needing a human decision, answer, or approval** (`--kind action` — highlighted in warm amber)
3. **Hitting a blocker you cannot resolve alone** (`--kind blocked` — highlighted in warm amber)
4. **Finishing a turn, PR, or hand-back** (`--kind done`)
5. **Parking idle or clearing an obsolete cue** (`--kind idle` or `--clear`)

## Writing great previews (front-load the left side!)

Because long previews fade cleanly on the right edge, **front-load the status cue and key fact in the first ~6–10 words** and keep the whole line to **~1 concise sentence** (max 240 chars, single line, plain text, no ANSI or markdown):

- `Action needed: confirm Redis TTL (60s vs 300s) for PR #412` (`--kind action`)
- `Question: keep free tier on 3 folders or raise to 5?` (`--kind action`)
- `Blocked: waiting on staging OAuth secret from Dion` (`--kind blocked`)
- `Working: running 130 WolfeDen tests after review fixes` (`--kind working`)
- `Done: landed atomic archive/pin + status previews (135 tests green)` (`--kind done`)

## How to set a preview

WolfeDen automatically exports `WOLFEDEN_THREAD_ID` and `WOLFEDEN_URL` into every launched agent environment (Claude, CCR, Basalt / vLLM, Antigravity `agy`, Codex, Gemini, `howl run`).

### Recommended: cross-platform Python helper (`scripts/set-preview.py`)

Works identically on Windows PowerShell and Unix bash without shell quoting headaches:

```bash
python <wolfepack-path>/scripts/set-preview.py --kind working "Working: implementing sidebar preview fade and tests"
python <wolfepack-path>/scripts/set-preview.py --kind action "Action needed: approve v1.2.0 tag cleanup before release"
python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: CI runner offline on origin/main"
python <wolfepack-path>/scripts/set-preview.py --kind done "Done: landed status previews and notified Alpha"
python <wolfepack-path>/scripts/set-preview.py --clear
```

Optional overrides: `--thread <canonical_thread_id>` (defaults to `WOLFEDEN_THREAD_ID`) and `--url <base_url>` (defaults to `WOLFEDEN_URL` or `http://127.0.0.1:4100`).

### Fallback: direct HTTP POST

If the helper script path isn't handy, post JSON directly to `$WOLFEDEN_URL/api/preview` (or `$WOLFEDEN_URL/api/sessions/<url-encoded-id>/preview`):

```bash
curl -sS -X POST "${WOLFEDEN_URL:-http://127.0.0.1:4100}/api/preview" \
  -H "Content-Type: application/json" \
  -d '{"thread_id":"'"$WOLFEDEN_THREAD_ID"'","kind":"action","text":"Action needed: pick release window"}'
```

## Rules of thumb

- **Don't spam every tool call.** Update at real milestones, hand-offs, blockers, asks, and completion.
- **Clear or update `action`/`blocked` as soon as the ask is resolved**, so warm amber highlights stay high-signal.
- **Only update your own thread.** If you spawn a child Pup that inherits your `WOLFEDEN_THREAD_ID`, tell it not to overwrite your thread's preview unless it has its own thread ID.
