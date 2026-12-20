# Spec: WolfeDen 502 / Ngrok Resilience & `howl logs` CLI (Queue #9)

> Authored by 🦊 Sara (Den Lead) from live diagnostic evidence (2026-12-18 11:30 PM PT).

## 1. Root-Cause Diagnosis (Verified Live)

1. **Intermittent `502 Bad Gateway` (`ERR_NGROK_8012`) on UI Loads & Refreshes**
   - `WolfeDenServer` (`packages/wolfeden/server.py:16900`) subclasses `ThreadingHTTPServer` (`socketserver.TCPServer`) with the stdlib default **`request_queue_size = 5`**.
   - On page load over HTTP/2 through ngrok, the UI fires **13+ simultaneous requests** (`/api/sessions`, `/api/config`, `/api/events`, `/api/tasks`, `/api/providers`, `/api/routing/status`, `/api/skills/audit`, `/api/councils`, `/api/schedules`, `/api/memory`, `/api/ccr/status`, `/manifest.json`, `/sw.js`).
   - On Windows Winsock, `listen(5)` immediately replies with **TCP RST (`WSAECONNREFUSED`)** to the 6th+ simultaneous `connect()` while Python's accept loop contends with the GIL. Ngrok turns that 1–4ms `dial tcp 127.0.0.1:4100: connectex: No connection could be made because the target machine actively refused it` into **`502 Bad Gateway`**, even while 9 other requests in the exact same second succeed with `200 OK` (verified directly in `http://127.0.0.1:4040/api/requests/http` at `23:19:32`, `23:19:52`, `23:21:35` PT).
   - **Amplifiers:**
     - Uncached heavy boot endpoints: `GET /api/providers` (`1.35s`–`7.0s`, line `12045`) and `GET /api/skills/audit` (`0.94s`–`3.5s`, line `12380`) run full provider probes / SQLite recall scans on every page load.
     - `packages/wolfeden/launch-wolfeden.ps1:25,54-75`: single 3-second `/api/health` timeout triggers `Stop-Process -Force` on a live busy `server.py` (skipping `atexit`, causing real downtime + `WinError 10048` bind races).
     - `WolfeDenServer` does not override `handle_error`, flooding `~/.claude/wolfeden-server.err.log` (8.3 MB / 143k lines) with ~2,700 benign `ConnectionAbortedError: [WinError 10053]` tracebacks and zero timestamps.

2. **`ngrok` Stalling, Shutting Down & `ERR_NGROK_334` Exit Code 1**
   - **4 KB Windows `stdout` pipe deadlock (`packages/wolfeden/server.py:2407-2447`):** `_start_ngrok()` launches `ngrok http 127.0.0.1:4100 --log=stdout` with `stdout=subprocess.PIPE, stderr=subprocess.STDOUT`, but `_poll_ngrok_tunnel()` returns as soon as `:4040` answers and **never drains `proc.stdout` again**. Once ngrok writes >4 KB of request logs, Windows fills the pipe buffer and `ngrok` blocks/freezes.
   - **Orphaned `ngrok.exe` conflicts & wrong startup order:** Force-killing `server.py` (`launch-wolfeden.ps1`, `howl den stop`) skips `atexit._stop_ngrok()`, leaving old `ngrok.exe` processes alive holding the static domain (`wolfepack.ngrok.io`) and `:4040`. The next `server.py` spawns a second ngrok that exits with code 1 (`ERR_NGROK_334`). Additionally, `main()` (`server.py:16931-16933`) calls `_start_ngrok()` **before** `WolfeDenServer` binds port `4100`, so a duplicate `server.py` that fails with `WinError 10048` still spawns a rival ngrok.
   - **No watchdog / auto-restart:** Once `_poll_ngrok_tunnel()` exits after 12s, nothing monitors `_NGROK_PROC` or restarts ngrok if it exits unexpectedly.

---

## 2. Implementation Requirements

### Part A: WolfeDen Server & UI Resilience (`packages/wolfeden/`)

1. **`WolfeDenServer` socket backlog, error hygiene & timestamps (`packages/wolfeden/server.py`)**
   - Set `request_queue_size = 128` on `WolfeDenServer` (line ~16900).
   - Override `handle_error(self, request, client_address)` on `WolfeDenServer`: silently ignore `(BrokenPipeError, ConnectionResetError, ConnectionAbortedError)` and socket `WinError 10053`/`10054`; delegate all other exceptions to `super().handle_error(...)`.
   - Update `WolfeDenHandler.log_message` (line ~11741) to prefix lines with local timestamp (`YYYY-MM-DD HH:MM:SS`).
   - Add startup log rotation helper (`_rotate_log_if_oversized`, e.g., >5 MB -> `.1`) for `~/.claude/wolfeden-ngrok.log` (and document/wire rotation in `launch-wolfeden.ps1` / `howl den start` for `wolfeden-server.err.log` when >10 MB).

2. **TTL caching for heavy boot endpoints (`packages/wolfeden/server.py`)**
   - `GET /api/providers`: cache `detect_providers(probe_local=True)` for **15s** (thread-safe TTL cache; `?refresh=1` forces refresh).
   - `GET /api/skills/audit`: cache `_curator.audit_skills(...)` for **30s** (thread-safe TTL cache; `?refresh=1` forces refresh; invalidate on `/api/skills/proposals/*/approve` and `/reject`).

3. **Ngrok lifecycle hardening (`packages/wolfeden/server.py`, `packages/wolfeden/launch-wolfeden.ps1`, `packages/howl/internal/den/proc_windows.go`, `proc_unix.go`)**
   - **Move `_start_ngrok()` AFTER `server = WolfeDenServer(...)` binds** in `main()`.
   - **Drain stdout to `~/.claude/wolfeden-ngrok.log` (no pipe deadlock):**
     - Spawn a dedicated daemon reader thread (or write directly to `~/.claude/wolfeden-ngrok.log` with rotation) that drains `proc.stdout` line-by-line until EOF so the Windows 4 KB pipe buffer can **never** fill. Keep a small bounded ring buffer (e.g., last 30 lines) in memory to extract crisp error messages for `_NGROK_STATUS["detail"]`.
   - **PID file + orphan cleanup:**
     - Persist ngrok PID to `~/.claude/wolfeden-ngrok.pid` on start; remove on clean `_stop_ngrok()`.
     - Before starting a new ngrok in `_start_ngrok()`, terminate any stale orphaned `ngrok` process matching the saved PID or whose command line targets `127.0.0.1:<port>` (or `--url=https://<domain>`), wait up to 2s for exit, then launch cleanly.
     - Update `launch-wolfeden.ps1` and `howl den stop` (`proc_windows.go` / `proc_unix.go`) to also clean up the PID in `wolfeden-ngrok.pid` if killing `server.py`.
   - **Resilient watchdog:**
     - Keep `wolfeden-ngrok-watch` alive while `ngrok_enabled` and `not _SHUTDOWN_EVENT.is_set()`.
     - If `_NGROK_PROC` exits unexpectedly while still enabled, record the error line in `_NGROK_STATUS` and auto-restart with exponential backoff (`2s -> 5s -> 15s -> 30s`, max 5 consecutive fast failures; stop retrying on permanent auth errors like `ERR_NGROK_105`/`ERR_NGROK_108`/`invalid authtoken`; reset backoff counter after 60s healthy uptime).
   - **`launch-wolfeden.ps1` health tolerance:**
     - Retry `Test-WolfeDenUp` twice (4s timeout each, 500ms gap) before declaring `server.py` wedged and force-killing it.

4. **Frontend boot smoothing & transient 502 retry (`packages/wolfeden/index.html`)**
   - Keep `fetchConfig()` and `fetchSessions()` resilient: on HTTP `502`/`503`/`504` or network failure, automatically retry with short backoff (e.g., 1s -> 2.5s -> 5s) without wiping cached sidebar state, clearing the reconnect banner on recovery.
   - Defer/stagger non-critical initial fetches (`fetchMemoryAndSkills()` — `/api/memory`, `/api/skills/proposals`, `/api/skills/audit`) by ~250–400ms (or after initial `fetchConfig`/`fetchSessions` settle) so initial page load doesn't stampede the server with 13 simultaneous connections.
   - **Merge conflict avoidance:** Do NOT touch `renderDrawerTerminal()` or `/api/server/restart` (owned by Vesper's in-flight Queue `#2`).

### Part B: `howl logs` CLI Command (`packages/howl/`)

1. **Command & alias:**
   - Top-level `howl logs` (`packages/howl/internal/cli/logs.go`, registered in `root.go` + Quick Commands box) AND subcommand alias `howl den logs` (`packages/howl/internal/cli/den.go`).
2. **Flags & behavior (`packages/howl/internal/den/logs.go`):**
   - `-f, --follow`: live tail/follow mode (clean Ctrl+C exit via `signal.NotifyContext`). Must handle **file truncation, rotation, and late creation** gracefully on Windows & Unix (check file size < offset or file identity change -> reopen & reset offset to 0, poll every 200ms).
   - `-n, --lines <int>`: number of trailing lines per source to show initially (default `80`).
   - `-s, --source <all|server|err|out|ngrok|bridge>`:
     - `server` = `wolfeden-server.err.log` + `wolfeden-server.log`
     - `err` = `wolfeden-server.err.log`
     - `out` = `wolfeden-server.log`
     - `ngrok` = `wolfeden-ngrok.log`
     - `bridge` = `~/.wolfepack/bridge-log.jsonl`
     - `all` (default) = `wolfeden-server.err.log`, `wolfeden-server.log`, `wolfeden-ngrok.log`
   - `-e, --errors`: filter to error/traceback/5xx/ngrok error lines (`Traceback`, `Error`, `Exception`, ` 500 `, ` 502 `, ` 503 `, ` 504 `, `lvl=eror`, `lvl=crit`, `ERR_NGROK`).
   - `-g, --grep <pattern>`: case-insensitive substring/regex line filter.
   - `--path`: print resolved log paths (and whether each exists + size) and exit.
   - `--raw`: omit `[server]`/`[ngrok]` source prefixes and ANSI colors.
3. **Build & install binary:**
   - Run `go test ./...` in `packages/howl`.
   - Rebuild `packages/howl/bin/howl.exe` and install to `%LOCALAPPDATA%\wolfepack\bin\howl.exe` (matching prior `howl` releases) after tests pass.

---

## 3. Verification & Acceptance Criteria

- **Python tests:** Add hermetic tests (no live ngrok binary or network needed) covering:
  - `WolfeDenServer.request_queue_size >= 128`
  - `WolfeDenServer.handle_error` suppresses `ConnectionAbortedError`/`ConnectionResetError`/`BrokenPipeError`
  - `WolfeDenHandler.log_message` includes timestamp
  - `/api/providers` and `/api/skills/audit` TTL cache hit + `?refresh=1` bypass
  - `_start_ngrok` pipe drain to `wolfeden-ngrok.log`, PID file creation/cleanup, orphan termination, watchdog backoff & permanent-error stop, and startup order (bind before ngrok)
- **Go tests (`packages/howl/internal/den/logs_test.go`, `cli` tests):**
  - Tail last N lines accurately on small & multi-KB files
  - `--follow` picks up appended lines AND recovers seamlessly across file truncation / recreation (Windows-safe!)
  - `--errors`, `--grep`, `--source`, `--path`, `--raw` all verified
- **Repo CI:** `CI_COMMAND` + full Python & Go test suites green, plus independent Reviewer Pup audit before landing on `main`.
