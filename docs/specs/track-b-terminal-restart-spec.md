# Queue #2 Spec: Wolfe Track B (Background Tasks) + Shared Terminal Panel + Graceful Self-Restart

> **Author:** Den Lead (🦊 Sara) · **Source requirements:** [wolfe-harness-tools.md](file:///C:/code/handoff/wolfe-harness-tools.md) item #3 ("Background commands with completion wake-ups") + Terminal panel + WolfeDen Self-Restart.  
> **Architecture rule:** Keep `packages/wolfeden/server.py` thin — place background task & terminal process management in a dedicated stdlib-only module **`packages/wolfeden/bg_tasks.py`** (same `srv` injection pattern as `session_ops.py` and `pr_monitor.py`).

---

## 1. Part A — Background Command Manager (`packages/wolfeden/bg_tasks.py`)

Gives headless threads (and human operators) the exact three primitives Wolfe relied on in Claude Desktop: **start a command in the background**, **monitor / receive a completion wake-up**, and **stop by task ID** — plus persistent daemon mode for local services (e.g., Basalt).

### Data Model & Lifecycle
- In-memory registry protected by a lock + ring-buffer output log per task (capped at e.g. `256 KB` / `2000` lines per task, plus optional disk log under `~/.claude/wolfeden-tasks/<task_id>.log` so logs survive restarts/inspection).
- Task fields:
  - `id`: `bg_<8hex>`
  - `owner_thread_id`: calling session ID (or `"human"`)
  - `project_id`: resolved project scope (for fencing!)
  - `command`: string (or argv list)
  - `cwd`: validated workspace path (must pass project write/read fence for agent callers!)
  - `kind`: `"oneshot"` (default, wakes owner on exit) or `"daemon"` (long-running service; optional `health_url` / `ready_regex`)
  - `status`: `"running"` | `"done"` | `"failed"` | `"stopped"` | `"timed_out"`
  - `pid`, `exit_code`, `started_at`, `finished_at`, `duration_s`
  - `notify_on_done`: bool (default `True` for `oneshot` tasks started by an agent; when the child exits, delivers a structured `[Background Task Completed]` callback to `owner_thread_id` via the existing warm/cold parent-wake delivery path — never a sleep loop!)
  - `notify_on_match`: optional regex (`Monitor` mode — emits a wake-up notification when a matching stdout/stderr line arrives, debounced by `min_interval_s`, default `10s`)
  - `timeout_s`: optional max runtime for `oneshot` tasks (default `3600`s; `0`/null for `daemon`)
- Clean process-tree shutdown on Windows (`taskkill /T /F /PID <pid>` fallback after `proc.terminate()`) and POSIX (`os.killpg`) — plus `shutdown_all()` wired into `server.py:16657` `finally:` block (killing `oneshot` tasks cleanly; leaving detached `daemon` tasks optional via `keep_on_server_restart`).

### Permission & Fencing Rules
- **Human callers:** Full access (respecting `DEMO_MODE` → `403`).
- **Agent callers:**
  - `cwd` MUST stay inside caller's allowed project roots (`check_session_access` / project fence).
  - `command` MUST pass the project's permission policy (`packages/wolfeden/permissions.py` — e.g. `app-ops` or `shell-inspect` presets; blocks `.env` reads, `git push main`, destructive commands, etc. unless human-approved via existing Tier-2 approval queue!).
  - Agents may ONLY inspect or stop (`POST /api/tasks/<id>/stop`) tasks owned by themselves or their direct descendants (or Den Lead within non-`human_only` projects). Cross-project access returns `403`.

### HTTP Routes (`packages/wolfeden/server.py`)
- `POST /api/tasks/start` — `{command, cwd, kind?, timeout_s?, notify_on_done?, notify_on_match?, label?}` → `202 {"ok": True, "task": {...}}`
- `GET /api/tasks` — list tasks (filterable by `owner_thread_id`, `project_id`, `status`; agent-fenced)
- `GET /api/tasks/<id>` — task metadata + tail output (`?tail=200` or `?offset=<byte_offset>` for incremental polling/streaming)
- `GET /api/tasks/<id>/stream` — SSE stream of live output chunks + final `done` event
- `POST /api/tasks/<id>/stop` — graceful terminate → kill tree; returns updated task record (`status: "stopped"`)

---

## 2. Part B — Real Shared Interactive + Agent-Callable Right-Side Terminal Panel (`packages/wolfeden/index.html:11500`)

Currently `renderDrawerTerminal()` (`index.html:11500-11525`) is a read-only dump of `state.terminalEvents` from transcript tool calls. Upgrade the right-side **Terminal** drawer tab to a real shared workspace terminal:

1. **Dual-pane / tabbed view inside the Terminal drawer:**
   - **Live Tasks & Shell (default):**
     - Command input bar (`$ <command>`, working directory badge defaulting to active thread's `cwd`, `Run` + `Run in Background` buttons, `Ctrl+C` / `Stop` button for active task).
     - Streams live stdout/stderr via `GET /api/tasks/<id>/stream` SSE with ANSI-safe monospace rendering, auto-scroll, exit code pill, elapsed timer, and a list of active/recent background tasks (`bg_*`) for the current thread/project with 1-click **Stop** and **Inspect** buttons.
   - **Thread Tool Log (preserved):** Existing `state.terminalEvents` cards remain accessible as a toggle/sub-section so tool-call command history is never lost.
2. **Agent-visible `run_in_terminal` flag:**
   - `POST /api/tasks/start` accepts `"show_in_terminal": true` (default `true` for interactive commands an agent wants the human to see, e.g. `claude auth login` or `gh pr checks --watch`).
   - Publishes a lightweight SSE notification on `_SIDEBAR_SSE_HUB` (`"tasks"`) so the Terminal drawer badge lights up and streams the command output live to the user.

---

## 3. Part C — Graceful WolfeDen Self-Restart (`POST /api/server/restart` + Header UI)

Solves the exact pain point we experienced tonight (6+ landed commits waiting on a manual `:4100` bounce without severing active turns!).

### Backend (`packages/wolfeden/server.py:16603-16670`)
1. **Route:** `POST /api/server/restart`
   - **Authorization:** **Human caller OR Den Lead (`WOLFEDEN_SCOPE=den`)** only; regular Project Alphas/Betas/Pups get `403` (`DEMO_MODE` → `403`).
   - **Payload:** `{"force": false, "drain_timeout_s": 15}`
   - **Safety check (active turns):**
     - Check if any harness sessions or background `oneshot` tasks are actively `running`.
     - If active runs exist and `force` is `false`, return `409 {"error": "active runs in progress", "active_run_ids": [...], "hint": "retry with force=true or wait for runs to finish"}` so an accidental restart never severs a live Beta mid-turn!
     - When safe (or `force: true`):
       1. Respond immediately with `202 {"ok": True, "restarting": True, "pid": os.getpid(), "active_runs_at_restart": [...]}` so the caller/UI gets a clean confirmation before the socket closes.
       2. Broadcast SSE `"server_restarting"` event so connected browsers show the existing non-destructive reconnect banner (`5e164d3`) instead of a generic error.
       3. On a short background timer (`0.4s`), trigger clean server shutdown (`server.shutdown()` + `server.server_close()`), then spawn a detached replacement process using the exact original `sys.executable` + `sys.argv` (preserving `--host`, `--port`, `--extra-runs-dir`, `--default-cwd`, stdout/stderr logs in `~/.claude/wolfeden-server*.log`, `CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS` on Windows) BEFORE exiting `0`.
       4. Add a `1s` retry loop on port bind in `main()` (up to 10 attempts × `250ms` on `OSError` / `WSAEADDRINUSE`) so the incoming process cleanly binds `:4100` right after the exiting process closes its socket (`allow_reuse_address = False` stays safe on Windows!).
2. **Header UI (`packages/wolfeden/index.html`):**
   - Add a subtle **Restart** icon button in the WolfeDen header (next to Settings / Health status) with tooltip showing active-run warning if any sessions are running (`409` → confirmation modal with active run names + "Restart anyway" option).
   - Automatically polls `/api/health` after `202` and reloads live state seamlessly once the new server comes up!

---

## 4. Verification & Hermetic Tests

Add `tests/test_bg_tasks_and_restart.py`:
1. **Background task lifecycle:** Start `oneshot` Python command → stream output → verify `status == "done"`, `exit_code == 0`, output captured, and completion callback triggered for `owner_thread_id`.
2. **Monitor regex match + TaskStop:** Start long-running command emitting lines → verify `notify_on_match` fires once on match → `POST /api/tasks/<id>/stop` terminates process cleanly (`status == "stopped"`).
3. **Permission & project fencing:** Verify agent cannot run outside project root (`403`), cannot run blocked commands (`403`), and cannot stop another project's task (`403`).
4. **Graceful self-restart:**
   - Rejects non-human / non-Den-Lead agent (`403`) and `DEMO_MODE` (`403`).
   - Returns `409` with `active_run_ids` when a run is active and `force=false`.
   - With `force=true` (or zero active runs), returns `202` and invokes the patched restart hook (never kills the test runner process!).
5. **Skill & docs update:** Document `/api/tasks/*` and `/api/server/restart` in `skills/wolfeden-sessions/SKILL.md` + `python scripts/sync-skills.py --check`.
