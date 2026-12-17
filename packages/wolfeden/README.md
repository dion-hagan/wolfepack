![WolfeDen — Warm Home Base for the Pack](assets/wolfeden-cover.jpg)

# WolfeDen

Warm, cozy local desktop UI (`http://127.0.0.1:4100`) for watching **Alpha (`Wolfe`)**, **Beta** agents, and **packrun Pups** side-by-side—built with zero external dependencies (Python 3 stdlib + self-contained HTML/CSS/JS) and installable as a standalone PWA window.

## Screenshots

### Threads, Nested Trees, PR Badges & Live Tool Calls
![WolfeDen Threads view showing pinned sessions, Alpha/Beta/Pup tree, PR CI status pills, and collapsible tool cards](assets/screenshot-threads.png)

### Pack Usage, Claude Cloud API Savings & Quota Offload
![WolfeDen Usage tab showing weekly spend, Claude Cloud API savings comparison, Ultra quota offload, and per-model breakdown](assets/screenshot-usage.png)

### Settings & Claude / CCR Model Mapping
![WolfeDen Settings tab showing Claude vs actual model naming toggle, CCR alias mapping, workspace config, and auto-updates](assets/screenshot-settings.png)

## Features

- **Nested Pack Tree + Pin & Auto-Archive**: Unifies `packages/packrun/runs/` Pups and native `~/.claude/projects/` sessions (`Alpha -> Beta -> Pup`), with a compact single-row filter bar (`Tier` dropdown + `Source` dropdown + `Archived` toggle), persisted **Pinned** section, and **auto-archive for finished Pups** (`~/.claude/wolfeden.json`).
- **PR & CI Status Pills**: Automatically detects each thread's git branch / worktree and attaches clickable PR badges (`#42 ✓`, `#43 ●`, `#40 Merged`).
- **Usage & Claude Cloud API Savings**: Compares actual OpenRouter + local GPU spend against tier-matched Claude Cloud API baselines (`Opus 5.5` / `Sonnet 5.5`), estimates Claude Ultra quota offload %, and lists both **Claude Tier** and **Actual Model** columns.
- **Claude ↔ CCR Model Mapping (`Settings`)**: Switch pills, pickers, and headers between Claude tier conventions (`Fable` / `Opus` / `Sonnet` / `Haiku`) and raw CCR routes (hover any badge to inspect its counterpart).
- **Native Desktop Shortcuts & Alerts**: `Ctrl+K` Command Palette, collapsible sidebar (`Ctrl+B`), unread dots + live tab badge counts, desktop completion notifications, and `/manifest.json` + `/sw.js` PWA app install support.
- **Direct Reply & Dispatch**: Message any Alpha, Beta, or Pup session straight from the composer (`--resume`), switch model/effort inline, stop running processes, or click **`+ Send a Pup`** to launch a new `packrun` Pup.
- **Opt-In Remote Phone Access (`ngrok`)**: Toggle **Start ngrok with server** in **Settings** (or via `python setup.py`) to expose WolfeDen over a bookmarkable static HTTPS domain locked behind a Google/GitHub OAuth email allow-list (default: OFF).

## Remote Access (`ngrok`)

To check on running Alpha/Beta/Pup threads from your phone:

1. Authenticate the `ngrok` CLI once: `ngrok config add-authtoken <TOKEN>`
2. Optionally claim a free static domain at `dashboard.ngrok.com`.
3. Enable **Start ngrok with server** under **WolfeDen → Settings → Remote Access (ngrok)**, enter your allowed Google/GitHub email for the OAuth gate, and click **Save Tunnel Settings**. The tunnel starts and stops cleanly alongside `server.py`.

## Usage

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-wolfeden.ps1 -OpenBrowser
# or:
python .\server.py --port 4100
```
