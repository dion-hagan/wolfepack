![WolfeDen — Warm Home Base for the Pack](assets/wolfeden-cover.jpg)

# WolfeDen

Warm, cozy local desktop UI (`http://127.0.0.1:4100`) for watching **Alpha (`Wolfe`)**, **Beta** agents, and **packrun Pups** side-by-side—built with zero external dependencies (Python 3 stdlib + self-contained HTML/CSS/JS) and installable as a standalone PWA window.

## Screenshots

### Threads, Nested Trees, PR Badges & Diff / Terminal Drawer
![WolfeDen Threads view showing pinned sessions, Alpha/Beta/Pup tree, PR CI status pills, SSE live stream, and right-side Git Diff & Terminal drawer](assets/screenshot-threads.png)

### Pack Usage, Claude Cloud API Savings & Quota Offload
![WolfeDen Usage tab showing weekly spend, Claude Cloud API savings comparison, Ultra quota offload, and per-model breakdown](assets/screenshot-usage.png)

### Settings, CCR Model Mapping & Remote Access (LAN Hub / Tailscale)
![WolfeDen Settings tab showing Claude/CCR alias mapping, auto-archive finished Pups, workspace config, and remote access](assets/screenshot-settings.png)

## Features

- **Isolated Project Packs, `#bridge` & Level 4 Den Lead**: Group threads into stand-alone Project Packs (`projects.py`) with per-project Lead Alpha seats, editable `#slug` handles, `write_fenced` workspace boundaries (`root_cwd` + `extra_dirs`), Tier 1/2/3 delegated permissions (`permissions.py`), Human-approved Model Stack proposals, and cross-project `#bridge` Inbox / Direct Dispatch (`bridge.py`) — plus an optional Level 4 Den Lead (`#den`).
- **Nested Pack Tree, Cascade-Archive & Re-Parenting**: Unifies `howl`/`packrun` Pups, Antigravity (`agy`) sessions, Codex, and native `~/.claude/projects/` sessions (`Alpha -> Beta -> Pup`), with single-flight TTL session caching (~70ms `/api/sessions`), persisted **Pinned** section, **cascade-archive** (preserving running/pinned/pending-approval kids), auto-archive for terminal Pups, and **Move under…** re-parenting (`POST /api/sessions/<id>/parent`).
- **Zero-Token Session Ops, Warm `notify_when_idle` & SQLite FTS5 Recall**: Check any session's status for `$0` tokens (`GET /api/sessions/<id>/status`), coordinate fire-and-forget with `notify_when_idle`, search project transcripts in milliseconds via FTS5 (`GET /api/sessions/search`), and rotate long threads cleanly with `/clear`.
- **Live-Thread Councils & `@handle` Mentions**: Read-only second opinions via `@<handle>` (routed to the Alpha's existing live thread when available, with a bounded read-only fallback) and structured multi-Alpha Councils (`council.py`) without ghost-clone token burn or interrupting active turns (`409` busy gates).
- **Shared Terminal & Background Command Manager (`/api/tasks/*`)**: Run oneshot builds/tests or long-lived daemons with live SSE streaming, regex-debounced match alerts, completion wake-ups, and an interactive **Terminal** drawer (`bg_tasks.py`).
- **Graceful Self-Restart (`POST /api/server/restart`) & Hardening**: Drain active runs safely (or force-restart) with automatic UI reconnect via `/api/health`, `ThreadingHTTPServer` backlog hardening (`request_queue_size=128`), non-deadlocking pipe watchdogs, and live `howl logs -f` streaming.
- **CLI Live Focus Bar & Readable Tool Summaries**: Antigravity Desktop-parity live status bar translating raw tool calls across Claude, Antigravity (`agy`), and `howl` Pups into crisp human-readable actions.
- **PR & CI Status Pills + PR Monitor (`pr_monitor.py`)**: Automatically detects each thread's git branch / worktree, attaches clickable PR badges (`#42 ✓`, `#43 ●`, `#40 Merged`), and supports automated CI watching with `auto_fix`.
- **Beads (`bd`) Task Engine (`beads_store.py`)**: Git-native task DAG adapter, thread-to-bead linkage store, and Health Cockpit snapshot engine (Track 2 Phase 1 backend).
- **Usage & Claude Cloud API Savings**: Compares actual OpenRouter + local GPU spend against tier-matched Claude Cloud API baselines (`Opus 5.5` / `Sonnet 5.5`), estimates Claude Ultra quota offload %, and lists both **Claude Tier** and **Actual Model** columns.
- **Claude ↔ CCR Model Mapping (`Settings`)**: Switch pills, pickers, and headers between Claude tier conventions (`Fable` / `Opus` / `Sonnet` / `Haiku`) and raw CCR routes (hover any badge to inspect its counterpart).
- **Native Desktop Shortcuts & Alerts**: `Ctrl+K` Command Palette, collapsible sidebar (`Ctrl+B`), `Ctrl+J` Diff/Shell drawer, `Alt+Up/Down` thread stepping, `/` quick filter, `Escape` close, unread dots + live tab badge counts, desktop completion notifications, and `/manifest.json` + `/sw.js` PWA app install support.
- **Git Diff & Terminal Drawer (`Diff / Shell`)**: Inspect live uncommitted changes (`GET /api/sessions/<id>/diff`) with colored unified diffs and browse chronological thread shell commands & outputs in a collapsible right drawer.
- **Clipboard Image Paste & Drag-Drop**: Paste screenshots directly (`Ctrl+V`), drag-and-drop into the composer, or click **`+ Image`** (`POST /api/uploads`) to attach validated PNG/JPEG/WebP/GIF images directly to agent replies.
- **SSE Live Streaming**: Streams incremental transcript events over `EventSource` (`GET /api/sessions/<id>/stream?after=n`) with automatic polling fallback.
- **Direct Reply & Dispatch**: Message any Alpha, Beta, or Pup session straight from the composer (`--resume`), switch model/effort inline, stop running processes, or click **`+ Send a Pup`** to launch a new `packrun` Pup.
- **Opt-In Remote Phone Access (LAN Hub + Tailscale + Mobile Companion)**: Enable **LAN Hub Mode** in **Settings** to pair your phone or tablet over local Wi-Fi or your private Tailscale tailnet using a QR code / one-tap pairing token (default: OFF).

## Remote Access (LAN Hub & Tailscale)

To check on running Alpha/Beta/Pup threads from your phone or tablet:

1. Open **WolfeDen → Settings → 10. LAN Hub Access**.
2. Toggle **Enable LAN Hub Mode** (default bind host `0.0.0.0`, or pin `lan_hub_host` to your Tailscale `100.64.0.0/10` IP for tailnet-only access) and restart WolfeDen.
3. Scan the inline **Pairing QR Code** from your phone/tablet (or open the one-tap `/pair?token=...` link). See [`docs/lan-hub.md`](../../docs/lan-hub.md) for security details.

## Usage

```bash
# Preferred cross-platform CLI (Linux, macOS, Windows):
howl den open
# Check status / start server / tail live logs:
howl den start
howl den status
howl logs -f
```

Fallback scripts:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-wolfeden.ps1 -OpenBrowser
# or:
python .\server.py --port 4100
```
