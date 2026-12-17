# WolfeDen

Warm, cozy local dashboard (`http://127.0.0.1:4100`) for watching **Wolfe** (Claude Code Opus) and **packrun** workers side-by-side—built with zero external dependencies (Python 3 stdlib + self-contained HTML/CSS/JS).

## Features

- Live 1.2s streaming feed of user/Wolfe briefs, collapsible thinking blocks, and paired tool-call cards (`Read`, `Edit`, `Bash`).
- Unified sidebar combining `packages/packrun/runs/` workers and native `~/.claude/projects/` sessions/subagents.
- Direct follow-up reply box (`--resume`) to message any worker or Claude session straight from the browser.
- `+ Send a Wolf` modal to dispatch a new `packrun` worker directly.

## Usage

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-wolfeden.ps1 -OpenBrowser
# or:
python .\server.py --port 4100
```
